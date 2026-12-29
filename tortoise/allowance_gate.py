"""The per-DIMENSION allowance gate — the ruled storage/LLM dimensions (#5331).

**Why this module exists.** The plan's storage allowance was measured against the
node-count dimension: ``quota.enforce_org_limit`` counts NODES and refuses at
``max_points``. The owner ruled the customer-facing unit is **bytes** — storage in
MB/GB for Postgres, MB for the graph, and LLM usage in tokens for extraction
(``#4495``, ``#5331``) — and the shipped gate counts none of them. So the meter
and the gate disagree about what is being sold, which is why the capstone item
could not be measured (#9567 D11/D12).

**⛔ THIS MODULE GATES; IT DOES NOT PRICE.** It sets no allowance, no rate, no
tier boundary, no overage and no retention window. Every allowance value is the
owner's, and since ``#13084`` **one dimension is ARMED on every live path**:
``graph_storage``, at the tier's hot-window number, resolved from the artifact
(``product/pricing.json``) by ``quota.resolve_org_limits`` — solo 75 MB, pro
100 MB, team 600 MB (Option B, 2026-12-18). The other two dimensions remain
UNCONFIGURED (``postgres_storage`` is BLOCKED on scheduling
``postgres_residency_snapshot()``; ``capture_extraction`` has no resolved
allowance), and ``free``/``anon`` are **deliberately unarmed**
— a RECORDED DEPARTURE from the artifact, which carries ``0`` for them **by
decision** (``billing.storage._included_amounts_status``: *"Free/anon are the
exception: hot capacity 0 is **stated by the decision record**"*;
``docs/architecture/SEARCH-ARCHITECTURE.md`` §8 tabulates their window target as
``0``). A ``0`` cannot be armed as a cap: the gate refuses at
``used >= allowance``, so it would refuse the FIRST byte on a tier that still
grants a graph — hence ``zero_means_unarmed`` (only an exact ``0`` is the
unarmed sentinel; a negative is a fault, not an unset amount). An unarmed
dimension refuses nothing and keeps being metered — the ordering the storage
architecture requires (*"the meter must be wired into the gate before any
allowance is configured"*) — ``docs/architecture/STORAGE-ARCHITECTURE.md``,
§"The byte path".

**⚠️ "INERT" IS ABOUT WHAT IT REFUSES, NOT ABOUT WHAT IT READS (#9567 review
round 10).** Arming nothing means no dimension can be over its allowance — it does
NOT mean the gate is free. ``hosted_api._check_org_limit`` fills the missing keys
at the REST seam from ``quota.resolve_org_limits``, so every gated REST request
(``points``, ``documents``, ``sessions``) performs ONE control-plane read, and a
**fault** in that read is a ``QuotaCheckError`` → HTTP 500 **even with no allowance
configured**. ⚠️ "One read" is the SUPABASE shape: in registry/self-host mode the
same fill is an SDK construction plus a ``MATCH (t:Team {id:…})`` query
(``resolve_org_limits``'s registry arm → ``_make_sdk(namespace="registry")``), so
the per-request figure is larger there — it is an SDK open, not an HTTP GET
(#9567 review round 12, P2). Both substrates are disclosed rather than averaged:
this gate is inert about what it REFUSES on every substrate, but never about what
it READS, and a self-hosted deployment pays the bigger read. That is an over-block on our own bookkeeping fault, and the read
side of the ``#3981`` tension this module states below: the ruling forbids
refusing a paying org over a METERING fault, while a cap that serves past our
fault is a cap that can be evaded during an outage. We chose refuse-and-name it
for the read, so that a config read we cannot complete never degrades silently to
"unlimited" — the cost is that an outage of the orgs/Team read refuses gated
writes rather than serving them while nothing is armed. This is a DISCLOSED
judgement, not an oversight; the alternative (mirroring the carry into every REST
limits builder) is the drift ``#3874`` rules out, and the fix if the read ever
matters operationally is a short-TTL memo on the resolver — NOT a silent
"unlimited" on a failed read.

**⚠️ BUT A LOOKUP MISS IS NOT ONE OF THOSE FAULTS (#9567 review round 11).** The
read has THREE outcomes, not two, and only the middle one is ours to refuse:

* the resolver **resolves** the org → fill the missing keys;
* the resolver **faults** (control plane down, unreadable row, schema drift) →
  ``QuotaCheckError`` → HTTP 500, the disclosed judgement above;
* the resolver has **no record** for the org (``quota.OrgNotFoundError``) → the
  caller's already-authoritative dict is returned UNCHANGED, and the dimension
  stays at this module's declared default (an absent key is unconfigured =
  unlimited, ``#4051``).

The third case is a well-defined STATE, not a fault: a cap cannot be armed from a
record that does not exist, and refusing it made every gated REST door answer 500
for a tenant that had done nothing wrong — while the *same* absence read as
UNLIMITED on every door that skips this fill, i.e. one state with two answers
depending on the door. It also made the shipped tests that stub an org dict
(no registry row) go red against a behaviour change nothing wanted.

**⛔ ONE REGISTRY, NOT TWO (#1178).** The dimensions are NOT redeclared here.
``cost_dimensions.DIMENSIONS`` declares them (``graph_storage``,
``postgres_storage``, ``capture_extraction``); this module only states, per
declared dimension, **which resolved-limits key carries its allowance** and
**which meter reads its usage**. ``_dimension()`` resolves every entry against
that registry at import, so a renamed or removed dimension is a hard import
failure rather than a gate that silently stops gating. A test pins the same
invariant.

**⚠️ HOW AN ALLOWANCE REACHES THE GATE (the arming seam).** The gate reads the
limits dict it is GIVEN, so a key a surface never carried is not a warning — it
is UNLIMITED. Three carriers close that on every surface, and the two that
enumerate from :data:`ALLOWANCE_KEYS` do so generically:

* ``hosted_api._check_org_limit`` (the ONE REST convergence point) fills any key
  the lane's hand-assembled dict is missing from ``quota.resolve_org_limits`` —
  the ONE resolver allowed to emit an allowance (#3874's rule: *"there is ONE
  resolver, so the two cannot drift"*).
* ``mcp_server._enforce_quota`` (the pre-write gate for every ``_quota_gated``
  MCP tool) does the same fill, because the MCP lane's ContextVar carries none
  of the three in Supabase mode (``mcp_auth`` sets ``limits = org``, the
  ``resolve_api_key`` dict, which has no allowance column). Without it, arming
  in the resolver would REFUSE on REST and SERVE WITHOUT LIMIT on ~19 MCP
  points/documents tools — the same fail-open, one surface short (#9567 review
  round 15).
* the MCP capture BRIDGE (``mcp_server.tortoise_session_capture``) carries them
  out of the resolved limits dict it already holds.

So arming an allowance in the resolver reaches BOTH lanes with no second edit,
instead of refusing on one while the other silently serves past it. The REST
fill runs in ``_check_org_limit``, which REST doors must call OFF the event
loop — it is one control-plane round-trip per gated request, not a dict lookup
(#9567 review round 10).

**Four outcomes per configured dimension, and only four:**

* **under the allowance** → allowed (the write proceeds);
* **at/over the allowance** → ``QuotaExceededError``, naming the dimension, with
  ``used``/``limit`` in the dimension's own unit and the meter's honesty attached
  (a sampling estimate must not be presented as exact);
* **at an estimate's cap but not past its hard stop** → WARN, and ALLOW the
  write. A dimension may declare a :class:`CapBand` wider than ``(1.0, 1.0)``,
  which is what ``graph_storage`` does (warn at 1.0x the cap, refuse at 1.5x when
  the dispersion is unmeasured, or from the observed minimum once the reading
  carries several repeats): an estimate must never be the sole cause of a hard
  refusal, so it warns at the cap and refuses only once the reading is past the
  point where sampling noise could explain the gap. Every
  exact-reading dimension keeps ``(1.0, 1.0)``, i.e. its behaviour is unchanged;
* **configured, but the meter yields NO READING** (never measured, measurement
  error, or a reading older than the dimension's stated bound) → **depends on the
  dimension's declaration, never on the accident of who wrote the reader**:

  - **default-deny** (``unmeasured_is_unarmed`` NOT declared) →
    ``QuotaCheckError``. Never a silent pass — the #686 fail-closed posture, and
    never a bare exception escaping as an unmapped 500 (the #4051 lesson).
  - **unarmed-but-loud** (declared, and ``graph_storage`` is the one dimension
    that does) → **the write is SERVED and the cap does not bind**, with an
    operator signal (a throttled ERROR under
    :data:`UNMEASURED_UNARMED_WARNING`, a counter, and a durable
    ``ALLOWANCE_CAP_UNENFORCEABLE`` incident for the reasons that mean OUR
    plumbing failed). ⛔ This is not a widened fail-open: it is the resolution of
    #13102 P0-1, where an armed cap whose only writer is a DEFAULT-OFF scheduled
    sweep refused every gated write of a brand-new paid tenant (a 500 on the
    onboarding demo's first point) and every tenant the sweep had stopped
    reaching. The row is created by that sweep, so refusing the write can never
    make it appear — a deadlock, and ``#3981``'s owner ruling (PROCEED AND ALERT,
    no new user-facing refusal over our own bookkeeping state) forbids it. The
    cost is stated where it is declared: **under-enforcement**, the safe
    direction, until the gauge reports (``#9559`` wires it).

An UNCONFIGURED dimension (key absent) is UNLIMITED by construction: no invented
cap, and the dimension keeps being METERED by its own writer — an unset allowance
never disables measurement. A key that is PRESENT with ``None`` is also
unlimited, but the meter is still READ (and a broken meter logged, not raised), so
"unlimited" cannot be used to stop measuring a dimension.

**Units are the meter's own; nothing is converted.** ``graph_storage`` is
denominated in MB because that is what the byte meter publishes
(``graph_storage_mb``), and converting it to a byte allowance would force a
MiB-vs-decimal-MB factor — the error class ``STORAGE-ARCHITECTURE.md`` records as
costing 3.77× on the per-node figures. ``capture_extraction`` is in tokens;
``postgres_storage`` is in bytes, which is #5331's own ruled base (*"the unit is
bytes"* — MB/GB for Postgres and MB for the graph are byte multiples and are a
PRESENTATION decision, not a second unit). The ``unit`` of every entry is READ
from the declared row (``cost_dimensions.by_name(...).unit``), never restated
here — two copies of a unit is how a unit factor goes wrong.

**⚠️ WHICH DOORS ARE GATED (per dimension, declared — not one global set).** The
gate runs inside ``quota.enforce_org_limit``, the seam REST and MCP share. Each
entry names the resources whose operation can move ITS meter: the storage
dimensions are gated on the write doors (``points``/``documents``), and
``capture_extraction`` on ``sessions`` ONLY — the capture lane
(``hosted_api._capture_session_impl``) reaches ``quota.enforce_capture_limits``
(via ``_check_capture_limits``, #10133) and that is the only door that SPENDS
extraction tokens. A key
mint (``api_keys``), a seat (``users``) or a graph create (``graphs``) moves no
meter, so gating them would refuse an operation that cannot cross the cap — the
cap that blocks a fix, which this module refuses to build.

⛔ **``graph_storage`` IS ALSO ON ``sessions`` (#13134), AND THAT IS THE FOLD'S
DOOR, NOT A REFUSAL.** The capture lane writes graph bytes — the ``:Session``
MERGE, the episodic turn ``:Point``s, the redaction counters — so leaving it off
this dimension's door set was a BYPASS: an over-cap tenant could keep growing
the resident graph through capture while its ``points``/``documents`` doors
refused (measured on the gate: the same over-cap reading raises on ``points``
and returns untouched on ``sessions``). Widening the door set does NOT mean
refusing the capture — the owner ruling of 2026-11-23 (relayed on #13134 from
#13989) is that *"the product doesn't refuse on ram alone … the excess is moved
off the projection"*. So the capture door declares ``truth_carried=True`` where
the record holds the capture's turns (``record_writer.record_holds_turns`` —
measured, not assumed: the ``SessionRecorded`` append precedes the ``:Session``
MERGE and the turn carrier precedes the fold), and an over-cap reading becomes a
:class:`CacheFoldDenial` the capture writer consumes: the record takes the
capture and the CACHE declines it. Where the record cannot hold the turns — an
unarmed DSN, a scratch journal, no tenant, an open breaker — the graph IS their
only durable copy, ``truth_carried`` is not claimed, and the refusal is
unchanged. That is the two-armed rule #13829 states, applied to this door.

⚠️ **BOUNDARY 3 — a failed meter WRITE looks like an empty window.**
``record_capture_usage`` swallows a write failure (the capture is served, #3981)
and records ``drop_class="increment_write_unconfirmed"``; no ledger row is
created, so ``get_capture_usage`` answers ``"absent"`` — which this dimension
admits as a real zero. During such an outage the allowance reads a genuine zero
and the tenant keeps spending, i.e. the write-side mirror of the read fault this
module refuses on. ``get_unmetered_increments`` cannot close it as-is (it is
org-CUMULATIVE with no window, so gating on it would refuse forever after one past
drop); closing it needs a WINDOW-scoped drop counter, which is a follow-up tracked
by #10776 and declared here rather than left to be discovered.

⚠️ **BOUNDARY 4 — WHERE the carry runs (no lock, its own lane).** The fill above
is a network read, so it must not be submitted to a pool (or a LOCK) that
belongs to a different substrate, and it must not be held under a per-org
mutex. These doors satisfy both: the
``points`` doors run it through ``hosted_api._check_org_limit_off_loop``
(Supabase → the
control-plane pool, self-host → the graph pool, because the registry IS the
graph connection), the capture door runs it through the SAME substrate split
(``_check_capture_limits_off_loop``, ``check_capture_limits`` — the gate is
``quota.enforce_capture_limits`` since #10133 removed the vacuous ``sessions``
proxy; it used to run the whole check on a bare worker thread, which put a
control-plane read on the loop's default executor; main-repair 2026-11-04),
and ``POST /v1/sessions/commit`` runs the carry in the HANDLER, before its
per-graph commit lock is taken, handing the stamped dict down (review round 13
— held inside that lock, a control-plane stall was a network wait every other
commit for the org queued behind, since #9567 made that in-lock gate perform
this read). TWO doors do NOT, and both are named so neither is inherited
silently. The first is the declared exception: ``/v1/demo`` runs the check
inside its own per-org seed lock, deliberately, because the idempotent
``existing`` short-circuit must come BEFORE the read — a re-seed of an
already-seeded org must not pay a control-plane read, and the lock is held only
once per org's first seed. The second is a declared GAP: the ``documents``
door never reached this seam at all — it calls ``enforce_org_limit(limits,
"documents", …)`` directly on a limits dict ``_run_docs_indexing`` resolved
INLINE on the event loop, which is the on-loop read this whole boundary exists
to prevent. It is pre-existing, it is filed as #10946, and it is named here
because this sentence used to claim it as satisfied (main-repair 2026-11-04,
review cycle 3). Any NEW gated door has to make this choice explicitly;
inheriting whichever pool or lock the rest of its work uses is how
review round 12 (a PostgREST read on the graph pool) and round 13 (the same
read inside the commit lock) both happened.

⚠️ **RESIDUAL, named rather than hidden:** the ``sessions`` allowance door is
``quota.enforce_capture_limits`` in ``hosted_api._capture_session_impl`` (#10133;
it replaced ``_check_org_limit(org, "sessions")``), and it runs unconditionally —
including the store-only lanes (keyless #3892 and
extraction-disabled #4258, both CLOSED) and replays, which make no provider call and cannot
move the token meter. So an exhausted token allowance would also refuse a
zero-token capture on that one door. Narrowing it needs the check moved into the
branch that actually extracts, which is a change INSIDE that handler and a
follow-up (tracked by #10776, with #3892/#4258 above now closed); it is stated here
so the boundary is a known one rather than a surprise at arming time.
"""
from __future__ import annotations

import contextlib
import logging
import math
import os
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from .cost_dimensions import by_name as _declared_dimension
from .pricing import tier_display_name as _tier_display_name
from .quota import (
    OrgNotFoundError,
    QuotaCheckError,
    limit_refusal,
)

_logger = logging.getLogger(__name__)


def _auto_eviction_active() -> bool:
    """Are background cold-node evictions actually armed and ordered?

    Fail-soft False: refusal copy may only promise automatic eviction when the
    eviction hook is armed, the sanctioned usage signal is enabled, AND the
    live graph-storage meter is in force — with `TORTOISE_LIVE_GRAPH_METER=0`
    the gate reads the durable ledger, which eviction cannot move.
    """
    try:
        from . import projection_eviction, usage_signal

        return bool(projection_eviction.eviction_armed()
                    and usage_signal.enabled()
                    and meter_is_live())
    except Exception:
        return False

__all__ = [
    "ALLOWANCE_GATED_RESOURCES",
    "ALLOWANCE_KEYS",
    "AT_CAP_WARNING",
    "BLOCKED",
    "DIMENSIONS",
    "HARD_STOP_MULTIPLE",
    "RELEASE_CHECKED",
    "RELEASE_CONDITIONS",
    "UNMEASURED_UNARMED_WARNING",
    "AllowanceDimension",
    "CacheFoldDenial",
    "CapBand",
    "MeterReading",
    "cache_fold_denial",
    "cache_fold_denial_scope",
    "carry_allowance_keys",
    "carry_resolved_allowances",
    "clear_cache_fold_denial",
    "discard_published_cache_fold_denial",
    "enforce_allowances",
    "make_live_graph_storage_meter",
    "meter_is_live",
    "read_dimension",
    "reset_signal_state_for_tests",
    "restore_published_cache_fold_denial",
    "unarmed_served_counts",
]

#: The stated bound on how old a GAUGE reading may be and still be enforced.
#: It is an EVIDENCE-AGE bound, not an allowance: a stale gauge describes a graph
#: that no longer exists, so enforcing it would decide from a number we cannot
#: defend. 24 h is chosen because the graph meter is a periodic estimate, not a
#: per-write figure — and it is overridable by the caller passing its own
#: ``meters``/by configuring the dimension, never by an implicit default cap.
STALE_AFTER_SECONDS = 24 * 60 * 60

#: The MINIMUM DEADBAND an ESTIMATED reading is held to (#13084): the gate WARNS
#: at the cap and hard-refuses only at this multiple of it. Declared once here so
#: the declaration and this module's own docstring cannot disagree; a dimension
#: with an EXACT reading keeps ``1.0`` (see :class:`CapBand`).
#:
#: ⛔ IT IS A POLICY MARGIN, NOT A MEASURED ERROR (#13102 P1-2). An earlier
#: version of this comment justified 1.5 with "the graph meter's own reported
#: spread is a few percent" — a figure **this gate never read**: the ledger
#: carries ``graph_storage_spread_mb``/``graph_storage_repeats``, but the gate did
#: not consume them, and the production writer calls the projection WITHOUT
#: repeats, so the recorded spread is ``0.0`` by construction on a real tenant.
#: So 1.5 is what we DECLARE for the case the gate cannot measure — a reading half
#: again past the cap is a magnitude a sampling wobble should not explain — and
#: where the ledger DOES carry measured repeats (``repeats >= 2``) the stop is
#: derived from the reading's own observed minimum instead: :func:`_hard_stop` is
#: the only place the two are combined, and the refusal always says which one it
#: rests on.
HARD_STOP_MULTIPLE = 1.5

#: The phrase the at-cap WARNING carries, so a test pins the SIGNAL rather than
#: the wording of a sentence that will be reworded.
AT_CAP_WARNING = "allowance at cap"

#: The phrase the UNMEASURED-BUT-SERVED signal carries (#13102 P0-1), for the same
#: reason as ``AT_CAP_WARNING``: an operator greps for ONE string, and a reworded
#: sentence must not silently retire the signal.
UNMEASURED_UNARMED_WARNING = "allowance unmeasured (cap unarmed, write served)"

#: How often the same ``(org, dimension)`` may emit the at-cap or unmeasured
#: signal. Both sit on the hot write path: the band is entered by EVERY gated
#: write while a tenant sits between its cap and its hard stop, so an unthrottled
#: WARN is one log line per point write (#13102 P2). The interval is far shorter
#: than any operator's attention span and far longer than a burst.
SIGNAL_INTERVAL_SECONDS = 60 * 60

