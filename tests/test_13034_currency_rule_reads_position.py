"""Issue #13034 — the reader rule reads BOTH axes, and five consumers use it.

Design of record: ``docs/plans/2026-11-15-state-lifecycle-and-pipelines.md`` §6
— *"Is this still served as current?"* has TWO sources of meaning, and either
one alone is an ending:

* the LIFECYCLE WORD — ``status`` in the terminal vocabulary, or the legacy
  ``outdated`` flag;
* the POSITION AXIS — the durable ``isClosed`` marker, or a stage in the
  ``terminal`` pipeline slot (``tortoise/pipeline.py``).

At this issue's head ``live._terminal_excluded`` / ``is_terminal_status`` read
only the first (and only two of its three arms), and five consumers did not use
the predicate at all — so a closed object and a superseded claim were served as
current, and a superseded claim's stored prior stayed in EP's evidence set.

Measured before/after (private lane, isolated graph) — see the PR body for the
full table:

| behaviour | before | after |
|---|---|---|
| an Object ended ONLY by ``isClosed`` (status absent/live, flag unset) served by the Object FTS leg | served | not served |
| the same object resolved by the live name resolver | ``id`` | ``None`` |
| ``derived_invalidation`` retires its derived caches | ``None`` (no reason) | ``target-retired`` |
| a superseded claim in EP's hydrated evidence set | present, prior (8.0, 2.0) | absent |

Lane: needs a live FalkorDB (a private test lane: ``tools/test_lane.py run --
tests/test_13034_currency_rule_reads_position.py``); the predicate-matrix and
census classes are pure Python and need no database.
"""
from __future__ import annotations

import ast
import asyncio
import os
import re
import symtable
import sys
import uuid
from pathlib import Path
from typing import ClassVar

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest

from tests import _live_utils
from tortoise import derived_invalidation as di
from tortoise import live, pipeline
from tortoise.entity_identity import resolve_entity_id_same_entity
from tortoise.live import (
    TERMINAL_EXCLUDED_STATUSES,
    TERMINAL_STAGE_SLOT,
    _terminal_excluded,
    _terminal_expression,
    is_position_ended,
    is_terminal_status,
)
from tortoise.sdk import TortoiseSDK
from tortoise.search_engine import run_fts_query

#: A slot that LOOKS terminal and is not one. The slot is compared EXACTLY, on
#: every representation (#13450 review, P3): the Python mirror, the Cypher twin
#: (`coalesce(n.pipelineSlot, '') <> 'terminal'`) and `pipeline`'s own
#: `PipelineStage.is_terminal` all read `" terminal "` as CURRENT. It is
#: enumerated here because it used to sit OUTSIDE this file's truth table while
#: the Python arm stripped it and the Cypher arm did not — the one value the
#: two sides disagreed on, in the silent-drop direction.
PADDED_TERMINAL_SLOT = f" {TERMINAL_STAGE_SLOT} "

GRAPH = f"tortoise_test_13034_{uuid.uuid4().hex[:8]}"
DB_URI = _live_utils.docker_uri(GRAPH)
FALKORDB_AVAILABLE = False
_OLD_URI = os.environ.get("TORTOISE_DB_URI")
try:
    os.environ["TORTOISE_DB_URI"] = DB_URI
    _probe = TortoiseSDK()
    _probe._get_proj().g.query("RETURN 1")
    _probe.close()
    FALKORDB_AVAILABLE = True
    # ⛔ ⛔ A rename or typo in a seam this probe touches must NOT be read as
    #   "storage unavailable": that is exactly how #13899's retirement hid for a
    #   whole wave — the probe's own `except Exception` turned an AttributeError
    #   into a SKIP locally and a hard refusal in CI that names no retired door
    #   (#14114 class 2, #14125). `AttributeError`/`NameError`/`TypeError`/`ImportError` are
    #   PROGRAMMING errors and are re-raised; only genuine transport/driver
    #   failures fall through to the unavailable arm.
except (AttributeError, NameError, TypeError, ImportError):
    raise
except Exception:
    pass
finally:
    if _OLD_URI is not None:
        os.environ["TORTOISE_DB_URI"] = _OLD_URI
    else:
        os.environ.pop("TORTOISE_DB_URI", None)

_needs_db = pytest.mark.skipif(
    not FALKORDB_AVAILABLE, reason="Live FalkorDB (Docker) not available")


@pytest.fixture(autouse=True)
def _isolated_db_uri():
    _old = os.environ.get("TORTOISE_DB_URI")
    os.environ["TORTOISE_DB_URI"] = DB_URI
    yield
    if _old is not None:
        os.environ["TORTOISE_DB_URI"] = _old
    else:
        os.environ.pop("TORTOISE_DB_URI", None)


def _fresh_sdk() -> TortoiseSDK:
    sdk = TortoiseSDK(db_path=None, namespace=None)
    sdk._db_uri = DB_URI
    sdk._proj = None  # force re-init on first use
    return sdk


def _stored(g, label: str, node_id: str):
    rows = g.query(
        f"MATCH (n:{label} {{id:$id}}) RETURN n.status, "
        "coalesce(n.outdated, false), coalesce(n.isClosed, false), "
        "n.pipelineSlot",
        params={"id": node_id}).result_set
    return rows[0] if rows else None


# ══════════════════════════════════════════════════════════════════════════
# 1. The predicate reads both sources — the Python mirror
# ══════════════════════════════════════════════════════════════════════════


class TestThePythonMirrorReadsBothAxes:
    """No database: the mirror's own truth table, both axes, one function."""

    @pytest.mark.parametrize("status", [None, "live", "draft"])
    def test_a_live_word_with_no_position_is_current(self, status):
        assert is_terminal_status(status) is False

    @pytest.mark.parametrize("status", [None, "live", "draft"])
    def test_the_durable_marker_ends_it_whatever_the_word_says(self, status):
        # The measured defect: status still live, no `outdated` flag, and the
        # object is closed — every read surface served it as current.
        assert is_terminal_status(status, False, is_closed=True) is True

    @pytest.mark.parametrize("status", [None, "live", "draft"])
    def test_a_terminal_slot_ends_it_whatever_the_word_says(self, status):
        assert is_terminal_status(
            status, False, stage_slot=TERMINAL_STAGE_SLOT) is True

    @pytest.mark.parametrize("slot", ["entry", "active", "suspended", "", None,
                                      PADDED_TERMINAL_SLOT])
    def test_a_non_terminal_slot_is_not_an_ending(self, slot):
        # §4: those slots say how far along, never whether the commitment
        # still stands. A missing stage is not an ending either.
        # ⛔ AND NEITHER IS A PADDED ONE (#13450 review, P3): the slot is
        # compared EXACTLY, so `" terminal "` is not an ending here — which is
        # what the Cypher twin (`coalesce(n.pipelineSlot, '') <> 'terminal'`)
        # and `pipeline.PipelineStage.is_terminal` already answered.
        assert is_terminal_status("live", False, stage_slot=slot) is False

    def test_both_axes_are_read_not_one(self):
        # A word terminal on the lifecycle axis, and one on the position axis,
        # both answer True — the two are sources of ONE answer.
        assert is_terminal_status("superseded") is True
        assert is_terminal_status("live", is_closed=True) is True

    def test_the_marker_is_read_by_truthiness_like_advance_stage(self):
        # `pipeline.advance_stage` reads `bool(cur.get("isClosed"))`, and the
        # legacy `outdated` arm reads `bool()`. A truthy non-boolean legacy
        # value is an ending on all three reads rather than on two of them.
        assert is_position_ended(is_closed="yes") is True
        assert is_position_ended(is_closed=1) is True
        assert is_position_ended(is_closed=False) is False
        assert is_position_ended(is_closed=None) is False

    def test_the_predicate_does_not_read_goal_state(self):
        # §6: `goalState` is a legacy arm in `derived_invalidation`, never a
        # fifth input to the shared rule. Pinned because "align the two axes"
        # could be misread as "fold goalState into the predicate".
        assert "goalState" not in _terminal_excluded.__doc__
        assert "goalState" not in is_terminal_status.__doc__

    def test_the_family_seam_still_decides_the_vocabulary_only(self):
        # `excluded=` chooses WHICH WORDS end a thing; the position axis is a
        # different SOURCE and is read regardless (no opt-out to wire).
        clause = _terminal_excluded(
            "o.status", excluded=frozenset({"superseded"}),
            include_outdated_flag=False)
        assert "o.status <> 'superseded'" in clause
        assert "coalesce(o.isClosed, false) = false" in clause
        assert f"coalesce(o.pipelineSlot, '') <> '{TERMINAL_STAGE_SLOT}'" in clause
        # …and the flag conjunct still obeys its own switch.
        assert "o.outdated" not in clause

    def test_the_terminal_slot_literal_is_pipelines_terminal_role(self):
        # live.py is a LEAF (pipeline imports entity_identity imports live), so
        # the literal is declared here rather than imported. This pins it to
        # the pipeline module's own role for the slot, so a rename of the role
        # cannot leave the predicate reading a slot nobody uses.
        assert TERMINAL_STAGE_SLOT in pipeline.PIPELINE_SLOTS
        stage = pipeline.PipelineStage(
            stage_id="done", label="Done", order=3,
            slot=TERMINAL_STAGE_SLOT, outcome="completed")
        assert stage.is_terminal is True
        for other in ("entry", "active", "suspended"):
            assert pipeline.PipelineStage(
                stage_id=other, label=other, order=0,
                slot=other).is_terminal is False


# ══════════════════════════════════════════════════════════════════════════
# 2. The Cypher twin agrees with the Python mirror, on every combination
# ══════════════════════════════════════════════════════════════════════════


@_needs_db
class TestTheCypherTwinReadsBothAxes:
    """The two surfaces are ONE rule: measured on a real node, not by reading."""

    @pytest.mark.parametrize("status", [None, "live", "superseded"])
    @pytest.mark.parametrize("outdated", [None, False, True])
    @pytest.mark.parametrize("is_closed", [None, False, True])
    @pytest.mark.parametrize("slot", [None, "active", TERMINAL_STAGE_SLOT,
                                      PADDED_TERMINAL_SLOT])
    def test_keep_filter_expression_and_mirror_agree(
            self, status, outdated, is_closed, slot):
        sdk = _fresh_sdk()
        try:
            g = sdk._get_proj().g
            oid = sdk._create_object(f"combo-{uuid.uuid4().hex[:8]}")["id"]
            g.query(
                "MATCH (n:Object {id:$id}) SET n.status = $st, "
                "n.outdated = $od, n.isClosed = $ic, n.pipelineSlot = $slot",
                params={"id": oid, "st": status, "od": outdated,
                        "ic": is_closed, "slot": slot})
            keep = bool(g.query(
                f"MATCH (n:Object {{id:$id}}) "
                f"RETURN CASE WHEN {_terminal_excluded('n.status')} "
                "THEN true ELSE false END",
                params={"id": oid}).result_set[0][0])
            ended = bool(g.query(
                f"MATCH (n:Object {{id:$id}}) "
                f"RETURN CASE WHEN {_terminal_expression('n.status')} "
                "THEN true ELSE false END",
                params={"id": oid}).result_set[0][0])
            mirror = is_terminal_status(
                status, bool(outdated), is_closed=is_closed, stage_slot=slot)
            assert keep is (not mirror), (
                f"keep-filter and mirror disagree on {status!r}/{outdated!r}/"
                f"{is_closed!r}/{slot!r}")
            # #7075's invariant, extended to the position axis: there is no
            # excluded middle where a node is "not terminal" to one surface and
            # "not live" to the other.
            assert ended is mirror, (
                f"the positive expression and the mirror disagree on {status!r}/"
                f"{outdated!r}/{is_closed!r}/{slot!r}")
        finally:
            sdk.close()


# ══════════════════════════════════════════════════════════════════════════
# 3. An object ended ONLY by isClosed is not current — on every surface
# ══════════════════════════════════════════════════════════════════════════


@_needs_db
class TestAClosedObjectIsNeverCurrent:
    def test_search_drops_it_and_the_live_resolver_refuses_it(self):
        sdk = _fresh_sdk()
        try:
            g = sdk._get_proj().g
            name = f"closed-only-deal-{uuid.uuid4().hex[:8]}"
            oid = sdk._create_object(name)["id"]
            assert oid in [r[0] for r in run_fts_query(
                g, name, entity_type="object")]
            assert resolve_entity_id_same_entity(g, "Object", name) == oid

            sdk.update_knowledge(oid, isClosed=True)

            status, outdated, closed, slot = _stored(g, "Object", oid)
            assert (status, bool(outdated), bool(closed), slot) == (
                None, False, True, None), (
                "the fixture must end the object on the POSITION axis ONLY")
            assert oid not in [r[0] for r in run_fts_query(
                g, name, entity_type="object")], (
                "a closed object is still served by the search surface")
            assert resolve_entity_id_same_entity(g, "Object", name) is None, (
                "the live resolver still hands out a closed object's id")
        finally:
            sdk.close()

    def test_the_by_id_read_still_returns_it(self):
        """§6's by-name arm: a caller who asks for a record gets it back.

        The filter is wrong when it DISAGREES WITH THE STATE, not when it
        differs from another filter — so the closed object must be gone from
        every "what counts now" read and still reachable by id, where the
        caller can render *why* it ended.
        """
        sdk = _fresh_sdk()
        try:
            name = f"closed-only-byid-{uuid.uuid4().hex[:8]}"
            oid = sdk._create_object(name)["id"]
            sdk.update_knowledge(oid, isClosed=True)
            got = sdk.get_entity(oid)
            assert got and got["id"] == oid
            assert got.get("isClosed") is True
        finally:
            sdk.close()

    def test_its_derived_caches_are_retired(self):
        sdk = _fresh_sdk()
        try:
            name = f"closed-only-target-{uuid.uuid4().hex[:8]}"
            oid = sdk._create_object(name)["id"]
            assert di._retirement(sdk.get_entity(oid)) is None, (
                "a live target must not be retired before the fixture closes it")
            sdk.update_knowledge(oid, isClosed=True)
            reason = di._retirement(sdk.get_entity(oid))
            assert reason and "position axis" in reason, reason
            # …and through the public verdict path the sweep actually uses.
            verdict = di.invalidation_for(sdk, {
                "id": f"j-{uuid.uuid4().hex[:8]}", "goalId": None,
                "indicatorId": None, "targetId": oid,
                "judgementState": "met"})
            assert verdict.invalidation is not None, (
                "a judgement on a closed target was reported healthy")
            assert verdict.invalidation.reason == "target-retired"
        finally:
            sdk.close()

    def test_a_terminal_pipeline_slot_ends_it_with_no_marker(self):
        """A terminal slot still ends an object whose marker was never set.

        `advance_stage` writes `isClosed` beside the slot, so this shape is the
        one a seeded/legacy graph (or the generic entity surface) produces: the
        slot is terminal, the durable marker is absent.
        """
        sdk = _fresh_sdk()
        try:
            g = sdk._get_proj().g
            name = f"slot-terminal-deal-{uuid.uuid4().hex[:8]}"
            oid = sdk._create_object(name)["id"]
            g.query(
                "MATCH (n:Object {id:$id}) SET n.pipelineStageId = 'stg_done', "
                "n.pipelineSlot = $slot, n.pipelineStageKey = 'core:deal'",
                params={"id": oid, "slot": TERMINAL_STAGE_SLOT})
            _status, _outdated, closed, slot = _stored(g, "Object", oid)
            assert slot == TERMINAL_STAGE_SLOT and closed is False, (
                "the fixture must end the object by SLOT alone, with no "
                "durable marker, or the assertion below could pass on "
                "isClosed")
            assert oid not in [r[0] for r in run_fts_query(
                g, name, entity_type="object")]
            assert resolve_entity_id_same_entity(g, "Object", name) is None
            assert di._retirement(sdk.get_entity(oid)) is not None
        finally:
            sdk.close()

    def test_a_slot_reclassification_does_not_resurrect_it_for_READERS(self):
        """The reader half of `test_pipeline_2792`'s pinned shapes.

        `pipeline.advance_stage` keys stickiness on the durable `isClosed`
        marker, not on the live declaration's slot, so a pack release that
        reclassifies the stage an object sits in cannot reopen it. The READERS
        must agree with that guard: an object closed while sitting in an
        `active` slot stays ended however the declaration is later rewritten.
        """
        sdk = _fresh_sdk()
        try:
            g = sdk._get_proj().g
            name = f"closed-active-slot-{uuid.uuid4().hex[:8]}"
            oid = sdk._create_object(name)["id"]
            g.query(
                "MATCH (n:Object {id:$id}) SET n.pipelineStageId = 'stg_won', "
                "n.pipelineSlot = 'active', n.pipelineStageKey = 'core:deal', "
                "n.isClosed = true", params={"id": oid})
            # the pack release: the stage it sits in becomes non-terminal, and
            # a re-resolve rewrites the stored slot
            g.query(
                "MATCH (n:Object {id:$id}) SET n.pipelineSlot = 'active'",
                params={"id": oid})
            assert oid not in [r[0] for r in run_fts_query(
                g, name, entity_type="object")]
            assert resolve_entity_id_same_entity(g, "Object", name) is None
            assert di._retirement(sdk.get_entity(oid)) is not None
        finally:
            sdk.close()

    def test_the_hosted_list_route_drops_it(self):
        """The public list route asks the shared predicate (#432/#689 arm)."""
        from tortoise import hosted_api

        sdk = _fresh_sdk()
        try:
            g = sdk._get_proj().g
            sfx = uuid.uuid4().hex[:8]
            live_id = sdk._create_point(
                "statement", f"list-live-{sfx}", status="live")["id"]
            closed_id = sdk._create_point(
                "statement", f"list-closed-{sfx}", status="live")["id"]
            superseded_id = sdk._create_point(
                "statement", f"list-sup-{sfx}", status="live")["id"]
            succ = sdk._create_point("statement", f"list-succ-{sfx}",
                                    status="live")["id"]
            sdk._supersede_point(superseded_id, succ)
            # list_points filters `n:Point`, so close a POINT to exercise the
            # route's own clause with the position axis (a Point carries no
            # pipeline; the marker is the generic-surface write).
            g.query("MATCH (n:Point {id:$id}) SET n.isClosed = true",
                    params={"id": closed_id})

            async def _patched_sdk(_org, **_kw):
                return sdk

            async def _inline(fn, **_kw):
                return fn()

            old_sdk, old_read = hosted_api._data_sdk_offloaded, hosted_api._read_offload
            hosted_api._data_sdk_offloaded = _patched_sdk
            hosted_api._read_offload = _inline
            try:
                rows = asyncio.run(hosted_api.list_points(
                    kind=None, tag=None, limit=100,
                    org={"legacy_full_access": True}))
            finally:
                hosted_api._data_sdk_offloaded = old_sdk
                hosted_api._read_offload = old_read
            served = {r["id"] for r in rows["points"]}
            assert live_id in served
            assert closed_id not in served, (
                "the public list route served an isClosed Point")
            assert superseded_id not in served, (
                "the public list route served a superseded Point")
        finally:
            sdk.close()

    @_needs_db
    @pytest.mark.parametrize("axis,props", [
        ("isClosed", {"isClosed": True}),
        ("terminal slot", {"pipelineSlot": TERMINAL_STAGE_SLOT}),
    ])
    def test_a_position_ended_entity_is_not_a_live_holder_or_merge_candidate(
            self, axis, props):
        from tortoise.entity_resolver import (
            find_live_holder,
            normalize_entity_name,
            resolve_entity_name,
            scan_entities,
        )

        sdk = _fresh_sdk()
        try:
            g = sdk._get_proj().g
            live_name = f"live-holder-{uuid.uuid4().hex[:10]}"
            ended_name = f"ended-holder-{uuid.uuid4().hex[:10]}"
            subject_name = f"ended-subject-{uuid.uuid4().hex[:10]}"
            live_id = sdk._create_object(live_name)["id"]
            ended_id = sdk._create_object(ended_name)["id"]
            subject_id = sdk.create_entity(
                "subject", name=subject_name)["node"]["id"]

            sdk._update_entity(ended_id, **props)
            sdk._update_entity(subject_id, **props)

            assert find_live_holder(
                g, "Object", normalize_entity_name(live_name)
            ) == [(live_id, "exact")]
            assert find_live_holder(
                g, "Object", normalize_entity_name(ended_name)
            ) == [], (f"a {axis}-ended Object is still a live holder")
            assert find_live_holder(
                g, "Subject", normalize_entity_name(subject_name)
            ) == [], (f"a {axis}-ended Subject is still a live holder")

            scanned = {e["id"] for e in scan_entities(g)}
            assert live_id in scanned
            assert ended_id not in scanned, (
                f"a {axis}-ended Object was offered as a merge candidate")
            assert subject_id not in scanned, (
                f"a {axis}-ended Subject was offered as a merge candidate")

            assert resolve_entity_name(
                g, "Object", live_name
            )["entity_id"] == live_id
            ended_res = resolve_entity_name(g, "Object", ended_name)
            assert ended_res["entity_id"] != ended_id, (
                f"a {axis}-ended Object still resolved as live")
            assert ended_id not in ended_res["candidates"], ended_res
            subject_res = resolve_entity_name(g, "Subject", subject_name)
            assert subject_res["entity_id"] != subject_id, (
                f"a {axis}-ended Subject still resolved as live")
            assert subject_id not in subject_res["candidates"], subject_res
        finally:
            sdk.close()


