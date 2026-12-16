"""Per-graph (hence per-org) GRAPH STORAGE measurement, in MB (#5331).

WHY THIS EXISTS. The owner ruling (2026-09-26) is that storage is counted in
**MB/GB, not nodes** — for our cost input and eventually for customer-facing
billing. Postgres MB is scoped elsewhere; the graph MB unit was the gap:
``GRAPH.MEMORY USAGE`` had **no caller** when this module was written
(``git grep`` → empty); it closes that gap with a meter, and its callers are
``backup_sweep._record_org_storage`` (per graph, the metering path) and
``cache_eviction``. ⛔ The sentence used to read "is called by **zero** code" in the
PRESENT tense, and a later lane cited it as evidence that the command does not
exist — so it is stated as history now.

WHAT IT MEASURES. ``GRAPH.MEMORY USAGE <graph> SAMPLES <n>`` on a FalkorDB
graph handle. It returns **MB directly** and is **already per-graph**, so
per-org attribution comes free under one-graph-per-tenant: the reading's
``graph_name`` IS the attribution key, and the caller passes the org-scoped
handle.

⛔ THE THREE CAVEATS — they travel with EVERY reading, on the reading itself
--------------------------------------------------------------------------------
1. **It is a sampling-based ESTIMATE.** FalkorDB takes ``SAMPLES`` (default
   **100**, up to 10,000) and *averages* them; it is not an exact allocation.
2. **It EXCLUDES per-graph / Redis-key overhead** (the graph's registry entry
   and auxiliary keys are not in the figure).
3. **⛔ It is BLIND to the HNSW vector index** — measured 8.5x-21.7x
   under-report on the index share (8.9x-22.8x on a single unit basis; see the
   table at :data:`VECTOR_INDEX_EXCLUDED`), and ~2x on the total, because the
   index lives in the separately-loaded ``vectorset`` module. For a
   vector-bearing graph this is the single largest resident component, so the
   reading is a PARTIAL measurement rather than a conservative one.

⇒ So the meter reports a **range** (``min_mb``/``max_mb``/``spread_mb``), the
``SAMPLES`` count it used, and the number of ``repeats``, and it does not
claim a precision it does not have. ⛔ **There is NO graph shape for which this
reading is an EXACT cap input, and the "no vector index" case is the one that
looks safe and is not:** production, 2026-11-16 — **148 EMPTY** tenant graphs had
freed **216 MB** (≈**1.46 MB** of rent each) while a newly-created graph reads
only ≈**346 KiB**, so a tenant spreads storage over near-empty graphs and a cap
summed from these readings never fires (:data:`EXCLUDED_OVERHEAD`). For a
vector-bearing graph the reading ALSO cannot see the dominant resident
component (:data:`VECTOR_INDEX_EXCLUDED`). It is NOT invoice-grade either way,
and the two blindnesses are why ``allowance_gate``'s graph-storage block carried
**two** release conditions — the index AND overhead attribution — so clearing one
did not arm the dimension. #13084's arming is deliberately NOT an exact-cap
reading of this figure: the paragraph below denominates the cap against a LOWER
BOUND and states the error direction and the under-enforcement it costs. The
sentence is carried verbatim on every IN-PROCESS reading (:data:`PRECISION_NOTE`,
``GraphStorageReading.precision_note``, and ``as_dict()``), so a reader of a
reading cannot consume the number without it.

⚠️ **BUT ITS ERROR HAS ONE DIRECTION *UP TO THE SAMPLING ERROR*, AND THAT IS WHAT
MAKES A LOWER-BOUND CAP POSSIBLE (#13084).** Every exclusion above REMOVES bytes,
so the reading is a
**lower bound** on what the tenant actually holds resident: refusing at
``reading >= X`` is a refusal only when the true figure is already ``>= X``.
⛔ **THE SAMPLING HALF DOES NOT HAVE THAT DIRECTION** (#13102 P1-3): the figure is
the MEDIAN of ``SAMPLES``-based estimates, which wobble in both directions — this
repo says so of this same instrument (``SEARCH-ARCHITECTURE.md`` §8) — so the
lower-bound property holds **up to the sampling error, and no further**. That is
the one use of this number that survives the blind spot, and it is
the use the allowance gate makes: it WARNS at the tier's cap, and hard-refuses only
at **1.5x** it (a gap sampling noise should not explain), with the refusal
labelled an ESTIMATE and a LOWER BOUND **whose error is stated** — the gate reads
this reading's own ``min_mb``/``spread_mb``/``repeats``, refuses only once the
OBSERVED MINIMUM is over the cap where several repeats exist, and says the error
is UNMEASURED where only one repeat was taken. The cost of the direction is UNDER-enforcement —
a vector-heavy graph can hold more than the cap before its measured share
crosses — so this bounds residency late, never on the wrong side of what it can
prove. **It still must not be
read as the tenant's exact bytes.**

⚠️ **WHERE THIS CAVEAT DOES *NOT* REACH (open, #5331).** The durable ledger does
**not** carry it. ``record_graph_storage`` →
``metering.record_graph_storage_reading`` stores the NUMERIC columns only, and
both read paths (``metering.get_graph_storage_reading`` and
``supabase_control.metering_get_graph_storage``) return those numerics — so a
consumer reading the LEDGER, and a reader of the ``graph_storage_mb``
``COMMENT ON COLUMN`` in the applied metering migration, still see the OLD
wording. Those are the two surfaces a cap author is most likely to read, and
they are **not** corrected here: an applied migration cannot be edited, and
adding a further migration to a repo already carrying out-of-order pending
migrations is a deploy decision rather than a docs one. Until they are
corrected, **the ledger figure must not be read as a tenant's exact bytes for a
vector-bearing tenant** — see the lower-bound rule above, which is the only
consumption the gate makes of it.

NOT A DIAL. Nothing here prices, caps, tiers, refuses or throttles. It is the
instrument, not the setting (#5331 is measurement only). The declared
``bytes_per_node`` constant and ``max_graph_nodes`` cap are owner territory and
are deliberately untouched.

FAIL-SOFT. :func:`measure_graph_storage` and :func:`record_graph_storage` are
TOTAL — never raise. A measurement fault must never fail a request or a write;
a failure is returned as a reading with ``ok=False`` and an ``error`` string
(and logged at DEBUG), never propagated.
"""
from __future__ import annotations

import logging
import math
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

_logger = logging.getLogger(__name__)

__all__ = [
    "EXCLUDED_OVERHEAD",
    "LIVE_STORAGE_CACHE_TTL_S",
    "PRECISION_NOTE",
    "SAMPLES_DEFAULT",
    "SAMPLES_MAX",
    "VECTOR_INDEX_EXCLUDED",
    "GraphStorageReading",
    "invalidate_live_storage_cache",
    "measure_and_record_graph_storage",
    "measure_graph_storage",
    "measure_org_live_storage",
    "measure_projection_storage",
    "parse_memory_usage",
    "peek_org_live_storage",
    "record_graph_storage",
]

#: FalkorDB's own default for ``SAMPLES`` (``GRAPH.MEMORY USAGE`` averages this
#: many nodes/edges). Kept in one place so the default the meter sends and the
#: default it reports cannot drift.
SAMPLES_DEFAULT = 100

#: FalkorDB's documented maximum for ``SAMPLES`` (up to 10,000). A request
#: above it is clamped, with a warning, rather than passed through.
SAMPLES_MAX = 10_000

# ⛔ This module's OWN bound, not a FalkorDB limit: ``repeats`` drives that many
# SYNCHRONOUS engine round trips, so an unbounded value is a hang (or a
# MemoryError building the totals tuple), not a measurement. The engine
# documents no maximum for the repeat COUNT — ``SAMPLES`` is the engine's own
# knob and has its own ceiling above — so this is ours, and it is deliberately
# modest: the repeats exist to produce a min/max RANGE, and a count beyond a
# couple of dozen is a typo, not a tighter estimate.
REPEATS_MAX = 32

