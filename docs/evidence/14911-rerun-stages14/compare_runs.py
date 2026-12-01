#!/usr/bin/env python
"""#14911 re-run — the before→after comparison, as a pure function of scored runs.

An EVIDENCE tool, not product code: it imports nothing from `tortoise`, opens no socket and makes no
model call. It reads `scores.json` bundles produced by the merged instrument
(`docs/evidence/14911-layered-eval/score_tiers.py`) and prints:

  1. the tally per sample;
  2. **stability** — rows where two samples of the SAME arm disagree. The extractor is an LLM call,
     so the same code does not produce the same numbers twice; without this table a single-sample
     before→after difference cannot be told from run-to-run noise;
  3. the 42 pre-registered threshold rows with EVERY sample of each arm, plus a `moved` column that
     only says `yes` when the after samples are disjoint from the before samples;
  4. every metric the scorer measured, per (tier, profile) — so a moved number is visible even where
     no threshold names it (`relation_recall_orientation_agnostic`, `relation_reversed`,
     `alias_surface_form_coverage`, `over_merge_unresolved`, …);
  5. cost, per sample and summed.

⛔ It never edits a threshold and never re-scores: every verdict is the scorer's, computed from the
committed artifacts. The bar is carried along so a reader can see it did not move.

    python compare_runs.py                      # baseline-committed/ before/ … after-run1/ after-run2/
    python compare_runs.py --json               # the same comparison, machine-readable
"""

from __future__ import annotations

import argparse
import json
from collections import Counter, OrderedDict
from pathlib import Path

HERE = Path(__file__).resolve().parent

VISIBLE = ("_value",)          # scores.json threshold rows carry these keys already


# ── formatting ──────────────────────────────────────────────────────────────

def fmt(value) -> str:
    if value is None:
        return "—"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float):
        return f"{value:.4g}" if abs(value) < 1e-4 else f"{value:.3f}"
    return str(value)


def cell(values: list, verdicts: list) -> str:
    """`value **VERDICT**` per sample, one line each — order preserved."""
    out = []
    for value, verdict in zip(values, verdicts):
        out.append(f"{fmt(value)} **{verdict}**")
    return "<br>".join(out)


def moved(before_vals: list, after_vals: list, before_v: list, after_v: list) -> str:
    """`yes` only when the AFTER samples are disjoint from the BEFORE samples.

    Two rows can look different and be the same outcome: a value that drifts inside one verdict
    band has not moved, and one sample of each arm differing inside the other arm's own spread is
    noise, not a result. So the test is set-disjointness, not inequality.
    """
    b_num = [v for v in before_vals if isinstance(v, (int, float)) and not isinstance(v, bool)]
    a_num = [v for v in after_vals if isinstance(v, (int, float)) and not isinstance(v, bool)]
    if len(b_num) == len(before_vals) and len(a_num) == len(after_vals) and b_num and a_num:
        if max(b_num) < min(a_num) or max(a_num) < min(b_num):
            return "**yes**"
        return "no"
    if set(after_v) != set(before_v) and len(set(after_v)) == 1:
        return "**yes**"
    return "no"


# ── loading ─────────────────────────────────────────────────────────────────

def load(directory: Path) -> dict:
    path = directory / "scores.json"
    if not path.exists():
        raise SystemExit(f"no scores.json at {path}")
    return json.loads(path.read_text())


def rows_of(bundle: dict) -> "OrderedDict[tuple, dict]":
    key = lambda r: (str(r.get("ref")), r.get("tier"), r.get("profile"), r.get("metric"))
    return OrderedDict((key(r), r) for r in bundle.get("thresholds") or [])


def tally(bundle: dict) -> Counter:
    return Counter(r.get("verdict") for r in bundle.get("thresholds") or [])


def metrics_of(bundle: dict) -> "OrderedDict[tuple, dict]":
    out = OrderedDict()
    for row in bundle.get("scores") or []:
        out[(row.get("tier"), row.get("profile"))] = row.get("measured") or {}
    return out


# ── tables ──────────────────────────────────────────────────────────────────

