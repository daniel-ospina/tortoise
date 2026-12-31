"""#15691 — the props door must mark the belief network for recalculation.

`_update_entity` is the write surface behind `update_knowledge(id, **props)`
(the door the retired `update_entity` relayed to). It applied caller props with
a live `SET n += $props` and emitted its journal record — but it never called
`_mark_dirty`, so a content CORRECTION (an :Event's `subject`, a :Point's
`content`) left `ep_dirty`/`ep_version` untouched and the next recompute read
the pre-correction graph. Measured on this head (repro, `dream`-clean slate):
`epoch=5 dirty=[]` before AND after a `subject` correction, and the same for a
:Point `content` correction.

The fix marks the belief network through the ONE existing mechanism
(`_mark_dirty`), resolved to the ids the mechanism is anchored on:

  * a `:Point` write marks the claim itself — exactly what the sibling
    `update_point` does for every property mutation;
  * any other label marks the claims joined to it by the entity-link
    vocabulary ONTOLOGY §3.2 declares (`aboutEvent`/`aboutPoint`/… in either
    direction) — the claims whose belief the record supports;
  * a write with NO dependent claim marks nothing (a raw entity id passed to
    `_mark_dirty` would be persisted as nothing and retained as a delete
    ZOMBIE — the #2422 never-clearable-root class).

The codebase has no content-vs-incidental property distinction to reuse: the
sibling `_update_point` marks on EVERY landing property mutation
("property mutations can affect confidence", sdk.py). This door follows that
same rule rather than inventing a per-field allowlist that a new content field
would silently miss. The boundary asserted below is therefore the one that does
exist — DEPENDENTS, not field names: an entity no claim is about marks nothing.
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

from tortoise.sdk import TortoiseSDK


@pytest.fixture
def sdk():
    db_dir = tempfile.mkdtemp(prefix="tt_15691_")
    s = TortoiseSDK(os.path.join(db_dir, "t.db"))
    try:
        yield s
    finally:
        s.close()
        shutil.rmtree(db_dir, ignore_errors=True)


def _dirty_ids(sdk: TortoiseSDK) -> set[str]:
    return {r[0] for r in sdk._get_proj().g.query(
        "MATCH (n:Point) WHERE n.ep_dirty = true RETURN n.id").result_set}


def _clean_slate(sdk: TortoiseSDK) -> None:
    """Converged local dream → every `ep_dirty` flag swept, epoch stays."""
    assert sdk._dream(mode="local")["converged"]
    assert not _dirty_ids(sdk)
    assert not sdk._dirty_roots


def _claim(sdk: TortoiseSDK, content: str) -> str:
    pid = sdk._create_point("statement", content, dedup=False, status="live")["id"]
    sdk._set_point_baseline(pid, 1, 1)
    return pid


def _belief_chain(sdk: TortoiseSDK) -> tuple[str, str, str]:
    """Two calibrated claims linked by one operator (a live belief edge)."""
    p1 = _claim(sdk, "the summit was held in April")
    p2 = _claim(sdk, "the budget was approved")
    op = sdk._create_operator("IMPL", p1, [p2], direction="bidirectional")
    return p1, p2, op["id"]


# ── The correction (the bug) ─────────────────────────────────────


def test_event_content_correction_marks_the_belief_network(sdk):
    """An :Event content correction through the props door marks the claims
    about it dirty and advances the EP epoch — the correction the canonical
    doc's §4.5 describes."""
    p1, _p2, _op = _belief_chain(sdk)
    event_id = sdk._create_event("summit-2026", "meeting",
                                 subject="the summit was held in April")["eventId"]
    sdk._get_proj().g.query(
        "MATCH (p:Point {id:$pid}), (e:Event {eventId:$eid}) "
        "MERGE (p)-[:aboutEvent]->(e)",
        params={"pid": p1, "eid": event_id})
    _clean_slate(sdk)
    epoch_before = sdk._ep_epoch()

    sdk.update_knowledge(event_id, subject="the summit was held in March")

    # the write LANDED …
    assert sdk._get_entity(event_id)["subject"] == "the summit was held in March"
    # … and the belief network now knows the content it was built on moved.
    assert sdk._ep_epoch() > epoch_before, (
        "the props door must advance the EP epoch on a content correction")
    assert p1 in _dirty_ids(sdk), (
        "the claim about the corrected event must be marked dirty")


