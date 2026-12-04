"""#13989 — the working-set projection POLICY: rank what leaves, then make room.

WHY THIS EXISTS
---------------
The cap decision is already correct and is not touched here. `allowance_gate`
compares a metered reading against the tier's working-set budget and, since
`#13829`, does not refuse a truth-carried write on a DERIVED store — it publishes
a `CacheFoldDenial` and the fold declines the write. What was missing is the other
half of the owner's ruling (`#13989`, 2026-11-23: *"the excess is moved off the
projection"*): **nothing moves the excess.** A projection that is over budget
therefore stays over budget for ever, every subsequent write is declined at the
fold, and the graph never learns a new node again. That is not "curate, don't
refuse" — it is "refuse quietly and never recover".

`cache_evictor` is the executor and is deliberately without an opinion on order:
*"this module deliberately does not invent a coldness rule: #10976 says 'What
'cold' should mean (settled by measurement, not here)', so the ordering is a
required input, not a defaulted guess."* This module IS that input, and it is the
only thing it adds: a **score**, an **order**, and a bounded **make-room loop**
that feeds the executor and nothing else.

THE POLICY (owner criteria verbatim, `#13989` 2026-11-20)
--------------------------------------------------------
1. *"recency of usage (searched), not recency of creation"* — a key's heat is its
   **last READ**, taken from the read ledger (`read_ledger.fold` →
   `StockRow.last_read_at`), never from `first_read_at`. A key nobody has ever
   read scores **0** and is therefore the first to leave; that is the whole point
   of the tracker, and it is why `:GraphEvent` (#13094) has no defence here.
2. *"objects+subjects+sources should have a booster for staying over points (small,
   but something)"* — the class booster is a **multiplier on heat**, so it is
   additive in log-space and therefore **not absolute**: a Point searched
   meaningfully more recently than an Object still outranks it. `#13990` C4
   requires BOTH halves asserted, and a booster that always wins fails.
3. A key the working set **still needs** is never evicted — a pin (`#14012`), a key
   read inside the hot window, or a key the caller declares protected. This is
   checked before deletion, per key, and again by the executor's own per-node
   gates.

WHAT THIS MODULE DOES NOT DO
----------------------------
⛔ It never deletes. Every mutation goes through
`cache_evictor.evict_selected`, which applies the executor's per-node gates
(record-serve probe, `id(n)`+key identity, pins, snapshot invalidation). There is
no second `DETACH DELETE` in this file and there must never be one.
⛔ It does not decide the budget, the tier, or the cap — those are the gate's.
⛔ It does not run unless a door asks for it: see `allowance_gate.enforce_allowances
(make_room=…)`, whose default is `None`, i.e. today's behaviour exactly.
"""
from __future__ import annotations

import logging
import math
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from .cache_evictor import Candidate, evict_selected
from .read_ledger import KEY_FIELDS, LedgerFold, fold

_logger = logging.getLogger(__name__)

#: Heat halves every this many days. ⛔ A DECLARED CONSTANT, not a measurement:
#: `#13103` owns arming the window from measurement, and that measurement must
#: validate or replace this number. It is stated here so a lane cannot pretend a
#: half-life was measured when it was chosen.
HALF_LIFE_DAYS = 7.0

#: The class booster (owner criterion 2). Applied as a MULTIPLIER on heat, so its
#: effect in time is ``HALF_LIFE_DAYS * log2(booster)``: at the defaults an Object
#: outlives a Point that was last searched up to ~11 days more recently, and a
#: Point searched more recently than that WINS. `#13990` C4 asserts both halves.
CLASS_BOOSTER: Mapping[str, float] = {
    # Hubs the queries join through — `#13989` comment 7042870220 §3a: evicting a
    # hub amputates the connectivity of everything around it.
    "object": 3.0,
    "subject": 3.0,
    "source": 3.0,
    # Bulk. Nothing here is boosted, and (1) above is why: these are what the
    # projection is mostly made of, and they are what the record can serve back.
    "point": 1.0,
    "operator": 1.0,
    "event": 1.0,
    "document": 1.0,
    "graphevent": 1.0,
}

