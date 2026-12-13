"""Out-of-band provider balance monitor (#16025, #16060).

WHY THIS EXISTS
---------------
Hosted Tortoise's primary LLM provider is DeepSeek, and nothing in the repo could
see the credit balance: the only bound on aggregate spend was the cliff itself.
On 2026-12-12 a hosted customer learned we had run out of credit before we did.
This module is the missing pre-depletion observer — it polls
``GET https://api.deepseek.com/user/balance`` and pages an operator over BOTH
channels the fleet already has (Telegram, and Resend email) as the remaining
balance crosses descending tiers.

THE SECOND PROVIDER — THE BACKUP KEY (#16060)
---------------------------------------------
DeepSeek is not the only way hosted traffic can run dry: OpenRouter is the
automatic backup when DeepSeek refuses on billing exhaustion (#16050), and its
own key carries a key-level allowance. So ``--provider openrouter`` polls
``GET https://openrouter.ai/api/v1/key`` with the EXISTING inference key — no
management credential, and account-wide credits are deliberately out of scope
(owner decision, 2026-12-13). The tiers are the same $100 warning / $50 urgent /
$0 critical LINE, but they measure **remaining key allowance** (``limit_remaining``)
and the pages say so, because that figure is not the prepaid account balance.
Everything else — the ratchet, the channel retries, the private state object, the
idempotency keys, the drill — is the same monitor with ``provider`` threaded
through, and each provider gets its own ``ops/provider-balance/<provider>.json``
so neither poll can read, suppress or re-arm the other's memory.

An UNLIMITED key (``limit`` and ``limit_remaining`` both null) is HEALTHY: it never
breaches a tier, is reported as ``unlimited`` in the public summary, and pages
nothing. A finite ``limit`` with a null ``limit_remaining`` is the opposite — an
inconsistent body whose cap is missing — and is refused loudly rather than read as
"unlimited", because disarming the monitor is the one outcome the owner decision
rules out.

WHERE IT RUNS (and why not in the app)
--------------------------------------
As a scheduled GitHub Actions workflow (``.github/workflows/provider-balance-watch.yml``),
NOT a background task inside the Fly app: a monitor inside the process it monitors
is blind to exactly the failures that matter (a crash-loop, an OOM, a machine
that is not serving at all — the same reasoning that produced
``availability-watchdog.yml``). A different failure domain is the entire point.

WHAT IS DELIBERATELY *NOT* HERE
-------------------------------
* No database, no SDK, no ``hosted_api``: this must run under a bare
  ``python3 -m tortoise.provider_balance`` on a stock GitHub runner, so the only
  imports are the standard library plus three dependency-free ``tortoise``
  modules (``security``, ``env_truthy``, ``telegram_push``).
* No incident KIND: the state lives in a private R2 object per provider
  (``ops/provider-balance/<provider>.json``), each with exactly one writer. A
  threshold crossing is an operator page, not a durable GitHub incident — and the
  public-repo incident body would publish our balance history.
* No spend policy. The tier values are WARNINGS, never refusals; nothing here can
  refuse a request.

THE STATE MACHINE (per-tier ratchet, with hysteresis)
-----------------------------------------------------
Tiers are ``warn_100`` (balance < $100), ``urgent_50`` (< $50) and ``critical_0``
(<= $0, or ``is_available == false``). Each tier latches INDEPENDENTLY:

* **Level-triggered cold start** — with no state, a balance of $40 (or $0) pages
  the DEEPEST breached tier immediately. A brand-new monitor must not wait for a
  crossing it never saw.
* **Jump-skip** — a drop from $150 straight to $40 pages ``urgent_50`` only; the
  shallower ``warn_100`` is marked superseded rather than fired late. The
  operator gets the tier that matters, not a burst of stale ones.
* **Dedup** — a latched tier never re-pages while the balance stays inside it.
* **Per-tier re-arm** — a latched tier clears when the balance is back above
  ``threshold + DEEPSEEK_REARM_HYSTERESIS_USD`` (``critical_0``: strictly above
  the hysteresis, so a $5 cushion is not "recovered"). Tiers clear INDEPENDENTLY,
  so a partial top-up (``$0 → $99.80``) does not produce a spurious ``warn_100``
  page for a tier that was already superseded.
* **Channel independence** — Telegram and email each carry a ``sent`` bit. A tier
  latches when AT LEAST ONE channel delivered, and a partial failure retries ONLY
  the channel that did not. The retry keeps the FROZEN amount and the same
  episode-scoped idempotency key, while its wording marks that amount as a past
  reading (a present-tense figure can be false by then); a body that drifted from
  an already-accepted send comes back as Resend 409, which is read as delivered.
  Retries are throttled to :data:`MAX_CHANNEL_ATTEMPTS` consecutive polls and then
  one probe per :data:`ABANDONED_REPROBE_EVERY`, so a broken leg neither burns a
  request every poll for ever nor gets buried: a repair is noticed within hours.

EVERY FAILURE MODE IS LOUD
---------------------------
A monitor that silently skips is worse than none: it converts "we do not know" into
"we checked". So:

* a provider fetch/parse failure increments a persisted ``consecutive_failures``
  and, at 3 (or immediately on 401/403 or a missing key) + a 6 h cooldown, pages
  the same two channels; it always exits non-zero and auto-clears on recovery;
* an R2 outage is NEVER read as empty state (that would re-page every tier from
  scratch). The balance is still polled; a critical balance still pages both
  channels, a lower tier sends a day-scoped email, and the run exits non-zero;
* zero configured alert channels in a non-dry run is a non-zero exit, not a quiet
  success;
* a Resend 429 is classified (``daily_quota_exceeded`` / ``monthly_quota_exceeded``
  are not retryable; ``rate_limit_exceeded`` gets exactly one bounded retry), and
  every error text is scrubbed of the credentials and the recipients before it
  can reach a PUBLIC GitHub Actions log.

Public stdout carries metadata only — status, tier names, channel states. Never a
balance figure, never an email address (see :func:`public_summary`).

STATED RESIDUAL — nothing that needs the store can dedupe without it
--------------------------------------------------------------------
The ratchet, the monitor-error cooldown and the degraded-arm's "already paged"
memory all live in the same R2 object. When that object is unreachable there is
nowhere to record anything, and each poll is a fresh process, so: the blindness
page repeats each poll, and so does a CRITICAL degraded page on TELEGRAM (48 a day
at a 30-minute cadence). That is deliberate rather than overlooked — the
alternative is a page that decides it has already said something it could not
remember saying, which is the silent-skip class this module exists to remove — and
it is bounded where it can be: the EMAIL leg of both arms is deduped for 24 h by
Resend's own idempotency cache (its keys are day-scoped), and a NON-critical
degraded tier does not page Telegram at all.
"""
from __future__ import annotations

import argparse
import contextlib
import copy
import dataclasses
import datetime
import decimal
import hashlib
import hmac
import http.client
import json
import logging
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from decimal import Decimal
from typing import Protocol

from tortoise.env_truthy import env_flag
from tortoise.security import redact_env_secrets, redact_for_publication
from tortoise.telegram_push import USER_AGENT, send_message

logger = logging.getLogger(__name__)

# ── Shared vendor contract (ONE home — declared here, imported by the app) ────
# ``tortoise/email_notify.py`` (async, httpx) and ``tortoise/notify.py`` (billing)
# send the same message to the same endpoint. They keep their DRIVERS (the app's
# sends are async and inside the process; this one is blocking and dependency-free)
# but the CONTRACT is declared once, here, and imported by both — so a change to
# the endpoint, the sender identity or the UA cannot leave one leg behind.
RESEND_URL = "https://api.resend.com/emails"
DEFAULT_FROM_ADDRESS = "noreply@premiselabs.co"
#: Cloudflare sits in front of the API and rejects the default
#: ``Python-urllib/x.y`` agent with 403 / error 1010 — measured, and the same
#: identity every other sender in this fleet uses. ⛔ ONE declaration, in the
#: Telegram module (the first dependency-free sender here) and imported: a second
#: literal for the same header is how one leg starts sending an agent the edge
#: rejects while the other keeps working.
RESEND_USER_AGENT = USER_AGENT

DEEPSEEK_BALANCE_URL = "https://api.deepseek.com/user/balance"

#: Private state object. DELIBERATELY outside ``hosted_backup._LOCK_PREFIX =
#: "backups/"`` (#2319): the backup lock/retention machinery owns that prefix, and
#: nothing else may write into it.
STATE_KEY_TEMPLATE = "ops/provider-balance/{provider}.json"

PROVIDER_DEEPSEEK = "deepseek"
PROVIDER_OPENROUTER = "openrouter"
PROVIDERS: tuple[str, ...] = (PROVIDER_DEEPSEEK, PROVIDER_OPENROUTER)

OPENROUTER_KEY_URL = "https://openrouter.ai/api/v1/key"
#: ``GET /api/v1/key`` reports ``limit``/``limit_remaining`` in USD and carries no
#: currency field, so a non-USD label cannot be validated against the body — it would
#: only MISLABEL a dollar figure on an operator page (R1: incorrect units).
OPENROUTER_CURRENCY = "USD"

TIER_CRITICAL = "critical_0"
TIER_URGENT = "urgent_50"
TIER_WARN = "warn_100"
#: Deepest first. Every loop that "finds the tier that matters" walks this order.
TIER_ORDER: tuple[str, ...] = (TIER_CRITICAL, TIER_URGENT, TIER_WARN)

CHANNEL_TELEGRAM = "telegram"
CHANNEL_EMAIL = "email"
CHANNELS: tuple[str, ...] = (CHANNEL_TELEGRAM, CHANNEL_EMAIL)

#: A channel that has failed this many times stops retrying EVERY poll. Bounded so
#: a permanently broken leg cannot burn a request every 30 minutes for the life of
#: the latched tier — the OTHER leg already delivered, and the run stays non-zero
#: (``_abandoned_channels``), which is what keeps the failure visible.
MAX_CHANNEL_ATTEMPTS = 6
#: …but abandonment is NOT terminal: every this-many attempts the channel gets ONE
#: more try (attempts 6, 12, 18, …), so a repaired credential is noticed within a
#: few hours instead of waiting for the tier to re-arm — which, for a tier hovering
#: just under its threshold, could be weeks. The re-probe is one request per window,
#: not a retry loop.
ABANDONED_REPROBE_EVERY = MAX_CHANNEL_ATTEMPTS

#: Consecutive provider fetch failures before the monitor pages about ITSELF being
#: blind (provider-generic: the OpenRouter poll relies on the same threshold).
FAILURE_ALERT_THRESHOLD = 3
#: Minimum gap between two monitor-error pages.
MONITOR_ERROR_COOLDOWN_S = 6 * 60 * 60

#: Env vars whose VALUES are scrubbed from anything this module prints. The list
#: is the module's whole credential surface — a public repo's Actions log is a
#: publication.
SECRET_ENV_NAMES: tuple[str, ...] = (
    "DEEPSEEK_API_KEY",
    "OPENROUTER_API_KEY",
    "RESEND_API_KEY",
    "RESEND_FROM_EMAIL",
    "BILLING_FROM_EMAIL",
    "BILLING_NOTIFY_TO",
    "TELEGRAM_BOT_TOKEN",
    "TELEGRAM_CHAT_ID",
    "R2_ACCOUNT_ID",
    "R2_ACCESS_KEY_ID",
    "R2_SECRET_ACCESS_KEY",
    "R2_BUCKET",
)

THRESHOLD_WARN_ENV = "DEEPSEEK_THRESHOLD_WARN_USD"
THRESHOLD_URGENT_ENV = "DEEPSEEK_THRESHOLD_URGENT_USD"
THRESHOLD_CRITICAL_ENV = "DEEPSEEK_THRESHOLD_CRITICAL_USD"
HYSTERESIS_ENV = "DEEPSEEK_REARM_HYSTERESIS_USD"
CURRENCY_ENV = "DEEPSEEK_BALANCE_CURRENCY"
OPENROUTER_THRESHOLD_WARN_ENV = "OPENROUTER_THRESHOLD_WARN_USD"
OPENROUTER_THRESHOLD_URGENT_ENV = "OPENROUTER_THRESHOLD_URGENT_USD"
OPENROUTER_THRESHOLD_CRITICAL_ENV = "OPENROUTER_THRESHOLD_CRITICAL_USD"
OPENROUTER_HYSTERESIS_ENV = "OPENROUTER_REARM_HYSTERESIS_USD"
OPENROUTER_CURRENCY_ENV = "OPENROUTER_BALANCE_CURRENCY"
DRY_RUN_ENV = "PROVIDER_BALANCE_DRY_RUN"

