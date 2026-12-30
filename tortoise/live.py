"""Shared live-only status predicate for EP factor extraction (#780, #2422).

Draft Points/operators must never contribute to live posteriors: extraction
(Phase 2) writes Points as ``status: draft``, and without a filter at
factor-extraction time EP would propagate drafts into live posteriors
(nuclear-risk mitigation R1/R7/R8, insight-mining epic §4.5).

Terminal Points (``retracted`` / ``superseded`` / ``archived`` / ``outdated``
status, the legacy ``deprecated`` status, or the legacy ``outdated=true`` flag
that ``invalidate_point`` writes without touching status) must NEVER
contribute — a dead claim's ghost must not vote (eval-spec P6.3; ontology §5
terminal states; #2422). The canonical set is ``TERMINAL_EXCLUDED_STATUSES``
(``TERMINAL_STATUS_VALUES | {"deprecated"}``). The terminal exclusion is
UNCONDITIONAL: ``include_draft=True`` re-includes DRAFTS only, never terminal
points.

“Ended” has TWO sources, and the predicate reads BOTH (#13034, design §6 in
``docs/plans/2026-11-15-state-lifecycle-and-pipelines.md``): the LIFECYCLE WORD
(the status vocabulary above, plus the legacy ``outdated`` flag) and the
POSITION AXIS — the durable ``isClosed`` marker, or a stage in the ``terminal``
pipeline slot (``pipeline.py``). Either axis alone is an ending. The position
half is what makes an ending durable: once ``isClosed`` is set, re-resolving
what slot the object's stage plays cannot resurrect it (``pipeline.py:924-943``).
Its two Python/Cypher surfaces are :func:`is_position_ended` and the position
conjuncts of :func:`_terminal_excluded` / :func:`is_terminal_status`.

NO reader re-spells the predicate: ``_live_only`` is the ONE spelling, and it is
called from every factor-extraction, pricing and display site (``ep``, ``sdk``,
``analyze``, ``why``, ``projection``, ``weights`` — the census grows with every
reader, so it is deliberately NOT restated here; this header said "ALL FOUR",
then "ALL FIVE", and each number was stale within a release). The list below
is the factor-extraction family that must agree on ``include_draft``, so
``include_draft=True`` re-includes drafts identically everywhere:

- ``TortoiseEP._affected_claims`` / ``TortoiseEP._affected_factors`` (ep.py)
- ``extract_svbp_factors`` (projection/__init__.py — graph-wide SVBP path)
- ``_bfs_select_operators`` (analyze.py)
- ``_select_subgraph`` (sdk.py)
- ``compute_operator_weight`` (weights.py — the ONE dampener read, #9962: a
  withdrawn or draft mitigation must not price an operator either)

Note: Tortoise's epistemic layer and Expectation Propagation (EP) mechanism
are patent pending (patent application filed).
"""

from __future__ import annotations

import contextlib
import json
import threading

from .money import MONEY_VALUE_FIELDS
from .percent import PERCENT_VALUE_FIELDS
from .quantity import QUANTITY_VALUE_FIELDS

#: The Event create-time defaults `projection/entities.py::_upsert_event` writes
#: for a property its payload did not state (#12949). Fold doors stamp these into
#: the payload BEFORE journaling so the journal, the record row and the live node
#: carry one property map. Raw writers that genuinely omitted them (historical
#: pre-#12949 lines, a repair re-emit of a legacy node) must NOT be filled — the
#: record placement records only stated values.
EVENT_FOLD_DEFAULTS: dict[str, object] = {
    "subject": "",
    "object": "",
    "startedAt": "",
    "participants": [],
    "classificationLevel": "internal",
    "format": "jsonl",
}


def fill_event_fold_defaults(event: dict) -> dict:
    """Stamp the six fold defaults on an Event payload about to be folded.

    Handles both the flat and the nested (``{"event": {...}}``) carriers.
    Only an absent or ``None`` value is filled, matching ``_upsert_event``'s
    ``_or_absent`` semantics; a stated value — including ``""`` — is preserved.
    """
    inner = event.get("event")
    target = inner if isinstance(inner, dict) else event
    for key, default in EVENT_FOLD_DEFAULTS.items():
        if target.get(key) is None:
            target[key] = list(default) if isinstance(default, list) else default
    return event

# #16297 review 2: in-process per-reading-Event write lock. The reading-value
# gate reads the stored Event and the commit MERGEs it a moment later; two
# threads targeting the SAME event id can interleave that read and that write,
# so the gate grades a state the commit no longer finds (the TOCTOU window).
# Serializing the lookup→commit window per event id closes the within-process
# race — the same per-key ``RLock`` pattern the SDK already uses for Source
# (`_source_merge_lock_for`) and index runs (`_index_run_lock_for`).
#
# ⛔ CROSS-PROCESS BOUNDARY (stated, not claimed away): an in-process lock
# cannot serialize two Python PROCESSES sharing one FalkorDB/record store. That
# boundary is NOT closable without an external primitive (a database advisory
# lock, or a conditional MERGE that re-checks the prior row inside the write).
# The guard still runs immediately before the commit inside the lock, so the
# worst a multi-process race can do is let two processes both pass the guard
# and last-writer-win on a value the guard refused for one of them — the same
# residual a conditional-MERGE design would need to close at the storage layer.
_reading_event_lock_guard = threading.Lock()
_reading_event_locks: dict[str, threading.RLock] = {}


def reading_event_lock_for(event_id: str) -> threading.RLock:
    """The per-event-id ``RLock`` serializing a reading Event's read→write.

    #16297 review 3: the id is NORMALISED to its base-``str`` content before
    keying the registry, so a ``str`` subclass whose ``__hash__`` lies resolves
    to the SAME lock as the plain ``str`` of identical content — two threads
    addressing one node (one with ``"ev1"``, one with ``K("ev1")``) must not
    serialize on two different locks.
    """
    if isinstance(event_id, str):
        event_id = str.__str__(event_id)
    with _reading_event_lock_guard:
        lock = _reading_event_locks.get(event_id)
        if lock is None:
            lock = threading.RLock()
            _reading_event_locks[event_id] = lock
        return lock

# ══════════════════════════════════════════════════════════════════════════
# #2901 — THE canonical Point-status partition. ONE declaration, imported by
# every reader that must skip non-current Points.
#
# Do NOT re-declare a status set at a call site. A hand-written subset is how
# ``outdated`` was omitted from three reader filters (#2901: github_indexer,
# audit_beta_gate, 1714_dedup_observation) and a superseded/outdated claim was
# then served as the CURRENT statement. Import ``TERMINAL_EXCLUDED_STATUSES``
# from HERE instead.
#
# The partition has TWO canonical halves, and BOTH are imported, never
# re-spelled: the terminal DENY-list (``TERMINAL_EXCLUDED_STATUSES`` /
# ``_terminal_excluded``) and the CURRENT allow-list
# (``CURRENT_POINT_STATUS_VALUES`` / ``_current_status_clause``). A hand-written
# ``IN ['draft', 'live']`` at a call site is the allow-list's mirror of the same
# defect — a status added to the vocabulary is silently DROPPED — and three
# such literals lived in ``tortoise/sdk.py`` until #4058.
#
# live.py is the LEAF status module: ``tortoise/sdk.py`` imports it (sdk.py:
# ``from .live import TERMINAL_EXCLUDED_STATUSES``), so the module can be
# imported by every consumer without a cycle. Because it is below sdk.py it
# cannot import the full vocabulary (``POINT_STATUS_VALUES``, canonical in
# ``tortoise/sdk.py``) at import time. The partition below is therefore held
# to that vocabulary by ``tests/test_terminal_status_vocabulary.py``, which
# proves every WRITE word is current-or-hidden and that no ending a writer may
# set is served as current (#11824 S0 split the two sets — design §8); the READ
# set's absolute width is a literal pin in ``tests/test_lifecycle_guards.py``.
# An unclassified status REDs ``tests/test_terminal_status_vocabulary.py`` (not the pin above).
# (A parity test, not import-time coercion, is the guard: the alternative —
# declaring POINT_STATUS_VALUES here — would need sdk.py to stop declaring it,
# and a circular import makes the reverse direction impossible.)
# ══════════════════════════════════════════════════════════════════════════

#: The staged (not-yet-published) status, as ONE literal. A draft is CURRENT
#: (not-yet-published, not dead) but EP-INERT: every factor-extraction call site
#: excludes it via ``_live_only``, so EP never measures a draft and no posterior
#: is ever computed for one. Read surfaces that must RENDER a draft (label it,
#: demote it below live, refuse to show a belief number) import THIS rather than
#: re-spelling ``'draft'`` at the call site (#2598) — the same "one literal, no
#: per-surface re-declaration" rule ``TERMINAL_EXCLUDED_STATUSES`` above is under.
DRAFT_STATUS = "draft"
ARCHIVED_STATUS = "archived"

#: The non-terminal members of the Point vocabulary — a Point in one of these
#: is CURRENT (draft is not-yet-published, not dead).
CURRENT_POINT_STATUS_VALUES = frozenset({DRAFT_STATUS, "live"})

#: The READ-side terminal members (ontology §5). ⚠️ The READER's set, not the
#: writer's: `#11824` S0 narrowed the write vocabulary to four words and nothing
#: is backfilled, so a reader must still hide these (design §8).
TERMINAL_STATUS_VALUES = frozenset(
    {"retracted", "superseded", "outdated", ARCHIVED_STATUS})

#: ``deprecated`` is here because it must be HIDDEN, not because it is
#: unwritable: `#11824` S0 made it a WRITE word too (``lifecycle_vocabulary``),
#: and ``tests/test_lifecycle_guards.py:85-97`` records that reversal — the
#: pre-S0 note here claimed the opposite. ``superseded`` NAMES ITS SUCCESSOR,
#: so a row where nothing replaced the statement needs ``deprecated`` to say
#: "this ended and nothing was put in its place". #2901 inverse-shape ruling
#: stands: the EXCLUSION set below, not ``TERMINAL_STATUS_VALUES`` — the
#: recall_state test setting ``n.status = 'deprecated'`` is legacy data.
LEGACY_NON_CURRENT_STATUS_VALUES = frozenset({"deprecated"})

#: Every status a read surface (FTS/vector/structural, EP factor extraction,
#: recall_state, the SDK query paths, the indexers) must treat as NOT current.
#: ``None``/absent status is separately LIVE (legacy nodes — see
#: ``_terminal_excluded``'s NULL handling).
TERMINAL_EXCLUDED_STATUSES = (
    TERMINAL_STATUS_VALUES | LEGACY_NON_CURRENT_STATUS_VALUES)


#: The pipeline slot whose role is ENDED (design §4/§6). Declared HERE rather
#: than imported, because ``live.py`` is the LEAF: ``pipeline.py`` imports
#: ``entity_identity``, which imports this module, so importing pipeline at
#: import time would close a cycle. `pipeline.PIPELINE_SLOTS` is the authority
#: for the slot vocabulary and ``PipelineStage.is_terminal`` is the authority
#: for this role; `tests/test_13034_currency_rule_reads_position.py` pins the two
#: together, so this literal cannot drift into a slot pipeline does not have.
#: ⛔ Do not read the role from a stage NAME anywhere: a pack may call its
#: terminal stage ``released``/``written-off``/``signed`` (§4.1).
TERMINAL_STAGE_SLOT = "terminal"