# ══════════════════════════════════════════════════════════════════════════
# 4. The consumers that used to answer currency themselves
# ══════════════════════════════════════════════════════════════════════════


@_needs_db
class TestTheEpEvidenceSet:
    """`sdk._hydrate_evidence` — a superseded claim's prior must not be loaded."""

    def test_a_superseded_claim_is_not_ep_evidence(self):
        sdk = _fresh_sdk()
        try:
            sfx = uuid.uuid4().hex[:8]
            claim = sdk._create_point("statement", f"ev-{sfx}",
                                     status="live")["id"]
            sdk._set_point_baseline(claim, 8.0, 2.0)
            succ = sdk._create_point("statement", f"ev-succ-{sfx}",
                                    status="live")["id"]
            sdk._evidence = {}
            sdk._hydrate_evidence()
            assert claim in sdk._evidence, (
                "the fixture must be hydrated BEFORE the supersede, or the "
                "assertion below could pass for the wrong reason")
            sdk._supersede_point(claim, succ)
            sdk._evidence = {}
            sdk._hydrate_evidence()
            assert claim not in sdk._evidence, (
                "a superseded claim's stored prior is still loaded as EP "
                "evidence")
        finally:
            sdk.close()

    def test_a_superseded_claim_stops_contributing_to_ep(self):
        """The operator boundary, measured on a real small graph.

        With the source LIVE, the operator consumes its (8, 2) prior and the
        target's posterior is INFORMED (asymmetric α/β, confidence != 0.5).
        Once the source is superseded the same run leaves a symmetric posterior
        at the neutral mean — the retired claim's operator contributes nothing.

        ⚠️ WHAT THIS PINS, AND WHAT IT DOES NOT. EP's factor assembly already
        drops terminal claims through ``live._live_only``, so this boundary held
        at HEAD too — measured before this change: 1.63906/1.03267 ->
        1.26272/1.26272 across the supersede. The arm #13034 had to fix is the
        EVIDENCE set (``_hydrate_evidence``), asserted separately above: the
        ghost's prior is no longer loaded at all. This test is the acceptance's
        second bullet stated as a measurement, not a claim that the posterior
        moved because of this diff.
        """
        sdk = _fresh_sdk()
        try:
            g = sdk._get_proj().g
            sfx = uuid.uuid4().hex[:8]
            source = sdk._create_point("statement", f"ep-src-{sfx}",
                                      status="live")["id"]
            sdk._set_point_baseline(source, 8.0, 2.0)
            target = sdk._create_point("statement", f"ep-tgt-{sfx}",
                                      status="live")["id"]
            op_id = sdk._create_operator(
                "IMPL", source, [target], direction="unidirectional")["id"]

            def _belief(pid):
                row = g.query(
                    "MATCH (n:Point {id:$id}) RETURN "
                    "coalesce(n.posterior_alpha, 0.0), "
                    "coalesce(n.posterior_beta, 0.0), n.confidence",
                    params={"id": pid}).result_set[0]
                return [float(x) if x is not None else None for x in row]

            sdk._compute_confidence(factors=[op_id], require_calibration=False)
            contributed = _belief(target)
            assert contributed[0] != contributed[1], (
                "the fixture never reached a state where the live operator "
                f"contributed (posterior {contributed})")
            assert contributed[2] != 0.5

            succ = sdk._create_point("statement", f"ep-succ-{sfx}",
                                    status="live")["id"]
            sdk._supersede_point(source, succ)
            sdk._compute_confidence(factors=[op_id], require_calibration=False)
            retired = _belief(target)
            # Under ONTOLOGY v3.47 (P5: Support Only Lifts), supersede_point
            # transfers the IMPL operator onto the live unbaselined successor
            # (universal 50% prior), which lifts target strictly less than the
            # retired (8, 2) source and matches an independent 50% supporter
            # control — proving the superseded source's prior no longer votes.
            ctrl_src = sdk._create_point("statement", f"ep-ctrl-src-{sfx}",
                                         status="live")["id"]
            ctrl_tgt = sdk._create_point("statement", f"ep-ctrl-tgt-{sfx}",
                                         status="live")["id"]
            ctrl_op = sdk._create_operator(
                "IMPL", ctrl_src, [ctrl_tgt], direction="unidirectional")["id"]
            sdk._compute_confidence(factors=[ctrl_op], require_calibration=False)
            ctrl = _belief(ctrl_tgt)
            assert retired[0] < contributed[0], (
                "the retired prior must stop pulling the target's posterior "
                f"up: with the live source {contributed}, retired {retired}")
            assert retired[2] < contributed[2], (
                "the retired prior must stop lifting the target's confidence: "
                f"with the live source {contributed}, retired {retired}")
            assert retired[2] == pytest.approx(ctrl[2], rel=1e-4), (
                "a superseded claim's prior still leaks past the neutral "
                f"successor control: retired={retired}, control={ctrl}")
        finally:
            sdk.close()


# ══════════════════════════════════════════════════════════════════════════
# 3b. #14796 — a record ended on the POSITION axis at every READER
# ══════════════════════════════════════════════════════════════════════════


@_needs_db
class TestAnEndedOnPositionRecordIsNotServedAsMeasured:
    """#14796 — the reader sites, on a record ended ONLY by the position axis.

    `why._assemble_ep_rows` and all three rankers' signal batches gate a stored
    posterior on `is_terminal_status` so a terminal record never serves it as a
    MEASUREMENT (#2490). Every one of those sites passed TWO of the four
    inputs — `(status, outdated)` — so a record ended on the POSITION axis
    (`isClosed`, or a stage in the resolved `terminal` slot) with its status
    still `live` took neither branch: `why` — the surface every agent read goes
    through — answered `ep_state: "measured"` at the full stored posterior, and
    so did the ranking rows.

    The assertions are on the CLASSIFICATION, both sides of one write, on the
    same claim: the value itself does not move (a #2490 ending freezes the
    decayed posterior, it does not delete it), so a test that only asserted
    "confidence changed" would pass for the wrong reason. `confidence_mean`
    stays at the stored 0.9 and only `has_ep` / `ep_state` move — `measured` ⇒
    `baseline`, the shared resolver's word for "a stored value EP did not
    measure".
    """

    #: The two position markers, written verbatim through the props door — the
    #: same two shapes `tests/test_13450_ep_position_axis_participation.py`
    #: parameterises for the EP input arm, plus the WORD-axis control that
    #: already worked, so a regression in either direction is visible.
    _ENDINGS: ClassVar[tuple[tuple[str, dict], ...]] = (
        ("isClosed", {"isClosed": True}),
        ("terminal slot", {"pipelineSlot": "terminal"}),
        ("word axis (control)", {"status": "deprecated"}),
    )

    @staticmethod
    def _measured_claim(sdk) -> str:
        """A live Point carrying a MEASURED pair — α=9, β=1 ⇒ mean 0.9."""
        sfx = uuid.uuid4().hex[:8]
        pid = sdk._create_point("statement", f"pos-{sfx}",
                               status="live")["id"]
        sdk._update_entity(pid, posterior_alpha=9.0, posterior_beta=1.0)
        return pid

    @staticmethod
    def _end(sdk, pid: str, props: dict) -> None:
        # ⛔ THROUGH THE SDK'S WRITE DOOR, NOT `proj.g.query`: the raw cypher these
        # fixtures used to write is exactly the untyped receiver `tools/sdk_privatise.py`
        # ratchets, and this file added two of them (#14801 review, finding 4).
        #
        # ⛔ AND THE CONTROL'S WORD IS `deprecated`, NOT `superseded` (#14801 review,
        # round 2, measured). `_update_entity` is the apply-first door (the one
        # `update_knowledge` relays into), and it calls
        # `_assert_supersession_names_a_successor` (ONTOLOGY §5), which REFUSES a bare
        # `status='superseded'` on a Point with no successor — measured through BOTH
        # doors, `ValueError: update_knowledge refused status='superseded' … with no
        # successor`. So the raw `SET n.status = 'superseded'` this fixture used to run
        # was writing a state the product refuses to create, and no SDK door can
        # reproduce it. `deprecated` is the terminal word that needs NO successor
        # (`live.TERMINAL_STATUS_VALUES` ∪ `LEGACY_NON_CURRENT_STATUS_VALUES`), so the
        # control keeps its subject — a terminal WORD alone, with neither position
        # marker, stops the record being served as measured — while the write is legal.
        # What is NOT identical to the raw statement: the word, and the journal record
        # the door writes. Both are stated rather than glossed.
        sdk._update_entity(pid, **props)

    @staticmethod
    def _surfaces(sdk, pid: str) -> dict:
        """Every reader that decides "is this a measurement?" for one claim.

        The same five `tests/test_11702_absent_belief_state.py` reads in
        `_assert_absent_everywhere`, reached through the SAME calls: the real
        queries, not a hand-built row — a hand-built row would pin this test to
        the column order it was written against and could pass while the live
        `RETURN` had stopped carrying the position columns.
        """
        from tortoise.ranking import (
            GapsRanker,
            GraphRanker,
            StateRanker,
            SubgraphExpander,
        )
        from tortoise.why import assemble_why_blocks

        proj = sdk._get_proj()
        node = next(n for n in SubgraphExpander(projection=proj).expand(
            [pid], depth=1)["nodes"] if n.get("id") == pid)
        return {
            "why": assemble_why_blocks(proj, [pid])[pid].get("ep") or {},
            "graph_ranking": GraphRanker(
                projection=proj)._fetch_signals([pid], "point")[pid],
            "recall_ranking": StateRanker(
                projection=proj)._fetch_point_signals([pid])[pid],
            "gaps_ranking": GapsRanker(
                projection=proj)._fetch_confidence_signals(
                    [pid], labels=["Point"])[pid],
            "subgraph_node": node,
        }

    @pytest.mark.parametrize("axis,props", _ENDINGS)
    def test_every_reader_stops_calling_it_measured(self, axis, props):
        sdk = _fresh_sdk()
        try:
            pid = self._measured_claim(sdk)
            before = self._surfaces(sdk, pid)
            # ⛔ THE FIXTURE MUST REACH `measured` FIRST. Without this the
            # assertions below could pass because nothing was ever believed —
            # the vacuity class this file's own comments keep naming.
            assert before["why"].get("has_ep") is True, before["why"]
            assert before["why"].get("ep_state") == "measured", before["why"]
            for surface in ("graph_ranking", "recall_ranking",
                            "gaps_ranking", "subgraph_node"):
                assert before[surface].get("ep_state") == "measured", (
                    f"{surface} did not reach `measured` before the ending: "
                    f"{before[surface]}")

            self._end(sdk, pid, props)
            after = self._surfaces(sdk, pid)

            # (a) `why` — the customer-visible one. `has_ep` false ⇒ no
            # measured posterior for an ended record.
            assert after["why"].get("has_ep") is False, (
                f"a record ended by {axis} is still served as MEASURED EP on "
                f"`why`: {after['why']}")
            assert after["why"].get("measured") is False, after["why"]
            assert after["why"].get("ep_state") == "baseline", after["why"]

            # (b) the ranking rows + the subgraph metadata. Collected, not
            # short-circuited: the failure must name EVERY surface still
            # calling it measured, not just the first one in the tuple.
            still_measured = sorted(
                surface for surface in ("graph_ranking", "recall_ranking",
                                        "gaps_ranking", "subgraph_node")
                if after[surface].get("ep_state") != "baseline")
            assert not still_measured, (
                f"a record ended by {axis} is still classified `measured` on "
                f"{still_measured}: "
                + repr({s: after[s] for s in still_measured}))
            for surface in ("recall_ranking", "gaps_ranking"):
                assert after[surface].get("has_ep") is False, after[surface]

            # (c) the VALUE does not move — an ending reclassifies, it does not
            # erase. This is what stops a green here from meaning "the read
            # broke": the same stored 0.9 is still reported, only no longer as
            # a measurement.
            assert after["why"].get("confidence_mean") == pytest.approx(0.9), (
                after["why"])
            assert after["recall_ranking"].get("confidence") == pytest.approx(
                0.9), after["recall_ranking"]
        finally:
            sdk.close()


class TestTheMcpTagArm:
    """`tortoise_query(tag=…)` used to carry its own `status != 'retracted'`."""

    _ROWS: ClassVar[list[dict]] = [
        {"id": "live", "status": "live"},
        {"id": "no-status", "status": None},
        {"id": "draft", "status": "draft"},
        {"id": "superseded", "status": "superseded"},
        {"id": "retracted", "status": "retracted"},
        {"id": "deprecated", "status": "deprecated"},
        {"id": "archived", "status": "archived"},
        {"id": "outdated-flag", "status": "live", "outdated": True},
        {"id": "closed", "status": "live", "isClosed": True},
        {"id": "terminal-stage", "status": "live",
         "pipelineSlot": TERMINAL_STAGE_SLOT},
        {"id": "active-stage", "status": "live", "pipelineSlot": "active"},
    ]

    @pytest.fixture()
    def tool(self, monkeypatch):
        from tortoise import mcp_server

        # ⛔ A REAL `TortoiseSDK`, not a double that mirrors the arm. Measured by the
        # gate review: while the double answered `search_knowledge` itself, reverting
        # `sdk.py`'s tag-arm predicate to `status != "retracted"` left this row GREEN —
        # a double that re-implements the code under test cannot detect a change in it,
        # which is the exact false-PASS this batch diagnoses one class over.
        from tortoise import sdk as sdk_mod
        from tortoise.mcp_auth import (
            _current_org_id,
            _current_org_limits,
            _transport_mode,
        )
        from tortoise.sdk import TortoiseSDK

        sdk = TortoiseSDK.__new__(TortoiseSDK)
        sdk._query_points_by_tag = (
            lambda tag, _record_reads=True: [dict(r) for r in TestTheMcpTagArm._ROWS])
        monkeypatch.setattr(sdk_mod, "_ledger_record", lambda *a, **k: None)
        monkeypatch.setattr(mcp_server, "_get_org_sdk", lambda: sdk)
        # Drive the tool body directly, without the HTTP middleware — the shape
        # `tests/test_12500_query_args_dropped.py` used before #11609 lane P12
        # deleted it (its cases now live in `tests/test_11609_p12_query_destination.py`).
        _transport_mode.set("http")
        _current_org_id.set(None)
        _current_org_limits.set(None)
        try:
            yield mcp_server
        finally:
            _transport_mode.set(None)
            _current_org_id.set(None)
            _current_org_limits.set(None)

    def test_the_tag_arm_excludes_every_ending(self, tool):
        # ⛔ #11609 lane P12: `tool.tortoise_query(tag=...)` was ARCHIVED; the tag arm
        # lives on the container now, and this is the arm its retired pointers name — so
        # this is where #13034's predicate has to hold.
        page = tool.tortoise_search_knowledge(mode="tag", tag="t")
        served = {r["id"] for r in page["results"]}
        assert served == {"live", "no-status", "draft", "active-stage"}, (
            f"the tag arm served ended rows as current: {sorted(served)}")

    def test_include_retracted_still_surfaces_everything(self, tool):
        page = tool.tortoise_search_knowledge(
            mode="tag", tag="t", include_retracted=True)
        assert {r["id"] for r in page["results"]} == {r["id"] for r in self._ROWS}


@_needs_db
class TestTheTopicNeighborhood:
    """`topic_summarization` seeded a live neighborhood from dead claims."""

    def test_a_superseded_claim_never_seeds_or_expands_a_neighborhood(self):
        from tortoise.topic_summarization import _retrieve_topic_neighborhood

        sdk = _fresh_sdk()
        try:
            g = sdk._get_proj().g
            sfx = uuid.uuid4().hex[:8]
            topic = f"topicneighborhood{sfx}"
            dead = sdk._create_point("statement", f"{topic} dead seed",
                                    status="live")["id"]
            succ = sdk._create_point("statement", f"{topic} successor",
                                    status="live")["id"]
            sdk._supersede_point(dead, succ)
            live_pt = sdk._create_point("statement", f"{topic} live seed",
                                       status="live")["id"]

            seeded, _meta, _seed_count = _retrieve_topic_neighborhood(g, topic)
            assert live_pt in seeded, (
                "the fixture must keep a live claim reachable, or the "
                "assertion below could pass because NOTHING was seeded")
            assert dead not in seeded, (
                "a superseded claim's content seeded a topic neighborhood")
        finally:
            sdk.close()


# ══════════════════════════════════════════════════════════════════════════
# 5. The census — no module outside live.py re-spells a terminal currency test
# ══════════════════════════════════════════════════════════════════════════


