"""Cross-source normalization contracts for canonical drift (#17489).

Deterministic, provider-agnostic normalization used by the canonical drift
engine:

  - **Money / period / currency**: parse prose and structured amounts such as
    ``$10k/mo``, ``$120k/yr``, ``$50k ARR``, ``$4,167/mo`` and compare them
    after annualization and dated FX conversion. Equivalent amounts (e.g.
    ``$10k/mo`` vs ``$120k/yr``) NEVER trigger a false drift contradiction;
    incomparable currencies with no registered dated FX rate are reported as
    incomparable rather than silently guessed.
  - **Time**: strict ISO-8601 parsing normalized to canonical UTC (``Z``),
    fixing the timezone-offset comparison class (#11708).
  - **Period hints**: canonical quarter/month/date tokens for renewal-date
    comparisons.

Raw verbatim text is always preserved beside the normalized comparison tuple
(per #2684's verbatim-span identity convention).
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

__all__ = [
    "MoneyComparison",
    "NormalizedMoney",
    "annualize_amount",
    "as_official_period_key",
    "clear_fx_rates",
    "compare_money",
    "convert_amount",
    "extract_money_mentions",
    "normalize_currency",
    "normalize_period_hint",
    "normalize_timestamp",
    "parse_money",
    "parse_money_amount",
    "parse_utc",
    "period_hints_compatible",
    "register_fx_rate",
    "timestamps_equivalent",
]


# ── Time normalization (#11708) ──────────────────────────────────────────────
def parse_utc(value: Any) -> datetime | None:
    """Parse an ISO-8601 timestamp (or datetime) into an aware UTC datetime."""
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value.astimezone(UTC)
    if not isinstance(value, str):
        return None
    raw = value.strip()
    if not raw:
        return None
    if raw.endswith(("Z", "z")):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def normalize_timestamp(value: Any) -> str | None:
    """Return canonical UTC ISO-8601 (``...Z``), or ``None`` when unparseable."""
    dt = parse_utc(value)
    if dt is None:
        return None
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")


def timestamps_equivalent(a: Any, b: Any) -> bool:
    """True when two timestamps denote the same instant (offsets normalized)."""
    da, db = parse_utc(a), parse_utc(b)
    if da is None or db is None:
        return False
    return da == db


# ── Money / currency / period normalization ─────────────────────────────────
_CURRENCY_SYMBOLS: dict[str, str] = {
    "$": "USD",
    "€": "EUR",
    "£": "GBP",
    "¥": "JPY",
}

_CURRENCY_CODES = frozenset({
    "USD", "EUR", "GBP", "JPY", "CAD", "AUD", "CHF", "CNY", "INR",
    "BRL", "MXN", "ARS", "CLP", "COP", "PEN", "SEK", "NOK", "DKK",
    "NZD", "SGD", "HKD", "ZAR", "PLN", "CZK",
})

_MAGNITUDE: dict[str, Decimal] = {
    "k": Decimal("1000"),
    "thousand": Decimal("1000"),
    "m": Decimal("1000000"),
    "mm": Decimal("1000000"),
    "million": Decimal("1000000"),
    "b": Decimal("1000000000"),
    "bn": Decimal("1000000000"),
    "billion": Decimal("1000000000"),
}

_PERIOD_FACTORS: dict[str, Decimal] = {
    "month": Decimal("12"),
    "year": Decimal("1"),
    "quarter": Decimal("4"),
    "week": Decimal("52"),
    "day": Decimal("365"),
}

_CURRENCY_CODE_ALT = "|".join(sorted(_CURRENCY_CODES))
_CUR_TOKEN = (
    rf"(?:(?<![A-Za-z])(?:{_CURRENCY_CODE_ALT})(?![A-Za-z])|\$|€|£|¥)"
)
_NUM_TOKEN = r"\d[\d,]*(?:\.\d+)?"
_SUFFIX_TOKEN = (
    r"(?:thousand|million|billion|bn|mm|[kKmMbB](?![A-Za-z]))?"
)

_MONEY_RE = re.compile(
    rf"(?P<cur>{_CUR_TOKEN})\s*(?P<num>{_NUM_TOKEN})\s*(?P<suf>{_SUFFIX_TOKEN})"
    rf"(?P<tail>\s*(?:/\s*(?P<slash_period>mo(?:nth)?|m|yr|year|qtr|quarter|wk|week|day|d)\b"
    rf"|(?:per\s+(?:month|year|quarter|week|day)|a\s+(?:month|year|quarter|week|day))\b"
    rf"|(?P<code_period>ARR|MRR|ACV|TCV|annual(?:ly)?|monthly|quarterly|weekly|daily)\b))?"
    rf"|"
    rf"(?P<num2>{_NUM_TOKEN})\s*(?P<suf2>{_SUFFIX_TOKEN})\s*(?P<cur2>{_CUR_TOKEN})"
    rf"(?P<tail2>\s*(?:/\s*(?P<slash_period2>mo(?:nth)?|m|yr|year|qtr|quarter|wk|week|day|d)\b"
    rf"|(?:per\s+(?:month|year|quarter|week|day)|a\s+(?:month|year|quarter|week|day))\b"
    rf"|(?P<code_period2>ARR|MRR|ACV|TCV|annual(?:ly)?|monthly|quarterly|weekly|daily)\b))?",
    re.IGNORECASE,
)


def _currency_code(token: str) -> str | None:
    raw = (token or "").strip()
    if not raw:
        return None
    if raw in _CURRENCY_SYMBOLS:
        return _CURRENCY_SYMBOLS[raw]
    up = raw.upper()
    if up in _CURRENCY_CODES:
        return up
    return None


def _normalize_period_token(token: str | None) -> str | None:
    if not token:
        return None
    low = token.strip().lower().lstrip("/").strip()
    low = re.sub(r"^(?:per|a)\s+", "", low)
    return _period_from_token(low)


def _period_from_token(token: str | None) -> str | None:
    if not token:
        return None
    low = token.strip().lower()
    if low in ("mo", "month", "monthly", "m", "mrr"):
        return "month"
    if low in ("yr", "year", "annual", "annually", "arr", "acv", "tcv"):
        return "year"
    if low in ("qtr", "quarter", "quarterly"):
        return "quarter"
    if low in ("wk", "week", "weekly"):
        return "week"
    if low in ("day", "d", "daily"):
        return "day"
    return None


@dataclass(frozen=True)
class NormalizedMoney:
    """One normalized monetary mention, with its raw verbatim preserved."""

    amount: Decimal
    currency: str
    period: str | None
    verbatim: str
    start: int = 0
    end: int = 0

    def annualized(self) -> Decimal | None:
        factor = _PERIOD_FACTORS.get(self.period or "")
        if factor is None:
            return None
        return self.amount * factor

    def monthly(self) -> Decimal | None:
        annual = self.annualized()
        if annual is None:
            return None
        return annual / Decimal("12")

    def to_dict(self) -> dict[str, Any]:
        return {
            "amount": str(self.amount),
            "currency": self.currency,
            "period": self.period,
            "verbatim": self.verbatim,
            "annualized": str(self.annualized()) if self.annualized() is not None else None,
        }


def _parse_match(match: re.Match[str]) -> NormalizedMoney | None:
    if match.group("cur") is not None:
        cur = _currency_code(match.group("cur"))
        num_raw = match.group("num")
        suf_raw = match.group("suf") or ""
        period_raw = (
            match.group("slash_period")
            or match.group("code_period")
            or match.group("tail")
        )
    else:
        cur = _currency_code(match.group("cur2"))
        num_raw = match.group("num2")
        suf_raw = match.group("suf2") or ""
        period_raw = (
            match.group("slash_period2")
            or match.group("code_period2")
            or match.group("tail2")
        )
    if cur is None:
        return None
    cleaned_num = num_raw.replace(",", "")
    try:
        amount = Decimal(cleaned_num)
    except InvalidOperation:
        return None
    suffix = suf_raw.strip().lower()
    if suffix:
        mult = _MAGNITUDE.get(suffix)
        if mult is not None:
            amount = amount * mult
    period = _normalize_period_token(period_raw)
    return NormalizedMoney(
        amount=amount,
        currency=cur,
        period=period,
        verbatim=match.group(0).strip(),
        start=match.start(),
        end=match.end(),
    )


def extract_money_mentions(text: str) -> list[NormalizedMoney]:
    """Extract every parseable monetary mention from prose, in order."""
    if not isinstance(text, str) or not text:
        return []
    out: list[NormalizedMoney] = []
    for match in _MONEY_RE.finditer(text):
        parsed = _parse_match(match)
        if parsed is not None:
            out.append(parsed)
    return out


def parse_money(
    text: str,
    *,
    default_currency: str | None = None,
    default_period: str | None = None,
) -> NormalizedMoney | None:
    """Parse the first monetary mention in text (or a bare number with defaults)."""
    canonical_default_period = _period_from_token(
        (default_period or "").strip().lower()
    ) if default_period else None
    mentions = extract_money_mentions(text)
    if mentions:
        mention = mentions[0]
        if mention.period is None and canonical_default_period is not None:
            mention = NormalizedMoney(
                amount=mention.amount,
                currency=mention.currency,
                period=canonical_default_period,
                verbatim=mention.verbatim,
                start=mention.start,
                end=mention.end,
            )
        return mention
    if not isinstance(text, str):
        return None
    raw = text.strip()
    if not raw:
        return None
    # Accept a plain numeric value with caller-supplied currency/period
    # (structured CRM fields such as {"amount": 42000, "currency": "USD"}).
    cleaned = raw.replace(",", "")
    if default_currency and re.fullmatch(_NUM_TOKEN, cleaned):
        try:
            amount = Decimal(cleaned)
        except InvalidOperation:
            return None
        return NormalizedMoney(
            amount=amount,
            currency=_currency_code(default_currency) or default_currency.upper(),
            period=canonical_default_period,
            verbatim=raw,
        )
    return None


def parse_money_amount(value: Any) -> Decimal | None:
    """Parse a structured numeric/money-string value into a Decimal amount."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float, Decimal)):
        try:
            amount = Decimal(str(value))
        except InvalidOperation:
            return None
        return amount if amount.is_finite() else None
    if isinstance(value, str):
        parsed = parse_money(value)
        if parsed is not None:
            return parsed.amount
        cleaned = value.strip().replace(",", "")
        if re.fullmatch(r"-?\d+(?:\.\d+)?", cleaned):
            try:
                return Decimal(cleaned)
            except InvalidOperation:
                return None
    return None


