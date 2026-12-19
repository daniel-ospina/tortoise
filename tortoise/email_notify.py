"""Transactional email — Resend sender for org invitations (#307).

Invitations-only (2026-08-13): key-recovery email was tied to #265 (client-side
encryption), now deferred — no customer-held keys, nothing to recover.

Design (from docs/scoping/2026-08-13-307-email-notifications-scope.md, Approach A):
- Async best-effort send: the invite email is the ONLY automated token-delivery
  path (dashboard discards the token), but a send failure must NEVER fail the
  mint — schedule via asyncio.create_task, log a redacted WARNING on failure.
- Provider-accept semantics: ``email_sent_at`` is stamped only on Resend 200
  (provider accepted) — never "delivered" (bounces happen later).
- Env-gated: RESEND_API_KEY / RESEND_FROM_EMAIL / EMAIL_LINK_BASE_URL; absent
  key → channel skipped with a once-per-process log.
- Send budget (#1138, widened #3631): Resend free tier is 100 emails/day /
  3,000/month — no single path may silently exhaust it (budget/rate 429s). We
  track an in-process estimate of sends per UTC day + month and hard-stop
  (skip + loud warning) when the env-tunable cap is reached. A slot is
  RESERVED at schedule time — closing the burst TOCTOU where N>cap concurrent
  schedules all passed the check before any provider POST completed — and
  refunded when the provider rejects/fails the POST.
  Scope: EVERY Resend send taken on this budget is counted — invite, OTP and
  the onboarding offer here, plus billing (``tortoise.notify`` reserves via
  ``reserve_send_slot``). Abuse alerts are Telegram-only (#3639) and never
  touch Resend. The counter is per-process (N replicas × cap): a global cap
  needs shared state and is deliberately out of scope (#3631).
  ⛔ ONE page-class send is DELIBERATELY outside the cap and inside the kill
  switch: ``reserve_priority_send_slot`` (#16025) is for the operator page that
  says the hosted provider credits are gone. A customer invite burst that has spent
  100/100 must not be able to starve that email — the budget exists to protect
  transactional mail from a bulk send, not to let it suppress an outage page. It
  still honours the ``day_cap == 0`` / ``month_cap == 0`` operator kill switch.
  The out-of-band balance monitor (``tortoise.provider_balance``) runs in GitHub
  Actions, in its OWN process, so its sends never touch this counter at all —
  which is exactly why the priority slot exists for the in-process path
  (``tortoise.operator_alert``'s billing-exhausted leg) rather than by exempting
  that leg from the accounting.
- Secrets never logged: ``redact_safe`` on exception paths.
"""
from __future__ import annotations

import asyncio
import html
import logging
import os
import re
import threading
from datetime import datetime, timezone

import httpx

from tortoise.incident_kinds import KIND_INVITE_SEND_FAILED
from tortoise.notify import file_incident, redact_safe
from tortoise.provider_balance import (
    DEFAULT_FROM_ADDRESS,
    RESEND_URL,
    RESEND_USER_AGENT,
)

logger = logging.getLogger(__name__)

#: The Resend CONTRACT — endpoint, sender identity and User-Agent — is DECLARED in
#: ``tortoise/provider_balance.py`` and imported here (D5, #16025): the out-of-band
#: balance monitor and this in-process sender post to the same endpoint with the
#: same identity, and separate literals are how one leg silently moves while the
#: other keeps posting to the old host (the UA in particular is the difference
#: between delivered and a Cloudflare 403/1010). The DRIVERS stay separate on
#: purpose — this one is async/httpx inside the app, that one is blocking/stdlib on
#: a bare runner — so only the contract is shared.
#: ⛔ ONE RESOLUTION DIFFERENCE, deliberate and stated so it is not "fixed" into a
#: behaviour change: ``_from_address()`` below consults RESEND_FROM_EMAIL only,
#: while ``provider_balance.send_resend_email`` also accepts BILLING_FROM_EMAIL.
#: Transactional invites/OTP/onboarding must keep the shared sender; the billing
#: leg that may want a different one is ``tortoise/notify.py``, which resolves
#: ``_from_address`` itself.

# Ops incident kind (the alert_store sink) for a failed invite DELIVERY — not
# an invite event; see notify.file_incident for the dedup contract. The VALUE is
# declared once in ``tortoise.incident_kinds`` (#4780): it is an R2 dedup key.
_INVITE_SEND_FAILED_KIND = KIND_INVITE_SEND_FAILED

# Shared concurrency cap for all sends (volume is tiny; this bounds blast radius
# if a send storms during a replay — not a rate limiter).
_send_semaphore = asyncio.Semaphore(4)