#: The consumers the issue names, plus the two modules whose hand-written
#: filters fed the same question (`sdk`'s recall pool, `consistency`'s carrier
#: gate). Scanned by AST, so COMMENTS and DOCSTRINGS cannot satisfy or defeat
#: this test — only real code and real query strings can.
_CENSUS_MODULES = (
    "tortoise/mcp_server.py",
    "tortoise/hosted_api.py",
    "tortoise/topic_summarization.py",
    "tortoise/sdk.py",
    "tortoise/derived_invalidation.py",
    "tortoise/consistency.py",
    # #13450: EP's operator-input participation test was the consumer that read
    # only two of the four conditions (`status in TERMINAL_EXCLUDED_STATUSES or
    # bool(outdated)`), so a position-axis-ended input still voted.
    # ⛔ What this row DOES and DOES NOT guard, stated because TWO earlier cuts of
    # this comment were FALSE about it (PR #14600's review, P2). The first said
    # the row meant "the same re-spelling cannot come back"; the second said the
    # row catches a future hand-written `status == "retracted"`-shaped test in
    # `ep.py`. The second was false at that head for the spelling a hand-written
    # test there actually reaches for: Batch 2's row is unpacked into LOCALS
    # (`ep.py` has no Python attribute `.status` — AST: zero
    # `ast.Attribute(attr='status')` nodes), and `_name()` returned "" for an
    # `ast.Name`, so a comparison against the local `status` was dropped by the
    # `"status" not in (left + right)` guard below and the row could not fire on
    # it — coverage advertised for the shape the issue's own loop produces.
    # MEASURED then (three spellings injected into `ep.py` one at a time,
    # detector run over each):
    # bare `status == "retracted"` 0 hits, `.get("status")` 1 hit,
    # `props.status` 1 hit — the row WAS live for the attribute spellings.
    # `_name()` now HAS the bare-`ast.Name` arm, so the local is seen alongside
    # the attribute/`.get()` spellings, and
    # `test_the_census_sees_the_bare_local_spelling` pins that the arm exists.
    # What it still does NOT catch: the detector keys on the operand's NAME, so
    # an operand it resolves to no name is invisible — an `ast.Subscript` such as
    # `op_input_status[op_id] == "retracted"`, or a bare `Name` other than
    # `status` — and so is an `ast.In` MEMBERSHIP against an IDENTIFIER
    # (`status in TERMINAL_EXCLUDED_STATUSES`), the spelling #13450 itself used
    # (MEASURED over a mutant restoring that arm: zero hits). The row is
    # therefore a second line of defence, not the pin on this defect: the
    # structural pin below is what trips a reversion.
    # ⛔ The membership arm (`ast.In` / `ast.NotIn`) IS now taught, and it was
    # measured before it shipped rather than assumed (#14796). The reason it was
    # withheld until now is recorded here because it was TRUE of the detector as
    # it stood: the arm keys on the operand's NAME, and every currency membership
    # the fleet actually writes is spelled `x in TERMINAL_EXCLUDED_STATUSES` —
    # whose COMPARATOR is an `ast.Name`, which `_name()` resolves to `""` unless
    # the name is the bare local `status`. So the arm adds ZERO hits at this head
    # across ALL of `tortoise/` (measured, both `ast.In` and `ast.NotIn`, over the
    # whole tree): it catches a membership against a LITERAL vocabulary tuple
    # (`status in ('retracted', 'superseded')`), which is how a future re-spelling
    # would most naturally be written.
    # ⛔ What it still does NOT catch, stated so the guard is not read as wider
    # than it is: `status in TERMINAL_EXCLUDED_STATUSES`, `status.lower() in …`,
    # and an `ast.Subscript` operand (`props["status"] == "retracted"`) are all
    # invisible. The SPELLING census is therefore the second line of defence; the
    # structural pin is the KEYWORD census below
    # (`TestEveryCurrencyCallHandsItBothAxes`), which fails closed on the shared
    # predicate itself and cannot be satisfied by a comment.
    "tortoise/ep.py",
    # #13034 phase 2: the entity scan/live-holder readers and the sense-making
    # decision guards answered currency from a status word alone; the entity
    # reconciliation reader already carries the fixed position predicate.
    "tortoise/entity_resolver.py",
    "tortoise/sense_making_routes.py",
    "tortoise/record_projection.py",
)

#: Every remaining hand-written comparison, with the reason it is NOT a
#: currency filter. Each entry is `(module, the literal it compares against)`.
#: ⛔ Adding a row is a decision: a currency filter belongs in `live.py`.
_DECLARED_EXCEPTIONS = {
    # The tombstone 404 arm: it asks "is this record a TOMBSTONE this route
    # refuses to name", not "is it current". Design §6's by-name row says a
    # caller who asks for a record gets it, so widening this to every terminal
    # word would change a documented REST contract (#432/#689) — a different
    # decision from #13034's.
    ("tortoise/hosted_api.py", "retracted"),
    # #1391/#689 recall leak guard: an OPT-IN path (`include_superseded`)
    # that already surfaces terminal rows on purpose re-filters the tombstone
    # out of its own pool. It is not serving a dead row as current — the caller
    # asked for the superseded ones.
    ("tortoise/sdk.py", "retracted"),
    # #5285 cycle-3: an AMBIGUITY gate on carrier counts (exactly one
    # still-live carrier is the only one a fold could claim), never a
    # target-existence or currency answer.
    ("tortoise/consistency.py", "superseded"),
}

_TERMINAL_WORD = "|".join(sorted(TERMINAL_EXCLUDED_STATUSES))
_CYPHER_FILTER = re.compile(
    rf"status\s*(?:<>|!=)\s*['\"](?:{_TERMINAL_WORD})['\"]"
    rf"|(?:NOT\s+)?(?:[A-Za-z_]\w*\.)?status\s+(?:NOT\s+)?IN\s*[\(\[]"
    rf"\s*['\"](?:{_TERMINAL_WORD})['\"]",
    re.I)
_PY_COMPARISON = re.compile(rf"^(?:{_TERMINAL_WORD})$", re.I)


def _docstring_nodes(tree: ast.AST) -> set[int]:
    out: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef,
                             ast.AsyncFunctionDef)):
            body = getattr(node, "body", [])
            if (body and isinstance(body[0], ast.Expr)
                    and isinstance(body[0].value, ast.Constant)
                    and isinstance(body[0].value.value, str)):
                out.add(id(body[0].value))
    return out


def _container_words(node) -> list[str]:
    """The string literals inside a membership CONTAINER (`a in (…, …)`).

    `_name` answers "" for an `ast.Tuple`/`List`/`Set`, so without this the
    membership arm could not see the spelling it was added for (measured — see
    the arm's own note). A container that names a vocabulary (`TERMINAL_EXCLUDED
    _STATUSES`) still resolves to nothing here, which is one of the limits the
    arm's comment states rather than hides.
    """
    if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        return [elt.value for elt in node.elts
                if isinstance(elt, ast.Constant) and isinstance(elt.value, str)]
    return []


def _currency_comparisons(path: str) -> list[str]:
    """Every hand-written terminal-status comparison that is real CODE."""
    tree = ast.parse(Path(path).read_text(encoding="utf-8"))
    docs = _docstring_nodes(tree)
    found: list[str] = []

    def _name(node) -> str:
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr == "get" and node.args
                and isinstance(node.args[0], ast.Constant)):
            return f".get({node.args[0].value!r})"
        if isinstance(node, ast.Attribute):
            return node.attr
        # #13450 (PR #14600 review, P2): the BARE LOCAL. Before this arm `_name`
        # returned "" for an `ast.Name`, so the `"status" not in (left + right)`
        # guard below dropped `status == "retracted"` — the spelling a module that
        # unpacks its rows into locals produces for those rows (other spellings
        # stay available in such a module: `.get("status")` was already covered,
        # and the `ast.Subscript` form named above is still not) — and the
        # `tortoise/ep.py` census row could not fire on the shape its own comment
        # named. MEASURED: adding it yields NO new hits across the seven
        # `_CENSUS_MODULES` at this head (every existing hit is one of the three
        # declared `.get('status')` exceptions), so it widens the census without
        # reddening a module this PR does not own.
        if isinstance(node, ast.Name) and node.id == "status":
            return "status"
        # #14796 (review round 8): the CONTAINER arm. A membership is written
        # against a literal collection — `status in ('retracted', 'superseded')`
        # — whose comparator is an `ast.Tuple` / `ast.Set` / `ast.List`, NEVER an
        # `ast.Constant`. Without this arm `_name` answered "" for exactly the
        # shape the `ast.In` branch below documents, so that arm measured ZERO
        # hits while its comment claimed the coverage: measured at 5fc92e3,
        # `status in ('retracted','superseded')` → no hit and `status ==
        # 'retracted'` → one. The element that would have been the right-hand
        # word is returned, so the report keeps naming the terminal word rather
        # than the container.
        if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
            for elt in node.elts:
                named = _name(elt)
                if named and _PY_COMPARISON.match(named):
                    return named
            return ""
        return ""

    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) \
                and id(node) not in docs:
            for m in _CYPHER_FILTER.finditer(node.value):
                found.append(f"{path}:{node.lineno}: {m.group(0)}")
        elif isinstance(node, ast.Compare):
            left = _name(node.left)
            for op, comp in zip(node.ops, node.comparators,
                                 strict=True):
                right = _name(comp)
                # #14796: membership too — a currency test written as
                # `status in ('retracted', 'superseded')` answers the same
                # question as `status == 'retracted'` and was invisible before.
                # ⛔ THE CONTAINER HAS TO BE RESOLVED, not just named: `_name`
                # of an `ast.Tuple` is `""`, so the first cut of this arm could
                # only ever fire on `x in 'retracted'` and MISSED the very shape
                # its comment named (measured: `status in ('retracted',
                # 'superseded')`, `status in TERMINAL_EXCLUDED_STATUSES` and
                # `status not in ('archived',)` all passed unseen). The container
                # is therefore also scanned for a vocabulary LITERAL, which is
                # what a hand-written re-spelling most naturally writes.
                if isinstance(op, (ast.In, ast.NotIn)):
                    if "status" not in (left + right):
                        continue
                    # ⛔ DEDUPED, order preserved: BOTH suppliers can name the
                    # same literal. `_name` learned a container arm in review
                    # round 8 (it returns the FIRST vocabulary word of the
                    # tuple), and `_container_words` was added beside it to name
                    # EVERY literal — so the naive concatenation emitted the
                    # first word twice (`status in ['retracted', 'retracted',
                    # 'superseded']`, measured on the rebase over `origin/main`).
                    # Keep both intents: the widest set, stated once.
                    words = list(dict.fromkeys(
                        w for w in [left, right, *_container_words(comp)]
                        if _PY_COMPARISON.match(w or "")))
                    if words:
                        found.append(f"{path}:{node.lineno}: "
                                     f"{left} in {words!r}")
                    continue
                if not isinstance(op, (ast.Eq, ast.NotEq)):
                    continue
                if "status" not in (left + right):
                    continue
                word = right if _PY_COMPARISON.match(right or "") else (
                    left if _PY_COMPARISON.match(left or "") else "")
                if word:
                    found.append(f"{path}:{node.lineno}: "
                                 f"{left} vs {word!r}")
    return found


class TestNoReaderRespellsThePredicate:
    def test_the_census_sees_the_bare_local_spelling(self, tmp_path):
        """Non-vacuity pin for `_name`'s bare-`ast.Name` arm (#14600 review, P2).

        The `tortoise/ep.py` row exists to catch a hand-written currency test in
        the module that unpacked its rows into LOCALS. That shape is invisible to
        `_currency_comparisons` unless `_name` resolves a bare `ast.Name` — the
        measured dead-weight this arm removed — so the arm is asserted on a
        scratch module rather than left to the census's own silence.
        """
        scratch = tmp_path / "scratch_currency_module.py"
        scratch.write_text(
            "def _decide(rows):\n"
            "    for status in rows:\n"
            "        if status == 'retracted':\n"
            "            return True\n"
            "    return False\n",
            encoding="utf-8",
        )
        hits = _currency_comparisons(str(scratch))
        assert any("status vs 'retracted'" in hit for hit in hits), hits

    def test_the_census_sees_a_cypher_in_spelling(self, tmp_path):
        """Non-vacuity pin for the Cypher `NOT n.status IN [...]` arm.

        The review/entity reads hand-spelled their terminal exclusion as an
        `IN` list, not `<> 'word'`; without this arm the census reported zero
        hits over the very spelling that regressed.
        """
        scratch = tmp_path / "scratch_cypher_in.py"
        scratch.write_text(
            'QUERY = (\n'
            '    "MATCH (n:Object) WHERE n.id IS NOT NULL "\n'
            '    "AND (n.status IS NULL OR NOT n.status IN "\n'
            '    "[\'superseded\',\'deprecated\',\'archived\',\'retracted\']) "\n'
            '    "RETURN n.id"\n'
            ')\n',
            encoding="utf-8",
        )
        hits = _currency_comparisons(str(scratch))
        assert any("NOT n.status IN ['superseded'" in hit for hit in hits), hits

    def test_the_census_sees_a_membership_against_a_literal_collection(
            self, tmp_path):
        """Non-vacuity pin for `_name`'s container arm (#14796, review round 8).

        The `ast.In`/`ast.NotIn` arm's own comment claims it catches
        `status in ('retracted', 'superseded')`. It did NOT: the comparator is an
        `ast.Tuple`, `_name` had no container arm, and the arm measured ZERO hits
        on exactly the spelling it advertised (measured at 5fc92e3). The arm is
        therefore asserted on a scratch module — a detector that advertises a
        coverage it does not have is the fail-open shape this class exists to
        prevent, and silence is indistinguishable from soundness.
        """
        scratch = tmp_path / "scratch_membership.py"
        scratch.write_text(
            "def _decide(status):\n"
            "    if status in ('retracted', 'superseded'):\n"
            "        return True\n"
            "    return False\n",
            encoding="utf-8",
        )
        hits = _currency_comparisons(str(scratch))
        assert any("status in ['retracted', 'superseded']" in hit
                   for hit in hits), hits

        scratch_set = tmp_path / "scratch_membership_set.py"
        scratch_set.write_text(
            "def _decide(status):\n"
            "    return status not in {'retracted', 'deprecated'}\n",
            encoding="utf-8",
        )
        set_hits = _currency_comparisons(str(scratch_set))
        # ⛔ The RENDER is the union of both suppliers, not `_name`'s first word
        # alone: `_container_words` names EVERY literal, which is the wider and
        # more useful report, so the assertion is on the words rather than on a
        # one-word format that no longer exists. What the round-8 pin is FOR —
        # the container spelling is SEEN at all — is unchanged, and now names
        # both terminal words instead of one.
        assert any(
            "status in ['retracted', 'deprecated']" in hit for hit in set_hits
        ), set_hits

    def test_the_hit_wire_carries_the_position_axis(self):
        """The PRODUCER half of the ask lane's D8 gate (#14796, round 8).

        `ask_lane._ask_d8_decoration_unavailable` reads `isClosed` /
        `pipelineSlot` off the HIT dict, and only
        `tests/test_2294_ask_degradation_gate.py` covered it — by BUILDING the
        dict itself, so the gate was green while no production hit carried the
        keys and the conversion was INERT (measured at 5fc92e3). This pins the
        wire: `to_dict()` emits both when the producing query projected them,
        normalising the marker the way every reader reads it, and emits NEITHER
        when it did not (the additive rule that keeps an unprojected hit
        byte-identical).
        """
        from tortoise.search_engine import SearchResult

        projected = SearchResult(
            id="pt_x", content="c", point_kind="Point",
            status="live", is_closed=1, pipeline_slot="terminal",
        ).to_dict()
        assert projected["isClosed"] is True, projected
        assert projected["pipelineSlot"] == "terminal", projected
        # ⛔ The integer must read as an ENDING, not as its identity: the Cypher
        # twin tests `coalesce(n.isClosed, false) <> false` and
        # `live.is_position_ended` reads the marker by `bool()`, so `isClosed=1`
        # is ended on both. A wire that shipped `1` as-is would let a consumer
        # that reads `is True` disagree with every other reader (the audit
        # defect of the same round).
        assert SearchResult(
            id="pt_y", content="c", point_kind="Point", is_closed=0,
        ).to_dict()["isClosed"] is False

        unprojected = SearchResult(
            id="pt_z", content="c", point_kind="Point", status="live",
        ).to_dict()
        assert "isClosed" not in unprojected, unprojected
        assert "pipelineSlot" not in unprojected, unprojected

    def test_no_module_outside_live_spells_a_terminal_currency_filter(self):
        offenders = []
        for module in _CENSUS_MODULES:
            for hit in _currency_comparisons(module):
                word = hit.rsplit("'", 2)[-2] if "'" in hit else hit
                if not any(module == m and word == w
                           for m, w in _DECLARED_EXCEPTIONS):
                    offenders.append(hit)
        assert not offenders, (
            "these hand-written terminal-status comparisons answer the "
            "currency question themselves instead of importing "
            "`live.is_terminal_status` / `live._terminal_excluded`:\n"
            + "\n".join(offenders))

    def test_the_predicate_is_what_the_converted_consumers_import(self):
        # The census above can only prove an ABSENCE; this proves the presence
        # of the shared answer at each converted site, so deleting a filter
        # outright (rather than converting it) reds here.
        expected = {
            "tortoise/mcp_server.py": "is_terminal_status",
            "tortoise/hosted_api.py": "_terminal_excluded",
            "tortoise/topic_summarization.py": "_terminal_excluded",
            "tortoise/sdk.py": "_terminal_excluded",
            "tortoise/derived_invalidation.py": "is_position_ended",
            # ⛔ `tortoise/ep.py` is deliberately NOT an entry here. The assertion below is a
            # plain substring test, and `ep.py` names `ending_axes` in its IMPORT (:32), in
            # `_input_status_label`'s DOCSTRING (:231/:235/:238) and in a COMMENT (:2295), so a
            # row here stays green over a mutant that deletes the CALL and restores the
            # two-column test — the #14600 P2 vacuity class, measured. Its real pin is the
            # comment-immune AST arm `test_13450_ep_position_axis_participation.py::
            # test_ep_imports_the_shared_answer_and_spells_no_filter`, which asserts an
            # `ast.Call` to `ending_axes` and no terminal-word vocabulary reference at all; a
            # substring row beside it would advertise coverage this test cannot give.
        }
        for module, symbol in expected.items():
            src = Path(module).read_text(encoding="utf-8")
            assert symbol in src, f"{module} no longer uses {symbol}"
            assert live.__name__ and symbol in dir(live)


# ══════════════════════════════════════════════════════════════════════════
# 5b. #13450 round 2 — the VOCABULARY-MEMBERSHIP census
# ══════════════════════════════════════════════════════════════════════════

#: The canonical terminal vocabularies. A membership against ONE of these is a
#: currency answer spelled inline — the shape every `sdk.py` row #13450 measured
#: actually used, and the shape `_currency_comparisons` could not see: its
#: comparator is an `ast.Name`, not a literal container, so the literal-container
#: arm (#14796) answers zero hits for it.
_VOCABULARY_NAMES = frozenset({
    "TERMINAL_EXCLUDED_STATUSES",
    "TERMINAL_STATUS_VALUES",
    "LEGACY_NON_CURRENT_STATUS_VALUES",
    "STALE_TERMINAL_STATUSES",
    "STATE_EXCLUDED_STATUS",
    "_INGEST_TERMINAL_STATUSES",
})

#: The modules this arm is applied to: every module the SPELLING census already
#: covers, minus ONE, and the exclusion is an OPEN residual rather than a
#: conversion about to land: `tortoise/derived_invalidation.py` still spells
#: three word-only memberships (`_retirement` :382, `invalidate` :956 / :1003) at
#: this head — MEASURED after #14796's PR #14801 merged (`git merge-base
#: --is-ancestor 9c18a0a475b7a origin/main` is true and that commit does not
#: convert them) — and #14796 is still OPEN. The file is that issue's, so this
#: lane does not red on it; the day it converts, delete `_MEMBERSHIP_STAGED`.
#: ⛔ An earlier cut of this comment said "still uncommitted", which was FALSE and
#: is the reason the exclusion is spelled as a residual here (review round 3).
#: Every module listed below reports ZERO undeclared memberships, and the five
#: besides `sdk.py` report zero outright — so coverage is the measured
#: population, not a claim.
#: ⛔ Deriving the tuple this way keeps a future `_CENSUS_MODULES` addition from
#: silently leaving a module out of BOTH censuses; the only exclusion is the
#: staged one, named here.
_MEMBERSHIP_STAGED = ("tortoise/derived_invalidation.py",)
_MEMBERSHIP_CENSUS_MODULES = tuple(
    module for module in _CENSUS_MODULES if module not in _MEMBERSHIP_STAGED)

