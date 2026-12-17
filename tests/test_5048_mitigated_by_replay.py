"""#5048 — a mitigation's ``mitigated_by`` edge, identity and strength must survive ``rebuild_all``.

Root: ``derived = replay(journal)`` (#5048, the consolidation parent; #5089 the
epic). ``mitigate_operator`` writes a mitigation **live** as a NON-operator
Point:

    CREATE (m:Point {is_operator: false, mitigation_strength: s, …})
    CREATE (m)-[:IMPL]->(op), (op)-[:mitigated_by]->(m)

It journals ONE ``OperatorAdded`` whose payload carries ``mitigation_strength``
and an ``operator`` EDGE-descriptor ``{op_type: "IMPL", inputs: [op]}`` (the
descriptor exists so the fold can rebuild the IMPL half; a mitigation is never
an operator — commit_schema.Operator, #4937).

Three replay gaps on that one record, all ``derived = replay(journal)``:

1. **the edge** — ``mitigation_strength`` alone (a property) does not rebuild the
   reverse edge. ``compute_operator_weight`` reads ONLY ``mitigated_by``, so a
   rebuild silently reverted the mitigation's modulator (v3.47 P14: the
   log-additive product of each modifier's ``M ** eps``) to the undecayed base.
2. **the identity** — deriving ``is_operator`` from the descriptor's presence
   re-typed the mitigation as an operator on replay (live ``false`` / no
   ``op_type``; rebuild ``true`` / ``'IMPL'``).
3. **the strength** — the idempotent re-mitigation branch calls
   ``update_point(mid, mitigation_strength=…)``, whose ``PointRevised`` carries
   the value; the revise fold ignored it, so a rebuild reverted to the FIRST
   strength while the edge was present.

The OBSERVABLE asserted here is the resolved operator weight
(``compute_operator_weight``), not edge existence. #3815 established why: an
edge-existence assertion stays green for a mitigation whose strength is never
applied. Edge counts are asserted too, as the MECHANISM, and are counted
GRAPH-WIDE — an outgoing-only count cannot see the wrong-direction edges a
widened predicate would create.

MUTATIONS THAT MUST RED:
- drop the ``mitigated_by`` MERGE in ``edges.py::_create_edges`` → post-rebuild
  weight reads the undecayed base;
- weaken the identity half of the gate to ``not p.get("is_operator")`` (true on
  an ABSENT key) → the EventAPI case reds on its IDENTITY assertion (that
  payload carries no ``is_operator`` at all, so the shared identity arm re-types
  the operator as a non-operator, live and on rebuild). It does NOT red the edge
  assertion — the strength half already excludes that payload — which is
  exactly why the identity is asserted separately. The SDK's generic operator
  stays green under that weakening because its payload states
  ``is_operator: True``;
- weaken the strength half of the gate (drop it, or accept a merely-present
  value) → a non-operator point carrying only an ``operator`` descriptor mints
  ``mitigated_by`` and dampens that operator by the fallback strength (the fold
  is the LIVE+replay edge writer, so this is a belief change, not just a replay
  one); see ``test_payload_without_a_usable_strength_gains_no_edge``;
- let the strength test raise instead of refusing → one hand-edited record
  aborts ``rebuild_all`` after the wipe and leaves the graph with NO edges (see
  the ``out-of-float-range`` parameter);
- drop the BAND from the strength test (keep only a type check) → a payload
  outside the writer's own ``0 <= strength <= 1`` band mints the edge and
  dampens at the read-clamped band edge nobody asked for (see the
  ``above-band`` / ``below-band`` / ``nan`` / ``out-of-float-range``
  parameters);
- make the refusal non-total (drop the ``try``/``except``) → a hostile
  ``int`` subclass whose comparisons raise THROWS out of the fold instead of
  being refused (see the ``hostile-subclass`` parameter);
- gate the MERGE on the origin (``AND s.is_operator = true``, ONTOLOGY §3.9's
  hard rule) → ``rebuild_all`` mints the edge for a `#329`-stub origin where
  ``apply()`` mints nothing, i.e. a live!=replay divergence, which reds
  ``test_non_operator_origin_still_mints_the_edge_for_parity`` (its sibling
  ``…from_an_operator_origin_mints_the_edge`` is the non-vacuity control). The
  rule stays with the SDK writer — see that test's docstring and #5048;
- drop the ``is_operator`` arm in ``entities.py::_upsert_point_props`` → the
  identity parity assertion fails;
- drop the ``mitigation_strength`` fold in ``_revise_point`` → the
  re-mitigation weight reverts to the first strength;
- re-anchor that fold on ``skip_content`` → the superseded-bare-creation case
  reverts to the first strength (the write, not the supersession, is the
  boundary — see ``test_strength_boundary_is_the_write``);
- disable the ``mitigation_strength`` arm in ``_apply_one`` (the PURE fold
  ``consistency`` compares the graph against) → the fold keeps the FIRST
  strength while the graph holds the revised one, so ``check_consistency``
  false-reds a faithful re-mitigation rebuild; the create-path sibling never
  reaches that arm, which is why
  ``test_check_consistency_agrees_on_a_remitigation`` exists;
- replace the ``"mitigation_strength" in persisted_extra_keys`` anchor with a
  hand-spelled ``p.get("mitigation_strength") is not None`` → a creation the
  writer DROPPED (an undeclared list) counts as a write, over-suppresses the
  later ``PointRevised`` and reverts the node to its first strength; see
  ``test_dropped_strength_creation_still_folds_a_later_revision``;
- restore the unconditional ``op_type`` derivation in
  ``consistency._canonical_point_fields`` → ``check_consistency`` reports a
  false content divergence on a faithful rebuild (see
  ``test_check_consistency_agrees_after_rebuild``).

Runs on the ambient ``TORTOISE_DB_URI`` when set (the docker lane) and falls
back to an embedded db, so both the default and the carve-out lane cover it.
"""
from __future__ import annotations

