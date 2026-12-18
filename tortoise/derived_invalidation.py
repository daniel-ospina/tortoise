"""#11926 — retiring a derived state when the thing it was derived from changes.

#11822 built the arrow that compares a reading to a target and writes the answer
as a claim (``tortoise/goal_judgement.py``). This module is the arrow's OTHER
half: what happens to that claim when one of its three inputs is replaced. Before
this module the answer was **nothing** — measured on #11926 — and the graph kept
a conclusion whose justification was gone. ⛔ The phrase is the ISSUE's, not the
plan's: *"the worst failure mode the EP layer has"* is quoted from issue #11926's
body — it appears in no document in this tree — and the plan of record applies it
to the three inputs in
``docs/plans/2026-11-11-goal-measurement-and-reasoning.md`` §3 rows 8, 9 and 12:

    ===========================  ==========================================
    what changes                 what used to happen
    ===========================  ==========================================
    the TARGET is revised        the state derived under the old bar stayed
    (comparator/threshold/dwell) current — a goal could sit at ``met`` after
                                 the threshold moved
    the DEFINITION changes       readings under two definitions were trended
    (what the indicator means)   together, and the state built from the old
                                 definition stayed current
    the GOAL is retired,         the states derived from it kept counting
    abandoned or superseded
    ===========================  ==========================================

Three properties of this module are deliberate and are the ones a reviewer should
push back on explicitly if they are wrong:

1. **ONE retire door, and it is an existing one.** A derived state whose
   justification is gone has NO successor, so it is retired with
   ``sdk.retract_point`` — tombstone-retract, terminal, journalled
   (``PointRetracted``), window end stamped. ``supersede_point`` is the wrong verb
   here (it needs a replacement, and would transfer the dead claim's operator onto
   whatever it was handed), and ``invalidate_point`` is the wrong verb too (it
   requires a ``corrected_by`` point and mints a ``CORRECTS`` edge to it). What it
   shares with the reading-change path is the FACTS a reader sees — a terminal
   status, a stamped window end and exclusion from every live read — not the
   mechanism: a reading change goes through ``supersede_point`` (status
   ``superseded``, a SUCCESSOR, the predecessor's operator TRANSFERRED onto it),
   while a retirement has no successor to hand anything to and therefore uses
   ``retract_point``. ⛔ The difference is stated because it has a residual of its
   own (below): a retracted claim's operator is neither transferred nor removed.
   #11824 (the uniform cross-kind ``replace``) is still open; nothing here
   re-implements it, and no migration, backfill or compatibility shim is carried.
2. **The decision is declared and the set is CLOSED.** :data:`STALE_REASONS`
   names every reason a derived state may be retired for; there is no ``reason``
   string a caller can invent, and ``tests/test_11926_derived_invalidation.py``
   proves each one is reachable from a graph a caller can actually build. This is
   §5's posture applied to the invalidation half: a hardcoded ``if`` chain's
   MISSING case is invisible, a declared set's is not.
3. **Nothing fires on its own.** Every entry point here is an explicit caller
   call, exactly as in #11822: #7860's **D13 — "what triggers the loop?" — is
   still unruled**, so this module builds no watcher, no hook and no schedule. A
   caller that wants the loop to react calls :func:`invalidate_stale`; the
   re-derivation that follows a retirement is a separate ``judge_and_record``
   call, which this module does NOT make for you (making it here would be
   deciding D13 by shipping).

⛔ WHAT THIS MODULE DOES NOT DO, stated so the boundary is visible rather than
implied. These are recorded residuals, not oversights:

* **It does not clear a stale EP posterior.** After a judgement is retired, the
  GOAL's ``goalState`` cache is reconciled (below), but the numeric
  ``confidence``/``posterior_alpha``/``posterior_beta`` EP last wrote onto the
  goal Object stay as they were: a node with no factors is not recomputed, and
  writing EP-owned state from here would be a second writer for a quantity EP
  owns. MEASURED (embedded lane, 2026-11-12): goal ``confidence`` 0.6502 before
  the retirement and 0.6502 after, while ``compute_confidence()`` no longer
  reports the goal at all — i.e. the *claim* stops counting immediately and the
  cached number ages out on the next pass that has a factor for it. Filed
  against the EP/``replace`` lane (#11824), not silently repaired here.
* **It does not move the retired claim's OPERATOR.** The door is
  ``retract_point``, which touches no operator, so the IMPL operator that carried
  the claim stays in the graph pointing at a retracted Point. EP is safe — a
  terminal input never participates in a propagation pass (``ep.py``'s shared
  ``TERMINAL_EXCLUDED_STATUSES`` predicate), measured: ``compute_confidence()``
  stops reporting the goal. What is left is graph litter that a supersession would
  have migrated: MEASURED, the documented follow-up ``judge_and_record`` returns a
  NEW ``operator_id`` with ``extraOperators: []`` — no transfer — so each
  retire → re-derive cycle adds one operator. Removing or re-pointing it is the
  ``replace`` primitive's job (#11824), the same lane that owns the EP-posterior
  residual above; doing it here would be a second writer for an edge this module
  did not mint.
* **It does not propagate a goal's retirement to its targets and sub-goals**
  (design of record row 12's second half). That is lifecycle propagation across
  entity kinds — the five-mechanisms problem #11824 exists to unify — and this
  module only retires the states DERIVED from the retired input, which is the
  half #11926's own "The shape" section asks for.
* **It does not retire a reading** (an ``:Event``). #11825 owns that (an Event
  cannot be superseded today), and a reading's value is never invalidated by this
  module — only the state derived from it.
* **It does not re-derive.** See the header's third property.
* **It does not stamp the reason on the retired claim.** ``status='retracted'``
  and the window end ARE durable (``retract_point`` journals them), but the
  human-readable reason is returned to the caller and is recomputable from the
  graph by :func:`invalidation_for` at any time. MEASURED: stamping it with
  ``update_point`` writes a live-only prop that neither replay fold carries, so
  ``check-consistency`` reds a FAITHFUL graph permanently. The block below
  :data:`STALE_REASONS` carries the full measurement; teaching the folds is the
  sanctioned fix and belongs to #11928's explain path, not to this lane.

`goalState` IS A CACHE, AND A RETIREMENT MUST NOT OUTRANK A WORD NOBODY MEASURED.
#11822's rule for ``unknown`` (never write ``active`` over a human's ``blocked``)
extends to the retirement path, and the gate is on the WORD IN THE CACHE — not on
why the judgement went. A cache holding a word this engine wrote
(:data:`DERIVED_GOAL_STATES`) is reconciled to what still stands, or cleared when
nothing does; a cache holding ANY OTHER word (``active``, ``blocked``,
``superseded``, ``abandoned``) is a decision nobody measured, so it
is preserved and reported. Gating on the REASON instead fails in both directions
and is what a review measured: a goal retired by its ``status`` kept ``met``
forever (the ``goal-retired`` arm reconciled nothing), while a ``blocked`` goal
lost its word to a ``target-revised`` retirement that cleared the cache under it.

Note: Tortoise's epistemic layer and Expectation Propagation (EP) mechanism
are patent pending (patent application filed).
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from .goal_judgement import (
    _ROW_FLIP,
    DEFINITION_BOUNDARY_PROP,
    GOAL_STATE_CACHE,
    JUDGEMENT_STATES,
    _declared_dwell,
    _num,
    canonical_comparator,
    instant_at_or_after,
    latest_judgement,
    live_judgements,
)
from .live import (
    TERMINAL_EXCLUDED_STATUSES,
    is_position_ended,  # #13034: the position half of the currency rule
    # #14796: the ONE predicate the READER rule is answered from — the goal's
    # own retirement question is the same question, so it asks the same
    # function rather than re-spelling a vocabulary test beside it.
    is_terminal_status,
)

__all__ = [
    "DEFINITION_BOUNDARY_PROP",
    "DERIVED_GOAL_STATES",
    "GONE_UNPROVEN",
    "NOT_DURABLE_REASON",
    "RETIRED_GOAL_STATES",
    "STALE_REASONS",
    "Invalidation",
    "Verdict",
    "invalidate",
    "invalidate_stale",
    "invalidation_for",
    "mark_definition_change",
    "reconcile_goal_state_cache",
    "reconcile_goal_states",
    "verdicts",
]

#: Every reason a derived state may be retired for — the CLOSED set, in the order
#: :func:`invalidation_for` tests them. The ordering is the precedence, and it is
#: deliberate: the further UP the chain the change is, the less a narrower reason
#: about one input tells you. A retired GOAL makes every judgement about it moot
#: whatever its target says, so it is tested first; a retired TARGET outranks a
#: revised bar on the same node (there is no bar to compare when the target is no
#: longer live); a moved DEFINITION (what the number means) outranks a moved bar
#: (what the bar is), because a reading taken under another definition is not
#: comparable at all.
STALE_REASONS = (
    "goal-retired",
    "target-retired",
    "indicator-retired",
    "definition-changed",
    "target-revised",
)

#: The ``goalState`` words that mean the goal is no longer a pursued commitment.
#: A SUBSET of the closed #7856 vocabulary (``sdk.GOAL_STATE_VALUES``) and pinned
#: as such by a test — ``met``/``unmet``/``blocked``/``active`` are states OF a
#: live commitment and must never be read as its retirement. (§5 of
#: ``docs/plans/2026-11-15-state-lifecycle-and-pipelines.md``: these are the
#: lifecycle's endings spelled on the achievement axis, and since #13035 the SDK
#: write boundary refuses a goal whose ``goalState`` ending and ``status`` ending
#: disagree — so this arm and the readers that ask ``status`` now answer about
#: the same goals.)
RETIRED_GOAL_STATES = frozenset({"superseded", "abandoned"})

#: The only ``goalState`` words :func:`goal_judgement.record_judgement` can write
#: — i.e. the words that ARE the cache of a judgement. Derived from
#: :data:`goal_judgement.GOAL_STATE_CACHE` (never hand-written): a word the writer
#: cannot write is not a cache value, and reconciling over one would erase a
#: decision nobody measured.
DERIVED_GOAL_STATES = frozenset(
    word for word in GOAL_STATE_CACHE.values() if word is not None
)

#: ⛔ THE REASON IS NOT STAMPED ON THE CLAIM, and that is a MEASURED decision
#: rather than an omission. ``update_point`` journals a ``PointRevised`` that
#: CARRIES an arbitrary prop, but neither replay fold carries it back: the pure
#: fold (``projection/__init__.py::_apply_one``'s ``PointRevised`` arm) rebuilds a
#: fixed field set, and the graph fold (``_revise_point``) builds its clauses the
#: same way — so a live-only prop makes ``check-consistency`` report
#: ``divergence="content"`` on a FAITHFUL graph, with advice ("replay the
#: journal") that reproduces exactly that graph and can never clear it. MEASURED
#: on this lane before the decision, with the three props written::
#:
#:     divergent_points: [{fields: ['invalidatedAt','invalidatedBy',
#:                                  'invalidationReason']}]
#:
#: teaching the two folds a new prop family is the sanctioned fix (the
#: #8317/#5048/#3817 class, one field at a time) and it is NOT this issue's: it
#: touches the most sensitive replay code in the repo to carry PROVENANCE, while
#: the reason is recomputable from the graph by :func:`invalidation_for` at any
#: time and is returned to the caller by :func:`invalidate`. So the retirement
#: records WHAT it did durably — ``status='retracted'`` plus the window end, both
#: journalled by ``retract_point`` — and the reason lives in the ANSWER. A durable
#: in-graph reason (what #11928's explain path would want) is a follow-up with its
#: own fold, deliberately not smuggled in here. The claim's own
#: ``judgementState``/``comparator``/``threshold`` are never touched: a retirement
#: records that the claim stopped counting, never a rewrite of what it said
#: (#11822's rule for the supersession path).


class _Missing:
    """The node does not exist. Distinct from an UNREADABLE read (#11953's lesson).

    A missing node is evidence that nothing can be derived from it; a failed read
    is evidence of nothing at all. Folding them together would retire a
    judgement because the database hiccuped, and a retirement is terminal — it
    cannot be undone by the next pass the way a refused write can.
    """

    __slots__ = ()

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return "MISSING"


MISSING = _Missing()


@dataclass(frozen=True)
class Invalidation:
    """One derived state that must stop counting, and the reason it must."""

    judgement_id: str
    reason: str
    detail: str
    #: The instant the justification is KNOWN to have gone away, when the graph
    #: records one (the definition boundary does; a target's or a goal's
    #: lifecycle does not). ``None`` means "we did not observe the instant", and
    #: :func:`invalidate` then stamps the call's own clock rather than inventing
    #: one — an undated retirement would leave the claim's window open forever.
    effective_at: Any = None
    state: str | None = None
    goal_id: str | None = None
    indicator_id: str | None = None
    target_id: str | None = None

    def __post_init__(self) -> None:
        if self.reason not in STALE_REASONS:  # pragma: no cover - closed set
            raise AssertionError(
                f"undeclared invalidation reason {self.reason!r} — the set is "
                f"closed: {STALE_REASONS}"
            )

    def as_dict(self) -> dict:
        return {
            "judgementId": self.judgement_id,
            "reason": self.reason,
            "detail": self.detail,
            "effectiveAt": self.effective_at,
            "state": self.state,
            "goalId": self.goal_id,
            "indicatorId": self.indicator_id,
            "targetId": self.target_id,
        }


@dataclass(frozen=True)
class Verdict:
    """The answer for ONE live judgement: retire it, leave it, or say why that is
    undecidable.

    A HEALTHY verdict sets neither field. ``undecidable`` exists because "we
    could not tell" must never be reported as "nothing to do": a definition
    boundary stored in a spelling that names no instant makes
    ``definition-changed`` undecidable — and an undecidable entry is surfaced by
    :func:`invalidate_stale` in its own bucket, never dropped.
    """

    judgement_id: str
    invalidation: Invalidation | None = None
    undecidable: str | None = None

    def __post_init__(self) -> None:
        # A HEALTHY verdict carries neither field — that is the common case and
        # the one the invariant must not forbid. It forbids the contradiction
        # (both set: retire it AND we cannot tell), which is the only
        # combination a caller could act on wrongly.
        if self.invalidation is not None and self.undecidable is not None:
            raise AssertionError(
                "a Verdict carries AT MOST ONE of an invalidation and an "
                f"undecidable reason ({self!r})"
            )


class _Nodes:
    """Per-sweep node reads, memoised, with MISSING and UNREADABLE kept apart."""

    def __init__(self, sdk: Any) -> None:
        self._sdk = sdk
        self._cache: dict[str, Any] = {}

    def get(self, node_id: Any) -> Any:
        """The node's properties, ``MISSING``, or ``None`` when the read failed."""
        if not node_id:
            return MISSING
        key = str(node_id)
        if key in self._cache:
            return self._cache[key]
        try:
            # ⛔ `cache_only=True` ON PURPOSE (#13093). `sdk.get_entity` is the
            # caller-facing door and now honours the record seam
            # (`TORTOISE_RECORD_SERVE`), so on an armed deployment it can answer
            # from the record or with a TRUTHY `{"residency": "not-hot"}`
            # marker — neither of which this mid-sweep path may read. It wants
            # the CACHE's own answer, `{}` for "not there", which is what the
            # flag forwards to (`_get_entity`, the cache-only accessor).
            node = self._sdk.get_entity(key, cache_only=True) or MISSING
        except Exception:
            # ⛔ NOT cached: a transient failure must not become this sweep's
            # answer for every judgement on the node.
            return None
        self._cache[key] = node
        return node


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _retirement(node: Any, *, goal: bool = False) -> str | None:
    """Why ``node`` is no longer a live input, or ``None`` when it still is.

    ``node`` is a properties dict, :data:`MISSING`, or ``None`` for a failed read;
    a failed read is the caller's to report, so this returns ``None`` for it and
    :func:`invalidation_for` turns that into ``undecidable``.
    """
    if node is MISSING:
        return "it no longer exists"
    if not isinstance(node, dict):
        return None
    status = node.get("status")
    # ⛔ THE RECALL LANE'S OWN OBJECT VOCABULARY, NOT THE NARROWER FOLD (#11926
    # review, P1). `commit_ops.OBJECT_TERMINAL_STATUSES` omits `outdated` — the
    # legacy supersede/invalidate WORD — and the OBJECT family is SPLIT about it:
    # the four retrieval legs and the recall view still SERVE an Object whose
    # status is `outdated` (`search_engine._status_vocab_for`; cited by SHAPE, not
    # by line — a stale pointer here read `commit_ops.py:1472` while the text lives
    # ~1,100 lines below it, #12457 review cycle 9. The source states it:
    # *"'outdated' IS visible — it is not in the
    # object vocabulary, only in the POINT-terminal set"*), while the recall
    # fold's own exclusion, ``assembly._RECALL_OBJECT_EXCLUDED_STATUSES``, is
    # `OBJECT_TERMINAL_STATUSES | {"outdated"}` and is frozen by
    # `tests/test_assembly_pure.py`.
    #
    # So this arm follows the RECALL lane, and the reason is STALENESS, not
    # "every reader agrees": `outdated` is the legacy invalidate/stale word, and
    # a state derived from an input carrying it is exactly the stale conclusion
    # #11926 exists to retire (re-derivation mints a fresh claim, so nothing is
    # lost). MEASURED red before this arm existed:
    # `update_entity(<goal>, status='outdated')` was an accepted public write and
    # the verdict came back ``None`` — HEALTHY, not `goal-retired`.
    # ⚠️ #11824 S0 closed that WRITE (the word is refused at the door now), which
    # makes this arm's population the STORED rows only — which is what it always
    # answered for. `TERMINAL_EXCLUDED_STATUSES` = {retracted, superseded,
    # outdated, archived} ∪ {deprecated}: the first four are READ words whose
    # writers are gone (``outdated`` refused; ``archived``/``retracted`` stored as
    # ``deprecated``), and ``deprecated``/``superseded`` are the two a door still
    # mints. The set stays as-is because it names what a ROW may hold, not what a
    # writer may say, and `draft`/`live` are correctly not members.
    if isinstance(status, str) and status in TERMINAL_EXCLUDED_STATUSES:
        return f"its status is {status!r}"
    # The OTHER legacy spelling: `outdated=true` with a live status. No Object
    # WRITER sets it (``live._terminal_excluded`` passes
    # ``include_outdated_flag=False`` for Objects for that reason), so this shape
    # only appears in legacy data — the population a retirement sweep must not
    # serve as live.
    #
    # ⛔ READ BY ``bool()``, not ``is True``, and that is not a detail: it is how
    # ``live.is_terminal_status``'s flag half reads it, and it is what the Cypher
    # predicate agrees with on every BOOLEAN, NULL, non-empty string and non-zero
    # number. An identity test diverges on a truthy non-boolean legacy value —
    # a node holding `outdated = 'true'` is terminal to the flag-aware read
    # surfaces and was LIVE here, which is the same disagreement this arm exists
    # to end. The one CLASS where ``bool()`` and the Cypher predicate still differ —
    # falsy-but-not-``false`` values (``0``/``0.0``, ``""``): live here, terminal in
    # Cypher — is the residual ``is_terminal_status`` documents and no in-repo writer
    # can produce (#7075). Both spellings point the same way there (Python live,
    # graph terminal): the direction this fix CLOSES, not its opposite.
    if bool(node.get("outdated")):
        return "its legacy outdated flag is set"
    # ── the POSITION axis (#13034, design §6) ─────────────────────────────────
    # The lifecycle word is only ONE of the two places an ending is declared. A
    # target ended by the durable `isClosed` marker, or by sitting in a stage
    # whose slot is `terminal`, is no longer a live input — and this sweep was
    # answering currency entirely by itself (`status`, `outdated`,
    # `supersededBy`, `goalState`), so its derived caches stayed live while
    # every read surface had dropped the record. The two sources AGREE rather
    # than override one another (`pipeline.py:924-943`): `isClosed` is the
    # durable half, and a terminal slot ends a node whose marker was never
    # written.
    #
    # ⛔ The test is the shared one (`live.is_position_ended`), not a status
    # comparison spelled here: `isClosed` is read by `bool()` exactly as
    # `advance_stage` reads it, and a stage is judged by its SLOT, never by a
    # name a pack is free to rename (design §4.1).
    if is_position_ended(is_closed=node.get("isClosed"),
                         stage_slot=node.get("pipelineSlot")):
        return "it is closed on the position axis (isClosed or a terminal stage)"
    successor = node.get("supersededBy") or node.get("superseded_by")
    if successor:
        return f"it was superseded by {successor!r}"
    if goal:
        state = node.get("goalState")
        if isinstance(state, str) and state in RETIRED_GOAL_STATES:
            return f"its goalState is {state!r}"
    return None


_BAR_UNREADABLE = object()


def _live_bar(node: dict) -> dict:
    """The target's CURRENT judging bar, with each field independently readable.

    ``Target.from_node`` refuses a target that declares no comparison; this
    reader must NOT refuse, because "the target stopped declaring a comparator"
    is itself a revision to report rather than a raise — so an unreadable field
    is carried through as a sentinel/None and described by :func:`_drift`.

    ``unit``/``max_age_s`` (#16631) are the optional bar fields added beside
    ``comparator``/``threshold``/``dwell``. ``unit``/``max_age_s`` are absent by
    default (``None``), so an unreadable declaration is distinct from absent via
    :data:`_BAR_UNREADABLE`.
    """
    comparator = node.get("comparator")
    try:
        canonical = canonical_comparator(comparator) if comparator is not None else None
    except ValueError:
        canonical = None
    dwell = _declared_dwell(node.get("dwell"))
    if isinstance(dwell, bool) or not isinstance(dwell, int) or dwell < 1:
        dwell = None
    raw_unit = node.get("unit")
    if raw_unit is None:
        unit: object = None
    elif isinstance(raw_unit, str):
        unit = raw_unit.strip().lower() or None
    else:
        unit = _BAR_UNREADABLE
    raw_max = (
        node["maxAgeSeconds"]
        if ("maxAgeSeconds" in node and node["maxAgeSeconds"] is not None)
        else node.get("max_age_s")
    )
    if raw_max is None:
        max_age: object = None
    else:
        parsed = _num(raw_max)
        max_age = float(parsed) if (parsed is not None and parsed >= 0.0) else _BAR_UNREADABLE
    return {"comparator": canonical,
            "threshold": _num(node.get("threshold")),
            "dwell": dwell,
            "unit": unit,
            "max_age_s": max_age}


def _drift(judgement: dict, node: dict) -> str | None:
    """What moved between the bar the judgement RECORDED and the target's now.

    ⛔ The recorded side is the claim's own stored ``comparator``/``threshold``/
    ``dwell``, written by #11822 at derivation time. That is what makes this
    check work on claims written BEFORE this module existed, with no backfill and
    no shim: the bar was always copied onto the claim, so the derivation is
    self-describing and the comparison needs nothing the graph does not already
    hold.
    """
    live = _live_bar(node)
    changes: list[str] = []

    recorded_comparator = judgement.get("comparator")
    if recorded_comparator is not None:
        try:
            recorded_comparator = canonical_comparator(recorded_comparator)
        except ValueError:  # pragma: no cover - the writer canonicalises it
            recorded_comparator = str(recorded_comparator)
        if live["comparator"] is None:
            changes.append(
                f"comparator {recorded_comparator!r} -> unreadable "
                f"({node.get('comparator')!r})"
            )
        elif live["comparator"] != recorded_comparator:
            changes.append(f"comparator {recorded_comparator!r} -> {live['comparator']!r}")

    recorded_threshold = _num(judgement.get("threshold"))
    if recorded_threshold is not None:
        if live["threshold"] is None:
            changes.append(
                f"threshold {recorded_threshold:g} -> unreadable "
                f"({node.get('threshold')!r})"
            )
        elif live["threshold"] != recorded_threshold:
            changes.append(f"threshold {recorded_threshold:g} -> {live['threshold']:g}")

    recorded_dwell = _declared_dwell(judgement.get("dwell"))
    if isinstance(recorded_dwell, int) and not isinstance(recorded_dwell, bool):
        if live["dwell"] is None:
            changes.append(
                f"dwell {recorded_dwell} -> unreadable ({node.get('dwell')!r})"
            )
        elif live["dwell"] != recorded_dwell:
            changes.append(f"dwell {recorded_dwell} -> {live['dwell']}")

    # #16631: unit pin and freshness window — the two bar fields this PR added.
    # Compare normalized forms; absent (None) on the claim means the judgement
    # was derived when the target declared none, so a target that now declares
    # one (or stops declaring one) is a bar revision.
    recorded_unit_raw = judgement.get("unit")
    if isinstance(recorded_unit_raw, str):
        recorded_unit = recorded_unit_raw.strip().lower() or None
    else:
        recorded_unit = None
    live_unit = live["unit"]
    if live_unit is _BAR_UNREADABLE:
        changes.append(
            f"unit {recorded_unit!r} -> unreadable ({node.get('unit')!r})"
        )
    elif live_unit != recorded_unit:
        changes.append(f"unit {recorded_unit!r} -> {live_unit!r}")

    recorded_max_raw = judgement.get("maxAgeSeconds")
    if recorded_max_raw is None:
        recorded_max_raw = judgement.get("max_age_s")
    recorded_max_num = _num(recorded_max_raw) if recorded_max_raw is not None else None
    recorded_max = float(recorded_max_num) if recorded_max_num is not None else None
    live_max = live["max_age_s"]
    if live_max is _BAR_UNREADABLE:
        raw_live_max = (
            node["maxAgeSeconds"]
            if ("maxAgeSeconds" in node and node["maxAgeSeconds"] is not None)
            else node.get("max_age_s")
        )
        changes.append(
            f"max_age_s {recorded_max!r} -> unreadable ({raw_live_max!r})"
        )
    elif live_max != recorded_max:
        changes.append(f"max_age_s {recorded_max!r} -> {live_max!r}")

    return ", ".join(changes) if changes else None


def invalidation_for(
    sdk: Any,
    judgement: dict,
    *,
    nodes: _Nodes | None = None,
) -> Verdict:
    """Does this live judgement still stand? A :class:`Verdict`, never a guess.

    ``judgement`` is a live judgement's properties (as
    :func:`goal_judgement.live_judgements` returns them). The checks run in
    :data:`STALE_REASONS` order and the FIRST applicable one wins.
    """
    reader = nodes if nodes is not None else _Nodes(sdk)
    judgement_id = judgement.get("id") or ""
    goal_id = judgement.get("goalId")
    indicator_id = judgement.get("indicatorId")
    target_id = judgement.get("targetId")
    state = judgement.get("judgementState")
    if state not in JUDGEMENT_STATES:  # pragma: no cover - the writer validates
        state = None

    def _verdict(reason: str, detail: str, effective_at: Any = None) -> Verdict:
        return Verdict(judgement_id=judgement_id, invalidation=Invalidation(
            judgement_id=judgement_id, reason=reason, detail=detail,
            effective_at=effective_at, state=state, goal_id=goal_id,
            indicator_id=indicator_id, target_id=target_id,
        ))

    #: Set when a SCOPE dimension (goal / target / indicator) cannot be decided.
    #: Like :data:`undecidable_definition` below, it is reported only when no
    #: DEFINITE finding exists — a claim whose bar has visibly moved is stale
    #: whether or not the claim also fails to name its indicator.
    undecidable_scope: str | None = None

    # 1. the GOAL. A judgement is a claim ABOUT a goal; once the commitment is
    #    retired there is nothing for it to be about.
    #    ⛔ A claim that NAMES no goal is UNDECIDABLE, never `goal-retired`:
    #    `_Nodes.get` maps a falsy id to MISSING (which `_retirement` reads as "it
    #    no longer exists"), so without this guard an unnamed dimension is retired
    #    with a claim about a node that was never named — terminally, since the
    #    retirement cannot be undone. The same guard is stated below for the
    #    target, and it is needed here for the SAME reason (a corrupt or
    #    partial claim, not a graph change).
    if not goal_id:
        undecidable_scope = (
            "the judgement names no goal, so there is no commitment whose "
            "retirement could retire it")
        goal = None
    else:
        goal = reader.get(goal_id)
        if goal is None:
            undecidable_scope = (
                f"the goal {goal_id!r} could not be read, so whether it is "
                "retired is unknown")
        else:
            retired = _retirement(goal, goal=True)
            if retired:
                return _verdict("goal-retired",
                                f"the goal {goal_id!r} is retired — {retired}")

    # 2. the TARGET. A retired target cannot be the bar anything is judged against.
    #    ⛔ A claim that NAMES no target is undecidable rather than stale: the
    #    writer has required `targetId` since #11965, so an unnamed one is a
    #    legacy shape, and retiring it here would turn a writer-side fix into a
    #    mass retirement on a technicality.
    #
    #    ⛔ AND ALL FOUR OF THESE ARE **DEFERRED**, NOT RETURNED. An unnamed or
    #    unreadable dimension is an ABSENCE of evidence; the bar check below is
    #    evidence. Returning here let an unnamed `indicatorId` — the pre-#11965
    #    shape this file's own comment says an unscoped sweep meets — SHIELD a
    #    claim whose bar had visibly moved, so a stale claim survived a target
    #    revision and the goal kept reading `met`. MEASURED (review cycle 7):
    #    judgementState=`met`, `indicatorId` removed, `threshold 10.0 -> 8.0`
    #    (so `9.0 <= 8.0` is false) -> verdict `undecidable (names no
    #    indicator)`, `invalidation: None`. Only DEFINITE findings (a retired
    #    input, a derived-before-the-boundary claim, a revised bar) return early;
    #    the deferred strings are reported at the end, when nothing definite was
    #    found. No retirement is added by this ordering.
    if not target_id:
        undecidable_scope = undecidable_scope or (
            "the judgement names no target, so its bar cannot be compared with "
            "the target that replaced it")
        target = None
    else:
        target = reader.get(target_id)
        if target is None:
            undecidable_scope = undecidable_scope or (
                f"the target {target_id!r} could not be read, so whether it is "
                "retired is unknown")
        else:
            retired = _retirement(target)
            if retired:
                return _verdict("target-retired",
                                f"the target {target_id!r} is retired — {retired}")

    # 3. the INDICATOR (the definition's home).
    #    ⛔ The same unnamed guard, and this one is REACHABLE from real data:
    #    claims written by the pre-#11965 writer carry `judgementState` + `goalId`
    #    and NO `indicatorId` (the argument defaulted to `None` and the writer
    #    stored the prop only for a truthy id), which is exactly what an unscoped
    #    repair sweep meets.
    if not indicator_id:
        undecidable_scope = undecidable_scope or (
            "the judgement names no indicator, so there is no definition whose "
            "change could retire it (a pre-#11965 claim)")
        indicator = None
    else:
        indicator = reader.get(indicator_id)
        if indicator is None:
            undecidable_scope = undecidable_scope or (
                f"the indicator {indicator_id!r} could not be read, so whether "
                "it is retired is unknown")
        else:
            retired = _retirement(indicator)
            if retired:
                return _verdict("indicator-retired",
                                f"the indicator {indicator_id!r} is retired — {retired}")

    # 4. the DEFINITION. The boundary is an INSTANT, so it is comparable with the
    #    instant this judgement was derived at — the one case where the graph
    #    records when the justification went away, which is why it is the only
    #    reason that carries an `effective_at`.
    #        A JUDGEMENT IS JUDGED ON THE READING(S) IT CONSUMED, not on the clock
    #        its claim was written at. The claim carries the reading's own as-of
    #        (``readingAsOf``, written by #11822's writer), and using the mint
    #        instant alone would let a BACK-DATED definition change leave a state
    #        derived from an older reading standing — a real sequence ("the
    #        definition changed on Monday, noticed on Tuesday"), not a corner
    #        case. ⛔ The mint clock is NOT a fallback for a claim that names no
    #        reading instant: it says when the CLAIM was written, never when the
    #        number it judged was taken, and a claim that cannot supply a reading
    #        instant is `undecidable` (see the block inside the boundary branch).
    #
    #    ⛔ THE BOUNDARY IS READ FROM THE INDICATOR DICT `_Nodes` ALREADY FETCHED,
    #    not through `definition_boundary()`. That helper folds "the read failed"
    #    into the same `None` as "no boundary was declared" — which `judge` can
    #    live with (it then serves the readings, and a later pass re-reads), but
    #    an INVALIDATION cannot: a failed read would make a stale claim look
    #    HEALTHY, and silence is the one direction this module must never fail in.
    #    `_Nodes` keeps MISSING and UNREADABLE apart, and `indicator is None` was
    #    already refused above, so a boundary that is absent here really is absent.
    #: Set when the DEFINITION trigger cannot be decided. Reported only if the bar
    #: check below finds nothing — a definite finding outranks an unclear one.
    undecidable_definition: str | None = None
    boundary = (indicator.get(DEFINITION_BOUNDARY_PROP)
                if isinstance(indicator, dict) else None)
    if boundary is not None:
        #        A JUDGEMENT IS JUDGED ON THE READING(S) IT CONSUMED, not on the
        #        clock its claim was written at.
        #
        #        ⛔ THE MINT CLOCK IS NOT A SUBSTITUTE. `evaluatedAt`/`createdAt` say
        #        when the CLAIM was written, never when the number it judged was
        #        taken, so falling back to them is the silence this module must
        #        never produce: a boundary landing between the reading and the mint
        #        reads as "the claim is newer, it stands". MEASURED (review
        #        cycle 6): a claim written before `readingAsOf` existed carries no
        #        reading instant, and the fallback made the retirement half call it
        #        HEALTHY while the derivation half refused to satisfy its window —
        #        the two halves of this same change disagreeing on one graph.
        #
        #        ⛔ AND A ``dwell`` WINDOW CONSUMES MORE THAN THE NEWEST READING. A
        #        flip at ``dwell=2`` rests on BOTH readings it inspected, so the
        #        claim carries the OLDEST of them (``readingWindowFrom``) and THAT
        #        is the instant compared here: a boundary inside the window means
        #        the window is a trend drawn across two definitions (§3 row 9).
        #        MEASURED (cycle 5): comparing only ``readingAsOf`` let such a claim
        #        survive while the goal kept reading ``met``.
        dwell = _declared_dwell(judgement.get("dwell"))
        window_expected = (judgement.get("judgementReason") == _ROW_FLIP
                           and isinstance(dwell, int)
                           and not isinstance(dwell, bool) and dwell > 1)
        derived_at = (judgement.get("readingWindowFrom") if window_expected
                      else judgement.get("readingAsOf"))
        if derived_at is None:
            # ⛔ DEFERRED, NOT RETURNED. "I cannot place this claim against the
            # boundary" is an absence of evidence; a DEFINITE reason further down (a
            # revised bar) is evidence. Returning here would let an unplaceable
            # boundary SHIELD a claim whose bar has visibly moved, so a stale claim
            # would survive a target revision.
            undecidable_definition = (
                f"the definition boundary {boundary!r} cannot be compared with "
                "this judgement: "
                + ("its dwell window cannot be placed (a reading in it names no "
                   "instant, or the claim predates `readingWindowFrom`)"
                   if window_expected else
                   "it records no reading instant (a claim written before "
                   "`readingAsOf` existed)"))
        else:
            # ⛔ THE DECISION IS **STRICT**: a claim derived EXACTLY AT the boundary
            # STANDS. `instant_at_or_after` is `>=`, so at equality BOTH directions
            # are true — a `if boundary_is_later:` test therefore retired a claim
            # the derivation half of this same change ADMITS (the reading filter is
            # `>= boundary`), with a detail string ("before the change") that was
            # false. MEASURED by review: the claim was retracted, the documented
            # `judge_and_record` follow-up re-minted it, and the next sweep retired
            # that one too — a retire/re-derive loop that grows a Point and an
            # operator per cycle.
            #
            # Both directions are still needed, because `instant_at_or_after`
            # answers `False` for ANY pair it cannot order — which is not the same
            # fact as "the judgement predates it".
            derived_is_at_or_after = instant_at_or_after(derived_at, boundary)
            boundary_is_at_or_after = instant_at_or_after(boundary, derived_at)
            if not derived_is_at_or_after and not boundary_is_at_or_after:
                undecidable_definition = (
                    f"the definition boundary {boundary!r} and the judgement's "
                    f"derivation instant {str(derived_at)!r} cannot be ordered "
                    "(one of them names no instant)")
            elif not derived_is_at_or_after:   # strictly before the boundary
                return _verdict(
                    "definition-changed",
                    f"the indicator {indicator_id!r} definition changed at "
                    f"{boundary!r}; this judgement was derived at {derived_at!r}, "
                    "before the change",
                    effective_at=boundary,
                )

    # 5. the BAR. The judgement copied the comparator/threshold/dwell it was
    #    derived under, so a revision is a plain comparison — no history needed.
    #    SKIPPED only when the target could not be read at all; an unreadable
    #    target is already reported through ``undecidable_scope``.
    moved = _drift(judgement, target) if isinstance(target, dict) else None
    if moved:
        return _verdict("target-revised",
                        f"the target {target_id!r} was revised — {moved}")

    # ⛔ NOTHING DEFINITE FIRED, so now the deferred answers are reported —
    # DEFINITION first, because a boundary that cannot be compared is a fact about
    # THIS claim's own history, while an unnamed/unreadable dimension is a fact
    # about the claim's shape (or a transient read). A repair sweep that retries
    # gets the same answer either way; naming the more specific one is what makes
    # the report actionable.
    if undecidable_definition is not None:
        return Verdict(judgement_id=judgement_id, undecidable=undecidable_definition)
    if undecidable_scope is not None:
        return Verdict(judgement_id=judgement_id, undecidable=undecidable_scope)
    return Verdict(judgement_id=judgement_id)


def verdicts(
    sdk: Any,
    *,
    goal_id: str | None = None,
    indicator_id: str | None = None,
    target_id: str | None = None,
    limit: int = 10000,
) -> list[Verdict]:
    """One :class:`Verdict` for each LIVE judgement this scan REACHED.

    ⛔ UP TO ``limit`` (default 10,000), NEWEST FIRST — and this call CANNOT tell
    you whether it reached them all. The graph read is capped
    (:func:`~tortoise.goal_judgement.live_judgements` carries the same bound), so
    a scope holding more live claims than ``limit`` comes back with a list that
    looks complete and is not: pass a ``limit`` you know exceeds the scope, or use
    :func:`invalidate_stale`, whose ``truncated`` key reports exactly that. A
    silent cap is the #11823 defect class this module exists to close, and an
    audit path that hid it would be the same bug one layer up.

    ⛔ An UNSCOPED call narrows no dimension, so it sweeps the whole graph rather
    than one chain. That is a real
    repair sweep rather than a mistake — a graph can hold judgements its goals no
    longer reach — but it is also the call that can retire the most, so
    :func:`invalidate_stale` offers ``dry_run`` for exactly this case.
    """
    claims = live_judgements(sdk, goal_id=goal_id, indicator_id=indicator_id,
                             target_id=target_id, limit=limit)
    reader = _Nodes(sdk)
    return [invalidation_for(sdk, claim, nodes=reader) for claim in claims]


def _reconcile_or_report(sdk: Any, goal_id: str | None) -> dict:
    """Reconcile a goal's cached word, REPORTING a failure instead of raising.

    Every ``alreadyRetired`` answer owes the goal's ``goalState`` cache a
    reconcile (#12336): the retirement is a no-op there, but the WORD a goal
    displays can still name a claim that vanished (#12315's arm) or was retired by
    another route. No CLAIM-side pass repairs it once the goal holds no other live
    claim: :func:`invalidate_stale` scans LIVE claims, so a goal whose last claim is
    gone is never a finding again, while a stale finding on ANOTHER of the goal's
    claims DOES reconcile the word on its way past (step 4). The repair therefore
    starts from the GOAL: :func:`reconcile_goal_states` sweeps goals and routes each
    stale word through the public, idempotent :func:`reconcile_goal_state_cache` —
    which a caller can also call directly for one goal. That door REPORTS what it
    can see (an unreadable or absent goal) as a dict, but it wraps only its own
    ``get_entity``: ``latest_judgement`` and the ``update_entity`` writes after it
    propagate — which is exactly why every arm of :func:`invalidate` calls it
    through :func:`_reconcile_or_report` instead of calling it bare (the goal sweep
    calls it bare on purpose: it needs the door's own ``checked``/``gone``
    discrimination to tell a repair from a reconcile that did not happen).
    Measured before either existed: ``goalState`` stayed ``met`` after the claim was
    deleted, through both the claim sweep and this door.

    Reported, never raised, for the same reason the success arm reports its
    reconcile failure: the retirement outcome is already the idempotent one, and a
    cache that could not follow it is a failure of THIS sweep (``counts.failed``,
    ``counts.gone``), not a reason to discard the sweep's other results. A falsy
    ``goal_id`` is not a failure — ``reconcile_goal_state_cache`` says so itself.

    ⛔ THE CALLER MUST NAME THE GOAL, and every arm that has read a claim (or its
    re-read) sources the id from THAT — the already-terminal, vanish-before-
    retirement and success arms from ``claim.get("goalId")``; and of the TWO
    post-exception arms, the one whose re-read came back ``MISSING`` ALSO comes
    from ``claim.get("goalId")`` (``after`` is the sentinel there and has no
    ``.get``), while the one whose re-read is a dict comes from
    ``after.get("goalId")`` — using the caller's id only for a path that never
    held a claim, or one that names none. The claim wins because its ``goalId``
    says whose displayed word names this claim, which is the state being
    repaired; a caller's id that diverges names a goal that is not the one
    showing the stale word. A skipped check is invisible in the counters — it is
    neither ``failed`` nor ``gone`` — so passing a goal id that is falsy for a
    reason the claim could have supplied is a reconcile that silently does not
    happen over the exact shape this helper exists for (#12336).
    ⚠️ ``.get`` rather than ``[]``: an arm written with the subscript would
    RAISE on a claim that lacks the prop, turning a reconcilable skip into a
    ``failed`` the sweep books with ``found: None``.

    ⚠️ It is deliberately the SAME reconcile the retirement path uses (step 4),
    wrapped once, so there is one set of predicates behind
    ``counts.failed``/``gone`` however the finding reached the door.
    """
    try:
        return reconcile_goal_state_cache(sdk, goal_id)
    except Exception as exc:
        return {"checked": False, "error": f"{type(exc).__name__}: {exc}"}


def invalidate(
    sdk: Any,
    invalidation: Invalidation,
    *,
    at: str | None = None,
) -> dict:
    """Retire ONE derived state — the single retire door of this module.

    Steps, in order:

    1. read the claim. An ABSENT claim is reported, not raised: the caller's scope
       may be stale, and a retirement needs no apology for a claim that is
       already gone.
    2. refuse to re-retire. A claim that is already terminal is reported as
       ``alreadyRetired`` — the shared ``live.TERMINAL_EXCLUDED_STATUSES``
       vocabulary plus the legacy ``outdated`` flag, exactly the predicate the
       read paths use, so "already retired" here means the same thing it means
       everywhere else. An ABSENT claim is reported the same way: it cannot be
       stale, so there is nothing to retire because it is already gone (#12315).
       ⛔ EVERY ``alreadyRetired`` answer still owes the goal's cache its
       reconcile (step 4), including this one: the word a goal displays can name
       a claim that vanished or was retired elsewhere (#12336). ANOTHER of that
       goal's claims going stale later DOES repair it automatically — that
       finding's own step-4 reconcile re-derives the word from whatever still
       stands — but a goal whose LAST claim is gone is never a finding again, so
       no claim-side pass can reach that shape: the repair starts from the GOAL,
       through :func:`reconcile_goal_states` (the goal sweep, #12336) or by calling
       the public, idempotent :func:`reconcile_goal_state_cache` for one goal (a
       later ``judge_and_record`` THAT REACHES A DECIDED STATE also rewrites the
       word — but it mints a new claim, so it is not a repair of this one, and an
       ``unknown`` judgement writes nothing at all). ``found`` says which shape it was —
       ``False`` when there is
       NO CLAIM NOW (it was absent, or it was read at the top and then vanished
       before ``retract_point`` landed — in that second shape a claim WAS read,
       and its ``goalId`` is still what the reconcile uses), and ``True`` when a
       claim was read and is already terminal.
    3. ``retract_point`` — journal-first ORDER, so a rebuild replays the retirement
       instead of resurrecting a claim the live graph retired. ⚠️ ORDER is what
       the door guarantees and CONFIRMATION is not: its own docstring records
       that a failed append still retracts the cache node and reports success
       (#9124 part 2, open), and that residual is inherited here — ``invalidate``
       reports ``invalidated: True`` from the door's return and cannot observe a
       lost ``PointRetracted``. Named rather than papered over; confirming the
       append belongs to #9124.
    4. reconcile the goal's ``goalState`` cache — gated on the WORD in the cache
       (:func:`reconcile_goal_state_cache`), never on the reason: a word this
       engine wrote is reconciled or cleared, anything else is preserved. A
       failure here is REPORTED, not raised: the retirement is already terminal
       and durable, so aborting would tell a caller nothing landed when the
       important half did — and it would take the rest of a sweep's results with
       it.

    ⛔ There is no fourth WRITE. The reason this state was retired is returned to
    the caller and is recomputable from the graph by :func:`invalidation_for`;
    stamping it onto the claim is deliberately NOT done here, and the block below
    :data:`STALE_REASONS` records the measurement that decided it (a live-only
    prop makes ``check-consistency`` red a FAITHFUL graph forever).

    ``at`` is the claim's window end. Default: ``invalidation.effective_at`` when
    the graph recorded the instant (the definition boundary), else the call's own
    clock — an undated retirement would leave the window open forever, and a
    fabricated past instant would claim knowledge nobody has.
    """
    judgement_id = invalidation.judgement_id
    claim = _read_claim(sdk, judgement_id)
    if claim is MISSING:
        # ⛔ AN ABSENT CLAIM IS `alreadyRetired`, NOT A FIFTH OUTCOME (#12315).
        # A claim that does not exist cannot be stale, so the idempotent reading
        # applies. Reporting `alreadyRetired: False` here left the finding in NO
        # counts bucket at all (`retired`/`alreadyRetired`/`failed`/`gone` all
        # zero), so a sweep that met a claim deleted between the scan and the
        # retirement reported `stale: 1` with every counter at 0 — a summary a
        # consumer totalling the buckets cannot reconcile, which is the same rule
        # the `failed` and `gone` buckets exist to keep.
        #
        # ⛔ AND THE GOAL'S CACHE IS STILL OWED ITS RECONCILE (#12336). The
        # retirement did not happen, but the WORD the goal displays may still name
        # this claim — the vanish-mid-sweep race is exactly the shape where it
        # does, because the claim WAS live when the scan read it. No CLAIM-side
        # pass repairs it later ONCE THE GOAL HOLDS NO OTHER LIVE CLAIM; a stale
        # finding on another of its claims reconciles the word too, and the
        # GOAL-side sweep `reconcile_goal_states` is what closes the last-claim
        # shape. `invalidate_stale` scans LIVE claims, so a goal whose last claim
        # is gone is never a finding again (measured: `goalState` stayed
        # `met` after the claim was deleted, through both the sweep and this
        # door). So the idempotent reading is reported AND the dependent state is
        # reconciled — otherwise `alreadyRetired: True` would assert a clean no-op
        # over a goal whose displayed word nothing backs.
        #
        # ⚠️ The two ALREADY-TERMINAL arms below owe the same reconcile, for the
        # same reason: a claim retired OUT OF BAND (a direct status write, a
        # purge) also leaves the goal's word naming it (#12336). ALL FOUR
        # already-retired arms — the two already-terminal ones, the absent one,
        # and the second vanish window below — go through `_reconcile_or_report`,
        # so an absent `cache` key can never be read as "clean".
        #
        # ⛔ THIS ARM IS THE ONE WITH NO CLAIM, SO IT HAS ONLY THE CALLER'S ID.
        # Every other arm sources the goal from the claim — `_reconcile_or_report`'s
        # docstring states that rule and the arm list it applies to. A claim-sourced
        # id is UNREACHABLE here BY CONSTRUCTION, because `_read_claim` folded to
        # `MISSING`. So `invalidation.goal_id` is all there is, and a caller that
        # omits it reconciles nothing — a supported shape, pinned by
        # `test_retiring_a_missing_claim_reports_it_rather_than_raising`, which
        # expects `cache["checked"] is False` on exactly this arm.
        # That is correct for THIS arm rather than a defect: there is no claim
        # whose `goalId` could have named the goal instead.
        # ⚠️ The reconcile is still ATTEMPTED, so the record still says what it
        # did — `cache` carries `checked: False` WITH the guard's own reason
        # (`no goalId was supplied to the reconcile`) instead of the key being
        # absent, which is what keeps an absent `cache` readable as "no reconcile
        # was attempted" on every other shape.
        # ⛔ AND THE RECORD NAMES THE GOAL IT RECONCILED, so the repair route the
        # `reconcile_goal_state_cache` docstring documents ("calling this again
        # with the goal's id") is walkable from the record alone (#12315 review cycle
        # 16): a DIRECT `invalidate()` caller has no `report["stale"]` to join
        # against, and on this arm the claim is gone, so the id cannot be re-read
        # from the graph either.
        return {"invalidated": False, "judgementId": judgement_id,
                "alreadyRetired": True, "status": None, "found": False,
                "reason": invalidation.reason,
                "goalId": invalidation.goal_id,
                "cache": _reconcile_or_report(sdk, invalidation.goal_id),
                "detail": "no such judgement — nothing to retire"}
    if claim is None:
        raise RuntimeError(
            f"could not read judgement {judgement_id!r}; refusing to retire a "
            "claim whose state is unknown"
        )
    status = claim.get("status")
    if (isinstance(status, str) and status in TERMINAL_EXCLUDED_STATUSES) or \
            bool(claim.get("outdated")):
        terminal_goal_id = claim.get("goalId") or invalidation.goal_id
        return {"invalidated": False, "judgementId": judgement_id,
                "alreadyRetired": True, "status": status, "found": True,
                "reason": invalidation.reason,
                "goalId": terminal_goal_id,
                "cache": _reconcile_or_report(sdk, terminal_goal_id),
                "detail": f"already terminal ({status or 'outdated'})"}

    stamp = at or invalidation.effective_at or _now()
    try:
        sdk._retract_point(judgement_id, valid_to=stamp)
    except Exception as exc:
        # ⛔ READ THE GRAPH, NOT THE EXCEPTION CLASS (#11953's lesson). A
        # concurrent sweep can retire this claim between the read above and this
        # call; the ValueError that arrives is then indistinguishable from a
        # genuine refusal by its TYPE. "Already terminal now" is the idempotent
        # outcome; anything else keeps its original trace.
        after = _read_claim(sdk, judgement_id)
        if after is MISSING:
            # ⛔ THE SECOND VANISH WINDOW, and it is the SAME fact as the MISSING
            # arm above (#12315 review, P1). A claim deleted between the read at
            # the top of this function and `retract_point` makes the retraction
            # refuse (`sdk.py` raises `ValueError` for a missing point), so this
            # re-read is the ONE place the race is visible. Collapsing it to
            # `None` reported a benign no-op as `failed` AND skipped the goal's
            # reconcile — the #12336 residual every other already-retired arm
            # closes. An absent claim cannot be stale, so it takes the same
            # idempotent reading and the same reconcile: an absent outcome is
            # never a failure. THIS arm HAS read a claim — the one at the top of
            # this function, whose dict is still in scope even though the node it
            # described is gone — so it names the goal from it rather than
            # falling back to a caller id the sweep may not have supplied: the
            # vanished claim's goal is exactly the one whose word may still name
            # it (#12336).
            vanished_goal_id = claim.get("goalId") or invalidation.goal_id
            return {"invalidated": False, "judgementId": judgement_id,
                    "alreadyRetired": True, "status": None, "found": False,
                    "reason": invalidation.reason,
                    "goalId": vanished_goal_id,
                    "cache": _reconcile_or_report(sdk, vanished_goal_id),
                    "detail": "the judgement vanished before the retirement "
                              "landed — nothing to retire"}
        after_status = after.get("status") if isinstance(after, dict) else None
        after_flag = bool(after.get("outdated")) if isinstance(after, dict) else False
        if (isinstance(after_status, str)
                and after_status in TERMINAL_EXCLUDED_STATUSES) or after_flag:
            after_goal_id = after.get("goalId") or invalidation.goal_id
            return {"invalidated": False, "judgementId": judgement_id,
                    "alreadyRetired": True, "status": after_status,
                    "found": True,
                    "reason": invalidation.reason,
                    "goalId": after_goal_id,
                    "cache": _reconcile_or_report(sdk, after_goal_id),
                    "detail": f"already terminal ({after_status or 'outdated'})"}
        raise exc

    # The claim IS retired at this point, so a cache failure must not be swallowed
    # INTO silence nor allowed to mask the retirement: `_reconcile_or_report`
    # reports it, and the caller's repair route is to call the public, idempotent
    # `reconcile_goal_state_cache` again with the goal's id.
    #
    # ⛔ AND THIS ARM — the ONLY one that actually retires — owes the reconcile the
    # same claim-sourced goal id as the terminal arms (#12315 review cycle 12). It
    # was the last arm still reading `invalidation.goal_id` alone, and here the
    # skip is PERMANENT: the claim is terminal by the time a caller could notice,
    # so `invalidate_stale` never scans it again, and the skipped check moves
    # neither `counts.failed` nor `counts.gone` — a sweep reads clean over a goal
    # still displaying a word for the claim this very call retracted.
    resolved_goal_id = claim.get("goalId") or invalidation.goal_id
    cache_report = _reconcile_or_report(sdk, resolved_goal_id)

    result: dict[str, Any] = {
        "invalidated": True,
        "judgementId": judgement_id,
        "found": True,
        "reason": invalidation.reason,
        "detail": invalidation.detail,
        "validTo": stamp,
        "state": invalidation.state,
        "goalId": resolved_goal_id,
        "indicatorId": invalidation.indicator_id,
        "targetId": invalidation.target_id,
        "cache": cache_report,
    }
    return result


def _retired_by_status(goal: dict) -> bool:
    """Is this STORED goal retired on its ``status`` axis?

    #13065 review finding 1. The type-first test is the same one the write
    guard applies (``_is_lifecycle_word``): a membership test over a raw value
    raises ``TypeError`` on an unhashable one, and a repair route that raises is
    not a repair route — so a NON-``str`` status is read as the empty word, which
    is what the pre-#14796 spelling answered too (its ``issubclass`` guard
    short-circuited the membership test).

    ⛔ AND THE POSITION AXIS (#14796). The question is "is this goal retired?",
    not "does its lifecycle word say so" — design §6's rule has two sources and
    either one alone is an ending. Answered from the word alone, a goal closed by
    ``isClosed`` (or parked in a stage whose slot is ``terminal``) still had its
    ``goalState`` cache repaired as live, i.e. this function reported LIVE for a
    goal the graph records as ended. The dict comes from ``get_entity``, which is
    ``properties(n)``, so both markers are already in hand — the caller's
    hand-built dict (:func:`reconcile_goal_states`) now selects them too.
    """
    status = goal.get("status")
    word = str.__str__(status) if issubclass(type(status), str) else ""
    return is_terminal_status(word, bool(goal.get("outdated")),
                              is_closed=goal.get("isClosed"),
                              stage_slot=goal.get("pipelineSlot"))


def reconcile_goal_state_cache(sdk: Any, goal_id: str | None) -> dict:
    """Point a goal's ``goalState`` cache at what still stands, or clear it.

    ``goalState`` is a CACHE of the newest live judgement (#11822's rule), so once
    a judgement is retired the cache must follow — otherwise the issue's own
    headline survives the fix: *"a goal can sit at ``met`` after the threshold
    moved"*, because the word is what a reader sees.

    ⛔ THE GATE IS ON THE WORD IN THE CACHE, NOT ON WHY THE JUDGEMENT WENT — and
    getting that wrong fails in BOTH directions, which is why it is stated as a
    rule rather than a special case. :data:`DERIVED_GOAL_STATES` names the only
    two words :func:`goal_judgement.record_judgement` can write. Everything else
    on a goal (``active``, ``blocked``, ``superseded``,
    ``abandoned``) was put there by a human or by the create door, so it must be
    LEFT ALONE: clearing it would erase a decision nobody measured, and rewriting
    it would be worse still. Two failures the reason-keyed version had, both
    MEASURED by review:

    * a goal retired by its ``status`` (``archived``) whose cache said ``met``
      kept ``met`` forever, because the reason was ``goal-retired`` and that arm
      reconciled nothing — the issue's headline surviving one of its own three
      inputs, with no CLAIM-side pass revisiting that goal once its LAST live claim
      is gone (the archived sweep retires them together, and while a live claim does
      remain, its own stale finding reconciles the word — so the shape that could
      recur here is the last-claim one); that shape is what
      :func:`reconcile_goal_states` sweeps for, and this function is the per-goal
      door it routes through.
    * a ``blocked`` goal lost the word when a ``target-revised`` retirement
      cleared the cache under it.

    So the rule is: a cache holding a word this engine wrote (or holding nothing)
    is reconciled — to the newest LIVE judgement's state, or CLEARED when nothing
    live remains, because 'no live judgement' is precisely the state the cache has
    no word for (#11822's :data:`goal_judgement.GOAL_STATE_CACHE` maps ``unknown``
    to no write for the same reason). A cache holding any OTHER word is preserved
    and reported.

    Idempotent and re-runnable: a caller can repair a cache by calling this again
    with the goal's id, which is the recovery route when a transient write failure
    left the word stale (``invalidate`` reports that rather than raising).

    ⛔ A GOAL THAT NO LONGER EXISTS IS REPORTED, NEVER REPORTED CLEARED. "The goal
    node is gone" and "the goal holds no cached word" are different facts, and
    folding them (``get_entity(...) or {}``) made this function answer
    ``{"checked": True, "cleared": True}`` for a deleted node — a write that lands
    nowhere, because ``update_entity`` on a missing id is a silent no-op. MEASURED
    by review: a sweep over a deleted goal reported ``cleared: True``, and the
    documented repair route reported it again, forever. The absent case returns
    ``checked: False`` with ``gone: True``, which ``invalidate_stale`` surfaces as
    ``counts.gone`` — a sweep may not read clean while a reconcile did not happen.

    ⚠️ AND ``gone`` IS NOT PROOF OF ABSENCE. It means "``sdk.get_entity`` could not
    resolve this id", which an UNADDRESSABLE node produces exactly as a deleted one
    does: this function resolves only the canonical labels, each by its OWN primary
    identity prop (``Event`` is keyed by ``eventId``), so a ``:Widget``, an
    unlabelled node, or a ``:Event {id:…}`` carrying no ``eventId`` all come back
    the same as a node that is really gone. This function cannot tell those apart
    and does not try — that is the caller's job, and a caller that needs proof of a
    deletion must OBSERVE the graph (:data:`_GONE_PROBE` /
    :data:`GONE_UNPROVEN`, #12336/#12457) rather than read this flag as one.
    ⛔ ``invalidate_stale``'s ``counts.gone`` still derives straight from this
    answer, un-probed — #12534.
    """
    if not goal_id:
        # ⛔ NOT "the claim names no goal" — this function cannot know that: it
        # was handed nothing. Every arm that reads a claim sources the id from it
        # (the claim-first rule AND its arm list are stated in
        # `_reconcile_or_report`'s docstring, which is the single place to keep
        # them true — a fifth arm must update that docstring, not this comment),
        # so a call that lands here means no caller supplied one — and the message
        # says exactly that rather than asserting a fact about a claim it never
        # read.
        return {"checked": False,
                "reason": "no goalId was supplied to the reconcile"}
    try:
        # ⛔ `cache_only=True`, not the plain call: this reconcile must read the
        # CACHE's answer, and since #13093 the public method honours
        # `TORTOISE_RECORD_SERVE` and can answer from the record or with a
        # truthy `{"residency": "not-hot"}` marker.
        goal = sdk.get_entity(goal_id, cache_only=True)
    except Exception as exc:
        return {"checked": False,
                "error": f"{type(exc).__name__}: {exc}"}
    if not goal:
        # ⛔ NOT the same fact as "the goal holds no derived word": there is no
        # node to point at anything, so nothing was reconciled. Reported as
        # `gone` so a sweep cannot read clean on a retirement it could not follow.
        # ⛔ AND A FALSY READ IS *NOT* PROOF OF ABSENCE. `get_entity` answers `{}`
        # in two different worlds (never `None`): an id with NO node, and an id
        # this surface cannot ADDRESS — a non-canonical label, an unlabelled
        # node, or an `:Event` carrying no `eventId` (#12336). So the caller must
        # OBSERVE the graph (`_GONE_PROBE`) before claiming a deletion; reading
        # this flag as one is the false "the goal no longer exists" which the
        # sweep's `unaddressable` arm exists to stop.
        return {"checked": False, "gone": True,
                "reason": f"the goal {goal_id!r} no longer exists — its cache "
                          "cannot be reconciled"}
    current = goal.get("goalState")
    if current is not None and current not in DERIVED_GOAL_STATES:
        return {"checked": True, "goalState": current, "preserved": True,
                "from": None, "cleared": False}
    if _retired_by_status(goal):
        # ⛔ #13065 review finding 1: this reconcile is the PUBLIC, idempotent,
        # documented repair route, so it must never raise — and a goal retired on
        # its `status` keeps NO derived word (the retirement arm above asserts
        # exactly that: `goalState` → ``None``). Writing the live word back onto
        # a status-retired goal is the very pair the write boundary now refuses,
        # so before this arm the repair RAISED and a legacy row could never be
        # reconciled. The rule the module already settled is applied here: CLEAR
        # the derived word, never restamp it on a retired goal.
        if current is None:
            return {"checked": True, "goalState": None, "from": None,
                    "cleared": False,
                    "reason": "goal retired by status — no derived word to clear"}
        sdk.update_knowledge(goal_id, goalState=None)
        return {"checked": True, "goalState": None, "from": None,
                "cleared": True,
                "reason": "goal retired by status — the derived word is cleared, "
                          "never restamped"}
    remaining = latest_judgement(sdk, goal_id=goal_id)
    if remaining:
        state = remaining.get("judgementState")
        cached = GOAL_STATE_CACHE.get(state) if state else None
        sdk.update_knowledge(goal_id, goalState=cached)
        return {"checked": True, "goalState": cached,
                "from": remaining.get("id"), "cleared": cached is None}
    sdk.update_knowledge(goal_id, goalState=None)
    return {"checked": True, "goalState": None, "from": None, "cleared": True}


#: Candidates are selected by the PROP, never by the node's kind: this module's
#: gate is the WORD a cache holds (:data:`DERIVED_GOAL_STATES`), so a node holding
#: a word ``record_judgement`` can write IS a cache of a judgement — whatever its
#: ``kind``/``objectKind`` says, including nothing. Selecting by kind would let a
#: goal whose kind is absent or mislabelled keep a stale word forever, which is
#: the read-side twin of the bug being repaired.
#:
#: ⛔ ``NOT n:Point`` — AN EXCLUSION BY THE ONE PROPERTY THAT MATTERS, NOT A
#: WHITELIST OF LABELS. A legacy goal ``:Point`` can hold a derived word (the prop
#: is declared for the point write path, #7856, ``projection/entities.py``) and its
#: repair cannot be durable: ``sdk.update_entity``'s generic POINT branch journals
#: only the annotator dims and ``mentions`` (its own SCOPE note, ``tortoise/sdk.py``
#: — *"Every other prop this generic surface writes live is still unfolded on
#: replay"*), so a ``goalState`` clear there is live-only. MEASURED on this lane,
#: one goal of each label (private test lane, ``check_consistency`` +
#: ``rebuild_all``):
#:
#:     [OBJECT] before_ok=True  report cleared=True  live=None
#:              after_ok=True   divergence=None      rebuilt=None
#:     [POINT]  before_ok=True  report cleared=True  live=None
#:              after_ok=False  divergence='unrecorded-mutation'  rebuilt='met'
#:
#: i.e. on a Point the sweep would (a) red the journal/projection parity with a
#: diagnostic that blames a rogue writer it is itself, and (b) be undone wholesale
#: by the next rebuild — reporting `cleared` on every pass of a repair-then-rebuild
#: loop. That is the same live-only-prop hazard this module already refuses
#: elsewhere (the block below :data:`STALE_REASONS`), so a node carrying that write
#: branch is not repaired here until the point prop write is journalled (the #4094
#: class, its own lane).
#:
#: ⛔ AND THE EXCLUSION IS BY THAT LABEL ALONE — everything else that can hold the
#: word is INCLUDED, because a whitelist of labels is the shape this module calls
#: out as an invisible missing case: a ``:Subject`` goal (the entity door routes a
#: ``subject`` kind there) legitimately takes an engine-written ``goalState`` —
#: MEASURED: ``create_subject`` + ``update_entity(goalState='met')`` survives a
#: ``rebuild_all``, so it is a repairable, durable candidate — and a
#: ``MATCH (n:Object)`` sweep reported ``scanned: 0`` over it, a clean summary over
#: a stale word. The excluded population is COUNTED instead
#: (:data:`_GOAL_STATE_UNDURABLE`), so a sweep over a graph that holds only
#: unrepairable words is distinguishable from a sweep over an empty graph.
#:
#: ``LIMIT`` is asked for ``limit + 1`` rows so the caller can tell a scan that
#: exactly filled its bound from one that OVERFLOWED it. That is NOT the same
#: predicate :func:`invalidate_stale` answers with ``truncated`` — that one reads
#: ``len(found) >= limit``, so a scan that exactly filled its bound reports
#: ``truncated: True`` there and ``False`` here. This side is the deliberate one
#: (a full scan is not a truncated one); the divergence is named so nobody
#: "harmonises" the two into the lossy form. ONE query also means a node can only
#: be enumerated once: the repo's `DEDUPE CONTRACT` (``live.py``) exists because an
#: id-keyed read can be issued PER LABEL, and a ``:Point:Object`` node returned by
#: two scans is counted, reported and repaired twice.
_GOAL_STATE_CANDIDATES = (
    "MATCH (n) WHERE NOT n:Point AND toStringOrNull(n.goalState) IN $words "
    # #14796: the POSITION columns ride this scan so the sweep asks the goal's
    # ``status`` axis the SAME question the door does (`_retired_by_status`),
    # from the same row — no second read of a node already in hand. Without them
    # a goal closed by `isClosed` (or in a `terminal` slot) short-circuited as
    # `consistent` while the door cleared its word.
    "RETURN n.id AS id, n.goalState AS word, n.status AS status, "
    "n.outdated AS outdated, coalesce(n.isClosed, false) AS is_closed, "
    "n.pipelineSlot AS pipeline_slot "
    "ORDER BY n.id LIMIT $lim"
)

#: Asked of the graph when the door answers ``gone`` — see :data:`GONE_UNPROVEN`.
_GONE_PROBE = "MATCH (n) WHERE n.id = $id RETURN n.id LIMIT 1"

#: Why a ``gone`` answer from the door is not, on its own, proof of a deletion.
#:
#: :func:`reconcile_goal_state_cache` decides ``gone`` by ``sdk.get_entity``, which
#: resolves only the CANONICAL labels and resolves each by its OWN primary identity
#: prop (``projection._CANONICAL_ENTITY_ID_PROPS``: ``Event`` is keyed by
#: ``eventId``). This scan is an EXCLUSION (``WHERE NOT n:Point``) that names its
#: candidates by ``n.id`` alone. The two predicates are not the same, so the door's
#: "I could not resolve this id" and "this node is gone" collapse into ONE answer:
#: a node it cannot address is indistinguishable there from a node that does not
#: exist.
#:
#: MEASURED (#12412 review cycle 5; #12457 review cycle 2): ``:Widget
#: {id:'w-1', goalState:'met'}``, an unlabelled ``{id:'nolabel-1', goalState:'met'}``
#: and a ``:Event {id:'e-1', goalState:'met'}`` (id present, ``eventId`` absent) each
#: came back ``action: 'gone'`` with a ``reason`` naming that node's OWN id — the
#: door's exact wording is ``the goal '<id>' no longer exists — its cache cannot be
#: reconciled`` (``reconcile_goal_state_cache``'s absent arm; quoted in full here
#: because a quotation that is not a substring of the source is this PR's defect
#: class) — while ``MATCH (n {id:'w-1'}) RETURN n.goalState`` still answered
#: ``met``. The payload asserted a DELETION that never happened — the same false
#: PASS the rest of this module exists to prevent, in its most literal form.
#:
#: ⛔ SO THE GRAPH IS ASKED, one id-wide read, ONLY on the already-rare ``gone`` arm.
#: A node that is still there is UNADDRESSABLE — counted with the no-``id`` shape —
#: and ``gone`` then means what the GRAPH says: no node carries this id. ⚠️ That is
#: NOT what the door's own un-probed ``gone`` means ("could not resolve this id"),
#: which is the whole reason the probe exists — so the sweep's ``gone`` and
#: ``invalidate_stale``'s ``counts.gone`` are the same bucket NAME and different
#: predicates (#12534). This is deliberately an
#: OBSERVATION rather than a second spelling of the door's label/identity table:
#: restating that table here is how the two would drift apart again, and a
#: label-membership filter over-excludes (it would sweep every ``:Event`` into
#: ``unaddressable``, including the ones that carry their real ``eventId`` and ARE
#: repairable — measured on #12457's review).
#:
#: ⚠️ THE COST, stated rather than implied by "one read": the probe carries no
#: label, so a MISS takes an All-Node scan — ``LIMIT 1`` bounds the ROWS RETURNED,
#: not the scan. It runs only where the sweep was already about to write a
#: falsehood, and the label-less candidate scan immediately before it is the same
#: order of work, so a handful of gone goals is not a cost change. A graph carrying
#: MANY genuinely-deleted goals makes it O(N) per goal, and ⛔ THERE IS NO INDEX
#: ESCAPE HATCH: FalkorDB indexes are label-scoped (the `sdk.py` rule below says so),
#: so no index — not even "an ``id`` index over all labels", which does not exist —
#: can serve an unlabelled pattern. The knobs are the caller's ``limit`` and how
#: often the sweep runs, not a weaker probe.
#:
#: ⛔ THIS IS A DELIBERATE DEPARTURE, and it is named here because the shape is
#: forbidden elsewhere in this codebase: `sdk.py` carries the rule twice, verbatim
#: as "⛔ LABEL-SCOPED probes, never `MATCH (n) WHERE n.id = $id AND …`" (its
#: entity-resolution path and its `_update_entity` write path), because FalkorDB
#: indexes are label-scoped and an unlabelled pattern can use no label's ``id``
#: index. This probe breaks that rule on purpose, for the one question a labelled
#: pattern cannot ask: presence on ANY label — which is exactly what makes a node
#: unaddressable to the door. ⛔ An earlier version of this comment cited "the note
#: at projection/__init__.py", which says nothing of the kind (#12457 review, cycle
#: 5, verified: that module's index notes are about an un-indexed PROP inside a
#: LABELLED branch); the rule it overrides is the `sdk.py` one above, so an auditor
#: can tell a measured trade-off from an accident.
#:
#: ⚠️ WHAT THE PROBE ESTABLISHES, stated here rather than inside the payload string:
#: it is id-WIDE (``MATCH (n) WHERE n.id = $id``), so it proves that A node with
#: this id exists — not, strictly, that the GOAL node does. That asymmetry is kept
#: deliberately: a same-id stranger outliving a real deletion can only make the
#: sweep under-report a ``gone``, never assert one. ⛔ ``GONE_UNPROVEN`` below is
#: CONSUMER-FACING (it is assigned verbatim to ``record["reason"]``), so it is plain
#: prose with no Sphinx roles and no emoji — the rationale lives in this comment,
#: the way ``NOT_DURABLE_REASON``'s does.
GONE_UNPROVEN = (
    "a node carrying this goal id is still in the graph, but the entity surface "
    "cannot resolve it by that id, so its cache was NOT reconciled and it is "
    "counted rather than reported gone"
)


#: The population the sweep DECLINES, counted (never repaired) so its summary
#: cannot read clean over words it could not durably repair: a node carrying the
#: unwrapped POINT write branch whose cached word is derived. Count-only: one
#: integer, no per-node record, because there is nothing a caller could do with
#: one beyond knowing the sweep did not cover it — the prerequisite is the
#: journalled point write, not a caller-side action.
_GOAL_STATE_UNDURABLE = (
    "MATCH (n:Point) WHERE toStringOrNull(n.goalState) IN $words "
    "RETURN count(n)"
)

#: What ``counts.notDurable`` means, carried in the payload rather than only in
#: prose: a number a consumer cannot interpret is a number it will ignore, and
#: ignoring this one is exactly the false PASS the counter exists to prevent.
NOT_DURABLE_REASON = (
    "a goal on a legacy :Point holds a derived goalState and is NOT repaired: "
    "the generic point write branch is unjournalled for goalState, so the "
    "repair would be reverted by the next rebuild (needs a replayable record, "
    "the #4094 class)"
)


def reconcile_goal_states(
    sdk: Any,
    *,
    dry_run: bool = False,
    limit: int = 10000,
) -> dict:
    """Repair every goal whose CACHED WORD does not stand — the GOAL-side sweep (#12336).

    ⛔ WHY A SWEEP OVER GOALS AND NOT OVER CLAIMS. ``invalidate_stale``
    enumerates LIVE claims, so a claim that stops being live by any route that
    does not go through :func:`invalidate` — a hard delete (a purge, a concurrent
    cleanup), or a retirement written out of band — takes its goal out of every
    later scan. The cached word then names a claim nothing backs, and NO later
    pass revisits the goal: :func:`reconcile_goal_state_cache`'s own docstring
    records the same shape for the goal-retired arm ("with no CLAIM-side pass
    revisiting that goal once its LAST live claim is gone").
    Repairing the `alreadyRetired` arm inside the door closes the BUCKET, not
    this: nobody calls the door on a route it never sees. So the enumeration has
    to start from the GOAL — the surface that displays the word — and this is
    that sweep.

    Two shapes are repaired, and they are the same predicate seen twice:

    * **unsupported** — the goal holds a derived word and nothing live backs it
      (route A: the claim was deleted; route B: it was retired out of band), so
      the cache is CLEARED, because 'no live judgement' is precisely the state
      the cache has no word for (:data:`goal_judgement.GOAL_STATE_CACHE` maps
      ``unknown`` to no write for the same reason);
    * **lagging** — the goal holds a derived word while the newest LIVE
      judgement maps to a different one, so the cache is REWRITTEN to the live
      word. This is a real, documented shape rather than a hypothetical: a flip
      whose cache write was refused leaves the PREVIOUS word under a live claim
      (``goal_judgement._cache_then_arrow`` names that arm), and its self-healing
      pass only runs if something re-derives the goal — which nothing does while
      #7860's D13 ("what triggers the loop?") is unruled.

    Both go through the public, idempotent :func:`reconcile_goal_state_cache`, so
    the repair routes through ONE write door and inherits its gates; it adds no
    new vocabulary, and it writes nothing itself. ⚠️ The ``consistent``
    short-circuit BELOW does re-spell the door's mapping
    (:data:`goal_judgement.GOAL_STATE_CACHE`) to avoid a door call per already-
    correct goal — it models none of the door's ``preserved`` gate, which is why
    that branch can only ever REPORT ``consistent`` and never write, and why its
    record's ``to`` is the SCAN-time word rather than a re-read (a word written in
    between is reported as matching a value the graph no longer holds; nothing is
    cleared or rewritten there, so it is a stale report, not a false PASS). A
    change to the door's step-4 gate has to be reflected in that mapping; the two
    are not mechanically linked.

    ⛔ IT IS NOT WIRED INTO ANYTHING, deliberately: it is the repairing caller's
    call today and the trigger's call once D13 rules one — the same posture as
    :func:`invalidate_stale`, and the same reason `mark_definition_change` fires
    on nothing.

    ⛔ WHAT IT DOES NOT REPAIR, stated here rather than discovered by a reader who
    trusted a wider promise (each is a named residual, not a silent gap):

    * **a legacy goal ``:Point``** — a derived word there can be a candidate and is
      NOT enumerated, because its repair cannot be durable: the generic POINT
      write branch journals only the annotator dims and ``mentions``, so a
      ``goalState`` clear there is live-only, reds the journal/projection parity
      and is reverted by the next rebuild. The measurement and the reason are on
      :data:`_GOAL_STATE_CANDIDATES`; the prerequisite is a replayable
      ``goalState`` record for the point path (#4094's class). ⛔ **It is COUNTED,
      not silently skipped** — :data:`_GOAL_STATE_UNDURABLE` returns how many such
      nodes hold a derived word, reported as ``counts.notDurable`` with
      :data:`NOT_DURABLE_REASON` beside it, so a sweep over a graph whose only
      stale words are unrepairable is distinguishable from a sweep over an empty
      graph. That distinction is the whole rule `counts.failed` exists to keep.
    * **a goal holding NO word while a live judgement stands** (the cache write of
      a FIRST judgement was refused, or the goal was created without a
      ``goalState``). The candidate set is "holds a derived word", so that shape
      is not enumerated — the title says CACHED WORD for this reason. The door it
      delegates to CAN write that shape (its gate falls through on ``None``), so
      the repair route is the door plus the goal's id, or the next
      ``judge_and_record`` pass; widening the sweep to it means enumerating goals
      by kind, which is a separate decision rather than a filter tweak.
    * **nothing on the DOOR side, since #12315 landed** — every ``alreadyRetired``
      arm of :func:`invalidate` now returns WITH its ``cache`` reconcile (absent
      claim, already-terminal claim, the post-refusal terminal arm, and the
      second vanish window), so the issue's own route — ``invalidate`` →
      ``alreadyRetired: True`` → the word still standing — no longer reproduces
      through the door. TWO arms reconcile nothing, and both are refusals rather
      than missed repairs: ``raise`` for a claim that is live and REFUSED, and
      ``raise`` when the claim could not be READ at all (its state is unknown, so
      retiring it would be a guess). Both leave the goal's word standing, which is
      why the sweep counts a goal whose reconcile did not report ``checked: true``
      as unrepaired instead of reading it as clean. This sweep is the graph-wide
      repair for everything the door is never called on; it is not a substitute
      for that door work, and it does not duplicate it.
    * **a node holding a derived word but no ``id``** — the entity surface cannot
      address it, so the sweep cannot repair it. Reachability is narrow (the
      ``:Source`` write surface refuses ``goalState``, so only a raw write and an
      url-keyed stub produce it) but it is not zero, so it is COUNTED as
      ``counts.unaddressable`` rather than filtered away silently: a candidate
      read that matched and then vanished would be the same false PASS as the
      declined label above.
    * **a node whose ``id`` sits on a label the entity surface cannot resolve** —
      the same unaddressable population, in its second shape: the scan is
      label-agnostic by design (``WHERE NOT n:Point``) while the door resolves each
      label by its OWN primary identity prop, so an ``:Widget`` node — or an
      unlabelled one — matches the scan and cannot be named to the door. ⛔ **It
      includes a canonical label whose identity is not ``id``**: ``Event`` is keyed
      by ``eventId``, so a ``:Event {id:'…'}`` is unaddressable even though the
      surface CAN resolve an Event that carries its real ``eventId``. Such a node is
      classified ``counts.unaddressable`` on a LIVE sweep, when the ``gone`` arm
      probes the graph (:data:`GONE_UNPROVEN`) — not by pre-filtering on the label,
      and not under ``dry_run``: the door is what ``dry_run`` skips, and the probe
      hangs off the door's own answer (see the ``dry_run`` paragraph). A label filter
      over-excludes and would sweep every repairable ``:Event`` in with them
      (#12457 review cycle 2 measured both directions). Reachability is
      raw/legacy-write only, like the no-``id`` shape above, because no SDK create
      path mints these labels and ``_upsert_event`` sets ``id == eventId``.
    * **a word written inside the DOOR's read→write window** — see the note on
      ``preserved`` below.

    ⚠️ Everything else that can hold the word IS repaired, and that is a
    deliberate breadth rather than a whitelist: a ``:Subject`` goal takes an
    engine-written ``goalState`` through the journalled entity surface (measured:
    it survives a rebuild), so it is a candidate like any other. The exclusion is
    the ONE label whose write branch is unwrapped (:data:`_GOAL_STATE_CANDIDATES`).

    ⛔ THE GATE IS ON THE WORD, AT BOTH ENDS. Only a goal holding a word in
    :data:`DERIVED_GOAL_STATES` is even a candidate (so a human's ``active``,
    ``blocked``, ``superseded`` or ``abandoned`` is not scanned, let
    alone rewritten), and a word APPEARING BETWEEN THE SCAN AND THE DOOR'S READ
    that is outside :data:`DERIVED_GOAL_STATES` is PRESERVED and reported — never
    cleared, never rewritten. ⚠️ The precise scope of that promise: the door's
    gate is ``current is not None and current not in DERIVED_GOAL_STATES``, so a
    human who writes ``met``/``unmet`` in that window IS overwritten, and is
    counted ``cleared``/``rewritten`` like any other derived word. The sweep
    cannot distinguish a human's ``met`` from the engine's — that is the same
    limitation the door has, and it is why the promise is scoped by VALUE rather
    than by who wrote it.
    ⚠️ The window the door does not close: it is a read-then-write
    (``get_entity`` … ``update_entity``), so a human word landing INSIDE that
    window is overwritten and counted as ``cleared``/``rewritten``. That window
    is the pre-existing door's, not this sweep's — a sweep makes it graph-wide
    rather than shrinking it — and closing it needs a compare-and-set write in
    :func:`reconcile_goal_state_cache`, which is a change to the shared write door
    and its own lane rather than a comment here.

    ``dry_run=True`` reports what it WOULD do and writes nothing: the safe
    preview for a graph-wide call, which is the one shape that can touch every
    goal. ⛔ ONE DISCLOSED DIVERGENCE, structural rather than an oversight: the
    door is never called under ``dry_run`` (it WRITES), and the probe that
    reveals an id-unaddressable goal is reachable only from the door's ``gone``
    answer — so a live sweep reports such a goal ``unaddressable`` while a dry run
    of the SAME graph reports ``would-clear``/``would-rewrite`` for it. Nothing is
    mis-written either way (a dry run writes nothing at all), but a preview cannot
    promise the ``unaddressable`` count of the run it previews.

    ⛔ A FAILED SCAN RAISES. A summary of zero goals over a scan that never ran is
    exactly the false PASS this module exists against, so an unreadable
    candidate read is not caught here (there is no partial sweep to report) —
    unlike a PER-GOAL failure, which IS reported: one goal's refused write is
    recorded on that goal and the rest of the sweep still lands, because a repair
    sweep whose first refusal discarded the remaining repairs would hide the very
    words it can fix.

    Returns, always: ``dryRun``, ``truncated`` (true when the candidate query
    returned MORE rows than ``limit``, i.e. the window was capped — a scan that
    exactly filled its bound is not truncated, and the count is taken BEFORE the
    identity filter so a dropped row cannot hide the cap), ``limit``,
    ``notDurableReason``, ``goals`` (a record per SCANNED goal:
    ``goalId``, ``from``,
    ``to``, ``action`` — ``cleared``/``rewritten``/``consistent``/``preserved``/
    ``gone``/``failed``/``unaddressable``, or ``would-clear``/``would-rewrite``
    under ``dry_run`` — plus ``error`` on a failure and ``reason`` where one was
    given), and ``counts``. ⛔ The actions with NO ``to`` are exactly ``failed``,
    ``gone`` and ``unaddressable`` — the three where the sweep has no cache value to
    name as the outcome; ``failed`` carries ``error`` in its place and the other two
    carry ``reason``. A consumer reading ``to`` unconditionally gets a ``KeyError``
    on those. ⚠️ That is NOT the same statement as "nothing was written":
    ``consistent`` writes nothing and DOES carry ``to`` (the word that already
    stood), as do ``would-clear``/``would-rewrite``, so a consumer must branch on
    ``action`` and must never infer a write from the mere presence of ``to``.
    ⛔ ``to`` is always the word that will STAND afterwards, so it is ``None`` for
    every CLEARING outcome — the live ``cleared`` arm and a ``would-clear`` that
    clears a row retired on its ``status`` (``expected`` may hold a word there and
    still be cleared; #13065 review round 13, finding 5).
    ``unaddressable``'s
    ``reason`` is the SWEEP's own :data:`GONE_UNPROVEN`, not the door's: the door
    reported ``gone``, and this arm is the sweep saying it does not believe a
    deletion it can disprove. The list is CLOSED — a consumer branching on
    ``action`` must handle this value, so adding a new one here is part of adding
    it in the loop below.

    ``notDurableReason`` is a STRING when ``counts.notDurable`` is non-zero and
    ``None`` otherwise: the counter never appears without its meaning beside it,
    and a consumer can branch on the reason rather than on a bare number.

    ``counts`` is a set of PER-GOAL predicates, not a partition, and it is
    deliberately its OWN (this call is not a retirement sweep, so folding it into
    ``invalidate_stale``'s counters would make one summary answer two questions —
    and #12315 rejected a fifth counter there for exactly that reason):

    * ``scanned`` — candidates the scan returned (bounded by ``limit``);
    * ``repaired`` — ``cleared + rewritten``, i.e. the cache was CHANGED;
    * ``cleared`` — the goal now holds no derived word (nothing live stands);
    * ``rewritten`` — the goal now holds the newest live judgement's word;
    * ``consistent`` — the word already matched, and NOTHING was written (a
      re-write per goal per run would journal a revision for work not done);
    * ``preserved`` — a word appearing between the scan and the door's read that is
      NOT in :data:`DERIVED_GOAL_STATES` (a human's ``active``/``blocked``) was
      left alone and reported, so a sweep cannot read clean over
      a goal it refused to touch. ⚠️ Scoped by VALUE for the same reason the gate
      above is: a human ``met``/``unmet`` in that window IS overwritten;
    * ``gone`` — the goal node is GONE, so there is no cache to reconcile. The
      record carries the DOOR's ``reason``, not the sweep's. ⚠️ The same BUCKET
      NAME as :func:`invalidate_stale`'s ``counts.gone``, but NOT the same meaning:
      that one still derives from the un-probed door answer (#12534), so a consumer
      must not read the two counters as one predicate.
      ⛔ The door's own ``gone`` answer is NOT sufficient to report this: it
      resolves only the canonical labels, each by its OWN identity prop, while the
      scan matched the node label-agnostically by ``n.id`` — so a node the surface
      cannot address is indistinguishable THERE from one that does not exist. This
      arm therefore probes the graph once (:data:`_GONE_PROBE`) and re-buckets a
      node that is still present as ``unaddressable``; only a node the graph no
      longer holds is reported ``gone``;
    * ``failed`` — the reconcile could not run, its write was refused, or its
      ``gone`` answer could not be VERIFIED (the :data:`_GONE_PROBE` read raised, so
      the sweep could not tell a deletion from an id the surface cannot address).
      A sweep may not read clean while a goal still displays a word it could not
      repair;
    * ``notDurable`` — goals the sweep DECLINED because their repair cannot be
      durable (a node carrying the unwrapped POINT write branch), each holding a
      derived word. It is not a failure and not a repair: it is the population
      this call does not cover, counted so `scanned: 0` cannot be read as "this
      graph is clean" (:data:`NOT_DURABLE_REASON` says the same in the payload);
    * ``unaddressable`` — candidates in the fetched WINDOW that the entity surface
      cannot ADDRESS, in any of its shapes: a node carrying no ``id`` (counted on
      the scan, window-scoped); and, counted later on the ``gone`` arm, a node that
      IS there but whose ``id``-named identity the surface cannot resolve — a node
      on a non-canonical label, on no label, or on a canonical label whose primary
      identity prop is not ``id`` (``Event`` is keyed by ``eventId``). The later
      shapes used to come back ``gone`` — a deletion recorded for a node that still
      exists with its word intact (#12412 review cycle 5, #12457 review cycle 2,
      both measured). The counter is deliberately ONE bucket for both; ``truncated``
      is what says the window itself was capped, so a caller reading both sees the
      whole shape (a capped scan whose tail was unaddressable now reports
      ``truncated: True`` rather than looking exhaustive);
    * ``wouldRepair`` — what a ``dry_run`` WOULD change; always ``0`` when
      ``dry_run`` is false, because nothing was previewed.
    """
    words = sorted(DERIVED_GOAL_STATES)
    result = sdk._get_proj().g.query(
        _GOAL_STATE_CANDIDATES,
        params={"words": words, "lim": limit + 1},
    ).result_set or []
    rows: list[tuple[str, str, Any, Any, Any, Any]] = [
        (row[0], row[1], row[2], row[3], row[4], row[5])
        for row in result if row and row[0]]
    # A matched node with no `id` cannot be named to the entity surface, so it is
    # not repairable here — and it is COUNTED rather than filtered away: a
    # candidate that matched the scan and then vanished from the payload is the
    # same false PASS as the declined label below. ⛔ The label/identity shapes are
    # NOT pre-filtered here: they are caught on the `gone` arm by an OBSERVATION of
    # the graph instead (:data:`GONE_UNPROVEN`), because a label-membership filter
    # over-excludes every `:Event` — including the ones that carry their real
    # `eventId` and ARE repairable.
    unaddressable = len(result) - len(rows)
    # ⛔ THE DECLINED POPULATION IS MEASURED, NOT ASSUMED EMPTY. Without this a
    # sweep over a graph whose only stale words sit on nodes the sweep cannot
    # durably repair returns the SAME payload as a sweep over an empty graph
    # (`scanned: 0`, every counter 0) while those words still display — the false
    # PASS every other counter in this module exists to prevent. It raises with
    # the scan: an unreadable count is not a zero.
    undurable = sdk._get_proj().g.query(
        _GOAL_STATE_UNDURABLE, params={"words": words},
    ).result_set or []
    not_durable = int((undurable[0][0] if undurable and undurable[0] else 0) or 0)
    # `truncated` is answered from the UNTRIMMED row count — BEFORE the identity
    # filter — because a dropped row is still a candidate the window fetched and
    # the scan did not show: `len(rows) > limit` after filtering reported
    # `truncated: False` over a capped scan whose tail was dropped for having no
    # `id`, i.e. an exhaustive-looking payload over goals never fetched (#12412
    # review, cycle 4). `counts.unaddressable` is window-only for the same reason;
    # the flag is what says the window was capped. The bound is asked for
    # `limit + 1` rows so an exactly-full scan is still distinguishable from an
    # overflowed one. ⚠️ The rows are an arbitrary subset in id order, NOT the
    # newest `limit` goals — a caller that must cover the graph passes a bound
    # above the candidate count.
    truncated = len(result) > limit
    rows = rows[:limit]

    goals: list[dict[str, Any]] = []
    counts = {"scanned": 0, "repaired": 0, "cleared": 0, "rewritten": 0,
              "consistent": 0, "preserved": 0, "gone": 0, "failed": 0,
              "wouldRepair": 0, "notDurable": not_durable,
              "unaddressable": unaddressable}
    for goal_id, word, stored_status, stored_outdated, stored_closed, \
            stored_slot in rows:
        counts["scanned"] += 1
        record: dict[str, Any] = {"goalId": goal_id, "from": word}
        # ⛔ #13065 review round 5, finding 2: "the word already stands" is NOT
        # the same question as "the cache is right". A goal RETIRED ON ITS
        # `status` while its claim is still live is exactly `expected == word`
        # (`met`/`met`), and short-circuiting there reported `consistent` over the
        # pair `_retired_by_status`'s arm exists to CLEAR — a false PASS on the
        # divergent legacy row the arm was written for (measured: a sweep over
        # `status='archived', goalState='met'` answered `consistent: 1`, wrote
        # nothing, and left the word standing, while the door called directly
        # cleared it and named the reason). The retirement is read from the SAME
        # predicate the door uses, on the `status` this scan now returns, so the
        # sweep and the door cannot disagree about what the goal IS.
        # ⛔ #13065 review round 6 finding 4 (P2): BOTH halves of the predicate.
        # Round 5 fed this the stored `status` but not the legacy `outdated`
        # flag, which `_retired_by_status` treats as the OTHER half of the same
        # retirement (`ended_on_status or bool(goal.get("outdated"))`) — so the
        # short-circuit still reported `consistent` over a flag-retired goal the
        # door clears (measured: `SET n.outdated = true` + a `met` cache ⇒
        # `consistent: 1`, word left standing, door answers `cleared: True`).
        retired = _retired_by_status({"status": stored_status,
                                      "outdated": stored_outdated,
                                      # #14796: the position axis, from the
                                      # same scan row — see the sweep note
                                      # above on why the two cannot differ.
                                      "isClosed": stored_closed,
                                      "pipelineSlot": stored_slot})
        try:
            standing = latest_judgement(sdk, goal_id=goal_id)
            state = standing.get("judgementState") if standing else None
            # The SAME mapping the door applies (one predicate, not a second
            # spelling of "what word should this be"): a live claim whose state
            # maps to no word means the cache holds no derived word either.
            expected = GOAL_STATE_CACHE.get(state) if state else None
        except Exception as exc:
            record.update(action="failed",
                          error=f"{type(exc).__name__}: {exc}")
            counts["failed"] += 1
            goals.append(record)
            continue
        if expected == word and not retired:
            # ⛔ NOTHING IS WRITTEN HERE, and that is the point of the branch: the
            # word already stands, so re-writing it would journal a revision per
            # goal per sweep and report "repaired" for work not done.
            record.update(action="consistent", to=word)
            counts["consistent"] += 1
            goals.append(record)
            continue
        if dry_run:
            # ⛔ #13065 review round 13, finding 5 (P3): `to` reports the OUTCOME —
            # the word that will STAND once this sweep is done — so a row the
            # preview is about to CLEAR names `None`, exactly as the live arm
            # reports `cleared`/`to=None` for the same goal (`:1705-1707`, and the
            # door answers `goalState: None`). The `or retired` disjunct below is
            # what made `action='would-clear'` reachable with `expected` still
            # holding a word, so the preview named the very word it was about to
            # lose while the run it previewed reported the opposite.
            record.update(action="would-clear" if (expected is None or retired)
                          else "would-rewrite",
                          to=(None if (expected is None or retired) else expected))
            counts["wouldRepair"] += 1
            goals.append(record)
            continue
        try:
            repaired = reconcile_goal_state_cache(sdk, goal_id)
        except Exception as exc:
            record.update(action="failed",
                          error=f"{type(exc).__name__}: {exc}")
            counts["failed"] += 1
            goals.append(record)
            continue
        if repaired.get("gone") is True:
            # ⛔ THE DOOR'S `gone` IS NOT PROOF OF A DELETION (:data:`GONE_UNPROVEN`).
            # It resolves only the canonical labels, each by its OWN identity prop,
            # while this scan matched the node label-agnostically by `n.id`. So ask
            # the graph, once, on this already-rare arm: a node that is still there
            # is UNADDRESSABLE and counted — never reported as deleted.
            # ⛔ A PROBE THAT COULD NOT RUN IS NOT A DELETION, and it is not the
            # end of the sweep either: this is a PER-GOAL read, so it is reported
            # on this goal and the rest still lands (the same isolation contract
            # the `latest_judgement` and door calls above honour — see the
            # docstring's "A FAILED SCAN RAISES … unlike a PER-GOAL failure").
            # Letting it escape would discard `goals` for every goal already
            # reconcile in this sweep, which is a throw-away a caller cannot
            # diagnose. `failed` is the module's own word for "this goal could not
            # be accounted for", and a sweep may not read clean over a word it
            # could not account for.
            try:
                present = sdk._get_proj().g.query(
                    _GONE_PROBE, params={"id": goal_id},
                ).result_set or []
            except Exception as exc:
                record.update(action="failed",
                              error=f"{type(exc).__name__}: {exc}")
                counts["failed"] += 1
                goals.append(record)
                continue
            if present:
                record.update(action="unaddressable", reason=GONE_UNPROVEN)
                counts["unaddressable"] += 1
            else:
                record.update(action="gone", reason=repaired.get("reason"))
                counts["gone"] += 1
        elif repaired.get("error"):
            record.update(action="failed", error=repaired["error"])
            counts["failed"] += 1
        elif repaired.get("preserved") is True:
            record.update(action="preserved", to=repaired.get("goalState"))
            counts["preserved"] += 1
        elif repaired.get("checked") is not True:
            # ⛔ A RECONCILE THAT DID NOT RUN IS NEVER A REPAIR, and this arm exists
            # precisely so it cannot be counted as one: the door answers
            # `checked: False` (plus a `reason`, no `error`) when it was handed no
            # goal id at all. Unreachable from THIS call path — the candidate read
            # keeps only rows carrying an id — but a sweep that folded it into
            # `rewritten` would report a repair that never happened over a goal
            # still showing a derived word, which is this module's own defect.
            record.update(action="failed",
                          error=repaired.get("reason")
                          or "the reconcile did not run")
            counts["failed"] += 1
        else:
            # `cleared` is the DOOR's own word for "no derived word stands now"
            # (it is True both when the cache was emptied and when the live claim
            # maps to no word), so the sweep reports the outcome with the door's
            # vocabulary rather than a second definition of it.
            action = "cleared" if repaired.get("cleared") else "rewritten"
            record.update(action=action, to=repaired.get("goalState"))
            counts[action] += 1
            counts["repaired"] += 1
        goals.append(record)
    return {"dryRun": dry_run, "truncated": truncated, "limit": limit,
            "goals": goals, "counts": counts,
            "notDurableReason": NOT_DURABLE_REASON if not_durable else None}


def invalidate_stale(
    sdk: Any,
    *,
    goal_id: str | None = None,
    indicator_id: str | None = None,
    target_id: str | None = None,
    at: str | None = None,
    dry_run: bool = False,
    limit: int = 10000,
    admit_node: Callable[[object], bool] | None = None,
) -> dict:
    """Retire every derived state in scope whose justification is gone.

    This is the call a trigger (once #7860 **D13** rules one) would make, and the
    call a repairing caller makes today. It does NOT re-derive: after a
    retirement the caller's next ``judge_and_record`` mints the state for the new
    input, which is the derivation half of capability 8.

    ``dry_run=True`` reports what it WOULD retire and writes nothing — the safe
    preview for an unscoped sweep, which is the one shape that can touch every
    judgement in a graph.

    Returns, always: ``scanned`` (live judgements read), ``stale`` (the findings,
    each :meth:`Invalidation.as_dict`), ``invalidated`` (what
    :func:`invalidate` returned, per finding — including a per-finding ``error``
    when one retirement refused, so the rest of the sweep's results survive),
    ``undecidable`` (verdicts the module could not decide — surfaced, never
    dropped), ``counts`` (including ``failed`` and ``gone``) and ``truncated``
    (true when the scan hit ``limit``, i.e. the sweep did not see the whole graph).
    A refused finding's record carries ``error``, ``found: None``, and no
    ``cache``, because no reconcile ran.

    ⛔ ``goalId`` IS PRESENT EXACTLY WHERE ``cache`` IS, and absent on the refusal
    record: it names the goal a reconcile RAN AGAINST, so a refusal — which
    reconciled nothing — has none to name (#12315 review cycle 17). That is why
    a caller walking ``invalidated`` for the repair route must read
    ``record.get("goalId")``: every record :func:`invalidate` returns carries the
    key (the absent arm's is the caller's own id, possibly ``None``), and the
    sweep's one synthetic refusal record does not, because it has no ``cache``
    either. An omitted key is otherwise this module's documented defect class —
    see the ``found`` paragraph below.

    ``found`` is PRESENT on every record of ``invalidated`` — and NOT on
    ``stale``'s :meth:`Invalidation.as_dict` records, which carry ``state``
    instead — so ``record["found"]`` never raises there: ``False`` means NO CLAIM NOW — absent at
    the door's first read,
    OR read and then deleted before ``retract_point`` landed — ``True`` a claim
    the retirement read, ``None`` the refusal. ⚠️ TWO arms share ``False`` and the
    only thing that separates them is ``detail`` prose, which is not a contract:
    never parse it to tell "my scope was stale" from "a peer deleted the claim
    under the retirement". Never test falsiness — ``None`` and ``False`` are
    different facts.

    ⚠️ ``found: None`` does NOT mean the claim was ABSENT, and it does not mean
    the sweep measured anything: it is the REFUSAL marker. :func:`invalidate` has
    exactly TWO raise sites — ``claim is None`` before the retirement, and the
    trailing ``raise exc`` after a ``retract_point`` refusal — and the re-read
    that follows a refusal has THREE outcomes:

    1. it came back terminal → :func:`invalidate` RETURNS ``found: True``;
    2. it came back ``MISSING`` → it RETURNS ``found: False`` (the SECOND vanish
       window: the claim was deleted between the read and the retirement, so the
       idempotent reading applies and the goal's cache IS reconciled — #12315);
    3. it came back PRESENT and not terminal (a genuine refusal of a live claim),
       **or the re-read itself failed (``after is None``, so both terminal tests
       cannot answer)** → it RE-RAISES, the exception carries no field, and the
       sweep reports ``found: None`` with ``error`` naming the raise. Those two
       are NOT the same fact: in the first the answer is known (``True`` — the
       retirement read the claim, twice), in the second it is not, and the
       record cannot tell them apart.

    So read a ``found: None`` record carrying an ``error`` as "the retirement
    REFUSED" — never as "the claim was absent", never as a retirement that
    landed — and read ``error`` for which raise it was. The first raise site
    (``claim is None``) means the claim was never readable, so the answer is
    genuinely unknown and ``None`` is the only honest value.

    ``counts.gone`` counts the findings whose cache reconcile did not happen
    because the door could not resolve the goal. ⛔ That is a DELETED node AND an id
    the entity surface merely cannot ADDRESS: it is the door's UN-PROBED answer, so
    the two are counted alike here (#12534 owns the code fix; the sweep's wording
    above is the correct one).
    FOUR shapes set it, and it means the same thing in all of them — "the
    cache could not be reconciled", never "a retirement landed": a retirement
    that DID land whose cache follow-up could not; #12315's ABSENT arm (``found:
    False``), where no retirement was needed at all; #12315's SECOND VANISH
    window (also ``found: False`` — the claim was deleted between the read and
    the retirement, so the goal whose word named it may be gone too); and either
    ALREADY-TERMINAL
    arm (``found: True``) whose goal has also gone, where the retirement happened
    out of band. ⛔ So ``gone`` is NOT attributable from ``retired``/``found``
    alone (measured on the FOURTH, the already-terminal arm: a claim that BECOMES ``retracted`` between the
    scan and the retirement, with its goal deleted in that same window, gives
    ``{'stale': 1, 'retired': 0, 'alreadyRetired': 1, 'gone': 1, 'failed': 0}`` —
    both edits made BEFORE the sweep instead give ``stale: 0`` and no finding at
    all, because the scan reads live judgements only). It is neither a failure of
    a retirement nor a success of the reconcile, and it exists so a sweep over
    UNRESOLVED goals cannot read clean.

    ⛔ THE BUCKETS ARE PER-FINDING PREDICATES, NOT A PARTITION — do not read a
    bucket total as a finding count. A retirement that landed and whose cache
    reconcile then failed is counted in BOTH ``retired`` and ``failed`` (and a
    retired claim whose goal is gone in both ``retired`` and ``gone``), which is
    correct: each number answers its own question.

    In a sweep that actually retires (``dry_run=False``) every finding lands in
    **at least one** bucket — the failure #12315 records was an arm landing in
    none. ⛔ ``counts.alreadyRetired`` names THREE distinguishable facts: a claim
    that was FOUND and already terminal; a claim that was NOT FOUND at all
    (#12315's arm); and a claim that WAS read and then vanished before the
    retirement landed (the second vanish window). ``found`` discriminates READ
    (``True``) from NO CLAIM NOW (``False``) — it does NOT separate the second
    fact from the third, which both report ``False``. ``status`` is NOT a
    discriminator either:
    a claim whose terminal predicate was the legacy ``outdated`` flag reports
    whatever its status property holds (``None``, or a stale word such as
    ``live``), so that field cannot separate it from the ``found: False`` arms. A retirement
    that REFUSED carries ``error``, ``found: None`` and no ``cache``; ``found`` is
    present on all three shapes, so test ``found is False`` (no claim now), ``is
    True`` (read arms) or ``is None`` (refused — the answer never reached the
    sweep, so read ``error``) rather than falsiness, which cannot tell ``False``
    from ``None``.

    ⚠️ That rule does NOT hold for ``dry_run=True``, and the asymmetry is
    by design rather than an unhandled arm: a dry run retires nothing, so
    ``invalidated`` stays empty and the four RETIREMENT buckets — ``retired``,
    ``alreadyRetired``, ``failed``, ``gone`` — are 0 by construction, while
    ``scanned``, ``stale`` and ``undecidable`` keep reporting what the scan saw
    (``stale`` names what it WOULD have retired and ``undecidable`` > 0 is a real
    finding, not a counter that should be zero — the dry-run test asserts the
    ``stale`` 1 / ``invalidated`` empty pair). So reconcile the four retirement
    buckets against ``stale`` ONLY when ``dryRun`` is false, and read
    ``scanned``/``undecidable`` on their own terms either way.
    """
    found = verdicts(sdk, goal_id=goal_id, indicator_id=indicator_id,
                     target_id=target_id, limit=limit)
    if admit_node is not None:
        found = [v for v in found if admit_node(v.judgement_id)]
    stale = [v.invalidation for v in found if v.invalidation is not None]
    undecidable = [{"judgementId": v.judgement_id, "why": v.undecidable}
                   for v in found if v.undecidable is not None]
    invalidated: list[dict] = []
    if not dry_run:
        for inv in stale:
            # ⛔ ONE FINDING'S FAILURE MUST NOT DISCARD THE REST. A retirement is
            # an independent write per claim, so a genuine refusal on one (a
            # concurrent sweep, an infra failure) is recorded ON THAT FINDING and
            # the sweep carries on: an exception out of here would throw away the
            # results of every finding already retired, and a caller could not
            # tell which of them landed.
            try:
                invalidated.append(invalidate(sdk, inv, at=at))
            except Exception as exc:
                # ⛔ `found` IS PRESENT HERE, AS `None`, AND NOT OMITTED (#12315).
                # A caller reads this record first when the sweep reports a
                # failure, and omitting the key made the documented discriminator
                # `record["found"]` a KeyError there, while `.get("found")` read
                # `None` — the conflation of "absent" with "unnamed" that #12315
                # is about, one level out.
                # ⚠️ `None` says the SWEEP could not tell, not that the answer is
                # unknowable for every raise: `invalidate` raises from two places
                # — `claim is None` (the FIRST read failed: genuinely unknown) and
                # the trailing `raise exc`. ⛔ Two shapes reach that raise, and the
                # re-read is only how you tell them apart: (a) `after` came back a
                # dict that is PRESENT and NOT terminal — a genuine refusal of a
                # claim this call had already read as live, so the answer is `True`
                # — and (b) the re-read itself failed (`after is None`, so both
                # terminal tests cannot answer). Neither of the OTHER two re-read
                # outcomes reaches the raise: GONE returns `found: False` above (the
                # second vanish window), and already-terminal returns too. So "gone"
                # is an ANSWER this door reports, not an unknown, while `None` and a
                # present-but-live claim both leave through the trailing raise. The
                # exception does not say which read failed, so the conservative
                # `None` is reported and `error` carries the raise. `cache` stays
                # absent: no reconcile ran.
                # ⛔ PRECEDENT STATED AS A DIFFERENCE, NOT AN IDENTITY: #7818 fixed
                # the same CLASS one surface over — an omitted `found` key read
                # through `.get()` as honest absence when a candidate WAS found.
                # That surface closed it with a boolean plus a `status` field; this
                # one has a third shape whose value the sweep does not have, so it
                # is `None`, and a `.get()`/falsiness test here reads "refused" as
                # "absent".
                invalidated.append({
                    "invalidated": False,
                    "alreadyRetired": False,
                    "found": None,
                    "judgementId": inv.judgement_id,
                    "reason": inv.reason,
                    "detail": inv.detail,
                    "error": f"{type(exc).__name__}: {exc}",
                })
    return {
        "scanned": len(found),
        "truncated": len(found) >= limit,
        "dryRun": dry_run,
        "stale": [inv.as_dict() for inv in stale],
        "invalidated": invalidated,
        "undecidable": undecidable,
        "counts": {
            "scanned": len(found),
            "stale": len(stale),
            "retired": sum(1 for r in invalidated if r.get("invalidated")),
            "alreadyRetired": sum(1 for r in invalidated if r.get("alreadyRetired")),
            # ⛔ ``gone`` IS A CACHE FACT, NOT A RETIREMENT FACT. It counts the
            # findings whose goal the DOOR could not resolve — which is a deleted
            # node and also an id the entity surface cannot address, the two being
            # indistinguishable from that answer alone (#12534) — so its
            # ``goalState`` could not be reconciled. FOUR shapes set
            # it and they mean the same thing in all four (see the
            # ``invalidate_stale`` docstring, which enumerates them):
            #   1. a retirement that DID land whose cache follow-up could not;
            #   2. #12315's ABSENT arm (``found: False``), where no retirement was
            #      needed at all (``retired: 0`` — pinned by
            #      `test_an_absent_claim_whose_GOAL_is_gone_lands_in_GONE_too`);
            #   3. #12315's SECOND VANISH window (also ``found: False`` — the claim
            #      was deleted between the read and the retirement, so the goal
            #      whose word named it may be gone too);
            #   4. an ALREADY-TERMINAL arm (``found: True``) whose goal has also
            #      gone, where the retirement happened out of band.
            # So a maintainer reading this counter may NOT infer that a retirement
            # landed.
            "gone": sum(1 for r in invalidated
                        if (r.get("cache") or {}).get("gone") is True),
            # ⛔ A FAILED CACHE RECONCILE IS A FAILURE OF THIS SWEEP. It is
            # reported per finding (`cache.error`) but a summary that counts only
            # per-finding retirements reads CLEAN while the goal still shows a
            # derived word — which is #11926's own headline, surviving a sweep that
            # said it was fine. Counted here so the top-level numbers cannot say
            # "nothing went wrong" while a nested key does.
            "failed": sum(1 for r in invalidated
                          if r.get("error")
                          or (r.get("cache") or {}).get("error")),
            "undecidable": len(undecidable),
        },
    }


def mark_definition_change(
    sdk: Any,
    indicator_id: str,
    *,
    at: str | None = None,
    definition: str | None = None,
) -> dict:
    """Declare that the indicator's definition changed — and MARK the boundary.

    This is capability 9's own missing piece: *"older readings are not comparable,
    but nothing marks the boundary"*. The boundary is an instant, stored as
    :data:`goal_judgement.DEFINITION_BOUNDARY_PROP` on the indicator. Two
    consequences, both of which is why the boundary is a stamp and not a digest of
    the node's properties:

    * :func:`goal_judgement.judge` stops serving readings taken before it, so the
      next judgement is derived only from readings measured under the new
      definition — the trend half of the defect;
    * :func:`invalidate_stale` retires the judgement that was derived before it —
      the stale-state half.

    ⛔ The boundary is MONOTONE FORWARD, and a backwards move is refused. A
    boundary may only move later: moving it earlier would un-comparable readings
    that a reader already treated as comparable, and — because a retirement is
    terminal — it could never un-retire the claims the earlier boundary already
    justified retiring. Refusing here is the only place that can still say so.

    ⚠️ THAT RULE IS A DOOR RULE, NOT A GRAPH INVARIANT, and the difference is
    stated rather than implied: the stamp is an ordinary indicator property, so
    `sdk.update_knowledge(indicator_id, definitionChangedAt=…)` (or a raw write) can
    still move it backwards. What this door guarantees is that the SUPPORTED path
    cannot, and that the state it writes is always an orderable instant — the two
    things that made the pre-review version of this function able to store a
    boundary that disabled the indicator's derivation permanently AND refused
    every later repair (measured: `at='TBD'` stored as-is, then every stamp
    "cannot be ordered", so `judge` served no readings forever).

    So the stamp is VALIDATED here, exactly like the one it replaces:

    * a stamp that names no instant is REFUSED (`at=None` keeps the clock) — a
      boundary nobody can order is not a boundary;
    * a STORED value that names no instant is not treated as the monotone floor:
      it can only be a corrupt/legacy stamp, so a well-formed stamp is allowed to
      replace it, and the repair is reported as ``repaired`` rather than silently
      passing a monotonicity check that never happened.

    ``definition`` optionally stores the new definition's prose (the reader's
    answer to "what does this number now mean?"). It is a convenience, not the
    mechanism: the boundary alone is what the derivation and the sweep read.
    """
    if not indicator_id:
        raise ValueError(
            "mark_definition_change needs the indicator whose definition changed"
        )
    node = sdk.get_entity(indicator_id, cache_only=True) or {}
    if not node:
        raise ValueError(
            f"indicator {indicator_id!r} does not exist — a boundary cannot be "
            "marked on a node nothing backs."
        )
    # ⛔ ABSENCE IS THE ONLY DEFAULT. `at or _now()` would have made `at=""` (and
    # `at=0`) silently mean "the clock" — the same coalescing `Target.from_node`
    # refuses for `dwell`, and here it would hide a caller's broken instant behind
    # a plausible one.
    stamp = _now() if at is None else at
    # ⛔ The stamp must NAME AN INSTANT. `instant_at_or_after(stamp, stamp)` is the
    # self-comparison that asks exactly that, and it is the repo's one notion of
    # "parseable instant" rather than a second one spelled here.
    if not instant_at_or_after(stamp, stamp):
        raise ValueError(
            f"refusing to mark the definition boundary of {indicator_id!r} at "
            f"{stamp!r}: a boundary must name an instant. An unorderable stamp "
            "would exclude EVERY reading from the derivation (no reading can "
            "prove it is after a moment nobody can place) and would then refuse "
            "every later repair, silently stopping the indicator."
        )
    previous = node.get(DEFINITION_BOUNDARY_PROP)
    repaired = False
    if previous is not None:
        if instant_at_or_after(previous, previous):
            if not instant_at_or_after(stamp, previous):
                raise ValueError(
                    f"refusing to move the definition boundary of "
                    f"{indicator_id!r} from {previous!r} to {stamp!r}: the "
                    "boundary is MONOTONE FORWARD. An earlier boundary would "
                    "make readings comparable that were not, and no retirement "
                    "it already justified can be undone."
                )
        else:
            # A stored value that names no instant is not a monotone floor: it is
            # a corrupt/legacy stamp nothing can be ordered against, so a
            # well-formed stamp REPLACES it. Reported, so the repair is visible.
            repaired = True
    props: dict[str, Any] = {DEFINITION_BOUNDARY_PROP: stamp}
    if definition is not None:
        props["definition"] = definition
    sdk.update_knowledge(indicator_id, **props)
    return {
        "indicatorId": indicator_id,
        DEFINITION_BOUNDARY_PROP: stamp,
        "previous": previous,
        "repaired": repaired,
        "definition": definition,
    }


def _read_claim(sdk: Any, judgement_id: str) -> Any:
    """The claim's properties, :data:`MISSING`, or ``None`` for a failed read."""
    try:
        node = sdk.get_entity(judgement_id, cache_only=True)
    except Exception:
        return None
    return node or MISSING