def ending_axes(status, outdated: bool = False, *, is_closed=None,
                stage_slot=None) -> tuple[str, ...]:
    """WHICH sources record this thing as ENDED — the ONE declaration of the rule.

    The currency rule has two axes and four markers (§6):

    * the LIFECYCLE WORD — ``status`` in :data:`TERMINAL_EXCLUDED_STATUSES`, or
      the legacy ``outdated`` flag (``invalidate_point`` sets the flag and
      leaves the status untouched);
    * the POSITION AXIS — the durable ``isClosed`` marker, or a stage in the
      ``terminal`` pipeline slot (§4/§6).

    Any ONE of them is an ending. Empty tuple = still current.

    ⛔ WHY A TUPLE AND NOT A BOOL. The two callers of this rule need different
    halves of ONE answer, and they used to get there by re-spelling it: a
    PARTICIPATION decision needs the boolean, and a DIAGNOSTIC needs to say
    which axis ended the record — and the pre-#13450 spelling of the diagnostic
    printed a closed node as ``live`` because it only knew about the word. The
    boolean is therefore DERIVED from the names here
    (:func:`is_terminal_status` / :func:`is_position_ended`), so a predicate and
    its diagnostic cannot disagree by construction. Every marker is reported
    (not first-match-wins): a record ended on two axes must not hide one.

    ``status``/``outdated`` are the word axis, read exactly as they always were
    — ``(status or "")`` so an ABSENT status is LIVE (the legacy-node rule, and
    since #9974 R1 the ordinary birth state of a status-less
    Object/Subject), and ``outdated`` by ``bool()``. ``is_closed`` is read by
    ``bool()`` too, matching how ``advance_stage`` reads the marker
    (``bool(cur.get("isClosed"))``), so a truthy non-boolean legacy value is an
    ending on both reads. A stage the caller did not resolve (``None``) is NOT
    an ending, and neither is a slot in ``entry``/``active``/``suspended``:
    those say how far along a thing is, never whether the commitment still
    stands (§4). ⛔ The slot is compared to the ROLE, never a stage NAME — a pack
    may call its terminal stage ``released``/``written-off``/``signed`` (§4.1).

    ⛔ ONE STORED VALUE, TWO ANSWERS — THE FALSY NON-BOOLEAN RESIDUAL (#14671
    review, P2). ``bool()`` here and the Cypher reads (:func:`_terminal_excluded`
    KEEP direction ``coalesce(n.isClosed, false) = false``, and
    :func:`_terminal_expression`'s ``<> false``) agree on every BOOLEAN, on NULL
    and on every TRUTHY non-boolean — and they PART on a FALSY non-boolean.
    Measured at this head's FalkorDB, one stored value per row, read back through
    both Cypher comparisons:

    | stored ``isClosed`` | ``coalesce(v,false) = false`` (KEEP) | ``<> false`` | this function |
    |---|---|---|---|
    | ``true`` / ``false`` | dropped / kept | TRUE / FALSE | ended / current |
    | ``1``, ``"yes"`` | dropped | TRUE | ended |
    | ``0``, ``0.0``, ``""`` | **dropped** | **TRUE** | **current** |

    So on a falsy non-boolean the two Cypher directions AGREE that the marker is
    an ending while this function calls it current: the row is silently DROPped
    from every Cypher KEEP set — the drop direction, not the keep one — and an
    EP input priced by the Python arm is treated as ended by the Cypher arms.
    ⛔ THIS ONE IS REACHABLE, unlike ``outdated`` (:func:`_terminal_expression`
    states the same asymmetry for that flag, but the flag is server-managed,
    ``_sanitize_props`` refuses it on the passthrough and the journal fold
    enforces its type): ``isClosed`` rides the props passthrough VERBATIM, so
    ``update_knowledge(id, isClosed=0)`` stores the integer — the shape
    ``tortoise/indexer/github_indexer.py``'s props-door note documents
    (``SET n += $props`` applies the caller's props unchanged; ``isClosed`` is no
    reserved name, so nothing coerces it). The residual is INHERITED from
    #13034's ``= false`` conjunct, not introduced by the participation read this
    rule serves; the fix is to normalise at INTAKE (``bool()`` on write), and
    until that lands this paragraph IS the record.
    ⛔ **AND A CAST IN THE PREDICATE IS NOT A SUBSTITUTE FOR THAT — MEASURED on
    this head's engine:** ``toBoolean(0)`` is ``false`` and ``toBoolean(1)`` is
    ``true``, but ``toBoolean('yes')`` and ``toBoolean('')`` are ``NULL``, so a
    ``coalesce(toBoolean(n.isClosed), false) = false`` conjunct would keep a
    stored ``"yes"`` (which ``bool()`` calls an ENDING) — it moves the
    divergence to the silent-KEEP direction instead of closing it. Normalising
    at the WRITE door is the only spelling that makes the two reads agree on
    every value a caller can store.
    Do not "fix" it by making the Python side agree with the Cypher one — that
    would end a node on a value the caller said nothing about, which is the
    silent-drop direction this rule exists to close.

    ⛔ ``goalState`` is deliberately NOT a fifth marker: it is a legacy arm in
    ``derived_invalidation``, not part of this rule (§6).

    ⛔ THE SLOT IS COMPARED EXACTLY, NEVER STRIPPED (#13450 review, P3). An
    earlier spelling of this rule read ``stage_slot.strip() ==
    TERMINAL_STAGE_SLOT``, which made ``" terminal "`` an ending HERE while
    every Cypher reader (:func:`_terminal_excluded` /
    :func:`_terminal_expression`, ``coalesce(n.pipelineSlot, '') <>
    'terminal'``) served it as CURRENT — the silent-drop direction, and the one
    value that disagreed by construction. The exact comparison is also what
    ``pipeline`` does where it compares a SLOT — ``PipelineStage.is_terminal``
    and its declaration/transition validations, NOT the stage RESOLVER (which
    strips its probe: it resolves by id/label) — so the padded value agrees.

    The CYPHER twin is :func:`_terminal_excluded` (the KEEP direction); it is a
    second REPRESENTATION of this one rule because it has to be, and
    ``tests/test_13034_currency_rule_reads_position.py`` pins the two together
    over every BOOLEAN combination of those inputs rather than leaving agreement
    to inspection — ``" terminal "`` included, which used to fall outside the
    enumeration while the two sides disagreed on it.
    """
    axes: list[str] = []
    if (status or "") in TERMINAL_EXCLUDED_STATUSES:
        axes.append("status")
    if bool(outdated):
        axes.append("outdated")
    if is_closed is not None and bool(is_closed):
        axes.append("isClosed")
    if isinstance(stage_slot, str) and stage_slot == TERMINAL_STAGE_SLOT:
        axes.append("pipelineSlot")
    return tuple(axes)


def is_position_ended(*, is_closed=None, stage_slot=None) -> bool:
    """True when the POSITION axis records this thing as ended.

    The second of the two sources the reader rule answers from (§6): the durable
    ``isClosed`` marker, or a stage in the ``terminal`` slot. Both are ENDINGS
    and either one alone is enough — ``isClosed`` is what makes an ending
    durable (``pipeline.py:924-943``: a pack release that reclassifies the stage
    an object sits in must not resurrect an object the graph records as closed),
    while a terminal slot still ends an object whose marker was never written.

    ``is_closed`` is read by ``bool()``, matching how
    :func:`is_terminal_status` reads the legacy ``outdated`` flag and how
    ``advance_stage`` reads the marker (``bool(cur.get("isClosed"))``): a
    truthy non-boolean legacy value is an ending on every one of those reads.

    A stage the caller did not resolve (``None``) is NOT an ending, and neither
    is a slot in ``entry``/``active``/``suspended``: those say how far along a
    thing is, never whether the commitment still stands (§4).

    ⛔ This answers only the position axis. A caller asking "is this still
    served as current?" asks :func:`is_terminal_status` (or
    :func:`_terminal_excluded` in Cypher), which composes this with the
    lifecycle word — never this alone.

    Derived from :func:`ending_axes` (its two position markers) rather than
    re-testing the marker and the slot here: the rule is declared ONCE, so this
    predicate, :func:`is_terminal_status` and the axes a diagnostic prints
    cannot drift apart.
    """
    return bool(ending_axes(None, False, is_closed=is_closed,
                            stage_slot=stage_slot))


def _terminal_excluded(clause: str, excluded=None, *,
                       include_outdated_flag: bool = True) -> str:
    """Cypher predicate: the node is NOT ended on EITHER axis — its status is
    not terminal, its legacy ``outdated`` flag is not true, and its position
    axis (``isClosed`` / a ``terminal`` pipeline slot) does not record an end.

    ``clause`` is an alias-qualified status reference (``"n.status"``); the
    flag lives on the same alias (``"n.outdated"``). ``outdated=true`` is a
    second, flag-based dead marker (``invalidate_point`` sets the flag and
    leaves status untouched) so both must be excluded. An ABSENT status is LIVE
    (the legacy-node rule, and since #9974 R1 also the ordinary birth state: the
    entity fold seeds ``status=$st`` — derived-or-absent, never a fabricated
    ``'live'``), hence the NULL check.

    ``excluded`` — the vocabulary to exclude. Default ``None`` = the canonical
    ``TERMINAL_EXCLUDED_STATUSES`` (the POINT vocabulary), so the default call
    is byte-identical to the pre-#3301 composition and every existing caller
    is unaffected. The OBJECT read surfaces (#3301) pass
    ``commit_ops.OBJECT_TERMINAL_STATUSES`` — a different family with no
    ``outdated`` member — and must pass ``include_outdated_flag=False``: no
    Object writer sets ``outdated``, so ANDing that Point conjunct would hide
    an Object nobody can mark, and the two families' vocabularies would be
    conflated in one predicate.

    ⛔ THE POSITION AXIS IS NOT PART OF THAT FAMILY SEAM, and must not be made
    one (#13034, design §6). The family seam chooses WHICH STATUS WORDS end a
    thing; ``isClosed`` and the pipeline slot are a different SOURCE of the
    same answer, and the reader rule reads BOTH regardless of family — an
    ``:Object`` ended by ``isClosed`` is exactly the defect this arm closes. A
    reader may therefore pick its vocabulary and its flag conjunct; it may not
    opt out of the position axis, which is why there is no
    ``include_position_axis`` switch to wire by mistake.

    The position arms are ``TRUE`` (keep) for a node carrying neither property:
    ``coalesce(NULL, false) = false`` and ``coalesce(NULL, '') <> 'terminal'``.
    So a node carrying NEITHER property is unaffected by construction — whatever
    its label, because ``isClosed`` is not pipeline-shaped and rides the props
    passthrough onto a ``:Point`` too (:func:`is_terminal_status` states the
    measured reach) — and a status-less Object or a legacy node still reads live.
    Skipping the slot conjunct would make the predicate depend on a property
    only one label has; reading it on all of them costs nothing and cannot
    silently exempt a label whose pack later declares a pipeline.
    """
    if excluded is None:
        excluded = TERMINAL_EXCLUDED_STATUSES
    alias = clause.split(".", 1)[0] if "." in clause else clause
    flag = f"{alias}.outdated"
    chain = " AND ".join(
        f"{clause} <> '{s}'" for s in sorted(excluded))
    status_part = (f"({clause} IS NULL OR ({chain}))"
                   if chain else "true")
    # The position axis, in the KEEP direction. ``= false`` (not ``<> true``) so
    # this stays the exact De Morgan dual of ``_terminal_expression``'s
    # ``<> false`` arm below — the #7075 excluded-middle lesson, applied to the
    # new conjunct rather than re-learned on it.
    position_part = (
        f"(coalesce({alias}.isClosed, false) = false "
        f"AND coalesce({alias}.pipelineSlot, '') "
        f"<> '{TERMINAL_STAGE_SLOT}')"
    )
    if not include_outdated_flag:
        return f"({status_part} AND {position_part})"
    return (f"({status_part} AND coalesce({flag}, false) = false "
            f"AND {position_part})")


# #2490 (terminal posterior freeze): a terminalized claim's posterior pins at
# its pre-terminal value (the 0.904 repro) unless the terminalizing WRITER
# neutralizes it — decay to vacuity atomically with the status/flag write.
# ep_alpha/ep_beta are deliberately NOT decayed: they are the persisted prior
# history and the SOLE recovery vector should a terminal state ever be reversed
# (no unsupersede path exists today). Decay is UNIFORM across #2421 Case-1
# restatement and Case-2 correction (the old claim is terminal either way; the
# successor recomputes independently). Defined HERE (live.py is a leaf — sdk.py
# imports live.py and projection/entities.py can import it without a cycle via
# sdk.py:31's `from .projection import`).

#: The belief half of a terminalizing write, as DATA. ``decay_clause`` renders
#: it into Cypher and the in-memory fold (``projection._apply_one``) writes it
#: into its ``{id: point}`` index, so those two representations of the SAME
#: write cannot drift apart. They did: the pure fold's ``PointRetracted`` arm
#: tombstoned without decaying, so ``fold()`` kept the pre-retract belief while
#: ``rebuild_all`` held the vacuous one — a divergence on EVERY retract
#: (#4542).
#:
#: ⚠️ This is NOT yet the only declaration, and nothing here should be read as
#: claiming it is. TWO hand-declared copies of the same triple remain besides
#: this one: ``tortoise/consistency.py``'s ``_DECAY`` (the JOURNAL side of the
#: divergence detector that measures this very invariant; pinned to this
#: declaration by ``tests/test_4542_retract_fold_decay.py``) and the
#: ``assess_source`` sweep's ``ConfidenceChanged`` payload in ``tortoise/sdk.py``
#: (whose values ``test_2884_ep_state_journaled.py``'s
#: ``test_f3_assess_source_decay_is_journaled`` holds to the contract, though not
#: to this declaration). Read the values from here; do not add a third.
VACUITY_BELIEF: dict[str, float] = {
    "confidence": 0.5,
    "posterior_alpha": 1.0,
    "posterior_beta": 1.0,
}


def decay_clause(alias: str) -> str:
    """Cypher SET fragment decaying a terminalizing claim to vacuity.

    Renders ``VACUITY_BELIEF`` as ``{alias}.confidence=0.5,
    {alias}.posterior_alpha=1.0, {alias}.posterior_beta=1.0`` for a SET clause
    — crash-atomic with the
    status/flag write it rides (single statement). ``alias`` is the node
    variable (``"n"`` for retract/supersede/invalidate/folds, ``"p"`` for
    assess_source's older-assessment SET). Reading a decayed claim back:
    coalesce(posterior_alpha, ep_alpha, 1.0) = 1.0 and confidence = 0.5 —
    the vacuous Beta(1,1) posterior mean.
    """
    return ", ".join(f"{alias}.{k}={v}" for k, v in VACUITY_BELIEF.items())


