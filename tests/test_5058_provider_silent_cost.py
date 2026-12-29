"""#5058 — a billable extraction call carries a REAL cost, and an unpriced call
is DECLARED unknown instead of reported as $0.00.

The defect these tests pin, measured twice:

* the eval-receipt report (this issue, 2026-09-24): ``cost_usd: 0.0`` on a run
  that made live LLM calls;
* the T1–T5 noise validation (``docs/evidence/14691-noise-validation/
  REPORT.md``, merged #14812): ``358,380`` tokens over ``47`` provider calls,
  ``cost_usd: 0.0`` on all 47, ``calls_without_cost: 47``.

The entry point was ``extractor_v2._accumulate_call_cost``: the bundled
DeepSeek-direct route publishes no ``usage.cost``
(``model_adapters.DeepSeekDirectModel.complete`` sets ``last_cost_usd = None``),
so the accumulator had nothing to add on every billable call, and the tokens it
kept "for report time" were never repriced at the seam where spend is RECORDED
— the row, ``metering.record_capture_usage`` and the cohort spend ceiling that
reads it all saw $0.00.

Both halves are asserted here, on the real functions (no mocks of the seam):

1. a provider-silent, KNOWN route ⇒ a non-zero cost from the committed rate
   table, stamped with the table + version (REDS pre-fix: ``0.0``);
2. an UNKNOWN route/model ⇒ ``cost_usd is None`` + ``cost_source: "unknown"``
   + ``calls_without_cost > 0`` (REDS pre-fix: ``0.0``, indistinguishable from
   a genuinely free call).
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_REPO_ROOT))

from tools.longmem_eval import costing  # noqa: E402
from tortoise import extractor_v2 as v2  # noqa: E402
from tortoise import token_rates  # noqa: E402
from tortoise.model_adapters import (  # noqa: E402
    _FIREWORKS_FLASH_MODEL,
    _TOGETHER_FLASH_MODEL,
)

_NOISE_RECEIPT = (_REPO_ROOT / "docs" / "evidence" / "14691-noise-validation"
                  / "out" / "ingest-receipt.json")

#: The production route + model whose charge is missing on the wire.
_DIRECT = ("deepseek-direct", "deepseek-v4-flash")


class _DirectShapedModel:
    """Sets exactly the attributes the production DeepSeek-direct adapter sets,
    including ``last_cost_usd = None`` (the route reports no ``usage.cost``)."""

    provider, id = _DIRECT[0], _DIRECT[1]
    last_finish_reason = "stop"

    def __init__(self, model_id: str | None = None,
                 prompt: int = 24599, completion: int = 2892,
                 cache_hit: int = 16256):
        if model_id:
            self.id = model_id
        self.model = self.id
        self.prompt, self.completion, self.cache_hit = (
            prompt, completion, cache_hit)
        self.calls: list[str] = []

    def complete(self, *, system: str, user: str, max_tokens=None):
        self.last_prompt_tokens = self.prompt
        self.last_completion_tokens = self.completion
        self.last_cache_hit_tokens = self.cache_hit
        self.last_cost_usd = None           # ← the route reports no charge
        self.calls.append(system[:40])
        if "STORY SUMMARIZER" in system:
            return "Harbour Lane Provisions agreed a cold-chain rollout."
        return ('{"entities": [], "events": [], "operators": [], "points": '
                '[{"content": "the plan is durable", '
                '"pointKind": "statement"}]}')


def _conv() -> list[dict]:
    return [{"role": "user", "content": "we have 18 of 40 accounts"},
            {"role": "assistant", "content": "the plan is durable"}]


def _rollup(*calls) -> dict:
    """Feed calls through the real accumulator + roll-up and return ``llm``."""
    stats: dict = {}
    for kwargs in calls:
        v2._accumulate_call_cost(stats, **kwargs)
    llm: dict = {"calls": 0, "retries": 0, "truncated": 0,
                 "deadline_aborts": 0}
    v2._rollup_llm(llm, stats, "s1")
    return llm


# ── 1. billable ⇒ non-zero, from the named table ──────────────────────────

def test_provider_silent_known_route_is_priced_from_the_table():
    """REDs pre-fix: the roll-up reported ``cost_usd == 0.0`` for a call that
    spent 24,599 prompt + 2,892 completion tokens on a paid route."""
    llm = _rollup(dict(prompt_tokens=24599, completion_tokens=2892,
                       cost_usd=None, provider=_DIRECT[0], model=_DIRECT[1],
                       cache_hit_tokens=16256))

    assert llm["cost_usd"] > 0.0
    assert llm["calls_without_cost"] == 0
    assert llm["calls_priced_from_table"] == 1
    assert llm["cost_source"] == "table"
    assert llm["cost_complete"] is True
    assert llm["rate_table"] == token_rates.RATE_TABLE
    assert llm["rate_table_version"] == token_rates.RATE_TABLE_VERSION

    # the price is the TABLE's arithmetic on the reported tokens — computed
    # here from the committed entry, so a rate change that is not in the table
    # cannot pass this test.
    entry = token_rates.lookup_rate(_DIRECT[0], _DIRECT[1])
    assert entry is not None
    miss = 24599 - 16256
    expected = round((miss * entry["prompt_per_1m"]
                      + 16256 * entry["cache_read_per_1m"]
                      + 2892 * entry["completion_per_1m"]) / 1e6, 6)
    assert llm["cost_usd"] == pytest.approx(expected, abs=1e-9)
    assert expected > 0.0

    # the per-route bucket carries the same money and the same provenance
    lane = llm["by_stage"]["s1"][_DIRECT[0]][_DIRECT[1]]
    assert lane["cost_usd"] > 0.0
    assert lane["calls_priced_from_table"] == 1

    # ONE formula, ONE table: the report-time repricer recomputes the same
    # number for the same envelope.
    repriced, priced, _ = costing.price_usage_envelope(
        {"by_stage": llm["by_stage"]})
    assert priced is True
    assert repriced == pytest.approx(llm["cost_usd"], abs=1e-9)


def test_provider_charge_wins_over_the_table():
    """An invoice is an invoice: when the route REPORTS a charge, the table
    never overrides it (and the money is attributed to the provider)."""
    llm = _rollup(dict(prompt_tokens=1000, completion_tokens=100,
                       cost_usd=0.0042, provider=_DIRECT[0],
                       model=_DIRECT[1], cache_hit_tokens=0))
    assert llm["cost_usd"] == pytest.approx(0.0042, abs=1e-9)
    assert llm["cost_source"] == "provider"
    assert llm["calls_priced_from_table"] == 0
    assert llm["calls_without_cost"] == 0


def test_mixed_provider_and_table_pricing_is_declared():
    llm = _rollup(
        dict(prompt_tokens=1000, completion_tokens=100, cost_usd=0.0042,
             provider=_DIRECT[0], model=_DIRECT[1], cache_hit_tokens=0),
        dict(prompt_tokens=24599, completion_tokens=2892, cost_usd=None,
             provider=_DIRECT[0], model=_DIRECT[1], cache_hit_tokens=16256))
    assert llm["cost_source"] == "mixed"
    assert llm["calls_priced_from_table"] == 1
    assert llm["calls_metered"] == 2
    assert llm["cost_complete"] is True
    assert llm["cost_usd"] > 0.0042


# ── 2. unknown ⇒ DECLARED, never 0.0 ──────────────────────────────────────

def test_unknown_model_declares_unknown_and_never_zero():
    """REDs pre-fix: ``cost_usd == 0.0`` — a value that is identical to the
    cost of a genuinely free call, so no reader could tell \"this route is
    unpriced\" from \"this run cost nothing\"."""
    llm = _rollup(dict(prompt_tokens=24599, completion_tokens=2892,
                       cost_usd=None, provider="some-route",
                       model="some-unlisted-model", cache_hit_tokens=0))

    assert llm["cost_usd"] is None          # UNKNOWN, not $0.00
    assert llm["cost_source"] == "unknown"
    assert llm["cost_complete"] is False
    assert llm["calls_without_cost"] == 1
    assert llm["calls_priced_from_table"] == 0
    # the measurement is still there to reprice the moment a rate row exists
    assert llm["prompt_tokens"] == 24599
    assert llm["completion_tokens"] == 2892


