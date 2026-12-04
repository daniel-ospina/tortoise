"""#11927 — a core kind can declare a change→state effect, and a fold can never
write a lifecycle ending.

Two gaps, one surface. Design of record:
``docs/plans/2026-11-11-goal-measurement-and-reasoning.md`` §5 (the decision is
declared, the plumbing is not) and §7 step 3; the model of record:
``docs/plans/2026-11-15-state-lifecycle-and-pipelines.md`` §2 (three questions,
one field each), §4.3 (a goal's outcome is not a stage), §8 (neither closing
fold may write a lifecycle ending).

**Gap 1 — a core kind could not declare at all.** A pack may not declare a core
kind (``pack_registry``'s ``objectKinds`` guard: *"already in canonical
vocabulary — no need to register (core owns it …)"*), and
``validate_status_decl`` correctly refuses a pack's
``statuses``/``folds``/``pipeline`` on a kind that is not in that pack's
``objectKinds`` — the fold would dispatch on ``acme:goal``, a kind that does not
exist. So ``goal``/``target``/``indicator`` were out of reach **by
construction**. ``status_folds.CORE_KIND_STATE_DECLS`` is the core-owned home for
that declaration, compiled through the SAME path a pack's kindDef takes.

**Gap 2 — the ending guard was documentation, not a gate.** A fold's target
writes raw Cypher (``projection/entities.py``: ``SET o.status = $status``) and
never asks the lifecycle write door, so ``folds: [{event: x, status:
deprecated}]`` validated clean and would permanently retire every Object of that
kind. The built-in folds avoided it only by having been WRITTEN that way (design
§8); nothing refused the next declaration. The validator now does.

Run (embedded carve-out)::

    TORTOISE_TEST_CARVE_OUT=1 .venv/bin/python -m pytest \\
        tests/test_core_state_decls_11927.py -q -p no:cacheprovider
"""
from __future__ import annotations

import contextlib
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest  # noqa: I001
from tortoise.lifecycle_vocabulary import (
    LIFECYCLE_ENDING_WORDS,
    is_lifecycle_ending,
)
from tortoise.pack_registry import (
    CANONICAL_OBJECT_KINDS,
    validate_core_kind_state_decls,
)
from tortoise.sdk import TortoiseSDK
from tortoise.status_folds import (
    CORE_KIND_STATE_DECLS,
    CORE_STATE_NAMESPACE,
    _spec_pipeline,
    build_status_fold_index,
    validate_core_state_decls,
    validate_status_decl,
)

#: The pipeline a core ``goal`` declaration uses in these tests. ⚠️ TEST DATA,
#: not a shipped decision: *which* stages a core kind's default pipeline ships
#: with is, by design, "a declaration to fill in, not a design question"
#: (lifecycle plan §9). The table ships EMPTY and these tests inject through the
#: public seam — the same way a future PR would add the real entry.
GOAL_PIPELINE = {
    "defaultStage": "pursuing",
    "stages": [
        {"id": "pursuing", "label": "Pursuing", "order": 0, "slot": "active"},
        {"id": "achieved", "label": "Achieved", "order": 1,
         "slot": "terminal", "outcome": "completed"},
    ],
}

GOAL_DECL = {
    "pipeline": GOAL_PIPELINE,
    "folds": [{"event": "review", "stage": "achieved"}],
}


def _fresh_sdk() -> TortoiseSDK:
    return TortoiseSDK(os.path.join(tempfile.mkdtemp(), "t.db"))


def _stage_state(sdk: TortoiseSDK, name: str):
    """``(pipelineStageId, pipelineSlot, isClosed)`` — the position axis."""
    rows = sdk._get_proj().g.query(
        "MATCH (o:Object {name:$n}) "
        "RETURN o.pipelineStageId, o.pipelineSlot, o.isClosed",
        params={"n": name}).result_set
    return tuple(rows[0]) if rows else (None, None, None)


def _object_status(sdk: TortoiseSDK, name: str):
    rows = sdk._get_proj().g.query(
        "MATCH (o:Object {name:$n}) RETURN o.status",
        params={"n": name}).result_set
    return rows[0][0] if rows else None


@contextlib.contextmanager
def _core_decl_table(table: dict):
    """Install ``table`` as the core declaration table for one block, then put
    the previous one back.

    ONE home for the save/restore: the table is process-global and the registry
    CACHES its compiled index, so both are reset on the way out — a leaked
    declaration would make every later test see a ``goal`` kind that owns its
    state. Written once rather than per-fixture because
    ``tools/sdk_privatise.py --check`` ratchets the number of untyped
    ``.update(`` receivers in this tree: a second copy of this block RAISED that
    count and reddened `surface-guard`, which is a red no pin can re-cut.
    """
    from tortoise.domain_loader import _get_registry

    reg = _get_registry()
    saved = dict(CORE_KIND_STATE_DECLS)
    CORE_KIND_STATE_DECLS.clear()
    CORE_KIND_STATE_DECLS.update(table)
    if reg is not None:
        reg._status_fold_index = None
    try:
        yield reg
    finally:
        CORE_KIND_STATE_DECLS.clear()
        CORE_KIND_STATE_DECLS.update(saved)
        if reg is not None:
            reg._status_fold_index = None


