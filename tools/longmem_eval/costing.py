"""LongMemEval costing (#2185 Task 5) — versioned per-provider USD pricing.

Pure functions + a module-constant pricing map. Cost is computed ONLY at
report time from raw token envelopes (collector drain shapes) — outcomes
stay raw and repriceable: a pricing-map correction never mutates stored
usage.

PRICING MAP — provenance discipline (the honesty contract):

* Every entry carries ``source`` (the exact URL/page), ``verified_on``
  (ISO date of the web verification), and ``estimated`` (True = single-
  source or cross-check-conflicting — surfaced in the report breakdown,
  never silently asserted).
* Out-of-map lanes → ``priced=False`` with a loud marker. NEVER a crash,
  never a silent $0, never an unlabelled guess.
* Cache-hit input priced at the reduced ``cache_read_per_1m`` ONLY where
  the map entry carries a verified rate (the DeepSeek lanes). A lane with
  cache-hit tokens but no verified cache rate is full-priced AND flagged
  ``cache_discount_unpriced`` (disclosure, never silent).
* Reasoning tokens ride ``completion_tokens`` — billed once via completion
  (never double-added). ``prompt_tokens`` includes the cached portion
  (OpenAI-compatible convention): billable input = miss_tokens × prompt
  rate + hit_tokens × cache_read rate.

Map entries (USD per 1M tokens; verified 2026-09, newest rows 2026-12-28):

  openrouter / deepseek/deepseek-flash          in 0.14  out 0.28  cache 0.028
      ALIAS of the v4-flash row — the id the #8486 pilot's reader served. It
      had NO row, so the meter priced the reader lane at $0.0 and the field
      named ``cost.usd`` reported $0.008456 of a $0.0620 run. estimated=True:
      the rate is the Flash table checked against the measured pilot's token
      counts, not a vendor page naming this id.
  deepseek-direct / deepseek-flash              in 0.14  out 0.28  cache 0.0028
      the same alias on the direct lane (cache-hit at DeepSeek's 2% rate).
  openrouter / deepseek/deepseek-v4-flash      in 0.14  out 0.28  cache 0.028
      source: openrouter.ai/deepseek/deepseek-v4-flash provider table
      (the DeepSeek-majority listing; cross-checked against
      api-docs.deepseek.com/quick_start/pricing and deepseek.ai/pricing —
      v4-flash $0.14/$0.28). NOTE: OpenRouter's header line shows the
      DigitalOcean listing ($0.0679/$0.168); balanced routing may land on
      any provider ($0.0679–$0.20 in / $0.168–$0.50 out) — we cost the
      STANDARD LIST and document the variance in the report methodology.
      Cache-read $0.028 (20% — the OpenRouter table's per-provider rate).
  deepseek-direct / deepseek-v4-flash           in 0.14  out 0.28  cache 0.0028
      source: api-docs.deepseek.com/quick_start/pricing + deepseek.com
      platform page ($0.14 in / $0.28 out; cache-hit in $0.0028 = 2%).
  openrouter / deepseek/deepseek-v4-pro         in 0.435 out 0.87  (ESTIMATED)
      source: openrouter.ai/deepseek/deepseek-v4-pro/pricing (effective
      pricing page). Cross-check conflicted ($0.435/$0.87 vs $0.87/$1.74
      vs $1.115/$3.346 — listing/effort-tier variance) → estimated=True.
  deepseek-direct / deepseek-v4-pro             in 0.87  out 1.74  (ESTIMATED)
      source: DeepSeek official page does not list v4-pro rates as of the
      verification date; priced from the OpenRouter listing for visibility
      → estimated=True.
  openai / gpt-4o-2024-08-06                    in 2.50  out 10.00
      source: OpenAI model page (developers.openai.com/api/docs/models/
      gpt-4o) — the gpt-4o snapshot's $2.50/$10.00 rate. No verified cache
      discount for gpt-4o → cache flags apply.
  venice / deepseek-v4-flash                    in 0.138 out 0.275 (ESTIMATED)
      source: the Venice-hosted row of the OpenRouter v4-flash provider
      table (venice.ai's DIRECT API rate is not separately verified — the
      VeniceModel lane calls venice.ai native, so this entry is flagged).
  fireworks / deepseek-v4p1-flash               in 0.30  out 1.20  cache 0.006
  fireworks / deepseek-v4p1-flash-1017          in 0.30  out 1.20  cache 0.006
  fireworks / deepseek-v4p1-flash-1214          in 0.15  out 0.60  cache 0.003
      source: fireworks.ai/pricing (Standard serverless tier), verified
      2026-12-28. The bare key matches both the full wire slug
      (accounts/fireworks/models/<id>) and the bare model name via
      bare_model().
  together / DeepSeek-V4.1-Flash                in 0.30  out 1.20  cache 0.006
  together / DeepSeek-V4.1-Flash-1017           in 0.30  out 1.20  cache 0.006
  together / DeepSeek-V4.1-Flash-1214           in 0.24  out 0.96  cache 0.0048
      source: together.ai/pricing (Standard serverless tier), verified
      2026-12-28. The bare key matches both the full wire slug
      (deepseek-ai/DeepSeek-V4.1-Flash...) and the bare model name via
      bare_model().

Provider normalization (the reader/judge lanes register the _PROVIDERS
resolution names — openrouter/deepseek/openai/gemini; the model_adapters
lanes register the class names — openrouter/venice/deepseek-direct): the
``deepseek`` and ``deepseek-direct`` spellings fold onto the DeepSeek
table (same API family); every other provider keys by its own name.

Lookup: exact (provider, model) → bare-model (strip the vendor prefix up
to the last ``/``) → unpriced (None). "deepseek/deepseek-v4-flash" and
"deepseek-v4-flash" therefore both resolve on their own lanes.
"""
from __future__ import annotations

import sys

# #5128: refuse a <3.12 interpreter before the imports below — a module-level
# 3.11+-only import (`from datetime import UTC`) would fail first (D9 shape).
if sys.version_info < (3, 12):  # noqa: UP036 — intentional RUNTIME guard
    raise SystemExit(
        f"tools/longmem_eval/costing.py requires Python >= 3.12 (got "
        f"{sys.version_info[0]}.{sys.version_info[1]})"
    )

import math