def test_a_call_with_no_measurement_is_never_priced():
    """No usage block at all ⇒ unpriced (declared), not a table price of a
    call we could not see and not a $0.00."""
    llm = _rollup(dict(prompt_tokens=None, completion_tokens=None,
                       cost_usd=None, provider=_DIRECT[0],
                       model=_DIRECT[1], cache_hit_tokens=None))
    assert llm["cost_usd"] is None
    assert llm["cost_source"] == "unknown"
    assert llm["calls_without_usage"] == 1
    assert llm["calls_without_cost"] == 1


def test_a_billed_attempt_with_no_meterable_response_is_unknown():
    """A generation can be BILLED and produce no meterable response — a
    deadline kill is the documented case, and ``run_s1`` bumps ``attempts``
    before it can raise, so a stage can hold attempts with no accumulator entry.

    REDs on the pre-review version of this fix: it derived completeness from
    METERED calls only, so 2 attempts with 0 metered calls stamped
    ``cost_source: "none"`` / ``cost_complete: True`` / ``$0.00`` — the #5058
    ambiguity on a new field (``deadline_aborts`` documents that class as
    billed upstream)."""
    llm: dict = {"calls": 0, "retries": 0, "truncated": 0,
                 "deadline_aborts": 0}
    llm["deadline_aborts"] = 2
    v2._rollup_llm(llm, {"attempts": 2, "deadline_aborts": 2}, "s1")
    llm["calls"] = 2                      # what _rollup_llm does from attempts
    v2._rollup_llm(llm, {"attempts": 0}, "s2")

    assert llm["calls"] == 2
    assert llm["calls_metered"] == 0
    assert llm["cost_source"] == "unknown"
    assert llm["cost_complete"] is False
    assert llm["cost_usd"] is None        # not $0.00 over a billed run