# Pending best-effort sends, drained at shutdown (hosted_api._lifespan).
_pending_email_tasks: set[asyncio.Task] = set()

_skip_logged: set[str] = set()


def _env(name: str) -> str | None:
    v = os.environ.get(name)
    return v.strip() if v and v.strip() else None


def _from_address() -> str:
    """The shared transactional sender — see the DIFFERENCE note above."""
    return _env("RESEND_FROM_EMAIL") or DEFAULT_FROM_ADDRESS


def email_link_base() -> str:
    """Email-link host — single env-driven source (#1135).

    Also the `/welcome` host (hosted_api github_callback); shared so the
    origin is configured once via EMAIL_LINK_BASE_URL.

    #11767: the default is the APP origin, 0 hops. #1135 defaulted it to
    `tortoise.premiselabs.co` because it was "also the welcome.html host", and
    that premise died with #4054: BOTH consumers are app pages today —
    `/invite-accept` (`_build_invite_link`) and `/welcome`
    (`hosted_api` github_callback) live only under
    `website/apps/dashboard/public/`. The retired host has answered 301 for
    both since #4054, and a hop on the one token-delivery path is a hop that
    can drop the token. Measured 2026-11-11: `EMAIL_LINK_BASE_URL` is NOT set
    on Fly, so this default IS production behaviour.
    """
    return _env("EMAIL_LINK_BASE_URL") or "https://app.premiselabs.co"


def _skip_channel(channel: str, secret: str | None) -> bool:
    if secret is None:
        if channel not in _skip_logged:
            _skip_logged.add(channel)
            logger.warning("email notify: %s channel skipped — secret not set", channel)
        return True
    return False


# ── Send budget (#1138) ──────────────────────────────────────────────────────
# Resend free tier: 100 emails/day, 3,000/month (budget/rate 429s beyond).
# A bulk invite blast (Team-tier bulk invite endpoint, burst of signups) must
# never silently exhaust the shared budget mid-blast. Guard = in-process
# estimate of sends per UTC day + month; when either env-tunable cap is
# reached, further sends are SKIPPED with a loud warning.
# Reservation semantics (P1 review-fix): a slot is RESERVED when the send is
# scheduled (send_invite_email) and REFUNDED if the provider rejects/fails the
# POST — counting only on provider accept left a TOCTOU where a burst of N>cap
# concurrent schedules all passed the check before any POST completed. Counters
# reset on process restart, so they bound a single process's burst — NOT an
# absolute usage meter (upgrade/usage-API monitoring is a separate concern).
# Scope (#3631): every Resend send on this budget is counted — invite, OTP,
# onboarding (all below) and billing (notify.py reserves via reserve_send_slot).
# Abuse alerts are Telegram-only (#3639) and never touch Resend.
_send_counts_day: int = 0
_send_counts_month: int = 0
_send_counts_day_period: str = ""   # "YYYY-MM-DD" UTC — day counter resets on day change
_send_counts_month_period: str = ""  # "YYYY-MM" UTC — month counter resets on month change
# Serializes check-then-reserve so the pair is atomic. All CURRENT callers
# (the schedule paths here and the billing leg in notify.py) run on the event
# loop, so it is uncontended today — it is retained as defence for any future
# off-loop caller, and it never wraps the network POST (#3631).
_budget_lock = threading.Lock()


def _budget_limit(env_name: str, default: int) -> int:
    raw = _env(env_name)
    if raw is None:
        return default
    try:
        value = int(raw)
    except ValueError:
        logger.warning("email notify: invalid %s=%r — using default %s", env_name, raw, default)
        return default
    if value < 0:
        # int(-1) → max(0,-1) → 0 would be a SILENT kill switch; fall back loud.
        logger.warning("email notify: negative %s=%r — using default %s", env_name, raw, default)
        return default
    return value


def _reset_budget_if_new_period() -> None:
    # Day and month counters roll over independently: the month counter must
    # ACCUMULATE across days (it is the 3,000/month free-tier guard) and only
    # reset at month change — resetting it at every day rollover would make it
    # equal the day counter and the monthly guard dead (#1138 review-fix).
    global _send_counts_day, _send_counts_month
    global _send_counts_day_period, _send_counts_month_period
    now = datetime.now(timezone.utc)  # noqa: UP017
    day = now.strftime("%Y-%m-%d")
    month = now.strftime("%Y-%m")
    if day != _send_counts_day_period:
        _send_counts_day = 0
        _send_counts_day_period = day
    if month != _send_counts_month_period:
        _send_counts_month = 0
        _send_counts_month_period = month


