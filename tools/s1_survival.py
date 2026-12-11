#!/usr/bin/env python3
"""S1-survival: did the summariser keep the items we care about? (#14936)

WHAT THIS MEASURES, and why it is the missing instrument
-------------------------------------------------------
The extraction pipeline summarises a source in S1 and the later stages (mapping,
merge) read that narrative instead of the source. So an item the summary drops
cannot be recovered downstream. Until now nothing measured that: the write-path
eval (`ax_write_eval`) scores a *written graph*, and the LongMemEval runner
scores *chat QA*. Neither can answer "what did the SUMMARY keep?" -- which is the
causal link in #14936.

This tool answers exactly that, and only that:

  score --ladder <ladder.md> --narrative <narrative.txt>
      No model call. Compare an existing S1 narrative against the hand-classified
      gold and report, per item, whether it survived.

  run --ladder <ladder.md> --source <document.txt>
      Run S1 over the source (chunked the way the pipeline chunks it), stitch the
      narrative, then score it. Needs a provider key.

GOLD IS THE LADDER, on purpose
------------------------------
`docs/evidence/14936/granularity-ladder.md` is already a 150-row hand-classified
gold (lane A-E, family, kind). Reusing it honours #14936's "do not mint a fifth
gold format" rule. Each row is one expected item.

MATCHING IS DELIBERATELY DUMB
-----------------------------
Content-word overlap with a threshold, and the ratio is reported for every item so
a human can audit a verdict. A clever matcher would hide the very failure being
measured -- the same reasoning `ax_write_eval` records for its own matcher.

WHAT IT DOES NOT DO
-------------------
- It does not measure S2 or S4. Per-item survival at those stages is the next
  stage of #14936's evaluation design (§4 of
  docs/plans/2026-12-07-issue-14936-eval-design.md). This covers S1 only, so a
  "lost" verdict here is unambiguous: the summary did not carry it.
- It does not judge whether an item *should* be durable. The lane column is the
  human judgement; this tool only reports survival by lane.
- It is not a regression gate. Crowd boundaries (lane C) are reported, never
  gated: 39 of the 42 C rows are explicit "boundary --" judgement calls where a
  human could not decide, so gating on them would gate on ambiguity.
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
        f"tools/s1_survival.py requires Python >= 3.12 (got "
        f"{sys.version_info[0]}.{sys.version_info[1]}) — run it as "
        f"`uv run python tools/s1_survival.py`"
    )

import argparse
import json
import re
from pathlib import Path

#: content words ignored by the overlap matcher
STOP = frozenset(
    [
        "a", "an", "the", "and", "or", "but", "if", "then",
        "than", "that", "this", "these", "those", "of", "in", "on",
        "at", "to", "for", "from", "by", "with", "without", "as",
        "is", "are", "was", "were", "be", "been", "being", "it",
        "its", "their", "our", "we", "you", "they", "he", "she",
        "them", "his", "her", "not", "no", "nor", "so", "such",
        "only", "just", "also", "which", "who", "whom", "whose", "what",
        "when", "where", "why", "how", "all", "any", "both", "each",
        "few", "more", "most", "other", "some", "own", "same", "very",
        "can", "will", "would", "could", "should", "may", "might", "must",
        "do", "does", "did", "done", "have", "has", "had", "having",
        "i", "me", "my", "mine", "us",
    ]
)

#: default overlap ratio at which an item counts as SURVIVED
DEFAULT_THRESHOLD = 0.45

#: lanes that are a hard gate in the evaluation design (must not be lost)
GATED_LANES = frozenset("AB")
#: lanes reported but never gated (ambiguity / clear-drop measurement)
REPORT_ONLY_LANES = frozenset("CDE")


def content_words(text: str) -> list[str]:
    """Lowercased alphabetic tokens minus stopwords. Numbers are dropped: the
    reject rule under test is about ids, counts and hashes, so a surviving digit
    must not be what makes an item count as kept."""
    return [w for w in re.findall(r"[a-z][a-z'\-]+", (text or "").lower()) if w not in STOP]


def overlap_ratio(item_text: str, narrative_words: set[str]) -> float:
    """Fraction of the item's content words that appear in the narrative.

    Denominator is the ITEM's words, not the narrative's: we are asking "how much
    of this expected fact made it", not "how much of the narrative is this fact".
    """
    words = content_words(item_text)
    if not words:
        return 0.0
    return sum(1 for w in words if w in narrative_words) / len(words)


def parse_ladder(path: Path) -> list[dict]:
    """Read the classified ladder table into rows.

    The table's columns are: # | source § | item text | lane | family | kind.
    Rows whose first cell is not an integer (header, separator, prose in a cell)
    are skipped, which is what makes this robust to the file's surrounding prose.
    """
    rows: list[dict] = []
    for line in path.read_text().splitlines():
        if not line.lstrip().startswith("|"):
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) != 6 or not cells[0].isdigit():
            continue
        # the ladder is built from THREE sources; a row's own location cell
        # names which one ("S1 §2", "S2 §3", "P1a · S1 §2"). Scoring one
        # document's narrative against another document's rows is meaningless,
        # so every row carries its document id and the scorer can filter.
        loc = cells[1]
        m = re.search(r"\bS(\d)\b", loc)
        rows.append(
            {
                "id": int(cells[0]),
                "doc": f"S{m.group(1)}" if m else "",
                "location": loc,
                "text": cells[2],
                "lane": cells[3],
                "family": cells[4],
                "kind": cells[5],
            }
        )
    if not rows:
        raise SystemExit(f"no classified rows parsed from {path} — wrong file?")
    return rows


def score(rows: list[dict], narrative: str, threshold: float) -> dict:
    """Per-item survival plus an aggregate that separates gated from report-only."""
    words = set(content_words(narrative))
    items = []
    for r in rows:
        ratio = overlap_ratio(r["text"], words)
        items.append({**r, "overlap": round(ratio, 4), "survived": ratio >= threshold})

    def tally(lanes: str) -> dict:
        sel = [i for i in items if i["lane"] in lanes]
        kept = sum(1 for i in sel if i["survived"])
        return {
            "total": len(sel),
            "survived": kept,
            "lost": len(sel) - kept,
            "lost_evidence": round(1 - kept / len(sel), 4) if sel else None,
        }

    return {
        "threshold": threshold,
        "narrative_chars": len(narrative),
        "narrative_content_words": len(words),
        "gated": tally(GATED_LANES),
        "report_only": tally(REPORT_ONLY_LANES),
        "overall": {
            "total": len(items),
            "survived": sum(1 for i in items if i["survived"]),
        },
        "by_lane": {
            lane: {
                "total": len([i for i in items if i["lane"] == lane]),
                "survived": len([i for i in items if i["lane"] == lane and i["survived"]]),
            }
            for lane in sorted({i["lane"] for i in items})
        },
        # the audit list: everything lost, in ladder order, so a human can read
        # the failure rather than the summary of it
        "lost_items": [
            {"id": i["id"], "lane": i["lane"], "overlap": i["overlap"],
             "family": i["family"], "text": i["text"][:200]}
            for i in items if not i["survived"]
        ],
        "items": items,
    }


def render_markdown(result: dict, source_label: str) -> str:
    g, r, o = result["gated"], result["report_only"], result["overall"]
    lines = [
        f"# S1 survival — {source_label}",
        "",
        "",
        f"- narrative: **{result['narrative_chars']:,} chars**, "
        f"**{result['narrative_content_words']:,}** content words",
        f"- match threshold: **{result['threshold']}** content-word overlap",
        "",
        "| population | items | survived | lost | lost evidence | gated? |",
        "|---|---|---|---|---|---|",
        f"| **A/B — must not be lost** | {g['total']} | {g['survived']} | {g['lost']} | "
        f"**{g['lost_evidence']}** | **yes** |",
        f"| C/D/E — reported only | {r['total']} | {r['survived']} | {r['lost']} | "
        f"{r['lost_evidence']} | no |",
        f"| all | {o['total']} | {o['survived']} | {o['total'] - o['survived']} | "
        f"{round(1 - o['survived'] / o['total'], 4)} | — |",
        "",
        "## By lane",
        "",
        "| lane | items | survived |",
        "|---|---|---|",
    ]
    for lane, v in result["by_lane"].items():
        lines.append(f"| {lane} | {v['total']} | {v['survived']} |")
    if result["lost_items"]:
        lines += ["", "## Lost items (the audit list)", "",
                  "| # | lane | overlap | family |", "|---|---|---|---|"]
        for it in result["lost_items"]:
            lines.append(
                f"| {it['id']} | {it['lane']} | {it['overlap']} | {it['family'][:110]} |"
            )
    return "\n".join(lines) + "\n"



#: The S1 reject rule as it reads BEFORE #14936's rewording. Kept here so the
#: before/after comparison is a FLAG on one instrument rather than a file swap:
#: two runs against two checkouts measure the checkout as much as the prompt.
#: ⛔ #15666 review P2-2 — this is the template's text BYTE FOR BYTE, including
#: the em dashes and the trailing blank line. It used to spell them `--`, so a
#: `in S1_TMPL` test could never match (the template uses `—`) and, once the
#: reword lands, the flag would have restored a prompt that never existed.
LEGACY_REJECT_RULE = """De-emphasize process — no commit hashes, no test counts, no PR numbers, no
review findings, no tool calls, no build steps — unless they DIRECTLY change
state or reveal durable belief.

