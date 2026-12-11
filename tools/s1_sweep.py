#!/usr/bin/env python3
"""S1 sweep: run several S1 options against the same gold and rank them (#14936).

WHY THIS EXISTS
---------------
`tools/s1_survival.py` measures ONE narrative. This runs a SET of options and
reports them in one table, because the first single change measured (#14936
comment 7515253218) made the loss WORSE -- a more precise drop list more than
doubled it (0.24 -> 0.52 lost evidence). One option at a time cannot tell you
whether the drop list, its emphasis, or the output budget is the lever.

WHAT IS VARIED, and the discipline
----------------------------------
Each variant changes exactly ONE thing: the reject-rule block inside `S1_TMPL`
(the paragraph beginning "De-emphasize process"), or -- for the cap variants --
`_S1_MAX_TOKENS` alone with the prompt untouched. The rest of the template, the
chunking, the model and the gold are held fixed, so a difference is attributable.

The baseline is main's own wording, unreplaced. Every other variant is measured
against it on the SAME source and the SAME gold rows.

WHAT IT DOES NOT DO
-------------------
Single document, single repeat, by default: this ranks options, it does not
prove a winner. Treat the ordering as a shortlist for a repeated run, not as a
result.
"""
from __future__ import annotations

import sys

# #5128: refuse a <3.12 interpreter before the imports below — a module-level 3.11+-only import would
# fail first (D9 shape). Must be the FIRST statement after the docstring and `__future__`, and
# `tests/test_entry_point_python_guard.py` derives its corpus from `tools/*.py`, so a new tool
# without this guard reds a test in `main` the moment it is staged. This tool landed (#14936/#15666)
# without it and has been reddening `test (b)` since.
if sys.version_info < (3, 12):  # noqa: UP036 — intentional RUNTIME guard
    raise SystemExit(
        f"tools/s1_sweep.py requires Python >= 3.12 (got "
        f"{sys.version_info[0]}.{sys.version_info[1]}) — run it as "
        f"`uv run python tools/s1_sweep.py`"
    )

import argparse
import json
from pathlib import Path

_REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_REPO))
sys.path.insert(0, str(_REPO / "tools"))

import s1_survival as S  # noqa: E402 — sibling tool, reused not copied

#: The reject-rule block as main words it. Every variant replaces THIS text, so
#: all options are measured against the same baseline.
ORIGINAL_RULE = (
    "De-emphasize process — no commit hashes, no test counts, no PR numbers, no\n"
    "review findings, no tool calls, no build steps — unless they DIRECTLY change\n"
    "state or reveal durable belief.\n"
)

#: name -> prompt text that replaces ORIGINAL_RULE. "baseline" keeps it.
VARIANTS: dict[str, str | None] = {
    # control
    "baseline": None,
    # delete the drop rule outright -- does ANY drop instruction cost us items?
    "no_rule": "",
    # keep the artefact stripping, but bias hard toward retention
    "keep_bias": (
        "Strip opaque identifiers only: commit hashes, run ids, timestamps, bare "
        "counters. Everything else is kept — a decision, a rule, a process step, a "
        "constraint, or a cause-effect lesson is preserved in full even when it "
        "mentions an id. WHEN IN DOUBT, KEEP.\n"
    ),
    # state only the allow side; no drop list at all
    "positive_kinds": (
        "Keep, as claims rather than narration: decisions and their reasoning; rules "
        "and constraints; process steps including who does what, in what order and "
        "under what approval; cause-effect lessons from operating the system; roles "
        "and their responsibilities; and the systems a process touches. Most content "
        "is neither; when you find one of these, state it plainly.\n"
    ),
    # an explicit completeness floor with no artefact list
    "completeness_floor": (
        "Preserve EVERY decision, rule, constraint, process step (who does what, in "
        "what order, under what approval), cause-effect lesson and role. Compress "
        "narration only — never the operating content.\n"
    ),
    # narrowest possible strip, with an explicit prohibition on further compression
    "pointer_only": (
        "Remove only opaque identifiers: commit hashes, run ids, timestamps and bare "
        "counters. Do not compress anything else. A decision, rule, process step or "
        "lesson is kept in full even when it mentions an id.\n"
    ),
    # allow side backed by examples that are NOT coding artefacts
    "no_rule_examples": (
        "Keep decisions and their reasoning, rules and constraints, approval and "
        "hand-off steps (who approves what, in what order, above what threshold), "
        "cause-effect lessons, and roles with their responsibilities.\n"
    ),
}


