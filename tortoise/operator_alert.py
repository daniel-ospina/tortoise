"""Operator alerts for failures we absorb (#3981) — the incident channel.

The #3981 ruling (2026-09-18, "PROCEED AND ALERT") requires three things: the
request proceeds, the increment is recorded as unmeterable, and an OPERATOR
ALERT FIRES. This module is the third leg: it submits an absorbed failure to the repo's
existing dual-channel sink (:class:`tortoise.alert_store.AlertStore` — GitHub
issue + Telegram, create-once dedup per (kind, subject)) through a bounded
thread pool (`_POOL`), so the filing (network) work runs off the caller's thread.

Design:
- The reporters run on the request path (some inline on the event loop) and a
  broken anchor drops an increment on EVERY write, so the filing is
  repeat-suppressed per (kind, org) and dispatched to a small bounded pool.
- The store is resolved on the CALLER's thread and passed into the worker.
  Resolution is env-only (no network). Resolving it inside the worker would run
  after the caller's monkeypatch was undone — bypassing the suite-wide alert
  isolation and able to file a real issue.
- :func:`alert_store` resolves through ``tortoise.alert_channel``, which does
  NOT import ``tortoise.hosted_api``: this module fires from the MCP stdio path,
  where importing the hosted app builds the whole FastAPI tree (~1.7 s,
  ``tortoise/mcp_server.py:31-35``) for a bookkeeping alert.
- The dispatcher mirrors ``mcp_server._emit_mcp_tool_call_telemetry``
  (``tortoise/mcp_server.py:177``; join seam ``_flush_mcp_telemetry``, ``:242``) — off-loop, tracked
  handles, a join seam — with a bounded pool for an alert: an unbounded thread per dropped increment
  is the storm this exists to avoid.

Nothing here changes request semantics: the callers already absorb the failure
and serve the request.
"""

from __future__ import annotations

import atexit
import collections
import concurrent.futures
import contextlib
import logging
import sys
import threading
import time
from typing import Any

from tortoise.incident_kinds import (
    KIND_ABUSE_DECISION_FAULT,
    KIND_ABUSE_ENFORCEMENT_FAULT,
    KIND_ALLOWANCE_CAP_UNENFORCEABLE,
    KIND_BILLING_NOTIFY_REFUSED,
    KIND_EXTRACTION_METER_READ_FAULT,
    KIND_PROVIDER_BILLING_EXHAUSTED,
    KIND_RECORD_WRITES_LOST,
    KIND_UNMETERED_INCREMENT,
)

_logger = logging.getLogger("tortoise.operator_alert")

#: The incident KIND for a dropped metering increment (#3981). The VALUE is
#: declared in ``tortoise.incident_kinds`` (#4780) — the one declaration site;
#: this name is kept because it is imported by tests and by the import-guarded
#: fallbacks.
#:
#: It lives in the registry, NOT in ``tortoise.metering``, because the
#: import-guard fallbacks that most need it exist precisely because importing
#: ``tortoise.metering`` FAILED — a constant living there is unreachable exactly
#: where it is used, and the guarded import would swallow the ``NameError``
#: into a silent drop. The kind string IS the R2 dedup key
#: (``ops/alerts/{kind}/{org}.json``), so there is one definition and the
#: runbook row is pinned to it by ``tests/test_incident_kinds.py``.
UNMETERED_INCREMENT_KIND = KIND_UNMETERED_INCREMENT
EXTRACTION_METER_READ_FAULT_KIND = KIND_EXTRACTION_METER_READ_FAULT

#: The incident KIND for an ARMED allowance dimension that could not be read, so
#: its cap was not enforced and the write was served (#13102). Same ruling as the
#: constant above (``#3981`` PROCEED AND ALERT), one layer over: there it is a
#: dropped increment, here it is a cap that cannot bind. Declared in the registry
#: for the same reason — the kind string is durable storage, and the runbook row
#: is pinned to it by ``tests/test_incident_kinds.py``.
ALLOWANCE_CAP_UNENFORCEABLE_KIND = KIND_ALLOWANCE_CAP_UNENFORCEABLE

#: The incident KINDS for a fault on the abuse ENFORCEMENT path (#4872).
#: Declared in the registry beside every other kind and home to the runbook pin.
#:
#: TWO kinds, not one, because the incident BODY is written create-once: a DEDUP
#: hit never rewrites ``detail`` (``alert_store.AlertStore.open_incident_state``),
#: so a single kind would let the first lane to fault own the incident for its
#: whole life. ``ABUSE_DECISION_FAULT`` is the evaluation path (``window_sum``,
#: ``clean_window_episode_end``, ``latest_flag_at``, ``rule_event_between``);
#: ``ABUSE_ENFORCEMENT_FAULT`` is the enforcement ACTION — after #5425 the only
#: one is ``flag_org``; the ``suspend_org`` lane was deleted along with the
#: automatic suspension it guarded. Keeping them apart means a transient
#: evaluation-read blip can never mask a failed enforcement WRITE — the defect
#: #4872 is about.
#:
#: Deliberately not superstrings of ``UNMETERED_INCREMENT`` / ``COHORT_*``: a
#: dropped metering increment, an unenforceable spend cap, and an abuse
#: decision fault are different conditions with different runbook actions, and
#: the R2-unreachable adoption path resolves an incident by GitHub search on the
#: subject suffix.
ABUSE_DECISION_FAULT_KIND = KIND_ABUSE_DECISION_FAULT
ABUSE_ENFORCEMENT_FAULT_KIND = KIND_ABUSE_ENFORCEMENT_FAULT