import json
import os
import uuid

import pytest

from tortoise.api import EventAPI, provenance
from tortoise.consistency import check_consistency
from tortoise.log import EventLog
from tortoise.sdk import TortoiseSDK
from tortoise.weights import (
    compute_operator_weight,
    mitigation_factor_for_strength,
)

# A plain IMPL operator's base weight is the unified OPERATOR_BASE_WEIGHT, 4.0
# (ONTOLOGY v3.47; was 1.0 pre-#16545). Pinned as a literal so the expected
# decay is unambiguous.
BASE_WEIGHT = 4.0


def _modulated(base, strength):
    """The operator weight after one live mitigation of ``strength``.

    v3.47 P14 scales the declared effect by the modifier Point's own
    confidence (``m = M ** eps``); an unargued mitigation Point carries the
    universal 50% confidence, so eps = 0.5.
    """
    return base * mitigation_factor_for_strength(strength) ** 0.5
# The sanctioned mitigation band (weights.py: [0.10, 0.50]).
SANCTIONED_STRENGTHS = (0.10, 0.30, 0.50)


class _RaisingInt(int):
    """An ``int`` whose comparisons raise — hostile, but ``isinstance``-legal.

    ``0 <= value`` dispatches to the SUBCLASS's reflected method, so an
    unguarded band check raises instead of refusing. Only a TOTAL refusal
    (``except Exception``) can honour the predicate's "never raises" guarantee.
    """

    def __le__(self, other):  # pragma: no cover - must never be reached
        raise RuntimeError("hostile __le__")

    def __ge__(self, other):  # pragma: no cover - must never be reached
        raise RuntimeError("hostile __ge__")


def _fresh_sdk(tmp_path):
    """A journaled SDK on a test-named graph (rebuild_all refuses non-test)."""
    ns = f"test_5048_{uuid.uuid4().hex[:8]}"
    events = tmp_path / "events"
    events.mkdir()
    if os.environ.get("TORTOISE_DB_URI"):
        sdk = TortoiseSDK(db_path=None, namespace=ns,
                          event_log_path=str(events / "events.jsonl"))
    else:
        sdk = TortoiseSDK(db_path=str(tmp_path / "t5048.db"), namespace=ns,
                          event_log_path=str(events / "events.jsonl"))
    return sdk, events


def _impl_chain(sdk):
    """T0 source -[IMPL]-> downstream claim. Returns (source, claim, op_id)."""
    src = sdk._create_point("statement", "T0 source", status="live",
                           dedup=False)["id"]
    claim = sdk._create_point("statement", "downstream claim", status="live",
                             dedup=False)["id"]
    op_id = sdk._create_operator("IMPL", src, [claim])["id"]
    return src, claim, op_id


def _all_mitigated_by(sdk):
    """Every ``mitigated_by`` edge in the graph, by direction.

    Graph-wide on purpose: an outgoing-only read from the operator cannot see a
    wrong-direction edge a widened predicate would create.
    """
    rows = sdk._get_proj().g.query(
        "MATCH (a:Point)-[:mitigated_by]->(b:Point) RETURN a.id, b.id"
    ).result_set
    return sorted(tuple(r) for r in rows) if rows else []


def _point_identity(sdk, pid):
    """``(is_operator, op_type)`` of one node — the identity a replay must keep."""
    rows = sdk._get_proj().g.query(
        "MATCH (n:Point {id:$id}) RETURN n.is_operator, n.op_type",
        params={"id": pid},
    ).result_set
    return tuple(rows[0]) if rows else None


def _mitigation_row(sdk):
    """``(is_operator, op_type, mitigation_strength)`` of the mitigation Point."""
    rows = sdk._get_proj().g.query(
        "MATCH (m:Point) WHERE m.mitigation_strength IS NOT NULL "
        "RETURN m.is_operator, m.op_type, m.mitigation_strength"
    ).result_set
    return rows[0] if rows else None


def _journal(events) -> list[dict]:
    path = events / "events.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()
            if line.strip()]


def _oracle_strength(tmp_path, records: list[dict], mid: str):
    """Replay ``records`` chronologically through the live ``apply()`` path.

    The oracle is an UNJOURNALED SDK, so replaying a hand-edited journal here
    cannot append to the file under test.
    """
    ns = f"test_5048o_{uuid.uuid4().hex[:8]}"
    if os.environ.get("TORTOISE_DB_URI"):
        oracle = TortoiseSDK(db_path=None, namespace=ns)
    else:
        oracle = TortoiseSDK(db_path=str(tmp_path / "t5048_oracle.db"),
                             namespace=ns)
    try:
        for r in records:
            oracle._get_proj().apply(r)
        return oracle._get_point(mid).get("mitigation_strength")
    finally:
        oracle.close()


