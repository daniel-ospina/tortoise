#!/usr/bin/env python3
"""`#15446` — census the fixture population a lane wrote into the LIVE tenant.

WHY THIS IS COMMITTED
---------------------
The fixtures that #15446 is about were written by an ad-hoc probe that was never
committed, so there is no record of what it wrote beyond the graph itself. This
probe is the durable, re-runnable counter: it enumerates the population from the
two places that hold it —

  * the RECORD (`GET /v1/sessions`, the source of truth: the session row + its
    turns + its extracted points), and
  * the GRAPH (`MCP tortoise_list_knowledge kind=source`, one row per
    `session:<id>` Source with its attached point count)

— and prints them together, so a before/after can be read without trusting a
summary. It is READ-ONLY: no create, no delete, no flag that could add one.
The retirement driver is `retire_fixtures.py`, deliberately a different file.

WHAT COUNTS AS A FIXTURE
------------------------
Measured, not assumed. On this tenant EVERY captured session carries a `pi`
harness (`machine_id` = sha256 of the box, `model` = the model that ran). A
fixture is a session whose capture DECLARES itself synthetic:

  * `machine_id` in {"det-box", "ctrl-box"} — the two experiment labels the
    writer stamped (real producers send the documented sha256 machine hash), or
  * a `session_id` prefix in {"det-", "ctrl-", "test-", "seed-", "e2e-",
    "fixture-"} — the prefixes #15446 asked to be checked rather than assumed.

Both legs are printed per row so a reader can see which one matched; a session
that matches neither is not in the population.

USAGE
    set -a; . ~/keys.env; set +a            # TORTOISE_MCP_API_KEY (read scope is enough)
    uv run python docs/evidence/15446-fixtures-in-prod/probes/fixture_population.py \
        --out docs/evidence/15446-fixtures-in-prod/population-before.json

Exit codes: 0 = a census was produced · 2 = the record or the graph could not be
read (the two are separate verdicts and the JSON keeps them apart).
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.request

API = os.environ.get("TORTOISE_API_URL") or "https://api.premiselabs.co"

#: Prefixes #15446 names explicitly ("check `test-`, `seed-`, `e2e-`, `fixture-`
#: the same way — measure, do not assume"). `det-`/`ctrl-` are the two the
#: writer actually used; the rest are here so the census ANSWERS the question
#: for them instead of leaving it open.
PREFIXES = ("det-", "ctrl-", "test-", "seed-", "e2e-", "fixture-")

#: The two experiment labels the fixture writer stamped into `machine_id`
#: (#2599: client-claimed, stored verbatim). Real producers send sha256 hex.
SYNTHETIC_MACHINE_IDS = {"det-box", "ctrl-box"}

_HEX64 = re.compile(r"\A[0-9a-f]{64}\Z")


def _key() -> str:
    k = (os.environ.get("TORTOISE_MCP_API_KEY") or os.environ.get("TORTOISE_API_KEY") or "").strip()
    if not k:
        print("fixture_population: no TORTOISE_MCP_API_KEY / TORTOISE_API_KEY in env", file=sys.stderr)
        raise SystemExit(2)
    return k


def _get(path: str, key: str) -> dict:
    req = urllib.request.Request(f"{API}{path}", headers={"Authorization": f"Bearer {key}"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:  # noqa: S310 — fixed https origin
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        raise SystemExit(f"fixture_population: GET {path} -> HTTP {e.code}") from e


def _classify(session: dict) -> list[str]:
    """Which legs matched — printed, so the classification is auditable."""
    legs = []
    if session.get("machine_id") in SYNTHETIC_MACHINE_IDS:
        legs.append(f"machine_id={session['machine_id']}")
    sid = session.get("id") or ""
    for p in PREFIXES:
        if sid.startswith(p):
            legs.append(f"id-prefix={p}")
            break
    if session.get("machine_id") and not _HEX64.match(str(session["machine_id"])) \
            and session["machine_id"] not in SYNTHETIC_MACHINE_IDS:
        legs.append(f"machine_id-nonhash={session['machine_id']}")
    return legs


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=None, help="write the census JSON here")
    args = ap.parse_args()
    key = _key()

    # ── the RECORD, row window ────────────────────────────────────────────
    # `GET /v1/sessions` is capped at 50 rows and exposes NO pagination
    # parameter (measured: `?limit=1000` and `?offset=50` both return the same
    # 50), so the window is reported for what it can see and the population is
    # established below by (a) the graph's Source census and (b) a per-id
    # record read for every id the graph names. An id outside the window is
    # NOT absent from the record — it is simply not in the window, and the two
    # are kept apart in the JSON.
    listed = _get("/v1/sessions", key).get("sessions", [])
    window_rows = []
    for s in listed:
        legs = _classify(s)
        if legs:
            window_rows.append({"id": s["id"], "matched": legs,
                                "machine_id": s.get("machine_id")})

    # ── the GRAPH ─────────────────────────────────────────────────────────
    # Read through the MCP surface is the rule; `tortoise_list_knowledge
    # kind=source` is the one door that enumerates Sources with point counts.
    # Here it is called over the same HTTP endpoint the MCP server serves
    # (JSON-RPC `tools/call`) so this probe has no MCP client dependency.
    sources = None
    graph_error = None
    try:
        body = json.dumps({
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "tortoise_list_knowledge",
                       "arguments": {"kind": "source", "limit": "1000"}},
        }).encode()
        req = urllib.request.Request(
            f"{API}/mcp/", data=body,
            headers={"Authorization": f"Bearer {key}",
                     "Content-Type": "application/json",
                     "Accept": "application/json, text/event-stream"})
        with urllib.request.urlopen(req, timeout=120) as r:  # noqa: S310
            raw = r.read().decode()
        payload = json.loads(raw.split("data: ", 1)[1]) if raw.startswith("event: ") else json.loads(raw)
        inner = payload["result"]["content"][0]["text"]
        sources = json.loads(inner)
    except Exception as e:  # noqa: BLE001 — a graph read that failed is a verdict, not a crash
        graph_error = f"{type(e).__name__}: {e}"

    graph_rows = []
    for row in sources or []:
        url = row.get("url") or ""
        if not url.startswith("session:"):
            continue
        sid = url.split(":", 1)[1]
        if any(sid.startswith(p) for p in PREFIXES):
            graph_rows.append({"session_id": sid, "source": url, "points": row.get("points")})

    # ── the RECORD, per id the graph named ────────────────────────────────
    # The graph is the uncapped enumeration; the record is asked one id at a
    # time. A 404 here means the row is genuinely GONE from the record (the
    # retirement path already ran, or a partial delete), which is exactly the
    # reading a re-run must be able to tell apart from "not in the window".
    record_rows = []
    for row in sorted(graph_rows, key=lambda r: r["session_id"]):
        sid = row["session_id"]
        try:
            d = _get(f"/v1/sessions/{sid}", key)
        except SystemExit:
            record_rows.append({"id": sid, "record": "absent"})
            continue
        record_rows.append({
            "id": sid, "record": "present",
            "created_at": d.get("created_at"),
            "turns": d.get("turns"), "extracted": d.get("extracted"),
            "machine_id": d.get("machine_id"), "harness": d.get("harness"),
            "model": d.get("model"), "capture_lane": d.get("capture_lane"),
            "extraction": d.get("extraction"),
            "matched": _classify(d),
            "points": [p.get("id") for p in (d.get("extracted_points") or [])],
            "turns_detail": [{"role": t.get("role"), "content": t.get("content")}
                             for t in (d.get("turn_points") or [])],
        })

    census = {
        "api": API,
        "measured_at_utc": __import__("datetime").datetime.now(
            __import__("datetime").UTC).isoformat(),
        "prefixes_checked": list(PREFIXES),
        "synthetic_machine_ids": sorted(SYNTHETIC_MACHINE_IDS),
        "record": {
            "rows_in_window": len(listed),
            "fixture_rows_in_window": window_rows,
            "per_id": record_rows,
            "fixture_session_ids": sorted(r["session_id"] for r in graph_rows),
            "present_in_record": sum(1 for r in record_rows if r.get("record") == "present"),
            "absent_from_record": sum(1 for r in record_rows if r.get("record") == "absent"),
            "fixture_turns": sum(r.get("turns") or 0 for r in record_rows),
            "fixture_extracted_points": sum(r.get("extracted") or 0 for r in record_rows),
        },
        "graph": {
            "read_ok": graph_error is None,
            "error": graph_error,
            "fixture_sources": sorted(graph_rows, key=lambda r: r["session_id"]),
            "fixture_source_count": len(graph_rows),
            "fixture_points": sum(r["points"] or 0 for r in graph_rows),
        },
    }
    census["in_record_not_in_graph"] = sorted(
        set(census["record"]["fixture_session_ids"])
        - {r["session_id"] for r in graph_rows})
    census["in_graph_not_in_record"] = sorted(
        {r["session_id"] for r in graph_rows}
        - {r["id"] for r in record_rows if r.get("record") == "present"})

    text = json.dumps(census, indent=1, sort_keys=False)
    if args.out:
        with open(args.out, "w") as f:
            f.write(text + "\n")
        print(f"fixture_population: wrote {args.out}")
    else:
        print(text)
    r_ = census["record"]
    g_ = census["graph"]
    print(f"fixture_population: graph={g_['fixture_source_count']} sources / {g_['fixture_points']} points; "
          f"record={r_['present_in_record']} present / {r_['absent_from_record']} absent "
          f"({r_['fixture_turns']} turns / {r_['fixture_extracted_points']} extracted points)",
          file=sys.stderr)
    return 0 if g_["read_ok"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
