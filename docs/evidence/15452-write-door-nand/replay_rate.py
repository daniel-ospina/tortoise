"""Replay #14924's audit population through the WRITE DOOR's pair rule.

Same population, same classes as `docs/evidence/14911-nand-audit/`: for every
counted NAND operator (``source=dispatch``) feed ``(a, b)`` to
``TortoiseSDK._connection_report`` with ``b`` as the stored row, and count the
rows the door announces as ``relation: NAND``. No graph, no model, no writes —
the projection is stubbed with the one row under test, so the count describes
THE RULE, not the 400-row scan's ordering.

    uv run python docs/evidence/15452-write-door-nand/replay_rate.py
    # the before-leg runs this same file against a tree that predates the fix:
    uv run python docs/evidence/15452-write-door-nand/replay_rate.py --repo /tmp/t15452-before

``--repo`` puts that tree FIRST on ``sys.path`` (a fix always landed after the
population was counted, so the before-leg cannot be produced from a later tree).
"""

from __future__ import annotations

import argparse
import collections
import json
import sys
from pathlib import Path

POPULATION = Path("docs/evidence/14911-nand-audit/nand-classification.json")


class _Q:
    def __init__(self, rows: list):
        self.result_set = rows


class _G:
    def __init__(self, rows: list):
        self.rows = rows

    def query(self, *a, **k):  # the Falkor read stub: args are ignored by design
        return _Q(self.rows)


class _Proj:
    def __init__(self, rows: list):
        self.g = _G(rows)


def _door():
    from tortoise.sdk import TortoiseSDK

    sdk = object.__new__(TortoiseSDK)
    sdk._get_proj = lambda: _Proj([])  # type: ignore[method-assign]
    return sdk


def _announces_nand(sdk, a: str, b: str) -> bool:
    sdk._get_proj = lambda: _Proj([("cand-1", b, None, None, False)])  # type: ignore[method-assign]
    report = sdk._connection_report({"written": a}, exclude_ids=[])
    return any(row["candidate"] == "cand-1"
               for row in report["stored"]["contradicts"])


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", default=".", help="tree whose tortoise/ is imported")
    ap.add_argument("--population", default=str(POPULATION))
    args = ap.parse_args()
    sys.path.insert(0, str(Path(args.repo).resolve()))

    rows = [row for row in json.loads(Path(args.population).read_text())["operators"]
            if row.get("source") == "dispatch"]
    sdk = _door()
    # ⛔ FAIL CLOSED ON A WRONG TREE (#15452 review, measured): `sys.path` insertion
    # is not proof of what got imported — a mistyped `--repo` silently measured
    # whatever `tortoise/` the cwd or the editable install resolved, printed the
    # CURRENT tree's rate and exited 0. The before-leg then looked like the after-leg
    # and the fix looked unnecessary.
    import tortoise as _tortoise  # after the path insert, on purpose

    imported = Path(_tortoise.__file__).resolve()
    wanted = Path(args.repo).resolve()
    if not imported.is_relative_to(wanted):
        sys.exit(f"replay_rate: --repo {wanted} is NOT the tree imported "
                 f"(tortoise came from {imported}) — refusing to print a rate that "
                 f"describes another tree")
    print(f"tortoise imported from: {imported}")
    by_class: collections.Counter = collections.Counter()
    nand_by_class: collections.Counter = collections.Counter()
    per_tier: dict[str, list[int]] = collections.defaultdict(lambda: [0, 0])
    for row in rows:
        cls = row.get("class") or "unclassified"
        by_class[cls] += 1
        fired = _announces_nand(sdk, row["a"], row["b"])
        tier = per_tier[row["tier"]]
        tier[0] += 1
        if fired:
            nand_by_class[cls] += 1
            tier[1] += 1

    print(f"population: {len(rows)} counted NAND operators (source=dispatch), both runs")
    for cls in sorted(by_class):
        n, k = by_class[cls], nand_by_class[cls]
        print(f"  class ({cls})  NAND-labelled {k:3d} / {n:3d}  ({100.0 * k / n:5.1f} %)")
    print(f"  TOTAL      NAND-labelled {sum(nand_by_class.values()):3d} / {len(rows):3d}")
    print("per tier:")
    for tier in sorted(per_tier):
        n, k = per_tier[tier]
        print(f"  {tier:30s} {k:3d} / {n:3d}")


if __name__ == "__main__":
    main()