def annualize_amount(
    amount: Decimal,
    period: str | None,
    *,
    to_period: str = "year",
) -> Decimal | None:
    """Convert an amount between periods (e.g. monthly→annual)."""
    if period is None:
        return None
    factor = _PERIOD_FACTORS.get(period)
    target = _PERIOD_FACTORS.get(to_period)
    if factor is None or target is None or target == 0:
        return None
    annual = amount * factor
    return annual / target


# ── Dated FX registry ────────────────────────────────────────────────────────
# {(base, quote): [(as_of_iso, rate_decimal), ...]}
_FX_RATES: dict[tuple[str, str], list[tuple[str, Decimal]]] = {}


def register_fx_rate(
    base: str,
    quote: str,
    rate: Any,
    *,
    as_of: str,
) -> None:
    """Register a dated FX rate (1 ``base`` = ``rate`` ``quote``)."""
    b, q = str(base).strip().upper(), str(quote).strip().upper()
    if not b or not q or b == q:
        raise ValueError("register_fx_rate requires two distinct currency codes")
    dt = parse_utc(as_of)
    if dt is None:
        raise ValueError("register_fx_rate requires an ISO-8601 as_of date")
    try:
        rate_dec = Decimal(str(rate))
    except InvalidOperation as exc:
        raise ValueError("FX rate must be numeric") from exc
    if not rate_dec.is_finite() or rate_dec <= 0:
        raise ValueError("FX rate must be positive")
    _FX_RATES.setdefault((b, q), []).append((dt.isoformat(), rate_dec))
    _FX_RATES[(b, q)].sort(key=lambda row: row[0])