def _budget_exceeded() -> tuple[bool, str | None]:
    """(True, reason) when the estimated daily/monthly send budget is spent."""
    _reset_budget_if_new_period()
    day_cap = _budget_limit("RESEND_SEND_BUDGET_DAILY", 100)
    month_cap = _budget_limit("RESEND_SEND_BUDGET_MONTHLY", 3000)
    if _send_counts_day >= day_cap:
        return True, f"daily budget reached ({_send_counts_day}/{day_cap}, RESEND_SEND_BUDGET_DAILY)"
    if _send_counts_month >= month_cap:
        return True, f"monthly budget reached ({_send_counts_month}/{month_cap}, RESEND_SEND_BUDGET_MONTHLY)"
    return False, None


def _reserve_send() -> None:
    """Reserve one budget slot at schedule time (#1138 P1 review-fix).

    The guard must count a send when it is SCHEDULED, not when the provider
    POST completes — otherwise a burst of N>cap concurrent schedules passes
    the check before any POST finishes (TOCTOU) and every one goes out. The
    reservation is rolled back by :func:`_refund_send` on provider failure.
    """
    _reset_budget_if_new_period()
    global _send_counts_day, _send_counts_month
    _send_counts_day += 1
    _send_counts_month += 1


def _refund_send() -> None:
    """Roll back a reserved slot after the provider rejected/failed the POST.

    Clamped at 0: a period rollover between reserve and refund (e.g. 23:59:59.9
    → 00:00:00.1) already reset the counters — never decrement below zero.
    """
    global _send_counts_day, _send_counts_month
    _send_counts_day = max(0, _send_counts_day - 1)
    _send_counts_month = max(0, _send_counts_month - 1)


def reserve_send_slot() -> str | None:
    """Atomically check + reserve one shared Resend budget slot (#3631).

    The single entry point for a NORMAL (budgeted) Resend sender outside this
    module (billing email, ``tortoise.notify``). Returns ``None`` when a slot was
    reserved, else the exhausted-budget reason for the caller to log. The
    check-then-reserve pair is held under a lock so it stays atomic if a
    caller ever runs off the event loop; it never wraps the POST itself.

    A page-class send takes :func:`reserve_priority_send_slot` instead — see its
    docstring for why the budget must not be able to suppress an outage page.
    """
    with _budget_lock:
        exceeded, reason = _budget_exceeded()
        if exceeded:
            return reason
        _reserve_send()
        return None


def reserve_priority_send_slot() -> bool:
    """Reserve a slot BYPASSING the caps but honouring the kill switch (#16025).

    Purpose-built for the operator page that says the hosted provider's credits are
    spent. The 100/day budget exists to stop a bulk INVITE blast from eating the
    transactional allowance; letting that same allowance suppress the email that
    says production cannot serve would be the budget defeating its own reason.
    So the caps are bypassed — while the counters are still INCREMENTED, which is
    the honest half: the send really was a send, and a later ``_budget_exceeded``
    reading must see it (the cap is not a lie).

    The operator KILL SWITCH is still honoured: ``RESEND_SEND_BUDGET_DAILY=0`` or
    ``RESEND_SEND_BUDGET_MONTHLY=0`` means "send no Resend email", and a page that
    ignored that would be unkillable. Returns ``True`` when a slot was reserved,
    ``False`` when the kill switch refused it — the caller must NOT send on
    ``False``, and must ``refund_send_slot()`` if its own send then fails.
    """
    with _budget_lock:
        # Resolve the caps INSIDE the lock: `_reset_budget_if_new_period` mutates
        # the counters, and reading the caps first would let a period rollover
        # land between the two.
        _reset_budget_if_new_period()
        day_cap = _budget_limit("RESEND_SEND_BUDGET_DAILY", 100)
        month_cap = _budget_limit("RESEND_SEND_BUDGET_MONTHLY", 3000)
        if day_cap == 0 or month_cap == 0:
            logger.warning(
                "email notify: priority send REFUSED — the Resend budget kill "
                "switch is engaged (daily=%s monthly=%s)", day_cap, month_cap)
            return False
        _reserve_send()
        return True


def refund_send_slot() -> None:
    """Return a slot reserved by :func:`reserve_send_slot` after a provider
    reject/failure. NEVER raises."""
    with _budget_lock:
        _refund_send()


# ── Templates ────────────────────────────────────────────────────────────────