class TestMitigatedBySurvivesRebuild:
    """The rebuild must restore the edge the weight reads."""

    @pytest.mark.parametrize("strength", SANCTIONED_STRENGTHS)
    def test_resolved_weight_is_identical_across_rebuild(self, tmp_path, strength):
        """``w_eff`` before the rebuild == ``w_eff`` after it.

        Failing state (pre-fix): post-rebuild weight reads the undecayed base
        (4.0) instead of ``base * M(strength)**0.5`` — ~3.578 at
        strength=0.10 is the first parametrisation to RED (and ~2.828 at
        0.50).
        """
        sdk, events = _fresh_sdk(tmp_path)
        try:
            _src, _claim, op_id = _impl_chain(sdk)
            sdk._mitigate_operator(op_id, f"mitigation at {strength}", strength)

            before = compute_operator_weight(sdk._get_proj(), op_id)
            assert before == pytest.approx(
                _modulated(BASE_WEIGHT, strength))
            assert _all_mitigated_by(sdk), "live write lost the edge"

            sdk._get_proj().rebuild_all(events, confirm_destructive=True)

            after = compute_operator_weight(sdk._get_proj(), op_id)
            assert after == pytest.approx(before), (
                "a rebuild must not move the resolved weight: "
                f"before={before}, after={after}, strength={strength}"
            )
            # The edge is the MECHANISM the weight above reads; assert it is
            # the thing that came back, not merely that the number matched.
            assert _all_mitigated_by(sdk), (
                "rebuild dropped the (op)-[:mitigated_by]->(m) edge — the "
                "mitigation Point survived but its belief effect did not"
            )
        finally:
            sdk.close()

    def test_mitigation_identity_is_stable_across_rebuild(self, tmp_path):
        """The mitigation Point keeps its live identity on replay.

        A mitigation is a NON-operator Point (``is_operator: false``, no
        ``op_type``). Deriving identity from the payload's ``operator``
        descriptor re-typed it as an operator on every rebuild — a
        ``derived = replay(journal)`` divergence, and the reason the descriptor
        and the identity must be told apart.
        """
        sdk, events = _fresh_sdk(tmp_path)
        try:
            _src, _claim, op_id = _impl_chain(sdk)
            sdk._mitigate_operator(op_id, "identity parity", 0.50)

            live = _mitigation_row(sdk)
            assert live is not None, "no mitigation Point found"
            assert live[0] is False, f"live is_operator must be false, got {live!r}"
            assert live[1] is None, f"live op_type must be NULL, got {live!r}"

            sdk._get_proj().rebuild_all(events, confirm_destructive=True)

            rebuilt = _mitigation_row(sdk)
            assert rebuilt == live, (
                "replay re-typed the mitigation Point: "
                f"live={live!r}, rebuilt={rebuilt!r}"
            )
        finally:
            sdk.close()

    def test_remitigation_strength_survives_rebuild(self, tmp_path):
        """A second ``mitigate_operator`` on the same operator folds its strength.

        Failing state (without the ``_revise_point`` fold): the ``PointRevised``
        payload carries the new strength but replay ignores it, so post-rebuild
        ``w_eff`` reverts to the FIRST strength — ~3.578 (0.10) instead of
        ~2.828 (0.50).
        """
        sdk, events = _fresh_sdk(tmp_path)
        try:
            _src, _claim, op_id = _impl_chain(sdk)
            sdk._mitigate_operator(op_id, "first", 0.10)
            sdk._mitigate_operator(op_id, "first", 0.50)  # idempotent update path

            before = compute_operator_weight(sdk._get_proj(), op_id)
            assert before == pytest.approx(
                _modulated(BASE_WEIGHT, 0.50)), (
                "live re-mitigation did not take; the test cannot measure replay"
            )

            sdk._get_proj().rebuild_all(events, confirm_destructive=True)

            after = compute_operator_weight(sdk._get_proj(), op_id)
            assert after == pytest.approx(before), (
                "a rebuild reverted the revised mitigation strength: "
                f"before={before}, after={after}"
            )
        finally:
            sdk.close()

    def test_check_consistency_agrees_after_rebuild(self, tmp_path):
        """The durability GATE must not call a faithful rebuild diverged.

        ``consistency._canonical_point_fields`` reads a nested ``operator``
        descriptor back as a flat ``op_type``. For a mitigation — a
        NON-operator whose payload carries that descriptor only as an edge
        carrier — that re-typed the JOURNAL side as an operator while the
        faithfully replayed graph node has no ``op_type``, so
        ``check_consistency`` reported a false ``divergence="content"`` and
        advised a "replay the journal" repair that could never converge.
        The point's explicit ``is_operator: false`` must outrank the
        descriptor here, exactly as it does in ``_upsert_point_props``.
        """
        sdk, events = _fresh_sdk(tmp_path)
        try:
            _src, _claim, op_id = _impl_chain(sdk)
            sdk._mitigate_operator(op_id, "gate parity", 0.50)
            sdk._get_proj().rebuild_all(events, confirm_destructive=True)

            result = check_consistency(str(events / "events.jsonl"),
                                       sdk._get_proj())
            assert result["ok"], (
                "check_consistency flagged a faithful rebuild as diverged: "
                f"divergence={result.get('divergence')!r}, "
                f"points={result.get('divergent_points')!r}"
            )
        finally:
            sdk.close()

    def test_check_consistency_agrees_on_a_remitigation(self, tmp_path):
        """The durability GATE must agree on the RE-MITIGATION shape too.

        ``consistency`` compares the graph against the PURE ``fold()`` of the
        journal, so every write this PR folds must also ride
        ``_apply_one`` — or the fold keeps the FIRST strength while the graph
        holds the revised one and ``check_consistency`` falsely reports a
        content divergence on a faithful rebuild and advises a repair loop that
        cannot converge. The create-path sibling above never reaches the
        ``PointRevised`` arm, so this shape is the one that covers it.
        """
        sdk, events = _fresh_sdk(tmp_path)
        try:
            _src, _claim, op_id = _impl_chain(sdk)
            mid = sdk._mitigate_operator(op_id, "gate parity", 0.10)["id"]
            sdk._mitigate_operator(op_id, "gate parity", 0.50)  # PointRevised
            sdk._get_proj().rebuild_all(events, confirm_destructive=True)

            rebuilt = sdk._get_point(mid).get("mitigation_strength")
            assert rebuilt == pytest.approx(0.50), (
                f"the revision half of the fixture did not land: {rebuilt!r}"
            )
            result = check_consistency(str(events / "events.jsonl"),
                                       sdk._get_proj())
            assert result["ok"], (
                "check_consistency flagged a faithful re-mitigation rebuild as "
                f"diverged: divergence={result.get('divergence')!r}, "
                f"points={result.get('divergent_points')!r}"
            )
        finally:
            sdk.close()

    def test_strength_boundary_is_the_write(self, tmp_path):
        """A later same-file creation that OMITS the prop is not a boundary.

        ``mitigation_strength`` is an open-set prop written CONDITIONALLY by
        ``_persist_extra_props`` (a ``None``/absent value is skipped), so a
        creation that merely omits it never cleared it live. The correct
        suppression boundary is therefore the ``skip_hash`` one — the creation
        that actually WROTE it (or a hard delete→recreate that cleared it) —
        never ``skip_content``'s unconditional supersession. Anchoring on
        ``skip_content`` reverts the node to its FIRST strength here, measured
        against the chronological ``apply()`` oracle.
        """
        sdk, events = _fresh_sdk(tmp_path)
        try:
            src, _claim, op_id = _impl_chain(sdk)
            mid = sdk._mitigate_operator(op_id, "revise me", 0.10)["id"]
            sdk._mitigate_operator(op_id, "revise me", 0.50)  # PointRevised

            # A LATER same-file creation for the same id that does NOT carry
            # ``mitigation_strength`` — a bare re-emit shape no SDK producer
            # emits, and exactly the case that tells the two anchors apart.
            records = _journal(events)
            records.append({
                "event_id": sdk._ulid(), "ts": "2026-09-18T00:00:00+00:00",
                "type": "PointAdded", "initiated_by": "raw-producer",
                "projection_version": 2,
                "point": {"id": mid, "content": "[MITIGATION] revise me",
                          "pointKind": "statement", "status": "live",
                          "is_operator": False,
                          "operator": {"op_type": "IMPL", "inputs": [src]}},
            })
            (events / "events.jsonl").write_text(
                "".join(json.dumps(r) + "\n" for r in records))

            applied = _oracle_strength(tmp_path, records, mid)
            assert applied == pytest.approx(0.50), (
                "oracle setup drifted — the live path must keep the revision's "
                f"strength, got {applied!r}"
            )

            sdk._get_proj().rebuild_all(events, confirm_destructive=True)

            rebuilt = sdk._get_point(mid).get("mitigation_strength")
            assert rebuilt == pytest.approx(applied), (
                "a superseding creation that never wrote mitigation_strength "
                f"must not suppress the revision: live={applied!r}, "
                f"rebuilt={rebuilt!r}"
            )
            after = compute_operator_weight(sdk._get_proj(), op_id)
            assert after == pytest.approx(
                _modulated(BASE_WEIGHT, 0.50))
        finally:
            sdk.close()

    @pytest.mark.parametrize("strength", [
        # omitted entirely — the shape a low-level EventAPI caller produces
        pytest.param(None, id="omitted"),
        # dropped by ``_persist_extra_props`` (a map, and the Point layer's
        # list policy — ``_POINT_LIST_PROPS`` is EMPTY), so the node ends up
        # with NO strength and a fabricated edge would dampen at the fallback
        pytest.param({"not": "persistable"}, id="map"),
        pytest.param([0.5], id="undeclared-list"),
        # persistable, so it LANDS on the node and is then ignored at read time
        # (#6151: `weights.compute_operator_weight` degrades an unusable strength
        # to the fallback instead of raising, so what the fold protects the
        # rebuild from is silent tolerance, not a crash)
        pytest.param("not-a-number", id="non-numeric"),
        # a value ``math.isfinite`` cannot even CONVERT: accepting it (or
        # letting the conversion raise) turned one hand-edited record into an
        # abort of the whole rebuild AFTER the wipe
        pytest.param(10 ** 400, id="out-of-float-range"),
        # out of the writer's band — ``mitigate_operator`` raises on these, so
        # admitting one would authorise a dampening at the read-clamped band
        # edge that no record ever asked for
        pytest.param(5.0, id="above-band"),
        pytest.param(-0.5, id="below-band"),
        pytest.param(float("nan"), id="nan"),
        # a hostile int SUBCLASS whose comparisons raise: ``isinstance`` admits
        # it, so a refusal that is not TOTAL throws instead of refusing — and
        # ``_create_edges`` is the live writer, where a caller controls the
        # payload (``EventAPI.add_point(**fields)``)
        pytest.param(_RaisingInt(1), id="hostile-subclass"),
    ])
    def test_payload_without_a_usable_strength_gains_no_edge(self, tmp_path,
                                                             strength):
        """Only a NON-operator point carrying a usable strength is a mitigation.

        ``EventAPI.add_point(content, prov, **fields)`` forwards arbitrary
        fields, and ``_create_edges`` is the SHARED live+replay edge writer, so
        a low-level producer can attach an ``operator`` descriptor to a
        non-operator point. That is not a record any live writer produced — and
        neither is one whose ``mitigation_strength`` is merely PRESENT but
        unusable (``mitigate_operator`` writes a finite real IN ITS BAND; the
        passthrough drops a map/list, a non-numeric value is ignored at read
        time (#6151), an out-of-band value is one the writer itself rejects, and a
        value past float range must not be allowed to abort the rebuild).
        Minting ``mitigated_by`` for any of them dampens the operator by the
        0.30 fallback strength (measured 4.0 -> ~3.162) — a silent belief
        change.
        """
        sdk, _events = _fresh_sdk(tmp_path)
        try:
            _src, _claim, op_id = _impl_chain(sdk)
            victim = sdk._create_point("statement", "annotated rel",
                                      status="live", dedup=False)["id"]
            before = compute_operator_weight(sdk._get_proj(), op_id)
            assert before == pytest.approx(BASE_WEIGHT)

            payload = {
                "id": victim, "content": "annotated rel",
                "is_operator": False,
                "operator": {"op_type": "IMPL", "inputs": [op_id]},
            }
            if strength is not None:
                payload["mitigation_strength"] = strength
            sdk._get_proj()._upsert_point_edges(payload)

            assert _all_mitigated_by(sdk) == [], (
                "a non-operator descriptor with an unusable "
                f"mitigation_strength ({strength!r}) minted a mitigated_by edge"
            )
            assert compute_operator_weight(
                sdk._get_proj(), op_id) == pytest.approx(before), (
                "a non-mitigation payload moved the operator's resolved weight"
            )
        finally:
            sdk.close()

    def test_non_operator_origin_still_mints_the_edge_for_parity(self, tmp_path):
        """NOT gated on the origin — this GUARDS the revert, it is not a
        parity measurement.

        ONTOLOGY §3.9's hard rule (#2315) is that ``mitigated_by`` originates
        only from an ``is_operator:true`` Point, and ``mitigate_operator``
        enforces it. The fold must NOT re-enforce it: adding ``AND
        s.is_operator = true`` was measured to make ``rebuild_all`` mint the
        edge for a `#329`-stub origin (``is_operator=false``, created when a
        short ``src`` does not resolve yet) where ``apply()`` minted nothing —
        and for a long unresolved ``src`` the two engines disagree in the same
        direction, because ``_create_edges`` skips the whole typed block at
        apply time and pass-1a hoisting resolves the origin at rebuild time.
        That is a live!=replay divergence, the invariant this fold exists to
        establish, traded for an edge ONTOLOGY itself calls dead structure (no
        EP factor addresses a non-operator). Recorded on #5048 with both
        measurements, together with the root: those two shapes diverge for the
        PRE-EXISTING ``IMPL``/``INPUT`` MERGEs as well, so the fold inherits the
        divergence rather than creating it.

        What THIS test pins is only that the fold accepts the record, so a
        future re-addition of the origin predicate reds it: the sibling
        ``…from_an_operator_origin_mints_the_edge`` is the non-vacuity control.
        """
        sdk, _events = _fresh_sdk(tmp_path)
        try:
            _src, _claim, op_id = _impl_chain(sdk)
            mitigation = sdk._create_point("statement", "the mitigation",
                                          status="live", dedup=False)["id"]
            bystander = sdk._create_point("statement", "not an operator",
                                         status="live", dedup=False)["id"]
            assert _point_identity(sdk, bystander) == (False, None), (
                "the fixture must name a NON-operator as the origin"
            )

            sdk._get_proj()._upsert_point_edges({
                "id": mitigation, "content": "the mitigation",
                "is_operator": False, "mitigation_strength": 0.5,
                "operator": {"op_type": "IMPL", "inputs": [bystander]},
            })
            assert _all_mitigated_by(sdk) == [(bystander, mitigation)], (
                "the fold must rebuild the edge the record names, whatever the "
                "origin's flag is — see this test's docstring for why"
            )
            assert compute_operator_weight(
                sdk._get_proj(), op_id) == pytest.approx(BASE_WEIGHT), (
                "the edge must dampen only the operator it names"
            )
        finally:
            sdk.close()

    def test_mitigation_payload_from_an_operator_origin_mints_the_edge(
            self, tmp_path):
        """Non-vacuity control: an operator ``src`` mints the edge too.

        The sibling test asserts the edge for a non-operator origin; this one
        asserts the honest record is not refused in the process, so the
        acceptance is a property of the fold rather than of one fixture.
        """
        sdk, _events = _fresh_sdk(tmp_path)
        try:
            _src, _claim, op_id = _impl_chain(sdk)
            mitigation = sdk._create_point("statement", "the mitigation",
                                          status="live", dedup=False)["id"]
            assert _point_identity(sdk, op_id) == (True, "IMPL"), (
                "the fixture's origin must be an operator"
            )

            sdk._get_proj()._upsert_point_edges({
                "id": mitigation, "content": "the mitigation",
                "is_operator": False, "mitigation_strength": 0.5,
                "operator": {"op_type": "IMPL", "inputs": [op_id]},
            })
            assert _all_mitigated_by(sdk) == [(op_id, mitigation)], (
                "an operator origin must mint the mitigated_by edge"
            )
            # The weight MOVES (the minted edge is read) even though the node
            # itself never received ``mitigation_strength`` here — this call
            # writes only the EDGES, so the read uses the documented fallback.
            # The exact per-strength value is pinned by the rebuild tests.
            assert compute_operator_weight(
                sdk._get_proj(), op_id) < BASE_WEIGHT, (
                "the minted edge did not dampen the operator it names"
            )
        finally:
            sdk.close()

    def test_dropped_strength_creation_still_folds_a_later_revision(
            self, tmp_path):
        """The anchor is the WRITER'S OUTCOME, not a hand-spelled guess.

        ``_persist_extra_props`` also drops undeclared list/tuple values
        (``_POINT_LIST_PROPS`` is EMPTY), so a creation whose payload says
        ``mitigation_strength: [0.5]`` writes NOTHING to the node — while a
        hand-spelled ``p.get("mitigation_strength") is not None`` test would
        count it as a write and anchor the skip on it, over-suppressing the
        later ``PointRevised`` that follows. Only the writer's reported outcome
        (``"mitigation_strength" in persisted_extra_keys``) tells the two
        apart, so that is what this pins: the revision must still fold.
        """
        sdk, events = _fresh_sdk(tmp_path)
        try:
            src, _claim, op_id = _impl_chain(sdk)
            mid = sdk._mitigate_operator(op_id, "revise me", 0.10)["id"]
            sdk._mitigate_operator(op_id, "revise me", 0.50)  # PointRevised
            records = _journal(events)
            # A LATER same-file creation that NAMES the prop in a form the
            # writer drops. ``superseded`` is true for the revision because a
            # creation follows it, so the anchor decides whether the revision
            # still folds — and only the writer's outcome knows that this
            # creation wrote nothing.
            records.append({
                "event_id": sdk._ulid(), "ts": "2026-09-18T00:00:00+00:00",
                "type": "PointAdded", "initiated_by": "raw-producer",
                "projection_version": 2,
                "point": {"id": mid, "content": "[MITIGATION] revise me",
                          "pointKind": "statement", "status": "live",
                          "is_operator": False, "mitigation_strength": [0.5],
                          "operator": {"op_type": "IMPL", "inputs": [src]}},
            })
            (events / "events.jsonl").write_text(
                "".join(json.dumps(r) + "\n" for r in records))

            applied = _oracle_strength(tmp_path, records, mid)
            assert applied == pytest.approx(0.50), (
                "oracle setup drifted — the live path must end at the "
                f"revision's strength, got {applied!r}"
            )

            sdk._get_proj().rebuild_all(events, confirm_destructive=True)

            rebuilt = sdk._get_point(mid).get("mitigation_strength")
            assert rebuilt == pytest.approx(applied), (
                "a creation whose strength the writer DROPPED must not anchor "
                f"the skip: live={applied!r}, rebuilt={rebuilt!r}"
            )
        finally:
            sdk.close()

    @pytest.mark.parametrize("strength", [True, False])
    def test_bool_strength_still_rebuilds_the_edge(self, tmp_path, strength):
        """A ``bool`` strength is REAL to the writer, so it must not be refused.

        ``mitigate_operator`` accepts one (the range check passes for
        ``False``/``True``), ``weights.mitigation_factor_for_strength`` clamps it
        to the band edge, and the node stores it. Refusing it in the gate would
        silently drop a real mitigation's edge — measured ``w_eff`` ~3.578 live
        -> 4.0 rebuilt for ``False`` (0.10 → ×0.80, then M**0.5 on the 4.0
        base). Rejecting a bool belongs at the WRITER, as its own decision; the
        fold mirrors what the writer accepted.
        """
        sdk, events = _fresh_sdk(tmp_path)
        try:
            _src, _claim, op_id = _impl_chain(sdk)
            sdk._mitigate_operator(op_id, f"bool {strength}", strength)

            before = compute_operator_weight(sdk._get_proj(), op_id)
            assert before != pytest.approx(BASE_WEIGHT), (
                "the live bool strength was a no-op; the test cannot measure it"
            )
            assert _all_mitigated_by(sdk), "live write lost the edge"

            sdk._get_proj().rebuild_all(events, confirm_destructive=True)

            assert _all_mitigated_by(sdk), (
                "a bool strength lost its mitigated_by edge on rebuild"
            )
            assert compute_operator_weight(
                sdk._get_proj(), op_id) == pytest.approx(before), (
                f"a bool strength moved w_eff: before={before}, "
                f"after={compute_operator_weight(sdk._get_proj(), op_id)}"
            )
        finally:
            sdk.close()

    def test_generic_impl_operator_gains_no_mitigated_by(self, tmp_path):
        """The gate holds: only a mitigation Point may own the edge.

        ``mitigated_by`` is canonical ONLY from a mitigation Point (#4937);
        ``compute_operator_weight`` reads any such edge. A fix that
        reconstructed the reverse edge for EVERY IMPL operator would silently
        dampen unrelated operators, so the graph-wide edge count is pinned at
        zero both live and after a rebuild.
        """
        sdk, events = _fresh_sdk(tmp_path)
        try:
            _src, _claim, op_id = _impl_chain(sdk)
            assert _all_mitigated_by(sdk) == []
            before = compute_operator_weight(sdk._get_proj(), op_id)
            assert before == pytest.approx(BASE_WEIGHT)

            sdk._get_proj().rebuild_all(events, confirm_destructive=True)

            assert _all_mitigated_by(sdk) == [], (
                "a generic IMPL operator must never acquire mitigated_by"
            )
            assert compute_operator_weight(sdk._get_proj(), op_id) == pytest.approx(
                before)
        finally:
            sdk.close()

    def test_eventapi_impl_operator_gains_no_mitigated_by(self, tmp_path):
        """The MAIN ingest producer's operator must not gain the edge.

        ``EventAPI._point`` builds the ``OperatorAdded`` payload WITHOUT an
        ``is_operator`` key, so a gate on the key's ABSENCE (`not p.get(...)`)
        fires for every IMPL operator the extractor/ingest path creates and
        dampens each of its inputs. The gate must require the explicit-False
        identity a mitigation carries.
        """
        sdk, events = _fresh_sdk(tmp_path)
        try:
            proj = sdk._get_proj()
            api = EventAPI(EventLog(str(events / "events.jsonl")),
                           initiated_by="extractor", projection=proj)
            prov = provenance("doc.txt", [0, 10], "quote", extracted_by="t@0")
            a = api.add_point("T0 source", prov)
            b = api.add_point("downstream claim", prov)
            op_id = api.add_operator("IMPL", [a, b], prov)

            # The EDGE assertion alone is NOT enough here: the strength half of
            # the gate already excludes this payload, so a predicate reading the
            # flag as merely FALSY (`not p.get("is_operator")`) still leaves the
            # edge absent — while silently re-typing the operator as a
            # non-operator through the shared identity arm. Assert the identity
            # too, live and after the rebuild.
            assert _point_identity(sdk, op_id) == (True, "IMPL"), (
                "a live EventAPI IMPL operator was re-typed: "
                f"{_point_identity(sdk, op_id)!r}"
            )
            assert _all_mitigated_by(sdk) == [], (
                "a live EventAPI IMPL operator gained mitigated_by edges"
            )
            proj.rebuild_all(events, confirm_destructive=True)
            assert _point_identity(sdk, op_id) == (True, "IMPL"), (
                "replay re-typed a generic EventAPI IMPL operator: "
                f"{_point_identity(sdk, op_id)!r}"
            )
            assert _all_mitigated_by(sdk) == [], (
                "a replayed EventAPI IMPL operator gained mitigated_by edges"
            )
        finally:
            sdk.close()

    def test_operator_payload_carrying_the_property_gains_no_edge(self, tmp_path):
        """An OPERATOR payload that carries the property is still not a mitigation.

        ``rebuild_all``'s #548 graph-only path synthesizes an ``OperatorAdded``
        for an operator that carries ``mitigation_strength`` as an open-set
        passthrough property (``update_point(op, mitigation_strength=…)``). A
        gate keyed on the property would fire and dampen the operator's inputs —
        points that were never mitigated.
        """
        sdk, _events = _fresh_sdk(tmp_path)
        try:
            src, _claim, op_id = _impl_chain(sdk)
            payload = {
                "id": op_id, "content": "operator", "is_operator": True,
                "op_type": "IMPL", "mitigation_strength": 0.5,
                "operator": {"op_type": "IMPL", "inputs": [src]},
            }
            sdk._get_proj()._upsert_point_edges(payload)
            assert _all_mitigated_by(sdk) == [], (
                "an operator payload must not create mitigated_by edges"
            )
        finally:
            sdk.close()