#: ⛔ THE PROTECTIVE DEFAULT, and it is not "1.0". A label this module does not
#: recognise is a shape whose readers nobody has audited (`#13083` measured that
#: audit and found `:GraphEvent` the only no-reader shape). Evicting an unknown
#: shape on the assumption that it is bulk is how a projection loses something a
#: reader needs. It is boosted like a hub and COUNTED in the report, so the gap is
#: visible instead of silent.
UNCLASSIFIED_BOOSTER = 3.0

#: ⛔ THE BOOSTER'S TRACTION ON THE NEVER-READ MASS, and it is not cosmetic.
#: ``score = booster * (heat + HEAT_FLOOR)``: a plain ``heat * booster`` product is
#: ZERO for every never-read key (``heat()`` returns exactly ``0.0`` for those by
#: design), and a class booster multiplied into zero buys nothing — so the whole
#: never-read population, which is the policy's PRIMARY candidate pool, would be
#: ranked as one flat tie and the hubs would leave as readily as the bulk. Hubs
#: are in fact MORE likely to be never-read than Points: queries join THROUGH
#: them, and the ledger records reads of returned rows (``read_ledger``'s
#: ``EVENT_READ`` fold).
#:
#: The floor is deliberately tiny, so recency still dominates: with the defaults a
#: NEVER-READ ``Object`` scores ``3 * HEAT_FLOOR = 0.03`` against a ``Point``
#: searched ``t`` days ago at ``0.5 ** (t / 7) + HEAT_FLOOR``, so the Point wins
#: for any ``t`` under ~39 days and the hub survives only what nothing has wanted
#: for over a month. That is the owner's "a booster for staying over points
#: (small, but something)" expressible on the never-read population, which the
#: multiplier alone could not reach.
HEAT_FLOOR = 0.01

#: family -> the graph's REAL, case-sensitive Cypher label. ⛔ The ledger's label is
#: free-form and this module normalises it to a lowercase FAMILY (``_family``); a
#: family is NOT a label. Interpolating a family into ``MATCH (n:object)`` matches
#: nothing on a real graph, because the labels are ``:Object`` / ``:Source`` /
#: ``:Point`` — the same capitalisation ``read_ledger.label_for_entity_type``
#: exists to carry. An unresolvable label is not an error the loop can see: it
#: resolves to no id, so every candidate is held and the pass reports "still over
#: target", i.e. a silent no-op that blames the pass bound.
GRAPH_LABEL: Mapping[str, str] = {
    "point": "Point",
    "object": "Object",
    "subject": "Subject",
    "source": "Source",
    "event": "Event",
    "session": "Session",
    "graphevent": "GraphEvent",
    "operator": "Operator",
    "document": "Document",
}


def graph_label(label: Any) -> str:
    """The Cypher LABEL for a ledger label or family. Never lowercases."""
    family = _family(label)
    mapped = GRAPH_LABEL.get(family)
    if mapped is not None:
        return mapped
    # An unmapped label keeps its own spelling (minus the leading `:`), because
    # guessing a capitalisation is how a lookup silently stops matching.
    return str(label or "").strip().lstrip(":")


def key_prop_for(label: Any) -> str:
    """The RECORD's key property for *label* — `#7955`'s identity contract.

    ⛔ NOT always ``id``: ``Source`` keys on ``url`` and ``Event`` on ``eventId``
    (``read_ledger.KEY_FIELDS``). Resolving by one property and deleting by
    another is the two halves of the identity disagreeing, which is why this is
    read from the same map the ledger and the record projection use rather than
    defaulted per call site.
    """
    return KEY_FIELDS.get(graph_label(label), "id")


class ProjectionPolicyError(RuntimeError):
    """The policy cannot be applied — a REFUSAL, never a widened bound."""


