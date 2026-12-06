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

⛔ THE AFTER-CENSUS MUST NAME ITS POPULATION, OR IT MEASURES NOTHING. The graph
is where the BEFORE population comes from (one `session:<id>` Source per
fixture), and retirement is what EMPTIES that graph — so an after-census that
derives its id list from the graph again probes **zero** ids and reports every
record column as `0` by arithmetic rather than by measurement (#15446 review,
P1). `--ids-from <earlier census>` closes that: the after-run probes the ids the
BEFORE census named, whether or not their Sources still exist.

    uv run python .../fixture_population.py \
        --ids-from docs/evidence/15446-fixtures-in-prod/population-before.json \
        --out docs/evidence/15446-fixtures-in-prod/population-after.json

PROBES

    uv run python .../fixture_population.py \
        --ids-from docs/evidence/15446-fixtures-in-prod/population-before.json \
        --verify-retirement docs/evidence/15446-fixtures-in-prod/retirement.json \
        --out docs/evidence/15446-fixtures-in-prod/population-after.json

`--verify-retirement` re-reads every operator and entity stub the retirement
report names, so the evidence table's operator/stub after-cells are READINGS
instead of inferences (#15446 review, P1). It carries a positive control: an id
from this same run that the record answered `present`. If the control does not
resolve, the read door is not working and the verification is reported as
UNVERIFIABLE (exit 2) rather than as "everything was removed" — an absent node
and a door that cannot answer must never read the same (§7952).

Exit codes: 0 = a census was produced and every probed id ANSWERED (200 present
/ 404 gone — both are answers) · 2 = the record or the graph could not be read,
or some id answered with a status that is neither (auth/5xx `unreadable`, which
is NOT an absence — #7952), or the retirement verification had no working control.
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


def _try_get(path: str, key: str) -> tuple[int, dict, str | None]:
    """GET one path, returning `(status, payload, error)` — and NEVER exiting.

    ⛔ The status is returned rather than collapsed (#15446 review, P2): the
    per-id loop used to turn *every* non-2xx into `absent`, so a 401/403/500/504
    was indistinguishable from a row that is genuinely gone — the
    conflate-`could-not-ask`-with-`gone` shape #7952 forbids, in the census that
    decides what "retired" means. Only 404 is an absence; everything else is
    `unreadable`, and it keeps its status.
    """
    req = urllib.request.Request(f"{API}{path}", headers={"Authorization": f"Bearer {key}"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.status, json.loads(r.read().decode() or "{}"), None
    except urllib.error.HTTPError as e:
        return e.code, {}, (e.read().decode()[:300] or f"HTTP {e.code}")
    except Exception as e:
        return 0, {}, f"{type(e).__name__}: {e}"


def _get(path: str, key: str) -> dict:
    """Strict GET for the window read: a failed enumeration is a verdict, not a row."""
    status, payload, err = _try_get(path, key)
    if status != 200:
        # `SystemExit(<str>)` exits **1**; these files document 2 for a door that
        # could not be read, so the code is raised explicitly.
        print(f"fixture_population: GET {path} -> HTTP {status} {err or ''}".strip(),
              file=sys.stderr)
        raise SystemExit(2)
    return payload


def _rpc(name: str, arguments: dict, key: str):
    """One READ-ONLY MCP tool call, returning the parsed tool payload.

    ⛔ Read verbs only — this probe holds no delete path on purpose (the driver is
    `retire_fixtures.py`). The surface is reached over the same HTTP endpoint the
    MCP server serves, so the probe needs no MCP client dependency.
    """
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                       "params": {"name": name, "arguments": arguments}}).encode()
    req = urllib.request.Request(
        f"{API}/mcp/", data=body,
        headers={"Authorization": f"Bearer {key}",
                 "Content-Type": "application/json",
                 "Accept": "application/json, text/event-stream"})
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            raw = r.read().decode()
    except OSError as e:
        # The documented contract is 0 (clean) or 2 (could not read) — never a
        # traceback with the shell's generic 1 (#15446 review, round 9 P2).
        print(f"fixture_population: MCP {name} transport failure: {e}", file=sys.stderr)
        raise SystemExit(2) from e
    payload = json.loads(raw.split("data: ", 1)[1]) if raw.startswith("event: ") else json.loads(raw)
    if "error" in payload:
        print(f"fixture_population: MCP {name} -> {payload['error']}", file=sys.stderr)
        raise SystemExit(2)
    return json.loads(payload["result"]["content"][0]["text"])


def _ids_from_census(path: str) -> list[str]:
    """The ids an earlier census named — the AFTER population, independent of the graph.

    Every id the before-census recorded is included (probed rows, the graph's
    Source list), so an id whose Source has since been retired is still asked
    about in the record. That is what makes a `0` a reading instead of a
    subtraction from an empty set.
    """
    with open(path) as f:
        prior = json.load(f)
    rec = prior.get("record") or {}
    ids = {row["id"] for row in rec.get("per_id") or [] if row.get("id")}
    ids.update(rec.get("fixture_session_ids") or [])
    for row in (prior.get("graph") or {}).get("fixture_sources") or []:
        if row.get("session_id"):
            ids.add(row["session_id"])
    return sorted(ids)


def _classify(session: dict) -> list[str]:
    """Which legs matched — printed, so the classification is auditable.

    ⛔ EXACTLY the two legs this file defines (module docstring). `machine_id` is
    client-claimed (#2599), so a third "any non-sha256 machine_id" leg counted a
    legitimate producer that sends a hostname as a fixture row — notably in the
    `GET /v1/sessions` window cell, which is built from this (#15446 review, P2).
    """
    legs = []
    if session.get("machine_id") in SYNTHETIC_MACHINE_IDS:
        legs.append(f"machine_id={session['machine_id']}")
    sid = session.get("id") or ""
    for p in PREFIXES:
        if sid.startswith(p):
            legs.append(f"id-prefix={p}")
            break
    return legs


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=None, help="write the census JSON here")
    ap.add_argument("--ids-from", default=None, metavar="CENSUS.json",
                    help="also probe every id this earlier census named, INDEPENDENTLY of "
                         "the graph — the after-census needs it, because retirement empties "
                         "the graph the population would otherwise be read from")
    ap.add_argument("--verify-retirement", default=None, metavar="retirement.json",
                    help="re-read every operator and entity stub that retirement report names, "
                         "so the after-values are readings rather than inferences")
    args = ap.parse_args()
    key = _key()
    ids_from = _ids_from_census(args.ids_from) if args.ids_from else []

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
        with urllib.request.urlopen(req, timeout=120) as r:
            raw = r.read().decode()
        payload = json.loads(raw.split("data: ", 1)[1]) if raw.startswith("event: ") else json.loads(raw)
        inner = payload["result"]["content"][0]["text"]
        sources = json.loads(inner)
    except Exception as e:
        graph_error = f"{type(e).__name__}: {e}"

    graph_rows = []
    all_source_ids = []
    for row in sources or []:
        url = row.get("url") or ""
        if not url.startswith("session:"):
            continue
        sid = url.split(":", 1)[1]
        all_source_ids.append(sid)
        if any(sid.startswith(p) for p in PREFIXES):
            graph_rows.append({"session_id": sid, "source": url, "points": row.get("points")})

    graph_ids = {r["session_id"] for r in graph_rows}
    probed_ids = sorted(graph_ids | set(ids_from))

    # ── INDEPENDENT CONTROLS ──────────────────────────────────────────────
    # ⛔ A control drawn from the population under test makes a CLEAN result
    # unreachable: if retirement worked there is no surviving fixture row to use,
    # so `verifiable` would be false and a perfect run would exit 2 — while an
    # INCOMPLETE run would report verifiable (#15446 review, P2). Both controls
    # therefore come from OUTSIDE the fixture population: any `session:` Source
    # the census did not classify as a fixture, and a Point attached to it.
    def _control_ids() -> tuple[str | None, str | None, str | None]:
        for sid in all_source_ids:
            if sid in set(probed_ids):
                continue
            try:
                conn = _rpc("tortoise_explore_connections", {"node_id": sid, "hops": 1}, key)
            except SystemExit:
                continue
            if not (conn or {}).get("entity"):
                continue
            for p in ((conn or {}).get("connected") or {}).get("points") or []:
                if p.get("id"):
                    return sid, p["id"], None
            # Keep looking: the FIRST live Source having no Points does not mean no
            # candidate later has one (#15446 review, P1 — this used to `return`).
        return None, None, "no non-fixture Source with an attached Point resolved"

    control_session, control_point, control_error = _control_ids()
    control_session_resolved = bool(control_session)
    control_point_resolved = False
    if control_point:
        try:
            ent = _rpc("tortoise_get_point", {"id": control_point}, key) or {}
            control_point_resolved = bool(ent.get("id"))
        except SystemExit:
            control_point_resolved = False

    # ── the fixture POINTS, re-read (the graph cell cannot measure them) ───
    # ⛔ `graph.fixture_points` sums over the very structure retirement empties, so
    # after retirement it is `0` by arithmetic — the same defect the record columns
    # had, relocated to the Points column (#15446 review, P1). The 37 ids ARE
    # committed in the before-census; they are asked about directly here.
    points_recheck = None
    if ids_from:
        with open(args.ids_from) as f:
            prior = json.load(f)
        pids = sorted({p for row in (prior.get("record") or {}).get("per_id") or []
                       for p in (row.get("points") or [])})
        rows = []
        for pid in pids:
            try:
                ent = _rpc("tortoise_get_point", {"id": pid}, key) or {}
                row = {"id": pid, "resolves": bool(ent.get("id"))}
                if not row["resolves"]:
                    # ⛔ A NON-ANSWER IS NOT AN ABSENCE. `tortoise_get_point` is served
                    # through `_safe`, so a failed read arrives as the PAYLOAD
                    # `{"error": ...}`; an armed cache answers `{"residency":
                    # "not-hot"}`, which `mcp_server.py` states is "never an empty
                    # answer (#7952)". Both carry no `id`, so both used to be written
                    # as `resolves: false` and counted into `resolving` — letting this
                    # leg report `34 named / 0 resolve`, the very reading README §4
                    # cites as the Points-retirement proof, from 34 reads that did not
                    # answer (#15446 review, round 9 P2).
                    row["empty_entity"] = True
                    row["empty_kind"] = ("error" if ent.get("error")
                                         else "not-hot" if ent.get("residency")
                                         else "absent")
                rows.append(row)
            except SystemExit as e:
                rows.append({"id": pid, "resolves": None, "error": str(e)})
        unreadable = sum(1 for r in rows
                         if r.get("resolves") is None or r.get("empty_kind") not in (None, "absent"))
        # ⛔ THE RECHECK STATES ITS OWN SHORTFALL. `pids` is derived from
        # `per_id[*].points` only, so a row WITHOUT that key drops its ids with nothing
        # to notice: the committed pair already shows 37 extracted points against 34
        # distinct ids, and one graph-attached Point id appears in no record row's
        # `points`. Without these two fields a reader of the JSON alone reads
        # `34 named / 0 resolve` as a complete zero (#15446 review, P2).
        _extracted = int((prior.get("record") or {}).get("fixture_extracted_points") or 0)
        _graph_points = int((prior.get("graph") or {}).get("fixture_points") or 0)
        points_recheck = {
            "source": args.ids_from,
            "named": len(rows),
            # ⛔ `_extracted - named` is NOT a count of unread Points: 37 is 37 ENTRIES
            # over 34 distinct ids (three ids sit under two sessions), so 37-34 = 3 is
            # duplication, not silence. The genuinely unseen id is measured against the
            # GRAPH's own count — the record-absent row carries `points: 1` in
            # `graph.fixture_sources` while its record row has no `points` key at all.
            "source_fixture_extracted_points": _extracted,
            "source_graph_fixture_points": _graph_points,
            "duplicate_entries": max(0, _extracted - len(rows)),
            "unread_by_this_recheck": max(0, _graph_points - len(rows)),
            "resolving": sum(1 for r in rows if r.get("resolves") is True),
            "unreadable": unreadable,
            "control": {"id": control_point, "resolved": control_point_resolved,
                        "reason": control_error},
            "verifiable": control_point_resolved,
            "rows": rows,
        }

    # ── the RECORD, per id the graph named ────────────────────────────────
    # The graph is the uncapped enumeration; the record is asked one id at a
    # time. A 404 here means the row is genuinely GONE from the record (the
    # retirement path already ran, or a partial delete), which is exactly the
    # reading a re-run must be able to tell apart from "not in the window".
    record_rows = []
    for sid in probed_ids:
        status, d, err = _try_get(f"/v1/sessions/{sid}", key)
        from_ = "both" if sid in graph_ids and sid in ids_from else (
            "graph" if sid in graph_ids else "ids-from")
        if status == 404:
            record_rows.append({"id": sid, "record": "absent", "http_status": 404, "from": from_})
            continue
        if status != 200:
            # A door that could not answer is NOT an absence (#7952): keep the
            # status so a 401 is readable as "we could not ask", not as "gone".
            record_rows.append({"id": sid, "record": "unreadable", "http_status": status,
                                "error": err, "from": from_})
            continue
        record_rows.append({
            "id": sid, "record": "present", "http_status": status, "from": from_,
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
            "fixture_session_ids": sorted(graph_ids),
            "probed_ids": probed_ids,
            "ids_from": args.ids_from,
            "present_in_record": sum(1 for r in record_rows if r.get("record") == "present"),
            "absent_from_record": sum(1 for r in record_rows if r.get("record") == "absent"),
            "unreadable_in_record": sum(1 for r in record_rows if r.get("record") == "unreadable"),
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
    # ⛔ `in_record_not_in_graph` used to subtract the graph's own id set from
    # itself, so it was empty by construction and could never flag the one row
    # this evidence file is about (#15446 review, P2). It is now computed from
    # the RECORD side — the ids that answered present — against the graph.
    graph_ids_now = {r["session_id"] for r in graph_rows}
    present_ids = {r["id"] for r in record_rows if r.get("record") == "present"}
    census["in_record_not_in_graph"] = sorted(present_ids - graph_ids_now)
    census["in_graph_not_in_record"] = sorted(graph_ids_now - present_ids)

    # ── the RESIDUAL rows, read through the CACHE door ─────────────────────
    # The one row this evidence file is about is the one the record has and the
    # graph's `session:` Source census does not. Saying "its `:Session` node is still
    # in the graph" needs a measurement, not an inference from a control that (by
    # design, now) comes from elsewhere. Each residual id is walked directly.
    residual_cache_reads = []
    for sid in sorted({r["id"] for r in record_rows if r.get("record") == "present"}
                      - {r["session_id"] for r in graph_rows}):
        try:
            conn = _rpc("tortoise_explore_connections", {"node_id": sid, "hops": 1}, key) or {}
            row = {"id": sid, "cache_resolves": bool(conn.get("entity")),
                   "connected": {k: len(v or []) for k, v in
                                 (conn.get("connected") or {}).items()}}
            if not row["cache_resolves"]:
                # ⛔ THE SAME DISCRIMINATOR AS points_recheck, for the same reason:
                # `explore_connections` is served through `_safe`, so a failed read
                # arrives as the PAYLOAD `{"error": ...}` and carries no buckets at
                # all. Written naively that becomes `cache_resolves: false` plus a
                # `connected` object asserting every bucket is 0 — the NEGATIVE of
                # README §4's central reading for the one row this file is about,
                # produced from a payload that answered nothing, at exit 0
                # (#15446 review, round 10 P1).
                row["empty_kind"] = ("error" if conn.get("error")
                                     else "not-hot" if conn.get("residency") else "absent")
                if row["empty_kind"] != "absent":
                    # A reader of the JSON ALONE must not be able to take this as the
                    # negative finding: `false` means "asked, and it is not there".
                    row["cache_resolves"] = None
            residual_cache_reads.append(row)
        except SystemExit as e:
            residual_cache_reads.append({"id": sid, "cache_resolves": None, "error": str(e)})
        except Exception as e:  # a transport failure is "could not read", i.e. exit 2
            residual_cache_reads.append({"id": sid, "cache_resolves": None,
                                         "error": f"{type(e).__name__}: {e}"})


    # ── the RETIREMENT's own claims, re-read ──────────────────────────────
    # ⛔ `retirement.json` records what each delete RETURNED, which is not the
    # same as what survives (#15446 review, P1): the table's "operators 8 -> 0"
    # and "stubs 8 -> 0" had no after-census behind them, and the JSON itself
    # said 6 removed / 2 KEPT. Re-read every id the report names, with a control.
    verification = None
    if args.verify_retirement:
        with open(args.verify_retirement) as f:
            rep = json.load(f)
        control_id = control_session
        # ⛔ ONE control variable, or the file and the exit code disagree: this block
        # used to re-read the control into `control_resolved` while the exit gate read
        # `control_session_resolved`, so a control that answered once and then returned
        # an empty entity produced `"verifiable": false` on a run that exited 0 — the
        # state README §4 says cannot occur (#15446 review, P2). The re-read is the
        # more recent, stricter reading, so it is written back to the shared variable.
        if control_id:
            try:
                ctrl = _rpc("tortoise_explore_connections",
                            {"node_id": control_id, "hops": 1}, key)
                control_session_resolved = bool((ctrl or {}).get("entity"))
            except Exception:
                control_session_resolved = False
        control_resolved = control_session_resolved

        def _reread(ids: list[tuple[str, str]]) -> list[dict]:
            rows = []
            for nid, label in ids:
                conn = _rpc("tortoise_explore_connections", {"node_id": nid, "hops": 1}, key)
                entity = (conn or {}).get("entity") or {}
                connected = (conn or {}).get("connected") or {}
                # ⛔ THIRD LEG, SAME ROOT (rounds 9, 10, 11). `explore_connections` is
                # `_safe`-wrapped, so a failed read arrives as the PAYLOAD
                # `{"error": ...}` — no `entity`, hence indistinguishable from a
                # genuine absence, and §4 cites these very rows as the retirement's
                # after-cells ("8 named; re-read: 0 resolve"). The door giving NO
                # reading must not read as the door giving a zero (§7952).
                _kind = None if entity else ("error" if (conn or {}).get("error")
                                             else "not-hot" if (conn or {}).get("residency")
                                             else "absent")
                rows.append({
                    "id": nid, "label": label,
                    "resolves": bool(entity),
                    "empty_kind": _kind,
                    # ⛔ An EMPTY `entity` is also what a degraded walk returns —
                    # `entityProfile` answers an empty shape when its walk found
                    # nothing, including after a swallowed branch failure (#15446
                    # round-3 P0). Flagged per row so "0 resolve" is never read as
                    # "0 exist" (§7952).
                    "empty_entity": not bool(entity),
                    "attached": sum(len(connected.get(b) or []) for b in connected),
                })
            return rows

        ops = _reread([(o["id"], "operator") for o in rep.get("operators") or [] if o.get("id")])
        removed = _reread([(o["id"], o.get("label") or "stub")
                           for o in rep.get("entity_stubs_removed") or [] if o.get("id")])
        kept = _reread([(o["id"], o.get("label") or "stub")
                        for o in rep.get("entity_stubs_kept") or [] if o.get("id")])
        verification = {
            "source": args.verify_retirement,
            "control": {"id": control_id, "resolved": control_resolved,
                        "kind": "session"},
            # The control is a :Session; the ids re-read here are operators and
            # :Object stubs. A Session control cannot prove the door answers for
            # THOSE kinds, so the summary says so instead of implying coverage.
            "rechecked_kinds": ["operator", "object"],
            "control_kind_covers_rechecked_kinds": False,
            "caveat": "an empty `entity` is what this door returns both for an absent "
                      "node and for a degraded walk; `empty_entity` marks those rows and "
                      "`resolves: false` must be read as 'did not resolve', never 'does "
                      "not exist'",
            "operators": ops, "entity_stubs_removed": removed, "entity_stubs_kept": kept,
            "operators_named": len(ops),
            "operators_resolving": sum(1 for r in ops if r["resolves"]),
            "stubs_removed_named": len(removed),
            "stubs_removed_resolving": sum(1 for r in removed if r["resolves"]),
            "stubs_kept_named": len(kept),
            "stubs_kept_resolving": sum(1 for r in kept if r["resolves"]),
            "verifiable": control_resolved,
        }
        # A control that does not resolve means the door cannot answer, so every
        # "does not resolve" below is UNVERIFIABLE rather than evidence of removal.
        # (The control is drawn from OUTSIDE the fixture population, so a clean
        # retirement does not starve it — see _control_ids.)

    census["retirement_verification"] = verification
    census["points_recheck"] = points_recheck
    census["residual_cache_reads"] = residual_cache_reads
    # ⛔ A control is REQUIRED wherever a leg claims to verify something, and an
    # absent control is a failed gate — not a pass. This used to exit 0 whenever
    # `control_session` was None, so a broken MCP read as a clean retirement
    # (#15446 review, P1). A control is now drawn from OUTSIDE the fixture
    # population, so a clean run is not starved of one.
    control_broken = ((bool(args.verify_retirement) and not control_session_resolved)
                      or (bool(ids_from) and not control_point_resolved))
    points_unreadable = bool(points_recheck and points_recheck["unreadable"])
    # ⛔ The residual walk is the ONLY measurement behind README §4's "a `:Session`
    # node with this id is still in the graph", so a row that could not answer must
    # not read as clean (#15446 review, round 9 P2).
    residual_unreadable = any(
        r.get("cache_resolves") is None or r.get("empty_kind") not in (None, "absent")
        for r in residual_cache_reads)
    # ⛔ ...and the SAME test on the retirement-verification rows. Three legs read the
    # same `_safe` surface; a discriminator on two of them is not a fix, it is a
    # pattern with a hole in it (#15446 review, rounds 9/10/11).
    _reread_rows = []
    if verification:
        _reread_rows = ((verification.get("operators") or [])
                        + (verification.get("entity_stubs_removed") or [])
                        + (verification.get("entity_stubs_kept") or []))
    reread_unreadable = any(r.get("empty_kind") not in (None, "absent") for r in _reread_rows)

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
          f"record={r_['present_in_record']} present / {r_['absent_from_record']} absent / "
          f"{r_['unreadable_in_record']} unreadable of {len(r_['probed_ids'])} probed "
          f"({r_['fixture_turns']} turns / {r_['fixture_extracted_points']} extracted points)",
          file=sys.stderr)
    # An `unreadable` id is a door that did not answer, never a zero: it must not
    # be able to exit 0 and read as a clean census (#7952).
    return 0 if (g_["read_ok"] and not r_["unreadable_in_record"] and not control_broken
                 and not points_unreadable and not residual_unreadable
                 and not reread_unreadable) else 2


if __name__ == "__main__":
    raise SystemExit(main())