#: A configured dimension whose meter does NOT exist is BLOCKED, never faked.
BLOCKED = "blocked"

#: ── A BLOCK IS A CLAIM ABOUT THE TREE, SO IT CARRIES ITS OWN RELEASE ─────────
#: Every BLOCKED dimension declares the conditions that would LIFT the block, as
#: machine-readable tokens (:data:`RELEASE_CONDITIONS` names each one). The point
#: is that a block stops being an unrevalidated past decision:
#:
#: * a condition whose EVIDENCE is satisfied must not still be cited as the
#:   obstacle — `tests/test_9559_blocked_release_conditions.py` evaluates every
#:   token against the artifact it names and REDs when a satisfied condition is
#:   quoted in a live ``blocked_reason``;
#: * a block whose conditions have ALL fired REDs with "lift it" rather than
#:   holding a dimension blocked forever on grounds that no longer exist.
#:
#: Why this exists: ``postgres_storage``'s block cited *"no per-org byte meter …
#: BLOCKED until a per-org attribution exists"* and kept saying so after #12762
#: landed that attribution — the ONE registry (:mod:`cost_dimensions`) declares
#: it ``MEASURED`` with an explicit ``OVERRIDES:`` of the very sentence the block
#: repeated. Nothing re-read the block, so five separate lanes re-derived the
#: same falsified premise. A block is a claim: this makes it a CHECKED claim.
#:
#: Tokens are declared here as strings rather than as predicates so production
#: pays nothing for them: the predicates live in the test that revalidates them
#: on every PR, and an UNKNOWN token (a typo, a renamed condition) is a hard
#: failure there rather than a condition that silently never fires.
RELEASE_CONDITIONS: dict[str, str] = {
    "per_org_postgres_attribution": (
        "a per-org Postgres BYTE attribution exists that is a measurement and "
        "not an allocation (evidence: ``postgres_bytes.PerOrgPostgresBytes.for_org`` "
        "+ the ``measured`` attribution in ``cost_dimensions``, #12762)"),
    "postgres_residency_gauge": (
        "a per-org RESIDENCY gauge this gate can afford on a WRITE PATH exists "
        "— neither shipped reader is one: the audit is a whole-table "
        "aggregation with a per-row TOAST lookup plus a second pass over the "
        "TOAST relation, and the ledger reader is the window ADDEND, not the "
        "stored footprint"),
    "storage_included_amounts_confirmed": (
        "the included storage amounts are OWNER-CONFIRMED rather than "
        "the derived defaults of record (``product/pricing.json`` "
        "``_included_amounts_status``)"),
    "postgres_residency_snapshot_scheduled": (
        "``postgres_residency_snapshot()`` runs on a schedule so "
        "``org_postgres_residency`` is populated before arming; an empty table "
        "reads as UNREPORTED (fail-closed) rather than zero bytes"),
    "vector_index_measurable": (
        "the HNSW vector index is measurable (evidence: "
        "``graph_storage.PRECISION_NOTE`` no longer forbids capping FOR THAT "
        "REASON). ⛔ NECESSARY, NOT SUFFICIENT: a cap also needs "
        "``per_graph_overhead_attributed``, because an EMPTY graph reads ~346 KiB "
        "while renting ~1.46 MB — clearing only this one would arm a cap a "
        "tenant steps around by spreading storage over near-empty graphs"),
    "per_graph_overhead_attributed": (
        "the per-graph OVERHEAD is attributed to the graph that causes it, so a "
        "cap on the graph reading cannot be side-stepped by spreading storage "
        "over many graphs (evidence: ``graph_storage.EXCLUDED_OVERHEAD`` no "
        "longer excludes per-graph overhead, and combining readings CHARGES it "
        "per graph rather than reporting a zero-cost empty graph)"),
}


class _Absent:
    """The meter's answer for "there is no row YET" — distinct from ``None``.

    ``None`` means the meter could not produce a figure (a failure); this is the
    reader's CERTAIN "nothing has been recorded yet" — a successful read that
    found no row, which is not the same claim as "the figure is zero". The two
    must not share a value: flattening them is either a fail-open (a broken
    meter read as zero) or a deadlock (a fresh window refused forever).

    ⛔ WHAT IT MEANS IS THE DIMENSION'S TO DECLARE, and the two declarations are
    different claims (#13102 F3): for a cumulative FLOW it is a certain zero
    (nobody has started the window), while for a GAUGE whose row is written by a
    separate, scheduled job it is a deliberate UNDER-enforcement — the tenant is
    served while its true residency is unknown, because a gauge cannot promise
    that an absent row means zero bytes (`graph_storage`, whose declaration says
    so in as many words). Only a dimension that declares ``absent_is_zero`` may
    consume this as a zero; every other dimension still refuses on it.
    """

    def __repr__(self) -> str:  # pragma: no cover - diagnostics only
        return "<no usage yet>"


ABSENT = _Absent()


@dataclass(frozen=True)
class MeterReading:
    """One meter's answer for one org. The unit is the DIMENSION's unit.

    ``estimated``/``note`` carry the instrument's honesty so a refusal built on
    a sampling estimate cannot read as exact (the graph meter's own contract).
    ``measured_at`` is the ISO instant the reading describes, when the instrument
    records one; ``None`` means the instrument has no age, not that it is fresh.

    ``low``/``spread``/``repeats`` are the estimate's own DISPERSION, when the
    instrument measured one (#13102 P1-2). All three are ``None`` when it is **not
    a measurement** — a single repeat has no dispersion to report, so a ``0.0``
    recorded by a one-repeat writer is absence, not precision. ``low`` is the
    OBSERVED MINIMUM and it is what the widened refusal rests on: ``used`` is the
    MEDIAN of the repeats, not their midpoint, so the observed minimum is NOT
    ``used - spread / 2`` and the gate must not compute it that way (measured
    counterexample: repeats ``[50, 200, 201]`` give used 200 / spread 151, where
    the half-spread would say 124.5 while the observed low end is 50).
    """

    used: float
    measured_at: str | None = None
    estimated: bool = False
    note: str | None = None
    spread: float | None = None
    repeats: int | None = None
    low: float | None = None
    #: #15822 — the per-GRAPH attribution of ``used`` (graph name -> MB), when
    #: the meter measured the live graphs individually. ⛔ It is ATTRIBUTION, not
    #: a second allowance: #11758 keeps the ``graph_storage`` cap PER-ACCOUNT, so
    #: nothing may enforce a per-graph row of this map. ``None`` means the meter
    #: could not attribute (the durable ledger meter cannot — it stores one
    #: org-wide gauge).
    per_graph_mb: Mapping[str, float] | None = None


@dataclass(frozen=True)
class CapBand:
    """WHERE an estimated reading may hard-refuse — the deadband (#13084).

    ``warn_at``/``refuse_at`` are MULTIPLES of the dimension's allowance, not
    absolute figures, so one declaration serves every tier. The default
    ``(1.0, 1.0)`` reproduces the pre-existing rule exactly (``used >= limit``
    refuses, nothing warns) for every dimension whose reading is EXACT — this
    band only changes behaviour where a dimension opts into a wider one.

    A dimension widens it when its reading is an ESTIMATE: an estimate must not
    be the sole cause of a hard refusal, so it warns at the cap and refuses only
    once the reading is far enough past it that sampling noise cannot explain
    the gap. The dimension that does this states its own numbers and the
    measurement behind them (see ``graph_storage`` below).
    """

    warn_at: float = 1.0
    refuse_at: float = 1.0


@dataclass(frozen=True)
class AllowanceDimension:
    """One DECLARED cost dimension, as the allowance gate sees it.

    ``dimension`` must name a row in ``cost_dimensions.DIMENSIONS`` — verified at
    import. ``limit_key`` is the key in the RESOLVED limits dict (the same dict
    ``quota.enforce_org_limit`` already receives), and its absence is what makes
    the dimension unlimited. ``meter`` is ``None`` for a dimension with no
    per-org meter plumbed: ``blocked_reason`` then states exactly what is
    missing, and configuring such a dimension REFUSES (fail closed) rather than
    passing on a figure nobody measured.
    """

    dimension: str
    limit_key: str
    unit: str
    meter: Callable[[str], MeterReading | None] | None = None
    stale_after_seconds: int | None = None
    blocked_reason: str | None = None
    resources: frozenset[str] = frozenset({"points", "documents"})
    #: Whether "no ledger row yet" is a real ZERO or NO reading. It differs by
    #: dimension KIND, and getting it wrong in EITHER direction is a defect:
    #: a cumulative FLOW for a window that has just begun is zero-by-construction
    #: (nobody has captured), while a GAUGE's absence means nobody has MEASURED.
    #: Both must be served, for the same reason — the row is created by a
    #: scheduled writer, never by the operation being refused, so refusing can
    #: never make the row appear. A GAUGE that declares nothing stays strict
    #: (refuse), which is what keeps a missing reading a refusal for every
    #: dimension whose writer is reliably running.
    absent_is_zero: bool = False
    #: Where an ESTIMATED reading may hard-refuse (see :class:`CapBand`).
    cap_band: CapBand = CapBand()
    #: Whether NO READING (or one older than the bound) leaves the dimension
    #: UNARMED-BUT-LOUD instead of refusing the write (#13102 P0-1).
    #:
    #: ⛔ DEFAULT-DENY, and deliberately so: a dimension that does not declare
    #: this keeps the fail-closed posture (#686) — no reading is a refusal. Only a
    #: dimension whose figure is a GAUGE written by a SCHEDULED job may declare it,
    #: because there the absence is OURS, not the tenant's: the row is created by a
    #: sweep, so refusing the write can never make the row appear, and the
    #: customer-facing refusal would be a permanent 500 on every gated door for
    #: every tenant the sweep has not reached (#3981's owner ruling: PROCEED AND
    #: ALERT, no new user-facing refusal over our own bookkeeping state).
    #:
    #: What it costs is stated where it is declared: the cap does not bind until
    #: the gauge reports — under-enforcement, the safe direction — and the signal
    #: (:data:`UNMEASURED_UNARMED_WARNING` + the counter + a durable operator
    #: incident for the states that mean our plumbing failed) is what keeps it
    #: from being silent.
    unmeasured_is_unarmed: bool = False
    #: Whether a non-positive allowance means UNARMED rather than "a cap of
    #: zero". Only a dimension whose artifact records an UNSET amount as ``0``
    #: may declare this — ``used >= 0`` is true at every reading, so arming a
    #: zero would refuse the first byte on a tier that still allows the resource.
    zero_means_unarmed: bool = False
    #: The conditions that would LIFT :attr:`blocked_reason`, as tokens into
    #: :data:`RELEASE_CONDITIONS`. Required (non-empty) on every BLOCKED
    #: dimension and rejected on an unblocked one: a block that cannot name what
    #: would end it is an opinion, and one that lists conditions it no longer
    #: waits on is the staleness this field exists to expose. Revalidated by
    #: ``tests/test_9559_blocked_release_conditions.py``, not by production.
    release: tuple[str, ...] = ()
    #: Whether this dimension measures a store DERIVED from the record, so that
    #: its cap must degrade that store instead of refusing the truth (#13829).
    #:
    #: ⛔ DEFAULT-DENY, like every other widening here. ``False`` means "a write
    #: refused by this dimension is a write the tenant did not get", which is the
    #: correct reading of a dimension measuring the layer the door writes.
    #: ``True`` claims something specific and testable: this dimension's meter
    #: describes a store that ``docs/architecture/STORAGE-ARCHITECTURE.md`` §2.0
    #: calls a **derived hot cache** — one whose loss "loses nothing" recoverable
    #: from the record (§3). A cap on such a store cannot bound the truth, so
    #: refusing the truth to protect it is the inversion #13526 measured.
    #:
    #: What the declaration BUYS is only the two-armed enforcement below: on a
    #: door that has DECLARED its write is truth-carried (``truth_carried=True``),
    #: an over-cap reading is published as a :class:`CacheFoldDenial` for the
    #: chokepoint to consume, and the write is served. On every other door —
    #: including every door that has not been proven to reach the record — the
    #: refusal is unchanged, because there the derived store may be the only
    #: durable copy and failing the write is then the correct behaviour.
    #:
    #: ⛔ It does NOT move ``postgres_storage``, and must not: that dimension
    #: measures the SYSTEM OF RECORD, i.e. the layer those doors actually write,
    #: so its refusal is about the thing being refused. (Its gauge is the open
    #: seam on #13526 and is deliberately untouched here.)
    derived_layer: bool = False
    #: Whether a caller-supplied ``make_room`` may be attempted before this
    #: dimension's refusal (#13989).
    #:
    #: ⛔ DEFAULT-DENY, and it is the narrowest widening in this block: the hook
    #: can only ever REDUCE a measured figure by MOVING data off the store being
    #: metered, and it runs only on a dimension whose store is a DERIVED cache
    #: (the record holds the truth). A dimension measuring the system of record
    #: must never declare it — "make room" there would mean deleting records.
    #:
    #: What it buys: a projection over its budget gets one bounded pass that
    #: evicts by USAGE recency (with the Object/Subject/Source booster) and then
    #: RE-MEASURES, so the write is admitted because the projection actually fits
    #: rather than because a threshold was raised. If the pass cannot get under
    #: the stop, enforcement proceeds exactly as it does today.
    evictable_by_policy: bool = False

    @property
    def blocked(self) -> bool:
        """True when this dimension MUST NOT be enforced, and why is recorded.

        ``blocked_reason`` is the whole state: a dimension can carry a working
        meter and still be BLOCKED — ``postgres_storage`` is (no per-org byte
        meter exists, and a per-org split would be an ALLOCATION, not a
        measurement). ``graph_storage`` was in this state until #13084 and is
        now ARMED at the tier number, with the estimate's one-directional error
        handled by its ``cap_band`` rather than by a block. The reason is what
        the refusal shows, so it cannot be a note beside the state.
        """
        return self.blocked_reason is not None


# ── the meters: adapters onto the instruments that already exist ────────────
#
# Neither adapter raises: a meter is FAIL-SOFT by its own contract
# (``graph_storage``'s docstring: "FAIL-SOFT … never raise"; the metering readers
# degrade to a zero view, #923). The fail-CLOSED half is the GATE's, and it lives
# in ``_enforce_dimension`` below: a meter that cannot answer returns ``None``,
# and ``None`` is refused. A meter that raised would make the gate's refusal
# depend on an exception rather than on "no reading", which is the distinction
# D12 measures.


class MeterUnavailable(RuntimeError):
    """A meter that has NO reading for a reason worth naming.

    ``None`` means "no reading" with nothing more to say (a dimension nobody has
    measured yet). This carries the ones that DO have something to say — chiefly
    that the fault is OURS (an unresolvable metering window, a store error), which
    a refusal must not present to the tenant as their usage. It is still a
    REFUSAL (fail closed, #686), and it is LOGGED AT ERROR with the org and the
    reason: the durable disclosure needs its own ``served=False`` surface and
    drop class on #10776 — reusing the swallow-site reporter would assert the
    opposite of what happened — and that is a follow-up, not something this gate
    may fake.

    ⛔ ``reason`` IS A MESSAGE-FREE TOKEN (#13102 P0-1), because the operator
    incident's body is durable and create-once: a free-text sentence would freeze
    one call site's wording as the permanent description of the incident, and the
    operator triages on the token. It is the reader's own vocabulary
    (``unmeasured_reason``) where the reader has one, and a gate-local token for
    the states the reader cannot name (a figure that is present but unusable, a
    meter that raised, a non-reading return).
    """

    def __init__(self, message: str, *, reason: str = "meter_error") -> None:
        super().__init__(message)
        self.reason = reason


#: The reasons ``metering.get_graph_storage_reading`` names for a row that exists
#: but is unusable. They pass through to the operator incident VERBATIM so the
#: durable body says which fault it was; anything else is reported as
#: ``unknown_reason`` (never as ``absent``, and never as free text — the incident
#: body is create-once and durable).
_READER_FAULT_REASONS = frozenset({"unreported", "read_error", "period_error"})


def _graph_storage_mb(org_id: str) -> MeterReading | None:
    """The org's last graph-storage GAUGE, in MB (#5331 unit 2).

    ``get_graph_storage_reading`` never raises: a degraded read is
    indistinguishable from "never measured" in its TIMESTAMP, and the gate must
    not treat them alike. Since #13084 is a CAP INPUT, the reader also publishes
    ``unmeasured_reason`` and this meter consumes it with DEFAULT-DENY — the same
    rule ``_extraction_tokens`` applies to its own reader (#13102):

    * ``"absent"`` — the read SUCCEEDED and NO row exists for the window — is
      the meter's ``ABSENT``, the one state a dimension may consume as a fact
      rather than refuse (``graph_storage`` declares ``absent_is_zero``).
    * **every other reason** — ``"unreported"`` (a row with no age), —
      ``"read_error"``, ``"period_error"``, and any value this gate has never
      seen — is NO READING. Whether that REFUSES is the DIMENSION's declaration
      (``unmeasured_is_unarmed``): this meter never decides it, it only reports
      the state truly. Folding an unknown reason into "absent" would disarm a
      configured allowance the day the reader grows a reason.

    ⛔ A FIGURE IS REQUIRED, AND IT MUST BE FINITE (#13102 P2). The old line read
    ``float(reading.get("graph_storage_mb") or 0.0)``, so a row that carried a
    valid timestamp and a NULL figure became ``0 MB`` — the exact fail-open
    ``absent_is_zero=False`` exists to stop, one field narrower. A null, a
    non-numeric and a NaN/inf figure are all NO READING here.

    ⛔ THE SPREAD IS CARRIED, AND ONLY WHEN IT IS MEASURED (#13102 P1-2). The
    ledger records ``graph_storage_spread_mb`` and ``graph_storage_repeats``, but
    a ONE-repeat write records ``0.0`` — which is not a precision claim, it is
    the absence of one. So ``spread`` is published only when ``repeats >= 2``.
    """
    from .metering import get_graph_storage_reading

    reading = get_graph_storage_reading(org_id)
    measured_at = reading.get("graph_storage_measured_at")
    reason = reading.get("unmeasured_reason")
    if not measured_at:
        # NO AGE = NO READING, unless the reader NAMES the absence itself (the
        # one state that is an ANSWER rather than a fault — see this function's
        # docstring). A present row without an age cannot prove freshness, and a
        # 0 MB figure would compare as "under the cap" and pass silently.
        if reason == "absent":
            return ABSENT
        # ⛔ THE REASON IS CARRIED OUT, not folded into a bare ``None`` (#13102
        # P0-1): the operator incident names the CAUSE, so the gate's counter and
        # its durable body can distinguish a store fault from an unageable row
        # from a reason this gate has never seen — and DEFAULT-DENY stays the
        # rule for the token itself (an unrecognised reason is reported as
        # ``unknown_reason`` and is never read as ``absent``).
        raise MeterUnavailable(
            f"graph storage has no usable reading (reason={reason!r})",
            reason=str(reason) if reason in _READER_FAULT_REASONS
            else "unknown_reason")
    figure = reading.get("graph_storage_mb")
    try:
        used = float(figure)
    except (TypeError, ValueError):
        # A timestamp with no figure is not a reading of zero bytes.
        raise MeterUnavailable(
            f"graph storage reading carries no usable figure ({figure!r})",
            reason="missing_figure") from None
    if not math.isfinite(used):
        raise MeterUnavailable(
            f"graph storage reading is not finite ({used!r})",
            reason="missing_figure")
    return MeterReading(
        used=used,
        measured_at=str(measured_at),
        estimated=True,
        spread=_measured_spread(reading, used),
        repeats=_repeat_count(reading),
        low=_measured_low(reading, used),
        # The note travels into the refusal, so it names the direction of the
        # error as well as its size — and, since #13102 P1-3, it also says out
        # loud that the direction is a LOWER BOUND only UP TO the sampling error,
        # which is the part the earlier wording claimed away: systematic
        # exclusions all remove bytes, but a SAMPLING estimate wobbles both ways
        # (``SEARCH-ARCHITECTURE.md`` §8 says so of this same instrument). It also
        # says what was excluded, because a reader who sees only the number
        # cannot otherwise know the largest resident component was invisible.
        note=("measured with GRAPH.MEMORY USAGE, a SAMPLES-based ESTIMATE that "
              "EXCLUDES per-graph/Redis overhead AND the HNSW vector index "
              "(~2x low on the total, 8.5x-21.7x low on the index share), so "
              "the real figure is AT LEAST this one UP TO this estimate's "
              "sampling error (which is UNMEASURED when the reading comes from "
              "a single sample); it is not invoice-grade, AND it is the SUM "
              "across every graph in the account, so a retired or unused graph's "
              "bytes count against the working set of the one being written "
              "(#13989 — per-graph attribution is not on the ledger yet)"),
    )


