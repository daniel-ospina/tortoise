"""#5256 (extracted from #5038) — the ``extractedFrom`` READ-VERSION anchor.

A ``Point`` created against a ``:Source`` with a non-blank ``contentHash`` must
record **the version it was read from** as ``sourceVersion`` on its
``extractedFrom`` link, durably enough to survive a full ``rebuild_all``.

Design (settled in the scoping plan
``docs/plans/2026-09-25-5256-extractedfrom-source-version.md``):

* The **edge** is authoritative — ``r.sourceVersion`` is the per-link scalar
  (mirrors #5199's derivation anchor).
* The value is carried into the Point's **own journaled snapshot** as a declared
  ``sourceVersionTransit`` node property: a list of
  ``[raw_ref, hash]`` pairs, keyed by the Point's own ``extractedFrom``
  spelling (the journal-stable key — NOT ``resolve_source_key``'s live-time
  resolution). ``extractedFrom`` is a replay-derived
  projection (pass 2 wipes and re-creates the edges), so the value must travel
  WITH the point or it is lost. It is named ``...Transit`` (not
  ``sourceVersion``) so a Point read never shadows the canonical edge scalar
  (ONTOLOGY §4.6) with a value of a different type.
* ``_link_source`` **never** reads ``s.contentHash`` at replay time: the
  Source's in-place hash bump is unjournalled (#5024), so a re-read can record
  a version the Point was never read from — a FALSE current.
* Absent is honest-absent: no Source, or a Source with ``''``/no hash ⇒ no
  property at all (never ``''`` — it compares equal to a Source's ``''``).

Every test that pins a guard names the mutation that makes it FAIL.
"""
# #4282: `test_dedup_recommit_does_not_raise_or_diverge` was removed WITH `create_or_update_point`, one of the 26 dead public methods #4282 retired on 2026-10-27 (`tortoise/sdk_retired.py`). Every leg here drove that door, so there is no surviving subject to re-point them at.
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tortoise.api import EventAPI
from tortoise.log import EventLog
from tortoise.projection import InMemoryProjection
from tortoise.sdk import TortoiseSDK

DOC = "https://doc.example/a"
DOC2 = "https://doc.example/b"


@pytest.fixture
def prov(tmp_path):
    """(sdk, events_dir, log_path) — one shared JSONL journal for SDK + EventAPI."""
    db = os.path.join(str(tmp_path), "sv.db")
    events = tmp_path / "events"
    events.mkdir()
    log_path = events / "events.jsonl"
    sdk = TortoiseSDK(db, event_log_path=str(log_path))
    yield sdk, events, log_path
    sdk.close()


def _proj(sdk):
    return sdk._get_proj()


def _edge_version(proj, pid: str, url: str):
    """The ``r.sourceVersion`` on the (point, source) extractedFrom edge."""
    rows = proj.g.query(
        "MATCH (p:Point {id:$id})-[r:extractedFrom]->(s:Source {url:$url}) "
        "RETURN r.sourceVersion",
        params={"id": pid, "url": url}).result_set
    return rows[0][0] if rows else "NO_EDGE"


def _has_edge(proj, pid: str, url: str) -> bool:
    return _edge_version(proj, pid, url) != "NO_EDGE"


def _edge_anchor(proj, pid: str):
    """``r.sourceVersion`` on the Point's ``extractedFrom`` edge, whichever
    Source node identity the lane resolved it to — ``"NO_EDGE"`` when absent.

    Lane-agnostic on purpose: the Source node's stored ``url`` is itself not
    lane-stable when an unjournaled stub resolves differently at replay, so
    only this read pins the anchor SCALAR itself.
    """
    rows = proj.g.query(
        "MATCH (p:Point {id:$id})-[r:extractedFrom]->(:Source) "
        "RETURN r.sourceVersion",
        params={"id": pid}).result_set
    return rows[0][0] if rows else "NO_EDGE"


def _node_transit(proj, pid: str):
    """The node's ``sourceVersionTransit`` carrier, or the sentinel ``"ABSENT"``."""
    rows = proj.g.query(
        "MATCH (p:Point {id:$id}) RETURN p.sourceVersionTransit",
        params={"id": pid}).result_set
    if not rows:
        return "NO_NODE"
    return "ABSENT" if rows[0][0] is None else rows[0][0]


def _journal_point(log_path, pid: str) -> dict:
    """The LAST ``PointAdded`` payload for ``pid`` from the JSONL journal."""
    point = None
    for line in Path(log_path).read_text().splitlines():
        if not line.strip():
            continue
        ev = json.loads(line)
        if ev.get("type") == "PointAdded" and ev.get("point", {}).get("id") == pid:
            point = ev["point"]
    assert point is not None, f"no PointAdded for {pid} in the journal"
    return point


def _rebuilt(sdk, events):
    """Wipe + replay into the same graph handle; return the fresh read surface."""
    sdk._get_proj().rebuild_all(str(events), confirm_destructive=True)
    return sdk._get_proj()


# ── the stamp: edge + transit agree, and survive a rebuild ─────────────────


def test_scalar_ref_records_the_version_on_the_edge_and_the_transit(prov):
    """Input: Source(url=DOC, contentHash='h1'); Point with a SCALAR ref.

    FAILS IF the edge carries no ``sourceVersion``, OR the node carrier is
    missing/not ``[[<the Point's raw extractedFrom ref>,'h1']]``. For a canonical
    scalar ref the raw ref IS the node's stored url, so this reads the same as an
    older ``[[resolved_url,'h1']]`` phrasing — but the carrier is keyed by the RAW
    ref, never by a resolution (see the two variant tests below). The scalar form
    is the ACCEPTANCE case and the one a list-only resolver would iterate
    character-wise.
    """
    sdk, _events, _log = prov
    sdk.register_source(DOC, "document", contentHash="h1")
    p = sdk._create_point("statement", "claim", extractedFrom=DOC)

    proj = _proj(sdk)
    key = proj.g.query(
        "MATCH (s:Source {url:$url}) RETURN s.url",
        params={"url": DOC}).result_set[0][0]
    assert _edge_version(proj, p["id"], key) == "h1"
    assert _node_transit(proj, p["id"]) == [[key, "h1"]]


def test_rebuild_preserves_the_anchor_byte_for_byte(prov):
    """Acceptance 1: live == rebuild for BOTH the edge scalar and the transit.

    FAILS IF ``rebuild_all`` loses the transit (the property is not journaled),
    leaves the edge bare (pass 2 does not re-stamp), or the replay re-reads the
    Source and disagrees with the live value.
    """
    sdk, events, _log = prov
    sdk.register_source(DOC, "document", contentHash="h1")
    p = sdk._create_point("statement", "claim", extractedFrom=DOC)

    proj = _proj(sdk)
    key = proj.g.query(
        "MATCH (s:Source {url:$url}) RETURN s.url",
        params={"url": DOC}).result_set[0][0]
    live = (_edge_version(proj, p["id"], key), _node_transit(proj, p["id"]))
    assert live == ("h1", [[key, "h1"]]), f"guard: live anchor wrong: {live!r}"

    proj = _rebuilt(sdk, events)
    assert (_edge_version(proj, p["id"], key), _node_transit(proj, p["id"])) == live


