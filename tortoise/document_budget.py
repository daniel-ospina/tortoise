"""Per-org GitHub Docs token allowance and per-document model call budgeting (#16034).

Hosted document extraction is never silently unlimited:

* :func:`remaining_document_tokens` resolves the org's ``capture_extraction``
  token allowance (``ALLOWANCE_KEYS["capture_extraction"]``) from the plan
  limits or the ``TORTOISE_GITHUB_DOCS_TOKEN_LIMITS`` server-side grant map,
  then subtracts the measured capture token spend from
  :func:`tortoise.allowance_gate._extraction_tokens`. Fail-closed: an
  absent/unreadable cap or an unreadable meter (``MeterUnavailable``) yields
  ``0`` (brand-new orgs with a truly ``ABSENT`` ledger row keep the full cap).
* :class:`DocumentBudget` wraps an extractor ``model`` and enforces a
  conservative per-call budget while recording measured prompt/completion
  token counts through ``on_usage`` **before** returning to the caller, so
  metering spend is accounted before any graph writes. Missing or invalid
  usage marks the budget ``unmeasured`` and fails closed.
* A **raised model call** (an upstream provider error, timeout, …) is a
  model failure, NOT a metering failure: it propagates untouched and does not
  mark the budget ``unmeasured``, so the caller's per-piece handler records a
  real extraction failure instead of reporting "usage unavailable" (#16034).
"""
from __future__ import annotations

import json
import math
import os
import threading
from collections.abc import Callable
from typing import Any

from tortoise.allowance_gate import (
    ABSENT,
    ALLOWANCE_KEYS,
    _extraction_tokens,
)


class DocumentBudgetStopped(RuntimeError):
    """The budget wrapper stopped the call — a deferral / fail-closed state.

    A budget stop is NOT a provider or extraction failure: callers distinguish
    it from a real per-piece failure by type (``_document_arm``) and by the
    structured ``budget_exhausted`` / ``budget_unmeasured`` flags on the
    extraction meta, never by a synthetic error string (#16034 review P2).
    """


class DocumentBudgetExhausted(DocumentBudgetStopped):
    """The per-document token allowance is spent — defer the document."""


class DocumentBudgetUnmeasured(DocumentBudgetStopped):
    """Usage could not be measured — fail closed before any graph writes."""


class DocumentBudgetInFlight(DocumentBudgetStopped):
    """A concurrent call is already in flight on this budget — fail closed."""


def remaining_document_tokens(org_id: str, limits: dict) -> int:
    """Remaining GitHub Docs extraction token allowance for ``org_id`` (#16034).

    Reads ``ALLOWANCE_KEYS["capture_extraction"]`` from ``limits`` first, then
    from the server-side ``TORTOISE_GITHUB_DOCS_TOKEN_LIMITS`` JSON grant map
    (``{org_id: cap}`` — never client-supplied, no wildcards). Fail-closed on
    an unreadable map, a non-positive/non-int cap, or an unmeasured metering
    reading other than a brand-new org's ``absent`` zero.

    Starter teams must have both lifetime headroom and a per-window grant
    for GitHub processing or website onboarding (#16034, #16989).

    A present ``max_extraction_tokens: None`` is ALSO fail-closed (``0``), not
    unlimited: unlike the generic quota caps where present-``None`` means
    UNLIMITED, document extraction may not run with no usable token budget
    (owner decision on #16034, 2026-12-12: *"No silent unlimited jobs"*).
    """
    key = ALLOWANCE_KEYS["capture_extraction"]
    starter = limits.get("_extraction_is_monthly") is False
    cap = limits.get(key, limits.get("_extraction_token_allowance"))
    if not starter and (key in limits or "_extraction_token_allowance" in limits):
        if key not in limits and "_extraction_token_allowance" in limits:
            paid = _paid_remaining(org_id, cap, limits)
            if paid is not None:
                return paid
        return _remaining(org_id, cap, check_drops=key in limits)

    raw = os.environ.get("TORTOISE_GITHUB_DOCS_TOKEN_LIMITS", "")
    grants: object = {}
    if raw.strip():
        try:
            grants = json.loads(raw)
        except (TypeError, ValueError):
            return 0
    if not isinstance(grants, dict):
        return 0
    grant = grants.get(org_id, limits.get("_document_token_grant"))
    granted = _remaining(org_id, grant)
    if not starter or not granted:
        return granted
    return min(granted, _remaining(org_id, cap, lifetime=True))