def _terminal_expression(clause: str) -> str:
    """Cypher boolean expression: TRUE when the node is ended on EITHER axis.

    Composes the SAME vocabulary as ``_terminal_excluded`` (status in
    TERMINAL_EXCLUDED_STATUSES OR the legacy ``outdated=true`` flag) PLUS the
    position axis (``isClosed`` true OR a stage in the ``terminal`` slot, #13034),
    but in the POSITIVE direction, usable in RETURN projections, CASE conditions
    and WHERE OR-chains.

    It is the EXACT De Morgan dual of ``_terminal_excluded`` — by
    construction, not by hand-written correspondence: the flag half below is
    ``coalesce(flag, false) <> false``, the negation of that predicate's
    ``coalesce(flag, false) = false``, the status half negates its
    ``(status IS NULL OR status <> '…')`` NULL-guard, and the position half is
    the negation of that predicate's two position conjuncts
    (``isClosed <> false`` for ``= false``, ``pipelineSlot = 'terminal'`` for
    ``<> 'terminal'``). ``_alive_flag`` (this
    expression negated) therefore cannot report ALIVE a node the keep-filter
    drops, on any stored value, on either axis (#7075, extended by #13034 —
    before that the dual covered only the status and flag halves, so a closed
    Object could read ALIVE here and "not current" in the keep-filter).
    Before #7075 the flag half was
    ``= true``, which is NOT ``NOT (… = false)``: FalkorDB compares types
    strictly, so a non-boolean ``outdated`` matched NEITHER comparison and
    such a node was simultaneously "not terminal" here and "not live" in
    ``_terminal_excluded`` — an excluded middle. ``= true`` and ``<> false``
    agree on every boolean and on NULL, so in-contract graphs are unaffected.

    ⚠️ ``outdated`` is contractually a BOOLEAN: it is server-managed (#2491),
    ``_sanitize_props`` refuses it on the props passthrough, and the journal
    fold enforces the type (``_belief_bool_value_ok``). Only a hand-edited or
    pre-#2491 graph can hold a non-boolean. The Python mirror
    ``is_terminal_status`` reads that flag by ``bool()`` truthiness, so it
    agrees with this expression on every boolean, NULL, non-empty string and
    non-zero number. The two can still differ when Python's ``bool()`` is
    falsy while ``coalesce(v, false) <> false`` holds — e.g. numeric
    ``0``/``0.0`` or the empty string ``""``, which are terminal here (and in
    ``_terminal_excluded``) but live in the Python mirror. Out of contract; no
    in-repo writer can produce such a value. This is a stated
    contract, NOT a promise that arbitrary hand-edited data is interpreted
    consistently.
    """
    alias = clause.split(".", 1)[0] if "." in clause else clause
    members = " OR ".join(
        f"{alias}.status = '{s}'" for s in sorted(TERMINAL_EXCLUDED_STATUSES))
    return (f"(({alias}.status IS NOT NULL AND ({members})) "
            f"OR coalesce({alias}.outdated, false) <> false "
            # #13034 — the position axis, in the POSITIVE direction: the
            # durable ``isClosed`` marker or a stage in the ``terminal`` slot.
            f"OR coalesce({alias}.isClosed, false) <> false "
            f"OR coalesce({alias}.pipelineSlot, '') "
            f"= '{TERMINAL_STAGE_SLOT}')")


def _alive_flag(clause: str) -> str:
    """Cypher projection boolean: TRUE when the node is NOT terminal.

    CASE-wrapped inverse of ``_terminal_expression`` — bare boolean chains
    can be rejected in RETURN projection positions, so the WHERE-in-CALL
    adapter keeps the shared composition well-formed as an expression
    (``_terminal_expression`` itself is the same composition already wrapped
    in a single parenthesized boolean, safe to negate).
    """
    return f"(CASE WHEN {_terminal_expression(clause)} THEN false ELSE true END)"


def _current_status_clause(clause: str) -> str:
    """Cypher predicate: the node's status is CURRENT (or absent).

    The ALLOW-LIST half of the #2901 partition — the exact counterpart of
    ``_terminal_excluded``'s deny-list — derived from
    ``CURRENT_POINT_STATUS_VALUES``. A status added to the Point vocabulary and
    classified current by the parity test in
    ``tests/test_terminal_status_vocabulary.py`` is admitted here with no second
    edit; a hand-written ``IN ['draft', 'live']`` at a call site silently DROPS
    it (the mirror image of the #2901 defect — three such literals lived in
    ``tortoise/sdk.py`` until #4058).

    An ABSENT status is current (legacy nodes — the same NULL handling as
    ``_terminal_excluded``). The allow-list is deliberately NOT the negation of
    the deny-list: an UNKNOWN status (neither declared current nor terminal) is
    dropped here but admitted by ``NOT _terminal_excluded``, so the two are not
    interchangeable — a caller that wants "not terminal" must call
    ``_terminal_excluded``.
    """
    members = ", ".join(f"'{s}'" for s in sorted(CURRENT_POINT_STATUS_VALUES))
    return f"({clause} IS NULL OR {clause} IN [{members}])"


def is_draft_status(status) -> bool:
    """True when ``status`` is the staged (not-yet-published) status.

    The Python twin of the ``'{DRAFT_STATUS}'`` literal ``_live_only``
    excludes: a reader that must LABEL or DEMOTE a draft (rather than drop it)
    calls this instead of comparing against a re-spelled string.
    """
    return (status or "") == DRAFT_STATUS


def is_terminal_status(status, outdated: bool = False, *,
                       is_closed=None, stage_slot=None) -> bool:
    """Python mirror of the Cypher terminal predicate: the node is ended on
    EITHER axis — status in the terminal vocab, the legacy ``outdated=true``
    flag, or the position axis (``isClosed`` / a ``terminal`` pipeline slot,
    #13034). NULL/absent status is LIVE — the legacy-node rule, and since #9974
    R1 the ordinary birth state of a status-less Object/Subject (that fold seeds
    ``status=$st``, derived-or-absent) — mirrors ``_terminal_excluded``'s NULL
    handling.

    ``outdated`` is contractually a BOOLEAN (server-managed since #2491; the
    journal fold enforces the type). This mirror reads it by ``bool()``
    truthiness while ``_terminal_expression`` negates
    ``coalesce(outdated, false) = false``; the two agree on every boolean,
    NULL, non-empty string and non-zero number, and can differ when Python's
    ``bool()`` is falsy while ``coalesce(v, false) <> false`` holds — e.g.
    numeric ``0``/``0.0`` or the empty string ``""`` (live here, terminal in
    Cypher). Out of contract; no in-repo writer can produce such a value
    (#7075).

    ``is_closed`` / ``stage_slot`` are the POSITION axis, read by
    :func:`is_position_ended` (``isClosed`` by ``bool()``; a slot equals
    ``TERMINAL_STAGE_SLOT``). They are KEYWORD-ONLY and default to ``None``
    because they are a different SOURCE of the same answer, not a different
    vocabulary: every existing call site that hands this function a
    ``(status, outdated)`` pair keeps its exact meaning, and a caller that has
    the position in hand passes it rather than re-deciding currency itself.
    ⚠️ A caller that does NOT pass them is answering from the lifecycle word
    alone. ⛔ That is NOT "correct for a ``:Point``/``:Subject``/``:Event`` row
    (no pipeline)" — the sentence that stood here until #14671's review measured
    it false: the PIPELINE is not the only carrier of the position axis. The
    doors store ``isClosed`` VERBATIM on any label through the props
    passthrough, so ``sdk.update_knowledge(point_id, isClosed=True)`` stores it
    on a ``:Point`` — and this repo's own participation suite writes the marker
    on ``:Point`` rows throughout
    (``tests/test_13450_ep_position_axis_participation.py``:
    ``TestAnEndedInputStopsVoting::test_a_closed_source_stops_voting`` and
    ``::test_the_axis_is_read_under_the_include_draft_hatch_too``,
    ``TestTheDiagnosticNamesTheAxis``'s two rows, and
    ``TestTheWriteDoorsStateTheirPosture``, which parameterises
    ``SET n.isClosed = true`` over ``:Point`` sources; the ``:Object`` arm is
    ``::test_a_closed_object_input_stops_voting``). So omitting the two kwargs
    is a RESIDUAL for EVERY label, not a correctness claim about three of them.
    Fetch them and pass them; do not re-spell the test. The residual is only
    closed when the query provably returns neither prop — which a reader asserts
    from its own ``RETURN``, never from the label.

    The composition itself is :func:`ending_axes` — the ONE declaration — so
    this boolean and the marker list a diagnostic prints (#13450) are the same
    answer, not two spellings of it.
    """
    return bool(ending_axes(status, outdated, is_closed=is_closed,
                            stage_slot=stage_slot))


#: The display prefix a mitigation's stored content carries.
#: ``sdk.mitigate_operator`` writes ``content='[MITIGATION] <reason>'`` (both
#: its CREATE and its in-place UPDATE); ``why._mitigation_text`` strips exactly
#: one for display.
MITIGATION_REASON_PREFIX = "[MITIGATION] "

#: The strength a mitigation with NO stored ``mitigation_strength`` prices at.
#: ``weights.legacy_strength_grade`` is the reader that OWNS this rule (a
#: pre-convention import may omit the property) and re-exports this name; the
#: declaration lives HERE because assertion IDENTITY has to agree with that read
#: rule — a redelivery at the documented default must match the withdrawn node —
#: and ``live.py`` is the leaf module ``weights.py`` imports, never the reverse.
MITIGATION_STRENGTH_DEFAULT = 0.30


def mitigation_content(reason: str) -> str:
    """Canonical display text shared by the writer and bundle preflight."""
    return f"{MITIGATION_REASON_PREFIX}{reason}"


def mitigation_reason(content) -> str:
    """The REASON a stored mitigation's ``content`` carries, prefix stripped.

    Assertion identity compares REASONS; the ``[MITIGATION] `` wrap is display
    punctuation that ``why.py`` strips on the way out, so a comparison against
    the wrapped string would never match.
    """
    return (content or "").removeprefix(MITIGATION_REASON_PREFIX)


def same_mitigation_assertion(stored_content, stored_strength,
                              reason, strength) -> bool:
    """True when a stored mitigation carries the SAME assertion.

    A mitigation IS an assertion — "(reason, strength) damps this operator" —
    and its identity is that PAIR, never the node id. That is what makes a
    machine re-delivery distinguishable from a re-assertion (#9962):

    * identical pair → the graph has ALREADY recorded this assertion, so a
      machine re-submission (crash-retry, redelivery, re-extraction) writes
      nothing. Reviving a withdrawn node silently reverses a human's
      retraction, and minting a second Point falsifies ``INGEST_CONTRACT``
      §3.2 key 6 ("never duplicated"). The silence is the same one an
      unchanged re-submission already has.
    * different pair → NEW evidence. On the event this predicate exists for —
      an operator whose mitigations are all WITHDRAWN — no write door may drop
      it: it reaches ``mitigate_operator``, which mints a live mitigation (a
      retraction is terminal, never revived in place — #9962/#432/#2422; a
      draft is never retro-promoted — #1088).

    BOTH machine write doors decide THAT EVENT from this one predicate —
    ``sdk._apply_ingest_mitigation`` (the ingest bundle route) and
    ``hosted_api._load_commit_graph_state``'s MITIGATES MERGE key (the hosted
    commit route) — so a redelivery cannot reinstate a withdrawn mitigation on
    one route while the other mints a fresh one for the identical record, which
    is exactly what they did before it.

    ⚠️ The parity is scoped to the withdrawn event, and the scope is stated
    because the hosted key has a SECOND arm this predicate does not govern: any
    CURRENT mitigation satisfies it (``hosted_api``'s arm 1, pre-existing), so a
    DIFFERENT pair submitted against an operator that already carries a live
    mitigation reconciles ``merge`` there with no write, while ``ingest``
    rewrites the live node in place and reports ``mitigation_strength_change``.
    That divergence predates #9962 and is not what this predicate closes; the
    claim here is bounded to the withdrawn-node event on purpose.

    STRENGTH identity follows the same read rule the dampener uses, so the two
    cannot disagree about what the graph records: a mitigation with NO stored
    ``mitigation_strength`` is priced at ``MITIGATION_STRENGTH_DEFAULT`` (0.30)
    by ``weights.legacy_strength_grade``, so its assertion IS
    ``(reason, 0.30)`` and a redelivery at 0.30 matches it. Reading an absent
    strength as "different" left the one hole in "a human ``retract_point`` is
    never undone by a machine redelivery": the guard fell through and
    ``mitigate_operator`` minted a live duplicate beside the withdrawn node.
    Values that cannot be COERCED to a float remain "different" — that is a
    different answer from "absent", which has a documented reading (never a
    silent match on unrepresentable data).
    """
    if mitigation_reason(stored_content) != (reason or ""):
        return False
    try:
        stored = (MITIGATION_STRENGTH_DEFAULT if stored_strength is None
                  else float(stored_strength))
        return stored == float(strength)
    except (TypeError, ValueError):  # unrepresentable legacy value
        return False


#: The ONE statement that reads a Point id's lifecycle fan-out. It is run by
#: the write-side guard (``TortoiseSDK._assert_lifecycle_guard``), by the
#: hosted commit-receiver pre-check (``hosted_api._terminal_state`` — which
#: must stay in LOCKSTEP with the guard, #3366), and by the promotion-time
#: temporal-target probe. Kept here, next to the terminal vocabulary it feeds,
#: so a second copy cannot drift (#7822).
LIFECYCLE_FANOUT_QUERY = (
    "MATCH (n:Point {id:$id}) "
    "RETURN n.is_operator, n.status, coalesce(n.outdated, false)"
)


