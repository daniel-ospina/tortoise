"""#9836 — the ID-ADDRESSED structural repoint family (`aboutAction`, `wasDerivedFrom`).

THE DEFECT THIS PINS. `supersede_point`'s 2b leg MOVES every rel in
`SUPERSEDE_STRUCTURAL_RELS` from the retired point to the successor live — but it
journalled a `DirectEdgeRepoint` descriptor for the SNAPSHOT-DERIVABLE subset
only (`if derivable:`). `aboutAction` (Action dissolved in ONTOLOGY v3.0) and
`wasDerivedFrom` (the A10 raw family) are transferred but are not
snapshot-derivable, so they moved live and journalled NOTHING. The two rebuild
routes then disagreed, each losing the edge a different way:

* **journal-rebuild** — the edge was GONE. Its `DirectEdgeCreated` is skipped by
  the superseded-endpoint gate (`_supersede_took_this_edge`, correct: replaying
  the creation at the old point would mint a phantom at a dead point, E2E-11.6)
  and nothing else re-creates it;
* **record-rebuild** — the `relation` row survived AT THE PRE-SUPERSEDE POINT,
  because the only record the move ever produced was the plain
  `DirectEdgeCreated` upsert at `src=old_id`.

Measured on `8e49b7d2a` (before the fix), per rel, one supersede:
``LIVE=[('NEW','TGT')] REPOINTS=[] JREBUILD=[]``.

WHAT IT IS FIXED BY, and why the family needs its OWN addressing rather than two
more rows in `STRUCTURAL_REL_LABELS`:

* a Point has no `name`, so `stub_key`'s natural-key arm cannot mint a key for
  `aboutAction`'s `Point -> Point` target (that is the `aboutPoint` defect
  #10313 owns); and
* `wasDerivedFrom`'s target label is not a function of the rel — ONTOLOGY §3.2
  declares `Object -> Object` while BOTH its writers (`create_derivation`,
  `create_edge`) type-check nothing, and the class-4 mint produces the Point
  shape.

So the target is addressed the way every other endpoint in this tree is: by its
OWN identity property under the label the descriptor OBSERVED live
(`ID_ADDRESSED_TARGET_ADDRESSING`) — `id` for Point/Subject/Object, `eventId` for
an `Event` (whose `id` the meeting guard can share between two distinct nodes),
`url` for a `:Source` — with that label riding `target_label` (the field's own
meaning on the structural route). Both routes resolve `(label, key)` — the graph
through `resolve_structural_target(... by_id=True | by_url=True)`, the record by
delegating to `_endpoint_resolution`, the same resolution every other edge
endpoint uses. ⚠️ The url arm is not optional: "not addressable by `id`" is NOT
"not addressable", and declining a `:Source` target left the edge moved live and
present on neither rebuild.

THE ACCEPTANCE BAR is `live == journal-rebuild == record-rebuild`, so this module
measures the LIVE and JOURNAL halves end to end (embedded graph, real journal,
real `rebuild_all`) and pins the RECORD half where it can be pinned without a
database: the PLAN the record emits for a descriptor. The row-count facts are
measured against real Postgres by `supabase/tests/pglite/validate.mjs` cases
13-19 (moves to the successor, filed under the descriptor's label — Point,
Object, **Event by its `eventId`** and **Source by its `id`** (url legacy
fallback); the no-self-edge
`delete_only` DELETE; and an unknown label is a NO-MOVE, never
delete-without-insert) — a pytest leg cannot assert a row count, and a plan-text
assertion cannot see one.
"""
from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest

from tortoise import record_projection as rp
from tortoise.projection import FalkorProjection
from tortoise.projection.edges import (
    DERIVABLE_STRUCTURAL_RELS,
    EPISTEMIC_LABEL_ORDER,
    ID_ADDRESSED_STRUCTURAL_RELS,
    ID_ADDRESSED_TARGET_ADDRESSING,
    RECORD_ADDRESSABLE_EDGE_LABELS,
    STRUCTURAL_REPOINT_RELS,
    id_addressed_target,
    resolve_structural_target,
)
from tortoise.sdk import SUPERSEDE_STRUCTURAL_RELS, TortoiseSDK

#: The two rels. Restated rather than imported into the assertions so a rel
#: silently dropped from the producer's set — the defect, inverted — reds here.
FAMILY = ("aboutAction", "wasDerivedFrom")

_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture()
def edge_sdk(tmp_path):
    """A real SDK over an embedded graph, with a JSONL journal (so it emits)."""
    journal = tmp_path / "journal.jsonl"
    sdk = TortoiseSDK(str(tmp_path / "graph.db"), event_log_path=str(journal))
    try:
        yield sdk, journal, tmp_path
    finally:
        sdk.close()


def _records(journal) -> list[dict]:
    return [json.loads(line) for line in journal.read_text().splitlines()
            if line.strip()]


def _repoints(journal) -> list[dict]:
    return [r for r in _records(journal) if r.get("type") == "DirectEdgeRepoint"]


def _edges(proj, rel: str) -> set[tuple[str, str]]:
    return {(row[0], row[1]) for row in proj.g.query(
        f"MATCH (s)-[r:{rel}]->(t) RETURN s.id, t.id").result_set}


def _world(sdk) -> dict[str, str]:
    """Three Points: the claim, a target, and the successor."""
    return {
        "old": sdk._create_point("claim", "one", pointKind="statement")["id"],
        "target": sdk._create_point("claim", "two", pointKind="statement")["id"],
        "new": sdk._create_point("claim", "three", pointKind="statement")["id"],
    }


# ════════════════════════════════════════════════════════════════════════════
# 1. The census: live == journal-rebuild, per rel (the red-before/green-after leg)
# ════════════════════════════════════════════════════════════════════════════


