#!/usr/bin/env python
"""#14853 / #14721 — write the COMMITTED #14592 corpus into a fresh lane graph.

METHOD RULE (inherited from #14592/#14606/#14721, reused not rebuilt): every
write goes through the product's own SDK door —
``TortoiseSDK.ingest_knowledge`` (the row-16 door `mine_knowledge_from_session`
was retired forward into, #15842) — and every read (``probe_door.py``)
goes through the real MCP server over stdio. Nothing here builds Cypher.

The corpus is READ from the committed evidence bundle and is not re-authored:

    docs/evidence/14592-operating-model-validation/corpus/corpus.json

The receipt is written under THIS lane's evidence directory, never over the
committed #14592 receipt — a measurement may not overwrite the artifact it
reproduces from.

Usage:
    run_ingest.py            # ingest + write out/ingest-receipt.json
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
OUT = HERE / "out"
OUT.mkdir(exist_ok=True)
WT = Path(__file__).resolve().parents[3]
CORPUS = (WT / "docs/evidence/14592-operating-model-validation/corpus/corpus.json")

#: This lane's own graph on its own private container (tools/test_lane.py).
GRAPH = "xv14721_search_door"


def verdict(receipt: dict) -> int:
    rows = receipt.get("documents") or []
    return 0 if rows and all(row.get("ok") is True for row in rows) else 1


def main() -> int:
    from tortoise.sdk import TortoiseSDK

    corpus = json.loads(CORPUS.read_text())
    sdk = TortoiseSDK(graph_name=GRAPH, event_log_path=str(OUT / "events.jsonl"))

    receipt: dict = {
        "graph_name": GRAPH,
        "db_uri": os.environ.get("TORTOISE_DB_URI", "").split("@")[-1],
        "corpus": str(CORPUS.relative_to(WT)),
        "documents": [],
    }

    before = sdk.graph_overview()
    receipt["empty_before"] = before
    print("=== graph_overview BEFORE any write ===")
    print(json.dumps(before, indent=2, default=str)[:2000])

    for doc in corpus["documents"]:
        t0 = time.monotonic()
        row: dict = {
            "doc_id": doc["doc_id"],
            "date": doc["date"],
            "title": doc["title"],
            "turns": len(doc["turns"]),
        }
        try:
            res = sdk.ingest_knowledge(
                conversation=doc["turns"],
                session_id=doc["doc_id"],
                agent_name="14721-door-validation",
            )
            row["ok"] = True
            row["ack_seconds"] = round(time.monotonic() - t0, 2)
            row["result"] = res
        except Exception as exc:  # the reason IS the finding — never mask it
            row["ok"] = False
            row["ack_seconds"] = round(time.monotonic() - t0, 2)
            row["error"] = f"{type(exc).__name__}: {exc}"
        receipt["documents"].append(row)
        print(f"=== {doc['doc_id']} ({row['ack_seconds']}s, ok={row['ok']}) ===")
        if row.get("result"):
            print(json.dumps(row["result"], indent=2, default=str)[:3000])

    receipt["graph_overview_after"] = sdk.graph_overview()
    sdk.close()
    (OUT / "ingest-receipt.json").write_text(
        json.dumps(receipt, indent=2, default=str) + "\n")
    print(f"\nwrote {OUT / 'ingest-receipt.json'}")
    code = verdict(receipt)
    if code:
        failed = [r["doc_id"] for r in receipt["documents"] if r.get("ok") is not True]
        print(f"!! ingest NOT OK: {len(failed)} capture(s) failed ({', '.join(failed)})")
    return code


if __name__ == "__main__":
    sys.exit(main())