def test_source_revision_after_the_read_does_not_change_the_anchor(prov):
    """Input: read at 'h1', then revise the Source to 'h2', then rebuild.

    FAILS IF the replay reads ``s.contentHash`` — the anchor would jump to 'h2'
    and the Point would claim it was read from a version it never saw (the
    false-current this design exists to prevent). The revision is JOURNALED
    (``create_source`` emits on every write), so the Source really is 'h2' after
    the rebuild; only the Point's own snapshot may decide the anchor.
    """
    sdk, events, _log = prov
    sdk.register_source(DOC, "document", contentHash="h1")
    p = sdk._create_point("statement", "claim", extractedFrom=DOC)

    sdk.register_source(DOC, "document", contentHash="h2")  # journaled revision

    proj = _rebuilt(sdk, events)
    key = proj.g.query(
        "MATCH (s:Source {url:$url}) RETURN s.url",
        params={"url": DOC}).result_set[0][0]
    assert proj.g.query(
        "MATCH (s:Source {url:$url}) RETURN s.contentHash",
        params={"url": DOC}).result_set[0][0] == "h2", \
        "guard: the rebuild must have restored the revised Source"
    assert _edge_version(proj, p["id"], key) == "h1", \
        "the replay re-read the Source — a false current"
    assert _node_transit(proj, p["id"]) == [[key, "h1"]]


def test_list_refs_survive_rebuild_with_their_versions(prov):
    """The per-link anchor must be reproducible from the journal too.

    FAILS IF the replay unions/squashes the pairs (each edge would then get the
    same hash) or if only the node transit is restored.
    """
    sdk, events, _log = prov
    sdk.register_source(DOC, "document", contentHash="h1")
    sdk.register_source(DOC2, "document", contentHash="h2")
    p = sdk._create_point("statement", "claim", extractedFrom=[DOC, DOC2])

    live = (_edge_version(_proj(sdk), p["id"], DOC),
            _edge_version(_proj(sdk), p["id"], DOC2))
    assert live == ("h1", "h2"), f"guard: live fan-out wrong: {live!r}"
    proj = _rebuilt(sdk, events)
    assert (_edge_version(proj, p["id"], DOC),
            _edge_version(proj, p["id"], DOC2)) == live


def test_url_variant_ref_keeps_the_anchor_across_rebuild(prov):
    """Input: a Source stored canonically, linked via a URL VARIANT after the
    Source record exists.

    FAILS IF the carrier is keyed by ``resolve_source_versions``' live-time
    resolution (``resolve_source_key``'s return) instead of the RAW ref — the
    carrier assertion below pins the key directly (``[[variant, 'h1']]``).

    Scope note — verified by MUTATION (``out[ref] = h`` → ``out[key] = h``): BOTH
    this test and its sibling below go RED. Here the LIVE anchor still lands (the
    live caller hands ``_link_source`` the registry, which looks the raw ref up),
    but the REPLAY edge is BARE — the pair was keyed by the live-time resolution,
    so the round-5 own-ref filter drops it for a Point whose own raw ref is the
    variant. I.e. the anchor IS lost across ``rebuild_all`` in this fixture too.
    The sibling pins the additional case where the two lanes resolve to DIFFERENT
    node urls. So this test pins the CARRIER KEY contract AND the anchor survival
    it entails — not the key alone.
    """
    sdk, events, _log = prov
    sdk.register_source(DOC, "document", contentHash="h1")
    variant = "HTTPS://Doc.Example/a/?utm_source=x"
    p = sdk._create_point("statement", "variant claim", extractedFrom=variant)

    proj = _proj(sdk)
    # A REGISTERED canonical Source resolves the variant to DOC on BOTH lanes,
    # so the edge itself lands on DOC here — this test isolates the CARRIER key.
    assert _edge_version(proj, p["id"], DOC) == "h1"
    live_carrier = _node_transit(proj, p["id"])
    proj = _rebuilt(sdk, events)
    assert _edge_version(proj, p["id"], DOC) == "h1"
    assert _node_transit(proj, p["id"]) == live_carrier
    assert live_carrier == [[variant, "h1"]], \
        "the transit must key on the raw ref, not the resolved node url"


def test_variant_ref_after_an_unjournaled_stub_keeps_the_anchor(prov):
    """CONFIRMED P1 (round 5): a Point created BEFORE the Source is registered
    mints an UNJOURNALED Source stub at the canonical spelling; the Source is
    then registered under a VARIANT spelling, so at replay pass-1 builds the
    Source node at the VARIANT url while live's node sits at the canonical one.

    The Point's ``extractedFrom.sourceVersion`` must be byte-identical live and
    after ``rebuild_all`` despite that node-identity difference, and
    ``check_consistency`` must stay healthy.

    FAILS IF the carrier (and therefore the replay lookup) is keyed by
    ``resolve_source_versions``' live-time resolution: live anchors the edge
    'h1', but at replay `_mint_source_stub` re-resolves the raw ref to a
    DIFFERENT key, `versions.get(ref)` misses, the raw-ref fallback is absent
    because the carrier was keyed by the resolution, and the replayed edge lands
    BARE — a silent live≠replay anchor loss the gate cannot see.
    """
    sdk, events, log_path = prov
    # 1. a Point before any Source: this MINTS the unjournaled canonical stub.
    sdk._create_point("statement", "first", extractedFrom=DOC)
    # 2. the Source lands on the VARIANT spelling (ON MATCH of that stub live,
    #    but a fresh record at replay pass-1, where the stub is absent).
    variant = "HTTPS://Doc.Example/a/?utm_source=x"
    sdk.register_source(variant, "document", contentHash="h1")
    # 3. a second Point linked through the variant ref.
    p = sdk._create_point("statement", "second", extractedFrom=variant)

    proj = _proj(sdk)
    live = _edge_anchor(proj, p["id"])
    assert live == "h1", f"guard: the live anchor must exist: {live!r}"
    live_carrier = _node_transit(proj, p["id"])

    proj = _rebuilt(sdk, events)
    assert _edge_anchor(proj, p["id"]) == live, \
        "the anchor was LOST across rebuild_all (live≠replay)"
    assert _node_transit(proj, p["id"]) == live_carrier
    assert live_carrier == [[variant, "h1"]], live_carrier

    from tortoise.consistency import check_consistency
    result = check_consistency(str(log_path), proj)
    assert result["ok"], result


# ── honest absent ──────────────────────────────────────────────────────────


def test_source_with_no_hash_gets_no_anchor(prov):
    """Input: a registered Source with ``contentHash=''``.

    FAILS IF ``''`` is written as the anchor — it compares EQUAL to the
    Source's ``''`` and reads as a false CURRENT (the #5199 rule).
    """
    sdk, _events, _log = prov
    sdk.register_source(DOC, "document", contentHash="")
    p = sdk._create_point("statement", "claim", extractedFrom=DOC)

    proj = _proj(sdk)
    assert _has_edge(proj, p["id"], DOC), "guard: the edge itself must exist"
    assert _edge_version(proj, p["id"], DOC) is None
    assert _node_transit(proj, p["id"]) == "ABSENT"


def test_whitespace_hash_gets_no_anchor_and_survives_rebuild(prov):
    """Input: a registered Source with a WHITESPACE-ONLY ``contentHash``.

    The producer and replay halves must apply the SAME absent rule: a blank
    hash is not a version. A truthiness test (``h`` is truthy for ``'   '``)
    admitted it on the LIVE side only — the node carried ``[[DOC, '   ']]`` and
    the edge ``r.sourceVersion='   '`` (``_anchor_on_create`` nulls only
    ``''``) while the replay predicate dropped the pair, so ``rebuild_all``
    produced a BARE edge: a ``derived = replay(journal)`` divergence reachable
    from plain SDK calls (``create_source(url, kind, contentHash='   ')``).

    FAILS IF ``resolve_source_versions`` reverts to a truthiness test (live
    would anchor) or if the replay drops what live wrote (live≠replay).
    """
    sdk, events, log_path = prov
    sdk.register_source(DOC, "document", contentHash="   ")
    p = sdk._create_point("statement", "claim", extractedFrom=DOC)

    proj = _proj(sdk)
    assert _has_edge(proj, p["id"], DOC), "guard: the edge itself must exist"
    assert _edge_version(proj, p["id"], DOC) is None, \
        "a blank hash must never reach the authoritative edge"
    assert _node_transit(proj, p["id"]) == "ABSENT"

    # Live == replay: a full rebuild must reproduce the honest-absent state.
    _rebuilt(sdk, events)
    proj = _proj(sdk)
    assert _edge_version(proj, p["id"], DOC) is None
    assert _node_transit(proj, p["id"]) == "ABSENT"
    from tortoise.consistency import check_consistency
    result = check_consistency(str(log_path), proj)
    assert result["ok"], result


