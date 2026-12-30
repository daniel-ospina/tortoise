"""Tests for get_relationships_bounded — #1353 bounded state-centric decoration.

Covers the D1-D14 locked design:
- class-aware cap (critical classes exempt from per-point AND global budgets)
- peer EP state derived from coalesced posterior/ep alpha/beta (annotate_ep_batch parity)
- mitigation points surfaced as mitigated_by, excluded from IMPL endpoints (both directions)
- retracted operators excluded; self-peers excluded
- legacy keys preserved; related_content only via expand (get_relationships regression)
- global budget exhaustion → structure counts for tail results
"""
from __future__ import annotations

import os
import sys
import tempfile  # noqa: F401

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

from tortoise.sdk import TortoiseSDK
from tortoise.search_engine import get_relationships, get_relationships_bounded

TEST_GRAPH = "tortoise_test_1353_relationships_bounded"


@pytest.fixture
def sdk(tmp_path):
    sdk = TortoiseSDK(str(tmp_path / "topic.db"), namespace=TEST_GRAPH)
    yield sdk
    try:
        sdk._test_guard()
        proj = sdk._get_proj()
        proj.g.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
    except Exception:
        pass
    sdk.close()


def _graph(sdk):
    return sdk._get_proj().g


def _point(sdk, kind="statement", content="some claim content here"):
    return sdk._create_point(kind, content)


def _set_ep(sdk, pid, alpha, beta):
    """Persist EP posterior (ep_* path — exercises the coalesce fallback)."""
    _set_point_props(sdk, pid, ep_alpha=alpha, ep_beta=beta)


def _set_point_props(sdk, pid, **props):
    """SET arbitrary properties on one Point.

    ONE raw write for both helpers: `ep_alpha`/`ep_beta` and a forced `status`
    are test bookkeeping no SDK door offers, and the untyped-receiver ratchet in
    `tools/sdk_privatise.py --check` counts every `.query(` site — so the two
    helpers this file already carried share one here rather than adding a third
    when the #14721 label test needs a raw `CORRECTS` edge (`_link_corrects`).
    (This docstring used to attribute that ratchet to `surface-guard`, which
    counts nothing of the kind — corrected here to the gate that actually
    fails.)
    """
    sets = ", ".join(f"n.{key} = ${key}" for key in props)
    _graph(sdk).query(
        f"MATCH (n:Point) WHERE n.id = $id SET {sets}",
        params={"id": pid, **props},
    )


def _link_corrects(sdk, old_id: str, new_id: str) -> None:
    """The `CORRECTS` edge `supersede_point` writes, WITHOUT its side effects.

    `supersede_knowledge` also closes the old row's window, flags it `outdated`
    and decays its belief (#2884 A3), so it cannot build the shape that carries
    NEITHER of #14721's present-only label keys. This is the only way to reach
    that shape, and it is deliberately confined to one helper.
    """
    _graph(sdk).query(
        "MATCH (o:Point {id:$old}), (n:Point {id:$new}) CREATE (n)-[:CORRECTS]->(o)",
        params={"old": old_id, "new": new_id},
    )


def _set_status(sdk, pid, status):
    _set_point_props(sdk, pid, status=status)


# ── Basics ──────────────────────────────────────────────────────────────

def test_empty_ids(sdk):
    assert get_relationships_bounded(_graph(sdk), []) == {}


def test_no_edges_returns_empty_lists(sdk):
    p = _point(sdk)
    out = get_relationships_bounded(_graph(sdk), [p["id"]])
    assert out == {p["id"]: []}


# ── Cap + family_size ───────────────────────────────────────────────────

def test_support_mass_capped_family_size_reported(sdk):
    """1 result point, 1 IMPL op with 30 endpoints → ≤10 support entries + family_size."""
    a = _point(sdk, content="alpha claim target")
    peers = [_point(sdk, content=f"peer {i} claim") for i in range(30)]
    sdk._create_operator("IMPL", a["id"], [p["id"] for p in peers])

    out = get_relationships_bounded(_graph(sdk), [a["id"]])
    entries = out[a["id"]]
    peer_entries = [e for e in entries if "peer" in e]
    # 30 IMPL support-mass members, per-op capped → ≤10 peer entries
    assert len(peer_entries) <= 10, f"expected ≤10 peer entries, got {len(peer_entries)}"
    # family_size discloses the true operator family (a + 30 peers = 31 endpoints)
    family = {e.get("family_size") for e in peer_entries}
    assert 31 in family, f"family_size=31 expected, got {family}"
    # legacy keys preserved
    assert all(
        {"predicate", "mechanism", "operator_id", "related_id", "related_kind", "direction"}
        <= set(e) for e in peer_entries
    )
    # related_content NOT in list view
    assert all("related_content" not in e for e in peer_entries)
    # peer state present — and HONEST for unmeasured (no persisted EP) peers:
    # confidence/variance must be None, never a fabricated Beta(1,1) posterior
    # (second-model gate R3, #1353)
    assert all("peer" in e for e in peer_entries)
    assert all(e["peer"]["confidence"] is None and e["peer"]["variance"] is None
               for e in peer_entries), "unmeasured peers must carry None state, not 0.5/0.0833"


def test_operator_with_zero_non_operator_endpoints(sdk):
    """Op whose only endpoints are operators → no entries for the point."""
    a = _point(sdk, content="alpha claim")
    other_op = sdk._create_operator("IMPL", a["id"], [])
    # connect a to another operator only (no non-operator endpoints)
    op = other_op["id"]
    _graph(sdk).query(
        "MATCH (a:Point {id:$aid}), (o:Point {id:$oid}) "
        "MATCH (o)-[r]-(other:Point) WHERE other.is_operator = true "
        "WITH a, o, count(r) AS c WHERE c = 0 "
        "CREATE (o)-[:IMPL {idx:0}]->(a)",
        params={"aid": a["id"], "oid": op},
    )
    out = get_relationships_bounded(_graph(sdk), [a["id"]])
    # self-exclusion: no peer entries for a point whose only member is itself
    assert not any("peer" in e for e in out[a["id"]]), "self must be excluded"


# ── Critical classes always survive ─────────────────────────────────────

def test_nand_always_survives(sdk):
    """10 NAND + 30 IMPL on one point → all 10 NANDs present, IMPLs capped."""
    a = _point(sdk, content="alpha claim target")
    nand_peers = [_point(sdk, content=f"nand peer {i}") for i in range(10)]
    impl_peers = [_point(sdk, content=f"impl peer {i}") for i in range(30)]
    for p in nand_peers:
        sdk._create_operator("NAND", a["id"], [p["id"]])
    sdk._create_operator("IMPL", a["id"], [p["id"] for p in impl_peers])

    out = get_relationships_bounded(_graph(sdk), [a["id"]])
    mechs = [e["mechanism"] for e in out[a["id"]]]
    nand_count = mechs.count("NAND")
    assert nand_count == 10, f"all NANDs must survive, got {nand_count}"
    assert mechs.count("IMPL") <= 10


def test_twelve_nand_all_kept_cap_waived(sdk):
    """12 NAND on one point → all kept (critical classes exempt from the count cap)."""
    a = _point(sdk, content="alpha claim target")
    peers = [_point(sdk, content=f"nand peer {i}") for i in range(12)]
    for p in peers:
        sdk._create_operator("NAND", a["id"], [p["id"]])

    out = get_relationships_bounded(_graph(sdk), [a["id"]])
    mechs = [e["mechanism"] for e in out[a["id"]]]
    assert mechs.count("NAND") == 12, "critical classes are cap-exempt"


def test_contested_peer_always_survives(sdk):
    """Peer with elevated EP variance (ep_* coalesce path) survives beyond the cap."""
    a = _point(sdk, content="alpha claim target")
    contested = _point(sdk, content="disputed peer claim")
    _set_ep(sdk, contested["id"], 2, 2)  # variance 0.05 > 0.04 → contested
    peers = [_point(sdk, content=f"impl peer {i}") for i in range(20)]
    sdk._create_operator("IMPL", a["id"], [contested["id"]] + [p["id"] for p in peers])

    out = get_relationships_bounded(_graph(sdk), [a["id"]])
    related = {e["related_id"] for e in out[a["id"]] if "related_id" in e}
    assert contested["id"] in related, "contested peer must survive the cap"
    peer_state = next(e["peer"] for e in out[a["id"]] if "peer" in e and e["related_id"] == contested["id"])
    assert peer_state["contested"] is True
    assert peer_state["variance"] > 0.04


def test_contested_peer_at_the_sum_bound_always_survives(sdk):
    """#14192 — the pair CLOSEST to the prune bound still reads contaminated.

    The prune guard admits ``alpha+beta < 5.25`` and rejects the rest, because a
    pair at or above that sum provably cannot exceed the 0.04 threshold. The
    end-to-end coverage for this class used to sit at ``(2, 2)`` — ``s = 4.0``,
    comfortably inside — so a guard mis-set anywhere in ``[4.0, 5.25)`` (or a
    ``<=`` for ``<``) would have dropped a cap-exempt D3/D4 peer with every test
    green. ``(2.3, 2.3)`` is ``s = 4.6``, variance ``0.0446 > 0.04``: the widest
    pair a tightened bound breaks first. Origin: #14192 review (reviewer B).
    """
    a = _point(sdk, content="alpha claim target")
    edge = _point(sdk, content="near-bound disputed peer claim")
    _set_ep(sdk, edge["id"], 2.3, 2.3)  # sum 4.6 → variance 0.0446 > 0.04
    peers = [_point(sdk, content=f"impl peer {i}") for i in range(20)]
    sdk._create_operator("IMPL", a["id"], [edge["id"]] + [p["id"] for p in peers])

    out = get_relationships_bounded(_graph(sdk), [a["id"]])
    related = {e["related_id"] for e in out[a["id"]] if "related_id" in e}
    assert edge["id"] in related, (
        "a contested pair just below the sum bound must survive — a guard "
        "tighter than beta_variance_sum_bound drops cap-exempt criticals")
    peer_state = next(e["peer"] for e in out[a["id"]]
                     if "peer" in e and e["related_id"] == edge["id"])
    assert peer_state["contested"] is True


class _RefusingPool:
    """A pool whose ``submit`` refuses — the Python-level shape of thread/FD
    exhaustion. ``ThreadPoolExecutor.submit`` starts the thread EAGERLY, so a
    host that cannot give one raises from ``submit`` itself."""

    def __init__(self, *a, **k):
        pass

    def submit(self, fn, *a, **k):  # the refusal IS the behaviour under test
        raise RuntimeError("can't start new thread")

    def shutdown(self, **k):  # nothing to join: no member ever started
        pass


class _CritPeerGraph:
    """Q1a answers one operator edge; Q2-crit answers one NAND peer.

    DB-free, and shaped for the INLINE path: the crit row carries a NAND edge,
    so the peer it describes is a cap-exempt D3/D4 critical. If a refused member
    were dropped (rather than run on the caller's thread), that peer would be
    gone from the answer with no marker.
    """

    class _R:
        def __init__(self, rows):
            self.result_set = rows

    #: (op.id, et, other_idx, other.id, pointKind, status, a, b, has_ep,
    #:  created, outdated) + the #11702 raw/mirror tail (11..15).
    _CRIT_ROW = ("op1", "NAND", 0, "peer1", "statement", "open",
                 2.0, 2.0, True, "2026-01-01", False,
                 2.0, 2.0, 2.0, 2.0, None)

    def query(self, cypher, params=None, **kwargs):
        params = params or {}
        if "type(r) AS et, r.idx AS n_idx" in cypher:  # Q1a
            return self._R([["p1", "IMPL", 0, "op1", "mechanism", "pred", None]])
        if "raw_cap" in params:  # Q2-crit
            return self._R([list(self._CRIT_ROW)])
        return self._R([])