# ── the rate book: ONE copy, in the product (#5058) ──────────────────────
#
# This module used to carry the pricing map itself. #5058 moved it to
# ``tortoise/token_rates.py`` because the PRODUCT now prices a call at the
# seam where it is accumulated (a route that reports no charge used to leave
# ``cost_usd: 0.0`` on every billable extraction). Two copies of a price list
# is how a stored number and the report's recomputation become two different
# prices for the same call, so the map lives in one place and this module
# re-exports it under the names the report code and its tests already use.
#
# ⛔ The disagreement with the vendor page is NOT resolved here: #14348
# measured DeepSeek's published deepseek-flash table at 2.1x this map's input
# rate and 4.3x its peak output rate, and which rate set is authoritative is
# the OPEN decision #14275 / #14348. See ``tortoise/token_rates.py``.
from tortoise import token_rates as _rates

# The re-export CONTRACT, declared as bindings rather than as `import X as Y`
# statements. Every name below is what this module published before #5058 moved
# the rate book into the product (`report.py`, `spend_guard.py` and the cost
# tests still import them from HERE), so removing one is a breaking change and
# not a tidy-up — `_MISS_KEY` in particular is read through the module
# (`costing._MISS_KEY`) by tests/test_capture_cost_measurement.py.
_CACHE_KEY = _rates.CACHE_KEY
_MISS_KEY = _rates.MISS_KEY
PRICING_MAP = _rates.PRICING_MAP
PRICING_TABLE_NAME = _rates.RATE_TABLE
PRICING_MAP_VERSION = _rates.RATE_TABLE_VERSION
lookup_rate = _rates.lookup_rate
price_tokens = _rates.price_tokens

__all__ = [
    "PRICING_MAP",
    "PRICING_MAP_VERSION",
    "PRICING_TABLE_NAME",
    "_CACHE_KEY",
    "_MISS_KEY",
    "lookup_rate",
    "price_tokens",
    "price_usage_envelope",
]


def price_usage_envelope(envelope: dict | None
                         ) -> tuple[float, bool, dict]:
    """Price a usage envelope (collector drain shape).

    Returns ``(cost_usd, priced, breakdown)`` where ``priced`` is True only
    when EVERY lane with usage_present rows was priced (any unpriced lane —
    unknown model OR usage_present=False spend — flips it False, and the
    lane lands in ``breakdown["unpriced"]`` with its reason). Priced lanes
    are ALWAYS totaled (an unpriced lane never zeroes the priced ones).
    """
    by_stage = ((envelope or {}).get("by_stage") or {})
    # Foreign/tampered input: every container level is guarded, so a
    # poisoned export degrades the lane rather than crashing report
    # assembly (the ``_tok`` contract below).
    if not isinstance(by_stage, dict):
        by_stage = {}
    lanes: list[dict] = []
    unpriced: list[dict] = []
    cost = 0.0
    for stage, providers in by_stage.items():
        if not isinstance(providers, dict):
            continue
        for provider, models in providers.items():
            if not isinstance(models, dict):
                continue
            for model, bucket in models.items():
                # Foreign/tampered buckets are skipped, never crashed on
                # (the module's "never crash, never a silent $0" contract).
                if not isinstance(bucket, dict):
                    bucket = {}
                entry = lookup_rate(provider, model)
                row = _price_lane(stage, provider, model, bucket, entry)
                if row["priced"]:
                    cost += row["usd"]
                lanes.append(row)
                if not row["priced"]:
                    unpriced.append(row)
    priced = not unpriced
    cost = round(cost, 6)
    return cost, priced, {
        "lanes": lanes,
        "unpriced": unpriced,
        "priced": priced,
        "estimated": [lane for lane in lanes if lane.get("estimated")],
        "map_version": PRICING_MAP_VERSION,
    }


def _percentile(xs: list[float], q: float) -> float:
    """Linear-interpolation percentile — the SAME convention as
    ``tools/longmem_eval/report.py:_percentile`` (kept local to avoid an
    import cycle: report.py consumes this module)."""
    if not xs:
        return 0.0
    xs = sorted(xs)
    k = (len(xs) - 1) * q
    lo = int(math.floor(k))  # noqa: RUF046
    hi = int(math.ceil(k))  # noqa: RUF046
    if lo == hi:
        return xs[lo]
    return xs[lo] + (xs[hi] - xs[lo]) * (k - lo)


def _row_props(row) -> dict | None:
    """Normalize an ``analytics_events`` row (or a bare properties dict)."""
    if not isinstance(row, dict):
        return None
    props = row.get("properties")
    if isinstance(props, dict):
        return props
    return row


def _measured_calls(props: dict) -> int:
    """Successful, METERED provider calls for one session row.

    Read from the ``by_stage`` envelope, which ``_accumulate_call_cost``
    only ever writes on a SUCCESSFUL call — unlike the row's top-level
    ``calls``, which is the extractor's ATTEMPT counter. The two differ for
    exactly the sessions this measurement exists to price honestly: a
    deadline-killed or failed generation is attempted (and, for a
    deadline-kill, billed) but never metered.

    A call counts as METERED when the lane produced a usage block
    (``usage_present``). When a lane has ANY usage-less call, only the calls
    that still reported a charge count — the calls with neither usage nor
    charge are the ones this measurement genuinely cannot see.

    #5854: a call whose TOKEN count was malformed is NOT metered either — the
    accumulator rejected the value instead of shaping it, so the lane carries
    the rejection in ``calls_without_tokens``. Without this subtraction those
    calls would be counted metered with 0 tokens, and a session whose only
    measurement was garbage would read as a fully-priced $0.
    """
    total = 0
    by_stage = props.get("by_stage") or {}
    if not isinstance(by_stage, dict):
        return 0
    for providers in by_stage.values():
        if not isinstance(providers, dict):
            continue
        for models in providers.values():
            if not isinstance(models, dict):
                continue
            for bucket in models.values():
                bucket = bucket if isinstance(bucket, dict) else {}
                calls = _as_int(bucket.get("calls"))
                rejected = _as_int(bucket.get("calls_without_tokens"))
                if bucket.get("usage_present"):
                    total += max(0, calls - rejected)
                    continue
                # No usage block: only the calls that still reported a
                # charge are measured.
                total += max(0, calls - _as_int(
                    bucket.get("calls_without_cost")))
    return total