#: The incident KIND for a Stripe billing notification the #3498 offload seam
#: REFUSED (#4456). The event is already CLAIMED when the notify is submitted
#: (the ``WebhookEvent`` marker commits BEFORE it), so a Stripe retry sees
#: ``is_first=False`` and the notification is **lost permanently** — the org
#: is never told its plan changed. The seam's public ``refused``
#: discriminator distinguishes this real drop from a plain bound miss (where
#: the worker still completes the send), and this is the escalation path.
BILLING_NOTIFY_REFUSED_KIND = KIND_BILLING_NOTIFY_REFUSED

#: The incident KIND for a PROVIDER BILLING EXHAUSTION observed on a serving
#: lane (#3873). The trigger is the provider's OWN refusal — an HTTP 402, or an
#: OpenRouter 403 carrying a key-limit body signature
#: (``model_adapters.is_billing_exhausted``) — so this kind carries NO
#: threshold: it records an OBSERVED event, never a policy line. Before this
#: existed, ``RotatingModel`` absorbed the refusal, cooled the lane, rotated,
#: and told no operator: the beta's aggregate spend bound is the provider
#: credit balance, so the exhaustion arrived as an outage (all lanes down)
#: rather than as a warning, and the repo could not see it at all.
#:
#: Subject is the SERVING LEG's provider slug (``deepseek-direct`` /
#: ``openrouter`` / ``venice``), NOT the platform sentinel and NOT an org: the
#: alert must name the leg that ACTUALLY refused (a hop can reach a leg whose
#: provider was not the configured primary), and per-leg dedup means a second
#: lane exhausting is its own incident rather than being swallowed by the
#: first's still-open one. Detail is a bounded, message-free vocabulary —
#: ``provider``, ``error_type``, ``status``, ``has_alternative`` — because the
#: incident body is durable and an exception MESSAGE is attacker-influenceable
#: text.
PROVIDER_BILLING_EXHAUSTED_KIND = KIND_PROVIDER_BILLING_EXHAUSTED

#: The incident KIND for a record write counted `lost` (#15094 item 3).
#: Subject-less (platform-scoped): the record store is shared, so one incident
#: covers the deployment. Detail is a bounded, message-free vocabulary —
#: ``reason`` and ``cause`` only; never a tenant, graph, row or exception text.
RECORD_WRITES_LOST_KIND = KIND_RECORD_WRITES_LOST

#: Repeat-suppression windows (seconds). A recorded incident holds the long
#: window; an attempt that recorded NOTHING re-arms on the short one, so a
#: transient channel outage delays the first alert by at most a minute. The
#: condition is persistent and AlertStore already dedups the INCIDENT, so this
#: suppresses ATTEMPTS — it is not a persistence gate.
_ALERT_WINDOW_S = 900.0
_RETRY_WINDOW_S = 60.0
#: The billing-exhausted EMAIL leg's success window (#16025). A day: the key is
#: ``(leg, utc_day)``, and the payload is message-free and day-scoped, so a second
#: send for the same leg on the same day would be the same fact. A FAILED attempt
#: re-arms on :data:`_RETRY_WINDOW_S` instead — a channel outage must not cost the
#: operator the whole day.
_BILLING_EMAIL_WINDOW_S = 86400.0
#: Namespace prefix for the email leg's ``_ATTEMPT``/``_INFLIGHT`` key. Kept out of
#: the incident-kind space on purpose: it is an ATTEMPT latch, not a kind, and it
#: must never be mistaken for one (a key collision would silence a real incident
#: for 24 h).
_BILLING_EMAIL_KEY = "_BILLING_EMAIL"
#: A worker that outlives this is assumed wedged. The reservation it holds is
#: released at the sites listed on ``_RESERVED``.
_INFLIGHT_STALE_S = 120.0
#: Shed-warning rate limit. The shed path runs on the CALLER's path (some reporters
#: are inline on the event loop), and the bound is saturated exactly during a
#: sweep-scale outage — so one WARNING per dropped increment would make the alert
#: mechanism amplify the storm it exists to report. One line per interval is enough
#: to see it happening; the suppressed count is deliberately not carried, because the
#: log budget must not grow with the outage either.
_SHED_LOG_INTERVAL_S = 60.0
#: ``None`` = "never logged". NOT ``0.0``: ``time.monotonic()``'s reference point is
#: explicitly undefined, so a clock reporting < 60 s (a fresh boot, a per-process
#: monotonic clock) would make ``now - 0.0 < interval`` true and suppress EVERY shed
#: warning until the clock passed the interval — a fail-open in the one signal this
#: module exists to surface, and a deterministic failure of the tests that assert it.
_LAST_SHED_LOG: float | None = None
#: Global dispatch bound: a sweep-scale outage drops for many orgs at once.
_MAX_INFLIGHT = 32
#: Map bounds: keys outside the windows are pruned; a hard cap evicts oldest.
_MAX_KEYS = 1024
_PRUNE_ABOVE = 256

_POOL = concurrent.futures.ThreadPoolExecutor(
    max_workers=4, thread_name_prefix="operator-alert")