def _invite_html(org_name: str, role: str, link: str) -> str:
    tn = html.escape(org_name)
    rl = html.escape(role)
    lk = html.escape(link, quote=True)
    return f"""\
<div style="background:#060b14;padding:32px 16px;font-family:Helvetica,Arial,sans-serif;">
  <div style="max-width:480px;margin:0 auto;background:#0d1a2d;border:1px solid #1e293b;border-radius:12px;padding:28px;">
    <h2 style="color:#e2e8f0;margin:0 0 8px;">You're invited to {tn}</h2>
    <p style="color:#94a3b8;font-size:14px;margin:0 0 20px;">You've been invited to join the org's memory graph in Tortoise as <strong style="color:#cbd5e1;">{rl}</strong>.</p>
    <a href="{lk}" style="display:inline-block;background:#06b6d4;color:#04121a;text-decoration:none;font-weight:600;padding:12px 24px;border-radius:8px;">Accept invitation</a>
    <p style="color:#64748b;font-size:12px;margin:24px 0 0;">This invitation expires in 7 days and can only be used once. If you weren't expecting this, you can ignore it.</p>
  </div>
</div>"""


def _invite_text(org_name: str, role: str, link: str) -> str:
    return (
        f"You're invited to {org_name}\n\n"
        f"You've been invited to join the team's memory graph in Tortoise as {role}.\n\n"
        f"Accept: {link}\n\n"
        "This invitation expires in 7 days and can only be used once."
    )


# ── Low-level send ───────────────────────────────────────────────────────────


def _is_transient(err: Exception) -> bool:
    """429/408/5xx/timeout/network are transient; 4xx are permanent."""
    if isinstance(err, httpx.TimeoutException):
        return True
    if isinstance(err, httpx.HTTPStatusError):
        return err.response.status_code in (408, 429) or err.response.status_code >= 500
    return isinstance(err, (httpx.NetworkError, httpx.TransportError))


async def _send_resend(to: str, subject: str, html_body: str, text_body: str,
                       idempotency_key: str | None = None,
                       from_addr: str | None = None,
                       timeout: float = 15.0) -> dict:
    """POST to Resend /emails. Raises on failure (caller decides retry).

    ``from_addr`` defaults to the shared RESEND_FROM_EMAIL sender — the
    onboarding profile (#2406) passes daniel@premiselabs.co explicitly.
    """
    api_key = _env("RESEND_API_KEY")
    if api_key is None:
        raise RuntimeError("RESEND_API_KEY not set")

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "User-Agent": RESEND_USER_AGENT,
    }
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key

    payload = {
        "from": from_addr or _from_address(),
        "to": [to],
        "subject": subject,
        "html": html_body,
        "text": text_body,
    }

    async with _send_semaphore:  # noqa: SIM117
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.post(RESEND_URL, headers=headers, json=payload)
            resp.raise_for_status()
            # #1138: budget slot was already RESERVED at schedule time in
            # send_invite_email (P1 TOCTOU fix); on failure the caller refunds.
            return resp.json()


def _build_invite_link(token: str) -> str:
    # #11767: extensionless — the terminal form ON the app origin. Measured
    # 2026-11-11: `app.premiselabs.co/invite-accept.html` answers 308 to
    # `/invite-accept`, so emitting the `.html` form would keep the one hop
    # this flip exists to remove (query preserved, so it was lossless — just
    # slower, and on the only token-delivery path).
    return f"{email_link_base()}/invite-accept?token={token}"


async def _send_invite_attempt(invitee_email: str, org_name: str, role: str,
                               token: str, invitation_id: str,
                               on_sent) -> None:
    """One attempt + one 0.5s retry on transient-only. Never raises."""
    link = _build_invite_link(token)
    subject = f"You're invited to {org_name}"
    for attempt in (0, 1):
        try:
            result = await _send_resend(
                invitee_email, subject,
                _invite_html(org_name, role, link),
                _invite_text(org_name, role, link),
                idempotency_key=f"invite:{invitation_id}",
            )
            message_id = (result or {}).get("id")
            try:
                if callable(on_sent):
                    on_sent(message_id)
            except Exception:  # noqa: BLE001, RUF100
                logger.warning("email notify: on_sent callback failed for invite %s", invitation_id)
            logger.info("email notify: invite email accepted by provider (invite %s, msg %s)",
                        invitation_id, message_id)
            return
        except Exception as e:  # noqa: BLE001, RUF100
            last_err = e
            if attempt == 0 and _is_transient(e):
                await asyncio.sleep(0.5)
                continue
            break
    logger.warning("email notify: invite email failed for %s (%s)",
                   invitation_id, redact_safe(last_err))
    refund_send_slot()  # #1138 P1: provider rejected/failed the POST — free the slot
    # Ops incident (GH issue + Telegram) — the invite is the ONLY automated
    # token-delivery path (the dashboard discards the token), so a provider
    # failure means the invitee never receives a way in, and before this it was
    # visible only in a log line. Platform subject ("") on purpose: the Resend
    # account is shared across teams, so keying by team would file one issue per
    # affected team for a single outage. Dedup keeps repeats to one issue.
    file_incident(_INVITE_SEND_FAILED_KIND, "", {
        "invitation_id": invitation_id,
        "error": redact_safe(last_err),
    })