# ── #14936: the DECLARED modulator survives `rebuild_all` too ────────────────

class TestDeclaredModulatorSurvivesRebuild:
    """A migrating row's `mitigation_charge`/`mitigation_magnitude` must replay.

    ⛔ WHY THIS IS NOT OPTIONAL (#14936). The pair is a new open-set prop on the
    mitigation Point. If a rebuild loses it, the read path falls back to the
    DERIVED down-only `mitigation_strength` projection — so a rebuilt BOOST
    silently becomes a dampening. That is the pristine #5048 shape: `derived =
    replay(journal)` disagreeing with the live graph, on the property that
    decides which DIRECTION the mitigation points.
    """

    # v3.47 P14: the declared modulator is scaled by the mitigation Point's
    # own confidence (m = M ** eps); a fresh, unargued Point carries the
    # universal 50% confidence, so eps = 0.5.
    @pytest.mark.parametrize("charge,magnitude,expected", [
        ("increase", "strong", 2.00 ** 0.5),
        ("decrease", "decisive", 0.10 ** 0.5),
        ("decrease", "moderate", 0.625 ** 0.5),
    ])
    def test_resolved_weight_is_identical_across_rebuild(
            self, tmp_path, charge, magnitude, expected):
        sdk, events = _fresh_sdk(tmp_path)
        try:
            _src, _claim, op_id = _impl_chain(sdk)
            sdk._mitigate_operator(op_id, f"{charge} {magnitude}",
                                   charge=charge, magnitude=magnitude)

            before = compute_operator_weight(sdk._get_proj(), op_id)
            assert before == pytest.approx(BASE_WEIGHT * expected), (
                f"the live write did not price {charge}×{magnitude}")

            sdk._get_proj().rebuild_all(events, confirm_destructive=True)

            after = compute_operator_weight(sdk._get_proj(), op_id)
            assert after == pytest.approx(before), (
                f"a rebuild moved the resolved weight for {charge}×{magnitude}: "
                f"before={before}, after={after}. The declared pair did not "
                "replay, so the derived strength alone priced it")
        finally:
            sdk.close()

    def test_a_RE_mitigation_declaration_replays(self, tmp_path):
        """The UPDATE path: a row that started legacy and was re-declared.

        The first write carries only `mitigation_strength`, so the declared pair
        reaches the graph through the `PointRevised` extras of the IDEMPOTENT
        re-mitigation. Without the fold clause for those extras a rebuild keeps
        the FIRST declaration — and since the legacy strength now reads as a
        `decrease`, a rebuilt boost comes back as a dampening.
        """
        sdk, events = _fresh_sdk(tmp_path)
        try:
            _src, _claim, op_id = _impl_chain(sdk)
            sdk._mitigate_operator(op_id, "same reason", strength=0.30)
            sdk._mitigate_operator(op_id, "same reason", charge="increase",
                                   magnitude="strong")
            before = compute_operator_weight(sdk._get_proj(), op_id)
            assert before == pytest.approx(BASE_WEIGHT * (2.00 ** 0.5))

            sdk._get_proj().rebuild_all(events, confirm_destructive=True)

            after = compute_operator_weight(sdk._get_proj(), op_id)
            assert after == pytest.approx(before), (
                f"a rebuild reverted a RE-declared modulator: before={before}, "
                f"after={after} — the PointRevised extras did not fold")
        finally:
            sdk.close()

    def test_a_legacy_reassertion_RETRACTS_the_declaration_across_a_rebuild(self, tmp_path):
        """The REVERSE direction: a declaration superseded by a `strength=` write.

        #15666 review P1 — `_mitigate_operator(strength=…)` on a node that
        already carried `mitigation_charge`/`_magnitude` stored the number and
        left the pair in place, so `mitigation_modulator_for_row` (which prefers
        the pair) kept pricing the SUPERSEDED declaration. The write now states
        both keys as `None`, which the live `SET n += $props` applies as a
        REMOVAL — and this pins the other half of that contract: the clear must
        survive `rebuild_all`, or a rebuild resurrects a declaration the caller
        retracted, on the property that decides the SIGN of the effect.
        """
        sdk, events = _fresh_sdk(tmp_path)
        try:
            _src, _claim, op_id = _impl_chain(sdk)
            sdk._mitigate_operator(op_id, "same reason", charge="increase",
                                   magnitude="strong")
            assert compute_operator_weight(sdk._get_proj(), op_id) == \
                pytest.approx(BASE_WEIGHT * (2.00 ** 0.5))
            sdk._mitigate_operator(op_id, "same reason", strength=0.50)
            before = compute_operator_weight(sdk._get_proj(), op_id)
            assert before == pytest.approx(_modulated(BASE_WEIGHT, 0.50)), (
                "the legacy re-assertion did not retract the declared boost")

            sdk._get_proj().rebuild_all(events, confirm_destructive=True)

            after = compute_operator_weight(sdk._get_proj(), op_id)
            assert after == pytest.approx(before), (
                f"a rebuild resurrected the RETRACTED declaration: "
                f"before={before}, after={after} — the explicit `None` clear "
                f"did not fold through PointRevised")
        finally:
            sdk.close()