def test_a_refused_wave_member_runs_inline_and_keeps_its_rows(monkeypatch):
    """#14192 review P1 — a scheduler REFUSAL must not read as "no relationships".

    ``submit`` never raises on purpose (a raise escaping a member would land in
    the caller's blanket handler mid-submit), and the FIRST fix for that recorded
    the member as ABSENT: ``result()`` answered ``[]`` and ``decoration_error``
    stayed ``''``, so a batch that silently lost its cap-exempt D3/D4 NAND /
    terminal / contested peers looked exactly like a genuinely sparse one. A
    disputed claim would have rendered as undisputed, and #6971's marker never
    fires because nothing raised.

    The repair runs the member INLINE on the caller's thread — the pre-change
    behaviour, where every ContextVar the graph handle reads is already bound.
    So the assertion is not "it is labelled"; it is "the rows are still there".

    MUTANT: hand the refused member to ``None`` instead of ``_InlineMember``
    (the bug this replaces). REDDENED ROW: this one — the NAND peer disappears
    and ``decoration_error`` stays empty.
    """
    import concurrent.futures

    # CONTROL: same graph, a pool that starts its members.
    control = get_relationships_bounded(_CritPeerGraph(), ["p1"])
    control_ids = {e["related_id"] for e in control["p1"] if "related_id" in e}
    assert "peer1" in control_ids, (
        f"the fixture must produce the NAND peer through the pool first, "
        f"else the refusal case proves nothing: {control_ids}")
    assert getattr(control, "decoration_error", "") == ""

    monkeypatch.setattr(concurrent.futures, "ThreadPoolExecutor", _RefusingPool)
    out = get_relationships_bounded(_CritPeerGraph(), ["p1"])
    ids = {e["related_id"] for e in out["p1"] if "related_id" in e}
    assert "peer1" in ids, (
        "a wave member the SCHEDULER refused was dropped: the cap-exempt NAND "
        "peer is missing and the decoration carries no marker (it must run "
        f"inline on the caller's thread instead). got {ids}")
    assert getattr(out, "decoration_error", "") == "", (
        "the inline fallback SUCCEEDED, so the batch must not be labelled")


def test_superseded_peer_always_survives(sdk):
    a = _point(sdk, content="alpha claim target")
    stale = _point(sdk, content="stale superseded peer")
    _set_status(sdk, stale["id"], "superseded")
    peers = [_point(sdk, content=f"impl peer {i}") for i in range(20)]
    sdk._create_operator("IMPL", a["id"], [stale["id"]] + [p["id"] for p in peers])

    out = get_relationships_bounded(_graph(sdk), [a["id"]])
    related = {e["related_id"] for e in out[a["id"]] if "related_id" in e}
    assert stale["id"] in related, "superseded peer must survive the cap"


def test_more_than_budget_criticals_all_kept(sdk):
    """>140 critical entries → all kept (global budget governs support-mass only)."""
    a = _point(sdk, content="alpha claim target")
    nand_peers = [_point(sdk, content=f"nand peer {i}") for i in range(45)]
    for p in nand_peers:
        sdk._create_operator("NAND", a["id"], [p["id"]])

    out = get_relationships_bounded(_graph(sdk), [a["id"]], global_budget=10)
    mechs = [e["mechanism"] for e in out[a["id"]]]
    assert mechs.count("NAND") == 45, "criticals are exempt from the global budget"


# ── Mitigation ──────────────────────────────────────────────────────────

def test_mitigation_surfaced_and_excluded_from_impl_endpoints(sdk):
    """Mitigation point appears as mitigated_by entry; never as an IMPL endpoint."""
    a = _point(sdk, content="alpha claim target")
    b = _point(sdk, content="beta claim")
    sdk._create_operator("IMPL", a["id"], [b["id"]])
    op_id = sdk._create_operator("IMPL", b["id"], [a["id"]])["id"]

    # create mitigation: (m)-[:IMPL]->(op), (op)-[:mitigated_by]->(m)
    m = sdk._create_point("mitigation", "this claim is weakened by missing evidence")
    _graph(sdk).query(
        "MATCH (op:Point {id:$oid}), (m:Point {id:$mid}) "
        "CREATE (m)-[:IMPL]->(op), (op)-[:mitigated_by]->(m)",
        params={"oid": op_id, "mid": m["id"]},
    )

    out = get_relationships_bounded(_graph(sdk), [a["id"]])
    entries = out[a["id"]]
    mechs = [e["mechanism"] for e in entries]
    assert "mitigated_by" in mechs, "mitigation must be surfaced"
    # mitigation point must NOT appear as an IMPL peer
    for e in entries:
        if e["mechanism"] == "IMPL":
            assert e["related_id"] != m["id"], "mitigation must not leak as IMPL endpoint"


# ── Self-peer + retracted operator ─────────────────────────────────────

def test_self_peer_excluded(sdk):
    """other == n rows are excluded in assembly (no self-referential peers)."""
    a = _point(sdk, content="alpha claim target")
    b = _point(sdk, content="beta claim")
    sdk._create_operator("IMPL", a["id"], [b["id"]])

    out = get_relationships_bounded(_graph(sdk), [a["id"]])
    related = {e["related_id"] for e in out[a["id"]]}
    assert a["id"] not in related, "self-peer must be excluded"
    assert b["id"] in related


def test_retracted_operator_edges_excluded(sdk):
    a = _point(sdk, content="alpha claim target")
    b = _point(sdk, content="beta claim")
    op = sdk._create_operator("IMPL", a["id"], [b["id"]])
    _set_status(sdk, op["id"], "retracted")

    out = get_relationships_bounded(_graph(sdk), [a["id"]])
    assert out[a["id"]] == [], "edges through retracted operators must be excluded"


# ── Role / direction ────────────────────────────────────────────────────

def test_role_and_direction_from_idx(sdk):
    """idx=0 → source/outgoing; idx>0 → target/incoming."""
    src = _point(sdk, content="source claim")
    tgt = _point(sdk, content="target claim")
    sdk._create_operator("IMPL", src["id"], [tgt["id"]])

    out = get_relationships_bounded(_graph(sdk), [src["id"], tgt["id"]])
    src_entry = next(e for e in out[src["id"]] if e["related_id"] == tgt["id"])
    assert src_entry["role"] == "source" and src_entry["direction"] == "outgoing"
    tgt_entry = next(e for e in out[tgt["id"]] if e["related_id"] == src["id"])
    assert tgt_entry["role"] == "target" and tgt_entry["direction"] == "incoming"


# ── Global budget exhaustion → structure counts ─────────────────────────

def test_global_budget_exhaustion_degrades_to_counts(sdk):
    """20 points × ~9 support peers > global budget 140 → tail results get counts."""
    points = [_point(sdk, content=f"claim {i}") for i in range(20)]
    for i, p in enumerate(points):
        peers = [_point(sdk, content=f"p{i} peer {j}") for j in range(10)]
        sdk._create_operator("IMPL", p["id"], [q["id"] for q in peers])

    ids = [p["id"] for p in points]
    # full expansion so the GLOBAL budget (not top-K) is what cuts the tail
    out = get_relationships_bounded(_graph(sdk), ids, global_budget=140, expand_top_k=100)
    peer_entries = [e for v in out.values() for e in v if "peer" in e]
    count_entries = [e for v in out.values() for e in v if "count" in e]
    assert len(peer_entries) <= 140, f"global budget exceeded: {len(peer_entries)} > 140"
    assert count_entries, "exhaustion must degrade to structure counts"
    # at least one result retained full peer entries; none crash
    assert any(len(v) > 0 for v in out.values())


def test_tail_private_op_points_get_counts_with_default_topk(sdk):
    """Review-fix (R1): beyond expand_top_k (default 14) points with PRIVATE
    operators still degrade to structure counts — Q2f covers ALL result ops."""
    points = [_point(sdk, content=f"claim {i}") for i in range(20)]
    for i, p in enumerate(points):
        peers = [_point(sdk, content=f"p{i} peer {j}") for j in range(10)]
        sdk._create_operator("IMPL", p["id"], [q["id"] for q in peers])

    ids = [p["id"] for p in points]
    # DEFAULT expand_top_k=14: points 15-20 have private (unshared) operators
    out = get_relationships_bounded(_graph(sdk), ids)
    tail = out[ids[19]]
    assert not any("peer" in e for e in tail), "tail point must not expand peers"
    counts = [e for e in tail if "count" in e]
    assert counts, f"tail point must degrade to structure counts, got {tail}"
    assert any(c["count"] > 0 for c in counts)


# ── get_relationships regression (unbounded path intact — D12) ──────────

def test_corrects_no_duplicates(sdk):
    """Review-fix: chained OPTIONAL MATCH cartesian (2 in × 1 out) must dedupe."""
    old = _point(sdk, content="old claim")
    x = _point(sdk, content="middle claim")
    n1 = _point(sdk, content="newer one")
    n2 = _point(sdk, content="newest two")
    _graph(sdk).query(
        "MATCH (a:Point {id:$old}), (x:Point {id:$x}), (n1:Point {id:$n1}), (n2:Point {id:$n2}) "
        "CREATE (x)-[:CORRECTS]->(a), (n1)-[:CORRECTS]->(x), (n2)-[:CORRECTS]->(x)",
        params={"old": old["id"], "x": x["id"], "n1": n1["id"], "n2": n2["id"]},
    )
    out = get_relationships_bounded(_graph(sdk), [x["id"]])
    rels = [e for e in out[x["id"]] if e["mechanism"] == "CORRECTS"]
    related = [e["related_id"] for e in rels]
    assert len(related) == len(set(related)) == 3, f"CORRECTS must be deduped: {related}"
    state = fetch_point_epistemic_state(_graph(sdk), [x["id"]])[x["id"]]
    assert len(state["supersedes"]) == 1, "supersedes must dedupe"
    assert state["superseded_by"]["id"] == n2["id"], "newest correcting point wins"


def test_retracted_correcting_point_not_authority(sdk):
    """Review-fix: a retracted correcting point is not superseding authority."""
    old = _point(sdk, content="old")
    x = _point(sdk, content="middle")
    n = _point(sdk, content="new")
    _graph(sdk).query(
        "MATCH (x:Point {id:$x}), (old:Point {id:$old}), (n:Point {id:$n}) "
        "CREATE (x)-[:CORRECTS]->(old), (n)-[:CORRECTS]->(x)",
        params={"x": x["id"], "old": old["id"], "n": n["id"]},
    )
    _set_status(sdk, n["id"], "retracted")
    state = fetch_point_epistemic_state(_graph(sdk), [x["id"]])[x["id"]]
    assert state["superseded_by"] is None, "retracted correcting point must not be authority"


def test_superseded_label_carries_when_and_from_which_source(sdk):
    """#14721 R3: the label answers WHAT, WHEN and FROM WHICH SOURCE.

    ``superseded_at`` is the OLD row's ``validTo`` — the bound ``supersede_point``
    CLOSES, i.e. the instant the claim stopped being current — and ``source`` is
    the successor's session — the document the correction came from. Both are
    read from provenance spellings a one-spelling read would miss: ``session_id``
    is what ``create_point(session_id=…)`` writes, ``sessionId`` is what capture
    writes, and the query coalesces them.

    NON-VACUITY (review C3/F3): deleting either ``cand[...] = …`` assignment in
    ``fetch_point_epistemic_state`` left the whole suite green before this test —
    the only other coverage asserted ``superseded_by["id"]``.
    """
    old = _point(sdk, content="ColdPath holds a validated cold-chain certificate")
    new = sdk._create_point("statement", "ColdPath does not hold a valid certificate",
                            session_id="doc-05")
    sdk.supersede_knowledge(old["id"], new["id"])

    label = fetch_point_epistemic_state(_graph(sdk), [old["id"]])[old["id"]]["superseded_by"]
    assert label["id"] == new["id"]
    window = sdk._get_point(old["id"]).get("validTo")
    assert window, "supersede_point must close the old row's window"
    assert label["superseded_at"] == window, label
    assert label["source"] == "doc-05", label

    # …and the CAMEL spelling the capture path writes, on its own pair.
    camel_old = _point(sdk, content="the launch is on tuesday")
    camel_new = sdk._create_point("statement", "the launch moved to thursday",
                                 sessionId="doc-07")
    sdk.supersede_knowledge(camel_old["id"], camel_new["id"])
    camel = fetch_point_epistemic_state(
        _graph(sdk), [camel_old["id"]])[camel_old["id"]]["superseded_by"]
    assert camel["source"] == "doc-07", camel