def test_point_content_correction_marks_the_belief_network(sdk):
    """The same door is a documented Point update door (`commit_schema` pairs
    it with `update_point`) — a claim's own content correction marks it exactly
    as `update_point` would."""
    p1, _p2, _op = _belief_chain(sdk)
    _clean_slate(sdk)
    epoch_before = sdk._ep_epoch()

    sdk.update_knowledge(p1, content="the summit was held in March")

    assert sdk._get_entity(p1)["content"] == "the summit was held in March"
    assert sdk._ep_epoch() > epoch_before
    assert p1 in _dirty_ids(sdk)


def test_a_HYBRID_Point_addressed_by_its_OTHER_key_marks_itself(sdk):
    """The self-mark keys on the NODE, not on the arm that matched the address
    (#15768 review).

    A `:Point:Event` addressed by its `eventId` reaches ONLY the door's `Event`
    arm (`MATCH (n:Event {eventId:$id})`) while still being a `:Point`, and the
    contract is "a `:Point` write is the CLAIM ITSELF". Gating the self-mark on
    the loop's `label == "Point"` skipped it, and the about*-query cannot cover
    it either — that one needs an EDGE to resolve a claim — so nothing at all
    was marked. `id` and `eventId` differ here on purpose: equal values would
    let the `Point` arm match too and hide the defect.
    """
    sdk._get_proj().g.query(
        "CREATE (n:Point:Event {id:'hybrid-point-15691', "
        "eventId:'hybrid-self-15691', "
        "pointKind:'statement', eventKind:'meeting', status:'live', "
        "ep_alpha:3.0, ep_beta:1.0, baseline_set:true})")
    _clean_slate(sdk)
    epoch_before = sdk._ep_epoch()

    sdk.update_knowledge("hybrid-self-15691", subject="the summit was held in March")

    assert sdk._ep_epoch() > epoch_before, (
        "the written node IS a :Point claim, so the door must mark it")
    assert "hybrid-point-15691" in _dirty_ids(sdk)
    # … and it must drain: with no `IMPL|NAND` edge the sweep has nothing to
    # retain it for, so this marking cannot become the #2422 permanent root.
    assert sdk._dream(mode="local")["converged"]
    assert "hybrid-point-15691" not in _dirty_ids(sdk)
    assert "hybrid-point-15691" not in sdk._dirty_roots


def test_marking_is_scoped_to_the_corrected_record(sdk):
    """Only the claims that hang off the corrected record are marked — an
    unrelated claim in the same graph is not swept into the recalc."""
    p1, _p2, _op = _belief_chain(sdk)
    unrelated = _claim(sdk, "a claim about something else entirely")
    event_id = sdk._create_event("summit-2026", "meeting",
                                 subject="the summit was held in April")["eventId"]
    sdk._get_proj().g.query(
        "MATCH (p:Point {id:$pid}), (e:Event {eventId:$eid}) "
        "MERGE (p)-[:aboutEvent]->(e)",
        params={"pid": p1, "eid": event_id})
    _clean_slate(sdk)

    sdk.update_knowledge(event_id, subject="the summit was held in March")

    assert p1 in _dirty_ids(sdk)
    assert unrelated not in _dirty_ids(sdk)


# ── The landing gate: APPLIED SOMETHING, not MATCHED ────────────


@pytest.mark.parametrize("extra", [{}, {"owner": "u1"}],
                         ids=["no-props", "reserved-actor-key"])
def test_a_call_that_applies_no_property_does_not_advance_the_epoch(sdk, extra):
    """The landing gate is "the write APPLIED something", not "the MATCH hit".

    `SET n += $p RETURN count(n)` returns 1 for an EMPTY `$p`, so the bare
    `count(n) > 0` gate also admitted a call that wrote nothing — no props at
    all, or only reserved ACTOR keys the intake strips (#2600, so the write's
    bag is empty by the time it reaches the statement and a read-back has no
    `owner`). Recording that as a landing cost an epoch advance (which
    invalidates epoch-keyed reuse graph-wide), a recompute over the re-flagged
    roots, and `_mark_dirty`'s degraded-fallback invalidate, for a call with no
    content. The non-Point branch already continues on an empty key set; this
    pins the Point branch to the SAME rule.
    """
    p1, _p2, _op = _belief_chain(sdk)
    _clean_slate(sdk)
    epoch_before = sdk._ep_epoch()

    sdk.update_knowledge(p1, **extra)

    assert sdk._get_entity(p1) is not None, "the call still succeeds"
    assert sdk._ep_epoch() == epoch_before, (
        "a call that applied no property must cost no epoch advance")
    assert not _dirty_ids(sdk), "and must flag nothing for recalculation"
    assert not sdk._dirty_roots