def clear_fx_rates() -> None:
    """Clear every registered FX rate (test/registry reset)."""
    _FX_RATES.clear()


def convert_amount(
    amount: Decimal,
    from_currency: str,
    to_currency: str,
    *,
    as_of: str | None = None,
) -> Decimal | None:
    """Convert between currencies using a dated rate at or before ``as_of``.

    Returns ``None`` when no applicable rate exists — callers must treat that
    as incomparable, never as a contradiction.
    """
    src = str(from_currency or "").strip().upper()
    dst = str(to_currency or "").strip().upper()
    if not src or not dst:
        return None
    if src == dst:
        return amount
    as_of_dt = parse_utc(as_of) if as_of else None
    if as_of and as_of_dt is None:
        # An unparseable as_of cannot be dated to a rate → incomparable.
        return None
    as_of_iso = as_of_dt.isoformat() if as_of_dt is not None else None

    def _pick(base: str, quote: str) -> Decimal | None:
        entries = _FX_RATES.get((base, quote)) or []
        if not entries:
            return None
        chosen: tuple[str, Decimal] | None = None
        for ts, rate in entries:
            if as_of_iso is None or ts <= as_of_iso:
                chosen = (ts, rate)
        if chosen is None and as_of_iso is None:
            chosen = entries[-1]
        return chosen[1] if chosen is not None else None

    direct = _pick(src, dst)
    if direct is not None:
        return amount * direct
    inverse = _pick(dst, src)
    if inverse is not None and inverse != 0:
        return amount / inverse
    return None