#: ONE table from provider to its threshold knobs, so a provider cannot be
#: half-plumbed: the CLI selects the provider and the env names together. The
#: DeepSeek names are the originals (a rename would silently reset a deployment's
#: configured tiers) and OpenRouter has its own, so tuning one cannot move the
#: other. Both default to the owner-decided $100/$50/$0 line.
PROVIDER_THRESHOLD_ENVS: dict[str, dict[str, str]] = {
    PROVIDER_DEEPSEEK: {
        "warn": THRESHOLD_WARN_ENV,
        "urgent": THRESHOLD_URGENT_ENV,
        "critical": THRESHOLD_CRITICAL_ENV,
        "hysteresis": HYSTERESIS_ENV,
        "currency": CURRENCY_ENV,
    },
    PROVIDER_OPENROUTER: {
        "warn": OPENROUTER_THRESHOLD_WARN_ENV,
        "urgent": OPENROUTER_THRESHOLD_URGENT_ENV,
        "critical": OPENROUTER_THRESHOLD_CRITICAL_ENV,
        "hysteresis": OPENROUTER_HYSTERESIS_ENV,
        "currency": OPENROUTER_CURRENCY_ENV,
    },
}

_EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()


# ── errors ───────────────────────────────────────────────────────────────────


class ProviderBalanceError(RuntimeError):
    """Base for every failure this monitor classifies."""


class ConfigurationError(ProviderBalanceError):
    """A threshold/currency/hysteresis value cannot be used. Fail closed."""


class BalanceFetchError(ProviderBalanceError):
    """The balance endpoint did not answer usefully (transient or unparseable)."""


class BalanceAuthError(BalanceFetchError):
    """The balance endpoint REFUSED us (401/403) or no key is configured.

    A separate class because it is not transient: it is retried every poll, but it
    pages IMMEDIATELY rather than after :data:`FAILURE_ALERT_THRESHOLD`, since no
    number of retries can fix a revoked credential.
    """


class BalanceCurrencyMismatchError(BalanceFetchError):
    """The account reports no row in the configured currency.

    Never coerced: reading a CNY row as USD (or as ``$0``) would page a false
    critical, and the whole point of the currency knob is that the two are
    different money.
    """


class ResendPushError(ProviderBalanceError):
    """A Resend send failed (after the module's bounded retry, if any)."""


class ResendQuotaExceededError(ResendPushError):
    """The Resend quota is SPENT — retrying today cannot succeed."""


class StorageConfigError(ProviderBalanceError):
    """R2 is not configured (any of the four env vars missing)."""


class StorageFetchError(ProviderBalanceError):
    """An R2 read/write failed for a reason that is NOT "the key is absent"."""


# ── redaction (PUBLIC log discipline) ────────────────────────────────────────


def _scrub_env() -> Mapping[str, str]:
    """``os.environ`` plus the individual ``BILLING_NOTIFY_TO`` addresses.

    The comma-joined value is scrubbed by name; a message that quotes ONE address
    (a Resend 422 names the recipient) would otherwise publish it, so each address
    is exposed under a synthetic name and scrubbed literally. Returned as a plain
    mapping — the process environment is never mutated.
    """
    env: dict[str, str] = dict(os.environ)
    # ONE enumeration with `_scrub_names` (`_split_recipients` drops blank slots).
    # Enumerating the RAW split here instead made a doubled comma shift every later
    # synthetic name, so the address under `_BILLING_NOTIFY_TO_2` was never read by
    # the redactor while the same list still sent mail — a scrub that looks whole.
    for index, address in enumerate(
            _split_recipients(env.get("BILLING_NOTIFY_TO") or "")):
        env[f"_BILLING_NOTIFY_TO_{index}"] = address
    return env


def _scrub_names() -> tuple[str, ...]:
    recipients = _split_recipients(os.environ.get("BILLING_NOTIFY_TO") or "")
    return SECRET_ENV_NAMES + tuple(
        f"_BILLING_NOTIFY_TO_{i}" for i in range(len(recipients)))


def scrub(text: str) -> str:
    """Last-line scrub for anything this module emits (logs, summary strings)."""
    return redact_for_publication(redact_env_secrets(text, _scrub_names(), _scrub_env()))


def scrub_error(exc: BaseException) -> str:
    """``Class: scrubbed message`` — never the raw exception text."""
    return scrub(f"{type(exc).__name__}: {exc}")


# ── env parsing ──────────────────────────────────────────────────────────────


def _env_text(name: str, default: str) -> str:
    """Read an env var, treating unset AND blank as absent.

    GitHub Actions expands an unset ``${{ vars.X }}`` to the EMPTY STRING, not to
    "unset" — so ``os.environ.get(name, default)`` would hand back ``""`` and the
    default would never apply.
    """
    return (os.environ.get(name) or "").strip() or default


def _to_decimal(value: object, name: str) -> Decimal:
    """Parse a NON-NEGATIVE FINITE decimal, refusing booleans explicitly.

    ``Decimal(True)`` is ``1`` and ``float("nan")`` compares false against every
    threshold, so both silently disarm the monitor — a bool is a caller/test bug
    and a non-finite value is a configuration bug, and neither may pass as a
    number.
    """
    if isinstance(value, bool):
        raise ConfigurationError(f"{name} must be a number, not a boolean")
    try:
        parsed = Decimal(str(value).strip())
    except (decimal.InvalidOperation, ValueError, ArithmeticError) as exc:
        raise ConfigurationError(f"{name} is not a number: {value!r}") from exc
    if not parsed.is_finite():
        raise ConfigurationError(f"{name} must be a finite number, got {value!r}")
    if parsed < 0:
        raise ConfigurationError(f"{name} must be >= 0, got {value!r}")
    return parsed


@dataclasses.dataclass(frozen=True)
class Thresholds:
    """The three descending tiers plus the re-arm hysteresis, in ONE currency."""

    warn: Decimal
    urgent: Decimal
    critical: Decimal
    hysteresis: Decimal
    currency: str

    def __post_init__(self) -> None:
        if not self.warn > self.urgent > self.critical:
            raise ConfigurationError(
                "thresholds must be strictly descending "
                f"(warn={self.warn} urgent={self.urgent} critical={self.critical}); "
                "a duplicated or inverted tier would make one tier unreachable")

    def amount(self, tier: str) -> Decimal:
        """The dollar threshold for ``tier``."""
        if tier == TIER_WARN:
            return self.warn
        if tier == TIER_URGENT:
            return self.urgent
        if tier == TIER_CRITICAL:
            return self.critical
        raise ConfigurationError(f"unknown tier: {tier!r}")

    @classmethod
    def from_env(cls, provider: str = PROVIDER_DEEPSEEK) -> Thresholds:
        names = PROVIDER_THRESHOLD_ENVS.get(provider)
        if names is None:
            raise ConfigurationError(f"unknown provider: {provider!r}")
        currency = (_env_text(names["currency"], "USD")).upper()
        if provider == PROVIDER_OPENROUTER and currency != OPENROUTER_CURRENCY:
            raise ConfigurationError(
                f"{names['currency']}={currency!r} is not usable: the OpenRouter key "
                f"endpoint reports USD only, so a non-USD label would mislabel the "
                f"reading (expected {OPENROUTER_CURRENCY!r})")
        return cls(
            warn=_to_decimal(_env_text(names["warn"], "100"), names["warn"]),
            urgent=_to_decimal(_env_text(names["urgent"], "50"),
                              names["urgent"]),
            critical=_to_decimal(_env_text(names["critical"], "0"),
                                names["critical"]),
            hysteresis=_to_decimal(_env_text(names["hysteresis"], "5"),
                                   names["hysteresis"]),
            currency=currency,
        )


# ── provider readings (shared transport; DeepSeek and OpenRouter) ───────────


@dataclasses.dataclass(frozen=True)
class ProviderBalance:
    """One reading of the provider's own credit balance."""

    provider: str
    currency: str
    total_balance: Decimal
    #: ``False`` means the provider itself says it cannot serve (exhausted). It is
    #: AUTHORITATIVE — the critical tier fires on it whatever the balance rows say.
    is_available: bool
    #: The provider reports NO cap at all (OpenRouter: ``limit`` and
    #: ``limit_remaining`` both null). ``total_balance`` is then a placeholder, not
    #: a reading — :func:`tier_breached` short-circuits so an unlimited key can
    #: never fire a false low-allowance page, while :func:`tier_rearmed` clears
    #: every latch (an uncapped key is not inside any tier, so a stale latch from
    #: a previous capped life must not survive into the next descent).
    unlimited: bool = False
    #: The key's own maximum allowance, when it reports one (OpenRouter's
    #: ``data.limit``). A capped quantity cannot recover past this ceiling, so a
    #: re-arm cushion that reaches beyond it would never be met — see
    #: :func:`tier_rearmed`. ``None`` means "no cap known" (DeepSeek's shape, and an
    #: unlimited key), where the plain ``threshold + hysteresis`` rule applies.
    allowance_cap: Decimal | None = None


def _balance_amount(raw: object, currency: str) -> Decimal:
    """A ``total_balance`` row value — a STRING decimal on the wire."""
    if isinstance(raw, bool):
        raise BalanceFetchError(
            f"balance_infos[{currency}].total_balance is a boolean, not a decimal string")
    try:
        parsed = Decimal(str(raw).strip())
    except (decimal.InvalidOperation, ValueError, ArithmeticError) as exc:
        raise BalanceFetchError(
            f"balance_infos[{currency}].total_balance is not a decimal: {raw!r}"
        ) from exc
    if not parsed.is_finite():
        raise BalanceFetchError(
            f"balance_infos[{currency}].total_balance is not finite: {raw!r}")
    return parsed


def parse_balance_payload(payload: object, *, provider: str = PROVIDER_DEEPSEEK,
                          currency: str = "USD") -> ProviderBalance:
    """Turn the documented DeepSeek body into one :class:`ProviderBalance`.

    The documented shape (verified 2026-12-12)::

        {"is_available": true,
         "balance_infos": [{"currency": "USD", "total_balance": "110.00",
                            "granted_balance": "10.00", "topped_up_balance": "100.00"},
                           {"currency": "CNY", "total_balance": "..."}]}

    Three things this refuses to do, each of which was a way to get the number
    silently wrong: read ``balance_infos[0]`` (that is the CNY row on a CNY
    account), coerce a currency (a CNY balance is not a USD balance), and treat
    ``is_available: false`` as "no reading" (it is the STRONGEST reading — the
    provider is telling us it will not serve).
    """
    if not isinstance(payload, Mapping):
        raise BalanceFetchError("balance payload is not a JSON object")
    available = payload.get("is_available")
    if not isinstance(available, bool):
        raise BalanceFetchError(
            "balance payload has no boolean is_available — cannot tell whether "
            "the provider will serve")
    target = currency.strip().upper()
    if not available:
        # Authoritative exhaustion. Reported as a zero balance in the configured
        # currency so the tier logic is uniform, and flagged so the critical tier
        # fires even if the row list is empty or reports another currency.
        return ProviderBalance(provider=provider, currency=target,
                               total_balance=Decimal("0"), is_available=False)
    infos = payload.get("balance_infos")
    if not isinstance(infos, Sequence) or isinstance(infos, (str, bytes)):
        raise BalanceFetchError("balance payload has no balance_infos list")
    for info in infos:
        if not isinstance(info, Mapping):
            continue
        row_currency = str(info.get("currency") or "").strip().upper()
        if row_currency != target:
            continue
        return ProviderBalance(
            provider=provider, currency=target,
            total_balance=_balance_amount(info.get("total_balance"), target),
            is_available=True,
        )
    reported = sorted({
        str(info.get("currency") or "").strip().upper()
        for info in infos if isinstance(info, Mapping)
    } - {""})
    raise BalanceCurrencyMismatchError(
        f"balance_infos reports {reported or ['nothing']}, but "
        f"{CURRENCY_ENV} selects {target!r} — refusing to compare across "
        "currencies")