def classify_lifecycle_fanout(rows) -> tuple:
    """Classify EVERY node an id's ``LIFECYCLE_FANOUT_QUERY`` MATCH returned.

    Point ids are NOT unique (the duplicate fan-out is a tested,
    graph-reachable shape: ``create_point(..., id=X)`` twice) and every
    lifecycle writer's stamp is a bare ``MATCH (n:Point {id:$id}) SET …`` that
    binds EVERY matching node. A verdict read off ``rows[0]`` is therefore
    server-row-order dependent (#7822): on an id carrying one dead and one live
    node the same call passed or refused depending on which the server happened
    to return first. The scan is over the WHOLE fan-out:

      - any ``is_operator`` node → ``"operator"`` (outranks terminal, matching
        the pre-#7822 single-row precedence)
      - else any terminal node → ``"terminal"``
      - else every node is a non-terminal statement point → ``"ok"``
      - no rows at all → ``"absent"``

    Returns ``(kind, status, outdated)``. ``status``/``outdated`` are the
    offending node's state for ``"operator"``/``"terminal"`` and the
    representative live state for ``"ok"``. The representative is picked by a
    STABLE key (status text, then flag), never by position: these values reach
    error messages and the MCP preview's ``status.from``, and server row order
    is not a contract.
    """
    rows = [(bool(is_op), status, bool(outdated))
            for is_op, status, outdated in rows]
    if not rows:
        return ("absent", None, False)
    rows.sort(key=lambda r: (str(r[1] or ""), r[2]))
    for _is_op, status, outdated in rows:
        if _is_op:
            return ("operator", status, outdated)
    for _is_op, status, outdated in rows:
        if is_terminal_status(status, outdated):
            return ("terminal", status, outdated)
    return ("ok", rows[0][1], rows[0][2])


def first_terminal_row(rows) -> tuple | None:
    """The ``(status, outdated)`` pair of the FIRST terminal row, or ``None``.

    The ONE place a caller that needs the offending ROW (not a verdict) asks a
    ``LIFECYCLE_FANOUT_QUERY`` result "which row made this terminal?" — because
    the pair reaches a refusal MESSAGE, and two callers picking it their own way
    is how the same fan-out comes to be explained two different ways.

    Selected by the SAME stable key ``classify_lifecycle_fanout`` sorts with
    (status text, then flag), never by position: point ids are not unique and
    server row order is not a contract (#7822).

    It carries NO operator precedence, and that is deliberate: it answers "which
    row is dead", which a caller may ask of ANY fan-out — it returns ``None`` on
    a healthy one. ``classify_lifecycle_fanout`` ranks ``operator`` ABOVE
    ``terminal``, so its verdict ALONE cannot answer this question on a mixed
    operator+terminal fan-out; the pair therefore comes from the rows, never from
    the classifier's ``status``.
    """
    return min(((st, od) for _is_op, st, od in rows
                if is_terminal_status(st, od)),
               key=lambda r: (str(r[0] or ""), bool(r[1])), default=None)


def terminal_row_marker(row) -> str:
    """The WORD a refusal/warning uses for a ``first_terminal_row`` result.

    The second half of the same problem ``first_terminal_row`` answers: picking
    the row is one decision, NAMING it is the next, and a caller that renders the
    pair itself is how one row is called ``live`` in a warning while
    ``is_terminal_status`` says it is dead (#12586 review cycle 4). The flag has
    to be rendered, not just read: a row whose status is ``NULL`` or ``live``
    while ``outdated`` is set is terminal BY THE FLAG, and ``status or "live"``
    reports exactly the opposite of the verdict that selected it.

    ``None`` renders ``live``: callers that ask on a healthy fan-out still need
    the word ``classify_lifecycle_fanout`` would have given them.
    """
    if row is None:
        return "live"
    status, outdated = row
    return ("outdated" if outdated
            and status not in TERMINAL_EXCLUDED_STATUSES
            else (status or "live"))


def _live_only(clause: str, include_draft: bool = False) -> str:
    """Return a Cypher predicate excluding draft AND terminal nodes.

    Args:
        clause: alias-qualified status reference, e.g. ``"n.status"``.
        include_draft: when True, drafts are re-included (the
            ``run(include_draft=True)`` escape hatch) — terminal nodes are
            NEVER re-included (#2422).

    An ABSENT status is LIVE — the legacy-node rule, and since #9974 R1 also the
    ordinary birth state of an Object/Subject: that fold seeds ``status=$st``
    (derived-or-absent, never a fabricated ``'live'``), while the Point fold still
    writes ``coalesce($st, n.status, 'live')``. Hence the NULL checks. This is
    also why an EPISTEMIC-LABEL widening (#7927) needs no per-label status
    branch: ``:Event`` carries no ``status`` at all — the write door refuses one
    (#13100) — so it reads LIVE here exactly as a status-less Point does.
    """
    terminal = _terminal_excluded(clause)
    if include_draft:
        return terminal
    return (f"(({clause} IS NULL OR {clause} <> '{DRAFT_STATUS}') "
            f"AND {terminal})")


# ══════════════════════════════════════════════════════════════════════════
# #7853 — THE canonical epistemic-label set. Confidence (EP) propagates
# across :Point, :Subject, :Object and :Event (owner ruling, #7813/#7853).
# ONE declaration, imported by every reader that must admit an epistemic
# node — do NOT spell the four labels inline at a call site (the codebase
# already drifted into two notions of "epistemic label" before this landed).
#
# Two shapes, because FalkorDB does NOT accept pattern-position label
# disjunction (`MATCH (a:Point|Event)-…` → ResponseError, measured on
# FalkorDB 6.0.1 and on the embedded engine):
#
#   * TRAVERSAL positions (the node is reached from an anchored operand):
#     drop the node's own label and add ``epistemic_disjunction(alias)`` to
#     the WHERE clause. No index is lost — the traversal is anchored
#     elsewhere (the operator, or the other endpoint).
#
#   * ID-ANCHORED positions (``{id:$x}`` / ``WHERE n.id IN $ids``): keep a
#     label on the node and iterate ``epistemic_label_queries`` ONCE PER
#     LABEL. Dropping the label is the obvious widening and is a straight
#     regression: the indexes are per-(label, property), so a bare
#     ``MATCH (n {id:$id})`` has NO index anchor and full-scans on every EP
#     read (#7853 owner measurement). Point/Subject/Object/Event each carry an
#     ``id`` RANGE index (Event joined them in #7927 — it carried only
#     ``eventId``, so an Event addressed by ``id`` full-scanned).
#
#     Use ``epistemic_sweep`` for the sweep itself: resolve the labels PRESENT
#     (``epistemic_labels_of``) and run the anchored query only for those. An
#     unconditional four-label sweep is what breached the #395 AC5 latency
#     bound (0.73s -> 1.50s against a 1.2s limit) — a Point-only id set must
#     stay ONE anchored read.
#
# ``:Event`` writers stamp the ``eventStatus`` INGEST marker and never a
# ``status`` (its lifecycle has no status fold —
# ``consistency._STATUS_COMPARED_LABELS``, and since #13100 the write door
# refuses a ``status`` on an Event outright; a legacy row can still carry one).
# That does NOT need a
# per-label branch on a widened leg: ``_live_only`` treats an ABSENT status as
# LIVE (``_terminal_excluded``'s NULL check), so an Event passes the same
# predicate a Point does, and the draft filter is a no-op for it by
# construction rather than by a special case (#7927).
#
# The BOUND on that claim, stated so a future status word cannot quietly widen
# it: the widened legs apply the POINT vocabulary (``TERMINAL_EXCLUDED_STATUSES``
# — the superset), bypassing ``search_engine._status_vocab_for``, which is the
# declared owner of the "which family excludes what" decision. That is
# behaviour-preserving TODAY because ``OBJECT_TERMINAL_STATUSES`` and
# ``SUBJECT_TERMINAL_STATUSES`` are subsets of the Point set and no entity writer
# sets the legacy ``outdated`` flag — so the predicate cannot drop a live entity.
# A family-ONLY terminal word (the #1423/#3301 class) would be admitted as LIVE
# on every widened leg; wire the legs through ``_status_vocab_for`` then.
# ══════════════════════════════════════════════════════════════════════════

#: The four labels on which confidence propagates (#7813 ruling). Ordered
#: Point-first: the Point query is the hot path and stays the first, indexed
#: lookup in every id-anchored sweep.
EPISTEMIC_LABELS = ("Point", "Subject", "Object", "Event")

#: Declared definitional measurement predicates (ONTOLOGY §8, goal-measurement
#: spine). They are CARRIAGE links — a reading reaches a goal through the
#: derived judgement, never through these definitional links — so an `:IMPL`
#: edge/operator carrying one is NOT an epistemic factor and must never move the
#: endpoint's EP confidence or select the far endpoint into an EP run.
#: `create_direct_edge` writes the predicate to `r.label` (the declared domain
#: verb); an operator-mediated write carries it on the operator Point's `label`.
DEFINITIONAL_MEASUREMENT_PREDICATES = frozenset({"measuredBy", "hasTarget"})


def is_definitional_measurement_predicate(label: object) -> bool:
    """Is ``label`` a declared definitional measurement predicate?"""
    return isinstance(label, str) and label.strip() in DEFINITIONAL_MEASUREMENT_PREDICATES

#: The epistemic labels whose layer CARRIES a ``status`` family — ALL FOUR
#: since #15147. Before the reversal ``:Event`` was deliberately absent ("a
#: dated fact does not end", #13100); the owner reversed that on 2026-12-03
#: because a deliberation is one record whose pre-open, open, concluded and
#: called-off states must read through the same id, so an Event carries the same
#: four words every knowledge kind does. ``eventStatus`` is a DIFFERENT field
#: (the ingest marker, ``pending`` / ``indexed``) and is deliberately not mixed
#: in.
#:
#: This is the declaration behind the ``related_status`` / ``provenance``
#: contract: an ABSENT status READS live (``_terminal_excluded``'s NULL arm, and
#: since #9974 R1 also the ordinary birth state of an Object/Subject) on all four
#: labels. ⛔ Do NOT flatten that into a ``value or 'live'`` at a call site — the
#: rule is per-label and this declaration is its one home. Use
#: :func:`status_as_reported`.
STATUS_CARRYING_EPISTEMIC_LABELS = frozenset({"Point", "Subject", "Object", "Event"})


def status_as_reported(value: str | None, *, label: str | None = None) -> str:
    """Render a STORED status as the string a read surface REPORTS.

    ``value`` is the graph's ``status`` property (``None`` when absent).

    An ABSENT status READS live — the legacy rule, and since #9974 R1 the
    ordinary birth state of a status-less Object/Subject — so a surface that
    renders the value as a STRING must render ``live`` too. Rendering ``""``
    instead would reuse the value ``expand_relationships`` reserves for "this
    peer's layer has no ``status`` family at all", which is a different claim.

    ``label`` — the node's epistemic label, when the caller knows it. Omit it
    only where the label is fixed by construction (e.g. a ``:Subject``-anchored
    lookup). Since #15147 all FOUR epistemic labels carry the family, so the
    label no longer changes the ANSWER for a knowledge kind; it is kept because a
    caller that failed to name a label must not be silently treated as one that
    did, and because ``""`` still means "this peer's layer exposes no status"
    for a non-epistemic label.
    """
    if value is not None:
        return value
    if label is not None and label not in STATUS_CARRYING_EPISTEMIC_LABELS:
        return ""
    return "live"


#: The ONE predicate behind #13100 (was #11825's terminal half) and, since
#: #15147, the DECISION STATE TABLE's write door — as a sentence so every door
#: that imports it cannot drift in what it claims to enforce.
#:
#: ⛔ **THE RULE CHANGED; THE DOORS DID NOT.** The text below used to say *"an
#: :Event carries NO lifecycle"*. That decision was REVERSED by the owner on
#: 2026-12-03 (#15147, design of record
#: `docs/plans/2026-12-03-decision-process-and-options.md` §1.1) because a
#: deliberation is **one record whose pre-open, open, concluded and called-off
#: states must read through the same id**, and the shipped plan+event pair split
#: it at exactly the state that matters. The doors that raise this were right;
#: only what they enforce changed. The ``OVERRIDES`` lines live on #15147 and on
#: #13100, and this constant is where a future lane meets the departure.
_EVENT_LIFECYCLE_STATE_REFUSAL = (
    "an :Event carries the lifecycle vocabulary (`draft` / `live` / "
    "`deprecated` / `superseded`) since #15147 — the reversal of #13100 / S7 — "
    "BUT the word is never the whole state: `endedAt` decides it. "
    "For an `eventKind: decision` event the four legal states are: planned, not "
    "opened (no `endedAt`, `draft`); open (no `endedAt`, `live`); concluded "
    "(`endedAt` set, `live`); ended (`endedAt` set with `deprecated` — called "
    "off — or with `superseded` — replaced). WHAT the decision SELECTED is its "
    "`selectedIn` edges, zero or more, not a field: a decision that concluded "
    "without choosing is zero edges, and several chosen options is several "
    "edges. Every other combination is REFUSED, not classified. "
    "WHAT SURVIVES FROM #13100, and it is a rule rather than a refusal: editing "
    "an event's content or times is ordinary knowledge correction (#15688), and "
    "it never changes the `status` word — the word is written through its own "
    "lifecycle door. A replacement writes `superseded` (and `endedAt`, if it had "
    "not ended) on the earlier event so a replaced decision is findable AS "
    "replaced — the second OVERRIDES line on #15147. "
    "`outdated` is still REFUSED: it names an ending without saying whether "
    "anything replaced it, so the write door cannot know which word was meant. "
    "WHAT TO DO: pass one of the four words with the `endedAt` its row "
    "names; for a thing that has not happened yet you may also use a PLAN "
    "(`core:plan`, `tortoise/planned_occurrence.py`), which stays the right home "
    "for a scheduled occurrence that has no deliberation attached. For ingest "
    "bookkeeping keep using `eventStatus` (`pending` -> `indexed`), which is a "
    "plain prop and not a lifecycle. To un-mark a legacy status on a plain "
    ":Event, pass `status=None` to the UPDATE door (`update_knowledge`) — ⛔ it "
    "is the one door that REMOVES a property; the record doors (`add_event`, "
    "`emit_belief`) drop a null on the way to the fold, so a clear sent there "
    "writes nothing. On a :Point:Event HYBRID there is NO status door that "
    "un-marks a terminal word: `update_knowledge` refuses `None` (the Point "
    "vocabulary has no null word) and refuses a dead claim, `update_point` only "
    "promotes draft->live, and the retraction verbs refuse a node carrying "
    ":Event. A hybrid's non-terminal `status` is that Point's own currency "
    "(`update_point(id, status='live')`), never an Event state."
)


