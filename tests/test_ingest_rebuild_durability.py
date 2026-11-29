"""Epic #902 A10 (issue #1048) — rebuild durability suite.

Plan §8.6 A10 + E2E-6.4 legs: every bundle-created artifact survives
rebuild_all with its semantics intact. This slice covers the operator
direction/label replay SET (cycle-22/23 P1 fix) + the exactly-once
post-rebuild resubmission + the EP-equality leg.

The wipe-after-parse + line-tolerance ordering pins and the S13/S15
rebuild-semantics split are covered by epic #900's T12 suite
(tests/test_index_restore.py) — the shared machinery.
"""
from __future__ import annotations

import os
from pathlib import Path

import pytest

from tortoise.sdk import TortoiseSDK


def _count(g, cypher: str, params: dict | None = None) -> int:
    return g.query(cypher, params=params or {}).result_set[0][0]


@pytest.fixture
def a10(tmp_path):
    """(db, events_dir, sdk) with the journal wired."""
    db = os.path.join(str(tmp_path), "a10.db")
    events = tmp_path / "events"
    events.mkdir()
    sdk = TortoiseSDK(db, event_log_path=str(events / "events.jsonl"))
    yield db, events, sdk
    sdk.close()


def _rebuild(sdk, events_dir: Path) -> None:
    sdk._get_proj().rebuild_all(str(events_dir), confirm_destructive=True)


# ═══════════════════════════════════════════════════════════════════════
# E2E-6.4 (ii): operator direction/label survive rebuild (cycle-22/23)
# ═══════════════════════════════════════════════════════════════════════

def test_a10_operator_direction_label_survive_rebuild(a10):
    """E2E-6.4 (ii) cycle-23: post-rebuild operator `direction`/`label` equal
    the pre-rebuild values for a LABELED AND a UNIDIRECTIONAL operator (the
    A10 replay-SET extension — previously the fixed SET list dropped them →
    direction=NULL + label=NULL)."""
    db, events, sdk = a10  # noqa: RUF059
    pa = sdk._create_point("statement", "A")["id"]
    pb = sdk._create_point("statement", "B")["id"]
    pc = sdk._create_point("statement", "C")["id"]
    labeled = sdk._create_operator("IMPL", pa, [pb], label="supports")["id"]
    unidir = sdk._create_operator("NAND", pa, [pc], direction="unidirectional")["id"]
    g = sdk._get_proj().g
    pre = {
        labeled: g.query("MATCH (o:Point {id:$p}) RETURN o.direction, o.label",
                         params={"p": labeled}).result_set[0],
        unidir: g.query("MATCH (o:Point {id:$p}) RETURN o.direction, o.label",
                        params={"p": unidir}).result_set[0],
    }
    _rebuild(sdk, events)
    for pid, (dir_pre, label_pre) in pre.items():
        post = g.query("MATCH (o:Point {id:$p}) RETURN o.direction, o.label",
                       params={"p": pid}).result_set[0]
        assert post[0] == dir_pre, f"direction drift for {pid}: {post[0]} != {dir_pre}"
        assert post[1] == label_pre, f"label drift for {pid}: {post[1]} != {label_pre}"
    assert pre[labeled][0] == "bidirectional" and pre[labeled][1] == "supports"
    assert pre[unidir][0] == "unidirectional" and pre[unidir][1] is None


def test_a10_post_rebuild_resubmission_exactly_once(a10):
    """E2E-6.4 (ii) cycle-23: post-rebuild resubmission is exactly-once for a
    LABELED operator variant AND a UNIDIRECTIONAL variant — the strict-matching
    builders dedup-hit their own run-1 operators (a duplicate = the exactly-once
    P1 class the cycle-17 clause correction closed, reopened by rebuild prop
    loss)."""
    db, events, sdk = a10  # noqa: RUF059
    bundle_l = {
        "points": [
            {"ref": "pA", "kind": "statement", "content": "A supports B"},
            {"ref": "pB", "kind": "statement", "content": "B"},
        ],
        "connections": [{"from": "pA", "to": "pB", "operator": "IMPL",
                         "label": "supports", "reify": True}],
    }
    bundle_u = {
        "points": [
            {"ref": "pA", "kind": "statement", "content": "A attacks B"},
            {"ref": "pB", "kind": "statement", "content": "B"},
        ],
        "connections": [{"from": "pA", "to": "pB", "operator": "NAND",
                         "direction": "unidirectional", "reify": True}],
    }
    first_l = sdk._ingest(bundle_l)
    first_u = sdk._ingest(bundle_u)
    g = sdk._get_proj().g
    assert _count(g, "MATCH (o:Point {is_operator:true}) RETURN count(o)") == 2
    _rebuild(sdk, events)
    # post-rebuild resubmission → dedup hits (exactly-once), no duplicates
    second_l = sdk._ingest(bundle_l)
    second_u = sdk._ingest(bundle_u)
    assert _count(g, "MATCH (o:Point {is_operator:true}) RETURN count(o)") == 2
    assert second_l["deduped"]["connections"] == 1
    assert second_u["deduped"]["connections"] == 1
    assert second_l["ids"]["connections"][0] == first_l["ids"]["connections"][0]
    assert second_u["ids"]["connections"][0] == first_u["ids"]["connections"][0]