_LOCK = threading.Lock()
#: Least-recently-attempted first: eviction must not reset the throttle of the
#: persistently-failing keys a sweep-scale outage produces while keeping cold keys.
_ATTEMPT: collections.OrderedDict[tuple[str, str], tuple[float, float]] = collections.OrderedDict()
_INFLIGHT: dict[tuple[str, str], float] = {}                # key -> attempt token
#: ADMITTED-but-unsettled dispatches. Taken under _LOCK at admission and released at
#: these sites: `_run`'s `finally` once a started dispatch settles, `_forget` when a
#: future was cancelled before `_run` started (the done-callback `alert_operator`
#: registers), and `alert_operator`'s two pre-pool failure paths (no store, rejected
#: submit). `_reap_locked` does not decrement it. The gate is `_RESERVED >=
#: _MAX_INFLIGHT`.
_RESERVED = 0
#: Reservation GENERATION, bumped by ``reset_operator_alert_state_for_tests``. A
#: dispatch admitted in an earlier generation releases NOTHING: the reset already
#: discarded that reservation, so the release would spend the budget of an
#: admission made AFTER it. In a process that never resets, the generation never
#: changes and every release is honoured — production behaviour is unchanged; the
#: guard exists because the reset is what makes an unowned ``_RESERVED -= 1``
#: unsafe, and a test-side leak lands in the NEXT test. Measured on PR #14645
#: (shard ``test (b)``): ``test_a_shed_never_clears_an_admitted_latch`` failed its
#: own "the bound is saturated" precondition (``assert 4 == 5``) because a worker
#: wedged by the PREVIOUS test released into the shed test's admissions.
_GEN = 0
#: future -> submitted ts. Used by `join_operator_alerts` and by _reap_locked for
#: dead-handle housekeeping — NOT by the shed gate (that reads _RESERVED).
_HANDLES: dict[Any, float] = {}
#: The full-map sweep is amortised housekeeping, not the gate: the admission decision
#: is O(1) (`_due_locked` + `_RESERVED`), so the O(n) scan runs once per _SWEEP_EVERY
#: admissions (and whenever _ATTEMPT exceeds _PRUNE_ABOVE) instead of on every
#: hot-path write. It prunes `_ATTEMPT` and ages dead handles out of `_HANDLES`; it
#: does not touch `_INFLIGHT`.
_SWEEP_EVERY = 64
_SINCE_SWEEP = 0


def _shutdown_pool() -> None:
    """Drop queued alerts at exit — LOUDLY. cancel_futures discards work with no
    log and no incident, which is the silent-drop class this module exists to
    remove; at least leaving a WARNING makes the loss visible in the shutdown tail
    (the transports are 15s-bounded, so the pending set is normally tiny)."""
    with _LOCK:
        # Not a drop/running split — cancel_futures only cancels the QUEUED ones;
        # the running ones are abandoned to interpreter exit. Say that, not "dropped".
        pending = sum(1 for f in _HANDLES if not f.done())
    if pending:
        _logger.warning(
            "operator alerts unsettled at shutdown (pending=%d; queued cancelled, "
            "running abandoned)", pending)
    _POOL.shutdown(wait=False, cancel_futures=True)


atexit.register(_shutdown_pool)


def alert_store():
    """The shared UNGATED alert-channel builder, or ``None``.

    Gated on the alert credentials only, never on ``BACKUP_SWEEP_ENABLED``
    (#3981, #3820 D5a). Tests patch THIS name to inject a fake.

    PREFERS the hosted leg when ``tortoise.hosted_api`` is ALREADY imported:
    that leg runs the identical policy and constructor (both live in
    ``tortoise.alert_channel``) but injects the hosted module's own
    ``_backup_storage`` — the process-wide R2 singleton (#3968). The light
    default (:func:`alert_channel.light_storage`) builds a FRESH ``R2Storage``,
    and therefore a fresh boto3 client, per call: correct for the
    once-per-window alert this module dispatches, wrong for a caller that asks
    per request (``cohort_cost._alert_store`` runs on every cap-firing capture).
    In a hosted process both callers build through
    ``hosted_api._incident_alert_store``, and patching THIS function redirects
    both.

    It does not import ``tortoise.hosted_api``: this runs on the MCP stdio path
    for a dropped increment, and importing the hosted app builds the whole
    FastAPI tree (~1.7 s, ``tortoise/mcp_server.py:31-35``). When another importer
    has already loaded it, the hosted branch above answers; otherwise the light
    leg answers and ``tortoise.hosted_api`` stays out of ``sys.modules``
    (pinned by ``tests/test_operator_alert.py::test_the_light_leg_never_imports_the_hosted_app``).
    """
    ha = sys.modules.get("tortoise.hosted_api")
    if ha is not None:
        return ha._incident_alert_store()
    from tortoise import alert_channel

    return alert_channel.incident_alert_store()


def alert_unmetered_increment(lane: str, org_id: str | None,
                              error: BaseException) -> None:
    """Dispatch the ``UNMETERED_INCREMENT`` incident. Never raises.

    The entry point for a dropped increment: the reporter in ``tortoise.metering``
    and the import-guard fallbacks (``hosted_api``, ``mcp_server``, ``ask_lane``)
    call THIS, so the kind string and the detail vocabulary are written once.
    Importable without ``tortoise.metering`` — the fallbacks run when that import
    failed.
    """
    with contextlib.suppress(Exception):  # the alert must never raise
        alert_operator(UNMETERED_INCREMENT_KIND, org_id,
                       {"lane": lane, "error_type": type(error).__name__})


