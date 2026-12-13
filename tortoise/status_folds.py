"""Pack-declared Object status folds (#2729) — THE ONE HOME of the
``event kind → Object.status`` vocabulary.

Before this module the fold lived as a hand-typed ``if/elif`` in
``projection/entities.py`` (``github.issue.open``/``reopened`` →
``in_progress``; ``github.issue.closed``/``pm:cardCompleted`` →
``completed``), so a domain pack could not declare *its own* kind's status
vocabulary or the event→status rules that update it. Meeting/venture lifecycle
events (an action item completed, a tranche released, a condition met) had no
way to move state without an engine edit — the defect #2729 exists to remove.

The declaration surface is per-kind, in the pack manifest::

    ontology:
      kindDefs:
        tranche:
          statuses: [pending, conditions-met, released, denied]
          folds:
            - event: disbursement      # this pack's local event kind
              status: released

Three contracts this module owns:

1. **The declaration is a closed vocabulary.** A fold's ``status`` must be one
   of the kind's declared ``statuses``; ``statuses`` must be a non-empty list
   of unique non-blank strings; a fold's ``event`` must be an event kind THIS
   pack declares (bare local name or ``self_ns:local``). An unknown status or
   an orphan event is a manifest-validation ERROR — the pack is isolated, the
   same contract every other kindDef field already carries.

2. **A kind that declares a lifecycle OWNS its state.** The built-in connector
   folds are retained verbatim (``BUILTIN_CONNECTOR_FOLDS``) as a
   compatibility pack, but they do NOT apply to an Object whose ``objectKind``
   is a pack-declared lifecycle kind. This is the structural fix for the
   collision the #2725 conflict check found: ``open`` folds to ``in_progress``
   and ``closed`` to ``completed`` in the connector vocabulary, so a new kind
   declaring ``open``/``closed`` for its own lifecycle would otherwise
   silently inherit connector semantics — one word, two incompatible
   lifecycles. Dispatch is on the NAMESPACED kind (``venture:tranche``), so
   two packs declaring the same bare kind name do not collide for an Object
   whose ``objectKind`` carries the namespace — but the lookup and the
   ownership guard are additionally **case-folded and form-widened**
   (``venture:tranche`` and bare ``tranche``), because the write gate admits
   both spellings and the extraction commit strips the namespace. A
   **bare**-spelled ``objectKind`` therefore matches BOTH packs when two of
   them declare a lifecycle for one bare kind name, and the last declaring
   pack's fold wins (the stored value carries no namespace, so the
   namespaced dispatch key cannot resolve it). `bare_lifecycle_kind_collisions`
   detects that case at load and ``PackRegistry`` records it on
   ``lifecycle_warnings`` rather than leaving the ambiguity silent.

3. **The overlap is DETECTED, not silent.** When a declared ``statuses`` list
   contains a word the shared connector vocabulary also uses (``open``,
   ``closed``, ``active``, ``pending``, ``in_progress``, ``completed``) the
   registry records an explicit warning
   (``PackRegistry.lifecycle_warnings``) naming the colliding words. It is a
   WARNING, not an error: an owner-approved pack (the venture pack's
   ``fundingAgreement`` uses ``active``/``closed``) legitimately reuses the
   spelling with a different meaning, and contract 2 already makes the write
   safe — what is left is reader confusion, which must be visible rather than
   silent.

4. **A fold never writes a lifecycle ENDING.** (#11927) ``deprecated`` and
   ``superseded`` are final — nothing clears them — while a fold is an
   automatic write that no verb has to agree to, and it does not even pass
   through the lifecycle write door (the live arm is raw Cypher). So a fold's
   ``status`` target may promote (``draft`` → ``live``) but may never be an
   ending, or a spelling that maps to one (``archived`` / ``retracted`` /
   ``outdated``). A reversible close belongs on the POSITION axis: a
   ``terminal``-slot stage, which ``advance_stage(..., reopen=True)`` clears.
   `lifecycle_vocabulary.is_lifecycle_ending` is the one reader of that
   question.

5. **A CORE kind declares in core, not in a pack.** (#11927) A pack may not
   declare a core kind, so ``CORE_KIND_STATE_DECLS`` is the core-owned home for
   the same declaration shape, compiled through the same
   :func:`_compile_state_surface` under the ``core:<kind>`` alias. The table is
   deliberately EMPTY here — which stages a core kind's pipeline ships with is a
   declaration to fill in, not a design question (lifecycle plan §9).

This module imports nothing from ``pack_registry`` (which imports IT), so the
dependency is one-directional and cycle-free. That is also why the core table's
VALIDATION lives in ``pack_registry.validate_core_kind_state_decls``: the two
vocabularies it is checked against (``CANONICAL_OBJECT_KINDS``,
``CANONICAL_EVENT_KINDS``) are declared there.
"""
from __future__ import annotations

import logging
from typing import NamedTuple

from .lifecycle_vocabulary import is_lifecycle_ending
from .pipeline import (
    CORE_WORK_ITEM_PIPELINE as _CORE_WORK_ITEM_PIPELINE,
)
from .pipeline import (
    CORE_WORK_ITEM_PIPELINE_KEY as _CORE_WORK_ITEM_PIPELINE_KEY,
)
from .pipeline import validate_pipeline_decl as _validate_pipeline_decl

log = logging.getLogger(__name__)

#: The connector compatibility pack. Retained verbatim as a BUILT-IN (open
#: decision (c) on #2729: "whether pack-less graphs keep built-in github/pm
#: folds as a compatibility pack" — yes) so a graph with no lifecycle-declaring
#: pack behaves byte-for-byte as before. The two ``pm:`` keys are the LEGACY
#: pre-namespacing spellings that still live in old journals and are replayed
#: on every rebuild (``tortoise/migrate_kinds.py`` maps ``cardCompleted`` →
#: ``pm:cardCompleted``); ``cardCompleted`` is deliberately NOT in the
#: project-management pack's ``eventKinds``, so this map is the only home that
#: keeps those graphs folding — which is why the orphan lint below exempts
#: built-ins rather than requiring them to be declared.
BUILTIN_CONNECTOR_FOLDS: dict[str, str] = {
    "pm:cardCreated": "in_progress",
    "github.issue.open": "in_progress",
    "github.issue.reopened": "in_progress",
    "pm:cardCompleted": "done",
    "github.issue.closed": "done",
}

#: ⛔ #11824 S0 — THESE ARE **STAGES**, NOT STATUSES. The map above used to
#: write ``in_progress`` / ``completed`` as ``Object.status``, which the
#: four-word lifecycle axis can no longer hold (they are POSITION words: design
#: §3.2). Each value is now a stage id of
#: ``pipeline.CORE_WORK_ITEM_PIPELINE``, and the fold advances the stage through
#: ``pipeline.apply_stage_fold`` — so the words keep their meaning, on the axis
#: they belong to, and the reason the old targets had to move is recorded in
#: that declaration's own comment.
#:
#: ⚠️ The two CLOSING folds target a **terminal stage** and never a lifecycle
#: ending, and that is load-bearing rather than tidy: a `deprecated` ending is
#:  final — no verb clears it (the one recoverable exception is an
#: Object/Subject `superseded` whose write clears every carrier) — while a
#: terminal STAGE is cleared by ``advance_stage(..., reopen=True)``. A closed
#: issue has no successor, so its fold target would have been `deprecated` and
#: an old issue closed at import would have been retired with no way back.
#: The reopen path is exactly ``github.issue.reopened`` below.
#:
#: ⛔ #13143 review finding 5 (P3) — THE READER-SIDE CONSEQUENCE, STATED AND
#: MEASURED (it was previously silent). ``live._terminal_excluded`` composes the
#: position axis unconditionally (#13034), so a row these folds move to ``done`` /
#: ``cancelled`` now reads as **ENDED** on every recall/search leg, where
#: pre-S0's ``status='completed'`` was NOT a terminal word
#: (``commit_ops.OBJECT_TERMINAL_STATUSES`` never contained it) and the row
#: stayed current. So a ``pm:cardCompleted`` / ``github.issue.closed`` folded
#: after S0 disappears from ``recall_state`` and the search legs that read the
#: same predicate — a behaviour change this slice did not previously announce.
#:
#: That is the RECORDED DECISION, not an accident: plan §6
#: (``docs/plans/2026-11-15-state-lifecycle-and-pipelines.md``) rules *"the
#: state is the determinant; the call is the option"* — whether a record ENDED
#: is answered by its lifecycle word **or the position axis**, and a read may
#: choose *whether* it wants ended records, never which words mean ended. The
#: plan's own terminal-stage row (§10) is what puts these folds on that axis.
#: ⛔ Do NOT "fix" this by exempting the fold population in a reader: the
#: position axis is deliberately NOT part of the reader's family seam, and
#: ``live._terminal_excluded`` says so — *"it may not opt out of the position
#: axis, which is why there is no ``include_position_axis`` switch to wire by
#: mistake"* (#13034, design §6). Making these rows stay current would make a
#: filter disagree with the state, which is the one thing §6 forbids; the route
#: to a different answer is a reopen of #13034, not a reader carve-out.
#:
#: Pinned so the disclosure cannot drift back to silence:
#: ``tests/test_status_folds_2729.py::test_a_folded_terminal_stage_reads_as_ended
#: _on_the_currency_leg`` asserts BOTH halves — the fold lands terminal, and the
#: shared currency predicate then excludes the row.
BUILTIN_CONNECTOR_REOPENS: frozenset[str] = frozenset({"github.issue.reopened"})