def test_a10_post_rebuild_ep_direction_semantics_preserved(a10):
    """E2E-6.4 (ii) cycle-23: a UNIDIRECTIONAL operator does not silently flip
    to bidirectional after rebuild — the direction the EP factor-extraction
    reads (ep.py coalesce(r.direction,'bidirectional')) is preserved."""
    db, events, sdk = a10  # noqa: RUF059
    pa = sdk._create_point("statement", "A")["id"]
    pb = sdk._create_point("statement", "B")["id"]
    op = sdk._create_operator("NAND", pa, [pb], direction="unidirectional")["id"]
    g = sdk._get_proj().g
    _rebuild(sdk, events)
    d = g.query("MATCH (o:Point {id:$p}) RETURN o.direction",
                params={"p": op}).result_set[0][0]
    assert d == "unidirectional", f"operator flipped to {d!r} after rebuild"


# ═══════════════════════════════════════════════════════════════════════
# E2E-6.4(i): the CONTENT+KIND fallback scan (cycle-17/18 mechanism)
# ═══════════════════════════════════════════════════════════════════════

def test_a10_content_kind_fallback_dedups_hash_less_sibling(a10):
    """E2E-6.4(i) unit slice: a mid-function crash leaves a live Point
    WITHOUT content_hash (the dedup key) — the content-hash MATCH misses, but
    the CONTENT+KIND FALLBACK SCAN (hash-less sibling detection) makes the
    retry dedup to EXACTLY ONE point (same id, never a permanent duplicate)."""
    db, events, sdk = a10  # noqa: RUF059
    g = sdk._get_proj().g
    # simulate the crash partial: a live hash-less Point (content + kind set)
    content = "crash-partial-content"
    g.query(
        "CREATE (n:Point {id:'crash-partial', content:$c, pointKind:'statement', "
        "is_operator:false, status:'live'})",
        params={"c": content})
    # create_point(dedup=True) with the same content+kind → the fallback finds
    # the hash-less sibling → SAME id, no second point
    p = sdk._create_point("statement", content, dedup=True)
    assert p["id"] == "crash-partial"
    assert _count(g, "MATCH (n:Point {content:$c}) RETURN count(n)",
                  {"c": content}) == 1


def test_a10_post_rebuild_fallback_dedups_unpatched_resubmission(a10):
    """E2E-6.4(i) post-rebuild leg (CYCLE-23 nit-fix): a hash-less partial
    SURVIVES rebuild content-intact (the #548 snapshot synthesis); #2795 now
    also RECOMPUTES its content_hash from the replayed content (the old
    closed writer left it NULL), so an UNPATCHED resubmission dedups via the
    primary hash MATCH (exactly-once preserved either way).

    #2958 review: because the recompute now lets the FIRST resubmission hit
    the primary hash MATCH, this test re-opens the CONTENT+KIND FALLBACK leg
    explicitly below (force the partial back to its hash-less crash state and
    resubmit) — otherwise the fallback scan would no longer be exercised on
    the post-rebuild path at all."""
    import hashlib
    db, events, sdk = a10  # noqa: RUF059
    g = sdk._get_proj().g
    content = "post-rebuild-partial"
    g.query(
        "CREATE (n:Point {id:'pr-partial', content:$c, pointKind:'statement', "
        "is_operator:false, status:'live'})",
        params={"c": content})
    _rebuild(sdk, events)
    # the partial exists post-rebuild, content intact, and #2795 derives the
    # hash from the replayed content (was NULL under the closed writer)
    row = g.query("MATCH (n:Point {id:'pr-partial'}) RETURN n.content, "
                  "n.content_hash").result_set[0]
    assert row[0] == content
    assert row[1] == hashlib.sha256(content.encode()).hexdigest()
    # unpatched resubmission → dedups to the SAME id via the PRIMARY hash MATCH
    p = sdk._create_point("statement", content, dedup=True)
    assert p["id"] == "pr-partial"
    assert _count(g, "MATCH (n:Point {content:$c}) RETURN count(n)",
                  {"c": content}) == 1
    # #2958 review: re-open the FALLBACK leg — force the crash-partial state
    # (hash-less) and resubmit; the content+kind scan must still dedup to the
    # SAME id (never a permanent duplicate).
    g.query("MATCH (n:Point {id:'pr-partial'}) SET n.content_hash = NULL")
    p2 = sdk._create_point("statement", content, dedup=True)
    assert p2["id"] == "pr-partial"
    assert _count(g, "MATCH (n:Point {content:$c}) RETURN count(n)",
                  {"c": content}) == 1


