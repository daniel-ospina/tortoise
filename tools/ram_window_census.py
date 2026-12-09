#!/usr/bin/env python3
"""The demand census for one tenant — the four figures #13082 Phase 1 sizes from.

`#13084` part 2. The window's size is a question about DEMAND, so it cannot be
sized from the graph's byte total alone. This tool reports, per tenant:

1. **Query mix** — traversal vs vector vs text vs lookup, counted at the read
   seams. Instrument: the read ledger's `query` events (`tortoise/read_ledger.py`,
   `record_query`), which the SDK's read doors emit.
   LIMITS: only reads that pass through the SDK's read funnel while
   `TORTOISE_READ_LEDGER` is on; a direct Cypher read is not counted. The kind is
   the DOOR's shape, not a per-leg split — a hybrid search records `vector` once.
2. **Seed hit rate** — of the traversals run, how often the seed was already
   resident. Instrument: the same ledger; a seed counts as resident when that
   `(label, key)` had an earlier read in the window.
   LIMITS: "resident" means *read earlier in this window*, which is a hotness
   proxy — the projection's own residency declaration (`tortoise/residency.py`)
   is the other half and is not joined here. A door that has no start key
   records NO seed (it never substitutes a returned row, which would answer a
   different question), so an unseeded traversal is reported as a hole, never
   as a miss. ⚠️ TWO things have to be true before this rate is a NUMBER rather
   than `n/a`, and the second is not the door's: (i) a shipped door must record
   a START KEY — `recall_subgraph` does since `#15546`; and (ii) that key must be
   registered as STOCK, because a seed the ledger never saw registered is
   `unstocked` and sits outside the rate (*"not stock" is not "stock but
   cold"*). `--record-stock` is (ii): nothing in the tree wrote a stock line
   into a PRODUCTION ledger before it — `record_stock` had no production caller
   (its other call sites are this tool's own `--record-stock`, i.e. this option,
   and `docs/evidence/7983-cost-magnitudes/probes/ledger_probe.py`, which writes
   stock into its own scratch ledger for a one-off measurement) — so the rate
   stayed `n/a` beside a `stock 0 keys` denominator. ⛔ It is an OPERATOR step, not a read-path write:
   registering stock from the read path would only ever register keys that were
   read, which drives `f` toward 1 and destroys the number `f` exists to be.
3. **Touched-node share** (`f`) — the fraction of resident nodes any traversal
   touched in the period. Instrument: `read_ledger.hot_fraction` (the same
   division `python -m tortoise.read_ledger` prints).
   LIMITS: `bytes`-based `f` needs each stock key to carry its own byte width;
   when it does not, the key fraction is the reading and the byte fraction is
   omitted rather than computed over a pretend zero.
4. **Cold-restore cost** for the graph. Instrument: `--restore-probe`, a timed
   `DUMP` → `RESTORE … REPLACE` on the named graph (indexes KEPT, so this is the
   conservative figure; dropping the vector index before the dump is what the
   measured ~0.03 s figure in #13082 does, and that path is NOT timed here).
   LIMITS: per GRAPH, not per region — FalkorDB has no per-region eviction.
   ⛔ THERE IS NO `DEL` AND THEREFORE NO INTERVAL IN WHICH THE GRAPH DOES NOT
   EXIST (#13102 F2). `RESTORE` validates the payload's RDB version and checksum
   BEFORE it creates the key, so a rejected payload leaves the live graph
   untouched — whereas `DEL`-then-`RESTORE` leaves the payload as the only copy
   if the restore fails, which is how a measurement loses a tenant's graph.
   There is no separate delete step to time, so `del_s` is reported absent
   rather than as a fabricated 0.0. The probe still REWRITES the key, so it
   refuses unless `--confirm-graph` names exactly the graph measured, and it
   refuses a graph that is not already on the instance (reading a typo CREATES
   it).

Nothing here refuses a write, deletes stored history, or bounds anything: it is
the measurement half. The cap half is `tortoise/allowance_gate.py`.
"""
from __future__ import annotations