def _repeat_count(reading: Mapping[str, Any]) -> int | None:
    """How many repeats produced the recorded spread, or ``None`` if unknown."""
    try:
        repeats = int(reading.get("graph_storage_repeats") or 0)
    except (TypeError, ValueError):
        return None
    return repeats if repeats > 0 else None


def _dispersion(reading: Mapping[str, Any], used: float
                ) -> tuple[float | None, float | None]:
    """``(spread, low)`` — the reading's measured range, or ``(None, None)``.

    ⛔ ONE SOURCE, VALIDATED ONCE (#13102 verification pass). ``low`` and
    ``spread`` used to be two independent readers, so a row with a usable minimum
    and an unusable spread could yield a reading whose minimum the gate acted on
    but whose spread the refusal could not render — a formatter crash on the
    refusal path. The pair now comes from here or not at all, and every value is
    finite, non-negative, and consistent with the figure (``low <= used``).
    """
    if (_repeat_count(reading) or 0) < 2:
        return None, None
    try:
        spread = float(reading.get("graph_storage_spread_mb"))
        low = float(reading.get("graph_storage_min_mb"))
    except (TypeError, ValueError):
        return None, None
    if not all(math.isfinite(v) for v in (spread, low)):
        return None, None
    if spread < 0 or low < 0 or low > used:
        return None, None
    return spread, low


def _measured_low(reading: Mapping[str, Any], used: float) -> float | None:
    """The OBSERVED MINIMUM of the reading, or ``None`` when it is unmeasured.

    Delegates to :func:`_dispersion` (one validation for the pair), so a reading
    whose SPREAD is unusable cannot still act on a minimum: the gate refuses from
    ONE measured range or from none.
    """
    return _dispersion(reading, used)[1]


def _measured_spread(reading: Mapping[str, Any], used: float) -> float | None:
    """The observed dispersion of the reading, or ``None`` when UNMEASURED.

    ⛔ ONE REPEAT CANNOT REPORT A SPREAD. The writer records ``0.0`` for it, and
    reading that ``0.0`` as "no sampling error" is the mistake this function
    exists to prevent: a single sample has no dispersion to report, so it is
    ``None`` (absence), not ``0.0`` (precision).
    """
    return _dispersion(reading, used)[0]


#: #15822 — the flag that puts the LIVE per-graph meter in front of the durable
#: ledger meter. Default ON (the live figure is the only one that moves when the
#: live graph is evicted); ``"0"`` restores the pre-#15822 behaviour exactly.
#:
#: **OVERRIDES:** the "do not measure at the door" ruling below (``#3981``'s
#: reasoning as recorded on this dimension: a synchronous ``GRAPH.MEMORY USAGE``
#: per write over every graph of the org) — ``#15822``'s approved plan supersedes
#: it FOR THIS FIGURE ONLY, with two bounds that ruling did not have: the reading
#: is cached process-locally for 60 s (:data:`graph_storage.LIVE_STORAGE_CACHE_TTL_S`),
#: and the graph LIST is cached under the same TTL, so a write pays each graph's
#: measurement at most once a minute — each graph's reading is at most a minute
#: old, rather than re-measured per write (⚠️ it is NOT one measurement per org:
#: a cold org pays one round trip per active graph, and there is no in-flight
#: marker, so concurrent writes arriving at a TTL boundary can EACH pay one —
#: the cost the next sentence states). The old figure (the metering ledger)
#: cannot move when the live graph is evicted,
#: which is the #13989 defect this exists to fix; ``"0"`` restores it.
#: ⚠️ The cost is real and stated: on an org with many active graphs the first
#: write in each 60 s window pays one enumeration plus one engine round trip per
#: graph, on the hot points/sessions door. That is the trade the plan chose.
LIVE_GRAPH_METER_ENV = "TORTOISE_LIVE_GRAPH_METER"

#: One WARNING per process for the DEPLOYMENT-WIDE "the projection cannot be
#: opened" condition. `enforce_org_limit` runs on every gated write of every org
#: and nothing caches the failure, so an unlatched line is a WARNING *with a
#: traceback* per write fleet-wide — the same reasoning `quota.py`'s
#: `_USAGE_SIGNAL_WARNING_EMITTED` states for its own signal (review cycle 6, P3).
_PROJECTION_ATTACH_WARNING_EMITTED = False


def meter_is_live() -> bool:
    """Is the LIVE graph-storage meter in force? (``TORTOISE_LIVE_GRAPH_METER``)"""
    from .env_truthy import is_truthy

    return is_truthy(os.environ.get(LIVE_GRAPH_METER_ENV, "1"))


def make_live_graph_storage_meter(
        sdk: Any = None) -> Callable[[str], MeterReading | None]:
    """The ``graph_storage`` meter over the LIVE per-graph measurements (#15822).

    The returned callable is a drop-in ``meters["graph_storage"]`` for
    ``enforce_allowances``. It measures the org's ACTIVE graphs through
    ``graph_storage.measure_org_live_storage`` (one ``GRAPH.MEMORY USAGE`` per
    active graph, 60 s process-local TTL) and folds them with
    ``combine_graph_storage_readings`` — ⛔ the ORG-WIDE total, because #11758
    keeps this allowance per-account.

    FALLS BACK to :func:`_graph_storage_mb` (the durable ledger gauge) whenever
    the live read is unavailable, so a deployment with no engine still behaves
    exactly as it did before #15822.

    ⛔ THE FALLBACK IS ENFORCED AS FAR AS THE LEDGER CAN BE, AND THAT IS NOT ONE
    THING. `_graph_storage_mb` has FOUR outcomes and only the first refuses:

    * a FRESH row (within the dimension's 24 h bound) → a readable, stamped
      reading, so ``unmeasured_is_unarmed`` does not apply and the gate ENFORCES
      it. The `#13989` over-refusal returns on the ledger gauge (which still
      counts retired graphs): ~796 MB against a 102 MB cap measured
      (`hard_stop=153`);
    * ``ABSENT`` (no row) and a STALE row → the declared
      ``unmeasured_is_unarmed``: the write is SERVED;
    * ``MeterUnavailable`` (a read fault) → also unarmed, for the same reason.

    So a broken live read reproduces the pre-#15822 behaviour *exactly* — including
    its refusal when the gauge is fresh — and that is the intended trade: the live
    meter removes the failure mode by making the reading true, not by making the
    fallback lenient. `TORTOISE_LIVE_GRAPH_METER=0` chooses it deliberately.
    ⚠️ An earlier spelling of this paragraph claimed a write door "must not be
    refused because OUR instrument could not run" — which the code has NEVER done
    — and its first correction then over-corrected in the other direction by
    naming ``_stale`` as the ONLY unarmed path. Both directions are wrong, which
    is why the four outcomes are enumerated here and two of them are pinned
    (`tests/test_13989_live_eviction_wiring.py::
    test_a_broken_live_read_enforces_a_FRESH_ledger_row_and_is_unarmed_without_one`).

    ⛔ ``sdk=None`` (a door that cannot hand over its handle) is an UNAVAILABLE
    live read, not a zero: it falls back, byte-identically to the old path.
    """
    def _meter(org_id: str) -> MeterReading | None:
        if not meter_is_live():
            return _graph_storage_mb(org_id)
        if sdk is None or not org_id:
            return _graph_storage_mb(org_id)
        # ⛔ THE ATTACH IS LAZY AND LIVES HERE, NOT IN THE DOOR (review cycle 5,
        # P2). `measure_org_live_storage` may only read a projection this
        # process ALREADY opened (opening one there would run DDL and mint a
        # graph), while the write doors hand the gate a COLD SDK — so SOMETHING
        # must open it. Doing that eagerly in `quota._graph_storage_write_seams`
        # opened a projection on the REFUSAL path too, where the points count (the
        # thing that would open it anyway) never runs: measured and forbidden at
        # `hosted_api` ("a gate that RETURNS before counting must not build a
        # graph handle to prove it"). Here it runs only when a reading is
        # actually taken, so a gate that refuses without consulting this
        # dimension opens nothing.
        if getattr(sdk, "_proj", None) is None:
            attach = getattr(sdk, "_get_proj", None)
            if callable(attach):
                try:
                    attach()
                except Exception:
                    # ⛔ ONE WARNING PER PROCESS, per-attempt detail at DEBUG
                    # (review cycle 6, P3). Nothing caches the failure —
                    # `_get_proj` leaves `_proj` `None` — so a wedged or
                    # unreachable engine would otherwise emit a WARNING WITH A
                    # TRACEBACK on EVERY gated write of EVERY tenant, on the hot
                    # path, and drown the signal it exists to give. That is the
                    # measured reasoning the sibling latch in `quota.py`
                    # (`_USAGE_SIGNAL_WARNING_EMITTED`) states.
                    global _PROJECTION_ATTACH_WARNING_EMITTED
                    if not _PROJECTION_ATTACH_WARNING_EMITTED:
                        _PROJECTION_ATTACH_WARNING_EMITTED = True
                        _logger.warning(
                            "live graph-storage meter: could not open the "
                            "projection, so this gate reads the durable ledger "
                            "— team=%s (reported once per process)",
                            org_id, exc_info=True)
                    else:
                        _logger.debug(
                            "live graph-storage meter: the projection still "
                            "cannot be opened for %s — ledger fallback",
                            org_id, exc_info=True)
        try:
            from .graph_storage import (
                LIVE_STORAGE_CACHE_TTL_S,
                measure_org_live_storage,
            )

            combined, per_graph = measure_org_live_storage(
                org_id, sdk=sdk, ttl_seconds=LIVE_STORAGE_CACHE_TTL_S)
        except Exception:
            _logger.debug(
                "live graph-storage meter unavailable for %s — falling back to "
                "the durable ledger gauge", org_id, exc_info=True)
            return _graph_storage_mb(org_id)
        if combined is None or not getattr(combined, "ok", False):
            return _graph_storage_mb(org_id)
        return _live_meter_reading(combined, per_graph)

    return _meter


def _live_meter_reading(combined: Any, per_graph: Mapping[str, float] | None,
                        ) -> MeterReading | None:
    """The ONE conversion from a combined live reading to a `MeterReading`.

    Shared by the write-door meter and the cache-only notice meter so the two
    cannot disagree about the figure, its note or its provenance (#15822 review
    cycle 4, P2). ``None`` means the combined reading carried no finite total —
    ⛔ OR THAT IT FAILED: `_failed_reading` carries `total_mb=0.0` AND a real
    instant, so converting it without this guard yields a healthy-looking
    ``used=0.0`` that `cached_graph_storage_usable` then calls MEASURED — a broken
    instrument read as zero and ENFORCED, the cardinal fail-open this module
    forbids, and it suppresses ``dimension_unmeasured`` too (review cycle 13,
    P3). Both current producers check ``ok`` first, which is why this was latent;
    it is the ONE conversion seam, so the guard belongs here.
    """
    if combined is None or not getattr(combined, "ok", False):
        return None
    try:
        used = float(combined.total_mb)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(used):
        return None
    return MeterReading(
        used=used,
        measured_at=getattr(combined, "measured_at", None) or None,
        estimated=True,
        note=("measured LIVE with GRAPH.MEMORY USAGE over the account's "
              "ACTIVE graphs (retired/trashed graphs excluded), a "
              "SAMPLES-based ESTIMATE that EXCLUDES per-graph/Redis "
              "overhead AND the HNSW vector index (~2x low on the total, "
              "8.5x-21.7x low on the index share); the real figure is AT "
              "LEAST this one UP TO this estimate's sampling error "
              "(UNMEASURED on a single sample), it is not invoice-grade, "
              "and the SUM is still across every ACTIVE graph of the "
              "account (#11758 — per-graph attribution is carried beside "
              "it, never enforced separately)"),
        # A LIVE reading has no recorded repeats, so it publishes no
        # dispersion — exactly like a one-repeat ledger write (#13102 P1-2).
        spread=None,
        repeats=None,
        low=None,
        per_graph_mb=dict(per_graph or {}) or None,
    )


def make_cached_graph_storage_meter() -> Callable[[str], MeterReading | None]:
    """A CACHE-ONLY live ``graph_storage`` meter — no SDK, no projection.

    For a consumer that must report the figure the WRITE GATE refuses on but has
    no tenant handle and must not open one: the capacity-notice sweep (#13998).
    It reads the cache the write door already populated, so the notice and the
    gate cannot disagree.

    ⛔ ``None`` when the cache holds no COMPLETE fresh snapshot for the org. A
    partial sum understates the account, and this reader's contract is
    "no figure" rather than a guess — on a LIVE-but-COLD cache it does not fall
    back to the durable ledger at all, because that is a figure the gate is not
    acting on in that state (the very disagreement the notice exists to make
    impossible). ⛔ THE TWO STATES ARE NOT THE SAME HERE, and an earlier cut of
    this paragraph conflated them (review cycle 9, P3): this reader MIRRORS the
    gate only when the live meter is switched OFF (`TORTOISE_LIVE_GRAPH_METER=0`,
    the rollback contract) — there the gate itself refuses on the durable ledger,
    so the notice reads it too. ⛔ On a FAILED live read it does NOT follow the
    gate into `_graph_storage_mb`: it cannot observe the gate's private fallback,
    and a stale ledger number in a customer's inbox is exactly the guess this
    reader exists to refuse, so it answers NO READING (fail-closed: no email,
    never a guess). "After #15822 the gate no longer acts on the ledger" was true
    only of the healthy-live path.
    """
    def _meter(org_id: str) -> MeterReading | None:
        if not org_id:
            return None
        if not meter_is_live():
            # ⛔ MIRROR THE GATE (review cycle 5, P1): with the live meter OFF the
            # gate refuses on the durable ledger, so the notice must read the
            # SAME instrument — the flag's own contract is "restore the
            # pre-#15822 behaviour exactly", and pre-#15822 the notice read the
            # ledger and sent. ``None`` here is reserved for LIVE-but-COLD.
            return _graph_storage_mb(org_id)
        try:
            from .graph_storage import peek_org_live_storage

            combined, per_graph = peek_org_live_storage(org_id)
        except Exception:
            _logger.debug(
                "cached live graph-storage meter unavailable for %s",
                org_id, exc_info=True)
            return None
        if combined is None or not getattr(combined, "ok", False):
            return None
        return _live_meter_reading(combined, per_graph)

    return _meter


def cached_graph_storage_usable(reading: MeterReading | None) -> bool:
    """Would the GATE act on this CACHED reading? The one place that answers it.

    A consumer that reports the graph_storage dimension without gating it (the
    quota health report) must describe the dimension the way the gate sees it,
    and the gate's test is NOT "is there an object": it is
    `_enforce_each_dimension`'s armed check plus `_stale`. So an ABSENT reading
    and a reading older than the dimension's own `stale_after_seconds` are the
    SAME fact to the gate — unmeasured, hence `unmeasured_is_unarmed` — and a
    reporter that keyed on "no object" alone would call a 25 h-old snapshot a
    measured figure (the false green this helper exists to prevent), while
    calling a COLD cache unmeasured for a tier whose cap is `0` and therefore
    can never bind.
    """
    # ⛔ ``ABSENT`` IS A SENTINEL, NOT A READING (review cycle 12, P2). The
    # ledger meter returns it verbatim when the live meter is switched off, and
    # `_stale` dereferences ``measured_at`` — so an org with no ledger row (every
    # new tenant, and every tenant at each billing boundary) raised AttributeError
    # out of a health report whose contract is "never raises; an unreadable shape
    # is `unknown`". It is the SAME fact as ``None`` here: the gate treats an
    # absent row on a dimension that declares ``absent_is_zero`` as
    # ``unmeasured_is_unarmed`` (SERVED), so the report must say unmeasured too.
    # `read_dimension` guards it identically, for the same reason.
    if reading is None or reading is ABSENT:
        return False
    dimension = next(
        (d for d in DIMENSIONS if d.dimension == "graph_storage"), None)
    if dimension is None:  # pragma: no cover — the registry is a module constant
        return False
    return not _stale(reading, dimension)


def _postgres_stored_bytes(org_id: str) -> MeterReading | None:
    """The org's RESIDENCY gauge: stored Postgres bytes, from the snapshot (#9559).

    ⛔ NOT :func:`metering.get_postgres_bytes_written`. That is the window
    ADDEND — bytes written since the window opened — and a storage cap held
    against it does not cap what the org stores (a tenant that wrote 10 GB last
    window and none this one reads as zero). The block on this dimension named
    that difference, so wiring the ledger reader as the meter would have armed a
    cap on the wrong figure: a fail-open for exactly the tenant who grew largest.

    The figure comes from ``metering.get_postgres_residency``, which reads the
    per-org snapshot the whole-table audit writes offline — one row by primary
    key, affordable on a write path. ``measured_at`` is the audit's own
    ``captured_at``, so the dimension's ``stale_after_seconds`` ages the
    MEASUREMENT, not the row write.

    ⛔ THREE ANSWERS, NOT TWO (review finding, from the owner's own measurement).
    The reader names WHY it has no figure (``unmeasured_reason``, the
    ``get_capture_usage`` vocabulary), and this adapter maps each reason to the
    outcome that reason actually implies:

    * ``absent`` → a **zero reading STAMPED with the gauge's own instant**, so
      the dimension's ``stale_after_seconds`` ages it like any other figure. The
      gauge HAS reported and the audit attributed nothing to this org, i.e. its
      rows store no bytes: a TRUE ZERO. A ``None`` here would refuse a fresh
      tenant's FIRST write forever — the row only appears once the audit finds
      rows, and rows only appear once a write is served (measured on the sibling
      gauge: ``#13084``/``#13102``, a paid tenant's first ``POST /v1/points``
      returned HTTP 500 from exactly this collapse).
      ⛔ AND IT IS STAMPED, NOT UNBOUNDED (review round 5, P1, measured): an
      absent zero carrying no instant would escape the age bound entirely, and
      the snapshot table only ever GAINS rows — so after one successful refresh
      "the gauge has reported" stays true forever and every never-snapshotted org
      would compare as 0 bytes and pass any cap, silently, while an org WITH a row
      of the same age is refused. The stamp is why this dimension does NOT declare
      ``absent_is_zero``: that declaration would route absence around ``_stale``.
    * ``unreported`` → :class:`MeterUnavailable`. The snapshot table is EMPTY, so
      nothing has ever been measured for ANYONE. A zero here would be a
      FLEET-WIDE fail-open — every org comparing as 0 bytes and passing any cap —
      so it refuses, naming the real cause (nothing schedules the refresh).
    * ``read_error`` → :class:`MeterUnavailable`. Our side, and still a refusal
      (fail closed, #686), never a zero.
    * any OTHER reason → :class:`MeterUnavailable`. ⛔ Unknown reasons are NOT
      folded into ``absent`` for the reason the capture meter's own comment gives:
      the day the reader grows a reason, folding it here would silently disarm a
      configured allowance.
    """
    from .metering import get_postgres_residency

    reading = get_postgres_residency(org_id)
    reason = reading.get("unmeasured_reason")
    if reading.get("measured") is not True:
        if reason == "absent":
            gauge_at = reading.get("gauge_measured_at")
            if not gauge_at:
                raise MeterUnavailable(
                    "the postgres residency gauge reports no instant, so a zero "
                    "by absence could not be aged — refusing rather than "
                    "enforcing an undefendable zero")
            # ⛔ A STAMPED zero, NOT ``ABSENT``: the sentinel exists for a
            # dimension whose absence has NO age (a cumulative flow's fresh
            # window). A gauge's absence DOES have one — the run that reported —
            # and ``_reading`` ages a ``MeterReading`` for us. Returning ``ABSENT``
            # here (or declaring ``absent_is_zero``) would route this zero around
            # ``_stale``; because the snapshot table only ever gains rows, one
            # refresh anywhere would then serve every never-snapshotted org at 0
            # bytes for good (review round 5, P1, measured at gate level).
            return MeterReading(
                used=0.0,
                measured_at=str(gauge_at),
                estimated=False,
                note=("the audit attributed no rows to this org as of the gauge's "
                      "last refresh, i.e. it stores nothing — aged from that "
                      "refresh, so the evidence bound still applies"))
        if reason == "unreported":
            raise MeterUnavailable(
                "the postgres residency gauge has never reported — the snapshot "
                "table is empty, so nothing has been measured for ANY org; "
                "nothing schedules postgres_residency_snapshot(), and a zero "
                "here would pass every org's cap")
        raise MeterUnavailable(
            f"{_describe_fault(reason or 'unmeasured')} (the postgres residency "
            f"gauge could not be read)")
    stored = reading.get("stored_bytes")
    measured_at = reading.get("measured_at")
    if stored is None or not measured_at:
        # A row that exists but carries no figure, or no stamp to age, is not a
        # reading: the instrument reported and the report is unusable.
        raise MeterUnavailable(
            "the postgres residency snapshot row for this org carries no "
            f"stored_bytes/measured_at (stored_bytes={stored!r}, "
            f"measured_at={measured_at!r}), so it cannot be aged or compared")
    return MeterReading(
        used=float(stored),
        measured_at=str(measured_at),
        estimated=False,
        note=("the org's own rows as the audit measured them "
              "(postgres_per_org_bytes → org_postgres_residency); the "
              "unattributable residual is never apportioned onto this figure"),
    )


