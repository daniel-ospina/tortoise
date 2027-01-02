"""Signup acquisition attribution — bounded UTM persistence across auth (#17903).

The auth surface captures the five marketing UTM parameters on the way into
signup and carries them across the OAuth PKCE round trip in the D1 flow row
(``website/apps/dashboard/functions/auth/start.ts``). This module is the
server-side twin of that client sanitizer and owns the small Supabase table
(``public.signup_acquisition``) the signup record lands in:

  * ``record_oauth_signup`` — upserts the row created by the
    ``record_oauth_signup`` trigger with the provider + UTM the callback
    forwarded. Used by the single-use #17703 receipt claim, so at most one
    call writes it per account.
  * ``record_email_signup`` — inserts the row for an email account created by
    ``POST /v1/signup/email``.
  * ``claim_x_conversion`` — atomically consumes the one-time OAuth signup
    marker (``x_conversion_pending``) so the post-OAuth landing can fire the
    client-side X ``x_signup`` dataLayer event exactly once.
  * ``utm_for_user`` — reads the bounded UTM set for Stripe Checkout metadata.

Consent framing (#528 / #736 / #17704): this is operational account telemetry
(account/usage metadata covered by the privacy policy), NOT consent-gated
client-side analytics. The X pixel conversion stays client-side and only fires
through the consent-gated GTM container.

Every operation is fail-safe at the call sites: telemetry/attribution must
never break signup, login or checkout.
"""
from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta

SIGNUP_ACQUISITION_TABLE = "signup_acquisition"

#: The one-time X conversion marker belongs to the signup flow, not a later
#: return visit: a stale unclaimed row (abandoned landing, fetch failure) is
#: not claimable after this window.
X_CONVERSION_WINDOW_S = 3600

#: The only acquisition keys accepted from a URL, request body or Stripe
#: metadata. Never a passthrough — an unknown key is dropped, not stored.
UTM_KEYS = (
    "utm_source",
    "utm_medium",
    "utm_campaign",
    "utm_content",
    "utm_term",
)

#: Per-value bound. Matches the dashboard's ``UTM_VALUE_MAX`` and the table's
#: CHECK constraints; a longer value is truncated rather than dropped.
UTM_VALUE_MAX = 256

#: Printable, URL-ish campaign vocabulary (kept byte-identical to the
#: dashboard's ``_shared/auth/utm.ts`` regex). Control characters and HTML/CSS
#: delimiters are rejected outright, never escaped into logs or HTML.
_UTM_VALUE_RE = re.compile(r"^[A-Za-z0-9._~+\-:=% ]+$")

#: Exactly the set JavaScript's ``String.prototype.trim()`` strips (ECMAScript
#: WhiteSpace + LineTerminator). Python's ``str.strip()`` strips a DIFFERENT
#: set — it adds the C0 separators ``\x1c``-``\x1f`` and NEL ``\x85`` and misses
#: BOM ``\ufeff`` — so a plain ``.strip()`` accepted server-side ``"\x1cabc"``
#: that the three browser twins drop, and dropped ``"\ufeffabc"`` they accept.
#: ``tests/test_18056_utm_forward.py`` pins the four twins to one trim set.
UTM_TRIM_CHARS = (
    "\t\n\x0b\x0c\r \u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006"
    "\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000\ufeff"
)

_X_CONVERSION_FIELDS = ("user_id", "provider")


def normalize_utm(raw: object) -> dict[str, str]:
    """Return the bounded, allowlisted subset of ``raw`` (fail-closed).

    Accepts a dict (JSON body / Stripe metadata); anything else yields ``{}``.
    Each value is trimmed, capped at
    ``UTM_VALUE_MAX`` and rejected unless it matches the printable campaign
    vocabulary. Empty values are omitted, never stored as ``""``.
    """
    if not isinstance(raw, dict):
        return {}
    out: dict[str, str] = {}
    for key in UTM_KEYS:
        value = raw.get(key)
        if not isinstance(value, str):
            continue
        value = value.strip(UTM_TRIM_CHARS)
        if not value:
            continue
        value = value[:UTM_VALUE_MAX]
        if not _UTM_VALUE_RE.fullmatch(value):
            continue
        out[key] = value
    return out


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def record_oauth_signup(
    cp, user_id: str, provider: str, utm: object = None
) -> bool:
    """Attach the callback's provider/UTM to a new OAuth signup's row.

    The row is normally inserted by the ``record_oauth_signup`` trigger when
    GoTrue creates the account; the upsert fallback covers a trigger failure.
    Returns True when the row is stored, False otherwise (caller may ignore —
    attribution is best-effort).
    """
    if not isinstance(user_id, str) or not user_id:
        return False
    values = normalize_utm(utm)
    update: dict[str, object] = {
        "provider": provider if provider in ("google", "github") else "",
        **values,
    }
    rows = cp.query(
        SIGNUP_ACQUISITION_TABLE,
        method="PATCH",
        filters=[("user_id", "eq", user_id)],
        json_body=update,
        select=_X_CONVERSION_FIELDS,
    )
    if rows:
        return True
    row = {
        "user_id": user_id,
        "provider": update["provider"],
        **values,
        "x_conversion_pending": provider in ("google", "github"),
        "created_at": _now_iso(),
    }
    cp.query(SIGNUP_ACQUISITION_TABLE, method="POST", json_body=row)
    return True


def record_email_signup(
    cp, user_id: str, utm: object = None
) -> bool:
    """Insert the signup record for an email account created server-side."""
    if not isinstance(user_id, str) or not user_id:
        return False
    row = {
        "user_id": user_id,
        "provider": "email",
        **normalize_utm(utm),
        "x_conversion_pending": False,
        "created_at": _now_iso(),
    }
    cp.query(SIGNUP_ACQUISITION_TABLE, method="POST", json_body=row)
    return True


def claim_x_conversion(cp, user_id: str) -> bool:
    """Atomically consume the one-time OAuth X signup marker.

    One UPDATE matches only an unclaimed pending row created inside
    ``X_CONVERSION_WINDOW_S``, so concurrent callers and a later return login
    see at most one winner. Returns True only for the winner.
    """
    if not isinstance(user_id, str) or not user_id:
        return False
    cutoff = (datetime.now(UTC) - timedelta(seconds=X_CONVERSION_WINDOW_S)).isoformat()
    rows = cp.query(
        SIGNUP_ACQUISITION_TABLE,
        method="PATCH",
        filters=[
            ("user_id", "eq", user_id),
            ("x_conversion_pending", "eq", True),
            ("x_conversion_claimed_at", "is", None),
            ("created_at", "gt", cutoff),
        ],
        json_body={
            "x_conversion_pending": False,
            "x_conversion_claimed_at": _now_iso(),
        },
        select=["user_id"],
    )
    return bool(rows)


def utm_for_user(cp, user_id: str) -> dict[str, str]:
    """Read the bounded UTM set stored for ``user_id`` ({} when absent)."""
    if not isinstance(user_id, str) or not user_id:
        return {}
    rows = cp.query(
        SIGNUP_ACQUISITION_TABLE,
        select=list(UTM_KEYS),
        filters=[("user_id", "eq", user_id)],
        limit=1,
    )
    if not rows:
        return {}
    return normalize_utm(rows[0])