#: The declared pipeline the built-in folds advance — the CORE default (a
#: built-in fold fires on an Object of any kind that declares no lifecycle of
#: its own, so there is no pack to declare it for them; design §4.2).
BUILTIN_CONNECTOR_PIPELINE_KEY: str = _CORE_WORK_ITEM_PIPELINE_KEY
BUILTIN_CONNECTOR_PIPELINE: dict = _CORE_WORK_ITEM_PIPELINE

#: Status words the connector/shared vocabulary already spells. A pack may
#: declare them, but the registry must say so.
#: ⚠️ #11824 S0: ``in_progress``/``completed`` are NO LONGER written as a status
#: by the built-in fold — they are stage ids of ``CORE_WORK_ITEM_PIPELINE``. They
#: stay in this set because it answers a DIFFERENT question: "which words does an
#: external connector already use for state, so a pack declaring one is not a
#: surprise?" A migrated kind puts them on the stage axis; this set is about
#: collision detection (#2725), not about what is writable.
SHARED_CONNECTOR_STATUS_WORDS: frozenset[str] = frozenset({
    "open", "closed", "active", "pending", "in_progress", "completed",
})

#: The only keys a ``folds[]`` entry may carry.
#: #11824 S0: ``stage`` joins them — a fold's target moved onto the POSITION
#: axis, because a pack's own words are that kind's pipeline stages (design
#: §4.2) and ``status`` is the closed four-word LIFECYCLE axis
#: (``lifecycle_vocabulary``). A ``status`` target is still accepted so a pack
#: that has not migrated keeps working, and exactly ONE of the two is required.
VALID_FOLD_KEYS: frozenset[str] = frozenset({"event", "status", "stage"})

#: The two axes a fold target may name. ``status`` is the LIFECYCLE axis (the
#: four-word vocabulary, ``lifecycle_vocabulary``) and ``stage`` is the POSITION
#: axis (a stage id of the kind's declared ``pipeline``). One fold targets one of
#: them — never both, because "which axis moved?" would have no answer.
FOLD_AXIS_STATUS = "status"
FOLD_AXIS_STAGE = "stage"


class FoldTarget(NamedTuple):
    """One fold's target: WHICH axis, and which word/stage.

    ``kind`` is the namespaced object kind (``venture:tranche``) the fold is
    guarded to. ``axis`` is ``"status"`` (the lifecycle axis) or ``"stage"``
    (the position axis, resolved in the kind's declared pipeline).

    ⚠️ A ``FoldTarget`` is the RESOLVED, validated form. The index accepts a
    bare ``(kind, status)`` pair too (:meth:`StatusFoldIndex.folds_for_event`
    normalises it), because that pair was the whole contract before #11824 S0
    and a caller-built index is a supported test shape.
    """

    kind: str
    axis: str
    target: str

    @property
    def status(self) -> str | None:
        """The lifecycle word, when this fold is on the status axis."""
        return self.target if self.axis == FOLD_AXIS_STATUS else None

    @property
    def stage(self) -> str | None:
        """The stage id, when this fold is on the position axis."""
        return self.target if self.axis == FOLD_AXIS_STAGE else None


#: #11927 — the namespace a CORE-OWNED declaration compiles under.
#:
#: A pack kind is stored as ``ns:kind`` and a core kind is stored BARE
#: (``goal``, ``WorkItem``). ``core:`` is the spelling the rest of the engine
#: already declares to be the SAME kind as the bare one —
#: ``pack_registry.expand_kind`` (*"the bare and `core:` forms of a core kind
#: are ONE kind"*), and ``PackRegistry._CORE_ANY_FORM`` unions
#: ``{f"core:{k}"} | CORE_KINDS`` for exactly that reason. Declaring a core
#: kind's state surface under ``core:<kind>`` therefore needs no new dispatch
#: rule: :meth:`StatusFoldIndex.kind_forms_for` already returns BOTH spellings,
#: so a fold target of ``core:goal`` binds a ``goal`` Object and
#: ``owns_state("goal")`` answers from the bare form.
CORE_STATE_NAMESPACE = "core"

#: #11927 — CORE-OWNED state declarations: ``{core kind: kindDef spec}``.
#:
#: WHY THIS EXISTS. A pack may not declare a core kind (``pack_registry``:
#: ``objectKinds`` refuses a canonical kind, *"core owns it"*), so the pack
#: ``kindDefs`` route cannot give ``goal`` / ``target`` / ``indicator`` a state
#: surface at all: :func:`validate_status_decl` refuses one, correctly, because
#: the fold would dispatch on ``acme:goal`` — a kind that does not exist. The
#: consequence was that **a core kind could not declare a change→state effect**
#: by construction (#11927), which is the gap this table closes: the declaration
#: is owned by whatever owns the kind, and for a core kind that is CORE.
#:
#: The spec is the SAME shape a pack's ``kindDefs[<kind>]`` carries —
#: ``statuses`` (the legacy/compat lifecycle axis), ``pipeline`` (the position
#: axis, the migrated one), and ``folds`` targeting a stage or a status. One
#: compile path serves both (``_compile_state_surface``), so a core declaration
#: and a pack declaration cannot drift in what they mean.
#:
#: ⚠️ EMPTY IS THE SHIPPED STATE, and not an oversight: *which* stages a core
#: kind's default pipeline ships with is, by design, *"a declaration to fill
#: in, not a design question"* (``docs/plans/2026-11-15-state-lifecycle-and-
#: pipelines.md`` §9), and the kind that needs one first (``indicator``) is
#: epic #11934's step 1 — it is not a core kind yet. So this slice lands the
#: SURFACE and proves it end to end; adding a declaration is one dict entry,
#: and the tests drive it through this table rather than a private seam.
#:
#: ⛔ A fold in this table moves POSITION or promotes (``draft``/``live``). It
#: may never target a lifecycle ENDING — see :func:`validate_status_decl`.
CORE_KIND_STATE_DECLS: dict[str, dict] = {}


def _spec_statuses(spec) -> list:
    """A kind spec's ``statuses`` list, or ``[]`` when absent/ill-typed."""
    if not isinstance(spec, dict):
        return []
    value = spec.get("statuses")
    return list(value) if isinstance(value, list) else []


def _spec_pipeline(spec) -> dict | None:
    """A kind spec's ``pipeline`` declaration, or ``None``.

    Shape is validated by ``pipeline.validate_pipeline_decl`` (the ONE home of
    the stage model); this reader degrades to ``None`` so a half-loaded registry
    can never raise on the projection hot path.
    """
    if not isinstance(spec, dict):
        return None
    decl = spec.get("pipeline")
    return decl if isinstance(decl, dict) else None


def _spec_folds(spec) -> list:
    """A kind spec's ``folds`` list, or ``[]`` when absent/ill-typed."""
    if not isinstance(spec, dict):
        return []
    value = spec.get("folds")
    return list(value) if isinstance(value, list) else []


def _spec_declares_state(spec) -> bool:
    """Does this kind spec declare a state surface of its OWN (either axis)?

    The one question contract 2 asks (*"a kind that declares a lifecycle OWNS
    its state"*), answered from a SPEC rather than a pack so the CORE-owned
    table (#11927) and a pack kindDef cannot disagree about what "declares a
    state surface" means.
    """
    return bool(_spec_statuses(spec)) or _spec_pipeline(spec) is not None


def _kind_spec(pack, kind: str):
    """The pack's raw ``kindDefs[<kind>]`` mapping, or ``None``."""
    kd = pack.kind_defs.get(kind)
    return kd if isinstance(kd, dict) else None


