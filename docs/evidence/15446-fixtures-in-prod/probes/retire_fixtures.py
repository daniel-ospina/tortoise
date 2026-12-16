#!/usr/bin/env python3
"""`#15446` — retire the fixture population from the RECORD and the GRAPH.

WHAT IT RETIRES, AND WHY IN THIS ORDER
--------------------------------------
Three kinds of node carry the fixtures, and they are not owned by one handle:

1. **Sessions** (`:Session` + the `:Source` stub + the turn/extracted `:Point`s
   they CONTAIN + their provenance `:Event`s). `DELETE /v1/sessions/{id}` is the
   product's own retirement verb (`hosted_api.py::delete_session`), and it is
   APPLY-FIRST BY DESIGN: it removes the nodes and *then* appends the record
   (`EntityMutated op=delete` per removed Point, `SessionDeleted` for the
   container) from the DELETE's own result. So calling it is the established
   order, not an ad-hoc path — this script does not re-implement it.
2. **Operators** the extraction minted *between two fixture Points* (NAND /
   IMPL / mitigation). They are NOT CONTAINS'd by the Session, so the session
   delete leaves them behind as detached operators that still name fixture
   claims. They are gathered BEFORE step 1 (while the edges still exist) and
   deleted after it, through MCP `tortoise_delete_knowledge` (the two-call
   confirm — this script makes both calls).
3. **Synthetic entity stubs** (`:Object` nodes the fixtures invented, e.g.
   `Aldergate`, `Zenworth`). ⛔ Only a stub with NO surviving attachment is
   deleted: the `ctrl-` fixtures name REAL products (Kubernetes, Stripe, …)
   whose stubs real knowledge may also use, and deleting one of those would
   destroy knowledge instead of fixtures. The script re-reads each candidate
   after steps 1–2 and deletes it only if nothing is left attached to it.

⛔ A session that is in the graph but has NO record row (`GET` → 404) is NOT
skipped silently and NOT force-deleted as if it were a row we understood: it is
reported as `record_absent`, and it FAILS CLOSED (`unverified`) in both modes,
because the census cannot name its Point ids — with no `points` key there is
nothing to retire by id, and nothing here deletes a `session:<id>` Source (the only
session DELETE is `_delete_http`, reachable from the `present` path). That is the
one row `#15446` requires to be *accounted for* rather than assumed — see the JSON's
`record_absent` list and the README's §4.

USAGE
    set -a; . ~/keys.env; set +a
    uv run python docs/evidence/15446-fixtures-in-prod/probes/retire_fixtures.py \
        --population docs/evidence/15446-fixtures-in-prod/population-before.json     # dry run
    uv run python docs/evidence/15446-fixtures-in-prod/probes/retire_fixtures.py \
        --population docs/evidence/15446-fixtures-in-prod/population-before.json --apply

Exit codes: 0 = nothing is UNCONFIRMED — in `--apply`, every retirement confirmed; in
DRY RUN, nothing was written AND every id could be enumerated (the plan is complete).
1 = something was refused, failed, or is UNCONFIRMED — including a DRY RUN whose
gather could not read a Point or could not evaluate an operator's guard, because a
plan built on an unenumerable set is not a clean plan (⛔ the earlier wording here
said "0 = dry run (nothing written)", which is exactly the reading that made such a
plan look clean) — #15446 review, P2: the 504 run exited 0 · 2 = input/environment.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request

API = os.environ.get("TORTOISE_API_URL") or "https://api.premiselabs.co"


def _key() -> str:
    k = (os.environ.get("TORTOISE_MCP_API_KEY") or os.environ.get("TORTOISE_API_KEY") or "").strip()
    if not k:
        print("retire_fixtures: no TORTOISE_MCP_API_KEY / TORTOISE_API_KEY in env", file=sys.stderr)
        raise SystemExit(2)
    return k


def _rpc(name: str, args: dict, key: str):
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                       "params": {"name": name, "arguments": args}}).encode()
    req = urllib.request.Request(
        f"{API}/mcp/", data=body,
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json",
                 "Accept": "application/json, text/event-stream"})
    with urllib.request.urlopen(req, timeout=120) as r:
        raw = r.read().decode()
    payload = json.loads(raw.split("data: ", 1)[1]) if raw.startswith("event: ") else json.loads(raw)
    if "error" in payload:
        raise RuntimeError(payload["error"])
    text = payload["result"]["content"][0]["text"]
    return json.loads(text)


def _delete_http(path: str, key: str) -> tuple[int, dict]:
    req = urllib.request.Request(f"{API}{path}", method="DELETE",
                                 headers={"Authorization": f"Bearer {key}"})
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            return r.status, json.loads(r.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        return e.code, {"detail": e.read().decode()[:300]}
    except Exception as e:
        return 0, {"detail": f"{type(e).__name__}: {e}"}


#: The statuses that mean "the server did not finish deciding" — `0` is a
#: transport failure and 5xx is the server's own wait budget expiring. A 504 on
#: this verb explicitly promises *"the work may still complete on the server"*,
#: so it is the one status a retry must be journalled for rather than reported.
RETRY_STATUSES = {0, 502, 503, 504}


def _retire_session(sid: str, key: str) -> dict:
    """DELETE one session, journalling a retry of the status that may have applied.

    ⛔ The evidence file used to SAY "the retry returned 404, i.e. it applied"
    while neither this script nor the committed JSON contained a retry (#15446
    review, P1). Both responses are now recorded, and `404` on the retry is named
    for what it is — `applied_gone`, a confirmed outcome — instead of being
    folded into a bare status nobody re-reads.
    """
    attempts = []
    status, body = _delete_http(f"/v1/sessions/{sid}", key)
    attempts.append({"status": status, "body": body})
    if status in RETRY_STATUSES:
        retry_status, retry_body = _delete_http(f"/v1/sessions/{sid}", key)
        attempts.append({"status": retry_status, "body": retry_body})
    row = {"id": sid, "attempts": attempts, "status": attempts[-1]["status"]}
    if 200 <= row["status"] < 300:
        row["outcome"] = "deleted"
    elif row["status"] == 404:
        # A 404 means the row is already gone — the verb is idempotent by id, and
        # this driver only calls it for a row the census just read as `present`.
        # Requiring a retry made an idempotent re-run report a FALSE failure
        # (#15446 review, P2).
        row["outcome"] = "applied_gone"
    else:
        row["outcome"] = "unconfirmed"
        row["error"] = (f"DELETE {sid} -> HTTP {row['status']} unconfirmed after "
                        f"{len(attempts)} attempt(s)")
    return row


#: Every bucket `explore_connections` reports. Reading only some of them makes "nothing is
#: attached" a claim about the buckets we happened to look at (#15446 review, P0).
WALK_BUCKETS = ("points", "operators", "documents", "events",
                "subjects", "objects", "sessions", "other")


def _mcp_delete(nid: str, key: str) -> dict:
    """Delete through the two-call MCP confirm, and READ what the server said.

    ⛔ The report used to journal a literal `deleted: True` once the calls returned
    (#15446 review, P1). The server answers `{"deleted": bool(result), "id": ...}`
    (`mcp_server.py`), and it issues the confirmation token **unconditionally** —
    `found: false` included — so a token is not evidence that anything was found or
    removed. Both `found` and `deleted` are read, and only `deleted is True` counts
    as a deletion; everything else is a failure the caller must report.
    """
    pre = _rpc("tortoise_delete_knowledge", {"id": nid}, key)
    found = pre.get("found")
    tok = pre.get("confirmation") or pre.get("confirmation_token")
    if found is False:
        return {"deleted": False, "found": False,
                "detail": "target not found — nothing was deleted"}
    if not tok:
        return {"deleted": False, "found": found,
                "detail": "no confirmation token issued — nothing was deleted"}
    res = _rpc("tortoise_delete_knowledge", {"id": nid, "confirmation": tok}, key)
    return {"deleted": res.get("deleted") is True, "found": found,
            "response": str(res)[:200]}


def _explore(pid: str, key: str) -> dict:
    return _rpc("tortoise_explore_connections", {"node_id": pid, "hops": 1}, key)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--population", required=True)
    ap.add_argument("--out", default=None)
    ap.add_argument("--apply", action="store_true",
                    help="actually retire; default is a dry run that writes nothing")
    args = ap.parse_args()
    key = _key()
    with open(args.population) as f:
        pop = json.load(f)

    sessions = []
    for row in pop["record"]["per_id"]:
        sessions.append({"id": row["id"], "record": row.get("record"),
                         "points": row.get("points") or []})

    # ── gather operators + entity stubs BEFORE anything is detached ───────
    operators: dict[str, list[str]] = {}
    entity_stubs: dict[str, str] = {}
    gather_failures: list[dict] = []
    for s in sessions:
        for pid in s["points"]:
            try:
                conn = _explore(pid, key) or {}
            except Exception as e:
                # ⛔ Not just a log line: an unread Point is an operator we cannot
                # ENUMERATE, so it would be silently left behind and the run would
                # still exit 0 (#15446 review, P2). It is counted as a failure.
                gather_failures.append({"point": pid, "error": f"{type(e).__name__}: {e}"})
                print(f"retire_fixtures: explore {pid} failed: {e}", file=sys.stderr)
                continue
            if not conn.get("entity"):
                # The walk returned no entity for a Point the census just read: the
                # read degraded (`entityProfile` answers an empty shape when the walk
                # found nothing, including after a swallowed branch failure). Its
                # neighbourhood is therefore UNKNOWN, not empty.
                gather_failures.append({"point": pid,
                                        "error": "explore returned no entity — "
                                                 "neighbourhood not enumerable"})
                continue
            for op in ((conn.get("connected") or {}).get("operators")) or []:
                oid = op.get("id") or op.get("operator_id")
                if oid:
                    operators.setdefault(oid, []).append(pid)
            for bucket in ("objects", "subjects"):
                # `conn` is the whole explore payload here (it carries `entity`
                # too, which the presence check needs), so the buckets live one
                # level down under `connected`.
                for n in ((conn.get("connected") or {}).get(bucket)) or []:
                    nid, name = n.get("id"), n.get("name") or n.get("content")
                    if nid:
                        entity_stubs.setdefault(nid, f"{bucket}:{name}")

    report = {"api": API, "applied": bool(args.apply),
              "sessions": [], "operators": [], "operators_kept": [],
              "entity_stubs_removed": [],
              "entity_stubs_kept": [], "record_absent": [],
              "gather_failures": gather_failures}
    # Every Point id the fixture population owns, so an operator's OTHER end can be
    # checked against it (see the operator loop's guard).
    fixture_point_ids = {p for s in sessions for p in (s.get("points") or [])}

    # ── 1) sessions: the product's own retirement verb ────────────────────
    for s in sessions:
        if s["record"] == "unreadable":
            # ⛔ "we could not ask" is not "gone" (#7952): the census records it
            # with its HTTP status, and retiring a row we could not read would be
            # acting on a datum we do not have (#15446 review, P2).
            report["sessions"].append({"id": s["id"], "unreadable": True,
                                       "error": "census could not read the record row "
                                                "— NOT retired"})
            report.setdefault("record_unreadable", []).append(s["id"])
            continue
        if s["record"] != "present":
            # In the graph, not in the record window (or genuinely 404). Its
            # Points are retired by id in step 1b and the row is REPORTED.
            report["record_absent"].append(s["id"])
            if not s["points"]:
                # ⛔ A 404 row has NO enumerable Points: the census only fills `points`
                # from a 200 payload, so this branch has nothing to retire and the
                # container is never attempted. Exiting 0 over it was a false clean —
                # the exact shape README §4 records (#15446 review, round 7 P1). It is
                # reported UNVERIFIED so the run exits 1 — and this check sits BEFORE
                # the dry-run gate on purpose: with no enumerable Points the container
                # is never attempted, so a dry plan over it is not a plan and must not
                # report complete while `--apply` reports unverified (round 8 P1).
                report["sessions"].append({"id": s["id"], "record_absent": True,
                                           "unverified": True,
                                           "reason": "record row absent and the census names no "
                                                     "Point ids — container NOT attempted"})
                continue
            if not args.apply:
                report["sessions"].append({"id": s["id"], "record_absent": True,
                                           "would_delete_points": s["points"]})
                continue
            for pid in s["points"]:
                try:
                    out = _mcp_delete(pid, key)
                    row = {"id": s["id"], "record_absent": True,
                           "deleted_point": pid, "deleted": out["deleted"],
                           "found": out.get("found")}
                    if not out["deleted"]:
                        row["error"] = out.get("detail") or "point not deleted"
                    report["sessions"].append(row)
                except Exception as e:
                    report["sessions"].append({"id": s["id"], "record_absent": True,
                                               "error": f"{type(e).__name__}: {e}"})
            continue
        if not args.apply:
            report["sessions"].append({"id": s["id"], "would_delete": True})
            continue
        report["sessions"].append(_retire_session(s["id"], key))

    # ── 2) operators minted between fixture Points ────────────────────────
    for oid, touched in sorted(operators.items()):
        # ⛔ THE DRY RUN IS A PLAN, SO IT RUNS THE SAME GUARD AND STOPS BEFORE THE
        # DELETE (#15446 review, round 5 P0). A merge once dropped the gate entirely:
        # `--population …` with no `--apply` issued REAL MCP deletes for every gathered
        # operator, and passed the fixture-only check trivially because in a dry run the
        # fixture Points are still attached. The gate below is the ONLY one on this path.
        # ⛔ AN OPERATOR IS DELETABLE ONLY WHEN EVERY END IS A FIXTURE POINT.
        # The gather walks ONE hop from each fixture Point, so it reaches every
        # operator adjacent to a fixture Point — including one that entity resolution
        # minted against a REAL Point. The `ctrl-` arm is deliberately full of real
        # product names (Kubernetes / Stripe / Sentry / Datadog / PostgreSQL), which is
        # exactly the corpus where that happens, and deleting such an operator destroys
        # real knowledge. The entity-stub loop below has always refused to delete while
        # anything remains attached; this loop had no equivalent guard (#15446 review,
        # P1). A non-fixture neighbour now KEEPS the operator and the report says so.
        try:
            conn = _explore(oid, key) or {}
            connected = conn.get("connected") or {}
        except Exception as e:
            report["operators_kept"].append({"id": oid, "touched": sorted(set(touched)),
                                             "error": f"{type(e).__name__}: {e}"})
            continue
        # ⛔ THE GUARD MUST BE ABLE TO REPORT ITS OWN FAILURE (#15446 review, round 5
        # P1). `explore_connections` is served through `_safe`, so a failed read arrives
        # as a PAYLOAD (`{"error": …}`), not an exception — the `except` above never
        # fires — and `entityProfile` returns `{"entity": {}, "connected": {all
        # empty}}` when the walk finds nothing or a branch failure was swallowed. Either
        # way `foreign` is empty and the operator would be deleted on a read that could
        # not confirm it. An empty entity is therefore `unverified`, never deletable.
        if not conn.get("entity"):
            report["operators_kept"].append({"id": oid, "touched": sorted(set(touched)),
                                             "unverified": True,
                                             "reason": "read returned no entity (gone, or a "
                                                       "degraded read) — NOT deleted"})
            continue
        foreign = set()
        # ⛔ EVERY bucket the server returned, not a hardcoded subset: an operator whose
        # other end sits in `events`/`operators`/`other` must not read as "no foreign
        # neighbour" (the stub loop's P0 rule, one loop up). WALK_BUCKETS is that list.
        for bucket in WALK_BUCKETS:
            for n in connected.get(bucket) or []:
                nid = n.get("id") if isinstance(n, dict) else n
                if nid and nid not in fixture_point_ids and nid != oid:
                    foreign.add(str(nid))
        if foreign:
            # ⛔ NO `would_delete` on a KEPT operator: the flag used to be
            # `bool(not args.apply)`, so a dry run stamped a guarded operator `true` —
            # the row says the guard refused it and simultaneously that it would be
            # deleted, reinstating in the flag the plan finding 1 was raised for.
            report["operators_kept"].append({"id": oid, "touched": sorted(set(touched)),
                                             "also_connected_to": sorted(foreign)[:5]})
            continue
        if not args.apply:
            report["operators"].append({"id": oid, "touched": sorted(set(touched)),
                                        "would_delete": True})
            continue
        try:
            out = _mcp_delete(oid, key)
            row = {"id": oid, "deleted": out["deleted"], "found": out.get("found"),
                   "response": out.get("response")}
            if not out["deleted"]:
                row["error"] = out.get("detail") or "operator not deleted"
            report["operators"].append(row)
        except Exception as e:
            report["operators"].append({"id": oid, "error": f"{type(e).__name__}: {e}"})

    # ── 3) entity stubs: only the ones nothing is attached to any more ────
    for nid, label in sorted(entity_stubs.items()):
        try:
            conn = _explore(nid, key) or {}
        except Exception as e:
            # ⛔ FAIL CLOSED (#15446 review, P0). An unreadable attachment is NOT
            # "nothing attached": this candidate set contains REAL-product stubs
            # (`objects:Stripe`, Kubernetes, Postgres, Datadog, Sentry), so reading
            # an error as `still = 0` deletes knowledge instead of fixtures.
            report["entity_stubs_kept"].append({"id": nid, "label": label,
                                                "unverified": True,
                                                "reason": "attachment read failed — NOT deleted",
                                                "error": f"{type(e).__name__}: {e}"})
            continue
        if not conn.get("entity"):
            # ⛔ AN EMPTY ENTITY IS NOT "NOTHING ATTACHED" (#15446 review, P0).
            # `navigation.entityProfile` returns `{"entity": {}, "connected": {...all
            # empty}}` whenever its walk found nothing — which it also does after
            # `_resolve_root` swallows a failed per-branch query. So "gone" and "a
            # degraded read" are the SAME payload, and every candidate here was put
            # in the set by a walk that SUCCEEDED earlier, so presence cannot be
            # confirmed. Nothing is deleted on an unconfirmed presence.
            report["entity_stubs_kept"].append({"id": nid, "label": label,
                                                "unverified": True,
                                                "reason": "read returned no entity (gone, or a "
                                                          "degraded read) — NOT deleted"})
            continue
        # Every bucket the server returned, NOT a hardcoded subset: a ninth bucket
        # product-side must never silently read as "zero attachments".
        still = sum(len(v or []) for v in (conn.get("connected") or {}).values())
        if still:
            report["entity_stubs_kept"].append({"id": nid, "label": label,
                                               "attached": still})
            continue
        if not args.apply:
            report["entity_stubs_removed"].append({"id": nid, "label": label,
                                                  "would_delete": True})
            continue
        try:
            out = _mcp_delete(nid, key)
            row = {"id": nid, "label": label, "deleted": out["deleted"],
                   "found": out.get("found")}
            if not out["deleted"]:
                row["error"] = out.get("detail") or "stub not deleted"
            report["entity_stubs_removed"].append(row)
        except Exception as e:
            report["entity_stubs_removed"].append({"id": nid, "label": label,
                                                  "error": f"{type(e).__name__}: {e}"})

    text = json.dumps(report, indent=1)
    if args.out:
        with open(args.out, "w") as f:
            f.write(text + "\n")
        print(f"retire_fixtures: wrote {args.out}")
    else:
        print(text)
    print(f"retire_fixtures: sessions={len(report['sessions'])} "
          f"operators={len(report['operators'])} "
          f"stubs_removed={len(report['entity_stubs_removed'])} "
          f"stubs_kept={len(report['entity_stubs_kept'])} "
          f"operators_kept={len(report['operators_kept'])} "
          f"(apply={args.apply})", file=sys.stderr)
    # `entity_stubs_kept` is scanned too: a stub kept because something is attached
    # carries no `error` (a correct outcome), while one kept because its attachment
    # read FAILED does — retirement is then incomplete, not clean. `operators_kept` is
    # scanned for the SAME reason: an operator kept because its own read failed was
    # never examined and never deleted, and without this it exited 0 (#15446 review, P1).
    failed = [r for group in ("sessions", "operators", "operators_kept",
                              "entity_stubs_removed", "entity_stubs_kept")
              for r in report[group]
              if r.get("error") or r.get("unverified") or r.get("outcome") == "unconfirmed"]
    if gather_failures:
        failed.append({"error": f"{len(gather_failures)} Point(s) could not be read, so "
                                f"their operators could not be enumerated"})
    # ⛔ A DRY RUN IS THE MODE AN OPERATOR IS TOLD TO RUN FIRST: a plan built on an
    # unenumerable set (or on a stub whose presence could not be confirmed) is not a
    # clean plan, so `--apply` is not what decides whether it passes (#15446 review,
    # P2 — this read `not args.apply or not failed`, so a dry run always exited 0).
    return 0 if not failed else 1


if __name__ == "__main__":
    raise SystemExit(main())