def test_superseded_label_emits_no_when_or_source_when_absent(sdk):
    """PRESENT-ONLY: an undated window and an unsourced successor emit NO key.

    The additive rule this reader follows for every other field (the #1423
    subject ``status`` pin states it): a legacy decoration must stay
    byte-identical where the information is absent, so neither key may appear as
    ``None``. A raw ``CORRECTS`` edge is the only shape that can hold NEITHER —
    ``supersede_point`` always writes both, and #2498's one-way
    terminalization refuses to clear the window of a claim it made dead
    (measured: ``update_knowledge(validTo=None)`` is refused on a superseded
    Point), so this arm needs the raw write.
    """
    old = _point(sdk, content="legacy claim carrying no validity window")
    new = _point(sdk, content="legacy correction carrying no session")
    _link_corrects(sdk, old["id"], new["id"])
    label = fetch_point_epistemic_state(_graph(sdk), [old["id"]])[old["id"]]["superseded_by"]
    assert label["id"] == new["id"], label
    assert "superseded_at" not in label, label
    assert "source" not in label, label


def test_criticals_do_not_consume_support_room(sdk):
    """Review-fix (D3): criticals are exempt from the per-point cap."""
    a = _point(sdk, content="alpha")
    peers = [_point(sdk, content=f"peer {i}") for i in range(5)]
    sdk._create_operator("IMPL", a["id"], [p["id"] for p in peers])
    for i in range(12):
        sdk._create_operator("NAND", a["id"], [_point(sdk, content=f"nand {i}")["id"]])
    out = get_relationships_bounded(_graph(sdk), [a["id"]])
    mechs = [e["mechanism"] for e in out[a["id"]]]
    assert mechs.count("NAND") == 12
    assert mechs.count("IMPL") == 5, "criticals must not consume support room"


def test_mixed_createdat_formats_no_crash(sdk):
    """Review-fix: epoch-int + ISO-string createdAt coexist without TypeError."""
    a = _point(sdk, content="alpha")
    p1 = _point(sdk, content="peer iso")
    p2 = _point(sdk, content="peer epoch")
    sdk._create_operator("IMPL", a["id"], [p1["id"], p2["id"]])
    _graph(sdk).query(
        "MATCH (n:Point) WHERE n.id = $id SET n.createdAt = 1755500000",
        params={"id": p2["id"]},
    )
    out = get_relationships_bounded(_graph(sdk), [a["id"]])
    assert len([e for e in out[a["id"]] if "peer" in e]) == 2, "mixed formats must not crash"


def test_get_relationships_regression_full_content(sdk):
    """The unbounded shared function still returns full payloads with content."""
    a = _point(sdk, content="alpha claim target")
    b = _point(sdk, content="beta claim with unique content payload")
    sdk._create_operator("IMPL", a["id"], [b["id"]])

    out = get_relationships(_graph(sdk), [a["id"]])
    entries = out[a["id"]]
    assert len(entries) == 1
    assert "related_content" in entries[0]
    assert "beta claim" in entries[0]["related_content"]
    assert "peer" not in entries[0], "unbounded path shape unchanged"


# ── Task 5: dense-corpus fuzz — preservation + payload budget (#1353 D3/D4) ──

import random  # noqa: E402
from collections import defaultdict  # noqa: E402


def test_fuzz_critical_classes_always_survive(sdk, seed=42):
    """Oracle-based preservation fuzz on a dense random graph.

    Every NAND edge, contested peer, superseded/retracted peer, mitigation and
    CORRECTS edge reachable from a subset point MUST survive the bounded
    decoration (critical classes are exempt from both caps, D3/D4). The oracle
    is computed from the fixture structure + EP/status knowledge — independent
    of the function under test.
    """
    rng = random.Random(seed)
    points = [sdk._create_point("statement", f"claim {i}") for i in range(40)]
    ids = [p["id"] for p in points]

    ops_of: dict[str, set] = defaultdict(set)      # point → op ids it participates in
    op_members: dict[str, set] = defaultdict(set)  # op id → member points
    op_mech: dict[str, str] = {}
    mitigated: dict[str, str] = {}                  # op id → mitigation point id
    supersedes_out: dict[str, str] = {}             # new → old

    # 6 IMPL ops, ~10 endpoints each
    for oi in range(6):  # noqa: B007
        src = ids[rng.randrange(len(ids))]
        tgts = rng.sample([i for i in ids if i != src], 10)
        op = sdk._create_operator("IMPL", src, tgts)
        op_members[op["id"]] = {src, *tgts}
        op_mech[op["id"]] = "IMPL"
        for m in op_members[op["id"]]:
            ops_of[m].add(op["id"])

    # 3 NAND ops — on pairs no IMPL op covers. #12067 closes the mechanism set
    # (a pair carries at most one), and with this seed the 10-target IMPL ops
    # happened to cover the NAND pair the old sampling picked, so the closure
    # refused a fixture that asserts nothing about the closure.
    impl_pairs = {frozenset((src, t))
                  for oid, members in op_members.items() if op_mech[oid] == "IMPL"
                  for src in members for t in members if t != src}
    for _ in range(3):
        src = ids[rng.randrange(len(ids))]
        free = [i for i in ids if i != src
                and frozenset((src, i)) not in impl_pairs]
        assert free, "every pair is IMPL-covered — the fixture needs a free pair"
        tgt = rng.choice(free)
        op = sdk._create_operator("NAND", src, [tgt])
        op_members[op["id"]] = {src, tgt}
        op_mech[op["id"]] = "NAND"
        for m in op_members[op["id"]]:
            ops_of[m].add(op["id"])

    # 4 contested peers (variance 0.05 > 0.04 via ep_* coalesce path)
    contested: set[str] = set()
    for _ in range(4):
        pid = ids[rng.randrange(len(ids))]
        _set_ep(sdk, pid, 2, 2)
        contested.add(pid)

    # 3 superseded peers
    superseded: set[str] = set()
    for _ in range(3):
        pid = ids[rng.randrange(len(ids))]
        _set_status(sdk, pid, "superseded")
        superseded.add(pid)

    # 2 mitigated operators
    for _ in range(2):
        src = ids[rng.randrange(len(ids))]
        tgt = rng.choice([i for i in ids if i != src])
        op = sdk._create_operator("IMPL", src, [tgt])
        op_members[op["id"]] = {src, tgt}
        op_mech[op["id"]] = "IMPL"
        m = sdk._create_point("mitigation", "weakened by missing evidence")
        _graph(sdk).query(
            "MATCH (op:Point {id:$o}), (m:Point {id:$m}) "
            "CREATE (m)-[:IMPL]->(op), (op)-[:mitigated_by]->(m)",
            params={"o": op["id"], "m": m["id"]},
        )
        mitigated[op["id"]] = m["id"]
        for mm in op_members[op["id"]]:
            ops_of[mm].add(op["id"])

    # CORRECTS chain — supersede_point marks `old` superseded AND transfers
    # old's operator edges to `new` (documented write-path behavior). The oracle
    # mirrors the transfer so its membership matches the graph.
    old, new = ids[0], ids[1]
    sdk._supersede_point(old, new)
    supersedes_out[new] = old
    superseded.add(old)
    for op in list(ops_of[old]):
        op_members[op].discard(old)
        op_members[op].add(new)
        ops_of[new].add(op)
    ops_of[old] = set()

    # Oracle per point: expected critical entries as a MULTISET of
    # {(mechanism, related_id)} — the function emits one entry per (point, op,
    # other), so a peer reachable via several ops counts several times.
    def expected_criticals(x: str) -> list:
        exp = []
        for op in ops_of[x]:
            for other in op_members[op]:
                if other == x:
                    continue
                if op_mech[op] == "NAND" or other in contested or other in superseded:
                    exp.append((op_mech[op], other))
            if op in mitigated:
                exp.append(("mitigated_by", mitigated[op]))
        if x in supersedes_out:
            exp.append(("CORRECTS", supersedes_out[x]))
        if x == old:
            exp.append(("CORRECTS", new))
        return exp

    # 10 random subset trials
    for trial in range(10):
        subset = rng.sample(ids, rng.randint(5, 25))
        out = get_relationships_bounded(_graph(sdk), subset, expand_top_k=1000)
        total_peer_entries = 0
        total_expected_criticals = 0
        for x in subset:
            exp = expected_criticals(x)
            total_expected_criticals += len(exp)
            entries = out.get(x, [])
            present = {(e["mechanism"], e["related_id"]) for e in entries if "related_id" in e}
            missing = set(exp) - present
            assert not missing, f"trial {trial}: point {x} lost critical edges: {missing}"
            total_peer_entries += len([e for e in entries if "peer" in e])
        # payload budget: support-mass capped at 140; criticals always counted on top
        assert total_peer_entries <= 140 + total_expected_criticals, (
            f"trial {trial}: budget blown {total_peer_entries} > 140 + {total_expected_criticals}"
        )


# ── Task 2: fetch_point_epistemic_state + SearchResult promoted fields ───

from tortoise.search_engine import fetch_point_epistemic_state, SearchResult, SearchScores  # noqa: E402, I001


def test_fetch_state_basic(sdk):
    p = _point(sdk, content="plain claim")
    state = fetch_point_epistemic_state(_graph(sdk), [p["id"]])[p["id"]]
    assert {"status", "superseded_by", "supersedes", "subject"} <= set(state)
    assert state["subject"] is None
    assert state["superseded_by"] is None
    assert state["supersedes"] == []


def test_fetch_state_subject_direct(sdk):
    p = _point(sdk, content="claim about the team")
    subj = sdk._create_subject("Epistemic Team", subjectKind="team")
    sdk._get_proj().create_about_edge(p["id"], subj["id"], "aboutSubject")
    # #9974 R1: a Subject is born with NO stored status (the fold seeds
    # `status=$st`), so this leg exercises the ABSENT case — `status` below must
    # come from the read's own rendering (`live.status_as_reported`), not from a
    # stored value. Pinned so a future writer on the birth path cannot make the
    # leg pass without ever reaching that rendering.
    assert _graph(sdk).query(
        "MATCH (s:Subject {id:$id}) RETURN s.status",
        params={"id": subj["id"]}).result_set == [[None]], (
        "the leg must exercise the ABSENT-status case")

    state = fetch_point_epistemic_state(_graph(sdk), [p["id"]])[p["id"]]
    # #1423: the decoration carries the Subject's own lifecycle status ADDITIVELY
    # (id/name/kind are unchanged — the exact-dict pin below is what makes the
    # addition visible). Before #1423 the payload stopped at three keys, so a
    # consumer could not see that the subject had since been superseded; the pin
    # asserts the new key, so a silent REMOVAL of it reds rather than passes.
    assert state["subject"] == {"id": subj["id"], "name": "Epistemic Team",
                                "kind": "team", "status": "live"}


def test_fetch_state_subject_via_event(sdk):
    """Point's event's aboutSubject resolves (≤1 hop via the eventId property).

    #1417: the fallback hop resolves the source-event via the point's eventId
    property (the provenance surface), never via an aboutEvent edge (which is
    content-aboutness).
    """
    p = _point(sdk, content="claim from a session")
    subj = sdk._create_subject("Daniel", subjectKind="legalPerson")
    ev = sdk._create_event("session discussion", eventKind="humanApproval")
    sdk._get_proj().create_about_edge(ev["id"], subj["id"], "aboutSubject")
    # Provenance surface: the point's eventId property — no aboutEvent edge.
    _graph(sdk).query(
        "MATCH (n:Point {id:$id}) SET n.eventId=$eid",
        params={"id": p["id"], "eid": ev["id"]},
    )

    state = fetch_point_epistemic_state(_graph(sdk), [p["id"]])[p["id"]]
    # #1423: same additive `status` key on the event-resolved fallback hop — and
    # the SAME absent-status rendering as the direct hop above (#9974 R1: a
    # status-less birth stores nothing, and absent READS live).
    assert _graph(sdk).query(
        "MATCH (s:Subject {id:$id}) RETURN s.status",
        params={"id": subj["id"]}).result_set == [[None]], (
        "the leg must exercise the ABSENT-status case")
    assert state["subject"] == {"id": subj["id"], "name": "Daniel",
                                "kind": "legalPerson", "status": "live"}


