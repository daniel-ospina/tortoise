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

Offline tests use an embedded FalkorDB + JSONL journal; the record-route leg
runs against a live Postgres when `TEST_RECORD_DB_URI` is provisioned (same
skip contract as `tests/test_record_serve_live.py`).
"""
from __future__ import annotations

import json
import os
from contextlib import closing
from pathlib import Path

import pytest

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
        "aboutSource": sdk._create_subject("S2")["id"],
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


def _record_dsn() -> str | None:
    dsn = os.environ.get("TEST_RECORD_DB_URI")
    if not dsn:
        return None
    return dsn


def test_record_armed_supersede_moves_edges_when_endpoints_are_evicted(
        tmp_path):
    """Record-store parity with cold/evicted endpoints (#18001 root cause).

    The hot cache is a partial projection. With the successor OR the retired
    point deleted from FalkorDB (the record still holds them), the supersede
    must repair the cache from the record and move every declared structural
    edge in BOTH stores — never leave the old edge deleted and the replacement
    empty. Skips visibly when no Postgres record database is provisioned.
    """
    dsn = _record_dsn()
    if dsn is None:
        pytest.skip("TEST_RECORD_DB_URI not set — no Postgres record database")
    psycopg2 = pytest.importorskip("psycopg2")
    from tests.test_9078_record_written_by_production_path import (
        _app_role_dsn,
        _ensure_record_schema,
        _new_tenant,
        _seed_tenant,
    )

    tenant = _new_tenant()
    with closing(psycopg2.connect(dsn)) as conn:
        conn.autocommit = True
        _ensure_record_schema(conn)
        _seed_tenant(conn, tenant)

    record_env = "TORTOISE_RECORD_DSN"
    old_dsn = os.environ.get(record_env)
    os.environ[record_env] = _app_role_dsn(dsn)
    journal = tmp_path / "journal.jsonl"
    sdk = TortoiseSDK(str(tmp_path / "graph.db"),
                      event_log_path=str(journal))
    try:
        sdk._bind_record_tenant(*tenant)
        proj = sdk._get_proj()
        for cold_side in ("new", "old"):
            old = sdk._create_point("statement", f"old-{cold_side}",
                                    status="live")["id"]
            new = sdk._create_point("statement", f"new-{cold_side}",
                                    status="live")["id"]
            obj = sdk._create_object(f"obj-{cold_side}")["id"]
            dep = sdk._create_point("statement", f"dep-{cold_side}",
                                    status="live")["id"]
            assert sdk._create_edge("aboutObject", old, obj)["created"] is True
            assert sdk._create_edge("dependsOn", old, dep)["created"] is True
            # Simulate hot-cache eviction: remove the Point from FalkorDB only.
            victim = new if cold_side == "new" else old
            proj.g.query("MATCH (n:Point {id:$id}) DETACH DELETE n",
                         params={"id": victim})

            out = sdk._supersede_point(
                old, new, _bypass_probabilistic_gate=True)
            assert out["invalidated"] is True
            assert ("aboutObject", obj) in _outgoing(proj, new), cold_side
            assert ("dependsOn", dep) in _outgoing(proj, new), cold_side
            assert _outgoing(proj, old) == set(), cold_side

            with closing(psycopg2.connect(dsn)) as conn:
                conn.autocommit = True
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT rel_type, tgt_key FROM public.relation "
                        "WHERE org_id=%s AND graph_id=%s AND src_label='Point' "
                        "AND src_key=%s", (tenant[0], tenant[1], new))
                    moved = set(cur.fetchall())
            assert ("aboutObject", obj) in moved, cold_side
            assert ("dependsOn", dep) in moved, cold_side
    finally:
        sdk.close()
        if old_dsn is None:
            os.environ.pop(record_env, None)
        else:
            os.environ[record_env] = old_dsn