#: Remaining word-only rows, one entry per CALLABLE (never per module, so a NEW
#: membership in an UNEXEMPTED callable reds), and the value is
#: ``(reason, expected_rows)``. ⛔ THE COUNT IS LOAD-BEARING: the filter below
#: skips EVERY row of a declared key, so the key alone cannot see a NEW
#: membership added inside an EXEMPTED callable — it would be silently accepted,
#: which is the fail-open direction this class exists to close. MEASURED before
#: the count (review round 6, P2): a second membership injected into
#: `_endpoint_is_terminal` (the documented reason speaks about ONE row) produced
#: ZERO offenders. The count reds on a rise (a new word-only row) and on a fall
#: (a conversion that left a stale count). Each reason has to be about the ROWs
#: the membership is given.
_MEMBERSHIP_EXCEPTIONS: dict[tuple[str, str], tuple[str, int]] = {
    ("tortoise/sdk.py", "_raise_update_point_status_error"): (
        "Not a currency answer: the row is already KNOWN dead (it came out of "
        "`first_terminal_row`), and what this membership decides is which "
        "REFUSAL SENTENCE the caller gets — #10183's AX rule 2 requires the "
        "route a caller can actually take, and the #432 sentence names a verb "
        "(`retract_point`) that itself refuses a flag-only row. The position "
        "axis cannot change that choice.",
        1,
    ),
    ("tortoise/sdk.py", "_endpoint_is_terminal"): (
        "DECIDED word-only by this lane, recorded on #13450 (round 2); the "
        "owner may overrule it there — with the primitive it predicts. "
        "Ingest Phase-1's prediction must equal `create_direct_edge`'s "
        "verdict; that door knowingly accepts a position-axis-ended endpoint "
        "because the position axis ends an ENTITY that keeps receiving "
        "evidence links, while EP already strips it at the read — see the "
        "site comment. Widening this half alone makes Phase 1 refuse bundles "
        "step 3 accepts.",
        1,
    ),
    ("tortoise/sdk.py", "TortoiseSDK._create_direct_edge"): (
        "DECIDED word-only by this lane, recorded on #13450 (round 2), the same "
        "decision the prediction "
        "above records: the word axis is a CLAIM's retirement vocabulary (the "
        "#2422 hazard), the position axis is an entity's workflow state, and "
        "widening this statement also decides which whole ingest bundles "
        "abort. Pinned per axis by "
        "`test_13450_ep_position_axis_participation.py`.",
        2,
    ),
    ("tortoise/sdk.py", "TortoiseSDK._check_endpoints"): (
        "Reads a WRITE's own declared vocabulary, never a stored record's "
        "currency: `declared`/`mint_status` are the status VALUES a bundle item "
        "asks to be minted with, and this arm records the mint-time terminal "
        "prediction. The POSITION axis is deliberately outside that prediction "
        "and that is a decision, not an oversight: an item CAN declare "
        "`isClosed`/`pipelineSlot` through the extra-props lane (the mint is "
        "born ended on the position axis, and `_create_point`'s born-terminal "
        "read honours it), but the only thing this prediction exists to prevent "
        "is a MID-WRITE abort of a rejected direct edge — and "
        "`create_direct_edge` knowingly accepts a position-ended endpoint, so "
        "no abort follows and predicting one would refuse bundles step 3 "
        "accepts.",
        2,
    ),
}


#: Comprehension nodes and the symtable block name CPython gives them WHEN it
#: gives them one. MEASURED on this repo's interpreter (3.12): PEP 709 inlines
#: list/set/dict comprehensions, so those have NO child block (their target is
#: then modelled by a SYNTHETIC shadowing scope), while a generator expression
#: is still a function and DOES get a `genexpr` block. The map is a PREFERENCE,
#: never an assumption: the walk uses the block when one exists and synthesises
#: a shadowing scope when it does not.
_COMPREHENSION_BLOCKS: dict[type, str] = {
    ast.ListComp: "listcomp",
    ast.SetComp: "setcomp",
    ast.DictComp: "dictcomp",
    ast.GeneratorExp: "genexpr",
}


class _Scope:
    """One lexical scope: its symtable block, its parent, and its bindings.

    ``synthetic`` marks a comprehension CPython INLINED (PEP 709): it has no
    block of its own, so it keeps the enclosing block for outward lookups and
    carries its own ``bindings`` for the names its targets shadow.
    """

    __slots__ = ("bindings", "block", "parent", "synthetic")

    def __init__(self, block: symtable.SymbolTable, parent: _Scope | None,
                 synthetic: bool = False) -> None:
        self.block = block
        self.parent = parent
        self.synthetic = synthetic
        self.bindings: dict[str, ast.AST] = {}

    def module(self) -> _Scope:
        scope = self
        while scope.parent is not None:
            scope = scope.parent
        return scope


def _vocabulary_marker(name: str) -> ast.AST:
    """A binding node that DENOTES the vocabulary itself.

    A plain ``from … import TERMINAL_EXCLUDED_STATUSES`` binds the name to the
    vocabulary, and it has to be RECORDED, because ``symtable`` marks the name
    local in every block that imports it: an unrecorded import resolves to "a
    local this resolver does not model" and reads as NOT the vocabulary
    everywhere except the MODULE block, where `_name_is_vocabulary`'s
    literal-spelling fallback happens to apply. Leaving it unrecorded therefore
    made every function-local plain import invisible — the lazy
    `from tortoise.search_engine import (…, TERMINAL_EXCLUDED_STATUSES)` at
    `tortoise/fallback_snapshot.py:820` (its membership is the row at `:838`) is
    a live one, and it answers currency from the WORD alone (review round 1 of
    this branch, P1; the pointer corrected in round 2).

    The value cannot be an `ast.Name` of the same spelling: that binding is
    self-referential, `_resolves_bound`'s cycle guard refuses it, and the
    population of the real tree collapses from 6 rows to 1 (MEASURED). It cannot
    be a shadow either — that is the same collapse. An `ast.Attribute` whose
    `attr` is a vocabulary name is the shape `_resolves_to_vocabulary` already
    answers True for whatever the receiver, so the marker needs no new arm.
    """
    return ast.Attribute(value=ast.Constant(value=None), attr=name,
                         ctx=ast.Load())


def _scope_tree(tree: ast.AST, source: str,
                filename: str) -> dict[int, _Scope]:
    """``id(ast scope node) -> _Scope``, AST in lockstep with ``symtable``.

    ⛔ WHY A SCOPE TREE AND NOT A QUALNAME-KEYED ALIAS SET (review cycle 3,
    issue 1 — this is the fix for it). Earlier cuts keyed bindings on the
    enclosing QUALNAME tuple and treated "not found in this scope" as "look
    outward", which models a scope as a DICT OF NAMES rather than as Python's
    binding rules. MEASURED on that cut (8 shapes, 6 wrong): a WALRUS alias
    (`status in (T := VOCAB)`) and an ``AugAssign`` accumulation
    (`T = set(); T |= VOCAB`) were never bound at all, while a PARAMETER
    (`def f(status, TERMS=None)`), a ``for`` target, a COMPREHENSION target and
    a CLASS-BODY name used from a method all counted as the module-level alias
    they merely shadow — four false blocks whose only escape is a register entry
    with a false reason, plus the two fail-opens.

    So the classification is the interpreter's own, not ours: `symtable` says
    whether a name is a PARAMETER, a binding of THIS block, ``global``,
    ``nonlocal``, or ``free``; this file only supplies the VALUE bound to a
    local name. Deriving it here instead of in the stdlib is what produced four
    rounds of shape-chasing.

    ⛔ AND THE WALK MUST MIRROR WHERE A CHILD IS EVALUATED, not merely where it
    appears in the tree (review round 1 of this fix, P1): a decorator, a default
    argument value, an annotation, a base class or a comprehension's FIRST
    iterable all run in the ENCLOSING scope, so they are visited with the
    enclosing scope. Visiting them with the new one mapped the scope node they
    contain onto a block that is not its own — MEASURED as a REGRESSION,
    `[T for T in sorted(items, key=lambda x: status in T)]` reporting nothing
    where the qualname-keyed cut reported the membership.

    RESIDUALS, stated rather than promised away:

    * POSITION-BLIND WITHIN A BLOCK — ``bindings`` keeps the LAST binding of a
      name in a block, so two assignments to one name in one scope resolve to
      the later one regardless of which line the membership sits on. ``global``
      is modelled as a binding of the MODULE scope (which is what it is at
      runtime), so a function that rebinds a module alias is seen.
    * PEP 709's INLINED COMPREHENSIONS have no block, so their target is
      modelled by a SYNTHETIC shadowing scope. MEASURED: the target is NOT a
      binding of the enclosing block there (`is_local()` is False), so a later
      read of that name is a global read and resolves to any outer alias — and
      the FIRST iterable is visited in the enclosing scope because it runs
      before the target binds.
    * A VALUE THIS FILE DOES NOT MODEL is "not the vocabulary": an accumulation
      through a method (`T = set(); T.update(VOCAB)`), a TUPLE `Assign` target
      (`TT, _x = VOCAB, 1` — recorded as a shadow, so the name is not the
      vocabulary either) and a value returned by an unmodelled call all read as
      NOT the alias. Chasing that family is what produced four rounds of
      shape-chasing, so it is stated instead.
    """
    root = symtable.symtable(source, filename, "exec")
    module = _Scope(root, None)
    scopes: dict[int, _Scope] = {id(tree): module}
    taken: dict[int, set[int]] = {}

    def _child_block(block: symtable.SymbolTable, node: ast.AST,
                     name: str) -> symtable.SymbolTable | None:
        """The child block this AST node opened, matched on NAME and LINE.

        Both halves are checked because a class and a function may share a name,
        and the line is where ``symtable`` puts the block (MEASURED: a function
        block's lineno is its ``def`` line). A miss is not an error — CPython
        inlines list/set/dict comprehensions — so the caller falls back.

        ⛔ (NAME, LINE) IS NOT UNIQUE, so the order alone cannot pair them. Two
        sibling genexprs on ONE line (`… for _x in (X for X in items)`) both
        report name `genexpr` and the SAME lineno, and ``symtable`` lists the
        FIRST ITERABLE's block FIRST while the AST walk reaches the OUTER node
        first — so each node took the OTHER's block. MEASURED on this tree: the
        swap happens at `tortoise/sdk.py:7301` and `:7315`, and a membership in
        the outer genexpr was then resolved against the inner block's target
        (review round 3, P3). The tie is broken by the node's OWN bound names:
        a genexpr block's identifiers include its targets.

        ⛔ AND A REFERENCE IS NOT A BINDING, so the comparison is against the
        candidate's LOCAL identifiers only. `get_identifiers()` also lists names
        the block merely READS: in
        `any(s in T for T in ((set() if T else set()) for x in other))` BOTH
        candidates list `T` (the inner block reads it, the outer block binds it),
        so the unfiltered set matched both, index order won again, and the outer
        node took the inner block — the outer `T` is then a `set()`, so that is a
        FALSE RED, a membership reported for a name the runtime rebound away from
        the vocabulary (review round 4, P3). Pinned in
        `test_a_REBOUND_alias_is_not_the_vocabulary`.
        """
        used = taken.setdefault(id(block), set())
        candidates = [
            (index, child)
            for index, child in enumerate(block.get_children())
            if index not in used
            and child.get_name() == name
            and child.get_lineno() == getattr(node, "lineno", None)
        ]
        if not candidates:
            return None
        if len(candidates) > 1:
            wanted = {target.id
                      for generator in getattr(node, "generators", ())
                      for target in ast.walk(generator.target)
                      if isinstance(target, ast.Name)}
            def _bound_here(child: symtable.SymbolTable) -> set[str]:
                """The names this block BINDS (not the ones it only reads)."""
                return {
                    ident for ident in child.get_identifiers()
                    if (symbol := child.lookup(ident)).is_local()
                    or symbol.is_parameter()
                }

            candidates.sort(key=lambda item: (
                0 if wanted and wanted <= _bound_here(item[1]) else 1,
                item[0]))
        index, child = candidates[0]
        used.add(index)
        return child

    def _record(target: ast.AST, value: ast.AST, scope: _Scope) -> None:
        if not isinstance(target, ast.Name):
            # A tuple/list target: its ELEMENTS are not paired with values here,
            # so each name is recorded as a shadow (a stated residual) rather
            # than left holding an earlier alias at module scope.
            _record_shadow(target, scope)
            return
        owner = scope
        try:
            symbol = owner.block.lookup(target.id)
        except KeyError:
            symbol = None
        if symbol is not None and owner.block.get_type() != "module":
            if symbol.is_global():
                # A `global`-declared binding IS a binding of the module scope:
                # the function writes the module's name, not a local one.
                # Recording it here is what makes
                # `global TERMS; TERMS = {'live'}` resolve.
                owner = module
            else:
                # ⛔ A `nonlocal`/`free` binding writes the ENCLOSING function's
                # name, and the read for such a name SKIPS this block outward,
                # so a value left here is never read: the stale binding in the
                # parent survives. MEASURED both directions before this climb
                # (review round 1 of this branch, P3) — `nonlocal TERMS;
                # TERMS = VOCAB` reported nothing though the runtime value IS the
                # vocabulary, and the mirror image reported a row for a name the
                # runtime had rebound away from it.
                while (owner.parent is not None and symbol is not None
                       and (symbol.is_free() or symbol.is_nonlocal())):
                    owner = owner.parent
                    try:
                        symbol = owner.block.lookup(target.id)
                    except KeyError:
                        symbol = None
        owner.bindings[target.id] = value

    def _record_shadow(target: ast.AST, scope: _Scope) -> None:
        """Record a binding whose VALUE this file does not model.

        A `for`/`with`/`except`/`import`/`def` name (or a tuple-unpacking target)
        shadows whatever the name meant outside, and none of those forms can bind
        the vocabulary — except a tuple `Assign`, whose ELEMENTS are not paired
        with values here (stated as a residual). Recording the shadow is what
        makes "last binding wins" true at MODULE scope too, where an earlier cut
        kept returning the stale alias (review round 1 of this fix, P2).
        """
        for name in ast.walk(target):
            if isinstance(name, ast.Name) and isinstance(name.ctx, ast.Store):
                # ⛔ STORE context ONLY. `ast.walk` over a target also yields the
                # LOAD names inside it — `SEEN[TERMINAL_EXCLUDED_STATUSES] = 3`
                # yields the subscript's index — and recording those shadowed the
                # vocabulary ITSELF, in the MODULE scope, so every other function
                # in the module stopped reporting. MEASURED (review round 5, P2):
                # that module went from one correct row to `[]`.
                _record(name, ast.Constant(value=None), scope)

    def _binding_scope(scope: _Scope) -> _Scope:
        """The scope a walrus target belongs to BEFORE `_record` climbs out of it.

        PEP 572 binds a walrus target in the CONTAINING scope, and there are two
        ways a comprehension is not it. ⛔ ONLY ONE OF THEM IS THIS FUNCTION'S
        (review of this branch, F1):

        * an INLINED comprehension (PEP 709) has NO block at all — `symtable`
          creates no child table for a list/set/dict comprehension (PEP 709's
          own "What's New" entry; MEASURED here: `decide.get_children()` is
          empty), so the walker mints a SYNTHETIC scope for it, whose `block` is
          the ENCLOSING one. This climb is LOAD-BEARING and only the inlined
          list/set/dict comprehension fixtures exercise it: MEASURED, reducing
          this function to `return scope` loses each of their rows (3 × 1 → 0);
        * a GENERATOR expression DOES have a block and reports the walrus target
          `free`/`nonlocal` — and `_record` already climbs on exactly that
          predicate, immediately after this function returns for every
          `NamedExpr` (`_child_block` found no block, so nothing else is in the
          way). A second, identical climb here was therefore DEAD CODE:
          MEASURED, deleting it changes NONE of the fixtures, while deleting
          `_record`'s reddens the genexpr row and both `nonlocal` shapes.
          Keeping the duplicate let a later cut delete either half with the
          suite still green — the mutant-that-reddens-no-row class
          (agent-infra#3442).

        One implementation of each climb, one thing to keep true.
        """
        while scope.parent is not None and scope.synthetic:
            scope = scope.parent
        return scope

    def _visit(node: ast.AST, scope: _Scope) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef,
                             ast.ClassDef)):
            # The NAME is bound in the enclosing scope, before the block exists.
            _record_shadow(ast.Name(id=node.name, ctx=ast.Store()), scope)
            block = _child_block(scope.block, node, node.name) or scope.block
            inner = _Scope(block, scope)
            scopes[id(node)] = inner
            # ⛔ Evaluated in the ENCLOSING scope, never in the body's: decorators,
            # base classes, keywords, defaults, annotations and `type_params`.
            enclosing: list[ast.AST] = [
                *node.decorator_list,
                *getattr(node, "type_params", ()),
            ]
            if isinstance(node, ast.ClassDef):
                enclosing.extend(node.bases)
                enclosing.extend(node.keywords)
            else:
                enclosing.append(node.args)
                if node.returns is not None:
                    enclosing.append(node.returns)
            for child in enclosing:
                _visit(child, scope)
            for child in node.body:
                _visit(child, inner)
            return
        if isinstance(node, ast.Lambda):
            block = _child_block(scope.block, node, "lambda") or scope.block
            inner = _Scope(block, scope)
            scopes[id(node)] = inner
            _visit(node.args, scope)   # defaults/annotations: enclosing scope
            _visit(node.body, inner)
            return
        if type(node) in _COMPREHENSION_BLOCKS:
            block = _child_block(scope.block, node,
                                 _COMPREHENSION_BLOCKS[type(node)])
            inner = _Scope(block or scope.block, scope,
                           synthetic=block is None)
            scopes[id(node)] = inner
            for generator in node.generators:
                for target in ast.walk(generator.target):
                    if isinstance(target, ast.Name):
                        # A comprehension target shadows whatever the name
                        # meant outside, and a target is never the vocabulary.
                        inner.bindings[target.id] = ast.Constant(value=None)
            # ⛔ The FIRST iterable is evaluated in the ENCLOSING scope, BEFORE
            # the target binds — a lambda there sees the outer name, not the
            # target. Visiting the whole subtree in `inner` made that a measured
            # REGRESSION (review round 1 of this fix, P1).
            inner_children: list[ast.AST] = []
            for index, generator in enumerate(node.generators):
                if index == 0:
                    _visit(generator.iter, scope)
                else:
                    inner_children.append(generator.iter)
                inner_children.append(generator.target)
                inner_children.extend(generator.ifs)
            if isinstance(node, ast.DictComp):
                inner_children.extend((node.key, node.value))
            else:
                inner_children.append(node.elt)
            for child in inner_children:
                _visit(child, inner)
            return
        if isinstance(node, ast.Assign):
            for target in node.targets:
                _record(target, node.value, scope)
        elif isinstance(node, ast.AnnAssign):
            if node.value is not None:
                _record(node.target, node.value, scope)
            else:
                _record_shadow(node.target, scope)
        elif isinstance(node, ast.AugAssign):
            # `T |= VOCAB` adds the vocabulary to whatever T already was, so the
            # recorded value is the union of the previous binding and this
            # operand. ⛔ EVERY OTHER operator REMOVES or keeps apart (`-=`, `&=`,
            # `^=`), so the result is not the vocabulary and no operand may be
            # consulted: recording the union for `-=` made an EMPTIED set read as
            # a membership (review round 1 of this fix, P2).
            previous = _binding_scope(scope).bindings.get(
                getattr(node.target, "id", ""))
            _record(
                node.target,
                ast.BinOp(
                    left=previous if previous is not None
                    else ast.Constant(value=None),
                    op=node.op,
                    right=node.value,
                ) if isinstance(node.op, ast.BitOr)
                else ast.Constant(value=None),
                scope,
            )
        elif isinstance(node, ast.NamedExpr):
            _record(node.target, node.value, _binding_scope(scope))
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name in _VOCABULARY_NAMES:
                    # ⛔ A plain `from … import TERMINAL_EXCLUDED_STATUSES` binds
                    # the vocabulary and MUST be recorded as such — see
                    # `_vocabulary_marker` for why neither a same-spelled Name nor
                    # a shadow works (both made the import hide itself) and why
                    # recording NOTHING is not the answer either (a function-local
                    # import then reported zero rows).
                    _record(ast.Name(id=alias.asname or alias.name,
                                     ctx=ast.Store()),
                            _vocabulary_marker(alias.name), scope)
                elif alias.name != "*":
                    _record_shadow(
                        ast.Name(id=alias.asname or alias.name,
                                 ctx=ast.Store()), scope)
        elif isinstance(node, (ast.For, ast.AsyncFor)):
            _record_shadow(node.target, scope)
        elif isinstance(node, (ast.With, ast.AsyncWith)):
            for item in node.items:
                if item.optional_vars is not None:
                    _record_shadow(item.optional_vars, scope)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                _record_shadow(
                    ast.Name(id=alias.asname or alias.name.split(".")[0],
                             ctx=ast.Store()), scope)
        elif isinstance(node, ast.ExceptHandler) and node.name:
            _record_shadow(ast.Name(id=node.name, ctx=ast.Store()), scope)
        elif isinstance(node, ast.TypeAlias):
            # PEP 695 `type TERMS = ...` binds a name the way `def` does.
            _record_shadow(node.name, scope)
        elif isinstance(node, (ast.MatchAs, ast.MatchStar)):
            # A CAPTURE pattern binds its name; unmodelled here at module scope the
            # earlier alias survived, which is a FALSE BLOCK — MEASURED (review
            # round 4, P2): `case TERMS:` then `status in TERMS` was reported.
            if node.name:
                _record_shadow(
                    ast.Name(id=node.name, ctx=ast.Store()), scope)
        elif isinstance(node, ast.MatchMapping) and node.rest:
            _record_shadow(ast.Name(id=node.rest, ctx=ast.Store()), scope)
        for child in ast.iter_child_nodes(node):
            _visit(child, scope)

    _visit(tree, module)
    return scopes


