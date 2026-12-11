"""Kind-menu experiment: does the MENU, not the model, decide the kind? (#14936)

WHY
---
Measured: two paths (kinds-in-prompt, and two-stage kNN) both label every recovered
point `statement`. The two-stage tail is doubly handicapped by inspection of its own
code: it is offered only the kNN's shortlist (`kind_classifier.py:148`) and it is
shown **kind name + similarity, with no description** (`:487-494`). So the model has
never actually been asked "which of these definitions fits?" -- it has been asked
"which of these two words do you prefer?".

This tool asks the real question, varying ONLY the menu, holding the text fixed.

ARMS (each one batched adjudication call over the SAME points)
-------------------------------------------------------------
  core_only_names      the ~10 core point kinds, names only            (the current tail's handicap)
  full_names           every pack + core kind, names only
  full_desc            every pack + core kind, WITH its description    (the verbose prompt's menu)
  narrow_desc          kinds whose namespace appears in the doc, + core, WITH descriptions

WHAT IT MEASURES
----------------
Kind agreement with the ladder's **"likely kind"** column (namespace-insensitive), on
the rows the extraction actually recovered. `likely kind` is an ESTIMATE, not truth --
so this compares candidate menus against each other on the same estimate, and never
claims absolute correctness.

WHAT IT DOES NOT DO
-------------------
- It does not re-run S1/S2: the points are produced once and reused, so a difference
  is attributable to the menu alone.
- It does not test the kNN shortlist arm (the classifier does not expose its top-k);
  `core_only_names` is the closest available proxy for "a menu dominated by the
  generic kind".
- ⛔ THE ALL-KINDS ARMS CROSS A SECTION BOUNDARY (#14936 review P1-B). Every point here
  is a POINT, and `compile_kind_index_spec` excludes pack pointKinds — a point's own
  section is `{statement}` — so offering a point the 48-kind pack+core menu is a menu
  the classifier cannot legitimately offer. The arms measure the MODEL's choice from a
  wide, defined menu (which is what the tool set out to ask); they are NOT a product
  delta. `widen_tail` restricts the widened menu to the item's own section, so the
  shipped point tail menu is `statement` + the point-restricted shortlist. See
  `learnings.md` §4 learning 5.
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
        f"tools/kind_menu_experiment.py requires Python >= 3.12 (got "
        f"{sys.version_info[0]}.{sys.version_info[1]}) — run it as "
        f"`uv run python tools/kind_menu_experiment.py`"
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


def bare(k: str) -> str:
    return re.sub(r"[`'\"]", "", (k or "").strip()).split(":")[-1]


def build_menus(master: dict, doc_namespaces: list[str]) -> dict[str, dict[str, str]]:
    """name -> description, per arm. The DESCRIPTION is what varies."""
    core = {k: (v if isinstance(v, str) else "") for k, v in (master.get("points") or {}).items()}
    packs = {k: (v if isinstance(v, str) else "") for k, v in (master.get("pack_kinds") or {}).items()}
    allk = {**core, **packs}
    narrow = {k: v for k, v in allk.items()
              if ":" not in k or k.split(":", 1)[0] in doc_namespaces}
    # "statement" is the ONLY core point kind and its description makes it valid
    # for every item ("a durable belief, claim, or proposition"), so it is a
    # superset of every specific kind. Two arms test whether that alone decides it.
    fallback_desc = dict(allk)
    fallback_desc["statement"] = ("FALLBACK ONLY — use this when NO specific kind fits. "
                                  "If a more specific kind describes the item, choose that instead.")
    no_generic = {k: v for k, v in allk.items() if k != "statement"}
    return {
        "core_only_names": {k: "" for k in core},
        "full_names": {k: "" for k in allk},
        "full_desc": allk,
        "narrow_desc": narrow,
        "statement_as_fallback": fallback_desc,
        "no_statement": no_generic,
    }


def adjudicate(model, points: list[dict], menu: dict[str, str], batch: int = 25) -> dict[str, str]:
    """One batched call per 25 points, mirroring the real tail's shape."""
    from tortoise.extractor_v2 import _complete_parsed

    kinds_txt = "\n".join(
        f"- {k}" + (f" — {d}" if d else "") for k, d in sorted(menu.items())
    )
    system = (
        "You assign a KIND to each memory item. Choose the single best kind for each "
        "item from the KINDS list. Respond with ONE JSON object mapping each item key "
        "to the chosen kind string, exactly as written in the list.\n\nKINDS:\n" + kinds_txt
    )
    out: dict[str, str] = {}
    for start in range(0, len(points), batch):
        chunk = points[start:start + batch]
        payload = {f"i{i}": str(p.get("content") or p.get("name") or "")[:400]
                   for i, p in enumerate(chunk)}
        user = "ADJUDICATE:\n" + json.dumps(payload, indent=1) + "\n\nReturn {\"i0\": \"kind\", ...}"
        try:
            parsed = _complete_parsed(model, system, user, max_tokens=2000, stats={})
        except Exception as exc:  # one bad batch must not kill the arm
            print(f"  batch failed: {type(exc).__name__}: {exc}", file=sys.stderr)
            continue
        if isinstance(parsed, dict):
            for i in range(len(chunk)):
                v = parsed.get(f"i{i}")
                if isinstance(v, str):
                    out[str(start + i)] = v
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--ladder", required=True, type=Path)
    ap.add_argument("--source", required=True, type=Path)
    ap.add_argument("--only-doc", required=True)
    ap.add_argument("--threshold", type=float, default=S.DEFAULT_THRESHOLD)
    ap.add_argument("--out", type=Path, default=_REPO / ".worktree-report" / "kind-menu.json")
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
    embed = v2.run_s2(model, v2.compile_stories(stories), master, edus=edus)
    pts = embed.get("points") or []
    if isinstance(pts, dict):
        pts = list(pts.values())
    print(f"points: {len(pts)}", file=sys.stderr)

    # which namespaces does this document plausibly touch? (drives the narrow arm)
    doc_ns = [ns for ns in {k.split(":", 1)[0] for k in master.get("pack_kinds", {}) if ":" in k}
              if ns in args.source.read_text().lower()]
    print(f"doc namespaces: {doc_ns}", file=sys.stderr)

    # match each gold row to the best point once, so every arm scores the same pairs
    pairs = []
    for r in rows:
        best_i, best_ratio = None, 0.0
        for i, p in enumerate(pts):
            text = str(p.get("content") or p.get("name") or "")
            ratio = S.overlap_ratio(r["text"], set(S.content_words(text)))
            if ratio > best_ratio:
                best_i, best_ratio = i, ratio
        if best_i is not None and best_ratio >= args.threshold:
            pairs.append({"row": r, "point": best_i, "overlap": round(best_ratio, 4)})
    print(f"matched pairs: {len(pairs)}", file=sys.stderr)

    results = {}
    for arm, menu in build_menus(master, doc_ns).items():
        print(f"\n=== {arm} ({len(menu)} kinds) ===", file=sys.stderr)
        assigns = adjudicate(model, pts, menu)
        scored = []
        for pr in pairs:
            got = assigns.get(str(pr["point"]), "")
            scored.append({
                "id": pr["row"]["id"], "lane": pr["row"]["lane"],
                "gold_kind": bare(pr["row"]["kind"]), "assigned": bare(got),
                "match": bool(got) and bare(got) == bare(pr["row"]["kind"]),
            })
        gated = [x for x in scored if x["lane"] in S.GATED_LANES]
        results[arm] = {
            "menu_size": len(menu),
            "matched_rows": len(scored),
            "kind_match_all": sum(1 for x in scored if x["match"]),
            "kind_match_gated": sum(1 for x in gated if x["match"]),
            "gated_total": len(gated),
            "assigned_counts": dict(collections.Counter(x["assigned"] for x in scored)),
            "items": scored,
        }

    args.out.write_text(json.dumps(results, indent=2) + "\n")
    print("\n# Kind-menu experiment — same points, same model, only the MENU varies\n")
    print("| arm | menu size | matched rows | **kind matches (all)** | matches on gated |")
    print("|---|---|---|---|---|")
    for arm, r in results.items():
        print(f"| **{arm}** | {r['menu_size']} | {r['matched_rows']} | "
              f"**{r['kind_match_all']}** | {r['kind_match_gated']}/{r['gated_total']} |")
    print("\nassigned kinds per arm:")
    for arm, r in results.items():
        print(f"  {arm}: `{r['assigned_counts']}`")
    print(f"\nartifacts: {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