def test_a_re_mitigated_point_carries_the_graph_vector_in_the_record(tmp_path):
    """#15975 — a re-mitigation must leave the record's point vector equal to
    the graph's (a `[MITIGATION]` point was previously GRAPH-ONLY).

    `mitigate_operator`'s idempotent branch (v3.47 §3.9: keyed on the SAME
    reason) revises the mitigation Point's strength; the graph re-derives its
    vector from the content (#4208) while the journal's `PointRevised` carries
    `new_content` with no vector. The record writer derives that vector at its
    own write seam, so the `public.point` UPDATE binds the same vector the node
    holds.
    """
    from tortoise import record_projection as rp
    from tortoise.record_writer import derived_embedding_columns

    sdk, events = _fresh_sdk(tmp_path)
    try:
        _src, _claim, op_id = _impl_chain(sdk)
        mid = sdk._mitigate_operator(op_id, "because reasons", 0.50)["id"]
        sdk._mitigate_operator(op_id, "because reasons", 0.80)

        point = sdk._get_point(mid)
        assert point.get("content") == "[MITIGATION] because reasons", point
        graph_vec = point.get("embedding")
        assert graph_vec is not None, (
            "the graph did not re-encode the revised mitigation — the probe "
            "cannot measure record/graph parity")

        revised = [r for r in _journal(events)
                   if r.get("type") == "PointRevised" and r.get("id") == mid]
        assert revised, "no PointRevised journal record for the re-mitigation"
        assert "embedding" not in revised[-1], (
            "the derived vector is still journalled on PointRevised (#4208 "
            "strips it) — the record derivation premise changed")

        derived = derived_embedding_columns(revised[-1])
        record_vec = derived.columns.get("embedding")
        assert record_vec is not None, (
            f"the record derived no vector for the content edit: {derived.skipped}")
        assert list(record_vec) == pytest.approx(list(graph_vec), abs=1e-5), (
            "the record's derived vector disagrees with the graph node's vector")

        plan = rp.replay_plan(revised[-1:], org_id="org", graph_id="g",
                              derived={0: derived.columns})
        updates = [s for s in plan if s.sql.startswith("UPDATE public.point ")]
        assert len(updates) == 1 and "embedding" in updates[0].param_columns
    finally:
        sdk.close()