def _resolves_to_vocabulary(node: ast.AST, scope: _Scope,
                            scopes: dict[int, _Scope],
                            seen: tuple[int, ...] = ()) -> bool:
    """Does this expression denote one of the terminal vocabularies?

    Name resolution follows the interpreter's own binding rules via
    `_scope_tree`: a PARAMETER bounds the name and stops the walk (it is never
    the vocabulary, whatever an outer scope calls it), a ``for``/``with``/
    comprehension target is a local with no recorded value and so is not the
    vocabulary either, a class body is NOT visible from a method that follows it
    (Python's own rule — the walk skips class blocks when they are not the
    starting scope), ``global`` jumps to the module block and ``free`` /
    ``nonlocal`` continue outward to the enclosing function.

    ⛔ EVERY DERIVED SHAPE COUNTS, because each one is a ONE-LINE way round the
    census and two of them are shapes this codebase already spells:
    a `BinOp` / `Starred` / container (`EXCLUDED = VOCAB - {'archived'}`,
    `{*VOCAB}`, `[OTHER, VOCAB]`), a comprehension's ELEMENTS *and* its
    ITERABLES (the `DictComp` iterable was the arm a round-6 cut missed), and a
    METHOD-CALL derivation (`dict.fromkeys(VOCAB)`, `VOCAB.union({'x'})`) —
    whose receiver and arguments are both checked, so `mod.foo(VOCAB)`
    over-reports rather than failing open. ⛔ A `Call` through a BARE NAME
    (`T = _norm(VOCAB)`) is NOT followed UNLESS it is one of the CONTAINER
    WRAPPERS the `Call` arm below whitelists (`set`/`frozenset`/`sorted`/
    `list`/`tuple`), whose first argument IS followed — otherwise it is
    `_scope_tree`'s stated "unmodelled value" residual and reads as not the
    vocabulary. ⛔ Both halves are load-bearing: an earlier cut claimed the
    over-report held for EVERY call (false for bare names), and the cut that
    replaced it claimed bare names are NEVER followed (false for the five
    wrappers) — review rounds 3 and 4, P2. `seen` bounds a self-referential
    binding.
    """
    if isinstance(node, ast.Name):
        return _name_is_vocabulary(node.id, scope, scopes, seen)
    if isinstance(node, ast.Attribute):
        return (node.attr in _VOCABULARY_NAMES
                or _resolves_to_vocabulary(node.value, scope, scopes, seen))
    if isinstance(node, ast.Call):
        if (isinstance(node.func, ast.Name)
                and node.func.id in ("set", "frozenset", "sorted", "list",
                                     "tuple")
                and node.args):
            return _resolves_to_vocabulary(node.args[0], scope, scopes, seen)
        if isinstance(node.func, ast.Attribute):
            return (
                _resolves_to_vocabulary(node.func.value, scope, scopes, seen)
                or any(_resolves_to_vocabulary(arg, scope, scopes, seen)
                       for arg in node.args))
        return False
    if isinstance(node, ast.NamedExpr):
        # `status in (T := VOCAB)` compares against the WALRUS VALUE; the name is
        # bound by `_scope_tree`, so a later `status in T` resolves to it too.
        return _resolves_to_vocabulary(node.value, scope, scopes, seen)
    if isinstance(node, ast.BinOp):
        return (_resolves_to_vocabulary(node.left, scope, scopes, seen)
                or _resolves_to_vocabulary(node.right, scope, scopes, seen))
    if isinstance(node, ast.BoolOp):
        return any(_resolves_to_vocabulary(value, scope, scopes, seen)
                   for value in node.values)
    if isinstance(node, ast.IfExp):
        return (_resolves_to_vocabulary(node.body, scope, scopes, seen)
                or _resolves_to_vocabulary(node.orelse, scope, scopes, seen))
    if isinstance(node, ast.Starred):
        return _resolves_to_vocabulary(node.value, scope, scopes, seen)
    if isinstance(node, ast.Dict):
        # `{**dict.fromkeys(VOCAB)}` puts the vocabulary in the VALUES, and a
        # plain dict literal puts a key against it — check both (over-report).
        return any(_resolves_to_vocabulary(candidate, scope, scopes, seen)
                   for candidate in (*[k for k in node.keys if k is not None],
                                     *node.values))
    if isinstance(node, (ast.Set, ast.Tuple, ast.List)):
        return any(_resolves_to_vocabulary(elt, scope, scopes, seen)
                   for elt in node.elts)
    if isinstance(node, (ast.ListComp, ast.SetComp, ast.GeneratorExp)):
        inner = scopes.get(id(node), scope)
        return any(_resolves_to_vocabulary(candidate, inner, scopes, seen)
                   for candidate in (node.elt,
                                     *(g.iter for g in node.generators)))
    if isinstance(node, ast.DictComp):
        inner = scopes.get(id(node), scope)
        return any(_resolves_to_vocabulary(candidate, inner, scopes, seen)
                   for candidate in (node.key, node.value,
                                     *(g.iter for g in node.generators)))
    return False


def _name_is_vocabulary(name: str, scope: _Scope,
                        scopes: dict[int, _Scope],
                        seen: tuple[int, ...]) -> bool:
    """Is this NAME bound to a terminal vocabulary in this lexical position?

    Walks outward exactly as Python resolves a name, with the shadowing rules
    above; a name bound locally to something this resolver cannot see is NOT the
    vocabulary (never "assume alias" — that direction filled the register with
    rows nobody could justify).

    ⛔ THE LITERAL SPELLING IS THE FALLBACK, NOT THE FIRST TEST (review round 2
    of this fix, P2). Returning True on `name in _VOCABULARY_NAMES` before any
    lookup made a PARAMETER or a local merely NAMED like the vocabulary count as
    the vocabulary — MEASURED: `def decide(status, TERMINAL_EXCLUDED_STATUSES):
    return status in TERMINAL_EXCLUDED_STATUSES` reported a membership, which
    contradicts this file's own rule that a parameter is never the vocabulary and
    is a false block with no honest escape. So the walk answers first, and the
    spelling only decides when the name is bound NOWHERE (`_resolves_name`
    returns None). ⛔ NOT the ordinary `from … import TERMINAL_EXCLUDED_STATUSES`
    case (review of this branch, F3): a plain import RECORDS that binding
    (`_vocabulary_marker`), and an import left unrecorded in a local block was
    the fail-open this branch had to fix. The live route is a STAR import
    (`from … import *`), for which `_scope_tree` records nothing — there is no
    alias to bind and no local shadow to record — so the name is bound in no
    block at all. MEASURED: `_resolves_name` answering False instead of None
    collapses that row from 1 to 0 and moves nothing else, so the fixture in
    `test_the_census_sees_a_vocabulary_membership` is what keeps this fallback
    from being deleted with the suite green.

    ⛔ CONSEQUENCE, stated rather than left to be discovered later: a module that
    DEFINES the vocabulary (`tortoise/live.py:114` binds
    `TERMINAL_EXCLUDED_STATUSES` to a derived `frozenset` —
    `TERMINAL_STATUS_VALUES | LEGACY_NON_CURRENT_STATUS_VALUES`) binds the name to
    something
    that is not itself the vocabulary, so resolve-first answers False and that
    module's own word-axis reads are NOT reported — MEASURED:
    `live.ending_axes` :229 and `live.terminal_row_marker` :718, two rows a
    spelling-first cut reported. That is why `live.py` is not in
    `_MEMBERSHIP_CENSUS_MODULES`; adding it later would report 0 rows for those
    two sites (which is the right answer inside the module that DEFINES the word
    axis and exists to compose it), not the two a spelling-first cut demanded.
    """
    resolved = _resolves_name(name, scope, scopes, seen)
    if resolved is not None:
        return resolved
    return name in _VOCABULARY_NAMES


def _resolves_name(name: str, scope: _Scope,
                   scopes: dict[int, _Scope],
                   seen: tuple[int, ...]) -> bool | None:
    """True/False for a bound name; None when it is bound in NO enclosing scope.

    The three-way answer is what lets `_name_is_vocabulary` distinguish "bound to
    something that is not the vocabulary" (False — the shadow wins) from "not
    bound here at all" (None), where the literal spelling of the vocabulary is
    the correct answer.
    """
    module = scope.module()
    current: _Scope | None = scope
    while current is not None:
        if current.synthetic:
            bound = current.bindings.get(name)
            if bound is not None:
                return _resolves_bound(bound, current, scopes, seen)
            current = current.parent
            continue
        block = current.block
        if block.get_type() == "class" and current is not scope:
            # Python's rule: a class body is a namespace for its own body only,
            # never a closure for the methods defined inside it.
            current = current.parent
            continue
        try:
            symbol = block.lookup(name)
        except KeyError:
            current = current.parent
            continue
        if symbol.is_parameter():
            return False
        if symbol.is_nonlocal():
            current = current.parent
            continue
        if block.get_type() == "module":
            bound = current.bindings.get(name)
            if bound is None:
                return None
            return _resolves_bound(bound, current, scopes, seen)
        if symbol.is_global():
            bound = module.bindings.get(name)
            if bound is None:
                return None
            return _resolves_bound(bound, module, scopes, seen)
        if symbol.is_free():
            current = current.parent
            continue
        # A binding of THIS block: its value if we recorded one, else a local
        # this resolver does not model (`for`/`with`/`except` target, a nested
        # `def`/`class` name, a `del`) — which is not the vocabulary.
        bound = current.bindings.get(name)
        if bound is None:
            return False
        return _resolves_bound(bound, current, scopes, seen)
    return None


def _resolves_bound(bound: ast.AST | None, scope: _Scope,
                    scopes: dict[int, _Scope],
                    seen: tuple[int, ...]) -> bool:
    """Resolve the value a name is bound to, with a cycle guard."""
    if bound is None or id(bound) in seen:
        return False
    return _resolves_to_vocabulary(bound, scope, scopes,
                                   (*seen, id(bound)))


def _vocabulary_memberships(path: str) -> list[tuple[str, int, str]]:
    """``(enclosing qualname, lineno, statement)`` per direct vocabulary membership.

    A `status in TERMINAL_EXCLUDED_STATUSES` (or `not in`, or against an alias,
    or wrapped in `set(...)`) is a currency answer spelled inline. A call that
    PASSES the vocabulary as an argument (`_is_lifecycle_word(status, VOCAB)`)
    is deliberately not this shape — and ⛔ NO census in this repo grades that
    family: the keyword census' `_PREDICATE_NAMES` holds that ONE predicate in
    both spellings (`is_terminal_status`, `_is_terminal_status`), so
    `_is_lifecycle_word` and `ending_axes` itself are unwatched. Its live
    instances include `sdk.py:6770` (inside `_refuse_inconsistent_goal_ending`,
    after the nested `_status_restated_by_an_echo` helper) and
    `indexer/github_indexer.py:372`, left unconverted deliberately (#13450
    residual); an earlier cut of this docstring routed them to the keyword
    census, which was FALSE.

    ⛔ WHAT NO CENSUS HERE CAN SEE, stated where the PR body points for it: a
    terminal vocabulary bound through a CYPHER QUERY PARAMETER
    (`WHERE NOT coalesce(n.status,'live') IN $terminal`, with
    `params={"terminal": sorted(TERMINAL_EXCLUDED_STATUSES)}`). The statement is a
    string and the binding is a dict entry, so neither the AST walk nor the
    `rg` deck resolves it — two such sites existed in `sdk.py` and BOTH were
    converted to the shared predicate by #13450 (the `ep_dirty` persist WHERE and
    its `_hydrate_dirty_roots` read), so the shape is gone from `sdk.py` — and it
    SURVIVES outside the censused modules: `tortoise/goal_judgement.py:1352`
    (`live_judgements` / `latest_judgement`) still binds the vocabulary through a
    `$terminal` query parameter and reads no position axis. That file belongs to
    #14796, so this is an OPEN residual of this census, not a closed one — an
    earlier cut of this paragraph called the shape "only a residual rather than a
    live gap", which was false at that head (review round 3, P2). The
    `_hydrate_dirty_roots` half is pinned
    behaviourally in `test_13450_ep_position_axis_participation.py`
    (`test_a_position_ended_dirty_row_is_not_hydrated`) precisely because this
    census is blind to it.

    Scope is not guessed: `_scope_tree` classifies every comparator `Name`
    through the interpreter's own `symtable`, so a parameter, a `for`/`with`
    target, a comprehension target, a class-body name used from a method, or a
    `global` rebind each resolve the way Python resolves them — see that
    function's docstring for the three measured residuals.
    """
    source = Path(path).read_text(encoding="utf-8")
    tree = ast.parse(source)
    scopes = _scope_tree(tree, source, path)
    found: list[tuple[str, int, str]] = []
    stack: list[str] = []

    def _visit(node: ast.AST, scope: _Scope) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef,
                             ast.ClassDef)):
            stack.append(node.name)
            inner = scopes[id(node)]
            # ⛔ Evaluated in the ENCLOSING scope, never in the body's — the same
            # rule `_scope_tree` applies, and this arm must mirror it or the two
            # disagree: MEASURED, a Compare in a decorator / default / annotation
            # / base class was resolved against the def's own bindings and lost
            # (review round 2 of this fix, P2).
            enclosing: list[ast.AST] = [
                *node.decorator_list,
                *getattr(node, "type_params", ()),
            ]
            if isinstance(node, ast.ClassDef):
                enclosing.extend(node.bases)
                enclosing.extend(node.keywords)
            else:
                enclosing.append(node.args)
                if node.returns is not None:
                    enclosing.append(node.returns)
            for child in enclosing:
                _visit(child, scope)
            for child in node.body:
                _visit(child, inner)
            stack.pop()
            return
        if isinstance(node, ast.Lambda):
            # ⛔ A lambda IS a scope `_scope_tree` builds (`scopes[id(node)]`),
            # and the grader must enter it or every binding inside one is looked
            # up in the block outside — MEASURED both ways before this arm: a
            # walrus in a lambda body was missed, and a lambda PARAMETER was
            # reported as the module alias it shadows (review round 1, P1). A
            # lambda has no name, so the qualname stack is unchanged.
            inner = scopes[id(node)]
            _visit(node.args, scope)
            _visit(node.body, inner)
            return
        if type(node) in _COMPREHENSION_BLOCKS:
            # ⛔ `ast.iter_child_nodes` over a comprehension yields the elt and the
            # `ast.comprehension` nodes — NEVER the `iter` expression, so testing
            # `child is node.generators[0].iter` is dead code that silently lost
            # every Compare in a first iterable (MEASURED, review round 2, P1).
            # Mirror `_scope_tree`'s generator loop instead.
            inner = scopes.get(id(node), scope)
            for index, generator in enumerate(node.generators):
                _visit(generator.iter, scope if index == 0 else inner)
                _visit(generator.target, inner)
                for condition in generator.ifs:
                    _visit(condition, inner)
            if isinstance(node, ast.DictComp):
                _visit(node.key, inner)
                _visit(node.value, inner)
            else:
                _visit(node.elt, inner)
            return
        if isinstance(node, ast.Compare):
            for op, comp in zip(node.ops, node.comparators, strict=True):
                if isinstance(op, (ast.In, ast.NotIn)) \
                        and _resolves_to_vocabulary(comp, scope, scopes):
                    found.append((".".join(stack), node.lineno,
                                  ast.unparse(node)))
        for child in ast.iter_child_nodes(node):
            _visit(child, scope)

    _visit(tree, scopes[id(tree)])
    return found


