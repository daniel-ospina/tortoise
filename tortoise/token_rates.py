"""Per-provider USD token rates — the rate book the product prices with.

WHY THIS MODULE EXISTS (#5058).  Every billable extraction call reported
``cost_usd: 0.0``.  The entry point was not the arithmetic: the extractor
captured the provider's token counts correctly and read the provider's own
charge (``usage.cost``) — but the bundled DeepSeek-direct route **never
reports a charge**, so ``last_cost_usd`` was ``None`` for all 47 of the
T1–T5 noise validation's calls, the accumulator had nothing to add, and the
row (and the durable capture ledger, and therefore the cohort spend ceiling)
read a hard zero.  The tokens were kept "so the row stays repricable at
report time", but nothing repriced them at the seam where spend is recorded.

So the product needs a rate book of its own.  This module is it, and it is
the ONE copy: ``tools/longmem_eval/costing.py`` (the report-time repricer,
which fed ``tools/capture_cost_report.py`` and the ``cost_per_session``
threshold producer) imports the map from here rather than carrying a second
copy, so the number stamped on a stored row and the number the report
recomputes can never be two different prices for the same call.

⛔ NEVER INVENT A PRICE.  Every entry carries ``source`` (the exact
page/table), ``verified_on`` (the ISO date it was checked) and ``estimated``
(True = single-source or cross-check-conflicting).  An entry that cannot be
found is **unpriced**, and unpriced is a DECLARED UNKNOWN — never a ``$0``
(see ``price_tokens``).

PRICING MAP (USD per 1M tokens; verified 2026-09, newest rows 2026-12-29):

  openrouter / deepseek/deepseek-flash          in 0.14  out 0.28  cache 0.028
      ALIAS of the v4-flash row — the id the #8486 pilot's reader served.
  deepseek-direct / deepseek-flash              in 0.14  out 0.28  cache 0.0028
  openrouter / deepseek/deepseek-v4-flash       in 0.14  out 0.28  cache 0.028
      openrouter.ai provider table; cross-checked against
      api-docs.deepseek.com/quick_start/pricing and deepseek.ai/pricing.
      NOTE: OpenRouter's header shows the DigitalOcean listing
      ($0.0679/$0.168) and balanced routing may land on any provider
      ($0.0679–$0.20 in / $0.168–$0.50 out) — we cost the STANDARD LIST.
  deepseek-direct / deepseek-v4-flash           in 0.14  out 0.28  cache 0.0028
  openrouter / deepseek/deepseek-v4-pro         in 0.435 out 0.87  (ESTIMATED)
  deepseek-direct / deepseek-v4-pro             in 0.87  out 1.74  (ESTIMATED)
  openai / gpt-4o-2024-08-06                    in 2.50  out 10.00
  openrouter / gpt-4o-2024-08-06                in 2.625 out 10.50 (ESTIMATED: OpenAI list + ~5% platform fee)
  venice / deepseek-v4-flash                    in 0.138 out 0.275 (ESTIMATED)
  venice / qwen-4-35b-a3b                       in 0.04  out 0.30
  perplexity / pplx-decider-flash-v1.3          in 0.01  out 0.00
  fireworks / deepseek-v4p1-flash               in 0.30  out 1.20  cache 0.006
  fireworks / deepseek-v4p1-flash-1017          in 0.30  out 1.20  cache 0.006
  fireworks / deepseek-v4p1-flash-1214          in 0.15  out 0.60  cache 0.003
  together / DeepSeek-V4.1-Flash                in 0.30  out 1.20  cache 0.006
  together / DeepSeek-V4.1-Flash-1017           in 0.30  out 1.20  cache 0.006
  together / DeepSeek-V4.1-Flash-1214           in 0.24  out 0.96  cache 0.0048

(The block above summarises; ``PRICING_MAP`` is the authority — if the two ever
disagree, the map is what prices and this header is the defect.)

⛔ KNOWN DISAGREEMENT WITH THE VENDOR PAGE — FLAGGED, NOT RESOLVED (#14348).
The DeepSeek-direct rows above are the rates ``#14295`` published and
``#14275`` priced the extractor with.  ``#14348`` measured the vendor's
published ``deepseek-flash`` page as **$0.15/$0.30 input (off-peak/peak),
$0.60/$1.20 output, $0.003/$0.006 cache** — i.e. this map is **2.1× under on
input and 4.3× under on output at peak**.  Which table is authoritative is an
OPEN decision (#14275 / #14348): it is a rate-set decision, not an accounting
one, and this module does **not** pick silently.  Consequences, stated:

* a stored cost is stamped with ``RATE_TABLE`` + ``RATE_TABLE_VERSION``
  (``extractor_v2`` writes both onto the row), so a reader can tell which
  price book produced the number and reprice it when the decision lands;
* the raw token counts are stored BESIDE the cost and are never mutated, so
  the repricing is a recomputation, not a re-derivation from a shaped value;
* when the rate set changes, bump ``PRICING_MAP_VERSION`` and the
  ``tools/longmem_eval/costing.py`` snapshot rolls with it.

Provider normalization: the model_adapters class names map onto the same API
family they serve — ``deepseek-direct`` and ``deepseek`` both fold onto the
DeepSeek table.  Lookup: exact ``(provider, model)`` → bare model (the last
``/`` segment) → unpriced (``None``).  ``deepseek/deepseek-v4-flash`` and
``deepseek-v4-flash`` therefore each resolve on their own row.

This module is deliberately dependency-free (stdlib only) so both the
product path and the report-time tools can import it without pulling a
service in.
"""
from __future__ import annotations

