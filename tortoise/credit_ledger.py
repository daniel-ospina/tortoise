"""Internal capacity wallet. USD = 1,000,000 microdollars. Only spend resets."""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from threading import RLock

from tortoise.env_truthy import env_flag

INGEST = "capture_extraction"
DIMENSIONS = (INGEST, "postgres_storage", "graph_storage")
GRANTS = ("stripe_topup", "stripe_overage_sub", "comped_internal")
PAUSE_CAP = "cap"
PAUSE_BALANCE = "balance"
PAUSE_UNAVAILABLE = "unavailable"


def token_cost(tokens: int) -> int:
    """Floor cumulative $1.50/M. Odd tokens carry half into the next increment."""
    if type(tokens) is not int or tokens < 0:
        raise ValueError("invalid token count")
    return tokens * 3 // 2


@dataclass(frozen=True)
class Verdict:
    state: str
    hard_stop_microusd: int
    available_microusd: int

    @property
    def paused(self):
        return self.state in ("D_cap", "E_exhausted")


def evaluate(
    *, balance: int, spent: int, cap: int | None, allowance: int, included: bool = False
) -> Verdict:
    """All amounts in micro-USD. Balance is already net of spent."""
    if (
        any(type(x) is not int or x < 0 for x in (spent, allowance, cap if cap is not None else 0))
        or type(balance) is not int
    ):
        raise ValueError("invalid wallet summary")
    stop = max(0, balance) if cap is None else min(cap, balance + (allowance + cap) // 5)
    available = stop if cap is None else max(0, min(stop, cap - spent))
    if included:
        state = "A_included"
    elif cap is not None and spent >= cap:
        state = "D_cap"
    elif available <= 0:
        state = "E_exhausted"
    elif balance > 0:
        state = "B_balance"
    else:
        state = "C_overdraft"
    return Verdict(state, stop, available)


class Ledger:
    """Only explicitly injected tests use memory. Hosted failures propagate."""

    @classmethod
    def hosted(cls):
        from tortoise.supabase_control import get_control_plane, is_supabase_enabled

        if not is_supabase_enabled():
            raise RuntimeError("credit ledger requires Supabase")
        return cls(get_control_plane())

    def __init__(self, control):
        self.control = control

    def summary(self, org, period, dimension=INGEST):
        return self.control.rpc_value(
            "credit_summary", {"p_org": org, "p_period": period, "p_dimension": dimension}
        )

    def post(
        self,
        org,
        kind,
        amount,
        key,
        reference,
        *,
        period=None,
        dimension=None,
        allowance=0,
        metadata=None,
    ):
        if (
            type(amount) is not int
            or not amount
            or abs(amount) >= 2**63
            or not all(x and x.strip() for x in (org, key, reference))
            or type(allowance) is not int
            or allowance < 0
        ):
            raise ValueError("invalid credit posting")
        if kind == "overage_debit":
            if amount > 0 or dimension not in DIMENSIONS or not (period or "").strip():
                raise ValueError("invalid debit")
        elif dimension is not None or (kind != "adjustment" and (kind not in GRANTS or amount < 0)):
            raise ValueError("invalid grant")
        result = self._post(
            org, kind, amount, key, reference, period, dimension, allowance, metadata or {}
        )
        if type(result) is not bool or (not result and kind != "overage_debit"):
            raise RuntimeError("unconfirmed credit posting")
        return result

    def _post(self, org, kind, amount, key, reference, period, dimension, allowance, metadata):
        return self.control.rpc_value(
            "credit_post",
            {
                "p_org": org,
                "p_kind": kind,
                "p_amount": amount,
                "p_key": key,
                "p_reference": reference,
                "p_period": period,
                "p_dimension": dimension,
                "p_allowance": allowance,
                "p_metadata": metadata,
            },
        )


class MemoryLedger(Ledger):
    def __init__(self):
        self.entries = {}
        self.caps = {}
        self.lock = RLock()

    def summary(self, org, period, dimension=INGEST):
        with self.lock:
            balance = spent = 0
            for owner, _, amount, _, window, dim, _ in self.entries.values():
                if owner == org:
                    balance += amount
                    if window == period and dim == dimension:
                        spent -= amount
            return dict(balance=balance, spent=spent, cap=self.caps.get((org, dimension)))

    def _post(self, org, kind, amount, key, reference, period, dimension, allowance, metadata):
        entry = (org, kind, amount, reference, period, dimension, metadata.copy())
        with self.lock:
            if key in self.entries:
                if self.entries[key] != entry:
                    raise ValueError("conflicting credit idempotency key")
                return True
            if kind == "overage_debit":
                verdict = evaluate(**self.summary(org, period, dimension), allowance=allowance)
                if -amount > verdict.available_microusd:
                    return False
            self.entries[key] = entry
            return True


# The pre-ledger flag also arms the legacy hard cap. During a rolling
# deployment keep that cap and its meter together for the worker's lifetime.
_ledger_missing = False


def paid_cap_armed():
    return env_flag("TORTOISE_ARM_PAID_EXTRACTION_CAP", default=False) and not _ledger_missing


def check_ledger_rollout():
    """Probe the atomic migration without reading any tenant's balance."""
    from tortoise.supabase_control import is_supabase_enabled

    global _ledger_missing
    if not env_flag("TORTOISE_ARM_PAID_EXTRACTION_CAP", default=False) or not is_supabase_enabled():
        return
    try:
        Ledger.hosted().summary(None, None)
    except RuntimeError as exc:
        # Only a missing function justifies the old metering path. Never
        # downgrade a live wallet on a timeout, auth failure or server error.
        if "RPC failed (credit_summary): HTTP 404" not in str(exc):
            raise
        _ledger_missing = True
        logging.getLogger(__name__).error(
            "credit_summary missing; retaining the paid hard cap and legacy meter "
            "until the ledger migration is applied and the worker restarted"
        )
    else:
        _ledger_missing = False


def paid_allowance(org):
    from tortoise.pricing import has_overage
    from tortoise.quota import resolve_org_limits

    limits = resolve_org_limits(org)
    if not has_overage(limits["tier"]):
        return None
    return limits["_extraction_token_allowance"]


def _valid_used(value) -> bool:
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value) and value >= 0)