class TestNoModuleSpellsAVocabularyMembership:
    """FAIL CLOSED: a direct vocabulary membership converts or is declared.

    #13450 measured ten of these in `tortoise/sdk.py`, every one a currency
    answer reading the lifecycle WORD alone — the class the issue exists for.
    They were invisible to every census in this file, which is why the issue's
    fix could regress one call site at a time without a single test noticing.
    """

    def test_no_undeclared_vocabulary_membership_remains(self):
        offenders: list[str] = []
        for module in _MEMBERSHIP_CENSUS_MODULES:
            for qualname, lineno, statement in _vocabulary_memberships(module):
                if (module, qualname) in _MEMBERSHIP_EXCEPTIONS:
                    continue
                offenders.append(f"{module}:{lineno} ({qualname}) {statement}")
        assert not offenders, (
            "these memberships answer the currency question from the terminal "
            "VOCABULARY directly, so a record ended on the POSITION axis "
            "(`isClosed`, or a stage in the `terminal` slot) reads as current. "
            "Convert it to `live.ending_axes` / `is_terminal_status` (fetch "
            "`isClosed`/`pipelineSlot` in the SAME query that already reads "
            "`status`), or register the enclosing callable in "
            "`_MEMBERSHIP_EXCEPTIONS` with the reason about THAT row:\n"
            + "\n".join(offenders))

    def test_the_register_is_per_callable_and_carries_a_reason(self):
        """The anti-fail-open half: a module-wide key or a bare token is refused.

        An entry keyed on `(module, "")` would exempt a whole module — the shape
        #13450's note rejects — and a one-word reason is how a register becomes
        a list of excuses nobody can audit. The row count must be a POSITIVE
        declaration, never a wildcard.
        """
        for (module, qualname), (reason, expected_rows) in \
                _MEMBERSHIP_EXCEPTIONS.items():
            assert module.startswith("tortoise/") and module.endswith(".py"), (
                f"exception key is not a module path: {module!r}")
            assert qualname, (
                f"{module} carries a MODULE-LEVEL exemption — the register must "
                "name the callable whose row cannot read the position axis")
            assert len(reason.split()) >= 15, (
                f"the exception for {module}::{qualname} is not a reason; a "
                "bare token here is how an exemption list becomes fail-open")
            assert isinstance(expected_rows, int) and expected_rows >= 1, (
                f"{module}::{qualname} declares {expected_rows!r} rows — the "
                "register must name HOW MANY memberships it exempts, because "
                "the filter skips all of them")

    def test_an_added_membership_in_an_EXEMPTED_callable_REDS(self):
        """The fail-open hole the `(module, qualname)` key alone leaves.

        The census' filter skips EVERY row of a declared callable, so a NEW
        word-only membership added inside one is accepted silently — the
        register's stated guarantee (“a NEW membership in an exempted callable
        still reds”) was the exact inverse of what the code did, and the
        documented reasons each speak about a specific row count. MEASURED
        before this arm (review round 6, P2): injecting a second membership into
        `_endpoint_is_terminal` produced ZERO offenders.
        """
        observed: dict[tuple[str, str], int] = {}
        for module in _MEMBERSHIP_CENSUS_MODULES:
            for qualname, _lineno, _statement in _vocabulary_memberships(module):
                observed[(module, qualname)] = observed.get(
                    (module, qualname), 0) + 1
        drift = [
            f"{module}::{qualname} declares {expected} row(s), the tree has "
            f"{observed.get((module, qualname), 0)}"
            for (module, qualname), (_reason, expected) in \
            _MEMBERSHIP_EXCEPTIONS.items()
            if observed.get((module, qualname), 0) != expected
        ]
        assert not drift, (
            "an exemption no longer covers exactly what it declares — either a "
            "new membership was added to an exempted callable (convert it, or "
            "re-state the reason AND its count, because the reason is about "
            "THAT row), or a conversion removed a row and left a stale count. "
            "Both directions red on purpose:\n" + "\n".join(drift))

    def test_the_census_sees_a_vocabulary_membership(self, tmp_path):
        """Non-vacuity: the arm's own truth table, on scratch modules.

        Without this, a refactor that stopped resolving `ast.Compare` nodes would
        leave the test above green over a tree of word-only memberships — silence
        reading as soundness, the shape this class exists to prevent.
        """
        scratch = tmp_path / "scratch_membership_vocab.py"
        scratch.write_text(
            "from tortoise.live import TERMINAL_EXCLUDED_STATUSES\n"
            "\n"
            "def decide(status):\n"
            "    return status in TERMINAL_EXCLUDED_STATUSES\n",
            encoding="utf-8",
        )
        hits = _vocabulary_memberships(str(scratch))
        assert [h[2] for h in hits] == ["status in TERMINAL_EXCLUDED_STATUSES"], hits
        assert hits[0][0] == "decide", (
            f"the enclosing qualname is what the register keys on: {hits}")

        aliased = tmp_path / "scratch_membership_alias.py"
        aliased.write_text(
            "from tortoise.live import TERMINAL_EXCLUDED_STATUSES\n"
            "STALE = set(TERMINAL_EXCLUDED_STATUSES)\n"
            "\n"
            "def decide(status):\n"
            "    return status not in STALE\n",
            encoding="utf-8",
        )
        assert [h[2] for h in _vocabulary_memberships(str(aliased))] == [
            "status not in STALE"], (
            "a one-line local alias defeated the census — the arm must follow "
            "the assignment, because `sdk.py` spells two of its rows that way")

        # ⛔ And the alias written with a DERIVED shape, which is the spelling
        # `sdk.py` already uses for a real constant (`STATE_EXCLUDED_STATUS =`
        # `TERMINAL_EXCLUDED_STATUSES - {...}`). An alias resolver without the
        # `BinOp`/`Starred` arms left these two returning [] — a one-line defeat
        # of a census that advertises fail-closed (review round 2, P2).
        for assignment in (
            "EXCLUDED = TERMINAL_EXCLUDED_STATUSES - {'archived'}",
            "EXCLUDED = {*TERMINAL_EXCLUDED_STATUSES}",
        ):
            derived = tmp_path / f"scratch_alias_{abs(hash(assignment))}.py"
            derived.write_text(
                "from tortoise.live import TERMINAL_EXCLUDED_STATUSES\n"
                f"{assignment}\n"
                "\n"
                "def decide(status):\n"
                "    return status in EXCLUDED\n",
                encoding="utf-8",
            )
            assert _vocabulary_memberships(str(derived)), (
                f"a derived alias ({assignment!r}) defeated the census")

        # ⛔ And the same wrappers used DIRECTLY as the comparator, on the ONE
        # resolver (the two whitelists this test used to name — a `_resolve` for
        # assignments and a `_comparator` for the compare — are now a single
        # scope-aware function, because two implementations that had to agree
        # were each a way round the other; review round 3, P2).
        for wrapper in ("set", "frozenset", "sorted", "list", "tuple"):
            direct = tmp_path / f"scratch_direct_{wrapper}.py"
            direct.write_text(
                "from tortoise.live import TERMINAL_EXCLUDED_STATUSES\n"
                "\n"
                "def decide(status):\n"
                f"    return status in {wrapper}(TERMINAL_EXCLUDED_STATUSES)\n",
                encoding="utf-8",
            )
            assert _vocabulary_memberships(str(direct)), (
                f"`status in {wrapper}(TERMINAL_EXCLUDED_STATUSES)` was not seen")

        # ⛔ The alias that never becomes an `Assign` — an `import … as` RENAME —
        # and the alias derived through a COMPREHENSION. Both are one-line
        # memberships against the vocabulary that the resolver missed, so both
        # are asserted here as shapes the census must see (review round 6, P2).
        renamed = tmp_path / "scratch_membership_import_as.py"
        renamed.write_text(
            "from tortoise.live import TERMINAL_EXCLUDED_STATUSES as TERMS\n"
            "\n"
            "def decide(status):\n"
            "    return status in TERMS\n",
            encoding="utf-8",
        )
        assert [h[2] for h in _vocabulary_memberships(str(renamed))] == [
            "status in TERMS"], (
            "`from … import X as TERMS` + `status in TERMS` defeated the census: "
            "the rename never enters the alias set, so the comparator is a bare "
            "`ast.Name` the resolver rejects")

        comprehended = tmp_path / "scratch_membership_comprehension.py"
        comprehended.write_text(
            "from tortoise.live import TERMINAL_EXCLUDED_STATUSES\n"
            "TERMS = {s for s in TERMINAL_EXCLUDED_STATUSES}\n"
            "\n"
            "def decide(status):\n"
            "    return status in TERMS\n",
            encoding="utf-8",
        )
        assert [h[2] for h in _vocabulary_memberships(str(comprehended))] == [
            "status in TERMS"], (
            "a COMPREHENSION-derived alias defeated the census: the resolver "
            "follows `Assign` of a container, a name and a `BinOp`, not a "
            "generator — so `TERMS` never enters the alias set")

        # ⛔ The three derivations a round-6 cut still missed, all MEASURED as
        # `[]` before this arm (review round 7, P2): the `DictComp` branch never
        # resolved its ITERABLE, and a METHOD-CALL derivation was not followed at
        # all. Each is a one-line way round the census.
        for label, assignment in (
            ("dict comprehension",
             "D = {k: True for k in TERMINAL_EXCLUDED_STATUSES}"),
            ("dict.fromkeys",
             "D = dict.fromkeys(TERMINAL_EXCLUDED_STATUSES, 1)"),
            ("method .union",
             "D = TERMINAL_EXCLUDED_STATUSES.union({'x'})"),
        ):
            missable = tmp_path / f"scratch_membership_{abs(hash(label))}.py"
            missable.write_text(
                "from tortoise.live import TERMINAL_EXCLUDED_STATUSES\n"
                f"{assignment}\n"
                "\n"
                "def decide(status):\n"
                "    return status in D\n",
                encoding="utf-8",
            )
            assert [h[2] for h in _vocabulary_memberships(str(missable))] == [
                "status in D"], (
                f"a {label} derivation of an alias defeated the census: "
                f"{assignment!r}")

        # ⛔ THE BINDING FORMS that are not an `Assign` at all: `NamedExpr` (a
        # walrus never enters an alias set built from `Assign`) and `AugAssign`
        # (an accumulated alias starts as `set()` and is only the vocabulary
        # after the `|=`). Each is a one-line way round a census that advertises
        # fail-closed, and both spellings are pinned — the walrus as the
        # comparator itself, and as a condition that binds it for a later
        # membership. THREE of these four MEASURED as `[]` against the
        # qualname-keyed resolver; `augassign onto an existing alias` already
        # resolved through its `Assign`, and is kept because it pins the OTHER
        # direction of the augmentation (a union must not LOSE what it had).
        for label, source, statement in (
            ("walrus as the comparator",
             "from tortoise.live import TERMINAL_EXCLUDED_STATUSES\n"
             "\n"
             "def decide(status):\n"
             "    return status in (T := TERMINAL_EXCLUDED_STATUSES)\n",
             "status in (T := TERMINAL_EXCLUDED_STATUSES)"),
            ("walrus in a condition",
             "from tortoise.live import TERMINAL_EXCLUDED_STATUSES\n"
             "\n"
             "def decide(status):\n"
             "    if (T := TERMINAL_EXCLUDED_STATUSES):\n"
             "        return status in T\n"
             "    return False\n",
             "status in T"),
            # ⛔ THE INLINED COMPREHENSIONS (PEP 709) — the ONLY shapes that
            # exercise `_binding_scope`'s `synthetic` climb, and the reason the
            # genexpr entry below is NOT its attribution (review of this branch,
            # F2): `symtable` opens a real `genexpr` block, so `_record`'s own
            # free/nonlocal climb resolves the genexpr target, while an inlined
            # list/set/dict comprehension has no block at all and only the
            # synthetic climb puts the binding where the later read looks.
            # MEASURED: `_binding_scope -> return scope` loses ALL THREE rows
            # (each 1 → 0) and changes nothing else; before these three entries
            # it changed no fixture, so the guard was deletable with the suite
            # green.
            ("walrus in an inlined list comprehension",
             "from tortoise.live import TERMINAL_EXCLUDED_STATUSES\n"
             "\n"
             "def decide(status):\n"
             "    [(T := TERMINAL_EXCLUDED_STATUSES) for _ in [1]]\n"
             "    return status in T\n",
             "status in T"),
            ("walrus in an inlined set comprehension",
             "from tortoise.live import TERMINAL_EXCLUDED_STATUSES\n"
             "\n"
             "def decide(status):\n"
             "    {(T := TERMINAL_EXCLUDED_STATUSES) for _ in [1]}\n"
             "    return status in T\n",
             "status in T"),
            ("walrus in an inlined dict comprehension",
             "from tortoise.live import TERMINAL_EXCLUDED_STATUSES\n"
             "\n"
             "def decide(status):\n"
             "    {(T := TERMINAL_EXCLUDED_STATUSES): 1 for _ in [1]}\n"
             "    return status in T\n",
             "status in T"),
            ("augassign accumulation",
             "from tortoise.live import TERMINAL_EXCLUDED_STATUSES\n"
             "T = set()\n"
             "T |= TERMINAL_EXCLUDED_STATUSES\n"
             "\n"
             "def decide(status):\n"
             "    return status in T\n",
             "status in T"),
            ("augassign onto an existing alias",
             "from tortoise.live import TERMINAL_EXCLUDED_STATUSES\n"
             "T = TERMINAL_EXCLUDED_STATUSES\n"
             "T |= {'archived'}\n"
             "\n"
             "def decide(status):\n"
             "    return status in T\n",
             "status in T"),
        ):
            bound = tmp_path / f"scratch_binding_{abs(hash(label))}.py"
            bound.write_text(source, encoding="utf-8")
            assert [h[2] for h in _vocabulary_memberships(str(bound))] == [
                statement], (
                f"a {label} binding defeated the census — a name bound through "
                "a form other than `Assign` must still resolve to the "
                "vocabulary it was bound to")

        # ⛔ A Compare in a comprehension's FIRST ITERABLE, and in a DEF-TIME
        # position (default / decorator / annotation / base class): both run in
        # the ENCLOSING scope. The first-cut arm tested
        # `child is node.generators[0].iter` while iterating `iter_child_nodes`,
        # which yields the `ast.comprehension` node — never the iter expression —
        # so the branch was DEAD and every such Compare was lost (review round 2).
        for label, source, fragment in (
            ("comprehension first iterable",
             "from tortoise.live import TERMINAL_EXCLUDED_STATUSES as TERMS\n"
             "def decide(status):\n"
             "    return any([x for TERMS in (status in TERMS,)])\n",
             "status in TERMS"),
            ("default argument (def-time, enclosing scope)",
             "from tortoise.live import TERMINAL_EXCLUDED_STATUSES as TERMS\n"
             "def handler(status, flag=('retracted' in TERMS)):\n"
             "    TERMS = {'live'}\n"
             "    return status in TERMS\n",
             "'retracted' in TERMS"),
            ("base class (def-time, enclosing scope)",
             "from tortoise.live import TERMINAL_EXCLUDED_STATUSES as TERMS\n"
             "def factory(value):\n"
             "    return dict\n"
             "class K(factory('retracted' in TERMS)):\n"
             "    TERMS = {'live'}\n",
             "'retracted' in TERMS"),
        ):
            shape = tmp_path / f"scratch_enclosing_{abs(hash(label))}.py"
            shape.write_text(source, encoding="utf-8")
            hits = _vocabulary_memberships(str(shape))
            assert len(hits) == 1 and fragment in hits[0][2], (
                f"a Compare in a {label} was lost — it evaluates in the "
                f"ENCLOSING scope, not the def's own bindings; got {hits!r}")

        # ⛔ AND THE SHAPES A FIRST CUT OF THIS FIX REGRESSED OR STILL MISSED
        # (review round 1 of the fix: 1 P1 lockstep regression, 1 P1 unused
        # lambda scope, 3 P2 unmodelled expressions). Each is MEASURED here, so a
        # later simplification cannot drop the arm silently:
        #
        #   * a lambda in a comprehension's FIRST ITERABLE — that iterable runs in
        #     the ENCLOSING scope, before the target binds, so the name is the
        #     module alias and not the comprehension target (visiting the whole
        #     subtree in the synthetic scope lost this, a REGRESSION);
        #   * a walrus inside a LAMBDA body — a lambda is a scope, and the grader
        #     must enter it or the binding is invisible;
        #   * `IfExp`, `BoolOp` and a `**`-splat dict — three derived shapes the
        #     docstring promises are seen because each is a one-line way round.
        for label, source, fragment in (
            ("lambda in a comprehension's first iterable",
             "from tortoise.live import TERMINAL_EXCLUDED_STATUSES as T\n"
             "def decide(status, items):\n"
             "    return [T for T in sorted(items, key=lambda x: status in T)]\n",
             "status in T"),
            ("walrus inside a generator expression",
             "from tortoise.live import TERMINAL_EXCLUDED_STATUSES\n"
             "def decide(status):\n"
             "    gen = ((T := TERMINAL_EXCLUDED_STATUSES) for _ in [1])\n"
             "    list(gen)\n"
             "    return status in T\n",
             "status in T"),
            ("walrus in a lambda body",
             "from tortoise.live import TERMINAL_EXCLUDED_STATUSES\n"
             "decide = lambda status: (\n"
             "    (W := TERMINAL_EXCLUDED_STATUSES) and (status in W))\n",
             "status in W"),
            ("conditional expression",
             "from tortoise.live import TERMINAL_EXCLUDED_STATUSES as T\n"
             "def decide(status, flag):\n"
             "    return status in (T if flag else ())\n",
             "status in ("),
            ("boolean expression",
             "from tortoise.live import TERMINAL_EXCLUDED_STATUSES as T\n"
             "EMPTY = set()\n"
             "def decide(status):\n"
             "    return status in (T or EMPTY)\n",
             "status in ("),
            ("dict splat",
             "from tortoise.live import TERMINAL_EXCLUDED_STATUSES as T\n"
             "def decide(status):\n"
             "    return status in {**dict.fromkeys(T)}\n",
             "status in {"),
            # ⛔ TWO SIBLING GENEXPRS ON ONE LINE SHARE (name, lineno), so pairing
            # them by `symtable` ORDER gave each the OTHER's block: the outer
            # genexpr's membership was then resolved against the INNER target and
            # reported nothing. MEASURED as `[]` before the disambiguation
            # (review round 3, P3); the same collision exists on this tree at
            # `tortoise/sdk.py:7301` and `:7315`. The outer target here is `_x`,
            # so `status in TERMS` IS the module vocabulary at runtime.
            ("membership in one of two same-line genexprs",
             "from tortoise.live import TERMINAL_EXCLUDED_STATUSES as TERMS\n"
             "def decide(status, items):\n"
             "    return any(status in TERMS for _x in (TERMS for TERMS in items))\n",
             "status in TERMS"),
        ):
            shape = tmp_path / f"scratch_shape_{abs(hash(label))}.py"
            shape.write_text(source, encoding="utf-8")
            hits = _vocabulary_memberships(str(shape))
            assert len(hits) == 1 and fragment in hits[0][2], (
                f"a {label} defeated the census — got {hits!r}; expected one "
                f"membership containing {fragment!r}")

        # ⛔ A PLAIN IMPORT IN A LOCAL SCOPE, and a `nonlocal` WRITE of the
        # vocabulary. Both MEASURED as zero rows before this arm (review round 1
        # of this branch, P1 + P3): `symtable` marks an imported name local in
        # the block that imports it, so recording the plain import as NOTHING
        # answered only at MODULE scope, where the literal-spelling fallback
        # happens to apply — and a `nonlocal` binding was recorded in the INNER
        # block while the read skips outward, so the parent's stale value won.
        # `tortoise/fallback_snapshot.py:820`'s lazy
        # `from tortoise.search_engine import (…, TERMINAL_EXCLUDED_STATUSES)` (its
        # row is at `:838`) is a live function-local plain
        # import that answers currency from the WORD alone.
        for label, source, statement in (
            ("function-local plain import",
             "def decide(status):\n"
             "    from tortoise.live import TERMINAL_EXCLUDED_STATUSES\n"
             "    return status in TERMINAL_EXCLUDED_STATUSES\n",
             "status in TERMINAL_EXCLUDED_STATUSES"),
            ("nested function's own plain import",
             "def decide(status):\n"
             "    def inner(s):\n"
             "        from tortoise.live import TERMINAL_EXCLUDED_STATUSES\n"
             "        return s in TERMINAL_EXCLUDED_STATUSES\n"
             "    return inner(status)\n",
             "s in TERMINAL_EXCLUDED_STATUSES"),
            ("class-body plain import read in its own scope",
             "class K:\n"
             "    from tortoise.live import TERMINAL_EXCLUDED_STATUSES\n"
             "    ok = 'live' in TERMINAL_EXCLUDED_STATUSES\n",
             "'live' in TERMINAL_EXCLUDED_STATUSES"),
            ("nonlocal write of the vocabulary",
             "from tortoise.live import TERMINAL_EXCLUDED_STATUSES\n"
             "def decide(status):\n"
             "    TERMS = {'live'}\n"
             "    def inner(s):\n"
             "        nonlocal TERMS\n"
             "        TERMS = TERMINAL_EXCLUDED_STATUSES\n"
             "        return s in TERMS\n"
             "    return inner(status)\n",
             "s in TERMS"),
        ):
            local = tmp_path / f"scratch_local_binding_{abs(hash(label))}.py"
            local.write_text(source, encoding="utf-8")
            hits = _vocabulary_memberships(str(local))
            assert len(hits) == 1 and statement in hits[0][2], (
                f"a {label} was not seen — {label} binds the name to the "
                f"vocabulary in the block that READS it, so the membership is "
                f"a word-only currency answer; got {hits!r}")

        # ⛔ A STAR IMPORT is the ONE route to `_resolves_name`'s `None` answer
        # (review of this branch, F3). `_scope_tree` records NOTHING for
        # `from … import *` — there is no alias to bind and no local shadow to
        # record — so the name is bound in NO block and the literal spelling is
        # what answers. MEASURED: `_resolves_name` answering False instead of
        # None collapses this row from 1 to 0 and moves NOTHING else, so without
        # this fixture the fallback could be deleted with the suite green. It is
        # NOT the ordinary plain-import route the docstring used to name: that
        # one RECORDS its binding (`_vocabulary_marker`), as the four entries
        # above demonstrate.
        starred = tmp_path / "scratch_star_import.py"
        starred.write_text(
            "from tortoise.live import *\n"
            "\n"
            "def decide(status):\n"
            "    return status in TERMINAL_EXCLUDED_STATUSES\n",
            encoding="utf-8",
        )
        assert [h[2] for h in _vocabulary_memberships(str(starred))] == [
            "status in TERMINAL_EXCLUDED_STATUSES"], (
            "a `from … import *` module defeated the census: nothing is "
            "recorded for a star import, so the name is bound nowhere and the "
            "literal-spelling fallback is the only thing that answers")

    def test_a_REBOUND_alias_is_not_the_vocabulary(self, tmp_path):
        """The OTHER direction: a name resolves the way Python binds it.

        A monotone global alias set (three earlier cuts) made a module-level
        `import … as TERMS` arm the name for a function that REBINDS it to a
        literal, so the census demanded a conversion — or a register entry with a
        false reason — for a membership that is not against the vocabulary at
        all. MEASURED before this arm (review round 7, P2): both shapes below
        reported a hit. An over-block here is not a safe direction: its only
        escape is an exemption nobody can justify. The shadow forms below are the
        same defect in its other clothes — a LOCAL binding that hides the alias
        without ever being an `Assign` — and they are why scope is taken from
        `symtable` rather than from a qualname key (review cycle 3, issue 1).
        """
        module_rebound = tmp_path / "scratch_rebound_module.py"
        module_rebound.write_text(
            "from tortoise.live import TERMINAL_EXCLUDED_STATUSES as TERMS\n"
            "TERMS = {'live'}\n"
            "\n"
            "def decide(status):\n"
            "    return status in TERMS\n",
            encoding="utf-8",
        )
        assert _vocabulary_memberships(str(module_rebound)) == [], (
            "a module-level alias REBOUND to a literal still counted as the "
            "vocabulary — the binding is last-wins, so it is not")

        local_shadow = tmp_path / "scratch_rebound_local.py"
        local_shadow.write_text(
            "from tortoise.live import TERMINAL_EXCLUDED_STATUSES as TERMS\n"
            "\n"
            "def decide(status):\n"
            "    TERMS = {'live'}\n"
            "    return status in TERMS\n",
            encoding="utf-8",
        )
        assert _vocabulary_memberships(str(local_shadow)) == [], (
            "a function-local REBINDING of a module-level alias counted as the "
            "vocabulary — name lookup must start at the enclosing scope")

        # ⛔ AND THE SHADOWS THE QUALNAME-KEYED MODEL COULD NOT SEE (review
        # cycle 3, issue 1 — each MEASURED as a FALSE HIT against it). A name
        # resolves by Python's binding rules, and every shape below is a LOCAL
        # binding that hides the module alias WITHOUT an `Assign`, so an
        # "outward search for a recorded value" finds the alias and demands a
        # conversion for a membership that is not against the vocabulary at all:
        #
        #   * a PARAMETER of the same name — binds the name for the whole body;
        #   * a `for` target (and its `with` twin) — a function local, and the
        #     module alias is NOT what the loop variable holds;
        #   * a COMPREHENSION target — its own scope, which is not the alias;
        #   * a CLASS-BODY name read from a method — Python's rule is that a
        #     class body is not a closure, so the method cannot see it at all.
        for label, source in (
            ("parameter",
             "from tortoise.live import TERMINAL_EXCLUDED_STATUSES as TERMS\n"
             "\n"
             "def decide(status, TERMS=None):\n"
             "    return status in TERMS\n"),
            ("for target",
             "from tortoise.live import TERMINAL_EXCLUDED_STATUSES as TERMS\n"
             "\n"
             "def decide(status):\n"
             "    for TERMS in [{'live'}]:\n"
             "        return status in TERMS\n"),
            ("with target",
             "from tortoise.live import TERMINAL_EXCLUDED_STATUSES as TERMS\n"
             "import contextlib\n"
             "\n"
             "def decide(status):\n"
             "    with contextlib.nullcontext({'live'}) as TERMS:\n"
             "        return status in TERMS\n"),
            ("comprehension target",
             "from tortoise.live import TERMINAL_EXCLUDED_STATUSES as TERMS\n"
             "\n"
             "def decide(status):\n"
             "    return any(status in TERMS for TERMS in [{'live'}])\n"),
            ("class body read from a method",
             "from tortoise.live import TERMINAL_EXCLUDED_STATUSES\n"
             "\n"
             "class C:\n"
             "    TERMS = TERMINAL_EXCLUDED_STATUSES\n"
             "\n"
             "    def m(self, status):\n"
             "        return status in TERMS\n"),
        ):
            shadow = tmp_path / f"scratch_shadow_{abs(hash(label))}.py"
            shadow.write_text(source, encoding="utf-8")
            assert _vocabulary_memberships(str(shadow)) == [], (
                f"a {label} shadowing a module-level alias was reported as a "
                "vocabulary membership — Python binds that name locally, so "
                "the membership is not against the vocabulary, and the only "
                "escape from this false block is a register entry with a "
                "reason that is not true")

        # ⛔ AND THE SAME DEFECT IN ITS OTHER CLOTHES (review round 1 of the
        # fix, all MEASURED as false hits): a LAMBDA parameter; a MODULE-SCOPE
        # `for`/`with`/import target, where a later binding this resolver does not
        # model used to leave the earlier alias in place; and an `AugAssign`
        # whose operator REMOVES the vocabulary (`-=`, `&=`), which recorded the
        # union anyway and so reported an emptied set as a membership.
        for label, source in (
            ("lambda parameter",
             "from tortoise.live import TERMINAL_EXCLUDED_STATUSES as TERMS\n"
             "decide = lambda status, TERMS: status in TERMS\n"),
            ("module-level for target",
             "from tortoise.live import TERMINAL_EXCLUDED_STATUSES as T\n"
             "for T in ({'live'},):\n"
             "    pass\n"
             "\n"
             "def decide(status):\n"
             "    return status in T\n"),
            ("module-level with target",
             "from tortoise.live import TERMINAL_EXCLUDED_STATUSES as T\n"
             "import contextlib\n"
             "with contextlib.nullcontext({'live'}) as T:\n"
             "    pass\n"
             "\n"
             "def decide(status):\n"
             "    return status in T\n"),
            ("second import of the same name",
             "from tortoise.live import TERMINAL_EXCLUDED_STATUSES as T\n"
             "from os import sep as T\n"
             "\n"
             "def decide(status):\n"
             "    return status in T\n"),
            ("augassign that removes the vocabulary",
             "from tortoise.live import TERMINAL_EXCLUDED_STATUSES as VOCAB\n"
             "T = set(VOCAB)\n"
             "T -= VOCAB\n"
             "\n"
             "def decide(status):\n"
             "    return status in T\n"),
            ("parameter literally named like the vocabulary",
             "from tortoise.live import TERMINAL_EXCLUDED_STATUSES\n"
             "\n"
             "def decide(status, TERMINAL_EXCLUDED_STATUSES):\n"
             "    return status in TERMINAL_EXCLUDED_STATUSES\n"),
            ("augassign that intersects the vocabulary",
             "from tortoise.live import TERMINAL_EXCLUDED_STATUSES as VOCAB\n"
             "T = set(VOCAB)\n"
             "T &= {'live'}\n"
             "\n"
             "def decide(status):\n"
             "    return status in T\n"),
            # ⛔ The MIRROR of the `nonlocal` write pinned as a fail-open in
            # `test_the_census_sees_a_vocabulary_membership`: the enclosing
            # binding IS the vocabulary and the nested function rebinds it away,
            # so the read is NOT against the vocabulary. MEASURED as a false row
            # before the climb (review round 1 of this branch, P3).
            ("nonlocal rebind away from the vocabulary",
             "from tortoise.live import TERMINAL_EXCLUDED_STATUSES\n"
             "def decide(status):\n"
             "    TERMS = TERMINAL_EXCLUDED_STATUSES\n"
             "    def inner(s):\n"
             "        nonlocal TERMS\n"
             "        TERMS = {'live'}\n"
             "        return s in TERMS\n"
             "    return inner(status)\n"),
            # ⛔ The same (name, lineno) collision as the fail-open genexpr pin,
            # from the other side: the sibling only REFERENCES the name, and
            # `get_identifiers()` lists references too, so an UNFILTERED tie-break
            # matched both candidates and index order handed the outer node the
            # inner block. The outer target `T` is `set()`, so reporting it is a
            # false block (MEASURED, review round 4, P3).
            ("same-line sibling genexpr that only references the name",
             "from tortoise.live import TERMINAL_EXCLUDED_STATUSES as T\n"
             "def decide(s, other):\n"
             "    return any(s in T for T in ((set() if T else set()) for x in other))\n"),
        ):
            shadow = tmp_path / f"scratch_shadow2_{abs(hash(label))}.py"
            shadow.write_text(source, encoding="utf-8")
            assert _vocabulary_memberships(str(shadow)) == [], (
                f"a {label} was reported as a vocabulary membership — {label} "
                "is not the vocabulary, and the only escape from this false "
                "block is a register entry with a reason that is not true")

    def test_a_CAPTURE_pattern_shadows_the_alias(self, tmp_path):
        """The round-4 arms, PINNED — they were code-only and could be deleted.

        A `match` capture, a starred capture, a `**rest` capture and a PEP 695
        `type X = ...` each bind a name; without a shadow record the module-level
        alias survived and the membership was reported as the vocabulary —
        MEASURED as FOUR false rows before the arms existed, one per case below
        (review rounds 4-5, P2:
        the arms were the only thing carrying that behaviour and nothing asserted
        it, so a later cut could delete them and stay green).
        """
        cases = {
            "match capture": (
                "from tortoise.live import TERMINAL_EXCLUDED_STATUSES as TERMS\n"
                "rows = [1]\n"
                "match rows:\n"
                "    case TERMS:\n"
                "        pass\n"
                "def decide(status):\n"
                "    return status in TERMS\n"),
            "starred capture": (
                "from tortoise.live import TERMINAL_EXCLUDED_STATUSES as REST\n"
                "rows = [1]\n"
                "match rows:\n"
                "    case [*REST]:\n"
                "        pass\n"
                "def decide(status):\n"
                "    return status in REST\n"),
            "mapping rest capture": (
                "from tortoise.live import TERMINAL_EXCLUDED_STATUSES as TAIL\n"
                "rows = {}\n"
                "match rows:\n"
                "    case {**TAIL}:\n"
                "        pass\n"
                "def decide(status):\n"
                "    return status in TAIL\n"),
            "type alias": (
                "from tortoise.live import TERMINAL_EXCLUDED_STATUSES as U\n"
                "type U = frozenset({\"live\"})\n"
                "def decide(status):\n"
                "    return status in U\n"),
        }
        for label, source in cases.items():
            shape = tmp_path / f"scratch_capture_{abs(hash(label))}.py"
            shape.write_text(source, encoding="utf-8")
            assert _vocabulary_memberships(str(shape)) == [], (
                f"a {label} binding left the earlier alias in place — the "
                "membership is not against the vocabulary")

    def test_a_LOAD_name_inside_a_target_is_not_a_binding(self, tmp_path):
        """A subscript/attribute target's INDEX is a read, not a binding.

        MEASURED before this pin (review round 5, P2): the shadow walk recorded
        every `ast.Name` in a target, so `SEEN[TERMINAL_EXCLUDED_STATUSES] = 3`
        shadowed the vocabulary ITSELF — and `_record`'s `global` arm put that
        shadow in the MODULE scope, blinding every other function in the module.
        """
        for label, source, fragment in (
            ("plain import",
             "from tortoise.live import TERMINAL_EXCLUDED_STATUSES\n"
             "SEEN = {}\n"
             "SEEN[TERMINAL_EXCLUDED_STATUSES] = 3\n"
             "def decide(status):\n"
             "    return status in TERMINAL_EXCLUDED_STATUSES\n",
             "status in TERMINAL_EXCLUDED_STATUSES"),
            ("renamed alias",
             "from tortoise.live import TERMINAL_EXCLUDED_STATUSES as TERMS\n"
             "COUNTS = {}\n"
             "COUNTS[TERMS] = 1\n"
             "def decide(status):\n"
             "    return status in TERMS\n",
             "status in TERMS"),
        ):
            shape = tmp_path / f"scratch_load_{abs(hash(label))}.py"
            shape.write_text(source, encoding="utf-8")
            hits = _vocabulary_memberships(str(shape))
            assert len(hits) == 1 and fragment in hits[0][2], (
                f"a Load-context name inside an assignment target ({label}) was "
                f"recorded as a binding and blinded the census; got {hits!r}")

    def test_a_vocabulary_PASSED_as_an_argument_is_not_this_census(self, tmp_path):
        """The declared boundary, asserted rather than described.

        `_is_lifecycle_word(status, TERMINAL_EXCLUDED_STATUSES)` is a call whose
        SECOND ARGUMENT is the vocabulary; it is not a membership. Counting it
        here would flood the register with rows this issue does not own. ⛔ It is
        NOT graded elsewhere either — the keyword census' `_PREDICATE_NAMES`
        holds that ONE predicate in BOTH spellings (`is_terminal_status`,
        `_is_terminal_status`) and neither is in this family — so this
        boundary is a STATED GAP, not a
        hand-off (review round 4).
        """
        scratch = tmp_path / "scratch_lifecycle_call.py"
        scratch.write_text(
            "from tortoise.live import TERMINAL_EXCLUDED_STATUSES\n"
            "from tortoise.sdk import _is_lifecycle_word\n"
            "\n"
            "def decide(status):\n"
            "    return _is_lifecycle_word(status, TERMINAL_EXCLUDED_STATUSES)\n",
            encoding="utf-8",
        )
        assert _vocabulary_memberships(str(scratch)) == []

    def test_the_census_measures_the_population_it_claims(self):
        """FAIL-CLOSED FLOOR: a scan that stopped seeing the tree would otherwise
        report zero offenders and read as clean.

        Six is the measured population of `tortoise/sdk.py`'s remaining
        memberships at this head (all declared) — a FLOOR, not an equality, so a
        conversion that DELETES a row is allowed while a scan that silently saw
        nothing reds.
        """
        total = sum(len(_vocabulary_memberships(module))
                    for module in _MEMBERSHIP_CENSUS_MODULES)
        # The measured population at this head is SIX; the floor sits below it on
        # purpose, so a conversion that DELETES a row (the good outcome) is
        # allowed while a scan that stopped seeing the tree (the fail-open
        # outcome) reds. An equality here would report a legitimate conversion as
        # a broken instrument (review round 2, P2).
        assert total >= 3, (
            f"the membership census found only {total} vocabulary memberships "
            f"across {_MEMBERSHIP_CENSUS_MODULES} — it is no longer looking at "
            "the tree it is meant to guard")

    def test_an_undeclared_membership_REDS(self):
        """Live fire: the register is load-bearing, not decoration.

        Drop one entry and the same walk must produce an offender — so a broken
        register lookup (a keyed-by-module typo, an empty reason path) cannot
        leave this class green over an unconverted row.
        """
        key = ("tortoise/sdk.py", "TortoiseSDK._create_direct_edge")
        assert key in _MEMBERSHIP_EXCEPTIONS, (
            "this pin names a register entry that moved — re-point it at the "
            "row rather than deleting it")
        saved = dict(_MEMBERSHIP_EXCEPTIONS)
        try:
            del _MEMBERSHIP_EXCEPTIONS[key]
            offenders = [
                f"{module}:{lineno} ({qualname})"
                for module in _MEMBERSHIP_CENSUS_MODULES
                for qualname, lineno, _ in _vocabulary_memberships(module)
                if (module, qualname) not in _MEMBERSHIP_EXCEPTIONS
            ]
        finally:
            _MEMBERSHIP_EXCEPTIONS.clear()
            # Restore by item assignment, NOT `.update(`: an ordinary-word
            # receiver on a plain dict is an untyped-receiver row, and
            # `tools/sdk_privatise.py --check` RATCHETS that count (it reds on
            # a rise, so there is no pin to re-cut) — type the receiver, or
            # convert the call.
            for _key, _entry in saved.items():
                _MEMBERSHIP_EXCEPTIONS[_key] = _entry
        assert offenders, (
            "removing a declared exception produced NO offender — the census "
            "is not reading the register it advertises")