def _family(label: Any) -> str:
    """The class family for a ledger label, normalised.

    The ledger's `label` is free-form ("the store being measured"), so this
    accepts the graph label with or without a leading ``:`` and in any case.
    """
    return str(label or "").strip().lstrip(":").lower()


def booster_for(label: Any) -> tuple[float, bool]:
    """``(booster, classified)`` for *label*.

    ``classified`` is False for a label this module has no ruling about — the
    caller reports those, because "we boosted it defensively" and "the owner ruled
    this class is a hub" are different facts and must not collapse into one.
    """
    family = _family(label)
    boost = CLASS_BOOSTER.get(family)
    if boost is None:
        return UNCLASSIFIED_BOOSTER, False
    return boost, True


def _parse_stamp(value: Any) -> datetime | None:
    """An ISO-8601 instant, or ``None``. Never raises — a bad stamp is cold."""
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


def heat(last_read_at: Any, now: datetime | None = None, *,
         half_life_days: float = HALF_LIFE_DAYS) -> float:
    """Usage heat in ``(0, 1]``: ``0.5 ** (age_days / half_life_days)``.

    ``0.0`` means **never read**, and that is deliberate: an unread key is colder
    than any key ever read, however long ago. A caller that folded "never read"
    into "read in 1970" would be expressing a different policy (creation recency
    by the back door), which is exactly what the owner ruled out.
    """
    if half_life_days <= 0:
        raise ProjectionPolicyError(
            f"half_life_days must be positive, got {half_life_days!r}")
    when = _parse_stamp(last_read_at)
    if when is None:
        return 0.0
    reference = now or datetime.now(UTC)
    if reference.tzinfo is None:
        reference = reference.replace(tzinfo=UTC)
    age_days = (reference - when).total_seconds() / 86400.0
    if age_days < 0:
        # A FUTURE stamp is a clock skew, not an infinite heat. Clamp to "just
        # now" rather than letting it score above every real key.
        return 1.0
    return 0.5 ** (age_days / half_life_days)


@dataclass(frozen=True)
class ScoredKey:
    """One resident key with the score that decides its place in the order.

    Ordered by ``score`` ASCENDING (coldest first). ``score`` is
    ``heat × booster``, and the tie-break is explicit so the order is
    deterministic and reviewable: score, then last-read age (never-read first),
    then the key itself (so two runs over one ledger produce one order).
    """

    label: str
    key: str
    score: float
    heat: float
    booster: float
    classified: bool
    last_read_at: str | None = None
    first_written_at: str | None = None
    read_count: int = 0

    @property
    def sort_key(self) -> tuple[float, str, str]:
        return (self.score, self.key, self.label)

    def as_dict(self) -> dict[str, Any]:
        return {
            "label": self.label,
            "key": self.key,
            "score": self.score,
            "heat": self.heat,
            "booster": self.booster,
            "classified": self.classified,
            "last_read_at": self.last_read_at,
            "read_count": self.read_count,
        }


