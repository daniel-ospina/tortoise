"""Controlled oracle A/B at ONE commit: the same menu, minus/plus the retired kind.

The committed `tools/kind_oracle.py` compiles its menu from `build_master_list()`, so a
before/after across two commits is CONFOUNDED by any other menu change (and #15666 moved
document kinds out of the claim menu, which changes it). This wrapper holds everything
fixed except the one variable the ruling asks about — whether
`product-strategy:architecture` is offered — and runs both arms at this head.

Arm A (control): this head's menu + the retired kind, with its shipped description.
Arm B (after):   this head's menu, unchanged.

Run: uv run python docs/evidence/14936/oracle_ab_15643.py
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "tools"))

import kind_oracle as O  # noqa: E402
import s1_survival as S  # noqa: E402

RETIRED = "product-strategy:architecture"
#: The retired kind's SHIPPED description, verbatim from `packs/product-strategy/manifest.yaml`
#: at `8274d407fa^` (recoverable with `git show 8274d407fa^:packs/product-strategy/manifest.yaml`).
#: It is inlined rather than re-derived: the control arm's score depends on the description the
#: model was given, so a re-run with different wording is a DIFFERENT control, not this one.
RETIRED_DESC = "The design and structural decisions for how a solution is built"
LADDER = REPO / "docs/evidence/14936/granularity-ladder.md"


def main() -> int:
    import tortoise.extractor_v2 as v2

    rows = [r for r in S.parse_ladder(LADDER) if r["doc"] == "S1"]
    master = v2.build_master_list()
    base = {k: v for k, v in (master.get("pack_kinds") or {}).items() if isinstance(v, str)}
    base.update({k: v for k, v in (master.get("points") or {}).items() if isinstance(v, str)})

    model = S._provider_model()
    texts = [r["text"] for r in rows]

    arms = {
        "control_with_architecture": {**base, RETIRED: RETIRED_DESC},
        "after_no_architecture": dict(base),
    }
    out = {"head_menu_size": len(base), "rows": len(rows), "arms": {}}
    for name, menu in arms.items():
        got = O.adjudicate(model, texts, menu)
        scored = [
            {"id": r["id"], "lane": r["lane"], "gold_kind": O.bare(r["kind"]),
             "assigned": O.bare(g), "match": bool(g) and O.bare(g) == O.bare(r["kind"])}
            for r, g in zip(rows, got, strict=True)
        ]
        gated = [x for x in scored if x["lane"] in S.GATED_LANES]
        counts: dict[str, int] = {}
        for x in scored:
            counts[x["assigned"]] = counts.get(x["assigned"], 0) + 1
        out["arms"][name] = {
            "menu_size": len(menu),
            "kind_match_all": sum(1 for x in scored if x["match"]),
            "kind_match_gated": sum(1 for x in gated if x["match"]),
            "gated_total": len(gated),
            "assigned_counts": dict(sorted(counts.items(), key=lambda kv: -kv[1])),
            "items": scored,
        }
        a = out["arms"][name]
        print(f"\n# {name}: menu {a['menu_size']} · matches {a['kind_match_all']}/{len(scored)} "
              f"(gated {a['kind_match_gated']}/{a['gated_total']})")
        print("  assigned:", a["assigned_counts"])

    a = out["arms"]["control_with_architecture"]
    b = out["arms"]["after_no_architecture"]
    amap = {x["id"]: x for x in a["items"]}
    bmap = {x["id"]: x for x in b["items"]}
    changed = [(i, amap[i]["gold_kind"], amap[i]["assigned"], bmap[i]["assigned"],
                amap[i]["match"], bmap[i]["match"])
               for i in amap if amap[i]["assigned"] != bmap[i]["assigned"]]
    print(f"\nrows changed: {len(changed)}")
    for i, g, o, n, om, nm in changed:
        print(f"  row {i:>3} gold={g:<14} {o:<26} -> {n:<22} match {om} -> {nm}")
    print("flips:", [(i, amap[i]["gold_kind"], amap[i]["assigned"], bmap[i]["assigned"])
                     for i in amap if amap[i]["match"] != bmap[i]["match"]])
    out["changed_rows"] = changed
    Path(REPO / ".worktree-report" / "kind-oracle-ab-15643.json").write_text(
        json.dumps(out, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