def alert_record_writes_lost(reason: str, cause: str | None = None) -> None:
    """Dispatch the ``RECORD_WRITES_LOST`` incident. Never raises.

    Called on the single counter writer (:func:`monitoring.record_record_write_failure`)
    the moment a refusal is classified ``lost`` — the class with no journal
    line, so nothing can replay it. Alerting at the EVENT (not by folding a
    cumulative counter at zero) is what makes the alarm both rate-shaped and
    non-resetting: a process restart clears the in-process counter but cannot
    clear the AlertStore dedup object, so the next lost write adopts the open
    incident instead of re-filing or hiding it.

    The detail is a closed, bounded vocabulary — the refusal ``reason`` token
    and the driver ``cause`` token (already ``ClassName[/SQLSTATE]`` or bounded
    class text from :func:`monitoring.record_write_failure_cause`) — because
    the incident body is durable and published. No tenant, graph, row content,
    exception message or other caller value ever reaches it.
    """
    with contextlib.suppress(Exception):  # the alert must never raise
        detail = {"reason": str(reason or "unknown")[:64]}
        if cause:
            detail["cause"] = str(cause)[:96]
        alert_operator(RECORD_WRITES_LOST_KIND, "", detail)


def alert_allowance_cap_unenforceable(dimension: str, org_id: str | None,
                                     reason: str) -> None:
    """Dispatch ``ALLOWANCE_CAP_UNENFORCEABLE`` — an armed cap that could not bind.

    The entry point for the allowance gate (#13102 P0-1): the write was SERVED and
    the cap was NOT enforced, because the dimension's meter had no usable reading.
    The kind and the detail vocabulary are written here, once, so an operator
    greps one string and the durable body cannot drift per call site.

    ⛔ ``reason`` is a MESSAGE-FREE token from the gate's own closed vocabulary
    (``read_error``, ``period_error``, ``unreported``, ``stale``, ``missing_figure``,
    ``meter_error``, ``non_reading``, ``unknown_reason``) — the incident body is durable and
    create-once, so a free-text sentence would freeze one call site's wording as
    the permanent description of the incident. It never raises: an alert must not
    turn an unenforced cap into a refused write.
    """
    with contextlib.suppress(Exception):
        alert_operator(ALLOWANCE_CAP_UNENFORCEABLE_KIND, org_id,
                       {"dimension": dimension, "reason": reason})


def alert_abuse_fault(kind: str, lane: str, subject_org: str,
                      error: BaseException, rule: str | None = None,
                      fallback: str | None = None) -> None:
    """Dispatch an abuse enforcement-path fault incident (#4872). Never raises.

    PLATFORM-SCOPED BY CONSTRUCTION: the dispatch subject is hard-coded ``""``
    (the store's canonical platform sentinel, ``ops/alerts/{kind}/_.json``), so a
    fault on the SHARED substrate — one PostgREST RPC, one schema cache, one
    ACL, one transport — is ONE incident rather than N per-org incidents. The
    org whose evaluation failed is carried in the ``detail`` as ``subject_org``;
    note it is EVIDENCE, NOT SCOPE: the body is written create-once, so only the
    first org to fault is ever recorded and a triager must not read it as the
    blast radius. The signature deliberately takes no subject argument: platform
    scope is not a call-site choice, so no caller can reintroduce per-org
    fan-out.

    A platform subject also collapses the throttle key to one, so a store fault
    affecting many orgs at once is one throttled dispatch rather than an
    alert-plane storm.

    The detail vocabulary is bounded and message-free (``lane``/``error_type``/
    ``rule``/``subject_org``/``fallback``): the incident BODY is durable and an
    exception MESSAGE is attacker-influenceable text that must never reach the
    operator channel. The exception class name is the correct amount of detail.
    """
    with contextlib.suppress(Exception):  # the alert must never raise
        alert_operator(kind, "",
                       {"lane": lane,
                        "error_type": type(error).__name__,
                        "rule": rule,
                        "subject_org": subject_org,
                        "fallback": fallback})


def alert_billing_notify_refused(org_id: str | None,
                                 event_type: str | None = None) -> None:
    """Dispatch the ``BILLING_NOTIFY_REFUSED`` incident. Never raises.

    Fired by the Stripe webhook when the #3498 offload seam REFUSED the
    billing notification (#4456): the event is already claimed, so this real
    drop is unrecoverable and must not be silent. Detail is a fixed,
    message-free vocabulary (the incident body is durable) — ``op`` names the
    seam site, ``event_type`` the Stripe event type, ``org_id`` the affected
    org; no free text.

    The incident SUBJECT is PLATFORM-SCOPED (``""``) by the #4456 plan: ONE
    Resend account serves every team, so a per-org key would file N issues for
    ONE outage (the same reason ``notify.py`` passes ``""`` for a failed
    billing send). Dedup is ``(kind, subject)``; the affected org still
    travels in the detail. The shared telemetry pool makes such a refusal
    CROSS-TENANT — one saturation refuses a notify per billing webhook for
    every tenant — so per-org keying would amplify the outage it reports.
    """
    with contextlib.suppress(Exception):  # the alert must never raise
        alert_operator(BILLING_NOTIFY_REFUSED_KIND, "",
                       {"op": "billing_notify", "event_type": event_type,
                        "org_id": org_id or "?"})