@pytest.mark.parametrize("rel", FAMILY)
def test_a_supersede_MOVES_the_edge_and_the_journal_rebuild_agrees(
        edge_sdk, rel):
    """`live == journal-rebuild` for a `Point -> Point` edge of the family.

    Before the fix this measured `LIVE=[('NEW','TGT')] JREBUILD=[]`: the edge was
    transferred live and the journal rebuild had nothing to replay, because the
    2b emission was gated on `derivable` and neither of these rels is.
    """
    sdk, journal, tmp_path = edge_sdk
    ids = _world(sdk)
    assert sdk._create_edge(rel, ids["old"], ids["target"])["created"] is True
    sdk._supersede_point(ids["old"], ids["new"])

    live = _edges(sdk._proj, rel)
    assert live == {(ids["new"], ids["target"])}, live
    # The descriptor exists, and it names the TARGET'S OWN ID under the label the
    # transfer observed — never the internal node id, never a natural key.
    reps = [r for r in _repoints(journal) if r.get("edge_type") == rel]
    assert len(reps) == 1, (
        f"{rel}: the 2b transfer MOVED the edge live ({live}) and journalled "
        f"NO repoint for it ({reps}) — the journal route has nothing to replay, "
        "which is the whole of #9836 (the emission was gated on `derivable`)")
    rep = reps[0]
    assert rep["src"] == ids["old"]
    assert rep["tgt"] == ids["target"]
    assert rep["target_label"] == "Point"
    assert rep.get("delete_only") is None

    rebuilt = FalkorProjection(str(tmp_path / "rebuilt.db"))
    try:
        rebuilt.rebuild_all(str(tmp_path), confirm_destructive=True)
        assert _edges(rebuilt, rel) == live, (
            f"{rel}: the journal rebuild disagrees with the live graph — the "
            "descriptor the 2b emission used to omit is what carries the move")
    finally:
        rebuilt.close()


@pytest.mark.parametrize("rel", FAMILY)
def test_a_SOURCE_targeted_edge_MOVES_and_both_routes_agree(edge_sdk, rel):
    """A `:Source` target is ADDRESSED — by its `id` — not "unaddressable".

    The P1 this pins (review, measured): `create_edge(rel, point, <source url>)`
    type-checks nothing, so the shape is producible; the emission then read "not
    addressable by `id`" as "not addressable" and declined the descriptor, so
    `supersede_point` moved the edge live and NOTHING journalled it. Before this
    leg, the census read:

        aboutAction    -> Source : LIVE [(new, url)]  JREBUILD []   AGREE False
        wasDerivedFrom -> Source : LIVE [(new, url)]  JREBUILD []   AGREE False

    Both routes DO address a `:Source`, and since #15702 slice 2 they address it
    the SAME WAY every other label is: by its immutable `id`
    (`ID_ADDRESSED_TARGET_ADDRESSING['Source'] == 'id'`). The graph resolves it
    through `resolve_structural_target(..., by_id=True)` and the record through
    `node_key`, which IS that `id` (`chk_source_node_key_is_contract_key`). So
    the descriptor carries `(target_label='Source', tgt=<source id>)` and the
    rebuild agrees with live.

    ⛔ The LIVE call still names the Source by its `url`, deliberately: `url` is
    the lookup property the public surface has always accepted, and
    `link_source_to_entity` resolves it to the id. That is the property this
    test is really pinning — a caller keeps addressing a Source the old way and
    the journal records the key the node actually has.
    """
    sdk, journal, tmp_path = edge_sdk
    ids = _world(sdk)
    src = sdk.register_source("https://9836.test/doc", sourceKind="document")
    url, sid = src.get("url"), src.get("id")
    assert url and sid, "the Source must carry a url and a canonical id"
    assert sid.startswith("src_"), sid
    assert sdk._create_edge(rel, ids["old"], url)["created"] is True
    sdk._supersede_point(ids["old"], ids["new"])

    live = _edges(sdk._proj, rel)
    assert live == {(ids["new"], sid)}, live
    reps = [r for r in _repoints(journal) if r.get("edge_type") == rel]
    assert len(reps) == 1, (
        f"{rel}: a `:Source`-targeted edge moved live ({live}) and journalled "
        f"{len(reps)} repoints — a Source is addressable by its id, so the "
        "emission must journal the move, not decline it")
    assert reps[0]["target_label"] == "Source", reps[0]
    assert reps[0]["tgt"] == sid, reps[0]

    rebuilt = FalkorProjection(str(tmp_path / "rebuilt.db"))
    try:
        rebuilt.rebuild_all(str(tmp_path), confirm_destructive=True)
        assert _edges(rebuilt, rel) == live, (
            f"{rel} -> Source: the journal rebuild disagrees with the live graph "
            "— the id-keyed descriptor is what carries the move")
    finally:
        rebuilt.close()


def test_an_unaddressable_target_is_not_half_journaled():
    """A target with NO addressable identity is NOT journalled.

    `id_addressed_target` returning ``None`` is what makes the emission SKIP such
    a target instead of filing a descriptor the record cannot apply (a record
    RICHER than the graph, the one direction Interface A forbids).

    ⛔ THE ONE REMAINING SHAPE IS A **PRE-#15734** `Event` WITH NO `id` — the
    backlog the heal repairs. Since #15734 every in-tree writer stamps `id` on
    an `:Event`, so the only node this family cannot name is one an OLDER build
    minted (``session_indexer`` bound ``eventId`` as its pattern key; the
    guarded merge wrote the candidate) and ``projection._heal_event_identity``
    has not yet rewritten. Keying such a node by its ``id`` would resolve
    NOTHING, and the descriptor the record cannot apply is the record RICHER
    than the graph — the one direction Interface A forbids — so the emission
    SKIPS it, and the live consequence is stated in the docs: live still MOVES
    that edge while both rebuild routes hold nothing.
    """
    assert id_addressed_target(["Tag"], {"id": "x"}) is None
    # #15702 slice 2 — a `:Source` is addressed by its ID now, so an id-only
    # target IS addressable. A target with NEITHER is still refused.
    assert id_addressed_target(["Source"], {"id": "no-url-here"}) == (
        "Source", "no-url-here")
    assert id_addressed_target(["Source"], {}) is None
    # The residual: an Event an older build minted with no `id`.
    assert id_addressed_target(["Event"], {"eventId": "evt-1"}) is None
    # …and once it HAS an `id` (every node the heal has visited, and every node
    # any writer produces), that is its identity — for all five labels.
    assert id_addressed_target(
        ["Event"], {"id": "evt-1", "eventId": "evt-1"}) == ("Event", "evt-1")
    assert set(ID_ADDRESSED_TARGET_ADDRESSING) == RECORD_ADDRESSABLE_EDGE_LABELS


