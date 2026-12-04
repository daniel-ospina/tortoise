"""#2792 — configurable per-graph pipelines (CRM-style stage lifecycles).

A *pipeline* is the ordered, labelled stage list a stage-driven kind moves
through. It has two tiers, mirroring what every production CRM ships
(Salesforce Opportunity stages / HubSpot deal pipelines / Jira workflows):

- **canonical slots** — the small fixed set of *meanings* the graph must
  understand: ``entry``, ``active``, ``suspended``, ``terminal``. A terminal
  stage additionally declares an ``outcome`` (``won`` / ``lost`` /
  ``withdrawn`` / ``completed``). These live in core and are validated here.
- **tenant stages** — the ordered, labelled names a graph owns. A pack may
  declare sensible defaults (``kindDefs[<kind>].pipeline``); each graph may
  override them (add / rename / reorder / retire) without a code change or a
  pack release.

The **current stage is state** on the Object (``pipelineStageId`` /
``pipelineSlot`` / ``pipelineOutcome`` / ``pipelineStageSince`` / ``isClosed``),
so a query always returns one answer (#2792 indicator 5). **History is the
journal**: a stage move is written through the generic entity write surface
(``TortoiseSDK.update_knowledge`` — named ``update_entity`` before #4282
retired it), which journals an ``EntityMutated`` record the
rebuild path replays, so the prior values are retained as dated history without
a second lifecycle axis (the same doctrine ``Object.status`` follows).

This module deliberately does **not** touch the hardcoded connector status fold
(``projection/entities.py``) — that is #2729's charter. ``Object.status`` keeps
its existence-axis meaning (``live``/``superseded``); the pipeline stage is a
separate property, the separation #2826's C14 recommends.

Storage note (why stages are denormalised, not edge-linked): the durability
registry added by #2814 (``projection/__init__.py::_config_classes``) captures
and restores **nodes only**, not edges. A ``:PipelineStage`` therefore carries
its own ``pipelineKey`` rather than being reached through a
Pipeline→PipelineStage edge (a shape the code deliberately never writes), so
pipeline configuration survives ``rebuild_all`` intact.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from tortoise.entity_identity import resolve_entity_id_same_entity

log = logging.getLogger(__name__)

# Label literals live HERE and are imported by ``projection._config_classes``
# (function-locally, to keep the projection → * → projection import cycle
# intact), so a rename cannot silently de-enrol the config class.
PIPELINE_LABEL = "Pipeline"
PIPELINE_STAGE_LABEL = "PipelineStage"

# Canonical slots + terminal outcomes. Fixing THESE (not the stage list) is the
# two-tier rule: "closed" stays reliable after a tenant renames/reorders.
PIPELINE_SLOTS: tuple[str, ...] = ("entry", "active", "suspended", "terminal")
PIPELINE_OUTCOMES: tuple[str, ...] = ("won", "lost", "withdrawn", "completed")

# Stage lifecycle (tenant-editable list membership, not the Object's stage).
STAGE_ACTIVE = "active"
STAGE_RETIRED = "retired"

#: Object props the fold maintains. One home so ``advance_stage`` (the write)
#: and ``current_stage`` (the read) cannot drift: ``current_stage`` builds its
#: projection from this tuple, through ``_STAGE_READ_KEYS``.
STAGE_PROPS: tuple[str, ...] = (
    "pipelineStageId", "pipelineSlot", "pipelineOutcome",
    "pipelineStageSince", "pipelineStageKey", "isClosed",
)
#: The public read key ``current_stage`` returns each ``STAGE_PROPS`` member
#: under. The keys are the read contract; the props are the storage.
_STAGE_READ_KEYS: dict[str, str] = {
    "pipelineStageId": "stageId",
    "pipelineSlot": "slot",
    "pipelineOutcome": "outcome",
    "pipelineStageSince": "since",
    "pipelineStageKey": "pipelineKey",
    "isClosed": "isClosed",
}
#: Raw (unrecognised) stage label parked on the Object for review — the
#: open-world capture of indicator 4 (never dropped, never auto-adopted).
PENDING_PROP = "pipelineStagePending"
#: WHICH pipeline reported the pending label. A SEPARATE prop on purpose:
#: ``pipelineStageKey`` names the pipeline of the Object's *current* stage, and
#: overwriting it with the reporter's key is exactly what disarmed every guard
#: (#2792 review, P1) — one stray unknown observation for another pipeline made
#: ``cur_stage`` unresolvable, so terminal / regression / stale-time were all
#: skipped. The pending pair is written and cleared together.
PENDING_KEY_PROP = "pipelineStagePendingKey"

_TERMINAL_SLOT = "terminal"

#: ── #11824 S0: THE CORE DEFAULT WORK-ITEM PIPELINE ─────────────────────────
#: The connector folds (`status_folds.BUILTIN_CONNECTOR_FOLDS`) used to write
#: ``in_progress`` / ``completed`` as **``Object.status``**. They cannot any
#: more: ``status`` is the four-word LIFECYCLE axis (`lifecycle_vocabulary`),
#: and a progress event is a POSITION (design §3.2, §4). So the folds target a
#: stage of this declared default pipeline instead.
#:
#: WHY A CORE DEFAULT AND NOT A PACK'S. The built-in folds fire on an Object of
#: ANY kind that declares no lifecycle of its own (``status_folds`` contract 2),
#: so there is no single pack to declare the pipeline for them — design §4.2:
#: *"a core kind has no pipeline until a default is declared for it"*. This is
#: that declaration, in core, at the ONE home of the pipeline model (the shape
#: is the shipped one — four slots, ordered stages, an ``outcome`` on a terminal
#: stage; #2792).
#:
#: ``cancelled`` carries ``withdrawn`` and NOT a new outcome: ``PIPELINE_OUTCOMES``
#: is a shipped CLOSED set (``won``/``lost``/``withdrawn``/``completed``,
#: validated below and at every stage write), and a cancellation is precisely a
#: withdrawal. No name here is load-bearing for a reader — the SLOT is (§4.1) —
#: so a graph may rename or reorder these stages without breaking anything.
CORE_WORK_ITEM_PIPELINE_KEY = "core:workitem"
CORE_WORK_ITEM_PIPELINE: dict[str, Any] = {
    "defaultStage": "todo",
    "stages": [
        {"id": "todo", "label": "To do", "order": 0, "slot": "entry"},
        {"id": "in_progress", "label": "In progress", "order": 1,
         "slot": "active"},
        {"id": "done", "label": "Done", "order": 2, "slot": "terminal",
         "outcome": "completed"},
        {"id": "cancelled", "label": "Cancelled", "order": 3,
         "slot": "terminal", "outcome": "withdrawn"},
    ],
}

#: Props a stage write CLEARS — the review queue pair (#2792 indicator 4) and its
#: clock, because a folded stage move settles what a parked raw label asked.
_STAGE_CLEAR_PROPS: tuple[str, ...] = (
    PENDING_PROP, PENDING_KEY_PROP, "pipelineStagePendingAt",
)

#: A stage id must not contain this character. ``stageKey`` is the composite
#: ``f"{pipeline_key}|{stage_id}"`` — the durability registry's single-property
#: node identity — so an unescaped ``|`` INSIDE a stage id makes the composite
#: ambiguous: ``("venture:deal", "a|b")`` and ``("venture:deal|a", "b")``
#: both yield ``venture:deal|a|b``. The second write then rewrites the shared
#: node's ``pipelineKey`` and the first pipeline SILENTLY LOSES that stage
#: (#2792 review, P2). Forbidding the separator in the id keeps the
#: decomposition total (the id half can never contain one), so the composite
#: is injective. The pipeline key itself may keep a ``|``: with a
#: separator-free id, splitting at the LAST ``|`` is unambiguous.
_STAGE_ID_FORBIDDEN = "|"


def _stage_id_error(stage_id: Any) -> str | None:
    """Why ``stage_id`` is not a legal stage id, else ``None``.

    ONE home for the rule, so the pack-declaration validator, ``add_stage``
    and the stage-row write cannot drift on what an id may contain.
    """
    if not isinstance(stage_id, str) or not stage_id.strip():
        return "'id' must be a non-empty string"
    if _STAGE_ID_FORBIDDEN in stage_id:
        return (
            f"'id' {stage_id!r} must not contain {_STAGE_ID_FORBIDDEN!r} — the "
            "composite stage key (pipeline|stage) uses it as its separator, so "
            "an id containing it would collide with another pipeline's stage")
    return None


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _as_utc(ts: Any):
    """Parse an ISO timestamp to an aware UTC datetime, or None if unparsable."""
    if not isinstance(ts, str) or not ts.strip():
        return None
    try:
        dt = datetime.fromisoformat(ts.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt


# ── Declaration validation (called by pack_registry) ──────────────────────


def validate_pipeline_decl(decl: Any) -> list[str]:
    """Validate a ``kindDefs[<kind>].pipeline`` declaration.

    Returns a list of human-readable errors (empty == valid). Shape checked
    here; the declaration is optional, so only a present ``pipeline`` pays.
    """
    errors: list[str] = []
    if not isinstance(decl, dict):
        return [f"'pipeline' must be a map, got {type(decl).__name__}"]
    unknown = sorted(set(decl) - {"stages", "defaultStage"})
    if unknown:
        errors.append(
            f"'pipeline' has unknown key(s) {unknown} "
            f"(allowed: 'stages', 'defaultStage')")
    stages = decl.get("stages")
    if not isinstance(stages, list) or not stages:
        errors.append("'pipeline.stages' must be a non-empty list")
        return errors
    ids: list[str] = []
    labels: list[str] = []
    orders: list[int] = []
    for i, stage in enumerate(stages):
        if not isinstance(stage, dict):
            errors.append(f"pipeline.stages[{i}] must be a map")
            continue
        bad = sorted(set(stage) - {"id", "label", "order", "slot", "outcome"})
        if bad:
            errors.append(f"pipeline.stages[{i}] has unknown key(s) {bad} "
                          "(allowed: 'id', 'label', 'order', 'slot', 'outcome')")
        sid = stage.get("id")
        sid_error = _stage_id_error(sid)
        if sid_error is not None:
            errors.append(f"pipeline.stages[{i}]: {sid_error}")
        else:
            if sid in ids:
                errors.append(f"pipeline.stages[{i}]: duplicate stage id {sid!r}")
            ids.append(sid)
        label = stage.get("label")
        if not isinstance(label, str) or not label.strip():
            errors.append(f"pipeline.stages[{i}]: 'label' must be a non-empty string")
        elif label.strip().casefold() in labels:
            # A label is a stage *reference* (``Pipeline.resolve``), so two
            # stages sharing one makes the reference ambiguous.
            errors.append(
                f"pipeline.stages[{i}]: duplicate stage label {label!r} "
                "(a label is a stage reference, so it must be unique)")
        else:
            labels.append(label.strip().casefold())
        order = stage.get("order")
        if not isinstance(order, int) or isinstance(order, bool) or order < 0:
            errors.append(f"pipeline.stages[{i}]: 'order' must be an int >= 0")
        elif order in orders:
            # The forward/regression judgement is ``target.order <
            # cur_stage.order``, so a move BETWEEN two tied stages is neither
            # forward nor backward and would be applied with no guard at all
            # — the exact shape ``reorder_stages`` refuses. The pack-default
            # path is the only path a graph that never edits its pipeline
            # takes, so the tie must be refused at declaration time too.
            errors.append(
                f"pipeline.stages[{i}]: duplicate stage order {order!r} — "
                "ties make the forward/regression guard non-deterministic")
        else:
            orders.append(order)
        slot = stage.get("slot")
        if slot not in PIPELINE_SLOTS:
            errors.append(
                f"pipeline.stages[{i}]: 'slot' must be one of "
                f"{', '.join(PIPELINE_SLOTS)}, got {slot!r}")
            continue
        outcome = stage.get("outcome")
        if slot == _TERMINAL_SLOT:
            if outcome not in PIPELINE_OUTCOMES:
                errors.append(
                    f"pipeline.stages[{i}]: a terminal stage must declare "
                    f"'outcome' in {', '.join(PIPELINE_OUTCOMES)}, got {outcome!r}")
        elif outcome is not None:
            errors.append(
                f"pipeline.stages[{i}]: 'outcome' is only valid on a terminal "
                f"stage (slot is {slot!r})")
    default = decl.get("defaultStage")
    if default is not None:
        if not isinstance(default, str) or not default.strip():
            errors.append("'pipeline.defaultStage' must be a non-empty string")
        elif default not in ids:
            errors.append(
                f"'pipeline.defaultStage' {default!r} is not one of the "
                f"declared stage ids")
    return errors


def declared_pipeline_for(registry, namespaced_kind: str) -> dict | None:
    """The pack-declared pipeline for a namespaced kind, or None.

    ``namespaced_kind`` is ``{namespace}:{kind}`` (#2767). Iterates the loaded
    packs and returns the first matching ``kindDefs[kind]['pipeline']``.
    """
    if registry is None or ":" not in namespaced_kind:
        return None
    ns, kind = namespaced_kind.split(":", 1)
    pack = registry.packs.get(ns)
    if pack is None:
        return None
    kd = pack.kind_defs.get(kind, {})
    if not isinstance(kd, dict):
        return None
    decl = kd.get("pipeline")
    return decl if isinstance(decl, dict) else None


# ── Data model ────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class PipelineStage:
    stage_id: str
    label: str
    order: int
    slot: str
    outcome: str | None = None
    status: str = STAGE_ACTIVE
    retired_at: str | None = None

    @property
    def is_terminal(self) -> bool:
        return self.slot == _TERMINAL_SLOT


@dataclass
class Pipeline:
    pipeline_key: str
    default_stage_id: str | None
    source: str  # "pack-default" | "graph-override"
    stages: list[PipelineStage] = field(default_factory=list)

    def by_id(self, stage_id: str) -> PipelineStage | None:
        for s in self.stages:
            if s.stage_id == stage_id:
                return s
        return None

    def resolve(self, ref: str) -> PipelineStage | None:
        """Resolve a stage by id (exact) or label (case-insensitive).

        A label is a stage reference, so labels are unique within a pipeline
        (enforced on declaration and by every mutator) and the first match is
        the only match.
        """
        if not isinstance(ref, str) or not ref.strip():
            return None
        probe = ref.strip()
        hit = self.by_id(probe)
        if hit is not None:
            return hit
        low = probe.casefold()
        for s in self.stages:
            # The STORED side is compared trimmed too: labels are canonicalised
            # on write (``add_stage``/``rename_stage``/``_pipeline_from_decl``),
            # and this keeps a pre-existing padded row resolvable rather than
            # parking a stage that exists as an "unknown stage" candidate.
            if s.label.strip().casefold() == low:
                return s
        return None

    def active_stages(self) -> list[PipelineStage]:
        return sorted((s for s in self.stages if s.status == STAGE_ACTIVE),
                      key=lambda s: (s.order, s.stage_id))


@dataclass
class StageMove:
    """Outcome of one stage-transition attempt."""

    applied: bool
    reason: str = ""               # "" | no-stage | unknown-stage |
                                   # unresolvable-current-stage |
                                   # stale-transition | regression-guard |
                                   # terminal-guard
    stage: PipelineStage | None = None
    pending: str | None = None     # raw label parked for review (unknown-stage)

    def __bool__(self) -> bool:  # convenience: `if move:`
        return self.applied


# ── #11824 S0: the stage-move decision, in ONE home ──────────────────────
#
# TWO producers move a stage: the ``advance_stage`` verb (a caller, or a pack's
# own verb) and the connector/pack FOLD (an event, applied inside the
# projection — ``projection/entities.py::_fold_object_status`` and, on a
# rebuild, ``cache_projection.apply_event_stream_folds``). The fold cannot call
# ``advance_stage``: that verb writes through ``sdk.update_entity``, which
# journals — and a fold runs INSIDE the projection, on the live path and on
# every replay, so journaling from it would append records while folding them
# (live ≡ rebuilt is the invariant that forbids it).
#
# So the DECISION is extracted here as pure functions over a ``cur`` dict of the
# object's stage props, and all three routes call it. That is the whole point:
# a fold and a verb that each re-implemented "is this object closed?", "is this
# move backwards?" would drift, and the drift would show up as a rebuild that
# disagrees with the graph.

def stage_move_refusal(cur_stage: PipelineStage | None, target: PipelineStage, *,
                       is_closed: bool = False, reopen: bool = False,
                       correction: bool = False) -> str | None:
    """Why this move is refused, or ``None`` when it may be applied.

    ``is_closed`` is the Object's DURABLE ``isClosed`` marker, and it is the half
    that makes an ending stick: ``pipeline.py``'s own note is that the marker and
    the resolved slot must AGREE — a pack release that reclassifies the stage an
    Object sits in from ``terminal`` to an active slot takes effect immediately,
    yet must not resurrect an object the graph records as closed, and an object
    closed with NO resolvable stage stays closed (``isClosed`` is also written
    through the generic entity surface).

    This is the guard ORDER ``advance_stage`` has always applied, and it is kept
    exactly: terminal first (a closed Object is not reopened by a passing
    mention), then regression (a backward move is history, not state).
    """
    was_closed = bool(is_closed) or (
        cur_stage is not None and cur_stage.is_terminal)
    if was_closed and not (reopen and not target.is_terminal):
        return "terminal-guard"
    # ``reopen`` is the TERMINAL guard's escape hatch, not a general regression
    # opt-out: on a live (non-terminal) Object it must not drop this guard too.
    if (cur_stage is not None and target.order < cur_stage.order
            and not correction and not (reopen and cur_stage.is_terminal)):
        return "regression-guard"
    return None


def stage_move_props(pipeline_key: str, target: PipelineStage,
                     at: str | None) -> dict[str, Any]:
    """The props a stage move writes — the ONE spelling of ``STAGE_PROPS``.

    ``isClosed`` is derived from the TARGET's slot (``stage.is_terminal``), so a
    terminal stage closes durably and a non-terminal one re-opens the marker only
    where the guard above admitted the move (a ``reopen=True`` from a terminal
    stage).

    ⛔ ``at=None`` CLEARS ``pipelineStageSince`` instead of minting a clock, and
    that is what makes a FOLD replay-identical (#11824 S0). A verb has a caller
    and a wall clock; a fold has neither — it runs inside the projection, on the
    live path AND on every rebuild, so ``_now()`` there would record the REPLAY's
    instant and the two routes would disagree on a prop that is in
    ``STAGE_PROPS``. The event itself is the record of when, so the honest value
    for a fold-driven move is "no since recorded" — clearing also stops a
    previous move's clock from reading as this move's.
    """
    props: dict[str, Any] = {
        "pipelineStageId": target.stage_id,
        "pipelineSlot": target.slot,
        "pipelineOutcome": target.outcome or "",
        "pipelineStageSince": at,
        "pipelineStageKey": pipeline_key,
        "isClosed": target.is_terminal,
    }
    for prop in _STAGE_CLEAR_PROPS:
        props[prop] = None
    return props


def apply_stage_fold(cur: dict, pipeline_key: str, decl: dict | None,
                     stage_ref: str, *, reopen: bool = False,
                     at: str | None = None,
                     correction: bool = False) -> tuple[str | None, dict]:
    """Fold ONE event-reported stage onto an Object's stage state.

    Pure: ``cur`` is what the Object currently holds (``stageId`` / ``slot`` /
    ``since`` / ``pipelineKey`` / ``isClosed`` — the ``current_stage`` read keys,
    spelled the same so a caller passes its own read straight in), ``decl`` is
    the declared pipeline (a pack's, or ``CORE_WORK_ITEM_PIPELINE``), and the
    return is ``(refusal_reason, props_to_write)`` — ``props_to_write`` is empty
    when refused, so a caller cannot write a refused move by accident.

    Reasons are the verb's own vocabulary augmented by the fold's two:
    ``no-pipeline`` (nothing declared — a configuration error, distinct from an
    unrecognised stage) and ``unknown-stage`` (the target is not in the
    declaration).

    ⚠️ **BOUND (#13143 review, note 2) — the fold and the ``advance_stage`` verb
    can resolve DIFFERENT declarations for the same row.** The verb resolves
    through :func:`effective_pipeline`, which prefers a graph ``:Pipeline``
    override; this function resolves ``decl``, and BOTH of its callers pass the
    PACK declaration (``projection/entities.py``: ``index.pipeline_for(kind)``;
    ``cache_projection``'s replay: the same index, or
    ``BUILTIN_CONNECTOR_PIPELINE``). So on a graph that edited a pipeline
    (copy-on-write override) a fold can write a stage the override RETIRED, and
    the ``pipelineSlot`` / ``pipelineOutcome`` it stores carry the pack's opinion
    rather than the graph's. The reopen path is NOT affected:
    ``stage_move_refusal`` keys ``was_closed`` off the DURABLE ``isClosed``
    marker, which the fold writes from the pack declaration, so
    ``advance_stage(..., reopen=True)`` still admits the move.

    ⛔ Do NOT fix this on the live side alone. The replay path
    (``cache_projection``) reads the pack index and the record carries no
    pipeline override, so a live-only override read would make the live fold and
    the rebuilt fold disagree — the exact live ≢ rebuilt asymmetry this slice
    exists to close (#10189). The fix needs the override on the REPLAY path (the
    #2814 config registry), which is why it is recorded as a follow-up on #11824
    rather than patched here.
    """
    if not decl or not decl.get("stages"):
        return "no-pipeline", {}
    pipe = _pipeline_from_decl(pipeline_key, decl)
    target = pipe.resolve(stage_ref)
    if target is None or target.status != STAGE_ACTIVE:
        return "unknown-stage", {}
    cur_stage = None
    cur_id = cur.get("stageId")
    cur_key = cur.get("pipelineKey")
    if cur_id:
        if cur_key and not _same_kind(cur_key, pipeline_key):
            # A stage id from ANOTHER pipeline must not be read as this one's
            # current stage: silently skipping the guards is the resurrection
            # vector `advance_stage` refuses as a cross-pipeline move.
            return "cross-pipeline", {}
        cur_stage = pipe.by_id(cur_id)
        if cur_stage is None:
            # FAIL CLOSED, exactly as the verb does on declaration drift: an
            # unresolvable current stage must not fall through to the write,
            # because that rewrites ``isClosed`` and resurrects a closed Object.
            return "unresolvable-current-stage", {}
    reason = stage_move_refusal(cur_stage, target,
                                is_closed=bool(cur.get("isClosed")),
                                reopen=reopen, correction=correction)
    if reason is not None:
        return reason, {}
    return None, stage_move_props(pipeline_key, target, at)



# ── Graph reads ───────────────────────────────────────────────────────────


def _row_to_stage(props: dict) -> PipelineStage:
    outcome = props.get("outcome")
    return PipelineStage(
        stage_id=props.get("stageId", ""),
        label=(props.get("label") or "").strip(),
        order=int(props.get("order") or 0),
        slot=props.get("slot", "entry"),
        outcome=outcome if outcome else None,
        status=props.get("status") or STAGE_ACTIVE,
        retired_at=props.get("retiredAt") or None,
    )


def _read_override(graph, pipeline_key: str) -> Pipeline | None:
    rows = graph.query(
        "MATCH (p:Pipeline {pipelineKey:$k}) RETURN p.defaultStageId, "
        "p.source",
        params={"k": pipeline_key}).result_set
    if not rows:
        return None
    default_id, source = rows[0][0], rows[0][1]
    srows = graph.query(
        "MATCH (s:PipelineStage {pipelineKey:$k}) "
        "RETURN s.stageId, s.label, s.order, s.slot, s.outcome, s.status, "
        "s.retiredAt ORDER BY s.order, s.stageId",
        params={"k": pipeline_key}).result_set
    stages = [_row_to_stage({
        "stageId": r[0], "label": r[1], "order": r[2], "slot": r[3],
        "outcome": r[4], "status": r[5], "retiredAt": r[6]}) for r in srows]
    return Pipeline(pipeline_key, default_id or None, source or "graph-override",
                    stages)


def _pipeline_from_decl(pipeline_key: str, decl: dict) -> Pipeline:
    stages = [
        PipelineStage(
            # Canonicalise on write: ``resolve`` trims the probe and
            # ``_label_owner`` compares trimmed, so an untrimmed stored label
            # passed every uniqueness check but could not be resolved by its
            # natural spelling (a YAML ``label: " Draft "`` reached that state).
            stage_id=s["id"], label=s["label"].strip(), order=s["order"],
            slot=s["slot"], outcome=s.get("outcome") or None)
        for s in decl["stages"]
    ]
    default = decl.get("defaultStage")
    if default is None:
        active = sorted(stages, key=lambda s: (s.order, s.stage_id))
        default = active[0].stage_id if active else None
    return Pipeline(pipeline_key, default, "pack-default", stages)


def effective_pipeline(graph, pipeline_key: str, *,
                       declared: dict | None = None) -> Pipeline:
    """The effective pipeline: the graph's ``:Pipeline`` record when it has
    copied-on-write one, else the pack-declared default.

    Never writes — a graph that has not overridden anything reads the pack
    default on the fly (so pre-existing graphs need no migration).
    """
    override = _read_override(graph, pipeline_key)
    if override is not None:
        return override
    if declared is None:
        return Pipeline(pipeline_key, None, "pack-default", [])
    return _pipeline_from_decl(pipeline_key, declared)


def list_stages(graph, pipeline_key: str, *, declared: dict | None = None,
                include_retired: bool = False) -> list[PipelineStage]:
    pipe = effective_pipeline(graph, pipeline_key, declared=declared)
    stages = pipe.stages if include_retired else pipe.active_stages()
    return sorted(stages, key=lambda s: (s.order, s.stage_id))


def current_stage(graph, object_ref: str) -> dict:
    """The Object's current stage state (one answer, no chain-walking).

    The projection is built from ``STAGE_PROPS``, so a prop the fold writes is
    a prop this read returns — the two cannot drift.

    The coordinate is resolved route-then-refuse (#3633), never by a
    hand-rolled ``name = $n OR id = $n ... LIMIT 1``: same-name coexistence is
    legal (#3590 D2), and the bare ``LIMIT 1`` silently picked one carrier, so
    this read could answer from the wrong Object.
    """
    # #12120: over the WRITER's folded union — and #13034: with the currency
    # predicate OFF for the NAME arm. This read's whole subject is an object's
    # POSITION, and a closed object is exactly the one whose position must stay
    # readable (to report `isClosed`, and for `advance_stage`'s terminal guard
    # and explicit reopen). Resolving it through the live-only arm made the
    # position axis refuse to name the records it exists to describe — measured:
    # `current_stage(<a closed object>)` answered `{}` and `advance_stage`
    # reported "no Object named …" for an Object that plainly exists. Design §6
    # puts this on the by-name arm: asking by name IS the request.
    oid = resolve_entity_id_same_entity(graph, "Object", object_ref,
                                        live_only=False)
    if oid is None:
        return {}
    cols = ", ".join(f"o.{p}" for p in STAGE_PROPS)
    rows = graph.query(
        f"MATCH (o:Object {{id:$oid}}) "
        f"RETURN o.name, {cols}, o.{PENDING_PROP}",
        params={"oid": oid}).result_set
    if not rows:
        return {}
    r = rows[0]
    out: dict[str, Any] = {"name": r[0]}
    for i, prop in enumerate(STAGE_PROPS, start=1):
        out[_STAGE_READ_KEYS[prop]] = r[i]
    out["outcome"] = out["outcome"] or None
    out["isClosed"] = (bool(out["isClosed"])
                       if out["isClosed"] is not None else False)
    out["pending"] = r[len(STAGE_PROPS) + 1]
    return out


def unknown_stage_candidates(graph, *, pipeline_key: str | None = None) -> list[dict]:
    """The review queue for unrecognised stage labels (indicator 4).

    A candidate is an Object carrying ``pipelineStagePending`` — the raw label
    extraction reported that is not in the effective pipeline. It is retained
    (journaled with the write) and surfaced here; it is NEVER auto-adopted.
    """
    if pipeline_key:
        # The reporter's key is ``pipelineStagePendingKey`` — NOT
        # ``pipelineStageKey``, which names the pipeline of the Object's
        # *current* stage and stays untouched by a park (P1).
        rows = graph.query(
            "MATCH (o:Object) WHERE o.pipelineStagePending IS NOT NULL "
            "AND o.pipelineStagePendingKey = $k "
            "RETURN o.name, o.pipelineStagePending, o.pipelineStagePendingAt",
            params={"k": pipeline_key}).result_set
    else:
        rows = graph.query(
            "MATCH (o:Object) WHERE o.pipelineStagePending IS NOT NULL "
            "RETURN o.name, o.pipelineStagePending, o.pipelineStagePendingAt, "
            "o.pipelineStagePendingKey").result_set
    if pipeline_key:
        return [{"name": r[0], "rawLabel": r[1], "seenAt": r[2]}
                for r in rows]
    return [{"name": r[0], "rawLabel": r[1], "seenAt": r[2], "pipelineKey": r[3]}
            for r in rows]


# ── Graph writes (pipeline configuration) ─────────────────────────────────


def _write_stage(graph, pipeline_key: str, stage: PipelineStage,
                 *, created_at: str | None = None) -> None:
    # The write is the LAST line of defence for the composite identity: a
    # direct ``seed_pipeline`` bypasses ``add_stage`` and a hand-built
    # declaration, and a ``|`` in the id would then hijack another pipeline's
    # stage node (see ``_STAGE_ID_FORBIDDEN``).
    stage_id_error = _stage_id_error(stage.stage_id)
    if stage_id_error is not None:
        raise ValueError(stage_id_error)
    # The node identity is COMPOSITE (``pipelineKey|stageId``): the declared
    # ``id`` is pack-local, so two pipelines may legitimately both declare
    # ``stg_contact``. The user-facing ``stageId`` stays per-pipeline; the
    # composite is what makes the durability registry's single-property
    # identity sound.
    graph.query(
        "MERGE (s:PipelineStage {stageKey:$sk}) "
        "SET s.pipelineKey=$k, s.stageId=$sid, s.label=$label, s.order=$order, "
        "s.slot=$slot, s.outcome=$outcome, s.status=$status, "
        "s.retiredAt=$retiredAt, "
        "s.createdAt=coalesce(s.createdAt, $createdAt)",
        params={
            "sk": _stage_key(pipeline_key, stage.stage_id),
            "sid": stage.stage_id, "k": pipeline_key, "label": stage.label,
            "order": stage.order, "slot": stage.slot,
            "outcome": stage.outcome, "status": stage.status,
            "retiredAt": stage.retired_at,
            "createdAt": created_at or _now(),
        })


def _stage_key(pipeline_key: str, stage_id: str) -> str:
    return f"{pipeline_key}|{stage_id}"


def _touch_pipeline(graph, pipeline_key: str, *, actor: str = "") -> None:
    """Bump the override's version and stamp the edit (audit trail, R10)."""
    graph.query(
        "MATCH (p:Pipeline {pipelineKey:$k}) "
        "SET p.version=coalesce(p.version, 0) + 1, p.updatedAt=$at, "
        "p.updatedBy=$by",
        params={"k": pipeline_key, "at": _now(), "by": actor})


def _write_pipeline(graph, pipe: Pipeline, *, actor: str = "") -> None:
    # ⚠️ `p.kind` is the pipeline KEY, not an ontology kind (#9068). It looks
    # like a widening write — the key is namespaced by convention
    # (`venture:deal`) and `kind` is one of the properties
    # `pack_state.graph_kind_namespaces` mines the graph's approved pack set
    # from — and it WAS one: before #9068 the mining leg read `kind` off any
    # label, so materialising this override put `venture` into a graph that
    # never approved that pack (measured: `['dev'] -> ['dev', 'venture']`).
    # The fix is in the READER (`pack_state._LABEL_SCOPED_KIND_KEYS`: the bare
    # `kind` slot is read only off ontology labels, and a `:Pipeline` is not
    # one), NOT here: gating this write instead would start refusing
    # legitimate pipeline edits, because a namespaced pipeline key is a real
    # pipeline name and not a pack kind. Renaming the property would be a
    # pipeline-model change (every stored override carries it).
    graph.query(
        "MERGE (p:Pipeline {pipelineKey:$k}) "
        "SET p.kind=$kind, p.defaultStageId=$defaultStageId, p.source=$source, "
        "p.version=coalesce(p.version, 0) + 1, p.updatedAt=$at, p.updatedBy=$by",
        params={
            "k": pipe.pipeline_key, "kind": pipe.pipeline_key,
            "defaultStageId": pipe.default_stage_id, "source": pipe.source,
            "at": _now(), "by": actor})


def seed_pipeline(graph, pipeline_key: str, declared: dict, *,
                  actor: str = "") -> Pipeline:
    """Materialise a graph override from the pack-declared default.

    Copy-on-write: this is what the first edit calls, and it is idempotent for
    an already-overridden graph (the existing override is returned untouched).
    """
    existing = _read_override(graph, pipeline_key)
    if existing is not None:
        return existing
    pipe = _pipeline_from_decl(pipeline_key, declared)
    pipe.source = "graph-override"
    for stage in pipe.stages:
        _write_stage(graph, pipeline_key, stage)
    _write_pipeline(graph, pipe, actor=actor)
    return pipe


def _base_pipeline(graph, pipeline_key: str, declared: dict | None) -> Pipeline:
    """The graph's pipeline as it stands NOW, without materialising one.

    ``_require_override`` performs the copy-on-write SEED — a durable write
    (``:Pipeline`` + every ``:PipelineStage``, both enrolled in #2814's
    authoritative config registry). Validating an edit through it meant a
    REFUSED edit still flipped the graph to ``source="graph-override"``, so
    ``effective_pipeline`` short-circuited on the override forever and a later
    pack release no longer reached the graph (and this change exposes no verb
    that returns a graph to ``pack-default``). The mutators therefore validate
    against THIS side-effect-free read and only seed once the edit is known to
    be legal.
    """
    existing = _read_override(graph, pipeline_key)
    if existing is not None:
        return existing
    if declared is None:
        raise ValueError(
            f"no pipeline is declared for {pipeline_key!r} and the graph has "
            "no override — nothing to edit")
    return _pipeline_from_decl(pipeline_key, declared)


def _require_override(graph, pipeline_key: str, declared: dict | None,
                      *, actor: str) -> Pipeline:
    """The graph's override to edit.

    An override already in the graph is editable WITHOUT the pack declaration:
    the pack may be unloaded or renamed, and refusing then made every mutator
    unusable on a graph that owned a perfectly editable pipeline — with a
    message that misstated the reason. The declaration is only required to
    CREATE an override (copy-on-write).
    """
    existing = _read_override(graph, pipeline_key)
    if existing is not None:
        return existing
    if declared is None:
        raise ValueError(
            f"no pipeline is declared for {pipeline_key!r} and the graph has "
            "no override — nothing to edit")
    return seed_pipeline(graph, pipeline_key, declared, actor=actor)


def _label_owner(pipe: Pipeline, label: str, *,
                 exclude_stage_id: str | None = None) -> PipelineStage | None:
    """The stage already carrying ``label`` (case-insensitive), if any.

    A label is a stage reference (``Pipeline.resolve``), so two stages sharing
    one makes the reference ambiguous — and the winner used to depend on the
    store's row order.
    """
    low = label.strip().casefold()
    for s in pipe.stages:
        if s.stage_id == exclude_stage_id:
            continue
        if s.label.strip().casefold() == low:
            return s
    return None


def add_stage(graph, pipeline_key: str, *, stage_id: str, label: str,
              slot: str, outcome: str | None = None, order: int | None = None,
              declared: dict | None = None, actor: str = "") -> PipelineStage:
    """Add a tenant stage. Validated against the canonical slot vocabulary."""
    if slot not in PIPELINE_SLOTS:
        raise ValueError(f"slot must be one of {PIPELINE_SLOTS}, got {slot!r}")
    if slot == _TERMINAL_SLOT and outcome not in PIPELINE_OUTCOMES:
        raise ValueError(
            f"a terminal stage must declare outcome in {PIPELINE_OUTCOMES}, "
            f"got {outcome!r}")
    if slot != _TERMINAL_SLOT and outcome is not None:
        raise ValueError(f"outcome is only valid on a terminal stage, slot={slot!r}")
    stage_id_error = _stage_id_error(stage_id)
    if stage_id_error is not None:
        raise ValueError(stage_id_error)
    if not label or not label.strip():
        raise ValueError("label must be non-empty")
    label = label.strip()
    pipe = _base_pipeline(graph, pipeline_key, declared)
    if pipe.by_id(stage_id) is not None:
        raise ValueError(f"stage id {stage_id!r} already exists in {pipeline_key!r}")
    dup = _label_owner(pipe, label)
    if dup is not None:
        raise ValueError(
            f"label {label!r} is already used by stage {dup.stage_id!r} in "
            f"{pipeline_key!r}; a label is a stage reference, so it must be "
            "unique")
    if order is None:
        order = max((s.order for s in pipe.stages), default=0) + 1
    else:
        # An explicit ``order`` carries the SAME constraint as a declared one.
        # The forward/regression judgement is ``target.order <
        # cur_stage.order``, so a tie makes a move between the two stages
        # neither forward nor backward and it is applied with no guard at all
        # — the shape ``validate_pipeline_decl`` and ``reorder_stages`` both
        # refuse. Without this check the tenant EDIT path re-created the very
        # tie the declaration path had just been hardened against.
        if isinstance(order, bool) or not isinstance(order, int) or order < 0:
            raise ValueError(f"order must be an int >= 0, got {order!r}")
        if any(s.order == order for s in pipe.stages):
            raise ValueError(
                f"order {order!r} is already used by another stage in "
                f"{pipeline_key!r}; ties make the forward/regression guard "
                "non-deterministic")
    # The edit is legal: only NOW seed the copy-on-write override (a refused
    # edit must not materialise one — see ``_base_pipeline``).
    _require_override(graph, pipeline_key, declared, actor=actor)
    stage = PipelineStage(stage_id=stage_id, label=label, order=order,
                          slot=slot, outcome=outcome)
    _write_stage(graph, pipeline_key, stage)
    _touch_pipeline(graph, pipeline_key, actor=actor)
    return stage


def rename_stage(graph, pipeline_key: str, stage_id: str, label: str, *,
                 declared: dict | None = None, actor: str = "") -> PipelineStage:
    """Rename a stage's label. ``stageId`` is unchanged, so every Object
    sitting in the stage — and every derived flag — is unaffected."""
    if not label or not label.strip():
        raise ValueError("label must be non-empty")
    label = label.strip()
    pipe = _base_pipeline(graph, pipeline_key, declared)
    stage = pipe.by_id(stage_id) or pipe.resolve(stage_id)
    if stage is None:
        raise ValueError(f"unknown stage {stage_id!r} in {pipeline_key!r}")
    dup = _label_owner(pipe, label, exclude_stage_id=stage.stage_id)
    if dup is not None:
        raise ValueError(
            f"label {label!r} is already used by stage {dup.stage_id!r} in "
            f"{pipeline_key!r}; a label is a stage reference, so it must be "
            "unique")
    _require_override(graph, pipeline_key, declared, actor=actor)
    graph.query(
        "MATCH (s:PipelineStage {stageKey:$sk}) SET s.label=$label",
        params={"sk": _stage_key(pipeline_key, stage.stage_id), "label": label})
    _touch_pipeline(graph, pipeline_key, actor=actor)
    # Return the POST-write state: ``stage`` was read before the write, so its
    # label is stale. A caller using the return value (the obvious shape, and
    # the one ``add_stage``/``retire_stage`` honour) would otherwise see the
    # pre-rename label while ``list_stages`` reports the new one.
    return PipelineStage(stage.stage_id, label, stage.order, stage.slot,
                         stage.outcome, stage.status, stage.retired_at)


def reorder_stages(graph, pipeline_key: str, ordered_stage_ids: list[str], *,
                   declared: dict | None = None, actor: str = "") -> list[PipelineStage]:
    """Set the order of the ACTIVE stages from ``ordered_stage_ids``.

    Every active stage must appear exactly once — a partial order would leave
    ties that make the forward/regression guard non-deterministic."""
    pipe = _base_pipeline(graph, pipeline_key, declared)
    active = {s.stage_id for s in pipe.active_stages()}
    if len(ordered_stage_ids) != len(active) or set(ordered_stage_ids) != active:
        raise ValueError(
            "ordered_stage_ids must list every active stage exactly once "
            f"(active={sorted(active)}, got={ordered_stage_ids})")
    # The edit is legal: only now seed the copy-on-write override.
    _require_override(graph, pipeline_key, declared, actor=actor)
    out: list[PipelineStage] = []
    # The renumber must not collide with a RETIRED stage's order. ``retire_stage``
    # leaves those rows (and the Objects sitting in them) in place, so
    # renumbering the active block from 1 blindly re-created the very tie
    # ``validate_pipeline_decl`` and ``add_stage`` refuse — and a tie makes the
    # forward/regression guard (``target.order < cur_stage.order``)
    # non-deterministic, applying the move with NO guard (the same call is
    # refused as ``regression-guard`` without the tie). Allocate the smallest
    # unused positive integers instead, so the result is total; the retired
    # stages keep their own orders (pushing them behind the active block would
    # make every move OUT of a retired stage a backward one).
    used = {s.order for s in pipe.stages if s.status != STAGE_ACTIVE}
    nxt = 1
    for sid in ordered_stage_ids:
        while nxt in used:
            nxt += 1
        order = nxt
        used.add(order)
        nxt += 1
        stage = pipe.by_id(sid)
        graph.query(
            "MATCH (s:PipelineStage {stageKey:$sk}) SET s.order=$order",
            params={"sk": _stage_key(pipeline_key, sid), "order": order})
        out.append(PipelineStage(stage.stage_id, stage.label, order, stage.slot,
                                 stage.outcome, stage.status, stage.retired_at))
    _touch_pipeline(graph, pipeline_key, actor=actor)
    return out


def retire_stage(graph, pipeline_key: str, stage_id: str, *,
                 declared: dict | None = None, actor: str = "") -> PipelineStage:
    """Retire a stage — it stops being offered, but Objects sitting in it keep
    their stage (never silently moved). The default stage cannot be retired."""
    pipe = _base_pipeline(graph, pipeline_key, declared)
    stage = pipe.by_id(stage_id) or pipe.resolve(stage_id)
    if stage is None:
        raise ValueError(f"unknown stage {stage_id!r} in {pipeline_key!r}")
    if pipe.default_stage_id == stage.stage_id:
        raise ValueError(
            f"cannot retire the default stage {stage.stage_id!r}; set another "
            "default first")
    _require_override(graph, pipeline_key, declared, actor=actor)
    at = _now()
    graph.query(
        "MATCH (s:PipelineStage {stageKey:$sk}) "
        "SET s.status=$status, s.retiredAt=$at",
        params={"sk": _stage_key(pipeline_key, stage.stage_id),
                "status": STAGE_RETIRED, "at": at})
    _touch_pipeline(graph, pipeline_key, actor=actor)
    return PipelineStage(stage.stage_id, stage.label, stage.order, stage.slot,
                         stage.outcome, STAGE_RETIRED, at)


def set_default_stage(graph, pipeline_key: str, stage_id: str, *,
                      declared: dict | None = None, actor: str = "") -> None:
    pipe = _base_pipeline(graph, pipeline_key, declared)
    stage = pipe.by_id(stage_id) or pipe.resolve(stage_id)
    if stage is None or stage.status != STAGE_ACTIVE:
        raise ValueError(f"unknown or retired stage {stage_id!r} in {pipeline_key!r}")
    _require_override(graph, pipeline_key, declared, actor=actor)
    graph.query(
        "MATCH (p:Pipeline {pipelineKey:$k}) SET p.defaultStageId=$d",
        params={"k": pipeline_key, "d": stage.stage_id})
    _touch_pipeline(graph, pipeline_key, actor=actor)


# ── Stage movement ────────────────────────────────────────────────────────


def _resolve_object(graph, ref: str) -> tuple[str, dict] | None:
    """The Object coordinate, resolved route-then-refuse (#3633).

    A hand-rolled ``name = $n OR id = $n ... LIMIT 1`` silently picked one of
    two same-name live carriers (#3590 D2), so a stage could be journaled onto
    the WRONG Object and the terminal/regression/stale guards evaluated
    against the wrong current stage. The resolver routes a name to exactly one
    id and REFUSES on ambiguity; the props are then read by that id.
    """
    # #12120: over the WRITER's folded union (see the note on the sibling site);
    # #13034: `live_only=False` for the same reason — a stage MOVE must find a
    # closed Object, or the terminal guard and `reopen=True` are unreachable by
    # name, which is the resurrection this module's guards exist to stop.
    oid = resolve_entity_id_same_entity(graph, "Object", ref, live_only=False)
    if oid is None:
        return None
    rows = graph.query(
        "MATCH (o:Object {id:$oid}) "
        "RETURN o.id, o.name, o.pipelineStageId, o.pipelineSlot, "
        "o.pipelineStageSince, o.pipelineStageKey, o.objectKind, o.isClosed",
        params={"oid": oid}).result_set
    if not rows:
        return None
    r = rows[0]
    return r[0] or oid, {
        "name": r[1], "stageId": r[2], "slot": r[3], "since": r[4],
        "pipelineKey": r[5], "objectKind": r[6], "isClosed": r[7]}


def _binds_core_work_item(cur: dict, pipeline_key: str) -> bool:
    """True when the CORE default work-item pipeline may bind this Object.

    The kind binding (``advance_stage``'s first guard) is that a pipeline key
    equals the Object's namespaced ``objectKind`` (#2767). The CORE default is
    the ONE legitimate exception, and it is an exception the built-in connector
    fold CREATES: ``status_folds.BUILTIN_CONNECTOR_FOLDS`` fires on an Object of
    ANY kind that declares no lifecycle of its own, so it stamps
    ``pipelineStageKey='core:workitem'`` on e.g. a ``dev:issue`` (pinned by
    ``tests/test_cache_projection.py::_assert_folded_stage``).

    ⛔ WITHOUT THIS, THE DOCUMENTED REOPEN ROUTE DID NOT EXIST (#11824 S0
    review, P2). ``advance_stage(<id>, 'core:workitem', …, reopen=True)`` is
    what ``lifecycle_vocabulary``'s ``completed`` repair and
    ``status_folds``' terminal-slot note both prescribe as the way back from a
    terminal STAGE, and it raised twice: the kind binding refused (the kind is
    ``dev:issue``, not ``core:workitem``) and, one line later,
    ``effective_pipeline`` returned an EMPTY pipeline because no pack declares
    ``core:workitem``. So the population the built-in folds retired had no
    performable route back at all — for ``pm:cardCompleted``, which has no
    reopening fold (only ``github.issue.reopened`` exists), a mistaken close was
    permanent.

    The exemption is deliberately NARROW — it grants nothing to a pipeline key
    the row is not already ON. ``cur['pipelineKey']`` must ALREADY be the core
    default, i.e. the row was placed there by a fold, so this cannot be used to
    stamp an arbitrary kind onto the core pipeline (nor the core pipeline onto an
    arbitrary Object), which is the vector the kind binding exists to stop.
    """
    return (pipeline_key == CORE_WORK_ITEM_PIPELINE_KEY
            and cur.get("pipelineKey") == CORE_WORK_ITEM_PIPELINE_KEY)


def _same_kind(a: object, b: object) -> bool:
    """Are ``a`` and ``b`` the SAME kind under the engine's own alias rule?

    A core kind is stored BARE (``goal``) and the engine also spells it
    ``core:goal`` — ``pack_registry.expand_kind`` declares the two forms ONE
    kind (``CORE_ALIASED_KINDS``, #11000), which is why the extraction gate and
    the write doors accept either. The kind BINDING must agree, or a pipeline
    declared for a core kind is unreachable by the verb that can reopen it:
    ``advance_stage(<goal>, 'core:goal', …, reopen=True)`` would compare
    ``'goal' != 'core:goal'`` and raise, leaving a terminal stage on a core kind
    with no documented way back — the same class of defect
    :func:`_binds_core_work_item` documents for the built-in folds (#11824 S0
    review P2, #11927).

    ⛔ THE ALIAS IS BOUNDED BY THE CORE KIND VOCABULARY, and that bound is the
    whole correctness argument. Stripping ``core:`` from BOTH sides would be too
    wide: a bare spelling is a first-class stored form of a PACK kind too
    (``status_folds`` registers ``venture:tranche`` AND ``tranche``, which is why
    the fold index is form-widened), so the naive rule says
    ``tranche`` == ``core:tranche`` — and then a caller could bind the pipeline
    key ``core:tranche`` to a venture Object, stamp
    ``pipelineStageKey='core:tranche'``, and permanently inert that kind's own
    folds (they resolve as ``cross-pipeline`` afterwards). A bare/``core:`` pair
    is therefore ONE kind only when the bare name IS a core kind —
    ``pack_registry.CORE_ALIASED_KINDS``, the very set the registry registers
    ``k ≡ core:k`` for, so this binding agrees with ``expand_kind`` by
    construction instead of by a second, independently-drifting rule.

    ⛔ WHAT THAT AGREEMENT COVERS, so the sentence above cannot be read wider than
    it is: ``expand_kind`` implements the registry's DECLARED spellings only, so
    ``registry.expand_kind('workitem')`` is ``['workitem']`` and
    ``registry.expand_kind('core:workitem')`` is ``['core:workitem']`` — two
    DISJOINT lists — while this function answers ``True`` for the same pair. (It
    is a :class:`~tortoise.pack_registry.PackRegistry` METHOD, not a module-level
    function; ``from tortoise.pack_registry import expand_kind`` is an
    ``ImportError``.) The case-folded legs below are therefore a BINDING-ONLY
    enlargement: they decide whether one pipeline key may bind one row, and they
    widen no READ door. Do not "fix" ``expand_kind`` to match this: a read filter
    that folded case would start returning rows whose stored kind differs only in
    casing, which is ``read_filter_kinds``' question and not this one (#11679,
    #15213 review).

    ⛔ NOT ``CORE_KIND_STATE_DECLS``, which is what this function consulted first
    and which asks the WRONG question. A declaration answers "does this kind have
    a pipeline", not "is this spelling the same kind" — so bounding on it made
    the alias 0 kinds wide while the table ships EMPTY, and
    ``advance_stage(<goal>, 'core:goal', …, declared=<pipeline>)`` began raising
    ``pipeline 'core:goal' does not apply to …`` on input that works on main. The
    ``declared=`` and graph-override routes serve a pipeline the table never saw,
    which is why the alias cannot depend on the table at all.

    It is deliberately local rather than an import of
    ``pack_registry.expand_kind``: ``status_folds`` imports THIS module, so a
    module-level import of ``pack_registry`` here would close the cycle. The
    function-local import below reads a module-level FROZENSET, not the
    registry's lazily-built index, so it needs no instance and no build.

    ⛔ THE EQUALITY IS CASE-FOLDED TOO, NOT ONLY THE MEMBERSHIP, and the two
    spellings of ONE kind must agree in every direction they can be compared.
    Folding only the membership left the alias False for the MIXED pair
    ``('WorkItem', 'core:workitem')`` — the registry casing on the bare side
    against this module's own lowercase connector key — which is exactly the
    situation this docstring motivates the fold with (measured on
    ``82abff163863``; #15213). All four forms therefore name one kind:
    ``kind``, ``kind.lower()``, ``core:kind``, ``core:kind.lower()``, in both
    directions. The bound is untouched: the pair must still name a member of
    ``CORE_ALIASED_KINDS``, so ``tranche``/``investment``/``contract`` stay
    refused under every casing (a pack kind is never a member).

    ⛔ SAME NAME, BARE, DIFFERENT CASING is the second leg (``'WorkItem'`` vs
    ``'workitem'``). It is bounded the same way — the name must BE a core kind —
    so a pack kind's casings stay refused (``'Tranche'`` vs ``'tranche'`` is
    ``False``). What it removes is the BINDING refusal for a caller who passes a
    bare pipeline key for a row stored in the other casing; whether a core
    declaration is then FOUND is ``_core_declared_pipeline``'s case-SENSITIVE
    lookup, so the caller's spelling still has to match
    ``CORE_KIND_STATE_DECLS``'s key — a mismatch fails closed with ``no pipeline
    is configured`` rather than binding something else.

    ⛔ THAT LAST SENTENCE DESCRIBES THE TABLE ROUTE ONLY, and there are TWO
    routes it does not cover. The first is ``declared=`` (measured on this head:
    with the table empty,
    ``advance_stage(sdk, 'G1', 'Goal', 'achieved', declared=GOAL_PIPELINE)``
    applies and stamps ``pipelineStageKey='Goal'`` — the caller's spelling — where
    before this fold it raised ``pipeline 'Goal' does not apply``). That is not a
    new widening: the ``declared=`` route has ALWAYS stamped the caller's key
    verbatim, which is why the tested intended form of it is the non-canonical
    ``core:goal`` (see
    ``test_a_core_kind_binds_under_the_core_spelling_with_no_declaration``). The
    second is a graph ``:Pipeline`` override, which ``effective_pipeline`` reads
    FIRST and keys on the caller's EXACT ``pipeline_key`` (``_read_override``,
    ``MATCH (p:Pipeline {pipelineKey:$k})``) — so a row stored ``'Goal'`` resolves
    an override spelled ``'Goal'`` with no ``declared=`` at all. The fold admits
    every casing of the KIND NAME under the canonical lowercase ``core:`` prefix,
    not "one more" (``'goal'``/``'GOAL'``/``'core:Goal'`` all reach them;
    ``'Core:Goal'`` does not — the prefix itself is not folded), so the PERSISTED
    key is the caller's, not the registry's — a caller that cares about the stored
    spelling must pass it.

    ⛔ WHERE THAT ROUTES, AND WHERE IT DOES NOT. Inside ``pipeline.py`` every
    comparison the STORED ``pipelineStageKey`` takes part in uses this predicate
    (the binding and the three cross-pipeline guards), and so does
    ``planned_occurrence``'s plan resolver, which was a byte equality until
    #15215's review P1 measured that the writer could stamp ``'core:Plan'`` and
    the resolver then refuse the plan it had just admitted.

    ⛔ ``_binds_core_work_item`` IS THE ONE EXACT COMPARISON HERE, AND IT IS
    DELIBERATELY WIDER, IN THE OTHER DIRECTION. It grants the core pipeline to a
    row ALREADY STAMPED with the exact key, WHATEVER THE ROW'S KIND — so it
    ADMITS rows this function REFUSES (measured: a ``dev:issue`` row the connector
    fold stamped ``core:workitem`` has ``_same_kind('dev:issue', 'core:workitem')``
    False and ``_binds_core_work_item`` True, and the move applies), and refuses
    none that this function admits. Read it that way round, because the opposite
    reading is the dangerous one: this is the route back out of a terminal stage
    for the whole connector-folded population (#11824 S0), NOT dead code that
    ``_same_kind`` "already covers".

    ⛔ AND IT IS NOT EVERY READER — one already disagrees, in the opposite
    direction. ``github_indexer``'s ``_declared_stage_slot`` looks the stored key
    up in ``_PIPELINE_DECLS`` exactly, so a row a writer stamped
    ``'core:WorkItem'`` resolves HERE and mints no issue-state transition THERE.
    That is the #13299 class — the transition reader must resolve the way the fold
    does — it is on the READ side, and it is tracked there rather than patched in
    a change whose subject is the binding predicate. This paragraph is not a claim
    that every reader folds.

    ⛔ WHICH IS NOT THE SAME AS "the persisted spelling is free". Comparing a
    persisted key against the DECLARATION TABLE or a GRAPH OVERRIDE is still
    EXACT — ``_core_declared_pipeline``'s ``CORE_KIND_STATE_DECLS.get(kind)`` is
    case-SENSITIVE and ``_read_override`` matches ``pipelineKey`` byte for byte —
    so a declared-less move under a non-canonical persisted spelling fails closed
    with ``no pipeline is configured``. Measured on this head: with the table
    seeded ``{"goal": GOAL_DECL}``, the ``declared=`` move that stamps
    ``pipelineStageKey='Goal'`` is followed by a declared-less move under that
    SAME spelling which raises, while ``'goal'`` applies. The BINDING is accepted
    either way; what the caller's spelling costs is the lookup that follows it.

    ⛔ BOTH SIDES PREFIXED IS A THIRD LEG, not a variant of the loop below. The
    loop's ``":" not in bare`` guard exists to keep a NAMESPACED operand from
    being read as a bare name, so two ``core:`` spellings match neither
    orientation and fall through to ``False``. That is the pair a caller hits
    with a row STORED as ``core:WorkItem`` (the canonical prefixed spelling, 159
    rows in #5202's production census) advanced under this module's connector
    key ``core:workitem``: it answered False on ``82abff163863`` and the move was
    refused as ``does not apply``, i.e. the same stranded route by a different
    leg. Decision, recorded rather than left implicit: the two prefixed forms of
    one core kind ARE the same kind, folded exactly as the bare forms are and
    bounded by the same vocabulary.
    """
    if not isinstance(a, str) or not isinstance(b, str):
        return False
    if a == b:
        return True
    prefix = "core:"
    # SECOND LEG — same name, bare, different casing. Bounded by the vocabulary
    # exactly as the alias is, so a pack kind's casings stay refused.
    if a.lower() == b.lower() and _is_core_kind_name(a):
        return True
    for prefixed, bare in ((a, b), (b, a)):
        if prefixed.startswith(prefix) and bare and ":" not in bare:
            if prefixed[len(prefix):].lower() != bare.lower():
                return False
            return _is_core_kind_name(bare)
    if a.startswith(prefix) and b.startswith(prefix):
        # BOTH PREFIXED — see the third leg in the docstring. The bound is the
        # same vocabulary, so ``core:tranche`` vs ``core:Tranche`` stays False.
        stripped = a[len(prefix):]
        if stripped.lower() != b[len(prefix):].lower():
            return False
        return _is_core_kind_name(stripped)
    return False


def _is_core_kind_name(name: str) -> bool:
    """Is ``name`` one of the CORE kinds the ``core:`` alias applies to?

    ``pack_registry`` registers ``_equivalent(kind, f"core:{kind}")`` for every
    member of ``CORE_ALIASED_KINDS``, unconditionally — that constant is
    therefore the ONE home of "is this spelling a core kind", and reading it is
    what makes :func:`_same_kind` agree with ``expand_kind``.

    The import is function-local for the same reason
    :func:`_core_declared_pipeline`'s is: ``pack_registry`` imports
    ``status_folds``, which imports THIS module, so the edge exists only at call
    time. It reads a module-level frozenset, so there is no index to go stale.

    ⛔ THE TEST IS CASE-INSENSITIVE, AND THAT IS NOT LENIENCY. ``CORE_ALIASED_KINDS``
    records the kind the way the REGISTRY declares it — ``WorkItem``, capitalised —
    while an Object stores the kind the way the extractor writes it, BARE AND
    LOWERCASE (``workitem``, ``tortoise/extractor.py``'s GitHub issue/PR mint), and
    this module's own connector key is the lowercase ``core:workitem``. A
    case-SENSITIVE membership therefore answered ``False`` for the ONE core kind
    that ships a pipeline: ``advance_stage(sdk, 'W1', 'core:workitem', 'in_progress')``
    applied on ``main`` (``0802c9836a``) and raised
    ``pipeline 'core:workitem' does not apply to 'W1'`` on ``f3a50447c7`` — a
    regression this bound introduced, measured before and after. Case-folding
    admits nothing new about a PACK kind: ``tranche`` is not a member under any
    casing, which is the half the bound exists for.

    FAILS CLOSED on an import failure: the alias is an ENLARGEMENT of what binds
    a pipeline, so a binding rule that cannot load its vocabulary must refuse the
    enlargement rather than grant it. (Unreachable in practice — anything that can
    import this module can import the registry.)
    """
    try:
        from tortoise.pack_registry import CORE_ALIASED_KINDS
    except Exception:  # pragma: no cover - import-cycle guard, never expected
        return False
    if name in CORE_ALIASED_KINDS:
        return True
    # Case-folded: see the docstring — the registry spells ``WorkItem``, the graph
    # stores ``workitem``, and the connector key is ``core:workitem``.
    lowered = name.lower()
    return any(kind.lower() == lowered for kind in CORE_ALIASED_KINDS)


def _core_declared_pipeline(pipeline_key: str) -> dict | None:
    """The CORE-OWNED pipeline declared for ``pipeline_key``, or ``None``.

    #11927 makes a core kind able to declare a state surface, and a ``pipeline``
    on that surface has no pack to resolve it through —
    ``declared_pipeline_for`` reads ``registry.packs`` and would answer ``None``
    for every core kind. Without this lookup a core-declared pipeline would be
    writable by a fold (which passes the declaration explicitly from the index)
    and UNREACHABLE by ``advance_stage``, i.e. exactly the no-route-back shape
    :func:`_binds_core_work_item` was written to close.

    The import is function-local because ``status_folds`` imports this module at
    module level (it re-exports ``CORE_WORK_ITEM_PIPELINE``); a module-level
    import here would close the cycle. ``pipeline_key`` is either
    ``core:<kind>`` or the bare ``<kind>`` — both spellings resolve to the one
    declaration, and the bare form is the one a caller is most likely to type.
    """
    if not isinstance(pipeline_key, str) or not pipeline_key:
        return None
    try:
        from tortoise.status_folds import CORE_KIND_STATE_DECLS
    except Exception:  # pragma: no cover - import-cycle guard, never expected
        return None
    kind = pipeline_key[len("core:"):] if pipeline_key.startswith("core:") \
        else pipeline_key
    spec = CORE_KIND_STATE_DECLS.get(kind)
    if not isinstance(spec, dict):
        return None
    decl = spec.get("pipeline")
    return decl if isinstance(decl, dict) else None


def advance_stage(sdk, object_ref: str, pipeline_key: str, stage_ref: str, *,

                  at: str | None = None, source: str = "", reopen: bool = False,
                  correction: bool = False, reason: str = "",
                  declared: dict | None = None) -> StageMove:
    """Apply one observed stage transition to an Object.

    The write goes through ``sdk.update_knowledge`` — the ONE generic entity
    write since #4282 retired ``update_entity`` — so it is journaled
    (``EntityMutated``) and replayed on every rebuild, and the history is the
    dated record sequence.

    Guards (the resurrection vector the design names):
    - **kind binding** — the pipeline key must equal the Object's namespaced
      ``objectKind`` (#2767), so no Object can be advanced through a pipeline
      that is not its own; an Object with no namespaced kind cannot be bound
      to any pipeline and is refused. The ONE exception is the CORE default
      work-item pipeline (``_binds_core_work_item``): a row a built-in
      connector fold already stamped with ``pipelineStageKey='core:workitem'``
      may be advanced through it, because no pack declares that key and the
      fold fires on Objects of any kind — without it the terminal stage those
      folds write could never be reopened, which is the recoverability the
      design claims (§4.1: the SLOT carries the meaning, and a terminal stage
      can be reopened).
    - **unresolvable current stage** — an Object whose stored stage does not
      resolve in the effective pipeline is refused, never advanced: skipping
      the guards is the resurrection vector. The refusal has no public
      escape hatch (a repair verb is #2728); a drifted Object is repaired at
      the configuration level, not by forcing the move through.
    - **no stage reported** — a non-string/empty ``stage_ref`` is a no-op (it
      is absence, not an unrecognised label, so it is not parked).
    - **unknown stage** — not resolved by id or label → the raw label is parked
      on ``pipelineStagePending`` for review and the current stage state is NOT
      changed (``pipelineStageKey`` is left alone — see ``PENDING_KEY_PROP``).
    - **terminal guard** — a closed Object is not reopened by a passing
      mention. "Closed" is the Object's durable ``isClosed`` marker **or** a
      terminal current stage, so a pack release that reclassifies the stage's
      slot cannot resurrect it; only an explicit ``reopen=True`` to a
      non-terminal stage moves it.
    - **regression guard** — a backward move is recorded as history but not
      applied unless ``correction=True``. ``reopen`` opts out only for a move
      OUT of a terminal stage (a reopen is inherently backward); it is not a
      regression opt-out for a live Object.
    - **stale-transition guard** — a transition whose valid time precedes the
      Object's current ``pipelineStageSince`` is not applied (out-of-order
      processing), unless ``correction=True``.
    """
    graph = sdk._get_proj().g
    stage_ts = at or _now()
    resolved = _resolve_object(graph, object_ref)
    if resolved is None:
        raise ValueError(f"no Object named or identified by {object_ref!r}")
    oid, cur = resolved

    # A pipeline keys on the NAMESPACED kind (#2767), so the Object's kind is
    # the binding. Without it, any Object could be advanced through any
    # pipeline, and a caller's wrong key was accepted silently — the vector
    # that made the P1 resurrection reachable.
    kind = cur.get("objectKind")
    if not isinstance(kind, str) or not kind.strip():
        # An absent/blank kind cannot bind ANY pipeline, so it must fail
        # closed rather than skipping the binding (a legacy/raw-Cypher Object
        # was otherwise advanceable through any pipeline and permanently
        # stamped with that pipeline's key).
        raise ValueError(
            f"{object_ref!r} carries no namespaced objectKind, so no pipeline "
            f"can be bound to it (refusing {pipeline_key!r})")
    if not _same_kind(kind, pipeline_key) and not _binds_core_work_item(
            cur, pipeline_key):
        raise ValueError(
            f"pipeline {pipeline_key!r} does not apply to {object_ref!r}: its "
            f"kind is {kind!r} (a pipeline keys on the namespaced kind)")

    # The CORE default is declared HERE rather than in a pack (design §4.2: *"a
    # core kind has no pipeline until a default is declared for it"*), so a
    # caller could not have resolved it through ``declared_pipeline_for`` and
    # the lookup below would have returned an empty pipeline — the second half
    # of the "no route back" defect ``_binds_core_work_item`` documents. An
    # explicit ``declared`` (and a graph override, read first inside
    # ``effective_pipeline``) still wins, so a tenant that copied the pipeline
    # on write, or renamed its stages, keeps that declaration.
    if declared is None and pipeline_key == CORE_WORK_ITEM_PIPELINE_KEY:
        declared = CORE_WORK_ITEM_PIPELINE
    # #11927: a CORE-OWNED declaration is the one case no registry can answer —
    # `declared_pipeline_for` reads `registry.packs`, and a core kind has no
    # pack. Read AFTER the built-in default so the connector pipeline keeps
    # winning for `core:workitem` (it is not in the core table).
    if declared is None:
        declared = _core_declared_pipeline(pipeline_key)

    pipe = effective_pipeline(graph, pipeline_key, declared=declared)
    if not pipe.stages:
        # A MISSING pipeline is a configuration error, distinct from an
        # unrecognised stage: parking every value as a candidate would hide a
        # graph that was never configured (or whose stages were all retired).
        raise ValueError(
            f"no pipeline is configured for {pipeline_key!r} — declare one in "
            "the pack or override one on this graph before advancing stages")
    if not isinstance(stage_ref, str) or not stage_ref.strip():
        # "No stage reported" is NOT an unrecognised label: coercing it with
        # ``str()`` parked a review candidate literally named "None". The
        # queue is only trustworthy if it holds labels a human could act on.
        return StageMove(applied=False, reason="no-stage")

    target = pipe.resolve(stage_ref)
    if target is None or target.status != STAGE_ACTIVE:
        # Open-world capture: park the RAW reported label, never drop it and
        # never auto-adopt it as a stage. The park writes ONLY the pending
        # pair — ``pipelineStageKey`` stays the pipeline of the CURRENT stage,
        # or the guards below could not be evaluated against it (P1).
        raw = stage_ref.strip()
        sdk.update_knowledge(oid, pipelineStagePending=raw,
                          pipelineStagePendingAt=stage_ts,
                          pipelineStagePendingKey=pipeline_key)
        return StageMove(applied=False, reason="unknown-stage", pending=raw)

    cur_key = cur.get("pipelineKey")
    if cur.get("stageId") and cur_key and not _same_kind(cur_key, pipeline_key):
        # Reached only for an Object whose kind could not bind it: a stage id
        # from another pipeline must not be read as this one's current stage,
        # and silently skipping the guards is the resurrection vector.
        raise ValueError(
            f"{object_ref!r} is currently on pipeline {cur_key!r}, not "
            f"{pipeline_key!r}; a cross-pipeline move cannot be guarded")
    cur_stage = None
    if cur.get("stageId"):
        if _same_kind(cur_key, pipeline_key):
            cur_stage = pipe.by_id(cur["stageId"])
        if cur_stage is None:
            # FAIL CLOSED. An unresolvable current stage (declaration drift:
            # the pack renamed/dropped the id the Object sits in; a missing
            # ``pipelineStageKey``; a corrupt/legacy value) must NOT fall
            # through to the write. Falling through skipped the terminal,
            # regression and stale-time guards and then rewrote
            # ``isClosed``, resurrecting a closed Object — the same
            # resurrection vector the cross-pipeline branch above refuses.
            # Refuse the move; the persisted state is left untouched.
            return StageMove(applied=False,
                             reason="unresolvable-current-stage", stage=target)
    if cur_stage is not None and not correction:
        # Valid-time ordering (the CRM bitemporal shape): a meeting held in
        # January but processed in March must not regress a February close.
        prev_t, in_t = _as_utc(cur.get("since")), _as_utc(stage_ts)
        if prev_t is not None and in_t is not None and in_t < prev_t:
            return StageMove(applied=False, reason="stale-transition", stage=target)
    # The durable closed marker is the Object's ``isClosed`` prop, NOT the
    # effective declaration's slot. A graph that has not overridden its
    # pipeline reads the pack default on the fly, so a pack release that
    # reclassifies the stage the Object sits in from ``terminal`` to an
    # active slot takes effect immediately; keying stickiness off the
    # resolved slot alone then skipped this guard and the write rewrote
    # ``isClosed=True`` to ``False`` — a durable, journaled resurrection.
    # The two sources must AGREE: an Object the graph records as closed
    # stays closed, whatever the live declaration now says about its slot.
    #
    # The marker is also INDEPENDENT of the current stage: an Object the graph
    # records as closed with no resolvable stage (``isClosed`` is written
    # through the generic entity surface — ``create_object(..., isClosed=
    # True)``, ``update_knowledge(id, isClosed=True)``, or the #2728 repair verb
    # that clears ``pipelineStageId`` while the marker remains) was reopened by
    # an ordinary later mention, because this check used to live inside
    # ``if cur_stage is not None``. That is the mirror of the
    # ``unresolvable-current-stage`` refusal above and is refused the same way.
    was_closed = bool(cur.get("isClosed")) or (
        cur_stage is not None and cur_stage.is_terminal)
    if was_closed and not (reopen and not target.is_terminal):
        return StageMove(applied=False, reason="terminal-guard", stage=target)
    # ``reopen`` is the TERMINAL guard's escape hatch, not a general
    # regression opt-out: on a live (non-terminal) Object it dropped this
    # guard too and applied a silent backward move. The regression guard's
    # documented opt-out is ``correction``; a reopen still has to travel
    # FROM a terminal stage to be a reopen at all.
    #
    # #11824 S0: BOTH guards above are now the shared pure decision
    # (``stage_move_refusal``), which the connector/pack FOLD also calls
    # (``apply_stage_fold``) — the fold cannot go through this verb (it runs
    # inside the projection, which must not journal), so a second copy of
    # "is it closed / is it backwards" here is exactly the drift that would
    # let a rebuild disagree with the live graph.
    _refusal = stage_move_refusal(cur_stage, target, is_closed=was_closed,
                                  reopen=reopen, correction=correction)
    if _refusal is not None:
        return StageMove(applied=False, reason=_refusal, stage=target)

    props: dict[str, Any] = stage_move_props(pipeline_key, target, stage_ts)
    if source:
        props["pipelineStageSource"] = source
    if reason:
        props["pipelineStageReason"] = reason
    sdk.update_knowledge(oid, **props)
    return StageMove(applied=True, stage=target)


def declared_pipelines(registry) -> dict[str, dict]:
    """``{namespaced_kind: pipeline_decl}`` for every pack-declared pipeline.

    The enumerate-the-universe helper a Settings surface (#2728) reads."""
    out: dict[str, dict] = {}
    if registry is None:
        return out
    for p in registry.packs.values():
        for kind, kd in (p.kind_defs or {}).items():
            if isinstance(kd, dict) and isinstance(kd.get("pipeline"), dict):
                out[f"{p.namespace}:{kind}"] = kd["pipeline"]
    return out