def send_invite_email(org_name: str, invitee_email: str, role: str,
                      token: str, invitation_id: str, on_sent=None) -> None:
    """Schedule the invite email best-effort (async). NEVER raises.

    Caller passes the plaintext invite token ONCE (hash-only at rest). The
    task is tracked in ``_pending_email_tasks`` for shutdown drain.
    """
    api_key = _env("RESEND_API_KEY")
    if _skip_channel("resend", api_key):
        return

    # #1138/#3631: hard-stop before scheduling when the shared send budget is
    # exhausted — a bulk blast must never silently 429 past the free-tier cap.
    # Skip loud. A slot is RESERVED here (synchronously, before create_task),
    # closing the TOCTOU where N>cap concurrent schedules all passed the check
    # before any provider POST completed; refund_send_slot() gives it back on
    # failure.
    reason = reserve_send_slot()
    if reason is not None:
        logger.warning(
            "email notify: invite email for %s (%s) SKIPPED — send budget exhausted (%s)",
            invitation_id, invitee_email, reason,
        )
        return

    task = asyncio.create_task(
        _send_invite_attempt(invitee_email, org_name, role, token, invitation_id, on_sent)
    )
    _pending_email_tasks.add(task)
    task.add_done_callback(_pending_email_tasks.discard)


# ── OTP proof-of-control email (W7 #2003, invite fusion) ────────────────────
# The mismatch-override accept paths (fuse / accept-with-mismatch) require
# proof-of-control of the INVITEE email: a 6-digit code is emailed to the
# invite address and verified before either override executes. The code is
# NEVER returned by the API — the mailbox is the only channel (the invite
# email itself is the same posture). Best-effort + budget-guarded like the
# invite email; monkeypatched wholesale in tests (see
# tests/test_invite_fusion_http.py).


def _otp_html(org_name: str, code: str) -> str:
    tn = html.escape(org_name)
    return f"""\
<div style="background:#060b14;padding:32px 16px;font-family:Helvetica,Arial,sans-serif;">
  <div style="max-width:480px;margin:0 auto;background:#0d1a2d;border:1px solid #1e293b;border-radius:12px;padding:28px;">
    <h2 style="color:#e2e8f0;margin:0 0 8px;">Verify your email for {tn}</h2>
    <p style="color:#94a3b8;font-size:14px;margin:0 0 20px;">Enter this code to confirm you control the invited email address. It expires in 10 minutes and can only be used once.</p>
    <div style="background:#0d1a2d;border:1px solid #1e293b;border-radius:8px;padding:20px;text-align:center;font-size:28px;letter-spacing:8px;color:#06b6d4;font-weight:700;">{code}</div>
    <p style="color:#64748b;font-size:12px;margin:24px 0 0;">If you weren't expecting this, you can ignore it.</p>
  </div>
</div>"""


def _otp_text(org_name: str, code: str) -> str:
    return (
        f"Your verification code for {org_name} is: {code}\n\n"
        "It expires in 10 minutes and can only be used once."
    )


async def _send_otp_attempt(invitee_email: str, org_name: str, code: str,
                            on_sent) -> None:
    """One attempt + one 0.5s retry on transient-only. Never raises."""
    subject = f"Your {org_name} verification code"
    for attempt in (0, 1):
        try:
            result = await _send_resend(
                invitee_email, subject,
                _otp_html(org_name, code),
                _otp_text(org_name, code),
            )
            message_id = (result or {}).get("id")
            try:
                if callable(on_sent):
                    on_sent(message_id)
            except Exception:  # noqa: BLE001, RUF100
                logger.warning("email notify: on_sent callback failed for OTP to %s", invitee_email)
            logger.info("email notify: OTP email accepted by provider (%s, msg %s)",
                        invitee_email, message_id)
            return
        except Exception as e:  # noqa: BLE001, RUF100
            last_err = e
            if attempt == 0 and _is_transient(e):
                await asyncio.sleep(0.5)
                continue
            break
    logger.warning("email notify: OTP email failed for %s (%s)",
                   invitee_email, redact_safe(last_err))
    refund_send_slot()  # #1138: provider rejected/failed the POST — free the slot


