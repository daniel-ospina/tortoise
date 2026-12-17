#!/usr/bin/env python3
"""#13103 — FAULT-IN, measured end to end: a record-only match is found, has content, and is labelled.

WHAT THIS ANSWSERS
------------------
The acceptance for `#13103` is a CUSTOMER-VISIBLE behaviour, not a unit
assertion:

> *a search whose only match is a record-only node returns that node (with
> content), labelled as faulted in — and the graph stays inside the window.*

So this tool builds that situation for real and reports what happened:

* a REAL FalkorDB graph holding a resident population, and
* a REAL Postgres record holding the tenant, the resident rows, and **one node
  whose words occur in no graph node at all** (the "demoted" node — the shape the
  residency window produces: `#13989`'s usage-recency policy evicts it and the
  record still has it), plus, since `#15546`, a SECOND query whose words occur in
  the resident population as well — see `SATURATED_QUERY`, and
* the REAL code path: `search_engine.run_fts_query` with the REAL
  `record_lexical` searcher, then `sdk._fault_in_missing`, then
  `SearchResult.to_dict()`.

Nothing in the fault-in path is stubbed. The only thing this tool does NOT do is
drive `TortoiseSDK.search_knowledge` end to end, because that needs the full
Supabase schema (auth, graphs, api_keys, …) which a measurement box has no reason
to rebuild — the fusion and page-assembly it owns are UNCHANGED by this change,
and the three seams this change adds are all exercised here.

WHAT IT MEASURES
----------------
1. **The leg.** Query → does the record candidate generator return the needle?
2. **The tail.** Did `run_fts_query` append it to the graph's (empty) answer?
3. **The content.** Did `_fault_in_missing` get the needle's CONTENT back? A hit
   with a blank body is `#5090`'s Q2 defect at the answer surface, so this is the
   assertion that matters, not the id.
4. **The label.** Does the wire dict carry `residency: "faulted-in"` /
   `servedFrom: "record"` / `fallbackReason: "record-not-resident"`?
5. **The counter.** Is the rate COUNTED (`record_serve.fallback_counts()`), and is
   the reason NOT in `RECORD_ANSWERED_REASONS` (i.e. it can never be read as an
   established absence)?
6. **The cost, before/after.** The same statement with the GIN index present and
   dropped, warm connection pool — because the index decision is part of the
   design, not an optimisation (`#13103`: 0.03 s index-dropped vs 1.585 s with the
   fulltext index kept, and the kept-index path blocks other tenants).

USAGE
-----
    uv run python tools/fault_in_13103.py \\
        --record-dsn "postgresql://tortoise_record_app:…@127.0.0.1:5432/tortoise_test" \\
        --graph-host 127.0.0.1 --graph-port 16399 --graph-name g1 \\
        --org org1 --graph-id g1

Exit codes: ``0`` measured and consistent, ``3`` measured and INCONSISTENT (the
verdict is in the report), ``2`` usage / environment (no verdict — the tool could
not take its measurement, which is never a pass).

⛔ It arms the leg itself (``TORTOISE_RECORD_TEXT_LEG``) because measuring the
path is the whole point; it changes no product default and no window.
"""
from __future__ import annotations

import sys

# #5128: refuse a <3.12 interpreter BEFORE the imports below. This file's own
# module-level imports are 3.9-safe (`argparse`, `json`, `os`, `statistics`,
# `time`, `pathlib`; `psycopg2` is imported lazily), so the reason here is the
# repo contract (`pyproject` `requires-python = ">=3.12"`) plus the corpus rule
# `tests/test_entry_point_python_guard.py` applies to every `tools/` entry
# point — not an import that would fail first unattributed (the shape
# `tools/ci_selection.py` carries).
if sys.version_info < (3, 12):  # noqa: UP036 — intentional RUNTIME guard
    raise SystemExit(
        f"tools/fault_in_13103.py requires Python >= 3.12 (got "
        f"{sys.version_info[0]}.{sys.version_info[1]}) — run it as "
        f"`uv run python tools/fault_in_13103.py`"
    )

import argparse
import contextlib
import json
import os
import re
import statistics
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

#: The tenant + the needle, declared once so the seed and the assertions cannot
#: drift apart (a measurement whose fixture and threshold disagree is not a
#: measurement).
NEEDLE_ID = "pNEEDLE-13103"
NEEDLE_TEXT = "Zanzibari dhow charter departs at dawn from Nungwi"
#: The EMPTY-ANSWER query: words in the needle and in NO resident row, so the
#: graph's OR-union leg returns nothing and the tail fills a gap (#13103).
NEEDLE_QUERY = "departs at dawn from Nungwi"


def _resident_text(i: int) -> str:
    """A resident node's content — and it deliberately SHARES the needle's words.

    ⛔ THE TWO LEGS DO NOT TOKENISE ALIKE, and the fixture has to reflect that or
    the saturated arm measures the wrong thing. The graph leg runs
    ``build_or_query`` (an OR-union: R2 #1541's fix for RediSearch's strict AND),
    while the record leg runs Postgres ``plainto_tsquery`` (an AND of every
    term). So a query made of the needle's own words returns EVERY resident node
    that shares any of them and ONLY the nodes that hold all of them — which is
    the deployed probe exactly: the graph answers in full from its own window,
    the record mints the one row that contains the whole sentence.

    Identical vocabulary in both stores is therefore not fixture tidy-up: it is
    what makes the graph answer FULL while the record answers PRECISELY ONE row.
    """
    return (f"the zanzibari dhow charter was reviewed against vendor "
            f"invoices item {i}")
#: THE SATURATED QUERY — `#15546`'s shape, and the one this tool could not
#: measure before. `NEEDLE_QUERY` leaves the graph EMPTY, so the tail fires
#: trivially; that is `#13103`'s acceptance and it was already true. The deployed
#: probe is the harder one: the query matches the resident population as well, so
#: the graph's answer is FULL and a record-only node must still be found. This is
#: the probe's own query — the needle's words VERBATIM — and it works because the
#: resident population shares that vocabulary (`_resident_text`) while the record
#: leg's `plainto_tsquery` ANDs every term, so the graph fills `--limit` from its
#: own window and the record mints exactly the one row holding the whole sentence.
SATURATED_QUERY = NEEDLE_TEXT
RESIDENT_COUNT = 400
#: The committed migration chain that owns the record text indexes, ending at
#: `20261211000001_record_text_aliases.sql`. The active `:Point` index NAME is
#: derived from this chain rather than re-spelled here, so a later rename cannot
#: leave `_measure_index` dropping or expecting a stale name (#16597 review).
_TEXT_INDEX_MIGRATIONS = (
    "supabase/migrations/20261206000001_record_text_search_index.sql",
    "supabase/migrations/20261209000002_record_point_text_includes_quote.sql",
    "supabase/migrations/20261211000001_record_text_aliases.sql",
)


def _index_ddl_statements(path: Path) -> list[str]:
    """Extract executable index/ANALYZE statements from a committed migration."""
    code_only = "\n".join(
        line for line in path.read_text().splitlines()
        if not line.lstrip().startswith("--")
    )
    statements: list[str] = []
    for chunk in code_only.split(";"):
        stmt = chunk.strip()
        if stmt.upper().startswith(("DROP INDEX", "CREATE INDEX", "ANALYZE")):
            statements.append(stmt)
    return statements


