#!/usr/bin/env python
"""#5058 — the recorded evidence: a billable extraction call carries a REAL cost.

Run it: ``uv run python docs/evidence/5058/reprice_and_rep.py``

Three arms, each on a real code path, no live provider key (this box has none —
stated rather than implied; the product adapters are stubbed at their ATTRIBUTE
contract, which is what the production DeepSeek-direct adapter actually sets):

A. THE RECORDED RUN. The T1–T5 noise validation's own receipt
   (``docs/evidence/14691-noise-validation/out/ingest-receipt.json``, merged
   #14812) holds 47 real provider calls over 358,380 real tokens, every one of
   them recorded at ``cost_usd: 0.0`` with ``calls_without_cost: 47``. That run's
   tokens are re-priced here through the product's rate book
   (``tortoise/token_rates.py``) and through the report-time repricer
   (``tools/longmem_eval/costing.py``) — the two must agree to the cent, because
   they are now the same formula over the same table.

B. A FRESH RECORDED RUN on the production extraction path
   (``extractor_v2.extract_session_v2``) with a DeepSeek-direct-shaped adapter:
   it reports token usage on every call and NO charge (``usage.cost`` absent —
   what ``api.deepseek.com`` actually sends). The receipt the product returns
   for it is written beside this script: non-zero ``cost_usd``,
   ``calls_without_cost: 0``, ``cost_source: "table"``.

C. THE UNKNOWN-MODEL ARM. The same run with a model that has no rate row: the
   receipt must DECLARE the price unknown (``cost_usd: null``,
   ``cost_source: "unknown"``, ``calls_without_cost > 0``) rather than report
   ``0.0`` — a zero that means "free" and a zero that means "we do not know"
   must never render the same.

The rate-set disagreement (#14348) is MEASURED HERE AND NOT RESOLVED: the last
table prices the same tokens at the vendor's published peak/off-peak DeepSeek
table, so the size of the open question is visible in the same artifact as the
number this lane makes the product report.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from tools.longmem_eval import costing  # noqa: E402
from tortoise import extractor_v2 as v2  # noqa: E402
from tortoise import token_rates  # noqa: E402

HERE = Path(__file__).resolve().parent
OUT = HERE / "out"
NOISE_RECEIPT = (REPO / "docs" / "evidence" / "14691-noise-validation"
                 / "out" / "ingest-receipt.json")

#: The vendor's published ``deepseek-flash`` table as #14348 measured it, and
#: as ``tools/extractor_cost_measure.py`` quotes it (``ISSUE_RATES``). Stated
#: here so the disagreement is visible, never adopted.
VENDOR_RATES = {
    "off_peak": {"input": 0.15, "output": 0.60, "cache_hit": 0.003},
    "peak": {"input": 0.30, "output": 1.20, "cache_hit": 0.006},
}


class DirectShapedModel:
    """The production DeepSeek-direct adapter's OBSERVABLE contract.

    ``model_adapters.DeepSeekDirectModel.complete`` sets ``last_prompt_tokens``,
    ``last_completion_tokens``, ``last_cache_hit_tokens``, ``last_finish_reason``
    and ``last_cost_usd = None`` (the route publishes no ``usage.cost``). This
    stub sets exactly those attributes on each call, so ``_call_once``'s
    in-thread capture — the seam the zero entered through — is exercised rather
    than bypassed.
    """

    provider = "deepseek-direct"

    def __init__(self, model_id: str, *, prompt: int = 24599,
                 completion: int = 2892, cache_hit: int = 16256):
        self.id = model_id
        self.model = model_id
        self.prompt = prompt
        self.completion = completion
        self.cache_hit = cache_hit
        self.last_finish_reason = "stop"
        self.calls: list[str] = []

    def complete(self, *, system: str, user: str, max_tokens=None):
        self.last_prompt_tokens = self.prompt
        self.last_completion_tokens = self.completion
        self.last_cache_hit_tokens = self.cache_hit
        self.last_cost_usd = None          # ← the route reports no charge
        self.calls.append(system[:40])
        if "STORY SUMMARIZER" in system:
            return "Harbour Lane Provisions agreed a cold-chain rollout."
        return (
            '{"entities": [], "events": [], "operators": [], "points": '
            '[{"content": "the plan is durable", "pointKind": "statement"}]}'
        )


def _conv() -> list[dict]:
    """The noise corpus's doc-01, as a conversation (the real measured input)."""
    corpus = json.loads(
        (REPO / "docs" / "evidence" / "14691-noise-validation" / "corpus"
         / "noise-corpus.json").read_text(encoding="utf-8"))
    doc = corpus["documents"][0]
    turns = []
    for turn in doc["turns"]:
        turns.append({"role": turn.get("role") or "user",
                      "content": turn["content"]})
    return turns