@pytest.fixture
def declared_goal():
    """Install a core ``goal`` declaration for one test, then put it back."""
    with _core_decl_table({"goal": GOAL_DECL}) as reg:
        yield reg


@pytest.fixture
def shipped_empty_decl_table():
    """Run one test against the SHIPPED state of the core declaration table.

    ``CORE_KIND_STATE_DECLS`` ships EMPTY (``status_folds``: which stages a core
    kind's default pipeline has is "a declaration to fill in, not a design
    question"). Every test that needs the table empty must say so, because it is
    process-global and another test may have installed a declaration.
    """
    with _core_decl_table({}) as reg:
        yield reg


# ── 1. A fold may never write a lifecycle ending (#11927) ────────────────


class TestFoldCannotWriteAnEnding:
    def _validate(self, spec: dict):
        return validate_status_decl(
            "tranche", spec, namespace="demo",
            declared_event_kinds={"disbursement"},
            declared_object_kinds={"tranche"})

    @pytest.mark.parametrize("ending", sorted(LIFECYCLE_ENDING_WORDS))
    def test_an_ending_target_is_refused(self, ending):
        """``deprecated`` and ``superseded`` are FINAL.

        ``superseded`` comes back only through a verb that writes the successor
        carriers (#12786); a fold supplies none and writes raw Cypher.
        """
        errors, _ = self._validate({
            "statuses": ["pending", ending],
            "folds": [{"event": "disbursement", "status": ending}]})
        assert any("LIFECYCLE ENDING" in e for e in errors), errors

    @pytest.mark.parametrize("spelling", [
        "archived", "retracted", "outdated", " Deprecated ", "SUPERSEDED",
    ])
    def test_every_spelling_of_an_ending_is_refused(self, spelling):
        """A synonym or the retired ``outdated`` lands on a row every reader
        treats as ended, so it is the same write under another spelling."""
        errors, _ = self._validate({
            "statuses": ["pending", spelling],
            "folds": [{"event": "disbursement", "status": spelling}]})
        assert any("LIFECYCLE ENDING" in e for e in errors), errors

    def test_the_refusal_names_a_writable_repair(self):
        """AX §5 — a refusal whose fix cannot be written manufactures a retry
        loop. The repair is the terminal STAGE, and it must be named."""
        errors, _ = self._validate({
            "statuses": ["pending", "deprecated"],
            "folds": [{"event": "disbursement", "status": "deprecated"}]})
        message = next(e for e in errors if "LIFECYCLE ENDING" in e)
        assert "terminal" in message.lower()
        assert "reopen" in message

    def test_a_promotion_target_is_still_accepted(self):
        """Parity control: ``draft``/``live`` are not endings, and a fold that
        promotes is legal (design §3.1's promotion row)."""
        errors, _ = self._validate({
            "statuses": ["draft", "live"],
            "folds": [{"event": "disbursement", "status": "live"}]})
        assert errors == []

    def test_a_stage_target_is_still_accepted(self):
        """Parity control: the POSITION axis is where an ending belongs — a
        terminal stage is reversible via ``advance_stage(..., reopen=True)``."""
        errors, _ = self._validate({
            "pipeline": {"stages": [
                {"id": "released", "label": "Released", "order": 0,
                 "slot": "terminal", "outcome": "completed"}]},
            "folds": [{"event": "disbursement", "stage": "released"}]})
        assert errors == []

    def test_a_pack_declaring_an_ending_fold_is_isolated(self):
        """The validator must be REACHED by the manifest load, not just by the
        unit above — otherwise the guard is a library function nobody calls."""
        from tortoise.pack_registry import PackRegistry

        raw = {
            "namespace": "demo", "name": "Demo", "tier": "free",
            "ontology": {
                "extends": "core",
                "objectKinds": ["tranche"], "eventKinds": ["disbursement"],
                "pointKinds": [], "documentKinds": [], "actionKinds": [],
                "kindDefs": {"tranche": {
                    "statuses": ["pending", "deprecated"],
                    "folds": [{"event": "disbursement",
                               "status": "deprecated"}]}},
            },
        }
        errors = PackRegistry("/tmp/nonexistent")._validate(raw)
        assert any("LIFECYCLE ENDING" in e for e in errors), errors

    @pytest.mark.parametrize("word,expected", [
        ("deprecated", True), ("superseded", True), ("archived", True),
        ("retracted", True), ("outdated", True), (" Superseded ", True),
        ("live", False), ("draft", False), ("released", False),
        ("", False), (None, False), (7, False),
    ])
    def test_ending_reader_is_total(self, word, expected):
        assert is_lifecycle_ending(word) is expected


# ── 2. The core-owned declaration surface (#11927) ───────────────────────