def _declared_statuses(pack, kind: str) -> list:
    """The kind's declared ``statuses`` list, or ``[]`` when absent/ill-typed.

    Ill-typed values are the validator's business (it rejects the manifest);
    every reader here degrades to "no lifecycle declared" so a half-loaded
    registry can never raise on the projection hot path.

    ⚠️ #11824 S0: a kind that declares ``statuses`` still declares a state
    vocabulary (the legacy/compat axis), but a MIGRATED kind declares its words
    as ``pipeline`` stages instead and has NO ``statuses`` — so "owns its state"
    is :func:`_declares_state`, never this alone. Reading only ``statuses`` made a
    migrated kind fall back to the connector fold, which is the collision
    contract 2 exists to prevent.
    """
    return _spec_statuses(_kind_spec(pack, kind))


def _declared_pipeline(pack, kind: str) -> dict | None:
    """The kind's declared ``pipeline`` (``kindDefs[<kind>].pipeline``), else None."""
    return _spec_pipeline(_kind_spec(pack, kind))


def _declares_state(pack, kind: str) -> bool:
    """Does this kind declare a state surface of its OWN (either axis)?

    A declared ``statuses`` list OR a declared ``pipeline`` — the same question
    contract 2 asks ("a kind that declares a lifecycle OWNS its state"), and the
    one that keeps the built-in connector fold away from it. #11824 S0 moved a
    pack's words from the first axis to the second without changing the answer.
    """
    return _spec_declares_state(_kind_spec(pack, kind))


def _declared_folds(pack, kind: str) -> list:
    """The kind's declared ``folds`` list, or ``[]`` when absent/ill-typed."""
    return _spec_folds(_kind_spec(pack, kind))