def _vendor_usd(tokens_in: int, tokens_out: int, hit: int, rates: dict) -> float:
    miss = max(0, tokens_in - hit)
    return round((miss * rates["input"] + hit * rates["cache_hit"]
                  + tokens_out * rates["output"]) / 1e6, 6)


# ── A: the recorded 47-call run, re-priced ────────────────────────────────

def arm_a() -> dict:
    receipt = json.loads(NOISE_RECEIPT.read_text(encoding="utf-8"))
    lanes: dict[tuple, dict] = {}
    calls = 0
    recorded_cost = 0.0
    recorded_without = 0
    for p in receipt.get("passes") or []:
        for doc in p.get("documents") or []:
            llm = (((doc.get("result") or {}).get("stats") or {}).get("llm")
                   or {})
            if not llm:
                continue
            calls += int(llm.get("calls") or 0)
            recorded_cost += float(llm.get("cost_usd") or 0.0)
            recorded_without += int(llm.get("calls_without_cost") or 0)
            for stage, providers in (llm.get("by_stage") or {}).items():
                for provider, models in providers.items():
                    for model, bucket in models.items():
                        lane = lanes.setdefault((stage, provider, model), {
                            "calls": 0, "prompt_tokens": 0,
                            "completion_tokens": 0,
                            "prompt_cache_hit_tokens": 0,
                            "prompt_cache_miss_tokens": 0,
                            "cost_usd": 0.0, "calls_without_cost": 0,
                            "calls_without_usage": 0, "usage_present": True})
                        for key in ("calls", "prompt_tokens",
                                    "completion_tokens",
                                    "prompt_cache_hit_tokens",
                                    "prompt_cache_miss_tokens",
                                    "calls_without_cost",
                                    "calls_without_usage"):
                            lane[key] += int(bucket.get(key) or 0)

    # the product's own per-call pricing, applied to the recorded tokens
    per_lane = []
    product_total = 0.0
    for (stage, provider, model), lane in sorted(lanes.items()):
        usd, entry = token_rates.price_tokens(
            provider, model, prompt_tokens=lane["prompt_tokens"],
            completion_tokens=lane["completion_tokens"],
            cache_hit_tokens=lane["prompt_cache_hit_tokens"])
        assert entry is not None, (provider, model)
        per_lane.append({
            "stage": stage, "provider": provider, "model": model,
            "calls": lane["calls"],
            "prompt_tokens": lane["prompt_tokens"],
            "completion_tokens": lane["completion_tokens"],
            "prompt_cache_hit_tokens": lane["prompt_cache_hit_tokens"],
            "cost_usd": usd,
            "recorded_cost_usd": lane["cost_usd"],
            "rate_entry_source": entry["source"],
            "estimated": entry["estimated"],
        })
        product_total = round(product_total + float(usd), 6)

    # the report-time repricer, over the same envelope
    envelope = {}
    for (stage, provider, model), lane in lanes.items():
        envelope.setdefault(stage, {}).setdefault(provider, {})[model] = lane
    report_total, priced, breakdown = costing.price_usage_envelope(
        {"by_stage": envelope})

    # the same tokens at the vendor's published table (#14348) — flagged only
    tin = sum(lane["prompt_tokens"] for lane in lanes.values())
    tout = sum(lane["completion_tokens"] for lane in lanes.values())
    thit = sum(lane["prompt_cache_hit_tokens"] for lane in lanes.values())

    return {
        "source_receipt": str(NOISE_RECEIPT.relative_to(REPO)),
        "source_run": "T1–T5 noise validation (#14812)",
        "calls": calls,
        "tokens_in": tin,
        "tokens_out": tout,
        "cache_hit_tokens": thit,
        "before": {
            "cost_usd": round(recorded_cost, 6),
            "calls_without_cost": recorded_without,
            "reading": "the receipt as merged: every call at zero",
        },
        "after": {
            "cost_usd": product_total,
            "calls_without_cost": 0,
            "rate_table": token_rates.RATE_TABLE,
            "rate_table_version": token_rates.RATE_TABLE_VERSION,
            "per_lane": per_lane,
        },
        "report_time_repricer": {
            "cost_usd": report_total,
            "priced": priced,
            "map_version": breakdown.get("map_version"),
            # Both sides here are the SAME formula over the SAME bucket, so this
            # is a consistency check on the envelope plumbing, NOT evidence
            # about the accumulator path. The accumulator prices per CALL (and
            # rounds each to 6dp), so its session total can differ from one
            # rounding of the aggregate by up to N x 5e-7 — pinned by
            # tests/test_5058_provider_silent_cost.py::
            # test_a_multi_call_row_stays_within_the_rounding_bound_of_the_repricer.
            "matches_bucket_pricing": abs(report_total - product_total) < 1e-6,
            "not_a_claim_about": ("the per-call accumulator path — see the "
                                  "multi-call rounding-bound test"),
        },
        "rate_set_disagreement_14348": {
            "note": ("#14348 measured DeepSeek's published deepseek-flash table "
                     "at these rates; the repo map above is the one the "
                     "product now prices with. NOT resolved here (#14275 is "
                     "the open decision) — shown so the size of the open "
                     "question sits beside the number."),
            "map_usd": product_total,
            "off_peak_usd": _vendor_usd(tin, tout, thit,
                                        VENDOR_RATES["off_peak"]),
            "peak_usd": _vendor_usd(tin, tout, thit, VENDOR_RATES["peak"]),
        },
    }