def _derive_point_fts_index_names() -> tuple[str, tuple[str, ...]]:
    """Read the `:Point` GIN index names from the committed migration chain.

    Returns the ACTIVE name (the last `CREATE INDEX` on `public.point`) and every
    name the chain touches, so the `no_index` arm drops a superseded index too.
    """
    root = Path(__file__).resolve().parent.parent
    names: list[str] = []
    active = ""
    for rel_path in _TEXT_INDEX_MIGRATIONS:
        for stmt in _index_ddl_statements(root / rel_path):
            if not stmt.upper().startswith(("DROP INDEX", "CREATE INDEX")):
                continue
            if "public.point" not in stmt.lower():
                continue
            match = re.search(
                r"INDEX(?:\s+IF\s+(?:NOT\s+)?EXISTS)?\s+(?:public\.)?(\w+)",
                stmt, re.IGNORECASE,
            )
            if not match:
                continue
            name = match.group(1)
            if name not in names:
                names.append(name)
            if stmt.upper().startswith("CREATE INDEX"):
                active = name
    if not active or not names:
        raise RuntimeError(
            "no CREATE INDEX on public.point found in the text-index migrations")
    return active, tuple(names)


POINT_FTS_INDEX_NAME, _POINT_FTS_INDEX_NAMES = _derive_point_fts_index_names()


def _fail(msg: str) -> None:
    print(f"fault_in_13103: {msg}", file=sys.stderr)
    raise SystemExit(2)


def _seed_record(dsn: str, org: str, gid: str) -> dict:
    """Create the record side: the schema this leg needs, resident rows, the needle.

    ⛔ THE SCHEMA IS CREATED HERE ONLY SO THIS TOOL IS SELF-CONTAINED on a bare
    Postgres. On a real deployment the migrations own it, and the two index
    statements below are read from the committed migration rather than restated —
    an instrument that re-spells the DDL proves something about its own spelling
    (the `tools/vector_parity_13906.py` rule).
    """
    import psycopg2

    conn = psycopg2.connect(dsn)
    conn.autocommit = True
    cur = conn.cursor()
    cur.execute("""
        CREATE TABLE IF NOT EXISTS public.node_identity (
            org_id text NOT NULL, graph_id text NOT NULL,
            node_label text NOT NULL, node_key text NOT NULL,
            created_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (org_id, graph_id, node_label, node_key));
        CREATE TABLE IF NOT EXISTS public.point (
            org_id text NOT NULL, graph_id text NOT NULL,
            node_key text NOT NULL, node_label text NOT NULL DEFAULT 'Point',
            id text, content text, point_kind text, status text,
            created_at text, updated_at text, outdated boolean,
            search_keys text, quote text, props jsonb NOT NULL DEFAULT '{}'::jsonb,
            PRIMARY KEY (org_id, graph_id, node_key));
        CREATE TABLE IF NOT EXISTS public.object (
            org_id text NOT NULL, graph_id text NOT NULL, node_key text NOT NULL,
            node_label text NOT NULL DEFAULT 'Object',
            id text, name text, object_kind text, created_at text, title text,
            canonical_name text, props jsonb NOT NULL DEFAULT '{}'::jsonb,
            PRIMARY KEY (org_id, graph_id, node_key));
        CREATE TABLE IF NOT EXISTS public.subject (
            org_id text NOT NULL, graph_id text NOT NULL, node_key text NOT NULL,
            node_label text NOT NULL DEFAULT 'Subject',
            id text, name text, subject_kind text, superseded_by text,
            superseded_at text, props jsonb NOT NULL DEFAULT '{}'::jsonb,
            PRIMARY KEY (org_id, graph_id, node_key));
    """)
    # A fixture created by an earlier version has no `quote` column, and the
    # index migration chain below names it — add it before the DDL runs (#16597
    # review). Idempotent on a migrated deployment, where it already exists.
    cur.execute("ALTER TABLE public.point ADD COLUMN IF NOT EXISTS quote text")
    # The tenancy boundary the read door measures under: without RLS enabled and
    # the tenant policy, `tortoise_record_app` is not scoped and the EXPLAIN
    # below is not measuring an RLS-enforced plan (#16597). Mirrors
    # `20261025000001_record_tenancy_role_and_guc.sql` idempotently so the
    # self-contained bare-Postgres fixture is faithful to the deployment.
    cur.execute("""
        ALTER TABLE public.node_identity ENABLE ROW LEVEL SECURITY;
        DROP POLICY IF EXISTS node_identity_app_tenant ON public.node_identity;
        CREATE POLICY node_identity_app_tenant ON public.node_identity
            FOR ALL TO tortoise_record_app
            USING (org_id = current_setting('app.current_org_id', true))
            WITH CHECK (org_id = current_setting('app.current_org_id', true));
        ALTER TABLE public.point ENABLE ROW LEVEL SECURITY;
        DROP POLICY IF EXISTS point_app_tenant ON public.point;
        CREATE POLICY point_app_tenant ON public.point
            FOR ALL TO tortoise_record_app
            USING (org_id = current_setting('app.current_org_id', true))
            WITH CHECK (org_id = current_setting('app.current_org_id', true));
        ALTER TABLE public.object ENABLE ROW LEVEL SECURITY;
        DROP POLICY IF EXISTS object_app_tenant ON public.object;
        CREATE POLICY object_app_tenant ON public.object
            FOR ALL TO tortoise_record_app
            USING (org_id = current_setting('app.current_org_id', true))
            WITH CHECK (org_id = current_setting('app.current_org_id', true));
        ALTER TABLE public.subject ENABLE ROW LEVEL SECURITY;
        DROP POLICY IF EXISTS subject_app_tenant ON public.subject;
        CREATE POLICY subject_app_tenant ON public.subject
            FOR ALL TO tortoise_record_app
            USING (org_id = current_setting('app.current_org_id', true))
            WITH CHECK (org_id = current_setting('app.current_org_id', true));
        GRANT USAGE ON SCHEMA public TO tortoise_record_app;
        GRANT SELECT, INSERT, UPDATE, DELETE ON public.node_identity TO tortoise_record_app;
        GRANT SELECT, INSERT, UPDATE, DELETE ON public.point TO tortoise_record_app;
        GRANT SELECT, INSERT, UPDATE, DELETE ON public.object TO tortoise_record_app;
        GRANT SELECT, INSERT, UPDATE, DELETE ON public.subject TO tortoise_record_app;
    """)
    # The GIN indexes, verbatim from the committed migration chain (ending at
    # `point_text_fts_15708` in `20261211000001_record_text_aliases.sql`).
    repo_root = Path(__file__).resolve().parent.parent
    for rel_path in _TEXT_INDEX_MIGRATIONS:
        for statement in _index_ddl_statements(repo_root / rel_path):
            cur.execute(statement)

    cur.execute("DELETE FROM public.point WHERE org_id=%s AND graph_id=%s",
                (org, gid))
    cur.execute("DELETE FROM public.node_identity WHERE org_id=%s AND graph_id=%s",
                (org, gid))
    for i in range(RESIDENT_COUNT):
        cur.execute(
            "INSERT INTO public.node_identity (org_id, graph_id, node_label, node_key) "
            "VALUES (%s,%s,'Point',%s) ON CONFLICT DO NOTHING",
            (org, gid, f"p{i}"))
    cur.executemany(
        "INSERT INTO public.point (org_id, graph_id, node_key, id, content, "
        "point_kind, status, created_at, search_keys) "
        "VALUES (%s,%s,%s,%s,%s,'fact','live','2026-01-01','kw') "
        "ON CONFLICT DO NOTHING",
        [(org, gid, f"p{i}", f"p{i}", _resident_text(i))
         for i in range(RESIDENT_COUNT)])
    # THE NEEDLE — record-only. `NEEDLE_QUERY`'s words appear in NO resident row
    # (that is the empty-answer arm); the residents deliberately DO share the
    # words of `SATURATED_QUERY`, which is what fills the graph for the second
    # arm. Both properties are load-bearing and neither is incidental.
    cur.execute(
        "INSERT INTO public.node_identity (org_id, graph_id, node_label, node_key) "
        "VALUES (%s,%s,'Point',%s) ON CONFLICT DO NOTHING", (org, gid, NEEDLE_ID))
    cur.execute(
        "INSERT INTO public.point (org_id, graph_id, node_key, id, content, "
        "point_kind, status, created_at, search_keys) "
        "VALUES (%s,%s,%s,%s,%s,'fact','live','2026-01-02','dhow zanzibari nungwi') "
        "ON CONFLICT DO NOTHING",
        (org, gid, NEEDLE_ID, NEEDLE_ID, NEEDLE_TEXT))
    cur.execute("ANALYZE public.point")
    cur.execute("SELECT count(*) FROM public.point WHERE org_id=%s AND graph_id=%s",
                (org, gid))
    total = cur.fetchone()[0]
    cur.close()
    conn.close()
    return {"record_points": total}