def validate_status_decl(
    kind: str,
    spec: dict,
    *,
    namespace: str,
    declared_event_kinds: set[str],
    declared_object_kinds: set[str] | None = None,
) -> tuple[list[str], list[str]]:
    """Validate one kindDef's ``statuses``/``folds`` declaration.

    Returns ``(errors, warnings)``. An error isolates the pack (the caller
    routes it into ``PackRegistry.errors``); a warning is recorded in
    ``PackRegistry.lifecycle_warnings`` and never blocks the load.

    ``declared_event_kinds`` is the DECLARING pack's own bare event kinds —
    a fold's ``event`` resolves against it, never against the shared/connector
    vocabulary (contract 2 makes that reference unnecessary, and forbidding it
    keeps the collision from re-entering through the declaration).

    ``declared_object_kinds`` is the pack's own ``objectKinds`` list. A
    declaration on a CORE kind (valid in ``kindDefs``, but not this pack's own
    Object kind) is a **silent no-op** in the index — the fold dispatches on the
    namespaced `ns:kind`, and there is no `ns:core-kind` — so it is an error,
    not a documented liberty.
    """
    errors: list[str] = []
    warnings: list[str] = []

    if ("statuses" in spec or "folds" in spec or "pipeline" in spec) \
            and declared_object_kinds is not None \
            and kind not in declared_object_kinds:
        errors.append(
            f"kindDefs '{kind}': 'statuses'/'folds'/'pipeline' requires '{kind}' "
            f"in this pack's objectKinds — the fold dispatches on the namespaced "
            f"kind ({namespace}:{kind}), which does not exist for a core or "
            f"non-Object kind"
        )

    statuses_present = "statuses" in spec
    statuses = spec.get("statuses")
    # #11824 S0: a migrated kind declares its words as pipeline STAGES instead of
    # statuses. The stage ids a stage-targeted fold may name come from HERE, so
    # the consistency rule ("a fold's target must be declared where the kind
    # declares it") holds for whichever axis the kind uses.
    pipeline_decl = spec.get("pipeline") if isinstance(
        spec.get("pipeline"), dict) else None
    pipeline_present = pipeline_decl is not None
    declared_stage_ids: list[str] = []
    if pipeline_present:
        for _stage in pipeline_decl.get("stages") or ():
            if isinstance(_stage, dict) and isinstance(_stage.get("id"), str):
                declared_stage_ids.append(_stage["id"])
        # ── #11824 S0: the overlap warning FOLLOWS the words onto the stage ──
        # Contract 3 below exists because a pack reusing a connector word
        # (``open``/``closed``/``active``/``pending``) makes one spelling mean
        # two lifecycles to a reader. The cut moved every pack's own words from
        # `statuses` to `pipeline` stages, so checking only `statuses` would
        # have DROPPED the detection for every migrated kind — silently, since
        # the warning is advisory. Detected on whichever axis the kind uses.
        stage_collisions = sorted(
            set(declared_stage_ids) & SHARED_CONNECTOR_STATUS_WORDS)
        if stage_collisions:
            warnings.append(
                f"kindDefs '{kind}': 'pipeline' stage id(s) "
                f"{', '.join(stage_collisions)} reuse the shared connector "
                f"vocabulary word(s) — this kind owns its own position (the "
                f"built-in connector fold does not apply to it), but the "
                f"spelling is ambiguous to a reader; rename or record the intent"
            )
    if statuses_present:
        if not isinstance(statuses, list) or not statuses:
            errors.append(
                f"kindDefs '{kind}': 'statuses' must be a non-empty list of "
                f"strings"
            )
            statuses = None
        else:
            for value in statuses:
                if not isinstance(value, str) or not value.strip():
                    errors.append(
                        f"kindDefs '{kind}': 'statuses' entries must be "
                        f"non-empty strings, got {value!r}"
                    )
            # The duplicate check runs over the STRING entries only: a
            # payload-controlled non-string entry (``statuses: [{a: 1}]`` on
            # the hosted upload route) is unhashable, and ``set(statuses)``
            # raised ``TypeError`` out of a function whose contract is
            # ``-> (errors, warnings)`` — an internal exception string instead
            # of the kindDef diagnostic above (the type error is already
            # recorded by the loop). Guarding here keeps the validator total.
            str_statuses = [v for v in statuses if isinstance(v, str)]
            if len(set(str_statuses)) != len(str_statuses):
                errors.append(
                    f"kindDefs '{kind}': 'statuses' contains duplicates"
                )
            if len(str_statuses) == len(statuses):
                collisions = sorted(
                    set(statuses) & SHARED_CONNECTOR_STATUS_WORDS)
                if collisions:
                    warnings.append(
                        f"kindDefs '{kind}': 'statuses' reuses the shared "
                        f"connector vocabulary word(s) {', '.join(collisions)} — "
                        f"this kind owns its own state (the built-in connector "
                        f"fold does not apply to it), but the spelling is "
                        f"ambiguous to a reader; rename or record the intent"
                    )
            # ── #11824 S0: an UNMIGRATED kind's declared statuses ──
            # Since S0 the write door is ONE closed four-word set for every
            # knowledge kind, and a pack's own words live on the pipeline STAGE
            # axis. A declaration that still lists them as `statuses` therefore
            # installs clean and then has every one of them REFUSED at the first
            # write — the failure surfaces as a runtime `ValueError` on a
            # customer's call instead of here. Reported as a WARNING, not an
            # error: a pre-S0 pack must still load (those words are what its
            # stored rows hold), but nothing may stay silent about the mismatch.
            from .lifecycle_vocabulary import (
                LIFECYCLE_STATUS_SET,
                LIFECYCLE_STATUS_SYNONYMS,
            )
            outside = sorted({
                value for value in str_statuses
                if value.strip().lower() not in LIFECYCLE_STATUS_SET
                and value.strip().lower() not in LIFECYCLE_STATUS_SYNONYMS
            })
            if outside:
                warnings.append(
                    f"kindDefs '{kind}': 'statuses' declares "
                    f"{', '.join(outside)} — word(s) outside the lifecycle "
                    f"vocabulary the write door accepts (draft, live, "
                    f"deprecated, superseded). Declare a `pipeline:` and move "
                    f"these words to stage ids (#11824 S0); as written, a "
                    f"caller writing them as `status` is refused"
                )

    folds_present = "folds" in spec
    # A second fold naming the same event on the same kind is a declaration
    # conflict the index cannot resolve: `build_status_fold_index` appends
    # both and `_fold_object_status` applies them in declaration order, so the
    # LAST one silently wins. #2729's open decision (b) ("precedence when
    # multiple folds apply to one event") is not settled by this PR, and an
    # orphan/miss lint already exists for the adjacent class, so an ambiguous
    # duplicate is a validation error rather than an undocumented last-wins.
    # Keyed on the RESOLVED local name (case-folded), not the raw declaration
    # string: the index maps `disbursement`, `venture:disbursement` and any
    # case variant to ONE key, so comparing raw strings let the two admitted
    # spellings of one event both index and the second silently win.
    seen_fold_events: dict[str, str] = {}
    if folds_present and not (statuses_present or pipeline_present):
        errors.append(
            f"kindDefs '{kind}': 'folds' requires 'statuses' or 'pipeline' — a "
            f"fold target must be one of the kind's declared status values or "
            f"one of its declared stages"
        )
    if folds_present:
        folds = spec.get("folds")
        if not isinstance(folds, list) or not folds:
            errors.append(
                f"kindDefs '{kind}': 'folds' must be a non-empty list"
            )
            folds = []
        for i, fold in enumerate(folds):
            if not isinstance(fold, dict):
                errors.append(
                    f"kindDefs '{kind}': folds[{i}] must be a map with "
                    f"'event' and 'status'"
                )
                continue
            # ``fold`` is a raw YAML map, so a key can be a non-string
            # (``1: x``). Sorting a mixed key set raises ``TypeError`` and
            # ``', '.join()`` raises on a non-string element — out of a
            # function whose contract is ``-> (errors, warnings)``. Coerce at
            # the message boundary and record the non-string key as its own
            # diagnostic, exactly as the ``statuses`` loop does for a
            # non-string entry.
            unknown = sorted((k for k in set(fold) - VALID_FOLD_KEYS),
                             key=str)
            non_string_keys = [k for k in unknown if not isinstance(k, str)]
            if non_string_keys:
                errors.append(
                    f"kindDefs '{kind}': folds[{i}] has non-string key(s) "
                    f"{', '.join(repr(k) for k in non_string_keys)} — a fold "
                    f"key must be a string"
                )
            if unknown:
                errors.append(
                    f"kindDefs '{kind}': folds[{i}] has unknown key(s) "
                    f"{', '.join(str(k) for k in unknown)} (allowed: "
                    f"{', '.join(sorted(VALID_FOLD_KEYS))})"
                )
            event = fold.get("event")
            if not isinstance(event, str) or not event:
                errors.append(
                    f"kindDefs '{kind}': folds[{i}] 'event' must be a "
                    f"non-empty string"
                )
            else:
                # Resolve to the key the index will actually use (the local
                # name, case-folded) before testing for a duplicate, so the
                # two admitted spellings of one event (`disbursement`,
                # `venture:disbursement`) and its case variants collide here
                # instead of indexing twice and last-winning at runtime.
                key = (event.partition(":")[2] or event).lower()
                first_seen = seen_fold_events.get(key)
                if first_seen is not None:
                    errors.append(
                        f"kindDefs '{kind}': folds[{i}] names event {event!r} "
                        f"more than once — it resolves to the same event as "
                        f"{first_seen!r} (a bare spelling, a self-namespaced "
                        f"spelling and case variants share one index key); "
                        f"the second entry would silently win (declare one "
                        f"status per event)"
                    )
                elif not _fold_event_resolves(event, namespace,
                                              declared_event_kinds):
                    errors.append(
                        f"kindDefs '{kind}': folds[{i}] 'event' {event!r} is not "
                        f"an event kind declared by this pack (declared: "
                        f"{', '.join(str(k) for k in sorted(declared_event_kinds, key=str)) or 'none'}) — "
                        f"an orphan fold key would never fire"
                    )
                seen_fold_events[key] = event
            status = fold.get("status")
            stage = fold.get("stage")
            # #11824 S0: exactly ONE target, on one of the two axes. Both at
            # once has no meaning (which axis moved?) and neither is a fold
            # that folds nothing.
            if "status" in fold and "stage" in fold:
                errors.append(
                    f"kindDefs '{kind}': folds[{i}] names BOTH 'status' and "
                    f"'stage' — a fold targets one axis: 'stage' (the kind's "
                    f"declared pipeline) or 'status' (its declared statuses)"
                )
            if stage is not None:
                if not isinstance(stage, str) or not stage:
                    errors.append(
                        f"kindDefs '{kind}': folds[{i}] 'stage' must be a "
                        f"non-empty string"
                    )
                elif not pipeline_present:
                    errors.append(
                        f"kindDefs '{kind}': folds[{i}] 'stage' {stage!r} needs "
                        f"a declared 'pipeline' on this kind — a stage target "
                        f"must resolve in the declaration it advances"
                    )
                elif stage not in declared_stage_ids:
                    errors.append(
                        f"kindDefs '{kind}': folds[{i}] 'stage' {stage!r} is "
                        f"not in the kind's declared pipeline stages "
                        f"({', '.join(declared_stage_ids)})"
                    )
            elif status is None:
                errors.append(
                    f"kindDefs '{kind}': folds[{i}] must name 'stage' or "
                    f"'status'"
                )
            # ── the `status` target, on the axis S0 reserves for four words ──
            # A stage-targeted fold has no `status`, and that is legal — only a
            # fold that NAMED `status` must have named a real, DECLARED one.
            # (`stage`/`status`-both-absent is already reported above.)
            if status is not None:
                if not isinstance(status, str) or not status:
                    errors.append(
                        f"kindDefs '{kind}': folds[{i}] 'status' must be a "
                        f"non-empty string"
                    )
                elif is_lifecycle_ending(status):
                    # ── #11927: A FOLD MAY NEVER WRITE A LIFECYCLE ENDING ──
                    #
                    # The ending words are FINAL. `deprecated` has no successor
                    # to clear, and `superseded` comes back only through a verb
                    # that clears every lifecycle carrier (an Object/Subject
                    # carve-out, #12786) — a fold supplies neither: the live
                    # arm writes `SET o.status = $status` in raw Cypher
                    # (`projection/entities.py::_fold_object_status`) and the
                    # replay arm never asks the write door, so a folded ending
                    # is an ending NO VERB CAN LIFT. The same reasoning is
                    # already recorded for the two built-in closing folds
                    # (`BUILTIN_CONNECTOR_FOLDS`: *"the two CLOSING folds target
                    # a **terminal stage** and never a lifecycle ending"*,
                    # design §8) — but it was enforced only by the built-ins
                    # having been written that way, not by the validator. A pack
                    # could declare `folds: [{event: x, status: deprecated}]`,
                    # validate clean, and permanently retire every Object of
                    # that kind on the first such event.
                    #
                    # ⛔ THE REPAIR IS WRITABLE (AX §5), and that is what makes
                    # this a refusal rather than a dead end: fold the ending as
                    # the kind's TERMINAL STAGE, which `advance_stage(...,
                    # reopen=True)` clears — the door `github.issue.reopened`
                    # already uses.
                    if pipeline_present:
                        repair = (
                            "fold the ending as a TERMINAL STAGE instead — '"
                            f"stage': {{...}} naming one of "
                            f"({', '.join(declared_stage_ids) or 'none declared'})"
                            ", which `advance_stage(..., reopen=True)` clears"
                        )
                    else:
                        repair = (
                            "declare a 'pipeline:' on the kind with a "
                            "`terminal`-slot stage and fold THAT ('stage': "
                            "<id>) — a terminal stage is reversible "
                            "(`advance_stage(..., reopen=True)`), a "
                            "lifecycle ending is not"
                        )
                    errors.append(
                        f"kindDefs '{kind}': folds[{i}] 'status' {status!r} is "
                        f"a LIFECYCLE ENDING (deprecated / superseded, the "
                        f"retired spelling 'outdated', or a synonym of one) — "
                        f"an ending is final, so a fold cannot write it: no "
                        f"verb clears a folded ending, while a fold is an "
                        f"automatic write nothing has to agree to. {repair}"
                    )
                elif not (isinstance(statuses, list) and all(
                        isinstance(v, str) for v in statuses)):
                    # ── #11824 S0, and this arm is the whole reason it exists ──
                    # Contract 1 is "a fold's `status` must be one of the kind's
                    # declared `statuses`", and until S0 it held by ACCIDENT of
                    # the `folds requires statuses` gate above: with no
                    # `statuses` list there was nothing to test membership
                    # against, and the old shape of this block only errored on a
                    # NON-STRING target — so ANY word validated clean. That was
                    # unreachable while the gate demanded `statuses`; now
                    # `pipeline` satisfies the gate, and a migrated kind would
                    # have accepted `folds: [{event: …, status:
                    # 'totally-made-up'}]` and written it BY RAW CYPHER
                    # (`_fold_target` returns it as a `FOLD_AXIS_STATUS`
                    # target; the live fold's `SET o.status = $status` and the
                    # replay fold never ask the write door). That is exactly the
                    # unvalidated `status` write S0 closes, reached through the
                    # one declaration surface S0 itself edits.
                    #
                    # The repair names a WRITABLE third part (AX rule 2): the
                    # stage axis, which is where a migrated kind's own words
                    # live, or an explicit `statuses` list to have meant.
                    if pipeline_present:
                        where = (
                            f"declare a 'statuses' list on the kind, or fold "
                            f"the kind's own words as STAGES — 'stage' "
                            f"({', '.join(declared_stage_ids) or 'none declared'})"
                        )
                    else:
                        where = "declare a 'statuses' list on the kind"
                    errors.append(
                        f"kindDefs '{kind}': folds[{i}] targets 'status' "
                        f"{status!r}, but this kind declares no 'statuses' "
                        f"list for that target to belong to — a fold target "
                        f"must be declared where the kind declares it; {where}. "
                        f"`status` itself carries only the four lifecycle "
                        f"words (draft / live / deprecated / superseded), and "
                        f"a fold does not write those: a fold moves POSITION."
                    )
                elif status not in statuses:
                    errors.append(
                        f"kindDefs '{kind}': folds[{i}] 'status' {status!r} is "
                        f"not in the kind's declared statuses "
                        f"({', '.join(statuses)})"
                    )
    return errors, warnings


