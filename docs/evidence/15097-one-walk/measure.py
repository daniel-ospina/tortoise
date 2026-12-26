"""#15097 — the customer case, measured on BOTH arms of `explore_connections`.

Reproduces the shape the customer's evidence Points had (a claim wired to a
`:Source` through `extractedFrom`, to its `:Session` through an inbound
`CONTAINS`, to an `:Object` through `aboutObject`, and to a peer claim through a
NAND operator), then prints what each arm returns.

Run it from a tree with a reachable graph — on a cell, through the test lane:

    uv run python tools/test_lane.py run -- docs/evidence/15097-one-walk/measure.py

The `BEFORE` block recorded in this directory's README is this script run against
`f46378b20d` (the pre-fix base); the `AFTER` block is the same script on the fix.
"""
from __future__ import annotations

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.dirname(os.path.abspath(__file__))))))

from tortoise.sdk import TortoiseSDK

GRAPH = "tortoise_test_15097_measure"
DOC_URL = "doc://15097-customer-evidence.md"
SESSION_ID = "sess-15097-customer"


def build(sdk) -> dict:
    point = sdk._create_point("statement", "the deploy caused the outage",
                              extractedFrom=DOC_URL)["id"]
    peer = sdk._create_point("statement", "the deploy was clean")["id"]
    obj = sdk.create_entity("object", name="checkout service",
                            objectKind="core:product")["node"]["id"]
    sdk._create_edge("aboutObject", point, obj)
    sdk._create_operator("NAND", point, [peer])
    g = sdk._get_proj().g
    g.query("CREATE (s:Session {id:$sid})", params={"sid": SESSION_ID})
    g.query("MATCH (s:Session {id:$sid}), (p:Point {id:$pid}) "
            "CREATE (s)-[:CONTAINS]->(p)",
            params={"sid": SESSION_ID, "pid": point})
    source = g.query(
        "MATCH (p:Point {id:$pid})-[:extractedFrom]->(s:Source) "
        "RETURN coalesce(s.id, s.url)",
        params={"pid": point}).result_set[0][0]
    return {"point": point, "source": source, "session": SESSION_ID,
            "object": obj, "peer": peer}


def main() -> int:
    sdk = TortoiseSDK("/tmp/15097-measure.db", namespace=GRAPH)
    try:
        ids = build(sdk)
        print("the customer's Point:", ids["point"])
        print("its neighbours:", json.dumps(
            {k: v for k, v in ids.items() if k != "point"}, indent=2))

        print("\n── include_content=False (the profile arm) ──")
        profile = sdk.explore_connections(ids["point"])
        for bucket, nodes in profile["connected"].items():
            print(f"  connected.{bucket}: "
                  f"{[n.get('id') for n in nodes]}")

        print("\n── include_content=True (the expand arm) ──")
        entries = sdk.explore_connections(ids["point"], include_content=True)
        print(f"  {len(entries)} entries")
        for entry in entries:
            print("   ", json.dumps({
                "related_id": entry.get("related_id"),
                "bucket": entry.get("bucket"),
                "mechanism": entry.get("mechanism"),
                "direction": entry.get("direction"),
                "content": (entry.get("related_content") or "")[:60],
            }))
        missing = [name for name in ("source", "session", "object", "peer")
                   if ids[name] not in {e.get("related_id") for e in entries}]
        print("\n  neighbours the expand arm MISSED:", missing or "none")
        return 0 if not missing else 1
    finally:
        try:
            sdk._get_proj().g.query("MATCH (n) DETACH DELETE n",
                                    confirm_destructive=True)
        finally:
            sdk.close()


if __name__ == "__main__":
    raise SystemExit(main())