def test_unregistered_source_gets_no_anchor(prov):
    """Input: a ref with no ``:Source`` node at all (the stub is minted with
    ``contentHash=''``).

    FAILS IF a caller ref alone produces an anchor, or if the transit is written
    as ``[]``/``''`` rather than omitted.
    """
    sdk, _events, _log = prov
    p = sdk._create_point("statement", "claim", extractedFrom=DOC)

    proj = _proj(sdk)
    assert _has_edge(proj, p["id"], DOC)
    assert _edge_version(proj, p["id"], DOC) is None
    assert _node_transit(proj, p["id"]) == "ABSENT"


def test_journal_payload_omits_the_key_when_there_is_no_anchor(prov):
    """Input: the un-hashed case above.

    FAILS IF the payload carries ``sourceVersionTransit: null`` — presence is ownership
    in this journal, and an explicit null would make the replay treat a field
    the writer never recorded as journal-owned.
    """
    sdk, _events, log = prov
    p = sdk._create_point("statement", "claim", extractedFrom=DOC)
    assert "sourceVersionTransit" not in _journal_point(log, p["id"])


def test_non_string_content_hash_is_honest_absent_not_a_crash(prov):
    """Input: a ``:Source`` whose ``contentHash`` is NOT a string.

    ``create_source`` does not type-validate ``contentHash``, so a non-string is
    stored as-is; the anchor path must then be HONEST-ABSENT (no property, no
    crash) rather than raise out of ``create_point``.

    FAILS IF ``resolve_source_versions`` tests the hash without its
    ``isinstance(h, str)`` guard: ``5.strip()`` raises ``AttributeError`` from a
    plain SDK call, brought down by a value the SDK itself accepted.
    """
    sdk, _events, _log = prov
    sdk.register_source(DOC, "document", contentHash=5)
    p = sdk._create_point("statement", "claim", extractedFrom=DOC)

    proj = _proj(sdk)
    assert _has_edge(proj, p["id"], DOC), "guard: the edge itself must exist"
    assert _edge_version(proj, p["id"], DOC) is None
    assert _node_transit(proj, p["id"]) == "ABSENT"


def test_transit_is_a_pair_list_for_a_hash_bearing_source(prov):
    """Scoped transit⇔edge invariant: for a Point created through
    ``create_point`` against a hash-bearing Source, the transit exists and is a
    list of 2-element ``[str, str]`` pairs — never a scalar, and its hash agrees
    with the edge's scalar.

    FAILS IF the CREATE-map write is lost (no transit at all), if an empty
    transit is written instead of omitted, or if a pair degenerates to a
    scalar/list-of-scalars.

    (The honest-absent case above is the deliberate exception: an edge with NO
    transit. ``EventAPI``'s ingest-connection leg is out of scope here.)
    """
    sdk, _events, _log = prov
    sdk.register_source(DOC, "document", contentHash="h1")
    p = sdk._create_point("statement", "claim", extractedFrom=DOC)

    proj = _proj(sdk)
    transit = _node_transit(proj, p["id"])
    assert _has_edge(proj, p["id"], DOC)
    assert isinstance(transit, list) and transit, transit
    assert all(
        isinstance(pair, list) and len(pair) == 2 and isinstance(pair[0], str)
        and isinstance(pair[1], str)
        for pair in transit
    ), transit
    # Every pair must agree with an edge — not just the first.
    for key, h in transit:
        assert _edge_version(proj, p["id"], key) == h, (key, h)


# ── the ON CREATE guard (a re-link must not advance the record) ─────────────


def test_relink_does_not_advance_the_recorded_version(prov):
    """Input: anchor at 'h1', then re-link the SAME (point, source) with 'h2'.

    FAILS IF ``_link_source`` uses ``SET`` instead of ``ON CREATE SET`` — the
    recorded version would advance and the staleness the anchor exists to
    expose would read as CURRENT (the #5199 rule).
    """
    sdk, _events, _log = prov
    sdk.register_source(DOC, "document", contentHash="h1")
    p = sdk._create_point("statement", "claim", extractedFrom=DOC)

    _proj(sdk)._link_source(p["id"], DOC, source_versions={DOC: "h2"})
    assert _edge_version(_proj(sdk), p["id"], DOC) == "h1"


# ── the #4042 recreate wipe (node-prop half) ───────────────────────────────


def test_recreated_point_does_not_inherit_the_node_transit(prov):
    """Input: a sourced Point hard-deleted, then re-created with the SAME id
    and NO ``extractedFrom``, then rebuilt.

    FAILS IF the #4042 recreate wipe does not clear ``n.sourceVersionTransit``:
    the pre-delete incarnation's carrier would survive the node MERGE (its
    clause only fires when the new payload carries one) and the rebuilt node
    would hold a property the live node does not (the #330/#5004 parity break).

    SCOPE: asserts the NODE only. The old incarnation's ``extractedFrom`` EDGE
    is separately resurrected by pass 2 today — a PRE-EXISTING gap in
    ``extractedFrom`` itself (the recreate wipe never touches edges), recorded
    as a residual of this change and not introduced here.
    """
    sdk, events, _log = prov
    sdk.register_source(DOC, "document", contentHash="h1")
    p = sdk._create_point("statement", "first life", extractedFrom=DOC)
    pid = p["id"]
    # A JOURNALED hard delete (``EntityMutated op=delete``) is what makes the
    # next same-id creation a RE-creation to pass 1a (`pending_deleted`) — a raw
    # DETACH DELETE has no journal record, so the wipe would never fire and the
    # test would pass for the wrong reason.
    assert sdk._delete_point(pid) is True

    sdk._create_point("statement", "second life", id=pid)
    assert _node_transit(_proj(sdk), pid) == "ABSENT", \
        "guard: the live re-creation must carry no transit"

    proj = _rebuilt(sdk, events)
    assert _node_transit(proj, pid) == "ABSENT", \
        "the dead incarnation's sourceVersionTransit survived the recreate wipe"


# ── #17189: promotion snapshots and later evidence ────────────────────────


def _rebuilt_sources(proj, pid):
    return proj.g.ro_query(
        "MATCH (p:Point {id:$id}) "
        "RETURN p.extractedFrom, p.extractedFromAll, p.sourceVersionTransit",
        params={"id": pid}).result_set


@pytest.mark.parametrize("entity", ["Point", "Operator"])
def test_later_evidence_survives_promotion_replay(prov, entity):
    """A stale promotion must not replace any of the later fold's source fields."""
    sdk, events, log_path = prov
    log = EventLog(str(log_path))
    point = {"id": "folded", "content": "two sources"}
    initial = {**point, "extractedFrom": DOC, "extractedFromAll": [DOC],
               "sourceVersionTransit": [[DOC, "h1"]]}
    log.append({"type": entity + "Added", "point": initial})
    promoted = {**initial, "authoredBy": "author"}
    if entity == "Operator":
        promoted.update(is_operator=True, op_type="IMPL")
    log.append({"type": entity + "Promoted", "point": promoted})
    versions = [[DOC, "h1"], [DOC2, "h2"]]
    log.append({"type": entity + "Added", "point": {
        **point, "evidence_fold": True, "extractedFrom": DOC2,
        "extractedFromAll": [DOC, DOC2], "sourceVersionTransit": versions}})
    # A final omission must not erase the earlier fold's precedence.
    log.append({"type": entity + "Added", "point": point})

    for _ in range(2):
        proj = _rebuilt(sdk, events)
        assert _rebuilt_sources(proj, "folded") == [[DOC2, [DOC, DOC2], versions]]
        assert _edge_version(proj, "folded", DOC) == "h1"
        assert _edge_version(proj, "folded", DOC2) == "h2"
        assert proj.g.ro_query(
            "MATCH (p:Point {id:'folded'}) RETURN p.authoredBy, p.op_type"
        ).result_set == [["author", "IMPL" if entity == "Operator" else None]]