def test_the_f2_row_declares_an_unknown_price():
    """#3824 F2: calls were made and no roll-up survived them. The emitted row
    must not read as "nothing spent, and we know it"."""
    from tortoise import hosted_api as ha

    props = ha._capture_cost_props("sess-f2", {"stats": {"unattributed": 2}})
    assert props is not None
    assert props["unattributed"] == 2
    assert props["cost_complete"] is False
    assert props["cost_source"] == "unknown"
    # the F2 shape keeps its zeroed measured fields; the declaration is what
    # makes the zero readable as an absence
    assert props["cost_usd"] == 0.0


def test_a_capture_with_no_calls_is_free_not_unknown():
    """The other side of the same coin: nothing was sent, so nothing was
    spent — ``0.0`` with ``cost_source: none`` is the HONEST zero."""
    llm = _rollup()
    assert llm["cost_usd"] == 0.0
    assert llm["cost_source"] == "none"
    assert llm["cost_complete"] is True


# ── 3. the emits and the ledger read the real number ──────────────────────

def test_the_emitted_row_and_the_ledger_carry_the_priced_cost():
    """The spend ceiling reads ``metering.record_capture_usage(cost_usd=…)``,
    filled from ``_capture_cost_props``. Pre-fix that value was ``0.0`` on every
    capture, so ``spent >= cap`` could never fire from extractions."""
    from tortoise import hosted_api as ha

    out = v2.extract_session_v2(_DirectShapedModel(), _conv())
    props = ha._capture_cost_props("sess-5058", {"stats": out["stats"]})
    assert props is not None
    assert props["calls_without_cost"] == 0
    assert props["cost_source"] == "table"
    assert props["cost_complete"] is True
    assert props["cost_usd"] > 0.0
    assert props["rate_table"] == token_rates.RATE_TABLE
    assert props["rate_table_version"] == token_rates.RATE_TABLE_VERSION
    # the ledger's own argument (`_emit_capture_ledger` reads exactly this)
    assert float(props.get("cost_usd") or 0.0) > 0.0