@pytest.mark.parametrize("rel", FAMILY)
def test_the_no_self_edge_guard_JOURNALS_a_delete_only_descriptor(edge_sdk, rel, caplog):
    """⛔ #9836 review (P2): the guard arm must emit for THIS family too.

    When the target IS the successor the 2b leg DELETEs the edge and transfers
    nothing. This file used to assert that no descriptor is emitted here, on the
    reasoning that nothing ever re-creates an ID-ADDRESSED old-side edge, so a
    delete-leg would be a permanent no-op.

    That is true of the GRAPH route and FALSE of the RECORD route. The edge was
    created through `create_edge`, which journals a flat `DirectEdgeCreated` at
    `src=old` — so the record holds a row at the retired point BEFORE the
    supersede. The record applies records in ORDER with no graph state, and the
    only statement that removes a `relation` row at a retired point is a
    descriptor's delete leg (`record_projection` honours `delete_only` for ANY
    rel, `_relation_delete_statement`). With no descriptor the row survived at
    p1 while live had deleted the edge: `live != record-rebuild`, a structural
    edge incident to a superseded point, exactly what #9836 exists to close
    (E2E-11.6).

    Both routes must still hold NO edge afterwards — the delete-only descriptor
    exists to remove the record's row, never to mint anything.

    ⛔ The REPLAY half is the recognition, not a delete: nothing resurrects an
    ID-ADDRESSED old-side edge, so the graph's delete leg is a constrained no-op.
    What the widened `STRUCTURAL_REPOINT_RELS` gate buys there is that the
    descriptor is READ as this shape instead of falling through the
    "malformed delete_only" skip — so the assertion is the absence of that
    warning, which is the one observable difference on this route.
    """
    sdk, journal, tmp_path = edge_sdk
    ids = _world(sdk)
    assert sdk._create_edge(rel, ids["old"], ids["new"])["created"]
    sdk._supersede_point(ids["old"], ids["new"])

    assert _edges(sdk._proj, rel) == set()
    reps = [r for r in _repoints(journal) if r.get("edge_type") == rel]
    assert len(reps) == 1, (
        f"{rel}: the guard arm emitted {reps} — with no delete-only descriptor "
        "the record keeps the `DirectEdgeCreated` row at the superseded point "
        "while live deleted the edge")
    rep = reps[0]
    assert rep.get("delete_only") is True, rep
    assert rep["src"] == ids["old"]
    assert rep["tgt"] == ids["new"]
    # The record's delete keys `(Point, src) -> (Point, tgt)`; the label rides the
    # descriptor the same way the MOVE arm's does, so the two shapes cannot
    # disagree about the family's vocabulary.
    assert rep["target_label"] == "Point"

    rebuilt = FalkorProjection(str(tmp_path / "rebuilt.db"))
    try:
        with caplog.at_level(logging.WARNING):
            rebuilt.rebuild_all(str(tmp_path), confirm_destructive=True)
        skipped = [r.getMessage() for r in caplog.records
                   if "malformed delete_only" in r.getMessage()]
        assert skipped == [], (
            f"{rel}: the replay REFUSED the descriptor as malformed ({skipped}) — "
            "narrowing the delete_only gate to `DERIVABLE_STRUCTURAL_RELS` puts "
            "this family back on that skip while the producer keeps emitting it")
        assert _edges(rebuilt, rel) == set(), (
            "a rebuild minted the no-self-edge phantom (E2E-11.6)")
    finally:
        rebuilt.close()


def test_the_no_self_edge_guard_is_unchanged_for_the_DERIVABLE_family(edge_sdk):
    """Anchor: the widen is scoped, not a blanket.

    `aboutPoint` is snapshot-derivable, so its guard arm emits the delete-only
    descriptor for the ORIGINAL reason (pass-2 re-mints the phantom at old from
    the point's snapshot). Asserting it here means a future narrowing of the
    emission back to one family reds on the other, not silently.
    """
    sdk, journal, _tmp = edge_sdk
    ids = _world(sdk)
    assert sdk._proj.create_about_edge(ids["old"], ids["new"], "aboutPoint")
    sdk._supersede_point(ids["old"], ids["new"])
    reps = [r for r in _repoints(journal)
            if r.get("edge_type") == "aboutPoint"]
    assert len(reps) == 1 and reps[0].get("delete_only") is True, reps
    assert reps[0]["tgt"] == ids["new"]
    assert reps[0]["target_label"] == "Point"


