"""Operating-model probe: does extraction produce the pack's KINDS, CONNECTED? (#14936)

THE END GOAL, stated as a measurement
-------------------------------------
The point of this epic is not "did the summary keep a sentence". It is: **does
extraction produce the right operating model — entities connected per the
installed packs' business logic — from a business document?** A point with no
entity and no relation is a fact in a list, not an operating model.

So this probe measures three things per gold row, not one:
  1. KIND    — was a point emitted whose kind matches the row's declared kind
               (`agent-ops:rule`, `venture:actionItem`, …)? The ladder's 6th
               column is that annotation, so the gold already carries it.
  2. CONTENT — does that point's text match the row (content-word overlap)?
  3. LINKED  — does the emitted point carry entities (`slots`/`about_entities`)
               or participate in an operator? An unlinked point is not connected
               business logic.

ARMS
----
  narrative — S2 over the S1 story (what ships today)
  raw       — S2 over the source split into bounded pieces, all of them
              (the owner's ruling: piece it, discard nothing)

Both arms run the SAME model, the SAME master list and the SAME gold, so the
difference is attributable to the input shape.

WHAT IT DOES NOT DO
-------------------
- It does not assert the pack's business logic is *correct*, only whether the
  emitted graph is connected and typed the way the pack's kinds describe.
- It does not grade relation *semantics* (does `supports` mean what the operator
  says); that needs the typed-edge vocabulary and is a later stage.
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
        f"tools/operating_model_probe.py requires Python >= 3.12 (got "
        f"{sys.version_info[0]}.{sys.version_info[1]}) — run it as "
        f"`uv run python tools/operating_model_probe.py`"
    )

import argparse
import json
from pathlib import Path

_REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_REPO))
sys.path.insert(0, str(_REPO / "tools"))

import s1_survival as S  # noqa: E402


def _points_of(embed_list: dict) -> list[dict]:
    pts = embed_list.get("points") or []
    if isinstance(pts, dict):  # some paths key points by id
        pts = list(pts.values())
    return [p for p in pts if isinstance(p, dict)]


def _is_linked(p: dict) -> bool:
    """A point is 'connected' if it names entities or slots anything."""
    if p.get("about_entities"):
        return True
    slots = p.get("slots") or {}
    return any(slots.get(k) for k in ("subject", "object", "event"))


def score(rows: list[dict], embed_list: dict, threshold: float) -> dict:
    pts = _points_of(embed_list)
    entities = embed_list.get("entities") or []
    operators = embed_list.get("operators") or []

    def kind_of(p: dict) -> str:
        return str(p.get("pointKind") or p.get("kind") or "").strip()

    results = []
    for r in rows:
        best, best_ratio = None, 0.0
        for p in pts:
            text = str(p.get("content") or p.get("name") or "")
            ratio = S.overlap_ratio(r["text"], set(S.content_words(text)))
            if ratio > best_ratio:
                best, best_ratio = p, ratio
        matched = best is not None and best_ratio >= threshold
        gold_kind = (r.get("kind") or "").strip()
        results.append(
            {
                "id": r["id"],
                "lane": r["lane"],
                "gold_kind": gold_kind,
                "matched": matched,
                "overlap": round(best_ratio, 4),
                "kind_match": bool(matched and gold_kind and kind_of(best) == gold_kind),
                "linked": bool(matched and _is_linked(best)),
                "emitted_kind": kind_of(best) if matched else "",
            }
        )

    gated = [x for x in results if x["lane"] in S.GATED_LANES]
    def agg(sel):
        n = len(sel)
        if not n:
            return {}
        return {
            "total": n,
            "matched": sum(1 for x in sel if x["matched"]),
            "kind_match": sum(1 for x in sel if x["kind_match"]),
            "linked": sum(1 for x in sel if x["linked"]),
            "matched_and_linked": sum(1 for x in sel if x["matched"] and x["linked"]),
        }
    return {
        "threshold": threshold,
        "emitted_points": len(pts),
        "emitted_entities": len(entities),
        "emitted_operators": len(operators),
        "gated": agg(gated),
        "all": agg(results),
        "items": results,
    }


def render(arm: str, res: dict, label: str) -> str:
    g, a = res["gated"], res["all"]
    lines = [
        f"# Operating-model probe — {label} — **{arm}**",
        "",
        f"- emitted: **{res['emitted_points']}** points, **{res['emitted_entities']}** entities, "
        f"**{res['emitted_operators']}** operators",
        f"- match threshold: {res['threshold']} content-word overlap",
        "",
        "| population | rows | matched | kind match | linked | matched **and** linked |",
        "|---|---|---|---|---|---|",
        f"| A/B (gated) | {g.get('total')} | {g.get('matched')} | {g.get('kind_match')} | "
        f"{g.get('linked')} | **{g.get('matched_and_linked')}** |",
        f"| all | {a.get('total')} | {a.get('matched')} | {a.get('kind_match')} | "
        f"{a.get('linked')} | {a.get('matched_and_linked')} |",
        "",
        "**`matched and linked` is the end-goal number**: the row was recovered AND carried "
        "entities/relations, i.e. it is connected operating model rather than a bare fact.",
    ]
    return "\n".join(lines) + "\n"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--ladder", required=True, type=Path)
    ap.add_argument("--source", required=True, type=Path)
    ap.add_argument("--only-doc", required=True)
    ap.add_argument("--threshold", type=float, default=S.DEFAULT_THRESHOLD)
    ap.add_argument("--arms", default="narrative,raw")
    ap.add_argument("--piece-chars", type=int, default=6000,
                    help="length bound for the raw arm (chunk_transcript counts EDUs, not chars)")
    ap.add_argument("--out-dir", type=Path, default=_REPO / ".worktree-report" / "om-probe")
    args = ap.parse_args(argv)

    import tortoise.extractor_v2 as v2

    rows = [r for r in S.parse_ladder(args.ladder) if r["doc"] == args.only_doc]
    if not rows:
        raise SystemExit(f"no ladder rows belong to {args.only_doc}")
    master = v2.build_master_list()
    model = S._provider_model()
    args.out_dir.mkdir(parents=True, exist_ok=True)
    results = {}

    for arm in args.arms.split(","):
        print(f"\n=== arm: {arm} ===", file=sys.stderr)
        edus = v2._edus_from_conversation([{"role": "user", "content": args.source.read_text()}])
        if arm == "narrative":
            stories = [v2.run_s1(model, "\n".join(e["text"] for e in c), master=master)
                       for c in v2.chunk_transcript(edus)]
            story = v2.compile_stories(stories)
            embed = v2.run_s2(model, story, master, edus=edus)
        elif arm == "raw":
            # piece it, map EVERY piece, merge the emit lists (owner ruling:
            # discard no portion for length)
            # ⚠️ chunk_transcript counts EDUs, and a document ingested as ONE user
            # turn is ONE EDU -- so it does not split a document at all (measured:
            # an 81,145-char piece went to S2 and its output truncated at 32k
            # tokens). Pieces must be LENGTH-bounded, which is the owner's ruling.
            merged = {"entities": [], "events": [], "points": [], "operators": []}
            full = "\n".join(e["text"] for e in edus)
            size = args.piece_chars
            pieces = [full[i:i + size] for i in range(0, len(full), size)]
            for i, text in enumerate(pieces, 1):
                chunk = [{"index": 0, "role": "user", "text": text}]
                print(f"  raw piece {i}: {len(text)} chars", file=sys.stderr)
                out = v2.run_s2(model, text, master, edus=chunk)
                for k in merged:
                    merged[k].extend(out.get(k) or [])
            embed = merged
        else:
            raise SystemExit(f"unknown arm {arm}")

        res = score(rows, embed, args.threshold)
        res["arm"] = arm
        results[arm] = res
        (args.out_dir / f"{arm}.json").write_text(json.dumps(res, indent=2) + "\n")
        print(render(arm, res, args.source.name))

    (args.out_dir / "probe.json").write_text(json.dumps(results, indent=2) + "\n")
    print(f"\nartifacts: {args.out_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