def test_the_emitted_row_declares_an_unknown_price_as_null():
    from tortoise import hosted_api as ha

    out = v2.extract_session_v2(
        _DirectShapedModel(model_id="some-unlisted-model"), _conv())
    props = ha._capture_cost_props("sess-5058-unknown", {"stats": out["stats"]})
    assert props is not None
    assert props["cost_usd"] is None
    assert props["cost_source"] == "unknown"
    assert props["cost_complete"] is False
    # the report refuses to read it as a fully priced session (the reader's
    # existing disclosure for an unpriceable-but-metered capture)
    dist = costing.cost_per_session_distribution([{"properties": props}])
    assert dist["unpriced_sessions"] == 1
    assert dist["fully_priced"] is False


# ── 4. the recorded 47-call run, re-priced ────────────────────────────────

def test_the_recorded_noise_run_is_priced_by_the_product():
    """The T1–T5 receipt's REAL 47 calls, at their REAL token counts.

    Pre-fix the receipt (and anything reading the product's ``cost_usd``) said
    $0.00 for all 47. Here the recorded envelopes are priced through the same
    table the product now uses, and every call must carry a charge.
    """
    assert _NOISE_RECEIPT.exists(), "the #14812 receipt is the evidence base"
    receipt = json.loads(_NOISE_RECEIPT.read_text(encoding="utf-8"))

    lanes: dict[str, dict] = {}
    calls = without = 0
    recorded_cost = 0.0
    for p in receipt.get("passes") or []:
        for doc in p.get("documents") or []:
            llm = (((doc.get("result") or {}).get("stats") or {}).get("llm")
                   or {})
            if not llm:
                continue
            calls += int(llm.get("calls") or 0)
            without += int(llm.get("calls_without_cost") or 0)
            recorded_cost += float(llm.get("cost_usd") or 0.0)
            for stage, providers in (llm.get("by_stage") or {}).items():
                for provider, models in providers.items():
                    for model, bucket in models.items():
                        lane = lanes.setdefault(
                            stage, {}).setdefault(
                                provider, {}).setdefault(model, {
                                    "calls": 0, "prompt_tokens": 0,
                                    "completion_tokens": 0,
                                    "prompt_cache_hit_tokens": 0,
                                    "prompt_cache_miss_tokens": 0,
                                    "cost_usd": 0.0,
                                    "calls_without_cost": 0,
                                    "calls_without_usage": 0,
                                    "usage_present": True})
                        for key in ("calls", "prompt_tokens",
                                    "completion_tokens",
                                    "prompt_cache_hit_tokens",
                                    "prompt_cache_miss_tokens",
                                    "calls_without_cost",
                                    "calls_without_usage"):
                            lane[key] += int(bucket.get(key) or 0)

    # the premise: this really is the zero-floor run
    assert calls == 47
    assert without == calls
    assert recorded_cost == 0.0

    total, priced, breakdown = costing.price_usage_envelope(
        {"by_stage": lanes})
    assert priced is True
    assert breakdown["unpriced"] == []
    assert total > 0.0

    # …and the PRODUCT's own per-call pricer agrees, lane by lane. It is the
    # same formula over the same table, so any difference is the per-call 6dp
    # rounding the accumulator applies (bounded by N × 5e-7, not a rate
    # disagreement) — asserted here rather than assumed.
    product_total = 0.0
    for stage, providers in lanes.items():
        for provider, models in providers.items():
            for model, bucket in models.items():
                usd, entry = token_rates.price_tokens(
                    provider, model, prompt_tokens=bucket["prompt_tokens"],
                    completion_tokens=bucket["completion_tokens"],
                    cache_hit_tokens=bucket["prompt_cache_hit_tokens"])
                assert entry is not None, (stage, provider, model)
                assert usd is not None and usd > 0.0
                product_total = round(product_total + usd, 6)
    assert product_total == pytest.approx(total, abs=1e-6)


# ── 5. the stored total vs the report's recomputation ─────────────────────