"""

#: markers that bracket the reworded block inside ``S1_TMPL``
_REWORDED_START = "Drop the ephemeral RECORD of an event"
_REWORDED_END = 'or "process".'


def legacy_s1_template() -> str:
    """``S1_TMPL`` with the OLD reject rule restored, in memory only.

    ⛔ #15666 review P2-2 — the flag can only work once the REWORD IS SHIPPED,
    and it is not: the #14936 reject-rule reword was never merged (issue comment
    7515253218, *"The ``S1_TMPL`` reword — NOT shipped"*), so ``S1_TMPL`` still
    carries :data:`LEGACY_REJECT_RULE` verbatim and there is nothing to revert.
    The old diagnostic said *"the template has moved; update the markers"*,
    which sent the reader to re-pin two markers against a template that never
    moved — the wrong correction, for a state this function can DETECT rather
    than guess at.

    Refuses loudly in every case: a silent fallback would make a before/after
    comparison measure a prompt against itself.
    """
    from tortoise.extractor_v2 import S1_TMPL

    if LEGACY_REJECT_RULE in S1_TMPL:
        raise SystemExit(
            "cannot build the legacy prompt: S1_TMPL still carries the OLD "
            "reject rule verbatim — the #14936 reword was NEVER SHIPPED "
            "(issue comment 7515253218), so there is nothing to revert and "
            "`--legacy-prompt` would compare the live template to itself. "
            "Drop the flag; it becomes usable once the reword has landed."
        )
    start = S1_TMPL.find(_REWORDED_START)
    if start < 0:
        raise SystemExit(
            "cannot build the legacy prompt: the reworded reject rule is not in "
            "S1_TMPL. The template has moved; update the markers in this tool "
            "rather than silently comparing a prompt to itself."
        )
    end = S1_TMPL.find(_REWORDED_END, start)
    if end < 0:
        raise SystemExit("cannot find the end of the reworded reject rule in S1_TMPL")
    return S1_TMPL[:start] + LEGACY_REJECT_RULE + S1_TMPL[end + len(_REWORDED_END):]


def _run_s1(source_path: Path, narrative_out: Path | None, legacy: bool = False) -> str:
    """Run the real S1 over the source, chunked as the pipeline chunks it."""
    import tortoise.extractor_v2 as _v2
    if legacy:
        _v2.S1_TMPL = legacy_s1_template()
    # heavy import, CLI only
    from tortoise.extractor_v2 import (
        _edus_from_conversation,
        build_master_list,
        chunk_transcript,
        compile_stories,
        run_s1,
    )

    text = source_path.read_text()
    # one document = one user turn; the pipeline's own EDU builder does the rest
    edus = _edus_from_conversation([{"role": "user", "content": text}])
    if not edus:
        raise SystemExit("no EDUs produced from the source — nothing to summarise")

    model = _provider_model()
    stories = []
    for i, chunk in enumerate(chunk_transcript(edus), 1):
        story = run_s1(model, "\n".join(e["text"] for e in chunk),
                       master=build_master_list())
        stories.append(story)
        print(f"  S1 chunk {i}: {len(story)} chars", file=sys.stderr)
    narrative = compile_stories(stories)
    if narrative_out:
        narrative_out.write_text(narrative)
    return narrative


def _provider_model():
    """The provider model, resolved the same way the cost tool resolves it."""
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from tools.extractor_cost_measure import _build_model

    return _build_model()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("score", help="score an existing narrative (no model call)")
    s.add_argument("--ladder", required=True, type=Path)
    s.add_argument("--narrative", required=True, type=Path)
    s.add_argument("--threshold", type=float, default=DEFAULT_THRESHOLD)
    s.add_argument("--only-doc", default=None,
                   help="score only the rows drawn from this ladder document (S1/S2/S3)")
    s.add_argument("--json-out", type=Path)
    s.add_argument("--md-out", type=Path)

    r = sub.add_parser("run", help="run S1 over a source, then score it (needs a provider key)")
    r.add_argument("--ladder", required=True, type=Path)
    r.add_argument("--source", required=True, type=Path)
    r.add_argument("--threshold", type=float, default=DEFAULT_THRESHOLD)
    r.add_argument("--legacy-prompt", action="store_true",
                   help="restore the PRE-#14936 reject rule in memory (before/after A/B)")
    r.add_argument("--only-doc", default=None,
                   help="score only the rows drawn from this ladder document (S1/S2/S3)")
    r.add_argument("--narrative-out", type=Path)
    r.add_argument("--json-out", type=Path)
    r.add_argument("--md-out", type=Path)

    args = ap.parse_args(argv)
    rows = parse_ladder(args.ladder)
    if args.only_doc:
        rows = [r for r in rows if r['doc'] == args.only_doc]
        if not rows:
            raise SystemExit(f"no ladder rows belong to {args.only_doc}")
        print(f"scoring {len(rows)} rows drawn from {args.only_doc}", file=sys.stderr)

    if args.cmd == "score":
        narrative = args.narrative.read_text()
        label = args.narrative.name
    else:
        narrative = _run_s1(args.source, args.narrative_out, legacy=args.legacy_prompt)
        label = args.source.name

    result = score(rows, narrative, args.threshold)
    result["source"] = label

    md = render_markdown(result, label)
    if args.md_out:
        args.md_out.write_text(md)
    if args.json_out:
        args.json_out.write_text(json.dumps(result, indent=2) + "\n")
    print(md)

    # exit code 0 always: this is a measurement, not a gate. A gate belongs in
    # the caller (see §7 of the eval design), not in the instrument.
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