def _seed_graph(host: str, port: int, name: str, org: str, gid: str) -> dict:
    """Create the CACHE side: a resident population that does NOT hold the needle.

    The window's shape, faithfully: the graph holds the resident rows, the record
    holds everything, and the needle is on the record side only.
    """
    from types import SimpleNamespace

    from falkordb import FalkorDB

    from tools.projection_eviction_shadow import _unwind_create
    from tortoise.projection import (
        FalkorProjection,
        _bounded_server_socket_kwargs,
    )

    # ⛔ THE CLIENT IS BOUNDED ON THE PRODUCT'S ONE RESOLVER (#3065/#8118):
    # ``falkordb.FalkorDB`` defaults ``socket_timeout=None`` and hands it to
    # redis-py explicitly, so a raw client is not "5 s by default" — it is
    # UNBOUNDED, and a stalled engine parks this probe in ``recv()`` forever
    # (alive, 0% CPU, no error, no log), which on a measurement tool reads as a
    # hang rather than as a refusal. Re-spelling the literals here would be the
    # #8118 defect this resolver exists to end.
    g = FalkorDB(host=host, port=port,
                 **_bounded_server_socket_kwargs()).select_graph(name)
    # ⛔ THE WRITES GO THROUGH `_unwind_create` — the batching primitive
    # `projection_eviction_shadow.build_graph` already uses for this exact fixture
    # shape. Its contract is "a handle exposing `.g` as the statement door", which
    # the raw `falkordb.Graph` satisfies through this one-line adapter, so this tool
    # imports the primitive rather than spelling a second copy of the write — the
    # `graph_topology_census` precedent (primitives are imported, not re-spelled).
    # `_unwind_create` always binds `$rows`, and the wipe reads none of it: binding
    # a parameter a statement does not reference is a no-op, which is why the row
    # list is a single placeholder rather than a real population.
    door = SimpleNamespace(g=g)
    _unwind_create(door, "MATCH (n) DETACH DELETE n", [{}])
    # ⛔ `p7` IS DELIBERATELY NOT WRITTEN. It is the "a key the policy chose"
    # shape made concrete: zero reads (the coldest thing the usage-recency
    # policy can be given), present in the record, ABSENT from the graph. The
    # window's outcome, by construction, without needing a byte-budget sweeper
    # to act on a fixture that measures 0 MB.
    resident = [
        {"id": f"p{i}", "c": _resident_text(i)}
        for i in range(RESIDENT_COUNT) if i != 7
    ]
    _unwind_create(
        door,
        "UNWIND $rows AS r "
        "CREATE (:Point {id: r.id, content: r.c, pointKind: 'fact'})",
        resident)
    # ⛔ THE GRAPH'S OWN LEG NEEDS ITS INDEX or it cannot answer AT ALL, and the
    # SATURATED arm (#15546) is only meaningful when it does: an unindexed graph
    # returns `empty_results` for every query, so "the graph came up short" would
    # be a property of the FIXTURE rather than of the window, and the arm would
    # pass for the wrong reason. `run_fts_query` calls
    # `db.idx.fulltext.queryNodes('Point', $query)`, so the index is created on
    # the field that query reads.
    # FalkorDB refuses a second index on the same attribute, and a re-run of this
    # tool against the same graph is the normal case — so "already indexed" is a
    # no-op, not a failure.
    # ⛔ THE PRODUCT'S OWN DDL-FIRST HELPER, NOT A HAND-SPELLED PROCEDURE CALL
    # (#H05). The procedure form this tool used to spell here — the SINGLE-field
    # `CALL db.idx.fulltext.createNodeIndex('Point', 'content')` — is REJECTED
    # outright by FalkorDB 6.x ("Received 2 arguments ... expected at most 1",
    # recorded with that elision in `tests/test_indexes.py`'s `#H05 / #6380` block,
    # measured 2026-10-12 on falkordb/falkordb:latest, graph module ver 60002),
    # where it leaves the index SILENTLY ABSENT — indistinguishable, on this
    # measurement arm, from "the graph came up short". `_create_fulltext_index`
    # tries the Cypher-native DDL first (accepted by 4.16.7/4.20.x/6.0.0) and keeps
    # the procedure only as the fallback for engines that register it, and it is
    # called unbound here for the reason the tests call it that way: its whole
    # contract is a handle exposing `.g` as the statement door, which is the
    # adapter `door` already is.
    with contextlib.suppress(Exception):
        FalkorProjection._create_fulltext_index(door, "Point", ["content"])
    counted = g.ro_query("MATCH (n:Point) RETURN count(n)").result_set
    return {"graph_points": counted[0][0] if counted else 0,
            "graph": g}


def _measure_leg(scope, query: str, limit: int) -> dict:
    """The record candidate generator alone — does it return the needle?"""
    from tortoise import record_lexical as rt

    t0 = time.perf_counter()
    rows = rt.text_search(scope, "point", query, limit)
    elapsed_ms = (time.perf_counter() - t0) * 1000
    return {"rows": rows, "count": len(rows), "cold_ms": elapsed_ms}