# ── The boundary that DOES exist: dependents, not field names ────


def test_entity_with_no_dependent_claim_marks_nothing(sdk):
    """A write to a record no claim is about has nothing to recalculate, so it
    must mark nothing — and in particular must NOT retain the raw entity id as
    a dirty root (`_mark_dirty` is `:Point`-anchored: a non-Point id persists
    nothing and is kept as a delete zombie, the #2422 never-clearable class)."""
    _belief_chain(sdk)  # a belief network EXISTS; it is simply not about this
    obj = sdk._create_object("unrelated-widget", objectKind="product-strategy:product")
    _clean_slate(sdk)
    epoch_before = sdk._ep_epoch()

    sdk.update_knowledge(obj["id"], description="a corrected description")

    assert sdk._get_entity(obj["id"]).get("description") == "a corrected description"
    assert not _dirty_ids(sdk), "no claim depends on that record"
    assert not sdk._dirty_roots, (
        f"a non-Point entity id must never become a dirty root: {sdk._dirty_roots}")
    assert sdk._ep_epoch() == epoch_before


# ── The operator shape: marked, but never MADE a root ────────────


def test_operator_write_marks_its_factor_without_making_it_a_root(sdk):
    """An operator written through the door must dirty its factor WITHOUT
    becoming a dirty root.

    `_unsweepable_dirty_roots` DELIBERATELY retains a top-level operator across
    every pass (it may not have run that factor, and `affected` is not a
    witness), so an operator persisted as a root never clears: the flag stays,
    `stale_backlog` never drains and `_auto_dream_mode()` returns 'local' for
    good. `mitigate_operator` already encodes the rule ("stops MAKING the
    operator a root"); this door resolves an operator landing to its IMPL|NAND
    TARGETS instead, and `_mark_dirty`'s reverse-BFS re-reaches the operator
    from them — so the factor still recomputes.
    """
    p1, p2, op_id = _belief_chain(sdk)
    _clean_slate(sdk)
    epoch_before = sdk._ep_epoch()

    sdk.update_knowledge(op_id, content="relabelled factor")

    assert sdk._ep_epoch() > epoch_before, "the factor's claims must recompute"
    assert op_id not in _dirty_ids(sdk), (
        "an operator marked as a DIRTY ROOT can never be swept")
    assert op_id not in sdk._dirty_roots
    assert {p1, p2} & _dirty_ids(sdk), "the operator's targets carry the marking"

    # … and a converged pass drains it completely: no permanent root.
    assert sdk._dream(mode="local")["converged"]
    assert not _dirty_ids(sdk)
    assert not sdk._dirty_roots


def test_a_MITIGATED_operator_is_not_made_a_permanent_root(sdk):
    """A mitigation points AT its operator (``(m)-[:IMPL]->(op)``), which is
    exactly the incoming edge that made the #9269 carve-out grade the operator
    "clearable" when the carve-out tested the NODE alone (#15768 review P1).

    The sweep's own rule is FEEDER-RELATIVE: `_unsweepable_dirty_roots` puts a
    node in `shaped_inputs` only where the FEEDER is operator-ish, so a shaped
    node reached from a PLAIN source — a mitigation — is a participant the sweep
    RETAINS. Grading it clearable dropped its substitution and persisted it:
    measured, three converged local passes AND one full pass left the flag set,
    `stale_backlog` = 1 and `_auto_dream_mode()` 'local' for the life of the
    instance — the #2422/#7505 class this door must not re-make.
    """
    p1, p2, op_id = _belief_chain(sdk)
    sdk._mitigate_operator(op_id, "the source is only partly relevant")
    _clean_slate(sdk)
    epoch_before = sdk._ep_epoch()

    sdk.update_knowledge(op_id, content="relabelled factor")

    assert sdk._ep_epoch() > epoch_before, "the factor's claims must recompute"
    assert op_id not in _dirty_ids(sdk), (
        "a mitigated operator is RETAINED by the sweep, so it must never be a root")
    assert op_id not in sdk._dirty_roots
    assert {p1, p2} & _dirty_ids(sdk), "its targets carry the marking"

    # … and a converged pass drains it completely: no permanent root.
    assert sdk._dream(mode="local")["converged"]
    assert not _dirty_ids(sdk)
    assert not sdk._dirty_roots
    assert sdk._dream(mode="full")["converged_all"]
    assert not _dirty_ids(sdk)
    assert not sdk._dirty_roots


