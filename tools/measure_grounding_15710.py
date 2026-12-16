#!/usr/bin/env python
"""``#15710`` — the runnable measurement for raw-source grounding and the
standalone-telemetry boundary.

**What this measures, and why it is offline.** The two mechanisms ``#15710`` adds
to Stage 4 are DETERMINISTIC, so they can be graded against artifacts that
already exist: the recorded ``#14911`` run (``after-run1/``) and the corpus it was
run on (``docs/evidence/14911-layered-eval/corpus/corpus.json``). No graph, no
socket, no model call — every number below is reproducible from committed files.

The recorded run is the **BEFORE** state by construction: it was produced by the
kind-only gate, which admitted every mention whose kind was declared and never
looked at the raw source. Grading those SAME items with the new verifiers gives
the two rates the issue asks for:

* ``ungrounded_entity_rate_before`` — the share of recorded entities that have no
  mention in their own documents. The old gate let **all** of them through, so
  this is the defect rate it could not see.
* ``ungrounded_entity_rate_after`` — 0.0 by construction: the gate now blocks
  them. The interesting safety number is therefore the next one.
* ``entity_false_rejection_rate`` — gold entities the corpus plants that the
  verifier REJECTS. This is the number that must stay at 0; a grounding gate that
  blocks real entities destroys the graph it is protecting.

Quote grounding is measured the same way: each recorded point's ``quote`` is
verified against its tier's raw text, and ``quote_admitted_after`` is what
survives. ``minutiae_leak`` names the corpus's own ``non_entities`` strings that
did land as nodes, and ``standalone_minutiae_points`` counts recorded points the
telemetry boundary would now demote — judged on each point's own TEXT and entity
mentions, with no operator/event context (the recording holds what was WRITTEN,
not the survivors that escaped the gate), so this column is an UPPER BOUND on
that boundary.

The claim layer is where the measured effect is largest (144→53 quotes), and the
``T-cross-*`` tiers — the tiers the issue's second target ("0% loss of legitimate
implicit knowledge") says must be preserved — are almost fully decimated there
(32 of their 44 recorded quotes die; ``T-cross-sentence`` loses all 12). So this
tool reports that layer TWO ways rather than implying the target is met:

* ``claim_false_rejections`` grades the corpus's ``expect.claims`` fixture — a
  legitimate synthesis (assembled across sentences/documents) whose ``quote`` IS
  a real span. The gate must ADMIT it; that is the mechanism property.
* ``quote_ungrounded_texts`` prints the rejected quote verbatim per tier, so
  paraphrase-vs-synthesis is separable by inspection instead of argued.

The target itself is **unmeasured on this corpus**: the recorded run's points
carry no claim-level gold truth, so no number here says "0% of real claims were
lost". Read ``quote_admitted_after`` as a quote-fidelity rate, not as that
target.

Usage::

    uv run python tools/measure_grounding_15710.py            # human table
    uv run python tools/measure_grounding_15710.py --json     # machine record
    uv run python tools/measure_grounding_15710.py --tier T-minutiae

Exit codes: 0 = measured, 1 = an input artifact is missing/unreadable (the
measurement did not run — never a "no problems found" verdict).
"""
from __future__ import annotations

import sys

# #5128: refuse a <3.12 interpreter before the imports below — a module-level
# 3.11+-only import (`from datetime import UTC`) would fail first (D9 shape).
if sys.version_info < (3, 12):  # noqa: UP036 — intentional RUNTIME guard
    raise SystemExit(
        f"tools/measure_grounding_15710.py requires Python >= 3.12 (got "
        f"{sys.version_info[0]}.{sys.version_info[1]}) — run it as "
        f"`uv run python tools/measure_grounding_15710.py`"
    )

import argparse
import json
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tortoise.admission import (  # noqa: E402
    build_raw_source_index,
    is_standalone_minutiae_point,
    verify_entity_in_source,
    verify_quote_in_source,
)

RUN_DIR = REPO_ROOT / "docs/evidence/14911-rerun-stages14/after-run1"
CORPUS = REPO_ROOT / "docs/evidence/14911-layered-eval/corpus/corpus.json"


