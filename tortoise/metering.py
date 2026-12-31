"""Per-org write-op metering for overage billing (#681).

Design
~~~~~~
Metering records live as ``:MeteringRecord`` nodes in the FalkorDB **registry**
namespace (not org-specific graphs), keyed by ``(org_id, period_start)``, where
the row expresses a half-open window ``[period_start, period_end)`` (#3825).
The window is the **subscription's own billing period** (D10, adopted), or —
for an org with no subscription — **the calendar month in UTC** (D13,
adopted). ``period`` survives as a DERIVED ``"YYYY-MM"`` aggregation label; it
is never the row key and never the meter window (D10 permits a month as an
aggregation sub-period, never as the invoice window).

Why the registry graph?
- All billing state (Org nodes, subscription fields, WebhookEvent) already
  lives in the registry — metering is billing infrastructure, not user data.
- Lift-and-shift to Supabase (#669) is straightforward: one node label →
  one table.
- No cross-namespace queries needed — a single ``MERGE … SET …`` writes the
  record, and the dashboard/usage endpoint reads from the same namespace.

Period rollover is **lazy** (no cron): when a write arrives in a new window,
the period key changes → a new ``:MeteringRecord`` is MERGEd and incremented.
Previous-period records are frozen (no further increments). A Stripe renewal
advances the subscription anchor, so the next write opens a NEW row and leaves
the prior one byte-identical — history is never rewritten. This avoids a
scheduler dependency while keeping the write path simple.

Increment semantics
~~~~~~~~~~~~~~~~~~~
Each successful **write API call** = 1 write op. We count calls, not nodes
created — a ``create_point`` that internally creates 1 node and a
``capture_session`` that creates thousands both count as 1 write op (one
internal write-op unit per API call, not per graph element).

⚠️ KNOWN DISCREPANCY — ``write_ops`` is NOT a graph-operation count (#3359)
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
The billed unit named "write op" is an **API call**, but the same name is
what the pricing decision needs to be about **physical graph operations**,
and the two differ by a large factor for ``capture_session``. A measured
capture (``tortoise/graph_ops.py`` counts every ``_GuardedGraph.query``)
issues a **median ~441 FalkorDB operations** (range 354-523) while the meter
records **1 write op** — an under-count of roughly **440x** for capture.
Measured phase split: extraction graph search ~56%, belief propagation ~28%,
commit ~10%, session store ~6% (session store is ``2 x turns + ~12``;
commit is ~9-12 ops per extracted claim; belief propagation grows with the
tenant's accumulated graph, so it rises as a customer's memory grows).

**This meter is deliberately left unchanged**: what it counts feeds billing,
so redefining it to count graph operations would be a silent breaking change
to live invoices. The physical per-session figure now lives continuously in
the ``capture_graph_ops`` analytics row (``hosted_api._capture_session_impl``),
attributed per capture phase and readable via
``graph_ops.capture_graph_ops_distribution()``. Replacing the billed unit is a
**pricing decision for the owner**, not something an agent changes here.

Storage
~~~~~~~
::

    (:MeteringRecord {
        org_id:       "org_abc123",
        period_start: "2026-08-03T00:00:00+00:00",  -- row KEY: window [start,end)
        period_end:   "2026-09-03T00:00:00+00:00",  -- EXCLUSIVE upper bound
        period:       "2026-08",                    -- derived label, NOT the key
        write_ops:    42,
        nodes_written: 12,
        updated_at:   "2026-08-09T14:31:00.123Z"
    })

``nodes_written`` is the value-first commit cost driver (epic #909 §4.4/
W-4/PL4): +net-new non-episodic nodes per commit call (0 on hold commits;
supersede-only deltas exempt — R-14). It prevents the 25x per-node arbitrage
vs ``create_point`` while the billed unit stays ``write_ops`` (a commit call
is billed exactly once — PL4).

Unmetered increments (#4779)
~~~~~~~~~~~~~~~~~~~~~~~~~~~~
The ledger's identity IS the window — ``(org_id, period_start)``, both bounds
``NOT NULL`` — so an increment whose window CANNOT be resolved is not
representable in it at all. Dropped increments (an unresolvable window, or an unconfirmed increment
write with the window known) are therefore recorded on a SEPARATE surface,
keyed by things that exist when the window does not::

    (:MeteringUnmeteredIncrement {
        org_id:            "org_abc123",
        lane:              "write_op",               -- site or writer
        drop_class:        "window_unresolvable",     -- DECLARED vocabulary
        increments:        47,                       -- a COUNT, never dollars
        last_error_type:   "QuotaCheckError",
        first_observed_at: "2026-09-27T08:00:00+00:00",
        last_observed_at:  "2026-09-27T09:31:00+00:00"
    })

A count is NOT spend: ``get_cohort_spend_usd`` / ``metering_cohort_spend`` read
only ``ask_cost_usd + capture_cost_usd`` from ``metering_records`` and are
deliberately untouched (#4779 constraint 1). Read the two ALONGSIDE with
``get_unmetered_increments`` / ``get_unmetered_increment_total``.

The count is an UPPER BOUND on the loss, not a measured figure: the
``increment_write_unconfirmed`` class records writes that RAISED, and a raise
does not prove the increment was not written (#925's lost-response case). The
class is named for what the code knows rather than for what it assumes.

Atomic increment via FalkorDB Cypher::

    MERGE (m:MeteringRecord {org_id: $tid, period_start: $pstart})
    SET m.period = $label, m.period_end = $pend,
        m.write_ops = coalesce(m.write_ops, 0) + $n,
        m.updated_at = $now

Threshold events
~~~~~~~~~~~~~~~~
When an org crosses 80% or 100% of its ``included_write_ops_per_month``
(from ``product/pricing.json``), a structured log event is emitted at
WARNING (80%) or ERROR (100%). This feeds into the existing alerting
pipeline (Resend + Telegram — see #310 billing notifications).

Thresholds are checked **post-increment** on every write for orgs on
overage-eligible tiers. WHICH tiers those are is deliberately not restated
here: it is read from ``product/pricing.json::billing.overage_tiers`` via
``tortoise.pricing.has_overage()``, so an enumeration in this docstring
could only go stale (#4815 taught solo, previously a "hard-cap" tier, is
metered).

Usage exposure
~~~~~~~~~~~~~~
``get_current_usage(org_id)`` returns ``{write_ops_used, write_ops_limit,
period, period_start, period_end, overage_eligible}`` for the org's current
metering window (``period`` stays the derived ``"YYYY-MM"`` label so the
``/v1/team`` contract is unchanged). Wired into ``GET /v1/team`` (see
``OrgInfoResponse`` extension).

MCP writes
~~~~~~~~~~
MCP write tools call ``_safe`` which runs the write inside a try/except.
Metering is recorded **after** a successful write (no exception) and only
for quota-gated tools (the ``_QUOTA_GATED`` set). Stdio/selfhost mode
(with no org context) skips metering entirely.
"""
from __future__ import annotations

import contextlib
import hashlib
import logging
import math
import os
import tempfile
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone

_logger = logging.getLogger(__name__)

#: #1987 Task 6: per-org increment serialization — the MERGE+coalesce
#: increment is atomic per statement on server-mode FalkorDB, but embedded
#: FalkorDBLite connections race the read-modify-write (the pre-existing
#: write-op path has the same shape); the ask meter closes it in-process
#: with a per-org lock (cross-process races remain possible and are
#: documented best-effort, mirroring the per-process budget bucket).
import threading as _threading  # noqa: E402
from weakref import WeakValueDictionary as _WeakValueDictionary  # noqa: E402

# #3665: the cohort spend reader drives a spend CEILING, so its failures must
# carry the quota classification (#686) rather than surfacing as an
# unclassified 500. ``tortoise.quota`` is stdlib-only at module level (safe to
# import eagerly — same reason the REST adapter imports it at the top).
from tortoise.quota import QuotaCheckError  # noqa: E402

#: Per-org increment-serialization lock registry — BOUNDED by construction:
#: a WeakValueDictionary keeps each lock alive only while some thread holds
#: it (a released lock with no holder is GC'd), so a fresh org id never leaks
#: a permanent registry entry (the ask build-lock finding's mirror).
_ask_meter_locks: _WeakValueDictionary = _WeakValueDictionary()
_ask_meter_locks_guard = _threading.Lock()


def _ask_meter_lock(org_id: str) -> _threading.Lock:
    with _ask_meter_locks_guard:
        lock = _ask_meter_locks.get(org_id)
        if lock is None:
            lock = _threading.Lock()
            _ask_meter_locks[org_id] = lock
        return lock

# ── Period helpers (#3825 / D10 + D13) ──────────────────────────────────────
#
# The meter's window is the SUBSCRIPTION'S OWN BILLING PERIOD, anchored to
# ``organizations.subscription_id`` — not a calendar month, not a rolling 30
# days. That is the convergent standard Stripe's own metering product
# implements: usage is totalled over the billing period so the meter
# reconciles exactly with the invoice line.
#
# D13 closes the gap D10 left open: ``subscription_id`` is nullable
# (``0006_teams.sql:32``), so every free/anon org — precisely the beta cohort
# the spend cap targets — has no anchor at all. The adopted fallback for that
# case is the CALENDAR MONTH IN UTC.
#
# Every window is HALF-OPEN ``[start, end)``: an instant exactly at ``end``
# belongs to the NEXT period, so a renewal boundary can neither double-count
# nor drop the boundary instant.


@dataclass(frozen=True)
class MeteringPeriod:
    """One metering window — half-open ``[start, end)``, tz-aware UTC."""

    start: datetime
    end: datetime

    @property
    def start_iso(self) -> str:
        """The ledger row KEY (``metering_records.period_start``)."""
        return self.start.isoformat()

    @property
    def end_iso(self) -> str:
        """The EXCLUSIVE upper bound (``metering_records.period_end``)."""
        return self.end.isoformat()

    @property
    def label(self) -> str:
        """``"YYYY-MM"`` derived from ``start`` — an AGGREGATION sub-period.

        D10 permits a month as an aggregation label, never as the invoice
        window. It is a PURE FUNCTION of ``start``, so it can never drift from
        the key it labels; the ledger's identity is ``(org_id, period_start)``.
        """
        return f"{self.start.year}-{self.start.month:02d}"


def _calendar_month_period(now: datetime | None = None) -> MeteringPeriod:
    """The calendar month in UTC containing *now* — the D13 fallback window.

    Anchored to 00:00:00 UTC on the 1st. GitHub Copilot ("00:00:00 UTC on the
    first day of each calendar month"), LangSmith and PymtHouse document
    exactly this split: a contract period when a subscription exists, the
    calendar month in UTC otherwise.

    Used ONLY for an org that carries no subscription — never as a FAILURE
    fallback. An unresolvable paid anchor RAISES (see ``_current_period``):
    metering a paying org on a month bucket would put its spend on a row the
    cap's window read never looks at, which is the "configured but not
    enforced" false PASS this lane exists to prevent.
    """
    now = now if now is not None else datetime.now(timezone.utc)  # noqa: UP017
    first = now.astimezone(UTC).replace(
        day=1, hour=0, minute=0, second=0, microsecond=0)
    nxt = (first + timedelta(days=32)).replace(day=1)
    return MeteringPeriod(start=first, end=nxt)