import math

#: The name stamped onto every cost this table produces, so a stored number
#: names its own price book instead of implying it is a provider invoice.
RATE_TABLE = "tortoise.token_rates.PRICING_MAP"

#: Bump ONLY when the map below changes.  A stored cost carries this value,
#: so a correction is auditable and a repricing is unambiguous.
#:
#: History: bumped 2026-09-04 (openrouter gpt-4o row, round-2 review);
#: 2026-10-25 (``deepseek-flash`` alias, #8486 F1 — the id a measured pilot
#: served had no row, so the meter priced that lane at $0.0); 2026-12-28
#: (``fireworks`` + ``together`` Western zero-retention lanes, #14348 — no
#: row existed so 100% of those calls were unpriced); 2026-12-29
#: (``perplexity/pplx-decider-flash-v1.3`` and ``venice/qwen-4-35b-a3b``,
#: #16175); unchanged when the map moved here (#5058) — the VALUES did not
#: move, so the version did not move, and a row priced before the move
#: stays comparable.
RATE_TABLE_VERSION = "2026-12-29"


def _eval_rate(prompt: float, completion: float, cache: float | None, source: str,
               note: str = "") -> dict:
    return {"prompt_per_1m": prompt, "completion_per_1m": completion,
            "cache_read_per_1m": cache, "source": source,
            "verified_on": "2026-12-29", "estimated": False, "note": note}