# ══════════════════════════════════════════════════════════════════════════
# 6. #14796 — the STRUCTURAL census: every call hands the predicate its axes
# ══════════════════════════════════════════════════════════════════════════

#: The predicate under census. BOTH spellings, because a module is free to alias
#: the import (`from tortoise.live import is_terminal_status as _is_terminal_status`,
#: which `mcp_server` does) and an alias is still a call to this rule.
#: ⛔ A HARD-CODED SET IS NOT ENOUGH — an arbitrary alias (`… as _cur`) would be
#: invisible, which is the cheapest way an axis-less call could pass this guard.
#: `_terminal_call_sites` therefore ALSO resolves the module's own
#: `from tortoise.live import <name> as <alias>` bindings and matches on those
#: names; this set is the fallback for a call made through an `ast.Attribute`
#: (`live.is_terminal_status(...)`) or an un-aliased bare import.
#: ⛔ `ending_axes` is here (#14796 review, P2): it is the rule's own ONE declaration and the
#: second entry point this issue names, and a truthy return IS a currency verdict — so a
#: module doing `from tortoise.live import ending_axes` + `if ending_axes(status, outdated):`
#: was counted by neither arm. `is_position_ended` stays out: it takes no word axis, so a call
#: that gives it none is not the defect this census exists for.
_PREDICATE_NAMES = frozenset({"is_terminal_status", "_is_terminal_status", "ending_axes"})

#: The two keyword-only inputs that carry the POSITION axis. ONE of them is
#: enough: `is_closed` alone answers "the durable marker is set", and
#: `stage_slot` alone answers "a terminal stage", and a caller that has only one
#: of them must still hand over what it has.
_AXIS_KEYWORDS = frozenset({"is_closed", "stage_slot"})

#: ⛔ THE DECLARED EXCEPTIONS — one entry per CALLABLE, never per module, so a
#: NEW call in an exempted module still reds. The key is
#: ``(module, enclosing qualname)``; the value is the reason, and the reason is
#: asserted non-empty (an empty reason is how an exemption list becomes a
#: fail-open list).
#:
#: ⛔ Adding an entry is a DECISION, not a tidy-up: it says "this call cannot
#: answer the position axis", and the argument has to be about the ROW it is
#: given, not about the module it lives in or the amount of work it would take.
_TERMINAL_CALL_EXCEPTIONS: dict[tuple[str, str], str] = {
    ("tortoise/hosted_api.py", "_execute_commit_writes"): (
        "The row is a 3-tuple from `live.classify_lifecycle_fanout` over "
        "`live.LIFECYCLE_FANOUT_QUERY`, whose arity is shared IN LOCKSTEP with "
        "`sdk._assert_lifecycle_guard`'s statement — the pre-check and the write "
        "guard must ask the same question about the same row, so widening it "
        "changes both statements, the classifier's public tuple and its five "
        "consumers. That is the WRITE GUARD's own residual, recorded as #13450's "
        "separate decision. See the site comment in hosted_api.py."),
    ("tortoise/planned_occurrence.py", "_resolve_plan"): (
        "The POSITION axis is answered by each CALLER, before any write: both "
        "writers ask `plan_position(...)[\"ended\"]` — the ONE answer to 'still "
        "open, ended, or unresolvable' — as their first act after this resolver "
        "returns, and produce the '(closed marker set)' refusal this gate does "
        "not. Re-deriving the resolved stage's slot here was tried and MEASURED "
        "wrong (it reordered two pinned refusals and minted a second spelling of "
        "a rule `plan_position` owns). A new caller must repeat that gate."),
    ("tortoise/live.py", "classify_lifecycle_fanout"): (
        "The row is a 3-tuple from `LIFECYCLE_FANOUT_QUERY` (`is_operator`, "
        "`status`, `outdated`) — the statement `sdk._assert_lifecycle_guard` "
        "repeats IN LOCKSTEP, so its arity is a contract two modules share. The "
        "position columns are not in it, and widening it is the WRITE GUARD's "
        "residual, recorded as #13450's decision."),
    ("tortoise/live.py", "first_terminal_row"): (
        "Same row shape and same reason as `classify_lifecycle_fanout` above: it "
        "names WHICH row of a `LIFECYCLE_FANOUT_QUERY` result ended the record, "
        "over the same 3-tuple the SDK guard repeats in lockstep."),
    ("tortoise/audit.py", "audit_graph"): (
        "The inverted-WINDOW check, and the WORD axis is the CORRECT read: the "
        "remedy it withholds ('Not repairable through the SDK') is withheld "
        "because `_assert_lifecycle_guard`'s fan-out query selects only "
        "`is_operator`, `status` and `outdated` — so `update_point(id, "
        "{'validTo': …})` SUCCEEDS on a claim ended only by `isClosed` or a "
        "`terminal` slot. Passing the axis here was tried and MEASURED wrong: it "
        "told the operator a write was refused that the SDK accepts. The finding's "
        "severity is unconditional (`high` on BOTH branches), so the axis cannot "
        "move it — only the remedy text. Widening the freeze itself is the write "
        "guard's residual (#13450)."),
    ("tortoise/sdk.py", "_is_terminal_point_word"): (
        "Not a currency call: its input is a status WORD from a row the caller "
        "already holds, and what it feeds is the word reported in a refusal "
        "message. It has no position axis to pass and none could be given to it; "
        "renamed from `_is_terminal_point_status` so the census (and a reader) "
        "can tell it apart from the reader rule."),
    ("tortoise/entity_resolver.py", "apply_entity_merge"): (
        "The merge receipt stores only the candidate's status WORD, not its "
        "position props; prior_merged_status is the status-only restoration "
        "value an unmerge later writes back, so there is no axis on this row."),
    ("tortoise/entity_resolver.py", "reverse_entity_merge"): (
        "The reverse path reads the same status-only receipt field "
        "(prior_merged_status); the receipt carries no isClosed/pipelineSlot, "
        "so only the lifecycle word can be normalised here."),
}