def billing_email_config() -> tuple[str, list[str], str | None] | None:
    """Resolve the Resend credentials for the billing-exhausted EMAIL leg, or ``None``.

    Resolved on the CALLER's thread, for the same reason ``alert_store`` is: this
    function is a patchable SEAM (``tests/conftest.py`` replaces it with
    ``lambda: None`` so no test can reach Resend), and resolving it inside the
    pool worker would run after the test's monkeypatch was undone.

    ``None`` means "the email leg is not configured" — a NORMAL state on a
    self-hosted install, not an error: the Telegram + GitHub-issue legs still fire.
    The return is ``(api_key, recipients, from_addr)``; ``from_addr`` is ``None``
    when neither ``BILLING_FROM_EMAIL`` nor ``RESEND_FROM_EMAIL`` is set, letting
    :func:`tortoise.provider_balance.send_resend_email` apply the shared default.
    """
    import os

    api_key = (os.environ.get("RESEND_API_KEY") or "").strip()
    recipients = [part.strip() for part
                  in (os.environ.get("BILLING_NOTIFY_TO") or "").split(",")
                  if part.strip()]
    if not api_key or not recipients:
        return None
    from_addr = ((os.environ.get("BILLING_FROM_EMAIL") or "").strip()
                 or (os.environ.get("RESEND_FROM_EMAIL") or "").strip() or None)
    return api_key, recipients, from_addr


def _billing_email_body(leg: str, detail: dict) -> tuple[str, str]:
    """The day-scoped, MESSAGE-FREE email content (subject, text).

    No exception message and no clock beyond the day: the body is durable evidence
    a human reads later, and an upstream error message is attacker-influenceable
    text. Same vocabulary as the incident ``detail`` — ``provider``,
    ``error_type``, ``status``, ``has_alternative``.
    """
    lines = [
        f"Provider leg: {leg}",
        f"error_type: {detail.get('error_type')}",
        f"status: {detail.get('status')}",
        f"has_alternative: {detail.get('has_alternative')}",
        "",
        "The provider refused on its own budget/limit (HTTP 402, or a key-limit "
        "403). This is the POST-HOC record that the cliff arrived: no threshold "
        "is implied, and nothing in this path refused a request.",
        "Triage: confirm the provider's balance and top up (see "
        "docs/ops/registry-backup-dr.md § Cohort spend cap ↔ provider credit "
        "balance), then close the GitHub issue for this kind.",
    ]
    return (f"[tortoise] provider billing exhausted ({leg})", "\n".join(lines))


def _run_billing_email(key: tuple[str, str], cfg: tuple[str, list[str], str | None],
                       leg: str, detail: dict, idempotency_key: str,
                       token: float, gen: int | None = None) -> None:
    """Send the priority email leg, then settle its latch. Never raises.

    The budget slot is taken LAZILY inside the worker (:meth:`reserve_priority_send_slot`)
    so this module never imports ``tortoise.email_notify`` — let alone
    ``tortoise.hosted_api`` — on the MCP stdio path. The slot is refunded when the
    send FAILS or when Resend answers 409 (already accepted → it did not consume a
    send on this attempt).
    """
    delivered = False
    try:
        api_key, recipients, from_addr = cfg
        from tortoise.email_notify import refund_send_slot, reserve_priority_send_slot
        from tortoise.provider_balance import send_resend_email, text_to_html

        reserved = reserve_priority_send_slot()
        if not reserved:
            # The operator's Resend kill switch is engaged: NOT delivered. The
            # event re-arms on the SHORT window (60 s) rather than the day, so a
            # switch that is lifted at 10:05 resumes paging that minute instead of
            # losing the day — and the log line below therefore repeats once a
            # minute while the switch stays engaged, which is the price of that
            # choice and is stated here so the code and this comment cannot
            # disagree (review P3).
            _logger.warning(
                "provider billing-exhausted email skipped — Resend budget kill "
                "switch is engaged (leg=%s)", leg)
            with _LOCK:
                if _INFLIGHT.get(key) == token:
                    _INFLIGHT.pop(key, None)
                    _ATTEMPT[key] = (time.monotonic(), _RETRY_WINDOW_S)
                    _ATTEMPT.move_to_end(key)
            return
        subject, text = _billing_email_body(leg, detail)
        try:
            result = send_resend_email(api_key, recipients, subject,
                                        text_to_html(text), text,
                                        from_addr=from_addr,
                                        idempotency_key=idempotency_key)
        except Exception:
            refund_send_slot()
            raise
        if isinstance(result, dict) and result.get("deduped"):
            # Resend already accepted this exact key: no slot was consumed NOW.
            refund_send_slot()
        delivered = True
    except Exception as exc:
        _logger.warning("provider billing-exhausted email failed (leg=%s): %s",
                        leg, _redact(exc))
    finally:
        with _LOCK:
            if _INFLIGHT.get(key) == token:
                _INFLIGHT.pop(key, None)
                _ATTEMPT[key] = (time.monotonic(),
                                 _BILLING_EMAIL_WINDOW_S if delivered
                                 else _RETRY_WINDOW_S)
                _ATTEMPT.move_to_end(key)
            _release_locked(gen)