PRICING_MAP: dict[str, dict[str, dict]] = {
    "deepseek-direct-peak": {
        "deepseek-flash": _eval_rate(
            0.30, 1.20, 0.006, "https://api-docs.deepseek.com/quick_start/pricing",
            "V4.1 Flash peak scenario only. Off-peak charges differ."),
    },
    "model-studio": {
        "qwen4-35b-a3b": _eval_rate(
            0.06, 0.36, 0.003,
            "https://www.alibabacloud.com/help/en/model-studio/qwen4-35b-a3b", "Singapore"),
        "qwen3-32b": _eval_rate(
            0.16, 0.64, None,
            "https://docs.modelstudio.console.alibabacloud.com/zh/model-studio/qwen3-32b",
            "Singapore, non-thinking"),
    },
    "deepinfra": {
        "Qwen/Qwen4-35B-A3B": _eval_rate(
            0.06, 0.36, 0.003, "https://deepinfra.com/Qwen/Qwen4-35B-A3B"),
    },
    "typesafe-eval": {
        "jev-latest": _eval_rate(
            0.042, 0.0, None, "https://typesafe.ai/pricing",
            "Standard global list scenario, excluding regional and temporary discounts."),
    },
    "perplexity": {
        "pplx-decider-flash-v1.3": _eval_rate(
            0.01, 0.0, None, "https://docs.perplexity.ai/docs/getting-started/pricing",
            "Decisions without web grounding"),
    },
    "openrouter": {
        "qwen/qwen4-35b-a3b": _eval_rate(
            0.06, 0.36, 0.003, "https://openrouter.ai/qwen/qwen4-35b-a3b/",
            "DeepInfra standard route. Prefer the reported charge."),
        "qwen/qwen3-32b": _eval_rate(
            0.08, 0.28, None, "https://openrouter.ai/qwen/qwen3-32b/",
            "DeepInfra standard route. Prefer the reported charge."),
        "deepseek/deepseek-v4-flash": {
            "prompt_per_1m": 0.14, "completion_per_1m": 0.28,
            "cache_read_per_1m": 0.028,
            "source": ("openrouter.ai/deepseek/deepseek-v4-flash "
                       "(provider table)"),
            "verified_on": "2026-09-03", "estimated": False,
            "note": ("standard list $0.14/$0.28 (DeepSeek-majority); "
                     "balanced routing may land $0.0679–$0.20 in / "
                     "$0.168–$0.50 out (provider discounts)")},
        "deepseek/deepseek-v4-pro": {
            "prompt_per_1m": 0.435, "completion_per_1m": 0.87,
            "cache_read_per_1m": None,
            "source": "openrouter.ai/deepseek/deepseek-v4-pro/pricing",
            "verified_on": "2026-09-03", "estimated": True,
            "note": ("effective-pricing listing; cross-check conflicted "
                     "(0.87/1.74 and 1.115/3.346 listings exist)")},
        "deepseek/deepseek-chat": {
            "prompt_per_1m": 0.14, "completion_per_1m": 0.28,
            "cache_read_per_1m": 0.028,
            "source": ("openrouter.ai/deepseek/deepseek-v4-flash provider "
                       "table (deepseek-chat is the v4-flash alias)"),
            "verified_on": "2026-09-03", "estimated": True,
            "note": "alias resolution — verify at next map update"},
        "deepseek/deepseek-flash": {
            "prompt_per_1m": 0.14, "completion_per_1m": 0.28,
            "cache_read_per_1m": 0.028,
            "source": ("openrouter lane of the v4-flash id: deepseek-flash is "
                       "the retired id DeepSeek still accepts and bills at "
                       "the Flash price — measured #8486 pilot 2026-10-25"),
            "verified_on": "2026-10-25", "estimated": True,
            "note": ("ALIAS, not a vendor-published row: the rate is the "
                     "v4-flash table applied to the measured pilot "
                     "(437,253 prompt / 60,928 cache-hit / 2,330 "
                     "completion = $0.0535085, the Flash card to the cent)")},
        "gpt-4o-2024-08-06": {
            "prompt_per_1m": 2.625, "completion_per_1m": 10.5,
            "cache_read_per_1m": None,
            "source": ("openrouter.ai/openai/gpt-4o-2024-08-06 listing = "
                       "OpenAI list ($2.50/$10) + ~5% platform fee"),
            "verified_on": "2026-09-03", "estimated": True,
            "note": ("covers the judge lane when the official spec "
                      "openai:gpt-4o-2024-08-06 is SERVED via openrouter "
                      "(a both-keys env resolves the openrouter transport; "
                      "the lane records the bare model id)")},
    },
    "deepseek": {
        "deepseek-v4-flash": {
            "prompt_per_1m": 0.14, "completion_per_1m": 0.28,
            "cache_read_per_1m": 0.0028,
            "source": ("api-docs.deepseek.com/quick_start/pricing + "
                       "deepseek.com platform"),
            "verified_on": "2026-09-03", "estimated": False,
            "note": "cache-hit in $0.0028/1M (2% of input)"},
        "deepseek-v4-pro": {
            "prompt_per_1m": 0.87, "completion_per_1m": 1.74,
            "cache_read_per_1m": None,
            "source": ("DeepSeek official page lists no v4-pro rate as of "
                       "verification; priced from the OpenRouter listing"),
            "verified_on": "2026-09-03", "estimated": True,
            "note": "not cross-confirmed on the official page"},
        "deepseek-chat": {
            "prompt_per_1m": 0.14, "completion_per_1m": 0.28,
            "cache_read_per_1m": 0.0028,
            "source": "api-docs.deepseek.com/quick_start/pricing",
            "verified_on": "2026-09-03", "estimated": False,
            "note": ""},
        "deepseek-flash": {
            "prompt_per_1m": 0.14, "completion_per_1m": 0.28,
            "cache_read_per_1m": 0.0028,
            "source": ("api-docs.deepseek.com/quick_start/pricing applied to "
                       "the retired deepseek-flash id, which the vendor still "
                       "accepts and bills at the Flash price; measured "
                       "#8486 pilot 2026-10-25 (437,253 prompt / 60,928 "
                       "cache-hit / 2,330 completion = $0.0535085)"),
            "verified_on": "2026-10-25", "estimated": True,
            "note": ("ALIAS, not a vendor-published row — the id has no row "
                     "of its own; priced at the Flash card because the "
                     "measured spend reproduces it to the cent")},
    },
    "openai": {
        "gpt-4o-2024-08-06": {
            "prompt_per_1m": 2.5, "completion_per_1m": 10.0,
            "cache_read_per_1m": None,
            "source": "developers.openai.com/api/docs/models/gpt-4o",
            "verified_on": "2026-09-03", "estimated": False,
            "note": "no verified gpt-4o cache discount"},
    },
    "venice": {
        "deepseek-v4-flash": {
            "prompt_per_1m": 0.138, "completion_per_1m": 0.275,
            "cache_read_per_1m": 0.028,
            "source": ("OpenRouter v4-flash provider table (Venice row) — "
                       "venice.ai DIRECT API not separately verified"),
            "verified_on": "2026-09-03", "estimated": True,
            "note": "VeniceModel calls venice.ai native — verify"},
        "qwen-4-35b-a3b": {
            "prompt_per_1m": 0.04, "completion_per_1m": 0.30,
            "cache_read_per_1m": None,
            "source": "venice.ai/pricing (qwen-4-35b-a3b)",
            "verified_on": "2026-12-29", "estimated": False,
            "note": "Sparse MoE 35B/3.8B active; non-thinking extraction route"},
    },
    "fireworks": {
        "deepseek-v4p1-flash": {
            "prompt_per_1m": 0.30, "completion_per_1m": 1.20,
            "cache_read_per_1m": 0.006,
            "source": "fireworks.ai/pricing (Standard serverless tier)",
            "verified_on": "2026-12-28", "estimated": False,
            "note": ("bare key matches the full wire slug "
                     "accounts/fireworks/models/deepseek-v4p1-flash and "
                     "the bare name via bare_model()")},
        "deepseek-v4p1-flash-1017": {
            "prompt_per_1m": 0.30, "completion_per_1m": 1.20,
            "cache_read_per_1m": 0.006,
            "source": "fireworks.ai/pricing (Standard serverless tier)",
            "verified_on": "2026-12-28", "estimated": False,
            "note": ("bare key matches the full wire slug "
                     "accounts/fireworks/models/deepseek-v4p1-flash-1017 "
                     "and the bare name via bare_model()")},
        "deepseek-v4p1-flash-1214": {
            "prompt_per_1m": 0.15, "completion_per_1m": 0.60,
            "cache_read_per_1m": 0.003,
            "source": "fireworks.ai/pricing (Standard serverless tier)",
            "verified_on": "2026-12-28", "estimated": False,
            "note": ("bare key matches the full wire slug "
                     "accounts/fireworks/models/deepseek-v4p1-flash-1214 "
                     "and the bare name via bare_model()")},
    },
    "together": {
        "DeepSeek-V4.1-Flash": {
            "prompt_per_1m": 0.30, "completion_per_1m": 1.20,
            "cache_read_per_1m": 0.006,
            "source": "together.ai/pricing (Standard serverless tier)",
            "verified_on": "2026-12-28", "estimated": False,
            "note": ("bare key matches the full wire slug "
                     "deepseek-ai/DeepSeek-V4.1-Flash and the bare name "
                     "via bare_model()")},
        "DeepSeek-V4.1-Flash-1017": {
            "prompt_per_1m": 0.30, "completion_per_1m": 1.20,
            "cache_read_per_1m": 0.006,
            "source": "together.ai/pricing (Standard serverless tier)",
            "verified_on": "2026-12-28", "estimated": False,
            "note": ("bare key matches the full wire slug "
                     "deepseek-ai/DeepSeek-V4.1-Flash-1017 and the bare "
                     "name via bare_model()")},
        "DeepSeek-V4.1-Flash-1214": {
            "prompt_per_1m": 0.24, "completion_per_1m": 0.96,
            "cache_read_per_1m": 0.0048,
            "source": "together.ai/pricing (Standard serverless tier)",
            "verified_on": "2026-12-28", "estimated": False,
            "note": ("bare key matches the full wire slug "
                     "deepseek-ai/DeepSeek-V4.1-Flash-1214 and the bare "
                     "name via bare_model()")},
    },
}