def send_otp_email(org_name: str, invitee_email: str, code: str,
                   on_sent=None) -> None:
    """Schedule the OTP proof-of-control email best-effort (async). NEVER
    raises. Mirrors send_invite_email's budget reserve/refund posture."""
    api_key = _env("RESEND_API_KEY")
    if _skip_channel("resend", api_key):
        return

    reason = reserve_send_slot()
    if reason is not None:
        logger.warning(
            "email notify: OTP email for %s SKIPPED — send budget exhausted (%s)",
            invitee_email, reason,
        )
        return

    task = asyncio.create_task(
        _send_otp_attempt(invitee_email, org_name, code, on_sent)
    )
    _pending_email_tasks.add(task)
    task.add_done_callback(_pending_email_tasks.discard)


# ── Onboarding-call offer email (#2406) ────────────────────────────────────
# Sent ONCE per NEW hosted human signup: the tenant-provision edge function
# fires POST /internal/onboarding-email right after first-org provisioning
# (see docs/scoping/2026-09-06-2406-onboarding-call-email.md), and the caller
# AWAITS this send, stamping teams.onboarding_email_sent_at only on provider
# accept — so delivery is exactly-once for every in-band path (marker read
# gate + in-process in-flight gate in the endpoint + provider Idempotency-Key).
# Unlike the invite/OTP emails this profile is never backgrounded: the stamp
# happens in the SAME request as the awaited send (no crash window that could
# double-fire from the edge function's +2s retry). NEVER raises.

# Issue copy is verbatim; the subject line is not pinned by the issue —
# ops-tweakable constant, flagged in the PR (#2406 open question 1).
ONBOARDING_SUBJECT = "Let's get you set up with Tortoise"
# EXACT booking URL — the earlier `...onbaording-call` typo is WRONG (#2406).
ONBOARDING_BOOK_URL = "https://cal.com/danielospina/tortoise-onboarding-call"
ONBOARDING_FROM_DEFAULT = "daniel@premiselabs.co"


# Best-effort greeting vocabulary. display_name is USER-ASSERTED OAuth
# metadata (any JWT holder can set it via supabase.auth.updateUser; providers
# do not populate it uniformly), so the greeting is COSMETIC-ONLY copy — never
# load-bearing (#2406 §Personalization). Algorithm (see the scope doc):
#   1. display_name first whitespace token passing the name-shape predicate;
#   2. else the email local-part's first [-_.+ ]-segment passing the name-shape
#      predicate AND not a role-mailbox word (info@acme.com + org 'acme' →
#      'Acme'); GitHub numeric-relay segments ("123456789+…") fail the letters
#      test → org fallback;
#   3. else the org token's first letter-run (title-cased-ish);
#   4. else 'there'.
_ROLE_MAILBOX_RE = re.compile(
    r"^(?:info|hello|admin|support|contact|sales|billing|office|noreply|"
    r"no[-_]?reply|no|mailbox|postmaster|team)$",
    re.IGNORECASE,
)
#: #16812: a letter token may carry internal apostrophes (straight, curly,
#: modifier letter apostrophe) and hyphens — D'Angelo, Jean-Luc, O'Hara — but
#: no leading/trailing/doubled separators.
_NAME_TOKEN_SCAN_RE = re.compile(
    r"[^\W\d_]+(?:['\u2018\u2019\u02bc-][^\W\d_]+)*")


def _is_role_mailbox(token: str) -> bool:
    """True when *token* (or a hyphen-separated segment of it) is a role
    mailbox word (`support`, `info`, `no-reply`, `support-team`, …)."""
    if _ROLE_MAILBOX_RE.fullmatch(token):
        return True
    if "-" in token:
        return any(_ROLE_MAILBOX_RE.fullmatch(part)
                   for part in token.split("-") if part)
    return False


def _name_shape_ok(token: str) -> bool:
    """A plausible first-name token: 2–24 chars of Unicode letters with
    optional internal apostrophes/hyphens (slug handles / numeric relay
    prefixes fall through)."""
    return 2 <= len(token) <= 24 and bool(_NAME_TOKEN_SCAN_RE.fullmatch(token))


def _capitalize_first(token: str) -> str:
    """Capitalize the first letter and any letter after an internal apostrophe
    or hyphen; inner case preserved (O'hara → O'Hara, jean-luc → Jean-Luc)."""
    if not token:
        return ""
    out: list[str] = []
    cap_next = True
    for ch in token:
        if ch in "'\u2018\u2019\u02bc-":
            out.append(ch)
            cap_next = True
        elif cap_next:
            out.append(ch.upper())
            cap_next = False
        else:
            out.append(ch)
    return "".join(out)