def _describe_fault(reason: str) -> str:
    """The sentence a REFUSAL uses for an our-side metering fault.

    ⚠️ It does NOT log and does NOT report on the #3981/#4779 surface, for a
    reason the logging sites make explicit: the SAME meter is read on two paths.
    On the fail-closed path the write is refused (``_reading`` logs at ERROR with
    ``tenant refused``); on the "unlimited but still metered" path it is SERVED
    (``_reading`` logs a WARNING). A message minted here cannot know which, and a
    durable disclosure cannot either — so the fault is described for the refusal,
    and the logging is done by the caller that KNOWS. ``metering``'s
    ``report_unmetered_increment`` is the swallow-site reporter: its text asserts
    "the request was served" and it hard-codes ``DROP_CLASS_WINDOW_UNRESOLVABLE``,
    so reusing it here would assert the opposite of a refusal and file the wrong
    class. The durable ``served=False`` surface + class is tracked by #10776
    (#4779, its original home, is CLOSED).
    """
    return f"the {reason} fault is on our side"


def _extraction_tokens(org_id: str) -> MeterReading | None:
    """Extraction tokens consumed in the org's current window (#5331 unit 3).

    The figure is ``capture_tokens_in + capture_tokens_out``: the allowance is on
    LLM consumption for extraction, and one limit cannot name a side. A recorded
    ZERO is a reading (#5045: an extraction that reported no provider usage), so
    only ``measured is False`` — no ledger row, or a read/window failure — is NO
    READING.
    """
    from .metering import get_capture_usage

    usage = get_capture_usage(org_id)
    if not usage.get("measured"):
        reason = usage.get("unmeasured_reason")
        if reason != "absent":
            # ⛔ DEFAULT-DENY. Only the ONE reason that is CERTAIN (no ledger row
            # yet for a cumulative flow) may pass as a zero; every other reason —
            # including one this gate has never heard of, e.g. a future
            # "degraded"/"schema_error" — is an unmeasurable figure and refuses.
            # Folding an unknown reason into "absent" would silently disarm a
            # configured allowance the day `get_capture_usage` grows a reason.
            # ⚠️ OUR fault, not the tenant's: the ledger or the billing window
            # failed. The gate still REFUSES (#686 fail-closed), the refusal
            # names the fault, and it is logged at ERROR for the operator (the
            # durable #10776 surface is a follow-up) —
            # ``metering._current_period``'s own docstring records the opposing
            # ruling ("refusing a paying org over our own bookkeeping fault is
            # exactly the #3981 ruling forbids"), and this is the reconciliation:
            # refuse and name it, leaving the logging to `_reading` (which KNOWS
            # whether this path refuses or serves). Choosing "serve instead" needs a ruling
            # (a cap that serves past our fault is a cap that can be evaded during
            # an outage), so it is not taken here.
            raise MeterUnavailable(
                f"{_describe_fault(reason)} (capture usage could not be read), "
                f"not on the tenant's")
        return ABSENT
    return MeterReading(
        used=float(usage.get("capture_tokens_total") or 0),
        measured_at=None,
        estimated=False,
        note="tokens in + out, as reported by the extraction provider",
    )


def _dimension(name: str, limit_key: str,
               **kwargs: Any) -> AllowanceDimension:
    """Build an entry, resolving ``name`` against the DECLARED registry (#1178).

    Raises at IMPORT when the dimension is not declared — a second registry or a
    renamed dimension must be a loud failure, not a gate that stops closing. The
    ``unit`` is TAKEN from the declared row: restating it here is how the row and
    the refusal message drift into two units for one dimension (review round 2).
    A dimension whose declared unit is a phrase ("MB (graph on-disk size, with
    index size, spread and sampled min/max)", "tokens in / tokens out (plus
    calls…)") is reduced to its HEAD unit — the base the allowance is
    denominated in: the first word. Anything finer is a presentation detail the
    refusal does not need.
    """
    declared = _declared_dimension(name)  # raises KeyError when undeclared
    unit = str(declared.unit).split()[0]
    return AllowanceDimension(dimension=name, limit_key=limit_key, unit=unit,
                              **kwargs)


#: The allowance key per ruled dimension. Named for the dimension, one key each:
#: a shared key would make two independent dimensions charge the same figure,
#: which is the double-counting the #5331 model exists to avoid. ⚠️ The graph key
#: is NOT the unmerged ``max_storage_bytes`` name on ``feat/5331-node-to-byte-cap``
#: (R11 in ``docs/epics/2026-10-10-7879-postgres-record/08-hosted-prerequisites.md``):
#: that branch denominates the GRAPH meter's MB reading in bytes, which needs a
#: MiB-vs-MB factor the storage architecture records as a measured 3.77× error
#: class. The ruled decision (storage denominated in the bytes family, never in
#: nodes) is untouched by the key's name — no node count appears here.
ALLOWANCE_KEYS: dict[str, str] = {
    "graph_storage": "max_graph_storage_mb",
    "postgres_storage": "max_postgres_storage_bytes",
    "capture_extraction": "max_extraction_tokens",
}

#: Set by a caller that has ALREADY run :func:`carry_resolved_allowances` for
#: this limits dict, so a SECOND call — the graph-lane half of
#: ``hosted_api._check_org_limit_off_loop``, which runs the enforcement after
#: the fill was performed on the control-plane lane — pays no second resolver
#: read (#9567 review round 12).
#:
#: Why a marker and not "the keys are present": the resolver's LOOKUP MISS
#: (``OrgNotFoundError``) is the one carried state that adds NO key, and it is a
#: STATE, not a fault — so without this the graph lane would resolve the very
#: same missing record again, i.e. re-run the PostgREST read on the pool the
#: caller just moved it off. The key is deliberately private and inert: the gate
#: iterates ``DIMENSIONS`` by their declared ``limit_key``, and
#: ``enforce_org_limit`` validates presence per key, never the key SET — so an
#: extra key changes nothing it can observe.
CARRIED_MARKER_KEY = "_allowances_carried"

DIMENSIONS: tuple[AllowanceDimension, ...] = (
    _dimension(
        "graph_storage", ALLOWANCE_KEYS["graph_storage"],
        # ⛔ ARMED (#13084). The allowance IS the tier's hot-window number, and
        # it is not restated here: the figures live in the artifact
        # (``product/pricing.json`` -> ``billing.storage.dimensions.graph_storage``,
        # read through ``pricing.storage_limits``) and reach this gate through
        # ``quota.resolve_org_limits``, so the price and the cap cannot drift.
        #
        # THE AUTHORITY, stated where the arming happens: the artifact records
        # these included amounts as **OWNER-CONFIRMED (Option B, 2026-12-18)**
        # (``billing.storage._included_amounts_status``; #14245 / #14275 / #11758).
        # The artifact carries 75/100/600 MB (solo/pro/team; free/anon = 0) and
        # the ARTIFACT WINS, because two numbers for one allowance is how a cap
        # and a price drift apart. Any future revision lands in pricing.json
        # with no code change here.
        # #13105: ``metering.get_graph_storage_reading`` caches usable gauge
        # answers (measured or ``absent``) process-locally for 60 s
        # (``metering.GRAPH_STORAGE_READING_CACHE_TTL_S``), invalidated on
        # ``record_graph_storage_reading`` and never caching fault readings
        # (``read_error`` / ``period_error`` / ``unreported``). A sweep update
        # reaches the fallback ledger gate within at most 60 s (bounded against
        # the 24 h evidence-age window) instead of paying 1-2 network reads on
        # every gated write.
        meter=_graph_storage_mb,
        stale_after_seconds=STALE_AFTER_SECONDS,
        # ⚠️ THE ESTIMATE RULE — the reason this dimension is armable at all, and
        # the reconciliation of the meter's own prohibition. ``GRAPH.MEMORY
        # USAGE`` UNDER-reports: it is blind to the HNSW vector index
        # (8.5x-21.7x on the index share, ~2x on the total —
        # ``graph_storage.VECTOR_INDEX_EXCLUDED``). That bias has ONE direction,
        # so a reading is a LOWER BOUND on the tenant's real residency, and
        # refusing at ``reading >= X`` is a refusal only when the true bytes are
        # already ``>= X``.
        #
        # ⛔ BUT THE LOWER-BOUND PROPERTY IS NOT UNCONDITIONAL (#13102 P1-3). Every
        # EXCLUSION removes bytes; the SAMPLING does not — an averaged estimate of
        # the graph's own size wobbles in BOTH directions (``SEARCH-ARCHITECTURE
        # .md`` §8 says so of this same instrument). So the honest statement is:
        # **no tenant can be refused while genuinely under the cap, UP TO this
        # estimate's sampling error** — never the unqualified version an earlier
        # revision of this comment (and the refusal text) asserted. Where the
        # ledger MEASURED the dispersion (``repeats >= 2``) the hard stop is
        # widened past it (``_hard_stop``), and where it did not, the refusal says
        # the error is UNMEASURED rather than quoting a number nobody took.
        #
        # What the direction costs is UNDER-enforcement: a vector-heavy graph can
        # hold more than the cap before its measured share crosses it. That is a
        # weaker ceiling, not an outage — and it is disclosed rather than hidden.
        #
        # THE BAND: at 1.0x the cap the gate only WARNS (an estimate must never be
        # the sole cause of a hard refusal). The hard stop is 1.5x — 115.5 MB solo,
        # 153 MB pro, 922.5 MB team — for the reading production actually records
        # (ONE repeat, so no dispersion is measurable), and it is derived from the
        # reading's own OBSERVED MINIMUM once repeats exist: the gate then refuses
        # only once every sample it took was over the cap (``_hard_stop``). ⛔ 1.5 IS A DECLARED
        # MARGIN, NOT A MEASURED ERROR (#13102 P1-2): an earlier version of this
        # comment justified it with "the meter's own reported spread (a few
        # percent)", which this gate never read — the production writer takes no
        # repeats, so the recorded spread is ``0.0`` by construction on a real
        # tenant. The refusal rests on MAGNITUDE, and it now says which of the two
        # it is resting on. Reads are never
        # refused: the gated doors are the WRITE doors, the posture Redis
        # documents for ``noeviction`` ("commands that only read existing data
        # still work as normal") and the reason eviction is not the answer here —
        # FalkorDB exposes no per-region eviction, so the only evictable unit is a
        # whole graph (``DUMP``->``DEL``->``RESTORE``), which stalls everything it
        # serves. Refusing a new write is reversible; dropping a graph to make
        # room is not.
        cap_band=CapBand(warn_at=1.0, refuse_at=HARD_STOP_MULTIPLE),
        # ⛔ THIS DIMENSION MEASURES A DERIVED STORE, AND SAYS SO (#13829).
        # ``docs/architecture/STORAGE-ARCHITECTURE.md`` §2.0 (owner, 2026-10-08):
        # Postgres is the system of record, **FalkorDB is a derived hot cache**;
        # §3: *"deleting FalkorDB loses nothing"*, *"the derived layer must be
        # physically DROPPABLE"*. A cap on a droppable layer therefore cannot
        # bound the truth — and on a door that has NOT moved the truth, refusing
        # this dimension's cap is still the honest protection of a write whose
        # only durable copy is that layer (#13526's standards check names that
        # exception verbatim). Hence ``derived_layer`` buys a TWO-ARMED rule, not
        # an amnesty: the refusal stays on every unproven door, and becomes a
        # named CACHE-FOLD DECLINE only where the door declares the write
        # truth-carried. The alternative — reading this as "the cap does not
        # apply to the graph" — would leave the capture-shaped doors free to grow
        # residency unbounded, which is #13134's separate, reviewed decision.
        #
        # ⚠️ It is NOT a licence to evict or delete anything (#10976). The
        # eviction path is licence-gated and out-of-band; this declaration only
        # decides WHICH layer's write the comparison may refuse.
        derived_layer=True,
        # ⛔ THE DOOR SET INCLUDES THE CAPTURE LANE (#13134) — AND THAT IS NOT A
        # NEW REFUSAL FOR CAPTURE. The capture lane writes graph bytes: the
        # ``:Session`` MERGE, the episodic turn ``:Point``s (``_write_capture_turns``)
        # and the redaction counters. Leaving ``sessions`` out of this set was a
        # BYPASS of the armed cap — ``enforce_allowances`` returns at
        # ``resource not in dim.resources`` BEFORE reading the meter, so an
        # over-cap tenant's capture was never compared at all while the same
        # tenant's ``points``/``documents`` writes refused (measured at the gate:
        # one reading, two doors, opposite answers).
        #
        # ⚠️ The width is safe because the capture door is TRUTH-CARRIED where it
        # can be proven (``record_writer.record_holds_turns``): the record takes
        # the capture's turns first (the ``SessionRecorded`` append precedes the
        # MERGE; the ``TurnsRecorded`` carrier precedes any fold), so the
        # over-cap reading becomes a :class:`CacheFoldDenial` and the CACHE
        # declines instead of the capture being refused. Where that proof is
        # ABSENT — no durable journal, no tenant, no DSN, the connect breaker
        # open — the graph is the turns' only durable home, the door does not
        # claim ``truth_carried``, and this dimension's refusal is exactly the
        # protection #13829 requires it to remain.
        #
        # ⛔ It is NOT a statement that capture writes are small: the turn Points
        # are the highest-volume producer in the system (``live_write``'s own
        # docs say so). It is the statement that they are PROVEN to reach the
        # record before the cache on the arm that gets served.
        resources=frozenset({"points", "documents", "sessions"}),
        # ⛔ THE MAKE-ROOM HOOK (#13989), and only because the paragraph above is
        # true: this dimension meters a DERIVED cache, so reducing its figure means
        # moving data the record already holds — never deleting truth. The hook is
        # inert unless a door passes one (`enforce_allowances(make_room=…)`), so
        # nothing changes for any door that has not opted in.
        evictable_by_policy=True,
        # ⛔ NO READING MUST NEVER REFUSE A PAYING TENANT (#13102 P0-1, the
        # blocker). Every unmeasured state of THIS gauge — no row, ``unreported``,
        # ``read_error``, ``period_error``, a reason the gate has never seen, a
        # meter that raised, a non-reading, a figure that is null/NaN, or a
        # reading stale past the 24 h bound — leaves the dimension UNARMED and the
        # write SERVED, loudly. The reason is structural, not a preference: the
        # gauge's ONLY production writer is the backup sweep, so the row is
        # created by a SCHEDULED job that has nothing to do with the write being
        # gated, and refusing can never make it appear. Measured cost of getting
        # this wrong (before this declaration): a brand-new paid org's FIRST
        # ``POST /v1/points`` answered 500 — the onboarding demo included — and a
        # tenant outside the sweep population was refused FOREVER, with a message
        # ("graph_storage usage has no reading for team …") that presented OUR
        # bookkeeping state as the tenant's own usage.
        #
        # ⛔ WHY NOT "MEASURE AT THE DOOR" INSTEAD. A synchronous
        # ``GRAPH.MEMORY USAGE`` per write puts an engine round trip on the hot
        # points door, over EVERY graph of the org, and it still fails when the
        # engine is what is down. Provisioning-time measurement does not help
        # either: the row is keyed by the billing WINDOW, so every tenant is
        # rowless again at each boundary. Serving + alerting is the cheap, honest
        # option, and it is the ruling already on record (``#3981``, SETTLED
        # 2026-09-18: PROCEED AND ALERT, no new user-facing refusal).
        #
        # ⚠️ WHAT IT COSTS, restated because this is where the decision lives: for
        # a tenant whose gauge has never reported, or whose sweep has stopped, the
        # cap does NOT bind — under-enforcement, the safe direction, disclosed here
        # and in ``STORAGE-ARCHITECTURE.md`` §2.1. It is not silent (a throttled
        # ERROR under ``UNMEASURED_UNARMED_WARNING``, a counter, and a durable
        # ``ALLOWANCE_CAP_UNENFORCEABLE`` incident for the fault reasons), and the
        # real fix is still ``#9559`` (wire the meter so a reading always exists).
        #
        # ⛔ DEFAULT-DENY IS PRESERVED WHERE IT MATTERS. This is a per-dimension
        # DECLARATION, so ``capture_extraction`` — whose meter is a ledger row its
        # own writes create — keeps today's fail-closed behaviour, including on a
        # reason it has never seen. The declaration is not a licence to widen; a
        # new dimension that wants it has to say so and justify whose fault the
        # absence is.
        unmeasured_is_unarmed=True,
        # ⛔ A ZERO INCLUDED AMOUNT IS NOT A CAP OF ZERO — AND IT IS NOT AN UNSET
        # VALUE EITHER (#13102 F3). The artifact records
        # ``max_graph_storage_mb: 0`` for free/anon as a STATED amount
        # (``billing.storage._included_amounts_status``: *"Free/anon are the
        # exception: hot capacity 0 is stated by the decision record"*, and
        # ``SEARCH-ARCHITECTURE.md`` §8 tabulates their window target as 0), so
        # leaving the dimension UNARMED here is a deliberate DEPARTURE from that
        # recorded 0 — not a data gap, and not "the owner has not set it" (an
        # earlier version of this comment said exactly that, which its own cited
        # artifact refutes). The reason is arithmetic: ``used >= 0`` is true at
        # EVERY reading, so arming it would refuse EVERY gated write, including
        # the very first byte, on a tier that still grants a graph. An unarmed
        # amount refuses nothing, and the dimension keeps being metered by its
        # writer. ``zero_means_unarmed`` covers an EXACT zero only: a negative
        # figure is a fault and still refuses.
        zero_means_unarmed=True,
        # ⛔ "NO ROW YET" IS AN ANSWER, NOT A REFUSAL — and this bit is what
        # makes arming survivable at all (#13102). The gauge's ONLY production
        # writer is the backup sweep (``backup_sweep.py`` ->
        # ``record_graph_storage``), which ``BACKUP_SWEEP_ENABLED`` leaves OFF by
        # default; the row is keyed by the billing WINDOW, so EVERY paying tenant
        # loses its reading at each window boundary too. Refusing an absent row
        # therefore refuses a brand-new paying tenant's first ``POST /v1/points``
        # — measured, twice: ``hosted-e2e``/``test_05_backup_restore`` and
        # ``test-slow (b)``'s three ``test_hosted_api.py`` cases, each 500 with
        # "graph_storage usage has no reading for team … refusing to fail open".
        # That is a false refusal, and #3981's owner ruling (SETTLED 2026-09-18:
        # PROCEED AND ALERT, no new user-facing refusal) forbids refusing a paying
        # org over our own bookkeeping state.
        #
        # ⚠️ WHAT IT COSTS, stated rather than discovered later: an absent row is
        # NOT proof of zero bytes (a gauge cannot promise that), so a tenant whose
        # sweep has never run is served while its true residency is unknown. The
        # residual is UNDER-enforcement — the opposite direction from a false
        # refusal — and it lasts until the gauge first reports. Wiring the meter
        # so that a reading always exists is #9559 ("land the byte gate, then wire
        # the meter"); this declaration does not pretend that is done.
        #
        # It is why ``_graph_storage_mb`` must distinguish "absent" from every
        # OTHER reason the reader can report: a row that exists but cannot be
        # aged, a store that refused the read, and an unresolvable window are
        # FAULTS — and since #13102 P0-1 a fault on THIS dimension is UNARMED AND
        # LOUD too (``unmeasured_is_unarmed`` below), not a refusal. Refusing them
        # was the same defect one field over: the reason for the fault is ours, the
        # fix is ours, and a tenant cannot act on it. Where the two differ is the
        # SIGNAL — a fault files a durable operator incident, an absent row does
        # not (see ``_OPERATOR_FAULT_REASONS``).
        absent_is_zero=True,
        # ⚠️ DISCLOSED COST OF ARMING (follow-up filed from #13084): an armed
        # dimension READS its meter on every gated write (`_reading`), so a
        # paying tenant's points/documents door now performs one extra ledger
        # read per request — a graph query in registry/self-host mode, a
        # PostgREST read in Supabase mode. Before this the dimension was BLOCKED
        # and no read was taken. That is acceptable for correctness (a cap that
        # does not read its meter is not a cap) but it is a latency cost on the
        # hot write path; the fix is a short-TTL memo on the gauge read (60 s is
        # far inside the 24 h staleness bound and the 1.5x deadband), NOT a
        # silent "unlimited". Same shape as this module's own note about the
        # resolver read.
        #
        # ⛔ THE BLOCK THIS REPLACES, named so its retirement is legible. Until
        # ``#13084`` this dimension was BLOCKED, and ``#9559``'s release machinery
        # (``RELEASE_CONDITIONS``, ``release=``) carried the ground it waited on as
        # ``vector_index_measurable``: "the HNSW vector index is measurable, so a
        # cap MAY be wired to the graph reading". Arming here is the deliberate
        # RESOLUTION of that block by the ESTIMATE RULE above, not a quiet edit
        # around it: the index remains unmeasurable, and the refusal is instead
        # denominated against a LOW reading with the error direction stated to the
        # customer, so the block's own concern (a cap that would not fire for the
        # tenants who grow biggest) is answered by UNDER-enforcement rather than by
        # waiting. The token stays declared in ``RELEASE_CONDITIONS`` with its
        # evidence predicate — the test that revalidates it still runs — and no
        # dimension cites it any more, which is what makes its retirement visible.
    ),
    _dimension(
        "postgres_storage", ALLOWANCE_KEYS["postgres_storage"],
        meter=_postgres_stored_bytes,
        # ⛔ NOT ``absent_is_zero``, deliberately (review round 5, P1, measured).
        # That declaration routes the ``ABSENT`` sentinel around ``_stale``, which
        # is right for a cumulative FLOW (a fresh window genuinely has no age) and
        # wrong for a GAUGE: a zero-by-absence still describes the table as of a
        # refresh, so it must be aged. The meter therefore returns a STAMPED
        # zero instead, and this dimension keeps the evidence bound it declares
        # below. Measured: with ``absent_is_zero`` the same call served 0 bytes at
        # a 400-day-old gauge age; without it, refused as stale.
        # The residency gauge is a SNAPSHOT: affordable per write, stale by
        # construction. The same evidence-age bound the graph gauge uses, for the
        # same reason — a reading older than this describes rows that may no
        # longer exist, so enforcing it would decide from a figure we cannot
        # defend. The gate REFUSES on a stale reading rather than capping from it.
        stale_after_seconds=STALE_AFTER_SECONDS,
        # ⛔ NEITHER MEASUREMENT IS THE OBSTACLE ANY MORE, AND THE REASON SAYS SO.
        # It named the missing attribution long after #12762 landed it, and then
        # named the missing residency gauge after #9559 wired one. Each correction
        # is the point of ``release`` below: a condition that HAS fired is
        # recorded under its own token (satisfied, evidence in the test) and is
        # deliberately NOT quoted here as the current obstacle.
        #
        # ⛔ THE OVERRIDES THIS ROW CARRIED IS NOW DELIVERED, NOT WITHDRAWN.
        # It recorded that arming waits on the free/anon included amounts AND on a
        # per-org residency gauge the gate can read on a write path — because
        # clearing the first would have armed the dimension with ``meter=None``
        # and answered 500 on every gated write. The second half is now BUILT:
        # ``_postgres_stored_bytes`` reads ``org_postgres_residency`` (one row by
        # primary key, snapshotted offline from the audit that was too expensive
        # to run per write), aged by ``stale_after_seconds``. So the block is back
        # on the RECORDED position — one outstanding decision, the included
        # amounts — and that position was never reversed.
        #
        # OVERRIDES: the recorded "postgres_storage is armable once the free/anon
        # included amounts are decided" (cost_dimensions.py, postgres_bytes.py,
        # metering.py, docs/ops/postgres-storage-measurement.md,
        # docs/architecture/CONSUMPTION-MODEL-CHANGELOG.md) — the NARROWING that stood here
        # is now SATISFIED, so this reason states exactly that decision again. The
        # OVERRIDES line stays visible because the gauge it added is load bearing:
        # an arming lane reading only the amounts would need to know a meter is
        # plumbed, and what shape of figure it must be.
        blocked_reason=(
            "Both MEASUREMENTS and the included-amount DECISION now exist and "
            "are wired: the per-org Postgres BYTE ATTRIBUTION (#12762 — "
            "``postgres_bytes.PerOrgPostgresBytes.for_org``; the "
            "``cost_dimensions`` attribution carries the OVERRIDES of the "
            "#4492 'there is no per-org attribution' position), the per-org "
            "RESIDENCY GAUGE this gate can read ON A WRITE PATH (#9559 — "
            "``org_postgres_residency``, one row by primary key, snapshotted "
            "offline by ``postgres_residency_snapshot()`` from the whole-table "
            "audit, and read through ``metering.get_postgres_residency``; aged by "
            "``stale_after_seconds`` so a snapshot too old to defend is REFUSED, "
            "not enforced), and the OWNER-CONFIRMED Option B included amounts in "
            "``product/pricing.json`` (2026-12-18, #14245/#14275/#11758). "
            "⛔ WHAT REMAINS IS THE OPERATIONAL PRECONDITION: "
            "``postgres_residency_snapshot()`` has to run on a schedule. "
            "Nothing calls it yet, so the snapshot table is EMPTY, and an empty "
            "table is read as UNREPORTED (nothing has been measured for ANY org) "
            "rather than as every org storing zero — a zero there would pass "
            "every cap. Configuring an allowance before the refresh runs would "
            "therefore refuse EVERY gated write with a no-reading error rather "
            "than cap anything. One successful refresh is what distinguishes "
            "'this org stores nothing' (served, as a true zero) from 'nothing "
            "has ever been measured' (refused); schedule it, verify a row exists "
            "for a real org, and only then lift this."),
        release=(
            "per_org_postgres_attribution",
            "postgres_residency_gauge",
            "storage_included_amounts_confirmed",
            "postgres_residency_snapshot_scheduled",
        ),
    ),
    _dimension(
        "capture_extraction", ALLOWANCE_KEYS["capture_extraction"],
        meter=_extraction_tokens,
        # ``sessions`` is the capture lane's door (``quota.enforce_capture_limits``,
        # called from ``hosted_api._check_capture_limits_off_loop``) and it is the
        # ONLY operation that spends extraction
        # tokens. The write doors are deliberately NOT gated on this dimension:
        # a token allowance exhausted mid-window must not refuse a points write
        # that spends no tokens — a cap that blocks an unrelated fix is the
        # anti-pattern this module's door principle refuses to build.
        resources=frozenset({"sessions"}),
        # A window with no ledger row has captured NOTHING — a real zero for a
        # cumulative flow. Treating it as "no reading" would deadlock: the row is
        # MERGE-created by record_capture_usage, i.e. by the very capture the gate
        # would be refusing, so the window could never open (review round 3, P1).
        absent_is_zero=True,
    ),
)