def _measure_tail(graph, scope, query: str, limit: int, sdk_like=None,
                  leg_budget_ms: int = 500, routed: dict | None = None) -> dict:
    """`run_fts_query` WITH the fault-in tail, through the SEARCH DOOR.

    ⛔ THROUGH THE DOOR, not `rt.searcher(...)` directly. The door
    (``sdk._record_lexical_searcher``) is the only place the router's decision is
    acted on and the only place ``residency_reason`` / ``residency_source`` are
    attached, so a probe that built the searcher itself measured a leg no search
    ever calls — and was blind, by construction, to the fields this change adds.
    Routing is the behaviour under test; measuring around it is how a probe
    reports on a path production does not take.
    """
    from types import SimpleNamespace

    from tortoise.sdk import _record_lexical_searcher
    from tortoise.search_engine import run_fts_query

    # ⛔ PRODUCTION'S BUDGET, not `None`. The door's `timeout_ms` is the leg's
    # whole budget (`VECTOR_LEG_BUDGET_MS`, 500 ms) and it tightens
    # `open_record`'s per-statement bound; passing `None` falls back to the door
    # CEILING (`RECORD_STATEMENT_TIMEOUT_MS`, 15 000 ms) and measures a read no
    # search ever makes — and would hide the folded arm's per-statement
    # multiplier behind a budget that never trips it.
    door_verdict: dict = {}
    pg_text = _record_lexical_searcher(
        sdk_like, timeout_ms=leg_budget_ms,
        projection=SimpleNamespace(g=graph), out=door_verdict)
    # ⛔ A MISSING SEARCHER IS DECIDED FIRST, and as a CHECK rather than an abort:
    # a door that hands back nothing while the router said `fetch-record` is a
    # MEASURED product inconsistency, so it belongs in the report at exit 3 — not
    # in "no verdict" at exit 2, which is for a measurement that could not be
    # taken. (Bailing out here also skipped every later arm and never emitted the
    # `route` field the message pointed at.)
    # ⛔ AND THE DOOR NOW SAYS WHICH `None` IT MEANT (#15546 review): a `serve`
    # route is a DECISION and arrives as `declined_reason`, so the artifact can
    # name it instead of leaving four causes folded into one. ⚠️ "No
    # `declined_reason`", never "an empty sink": `set_read_route` fills the sink
    # with the declaration provenance BEFORE the searcher is built, so a
    # tenant-less read leaves it populated and only this key absent — the "no key
    # vs never filled" distinction its own `out` contract exists to keep.
    if pg_text is None:
        return {"rows": [], "leg_trace": [], "warm_ms": 0.0,
                "door": _door_payload(None, routed, door_verdict)}
    # ⛔ AND THE DOOR WAS ASKED, SO ITS ANSWER MUST BE THE ROUTER'S. A door that
    # stopped consulting the router (always returning a searcher when armed)
    # leaves every downstream check green — the tail still finds the needle — so
    # the routing half of this change would be reported, never measured.
    leg_trace: list[dict] = []
    t0 = time.perf_counter()
    rows = run_fts_query(graph, query, entity_type="point", limit=limit,
                         timeout_ms=5000, leg_trace=leg_trace, pg_text=pg_text)
    elapsed_ms = (time.perf_counter() - t0) * 1000
    return {"rows": rows, "leg_trace": leg_trace, "warm_ms": elapsed_ms,
            "door": _door_payload(pg_text, routed, door_verdict)}


def _measure_fault_in(sdk_like, org: str, gid: str, ids: list[str]) -> dict:
    """`_fault_in_missing` — the content + the label, from the record."""
    from tortoise.sdk import _fault_in_missing

    t0 = time.perf_counter()
    entries = _fault_in_missing(sdk_like, "point", ids)
    elapsed_ms = (time.perf_counter() - t0) * 1000
    return {"entries": entries, "warm_ms": elapsed_ms}


def _measure_wire(entry: dict, pid: str) -> dict:
    """What the CUSTOMER sees — `SearchResult.to_dict()` for a faulted-in hit."""
    from tortoise.search_engine import SearchResult, SearchScores

    result = SearchResult(
        id=pid, content=entry["content"], point_kind=entry["kind"],
        scores=SearchScores(rrf=0.5), residency=entry.get("residency", ""))
    return result.to_dict()


def _plan_nodes(plan: object) -> list[dict]:
    """Every plan node in an `EXPLAIN (FORMAT JSON)` result, flattened."""
    found: list[dict] = []

    def walk(node: object) -> None:
        if isinstance(node, list):
            for item in node:
                walk(item)
            return
        if not isinstance(node, dict):
            return
        if "Node Type" in node:
            found.append(node)
        for value in node.values():
            if isinstance(value, (dict, list)):
                walk(value)

    walk(plan)
    return found


def _format_plan_lines(plan: object) -> list[str]:
    """Compact human-readable plan tree from `EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON)`."""
    if isinstance(plan, str):
        plan = json.loads(plan)
    root = plan[0] if isinstance(plan, list) and plan else plan
    if not isinstance(root, dict):
        return []
    lines: list[str] = []

    def render(node: dict, depth: int) -> None:
        prefix = f"{'  ' * depth}{'-> ' if depth else ''}"
        node_type = node.get("Node Type", "?")
        target = ""
        if node.get("Index Name"):
            target = f" on {node['Index Name']}"
        elif node.get("Relation Name"):
            target = f" on {node['Relation Name']}"
        metrics: list[str] = []
        if "Actual Total Time" in node:
            metrics.append(f"actual={node['Actual Total Time']}ms")
        if "Actual Rows" in node:
            metrics.append(f"rows={node['Actual Rows']}")
        if node.get("Rows Removed by Filter"):
            metrics.append(f"removed={node['Rows Removed by Filter']}")
        hit = node.get("Shared Hit Blocks")
        read = node.get("Shared Read Blocks")
        if hit is not None or read is not None:
            metrics.append(f"buffers(hit={hit or 0},read={read or 0})")
        suffix = f" ({', '.join(metrics)})" if metrics else ""
        lines.append(f"{prefix}{node_type}{target}{suffix}")
        for key in ("One-Time Filter", "Index Cond", "Recheck Cond", "Filter"):
            if node.get(key):
                lines.append(f"{'  ' * (depth + 1)}{key}: {node[key]}")
        for child in node.get("Plans") or ():
            if isinstance(child, dict):
                render(child, depth + 1)

    top_plan = root.get("Plan")
    if isinstance(top_plan, dict):
        render(top_plan, 0)
    if "Planning Time" in root:
        lines.append(f"Planning Time: {root['Planning Time']} ms")
    if "Execution Time" in root:
        lines.append(f"Execution Time: {root['Execution Time']} ms")
    return lines