def test_promotion_yields_only_to_actual_same_journal_source_writes(prov):
    """Independent writes must still validate the promotion's original ref set."""
    sdk, events, log_path = prov
    log = EventLog(str(log_path))
    refs = [DOC, DOC2]
    pairs = [[DOC, "h1"], [DOC2, "h2"]]
    promotion = {"extractedFrom": DOC, "extractedFromAll": refs,
                 "sourceVersionTransit": pairs}
    other = {"extractedFrom": DOC2, "extractedFromAll": [DOC2],
             "sourceVersionTransit": [[DOC2, "other"]]}
    expected = {}
    for pid, fields, result in (
        ("scalar", {"extractedFrom": DOC2}, [DOC2, refs, pairs]),
        ("list", {"extractedFromAll": [DOC]}, [DOC, [DOC], pairs]),
        ("malformed", {**other, "sourceVersionTransit": [[DOC2]]}, [DOC2, [DOC2], pairs]),
        ("foreign", {**other, "sourceVersionTransit": [[DOC, "bad"]]}, [DOC2, [DOC2], pairs]),
        ("empty", {"extractedFrom": "", "extractedFromAll": []}, [DOC, refs, pairs]),
        ("reverse", other, [DOC, refs, pairs]),
        ("cross-file", other, [DOC, refs, pairs]),
    ):
        point = {"id": pid, "content": pid}
        promote = {"type": "PointPromoted", "point": {**point, **promotion}}
        add = {"type": "PointAdded", "point": {**point, **fields}}
        if pid == "reverse":
            log.append(add)
            log.append(promote)
        elif pid == "cross-file":
            # File sort order does not establish chronology.
            log.append(promote)
            EventLog(str(events / "later.jsonl")).append(add)
        else:
            log.append(promote)
            log.append(add)
        expected[pid] = [result]

    for _ in range(2):
        proj = _rebuilt(sdk, events)
        for pid, rows in expected.items():
            assert _rebuilt_sources(proj, pid) == rows, pid


@pytest.mark.parametrize("event_type", ["PointPromoted", "OperatorPromoted"])
def test_promoted_sources_belong_only_to_the_surviving_point_lifetime(prov, event_type):
    """The delete ends provenance. A promotion can recreate before the next Add."""
    sdk, events, log_path = prov
    log = EventLog(str(log_path))
    for pid in ("before", "after"):
        point = {"id": pid, "content": pid}
        log.append({"type": "PointAdded", "point": {
            **point, "extractedFrom": DOC, "extractedFromAll": [DOC],
            "sourceVersionTransit": [[DOC, "old"]]}})
        promotion = {"type": event_type, "point": {
            **point, "extractedFrom": DOC2, "extractedFromAll": [DOC2],
            "sourceVersionTransit": [[DOC2, "promoted"]]}}
        delete = {"type": "EntityMutated", "op": "delete", "label": "Point", "id": pid}
        for event in ((promotion, delete) if pid == "before" else (delete, promotion)):
            log.append(event)
        log.append({"type": "PointAdded", "point": point})

    for _ in range(2):
        proj = _rebuilt(sdk, events)
        assert _rebuilt_sources(proj, "before") == [[None, None, None]]
        assert _rebuilt_sources(proj, "after") == [[DOC2, [DOC2], [[DOC2, "promoted"]]]]


@pytest.mark.parametrize("event_type", ["PointPromoted", "OperatorPromoted"])
@pytest.mark.parametrize("final_add", [False, True])
def test_replay_keeps_evidence_folded_into_a_promoted_recreation(prov, event_type, final_add):
    """Neither a pending delete nor the next ordinary Add may erase the surviving fold."""
    sdk, events, log_path = prov
    log = EventLog(str(log_path))
    pairs = [[DOC, "new"], [DOC2, "second"]]
    for pid in ("folded", "partial", "promoted-last"):
        point = {"id": pid, "content": pid}
        log.append({"type": "PointAdded", "point": {
            **point, "extractedFrom": DOC2, "extractedFromAll": [DOC2],
            "sourceVersionTransit": [[DOC2, "old"]]}})
        log.append({"type": "EntityMutated", "op": "delete", "label": "Point", "id": pid})
        log.append({"type": event_type, "point": {
            **point, "extractedFrom": DOC, "extractedFromAll": [DOC],
            "sourceVersionTransit": [[DOC, "new"]]}})
        log.append({"type": "PointAdded", "point": {
            **point, "evidence_fold": True, "extractedFrom": DOC,
            "extractedFromAll": [DOC, DOC2], "sourceVersionTransit": pairs}})
        if pid == "partial":
            # A later scalar write has no valid version of its own.
            log.append({"type": "PointAdded", "point": {
                **point, "evidence_fold": True, "extractedFrom": DOC2,
                "sourceVersionTransit": [[DOC, "foreign"]]}})
        if pid == "promoted-last":
            # A second promotion can still replace just the primary ref.
            log.append({"type": event_type, "point": {**point, "extractedFrom": DOC2}})
        if final_add:
            log.append({"type": "PointAdded", "point": point})

    for _ in range(2):
        proj = _rebuilt(sdk, events)
        for pid in ("folded", "partial", "promoted-last"):
            primary = DOC if pid == "folded" else DOC2
            assert _rebuilt_sources(proj, pid) == [[primary, [DOC, DOC2], pairs]], pid
            assert _edge_version(proj, pid, DOC) == "new"


@pytest.mark.parametrize("event_type", ["PointPromoted", "OperatorPromoted"])
def test_replay_scopes_point_state_edits_to_each_source_write(prov, event_type):
    """A state edit can precede or follow a fold without changing unrelated fields."""
    sdk, events, log_path = prov
    log = EventLog(str(log_path))
    pairs = [[DOC, "first"], [DOC2, "second"]]
    expected = {}
    for pid in ("before", "between", "after", "partial"):
        point = {"id": pid, "content": pid}
        log.append({"type": "PointAdded", "point": point})
        edit = {"type": "EntityMutated", "op": "revise", "label": "Point", "id": pid,
                "state": {"extractedFrom": DOC2, "extractedFromAll": [DOC2],
                          "sourceVersionTransit": [[DOC2, "edited"]], "reviewNote": pid}}
        promote = {"type": event_type, "point": {**point, "extractedFrom": DOC}}
        fields = {"extractedFromAll": [DOC, DOC2], "sourceVersionTransit": pairs}
        if pid != "partial":
            fields["extractedFrom"] = DOC
        fold = {"type": "PointAdded", "point": {**point, **fields, "evidence_fold": True}}
        if pid == "before":
            order = (edit, promote, fold)
        elif pid == "after":
            order = (promote, fold, edit)
        else:
            order = (promote, edit, fold)
        for event in order:
            log.append(event)
        expected[pid] = ([DOC2, [DOC2], [[DOC2, "edited"]]] if pid == "after" else
                         [DOC2 if pid == "partial" else DOC, [DOC, DOC2], pairs])

    for _ in range(2):
        proj = _rebuilt(sdk, events)
        for pid, row in expected.items():
            assert _rebuilt_sources(proj, pid) == [row], pid
            assert proj.g.ro_query(
                "MATCH (p:Point {id:$id}) RETURN p.reviewNote", params={"id": pid}
            ).result_set == [[pid]]