#: ⛔ THE VECTOR INDEX IS NOT IN THIS READING — measured, not inferred.
#:
#: FalkorDB's HNSW vector index lives in a SEPARATELY-LOADED module
#: (``MODULE LIST`` shows ``graph`` ver 60001 AND ``vectorset`` ver 1), outside
#: both the graph's memory accounting and Redis key accounting: creating the
#: index does NOT change the db0 key count, and ``indices_sz_mb`` does not
#: respond to it AT ALL. Measured 2026-10-08 on a dedicated engine, 20,000
#: nodes x 384 dims, Redis-level ``used_memory`` delta across the build
#: (persistence OFF, so no BGSAVE fork-COW in the signal):
#:
#:   M    efC   build     true index   ``indices_sz_mb``   blind by (MiB/MB)
#:    4   200   191.8 s     35.75 MiB        2.00 MB          17.9x
#:    8   200   397.3 s     35.39 MiB        2.00 MB          17.7x
#:   16    40   389.7 s     43.41 MiB        2.00 MB          21.7x
#:   16   100   439.0 s     43.33 MiB        2.00 MB          21.7x
#:   16   200   436.5 s     43.28 MiB        2.00 MB          21.6x  <- live default
#:   32   200   442.0 s     33.92 MiB        4.00 MB           8.5x
#:
#: ``indices_sz_mb`` did not track the vector index AT ALL: five of the six
#: configs reported 2.00 MB and the M=32 run reported 4.00 MB, while the true
#: index moved between 33.92 and 43.41 MiB. It varies with ``M``; it does not
#: vary with ``efConstruction``, and it does not vary with the index.
#:
#: UNIT NOTE: ``true index`` is MiB and ``indices_sz_mb`` is MB, so the
#: ``blind by`` ratio above is MIXED-UNIT. Normalising both sides to MB gives
#: 18.7x / 18.6x / 22.8x / 22.7x / 22.7x / 8.9x — i.e. **8.9x-22.8x**, ~4.9%
#: above the ratios as tabulated. Both ranges say the same thing: the reported
#: index share is short by roughly an order of magnitude.
#: The TOTAL is understated too: the meter read 50.00 MB while the engine held
#: 58.33 MiB of data + 43.28 MiB of index (~2x low overall).
#:
#: ⇒ For a VECTOR-BEARING graph the reported figure omits the single largest and
#: most expensive resident component. Measured, not theorised: this is why the
#: reading does not claim to be an EXACT cap input. #13084 makes the one use that
#: survives it: the error is one-directional (under-report) **up to the sampling
#: error** (#13102 P1-3 — a SAMPLES-based average also wobbles upward), so the
#: reading is a LOWER BOUND up to that error and the allowance gate refuses only
#: at 1.5x the cap or past a MEASURED spread, labelled an
#: estimate. The durable fix is still a vendor answer (is there a supported way
#: to size a tenant's vectors?), which is asked on `#5331` / the FalkorDB thread.
VECTOR_INDEX_EXCLUDED = (
    "the HNSW VECTOR INDEX, which lives in the separately-loaded 'vectorset' "
    "module and is absent from BOTH `total_graph_sz_mb` and `indices_sz_mb` "
    "(measured 8.5x-21.7x under-report across the six configs measured; "
    "`indices_sz_mb` did not vary with the index at all)"
)

#: What ``GRAPH.MEMORY USAGE`` does NOT include. The strings are part of the
#: reading (not only of this docstring) because a consumer that only ever sees
#: the number must still be able to read what it leaves out.
#:
#: ⛔ THE FIRST ENTRY IS MEASURED, AND IT IS NOT A ROUNDING ERROR: production,
#: 2026-11-16 — the instance held **841 MB** while the sum of per-graph readings
#: over **182** graphs was **419 MB** (the meter sees about HALF), and deleting
#: **148 EMPTY** tenant graphs freed **216 MB**, i.e. **~1.46 MB** of rent per
#: graph that is attributed to **NO** graph. A newly-created graph reads only
#: ~**346 KiB**. ⇒ a cap summed from these readings is EVADABLE: a tenant that
#: spreads its storage over near-empty graphs pays 1.46 MB each while the meter
#: sees a few hundred KiB, so the cap never fires for the tenant who grows that
#: way. That is why ``allowance_gate``'s graph block carries TWO release
#: conditions (the vector index AND this), and why clearing one of them does not
#: arm the dimension.
EXCLUDED_OVERHEAD: tuple[str, ...] = (
    "per-graph overhead (the graph's registry entry and per-graph metadata)",
    "Redis-key overhead (the graph key and auxiliary keys)",
    VECTOR_INDEX_EXCLUDED,
)

#: The one sentence a reader must see. Carried on every reading (and in its
#: ``as_dict()``) so the estimate can never be consumed as an invoice figure.
#:
#: ⛔ The earlier wording ended "Acceptable as a CAP INPUT" — that claim was
#: FALSE and is corrected here rather than deleted, because it is the sentence a
#: cap designer would have acted on. A meter that cannot see the largest resident
#: component of a vector-bearing graph is not a cap input; it is a partial
#: reading with a documented blind spot.
PRECISION_NOTE = (
    "SAMPLING ESTIMATE, not an exact allocation (FalkorDB averages SAMPLES "
    "nodes/edges), and it EXCLUDES per-graph and Redis-key overhead "
    "AND the HNSW vector index. For a vector-bearing graph the total is "
    "understated ~2x and the index share by 8.5x-21.7x, and for EVERY graph "
    "~1.46 MB of per-graph rent is attributed to no graph at all — so this is a "
    "LOWER BOUND on what is resident, and NEVER an exact cap input: it may WARN "
    "at an allowance and, since #13084, hard-refuse only at 1.5x the cap. It "
    "must not be read as the tenant's exact bytes, nor as a cost input, until "
    "the vector index is measurable AND per-graph overhead is attributed. "
    "NOT invoice-grade."
)


def _decode(value: Any) -> str:
    """Decode a redis reply token (bytes → str) for use as a dict key."""
    if isinstance(value, (bytes, bytearray)):
        return value.decode("utf-8", "replace")
    return str(value)


def _normalise_field(key: str, value: Any) -> Any:
    """Decode a nested flat key/value list into a dict; pass anything else through.

    FalkorDB delivers the per-label breakdown as a NESTED flat list. BOTH reply
    shapes must be normalised: a client that decoded the reply itself hands back
    a dict whose values may STILL hold that nested list, so normalising only the
    list branch left the advertised dict shape failing on a well-formed reply
    (``'list' object has no attribute 'items'`` downstream).
    """
    if isinstance(value, (list, tuple)):
        if len(value) % 2 != 0:
            raise ValueError(
                f"GRAPH.MEMORY USAGE nested field {key!r} is not a flat "
                f"key/value list (odd length {len(value)})")
        return {
            _decode(value[j]): value[j + 1]
            for j in range(0, len(value), 2)
        }
    return value


def parse_memory_usage(reply: Any) -> dict[str, Any]:
    """Parse a ``GRAPH.MEMORY USAGE`` reply into a dict.

    FalkorDB replies with a FLAT key/value list, where a per-label breakdown
    arrives as a NESTED flat list (``[label, mb, label, mb, …]``). Bytes keys
    are decoded. The result keeps the raw field names, so a reader can see the
    ``indices_sz_mb`` / ``amortized_node_attributes_by_label_sz_mb`` breakdown.

    RAISES :class:`ValueError` on a reply that is not that shape, or that
    carries no ``total_graph_sz_mb`` — a malformed reply must FAIL the reading
    rather than silently masquerade as a zero-byte graph (the honesty guard the
    meter's fail-soft path depends on).
    """
    if isinstance(reply, dict):
        # A client configured to decode the reply itself may hand back a dict
        # — whose nested values may still be flat lists, so normalise them.
        parsed = {
            _decode(k): _normalise_field(_decode(k), v)
            for k, v in reply.items()
        }
        if "total_graph_sz_mb" in parsed:
            return parsed
        raise ValueError(
            "GRAPH.MEMORY USAGE reply has no total_graph_sz_mb field")
    if not isinstance(reply, (list, tuple)):
        raise ValueError(
            f"GRAPH.MEMORY USAGE reply must be a flat key/value list, got "
            f"{type(reply).__name__}")
    if len(reply) % 2 != 0:
        raise ValueError(
            "GRAPH.MEMORY USAGE reply is not a flat key/value list "
            f"(odd length {len(reply)})")
    parsed: dict[str, Any] = {}
    for i in range(0, len(reply), 2):
        key = _decode(reply[i])
        value = reply[i + 1]
        if isinstance(value, (list, tuple)):
            value = _normalise_field(key, value)
        parsed[key] = value
    if "total_graph_sz_mb" not in parsed:
        raise ValueError(
            "GRAPH.MEMORY USAGE reply has no total_graph_sz_mb field")
    return parsed