@pytest.mark.parametrize("rel", FAMILY)
def test_a_supersede_CHAIN_lands_the_edge_on_the_terminal_point(edge_sdk, rel):
    """The shared MOVE machinery, exercised through the new addressing.

    One descriptor per hop, each landing at the successor ITS OWN supersede
    named, so the edge ends at the terminal point on both routes exactly as live
    left it — the property `_structural_repoint_statements`' "ONE HOP, not
    `_final(src)`" clause exists for. The family only changes how the TARGET is
    addressed, so this leg asserts the addressing did not disturb the hop rule.
    """
    sdk, journal, tmp_path = edge_sdk
    x = sdk._create_point("claim", "x", pointKind="statement")["id"]
    y = sdk._create_point("claim", "y", pointKind="statement")["id"]
    z = sdk._create_point("claim", "z", pointKind="statement")["id"]
    target = sdk._create_point("claim", "t", pointKind="statement")["id"]
    assert sdk._create_edge(rel, x, target)["created"] is True
    sdk._supersede_point(x, y)
    sdk._supersede_point(y, z)

    live = _edges(sdk._proj, rel)
    assert live == {(z, target)}, live
    srcs = [r["src"] for r in _repoints(journal) if r.get("edge_type") == rel]
    assert srcs == [x, y], (
        f"{rel}: a chain must journal ONE descriptor PER HOP ({srcs}) — "
        "collapsing onto the terminal point is the shape #10139 round 4 fixed")
    rebuilt = FalkorProjection(str(tmp_path / "rebuilt.db"))
    try:
        rebuilt.rebuild_all(str(tmp_path), confirm_destructive=True)
        assert _edges(rebuilt, rel) == live
    finally:
        rebuilt.close()


@pytest.mark.parametrize("rel", FAMILY)
def test_the_TARGET_is_not_hopped_to_its_own_successor(edge_sdk, rel):
    """⛔ #9836 review (P2): the pass-2b ROUTING gate, given real coverage.

    Routing this family on `STRUCTURAL_REPOINT_RELS` instead of the derivable set
    was load-bearing and UNTESTED: with the gate reverted, this leg rebuilds the
    edge at the target's OWN SUCCESSOR while live holds it at the target.

    Why, exactly — the divergence the gate prevents is the DIRECT leg's hop, NOT a
    label mismatch (an earlier comment claimed the latter, and that claim is
    measurably false: the direct leg's endpoints go through the #8622
    label-agnostic sweep, so an Object- or Event-targeted `wasDerivedFrom`
    resolves there too). The direct leg resolves BOTH endpoints through
    `_final(...)` — the terminal node of the supersede chain — before it MERGEs.
    Live does NOT hop the target: 2b's transfer MERGEs onto the node the edge
    points at. So once the TARGET has itself been superseded, the direct leg
    rebuilds `new -> t2` where live holds `new -> t1`.
    """
    sdk, journal, tmp_path = edge_sdk
    ids = _world(sdk)
    t2 = sdk._create_point("claim", "target successor", pointKind="statement")["id"]
    assert sdk._create_edge(rel, ids["old"], ids["target"])["created"] is True
    # The TARGET retires FIRST, so its successor is exactly the node the direct
    # leg's `_final(tgt)` would hop to if this descriptor reached it.
    sdk._supersede_point(ids["target"], t2)
    sdk._supersede_point(ids["old"], ids["new"])

    live = _edges(sdk._proj, rel)
    assert live == {(ids["new"], ids["target"])}, (
        f"live = {live} — the transfer must land on the target AS IT IS, never on "
        "the target's own successor")
    reps = [r for r in _repoints(journal) if r.get("edge_type") == rel]
    assert len(reps) == 1 and reps[0]["tgt"] == ids["target"], reps

    rebuilt = FalkorProjection(str(tmp_path / "rebuilt.db"))
    try:
        rebuilt.rebuild_all(str(tmp_path), confirm_destructive=True)
        assert _edges(rebuilt, rel) == live, (
            f"{rel}: journal-rebuild = {sorted(_edges(rebuilt, rel))} but live = "
            f"{sorted(live)} — the descriptor took the DIRECT leg, which hops the "
            "target to `_final(tgt)` and never lands where live landed")
    finally:
        rebuilt.close()


def test_a_rel_the_supersede_does_not_move_is_untouched(edge_sdk):
    """The family is a SUBSET of the transfer set; `related` is a documented
    non-transferable rel (#5025, ONTOLOGY §3.2), so it stays at the old point on
    BOTH routes.

    Anchor for the census: this is what "a rel supersede never moves" looks like.
    An earlier revision used `dependsOn` here; #18001 made every declared
    structural predicate except `related`/`tests`/`hasMember` transfer, so the
    non-moved anchor moved to the rel whose contract pins it.
    """
    sdk, journal, tmp_path = edge_sdk
    ids = _world(sdk)
    assert sdk._create_edge("related", ids["old"], ids["target"])["created"]
    sdk._supersede_point(ids["old"], ids["new"])

    live = _edges(sdk._proj, "related")
    assert live == {(ids["old"], ids["target"])}, live
    assert [r for r in _repoints(journal)
            if r.get("edge_type") == "related"] == []
    rebuilt = FalkorProjection(str(tmp_path / "rebuilt.db"))
    try:
        rebuilt.rebuild_all(str(tmp_path), confirm_destructive=True)
        assert _edges(rebuilt, "related") == live
    finally:
        rebuilt.close()


# ════════════════════════════════════════════════════════════════════════════
# 2. The record half: the descriptor is a MOVE, addressed by id
# ════════════════════════════════════════════════════════════════════════════


def _descriptor(rel="wasDerivedFrom", *, src="p1", tgt="tp-9836",
                target_label="Point", **extra):
    return {"type": "DirectEdgeRepoint", "ts": "T",
            "id": f"{src}->p2:{rel}:{tgt}",
            "src": src, "tgt": tgt, "target_label": target_label,
            "edge_type": rel, **extra}


