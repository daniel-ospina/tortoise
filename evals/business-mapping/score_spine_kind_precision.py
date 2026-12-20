"""Offline scorer for Business Spine kind precision (#16987 / #16175).

Runs the deterministic ``tortoise.spine_kind_hygiene.apply_spine_kind_hygiene``
guard over ``05-spine-kind-precision.json``. No LLM credentials are needed, so
this is safe to run anywhere and can be used as an entry point by #16175's
paired baseline/candidate optimization loop.

    uv run python evals/business-mapping/score_spine_kind_precision.py
    uv run python evals/business-mapping/score_spine_kind_precision.py --json
    uv run python evals/business-mapping/score_spine_kind_precision.py --core-only

Exit code 0 means: zero false positives on Business Spine kinds (code symbols
reclassified to ``dev:code`` — or dropped when the universe declares no code
kind — and ticket/kind-echo/session phrases dropped) AND 100% recall on
genuine business entities. Any failure exits 1.
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tortoise.admission import declared_kind_universe  # noqa: E402
from tortoise.spine_kind_hygiene import (  # noqa: E402
    apply_spine_kind_hygiene,
    is_business_spine_kind,
)

DEFAULT_FIXTURE = HERE / "05-spine-kind-precision.json"

Guard = Callable[..., tuple[str, str, str]]


def _declares_code_kind(universe: object) -> bool:
    if universe is None:
        universe = declared_kind_universe()
    return any(
        str(kind).strip().casefold() in {"dev:code", "code"}
        for kind in universe  # type: ignore[union-attr]
    )


def evaluate(
    fixture_path: str | Path = DEFAULT_FIXTURE,
    *,
    guard: Guard = apply_spine_kind_hygiene,
    universe: object = None,
) -> dict[str, Any]:
    """Score one guard run over the fixture and return a structured report."""
    data = json.loads(Path(fixture_path).read_text())
    items = data["items"]
    dev_ok = _declares_code_kind(universe)

    rows: list[dict[str, Any]] = []
    deferred: list[dict[str, Any]] = []
    for item in items:
        if item.get("want_action") == "defer":
            # Semantic class owned by #16175's extractor optimization loop / #15903
            # refinement: the deterministic guard must not judge it.
            deferred.append({
                "id": item["id"],
                "name": item["name"],
                "category": item["category"],
            })
            continue
        action, normalized_kind, reason = guard(
            item["name"], item["proposed_kind"], universe=universe,
        )
        final_kind = normalized_kind if action == "reclassify" else (
            item["proposed_kind"] if action == "keep" else ""
        )
        category = item["category"]
        is_positive = category.startswith("positive")
        if is_positive:
            ok = action == "keep" and normalized_kind == item["proposed_kind"]
            failure = None if ok else (
                f"expected keep:{item['proposed_kind']} got {action}:{normalized_kind}"
            )
        elif item["want_action"] == "reclassify":
            if dev_ok:
                ok = (
                    action == "reclassify"
                    and normalized_kind == "dev:code"
                    and not is_business_spine_kind(normalized_kind)
                )
                failure = None if ok else (
                    "expected reclassify:dev:code "
                    f"got {action}:{normalized_kind}"
                )
            else:
                ok = (
                    action == "drop"
                    and not normalized_kind
                    and reason == "code_symbol_no_declared_kind"
                )
                failure = None if ok else (
                    "expected drop:code_symbol_no_declared_kind "
                    f"got {action}:{normalized_kind} ({reason})"
                )
        else:
            ok = action == "drop" and not normalized_kind
            failure = None if ok else (
                f"expected drop got {action}:{normalized_kind}"
            )
        rows.append({
            **item,
            "action": action,
            "normalized_kind": normalized_kind,
            "final_kind": final_kind,
            "reason": reason,
            "ok": ok,
            "failure": failure,
            "is_positive": is_positive,
        })

    positives = [r for r in rows if r["is_positive"]]
    noise = [r for r in rows if not r["is_positive"]]
    true_positive_spine = [
        r for r in positives
        if r["action"] == "keep" and is_business_spine_kind(r["final_kind"])
        and r["final_kind"] == r["proposed_kind"]
    ]
    false_positive_spine = [
        r for r in noise if is_business_spine_kind(r["final_kind"])
    ]
    spine_total = len(true_positive_spine) + len(false_positive_spine)
    precision = (
        len(true_positive_spine) / spine_total if spine_total else 1.0
    )
    recall = len(true_positive_spine) / len(positives) if positives else 1.0
    fpr = len(false_positive_spine) / len(noise) if noise else 0.0

    by_category: dict[str, dict[str, Any]] = {}
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        grouped[row["category"]].append(row)
    for category, group in sorted(grouped.items()):
        ok_count = sum(1 for r in group if r["ok"])
        by_category[category] = {
            "total": len(group),
            "ok": ok_count,
            "accuracy": ok_count / len(group) if group else 1.0,
            "failed": [
                {"id": r["id"], "name": r["name"], "failure": r["failure"]}
                for r in group if not r["ok"]
            ],
        }

    noise_ok = all(r["ok"] for r in noise)
    positives_ok = all(r["ok"] for r in positives)
    passed = (
        bool(rows)
        and not false_positive_spine
        and precision == 1.0
        and recall == 1.0
        and fpr == 0.0
        and noise_ok
        and positives_ok
    )
    return {
        "fixture": str(Path(fixture_path)),
        "guard": getattr(guard, "__name__", repr(guard)),
        "code_kind_declared": dev_ok,
        "expected_reclassify_kind": "dev:code" if dev_ok else None,
        "n": len(rows),
        "deferred": len(deferred),
        "deferred_items": deferred,
        "positives": len(positives),
        "noise": len(noise),
        "business_spine_precision": round(precision, 4),
        "business_spine_recall": round(recall, 4),
        "false_positive_rate": round(fpr, 4),
        "true_positive_spine": len(true_positive_spine),
        "false_positive_spine": len(false_positive_spine),
        "failures": [
            {"id": r["id"], "name": r["name"], "failure": r["failure"]}
            for r in rows if not r["ok"]
        ],
        "by_category": by_category,
        "passed": passed,
        "exit_code": 0 if passed else 1,
    }


def render(report: Mapping[str, Any]) -> str:
    lines = [
        "Business Spine kind precision (#16987 / #16175)",
        f"  fixture: {report['fixture']}",
        f"  dev:code declared: {report['code_kind_declared']}",
        f"  expected reclassify kind: {report['expected_reclassify_kind']}",
        f"  items: {report['n']} (positive={report['positives']} noise={report['noise']})",
        f"  deferred to #16175 (semantic, not shape): {report['deferred']}",
        f"  business_spine_precision: {report['business_spine_precision']}",
        f"  business_spine_recall:    {report['business_spine_recall']}",
        f"  false_positive_rate:      {report['false_positive_rate']}",
        "",
        "  per-category:",
    ]
    for category, stats in report["by_category"].items():
        lines.append(
            f"    {category:<14} {stats['ok']}/{stats['total']} "
            f"({stats['accuracy'] * 100:.0f}%)"
        )
        for failed in stats["failed"][:8]:
            lines.append(
                f"      ! {failed['id']} {failed['name']!r}: {failed['failure']}"
            )
    lines.append("")
    lines.append("  PASS" if report["passed"] else "  FAIL")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fixture", default=str(DEFAULT_FIXTURE))
    parser.add_argument("--json", action="store_true", dest="as_json")
    parser.add_argument(
        "--core-only", action="store_true",
        help="score against the core-only universe (no code kind declared)",
    )
    args = parser.parse_args(argv)
    universe = (
        declared_kind_universe(active=frozenset())
        if args.core_only else None
    )
    report = evaluate(args.fixture, universe=universe)
    if args.as_json:
        print(json.dumps(report, indent=2))
    else:
        print(render(report))
    return int(report["exit_code"])


if __name__ == "__main__":
    raise SystemExit(main())