def _provider_reported_from_lanes(props: dict) -> float:
    """The provider's OWN money inside a ``cost_source: "mixed"`` row.

    A mixed row's top-level ``cost_usd`` is a BLEND: the lanes whose every call
    was priced from the committed rate book carry this map's arithmetic, the
    rest carry a charge the provider actually reported. Reading the blended
    total into ``provider_reported_usd`` credits a provider with money it never
    invoiced (#5058 review, cycle 4), so the split is taken at the LANE, where
    ``_accumulate_call_cost`` records it — the same predicate ``cost_by_stage``
    applies.

    ⛔ A lane that is ITSELF mixed keeps its blended ``cost_usd``: an exact
    split there needs a per-lane stored table amount beside the count, which is
    the follow-up this leaves STATED rather than implied.
    """
    total = 0.0
    by_stage = props.get("by_stage") or {}
    if not isinstance(by_stage, dict):
        return 0.0
    for providers in by_stage.values():
        if not isinstance(providers, dict):
            continue
        for models in providers.values():
            if not isinstance(models, dict):
                continue
            for lane in models.values():
                lane = lane if isinstance(lane, dict) else {}
                calls = _as_int(lane.get("calls"))
                from_table = _as_int(lane.get("calls_priced_from_table"))
                if calls > 0 and from_table >= calls:
                    continue        # the whole lane is this map's arithmetic
                raw = lane.get("cost_usd")
                if (isinstance(raw, bool) or not isinstance(raw, (int, float))
                        or abs(raw) > 1e300
                        or (isinstance(raw, float)
                            and not math.isfinite(raw))):
                    continue
                total += float(raw)
    return round(total, 6)