#: Every resource ANY dimension gates on. Per-DIMENSION scope lives on
#: ``AllowanceDimension.resources`` (above): one global set could not express that
#: the token dimension must also cover the capture lane while a storage dimension
#: must not.
ALLOWANCE_GATED_RESOURCES = frozenset().union(
    *(d.resources for d in DIMENSIONS))


# ── the block's own consistency check, at IMPORT ──────────────────────────────
# Loud at import for the same reason ``_dimension``'s registry resolution is: a
# block with no stated release, or a release token nobody defined, is a gate that
# has stopped being revalidatable while still appearing to protect something. This
# catches the STRUCTURAL half (a missing/unknown token); the SEMANTIC half — "is
# a quoted obstacle still true?" — is revalidated against the artifacts by
# ``tests/test_9559_blocked_release_conditions.py``, because a predicate here
# would import half the tree.
#
# It is a FUNCTION, not a bare module-level loop, for a testability reason that is
# itself the point: a loop can only be tested by grepping the source, and a
# source grep stays green on `if False:`. A callable can be handed synthetic
# dimensions, so each arm is proved to RAISE instead of proved to be spelled.
def _check_release_conditions(
        dims: Iterable[AllowanceDimension]) -> tuple[Any, ...]:
    """Refuse a block that cannot be revalidated (#9559 R11). Returns RECORDS.

    Three arms, each a distinct way a ``release`` declaration goes wrong: a block
    that names nothing that would end it, a condition carried by a dimension that
    is not blocked, and a token nobody defined (so a typo'd condition can never
    sit there silently never firing).

    ⛔ ``dims`` has NO default, on purpose: a default of ``()`` makes
    ``_check_release_conditions()`` a silent no-op, i.e. exactly the inert
    enforcer this function exists to be the opposite of.

    ⛔ IT RETURNS VALIDATED RECORDS, NOT NAMES — and that is load bearing, not
    style. An integer result was measured forgeable first (``RELEASE_CHECKED =
    len(DIMENSIONS)``), so it became a tuple of names; reviewer round 6 then
    measured the trivial enumeration that defeats the names too:
    ``RELEASE_CHECKED = tuple(d.dimension for d in DIMENSIONS)`` — a one-line edit
    that never calls this function — reproduced the published value and stayed
    GREEN. So each element is now an instance of ``_ValidatedBlock``, a class
    created INSIDE this call: no other code can name that type, it carries a seal
    object that exists nowhere else, and every call produces a fresh one. A forger
    must reconstruct that record shape and stamp, i.e. REIMPLEMENT the function —
    which is the honest limit of the guard, stated rather than overclaimed.
    """
    materialised = tuple(dims)

    # One seal per call, captured by the record class below. Two calls never share
    # it, so "this value came out of a run" is observable from outside without
    # exposing anything a module-constant enumeration could reproduce.
    seal = object()

    class _ValidatedBlock:
        __slots__ = ("dimension", "release", "seal")

        def __init__(self, d: AllowanceDimension) -> None:
            self.dimension = d.dimension
            self.release = tuple(d.release)
            self.seal = seal

    for d in materialised:
        if d.blocked and not d.release:
            raise RuntimeError(
                f"allowance dimension {d.dimension!r} is BLOCKED with no declared "
                f"release condition — a block that names nothing that would end "
                f"it cannot be revalidated (see RELEASE_CONDITIONS)")
        if not d.blocked and d.release:
            raise RuntimeError(
                f"allowance dimension {d.dimension!r} is not BLOCKED but declares "
                f"release conditions {d.release!r} — those belong to a block, "
                f"and carrying them on an enforced dimension is the "
                f"stale-grounds shape this field exists to expose")
        unknown = [t for t in d.release if t not in RELEASE_CONDITIONS]
        if unknown:
            raise RuntimeError(
                f"allowance dimension {d.dimension!r} declares release "
                f"condition(s) {unknown!r} that RELEASE_CONDITIONS does not "
                f"define — a typo'd condition would never be revalidated")
    return tuple(_ValidatedBlock(d) for d in materialised)


#: The declared dimensions the import-time release check VALIDATED, as records. ⛔
#: Published so the WIRING is testable: delete the call below and this name is
#: absent (AttributeError in the test), delete the assignment and the module does
#: not import — so "the check exists" and "the check RUNS" cannot drift apart. A
#: source-grep test could not tell those apart: `if False:` leaves the text.
#: Records with a per-call seal, not names, for the reason in the docstring above.
RELEASE_CHECKED = _check_release_conditions(DIMENSIONS)


def carry_allowance_keys(target: dict, source: Mapping[str, Any],
                         keys: Iterable[str] | None = None) -> dict:
    """Carry every allowance key the SOURCE resolved onto ``target`` (#9567 D12).

    The gate reads the dict it is GIVEN, so a key a surface fails to carry is not
    a warning — it reads as UNLIMITED (see ``enforce_allowances``). Enumerating
    from :data:`ALLOWANCE_KEYS` rather than hand-listing is what makes a NEW
    declared dimension lift on every surface at once; a hand-list is how one
    surface keeps spending past a configured allowance while another refuses
    (#1349's silent-drop class).

    ``keys`` narrows the carry (default: every declared allowance key) so a
    caller filling only what is MISSING cannot overwrite a value the surface
    resolved itself.

    Only keys the source ACTUALLY resolved are carried: an absent key means
    unconfigured, which is the gate's own declared default — synthesizing one
    would invent a cap (#4051).
    """
    for key in (ALLOWANCE_KEYS.values() if keys is None else keys):
        if key in source:
            target[key] = source[key]
    return target


def carry_resolved_allowances(
        limits: dict | None, *, org_id: str | None = None,
        resolver: Callable[[str], Mapping[str, Any]] | None = None,
) -> dict | None:
    """Fill any MISSING allowance key from the ONE resolver (#9567 D12).

    **Why this exists.** ``quota.resolve_org_limits`` is where an allowance value
    is emitted for the MCP lane, but REST does NOT consume that resolver: every
    REST lane hand-assembles its own limits dict from its own store read
    (``hosted_api._get_current_org`` registry, ``supabase_control.resolve_api_key``,
    ``_membership_org``, ``_org_limits_from_node``), and none of them reads an
    allowance column. So an arming edit made in the resolver alone would REFUSE on
    MCP and SERVE WITHOUT LIMIT on REST — the fail-open this closes, and the exact
    class the MCP bridge's carry was added for one surface at a time. Resolving at
    the seam instead of mirroring the carry into each builder is the same rule
    #3874 applied to ``max_api_keys``: *"there is ONE resolver, so the two cannot
    drift"*.

    Only MISSING keys are filled, so a surface that already resolved them (the
    MCP lane carries from ``resolve_org_limits`` per request) pays no read and is
    never overridden.

    **A lookup MISS is not a fault** (#9567 review round 11). The three outcomes
    of the read are DIFFERENT states and must not collapse into one:

    * the resolver has **no record** for this org
      (``quota.OrgNotFoundError``) → the dict is returned UNCHANGED. A cap
      cannot be armed from a record that does not exist, so the caller's own already-authoritative
      dict stands and the dimension stays at the gate's declared default (an
      absent key is unconfigured = unlimited, ``#4051``). Refusing here refused a
      tenant whose absence is a well-defined state — a 500 on every gated door
      with nothing armed, which is the over-block the module's ``#3981`` note
      rules out for OUR bookkeeping, and it gave the SAME absence two answers
      (unlimited on doors that skip this fill).
    * the read **faults** → the documented ``QuotaCheckError`` (fail closed,
      ``#686``/``#4051``), never served: a cap that serves past a config read we
      could not complete is a cap that can be evaded during an outage.
    * it resolves → fill only the missing keys.
    """
    if limits is None:
        return None
    if limits.get(CARRIED_MARKER_KEY):
        # Already carried by the caller (an off-loop fill that then hands the
        # dict to a second lane — see CARRIED_MARKER_KEY). Returning UNCHANGED
        # is the same answer the all-keys-present arm below gives: the caller's
        # resolution stands and no resolver read is repeated.
        return limits
    org_id = org_id or limits.get("org_id")
    if not org_id:
        return limits  # stdio/operator — no org context, nothing to resolve
    if all(key in limits for key in ALLOWANCE_KEYS.values()):
        return limits  # the caller's own resolution already carried all three
    missing = [key for key in ALLOWANCE_KEYS.values() if key not in limits]
    if resolver is None:
        # Local import: ``quota`` imports this module inside ``enforce_org_limit``
        # (a function), so the cycle is closed at module level here on purpose —
        # same shape as this module's existing ``from .quota import …`` above.
        from .quota import resolve_org_limits as resolver
    try:
        resolved = resolver(org_id)
    except OrgNotFoundError as e:
        # A STATE, not a fault: no record ⇒ no allowance to carry. Documented
        # and observable (WARNING), never silent, never a refusal.
        _logger.warning(
            "no org record for the allowance lookup (leaving the caller's "
            "allowances as given): error=%r", e)
        return limits
    except QuotaCheckError:
        raise
    except Exception as e:  # mapped below, never an unmapped 500
        _logger.error(
            "team allowances unresolvable (fail-closed): error=%r",
            e, exc_info=True)
        raise QuotaCheckError(
            f"the team allowances could not be resolved for {org_id!r} "
            "— refusing to read an uncarried allowance as unlimited") from e
    return carry_allowance_keys(dict(limits), resolved or {}, keys=missing)


def _limit(value: Any, dim: AllowanceDimension, org_id: str) -> int | None:
    """Read one configured allowance. Unreadable is REFUSED, never 'unlimited'.

    ``None`` (an explicit null) is unlimited by the same rule
    ``enforce_org_limit`` documents; an UNREADABLE value is the #4051 class and
    raises ``QuotaCheckError`` naming the field.
    """
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        _logger.error(
            "allowance limit unreadable (fail-closed): team=%s dimension=%s "
            "field=%s value=%r", org_id, dim.dimension, dim.limit_key, value)
        raise QuotaCheckError(
            f"team limits {dim.limit_key} unreadable for dimension "
            f"{dim.dimension!r} ({value!r})") from None


def _stale(reading: MeterReading, dim: AllowanceDimension) -> bool:
    """True when a reading is older than the dimension's stated bound."""
    if dim.stale_after_seconds is None:
        return False  # the dimension declares no age bound
    if not reading.measured_at:
        # ``None`` means the instrument has no age — which cannot prove
        # freshness, so on a BOUNDED dimension it is treated as stale. Silently
        # reading it as fresh would make the stated bound unenforceable for
        # exactly the readings that cannot be aged (review round 1, P2).
        return True
    try:
        measured = datetime.fromisoformat(str(reading.measured_at))
    except (TypeError, ValueError):
        # An unparseable timestamp cannot prove freshness → treat as stale.
        return True
    if measured.tzinfo is None:
        measured = measured.replace(tzinfo=UTC)
    return (datetime.now(UTC) - measured).total_seconds() > dim.stale_after_seconds


# ── the loud half: a served-but-unenforced cap must never be SILENT ─────────
#
# ⛔ THE #3981 RULING HAS THREE LEGS, and a gate that disarms itself on a missing
# reading honours only the first (#13102 P0-1). The request proceeds; the fact is
# COUNTED; and an OPERATOR SIGNAL fires. Without the third leg, an unarmed cap is
# indistinguishable from a cap that is happily enforcing — which is the silent
# under-enforcement this whole dimension disclosed as a cost rather than hiding.

#: ``(dimension, reason)`` -> how many gated writes were SERVED with the cap
#: unarmed. Read by ``unarmed_served_counts()``; the durable surface is the
#: operator incident, and this is the in-process count an operator dashboard or a
#: test can read without a log parser.
_SERVED_UNMEASURED: dict[tuple[str, str], int] = {}