@dataclass(frozen=True)
class MoneyComparison:
    status: str  # "equivalent" | "contradicts" | "incomparable"
    reason: str
    a: NormalizedMoney
    b: NormalizedMoney
    normalized_a: str | None = None
    normalized_b: str | None = None
    difference_ratio: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "reason": self.reason,
            "a": self.a.to_dict(),
            "b": self.b.to_dict(),
            "normalized_a": self.normalized_a,
            "normalized_b": self.normalized_b,
            "difference_ratio": self.difference_ratio,
        }


def compare_money(
    a: NormalizedMoney,
    b: NormalizedMoney,
    *,
    tolerance: float = 0.01,
    as_of: str | None = None,
) -> MoneyComparison:
    """Compare two normalized monetary values after period + FX normalization.

    Statuses:
      - ``equivalent``: within relative tolerance (e.g. ``$10k/mo`` vs
        ``$120k/yr``, ``$4,167/mo`` vs ``$50k/yr``).
      - ``contradicts``: comparable and materially different (e.g. ``$40k/yr``
        vs ``$50k/yr``).
      - ``incomparable``: different currencies with no dated FX rate, or a
        missing/unknown period on one side — never a false contradiction.
    """
    try:
        finite = a.amount.is_finite() and b.amount.is_finite()
    except (AttributeError, InvalidOperation):
        finite = False
    if not finite:
        return MoneyComparison(
            status="incomparable",
            reason="non_finite_amount",
            a=a,
            b=b,
        )
    a_cur, b_cur = a.currency.upper(), b.currency.upper()
    if a_cur != b_cur:
        factor = convert_amount(Decimal("1"), a_cur, b_cur, as_of=as_of)
        if factor is None:
            return MoneyComparison(
                status="incomparable",
                reason="currency_not_comparable",
                a=a,
                b=b,
            )
        converted = a.amount * factor
    else:
        converted = a.amount

    # Period normalization: both known → annualize; both unknown → compare raw
    # amounts; only one known → incomparable (do not guess a period).
    if a.period is not None and b.period is not None:
        a_factor = _PERIOD_FACTORS.get(a.period)
        b_factor = _PERIOD_FACTORS.get(b.period)
        if a_factor is None or b_factor is None:
            return MoneyComparison(
                status="incomparable",
                reason="period_not_comparable",
                a=a,
                b=b,
            )
        a_val = converted * a_factor
        b_val = b.amount * b_factor
        unit = "annual"
    elif a.period is None and b.period is None:
        a_val, b_val = converted, b.amount
        unit = "amount"
    else:
        return MoneyComparison(
            status="incomparable",
            reason="period_not_comparable",
            a=a,
            b=b,
        )

    denom = max(abs(a_val), abs(b_val), Decimal("1"))
    diff_ratio = float(abs(a_val - b_val) / denom)
    normalized_a = f"{a_val:.2f}"
    normalized_b = f"{b_val:.2f}"
    if diff_ratio <= tolerance:
        return MoneyComparison(
            status="equivalent",
            reason=f"{unit}_equivalent",
            a=a,
            b=b,
            normalized_a=normalized_a,
            normalized_b=normalized_b,
            difference_ratio=diff_ratio,
        )
    return MoneyComparison(
        status="contradicts",
        reason=f"{unit}_contradiction",
        a=a,
        b=b,
        normalized_a=normalized_a,
        normalized_b=normalized_b,
        difference_ratio=diff_ratio,
    )


# ── Period hints (renewal/close dates) ──────────────────────────────────────
_MONTHS = {
    "jan": 1, "january": 1, "feb": 2, "february": 2, "mar": 3, "march": 3,
    "apr": 4, "april": 4, "may": 5, "jun": 6, "june": 6, "jul": 7, "july": 7,
    "aug": 8, "august": 8, "sep": 9, "sept": 9, "september": 9, "oct": 10,
    "october": 10, "nov": 11, "november": 11, "dec": 12, "december": 12,
}

_Q_RE_YEAR_FIRST = re.compile(r"\b(20\d{2})\s*[-/ ]?\s*[Qq]([1-4])\b")
_Q_RE_Q_FIRST = re.compile(r"\b[Qq]([1-4])\s*(?:of\s+)?(?:FY\s*)?(20\d{2})\b")
_ISO_DATE_RE = re.compile(r"\b(20\d{2})-(\d{2})-(\d{2})(?!\d)")
_ISO_MONTH_RE = re.compile(r"\b(20\d{2})-(\d{2})\b")
_MONTH_YEAR_RE = re.compile(
    r"\b(" + "|".join(_MONTHS) + r")\.?\s+(20\d{2})\b", re.IGNORECASE
)
_MONTH_DAY_YEAR_RE = re.compile(
    r"\b(" + "|".join(_MONTHS) + r")\.?\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(20\d{2})\b",
    re.IGNORECASE,
)