def test_a_multi_call_row_stays_within_the_rounding_bound_of_the_repricer():
    """The stored total is the sum of PER-CALL 6dp charges; the report rounds
    the AGGREGATE once. Same formula, same table — so the only permitted
    difference is the rounding, bounded by N × 5e-7. This drives real calls
    through the accumulator (not two computations of the same aggregate, which
    would be a tautology) and pins the bound, so a rate/formula divergence
    cannot hide inside a loose tolerance.
    """
    calls = [dict(prompt_tokens=101, completion_tokens=13, cost_usd=None,
                  provider=_DIRECT[0], model=_DIRECT[1],
                  cache_hit_tokens=0) for _ in range(47)]
    llm = _rollup(*calls)
    repriced, priced, _ = costing.price_usage_envelope(
        {"by_stage": llm["by_stage"]})
    assert priced is True
    assert llm["cost_usd"] > 0.0
    assert abs(llm["cost_usd"] - repriced) <= len(calls) * 5e-7


def test_a_contradictory_cache_split_is_full_priced_not_over_charged():
    """``hit > prompt`` cannot be true; the pricer treats it as no cache hit
    (the accumulator's own clamp), so the input is full-priced exactly once."""
    usd, entry = token_rates.price_tokens(
        _DIRECT[0], _DIRECT[1], prompt_tokens=1000, completion_tokens=0,
        cache_hit_tokens=5000)
    assert entry is not None
    assert usd == pytest.approx(round(1000 * entry["prompt_per_1m"] / 1e6, 6),
                                abs=1e-9)


# ── the M2 capture lane: a second door into the accumulator ────────────────

def test_the_m2_sink_forwards_the_cache_split():
    """#5058 review P1: `#14277`'s producer fix reached `model_adapters`, not the
    M2 session sink (`sdk._session_llm_usage_sink`), which is the lane the
    CAPTURE path uses. It did not forward ``prompt_cache_hit_tokens``, so every
    cached input token was priced at the MISS rate while the row still read
    ``cost_source: "table"`` / ``cost_complete: true``.

    Measured on the production usage block (24,599 prompt / 16,256 cache-hit /
    2,892 completion): all-miss **0.004254** against the correct **0.002023** —
    2.1x over, and up to 50x on the input component at this map's rates.

    The assertion is against the TABLE's own cache-aware arithmetic, so it reds
    on the unfixed sink and cannot be satisfied by a looser tolerance.
    """
    from tortoise import sdk

    stats: dict = {}
    sink = sdk._session_llm_usage_sink(stats)
    sink(provider=_DIRECT[0], model_id=_DIRECT[1],
         usage={"prompt_tokens": 24599, "completion_tokens": 2892,
                "prompt_cache_hit_tokens": 16256, "prompt_cache_miss_tokens": 8343},
         usage_present=True)

    llm: dict = {"calls": 0, "retries": 0, "truncated": 0, "deadline_aborts": 0}
    v2._rollup_llm(llm, stats, "s1")

    entry = token_rates.lookup_rate(_DIRECT[0], _DIRECT[1])
    assert entry is not None
    cache_aware = round((8343 * entry["prompt_per_1m"]
                         + 16256 * entry["cache_read_per_1m"]
                         + 2892 * entry["completion_per_1m"]) / 1e6, 6)
    all_miss = round((24599 * entry["prompt_per_1m"]
                      + 2892 * entry["completion_per_1m"]) / 1e6, 6)

    assert llm["cost_usd"] == cache_aware
    assert llm["cost_usd"] != all_miss, "the cache split was not forwarded"
    assert llm["cost_source"] == "table"
    assert llm["calls_without_cost"] == 0
    # the sink also counts the attempt it accumulated, so a single call is
    # complete rather than a permanent FLOOR
    assert llm["cost_complete"] is True


# ── regressions the fixes for the fixes could reintroduce ─────────────────

def test_a_rejected_token_count_is_not_priced_from_the_surviving_field():
    """#5058 review P2: a call whose prompt count was REJECTED (#5854: a
    fraction) but whose completion count survived must NOT be priced from the
    surviving field — half a measurement rendered as a complete-looking total
    is this issue's ambiguity on a NON-zero number.

    Reds if `and not tokens_rejected` is dropped from the table-price guard:
    then the call is priced, `calls_without_cost` stays 0 and `cost_complete`
    reads True over tokens we know we could not read.
    """
    llm = _rollup(dict(prompt_tokens=100.5, completion_tokens=50, cost_usd=None,
                       provider=_DIRECT[0], model=_DIRECT[1],
                       cache_hit_tokens=0))

    assert llm["calls_without_tokens"] == 1     # the rejection is disclosed
    assert llm["calls_without_cost"] == 1       # and the call is DECLARED unpriced
    assert llm["calls_priced_from_table"] == 0
    assert llm["cost_source"] == "unknown"
    assert llm["cost_usd"] is None              # never a confident total
    assert llm["cost_complete"] is False


