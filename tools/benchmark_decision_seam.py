#!/usr/bin/env python3
"""Paired benchmark harness for the multi-provider decision seam (#16913).

Runs the same cases through each configured decision provider on the four
surfaces the seam serves:

  * ``vet``         — S2.2 VET (``vet_verdicts`` → KEEP / NOOP / DISCARD)
  * ``classify``    — S2.3 classify tail (``classify_tail`` → offered kind)
  * ``nli``         — Stage-3 NLI dispatch (``nli_choose`` → relation label)
  * ``could_change``— Wave 4A consolidation refresh gate (``could_change`` → bool)

It measures accuracy and the seam's own receipt (calls, input tokens, reported
cost, unavailable/schema-reject counts) per provider, and computes paired
disagreement counts (only-baseline-correct / only-other-correct) against a
baseline. The seam's transport is injectable, so tests run without network or
keys; a live run needs the provider's key (or a local hs-decide-1-flash server)
and is an operator step, not part of CI.

Usage:
    uv run python tools/benchmark_decision_seam.py \
        --providers typesafe,hindsight --fixture evals/decision-seam/paired_cases.json
    uv run python tools/benchmark_decision_seam.py --provider hindsight \
        --model hs-decide-1-flash --fixture evals/decision-seam/paired_cases.json --json

The fixture is a JSON object with optional ``narrative`` and four case lists::

    {
      "narrative": "...",
      "vet": [{"id": "v1", "text": "...", "expected": "KEEP"}],
      "classify": [{"id": "c1", "text": "...", "offered": ["k1", "k2"], "expected": "k1"}],
      "nli": [{"id": "n1", "text": "...", "offered": ["contradiction", "neutral"],
               "expected": "neutral"}],
      "could_change": [{"id": "w1", "topic": "...", "page": "...", "memory": "...",
                        "expected": true}]
    }

The eval-only reranker note (#16913): hs-decide-1-flash is also a candidate for
GPU reranking on LongMemEval (``tortoise/rerank.py``); that stays eval evidence
before any read-time inference policy reopen and is NOT measured by this tool.
"""
from __future__ import annotations

import sys

if sys.version_info < (3, 12):  # noqa: UP036 — intentional runtime guard
    raise SystemExit(
        f"tools/benchmark_decision_seam.py requires Python >= 3.12 (got "
        f"{sys.version_info[0]}.{sys.version_info[1]}) — run it as "
        "`uv run python tools/benchmark_decision_seam.py`"
    )

import argparse
import json
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

DEFAULT_FIXTURE = REPO_ROOT / "evals" / "decision-seam" / "paired_cases.json"
SUITES = ("vet", "classify", "nli", "could_change")