def test_an_operator_shaped_factor_INPUT_is_still_marked(sdk):
    """The operator filter must drop only the roots the sweep RETAINS.

    `_unsweepable_dirty_roots` deliberately retains a top-level operator, but the
    #9269 shaped-INPUT class (an operator-shaped node that is another operator's
    input) is SWEPT BY CLASSIFICATION. Filtering every operator-shaped id — the
    obvious over-reach — would restore the pre-fix no-op for exactly that shape:
    a claim about the record would change and nothing would be marked.

    No repo writer mints an operator-shaped node (`is_operator` is server-owned),
    so the fixture is hand-written, exactly as #9269's is.
    """
    inner = "shaped-input-15691"
    sdk._get_proj().g.query(
        "CREATE (n:Point {id:$id, pointKind:'statement', status:'live', "
        "is_operator:true})",
        params={"id": inner})
    a = _claim(sdk, "plain input A")
    b = _claim(sdk, "plain input B")
    sdk._create_operator("IMPL", a, [b, inner])
    event_id = sdk._create_event("summit-15691", "meeting",
                                 subject="the summit was held in April")["eventId"]
    sdk._get_proj().g.query(
        "MATCH (p:Point {id:$pid}), (e:Event {eventId:$eid}) "
        "MERGE (p)-[:aboutEvent]->(e)",
        params={"pid": inner, "eid": event_id})
    _clean_slate(sdk)
    epoch_before = sdk._ep_epoch()

    sdk.update_knowledge(event_id, subject="the summit was held in March")

    assert sdk._ep_epoch() > epoch_before, (
        "the record's dependent claim must be marked, not filtered away")
    assert inner in _dirty_ids(sdk), (
        "an operator-shaped FACTOR INPUT is sweepable (#9269) and must be kept")

    # The sweep really can clear it — which is why dropping it was wrong.
    assert sdk._dream(mode="full")["converged_all"]
    assert inner not in _dirty_ids(sdk)
    assert inner not in sdk._dirty_roots


def test_a_hybrid_operator_shape_IS_marked_and_drains(sdk):
    """`create_point(op_type=…)` is a CLAIM to EP even though the sweep also
    counts it as a participant, so it must be marked — and it must drain.

    `ep._non_operator` is absence-or-false, so a hybrid (``is_operator: false``
    WITH ``op_type``) stays a claim and a pass AFFECTS it; that is the sweep's
    other clearing path. Trapping every ``op_type`` carrier — the obvious
    over-reach — silently leaves a correction on a record the belief depends on
    unmarked. The fixture is raw Cypher so the graph starts clean and the pin
    measures the DOOR (a baseline write of its own would already mark it).
    """
    hybrid, pa, pb, op = "hybrid-15691", "pa-15691", "pb-15691", "op-15691"
    g = sdk._get_proj().g
    g.query(
        "CREATE (h:Point {id:$hid, pointKind:'statement', status:'live', "
        "is_operator:false, op_type:'IMPL', ep_alpha:1.0, ep_beta:1.0, "
        "baseline_set:true}), "
        "(a:Point {id:$a, pointKind:'statement', status:'live', "
        "ep_alpha:3.0, ep_beta:1.0, baseline_set:true}), "
        "(b:Point {id:$b, pointKind:'statement', status:'live', "
        "ep_alpha:2.0, ep_beta:1.0, baseline_set:true}), "
        "(o:Point {id:$op, is_operator:true, op_type:'IMPL', "
        "direction:'bidirectional', status:'live'}), "
        "(o)-[:IMPL {idx:0}]->(a), (o)-[:IMPL {idx:1}]->(b), "
        "(o)-[:IMPL {idx:2}]->(h)",
        params={"hid": hybrid, "a": pa, "b": pb, "op": op})
    g.query(
        "CREATE (e:Event {eventId:'summit-hybrid', eventKind:'meeting', "
        "status:'live', subject:'the summit was held in April'})"
        " WITH e MATCH (h:Point {id:$hid}) MERGE (h)-[:aboutEvent]->(e)",
        params={"hid": hybrid})
    assert not _dirty_ids(sdk) and not sdk._dirty_roots, "raw fixture starts clean"
    epoch_before = sdk._ep_epoch()

    sdk.update_knowledge("summit-hybrid", subject="the summit was held in March")

    assert sdk._get_entity("summit-hybrid")["subject"] == "the summit was held in March"
    assert sdk._ep_epoch() > epoch_before, (
        "the hybrid is a CLAIM to EP (`_non_operator` admits it) and must be marked")
    assert hybrid in _dirty_ids(sdk)
    # …and it is not a permanent root: a pass affects it and the flag clears.
    assert sdk._dream(mode="full")["converged_all"]
    assert not _dirty_ids(sdk)
    assert not sdk._dirty_roots


