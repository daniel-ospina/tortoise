#!/usr/bin/env python3
"""`#15138` phase 2 — census a tenant's graphs from a box holding ONLY a team key.

WHY THIS EXISTS
---------------
`tools/graph_topology_census.py` (phase 1, PR #15141) needs **two** credentials this
box does not have: a Supabase control plane (`is_supabase_enabled()`) and an
instance-wide `GRAPH.LIST`. Measured here on 2026-12-04: the control-plane arm
refuses outright —

    census: no Supabase control plane configured — the census compares the store
    against the CONTROL-PLANE sweep set, so a registry/embedded deployment has
    nothing to compare (use reap_empty_test_graphs.py for a store-only listing)

— and no surface here exposes a store-wide graph list to a tenant key (raw Cypher
`tortoise_query` is archived, `GET /v1/graphs` 403s, and MCP `section="graphs"`
lists only this account's namespaces), so `GRAPH.LIST` is not attempted. So the full
store-wide census cannot run here, and the honest answer to "which graph holds
what" is a table that says, row by row, WHAT WAS MEASURED and WHY THE REST WAS NOT.

This probe answers the subset that a **team key can** answer, and it is the subset
the decision turns out to need:

  1. **What the control plane declares** — `GET /v1/team/keys` returns every key's
     `graph_id`, including the provisioned ones. This is the row set, as seen
     through the one API surface that answers for a key.
  2. **What the tenant can see and reach** — `tortoise_graph_overview(section=
     "graphs")` over MCP lists the account's graph namespaces; the names with no
     row are exactly the `blind-spot` class `#15138` exists to surface.
  3. **What each reachable graph HOLDS** — a live node/operator count
     (`section="structure"`). A re-target the credential is bound against is
     recorded as a REFUSAL, never as a zero: `#9340` makes the binding the
     product's own guard, so "cannot measure from here" is a fact about this box,
     not about the graph.

⛔ READ-ONLY. Only `GET /v1/team/keys` and two MCP tool calls, all of them reads.
There is no create, no write, no delete, and no flag that could add one: the
retirement plan (`docs/ops/graph-retirement-plan-15138.md`) is deliberately a
different surface from a tool that can touch storage.

⚠️ A row whose `structure` is `null` is NOT an empty graph. `refusal` says why the
read did not happen, and a reader who renders `null` as `0` reintroduces exactly
the "0.0 MB" defect the issue's table already carries for a graph reported at 7,388
**Points** (subject graph unestablished — see plan §8). The JSON keeps the two apart on purpose.

USAGE
-----
    set -a; . ~/keys.env; set +a
    export TORTOISE_API_URL=https://api.premiselabs.co
    uv run python docs/evidence/15138-topology-census-20261204/probes/census_via_hosted.py \
        --out docs/evidence/15138-topology-census-20261204/census.json

Exit codes: 0 = a report was produced (it may contain rows that could not be
measured — that is the finding, not a failure); 2 = nothing could be measured
(no URL, no key, or the graph listing itself refused).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from datetime import UTC, datetime


def _post(url: str, key: str, body: dict) -> list[dict]:
    """One StreamableHTTP MCP JSON-RPC round trip. Returns the `data:` frames."""
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode(),
        method="POST",
        headers={
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        },
    )
    with urllib.request.urlopen(req, timeout=180) as r:
        raw = r.read().decode()
    frames = [json.loads(line[6:]) for line in raw.splitlines() if line.startswith("data: ")]
    if not frames:  # a plain-JSON server (no SSE framing)
        frames = [json.loads(raw)]
    return frames


def mcp_call(mcp_url: str, key: str, name: str, arguments: dict) -> dict:
    """Initialise a throwaway session, then call one tool. Returns its payload or
    a `refusal`/`error` record — never raises for a tool-level refusal, because a
    refusal IS the measurement here."""
    _post(
        mcp_url,
        key,
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "15138-census", "version": "1"},
            },
        },
    )
    frames = _post(
        mcp_url,
        key,
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        },
    )
    msg = next((f for f in frames if f.get("result") is not None), frames[-1])
    result = msg.get("result") or {}
    structured = result.get("structuredContent") or {}
    if structured.get("result") is not None:
        return {"value": structured["result"]}
    text = "".join(part.get("text", "") for part in (result.get("content") or []))
    if (
        result.get("isError")
        or "cannot be re-targeted" in text
        or "is reachable from this workspace" in text
    ):
        return {"refusal": text}
    try:
        return {"value": json.loads(text)}
    except Exception:
        # ⛔ A reply that is neither an error nor JSON is NOT a measurement. Returning it as
        # `value` used to make it count as a measured row, because `counts` counted any
        # non-`None` `structure` — and `tortoise_graph_overview` answers `structure` with an
        # object, never prose, so prose here is a refusal wearing a value's shape.
        return {"refusal": f"reply was not JSON: {text[:200]}"}


def get_json(url: str, key: str) -> dict:
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {key}"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.load(r)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--out", default=None, help="write the census JSON here")
    ap.add_argument(
        "--url",
        default=os.environ.get("TORTOISE_API_URL", ""),
        help="hosted API base (default: $TORTOISE_API_URL)",
    )
    ap.add_argument(
        "--key",
        default=os.environ.get("TORTOISE_MCP_API_KEY", ""),
        help="team key (default: $TORTOISE_MCP_API_KEY)",
    )
    args = ap.parse_args(argv)

    base = args.url.rstrip("/")
    if not base:
        print(
            "census_via_hosted: no --url / TORTOISE_API_URL — nothing to measure", file=sys.stderr
        )
        return 2
    if not args.key:
        print(
            "census_via_hosted: no --key / TORTOISE_MCP_API_KEY — nothing to measure",
            file=sys.stderr,
        )
        return 2

    report: dict = {
        "measured_at": datetime.now(UTC).isoformat(),
        "api": base,
        "source": "GET /v1/team/keys + MCP tortoise_graph_overview",
        "cannot_measure_here": [
            "GRAPH.LIST — not attempted from this box: no surface here exposes a "
            "store-wide graph list to a tenant key (raw Cypher `tortoise_query` is "
            'archived, `GET /v1/graphs` 403s, and MCP `section="graphs"` lists only '
            "this account's namespaces), so the server-wide graph population is not "
            "enumerable from this box",
            "Supabase control plane — `tools/graph_topology_census.py` is `#15141`'s file and "
            "is absent at this head, so the tool cannot run here at all (Python exits 2, "
            "`can't open file`); on a tree carrying `#15141` it refuses with exit 2 for a "
            "DIFFERENT reason — no Supabase control plane configured. The two `2`s are not "
            "one measurement",
            "per-graph BYTES — GRAPH.MEMORY USAGE needs the store handle; the "
            "hosted surface exposes no per-graph memory read",
        ],
    }

    try:
        keys = get_json(f"{base}/v1/team/keys", args.key).get("keys", [])
    except Exception as exc:
        print(f"census_via_hosted: /v1/team/keys unreadable: {exc}", file=sys.stderr)
        return 2
    report["declared_keys"] = [
        {
            "key_prefix": k.get("key_prefix"),
            "graph_id": k.get("graph_id"),
            "scopes": k.get("scopes"),
            "created_at": k.get("created_at"),
            "created_via": k.get("created_via"),
            "revoked_at": k.get("revoked_at"),
            "last_used_at": k.get("last_used_at"),
        }
        for k in keys
    ]

    mcp_url = f"{base}/mcp"
    listing = mcp_call(mcp_url, args.key, "tortoise_graph_overview", {"section": "graphs"})
    names = listing.get("value")
    if not isinstance(names, list):
        print(
            f"census_via_hosted: the graph listing refused: {listing.get('refusal') or listing}",
            file=sys.stderr,
        )
        return 2
    report["graph_names"] = names

    bound = sorted(
        {str(k.get("graph_id")) for k in keys if k.get("graph_id") and not k.get("revoked_at")}
    )
    report["live_bound_graph_ids"] = bound

    rows = []
    for name in names:
        reading = mcp_call(
            mcp_url, args.key, "tortoise_graph_overview", {"section": "structure", "graph": name}
        )
        rows.append(
            {
                "graph": name,
                "structure": reading.get("value") if "value" in reading else None,
                "refusal": reading.get("refusal"),
            }
        )
    report["rows"] = rows
    report["counts"] = {
        "names": len(names),
        # A `structure` that is not an OBJECT cannot be graded as measured: prose and lists
        # alike are refusals that carried text (see `mcp_call`), so the count reads the SHAPE
        # rather than mere non-`None`-ness.
        "measured": sum(1 for r in rows if isinstance(r["structure"], dict)),
        "unmeasurable_from_this_box": sum(1 for r in rows if not isinstance(r["structure"], dict)),
    }

    text = json.dumps(report, indent=1, sort_keys=True, default=str)
    if args.out:
        with open(args.out, "w") as fh:
            fh.write(text + "\n")
            print(f"census_via_hosted: wrote {args.out}", file=sys.stderr)
    print(text)
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