@pytest.mark.parametrize("rel", FAMILY)
def test_the_record_applies_the_descriptor_as_a_MOVE(rel):
    """DELETE at the superseded point + INSERT at the successor — two halves.

    ONE mutation for the family, shared with the derivable set: the descriptor
    is a MOVE, and the only thing that differs is how the target is addressed.
    A single statement here is the plain-upsert defect #10244 retired (it would
    ADD the successor row and LEAVE the old one on a family whose old row the
    graph has already deleted).
    """
    statements = rp.mutations_for(_descriptor(rel), org_id="o", graph_id="g")
    assert len(statements) == 2, statements
    delete, insert = statements[0].sql, statements[1].sql
    assert "DELETE FROM public.relation" in delete
    assert "INSERT INTO public.relation" in insert
    assert "WITH RECURSIVE succ" in delete and "WITH RECURSIVE succ" in insert
    # The destination is the record's own successor chain — the descriptor
    # carries no successor, and must not start to.
    assert "superseded_by" in delete
    assert "new_id" not in delete + insert
    assert insert.rstrip().endswith("DO NOTHING")
    # ... and the target is resolved by the descriptor's LABEL against the node's
    # own id — the label is BOUND (never interpolated) and it is the value the
    # descriptor carried, so an Object target files as Object. A hardcoded
    # 'Point' would land NO row for an Object target while the graph moved the
    # edge.
    assert "Point" in statements[1].params, statements[1].params
    assert rel in statements[1].params, statements[1].params
    assert "target_label" not in insert, insert


@pytest.mark.parametrize("label,column", [
    ("Point", "node_key"),
    ("Object", "node_key"),
    ("Subject", "node_key"),
    ("Source", "node_key"),
])
def test_the_target_is_resolved_by_the_labels_own_canonical_key(label, column):
    """The id-addressed arm delegates to `_endpoint_resolution` (one rule).

    `relation.tgt_key` is a composite FK into `node_identity`, so the endpoint
    must be filed by the label's CANONICAL key, which is `node_key` for every
    label here: the schema pins `node_key = id` (#9881 Object/Subject, #15735
    Source), so the indexed primary key answers the same identity. A restated
    resolution here would be a second rule for the same fact.
    ⛔ The Source case is matched on `node_key` ALONE — an exact identity match
    with no `OR`/union that could resolve a descriptor onto another row.
    """
    sql, params = rp._structural_target_resolution(
        "o", "g", label, "wasDerivedFrom", "tp-9836", "tgt", by_id=True)
    assert f"{column} = %s" in sql, sql
    assert params == ["o", "g", "tp-9836"], params
    # The graph's twin match — same label, same key — so one descriptor cannot
    # resolve onto two different nodes.
    assert sql.count("%s") == 3
    if label == "Source":
        # ONE key predicate, and it is `node_key` (org + graph + key = 3 binds).
        # The Source descriptor is matched on `node_key` alone — an exact
        # identity match with no `OR`/union.
        assert sql.count(" = %s") == 3, sql
        assert " OR " not in sql, sql
        assert "node_key = %s" in sql, sql


def test_an_unaddressable_label_is_a_no_move():
    """A label the arm cannot address writes NOTHING — the graph's `continue`.

    The graph's replay leg SKIPS such a descriptor (`continue`, with a warning);
    the record must SKIP it too. ⛔ The assertion is the CONSEQUENCE, not the
    helper's return value: `_structural_repoint_statements` returning `None`
    still fell through `_declared_mutations` into the plain upsert, which has no
    superseded-endpoint gate — so the row landed AT the retired point (or, for a
    label outside the node vocabulary, the whole journal record was refused with
    `RecordProjectionError`). Skip-vs-raise is not "agree on the miss".
    """
    # (a) a label outside the addressable set — the shape the graph warns on
    unknown = _descriptor("wasDerivedFrom", tgt="https://x.test/d",
                          target_label="Tag")
    assert rp._structural_repoint_statements("o", "g", unknown) == []
    # pre-fix this raised `RecordProjectionError` (the label is not a record
    # node label), so the assertion below is not vacuous.
    assert rp.mutations_for(unknown, org_id="o", graph_id="g") == []
    # (b) no label at all — pre-fix the plain upsert wrote a row at `src`, the
    # SUPERSEDED point, which is the `live != record-rebuild` divergence itself.
    unlabelled = _descriptor("wasDerivedFrom")
    unlabelled["target_label"] = None
    assert rp._structural_repoint_statements("o", "g", unlabelled) == []
    assert rp.mutations_for(unlabelled, org_id="o", graph_id="g") == []


def test_a_label_outside_the_addressable_set_is_a_REFUSAL_not_a_guess():
    """Reaching the resolver with a bad label fails LOUD (the vocabulary pin).

    The caller validates the label too, so this can only be reached by a
    vocabulary change that did not reach the arm; a silent fallback would file
    the row under a label the fold never resolved.
    """
    with pytest.raises(rp.RecordProjectionError):
        rp._structural_target_resolution(
            "o", "g", "DropTable", "wasDerivedFrom", "x", "", by_id=True)


# ════════════════════════════════════════════════════════════════════════════
# 3. The contracts: one vocabulary, mirrored and pinned (no drift either way)
# ════════════════════════════════════════════════════════════════════════════