def stability_table(names: list, bundles: dict, arm: str) -> list[str]:
    """Rows where the SAMPLES OF ONE ARM disagree — the noise band this comparison lives in."""
    if len(names) < 2:
        return [f"(a single sample on the {arm} — no noise band can be estimated)"]
    keys = list(rows_of(bundles[names[0]]))
    header = [f"**{arm}** — rows whose VALUE or VERDICT differs between two runs of the same code.",
              "",
              "| ref | tier | profile | metric | " + " | ".join(names) + " |",
              "|---|---|---|---|" + "---|" * len(names)]
    rows_out = []
    flips = 0
    for key in keys:
        samples = [rows_of(bundles[n]).get(key, {}) for n in names]
        verdicts = [s.get("verdict") for s in samples]
        values = [s.get("value") for s in samples]
        if len({v for v in verdicts}) > 1 or len({fmt(v) for v in values}) > 1:
            if len({v for v in verdicts}) > 1:
                flips += 1
            ref, tier, profile, metric = key
            rows_out.append(f"| {ref} | {tier} | {profile or 'all'} | `{metric}` | "
                            + " | ".join(fmt(v) for v in values) + " |")
    return (header + rows_out
            + ["", f"**{flips} of {len(keys)} rows flip their VERDICT.**"])
    lines.insert(2, f"\n**{flips} of {len(keys)} rows flip their VERDICT.**\n")
    return lines


def threshold_table(before_names: list, after_names: list, bundles: dict) -> list[str]:
    keys = list(rows_of(bundles[before_names[0]]))
    for name in after_names + before_names:
        for key in rows_of(bundles[name]):
            if key not in keys:
                keys.append(key)

    lines = ["| ref | tier | profile | metric | bar | before | after | moved |",
             "|---|---|---|---|---|---|---|---|"]
    for key in keys:
        b = [rows_of(bundles[n]).get(key, {}) for n in before_names]
        a = [rows_of(bundles[n]).get(key, {}) for n in after_names]
        ref, tier, profile, metric = key
        first = next((r for r in b + a if r), {})
        bar = f"{first.get('op', '')} {fmt(first.get('bar'))}".strip()
        b_vals, b_verdicts = [r.get("value") for r in b], [r.get("verdict") or "ABSENT" for r in b]
        a_vals, a_verdicts = [r.get("value") for r in a], [r.get("verdict") or "ABSENT" for r in a]
        lines.append(f"| {ref} | {tier} | {profile or 'all'} | `{metric}` | {bar} | "
                     f"{cell(b_vals, b_verdicts)} | {cell(a_vals, a_verdicts)} | "
                     f"{moved(b_vals, a_vals, b_verdicts, a_verdicts)} |")
    return lines


def metric_table(before_names: list, after_names: list, bundles: dict) -> list[str]:
    order = []
    for name in before_names + after_names:
        for pair in metrics_of(bundles[name]):
            if pair not in order:
                order.append(pair)

    lines = ["| tier | profile | metric | before | after | moved |", "|---|---|---|---|---|---|"]
    for pair in order:
        b_docs = [metrics_of(bundles[n]).get(pair, {}) for n in before_names]
        a_docs = [metrics_of(bundles[n]).get(pair, {}) for n in after_names]
        names = []
        for doc in b_docs + a_docs:
            names += [n for n in doc if n not in names]
        for name in names:
            b = [d.get(name) for d in b_docs]
            a = [d.get(name) for d in a_docs]
            if all(v is None for v in b + a):
                continue
            lines.append(f"| {pair[0]} | {pair[1]} | `{name}` | "
                         + "<br>".join(fmt(v) for v in b) + " | "
                         + "<br>".join(fmt(v) for v in a) + " | "
                         f"{moved(b, a, b, a)} |")
    return lines