# ═══════════════════════════════════════════════════════════════════════
# #8499 / A10 #1048: the plain DIRECT edge survives rebuild
# ═══════════════════════════════════════════════════════════════════════
# `create_direct_edge` journals a `DirectEdgeCreated` descriptor on every
# write, but NOTHING folded it: the deferral #1048 named ("so every
# bundle-created artifact survives rebuild") and whose tracker chain
# (#2895 → #5048) closed WITHOUT landing it. So every operator-less direct
# edge was LOST by every rebuild — silently, because the ingest router had
# already been reifying Point↔Point (#8499) and the surviving producers are
# the explicit `create_direct_edge` surface and the Object↔Object carve-out.
#
# `create_direct_edge` is the deliberate "operator-less edge" API, so it keeps
# writing edges after the routing gate; this is the replay half that makes
# those edges survive. Its `SHAPE_EDGE_MESSAGE_MISS` exemption named this gap
# as its justification, so the fold retires that premise too.

def _direct_edge(sdk, a, b, rel="IMPL"):
    rows = sdk._get_proj().g.query(
        f"MATCH (x {{id:$a}})-[r:{rel}]->(y {{id:$b}}) "
        "RETURN r.direction, r.confidence, r.weight, r.label, r.batch_id",
        params={"a": a, "b": b}).result_set
    return list(rows[0]) if rows else None


def _direct_edge_count(sdk, a, b, rel="IMPL"):
    return _count(sdk._get_proj().g,
                  f"MATCH (x {{id:$a}})-[r:{rel}]->(y {{id:$b}}) RETURN count(r)",
                  {"a": a, "b": b})


def test_a10_direct_edge_survives_rebuild_all(a10):
    """The regression proper: create_direct_edge → rebuild_all → the edge is
    back WITH its attributes (the last-writer-wins attr SET replays)."""
    _, events, sdk = a10
    a = sdk._create_point("statement", "A implies B.")["id"]
    b = sdk._create_point("statement", "B.")["id"]
    sdk._create_direct_edge("IMPL", a, b, direction="unidirectional",
                           confidence=0.7, weight=0.4, label="supports",
                           batch_id="01BATCH0000000000000000000")

    before = _direct_edge(sdk, a, b)
    assert before is not None, "precondition: the live write created the edge"

    _rebuild(sdk, events)

    after = _direct_edge(sdk, a, b)
    assert after is not None, (
        "the plain DIRECT edge did not survive rebuild_all: the pass-2b "
        "`DirectEdgeCreated` fold did not re-create it — check "
        "`direct_edge_created_events` in projection/__init__.py"
    )
    assert after == before, (
        f"the rebuilt direct edge's attributes diverged from live: "
        f"{after} != {before}"
    )


def test_a10_direct_edge_is_exactly_once_after_rebuild(a10):
    """The MERGE-keyed replay is idempotent: a re-ingest after the rebuild
    dedups to the SAME edge (never a parallel one — EP's no-parallel-direct-
    edges contract)."""
    _, events, sdk = a10
    a = sdk._create_point("statement", "A implies B.")["id"]
    b = sdk._create_point("statement", "B.")["id"]
    sdk._create_direct_edge("IMPL", a, b)
    _rebuild(sdk, events)
    res = sdk._create_direct_edge("IMPL", a, b)
    assert res["created"] is False and res["deduped"] is True, res
    assert _direct_edge_count(sdk, a, b) == 1