def _anchor_instant(value: object) -> datetime | None:
    """Parse a stored period instant, or ``None`` when it is not unambiguous.

    Three storage shapes must all work. The control plane returns a
    ``timestamptz`` as an ISO-8601 string via PostgREST; the REGISTRY lane
    stores whatever the Stripe webhook wrote — a Unix EPOCH INT
    (``hosted_api`` sets ``updates["current_period_end"] = data[...]``
    verbatim, and ``billing.mirror_subscription`` does the same); and a
    hand-built dict may carry a real ``datetime``.

    A NAIVE (offset-less) value is REJECTED, not assumed UTC: the whole ledger
    is UTC, so an ambiguous instant must never be silently coerced. A ``bool``
    is rejected too (it is an ``int`` subclass, and ``True`` is not 1970).
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, (int, float)):
        try:
            parsed = datetime.fromtimestamp(float(value), tz=UTC)
        except (OverflowError, OSError, ValueError):
            return None
    else:
        try:
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(UTC)


def _metering_anchor(org_id: str) -> dict:
    """The org's billing anchor: ``subscription_id`` + period start/end.

    Supabase mode reads the ``organizations`` row; otherwise the registry twin,
    matching a bare ``:Organization`` (production/URI lane) or ``:Team`` (the
    embedded lane's label) — the same id resolution ``cohort_cost.
    cohort_org_ids`` uses.

    An org with NO matching row returns ``{}``, which resolves to the D13
    calendar-month window (an unknown org has no subscription). A READ FAILURE
    raises instead — the caller must not spell "I could not find out" the same
    way as "this org has no subscription".
    """
    if _supabase_mode():
        from tortoise.supabase_control import (  # noqa: I001
            get_control_plane, org_metering_anchor,
        )
        return dict(org_metering_anchor(get_control_plane(), org_id) or {})
    rows = _reg_sdk()._get_registry().query(
        "MATCH (o) WHERE (o:Organization OR o:Team) AND o.id = $id "
        "RETURN o.subscription_id, o.current_period_start, "
        "       o.current_period_end",
        params={"id": org_id},
    ).result_set
    if not rows:
        return {}
    row = rows[0]
    return {"subscription_id": row[0],
            "current_period_start": row[1],
            "current_period_end": row[2]}


def _current_period(org_id: str) -> MeteringPeriod:
    """The metering window for *org_id* (#3825 / D10 + D13).

    Subscription present → the subscription's own billing period. No
    subscription → the calendar month in UTC (D13).

    Deliberately NOT tolerant of a half-known anchor. An org that carries a
    ``subscription_id`` but whose period cannot be resolved (missing,
    unparseable, naive, or inverted) RAISES
    :class:`~tortoise.quota.QuotaCheckError` rather than falling back to the
    calendar month. A read failure raises too.

    WHAT THAT RAISE IS (#3981). It is a **SIGNAL, not enforcement**: every
    production caller absorbs it, alerts the operator and serves the request.
    On the **write** path (the three ``record_*`` writers, via
    ``_require_period``) the increment is dropped and reported
    (``report_unmetered_increment``). On the **read** path
    (``cohort_cost.enforce_cohort_cost_cap``) the pre-spend cap CANNOT be
    enforced for that org, so it serves too and reports via
    ``cohort_cost.report_unenforceable_cap`` — refusing a paying org over our
    own bookkeeping fault is exactly what the #3981 ruling forbids. A raise
    nobody re-raises refuses nothing; the ONLY user-facing refusal on this
    lane is the gate's 402 for a window that RESOLVES and a cohort at/over
    the cap.

    ``org_id`` is REQUIRED — the previous zero-argument form was structurally
    incapable of resolving a per-subscription anchor, which is how the whole
    ledger ended up month-keyed.
    """
    try:
        anchor = _metering_anchor(org_id)
    except Exception as e:
        raise QuotaCheckError(
            f"metering window unresolvable for org {org_id!r}: the billing "
            f"anchor read failed ({e}) — refusing to fall back to a calendar "
            f"month (no calendar-month fallback)"
        ) from e
    sub_id = anchor.get("subscription_id")
    if sub_id is None or not str(sub_id).strip():
        return _calendar_month_period()  # D13 — no subscription to anchor to
    start = _anchor_instant(anchor.get("current_period_start"))
    end = _anchor_instant(anchor.get("current_period_end"))
    if start is None or end is None or start >= end:
        raise QuotaCheckError(
            f"metering window unresolvable for org {org_id!r}: it carries "
            f"subscription {sub_id!r} but its billing period is not a usable "
            f"half-open interval (start={anchor.get('current_period_start')!r}, "
            f"end={anchor.get('current_period_end')!r}) — refusing to meter a "
            f"subscription org on a calendar month (no calendar-month fallback)"
        )
    return MeteringPeriod(start=start, end=end)


def _require_period(org_id: str, what: str) -> MeteringPeriod:
    """Window resolution for the write paths — a raised SIGNAL (#3825/#3981).

    This was ``_resolve_period_or_none``: it DROPPED the increment and returned
    None, on the long-standing best-effort contract (#681/#923). #3825 replaced
    the silent drop with a raise, on the reasoning that a dropped increment
    leaves the ledger SHORT, so the cohort SUM undercounts and the cap fires
    LATE — spending real money past the cap. That reasoning is sound; what
    shipped with it did not hold end-to-end.

    WHAT THIS IS, AND WHAT IT IS NOT (#3981): this is a **SIGNAL**. It is NOT
    enforcement. An unresolvable window RAISES
    :class:`~tortoise.quota.QuotaCheckError`, but every production caller of
    the three ``record_*`` writers wraps the call in a broad ``except`` and
    absorbs the raise: the request is served and the increment is dropped,
    exactly as before #3825. A raise nobody re-raises refuses nothing. The
    user-facing refusal, where one exists, lives at the **pre-spend admission
    gate** (``cohort_cost.enforce_cohort_cost_cap``, reached from the hosted
    capture path BEFORE any spend). That gate refuses (402) only when the
    window RESOLVES and the cohort is at/over the cap; an unresolvable window
    it absorbs and reports (``cohort_cost.report_unenforceable_cap``), per the
    #3981 ruling. Nothing here adds or removes either behaviour.

    So the callers report the drop to the OPERATOR — never silently, and never
    to the user: a bookkeeping fault of ours must never hand a user a 500
    (``report_unmetered_increment``, one lane per swallow site). What was
    recoverable about the old behaviour was the *silence*, which is why the
    request is still served and the drop is still announced.

    Scope: the TWO drop paths are both represented (#4779). This function
    covers window resolution. A failure of the increment RPC itself stays
    non-fatal inside each writer — logged at WARNING and dropped, not retried
    at any call site — and is represented THERE, as
    ``drop_class="increment_write_unconfirmed"`` (UNCONFIRMED, not failed: a
    raise does not prove the increment was not written, so that count is an
    upper bound — see the class's declaration). Both land on
    ``metering_unmetered_increments``, the sibling surface keyed by
    org + lane + class — three things that exist when the window does not (see
    ``record_unmetered_increment``).

    #3824 does NOT represent either. Its ``unattributed`` counter rides the
    capture-cost MEASUREMENT row, keyed to a capture session: a different
    surface, answering "a capture made provider calls but no roll-up survived",
    not "the ledger could not hold this increment". The pointers that said
    otherwise were wrong and are corrected.
    """
    try:
        return _current_period(org_id)
    except Exception as e:
        _logger.error(
            "%s: the org's metering window is unresolvable (no calendar-month "
            "fallback) — the increment will be DROPPED and the caller reports "
            "it to the operator. This raise is a SIGNAL, not a refusal "
            "(#3981): team=%s error=%s",
            what, org_id, e,
        )
        raise


def report_unmetered_increment(lane: str, org_id: str | None,
                               error: BaseException) -> None:
    """Operator alert: an increment the ledger will NOT contain (#3981).

    Call this from the ``except`` handler that absorbs a failed ``record_*``
    writer. Under the recorded #3825/#3981 ruling the request is SERVED — a
    bookkeeping fault of ours must never become a user-facing refusal — and the
    increment is therefore gone. That is the defect the silent
    ``except Exception: pass`` left behind: a ledger that reads short with no
    trace anywhere. This is the trace.

    ``lane`` names the swallow site (one stable token per site) so an alert is
    attributable to the handler that dropped the increment rather than to
    "metering failed somewhere". The nine lanes are ``write_op``,
    ``object_write_op``, ``subject_write_op``, ``capture_ledger``,
    ``mcp_write_op``, ``ask_ledger``, ``embed``, ``retrieval`` and
    ``batch_ingest`` (the last added by #14219: a batch item moves the same
    ``capture_extraction`` dimension, and its own token keeps the drop
    attributable to the site that absorbed it).

    Never raises: the alert itself must not become a new failure path (a signal
    that can raise is a refusal by another name). The incident — a GitHub issue
    plus Telegram, deduped per (kind, org) — is the durable operator signal; the
    ERROR record below is the local one.

    LEG 2 (#4779) RIDES HERE, and its order is deliberate. After dispatching
    the alert this also writes the durable representation
    (``record_unmetered_increment`` with ``drop_class="window_unresolvable"``)
    on the sibling ``metering_unmetered_increments`` surface — so the drop is
    not merely announced, it is RECORDED, with a count and an observation
    window. The alert cannot carry that: it is deduped per (kind, org), it is
    resolvable, and its body is a create-once artifact a changing count would
    freeze stale.

    WHY THE ALERT GOES FIRST: its channel (R2 + GitHub + Telegram) is
    independent of the control plane, and the control plane is the usual cause
    of a window-unresolvable drop — so a control-plane round trip must not
    delay, or be able to pre-empt, the one signal that still works. The
    representation is also outside the ``suppress`` on purpose:
    ``record_unmetered_increment`` never raises, and an exception raised here
    would have skipped the alert entirely.
    """
    with contextlib.suppress(Exception):  # the alert must never raise
        _logger.error(
            "UNMETERED INCREMENT (#3981): lane=%s team=%s error=%s: %s — the "
            "request was served and the ledger will read short for this "
            "window; the pre-spend admission gate is the only enforcement "
            "point on this lane",
            lane, org_id or "<none>", type(error).__name__, error,
            exc_info=error,
        )
        from tortoise.operator_alert import alert_unmetered_increment

        alert_unmetered_increment(lane, org_id, error)

    # LEG 2 — after the alert, and outside the suppress: this never raises (a
    # representation, not a refusal), so it cannot take the alert down with it.
    record_unmetered_increment(
        lane, org_id, DROP_CLASS_WINDOW_UNRESOLVABLE, error)


# ── #4779 / leg 2 of #3981: the UNMETERED-increment representation ───────────
#
# Leg 1 (the request proceeds) and leg 3 (an operator alert fires) are above.
# LEG 2 — "the increment is recorded as explicitly unmeterable" — is THIS
# block: a durable record of the drop, on a surface keyed by things that exist
# when the window does not.
#
# WHY A SIBLING SURFACE. ``metering_records``' identity IS the window
# (``PRIMARY KEY (org_id, period_start)`` with both bounds NOT NULL —
# 20260918000001:138,141,133,134). A window-unresolvable increment is therefore
# not representable there WITHOUT INVENTING A WINDOW, which is the exact thing
# #3825 exists to forbid (a substituted bucket attributes spend to a row the
# cap may never read). A sentinel window is worse than unrepresentable: it
# lands INSIDE the cap's overlap read and entangles the two representations.
# So the drop gets its own rows — ``(org_id, lane, drop_class)``, plus
# ``first_observed_at``/``last_observed_at`` as the window-free substitute for
# period attribution (since-when, and whether it is still happening).
#
# NOT A CAP INPUT. ``metering_cohort_spend`` / ``get_cohort_spend_usd`` are
# untouched and read ONLY ``ask_cost_usd + capture_cost_usd`` from
# ``metering_records``. A count is not spend, and feeding a spend ceiling an
# unattributable figure is a behaviour change (#4779 constraint 1).
#
# NOT DOLLARS. ``increments`` is a COUNT: the write-op lane carries no cost at
# all, so a cross-lane "dropped dollars" figure would be a partial sum presented
# as a total — worse than an honest count.
#
# A STATED LIMIT. Both drop causes are CONTROL-PLANE failures (a failed anchor
# read, a raised increment write), so a CP-wide outage drops the increment AND
# blocks THIS write — the representation is best-effort by construction. For
# the ``window_unresolvable`` class the leg-3 alert (R2 + GitHub + Telegram,
# not the CP) is the backstop. For ``increment_write_unconfirmed`` there is NO
# alert: that class is represented-but-not-alerted, deliberately — its lane is a
# writer, not a swallow site, and the six swallow sites named by
# ``tests/test_metering_window_admission.py`` are the alerted inventory. The
# asymmetry is declared in the runbook's ``UNMETERED_INCREMENT`` row. Either
# way the writer logs and never raises.

#: #4779: the DECLARED drop vocabulary, mirrored by the CHECK constraint on
#: ``metering_unmetered_increments.drop_class`` (migration 20260927000001). An
#: ad-hoc string here would re-create the re-derivation defect at the
#: representation layer, so adding a class is a migration on purpose.
DROP_CLASS_WINDOW_UNRESOLVABLE = "window_unresolvable"
#: The increment WRITE raised. Named for what the code KNOWS, not for what it
#: does not: a raise does not prove the increment was not written —
#: ``metering_increment``'s lost-response case is explicit about this (#925:
#: "if the response is lost the write may still have committed"), and the
#: embedded lane's MERGE can fail after applying. A name claiming the write had
#: FAILED would have been that false claim made DURABLE; this class says the
#: write is UNCONFIRMED, so the count is an UPPER BOUND on the loss.
DROP_CLASS_INCREMENT_WRITE_UNCONFIRMED = "increment_write_unconfirmed"

_DROP_CLASSES = frozenset({
    DROP_CLASS_WINDOW_UNRESOLVABLE, DROP_CLASS_INCREMENT_WRITE_UNCONFIRMED,
})


def record_unmetered_increment(lane: str, org_id: str | None,
                               drop_class: str,
                               error: BaseException,
                               n: int = 1) -> int | None:
    """Durably represent *n* increments the metering ledger could NOT hold.

    Leg 2 of the #3981 ruling; ``report_unmetered_increment`` is leg 3 (the
    alert). Without this record a dropped increment is simply ABSENT from every
    durable surface, so nothing can tell an unmeterable org apart from an org
    that genuinely spent zero — and the pre-spend cap reads exactly that ledger.

    ``(org_id, lane, drop_class)`` is the record's identity. ``drop_class`` is
    one of the two DECLARED classes above; the SQL lane enforces that with a
    CHECK, so the registry lane validates it here to keep the two modes
    behaviourally equal. ``lane`` is unconstrained on purpose — the swallow-site
    inventory is enumerated from source by
    ``tests/test_metering_window_admission.py``, and a second hand-maintained
    copy of it here is the drift this repo keeps removing.

    ``n`` is the BATCH the caller lost. A batch-aware writer passes its own
    ``n``/``calls`` (``record_write_ops(n=…)``, ``record_ask_usage(calls=…)``,
    ``record_capture_usage(calls=…)``); recording 1 per failed batch would
    understate the loss by the batch factor, which is the one number this
    surface exists to report. Floored at 1 — a zero-count record is the state
    the surface exists to distinguish, and the SQL lane refuses it.

    Returns the new cumulative count, or ``None`` when nothing was written (no
    org context, a blank lane, an undeclared class, or a write failure). NEVER
    raises: it is called from handlers whose whole contract is that metering
    cannot block a request, and from a ``report_unmetered_increment`` that must
    not either. A failed representation is logged at WARNING — never silent —
    and the leg-3 alert remains the backstop.
    """
    # ``org_id``/``lane`` are refused when BLANK, not only when falsy — and the
    # blank test is Python's OWN whitespace set (bare ``strip()``), mirrored
    # EXACTLY by the SQL lane so the two deployment modes agree on which records
    # exist. The mirror is ``blank_chars`` in the migration, copied verbatim from
    # ``20260919000001`` (the set that mirrors ``_current_period``); a
    # cross-language contract test asserts it equals ``str.isspace()``, so the
    # copy cannot drift.
    #
    # Why exactness matters HERE: a bare SQL ``btrim(x)`` removes ASCII spaces
    # only, so a TAB-only lane was refused on the embedded lane and WRITTEN on
    # the Supabase lane — two modes disagreeing about whether the record exists,
    # which is the defect this guard closes (and unmetered rows are also read
    # back by org).
    if (not org_id or not str(org_id).strip()
            or not lane or not str(lane).strip()
            or drop_class not in _DROP_CLASSES):
        return None
    try:
        n = max(1, int(n))
    except (TypeError, ValueError, OverflowError):
        # OverflowError is NOT hypothetical: ``int(float('inf'))`` raises it, and
        # the three writers pass caller-supplied ``n``/``calls``. This floor sits
        # outside the write ``try``, so an uncaught OverflowError here would
        # escape a function whose whole contract is that it never raises.
        n = 1
    try:
        if _supabase_mode():
            from tortoise.supabase_control import (  # noqa: I001
                get_control_plane, metering_record_unmetered,
            )
            return metering_record_unmetered(
                get_control_plane(), str(org_id), lane, drop_class,
                type(error).__name__, n)
        now_iso = datetime.now(timezone.utc).isoformat()  # noqa: UP017
        reg = _reg_sdk()._get_registry()
        # ``coalesce`` rather than ``ON CREATE SET``, mirroring the writers
        # above: ``first_observed_at`` is the since-when of the episode and must
        # survive every subsequent drop (the SQL lane preserves it the same way).
        reg.query(
            "MERGE (u:MeteringUnmeteredIncrement "
            "{org_id: $tid, lane: $lane, drop_class: $cls}) "
            "SET u.increments = coalesce(u.increments, 0) + $n, "
            "    u.last_error_type = $etype, "
            "    u.last_observed_at = $now, "
            "    u.first_observed_at = coalesce(u.first_observed_at, $now)",
            params={"tid": str(org_id), "lane": lane, "cls": drop_class,
                    "etype": type(error).__name__, "now": now_iso, "n": n},
        )
        rows = reg.query(
            "MATCH (u:MeteringUnmeteredIncrement "
            "{org_id: $tid, lane: $lane, drop_class: $cls}) "
            "RETURN u.increments",
            params={"tid": str(org_id), "lane": lane, "cls": drop_class},
        ).result_set
        return int(rows[0][0]) if rows else None
    except Exception as e:
        _logger.warning(
            "unmetered-increment representation failed (non-fatal): lane=%s "
            "team=%s class=%s error=%s — the drop is still alerted, but no "
            "durable record of it exists",
            lane, org_id, drop_class, e,
        )
        return None


def get_unmetered_increments(org_id: str) -> list[dict]:
    """Every unmetered-increment record for ONE org (#4779) — the triage read.

    Returns ``[{lane, drop_class, increments, last_error_type,
    first_observed_at, last_observed_at}, ...]`` ordered by
    ``(lane, drop_class)``. An org with no drops returns ``[]`` — a legitimate
    POSITIVE statement ("never unmeterable"), not a degraded view. This is the
    read the ``UNMETERED_INCREMENT`` runbook row triages with: ``increments``
    says how many were lost, ``first_observed_at`` since when, and
    ``last_observed_at`` whether it is still happening (it stops advancing once
    the org is repaired).

    ROW COUNT: bounded in practice by the lane inventory, NOT by the schema.
    ``lane`` is deliberately unconstrained (see ``record_unmetered_increment``),
    so the table can hold one row per distinct lane the callers ever write — six
    swallow sites x the two declared classes for this code. That is why a row
    LIST is safe to read here and a cohort-wide row list is not (the cohort read
    is the scalar ``get_unmetered_increment_total``): PostgREST's row-list cap
    could not truncate a set this small, but it is a property of the callers,
    not a constraint the database enforces.

    FAIL-CLOSED: a read FAILURE raises; it does NOT return ``[]``. Returning
    the empty list on failure would manufacture exactly the false zero this
    surface exists to remove — the reader could not then tell "no drops" from
    "could not read". Mirrors ``get_cohort_spend_usd``, the sibling fail-closed
    read. Never use this as a degrade-to-zero view on a customer path.
    """
    if not org_id:
        return []
    if _supabase_mode():
        from tortoise.supabase_control import (  # noqa: I001
            get_control_plane, metering_unmetered_for_org,
        )
        return metering_unmetered_for_org(get_control_plane(), str(org_id))
    rows = _reg_sdk()._get_registry().query(
        "MATCH (u:MeteringUnmeteredIncrement {org_id: $tid}) "
        "RETURN u.lane, u.drop_class, u.increments, u.last_error_type, "
        "u.first_observed_at, u.last_observed_at "
        "ORDER BY u.lane, u.drop_class",
        params={"tid": str(org_id)},
    ).result_set
    return [
        {"lane": r[0], "drop_class": r[1], "increments": int(r[2] or 0),
         "last_error_type": r[3], "first_observed_at": r[4],
         "last_observed_at": r[5]}
        for r in rows
    ]


def get_unmetered_increment_total(org_ids: list[str]) -> int:
    """Increments a COHORT could not record (#4779) — ONE scalar.

    Read this ALONGSIDE ``get_cohort_spend_usd``, never inside it: the spend
    ceiling keeps reading only ``ask_cost_usd + capture_cost_usd``, so a cohort
    can read ``spend=0.0`` and ``unmetered=47`` at the same time — which is
    precisely the distinction the old ledger could not express. Folding the
    count into the ceiling is the behaviour change #4779 declares out of scope.

    ONE scalar by construction, so a silently short row list cannot understate
    how long a cohort has been unmeterable (the reason ``metering_cohort_spend``
    is an RPC — 20260917000001). FAIL-CLOSED on a read failure, like
    ``get_cohort_spend_usd``: an unreadable cohort must not read as zero drops.

    ``increments`` SUMS the represented events; for the
    ``increment_write_unconfirmed`` class the true loss is unknowable (the write
    may have landed), so this figure is an UPPER BOUND on that part — see the
    class's declaration.
    """
    wanted = sorted({str(i) for i in (org_ids or []) if i})
    if not wanted:
        return 0
    if _supabase_mode():
        from tortoise.supabase_control import (  # noqa: I001
            get_control_plane, metering_unmetered_total,
        )
        return metering_unmetered_total(get_control_plane(), wanted)
    rows = _reg_sdk()._get_registry().query(
        "MATCH (u:MeteringUnmeteredIncrement) WHERE u.org_id IN $ids "
        "RETURN coalesce(sum(u.increments), 0)",
        params={"ids": wanted},
    ).result_set
    return int(rows[0][0]) if rows and rows[0][0] is not None else 0


def _display_period_label() -> str:
    """A calendar-month label for DISPLAY-ONLY degrade paths.

    ``get_current_usage``/``get_ask_usage`` never 500 (#923) — they degrade to
    a zero view. When the WINDOW itself is unresolvable there is no honest
    label for a row that was never read, so these paths render the current
    calendar month as a placeholder and log loudly.

    This NEVER supplies a ledger key: the key is only ever ``_current_period``'s
    ``start_iso``, and a bare month label can no longer address a row at all.
    """
    return _calendar_month_period().label


# ── Pricing integration ─────────────────────────────────────────────────────

def _ops_allowance(tier: str) -> int:
    """Return included_write_ops_per_month for a tier (pricing.json)."""
    from tortoise.pricing import tier_limits
    lim = tier_limits(tier)
    return int(lim.get("included_write_ops_per_month", 0))


def _overage_eligible(tier: str) -> bool:
    """True if this tier is billed for overage."""
    from tortoise.pricing import has_overage
    return has_overage(tier)


# ── Registry SDK helper ─────────────────────────────────────────────────────

def _supabase_mode() -> bool:
    """True when metering should use the Supabase control plane (post-#669
    flip: the registry is deleted — MeteringRecord nodes there would
    recreate it on every /v1/team call)."""
    from tortoise.supabase_control import is_supabase_enabled
    return is_supabase_enabled()


def _reg_sdk():
    """Build a TortoiseSDK pointing at the registry namespace.

    Same precedence as ``quota._make_sdk``: URI mode when TORTOISE_DB_URI is
    set; else embedded via TORTOISE_DB_PATH with tempfile fallback.
    SUPABASE MODE (post-#669 flip): metering uses the metering_records table
    (0014) via the seam — never the registry (which is deleted).
    """
    from tortoise.sdk import TortoiseSDK
    if os.environ.get("TORTOISE_DB_URI"):
        return TortoiseSDK(namespace="registry")
    db_path = os.environ.get("TORTOISE_DB_PATH", "/data/tortoise.db")
    try:
        os.makedirs(os.path.dirname(db_path), exist_ok=True)
    except OSError:
        db_path = os.path.join(tempfile.gettempdir(), "tortoise.db")
    return TortoiseSDK(db_path=db_path, namespace="registry")


# ── Core increment ──────────────────────────────────────────────────────────

def record_write_ops(org_id: str, tier: str | None = None, n: int = 1,
                     nodes_written: int = 0) -> dict | None:
    """Increment the write-op counter for *org_id* in the current billing period.

    Args:
        org_id: Org identifier (required).
        tier: Team tier — used to determine overage eligibility and allowance
            for threshold events. If None, threshold checks are skipped (e.g.
            when called from a context where tier isn't readily available).
        n: Number of write ops to record (default 1).
        nodes_written: Net-new non-episodic nodes written by this call (the
            value-first commit cost driver, epic #909 §4.4/W-4/PL4 — 0 on
            hold commits; supersede-only deltas exempt, R-14). Stored on the
            MeteringRecord as ``nodes_written``.

    Returns:
        ``{write_ops, nodes_written, period, ops_allowance, overage_eligible}``
        for threshold checking, or None if the increment could not be WRITTEN
        (non-fatal — the window is known; the write is logged at WARNING and not
        retried at any call site). Since #4779 that write is also REPRESENTED
        durably, on the sibling ``metering_unmetered_increments`` surface with
        ``drop_class="increment_write_unconfirmed"``: a WARNING line on an
        ephemeral Fly rootfs is not a record (#3677). The class says
        UNCONFIRMED, not failed — a raise does not prove the increment was not
        written (#925's lost-response case), so the represented count is an
        upper bound on the loss. #3824 does NOT represent it — that counter
        rides the capture-cost MEASUREMENT row, a different surface.

    Raises:
        QuotaCheckError: the org's metering window is unresolvable. This is a
            SIGNAL, not enforcement (#3981): this writer's callers absorb the
            raise, alert the operator and serve the request, so it refuses no
            user request. Enforcement -- where a refusal exists -- lives at the
            pre-spend admission gate. Only window resolution raises; a failure
            of the increment write itself is still logged and swallowed (the
            window is known, but the increment is dropped — see Returns).
    """
    if not org_id:
        return None
    period = _require_period(org_id, "write-op metering increment")
    now_iso = datetime.now(timezone.utc).isoformat()  # noqa: UP017
    try:
        if _supabase_mode():
            from tortoise.supabase_control import (  # noqa: I001
                get_control_plane, metering_increment,
            )
            write_ops = metering_increment(
                get_control_plane(), org_id, period.start_iso, period.end_iso,
                n, nodes_written=nodes_written)
            nodes_written_total = nodes_written
        else:
            sdk = _reg_sdk()
            reg = sdk._get_registry()
            reg.query(
                "MERGE (m:MeteringRecord {org_id: $tid, period_start: $pstart}) "
                "SET m.period = $label, m.period_end = $pend, "
                "    m.write_ops = coalesce(m.write_ops, 0) + $n, "
                "    m.nodes_written = coalesce(m.nodes_written, 0) + $nw, "
                "    m.updated_at = $now",
                params={"tid": org_id, "pstart": period.start_iso,
                        "pend": period.end_iso, "label": period.label, "n": n,
                        "nw": nodes_written, "now": now_iso},
            )
            # #925 parity: the MERGE has COMMITTED, so the read-back is the only
            # best-effort step. Keeping it inside this ``try`` is the sibling of
            # the defect #925 fixed on the Supabase lane — a read-back blip
            # would raise into the handler below and be REPRESENTED as an
            # unmeterable increment that had in fact landed, which #4779 makes
            # durable. Fall back to the known delta instead.
            write_ops = n
            nodes_written_total = nodes_written
            try:
                rows = reg.query(
                    "MATCH (m:MeteringRecord "
                    "{org_id: $tid, period_start: $pstart}) "
                    "RETURN m.write_ops, m.nodes_written",
                    params={"tid": org_id, "pstart": period.start_iso},
                ).result_set
                if rows:
                    write_ops = int(rows[0][0])
                    nodes_written_total = int(rows[0][1])
            except Exception as e:
                _logger.warning(
                    "metering read-back failed after a committed increment "
                    "(non-fatal, and NOT a dropped increment): team=%s "
                    "period=%s error=%s", org_id, period.label, e,
                )
    except Exception as e:
        _logger.warning(
            "metering increment failed (non-fatal): team=%s period=%s error=%s",
            org_id, period.label, e,
        )
        # #4779 leg 2: the increment write did not CONFIRM, and until this call
        # that was visible only as the WARNING above. The window IS known here —
        # it is the write that failed — so this is a different ``drop_class``
        # from the window-unresolvable one, and the operator needs to tell them
        # apart. Never raises (it is a representation, and this is already a
        # handler).
        #
        # COST, STATED: this is one further blocking control-plane attempt on a
        # path that is ALREADY synchronous (the increment call above), and that
        # whole shape is the #4451 residual this writer does not own. The budget
        # is deliberately NOT shortened: a shorter one would silently lose the
        # record in the one class that has no alert, and the attempt costs
        # nothing next to a control plane that is already failing.
        record_unmetered_increment(
            "write_op", org_id, DROP_CLASS_INCREMENT_WRITE_UNCONFIRMED, e, n)
        return None

    # The increment HAS landed. The allowance/threshold work below is DERIVED,
    # observability-only bookkeeping: a failure there is NOT a dropped increment
    # and must never be represented as one. It used to sit inside the
    # increment's ``try``, where a pricing-config drift (``_ops_allowance``
    # raises KeyError on a missing required key — pricing.py:63) made this writer
    # report ``None``, i.e. claim a drop for an increment that had committed.
    # #4779's representation would have made that false claim DURABLE, so the
    # derived work is separated out and guarded on its own here.
    try:
        result = {
            "write_ops": write_ops,
            "nodes_written": nodes_written_total,
            "period": period.label,
            "period_start": period.start_iso,
            "period_end": period.end_iso,
            "ops_allowance": _ops_allowance(tier) if tier else 0,
            "overage_eligible": _overage_eligible(tier) if tier else False,
        }
        # Threshold events
        _check_thresholds(org_id, tier, result, n)
    except Exception as e:
        _logger.warning(
            "metering threshold bookkeeping failed (non-fatal, and NOT a "
            "dropped increment — the increment LANDED): team=%s period=%s "
            "error=%s", org_id, period.label, e,
        )
        return {
            "write_ops": write_ops,
            "nodes_written": nodes_written_total,
            "period": period.label,
            "period_start": period.start_iso,
            "period_end": period.end_iso,
            "ops_allowance": 0,
            "overage_eligible": False,
        }

    return result


# ── Threshold events ────────────────────────────────────────────────────────

_THRESHOLD_PCT = [80, 100]

# Track which thresholds have already been crossed to avoid duplicate events
# per period. In-memory only — resets on process restart (acceptable for v1;
# a duplicate alert on restart is better than missing an alert entirely).
_thresholds_fired: set[tuple[str, str, int]] = set()


def _check_thresholds(
    org_id: str,
    tier: str | None,
    result: dict,
    n: int = 1,
) -> None:
    """Emit log events if write_ops crossed an 80% or 100% threshold.

    Only fires for overage-eligible tiers — the set is
    ``product/pricing.json::billing.overage_tiers``, read through
    ``tortoise.pricing.has_overage()``; it is not restated here. Each
    threshold fires at most once per (org_id, period, pct) per process
    lifetime.
    """
    if not tier or not result.get("overage_eligible"):
        return
    allowance = result.get("ops_allowance", 0)
    if allowance <= 0:
        return
    write_ops = result.get("write_ops", 0)
    period = result.get("period", "")

    for pct in _THRESHOLD_PCT:
        threshold = int(allowance * pct / 100)
        # Crossed the threshold THIS increment (was below, now at or above).
        # `previous` accounts for the batch size n — a single jump over the
        # threshold (e.g. 0 → 105 with n=105) still fires the event.
        previous = write_ops - max(n, 1)
        if previous < threshold <= write_ops:
            # Deduped per WINDOW, not per month label (#3825): two different
            # billing periods of one org can share a "YYYY-MM" label (e.g.
            # Sep-03→Oct-03 and Sep-15→Oct-15), so keying on the label would
            # suppress a legitimate alert for the second period.
            key = (org_id, result.get("period_start") or period, pct)
            if key in _thresholds_fired:
                continue
            _thresholds_fired.add(key)
            level = logging.WARNING if pct == 80 else logging.ERROR
            _logger.log(
                level,
                "write-op threshold %d%% reached: team=%s period=%s count=%d/%d",
                pct, org_id, period, write_ops, allowance,
            )


def _reset_thresholds_for_tests() -> None:
    """Clear the in-memory threshold tracker (test helper only)."""
    _thresholds_fired.clear()


# ── Ask metering (#1987 Task 6) ──────────────────────────────────────────

#: Ask-lane metering rates: verified deepseek-direct published rates
#: $0.14/M input, $0.28/M output × a single documented ×1.5 safety factor
#: (covers the OpenRouter fallback-lane markup — the resolved lane may route
#: some traffic there). deepseek-direct is the CHEAPEST lane, so the meter
#: over-covers. Worst case ~9.2k in + 500 out ≈ $0.0014-0.0023/query, ~5-7×
#: under the $0.01 target.
ASK_METER_RATES = {"prompt_per_1m": 0.21, "completion_per_1m": 0.42}

# #2069: STRONG-lane rates — qwen3.8-max via OpenRouter at verified $2.00/M
# in, $6.00/M out × the same documented ×1.5 over-cover convention (so the
# meter never under-counts on the strong lane; real worst ~$0.021, METERED
# worst ~$0.032 — the $0.01/query structural target is broken for the strong
# lane, recorded as an owner decision, see docs/runbook/1987-ask-abstention-
# check.md §#2069).
ASK_METER_RATES_STRONG = {"prompt_per_1m": 3.00, "completion_per_1m": 9.00}

#: Family prefixes that meter at the STRONG rates — DERIVED from the
#: model_adapters routing map (the openrouter-only families), so adding a
#: family to the router automatically meters it strong (no drift possible).
#: Lazy import keeps this module import-order-independent (model_adapters
#: never imports metering).
def _strong_families() -> frozenset:
    from .model_adapters import _SPEC_FAMILY_PROVIDERS

    return frozenset(
        fam for fam, provs in _SPEC_FAMILY_PROVIDERS.items()
        if provs == {"openrouter"}
    )


def select_ask_meter_rates(model_id: str | None) -> dict:
    """Pick the ask-lane metering rates by the SERVING wire id's family
    (#2069): a family-prefixed strong-family spec (``qwen/qwen3.8-max`` —
    the ``_LockedReader.model`` wire id) → ``ASK_METER_RATES_STRONG``;
    everything else (bare ids, ``deepseek/*`` — incl. a deepseek spec
    forced to openrouter via ``TORTOISE_ASK_PROVIDER``) stays on the
    default deepseek envelope (the ×1.5 over-cover documents OpenRouter
    markup, metering.py rates docstring).
    """
    family = (model_id or "").split("/", 1)[0]
    if family in _strong_families():
        return ASK_METER_RATES_STRONG
    return ASK_METER_RATES


def estimate_ask_cost_usd(tokens_in: int, tokens_out: int,
                          rates: dict | None = None) -> float:
    """Estimate the per-query LLM cost at the ask-lane over-covered rates
    (#1987 Task 6) — the producer of the response's ``cost_estimate_usd``
    field (honestly named an ESTIMATE, never an exact bill).

    ``rates`` defaults to ``ASK_METER_RATES`` (``{"prompt_per_1m": …,
    "completion_per_1m": …}``); the consumed input quantity is
    ``input_tokens = estimate_tokens_ask(
    reader._system_prompt_for_question(qtype, question)) +
    estimate_tokens_ask(rendered_context)`` (Task 5).
    """
    r = rates if rates is not None else ASK_METER_RATES
    return (tokens_in / 1_000_000 * r["prompt_per_1m"]
            + tokens_out / 1_000_000 * r["completion_per_1m"])


def _selfhost_transport_active() -> bool:
    """True while a selfhost HTTP MCP transport is serving the request — the
    transport-keyed exemption channel (tortoise/transport.py; the value
    "selfhost" is NEVER the exemption key — a hosted org with the raw id
    "selfhost" is legal and MUST record usage, P1-4)."""
    from tortoise.transport import _selfhost_transport
    return _selfhost_transport.get()


def record_ask_usage(org_id: str | None, tier: str | None = None, *,
                     calls: int = 1, tokens_in: int = 0, tokens_out: int = 0,
                     cost_usd: float = 0.0,
                     _selfhost_transport: bool = False) -> dict | None:
    """Record a per-query ask usage increment (#1987 Task 6).

    Window resolution RAISES on an unresolvable anchor (#3825) rather than
    keying the row to a calendar month. That raise is a SIGNAL, not a refusal
    (#3981): the caller (``sdk.ask``) absorbs it, serves the answer and reports
    the dropped increment to the operator. A failure of the increment write
    itself stays non-fatal — logged at WARNING and dropped, not retried at any
    call site — and is REPRESENTED durably since #4779, on the sibling
    ``metering_unmetered_increments`` surface with
    ``drop_class="increment_write_unconfirmed"``. #3824 does NOT represent it:
    that counter rides the capture-cost MEASUREMENT row — a different surface,
    keyed to a capture session.
    Extends the ``:MeteringRecord`` (registry) with additive fields
    ``ask_calls``/``ask_tokens_in``/``ask_tokens_out``/``ask_cost_usd`` via
    the MERGE+coalesce pattern (mirrors ``record_write_ops``); Supabase mode
    routes through the ``metering_increment_ask`` seam.

    Exemptions (no record, zero writes): ``not org_id`` (stdio/None) OR the
    selfhost-transport ContextVar (``_selfhost_transport`` — set True ONLY
    by the selfhost HTTP MCP transport; the SELFHOST_ORG_ID value is never
    the exemption key). ``tier`` stays None for the ask lane (tier-based ask
    budgets are OUT of v1).

    Returns a dict summary or None (exempt/no-op/failure).
    """
    if not org_id or _selfhost_transport or _selfhost_transport_active():
        return None
    period = _require_period(org_id, "ask metering increment")
    now_iso = datetime.now(timezone.utc).isoformat()  # noqa: UP017
    # #4779 review: the drop is represented AFTER the lock is released. The
    # locked body hands its failure back instead of doing the control-plane
    # round trip itself — otherwise a blocking write inside the per-org
    # critical section would serialize every other ask increment for this org
    # behind a control plane that is already failing.
    pending: list[BaseException] = []
    with _ask_meter_lock(org_id):
        result = _record_ask_usage_locked(org_id, period, now_iso,
                                         calls=calls, tokens_in=tokens_in,
                                         tokens_out=tokens_out,
                                         cost_usd=cost_usd,
                                         pending=pending)
    for failure in pending:
        record_unmetered_increment(
            "ask_ledger", org_id, DROP_CLASS_INCREMENT_WRITE_UNCONFIRMED,
            failure, calls)
    return result


def _record_ask_usage_locked(org_id: str, period: MeteringPeriod,
                             now_iso: str, *,
                             calls: int, tokens_in: int, tokens_out: int,
                             cost_usd: float,
                             pending: list[BaseException]) -> dict | None:
    """The serialized increment body (under the per-org lock — embedded
    concurrency-safe). A failure is appended to ``pending`` and represented by
    the CALLER, after the lock is released (#4779 review). """
    try:
        if _supabase_mode():
            from tortoise.supabase_control import (  # noqa: I001
                get_control_plane, metering_increment_ask,
            )
            metering_increment_ask(get_control_plane(), org_id,
                                   period.start_iso, period.end_iso,
                                   calls=calls, tokens_in=tokens_in,
                                   tokens_out=tokens_out, cost_usd=cost_usd)
            return {"period": period.label,
                    "period_start": period.start_iso,
                    "period_end": period.end_iso,
                    "ask_calls": calls,
                    "ask_tokens_in": tokens_in,
                    "ask_tokens_out": tokens_out,
                    "ask_cost_usd": cost_usd}
        sdk = _reg_sdk()
        reg = sdk._get_registry()
        reg.query(
            "MERGE (m:MeteringRecord {org_id: $tid, period_start: $pstart}) "
            "SET m.period = $label, m.period_end = $pend, "
            "    m.ask_calls = coalesce(m.ask_calls, 0) + $calls, "
            "    m.ask_tokens_in = coalesce(m.ask_tokens_in, 0) + $tin, "
            "    m.ask_tokens_out = coalesce(m.ask_tokens_out, 0) + $tout, "
            "    m.ask_cost_usd = coalesce(m.ask_cost_usd, 0) + $cost, "
            "    m.updated_at = $now",
            params={"tid": org_id, "pstart": period.start_iso,
                    "pend": period.end_iso, "label": period.label,
                    "calls": calls, "tin": tokens_in, "tout": tokens_out,
                    "cost": cost_usd, "now": now_iso},
        )
        return {"period": period.label,
                "period_start": period.start_iso,
                "period_end": period.end_iso,
                "ask_calls": calls,
                "ask_tokens_in": tokens_in, "ask_tokens_out": tokens_out,
                "ask_cost_usd": cost_usd}
    except Exception as e:
        _logger.warning(
            "ask metering increment failed (non-fatal): team=%s period=%s "
            "error=%s", org_id, period.label, e,
        )
        # #4779 leg 2: the window IS known here (it is the WRITE that did not
        # confirm), so this is a distinct ``drop_class``. Handed to the caller,
        # which represents it AFTER the per-org lock is released (never raises).
        pending.append(e)
        return None


def get_ask_usage(org_id: str) -> dict:
    """Ask usage for *org_id* in the current billing period (#1987 Task 6).

    Returns ``{ask_calls, ask_tokens_in, ask_tokens_out, ask_cost_usd}`` for
    the org's current period — ZEROS for an org with no ask records yet (a
    successful read returning NO row is not an error; the MERGE only creates
    the record on the first write — P2-14). Read failures degrade to the
    zero-usage view (never 500).
    """
    zeros = {"ask_calls": 0, "ask_tokens_in": 0, "ask_tokens_out": 0,
             "ask_cost_usd": 0.0}

    def _zero_view(label: str,
                   period: MeteringPeriod | None = None) -> dict:
        return {**zeros, "period": label,
                "period_start": period.start_iso if period else None,
                "period_end": period.end_iso if period else None}

    if not org_id:
        return _zero_view(_display_period_label())
    try:
        period = _current_period(org_id)
    except Exception as e:
        # #923: this read never raises. An unresolvable WINDOW has no row to
        # read, so the degradation is the zero view — never a month key.
        _logger.warning(
            "ask usage query failed (degrading to zero view): team=%s "
            "error=%s", org_id, e,
        )
        return _zero_view(_display_period_label())
    try:
        if _supabase_mode():
            from tortoise.supabase_control import (  # noqa: I001
                get_control_plane, metering_get_usage,
            )
            row = metering_get_usage(get_control_plane(), org_id,
                                     period.start_iso)
            return {**zeros, **{k: row.get(k, 0) for k in zeros},
                    "period": period.label,
                    "period_start": period.start_iso,
                    "period_end": period.end_iso}
        sdk = _reg_sdk()
        reg = sdk._get_registry()
        rows = reg.query(
            "MATCH (m:MeteringRecord {org_id: $tid, period_start: $pstart}) "
            "RETURN m.ask_calls, m.ask_tokens_in, m.ask_tokens_out, "
            "m.ask_cost_usd",
            params={"tid": org_id, "pstart": period.start_iso},
        ).result_set
        if not rows:
            return _zero_view(period.label, period)
        return {
            "ask_calls": int(rows[0][0] or 0),
            "ask_tokens_in": int(rows[0][1] or 0),
            "ask_tokens_out": int(rows[0][2] or 0),
            "ask_cost_usd": float(rows[0][3] or 0.0),
            "period": period.label,
            "period_start": period.start_iso,
            "period_end": period.end_iso,
        }
    except Exception as e:
        _logger.warning(
            "ask usage query failed (degrading to zero view): team=%s "
            "period=%s error=%s", org_id, period.label, e,
        )
        return _zero_view(period.label, period)


def report_extraction_read_fault(org_id: str, error: BaseException) -> None:
    """Disclose a refused extraction without counting a dropped increment.

    Use the durable incident store independent of the failing control plane.
    The raw capture can still be stored. Only the extraction was not served.
    """
    try:
        from tortoise.operator_alert import EXTRACTION_METER_READ_FAULT_KIND, alert_operator

        # Incident titles can be published. Preserve per-org deduplication
        # without putting an internal identifier in the title or body.
        subject = hashlib.sha256(org_id.encode()).hexdigest()[:24]
        alert_operator(EXTRACTION_METER_READ_FAULT_KIND, subject, {
            "dimension": "capture_extraction", "served": False,
            "drop_class": "extraction_meter_read_fault",
            "error_type": type(error).__name__,
        })
    except Exception:
        _logger.warning("Could not dispatch extraction meter fault", exc_info=True)


def _capture_increment_missing(org_id: str, period: MeteringPeriod) -> bool:
    """Is any capture increment unconfirmed in this window? (#10776)

    One counter per lane/class. Its count spans all windows, but the latest
    observation suffices for existence in the current half-open window.
    A past incident must not keep extraction paused after renewal.
    """
    for row in get_unmetered_increments(org_id):
        # Batch ingestion charges this same ledger. Its window failures
        # have their own swallow site, while writer failures share a lane.
        if row["lane"] not in ("capture_ledger", "batch_ingest"):
            continue
        observed = _anchor_instant(row["last_observed_at"])
        if observed is None or row["increments"] <= 0:
            raise ValueError("Unreadable capture drop counter")
        if period.start <= observed < period.end:
            return True
    return False


def _allowance_month(period: MeteringPeriod, now: datetime | None = None) -> MeteringPeriod:
    """Split long invoices on UTC monthly anniversaries of the original anchor.

    Clamp each anniversary independently so Jan 31 → Feb 28 → Mar 31.
    Never grant a fresh allowance beyond the last confirmed invoice boundary.
    """
    from calendar import monthrange

    anchor = period.start
    now = now or datetime.now(UTC)
    start = anchor
    index = 1
    # An annual renewal can restore a Feb 29 anchor after a Feb 28 start.
    # Its final day belongs to month twelve, never a thirteenth allowance.
    while index < 12:
        year, month = divmod(anchor.month - 1 + index, 12)
        year += anchor.year
        month += 1
        boundary = anchor.replace(year=year, month=month,
                                  day=min(anchor.day, monthrange(year, month)[1]))
        if boundary >= period.end or boundary > now:
            return MeteringPeriod(start, min(period.end, boundary))
        start = boundary
        index += 1
    return MeteringPeriod(start, period.end)


def get_capture_usage(org_id: str, *, lifetime: bool = False,
                      check_drops: bool = False) -> dict:
    """Extraction TOKEN usage for *org_id* (#4051, #5331).

    By default this is the current window. A one-off starter budget sums all
    windows. The period fields still identify the current accounting window,
    where check_drops detects an incomplete ledger even if a row exists.

    The READ side of the ``capture_extraction`` dimension. ``record_capture_usage``
    has written ``capture_tokens_in``/``capture_tokens_out`` since #5045, and
    nothing read them back per org until #9567 D11/D12 — the DECLARED reader on
    ``cost_dimensions.capture_extraction`` WAS ``get_current_usage``, which
    returns WRITE OPS (a different dimension: ``write_ops``'s REGISTRY reader is
    ``measure_write_ops`` and ``get_current_usage`` is the unfail-closed display
    read behind ``/v1/team``). An allowance cannot be enforced against a figure
    nobody can read, so this is the reader, not a new dimension: it reads the
    columns the writer already maintains, and the registry declares it.

    ⚠️ ONE function, TWO landed contracts — reconciled deliberately, not merged
    by accident (#10668 review round 12). #4051 landed this reader first
    (PR #10640) with ``{capture_calls, capture_tokens_in, capture_tokens_out,
    capture_cost_usd} + period trio`` and a zero-view degradation; #9567's branch
    defined a SECOND ``def get_capture_usage`` at the same insertion point with
    ``{measured, unmeasured_reason, capture_tokens_total, …}``. Python does not
    error on a duplicate ``def`` — the last one silently wins — so the merge had
    to be a decision. It is this body, which is a strict superset: every key
    #4051's landed tests assert (``capture_cost_usd`` included) plus the two
    facts the gate cannot work without.

    Returns ``{measured, unmeasured_reason, capture_calls, capture_tokens_in,
    capture_tokens_out, capture_tokens_total, capture_cost_usd, period,
    period_start, period_end}``.

    ⚠️ ``measured`` is NOT ``total > 0``. A capture whose extraction reported no
    provider usage records ZERO tokens, and #5045 states that caveat explicitly:
    a zero there is not evidence of a free capture. So a zero IS a reading. It is
    ``False`` only when the ledger could not be read at all —
    ``"absent"`` (no row for the window: nobody has captured yet),
    ``"unmetered_increment"`` (a current-window write is unconfirmed),
    ``"read_error"`` (the store refused the query) or
    ``"period_error"`` (the billing window itself was unresolvable). The reason
    TRAVELS rather than being flattened into the number, because the two halves
    are decided differently downstream: ``read_error``/``period_error`` must
    REFUSE, while ``absent`` is the per-dimension decision a cumulative FLOW
    declares as a zero (``allowance_gate.AllowanceDimension.absent_is_zero``,
    #9567 review round 3 — the row is MERGE-created by the capture itself, so
    refusing an absence would deadlock the window it is waiting for).

    ⛔ NEVER RAISES (#923, #4051) — that half of the landed contract is kept
    exactly: a failed read degrades to the zero view and NAMES why in
    ``unmeasured_reason``. The gate, not this reader, turns a named fault into a
    refusal; a reader that raised would 500 a read path that must not fail.

    ``period`` is the DERIVED ``"YYYY-MM"`` label, mirroring ``get_ask_usage``;
    the window the figure was read from is exposed as ``period_start`` /
    ``period_end``.
    """
    zeros = {
        "measured": False,
        "unmeasured_reason": "absent",
        "capture_calls": 0,
        "capture_tokens_in": 0,
        "capture_tokens_out": 0,
        "capture_tokens_total": 0,
        "capture_cost_usd": 0.0,
    }

    def _view(label: str, period: MeteringPeriod | None = None,
              **over: object) -> dict:
        return {**zeros, **over, "period": label,
                "period_start": period.start_iso if period else None,
                "period_end": period.end_iso if period else None}

    if not org_id:
        return _view(_display_period_label())
    try:
        period = _current_period(org_id)
    except Exception as e:
        # #923: this read never raises. An unresolvable WINDOW has no row to
        # read, so the degradation is the zero view — never a month key — and
        # the reason travels so a gate reading it can fail closed on a NAMED
        # fault (#3981: an unresolvable window is a SIGNAL, not an absence).
        _logger.warning(
            "capture usage query failed (no window): team=%s error=%s",
            org_id, e,
        )
        return _view(_display_period_label(), unmeasured_reason="period_error")
    try:
        if check_drops and _capture_increment_missing(org_id, period):
            return _view(period.label, period, unmeasured_reason="unmetered_increment")
        if _supabase_mode():
            from tortoise.supabase_control import (  # noqa: I001
                get_control_plane, metering_get_capture_usage,
            )
            from tortoise.credit_ledger import paid_allowance, paid_cap_armed

            cp = get_control_plane()
            if (paid_cap_armed() and period.end - period.start > timedelta(days=31)
                    and paid_allowance(org_id) is not None):
                period = _allowance_month(period)
                row = cp.rpc_value("credit_month_usage", {
                    "p_org": org_id, "p_start": period.start_iso})
            else:
                row = metering_get_capture_usage(
                    cp, org_id, None if lifetime else period.start_iso)
            return _view(period.label, period, **row,
                         capture_tokens_total=row["capture_tokens_in"]
                         + row["capture_tokens_out"])
        sdk = _reg_sdk()
        reg = sdk._get_registry()
        match = "MATCH (m:MeteringRecord {org_id: $tid}) "
        params = {"tid": org_id}
        if not lifetime:
            match += "WHERE m.period_start = $pstart "
            params["pstart"] = period.start_iso
        rows = reg.query(
            match + "RETURN m.capture_calls, m.capture_tokens_in, "
            "m.capture_tokens_out, m.capture_cost_usd",
            params=params,
        ).result_set
        if not rows:
            return _view(period.label, period)
        # Shared registry rows created by another meter have no capture
        # properties until the first extraction. Only those nulls mean zero.
        tin = tout = 0
        for calls, incoming, outgoing, _ in rows:
            if calls is None and incoming is None and outgoing is None:
                continue
            if any(type(n) is not int or n < 0 for n in (incoming, outgoing)):
                raise ValueError("Unreadable capture token counter")
            tin += incoming
            tout += outgoing
        return _view(
            period.label, period, measured=True, unmeasured_reason=None,
            capture_calls=sum(int(r[0] or 0) for r in rows),
            capture_tokens_in=tin, capture_tokens_out=tout,
            capture_tokens_total=tin + tout,
            capture_cost_usd=sum(float(r[3] or 0.0) for r in rows))
    except Exception as e:
        _logger.warning(
            "capture usage query failed (no reading): team=%s period=%s "
            "error=%s", org_id, period.label, e,
        )
        return _view(period.label, period, unmeasured_reason="read_error")
# ── Stock/flow conversion: nodes per billed write op (#4495) ────────────────
#
# WHY. The price book publishes a monthly write-op FLOW
# (`included_write_ops_per_month`) and a permanent node STOCK cap
# (`max_graph_nodes`, enforced as a WRITE REFUSAL). The two were set with no
# designed relationship, so the stock can refuse the writes the flow was sold
# for (#4495). The conversion between the axes is `r` = net-new non-episodic
# nodes per billed write op, and it is the ONE input that decides whether a
# tier's allowance is deliverable at all (`pricing.allowance_reachability`).
#
# `r` has been RECORDED on every increment since epic #909 §4.4/W-4 — the
# `nodes_written` column sits beside `write_ops` in both lanes
# (registry: the `MeteringRecord` MERGE; Supabase: the `metering_increment`
# RPC) — and was never READ for this question. Three prior hand-derived tables
# on #4495 disagreed because they could not consult it. This is the read side.
#
# INDEPENDENT OF BILLING, BY CONSTRUCTION: nothing here prices, caps, throttles
# or refuses. It is a measurement of work already done.


def get_write_op_yield(org_id: str) -> dict:
    """Net-new non-episodic nodes PER BILLED WRITE OP for the current period.

    Returns ``{write_ops, nodes_written, nodes_per_op, measured,
    nodes_attribution, period, period_start, period_end}``.

    ``measured`` is True ONLY when a yield was actually RECORDED. It is False in
    all four other cases, and ``nodes_attribution`` says which one:

    - ``"absent"`` — no ledger row, or a row with no write ops yet: nobody has
      written, so this org says nothing;
    - ``"unattributed"`` — write ops were BILLED but no node yield was
      recorded (`nodes_written == 0`);
    - ``"read_error"`` — the ledger row could not be read;
    - ``"period_error"`` — the billing WINDOW could not be resolved, so the
      ledger was never consulted. It is a different fault (a subscription
      anchor, ``_current_period``'s deliberate raise, #3981) and an operator
      sent to "the ledger" for it would be looking in the wrong place.

    ⛔ ``nodes_per_op`` is ``None`` — NEVER 0 — whenever ``measured`` is False,
    and for ``"unattributed"`` that is the WHOLE POINT. The ledger cannot tell a
    genuine zero yield from an unrecorded one, because three write paths bill a
    write op while leaving ``nodes_written`` at its 0 default:
    ``POST /v1/points`` (one point, ``nodes_written=1`` is NOT passed —
    ``hosted_api.py:8651``), the LIVE capture lane ``_capture_session_impl``
    behind ``POST /v1/sessions`` and the ``tortoise_session_capture`` MCP tool
    (``hosted_api.py:13709``), and every MCP tool write
    (``_quota_gated``'s ``record_write_ops(org_id, tier=…)`` call in
    ``mcp_server.py`` — named by SYMBOL, not by line number: the line pointer
    that used to sit here went stale the moment #8135 inserted ~130 lines
    above it, #9093 review P3).

    A genuine ``r = 0`` does exist — a dedup re-commit, a supersede-only delta,
    a replay, a hold commit all add no net-new node — but it is
    indistinguishable here from the unrecorded shape above, so a reader must
    NOT turn ``write_ops > 0, nodes_written == 0`` into "this org consumes no
    stock": that is absence reported as a measurement, and it would manufacture
    a REACHABLE verdict for the very org whose yield went unrecorded.
    ``r = 0`` may only be supplied as an explicit hypothetical
    (``pricing.allowance_reachability(tier, 0)``).

    ⚠️ Where a yield IS recorded it is still a LOWER BOUND on the true yield
    (those three paths contribute ops but no nodes), so measured ``r`` is ≤
    true ``r`` and the measured REACHABILITY is an UPPER bound: reality is at
    most this good, and the defect it measures (#4495) is at least as large as
    the reading says.

    A read failure degrades to the unmeasured view with ``nodes_attribution =
    "read_error"`` (never 0 yield, never a claim of absence) and never 500s —
    the same posture as ``get_ask_usage``.
    """
    def _view(write_ops: int, nodes_written: int, label: str,
              period: MeteringPeriod | None = None,
              read_ok: bool = True, period_ok: bool = True) -> dict:
        if not period_ok:
            attribution = "period_error"
        elif not read_ok:
            attribution = "read_error"
        elif write_ops <= 0:
            attribution = "absent"
        elif nodes_written <= 0:
            attribution = "unattributed"
        else:
            attribution = "recorded"
        measured = attribution == "recorded"
        return {
            "write_ops": write_ops,
            "nodes_written": nodes_written,
            "nodes_per_op": (nodes_written / write_ops) if measured else None,
            "measured": measured,
            "nodes_attribution": attribution,
            "period": label,
            "period_start": period.start_iso if period else None,
            "period_end": period.end_iso if period else None,
        }

    if not org_id:
        return _view(0, 0, _display_period_label())
    try:
        period = _current_period(org_id)
    except Exception as e:
        # #923 posture: an unresolvable WINDOW has no row to read, so the
        # degradation is the unmeasured view — never a month key and never 0.
        # #3981: the raise is a deliberate SIGNAL about the org's subscription
        # anchor, and it is NOT the same fault as an unreadable ledger.
        _logger.warning(
            "write-op yield: billing window unresolvable: team=%s error=%s",
            org_id, e,
        )
        return _view(0, 0, _display_period_label(), period_ok=False)
    try:
        if _supabase_mode():
            from tortoise.supabase_control import (  # noqa: I001
                get_control_plane, metering_get_write_op_counters,
            )
            row = metering_get_write_op_counters(
                get_control_plane(), org_id, period.start_iso)
            return _view(int(row.get("write_ops") or 0),
                         int(row.get("nodes_written") or 0),
                         period.label, period)
        sdk = _reg_sdk()
        reg = sdk._get_registry()
        rows = reg.query(
            "MATCH (m:MeteringRecord {org_id: $tid, period_start: $pstart}) "
            "RETURN m.write_ops, m.nodes_written",
            params={"tid": org_id, "pstart": period.start_iso},
        ).result_set
        if not rows:
            return _view(0, 0, period.label, period)
        return _view(int(rows[0][0] or 0), int(rows[0][1] or 0),
                     period.label, period)
    except Exception as e:
        # A failed READ is not an absent row: reporting it as "no write ops"
        # would send an operator to look for writes that may exist.
        _logger.warning(
            "write-op yield query failed (degrading to unmeasured view): "
            "team=%s period=%s error=%s", org_id, period.label, e,
        )
        return _view(0, 0, period.label, period, read_ok=False)


# ── Embed lane: per-org ENCODE workload (#4488) ─────────────────────────────
#
# WHY. The ask/capture lanes record LLM PROVIDER work, which has a billable
# token count. A local `sentence-transformers` encode consumes CPU seconds and
# RAM and produces no such count, so embedding work was invisible to every
# existing figure. These two functions put that workload on the SAME durable
# per-period row, so the reading needs no new store and no new read path.
#
# NOT a billing change (#4488 is explicit): nothing here prices, caps, throttles
# or bills. The columns are WORKLOAD, and `get_cohort_spend_usd` does not read
# them — the spend ceiling is untouched by construction.


def record_embedding_usage(org_id: str | None, *, calls: int = 0,
                           texts: int = 0, chars: int = 0,
                           wall_ms: float = 0.0, skipped: int = 0,
                           model: str | None = None,
                           revision: str | None = None,
                           identity_mixed: bool = False,
                           _selfhost_transport: bool = False) -> dict | None:
    """Record one batch of embedding-encode WORKLOAD for *org_id* (#4488).

    Window resolution RAISES on an unresolvable anchor (#3825), exactly like the
    other writers. That raise is a SIGNAL, not a refusal (#3981): the caller
    (``embed_metering.flush_tally``) absorbs it, the write is served, and the
    dropped increment is reported to the operator on the ``embed`` lane. A
    failure of the increment RPC itself stays non-fatal — logged at WARNING and
    dropped, not retried at any call site (representing that increment is
    #3824, the same residual as the other lanes).

    ``model``/``revision`` are the identity of the encoder that did the work
    (``embeddings.embedding_identity()``): they travel WITH the figure so a
    reading cannot be silently attributed to an encoder that did not run.
    ``identity_mixed`` latches once a second, DIFFERENT identity is seen in the
    same window (see the MERGE below). ``skipped`` counts encode attempts that
    ran NO model work (embedder unavailable) — recorded so a zero cannot be
    read as "the embedder ran and produced nothing".

    Exemptions mirror ``record_ask_usage``: ``not org_id`` (stdio/None) or the
    selfhost-transport ContextVar (the value ``selfhost`` is NEVER the key).

    A NON-FINITE ``wall_ms`` is dropped to 0.0 (with a warning): the value is
    summed into a figure an operator reads, and a ``nan`` would poison it.
    """
    if not org_id or _selfhost_transport or _selfhost_transport_active():
        return None
    if not math.isfinite(wall_ms):
        _logger.warning(
            "embed metering dropped a non-finite wall_ms (team=%s wall_ms=%r) "
            "— recording 0.0 rather than poisoning the figure",
            org_id, wall_ms,
        )
        wall_ms = 0.0
    period = _require_period(org_id, "embed metering increment")
    now_iso = datetime.now(timezone.utc).isoformat()  # noqa: UP017
    with _ask_meter_lock(org_id):
        return _record_embedding_usage_locked(
            org_id, period, now_iso, calls=calls, texts=texts, chars=chars,
            wall_ms=wall_ms, skipped=skipped, model=model, revision=revision,
            identity_mixed=identity_mixed,
        )


def _record_embedding_usage_locked(org_id: str, period: MeteringPeriod,
                                   now_iso: str, *, calls: int, texts: int,
                                   chars: int, wall_ms: float, skipped: int,
                                   model: str | None, revision: str | None,
                                   identity_mixed: bool) -> dict | None:
    """The serialized embed increment body.

    THE MIXED FLAG IS STICKY, PAIRED, AND SKIP-SAFE. It is computed in its own
    SET clause, BEFORE the identity is assigned, from the STORED identity — so
    the flag reflects the change that was observed, not the value we are about
    to write. ``coalesce($model, m.embed_model)`` makes a skipped-only flush
    (``model=NULL``) leave the stored identity INTACT and the flag UNCHANGED: a
    tally that ran no model work must never erase the identity of the encoder
    the window actually used, nor claim a swap that did not happen. And because
    the term latching a swap requires ``$model IS NOT NULL``, a skip-only row
    cannot flip it either.
    """
    try:
        if _supabase_mode():
            from tortoise.supabase_control import (  # noqa: I001
                get_control_plane, metering_increment_embedding,
            )
            metering_increment_embedding(
                get_control_plane(), org_id, period.start_iso, period.end_iso,
                calls=calls, texts=texts, chars=chars, wall_ms=wall_ms,
                skipped=skipped, model=model, revision=revision,
                identity_mixed=identity_mixed,
            )
            return {"period": period.label,
                    "period_start": period.start_iso,
                    "period_end": period.end_iso,
                    "embed_calls": calls, "embed_texts": texts,
                    "embed_chars": chars, "embed_wall_ms": wall_ms,
                    "embed_skipped": skipped, "embed_model": model,
                    "embed_revision": revision,
                    "embed_identity_mixed": identity_mixed}
        sdk = _reg_sdk()
        reg = sdk._get_registry()
        reg.query(
            "MERGE (m:MeteringRecord {org_id: $tid, period_start: $pstart}) "
            "SET m.period = $label, m.period_end = $pend, "
            "    m.embed_identity_mixed = "
            "        coalesce(m.embed_identity_mixed, false) OR $mixed "
            "        OR (m.embed_model IS NOT NULL AND $model IS NOT NULL "
            "            AND (coalesce(m.embed_model, '') <> $model "
            "                 OR coalesce(m.embed_revision, '') "
            "                    <> coalesce($revision, ''))) "
            "SET m.embed_model = coalesce($model, m.embed_model), "
            "    m.embed_revision = coalesce($revision, m.embed_revision), "
            "    m.embed_calls = coalesce(m.embed_calls, 0) + $calls, "
            "    m.embed_texts = coalesce(m.embed_texts, 0) + $texts, "
            "    m.embed_chars = coalesce(m.embed_chars, 0) + $chars, "
            "    m.embed_wall_ms = coalesce(m.embed_wall_ms, 0.0) + $wall_ms, "
            "    m.embed_skipped = coalesce(m.embed_skipped, 0) + $skipped, "
            "    m.updated_at = $now",
            params={"tid": org_id, "pstart": period.start_iso,
                    "pend": period.end_iso, "label": period.label,
                    "calls": calls, "texts": texts, "chars": chars,
                    "wall_ms": wall_ms, "skipped": skipped,
                    "model": model, "revision": revision,
                    "mixed": identity_mixed, "now": now_iso},
        )
        return {"period": period.label,
                "period_start": period.start_iso,
                "period_end": period.end_iso,
                "embed_calls": calls, "embed_texts": texts,
                "embed_chars": chars, "embed_wall_ms": wall_ms,
                "embed_skipped": skipped, "embed_model": model,
                "embed_revision": revision,
                "embed_identity_mixed": identity_mixed}
    except Exception as e:
        _logger.warning(
            "embed metering increment failed (non-fatal): team=%s period=%s "
            "error=%s", org_id, period.label, e,
        )
        return None


def get_embedding_usage(org_id: str) -> dict:
    """Embedding-encode workload for *org_id* in the current period (#4488).

    Returns the ``embed_*`` fields for the org's current window — ZEROS (and a
    ``None`` identity) for an org with no embed records yet: a successful read
    returning NO row is not an error (the MERGE only creates the record on the
    first write, P2-14). Read failures degrade to the zero view (never 500,
    #923), including an unresolvable window.
    """
    zeros: dict = {"embed_calls": 0, "embed_texts": 0, "embed_chars": 0,
                   "embed_wall_ms": 0.0, "embed_skipped": 0,
                   "embed_model": None, "embed_revision": None,
                   "embed_identity_mixed": False}

    def _zero_view(label: str,
                   period: MeteringPeriod | None = None) -> dict:
        return {**zeros, "period": label,
                "period_start": period.start_iso if period else None,
                "period_end": period.end_iso if period else None}

    if not org_id:
        return _zero_view(_display_period_label())
    try:
        period = _current_period(org_id)
    except Exception as e:
        _logger.warning(
            "embed usage query failed (degrading to zero view): team=%s "
            "error=%s", org_id, e,
        )
        return _zero_view(_display_period_label())
    try:
        if _supabase_mode():
            from tortoise.supabase_control import (  # noqa: I001
                get_control_plane, metering_get_embed_usage,
            )
            row = metering_get_embed_usage(get_control_plane(), org_id,
                                           period.start_iso)
            out = {**zeros}
            out.update({k: row.get(k) for k in zeros if k in row})
            out.update({"period": period.label,
                        "period_start": period.start_iso,
                        "period_end": period.end_iso})
            return out
        sdk = _reg_sdk()
        reg = sdk._get_registry()
        rows = reg.query(
            "MATCH (m:MeteringRecord {org_id: $tid, period_start: $pstart}) "
            "RETURN m.embed_calls, m.embed_texts, m.embed_chars, "
            "m.embed_wall_ms, m.embed_skipped, m.embed_model, "
            "m.embed_revision, m.embed_identity_mixed",
            params={"tid": org_id, "pstart": period.start_iso},
        ).result_set
        if not rows:
            return _zero_view(period.label, period)
        r = rows[0]
        return {
            "embed_calls": int(r[0] or 0),
            "embed_texts": int(r[1] or 0),
            "embed_chars": int(r[2] or 0),
            "embed_wall_ms": float(r[3] or 0.0),
            "embed_skipped": int(r[4] or 0),
            "embed_model": r[5],
            "embed_revision": r[6],
            "embed_identity_mixed": bool(r[7]) if r[7] is not None else False,
            "period": period.label,
            "period_start": period.start_iso,
            "period_end": period.end_iso,
        }
    except Exception as e:
        _logger.warning(
            "embed usage query failed (degrading to zero view): team=%s "
            "period=%s error=%s", org_id, period.label, e,
        )
        return _zero_view(period.label, period)


# ── Retrieval lane: per-org SEARCH workload (#4489) ─────────────────────────
#
# WHY. Reads are free by DECISION (``product/pricing.json`` →
# ``billing.reads_free: true``), so the engine cost of answering a query had no
# meter at all: the only per-org dimension was write-ops, and a read-heavy org
# and an idle one were indistinguishable. These two functions put that workload
# on the SAME durable per-period row, so the reading needs no new store and no
# new read path.
#
# NOT a billing change (#4489 is explicit): nothing here prices, caps, throttles
# or bills. The columns are WORKLOAD, and `get_cohort_spend_usd` does not read
# them — the spend ceiling is untouched by construction.


def record_retrieval_usage(org_id: str | None, *, queries: int = 0,
                           leg_runs: int = 0, leg_degraded: int = 0,
                           wall_ms: float = 0.0, leg_fts: int = 0,
                           leg_vector: int = 0, leg_structural: int = 0,
                           _selfhost_transport: bool = False) -> dict | None:
    """Record one batch of RETRIEVAL workload for *org_id* (#4489).

    Window resolution RAISES on an unresolvable anchor (#3825), exactly like the
    other writers. That raise is a SIGNAL, not a refusal (#3981): the caller
    (``retrieval_metering.flush_tally``) absorbs it, the read is served, and the
    dropped increment is reported to the operator on the ``retrieval`` lane. A
    failure of the increment RPC itself stays non-fatal — logged at WARNING and
    dropped, not retried at any call site (representing that increment is
    #3824, the same residual as the other lanes).

    The leg counters are the RECORDED vocabulary (``fts`` / ``vector`` /
    ``structural``) — a name outside it is folded into ``leg_runs`` at the
    caller (``retrieval_metering``), so the row shape cannot grow by accident.

    Exemptions mirror ``record_embedding_usage``: ``not org_id`` (stdio/None)
    or the selfhost-transport ContextVar (the value ``selfhost`` is NEVER the
    key).

    A NON-FINITE ``wall_ms`` is dropped to 0.0 (with a warning): the value is
    summed into a figure an operator reads, and a ``nan`` would poison it.
    """
    if not org_id or _selfhost_transport or _selfhost_transport_active():
        return None
    if not math.isfinite(wall_ms):
        _logger.warning(
            "retrieval metering dropped a non-finite wall_ms (team=%s "
            "wall_ms=%r) — recording 0.0 rather than poisoning the figure",
            org_id, wall_ms,
        )
        wall_ms = 0.0
    period = _require_period(org_id, "retrieval metering increment")
    now_iso = datetime.now(timezone.utc).isoformat()  # noqa: UP017
    with _ask_meter_lock(org_id):
        return _record_retrieval_usage_locked(
            org_id, period, now_iso, queries=queries, leg_runs=leg_runs,
            leg_degraded=leg_degraded, wall_ms=wall_ms, leg_fts=leg_fts,
            leg_vector=leg_vector, leg_structural=leg_structural,
        )


def _record_retrieval_usage_locked(org_id: str, period: MeteringPeriod,
                                   now_iso: str, *, queries: int,
                                   leg_runs: int, leg_degraded: int,
                                   wall_ms: float, leg_fts: int,
                                   leg_vector: int,
                                   leg_structural: int) -> dict | None:
    """The serialized retrieval increment body (see the embed sibling)."""
    try:
        if _supabase_mode():
            from tortoise.supabase_control import (  # noqa: I001
                get_control_plane, metering_increment_retrieval,
            )
            metering_increment_retrieval(
                get_control_plane(), org_id, period.start_iso, period.end_iso,
                queries=queries, leg_runs=leg_runs, leg_degraded=leg_degraded,
                wall_ms=wall_ms, leg_fts=leg_fts, leg_vector=leg_vector,
                leg_structural=leg_structural,
            )
            return {"period": period.label,
                    "period_start": period.start_iso,
                    "period_end": period.end_iso,
                    "retrieval_queries": queries,
                    "retrieval_leg_runs": leg_runs,
                    "retrieval_leg_degraded": leg_degraded,
                    "retrieval_wall_ms": wall_ms,
                    "retrieval_leg_fts": leg_fts,
                    "retrieval_leg_vector": leg_vector,
                    "retrieval_leg_structural": leg_structural}
        sdk = _reg_sdk()
        reg = sdk._get_registry()
        reg.query(
            "MERGE (m:MeteringRecord {org_id: $tid, period_start: $pstart}) "
            "SET m.period = $label, m.period_end = $pend, "
            "    m.retrieval_queries = "
            "        coalesce(m.retrieval_queries, 0) + $queries, "
            "    m.retrieval_leg_runs = "
            "        coalesce(m.retrieval_leg_runs, 0) + $leg_runs, "
            "    m.retrieval_leg_degraded = "
            "        coalesce(m.retrieval_leg_degraded, 0) + $leg_degraded, "
            "    m.retrieval_wall_ms = "
            "        coalesce(m.retrieval_wall_ms, 0.0) + $wall_ms, "
            "    m.retrieval_leg_fts = "
            "        coalesce(m.retrieval_leg_fts, 0) + $leg_fts, "
            "    m.retrieval_leg_vector = "
            "        coalesce(m.retrieval_leg_vector, 0) + $leg_vector, "
            "    m.retrieval_leg_structural = "
            "        coalesce(m.retrieval_leg_structural, 0) + $leg_structural, "
            "    m.updated_at = $now",
            params={"tid": org_id, "pstart": period.start_iso,
                    "pend": period.end_iso, "label": period.label,
                    "queries": queries, "leg_runs": leg_runs,
                    "leg_degraded": leg_degraded, "wall_ms": wall_ms,
                    "leg_fts": leg_fts, "leg_vector": leg_vector,
                    "leg_structural": leg_structural, "now": now_iso},
        )
        return {"period": period.label,
                "period_start": period.start_iso,
                "period_end": period.end_iso,
                "retrieval_queries": queries,
                "retrieval_leg_runs": leg_runs,
                "retrieval_leg_degraded": leg_degraded,
                "retrieval_wall_ms": wall_ms,
                "retrieval_leg_fts": leg_fts,
                "retrieval_leg_vector": leg_vector,
                "retrieval_leg_structural": leg_structural}
    except Exception as e:
        _logger.warning(
            "retrieval metering increment failed (non-fatal): team=%s "
            "period=%s error=%s", org_id, period.label, e,
        )
        return None


def get_retrieval_usage(org_id: str) -> dict:
    """Retrieval workload for *org_id* in the current period (#4489).

    Returns the ``retrieval_*`` fields for the org's current window — ZEROS for
    an org with no retrieval records yet: a successful read returning NO row is
    not an error (the MERGE only creates the record on the first write, P2-14).
    Read failures degrade to the zero view (never 500, #923), including an
    unresolvable window.
    """
    zeros: dict = {"retrieval_queries": 0, "retrieval_leg_runs": 0,
                   "retrieval_leg_degraded": 0, "retrieval_wall_ms": 0.0,
                   "retrieval_leg_fts": 0, "retrieval_leg_vector": 0,
                   "retrieval_leg_structural": 0}

    def _zero_view(label: str,
                   period: MeteringPeriod | None = None) -> dict:
        return {**zeros, "period": label,
                "period_start": period.start_iso if period else None,
                "period_end": period.end_iso if period else None}

    if not org_id:
        return _zero_view(_display_period_label())
    try:
        period = _current_period(org_id)
    except Exception as e:
        _logger.warning(
            "retrieval usage query failed (degrading to zero view): team=%s "
            "error=%s", org_id, e,
        )
        return _zero_view(_display_period_label())
    try:
        if _supabase_mode():
            from tortoise.supabase_control import (  # noqa: I001
                get_control_plane, metering_get_retrieval_usage,
            )
            row = metering_get_retrieval_usage(get_control_plane(), org_id,
                                               period.start_iso)
            out = {**zeros}
            out.update({k: row.get(k) for k in zeros if k in row})
            out.update({"period": period.label,
                        "period_start": period.start_iso,
                        "period_end": period.end_iso})
            return out
        sdk = _reg_sdk()
        reg = sdk._get_registry()
        rows = reg.query(
            "MATCH (m:MeteringRecord {org_id: $tid, period_start: $pstart}) "
            "RETURN m.retrieval_queries, m.retrieval_leg_runs, "
            "m.retrieval_leg_degraded, m.retrieval_wall_ms, "
            "m.retrieval_leg_fts, m.retrieval_leg_vector, "
            "m.retrieval_leg_structural",
            params={"tid": org_id, "pstart": period.start_iso},
        ).result_set
        if not rows:
            return _zero_view(period.label, period)
        r = rows[0]
        return {
            "retrieval_queries": int(r[0] or 0),
            "retrieval_leg_runs": int(r[1] or 0),
            "retrieval_leg_degraded": int(r[2] or 0),
            "retrieval_wall_ms": float(r[3] or 0.0),
            "retrieval_leg_fts": int(r[4] or 0),
            "retrieval_leg_vector": int(r[5] or 0),
            "retrieval_leg_structural": int(r[6] or 0),
            "period": period.label,
            "period_start": period.start_iso,
            "period_end": period.end_iso,
        }
    except Exception as e:
        _logger.warning(
            "retrieval usage query failed (degrading to zero view): team=%s "
            "period=%s error=%s", org_id, period.label, e,
        )
        return _zero_view(period.label, period)


# ── Capture lane: measured per-session extraction cost (#3665 / #3359) ──────
#
# #3359 made the hosted capture path MEASURE per-session LLM cost (provider-
# authoritative ``last_cost_usd`` rolled up by ``extractor_v2._rollup_llm``)
# and emit it as an ``analytics_events`` row. That is a measurement, not a
# ledger — nothing keyed by org+period, so a spend CEILING cannot read it
# without scanning every capture row in the period. These two functions put
# the SAME measurement on the durable per-period ``:MeteringRecord`` (columns
# from migration 20260917000001) so that a pre-spend gate can answer "what has
# this cohort spent this period?" in one row-per-org read. No parallel system:
# it is exactly the ``record_ask_usage`` shape.


def record_capture_usage(org_id: str | None, *, calls: int = 1,
                         cost_usd: float = 0.0,
                         tokens_in: int = 0, tokens_out: int = 0,
                         _selfhost_transport: bool = False) -> dict | None:
    """Record the MEASURED cost and TOKEN WORKLOAD of one capture extraction
    attempt.

    Window resolution RAISES on an unresolvable anchor (#3825) rather than
    keying the row to a calendar month. That raise is a SIGNAL, not a refusal
    (#3981): the caller absorbs it, the capture is served and the dropped
    increment is reported to the operator. A failure of the increment write
    itself stays non-fatal — logged at WARNING and dropped, not retried at any
    call site — and is REPRESENTED durably since #4779, on the sibling
    ``metering_unmetered_increments`` surface with
    ``drop_class="increment_write_unconfirmed"``. #3824 does NOT represent it:
    that counter rides the capture-cost MEASUREMENT row — a different surface,
    keyed to a capture session.
    Exemptions mirror ``record_ask_usage``: ``not org_id`` (stdio/None) or
    the selfhost-transport ContextVar (``_selfhost_transport``).

    Records a row even when ``cost_usd == 0.0`` — ``capture_calls`` is the
    denominator that keeps a genuinely-free capture distinguishable from a
    capture whose cost was never measured (#3359's silent-zero lesson).

    ``tokens_in``/``tokens_out`` are the extraction prompt/completion token
    counts the caller ALREADY measured (``hosted_api._capture_cost_props``
    reads them from ``meta["stats"]["llm"]``); they are carried verbatim onto
    the same row, never re-derived from cost (#5045). They are WORKLOAD, never
    price: nothing on the spend ceiling reads them.

    A NON-FINITE ``cost_usd`` is dropped to 0.0 (with a warning) before it can
    reach the ledger. This is the spend ceiling's own substrate: a ``nan`` on
    the row would poison the cohort ``SUM`` and make ``spent >= cap``
    permanently False — a silently disarmed ceiling (#3665 review, the
    ``math.isfinite`` trap ``cohort_cost.resolve_cohort_cost_cap`` guards too).
    """
    if not org_id or _selfhost_transport or _selfhost_transport_active():
        return None
    if not math.isfinite(cost_usd):
        _logger.warning(
            "capture metering dropped a non-finite cost (team=%s cost=%r) — "
            "recording 0.0 for the call rather than poisoning the cohort SUM",
            org_id, cost_usd,
        )
        cost_usd = 0.0
    period = _require_period(org_id, "capture metering increment")
    now_iso = datetime.now(timezone.utc).isoformat()  # noqa: UP017
    # #4779 review: represented AFTER the lock is released — see the same note
    # in ``record_ask_usage``.
    pending: list[BaseException] = []
    with _ask_meter_lock(org_id):
        result = _record_capture_usage_locked(org_id, period, now_iso,
                                              calls=calls, cost_usd=cost_usd,
                                              tokens_in=tokens_in,
                                              tokens_out=tokens_out,
                                              pending=pending)
    for failure in pending:
        record_unmetered_increment(
            "capture_ledger", org_id, DROP_CLASS_INCREMENT_WRITE_UNCONFIRMED,
            failure, calls)
    return result


def _record_capture_usage_locked(org_id: str, period: MeteringPeriod,
                                 now_iso: str, *,
                                 calls: int, cost_usd: float,
                                 tokens_in: int = 0,
                                 tokens_out: int = 0,
                                 pending: list[BaseException]) -> dict | None:
    """The serialized capture increment body (under the per-org lock).
    A failure is appended to ``pending`` and represented by the CALLER, after
    the lock is released (#4779 review)."""
    try:
        if _supabase_mode():
            from tortoise.supabase_control import (  # noqa: I001
                get_control_plane, metering_increment_capture_cost,
            )
            from uuid import uuid4

            from tortoise.credit_ledger import paid_allowance, paid_cap_armed

            cp = get_control_plane()
            included = paid_allowance(org_id) if paid_cap_armed() else None
            if included is not None:
                # One id per metering call (including a real re-extraction).
                # The receipt dedupes only a replay that reuses this same id:
                # `ControlPlane.rpc` posts once and never retries, and no call
                # site retries `record_capture_usage`, so nothing replays it
                # today — a durable retry must thread a stable id in here.
                cp.rpc("credit_meter_capture", {
                    "p_org": org_id, "p_period": period.start_iso,
                    "p_end": period.end_iso, "p_calls": calls,
                    "p_input": tokens_in, "p_output": tokens_out,
                    "p_cost": cost_usd, "p_included": included,
                    "p_attempt": str(uuid4()),
                    "p_month": (_allowance_month(period).start_iso
                                if period.end - period.start > timedelta(days=31) else None),
                })
            else:
                metering_increment_capture_cost(cp, org_id,
                                                period.start_iso, period.end_iso,
                                                calls=calls, tokens_in=tokens_in,
                                                tokens_out=tokens_out, cost_usd=cost_usd)
            return {"period": period.label,
                    "period_start": period.start_iso,
                    "period_end": period.end_iso,
                    "capture_calls": calls,
                    "capture_tokens_in": tokens_in,
                    "capture_tokens_out": tokens_out,
                    "capture_cost_usd": cost_usd}
        sdk = _reg_sdk()
        reg = sdk._get_registry()
        reg.query(
            "MERGE (m:MeteringRecord {org_id: $tid, period_start: $pstart}) "
            "SET m.period = $label, m.period_end = $pend, "
            "    m.capture_calls = coalesce(m.capture_calls, 0) + $calls, "
            "    m.capture_tokens_in = coalesce(m.capture_tokens_in, 0) + $tin, "
            "    m.capture_tokens_out = coalesce(m.capture_tokens_out, 0) + $tout, "
            "    m.capture_cost_usd = coalesce(m.capture_cost_usd, 0) + $cost, "
            "    m.updated_at = $now",
            params={"tid": org_id, "pstart": period.start_iso,
                    "pend": period.end_iso, "label": period.label,
                    "calls": calls, "tin": tokens_in, "tout": tokens_out,
                    "cost": cost_usd, "now": now_iso},
        )
        return {"period": period.label,
                "period_start": period.start_iso,
                "period_end": period.end_iso,
                "capture_calls": calls,
                "capture_tokens_in": tokens_in,
                "capture_tokens_out": tokens_out,
                "capture_cost_usd": cost_usd}
    except Exception as e:
        _logger.warning(
            "capture metering increment failed (non-fatal): team=%s "
            "period=%s error=%s", org_id, period.label, e,
        )
        # #4779 leg 2: the window IS known here (it is the WRITE that did not
        # confirm), so this is a distinct ``drop_class``. Handed to the caller,
        # which represents it AFTER the per-org lock is released (never raises).
        pending.append(e)
        return None


def get_cohort_spend_usd(org_ids: list[str],
                         period: MeteringPeriod) -> float:
    """Measured LLM spend for a COHORT over ONE metering window (#3665/#3825).

    The cohort is a set of org ids (``cohort_cost.cohort_org_ids`` — there is
    no cohort column; the only FK-enforced key to spend is
    ``organizations.id``). Spend is the durable ledger's cost columns for
    those orgs, over the supplied window: ``SUM(ask_cost_usd +
    capture_cost_usd)``.

    ``period`` is REQUIRED (#3825). It used to default to a calendar month,
    which made "the cohort's spend this period" depend on a bucket no caller
    had chosen — the exact ambiguity the ledger could not express. The caller
    (``cohort_cost.enforce_cohort_cost_cap``) resolves it from the org being
    gated, so the window is the SUBSCRIPTION'S billing period (D10) — never a
    month.

    The window is applied as an OVERLAP test (``period_start < end AND
    period_end > start``), so a cohort row straddling an edge is counted. The
    alternative — rows whose ``period_start`` falls inside the window —
    UNDER-reads every org whose period began earlier, and on a spend CEILING
    an under-read is fail-OPEN. An over-read can only fire the cap EARLIER.

    Both cost columns are MEASURED metres, never billing estimates: the ask
    lane's serving-lane rates and the capture lane's provider-authoritative
    charge. A cohort with no ledger row reads as ``0.0`` (the MERGE only
    creates the row on the first write).

    FAIL-CLOSED, deliberately unlike ``get_ask_usage``: this READER drives a
    spend ceiling, so a query failure RAISES rather than degrading to a zero
    view. Degrading here would read as "the cohort has spent nothing" — a
    fail-open the cap could never recover from (#686's discipline; the
    caller maps the raise to a 500, never a silent pass).
    """
    ids = [str(i) for i in (org_ids or []) if i]
    if not ids:
        return 0.0
    if _supabase_mode():
        from tortoise.supabase_control import (  # noqa: I001
            get_control_plane, metering_cohort_spend,
        )
        try:
            return metering_cohort_spend(get_control_plane(), ids,
                                         period.start_iso, period.end_iso)
        except QuotaCheckError:
            raise
        except Exception as e:
            # #686's fail-closed quota contract: a counting failure is a
            # QuotaCheckError (→ 500 carrying the quota classification),
            # never an unclassified 500 and never a silent pass. The
            # control-plane read raises RuntimeError; classifying it here is
            # what makes the gate's own ``except QuotaCheckError`` clause (and
            # MCP's ERR_QUOTA_SERVER) actually fire. code-review cycle 1, P2.
            # ⛔ And the cause is LOGGED, never rendered (#15647): this is the
            # refusal the cohort door raises one call after the resolver arm
            # `cohort_cost.cohort_org_ids` was curated, and it reaches the
            # tenant verbatim through `hosted_api`'s
            # `detail=f"Quota check failed: {error}"` and MCP's `_safe`. An
            # interpolated control-plane fault shipped the RPC name and the
            # upstream host/port to the customer (measured).
            _logger.error(
                "cohort spend read failed (fail-closed): orgs=%s window=[%s, "
                "%s) error=%r", len(ids), period.start_iso, period.end_iso, e,
                exc_info=True)
            # ⛔ NO COHORT SIZE AND NO WINDOW IN THIS BODY (review round 5, P2):
            # the count is `len(ids)` over EVERY org in the cohort, and
            # `enforce_cohort_cost_cap` returns early unless the caller IS in
            # it — so "for N org(s)" would tell one tenant how many OTHER
            # tenants share its cohort. That is the same rule
            # `cohort_cost.enforce_cohort_cost_cap` states for the 402 one call
            # above (*"The client-visible message carries NO cohort-wide
            # figure"*): the figures go to the operator line below and to the
            # internal sinks, never to the tenant body.
            raise QuotaCheckError(
                "the cohort spend could not be read for this billing period - "
                "refusing rather than reading an unmeasured cohort as having "
                "spent nothing"
            ) from e
    sdk = _reg_sdk()
    rows = sdk._get_registry().query(
        "MATCH (m:MeteringRecord) "
        "WHERE m.org_id IN $ids "
        "  AND m.period_start < $pend AND m.period_end > $pstart "
        "RETURN sum(coalesce(m.ask_cost_usd, 0.0) "
        "         + coalesce(m.capture_cost_usd, 0.0))",
        params={"ids": ids, "pstart": period.start_iso,
                "pend": period.end_iso},
    ).result_set
    return float(rows[0][0] or 0.0) if rows else 0.0


# ── Usage query ─────────────────────────────────────────────────────────────

def get_current_usage(org_id: str) -> dict:
    """Return write-op usage for *org_id* in its current metering window.

    Returns:
        ``{write_ops_used: int, write_ops_limit: int, period: str,
           period_start: str | None, period_end: str | None,
           overage_eligible: bool, overage_cost_usd: float | None}``

    ``period`` stays the DERIVED ``"YYYY-MM"`` label so the ``/v1/team``
    contract is unchanged (#3825); ``period_start``/``period_end`` expose the
    window the figure was actually read from.

    ``overage_cost_usd`` is the cost of ops BEYOND the included allowance
    (rounded up to the nearest 10k block, $5/block). None if under allowance
    or not eligible.

    DEGRADES, never raises (#923). An unresolvable WINDOW has no row to read,
    so it renders the zero view — with a placeholder label, never a month KEY.

    NOTE (#3825): this view follows the org's metering window, so for a
    subscription org it is its BILLING period, while ``pricing.json`` prices
    write-op overage per month (``included_write_ops_per_month``). Reconciling
    a non-monthly meter window against a monthly price is a separate open item,
    out of this change's scope.
    """
    try:
        period: MeteringPeriod | None = _current_period(org_id)
    except Exception as e:
        _logger.warning(
            "metering window unresolvable (usage view degrades to zeros): "
            "team=%s error=%s", org_id, e,
        )
        period = None

    def _view(ops_used: int, ops_limit: int, eligible: bool,
              overage_cost: float | None) -> dict:
        return {
            "write_ops_used": ops_used,
            "write_ops_limit": ops_limit,
            "period": period.label if period else _display_period_label(),
            "period_start": period.start_iso if period else None,
            "period_end": period.end_iso if period else None,
            "overage_eligible": eligible,
            "overage_cost_usd": overage_cost,
        }

    if period is None:
        return _view(0, _ops_allowance("free"), False, None)

    ops_used = 0
    if _supabase_mode():
        from tortoise.supabase_control import (  # noqa: I001
            get_control_plane, metering_get, org_tier,
        )
        try:
            cp = get_control_plane()
            ops_used = metering_get(cp, org_id, period.start_iso)
            tier = org_tier(cp, org_id) or "free"
            ops_limit = _ops_allowance(tier)
            eligible = _overage_eligible(tier)
            overage_cost = None
            if eligible and ops_used > ops_limit:
                from tortoise.pricing import overage_price_per_10k
                overage_units = (ops_used - ops_limit + 9999) // 10000
                overage_cost = overage_units * overage_price_per_10k()
            return _view(ops_used, ops_limit, eligible, overage_cost)
        except Exception as e:
            # Metering is best-effort by contract — a control-plane blip must
            # never 500 the /v1/team hot path (#923). Degrade to the
            # free-tier zero-usage view, mirroring the registry path below.
            _logger.warning(
                "metering usage query failed: team=%s period=%s error=%s",
                org_id, period.label, e,
            )
            return _view(0, _ops_allowance("free"), False, None)
    try:
        sdk = _reg_sdk()
        reg = sdk._get_registry()
        rows = reg.query(
            "MATCH (m:MeteringRecord {org_id: $tid, period_start: $pstart}) "
            "RETURN m.write_ops",
            params={"tid": org_id, "pstart": period.start_iso},
        ).result_set
        if rows and rows[0][0] is not None:
            ops_used = int(rows[0][0])
    except Exception as e:
        _logger.warning(
            "metering usage query failed: team=%s period=%s error=%s",
            org_id, period.label, e,
        )

    # Determine tier from the Org node for allowance
    try:
        sdk2 = _reg_sdk()
        reg2 = sdk2._get_registry()
        trows = reg2.query(
            "MATCH (t:Team {id: $tid}) RETURN t.tier",
            params={"tid": org_id},
        ).result_set
        tier = trows[0][0] if trows else "free"
    except Exception:
        tier = "free"

    ops_limit = _ops_allowance(tier)
    eligible = _overage_eligible(tier)

    overage_cost = None
    if eligible and ops_used > ops_limit:
        from tortoise.pricing import overage_price_per_10k
        overage_units = (ops_used - ops_limit + 9999) // 10000
        overage_cost = overage_units * overage_price_per_10k()

    return _view(ops_used, ops_limit, eligible, overage_cost)


# ── Storage overage: the TWO purchasable dimensions, per account (#11758) ────
#
# WHY THIS IS NOT THE WRITE-OP PATH. The write-op overage above hardcodes its
# unit and a 10_000 BLOCK rounding step:
#
#     overage_units = (ops_used - ops_limit + 9999) // 10000
#
# That is correct for a pre-paid block of write operations and WRONG for bytes:
# a tenant who exceeds a 1 GB record allowance by 10 MB owes for 10 MB, not for
# the next whole block. #11758 adds two dimensions whose rate, unit and
# allowance key ALL live in ``product/pricing.json`` — so nothing here is
# hardcoded, and the write-op path is left EXACTLY as it is (re-pricing
# production write-op billing is not this change; #5313 carries it).
#
# ⛔ WHAT THIS IS NOT. This is ARITHMETIC, not enforcement. Nothing here prices,
# caps, throttles or refuses. The refusal half ("free/anon refuse at the
# included amount") is ``tortoise/allowance_gate.py``, and since ``#13084`` the
# two storage dimensions are in DIFFERENT states there: ``postgres_storage`` is
# still BLOCKED (no per-org byte meter exists), while ``graph_storage`` is ARMED
# at the tier's hot window and hard-refuses a WRITE at 1.5x it — on an ESTIMATE,
# which is why that refusal is the one-directional test rather than a number
# from this file. What IS available, and is pinned by test, is the
# billing SEMANTICS the artifact and ``#4815`` already state: a tier that is not
# overage-eligible cannot be billed for overage, and every paid tier can.


def _bytes_per_unit(unit: str) -> int:
    """How many BYTES one unit of a storage dimension is, from its DECLARED unit.

    Only the two units the artifact declares are accepted. This is deliberately
    not a permissive parser: a dimension whose unit the arithmetic does not
    understand must fail loudly rather than be multiplied by a guess — a silent
    MiB/decimal mix is the error class
    ``docs/architecture/STORAGE-ARCHITECTURE.md`` records as a measured 3.59x.
    """
    from tortoise.pricing import BYTES_PER_GB

    if unit == "bytes":
        return 1
    if unit == "MB":
        # DECIMAL MB: it is BYTES_PER_GB / 1000, derived rather than restated so
        # the artifact's own ``gb_definition`` (1 GB = 1,000 MB) is the only
        # place the ratio is written down.
        return BYTES_PER_GB // 1000
    raise ValueError(
        f"storage dimension unit {unit!r} is not one this arithmetic knows "
        f"('bytes' or 'MB') — refusing to convert it rather than assuming")


def storage_overage_cost_usd(tier: str, dimension: str, used, *,
                             included=None) -> dict:
    """Overage for ONE storage dimension, priced from the artifact (#11758).

    The customer buys DATA STORED and DATA HELD HOT, **per account**, with no
    per-graph and no per-node component (#11758 comment 6807826749; the owner's
    correction in 6805077325). So ``used`` is an ACCOUNT TOTAL: a second graph
    does not double the allowance and does not add a second line.

    ⛔ HOW the account total is obtained DIFFERS by dimension, and only one of
    them can be summed today: ``graph_storage`` is metered per graph, so summing
    an account's graphs IS the account total; ``postgres_storage``'s per-org
    figure exists but is not a gauge this function may take from (see the
    ``used`` note below). "Sum your graphs" is therefore correct for exactly one
    of the two.

    Args:
        tier: the org's tier. Decides whether overage is PURCHASABLE at all
            (``#4815``: every paid tier is metered; free/anon are not).
        dimension: a declared storage dimension name — ``postgres_storage``
            (unit ``bytes``) or ``graph_storage`` (unit ``MB``). Taken from the
            ONE declared registry, not a second spelling: an undeclared name
            raises ``KeyError``.
        used: the account total in the dimension's OWN unit.
            ⛔ ``postgres_storage`` HAS NO PER-ORG GAUGE THIS FUNCTION MAY USE,
            and this is a trap for a caller, not a docstring nicety. The per-org
            BYTE attribution DOES exist — ``postgres_bytes``,
            ``PerOrgPostgresBytes.for_org`` (#12762), which measures the rows an
            org wrote — and ``cost_dimensions`` records that as ``MEASURED``,
            carrying an ``OVERRIDES:`` of the older #4492 position ("no per-org
            figure exists … Per-org BYTES would be an ALLOCATION, not a
            measurement") that this paragraph used to quote as current. What is
            missing is a figure that is BOTH per-org and affordable here: the
            audit is a whole-table aggregation per call (with a per-row TOAST
            lookup), and the ledger reader is the window addend, not the org's
            stored footprint. ⛔ THAT AFFORDABILITY GAP IS NOW CLOSED (#9559):
            ``get_postgres_residency`` reads the per-org snapshot the audit
            writes offline (one row by primary key), and the gate's meter is
            wired to it. Read the gate's ``RELEASE_CONDITIONS`` for the LIVE
            state rather than this paragraph's history. And the only
            database-grain reader,
            ``measure_postgres_storage()``, returns the WHOLE database — passing
            that as ``used`` would bill every tenant for the shared database's
            bytes, the over-charge the allowance gate records as one reason for
            blocking this dimension. So this function can price
            ``postgres_storage`` only once a per-org gauge exists; until then it
            is callable with a figure the caller has some OTHER way to
            establish, never with the database total. ``graph_storage`` has no
            such problem: the graph meter is genuinely per-graph, and summing an
            account's graphs IS the account total.
        included: the tier's allowance in the same unit. Defaults to
            ``pricing.storage_limits(tier)[allowance_key]``. ``None`` means
            UNCONFIGURED, which the allowance gate reads as unlimited — so no
            overage is computed and the result says so rather than reporting a
            fabricated 0 as if it were a measurement.

    Returns ``{dimension, unit, tier, used, included, allowance_configured,
    overage_quantity, overage_gb, rate_usd_per_gb_month, overage_cost_usd,
    overage_purchasable}``.

    ⛔ ``overage_purchasable`` is a BILLING SEMANTIC, not an enforcement result:
    it says whether this tier may be billed for overage at all. Whether a write
    is REFUSED at the allowance is the allowance gate's answer — ARMED for
    ``graph_storage`` since ``#13084``, still BLOCKED for ``postgres_storage``.

    RAISES (never degrades to a zero) for an unusable input: a non-finite or
    negative ``used``/``included``, or an undeclared dimension/unit. Coercing a
    NaN or a non-numeric reading to ``0.0`` would present an unmeasurable figure
    as a measured zero — the false-zero the storage gauge writer already refuses
    (see ``record_graph_storage_reading``).

    No block rounding: a byte is billed pro-rata, not in 10_000-unit steps.
    The returned cost is UNROUNDED; cents are the invoice layer's business.
    """
    from tortoise.pricing import (
        BYTES_PER_GB,
        storage_dimensions,
        storage_limits,
        storage_overage_rate,
    )

    dims = storage_dimensions()
    if dimension not in dims:
        raise KeyError(
            f"{dimension!r} is not a declared storage dimension "
            f"(declared: {sorted(dims)})")
    declared = dims[dimension]
    unit = str(declared["unit"])
    allowance_key = str(declared["allowance_key"])
    bytes_per_unit = _bytes_per_unit(unit)

    def _number(value, field: str) -> float:
        try:
            num = float(value)
        except (TypeError, ValueError, OverflowError):
            raise ValueError(
                f"storage overage: {field}={value!r} is not a number "
                f"(tier={tier!r} dimension={dimension!r})") from None
        if not math.isfinite(num) or num < 0:
            raise ValueError(
                f"storage overage: {field}={value!r} must be finite and >= 0 "
                f"(tier={tier!r} dimension={dimension!r})")
        return num

    used_n = _number(used, "used")
    if included is None:
        included = storage_limits(tier).get(allowance_key)
    allowance_configured = included is not None
    overage_quantity = 0.0
    included_n = None
    if allowance_configured:
        included_n = _number(included, "included")
        overage_quantity = max(0.0, used_n - included_n)

    purchasable = _overage_eligible(tier)
    rate = storage_overage_rate(dimension)
    overage_gb = overage_quantity * bytes_per_unit / BYTES_PER_GB
    # A tier that cannot be billed for overage costs 0 — explicitly, and with
    # ``overage_purchasable`` False so the caller can tell "nothing owed" from
    # "this tier may not be charged" (the free-refuses / paid-bills split).
    cost = overage_gb * rate if purchasable else 0.0
    return {
        "dimension": dimension,
        "unit": unit,
        "tier": tier,
        "used": used_n,
        "included": included_n,
        "allowance_configured": allowance_configured,
        "overage_quantity": overage_quantity,
        "overage_gb": overage_gb,
        "rate_usd_per_gb_month": rate,
        "overage_cost_usd": cost,
        "overage_purchasable": purchasable,
    }


def measure_write_ops(org_id: str) -> int:
    """FAIL-CLOSED read of one org's write-ops for its CURRENT metering window.

    #4493: deliberately unlike :func:`get_current_usage`, which DEGRADES an
    unreadable window or a failed read to a **zero view** (#923). A cost
    ALLOCATION must never read "the read failed" as "this org consumed
    nothing": that silently redistributes the org's share of a fixed cost to
    every other org, and the redistribution is invisible. So every failure path
    here RAISES and the caller reports the line ``unavailable``.

    The distinction this function exists to preserve:

    * **no row for the window** — a genuine, MEASURED zero (the org simply
      wrote nothing this period) → returns ``0``;
    * **a row whose ``write_ops`` is unset** — also a MEASURED zero, and NOT a
      read failure. A ``MeteringRecord`` says nothing about *which* lane wrote
      it: in the registry lane the ask, embed and graph-storage writers MERGE
      their own row and set only their own columns, so an org whose FIRST event
      in the window was an ask/embed call carries a row with no ``write_ops``
      property at all. Reading that as a failure would freeze the whole
      allocation snapshot on the most ordinary multi-lane org;
    * **the window or the read failed** — unreadable → raises, never ``0``.

    ``get_current_usage`` cannot express that distinction: its read-failure
    path logs and falls through with ``ops_used = 0`` while ``period`` is a
    perfectly valid window, so ``period_start is None`` does NOT identify it.

    Returns a non-negative int. Raises whatever the underlying seam raised
    (plus ``ValueError`` for a negative count, which is corruption, not a
    measurement).
    """
    period = _current_period(org_id)  # raises on an unusable anchor/window
    if _supabase_mode():
        from tortoise.supabase_control import get_control_plane, metering_get
        ops_used = metering_get(get_control_plane(), org_id, period.start_iso)
    else:
        rows = _reg_sdk()._get_registry().query(
            "MATCH (m:MeteringRecord {org_id: $tid, period_start: $pstart}) "
            "RETURN m.write_ops",
            params={"tid": org_id, "pstart": period.start_iso},
        ).result_set
        ops_used = int(rows[0][0]) if rows and rows[0][0] is not None else 0
    if int(ops_used) < 0:
        raise ValueError(
            f"negative write_ops for org={org_id} period={period.label}: {ops_used}")
    return int(ops_used)


# ── Graph storage lane: per-org GRAPH.MEMORY USAGE gauge (#5331) ─────────────
#
# WHY. The owner ruling (2026-09-26) is that storage is counted in MB/GB, not
# nodes. The graph MB figure comes from ``GRAPH.MEMORY USAGE``
# (``tortoise/graph_storage.py``), which is a SAMPLING ESTIMATE that excludes
# per-graph/Redis-key overhead AND the HNSW vector index (measured #5331: the
# index is the largest resident component of a vector-bearing graph, and it is
# in neither the total nor the index share). This lane puts the reading on the
# SAME durable per-(org, period) ledger the ask/capture lanes use, so the
# figure needs no new store and no new read path — but the CAVEAT does NOT
# travel with it: only the numeric columns are persisted, so a ledger reader
# must read the caveats in ``tortoise/graph_storage.py`` before treating this
# figure as a cap.
#
# A GAUGE, NOT AN INCREMENT. The other lanes are cumulative workload; graph
# storage is a current-state measurement. This lane OVERWRITES its columns (the
# latest reading in the window wins) instead of summing them — adding two
# readings of the same graph would double-count the same bytes. The point
# estimate, the observed range and the SAMPLES/repeats used are stored together
# so the reading's own precision travels with it.
#
# NOT A BILLING CHANGE (#5331 is measurement only): nothing here prices, caps,
# throttles or refuses, and ``get_cohort_spend_usd`` reads only ``ask_cost_usd``
# + ``capture_cost_usd``, so the spend ceiling cannot see these columns by
# construction.


def _finite_or(value, default: float) -> float:
    """Coerce to a finite float, else *default* — one NaN guard per float.

    Catches ``OverflowError`` as well as ``(TypeError, ValueError)``: a helper
    whose whole job is to answer "is this finite" must not raise before it can
    answer, and ``float(10**400)`` raises ``OverflowError: int too large to
    convert to float`` rather than returning a non-finite value.
    """
    try:
        v = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return v if math.isfinite(v) else default


def _is_finite(value) -> bool:
    """True only for a value that coerces to a finite float.

    ``OverflowError`` is caught for the same reason as in ``_finite_or``: an
    un-coercible magnitude is not finite, and must answer ``False`` rather than
    propagate a raise out of the fail-soft ledger write.
    """
    try:
        return math.isfinite(float(value))
    except (TypeError, ValueError, OverflowError):
        return False


def record_graph_storage_reading(org_id: str | None, *, total_mb: float,
                                 indices_mb: float | None = None,
                                 samples: int | None = None,
                                 repeats: int = 1,
                                 min_mb: float | None = None,
                                 max_mb: float | None = None,
                                 spread_mb: float = 0.0,
                                 measured_at: str | None = None,
                                 _selfhost_transport: bool = False
                                 ) -> dict | None:
    """SET the org's graph-storage GAUGE for the current window (#5331).

    A gauge, not an increment: the latest reading in the window wins (see the
    lane note above). Window resolution RAISES on an unresolvable anchor
    (#3825); that raise is a SIGNAL, not a refusal (#3981) — the caller
    (``graph_storage.record_graph_storage``) absorbs it and the request is
    served. A failure of the write RPC itself stays non-fatal (WARNING,
    dropped) — the shared #3824 residual.

    NON-FINITE ``total_mb`` DROPS the write (returns None) rather than
    coercing it: this is a GAUGE, and overwriting a real reading with a
    fabricated ``0.0`` is the false-zero the meter's contract forbids. A
    non-integer ``samples``/``repeats`` is dropped the same way (the stored
    figure would misstate its own precision). Non-finite min/max/indices are
    coerced to a safe value — they are context for a finite total, never the
    headline figure.

    Exemptions mirror ``record_ask_usage``: no org, or the selfhost transport.

    ⚠️ ``samples``/``repeats`` default here to the meter's own defaults, but a
    real caller always passes the reading's values — a stored 0 would claim a
    precision the reading did not have. The defaults exist only so the writer
    is callable in isolation.
    """
    if not org_id or _selfhost_transport or _selfhost_transport_active():
        return None
    if not _is_finite(total_mb):
        # A non-finite total is NOT a zero-byte graph — it is an unusable
        # measurement. DROP the write rather than coerce it to 0.0: a gauge
        # OVERWRITE of 0.0 would clobber a real prior reading with a fabricated
        # zero (the honesty contract ``graph_storage.record_graph_storage``
        # states — a failed measurement must not appear on the ledger).
        _logger.warning(
            "graph storage metering dropped a non-finite total_mb "
            "(team=%s total_mb=%r) — keeping the last good reading rather "
            "than writing a fabricated 0.0", org_id, total_mb)
        return None
    total = float(total_mb)
    # ⛔ DELEGATE to the meter's own validators, so the two paths CANNOT drift.
    # A round-6 review found this boundary still flooring a finite non-integer
    # (``int(5.9) == 5``) and applying NO bounds (a stored ``samples=0``, a huge
    # unclamped count) — the identical defect the same PR had just fixed in
    # ``graph_storage._resolve_samples/_resolve_repeats``, and exactly the
    # source/ledger asymmetry its own commit set out to close. Re-implementing
    # the rule here is what let them diverge, so this calls the ONE
    # implementation: it rejects a non-finite or fractional count, rejects a
    # non-integer, and clamps to [1, MAX] with a warning.
    from tortoise.graph_storage import (
        REPEATS_MAX,
        SAMPLES_DEFAULT,
        SAMPLES_MAX,
        _resolve_repeats,
        _resolve_samples,
    )
    if samples is None:
        samples = SAMPLES_DEFAULT
    try:
        # Distinct messages per parameter, because the two have different
        # documented ranges (SAMPLES is the engine's knob with an engine max;
        # repeats is this module's own bound).
        samples = _resolve_samples(samples)
    except ValueError as e:
        _logger.warning(
            "graph storage metering dropped an unusable samples (team=%s "
            "samples=%r) — not writing a figure that misstates its own "
            "precision: %s", org_id, samples, e)
        return None
    try:
        repeats = _resolve_repeats(repeats)
    except ValueError as e:
        _logger.warning(
            "graph storage metering dropped an unusable repeats (team=%s "
            "repeats=%r) — not writing a figure that misstates its own "
            "precision: %s", org_id, repeats, e)
        return None
    assert 1 <= samples <= SAMPLES_MAX and 1 <= repeats <= REPEATS_MAX
    # Repair the RELATIONAL invariants at the boundary, mirroring the source:
    # the migration defines ``graph_storage_spread_mb`` as "max_mb - min_mb — the
    # OBSERVED spread" and the reader relies on ``min <= total <= max``, so a
    # caller passing a contradictory trio must not have it persisted verbatim.
    # Measured before this: ``min=9, total=5, max=1`` was written as-is.
    safe_min = _finite_or(min_mb, total) if min_mb is not None else total
    safe_max = _finite_or(max_mb, total) if max_mb is not None else total
    safe_min, safe_max = min(safe_min, total), max(safe_max, total)
    # ``spread`` is COMPUTED, not trusted: a caller-supplied spread that does not
    # equal ``max - min`` would contradict the row it is stored beside. The
    # parameter is still READ, as a cross-check, so a disagreeing caller is told
    # rather than silently overridden.
    safe_spread = safe_max - safe_min
    if not math.isfinite(safe_spread):
        # ⛔ The DERIVED spread needs its own guard — the per-input finiteness
        # checks do NOT provide it, because subtracting two individually finite
        # extremes can overflow to inf (min=-1e308, max=1e308). Measured before
        # this: the Supabase lane STORED ``spread_mb = inf`` and a strict encoder
        # then rejected the row, while the embedded lane dropped the write — the
        # two substrates disagreed on the same input. This is the identical
        # defect the meter guards at the source (``measure_graph_storage`` fails
        # the reading rather than publish an infinite spread), so the boundary
        # DROPS the write, exactly as it already does for a non-finite total:
        # keeping the last good reading beats persisting an unusable one.
        _logger.warning(
            "graph storage metering dropped a non-finite DERIVED spread "
            "(team=%s min=%r max=%r total=%r) — not writing an inf spread",
            org_id, safe_min, safe_max, total)
        return None
    if spread_mb is not None and _is_finite(spread_mb):
        supplied = float(spread_mb)
        if abs(supplied - safe_spread) > 1e-9:
            _logger.warning(
                "graph storage metering: supplied spread %r disagrees with "
                "max-min (%r) for team=%s — storing the DERIVED value, so the "
                "row cannot contradict itself", supplied, safe_spread, org_id)
    # A non-finite index share is ABSENT, not zero (review finding):
    # ``graph_storage_indices_mb`` is nullable precisely so "the engine did not
    # report an index share" stays distinguishable from "reported as 0" — the
    # distinction this meter exists to keep. Defaulting a NaN to 0.0 would write
    # a fabricated clean figure, which is the one thing a measurement must not do.
    # A share LARGER than the total is dropped for the same reason: it is not a
    # usable part-of-whole, and the source drops it too.
    safe_indices = None
    if indices_mb is not None and _is_finite(indices_mb):
        candidate = float(indices_mb)
        if candidate <= total:
            safe_indices = candidate
    period = _require_period(org_id, "graph storage metering")
    now_iso = datetime.now(timezone.utc).isoformat()  # noqa: UP017
    with _ask_meter_lock(org_id):
        return _record_graph_storage_reading_locked(
            org_id, period, now_iso,
            total=total,
            indices=safe_indices,
            samples=samples,
            repeats=repeats,
            min_mb=safe_min,
            max_mb=safe_max,
            spread=safe_spread,
            measured_at=measured_at,
        )


def _record_graph_storage_reading_locked(org_id: str, period: MeteringPeriod,
                                         now_iso: str, *, total: float,
                                         indices: float | None, samples: int,
                                         repeats: int, min_mb: float,
                                         max_mb: float, spread: float,
                                         measured_at: str | None
                                         ) -> dict | None:
    """The serialized graph-storage gauge write."""
    try:
        if _supabase_mode():
            from tortoise.supabase_control import (  # noqa: I001
                get_control_plane, metering_set_graph_storage,
            )
            metering_set_graph_storage(
                get_control_plane(), org_id, period.start_iso, period.end_iso,
                total_mb=total, indices_mb=indices, samples=samples,
                repeats=repeats, min_mb=min_mb, max_mb=max_mb,
                spread_mb=spread, measured_at=measured_at)
            reset_graph_storage_reading_cache(org_id)
            return _graph_storage_row(period, total, indices, samples, repeats,
                                      min_mb, max_mb, spread, measured_at)
        sdk = _reg_sdk()
        reg = sdk._get_registry()
        reg.query(
            "MERGE (m:MeteringRecord {org_id: $tid, period_start: $pstart}) "
            "SET m.period = $label, m.period_end = $pend, "
            "    m.graph_storage_mb = $total, "
            "    m.graph_storage_indices_mb = $indices, "
            "    m.graph_storage_samples = $samples, "
            "    m.graph_storage_repeats = $repeats, "
            "    m.graph_storage_min_mb = $min_mb, "
            "    m.graph_storage_max_mb = $max_mb, "
            "    m.graph_storage_spread_mb = $spread, "
            "    m.graph_storage_measured_at = $measured, "
            "    m.updated_at = $now",
            params={"tid": org_id, "pstart": period.start_iso,
                    "pend": period.end_iso, "label": period.label,
                    "total": total, "indices": indices, "samples": samples,
                    "repeats": repeats, "min_mb": min_mb, "max_mb": max_mb,
                    "spread": spread, "measured": measured_at,
                    "now": now_iso},
        )
        reset_graph_storage_reading_cache(org_id)
        return _graph_storage_row(period, total, indices, samples, repeats,
                                  min_mb, max_mb, spread, measured_at)
    except Exception as e:
        _logger.warning(
            "graph storage metering write failed (non-fatal): team=%s "
            "period=%s error=%s", org_id, period.label, e,
        )
        return None


def _graph_storage_row(period: MeteringPeriod, total: float,
                       indices: float | None, samples: int, repeats: int,
                       min_mb: float, max_mb: float, spread: float,
                       measured_at: str | None) -> dict:
    """The writer's return shape — the same keys the reader returns."""
    return {
        "period": period.label,
        "period_start": period.start_iso,
        "period_end": period.end_iso,
        "graph_storage_mb": total,
        "graph_storage_indices_mb": indices,
        "graph_storage_samples": samples,
        "graph_storage_repeats": repeats,
        "graph_storage_min_mb": min_mb,
        "graph_storage_max_mb": max_mb,
        "graph_storage_spread_mb": spread,
        "graph_storage_measured_at": measured_at,
    }


def _graph_storage_state(view: dict) -> dict:
    """Derive ``measured``/``unmeasured_reason`` from the gauge's own payload.

    ⛔ NOT FROM ROW PRESENCE (#13102, measured): the ``:MeteringRecord`` row is
    SHARED by every meter, and ``record_write_ops`` MERGEs it — so the very first
    ``POST /v1/points`` of a freshly-bumped tenant CREATES the row carrying no
    graph-storage figure at all. Keying on "a row exists" therefore turned the
    second request of that tenant into a refusal (a row was found, with no
    timestamp). The discriminator is the gauge's OWN payload, which is what
    ``backup_sweep`` already documents as *"the one signal that distinguishes a
    real reading from a gap (``graph_storage_measured_at is None``, ``samples ==
    0``)"*:

    * an age ⇒ ``measured`` (a zero-byte graph MEASURED is a real reading, so the
      number must not be the test);
    * no age but ``samples > 0`` ⇒ ``"unreported"`` — a gauge write happened and
      left a figure that cannot be aged, which is a FAULT;
    * neither ⇒ ``"absent"`` — nothing has measured this gauge, so treat it as
      the absent row it effectively is (the sibling meter's row is not storage).
    """
    if view.get("graph_storage_measured_at"):
        view["measured"] = True
        view["unmeasured_reason"] = None
    elif view.get("graph_storage_samples"):
        view["measured"] = False
        view["unmeasured_reason"] = "unreported"
    else:
        view["measured"] = False
        view.setdefault("unmeasured_reason", "absent")
    return view


#: #13105 — process-local TTL (seconds) for ``get_graph_storage_reading``.
#: The durable graph-storage gauge is written by a periodic sweep (24 h
#: staleness bound), so re-reading it from Supabase / registry on every gated
#: write adds 1-2 network round trips per write for a figure that changes at
#: most once per sweep. 60 s matches ``graph_storage.LIVE_STORAGE_CACHE_TTL_S``
#: and is invalidated immediately by :func:`record_graph_storage_reading`.
#: Fault readings (``read_error``, ``period_error``, ``unreported``) are NEVER
#: cached, so recovery is immediate on the next call.
GRAPH_STORAGE_READING_CACHE_TTL_S = 60.0
_GRAPH_STORAGE_CACHE_CAPACITY = 4096
_GRAPH_STORAGE_CACHE_LOCK = _threading.Lock()
_GRAPH_STORAGE_CACHE: dict[tuple[str, str, object], tuple[float, dict]] = {}


def reset_graph_storage_reading_cache(org_id: str | None = None) -> None:
    """Clear the process-local ``get_graph_storage_reading`` TTL memo (#13105)."""
    with _GRAPH_STORAGE_CACHE_LOCK:
        if org_id is None:
            _GRAPH_STORAGE_CACHE.clear()
            return
        for key in [k for k in _GRAPH_STORAGE_CACHE if k[0] == org_id]:
            _GRAPH_STORAGE_CACHE.pop(key, None)


def _graph_storage_cache_key(org_id: str) -> tuple[str, str, object] | None:
    """Scope the cache entry to ``(org_id, active backend)`` so tests never bleed."""
    try:
        if _supabase_mode():
            from tortoise.supabase_control import get_control_plane

            return (org_id, "supabase", id(get_control_plane()))
        return (
            org_id,
            "registry",
            os.environ.get("TORTOISE_DB_URI")
            or os.environ.get("TORTOISE_DB_PATH")
            or "/data/tortoise.db",
        )
    except Exception:
        return None


def _graph_storage_cache_get(
    cache_key: tuple[str, str, object] | None,
) -> dict | None:
    if cache_key is None or GRAPH_STORAGE_READING_CACHE_TTL_S <= 0:
        return None
    now = time.monotonic()
    with _GRAPH_STORAGE_CACHE_LOCK:
        entry = _GRAPH_STORAGE_CACHE.get(cache_key)
        if entry is None:
            return None
        cached_at, view = entry
        if now - cached_at >= GRAPH_STORAGE_READING_CACHE_TTL_S:
            _GRAPH_STORAGE_CACHE.pop(cache_key, None)
            return None
        end_iso = view.get("period_end")
        if end_iso:
            parsed_end = _anchor_instant(end_iso)
            if parsed_end is not None and datetime.now(UTC) >= parsed_end:
                _GRAPH_STORAGE_CACHE.pop(cache_key, None)
                return None
        return dict(view)


def _graph_storage_cache_put(
    cache_key: tuple[str, str, object] | None,
    view: dict,
) -> None:
    if cache_key is None or GRAPH_STORAGE_READING_CACHE_TTL_S <= 0:
        return
    # Never cache faults (`read_error`, `period_error`, `unreported`), so a
    # transient store error or freshly fixed gauge recovers immediately.
    if view.get("unmeasured_reason") not in (None, "absent"):
        return
    now = time.monotonic()
    with _GRAPH_STORAGE_CACHE_LOCK:
        if len(_GRAPH_STORAGE_CACHE) >= _GRAPH_STORAGE_CACHE_CAPACITY:
            for stale_key in [
                k for k, (ts, _) in _GRAPH_STORAGE_CACHE.items()
                if now - ts >= GRAPH_STORAGE_READING_CACHE_TTL_S
            ]:
                _GRAPH_STORAGE_CACHE.pop(stale_key, None)
            if len(_GRAPH_STORAGE_CACHE) >= _GRAPH_STORAGE_CACHE_CAPACITY:
                _GRAPH_STORAGE_CACHE.clear()
        _GRAPH_STORAGE_CACHE[cache_key] = (now, dict(view))


def get_graph_storage_reading(org_id: str) -> dict:
    """The org's last graph-storage reading in the current window (#5331).

    Returns the ``graph_storage_*`` fields plus the window, and — since #13084
    made this figure a CAP INPUT — the two facts that say WHY it is what it is:
    ``measured`` and ``unmeasured_reason`` (the same vocabulary
    :func:`get_capture_usage` already publishes, so one gate reads one shape).

    ⛔ THE REASON TRAVELS RATHER THAN BEING FLATTENED INTO THE NUMBER, because a
    zero view cannot say which of four DIFFERENT things happened, and the gate
    must decide them differently (#13102 — arming the dimension without this
    distinction refused every write of a brand-new paying tenant, measured red
    in both ``hosted-e2e`` and ``test-slow (b)``):

    * ``"absent"`` — the read SUCCEEDED and there is NO row for the window.
      That is an ANSWER, not a fault: nobody has measured this tenant yet (the
      MERGE only creates the row on the first write). A GAUGE cannot promise
      the true bytes are zero, so this is a deliberate, disclosed
      under-enforcement — and the alternative is an outage (#3981: a paying org
      must not be refused over our own bookkeeping state).
    * ``"unreported"`` — a row EXISTS but carries no ``measured_at``. The
      writer deposited a figure that cannot be aged, so the reading is not
      usable — and the GATE decides what follows, not this reader (below).
    * ``"read_error"`` — the store refused the query. Degraded, not absent.
    * ``"period_error"`` — the billing window itself was unresolvable.

    ⛔ WHAT THE GATE DOES WITH A REASON IS THE DIMENSION'S DECLARATION, NOT A
    POLICY OF THIS READER (``#13102`` review F4 corrects this docstring, which
    still stated the PRE-fix refusal policy for every fault reason). The shipped
    rule, in the two places it lives:

    * ``capture_extraction`` declares nothing (``unmeasured_is_unarmed`` is
      ``False`` by default), so ``allowance_gate._extraction_tokens`` still
      REFUSES on an unusable reading. Unchanged by #13084.
    * ``graph_storage`` declares ``unmeasured_is_unarmed=True``, so
      ``allowance_gate._reading`` SERVES the write and records the fact
      (``_served_unmeasured``: a per-``(dimension, reason)`` counter, a throttled
      log line, and — for the reason set ``_OPERATOR_FAULT_REASONS`` names, i.e.
      exactly these OUR-fault ones — a durable ``ALLOWANCE_CAP_UNENFORCEABLE``
      incident). That is the #3981 ruling taken: a paying org is never refused
      over our own bookkeeping state, and the unenforced cap is LOUD and
      COUNTED instead of silent. It is under-enforcement, disclosed by the
      dimension rather than by an omission here.

    So: this function names the reason, and the DIMENSION decides. A future
    dimension inherits whichever behaviour its declaration asks for, and a
    reader must never reintroduce a refusal by deciding one itself.

    ⛔ NEVER RAISES (#923): a failed read degrades to the zero view and NAMES why
    in ``unmeasured_reason``. Nothing here raises on a fault, so ONE reader serves
    both the refusing dimension and the serving one; a reader that raised would
    500 a read path that must not fail.
    """
    zeros: dict = {
        "graph_storage_mb": 0.0,
        "graph_storage_indices_mb": None,
        "graph_storage_samples": 0,
        "graph_storage_repeats": 0,
        "graph_storage_min_mb": 0.0,
        "graph_storage_max_mb": 0.0,
        "graph_storage_spread_mb": 0.0,
        "graph_storage_measured_at": None,
        # TWO keys, not one: ``measured`` is the yes/no the gate branches on and
        # ``unmeasured_reason`` is the diagnosis a human reads. Collapsing them
        # into the timestamp's truthiness is exactly the flattening this
        # docstring forbids.
        "measured": False,
        "unmeasured_reason": "absent",
    }

    def _zero_view(label: str,
                   period: MeteringPeriod | None = None, *,
                   reason: str) -> dict:
        return {**zeros, "unmeasured_reason": reason, "period": label,
                "period_start": period.start_iso if period else None,
                "period_end": period.end_iso if period else None}

    if not org_id:
        # No org ⇒ no row is even looked for. Mirrors ``get_capture_usage``.
        return _zero_view(_display_period_label(), reason="absent")
    cache_key = _graph_storage_cache_key(org_id)
    cached = _graph_storage_cache_get(cache_key)
    if cached is not None:
        return cached
    try:
        period = _current_period(org_id)
    except Exception as e:
        _logger.warning(
            "graph storage usage query failed (degrading to zero view): "
            "team=%s error=%s", org_id, e,
        )
        return _zero_view(_display_period_label(), reason="period_error")
    try:
        if _supabase_mode():
            from tortoise.supabase_control import (  # noqa: I001
                get_control_plane, metering_get_graph_storage,
            )
            row = metering_get_graph_storage(get_control_plane(), org_id,
                                             period.start_iso)
            out = {**zeros}
            out.update({k: row.get(k) for k in zeros if k in row})
            out.update({"period": period.label,
                        "period_start": period.start_iso,
                        "period_end": period.end_iso})
            result = _graph_storage_state(out)
            _graph_storage_cache_put(cache_key, result)
            return result
        sdk = _reg_sdk()
        reg = sdk._get_registry()
        rows = reg.query(
            "MATCH (m:MeteringRecord {org_id: $tid, period_start: $pstart}) "
            "RETURN m.graph_storage_mb, m.graph_storage_indices_mb, "
            "m.graph_storage_samples, m.graph_storage_repeats, "
            "m.graph_storage_min_mb, m.graph_storage_max_mb, "
            "m.graph_storage_spread_mb, m.graph_storage_measured_at",
            params={"tid": org_id, "pstart": period.start_iso},
        ).result_set
        if not rows:
            # A SUCCESSFUL read that found no row: the one state that must not
            # be read as a fault (see the docstring).
            result = _zero_view(period.label, period, reason="absent")
            _graph_storage_cache_put(cache_key, result)
            return result
        r = rows[0]
        result = _graph_storage_state({
            "graph_storage_mb": float(r[0] or 0.0),
            "graph_storage_indices_mb": (float(r[1])
                                         if r[1] is not None else None),
            "graph_storage_samples": int(r[2] or 0),
            "graph_storage_repeats": int(r[3] or 0),
            "graph_storage_min_mb": float(r[4] or 0.0),
            "graph_storage_max_mb": float(r[5] or 0.0),
            "graph_storage_spread_mb": float(r[6] or 0.0),
            "graph_storage_measured_at": r[7],
            "period": period.label,
            "period_start": period.start_iso,
            "period_end": period.end_iso,
        })
        _graph_storage_cache_put(cache_key, result)
        return result
    except Exception as e:
        _logger.warning(
            "graph storage usage query failed (degrading to zero view): "
            "team=%s period=%s error=%s", org_id, period.label, e,
        )
        return _zero_view(period.label, period, reason="read_error")


# ── Postgres bytes lane: per-org STORED bytes from what we write (#12762) ────
#
# WHY. #11758 made stored data a purchasable dimension ($0.50/GB-month), but the
# meter did not exist, so ``allowance_gate``'s ``postgres_storage`` dimension was
# unarmable. #4492 had published the figure at DATABASE grain and recorded that a
# per-org BYTE number "would be an ALLOCATION, not a measurement" — right about
# apportioning the database total, wrong about every possible method: the rows
# are keyed by ``org_id``, so the bytes THEY occupy are attributable to the org
# that wrote them. ``tortoise/postgres_bytes.py`` MEASURES that (the stored size
# of the rows just written); this writer accumulates it on the SAME
# per-(org, window) ledger every other lane uses — no new store, no new reader
# convention.
#
# AN INCREMENT, NOT A GAUGE. Every journal segment adds the stored bytes of the
# rows it wrote; nothing is overwritten, so the window's figure is what landed
# in it. That is the opposite of the graph-storage lane beside it, which is a
# current-state gauge: summing two READINGS of the same graph would double count,
# while summing two WRITES of different records is exactly right.
#
# ⛔ MEASUREMENT ONLY. Nothing here prices, caps, throttles or refuses, and
# ``get_cohort_spend_usd`` reads only ``ask_cost_usd``/``capture_cost_usd``, so a
# spend ceiling cannot see these columns by construction. Arming the dimension
# also needs a per-org figure the gate can afford on a write path — this ledger
# column is the window ADDEND, not the org's stored footprint — and the
# ``free``/``anon`` included amounts decided. Both are declared on the gate
# (``allowance_gate.RELEASE_CONDITIONS``, #12762/#9559).
#
# ⛔ A NEGATIVE INCREMENT IS REFUSED, not clamped: a counter that can go
# backwards is corruption (the ``measure_write_ops`` rule), and the SQL RPC
# refuses it too, so both halves agree.


# Scoped to the synchronous MCP worker. A copied ContextVar could share a
# mutable batch with a background job that outlives the tool (#16700).
_byte_meter = _threading.local()


@contextlib.contextmanager
def batch_postgres_bytes():
    """Group committed Supabase increments for one synchronous hosted tool.

    The worker can finish after the HTTP waiter leaves. Flush on worker exit,
    including a partial failure, and never retain an open connection or SDK.
    Like other best-effort metering, a process crash can lose pending counts.
    """
    if getattr(_byte_meter, "batch", None) is not None:
        yield
        return
    batch: dict[tuple[str, MeteringPeriod], tuple[int, int]] = {}
    _byte_meter.batch = batch
    try:
        yield
    finally:
        del _byte_meter.batch
        if batch:
            _submit_byte_increments(tuple(batch.items()))


def _submit_byte_increments(increments):
    from tortoise import monitoring

    def flush():
        for (org_id, period), (size, rows) in increments:
            _increment_postgres_bytes(org_id, period, size, rows, supabase=True)

    # False means the job was never accepted. Never retry an accepted RPC:
    # a missing reply could mean the counter was already incremented.
    if not monitoring.submit_control_plane_best_effort(
            flush, pool="metering", op="metering.postgres_bytes"):
        _logger.warning("postgres byte metering submission refused, flushing inline")
        flush()


def record_postgres_bytes_written(org_id: str | None, *, n_bytes: int,
                                  n_records: int = 0,
                                  _selfhost_transport: bool = False
                                  ) -> dict | None:
    """ACCUMULATE the org's stored journal bytes in the current window (#12762).

    ``n_bytes`` is the measured stored size of the rows just written —
    ``postgres_bytes.measure_written_rows(...).row_bytes``, which is
    ``sum(pg_column_size(row))`` over those rows (the compressed stored size
    where compression applies, and it follows the TOAST pointer). It is NOT the
    logical payload length and NOT ``RETURNING pg_column_size`` (measured 3.4x
    over). ``n_records`` is how many rows that figure covers.

    Returns the accumulated view on success, ``None`` when nothing was written
    (no org, the self-host transport, or a failed write — logged at WARNING).
    A scoped hosted batch returns None for a pending increment as well.
    The increment write is non-fatal by contract: the caller on the record path
    is a write seam, and a meter must never fail a write.

    Raises:
        ValueError: ``n_bytes``/``n_records`` is not a non-negative integer — a
            corrupt count is refused rather than absorbed (and the SQL RPC
            refuses it independently).
        QuotaCheckError: the org's metering window is unresolvable (#3981: a
            signal, not enforcement). The record-path caller absorbs it.
    """
    if not org_id or _selfhost_transport or _selfhost_transport_active():
        return None
    if isinstance(n_bytes, bool) or not isinstance(n_bytes, int) or n_bytes < 0:
        raise ValueError(f"postgres bytes must be a non-negative int, got {n_bytes!r}")
    if isinstance(n_records, bool) or not isinstance(n_records, int) or n_records < 0:
        raise ValueError(f"postgres records must be a non-negative int, got {n_records!r}")
    if n_bytes == 0 and n_records == 0:
        # Nothing was stored: do not mint an empty ledger row (and do not claim
        # a zero reading on an org that has none).
        return None
    period = _require_period(org_id, "postgres byte metering")
    # Keep validation and window resolution at commit time. A previous RPC
    # may hold the org lock for seconds, so take it only at the ledger write.
    supabase = _supabase_mode()
    batch = getattr(_byte_meter, "batch", None)
    if supabase and batch is not None:
        key = (org_id, period)
        size, rows = batch.get(key, (0, 0))
        batch[key] = (size + n_bytes, rows + n_records)
        return None
    return _increment_postgres_bytes(
        org_id, period, n_bytes, n_records, supabase=supabase)


def _increment_postgres_bytes(org_id: str, period: MeteringPeriod,
                              n_bytes: int, n_records: int, *, supabase: bool
                              ) -> dict | None:
    now_iso = datetime.now(timezone.utc).isoformat()  # noqa: UP017
    with _ask_meter_lock(org_id):
        try:
            if supabase:
                from tortoise.supabase_control import (  # noqa: I001
                    get_control_plane, metering_increment_postgres_bytes,
                )
                metering_increment_postgres_bytes(
                    get_control_plane(), org_id, period.start_iso,
                    period.end_iso, n_bytes, n_records)
            else:
                sdk = _reg_sdk()
                reg = sdk._get_registry()
                reg.query(
                    "MERGE (m:MeteringRecord {org_id: $tid, "
                    "period_start: $pstart}) "
                    "SET m.period = $label, m.period_end = $pend, "
                    "    m.postgres_bytes_written = "
                    "        coalesce(m.postgres_bytes_written, 0) + $nb, "
                    "    m.postgres_bytes_records = "
                    "        coalesce(m.postgres_bytes_records, 0) + $nr, "
                    "    m.updated_at = $now",
                    params={"tid": org_id, "pstart": period.start_iso,
                            "pend": period.end_iso, "label": period.label,
                            "nb": n_bytes, "nr": n_records, "now": now_iso},
                )
        except Exception as e:
            # The shared #3824 residual: a failed ledger write is logged and
            # dropped, never retried here. It is WARNING (not silent) because a
            # dropped increment is a figure that will read low.
            _logger.warning(
                "postgres byte metering write failed (non-fatal): team=%s "
                "period=%s bytes=%s error=%s", org_id, period.label, n_bytes, e)
            return None
    return {
        "period": period.label,
        "period_start": period.start_iso,
        "period_end": period.end_iso,
        "postgres_bytes_written": n_bytes,
        "postgres_bytes_records": n_records,
    }


def get_postgres_bytes_written(org_id: str) -> int:
    """The org's stored journal bytes accumulated in the CURRENT window.

    ZERO when the window has no row yet (the increment only creates the row on
    the first write, so "no row" is a measured zero here — unlike a per-org
    bytes SPLIT, nothing was written in this window). A read failure raises,
    so a caller cannot mistake an unreadable ledger for a zero.

    ⛔ This is the ADDEND of the window, not the org's total stored footprint:
    the audit (``postgres_bytes.per_org_bytes``) is the ground truth, and it
    covers rows written BEFORE this meter existed. ``reconcile`` compares them.
    """
    period = _current_period(org_id)
    if _supabase_mode():
        from tortoise.supabase_control import get_control_plane
        cp = get_control_plane()
        rows = cp.query(
            "metering_records",
            select=["postgres_bytes_written"],
            filters=[("org_id", "eq", org_id),
                     ("period_start", "eq", period.start_iso)],
        )
        return int(rows[0]["postgres_bytes_written"] or 0) if rows else 0
    rows = _reg_sdk()._get_registry().query(
        "MATCH (m:MeteringRecord {org_id: $tid, period_start: $pstart}) "
        "RETURN m.postgres_bytes_written",
        params={"tid": org_id, "pstart": period.start_iso},
    ).result_set
    return int(rows[0][0] or 0) if rows else 0


def get_postgres_residency(org_id: str) -> dict:
    """The org's snapshotted Postgres STORED bytes — the residency GAUGE (#9559).

    ⛔ THE DIFFERENCE FROM :func:`get_postgres_bytes_written`, WHICH IS THE WHOLE
    POINT. That function returns the ADDEND of the current window: how many bytes
    the org wrote since the window opened. A storage cap held against that
    figure does not cap what the org STORES — a tenant that wrote 10 GB last
    window and nothing this one reads as zero. Residency is the stored footprint,
    and only the audit (``postgres_bytes.per_org_bytes``) measures it.

    The audit is a whole-table aggregation with a per-row TOAST lookup plus a
    second pass over the TOAST relation, so it can NOT be called on a write path.
    This reads the SNAPSHOT the audit writes (``org_postgres_residency``,
    refreshed by ``postgres_residency_snapshot()`` offline) — one row by primary
    key, O(1) in the database's size. That is the affordability the block on
    ``postgres_storage`` required.

    ⛔ THREE-NOT-KNOWN STATES, NOT ONE ``None`` — the vocabulary
    :func:`get_capture_usage` already uses, because flattening them is either a
    fail-open or a deadlock (``allowance_gate._Absent``'s docstring). Returns
    ``{"measured", "unmeasured_reason", "stored_bytes", "rows", "measured_at",
    "source"}``:

    * ``measured=True`` — the snapshot has a row for this org; ``stored_bytes``
      and the audit's own ``measured_at`` are the reading.
    * ``unmeasured_reason="absent"`` — **the gauge HAS reported** (the table
      holds at least one row, so ``postgres_residency_snapshot()`` has run and
      the audit attributed SOMETHING to somebody) and this org holds nothing.
      That is a TRUE ZERO, not an unknown: an org whose rows the audit cannot
      find stores no bytes in its tables. It carries ``gauge_measured_at``, the
      NEWEST report's instant, so the gate ages this zero against the same bound
      it ages a stored figure against. ⛔ WITHOUT THAT STAMP THE ZERO IS
      UNBOUNDED: the table only ever gains rows, so "the gauge has reported"
      becomes true permanently after ONE run, and a never-snapshotted org would
      then pass any cap for good — silently, while an org WITH a row of the same
      age is refused (review round 5, measured at gate level).
    * ``unmeasured_reason="unreported"`` — the table is EMPTY: the gauge has
      NEVER reported. Reading that as a zero would be a FLEET-WIDE fail-open
      (every org compares as 0 bytes and passes any cap), so it is no reading.
    * ``unmeasured_reason="read_error"`` — the control plane failed. Our fault.

    ⛔ WHY ``absent`` IS A ZERO AND NOT A REFUSAL — measured, not assumed. The
    row only exists once the audit finds rows to attribute, and rows only exist
    once a write is served, so refusing ``absent`` refuses the very write that
    would create the condition it waits for: a fresh tenant's FIRST write is
    refused forever. The same deadlock is measured in CI for the sibling gauge
    (``#13084``/``#13102``: a paid tenant's first ``POST /v1/points`` returned
    HTTP 500 from the graph meter), which is why the gate has an ``ABSENT``
    sentinel distinct from ``None`` in the first place.
    """
    view: dict = {"measured": False, "unmeasured_reason": None,
                  "stored_bytes": None, "rows": None,
                  "measured_at": None, "source": None}

    def _unmeasured(reason: str) -> dict:
        return {**view, "unmeasured_reason": reason}

    if not org_id:
        # No org to look up is not an "absent" row: nothing was established.
        return _unmeasured("read_error")
    if not _supabase_mode():
        # The registry/embedded lane has no ``org_postgres_residency`` table:
        # storage there is the graph's, not Postgres's. No gauge ⇒ UNREPORTED,
        # never a zero (a zero would arm a cap against a figure nobody measures).
        return _unmeasured("unreported")
    try:
        from tortoise.supabase_control import get_control_plane
        plane = get_control_plane()
        rows = plane.query(
            "org_postgres_residency",
            select=["stored_bytes", "rows", "measured_at", "source"],
            filters=[("org_id", "eq", org_id)],
        )
    except Exception as e:
        _logger.warning(
            "postgres residency read failed (NO READING, not a zero): "
            "team=%s error=%s", org_id, e,
        )
        return _unmeasured("read_error")
    if not rows:
        # ⛔ An absent ROW is ambiguous until we ask whether the GAUGE has ever
        # reported, and the two answers are opposite outcomes: "you store
        # nothing" (serve, as a true zero) vs "nothing has ever been measured
        # for anyone" (refuse — a zero here would pass every org's cap).
        try:
            # ⛔ NEWEST FIRST, because the answer is not just "has the gauge ever
            # reported" — it is "and WHEN". A zero-by-absence must be AGED or it
            # escapes the dimension's ``stale_after_seconds`` bound, and a table
            # that only ever gains rows makes "ever reported" true forever: one
            # run 400 days ago would then serve every never-snapshotted org at 0
            # bytes indefinitely and silently, while an org WITH a row of the same
            # age is refused. Measured in review round 5.
            # ⛔ AND IT IS INDEXED, or this one probe would undo the whole
            # affordability argument (review finding 4): the migration creates
            # ``org_postgres_residency_measured_at_idx`` on this column, so the
            # ordered LIMIT 1 is an index lookup. Without it the absent-org
            # branch is a seq scan + sort over one row per org — O(orgs) on a
            # GATED WRITE path, growing with the fleet's tenant count.
            anywhere = plane.query("org_postgres_residency",
                                   select=["measured_at"],
                                   order="measured_at.desc", limit=1)
        except Exception as e:
            _logger.warning(
                "postgres residency gauge-state probe failed (NO READING): "
                "team=%s error=%s", org_id, e,
            )
            return _unmeasured("read_error")
        # Only an org with NO row of its own pays for this, and it is one
        # index-ordered lookup (``org_postgres_residency_measured_at_idx``),
        # not a scan: the cost does not grow with the org count.
        if not anywhere:
            return _unmeasured("unreported")
        gauge_at = anywhere[0].get("measured_at")
        if not gauge_at:
            # The gauge reports but carries no instant to age it by: an absence
            # aged by nothing is an absence we cannot defend, so not a reading.
            return _unmeasured("unreported")
        # ``gauge_measured_at`` travels WITH ``absent`` so the gate can age this
        # zero against the same bound it ages a stored figure against.
        return {**view, "unmeasured_reason": "absent",
                "gauge_measured_at": gauge_at}
    row = rows[0]
    return {
        "measured": True,
        "unmeasured_reason": None,
        "stored_bytes": row.get("stored_bytes"),
        "rows": row.get("rows"),
        "measured_at": row.get("measured_at"),
        "source": row.get("source"),
    }
