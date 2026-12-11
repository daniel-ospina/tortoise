"""Does the shipped two-stage kind path fix the 0-kind-match measurement? (#14936)

THE QUESTION
------------
Measured: the verbose path (26 pack kinds in the S2 prompt) labels every recovered
point `statement`; the two-stage path (`TORTOISE_CLASSIFY_LATER=1`) strips the
kinds from the prompt and every point comes back `unclassified`. So in BOTH paths
the declared kind is never selected -- but the two-stage path is supposed to hand
selection to `KindClassifier` (kNN + optional LLM adjudication) afterwards.

This tool completes that second stage and scores it, which is the only way to tell
"the two-stage design works and the first probe measured half of it" from
"the two-stage design does not work either".

WHAT IT DOES
------------
  1. S1 over the source (chunked), compile_stories.
  2. S2 with kinds stripped -> points, mostly `unclassified`.
  3. `_default_kind_classifier(model).classify_items(...)` -> an assigned kind per
     point, with the mode it came from (knn / rerank / llm).
  4. Score against the ladder's own kind column, backticks stripped.

WHAT IT DOES NOT DO
-------------------
It does not prove the assigned kind is *right for the domain* -- it measures
agreement with the gold annotation, which is a human's judgement. And it scores
only the points that matched a gold row, so a classifier that is accurate but
produces nothing is not rewarded.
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
        f"tools/kind_arm.py requires Python >= 3.12 (got "
        f"{sys.version_info[0]}.{sys.version_info[1]}) — run it as "
        f"`uv run python tools/kind_arm.py`"
    )

import argparse
import collections
import json
import re
from pathlib import Path

_REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_REPO))
sys.path.insert(0, str(_REPO / "tools"))

import s1_survival as S  # noqa: E402


def norm_kind(k: str) -> str:
    """The ladder writes kinds markdown-quoted (`agent-ops:rule`); strip that."""
    return re.sub(r"[`'\"]", "", (k or "").strip())


def _points(embed_list: dict) -> list[dict]:
    pts = embed_list.get("points") or []
    if isinstance(pts, dict):
        pts = list(pts.values())
    return [p for p in pts if isinstance(p, dict)]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--ladder", required=True, type=Path)
    ap.add_argument("--source", required=True, type=Path)
    ap.add_argument("--only-doc", required=True)
    ap.add_argument("--threshold", type=float, default=S.DEFAULT_THRESHOLD)
    ap.add_argument("--out", type=Path, default=None)
    ap.add_argument("--force-adjudication", action="store_true",
                    help="raise the kNN margin gate to 1.0 so EVERY item reaches the LLM tail")
    args = ap.parse_args(argv)

    import os

    os.environ.setdefault("TORTOISE_CLASSIFY_LATER", "1")

    import tortoise.extractor_v2 as v2

    rows = [r for r in S.parse_ladder(args.ladder) if r["doc"] == args.only_doc]
    master = v2.build_master_list()
    model = S._provider_model()

    edus = v2._edus_from_conversation([{"role": "user", "content": args.source.read_text()}])
    stories = [v2.run_s1(model, "\n".join(e["text"] for e in c), master=master)
               for c in v2.chunk_transcript(edus)]
    story = v2.compile_stories(stories)
    print(f"story: {len(story)} chars", file=sys.stderr)
    embed = v2.run_s2(model, story, master, edus=edus)
    pts = _points(embed)
    print(f"points: {len(pts)}", file=sys.stderr)

    # ---- the second stage, which is the whole point of this tool
    items = [
        {"id": str(i), "type": "point",
         "text": str(p.get("content") or p.get("name") or "")}
        for i, p in enumerate(pts)
    ]
    if args.force_adjudication:
        # the measured gate is ; a margin of 1.0 can
        # never be cleared, so every item is adjudicated by the model instead of
        # settled by kNN. This tests whether the tail CAN fix the collapse at all.
        from tortoise.kind_classifier import KindClassifier
        clf = KindClassifier(model=model, installed_namespaces=None, margin=1.0,
                             tail_decider=v2._s2_seam_tail_decider())
    else:
        clf = v2._default_kind_classifier(model)
    out = clf.classify_items(items)
    assigns = out.get("assignments") or {}
    stats = out.get("stats") or {}
    print(f"classifier stats: {json.dumps(stats)[:300]}", file=sys.stderr)

    # ---- score: matched gold rows, and the kind finally assigned to them
    scored = []
    for r in rows:
        best_i, best_ratio = None, 0.0
        for i, p in enumerate(pts):
            text = str(p.get("content") or p.get("name") or "")
            ratio = S.overlap_ratio(r["text"], set(S.content_words(text)))
            if ratio > best_ratio:
                best_i, best_ratio = i, ratio
        matched = best_i is not None and best_ratio >= args.threshold
        assigned = (assigns.get(str(best_i)) or {}) if matched else {}
        scored.append({
            "id": r["id"], "lane": r["lane"],
            "gold_kind": norm_kind(r["kind"]),
            "matched": matched, "overlap": round(best_ratio, 4),
            "assigned_kind": norm_kind(assigned.get("kind", "")),
            "mode": assigned.get("mode", ""),
            "kind_match": bool(matched and norm_kind(assigned.get("kind", "")) == norm_kind(r["kind"])),
        })

    gated = [x for x in scored if x["lane"] in S.GATED_LANES]

    def agg(sel):
        n = len(sel)
        return {
            "total": n,
            "matched": sum(1 for x in sel if x["matched"]),
            "kind_match": sum(1 for x in sel if x["kind_match"]),
            "assigned_nonempty": sum(1 for x in sel if x["matched"] and x["assigned_kind"]),
        }

    res = {
        "emitted_points": len(pts),
        "classifier_stats": stats,
        "gated": agg(gated),
        "all": agg(scored),
        "assigned_kind_counts": dict(collections.Counter(
            x["assigned_kind"] for x in scored if x["matched"])),
        "mode_counts": dict(collections.Counter(
            x["mode"] for x in scored if x["matched"])),
        "items": scored,
    }
    if args.out:
        args.out.write_text(json.dumps(res, indent=2) + "\n")

    g, a = res["gated"], res["all"]
    print("\n# Two-stage kind path — S2 strips kinds, `KindClassifier` assigns them\n")
    print(f"- points emitted: **{len(pts)}**")
    print(f"- classifier: `{json.dumps(stats)[:200]}`\n")
    print("| population | rows | matched | kind assigned | **kind matches gold** |")
    print("|---|---|---|---|---|")
    print(f"| A/B (gated) | {g['total']} | {g['matched']} | {g['assigned_nonempty']} | **{g['kind_match']}** |")
    print(f"| all | {a['total']} | {a['matched']} | {a['assigned_nonempty']} | {a['kind_match']} |")
    print(f"\nassigned kinds on matched rows: `{res['assigned_kind_counts']}`")
    print(f"assignment modes: `{res['mode_counts']}`")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
