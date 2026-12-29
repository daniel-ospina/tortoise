"""Write-side EP refresh configuration helpers (#17544, AD6c).

Small, zero-project-import helpers shared by ``tortoise.sdk``'s write-refresh
seam and ``tortoise.hosted_api``'s debounced dream queue. Keeping the knob
policy here means the write path and the hosted queue cannot read a different
debounce window or local-pass bound.

The write-side policy of AD6c is:

* **hosted** — the SDK's hosted sink (or the hosted fallback hook) hands the
  persisted dirty roots to the debounced ``_enqueue_dream`` queue; the write
  never blocks on EP.
* **local stdio MCP** — a bounded post-commit local EP pass runs after the
  write so a self-hosted CLI user's next read is fresh without invoking
  ``refresh_confidence`` by hand.
* **anything else** — no automatic pass (library use and tests stay
  deterministic).
"""
from __future__ import annotations

import os

#: Debounce window the hosted dream worker sleeps before draining a burst.
#: AD6c's approved range is 100-250 ms; a value outside it is clamped rather
#: than accepted (a zero window would defeat coalescing, a huge one would
#: delay freshness past the read-side expectations).
DEFAULT_DEBOUNCE_MS = 100
MIN_DEBOUNCE_MS = 100
MAX_DEBOUNCE_MS = 250

#: Operator budget for one bounded post-commit local stdio pass. Local mode's
#: per-pass operator cap (same default as the dream selector's 200) keeps a
#: large graph's write latency bounded.
DEFAULT_LOCAL_PASS_BUDGET = 200


def _int_env(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        return int(str(raw).strip())
    except (TypeError, ValueError):
        return default


def dream_debounce_s() -> float:
    """The hosted dream worker's debounce window in seconds (100-250 ms)."""
    ms = _int_env("TORTOISE_DREAM_DEBOUNCE_MS", DEFAULT_DEBOUNCE_MS)
    ms = max(MIN_DEBOUNCE_MS, min(MAX_DEBOUNCE_MS, ms))
    return ms / 1000.0


def local_refresh_budget() -> int:
    """Operator cap for one bounded post-commit local EP pass."""
    budget = _int_env("TORTOISE_LOCAL_DREAM_BUDGET", DEFAULT_LOCAL_PASS_BUDGET)
    return budget if budget > 0 else DEFAULT_LOCAL_PASS_BUDGET


def local_refresh_enabled() -> bool:
    """Only stdio opts into synchronous local work by default."""
    raw = (os.environ.get("TORTOISE_LOCAL_EP_REFRESH") or "").strip().lower()
    if raw in ("0", "false", "no", "off"):
        return False
    if raw in ("1", "true", "yes", "on"):
        return True
    from tortoise.transport import _stdio_transport

    return _stdio_transport.get()