def _redact(exc: BaseException) -> str:
    """Class + scrubbed message — never a raw exception text in a log."""
    try:
        from tortoise.security import redact_error_with_env

        return redact_error_with_env(
            exc, ("RESEND_API_KEY", "BILLING_NOTIFY_TO", "TELEGRAM_BOT_TOKEN"))
    except Exception:
        return type(exc).__name__


def _dispatch_billing_email(leg: str, detail: dict) -> None:
    """Admission + submit for the email leg. Never raises.

    Independent of BOTH ``alert_store()`` (the incident path returns ``None`` when
    ``DR_ISSUES_PAT`` is absent, and the email must still go out) and of
    ``alert_operator`` (its own ``suppress`` cannot swallow this leg).

    The latch is ``(leg, utc_day)`` with a full-day success window: one email per
    leg per day, which is the granularity of the fact being reported.
    """
    global _RESERVED
    cfg = billing_email_config()          # CALLER thread — see the docstring
    if cfg is None:
        return
    from datetime import UTC, datetime

    utc_day = datetime.now(UTC).strftime("%Y-%m-%d")
    key = (_BILLING_EMAIL_KEY, f"{leg}:{utc_day}")
    now = time.monotonic()
    token = now
    with _LOCK:
        if _RESERVED >= _MAX_INFLIGHT:
            # Bounded like every other dispatch: shedding a page is visible in the
            # WARNING the shared shed path logs, and never a silent no-op here.
            _log_shed(now, key[0])
            return
        if not _due_locked(key, now):
            return
        _ATTEMPT[key] = (now, _RETRY_WINDOW_S)   # provisional; the worker re-arms
        _ATTEMPT.move_to_end(key)
        gen = _GEN
        _RESERVED += 1
        _INFLIGHT[key] = token
    idempotency_key = f"provider-billing-exhausted:{leg}:{utc_day}"
    try:
        fut = _POOL.submit(_run_billing_email, key, cfg, leg, dict(detail),
                           idempotency_key, token, gen)
    except Exception:  # pool shutting down — never drop the page silently
        with _LOCK:
            if _INFLIGHT.get(key) == token:
                _INFLIGHT.pop(key, None)
            _release_locked(gen)
        _logger.warning("provider billing-exhausted email dispatch failed (leg=%s)",
                        leg)
        return
    fut.add_done_callback(lambda f: _forget(f, gen))
    with _LOCK:
        if not fut.done():
            _HANDLES[fut] = time.monotonic()


def alert_provider_billing_exhausted(provider: str, error: BaseException, *,
                                     status: int | None = None,
                                     has_alternative: bool = False) -> None:
    """Dispatch the ``PROVIDER_BILLING_EXHAUSTED`` incident. Never raises.

    The post-hoc operator record for #3873: the provider refused on its OWN
    budget/limit (402, or a key-limit 403 — ``is_billing_exhausted``), so the
    lane that was in use can no longer serve. This is the EVENT record, not a
    threshold watch: nothing here decides at what spend to warn, and a trip is
    advisory only (it must never refuse a request — the refusal already
    happened, and a second refusal path would be a spend-policy change).

    TWO INDEPENDENT LEGS, each in its own ``suppress`` (#16025):

    1. ``alert_operator`` → the GitHub issue + Telegram sink (the #3873 record);
    2. a PRIORITY Resend email to ``BILLING_NOTIFY_TO``, which fires even when
       leg 1 cannot file (``alert_store()`` is ``None`` without
       ``DR_ISSUES_PAT``) or raises. The 2026-12-12 outage taught why: the one
       channel an operator reliably reads outside the product must not depend on
       the product's own incident plumbing.

    Best-effort BY CONSTRUCTION, in two layers, because it is called from the
    LLM rotation path (``RotatingModel.complete`` and, since #16025, every
    ``RoutingModel._call``): ``alert_operator`` is already fire-and-forget, and
    the ``suppress`` below means an alert-plane failure can never change the
    request's outcome or turn a rotation into a 500.

    The SUBJECT is the serving leg's provider slug, so one incident is filed
    per exhausted leg (see ``PROVIDER_BILLING_EXHAUSTED_KIND``).
    ``has_alternative`` records whether ANOTHER lane was configured: ``False``
    means this refusal was raised (no alternative — this call's cliff), ``True``
    means the call continued on the rotation path. ``True`` does NOT mean the
    call ultimately succeeded — a later lane can refuse too.
    """
    leg = provider or "unknown"
    detail = {"provider": leg,
              "error_type": type(error).__name__,
              "status": status,
              "has_alternative": bool(has_alternative)}
    with contextlib.suppress(Exception):  # the alert must never raise
        alert_operator(PROVIDER_BILLING_EXHAUSTED_KIND, leg, dict(detail))
    with contextlib.suppress(Exception):  # a SEPARATE leg: leg 1 cannot silence it
        _dispatch_billing_email(leg, detail)