def _load_corpus() -> dict[str, dict]:
    if not CORPUS.exists():
        raise SystemExit(f"measure_grounding: corpus not found at {CORPUS}")
    data = json.loads(CORPUS.read_text(encoding="utf-8"))
    out: dict[str, dict] = {}
    for tier in data.get("tiers") or ():
        expect = tier.get("expect") or {}
        out[str(tier.get("tier") or "")] = {
            "docs": {
                str(doc.get("doc_id")): [
                    {"role": str(t.get("role") or ""),
                     "text": str(t.get("content") or "")}
                    for t in (doc.get("turns") or ())
                ]
                for doc in (tier.get("docs") or ())
            },
            "gold_entities": [
                str(name)
                for entity in (expect.get("entities") or ())
                for name in (entity.get("names") or ())
            ],
            # #15710: a legitimate IMPLICIT synthesis (cross-sentence /
            # cross-document) whose quote is a real span. The grounding gate
            # must admit it — that is the mechanism property the issue's
            # "0% loss of legitimate implicit knowledge" target names.
            "gold_claims": [
                {"text": str(claim.get("text") or ""),
                 "quote": str(claim.get("quote") or "")}
                for claim in (expect.get("claims") or ())
                if isinstance(claim, dict)
            ],
            "non_entities": [str(s) for s in (expect.get("non_entities") or ())],
        }
    return out


def _tier_files() -> list[Path]:
    if not RUN_DIR.is_dir():
        raise SystemExit(f"measure_grounding: recorded run not found at {RUN_DIR}")
    files = sorted(RUN_DIR.glob("tier-*.json"))
    if not files:
        raise SystemExit(f"measure_grounding: no tier-*.json under {RUN_DIR}")
    return files


def _raw_index_for(docs: dict[str, list[dict]], doc_ids: list[str]):
    """One index over the tier's documents.

    Tier-scoped on purpose: an entity grounded in a SIBLING document of the same
    tier is still grounded (the candidate set is the tier's own input), while an
    entity that appears nowhere in the tier is a phantom.
    """
    edus: list[dict] = []
    for doc_id in doc_ids:
        for turn in docs.get(doc_id) or ():
            edus.append(turn)
    if not edus:
        return None
    return build_raw_source_index(edus)


def _as_admission_point(content: object, props: dict, row: dict) -> dict:
    """The RECORDED point row, in the shape ``is_standalone_minutiae_point`` reads.

    ⛔ A recorded point carries ``id``/``kind``/``text``/``props`` — NOT
    ``content``/``name``, which is what the boundary reads. Passed the row as-is,
    the function normalizes ``""`` and returns ``False`` at its first line, so the
    ``minutiae Points`` column was structurally 0 for every tier and would print
    the same 0 with the boundary stubbed out (`#15747` review, P2).

    ⛔ NO operator/event context is passed: the recording holds what was WRITTEN,
    not the survivors that escaped the gate, so each point is judged ALONE. Hatch
    (a) and hatch (c) can only ever turn a ``True`` into a ``False``, so this
    column is an UPPER BOUND on standalone telemetry — the pipeline demotes no
    more than this, and may demote less.
    """
    about = props.get("about_entities") if isinstance(props, dict) else None
    return {
        "content": str(content or ""),
        "about_entities": list(about or (row.get("about_entities") or ())),
    }