def test_a_legacy_op_type_only_operator_marks_nothing_and_strands_nothing(sdk):
    """A migrated operator may carry `op_type` and have LOST `is_operator`.

    EP seeds factors only from ``is_operator = true``, so no pass will ever run a
    legacy operator's factor — while the SWEEP still counts it as a participant
    (``op_type IS NOT NULL``) and never clears it. Persisted, it is a permanent
    root (measured: three converged local passes left the flag set), and the
    claims it feeds strand the same way. So a correction on a record about one
    marks NOTHING: there is no belief EP computes over it to recompute, and a
    marking would only strand. Recorded as a residual, not a silent no-op.
    """
    legacy, pa, pb = "legacy-op-15691", "la-15691", "lb-15691"
    g = sdk._get_proj().g
    g.query(
        "CREATE (o:Point {id:$op, op_type:'IMPL', direction:'bidirectional', "
        "status:'live', ep_alpha:1.0, ep_beta:1.0, baseline_set:true}), "
        "(a:Point {id:$a, pointKind:'statement', status:'live', ep_alpha:3.0, "
        "ep_beta:1.0, baseline_set:true}), "
        "(b:Point {id:$b, pointKind:'statement', status:'live', ep_alpha:2.0, "
        "ep_beta:1.0, baseline_set:true}), "
        "(o)-[:IMPL {idx:0}]->(a), (o)-[:IMPL {idx:1}]->(b)",
        params={"op": legacy, "a": pa, "b": pb})
    g.query(
        "CREATE (e:Event {eventId:'summit-legacy', eventKind:'meeting', "
        "status:'live', subject:'the summit was held in April'})"
        " WITH e MATCH (o:Point {id:$op}) MERGE (o)-[:aboutEvent]->(e)",
        params={"op": legacy})
    assert not _dirty_ids(sdk) and not sdk._dirty_roots, "raw fixture starts clean"
    epoch_before = sdk._ep_epoch()

    sdk.update_knowledge("summit-legacy", subject="the summit was held in March")

    assert sdk._get_entity("summit-legacy")["subject"] == "the summit was held in March"
    assert legacy not in _dirty_ids(sdk), (
        "a participant no sweep can clear must never be persisted as a root")
    assert legacy not in sdk._dirty_roots
    assert not _dirty_ids(sdk), (
        "its targets must not be marked either: EP never selects the factor, so a "
        "root there would strand (measured before this rule)")
    assert sdk._ep_epoch() == epoch_before, (
        "nothing can recompute, so nothing is marked — the legacy-operator gap")
    assert not sdk._dirty_roots


# ── EP-INERT roots: dropped rather than stranded ────────────────


def test_a_draft_claim_about_the_record_is_not_marked(sdk):
    """A `draft` claim is EP-INERT — `_live_only` admits only a live (or absent)
    status — so no converged pass can AFFECT it and a flag on it never clears.

    Marking it would therefore strand the root for the life of the graph (the
    #2422 class), so the door drops it instead: `_promote_point` marks the claim
    on the status→live transition, which is the first moment EP can compute it.
    Measured (#15768 review P2) at the head before this rule: the flag survived
    two converged local passes AND a full pass, `_auto_dream_mode()` 'local'.
    """
    sdk._get_proj().g.query(
        "CREATE (d:Point {id:'draft-15691', pointKind:'statement', status:'draft', "
        "ep_alpha:1.0, ep_beta:1.0, baseline_set:true}), "
        "(e:Event {eventId:'summit-draft-15691', eventKind:'meeting', status:'live', "
        "subject:'the summit was held in April'}) "
        "WITH d, e MERGE (d)-[:aboutEvent]->(e)")
    assert not _dirty_ids(sdk) and not sdk._dirty_roots, "raw fixture starts clean"
    epoch_before = sdk._ep_epoch()

    sdk.update_knowledge("summit-draft-15691", subject="the summit was held in March")

    assert sdk._get_entity("summit-draft-15691")["subject"] == (
        "the summit was held in March")
    assert not _dirty_ids(sdk), (
        "a draft claim is EP-inert: marking it would strand the root, not queue it")
    assert not sdk._dirty_roots
    assert sdk._ep_epoch() == epoch_before