#: ``(signal, org, dimension)`` -> ``time.monotonic()`` of the last signal
#: emitted, so an unthrottled signal cannot become a log line per point write
#: (#13102 P2). ⛔ ONE KEY PER SIGNAL, deliberately: the at-cap WARN and the
#: unmeasured alert do NOT answer the same question — "over the cap and still
#: enforcing" vs "not enforcing at all, our plumbing broke" — so a shared key let
#: a WARN emitted a minute earlier swallow the durable incident for a fault
#: (measured: at-cap WARN for an org, then a `read_error` within the hour → the
#: counter moved and NOTHING was filed).
_LAST_SIGNAL: dict[tuple[str, str, str], float] = {}

#: The bound on :data:`_LAST_SIGNAL`. A map keyed by org on a hot path must have a
#: ceiling: it is pruned by age on the sweep below, and if a burst of distinct orgs
#: outruns the sweep the map is CLEARED rather than grown (losing the throttle
#: costs at most one extra log line per org; growing without bound costs memory on
#: the write path).
_SIGNAL_CAPACITY = 4096

#: Reasons that mean OUR PLUMBING FAILED, as opposed to the normal state of a
#: tenant the sweep has not reached yet. Only these file a durable operator
#: incident: ``absent`` (and ``absent``-like ``no_reading``) is the expected state
#: of every new tenant and of every tenant at each billing-window boundary, so an
#: incident per tenant would be noise that trains an operator to ignore the kind.
#: They are still LOGGED and COUNTED — loud, just not page-worthy.
_OPERATOR_FAULT_REASONS = frozenset({
    "unreported", "read_error", "period_error", "unknown_reason",
    "missing_figure", "meter_error", "non_reading", "stale",
})


def unarmed_served_counts() -> dict[tuple[str, str], int]:
    """A copy of the ``(dimension, reason) -> served`` counters.

    The in-process half of the operator signal (#13102 P0-1): a served write whose
    cap did not bind is COUNTED even when the log line is throttled away, so the
    fact is observable at any volume.
    """
    return dict(_SERVED_UNMEASURED)


_ORG_GRAPH_STORAGE_HEADROOM: dict[str, tuple[float, float, float, float, float]] = {}
_ORG_HEADROOM_LOCK = threading.Lock()


def _remember_graph_storage_headroom(
    org_id: str, allowance: float, warn_at: float, refuse_at: float, used: float,
) -> None:
    with _ORG_HEADROOM_LOCK:
        _ORG_GRAPH_STORAGE_HEADROOM.pop(org_id, None)
        _ORG_GRAPH_STORAGE_HEADROOM[org_id] = (allowance, warn_at, refuse_at, used, time.monotonic())
        if len(_ORG_GRAPH_STORAGE_HEADROOM) > _SIGNAL_CAPACITY:
            del _ORG_GRAPH_STORAGE_HEADROOM[next(iter(_ORG_GRAPH_STORAGE_HEADROOM))]


def record_org_graph_storage_usage(org_id: str, used_mb: float) -> None:
    """Refresh usage for an org whose thresholds have been evaluated."""
    if not math.isfinite(used_mb) or used_mb < 0:
        return
    with _ORG_HEADROOM_LOCK:
        entry = _ORG_GRAPH_STORAGE_HEADROOM.pop(org_id, None)
        if entry is not None:
            _ORG_GRAPH_STORAGE_HEADROOM[org_id] = (*entry[:3], used_mb, time.monotonic())


def peek_org_graph_storage_headroom(org_id: str) -> tuple[float, float, float, float] | None:
    """Read the last graph-storage thresholds and usage from process memory."""
    if not _ORG_HEADROOM_LOCK.acquire(blocking=False):
        return None
    try:
        entry = _ORG_GRAPH_STORAGE_HEADROOM.get(org_id)
        return entry[:4] if entry is not None else None
    finally:
        _ORG_HEADROOM_LOCK.release()


def _bg_eviction_in_flight(org_id: str) -> bool:
    try:
        from .projection_eviction import is_bg_eviction_in_flight

        return is_bg_eviction_in_flight(org_id)
    except Exception:
        return False


def reset_signal_state_for_tests() -> None:
    """Clear the throttle and the counters (test seam)."""
    global _PROJECTION_ATTACH_WARNING_EMITTED
    _SERVED_UNMEASURED.clear()
    _LAST_SIGNAL.clear()
    with _ORG_HEADROOM_LOCK:
        _ORG_GRAPH_STORAGE_HEADROOM.clear()
    # ⛔ THE ATTACH-FAILURE LATCH IS PROCESS-WIDE STATE TOO (review cycle 7, P3):
    # leaving it set makes "one warning per process" untestable — the assertion
    # would depend on whether an earlier test in the same process happened to
    # provoke the failure first.
    _PROJECTION_ATTACH_WARNING_EMITTED = False
    with contextlib.suppress(Exception):
        from .metering import reset_graph_storage_reading_cache

        reset_graph_storage_reading_cache()


def _signal_allowed(org_id: str, dim: AllowanceDimension, signal: str) -> bool:
    """True when this ``(org, dimension)`` may emit a signal NOW.

    Monotonic clock, so a system-clock jump cannot silence a live signal for an
    hour. Pruning is amortised into the same call: entries older than the interval
    can never suppress anything, so dropping them is free.
    """
    now = time.monotonic()
    key = (signal, org_id, dim.dimension)
    last = _LAST_SIGNAL.get(key)
    if last is not None and now - last < SIGNAL_INTERVAL_SECONDS:
        return False
    if len(_LAST_SIGNAL) >= _SIGNAL_CAPACITY:
        for stale in [k for k, ts in _LAST_SIGNAL.items()
                      if now - ts >= SIGNAL_INTERVAL_SECONDS]:
            _LAST_SIGNAL.pop(stale, None)
        if len(_LAST_SIGNAL) >= _SIGNAL_CAPACITY:  # a burst outran the sweep
            _LAST_SIGNAL.clear()
    _LAST_SIGNAL[key] = now
    return True


def _served_unmeasured(dim: AllowanceDimension, org_id: str, reason: str,
                       *, record: bool = True) -> None:
    """Record + signal that a write was SERVED with this dimension UNARMED.

    Called only from a dimension that declares ``unmeasured_is_unarmed``, so it
    never turns a refusal into a serve — it makes the DECIDED serve observable.
    Never raises: a broken alert subsystem must not convert an unenforced cap into
    a refused write (the whole point of the declaration).
    """
    if not record:
        # ⛔ A READ-ONLY REPORT IS NOT A SERVED WRITE (review P2). ``org_quota_state``
        # asks the gate what it WOULD decide, with a cache-only meter; counting that
        # as an under-enforcement event made every health poll inflate
        # ``unarmed_served_counts`` — the instrument #9559 uses to tell a broken
        # meter from free-tier traffic — and log "the write is SERVED" for a write
        # that never happened. The DECISION is untouched; only the recording is
        # silenced, and the report publishes the same fact as
        # ``dimension_unmeasured``.
        return
    _SERVED_UNMEASURED[(dim.dimension, reason)] = (
        _SERVED_UNMEASURED.get((dim.dimension, reason), 0) + 1)
    if not _signal_allowed(org_id, dim, "unmeasured"):
        return
    fault = reason in _OPERATOR_FAULT_REASONS
    log = _logger.error if fault else _logger.warning
    log("%s: team=%s dimension=%s reason=%s — the write is SERVED and the cap "
        "does NOT bind for this org until a usable reading exists "
        "(under-enforcement, not a refusal)",
        UNMEASURED_UNARMED_WARNING, org_id, dim.dimension, reason)
    if not fault:
        return
    # The durable leg. Imported lazily for the same reason ``metering`` does it:
    # the alert plane pulls in the store/channel machinery, and a metering fault
    # must never make an unrelated import fail. ``alert_operator`` is
    # fire-and-forget behind a bounded pool, and it dedups per (kind, org), so this
    # is one incident per org per outage rather than one per gated write.
    with contextlib.suppress(Exception):
        from .operator_alert import alert_allowance_cap_unenforceable
        alert_allowance_cap_unenforceable(dim.dimension, org_id, reason)


@dataclass(frozen=True)
class CacheFoldDenial:
    """The DERIVED cache's over-cap verdict for ONE write — the fold's answer.

    Minted by :func:`enforce_allowances` on a ``derived_layer`` dimension when the
    door has declared its write truth-carried, and CONSUMED by the write
    chokepoint (``tortoise/live_write.py``), which skips the cache fold and
    records this as the write's named outcome. It is a dataclass rather than a
    ``str`` so the reason cannot drift into free text: ``detail`` is the gate's
    OWN refusal text, built by the gate's own formatter, and ``used``/``limit``
    are **the figures the gate compared** (``limit`` is the hard stop, not the
    nameplate cap — the same discipline #13102 fixed in the refusal payload).

    ⚠️ Why the write can be served at all: this outcome is only reachable on the
    proof that the truth has ALREADY been committed for this write (the journal
    append is the commit point, ``#7951``) or is committed by the door before it
    touches the cache. The cache then lags — reads fall back to the record —
    which is projection lag, the prescribed degradation for a derived store, and
    never data loss. ``derived = replay(journal)`` heals it.
    """

    dimension: str
    used: float
    #: The figure the gate COMPARED (the hard stop), not the nameplate cap.
    limit: float
    #: The nameplate allowance, carried so a reader can say "244 MB against a
    #: 102 MB cap, refusing at 153 MB" without re-deriving the band.
    allowance: float
    #: ``True`` when the reading is a SAMPLING ESTIMATE (a lower bound only up to
    #: its error) — never silently dropped, because the whole band exists for it.
    estimated: bool
    #: The gate's own refusal text, verbatim: it already names the dimension, both
    #: figures and the estimate's honesty, so a second spelling here would be a
    #: second thing to keep true.
    detail: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "outcome": "not_applied",
            "dimension": self.dimension,
            "used": int(self.used) if float(self.used).is_integer() else self.used,
            "limit": (int(self.limit) if float(self.limit).is_integer()
                      else self.limit),
            "allowance": (int(self.allowance)
                          if float(self.allowance).is_integer()
                          else self.allowance),
            "estimated": self.estimated,
            "detail": self.detail,
        }


#: The denial for the write IN FLIGHT — set by the gate, consumed by the fold.
#:
#: ⛔ WHY A ``ContextVar`` AND NOT A RETURN VALUE. The gate runs at the write
#: DOOR (``quota.enforce_org_limit``), above the SDK call; the fold runs deep
#: inside the chokepoint, in a different module, with no reference to the gate's
#: locals. Threading a value down would mean a new parameter on every SDK write
#: method. Threading it through module globals would cross tenants under
#: concurrency, which is the one thing this must never do — a ``ContextVar`` is
#: per-context by construction, the same primitive the doors already use for
#: ``_current_org_id``/``_current_org_limits``.
#:
#: ⚠️ THE RESIDUAL, stated rather than discovered: a fold that runs in a
#: DIFFERENT context from the gate (a worker thread, a task spawned without
#: ``copy_context``) sees no denial and folds as before. That direction is
#: under-enforcement of a DERIVED store — the cache grows a little while the
#: record already holds the write — never a refused truth write, which is what
#: this change exists to stop.
_CACHE_FOLD_DENIED: ContextVar[CacheFoldDenial | None] = ContextVar(
    "tortoise_cache_fold_denied", default=None)

#: Multi-step door scope (#16385): when a single truth-carried door performs
#: multiple SDK writes (`write_question`, `record_decision`, `link_entities`,
#: `_mitigate_operator`, `_annotate_operator`), ``cache_fold_denial_scope``
#: consumes ``_CACHE_FOLD_DENIED`` once at door entry and holds the verdict in
#: this ContextVar for the duration of the ``with`` block, resetting it in
#: ``finally`` so the verdict never leaks past the door while every sub-write
#: within the door honors the same denial.
_ACTIVE_DENIAL_SCOPE: ContextVar[CacheFoldDenial | None] = ContextVar(
    "tortoise_active_denial_scope", default=None)


def cache_fold_denial() -> CacheFoldDenial | None:
    """CONSUME the derived cache's over-cap verdict for the write in flight.

    Consume-once by design: the fold asks this question at the moment it is about
    to touch the cache, and a verdict that outlived one fold would silently deny
    the NEXT write in the same context. Inside an active
    :func:`cache_fold_denial_scope` (#16385), returns the scoped denial without
    clearing it — the scope's ``finally`` owns the lifetime for that multi-step
    door. Answers ``None`` for every write whose door did not publish one —
    which is the unarmed, un-tenanted (stdio/operator) and not-truth-carried
    cases alike, all of which fold exactly as before.
    """
    scoped = _ACTIVE_DENIAL_SCOPE.get()
    if scoped is not None:
        _LAST_DENIAL_CONSUMED.set(scoped)
        return scoped
    denial = _CACHE_FOLD_DENIED.get()
    _CACHE_FOLD_DENIED.set(None)
    # Always written — a `None` consume must clear any earlier marker, or a
    # later non-denial skip would be attributed to a stale verdict.
    _LAST_DENIAL_CONSUMED.set(denial)
    return denial


def has_cache_fold_denial() -> bool:
    """Return True if a ``CacheFoldDenial`` is active or pending, without consuming it (#16385)."""
    return _ACTIVE_DENIAL_SCOPE.get() is not None or _CACHE_FOLD_DENIED.get() is not None


_SCOPE_UNSET = object()


@contextlib.contextmanager
def cache_fold_denial_scope(denial=_SCOPE_UNSET):
    """Bind the current write's :class:`CacheFoldDenial` across a multi-step door (#16385).

    With no argument (default), consumes ``_CACHE_FOLD_DENIED`` once on entry
    (preserving consume-once at the door boundary) and exposes that same verdict
    to every sub-write inside the block via :func:`cache_fold_denial`. When an
    explicit *denial* (``CacheFoldDenial`` or ``None``) is supplied — e.g. a
    verdict returned as data across a thread-pool boundary from
    ``_check_org_limit_off_loop`` — binds that verdict directly into
    ``_ACTIVE_DENIAL_SCOPE`` for the worker thread. Nested scopes inherit an
    already-active verdict without re-consuming or clearing it prematurely. On
    exit (including exceptions), resets ``_ACTIVE_DENIAL_SCOPE`` and clears
    ``_CACHE_FOLD_DENIED`` so no verdict can leak past the door.
    """
    existing = _ACTIVE_DENIAL_SCOPE.get()
    if existing is not None and denial is _SCOPE_UNSET:
        yield existing
        return
    if denial is _SCOPE_UNSET:
        bound = _CACHE_FOLD_DENIED.get()
        _CACHE_FOLD_DENIED.set(None)
    else:
        bound = denial
        _CACHE_FOLD_DENIED.set(None)
    token = _ACTIVE_DENIAL_SCOPE.set(bound)
    try:
        yield bound
    finally:
        _ACTIVE_DENIAL_SCOPE.reset(token)
        _CACHE_FOLD_DENIED.set(None)
        _LAST_DENIAL_CONSUMED.set(None)


#: #17485 — the denial the FOLD just consumed in this context. `note_cache_fold_skipped`
#: reads it so a skip is attributed to the verdict that actually caused it (and
#: consumes it there), instead of reading a longer-lived published copy that could
#: attach a PREVIOUS write's verdict to a fold that skipped for another reason.
_LAST_DENIAL_CONSUMED: ContextVar[CacheFoldDenial | None] = ContextVar(
    "tortoise_cache_fold_last_consumed", default=None)

#: #17485 — the denial that made THIS write's cache fold SKIP. Read by the
#: write doors to disclose `residency: record-only` + `cache_fold_denied: true`
#: and the figures the gate compared, instead of returning a plain success.
#: The doors that read it CLEAR it at entry (`_clear_cache_fold_skipped`), so a
#: write whose door never discloses cannot leak its verdict onto the next one.
_FOLD_SKIPPED_FOR_WRITE: ContextVar[CacheFoldDenial | None] = ContextVar(
    "tortoise_cache_fold_skipped_for_write", default=None)


def note_cache_fold_skipped() -> None:
    """Record that the fold for THIS write was skipped by a CacheFoldDenial."""
    denial = _ACTIVE_DENIAL_SCOPE.get() or _LAST_DENIAL_CONSUMED.get()
    _LAST_DENIAL_CONSUMED.set(None)
    if denial is not None:
        _FOLD_SKIPPED_FOR_WRITE.set(denial)


def cache_fold_skipped_denial() -> CacheFoldDenial | None:
    """The denial that skipped THIS write's cache fold, or ``None`` (#17485)."""
    return _FOLD_SKIPPED_FOR_WRITE.get()


def clear_cache_fold_skipped() -> None:
    """Forget the fold-skip disclosure (door entry / after the reply is built)."""
    _FOLD_SKIPPED_FOR_WRITE.set(None)
    _LAST_DENIAL_CONSUMED.set(None)


def restore_published_cache_fold_denial(denial: CacheFoldDenial | None) -> None:
    """Restore a denial consumed by a scoped door that aborted mid-record (#17493).

    A scope's ``finally`` clears the consumed verdict; a multi-record door that
    catches a failed record and continues must still hold the same over-cap
    verdict for the remaining records. Never overwrites a live scope/pending
    verdict, so an enclosing door's own verdict stays authoritative.
    """
    if denial is not None and not has_cache_fold_denial():
        _CACHE_FOLD_DENIED.set(denial)


def discard_published_cache_fold_denial() -> None:
    """Discard an unconsumed top-level denial without wiping an enclosing scope (#16385).

    Called by unit-level raise guards (``_spends_the_verdict_on_raise_13829``)
    and non-folding arms: clears ``_CACHE_FOLD_DENIED`` so an unconsumed verdict
    never leaks, while leaving any enclosing :func:`cache_fold_denial_scope`
    intact (its own ``finally`` handles cleanup when the outer door exits).
    """
    _CACHE_FOLD_DENIED.set(None)
    _LAST_DENIAL_CONSUMED.set(None)


def clear_cache_fold_denial() -> None:
    """Forget any published denial — called at DOOR ENTRY, once per write.

    The freshness half of consume-once: a gate call that does not reach a
    derived dimension (``resource="api_keys"``, an unlimited tier, a refused
    earlier dimension) cannot publish a denial, so without this reset a verdict
    from an earlier write in the same context could be consumed by a later one.

    ⛔ THERE IS NO RE-PUBLISH COUNTERPART, ON PURPOSE (#13134 review round 2).
    ``enforce_allowances`` SETS this ContextVar for a fold in its own context;
    a door whose gate and fold run in DIFFERENT contexts (the hosted capture:
    the gate rides ``_graph_offload``'s copy, the fold rides a capture-pool
    submission) carries the verdict to that fold as an ARGUMENT instead
    (``_write_session_and_turns(cache_fold_denial=…)``). An earlier revision of
    this module exposed ``publish_cache_fold_denial`` for the door to put the
    verdict back into the REQUEST context, and the door never cleared it: every
    out-of-scope fold the request submitted afterwards — the extraction Event,
    the session ``:Source``, extracted Points — consumed a verdict about a
    write that had already happened, and ``_create_point`` REFUSES a point whose
    verdict it cannot cover. That is the #13829 rule this docstring states: a
    verdict must never outlive the write it describes. A door that genuinely
    needs cross-context publication must add it together with its exit clear;
    none does today.
    """
    _CACHE_FOLD_DENIED.set(None)
    _ACTIVE_DENIAL_SCOPE.set(None)
    _LAST_DENIAL_CONSUMED.set(None)
    _FOLD_SKIPPED_FOR_WRITE.set(None)