def _resolve_samples(value: Any) -> int:
    """Validate ``SAMPLES`` to ``[1, SAMPLES_MAX]``.

    A non-integer RAISES (the caller's input is wrong and must surface as a
    failed reading, not a silently-different measurement). Out-of-range whole
    numbers are CLAMPED with a warning — a value below 1 or above FalkorDB's
    documented max is a typo, and clamping keeps the reading honest about what
    was actually run.
    """
    try:
        n = int(value)
    except (TypeError, ValueError, OverflowError):
        # OverflowError is NOT academic: ``int(float("inf"))`` (and
        # ``int(Decimal("Infinity"))``) raises it, and this function's contract
        # is that a bad input FAILS SOFT — it must never propagate a raise into
        # a request. NaN arrives as ValueError, +-inf as OverflowError.
        raise ValueError(f"SAMPLES must be an integer, got {value!r}") from None
    if n != value:
        # A FINITE NON-INTEGER must not be silently FLOORED (``int(5.9) == 5``):
        # the caller's input is wrong, and a floored count would report a
        # precision the run never had — exactly the "silently-different
        # measurement" this docstring says is rejected. ``n != value`` accepts
        # whole floats (5.0) and Decimal("5") while rejecting 5.9.
        raise ValueError(
            f"SAMPLES must be a whole number, got {value!r}") from None
    if n < 1:
        _logger.warning(
            "graph storage: SAMPLES=%r is below 1 — clamping to 1", value)
        return 1
    if n > SAMPLES_MAX:
        _logger.warning(
            "graph storage: SAMPLES=%r exceeds FalkorDB's max %d — clamping "
            "to %d", value, SAMPLES_MAX, SAMPLES_MAX)
        return SAMPLES_MAX
    return n


def _resolve_repeats(value: Any) -> int:
    """Validate the repeat count to a whole number in ``[1, REPEATS_MAX]``.

    Out-of-range values are CLAMPED with a warning, matching ``SAMPLES`` — the
    upper bound matters here because every repeat is a synchronous engine round
    trip, so an unbounded count is a hang rather than a measurement.
    """
    try:
        n = int(value)
    except (TypeError, ValueError, OverflowError):
        # See ``_resolve_samples``: ``int(inf)`` raises OverflowError, and a
        # raise here would escape ``measure_graph_storage``'s fail-soft contract.
        raise ValueError(
            f"repeats must be an integer, got {value!r}") from None
    if n != value:
        raise ValueError(
            f"repeats must be a whole number, got {value!r}") from None
    if n < 1:
        _logger.warning(
            "graph storage: repeats=%r is below 1 — clamping to 1", value)
        return 1
    if n > REPEATS_MAX:
        _logger.warning(
            "graph storage: repeats=%r exceeds this module's max %d — clamping "
            "to %d", value, REPEATS_MAX, REPEATS_MAX)
        return REPEATS_MAX
    return n


@dataclass(frozen=True)
class GraphStorageReading:
    """One per-graph storage reading, with its honesty caveats attached.

    ``total_mb`` is the best estimate (the MEDIAN of the per-repeat totals);
    ``min_mb``/``max_mb``/``spread_mb`` are the observed range across those
    repeats, and ``readings_mb`` keeps every individual total — the per-REPEAT
    totals for a single-graph reading, and the per-GRAPH totals when the reading
    came from `combine_graph_storage_readings` (whose per-repeat dimension has
    no meaning once summed across graphs); `as_dict` publishes it as
    ``graph_storage_readings_mb``, so read the provenance before interpreting it.
    ``samples`` is
    the ``SAMPLES`` value sent to FalkorDB; ``repeats`` is how many times the
    command ran.

    ``estimated`` is always True (the command is a sampling estimate) and
    ``excludes``/``precision_note`` carry the three caveats so they cannot be
    separated from the number.
    """

    graph_name: str
    total_mb: float
    samples: int
    repeats: int
    readings_mb: tuple[float, ...]
    min_mb: float
    max_mb: float
    spread_mb: float
    indices_mb: float | None
    node_attributes_mb: dict[str, float] = field(default_factory=dict)
    ok: bool = True
    error: str | None = None
    measured_at: str = ""
    estimated: bool = True
    excludes: tuple[str, ...] = EXCLUDED_OVERHEAD
    precision_note: str = PRECISION_NOTE

    def as_dict(self) -> dict[str, Any]:
        """Serialize the reading — caveats INCLUDED, so they travel with it.

        The ``graph_storage_*`` keys are the ledger/response vocabulary; a
        reader that only renders those keys still receives ``estimated``,
        ``excludes`` and ``precision_note``.
        """
        return {
            "graph_name": self.graph_name,
            "graph_storage_mb": self.total_mb,
            "graph_storage_indices_mb": self.indices_mb,
            "graph_storage_node_attributes_mb": dict(self.node_attributes_mb),
            "graph_storage_samples": self.samples,
            "graph_storage_repeats": self.repeats,
            "graph_storage_readings_mb": list(self.readings_mb),
            "graph_storage_min_mb": self.min_mb,
            "graph_storage_max_mb": self.max_mb,
            "graph_storage_spread_mb": self.spread_mb,
            "graph_storage_estimated": self.estimated,
            "graph_storage_excludes": list(self.excludes),
            "graph_storage_precision_note": self.precision_note,
            "graph_storage_measured_at": self.measured_at,
            "graph_storage_ok": self.ok,
            "graph_storage_error": self.error,
        }


def _failed_reading(graph_name: str, samples: int, repeats: int,
                    measured_at: str, error: Any) -> GraphStorageReading:
    """A total, zero-valued reading carrying the failure — never raises."""
    return GraphStorageReading(
        graph_name=graph_name,
        total_mb=0.0,
        samples=samples,
        repeats=repeats,
        readings_mb=(),
        min_mb=0.0,
        max_mb=0.0,
        spread_mb=0.0,
        indices_mb=None,
        node_attributes_mb={},
        ok=False,
        error=str(error)[:300],
        measured_at=measured_at,
    )