def test_a_retry_is_not_an_incompleteness_but_a_deadline_abort_always_is():
    """#5058 review P2 (cycle 3): the two arms are separate.

    An adapter retry (429/transport) is an attempt whose successor produced the
    billable call, so subtracting `retries` keeps a retried capture complete.
    A deadline abort was BILLED with no meterable response, so it must grade the
    row incomplete on its own — and it must NOT be absorbed by the retry
    subtraction, which is what the classify lane's parse re-prompts measure
    (attempts=2, retries=1, metered=1, deadline_aborts=1 read COMPLETE before
    the deadline term was added).
    """
    def _row(*, retries, aborts):
        stats: dict = {}
        v2._accumulate_call_cost(stats, prompt_tokens=1000, completion_tokens=100,
                                 cost_usd=None, provider=_DIRECT[0],
                                 model=_DIRECT[1], cache_hit_tokens=0)
        llm: dict = {"calls": 0, "retries": 0, "truncated": 0,
                     "deadline_aborts": 0}
        v2._rollup_llm(llm, dict(stats, attempts=2, retries=retries,
                                 deadline_aborts=aborts), "s1")
        return llm

    retried = _row(retries=1, aborts=0)
    assert retried["calls_metered"] == 1
    assert retried["cost_complete"] is True, (
        "a retried capture whose billable call WAS metered is complete")

    aborted = _row(retries=1, aborts=1)
    assert aborted["calls_metered"] == 1
    assert aborted["cost_complete"] is False, (
        "a billed-but-unmetered generation must not be absorbed by the retry "
        "subtraction")


def test_the_stage_report_does_not_credit_table_money_to_the_provider():
    """#5058 review P2 (cycle 3): `cost_by_stage` credited each lane's stored
    `cost_usd` to `provider_reported_usd`, and since the accumulator now writes
    TABLE prices there, `tools/capture_cost_report.py` printed the map's own
    arithmetic on its "reported=" stage lines while the session line correctly
    read 0.0. The lane's own counter decides, as it already did per session."""
    table_lane = {"calls": 1, "prompt_tokens": 1000, "completion_tokens": 100,
                  "cost_usd": 0.000168, "calls_priced_from_table": 1}
    out = costing.cost_by_stage([{"properties": {
        "by_stage": {"s1": {_DIRECT[0]: {_DIRECT[1]: table_lane}}}}}])
    stage = out["by_stage"]["s1"]
    assert stage["provider_reported_usd"] == 0.0, (
        "a table-priced lane is not a provider invoice")
    assert stage["map_priced_usd"] > 0.0        # the money is still reported

    # the counter-arm: a lane the provider actually charged still credits it
    provider_lane = {"calls": 1, "prompt_tokens": 1000, "completion_tokens": 100,
                     "cost_usd": 0.000168, "calls_priced_from_table": 0}
    out = costing.cost_by_stage([{"properties": {
        "by_stage": {"s1": {_DIRECT[0]: {_DIRECT[1]: provider_lane}}}}}])
    assert out["by_stage"]["s1"]["provider_reported_usd"] == 0.000168


def test_the_stage_leaf_carries_the_same_provenance_rule_as_its_bucket():
    """#5058 review P2 (cycle 4): `cost_by_stage` reports the non-additive pair
    at TWO levels — the stage bucket and the per-model leaf — and the cycle-3
    guard reached only the bucket, so one table-priced lane rendered
    `provider_reported_usd 0.0` on the stage line and `0.000168` on the leaf
    line directly under it. Reds if the leaf accumulation is ungated."""
    lane = {"calls": 1, "prompt_tokens": 1000, "completion_tokens": 100,
            "cost_usd": 0.000168, "calls_priced_from_table": 1}
    out = costing.cost_by_stage([{"properties": {
        "by_stage": {"s1": {_DIRECT[0]: {_DIRECT[1]: lane}}}}}])
    stage = out["by_stage"]["s1"]
    leaf = stage["models"][_DIRECT[0]][_DIRECT[1]]
    assert stage["provider_reported_usd"] == 0.0
    assert leaf["provider_reported_usd"] == 0.0, (
        "the leaf printed one line under the stage must not credit the map's "
        "money to the provider")
    assert leaf["map_priced_usd"] > 0.0