class TestCoreDeclarationValidation:
    def test_the_shipped_table_validates_clean(self):
        """The gate. The table is changed only by a code edit in
        ``status_folds``, so this assertion IS the load-time gate a manifest
        gets. ⛔ It is not the ONLY gate on the hot path: ``status_folds``
        imports ``pipeline.validate_pipeline_decl`` (``pipeline`` is not
        ``pack_registry``), so ``build_status_fold_index`` re-checks the
        ``pipeline`` leg itself and drops that AXIS when it is malformed — the
        whole entry is skipped only when there is no ``statuses`` axis to keep,
        because dropping a valid statuses axis would compile ``owns_state``
        false and hand the kind back to the connector fold.
        What it CANNOT re-check is every axis that needs the vocabularies here
        (kind ownership, fold events, fold statuses) — those live only in this
        assertion."""
        assert validate_core_kind_state_decls() == ([], [])

    def test_every_shipped_entry_is_a_core_object_kind(self):
        for kind in CORE_KIND_STATE_DECLS:
            assert kind in CANONICAL_OBJECT_KINDS, kind

    def test_a_declaration_on_a_core_kind_is_accepted(self):
        errors, warnings = validate_core_state_decls(
            {"goal": GOAL_DECL},
            declared_object_kinds=CANONICAL_OBJECT_KINDS,
            declared_event_kinds={"review"})
        assert errors == []
        assert warnings == []

    def test_a_declaration_on_a_pack_kind_is_refused(self):
        """The ownership question is symmetric: core may not declare a pack's
        kind, exactly as a pack may not declare a core one."""
        errors, _ = validate_core_state_decls(
            {"tranche": GOAL_DECL},
            declared_object_kinds=CANONICAL_OBJECT_KINDS,
            declared_event_kinds={"review"})
        assert any("objectKinds" in e for e in errors), errors

    def test_a_fold_event_must_be_core_owned(self):
        """The bound, stated rather than discovered: the connector vocabulary
        (``github.issue.closed``) is not core-owned and is reached through the
        built-in compatibility folds instead."""
        errors, _ = validate_core_state_decls(
            {"goal": {"pipeline": GOAL_PIPELINE, "folds": [
                {"event": "venture:disbursement", "stage": "achieved"}]}},
            declared_object_kinds=CANONICAL_OBJECT_KINDS,
            declared_event_kinds={"review"})
        assert any("event kind declared by this pack" in e
                   for e in errors), errors

    def test_the_ending_guard_applies_to_core_declarations_too(self):
        errors, _ = validate_core_state_decls(
            {"goal": {"statuses": ["live", "deprecated"], "folds": [
                {"event": "review", "status": "deprecated"}]}},
            declared_object_kinds=CANONICAL_OBJECT_KINDS,
            declared_event_kinds={"review"})
        assert any("LIFECYCLE ENDING" in e for e in errors), errors

    def test_a_non_map_table_is_a_diagnostic_not_a_crash(self):
        errors, _ = validate_core_state_decls(
            ["nope"],
            declared_object_kinds=CANONICAL_OBJECT_KINDS,
            declared_event_kinds={"review"})
        assert errors and "must be a map" in errors[0]

    def test_a_non_map_entry_is_a_diagnostic_not_a_crash(self):
        errors, _ = validate_core_state_decls(
            {"goal": ["nope"]},
            declared_object_kinds=CANONICAL_OBJECT_KINDS,
            declared_event_kinds={"review"})
        assert errors and "must be a map" in errors[0]

    def test_a_malformed_pipeline_is_refused_by_the_core_gate(self):
        """⛔ The gate's SECOND leg, and it is not optional.

        ``validate_status_decl`` only harvests stage ids, so it cannot see a
        stage that is missing ``label``/``order``/``slot``. The pack route
        validates the shape separately (``pack_registry._validate`` calls
        ``pipeline.validate_pipeline_decl``); the core route must too, or a bad
        declaration passes the gate and then raises ``KeyError: 'label'`` out of
        ``_pipeline_from_decl`` on the FIRST event write of that kind — a false
        PASS whose failure lands on a customer write instead of on the
        declaration. Measured before this leg existed: the gate answered
        ``([], [])`` and the event write raised.
        """
        for bad in (
            {"stages": [{"id": "achieved"}]},          # no label/order/slot
            {"stages": []},                            # no stages
            {"defaultStage": "nope", "stages": [
                {"id": "a", "label": "A", "order": 0, "slot": "active"}]},
            {"stages": [{"id": "a", "label": "A", "order": 0,
                          "slot": "not-a-slot"}]},
            # ⛔ NON-MAP values, and they must be here: the leg used to be
            # guarded on ``isinstance(spec.get("pipeline"), dict)``, so every
            # one of these answered ``([], [])`` — the SAME false PASS the leg
            # exists to close, one shape over, while the pack route
            # (``if "pipeline" in spec``) refused all three.
            "nope",
            [],
            None,
        ):
            errors, _ = validate_core_state_decls(
                {"goal": {"pipeline": bad}},
                declared_object_kinds=CANONICAL_OBJECT_KINDS,
                declared_event_kinds={"review"})
            assert errors, f"a malformed pipeline validated clean: {bad}"

    @pytest.mark.parametrize("also_a_status_axis", [True, False])
    def test_a_non_map_pipeline_is_refused_even_beside_a_valid_lifecycle(
            self, also_a_status_axis):
        """A valid ``statuses`` axis must not buy silence for a broken
        ``pipeline``: the two axes are validated independently, so the
        declaration still names the mistake."""
        spec = {"pipeline": "nope"}
        if also_a_status_axis:
            spec["statuses"] = ["draft", "live"]
        errors, _ = validate_core_state_decls(
            {"goal": spec},
            declared_object_kinds=CANONICAL_OBJECT_KINDS,
            declared_event_kinds={"review"})
        assert any("'pipeline' must be a map" in e for e in errors), errors


