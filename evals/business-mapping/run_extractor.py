"""Measure emitted document payloads without a database or labels in the prompt."""

from __future__ import annotations

import argparse
import json
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
# Primary declarations in 01-entities.json, using each pack's namespace.
KINDS = {
    "person": "core:naturalPerson",
    "group": "core:team",
    "position": "core:role",
    "organisation": "core:organization",
    "product": "product-strategy:product",
    "customerAccount": "product-strategy:customer",
    "marketSegment": "product-strategy:customerSegment",
    "contract": "core:agreement",
    "programme": "venture:program",
    "project": "core:Project",
    "tranche": "venture:tranche",
    "holding": "venture:investment",
    "allocationTarget": "portfolio:allocationTarget",
    "mandate": "portfolio:mandate",
    "incident": "dev:incident",
    "policyStandard": "core:standard",
}


# Canonical predicate/direction alignments for benchmark labels (#15674, #14936 Decision 1):
# - `uses` aliases onto `access` with qualifier='read' (same endpoint order)
# - `memberOf` (member -> group) aligns onto `hasPart` with reversed endpoints (group -> member)
# - `hasMember` (group -> member) aligns onto `hasPart` with same endpoints (group -> member)
RELATION_EXPECTATION_ALIASES: dict[str, tuple[str, bool, str | None]] = {
    "uses": ("access", False, "read"),
    "memberOf": ("hasPart", True, None),
    "hasMember": ("hasPart", False, None),
}


def _canonical_relation_predicate(want: str) -> str:
    alias = RELATION_EXPECTATION_ALIASES.get(want)
    return alias[0] if alias is not None else want


def _canonical_relation_expectation(want: str, direction: str) -> tuple[str, str, str | None]:
    alias = RELATION_EXPECTATION_ALIASES.get(want)
    if alias is None:
        return want, direction, None
    canon_want, flip, req_qualifier = alias
    if flip:
        if direction == "as_written":
            direction = "reversed"
        elif direction == "reversed":
            direction = "as_written"
    return canon_want, direction, req_qualifier


def _name(value):
    return " ".join(value.casefold().split()).removeprefix("the ")


def _grade(case, result):
    if not isinstance(result, dict):
        return "error", []
    payload = result.get("payload")
    if not isinstance(payload, dict) or result.get("errors"):
        return "error", []
    want = case["want"]
    if "target" in case:
        kinds = [
            e["kind"]
            for e in payload.get("entities") or []
            if _name(e["name"]) == _name(case["target"])
        ]
        if want == "none":
            return ("miss" if kinds else "hit"), kinds
        declared = KINDS.get(want)
        if declared is None:
            return "unscored", kinds
        bare = declared.partition(":")[2]
        good = declared in kinds or bare in kinds
        return ("hit" if good else "miss"), kinds
    if "from" in case:
        a, b = _name(case["from"]), _name(case["to"])
        edges = [
            (_name(edge["src"]), _name(edge["dst"]), edge["predicate"], edge.get("qualifier"))
            for edge in (result.get("relations") or [])
        ]
        relevant_edges = [row for row in edges if {row[0], row[1]} == {a, b}]
        relevant = [(x, y, p) for x, y, p, _ in relevant_edges]
        if want == "none":
            if case["to"] == "(no second thing)":
                relevant = [(x, y, p) for x, y, p, _ in edges if a in (x, y)]
            good = not relevant
        else:
            canon_want, canon_dir, req_qualifier = _canonical_relation_expectation(
                want, case["dir"]
            )
            if canon_dir in {"na", "symmetric"}:
                good = any(
                    p == canon_want and (req_qualifier is None or q == req_qualifier)
                    for _, _, p, q in relevant_edges
                )
            else:
                src, dst = (b, a) if canon_dir == "reversed" else (a, b)
                good = any(
                    x == src
                    and y == dst
                    and p == canon_want
                    and (req_qualifier is None or q == req_qualifier)
                    for x, y, p, q in relevant_edges
                )
        return ("hit" if good else "miss"), relevant

    # An exact quote fixes the point's identity. An excerpt can still have
    # exact claim content, but cannot identify an endpoint on its own.
    fields = ("a", "b") if "a" in case else ("premise", "conclusion", "attacker")
    statements = {_name(case[field]) for field in fields}
    claims = {}
    for point in payload.get("points") or []:
        for field in ("quote", "content"):
            text = _name(point.get(field) or "")
            if text in statements:
                claims[point["id"]] = text
                break
    observed = set()
    for op in payload.get("operators") or []:
        src, dst = claims.get(op.get("src")), claims.get(op.get("dst"))
        if not src:
            continue
        if "a" in case:
            if op["op_type"] == "NAND" and {src, dst} == statements:
                observed.add("conflict")
        elif src == _name(case["attacker"]):
            premise, conclusion = _name(case["premise"]), _name(case["conclusion"])
            if op["op_type"] == "NAND":
                if dst == premise:
                    observed.add("undermine")
                if dst == conclusion:
                    observed.add("rebut")
            target = op.get("target") or {}
            if (
                op["op_type"] == "MITIGATES"
                and target.get("op_type") == "IMPL"
                and claims.get(target.get("src")) == premise
                and claims.get(target.get("dst")) == conclusion
            ):
                observed.add("undercut")
    if want == "replace":
        return "unscored", sorted(observed)
    if want in {"none", "nothing"} and not observed:
        return "unscored", []
    return ("hit" if want in observed else "miss"), sorted(observed)