def test_fetch_state_subject_via_event_requires_eventid(sdk):
    """#1417: the fallback requires the point's eventId property — an aboutEvent
    edge alone (legacy/content) must NOT resolve the subject anymore."""
    p = _point(sdk, content="claim wired only via content edge")
    subj = sdk._create_subject("Legacy", subjectKind="team")
    ev = sdk._create_event("legacy session", eventKind="humanApproval")
    sdk._get_proj().create_about_edge(ev["id"], subj["id"], "aboutSubject")
    # Only the (content) aboutEvent edge exists — no eventId on the point.
    sdk._get_proj().create_about_edge(p["id"], ev["id"], "aboutEvent")

    state = fetch_point_epistemic_state(_graph(sdk), [p["id"]])[p["id"]]
    assert state["subject"] is None, (
        "aboutEvent is content, not provenance — subject must not resolve"
    )


def test_fetch_state_subject_chain_not_resolved(sdk):
    """Subject reachable only via operator 2-hop → None (fail-closed, D10)."""
    p = _point(sdk, content="fact about something")
    other = _point(sdk, content="the actual subject claim")
    subj = sdk._create_subject("Wrong Subject", subjectKind="other")
    sdk._get_proj().create_about_edge(other["id"], subj["id"], "aboutSubject")
    sdk._create_operator("IMPL", p["id"], [other["id"]])

    state = fetch_point_epistemic_state(_graph(sdk), [p["id"]])[p["id"]]
    assert state["subject"] is None, "chain-derived subject must NOT resolve (fail-closed)"


def test_fetch_state_superseded_by(sdk):
    old = _point(sdk, content="old claim that is now wrong")
    new = _point(sdk, content="replacement claim with the truth")
    sdk._supersede_point(old["id"], new["id"])

    state = fetch_point_epistemic_state(_graph(sdk), [old["id"]])[old["id"]]
    assert state["status"] == "superseded"
    assert state["superseded_by"] is not None
    assert state["superseded_by"]["id"] == new["id"]
    assert "replacement claim" in state["superseded_by"]["content_snippet"]


def test_fetch_state_supersedes(sdk):
    old = _point(sdk, content="old claim")
    new = _point(sdk, content="new claim")
    sdk._supersede_point(old["id"], new["id"])

    state = fetch_point_epistemic_state(_graph(sdk), [new["id"]])[new["id"]]
    assert any(s["id"] == old["id"] for s in state["supersedes"])


def test_searchresult_to_dict_additive(sdk):
    """Promoted fields emitted when set, absent when not — additive contract."""
    plain = SearchResult(id="p1", content="c", point_kind="statement", scores=SearchScores(rrf=0.01))
    d = plain.to_dict()
    assert "status" not in d and "superseded_by" not in d and "subject" not in d

    decorated = SearchResult(
        id="p2", content="c", point_kind="statement", scores=SearchScores(rrf=0.01),
        status="superseded",
        superseded_by={"id": "new-1", "content_snippet": "replacement", "created_at": "x"},
        supersedes=[{"id": "old-1", "content_snippet": "old", "created_at": "y"}],
        subject={"id": "s-1", "name": "Team", "kind": "team"},
    )
    d2 = decorated.to_dict()
    assert d2["status"] == "superseded"
    assert d2["superseded_by"]["id"] == "new-1"
    assert d2["supersedes"][0]["id"] == "old-1"
    assert d2["subject"]["name"] == "Team"
    # legacy keys still present
    assert d2["id"] == "p2" and d2["similarity"] == 0.01


# ── #6976: the id predicate must survive a following clause ──────────────
#
# Measured on the canonical instance (FalkorDB 6.0.0; re-measured on 6.0.1 /
# graph module 60001): `MATCH (n:Point) WHERE n.id IN $ids` followed by a MATCH
# that re-binds `n` OR carries a RELATIONSHIP pattern is planned as a WHOLE-GRAPH
# read — the rows come back carrying OTHER points' ids (or a NULL `n`) and a
# point with live relationships reads as having none. Measured NOT to drop:
# OPTIONAL MATCH, CALL, a node-only MATCH, and `-[r*1..3]-` (see the trigger
# notes in `unbarred`). Every reader here builds its
# result dict from the REQUESTED ids, so those rows were silently discarded and
# a point with live relationships read as having none — `expand_relationships`
# returned `[]` for a point that had two
# (`sdk.py: expand_relationships` → `get_relationships(...).get(point_id, [])`).
#
# The fix is a load-bearing `WITH <var>` between the predicate and the next
# clause (or folding the predicate into the same MATCH as the expansion).
#
# WHICH TEST ACTUALLY GUARDS THIS — measured by mutating the fix and re-running:
#   * ``test_no_query_loses_its_id_predicate`` FAILS without the ``WITH``. It is
#     the regression guard — for every site, once the CALL-body import is
#     excluded (a `WITH` inside `CALL { … }` is not a barrier; see the test).
#   * the behavioural tests CANNOT fire on the unit lane: its 4.20.4 engine
#     binds this shape, so do not "enlarge the fixture" hoping they will catch
#     it. Precisely: ``test_id_predicate_does_not_leak_other_points`` is blind by
#     construction (``get_relationships`` pre-seeds its dict from the requested
#     ids and drops rows whose pid is unknown), but
#     ``test_point_with_relationships_does_not_read_as_empty`` is NOT blind —
#     ``assert out[a["id"]]`` would fail on an engine that drops the predicate.
#     It passes because this lane's engine binds, not because it cannot see it.
#   * the unit lane cannot reproduce the defect at all — the 4.20.4 test engine
#     BINDS this shape while the 6.0.0 canonical instance drops it (see the
#     module comment in tortoise/search_engine.py), which is exactly why the
#     static guard is the rail.
#
# REPRODUCIBILITY (measured on 6.0.1, graph module 60001 @
# 127.0.0.1:16379): the drop IS live here. The VERBATIM pre-fix
# `get_relationships` query on a two-triple graph returns 4 distinct ids for a
# 1-id request; the identical string with `WITH n` returns 1. On 4.20.4
# (`:6379`, module 42004) the unbarred query binds — which is why the unit lane
# cannot see the defect and this static rail is the guard. Treat an offender as
# a LIVE leak, not as a convention.


def test_point_with_relationships_does_not_read_as_empty(sdk):
    a = _point(sdk, content="claim A content for 6976")
    b = _point(sdk, content="claim B content for 6976")
    sdk._create_operator("IMPL", a["id"], [b["id"]])

    out = get_relationships(_graph(sdk), [a["id"]])
    assert set(out) == {a["id"]}, "keys must be exactly the requested ids"
    assert out[a["id"]], (
        "a point with an operator edge read as having none — the id predicate "
        "did not bind (#6976)"
    )
    assert b["id"] in {e["related_id"] for e in out[a["id"]]}


def test_id_predicate_does_not_leak_other_points(sdk):
    """Two independent pairs: asking about one must not return the other's."""
    a = _point(sdk, content="claim A content for 6976")
    b = _point(sdk, content="claim B content for 6976")
    c = _point(sdk, content="claim C content for 6976")
    d = _point(sdk, content="claim D content for 6976")
    sdk._create_operator("IMPL", a["id"], [b["id"]])
    sdk._create_operator("IMPL", c["id"], [d["id"]])

    out = get_relationships(_graph(sdk), [a["id"]])
    assert set(out) == {a["id"]}
    related = {e["related_id"] for e in out[a["id"]]}
    assert d["id"] not in related, (
        "a relationship belonging to an unrequested point leaked into the "
        "result — the id predicate did not bind (#6976)"
    )