def validate_core_state_decls(
    decls,
    *,
    declared_object_kinds: set[str],
    declared_event_kinds: set[str],
    namespace: str = CORE_STATE_NAMESPACE,
) -> tuple[list[str], list[str]]:
    """Validate the CORE-OWNED declaration table (#11927).

    Returns ``(errors, warnings)`` over every entry, each message naming the
    kind — the caller decides where to route them (the shipped caller is
    ``pack_registry.validate_core_kind_state_decls``, whose empty-error answer
    is the gate a test asserts).

    The validation itself is :func:`validate_status_decl` — the SAME one home a
    pack's kindDef goes through, with the two vocabularies swapped for the
    core-owned ones — PLUS :func:`pipeline.validate_pipeline_decl` on the
    ``pipeline`` leg below. That is not a convenience: "a fold target must be
    declared where the kind declares it" and "a fold never writes a lifecycle
    ending" are properties of the DECLARATION, not of who owns it, and a second
    validator is exactly how the two would come to disagree.
    ⛔ BOTH calls are the gate, and neither is redundant:
    ``validate_status_decl`` HARVESTS the stage ids without checking a single
    stage's shape, so the pipeline call is what a core declaration needs to be
    held to the same manifest standard ``pack_registry._validate`` holds a pack
    to. Naming only the first one is how a reader concludes the gate is the one
    they can see.

    ``declared_object_kinds`` is the CORE object-kind vocabulary (the caller
    passes ``pack_registry.CANONICAL_OBJECT_KINDS``, which this module cannot
    import — ``pack_registry`` imports IT). Passing it makes
    :func:`validate_status_decl`'s ownership rule the RIGHT question for this
    table: *does core own this kind?* A core declaration naming a pack kind
    (``tranche``) is refused, exactly as a pack declaration naming a core kind
    is.

    ``declared_event_kinds`` is the core event vocabulary. A core declaration
    therefore resolves against CORE events (``review``, ``deployment``,
    ``humanApproval``, …); the connector vocabulary (``github.issue.closed``,
    ``pm:cardCompleted``) is not core-owned and is reached through the built-in
    compatibility folds instead — a deliberate bound, stated rather than
    discovered.
    """
    errors: list[str] = []
    warnings: list[str] = []
    if not isinstance(decls, dict):
        return ([f"core state declarations must be a map of kind -> spec "
                 f"(got {type(decls).__name__})"], warnings)
    for kind, spec in decls.items():
        if not isinstance(spec, dict):
            errors.append(
                f"core state declaration '{kind}' must be a map with "
                f"'statuses' / 'pipeline' / 'folds'")
            continue
        kind_errors, kind_warnings = validate_status_decl(
            kind if isinstance(kind, str) else str(kind), spec,
            namespace=namespace,
            declared_event_kinds=declared_event_kinds,
            declared_object_kinds=declared_object_kinds,
        )
        errors.extend(f"core: {m}" for m in kind_errors)
        warnings.extend(f"core: {m}" for m in kind_warnings)
        # ⛔ THE PIPELINE'S SHAPE IS A SECOND LEG, and it must not be missing
        # here. The pack route validates it separately
        # (``pack_registry._validate`` calls ``pipeline.validate_pipeline_decl``
        # on ``spec['pipeline']``); ``validate_status_decl`` only HARVESTS the
        # stage ids. Without this leg a core declaration with a stage missing
        # ``label``/``order``/``slot`` validated CLEAN and then raised
        # ``KeyError: 'label'`` out of ``_pipeline_from_decl`` on the FIRST
        # event write of that kind — a false PASS whose failure lands on a
        # customer write, on the projection hot path, instead of on the
        # declaration (measured: ``TORTOISE_TEST_CARVE_OUT=1`` repro of
        # ``{"stages": [{"id": "achieved"}]}``).
        # ⛔ PRESENCE, NOT TYPE — the pack route's own rule
        # (``pack_registry._validate``: ``if "pipeline" in spec``). Guarding this
        # on ``isinstance(spec.get("pipeline"), dict)`` left a NON-MAP pipeline
        # (``"nope"``, ``[]``, ``None``) answering ``([], [])``: the same false
        # PASS one shape over, because ``_spec_pipeline`` then degrades it to
        # "no pipeline declared", so the kind silently re-inherits the built-in
        # connector fold and nothing anywhere names the mistake.
        if "pipeline" in spec:
            errors.extend(
                f"core: kindDefs '{kind}': {m}"
                for m in _validate_pipeline_decl(spec["pipeline"]))
    return errors, warnings


def _fold_event_resolves(
    event: str, namespace: str, declared_event_kinds: set[str]
) -> bool:
    """Does ``event`` name an event kind this pack declares?

    Accepts the bare local spelling and the self-namespaced one
    (``disbursement`` / ``venture:disbursement``). A namespaced reference into
    another pack is NOT accepted: cross-pack fold targets are out of scope for
    #2729, and admitting them would let the connector vocabulary back in
    through the declaration.
    """
    if ":" in event:
        ns, _, local = event.partition(":")
        return ns == namespace and local in declared_event_kinds
    return event in declared_event_kinds