def test_a_re_mitigation_encodes_the_remitigated_content_ONCE(tmp_path, monkeypatch):
    """#15975 review P2 — the graph encode and the record derivation of the
    re-mitigated content share ONE model call (the memo). Under v3.47 §3.9 a
    same-reason re-mitigation keeps the content and revises the strength; the
    `PointRevised` path still re-encodes that content. Without the graph door
    going through `derived_embedding.encode`, the record derivation paid a
    second call for the same text."""
    from tortoise import embeddings
    from tortoise import record_writer as rw
    from tortoise.record_writer import derived_embedding_columns

    seen: list[str] = []
    real = embeddings.encode_for_row

    def counting(content, expected_dim=None, **kw):
        seen.append(content)
        return real(content, expected_dim, **kw)

    # Stand in for an armed record write by running the record's OWN derivation
    # on the record the SDK hands it (no Postgres in this lane).
    def record_stub(record, **kwargs):
        derived_embedding_columns(record)
        return None

    sdk, _events = _fresh_sdk(tmp_path)
    try:
        _src, _claim, op_id = _impl_chain(sdk)
        sdk._mitigate_operator(op_id, "exactly once please", 0.50)
        monkeypatch.setattr(embeddings, "encode_for_row", counting)
        monkeypatch.setattr(rw, "write_live_record", record_stub)
        text = "[MITIGATION] exactly once please"
        sdk._mitigate_operator(op_id, "exactly once please", 0.80)
        assert seen.count(text) == 1, (
            f"the re-mitigated content was encoded {seen.count(text)} times — "
            f"the graph encode and the record derive did not share the "
            f"one-encode memo")
    finally:
        sdk.close()
