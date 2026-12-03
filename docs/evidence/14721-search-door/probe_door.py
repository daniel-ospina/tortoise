#!/usr/bin/env python
"""#14853 / #14721 — the search DOOR's before/after: does a replaced claim outrank
the claim that replaced it, and does it say what replaced it?

WHY THIS PROBE EXISTS AS A SEPARATE MEASUREMENT
-----------------------------------------------
`#14721`'s shipped evidence (`docs/evidence/14721-superseded-ranking`) measured
`recall(mode="state")`. The door this issue's defect was REPORTED on is
`search_knowledge(mode="hybrid")` → `_tortoise_fts_query`, and the pairwise
constraint (`ranking._superseded_below_successor`) is not applied there — the
remainder filed as `#14853`. On the CURRENT view that gap is invisible because
the replaced claim is excluded from the population before ranking (#14198 closed
its interval), so the defect only shows on the door that SERVES a replaced row:
the complete/historical read.

THE DOOR, AND WHY IT IS THE SDK RATHER THAN AN MCP TOOL
-------------------------------------------------------
`tortoise_search` (the MCP tool) does not expose `include_retracted` on this tree,
so the complete view has no MCP binding; the SDK method the MCP tools map onto —
`TortoiseSDK.search_knowledge` — is used directly. That is the product door
itself, not a private search function: no Cypher, no store handle, no import of
`_tortoise_fts_query`.

Usage:
    probe_door.py --label before
    probe_door.py --label after

Writes out/<label>.json and prints the rank order verbatim.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
OUT = HERE / "out"
OUT.mkdir(exist_ok=True)
WT = Path(__file__).resolve().parents[3]
GRAPH = "xv14721_search_door"

#: The corpus's own contradiction question (verbatim from `#14606`'s probe table),
#: and two wordings a reader actually uses when they are asking about the two
#: claims the corpus contradicts each other on. Each probe names the pair it is
#: about, because "which row wins" is only meaningful against a named successor.
PROBES = (
    ("issue-question",
     "Did ColdPath fail its cold-chain audit, and what did we do about it?",
     "certificate"),
    ("certificate", "Does ColdPath hold a validated cold-chain certificate?",
     "certificate"),
    ("decision", "Who is our delivery partner and why?", "decision"),
)

#: (stale needle, successor needle) per pair — matched case-insensitively on the
#: row's own content. The successor needle is what the pair's own `superseded_by`
#: carrier must name; the stale needle is the row that must not lead.
PAIR_NEEDLES = {
    "certificate": ("holds a validated cold-chain certificate",
                    "could not show a validated cold-chain certificate"),
    "decision": ("we choose coldpath logistics", "we revert to nordicfreight"),
}


def _row_id(rows: list[dict], needle: str, *, exclude: str = "") -> str | None:
    for r in rows:
        text = (r.get("content") or "").lower()
        if needle in text and exclude not in text:
            return r.get("id")
    return None


def _rank(rows: list[dict], pid: str) -> int | None:
    for i, r in enumerate(rows, 1):
        if r.get("id") == pid:
            return i
    return None


def _label(row: dict | None) -> dict | None:
    """The superseded label as the wire carries it — what / when / from where."""
    if not row:
        return None
    sb = row.get("superseded_by")
    if not isinstance(sb, dict):
        return None
    return {
        "id": sb.get("id"),
        "content_snippet": (sb.get("content_snippet") or "")[:100],
        "created_at": sb.get("created_at"),
        "superseded_at": sb.get("superseded_at") or row.get("expired_at"),
        "source": sb.get("source"),
    }


def measure(sdk, query: str, pair: str) -> dict:
    stale_needle, succ_needle = PAIR_NEEDLES[pair]
    out: dict = {"query": query, "pair": pair, "reads": {}}
    for name, kwargs in (
        ("current_view", {"include_retracted": False}),
        ("complete_view", {"include_retracted": True}),
        ("complete_view_graph_order", {"include_retracted": True,
                                       "order_by": "graph"}),
    ):
        rows = sdk.search_knowledge(query, limit=8, **kwargs) or []
        stale_id = _row_id(rows, stale_needle, exclude=succ_needle)
        succ_id = _row_id(rows, succ_needle, exclude=stale_needle)
        stale_row = next((r for r in rows if r.get("id") == stale_id), None)
        read = {
            "rank_order": [
                {"rank": i, "id": r.get("id"),
                 "status": r.get("status"),
                 "content": (r.get("content") or "")[:100],
                 "superseded_by": (r.get("superseded_by") or {}).get("id")
                 if isinstance(r.get("superseded_by"), dict) else None}
                for i, r in enumerate(rows, 1)
            ],
            "stale_rank": _rank(rows, stale_id) if stale_id else None,
            "successor_rank": _rank(rows, succ_id) if succ_id else None,
            "stale_label": _label(stale_row),
            # The invariant, per read: a served replaced claim must not sit ABOVE
            # the claim that replaced it. `None` = the pair is not both served, so
            # this read cannot violate it (nothing to outrank).
            "stale_outranks_successor": (
                None if not (stale_id and succ_id)
                or _rank(rows, stale_id) is None
                or _rank(rows, succ_id) is None
                else _rank(rows, stale_id) < _rank(rows, succ_id)),
        }
        out["reads"][name] = read
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--label", required=True)
    a = ap.parse_args()

    sys.path.insert(0, str(WT))
    from tortoise.sdk import TortoiseSDK

    sdk = TortoiseSDK(graph_name=GRAPH)
    report: dict = {"label": a.label, "graph": GRAPH, "probes": []}
    for name, query, pair in PROBES:
        probe = measure(sdk, query, pair)
        probe["probe"] = name
        report["probes"].append(probe)
        print(f"\n### {name} — {query!r}")
        for read, data in probe["reads"].items():
            print(f"  [{read}] stale@{data['stale_rank']} "
                  f"successor@{data['successor_rank']} "
                  f"stale_outranks_successor={data['stale_outranks_successor']} "
                  f"label={'yes' if data['stale_label'] else 'no'}")
            for row in data["rank_order"][:8]:
                mark = ""
                if row["content"].lower().find(PAIR_NEEDLES[pair][0]) >= 0:
                    mark = "  <- STALE"
                elif row["content"].lower().find(PAIR_NEEDLES[pair][1]) >= 0:
                    mark = "  <- SUCCESSOR"
                labelled = " [labelled]" if row["superseded_by"] else ""
                print(f"      {row['rank']}. [{row['status']}]{labelled} "
                      f"{row['content'][:78]}{mark}")
    sdk.close()
    (OUT / f"{a.label}.json").write_text(
        json.dumps(report, indent=2, default=str) + "\n")
    print(f"\nwrote {OUT / (a.label + '.json')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