def test_no_query_loses_its_id_predicate():
    """#6976 — forbid the shape outright so a silent wrong read cannot return.

    The scan is parser-based: it walks every string constant (implicit
    concatenation is already folded into one), the string fragments inside a
    list/tuple/set/dict literal, and `+`-joined expressions. What it cannot see
    is what the parser cannot see — a query assembled at runtime from a
    variable, or from pieces joined by a call whose arguments are not literals.
    Prose in a docstring IS scanned (it is a string constant), so quoting the
    bad shape in prose will be flagged; that is a false positive to fix at the
    prose, not a hole.

    Boundaries and LIMITATIONS, stated as measured rather than as guarantees:
      * the window ends at `WITH` or `UNION`. A `WITH` INSIDE a `CALL { … }`
        body therefore truncates the window — incidentally, not because the
        subquery's argument import is being modelled — and a `UNION` leg counts
        as a separate query (reading the second leg's `(m)` as a re-binding of
        the first leg's variable was a false positive at navigation.py:62).
      * the trigger is a DELIBERATE OVER-APPROXIMATION (see `rel_pattern`): a hit
        may be a false positive, and the fix is to ADD the barrier, never to
        weaken the trigger.
      * KNOWN LIMITATION — this is a coverage-increasing REGRESSION GUARD, not a
        soundness proof. Four review cycles each found predicate/relationship
        SYNTAX that this scanner cannot recognise, so it reports SAFE while
        6.0.1 LEAKS (each measured; each had ZERO live sites in the tree, but
        re-scan before assuming a shape is absent): `(n.id) IN $ids`,
        `n['id'] IN $ids`, `$want = n.id`, `n.id /* c */ IN $ids`, and the
        whitespace relationship form `MATCH (o) - - (p)`. A green rail is
        COVERAGE, not absence — the sound alternative (demand a barrier after
        ANY `WHERE`, no predicate parsing at all) was measured at 63 tree sites
        and is therefore not adoptable. A query-executor-level assertion is the
        structural fix for this class; this rail does not claim to be it.
      * the predicate regex is property-GENERAL (`<var>.<prop> <op> …`),
        case-insensitive, tolerant of backtick quoting and of a parenthesised
        RIGHT-hand side — because the engine drops the predicate for ANY
        property, not only `id` (measured on 6.0.0 for `.pointKind` and
        `.status` as well).
    """
    import ast
    import pathlib
    import re

    root = pathlib.Path(__file__).resolve().parent.parent / "tortoise"
    pred = re.compile(
        r"(?:WHERE|AND|OR)\s*\(?\s*(?:NOT\s*)?\(?\s*`?([A-Za-z_][A-Za-z0-9_]*)`?\s*\.\s*`?"
        r"[A-Za-z_][A-Za-z0-9_]*`?\s*(?:"
        # ANY right-hand side. `\x00` (a runtime fragment) is allowed: excluding
        # it made an f-string RHS a silent miss — `f"…WHERE n.id IN {ids_} …"`.
        # `\x01` cannot appear here: the scan splits on it before matching.
        r"(?:<>|!=|>=|<=|CONTAINS|STARTS\s+WITH|ENDS\s+WITH|IN|LIKE|[=><])\s*(?=[^\s)\]\x01])"
        # `IS [NOT] NULL` has no right-hand side and was a silent miss too
        # (measured leaking on 6.0.1; 11 live sites, none in the leaking shape).
        r"|IS\s+(?:NOT\s+)?NULL"
        r")",
        re.IGNORECASE,
    )

    # A RELATIONSHIP pattern in a following clause CAN drop the predicate even
    # when that clause never mentions the variable: measured on 6.0.1,
    # `… WHERE n.id IN $ids MATCH (o)-[r]-(p) RETURN n` returns rows whose n.id
    # is None for a 1-id request, while `MATCH (o:Point)` (node-only) binds.
    #
    # THE DISCRIMINATOR (measured 2026-10-04, and the reason this is not simply
    # "any relationship pattern"). A following required MATCH DROPS the
    # predicate iff it either
    #   (a) mentions the PREDICATE variable — `MATCH (n)-[r]-(o)`; or
    #   (b) carries a relationship pattern and mentions NO variable already
    #       bound by the predicate's OWN MATCH clause — `MATCH (o)-[r]-(p)`,
    #       `MATCH (o)--(p)`.
    # It BINDS when it is node-only, or when it carries a relationship pattern
    # but re-uses a pre-bound NON-predicate variable. That last case is not
    # hypothetical: running this rail against a clean origin/main tree flagged 5
    # sites — commit_ops.py:384/385/421, hosted_api.py:13476 — which are all the
    # SAME operator-lookup shape,
    #   MATCH (o:Point {is_operator:true, op_type:'IMPL'})-[:IMPL {idx:0}]->(s)
    #   WHERE s.id = $src  MATCH (o)-[:IMPL {idx:1}]->(d)  WHERE d.id = $dst
    # where the following MATCH re-uses the anchor `o`. Measured on 6.0.1 with
    # two operators holding disjoint idx:0/idx:1 endpoints: UNBARRED returns
    # [['A','B']] for $src='A',$dst='B' — the predicate is HONOURED — so all 5
    # were FALSE POSITIVES, and without this clause the rail cannot be green on
    # main and cannot land. Check (b) is what removes them.
    #
    # STILL AN OVER-APPROXIMATION: a node-only MATCH INTERVENING before the
    # relationship MATCH (`MATCH (x:Point) MATCH (o)-[r]-(p)`) binds but is still
    # flagged, and `-[r*1..3]-` binds while `-[r*1]` drops. Both are latent (no
    # live site). Resolve a hit by ADDING THE BARRIER, never by weakening this
    # trigger. `--` is included because the bracket-less undirected form leaks.
    rel_pattern = re.compile(r"-\s*\[|<-|->|--")
    # Clause keywords that END a clause (so the predicate's own pattern text can
    # be isolated) and the node-pattern variable extractor.
    clause_any = re.compile(
        r"\b(?:OPTIONAL\s+MATCH|MATCH|WITH|UNION|CALL)\b", re.IGNORECASE
    )
    pat_var = re.compile(r"\(\s*`?([A-Za-z_][A-Za-z0-9_]*)`?\s*(?::|\s*[,)\]\s])")

    def _vars(text: str) -> set[str]:
        """Node-pattern variables in a clause's pattern text."""
        return set(pat_var.findall(text))

    def _rebinds(var: str, text: str) -> bool:
        """Does ``text`` re-bind ``var`` as a NODE PATTERN endpoint?

        Necessary but NOT sufficient: a following clause that drops the variable
        need not mention it at all (a relationship pattern does it — see
        `rel_pattern`). Do not read a False from here as "safe".
        """
        return (
            re.search(
                # The `(?<![A-Za-z0-9_])` lookbehind is LOAD-BEARING: without it
                # `RETURN count(m)` matches `(m)` as if it were a node pattern and
                # the rail reports a live leak that does not exist (found while
                # widening the operator set — hosted_api.py:14998 and
                # projection/entities.py:2887 were both this false positive).
                r"(?<![A-Za-z0-9_])\(\s*`?" + re.escape(var) + r"`?\s*(?::|\s*[,)\]\s])",
                text,
                re.IGNORECASE,
            )
            is not None
        )
    clause = re.compile(r"\b(OPTIONAL\s+MATCH|MATCH|CALL)\b", re.IGNORECASE)
    # A `UNION` starts a NEW query branch, so the predicate's branch ends there.
    # navigation.py:62's `WHERE NOT m.id IN $visited … UNION MATCH (…)<-[r]-(m)`
    # is two independent legs; reading the second leg's `(m)` as a re-binding of
    # the first leg's variable was a FALSE POSITIVE of the widened walk.
    branch_end = re.compile(r"\b(WITH|UNION)\b", re.IGNORECASE)
    # ANY clause keyword ends a clause body. The re-bind test must not look past
    # the MATCH it is judging into a later clause — projection/entities.py:2887
    # is safe (`MATCH (s:Source {url:$url})` does not re-bind the predicate's
    # `old`) but a `WITH old, …, size([(old)-[x]-(y) | x])` further down made an
    # unbounded scan call it a live leak.
    body_end = re.compile(
        r"\b(OPTIONAL\s+MATCH|MATCH|CALL|WITH|WHERE|RETURN|DELETE|DETACH|SET|"
        r"REMOVE|CREATE|MERGE|UNWIND|ORDER\s+BY|SKIP|LIMIT|UNION|FOREACH)\b",
        re.IGNORECASE,
    )

    # ── a barrier held in a MODULE CONSTANT (measured false positive) ─────────
    # `tortoise/ep.py` builds its id-anchor barrier ONCE (`_EP_ANCHOR_BARRIER =
    # "WITH * "`, #6211) and splices it into its pass queries as an `ast.Name`.
    # An AST scan sees only the NAME, and this rail's contract for an
    # unresolvable fragment is "unknown — assume no barrier", so 5 sites read as
    # UNBARRED while the shipped query text carries the barrier.
    #
    # `WITH *` IS load-bearing, MEASURED on FalkorDB 6.0.1 (ver 60001) with the
    # shipped shapes (`:Point` A/B/C/D, IMPL A→B and C→D, OP1→A, OP1→B, OP2→C,
    # 1-id request $ids = ['A']):
    #   site 1267 shape  unbarred: A/B, B/A, C/D, D/C   WITH *: A/B
    #   site 1629 shape  unbarred: OP1/A, OP2/C          WITH *: OP1/A
    #   site 1353/1550   unbarred: A/B, B/A              WITH *: A/B
    # So the shipped queries are correct and the blind spot is the SCANNER's. It
    # is closed by folding MODULE-LEVEL string constants — not by weakening the
    # trigger, and not by inlining the barrier at every call site (which would
    # re-red the rail the next time a site reuses the constant).
    #
    # FAIL-CLOSED BY CONSTRUCTION: a name is folded only when the WHOLE tree
    # binds it EXACTLY ONCE, and that one binding is a plain module-level
    # `Assign` whose expression folds to a literal. Every other binding shape
    # this census enumerates makes it unfoldable — a parameter or local that
    # SHADOWS the constant (the module value would be a wrong answer at that use
    # site), a module-level `if`/`for`/`try`/`global` REBINDING, an
    # `AnnAssign`/`AugAssign`, a call, an f-string, an import alias, a `del`, a
    # `match` pattern (`MatchAs`/`MatchStar`/`MatchMapping.rest`), a PEP 695 type
    # parameter. `const_barrier`, `const_not_a_barrier`, `const_rebound`,
    # `const_unfoldable`, `const_shadowed_by_param` and
    # `const_conditional_rebind` below pin both directions; the census is a
    # deliberate list of BINDING NODES, so a shape it does not enumerate is the
    # one way this can still under-count (review cycle 2 named
    # `MatchMapping.rest` and PEP 695 params — both are counted now).
    const: dict[str, str] = {}
    _TYPE_PARAM_NODES = tuple(
        n for n in (getattr(ast, name, None)
                    for name in ("TypeVar", "ParamSpec", "TypeVarTuple"))
        if n is not None
    )

    def _const_value(node, known):
        """Fold an expression to a literal string, or None if it cannot be.

        ``known`` is the set of names ALREADY proven foldable — never `const`
        itself, so a constant defined in terms of another one inherits that
        one's proof and nothing weaker.
        """
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        if isinstance(node, ast.Name):
            return known.get(node.id)
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            left, right = (_const_value(node.left, known),
                           _const_value(node.right, known))
            if left is None or right is None:
                return None
            return left + right
        return None

    def _collect_constants(tree) -> None:
        """Refill ``const`` with this module's provably-constant string names.

        Two passes, both required: candidate VALUES come from module-level plain
        assignments in source order (so `_B = _A + "x"` can fold), and the name
        is only accepted if a whole-tree count of its bindings is exactly ONE —
        the module-level assignment itself. A name bound anywhere else is a
        name whose value at a use site cannot be proved, which is exactly what
        the scanner must keep answering `\x00` for.
        """
        const.clear()
        # Pass 1: the module-level plain assignments, and how many there are.
        module_assigns: dict[str, int] = {}
        exprs: list[tuple[ast.expr, list[str]]] = []
        for stmt in tree.body:
            if not isinstance(stmt, ast.Assign):
                continue
            if not all(isinstance(t, ast.Name) for t in stmt.targets):
                continue  # tuple unpack (`A, B = …`) is not a literal binding
            names = [t.id for t in stmt.targets]
            for name in names:
                module_assigns[name] = module_assigns.get(name, 0) + 1
            exprs.append((stmt.value, names))
        # Pass 2: every binding of every name, anywhere in the tree.
        bindings: dict[str, int] = {}

        def _bind(name: str | None) -> None:
            if name:
                bindings[name] = bindings.get(name, 0) + 1

        for node in ast.walk(tree):
            if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
                _bind(node.id)
            elif isinstance(node, ast.arg):
                _bind(node.arg)
            elif isinstance(node, (ast.Global, ast.Nonlocal)):
                for name in node.names:
                    _bind(name)
            elif isinstance(node, ast.ExceptHandler):
                _bind(node.name)
            elif isinstance(node, (ast.MatchAs, ast.MatchStar)):
                # A `match` pattern BINDS these (`case x:` / `case [*rest]:`)
                _bind(getattr(node, "name", None))
            elif isinstance(node, ast.MatchMapping):
                # `case {**rest}:` binds `rest` — a MatchMapping, not a MatchAs
                _bind(node.rest)
            elif isinstance(node, _TYPE_PARAM_NODES):
                # PEP 695 `def f[T](…)` scopes a TYPE PARAMETER named T
                _bind(getattr(node, "name", None))
            elif isinstance(node, (ast.Import, ast.ImportFrom)):
                for alias in node.names:
                    _bind((alias.asname or alias.name).split(".")[0])
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef,
                                   ast.ClassDef)):
                _bind(node.name)
        # Fold, in source order, against names already proven.
        resolved: dict[str, str] = {}
        for expr, names in exprs:
            if not all(module_assigns.get(n) == 1 and bindings.get(n) == 1
                       for n in names):
                continue
            value = _const_value(expr, resolved)
            if value is None:
                continue
            for name in names:
                resolved[name] = value
        const.update(resolved)

    def _strings(node):
        """The query text a node contributes, or None if it contributes none.

        Using the PARSER is what makes this correct: implicit concatenation
        across lines is already folded into ONE Constant, a comment is not a
        string at all, an assignment line is irrelevant, and an inline barrier
        (`… WHERE n.id IN $ids WITH n `) is part of the same string. A
        line-based scan got every one of those wrong (#7050 review P2).
        """
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        if isinstance(node, ast.JoinedStr):
            parts: list[str] = []
            for piece in node.values:
                if isinstance(piece, ast.Constant) and isinstance(piece.value, str):
                    parts.append(piece.value)
                else:
                    parts.append(" \x00 ")  # expression placeholder
            return "".join(parts)
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            left, right = _strings(node.left), _strings(node.right)
            if left is not None or right is not None:
                return (left or " \x00 ") + (right or " \x00 ")
        if isinstance(node, ast.Call):
            # ``"…".join([frag, frag])`` IS one query — the elements are joined
            # at runtime, so a predicate in one and a MATCH in another belong to
            # the same statement (review P2: an earlier AST rewrite lost this).
            if (
                isinstance(node.func, ast.Attribute)
                and node.func.attr == "join"
                and len(node.args) == 1
                and isinstance(node.args[0], (ast.List, ast.Tuple))
            ):
                parts = [
                    p
                    for p in (_strings(e) for e in node.args[0].elts)
                    if p is not None
                ]
                return " \x00 ".join(parts) if parts else None
            return " \x00 "  # a fragment only known at runtime
        if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
            # SIBLINGS, not one query: a list of query strings is not joined by
            # the AST, so splicing them would FABRICATE an offender that exists
            # in no query (review P3). \x01 is a hard boundary the scan splits
            # on — a predicate cannot see across it.
            parts = [p for p in (_strings(e) for e in node.elts) if p is not None]
            return " \x01 ".join(parts) if parts else None
        if isinstance(node, ast.Dict):
            parts = [p for p in (_strings(v) for v in node.values) if p is not None]
            return " \x01 ".join(parts) if parts else None
        if isinstance(node, (ast.Name, ast.Attribute, ast.Subscript)):
            if isinstance(node, ast.Name) and node.id in const:
                # A one-assignment module constant is a LITERAL, not a runtime
                # fragment: resolving it is what lets a barrier held in a
                # constant be seen (see `const` above).
                return const[node.id]
            return " \x00 "  # a fragment only known at runtime
        return None

    def unbarred(source: str) -> list[str]:
        """#6976 offenders in one module's source text."""
        found: set[str] = set()
        tree = ast.parse(source)
        _collect_constants(tree)
        # The fragments INSIDE an f-string are not queries. The JoinedStr parent
        # already reconstructs the whole string (with `\x00` standing in for the
        # runtime part), and scanning a fragment ALONE TRUNCATES the query — it
        # cut `… WHERE s.id = $src MATCH (o)-[:` mid-pattern (the `{_edge_type}`
        # that finishes it lives in the next fragment) and fabricated a hit at
        # commit_ops.py:385 while the parent, which sees the whole pattern, was
        # correctly silent. Skip them.
        inner: set[int] = set()
        for n in ast.walk(tree):
            if isinstance(n, ast.JoinedStr):
                inner.update(id(v) for v in n.values)
            elif isinstance(
                n,
                (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef),
            ) and n.body:
                first = n.body[0]
                if (
                    isinstance(first, ast.Expr)
                    and isinstance(first.value, ast.Constant)
                    and isinstance(first.value.value, str)
                ):
                    inner.add(id(first.value))
        for node in ast.walk(tree):
            if id(node) in inner:
                continue
            text = _strings(node)
            if text is None:
                continue
            # \x01 separates SIBLING string literals (a list/dict of templates),
            # which are not one query; \x00 is a runtime fragment inside one
            # query. Splitting on the hard boundary is what stops a predicate in
            # one template matching a MATCH in the next (review P3).
            for segment in text.split("\x01"):
                for m in pred.finditer(segment):
                    var = m.group(1)
                    after = segment[m.end():]
                    # The variables bound by the PREDICATE'S OWN MATCH CLAUSE —
                    # needed by the discriminator below, because a following
                    # relationship MATCH that merely re-uses one of them (and
                    # does not name the predicate variable) BINDS. Measured.
                    _before = segment[: m.start()]
                    _kw = list(clause_any.finditer(_before))
                    clause_vars = _vars(_before[_kw[-1].end():] if _kw else _before)
                    # Walk EVERY following clause, not just the first — a
                    # re-binding clause that comes SECOND still leaks. Measured
                    # (6.0.1): `MATCH (n:Thing) WHERE n.id IN $ids MATCH
                    # (o:Thing) MATCH (n)-[r:LINK]-(p:Thing)` returns 4 distinct
                    # ids for a 1-id request, while a first-clause-only walk
                    # reported it SAFE.
                    barrier = branch_end.search(after)
                    window = after[: barrier.start()] if barrier else after
                    for cm in clause.finditer(window):
                        keyword = cm.group(1).upper()
                        # OPTIONAL MATCH and CALL were MEASURED to bind on the
                        # canonical instance, so they are not triggers (the
                        # review's P3). NB tortoise/search_engine.py's own comment
                        # claims they do trigger — the measurement is the
                        # authority; the branch's barriers in front of them are
                        # belt-and-braces (and go unprotected by this rail).
                        if keyword.startswith("OPTIONAL") or keyword == "CALL":
                            continue
                        # The judge is THAT CLAUSE'S BODY ONLY: scanning further
                        # re-flags a safe query whose LATER clause uses the
                        # variable, e.g. projection/entities.py:2887
                        # `MATCH (s:Source {url:$url})` followed by
                        # `WITH old, …, size([(old)-[x]-(y) | x])`.
                        body = window[cm.end():]
                        following = body_end.search(body)
                        if following:
                            body = body[: following.start()]
                        if _rebinds(var, body) or (
                            rel_pattern.search(body)
                            and not (_vars(body) & clause_vars)
                        ):
                            found.add(f"{node.lineno} ({var})")
                            break
        return sorted(found)

    # The five shapes a line-based scan got wrong (review P2). Pinned here so
    # the holes cannot quietly reopen.
    assignment = 'Q = ("MATCH (n:Point) WHERE n.id IN $ids " "MATCH (n)-[r:IMPL]-(o) RETURN n")'
    assert unbarred(assignment) == ["1 (n)"], assignment
    inline = 'Q = ("MATCH (n:Point) WHERE n.id IN $ids WITH n " "MATCH (n)-[r]-(o) RETURN n")'
    assert unbarred(inline) == [], inline
    long_block = (
        'Q = (\n    "MATCH (n:Point) WHERE n.id IN $ids "\n    "WITH n "\n'
        '    "MATCH (n)-[r]-(o) "\n    "MATCH (o)-[r2]-(p) "\n'
        '    "WHERE p.id <> n.id "\n    "RETURN n"\n)'
    )
    assert unbarred(long_block) == [], long_block
    mixed = 'Q = ("MATCH (n:Point) WHERE n.id IN $ids " + extra + " MATCH (n)-[r]-(o) RETURN n")'
    assert unbarred(mixed) == ["1 (n)"], mixed
    call_body = 'Q = ("MATCH (n:Point) WHERE n.id IN $ids " "CALL { WITH n MATCH (n)-[r]-(o) } RETURN n")'
    # CALL never triggers the drop (measured), so the OLD expectation of an
    # offender here encoded the over-approximation the review flagged. Pinned as
    # SAFE now — if the engine's behaviour changes, this line fails loudly.
    assert unbarred(call_body) == [], call_body
    # A function call that merely LOOKS like a node pattern is not a re-binding:
    # pinned because the first cut of the widened rail reported `RETURN count(m)`
    # as a live leak at hosted_api.py:14998 (a false positive that would have sent
    # a lane hunting a non-existent #6976 site).
    fn_call = 'Q = ("MATCH (m:Membership) WHERE m.org_id <> \'\' " "MATCH (t:Team {id:m.org_id}) RETURN count(m)")'
    assert unbarred(fn_call) == [], fn_call
    # OPTIONAL MATCH never triggers it either.
    optional = 'Q = ("MATCH (n:Point) WHERE n.id IN $ids " "OPTIONAL MATCH (n)-[r]-(o) RETURN n")'
    assert unbarred(optional) == [], optional
    # A following MATCH that never MENTIONS the variable is not automatically
    # safe: with a RELATIONSHIP pattern the engine drops the predicate and NULLs
    # the variable (measured 6.0.1, 4 rows / n.id None for a 1-id request). The
    # `_rebinds`-only trigger declared this shape SAFE and pinned the leak as
    # safe — the same hole class as the first-clause-only walk.
    other_var = 'Q = ("MATCH (n:Point) WHERE n.id IN $ids " "MATCH (o)-[r]-(p) RETURN n")'
    assert unbarred(other_var) == ["1 (n)"], other_var
    # …whereas a NODE-ONLY following MATCH binds (measured), and is the shape of
    # two real sites (hosted_api.py:14998, projection/entities.py:2887) — flagging
    # those would be a false positive that sent a lane chasing a non-leak.
    node_only = 'Q = ("MATCH (n:Point) WHERE n.id IN $ids " "MATCH (o:Point) RETURN n")'
    assert unbarred(node_only) == [], node_only
    # The 5 measured FALSE POSITIVES on main's tree (commit_ops.py:384/385/421,
    # hosted_api.py:13476): the following relationship MATCH re-uses the
    # pre-bound anchor `o` and never names the predicate variable `s`, so it
    # BINDS (measured on 6.0.1: UNBARRED returns [['A','B']] for $src='A').
    # Without this the rail is red on main and cannot land.
    prebound_reuse = (
        'Q = ("MATCH (o:Point {is_operator:true, op_type:\'IMPL\'})-'
        '[:IMPL {idx:0}]->(s) WHERE s.id = $src "'
        ' "MATCH (o)-[:IMPL {idx:1}]->(d) WHERE d.id = $dst RETURN s.id")'
    )
    assert unbarred(prebound_reuse) == [], prebound_reuse
    # …but a relationship MATCH naming NOTHING pre-bound still leaks (check (b)).
    no_prebound = 'Q = ("MATCH (s:Point {id:1})-[:r]->(o) WHERE s.id = $src " "MATCH (a)-[:q]->(b) RETURN s.id")'
    assert unbarred(no_prebound) == ["1 (s)"], no_prebound
    # The bracket-less undirected form leaks too, and a bracket-requiring trigger
    # missed it (third-cycle P1): measured 6 rows, n.id None for a 1-id request.
    bare_dash = 'Q = ("MATCH (n:Point) WHERE n.id IN $ids " "MATCH (o)--(p) RETURN n")'
    assert unbarred(bare_dash) == ["1 (n)"], bare_dash
    # `NOT(` with no space, and `IS [NOT] NULL` (no right-hand side): both were
    # invisible to `pred` and both leak on 6.0.1.
    not_nospace = 'Q = ("MATCH (n:Point) WHERE NOT(n.id IN $v) " "MATCH (n)-[r]-(o) RETURN n")'
    assert unbarred(not_nospace) == ["1 (n)"], not_nospace
    is_null = 'Q = ("MATCH (n:Point) WHERE n.status IS NULL " "MATCH (n)-[r]-(o) RETURN n")'
    assert unbarred(is_null) == ["1 (n)"], is_null
    # …unless a LATER clause re-binds it — the first-clause-only walk called this
    # SAFE while it leaks 4 distinct ids for a 1-id request on 6.0.1.
    second_clause = 'Q = ("MATCH (n:Thing) WHERE n.id IN $ids " "MATCH (o:Thing) MATCH (n)-[r:LINK]-(p:Thing) RETURN n.id")'
    assert unbarred(second_clause) == ["1 (n)"], second_clause
    # A NEGATED predicate is the same drop and was invisible (4 live sites:
    # sdk.py:20567, hosted_api.py:8042, navigation.py:63,65).
    negated = 'Q = ("MATCH (n:Point) WHERE NOT n.id IN $v " "MATCH (n)-[r]-(o) RETURN n")'
    assert unbarred(negated) == ["1 (n)"], negated
    # An f-string RHS is a runtime fragment (\x00), not a reason to miss it.
    fstring = 'Q = f"MATCH (n:Point) WHERE n.id IN {ids_} MATCH (n)-[r]-(o) RETURN n"'
    assert unbarred(fstring) == ["1 (n)"], fstring
    # The widened operator set (review P2): every one of these was MEASURED
    # leaking on the canonical engine and every one was invisible before.
    for op in ("<>", "!=", ">=", ">", "<", "CONTAINS", "STARTS WITH"):
        q = f'Q = ("MATCH (n:Point) WHERE n.id {op} $v " "MATCH (n)-[r]-(o) RETURN n")'
        assert unbarred(q) == ["1 (n)"], (op, q)
    # …and non-parameter right-hand sides, also measured leaking.
    for rhs in ("true", "42", "toLower($v)", "['p0']", "'p0'"):
        q = f'Q = ("MATCH (n:Point) WHERE n.id = {rhs} " "MATCH (n)-[r]-(o) RETURN n")'
        assert unbarred(q) == ["1 (n)"], (rhs, q)
    # Coverage the AST rewrite initially LOST against the line-scan it replaced
    # (review P2): a query assembled from string fragments in a list/tuple/dict.
    joined = 'Q = "\\n".join(["MATCH (n:Point) WHERE n.id IN $ids ", "MATCH (n)-[r]-(o) RETURN n"])'
    assert unbarred(joined) == ["1 (n)"], joined
    # The defect is property-GENERAL, not `.id`-only (measured on 6.0.0 for
    # `.pointKind` and `.status` too) — so the rail must not be either.
    other_prop = 'Q = ("MATCH (n:Point) WHERE n.pointKind IN $k " "MATCH (n)-[r]-(o) RETURN n")'
    assert unbarred(other_prop) == ["1 (n)"], other_prop
    # Tolerances: parentheses, uppercase variable, lowercase keyword.
    tolerant = 'Q = ("MATCH (N:Point) WHERE (N.id IN $ids) match (N)-[r]-(o) RETURN N")'
    assert unbarred(tolerant) == ["1 (N)"], tolerant
    # Backtick-quoted variable.
    backtick = 'Q = ("MATCH (`n`:Point) WHERE `n`.id IN $ids MATCH (`n`)-[r]-(o) RETURN `n`")'
    assert unbarred(backtick) == ["1 (n)"], backtick
    # The drop is RHS-AGNOSTIC (measured on 6.0.0 with a LITERAL right-hand side:
    # unbarred 10000 rows / 2642 foreign ids, barred 8 rows / 1 id), so a rail
    # that only saw `$param` was blind to the natural literal form.
    literal_rhs = 'Q = ("MATCH (n:Point) WHERE n.id = \'p0\' " "MATCH (n)-[r]-(o) RETURN n")'
    assert unbarred(literal_rhs) == ["1 (n)"], literal_rhs
    list_rhs = 'Q = ("MATCH (n:Point) WHERE n.id IN [\'p0\'] " "MATCH (n)-[r]-(o) RETURN n")'
    assert unbarred(list_rhs) == ["1 (n)"], list_rhs
    # No whitespace between the keyword and the predicate (also measured leaking).
    no_space = 'Q = ("MATCH (n:Point) WHERE(n.id = \'p0\') " "MATCH (n)-[r]-(o) RETURN n")'
    assert unbarred(no_space) == ["1 (n)"], no_space
    # ── the module-constant fold (both directions) ──
    # A barrier held in a single-assignment module constant IS a barrier: this is
    # the `ep.py` shape that reddened `test-slow (a)` on main, measured above.
    const_barrier = (
        '_BARRIER = "WITH * "\n'
        'Q = ("MATCH (n:Point) WHERE n.id IN $ids " + _BARRIER '
        '+ "MATCH (n)-[r]-(o) RETURN n")'
    )
    assert unbarred(const_barrier) == [], const_barrier
    # …and a constant that is NOT a barrier still flags. Resolving a constant must
    # never be mistaken for resolving the SHAPE: `#6976` fires on what the text
    # says, and "an anchor comment" is not a barrier (measured: cost only).
    const_not_a_barrier = (
        '_ANCHOR = "/* anchor */ "\n'
        'Q = ("MATCH (n:Point) WHERE n.id IN $ids " + _ANCHOR '
        '+ "MATCH (n)-[r]-(o) RETURN n")'
    )
    assert unbarred(const_not_a_barrier) == ["2 (n)"], const_not_a_barrier
    # A REBOUND name is unresolvable by construction (the value at the use site
    # is a guess), so it keeps the unbarred verdict.
    const_rebound = (
        '_BARRIER = "WITH * "\n'
        '_BARRIER = compute()\n'
        'Q = ("MATCH (n:Point) WHERE n.id IN $ids " + _BARRIER '
        '+ "MATCH (n)-[r]-(o) RETURN n")'
    )
    assert unbarred(const_rebound) == ["3 (n)"], const_rebound
    # A constant that does not FOLD (a call, an f-string) is still a runtime
    # fragment — the conservative path is unchanged.
    const_unfoldable = (
        'CALL = make_barrier()\n'
        'Q = ("MATCH (n:Point) WHERE n.id IN $ids " + CALL '
        '+ "MATCH (n)-[r]-(o) RETURN n")'
    )
    assert unbarred(const_unfoldable) == ["2 (n)"], const_unfoldable
    # A PARAMETER / LOCAL that SHADOWS the constant name is NOT the module value:
    # folding scope-blind would answer a barrier the code does not have (found by
    # the review cycle — the module-wide binding count is what closes it).
    const_shadowed_by_param = (
        '_BARRIER = "WITH * "\n'
        'def f(_BARRIER):\n'
        '    return ("MATCH (n:Point) WHERE n.id IN $ids " + _BARRIER '
        '+ "MATCH (n)-[r]-(o) RETURN n")\n'
    )
    assert unbarred(const_shadowed_by_param) == ["3 (n)"], const_shadowed_by_param
    # …and the same for a module-level REBINDING the plain-assignment pass alone
    # cannot see (an `if` body). The value at the use site is a branch's guess.
    const_conditional_rebind = (
        '_BARRIER = "WITH * "\n'
        'if use_other:\n'
        '    _BARRIER = build()\n'
        'Q = ("MATCH (n:Point) WHERE n.id IN $ids " + _BARRIER '
        '+ "MATCH (n)-[r]-(o) RETURN n")'
    )
    assert unbarred(const_conditional_rebind) == ["4 (n)"], const_conditional_rebind
    # …and the two binding shapes review cycle 2 named as uncounted: a
    # `case {**rest}` mapping rest and a PEP 695 type parameter.
    const_match_mapping_rest = (
        '_BARRIER = "WITH * "\n'
        'def f(v):\n'
        '    match v:\n'
        '        case {**_BARRIER}:\n'
        '            pass\n'
        '    return ("MATCH (n:Point) WHERE n.id IN $ids " + _BARRIER '
        '+ "MATCH (n)-[r]-(o) RETURN n")\n'
    )
    assert unbarred(const_match_mapping_rest) == ["6 (n)"], const_match_mapping_rest
    const_type_param = (
        '_BARRIER = "WITH * "\n'
        'def f[_BARRIER](v):\n'
        '    return ("MATCH (n:Point) WHERE n.id IN $ids " + _BARRIER '
        '+ "MATCH (n)-[r]-(o) RETURN n")\n'
    )
    assert unbarred(const_type_param) == ["3 (n)"], const_type_param

    offenders: list[str] = []
    scanned = 0
    unparseable: list[str] = []
    paths = sorted(root.rglob("*.py"))
    for path in paths:
        try:
            hits = unbarred(path.read_text(encoding="utf-8", errors="replace"))
        except SyntaxError:
            # Counted, not skipped: a file the scan cannot read is COVERAGE THIS
            # RAIL DOES NOT HAVE, and silently excluding it let the count stay
            # green while the file went unscanned (review P3).
            unparseable.append(path.name)
            continue
        scanned += 1
        offenders.extend(f"{path.name}:{hit}" for hit in hits)
    # A scan that reads nothing passes vacuously. The floor is measured, not
    # nominal: 190 files under tortoise/ at the time of writing, so a rename or
    # relocation that drops the package out from under the scan reds this instead
    # of silently disarming the only rail for this defect (review P3). Neither
    # this floor nor the margin below can catch a SINGLE small subpackage
    # disappearing (the largest is 6 files against 9 files of headroom); they
    # catch a collapse of 10+ files. Stated plainly rather than overclaimed.
    assert scanned >= 180, (
        f"the shape scan read only {scanned} files under {root} — it is not "
        "looking at the package, so its silence means nothing"
    )
    # The subpackages hold 24 of the 190 files; <15 means 10+ subpackage files
    # went missing or the scan stopped descending. Deliberately coarse: naming the
    # directories would break on every legitimate package reshuffle.
    non_root = sum(1 for p in paths if p.parent != root)
    assert non_root >= 15, (
        f"the shape scan reached only {non_root} files outside {root} — "
        "subpackage coverage has collapsed (#6976)"
    )
    assert not unparseable, (
        "the shape scan could not parse " + ", ".join(unparseable)
        + " — those files are unscanned, so this rail's silence does not cover "
        "them (#6976)"
    )
    assert not offenders, (
        "these queries filter a variable and then re-bind it in a following "
        "clause with no load-bearing `WITH <var>` in between. On the canonical "
        "6.0.1 instance the predicate IS dropped and the query returns OTHER "
        "points' rows (#6976) — add the `WITH <var>` between the predicate and "
        "the next clause: " + ", ".join(offenders)
    )