def _extraction_budget_and_state(org, allowance, reading):
    from tortoise.allowance_gate import ABSENT

    if reading is ABSENT:
        return allowance, "A_included"
    if reading is None or not reading.period_start:
        raise RuntimeError("missing metering window or usage")
    used = getattr(reading, "used", None)
    if not _valid_used(used):
        raise ValueError("invalid measured usage")
    used = int(used)
    summary = Ledger.hosted().summary(org, reading.period_start)
    verdict = evaluate(**summary, allowance=token_cost(allowance))
    # Largest n whose marginal floor((used + n) * 3/2) fits. An odd
    # overage count already carries half a microdollar into this increment.
    carry = max(0, used - allowance) % 2
    budget = max(0, allowance - used) + (2 * verdict.available_microusd + 1 - carry) // 3
    return max(0, budget), verdict.state


def extraction_budget(org, allowance, reading):
    """Remaining included tokens plus spendable tokens at the published rate."""
    budget, _state = _extraction_budget_and_state(org, allowance, reading)
    return budget


def check_paid_capture(org):
    """Store-only on unavailable billing data. Never block the storage write.

    Returns the pause reason (``cap``, ``balance`` or ``unavailable``), or
    ``None`` when extraction may proceed. A meter fault is kept distinct from
    an exhausted cap because the remedies differ.
    """
    from tortoise.allowance_gate import ABSENT, _extraction_tokens
    from tortoise.supabase_control import is_supabase_enabled

    if not paid_cap_armed() or not is_supabase_enabled():
        return None
    try:
        allowance = paid_allowance(org)
        if allowance is None:
            return None
        reading = _extraction_tokens(org, check_drops=True)
        if reading is ABSENT:
            return None
        if reading is None:
            raise RuntimeError("missing credit usage")
        used = getattr(reading, "used", None)
        if not _valid_used(used):
            raise ValueError("invalid measured usage")
        if used < allowance:
            return None
        budget, state = _extraction_budget_and_state(org, allowance, reading)
        if budget > 0:
            return None
        return PAUSE_CAP if state == "D_cap" else PAUSE_BALANCE
    except Exception:
        logging.getLogger(__name__).exception("paid extraction authorization unavailable")
        return PAUSE_UNAVAILABLE