def test_the_writer_still_transfers_exactly_the_families_we_claim():
    """The writer's transfer set IS the union of the two families — total.

    A rel added to the writer's transfer set without being classified into one
    of the two families is the #9836 defect repeating one rel over: the 2b leg
    MOVES it live and `supersede_point`'s `if derivable: … elif rel in
    ID_ADDRESSED_STRUCTURAL_RELS:` emits NOTHING for it. So the classification
    is pinned against the WRITER's set by EQUALITY, not by a subset — a subset
    assertion (and a restatement of `STRUCTURAL_REPOINT_RELS`'s own definition,
    which the union line below is) stays green while a ninth rel transfers and
    journals nothing.
    """
    assert frozenset(SUPERSEDE_STRUCTURAL_RELS) == STRUCTURAL_REPOINT_RELS, (
        "a rel the writer TRANSFERS but neither family classifies is #9836 one "
        "rel over: live moves it and no descriptor is emitted")
    # The parametrized behaviour legs cover the two original representatives;
    # the full family is pinned to the DECLARED structural vocabulary (#18001).
    assert set(FAMILY) <= set(ID_ADDRESSED_STRUCTURAL_RELS)
    for _rel in ("aboutAction", "aboutSource", "references", "consideredIn",
                 "selectedIn", "dependsOn", "hasPart", "wasDerivedFrom"):
        assert _rel in ID_ADDRESSED_STRUCTURAL_RELS, _rel
    assert not (ID_ADDRESSED_STRUCTURAL_RELS & DERIVABLE_STRUCTURAL_RELS), (
        "a rel cannot be snapshot-derivable AND id-addressed: the derivable set "
        "is the resurrection set, and the replay's delete-leg reasons about it")
    assert STRUCTURAL_REPOINT_RELS == (
        DERIVABLE_STRUCTURAL_RELS | ID_ADDRESSED_STRUCTURAL_RELS)


def test_the_record_mirrors_the_folds_own_rel_set_and_labels():
    """Both directions, so neither side can drift silently.

    `record_projection` restates these constants for the STANDALONE reason every
    other constant in that block is (the PGlite harness loads the module without
    the package), so the pin is what keeps the restatement honest.
    """
    assert rp._ID_ADDRESSED_STRUCTURAL_RELS == ID_ADDRESSED_STRUCTURAL_RELS
    assert rp._ID_ADDRESSED_TARGET_ADDRESSING == ID_ADDRESSED_TARGET_ADDRESSING
    # Both sweeps now name the same five labels: the four epistemic labels plus
    # `:Source` (addressed by its canonical `id` on both routes).
    assert frozenset(
        {"Point", "Subject", "Object", "Event", "Source"}
    ) == RECORD_ADDRESSABLE_EDGE_LABELS
    assert set(ID_ADDRESSED_TARGET_ADDRESSING) == RECORD_ADDRESSABLE_EDGE_LABELS


def test_the_label_order_is_the_folds_sweep_order():
    """Point-first, and the SAME tuple the fold sweeps.

    A multi-labelled node must resolve to one label on the write, the transfer
    and both replay routes; two orders would let them disagree.
    """
    from tortoise.live import EPISTEMIC_LABELS

    assert EPISTEMIC_LABEL_ORDER == EPISTEMIC_LABELS
    assert set(EPISTEMIC_LABEL_ORDER) | {"Source"} == RECORD_ADDRESSABLE_EDGE_LABELS


def test_the_label_order_is_the_WRITE_resolvers_order_too():
    """⛔ The emitted `target_label` must be the label the MINT already used.

    A node carrying more than one epistemic label is resolved by the FIRST
    branch that matches (`_resolve_entity`'s `LIMIT 1` UNION, one row per
    branch, deduped by identity), so the class-4 mint journals the edge with
    THAT branch's label — while the 2b repoint writes its own. If the two orders
    disagreed, the repoint's DELETE (keyed on the descriptor's `tgt_label`, part
    of `relation`'s primary key) would miss the row the creation landed and the
    INSERT would add a SECOND row at the successor: one edge, two record rows,
    and a `live != record-rebuild` divergence reachable only through this order.
    Pinned here because nothing else in the tree ties the two tuples together.
    """
    from tortoise.live import EPISTEMIC_LABELS
    from tortoise.projection import FalkorProjection

    # The resolver's epistemic branches, in ITS order, deduped (Source appears
    # twice but is not an epistemic label; nothing else repeats).
    resolved = [label for label, _prop in FalkorProjection._RESOLVE_BRANCHES
                if label in EPISTEMIC_LABELS]
    assert tuple(dict.fromkeys(resolved)) == EPISTEMIC_LABEL_ORDER, (
        f"the write resolver's label order {tuple(dict.fromkeys(resolved))} is "
        f"not the repoint's {EPISTEMIC_LABEL_ORDER} — a multi-labelled node "
        "would be journalled under one label and repointed under another")


def test_id_addressed_target_picks_the_labels_own_key():
    """`id_addressed_target` picks the label and the key THAT LABEL is filed by.

    Measured directly, because a label/key mismatch is the one failure mode this
    family can have that still lands a row: `#9972`-with-a-different-spelling.
    """
    subject = {"id": "sub-1", "name": "Alice"}
    assert id_addressed_target(["Subject"], subject) == ("Subject", "sub-1")
    assert id_addressed_target(["Point", "Event"], {"id": "x"}) == ("Point", "x")
    # ⛔ #15734: an Event is keyed by its `id`, like every other canonical
    # label. `eventId` is the mirrored read alias — a property, never the key —
    # so a node carrying both answers with `id` even when they disagree.
    guarded = {"id": "cand-4a94ebe5", "eventId": "cand-4a94ebe5"}
    assert id_addressed_target(["Event"], guarded) == ("Event", "cand-4a94ebe5")
    # An Event an OLDER build minted with `eventId` only (no `id`) is
    # unaddressable on this route until `_heal_event_identity` has rewritten it
    # — SKIP, never a descriptor keyed on a property the record does not key on.
    assert id_addressed_target(["Event"], {"eventId": "cand"}) is None
    # A `:Source` is addressed by its `id` (with a `url` fallback for a
    # pre-#15735 node) — NOT declined (review P1: "not addressable by id" is
    # not "not addressable").
    assert id_addressed_target(["Source"], {"id": "s1", "url": "u"}) == ("Source", "s1")
    assert id_addressed_target(["Source"], {"url": "u"}) == ("Source", "u")
    # An epistemic label wins over a co-resident Source label, in the fold's own
    # order — the same first-wins rule the 2a-DIRECT transfer applies.
    assert id_addressed_target(["Source", "Point"],
                               {"id": "x", "url": "u"}) == ("Point", "x")
    assert id_addressed_target(["Point"], {}) is None
    assert id_addressed_target([], {"id": "x"}) is None