@pytest.mark.parametrize("op_props", [
    "{id:$op, is_operator:true, op_type:'IMPL', direction:'bidirectional', "
    "status:'draft'}",
    "{id:$op, op_type:'IMPL', direction:'bidirectional', status:'live'}",
], ids=["draft-operator", "legacy-op_type-only"])
def test_a_claim_fed_only_by_an_EP_inert_operator_is_not_marked(sdk, op_props):
    """The same rule one hop out: a claim whose ONLY feeder is an operator-ish
    node EP never selects cannot be affected either.

    EP seeds factors only from `is_operator = true` AND a `_live_only` status, so
    a `draft` operator (#780) and a legacy `op_type`-only one both never run —
    while the sweep still counts the claim as a participant and retains it.
    Measured (#15768 review P2): the claim's root survived two converged local
    passes and a full pass. A feeder that is NOT operator-ish keeps the marking —
    the operator-less direct-edge arm can affect it — which is why the rule is
    "every feeder is inert", not "any feeder is inert".
    """
    sdk._get_proj().g.query(
        f"CREATE (o:Point {op_props}), "
        "(c:Point {id:'inert-fed-15691', pointKind:'statement', status:'live', "
        "ep_alpha:3.0, ep_beta:1.0, baseline_set:true}), "
        "(e:Event {eventId:'summit-inert-15691', eventKind:'meeting', status:'live', "
        "subject:'the summit was held in April'}) "
        "WITH o, c, e MERGE (o)-[:IMPL {idx:0}]->(c) MERGE (c)-[:aboutEvent]->(e)",
        params={"op": "inert-op-15691"})
    assert not _dirty_ids(sdk) and not sdk._dirty_roots, "raw fixture starts clean"
    epoch_before = sdk._ep_epoch()

    sdk.update_knowledge("summit-inert-15691", subject="the summit was held in March")

    assert not _dirty_ids(sdk), (
        "EP never selects that factor, so a root here could never clear")
    assert not sdk._dirty_roots
    assert sdk._ep_epoch() == epoch_before


def test_one_LIVE_feeder_keeps_the_marking_even_beside_an_EP_inert_one(sdk):
    """The rule is "EVERY feeder is EP-inert", not "any feeder is" — a mutant
    that drops `- live_feeder` must red here, because it would under-mark a claim
    a live feeder CAN affect, which is the pre-fix bug one shape over.

    The claim is fed by BOTH a legacy `op_type`-only operator (inert, never
    selected) and a PLAIN claim through an operator-less `IMPL` edge — the
    direct-edge arm of `_affected_claims` admits the latter (#888 W5), so the
    claim IS clearable and must be marked.
    """
    sdk._get_proj().g.query(
        "CREATE (o:Point {id:'mixed-op-15691', op_type:'IMPL', "
        "direction:'bidirectional', status:'live'}), "
        "(c:Point {id:'mixed-fed-15691', pointKind:'statement', status:'live', "
        "ep_alpha:3.0, ep_beta:1.0, baseline_set:true}), "
        "(d:Point {id:'mixed-plain-15691', pointKind:'statement', status:'live', "
        "ep_alpha:2.0, ep_beta:1.0, baseline_set:true}), "
        "(e:Event {eventId:'summit-mixed-15691', eventKind:'meeting', status:'live', "
        "subject:'the summit was held in April'}) "
        "WITH o, c, d, e "
        "MERGE (o)-[:IMPL {idx:0}]->(c) MERGE (d)-[:IMPL {idx:0}]->(c) "
        "MERGE (c)-[:aboutEvent]->(e)")
    assert not _dirty_ids(sdk) and not sdk._dirty_roots, "raw fixture starts clean"
    epoch_before = sdk._ep_epoch()

    sdk.update_knowledge("summit-mixed-15691", subject="the summit was held in March")

    assert sdk._ep_epoch() > epoch_before, (
        "a live (plain) feeder keeps the claim EP-affectable, so it must be marked")
    assert "mixed-fed-15691" in _dirty_ids(sdk)
    # … and the marking is CLEARABLE, which is the other half of the rule.
    assert sdk._dream(mode="local")["converged"]
    assert "mixed-fed-15691" not in _dirty_ids(sdk), (
        "a direct-edge factor is affected, so the marking must drain")
    assert "mixed-fed-15691" not in sdk._dirty_roots