def rank(folded: LedgerFold, *, now: datetime | None = None,
         half_life_days: float = HALF_LIFE_DAYS,
         tenant: str | None = None) -> list[ScoredKey]:
    """Rank ONE tenant's live stock keys, coldest first. PURE — no I/O.

    The input is a `read_ledger` fold, which is the only per-key usage signal the
    system has (`#13989`'s table: *"no per-node usage signal exists today — only
    `APIKey.last_used_at` + the append-only read ledger"*).

    ⛔ ``tenant`` IS PART OF THE SCORING, not a filter bolted on afterwards. A
    fold is keyed by ``(tenant, label, key)`` because one ledger FILE can hold
    several tenants (`read_ledger.tenant()`: *"a fold that unions tenants answers
    a question nobody asked"*). Ranking across them lets tenant B's never-read
    row make tenant A's live node look coldest — while ``protected`` and
    ``pinned`` are built from A's declarations alone, so the one guard that would
    have held the node back is looking at a different tenant. ``tenant=None``
    ranks only the ledger's own single-namespace rows (the self-hosted case); a
    hosted caller passes its org.
    """
    scored: list[ScoredKey] = []
    for (row_tenant, label, _key), row in folded.rows.items():
        if row_tenant != tenant:
            continue
        family = _family(label)
        if not family:
            # A row with no label is not addressable in the graph; it can be
            # neither ranked nor deleted, and counting it would inflate the
            # candidate population.
            continue
        boost, classified = booster_for(family)
        h = heat(row.last_read_at, now, half_life_days=half_life_days)
        scored.append(ScoredKey(
            label=family,
            key=row.key,
            # ⛔ The booster multiplies ``heat + HEAT_FLOOR``, not ``heat``: see
            # HEAT_FLOOR's comment — a product with a zero heat ranks every
            # never-read key identically and voids the class booster exactly
            # where it is needed.
            score=boost * (h + HEAT_FLOOR),
            heat=h,
            booster=boost,
            classified=classified,
            last_read_at=row.last_read_at,
            first_written_at=row.first_written_at,
            read_count=int(row.read_count or 0),
        ))
    scored.sort(key=lambda c: c.sort_key)
    return scored


#: A key the working set still needs, as ``(label, key)`` in the same normalised
#: coordinates `rank` emits. The default is EMPTY on purpose: a caller that has a
#: pin set or a live-request set must supply it, and a caller that does not is
#: saying "I have none", which is a statement, not an omission.
Protected = Callable[[ScoredKey], bool]


def select(ranked: Sequence[ScoredKey], *, batch: int,
           protected: Protected | None = None,
           attempted: Iterable[tuple[str, str]] = (),
           hot_floor: float = 0.0) -> list[ScoredKey]:
    """The next ``batch`` candidates from a ranked list — cold-first.

    ⛔ ``hot_floor`` IS THE "NEVER EVICT WHAT THE WORKING SET NEEDS" GATE, and it
    is the reason this function is not a slice. A key whose heat is GREATER than
    the floor is still being searched, so it is not a candidate however the
    ranking came out; it stays resident and the loop takes the next one.

    ⚠️ ``0.0`` — the default — means what it says and it is worth spelling out,
    because the natural reading is the opposite: every key that has EVER been
    read has ``heat > 0``, so at the default **only never-read keys are
    evictable**. That is maximally conservative, not aggressive. A door that wants
    read-but-cold keys to leave passes a floor derived from a MEASUREMENT
    (`#13103`); this module does not choose one for it.
    """
    if batch < 1:
        raise ProjectionPolicyError(f"batch must be >= 1, got {batch!r}")
    skip = set(attempted)
    out: list[ScoredKey] = []
    for item in ranked:
        if len(out) >= batch:
            break
        if (item.label, item.key) in skip:
            continue
        if item.heat > hot_floor:
            # Still in the working set. Not a candidate; not an error.
            continue
        if protected is not None and protected(item):
            continue
        out.append(item)
    return out


@dataclass
class MakeRoomReport:
    """What one make-room pass measured, evicted, and refused.

    Every field is a fact the caller can act on or print. ``freed`` is bytes the
    EXECUTOR reported removing — never what the policy asked for.
    """

    before_mb: float | None = None
    after_mb: float | None = None
    target_mb: float | None = None
    removed: int = 0
    considered: int = 0
    skipped_unclassified: int = 0
    passes: int = 0
    reason: str | None = None
    errors: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        """True only when the projection is now at or under the target."""
        return (self.reason is None and self.after_mb is not None
                and self.target_mb is not None
                and self.after_mb <= self.target_mb)

    @property
    def freed_mb(self) -> float | None:
        if self.before_mb is None or self.after_mb is None:
            return None
        return max(0.0, self.before_mb - self.after_mb)

    def as_dict(self) -> dict[str, Any]:
        return {
            "before_mb": self.before_mb,
            "after_mb": self.after_mb,
            "target_mb": self.target_mb,
            "freed_mb": self.freed_mb,
            "removed": self.removed,
            "considered": self.considered,
            "skipped_unclassified": self.skipped_unclassified,
            "passes": self.passes,
            "reason": self.reason,
            "errors": list(self.errors),
            "ok": self.ok,
        }