def test_later_source_fold_cannot_hide_an_edit_to_a_deleted_point(prov):
    from tortoise.projection.nonfolded import NonFoldedEventsError

    sdk, events, log_path = prov
    log = EventLog(str(log_path))
    point = {"id": "missing", "content": "deleted before edit"}
    log.append({"type": "PointAdded", "point": point})
    log.append({"type": "EntityMutated", "op": "delete", "label": "Point", "id": "missing"})
    log.append({"type": "EntityMutated", "op": "revise", "label": "Point", "id": "missing",
                "state": {"extractedFrom": DOC}})
    log.append({"type": "PointPromoted", "point": {**point, "extractedFrom": DOC2}})
    log.append({"type": "PointAdded", "point": {
        **point, "evidence_fold": True, "extractedFrom": DOC2}})

    with pytest.raises(NonFoldedEventsError, match="state-op-miss"):
        _rebuilt(sdk, events)


# ── fail-closed rejects on every tenant write surface ──────────────────────


def test_sdk_create_point_rejects_a_forged_source_version(prov):
    """FAILS IF a tenant can forge the provenance record via ``create_point``."""
    sdk, _events, _log = prov
    for key in ("sourceVersion", "sourceVersions", "sourceVersionTransit"):
        with pytest.raises(ValueError, match="server-managed"):
            sdk._create_point("statement", "forged", **{key: "h9"})


def test_sdk_update_point_rejects_a_forged_source_version(prov):
    """``update_point`` shares the ``_sanitize_props`` backstop.

    FAILS IF the reject lives only on the create path. All three names.
    """
    sdk, _events, _log = prov
    p = sdk._create_point("statement", "claim")
    for key in ("sourceVersion", "sourceVersions", "sourceVersionTransit"):
        with pytest.raises(ValueError, match="server-managed"):
            sdk._update_point(p["id"], **{key: "h9"})


def test_sdk_create_document_rejects_a_forged_source_version(prov):
    """Indicator 3 names ``create_document`` as a tenant surface.

    FAILS IF the Document route (``create_document`` → ``_create_entity`` →
    ``_sanitize_props``) is refactored to skip the sanitizer, or the
    ``extractedFrom`` link runs before it. All three names; nothing written.
    """
    sdk, _events, _log = prov
    for key in ("sourceVersion", "sourceVersions", "sourceVersionTransit"):
        with pytest.raises(ValueError, match="server-managed"):
            sdk._create_document("T", "report", **{key: "h9"})
    assert _proj(sdk).g.query(
        "MATCH (s:Source) RETURN count(s)").result_set[0][0] == 0


def test_ingest_bundle_rejects_a_forged_source_version(prov):
    """The Phase-1 shape check must reject it, for all three names, with NO
    section committed.

    FAILS IF a bundle item can splat-bind the kwarg / carry the prop, OR the
    reject no longer precedes the writes. The match pins the PHASE-1 message
    ("on bundle items") on purpose: the ``_sanitize_props`` backstop would also
    raise, but with a different message — so a test matching only
    "server-managed" would stay green if the shape check were removed, and the
    Phase-1-before-any-write guarantee would be unpinned. The valid ``sources``
    item ahead of the forged point is what makes a Phase-2-only path visibly
    commit a Source.
    """
    sdk, _events, _log = prov
    for key in ("sourceVersion", "sourceVersions", "sourceVersionTransit"):
        with pytest.raises(ValueError, match="on bundle items"):
            sdk._ingest({
                "sources": [{"url": "https://s.example/x",
                             "sourceKind": "document"}],
                "points": [{"kind": "claim", "content": "x", key: "h9"}],
            })
        sources = _proj(sdk).g.query(
            "MATCH (s:Source) RETURN count(s)").result_set[0][0]
        assert sources == 0, (
            f"a forged {key} must abort before the sources section commits")
        points = _proj(sdk).g.query(
            "MATCH (p:Point) RETURN count(p)").result_set[0][0]
        assert points == 0


def test_mcp_boundary_rejects_a_forged_source_version():
    """The tenant MCP choke point rejects all three names.

    FAILS IF the MCP boundary is weaker than the SDK backstop.
    """
    from tortoise.mcp_server import _reject_server_managed_props
    for key in ("sourceVersion", "sourceVersions", "sourceVersionTransit"):
        assert _reject_server_managed_props({key: "h9"}) is not None
    assert _reject_server_managed_props({"content": "ok"}) is None


# ── the second producer: EventAPI (the extractor lane) ─────────────────────


def test_eventapi_add_point_anchors_the_version(prov):
    """The extractor lane journals through ``EventAPI``, not ``create_point``.

    FAILS IF only the SDK producer anchors — an unanchored provenance edge on
    the ingest lane is the exact class #5038 is about. Also pins that the
    anchor survives a rebuild of that lane's record.
    """
    sdk, events, log_path = prov
    sdk.register_source(DOC, "document", contentHash="h1")
    api = EventAPI(EventLog(log_path), initiated_by="extractor",
                   projection=_proj(sdk))
    pid = api.add_point("claim from a doc",
                        {"source_id": DOC}, extractedFrom=DOC)

    proj = _proj(sdk)
    assert _edge_version(proj, pid, DOC) == "h1"
    assert _node_transit(proj, pid) == [[DOC, "h1"]]

    proj = _rebuilt(sdk, events)
    assert _edge_version(proj, pid, DOC) == "h1"
    assert _node_transit(proj, pid) == [[DOC, "h1"]]


def test_eventapi_payload_omits_the_key_when_there_is_no_anchor(prov):
    """``EventAPI`` sibling of
    ``test_journal_payload_omits_the_key_when_there_is_no_anchor``.

    The extractor lane's producer sets ``sourceVersionTransit`` only when it has
    a non-None value, so a graph-attached ``add_point`` whose ref carries no hash
    must journal NO key at all — never an explicit ``null``.

    FAILS IF that ``is not None`` conditional is dropped: presence is ownership in
    this journal, and ``sourceVersionTransit: null`` makes the replay treat a
    field the writer never recorded as journal-owned.
    """
    sdk, _events, log_path = prov
    api = EventAPI(EventLog(log_path), initiated_by="extractor",
                   projection=_proj(sdk))
    pid = api.add_point("claim with no hash", {"source_id": DOC},
                        extractedFrom=DOC)
    assert "sourceVersionTransit" not in _journal_point(log_path, pid)


def test_eventapi_add_point_rejects_a_forged_source_version(prov):
    """``EventAPI`` does not pass through ``_sanitize_props`` — the reject is
    local to it. All three names (the plural is in the set but on a DIFFERENT
    key, so dropping one would leave the others green).

    FAILS IF this non-SDK journal producer lets a caller forge the anchor.
    """
    sdk, _events, log_path = prov
    api = EventAPI(EventLog(log_path), initiated_by="extractor",
                   projection=_proj(sdk))
    for key in ("sourceVersion", "sourceVersions", "sourceVersionTransit"):
        with pytest.raises(ValueError, match="sourceVersion"):
            api.add_point("forged", {}, **{key: "h9"})


def test_eventapi_add_point_without_a_graph_does_not_crash(prov):
    """A lane with no usable graph handle must simply carry no anchor.

    FAILS IF the anchor code dereferences ``self.projection.g`` unguarded — the
    write would crash. Covers BOTH no-projection and the in-memory double
    (which has no ``.g``), because a guard narrowed to ``if self.projection is
    not None`` would pass the first leg and crash the second.
    """
    sdk, _events, log_path = prov  # noqa: RUF059 — the projection stays unset
    endpoints = [
        EventAPI(EventLog(log_path), initiated_by="extractor"),  # None
        EventAPI(EventLog(log_path), initiated_by="extractor",
                 projection=InMemoryProjection()),               # no .g
    ]
    for api in endpoints:
        assert api.add_point("loose claim", {}, extractedFrom=DOC)