def _as_int(value, default: int = 0) -> int:
    """Poison-tolerant integer read, mirroring ``_price_lane._tok``: a
    tampered/foreign value (bool, non-finite, absurd magnitude, junk type)
    degrades to ``default`` instead of crashing report assembly.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    if abs(value) > 1e300:
        return default
    if isinstance(value, float) and not math.isfinite(value):
        return default
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return default


def _as_token_count(value) -> int | None:
    """Read a stored TOKEN count, or ``None`` when it cannot be one (#3840).

    The reader-side counterpart of ``extractor_v2._normalise_token_count``,
    and the rules are deliberately THAT function's, not ``_as_int``'s:

    * ``bool`` / non-numeric / non-finite / ``|v| > 1e300`` — not a number
      (via the shared ``_valid_number`` predicate, so this and
      ``_price_lane._tok`` cannot drift);
    * a **negative** is rejected. #5854 established that a token count cannot
      be negative and that accepting one sign-flips a total while the row
      still reads priced. ``_price_lane._tok`` already rejects it for the
      dollar path; the token path must not re-open the hole the same issue
      closed, or a pre-#5854 row stored in ``analytics_events`` reports a
      negative calibration total with nothing disclosed;
    * a **non-integral float** is rejected, never floored — the same
      reject-and-disclose decision the emit seam makes (``int(100.9)`` would
      shape a plausible wrong count). ``_price_lane._tok`` is laxer here
      because it prices a RATE against the number; a COUNT has no such
      latitude.

    ``None`` is a DISCLOSED ABSENCE — the caller marks the capture's token
    figure as a floor (``partial_captures``) rather than substituting a
    shaped ``0``, which would read as a genuinely tiny extraction.
    """
    if not _valid_number(value) or value < 0:
        return None
    if isinstance(value, float) and not value.is_integer():
        return None
    return int(value)


def _lane_tokens_absent(props: dict) -> bool:
    """#3840: a METERED lane in this row carried no token field at all.

    The row-level token totals cannot see this case: a call that reported a
    CHARGE but no token field has ``has_usage`` true at the accumulator
    (``extractor_v2._accumulate_call_cost``), so its lane counts as metered
    (``_measured_calls``), adds 0 to every token total, and inflates nothing
    the attempt-based disclosures would notice. When such a call shares a
    capture with a token-bearing one the row total is non-zero, so the
    session-level ``tokenless`` test misses it too — the measured tokens are
    silently short, which is the one outcome this measurement must never
    produce. Reading the lanes is the only place the absence is still
    visible.
    """
    by_stage = props.get("by_stage") or {}
    if not isinstance(by_stage, dict):
        return False
    for providers in by_stage.values():
        if not isinstance(providers, dict):
            continue
        for models in providers.values():
            if not isinstance(models, dict):
                continue
            for bucket in models.values():
                bucket = bucket if isinstance(bucket, dict) else {}
                if not bucket.get("usage_present"):
                    continue
                if _as_int(bucket.get("calls")) <= 0:
                    continue
                if (_as_token_count(bucket.get("prompt_tokens")) or 0) \
                        + (_as_token_count(bucket.get("completion_tokens"))
                           or 0) == 0:
                    return True
    return False


def cost_per_session_distribution(rows: list[dict] | None) -> dict:
    """#3359 report-time ``cost_per_session`` (thresholds.yaml A18) producer.

    Consumes ``analytics_events`` rows with ``event_name == "capture_cost"``
    (or bare properties dicts). Per row:

    * the provider's OWN reported charge (``properties.cost_usd``) is the
      primary number (#2906 — in-band reconciliation), used whenever the
      row discloses no unpriced calls (``calls_without_cost == 0``);
    * when a row has unpriced calls, the raw ``by_stage`` token envelope is
      repriced from the versioned ``PRICING_MAP`` (a provider that stops
      reporting a charge, or a map correction, never invalidates the
      measurement).

    THE POPULATION (why ``n`` != ``n_rows``). ``p50``/``p95`` are computed
    over sessions that actually ran a METERED extraction. A row with no
    attempted call (``calls == 0`` — an empty/turn-less capture) and a row
    whose calls were all attempted but never metered (``measured_calls ==
    0`` — e.g. every generation deadline-killed) carry NO measured spend, and
    silently counting them as $0 would drag p50 toward zero for exactly the
    reason the launch gate exists. They are EXCLUDED from the percentiles and
    counted separately in ``excluded_no_calls`` / ``excluded_unmeasured``, so
    a missing measurement can never read as a cheap one. ``deadline_aborts``
    is reported alongside: deadline-killed generations are billed upstream
    but produce no tokens, so they are spend this measurement cannot price.

    Returns ``{n, n_rows, p50, p95, max, total_usd, provider_reported_usd,
    map_priced_usd, unpriced_sessions, priced_sessions, fully_priced, tokens,
    calls_without_cost, calls_without_usage, calls_without_tokens,
    deadline_aborts, route_cost_overflows,
    unattributed_calls, unattributed_captures, unmetered_attempts,
    excluded_no_calls, excluded_unmeasured, source, map_version,
    heaviest}``.
    ``source`` is ``provider`` / ``map`` / ``mixed``; ``unpriced_sessions``
    counts sessions whose tokens could NOT be priced even from the map —
    surfaced, never silently zeroed. ``heaviest`` lists the costliest
    included sessions individually (the p95/heaviest read the pricing
    decision is actually made from).

    #3840 — ``tokens`` is the TOKEN half of the per-capture record, over the
    SAME included sessions as the cost percentiles: ``prompt`` / ``completion``
    / ``total`` summed across them, and ``p50`` / ``p95`` / ``max`` of the
    per-CAPTURE total. ``total`` is derived (``prompt + completion``) rather
    than carried as a fourth stored counter, and the median/p95 pair is the
    figure the issue names — a mean is dominated by outliers. Three
    disclosures ride it: ``partial_captures`` (the capture's tokens are a
    floor — unmetered, #3824-unrolled, a metered call reporting a charge but
    no token field, or a stored value the reader rejected),
    ``tokenless_captures`` (calls were metered yet produced no usable token
    count — absent, zero, or rejected — so the 0 is an absence, not a tiny
    extraction) and
    ``invalid_token_captures`` (a negative or non-integral stored count,
    rejected rather than shaped — #5854's reject-don't-shape rule on the
    reader side); ``lower_bound`` is true when any capture's figure is a
    floor.

    ``provider_reported_usd`` and ``map_priced_usd`` OVERLAP and are NOT
    additive: both are accumulated over every row carrying the respective
    evidence (see the ``overlap: True`` marker in the return), so a row
    with BOTH a provider total and priceable tokens lands in both fields.
    They show which pricing source carried the window — never read them as
    components of ``total_usd`` (the session-total distribution's sum,
    i.e. the spend actually reported).

    PER SESSION, NOT PER ROW. ``analytics_events`` is append-only and a
    failed capture that is then retried (#2335 WI-2b) writes a SECOND row
    for the SAME ``session_id`` — the retry's spend only. Percentiling rows
    directly would split one session's true cost across two samples and
    understate it for exactly the long/flaky sessions the p95 read is
    about, so rows are summed per ``session_id`` FIRST and the distribution
    is over session totals. ``p50``/``p95`` are therefore "$/session" in the
    literal sense.

    #3824 — THE ABSENCE IS A SESSION TOO. A capture that reached the
    provider but whose roll-up did not survive (the M2 lane, #3747) writes a
    row carrying ``unattributed`` — and before this change it wrote no row
    at all, so it contributed to NOTHING here: not ``n_rows``, not ``n``,
    not ``excluded_no_calls``, not ``unmetered_attempts``. ``unmetered`` is
    computed WITHIN a row, so a session with no row can never be unmetered —
    the denominator simply undercounts, and the cohort cap set from it
    under-refuses in exactly the case it exists to catch. Those disclosed
    calls now fold into ``attempts`` (they are attempts with no meterable
    response, like a timed-out call), so they land in ``unmetered_attempts``,
    the session is excluded as ``unmetered`` rather than mislabelled
    ``no_calls``, ``fully_priced`` refuses to read true, and
    ``unattributed_calls`` / ``unattributed_captures`` name the cause.
    """
    costs: list[float] = []
    heaviest: list[dict] = []
    provider_total = 0.0
    map_total = 0.0
    unpriced = 0
    without_cost_total = 0
    without_usage_total = 0
    without_tokens_total = 0
    route_cost_overflows_total = 0
    deadline_aborts = 0
    unattributed_total = 0
    unattributed_captures = 0
    unmetered_attempts = 0
    excluded_no_calls = 0
    excluded_unmeasured = 0
    used_map = 0
    used_provider = 0
    n_rows = 0
    # session key -> aggregate. A row without a ``session_id`` gets its own
    # synthetic key (it cannot be attributed to another session).
    sessions: dict[str, dict] = {}
    # #3840: the token figures, accumulated over the SAME included population
    # as ``costs``. ``token_totals`` is the per-CAPTURE sample the issue asks
    # for (median + p95, not a mean — a mean is dominated by outliers).
    token_totals: list[int] = []
    prompt_tokens_total = 0
    completion_tokens_total = 0
    tokens_lower_bound = 0
    tokenless_captures = 0
    invalid_token_captures = 0
    for row in rows or []:
        props = _row_props(row)
        if props is None:
            continue
        n_rows += 1
        # A provider total is only AUTHORITATIVE when the key was actually
        # supplied and is a sane number. An absent/None/junk ``cost_usd``
        # sanitizes to 0.0 for the percentile's sake, but must NOT then be
        # taken as "the provider reported $0" — that would emit a silent $0
        # with ``fully_priced`` true while the row's own priceable tokens
        # were discarded (the exact failure this module exists to disclose).
        raw_provider = props.get("cost_usd")
        provider_reported = not (
            isinstance(raw_provider, bool)
            or not isinstance(raw_provider, (int, float))
            # Magnitude BEFORE isfinite: ``math.isfinite`` on a huge
            # arbitrary-precision int raises OverflowError (a 400-digit
            # JSON integer is valid JSON and loads as ``int``).
            or abs(raw_provider) > 1e300
            or (isinstance(raw_provider, float)
                and not math.isfinite(raw_provider)))
        provider_usd = float(raw_provider) if provider_reported else 0.0
        # #5058 review P2: the row's own stamp decides WHOSE money this is.
        # A row stamped ``cost_source: "table"`` carries this map's arithmetic
        # (the product priced a provider-silent call at the accumulate seam),
        # so crediting it to ``provider_reported_usd`` would report the map's
        # own arithmetic as an invoice — the exact rule the per-session block
        # below enforces. The aggregate now enforces it too; the figure is
        # still reported, under ``map_priced_usd``.
        # ⛔ A ``"mixed"`` row is a BLEND, so the whole of it must not land in
        # the provider arm either: the provider's part is read at the lane
        # (``_provider_reported_from_lanes``), which is where the provenance is
        # recorded. Measured before this: session ``provider_reported_usd``
        # 0.000368 against a per-stage sum of 0.000200 for the same row.
        stored_source = props.get("cost_source")
        table_priced_row = stored_source == "table"
        map_usd, priced, _ = price_usage_envelope(
            {"by_stage": props.get("by_stage") or {}})
        without = _as_int(props.get("calls_without_cost"))
        without_usage = _as_int(props.get("calls_without_usage"))
        without_tokens = _as_int(props.get("calls_without_tokens"))
        deadline_aborts += _as_int(props.get("deadline_aborts"))
        # Reporting totals stay over EVERY row (the aggregate spend is real
        # even where a single row cannot be priced) — but the PROVIDER arm
        # takes only money a provider actually reported (#5058 review P2).
        if not table_priced_row:
            provider_total += (
                provider_usd if stored_source != "mixed"
                else _provider_reported_from_lanes(props))
        map_total += map_usd
        without_cost_total += without
        without_usage_total += without_usage
        without_tokens_total += without_tokens
        route_cost_overflows_total += _as_int(props.get("route_cost_overflows"))
        measured = _measured_calls(props)
        # #3824: calls the writer disclosed as made-but-unrolled (F2 — the
        # row exists, the roll-up did not). They are ATTEMPTS with no
        # meterable response, exactly like a provider-side timeout, so they
        # fold into ``attempts`` below and reach ``unmetered_attempts``.
        # Counting them as nothing is the undercount #3824 exists to remove.
        unattributed = _as_int(props.get("unattributed"))
        unattributed_total += unattributed
        sid = props.get("session_id")
        sess = sessions.setdefault(
            str(sid) if sid else f"__row{n_rows}",
            {"session_id": sid, "cost": 0.0, "rows": 0, "attempts": 0,
             "measured": 0, "without": 0, "unattributed": 0,
             "prompt_tokens": 0, "completion_tokens": 0,
             "token_gap": False, "invalid_tokens": 0,
             "used_map": False, "used_provider": False, "unpriced": False})
        sess["rows"] += 1
        sess["attempts"] += _as_int(props.get("calls")) + unattributed
        sess["unattributed"] += unattributed
        sess["measured"] += measured
        sess["without"] += without
        # #3840: the TOKEN half of the per-capture record. Summed per session
        # by the SAME grouping the cost percentiles use — a second session
        # key here would let the cost figure and the token figure disagree
        # about which captures they describe (#3843's one-record rule).
        # ``_as_token_count`` is the reader-side counterpart of the emit
        # seam's normaliser (#5854): a value that cannot be a token count —
        # a negative above all — contributes NO number and marks the
        # capture's token figure as a floor, instead of being truncated, or
        # sign-flipped, into a plausible-looking wrong one.
        for key in ("prompt_tokens", "completion_tokens"):
            raw_tokens = props.get(key)
            parsed_tokens = _as_token_count(raw_tokens)
            if parsed_tokens is None:
                # an ABSENT key is the ordinary zero (a metered call may
                # report none); a PRESENT, unusable value is a rejection
                if raw_tokens is not None:
                    sess["invalid_tokens"] += 1
                continue
            sess[key] += parsed_tokens
        if _lane_tokens_absent(props):
            sess["token_gap"] = True
        # #5058: WHICH PRICE BOOK produced the stored total. Since the
        # product prices a provider-silent call at the accumulate seam, a row
        # can now carry a complete ``cost_usd`` that is NOT a provider
        # invoice — it is this map applied to the row's own tokens. Reading
        # that as ``provider_reported_usd`` would credit the map's arithmetic
        # to the provider, so the row's own stamp decides: ``"table"`` is the
        # map, and ``"mixed"`` is BOTH — its ``cost_usd`` is the session's real
        # total, but its ATTRIBUTION is not wholly the provider's, so it is
        # labelled ``mixed`` rather than ``provider`` (the blended total stays
        # in ``sess["cost"]``, which is a total, not an attribution).
        # (``stored_source`` is read once, above, where it also keeps the map's
        # money out of the aggregate provider arm.)
        table_priced = table_priced_row
        if without == 0 and provider_reported and not table_priced:
            sess["cost"] += provider_usd
            sess["used_provider"] = True
            if stored_source == "mixed":
                # part of this total is the rate book's arithmetic — say so
                sess["used_map"] = True
        elif priced or (table_priced and provider_reported):
            # ``table_priced`` means the STORED number is this map's own
            # arithmetic (the product priced the call at the accumulate seam),
            # so it is honoured as the map's money — never re-derived, which
            # would discard a charge that was actually measured. ⚠️ It is only
            # honoured when it EXISTS: a row stamped ``table`` whose
            # ``cost_usd`` is null/missing carries no stored price at all, so
            # it falls through to ``map_usd`` (0.0 only if the tokens cannot be
            # priced either, which the ``priced`` arm has already excluded).
            if table_priced and provider_reported:
                sess["cost"] += provider_usd
            else:
                sess["cost"] += map_usd
            sess["used_map"] = True
        else:
            # No usable provider total AND nothing priceable from the map:
            # a lower bound (0.0 when the key was absent), disclosed below.
            sess["cost"] += provider_usd  # lower bound; disclosed below
            sess["unpriced"] = True
    for sess in sessions.values():
        # Attempts that produced no meterable response (a provider-side
        # timeout is the common case — the adapter's 60 s read timeout fires
        # long before the extractor's own deadline, so it is NOT the
        # `deadline_aborts` class). They may still be billed upstream, so a
        # session carrying them must not report as fully priced.
        sess["unmetered"] = max(0, sess["attempts"] - sess["measured"])
        # Counted for EVERY session, including the ones excluded below: an
        # all-unmetered session is exactly the billed-spend-we-cannot-see
        # case this counter exists for, so excluding it must not also erase
        # the disclosure — nor leave ``fully_priced`` true.
        unmetered_attempts += sess["unmetered"]
        # #3824: a session whose attempts included unrolled calls is the
        # capture the reader must be able to NAME, not merely exclude.
        if sess["unattributed"]:
            unattributed_captures += 1
        if sess["attempts"] == 0 and sess["measured"] == 0:
            excluded_no_calls += 1
            continue
        if sess["measured"] == 0 and sess["cost"] == 0.0:
            # Calls were attempted, nothing was metered — no measurement
            # exists, so this must not enter the distribution as a $0.
            excluded_unmeasured += 1
            continue
        session_cost = round(sess["cost"], 6)
        costs.append(session_cost)
        # #3840: the token sample for THIS capture, over the SAME included
        # population as ``costs`` — the two distributions must never describe
        # different sets of captures.
        session_tokens = sess["prompt_tokens"] + sess["completion_tokens"]
        token_totals.append(session_tokens)
        prompt_tokens_total += sess["prompt_tokens"]
        completion_tokens_total += sess["completion_tokens"]
        # #3840 disclosure, the token-side mirror of ``unpriced``: the token
        # count is a FLOOR whenever we know a call happened that we could not
        # see the tokens of — an unmetered/timeout attempt, an #3824 unrolled
        # call, a METERED call that carried a charge but no token field (the
        # mixed case ``_lane_tokens_absent`` finds, which no attempt-based
        # counter can see), or a token value the reader rejected (a negative
        # or a fraction — #5854's reject-don't-shape rule, reader half).
        # Counted ONCE per capture: three overlapping causes must not read as
        # three captures.
        if sess["unmetered"] or sess["token_gap"] or sess["invalid_tokens"]:
            tokens_lower_bound += 1
        if sess["invalid_tokens"]:
            invalid_token_captures += 1
        # A capture whose calls were all metered yet produced NO usable token
        # count — absent, an honest zero, or rejected. An absence wearing a 0,
        # counted separately rather than left to deflate p50 as a genuinely
        # tiny extraction. It CAN overlap ``invalid_token_captures`` (a
        # rejected value with no other usable count in the capture is both; a
        # rejected value beside a usable one is only invalid), so the rendered
        # wording must not claim "no token field" for a capture that had one.
        if sess["measured"] > 0 and session_tokens == 0:
            tokenless_captures += 1
        if sess["unpriced"]:
            unpriced += 1
        # Count only what was actually used. A session whose lanes were all
        # UNPRICED set neither flag, and must not be counted as both (that
        # would report ``source: "mixed"`` for a dataset where nothing was
        # priced at all).
        if sess["used_map"]:
            used_map += 1
        if sess["used_provider"]:
            used_provider += 1
        if sess["used_map"] and sess["used_provider"]:
            heaviest_source = "mixed"
        elif sess["used_map"]:
            heaviest_source = "map"
        elif sess["used_provider"]:
            heaviest_source = "provider"
        else:
            heaviest_source = "unpriced"
        heaviest.append({
            "session_id": sess["session_id"],
            "cost_usd": session_cost,
            "calls": sess["attempts"],
            "measured_calls": sess["measured"],
            "rows": sess["rows"],
            "calls_without_cost": sess["without"],
            "unattributed_calls": sess["unattributed"],
            "unmetered_attempts": sess["unmetered"],
            # #3840: the capture-level token read, so the "this capture was
            # unusually expensive" drill-down can be read in tokens too —
            # the whole point of a calibration figure that is comparable
            # across providers and models.
            "prompt_tokens": sess["prompt_tokens"],
            "completion_tokens": sess["completion_tokens"],
            "total_tokens": session_tokens,
            "source": heaviest_source,
        })
    if used_map == 0:
        source = "provider"
    elif used_provider == 0 and unpriced == 0:
        source = "map"
    else:
        source = "mixed"
    heaviest.sort(key=lambda r: r["cost_usd"], reverse=True)
    return {
        "n": len(costs),
        "n_rows": n_rows,
        "p50": _percentile(costs, 0.50),
        "p95": _percentile(costs, 0.95),
        "max": max(costs) if costs else 0.0,
        "total_usd": round(sum(costs), 6),
        "provider_reported_usd": round(provider_total, 6),
        "map_priced_usd": round(map_total, 6),
        # Diagnostic, NOT additive (see the docstring): the marker makes the
        # overlap machine-checkable so a consumer cannot sum the two into a
        # phantom "total spend".
        "overlap": True,
        "unpriced_sessions": unpriced,
        # Sessions with an actual PRICED number. ``n`` counts every session
        # whose spend is reported (an all-unpriced session still contributes
        # its provider-reported lower bound, which may be $0), so a consumer
        # needs this to tell "measured" from "nothing could be priced".
        "priced_sessions": max(0, len(costs) - unpriced),
        # #3840 — THE TOKEN SET. The issue's metric list asks for input
        # tokens, output tokens, and TOTAL tokens as a tracked figure; the
        # "total" is the one that is comparable across providers and models,
        # and it is DERIVED here (prompt + completion) rather than stored as
        # a fourth redundant counter on the row. A stored total is a second
        # representation of the same quantity and can drift from the parts
        # (the #5868 lesson: a sub-total that will not reconcile is worse
        # than no sub-total). Every model route we call is OpenAI-compatible,
        # where ``usage.total_tokens == prompt_tokens + completion_tokens``,
        # so the derivation is exact rather than an approximation.
        #
        # THE POPULATION IS THE COST POPULATION — the same included sessions
        # as ``costs``, so "tokens per capture" and "$ per capture" can never
        # describe different captures.
        "tokens": {
            "sessions": len(token_totals),
            "prompt": prompt_tokens_total,
            "completion": completion_tokens_total,
            "total": prompt_tokens_total + completion_tokens_total,
            "p50": _percentile([float(t) for t in token_totals], 0.50),
            "p95": _percentile([float(t) for t in token_totals], 0.95),
            "max": max(token_totals) if token_totals else 0,
            # Captures whose token count is a FLOOR: at least one call
            # happened whose tokens we could not see — an unmetered or
            # #3824-unrolled attempt, a metered call that reported a charge
            # but no token field, or a value the reader rejected.
            "partial_captures": tokens_lower_bound,
            # Captures whose calls were all metered yet produced NO usable
            # token count (the field was absent, was an honest zero, or was
            # rejected). An absence wearing a 0, disclosed rather than left
            # to deflate p50 as a genuinely tiny extraction. A SUBSET of
            # ``partial_captures``; it CAN overlap ``invalid_token_captures``
            # (a rejected value with no other usable count is both), which is
            # why the rendered cause says "no usable token count" and not
            # "no token field".
            "tokenless_captures": tokenless_captures,
            # Captures carrying a token value the reader REJECTED (a negative
            # or a non-integral float — #5854's reject-don't-shape rule
            # applied on the reader side). A subset of ``partial_captures``,
            # named separately so a pre-#5854 row in ``analytics_events`` is
            # visible rather than merely present in a count.
            "invalid_token_captures": invalid_token_captures,
            "lower_bound": bool(tokens_lower_bound or tokenless_captures),
        },
        # True only when EVERY counted session was fully priced — no unpriced
        # lanes AND no attempt that produced no meterable response.
        "fully_priced": bool(costs) and unpriced == 0
        and unmetered_attempts == 0,
        # Attempts that produced no meterable response. Possibly billed
        # upstream, never silently priced at $0. Includes #3824's
        # billed-but-unrolled calls.
        "unmetered_attempts": unmetered_attempts,
        # #3824: the unrolled-call share of the line above, named by cause.
        # ``unattributed_calls`` is COUNTED INSIDE ``unmetered_attempts``
        # (not additive with it); ``unattributed_captures`` is how many
        # sessions carried any. Both are zero for a replay-only window.
        "unattributed_calls": unattributed_total,
        "unattributed_captures": unattributed_captures,
        "calls_without_cost": without_cost_total,
        "calls_without_usage": without_usage_total,
        "calls_without_tokens": without_tokens_total,
        # #5868: OVERFLOW EVENTS — a row whose ``by_stage`` breakdown dropped a
        # cost sub-total it could not represent (one event may stand for
        # several calls at the merge seams). ``cost_usd`` is still the
        # authoritative total UNLESS the row also carries
        # ``calls_without_cost``; this counter is a BREAKDOWN disclosure only —
        # it says the ``by_stage`` partition is incomplete and may not
        # reconcile with ``cost_usd`` in either direction (when the session sum
        # overflowed too, the two can still agree).
        "route_cost_overflows": route_cost_overflows_total,
        "deadline_aborts": deadline_aborts,
        "excluded_no_calls": excluded_no_calls,
        "excluded_unmeasured": excluded_unmeasured,
        "source": source,
        "map_version": PRICING_MAP_VERSION,
        "heaviest": heaviest,
    }


def cost_by_stage(rows: list[dict] | None) -> dict:
    """#3359 per-stage / per-model priced breakdown across ``capture_cost``
    rows — the evidence for whether the cheap-point-model mitigation works.

    Aggregates the ``by_stage`` token envelopes (not the row totals) through
    the SAME versioned ``PRICING_MAP``, so each stage carries its own
    measured tokens, the provider's own reported charge, and the map-priced
    equivalent. Returns ``{"by_stage": {stage: {...}}, "map_version":
    <PRICING_MAP_VERSION>, "overlap": True}`` where each stage has
    ``calls``/``prompt_tokens``/``completion_tokens``/``provider_reported_usd``
    /``map_priced_usd``/``models`` (``{provider: {model: {...}}}``) and
    ``unpriced_calls`` (map-less calls — never silently $0).

    ``overlap`` is carried on the return, on every stage bucket, AND on
    every per-model lane entry: ``provider_reported_usd`` and
    ``map_priced_usd`` are the provider's own charge and the map's price for
    the SAME tokens, so they are NOT additive and must never be summed into
    a "total spend".
    """
    stages: dict[str, dict] = {}
    for row in rows or []:
        props = _row_props(row)
        if props is None:
            continue
        by_stage = props.get("by_stage") or {}
        if not isinstance(by_stage, dict):
            continue
        for stage, providers in by_stage.items():
            if not isinstance(providers, dict):
                continue
            bucket = stages.setdefault(stage, {
                "calls": 0, "prompt_tokens": 0, "completion_tokens": 0,
                "provider_reported_usd": 0.0, "map_priced_usd": 0.0,
                "unpriced_calls": 0, "models": {}})
            for provider, models in providers.items():
                if not isinstance(models, dict):
                    continue
                for model, lane in models.items():
                    lane = lane if isinstance(lane, dict) else {}
                    calls = _as_int(lane.get("calls"))
                    # #3840: the lane token reads obey the SAME
                    # reject-don't-shape rule the distribution's token block
                    # does (``_as_token_count``: no negative, no fraction, no
                    # poison), because these values now feed the report's
                    # per-stage and per-model ``in=``/``out=``/``total=`` —
                    # part of the metric set. Reading them with ``_as_int``
                    # would let ONE metric set render a negative token count on
                    # the stage line while the capture line rejected and
                    # disclosed the very same row: two readers, two rules.
                    ptoks = _as_token_count(lane.get("prompt_tokens")) or 0
                    ctoks = _as_token_count(lane.get("completion_tokens")) or 0
                    raw_reported = lane.get("cost_usd")
                    if (isinstance(raw_reported, bool)
                            or not isinstance(raw_reported, (int, float))
                            # Magnitude BEFORE isfinite (huge ints raise
                            # OverflowError in math.isfinite).
                            or abs(raw_reported) > 1e300
                            or (isinstance(raw_reported, float)
                                and not math.isfinite(raw_reported))):
                        reported = 0.0
                    else:
                        reported = float(raw_reported)
                    lane_map_usd, lane_priced, _ = price_usage_envelope(
                        {"by_stage": {stage: {provider: {model: lane}}}})
                    bucket["calls"] += calls
                    bucket["prompt_tokens"] += ptoks
                    bucket["completion_tokens"] += ctoks
                    # #5058 review P2: the SAME rule the per-session block
                    # applies (see ``cost_per_session_distribution``) — a lane
                    # whose every call was priced from the committed rate book
                    # carries this map's arithmetic in ``cost_usd``, and calling
                    # that a PROVIDER-reported figure credits a provider that
                    # never invoiced it. The lane's own counter decides; a mixed
                    # lane keeps the stored total, the same convention the
                    # session block states. Measured before this guard, one
                    # provider-silent known-route call reported
                    # ``provider_reported_usd 0.000168`` at the stage level while
                    # the session level correctly read ``0.0``.
                    lane_from_table = _as_int(
                        lane.get("calls_priced_from_table"))
                    table_only = calls > 0 and lane_from_table >= calls
                    if not table_only:
                        bucket["provider_reported_usd"] = round(
                            bucket["provider_reported_usd"] + reported, 6)
                    bucket["map_priced_usd"] = round(
                        bucket["map_priced_usd"] + lane_map_usd, 6)
                    if not lane_priced:
                        bucket["unpriced_calls"] += calls
                    entry = (bucket["models"].setdefault(provider, {})
                             .setdefault(model, {
                                 "calls": 0, "prompt_tokens": 0,
                                 "completion_tokens": 0,
                                 "provider_reported_usd": 0.0,
                                 "map_priced_usd": 0.0, "priced": True,
                                 # The SAME non-additive pair appears at
                                 # this leaf, so the marker must too — the
                                 # `--out` JSON emits this shape verbatim.
                                 "overlap": True,
                                 "estimated": bool(
                                     (lookup_rate(provider, model) or {})
                                     .get("estimated", False))}))
                    # AND-merge: ``priced`` is per-LANE (it depends on the
                    # row's ``usage_present``), so a lane that is priced in
                    # one row and unpriced in another must end up UNPRICED —
                    # latching the first row's flag would print a
                    # priced-looking lane whose tokens partly were not.
                    entry["priced"] = bool(entry["priced"] and lane_priced)
                    entry["calls"] += calls
                    entry["prompt_tokens"] += ptoks
                    entry["completion_tokens"] += ctoks
                    # #5058 review P2 (cycle 4): the LEAF carries the same
                    # non-additive pair as its bucket, so the same provenance
                    # rule has to reach it — measured before this guard, the
                    # stage read ``provider_reported_usd 0.0`` while this leaf
                    # read ``0.000168`` for the same table-priced lane, and
                    # ``tools/capture_cost_report.py`` prints the leaf's
                    # ``reported=`` line one line under the stage's.
                    if not table_only:
                        entry["provider_reported_usd"] = round(
                            entry["provider_reported_usd"] + reported, 6)
                    entry["map_priced_usd"] = round(
                        entry["map_priced_usd"] + lane_map_usd, 6)
    # Drop stages that ended up with no usable lane (a poisoned/foreign
    # stage value must not surface as a phantom ``calls=0`` row).
    for stage in [s for s, b in stages.items() if not b["models"]]:
        del stages[stage]
    for bucket in stages.values():
        bucket["map_priced_usd"] = round(bucket["map_priced_usd"], 6)
        bucket["provider_reported_usd"] = round(
            bucket["provider_reported_usd"], 6)
        # Same non-additive pair as the distribution return: a stage's
        # provider total and its map valuation are two views of the SAME
        # tokens, so summing them manufactures phantom spend. Marked on
        # every bucket too, so a consumer reading `by_stage` directly cannot
        # miss what the top-level `overlap` marker already says.
        bucket["overlap"] = True
    return {"by_stage": stages, "map_version": PRICING_MAP_VERSION,
            "overlap": True}


def _valid_number(v) -> bool:
    """A real, finite, bounded number — a ``bool`` is NOT a number here.

    #5854: the shared predicate behind ``_price_lane._tok`` and its
    negative-token detection, so the two can never drift. ``abs(v) > 1e300``
    runs BEFORE ``isfinite`` because ``math.isfinite`` on a huge
    arbitrary-precision ``int`` raises ``OverflowError``.
    """
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return False
    if abs(v) > 1e300:
        return False
    return not (isinstance(v, float) and not math.isfinite(v))


def _price_lane(stage: str, provider: str, model: str, bucket: dict,
                entry: dict | None) -> dict:
    def _tok(key: str) -> int | float:
        """Bounded token read: poison in a tampered checkpoint bucket (non-
        finite / |v| > 1e300 / bool) is excluded, never converted — the lane
        degrades to unpriced instead of crashing report assembly (round-2
        code-review P2, mirroring report._numeric).

        #5854: a NEGATIVE is excluded too. A token count cannot be negative,
        and an accepted one feeds ``prompt * rate`` straight into the dollar
        total, so a stored/replayed row written before the accumulator's
        token normaliser landed would sign-flip a session cost negative while
        the reader still reported the session ``fully_priced``. This is the
        same poison-tolerance contract, extended to the one sign the reader
        still let through.
        """
        v = bucket.get(key, 0) or 0
        if not _valid_number(v) or v < 0:
            return 0
        return v

    prompt = _tok("prompt_tokens")
    completion = _tok("completion_tokens")
    hit = _tok(_CACHE_KEY)
    usage_present = bucket.get("usage_present", True)
    # #5854: a negative token must not read as a silent $0 either. It is
    # poison the accumulator would now reject, but a row stored before the
    # fix still carries it, so the lane is marked UNPRICED (disclosed) rather
    # than priced at 0 — a missing measurement can never read as a cheap one.
    negative_token = any(
        _valid_number(bucket.get(k)) and bucket.get(k, 0) < 0
        for k in ("prompt_tokens", "completion_tokens", _CACHE_KEY))
    row: dict = {
        "stage": stage, "provider": provider, "model": model,
        "prompt_tokens": prompt, "completion_tokens": completion,
        "calls": bucket.get("calls", 0), "usd": 0.0,
        "priced": True, "estimated": False,
        "usage_present": usage_present,
        "cache_discount_applied": False, "cache_discount_unpriced": False,
    }
    calls_without_usage = bucket.get("calls_without_usage", 0) or 0
    if isinstance(calls_without_usage, bool) \
            or not isinstance(calls_without_usage, (int, float)) or abs(calls_without_usage) > 1e300 or (isinstance(calls_without_usage, float)
          and not math.isfinite(calls_without_usage)):
        calls_without_usage = 0
    row["calls_without_usage"] = int(calls_without_usage)
    calls_without_tokens = bucket.get("calls_without_tokens", 0) or 0
    if isinstance(calls_without_tokens, bool) \
            or not isinstance(calls_without_tokens, (int, float)) \
            or abs(calls_without_tokens) > 1e300 or (isinstance(calls_without_tokens, float)
          and not math.isfinite(calls_without_tokens)):
        calls_without_tokens = 0
    row["calls_without_tokens"] = int(calls_without_tokens)
    if entry is None:
        row.update(priced=False,
                   reason="unknown_model" if usage_present
                   else "usage_present_false")
        return row
    if not usage_present:
        row.update(priced=False, reason="usage_present_false")
        return row
    if negative_token:
        # #5854: disclosed, never priced — see the detection above.
        row.update(priced=False, reason="negative_token")
        return row
    row["estimated"] = bool(entry.get("estimated"))
    # #5058: the ARITHMETIC is ``tortoise.token_rates.price_tokens``'s, not a
    # second copy of it. The product prices a call at the accumulate seam from
    # the same table, so a stored cost and this recomputation cannot disagree
    # about a RATE — the formula is written once. (A multi-call stored total is
    # still the sum of per-call 6dp charges, so it can differ from one rounding
    # of the aggregate by up to N × 5e-7; the raw tokens are kept.) The cache
    # FLAGS below stay here: they are report-time disclosures about a stored
    # row, not part of the price.
    #
    # ⚠️ ``hit > prompt`` (a bucket that contradicts itself): ``price_tokens``
    # prices it as NO cache hit, matching ``extractor_v2._accumulate_call_cost``'s
    # clamp, so the input is full-priced and ``cache_discount_applied`` below
    # stays False. The pre-#5058 reader instead applied ``prompt × rate`` AND
    # ``hit × cache_rate`` (``miss = max(0, prompt - hit)``), which over-charged
    # such a row; no accumulator-produced row can carry the shape.
    usd, _ = price_tokens(provider, model,
                          prompt_tokens=prompt, completion_tokens=completion,
                          cache_hit_tokens=hit)
    if hit > prompt:
        # #5058 review P2 (cycle 4): the SAME clamp ``price_tokens`` applies,
        # applied HERE as well — the flags below describe the price that was
        # actually taken, so a self-contradictory bucket must not report a
        # discount the arithmetic did not apply (measured: prompt 1000 / hit
        # 5000 priced at the full rate while ``cache_discount_applied`` read
        # True). Only a foreign / pre-#5058 stored row can carry the shape.
        hit = 0
    if usd is None:  # pragma: no cover — ``entry`` above already proved a row
        # #5058: item assignment rather than ``row.update(...)`` — the
        # `surface-guard` ratchet counts untyped `.update(` receivers and this
        # branch would have been the ONE new one (11912 → 11913 against the
        # merge-base baseline), i.e. a required check red for a line that is
        # `pragma: no cover` and can never run.
        row["priced"] = False
        row["reason"] = "unknown_model"
        return row
    cache_rate = entry.get("cache_read_per_1m")
    if hit and cache_rate is not None:
        row["cache_discount_applied"] = True
    elif hit:
        # provider reported cache hits but no verified discount rate →
        # full-priced AND disclosed (never silently either way).
        row["cache_discount_unpriced"] = True
    row["usd"] = usd
    return row