def shed_target_mb(graph_mb: float | None, org_used_mb: float,
                   org_target_mb: float) -> float | None:
    """The graph's own target so the ORG's figure reaches *org_target_mb*.

    ⛔ THIS FUNCTION IS THE UNIT BRIDGE, and it exists because the two halves of
    the eviction seam are denominated differently (found in review, `#13989`):

    * the GATE compares a **per-ORG** sum (`allowance_gate._graph_storage_mb` →
      the metering ledger's gauge, `backup_sweep::_record_org_storage` folds every
      graph of the org with `combine_graph_storage_readings`);
    * the EVIDENCE act is **per-GRAPH** (`make_room`'s ``target_mb`` is compared
      against ``measure_projection_storage(proj)``, one graph).

    Passing the org allowance straight in as a graph target is therefore not a
    near-miss, it is a category error in BOTH directions: on a multi-graph org it
    over-evicts (each graph is pushed under the whole org's budget) and it never
    admits the write unless every graph is evicted at once — while on the
    production shape `#13989` measured (one data-rich live graph plus a retired
    one) it sweeps everything it is allowed to and still refuses, because the
    bytes it can reach are smaller than the org's excess.

    Returns the graph's own target in MB — ⛔ NOT the amount to shed, which is
    ``graph_mb - target`` — or ``None`` when **this graph cannot bring the org
    under the target on its own**: the caller must then NOT sweep it. Deleting a
    graph's coldest nodes to reach a figure the graph cannot reach is eviction
    with no admission at the end of it: the cost of the policy with none of its
    benefit, on a write door, one node at a time.

    ⛔ **WHERE THE FIGURES COME FROM, because the hook is NOT handed ``used``.**
    `allowance_gate.MakeRoom` receives ``(dimension, org_id, allowance,
    refuse_at)`` — the gate's *configured* figures — and deliberately not its
    reading: the hook is a mutation, and the gate re-reads the meter itself so a
    hook's word can never authorise a write. A caller therefore has to RE-READ the
    org figure to call this correctly, with the gate's own reader
    (``allowance_gate._graph_storage_mb(org_id)``, whose **`.used`** is the MB
    figure this function wants — it returns a ``MeterReading``, NOT a number;
    passing the object straight through reaches ``float(org_used_mb)`` and raises
    ``TypeError``) or the door's meter.

    ⛔ THAT READER CAN HAND BACK THREE THINGS, AND A CALLER MUST HANDLE ALL
    THREE: a ``MeterReading``; the ``ABSENT`` sentinel, which is **not** a
    ``MeterReading`` and carries no ``.used`` at all (reading it raises
    ``AttributeError``), for a window that was never measured; or it ``raise``s
    ``MeterUnavailable`` on a store fault. It never returns ``None`` despite the
    ``MeterReading | None`` annotation, but do not rely on that — the annotation
    is the declared contract.

    ``org_target_mb`` is the target it wants the org under — the CAP for headroom,
    or a figure **strictly BELOW ``refuse_at``** for the bare minimum that
    actually admits. ⛔ **NOT ``refuse_at`` ITSELF (review round 10, P1).** The
    gate admits only while ``used < refuse_at``, and this function returns the
    figure that lands the org exactly ON its target — so passing the stop as the
    target returns a figure that sheds the graph's coldest nodes and is refused
    on arrival: eviction with no admission at the end of it, which is the outcome
    the paragraph above exists to prevent. **The stop is a BOUNDARY, never a
    target**; the measurement tool publishes that boundary figure as
    ``per_graph_target_at_stop_boundary_mb`` beside the boolean saying whether it
    admits, precisely because a caller will otherwise take it for one. Handing in
    ``(allowance, refuse_at)`` in the reading's place makes the excess NEGATIVE,
    which returns the graph's whole size, which passes an empty pass off as a
    success.
    """
    if org_target_mb is None or org_used_mb is None:
        raise ProjectionPolicyError(
            "shed_target_mb needs the gate's own figures (used and target); a "
            "missing one is not zero")
    target = float(org_target_mb)
    used = float(org_used_mb)
    if target < 0 or used < 0:
        raise ProjectionPolicyError(
            f"shed_target_mb refuses a negative figure (used={used!r} "
            f"target={target!r})")
    # ⛔ A NON-FINITE FIGURE IS REFUSED LIKE A NEGATIVE ONE (review round 12, P3).
    # It used to pass straight through: `excess = nan - target` is `nan`, every
    # comparison against it is False, and the function returned `nan` — which is
    # not the `None` a caller must stop on and not a number a caller can compare.
    # The consequence is not cosmetic: `make_room` admits on `total_mb <=
    # target_mb`, which is False against a `nan` target, so a non-dry pass sweeps
    # to its pass bound and reports "still over target". Reachability is closed
    # today by the readers this function's docstring names
    # (`allowance_gate._graph_storage_mb` raises `MeterUnavailable` on a
    # non-finite reading), so this is a guard on the ARITHMETIC, not a live
    # defect — and a `nan` size is refused below for the same reason.
    if not (math.isfinite(target) and math.isfinite(used)):
        raise ProjectionPolicyError(
            f"shed_target_mb refuses a non-finite figure (used={used!r} "
            f"target={target!r})")
    if graph_mb is None:
        # An unmeasured graph cannot be given a share of an org excess: a 0.0
        # would say "this graph holds nothing", i.e. invent the measurement
        # `make_room` refuses to invent.
        return None
    size = float(graph_mb)
    if not math.isfinite(size):
        raise ProjectionPolicyError(
            f"shed_target_mb refuses a non-finite graph size ({graph_mb!r})")
    if size < 0:
        raise ProjectionPolicyError(
            f"shed_target_mb refuses a negative graph size ({graph_mb!r})")
    excess = used - target
    if excess <= 0:
        # The org is already at or under its target. Nothing to shed; a caller
        # that evicts here is evicting for a budget nobody exceeded.
        return size
    if excess >= size:
        return None
    return size - excess