#: Provider-name normalization — the model_adapters class names and the
#: ``_PROVIDERS`` resolution names that denote the SAME API family fold onto
#: one table.
_PROVIDER_NORMALIZATION = {
    "deepseek-direct": "deepseek",
    "deepseek": "deepseek",
}

#: The cache-split key names the accumulator writes and this module prices on.
CACHE_KEY = "prompt_cache_hit_tokens"
MISS_KEY = "prompt_cache_miss_tokens"


def normalize_provider(provider: str | None) -> str:
    return _PROVIDER_NORMALIZATION.get(provider or "", provider or "unknown")


def bare_model(model: str) -> str:
    return model.rsplit("/", 1)[-1] if "/" in model else model


def lookup_rate(provider: str | None, model: str) -> dict | None:
    """Exact ``(provider, model)`` → bare-model → ``None`` (unpriced)."""
    prov = normalize_provider(provider)
    table = PRICING_MAP.get(prov)
    if not table:
        return None
    entry = table.get(model)
    if entry is None:
        bare = bare_model(model)
        if bare != model:
            entry = table.get(bare)
    return entry


def price_tokens(provider: str | None, model: str, *,
                 prompt_tokens, completion_tokens,
                 cache_hit_tokens=None) -> tuple[float | None, dict | None]:
    """Price ONE call's REPORTED token counts at the committed rate table.

    Returns ``(usd, entry)``:

    * ``(amount, entry)`` — the call is priced.  ``amount`` is
      ``(miss × prompt_rate + hit × cache_rate + completion × out_rate) / 1e6``
      rounded to 6dp, exactly the arithmetic the report-time repricer
      (``tools/longmem_eval/costing.py::price_usage_envelope``) applies — same
      formula, same table. It is a PER-CALL figure: summed across calls, the
      accumulator's per-call rounding bounds how far a row can drift from one
      rounding of the aggregated tokens (N × 5e-7), and the raw tokens stay on
      the row for an exact recomputation;
    * ``(None, None)`` — **declared unknown**: the route/model has no row.
      ⛔ Never ``0.0``. A zero is what a genuinely free call costs (no
      billable tokens); an unpriced call is a price we do not have, and the
      two must never render the same. The caller discloses it
      (``calls_without_cost``) and leaves the token counts on the row so it
      can be repriced the moment a row exists.

    Rules that are NOT this function's latitude:

    * ``prompt_tokens`` INCLUDES the cached portion (the OpenAI-compatible
      convention), so the billable input is ``miss × prompt_rate + hit ×
      cache_rate``. Without a verified cache rate the input is full-priced —
      the caller flags ``cache_discount_unpriced`` (a disclosure, never a
      silent choice in either direction, and never a guessed discount).
    * A negative or non-numeric count is not a count: it contributes nothing
      (``0``) rather than sign-flipping a total. The accumulator rejects such
      a value upstream (#5854) and discloses it separately.
    * ``entry["estimated"]`` rides out on the returned entry so the caller can
      label an approximated rate as approximated.
    """
    entry = lookup_rate(provider, model)
    if entry is None:
        return None, None

    def _tok(value):
        # Bounded, poison-tolerant read — the SAME rule the report-time
        # reader applies (``costing._price_lane._tok``), so a tampered or
        # foreign value degrades the lane rather than the assembly, and a
        # negative never sign-flips a total.
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return 0
        if not math.isfinite(value) or value < 0 or abs(value) > 1e300:
            return 0
        return value

    prompt = _tok(prompt_tokens)
    completion = _tok(completion_tokens)
    hit = _tok(cache_hit_tokens)
    if hit > prompt:
        # A provider reporting more cache hits than prompt tokens contradicts
        # itself; keep the split consistent with the count it divides.
        hit = 0
    cache_rate = entry.get("cache_read_per_1m")
    if hit and cache_rate is not None:
        miss = max(0, prompt - hit)
        input_cost = miss * float(entry["prompt_per_1m"]) \
            + hit * float(cache_rate)
    else:
        input_cost = prompt * float(entry["prompt_per_1m"])
    usd = round(
        (input_cost + completion * float(entry["completion_per_1m"])) / 1e6, 6)
    return usd, entry