def _terminal_aliases(tree: ast.AST) -> frozenset[str]:
    """The names ``tree`` binds the shared predicate to, in THIS module.

    Resolves `from tortoise.live import is_terminal_status as _cur` as well as
    the un-aliased form, so an arbitrary alias cannot slip past the census
    (#14796 review, P3 — the hard-coded name set was invisible to it). The
    `from .live import …` relative spelling is matched too, because half this
    package uses it.
    """
    names: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.ImportFrom) or not node.module:
            continue
        if not (node.module == "live" or node.module.endswith(".live")):
            continue
        for alias in node.names:
            if alias.name in _PREDICATE_NAMES:
                names.add(alias.asname or alias.name)
    return frozenset(names)


def _terminal_call_sites(path: str) -> list[tuple[str, int, frozenset[str]]]:
    """Every CALL to the currency predicate in ``path`` — code, never prose.

    Returns ``(enclosing qualname, lineno, keyword names)`` per call. The
    predicate name is matched through the MODULE'S OWN import bindings (see
    `_terminal_aliases`) plus the canonical names, so an IMPORT alias is not a
    way out of the census — while a REBOUND name (`f = is_terminal_status;
    f(row)`) still is: the walk resolves `from … import … as …` bindings only,
    and saying "an alias cannot slip past" would over-claim what it reads.
    ⛔ ``live.py`` IS scanned (#14796 review, P1): the module that DECLARES the
    rule still makes two axis-less calls of its own (``:671``/``:696``), and a
    declaration that skips its own file could never notice them. They are
    registered per callable, like every other exemption.
    """
    tree = ast.parse(Path(path).read_text(encoding="utf-8"))
    known = _PREDICATE_NAMES | _terminal_aliases(tree)
    out: list[tuple[str, int, frozenset[str]]] = []
    stack: list[str] = []

    def _visit(node: ast.AST) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef,
                             ast.ClassDef)):
            stack.append(node.name)
            for child in ast.iter_child_nodes(node):
                _visit(child)
            stack.pop()
            return
        if isinstance(node, ast.Call):
            fn = node.func
            name = (fn.id if isinstance(fn, ast.Name)
                    else fn.attr if isinstance(fn, ast.Attribute) else None)
            if name in known:
                out.append((".".join(stack), node.lineno,
                            frozenset(k.arg for k in node.keywords
                                      if k.arg is not None)))
        for child in ast.iter_child_nodes(node):
            _visit(child)

    _visit(tree)
    return out


def _axis_less_calls(paths) -> tuple[list[str], list[str], int]:
    """``(offenders, exempted, total)`` over the given modules."""
    offenders: list[str] = []
    exempted: list[str] = []
    total = 0
    for path in paths:
        rel = str(path)
        for qualname, lineno, kwargs in _terminal_call_sites(rel):
            total += 1
            if kwargs & _AXIS_KEYWORDS:
                continue
            if (rel, qualname) in _TERMINAL_CALL_EXCEPTIONS:
                exempted.append(f"{rel}:{lineno} ({qualname})")
                continue
            offenders.append(f"{rel}:{lineno} ({qualname or '<module>'}) "
                             f"passes only {sorted(kwargs)}")
    return offenders, exempted, total


def _census_modules() -> list[Path]:
    """Every ``tortoise/**/*.py`` — INCLUDING the module that declares the rule.

    ⛔ `live.py` is in the population (#14796 review, P1). Excluding it by
    filename was a MODULE-LEVEL exemption in everything but name, and it hid a
    real site: `endpoint_permits_operator_promotion` is the all-endpoints gate
    for operator promotion, its caller had `isClosed` in hand and passed it only
    to `plan_position`, and a filename exclusion could not see it. The two calls
    in `live.py` that genuinely cannot answer the axis are REGISTERED in `_TERMINAL_CALL_EXCEPTIONS` above,
    per callable, like every other exception.
    """
    return sorted(p for p in Path("tortoise").rglob("*.py")
                  if "__pycache__" not in p.parts)


class TestEveryCurrencyCallHandsItBothAxes:
    """#14796 — the KEYWORD census. Structure, so a comment cannot satisfy it.

    The spelling census above can only see a comparison written out by hand. The
    defect this class exists for is the opposite shape: a module that DOES import
    the shared predicate and then hands it two of its four inputs. That is
    invisible to any regex over the source and visible to the AST in one pass —
    so this test walks every call in the package and asks the one question that
    decides it: did the caller pass `is_closed=` or `stage_slot=`?

    ⛔ IT FAILS CLOSED. There is no module-level exemption and no "the module is
    mostly converted" allowance: an unlisted axis-less call reds, and adding an
    entry to `_TERMINAL_CALL_EXCEPTIONS` is a decision that has to be argued
    about the ROW that call is given (see the reasons there).

    ⚠️ WHAT A KEY ACTUALLY EXEMPTS, stated exactly rather than generously
    (#14796 review, P3 — an earlier cut of this paragraph claimed more): the key
    is a ``(module, enclosing qualname)`` pair, so it excuses EVERY axis-less
    call made in that callable's own body — a SECOND such call added to
    `_resolve_plan` would be exempted too, not caught. What reds is a call in a
    DIFFERENT callable: a new function in an exempted module, or a nested one
    (qualname `_resolve_plan.helper`). The register is therefore a list of
    argued decisions of bounded size (8 registered callables, 9 exempted call
    sites — the count assertion below is the authority), not a per-call allowlist;
    the count assertion below is what stops it growing quietly.
    """

    def test_no_call_site_omits_the_position_axis(self):
        offenders, exempted, total = _axis_less_calls(_census_modules())
        assert not offenders, (
            "these calls hand `is_terminal_status` the lifecycle word only, so a "
            "record ended on the POSITION axis (`isClosed`, or a stage in the "
            "resolved `terminal` slot) is classified as STILL CURRENT there. Pass "
            "the axis from the row in hand (design §6 requires one question, two "
            "sources), or register the call in `_TERMINAL_CALL_EXCEPTIONS` with "
            "the reason the ROW cannot carry it:\n" + "\n".join(offenders))
        # ⛔ NON-VACUITY: a census that scanned nothing would also report no
        # offenders, which is the fail-open shape this class exists to prevent.
        # The floor is the measured population at this head (63 calls, 54
        # carrying the axis, 9 exempted — re-measured after the entity-resolver
        # receipt callables joined the register), stated as a FLOOR rather
        # than an equality so a conversion that REMOVES a call (by deleting the
        # read) is still allowed while a scan that silently stopped seeing the
        # tree reds.
        assert total >= 20, (
            f"the keyword census found only {total} calls to the shared "
            f"predicate across {len(_census_modules())} modules — it is no "
            "longer looking at the tree it is meant to guard")
        assert len(exempted) == 9, (
            "the declared-exception population moved; the register and the tree "
            f"must be re-measured together (exempted: {exempted})")

    def test_the_exception_register_cannot_be_satisfied_by_a_module(self):
        """A key is a CALLABLE, and it carries a reason — asserted, not assumed.

        This is the anti-fail-open half of the register. ⚠️ What is enforced is
        narrower than "a module": an empty qualname would only match calls made
        at MODULE level (the empty qualname stack) — it would not exempt the
        module's functions, and it is still refused here because a module-scope
        currency call is not a callable anyone argued about. An empty reason is
        refused because that is how an exemption list becomes fail-open.
        """
        for (module, qualname), reason in _TERMINAL_CALL_EXCEPTIONS.items():
            assert module.startswith("tortoise/") and module.endswith(".py"), (
                f"exception key is not a module path: {module!r}")
            assert qualname, (
                f"{module} carries a MODULE-LEVEL exemption — the census must "
                "name the callable that cannot answer the axis")
            assert len(reason.split()) >= 15, (
                f"the exception for {module}::{qualname} is not a reason; a "
                "bare token here is how an exemption list becomes fail-open")

    def test_the_census_sees_an_axis_less_call(self, tmp_path):
        """Non-vacuity pin, on a scratch module — the detector's own truth table.

        Without this, a refactor that stopped resolving `ast.Call` nodes (or
        started filtering on the wrong keyword set) would leave the test above
        green over a tree of axis-less calls.
        """
        scratch = tmp_path / "scratch_axisless.py"
        scratch.write_text(
            "from tortoise.live import is_terminal_status\n"
            "\n"
            "def decide(row):\n"
            "    return is_terminal_status(row[4], bool(row[5]))\n"
            "\n"
            "def decide_with_axis(row):\n"
            "    return is_terminal_status(row[4], bool(row[5]),\n"
            "                              is_closed=row[6])\n",
            encoding="utf-8",
        )
        offenders, exempted, total = _axis_less_calls([scratch])
        assert total == 2, (offenders, exempted, total)
        assert len(offenders) == 1, offenders
        assert "decide" in offenders[0] and "decide_with_axis" not in offenders[0], (
            offenders)

    def test_the_census_follows_an_ARBITRARY_alias(self, tmp_path):
        """A one-word alias is the cheapest way out of this guard (#14796 P3).

        The first cut matched a hard-coded name set, so
        `from tortoise.live import is_terminal_status as _cur` followed by
        `_cur(row[4], row[5])` was invisible. The census now resolves the
        module's own `ImportFrom(.live)` bindings, and this pins both spellings —
        including the RELATIVE import half this package actually uses.
        """
        scratch = tmp_path / "scratch_aliased.py"
        scratch.write_text(
            "from tortoise.live import is_terminal_status as _cur\n"
            "\n"
            "def decide(row):\n"
            "    return _cur(row[4], bool(row[5]))\n",
            encoding="utf-8",
        )
        relative = tmp_path / "scratch_relative.py"
        relative.write_text(
            "from .live import is_terminal_status as _c2\n"
            "\n"
            "def decide(row):\n"
            "    return _c2(row[4], bool(row[5]))\n",
            encoding="utf-8",
        )
        for path in (scratch, relative):
            offenders, _exempted, total = _axis_less_calls([path])
            assert total == 1, (path, offenders, total)
            assert len(offenders) == 1, (path, offenders)


@_needs_db
def test_primary_search_returns_position_markers_for_each_point():
    """A Point can end by closure or by pipeline slot while its status stays live."""
    sdk = _fresh_sdk()
    try:
        term = f"mooring{uuid.uuid4().hex[:12]}"
        expected = {}
        for label, closed, slot in (("open", False, "active"),
                                    ("closed", True, "active"),
                                    ("ended", False, TERMINAL_STAGE_SLOT)):
            pid = sdk._create_point(
                "statement", f"{term} {label}", status="live",
                isClosed=closed, pipelineSlot=slot)["id"]
            expected[pid] = (closed, slot)

        hits = sdk._tortoise_fts_query(term, include_terminal=True, _lexical_only=True)
        assert {
            hit["id"]: (hit["isClosed"], hit["pipelineSlot"]) for hit in hits
        } == expected
    finally:
        sdk.close()


# ── 2. audit's isClosed coercion, executed ───────────────────────────────────
def _audit_4b_state():
    """``audit_graph``'s nested ``_4b_state(row)``, as a callable.

    The function is nested (it is a closure over ``audit_graph``'s locals with
    no free variables), so it is rebuilt from its own code object instead of
    copied: the test then executes the SHIPPED coercion rather than a paraphrase
    of it. A refactor that lifts it out of ``audit_graph`` reds this lookup
    (fail-closed) and the pin is re-pointed, never deleted.
    """
    import types

    from tortoise import audit

    candidates = [c for c in audit.audit_graph.__code__.co_consts
                  if isinstance(c, types.CodeType) and c.co_name == "_4b_state"]
    # ⛔ EXACTLY ONE: `next()` would silently execute the FIRST of two same-named
    # nested functions, i.e. possibly a dead one, and the pin would then certify a
    # coercion nothing runs.
    assert len(candidates) == 1, (
        "expected exactly one nested `_4b_state` in audit_graph, found "
        f"{len(candidates)} — re-point this pin rather than trusting source order")
    return types.FunctionType(candidates[0], audit.__dict__)


def _row(*, carrier_status="live", carrier_closed=1, carrier_slot=None,
         carrier_outdated=False, next_status="live", next_closed=None,
         next_slot=None, next_outdated=False):
    """One ``rows4b`` row, in the tuple order ``_4b_state`` unpacks.

    The row is a supersession with a claimed successor: an active IMPL edge from
    an operator Point onto a live successor. Only the position columns vary.
    """
    row = [None] * 30
    row[0], row[1], row[2] = "sup-id", "sup-name", "sup-sb"   # sup_id/name/sb
    row[3], row[4] = "IMPL", 0                                # edge_type, idx
    row[5], row[6] = True, "IMPL"                             # is_op_flag, op_type
    row[7], row[8] = "source", "source"                       # direction, edge_direction
    row[9], row[10], row[11] = ["Point"], "active-id", "active-nid"
    row[12], row[13] = True, None                             # sup_flag, sup_op_type
    row[14], row[15] = 1, "carrier-id"                        # carrier_count, _carrier_id
    row[16], row[17] = carrier_status, None                   # carrier_status, carrier_sb
    row[18], row[19], row[20] = True, "IMPL", carrier_outdated
    row[21], row[22], row[23] = 1, next_status, next_outdated
    row[24], row[25] = True, "IMPL"                           # next_is_operator, next_op_type
    row[26], row[27] = carrier_closed, carrier_slot           # carrier_closed, carrier_slot
    row[28], row[29] = next_closed, next_slot                 # next_closed, next_slot
    return row


def test_a_stored_integer_marker_is_an_ending_in_the_audit_row():
    """FAIL VALUE: ``carrier_terminal=False`` for a successor stored ``isClosed=1``.

    ``update_entity``/``create_point`` pass props through with ``SET n += $props``,
    so the property really holds the INTEGER ``1``. Every other reader normalises
    with ``bool()`` — ``live.is_position_ended``, and the Cypher twin
    ``coalesce(n.isClosed, false) <> false``, where ``1 <> false`` is TRUE — so
    an ``is True`` test here called a node ENDED-by-position a LIVE head and the
    emitted repair then targeted a node EP deliberately excludes.
    """
    state = _audit_4b_state()

    closed = state(_row(carrier_closed=1))
    assert closed["carrier_closed"] is True, closed["carrier_closed"]
    assert closed["carrier_terminal"] is True
    # The second hop is the same coercion, and it is a separate expression.
    successor_closed = state(_row(next_closed=1))
    assert successor_closed["next_closed"] is True
    assert successor_closed["next_terminal"] is True

    # Controls — the pin must not be satisfiable by always answering "ended".
    for falsy in (False, 0, None):
        live = state(_row(carrier_closed=falsy))
        assert live["carrier_closed"] is False, (falsy, live["carrier_closed"])
        assert live["carrier_terminal"] is False, falsy
    # ...and the OTHER two axes must still end a row on their own, so a fix that
    # neutralised the predicate instead of the coercion would also be caught.
    assert state(_row(carrier_closed=None, carrier_slot="terminal"))["carrier_terminal"] is True
    assert state(_row(carrier_closed=None, carrier_status="superseded"))["carrier_terminal"] is True


def test_the_coercion_is_the_published_one_not_a_paraphrase():
    """The row's own facts stay as measured: ``carrier_closed`` is a BOOL.

    ⛔ The row hands ``is_closed`` the **raw** local, deliberately — the shared
    predicate reads that argument with ``bool()`` itself, and ``audit.py``'s own
    note beside the row records that the earlier claim here ("handed a real
    bool", round-8 F3) was the wording that nothing made true. What the
    ``bool()`` in the fact does is normalise the PUBLISHED key, so a reader of
    the row cannot get the stored INTEGER's truthiness by accident. The two
    ``*_terminal`` assertions above therefore cover the PREDICATE's ``bool()``,
    not this coercion — and this test's ``isinstance`` checks red an ABSENT
    coercion (a passthrough), never a STRICT one: under ``is True`` both facts
    are still ``bool`` instances, so the row that reds it is
    ``test_a_stored_integer_marker_is_an_ending_in_the_audit_row``'s
    ``is True``/``is False`` fact assertions, not these.
    """
    state = _audit_4b_state()
    row = state(_row(carrier_closed=1, next_closed=0))
    assert isinstance(row["carrier_closed"], bool)
    assert isinstance(row["next_closed"], bool)
    # `outdated` keeps its STRICT test (a server-managed boolean, `live.py`): the
    # integer 1 must NOT read as outdated, which is what makes these two columns
    # different questions rather than one duplicated one. If this ever starts
    # answering True, the `bool()` above was replaced by a truthiness test and
    # the two axes have been conflated.
    assert state(_row(carrier_outdated=1))["carrier_outdated"] is False
    assert state(_row(next_outdated=1))["next_outdated"] is False


def test_a_fallback_hit_the_map_never_described_carries_neither_key(monkeypatch):
    """FAIL VALUE: ``isClosed: False`` stamped on a hit no state map described.

    #14796 (review round 10, nit): the fallback forwards the pair through
    ``st = state.get(r["id"]) or {}``, and that empty dict is exactly the "the
    batch read did not return this id" case — a page row the producer's own
    read missed. The PRIMARY path is ADDITIVE there and says so:
    ``SearchResult.to_dict`` emits ``isClosed``/``pipelineSlot`` only when the
    query projected them (``search_engine.py:2196-2199``). An unconditional
    ``r["isClosed"] = bool(st.get("isClosed", False))`` therefore stamps a key
    the primary path leaves out — a byte-different response for the same shape,
    which is the drift this whole block exists to prevent.

    Hermetic: the state map is stubbed EMPTY, so the pin is about the absence
    case alone (the sibling pin in ``test_time_aware_2520`` covers the
    forwarding itself).
    """
    from tortoise import search_engine
    from tortoise.sdk import _decorate_fallback_hits

    monkeypatch.setattr(search_engine, "fetch_point_epistemic_state",
                        lambda graph, ids: {})
    monkeypatch.setattr(search_engine, "subject_binding_available",
                        lambda graph: True)

    (hit,) = _decorate_fallback_hits([{"id": "unprojected"}], object())
    assert "isClosed" not in hit, hit
    assert "pipelineSlot" not in hit, hit