# ── #6971: a FAILED decoration must not read as "no relationships" ──────
#
# The original silent wrong answer had two layers, and they must not be
# conflated:
#
#   1. THE CAUSE (settled, and already fixed on main) — #6976/#7155. A
#      following `MATCH` dropped the `n.id IN $ids` predicate, so Q1a returned
#      10000 rows spanning 2643 ids that were never requested and the first
#      foreign `pid` raised `KeyError` at the `point_ops[pid].append` line.
#      Reproduced independently on the canonical 6.0.1 instance (graph module
#      60001, :16379) with one requested id: unbarred 10000 rows / 2643
#      distinct ids / NOT the requested one; `WITH n` 8 rows / 1 id. The
#      `WITH n` barrier is on main and the static rail above is its guard.
#   2. THE DEGRADATION (this section) — `except Exception: return rels`
#      returned the all-empty seed as if it were a real decoration. The
#      trigger is gone, but ANY future exception in that body re-created the
#      same false PASS, so the shape is pinned here with a stubbed graph:
#      no engine version can make these tests pass vacuously.


class _RaisingGraph:
    """``graph`` stand-in whose ``query`` always raises — the except path."""

    def __init__(self, exc=None):
        self.exc = exc or RuntimeError("simulated decoration failure")

    def query(self, cypher, **kwargs):
        raise self.exc