def _parse_stamp(value: str) -> datetime | None:
    """A stamp as an INSTANT, or ``None`` when it cannot be read as one.

    Only for ordering: the combined reading's age is the OLDEST input's, and the
    comparison must be chronological rather than lexicographic (see the fold).
    ``Z`` is tolerated because some producers spell UTC that way.
    """
    text = str(value or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = f"{text[:-1]}+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def combine_graph_storage_readings(
        readings: Any, *, graph_name: str = "") -> GraphStorageReading | None:
    """Fold per-graph readings into ONE reading at the ledger's grain (#5331).

    The metering ledger keys on ``(org_id, period_start)`` — a GAUGE with no
    graph dimension — so recording each graph of an org separately makes the
    LAST one win. ⛔ **The sum is the sum of what the READINGS see, and that is
    about HALF the footprint:** production 2026-11-16 measured **419 MB** summed
    over **182** graphs against **841 MB** resident, because ~**1.46 MB** of
    per-graph overhead is charged per graph by the store and attributed by this
    reading to NO graph (see :data:`EXCLUDED_OVERHEAD`; 148 empty graphs freed
    216 MB). The sum is still the right fold — it is the most the readings can
    support — but it is not the tenant's footprint, and a cap built on it is
    evadable by spreading storage over near-empty graphs.

    Sums ``total_mb``, and the range is summed on BOTH ends: ``min_mb`` is the
    sum of the graphs' minima and ``max_mb`` the sum of their maxima, so
    ``spread_mb`` stays a real range. (Taking ``min(sub-mins)`` against
    ``sum(sub-maxes)`` would publish a lower bound far below anything the org
    could actually hold.) ``indices_mb`` stays ``None`` if ANY graph's share is
    unknown — summing only the known ones would report a precise-looking share
    that understates the org. ``samples``/``repeats`` take the MIN across
    graphs — a combined reading must not claim more precision than its
    least-precise input.

    ``readings_mb`` is REPURPOSED here: for a single graph it holds the
    per-repeat totals, but across graphs it holds the per-GRAPH totals (the
    per-repeat dimension has no meaning once summed).

    ⛔ ANY failure — total or partial — yields a FAILED reading. A partial
    total is not a measurement of the org: recording the survivors' sum would
    silently understate the very cap input this exists to supply, which is the
    same error as recording a fabricated zero.
    """
    if not readings:
        return None
    ok = [r for r in readings if getattr(r, "ok", False)]
    if len(ok) != len(readings):
        first = readings[0]
        failed = [r for r in readings if not getattr(r, "ok", False)]
        return _failed_reading(
            graph_name or str(getattr(first, "graph_name", "")),
            max(int(getattr(r, "samples", SAMPLES_DEFAULT)) for r in readings),
            max(int(getattr(r, "repeats", 1)) for r in readings),
            str(getattr(first, "measured_at", "")),
            "; ".join(
                f"{getattr(r, 'graph_name', '?')}: {getattr(r, 'error', 'failed')}"
                for r in failed)[:300],
        )
    total = sum(float(r.total_mb) for r in ok)
    lo = sum(float(r.min_mb) for r in ok)
    hi = sum(float(r.max_mb) for r in ok)
    shares = [getattr(r, "indices_mb", None) for r in ok]
    indices = None if any(v is None for v in shares) else sum(
        float(v) for v in shares)
    merged_nodes: dict[str, float] = {}
    for r in ok:
        for k, v in (getattr(r, "node_attributes_mb", None) or {}).items():
            merged_nodes[k] = merged_nodes.get(k, 0.0) + float(v)
    first = ok[0]
    # ⛔ THE COMBINED FIGURE IS ONLY AS FRESH AS ITS OLDEST INPUT (review cycle 5,
    # P1). Taking `ok[0]`'s stamp let a stale sibling masquerade as fresh: the
    # sum includes bytes measured hours ago, and a consumer that ages the
    # READING (the capacity notice's `stale_after_seconds`) would accept an
    # out-of-date total as current. The oldest stamp is the honest age of the
    # sum.
    # ⛔ AND "OLDEST" IS COMPARED AS TIME, NOT AS TEXT (review cycle 12, P3).
    # `min()` over the ISO strings is LEXICOGRAPHIC: an ABSENT stamp (`""`) sorts
    # oldest, which is the fail-closed direction, but a sibling whose stamp cannot
    # be PARSED (`"garbage"` against `"2026-11-20T…"`) sorts NEWER than a real
    # instant and would be DROPPED from the fold — carrying a fresh-looking age
    # over a figure that includes an un-ageable input, the exact fail-open the
    # cycle-5 P1 closed. So any unparseable stamp collapses the whole combined
    # age to `""` (absent, i.e. as old as it gets) rather than being ignored.
    stamps = [str(getattr(r, "measured_at", "") or "") for r in ok]
    # `(stamp, instant)` pairs WITHOUT the absent ones: an absent stamp is handled
    # above by the `"" in stamps` arm, and keeping it here would put a `None`
    # through the comparison.
    parsed = [(s, _parse_stamp(s)) for s in stamps if s]
    if not stamps or "" in stamps or any(instant is None for _s, instant in parsed):
        measured_at = ""
    else:
        # `key=` rather than a bare `min`: mypy cannot narrow `datetime | None`
        # through the guard above (agent-infra-ci / typecheck caught exactly that
        # on the first cut of this fold).
        measured_at = min(parsed, key=lambda pair: pair[1])[0]
    return GraphStorageReading(
        graph_name=graph_name or str(getattr(first, "graph_name", "")),
        total_mb=total,
        samples=min(int(getattr(r, "samples", SAMPLES_DEFAULT)) for r in ok),
        repeats=min(int(getattr(r, "repeats", 1)) for r in ok),
        readings_mb=tuple(float(r.total_mb) for r in ok),
        min_mb=lo,
        max_mb=hi,
        spread_mb=max(0.0, hi - lo),
        indices_mb=indices,
        node_attributes_mb=merged_nodes,
        ok=True,
        error=None,
        measured_at=measured_at,
        estimated=True,
        excludes=tuple(getattr(first, "excludes", EXCLUDED_OVERHEAD)),
        precision_note=str(getattr(first, "precision_note", PRECISION_NOTE)),
    )