def file_operator_incident(store, kind: str, org_id: str | None, detail: dict) -> bool:
    """Open (or re-use) the incident; True iff one is ON RECORD. Never raises.

    ``open_incident_state`` — NOT ``open_incident``: that bool is True only for
    a FILED call, so a DEDUP hit (an incident IS on record) would read as "not
    on record" and re-arm the short window. ``store`` is resolved by the caller.

    The on-record rule (``outcome in {FILED, DEDUP}``) is the SHARED
    :func:`tortoise.alert_store.incident_is_on_record`, imported lazily here for
    the same reason this module avoids a top-level ``alert_store`` import (the
    MCP stdio path must not pull in the hosted app). It is defined once (#4781);
    ``hosted_api._analytics_open_incident`` routes through the same helper.
    """
    if store is None:
        return False
    try:
        from tortoise.alert_store import incident_is_on_record
        return incident_is_on_record(
            store.open_incident_state(kind, org_id or "", dict(detail)))
    except Exception:
        _logger.warning("operator incident filing failed (kind=%s)", kind,
                        exc_info=True)
        return False


def _reap_locked(now: float) -> None:
    """Drop dead handles past the stale bound — map housekeeping, not the gate.

    Does not touch ``_RESERVED``.
    """
    for f, ts in list(_HANDLES.items()):
        if now - ts > _INFLIGHT_STALE_S:
            _HANDLES.pop(f, None)


def _release_locked(gen: int | None = None) -> None:
    """Release one admission reservation (caller holds ``_LOCK``); floors at 0.

    *gen* is the generation the reservation was taken in. A release from a
    PRE-reset generation is IGNORED — ``reset_operator_alert_state_for_tests``
    already discarded that reservation, and the decrement would otherwise cancel a
    reservation a later admission is holding (see ``_GEN``).
    """
    global _RESERVED
    if gen is not None and gen != _GEN:
        return
    if _RESERVED > 0:
        _RESERVED -= 1


def _prune_locked(now: float) -> None:
    """Amortised map housekeeping — not the admission decision (see _RESERVED).

    Prunes ``_ATTEMPT`` and reaps dead handles. Does not touch ``_INFLIGHT`` or
    ``_RESERVED``.
    """
    if len(_ATTEMPT) > _PRUNE_ABOVE:
        for k, (ts, window) in list(_ATTEMPT.items()):
            if now - ts >= window:
                _ATTEMPT.pop(k, None)
        while len(_ATTEMPT) > _MAX_KEYS:
            _ATTEMPT.popitem(last=False)          # least-recently-attempted
    _reap_locked(now)


def _log_shed(now: float, kind: str) -> None:
    """Rate-limited shed warning — at most one line per ``_SHED_LOG_INTERVAL_S``.

    The shed path runs on the CALLER's path, and the bound saturates exactly during a
    sweep-scale outage, so one WARNING per dropped increment would make the alert
    mechanism amplify the storm it exists to report. The suppressed count is
    deliberately not carried: the log budget must not grow with the outage either.
    """
    global _LAST_SHED_LOG
    with _LOCK:
        if (_LAST_SHED_LOG is not None
                and now - _LAST_SHED_LOG < _SHED_LOG_INTERVAL_S):
            return
        _LAST_SHED_LOG = now
    _logger.warning("operator alert shed — dispatch queue full (kind=%s)", kind)


def _due_locked(key: tuple[str, str], now: float) -> bool:
    """Is this key due? Checks the ``_ATTEMPT`` window first; the stale-latch pop
    sits on the path that returns ``True``.
    """
    last = _ATTEMPT.get(key)
    if last is not None and now - last[0] < last[1]:
        return False                      # throttled — leave the latch alone
    started = _INFLIGHT.get(key)
    if started is not None:
        if now - started <= _INFLIGHT_STALE_S:
            return False
        _INFLIGHT.pop(key, None)          # wedged worker self-heals; an admit follows
    return True


def _run(store, key, kind, org_id, detail, token, gen=None) -> None:
    try:
        # Ownership check BEFORE the store write: a superseded attempt does not
        # spend a network call filing an incident its successor may already be
        # filing, and does not reach a store that may be tearing down. A kind paused
        # in ``ops/suppression.json`` returns ``SUPPRESSED`` with no line, by design
        # (``AlertStore.open_incident_state``). The check is repeated below because a
        # newer attempt can start while this one is in flight.
        with _LOCK:
            if _INFLIGHT.get(key) != token:
                return
        try:
            on_record = file_operator_incident(store, kind, org_id, detail)
        except Exception:
            on_record = False
        with _LOCK:
            if _INFLIGHT.get(key) != token:
                return                    # a newer attempt owns the state
            _INFLIGHT.pop(key, None)
            _ATTEMPT[key] = (time.monotonic(),
                             _ALERT_WINDOW_S if on_record else _RETRY_WINDOW_S)
            _ATTEMPT.move_to_end(key)
    finally:
        # Release the admission reservation HERE, not in the done-callback:
        # Future.set_result notifies waiters BEFORE invoking done callbacks, so a
        # callback release races the joining thread and makes `join → _RESERVED == 0`
        # flaky. `finally` runs before the future is marked done.
        with _LOCK:
            _release_locked(gen)