import sys

# #5128: refuse a <3.12 interpreter BEFORE the imports below — a module-level
# 3.11+-only import (`from datetime import UTC`) raises ImportError before a
# later guard could run.
#
# #4053/#11342: the refusal must not wear a VERDICT's status. This tool's answers
# are 0 (census produced) / 2 (usage) / 3 (the census could not be measured), and
# `raise SystemExit(<message>)` exits 1 — a code it does not otherwise use, but
# one that reads as a success-or-failure verdict to any caller. 2 is this tool's
# own "could not run", which is what an old interpreter IS. `SystemExit(<int>)`
# carries no message, so the refusal is printed explicitly.
# Pinned by `tests/test_entry_point_python_guard.py`.
if sys.version_info < (3, 12):  # noqa: UP036 — intentional RUNTIME guard
    print(
        f"tools/ram_window_census.py requires Python >= 3.12 (got "
        f"{sys.version_info[0]}.{sys.version_info[1]}) — run it as "
        "`uv run python tools/ram_window_census.py`",
        file=sys.stderr,
    )
    raise SystemExit(2)

import argparse
import contextlib
import json
from pathlib import Path
from time import perf_counter

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:  # pragma: no cover - script entry point
    sys.path.insert(0, str(REPO_ROOT))

EXIT_OK = 0
EXIT_USAGE = 2
EXIT_UNMEASURABLE = 3

#: The two reference measurements #13082 records for cold restore. Quoted, never
#: silently reused as this graph's number: a figure from another corpus is
#: context, and reporting it as the tenant's own is the class of error this tool
#: exists to avoid.
RECORDED_COLD_RESTORE_S = {
    "index_dropped_s": 0.03,
    "index_kept_s": 1.585,
    "note": ("recorded in #13082 (the index-kept figure blocks the instance); "
             "context only — run --restore-probe for THIS graph"),
}


def _ledger_section(ledger: str, tenant: str, window_days: float | None) -> dict:
    from tortoise import read_ledger

    target = Path(ledger)
    if not target.exists():
        # A missing file is not a zero reading (see read_ledger._main).
        return {"error": f"no ledger at {target}"}
    folded = read_ledger.fold(target, window_days=window_days, tenant=tenant)
    f = read_ledger.hot_fraction(folded)
    return {
        "tenant": tenant,
        "window_days": window_days,
        "query_mix": read_ledger.query_mix(folded).as_dict(),
        "seed_hit_rate": read_ledger.seed_hit_rate(folded).as_dict(),
        "touched_node_share": f.as_dict(),
        "lines_read": folded.lines_read,
        "lines_skipped": folded.lines_skipped,
        "capped": folded.capped,
    }


def _endpoint(uri: str):
    from tortoise.projection import resolve_db_endpoint

    return resolve_db_endpoint(uri)


def _connection(endpoint):
    import redis
    from falkordb import FalkorDB

    from tortoise.projection import _bounded_server_socket_kwargs

    # The resolver is splatted INLINE (not hoisted) so the bounded-client gate
    # sees the read bound on the CALL, exactly as tools/cache_eviction_census.py
    # does.
    client = redis.Redis(
        host=endpoint.host, port=endpoint.port,
        username=endpoint.username, password=endpoint.password,
        ssl=endpoint.ssl, decode_responses=True,
        **_bounded_server_socket_kwargs(),
    )
    db = FalkorDB(host=endpoint.host, port=endpoint.port,
                  username=endpoint.username, password=endpoint.password,
                  ssl=endpoint.ssl,
                  **_bounded_server_socket_kwargs())
    return client, db.select_graph(endpoint.graph_name)