def normalize_period_hint(text: str) -> str | None:
    """Normalize an ISO date / quarter / month-year mention to a canonical token."""
    if not isinstance(text, str) or not text.strip():
        return None
    raw = text.strip()
    m = _ISO_DATE_RE.search(raw)
    if m:
        month = int(m.group(2))
        day = int(m.group(3))
        if 1 <= month <= 12 and 1 <= day <= 31:
            return f"{m.group(1)}-{month:02d}-{day:02d}"
    m = _ISO_MONTH_RE.search(raw)
    if m:
        month = int(m.group(2))
        if 1 <= month <= 12:
            return f"{m.group(1)}-{month:02d}"
    m = _Q_RE_YEAR_FIRST.search(raw) or _Q_RE_Q_FIRST.search(raw)
    if m:
        groups = m.groups()
        if len(groups[0]) == 4:
            year, quarter = groups[0], groups[1]
        else:
            quarter, year = groups[0], groups[1]
        return f"{year}-Q{quarter}"
    m = _MONTH_DAY_YEAR_RE.search(raw)
    if m:
        month = _MONTHS.get(m.group(1).lower())
        day = int(m.group(2))
        if month and 1 <= day <= 31:
            return f"{m.group(3)}-{month:02d}-{day:02d}"
    m = _MONTH_YEAR_RE.search(raw)
    if m:
        month = _MONTHS.get(m.group(1).lower())
        if month:
            return f"{m.group(2)}-{month:02d}"
    return None


def _period_hint_parts(
    hint: str,
) -> tuple[int, int | None, int | None, int | None] | None:
    """Parse ``YYYY-Qn`` / ``YYYY-MM`` / ``YYYY-MM-DD`` into (year, q, m, d)."""
    raw = hint.strip()
    if len(raw) == 7 and "-Q" in raw:
        year_s, q_s = raw.split("-Q", 1)
        if year_s.isdigit() and q_s.isdigit() and 1 <= int(q_s) <= 4:
            return int(year_s), int(q_s), None, None
        return None
    parts = raw.split("-")
    if len(parts) in (2, 3) and parts[0].isdigit():
        year = int(parts[0])
        if parts[1].isdigit() and 1 <= int(parts[1]) <= 12:
            month = int(parts[1])
            if len(parts) == 2:
                return year, None, month, None
            if parts[2].isdigit() and 1 <= int(parts[2]) <= 31:
                return year, None, month, int(parts[2])
    return None


def period_hints_compatible(a: str | None, b: str | None) -> bool | None:
    """Compare two canonical period hints; ``None`` when one cannot be parsed.

    Partial granularity is compatible when the intervals OVERLAP (e.g.
    ``2026-Q3`` vs ``2026-09-30``, ``2027-01`` vs ``2027-01-15``), never a false
    contradiction; disjoint intervals are incompatible.
    """
    if not isinstance(a, str) or not isinstance(b, str):
        return None
    if not a or not b:
        return None
    if a == b:
        return True
    pa, pb = _period_hint_parts(a), _period_hint_parts(b)
    if pa is None or pb is None:
        return None
    ya, qa, ma, da = pa
    yb, qb, mb, db = pb
    if ya != yb:
        return False
    if qa is not None and qb is not None:
        return qa == qb
    if qa is not None:
        if mb is None:
            return False
        return (mb - 1) // 3 + 1 == qa
    if qb is not None:
        if ma is None:
            return False
        return (ma - 1) // 3 + 1 == qb
    if ma is not None and mb is not None:
        if ma != mb:
            return False
        if da is not None and db is not None:
            return da == db
        return True
    return False


def as_official_period_key(key: str) -> str | None:
    """Default period implied by a structured official-state field name."""
    low = str(key or "").lower()
    if "mrr" in low or "monthly" in low:
        return "month"
    if "arr" in low or "annual" in low or "acv" in low or "tcv" in low or "yearly" in low:
        return "year"
    return None


def normalize_currency(value: Any) -> str | None:
    """Normalize a currency symbol/code, or ``None`` when unrecognized."""
    if not isinstance(value, str):
        return None
    return _currency_code(value.strip())