def _forget(fut, gen=None) -> None:
    """Drop one dispatch's handle; release its reservation if the future was
    cancelled before ``_run`` started.

    A started future releases its reservation in ``_run``'s ``finally``. The
    cancellation is logged here: a queued alert aged out of ``_HANDLES`` is not
    visible to ``_shutdown_pool``'s pending-handle count. The line states what is
    observed (cancelled before running); the cause — pool shutdown, a test's
    cancelling pool, ``cancel_futures`` — is not available here.
    """
    with _LOCK:
        _HANDLES.pop(fut, None)
        if fut.cancelled():
            _release_locked(gen)
            _logger.warning("operator alert cancelled before it ran")


def alert_operator(kind: str, org_id: str | None, detail: dict | None = None):
    """Fire-and-forget operator alert; returns the handle or None. Never raises."""
    global _SINCE_SWEEP, _RESERVED
    key = (kind, org_id or "")
    now = time.monotonic()
    shed = False
    # Initialised here only so every path below has a value; the AUTHORITATIVE
    # snapshot is taken under `_LOCK`, because a reset between this line and the
    # admission would otherwise tag a new-generation reservation as pre-reset (its
    # release would then be ignored and the budget would leak upward).
    gen = _GEN
    with _LOCK:
        _SINCE_SWEEP += 1
        if _SINCE_SWEEP >= _SWEEP_EVERY:
            _SINCE_SWEEP = 0
            _prune_locked(now)
        # The admission bound is decided here, before `_due_locked` may pop
        # `_INFLIGHT[key]`.
        if _RESERVED >= _MAX_INFLIGHT:
            # A shed is not an attempt: leave `_ATTEMPT` untouched, or a later
            # `_due_locked` would read the window this call never consumed.
            shed = True                          # bounded: shed, keep throttled
        elif not _due_locked(key, now):
            return None
        else:
            _ATTEMPT[key] = (now, _RETRY_WINDOW_S)   # provisional; _run re-arms
            _ATTEMPT.move_to_end(key)
            token = now
            gen = _GEN
            _RESERVED += 1
            _INFLIGHT[key] = token
    if shed:
        _log_shed(now, kind)
        return None
    try:
        store = alert_store()                    # CALLER thread — deterministic
    except Exception:
        store = None
    if store is None:
        with _LOCK:
            # Token-guarded: `alert_store()` ran outside the lock, so a same-key
            # dispatch may have replaced the latch in the meantime. Release our own
            # reservation.
            if _INFLIGHT.get(key) == token:
                _INFLIGHT.pop(key, None)
            _release_locked(gen)
        _logger.warning("operator alert not filed — no alert channel (kind=%s)", kind)
        return None
    try:
        fut = _POOL.submit(_run, store, key, kind, org_id, dict(detail or {}), token,
                           gen)
    except Exception:  # pool shutting down — never drop the alert silently
        with _LOCK:
            if _INFLIGHT.get(key) == token:  # token-guarded
                _INFLIGHT.pop(key, None)
            _release_locked(gen)
        _logger.warning("operator alert dispatch failed (kind=%s)", kind,
                        exc_info=True)
        return None
    # Register the settle callback before recording the handle, and record the handle
    # only while the future is unsettled (both under _LOCK).
    fut.add_done_callback(lambda f: _forget(f, gen))
    with _LOCK:
        if not fut.done():
            _HANDLES[fut] = time.monotonic()
    return fut


def join_operator_alerts(timeout: float = 5.0) -> int:
    """Wait up to *timeout* for in-flight dispatches; returns the UNSETTLED count.

    ``0`` means every tracked dispatch settled within the timeout. A handle aged past
    ``_INFLIGHT_STALE_S`` is dropped from ``_HANDLES``, so a wedged worker can be
    untracked here while still holding its pool thread and its reservation. A
    timed-out handle stays tracked. Never raises.
    """
    with _LOCK:
        handles = list(_HANDLES)
    deadline = time.monotonic() + timeout
    unsettled = 0
    for h in handles:
        try:
            h.result(max(0.0, deadline - time.monotonic()))
        except concurrent.futures.TimeoutError:
            unsettled += 1
            continue
        except Exception:
            pass
        with _LOCK:
            _HANDLES.pop(h, None)
    return unsettled


def reset_operator_alert_state_for_tests() -> None:
    """Clear ALL process-local state (test seam) — throttle, latch, bound, sweep.

    ``_RESERVED`` and ``_HANDLES`` are reset WITH the maps: a reservation left by
    a test that wedged a worker would silently shrink the budget every later test
    sees, and a stale handle would be joined (or counted) by the next test.
    ``_GEN`` is bumped in the SAME block, so a worker that outlived its own test
    cannot release a reservation this test takes afterwards: the reset discards its
    reservation, so its release must be discarded too (a worker reaped from
    ``_HANDLES`` is invisible to ``join_operator_alerts``, which is why the fixture
    cannot wait for it).
    ``_SINCE_SWEEP`` is reset so a test that pins the amortised sweep is not
    dependent on how many admissions earlier tests happened to make.
    """
    global _RESERVED, _SINCE_SWEEP, _LAST_SHED_LOG, _GEN
    with _LOCK:
        _ATTEMPT.clear()
        _INFLIGHT.clear()
        _HANDLES.clear()
        _RESERVED = 0
        _GEN += 1
        _SINCE_SWEEP = 0
        # Also the shed-log rate limit, or the first test to shed would silence the
        # warning for every later test inside _SHED_LOG_INTERVAL_S.
        _LAST_SHED_LOG = None