def _analyze_lexical_plan(
    raw_plan: object,
    *,
    expected_index: str = POINT_FTS_INDEX_NAME,
    table: str = "point",
    role: str | None = None,
    rls_posture: dict | None = None,
) -> dict:
    """Grade an `EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON)` plan for FTS GIN use."""
    parsed = json.loads(raw_plan) if isinstance(raw_plan, str) else raw_plan
    root = parsed[0] if isinstance(parsed, list) and parsed else {}
    nodes = _plan_nodes(parsed)
    scan_nodes = [
        {
            "node_type": n.get("Node Type"),
            "relation": n.get("Relation Name"),
            "index_name": n.get("Index Name"),
            "actual_rows": n.get("Actual Rows"),
            "rows_removed_by_filter": n.get("Rows Removed by Filter"),
            "actual_total_time_ms": n.get("Actual Total Time"),
            "shared_hit_blocks": n.get("Shared Hit Blocks"),
            "shared_read_blocks": n.get("Shared Read Blocks"),
        }
        for n in nodes
        if "Scan" in str(n.get("Node Type") or "")
    ]
    index_scans = sorted({
        f"{n['node_type']} on {n['index_name']}"
        for n in scan_nodes
        if n.get("index_name")
    })
    bitmap_index_scan_on_expected = any(
        n.get("node_type") == "Bitmap Index Scan"
        and n.get("index_name") == expected_index
        for n in scan_nodes
    )
    seq_scans = [
        n for n in scan_nodes
        if n.get("node_type") == "Seq Scan" and n.get("relation") in (None, table)
    ]
    uses_expected_index = bitmap_index_scan_on_expected and not seq_scans

    fallback_parts: list[str] = []
    if not uses_expected_index:
        for n in scan_nodes:
            ntype = n.get("node_type")
            if ntype == "Seq Scan":
                fallback_parts.append(
                    f"Seq Scan on {n.get('relation') or table}")
            elif n.get("index_name") and n.get("index_name") != expected_index:
                fallback_parts.append(f"{ntype} on {n['index_name']}")
        if not fallback_parts:
            fallback_parts = [
                f"{n['node_type']} on {n.get('index_name') or n.get('relation') or table}"
                for n in scan_nodes
            ]
    fallback_scan = ", ".join(dict.fromkeys(fallback_parts)) if fallback_parts else None

    posture = dict(rls_posture or {})
    rls_label = "RLS enforced" if posture.get("rls_enforced") else "RLS not enforced"
    role_label = role or "unknown"
    if uses_expected_index:
        verdict = (
            f"OK: Bitmap Index Scan on {expected_index} under {role_label} "
            f"({rls_label})"
        )
    else:
        verdict = (
            f"FALLBACK: expected Bitmap Index Scan on {expected_index} under "
            f"{role_label} ({rls_label}), got {fallback_scan or 'no scan node'}"
        )

    return {
        "role": role,
        "rls_posture": posture,
        "expected_index": expected_index,
        "bitmap_index_scan_on_expected": bitmap_index_scan_on_expected,
        "uses_expected_index": uses_expected_index,
        "scan_nodes": scan_nodes,
        "index_scans": index_scans,
        "fallback_scan": fallback_scan,
        "planning_time_ms": root.get("Planning Time") if isinstance(root, dict) else None,
        "execution_time_ms": root.get("Execution Time") if isinstance(root, dict) else None,
        "plan": _format_plan_lines(parsed),
        "verdict": verdict,
    }


def _explain_lexical_plan(
    scope,
    query: str,
    limit: int,
    *,
    record_dsn: str | None = None,
    expected_index: str = POINT_FTS_INDEX_NAME,
) -> dict:
    """`EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON)` of `text_statement` under RLS.

    ⛔ MUST RUN THROUGH THE NON-BYPASSING READ DOOR (`open_record` +
    `scope_connection`), NEVER `seed_dsn` (#16597). Planning as the table owner
    bypasses Row-Level Security and hides PostgreSQL's non-LEAKPROOF pushdown
    barrier (`to_tsvector`, `@@` / `ts_match_vq`, and `props->>'_aliasText'`
    all have `proleakproof = false`), which can block `Bitmap Index Scan` on
    `point_text_fts_15708` under `tortoise_record_app`. `scope_connection` sets
    transaction-local `app.current_org_id` and refuses superuser, `BYPASSRLS`,
    member-of-bypass, and table-owner roles before EXPLAIN executes.
    """
    from tortoise import record_lexical as rt
    from tortoise.record_projection import scope_connection
    from tortoise.record_serve import open_record

    built = rt.text_statement("point", scope, query, limit)
    if built is None:
        raise ValueError(
            "record_lexical.text_statement returned None for label 'point'")
    statement, params = built

    conn = open_record(record_dsn)
    try:
        cur = scope_connection(conn, scope.org_id)
        cur.execute(
            "SELECT current_user, r.rolsuper, r.rolbypassrls, "
            "COALESCE(("
            "  SELECT c.relrowsecurity "
            "    FROM pg_class c "
            "    JOIN pg_namespace n ON n.oid = c.relnamespace "
            "   WHERE n.nspname = 'public' AND c.relname = 'point'"
            "), false) AS table_rls_enabled, "
            "current_setting('app.current_org_id', true) AS scoped_org_id "
            "FROM pg_roles r WHERE r.rolname = current_user"
        )
        posture_row = cur.fetchone()
        if isinstance(posture_row, dict):
            role = posture_row.get("current_user")
            rolsuper = bool(posture_row.get("rolsuper"))
            rolbypassrls = bool(posture_row.get("rolbypassrls"))
            table_rls_enabled = bool(posture_row.get("table_rls_enabled"))
            scoped_org_id = posture_row.get("scoped_org_id")
        elif posture_row:
            role, rolsuper, rolbypassrls, table_rls_enabled, scoped_org_id = (
                posture_row[0],
                bool(posture_row[1]),
                bool(posture_row[2]),
                bool(posture_row[3]),
                posture_row[4],
            )
        else:
            role = None
            rolsuper = False
            rolbypassrls = False
            table_rls_enabled = False
            scoped_org_id = None

        rls_posture = {
            "rolsuper": rolsuper,
            "rolbypassrls": rolbypassrls,
            "table_rls_enabled": table_rls_enabled,
            "rls_enforced": bool(
                table_rls_enabled and not rolsuper and not rolbypassrls
            ),
            "scoped_org_id": scoped_org_id,
        }

        cur.execute(
            "EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + statement, params
        )
        raw_plan = cur.fetchone()[0]
    finally:
        with contextlib.suppress(Exception):
            conn.rollback()
        with contextlib.suppress(Exception):
            conn.close()

    return _analyze_lexical_plan(
        raw_plan,
        expected_index=expected_index,
        table="point",
        role=role,
        rls_posture=rls_posture,
    )


def _measure_index(scope, query: str, limit: int, seed_dsn: str,
                   samples: int = 5, *, record_dsn: str | None = None) -> dict:
    """Warm-pool latency WITH and WITHOUT the GIN index — the before/after.

    ⛔ `ANALYZE` runs after the drop AND after the restore, because the planner's
    estimate is what decides the plan: measured, the index WITHOUT statistics is
    SLOWER than no index (146.8 ms vs 139.7 ms) because the planner prefers the
    tenant-key index and filters the whole population while holding the GIN index
    it should have used.

    ⛔ DDL + `ANALYZE` run on `seed_dsn` (the table owner), then that connection
    is CLOSED before `EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON)` runs through the
    non-bypassing read door (`record_dsn` / `tortoise_record_app` +
    `scope_connection`, #16597).
    """
    import psycopg2

    from tortoise import record_lexical as rt
    from tortoise import record_writer as rw

    results: dict[str, object] = {}
    conn = psycopg2.connect(seed_dsn)  # DDL + ANALYZE ONLY: the owner, never EXPLAIN
    try:
        conn.autocommit = True
        cur = conn.cursor()
        # ⛔ THE INDEX IS DERIVED FROM THE ONE DECLARATION, never re-spelled here
        # (#15597 review round 2, updated to `point_text_fts_15708` for #15708 /
        # #16597). The expression comes from `LABEL_SERVED`, the same derivation
        # `tools/pg_text_parity_15597.py` uses.
        _table, _key, _expr, _recency, _extra = rt.LABEL_SERVED["point"]
        _index_expr = _expr.replace("t.", "")
        _drop_all = [
            f"DROP INDEX IF EXISTS public.{name}" for name in _POINT_FTS_INDEX_NAMES
        ]
        for arm, statements in (
            ("with_index", ["ANALYZE public.point"]),
            ("no_index", [*_drop_all, "ANALYZE public.point"]),
            ("restored", [
                f"CREATE INDEX IF NOT EXISTS {POINT_FTS_INDEX_NAME} ON public.point "
                f"USING gin (to_tsvector('simple', {_index_expr}))",
                "ANALYZE public.point"]),
        ):
            # Release parked INTRANS read-pool connections before DDL takes
            # AccessExclusiveLock on `public.point` (otherwise DROP/CREATE INDEX
            # self-deadlocks on our own pooled reader; the arm re-warms below).
            if any(s.upper().startswith(("DROP ", "CREATE ")) for s in statements):
                with contextlib.suppress(Exception):
                    rw._release_pooled_connections()
            for statement in statements:
                cur.execute(statement)
            _ = rt.text_search(
                scope, "point", "warm the pool", limit, record_dsn=record_dsn
            )
            times = []
            for _ in range(samples):
                t0 = time.perf_counter()
                rt.text_search(scope, "point", query, limit, record_dsn=record_dsn)
                times.append((time.perf_counter() - t0) * 1000)
            results[arm] = {
                "median_ms": round(statistics.median(times), 2),
                "min_ms": round(min(times), 2),
                "samples": [round(t, 2) for t in times],
            }
        cur.close()
    finally:
        conn.close()

    # ⛔ PLAN **THE MODULE'S OWN STATEMENT** UNDER THE NON-BYPASSING RLS ROLE
    # (`tortoise_record_app` via `open_record` + `scope_connection`), never on
    # `seed_dsn` (#16597).
    explain = _explain_lexical_plan(
        scope,
        query,
        limit,
        record_dsn=record_dsn,
        expected_index=POINT_FTS_INDEX_NAME,
    )
    results["plan"] = explain["plan"]
    results["explain"] = explain
    return results