#: The default per-pass batch. Small on purpose: this runs on a WRITE door, and a
#: 10,000-node pass in front of a customer's create is an outage with a report.
DEFAULT_BATCH = 250
#: The default number of measure→select→delete passes. A bound, not a target: a
#: pass that has not converged in this many rounds is a diagnosis for the operator.
DEFAULT_PASSES = 4


def make_room(
    graph: Any,
    *,
    target_mb: float,
    measure: Callable[[], Any],
    record_probe: Callable[[Candidate], bool],
    protected: Protected | None = None,
    pinned: Callable[[Candidate], bool] | None = None,
    folded: LedgerFold | None = None,
    now: datetime | None = None,
    tenant: str | None = None,
    batch: int = DEFAULT_BATCH,
    max_passes: int = DEFAULT_PASSES,
    hot_floor: float = 0.0,
    key_prop: str | None = None,
    dry_run: bool = True,
) -> MakeRoomReport:
    """Evict cold keys until the projection measures at or under *target_mb*.

    *measure* is a zero-arg callable returning a `graph_storage.GraphStorageReading`
    (typically ``lambda: measure_projection_storage(proj)``). It is called ONCE
    before the first pass and once after every pass, so the loop's exit condition
    is a measurement rather than an arithmetic hope — the node count is not bytes,
    and a projection whose nodes are fat does not shrink proportionally to a count.

    *record_probe* is the executor's per-node ordering constraint (`#10976`:
    *"Evicting a node whose only copy is the graph destroys it … A pass that
    cannot answer that must refuse, never sweep"*). It is REQUIRED, and a pass
    without one does not run.

    *dry_run* defaults to True, matching `cache_evictor.evict`. ⛔ A caller must opt
    into mutation explicitly; a make-room pass that deletes because it was called
    is the shape this repo refuses everywhere else.
    """
    report = MakeRoomReport(target_mb=float(target_mb))
    #: ⛔ THE FINAL READING'S OWN HEALTH, carried out of the loop. A failed
    #: measurement reports ``total_mb=0.0`` (``graph_storage._failed_reading``), so
    #: comparing that 0.0 against the target would turn a BROKEN INSTRUMENT into a
    #: PASS — "freed 120 MB" — and admit a write on a projection nobody measured.
    after_ok = False
    if record_probe is None:  # type: ignore[comparison-overlap]
        report.reason = "no record probe — refusing to evict anything"
        return report

    first = measure()
    report.before_mb = getattr(first, "total_mb", None)
    if not getattr(first, "ok", False):
        # ⛔ UNMEASURABLE IS A REFUSAL, not "assume we are under". A pass that
        # cannot read its own bound is the failure #10976's policy class exists
        # to prevent, and guessing "probably fine" here would delete nodes on a
        # graph whose size nobody knows.
        report.reason = f"unmeasurable: {getattr(first, 'error', None) or 'no reading'}"
        return report
    current = first
    after_ok = True
    if report.before_mb is not None and report.before_mb <= target_mb:
        report.after_mb = report.before_mb
        return report

    ledger = folded if folded is not None else fold()
    ranked = rank(ledger, now=now, tenant=tenant)
    report.considered = len(ranked)
    #: ⛔ NO SHAPE IS HELD BACK FOR BEING UNCLASSIFIED — an unclassified key is
    #: BOOSTED (:data:`UNCLASSIFIED_BOOSTER`) so it leaves LAST, which is
    #: protection by ORDER, not by refusal. This field therefore reports the thing
    #: that actually happened: unclassified keys that stayed resident because they
    #: are HOT (``heat > hot_floor``) — the ones a reader is using. The previous
    #: comment claimed the selector declined them, which it never did (review P2).
    report.skipped_unclassified = sum(
        1 for c in ranked if not c.classified and c.heat > hot_floor)

    attempted: set[tuple[str, str]] = set()
    for pass_no in range(1, max_passes + 1):
        chosen = select(ranked, batch=batch, protected=protected,
                        attempted=attempted, hot_floor=hot_floor)
        if not chosen:
            report.reason = (
                "no evictable candidates left: every remaining key is in the "
                "working set, already attempted, or pinned"
            )
            break
        report.passes = pass_no
        # ⛔ GROUPED BY KEY PROPERTY, not one batch-wide `key_prop`. A batch that
        # mixes `:Point` (keyed by `id`) with `:Source` (keyed by `url`) cannot be
        # deleted by one statement: `_delete_nodes` binds `n.{key_prop} = r.key`,
        # so a single property would silently match zero rows for the other
        # labels — a pass that reports "still over target" while deleting nothing.
        # The executor's contract stays one key property per call; the caller
        # supplies it per label.
        by_prop: dict[str, list[ScoredKey]] = {}
        for item in chosen:
            by_prop.setdefault(key_prop or key_prop_for(item.label), []).append(item)
        for prop, group in by_prop.items():
            outcome = evict_selected(
                graph,
                # ⛔ `population` CARRIES THE GRAPH LABEL (`Point`), NOT the
                # ledger family (`point`). It is the field a `record_probe` keys
                # its per-label record lookup on, and everywhere else this module
                # derives the label from the family precisely because they differ
                # (`graph_label`). Feeding the family asked the record for a
                # population that does not exist, so a correct probe answered
                # False for every candidate and the whole feature was a silent
                # no-op — fail-closed, but invisible (review P2).
                [Candidate(node_id=-1, key=c.key,
                           population=graph_label(c.label)) for c in group],
                record_probe=record_probe,
                key_prop=prop,
                pinned=pinned,
                resolve=_resolver(graph, group),
                dry_run=dry_run,
            )
            report.removed += len(getattr(outcome, "deleted", ()) or ())
            # ⛔ THE EXECUTOR'S OWN DIAGNOSIS IS CARRIED, not dropped. "held (the
            # record cannot serve it)" and "N unresolvable" need OPPOSITE operator
            # responses, and a bare "no candidates left" would send them to a
            # third. The verdict word and the reason travel together.
            verdict = getattr(outcome, "verdict", None)
            if verdict:
                report.errors.append(
                    f"pass {pass_no} [{prop}]: {verdict} — "
                    f"{(getattr(outcome, 'reason', '') or '').strip()}")
        for item in chosen:
            attempted.add((item.label, item.key))
        if dry_run:
            report.reason = "dry run: candidates selected, nothing deleted"
            break
        current = measure()
        after_ok = bool(getattr(current, "ok", False))
        if not after_ok:
            report.reason = (
                f"re-measurement failed after pass {pass_no}: "
                f"{getattr(current, 'error', None) or 'no reading'}"
            )
            break
        if current.total_mb is not None and current.total_mb <= target_mb:
            break

    #: ⛔ A FAILED RE-READ YIELDS NO FIGURE (see ``after_ok``): a broken instrument
    #: must not be able to report "freed N MB" and have a door act on it.
    report.after_mb = getattr(current, "total_mb", None) if after_ok else None
    # ⛔ THE MEASUREMENT DECIDES `ok`, not the route the loop took to get here: a
    # loop that ran out of CANDIDATES while already under the target succeeded,
    # and reporting that as a failure would send an operator to look for a
    # problem that does not exist.
    if after_ok and report.after_mb is not None and report.after_mb <= target_mb:
        report.reason = None
    elif report.reason is None:
        report.reason = (
            "still over target after the pass bound "
            f"({max_passes}); {report.removed} node(s) removed"
        )
    return report