def _finite_used(reading: MeterReading, dim: AllowanceDimension,
                 org_id: str) -> float:
    """The reading's figure as a FINITE float, or a refusal (#3665/#4051).

    ⛔ ``nan >= allowance`` is False, so a NaN reading would SILENTLY PASS (a
    disarmed allowance), and ``inf`` would raise a bare OverflowError out of
    ``int(used)`` — an unmapped 500 this module promises never to produce. And a
    reading that is not number-LIKE at all (``None``, ``"five"``, an arbitrary
    object) would raise a bare TypeError at the comparison. So the figure is
    COERCED once, here, and every shape that does not coerce to a FINITE float is
    REFUSED.

    ⚠️ Coercion, not a type gate — and the honest statement matters more than a
    tidier one (#9567 review round 12, P2). ``float()`` accepts a NUMERIC STRING:
    ``MeterReading(used="5")`` is read as ``5.0``, and ``used="1e9"`` is refused
    as OVER the cap, not as non-numeric. That is sound for what this refusal
    exists to stop (never a silently-passing or uncomparable figure — the two
    shipped meters both hand back a float), and a stricter
    ``isinstance(used, (int, float))`` gate would refuse a ``Decimal`` meter for
    its TYPE rather than its value.
    """
    raw_used = getattr(reading, "used", None)
    try:
        used = float(raw_used)
    except (TypeError, ValueError):
        _logger.error(
            "allowance reading non-numeric (fail-closed): team=%s "
            "dimension=%s used=%r", org_id, dim.dimension, raw_used)
        raise QuotaCheckError(
            f"{dim.dimension} usage reading for team {org_id!r} is not a "
            f"number ({raw_used!r}) — refusing to enforce "
            f"{dim.limit_key} from it") from None
    if not math.isfinite(used):
        _logger.error(
            "allowance reading non-finite (fail-closed): team=%s "
            "dimension=%s used=%r", org_id, dim.dimension, used)
        raise QuotaCheckError(
            f"{dim.dimension} usage reading for team {org_id!r} is not a "
            f"finite number ({used!r}) — refusing to enforce "
            f"{dim.limit_key} from it")
    return used


#: The hook a door supplies so an over-budget projection can make room instead of
#: refusing (#13989). It is handed the dimension, the org that is over, its
#: CONFIGURED ``allowance`` and the ``refuse_at`` the gate derived from it, and it
#: returns True when it MEASURED the store back under the stop. False (or a raise)
#: leaves today's enforcement untouched.
#:
#: ⛔ THE GATE'S READING IS DELIBERATELY NOT HANDED OVER (`used` is only logged).
#: The hook is a MUTATION, and the gate re-reads the meter itself so a hook's word
#: can never authorise a write. A hook that needs the figure must therefore read it
#: the way the gate does — BUILD the door's own meter with the door's own handle
#: (``make_live_graph_storage_meter(sdk)``) and CALL it with ``org_id``, as
#: ``quota._graph_storage_write_seams`` does; ``_graph_storage_mb(org_id)`` only
#: under ``TORTOISE_LIVE_GRAPH_METER=0`` (review cycles 10-11, P3: naming the
#: ledger alone sends a hook author to the instrument that produced the #13989
#: defect, and ``make_live_graph_storage_meter(org_id)`` passes the ORG where the
#: SDK belongs, silently reading the ledger); treating the two numbers
#: it IS given as (used, target) computes a negative excess and turns an empty pass
#: into a claimed success (measured — the `#13989` review's P1).
MakeRoom = Callable[[AllowanceDimension, str, float, float], bool]

#: The non-blocking background eviction trigger (#15576). Handed the dimension,
#: org, configured allowance, the stop and the current reading; it must return
#: immediately (scheduling work out of band) and never raise into the gate.
ScheduleBackgroundEviction = Callable[
    [AllowanceDimension, str, float, float, float], bool]


def _make_room(*, dim: AllowanceDimension, org_id: str, allowance: float,
               refuse_at: float, used: float,
               make_room: MakeRoom | None) -> str | None:
    """Attempt ONE bounded make-room pass. Returns a log line, or ``None``.

    ⛔ IT NEVER DECIDES THE WRITE. The gate re-reads the meter itself after this
    returns, so a hook that claims success without moving anything changes
    nothing — the refusal then fires on the re-read figure. That inversion is
    deliberate: the hook is a MUTATION, and a mutation must never be able to
    authorise a write on its own word.

    A hook that RAISES is contained here: an eviction fault must not become the
    refusal a tenant sees, and it must not stop the gate's own decision either.
    """
    try:
        moved = make_room(dim, org_id, allowance, refuse_at)
    except Exception:
        _logger.warning(
            "make-room hook failed (dimension=%s team=%s used=%s stop=%s) — "
            "enforcing on the un-refreshed reading",
            dim.dimension, org_id, used, refuse_at, exc_info=True)
        return None
    if moved is not True:
        return None
    return (f"make room (#13989): team={org_id} dimension={dim.dimension} "
            f"used={used} stop={refuse_at}")


def _hard_stop(dim: AllowanceDimension, allowance: float,
               reading: MeterReading) -> float:
    """The figure at which a WRITE is refused — the cap or a measured deadband.

    An EXACT dimension compares at its cap (``refuse_at == 1.0``, unchanged).

    An ESTIMATED one has two cases, and which one applies is the READING's fact,
    not a preference:

    * **the dispersion is UNMEASURED** (one repeat — what every production write
      records today) → the declared policy margin, ``allowance * band.refuse_at``.
      That is a MARGIN, not a measurement, and the refusal says so.
    * **the dispersion IS measured** (``repeats >= 2``) → the stop is derived from
      the reading's own OBSERVED MINIMUM: refuse only once the LOWEST sample the
      instrument took is itself over the cap, i.e. ``
      used - (used - low) >= allowance ``, which in threshold form is
      ``allowance + (used - low)``. ⛔ The half-spread shortcut (``used -
      spread/2``) is NOT this number: ``used`` is the median of the repeats, so
      with repeats ``[50, 200, 201]`` the half-spread would put the low end at
      124.5 while the lowest SAMPLE was 50. Using the recorded minimum is the only
      form of the claim that is true of the instrument.

    ⛔ THE SPREAD IS NOT REQUIRED FOR THE BAND TO EXIST (#13102 P1-2). What is
    forbidden is claiming the band rests on a measurement the gate never read —
    which is what the previous wording did.
    """
    declared = allowance * dim.cap_band.refuse_at
    # ⛔ A MEASURED RANGE IS THE PAIR. ``low`` without ``spread`` is not a
    # measurement the refusal can render (and vice versa), so a half-set reading
    # falls back to the declared margin instead of crashing the formatter — the
    # reading's own contract is that both come from ``_dispersion`` or neither
    # does, and a caller that hand-builds one must not be able to break the
    # refusal path.
    if (dim.cap_band.refuse_at == 1.0 or reading.low is None
            or reading.spread is None):
        return declared
    return allowance + (reading.used - reading.low)


def _warn_at_cap(dim: AllowanceDimension, org_id: str, used: float,
                 allowance: float, refuse_at: float) -> None:
    """WARN that an estimated reading has reached its cap — throttled.

    The write still proceeds and reads are untouched: this is a signal that the
    measured figure has reached the cap, NOT a refusal formed from a number whose
    precision cannot carry one. Throttled per ``(org, dimension)`` because the band
    is entered by EVERY gated write while a tenant sits between its cap and its
    hard stop (#13102 P2).
    """
    if not _signal_allowed(org_id, dim, "at_cap"):
        return
    _logger.warning(
        "%s (warning only, estimated reading): team=%s "
        "dimension=%s used=%s cap=%s hard_stop=%s",
        AT_CAP_WARNING, org_id, dim.dimension, used, allowance, refuse_at)


def _plan_phrase(limits: Mapping[str, Any]) -> str:
    """``" on the Builder plan"`` — the tier named as the CUSTOMER was sold it.

    ⛔ THE IDENTIFIER IS NOT THE NAME (#4336, owner-filed, landed 2026-09-21):
    *"The tier previously called **Pro** is presented to users as **Builder**.
    The internal tier key stays ``pro``."* This refusal is the ONE sentence in
    which a paying tenant reads its own plan's name, and it rendered the raw
    identifier — measured on the deployed graph (#13526: *"102 MB **on the pro
    plan**, used 329"*), i.e. exactly the drift
    :func:`pricing.tier_display_name` exists to prevent. ``pro`` is a data value
    in the control plane, not a word any customer bought.

    ⚠️ A RESOLVER FAULT MUST NOT TURN THIS REFUSAL INTO A 500 (#3981). The
    caller refuses the write either way; if the display-name map cannot be
    resolved (``pricing.json`` declaring a tier that ``TIER_DISPLAY_NAMES`` does
    not label, which ``tier_display_names`` raises for BY DESIGN so it cannot
    ship as a rendered page), the plan clause is DROPPED and the fault is
    reported to the operator — never a new user-facing failure over our own
    artifact state, and never the raw identifier rendered as a plan name.
    """
    tier = limits.get("tier")
    if not tier:
        return ""
    try:
        name = _tier_display_name(str(tier))
    except KeyError:
        _logger.error(
            "allowance refusal cannot name the plan: pricing declares a tier "
            "with no display name (%r) — the plan clause is omitted (#4336)",
            tier)
        return ""
    return f" on the {name} plan"


def _reading(dim: AllowanceDimension, org_id: str,
             meters: Mapping[str, Callable[[str], MeterReading | None]] | None,
             *, observed_only: bool,
             silence_served: frozenset[str] = frozenset()) -> MeterReading | None:
    """Call one dimension's meter. ``observed_only`` swallows every fault.

    ``observed_only`` is the UNLIMITED path (a key present with ``None``): the
    dimension must still be METERED, but there is no allowance to enforce, so a
    broken meter is LOGGED and cannot refuse a write nobody capped.
    """
    if dim.blocked and not observed_only:
        # A dimension whose meter our own contract forbids capping on is BLOCKED:
        # configuring it REFUSES, and no reading is taken (a `meters=` override
        # cannot un-block it — that is the point of the declaration).
        _logger.error(
            "allowance dimension BLOCKED (fail-closed): team=%s dimension=%s",
            org_id, dim.dimension)
        raise QuotaCheckError(
            f"dimension {dim.dimension!r} has an allowance configured for team "
            f"{org_id!r} but is {BLOCKED.upper()} — {dim.blocked_reason}")
    meter = (meters or {}).get(dim.dimension, dim.meter)
    if meter is None:
        if observed_only:
            return None
        # ⛔ A missing meter is NOT a blocked dimension (#9567 review round 12,
        # P2). The two states are different and a fail-closed refusal must not
        # misdescribe its own, so THIS branch names only the state it is in —
        # "no meter plumbed" — and never a ruling: the BLOCKED message used to
        # be reused here with ``dim.blocked_reason`` None, inventing a ruling
        # that does not exist.
        #
        # ⛔ The BLOCKED state needs no arm HERE: the guard at the top of this
        # function already raises for every ``dim.blocked`` that carries an
        # allowance, so this point is reached only when ``observed_only`` is
        # NOT set (that mode returns on the line above) AND ``dim.blocked`` is
        # False. A ``if dim.blocked:`` re-check was
        # present and could never run (main-repair, 2026-11-04: probed with a
        # blocked dimension whose meter is suppressed through the ``meters=``
        # seam — the TOP guard fires, line-for-line, and the inner arm never
        # does). Removed rather than left as dead code, because an unreachable
        # arm with a reachability rationale invites a reader to trust a path
        # that does not exist.
        _logger.error(
            "allowance dimension has no meter (fail-closed): team=%s "
            "dimension=%s", org_id, dim.dimension)
        raise QuotaCheckError(
            f"dimension {dim.dimension!r} has an allowance configured for team "
            f"{org_id!r} but has no meter plumbed — nothing can measure "
            f"{dim.limit_key}, so the allowance cannot be enforced")
    try:
        reading = meter(org_id)
    except Exception as e:
        if observed_only:
            _logger.warning(
                "allowance meter failed (dimension unlimited, no refusal): "
                "team=%s dimension=%s error=%r", org_id, dim.dimension, e)
            return None
        if dim.unmeasured_is_unarmed:
            # THE P0 (#13102): no reading is NEVER a refusal on a dimension whose
            # figure is written by a SCHEDULED job. Refusing here is what turned a
            # stopped sweep into a customer-wide write outage with a message that
            # blamed the tenant's own usage.
            _served_unmeasured(dim, org_id, getattr(e, "reason", "meter_error"))
            return None
        _logger.error(
            "allowance meter failed (fail-closed, tenant refused): team=%s "
            "dimension=%s error=%r", org_id, dim.dimension, e, exc_info=True)
        # ⛔ The cause is NEVER interpolated (#15647). This text reaches the
        # tenant body via `_raise_quota_check_failed`'s
        # `detail=f"Quota check failed: {error}"` (`hosted_api`), so a
        # control-plane fault rendered here shipped the RPC name and the
        # upstream host/port to the customer. `org_id` stays — it is the
        # caller's OWN tenant, not foreign state. The fault is at ERROR above.
        raise QuotaCheckError(
            f"{dim.dimension} usage could not be measured for team {org_id!r} "
            "- refusing rather than reading the figure as unlimited") from e
    if reading is not None and reading is not ABSENT \
            and not isinstance(reading, MeterReading):
        # ONE type gate, here, instead of validating each field where it is read
        # (`.used`, `.measured_at`, `.note`, `.estimated`): a meter returning
        # anything else — a bare number, a SimpleNamespace missing a field —
        # would otherwise escape as a bare AttributeError, i.e. an unmapped 500
        # (review rounds 6-7).
        if observed_only:
            _logger.warning(
                "allowance meter returned %s, not a reading (dimension "
                "unlimited, no refusal): team=%s dimension=%s",
                type(reading).__name__, org_id, dim.dimension)
            reading = None
        elif dim.unmeasured_is_unarmed:
            _served_unmeasured(dim, org_id, "non_reading",
                               record=dim.dimension not in silence_served)
            return None
        else:
            _logger.error(
                "allowance meter returned a non-reading (fail-closed): "
                "team=%s dimension=%s type=%s", org_id, dim.dimension,
                type(reading).__name__)
            raise QuotaCheckError(
                f"{dim.dimension} usage reading for team {org_id!r} is not a "
                f"reading ({type(reading).__name__}) — refusing to enforce "
                f"{dim.limit_key} from it")
    if reading is ABSENT and dim.absent_is_zero:
        # The per-dimension ABSENCE semantics: "no ledger row for this window" is
        # a fact, not an unmeasurable figure — and the row is created by a
        # SCHEDULED writer, never by the operation being refused, so refusing can
        # never make it appear. Declared on the dimension, consumed HERE, so a
        # future dimension gets the behaviour from its declaration instead of from
        # a meter-specific branch (and a GAUGE that declares nothing stays strict,
        # which is what keeps a missing gauge a refusal). It RETURNS rather than
        # falling through on purpose: a row that does not exist has no AGE, so the
        # staleness bound below must not be applied to it.
        if dim.unmeasured_is_unarmed and not observed_only:
            # ⛔ LOUD, BUT NOT AN INCIDENT: this is the state of EVERY new tenant
            # and of EVERY tenant at each billing-window boundary, so the signal
            # is a throttled log + a counter rather than a page (see
            # ``_OPERATOR_FAULT_REASONS``). It is still stated, because "the cap
            # is not binding for this org" is exactly the fact an operator needs
            # to see when deciding whether #9559 has been wired.
            #
            # ⛔ ``and not observed_only`` (#13102 review round 8, F2): on the
            # UNLIMITED path (``allowance is None``, or the artifact's ``0``
            # unset sentinel with ``zero_means_unarmed``) NOTHING is armed, so
            # the two causal claims this signal makes are both false — nothing
            # is under-enforced, and no reading will ever make a cap bind. The
            # counter is the instrument #9559 reads to tell "the meter never
            # reports for a PAID tenant" from "free-tier traffic exists", so
            # counting an unarmed dimension here destroyed that distinction.
            # Every neighbouring branch already handles the unlimited case
            # explicitly (a fault logs "dimension unlimited, no refusal" and
            # does not touch the counter; so does a non-reading); ``absent`` was
            # the one that did not. The ARMED-tenant regression this signal
            # exists for is untouched: a configured allowance takes
            # ``observed_only=False`` and still counts + logs.
            _served_unmeasured(dim, org_id, "absent",
                               record=dim.dimension not in silence_served)
        return MeterReading(used=0.0, measured_at=None, estimated=False,
                            note="no usage metered in this window")
    if reading is ABSENT:
        # Absence with NO declared flow semantics is still no reading.
        reading = None
    if reading is None:
        if observed_only:
            return None
        if dim.unmeasured_is_unarmed:
            _served_unmeasured(dim, org_id, "no_reading",
                               record=dim.dimension not in silence_served)
            return None
        _logger.error(
            "allowance unmeasurable (fail-closed): team=%s dimension=%s "
            "reason=no_reading", org_id, dim.dimension)
        raise QuotaCheckError(
            f"{dim.dimension} usage has no reading for team {org_id!r} and an "
            f"allowance of {dim.limit_key} is configured — refusing to fail "
            f"open (#686)")
    if _stale(reading, dim):
        if observed_only:
            return reading
        if dim.unmeasured_is_unarmed:
            # A stale gauge describes a graph that no longer exists. Enforcing it
            # would decide from a number we cannot defend, and refusing it turns
            # "the sweep stopped" into "the tenant cannot write" — neither is
            # acceptable, so the cap is UNARMED and the operator is told.
            _served_unmeasured(dim, org_id, "stale",
                               record=dim.dimension not in silence_served)
            return None
        _logger.error(
            "allowance reading stale (fail-closed): team=%s dimension=%s "
            "measured_at=%s bound=%ss", org_id, dim.dimension,
            reading.measured_at, dim.stale_after_seconds)
        raise QuotaCheckError(
            f"{dim.dimension} reading for team {org_id!r} is older than "
            f"{dim.stale_after_seconds}s (measured_at={reading.measured_at!r}) "
            f"— refusing to enforce {dim.limit_key} from a stale figure")
    return reading


