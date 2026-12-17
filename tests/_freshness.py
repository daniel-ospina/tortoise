"""Clock-derived timestamps for fixtures that must be FRESH (#9127).

A hardcoded ISO instant in a fixture that feeds a freshness bound is a calendar
bomb: it passes on the day it is written and reddens a required check one
staleness bound later, with no code change at all (#9127 recurred four times in
`test_ci_timing.py` and three times in `test_13526_quota_refusal_figures.py`).

Every such fixture derives its stamp from the clock through this module.
`tests/test_9127_freshness_fixture_guard.py` refuses a literal ISO instant in a
freshness-bound field, so the class cannot come back one fixture at a time.
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta


def fresh_iso(*, age: timedelta = timedelta(0)) -> str:
    """An ISO-8601 UTC timestamp `age` in the past (default: right now)."""
    return (datetime.now(UTC) - age).isoformat()


def fresh_utc_z(*, age: timedelta = timedelta(0)) -> str:
    """Like :func:`fresh_iso`, with the `Z` suffix the CI manifest uses."""
    return (datetime.now(UTC) - age).strftime("%Y-%m-%dT%H:%M:%SZ")