def test_failed_decoration_is_labelled_not_silently_empty():
    """#6971 — the all-empty seed is TYPED, and still never raises (D1)."""
    out = get_relationships_bounded(_RaisingGraph(), ["p1"])
    # Retrieval safety: a decoration failure must not propagate into search.
    assert out == {"p1": []}
    assert getattr(out, "decoration_error", "") == (
        "RuntimeError: simulated decoration failure"), (
        "an all-empty decoration that came from a RAISED query must be "
        "distinguishable from a genuinely sparse point (#6971)"
    )


class _WaveMemberRaisingGraph:
    """Raises in a WAVE MEMBER (Q2-crit), after Q1a has answered.

    #14192 moved five reads onto worker threads, so "a raise resets the batch"
    has a new entrance: a thunk submitted to ``_ReadWave``. ``result()`` must
    re-raise it on the CONSUMING thread, or the #6971 false PASS comes back with
    an empty-but-unlabelled decoration. Distinguished from Q1a by its params:
    only the Q2-* reads carry ``op_ids``/``raw_cap``.
    """

    def query(self, cypher, params=None, **kwargs):
        params = params or {}
        if "raw_cap" in params:  # Q2-crit
            raise RuntimeError("simulated wave-member failure (Q2-crit)")

        class _R:
            def __init__(self):
                self.result_set = [["p1", "IMPL", 0, "op1", "mechanism",
                                    "pred", None]]

        return _R()


def test_a_raising_wave_member_resets_the_batch_and_labels_it():
    """#14192 — the new concurrency path keeps #6971's contract.

    Before the wave, only Q1a (the caller's own thread) could raise here; now a
    worker can. The whole-batch reset + ``decoration_error`` must be identical,
    because the alternative — a partially decorated batch presented as complete
    — is the false PASS #6971 exists to prevent.
    """
    out = get_relationships_bounded(_WaveMemberRaisingGraph(), ["p1"])
    assert out == {"p1": []}
    assert getattr(out, "decoration_error", "") == (
        "RuntimeError: simulated wave-member failure (Q2-crit)"), (
        "a raise inside a wave member must reach the function's handler and "
        "label the batch (#6971)")


class _UnhashableStatus:
    """Truthy and unhashable: survives the fetch, raises INSIDE the assembly.

    Used to inject a mid-assembly failure without depending on a defect: the
    fetch keeps it (``row[5] or ""`` calls ``__bool__``), and the per-peer
    assembly raises ``TypeError`` at ``is_terminal_status``'s set membership —
    which is after the PREVIOUS point was already filled.
    """

    __hash__ = None  # type: ignore[assignment]

    def __bool__(self):
        return True


class _PartialFillGraph:
    """``graph`` stand-in with TWO modes over the same two-point shape.

    DEFAULT (``fail_during_assembly=False``) — the #8504 regression fixture:
    P1's peer is healthy, P2's peer carries the persisted ``(0.0, 0.0)``
    MEASURED posterior, and the decoration must SUCCEED (no raise, both entries
    present). #8504's own test uses this mode.

    INJECTION (``fail_during_assembly=True``) — raises while assembling the
    SECOND point, for the #6971 reset invariant below. The fill loop assigns
    ``rels[pid] = entries`` point-by-point INSIDE the ``try``, so a raise while
    assembling the second point leaves the first point already filled.

    #8504 removed that invariant's original trigger — the unguarded confidence
    division (``round(alpha / (alpha + beta), 4)``) for a persisted
    ``(0.0, 0.0)`` posterior is now guarded — so the mid-assembly failure is
    INJECTED here with an unhashable peer status. The invariant #6971 pins
    (ANY failure during assembly resets the WHOLE decoration) never depended on
    which defect supplied the failure.
    """

    class _Result:
        def __init__(self, rows):
            self.result_set = rows

    def __init__(self, fail_during_assembly=False, degenerate_pair=(0.0, 0.0)):
        self.support_rows_served = 0
        self.fail_during_assembly = fail_during_assembly
        # The pair P2's peer carries. ``(0.0, 0.0)`` is the persisted state
        # #8504 is about; a subnormal pair like ``(1e-200, 1e-200)`` is the
        # SAME "unusable persisted pair" class and underflowed the sibling
        # variance division into the identical batch-wiping raise.
        self.degenerate_pair = degenerate_pair

    def query(self, cypher, **kwargs):
        params = kwargs.get("params") or {}
        if "OPTIONAL MATCH (n)-[r:CORRECTS]" in cypher:
            return self._Result([])  # Q1b: no CORRECTS edges
        if "ids" in params:
            # Q1a: one operator per requested point.
            return self._Result([
                ("P1", "IMPL", 0, "op1", "IMPL", "supports", None),
                ("P2", "IMPL", 0, "op2", "IMPL", "supports", None),
            ])
        if "raw_cap" in params:
            return self._Result([])  # Q2-crit: no critical-class peers
        if "per_op" in params:
            # Q2-support: P1's peer is healthy, P2's is degenerate (#8504) —
            # or, in injection mode, carries a status the assembly cannot hash.
            self.support_rows_served += 2
            status_b = _UnhashableStatus() if self.fail_during_assembly else ""
            return self._Result([
                ("op1", "IMPL", 0, "A", "statement", "",
                 3.0, 1.0, True, None, False),
                ("op2", "IMPL", 0, "B", "statement", status_b,
                 self.degenerate_pair[0], self.degenerate_pair[1], True, None,
                 False),
            ])
        if "m.id" in cypher:
            return self._Result([])  # Q2b: no mitigations
        return self._Result([])  # Q2f: no family counts