# ── B/C: a fresh recorded run on the production path ──────────────────────

def _run(model) -> dict:
    out = v2.extract_session_v2(model, _conv())
    llm = (out.get("stats") or {}).get("llm") or {}
    from tortoise import hosted_api as ha
    props = ha._capture_cost_props("evidence-5058", {"stats": out["stats"]})
    dist = costing.cost_per_session_distribution([{"properties": props}])
    return {
        "model_id": model.id,
        "provider": model.provider,
        "provider_calls": len(model.calls),
        "receipt_llm": {
            key: llm.get(key) for key in (
                "calls", "prompt_tokens", "completion_tokens",
                "prompt_cache_hit_tokens", "prompt_cache_miss_tokens",
                "cost_usd", "calls_without_cost", "calls_without_usage",
                "calls_priced_from_table", "calls_metered", "cost_source",
                "cost_complete", "rate_table", "rate_table_version")
        },
        "by_stage": llm.get("by_stage") or {},
        "emitted_capture_cost_row": {
            key: props.get(key) for key in (
                "calls", "prompt_tokens", "completion_tokens", "cost_usd",
                "calls_without_cost", "cost_source", "cost_complete",
                "calls_priced_from_table", "calls_metered", "rate_table",
                "rate_table_version")
        },
        # the value the durable ledger actually receives: a float column, so an
        # UNKNOWN total lands as 0.0 (the declared residual — the row beside it
        # carries cost_complete/source).
        "ledger_value_the_ceiling_reads": float(props.get("cost_usd") or 0.0),
        "report_repricing": {
            "source": dist.get("source"), "p50": dist.get("p50"),
            "unpriced_sessions": dist.get("unpriced_sessions"),
            "n": dist.get("n"),
        },
    }


def arm_b() -> dict:
    return _run(DirectShapedModel("deepseek-v4-flash"))


def arm_c() -> dict:
    return _run(DirectShapedModel("deepseek-v9-unlisted"))


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    receipt = {
        "issue": 5058,
        "rate_table": token_rates.RATE_TABLE,
        "rate_table_version": token_rates.RATE_TABLE_VERSION,
        "note": ("Rates come from the committed table. No price is invented, no "
                 "credential is read, no live provider call is made: this box "
                 "holds no DEEPSEEK_API_KEY / OPENROUTER_API_KEY (measured), so "
                 "arm B/C drive the REAL extraction path with an adapter stub "
                 "that sets exactly the attributes the production "
                 "DeepSeek-direct adapter sets."),
        "A_recorded_noise_run_repriced": arm_a(),
        "B_fresh_run_provider_silent_known_model": arm_b(),
        "C_fresh_run_unknown_model": arm_c(),
    }
    path = OUT / "receipt.json"
    path.write_text(json.dumps(receipt, indent=2, sort_keys=False) + "\n",
                    encoding="utf-8")

    a, b, c = (receipt["A_recorded_noise_run_repriced"],
               receipt["B_fresh_run_provider_silent_known_model"],
               receipt["C_fresh_run_unknown_model"])
    print(f"wrote {path.relative_to(REPO)}")
    print(f"A calls={a['calls']} tokens={a['tokens_in'] + a['tokens_out']} "
          f"before=${a['before']['cost_usd']:.6f} "
          f"(calls_without_cost={a['before']['calls_without_cost']}) -> "
          f"after=${a['after']['cost_usd']:.6f} "
          f"(calls_without_cost={a['after']['calls_without_cost']}); "
          f"repricer=${a['report_time_repricer']['cost_usd']:.6f} "
          f"matches_bucket_pricing="
          f"{a['report_time_repricer']['matches_bucket_pricing']}")
    for label, arm in (("B", b), ("C", c)):
        r = arm["receipt_llm"]
        print(f"{label} model={arm['model_id']} calls={r['calls']} "
              f"cost_usd={r['cost_usd']!r} source={r['cost_source']!r} "
              f"complete={r['cost_complete']} "
              f"without_cost={r['calls_without_cost']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