def test_one_LIVE_NON_Point_feeder_keeps_the_marking_too(sdk):
    """The live feeder may be ANY epistemic label — `:Subject` as much as a
    plain `:Point` claim (#15768 review P2).

    `:Subject`/`:Object`/`:Event` are epistemic (`epistemic_disjunction`), and
    the sweep reads a root's edges label-agnostically
    (`MATCH (n:Point)-[:IMPL|NAND]-(d) WHERE epistemic_disjunction(d)`), so a
    claim fed only by an inert operator PLUS one live `:Subject` is a
    PARTICIPANT a converged pass clears. Before this case had a feeder pattern
    of its own the door read only `(o:Point)` feeders, the `:Subject` was
    invisible to BOTH halves, and the claim was dropped as EP-inert: measured
    `epoch 0→0`, `dirty=set()`, while a forced mark on the same node drained —
    the stale-belief class #15691 exists to remove.
    """
    sdk._get_proj().g.query(
        "CREATE (o:Point {id:'subfed-op-15691', op_type:'IMPL', "
        "direction:'bidirectional', status:'live'}), "
        "(c:Point {id:'subfed-15691', pointKind:'statement', status:'live', "
        "ep_alpha:3.0, ep_beta:1.0, baseline_set:true}), "
        "(s:Subject {id:'subfed-subject-15691', subjectKind:'theme', "
        "name:'the summit', status:'live'}), "
        "(e:Event {eventId:'summit-subfed-15691', eventKind:'meeting', status:'live', "
        "subject:'the summit was held in April'}) "
        "WITH o, c, s, e "
        "MERGE (o)-[:IMPL {idx:0}]->(c) MERGE (s)-[:IMPL {idx:0}]->(c) "
        "MERGE (c)-[:aboutEvent]->(e)")
    assert not _dirty_ids(sdk) and not sdk._dirty_roots, "raw fixture starts clean"
    epoch_before = sdk._ep_epoch()

    sdk.update_knowledge("summit-subfed-15691", subject="the summit was held in March")

    assert sdk._ep_epoch() > epoch_before, (
        "a live `:Subject` feeder keeps the claim EP-affectable — dropping the "
        "marking here is the stale-belief class this PR exists to remove")
    assert "subfed-15691" in _dirty_ids(sdk)
    # … and the marking must DRAIN, which is the other half of the rule: a root
    # no pass can clear would be the #2422 class instead.
    assert sdk._dream(mode="local")["converged"]
    assert "subfed-15691" not in _dirty_ids(sdk), (
        "the sweep classifies a label-agnostic plain feeder as a participant, "
        "so the marking must drain")
    assert "subfed-15691" not in sdk._dirty_roots


def test_an_OUTGOING_direct_edge_also_keeps_the_marking(sdk):
    """The EP-inert filter must read the factor UNDIRECTED.

    `ep._affected_claims`' operator-less direct-edge arm reads
    `MATCH (a)-[:IMPL|NAND]-(b)` — an operator-less edge is a factor shared by
    BOTH endpoints — and the sweep's `edge_rows` is undirected for the same
    reason. A directed feeder query therefore graded a claim driven by an inert
    operator "EP-inert" and dropped the marking even though its OUTGOING plain
    edge made it affectable (#15768 review P1, measured: unmarked here, and the
    same fixture with the edge flipped marked and drained).
    """
    sdk._get_proj().g.query(
        "CREATE (o:Point {id:'inert-src-op-15691', is_operator:true, op_type:'IMPL', "
        "direction:'bidirectional', status:'draft'}), "
        "(c:Point {id:'outgoing-15691', pointKind:'statement', status:'live', "
        "ep_alpha:3.0, ep_beta:1.0, baseline_set:true}), "
        "(e:Point {id:'outgoing-neighbour-15691', pointKind:'statement', "
        "status:'live', ep_alpha:2.0, ep_beta:1.0, baseline_set:true}) "
        "WITH o, c, e "
        "MERGE (o)-[:IMPL {idx:0}]->(c) MERGE (c)-[:IMPL {idx:0}]->(e)")
    assert not _dirty_ids(sdk) and not sdk._dirty_roots, "raw fixture starts clean"
    epoch_before = sdk._ep_epoch()

    sdk.update_knowledge("outgoing-15691", content="a corrected claim")

    assert sdk._ep_epoch() > epoch_before, (
        "the OUTGOING direct edge makes the claim affectable, so it must be marked")
    assert "outgoing-15691" in _dirty_ids(sdk)
    # … and the marking is clearable, which is the other half of the claim.
    assert sdk._dream(mode="local")["converged"]
    assert "outgoing-15691" not in _dirty_ids(sdk)
    assert "outgoing-15691" not in sdk._dirty_roots