class TestCoreDeclarationCompiles:
    def test_a_core_declaration_owns_its_state_under_the_bare_spelling(self):
        """A core kind is stored BARE (``goal``), so ``owns_state`` must answer
        for that spelling — that is what suppresses the built-in connector
        fold for the kind (contract 2)."""
        idx = build_status_fold_index({}, core_decls={"goal": GOAL_DECL})
        assert idx.owns_state("goal")
        assert idx.owns_state("Goal")
        assert not idx.owns_state("pursuing")

    def test_the_dispatch_key_carries_both_spellings(self):
        """``core:`` is the engine's own alias for a core kind
        (``pack_registry.CORE_ALIASED_KINDS``), so a fold bound to
        ``core:goal`` must bind an Object stored as ``goal``."""
        idx = build_status_fold_index({}, core_decls={"goal": GOAL_DECL})
        assert idx.kind_forms_for(f"{CORE_STATE_NAMESPACE}:goal") == \
            [f"{CORE_STATE_NAMESPACE}:goal", "goal"]
        targets = idx.folds_for_event("review")
        assert [(t.kind, t.axis, t.target) for t in targets] == \
            [("core:goal", "stage", "achieved")]

    def test_the_pipeline_is_carried_on_the_index(self):
        idx = build_status_fold_index({}, core_decls={"goal": GOAL_DECL})
        assert idx.pipeline_for("core:goal") == GOAL_PIPELINE

    def test_the_build_never_raises_on_a_non_map_table(self):
        """Total on a half-loaded graph: the index builder degrades to "no core
        declarations" exactly as the pack readers degrade to "no lifecycle"."""
        for bad in ([], ("a",), "nope", 7):
            idx = build_status_fold_index({}, core_decls=bad)
            assert not idx.owns_state("goal")
            assert idx.by_event == {}

    def test_a_malformed_pipeline_is_SKIPPED_not_compiled(self):
        """⛔ FAIL-OPEN ON THE HOT PATH IS A CRASH, so this degrades instead.

        A stage missing ``label`` makes ``_pipeline_from_decl`` raise
        ``KeyError`` inside the projection's fold — on a CUSTOMER'S event write.
        The pack route never reaches that state because a pack with a manifest
        error is dropped at load; a core declaration has no load step, so the
        compile is where the refusal has to happen: declaring nothing is the
        safe degradation (the kind keeps the built-in connector fold).
        """
        bad = {"pipeline": {"stages": [{"id": "achieved"}]},
               "folds": [{"event": "review", "stage": "achieved"}]}
        idx = build_status_fold_index({}, core_decls={"goal": bad})
        assert not idx.owns_state("goal")
        assert idx.folds_for_event("review") == []
        assert idx.pipeline_for("core:goal") is None

    def test_a_malformed_pipeline_does_not_take_a_valid_statuses_axis_with_it(self):
        """⛔ THE REFUSAL MUST REFUSE ONE AXIS, NOT THE KIND'S STATE OWNERSHIP.

        A spec can declare BOTH axes (``statuses`` AND ``pipeline``), and the
        guard above refuses the malformed pipeline. Dropping the WHOLE entry is
        the tempting shape and it is WRONG: it compiles ``owns_state`` false for
        that kind, and a false ``owns_state`` is what hands the kind back to the
        built-in connector fold (``cache_projection`` reads it) — the silent
        re-labelling ``build_status_fold_index``'s own docstring forbids, reached
        by way of the guard meant to prevent a crash. The statuses axis is valid
        and independent, so it survives; only the pipeline is dropped, and a
        STAGE fold then refuses explicitly at apply time via
        ``apply_stage_fold``'s ``no-pipeline``.

        Measured on the pre-fix compile: ``owns_state('goal')`` was ``False``
        and ``statuses_for('core:goal')`` was ``()`` — the kind silently fell
        back to the connector fold it had declared state against.
        """
        both = {"statuses": ["draft", "live"],
                "pipeline": {"stages": [{"id": "achieved"}]}}
        idx = build_status_fold_index({}, core_decls={"goal": both})
        assert idx.owns_state("goal"), (
            "the statuses axis was valid, so the kind still declares a state "
            "surface; a false owns_state hands it to the connector fold")
        assert idx.statuses_for("core:goal") == ("draft", "live")
        assert idx.pipeline_for("core:goal") is None, (
            "the malformed pipeline must not be compiled onto the index")

    @pytest.mark.parametrize("non_map", ["nope", [], None, 7])
    def test_a_non_map_pipeline_degrades_instead_of_raising(self, non_map):
        """The other half of the same contract, and it must not be a crash
        either: the builder FAILS CLOSED on a non-map ``pipeline`` — it skips
        the entry rather than raising — so the kind declares no state and the
        index answers ``None`` on a half-loaded table. The gate above is what
        NAMES the mistake (``validate_core_state_decls``); this is the hot-path
        totality that keeps a write from raising.

        ⛔ AND THE MECHANISM IS PINNED IN THE SAME ROW, because it is the half
        that can FAIL — and the guard that produces the outcome is NOT the one
        an earlier cut of this docstring named. A non-map ``pipeline`` never
        reaches the malformed-pipeline arm at all: ``_spec_pipeline`` degrades
        it to ``None``, so ``_spec_declares_state`` answers ``False`` and the
        entry is skipped at the ``if not _spec_declares_state(spec): continue``
        ABOVE that arm — before any compile, not "compiled empty". Measured,
        which is why the sentence is written this way: replacing the
        malformed-pipeline arm's ``continue`` with a ``raise`` leaves this row
        GREEN (4 passed — the arm is unreachable here), while replacing the
        ``_spec_declares_state`` ``continue`` with a ``raise`` reds all four
        params (4 failed). The degradation is asserted below too, because it is
        the mechanism the skip rests on and it is directly falsifiable:
        ``_spec_pipeline`` returning the raw value reds this row on THREE of
        its four params (the ``None`` param is indistinguishable from the
        degraded value), so that count is measured rather than assumed.
        """
        assert _spec_pipeline({"pipeline": non_map}) is None, (
            "a non-map pipeline must degrade to 'no pipeline' — this is the "
            "half of the contract the builder's totality rests on")
        idx = build_status_fold_index({}, core_decls={"goal": {"pipeline": non_map}})
        assert not idx.owns_state("goal")
        assert idx.pipeline_for("core:goal") is None

    def test_an_empty_table_changes_nothing(self):
        """Parity control for the shipped state: with no core declaration the
        index is exactly what packs compile, and no core kind owns state."""
        idx = build_status_fold_index({})
        assert not idx.owns_state("goal")
        assert idx.by_event == {}
        assert idx.pipeline_for("core:goal") is None

    def test_a_core_declaration_does_not_disturb_pack_kinds(self):
        class _Pack:
            def __init__(self) -> None:
                self.object_kinds = ["thing"]
                self.kind_defs = {"thing": {"pipeline": {
                    "stages": [{"id": "done", "label": "Done", "order": 0,
                                "slot": "terminal", "outcome": "completed"}]},
                    "folds": [{"event": "thingDone", "stage": "done"}]}}

        idx = build_status_fold_index({"a": _Pack()},
                                      core_decls={"goal": GOAL_DECL})
        assert idx.owns_state("a:thing")
        assert [(t.kind, t.target) for t in idx.folds_for_event("thingDone")] \
            == [("a:thing", "done")]
        assert idx.owns_state("goal")


