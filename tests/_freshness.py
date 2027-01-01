"""Clock-derived timestamps for fixtures that must be FRESH (#9127).

A hardcoded ISO instant in a fixture that feeds a freshness bound is a calendar
bomb: it passes on the day it is written and reddens a required check one
staleness bound later, with no code change at all (#9127 recurred four times in
`test_ci_timing.py` and three times in `test_13526_quota_refusal_figures.py`).

Every such fixture derives its stamp from the clock through this module.
`tests/test_9127_freshness_fixture_guard.py` refuses a literal ISO instant in a
freshness-bound field, so the class cannot come back one fixture at a time.

The mirror image is a stamp that must sit in the FUTURE — "stamp this row
newer than the row just written", "probe the graph after this record's end"
(#17983). Those expire the same way, one calendar date later: `2027-01-01`
was "the future" until the clock reached it, and then it was the past. Derive
such a stamp from the record it must beat (the row's own `updatedAt`, the
writer's own `validTo`) instead of a calendar literal — that is both
clock-free and format-preserving. Where the record to beat IS the wall clock
(a row stamped "later than the record just written"), `future_iso` derives it.
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta


def fresh_iso(*, age: timedelta = timedelta(0)) -> str:
    """An ISO-8601 UTC timestamp `age` in the past (default: right now)."""
    return (datetime.now(UTC) - age).isoformat()


def future_iso(*, ahead: timedelta = timedelta(0)) -> str:
    """An ISO-8601 UTC timestamp `ahead` in the future (default: right now).

    For a fixture that must be LATER than a record stamped at the wall clock
    (#17983) — never a calendar literal, which stops being the future on the
    date it names.
    """
    return (datetime.now(UTC) + ahead).isoformat()