#: Every property that carries a reading's measured value (or its evidence).
#: A reading is an append-only ``:Event``: its value is never mutated in place
#: (#7860 D3, measurement design §4) — a correction is a NEW reading Event plus
#: a separate status retirement of the old one. Scalar ``value`` and bare
#: ``unit`` are the legacy reading shape; the three structural shapes contribute
#: their own declared fields (``verbatim`` is shared).
READING_VALUE_FIELDS: frozenset[str] = (
    frozenset(MONEY_VALUE_FIELDS)
    | frozenset(PERCENT_VALUE_FIELDS)
    | frozenset(QUANTITY_VALUE_FIELDS)
    | frozenset({"value", "unit"})
)

#: The properties whose presence engages the reading-immutability gate: the
#: value/evidence fields plus ``eventKind`` — reclassifying a measurement Event
#: away from ``measurement`` would otherwise let a following edit rewrite the
#: prior reading through an ordinary-Event door (#16297 review 1).
READING_MUTATION_FIELDS: frozenset[str] = READING_VALUE_FIELDS | frozenset(
    {"eventKind"})


class ReadingValueImmutableError(ValueError):
    """An in-place edit would change an existing reading Event's value."""


def _plain_content(value):
    """``value``'s base-``str`` content when it is a ``str``, else unchanged.

    #16297 review 4 (P2): ``rendered["eventKind"] != "measurement"`` used
    ``__eq__``, so a ``str`` subclass overriding ``__eq__``/``__hash__`` graded
    a different name from the durable record (which keeps the CONTENT).
    ``str.__str__`` is the content, never a ``__str__``/``__eq__`` override.
    """
    return str.__str__(value) if isinstance(value, str) else value


def refuse_reading_value_change(stored: dict | None, props: dict, *,
                                door: str) -> None:
    """Refuse an in-place edit that would change a reading Event's value.

    ``stored`` is the existing ``:Event`` row (or ``None`` when no node exists /
    the door is a CREATE); ``props`` is the delta the write would apply. Only a
    measurement Event (``eventKind == "measurement"``) is a reading here, so an
    ordinary entity or Event keeps its normal editable behaviour. The merge
    mirrors ``SET n += $props`` (a ``None`` value DELETES), and an identical
    re-assertion is not a change. Reclassifying the Event away from
    ``measurement`` is refused too: the prior reading must stay a reading, or a
    later ordinary-Event edit could rewrite its value.

    One home (the #2901 rule): the SDK update doors and the Event API's
    ``EventRecorded``/``EntityMutated`` arms all call this predicate, so no two
    doors can disagree about what a reading value is.
    """
    if (not isinstance(stored, dict)
            or _plain_content(stored.get("eventKind")) != "measurement"
            or not isinstance(props, dict)):
        return
    # #16297 review 2: read the mutation members through the RENDERER union
    # (`lifecycle_props_by_rendering` / `keys_rendering_as`), so a `str` subclass
    # key — written by `str(key)` but missed by hash membership — is graded the
    # same way the writer files it, never silently skipped.
    # #16297 review 3: refuse the ambiguous DUPLICATE-rendered-key write FIRST
    # (more than one distinct key rendering to a guarded field) — the landing
    # value of such a write is unknowable, and grading a guess is a bypass.
    refuse_ambiguous_rendered_keys(props, READING_MUTATION_FIELDS, door=door)
    rendered = lifecycle_props_by_rendering(props, READING_MUTATION_FIELDS)
    if not rendered:
        return
    if ("eventKind" in rendered
            and _plain_content(rendered["eventKind"]) != "measurement"):
        raise ReadingValueImmutableError(
            f"refused at `{door}`: a reading Event cannot be reclassified away "
            "from `measurement` — its value is immutable in place (#7860 D3; "
            "measurement design §4), so reclassification followed by an edit "
            "could rewrite the prior reading."
        )
    before = {key: stored.get(key) for key in READING_VALUE_FIELDS
              if stored.get(key) is not None}
    after = dict(before)
    for key, value in lifecycle_props_by_rendering(
            props, READING_VALUE_FIELDS).items():
        if value is None:
            after.pop(key, None)
        else:
            after[key] = value
    changed = set(before) != set(after)
    if not changed:
        for key in before:
            if type(after[key]) is not type(before[key]) or after[key] != before[key]:
                changed = True
                break
    if changed:
        raise ReadingValueImmutableError(
            f"refused at `{door}`: a reading Event's value is immutable in place "
            "(#7860 D3; measurement design §4). Append a new reading Event with "
            "the corrected value and retire this one with a separate "
            "`status='superseded'` mutation; both versions remain verifiable."
        )


def _status_is_discarded_by_every_writer(value: object) -> bool:
    """True only when every writer DISCARDS ``value`` on its way to the node.

    The question :func:`refuse_event_lifecycle_state` asks before typing a
    non-boolean ``outdated``: a value no writer keeps leaves the node with no
    flag, so it cannot make the Event terminal and refusing it would be #7925
    round 4's over-rejection class. (It is no longer asked of ``status``: #13100
    refused any ``status`` declaration on an ``:Event``, and #15147 reversed that
    — the word arm now delegates to :func:`lifecycle_vocabulary.read_caller_status`.) ⛔ But THREE paths can carry a
    ``status`` to the store and each has its OWN predicate, so asking one of
    them is not enough — measured at review cycle 3, after the first revision
    asked only the fold's:

      * ``_is_persistable_prop_value`` is the **FOLD's** filter. It refuses
        ``np.int64``/``Decimal``/``np.bool_`` LEAVES that the engine really
        DOES store, so scoping on it alone let ``update_entity(status=np.int64(7))``
        write ``7`` onto the node (HEAD refused it).
      * ``projection._value_ok`` is the **LIVE WRITE transport's** predicate —
        what the ``#7369`` gate nulls on. A value it accepts is stored.
      * the **JOURNAL encoder** is a third rule: ``bytes``/``set``/
        ``bytearray`` are not JSON-serialisable, so accepting one did not reach
        the fold at all — it raised a bare ``TypeError`` in the record append at
        ``add_event``/``_emit``, and at ``emit_belief`` it raised inside the
        best-effort ``except`` arm, which DROPPED the record silently.

    So a value is safe to accept only if the FOLD drops it, the TRANSPORT does
    not store it, and the JOURNAL CAN encode it — the third clause is a
    requirement to PASS, not to fail (an un-encodable value is refused rather
    than left to crash the append).

    Imported at CALL time so this leaf module keeps importing nothing from the
    projection at import time (the construction ``sdk._status_is_stored_unhashable``
    also uses).
    """
    from .projection import _value_ok
    from .projection.entities import _is_persistable_prop_value

    if _is_persistable_prop_value(value) or _value_ok(value):
        return False
    try:
        json.dumps(value)
    except (TypeError, ValueError):
        return False
    return True


def _event_state_key_names(key) -> tuple[str, ...]:
    """EVERY name this key can be filed under — the union of the two renderers.

    ⛔ There are TWO key renderers and they disagree for a `str` SUBCLASS:
      * the LIVE transport inlines ``str(key)`` (bytes: ``key.decode()``) —
        ``projection._map_key_ok`` states it;
      * the JOURNAL serialises the map with ``json.dumps``, which writes a
        ``str`` subclass key by its CONTENT.
    Measured (review cycle 7, P1): a key with content ``"status"`` and
    ``__str__`` returning ``"harmless"`` was ACCEPTED at every door, the live
    node kept ``harmless='superseded'``, the journalled record carried
    ``"status": "superseded"``, and ``rebuild_all`` from that journal produced a
    TERMINAL ``:Event`` — a bypass that only exists on the replay path, which is
    the path the whole half-state class is about. So the guard asks the union:
    if ANY renderer would file the key under a guarded name, it is guarded. The
    reverse (content ``"x"``, ``__str__`` ``"status"``) was already refused; this
    closes the direction that was not.

    ⛔ ONE rule per side of the pair — the KEY is rendered (``str(key)`` /
    ``.decode()``), the VALUE keeps its base content (``str.__str__``) — because
    that is what the writer does with each. A ``str`` SUBCLASS whose CONTENT is
    ``"x"`` but whose ``__str__`` returns ``"status"`` is stored under
    ``status``, so normalising a key by content let it through and the guard saw
    a different key from the writer (measured, review cycle 5, P0). ``bytes`` is
    the second half of the same rule: the driver DECODES a bytes key, so
    ``b"status"`` writes ``status`` and a guard that skipped non-``str`` keys
    missed it entirely (cycle 5, P1).

    ⛔ There is deliberately NO single-name variant (``..._names(key)[0]``): a
    door that tests ONE rendering instead of the union is exactly the hole this
    function exists to close. The superseded one-name helper was removed at the
    review of PR #12108 (finding 2) so the next door cannot wire it by mistake.
    """
    names: list[str] = []
    if isinstance(key, bytes):
        with contextlib.suppress(UnicodeDecodeError):
            names.append(key.decode())
    else:
        names.append(str(key))          # the live transport's rendering
        if isinstance(key, str):
            names.append(str.__str__(key))   # the journal's rendering (content)
        else:
            names.append(repr(key))
    # Sorted + de-duplicated only so a plain ``str`` yields exactly one name.
    return tuple(dict.fromkeys(names))


def lifecycle_props_by_rendering(props, guarded) -> dict:
    """`{guarded name: value}` for every key whose RENDERER UNION names one.

    ⛔ A door's PRESENCE TEST must be as shape-independent as the refusal it
    guards, or the guard is decoration. `"status" in props` hashes the literal
    name, so a `str` SUBCLASS key that overrides `__hash__` is missed by the
    test (and by `set(props)`) while the WRITE still files it under `status` —
    the live transport inlines `str(key)` and the journal writes the content.
    That is not hypothetical: it was measured against this module's sibling door
    (review cycles 4-8 of #11825) and then re-measured against the `#9649`
    lifecycle guard added 70 lines below it in `update_entity` —
    `update_entity(<superseded>, **{KHash("status"): "live"})` was ACCEPTED
    (resurrected, window left closed, zero journal delta) while the #11825 guard
    on the same node refused the identical call. Same door, two presence tests,
    one hole.

    FIRST-WINS, in iteration order, so a plain `str` key makes this equal to
    `props[name]` and no ordinary call changes behaviour. Read this mapping to
    ANSWER a question ("was a guarded field asked for?", "what value?") and use
    `keys_rendering_as` to DROP the keys afterwards — reading `props[name]`
    after this is exactly the hole it exists to close.
    """
    guarded = frozenset(guarded)
    out: dict = {}
    for key, value in props.items():
        for name in _event_state_key_names(key):
            if name in guarded:
                out.setdefault(name, value)
    return out


def keys_rendering_as(props, names) -> list:
    """The KEY OBJECTS in `props` that any renderer files under one of `names`.

    The companion to `lifecycle_props_by_rendering`: after the guarded write has
    been applied one way, a door must drop EVERY key that would re-write it
    through the generic `SET n += $props` bag — and `k != "status"` drops only
    the literal name, leaving the subclass key to write the field a second time
    (measured: the status arm wrote `superseded`, the drop missed the key, and
    the label loop's own write was the resurrecting one).
    """
    wanted = frozenset(names)
    return [key for key in props
            if wanted.intersection(_event_state_key_names(key))]


def ambiguous_rendered_names(props, guarded) -> frozenset[str]:
    """The guarded names this props bag files under MORE THAN ONE distinct key.

    :func:`lifecycle_props_by_rendering` is FIRST-WINS over the renderer union,
    while the live map write applies ``str(key)`` (the journal keeps the
    CONTENT) — both are LAST-WINS over the caller's iteration order. So two
    DISTINCT keys that render to the same guarded name have an unknowable
    landing value; guessing is a bypass (the #12786 rule, generalised to any
    guarded field). The count is by KEY IDENTITY, never by value comparison:
    a crafted ``__eq__``/``__repr__`` must not decide which word lands.
    """
    wanted = frozenset(guarded)
    per_name: dict[str, set[int]] = {}
    for key in props:
        for name in _event_state_key_names(key):
            if name in wanted:
                per_name.setdefault(name, set()).add(id(key))
    return frozenset(name for name, ids in per_name.items() if len(ids) > 1)


def refuse_ambiguous_rendered_keys(props, guarded, *, door: str) -> None:
    """Refuse a props bag that files MORE THAN ONE key under one guarded name.

    The ambiguous write's landing value cannot be known here (the two channels
    render a `str` subclass key differently, and the writer is last-wins over
    both), so the call is refused rather than graded on a guess. Used by the
    quantity/percent/evidence and reading-value guards so a duplicate-rendered-
    key smuggling attempt fails CLOSED at the same seam the guard runs.
    """
    ambiguous = ambiguous_rendered_names(props, guarded)
    if not ambiguous:
        return
    raise ValueError(
        f"refused at `{door}`: more than one key in this call renders as "
        f"{', '.join(sorted(ambiguous))}. A `str` subclass whose content and "
        f"`__str__` differ is filed under one name by the live write and the "
        f"other by the journal, so which value lands cannot be known here. "
        f"Pass each field ONCE, as a plain `str`."
    )