# ── 3. End to end: a core kind's declared effect fires and is reversible ──


class TestCoreDeclarationEndToEnd:
    def test_a_core_kind_declares_a_fold_onto_a_terminal_stage(
            self, declared_goal):
        """THE CAPABILITY #11927 ASKS FOR: a core kind (`goal`) declares what
        state a change produces, with no pack in the loop."""
        sdk = _fresh_sdk()
        try:
            sdk.create_entity("object", "G1", objectKind="goal")
            sdk._create_event("quarterly review", "review", object="G1")
            assert _stage_state(sdk, "G1") == ("achieved", "terminal", True)
            # A fold moves POSITION: it writes no lifecycle word at all.
            assert _object_status(sdk, "G1") is None
        finally:
            sdk.close()

    def test_the_terminal_stage_is_reversible_on_a_core_kind(self,
                                                             declared_goal):
        """`deprecated` is final; a terminal stage is not. This is the whole
        reason a fold's ending target is refused and a stage target is not —
        and it only works because ``advance_stage`` binds the ``core:goal``
        spelling to an Object stored as ``goal`` (#11927)."""
        from tortoise.pipeline import advance_stage

        sdk = _fresh_sdk()
        try:
            sdk.create_entity("object", "G2", objectKind="goal")
            sdk._create_event("review", "review", object="G2")
            assert _stage_state(sdk, "G2")[0] == "achieved"

            move = advance_stage(sdk, "G2", "core:goal", "pursuing",
                                 reopen=True, reason="reopened in review")
            assert move.applied is True, move.reason
            assert _stage_state(sdk, "G2") == ("pursuing", "active", False)
        finally:
            sdk.close()

    def test_the_bare_pipeline_key_also_reaches_the_declaration(
            self, declared_goal):
        """A caller most naturally types the bare kind; the lookup accepts both
        spellings (``_core_declared_pipeline``), so the reopen route does not
        depend on knowing the engine's alias."""
        from tortoise.pipeline import advance_stage

        sdk = _fresh_sdk()
        try:
            sdk.create_entity("object", "G3", objectKind="goal")
            sdk._create_event("review", "review", object="G3")
            move = advance_stage(sdk, "G3", "goal", "pursuing", reopen=True)
            assert move.applied is True, move.reason
        finally:
            sdk.close()

    def test_a_connector_event_cannot_relabel_a_core_kinds_declared_state(
            self, declared_goal):
        """Contract 2 for a core kind: owning the state surface keeps the
        built-in connector fold away, exactly as it does for a pack kind."""
        sdk = _fresh_sdk()
        try:
            sdk.create_entity("object", "G4", objectKind="goal")
            sdk._create_event("closed", "github.issue.closed", object="G4")
            assert _stage_state(sdk, "G4") == (None, None, None)
            assert _object_status(sdk, "G4") is None
        finally:
            sdk.close()