def enforce_allowances(
        limits: dict | None, *, org_id: str | None = None, resource: str = "points",
        meters: Mapping[str, Callable[[str], MeterReading | None]] | None = None,
        truth_carried: bool = False,
        make_room: MakeRoom | None = None,
        schedule_bg_eviction: ScheduleBackgroundEviction | None = None,
        silence_served: frozenset[str] = frozenset(),
) -> CacheFoldDenial | None:
    """Apply every CONFIGURED dimension allowance. Unconfigured ones are inert.

    Args:
        limits: the SAME resolved limits dict ``quota.enforce_org_limit``
            receives. ``None`` or no ``org_id`` → skip (stdio/operator).
        org_id: resolved org, defaulting to ``limits["org_id"]``.
        resource: the quota resource being gated; only
            :data:`ALLOWANCE_GATED_RESOURCES` are checked (a key mint cannot move
            a storage meter).
        meters: optional per-dimension meter overrides, keyed by DECLARED
            dimension name. ⛔ THE PRODUCTION WRITE DOOR SUPPLIES ONE (review
            cycle 12, P3 — this said the opposite): `quota.enforce_org_limit`
            passes `make_live_graph_storage_meter(sdk)` for `graph_storage`, and
            `org_quota_state` passes a pre-computed reading, so `meters=` is BOTH
            the production path for that dimension and the seam a non-gating
            reader uses (D11/D12's "a reading supplied"). A dimension not named
            here still resolves its own instrument.
        truth_carried: the CALLER's statement that this write reaches the record
            (the journal is its commit point, ``#7951``) BEFORE any derived store
            is touched, so an over-cap reading on a ``derived_layer`` dimension
            may degrade that store instead of refusing the write (#13829).

            ⛔ ``False`` BY DEFAULT IS THE WHOLE SAFETY PROPERTY. A dimension
            measuring a derived store is still the ONLY durable copy of the write
            on a door that has not proven it reaches the record — there, failing
            the write is not the inversion, it is the honest behaviour of a
            system whose truth has not moved yet (#13526's own standards check
            names that exception verbatim). So an UNOPENED door keeps today's
            refusal, and opting in is a deliberate act with a proof behind it
            (the door consumes :func:`cache_fold_denial` where it writes the
            cache, and appends first). An unenumerated path is an UNPROVEN path
            and keeps the refusal.

        make_room: the door's HOOK that tries to move the coldest usage off a
            DERIVED store before this dimension refuses (#13989). It is attempted
            once, only on a dimension that declares ``evictable_by_policy``, and
            only when the reading is at or over the hard stop. ⛔ Nothing it
            returns is trusted: the gate RE-READS the meter afterwards and decides
            on the fresh figure, so a hook that freed nothing cannot serve a
            write. ``None`` (the default) is today's behaviour exactly.

            On the opted-in arm an over-cap reading is NOT raised: the verdict is
            published as a :class:`CacheFoldDenial` for the chokepoint to consume
            and the write is served. The operator signal
            (``allowance exceeded`` warning + the denial's own ``detail``) is
            unchanged — this changes WHERE the cap binds, not whether it is
            reported.

        schedule_bg_eviction: optional non-blocking trigger (#15576, #16061)
            invoked on an ``evictable_by_policy`` dimension whenever usage is in
            the ``warn_at <= used < refuse_at`` band OR remains ``>= refuse_at``
            after the bounded synchronous ``make_room`` pass. It schedules an
            out-of-band drain below the cap without blocking the write; any
            fault is contained here. ``None`` (the default) is today's behaviour.

    Raises:
        QuotaExceededError: at/over a configured allowance (names the dimension).
        QuotaCheckError: configured but unmeasurable, stale, blocked or with an
            unreadable limit value (fail closed) — EXCEPT on a dimension that
            declares ``unmeasured_is_unarmed``, where an unmeasurable/stale
            reading serves the write and signals the operator instead (#13102).

    Returns:
        The :class:`CacheFoldDenial` this call published, or ``None``. The same
        object also rides the ContextVar for a fold in THIS context; the return
        value exists for a door whose fold runs somewhere else (#13134: the
        hosted capture gate rides ``_graph_offload``, under a COPY of the request
        context, and the write rides the capture pool — a copy more). On a raise
        nothing is published, so a refused write can never leave a verdict
        behind.
    """
    if limits is None:
        return None
    org_id = org_id or limits.get("org_id")
    if not org_id:
        return None
    if resource not in ALLOWANCE_GATED_RESOURCES:
        return None
    # ⛔ "PUBLISHED ONLY FOR A SERVED WRITE" IS A PROPERTY, NOT A HOPE (#13829).
    # A derived-layer dimension can publish a cache-fold denial and a LATER
    # dimension in this same loop can then refuse the write — the denial would
    # outlive the write it describes and could be consumed by the next fold in
    # this context, silently denying a cache write nobody capped. So every exit
    # that is not a served write clears it. ``_DERIVED_DIMENSION_PUBLISHED``
    # tracks whether this call published at all, so the ordinary path pays a
    # boolean and nothing else.
    # ⚠️ An OUT-PARAM, not a return value: the loop can RAISE after publishing, so
    # a return value is never delivered on the one path this guarantee exists for.
    _published: list[bool] = []
    try:
        return _enforce_each_dimension(
            limits, org_id=org_id, resource=resource, meters=meters,
            truth_carried=truth_carried, published=_published,
            make_room=make_room,
            schedule_bg_eviction=schedule_bg_eviction,
            silence_served=silence_served)
    except BaseException:
        if _published:
            _CACHE_FOLD_DENIED.set(None)
        raise


def read_dimension(dimension: str, org_id: str,
                   meter: Callable[[str], MeterReading | None] | None = None,
                   ) -> MeterReading | None:
    """ONE declared dimension's metered reading for ``org_id`` — READ-ONLY.

    The gate's own instrument, exposed for a consumer that must agree with the
    gate WITHOUT gating anything: the capacity notices (#13998) report
    "{n}% of the capacity included in your plan", and a second meter there would
    be a second answer to one question — the disagreement that notice exists to
    make impossible.

    ⛔ NOT A GATING API. It never refuses, never raises for a meter failure, and
    never signals: a caller that must not guess gets ``None`` and says so. It
    also cannot be used to bypass a cap — enforcement stays in
    :func:`enforce_allowances` and reads the meters through its own path.

    ⛔ THE DIMENSION'S OWN AGE BOUND APPLIES (:func:`_stale`), because a reading
    the gate itself will not act on must not be reported as a figure either. A
    stale gauge describes a graph that may no longer exist — the gate treats it as
    UNARMED (#13102 P0-1) — and a customer-facing notice built on it would state
    "you are at 100 %" from a number nobody can defend, on a one-shot send that
    cannot be corrected (#14038 review, P2: measured — a 5-day-old 110 MB reading
    against a 102 MB allowance produced a 100 % notice while the gate's own
    `_stale` verdict was True). An unterminated/unparseable `measured_at` counts
    as stale, the same rule `_stale` applies.

    ``None`` means NO USABLE READING, and it deliberately folds three states that
    a *gating* decision must keep apart (``ABSENT`` — nobody has measured this
    window yet / a meter fault / a dimension with no meter). A consumer that
    needs the distinction asks the meter itself; one that must not guess does not
    need it, because all three mean "do not state a figure".

    Raises ``KeyError`` for an undeclared dimension name — the same loud failure
    ``_dimension`` gives at import, so a typo cannot silently read nothing.

    ``meter`` overrides the dimension's declared meter for THIS read — the seam
    the capacity notice uses to ask for the CACHE-ONLY live figure (#15822
    review cycle 4, P2): after the write gate moved to the live meter, the
    declared ledger meter would answer a number the gate no longer refuses on.
    """
    declared = {dim.dimension: dim for dim in DIMENSIONS}
    dim = declared[dimension]
    meter = meter if meter is not None else dim.meter
    if meter is None:
        return None
    try:
        reading = meter(org_id)
    except MeterUnavailable as e:
        _logger.warning(
            "allowance read (no refusal): team=%s dimension=%s has no usable "
            "reading (%s)", org_id, dim.dimension, e)
        return None
    except Exception:
        _logger.warning(
            "allowance read (no refusal): team=%s dimension=%s meter raised",
            org_id, dim.dimension, exc_info=True)
        return None
    if reading is None or reading is ABSENT:
        return None
    if not isinstance(reading, MeterReading):
        # The SAME type gate the gating path carries (see `_enforce_each_dimension`):
        # a meter returning anything else — a bare number, a SimpleNamespace missing
        # a field — reaches `_stale` below and escapes as a bare `AttributeError`,
        # which contradicts this function's own "never raises for a meter failure"
        # and loses the `no-reading` reason the notices exist to log (#14038 review,
        # P3: measured with the `graph_storage` meter replaced by
        # `lambda org: 90.0` — `read_dimension` raised instead of returning None).
        _logger.warning(
            "allowance read (no refusal): team=%s dimension=%s meter returned "
            "%s, not a reading — reporting NO reading",
            org_id, dim.dimension, type(reading).__name__)
        return None
    if _stale(reading, dim):
        _logger.warning(
            "allowance read (no refusal): team=%s dimension=%s has a reading "
            "older than its %ss bound (measured_at=%r) — reporting NO reading",
            org_id, dim.dimension, dim.stale_after_seconds,
            reading.measured_at)
        return None
    return reading


def _enforce_each_dimension(
        limits: dict, *, org_id: str, resource: str,
        meters: Mapping[str, Callable[[str], MeterReading | None]] | None,
        truth_carried: bool, published: list[bool],
        make_room: MakeRoom | None = None,
        schedule_bg_eviction: ScheduleBackgroundEviction | None = None,
        silence_served: frozenset[str] = frozenset(),
) -> CacheFoldDenial | None:
    """The dimension loop of :func:`enforce_allowances`.

    Split out ONLY so the caller can make "a denial never outlives the write it
    describes" an ``except`` rather than a comment; it records that it published
    into ``published`` (see the caller for why that is an out-param). The loop
    body is otherwise exactly the one it has always been.

    RETURNS the :class:`CacheFoldDenial` it published, if any (#13134). It is the
    same object the ContextVar carries, handed back as DATA so a caller whose
    FOLD runs in a different context from this gate can still carry the verdict
    there — the hosted capture lane is exactly that shape (the gate rides
    ``_graph_offload``, which runs the callable under a COPY of the caller's
    context, so a ContextVar set in here never reaches the request, and the
    capture write is a further off-loop submission of its own).
    """
    denial: CacheFoldDenial | None = None
    for dim in DIMENSIONS:
        if resource not in dim.resources:
            continue  # this door cannot move THIS dimension's meter
        if dim.limit_key not in limits:
            continue  # ABSENT = unlimited. No invented cap, and the dimension
            #           keeps being metered by its own writer.
        allowance = _limit(limits.get(dim.limit_key), dim, org_id)
        if allowance is None or (allowance == 0 and dim.zero_means_unarmed):
            # ``None`` is the documented unlimited; a ZERO amount on a dimension
            # that declares ``zero_means_unarmed`` is the artifact's UNSET
            # sentinel (see ``graph_storage``) and is equally unarmed.
            # Both still METER: unset is not a reason to stop measuring.
            _reading(dim, org_id, meters, observed_only=True,
                     silence_served=silence_served)
            continue
        if allowance < 0:
            # ⛔ NEGATIVE IS NOT A SENTINEL (#13102 review, P3). The artifact
            # spells "unset" as 0, so a negative is a corrupt figure — and
            # reading ``allowance <= 0`` as unarmed made it fail OPEN (uncapped)
            # on a paid tier, while the money path refuses the same value. A
            # non-positive amount is only ever the sentinel when it IS zero.
            _logger.error(
                "allowance limit negative (fail-closed): team=%s dimension=%s "
                "field=%s value=%r", org_id, dim.dimension, dim.limit_key,
                allowance)
            raise QuotaCheckError(
                f"team limits {dim.limit_key} is negative for dimension "
                f"{dim.dimension!r} ({allowance!r}) — an unset amount is 0, "
                f"never a negative figure")
        reading = _reading(dim, org_id, meters, observed_only=False,
                     silence_served=silence_served)
        if reading is None:
            # ⛔ REACHED ONLY FOR A DIMENSION THAT DECLARES
            # ``unmeasured_is_unarmed`` (#13102 P0-1). Every other dimension
            # raises inside ``_reading``, so this is not a widened fail-open: it is
            # the DECLARED behaviour of a dimension whose figure is written by a
            # scheduled job. ``_reading`` has already fired the operator signal
            # (log + counter, and a durable incident for the reasons that mean our
            # plumbing failed); the write is SERVED and the cap does not bind.
            continue
        # #3665's trap, in the other direction: a NaN/inf/non-numeric reading is a
        # REFUSAL, never a silently-passing figure (see `_finite_used`).
        used = _finite_used(reading, dim, org_id)
        band = dim.cap_band
        refuse_at = _hard_stop(dim, allowance, reading)
        warn_at = allowance * band.warn_at
        if dim.dimension == "graph_storage":
            _remember_graph_storage_headroom(org_id, allowance, warn_at, refuse_at, used)
        # ── #13989: MAKE ROOM BEFORE REFUSING (and re-read to prove it) ─────
        # The projection is a DERIVED cache, so being over its budget is not a
        # reason to refuse a write — it is a reason to move the coldest usage off
        # it. One bounded pass; then the gate RE-READS the meter and decides on the
        # fresh figure, so a hook that did not actually free anything cannot serves
        # the write by claiming it did.
        if (used >= refuse_at and dim.evictable_by_policy and make_room is not None
                and not (dim.derived_layer and truth_carried
                         and _bg_eviction_in_flight(org_id))):
            moved_note = _make_room(
                dim=dim, org_id=org_id, allowance=allowance,
                refuse_at=refuse_at, used=used, make_room=make_room)
            if moved_note is not None:
                # ⛔ THE RE-READ IS CONTAINED, like the hook itself. It can raise
                # (a non-finite/stale/absent figure becomes ``QuotaCheckError`` in
                # ``_reading``/``_finite_used``), and an exception path must never
                # turn a write that is SERVED today into a hard refusal: a door
                # that passes this hook to make room must not thereby make a
                # booked tenant's write unsendable when the meter wobbles. On any
                # fault the ORIGINAL reading stands and enforcement proceeds
                # exactly as it does today.
                try:
                    refreshed = _reading(dim, org_id, meters, observed_only=False,
                     silence_served=silence_served)
                    if refreshed is not None:
                        new_used = _finite_used(refreshed, dim, org_id)
                        new_stop = _hard_stop(dim, allowance, refreshed)
                    else:
                        new_used = new_stop = None
                except Exception:
                    _logger.warning(
                        "%s; the post-make-room RE-READ failed — keeping the "
                        "original reading (used=%s stop=%s) so the decision is "
                        "the one the door already had", moved_note, used, refuse_at,
                        exc_info=True)
                    refreshed = None
                if refreshed is not None and new_used is not None:
                    _logger.warning(
                        "%s; re-read used=%s stop=%s — %s", moved_note,
                        new_used, new_stop,
                        "the write is served" if new_used < new_stop else
                        "STILL over, enforcing on the fresh figure")
                    reading, used, refuse_at = refreshed, new_used, new_stop
                    if dim.dimension == "graph_storage":
                        _remember_graph_storage_headroom(org_id, allowance, warn_at, refuse_at, used)
        if band.refuse_at != 1.0 and warn_at <= used < refuse_at:
            # AN ESTIMATE WARNS BEFORE IT REFUSES (see ``CapBand``). The write
            # still proceeds and reads are untouched.
            _warn_at_cap(dim, org_id, used, allowance, refuse_at)
        if (dim.evictable_by_policy and schedule_bg_eviction is not None
                and (used >= refuse_at
                     or (band.refuse_at != 1.0 and used >= warn_at))):
            # #15576 / #16061: schedule an out-of-band drain whenever usage is
            # above the warning band OR remains above the refusal stop after
            # the bounded synchronous make-room pass. The write never blocks on
            # it and a fault in the scheduler cannot become a refusal.
            try:
                schedule_bg_eviction(
                    dim, org_id, allowance, refuse_at, used)
            except Exception:
                _logger.warning(
                    "background eviction scheduling failed "
                    "(dimension=%s team=%s used=%s) — continuing allowance check",
                    dim.dimension, org_id, used, exc_info=True)
        if used >= refuse_at:
            note = f" ({reading.note})" if reading.note else ""
            if band.refuse_at == 1.0:
                head = (f"Team {dim.dimension} allowance reached "
                        f"({allowance:g} {dim.unit}, used {used:g}). Upgrade "
                        f"your plan to increase it.")
            else:
                # A banded dimension must say BOTH numbers and WHY they differ,
                # or the tenant cannot tell what to do about a refusal that
                # fires above the cap they were told about.
                #
                # ⛔ AND IT MUST NOT OVER-CLAIM THE ESTIMATE (#13102 P1-3). The
                # old text asserted the figure "is already a LOWER BOUND" full
                # stop. The systematic exclusions do all remove bytes, but a
                # SAMPLING estimate has error in BOTH directions — this repo says
                # so of this same instrument (``SEARCH-ARCHITECTURE.md`` §8) — so
                # the lower-bound property holds only UP TO that error. Where the
                # instrument measured its dispersion, the refusal states it and
                # says why the threshold sits where it does; where it did not, the
                # refusal says the error is UNMEASURED rather than inventing one.
                plan = _plan_phrase(limits)
                if reading.low is None or reading.spread is None:
                    basis = ("this figure is an ESTIMATE whose sampling error is "
                             "UNMEASURED (the reading comes from a single "
                             "sample), so it is a LOWER BOUND on what this "
                             "account holds resident only up to that unmeasured "
                             "error")
                    margin = f"{band.refuse_at:g}x the cap"
                else:
                    basis = ("this figure is an ESTIMATE: it is a LOWER BOUND on "
                             "what this account holds resident up to its sampling "
                             "error, which this reading measured as "
                             f"{reading.spread:g} {dim.unit} across "
                             f"{reading.repeats} samples — and every one of those "
                             f"samples was over the cap (the lowest was "
                             f"{reading.low:g} {dim.unit})")
                    margin = "from the observed samples"
                if dim.derived_layer:
                    # #15576 / #13990 C6: a derived hot cache is a working-set
                    # window, not a hard billing stop. No upgrade nudge and no
                    # "allowance reached" / "hard stop" language here — the
                    # record is durable in every case, and only promise automatic
                    # eviction when the eviction hook is actually armed.
                    if _auto_eviction_active():
                        action = ("Cold nodes are automatically evicted to "
                                  "keep the hot cache bounded")
                    else:
                        action = ("Projection cache updates pause over this "
                                  "threshold")
                    head = (f"Team {dim.dimension} working-set window exceeded "
                            f"({allowance:g} {dim.unit}{plan}, used {used:g}). "
                            f"{action} (eviction threshold "
                            f"{refuse_at:g} {dim.unit} measured ({margin}) "
                            f"because {basis}); all data stays durable in the "
                            f"Postgres record.")
                else:
                    head = (f"Team {dim.dimension} allowance reached "
                            f"({allowance:g} {dim.unit}{plan}, used {used:g}). "
                            f"Upgrade your plan to increase it, or reduce what "
                            f"you hold resident. The hard stop is {refuse_at:g} "
                            f"{dim.unit} measured ({margin}) because {basis}.")
            _logger.warning(
                "allowance exceeded: team=%s dimension=%s used=%s limit=%s "
                "hard_stop=%s", org_id, dim.dimension, used, allowance,
                refuse_at)
            if dim.derived_layer and truth_carried:
                # ── THE CAP MOVES TO THE FOLD (#13829) ────────────────────
                # The tenant is over the cap of a store that is DERIVED from the
                # record (``STORAGE-ARCHITECTURE.md`` §2.0/§3: FalkorDB is a
                # derived hot cache, "deleting it loses nothing", the derived
                # layer must be physically DROPPABLE). The door has declared this
                # write truth-carried, so the record holds — or will hold, before
                # the cache is touched — the whole write. Refusing HERE would stop
                # the RECORD from growing by refusing the record, which is the
                # inversion #13526 measured: the customer pays for the record's
                # allowance (pro: 1.3 GB) and is refused on the cache's (102 MB).
                #
                # So the refusal becomes the FOLD's decision instead of the
                # door's: the cache stops taking this write, reads fall back to
                # the record, and the outcome is NAMED (this object) rather than
                # silent. That is projection lag — the prescribed degradation for
                # a derived read model — and ``derived = replay(journal)`` heals
                # it.
                #
                # ⛔ It licenses NOTHING about eviction or deletion (#10976): no
                # byte is dropped here, the cache simply stops growing. The
                # eviction path stays licence-gated and out-of-band.
                denial = CacheFoldDenial(
                    dimension=dim.dimension,
                    used=float(used),
                    limit=float(refuse_at),
                    allowance=float(allowance),
                    estimated=bool(reading.estimated),
                    detail=head + note,
                )
                _CACHE_FOLD_DENIED.set(denial)
                _LAST_DENIAL_CONSUMED.set(None)
                _FOLD_SKIPPED_FOR_WRITE.set(None)
                published.append(True)
                _logger.warning(
                    "allowance deferred to the cache fold (#13829): team=%s "
                    "dimension=%s used=%s hard_stop=%s — the write is served "
                    "and the derived store does not take it",
                    org_id, dim.dimension, used, refuse_at)
                continue
            # ⛔ THE PAYLOAD CARRIES THE VALUES THE GATE COMPARED (#13102).
            # ``quota.py`` documents that every field "must be the ones THIS
            # gate compared", and a banded dimension compares at the HARD STOP —
            # ``used >= 115.5`` — while ``int(used)`` floored the reported figure
            # to 115, i.e. 0.5 MB BELOW the number that fired the refusal, in the
            # payload a dashboard/billing reader consumes. ``limit`` had the same
            # defect one step over: it reported the 1.0x CAP (77) while the
            # threshold compared was the 1.5x stop (115.5), so a machine reader
            # saw ``{used: 115.5, limit: 77}`` — a tenant "150 % over limit" — and
            # could recover the real threshold only from the prose. Both fields
            # now carry what was compared; the CAP is still named in the message
            # ("77 MB ... hard stop 115.5"), which is where a human reads it.
            # Integral values keep their int type, so every unbanded dimension's
            # payload is byte-identical to before.
            payload_used = int(used) if used.is_integer() else used
            payload_limit = (int(refuse_at) if float(refuse_at).is_integer()
                             else refuse_at)
            raise limit_refusal(
                f"{head}{note}",
                resource=dim.dimension, used=payload_used,
                limit=payload_limit,
                # Omitted (None) when the figure is exact, so `quota.py`'s
                # documented payload shape holds: only an ESTIMATE is labelled.
                estimated=True if reading.estimated else None,
            )
    return denial