def _is_scorable_positive(row):
    """True when a positive label is graded, not permanently unscored."""
    want = row["want"]
    if want in {"none", "nothing"}:
        return False
    if row["id"].startswith("E-"):
        return want in KINDS
    if row["id"].startswith(("C-", "W-")):
        return want != "replace"
    return True


def _case_cost(result):
    """Return (finite_usd_contribution, is_incomplete) for one saved result."""
    stats = result.get("stats") if isinstance(result, dict) else None
    llm = stats.get("llm") if isinstance(stats, dict) else None
    if not isinstance(llm, dict):
        return 0.0, True
    raw = llm.get("cost_usd")
    valid = (
        isinstance(raw, (int, float))
        and not isinstance(raw, bool)
        and 0 <= raw <= 1e300
    )
    return (float(raw) if valid else 0.0), (llm.get("cost_complete") is False or not valid)


def evaluate(case, extract):
    """Use only the source words for extraction. Retain evidence for offline grading."""
    fields = (
        ("text",)
        if "text" in case
        else (("a", "b") if "a" in case else ("premise", "conclusion", "attacker"))
    )
    text = "\n".join(case[key] for key in fields)
    try:
        result = extract(text)
    except Exception as exc:
        result = {"errors": [type(exc).__name__]}
    verdict, observed = _grade(case, result)
    return {
        "id": case["id"],
        "input": text,
        "want": case["want"],
        "band": case.get("band"),
        "verdict": verdict,
        "observed": observed,
        "result": result,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--replay", action="store_true")
    parser.add_argument("--workers", type=int, default=3)
    args = parser.parse_args()
    files = ["01-entities.json", "02-relations.json", "03-constraints.json", "04-weakening.json"]
    cases = [
        item
        for path in (HERE / name for name in files)
        for item in json.loads(path.read_text())["items"]
    ]
    if len({c["id"] for c in cases}) != len(cases) or not cases:
        parser.error("empty suite or duplicate case IDs")
    if args.workers < 1:
        parser.error("--workers must be positive")
    if not args.replay:
        from tortoise.extractor_v2 import extract_session_v2
        from tortoise.model_adapters import build_extractor_model

        args.out.mkdir(parents=True, exist_ok=False)

    def run(case):
        path = args.out / (case["id"] + ".json")
        if args.replay:
            prior = json.loads(path.read_text())
            row = evaluate(case, lambda _: prior["result"])
            if prior["input"] != row["input"] or prior["id"] != case["id"]:
                raise ValueError(f"fixture mismatch for {path}")
        else:

            def extract(text):
                out = extract_session_v2(
                    build_extractor_model(max_tokens=None),
                    [{"role": "user", "content": text}],
                    extract_mode="document",
                )
                admission = out.get("admission")
                demoted = (
                    admission.get("demoted")
                    if isinstance(admission, dict)
                    else out.get("demoted")
                )
                return {
                    "payload": out.get("payload"),
                    "relations": out.get("relations"),
                    "errors": out.get("errors"),
                    "warnings": out.get("warnings"),
                    "stats": out.get("stats"),
                    "demoted": demoted,
                }

            row = evaluate(case, extract)
            path.write_text(json.dumps(row, indent=2, default=str) + "\n")
        return row

    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        rows = list(pool.map(run, cases))
    for prefix in ("E", "R", "C", "W"):
        group = [r for r in rows if r["id"].startswith(prefix + "-")]
        positive = [r for r in group if _is_scorable_positive(r)]
        print(
            prefix,
            len(group),
            dict(Counter(r["verdict"] for r in group)),
            "positive hits",
            sum(r["verdict"] == "hit" for r in positive),
            "/",
            len(positive),
        )
    from tortoise.pack_registry import declared_relation_predicates

    allowed = declared_relation_predicates()
    if allowed is None:
        print("Relation registry unreadable. The predicate comparison is incomplete.")
    else:
        gaps = Counter(
            _canonical_relation_predicate(r["want"])
            for r in rows
            if r["id"].startswith("R-")
            and r["want"] != "none"
            and _canonical_relation_predicate(r["want"]) not in allowed
        )
        print("expected predicates outside current registry", dict(gaps))
    if args.replay:
        for row in rows:
            print(row["id"], row["verdict"], row["want"], row["observed"])
    costs = [_case_cost(r["result"]) for r in rows]
    total_usd = round(sum((cost for cost, _ in costs), 0.0), 6)
    incomplete_cost = sum(incomplete for _, incomplete in costs)
    if incomplete_cost:
        print(
            "metered USD",
            total_usd,
            f"(incomplete: {incomplete_cost}/{len(rows)} cases unpriced or partial)",
        )
    else:
        print("metered USD", total_usd)
    return int(allowed is None or any(r["verdict"] == "error" for r in rows))


if __name__ == "__main__":
    raise SystemExit(main())