def normalized_rendered_view(props, guarded, *, door: str) -> dict:
    """The ``{guarded name: value}`` view a guard must grade instead of the bag.

    Refuses the ambiguous duplicate-rendered-key write, then returns
    :func:`lifecycle_props_by_rendering` — the renderer-union view the
    refuse_* predicates grade, so a `str` subclass key (written by ``str(key)``
    but missed by the hash membership ``props.get(name)`` uses) is seen exactly
    as the writer files it.
    """
    refuse_ambiguous_rendered_keys(props, guarded, door=door)
    return lifecycle_props_by_rendering(props, guarded)


def event_label_names(value) -> tuple[str, ...]:
    """EVERY name this LABEL can be filed under — the union of the two renderers.

    The same asymmetry ``_event_state_key_names`` records for KEYS, one axis over,
    and it bites the same way: the LIVE writers interpolate the label into the
    Cypher pattern by ``str(label)``, while the JOURNAL serialises the record with
    ``json.dumps``, which writes a ``str`` SUBCLASS by its CONTENT. A label whose
    content is ``Event`` and whose ``__str__`` returns ``harmless`` therefore
    passes a ``str(label)`` test, lands on ``n:harmless`` live, and REPLAYS as a
    terminal ``:Event`` — measured at this gate (review cycle 8, P1): the refusal
    was skipped, the journal carried ``"label": "Event"`` + the terminal state,
    and folding it produced ``status='superseded'`` on an ``:Event`` node.
    ⛔ The guard must ask the union, and the CONTENT rendering is the dangerous
    one — it is the one the durable record keeps.
    """
    names: list[str] = []
    if isinstance(value, bytes):
        with contextlib.suppress(UnicodeDecodeError):
            names.append(value.decode())
    else:
        names.append(str(value))                 # the live writer's rendering
        if isinstance(value, str):
            names.append(str.__str__(value))     # the journal's rendering (content)
    return tuple(dict.fromkeys(names))


def label_names_an_event(value) -> bool:
    """True when ``value`` names the ``:Event`` label under ANY renderer."""
    return any(name.strip().lstrip(":").lower() == "event"
               for name in event_label_names(value))


#: The keys whose PRESENCE means one Event write door must run the state guard.
#: ``status``/``outdated`` are the vocabulary+flag half (#11825/#13100);
#: ``endedAt`` moves a decision between rows, so it must gate the guard too — a
#: presence test bounded to ``status`` would let an ``endedAt``-only write past
#: the table entirely (the "a presence test narrower than the predicate it
#: guards is decoration" class this function already records).
#: ⛔ NOT ``outcome``: #15195 retired the field, and a key no arm reads cannot
#: gate anything — it would only re-arm the guard for a write it then ignores.
_EVENT_STATE_GATE_KEYS = frozenset({"status", "outdated", "endedAt"})


def declares_event_state_key(props) -> bool:
    """True when ``props`` declares a key the Event state guard judges.

    Three keys: ``status``, ``outdated`` (the original pair) and ``endedAt``
    (the decision table's other field). ⛔ ``outcome`` is NOT here — #15195
    retired it, and a key no arm reads cannot gate anything.

    ⛔ The SDK door's presence test must gate on BOTH halves of the predicate.
    It gated on ``status`` alone, so `outdated` was dead code at
    ``update_entity`` for exactly the key class this change fixed for ``status``:
    a rendered-alias ``outdated`` key slipped past `_sanitize_props`' literal
    ``"outdated" in props``, the guard was skipped, and the flag was STORED
    (measured, review cycle 6 P1 — the terminal half-state #11825 records, reached
    through a declared door). `create_entity`/`add_event`/`_emit`/`emit_belief`
    refused the same key, so this was the one hole.

    The presence TEST must also be as shape-independent as the refusal it
    guards: ``"status" in props`` hashes the literal name, so a ``str`` SUBCLASS
    key that overrides ``__hash__`` is missed and ``sdk.update_entity`` then
    skips the guard entirely (measured at review cycle 4 — the VALUE axis was
    closed and the KEY axis was not).

    ⛔ The superseded ``status``-only helper was removed at the review of PR
    #12108 (finding 2): it gated exactly ONE half of the predicate, which is the
    defect above, so leaving it importable from this shared leaf module let the
    next door re-open the hole silently.
    """
    return any(_event_state_key_names(key) and
               _EVENT_STATE_GATE_KEYS.intersection(_event_state_key_names(key))
               for key in props)


def _event_state_declarations(props) -> tuple[list, list]:
    """EVERY value this map declares for ``status`` and for ``outdated``.

    ⛔ LISTS, not one value, and that is the whole point (review cycle 8, P0).
    The writer applies EVERY key of the map, so two different keys that both
    render to ``status`` are BOTH written; picking the last one let a terminal
    declaration be MASKED by a later non-terminal one and the terminal value was
    stored — live, and again after `rebuild_all` — at six of the seven doors.
    The refusal must fire if ANY declaration is terminal, which is also what the
    Phase-1 arm already does, so the two cannot disagree.

    A declaration is kept distinct from "absent" because ``status: None`` is a
    meaningful clear (the refusal text documents it).
    """
    status_values: list = []
    outdated_values: list = []
    for key, value in props.items():
        names = _event_state_key_names(key)
        if "status" in names:
            status_values.append(value)
        if "outdated" in names:
            outdated_values.append(value)
    return status_values, outdated_values


def refuse_event_lifecycle_state(props, *, door: str, event_kind=None,
                                stored=None, selected_count: int = 0) -> None:
    """Refuse an ILLEGAL lifecycle write on an ``:Event`` (#15147 S2/S3).

    Write-side ONLY. Two arms, and they answer different questions:

    1. **the WORD** — a ``status`` on an Event must be one of the four
       lifecycle words, read through :func:`lifecycle_vocabulary.read_caller_status`
       so an Event gets the SAME vocabulary, the same silent normalisation and
       the same per-word repairs (``archived`` → ``deprecated``, ``outdated``
       refused with both repairs named, a position word refused with the stage
       to advance) as every other knowledge kind. ⛔ Before #15147 the whole key
       was refused; that is the reversal, and the four words are enough.
    2. **the STATE** — when the event is a DECISION (``eventKind: decision``),
       the ``(endedAt, word)`` pair must be one of the five rows of the design
       note's table (:func:`lifecycle_vocabulary.read_decision_state`). What was
       SELECTED is its ``selectedIn`` edges, not a field (#15195), so a concluded
       decision that chose nothing is a legal row; and because the table cannot
       see edges, the one selection-shaped refusal is the caller's
       ``selected_count`` — a decision that CHOSE cannot be ``deprecated``.
       Nothing else is classified into a nearby row.

    ⛔ **``outdated`` is still REFUSED** (``True``, on an Event): it names an
    ending without saying whether anything replaced it, and the retired word is
    not a word a writer may mint on any knowledge kind. That half of the guard
    is unchanged by the reversal, and it is the reason this function did not
    simply disappear.

    ⛔ **``status=None`` is still accepted** — the documented un-mark route for a
    legacy row (the reader net stays wider than the write door, #2977), and a
    null write REMOVES the property.

    ``event_kind`` / ``stored`` let the STATE arm see the triple that will
    RESULT from the write rather than the delta alone: ``stored`` is the node's
    current ``{"endedAt", "status", "eventKind"}`` (or ``None`` at a create
    door), and the keys present in ``props`` override it — exactly the merge a
    ``SET n += $props`` performs. A door that cannot read the node passes
    ``None`` and the arm judges the declared values only, which is the correct
    and narrower answer there.

    ## The reversal, stated where a future lane meets it

    #13100 (S7) refused **every** ``status`` on an ``:Event``; #11825 before it
    refused only the terminal half. The owner reversed that on 2026-12-03
    (#15147 §1.1) because a deliberation is ONE record whose pre-open, open,
    concluded and called-off states must read through the same id — the shipped
    plan+event pair split it at exactly the state that matters. What #13100 got
    RIGHT survives as a RULE rather than as a refusal: **editing an event's
    content or times is ordinary knowledge correction and never changes its
    ``status``** — the word is owned by a lifecycle write (#15688 reversed the
    earlier "payload and ``startedAt`` are never edited" wording). A
    **replacement** writes ``superseded`` (and ``endedAt`` if it had not ended)
    on the earlier event so a replaced decision is findable AS replaced — the
    second OVERRIDES line, on #15147 and #13100.

    ## Not a vocabulary re-statement, and not an allowlist of values

    The WORD arm delegates to :func:`lifecycle_vocabulary.read_caller_status` —
    the ONE write door for this vocabulary — rather than re-spelling the four
    words here. Two consequences: an Event now gets the same silent
    normalisation (``'LIVE'``, ``archived``) and the same per-word repairs as
    every other knowledge kind, and there is no second list to drift.

    The STATE arm delegates to
    :func:`lifecycle_vocabulary.read_decision_state`. It is scoped to
    ``eventKind: decision`` because the table is the DECISION state model: a
    meeting with ``endedAt`` set and no outcome is an ordinary finished
    occurrence, not a malformed decision, and enforcing the table on every dated
    fact would be the over-rejection class this repo's guards keep recording.

    ⛔ RECIPROCAL INVARIANT, now SATISFIED (and it must not be un-satisfied): the
    retrieval legs omit a family from `search_engine._STATUS_FILTERED_LABELS`
    only while a status on that family is unwritable. This change adds `Event` to
    `_STATUS_FILTERED_LABELS` AND gives `search_engine._status_vocab_for` an
    `Event` arm in the SAME change — the old note here said exactly that this was
    the pair the guard's relaxation required, so a future relaxation of another
    family must repeat it.

    ⛔ ``outdated`` must be a REAL boolean here, and this is the one door where
    that is not already guaranteed. It is contractually a boolean
    (server-managed since #2491; :func:`is_terminal_status` says so), and the
    SDK doors enforce it by refusing the key outright (``_sanitize_props``).
    ``EventAPI.add_event`` writes ``**extra`` straight onto the node with no
    such intake, so before this check it could STORE a non-boolean — and the two
    predicates already disagree about that value: the Cypher one
    (``coalesce(outdated,false) <> false``) reads ``''``/``0``/``0.0`` as
    TERMINAL while :func:`is_terminal_status` reads them as live. The
    documented "out of contract; no in-repo writer can produce such a value"
    was measurably false once this door existed, so the value is refused rather
    than half-read (review cycle 1, P1). The "#7925 round 4" over-rejection
    scoping is kept for THIS half only: a value every writer discards clears the
    property rather than storing it, so it cannot make the Event terminal.

    ``props`` is the caller's property map. The SDK doors flatten it first
    (``_coerce_props``), so a nested ``props={"status": …}`` reaches here as a
    top-level key. At ``add_event`` the flatten never runs, and the
    ``EventRecorded`` fold UNWRAPS a caller key literally named ``event``
    (``inner = event.get("event", event)``), so
    ``add_event(id, kind, event={"status": "superseded"})`` rode that lane
    straight past a top-level check (measured, #11825 review cycle 2 P0). The
    chokepoint in ``api._emit`` therefore unwraps the same key before asking
    this function, which is what makes the answer independent of which kwargs
    shape arrives. ``door`` names the surface in the refusal, per
    `docs/ax/ax-principles.md` (#10183): refused, exactly what failed, exactly
    what to do.
    """
    status_values, outdated_values = _event_state_declarations(props)
    # EVERY declaration is judged, not the last one (the #11825 review cycle 8
    # P0 class): the writer applies every key of the map, so a guard that
    # stopped at the first non-refused value let a second one through at six of
    # the seven doors.
    #
    # ── ARM 1: the WORD (#15147 S2) ───────────────────────────────────────
    # Delegated to the ONE vocabulary door, so an Event accepts exactly the four
    # lifecycle words with the same normalisation and the same per-word repairs
    # as every other knowledge kind. A ``str`` subclass key cannot smuggle a
    # value past it: `read_caller_status` reads the CONTENT with
    # `str.__str__`, never the caller's overrides (#12906).
    _effective_word: object = None
    _word_declared = False
    _mapping = props if isinstance(props, dict) else {}
    for _key in list(_mapping):
        if "status" not in _event_state_key_names(_key):
            continue
        _value = _mapping[_key]
        if _value is None:
            # Clearing a legacy word is the documented un-mark route, and
            # `SET n += {status: null}` removes the property.
            _effective_word = None
            _word_declared = True
            continue
        from .lifecycle_vocabulary import read_caller_status
        _normalised = read_caller_status(_value, kind=":Event")
        if _normalised != _value:
            # Write the CANONICAL word (a re-spelling or a declared synonym),
            # so the node and the journal agree and no reader has to normalise
            # case at read time.
            _mapping[_key] = _normalised
        _effective_word = _normalised
        _word_declared = True
    if not _word_declared:
        # A map this door could not iterate (not a `dict`) still has
        # declarations to judge: the shape-independent sweep found them, and
        # every one goes through the same word door.
        for _value in status_values:
            if _value is None:
                continue
            from .lifecycle_vocabulary import read_caller_status
            _effective_word = read_caller_status(_value, kind=":Event")
            _word_declared = True
    # ── ARM 2: the STATE, for a DECISION (#15147 S3) ──────────────────────
    # The triple is the one that will RESULT: `props` over `stored`, exactly the
    # merge `SET n += $props` performs. A door with no node to read (a create
    # door) passes ``stored=None`` and the declared values are judged alone.
    from .lifecycle_vocabulary import (
        names_a_decision,
        read_decision_state,
    )
    _stored = stored if isinstance(stored, dict) else {}
    _kind = _mapping.get("eventKind")
    if _kind is None:
        _kind = event_kind if event_kind is not None else _stored.get("eventKind")
    if names_a_decision(_kind):
        # `props` over `stored` — exactly the merge `SET n += $props` performs,
        # so a DECLARED key wins over the node's value (a declared `None` too).
        _ended_at = _stored.get("endedAt")
        if "endedAt" in _mapping:
            _ended_at = _mapping.get("endedAt")
        if not _word_declared:
            _effective_word = _stored.get("status")
        # ⛔ A DECISION THAT ALREADY CHOSE CANNOT BE CALLED OFF (#15195). The
        # selection is EDGES, so the table cannot see it; the caller passes the
        # count. Retracting the selection is the reopen path, and its own door.
        # ⛔ ONLY `deprecated`. A CONCLUDED decision may be SUPERSEDED — its row in
        # the table says so — and superseding it keeps the selection it made. What
        # cannot happen is a decision that CHOSE becoming a called-off record: that
        # is a deliberative act undone, and the repair is to retract the choice.
        if selected_count and _effective_word == "deprecated" \
                and _ended_at:
            raise ValueError(
                f"Refused at `{door}`: this decision already SELECTED "
                f"{selected_count} option(s), and a decision that chose cannot be "
                "CALLED OFF (`deprecated`). WHAT TO DO: retract the selection(s) "
                "first (each `selectedIn` edge), then mark it called off — or "
                "leave it concluded and SUPERSEDE it, which keeps the choice.")
        # #15195: the SELECTION is `selectedIn` edges, not a field — this gate
        # judges the lifecycle only (see `decision_state_violation`).
        read_decision_state(ended_at=_ended_at,
                            word=_effective_word, door=door)
    for _value in outdated_values:
        if _value is None or isinstance(_value, bool):
            continue
        if not _status_is_discarded_by_every_writer(_value):
            raise ValueError(
                f"Refused: `outdated={_value!r}` is not a legal value on an "
                f":Event ({door}). `outdated` is contractually a BOOLEAN and it is "
                f"server-managed; a non-boolean is read as TERMINAL by the Cypher "
                f"predicate and as LIVE by the Python mirror, which is the "
                f"half-state #11825 records, reached through the one door that "
                f"writes props without `_sanitize_props`. WHAT TO DO: pass `True`, "
                f"`False`, or omit the key."
            )
    for _value in outdated_values:
        if _value is True:
            raise ValueError(
                f"Refused: `outdated={_value!r}` is not writable on an "
                f":Event ({door}). {_EVENT_LIFECYCLE_STATE_REFUSAL}"
            )


