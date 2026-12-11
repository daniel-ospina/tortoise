"""Oracle kind test: can the model classify the GOLD text, without extraction? (#14936)

WHY THIS IS THE DECISIVE EXPERIMENT
----------------------------------
Every kind measurement so far classified the **extracted point's content** — the
extractor's paraphrase — against a kind that a human assigned while reading the
**source sentence**. That is an instrument mismatch: if the paraphrase drops the cue
that made the kind identifiable, the classifier is being marked wrong for a loss it
did not cause.

This removes the extractor from the loop entirely:
  - input  = the ladder's own item text (the sentence the gold kind was assigned to)
  - menu   = the full kind list WITH descriptions
  - question = which kind?

If this scores high, the classifier and the vocabulary are fine and the loss is in
EXTRACTION (the point does not carry the cue). If it scores like the extracted run,
the kinds themselves — or the gold — are the problem.

No S1, no S2, no repo code path: one batched classification call per arm.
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
        f"tools/kind_oracle.py requires Python >= 3.12 (got "
        f"{sys.version_info[0]}.{sys.version_info[1]}) — run it as "
        f"`uv run python tools/kind_oracle.py`"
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


def adjudicate(model, texts: list[str], menu: dict[str, str], batch: int = 25) -> list[str]:
    from tortoise.extractor_v2 import _complete_parsed

    kinds_txt = "\n".join(f"- {k}" + (f" — {d}" if d else "") for k, d in sorted(menu.items()))
    system = (
        "You assign a KIND to each memory item. Choose the single best kind for each "
        "item from the KINDS list. Respond with ONE JSON object mapping each item key "
        "to the chosen kind string, exactly as written in the list.\n\nKINDS:\n" + kinds_txt
    )
    out: list[str] = [""] * len(texts)
    for start in range(0, len(texts), batch):
        chunk = texts[start:start + batch]
        payload = {f"i{i}": t[:600] for i, t in enumerate(chunk)}
        user = "ADJUDICATE:\n" + json.dumps(payload, indent=1) + '\n\nReturn {"i0": "kind", ...}'
        try:
            parsed = _complete_parsed(model, system, user, max_tokens=2000, stats={})
        except Exception as exc:
            print(f"  batch failed: {type(exc).__name__}: {exc}", file=sys.stderr)
            continue
        if isinstance(parsed, dict):
            for i in range(len(chunk)):
                v = parsed.get(f"i{i}")
                if isinstance(v, str):
                    out[start + i] = v
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--ladder", required=True, type=Path)
    ap.add_argument("--only-doc", default="S1")
    ap.add_argument("--max-chars", type=int, default=600,
                    help="how much of the gold sentence the classifier sees")
    ap.add_argument("--drop-duplicates", action="store_true",
                    help="remove kinds the manifest declares equivalent (dev:issue == pm:issue)")
    ap.add_argument("--out", type=Path, default=_REPO / ".worktree-report" / "kind-oracle.json")
    args = ap.parse_args(argv)

    import tortoise.extractor_v2 as v2

    rows = [r for r in S.parse_ladder(args.ladder) if r["doc"] == args.only_doc]
    master = v2.build_master_list()
    menu = {k: v for k, v in (master.get("pack_kinds") or {}).items() if isinstance(v, str)}
    menu.update({k: v for k, v in (master.get("points") or {}).items() if isinstance(v, str)})
    if args.drop_duplicates:
        # the manifest says dev:issue ≡ pm:issue; offering both makes one row unscoreable
        menu.pop("pm:issue", None)

    model = S._provider_model()
    texts = [r["text"] for r in rows]
    got = adjudicate(model, texts, menu)

    scored = [
        {"id": r["id"], "lane": r["lane"], "gold_kind": bare(r["kind"]),
         "assigned": bare(g), "match": bool(g) and bare(g) == bare(r["kind"])}
        for r, g in zip(rows, got, strict=True)
    ]
    gated = [x for x in scored if x["lane"] in S.GATED_LANES]
    res = {
        "rows": len(scored),
        "menu_size": len(menu),
        "kind_match_all": sum(1 for x in scored if x["match"]),
        "kind_match_gated": sum(1 for x in gated if x["match"]),
        "gated_total": len(gated),
        "assigned_counts": dict(collections.Counter(x["assigned"] for x in scored)),
        "misses": [x for x in scored if not x["match"]],
        "items": scored,
    }
    args.out.write_text(json.dumps(res, indent=2) + "\n")

    print(f"\n# Oracle kind test — the GOLD sentence, no extraction ({args.only_doc})\n")
    print(f"- rows: **{res['rows']}** · menu: {res['menu_size']} kinds"
          f"{' (duplicates removed)' if args.drop_duplicates else ''}")
    print(f"- **kind matches: {res['kind_match_all']}/{res['rows']}** "
          f"(gated {res['kind_match_gated']}/{res['gated_total']})")
    print(f"- assigned: `{res['assigned_counts']}`")
    print("\nmisses (gold sentence -> what the model said):")
    for m in res["misses"][:12]:
        g = next(r["text"] for r in rows if r["id"] == m["id"])
        print(f"  row {m['id']:>3} gold={m['gold_kind']:<22} said={m['assigned']:<16} | {g[:95]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