def test_degenerate_measured_peer_decorates_with_the_uniform_fallback():
    """#8504: a persisted (0.0, 0.0) MEASURED peer must not abort the batch.

    ``tortoise/ep.py::_write_node`` writes that pair verbatim (its #330 guard
    fixes only the derived ``confidence``), and ``ep_measured_cypher`` calls it
    MEASURED (``posterior_alpha IS NOT NULL``). The EP math itself clamps its
    own posteriors (``_beta_from_natural`` / ``moments_to_beta``), so the pair
    reaches the graph through a direct property write or a legacy graph — it is
    a state the SDK can hold and re-flush, not one its arithmetic mints. Either
    way the peer assembly's raw ``alpha / (alpha + beta)`` raised
    ``ZeroDivisionError`` for it, and per #6971's handler that discarded EVERY
    point in the batch, not just the degenerate peer.
    """
    out = get_relationships_bounded(_PartialFillGraph(), ["P1", "P2"])
    assert out.decoration_error == "", (
        "a degenerate MEASURED peer must decorate, not abort the batch")
    peers = {e["related_id"]: e["peer"] for e in out["P1"] + out["P2"]}
    assert set(peers) == {"A", "B"}, (
        "the healthy peer's entry must survive alongside the degenerate one")
    assert peers["A"]["confidence"] == 0.75, peers["A"]  # 3/(3+1)
    assert peers["B"]["confidence"] == 0.5, (
        "#330's uniform fallback is the house value for a degenerate pair, and "
        "this test double carries the PRE-#11702 11-column row shape, so the "
        "assembly takes its documented legacy branch. #11702: on the LIVE row "
        "(16 columns, so the raw α/β + mirror are present) a stored (0,0) pair "
        "is ABSENT — `confidence: None` + `ep_state: 'absent'`, the same answer "
        "`annotate_ep_batch`, `why` and all three rankers give it — and this "
        "0.5 fallback is reachable only for a double that cannot express "
        "presence. See tests/test_11702_absent_belief_state.py::"
        "test_relationship_peer_block_uses_the_shared_belief_readers. got "
        f"{peers['B']['confidence']!r}")
    assert peers["B"]["variance"] == 0.0, (
        "_beta_variance's s <= 0 guard — which is why the 0.5 mean does not "
        "read as a fabricated Beta(1,1) posterior")
    assert peers["B"]["contested"] is False, (
        "a degenerate posterior is not evidence of contest")


def test_subnormal_peer_pair_does_not_underflow_the_variance_division():
    """#8504 (sibling site): a subnormal persisted pair must not abort the batch.

    ``_beta_variance`` guards ``s <= 0`` but not the denominator it then
    divides by: for α=β=1e-200 both ``α*β`` and ``s*s`` underflow to ``0.0``,
    so the division raised ``ZeroDivisionError`` — the same failure shape one
    line under the site #8504 repairs, discarding every assembled point. A
    non-finite sum is the same class (α overflowing to ``+inf`` yielded
    ``α/inf == 0.0``: maximum disbelief rather than the neutral fallback).

    This is a stub-level unit test of the helpers' totality as reached through
    the batch assembly, not a claim that the SDK's own EP arithmetic mints such
    a pair (it clamps to >= 0.01) — the reachability is the direct property
    write ``_write_node``/legacy graphs also give the ``(0.0, 0.0)`` case.
    """
    graph = _PartialFillGraph(degenerate_pair=(1e-200, 1e-200))
    out = get_relationships_bounded(graph, ["P1", "P2"])
    assert out.decoration_error == "", (
        "a subnormal peer pair must decorate, not abort the batch: "
        f"{out.decoration_error}")
    peers = {e["related_id"]: e["peer"] for e in out["P1"] + out["P2"]}
    assert set(peers) == {"A", "B"}, (
        "the healthy peer's entry must survive alongside the subnormal one")
    assert peers["B"]["variance"] == 0.0, (
        "an underflowed/overflowed denominator carries no variance to report: "
        f"{peers['B']['variance']!r}")
    assert peers["B"]["confidence"] == 0.5, (
        "α/s is still a usable mean for a subnormal pair (0.5), so the wire "
        f"value stays the house fallback; got {peers['B']['confidence']!r}")


@pytest.mark.parametrize("degenerate_write", [
    # The pair _write_node persists (posterior arm of ep_measured_cypher).
    "SET n.posterior_alpha = 0.0, n.posterior_beta = 0.0",
    # The legacy arm of ep_measured_cypher: `ep_alpha IS NOT NULL AND NOT
    # baseline_set` — a pre-#2199 graph, which reaches the SAME division.
    "SET n.ep_alpha = 0.0, n.ep_beta = 0.0",
], ids=["measured-posterior-arm", "legacy-ep-prior-arm"])
def test_degenerate_persisted_posterior_peer_decorates_on_a_real_graph(
        sdk, degenerate_write):
    """#8504 end-to-end: the degenerate pair reaches the graph, on a real one.

    Covers BOTH arms of ``ep_measured_cypher`` that can make a ``(0.0, 0.0)``
    pair read as MEASURED — the persisted posterior ``_write_node`` writes, and
    a legacy ``ep_alpha``/``ep_beta`` pair on a graph that never got a #2199
    baseline. They coalesce into the same α/β and reach the same division, so
    pinning only the posterior arm would let a change to the coalesce or the
    legacy arm reintroduce a batch-losing raise with every test still green.

    The stub above pins the assembly arithmetic; this pins that the row
    survives the WHOLE decoration — both the in-Cypher contested projection
    (``nan`` for 0/0, not an error) and the Python assembly.
    """
    a = _point(sdk, content="claim whose only peer is degenerate")
    b = _point(sdk, content="peer carrying a degenerate (0.0, 0.0) posterior")
    sdk._create_operator("IMPL", a["id"], [b["id"]])
    _graph(sdk).query(
        "MATCH (n:Point) WHERE n.id = $id " + degenerate_write,
        params={"id": b["id"]},
    )
    out = get_relationships_bounded(_graph(sdk), [a["id"]])
    assert out.decoration_error == "", (
        "the degenerate peer aborted the whole decoration: "
        f"{out.decoration_error}")
    entries = out[a["id"]]
    assert [e["related_id"] for e in entries] == [b["id"]], entries
    # #11702: a stored (0.0, 0.0) pair is ABSENT (`α+β > 0` fails the presence
    # rule), so the LIVE row now answers `None` + `ep_state: "absent"` here —
    # the same answer `annotate_ep_batch`, `why` and all three rankers give the
    # same claim. The `0.5` fallback above survives only for a double carrying
    # the pre-#11702 11-column shape, which cannot express presence at all.
    #
    # The #8504 point still holds and is what this test guards: the peer must
    # DECORATE (no ZeroDivisionError, no batch discard) — asserted through
    # `decoration_error` and the surviving entry above.
    assert entries[0]["peer"]["confidence"] is None, entries[0]["peer"]
    assert entries[0]["peer"]["ep_state"] == "absent", entries[0]["peer"]
    # Exact, not a disjunction (#11702 review cycle 12): this is the LIVE
    # 16-column row shape, where the peer block answers `None` for "no width
    # applies" — `0.0` is the `ep` block's own rendering of the same absence,
    # so accepting either here would license the two surfaces disagreeing.
    assert entries[0]["peer"]["variance"] is None, entries[0]["peer"]
    assert entries[0]["peer"]["contested"] is False, entries[0]["peer"]


def test_partially_filled_decoration_is_reset_to_the_all_empty_seed():
    """#6971: the marker must never be stamped on a hit that HAS entries.

    ``RELATIONSHIPS_UNAVAILABLE`` asserts the hit's ``relationships`` is empty
    *because the read failed*, so the mapped decoration has to BE all-empty.
    Before the fix the raise left points assembled before it FILLED while the
    SDK stamped every hit with that "is empty" message — a self-contradicting
    payload that costs a marker-trusting consumer real edges.
    """
    graph = _PartialFillGraph(fail_during_assembly=True)
    # Pin this test's OWN premise, with no cross-test dependence: the same stub
    # in default mode must FILL P1. Without this, the (correct) all-empty reset
    # makes the final assertion pass identically whether or not a partial fill
    # ever happened, so a fixture edit that moved the injection earlier would
    # leave this test green while it no longer exercises the invariant it is
    # named for.
    pre = get_relationships_bounded(_PartialFillGraph(), ["P1", "P2"])
    assert pre["P1"], (
        "the same fixture in default mode must fill P1 — otherwise the reset "
        "assertion below proves nothing")
    out = get_relationships_bounded(graph, ["P1", "P2"])
    # Non-vacuity: the stub must actually have served P1 a real peer row and
    # reached the except path, or the assertion below proves nothing.
    assert graph.support_rows_served == 2, (
        "the stub did not reach the endpoint expansion — the partial-fill "
        "path was never exercised"
    )
    assert out.decoration_error != "", (
        "expected the mid-assembly raise to reach the except path, "
        "got a clean decoration"
    )
    assert "TypeError" in out.decoration_error, out.decoration_error
    assert out == {"P1": [], "P2": []}, (
        "a failed decoration must be all-empty for EVERY requested point — "
        "P1 was already assembled when P2 raised (#6971)"
    )


def test_failed_decoration_is_still_a_plain_dict_to_consumers():
    """The typed result must not change the return CONTRACT.

    The SDK and every direct caller read it as a mapping (``.get``, ``set()``,
    equality). Keeping that true is why a typed mapping was chosen over
    re-raising or a new return shape. The no-ids early return is pinned too —
    it must not crash a caller that then reads ``decoration_error``.
    """
    out = get_relationships_bounded(_RaisingGraph(), ["p1"])
    assert isinstance(out, dict)
    assert set(out) == {"p1"}
    assert out.get("absent", []) == []
    assert get_relationships_bounded(_RaisingGraph(), []) == {}
    assert getattr(get_relationships_bounded(_RaisingGraph(), []),
                   "decoration_error", "") == ""


def test_successful_decoration_records_no_error(sdk):
    """Contrast: a real, successful decoration carries an empty error."""
    p = _point(sdk, content="lonely but healthy claim")
    out = get_relationships_bounded(_graph(sdk), [p["id"]])
    assert out == {p["id"]: []}
    assert out.decoration_error == "", (
        "only a RAISED query may set decoration_error — an empty-but-read "
        "decoration is not a failure"
    )


def test_searchresult_relationships_marker_is_additive():
    """The wire marker is emitted only when set (the #1353 D8 additive rule)."""
    from tortoise.search_engine import RELATIONSHIPS_UNAVAILABLE
    plain = SearchResult(id="p1", content="c", point_kind="statement")
    assert "relationships_unavailable" not in plain.to_dict()
    marked = SearchResult(
        id="p1", content="c", point_kind="statement",
        relationships_unavailable=RELATIONSHIPS_UNAVAILABLE)
    d = marked.to_dict()
    assert d["relationships_unavailable"] == RELATIONSHIPS_UNAVAILABLE
    # The marker never fabricates structure.
    assert d["relationships"] == []