def test_the_identity_property_is_the_labels_CANONICAL_one():
    """⛔ The key must be the identity BOTH routes already agree on.

    `ID_ADDRESSED_TARGET_ADDRESSING` decides two things at once — the property the
    graph's replay matches and the value the record resolves — so a row that
    disagreed with the tree's canonical identity tables would put one descriptor
    on two different nodes. Pinned to the two existing authorities rather than
    restated from memory: the fold's `_CANONICAL_ENTITY_ID_PROPS` (every label
    → `id`, including `Source` since #15702 slice 2 / #15735) and the record's
    own Event key (`NODE_TABLES['event']` keys on `id` since #15734, which
    `node_key` mirrors under `chk_event_node_key_is_contract_key`).

    The map equals `RECORD_ADDRESSABLE_EDGE_LABELS`: `:Source` is addressed by
    its `id` (matched on `node_key` since #15735) on both routes.
    """
    from tortoise.projection import _CANONICAL_ENTITY_ID_PROPS

    canonical = dict(_CANONICAL_ENTITY_ID_PROPS)
    assert set(ID_ADDRESSED_TARGET_ADDRESSING) == RECORD_ADDRESSABLE_EDGE_LABELS
    for label, prop in ID_ADDRESSED_TARGET_ADDRESSING.items():
        if label == "Source":
            continue  # not an epistemic node; its own addressing is pinned by #15735
        assert prop == canonical[label], (
            f"{label} is addressed by {prop!r} here and by {canonical[label]!r} in "
            "the fold's own identity table — one of the two replay routes would "
            "resolve a different node")
    # The record half of the same fact: the Event key column is `id` (#15734),
    # and the resolver still matches the row on `node_key`, which the schema
    # pins to it.
    assert ID_ADDRESSED_TARGET_ADDRESSING["Event"] == "id"
    assert rp.NODE_TABLES["event"] == ("Event", "id")
    assert rp._ENTITY_MATCH_COLUMNS["event"] == ("node_key",)


# ════════════════════════════════════════════════════════════════════════════
# 4. The `Event` target: its identity is `eventId`, and the tree can mint TWO
#    Events that share one `id` (review finding 3)
# ════════════════════════════════════════════════════════════════════════════


def _guarded_meeting_events(sdk, candidate: str, files) -> list[str]:
    """Build the shape with the tree's OWN producer, not a hand-written fixture.

    `entities._event_guarded_merge` is the only live writer that can give two
    distinct Events the SAME `id`: statement (1) MERGEs `{eventId: candidate}` and
    writes `id = candidate` into the props, and the SUFFIX branch (3) MERGEs
    `{eventId: <candidate>-<sha8>}` while those props still carry `id =
    candidate`. `_upsert_event(..., guard=True, guard_source_file=…)` is exactly
    how the meeting ingest path reaches it, so driving it keeps this fixture
    honest — a raw `MERGE` here would be this test inventing the shape it then
    asserts about.

    Returns the resolved `eventId`s, read back from the graph.
    """
    for sf in files:
        sdk._proj._upsert_event(
            {
                "eventId": candidate,
                "eventKind": "meeting",
                "source_file": sf,
                "name": f"meeting {sf}",
                "startedAt": "2026-10-25T03:00:00Z",
            },
            guard=True,
            guard_source_file=sf,
        )
    return sorted(
        row[0] for row in sdk._proj.g.query(
            "MATCH (e:Event) RETURN e.eventId").result_set)


def test_the_guarded_meeting_shape_gives_each_event_its_own_id(edge_sdk):
    """The guarded writer is driven for real, and each Event names itself.

    The review's finding 3 (pre-#15734) was that this shape gave BOTH Events the
    same `id`, which made an `id`-keyed descriptor ambiguous and pointed the two
    replay routes at different nodes. #15734 fixed the WRITER — `id` and
    `eventId` both follow the RESOLVED id — so the premise of that argument is
    gone and this leg asserts the invariant that replaced it: the guarded
    writer's output is addressable by `id`, one node per id, and every node's two
    identity properties agree.
    """
    sdk, _journal, _tmp = edge_sdk
    _world(sdk)  # materialises the projection
    ids = _guarded_meeting_events(sdk, "evt-cand-9836",
                                 ["/caps/a.jsonl", "/caps/b.jsonl"])
    assert len(ids) == 2, ids
    assert len(set(ids)) == 2
    rows = sdk._proj.g.query(
        "MATCH (e:Event) RETURN e.id, e.eventId").result_set
    assert {row[0] for row in rows} == set(ids), (
        "each guarded Event must carry its OWN resolved id as `id` — a shared "
        f"`id` is the split-brain #15734 removed ({rows})")
    assert all(row[0] == row[1] for row in rows), (
        f"id and eventId must agree on every Event ({rows})")
    # One node per id, and each descriptor resolves to its own — the invariant
    # the id arm relies on.
    internals = set()
    for eid in ids:
        assert len(sdk._proj.g.query(
            "MATCH (x:Event {id:$i}) RETURN ID(x)",
            params={"i": eid}).result_set) == 1, eid
        resolved = resolve_structural_target(
            sdk._proj.g, "Event", eid, "wasDerivedFrom", by_id=True)
        assert resolved is not None, (
            f"{eid}: the id-addressed arm resolved NOTHING for a node the live "
            "writer produced")
        assert resolved["logical"] == eid
        internals.add(resolved["internal"])
    assert len(internals) == 2, internals