def test_a_contradictory_cache_split_does_not_claim_a_discount_it_did_not_take():
    """#5058 review P2 (cycle 4): `_price_lane` set `cache_discount_applied`
    from the UNCLAMPED hit while `price_tokens` clamps `hit > prompt` to zero
    and prices the whole input at the prompt rate — so the row was full-priced
    and the disclosure said a discount was applied. Only a foreign /
    pre-#5058 stored row can carry the shape."""
    entry = token_rates.lookup_rate(_DIRECT[0], _DIRECT[1])
    assert entry is not None
    row = costing._price_lane(
        "s1", _DIRECT[0], _DIRECT[1],
        {"calls": 1, "prompt_tokens": 1000, "completion_tokens": 0,
         "prompt_cache_hit_tokens": 5000, "prompt_cache_miss_tokens": 0},
        entry)
    assert row["usd"] == pytest.approx(
        round(1000 * entry["prompt_per_1m"] / 1e6, 6), abs=1e-9)
    assert row["cache_discount_applied"] is False, (
        "the money took no cache discount, so the flag must not claim one")


def test_a_mixed_row_reports_only_the_providers_money_as_provider_reported():
    """#5058 review P2 (cycle 4): a `cost_source: "mixed"` row is a BLEND — one
    lane table-priced, another provider-charged — and the whole blended total
    was landing in `provider_reported_usd` at both the aggregate and the session
    arm, so the session figure (0.000368) disagreed with the per-stage sum
    (0.000200) and the map's arithmetic read as an invoice.

    Reds if the mixed arm reverts to the blended `cost_usd`, and if the session
    is labelled `provider` instead of `mixed` (its total is real; its
    attribution is not wholly the provider's)."""
    table_lane = {"calls": 1, "prompt_tokens": 1000, "completion_tokens": 100,
                  "cost_usd": 0.000168, "calls_priced_from_table": 1}
    provider_lane = {"calls": 1, "prompt_tokens": 1000, "completion_tokens": 100,
                     "cost_usd": 0.000200, "calls_priced_from_table": 0}
    row = {"properties": {
        "session_id": "sess-mixed", "calls": 2,
        "prompt_tokens": 2000, "completion_tokens": 200,
        "cost_usd": 0.000368, "cost_source": "mixed",
        "by_stage": {
            "s1": {_DIRECT[0]: {_DIRECT[1]: table_lane}},
            "s2": {"openrouter": {"deepseek-v4-pro": provider_lane}},
        },
    }}
    dist = costing.cost_per_session_distribution([row])
    assert dist["provider_reported_usd"] == pytest.approx(0.000200, abs=1e-9), (
        "the map's 0.000168 is not the provider's money")
    assert dist["total_usd"] == pytest.approx(0.000368, abs=1e-9), (
        "the session total is still the real blended spend")
    sess = dist["heaviest"][0]
    assert sess["source"] == "mixed", (
        "a blended row is not a provider-only row")


# ── 6. the Western zero-retention lanes (#14348) ───────────────────────────