def _probe_unmeasurable(step: str, exc: BaseException, *, graph: str) -> dict:
    """A probe step that could not be taken is a READING, never a traceback.

    `#13102` review F2: only the `RESTORE` call had a handler, so a transport
    failure (`ConnectionError`, a timeout on the bounded socket, `resolve_db_endpoint`
    rejecting the URI, a missing driver) escaped `main()` as a traceback and **exit 1**
    — outside this tool's declared answer set (0 / 2 / 3) and the exact opposite of
    `_restore_probe`'s own contract. Every step this routes is a READ
    (`GRAPH.LIST`, `DUMP`, connect), or happens BEFORE the connection exists, so the
    graph's key cannot have been touched and the report says so rather than leaving
    the operator to infer it.
    """
    return {
        "error": (f"{step} could not be taken ({type(exc).__name__}: {exc}); "
                  "no measurement was recorded, nothing was written to the "
                  "instance, and the graph's key is unchanged"),
        "graph": graph,
    }


def _restore_probe(uri: str, graph: str, confirm: str | None) -> dict:
    """Time a DUMP → RESTORE-REPLACE for ONE graph. Dry run unless confirmed.

    ⛔ NO `DEL` (#13102 F2). The rebuild is `RESTORE … REPLACE` against the LIVE
    key: Redis validates the payload's RDB version and checksum BEFORE it creates
    the key, so a payload the engine rejects leaves the graph untouched, and
    there is no window in which the only copy of a tenant's graph is a local
    variable. The previous shape (`DUMP` → `DEL` → `RESTORE`, no `except`)
    deleted first and handed the operator a traceback on failure — with the
    payload discarded with the stack frame, i.e. an unrecoverable loss on a
    measurement. `tortoise/graph_key_restore.py` documents the same hazard for
    the same sequence ("the payload is the only copy left").

    A failure here is reported as a MEASUREMENT that could not be taken (the
    section's ``error`` → ``EXIT_UNMEASURABLE``), never as a traceback, and the
    graph is never deleted.
    """
    if confirm != graph:
        return {
            "error": ("--restore-probe REBUILDS the named graph's key from its "
                      "own DUMP payload (RESTORE … REPLACE, in place); it runs "
                      "only with "
                      f"--confirm-graph {graph!r} (matching --graph)"),
            "dry_run": True,
            "recorded_reference": RECORDED_COLD_RESTORE_S,
        }
    # ⛔ EVERY instance step is inside a handler (#13102 review F2). The URI
    # resolution, the connection and the two READ steps each reported a traceback
    # with exit 1 before this, contradicting the contract above; `main()` cannot
    # see an exception (it inspects the section's `error` key), so the only shape
    # it can turn into `EXIT_UNMEASURABLE` is a returned measurement.
    try:
        endpoint = _endpoint(uri)
    except Exception as exc:  # a malformed --graph-uri is UNMEASURABLE
        return _probe_unmeasurable("resolving --graph-uri", exc, graph=graph)
    if endpoint.graph_name and endpoint.graph_name != graph:
        return {"error": (f"the URI names graph {endpoint.graph_name!r} but "
                          f"--graph is {graph!r}")}
    try:
        client, _handle = _connection(endpoint)
    except Exception as exc:  # unreachable instance / missing driver
        return _probe_unmeasurable("connecting to the instance", exc,
                                   graph=graph)
    try:
        # The failing step is NAMED, because two very different failures (a
        # refused GRAPH.LIST vs a refused DUMP) otherwise share one message.
        step = "GRAPH.LIST"
        try:
            # GRAPH.LIST creates nothing; a typo'd --graph would otherwise be
            # MATERIALIZED by the first query and then measured as an empty graph.
            names = {n if isinstance(n, str) else n.decode() for n in
                     client.execute_command("GRAPH.LIST")}
        except Exception as exc:
            return _probe_unmeasurable(step, exc, graph=graph)
        if graph not in names:
            return {"error": (f"graph {graph!r} is not on this instance "
                              f"({len(names)} graph(s) listed) — refusing to "
                              f"measure a graph reading would CREATE")}
        t0 = perf_counter()
        step = f"DUMP of graph {graph!r}"
        try:
            payload = client.dump(graph)
        except Exception as exc:
            return _probe_unmeasurable(step, exc, graph=graph)
        t1 = perf_counter()
        # A payload that is not raw bytes is not a payload `RESTORE` can verify
        # — refused HERE, while the graph is still the live key, rather than sent
        # on to fail.
        #
        # ⛔ NOT because the client decodes (#13102 review F3 CORRECTS the reason
        # this guard first stated). `Redis.dump()` marks its reply `NEVER_DECODE`
        # (`redis/commands/core.py`, `options[NEVER_DECODE] = []` at tag
        # `v7.4.1`; `uv.lock` pins exactly `redis 7.4.1`), so `DUMP` arrives as
        # raw `bytes` under EITHER `decode_responses` policy and a
        # `UnicodeDecodeError` is not possible on this driver. The
        # `decode_responses=True` client therefore stays as built: it was never
        # what made a second, binary-only client necessary.
        #
        # The guard is dead in production today and CHEAP, and it becomes
        # load-bearing the day the driver's decoding policy or its command table
        # changes — so it is KEPT, and pinned (`test_a_decoded_payload_is_
        # refused_before_anything_is_written` drives the `str` case the guard
        # exists for).
        if not isinstance(payload, (bytes, bytearray)):
            return {"error": (
                f"DUMP returned {type(payload).__name__}, not bytes — a decoded "
                "payload cannot be restored (RESTORE checks a binary RDB "
                "checksum); nothing was written to the graph")}
        try:
            # REPLACE, no DEL: the checksum is verified BEFORE the key is
            # touched, so a rejected payload leaves the graph intact.
            client.restore(graph, 0, payload, replace=True)
        except Exception as exc:  # the engine's error is REPORTED, never raised
            # NOT a traceback: the reading is unmeasurable, the graph is intact,
            # and the payload is still in this scope if an operator wants it.
            return {"error": (
                f"RESTORE was refused by the engine ({type(exc).__name__}: "
                f"{exc}); the graph was NOT deleted and its key is unchanged "
                f"(the {len(payload)}-byte payload failed validation before any "
                "write)"), "graph": graph, "bytes": len(payload)}
        t2 = perf_counter()
        return {
            "graph": graph,
            "indexes": "kept",
            # No DEL step exists, so there is no delete time to report. `None`,
            # not 0.0 — an absent step is not a zero-second step (#13102 F2).
            "rebuild": "restore-replace",
            "del_s": None,
            "dump_s": round(t1 - t0, 4),
            "restore_s": round(t2 - t1, 4),
            "total_s": round(t2 - t0, 4),
            "bytes": len(payload),
        }
    finally:
        # Best-effort close: a failed close must not mask the probe's reading
        # (`SIM105` — the lint gate runs `ruff check .` over the whole tree).
        with contextlib.suppress(Exception):
            client.close()