def test_a_re_keyed_label_does_not_lend_its_address_to_a_sibling_label(sdk):
    """The landing carries the address the LABEL's own statement matched on.

    ONE call can re-key one label and match a DIFFERENT label at the same
    address: a `:Source {url: 'shared-15691'}` re-keyed by `url=` beside an
    `:Event {eventId: 'shared-15691'}`. `_CANONICAL_ENTITY_ID_PROPS` visits
    `Source` BEFORE `Event`, so by the time the Event arm runs, the door's
    call-wide `post_write_id` accumulator holds the Source's NEW url. A landing
    recorded from it would resolve `MATCH (n:Event {eventId: 'new-url-…'})` —
    an address that Event never carried — and mark NOTHING: the "landed on both
    and marked neither" shape the door's own comment measures. Measured:
    reverting the append to `post_write_id` leaves the claim below unmarked,
    and no other test in this file reds — every other fixture writes one label
    at one fixed address (`url`/`re-key` appears nowhere else in the file).

    `title` is the prop both arms can apply (`:Source` is a CLOSED property
    surface: an Event-only spelling like `subject` is refused on the Source arm
    before the loop ever reaches the Event). The nodes are minted with Cypher so
    the Event is addressable by the SAME string as the Source's url.
    """
    claim = _claim(sdk, "the summit was held in April")
    sdk._get_proj().g.query(
        "CREATE (e:Event {eventId:'shared-15691', eventKind:'meeting', "
        "status:'live', subject:'the summit was held in April'}), "
        "(s:Source {url:'shared-15691', status:'live'}) "
        "WITH e MATCH (p:Point {id:$pid}) MERGE (p)-[:aboutEvent]->(e)",
        params={"pid": claim})
    _clean_slate(sdk)
    epoch_before = sdk._ep_epoch()

    sdk.update_knowledge("shared-15691", url="new-url-15691",
                         title="the summit was held in March")

    # both labels landed, each at its own address …
    assert sdk._get_entity("new-url-15691") is not None, "the Source was re-keyed"
    stored = sdk._get_proj().g.query(
        "MATCH (e:Event {eventId:'shared-15691'}) RETURN e.title").result_set
    assert stored and stored[0][0] == "the summit was held in March", (
        f"the Event landed at its own eventId address (stored title: {stored!r})")
    # … and the Event's landing still resolves the claim about it.
    assert sdk._ep_epoch() > epoch_before
    assert claim in _dirty_ids(sdk), (
        "the Event landing must carry the eventId its own statement matched on, "
        "not the Source's re-keyed url")


def test_a_hybrid_fed_by_a_DRAFT_operator_is_not_persisted(sdk):
    """The trap's "a pass AFFECTS it" test is EP's SEED criterion, not the flag.

    EP seeds a factor only from an operator that is `is_operator = true` AND
    `_live_only` — so a claim fed by a DRAFT operator plus one live plain input
    was graded clearable by the trap, and no pass ever runs that factor: the
    root stranded (#15768 review P1, measured: three converged local passes AND
    a full pass left the flag set, `_auto_dream_mode()` 'local').
    """
    sdk._get_proj().g.query(
        "CREATE (o:Point {id:'draft-agent-15691', is_operator:true, op_type:'IMPL', "
        "direction:'bidirectional', status:'draft'}), "
        "(p:Point {id:'draft-agent-plain-15691', pointKind:'statement', "
        "status:'live', ep_alpha:2.0, ep_beta:1.0, baseline_set:true}), "
        "(h:Point {id:'draft-agent-hyb-15691', is_operator:false, op_type:'IMPL', "
        "pointKind:'statement', status:'live', ep_alpha:3.0, ep_beta:1.0, "
        "baseline_set:true}), "
        "(e:Event {eventId:'summit-draft-agent-15691', eventKind:'meeting', "
        "status:'live', subject:'the summit was held in April'}) "
        "WITH o, p, h, e "
        "MERGE (o)-[:IMPL {idx:0}]->(h) MERGE (p)-[:IMPL {idx:0}]->(h) "
        "MERGE (h)-[:aboutEvent]->(e)")
    assert not _dirty_ids(sdk) and not sdk._dirty_roots, "raw fixture starts clean"
    epoch_before = sdk._ep_epoch()

    sdk.update_knowledge("summit-draft-agent-15691",
                         subject="the summit was held in March")

    assert not _dirty_ids(sdk), (
        "EP never selects a draft operator's factor, so a root here can never clear")
    assert not sdk._dirty_roots
    assert sdk._ep_epoch() == epoch_before