#: A plan that has not reached a terminal stage has not happened, so an operator
#: incident to it must not be promoted — the suppression #13100 re-homes from an
#: ``:Event``'s retired non-terminal ``status``. Read through
#: :func:`endpoint_permits_operator_promotion`; ``planned_occurrence`` owns the
#: kind and stage declarations, and this module takes them as arguments so the
#: predicate stays importable from a leaf.
def endpoint_permits_operator_promotion(
    status, outdated=False, *, plan_state=None,
    is_closed=None, stage_slot=None,
) -> bool:
    """True when one operator endpoint lets a draft operator be promoted.

    The ONE predicate behind ``sdk._promote_incident_operators``' all-endpoints
    gate, so the four-label sweep and its rules cannot drift. Three arms:

    * **dead** — :func:`is_terminal_status` over ALL FOUR of its inputs (status
      word, flag, ``is_closed``, ``stage_slot``) ends it. EP strips the node, so
      a promotion would leave a live operator over a dead input.
      ⛔ ``is_closed``/``stage_slot`` are new (#14796) and they are the caller's
      to pass: the endpoint read in ``sdk._promote_incident_operators`` has
      carried ``coalesce(s.isClosed, false)`` in its RETURN since #13100 but fed
      it ONLY into ``plan_position``, and only for a plan-kind endpoint — so a
      ``:Point``/``:Object`` endpoint ended by ``isClosed`` was promoted over,
      which is the identical pollution the flag arm exists for (#10828), one
      axis over. A non-plan endpoint has no ``plan_state``, so the marker has
      nowhere else to go, and that arm is now passed for EVERY endpoint kind.
      ⚠️ ``stage_slot`` is the half still unpassed, deliberately: for a plan it
      is ``plan_position``'s answer (the stored ``pipelineSlot`` prop is a cache
      a generic-door ending leaves stale, so reading the prop here would re-open
      the settle-forever defect that helper removed), and for a NON-plan
      ``:Point``/``:Object`` parked in a ``terminal`` slot with no marker it is a
      declared residual — the Cypher arms drop such a row while this gate does
      not, and closing it needs a resolved-slot answer added to this read, not
      the prop. ⚠️ A caller that omits BOTH is answering from the word axis
      alone.
    * **not live** — an explicitly non-``live`` stored word keeps the endpoint
      out. An ABSENT status reads live (the legacy-node rule, #9974 R1). This is
      the arm that still honours a **legacy** ``:Event`` row carrying ``draft``:
      the write door refuses that shape now (#13100), and the reader keeps
      reading it, because a stored fact is not corrected by refusing new writes
      (#2977 — the net stays wider than the door).
    * **planned, not happened** — a plan whose position is a non-terminal,
      still-resolving stage has not occurred yet, so it suppresses exactly as the
      retired ``:Event`` ``status='scheduled'`` did — and since #15147 (which
      REVERSED that retirement) an Event's own ``draft`` word suppresses here
      directly, so the arm now reads a SUPPORTED state rather than a legacy one.

      ⛔ ``plan_state`` is the dict ``planned_occurrence.plan_position`` returns,
      i.e. the WRITER's own answer (whether the record has ENDED — the durable
      marker OR a stage that resolves terminal — and, separately, whether a stage
      MOVE could be validated) — never the stored ``pipelineSlot`` prop, which is a
      cache that a generic-door ending leaves stale. Passing the resolved state
      is why this predicate takes a dict rather than a slot string: the earlier
      signature let a settled plan keep suppressing promotion for ever, and let
      the caller re-derive terminality at the call site (the drift #2901 exists
      to stop).

      Two bounds, so a plan is not suppressed for ever: an ENDED plan (marker or
      terminal stage) is a settled record, and a plan with **no position at all**
      is not evidence of anything (an extractor-minted ``core:plan`` Object was
      promoted over before this change; inventing a "not yet" for it would block
      that operator). So the arm fires on exactly one condition: the plan HAS a
      position and has NOT ended.

      ⛔ Both UNRESOLVABLE axes fail CLOSED, deliberately. An unknown
      ``pipelineStageId`` resolves to no slot exactly as a cleared/foreign
      ``pipelineStageKey`` does, and either is ONE supported, customer-callable
      write (``update_knowledge(id, pipelineStageId="Held")`` /
      ``pipelineStageKey=None``). Reading either as "no position, so no evidence"
      switched the suppression off for an occurrence that demonstrably has not
      happened — and did so PERMANENTLY for the stage-id axis, because the plan
      writers and ``advance_stage`` refuse every move on such a plan, so it can
      never reach a terminal stage. Neither axis loses the repair route (both
      are repaired by writing a declared stage id, which
      ``planned_occurrence._unresolvable_message`` prescribes), so denying here
      is recoverable; the durability bounds above are unchanged.

    ⛔ The **not live** arm is EVALUATED FIRST, and that order is load-bearing —
    see the ordering note at the code below. The bullet order above is the
    SEMANTIC reading, not the evaluation order.
    """
    # ⛔ ORDER IS LOAD-BEARING: the NOT-LIVE arm runs first, exactly as the
    # inline gate this predicate was extracted from did
    # (`origin/main:tortoise/sdk.py`: `(st or "live") == "live" and not
    # is_terminal_status(st, bool(od))` — equality FIRST, so `and`
    # short-circuited). `is_terminal_status` is a `frozenset` MEMBERSHIP test
    # (`(status or "") in TERMINAL_EXCLUDED_STATUSES`), and membership HASHES
    # the value, so a stored ARRAY `status` raises `TypeError: unhashable type`.
    # That value is reachable by ONE supported write: an array is PERSISTABLE,
    # so `update_knowledge(id, status=[…])` stores it verbatim on an `:Object`
    # (#8926), and `:Object` is an operator endpoint since #7853 widened the
    # four-label sweep. Running the membership test first turned the old silent
    # suppression into an unnamed 500 out of `tortoise_promote_point` (#10183).
    # The equality arm answers every non-`live` value WITHOUT hashing it, so
    # this order keeps each input's pre-#13100 answer: `""`/`0`/`None` still
    # read live, a list still suppresses, terminal words still deny. Normalising
    # the array to a word instead would be WRONG — `(None or "live") == "live"`
    # promotes the array row, which the pre-change gate never did.
    if (status or "live") != "live":
        return False
    if is_terminal_status(status, bool(outdated),
                          is_closed=is_closed, stage_slot=stage_slot):
        return False
    if plan_state is not None:
        # A plan that HAS a position and has not ENDED has not happened yet.
        # ⛔ The discriminant is NOT the resolved SLOT or `unresolvable`: a plan
        # whose stored stage key is missing, or whose stage id is not declared,
        # has no slot — and treating either as fail-open let one supported write
        # on the plan switch the suppression off for an occurrence that has not
        # happened (the key axis was fixed that way; the stage-id axis is the
        # identical reachability through the identical door). `ended` already
        # encodes every terminal answer (the durable marker, and a stage that
        # RESOLVES terminal), so the slot adds nothing here but the hole.
        not_yet = plan_state["has_position"] and not plan_state["ended"]
        return not not_yet
    return True


#: The keys an epistemic node's identity may live under, in resolution order
#: (#7927). ONE declaration for a question three widened surfaces ask —
#: ``audit``'s legacy-edge repair, ``ep.get_contested_claims`` and
#: ``ranking.resolve_contested_relevance`` — each of which used to spell
#: ``coalesce(id, eventId)`` inline with nothing pinning them together.
#:
#: ``id`` FIRST, deliberately. It used to DIVERGE from
#: ``projection._CANONICAL_ENTITY_ID_PROPS`` (which named ``eventId`` as the
#: Event family's PRIMARY identity key) and from
#: ``consistency._graph_view_key`` (eventId first for ``Event``): those answered
#: "which key identifies this node for the graph view", this answers "which key
#: does a READ hand back". #15734 removed the divergence — ``id`` is the
#: canonical key for every epistemic label, ``eventId`` is the Event's mirrored
#: read alias, and both registries above now say ``id`` too. This tuple keeps
#: ``eventId`` as the SECOND entry, because it is the alias a pre-#15734 node
#: carries and the value a caller may still hold.
#:
#: ⛔ The coalesced value is NOT a unique identity, and must not be used as one.
#: Pre-#15734 graphs could hold ``:Event {id:'X'}`` beside ``:Event
#: {eventId:'X'}`` (the cross-key shape ``consistency`` models, #8879), and the
#: SUFFIX branch could mint two Events sharing one ``id``. #15734 fixed those
#: WRITERS and heals the legacy nodes on graph open
#: (``projection._heal_event_identity``); the coalesce is kept for anything read
#: before that heal runs. Use this for DISPLAY and for handing a value back to a
#: caller; use ``id(n)`` (the internal node id) for every COMPARISON (a
#: self-reference guard) and every DEDUPE key. Both historical bugs are recorded
#: because a read path that resumes trusting the coalesced value as unique
#: re-creates them: a value-collision silently dropped a real counter-claim, and
#: a value-collision dedupe dropped a distinct Event row.
EPISTEMIC_ID_KEYS = ("id", "eventId")


def epistemic_identity(alias: str) -> str:
    """Cypher expression: ``alias``'s identity, whatever key it lives under.

    Use wherever a widened surface COMPARES or RETURNS an identity. Do not use
    it where the value will be fed back into an ``{id: …}`` anchor: an identity
    that came from ``eventId`` is not an ``id``, and an id-keyed frontier cannot
    follow it (the ``navigation._node_identity`` lesson, #8538) — such a leg must
    require ``alias.id`` instead, which is what the widened BFS/factor returns
    do (see ``analyze._bfs_select_operators``).
    """
    if len(EPISTEMIC_ID_KEYS) == 1:
        return f"{alias}.{EPISTEMIC_ID_KEYS[0]}"
    return "coalesce(" + ", ".join(
        f"{alias}.{key}" for key in EPISTEMIC_ID_KEYS) + ")"




