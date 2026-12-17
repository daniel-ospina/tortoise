"""#2788 — `eventStatus` is an ingest marker, never a lifecycle word.

`_EVENT_HANDLED` (`tortoise/projection/entities.py`) omits `name` /
`eventStatus` / `createdAt`, so `_persist_extra_props` carries them onto the
Event node — a PROP lane. Nothing folds them back into Event state, but the
omission reads like a state surface, so this file pins the distinction the
issue asks for:

  * the typed commit path cannot populate the lane at all — `CommitEvent` is
    `extra="forbid"`, so none of the three is a supported commit field; and
  * the lane is not a projection-owned state surface — the three keys sit
    outside the consistency gate's comparison, and `eventStatus` is never a
    lifecycle word. Since #15147 `Event` **is** a `_STATUS_COMPARED_LABELS`
    member (`tortoise/consistency.py`): §4.5 declares the lifecycle `status`
    field, and `eventStatus` stays a different field no comparison reads. A
    writer-supplied `status` prop is **not inert**: `_promote_incident_operators`
    (`tortoise/sdk.py`, #7853) reads an Event endpoint's `status` as a live/draft
    gate (pinned by `tests/test_7853_confidence_label_propagation.py`).

ONTOLOGY §4.5 states the rule in prose — an `:Event` carries the lifecycle word
like every knowledge kind, and `eventStatus` is the ingest marker, never that
word. This file is its executable half.

Runnable (URI-less embedded):
  TORTOISE_TEST_CARVE_OUT=1 .venv/bin/python -m pytest \
      tests/test_event_state_carrier_2788.py -q
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest
from pydantic import ValidationError

from tortoise.commit_schema import CommitEvent
from tortoise.consistency import _ENTITY_BELIEF_FIELDS
from tortoise.projection.entities import (
    BELIEF_BOOL_PROPS,
    BELIEF_PROPS,
    _EntityHandlers,
)
from tortoise.sdk import TortoiseSDK

#: the three keys the projection's extras lane carries onto an Event node.
_PROP_LANE_KEYS = ("name", "eventStatus", "createdAt")


def _valid_commit_event(**overrides) -> CommitEvent:
    base = dict(
        id="ev_" + "a" * 32,
        eventKind="meeting",
        content="a dated occurrence",
        source_ref="src_1",
    )
    base.update(overrides)
    return CommitEvent(**base)


class TestCommitPathForbidsTheLane:
    """The typed commit path is the canonical Layer-1 contract. It cannot set
    any of the three (``extra="forbid"``), so the lane is reachable only from
    the untyped in-tree SDK/indexer writers — never from a commit client."""

    @pytest.mark.parametrize("key", _PROP_LANE_KEYS)
    def test_extra_forbid_rejects_the_key(self, key):
        with pytest.raises(ValidationError) as exc:
            _valid_commit_event(**{key: "completed"})
        assert exc.value.errors()[0]["type"] == "extra_forbidden"

    def test_the_declared_fields_still_validate(self):
        """Control: the base payload validates, so the rejects above are the
        ``extra="forbid"`` rule and not a malformed fixture."""
        assert _valid_commit_event().eventKind == "meeting"


class TestTheLaneIsAStateCarrier:
    """⛔ RENAMED BY #15147, AND THE INVERSION IS THE POINT (this class was
    ``TestTheLaneIsNotAStateCarrier``). #13100 read an ``:Event`` ``status`` as a
    prop the model disowned, refused at every write door; the owner REVERSED that
    on 2026-12-03 — a deliberation is one record whose planned / open / concluded
    / called-off states read through the same id — so the field IS
    projection-owned state now, and the door ENFORCES it (the four words plus the
    decision state table) instead of refusing it. What this class still pins, and
    still gets to pin, is the MECHANISM: the field rides the extras/props lane
    (the record's ``event`` table has no ``status`` column), never the creation
    field set — so a lenient door and a lying fold remain distinguishable.
    """

    def test_event_handled_omits_the_prop_lane_keys(self):
        """The omission IS the mechanism: ``_persist_extra_props`` skips
        ``_META_KEYS | _EVENT_HANDLED``, so a key absent here is carried onto
        the node."""
        for key in _PROP_LANE_KEYS:
            assert key not in _EntityHandlers._EVENT_HANDLED

    def test_the_record_table_has_no_event_status_column(self):
        """``status`` is projection-owned STATE that rides the props lane, and
        that is a SCHEMA fact, not a model one — the record's ``event`` table has
        no ``status`` column (``record_vector._STATUS_COLUMN["event"]`` answers
        the folded sentinel for exactly this reason), so there is nothing to put
        in a SQL predicate and the cage is applied from the journal fold.

        ⛔ REWRITTEN BY #15147: this used to be ``test_no_event_state_column_exists``
        and read the absence from ``_EVENT_HANDLED`` as "the projection declares
        no Event status". It declares one now (§4.5's ``status`` row). The absence
        from ``_EVENT_HANDLED`` still holds and still means something different:
        the field is not in the creation FIELD SET, it is carried by the extras
        lane — which is how a projection-owned Event field has to be stored at
        all. ``_promote_incident_operators`` (``tortoise/sdk.py``, #7853) still
        reads an Event endpoint's ``status`` as its live/draft gate, now from a
        supported state value rather than from a prop the model disowned.
        """
        assert "status" not in _EntityHandlers._EVENT_HANDLED
        assert "status" not in _ENTITY_BELIEF_FIELDS
        assert "eventStatus" not in _ENTITY_BELIEF_FIELDS

    def test_belief_surface_is_the_declared_pair(self):
        """Pin the fold's belief surface to its literal membership and to the
        two registries it is built from, so adding or trimming a belief prop
        moves an expectation instead of both sides of a set identity.

        (``set(_ENTITY_BELIEF_FIELDS) == set(BELIEF_PROPS) |
        set(BELIEF_BOOL_PROPS)`` is deliberately NOT asserted: the fold is
        DEFINED as that concatenation, so it holds for every input and can
        never fail. Pinning the literal names is the non-vacuous check.)
        """
        assert set(_ENTITY_BELIEF_FIELDS) == {
            "confidence",
            "posterior_alpha",
            "posterior_beta",
            "ep_conflict",
            "ep_support_pressure",
            "ep_attack_pressure",
            "lastDreamedAt",
            "outdated",
        }
        # The surface must still be the two declared registries: disjoint (a
        # key in both would be compared twice) and duplicate-free.
        assert set(BELIEF_PROPS).isdisjoint(BELIEF_BOOL_PROPS)
        assert len(_ENTITY_BELIEF_FIELDS) == len(set(_ENTITY_BELIEF_FIELDS))

    def test_event_status_lands_as_a_prop_and_no_state_is_folded(self):
        """Behavioural half: the lane IS reachable (an SDK-created Event node
        carries ``eventStatus``) and still yields no Event state — the node
        gets no ``status`` column, so ``create_event``'s
        ``eventStatus="pending"`` is an ingest marker, not a state read
        (``pending`` -> ``indexed``; the lifecycle-shaped ``scheduled`` word was
        retired by #13100)."""
        db = os.path.join(tempfile.mkdtemp(prefix="tortoise_2788_"), "t.db")
        sdk = TortoiseSDK(db)
        try:
            ev = sdk._create_event("Board review", "meeting")
            eid = ev.get("eventId") or ev.get("id")
            props = sdk._get_proj().g.ro_query(
                "MATCH (e:Event {eventId:$e}) RETURN properties(e)",
                params={"e": eid},
            ).result_set[0][0]
            assert props.get("eventStatus") == "pending"
            assert "status" not in props
        finally:
            sdk.close()
            shutil.rmtree(os.path.dirname(db), ignore_errors=True)

    def test_a_writer_supplied_lifecycle_word_is_stored_and_vetted(self):
        """The door ACCEPTS the four lifecycle words and STORES the one it is
        given; a word outside them is still refused.

        ⛔ FLIPPED BY #15147 — this test read ``…_is_refused`` and asserted the
        ValueError. The reversal is the owner's (recorded on #15147, with the
        ``OVERRIDES`` line that names #13100 and ``ONTOLOGY.md`` §4.5), so the
        refusal half moved to the VOCABULARY: ``status="scheduled"`` is refused
        (not a lifecycle word) while ``status="draft"`` lands on the node — and
        the pin's real subject, that the two fields stay distinguishable, is
        unchanged: ``eventStatus`` still reads ``pending`` beside it.
        """
        db = os.path.join(tempfile.mkdtemp(prefix="tortoise_2788_"), "t.db")
        sdk = TortoiseSDK(db)
        try:
            with pytest.raises(ValueError):
                sdk.create_entity(
                    "event", "StatusCarrier", eventKind="meeting",
                    status="scheduled")
            node = sdk.create_entity(
                "event", "StatusCarrier", eventKind="meeting",
                status="draft")["node"]
            eid = node.get("eventId") or node.get("id")
            props = sdk._get_proj().g.ro_query(
                "MATCH (e:Event {eventId:$e}) RETURN properties(e)",
                params={"e": eid},
            ).result_set[0][0]
            assert props.get("status") == "draft"
            assert props.get("eventStatus") == "pending"
            bare = sdk.create_entity(
                "event", "StatusCarrierBare", eventKind="meeting")["node"]
            bid = bare.get("eventId") or bare.get("id")
            bare_props = sdk._get_proj().g.ro_query(
                "MATCH (e:Event {eventId:$e}) RETURN properties(e)",
                params={"e": bid},
            ).result_set[0][0]
            assert "status" not in bare_props, (
                "an unstated word must stay ABSENT (it reads live), so a caller "
                "cannot tell a fabricated default from a written one")
            assert bare_props.get("eventStatus") == "pending"
        finally:
            sdk.close()
            shutil.rmtree(os.path.dirname(db), ignore_errors=True)