def load_fixture(path: Path | str) -> dict[str, Any]:
    """Load and validate a paired benchmark fixture."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("benchmark fixture must be a JSON object")
    for suite in SUITES:
        if suite not in data:
            raise ValueError(f"benchmark fixture is missing suite {suite!r}")
        if not isinstance(data[suite], list):
            raise ValueError(f"benchmark suite {suite!r} must be a list")
    return data


def _stats_subset(stats: Mapping | None) -> dict[str, Any]:
    if not isinstance(stats, Mapping):
        return {}
    rejected = stats.get("schema_rejects")
    return {
        "provider": stats.get("provider"),
        "model": stats.get("model"),
        "model_served": stats.get("model_served"),
        "calls": int(stats.get("calls") or 0),
        "input_tokens": float(stats.get("input_tokens") or 0.0),
        "cost_usd": float(stats.get("cost_usd") or 0.0),
        "unavailable": int(stats.get("unavailable") or 0),
        "schema_rejects": len(rejected) if isinstance(rejected, list) else 0,
    }


def _merge_stats(parts: Sequence[Mapping]) -> dict[str, Any]:
    providers = {p.get("provider") for p in parts if p.get("provider")}
    models = {p.get("model") for p in parts if p.get("model")}
    served: set[str] = set()
    for part in parts:
        value = part.get("model_served")
        if isinstance(value, list):
            served |= {str(v) for v in value if v}
        elif value:
            served.add(str(value))
    return {
        "provider": next(iter(providers)) if len(providers) == 1 else None,
        "model": next(iter(models)) if len(models) == 1 else None,
        "model_served": (next(iter(served)) if len(served) == 1
                         else (sorted(served) if served else None)),
        "calls": sum(int(p.get("calls") or 0) for p in parts),
        "input_tokens": sum(float(p.get("input_tokens") or 0.0) for p in parts),
        "cost_usd": sum(float(p.get("cost_usd") or 0.0) for p in parts),
        "unavailable": sum(int(p.get("unavailable") or 0) for p in parts),
        "schema_rejects": sum(int(p.get("schema_rejects") or 0) for p in parts),
    }


def _metric(correct: int, total: int, predictions: Mapping[str, Any],
            stats: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "total": total,
        "correct": correct,
        "accuracy": (correct / total) if total else None,
        "predictions": dict(predictions),
        **_merge_stats([stats] if stats else []),
    }


def evaluate_provider(
    cases: Mapping[str, Any],
    provider: str,
    *,
    model: str | None = None,
    transport_factory: Callable[[str], Callable[[dict], Any] | None] | None = None,
    timeout: float | None = None,
) -> dict[str, Any]:
    """Run one provider over every benchmark suite and score it."""
    from tortoise import s2_decision_seam as seam

    provider_spec = seam.resolve_provider(provider, model=model)
    transport = transport_factory(provider_spec.name) if transport_factory else None
    kwargs: dict[str, Any] = {"provider": provider_spec}
    if transport is not None:
        kwargs["transport"] = transport
    if timeout is not None:
        kwargs["timeout"] = timeout

    out: dict[str, Any] = {"provider": provider_spec.name, "model": provider_spec.model}
    overall_correct = 0
    overall_total = 0
    overall_parts: list[dict[str, Any]] = []

    # ── vet ──
    vet_cases = list(cases.get("vet") or [])
    narrative = str(cases.get("narrative") or "")
    verdicts, vet_stats = seam.vet_verdicts(
        [{"id": str(c["id"]), "text": str(c["text"])} for c in vet_cases],
        narrative, **kwargs)
    by_id = {str(v.get("id")): v.get("outcome") for v in verdicts}
    vet_pred = {str(c["id"]): by_id.get(str(c["id"])) for c in vet_cases}
    vet_correct = sum(1 for c in vet_cases if vet_pred[str(c["id"])] == c.get("expected"))
    vet_metric = _metric(vet_correct, len(vet_cases), vet_pred, _stats_subset(vet_stats))
    out["vet"] = vet_metric
    overall_correct += vet_correct
    overall_total += len(vet_cases)
    overall_parts.append(vet_metric)

    # ── classify ──
    clf_cases = list(cases.get("classify") or [])
    per_case_descriptions = any(c.get("descriptions") for c in clf_cases)
    assignments: dict[str, str] = {}
    if per_case_descriptions:
        clf_stats_parts: list[dict[str, Any]] = []
        for case in clf_cases:
            assign, st = seam.classify_tail(
                [(str(case["id"]), str(case["text"]),
                  [str(k) for k in (case.get("offered") or [])])],
                descriptions={str(k): str(v) for k, v in
                             (case.get("descriptions") or {}).items()},
                **kwargs)
            assignments = {**assignments, **assign}
            clf_stats_parts.append(_stats_subset(st))
        clf_stats = _merge_stats(clf_stats_parts)
    else:
        assignments, st = seam.classify_tail(
            [(str(c["id"]), str(c["text"]),
              [str(k) for k in (c.get("offered") or [])])
             for c in clf_cases],
            **kwargs)
        clf_stats = _stats_subset(st)
    clf_pred = {str(c["id"]): assignments.get(str(c["id"])) for c in clf_cases}
    clf_correct = sum(1 for c in clf_cases if clf_pred[str(c["id"])] == c.get("expected"))
    clf_metric = _metric(clf_correct, len(clf_cases), clf_pred, clf_stats)
    out["classify"] = clf_metric
    overall_correct += clf_correct
    overall_total += len(clf_cases)
    overall_parts.append(clf_metric)

    # ── nli ──
    nli_cases = list(cases.get("nli") or [])
    nli_assign, nli_stats = seam.nli_choose(
        [(str(c["id"]), str(c["text"]),
          [str(k) for k in (c.get("offered") or [])]) for c in nli_cases],
        **kwargs)
    nli_pred = {str(c["id"]): nli_assign.get(str(c["id"])) for c in nli_cases}
    nli_correct = sum(1 for c in nli_cases if nli_pred[str(c["id"])] == c.get("expected"))
    nli_metric = _metric(nli_correct, len(nli_cases), nli_pred,
                         _stats_subset(nli_stats))
    out["nli"] = nli_metric
    overall_correct += nli_correct
    overall_total += len(nli_cases)
    overall_parts.append(nli_metric)

    # ── could_change (Wave 4A gate) ──
    cc_cases = list(cases.get("could_change") or [])
    cc_pred: dict[str, bool] = {}
    cc_parts: list[dict[str, Any]] = []
    for case in cc_cases:
        decision, st = seam.could_change(
            str(case.get("topic") or ""), str(case.get("page") or ""),
            str(case.get("memory") or ""), **kwargs)
        cc_pred[str(case["id"])] = bool(decision)
        cc_parts.append(_stats_subset(st))
    cc_stats = _merge_stats(cc_parts)
    cc_correct = sum(1 for c in cc_cases
                     if cc_pred[str(c["id"])] == bool(c.get("expected")))
    cc_metric = _metric(cc_correct, len(cc_cases), cc_pred, cc_stats)
    out["could_change"] = cc_metric
    overall_correct += cc_correct
    overall_total += len(cc_cases)
    overall_parts.append(cc_metric)

    out["overall"] = _metric(overall_correct, overall_total,
                             {}, _merge_stats(overall_parts))
    return out


def paired_comparison(results: Mapping[str, Mapping[str, Any]],
                      baseline: str, cases: Mapping[str, Any] | None = None
                      ) -> dict[str, Any]:
    """Paired correctness disagreement of each provider against ``baseline``.

    Uses each case's ``expected`` label when ``cases`` is supplied; without it,
    the comparison still reports prediction-level agreement/disagreement.
    """
    if baseline not in results:
        raise ValueError(f"baseline {baseline!r} is not in results")
    base = results[baseline]
    expected_by_suite: dict[str, dict[str, Any]] = {}
    for suite in SUITES:
        expected_by_suite[suite] = {
            str(c.get("id")): c.get("expected")
            for c in ((cases or {}).get(suite) or [])
            if isinstance(c, Mapping) and "id" in c
        }
    comparison: dict[str, Any] = {"baseline": baseline, "providers": {}}
    for name, result in results.items():
        if name == baseline:
            continue
        suites: dict[str, Any] = {}
        for suite in SUITES:
            b_pred = (base.get(suite) or {}).get("predictions") or {}
            o_pred = (result.get(suite) or {}).get("predictions") or {}
            expected = expected_by_suite[suite]
            shared = sorted(set(b_pred) & set(o_pred))
            agree = disagree = only_base = only_other = neither = 0
            for key in shared:
                b_ok = (b_pred[key] == expected[key]) if key in expected else None
                o_ok = (o_pred[key] == expected[key]) if key in expected else None
                if b_pred[key] == o_pred[key]:
                    agree += 1
                else:
                    disagree += 1
                if b_ok is True and o_ok is False:
                    only_base += 1
                elif o_ok is True and b_ok is False:
                    only_other += 1
                elif b_ok is False and o_ok is False:
                    neither += 1
            suites[suite] = {
                "paired": len(shared),
                "agree": agree,
                "disagree": disagree,
                "only_baseline": only_base,
                "only_other": only_other,
                "neither": neither,
            }
        comparison["providers"][name] = {"suites": suites}
    return comparison


def run_benchmark(
    cases: Mapping[str, Any],
    providers: Sequence[str],
    *,
    baseline: str | None = None,
    model: str | None = None,
    transport_factory: Callable[[str], Callable[[dict], Any] | None] | None = None,
    timeout: float | None = None,
) -> dict[str, Any]:
    """Evaluate every provider on the same cases, then compare against baseline."""
    results: dict[str, Any] = {}
    for provider in providers:
        results[provider] = evaluate_provider(
            cases, provider, model=model, transport_factory=transport_factory,
            timeout=timeout)
    payload: dict[str, Any] = {"providers": results}
    base = baseline or (providers[0] if providers else None)
    if base and len(results) > 1:
        payload["paired"] = paired_comparison(results, base, cases)
    return payload


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--fixture", default=str(DEFAULT_FIXTURE),
                        help="paired benchmark fixture JSON")
    parser.add_argument("--providers", default="typesafe",
                        help="comma-separated provider names")
    parser.add_argument("--provider", default=None,
                        help="single provider (alternative to --providers)")
    parser.add_argument("--model", default=None, help="optional model override")
    parser.add_argument("--baseline", default=None,
                        help="baseline provider for paired comparison")
    parser.add_argument("--json", action="store_true",
                        help="emit the full JSON result instead of a table")
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    cases = load_fixture(args.fixture)
    if args.provider:
        providers = [args.provider]
    else:
        providers = [p.strip() for p in args.providers.split(",") if p.strip()]
    if not providers:
        raise SystemExit("no providers named")
    result = run_benchmark(cases, providers, baseline=args.baseline,
                           model=args.model)
    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
        return 0
    print(f"{'provider':<14} {'suite':<14} {'acc':>7} {'n':>4} {'calls':>6} "
          f"{'tokens':>8} {'unavail':>7}")
    for name, res in result["providers"].items():
        for suite in (*SUITES, "overall"):
            m = res.get(suite) or {}
            acc = m.get("accuracy")
            acc_s = f"{acc:.3f}" if isinstance(acc, (int, float)) else "n/a"
            print(f"{name:<14} {suite:<14} {acc_s:>7} {m.get('total', 0):>4} "
                  f"{m.get('calls', 0):>6} {m.get('input_tokens', 0):>8.0f} "
                  f"{m.get('unavailable', 0):>7}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