def _door_payload(pg_text, routed: dict | None, verdict: dict | None = None) -> dict:
    """What the DOOR supplied, recorded in one shape for every arm.

    ``expects_searcher`` is ``route.fetches_record`` — the router's own verdict on
    whether the record should answer — and ⛔ that is NOT ``reason is not None``:
    a legitimate ``serve`` route also carries a reason, so keying on the reason
    alone reports a correct ``None`` as a door failure (the false fire this check
    was written to remove). ``routed=None`` means the arm did not ask the router at
    all, which is NOT a pass either — ``_door_supplies`` / ``_door_matches_router`` say so
    rather than silently returning True.

    ⛔ ``verdict`` is the door's OWN sink (``sdk._record_lexical_searcher(out=...)``)
    and it is the only place a STAND-DOWN is NAMED: on a ``serve`` route there is
    no searcher to carry ``residency_reason``, so without this the artifact could
    say "no searcher" and not whether that was a decision or a failure. ⚠️ It is
    ``declined_reason``, never "the sink is empty" — the sink also carries the
    declaration provenance on every ASSESSED arm.
    """
    verdict = verdict or {}
    return {"supplied": pg_text is not None,
            "reason": getattr(pg_text, "residency_reason", None),
            "expected": routed["reason"] if routed else None,
            "expects_searcher": bool(routed["fetches_record"]) if routed else None,
            "declined": verdict.get("declined_reason"),
            "declaration_source": verdict.get("declaration_source"),
            "declaration_read": verdict.get("declaration_read")}


def _door_supplies(measured: dict) -> bool:
    """Did the DOOR hand back a searcher exactly when the router routed to it?"""
    door = measured.get("door") or {}
    if door.get("expects_searcher") is None:
        # The arm never asked the router: no verdict, and `False` is the honest
        # value — an unasked check is not a pass.
        return False
    return bool(door["supplied"]) == bool(door["expects_searcher"])


def _door_matches_router(measured: dict) -> bool:
    """Does the searcher's own reason equal the router's? See `_door_payload`."""
    door = measured.get("door") or {}
    if door.get("expects_searcher") is None:
        return False
    if not door["expects_searcher"]:
        # The router said `serve`, so no searcher should exist and there is no
        # reason to compare — the supply check owns that half.
        return True
    return bool(door.get("supplied")) and door.get("reason") == door.get("expected")