@pytest.mark.parametrize("provider,wire_model", [
    ("fireworks", _FIREWORKS_FLASH_MODEL),
    ("together", _TOGETHER_FLASH_MODEL),
])
@pytest.mark.parametrize("suffix", ["", "-1017", "-1214"])
def test_western_zero_retention_lanes_are_priced_from_the_table(
        provider, wire_model, suffix):
    """#14348: Fireworks and Together publish no ``usage.cost``, and neither
    provider had a row in ``PRICING_MAP`` — so every call landed unpriced
    (``calls_without_cost`` / ``$0.0``). The wire ids and the -1017/-1214
    snapshots must price from the table, with the cache-hit discount applied
    and the report-time repricer agreeing exactly."""
    model_id = f"{wire_model}{suffix}"
    entry = token_rates.lookup_rate(provider, model_id)
    assert entry is not None
    assert token_rates.lookup_rate(
        provider, token_rates.bare_model(model_id)) is entry

    prompt, completion, cache_hit = 24599, 2892, 16256
    llm = _rollup(dict(prompt_tokens=prompt, completion_tokens=completion,
                       cost_usd=None, provider=provider, model=model_id,
                       cache_hit_tokens=cache_hit))

    miss = prompt - cache_hit
    expected = round((miss * entry["prompt_per_1m"]
                      + cache_hit * entry["cache_read_per_1m"]
                      + completion * entry["completion_per_1m"]) / 1e6, 6)
    all_miss = round((prompt * entry["prompt_per_1m"]
                      + completion * entry["completion_per_1m"]) / 1e6, 6)
    assert expected < all_miss, "cache-hit discount must apply"
    assert llm["cost_usd"] == pytest.approx(expected, abs=1e-9)
    assert llm["cost_usd"] > 0.0
    assert llm["calls_without_cost"] == 0
    assert llm["calls_priced_from_table"] == 1
    assert llm["cost_source"] == "table"
    assert llm["cost_complete"] is True

    repriced, priced, _ = costing.price_usage_envelope(
        {"by_stage": llm["by_stage"]})
    assert priced is True
    assert repriced == pytest.approx(llm["cost_usd"], abs=1e-9)


def test_every_registered_extractor_adapter_default_model_resolves_in_pricing_map(
    monkeypatch,
):
    from tortoise import model_adapters

    adapter_classes = [
        model_adapters.OpenRouterModel,
        *model_adapters.OpenRouterModel.__subclasses__(),
    ]
    for adapter_class in adapter_classes:
        assert adapter_class.provider in model_adapters._PROVIDER_KEY_ENV, (
            adapter_class.__name__, adapter_class.provider
        )

    monkeypatch.delenv("TORTOISE_FIREWORKS_MODEL", raising=False)
    monkeypatch.delenv("TORTOISE_TOGETHER_MODEL", raising=False)

    for provider in model_adapters._PROVIDER_KEY_ENV:
        adapter = model_adapters._build_single(
            provider,
            "deepseek/deepseek-v4-flash",
            max_tokens=None,
            temperature=0.0,
            suppress_reasoning=True,
        )
        route = (adapter.provider, adapter.id)
        assert adapter.provider == provider, (provider, route)
        usage = dict(prompt_tokens=1000, completion_tokens=100, cache_hit_tokens=500)

        assert token_rates.lookup_rate(*route) is not None, route
        usd, entry = token_rates.price_tokens(*route, **usage)
        assert entry is not None, route
        assert usd is not None and usd > 0.0, route

        llm = _rollup(dict(cost_usd=None, provider=adapter.provider, model=adapter.id, **usage))
        assert llm["cost_usd"] is not None and llm["cost_usd"] > 0.0, route
        assert llm["calls_without_cost"] == 0, route
        assert llm["cost_source"] == "table", route
        assert llm["cost_complete"] is True, route


def test_session_llm_default_models_for_extractor_providers_resolve_in_pricing_map():
    from tortoise import model_adapters, sdk

    # Legacy session fallbacks (openai:gpt-4o-mini and gemini:gemini-2.0-flash)
    # are intentionally outside the extractor provider registry.
    for provider in model_adapters._PROVIDER_KEY_ENV:
        norm = token_rates.normalize_provider(provider)
        assert norm in sdk._SESSION_LLM_DEFAULT_MODELS, (provider, norm)
        model_id = sdk._SESSION_LLM_DEFAULT_MODELS[norm]
        route = (norm, model_id)

        assert token_rates.lookup_rate(*route) is not None, route
        usd, entry = token_rates.price_tokens(
            *route, prompt_tokens=1000, completion_tokens=100, cache_hit_tokens=0
        )
        assert entry is not None, route
        assert usd is not None and usd > 0.0, route