class BalanceFetcher(Protocol):
    """One provider read. The monitor needs only this."""

    def fetch(self) -> ProviderBalance: ...


def _get_json(url: str, api_key: str, *, credential: str, label: str,
              timeout: float) -> object:
    """Authenticated GET → parsed JSON, with ONE failure taxonomy.

    Both providers share this so a 401 pages IMMEDIATELY as a credential problem
    (no streak can fix a revoked key) and a timeout stays transient — a second copy
    of the classification is how one leg starts treating a refusal as a flake.
    """
    key = (api_key or "").strip()
    if not key:
        raise BalanceAuthError(
            f"{credential} is not set — the {label} cannot be read")
    request = urllib.request.Request(url, headers={
        "Authorization": f"Bearer {key}",
        "User-Agent": RESEND_USER_AGENT,
        "Accept": "application/json",
    })
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read()
    except urllib.error.HTTPError as exc:  # FIRST: it is also a URLError
        detail = ""
        with exc, contextlib.suppress(Exception):
            detail = exc.read()[:200].decode("utf-8", "replace")
        if exc.code in (401, 403):
            raise BalanceAuthError(
                f"{label} endpoint refused the credential (HTTP {exc.code}); "
                f"{credential} is missing, revoked or lacks the required scope "
                f"({detail})") from exc
        raise BalanceFetchError(
            f"{label} endpoint answered HTTP {exc.code} ({detail})") from exc
    except (urllib.error.URLError, TimeoutError, OSError,
            http.client.HTTPException) as exc:
        raise BalanceFetchError(f"{label} endpoint unreachable: {exc}") from exc
    try:
        return json.loads(raw.decode("utf-8", "replace"))
    except ValueError as exc:
        raise BalanceFetchError(
            f"{label} endpoint returned a non-JSON body ({exc})") from exc


class DeepSeekBalanceFetcher:
    """``GET /user/balance`` over stdlib urllib (no third-party client)."""

    def __init__(self, api_key: str | None, *, url: str = DEEPSEEK_BALANCE_URL,
                 timeout: float = 15.0, currency: str = "USD"):
        self._api_key = (api_key or "").strip()
        self._url = url
        self._timeout = timeout
        self._currency = currency

    def fetch(self) -> ProviderBalance:
        payload = _get_json(self._url, self._api_key,
                            credential="DEEPSEEK_API_KEY", label="balance",
                            timeout=self._timeout)
        return parse_balance_payload(payload, currency=self._currency)


#: Sentinel distinguishing an ABSENT field from a documented explicit ``null``:
#: `data: {}` must not read as "unlimited" (that would silently disarm the monitor).
_MISSING = object()


def _openrouter_amount(raw: object, field: str) -> Decimal:
    """One USD number from the key body — a JSON number, refused if unusable."""
    if isinstance(raw, bool):
        raise BalanceFetchError(f"data.{field} is a boolean, not a number")
    try:
        parsed = Decimal(str(raw).strip())
    except (decimal.InvalidOperation, ValueError, ArithmeticError) as exc:
        raise BalanceFetchError(
            f"data.{field} is not a decimal: {raw!r}") from exc
    if not parsed.is_finite():
        raise BalanceFetchError(f"data.{field} is not finite: {raw!r}")
    return parsed


def parse_openrouter_key_payload(payload: object, *,
                                 provider: str = PROVIDER_OPENROUTER,
                                 currency: str = "USD") -> ProviderBalance:
    """Read ``GET /api/v1/key``'s ``data.limit_remaining`` (owner decision #16060).

    The documented shape (verified 2026-12-13) is ``{data: {limit: number | null,
    limit_remaining: number | null, limit_reset: string | null, ...}}``, where BOTH
    nulls together mean "unlimited". Four refusals keep the reading honest:

    * an ABSENT ``limit_remaining`` field is not an unlimited key — it is a body we
      cannot read, and reading it as unlimited would silently disarm the monitor;
    * a finite ``limit`` with a null ``limit_remaining`` is contradictory, for the
      same reason (the documented null pair is the only unlimited case);
    * the MIRROR is refused for the same reason: a finite ``limit_remaining`` with
      no ``limit`` has no knowable cap, and the cap is what decides when a tier can
      re-arm (see :func:`tier_rearmed`) — guessing it either disarms the latch for
      ever or re-pages every poll;
    * a non-numeric / non-finite / boolean value is refused rather than coerced.
    """
    target = currency.strip().upper()
    if target != OPENROUTER_CURRENCY:
        raise BalanceFetchError(
            f"the OpenRouter key payload reports {OPENROUTER_CURRENCY} only; "
            f"refusing to label its allowance {target!r}")
    if not isinstance(payload, Mapping):
        raise BalanceFetchError("key payload is not a JSON object")
    data = payload.get("data")
    if not isinstance(data, Mapping):
        raise BalanceFetchError("key payload has no data object")
    limit = data.get("limit", _MISSING)
    remaining = data.get("limit_remaining", _MISSING)
    if remaining is _MISSING:
        raise BalanceFetchError(
            "key payload has no limit_remaining field — cannot tell the remaining "
            "allowance")
    if remaining is None:
        if limit is not _MISSING and limit is not None:
            raise BalanceFetchError(
                "key payload reports a finite limit but a null limit_remaining — "
                "refusing to read a missing cap as unlimited")
        return ProviderBalance(provider=provider, currency=target,
                               total_balance=Decimal("0"), is_available=True,
                               unlimited=True)
    if limit is _MISSING or limit is None:
        # The mirror of the pair above, and refused for the same reason: the cap is
        # what decides when a tier can RE-ARM (see `tier_rearmed`), so a finite
        # allowance with no cap is a body whose recovery point cannot be known.
        # Guessing one either disarms a latch for ever or re-pages every poll.
        raise BalanceFetchError(
            "key payload reports a finite limit_remaining but no limit — refusing "
            "to guess the cap that decides when the tier re-arms")
    cap = _openrouter_amount(limit, "limit")
    return ProviderBalance(
        provider=provider, currency=target,
        total_balance=_openrouter_amount(remaining, "limit_remaining"),
        is_available=True, allowance_cap=cap)


class OpenRouterBalanceFetcher:
    """``GET /api/v1/key`` — the EXISTING inference key, no management credential."""

    def __init__(self, api_key: str | None, *, url: str = OPENROUTER_KEY_URL,
                 timeout: float = 15.0, currency: str = "USD"):
        self._api_key = (api_key or "").strip()
        self._url = url
        self._timeout = timeout
        self._currency = currency

    def fetch(self) -> ProviderBalance:
        payload = _get_json(self._url, self._api_key,
                            credential="OPENROUTER_API_KEY",
                            label="OpenRouter key", timeout=self._timeout)
        return parse_openrouter_key_payload(payload, currency=self._currency)


# ── R2 state store (stdlib AWS SigV4) ────────────────────────────────────────


class StateStore(Protocol):
    """The two operations this monitor needs — ``hosted_backup.BackupStorage``'s.

    Declared as a Protocol on PURPOSE: the shape is not new, so a test can drive
    the monitor with ``hosted_backup.MemoryStorage`` / ``R2Storage``, and
    :class:`StdlibR2Store` is a PARITY implementation of the same contract for the
    dependency-free runner, not a second idea of what storage means.
    """

    def download(self, key: str) -> bytes: ...

    def upload(self, key: str, data: bytes, content_type: str | None = None) -> None: ...


def _sign(key: bytes, message: str) -> bytes:
    return hmac.new(key, message.encode("utf-8"), hashlib.sha256).digest()