def build_template(variant: str, base: str) -> str:
    """`base` with the reject rule replaced by the variant's text."""
    if ORIGINAL_RULE not in base:
        raise SystemExit(
            "baseline reject rule not found in S1_TMPL — the template has moved. "
            "Update ORIGINAL_RULE in this tool rather than comparing a prompt to itself."
        )
    repl = VARIANTS[variant]
    return base if repl is None else base.replace(ORIGINAL_RULE, repl, 1)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--ladder", required=True, type=Path)
    ap.add_argument("--source", required=True, type=Path)
    ap.add_argument("--only-doc", required=True, help="ladder document these rows came from (S1/S2/S3)")
    ap.add_argument("--threshold", type=float, default=S.DEFAULT_THRESHOLD)
    ap.add_argument("--caps", default="1500", help="comma-separated _S1_MAX_TOKENS values to sweep")
    ap.add_argument("--variants", default=None, help="comma-separated subset of variant names")
    ap.add_argument("--out-dir", type=Path, default=None)
    args = ap.parse_args(argv)

    import tortoise.extractor_v2 as v2

    base_tmpl = v2.S1_TMPL
    rows = [r for r in S.parse_ladder(args.ladder) if r["doc"] == args.only_doc]
    if not rows:
        raise SystemExit(f"no ladder rows belong to {args.only_doc}")
    print(f"gold: {len(rows)} rows from {args.only_doc}", file=sys.stderr)

    names = args.variants.split(",") if args.variants else list(VARIANTS)
    caps = [int(c) for c in args.caps.split(",")]
    out_dir = args.out_dir or (_REPO / ".worktree-report" / "s1-sweep")
    out_dir.mkdir(parents=True, exist_ok=True)

    results = []
    for cap in caps:
        for name in names:
            label = f"{name}" if cap == 1500 else f"{name}@cap{cap}"
            print(f"\n=== {label} ===", file=sys.stderr)
            v2.S1_TMPL = build_template(name, base_tmpl)
            v2._S1_MAX_TOKENS = cap
            try:
                narrative = S._run_s1(args.source, out_dir / f"{label}.narrative.md")
            except Exception as exc:  # one bad variant must not kill the sweep
                print(f"  FAILED: {type(exc).__name__}: {exc}", file=sys.stderr)
                results.append({"variant": label, "error": f"{type(exc).__name__}: {exc}"})
                continue
            res = S.score(rows, narrative, args.threshold)
            res["variant"] = label
            res["cap"] = cap
            res["narrative_chars"] = len(narrative)
            (out_dir / f"{label}.json").write_text(json.dumps(res, indent=2) + "\n")
            results.append(
                {
                    "variant": label,
                    "cap": cap,
                    "narrative_chars": len(narrative),
                    "gated_lost": res["gated"]["lost_evidence"],
                    "gated_kept": f"{res['gated']['survived']}/{res['gated']['total']}",
                    "report_only_lost": res["report_only"]["lost_evidence"],
                    "A_kept": f"{res['by_lane'].get('A', {}).get('survived', 0)}/"
                    f"{res['by_lane'].get('A', {}).get('total', 0)}",
                }
            )
    # restore, so the process leaves no prompt behind
    v2.S1_TMPL = base_tmpl
    v2._S1_MAX_TOKENS = 1500

    ok = [r for r in results if "error" not in r]
    ok.sort(key=lambda r: (r["gated_lost"], r["narrative_chars"]))
    print("\n# S1 option sweep")
    print(f"\nsource: `{args.source.name}` · gold: **{len(rows)} {args.only_doc} rows** · "
          f"threshold {args.threshold}")
    print("\n| option | narrative chars | A/B lost | A/B kept | A kept | C/D/E lost |")
    print("|---|---|---|---|---|---|")
    for r in ok:
        print(f"| **{r['variant']}** | {r['narrative_chars']:,} | {r['gated_lost']} | "
              f"{r['gated_kept']} | {r['A_kept']} | {r['report_only_lost']} |")
    for r in results:
        if "error" in r:
            print(f"| {r['variant']} | — | FAILED | {r['error'][:60]} | — | — |")
    print("\nRanked by A/B lost evidence (lower is better); the baseline row is main's wording.")
    print("\n⚠️ Single document, single repeat: a SHORTLIST, not a result.")

    summary = out_dir / "sweep.json"
    summary.write_text(json.dumps({"results": results, "rows": len(rows)}, indent=2) + "\n")
    print(f"\nartifacts: {out_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