def _onboarding_greeting_name(display_name: str | None,
                              email: str | None,
                              org_name: str | None) -> str:
    """Best-effort 'Hey [name]' personalization. Never raises."""
    if isinstance(display_name, str) and display_name.strip():
        for token in display_name.split():
            if _name_shape_ok(token):
                return _capitalize_first(token)
    if isinstance(email, str) and email.strip():
        local = email.split("@", 1)[0] if "@" in email else email
        # #16812: keep internal hyphens in the first segment so jean-luc@
        # yields Jean-luc; role mailboxes like no-reply are still filtered by
        # _ROLE_MAILBOX_RE below.
        first = re.split(r"[_.+\s]+", local, maxsplit=1)[0] if local else ""
        if _name_shape_ok(first) and not _is_role_mailbox(first):
            return _capitalize_first(first)
    if isinstance(org_name, str) and org_name.strip():
        m = _NAME_TOKEN_SCAN_RE.search(org_name)
        if m and _name_shape_ok(m.group(0)):
            return _capitalize_first(m.group(0))
    return "there"


# Verbatim copy from issue #2406 — paragraphs kept faithful in both bodies.
def _onboarding_html(greeting: str, link: str) -> str:
    name = html.escape(greeting)
    lk = html.escape(link, quote=True)
    return f"""\
<div style="background:#060b14;padding:32px 16px;font-family:Helvetica,Arial,sans-serif;">
  <div style="max-width:480px;margin:0 auto;background:#0d1a2d;border:1px solid #1e293b;border-radius:12px;padding:28px;">
    <p style="color:#e2e8f0;font-size:16px;margin:0 0 16px;">Hey {name}</p>
    <p style="color:#94a3b8;font-size:14px;margin:0 0 16px;">We like to meet and help our users. If you'd like help strategising how to use Tortoise, onboarding, or otherwise a soundboard to discuss your usecase and how to make it better, just book a call <a href="{lk}" style="color:#06b6d4;">{lk}</a></p>
    <p style="color:#e2e8f0;font-size:14px;margin:0 0 4px;">Much love</p>
    <p style="color:#e2e8f0;font-size:14px;margin:0;">Daniel</p>
  </div>
</div>"""


def _onboarding_text(greeting: str, link: str) -> str:
    return (
        f"Hey {greeting}\n\n"
        "We like to meet and help our users. If you'd like help strategising "
        "how to use Tortoise, onboarding, or otherwise a soundboard to discuss "
        f"your usecase and how to make it better, just book a call {link}\n\n"
        "Much love\n"
        "Daniel"
    )


def _onboarding_from() -> str:
    return _env("RESEND_ONBOARDING_FROM_EMAIL") or ONBOARDING_FROM_DEFAULT


async def _send_rendered(to: str, subject: str, html_body: str, text_body: str,
                         *, idempotency_key: str, label: str,
                         from_addr: str | None = None,
                         timeout: float = 15.0) -> dict:
    """THE send posture, in one place: one POST, one 0.5s transient retry, and a
    refunded budget slot on failure. Never raises.

    ⛔ Shared, not copied (#14038 review, P3). The onboarding offer and the
    capacity notice carried the same 25-line body, differing only in copy,
    sender, timeout and label — so the next fix to the #1138 reserve/refund rule
    or to the retry predicate would have landed in one and not the other, and the
    notice path three months from now would double-spend a slot on exactly the
    failure the other half had learned to refund.
    """
    last_err: Exception | None = None
    for attempt in (0, 1):
        try:
            result = await _send_resend(
                to, subject, html_body, text_body,
                idempotency_key=idempotency_key, from_addr=from_addr,
                timeout=timeout)
            message_id = (result or {}).get("id")
            logger.info("email notify: %s accepted by provider (msg %s)",
                        label, message_id)
            return {"status": "sent", "message_id": message_id}
        except Exception as e:  # noqa: BLE001, RUF100
            last_err = e
            if attempt == 0 and _is_transient(e):
                await asyncio.sleep(0.5)
                continue
            break
    logger.warning("email notify: %s failed (%s)",
                   label, redact_safe(last_err))
    refund_send_slot()  # #1138: provider rejected/failed the POST — free the slot
    return {"status": "failed"}