def _measure_tier(path: Path, corpus: dict[str, dict]) -> dict:
    tier_record = json.loads(path.read_text(encoding="utf-8"))
    tier = str(tier_record.get("tier") or "")
    profile = str(tier_record.get("profile") or "")
    doc_ids = [str(d) for d in (tier_record.get("docs") or ())]
    corpus_tier = corpus.get(tier) or {}
    docs = corpus_tier.get("docs") or {}
    gold = corpus_tier.get("gold_entities") or []
    gold_claims = corpus_tier.get("gold_claims") or []
    non_entities = corpus_tier.get("non_entities") or []

    index = _raw_index_for(docs, doc_ids)

    # ── entities ───────────────────────────────────────────────────────────
    entities = [e for e in (tier_record.get("entities") or ())
                if isinstance(e, dict)]
    entity_names = [str(e.get("name") or "") for e in entities
                    if str(e.get("name") or "").strip()]
    ungrounded_entities = [n for n in entity_names
                           if not verify_entity_in_source(n, index)[0]]
    gold_rejected = [n for n in gold if not verify_entity_in_source(n, index)[0]]
    minutiae_entities = [n for n in entity_names
                         if n.casefold() in {m.casefold() for m in non_entities}]
    # ── claims (gold implicit synthesis) ──────────────────────────────────
    claim_rejected = [c["text"] for c in gold_claims
                      if not verify_quote_in_source(
                          c.get("quote"), c.get("text"), index)[0]]

    # ── points ─────────────────────────────────────────────────────────────
    points: list[dict] = []
    for receipt in (tier_record.get("receipts") or ()):
        result = (receipt or {}).get("result") or {}
        for point in (result.get("points") or ()):
            if isinstance(point, dict):
                points.append(point)
    quote_admitted = 0
    quote_rejected: list[str] = []
    quote_rejected_pairs: list[dict] = []
    standalone_minutiae_points = 0
    for point in points:
        props = point.get("props") or {}
        quote = props.get("quote")
        content = point.get("text") or point.get("content")
        ok, _reason = verify_quote_in_source(quote, content, index)
        if ok:
            quote_admitted += 1
        else:
            quote_rejected.append(str(content or "")[:80])
            # The quote ITSELF, verbatim, so paraphrase-vs-synthesis is decided
            # by inspection and not by an aggregate.
            quote_rejected_pairs.append({
                "text": str(content or "")[:160],
                "quote": str(quote or "")[:240]})
        if is_standalone_minutiae_point(
                _as_admission_point(content, props, point)):
            standalone_minutiae_points += 1

    n_entities = len(entity_names)
    n_points = len(points)
    return {
        "tier": tier,
        "profile": profile,
        "docs": doc_ids,
        "entities": n_entities,
        "ungrounded_entities_before": len(ungrounded_entities),
        "ungrounded_entity_rate_before": (
            len(ungrounded_entities) / n_entities if n_entities else 0.0),
        "ungrounded_entity_rate_after": 0.0,
        "ungrounded_entity_names": ungrounded_entities[:20],
        "gold_entities": len(gold),
        "entity_false_rejections": len(gold_rejected),
        "entity_false_rejection_rate": (
            len(gold_rejected) / len(gold) if gold else 0.0),
        "entity_false_rejection_names": gold_rejected[:20],
        "minutiae_entities_leaked": len(minutiae_entities),
        "minutiae_entity_names": minutiae_entities[:20],
        "gold_claims": len(gold_claims),
        "claim_false_rejections": len(claim_rejected),
        "claim_false_rejection_rate": (
            len(claim_rejected) / len(gold_claims) if gold_claims else 0.0),
        "claim_false_rejection_names": claim_rejected[:20],
        "points": n_points,
        "quote_admitted_before": n_points,   # the old gate never checked a quote
        "quote_admitted_after": quote_admitted,
        "quote_ungrounded": len(quote_rejected),
        "quote_ungrounded_rate_after": (
            len(quote_rejected) / n_points if n_points else 0.0),
        "quote_ungrounded_texts": quote_rejected_pairs,
        "standalone_minutiae_points": standalone_minutiae_points,
        "minutiae_point_leak_rate_before": (
            standalone_minutiae_points / n_points if n_points else 0.0),
        "minutiae_point_leak_rate_after": 0.0,
    }