def test_create_source_rejects_a_forged_source_version(prov):
    """``create_source`` BYPASSES ``_sanitize_props`` (``_skip_sanitize=True``)
    and relies on its own reject list.

    FAILS IF the version keys are absent from that list — a caller-supplied
    value would persist on the Source node (the security review's reproduced
    hole). All three spellings.
    """
    sdk, _events, _log = prov
    for key in ("sourceVersion", "sourceVersions", "sourceVersionTransit"):
        with pytest.raises(ValueError, match="server-managed provenance"):
            sdk.register_source(DOC, "document", **{key: "h9"})
    assert _proj(sdk).g.query(
        "MATCH (s:Source) RETURN count(s)").result_set[0][0] == 0


# ── the supersede boundary (R1: the transfer carries nothing) ──────────────


def test_supersede_transfer_carries_no_anchor(prov):
    """Plan §6-17: the version transfer must stay VERSION-FREE (R1, the half
    deferred to #5038).

    FAILS IF a future change copies edge properties on transfer
    (``SET r2 += properties(r)``) or hands ``source_versions`` to the transfer
    link — the successor would then claim a read it never made.
    """
    sdk, events, _log = prov
    sdk.register_source(DOC, "document", contentHash="h1")
    old = sdk._create_point("statement", "predecessor", extractedFrom=DOC)
    new = sdk._create_point("statement", "successor")
    sdk._supersede_point(old["id"], new["id"])

    proj = _proj(sdk)
    assert _edge_version(proj, new["id"], DOC) is None, \
        "the transferred edge must carry no version"
    assert _node_transit(proj, new["id"]) == "ABSENT"
    assert _edge_version(proj, old["id"], DOC) == "NO_EDGE"
    assert _node_transit(proj, old["id"]) == [[DOC, "h1"]]

    proj = _rebuilt(sdk, events)
    assert _edge_version(proj, new["id"], DOC) is None
    assert _node_transit(proj, new["id"]) == "ABSENT"


# ── malformed-journal resilience ───────────────────────────────────────────


def test_malformed_carrier_payload_contributes_no_anchor_and_no_crash(prov):
    """A corrupt/foreign journal line must contribute NO anchor on EITHER writer,
    and must not abort ``rebuild_all`` midway.

    FAILS IF ``_upsert_point_props``/``_upsert_point_edges`` trust the payload: a
    non-persistable value (a dict, or a list containing one) raises a Falkor
    ``ResponseError`` mid-rebuild and leaves the graph WIPED — the recovery path
    aborting on the very corruption it exists to repair.

    The ``bad-edge`` case pins the SHARED all-or-nothing predicate: with a
    per-pair filter on the edge side, the one valid pair would stamp
    ``r.sourceVersion`` while the node clause wrote no carrier — an edge anchor
    with no gate-compared record. It must produce NEITHER.

    The ``bad-scalar`` case pins the SHAPE guard on a STRING (already a truthy
    iterable, so the pair loop is what rejects it); ``bad-noniterable`` pins the
    ``isinstance(value, (list, tuple))`` clause itself — without it a journal line
    carrying a number raises ``TypeError`` inside ``rebuild_all``, aborting the
    very recovery path this test exists to keep total.

    The ``bad-empty-hash``/``bad-blank-hash`` cases pin the non-empty member
    rule: an empty or blank hash is an ABSENT read version (the producers omit
    both — ``resolve_source_versions`` strip-tests), so a hand-written
    ``[[DOC, '']]`` must not leave the node carrier claiming a pair for DOC
    while ``_anchor_on_create`` nulls the edge — and a blank ``'   '`` must not
    stamp garbage on the authoritative edge (the CASE only matches ``''``).
    Both writers must agree it is absent. ``bad-nonstr-hash`` pins the TYPE half
    of the member rule on the hash (``isinstance(pair[1], str)``): ``bad-numeric``
    is ``[[1, 2]]``, which fails on ``pair[0]`` first and so never reaches it.
    """
    sdk, events, log_path = prov
    sdk._create_point("statement", "the good point")
    entries = [
        ("bad-dict", {"sourceVersionTransit": {"not": "persistable"}}),
        ("bad-list", {"sourceVersionTransit": [["a", "h"], {"x": 1}]}),
        ("bad-scalar", {"sourceVersionTransit": "loose"}),
        ("bad-noniterable", {"sourceVersionTransit": 5}),
        ("bad-short-pair", {"sourceVersionTransit": [["only-one-element"]]}),
        ("bad-numeric", {"sourceVersionTransit": [[1, 2]]}),
        ("bad-nonstr-hash", {"extractedFrom": DOC,
                             "sourceVersionTransit": [[DOC, 2]]}),
        ("bad-empty-hash", {"extractedFrom": DOC,
                            "sourceVersionTransit": [[DOC, ""]]}),
        ("bad-blank-hash", {"extractedFrom": DOC,
                            "sourceVersionTransit": [[DOC, "   "]]}),
        ("bad-edge", {"extractedFrom": DOC,
                      "sourceVersionTransit": [[DOC, "h9"], {"x": 1}]}),
    ]
    with open(log_path, "a", encoding="utf-8") as fh:
        for pid, extra in entries:
            fh.write(json.dumps({
                "type": "PointAdded",
                "point": {"id": pid, "content": "bad", "kind": "statement",
                          "status": "live", **extra},
            }) + "\n")

    sdk._get_proj().rebuild_all(str(events), confirm_destructive=True)  # must NOT raise
    proj = _proj(sdk)
    for pid, extra in entries:
        assert _node_transit(proj, pid) == "ABSENT", pid
        if "extractedFrom" in extra:
            assert _has_edge(proj, pid, DOC), f"{pid}: guard — the edge must exist"
            assert _edge_version(proj, pid, DOC) is None, \
                f"{pid}: a partially-malformed carrier must not stamp the edge"


def test_carrier_without_an_extractedfrom_is_not_written(prov):
    """P2 (round 5): a shape-VALID carrier on a Point with NO
    ``extractedFrom`` is dropped — no edge, no carrier.

    FAILS IF ``_upsert_point_props`` writes the carrier on the payload's shape
    alone: a hand-written/foreign journal line then plants a stray
    ``sourceVersionTransit`` with no edge at all.

    ⚠️ Deliberate behaviour change, pinned below: before this gate the stray
    carrier made the node equal its own journal payload, so the #5011 gate
    stayed GREEN and the corruption was invisible. Dropping it makes the graph
    UNfaithful to that line, so the gate now REPORTS the divergence. That is the
    intended outcome (a corrupt line is surfaced, not silently mirrored), and it
    is why this test also calls the gate.
    """
    sdk, events, log_path = prov
    sdk._create_point("statement", "plain")
    with open(log_path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({
            "type": "PointAdded",
            "point": {"id": "stray-carrier", "content": "x",
                      "kind": "statement", "status": "live",
                      "sourceVersionTransit": [[DOC, "h9"]]},
        }) + "\n")

    sdk._get_proj().rebuild_all(str(events), confirm_destructive=True)
    proj = _proj(sdk)
    assert _node_transit(proj, "stray-carrier") == "ABSENT", \
        "a carrier with no extractedFrom edge must not be written"
    assert not _has_edge(proj, "stray-carrier", DOC)
    # Deliberate (see the docstring): the drop makes the UNFAITHFUL line visible
    # to the #5011 gate instead of silently mirroring it. Pin that call.
    from tortoise.consistency import check_consistency
    result = check_consistency(str(log_path), proj)
    assert result["ok"] is False, result
    assert [d["id"] for d in result["divergent_points"]] == ["stray-carrier"], result