def measure_graph_storage(client: Any, graph_name: Any, *,
                          samples: Any = SAMPLES_DEFAULT,
                          repeats: Any = 1) -> GraphStorageReading:
    """Read ``GRAPH.MEMORY USAGE`` for *graph_name* through *client*.

    *client* is the FalkorDB/redis client (``proj.db``) — anything exposing
    ``execute_command("GRAPH.MEMORY", "USAGE", <graph>, "SAMPLES", <n>)``.
    *graph_name* is the per-tenant graph (the org attribution key).

    ``repeats`` runs the command several times so the reading can report an
    observed range; the default 1 costs exactly one command. The point estimate
    and the per-label breakdown are taken from the SAME repeat — the
    nearest-rank median (lower-middle for an even count) — so the breakdown can
    never contradict the total it is a share of. They are identical for the
    default ``repeats=1``.

    TOTAL: returns a reading with ``ok=False`` on any failure — a missing
    handle, an engine that does not implement the command (embedded FalkorDBLite
    may not), a malformed reply, or a socket error. Never raises.
    """
    measured_at = datetime.now(UTC).isoformat()
    gname = "" if graph_name is None else str(graph_name)
    try:
        resolved_samples = _resolve_samples(samples)
        resolved_repeats = _resolve_repeats(repeats)
    except ValueError as e:
        _logger.debug("graph storage measurement rejected its inputs: %s", e)
        return _failed_reading(gname, SAMPLES_DEFAULT, 1, measured_at, e)

    if client is None or not gname:
        return _failed_reading(
            gname, resolved_samples, resolved_repeats, measured_at,
            "no graph handle / graph name supplied")

    try:
        parses: list[dict[str, Any]] = []
        for _ in range(resolved_repeats):
            reply = client.execute_command(
                "GRAPH.MEMORY", "USAGE", gname, "SAMPLES", resolved_samples)
            parses.append(parse_memory_usage(reply))
        totals = tuple(float(p["total_graph_sz_mb"]) for p in parses)
        if not all(math.isfinite(t) for t in totals):
            # A NaN/inf total is a MALFORMED reply, not a measurement: it must
            # FAIL the reading so the ledger never records a fabricated zero
            # (see ``record_graph_storage``).
            raise ValueError(
                "GRAPH.MEMORY USAGE returned a non-finite total_graph_sz_mb: "
                f"{totals!r}")
        # The DERIVED spread needs the same guard, and the per-total check above
        # does NOT cover it: subtracting two finite extremes can overflow to inf
        # (e.g. 1e308 and -1e308), which is the identical failure this
        # sanitisation exists to prevent — an un-serialisable field reaching a
        # strict JSON encoder. ``json.dumps(..., allow_nan=False)`` raises, so a
        # consumer gets a 500 instead of a measurement. A total so large it
        # cannot be ranged is a malformed reply, so this FAILS the reading
        # rather than publishing an infinite spread.
        spread = max(totals) - min(totals)
        if not math.isfinite(spread):
            raise ValueError(
                "GRAPH.MEMORY USAGE totals span a non-finite range: "
                f"min={min(totals)!r} max={max(totals)!r} -> spread={spread!r}")
        # NEAREST-RANK median (lower-middle for an even count), not
        # ``statistics.median``: the point estimate and the breakdown MUST come
        # from the SAME repeat, or an averaged total can contradict its own
        # index share (e.g. total=3.0 with indices=9.0).
        order = sorted(range(len(totals)), key=lambda i: totals[i])
        chosen = order[(len(totals) - 1) // 2]
        point = totals[chosen]
        source = parses[chosen]
        # ⛔ SANITISE AT THE SOURCE, not only at the ledger boundary. A
        # non-finite index share must be ABSENT, never NaN: NaN is a THIRD state
        # the nullable column's contract does not admit (it means "the engine
        # did not report an index share", and the ledger stores NULL), it
        # violates the module's own invariant (``nan <= total`` is False, so
        # "the index share never exceeds the total" stops holding), and it makes
        # the reading un-serialisable — ``json.dumps(as_dict(),
        # allow_nan=False)`` raises, so the first consumer that returns this dict
        # as JSON yields a 500 instead of a measurement. The TOTAL and the
        # DERIVED spread are both held to this standard above; the index share
        # must not be weaker.
        indices = source.get("indices_sz_mb")
        if indices is not None:
            indices = float(indices)
            if not math.isfinite(indices) or indices > point:
                # A share that EXCEEDS the point estimate is a malformed reply:
                # the module's invariant is that the index share is a PART of
                # the total, and the comment above justifies dropping NaN by
                # citing exactly that. Enforcing it here keeps the claim a
                # consumer contract instead of a hope — a finite 9.0 against a
                # total of 2.0 is dropped for the same reason a NaN is: it is
                # not a usable share. The TOTAL is unaffected and stays `ok`.
                indices = None
        raw_attrs = source.get("amortized_node_attributes_by_label_sz_mb") or {}
        # Same standard per label: a non-finite value is NOT a measurement, so
        # the label is absent from the breakdown rather than reported as NaN or
        # as a fabricated 0.0 (which would claim an exactly-zero attribute cost).
        attrs: dict[str, float] = {}
        for label, value in raw_attrs.items():
            share = float(value)
            if math.isfinite(share):
                attrs[str(label)] = share
        return GraphStorageReading(
            graph_name=gname,
            total_mb=point,
            samples=resolved_samples,
            repeats=resolved_repeats,
            readings_mb=totals,
            min_mb=min(totals),
            max_mb=max(totals),
            spread_mb=spread,
            indices_mb=indices,
            node_attributes_mb=attrs,
            ok=True,
            error=None,
            measured_at=measured_at,
        )
    except Exception as e:
        _logger.debug(
            "graph storage measurement failed for %s (non-fatal)", gname,
            exc_info=True)
        return _failed_reading(
            gname, resolved_samples, resolved_repeats, measured_at, e)


def measure_projection_storage(proj: Any, *,
                               samples: Any = SAMPLES_DEFAULT,
                               repeats: Any = 1) -> GraphStorageReading:
    """Measure an OPEN :class:`~tortoise.projection.FalkorProjection`.

    Reads ``proj.db`` (the client) and ``proj.graph_name`` (the per-org graph).

    ⛔ CALLER'S RESPONSIBILITY — ``FalkorProjection.__init__`` calls
    ``_ensure_indexes()`` UNCONDITIONALLY, so *opening* a handle can issue DDL
    (and can build an index over the whole graph). This function opens NOTHING:
    pass an ALREADY-OPEN projection, so a measurement never pays that cost and
    never issues schema work of its own. A handle missing either attribute
    yields a failed reading, not a crash.
    """
    return measure_graph_storage(
        getattr(proj, "db", None), getattr(proj, "graph_name", None),
        samples=samples, repeats=repeats)


def record_graph_storage(org_id: str | None, reading: GraphStorageReading | None,
                         *, _selfhost_transport: bool = False) -> dict | None:
    """Persist *reading* on the per-org metering ledger. TOTAL — never raises.

    A GAUGE SET (the last reading in the window wins), not an increment: graph
    storage is a current-state measurement, not work that accumulates. An
    ``ok=False`` reading is NOT written — a failed measurement must not appear
    on the ledger as a zero-byte graph (the zero would be a lie, not a
    measurement).

    The failure is reported to the operator through the LOGGER at WARNING — a
    dropped ledger write is operator-relevant (a graph that stops being billed
    looks identical to a quiet one), so a level dropped at production settings
    would make this claim false. The ledger write itself is best-effort
    (mirrors every other metering lane).
    """
    if not org_id or reading is None:
        return None
    if not reading.ok:
        _logger.warning(
            "graph storage reading for %s failed (%s) — not writing a zero to "
            "the ledger", org_id, reading.error)
        return None
    try:
        from tortoise import metering
        return metering.record_graph_storage_reading(
            org_id,
            total_mb=reading.total_mb,
            indices_mb=reading.indices_mb,
            samples=reading.samples,
            repeats=reading.repeats,
            min_mb=reading.min_mb,
            max_mb=reading.max_mb,
            spread_mb=reading.spread_mb,
            measured_at=reading.measured_at,
            _selfhost_transport=_selfhost_transport,
        )
    except Exception:
        _logger.warning(
            "graph storage ledger write failed for %s (non-fatal)", org_id,
            exc_info=True)
        return None


def measure_and_record_graph_storage(
        proj: Any, org_id: str | None, *,
        samples: Any = SAMPLES_DEFAULT,
        repeats: Any = 1,
        _selfhost_transport: bool = False) -> GraphStorageReading:
    """Measure an open projection and record it for *org_id* (both fail-soft).

    ⛔ SINGLE-GRAPH helper, NOT an org's entry point. The production path for an
    org's storage figure is ``backup_sweep._record_org_storage``, which measures
    EVERY graph of the org and records ONE combined reading (see
    `combine_graph_storage_readings`). Calling this per graph would reintroduce
    last-graph-wins on a ``(org_id, period_start)`` gauge and understate a
    multi-graph org. Returns the reading in every case, so the caller can
    inspect what was measured. The return value does NOT report the ledger
    write: a dropped write is signalled to the operator by ``record_graph_storage``
    logging at WARNING, not by a changed return value.
    """
    reading = measure_projection_storage(
        proj, samples=samples, repeats=repeats)
    if reading.ok:
        record_graph_storage(
            org_id, reading, _selfhost_transport=_selfhost_transport)
    return reading


# ════════════════════════════════════════════════════════════════════════════
# #15822 — the LIVE per-graph meter (the cap input the ledger could not be)
# ════════════════════════════════════════════════════════════════════════════
#
# WHY THIS EXISTS. ``allowance_gate._graph_storage_mb`` reads the DURABLE
# metering ledger, which is written by the backup sweep — up to 24 h stale, and
# summed over every graph the sweep enumerated INCLUDING retired/trashed ones.
# That produced the #13989 measurement: a tenant at 796 MB against a 102 MB cap
# where evicting the live graph could never move the re-read, because the
# re-read was not about the live graph. A cap input that is not a measurement of
# the store the write lands in cannot be repaired by evicting that store.
#
# So this is the SAME instrument (``GRAPH.MEMORY USAGE``, per graph, with all of
# its caveats — ``PRECISION_NOTE`` travels on every reading) read LIVE, over the
# org's ACTIVE graphs, combined org-wide. ⛔ The org-wide fold is NOT negotiable:
# #11758's recorded decision is that the ``graph_storage`` allowance stays
# PER-ACCOUNT (77/102/615 MB), never per-graph, so the per-graph figures are
# carried beside the total for ATTRIBUTION, never enforced separately.
#
# COST. One ``GRAPH.MEMORY USAGE`` per ACTIVE graph, cached process-locally for
# :data:`LIVE_STORAGE_CACHE_TTL_S` (60 s). A write door pays the measurement at
# most once a minute per graph ⛔ SERIALLY — there is NO in-flight marker, so N
# concurrent gated writes arriving at a TTL boundary can each pay one enumeration
# plus one round trip per active graph (review cycle 16, P3; the sibling copy of
# this claim in ``allowance_gate`` already states it). The cache is invalidated
# for the written graph immediately after an eviction pass
# (``invalidate_live_storage_cache``), so the gate's re-read sees the shrink
# instead of a stale pre-eviction figure.

#: Process-local TTL for a live per-graph reading. ⛔ A DECLARED CONSTANT, not a
#: measurement: the instrument is sampling-based and the write door is hot, so
#: 60 s is the compromise between "the gate sees a shrink" and "every gated write
#: pays an engine round trip per graph". An eviction pass invalidates its OWN
#: graph explicitly rather than waiting this out.
LIVE_STORAGE_CACHE_TTL_S = 60.0

#: ``(org_id, graph_name) -> (monotonic stamp, reading)``. The stamp is
#: ``time.monotonic()`` — a wall-clock jump must not extend or collapse the TTL.
_live_cache: dict[tuple[str, str], tuple[float, GraphStorageReading]] = {}
#: ``org_id -> (monotonic stamp, active graph names)``. The ENUMERATION is I/O
#: too (a PostgREST read or a registry `MATCH`), and it must not run on every
#: gated write — the write door is hot and production orgs hold 100+ graphs.
_live_names_cache: dict[str, tuple[float, tuple[str, ...]]] = {}
_live_cache_lock = threading.Lock()

#: A soft bound on the cache's growth in a long-lived process (one entry per
#: active graph per org is the steady state; this only stops a churn of
#: throwaway orgs from growing it without limit).
_LIVE_CACHE_MAX_ENTRIES = 4096


def invalidate_live_storage_cache(org_id: str | None,
                                  graph_name: str | None = None) -> int:
    """Drop cached LIVE readings for *org_id* (or one graph of it).

    Returns how many entries were dropped. An eviction pass calls this for the
    graph it just shrank, so the next ``measure_org_live_storage`` re-reads THAT
    graph's engine figure and reuses the cached readings of its siblings — the
    pass pays one round trip, not one per graph.

    ⛔ The invalidation is NOT a measurement: it only removes the cached claim.
    A caller that needs the new figure calls ``measure_org_live_storage`` (with
    ``force_refresh_graph=`` when it wants to be certain the cache cannot answer
    for that graph).
    """
    if not org_id:
        return 0
    org = str(org_id)
    with _live_cache_lock:
        if graph_name is None:
            keys = [k for k in _live_cache if k[0] == org]
            # The NAMES are part of the org's cached measurement, so a whole-org
            # invalidation drops them too. A single-graph invalidation does NOT:
            # its graph set is unchanged.
            _live_names_cache.pop(org, None)
        else:
            keys = [(org, str(graph_name))]
        dropped = 0
        for key in keys:
            if _live_cache.pop(key, None) is not None:
                dropped += 1
    return dropped


def _prune_live_cache_locked(now: float, ttl: float) -> None:
    """Bound the cache (caller holds the lock). Expired entries go first."""
    if len(_live_cache) <= _LIVE_CACHE_MAX_ENTRIES:
        return
    for key, (stamp, _reading) in list(_live_cache.items()):
        if stamp + ttl <= now:
            _live_cache.pop(key, None)
    for name_key, (stamp, _names) in list(_live_names_cache.items()):
        if stamp + ttl <= now:
            _live_names_cache.pop(name_key, None)
    while len(_live_cache) > _LIVE_CACHE_MAX_ENTRIES:
        _live_cache.pop(next(iter(_live_cache)))


def _live_storage_source(sdk: Any) -> Any:
    """The control-plane source ``backup_sweep._sweep_graph_list`` expects.

    Post-#669 the hosted lane enumerates through the Supabase control plane and
    a FalkorDB registry handle would answer an EMPTY graph (the silent no-op
    #669 records), so the dialect is resolved the same way the sweep's own
    callers resolve it (``supabase_control.is_supabase_enabled``). Selfhost /
    registry keeps the SDK's cached registry handle.

    ``sdk._get_registry(create=False)`` is the PROBE form on purpose: a read of
    the graph list must never MINT a registry graph (the read-side mint #669
    rejected).
    """
    try:
        from .supabase_control import get_control_plane, is_supabase_enabled

        if is_supabase_enabled():
            return get_control_plane()
    except Exception:
        _logger.debug("live storage: supabase control plane unavailable", exc_info=True)
        return None
    getter = getattr(sdk, "_get_registry", None)
    if not callable(getter):
        return None
    try:
        return getter(create=False)
    except TypeError:
        # A stub without the `create` keyword (tests, older fakes).
        try:
            return getter()
        except Exception:
            _logger.debug("live storage: registry handle unavailable", exc_info=True)
            return None
    except Exception:
        _logger.debug("live storage: registry handle unavailable", exc_info=True)
        return None


def _active_record_rows(
        source: Any, org_id: str, *, timeout: float | None = None) -> list[dict]:
    """Read the complete active hosted population, including legacy names.

    A dashboard lookup can return only the default on a custom-graph error.
    Neither the first quota sample nor eviction may treat that as a census.
    """
    rows, total = source.query_with_total(
        "graphs", select=["id", "org_id", "namespace", "status", "kind"],
        filters=[("org_id", "eq", org_id), ("status", "eq", "active")],
        count_exact=True, timeout=timeout)
    if type(total) is not int or total != len(rows):
        raise ValueError("Incomplete active graph census")
    seen: set[str] = set()
    defaults = 0
    for row in rows:
        gid = row.get("id")
        if (row.get("org_id") != org_id or row.get("status") != "active"
                or row.get("kind") not in ("default", "custom")
                or not isinstance(gid, str) or not gid.strip() or gid in seen):
            raise ValueError("Invalid active graph census")
        defaults += int(row["kind"] == "default")
        seen.add(gid)
    # Older organizations may have only organizations.graph_name. Eviction
    # separately requires a unique, strictly bound default record ID.
    if defaults > 1:
        raise ValueError("Ambiguous default graph")
    return rows


def _active_graph_names(source: Any, org_id: str, *,
                        active_rows: list[dict] | None = None) -> list[str]:
    """ACTIVE graph NAMES of *org_id*, default first (never retired/trashed).

    ``_sweep_graph_list`` is the one seam that owns this list: it filters
    ``status == 'deleted'`` tombstones in the registry lane, reads active-only
    rows in the Supabase lane, synthesizes the default graph from the
    authoritative name seam, and marks a defective row ``_invalid``. ⛔ A second
    implementation here would drift from the sweep's notion of "active", which
    is the drift #15138 measured one layer over. Imported lazily because
    ``backup_sweep`` imports this module at module scope.
    """
    from .backup_sweep import _sweep_graph_list

    names: list[str] = []
    seen: set[str] = set()
    if active_rows is None:
        targets = _sweep_graph_list(source, org_id)
    else:
        targets = _sweep_graph_list(source, org_id, active_rows=[
            {**row, "graph_id": row["id"]} for row in active_rows])
    for row in targets:
        if row.get("_invalid"):
            # A row defect is a REFUSAL, not a zero: skipping it silently would
            # drop the graph from the org total and understate the cap input.
            raise ValueError(
                f"graph {row.get('graph_id')!r} of {org_id} has no usable "
                f"storage name ({row.get('_invalid_reason') or 'invalid row'})")
        name = row.get("graph_name") or row.get("namespace") or ""
        name = str(name)
        if active_rows is not None and name in seen:
            raise ValueError("Duplicate active graph namespace")
        if not name or name in seen:
            continue
        seen.add(name)
        names.append(name)
    return names


def _cached_active_graph_names(
        org_id: str, now: float, ttl: float) -> list[str] | None:
    """The cached ACTIVE graph names for *org_id*, or ``None`` when stale/absent."""
    with _live_cache_lock:
        entry = _live_names_cache.get(org_id)
    if entry is None or entry[0] + ttl <= now:
        return None
    return list(entry[1])


#: Which ``(org, graph)`` pairs have already emitted their zero-substitution
#: warning. One warning per pair, not per write: a control plane holding a name
#: the engine never minted would otherwise log on every gated write.
_zero_substitution_logged: set[tuple[str, str]] = set()

#: Which ``(org, graph)`` pairs have already reported that the graph the DOOR is
#: about to grow is not among the org's ACTIVE rows. One per pair, for the same
#: hot-path reason as the set above.
_unlisted_live_graph_logged: set[tuple[str, str]] = set()


def _is_missing_graph_reading(reading: GraphStorageReading) -> bool:
    """True when a failed reading says the graph does not exist (not a fault).

    ⛔ ONE PREDICATE, NOT A THIRD COPY (review cycle 5, P3): the canonical
    matcher is :func:`tortoise.projection.is_missing_graph_error`. Restating its
    marker list here would let the two drift — the same tuple already lives in
    `tests/_embedded.py` by necessity, and a product-side third copy has no such
    excuse. An import fault answers False (fail-closed: do NOT substitute a zero
    for a reading we could not classify).
    """
    text = str(getattr(reading, "error", "") or "")
    if not text:
        return False
    try:
        from .projection import is_missing_graph_error

        return is_missing_graph_error(Exception(text))
    except Exception:  # pragma: no cover — a broken install must not guess
        return False


def _zero_reading(graph_name: str) -> GraphStorageReading:
    """A VALID zero-byte reading for a graph that exists as a name only."""
    return GraphStorageReading(
        graph_name=graph_name,
        total_mb=0.0,
        indices_mb=0.0,
        samples=SAMPLES_DEFAULT,
        repeats=1,
        readings_mb=(0.0,),
        min_mb=0.0,
        max_mb=0.0,
        spread_mb=0.0,
        measured_at=datetime.now(UTC).isoformat(),
        ok=True,
        error=None,
    )


def peek_org_live_storage(
        org_id: str | None,
) -> tuple[GraphStorageReading | None, dict[str, float]]:
    """The CACHED live reading for *org_id* — never measures, never opens anything.

    The capacity-notice sweep (#13998) must report the figure the WRITE GATE
    refuses on, and since #15822 that figure is this live meter — which needs a
    projection the sweep does not have and must not open. This answers from the
    cache the write door already populated, so the notice and the gate read the
    same reading.

    ⛔ AGE IS NOT CHECKED HERE (review cycle 5, P1): the notice sweep runs every
    6 h while the write cache re-measures every 60 s, so demanding a 60 s-fresh
    snapshot made the notice fire only for an org that happened to write in the
    last minute of its slot — effectively never, and NEVER for the population
    the email exists for (a tenant that has stopped writing). The snapshot is
    served when it is COMPLETE, and the consumer's own age bound decides:
    `read_dimension` applies the dimension's `stale_after_seconds`, and the
    combined reading carries the OLDEST input's stamp
    (:func:`combine_graph_storage_readings`).

    A PARTIAL snapshot still answers ``(None, {})``: a sum missing one active
    graph UNDERSTATES the account, and the notice's own contract is "nothing is
    sent, never a guessed figure".
    """
    if not org_id:
        return None, {}
    org = str(org_id)
    with _live_cache_lock:
        names_entry = _live_names_cache.get(org)
        if names_entry is None:
            return None, {}
        names = list(names_entry[1])
        readings: list[GraphStorageReading] = []
        for name in names:
            entry = _live_cache.get((org, name))
            if entry is None:
                return None, {}
            readings.append(entry[1])
    if not readings:
        return None, {}
    combined = combine_graph_storage_readings(readings, graph_name=org)
    per_graph_mb: dict[str, float] = {}
    if combined is not None and combined.ok:
        for reading in readings:
            if getattr(reading, "ok", False):
                try:
                    per_graph_mb[str(reading.graph_name)] = float(
                        reading.total_mb)
                except (TypeError, ValueError):
                    continue
    return combined, per_graph_mb


def measure_org_live_storage(
        org_id: str | None, *,
        sdk: Any = None,
        active_graphs: Any = None,
        force_refresh_graph: str | None = None,
        ttl_seconds: float = LIVE_STORAGE_CACHE_TTL_S,
        validate_refresh: Callable[[Mapping[str, float]], bool] | None = None,
) -> tuple[GraphStorageReading | None, dict[str, float]]:
    """Measure the org's ACTIVE graphs LIVE and combine them org-wide (#15822).

    Returns ``(combined_reading, per_graph_mb)``. The combined reading is
    ``combine_graph_storage_readings`` over every active graph — ⛔ the ORG total
    #11758 requires, never a per-graph cap — and ``per_graph_mb`` is the
    ATTRIBUTION map beside it (graph name -> MB) that lets an eviction pass know
    what THIS graph holds.

    ``active_graphs`` is an injected list (a row mapping with ``graph_name``/
    ``namespace``, or a bare name) — the seam tests use. When omitted the ACTIVE
    org graphs are enumerated through ``backup_sweep._sweep_graph_list`` (see
    :func:`_active_graph_names`), which needs a control-plane ``source``; that is
    resolved from ``sdk`` (or the Supabase control plane).

    ``force_refresh_graph`` re-measures ONE graph even while its cache entry is
    fresh — the post-eviction read. Its siblings are served from the cache, so a
    pass pays one round trip rather than one per graph.

    With ``validate_refresh``, sample the entire enumerated population privately.
    Publish names and readings together only if the caller confirms completeness.
    A failed eviction refresh must leave the gate's previous reading intact.

    FAIL-SOFT, like every measurement here: a missing SDK/handle, an
    enumeration fault or any raise returns ``(None, {})`` and the caller falls
    back to the durable ledger meter. ⛔ It never returns a zero-total reading for
    a failure — that is the fabricated zero ``_failed_reading`` exists to avoid.
    """
    if not org_id:
        return None, {}
    org = str(org_id)
    try:
        ttl = float(ttl_seconds)
    except (TypeError, ValueError):
        ttl = LIVE_STORAGE_CACHE_TTL_S
    if not math.isfinite(ttl) or ttl < 0:
        ttl = LIVE_STORAGE_CACHE_TTL_S

    # ⛔ THE PROJECTION CHECK COMES FIRST, BEFORE THE ENUMERATION, and it is not
    # merely a getattr: `sdk._get_registry()` resolves a control-plane handle by
    # going through `_get_proj()`, whose cold branch CONSTRUCTS a
    # `FalkorProjection` — `_auto_health_recover()` (a GRAPH.QUERY that creates a
    # missing graph) plus `_ensure_indexes()` schema DDL. Enumerating first
    # therefore made this "read-only" measurement mutate the store from a health
    # poll (`#15822` review cycle 2, P1). A live read requires a projection this
    # process ALREADY opened; otherwise the caller falls back to the ledger.
    proj = getattr(sdk, "_proj", None) if sdk is not None else None
    if active_graphs is None and getattr(proj, "db", None) is None:
        _logger.debug(
            "live storage: no OPEN projection for %s — falling back", org)
        return None, {}

    names: list[str] = []
    try:
        if active_graphs is not None:
            for row in active_graphs:
                if isinstance(row, str):
                    name = row
                elif isinstance(row, Mapping):
                    name = row.get("graph_name") or row.get("namespace") or ""
                else:
                    continue
                name = str(name or "")
                if name and name not in names:
                    names.append(name)
        else:
            if sdk is None:
                return None, {}
            cached_names = (None if validate_refresh is not None else
                            _cached_active_graph_names(org, time.monotonic(), ttl))
            if cached_names is not None:
                names = cached_names
            else:
                source = _live_storage_source(sdk)
                if source is None:
                    return None, {}
                from .supabase_control import is_supabase_enabled

                # During eviction the sweep and exact identity census must
                # agree. On a cold ordinary read require an exact census too.
                if validate_refresh is None and is_supabase_enabled():
                    names = _active_graph_names(
                        source, org, active_rows=_active_record_rows(source, org))
                else:
                    names = _active_graph_names(source, org)
                if not names:
                    return None, {}
                if validate_refresh is None:
                    with _live_cache_lock:
                        _live_names_cache[org] = (time.monotonic(), tuple(names))
    except Exception:
        _logger.debug(
            "live storage: cannot enumerate the active graphs of %s", org,
            exc_info=True)
        return None, {}
    if not names:
        return None, {}

    # ⛔ THE GRAPH THE WRITE LANDS IN IS IN THE POPULATION, OR THE TOTAL WOULD
    # UNDERSTATE THE CAP INPUT IT EXISTS TO BE (review cycle 6, P2). The
    # enumeration above comes from the CONTROL PLANE's active rows; the write
    # lands in ``proj.graph_name``. Those are two different sources, and the
    # divergence is a measured class here (#669's silent no-op, #15138's phantom
    # scheme): when they disagree, a total summed over the enumerated names OMITS
    # the very graph about to grow — the cap under-binds, nothing refuses, and
    # nothing says so. The doctrine is this module's own, stated on the
    # ``_invalid``-row raise in `_active_graph_names`: "skipping it silently would
    # drop the graph from the org total and understate the cap input".
    # So the live graph is ADDED to the population rather than left out: it is
    # measured with the same read as its siblings (a `GRAPH.MEMORY USAGE` on an
    # already-open handle — no DDL, no graph mint), which CANNOT understate, and
    # the divergence is reported once per pair instead of inferred from a log that
    # says nothing. ⛔ THE SNAPSHOT POPULATION MOVES WITH IT, or `peek` keeps
    # serving a COMPLETE-LOOKING sum that omits the live graph (review cycle 7,
    # P2): `peek_org_live_storage` walks `_live_names_cache`, so leaving that tuple
    # at the enumeration's value let the capacity notice and the health report
    # publish a total up to that graph's size short of the figure the gate refuses
    # on — the same divergence one layer in, dressed as a measured green.
    # ⛔ The injected ``active_graphs=`` seam is exempt: it is a fixture, not a
    # control plane, and its names are the whole story it tells. ⛔ This block runs
    # AFTER the `not names` early return, so an org whose control plane enumerates
    # NOTHING still falls back to the ledger: the claim above is about a
    # POPULATION THAT EXISTS and leaves out the live graph, not about an
    # enumeration that failed to answer.
    # Eviction validates the enumerated set itself. Adding an omitted write
    # graph could conceal a broken enumeration from its identity check.
    if active_graphs is None and validate_refresh is None:
        live_graph = str(getattr(proj, "graph_name", "") or "")
        if live_graph and live_graph not in names:
            if (org, live_graph) not in _unlisted_live_graph_logged:
                if len(_unlisted_live_graph_logged) > 4096:
                    _unlisted_live_graph_logged.clear()
                _unlisted_live_graph_logged.add((org, live_graph))
                _logger.warning(
                    "live storage: the graph this door writes (%s/%s) is NOT "
                    "among the org's ACTIVE rows — measuring it anyway so the "
                    "org total cannot omit the graph the write grows; if this "
                    "is unexpected, the control plane and the door disagree "
                    "about the target", org, live_graph)
            names.append(live_graph)
            # The snapshot population follows the measured one, keeping the
            # enumeration's own stamp so this does not re-freshen the TTL.
            # ⛔ UNITE, DO NOT REPLACE (review cycle 8, P3). The read above
            # (`_cached_active_graph_names`) and this write are not one critical
            # section, so two concurrent measures for one org can each be holding
            # a DIFFERENT generation: replacing would drop a name the other one
            # measured, and `peek` would then serve a COMPLETE-looking sum that
            # omits it — the defect this block exists to close, one layer in. And
            # ⛔ `entry is None` means a whole-org `invalidate_live_storage_cache`
            # fired inside this window: re-creating the entry there would revive
            # the invalidation's own target for a full TTL, so the snapshot is
            # left absent and the next enumeration rebuilds it.
            with _live_cache_lock:
                entry = _live_names_cache.get(org)
                if entry is not None:
                    merged = tuple(dict.fromkeys(entry[1] + tuple(names)))
                    _live_names_cache[org] = (entry[0], merged)

    # ⛔ NEVER CONSTRUCT A PROJECTION HERE (see the guard at the top of this
    # function, which is what makes that a guarantee rather than a hope):
    # `FalkorProjection.__init__` runs `_ensure_indexes()` — schema DDL — and
    # its health probe CREATES a missing graph. `sdk._proj` is the authoritative
    # handle (`sdk._get_proj` sets it); a door that has not opened one falls back
    # to the ledger meter.
    db = getattr(proj, "db", None)
    if db is None:
        return None, {}

    now = time.monotonic()
    readings: dict[str, GraphStorageReading] = {}
    if validate_refresh is None:
        with _live_cache_lock:
            for name in names:
                if name == force_refresh_graph:
                    continue
                entry = _live_cache.get((org, name))
                if entry is not None and entry[0] + ttl > now:
                    readings[name] = entry[1]

    for name in names:
        if name in readings:
            continue
        try:
            handle = db.select_graph(name)
            reading = measure_projection_storage(
                SimpleNamespace(g=handle, db=db, graph_name=name))
        except Exception as e:
            _logger.debug(
                "live storage: measurement raised for %s/%s", org, name,
                exc_info=True)
            reading = _failed_reading(name, SAMPLES_DEFAULT, 1, "", e)
        if not getattr(reading, "ok", False) and _is_missing_graph_reading(reading):
            # ⛔ A REGISTERED-BUT-NEVER-WRITTEN GRAPH HOLDS ZERO BYTES, not a
            # failure. The control plane can carry a row whose Redis key was
            # never created; `GRAPH.MEMORY USAGE` answers the engine's own
            # "invalid graph operation on empty key" family, and letting that
            # ONE row veto `combine_graph_storage_readings` (which fails the
            # whole org if any input fails) disabled the live meter for the org
            # for ever — silently, via the ledger fallback (review cycle 4, P3).
            # Every OTHER fault still fails closed below.
            # ⛔ AND IT IS NOT SILENT (review cycle 5, P3): a name whose engine
            # key is GONE (not merely never minted) also matches this family, and
            # there the org total genuinely understates. Say so once per pair so
            # the substitution is visible in the log rather than inferred.
            if (org, name) not in _zero_substitution_logged:
                if len(_zero_substitution_logged) > 4096:
                    _zero_substitution_logged.clear()
                _zero_substitution_logged.add((org, name))
                _logger.warning(
                    "live storage: %s/%s answered as a MISSING graph (%s) — "
                    "counting it as 0 bytes; if this graph should hold data, "
                    "the control plane and the engine disagree about its name",
                    org, name, getattr(reading, "error", ""))
            reading = _zero_reading(name)
        readings[name] = reading
        if validate_refresh is None:
            with _live_cache_lock:
                _live_cache[(org, name)] = (time.monotonic(), reading)
                _prune_live_cache_locked(time.monotonic(), ttl)

    ordered = [readings[name] for name in names]
    combined = combine_graph_storage_readings(ordered, graph_name=org)
    per_graph_mb: dict[str, float] = {}
    if combined is not None and combined.ok:
        for reading in ordered:
            if getattr(reading, "ok", False):
                try:
                    per_graph_mb[str(reading.graph_name)] = float(reading.total_mb)
                except (TypeError, ValueError):
                    continue
    if validate_refresh is not None:
        if (combined is None or not combined.ok
                or any(readings[name].graph_name != name for name in names)
                or per_graph_mb.keys() != readings.keys()
                or any(not math.isfinite(v) or v < 0 for v in per_graph_mb.values())
                or not math.isfinite(combined.total_mb)
                or not math.isclose(sum(per_graph_mb.values()), combined.total_mb)
                or not validate_refresh(per_graph_mb)):
            return None, {}
        with _live_cache_lock:
            _live_names_cache[org] = (now, tuple(names))
            for name, reading in readings.items():
                _live_cache[(org, name)] = (now, reading)
            _prune_live_cache_locked(time.monotonic(), LIVE_STORAGE_CACHE_TTL_S)
    return combined, per_graph_mb