def _stock_section(args) -> dict:
    """Register the graph's keys as STOCK in the read ledger (`--record-stock`).

    WHY THIS EXISTS. The seed hit rate's denominator is *stock*:
    ``read_ledger.fold`` classifies a traversal seed as ``unstocked`` — outside
    the rate, never a miss — unless some line registered that `(label, key)` as
    part of the tenant's stock. ``record_stock`` has existed since #7983 with NO
    caller in the tree, so every seed a door recorded would still have read
    ``n/a``, and `f`'s denominator would have been empty too. This is that
    caller, and it is deliberately an OPERATOR step rather than a write on the
    read path: a stock line written by a read would only ever register keys that
    were READ, which floats `f` toward 1 and removes exactly the saving the
    instrument exists to measure (the direction §17.4.6 calls fatal).

    The coordinate comes from ``read_ledger.KEY_FIELDS`` — the ledger's own
    declaration of each label's contract key — so the census and the fold cannot
    disagree about what a stock key is.

    BOUNDED and HONEST: `--stock-limit` caps the enumeration per label, and a
    label that hit the cap is reported `truncated` — an enumeration that stopped
    early is a partial stock census, which must read as one rather than as the
    whole population.

    ⛔ **AND BOUNDED IN THE LEDGER'S OWN TERMS — the failure this section can
    cause is the one it exists to prevent.** `read_ledger` stops recording
    EVERYTHING once the ledger file passes `TORTOISE_READ_LEDGER_MAX_BYTES`
    (64 MiB by default), so a stock sweep on a large tenant can exhaust that
    budget and silently end read recording — after which the seed rate and `f`
    are unmeasurable again, by this tool's own action. `record_stock` returns
    `False` at the bound, so `recorded` falls short of the enumerated total; that
    shortfall is reported explicitly (`shortfall`, and a `⚠️` line naming the
    byte bound) instead of being rendered as a smaller stock census. It is also
    why `recorded` and `per_label` are printed as DIFFERENT numbers: `per_label`
    is what was ENUMERATED from the graph, `recorded` is what reached the ledger.
    Re-running appends every key again; the fold MERGES by `(label, key)`, so
    that is ledger growth, not a wrong rate.
    """
    from tortoise import read_ledger

    try:
        endpoint = _endpoint(args.graph_uri)
    except Exception as exc:  # a malformed --graph-uri is UNMEASURABLE
        return _probe_unmeasurable("resolving --graph-uri", exc,
                                   graph=args.graph)
    if endpoint.graph_name and endpoint.graph_name != args.graph:
        return {"error": (f"the URI names graph {endpoint.graph_name!r} but "
                          f"--graph is {args.graph!r}")}
    try:
        _client, handle = _connection(endpoint)
    except Exception as exc:  # unreachable instance / missing driver
        return _probe_unmeasurable("connecting to the instance", exc,
                                   graph=args.graph)
    target = Path(args.ledger) if args.ledger else None
    limit = int(args.stock_limit)
    per_label: dict[str, int] = {}
    # ⛔ TWO lists, not one, because they are two DIFFERENT findings with two
    # different remedies: `truncated` is a label that returned MORE keys than
    # `--stock-limit` (raise the cap, or accept a partial census); `failed` is an
    # enumeration that did not RUN (a refused query — a permissions or engine
    # problem, and NO number exists for that label at all). Folding them into one
    # list made the render assert one cause for both: a `RuntimeError` was
    # printed as "hit the 1,000,000-key per-label cap" at a limit nothing came
    # near, which is the wrong thing for an operator to go and fix.
    truncated: list[str] = []
    failed: dict[str, str] = {}
    recorded = 0
    try:
        for label, prop in read_ledger.KEY_FIELDS.items():
            # ⛔ `ro_query` — the `GRAPH.RO_QUERY` verb, deliberately NOT
            # `query`. Two durable reasons, and NEITHER of them is "the verb
            # says read-only, so it is safe": `cypher_guard` records that the
            # write refusal is ENGINE POLICY (measured on the docker lane's
            # pinned v4.20.6, unmeasured on the 6.x/embedded engines this
            # package runs in production), and the handle `_connection`
            # returns is RAW — there is no guard behind it to refuse anything.
            #   * `GRAPH.QUERY` MINTS the graph when the name does not exist,
            #     so a typo'd `--graph` would be CREATED and then measured as
            #     an empty stock (measured in `tools/engine_probe.py`; it is
            #     why `tools/entity_vector_parity_census.py` reads through this
            #     verb). `RO_QUERY` answers "Invalid graph operation on empty
            #     key" and creates nothing — the refusal this section needs.
            #   * The statement stays a pure `MATCH … RETURN` read, so the
            #     read-only-ness rests on THIS TEXT, not on the verb's name.
            # (It also keeps `query` — a privatised SDK door NAME — off a plain
            # FalkorDB handle, where the surface ratchet counts it as an untyped
            # receiver and reds on growth.)
            # ⛔ The label is interpolated as CYPHER STRUCTURE (a label name is
            # not a bindable parameter); it comes from the ledger's own closed
            # map, never from a caller.
            try:
                rows = handle.ro_query(
                    f"MATCH (n:{label}) WHERE n.{prop} IS NOT NULL "
                    f"RETURN n.{prop} LIMIT $limit",
                    params={"limit": limit + 1},
                ).result_set
            except Exception as exc:
                per_label[label] = 0
                failed[label] = type(exc).__name__
                continue
            if len(rows) > limit:
                truncated.append(label)
                rows = rows[:limit]
            keys = [str(r[0]) for r in rows if r and r[0]]
            per_label[label] = len(keys)
            for key in keys:
                if read_ledger.record_stock(label, key, path=target,
                                            tenant_id=args.tenant):
                    recorded += 1
    finally:
        with contextlib.suppress(Exception):
            _client.close()
    out = {
        "recorded": recorded,
        "enumerated": sum(per_label.values()),
        # ⛔ NOT a rounding detail: a shortfall means the LEDGER refused lines
        # (its byte bound) and read recording is now compromised. Rendering it
        # as an ordinary count would hide the instrument disabling itself.
        "shortfall": sum(per_label.values()) - recorded,
        "per_label": per_label,
        "truncated": truncated,
        "failed": failed,
        "limit_per_label": limit,
        "ledger": str(target or read_ledger.ledger_path()),
        "tenant": args.tenant,
    }
    # ⛔ AN ENUMERATION THAT DID NOT RUN IS UNMEASURABLE, not an empty stock.
    # `main`'s error branch already turns any section's `error` into
    # `EXIT_UNMEASURABLE` (#13102 F5's rule, applied to this section too): without
    # it a total failure printed "0 of 0 enumerated … reached the ledger" and
    # exited 0, which a runbook checking the exit status reads as a measured,
    # genuinely empty graph — the opposite of what happened.
    if failed:
        out["error"] = (
            "stock enumeration FAILED for " + ", ".join(
                f"{label} ({exc})" for label, exc in failed.items())
            + " — the per-label query did not run, so the stock is UNMEASURED "
              "for those labels (not empty), and a rate computed over it reads "
              "low. Fix the query/permissions and re-run")
    elif out["enumerated"] and not recorded:
        # ⛔ AND A TOTAL REFUSAL IS THE SAME FAIL-OPEN ONE STEP OVER, which the
        # `shortfall` field and its ⚠️ line do NOT close: every key was
        # enumerated and NONE landed, so the ledger is refusing every write (its
        # byte bound, or an unwritable path) and the stock the seed rate and `f`
        # are divided by does not exist. A partial shortfall is a PARTIAL census
        # and keeps its warning; a total one exits `EXIT_UNMEASURABLE`, because a
        # runbook checks the EXIT STATUS and 0 reads as "measured, genuinely
        # empty graph" — the opposite of what happened.
        out["error"] = (
            f"the ledger REFUSED every stock write ({out['enumerated']} "
            f"enumerated, 0 recorded) — the stock is UNMEASURED, not empty, and "
            f"every rate divided by it reads n/a. Check "
            f"TORTOISE_READ_LEDGER_MAX_BYTES and that {out['ledger']} is "
            f"writable")
    return out