def test_an_event_target_keeps_its_OWN_node_across_the_rebuild(edge_sdk):
    """`live == journal-rebuild` when the target is an Event of that shape.

    Both Events are targets of one `wasDerivedFrom` edge; the transfer is
    expected to move BOTH edges to the successor and the journal to carry one
    descriptor per target, keyed by that target's own `eventId`.

    ⚠️ SCOPE, stated: the journal carries the two `EventRecorded` records with the
    RESOLVED ids (which is what the meeting path emits), so the REBUILT Events
    carry `id == eventId` — the guarded live shape (`id` fixed at the candidate)
    is a live-only artefact of the suffix MERGE and is not reproduced by a
    rebuild of the plain arm. The comparison below is therefore
    `(successor, target eventId)`, which is the identity this family is about;
    comparing the Events' `id` property would be measuring that pre-existing,
    unrelated divergence instead.
    """
    sdk, journal, tmp_path = edge_sdk
    ids = _world(sdk)
    resolved = _guarded_meeting_events(sdk, "evt-cand-9836",
                                      ["/caps/a.jsonl", "/caps/b.jsonl"])
    assert len(resolved) == 2, resolved
    for eid in resolved:
        # The meeting ingest path journals the RESOLVED id, so the rebuild has
        # both Events and the descriptors have something to resolve.
        sdk._emit_event("EventRecorded", id=eid, eventId=eid,
                        eventKind="meeting", name=f"meeting {eid}")
        assert sdk._create_edge("wasDerivedFrom", ids["old"], eid)["created"]

    def by_event(p):
        return {(row[0], row[1]) for row in p.g.query(
            "MATCH (s)-[r:wasDerivedFrom]->(t) RETURN s.id, t.eventId").result_set}

    before = by_event(sdk._proj)
    assert before == {(ids["old"], eid) for eid in resolved}, before

    sdk._supersede_point(ids["old"], ids["new"])
    live = by_event(sdk._proj)
    assert live == {(ids["new"], eid) for eid in resolved}, (
        f"live = {sorted(live)} — the transfer must move BOTH edges, one per "
        "Event target")

    reps = [r for r in _repoints(journal) if r.get("edge_type") == "wasDerivedFrom"]
    assert sorted(r["tgt"] for r in reps) == resolved, (
        f"the descriptors name {[r['tgt'] for r in reps]} but the targets are "
        f"{resolved} — keyed on `id` BOTH descriptors would name the candidate and "
        "one of the two Events would lose its edge at rebuild")
    assert {r["target_label"] for r in reps} == {"Event"}

    rebuilt = FalkorProjection(str(tmp_path / "rebuilt.db"))
    try:
        rebuilt.rebuild_all(str(tmp_path), confirm_destructive=True)
        assert by_event(rebuilt) == live, (
            "the journal rebuild did not reproduce the move for EVERY target "
            "Event — the id-addressed arm resolved fewer nodes than live moved")
    finally:
        rebuilt.close()


def test_the_skip_gates_own_justification_names_the_THIRD_family():
    """The comment above `_supersede_took_this_edge`'s call is the ARGUMENT.

    It is the skip gate for the `DirectEdgeCreated` fold, and its reasoning is
    what stops the next lane from narrowing `_supersede_moved_rels()` back to the
    derivable set: "the premise is TRUE for exactly N families" is the licence
    for skipping the re-creation. It said **two** families and "2b's
    `structural_rels` loop emits a repoint only `if derivable`" — the exact
    sentence this family retires, and the opposite of the `⚠️ WAS a residual`
    paragraph 13 lines below it in the same block. A reader who believes the
    retired half concludes that `aboutAction`/`wasDerivedFrom` fall in "it is
    FALSE for every other rel … 2b never touches them" and must be replayed at
    the OLD point — the phantom-at-a-dead-point shape `E2E-11.6` forbids, i.e.
    #9836 re-opened from the documentation.

    Non-vacuity: the retired clause is present in the pre-fix source (`a repoint
    only ``if derivable``), so this reds on it; it is pinned as PROSE on purpose —
    the finding is that the code was right and its written argument was wrong, so
    no behavioural leg can see it. It survived two review rounds before this pin.
    """
    src = (_ROOT / "tortoise/projection/__init__.py").read_text(encoding="utf-8")
    marker = "# A SUPERSEDED endpoint OF A RELATION SUPERSEDE ACTUALLY MOVED."
    assert marker in src, (
        "the skip gate's argument block moved or was deleted — re-anchor this pin "
        "on the comment that now carries the argument, do not drop it")
    block = src[src.index(marker):]
    block = block[:block.index("labels: dict[str, str] = {}")]
    # The block is COMMENT WRAPPED at ~78 cols, so a phrase can straddle a line
    # break; a raw `in` on the block is vacuous for exactly the sentence this pin
    # exists for (measured: "emits a repoint only" is split across two lines in
    # the pre-fix text, so the un-normalised check read GREEN on it). Join the
    # comment bodies into one line before asking.
    prose = " ".join(
        ln.strip().lstrip("#").strip() for ln in block.splitlines())
    assert "emits a repoint only" not in prose, (
        "the justification still says 2b emits a repoint ONLY for the derivable "
        "set — that is the sentence #9836 retires (the loop's second arm emits for "
        "ID_ADDRESSED_STRUCTURAL_RELS), and in this block it contradicts the "
        "`⚠️ WAS a residual` paragraph below it")
    assert "ID_ADDRESSED_STRUCTURAL_RELS" in block, (
        "the justification does not name the third family, so its 'premise is "
        "TRUE for exactly N families' argument is false about the one family this "
        "module exists for")
    assert "STRUCTURAL_REPOINT_RELS" in block, (
        "the block never ties the three families to the set the replay gate reads "
        "(`STRUCTURAL_REPOINT_RELS`), which is the union it should name")