class StatusFoldIndex:
    """The compiled ``event kind → (namespaced kind, status)`` fold surface.

    Built from a loaded ``PackRegistry`` (see :func:`build_status_fold_index`).
    Immutable by convention: built once per registry and cached on it.

    Every key here is **case-folded and form-widened**: the write gate admits
    a pack kind as both ``ns:local`` and ``local`` (``extractor_v2``'s
    ``_object_kind_forms``/``_event_kind_forms`` ``.lower()`` every form and
    the projection stores ``objectKind``/``eventKind`` verbatim), and the
    extraction pipeline's own event commit strips the namespace
    (``sdk.py`` ``_extract_session_v2`` writes ``ekind.rsplit(":", 1)[-1]``).
    Keying the index on the namespaced spelling alone made a declared fold
    inert for every event the pipeline emits — the #2729 review P1.
    """

    __slots__ = (
        "_concept_cache",
        "by_concept_event",
        "by_event",
        "concept_ids_by_kind",
        "kind_forms",
        "lifecycle_kinds",
        "owns_concept_ids",
        "pipelines_by_concept",
        "pipelines_by_kind",
        "statuses_by_concept",
        "statuses_by_kind",
    )

    def __init__(self) -> None:
        self._concept_cache = None
        #: case-folded event kind (``ns:local`` OR bare ``local``) →
        #: [FoldTarget, ...]  (a bare ``(kind, status)`` pair is accepted too —
        #: :meth:`folds_for_event` normalises it)
        self.by_event: dict[str, list] = {}
        #: (#15783) case-folded event kind → [(concept_id, FoldTarget), ...]
        self.by_concept_event: dict[str, list[tuple[str, FoldTarget]]] = {}
        #: (#15783) namespaced kind → SKOS Concept ID
        self.concept_ids_by_kind: dict[str, str] = {}
        #: (#15783) SKOS Concept IDs declaring or inheriting a state surface
        self.owns_concept_ids: frozenset[str] = frozenset()
        #: namespaced object kinds that declare a state surface of their own
        #: (a `statuses` lifecycle OR a `pipeline`) — the set `owns_state`
        #: answers from, and the one that suppresses the built-in connector
        #: fold (#2725 contract 2).
        self.lifecycle_kinds: frozenset[str] = frozenset()
        #: namespaced object kind → declared status tuple (order preserved)
        self.statuses_by_kind: dict[str, tuple[str, ...]] = {}
        #: (#15783) SKOS Concept ID → status tuple
        self.statuses_by_concept: dict[str, tuple[str, ...]] = {}
        #: namespaced object kind → its declared ``pipeline`` (#11824 S0). A
        #: stage-targeted fold resolves in THIS declaration, and the fold's own
        #: validation already refused a stage that is not in it — so the index
        #: carries the declaration rather than a stage id whose pipeline would
        #: have to be guessed.
        self.pipelines_by_kind: dict[str, dict] = {}
        #: (#15783) SKOS Concept ID → pipeline dict
        self.pipelines_by_concept: dict[str, dict] = {}
        #: every case-folded spelling (``ns:local`` AND bare ``local``) of a
        #: kind that declares a state surface — the built-in connector fold's
        #: ``$declared`` guard, so a bare-spelled ``objectKind`` is suppressed
        #: exactly like its namespaced twin.
        self.kind_forms: frozenset[str] = frozenset()

    def _ancestor_concept_ids(
        self, concept_id: str, *, concept_cache=None,
    ) -> list[str]:
        """Return *[concept_id]* followed by its ``BROADER`` / ``EXACT_MATCH`` ancestors."""
        cc = concept_cache if concept_cache is not None else getattr(self, "_concept_cache", None)
        if cc is None or not concept_id:
            return [concept_id] if concept_id else []
        seen: list[str] = [concept_id]
        visited = {concept_id}
        queue = [concept_id]
        idx = 0
        while idx < len(queue):
            cur = queue[idx]
            idx += 1
            for nxt in (
                *cc._broader.get(cur, ()),
                *cc._exact_match.get(cur, ()),
            ):
                if nxt not in visited:
                    visited.add(nxt)
                    seen.append(nxt)
                    queue.append(nxt)
        return seen

    def folds_for_event(
        self,
        event_kind: str,
        *,
        kind_concept_id: str | None = None,
        concept_cache=None,
    ) -> list[FoldTarget]:
        """The declared fold TARGETS for one event kind.

        Case-insensitive and form-widened: a bare ``disbursement`` and a
        namespaced ``venture:disbursement`` both resolve. Empty for a
        built-in-only or unknown event — the caller then applies the
        compatibility fold, which knows nothing about kinds.

        When *kind_concept_id* is provided (#15783), targets matching that
        Concept ID (or an ancestor it inherits state from) are selected and
        unrelated concepts sharing a bare kind name are excluded.

        A raw ``(kind, status)`` pair is normalised into a status-axis
        :class:`FoldTarget`. That pair was the whole contract before #11824 S0
        and a caller-built index is a supported shape, so accepting it keeps a
        test/hand-built index working instead of silently folding nothing.
        """
        key = (event_kind or "").lower()
        if kind_concept_id and hasattr(self, "by_concept_event"):
            ancestors = set(self._ancestor_concept_ids(kind_concept_id, concept_cache=concept_cache))
            concept_entries: list[FoldTarget] = []
            for cid, ft in self.by_concept_event.get(key, ()):
                if cid in ancestors and ft not in concept_entries:
                    concept_entries.append(ft)
            if concept_entries:
                return concept_entries
            if ancestors & set(getattr(self, "owns_concept_ids", ())):
                return []
        out: list[FoldTarget] = []
        for entry in self.by_event.get(key, ()):
            if isinstance(entry, FoldTarget):
                out.append(entry)
            elif isinstance(entry, (tuple, list)) and len(entry) == 2:
                out.append(FoldTarget(str(entry[0]), FOLD_AXIS_STATUS,
                                      str(entry[1])))
        return out

    def pipeline_for(
        self,
        namespaced_kind: str,
        *,
        kind_concept_id: str | None = None,
        concept_cache=None,
    ) -> dict | None:
        """The kind's declared ``pipeline``, or ``None`` when it declares none."""
        cc = concept_cache if concept_cache is not None else getattr(self, "_concept_cache", None)
        if kind_concept_id and hasattr(self, "pipelines_by_concept"):
            for cid in self._ancestor_concept_ids(kind_concept_id, concept_cache=cc):
                found = self.pipelines_by_concept.get(cid)
                if found is not None:
                    return found
            if cc is not None and cc.get_concept(kind_concept_id) is not None:
                return None
        return self.pipelines_by_kind.get(namespaced_kind)

    def statuses_for(
        self,
        namespaced_kind: str,
        *,
        kind_concept_id: str | None = None,
        concept_cache=None,
    ) -> tuple[str, ...]:
        cc = concept_cache if concept_cache is not None else getattr(self, "_concept_cache", None)
        if kind_concept_id and hasattr(self, "statuses_by_concept"):
            for cid in self._ancestor_concept_ids(kind_concept_id, concept_cache=cc):
                found = self.statuses_by_concept.get(cid)
                if found is not None:
                    return found
            if cc is not None and cc.get_concept(kind_concept_id) is not None:
                return ()
        return self.statuses_by_kind.get(namespaced_kind, ())

    def owns_state(
        self,
        namespaced_kind: str | None,
        *,
        kind_concept_id: str | None = None,
        concept_cache=None,
    ) -> bool:
        owns_ids = getattr(self, "owns_concept_ids", ())
        cc = concept_cache if concept_cache is not None else getattr(self, "_concept_cache", None)
        if isinstance(kind_concept_id, str) and kind_concept_id.strip():
            kcid = kind_concept_id.strip()
            if (
                kcid in owns_ids
                or (cc is not None and cc.get_concept(kcid) is not None)
                or not owns_ids
            ):
                return bool(owns_ids) and any(
                    cid in owns_ids
                    for cid in self._ancestor_concept_ids(kcid, concept_cache=cc)
                )
        if bool(namespaced_kind) and namespaced_kind.lower() in self.kind_forms:
            return True
        if (
            cc is not None
            and isinstance(namespaced_kind, str)
            and namespaced_kind.strip()
            and owns_ids
        ):
            low = namespaced_kind.strip().lower()
            has_ns = ":" in low
            for rec in cc._concepts.values():
                slug_low = rec.slug.lower()
                if slug_low == low or (not has_ns and slug_low.split(":", 1)[-1] == low):
                    ancestors = self._ancestor_concept_ids(rec.id, concept_cache=cc)
                    if any(cid in owns_ids for cid in ancestors):
                        return True
        return False

    def concept_ids_for(
        self,
        namespaced_kind: str,
        *,
        concept_cache=None,
    ) -> list[str]:
        """Return *namespaced_kind*'s Concept ID plus narrower inheriting Concept IDs."""
        root_cid = getattr(self, "concept_ids_by_kind", {}).get(namespaced_kind)
        cc = concept_cache if concept_cache is not None else getattr(self, "_concept_cache", None)
        if root_cid is None and cc is not None:
            hits = cc.resolve_by_label(namespaced_kind, include_deprecated=True)
            if hits:
                root_cid = hits[0].id
        if not root_cid:
            return []
        if cc is not None and cc.get_concept(root_cid) is not None:
            descendants = cc.read_filter_concepts(root_cid, include_deprecated=True)
            ordered = [root_cid, *sorted(c for c in descendants if c != root_cid)]
            return ordered
        return [root_cid]

    def kind_forms_for(
        self,
        namespaced_kind: str,
        *,
        concept_cache=None,
        include_descendants: bool = False,
    ) -> list[str]:
        """Every case-folded spelling a target kind may be stored under.

        ``venture:tranche`` → ``["venture:tranche", "tranche"]``; a bare
        declaration is returned as-is. When *include_descendants* is True (e.g.,
        fold dispatch), also includes narrower inheriting subtype spellings from
        *concept_cache* via downward ``read_filter_concepts``.
        """
        forms = [namespaced_kind.lower()]
        local = namespaced_kind.partition(":")[2]
        if local and local.lower() not in forms:
            forms.append(local.lower())
        if include_descendants:
            cc = concept_cache if concept_cache is not None else getattr(self, "_concept_cache", None)
            if cc is not None:
                for cid in self.concept_ids_for(namespaced_kind, concept_cache=cc):
                    rec = cc.get_concept(cid)
                    if rec is None:
                        continue
                    for raw_label in (
                        rec.slug,
                        rec.slug.partition(":")[2],
                        rec.pref_label,
                        *rec.alt_labels,
                    ):
                        cleaned = (raw_label or "").strip().lower()
                        if cleaned and cleaned not in forms:
                            forms.append(cleaned)
        return forms