def _render(rows: list[dict]) -> str:
    lines = [
        "# #15710 — raw-source grounding & telemetry boundary, measured offline",
        "",
        "bounded by: docs/evidence/14911-rerun-stages14/after-run1 "
        "(recorded, kind-only gate) × docs/evidence/14911-layered-eval/corpus",
        "",
        "| tier | profile | entities | ungrounded BEFORE | after | gold | "
        "false-reject | minutiae leaked | points | quotes admitted "
        "BEFORE→AFTER | minutiae Points | gold claims | claim false-reject |",
        "|---|---|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    totals = {
        "entities": 0, "ungrounded": 0, "gold": 0, "false_reject": 0,
        "minutiae_entities": 0, "points": 0, "quote_before": 0,
        "quote_after": 0, "minutiae_points": 0, "claims": 0,
        "claim_false_reject": 0,
    }
    def _pct(n: int, d: int) -> str:
        """A 0/0 denominator is UNMEASURED, never `0.000`.

        ⛔ Printing `0` over an empty population is the false green this
        measurement exists to avoid: `T-minutiae` recorded no points at all, so
        its leak rate has no denominator and must not read as "checked, clean".
        """
        return f"{n / d:.3f}" if d else "n/a"

    for row in rows:
        totals["entities"] += row["entities"]
        totals["ungrounded"] += row["ungrounded_entities_before"]
        totals["gold"] += row["gold_entities"]
        totals["false_reject"] += row["entity_false_rejections"]
        totals["minutiae_entities"] += row["minutiae_entities_leaked"]
        totals["points"] += row["points"]
        totals["quote_before"] += row["quote_admitted_before"]
        totals["quote_after"] += row["quote_admitted_after"]
        totals["minutiae_points"] += row["standalone_minutiae_points"]
        totals["claims"] += row["gold_claims"]
        totals["claim_false_reject"] += row["claim_false_rejections"]
        lines.append(
            f"| {row['tier']} | {row['profile'] or '—'} | {row['entities']} | "
            f"{row['ungrounded_entities_before']} "
            f"({_pct(row['ungrounded_entities_before'], row['entities'])}) | "
            f"{_pct(0, row['entities'])} | "
            f"{row['gold_entities']} | {row['entity_false_rejections']} "
            f"({_pct(row['entity_false_rejections'], row['gold_entities'])}) | "
            f"{row['minutiae_entities_leaked']} | {row['points']} | "
            f"{row['quote_admitted_before']}→{row['quote_admitted_after']} | "
            f"{row['standalone_minutiae_points']} | "
            f"{row['gold_claims']} | {row['claim_false_rejections']} "
            f"({_pct(row['claim_false_rejections'], row['gold_claims'])}) |")
    if totals["entities"] or totals["points"] or totals["claims"]:
        lines.append(
            f"| **TOTAL** | | {totals['entities']} | {totals['ungrounded']} | "
            f"0 | {totals['gold']} | {totals['false_reject']} | "
            f"{totals['minutiae_entities']} | {totals['points']} | "
            f"{totals['quote_before']}→{totals['quote_after']} | "
            f"{totals['minutiae_points']} | {totals['claims']} | "
            f"{totals['claim_false_reject']} "
            f"({_pct(totals['claim_false_reject'], totals['claims'])}) |")
    rejected_pairs = [
        (row["tier"], pair)
        for row in rows
        for pair in (row.get("quote_ungrounded_texts") or ())
    ]
    if rejected_pairs:
        lines += [
            "",
            "## Every rejected quote, verbatim (paraphrase vs synthesis)",
            "",
            "A quote here is REJECTED because it is not a span of the tier's own",
            "documents. Read them and the COST is visible, not explained away: a light",
            "rewrite / narrative preamble (\"We believed X; the session clarified",
            "Y\") is a PARAPHRASE, but a resolved pronoun around a real span (e.g. a",
            "`T-cross-sentence` quote that says `inside Tortoise` where the doc says",
            "`inside it`) is a LEGITIMATE cross-sentence synthesis that THIS gate",
            "rejects. So this list is evidence of the gate's price, not an",
            "exoneration: the `claim false-reject` column proves only that a",
            "REAL-SPAN synthesis is admitted.",
            "",
        ]
        for tier, pair in rejected_pairs:
            lines.append(f"* **{tier}**")
            lines.append(f"  - claim: {pair['text']}")
            lines.append(f"  - quote: {pair['quote']}")
    lines += [
        "",
        "`n/a` means the population is EMPTY, so the rate has no denominator — it is",
        "not a measured zero. `T-minutiae` is that case: the recorded run minted no",
        "points there at all (`admission_applied: false`, the defect this change",
        "fixes), so its leak rate is unmeasured on this corpus and is reported as",
        "such rather than as a clean 0.",
        "",
        "Reading it:",
        "",
        "* **ungrounded BEFORE** is the share of recorded entities with no "
        "mention in their own tier's documents — the defect the kind-only gate "
        "could not see (it admitted every declared kind unconditionally).",
        "* **after** is 0.0 by construction (the gate blocks them). The number "
        "that must stay at 0 is **false-reject**: gold entities the corpus "
        "plants that the verifier refuses.",
        "* **quotes BEFORE→AFTER**: the old gate never verified a quote, so every "
        "recorded one was admitted; the AFTER column is how many survive "
        "grounding against the raw text.",
        "* **minutiae Points** are recorded claims the telemetry boundary would "
        "now demote. They were minted as nodes by the old gate.",
        "* **claim false-reject** is the MECHANISM arm: a corpus-planted implicit "
        "synthesis (cross-sentence / cross-document) whose quote IS a real span. "
        "It must stay at 0 — a legitimate claim assembled across sentences must "
        "survive grounding.",
        "",
        "⛔ **The issue's second target — \"0% loss of legitimate implicit "
        "knowledge\" — is UNMEASURED on this corpus, not satisfied.** The recorded "
        "run carries no claim-level gold truth: the corpus plants `entities`, "
        "`relations` and `nand_ground_truth`, and `claims` was added by #15710 as "
        "a mechanism fixture, not as a claim-preservation census. `quotes "
        "BEFORE→AFTER` is a QUOTE-FIDELITY rate over recorded quotes; it cannot "
        "report how many real claims were lost, only how many recorded quotes are "
        "spans. Measuring the target needs a claim-level gold set for the run.",
    ]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Measure #15710 grounding + telemetry boundary, offline.")
    parser.add_argument("--tier", default=None,
                        help="only this tier (e.g. T-minutiae)")
    parser.add_argument("--json", action="store_true",
                        help="emit the machine record instead of the table")
    args = parser.parse_args(argv)

    corpus = _load_corpus()
    rows = []
    for path in _tier_files():
        record = _measure_tier(path, corpus)
        if args.tier and record["tier"].casefold() != args.tier.casefold():
            continue
        rows.append(record)
    if not rows:
        print(f"measure_grounding: no tier matched {args.tier!r}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps({"tiers": rows}, indent=2, sort_keys=True))
    else:
        print(_render(rows))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