async def _send_onboarding_attempt(email: str, greeting: str,
                                   org_id: str) -> dict:
    """The onboarding offer's render + send, through the shared posture."""
    return await _send_rendered(
        email, ONBOARDING_SUBJECT,
        _onboarding_html(greeting, ONBOARDING_BOOK_URL),
        _onboarding_text(greeting, ONBOARDING_BOOK_URL),
        idempotency_key=f"onboarding:{org_id}",
        label=f"onboarding offer (team {org_id})",
        from_addr=_onboarding_from(),
        # Awaited inside the provisioning request — bounded so a slow provider
        # can never stretch the edge fn's retry deadline.
        timeout=3.0)


async def send_onboarding_offer_email(email: str,
                                      display_name: str | None,
                                      org_name: str | None,
                                      org_id: str) -> dict:
    """Send (AWAITED) the one-time onboarding-call offer email (#2406).

    Returns ``{"status": "sent", "message_id"}`` on provider accept,
    ``{"status": "skipped"}`` (channel unconfigured / budget exhausted) or
    ``{"status": "failed"}`` (provider rejected after one 0.5s transient
    retry). NEVER raises — the caller (POST /internal/onboarding-email)
    stamps ``teams.onboarding_email_sent_at`` ONLY on ``sent``, so a skipped/
    failed send leaves the marker unset and stays retryable.
    """
    api_key = _env("RESEND_API_KEY")
    if _skip_channel("resend-onboarding", api_key):
        return {"status": "skipped"}

    # #1138/#3631: hard-stop before sending when the shared send budget is
    # exhausted (same reserve/refund posture as the invite/OTP paths).
    reason = reserve_send_slot()
    if reason is not None:
        logger.warning(
            "email notify: onboarding offer for team %s SKIPPED — send budget "
            "exhausted (%s)", org_id, reason)
        return {"status": "skipped"}

    greeting = _onboarding_greeting_name(display_name, email, org_name)
    return await _send_onboarding_attempt(email, greeting, org_id)


# ── Shared sender for a caller that owns its own copy (#13998) ─────────────
# The capacity notices (`tortoise.capacity_notice`) render their own approved
# copy and own their own ledger; they must NOT open a second Resend path. This
# is the one send primitive they use, and it carries the same posture as the
# onboarding profile above: the shared budget slot is reserved before the POST
# and refunded on a failed one, one 0.5s transient retry, an Idempotency-Key so
# a replay collapses at the provider, and secrets are redacted in every log.
async def send_notice_email(to: str, subject: str, html_body: str,
                            text_body: str, *, idempotency_key: str,
                            label: str = "notice",
                            timeout: float = 15.0) -> dict:
    """Send (AWAITED) one rendered transactional email. NEVER raises.

    Returns ``{"status": "sent", "message_id": …}`` on provider accept,
    ``{"status": "skipped", "reason": …}`` (channel unconfigured, or the shared
    send budget is spent) or ``{"status": "failed"}`` (provider rejected after
    one 0.5s transient retry).

    AWAITED, not backgrounded: the caller stamps its own durable marker on
    ``sent`` (send-then-stamp), so an unawaited send would stamp a marker for a
    delivery that may never have happened.
    """
    api_key = _env("RESEND_API_KEY")
    if _skip_channel("resend", api_key):
        return {"status": "skipped", "reason": "channel-unconfigured"}
    reason = reserve_send_slot()
    if reason is not None:
        # ⛔ NO RECIPIENT ADDRESS IN THIS LINE EITHER: it is the third arm of the
        # same posture (accept, fail, skip), and the first two were already
        # stripped of it — the mailbox CLASS is named by the notice's rung logs,
        # which say "which rung", never "which mailbox" (#14038 review, P2).
        logger.warning(
            "email notify: %s SKIPPED — send budget exhausted (%s)",
            label, reason)
        return {"status": "skipped", "reason": reason}
    return await _send_rendered(
        to, subject, html_body, text_body, idempotency_key=idempotency_key,
        label=f"{label} email", timeout=timeout)


def recipient_first_name(display_name: str | None, email: str | None,
                         org_name: str | None) -> str:
    """Public name for the #2406 greeting heuristic (cosmetic-only).

    Exposed because a second caller now needs the SAME heuristic: the capacity
    notices greet an account's billing email, which is a mailbox — "Hi Info"
    reads worse than "Hi there", and a second implementation of the fallback is
    how two emails from one product start greeting the same person differently.
    """
    return _onboarding_greeting_name(display_name, email, org_name)


async def drain_pending_sends(timeout: float = 2.0) -> None:
    """Await in-flight best-effort sends (shutdown). Never raises."""
    if not _pending_email_tasks:
        return
    done, pending = await asyncio.wait(_pending_email_tasks, timeout=timeout)  # noqa: RUF059
    for t in pending:
        t.cancel()