def test_a10_object_object_direct_edge_survives_rebuild(a10):
    """#7902 label-agnostic endpoints: a direct IMPL/NAND may connect ANY two
    of :Point/:Subject/:Object/:Event, so the replay must resolve each
    endpoint by an id-anchored per-label sweep — a :Point-hardcoded fold would
    silently drop every Object↔Object edge (the defect the repoint leg's
    direct branch carried until #8622 widened it)."""
    _, events, sdk = a10
    oa = sdk._create_object("Widget A", "product")["id"]
    ob = sdk._create_object("Widget B", "product")["id"]
    sdk._create_direct_edge("IMPL", oa, ob, label="related-to")

    assert _direct_edge_count(sdk, oa, ob) == 1  # precondition
    _rebuild(sdk, events)
    assert _direct_edge_count(sdk, oa, ob) == 1, (
        "an Object↔Object direct edge was dropped by the rebuild — the "
        "created-fold is not label-agnostic (#7902)"
    )
    assert _direct_edge(sdk, oa, ob)[3] == "related-to"


# ══════════════════════════════════════════════════════════════════════
# #8622: the DirectEdgeRepoint TRANSFER is label-agnostic (#7902)
# ══════════════════════════════════════════════════════════════════════
# A direct IMPL/NAND may connect ANY two of :Point/:Subject/:Object/:Event
# (owner ruling #7813, landed for the write path by #7902). #8499's follow-up
# made the DirectEdgeCreated CREATION fold label-agnostic; the supersede
# transfer pair — the LIVE 2a-DIRECT leg (sdk.py) and its pass-2b REPLAY
# consumer (projection/__init__.py) — still hardcoded :Point on BOTH
# endpoints. Measured on that tree, a Point→Object direct edge was destroyed
# by ``supersede_point`` itself (the transfer MERGE matched zero rows, then
# the old edge was deleted) and the replay of its descriptor dropped it too,
# so the edge was gone from BOTH graphs — not (as first reported) live-only.
# Both legs are widened here, so live and replay agree on the transferred
# edge, which is the only state that keeps the durability promise.


def _edge_shape(sdk, a, b, rel="IMPL"):
    """(endpoint labels, attrs) of the direct edge a→b, or None."""
    rows = sdk._get_proj().g.query(
        f"MATCH (x {{id:$a}})-[r:{rel}]->(y {{id:$b}}) "
        "RETURN labels(x), labels(y), r.direction, r.confidence, r.weight, "
        "r.label, r.batch_id",
        params={"a": a, "b": b}).result_set
    return list(rows[0]) if rows else None


def _incident_direct_count(sdk, pid):
    """Direct IMPL/NAND edges incident to ``pid`` in EITHER direction."""
    g = sdk._get_proj().g
    out = _count(g, "MATCH (x {id:$id})-[r:IMPL|NAND]->() "
                    "RETURN count(r)", {"id": pid})
    inn = _count(g, "MATCH ()-[r:IMPL|NAND]->(x {id:$id}) "
                    "RETURN count(r)", {"id": pid})
    return out + inn