def _paid_remaining(org_id: str, cap: object, limits: dict) -> int | None:
    from tortoise.credit_ledger import extraction_budget, paid_cap_armed
    from tortoise.pricing import has_overage
    from tortoise.supabase_control import is_supabase_enabled

    if not (paid_cap_armed() and is_supabase_enabled()
            and has_overage(limits.get("tier"))):
        return None
    try:
        reading = _extraction_tokens(org_id, keep_absent_period=True,
                                     check_drops=True)
        if reading is ABSENT:
            return cap
        if reading is None:
            return 0
        used = getattr(reading, "used", None)
        if (
            isinstance(used, bool)
            or not isinstance(used, (int, float))
            or not math.isfinite(used)
            or used < 0
        ):
            return 0
        return extraction_budget(org_id, cap, reading)
    except Exception:
        return 0


def _remaining(org_id: str, cap: object, *, lifetime: bool = False,
               check_drops: bool = False) -> int:
    if type(cap) is not int or cap <= 0:
        return 0
    try:
        if lifetime or check_drops:
            reading = _extraction_tokens(org_id, lifetime=lifetime, check_drops=True)
        else:
            reading = _extraction_tokens(org_id)
    except Exception:
        return 0
    if reading is ABSENT:
        return cap
    if reading is None:
        return 0
    used = getattr(reading, "used", None)
    if (
        isinstance(used, bool)
        or not isinstance(used, (int, float))
        or not math.isfinite(used)
        or used < 0
    ):
        return 0
    return max(0, cap - math.ceil(used))


class DocumentBudget:
    """Token-budgeted extractor wrapper with fail-closed usage accounting (#16034).

    Delegates unknown attributes (``provider``, ``route``, ``last_route``,
    ``failover_used`` …) to the wrapped model so the capture meta surface is
    unchanged.
    """

    def __init__(
        self,
        model: Any,
        token_budget: int | None,
        on_usage: Callable[[Any, int, int], None] | None = None,
    ) -> None:
        self._model = model
        # ``None`` = metering-only wrapper (no per-call ceiling), used when a
        # caller supplies ``on_usage`` without a token budget.
        self.remaining = token_budget
        self._on_usage = on_usage
        self._lock = threading.Lock()
        self.exhausted = False
        self.unmeasured = False

    def __getattr__(self, name: str) -> Any:
        if name == "_model":
            raise AttributeError(name)
        return getattr(self._model, name)

    def complete(
        self,
        *,
        system: str,
        user: str,
        max_tokens: int | None = None,
    ) -> str:
        if not self._lock.acquire(blocking=False):
            self.unmeasured = True
            raise DocumentBudgetInFlight("Document extraction still in flight")
        try:
            if self.unmeasured:
                raise DocumentBudgetUnmeasured(
                    "Document extraction usage unavailable")
            if self.remaining is None:
                output = max_tokens
            else:
                output = (
                    self.remaining
                    - len(system.encode("utf-8"))
                    - len(user.encode("utf-8"))
                    - 64
                )
                if max_tokens is not None:
                    output = min(output, max_tokens)
                if self.exhausted or output < 1:
                    self.exhausted = True
                    raise DocumentBudgetExhausted(
                        "Document extraction token budget exhausted")

            try:
                result = self._model.complete(
                    system=system, user=user, max_tokens=output
                )
            except Exception:
                # #16034 review P2-2: a MODEL CALL failure (provider 5xx,
                # timeout, …) is not a METERING failure. ``unmeasured`` means
                # "this call's token usage could not be read" and exists to
                # fail the budget closed before graph writes; setting it on
                # every upstream error reported a failed extraction as
                # "usage unavailable" and aborted the rest of the job as
                # pending. Propagate untouched so the caller's per-piece
                # handler (`_document_arm` → pieces_failed/errors) drives the
                # document's own failed / partial status.
                raise

            from tortoise.extractor_v2 import _normalise_token_count

            try:
                incoming = _normalise_token_count(
                    getattr(self._model, "last_prompt_tokens", None)
                )
                outgoing = _normalise_token_count(
                    getattr(self._model, "last_completion_tokens", None)
                )
            except Exception:
                self.unmeasured = True
                raise
            # model_adapters.py defaults missing provider usage to 0
            # (`usage.get("prompt_tokens", 0)`), so 0 prompt tokens on a
            # non-empty prompt means usage was omitted — fail closed.
            if incoming is None or outgoing is None or (
                incoming == 0 and (system or user)
            ):
                self.unmeasured = True
                raise DocumentBudgetUnmeasured(
                    "Document extraction usage unavailable")

            if self.remaining is not None:
                self.remaining -= incoming + outgoing
            if self._on_usage is not None:
                try:
                    self._on_usage(self._model, incoming, outgoing)
                except Exception:
                    self.unmeasured = True
                    raise
            if self.remaining is not None and self.remaining < 0:
                self.exhausted = True
            return result
        finally:
            self._lock.release()