#: The property each epistemic label stores its KIND under (#11928 review
#: round 1). One declaration for a question several reads ask, because the
#: per-label answer is NOT the same property and a read that assumes one is
#: silently blind on the others: ``create_object``/``create_event`` write
#: ``objectKind``/``eventKind`` and leave ``pointKind`` NULL, so a kind gate
#: written as ``n.pointKind`` is DEAD on exactly the labels #11928 widened to
#: (``why._assemble_tradeoffs`` had two of them; see its ``_TRADEOFFS_CYPHER``).
#:
#: ⛔ SCOPED TO THE EPISTEMIC FOUR, deliberately. ``ranking._enrich`` spells a
#: WIDER chain for its display kind (it appends ``documentKind`` and
#: ``sourceKind``, ``ranking.py``:2560) — this helper does NOT, because the
#: fields that consume it are restricted to ``EPISTEMIC_LABELS`` by
#: ``epistemic_disjunction``. A ``:Document``/``:Source`` kind read through
#: ``kind_expression`` is therefore ``''``: widen it HERE when a consumer needs
#: those labels, and never assume the two chains are the same rule.
KIND_PROPERTIES = ("pointKind", "objectKind", "subjectKind", "eventKind")


def kind_expression(alias: str) -> str:
    """Cypher expression: ``alias``'s KIND, whatever property its layer uses.

    ⚠️ "Its layer" means one of the four EPISTEMIC labels — see
    :data:`KIND_PROPERTIES` for the scope and for what a ``:Document``/
    ``:Source`` kind would answer (``''``).

    Use for any read that COMPARES or PARSES a node's kind across labels; the
    absent case coalesces to ``''`` (never NULL) so a caller's ``== "option"``
    arm is false rather than unanswerable, which is what every existing reader
    of this value does.

    ⛔ Do NOT use it as an identity, and do not confuse it with a label: an
    ``:Object {objectKind: 'option'}`` and a ``:Point {pointKind: 'option'}``
    answer the same KIND and are different layers.
    """
    return "coalesce(" + ", ".join(
        f"{alias}.{prop}" for prop in KIND_PROPERTIES) + ", '')"


def epistemic_disjunction(alias: str) -> str:
    """WHERE fragment: ``alias`` holds one of the epistemic labels.

    For TRAVERSAL positions only (the node is reached from an anchored
    operand). FalkorDB rejects pattern-position label disjunction, so the
    disjunction has to be a predicate. Example:

        MATCH (o:Point {is_operator:true})-[:IMPL|NAND]->(c)
        WHERE {epistemic_disjunction('c')}
    """
    return "(" + " OR ".join(
        f"{alias}:{label}" for label in EPISTEMIC_LABELS) + ")"


def epistemic_label_queries(template: str) -> list[str]:
    """Expand an ID-ANCHORED query template once per epistemic label.

    ``template`` must contain the literal token ``{label}`` in the node
    pattern's label position; only that token is substituted (the rest of
    the Cypher — including ``{id:$id}`` property maps — is untouched, which
    is why this uses ``str.replace`` and not ``str.format``). Keep the label
    on an id-anchored node so the per-(label, property) range index is used.
    """
    return [template.replace("{label}", label) for label in EPISTEMIC_LABELS]


def epistemic_labels_of(graph, ids) -> list[str]:
    """Epistemic labels PRESENT among ``ids`` — one batched query per label.

    ``graph`` is the Falkor graph handle (``projection.g``), not the
    projection wrapper.

    The NARROWING half of an id-anchored read (#7927): rather than running
    every id-anchored query once per label, resolve which labels actually
    occur and sweep only those. A Point-only id set (the overwhelming
    majority of EP reads) costs ONE query, not four.

    Resolution is FIRST-WINS in ``EPISTEMIC_LABELS`` order (Point first — the
    hot path) and MULTI-LABEL AWARE: a ``:Point:Object`` node (the shape
    ``update_point`` probes; no production path mints it) resolves as ``Point``
    and is still matched by a ``(n:Point)``-anchored query, so keeping either of
    its labels is correct. Only labels that actually resolved one of ``ids`` are
    returned, and the scan stops as soon as every id is accounted for.

    Returns at least ``EPISTEMIC_LABELS[0]`` so a caller's anchored query still
    runs for an id matching no epistemic label — exactly the pre-widening
    shape, which found nothing for such an id.
    """
    queries = dict(zip(
        EPISTEMIC_LABELS,
        epistemic_label_queries(
            "MATCH (n:{label}) WHERE n.id IN $ids RETURN n.id"),
        strict=True))
    unresolved = list(dict.fromkeys(ids))
    present: list[str] = []
    for label in EPISTEMIC_LABELS:
        if not unresolved:
            break
        rows = graph.query(
            queries[label], params={"ids": unresolved}).result_set
        found = {r[0] for r in rows} & set(unresolved)
        if found:
            present.append(label)
            unresolved = [i for i in unresolved if i not in found]
    return present or [EPISTEMIC_LABELS[0]]


def epistemic_sweep(graph, template: str, params: dict | None = None, *,
                   ids=None, labels=None) -> list:
    """Run an ID-ANCHORED template once per PRESENT epistemic label; merge rows.

    The single consumer-side entry point for an id-anchored multi-label read
    (#7927) — it composes the two primitives above rather than restating them:
    ``epistemic_label_queries`` expands the template, ``epistemic_labels_of``
    narrows the sweep to the labels actually present.

    ``graph`` is the Falkor graph handle (``projection.g``). ``ids`` defaults
    to ``params["ids"]`` (the convention every caller here follows);
    ``labels`` overrides the resolution when a caller already resolved them for
    this hop.

    DEDUPE CONTRACT: rows are PER LABEL, so a multi-labelled node
    (``:Point:Object``, the shape ``update_point`` probes and no production path
    mints) can be returned more than once. Key the result by node id, or dedupe —
    a list-shaped consumer that does neither will double-count.
    """
    params = params or {}
    if ids is None:
        ids = list(params.get("ids") or [])
    if labels is None:
        labels = epistemic_labels_of(graph, ids)
    rows: list = []
    for label, query in zip(
            EPISTEMIC_LABELS, epistemic_label_queries(template), strict=True):
        if label in labels:
            rows.extend(graph.query(query, params=params).result_set)
    return rows


# ══════════════════════════════════════════════════════════════════════════
# #7852 — the Layer-1 direction vocabulary: the model's four values, plus the
# two legacy aliases that remain readable.
#
# ONTOLOGY §8 records direction on the write with FOUR values:
#   ``->``  source → target    (confidence flows forward only)
#   ``<-``  target → source    (confidence flows backward only)
#   ``<->`` both ways
#   ``-``   neither — the connection exists and NO confidence transfers
#
# Before this change the runtime stored only the two legacy tokens
# (``unidirectional`` ≡ ``->``, ``bidirectional`` ≡ ``<->``) and compared them
# by NAME at each call site. The legacy tokens stay accepted (existing callers
# are byte-compatible and existing rows keep the token they were written with
# — there is NO data migration) and every READ boundary normalizes through
# ``direction_flows``, so a ``<-`` edge is never silently read as its opposite
# and a ``-`` edge transfers nothing.
#
# ONE declaration, imported by every reader — the same rule the status
# partition above is under. Do NOT re-spell these sets at a call site.
# ══════════════════════════════════════════════════════════════════════════

#: The model's four Layer-1 direction values (ONTOLOGY §8).
DIRECTION_VALUES = frozenset({"->", "<-", "<->", "-"})

#: The pre-#7852 runtime tokens — still accepted on the write and still read.
LEGACY_DIRECTION_VALUES = frozenset({"unidirectional", "bidirectional"})

#: Every token a write boundary accepts (the four model values + the two legacy
#: aliases). ``create_operator`` / ``create_direct_edge`` / the ingest contract
#: / the ``decide`` CLI all validate against THIS set.
ACCEPTED_DIRECTION_VALUES = DIRECTION_VALUES | LEGACY_DIRECTION_VALUES

#: Legacy token → the model value it means. ``unidirectional`` is source→target
#: (``->``); ``bidirectional`` is both ways (``<->``).
DIRECTION_ALIASES = {"unidirectional": "->", "bidirectional": "<->"}


def canonical_direction(value: str | None) -> str | None:
    """Normalize an accepted direction token to the model's four-value form.

    ``None`` stays ``None`` (absent — the caller canonicalizes per ``op_type``).
    A legacy token maps through ``DIRECTION_ALIASES``; an unrecognised token
    returns ``None`` so the caller decides (never a silent default).
    """
    if value is None:
        return None
    if not isinstance(value, str):
        # #10520 — a RAW-WRITTEN non-scalar `direction` (a list or map, reachable
        # by hand edit, a foreign/legacy writer or a bulk import) is UNHASHABLE,
        # so BOTH the frozenset membership test below and the alias dict lookup
        # raise `TypeError: unhashable type: 'list'` on it. That aborted every
        # reader that shares this one normalizer — including the EP LOAD path
        # (`TortoiseEP._affected_factors` -> `factor_direction` -> here), i.e. a
        # single junk property aborted a belief run it is not about. Junk is
        # ABSENT, which is the same reading `claim_class.normalize` gives a junk
        # claim-class token: `None` means absent to every consumer
        # (`direction_flows(None) == (True, True)` — the runtime's historical
        # mutual default), never a third state and never a crash.
        return None
    if value in DIRECTION_VALUES:
        return value
    return DIRECTION_ALIASES.get(value)


def direction_flows(value: str | None) -> tuple[bool, bool]:
    """``(source→target, target→source)`` for a stored direction token.

    This is the ONE read-side normalizer: every reader — EP's factor-message
    gating and back-message filters, the analyze BFS, the dedup comparison —
    asks here, so the four model values and the two legacy aliases cannot be
    interpreted differently in two places (the divergence that would read a
    ``<-`` edge as its opposite, or a ``-`` edge as a propagating one).

    ``->``/``unidirectional`` flow forward only; ``<-`` flows backward only;
    ``<->``/``bidirectional`` flow both ways; ``-`` flows neither (the
    connection exists and NO confidence transfers). Absent/unknown defaults
    to both ways — the runtime's historical default for a missing direction.
    """
    canonical = canonical_direction(value)
    if canonical is None:
        return (True, True)
    return (canonical in ("->", "<->"), canonical in ("<-", "<->"))


def is_neutral_direction(value: object) -> bool:
    """True when a stored direction token denotes the neutral ``'-'`` state.

    Strips surrounding whitespace so padded stored tokens (e.g. ``' - '``)
    match ``'-'``, while non-string values fall back to non-neutral (matching
    ``canonical_direction`` / ``direction_flows``).
    """
    if not isinstance(value, str):
        return False
    return canonical_direction(value.strip()) == "-"


def canonical_operator_semantics(value: object) -> str | None:
    """Canonical Layer-2 semantics word from a stored/requested value, or ``None``.

    Only non-empty strings that resolve (after stripping whitespace and applying
    ``SEMANTICS_TRANSITION``) into ``SEMANTICS_VALUES`` return a canonical word.
    Non-string values, empty/whitespace-only strings, and unknown strings return
    ``None``.
    """
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    from tortoise.pack_registry import SEMANTICS_TRANSITION, SEMANTICS_VALUES

    canon = SEMANTICS_TRANSITION.get(cleaned, cleaned)
    return canon if canon in SEMANTICS_VALUES else None


def operator_semantics_matches(
    stored_semantics: object,
    *,
    wanted: str | None,
    stored_label: object = None,
    fallback_labels: frozenset[str] | set[str] | tuple[str, ...] = (),
) -> bool:
    """Single source of truth for matching a stored operator's semantics/label.

    Precedence:
    1. Absent ``stored_semantics`` (``None`` or ``""``): legacy fallback —
       matches when ``wanted is None``, or when ``stored_label`` is in
       ``fallback_labels``.
    2. Present ``stored_semantics`` (any other value, including padded strings,
       whitespace-only strings, unknown strings, and malformed non-strings like
       ``42``): NEVER falls back to ``stored_label``; matches iff
       ``canonical_operator_semantics(stored_semantics)`` equals
       ``canonical_operator_semantics(wanted)`` (both non-``None``).
    """
    if stored_semantics is None or stored_semantics == "":
        if wanted is None:
            return True
        return isinstance(stored_label, str) and stored_label in fallback_labels
    wanted_canon = canonical_operator_semantics(wanted)
    if wanted_canon is None:
        return False
    stored_canon = canonical_operator_semantics(stored_semantics)
    return stored_canon is not None and stored_canon == wanted_canon


def is_default_direction(value: str | None) -> bool:
    """True when ``value`` does not DIFFERENTIATE from the mutual default.

    The signature default (``bidirectional``) and its model spelling (``<->``)
    both mean "not declared"; an absent direction does too. Used to decide
    whether a declared Layer-2 ``semantics`` may resolve the direction: the
    meaning outranks a non-declaration, never a value the caller differentiated.
    """
    canonical = canonical_direction(value)
    # `value is None` is the ONE "no direction was supplied" case; any other
    # token the vocabulary does not recognise must NOT read as default —
    # otherwise a caller's typo (`sideways`) would be silently overwritten by a
    # declared `semantics` before validation could refuse it.
    return value is None or canonical == "<->"


def direction_spellings(value: str | None) -> frozenset[str]:
    """Every stored token equivalent to ``value`` (canonical + legacy alias).

    Storage is VERBATIM (no migration), so one meaning may be spelled two ways
    on disk. A reader that compares a direction against stored values as a
    string must compare against the whole equivalence class — otherwise a
    ``->`` operator written after this change is invisible to a legacy-token
    lookup, and the idempotent ingest path mints a silent DUPLICATE.
    """
    canonical = canonical_direction(value)
    if canonical is None:
        canonical = "<->"
    return frozenset(
        {canonical}
        | {legacy for legacy, canon in DIRECTION_ALIASES.items()
           if canon == canonical}
    )