def _compile_state_surface(
    *, namespaced: str, bare: str, spec, ns_for_events: str,
    statuses_by_kind: dict, pipelines_by_kind: dict,
    by_event: dict, kind_forms: set,
    concept_id: str | None = None,
    by_concept_event: dict | None = None,
    statuses_by_concept: dict | None = None,
    pipelines_by_concept: dict | None = None,
    concept_ids_by_kind: dict | None = None,
    owns_concept_ids: set | None = None,
) -> None:
    """Compile ONE kind's declared state surface into the index parts."""
    statuses = _spec_statuses(spec)
    if statuses:
        statuses_by_kind[namespaced] = tuple(statuses)
        if concept_id and statuses_by_concept is not None:
            statuses_by_concept[concept_id] = tuple(statuses)
    pipeline_decl = _spec_pipeline(spec)
    if pipeline_decl is not None:
        pipelines_by_kind[namespaced] = pipeline_decl
        if concept_id and pipelines_by_concept is not None:
            pipelines_by_concept[concept_id] = pipeline_decl
    if concept_id:
        if concept_ids_by_kind is not None:
            concept_ids_by_kind[namespaced] = concept_id
        if owns_concept_ids is not None:
            owns_concept_ids.add(concept_id)
    # The built-in fold's `$declared` guard reads these, and the write
    # gate stores the kind verbatim — so BOTH the namespaced and the
    # bare spelling are registered, case-folded, or a bare-spelled
    # Object inherits the connector fold it declared away (the
    # #2729 review P2).
    kind_forms.add(namespaced.lower())
    kind_forms.add(str(bare).lower())
    for fold in _spec_folds(spec):
        if not isinstance(fold, dict):
            continue
        event = fold.get("event")
        if not isinstance(event, str):
            continue
        target = _fold_target(namespaced, fold)
        if target is None:
            continue
        local = event.partition(":")[2] or event
        # Index under the namespaced AND the bare spellings — the two
        # forms the write gate admits (`extractor_v2._event_kind_forms`)
        # and the form the extraction commit actually writes
        # (`sdk.py::_extract_session_v2` strips the namespace).
        for key in {f"{ns_for_events}:{local}".lower(), local.lower()}:
            existing = by_event.setdefault(key, [])
            if target not in existing:
                existing.append(target)
            if concept_id and by_concept_event is not None:
                c_existing = by_concept_event.setdefault(key, [])
                if (concept_id, target) not in c_existing:
                    c_existing.append((concept_id, target))


def build_status_fold_index(
    packs,
    core_decls=None,
    *,
    concept_cache=None,
) -> StatusFoldIndex:
    """Compile the fold index from ``{namespace: PackManifest}`` (+ core).

    A kind that declares a STATE SURFACE of its own becomes a state kind, EVEN
    WHEN it declares no folds: owning the vocabulary is what suppresses the
    built-in connector fold for that kind, and a kind whose state moves only
    through an explicit write (the SDK's ``restatus``) still must not be
    silently re-labelled by a connector event.

    ⚠️ #11824 S0: "a state surface" is EITHER axis — a ``statuses`` lifecycle
    (the legacy/compat declaration) or a ``pipeline`` (the migrated one, whose
    words are stages). Reading only ``statuses`` was fine while every pack
    declared statuses; after the migration a kind whose words live on the
    position axis would have read as declaring NOTHING and fallen through to
    the connector fold — the collision contract 2 exists to prevent.

    CATALOG-level, not graph-gated: the index is compiled from every loaded
    pack, never from a graph's ``:PackInstall`` approval set. A kind already
    stored keeps folding after an approval is revoked — the declaration
    describes the kind's lifecycle and `Object.status` is a cache over the
    events that name the Object, so stranding existing state would be a data
    bug. `:PackInstall` still gates EXTRACTION (which kinds may be minted).

    ``core_decls`` (#11927) is the CORE-OWNED declaration table —
    :data:`CORE_KIND_STATE_DECLS` by default, so the registry's own call site
    needs no change and a graph with NO packs still gets the core effects. It
    compiles through the same :func:`_compile_state_surface` a pack does, under
    :data:`CORE_STATE_NAMESPACE`, because a core kind is stored BARE and
    ``core:<kind>`` is the engine's own alias for that same kind. A caller may
    pass ``{}`` to compile packs alone.

    ⚠️ This function does not validate ``core_decls`` in full — it cannot,
    because the ownership / fold-event / fold-status vocabularies live in
    ``pack_registry``, which imports this module. The ONE axis it CAN re-check
    it does: a ``pipeline`` that is a map and is malformed is refused here and
    not compiled (see the ``continue``/``spec`` narrowing below), because a
    stage missing ``label``/``order``/``slot`` makes ``_pipeline_from_decl``
    raise on the projection hot path. Everything else is
    :func:`validate_core_state_decls`'s, called by
    ``pack_registry.validate_core_kind_state_decls`` and asserted clean by the
    suite; a declaration lands only through a code change in this module, so a
    test at that boundary is the same gate a manifest gets at load time.
    """
    index = StatusFoldIndex()
    statuses_by_kind: dict[str, tuple[str, ...]] = {}
    pipelines_by_kind: dict[str, dict] = {}
    by_event: dict[str, list[FoldTarget]] = {}
    kind_forms: set[str] = set()
    by_concept_event: dict[str, list[tuple[str, FoldTarget]]] = {}
    statuses_by_concept: dict[str, tuple[str, ...]] = {}
    pipelines_by_concept: dict[str, dict] = {}
    concept_ids_by_kind: dict[str, str] = {}
    owns_concept_ids: set[str] = set()
    from tortoise.skos_kind_resolver import resolve_kind_concept_id

    for ns, pack in packs.items():
        for kind in getattr(pack, "object_kinds", ()) or ():
            if not _declares_state(pack, kind):
                continue
            namespaced = f"{ns}:{kind}"
            cid = None
            if concept_cache is not None:
                hits = concept_cache.resolve_by_label(namespaced, include_deprecated=True)
                if hits:
                    cid = hits[0].id
            if cid is None:
                cid = resolve_kind_concept_id(namespaced, table="object")
            _compile_state_surface(
                namespaced=namespaced, bare=str(kind),
                spec=_kind_spec(pack, kind), ns_for_events=ns,
                statuses_by_kind=statuses_by_kind,
                pipelines_by_kind=pipelines_by_kind,
                by_event=by_event, kind_forms=kind_forms,
                concept_id=cid,
                by_concept_event=by_concept_event,
                statuses_by_concept=statuses_by_concept,
                pipelines_by_concept=pipelines_by_concept,
                concept_ids_by_kind=concept_ids_by_kind,
                owns_concept_ids=owns_concept_ids)
    decls = CORE_KIND_STATE_DECLS if core_decls is None else core_decls
    # A caller passing a non-map (a list, a string) must not raise out of a
    # function documented as total on a half-loaded graph: the validator returns
    # a diagnostic for the same input, and this reader degrades to "no core
    # declarations" exactly as the pack readers degrade to "no lifecycle".
    if not isinstance(decls, dict):
        decls = {}
    for kind, spec in decls.items():
        if not isinstance(kind, str) or not kind or not isinstance(spec, dict):
            continue
        if not _spec_declares_state(spec):
            continue
        # FAIL CLOSED on a malformed pipeline, for the same reason a pack with a
        # manifest error is DROPPED rather than loaded: a stage missing
        # ``label``/``order``/``slot`` makes ``_pipeline_from_decl`` raise
        # ``KeyError`` out of the projection's fold, i.e. on a customer's event
        # write. The validator that would have refused the declaration is
        # ``validate_core_state_decls``, and this is the hot-path half that must
        # not depend on it having been run.
        # ⛔ THIS RE-CHECKS THE PIPELINE LEG ONLY — not ``statuses`` and not the
        # fold/ownership axes, which need ``pack_registry`` and cannot be
        # imported here. ``_spec_pipeline`` has already degraded a NON-MAP
        # ``pipeline`` to ``None``, so a non-map never reaches this arm at all.
        # The arm refuses exactly one shape: a pipeline that IS a map and is
        # malformed.
        # ⛔ AND IT REFUSES ONLY THE AXIS THAT IS BROKEN, which is what keeps the
        # module's own invariant true. Dropping the WHOLE entry would compile
        # ``owns_state`` false for that kind, and a false ``owns_state`` is what
        # hands the kind BACK to the built-in connector fold
        # (``cache_projection`` reads it) — the silent re-labelling this
        # function's docstring forbids, arrived at by way of the guard meant to
        # prevent the crash. A spec that also declares ``statuses`` therefore
        # keeps that axis and loses only the pipeline: the kind still owns its
        # state, its status folds still fire, and a STAGE fold on it refuses
        # explicitly later, via ``apply_stage_fold``'s ``no-pipeline``.
        pipeline_decl = _spec_pipeline(spec)
        if pipeline_decl is not None \
                and _validate_pipeline_decl(pipeline_decl):
            if not _spec_statuses(spec):
                log.warning(
                    "core state declaration %r declares a malformed pipeline "
                    "and no statuses axis; skipping it — the kind keeps the "
                    "built-in connector fold (fix it with "
                    "`pack_registry.validate_core_kind_state_decls()`, which "
                    "names every error)", kind)
                continue
            log.warning(
                "core state declaration %r declares a malformed pipeline; "
                "dropping that axis and keeping the declared statuses — no "
                "stage fold can fire for that kind, and the kind still owns "
                "its state (fix it with "
                "`pack_registry.validate_core_kind_state_decls()`, which "
                "names every error)", kind)
            spec = {k: v for k, v in spec.items() if k != "pipeline"}
        cid = None
        if concept_cache is not None:
            hits = concept_cache.resolve_by_label(
                f"{CORE_STATE_NAMESPACE}:{kind}", include_deprecated=True,
            )
            if hits:
                cid = hits[0].id
        if cid is None:
            cid = resolve_kind_concept_id(f"{CORE_STATE_NAMESPACE}:{kind}", table="object")
        _compile_state_surface(
            namespaced=f"{CORE_STATE_NAMESPACE}:{kind}", bare=kind,
            spec=spec, ns_for_events=CORE_STATE_NAMESPACE,
            statuses_by_kind=statuses_by_kind,
            pipelines_by_kind=pipelines_by_kind,
            by_event=by_event, kind_forms=kind_forms,
            concept_id=cid,
            by_concept_event=by_concept_event,
            statuses_by_concept=statuses_by_concept,
            pipelines_by_concept=pipelines_by_concept,
            concept_ids_by_kind=concept_ids_by_kind,
            owns_concept_ids=owns_concept_ids)
    # Phase 3 (#15783): SKOS Concept inheritance — walk ConceptCache so subtypes
    # (e.g., acme:securityBug BROADER -> dev:bug) inherit parent statuses/pipeline/folds.
    if concept_cache is not None:
        from tortoise.concept_cache import BehaviorConflictError

        for rec in concept_cache._concepts.values():
            if rec.status in ("draft", "superseded"):
                continue
            try:
                eff = concept_cache.effective_behavior(rec.id)
                eff_sources = concept_cache.effective_behavior_sources(rec.id)
            except BehaviorConflictError as exc:
                log.warning(
                    "status_folds: concept %r (%s) has conflicting BROADER "
                    "behaviors (%s) — falling back to own behavior only",
                    rec.id, rec.slug, exc,
                )
                eff = dict(rec.behavior)
                eff_sources = {k: rec.id for k in eff}
            if not _spec_declares_state(eff):
                continue
            folds_src_cid = eff_sources.get("folds")
            folds_src = concept_cache.get_concept(folds_src_cid) if folds_src_cid else None
            ns_for_events = (
                (folds_src.pack_id if folds_src and folds_src.pack_id else None)
                or rec.pack_id
                or rec.slug.partition(":")[0]
                or CORE_STATE_NAMESPACE
            )
            bare_name = rec.slug.split(":", 1)[-1]
            # Validate pipeline before compiling if malformed
            p_decl = _spec_pipeline(eff)
            if p_decl is not None and _validate_pipeline_decl(p_decl):
                if not _spec_statuses(eff):
                    continue
                eff = {k: v for k, v in eff.items() if k != "pipeline"}
            _compile_state_surface(
                namespaced=rec.slug, bare=bare_name,
                spec=eff, ns_for_events=ns_for_events,
                statuses_by_kind=statuses_by_kind,
                pipelines_by_kind=pipelines_by_kind,
                by_event=by_event, kind_forms=kind_forms,
                concept_id=rec.id,
                by_concept_event=by_concept_event,
                statuses_by_concept=statuses_by_concept,
                pipelines_by_concept=pipelines_by_concept,
                concept_ids_by_kind=concept_ids_by_kind,
                owns_concept_ids=owns_concept_ids)
    index._concept_cache = concept_cache
    index.statuses_by_kind = statuses_by_kind
    index.pipelines_by_kind = pipelines_by_kind
    index.lifecycle_kinds = frozenset(statuses_by_kind) | frozenset(
        pipelines_by_kind)
    index.kind_forms = frozenset(kind_forms)
    index.by_event = by_event
    index.by_concept_event = by_concept_event
    index.statuses_by_concept = statuses_by_concept
    index.pipelines_by_concept = pipelines_by_concept
    index.concept_ids_by_kind = concept_ids_by_kind
    index.owns_concept_ids = frozenset(owns_concept_ids)
    return index