@pytest.mark.parametrize("rel,direction,make_endpoint", [
    # (old)-[:IMPL]->(object)
    ("IMPL", "out", lambda sdk: sdk._create_object("Widget", "product")["id"]),
    # (object)-[:NAND]->(old)
    ("NAND", "in", lambda sdk: sdk._create_object("Widget", "product")["id"]),
    # (subject)-[:IMPL]->(old) — the OTHER non-Point carrier
    ("IMPL", "in", lambda sdk: sdk._create_subject("Acme")["id"]),
], ids=["point-to-object", "object-to-point", "subject-to-point"])
def test_a10_transferred_direct_edge_with_non_point_endpoint(
        a10, rel, direction, make_endpoint):
    """#8622: the supersede transfer moves a non-Point-ended direct edge to the
    successor LIVE, and the rebuild lands the SAME edge with the SAME attrs.

    Three assertions, in the order the defect was misfiled:
      1. LIVE — the edge exists at the successor (it was silently DELETED by
         the transfer, not merely lost on replay);
      2. the superseded prior holds zero incident direct edges (E2E-11.6);
      3. REPLAY — ``rebuild_all`` reproduces the edge and its attributes,
         i.e. live == rebuilt (the #330 divergence class this issue is about).
    """
    _, events, sdk = a10
    old = sdk._create_point("statement", "The widget ships.")["id"]
    other = make_endpoint(sdk)
    if direction == "out":
        sdk._create_direct_edge(rel, old, other, confidence=0.6, weight=0.25,
                               label="related-to",
                               batch_id="01BATCH0000000000000000002")
    else:
        sdk._create_direct_edge(rel, other, old, confidence=0.6, weight=0.25,
                               label="related-to",
                               batch_id="01BATCH0000000000000000002")
    successor = sdk._create_point("statement", "The widget ships today.")["id"]

    if direction == "out":
        assert _edge_shape(sdk, successor, other, rel) is None  # precondition
    else:
        assert _edge_shape(sdk, other, successor, rel) is None  # precondition

    sdk._supersede_point(old, successor)

    # 1. LIVE transfer — the defect destroyed the edge here, before any replay.
    if direction == "out":
        live_after = _edge_shape(sdk, successor, other, rel)
    else:
        live_after = _edge_shape(sdk, other, successor, rel)
    assert live_after is not None, (
        "supersede_point deleted the direct edge instead of transferring it — "
        "the live 2a-DIRECT transfer MERGE is not label-agnostic (#8622)"
    )
    assert live_after[5] == "related-to" and live_after[3] == 0.6, (
        f"the transfer dropped the edge attrs: {live_after}"
    )
    # 2. Zero incident direct edges at the superseded prior (E2E-11.6).
    assert _incident_direct_count(sdk, old) == 0, (
        "a direct edge stayed incident to the superseded point"
    )

    # 3. REPLAY — same edge, same attrs, exactly one (no parallel edge).
    _rebuild(sdk, events)
    if direction == "out":
        rebuilt = _edge_shape(sdk, successor, other, rel)
        count = _direct_edge_count(sdk, successor, other, rel)
    else:
        rebuilt = _edge_shape(sdk, other, successor, rel)
        count = _direct_edge_count(sdk, other, successor, rel)
    assert count == 1, (
        f"expected exactly one transferred edge post-rebuild, got {count}"
    )
    assert rebuilt == live_after, (
        "the rebuilt graph diverged from live on the transferred non-Point-"
        f"ended direct edge: rebuilt={rebuilt} live={live_after}"
    )
    assert _incident_direct_count(sdk, old) == 0, (
        "the rebuild re-materialised a direct edge at the superseded point"
    )


def test_a10_transferred_non_point_edge_follows_a_supersede_chain(a10):
    """#8622 chain leg: the label sweep must resolve each endpoint in its FINAL
    form, so a two-step supersede still lands the Object-ended edge on the last
    successor (mirroring ``test_direct_edge_chain_resolves_to_final_successor``
    for the Point→Point case)."""
    _, events, sdk = a10
    old = sdk._create_point("statement", "The widget ships.")["id"]
    obj = sdk._create_object("Widget", "product")["id"]
    sdk._create_direct_edge("IMPL", old, obj, label="related-to")
    mid = sdk._create_point("statement", "The widget ships (v2).")["id"]
    final = sdk._create_point("statement", "The widget ships (v3).")["id"]
    sdk._supersede_point(old, mid)
    sdk._supersede_point(mid, final)

    _rebuild(sdk, events)

    assert _direct_edge_count(sdk, final, obj) == 1, (
        "the Object-ended direct edge did not arrive at the FINAL successor"
    )
    assert _direct_edge_count(sdk, mid, obj) == 0, (
        "the edge was stranded at the intermediate successor"
    )
    assert _incident_direct_count(sdk, old) == 0
    assert _incident_direct_count(sdk, mid) == 0


def test_a10_created_then_superseded_does_not_double_the_edge(a10):
    """Ordering pin: a creation and its later supersede TRANSFER must not
    compound.

    Live: create A→B, then supersede A→A' (which journals BOTH the snapshot
    transfer and a `DirectEdgeRepoint` descriptor). The rebuilt graph must hold
    exactly ONE edge, A'→B — not A→B (nothing removes a direct-edge phantom
    once it is written: this leg's direct arm has no DELETE), and not both.

    The mechanism is the created-fold's GUARD, not leg order: #8722 replays the
    two legs in ONE seq-ordered stream, and `_supersede_took_this_edge` skips
    any creation whose endpoint a surviving supersede moved — either side, so
    `src in succ or tgt in succ` for `IMPL`/`NAND`. Do not restore block order.
    """
    _, events, sdk = a10
    a = sdk._create_point("statement", "A implies B.")["id"]
    b = sdk._create_point("statement", "B.")["id"]
    sdk._create_direct_edge("IMPL", a, b)
    replacement = sdk._create_point("statement", "A, restated.")["id"]
    sdk._supersede_point(a, replacement)

    _rebuild(sdk, events)

    assert _direct_edge_count(sdk, a, b) == 0, (
        "the rebuild left a direct edge at the SUPERSEDED source — the "
        "created-fold's guard did not skip the moved edge"
    )
    assert _direct_edge_count(sdk, replacement, b) == 1, (
        "the transferred direct edge is missing from the successor"
    )