def sign_v4_headers(
    *,
    method: str,
    host: str,
    canonical_uri: str,
    payload_hash: str,
    access_key_id: str,
    secret_access_key: str,
    region: str = "auto",
    service: str = "s3",
    now: datetime.datetime | None = None,
    canonical_query: str = "",
    extra_headers: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """AWS Signature Version 4 headers for one request (stdlib only).

    ``region="auto"`` and ``service="s3"`` are what Cloudflare R2's S3 API
    documents. The canonical headers are built BEFORE the request (lowercased,
    sorted) so the signature and the wire request cannot disagree — that ordering
    is the single most common way a hand-rolled SigV4 is subtly wrong.

    Returns the headers to send (``Authorization`` included).
    """
    moment = now or datetime.datetime.now(datetime.UTC)
    amz_date = moment.strftime("%Y%m%dT%H%M%SZ")
    datestamp = moment.strftime("%Y%m%d")

    headers: dict[str, str] = {
        "host": host,
        "x-amz-content-sha256": payload_hash,
        "x-amz-date": amz_date,
    }
    for name, value in (extra_headers or {}).items():
        headers[name.strip().lower()] = str(value).strip()

    signed_header_names = sorted(headers)
    canonical_headers = "".join(
        f"{name}:{headers[name]}\n" for name in signed_header_names)
    signed_headers = ";".join(signed_header_names)
    canonical_request = "\n".join([
        method.upper(),
        canonical_uri,
        canonical_query,
        canonical_headers,
        signed_headers,
        payload_hash,
    ])
    scope = f"{datestamp}/{region}/{service}/aws4_request"
    string_to_sign = "\n".join([
        "AWS4-HMAC-SHA256",
        amz_date,
        scope,
        hashlib.sha256(canonical_request.encode("utf-8")).hexdigest(),
    ])
    signing_key = _sign(
        _sign(_sign(_sign(f"AWS4{secret_access_key}".encode(), datestamp),
                    region), service), "aws4_request")
    signature = hmac.new(signing_key, string_to_sign.encode("utf-8"),
                         hashlib.sha256).hexdigest()
    out = {
        "Host": host,
        "x-amz-content-sha256": payload_hash,
        "x-amz-date": amz_date,
        "Authorization": (
            "AWS4-HMAC-SHA256 "
            f"Credential={access_key_id}/{scope}, "
            f"SignedHeaders={signed_headers}, "
            f"Signature={signature}"
        ),
    }
    for name in signed_header_names:
        if name not in ("host", "x-amz-content-sha256", "x-amz-date"):
            out[name.title()] = headers[name]
    return out


class StdlibR2Store:
    """The parity driver: R2's S3 API over ``urllib``, no boto3.

    Contract (identical to ``hosted_backup.R2Storage``, and the tests assert the
    ONE difference that must survive): ``download`` raises ``KeyError`` ONLY for a
    genuinely absent object — HTTP 404 **and** a ``NoSuchKey`` body. A
    ``NoSuchBucket`` 404 is a CONFIGURATION fault and must never read as "no state
    yet": with the balance in a real tier, a misnamed bucket would relaunch the
    cold-start path every 30 minutes and page every tier each time.
    """

    def __init__(self, *, account_id: str | None = None,
                 access_key_id: str | None = None,
                 secret_access_key: str | None = None,
                 bucket: str | None = None, timeout: float = 15.0):
        values = [
            (account_id if account_id is not None
             else os.environ.get("R2_ACCOUNT_ID", "")).strip(),
            (access_key_id if access_key_id is not None
             else os.environ.get("R2_ACCESS_KEY_ID", "")).strip(),
            (secret_access_key if secret_access_key is not None
             else os.environ.get("R2_SECRET_ACCESS_KEY", "")).strip(),
            (bucket if bucket is not None
             else os.environ.get("R2_BUCKET", "")).strip(),
        ]
        if not all(values):
            # Fail CLOSED on partial config: a bucket name without a credential
            # would 403 on every poll, and a credential without a bucket 404s.
            raise StorageConfigError(
                "R2 is not configured — set R2_ACCOUNT_ID, R2_ACCESS_KEY_ID, "
                "R2_SECRET_ACCESS_KEY and R2_BUCKET")
        self._account_id, self._access_key_id, self._secret_access_key, bucket = values
        self._bucket = bucket.strip("/")
        self._timeout = timeout

    @property
    def host(self) -> str:
        return f"{self._account_id}.r2.cloudflarestorage.com"

    def _canonical_uri(self, key: str) -> str:
        path = f"/{self._bucket}/{key.lstrip('/')}"
        # ``safe="/~-._"`` is AWS's own unreserved-leaves set: a key containing a
        # space or a plus must be percent-encoded in BOTH the signature and the
        # wire URL, or the two disagree.
        return urllib.parse.quote(path, safe="/~-._")

    def _request(self, method: str, key: str, *, data: bytes | None = None,
                 content_type: str | None = None) -> bytes:
        uri = self._canonical_uri(key)
        payload_hash = hashlib.sha256(data).hexdigest() if data is not None else _EMPTY_SHA256
        extra = {"content-type": content_type} if content_type else None
        headers = sign_v4_headers(
            method=method, host=self.host, canonical_uri=uri,
            payload_hash=payload_hash,
            access_key_id=self._access_key_id,
            secret_access_key=self._secret_access_key,
            extra_headers=extra)
        headers["User-Agent"] = RESEND_USER_AGENT
        request = urllib.request.Request(
            f"https://{self.host}{uri}", data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=self._timeout) as response:
                return response.read()
        except urllib.error.HTTPError as exc:  # FIRST: it is also a URLError
            detail = ""
            with exc, contextlib.suppress(Exception):
                detail = exc.read()[:400].decode("utf-8", "replace")
            if method == "GET" and exc.code == 404 and "NoSuchKey" in detail:
                raise KeyError(key) from exc
            raise StorageFetchError(
                f"R2 {method} failed for {key}: HTTP {exc.code} ({detail})") from exc
        except (urllib.error.URLError, TimeoutError, OSError,
                http.client.HTTPException) as exc:
            raise StorageFetchError(
                f"R2 {method} failed for {key}: {exc}") from exc

    def download(self, key: str) -> bytes:
        return self._request("GET", key)

    def upload(self, key: str, data: bytes, content_type: str | None = None) -> None:
        self._request("PUT", key, data=data,
                      content_type=content_type or "application/json")


def state_key(provider: str = PROVIDER_DEEPSEEK) -> str:
    return STATE_KEY_TEMPLATE.format(provider=provider)


def read_balance_status(storage: StateStore,
                        provider: str = PROVIDER_DEEPSEEK) -> dict | None:
    """Read the persisted state; ``None`` means "no state yet" (cold start).

    A ``KeyError`` is the ONLY absence signal. A corrupt object is also ``None``
    (cold start re-evaluates level-triggeredly, which pages the deepest breached
    tier rather than staying quiet) with a loud warning — the failure direction
    that reports too much, never too little.
    """
    try:
        raw = storage.download(state_key(provider))
    except KeyError:
        return None
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        logger.warning("provider balance state is unreadable (%s) — re-evaluating "
                       "from scratch", scrub_error(exc))
        return None
    if not isinstance(parsed, dict):
        logger.warning("provider balance state is not an object — re-evaluating "
                       "from scratch")
        return None
    claimed = parsed.get("provider")
    if isinstance(claimed, str) and claimed.strip() and claimed.strip() != provider:
        # The key already isolates the objects; this catches a hand-copied, restored
        # or mis-keyed object. Its latches are another provider's memory, so reading
        # it as warm state would suppress (or re-arm) a tier here — silently, with a
        # green run. Cold start is the loud direction: the deepest breach pages.
        logger.warning("provider balance state at %s names provider %r, not %r — "
                       "re-evaluating from scratch", state_key(provider), claimed,
                       provider)
        return None
    return _sanitise_state(parsed)


def _as_count(value: object) -> int:
    """A non-negative int, or 0 — for a field that may be corrupt in R2."""
    try:
        return max(0, int(value))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0


def _sanitise_state(state: dict) -> dict:
    """Coerce a field-level-corrupt state back to a usable one.

    ``json.loads`` only proves the object PARSES, not that its fields mean
    anything. A tier whose ``initial_balance`` is ``"n/a"`` raises deep inside
    ``evaluate`` (``Decimal``), and a channel whose ``attempts`` is ``"n/a"``
    raises in ``int()`` — and because ``main()`` does not wrap ``run()``, that is a
    traceback instead of the cold-start re-evaluation this module documents, with
    the corrupt object left in place for ever because nothing ever rewrites it.

    Validation therefore happens ONCE, here, at the read boundary: anything
    unusable becomes the blank form, which IS the documented cold-start behaviour.
    """
    tiers = state.get("tiers")
    if not isinstance(tiers, dict):
        state["tiers"] = {}
        tiers = state["tiers"]
    for tier in TIER_ORDER:
        entry = tiers.get(tier)
        if not isinstance(entry, dict):
            tiers[tier] = _blank_tier()
            continue
        entry["latched"] = entry.get("latched") is True
        entry["superseded"] = entry.get("superseded") is True
        # Validated whenever it is SET, not only when latched: an
        # activated-but-unlatched tier feeds this value straight into a page (the
        # carry-forward path in `evaluate`), so `"NaN"` there printed
        # "remaining: USD NaN".
        if entry.get("initial_balance") is not None:
            usable = True
            try:
                usable = Decimal(str(entry["initial_balance"])).is_finite()
            except (ArithmeticError, ValueError, TypeError):
                usable = False
            if not usable:
                logger.warning("provider balance: tier %s has an unusable "
                               "initial_balance (%r) — clearing the latch", tier,
                               entry.get("initial_balance"))
                entry["latched"] = False
                entry["initial_balance"] = None
        channels = entry.get("channels")
        if not isinstance(channels, dict):
            channels = {}
            entry["channels"] = channels
        for channel in CHANNELS:
            record = channels.get(channel)
            if not isinstance(record, dict):
                channels[channel] = {"sent": False, "attempts": 0}
            else:
                # `sent` must be a BOOLEAN fact, not truthiness: the string "no"
                # is the semantic opposite of delivered, and reading it as sent
                # suppresses the owed page while the run reports ok.
                record["sent"] = record.get("sent") is True
                record["attempts"] = _as_count(record.get("attempts"))
    state["episode"] = _as_count(state.get("episode"))
    state["consecutive_failures"] = _as_count(state.get("consecutive_failures"))
    return state


def write_balance_status(storage: StateStore, state: Mapping[str, object],
                         provider: str = PROVIDER_DEEPSEEK) -> None:
    storage.upload(state_key(provider),
                   json.dumps(state, sort_keys=True, indent=2).encode("utf-8"),
                   "application/json")


# ── tier state machine ───────────────────────────────────────────────────────


def _blank_tier() -> dict:
    # `superseded` is part of the shape even when False: `_sanitise_state` adds it,
    # so omitting it here made the sanitiser non-idempotent and rewrote every fresh
    # state once on the next read.
    return {"latched": False, "superseded": False, "initial_balance": None,
            "channels": {channel: {"sent": False, "attempts": 0}
                         for channel in CHANNELS}}


def _superseded_tier() -> dict:
    """A tier the jump-skip passed THROUGH: latched, and owing nothing.

    Its channels are marked sent so nothing here can ever be retried (a
    superseded tier must never page: the deeper tier already told the operator,
    and a late shallower page is the spam this ratchet exists to prevent). The
    ``superseded`` marker is what makes that intent readable in the state object —
    and is re-checked in :func:`_pending_channels`, so a hand-edited or
    legacy-shaped object cannot resurrect it either.
    """
    entry = _blank_tier()
    entry["latched"] = True
    entry["superseded"] = True
    for channel in CHANNELS:
        entry["channels"][channel] = {"sent": True, "attempts": 0}
    return entry


def empty_state(provider: str, currency: str) -> dict:
    return {
        "provider": provider,
        "currency": currency,
        "episode": 0,
        "consecutive_failures": 0,
        "monitor_error": {"latched": False, "notified_at": None},
        "tiers": {tier: _blank_tier() for tier in TIER_ORDER},
    }


def tier_breached(tier: str, balance: ProviderBalance,
                  thresholds: Thresholds) -> bool:
    """Is ``balance`` inside ``tier``? Critical also fires on ``is_available=false``."""
    if tier == TIER_CRITICAL and not balance.is_available:
        # `is_available` is AUTHORITATIVE and is checked BEFORE `unlimited`: a
        # reading that says both "no cap" and "cannot serve" still means the
        # provider will not serve, and suppressing that page would be the silent
        # skip this module exists to remove.
        return True
    if balance.unlimited:
        # No cap means no allowance to be low on. Reading the placeholder zero as
        # a balance would page a FALSE critical on a perfectly healthy key.
        return False
    if tier == TIER_CRITICAL:
        return balance.total_balance <= thresholds.critical
    return balance.total_balance < thresholds.amount(tier)


def tier_rearmed(tier: str, balance: ProviderBalance,
                 thresholds: Thresholds) -> bool:
    """Is the balance far enough ABOVE ``tier`` to clear its latch?

    ``critical_0`` uses a STRICT comparison against the cushion (so a balance of
    exactly ``$5`` with a ``$5`` hysteresis is not "recovered"), while the two
    dollar tiers clear at exactly ``threshold + hysteresis``. The asymmetry is
    deliberate: the critical tier's threshold is ``0``, so ``>= 0 + h`` would treat
    a balance that is still inside the cushion as whole again.
    """
    cushion = thresholds.amount(tier) + thresholds.hysteresis
    if balance.unlimited:
        # Nothing is inside a tier on an uncapped key, so every latch is re-armed.
        return True
    clamped = False
    if balance.allowance_cap is not None:
        # A CAPPED allowance cannot recover past its own ceiling. When the cap sits
        # inside the re-arm cushion ($104 against $100 + $5, and — the commonest
        # case of all — a $100 cap against the $100 line itself), waiting for
        # $105 means the latch NEVER clears: the next descent is deduped into
        # silence and the warning is a once-ever page. Reaching the cap IS the
        # recovery, so that is the re-arm point.
        #
        # The lower bound differs per tier because the BREACH boundary does:
        # warn/urgent breach strictly BELOW the line, so a balance equal to the
        # line is already outside the tier and `cap == threshold` is a real
        # recovery. Critical breaches AT OR BELOW its threshold, so a cap of 0 is
        # permanently inside it and must stay latched instead of paging every poll.
        inside = (balance.allowance_cap > thresholds.amount(tier)
                  if tier == TIER_CRITICAL
                  else balance.allowance_cap >= thresholds.amount(tier))
        if inside and balance.allowance_cap <= cushion:
            cushion = balance.allowance_cap
            clamped = True
    if tier == TIER_CRITICAL and not clamped:
        # Without a clamp the cushion is a real cushion, and a balance that has
        # only just climbed above the zero line is not "recovered" yet.
        return balance.total_balance > cushion
    # A clamped cushion IS the maximum this key can ever hold, so reaching it must
    # clear the latch (a strict `>` would be unreachable by construction). The
    # clamp bound is INCLUSIVE for the same reason: a cap exactly at the cushion
    # (critical $0 + $5 → cap $5) is a real ceiling, not a reachable cushion.
    return balance.total_balance >= cushion


def _satisfy_channels(entry: dict) -> None:
    """Mark a tier's channels satisfied without sending (escalation supersede)."""
    channels = entry.get("channels")
    if not isinstance(channels, dict):
        return
    for channel in CHANNELS:
        record = channels.get(channel)
        if not isinstance(record, dict):
            record = {"sent": False, "attempts": 0}
            channels[channel] = record
        record["sent"] = True


def _abandoned_channels(state: Mapping[str, object],
                        available: Sequence[str] = CHANNELS) -> dict[str, str]:
    """``{channel: tier}`` for activated tiers whose channel ran out of attempts.

    ``activated`` = latched OR carrying a frozen reading: a tier whose page failed
    on every channel never latches, and it must be able to report the same
    abandonment. A ``superseded`` tier owes nothing (it never paged), so it can
    never abandon. ⛔ Only CONFIGURED channels are scanned: a credential that was
    REMOVED is not an abandoned channel, it is an un-configured one — reporting it
    as abandoned (red for ever, with a log line telling the operator to repair
    something they deliberately turned off) is the tombstone this cannot be.
    """
    out: dict[str, str] = {}
    tiers = state.get("tiers") or {}
    for tier in TIER_ORDER:
        entry = tiers.get(tier)
        if not isinstance(entry, Mapping):
            continue
        if not (entry.get("latched") or entry.get("initial_balance") is not None):
            continue
        if entry.get("superseded"):
            continue
        channels = entry.get("channels") or {}
        for channel in available:
            record = channels.get(channel) if isinstance(channels, Mapping) else None
            if not isinstance(record, Mapping) or record.get("sent"):
                continue
            attempts = int(record.get("attempts") or 0)
            if attempts <= MAX_CHANNEL_ATTEMPTS:
                continue
            # A re-probe is DUE on this poll, so the channel is not sitting
            # abandoned — it is being given its one chance per window. If that
            # probe fails, the failure itself reds the run.
            if attempts % ABANDONED_REPROBE_EVERY == 0:
                continue
            out.setdefault(channel, tier)
    return out


def _pending_channels(entry: Mapping[str, object],
                      available: Sequence[str]) -> tuple[str, ...]:
    """Channels that still OWE a delivery for this tier (and may still retry)."""
    if entry.get("superseded"):
        # The jump-skip passed through this tier; it owes nothing, ever.
        return ()
    channels = entry.get("channels") or {}
    pending: list[str] = []
    for channel in available:
        record = channels.get(channel) if isinstance(channels, Mapping) else None
        if not isinstance(record, Mapping):
            pending.append(channel)
            continue
        if record.get("sent"):
            continue
        attempts = int(record.get("attempts") or 0)
        # Abandoned is a THROTTLE, never a tombstone: past the cap the channel is
        # sent to only on every ABANDONED_REPROBE_EVERY-th poll, so a repaired
        # credential (or an endpoint coming back) is noticed within hours without a
        # human editing R2 state — which is what a terminal latch would require.
        if attempts > MAX_CHANNEL_ATTEMPTS and attempts % ABANDONED_REPROBE_EVERY:
            continue
        pending.append(channel)
    return tuple(pending)


@dataclasses.dataclass(frozen=True)
class Decision:
    """What the state machine concluded for ONE reading (no I/O happened)."""

    state: dict
    alert_tier: str | None = None
    alert_balance: Decimal | None = None
    channels: tuple[str, ...] = ()
    cleared: tuple[str, ...] = ()
    superseded: tuple[str, ...] = ()
    cold_start: bool = False

    def summary(self) -> dict:
        return {
            "alert_tier": self.alert_tier,
            "channels": list(self.channels),
            "cleared": list(self.cleared),
            "superseded": list(self.superseded),
            "cold_start": self.cold_start,
            "latched": sorted(
                tier for tier, entry in (self.state.get("tiers") or {}).items()
                if isinstance(entry, Mapping) and entry.get("latched")),
        }


def evaluate(balance: ProviderBalance, thresholds: Thresholds, state: dict | None,
             *, available_channels: Sequence[str] = CHANNELS,
             provider: str = PROVIDER_DEEPSEEK) -> Decision:
    """Advance the ratchet one poll. Pure: no clock, no I/O, no globals.

    Order matters and is the whole design:

    1. RE-ARM cleared tiers — this is what makes ``$0 → $99.80`` silent instead of
       a spurious ``warn_100``, and it is why a recovered tier never sends a late,
       no-longer-true page.
    2. Choose the DEEPEST tier that wants attention: a NEW breach there beats a
       retry of a shallower tier. (Retrying first — the previous order — meant a
       ``warn_100`` retry could occupy five polls while the balance was already at
       ``$0``: a page about a condition that no longer mattered, and the CRITICAL
       page up to ~2.5 h late. Escalation must not queue behind a retry.)
    3. Otherwise RETRY the channels a latched tier still owes, with the frozen
       payload.
    """
    cold_start = state is None
    working = copy.deepcopy(state) if state else empty_state(provider, balance.currency)
    working["provider"] = provider
    working["currency"] = balance.currency
    tiers = working.get("tiers")
    if not isinstance(tiers, dict):
        tiers = {}
        working["tiers"] = tiers
    for tier in TIER_ORDER:
        entry = tiers.get(tier)
        if not isinstance(entry, dict):
            tiers[tier] = _blank_tier()

    # 1. Re-arm, per tier, independently.
    cleared: list[str] = []
    if balance.is_available:
        for tier in TIER_ORDER:
            entry = tiers[tier]
            activated = entry.get("initial_balance") is not None
            if not entry.get("latched") and not activated:
                continue
            if not tier_rearmed(tier, balance, thresholds):
                continue
            was_latched = bool(entry.get("latched"))
            tiers[tier] = _blank_tier()
            if was_latched:
                cleared.append(tier)
            # ⛔ An ACTIVATED tier that never latched (its page failed on every
            # channel) is cleared here too. Otherwise its frozen reading and its
            # exhausted poll clock outlived the condition: `channel_abandoned` and
            # exit 1 for ever after a recovery, and a genuinely new breach of that
            # tier silent until the old clock's next probe (review round 4).
            #
            # The EPISODE is bumped on ANY clear, latched or not. It exists for ONE
            # purpose — the email idempotency key (`…:ep<episode>`), so that a NEW
            # page is a NEW key — and `episode` is read nowhere else. Leaving it
            # behind for an unlatched clear reused the key of the attempt that never
            # landed: if that attempt had actually been ACCEPTED with its 2xx lost
            # (indistinguishable from a rejection in `_deliver`), Resend's 24 h
            # cache would 409 the new page, `_deliver` would read that as delivered,
            # and the run would report `sent` while the operator kept only the old
            # page — a false-green delivery report, which is the class this module
            # exists to remove (review round 5).
            working["episode"] = int(working.get("episode") or 0) + 1

    # 1b. Count THIS poll against every unsatisfied channel, whether or not it is
    #     sent to: `attempts` is the channel's POLL clock, which is what makes the
    #     re-probe schedule advance on a poll that deliberately withholds a send —
    #     otherwise a channel abandoned at attempt 7 would never reach attempt 12
    #     and the re-probe could never fire (a tombstone by arithmetic).
    for tier in TIER_ORDER:
        entry = tiers[tier]
        # `latched OR activated`: a tier whose breach page failed on EVERY channel
        # never latches, and skipping it here pinned its clock at 1 — so the cap
        # and the re-probe schedule never engaged and a dead-everywhere monitor
        # burned two requests per poll for ever (review round 3).
        if entry.get("superseded"):
            continue
        if not (entry.get("latched") or entry.get("initial_balance") is not None):
            continue
        channels = entry.get("channels")
        if not isinstance(channels, dict):
            continue
        for channel in available_channels:
            record = channels.get(channel)
            if not isinstance(record, dict):
                record = {"sent": False, "attempts": 0}
                channels[channel] = record
            if not record.get("sent"):
                record["attempts"] = int(record.get("attempts") or 0) + 1

    # 2. Pick the target: a NEW breach at the deepest breached tier wins over a
    #    retry; otherwise a latched tier that still owes a channel retries.
    breached = [tier for tier in TIER_ORDER if tier_breached(tier, balance, thresholds)]
    superseded: list[str] = []
    alert_tier: str | None = None
    alert_amount = balance.total_balance
    pending_channels: tuple[str, ...] = ()
    if breached:
        deepest = breached[0]
        if not tiers[deepest].get("latched"):
            for tier in breached[1:]:
                if not tiers[tier].get("latched"):
                    tiers[tier] = _superseded_tier()
                    superseded.append(tier)
                else:
                    # An ALREADY-latched shallower tier must not keep owing a page
                    # the deeper one has just superseded: mark its channels
                    # satisfied so the operator is not then sent a stale warning
                    # ("remaining when first detected") AFTER the critical page.
                    _satisfy_channels(tiers[tier])
            previous = tiers[deepest]
            if previous.get("initial_balance") is not None:
                # The tier was already activated and never latched (every channel
                # failed, so nothing delivered): keep its clock AND its frozen
                # amount, so the cap applies and the idempotency key cannot drift
                # from one poll to the next.
                entry = previous
                pending_channels = _pending_channels(entry, available_channels)
                if pending_channels:
                    alert_tier = deepest
                    frozen = entry.get("initial_balance")
                    alert_amount = (Decimal(str(frozen)) if frozen is not None
                                    else balance.total_balance)
            else:
                entry = _blank_tier()
                entry["initial_balance"] = str(balance.total_balance)
                for channel in available_channels:
                    entry["channels"][channel]["attempts"] = 1
                alert_tier = deepest
                pending_channels = tuple(available_channels)
            tiers[deepest] = entry
        else:
            pending_channels = _pending_channels(tiers[deepest], available_channels)
            if pending_channels:
                alert_tier = deepest
                frozen = tiers[deepest].get("initial_balance")
                alert_amount = (Decimal(str(frozen)) if frozen is not None
                                else balance.total_balance)
    if alert_tier is None:
        # Nothing was newly breached (or the deepest one is already satisfied).
        # A latched tier INSIDE its hysteresis band may still owe a channel — the
        # tier is not breached any more, but it is not re-armed either, so the page
        # it already sent is still true and the failed leg still needs it.
        for tier in TIER_ORDER:
            entry = tiers[tier]
            if not entry.get("latched"):
                continue
            pending_channels = _pending_channels(entry, available_channels)
            if pending_channels:
                alert_tier = tier
                frozen = entry.get("initial_balance")
                alert_amount = (Decimal(str(frozen)) if frozen is not None
                                else balance.total_balance)
                break
    return Decision(
        state=working,
        alert_tier=alert_tier,
        alert_balance=alert_amount if alert_tier else None,
        channels=pending_channels if alert_tier else (),
        cleared=tuple(cleared),
        superseded=tuple(superseded),
        cold_start=cold_start,
    )


def record_delivery(state: dict, tier: str,
                    results: Mapping[str, bool]) -> dict:
    """Fold one delivery attempt's per-channel outcomes back into the state.

    A tier latches when AT LEAST ONE channel delivered — the other channel then
    keeps owing (up to :data:`MAX_CHANNEL_ATTEMPTS`) without ever re-sending the
    delivered one. Zero successes latch nothing, so the next poll retries both.
    """
    tiers = state.setdefault("tiers", {})
    entry = tiers.get(tier)
    if not isinstance(entry, dict):
        entry = _blank_tier()
        tiers[tier] = entry
    channels = entry.setdefault("channels", {})
    for channel, ok in results.items():
        record = channels.get(channel)
        if not isinstance(record, dict):
            record = {"sent": False, "attempts": 0}
            channels[channel] = record
        # `attempts` is the POLL clock and belongs to `evaluate` (see 1b there):
        # counting it here as well would advance it twice per delivered poll and
        # make the re-probe schedule (and `MAX_CHANNEL_ATTEMPTS`) mean nothing.
        if ok:
            record["sent"] = True
    if any(results.values()):
        entry["latched"] = True
    return state


# ── Resend email (blocking, stdlib) ──────────────────────────────────────────


def _split_recipients(raw: str) -> list[str]:
    return [part.strip() for part in (raw or "").split(",") if part.strip()]


def _sanitize_idempotency_key(key: str) -> str:
    """A header value: no CR/LF (header injection), and <= 256 chars.

    Resend caches idempotency keys for 24 h and REFUSES (409) a reused key whose
    payload drifted; the cap is its documented limit, so an over-long key is
    hashed down to a stable 256-char value rather than truncated (a truncation
    could collide two different episodes onto one key).
    """
    cleaned = key.replace("\r", "").replace("\n", "")
    if len(cleaned) <= 256:
        return cleaned
    return cleaned[:160] + "-" + hashlib.sha256(cleaned.encode("utf-8")).hexdigest()


def send_resend_email(api_key: str, to: str | Sequence[str], subject: str,
                      html_body: str, text_body: str, *, from_addr: str | None = None,
                      idempotency_key: str | None = None,
                      timeout: float = 15.0) -> dict:
    """``POST https://api.resend.com/emails`` — blocking, stdlib, classified.

    Classification is the point. A 429 is THREE different answers from Resend:

    * ``rate_limit_exceeded`` — too fast; one bounded retry (same idempotency key,
      so the retry cannot double-send) is correct.
    * ``daily_quota_exceeded`` / ``monthly_quota_exceeded`` — the quota is SPENT;
      retrying today cannot succeed, so it raises :class:`ResendQuotaExceededError`
      and the caller defers to the next UTC day (the quota resets at 00:00 UTC).

    A 409 ``invalid_idempotent_request`` means this exact key was already accepted
    with a DIFFERENT payload. Treated as accepted (``{"deduped": True}``) rather
    than retried: the alternative is a retry loop that can never succeed, on the
    one path that must page an operator.

    Every raised message is scrubbed of the API key and of each recipient — a
    Resend 422 names the offending address, and this repository's Actions log is
    public.
    """
    recipients = ([to] if isinstance(to, str) else list(to))
    recipients = [part.strip() for item in recipients
                  for part in str(item).split(",") if part.strip()]
    if not recipients:
        raise ResendPushError("no recipient configured for the operator email")
    if not api_key or not api_key.strip():
        raise ResendPushError("RESEND_API_KEY is not set — the email leg cannot send")

    sender = (from_addr or os.environ.get("BILLING_FROM_EMAIL")
              or os.environ.get("RESEND_FROM_EMAIL") or DEFAULT_FROM_ADDRESS).strip()
    payload = {
        "from": sender,
        "to": recipients,
        "subject": subject,
        "html": html_body,
        "text": text_body,
    }
    body_bytes = json.dumps(payload).encode("utf-8")

    def _post(key: str | None) -> dict:
        headers = {
            "Authorization": f"Bearer {api_key.strip()}",
            "Content-Type": "application/json",
            "User-Agent": RESEND_USER_AGENT,
        }
        if key:
            headers["Idempotency-Key"] = _sanitize_idempotency_key(key)
        request = urllib.request.Request(RESEND_URL, data=body_bytes, method="POST",
                                         headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                raw = response.read()
        except urllib.error.HTTPError as exc:  # FIRST: it is also a URLError
            detail = ""
            with exc, contextlib.suppress(Exception):
                detail = exc.read()[:400].decode("utf-8", "replace")
            raise _classify_resend_http_error(exc.code, detail, api_key,
                                              recipients) from exc
        except (urllib.error.URLError, TimeoutError, OSError,
                http.client.HTTPException) as exc:
            raise ResendPushError(_scrub_text(
                f"resend request failed: {exc}", api_key, recipients)) from exc
        try:
            parsed = json.loads(raw.decode("utf-8", "replace"))
        except ValueError as exc:
            raise ResendPushError(_scrub_text(
                f"resend returned a non-JSON body: {exc}", api_key,
                recipients)) from exc
        # 2xx WITHOUT an id is NOT a delivery: Resend answers an accepted message
        # with `{"id": "..."}`, so an id-less 2xx means something else answered
        # (a proxy, a captive portal) and treating it as sent would silence the
        # page while nothing was queued.
        if not isinstance(parsed, dict) or not parsed.get("id"):
            raise ResendPushError(_scrub_text(
                f"resend accepted the message without an id: {parsed!r}", api_key,
                recipients))
        return parsed

    try:
        return _post(idempotency_key)
    except _DedupedResend:
        # Already accepted under this key (Resend caches 24 h). Treated as a
        # DELIVERY, never as a failure and never retried.
        return {"id": None, "deduped": True}
    except ResendQuotaExceededError:
        raise
    except ResendPushError as first:
        if not isinstance(first, _RetryableResendError):
            raise
        # One bounded retry, SAME idempotency key: a 409 cannot result, and a
        # rate limit that clears on the next second costs one extra request.
        try:
            result = _post(idempotency_key)
        except _DedupedResend:
            return {"id": None, "deduped": True}
        if not result.get("id"):
            raise ResendPushError(_scrub_text(
                f"resend accepted the retry without an id ({type(first).__name__})",
                api_key, recipients)) from first
        return result


class _DedupedResend(Exception):
    """HTTP 409 ``invalid_idempotent_request`` — already accepted under this key."""


class _RetryableResendError(ResendPushError):
    """A 429 ``rate_limit_exceeded`` — retrying once is correct."""


def _scrub_text(text: str, api_key: str, recipients: Sequence[str]) -> str:
    out = text
    if api_key and len(api_key) >= 3:
        out = out.replace(api_key.strip(), "[redacted]")
    for address in recipients:
        if address:
            out = out.replace(address, "[redacted]")
    return out


def _classify_resend_http_error(status: int, detail: str, api_key: str,
                                recipients: Sequence[str]) -> Exception:
    """Map one Resend HTTP failure onto the taxonomy the caller acts on."""
    scrubbed = _scrub_text(detail, api_key, recipients)
    lowered = detail.lower()
    if status == 429:
        if "daily_quota_exceeded" in lowered or "monthly_quota_exceeded" in lowered:
            return ResendQuotaExceededError(_scrub_text(
                "resend quota exhausted "
                f"(HTTP 429 {detail[:120]}); resets at 00:00 UTC — the next run "
                "after that retries", api_key, recipients))
        return _RetryableResendError(
            f"resend rate limited (HTTP 429 {scrubbed})")
    if status == 409 and "invalid_idempotent_request" in lowered:
        # Already accepted under this key with a different body. The send DID
        # happen — reported as a delivery, never retried.
        return _DedupedResend(scrubbed)
    return ResendPushError(f"resend rejected the message (HTTP {status}): {scrubbed}")


# ── delivery ─────────────────────────────────────────────────────────────────

TelegramSender = Callable[[str], object]
EmailSender = Callable[[str, str, str], object]


def telegram_sender_from_env() -> TelegramSender | None:
    token = (os.environ.get("TELEGRAM_BOT_TOKEN") or "").strip()
    chat_id = (os.environ.get("TELEGRAM_CHAT_ID") or "").strip()
    if not token or not chat_id:
        return None

    def _send(text: str) -> object:
        return send_message(token, chat_id, text)

    return _send


def email_sender_from_env() -> EmailSender | None:
    api_key = (os.environ.get("RESEND_API_KEY") or "").strip()
    recipients = _split_recipients(os.environ.get("BILLING_NOTIFY_TO") or "")
    if not api_key or not recipients:
        return None

    def _send(subject: str, text: str, idempotency_key: str) -> object:
        return send_resend_email(api_key, recipients, subject,
                                 text_to_html(text), text,
                                 idempotency_key=idempotency_key)

    return _send


def text_to_html(text: str) -> str:
    """Minimal, escaped HTML — the email is plain operational fact, not a template.

    Declared HERE, beside the shared Resend contract, and imported by
    ``tortoise/operator_alert.py`` for its billing-exhausted leg: one owner for one
    invariant, which is the same rule the endpoint/UA constants follow.
    """
    import html as _html

    body = _html.escape(text).replace("\n", "<br>\n")
    return (
        '<div style="font-family:Helvetica,Arial,sans-serif;font-size:14px;'
        'line-height:1.5;">' + body + "</div>")


def _report(body: object) -> bool:
    """A sender's return value → did this channel actually deliver?

    Telegram: the Bot API body must carry ``ok: true`` (the sender already raises
    otherwise — this is the belt). Email: Resend returns an ``id``, or
    ``deduped: True`` for the 409 path, which IS a delivery.
    """
    if body is None:
        return False
    if isinstance(body, Mapping):
        if body.get("deduped") is True:
            return True
        if body.get("ok") is True:
            return True
        return bool(body.get("id"))
    return True


def _deliver(tier: str, amount: Decimal, balance: ProviderBalance,
             channels: Sequence[str], *, sender_telegram: TelegramSender | None,
             sender_email: EmailSender | None, provider: str, episode: int,
             retry: bool = False,
             detail: Mapping[str, object] | None = None) -> dict[str, bool]:
    """Send to each channel INDEPENDENTLY. One channel's failure never blocks the other.

    The email idempotency key is ``provider-balance:<provider>:<tier>:ep<episode>``
    — EPISODE-scoped, not day-scoped. A day-scoped key would let Resend's 24 h
    cache swallow a REAL second page: a tier that re-armed and re-fired on the
    same day is a new episode and must be delivered. A retry keeps the episode
    (only a re-arm increments it), so a retry reuses the key.

    ⛔ The BODY is no longer byte-identical across a retry (``retry=True`` relabels
    the frozen reading as a past one — see ``_telegram_text``), so a retry whose
    FIRST attempt Resend had actually accepted comes back as HTTP 409
    ``invalid_idempotent_request``. That is handled as a DELIVERY
    (``_DedupedResend`` → ``{"deduped": True}``), not retried — so the truthful
    wording costs nothing but correctness.
    """
    results: dict[str, bool] = {}
    for channel in channels:
        try:
            if channel == CHANNEL_TELEGRAM:
                if sender_telegram is None:
                    results[channel] = False
                    continue
                body = sender_telegram(
                    _telegram_text(provider, tier, amount, balance, detail,
                                   retry=retry))
                results[channel] = _report(body)
            elif channel == CHANNEL_EMAIL:
                if sender_email is None:
                    results[channel] = False
                    continue
                subject, text = _email_message(provider, tier, amount, balance,
                                               detail, retry=retry)
                body = sender_email(
                    subject, text,
                    f"provider-balance:{provider}:{tier}:ep{episode}")
                results[channel] = _report(body)
            else:  # pragma: no cover - defensive: CHANNELS is a closed tuple
                results[channel] = False
        except Exception as exc:
            logger.error("provider balance: %s channel failed (%s)", channel,
                         scrub_error(exc))
            results[channel] = False
    return results


#: Per-provider wording. OpenRouter's figure is a KEY allowance, not the prepaid
#: account balance (owner decision #16060), so every surface that names it says so —
#: an operator who reads "$99 left" on the backup key as the account balance would
#: make exactly the wrong top-up decision.
_PROVIDER_COPY: dict[str, dict[str, str]] = {
    PROVIDER_DEEPSEEK: {
        "monitor_telegram":
            "the balance monitor is BLIND: {error_type} — no balance reading this "
            "poll. Hosted credits are UNKNOWN (not necessarily fine).",
        "monitor_subject": "balance monitor BLIND — hosted credits unknown",
        "monitor_email":
            "The out-of-band DeepSeek balance monitor could not read the balance "
            "({error_type}). This is a monitor failure, not a balance reading: "
            "hosted credits are UNKNOWN. Check DEEPSEEK_API_KEY and the endpoint.",
        "remaining": "remaining",
    },
    PROVIDER_OPENROUTER: {
        "monitor_telegram":
            "the OpenRouter backup key allowance monitor is BLIND: {error_type} — "
            "no key reading this poll. The remaining OpenRouter backup key "
            "allowance is UNKNOWN (not necessarily fine).",
        "monitor_subject":
            "OpenRouter allowance monitor BLIND — key allowance unknown",
        "monitor_email":
            "The out-of-band OpenRouter backup key allowance monitor could not read "
            "GET /api/v1/key ({error_type}). This is a monitor failure, not an "
            "allowance reading: the remaining OpenRouter backup key allowance is "
            "UNKNOWN. Check OPENROUTER_API_KEY and the endpoint.",
        "remaining": "remaining key allowance",
    },
}


def _copy(provider: str) -> dict[str, str]:
    try:
        return _PROVIDER_COPY[provider]
    except KeyError as exc:
        # Same polarity as Thresholds.from_env: an unknown provider is a
        # configuration error, never a silent fall back to DeepSeek's copy under
        # another provider's name (which would report a green check from the wrong
        # account).
        raise ConfigurationError(f"unknown provider: {provider!r}") from exc


#: Severity labels, one map per provider. Declared as a map (not an `if`) so an
#: unknown provider is REFUSED rather than silently rendering another provider's
#: product on the first line of a page — the same polarity as :func:`_copy`.
_TIER_LABELS: dict[str, dict[str, str]] = {
    PROVIDER_DEEPSEEK: {
        TIER_CRITICAL: "CRITICAL — hosted LLM credits are EXHAUSTED",
        TIER_URGENT: "URGENT — hosted LLM credits below the urgent threshold",
        TIER_WARN: "WARNING — hosted LLM credits below the warning threshold",
    },
    PROVIDER_OPENROUTER: {
        TIER_CRITICAL: "CRITICAL — OpenRouter backup key allowance EXHAUSTED",
        TIER_URGENT:
            "URGENT — OpenRouter backup key allowance below the urgent threshold",
        TIER_WARN:
            "WARNING — OpenRouter backup key allowance below the warning threshold",
    },
}


def _tier_label(tier: str, provider: str = PROVIDER_DEEPSEEK) -> str:
    try:
        labels = _TIER_LABELS[provider]
    except KeyError as exc:
        raise ConfigurationError(f"unknown provider: {provider!r}") from exc
    return labels.get(tier, tier)


def _telegram_text(provider: str, tier: str, amount: Decimal,
                   balance: ProviderBalance,
                   detail: Mapping[str, object] | None,
                   *, retry: bool = False) -> str:
    """The page body.

    ``retry=True`` means this is a SECOND attempt for a tier that already fired,
    so ``amount`` is the reading FROZEN at first detection rather than the current
    balance. The wording says so: a present-tense "remaining: $40" printed two
    polls later is a page asserting something that may no longer be true, which is
    how an operator learns to ignore the channel. (The frozen amount also keeps the
    idempotency KEY stable; the body drifting is handled on the Resend side as a
    409 that reads as "already accepted" — see ``_deliver``.)
    """
    copy = _copy(provider)
    lines = [f"[provider-balance] {_tier_label(tier, provider)}",
             f"provider: {provider}"]
    if provider == PROVIDER_OPENROUTER:
        lines.append("scope: remaining key allowance (not the prepaid account "
                     "balance)")
    if detail:
        for key in sorted(detail):
            lines.append(f"{key}: {detail[key]}")
        return "\n".join(lines)
    lines.append(f"currency: {balance.currency}")
    if not balance.is_available:
        lines.append("the provider reports is_available=false")
    elif retry:
        lines.append(f"{copy['remaining']} when first detected: "
                     f"{balance.currency} {amount}")
        lines.append("(a delivery to the other channel failed and is being "
                     "retried; the current balance may already be higher)")
    else:
        # The number IS the message here — operator Telegram is private
        # (a bot chat), unlike the public Actions log.
        lines.append(f"{copy['remaining']}: {balance.currency} {amount}")
    if tier != TIER_CRITICAL and not retry:
        lines.append(
            "tier persisted in R2; no repeat page while the balance stays "
            "inside it, and it re-arms above threshold + hysteresis")
    return "\n".join(lines)


def _email_message(provider: str, tier: str, amount: Decimal,
                   balance: ProviderBalance,
                   detail: Mapping[str, object] | None,
                   *, retry: bool = False) -> tuple[str, str]:
    subject = f"[tortoise] {_tier_label(tier, provider)} ({balance.currency})"
    return subject, _telegram_text(provider, tier, amount, balance, detail,
                                   retry=retry)


# ── the monitor ──────────────────────────────────────────────────────────────


@dataclasses.dataclass
class MonitorResult:
    exit_code: int
    summary: dict


class BalanceMonitor:
    """One poll of a provider's balance/allowance, with the durable ratchet as its
    memory."""

    def __init__(self, *, thresholds: Thresholds,
                 fetcher: BalanceFetcher,
                 storage: StateStore | None,
                 storage_error: str | None = None,
                 sender_telegram: TelegramSender | None = None,
                 sender_email: EmailSender | None = None,
                 dry_run: bool = False,
                 provider: str = PROVIDER_DEEPSEEK,
                 now: datetime.datetime | None = None):
        self.thresholds = thresholds
        self.fetcher = fetcher
        self.storage = storage
        self.storage_error = storage_error
        if provider not in PROVIDERS:
            raise ConfigurationError(f"unknown provider: {provider!r}")
        self.sender_telegram = sender_telegram
        self.sender_email = sender_email
        self.dry_run = dry_run
        self.provider = provider
        self._now = now

    # -- helpers ------------------------------------------------------------
    @property
    def available_channels(self) -> tuple[str, ...]:
        channels: list[str] = []
        if self.sender_telegram is not None:
            channels.append(CHANNEL_TELEGRAM)
        if self.sender_email is not None:
            channels.append(CHANNEL_EMAIL)
        return tuple(channels)

    def _now_utc(self) -> datetime.datetime:
        return self._now or datetime.datetime.now(datetime.UTC)

    def _utc_day(self) -> str:
        return self._now_utc().strftime("%Y-%m-%d")

    def _persist(self, state: Mapping[str, object]) -> bool:
        if self.storage is None:
            return False
        try:
            write_balance_status(self.storage, state, self.provider)
            return True
        except Exception as exc:
            logger.error("provider balance: state write failed (%s)", scrub_error(exc))
            return False

    def run(self) -> MonitorResult:
        state: dict | None = None
        storage_error = self.storage_error
        if self.storage is not None and storage_error is None:
            try:
                state = read_balance_status(self.storage, self.provider)
            except Exception as exc:
                storage_error = scrub_error(exc)
                logger.error("provider balance: state read failed (%s)",
                             storage_error)
        try:
            balance = self.fetcher.fetch()
        except BalanceFetchError as exc:
            return self._on_fetch_failure(exc, state, storage_error)
        if balance.provider != self.provider:
            # The state KEY, the copy, the labels and the delivery ids all come
            # from `self.provider`; the reading carries its own. If a wiring
            # mistake ever pairs them differently, the run would write one
            # provider's figures into the other's object under its own name — so
            # refuse the mixed reading instead of assuming the two agree.
            return self._on_fetch_failure(
                BalanceFetchError(
                    f"the fetcher reported provider {balance.provider!r} for a "
                    f"{self.provider!r} poll — refusing a mixed reading"),
                state, storage_error)
        return self._on_balance(balance, state, storage_error)

    # -- fetch failure ------------------------------------------------------
    def _on_fetch_failure(self, exc: BalanceFetchError, state: dict | None,
                          storage_error: str | None) -> MonitorResult:
        working = copy.deepcopy(state) if state else empty_state(
            self.provider, self.thresholds.currency)
        failures = int(working.get("consecutive_failures") or 0) + 1
        working["consecutive_failures"] = failures
        immediate = isinstance(exc, BalanceAuthError)
        should_page = immediate or failures >= FAILURE_ALERT_THRESHOLD
        monitor_error = working.get("monitor_error")
        if not isinstance(monitor_error, dict):
            monitor_error = {"latched": False, "notified_at": None}
            working["monitor_error"] = monitor_error
        notified_at = None
        if should_page:
            last = monitor_error.get("notified_at")
            notified_at = self._parse_iso(last)
            if notified_at is not None and not self._cooldown_elapsed(notified_at):
                should_page = False
        channels: dict[str, str] = {
            channel: ("configured" if channel in self.available_channels
                      else "not_configured")
            for channel in CHANNELS}
        if should_page and not self.dry_run:
            results = self._page_monitor_error(exc)
            for name, ok in results.items():
                channels[name] = "sent" if ok else "failed"
            fired = self._now_utc().isoformat()
            monitor_error["latched"] = True
            monitor_error["notified_at"] = fired
            working["monitor_error"] = monitor_error
        elif should_page:
            # DRY RUN: evaluate, decide — and MUTATE NOTHING. The drill must not
            # advance the persisted failure streak (a drill would then make the
            # next real poll page "the monitor is BLIND" one failure early), and it
            # must not latch or timestamp anything. This arm previously set the
            # latch and fell through to the unconditional persist below, which a
            # `workflow_dispatch(dry_run: true)` — the documented drill for a
            # rotated credential, i.e. exactly when the fetch fails — turned into
            # three real R2 writes (review P1).
            for channel in self.available_channels:
                channels[channel] = "dry_run"
        logger.error("provider balance: could not read the %s reading (%s); "
                     "consecutive_failures=%d page=%s", self.provider,
                     scrub_error(exc), failures, should_page)
        if self.dry_run:
            # `skips all sends and R2 WRITES` is the contract on every path, not
            # only the happy one.
            logger.info("provider balance: dry run — state not written")
        else:
            self._persist(working)
        summary = {
            "provider": self.provider,
            "status": "auth_failed" if immediate else "fetch_failed",
            "tier": None,
            "is_available": None,
            "unlimited": None,
            "currency": self.thresholds.currency,
            "channels": channels,
            "state": {"consecutive_failures": failures,
                      "latched": sorted(working.get("tiers") or {})},
            "r2": "degraded" if storage_error else "ok",
            "dry_run": self.dry_run,
        }
        return MonitorResult(exit_code=1, summary=summary)

    def _page_monitor_error(self, exc: BalanceFetchError) -> dict[str, bool]:
        """Page BOTH channels that the monitor is blind. Day-scoped idempotency."""
        detail = {"monitor": "balance-unreadable",
                  "error_type": type(exc).__name__}
        copy = _copy(self.provider)
        results: dict[str, bool] = {}
        day = self._utc_day()
        for channel in self.available_channels:
            try:
                if channel == CHANNEL_TELEGRAM and self.sender_telegram is not None:
                    self.sender_telegram(
                        "[provider-balance] "
                        + copy["monitor_telegram"].format(
                            error_type=detail["error_type"]))
                    results[channel] = True
                elif channel == CHANNEL_EMAIL and self.sender_email is not None:
                    body = self.sender_email(
                        f"[tortoise] {copy['monitor_subject']}",
                        copy["monitor_email"].format(
                            error_type=detail["error_type"]),
                        f"provider-balance:{self.provider}:monitor-error:{day}")
                    results[channel] = _report(body)
            except Exception as send_exc:
                logger.error("provider balance: monitor-error page via %s failed (%s)",
                             channel, scrub_error(send_exc))
                results[channel] = False
        return results

    def _parse_iso(self, raw: object) -> datetime.datetime | None:
        if not isinstance(raw, str) or not raw:
            return None
        with contextlib.suppress(ValueError):
            parsed = datetime.datetime.fromisoformat(raw)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=datetime.UTC)
            return parsed
        return None

    def _cooldown_elapsed(self, notified_at: datetime.datetime) -> bool:
        return (self._now_utc() - notified_at).total_seconds() >= MONITOR_ERROR_COOLDOWN_S

    # -- the happy path -----------------------------------------------------
    def _on_balance(self, balance: ProviderBalance, state: dict | None,
                    storage_error: str | None) -> MonitorResult:
        if balance.unlimited:
            # Loud, not silent: an uncapped key means this arm can never page a
            # low allowance, so "green every poll" must not be read as "watched".
            # Metadata only — no figure, no credential.
            logger.warning(
                "provider balance: %s reports NO key-level allowance cap "
                "(unlimited) — this poll confirms nothing about the allowance; "
                "configure a per-key limit to arm the tiers", self.provider)
        if storage_error is not None:
            return self._on_degraded_storage(balance, storage_error)
        channels = self.available_channels
        working = copy.deepcopy(state) if state else empty_state(
            self.provider, balance.currency)
        monitor_error = working.get("monitor_error")
        if isinstance(monitor_error, dict) and monitor_error.get("latched"):
            # Recovery: the monitor can see again. Auto-clear, so the NEXT
            # blindness pages immediately instead of waiting out a stale cooldown.
            working["monitor_error"] = {"latched": False, "notified_at": None}
        working["consecutive_failures"] = 0

        cold_start = state is None
        prior_tiers = copy.deepcopy(working.get("tiers") or {})
        decision = evaluate(balance, self.thresholds, working,
                           available_channels=channels, provider=self.provider)
        working = decision.state
        status = "ok"
        # `not_configured` must mean "no credentials", never "nothing happened
        # this poll": a clean run that reported every configured channel as
        # `not_configured` read as a deaf monitor beside `status: ok` (review P2).
        channel_status: dict[str, str] = {
            channel: ("configured" if channel in channels else "not_configured")
            for channel in CHANNELS}
        exit_code = 0
        if not channels and not self.dry_run:
            # Fail CLOSED: a monitor with no channel is deaf, and a green run
            # would read as "credits are fine".
            logger.error("provider balance: no alert channel configured "
                         "(TELEGRAM_BOT_TOKEN/TELEGRAM_CHAT_ID and "
                         "RESEND_API_KEY/BILLING_NOTIFY_TO are both incomplete) — "
                         "exiting non-zero rather than reporting a silent OK")
            exit_code = 1
            status = "no_channels"

        if decision.alert_tier is not None:
            tier = decision.alert_tier
            # `or` would discard a FROZEN $0 — the canonical critical reading is
            # Decimal("0"), which is falsy — and the retry would then print the
            # LIVE balance as "when first detected", the exact inversion the retry
            # wording exists to prevent.
            amount = (decision.alert_balance
                      if decision.alert_balance is not None
                      else balance.total_balance)
            # `no_channels` is the more actionable verdict and must survive: a
            # low balance with nowhere to send it is still a deaf monitor.
            if status != "no_channels":
                status = "low_balance"
            if self.dry_run:
                channel_status = {channel: "dry_run" for channel in decision.channels}
            else:
                # A RETRY is any attempt for a tier that already had one — a tier
                # whose page failed on EVERY channel never latches, and keying on
                # `latched` alone worded every one of its attempts as a first send
                # (a present-tense figure that may be stale, plus a footer that
                # promises no repeat on a poll that IS repeating).
                retrying = ((prior_tiers.get(tier) or {})
                            .get("initial_balance") is not None)
                results = _deliver(
                    tier, amount, balance, decision.channels,
                    sender_telegram=self.sender_telegram,
                    sender_email=self.sender_email,
                    provider=self.provider,
                    episode=int(working.get("episode") or 0),
                    retry=retrying)
                working = record_delivery(working, tier, results)
                for channel in CHANNELS:
                    if channel in results:
                        channel_status[channel] = "sent" if results[channel] else "failed"
                if any(not ok for ok in results.values()):
                    exit_code = 1
        abandoned = _abandoned_channels(working, channels)
        if abandoned and status != "no_channels":
            # The published SUMMARY must not read green while a leg is dead —
            # `status` and `channels` contradicting each other is the same
            # self-contradiction this module refuses everywhere else.
            status = "channel_abandoned"
        for channel, abandoned_tier in abandoned.items():
            # An abandoned channel is a DURABLE fact, not a transient: it must keep
            # EVERY later run red, or the monitor reports green for ever while one
            # of its two legs is dead — the silent-skip class in channel clothing.
            # Scanned across all latched tiers, not only this poll's, so the fact
            # survives the poll that gave up on it (review P2).
            channel_status[channel] = "abandoned"
            exit_code = 1
            # Per TIER, not globally: with telegram abandoned on one tier and
            # email on another (each tier's alert delivered on its OTHER channel),
            # a global count would say "NO channel delivered" on both — measurably
            # false on both.
            delivered_elsewhere = any(
                isinstance(record, Mapping) and record.get("sent")
                for channel_name, record in
                ((working["tiers"][abandoned_tier].get("channels") or {})
                 .items() if isinstance(working["tiers"].get(abandoned_tier), Mapping)
                 else ())
                if channel_name != channel and channel_name in channels)
            carried = ("the other channel carries that alert" if delivered_elsewhere
                       else "NO channel delivered this alert")
            logger.error(
                "provider balance: %s channel ABANDONED after %d attempts for tier "
                "%s — %s, and this run stays red until the channel is repaired",
                channel, MAX_CHANNEL_ATTEMPTS, abandoned_tier, carried)
        if not self.dry_run and not self._persist(working):
            exit_code = 1
        summary = {
            "provider": self.provider,
            "status": status,
            "tier": decision.alert_tier,
            "is_available": balance.is_available,
            "unlimited": balance.unlimited,
            "currency": balance.currency,
            "channels": channel_status,
            "state": {
                "cleared": list(decision.cleared),
                "superseded": list(decision.superseded),
                # `decision.cold_start` is measured against the state `evaluate` was
                # HANDED, and the monitor hands it a never-None working copy — so it
                # was always false here and a first run, a corrupt object and a warm
                # poll were indistinguishable in the log.
                "cold_start": cold_start,
                "latched": decision.summary()["latched"],
            },
            "r2": "ok",
            "dry_run": self.dry_run,
        }
        return MonitorResult(exit_code=exit_code, summary=summary)

    # -- R2 outage ----------------------------------------------------------
    def _on_degraded_storage(self, balance: ProviderBalance,
                             storage_error: str) -> MonitorResult:
        """R2 is down: never read that as empty state.

        A missing state object means the ratchet has no memory, so the SAME tier
        would page on every poll for as long as the outage lasts. Instead:

        * a CRITICAL balance pages BOTH channels with a value-free payload.
          ⛔ The EMAIL leg is ONE PER UTC DAY (the key Resend caches for 24 h);
          the TELEGRAM leg REPEATS EACH POLL, because the thing that would
          remember "already paged today" is the very store that is down, and the
          run is a fresh process every 30 minutes. That is stated rather than
          implied: a critical balance is a serving outage, so the loud side of the
          trade is the correct one — but nobody should read this as day-deduped;
        * a lower tier sends the EMAIL leg only — Telegram is the paging channel
          and a repeat every 30 minutes at a NON-critical tier would train the
          operator to ignore it;
        * a healthy balance logs the scrubbed storage error and exits non-zero
          (a broken state store is not a green run).
        """
        breached = [tier for tier in TIER_ORDER
                    if tier_breached(tier, balance, self.thresholds)]
        deepest = breached[0] if breached else None
        status = "r2_degraded"
        channel_status: dict[str, str] = {
            channel: ("configured" if channel in self.available_channels
                      else "not_configured")
            for channel in CHANNELS}
        # The degraded payload is value-free by construction (the balance and the
        # clock would drift it into a Resend 409), so it carries a zero-balance
        # placeholder rather than the reading.
        placeholder = ProviderBalance(
            provider=self.provider, currency=self.thresholds.currency,
            total_balance=Decimal("0"), is_available=balance.is_available)
        if deepest is not None:
            wanted = (CHANNELS if deepest == TIER_CRITICAL else (CHANNEL_EMAIL,))
            wanted = tuple(channel for channel in wanted
                           if channel in self.available_channels)
            detail = {"monitor": "storage-unavailable", "tier": deepest,
                      "is_available": balance.is_available}
            for channel in wanted:
                if self.dry_run:
                    channel_status[channel] = "dry_run"
                else:
                    channel_status[channel] = (
                        "sent" if self._deliver_degraded(deepest, channel,
                                                         placeholder, detail)
                        else "failed")
        logger.error("provider balance: R2 state is unavailable (%s); tier=%s "
                     "channels=%s", storage_error, deepest, channel_status)
        summary = {
            "provider": self.provider,
            "status": status,
            "tier": deepest,
            "is_available": balance.is_available,
            "unlimited": balance.unlimited,
            "currency": balance.currency,
            "channels": channel_status,
            "state": {"degraded": True, "latched": []},
            "r2": "degraded",
            "dry_run": self.dry_run,
        }
        return MonitorResult(exit_code=1, summary=summary)

    def _deliver_degraded(self, tier: str, channel: str,
                          placeholder: ProviderBalance,
                          detail: Mapping[str, object]) -> bool:
        """One day-scoped send on a degraded run.

        The payload is deliberately FREE of the balance and the clock: Resend
        caches the idempotency key for 24 h and refuses a reused key whose payload
        drifted, so a payload that carried a moving number would turn every retry
        into a 409 instead of a page.
        """
        day = self._utc_day()
        key = f"provider-balance:{self.provider}:r2-degraded-{tier}:{day}"
        try:
            if channel == CHANNEL_TELEGRAM and self.sender_telegram is not None:
                return _report(self.sender_telegram(
                    _telegram_text(self.provider, tier, Decimal("0"),
                                   placeholder, detail)))
            if channel == CHANNEL_EMAIL and self.sender_email is not None:
                subject, text = _email_message(
                    self.provider, tier, Decimal("0"), placeholder, detail)
                return _report(self.sender_email(subject, text, key))
        except Exception as exc:
            logger.error("provider balance: degraded %s page failed (%s)", channel,
                         scrub_error(exc))
        return False


def public_summary(result: MonitorResult) -> str:
    """The one line this module prints to stdout — metadata ONLY.

    Never the balance, never a recipient, never an exception message: a GitHub
    Actions log on a PUBLIC repository is a publication, and the balance history of
    the hosted product is not something to publish.
    """
    return scrub(json.dumps(result.summary, sort_keys=True))


# ── entry point ──────────────────────────────────────────────────────────────


def _fetcher_for(provider: str, currency: str) -> BalanceFetcher:
    """The ONE provider → (credential, endpoint, parser) selection."""
    if provider == PROVIDER_OPENROUTER:
        return OpenRouterBalanceFetcher(os.environ.get("OPENROUTER_API_KEY"),
                                        currency=currency)
    if provider == PROVIDER_DEEPSEEK:
        return DeepSeekBalanceFetcher(os.environ.get("DEEPSEEK_API_KEY"),
                                      currency=currency)
    raise ConfigurationError(f"unknown provider: {provider!r}")


def build_monitor(*, dry_run: bool,
                  provider: str = PROVIDER_DEEPSEEK) -> BalanceMonitor:
    """Wire the production dependencies from the environment.

    ``provider`` comes from the CLI (the workflow invokes this once per provider),
    and it selects the FETCHER, the THRESHOLD env names and the private state
    object together — so a run cannot poll one provider and page another's tiers.
    """
    if provider not in PROVIDERS:
        raise ConfigurationError(f"unknown provider: {provider!r}")
    thresholds = Thresholds.from_env(provider)
    storage: StateStore | None = None
    storage_error: str | None = None
    try:
        storage = StdlibR2Store()
    except StorageConfigError as exc:
        # NOT a cold start: with no store there is no memory, and the degraded
        # path below is what keeps that from re-paging every tier each poll.
        storage_error = scrub_error(exc)
    return BalanceMonitor(
        thresholds=thresholds,
        fetcher=_fetcher_for(provider, thresholds.currency),
        storage=storage,
        storage_error=storage_error,
        sender_telegram=telegram_sender_from_env(),
        sender_email=email_sender_from_env(),
        dry_run=dry_run,
        provider=provider,
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python3 -m tortoise.provider_balance",
        description="Poll a hosted provider's credit balance (or the OpenRouter "
                    "backup key allowance) and page the operator as it crosses "
                    "the configured tiers.")
    parser.add_argument("--provider", choices=PROVIDERS,
                        default=PROVIDER_DEEPSEEK,
                        help="which provider to monitor (default: deepseek — the "
                             "original scheduled command)")
    parser.add_argument("--dry-run", action="store_true",
                        help="Poll and evaluate, but send nothing and write no state")
    args = parser.parse_args(argv)
    provider = args.provider
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s provider-balance %(message)s")
    dry_run = bool(args.dry_run) or env_flag(DRY_RUN_ENV, False)
    try:
        monitor = build_monitor(dry_run=dry_run, provider=provider)
    except ConfigurationError as exc:
        # A bad threshold makes every comparison meaningless: refuse rather than
        # compare against a number nobody chose.
        logger.error("provider balance: configuration refused (%s)", scrub_error(exc))
        print(scrub(json.dumps({"provider": provider,
                                "status": "config_error",
                                "dry_run": dry_run}, sort_keys=True)))
        return 2
    result = monitor.run()
    print(public_summary(result))
    return result.exit_code


if __name__ == "__main__":  # pragma: no cover - module entry point
    sys.exit(main())