def test_carrier_keeps_only_the_points_own_refs(prov):
    """P2 (round 5), filter half: a carrier pair whose key is NOT one of the
    Point's own ``extractedFrom`` refs is dropped by BOTH writers.

    FAILS IF the own-ref filter is removed: the foreign pair would be written
    to the node carrier — an anchor for an edge this Point never has (the edge
    fold reads the same payload, so the two writers must agree it is absent).
    """
    sdk, events, log_path = prov
    sdk.register_source(DOC, "document", contentHash="h1")
    sdk.register_source(DOC2, "document", contentHash="h2")
    sdk._create_point("statement", "plain")
    with open(log_path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({
            "type": "PointAdded",
            "point": {"id": "mixed-carrier", "content": "x",
                      "kind": "statement", "status": "live",
                      "extractedFrom": DOC,
                      "sourceVersionTransit": [[DOC, "h1"], [DOC2, "h2"]]},
        }) + "\n")

    sdk._get_proj().rebuild_all(str(events), confirm_destructive=True)
    proj = _proj(sdk)
    assert _node_transit(proj, "mixed-carrier") == [[DOC, "h1"]], \
        "a pair for a non-referenced source must be filtered out"
    assert _edge_version(proj, "mixed-carrier", DOC) == "h1"
    assert not _has_edge(proj, "mixed-carrier", DOC2)


def test_carrier_with_only_foreign_keys_is_not_written(prov):
    """P2 (round 5), filter half: a carrier whose pairs are ALL foreign to a
    Point that DOES own an ``extractedFrom`` is dropped entirely — ``None``, not
    an empty list.

    FAILS IF ``_point_source_transit`` returns the filtered list unconditionally
    (``return kept`` instead of ``return kept or None``): the node then carries
    ``sourceVersionTransit=[]`` while the edge fold gets ``{}`` — a written
    carrier with no anchor, and an empty list is not the honest-absent value this
    change uses (absent is the missing property, never ``''`` and never ``[]``).
    """
    sdk, events, log_path = prov
    sdk.register_source(DOC, "document", contentHash="h1")
    sdk.register_source(DOC2, "document", contentHash="h2")
    sdk._create_point("statement", "plain")
    with open(log_path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({
            "type": "PointAdded",
            "point": {"id": "foreign-only", "content": "x",
                      "kind": "statement", "status": "live",
                      "extractedFrom": DOC2,
                      "sourceVersionTransit": [[DOC, "h9"]]},
        }) + "\n")

    sdk._get_proj().rebuild_all(str(events), confirm_destructive=True)
    proj = _proj(sdk)
    assert _node_transit(proj, "foreign-only") == "ABSENT", \
        "an all-foreign carrier must be dropped, not written as []"
    assert not _has_edge(proj, "foreign-only", DOC)
    assert _has_edge(proj, "foreign-only", DOC2), \
        "guard: the Point's own edge must still exist"
    assert _edge_version(proj, "foreign-only", DOC2) is None, \
        "the foreign pair must not stamp the Point's own edge"


def test_blank_key_pair_is_dropped(prov):
    """Replay drops blank references and preserves a real sibling's read version."""
    sdk, events, log_path = prov
    sdk._create_point("statement", "plain")
    with open(log_path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({
            "type": "PointAdded",
            "point": {"id": "blank-key", "content": "x",
                      "kind": "statement", "status": "live",
                      "extractedFrom": "   ",
                      "sourceVersionTransit": [["   ", "h9"]]},
        }) + "\n")
        fh.write(json.dumps({
            "type": "PointAdded",
            "point": {"id": "mixed-refs", "content": "y",
                      "kind": "statement", "status": "live",
                      "extractedFrom": ["\t\u2003", DOC],
                      "sourceVersionTransit": [[DOC, "h1"]]},
        }) + "\n")

    sdk._get_proj().rebuild_all(str(events), confirm_destructive=True)
    proj = _proj(sdk)
    assert _node_transit(proj, "blank-key") == "ABSENT", \
        "a pair keyed by a blank ref must not be written"
    assert _edge_anchor(proj, "blank-key") == "NO_EDGE"
    assert proj.g.query(
        "MATCH (s:Source) OPTIONAL MATCH (p:Point)-[r:extractedFrom]->(s) "
        "RETURN p.id, s.url, r.sourceVersion").result_set == [["mixed-refs", DOC, "h1"]]


def test_link_source_accepts_a_registry_keyed_by_the_resolved_url(prov):
    """``_link_source``'s ``source_versions`` may be keyed by the RESOLVED node
    url (``_mint_source_stub``'s return) — the resolved-first lookup — not only
    by the raw ref.

    FAILS IF the resolved-first lookup is removed, leaving only
    ``versions.get(raw_ref)``: a caller that keyed by the resolution then anchors
    NOTHING and the edge is bare. Both in-repo producers key by the raw ref, so
    this pins the defensive contract for a direct caller — the reason the branch
    exists.
    """
    sdk, _events, _log = prov
    sdk.register_source(DOC, "document", contentHash="h1")
    p = sdk._create_point("statement", "no source")

    variant = "HTTPS://Doc.Example/a/?utm_source=x"
    proj = _proj(sdk)
    # a registry keyed ONLY by the resolved url — the raw ref is absent from it
    proj._link_source(p["id"], variant, source_versions={DOC: "h1"})
    assert _edge_version(proj, p["id"], DOC) == "h1", \
        "the resolved-key lookup must find the version"


# ── the gate sees it and stays green on a faithful graph ───────────────────


def test_consistency_gate_compares_the_transit(prov):
    """The #5011 content gate must COMPARE ``sourceVersionTransit``, not merely
    tolerate it.

    FAILS IF the carrier was added to an exclusion list (the positive half), OR
    — the discriminating half — if a tampered graph still reads healthy. That
    second case is exactly what happens when ``sourceVersionTransit`` is dropped
    from ``_POINT_HANDLED``: it falls into ``_uncarried`` and is ``skip``-ped
    from BOTH sides, so a raw-Cypher forgery goes unseen. Hence the explicit
    ``uncarried_journal_fields`` assertion.

    The graph is seeded through the **replay writer** (``rebuild_all``), NOT the
    ``create_point`` CREATE-map write, so the positive half also pins the
    ``_upsert_point_props`` carrier clause: remove that clause and the faithful
    rebuild carries nothing, the positive ``ok`` assertion fails.
    """
    from tortoise.consistency import check_consistency

    sdk, events, log_path = prov
    sdk.register_source(DOC, "document", contentHash="h1")
    p = sdk._create_point("statement", "claim", extractedFrom=DOC)
    sdk._get_proj().rebuild_all(str(events), confirm_destructive=True)

    result = check_consistency(str(log_path), _proj(sdk))
    assert result["ok"], result
    assert result["divergence"] is None, result
    assert "sourceVersionTransit" not in result.get("excluded_fields", {}), \
        "the carrier must NOT be excluded from the content comparison"
    assert "sourceVersionTransit" not in result.get(
        "uncarried_journal_fields", []), \
        "the carrier must be CARRIED by the replay, not skipped as uncarried"

    # Discriminating half: forge the carrier in place and require the gate to
    # name the field. (An unjournalled graph edit ⇒ unrecorded-mutation.)
    _proj(sdk).g.query(
        "MATCH (n:Point {id:$id}) SET n.sourceVersionTransit=[['forged','h9']]",
        params={"id": p["id"]})
    tampered = check_consistency(str(log_path), _proj(sdk))
    assert tampered["ok"] is False, tampered
    named = {
        field
        for dp in tampered.get("divergent_points") or []
        for field in (dp.get("fields") or [])
    }
    assert "sourceVersionTransit" in named, tampered
    assert "sourceVersionTransit" not in tampered.get("excluded_fields", {}), \
        tampered
    assert "sourceVersionTransit" not in tampered.get(
        "uncarried_journal_fields", []), tampered