def test_a10_post_transfer_recreation_attrs_match_live(a10):
    """#8722: a creation that FOLLOWS its own supersede-transfer replays at its
    OWN journal seq, so the rebuild lands the POST-transfer attrs live holds.

    Rewritten from `test_a10_post_transfer_recreation_attr_divergence_known_bound`
    — the pin whose docstring said that once #8722 was fixed it "MUST be
    rewritten to assert `after == before`; it must not be deleted, and it must
    not start passing for the wrong reason". The coverage is preserved, not
    dropped: same journal shape, same endpoints, now the DESIRED state.

    The defect it pinned: the created-fold and the repoint leg were ordered by
    BLOCK, not by journal seq, so the later `create_direct_edge` was applied
    BEFORE the transfer and then overwritten by it — a silent wrong-state on
    the disaster-recovery path, because the edge survived and only its WEIGHTS
    diverged (a plausible rebuilt graph that EP then consumes).

    It must not pass for the wrong reason: the full 5-attribute tuple is
    compared, and the edge COUNT is pinned to 1 (a duplicate edged pair would
    multiply EP weight, the failure the sibling test guards).
    """
    _, events, sdk = a10
    a = sdk._create_point("statement", "A implies B.")["id"]
    b = sdk._create_point("statement", "B.")["id"]
    sdk._create_direct_edge("IMPL", a, b, confidence=0.1, weight=0.1,
                           label="old")
    successor = sdk._create_point("statement", "A, restated.")["id"]
    sdk._supersede_point(a, successor)
    sdk._create_direct_edge("IMPL", successor, b, confidence=0.9, weight=0.9,
                           label="new")

    before = _direct_edge(sdk, successor, b)
    assert before is not None and before[3] == "new", (
        f"precondition: live holds the POST-transfer attrs, got {before}"
    )

    _rebuild(sdk, events)

    after = _direct_edge(sdk, successor, b)
    assert _direct_edge_count(sdk, successor, b) == 1, (
        "the transferred-then-re-created edge must not be duplicated — two "
        "edges between one pair multiply EP weight (the parallel-direct-edges "
        "contract)"
    )
    assert after == before, (
        "#8722 regressed: the replay landed the PRE-transfer attrs where live "
        "holds the post-transfer ones. The two direct-edge legs are no longer "
        "replayed as one seq-ordered stream — check `direct_edge_replay` in "
        f"`projection/__init__.py` (got {after}, wanted {before})"
    )


def test_a10_repeated_creation_after_transfer_last_writer_wins(a10):
    """#8722, the multi-write case: the seq stream must reproduce live's
    last-writer-wins for ANY number of creations after the transfer.

    A fix that merely re-applied the last creation's attrs after the transfer
    would pass the single-recreation test and fail this one: the pre-transfer
    creation must still be owned by the transfer descriptor (never applied on
    top of it), and the post-transfer creations must land in journal order. The
    count stays 1 throughout.
    """
    _, events, sdk = a10
    a = sdk._create_point("statement", "A implies B.")["id"]
    b = sdk._create_point("statement", "B.")["id"]
    sdk._create_direct_edge("IMPL", a, b, confidence=0.1, weight=0.1,
                           label="pre-transfer")
    successor = sdk._create_point("statement", "A, restated.")["id"]
    sdk._supersede_point(a, successor)
    sdk._create_direct_edge("IMPL", successor, b, confidence=0.5, weight=0.5,
                           label="first-post")
    sdk._create_direct_edge("IMPL", successor, b, confidence=0.9, weight=0.9,
                           label="second-post")

    before = _direct_edge(sdk, successor, b)
    assert before is not None and before[3] == "second-post", (
        f"precondition: live holds the LAST writer's attrs, got {before}"
    )

    _rebuild(sdk, events)

    after = _direct_edge(sdk, successor, b)
    assert _direct_edge_count(sdk, successor, b) == 1, (
        "the re-created edges must collapse onto ONE edge, not accumulate"
    )
    assert after == before, (
        "the rebuild did not end on the last writer's attrs — the interleaved "
        f"replay is not applying journal order (got {after}, wanted {before})"
    )