def _resolver(graph: Any, chosen: Sequence[ScoredKey]) -> Callable[[Candidate], int | None]:
    """Resolve ``(label, key)`` to the graph's internal node id, once.

    ⛔ The policy ranks from the LEDGER, which knows keys but not internal ids
    (FalkorDB mints those, and reuses them after a delete). Resolving here, in one
    read per batch, keeps the identity proof in the executor honest: the id it
    binds the DELETE to is the id that key has NOW, and the executor still
    re-checks the key beside it.
    """
    from .graph_key_restore import _quote_identifier

    #: ⛔ KEYED ON THE GRAPH LABEL, matching `Candidate.population` as
    #: `make_room` builds it. Keyed on the FAMILY, the lookup silently missed
    #: every candidate ("Object" != "object") and the whole batch came back
    #: unresolvable — fail-closed, and completely invisible.
    by_pair = {(graph_label(c.label), c.key): c for c in chosen}

    def resolve(candidate: Candidate) -> int | None:
        item = by_pair.get((candidate.population, candidate.key or ""))
        if item is None or candidate.key is None:
            return None
        label = _quote_identifier(graph_label(item.label))
        # ⛔ The label's OWN key property, not a batch-wide default: `Source` keys
        # on `url`, so binding this to `id` would resolve nothing for it.
        quoted = _quote_identifier(key_prop_for(item.label))
        try:
            result = graph.query(
                f"MATCH (n:{label}) WHERE n.{quoted} = $key RETURN id(n) LIMIT 1",
                {"key": candidate.key},
            )
        except Exception:
            _logger.warning(
                "projection eviction: cannot resolve %s/%s to a node id",
                item.label, item.key, exc_info=True)
            return None
        rows = getattr(result, "result_set", None) or []
        if not rows:
            return None
        try:
            return int(rows[0][0])
        except (TypeError, ValueError):
            return None

    return resolve