def _fold_target(namespaced_kind: str, fold: dict) -> FoldTarget | None:
    """One fold entry's resolved :class:`FoldTarget`, or ``None`` when unusable.

    ``validate_status_decl`` has already refused an entry carrying BOTH axes or
    neither, so this reader only has to be total (it runs on the projection hot
    path, against a registry that may be half-loaded).
    """
    stage = fold.get("stage")
    if isinstance(stage, str) and stage:
        return FoldTarget(namespaced_kind, FOLD_AXIS_STAGE, stage)
    status = fold.get("status")
    if isinstance(status, str) and status:
        return FoldTarget(namespaced_kind, FOLD_AXIS_STATUS, status)
    return None


def bare_lifecycle_kind_collisions(packs) -> dict[str, list[str]]:
    """Bare object-kind names a lifecycle is declared for by MORE THAN ONE pack.

    The fold index keys the declaring kind on ``ns:kind`` AND on the bare
    ``kind`` (:meth:`StatusFoldIndex.kind_forms_for`), because the write gate
    stores ``objectKind`` verbatim and admits the bare spelling. So for a
    **bare**-spelled Object two packs that declare a lifecycle for the same
    bare kind name both match and the last declaring pack's fold wins — the
    ambiguity the namespaced dispatch key cannot resolve, because the stored
    value carries no namespace.

    Returns ``{bare_kind: [namespace, ...]}`` for every bare kind claimed by
    more than one lifecycle-declaring pack. ``PackRegistry.load_all`` records
    each one on ``lifecycle_warnings`` (a WARNING, not an error: a
    namespaced Object is never ambiguous, the declaration is otherwise valid,
    and isolating a pack for this would take down a legitimate catalog).
    Empty when every bare lifecycle kind has exactly one declaring pack — the
    shipped catalog's shape.
    """
    owners: dict[str, list[str]] = {}
    for ns, pack in packs.items():
        for kind in getattr(pack, "object_kinds", ()) or ():
            if not _declares_state(pack, kind):
                continue
            owners.setdefault(str(kind), []).append(ns)
    return {
        bare: sorted(nss)
        for bare, nss in owners.items()
        if len(nss) > 1
    }


def builtin_fold_stage(event_kind: str) -> str | None:
    """The compatibility fold's STAGE for an event kind, or ``None``.

    #11824 S0 renamed this from ``builtin_fold_status``: the map's values are
    stage ids of :data:`BUILTIN_CONNECTOR_PIPELINE` now, so a caller that read
    one as a ``status`` would write a position word onto the lifecycle axis —
    the exact defect this slice exists to remove. The name states the axis, so
    the mistake cannot be made by accident.

    The caller must only apply it to an Object whose ``objectKind`` is NOT a
    declared state kind (contract 2) — this function answers only "is this a
    built-in fold key", not "may it apply".
    """
    return BUILTIN_CONNECTOR_FOLDS.get(event_kind)


def builtin_fold_reopens(event_kind: str) -> bool:
    """Does this built-in fold REOPEN the work item (``github.issue.reopened``)?

    A fold that moves a terminal-stage Object back into an active slot must say
    so, because ``pipeline.apply_stage_fold`` applies the same terminal guard
    the ``advance_stage`` verb does — and that guard's escape hatch is an
    explicit ``reopen=True``, never an implicit "the event said so".
    """
    return event_kind in BUILTIN_CONNECTOR_REOPENS