def _measure_window(graph, seeded_handle, org: str, gid: str, name: str,
                    limit: int, routed: dict | None = None) -> dict:
    """Close the window with `#13989`'s OWN policy, then search through it.

    ⛔ THIS INVENT NO POLICY. `projection_eviction.make_room` is the merged
    working-set sweeper (#13989: usage-recency + the `Object`/`Subject`/`Source`
    booster) and `cache_evictor.evict` underneath it refuses unless the RECORD can
    serve each node (`#10976`: *"Evicting a node whose only copy is the graph
    destroys it"*). This arm runs it for real — `dry_run=False` — over a
    one-pass, whole-population fold, and then asks the search the only question
    that matters: a node that WAS resident and is now only in the record, can it
    still be found?

    Why the fold is built here rather than read: this fixture has no read ledger
    (`#14011` forbids the tenant-wide ledger as a product input), so every key is
    credited with zero reads — which is exactly "never served", i.e. the coldest
    thing the policy can be given, and the same shape
    `tools/projection_eviction_shadow.py` constructs for its one-key arm.
    """
    from tortoise.graph_storage import measure_projection_storage
    from tortoise.projection_eviction import make_room
    from tortoise.read_ledger import LedgerFold, StockRow

    class _Proj:
        # `measure_projection_storage` reads `proj.db` (the CLIENT) and
        # `proj.graph_name`. `falkordb.Graph` carries its client on `.connection`
        # in some versions and on `._falkordb`/`.client` in others, so resolve it
        # rather than assume one — a measurement that cannot read its own bound is
        # a refusal, not a zero (`graph_storage._failed_reading`).
        db = getattr(graph, "connection", None) or getattr(
            graph, "_falkordb", None) or getattr(graph, "client", None)
        graph_name = name

    rows = {}
    for i in range(RESIDENT_COUNT):
        rows[(None, "Point", f"p{i}")] = StockRow(
            label="Point", key=f"p{i}", read_count=0, last_read_at=None,
            first_written_at="2026-01-01T00:00:00Z")
    fold = LedgerFold(rows=rows)

    reading = measure_projection_storage(_Proj())
    before = len(graph.ro_query("MATCH (n:Point) RETURN n").result_set)
    # ⛔ `make_room` is a BYTE-budget sweeper: its exit condition is
    # `before_mb <= target_mb`, so a fixture that measures 0 MB is inside ANY
    # target and correctly evicts nothing. That is a NO-VERDICT for this arm, not
    # a FAIL — so the target is derived from the reading (half of it) and the
    # reading is published, and the arm says which of the two it got. (The owner's
    # ruling is that the ENFORCED unit is ENTRIES, `TORTOISE_CACHE_MAX_NODES`, not
    # bytes; this arm drives the byte side because that is the API the merged
    # policy exposes.)
    target = round(reading.total_mb * 0.5, 4)
    report = make_room(
        graph, target_mb=target,
        measure=lambda: measure_projection_storage(_Proj()),
        # The record gate: every resident node in this fixture HAS a record row (by
        # construction — that is what makes it evictable at all).
        record_probe=lambda candidate: True,
        folded=fold, tenant=None, batch=500, max_passes=2, dry_run=False)
    after = len(graph.ro_query("MATCH (n:Point) RETURN n").result_set)

    # ⛔ THE QUESTION AFTER THE WINDOW CLOSED. `p7` was RESIDENT and the sweep just
    # removed it; its words are now record-only. If the search cannot find it, the
    # window deleted data from the customer's point of view.
    from tortoise.search_engine import run_fts_query

    class _Scope:
        org_id = org
        graph_id = gid

    # ⛔ THE DOOR, like `_measure_tail` — otherwise this arm reports
    # `nonresident_key_still_found` for a leg production never hands to a search
    # (the router may route `serve`, where the search gets NO searcher at all).
    from types import SimpleNamespace

    from tortoise.sdk import _record_lexical_searcher

    class _SdkLike:
        _record_tenant = (org, gid)

    door_verdict: dict = {}
    pg_text = _record_lexical_searcher(
        _SdkLike(), timeout_ms=500, projection=SimpleNamespace(g=graph),
        out=door_verdict)
    if pg_text is None:
        # ⛔ THE SWEEP ALREADY RAN (`dry_run=False` above), so its evidence must
        # survive a door that then supplied nothing: reporting a bare dict here made
        # `main` publish "the fixture measures 0 MB" — a diagnosis about the
        # fixture — for a routing failure, on a run that demonstrably evicted.
        return {
            "measured_mb": round(reading.total_mb, 4),
            "target_mb": target,
            "before_nodes": before, "after_nodes": after,
            "removed": report.removed, "passes": report.passes,
            "report_reason": report.reason,
            "search_after_eviction": [],
            "nonresident_key_still_found": False,
            "door": _door_payload(None, routed, door_verdict),
        }
    after_rows = run_fts_query(graph, "vendor invoices item 7", entity_type="point",
                               limit=limit, timeout_ms=5000, pg_text=pg_text)
    return {
        "measured_mb": round(reading.total_mb, 4),
        "target_mb": target,
        "before_nodes": before, "after_nodes": after,
        "removed": report.removed, "passes": report.passes,
        "report_reason": report.reason,
        "search_after_eviction": [r[0] for r in after_rows][:10],
        # ⛔ NON-VACUOUS: `p7` is not in the graph at all (see `_seed_graph`), so
        # this is only true if the record answered it.
        "nonresident_key_still_found": any(r[0] == "p7" for r in after_rows),
        "door": _door_payload(pg_text, routed, door_verdict),
    }

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--record-dsn", default=os.environ.get("TORTOISE_RECORD_DSN"))
    #: The DSN that may CREATE the fixture. ⛔ Separate on purpose: the READ door
    #: refuses a role that can bypass RLS (`record_projection._apply_tenant_scope`,
    #: the #15170 lesson), so a measurement that seeded and read through ONE
    #: superuser DSN would be measuring a door the product cannot open. Seeding
    #: takes the owner; reading takes `tortoise_record_app`.
    parser.add_argument("--seed-dsn", default=None,
                        help="owner DSN for the fixture (default: --record-dsn)")
    parser.add_argument("--graph-host", default="127.0.0.1")
    parser.add_argument("--graph-port", type=int, default=6379)
    parser.add_argument("--graph-name", default="g1")
    parser.add_argument("--org", default="org1")
    parser.add_argument("--graph-id", default="g1")
    parser.add_argument("--limit", type=int, default=10)
    parser.add_argument("--skip-window-arm", action="store_true",
                        help="skip the eviction arm (it DELETES graph nodes)")
    parser.add_argument("--skip-index-arms", action="store_true",
                        help="skip the DDL-taking latency arms (they DROP and "
                             "recreate the index)")
    parser.add_argument("--json-out")
    args = parser.parse_args(argv)

    if not args.record_dsn:
        _fail("no --record-dsn (or TORTOISE_RECORD_DSN): this measures the "
              "record-served leg, so there must be a record to serve it")
    os.environ["TORTOISE_RECORD_DSN"] = args.record_dsn
    # ⛔ The tool arms the leg because measuring it is the point. It changes no
    # product default: the feature is default-OFF and this is a local process.
    os.environ["TORTOISE_RECORD_TEXT_LEG"] = "1"

    from tortoise import record_lexical, record_serve

    record = _seed_record(args.seed_dsn or args.record_dsn, args.org, args.graph_id)
    seeded = _seed_graph(args.graph_host, args.graph_port, args.graph_name,
                         args.org, args.graph_id)
    graph = seeded.pop("graph")

    class _Scope:
        org_id = args.org
        graph_id = args.graph_id

    scope = _Scope()

    # The SDK shape `_fault_in_missing` needs: it reads the CARRIED tenant
    # (`_record_tenant`), which is the hosted lane's door (#11642 round 2).
    class _SdkLike:
        _record_tenant = (args.org, args.graph_id)

    record_serve.reset_fallback_counts()

    #: The ROUTER's answer for a SET read — the decision that replaces the row
    #: count (`record_lexical.set_read_route`, called by the search door).
    route_provenance: dict = {}
    route = record_lexical.set_read_route(graph, route_provenance)

    sdk_like = _SdkLike()
    leg = _measure_leg(scope, NEEDLE_QUERY, args.limit)
    routed = {"reason": route.reason, "fetches_record": route.fetches_record}
    tail = _measure_tail(graph, scope, NEEDLE_QUERY, args.limit, sdk_like,
                         routed=routed)
    #: THE SATURATED ARM (#15546): the graph answers in full and the record-only
    #: node must still come back. Measured through the SAME two functions the
    #: empty-answer arm uses, so the two cannot drift.
    sat = _measure_tail(graph, scope, SATURATED_QUERY, args.limit, sdk_like,
                        routed=routed)
    sat_ids = [row[0] for row in sat["rows"]]
    #: THE GRAPH'S OWN LEG ON THE SAME QUERY, with the record tail switched OFF
    #: (`pg_text=None`). ⛔ `sat` is the FUSED answer: it holds `limit` rows
    #: whenever the record can fill the page — the short arm tops the graph's
    #: answer up, the saturated one interleaves into it — so its LENGTH is a fact
    #: about the record's candidates, never about the graph's answer, and the
    #: first version's `len(sat["rows"]) >= limit` was true over a SHORT graph
    #: answer too. "The graph answered in full" is a fact about THIS list, and
    #: only about it.
    from tortoise.search_engine import run_fts_query as _run_fts_query
    sat_graph_rows = _run_fts_query(
        graph, SATURATED_QUERY, entity_type="point", limit=args.limit,
        timeout_ms=5000)
    tail_ids = [row[0] for row in tail["rows"]]
    missing = [pid for pid in tail_ids if pid not in
               {f"p{i}" for i in range(RESIDENT_COUNT)}]
    sat_missing = [pid for pid in sat_ids if pid not in
                   {f"p{i}" for i in range(RESIDENT_COUNT)}]
    fault = _measure_fault_in(_SdkLike(), args.org, args.graph_id,
                              sorted(set(missing) | set(sat_missing)))
    entry = fault["entries"].get(NEEDLE_ID)
    wire = _measure_wire(entry, NEEDLE_ID) if entry else {}
    counts = record_serve.fallback_counts()

    from tortoise.record_serve import (
        FALLBACK_NOT_RESIDENT,
        RECORD_ANSWERED_REASONS,
    )

    checks = {
        "needle_id_in_leg": NEEDLE_ID in [r[0] for r in leg["rows"]],
        "needle_id_in_fused_tail": NEEDLE_ID in tail_ids,
        #: `#15546`: the graph's answer was FULL and the record-only node is
        #: still in it. Both halves matter — a short graph answer proves nothing
        #: (that arm passed before the fix), and a full one with the needle
        #: present is the deployed defect closed.
        "saturated_graph_answer_is_full": len(sat_graph_rows) >= args.limit,
        "needle_found_on_saturated_answer": NEEDLE_ID in sat_ids,
        # ⛔ the CUSTOMER-VISIBLE assertion: the node came back WITH CONTENT.
        "needle_content_returned": bool(
            entry and NEEDLE_TEXT.split()[0].lower() in entry["content"].lower()),
        "labelled_faulted_in": wire.get("residency") == "faulted-in",
        "labelled_served_from_record": wire.get("servedFrom") == "record",
        "labelled_reason": wire.get("fallbackReason") == FALLBACK_NOT_RESIDENT,
        "rate_counted": counts.get(FALLBACK_NOT_RESIDENT, 0) >= 1,
        # ⛔ can never be read as an established absence (#7952)
        "reason_not_an_absence": FALLBACK_NOT_RESIDENT not in RECORD_ANSWERED_REASONS,
        # ⛔ a resident hit must stay byte-identical (present-only label)
        "resident_hit_unlabelled": "residency" not in _measure_wire(
            {"content": "x", "kind": "fact"}, "p1"),
        "graph_holds_no_needle": seeded["graph_points"] == RESIDENT_COUNT - 1,
    }

    window = {} if args.skip_window_arm else _measure_window(
        graph, None, args.org, args.graph_id, args.graph_name, args.limit,
        routed=routed)
    # ⛔ THREE STATES, never two (#7952's rule at a measurement): EVICTED is a
    # result, NO-VERDICT is a fixture that cannot exercise the arm, and a FAIL is
    # a sweep that ran and removed nothing. Folding the middle into either
    # neighbour is how "no verdict" gets published as a pass.
    if not window:
        window_verdict = "SKIPPED"
    elif window.get("after_nodes", 0) < window.get("before_nodes", 0):
        window_verdict = "EVICTED"
    elif not window.get("measured_mb"):
        window_verdict = ("NO VERDICT — the fixture measures 0 MB, and `make_room` "
                          "is a BYTE-budget sweeper: it is inside every target, so "
                          "it cannot be made to act. The ENFORCED unit the owner "
                          "ruled on is ENTRIES (TORTOISE_CACHE_MAX_NODES).")
    else:
        window_verdict = "FAIL — the pass ran and removed nothing"
    if window_verdict.startswith("FAIL"):
        checks["window_removed_nodes"] = False
    if window:
        # ⛔ ONLY WHEN THE ARM RAN. A skipped arm is NO VERDICT — the tool's own
        # three-state rule, applied to its own checks: folding SKIPPED into FAIL
        # made every `--skip-window-arm` run publish INCONSISTENT for a reason
        # that is not about the code under measurement.
        checks["nonresident_key_still_found"] = bool(
            window.get("nonresident_key_still_found"))
        # ⛔ THE SAME DOOR CHECK, on the arm that runs LAST — otherwise a door that
        # stopped consulting the router is caught in `_measure_tail` and invisible
        # here, which is the hole the check exists to close.
        checks["window_door_supplies_searcher"] = _door_supplies(window)
        checks["window_door_matches_router"] = _door_matches_router(window)

    #: ⛔ THE ROUTING HALF, MEASURED. `_measure_tail` supplies a searcher while
    #: the router said `fetch-record` — a door that stopped asking the router
    #: still finds the needle, so without this the routing would be reported,
    #: never measured. Both arms, because both go through the door.
    checks["door_supplies_searcher_when_routed"] = _door_supplies(tail)
    checks["door_matches_router"] = _door_matches_router(tail)
    checks["saturated_door_matches_router"] = _door_matches_router(sat)

    index = {} if args.skip_index_arms else _measure_index(
        scope, NEEDLE_QUERY, args.limit, args.seed_dsn or args.record_dsn,
        record_dsn=args.record_dsn)
    if index:
        explain = index.get("explain") or {}
        rls_posture = explain.get("rls_posture") or {}
        checks["explain_ran_as_non_bypassing_rls_role"] = bool(
            explain.get("role")
            and rls_posture.get("rls_enforced")
            and rls_posture.get("scoped_org_id") == args.org
        )
        checks["lexical_plan_uses_fts_gin_index"] = bool(
            explain.get("uses_expected_index")
        )

    report = {
        "seed": {**record, **seeded},
        "route": {"route": route.route, "reason": route.reason,
                  "marker": route.marker, "coordinate": route.coordinate,
                  # WHICH declaration produced the marker: an operator's `:Meta`
                  # node or this leg's own arming. The reason alone cannot tell
                  # them apart, and on an armed deployment the second reads
                  # ~100 % miss by construction (#15546 review).
                  "declaration_source": route_provenance.get("declaration_source"),
                  # ... and WHAT THE MARKER HELD, which is a different fact: a
                  # malformed/unreadable `:Meta` read falls to the arming, and
                  # `unread:TORTOISE_RESIDENCY` is not `absent:no-meta-node`.
                  "declaration_read": route_provenance.get("declaration_read"),
                  # ⛔ WHY the marker says what it says. With
                  # `TORTOISE_RESIDENCY` off no declaration is read and the
                  # operator's arming IS the declaration (`arming:<flag>`), so a
                  # reader can tell an operator's explicit `:Meta` declaration
                  # from this leg's own arming — the distinction the first
                  # version of this change lost by synthesising a marker.
                  "flags": {k: os.environ.get(k) for k in
                            (record_lexical.ARMING_ENV,
                             "TORTOISE_RESIDENCY")}},
        "leg": {"count": leg["count"], "cold_ms": round(leg["cold_ms"], 2),
                "top": [r[0] for r in leg["rows"][:5]]},
        "tail": {"rows": [r[0] for r in tail["rows"]][:10],
                 "warm_ms": (round(tail["warm_ms"], 2)
                             if tail["warm_ms"] is not None else None),
                 #: The DOOR's own answer vs the ROUTER's — the routing half of
                 #: this change, which the needle-finding checks cannot see.
                 "door": tail.get("door"),
                 "leg_trace": tail["leg_trace"]},
        #: The GRAPH'S own answer for the same query — the population the
        #: `saturated_graph_answer_is_full` check is about, printed so a reader
        #: can see the arm was SATURATED rather than infer it from a boolean.
        "saturated_graph": {"count": len(sat_graph_rows),
                            "top": [r[0] for r in sat_graph_rows[:5]]},
        "saturated_tail": {"rows": [r[0] for r in sat["rows"]][:10],
                           "warm_ms": round(sat["warm_ms"], 2),
                           "door": sat.get("door"),
                           "leg_trace": sat["leg_trace"]},
        "fault_in": {"ids": sorted(fault["entries"]),
                     "content_chars": len(entry["content"]) if entry else 0,
                     "warm_ms": round(fault["warm_ms"], 2)},
        "wire": wire,
        "fallback_counts": counts,
        "window": {**window, "verdict": window_verdict},
        "index": index,
        "checks": checks,
        "verdict": "CONSISTENT" if all(checks.values()) else "INCONSISTENT",
    }
    print(json.dumps(report, indent=2, default=str))
    if args.json_out:
        Path(args.json_out).write_text(json.dumps(report, indent=2, default=str))
    return 0 if all(checks.values()) else 3


if __name__ == "__main__":
    raise SystemExit(main())