def _cold_section(args) -> dict:
    if args.restore_probe:
        return _restore_probe(args.graph_uri, args.graph, args.confirm_graph)
    return {
        "not_measured": ("run --restore-probe --graph-uri … --graph … "
                         "--confirm-graph <same graph> to time THIS graph"),
        "recorded_reference": RECORDED_COLD_RESTORE_S,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="tools/ram_window_census.py",
        description="Per-tenant demand census (#13084): query mix, seed hit "
                    "rate, touched-node share, cold-restore cost.",
    )
    ap.add_argument("--ledger", help="read-ledger JSONL to fold")
    ap.add_argument("--tenant", help="the tenant (org) to fold — f is per tenant")
    ap.add_argument("--window-days", type=float, default=None)
    ap.add_argument("--restore-probe", action="store_true",
                    help="time a DUMP -> RESTORE ... REPLACE of --graph "
                         "(rewritten in place; NO DEL)")
    ap.add_argument("--record-stock", action="store_true",
                    help="register the graph's keys as STOCK in the ledger — "
                         "the denominator the seed hit rate and f are divided "
                         "by (operator step; no PRODUCTION caller wrote it "
                         "before #15546). "
                         "Requires --ledger: it must be the file the doors "
                         "record into")
    ap.add_argument("--stock-limit", type=int, default=1_000_000,
                    help="cap the stock enumeration PER LABEL (default %(default)s); "
                         "a label that hits it is reported truncated")
    ap.add_argument("--graph-uri", default=None)
    ap.add_argument("--graph", default=None)
    ap.add_argument("--confirm-graph", default=None)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    if args.ledger and not args.tenant:
        print("--ledger requires --tenant: f and the mix are PER TENANT, and a "
              "union of tenants answers a question nobody asked", file=sys.stderr)
        return EXIT_USAGE
    if args.restore_probe and not (args.graph_uri and args.graph):
        print("--restore-probe requires --graph-uri and --graph",
              file=sys.stderr)
        return EXIT_USAGE
    if args.record_stock and not (args.graph_uri and args.graph and args.tenant):
        print("--record-stock requires --graph-uri, --graph and --tenant: the "
              "stock is written PER TENANT (a stock line with no tenant is a "
              "key in nobody's denominator)", file=sys.stderr)
        return EXIT_USAGE
    if args.record_stock and not args.ledger:
        # ⛔ THE DESTINATION IS NAMED, never inherited. Defaulted, it comes from
        # `read_ledger.ledger_path()` — derived from `TORTOISE_DB_URI` — while
        # the keys were enumerated from `--graph-uri`, so an operator pointing
        # one flag at a lane instance and leaving the other unset writes the
        # denominator into a DIFFERENT file than the doors record into, and the
        # rate stays `n/a` with no hole count to explain it (measured: the stock
        # landed in `$HOME/.tortoise/read_ledger-*.jsonl` for a
        # `docker://…:16399/…` graph).
        print("--record-stock requires --ledger: it must write the SAME file the "
              "doors record into. Pass the read ledger's own path — do not let "
              "it default, because the default is derived from TORTOISE_DB_URI "
              "while the keys come from --graph-uri, and a stock in the wrong "
              "file leaves the seed rate reading n/a", file=sys.stderr)
        return EXIT_USAGE
    if args.stock_limit < 1:
        print("--stock-limit must be positive (0 enumerates nothing and would "
              "report an empty stock as a measured one)", file=sys.stderr)
        return EXIT_USAGE

    report: dict = {"census": "ram_window", "issue": 13084}
    if args.record_stock:
        report["stock"] = _stock_section(args)
    if args.ledger:
        report.update(_ledger_section(args.ledger, args.tenant, args.window_days))
    if args.restore_probe:
        report["cold_restore"] = _cold_section(args)

    if args.json:
        print(json.dumps(report, indent=2))
    else:
        if report.get("error"):
            # ⛔ A MISSING/UNREADABLE LEDGER IS NOT A ZERO READING (#13102 F5).
            # This used to be json-only: the human render printed NOTHING and
            # the script still exited 0, so a census that measured nothing read
            # as a census that found nothing — the same rule the fold itself
            # asserts, broken one layer up.
            print(f"ledger          : {report['error']}")
        if "query_mix" in report:
            mix = report["query_mix"]
            print(f"tenant          : {report['tenant']}")
            print("query mix       : " + " · ".join(
                f"{k} {v:,}" for k, v in mix["counts"].items())
                + (f"  (+{mix['unattributed']:,} unattributed)"
                   if mix["unattributed"] else ""))
            seeds = report["seed_hit_rate"]
            rate = seeds["rate"]
            print("seed hit rate   : " + (f"{rate:.3f} ({seeds['hot']}/"
                                          f"{seeds['trials']})"
                                          if rate is not None else "n/a"))
            if seeds["unseeded"] or seeds["unstocked"]:
                # ⛔ PRINTED, not json-only: a bare `n/a` cannot be told apart
                # from "no traversals recorded yet". Since #15546 the seeded
                # traversal DOES record its start key, so `unseeded` now means
                # a caller that supplied no seed (no seeds found at all) rather
                # than "nothing in the tree records one"; `unstocked` still
                # means stock was never registered (`--record-stock` is the
                # operator step that does it). Same wording as the ledger CLI.
                print(f"⚠️ seed holes     : {seeds['unseeded']:,} traversal(s) "
                      f"with no seed key, {seeds['unstocked']:,} whose seed was "
                      f"never registered as stock — outside the rate, not "
                      f"counted as misses")
            f = report["touched_node_share"]
            print(f"touched share f : keys={f['f_keys']} bytes={f['f_bytes']} "
                  f"— {f['stock_keys']:,} stock keys, {f['read_keys']:,} read")
        cold = report.get("cold_restore")
        if cold:
            if cold.get("error"):
                print(f"cold restore    : {cold['error']}")
            else:
                del_s = cold.get("del_s")
                print(f"cold restore    : {cold['total_s']}s "
                      f"(dump {cold['dump_s']} · "
                      f"del {'n/a (RESTORE REPLACE, in place)' if del_s is None else del_s} · "
                      f"restore {cold['restore_s']}, indexes kept)")
        stock = report.get("stock")
        if stock:
            if stock.get("error"):
                print(f"stock           : {stock['error']}")
            else:
                parts = " · ".join(f"{k} {v:,}" for k, v in
                                   stock["per_label"].items() if v)
                # ⛔ TWO numbers, not one: `per_label` is what the GRAPH
                # enumerated, `recorded` is what the LEDGER accepted. Printing
                # the enumerated counts under a "recorded" headline is how a
                # refused write reads as a smaller population.
                print(f"stock           : {stock['recorded']:,} of "
                      f"{stock['enumerated']:,} enumerated key(s) reached the "
                      f"ledger for tenant {stock['tenant']} → "
                      f"{stock['ledger']}"
                      + (f"  ({parts})" if parts else ""))
                if stock.get("shortfall"):
                    print(f"⚠️ stock shortfall : {stock['shortfall']:,} key(s) "
                          f"were enumerated but NOT recorded — the ledger "
                          f"stops at TORTOISE_READ_LEDGER_MAX_BYTES (64 MiB "
                          f"default), and read recording may now be OFF. "
                          f"Rotate the ledger or raise the bound, then re-run: "
                          f"a short stock makes the seed rate and f read low, "
                          f"not clean")
                if stock["truncated"]:
                    # An enumeration that stopped early is a PARTIAL census and
                    # must read as one: the seed rate and `f` are divided by it.
                    print(f"⚠️ stock truncated: {', '.join(stock['truncated'])} "
                          f"returned more keys than the "
                          f"{stock['limit_per_label']:,}-key per-label cap — "
                          f"this stock is PARTIAL, so the denominators below "
                          f"are short by that much (raise --stock-limit)")
    # EVERY section that can fail is checked, not just the cold-restore probe
    # (#13102 F5: the ledger section's error was merged into `report` and
    # inspected by nothing, so `--ledger /nope.jsonl` exited OK and printed
    # nothing). Any error in any section is UNMEASURABLE, which is exactly what
    # ``EXIT_UNMEASURABLE`` exists for.
    cold = report.get("cold_restore")
    stock = report.get("stock")
    if (report.get("error")
            or (isinstance(cold, dict) and cold.get("error"))
            or (isinstance(stock, dict) and stock.get("error"))):
        return EXIT_UNMEASURABLE
    return EXIT_OK


if __name__ == "__main__":  # pragma: no cover - script entry point
    raise SystemExit(main())
