#!/usr/bin/env python
"""#14853 / #14721 — record the corpus's contradiction through the PRODUCT's door.

WHY THIS STEP EXISTS (inherited from `#14721`'s own evidence, reused not rebuilt)
--------------------------------------------------------------------------------
The committed corpus's fresh graph holds the two rival claims as `live` with no
marker between them: the extractor's `supersedes` channel did not fire on this
corpus (the G1 finding of `#14606`, re-measured by the `#14721` lane — reported
on `#14198`, NOT this issue's scope). A retrieval fix cannot be measured against
a graph that records nothing to retrieve.

So the replacement is recorded here through the door the product already has for
it — `TortoiseSDK.supersede_knowledge` — which is exactly what the extractor's
point-level supersede channel folds onto (`extractor_v2.OPERATOR_SEMANTICS_RULE`,
"POINT-LEVEL SUPERSEDE (cross-session reversal — F2)") and which is now also the
door `#14198` (PR #14794) made close the old claim's interval.

⛔ This is not a workaround and not a second writer: it is the decided
representation applied by hand so that the READ half has something to read. The
gap that it must be applied BY HAND is `#14198`'s, and is reported there.

The two pairs are resolved from the graph by CONTENT at run time — never pasted
ids, because a pasted id is a fixture and a fixture is not a measurement.

Usage:
    record.py            # resolve both pairs, supersede, write out/supersede-receipt.json
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
OUT = HERE / "out"
OUT.mkdir(exist_ok=True)
WT = Path(__file__).resolve().parents[3]
GRAPH = "xv14721_search_door"

#: The corpus's two rival pairs: (name, needle in the OLD claim, needle in the NEW
#: claim). Matched case-insensitively. Both needles are load-bearing — the
#: certificate phrase also appears in doc-02's licence rows, so a single-needle
#: match would pick the wrong row.
PAIRS = (
    ("decision", "we choose coldpath logistics",
     "we revert to nordicfreight"),
    ("certificate", "holds a validated cold-chain certificate",
     "could not show a validated cold-chain certificate"),
)


def resolve(sdk, needle: str, *, exclude: str) -> dict | None:
    """The ONE live Point containing ``needle`` and NOT ``exclude``.

    Reads through the product's own search door with the complete view on, so a
    row that a previous run already superseded is still addressable. ``exclude``
    keeps the pair's own successor out of its predecessor's match set.
    """
    rows = sdk.search_knowledge(needle, limit=25, include_retracted=True)
    hits = [r for r in (rows or [])
            if needle in (r.get("content") or "").lower()
            and exclude not in (r.get("content") or "").lower()]
    return hits[0] if hits else None


def main() -> int:
    sys.path.insert(0, str(WT))
    from tortoise.sdk import TortoiseSDK

    sdk = TortoiseSDK(graph_name=GRAPH)
    receipt: list[dict] = []
    for name, old_needle, new_needle in PAIRS:
        old = resolve(sdk, old_needle, exclude=new_needle)
        new = resolve(sdk, new_needle, exclude=old_needle)
        row = {
            "pair": name,
            "old_needle": old_needle,
            "new_needle": new_needle,
            "old": None if old is None else {
                "id": old["id"], "content": old.get("content", "")[:120]},
            "new": None if new is None else {
                "id": new["id"], "content": new.get("content", "")[:120]},
        }
        if old is None or new is None or old["id"] == new["id"]:
            row["result"] = "NOT RECORDED — a side did not resolve to one row"
            receipt.append(row)
            print(json.dumps(row, indent=1, default=str))
            continue
        row["result"] = sdk.supersede_knowledge(old["id"], new["id"])
        receipt.append(row)
        print(json.dumps(row, indent=1, default=str)[:1500])

    sdk.close()
    (OUT / "supersede-receipt.json").write_text(
        json.dumps(receipt, indent=2, default=str) + "\n")
    print(f"\nwrote {OUT / 'supersede-receipt.json'}")
    return 0 if all(isinstance(r.get("result"), dict) for r in receipt) else 1


if __name__ == "__main__":
    raise SystemExit(main())