# ── 4. The kind binding accepts the engine's own `core:` alias ────────────


class TestCoreKindBinding:
    @pytest.mark.parametrize("a,b,expected", [
        ("goal", "core:goal", True),
        ("core:goal", "goal", True),
        ("goal", "goal", True),
        ("venture:tranche", "venture:tranche", True),
        # A pack kind keeps its namespace, at BOTH spellings: one pack's
        # pipeline can never bind another kind through the alias.
        ("venture:tranche", "core:tranche", False),
        ("core:tranche", "venture:tranche", False),
        ("goal", "target", False),
        # ⛔ THE LEGS' OWN EQUALITY GUARDS, one pair each (#15215 review round 5).
        # Without these two rows neither guard is pinned: the pack-kind grid at
        # the bottom of the next test reds only on the VOCABULARY bound, so
        # deleting leg 1's ``prefixed[len(prefix):].lower() != bare.lower()`` or
        # leg 3's ``stripped.lower() != b[len(prefix):].lower()`` left the whole
        # file green — measured — and leg 3's deletion let a row stored
        # ``core:goal`` be advanced through ``core:target`` end to end.
        ("goal", "core:target", False),
        ("core:goal", "target", False),
        ("core:goal", "core:target", False),
        ("core:target", "core:goal", False),
        # ⛔ THE MIXED-CASE PAIRS (#15213). The diagonal — each spelling against
        # the ``core:`` form of ITSELF — passes while these answer False, which
        # is how the equality half of the fold shipped case-sensitive.
        ("WorkItem", "core:workitem", True),
        ("core:workitem", "WorkItem", True),
        ("workitem", "core:WorkItem", True),
        ("core:WorkItem", "workitem", True),
        # The prefixed↔prefixed leg: the pair a row STORED ``core:WorkItem`` hits
        # when it is advanced under this module's ``core:workitem`` key.
        ("core:WorkItem", "core:workitem", True),
        ("core:workitem", "core:WorkItem", True),
        # The bare↔bare casing leg, bounded the same way.
        ("WorkItem", "workitem", True),
        ("workitem", "WorkItem", True),
        # …and the bound held in both new legs: a pack kind is not a member
        # under any casing, bare or prefixed.
        ("Tranche", "tranche", False),
        ("core:tranche", "core:Tranche", False),
    ])
    def test_same_kind(self, a, b, expected):
        from tortoise.pipeline import _same_kind

        # No declaration fixture: the alias is a property of the CORE KIND
        # VOCABULARY, not of the declaration table (see the test below).
        assert _same_kind(a, b) is expected

    def test_the_alias_is_bounded_by_the_core_kind_vocabulary(self,
                                                              shipped_empty_decl_table):
        """⛔ Without the bound, ``tranche`` == ``core:tranche`` — and a bare
        spelling is a FIRST-CLASS stored form of a pack kind (the fold index is
        form-widened), so the key ``core:tranche`` would bind a venture Object,
        stamp ``pipelineStageKey='core:tranche'``, and permanently inert that
        kind's own folds (they resolve as ``cross-pipeline`` afterwards).

        The bounded rule: a bare/``core:`` pair is ONE kind only when the bare
        name IS a core kind — ``pack_registry.CORE_ALIASED_KINDS``, the set the
        registry registers ``k ≡ core:k`` for.

        ⛔ ``shipped_empty_decl_table`` is the whole point of this test. Bounding
        the alias on a core DECLARATION instead asked "does this kind have a
        pipeline", a different question, and since the table ships EMPTY that
        made the alias 0 kinds wide: ``advance_stage(<goal>, 'core:goal', …,
        declared=…)`` raised ``pipeline 'core:goal' does not apply to …`` on the
        ``declared=`` and graph-override routes, which serve a pipeline the table
        never saw. That regression is pinned end to end in
        ``test_a_core_kind_binds_under_the_core_spelling_with_no_declaration``.
        """
        from tortoise.pipeline import _same_kind

        assert CORE_KIND_STATE_DECLS == {}, "the shipped table must be empty here"
        # Core kinds: the alias holds with NOTHING declared — under BOTH casings.
        # ⛔ The registry spells a core kind ``WorkItem``; an Object stores the
        # extractor's bare LOWERCASE mint (``workitem``) and this module's
        # connector key is the lowercase ``core:workitem``. Pinning only the
        # registry casing let a case-sensitive membership ship: the alias
        # answered ``False`` for the one core kind that ships a pipeline, so
        # ``advance_stage(sdk, 'W1', 'core:workitem', …)`` raised where it
        # applied on main. Both spellings are pinned, per kind and per direction.
        for kind in ("goal", "target", "indicator", "deployment", "WorkItem"):
            for spelling in {kind, kind.lower()}:
                assert _same_kind(spelling, f"core:{spelling}") is True, spelling
                assert _same_kind(f"core:{spelling}", spelling) is True, spelling
        # ⛔ THE WHOLE GRID, not the diagonal (#15213). The diagonal above stayed
        # green while the MIXED pair answered False, so the defect the fold
        # exists for was untested. All four stored forms of a core kind name ONE
        # kind, in every direction they can be compared: bare↔bare casing,
        # bare↔prefixed alias, and prefixed↔prefixed.
        # ⛔ THE KIND LIST CARRIES MIXED-CASE MEMBERS ON PURPOSE. For an
        # all-lowercase kind (``goal``) the four forms collapse to TWO distinct
        # strings — ``kind == kind.lower()`` and ``core:kind == core:kind.lower()``
        # — so an all-lowercase kind exercises a 2x2 grid, and a mutation that
        # broke only the casing legs would still be caught by ``WorkItem``
        # alone. ``AgentSession``/``Project``/``Subject`` are mixed-case members of
        # ``CORE_ALIASED_KINDS``, so with them the grid is a true 4x4 for FOUR of
        # the eight kinds below; the all-lowercase ones are kept because they are
        # the spellings the extractor actually mints.
        # ⛔ A 4x4 IS STILL ONE KIND'S FORMS, so it cannot pin an equality guard
        # BETWEEN two kinds — ``test_same_kind``'s cross-kind rows do that.
        for kind in ("goal", "target", "indicator", "deployment", "WorkItem",
                     "AgentSession", "Project", "Subject"):
            forms = (kind, kind.lower(), f"core:{kind}", f"core:{kind.lower()}")
            for left in forms:
                for right in forms:
                    assert _same_kind(left, right) is True, (left, right)
        # The vocabulary a row is actually stored with: the extractor mints
        # ``workitem``, and the connector pipeline key is ``core:workitem``.
        assert _same_kind("workitem", "core:workitem") is True
        assert _same_kind("core:workitem", "workitem") is True
        # Pack kinds: a bare spelling is a stored form of the PACK kind, so the
        # core spelling of the same name is a DIFFERENT kind.
        for kind in ("tranche", "investment", "contract"):
            assert _same_kind(kind, f"core:{kind}") is False, kind
            assert _same_kind(f"core:{kind}", kind) is False, kind
        # ⛔ …and the same bound holds under EVERY casing, in each of the three
        # legs the fold now covers — bare↔bare, bare↔prefixed, prefixed↔prefixed.
        # A pack kind is never a member of ``CORE_ALIASED_KINDS``, so no casing
        # of it can be admitted (#15213).
        for kind in ("tranche", "investment", "contract"):
            forms = (kind, kind.title(), kind.upper(),
                     f"core:{kind}", f"core:{kind.title()}")
            for left in forms:
                for right in forms:
                    if left == right:
                        continue
                    assert _same_kind(left, right) is False, (left, right)

    def test_a_core_kind_binds_under_the_core_spelling_with_no_declaration(
            self, shipped_empty_decl_table):
        """``declared=`` wins over the table (``advance_stage``'s own docstring),
        so the alias must not be conditional on a declaration.

        Measured before the fix at the reviewed head: this exact call raised
        ``ValueError: pipeline 'core:goal' does not apply to 'G9': its kind is
        'goal'`` — while the same call applied on ``main``. A pipeline key is the
        NAMESPACED kind (#2767), and ``core:goal`` is that spelling for a core
        kind, so refusing it strands the reopen route the alias exists for.
        """
        from tortoise.pipeline import advance_stage

        assert CORE_KIND_STATE_DECLS == {}, "the shipped table must be empty here"
        sdk = _fresh_sdk()
        try:
            sdk.create_entity("object", "G9", objectKind="goal")
            move = advance_stage(sdk, "G9", "core:goal", "achieved",
                                 declared=GOAL_PIPELINE)
            assert move.applied is True, move.reason
            assert _stage_state(sdk, "G9")[0] == "achieved"
        finally:
            sdk.close()

    def test_a_persisted_noncanonical_key_costs_the_table_lookup(
            self, declared_goal):
        """The BINDING folds; the LOOKUP does not — the other half of the
        docstring's "the persisted key is the caller's" sentence, pinned so the
        limitation cannot be read back as a guarantee.

        ``advance_stage`` stamps the caller's ``pipeline_key`` verbatim on the
        ``declared=`` and graph-override routes, while ``_core_declared_pipeline``
        reads ``CORE_KIND_STATE_DECLS`` case-SENSITIVELY. So the row is ADMITTED
        and stamped ``'Goal'``, and the very next declared-less move under that
        same spelling fails closed with ``no pipeline is configured`` while
        ``'goal'`` applies. Measured on this head before it was written down; if
        a future change makes the declared-less move apply, that is a widening
        and should meet this pin rather than happen silently.
        """
        from tortoise.pipeline import advance_stage

        sdk = _fresh_sdk()
        try:
            sdk.create_entity("object", "G7", objectKind="goal")
            stamped = advance_stage(sdk, "G7", "Goal", "achieved",
                                    declared=GOAL_PIPELINE)
            assert stamped.applied is True, stamped.reason
            rows = sdk._get_proj().g.query(
                "MATCH (o:Object {name:'G7'}) RETURN o.pipelineStageKey"
            ).result_set
            assert rows[0][0] == "Goal", "the caller's spelling is what is stored"

            # The table's own spelling reaches the declaration ...
            sdk.create_entity("object", "G8", objectKind="goal")
            assert advance_stage(sdk, "G8", "goal", "achieved").applied is True

            # ... and the persisted non-canonical one does not.
            sdk.create_entity("object", "G10", objectKind="goal")
            with pytest.raises(ValueError, match="no pipeline is configured"):
                advance_stage(sdk, "G10", "Goal", "achieved")
        finally:
            sdk.close()

    def test_a_pack_kind_is_not_bindable_under_a_core_spelling(
            self, shipped_empty_decl_table):
        """The bound's other half, end to end: the alias must not let
        ``core:tranche`` bind a ``tranche`` Object, or that Object's declared
        folds go silently inert (``cross-pipeline``).

        ⛔ THE OBJECT IS STORED WITH THE **BARE** SPELLING, and that is what makes
        this a pin rather than decoration. A bare spelling is a FIRST-CLASS
        stored form of a pack kind (``status_folds`` registers
        ``venture:tranche`` AND ``tranche``), and it is exactly the vector the
        alias can reach: ``_same_kind('tranche', 'core:tranche')`` is the pair
        the bound decides.

        The NAMESPACED form (``venture:tranche`` vs ``core:tranche``) was already
        refused on ``main`` by the pre-existing ``':‘ not in bare`` guard, so
        pinning only that spelling pins nothing this diff can break: it stays
        green under every mutation of the bound. Measured — under an unbounded
        alias this test reports ``DID NOT RAISE``; the namespaced variant stayed
        green. Both spellings are asserted below, for that reason.
        """
        from tortoise.pipeline import advance_stage

        sdk = _fresh_sdk()
        try:
            # BARE stored spelling — the aliasable vector.
            sdk.create_entity("object", "T8", objectKind="tranche")
            with pytest.raises(ValueError, match="does not apply to"):
                advance_stage(sdk, "T8", "core:tranche", "active",
                              declared=GOAL_PIPELINE)
            # NAMESPACED stored spelling — already safe, kept as the second half.
            sdk.create_entity("object", "T9", objectKind="venture:tranche")
            with pytest.raises(ValueError, match="does not apply to"):
                advance_stage(sdk, "T9", "core:tranche", "active",
                              declared=GOAL_PIPELINE)
        finally:
            sdk.close()

    def test_a_row_stored_prefixed_binds_under_the_connector_key(
            self, shipped_empty_decl_table):
        """⛔ THE PREFIXED↔PREFIXED LEG, end to end (#15213 acceptance 3).

        ``core:WorkItem`` is the dominant PREFIXED spelling of ``WorkItem`` —
        #5202's production census counts **159** of them, against 8 for the
        off-vocabulary ``core:workItem`` — and this module's own connector key is
        the lowercase ``core:workitem``. That census itemises 6 of its 59 kinds and
        never counts the bare ``workitem`` mint, so it cannot rank the bare form;
        what it does establish is that the canonical prefixed spelling dominates
        the off-vocabulary one, which is the population that was refused. Both
        operands carry the ``core:`` prefix, so the alias loop (whose
        ``":" not in bare`` guard
        exists to keep a NAMESPACED operand from being read as a bare name)
        matched NEITHER orientation and the pair answered False: a row carrying
        that spelling with no ``pipelineStageKey`` yet was refused with
        ``pipeline 'core:workitem' does not apply``. ⛔ NOT every such row was:
        a row the built-in connector fold ALREADY stamped ``core:workitem`` is
        admitted by ``_binds_core_work_item``, so the refusal is the UNSTAMPED
        route. Measured on ``82abff163863`` — the stamped row applied, the
        unstamped one raised — which is also why the census above cannot say how
        many rows took which route: it counts ``objectKind`` only.

        Measured on ``82abff163863``: this exact call raised. The BARE stored
        spelling is already pinned by
        ``test_a_core_kind_binds_under_the_core_spelling_with_no_declaration``;
        this pins the other stored form of the same kind, which that test cannot
        reach.
        """
        from tortoise.pipeline import advance_stage

        sdk = _fresh_sdk()
        try:
            sdk.create_entity("object", "W7", objectKind="core:WorkItem")
            move = advance_stage(sdk, "W7", "core:workitem", "in_progress")
            assert move.applied is True, move.reason
            assert _stage_state(sdk, "W7")[0] == "in_progress"
        finally:
            sdk.close()

    def test_core_pipeline_lookup_resolves_both_spellings(self, declared_goal):
        from tortoise.pipeline import _core_declared_pipeline

        assert _core_declared_pipeline("core:goal") == GOAL_PIPELINE
        assert _core_declared_pipeline("goal") == GOAL_PIPELINE
        assert _core_declared_pipeline("core:target") is None