def test_consistency_gate_compares_the_folded_set(prov):
    """#10010 review P3 — the #7704 fold's accumulated set is INSIDE the
    content gate's compared surface, and the re-creation wipe is what keeps
    that gate **green**.

    ``extractedFromAll`` is a ``_POINT_HANDLED`` key, and the rationale that
    stood in ``projection/__init__.py``'s wipe comment read that membership as
    "``check_consistency`` cannot see it". That is false, and the difference
    matters because it inverts what the wipe is FOR: ``_uncarried``'s
    ``_POINT_HANDLED`` skip classifies keys the projection cannot HOLD for the
    loss report and never reaches ``skip`` (``frozenset(uncarried.get(pid))``),
    while ``_canonical_point_fields`` keeps every key that is not in
    ``_NOT_COMPARED`` — and ``extractedFromAll`` is in neither exclusion table.
    So without the wipe a re-creation inherits the dead incarnation's folded
    set, the re-creation's ``PointAdded`` states none, and the gate reports
    ``divergent_points[].fields == ['extractedFromAll']``: a NOISY break.

    MUTATION: add ``extractedFromAll`` to ``_EXCLUSION_REASONS`` (which is
    what the earlier comment claimed was already true) and the surface
    assertion below reds — measured: ``1 failed``. The OTHER direction lives
    next door:
    ``test_provenance_extractedfrom_3263.py::test_a_re_creation_does_not_resurrect_the_folded_set``
    reds when ``n.extractedFromAll = NULL`` is dropped from the re-creation
    wipe. Together the two are what makes the wipe's stated purpose — the
    checker stays GREEN on a re-creation — a fact rather than an assertion:
    this test proves the key is COMPARED, and that pin proves the rebuild
    would otherwise hand the dead set to a node whose new payload states none.
    The sibling ``test_consistency_gate_compares_the_transit`` pins the same
    shape for the #5256 carrier, the other ``_POINT_HANDLED`` property this PR
    writes.
    """
    from tortoise.consistency import _compare_views, check_consistency

    alpha, beta = ("https://doc.example/alpha", "https://doc.example/beta")

    # The SURFACE, asserted without a graph (deterministic, no store): a
    # one-sided ``extractedFromAll`` must be NAMED by the field comparison.
    mismatches, divergent, _emb, excluded, one_sided = _compare_views(
        {"p": {"id": "p", "name": "n"}},
        {"p": {"id": "p", "name": "n", "extractedFromAll": [alpha]}})
    assert [dp["fields"] for dp in mismatches] == [["extractedFromAll"]], (
        "the folded set fell OUT of the compared surface — the wipe would then "
        f"be silencing a break nothing can see: {mismatches!r}")
    assert divergent == 1
    assert "extractedFromAll" not in excluded
    assert "extractedFromAll" not in one_sided, (
        "a one-sided member of the fold's set must be REPORTED, not declared "
        f"one-sided-by-design: {one_sided!r}")

    # The END-TO-END half: a faithful rebuild of a folded claim is green and
    # carries the set, so a tampered graph is the only way to red it.
    sdk, events, log_path = prov
    sdk.register_source(alpha, "document")
    sdk.register_source(beta, "document")
    content = "one claim, two sources — the fold's own case"
    pid = sdk._create_point("statement", content, extractedFrom=alpha,
                           dedup=True)["id"]
    sdk._create_point("statement", content, extractedFrom=beta, dedup=True)
    proj = _rebuilt(sdk, events)

    carried = proj.g.query(
        "MATCH (p:Point {id:$id}) RETURN p.extractedFromAll",
        params={"id": pid}).result_set
    assert carried and carried[0][0] is not None, \
        "guard: the rebuilt node must CARRY the folded set"
    assert sorted(carried[0][0]) == sorted([alpha, beta]), carried[0][0]

    result = check_consistency(str(log_path), proj)
    assert result["ok"], result
    assert result["divergence"] is None, result
    assert "extractedFromAll" not in result.get("excluded_fields", {}), \
        "the folded set must NOT be excluded from the content comparison"
    assert "extractedFromAll" not in result.get(
        "uncarried_journal_fields", []), \
        "the folded set must be CARRIED by the replay, not skipped as uncarried"

    # Discriminating half: forge the folded set in place and require the gate
    # to NAME it. This is the half the old comment said could not happen.
    proj.g.query(
        "MATCH (n:Point {id:$id}) SET n.extractedFromAll=['https://forged']",
        params={"id": pid})
    tampered = check_consistency(str(log_path), _proj(sdk))
    assert tampered["ok"] is False, tampered
    named = {
        field
        for dp in tampered.get("divergent_points") or []
        for field in (dp.get("fields") or [])
    }
    assert "extractedFromAll" in named, tampered
    assert "extractedFromAll" not in tampered.get("excluded_fields", {}), tampered


def test_a_capture_style_re_emit_keeps_the_folded_set_green(prov):
    """#10010 review P2 — the omitted-key shape, end to end through the gate.

    The fold puts `extractedFrom`/`extractedFromAll` on an id that a LATER,
    HAND-BUILT creation snapshot re-emits without them — the capture turn
    loop's `_turn_snapshot` (`id`/`content`/`pointKind`/`speaker`/`is_episodic`,
    no ref keys) is that snapshot in production, and `EventAPI.add_point(id=…)`
    is the other seam. The graph writer is presence-gated (`_ef_clauses` emits a
    clause only for a stated truthy scalar / non-empty list), so the MERGE'd
    node KEEPS the pair; the pure fold replaced the entry outright and DROPPED
    it, so `derived = replay(journal)` went false on a REPORTED surface with an
    `action` ("replay the journal") that reproduces the same graph — the
    unclearable false-red class #8317/#9350 fixed for `tags` and the four
    capture props.

    FAILS IF the fold's carry-forward loses either key: pre-fix the gate reports
    `divergent_points[].fields` naming `extractedFromAll` (and `extractedFrom`)
    on a graph the rebuild just produced correctly.
    """
    from tortoise.consistency import check_consistency

    sdk, events, log_path = prov
    alpha, beta = ("https://doc.example/alpha", "https://doc.example/beta")
    sdk.register_source(alpha, "document")
    sdk.register_source(beta, "document")
    content = "one claim, two sources — re-emitted without the ref keys"
    pid = sdk._create_point("statement", content, extractedFrom=alpha,
                           dedup=True)["id"]
    sdk._create_point("statement", content, extractedFrom=beta, dedup=True)
    proj = _proj(sdk)
    before = proj.g.query(
        "MATCH (p:Point {id:$id}) RETURN p.extractedFromAll",
        params={"id": pid}).result_set
    assert before and sorted(before[0][0]) == sorted([alpha, beta]), \
        f"guard: the fold must have stored the set first, got {before}"

    # The capture-turn shape: a creation snapshot that states NO ref key at all.
    # Journalled through the SDK's own seam, so the record is server-shaped.
    sdk._emit_event("PointAdded", point={
        "id": pid, "content": content, "pointKind": "statement",
        "status": "live"})

    proj = _rebuilt(sdk, events)
    kept = proj.g.query(
        "MATCH (p:Point {id:$id}) RETURN p.extractedFrom, p.extractedFromAll",
        params={"id": pid}).result_set
    assert kept and kept[0][1] is not None, (
        "guard: the MERGE'd node must KEEP the folded set when the re-emit "
        f"states none — got {kept}")

    result = check_consistency(str(log_path), proj)
    assert result["ok"], (
        "the fold dropped the ref pair the graph kept, so `derived = "
        f"replay(journal)` is false on a faithful graph: {result}")
    assert result["divergence"] is None, result
    assert "extractedFromAll" not in result.get("excluded_fields", {}), result