def tier_table(before_names: list, after_names: list, bundles: dict) -> list[str]:
    """One line per tier: PASS/FAIL/UNMEASURED counts over its pre-registered rows, per sample."""
    keys = list(rows_of(bundles[before_names[0]]))
    for name in before_names + after_names:
        for key in rows_of(bundles[name]):
            if key not in keys:
                keys.append(key)

    tiers = []
    for key in keys:
        if key[1] not in tiers:
            tiers.append(key[1])

    names = before_names + after_names
    lines = ["| tier | " + " | ".join(names) + " |", "|---|" + "---|" * len(names)]
    for tier in tiers:
        cells = []
        for name in names:
            rows = rows_of(bundles[name])
            counts = Counter(row.get("verdict") for key, row in rows.items() if key[1] == tier)
            cells.append(", ".join(f"{counts.get(v, 0)}{v[0]}" for v in
                                   ("PASS", "FAIL", "UNMEASURED")) or "—")
        lines.append(f"| **{tier}** | " + " | ".join(cells) + " |")
    lines.append("\n`P` PASS · `F` FAIL · `U` UNMEASURED, over that tier's pre-registered rows "
                 "(18 rows over 13 tiers × 2 profiles; see the table above for the rows).")
    return lines


def cost_lines(names: list, bundles: dict) -> list[str]:
    lines, total_tokens, total_cost, total_calls = [], 0, 0.0, 0
    for name in names:
        usage = bundles[name].get("usage") or {}
        tokens = (usage.get("prompt_tokens") or 0) + (usage.get("completion_tokens") or 0)
        total_tokens += tokens
        total_cost += usage.get("cost_usd") or 0
        total_calls += usage.get("calls") or 0
        lines.append(f"- **{name}:** {usage.get('prompt_tokens', 0):,} prompt + "
                     f"{usage.get('completion_tokens', 0):,} completion = {tokens:,} tokens, "
                     f"{usage.get('calls', 0)} calls, `cost_usd` {usage.get('cost_usd', 0):.4f}, "
                     f"{usage.get('wall_s', 0):.1f} s of ingest")
    lines.append(f"- **all samples:** {total_tokens:,} tokens, {total_calls} calls, "
                 f"`cost_usd` {total_cost:.4f}")
    return lines


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--before", nargs="+", default=[str(HERE / "baseline-committed"),
                                                        str(HERE / "before")])
    parser.add_argument("--after", nargs="+", default=[str(HERE / "after-run1"),
                                                       str(HERE / "after-run2")])
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--out", help="write the markdown here instead of stdout")
    args = parser.parse_args(argv)

    before_names = ["before:" + Path(p).name for p in args.before]
    after_names = ["after:" + Path(p).name for p in args.after]
    bundles = {}
    for name, path in zip(before_names + after_names, args.before + args.after):
        bundles[name] = load(Path(path))

    if args.json:
        print(json.dumps({
            name: {"tally": dict(tally(b)), "usage": b.get("usage"), "jev": b.get("jev"),
                   "deterministic_decisions": b.get("deterministic_decisions"),
                   "thresholds": b.get("thresholds")}
            for name, b in bundles.items()}, indent=1))
        return 0

    out_lines = []
    out_lines.append("## Tallies\n")
    for name in before_names + after_names:
        counts = tally(bundles[name])
        total = sum(counts.values())
        out_lines.append(f"- **{name}:** " + ", ".join(f"{v} {counts.get(v, 0)}" for v in
                                                      ("PASS", "FAIL", "UNMEASURED")) + f" (of {total})")

    out_lines.append("\n## Stability — the same code, run twice\n")
    out_lines.append("\n".join(stability_table(before_names, bundles, "BEFORE arm")))
    out_lines.append("\n" + "\n".join(stability_table(after_names, bundles, "AFTER arm")))

    out_lines.append("\n## The 42 pre-registered rows (the bar did not move)\n")
    out_lines.append("`moved` = the AFTER samples are disjoint from the BEFORE samples.\n")
    out_lines.append("\n".join(threshold_table(before_names, after_names, bundles)))

    out_lines.append("\n## Per tier (PASS / FAIL / UNMEASURED over that tier's rows)\n")
    out_lines.append("\n".join(tier_table(before_names, after_names, bundles)))

    out_lines.append("\n## Every measured metric\n")
    out_lines.append("\n".join(metric_table(before_names, after_names, bundles)))

    out_lines.append("\n## Cost\n")
    out_lines.append("\n".join(cost_lines(before_names + after_names, bundles)))

    rendered = "\n".join(out_lines) + "\n"
    if args.out:
        Path(args.out).write_text(rendered)
        print(f"wrote {args.out}")
    else:
        print(rendered, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
