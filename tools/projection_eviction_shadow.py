#!/usr/bin/env python3
"""Measure what arming `#13989`'s projection eviction would DO, before arming it.

WHY THIS EXISTS
---------------
PR #15087 landed the eviction POLICY (`tortoise/projection_eviction.py`) and the
gate SEAM (`allowance_gate.enforce_allowances(make_room=…)`), and deliberately
left the production default inert:

> *"Arming it is `#13103`'s decision and must be measured first — not a lane's
> call."*  — #15087's header

`#15087` also stated the three reasons it could not be armed from that PR:
(1) a truthful eviction is invisible to the gate's re-read, (2) the meter is
per-ORG while eviction is per-GRAPH, (3) arming needs a live per-graph
measurement, which had only ever been run by hand inside the Fly app.

This tool turns those three statements into **measurements**, on a lane-local
FalkorDB (never production, never `live-v5`), in five stages:

    A  the SEAM: does the eviction actually remove the coldest nodes from a real
       graph, hold the hot/pinned ones back, and leave every evicted key
       readable from the RECORD?  (the "prove the seam does what it says" leg)
    B  the RE-READ: after a truthful eviction, does the gate's own meter move?
       Measured both ways — a recorded gauge (today's reader) and a per-write
       live re-measure — plus the error a subtract-the-delta refresh would make.
    C  the UNITS: what a per-org budget means for a per-graph pass, on the shape
       `#13989` measured in production (a data-rich live graph beside a retired
       one whose bytes are still counted in the org's figure).
    E  the SIGNAL: can the SANCTIONED ranking signal (`usage_signal`) rank the
       same pool the ledger fold does — or is the fold the only thing that can?
    D  the SHADOW: with the policy's real inputs, what WOULD it evict — and what
       does it see on a deployment with the defaults (no usage signal anywhere)?

⛔ WHAT THIS TOOL NEVER DOES
----------------------------
* It never touches a production graph, and the guard is **DERIVED, never a list
  of literals**. The hosted door mints every org's graph as ``org_{org_id}``
  (``hosted_api``: ``graph_name = f"org_{org_id}"``), so a literal set
  (`tortoise`, `live-v5`, …) cannot see them at all — a production graph's name
  is not in any list of production graph names. The guard therefore refuses
  **the literals AND the shapes** (`org_*`/`team_*`, both separators), and every
  one of them needs `--i-mean-it <that exact name>`.
* It does not decide anything. Stage D is a DRY RUN; the graph is only RESET and
  REBUILT, and stage A only mutates, when `--execute` is passed, because it is
  measuring whether mutation works at all. ⛔ **A run without `--execute` WRITES
  NOTHING AT ALL: no fixture `CREATE`, no growth `CREATE`, no `GRAPH.DELETE` —
  no CONSTRUCTOR-side write, and no graph MINTED either.** The mint half is not
  automatic even with the constructor handled: a `MATCH (n) RETURN count(n)` is
  a `GRAPH.QUERY`, and FalkorDB CREATES the key when the store does not hold it
  (measured on an embedded store: `GRAPH.LIST` was empty, the count returned
  `[[0]]`, and the list then held the name). So a read-only run whose `--graph`
  the store does not hold is REFUSED with exit 3 — a typo must fail loudly and
  leave no graph behind, not quietly become a graph. The constructor half is not
  automatic either:
  `FalkorProjection.__init__` runs `_auto_health_recover()` (a `GRAPH.QUERY`, and
  on a graph the store does not hold the FIRST ONE CREATES IT) unless
  `skip_health_check=True`, then `_ensure_indexes()` (schema DDL) unless
  `ensure_indexes=False`. The tool therefore constructs with
  `skip_health_check=True, ensure_indexes=args.execute` — the PAIR, because
  `ensure_indexes=False` alone still writes (pinned by
  `tests/test_10017_turn_parity_census.py::
  test_write_freedom_needs_the_flag_PAIR_not_ensure_indexes_alone`).
  It measures whatever the named graph already holds, as it stands — and because
  even the fixture is skipped, the 8,240-node figures need `--execute` on a graph
  you may destroy. The report says `graph_reset: false` and reports
  `nodes_planned` / `growth_points` as `0` when it wrote no fixture, so a figure
  that includes an earlier run's nodes is visible as such instead of being
  attributed to this fixture.
* It does not choose a budget. `--cap-mb` is an INPUT to the arithmetic so the
  units can be exercised; the number that governs production is `#13989`'s
  policy and `#14275`'s commercial surface, not this file's.

⛔ **`--port` NAMES THE LANE'S OWN CONTAINER — never assume a number.** Every
stage below (and `--execute` above all) acts on whatever is listening there, and
`tools/test_lane.py` publishes the lane's container on the first FREE port in its
own range, so a hard-coded port can be a SIBLING lane's graph. The default is
`$TORTOISE_TEST_DOCKER_PORT` when the lane exported it, and the historical
`16393` only as a fallback:

    eval "$(uv run python tools/test_lane.py uri)"      # this lane's container
    uv run python tools/projection_eviction_shadow.py \
        --host 127.0.0.1 --port "$TORTOISE_TEST_DOCKER_PORT" \
        --graph sha13989 --org team-13989 \
        --cap-mb 6 --retired-mb 12 --execute --out /tmp/shadow.json

Exit codes: 0 measured · 2 usage or refusal · 3 could not measure (not a verdict).
"""
from __future__ import annotations

import sys

# #5128: refuse a <3.12 interpreter before the imports below — a module-level
# 3.11+-only import (`from datetime import UTC`) would fail first (D9 shape).
if sys.version_info < (3, 12):  # noqa: UP036 — intentional RUNTIME guard
    print(
        f"tools/projection_eviction_shadow.py requires Python >= 3.12 (got "
        f"{sys.version_info[0]}.{sys.version_info[1]}) — run it as "
        f"`uv run python tools/projection_eviction_shadow.py`",
        file=sys.stderr,
    )
    raise SystemExit(2)  # the tool's own "usage or refusal" code, never 1

import argparse
import json
import math
import os
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

#: Graph names this tool must never address without an explicit override: the
#: production graph and the ones the fleet documents as load-bearing.
PROTECTED_GRAPHS = frozenset({
    "tortoise", "live-v5", "live", "default", "production", "prod",
})

#: ⛔ THE SHAPES A LITERAL SET CANNOT SEE, and that is the whole point of it.
#: Every hosted org's graph is ``org_{org_id}`` (``hosted_api``:
#: ``graph_name = f"org_{org_id}"``, and ``sdk.canonical_org_graph_name`` derives
#: the same string), so the production population is **name-shaped, not
#: name-listed**: the guard's literal set contained not one of them, and a lane
#: handed ``--graph org_team_acme`` passed it without an override. `team_*` is
#: the pre-`#3543` spelling of the same namespace and is kept for the same reason.
#: Rendered in BOTH separators, because the door validates which one it minted and
#: this guard must not be the thing that guesses.
PROTECTED_PREFIXES = (
    "org_", "org-", "team_", "team-",
)


def protected_name(graph: str) -> bool:
    """Is *graph* a name this tool must not address without an explicit override?

    ⛔ DERIVED FROM THE NAMING CONVENTION, not from a list of the graphs that
    happen to exist today: a literal set answers "which production graphs did
    someone think of", while the tool needs "could this name be a production
    graph". The second question has a syntactic answer and the first does not.
    """
    name = (graph or "").strip().lower()
    if not name:
        return True
    return name in PROTECTED_GRAPHS or name.startswith(PROTECTED_PREFIXES)

#: Per-node payload sizes, in the same order of magnitude the production graph
#: carries (`#13083`'s census: a `:Point` renders ~1.3 KB of content + embedding).
#: `poinTs` dominates the fixture so the measured MB is not one node's rounding.
POINT_CONTENT_BYTES = 3000
HUB_CONTENT_BYTES = 300


# ── the fixture: a real graph + a real record ───────────────────────────────


class FakeRecord:
    """A record connection that answers the REAL record read path.

    ⛔ THIS IS A TRANSPORT, NOT A RECORD. `record_serve.read_node` is the
    production anchored read — it issues the same `SELECT * FROM public.<table>
    WHERE org_id/graph_id/node_key` the hosted door issues — and this class only
    supplies the rows a real Postgres would have. Using it keeps the "is the
    evicted node still readable from the record?" leg honest: the probe the
    EVICTOR asks is the real reader, not a dict lookup.

    A row present here means "the record holds this node". `drop()` removes a row,
    which is how stage A proves the probe is not vacuous: a node the record does
    NOT hold must be HELD BACK by the executor.
    """

    def __init__(self, org_id: str, graph_id: str) -> None:
        self.org_id = org_id
        self.graph_id = graph_id
        self.rows: dict[tuple[str, str], dict[str, Any]] = {}
        self.statements: list[tuple[str, tuple]] = []

    def put(self, label: str, key: str) -> None:
        self.rows[(label, key)] = _row_for(label, key)

    def drop(self, label: str, key: str) -> None:
        self.rows.pop((label, key), None)

    def cursor(self) -> FakeRecord:
        return self

    def execute(self, sql: str, params: tuple = ()) -> None:
        flat = " ".join(sql.split())
        self.statements.append((flat, params))
        self._params = params
        if "set_config" in flat or "current_setting" in flat:
            # The tenant GUC prologue / read-back `scope_connection` issues.
            self._rows = [{"tenant": self.org_id, "bypassing": False}]
            return
        if "FROM public." in flat:
            table = flat.split("FROM public.", 1)[1].split()[0]
            label = _LABEL_BY_TABLE.get(table)
            key = params[-1] if params else None
            row = self.rows.get((label, key)) if label else None
            self._rows = [dict(row)] if row else []
            return
        # Every other statement (the lifecycle-event folds) answers "no rows",
        # which is the truthful answer for a fixture with no event stream.
        self._rows = []

    def fetchall(self) -> list[dict[str, Any]]:
        return list(self._rows)

    def fetchone(self) -> dict[str, Any] | None:
        return self._rows[0] if self._rows else None

    def close(self) -> None:
        return None


def _row_for(label: str, key: str) -> dict[str, Any]:
    """A `public.<table>` row — the schema's columns, not the graph's names.

    The KEY COLUMN is per label and that is the point of this fixture: `Point`,
    `Object` and — since `#15735` (`#15702` slice 2) — `Source` key on `id`
    (`record_projection.NODE_TABLES`). A single id-shaped row passed for every
    label is exactly the defect the policy's own review found, so the fixture
    must not reproduce it.

    ⛔ A `Source` row carries BOTH columns the schema pins NOT NULL: `id` is the
    key (`node_key = id`, `chk_source_node_key_is_contract_key`) and `url` is the
    lookup property. They hold the SAME value here because that is the pre-slice-2
    population — which the `20261212000001` migration backfills only for rows with
    NO id, so such a row is exactly what a real database still holds.
    """
    # ⛔ ONLY THE RECORD'S OWN COLUMNS (review round 14, P1-1). This used to add
    # `sourceKind` / `objectKind` — the GRAPH's property names, which are not
    # columns on `public.source` / `public.object` and are not classified by the
    # placement table — so `record_serve.read_node` raised `UnknownRecordColumn`
    # for every Source/Object row the fixture claimed to hold. Two measured
    # consequences: the executor's probe answered `False` for rows the record DOES
    # hold (published as "the record cannot serve them"), and the evidence loop's
    # unguarded read raised out of the stage, so a legitimate READ-ONLY run of the
    # tool against its own fixture exited 3 with no verdict. The fixture's job is
    # to be a plausible ROW, not to mirror the graph.
    base = {"node_key": key, "org_id": "", "graph_id": "", "props": {}}
    if label == "Source":
        return {**base, "id": key, "url": key}
    if label == "Object":
        return {**base, "id": key, "name": f"hub {key}"}
    return {
        **base,
        "id": key,
        "content": f"point {key}",
        "point_kind": "claim",
        "status": "live",
        "created_at": "2026-12-03T00:00:00Z",
    }


#: record table -> graph label (the CACHE PROJECTION's own map, mirrored here only
#: so the fake transport can route a statement; the reader still owns the names).
_LABEL_BY_TABLE = {
    "point": "Point", "object": "Object", "subject": "Subject",
    "source": "Source", "event": "Event", "session": "Session",
}


def build_graph(proj: Any, *, points: int, hubs: int, sources: int,
                start: int = 0) -> int:
    """Create a fixture graph and return the node count. Real Cypher, real labels.

    Batched through `UNWIND`: a per-node `CREATE` over thousands of nodes is minutes
    of round trips, and a measurement tool that is slow enough to be killed does
    not report anything.
    """
    content = "c" * POINT_CONTENT_BYTES
    rows = [{"id": f"p{i:05d}", "content": content}
            for i in range(start, start + points)]
    _unwind_create(proj,
                   "UNWIND $rows AS r "
                   "CREATE (:Point {id: r.id, content: r.content, "
                   "pointKind: 'claim', status: 'live'})", rows)
    hub = "h" * HUB_CONTENT_BYTES
    _unwind_create(proj,
                   "UNWIND $rows AS r "
                   "CREATE (:Object {id: r.id, name: r.name, description: r.d})",
                   [{"id": f"o{i:05d}", "name": f"hub{i}", "d": hub}
                    for i in range(hubs)])
    _unwind_create(proj,
                   "UNWIND $rows AS r "
                   "CREATE (:Source {url: r.url, sourceKind: 'web'})",
                   [{"url": f"https://example.test/s{i}"}
                    for i in range(sources)])
    return points + hubs + sources


def _unwind_create(proj: Any, statement: str, rows: list[dict[str, Any]],
                   *, chunk: int = 500) -> None:
    for start in range(0, len(rows), chunk):
        proj.g.query(statement, {"rows": rows[start:start + chunk]})


def ledger_fold(*, points: int, hubs: int, sources: int,
                hot: int = 3, warm: int = 40) -> Any:
    """A synthetic usage fold: a few hot, some warm, the mass never read.

    The distribution is stated rather than measured — it is a FIXTURE, and the
    point of stage D is what the policy does with a given distribution, not to
    claim this is the production one. `#13103` owns measuring that.
    """
    from tortoise.read_ledger import LedgerFold, StockRow

    now = datetime.now(UTC)
    folded = LedgerFold()

    def stamp(days: float) -> str:
        return (now - timedelta(days=days)).isoformat()

    for i in range(points):
        key = f"p{i:05d}"
        if i < hot:
            row = StockRow(label="Point", key=key, read_count=8,
                           last_read_at=stamp(0.2), first_written_at=stamp(30))
        elif i < hot + warm:
            row = StockRow(label="Point", key=key, read_count=2,
                           last_read_at=stamp(9.0), first_written_at=stamp(30))
        else:
            # NEVER READ — the population the policy ranks first by design, and
            # the population `usage_signal` refuses to call "cold" (its
            # `coldest_first` returns only SERVED coordinates).
            row = StockRow(label="Point", key=key, read_count=0,
                           last_read_at=None, first_written_at=stamp(30))
        folded.rows[(None, "Point", key)] = row
    for i in range(hubs):
        key = f"o{i:05d}"
        folded.rows[(None, "Object", key)] = StockRow(
            label="Object", key=key, read_count=1, last_read_at=stamp(15.0),
            first_written_at=stamp(30))
    for i in range(sources):
        key = f"https://example.test/s{i}"
        folded.rows[(None, "Source", key)] = StockRow(
            label="Source", key=key, read_count=0, last_read_at=None,
            first_written_at=stamp(30))
    return folded


class _RecordProbe:
    """The executor's per-node record gate, AND A RECORD OF WHETHER IT ANSWERED.

    Backed by the REAL record reader (`record_serve.read_node`).

    ⛔ A PROBE THAT RAISES IS NOT A PROBE THAT SAID NO (review round 11, P2-2).
    The executor's gate 3 HOLDS a node whose probe raises — `except Exception:
    return False` is the executor's own contract — so a transport that dies
    mid-arm is reported as `N held (the record cannot serve them)`, and
    `_held_cause` reads that as `cause: "record-held"`, which is the headline
    conclusion this arm exists to publish. Without this record the tool cannot
    tell "the record answered NO" from "the record never answered", and a BROKEN
    INSTRUMENT is published as the measurement's answer — the same class as a
    failed meter reading being published as `0 MB`. The errors are kept verbatim
    so the stage can name them instead of only counting.
    """

    def __init__(self, record: Any, org_id: str, graph_id: str) -> None:
        self.record = record
        self.org_id = org_id
        self.graph_id = graph_id
        self.raised: list[str] = []

    def __call__(self, candidate: Any) -> bool:
        from tortoise import record_serve

        try:
            row = record_serve.read_node(
                self.record, org_id=self.org_id, graph_id=self.graph_id,
                label=candidate.population, key=candidate.key or "")
        except Exception as exc:
            # A probe that raises HOLDS the node (the executor's gate 3) — and it
            # is RECORDED, so the stage can refuse to blame the record for it.
            self.raised.append(f"{type(exc).__name__}: {exc}")
            return False
        return row is not None


def record_probe(record: FakeRecord, org_id: str, graph_id: str) -> _RecordProbe:
    """Build the executor's record gate. See `_RecordProbe`."""
    return _RecordProbe(record, org_id, graph_id)


# ── the stages ─────────────────────────────────────────────────────────────


def stage_a_seam(proj: Any, record: FakeRecord, folded: Any, *, org_id: str,
                 graph_id: str, target_mb: float, execute: bool,
                 handle: Any | None = None) -> dict[str, Any]:
    """Does a real eviction remove the coldest, hold the hot, keep the record?

    ``handle`` is what `make_room` is given as its graph. Two shapes exist in this
    tree and they are NOT interchangeable — `FalkorProjection` takes
    ``query(cypher, **params)`` while the eviction executor issues
    ``query(statement, params)`` (`cache_evictor._delete_nodes`) — so the tool
    measures both rather than assuming the one the fakes accept is the real one.

    ⛔ ``target_handle`` IS THE ONLY SHAPE THE NON-VACUITY ARM MAY USE. That arm
    asks a different question from the main pass — *"is the record gate actually
    holding this node back?"* — and it can only answer it on a handle the pass can
    RESOLVE ids through. Run it on `proj` and the resolver's `query(statement,
    params)` raises `TypeError` against `FalkorProjection.query(cypher, **params)`,
    the exception is swallowed, every candidate comes back unresolvable, and the
    arm reports `0 node(s) removed` — the answer it was built to distinguish
    ("the record held it") from, arrived at by the HANDLE instead of by the gate.
    """
    from tortoise.graph_storage import measure_projection_storage
    from tortoise.projection_eviction import make_room

    target_handle = proj if handle is None else handle

    def measure() -> Any:
        return measure_projection_storage(proj)

    before = measure()
    # ⛔ THE MAIN PASS'S PROBE IS KEPT, NOT THROWN AWAY (review round 14, P1-1):
    # it was built inline as an argument, so its `raised` list — the round-11 fix
    # for "a probe that raised is not a probe that said no" — was never read on the
    # pass whose errors ARE the published verdict.
    probe = record_probe(record, org_id, graph_id)
    report = make_room(
        target_handle,
        target_mb=target_mb,
        measure=measure,
        record_probe=probe,
        folded=folded,
        tenant=None,
        batch=1000,
        max_passes=6,
        dry_run=not execute,
    )
    after = measure()
    # ⛔ A FAILED READING IS NOT 0 MB (review round 3, P2-1).
    # `graph_storage._failed_reading` reports `total_mb=0.0, ok=False`, and
    # `(before.total_mb or 0) - (after.total_mb or 0)` published a FABRICATED
    # `freed_mb` — the figure the headline "a truthful eviction freed N MB" rests
    # on. The first reading in `main` was already guarded; this one was not, in
    # either direction. `None` propagates "not measured" instead of a 0.0 that
    # every derived figure would divide into a verdict.
    before_unmeasured = _unmeasured_reason(before)
    after_unmeasured = _unmeasured_reason(after)
    # What actually left: ask the GRAPH, not the report. `_evicted_coordinates`
    # re-runs the policy's own order and keeps the keys the graph no longer holds,
    # so "the coldest left" is a measurement rather than a restatement of the plan.
    from tortoise import record_serve

    gone, searched = _evicted_coordinates(proj, folded)
    evicted_readable: dict[str, Any] = {
        # ⛔ THE DENOMINATOR THAT EXISTS (review round 3, P3-B). `checked` counted
        # RECORD PROBES, which happen only for keys the graph no longer holds — so
        # it was `evicted` by construction, and a partial sweep published
        # "checked 3 / evicted 3" as if three were the searched population.
        # `searched_ranked_candidates` is the population the graph probe really
        # visited; `checked_record_rows` names the thing it counts.
        "searched_ranked_candidates": searched,
        # ⛔ AN ABSENCE IS NOT AN EVICTION (review round 9, P2). `gone` is "ranked
        # coordinates the graph does NOT hold" — which, on a READ-ONLY run against a
        # graph that never held the fixture, is the WHOLE rank order: the arm
        # published `evicted: 200, checked_record_rows: 200, missing_from_record: 0`
        # ("200 evicted, 200/200 still readable from the record") for a run that
        # deleted nothing. The keys are absent, not evicted; only `execute` makes
        # absence this run's doing, and this run's own `graph_reset` says whether
        # the absence predates it. Publish BOTH readings under names that cannot be
        # mistaken for each other, so a read-only run cannot be read as a pass.
        "absent_from_graph": len(gone),
        # ⛔ A CAPPED PROBE IS NOT A DELETION COUNT (review round 13, P3).
        # `_evicted_coordinates` reads one key per Cypher and is bounded at
        # `limit=200`, so `len(gone)` reads **200** on the artifact's own 2,000-node
        # sweep while the executor's own `removed` reads **2,000** — two figures
        # under one name, and the smaller one is a ceiling nobody published. The
        # field carries the EXECUTOR's figure, and the ceiling is published beside
        # the reading so a reader can see the probe is a sample.
        # ⛔ AND THE RUN'S DELETIONS ARE NOT ONE PASS'S DELETIONS (review round 17,
        # P3) — carried here from `#15174`, which is what this section's rebase must
        # not drop: the non-vacuity arm runs a SECOND `make_room(dry_run=False)`
        # (one node) and its own `removed` is added below, once that arm has run —
        # see `evicted_by_this_run`. This is the MAIN pass's figure alone.
        "evicted_main_pass": (
            getattr(report, "removed", None) if execute else None),
        "evicted_probe_limit": _EVICTED_PROBE_LIMIT,
        "checked_record_rows": 0,
        "missing_from_record": 0,
    }
    # ⛔ A READ THAT RAISED IS NOT A ROW THAT IS MISSING (review round 14, P1-1).
    # This loop called `record_serve.read_node` unguarded, so a column the reader
    # refuses (or any transport fault) raised OUT of the stage: a read-only run of
    # the tool against its own fixture exited 3 with no verdict at all. A failed
    # read is now counted and named, and it does NOT increment
    # `missing_from_record` — which would have published "the record lost this
    # node" for a record nobody could read.
    evicted_readable["record_read_failures"] = 0
    read_errors: list[str] = []
    for label, key in gone:
        try:
            row = record_serve.read_node(
                record, org_id=org_id, graph_id=graph_id, label=label, key=key)
        except Exception as exc:
            evicted_readable["record_read_failures"] += 1
            read_errors.append(f"{label}/{key}: {type(exc).__name__}: {exc}")
            continue
        evicted_readable["checked_record_rows"] += 1
        if row is None:
            evicted_readable["missing_from_record"] += 1
    # `checked_record_rows + record_read_failures == absent_from_graph`, so the
    # denominators are additively checkable instead of silently short.
    evicted_readable["record_read_errors"] = read_errors or None
    # NON-VACUITY: a node the record does NOT hold must be HELD BACK. Measured,
    # not asserted — the probe is the real `record_serve.read_node`.
    #
    # ⛔ THE ZEROS CARRY A CAUSE (review round 5, P3-E). `{"checked": 0, "held":
    # 0}` reads identically whether the arm ran and nothing was held or the arm
    # never ran at all, and a read-only run publishes exactly that. Round 3 gave
    # `0 removed` the same treatment, for the same reason: a residual zero must
    # say WHY it is zero.
    if execute and gone:
        held: dict[str, Any] = _non_vacuity(
            proj, record, folded, org_id=org_id, graph_id=graph_id,
            handle=target_handle, measure=measure)
    else:
        held = {"checked": 0, "held": 0,
                "cause": ("no-evicted-candidate" if execute
                          else "not-run-read-only")}
    # ⛔ THE RUN'S DELETIONS ARE NOT ONE PASS'S DELETIONS (review round 17, P3).
    # The non-vacuity arm runs a SECOND `make_room(dry_run=False)` over one node,
    # and publishes that pass's own count under `non_vacuity.removed` — so
    # `report.removed` alone understates what this run deleted by exactly that arm's
    # number on any `--execute` run that reaches it. The field is the SUM, and both
    # addends are published beside it so the arithmetic is checkable rather than
    # asserted.
    evicted_readable["evicted_by_this_run"] = (
        (getattr(report, "removed", 0) or 0) + (held.get("removed") or 0)
        if execute else None)
    return {
        "handle": type(target_handle).__name__,
        "execute": execute,
        "before_mb": None if before_unmeasured else before.total_mb,
        "after_mb": None if after_unmeasured else after.total_mb,
        "freed_mb": (None if (before_unmeasured or after_unmeasured)
                     else round(float(before.total_mb) - float(after.total_mb), 3)),
        # WHICH reading failed, so `freed_mb: null` is a diagnosis and not a hole.
        "unmeasured": {k: v for k, v in (("before", before_unmeasured),
                                         ("after", after_unmeasured)) if v} or None,
        "report": report.as_dict(),
        # Which probes never answered, on the pass whose errors ARE the verdict.
        "record_probe_errors": list(probe.raised) or None,
        "evidence": evicted_readable,
        "non_vacuity": held,
    }


def _non_vacuity(proj: Any, record: FakeRecord, folded: Any, *, org_id: str,
                 graph_id: str, handle: Any,
                 measure: Any) -> dict[str, Any]:
    """Drop one resident node's record row and check the executor HOLDS it.

    ⛔ ``handle`` MUST be the shape `make_room` resolves ids through (see
    `stage_a_seam`), and the result publishes ``errors``/``cause`` beside
    ``report_reason``: the report's own `reason` blames the PASS BOUND ("still
    over target after the pass bound … 0 node(s) removed") for *every* all-held
    outcome, so it cannot tell "the record gate held this node" from "nothing
    could be resolved" — which are the two answers this arm exists to separate.
    The cause is only ever in the executor's per-pass ``errors`` line.

    ⛔ THE EXECUTOR IS HANDED A ONE-KEY FOLD, AND THAT IS THE WHOLE FIX (review
    round 6, P2-1). `stage_a_seam` arms this only when ``execute and gone`` —
    i.e. AFTER the pass that deleted `rank(folded)`'s head. Handing the FULL fold
    to `make_room` therefore made `select(batch=1)` pick exactly the key the same
    run had just deleted: `_resolver` returned None, the pass classified it
    `unresolvable`, and the arm published `still_resident: true / cause:
    unresolvable` — the answer this arm exists to RULE OUT — on every real run.
    `record-held` was reachable only from a hand-built PRE-sweep state.

    The policy takes no positive-selection parameter (``select`` is a cold-first
    slice of ``rank(folded)``; `protected`/`attempted`/`hot_floor` only ever
    REMOVE keys), so the only way to hand it a NAMED candidate is a fold whose
    ranking is that key: see `_one_key_fold`. ``presented`` publishes that fold's
    own ranking and ``considered`` the policy's count of it, so a mis-built fold
    shows up as an empty presentation rather than as a silently wrong selection.
    """
    from tortoise.projection_eviction import graph_label, make_room, rank

    item, why = _coldest_still_resident(proj, folded)
    if item is None:
        return {"checked": 0, "held": 0, "cause": why}
    label, key = graph_label(item.label), item.key
    record.drop(label, key)
    presented = _one_key_fold(item)
    probe = record_probe(record, org_id, graph_id)
    sub = make_room(
        handle, target_mb=0.0, measure=measure,
        record_probe=probe,
        folded=presented, tenant=None, batch=1, max_passes=1, dry_run=False)
    still = proj.g.query(
        f"MATCH (n:{label}) WHERE n.{_key_prop(label)} = $k "
        f"RETURN n LIMIT 1", {"k": key}).result_set
    return {"checked": 1, "key": key, "label": label,
            # ⛔ WHAT THE POLICY WAS GIVEN TO CHOOSE FROM, measured off the fold
            # itself (not restated from `label`/`key`, which would prove nothing).
            # With `batch=1` over a one-row fold the selected key IS this one, and
            # `considered` is the policy's own count of the same set.
            "presented": [f"{graph_label(c.label)}/{c.key}"
                          for c in rank(presented)],
            "considered": sub.considered,
            # ⛔ THE EXECUTOR'S OWN HELD COUNT, NOT `still_resident` AS AN INTEGER
            # (review round 6, P3-A). It used to publish `1 if still else 0`, so
            # in the `unresolvable` leg it claimed the record gate withheld a node
            # the pass never reached — and the assertion pair that pinned this
            # (in
            # `tests/test_13989_eviction_arming.py::test_the_non_vacuity_arm_on_the_PROJECTION_handle_is_UNRESOLVABLE`:
            # `held == 0` beside `still_resident is True`) could not tell the two
            # apart because both fields agreed. It cited `tests/…:236`, a line
            # anchor that had ALREADY rotted when it was written (review round 15,
            # P3) — an anchor rots silently, a test name does not. `_held_reason` states the count it
            # composed the verdict from, so this reads THAT number; the two causes
            # now disagree on `held` exactly where they disagree on `cause`
            # (`tests/test_13989_eviction_arming.py::
            # test_the_non_vacuity_arm_blames_the_RECORD_gate_when_the_row_is_gone`
            # pins `held == 1`, its UNRESOLVABLE sibling pins `held == 0`).
            "held": _held_count(sub),
            "still_resident": bool(still),
            "removed": sub.removed,
            "report_reason": sub.reason,
            "errors": list(sub.errors),
            # ⛔ AN UNREADABLE RECORD IS NOT `record-held` (review round 11, P2-2).
            # The executor counts a probe that RAISED as held — `held: N` is still
            # its own count and is published unchanged — but the CAUSE must not
            # become this arm's conclusion, because "the record cannot serve them"
            # is a statement that the record ANSWERED NO. When any probe raised and
            # the pass removed nothing, the honest cause is `record-unreadable` and
            # the errors are named beside it, so a broken instrument cannot
            # publish itself as the measurement.
            "cause": _non_vacuity_cause(sub, probe),
            "record_probe_errors": list(probe.raised) or None}


def _non_vacuity_cause(report: Any, probe: Any) -> str:
    """This arm's conclusion — and ⛔ NOT `record-held` WHEN THE PROBE RAISED.

    The executor's gate 3 holds a node whose probe raises, and it says so in the
    same words it uses for a record that ANSWERED NO ("N held (the record cannot
    serve them)"). `_held_cause` reads the executor's words, which is right, but
    the words cannot tell the two apart — only the probe can, and `_RecordProbe`
    keeps the errors. So when a probe raised and the pass removed nothing, the
    cause is `record-unreadable` and the errors are published beside it: a broken
    instrument must not be published as the measurement's answer (review round 11,
    P2-2 — the same class as a failed meter reading becoming `0 MB`).
    """
    cause = _held_cause(report)
    if (cause == "record-held" and getattr(probe, "raised", None)
            and not getattr(report, "removed", 0)):
        return "record-unreadable"
    return cause


#: The executor's OWN wording of the record-gate clause
#: (`cache_evictor._held_reason`): "N held (the record cannot serve them)".
_HELD_RECORD_CLAUSE = re.compile(r"(\d+)\s+held \(the record cannot serve them\)")


def _held_count(report: Any) -> int:
    """How many candidates the EXECUTOR's record gate withheld, its own count.

    ⛔ THIS IS NOT `still_resident` AND MUST NOT BE DERIVED FROM IT (review round
    6, P3-A). The two answer different questions — *was the record gate consulted,
    and did it hold?* vs *is the node still in the graph?* — and only the first
    survives a pass that never resolved an id: a `0 removed` from the HANDLE
    leaves the node resident with `held: 0`, which is the truth, while
    `held: 1` there was a claim about a node the pass never reached.
    `cache_evictor._held_reason` composes the count into the verdict line
    (`make_room` carries it verbatim in ``errors``), so it is read — never
    recomputed from the fixture.
    """
    text = " ".join(str(line) for line in (getattr(report, "errors", ()) or ()))
    return sum(int(n) for n in _HELD_RECORD_CLAUSE.findall(text))


def _held_cause(report: Any) -> str:
    """WHY the pass removed nothing, read from the executor's OWN words.

    `cache_evictor._held_reason` composes the verdict from the causes that are
    actually present ("N held (the record cannot serve them)", "N unresolvable
    (no id could be read)", "N pinned", …), and `make_room` carries that line
    verbatim into ``errors``. Classifying it here — rather than re-deriving the
    cause from the fixture — is the only version that stays honest when the
    executor learns a new gate.
    """
    if getattr(report, "removed", 0):
        return "removed"
    text = " ".join(str(line) for line in (getattr(report, "errors", ()) or ()))
    lowered = text.lower()
    # ⛔ THE RECORD GATE IS CHECKED FIRST, and the order is the finding (review round
    # 8, P3): a batch can carry BOTH an unreadable id and a record-held node, and the
    # old order answered `unresolvable` — discarding the record gate's own answer,
    # which is the one this arm exists to publish. "unresolvable" says nothing about
    # the record; "the record cannot serve them" says everything about it, so when
    # both are present the record clause wins and the mixed batch is visible in
    # ``held`` beside it (that count is the executor's own, never `still_resident`).
    if "the record cannot serve" in lowered:
        return "record-held"
    if "unresolvable" in lowered:
        return "unresolvable"
    if "pinned" in lowered:
        return "pinned"
    if "leased" in lowered:
        return "leased"
    return "unknown"


def _key_prop(label: str) -> str:
    from tortoise.projection_eviction import key_prop_for

    return key_prop_for(label)


def _coldest_still_resident(proj: Any, folded: Any
                            ) -> tuple[Any | None, str]:
    """``(ScoredKey, "")`` for the coldest SELECTABLE resident key, else a cause.

    ⛔ "SELECTABLE" IS NOT "RESIDENT". `make_room` is called at the default
    ``hot_floor=0.0``, and `select` SKIPS anything with ``heat > hot_floor`` — so
    every key read at least once is not a candidate at all. The coldest resident
    key can be a read one (a very cold read Point outranks a never-read Object's
    ``3 × HEAT_FLOOR``), which is why the predicate is applied per key rather than
    assumed from position: ranking the arm on the coldest READ key would measure a
    pass the working-set gate had already refused, and call it a record-gate
    result. So the scan continues past read keys, and the two empty answers are
    kept apart — `no-resident-candidate` (nothing ranked is in the graph) is a
    different fact from `no-cold-resident-candidate` (the policy would evict
    nothing because everything still resident has been read).
    """
    from tortoise.projection_eviction import graph_label, key_prop_for, rank

    resident = False
    for item in rank(folded):
        label, prop = graph_label(item.label), key_prop_for(item.label)
        rows = proj.g.query(
            f"MATCH (n:{label}) WHERE n.{prop} = $k RETURN n LIMIT 1",
            {"k": item.key}).result_set
        if not rows:
            continue
        resident = True
        if item.heat <= 0.0:
            return item, ""
    return None, ("no-cold-resident-candidate" if resident
                  else "no-resident-candidate")


def _one_key_fold(item: Any) -> Any:
    """A fold carrying ONLY *item*'s row — the policy's only selection input.

    ⛔ THE ROW IS REBUILT FROM ``rank``'S OWN OUTPUT, not from a hand-made row: a
    `ScoredKey` already carries the `(label, key, read_count, last_read_at,
    first_written_at)` the scorer used, so the heat the policy computes on this
    one-row fold is the heat it computed on the full fold — exactly ``0.0`` for
    the never-read key `_coldest_still_resident` returns, which is the only kind
    `select` will take at the default ``hot_floor``. The fold key keeps
    ``tenant=None``, matching the ``tenant=None`` `make_room` is called with (a
    fold that unions tenants answers a question nobody asked, `read_ledger`).
    """
    from tortoise.read_ledger import LedgerFold, StockRow

    return LedgerFold(rows={(None, item.label, item.key): StockRow(
        label=item.label, key=item.key, read_count=item.read_count,
        last_read_at=item.last_read_at,
        first_written_at=item.first_written_at)})


# ⛔ THE PROBE'S CEILING IS A PUBLISHED FACT, NOT A DEFAULT NOBODY RECORDS (review
# round 13, P3): `len(gone)` used to be published beside the executor's `removed`,
# which is NOT bounded, and a reader comparing the two had no way to know one was a
# sample. One constant, so the report cannot drift from the probe.
_EVICTED_PROBE_LIMIT = 200


def _evicted_coordinates(proj: Any, folded: Any,
                         *, limit: int = _EVICTED_PROBE_LIMIT
                         ) -> tuple[list[tuple[str, str]], int]:
    """Ranked coordinates the graph no longer holds, searched coldest-first.

    Returns the GONE keys **and the DENOMINATOR** — how many ranked candidates the
    graph probe actually visited. ⛔ The denominator is not bookkeeping: the only
    keys a caller can count are the ones that came back gone, so without this a
    partial sweep publishes `evicted 3 / checked 3` and a reader infers a searched
    population of three when the population was
    `min(limit, len(rank(folded)))`.

    Bounded by *limit*: this is a per-key Cypher read, and a fixture of thousands
    of nodes must not turn one measurement into thousands of round trips. The
    coldest *limit* keys are exactly the population a cold-first pass reaches
    first, which is what makes the sample the relevant one.
    """
    from tortoise.projection_eviction import graph_label, key_prop_for, rank

    gone: list[tuple[str, str]] = []
    searched = 0
    for item in rank(folded)[:limit]:
        label = graph_label(item.label)
        prop = key_prop_for(item.label)
        searched += 1
        rows = proj.g.query(
            f"MATCH (n:{label}) WHERE n.{prop} = $k RETURN n LIMIT 1",
            {"k": item.key}).result_set
        if not rows:
            gone.append((label, item.key))
    return gone, searched


def stage_b_reread(*, org_id: str, cap_mb: float, org_recorded_mb: float,
                   sweep_live_mb: float, now_live_mb: float,
                   after_live_mb: float) -> dict[str, Any]:
    """Does the gate's re-read MOVE after a truthful eviction?

    Two arms, and the second is the point:

    * **today's reader** — the gate reads the metering ledger's org GAUGE
      (`_graph_storage_mb` → `metering.get_graph_storage_reading`), which only
      the backup sweep writes. The gauge is the figure recorded BEFORE the pass,
      so the re-read is unchanged and the write is refused however much was freed.
    * **subtract-the-delta** — a refresh that records `gauge − freed`. It is the
      obvious cheap fix and it is FAIL-OPEN: the delta is measured on the LIVE
      graph, while the gauge was measured at sweep time, so every byte the graph
      GAINED between the two is subtracted from a figure that never included it.
      The understatement is measured here, not asserted.

    ⛔ WHAT IS MEASURED, EXACTLY — this is the gate's ARITHMETIC on a GIVEN figure,
    not a live reading. Both arms `unittest.mock.patch`
    `tortoise.metering.get_graph_storage_reading` with a fixed gauge and re-run
    `enforce_allowances`, because a real gauge is written only by a backup sweep
    and no lane-local run can produce one. So "today's reader still reads N MB"
    is a statement about the figure the arm was HANDED (`org_recorded_mb`) and
    the refusal the gate derives from it — never a claim that a real eviction left
    the meter sitting at N. `outcomes["mechanism"]` carries the same sentence into
    the JSON so the published table cannot be read as the stronger claim.
    """
    from unittest.mock import patch

    from tortoise import allowance_gate
    from tortoise.quota import QuotaCheckError, QuotaExceededError

    figure = float(org_recorded_mb)
    gauge = {
        "graph_storage_mb": figure,
        "graph_storage_indices_mb": None,
        "graph_storage_samples": 100,
        "graph_storage_repeats": 1,
        "graph_storage_min_mb": figure,
        "graph_storage_max_mb": figure,
        "graph_storage_spread_mb": 0.0,
        "graph_storage_measured_at": datetime.now(UTC).isoformat(),
        "measured": True,
        "unmeasured_reason": None,
    }
    limits = {"org_id": org_id, "tier": "solo", "max_points": None,
              "max_api_keys": None, "max_sessions": None, "max_users": None,
              "max_graphs": None, "max_graph_storage_mb": cap_mb}

    freed = max(0.0, float(now_live_mb) - float(after_live_mb))
    growth = max(0.0, float(now_live_mb) - float(sweep_live_mb))
    derived = max(0.0, figure - freed)
    outcomes: dict[str, Any] = {
        "cap_mb": cap_mb,
        "org_gauge_recorded_mb": figure,
        "live_graph_at_sweep_mb": sweep_live_mb,
        "live_graph_now_mb": now_live_mb,
        "live_graph_after_mb": after_live_mb,
        "freed_mb": round(freed, 3),
        "growth_since_sweep_mb": round(growth, 3),
    }

    def _arm(label: str, meter_mb: float) -> None:
        with patch("tortoise.metering.get_graph_storage_reading",
                   lambda _org: {**gauge, "graph_storage_mb": meter_mb,
                                 "graph_storage_min_mb": meter_mb,
                                 "graph_storage_max_mb": meter_mb}):
            try:
                allowance_gate.enforce_allowances(
                    limits, org_id=org_id, resource="points",
                    # The hook's word is worth nothing to the gate: it re-reads.
                    make_room=lambda *a: True)
                outcomes[label] = {"admitted": True, "meter_mb": meter_mb}
            except QuotaExceededError as exc:
                outcomes[label] = {"admitted": False, "meter_mb": meter_mb,
                                   "error": str(exc)[:240]}
            except QuotaCheckError as exc:
                # ⛔ A CHECK THAT FAILED IS NOT A REFUSAL (review round 12, P2-1).
                # `QuotaCheckError` is the gate's FAIL-CLOSED arm ("quota counting/
                # config failed — never pass"), a SIBLING of `QuotaExceededError`,
                # not a subclass. Catching only the latter let a bad allowance (an
                # unvalidated `--cap-mb` of `-20`, or `nan`) escape `main` as a
                # traceback — exit 1, outside this tool's closed vocabulary (0
                # measured · 2 usage or refusal · 3 could not measure) and with no
                # report written, after the graph had already been reset and swept
                # under `--execute`. `admitted: None` is the honest value: nothing
                # was refused, the gate could not be asked.
                outcomes[label] = {"admitted": None, "meter_mb": meter_mb,
                                   "error": f"quota check failed (fail-closed): "
                                            f"{str(exc)[:220]}"}

    _arm("today_reader", figure)
    _arm("delta_refresh", derived)
    # ⛔ THE STRING STATES WHAT THE ARMS MEASURED, NOT WHAT THE ARMS ARE FOR
    # (review round 3, P2-2). It used to assert the gate "accepts a delta-refreshed"
    # figure unconditionally — while the same call recorded
    # `delta_refresh.admitted: false` (64 MB against a 30 MB stop). The sentence
    # exists so the table cannot be read as a stronger claim than the data, so it
    # must be composed FROM the data: each arm's verdict is emitted beside its own
    # `admitted` flag, and a test builds the expected token from that flag so the
    # two cannot disagree again.
    # ⛔ THREE STATES, NOT TWO (review round 13, P2-2). Round 12 added
    # `admitted: None` for the gate's fail-closed `QuotaCheckError` — "nothing was
    # refused, the gate could not be asked" — and this composition tests TRUTHINESS,
    # so `None` fell into the REFUSES branch and the sentence went on to narrate a
    # refusal ("the bytes the graph gained between the sweep and the refusal") for
    # two arms whose own `admitted` is `null`. Composing from a two-valued reading
    # of a three-valued field is how a check that could not be asked becomes the
    # measurement's answer, which is the class `mechanism` exists to stop.
    verdicts = "".join(
        f"{label}={_verdict_token(outcomes[label])}"
        f" ({round(float(outcomes[label]['meter_mb']), 3)} MB); "
        for label in ("today_reader", "delta_refresh"))
    unasked = [label for label in ("today_reader", "delta_refresh")
               if outcomes[label].get("admitted") is None]
    outcomes["mechanism"] = (
        "both arms REPLACE tortoise.metering.get_graph_storage_reading with a "
        "fixed gauge (unittest.mock.patch) and re-run the gate. `meter_mb` is the "
        "figure the arm was GIVEN, not a reading of a live meter: what is measured "
        "is the gate's ARITHMETIC on that figure — what it does with each figure, "
        "never what a real eviction left behind (reading a real gauge needs a "
        f"backup sweep to have written one). MEASURED HERE: {verdicts}"
        f"the delta figure ({round(derived, 3)} MB) understates the true org "
        f"figure by {round(growth, 3)} MB, the bytes the graph gained between the "
        f"sweep and the moment the gate was asked."
        + (f" ⛔ {', '.join(unasked)} could not be asked at all (admitted: null, "
           f"see its `error`): that arm's verdict is NOT a refusal."
           if unasked else ""))
    outcomes["delta_refresh"].update({
        "recorded_after": derived,
        "true_org_now_mb": round(figure + growth - freed, 3),
        "understates_by_mb": round(growth, 3),
        "basis": "gauge − (live_now − live_after); the gauge predates the growth",
    })
    return outcomes


def stage_c_units(live_mb: float, *, cap_mb: float,
                  retired_mb: float) -> dict[str, Any]:
    """The org budget against the per-graph pass, on the measured shape.

    ⛔ TWO REACHABILITIES ARE REPORTED, because they answer different questions
    and a pass is admitted by the WEAKER one:

    * **vs the CAP** — what leaves headroom: evicting to here means the next few
      writes do not have to make room again.
    * **vs the HARD STOP** — the bare minimum that stops THIS refusal: the gate
      admits only while ``used < refuse_at``, so a pass that lands at the stop
      still refuses. Reporting the cap alone would overstate the refusal (a graph
      that can clear the stop but not the cap admits the write the owner cares
      about); reporting only the stop would overstate the eviction budget. The
      verdict below is only trustworthy because BOTH say unreachable — measured,
      not assumed (48 MB excess vs the cap, 38 MB vs the stop, against a 23 MB
      graph).

    ⛔ AND THAT INEQUALITY IS STRICT, SO THE STOP ARM PUBLISHES A BOUNDARY RATHER
    THAN A TARGET. ``shed_target_mb(size, org, stop)`` returns the figure that
    lands the org EXACTLY on the stop — and `used >= refuse_at` refuses, so a
    caller who takes that figure for the target sheds to it and is refused
    anyway. It is therefore published as ``per_graph_target_at_stop_boundary_mb``
    and ``admits_at_stop_boundary`` says, **computed** rather than assumed,
    whether that boundary admits. ⛔ **THAT IS THE OVER-BUDGET CASE, AND ONLY
    THAT ONE (review round 9, P2-5).** An org STRICTLY UNDER the stop has no
    excess to shed: ``shed_target_mb`` returns the graph's WHOLE size, the
    boundary leaves the org exactly where it already was — under the stop — and
    ``admits_at_stop_boundary`` is **True**. So the field is not "always False";
    it is whatever the arithmetic says at these inputs, which is why it is
    published rather than assumed. ⛔ AND EXACTLY ON THE STOP IS **NOT** THAT
    CASE (review round 15, P2-3): ``excess = used - target`` is ``0.0`` there, so
    ``shed_target_mb`` still returns the graph's whole size and the org does not
    move — but the gate admits only while ``used < refuse_at``, which is strict,
    so the boundary **refuses** with or without a pass. Measured:
    ``stage_c_units(20.0, cap_mb=20.0, retired_mb=10.0)`` -> org 30 against a stop
    of 30 -> boundary 20.0, ``admits_at_stop_boundary`` **False**. "At or under"
    would tell a caller the boundary admits when it does not — an eviction with
    no admission at the end of it. When the boundary does not admit, what DOES
    is any figure strictly below it, and such a figure exists exactly when the
    retired bytes alone sit strictly under the stop — which is what
    ``reachable_at_stop`` reports.
    """
    from tortoise import allowance_gate
    from tortoise.projection_eviction import shed_target_mb

    org_mb = live_mb + retired_mb
    # ⛔ DERIVED FROM THE GATE, never restated (review round 3, P3-A). A local
    # `* 1.5` is a copy of `allowance_gate.HARD_STOP_MULTIPLE`
    # (CapBand(warn_at=1.0, refuse_at=HARD_STOP_MULTIPLE)), and a copy cannot
    # follow a band change — stage C would go on measuring a stop that no longer
    # exists, and the test beside it pinned the copy rather than the gate.
    stop = cap_mb * allowance_gate.HARD_STOP_MULTIPLE
    at_cap = shed_target_mb(live_mb, org_mb, cap_mb)
    at_stop = shed_target_mb(live_mb, org_mb, stop)
    # The org figure the boundary target lands on — the stop itself whenever the
    # graph can reach it, which is why it never admits there (`used < refuse_at`).
    # ⛔ THAT IS THE OVER-BUDGET CASE ONLY. When the org sits STRICTLY UNDER the
    # stop there is no excess to shed, `shed_target_mb` returns the graph's WHOLE
    # size, the boundary leaves the org exactly where it already was — under the
    # stop — and `admits_at_stop_boundary` is True with nothing shed.
    # ⛔ AND EXACTLY ON THE STOP IS **NOT** THAT CASE (review round 15, P2-3): the
    # gate admits only while `used < refuse_at`, so an org equal to the stop is
    # refused with or without a pass. Measured:
    # `stage_c_units(20.0, cap_mb=20.0, retired_mb=10.0)` -> org 30 against a stop
    # of 30 -> boundary 20.0 (the graph's whole size), `admits_at_stop_boundary`
    # **False**. The prose said "at or under", which would have told a caller that
    # the boundary figure admits when it does not — eviction with no admission at
    # the end of it.
    # ⛔ THE ADMISSION VERDICT IS COMPUTED ON THE ARITHMETIC, NOT ON THE 3-DP
    # PUBLICATION (review round 12, P2). `hard_stop_mb` is
    # `cap * HARD_STOP_MULTIPLE`, unrounded; comparing a 3-dp PUBLICATION to it
    # flips the verdict at a fractional cap. At `stage_c_units(23.0, cap_mb=30.1,
    # retired_mb=45.0)` the boundary target lands the org on exactly
    # `45.150000000000006` — i.e. ON the stop, where `used >= refuse_at` REFUSES —
    # while `round(…, 3)` is `45.15`, which sorts strictly below it, so the field
    # published `admits_at_stop_boundary: true` for a figure nothing admits. Every
    # pinned cap is an integer (`20.0` / `100.0`) and `measurement.json` predates
    # these two fields, which is why neither could see it;
    # `tests/test_13989_eviction_arming.py::
    # test_the_boundary_verdict_is_computed_on_the_UNROUNDED_org_figure` pins the
    # fractional case.
    # ⛔ THIS ONE FIELD IS NOT ROUNDED, unlike its siblings (review round 12, P3).
    # Rounding it left the PUBLISHED pair inconsistent with the published verdict:
    # a reader recomputing `org_after_at_stop_boundary_mb < hard_stop_mb` from the
    # JSON got `45.15 < 45.150000000000006` = True, the opposite of the
    # `admits_at_stop_boundary: false` beside it.
    #
    # ⛔ AND THE VERDICT IS THE EXACT PREDICATE, NOT A RE-DERIVATION OF THE
    # PUBLISHED FIGURE (review round 15, P3). `org_at_stop_boundary` is
    # `org_mb - (live_mb - at_stop)`, and that RECONSTRUCTION carries float noise:
    # at `stage_c_units(100.0, cap_mb=7.7, retired_mb=0.0)` the stop is `11.55` and
    # the reconstruction is `11.549999999999997` — one ulp UNDER it — so an org
    # NINE TIMES over its stop published `admits_at_stop_boundary: true`. A sweep
    # of 20,000 fractional-cap inputs found 201 such over-budget `true`s. The
    # boundary figure exists to warn that the stop is a BOUNDARY, never a target,
    # so the verdict is the semantic predicate the gate itself applies — an org
    # STRICTLY under its stop admits (nothing needs shedding); an org AT or over it
    # does not, because `used >= refuse_at` refuses with or without a pass — which
    # is float-stable and is what `shed_target_mb`'s own branches say. ⛔ THIS
    # PARAGRAPH USED TO END "the published figure stays the reconstruction, so the
    # two are one ulp apart in the cases above" — FALSE as of round 17 below, which
    # replaced the reconstruction with `min(org_mb, stop)`: both are now EXACT, so
    # the published pair and the verdict agree to the last bit at every input. Read
    # the paragraph below; this one is the reason the predicate changed, not a
    # description of what ships.
    #
    # ⛔ AND THE PUBLISHED FIGURE IS NOW FLOAT-EXACT TOO (review round 17, P2-1).
    # Leaving the reconstruction there kept the pair one ulp apart in the OTHER
    # direction at some fractional caps: `stage_c_units(100.0, cap_mb=7.7,
    # retired_mb=0.0)` publishes `11.549999999999997` against a stop of `11.55`, so
    # a reader recomputing `org_after < hard_stop` from the JSON reads TRUE beside
    # `admits_at_stop_boundary: false` — an org nine times over its stop, told the
    # boundary admits. `min(org_mb, stop)` is what the arithmetic MEANS and it is
    # exact: an org over the stop lands ON it, an org under it lands where it
    # already was. Both operands are inputs, so no subtraction noise can enter.
    org_at_stop_boundary = (None if at_stop is None
                            else min(org_mb, stop))
    return {
        "live_graph_mb": live_mb,
        "retired_graph_mb": retired_mb,
        "org_sum_mb": org_mb,
        "cap_mb": cap_mb,
        "hard_stop_mb": stop,
        "org_excess_mb": round(org_mb - cap_mb, 3),
        "org_excess_over_stop_mb": round(org_mb - stop, 3),
        "per_graph_target_mb": at_cap,
        "per_graph_target_at_stop_boundary_mb": at_stop,
        "org_after_at_stop_boundary_mb": org_at_stop_boundary,
        "admits_at_stop_boundary": (at_stop is not None and org_mb < stop),
        "reachable": at_cap is not None,
        # `shed_target_mb` returns None exactly when the excess is not strictly
        # smaller than the graph, i.e. when no figure in [0, live) lands the org
        # under the stop — so this IS the strict predicate, not an equality test.
        "reachable_at_stop": at_stop is not None,
        "note": (
            # ⛔ THE "NOTHING TO DO" CASE HAS ITS OWN ARM (review round 12, P3).
            # An org already under the cap needs no pass at all, but every arm
            # below fired for it — `shed_target_mb` returns the graph's WHOLE
            # size on the `excess <= 0` branch, so `at_cap` is not None and the
            # note read "the live graph can reach the cap on its own" for a graph
            # that was never over it. That is the default shape of a run that does
            # not pass `--retired-mb`.
            "the org is already under the cap — no pass is needed"
            if org_mb < cap_mb else
            "the live graph alone cannot bring the org under the CAP or the "
            "STOP — a pass over it deletes everything the executor allows and "
            "still refuses"
            if at_cap is None and at_stop is None else
            "the live graph can clear the stop but not the cap — the write is "
            "admitted only until the next few bytes"
            if at_cap is None else
            "the live graph can reach the cap on its own"),
    }


def stage_d_shadow(proj: Any, folded: Any, *, graph_id: str, target_mb: float,
                   record: FakeRecord, org_id: str) -> dict[str, Any]:
    """What WOULD the policy evict — under a default deployment and instrumented."""
    from tortoise.projection_eviction import make_room, rank

    ranked = rank(folded)
    labels: dict[str, int] = {}
    for item in ranked:
        labels[item.label] = labels.get(item.label, 0) + 1
    # ⛔ STAGE D KEEPS ITS PROBES TOO (review round 15, P2-1). Both were built as
    # inline arguments, so a record transport that RAISED was published as "5 held
    # (record cannot serve)" with nothing in the report able to tell that from a
    # record that answered NO — the class round 14 fixed one stage earlier. The
    # two D reports now carry `record_probe_errors` beside the executor's own
    # words, so a broken instrument cannot be read as the policy's behaviour.
    probe = record_probe(record, org_id, graph_id)
    dry = make_room(
        proj.g, target_mb=target_mb,
        measure=lambda: _reading(proj),
        record_probe=probe,
        folded=folded, batch=200, max_passes=6, dry_run=True)
    # The DEFAULT deployment, MEASURED rather than assumed: the policy's own fold
    # is asked for its rows through the real reader, and both signal predicates are
    # recorded beside it.
    # ⛔ `TORTOISE_READ_LEDGER` GATES THE WRITER, NOT THE READER (review round 14,
    # P2-2). This comment used to conclude "so with it unset there is no candidate
    # pool at all", which is FALSE: `read_ledger.fold()` never consults `enabled()`
    # — it reads whatever `ledger_path()` resolves, and returns empty only when
    # that FILE does not exist. On a box that holds a ledger file (self-hosted, or
    # one that ran with the flag on before it was turned off) the pool is that
    # file, and arming would evict against an input `SEARCH-ARCHITECTURE.md` §7
    # refuses. That is why the rows are READ BESIDE the flags: the flags say what
    # the deployment would WRITE, and `read_ledger_rows` says what it would RANK,
    # and they are not the same fact.
    from tortoise import read_ledger, usage_signal

    default_fold = read_ledger.fold()
    empty = rank(default_fold)
    default_flags = {
        "read_ledger_enabled": bool(read_ledger.enabled()),
        "usage_signal_enabled": bool(usage_signal.enabled()),
        "read_ledger_rows": len(default_fold.rows),
    }
    default_probe = record_probe(record, org_id, graph_id)
    default_dry = make_room(
        proj.g, target_mb=target_mb,
        measure=lambda: _reading(proj),
        record_probe=default_probe,
        # ⛔ THE SAME FOLD THE COUNT CAME FROM. A hand-made `LedgerFold()` beside
        # `ranked_keys: len(rank(default_fold))` is two different deployments in
        # one row: on a box where the ledger IS on, `ranked_keys` reports the real
        # candidates while the plan beside it is built from an empty fold, so the
        # report publishes "N ranked keys" next to `considered: 0` / "no
        # evictable candidates" — a contradiction a reader would resolve in the
        # direction that flatters the arm. The fold is the policy's ONLY input;
        # count and plan must come from the same one.
        folded=default_fold, batch=200, max_passes=6, dry_run=True)
    never_read = sum(1 for c in ranked if c.heat == 0.0)
    return {
        "instrumented": {
            "ranked_keys": len(ranked),
            "by_label": labels,
            "never_read": never_read,
            # A DRY RUN removes nothing: `removed` is 0 and the report is the
            # plan, not an outcome. The `errors` list is the executor's own
            # per-pass verdicts (HELD / REFUSED …), which is where a silent
            # no-op would surface.
            "report": dry.as_dict(),
            # Which probes never ANSWERED. Without it a raising transport and a
            # record that said no are the same report (review round 15, P2-1).
            "record_probe_errors": list(probe.raised) or None,
        },
        "default_deployment": {
            "ranked_keys": len(empty),
            "signals": default_flags,
            "report": default_dry.as_dict(),
            "record_probe_errors": list(default_probe.raised) or None,
        },
    }


def stage_e_signal(folded: Any, *, tmpdir: Path | None = None) -> dict[str, Any]:
    """Can the SANCTIONED usage signal rank the population the policy ranks first?

    `docs/architecture/SEARCH-ARCHITECTURE.md` §7 and `STORAGE-ARCHITECTURE.md`
    §17.4.6 make `read_ledger` off-limits as a product input and name
    `tortoise/usage_signal.py` (`#14011`) as the artifact that replaces it. This
    stage measures what that substitution actually does to the policy's candidate
    pool, because the two signals do NOT have the same opinion:

    * the policy ranks a **never-read** key first (heat 0.0) — for a real corpus
      that is most of it;
    * `usage_signal.coldest_first()` returns **served coordinates only**, and says
      why: an unserved key is "this signal has no opinion", not "cold" — folding
      them in would evict brand-new data, i.e. creation recency by the back door.

    Both sides are measured here (`served`, `unserved`, and what `coldest_first`
    returns), so the size of the gap is a number rather than an argument.
    """
    import tempfile

    from tortoise import read_ledger, usage_signal

    served_rows: dict[str, list[dict[str, Any]]] = {}
    # ⛔ A SKIP THAT NOTHING COUNTS IS A SILENT DROP (review round 16, P2-1). The
    # `continue` below skips a label outside `read_ledger.KEY_FIELDS` BEFORE
    # `usage_signal.record_serves` is ever called, so the signal never receives the
    # row and `reading.unresolved_skips` — which counts rows the signal GOT without
    # a key — stays 0. The comment used to claim the skip "will show up in
    # `unresolved_skips` below"; it cannot. So the skip is counted HERE, and it is
    # published beside it: a non-zero count with a short `served_coordinates` is the
    # only way a mis-keyed label is visible in the JSON instead of arriving as
    # "nothing was served" — and the drop inflates `unserved_of_pool` in exactly
    # the direction that flatters "the sanctioned signal cannot rank this pool".
    out_of_contract: list[str] = []
    for (_tenant, label, key), row in folded.rows.items():
        if (row.read_count or 0) > 0:
            # ⛔ THE IDENTITY CONTRACT, NOT AN id-SHAPED GUESS (review round 5,
            # P3-B). Every row used to be emitted as `{"id": key}`, but the
            # contract keys `Source` on `url` and `Event` on `eventId`
            # (`read_ledger.KEY_FIELDS`, reached by `usage_signal.row_key` →
            # `read_ledger.row_key`). A served `Source` therefore resolved to
            # `None`, was counted as an UNRESOLVED row and dropped — so
            # `served_coordinates` came out short and `unserved_of_pool` long,
            # i.e. the gap this stage exists to measure was INFLATED in the
            # direction that flatters the conclusion. The field name comes from
            # the same map the reader uses, so the two cannot drift.
            field_name = read_ledger.KEY_FIELDS.get(label)
            if field_name is None:
                # A label outside the contract has no key this reader can address;
                # skip it rather than invent one, and COUNT it — see
                # `out_of_contract` above. (It cannot reach `unresolved_skips`:
                # that field counts rows the signal received without a key.)
                out_of_contract.append(f"{label}/{key}")
                continue
            served_rows.setdefault(label, []).append({field_name: key})
    with tempfile.TemporaryDirectory(dir=str(tmpdir) if tmpdir else None) as td:
        path = Path(td) / "usage.jsonl"
        for label, rows in served_rows.items():
            usage_signal.record_serves(label, rows, path=path, tenant_id=None)
        reading = usage_signal.refresh(path=path)
        ordered = reading.coldest_first()
        all_keys = [row.key for row in folded.rows.values()]
        unserved = reading.unserved_keys(all_keys)
        reason = getattr(reading, "refusal_reason", None)
        if callable(reason):
            reason = reason()
        return {
            "orderable": bool(getattr(reading, "orderable", False)),
            "refusal_reason": str(reason)[:200] if reason else None,
            "served_coordinates": len(ordered),
            "unserved_of_pool": len(unserved),
            "pool": len(all_keys),
            # ⛔ THE HOLE IS PUBLISHED, not just dropped. A row this signal could
            # not key is `unresolved_skips` on the reading; a non-zero count here
            # beside a short `served_coordinates` is what makes a mis-keyed label
            # visible in the JSON instead of arriving as "nothing was served".
            "unresolved_skips": int(getattr(reading, "unresolved_skips", 0) or 0),
            # The labels the contract gives no key: skipped, never shown to the
            # signal, and therefore invisible to `unresolved_skips`.
            "out_of_contract_rows": len(out_of_contract),
            "out_of_contract_examples": out_of_contract[:5] or None,
            "note": (
                "coldest_first ranks SERVED coordinates only; the never-served "
                "mass — the population the current policy ranks first — is not "
                "ordered by this signal at all"),
        }


def _reading(proj: Any) -> Any:
    from tortoise.graph_storage import measure_projection_storage

    return measure_projection_storage(proj)


def _verdict_token(arm: dict) -> str:
    """One of three, because ``admitted`` has three values.

    ⛔ ``None`` IS NOT ``False`` (review round 13, P2-2): it is the gate's
    fail-closed arm, `QuotaCheckError` — the check itself failed, so nothing was
    refused and nothing was admitted. Rendering it as `REFUSES` publishes an
    instrument failure as a verdict.
    """
    admitted = arm.get("admitted")
    if admitted is None:
        return "COULD-NOT-ASK"
    return "ADMITS" if admitted else "REFUSES"


def _unmeasured_reason(reading: Any) -> str | None:
    """Why *reading* cannot be published as a figure, or ``None`` when it can.

    ⛔ A BROKEN METER IS NOT A 0 MB GRAPH (review round 3, P2-1).
    `graph_storage._failed_reading` returns a TOTAL, ZERO-VALUED reading
    (``total_mb=0.0, ok=False``), so `reading.total_mb or 0.0` — or any
    `max(0.0, x - y)` built on it — turns a failed `GRAPH.MEMORY USAGE` into a
    measurement: a fabricated `freed_mb`, a `live_graph_mb: 0` that makes "the
    live graph alone cannot bring the org under the CAP or the STOP" look
    measured, and a `target_mb = 0.0` that a MUTATING pass would sweep toward.
    The ``ok`` flag is the only thing that distinguishes the two, so every
    reading a published figure comes from is checked through here.
    """
    if getattr(reading, "ok", False):
        return None
    return str(getattr(reading, "error", None) or "no reading")[:300]


def _publish(report: dict[str, Any], out: str | None) -> bool:
    """Write the report, so a run that could not measure still leaves evidence.

    ⛔ RETURNS WHETHER IT WROTE (review round 14, P3). An unwritable `--out`
    (`PermissionError`, a full disk, a path through a file) used to escape `main`
    as a traceback — exit 1, outside this tool's closed vocabulary (0 measured ·
    2 usage or refusal · 3 could not measure). A destination the tool cannot write
    is a USAGE refusal (2).

    ⛔ AND A LATE FAILURE STILL EMITS THE MEASUREMENT ON STDOUT (review round 16,
    P2). This used to print only the OS error and return `False`, so a write that
    failed at the END — after `--execute` had already `GRAPH.DELETE`d and rebuilt
    the named graph — threw away the whole artifact while reporting `2` ("usage,
    nothing happened"). The blob is now printed on stdout on that path too, which
    is what this docstring always promised; the destination is ALSO pre-flighted
    before anything dials (`_preflight_out`), so the destructive-then-lose order
    cannot happen in the first place.
    """
    blob = json.dumps(report, indent=2, sort_keys=True, default=str)
    if out:
        try:
            Path(out).parent.mkdir(parents=True, exist_ok=True)
            Path(out).write_text(blob + "\n")
        except OSError as exc:
            print(f"could not write the report to {out}: {exc}", file=sys.stderr)
            print(blob)
            return False
        print(f"wrote {out}")
        return True
    print(blob)
    return True


def _preflight_out(out: str | None) -> str | None:
    """`None` when the destination can be written, else the reason it cannot.

    ⛔ BEFORE ANYTHING DIALS (review round 16, P2). `--out` was the only operator
    input with no pre-flight: `--port`, `--cap-mb`/`--retired-mb`/`--shed-mb`, the
    protected name and `--host` are all validated before the first connection, and
    each is pinned to fire `opened == []`. The destination was first touched at
    the very end, so an unwritable one let an `--execute` run `GRAPH.DELETE` and
    rebuild the named graph and THEN lose the entire report — and answered `2`,
    which reads as "usage error, nothing happened". A re-run would repeat the
    destructive step. Creates the parent (this tool has always created it) and
    opens in append mode, which proves writability without truncating anything a
    previous run left.
    """
    if not out:
        return None
    try:
        Path(out).parent.mkdir(parents=True, exist_ok=True)
        Path(out).open("a").close()
    except OSError as exc:
        return f"{type(exc).__name__}: {exc}"
    return None


# ── entry point ────────────────────────────────────────────────────────────


def reset_graph(db: Any, graph: str, *, execute: bool) -> bool:
    """Delete the fixture graph — ⛔ ONLY when this run is allowed to mutate it.

    Returns whether this run STARTED FROM AN EMPTY GRAPH, which is the fact the
    report publishes (``graph_reset``) and the fact the guard test pins.

    ⛔ WHY THIS IS A FUNCTION AND NOT AN `if` INSIDE `main`. The delete used to be
    issued unconditionally, *before* any stage ran, so a run that was measuring
    read-only still wiped the named graph — and the only thing between that and a
    production graph was a name test whose own help text presented
    ``--i-mean-it`` as the way to *measure* a protected graph. A reader following
    the tool's instruction therefore destroyed what it was telling them to
    measure. ``--execute`` is the tool's stated mutation opt-in; the graph reset
    is a mutation, so it is behind the same switch.

    ✅ A SUPPRESSED FAILURE IS NOT A RESET. The delete used to sit inside
    `contextlib.suppress(Exception)` and nothing read whether it had worked, so a
    refused delete left the previous run's nodes in place and the report still
    described a fresh fixture. The failure is contained (never a traceback — an
    absent graph is a legitimate answer) but it is now REPORTED: `True` when the
    run started from an empty graph, `False` only when the delete was REFUSED on a
    graph that exists. `nodes` beside `nodes_planned` in the report makes residue
    visible either way.
    """
    if not execute:
        return False
    try:
        db.execute_command("GRAPH.DELETE", graph)
    except Exception:
        # ⛔ "NOTHING TO DELETE" IS NOT "THE DELETE WAS REFUSED". With the
        # constructor now write-free (`skip_health_check=True`,
        # `ensure_indexes=args.execute`), a first `--execute` run reaches this
        # branch on a graph the store does not hold: FalkorDB raises
        # `ResponseError Invalid graph operation on empty key` for an ABSENT
        # graph, and the old path only got past it because opening the projection
        # minted the graph with its DDL. The question this flag answers is "did
        # this run start from an empty graph", and an absent graph is exactly
        # that — so it says so, and `False` stays for a delete that really was
        # refused on a graph that EXISTS (where the previous run's nodes survive).
        return not _graph_exists(db, graph)
    return True


def _mint_guard(db: Any, graph: str, *, execute: bool) -> str | None:
    """Why this run must NOT proceed, or ``None`` when it may.

    ⛔ THE GUARD IS A FUNCTION SO EVERY ONE OF ITS FOUR ANSWERS IS PINNED BY A
    TEST (review round 9, P2-2/P2-3). Inline in `main` only two of them were
    reachable — held and absent, both on a real store — so two silent regressions
    were green: `_graphs_held` answering ``True`` on an unreadable list (the
    read-only run mints again, which is the round-8 defect returning), and this
    predicate losing its ``execute`` exemption (the documented reproduce command
    becomes `exit 3 … Pass --execute` while telling the operator to pass the flag
    they just passed).

    ``--execute`` is exempt and asks the store NOTHING: it is the documented way
    to CREATE a graph (`reset_graph` + `build_graph`), so an absent graph is the
    expected input there, not a refusal.
    """
    if execute:
        return None
    held = _graphs_held(db, graph)
    if held is True:
        return None
    if held is False:
        return (
            f"could not measure: the store does not hold {graph!r} — a run "
            f"without --execute does not CREATE it (the first GRAPH.QUERY "
            f"would), so there is nothing here to measure. Pass --execute to "
            f"build the fixture, or name a graph the store holds.")
    return (
        f"could not measure: the store's graph list could not be read, so "
        f"whether {graph!r} exists is UNKNOWN — refusing rather than minting it "
        f"with the first GRAPH.QUERY.")


def _graphs_held(db: Any, graph: str) -> bool | None:
    """Is *graph* in the store? ``None`` when the store could not be asked.

    ⛔ NOT ``_graph_exists`` below, and the difference is the failure polarity.
    That one answers ``True`` on a failure ON PURPOSE — it is consulted only
    after a delete raised, where "I could not tell" must not be published as "the
    run started from an empty graph". Here the caller is a WRITE guard, so the
    same unknown must not be read as "go ahead": `None` is its own answer and
    the caller refuses on it. Two questions, two answers.
    """
    try:
        return graph in set(db.list_graphs())
    except Exception:
        return None


def _graph_exists(db: Any, graph: str) -> bool:
    """Does the store hold *graph*? Best-effort, and ``True`` when unreadable.

    ⛔ ``True`` on a failure, deliberately: this is consulted only AFTER a delete
    raised, and "I could not tell whether the graph exists" must not be published
    as "the run started from an empty graph".
    """
    try:
        return graph in set(db.list_graphs())
    except Exception:
        return True


def count_nodes(proj: Any) -> int | None:
    """How many nodes the graph ACTUALLY holds — ``None`` when it cannot be read.

    ⛔ THIS IS A `GRAPH.QUERY`, SO IT MINTS AN ABSENT GRAPH. FalkorDB creates the
    key on any `GRAPH.QUERY` (measured), which is why `main` refuses a read-only
    run on a name the store does not hold BEFORE this is reached — the count is
    only asked of a graph the run has already established exists.

    ⛔ `build_graph` returns the arithmetic it was asked to create, which is a
    PLAN, not a count: `reset_graph` returns ``False`` when `--execute` was not
    passed *and* when the delete raised (its failure is contained, not raised), so
    a read-only run or a refused delete leaves the previous graph in place and the
    arithmetic number would still be published as what the run measured. Read it
    back instead — and `None`, not `0`, when the read itself fails, because a
    count nobody could read is not an empty graph.
    """
    try:
        rows = proj.g.query("MATCH (n) RETURN count(n)").result_set
    except Exception:
        return None
    if not rows or not rows[0]:
        return None
    try:
        return int(rows[0][0])
    except (TypeError, ValueError):
        return None


#: The environment variable a lane's own container is published on
#: (`tools/test_lane.py::lane_seam_env`), and the historical port kept only as a
#: FALLBACK for a box that has an instance there.
PORT_ENV = "TORTOISE_TEST_DOCKER_PORT"
FALLBACK_PORT = 16393

#: Where a resolved port came from. ⛔ ``"fallback"`` is a GUESS — nothing named it,
#: so this run has no evidence the graph behind it is ours — and a guess must never
#: authorise a MUTATION. Measuring on it is allowed (a box that really does serve
#: 16393 is a legitimate target for a read); resetting it is refused in `main`.
PORT_SOURCE_FLAG = "flag"
PORT_SOURCE_ENV = "env"
PORT_SOURCE_FALLBACK = "fallback"


def resolved_port(explicit: int | None) -> tuple[int, str]:
    """``(port, source)`` for the run — ``source`` is one of the three above.

    ⛔ THE SOURCE IS PART OF THE ANSWER, not decoration: ``--execute``
    ``GRAPH.DELETE``s and repopulates whatever answers on the resolved port, so
    "I was told this port" and "I guessed this port" must not be the same value.
    `tools/test_lane.py::pick_port` hands out the first FREE port in
    16390–16499, so the fallback can be a SIBLING lane's live container: reading
    it publishes another lane's numbers, and resetting it destroys that lane's
    graph.
    """
    if explicit is not None:
        return explicit, PORT_SOURCE_FLAG
    if (os.environ.get(PORT_ENV) or "").strip():
        return default_port(), PORT_SOURCE_ENV
    return FALLBACK_PORT, PORT_SOURCE_FALLBACK


def default_port() -> int:
    """The port to measure when the caller names none.

    ⛔ ``TORTOISE_TEST_DOCKER_PORT`` FIRST, because that is the port THIS lane's
    container was published on. `tools/test_lane.py::pick_port` hands out the
    first FREE port in its own ``PORT_RANGE`` (16390–16499), so a hard-coded
    default is a guess — and every stage here acts on whatever answers on that
    port, while `--execute` ``GRAPH.DELETE``s and repopulates the graph it is
    pointed at. A wrong default therefore does not fail; it measures — and, with
    `--execute`, rewrites — a SIBLING lane's graph and publishes the figures as
    this one's. So an UNUSABLE variable is a refusal (``ValueError``, which
    `main` turns into the usage exit) rather than a silent fallback to a port
    this run has no reason to believe is ours.

    ⛔ AN ABSENT VARIABLE IS NOT AN UNUSABLE ONE, and this docstring used to blur
    the two (review round 9, P3): with ``TORTOISE_TEST_DOCKER_PORT`` UNSET this
    returns ``FALLBACK_PORT`` — a guess, stated as such in ``--help`` and in the
    run's own report — because refusing outright would make the tool unusable
    outside a `test_lane` shell. What the refusal covers is a value that IS set
    and is not a port. `--execute` on a guessed port still resets whatever answers
    there, which is why the help names it and why the lane's own command passes the
    variable explicitly.
    """
    raw = (os.environ.get(PORT_ENV) or "").strip()
    if not raw:
        return FALLBACK_PORT
    try:
        port = int(raw)
    except ValueError:
        raise ValueError(
            f"{PORT_ENV}={raw!r} is not a port number — pass --port explicitly, "
            f"from the container this lane started") from None
    if not 1 <= port <= 65_535:
        raise ValueError(
            f"{PORT_ENV}={port!r} is outside 1..65535 — pass --port explicitly, "
            f"from the container this lane started")
    return port


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=None,
                    help=f"the LANE-LOCAL FalkorDB port (`tools/test_lane.py`) — "
                         f"the one YOUR lane's container was published on, which "
                         f"`uv run python tools/test_lane.py uri` prints. Default: "
                         f"${PORT_ENV} when that is exported by the lane, else "
                         f"{FALLBACK_PORT} — a hard-coded port can be a SIBLING "
                         f"lane's container, and `--execute` would reset it")
    ap.add_argument("--password", default="")
    ap.add_argument("--graph", required=True, help="the lane-local graph name")
    ap.add_argument("--org", required=True, help="the org id this graph bills to")
    ap.add_argument("--graph-id", default="g_lane", help="the record's graph_id")
    ap.add_argument("--cap-mb", type=float, required=True,
                    help="the allowance to exercise the arithmetic with")
    ap.add_argument("--retired-mb", type=float, default=0.0,
                    help="bytes in OTHER graphs of the org (the retired-graph shape)")
    ap.add_argument("--points", type=int, default=8000)
    ap.add_argument("--hubs", type=int, default=200)
    ap.add_argument("--sources", type=int, default=40)
    ap.add_argument("--shed-mb", type=float, default=6.0,
                    help="how much stage A asks the pass to shed, in measured MB")
    ap.add_argument("--growth-points", type=int, default=800,
                    help="writes the graph accepts between the sweep and the refusal")
    ap.add_argument("--execute", action="store_true",
                    help="reset the graph, build the fixture and let stage A "
                         "mutate it; WITHOUT this the run WRITES NOTHING at all "
                         "— no fixture CREATE, no growth CREATE, no "
                         "GRAPH.DELETE, no schema DDL and no health-probe "
                         "GRAPH.QUERY from opening the projection — and only "
                         "measures what the graph already holds, refusing "
                         "(exit 3) when the store does not hold that graph "
                         "rather than minting it. ⛔ IT ALSO REQUIRES A PORT "
                         "SOMETHING NAMED: refused (exit 2) when neither --port "
                         "nor $TORTOISE_TEST_DOCKER_PORT is given, because the "
                         f"built-in default ({FALLBACK_PORT}) is a guess and a "
                         "sibling lane's container can be behind it")
    ap.add_argument("--i-mean-it", dest="mean_it", default=None,
                    help="required when --graph names a protected graph — the "
                         "fleet's literals, or an org_*/team_* production shape")
    ap.add_argument("--out", default=None, help="write the JSON report here")
    args = ap.parse_args(argv)

    # ⛔ THE PRECEDENCE LIVES IN ONE PLACE (`resolved_port`), and the flag arm is
    # reached because the explicit port is passed IN rather than tested for here: a
    # second copy of "flag wins over env" is how the two drift.
    try:
        args.port, port_source = resolved_port(args.port)
    except ValueError as exc:
        print(f"refusing to guess the port: {exc}", file=sys.stderr)
        return 2

    # ⛔ A GUESSED PORT MUST NOT AUTHORISE A WRITE. The fallback is this tool's own
    # historical literal, and `test_lane.py::pick_port` publishes lanes on the same
    # 16390–16499 range, so `--execute` there can `GRAPH.DELETE` a SIBLING lane's
    # graph and publish its figures as this one's. Read-only measurement on the
    # fallback stays legal (a box that really serves it is a real target); the
    # MUTATING mode requires a port something named — the env `test_lane.py` exports
    # or an explicit flag. Fail closed, and say which.
    if args.execute and port_source == PORT_SOURCE_FALLBACK:
        print(
            f"refusing --execute on the fallback port {args.port}: nothing named "
            f"it (${PORT_ENV} is unset and --port was not given), so this run "
            f"cannot tell this lane's graph from a sibling lane's — and "
            f"--execute DELETEs and rebuilds the graph it is pointed at. Start "
            f"the lane's own container and pass its port: "
            f"`uv run python tools/test_lane.py uri`, then --port <that port> "
            f"(or export ${PORT_ENV}).",
            file=sys.stderr)
        return 2

    # ⛔ A FIGURE THAT CANNOT BE A FIGURE IS A USAGE ERROR, not a traceback later
    # (review round 12, P2-1). `--cap-mb` reaches the gate as an allowance, and
    # `nan`/`inf`/a negative reach `QuotaCheckError` — the gate's fail-closed arm —
    # which used to escape `main` as exit 1 with no report. Refused here, before
    # anything dials, so the tool's closed vocabulary holds for every input.
    for flag, value, strict in (("--cap-mb", args.cap_mb, True),
                                ("--retired-mb", args.retired_mb, False),
                                ("--shed-mb", args.shed_mb, False)):
        if not math.isfinite(value) or (value <= 0 if strict else value < 0):
            print(f"refusing {flag} {value!r} — it must be a finite "
                  f"{'positive' if strict else 'non-negative'} number of MB; a "
                  f"figure that cannot be one is not a measurement", file=sys.stderr)
            return 2

    # ⛔ THE REPORT DESTINATION IS PRE-FLIGHTED TOO, BEFORE ANYTHING DIALS (review
    # round 16, P2). It was the only operator input with no guard here, and the
    # consequence was not a message: an unwritable `--out` let an `--execute` run
    # `GRAPH.DELETE` and rebuild the named graph FIRST, and then discarded the whole
    # report at the end while answering 2 ("usage — nothing happened"). A re-run
    # would repeat the destructive step for the same nothing.
    out_refusal = _preflight_out(args.out)
    if out_refusal is not None:
        print(f"refusing --out {args.out!r} — the report could not be written "
              f"there ({out_refusal}); refusing BEFORE the run so a destructive "
              f"--execute cannot happen and then lose its own artifact",
              file=sys.stderr)
        return 2

    if protected_name(args.graph) and args.mean_it != args.graph:
        print(f"refusing to address {args.graph!r} — it is a protected graph name "
              f"(the literals {sorted(PROTECTED_GRAPHS)} and every "
              f"{list(PROTECTED_PREFIXES)}-prefixed hosted shape); pass "
              f"--i-mean-it {args.graph} only if you truly mean to measure THAT "
              f"graph. ⛔ `--execute` is what RESETS AND REBUILDS a graph (the "
              f"fixture is created there and nowhere else); without it this run "
              f"writes nothing at all — no fixture CREATE, no growth CREATE, "
              f"no GRAPH.DELETE, and no schema DDL or health-probe GRAPH.QUERY "
              f"from opening the projection — so it measures the graph as it "
              f"stands and deletes nothing. Nor does it MINT a name the store "
              f"does not hold: that run refuses with exit 3, because the first "
              f"GRAPH.QUERY would create the graph.",
              file=sys.stderr)
        return 2

    from tortoise.projection import FalkorProjection, _is_loopback_host

    # ⛔ THE HOST IS THE OTHER HALF OF THE SAME AXIS AS THE PORT (review round 15,
    # P3). The port gets a named-or-refuse rule because a guessed one can reach a
    # SIBLING lane's container; the host got nothing, so `--execute --host
    # 203.0.113.9` reset and rebuilt a graph on any server that answered — the
    # tool's own docstring says it never touches production, and only the NAME
    # guard stood between the two. One predicate, already shared by the redirect
    # and the session tripwire (`tortoise.projection._is_loopback_host`), so a
    # typo'd or remote box is refused at the same point the port is. Placed after
    # this import and before ANY construction, so nothing has dialled yet.
    if args.execute and not _is_loopback_host(args.host):
        print(f"refusing --execute on {args.host!r} — a mutating run may only "
              f"reset and rebuild a graph on a LOOPBACK store; this tool measures "
              f"a lane-local FalkorDB, never a remote or production box. Drop "
              f"--execute to measure the graph read-only, or point --host at "
              f"localhost/127.0.0.1/::1.", file=sys.stderr)
        return 2

    # ⛔ THE FLAG PAIR, NOT `--execute` ALONE — the constructor writes for the tool
    # when it is not told otherwise. BOTH constructions used to omit
    # `ensure_indexes`, and the first omitted `skip_health_check` too, so a run
    # whose own help promised "WRITES NOTHING" still issued the health probe's
    # `GRAPH.QUERY` and the schema DDL — and on a graph the store does not hold
    # the probe's first `GRAPH.QUERY` CREATES IT. The guard's own
    # `--i-mean-it org_acme` route is how an operator would read a PRODUCTION
    # graph, which is exactly the audience that must not be handed DDL.
    # `ensure_indexes=args.execute` keeps the one DDL the fixture NEEDS: after the
    # `GRAPH.DELETE` the fresh graph is indexed by the second construction below,
    # as before — a read-only run indexes nothing and creates nothing.
    # ⛔ WRITE-FREEDOM IS THE PAIR, and this repo already pins the mechanism:
    # `tests/test_10017_turn_parity_census.py::
    # test_write_freedom_needs_the_flag_PAIR_not_ensure_indexes_alone` —
    # "`ensure_indexes=False` ALONE still WRITES — the pair is the guarantee".
    try:
        probe = FalkorProjection(host=args.host, port=args.port,
                                 password=args.password, graph_name=args.graph,
                                 skip_health_check=True, ensure_indexes=False)
    except Exception as exc:  # the exit code IS the verdict here
        print(f"could not measure: no usable projection at "
              f"{args.host}:{args.port} ({type(exc).__name__}: {exc})",
              file=sys.stderr)
        return 3
    # ⛔ ONE HANDLE, CLOSED. This construction only supplies `db` to the reset and
    # was then REBOUND without `close()`, leaking the connection and its atexit
    # registration (review round 5, P3-C).
    try:
        # ⛔ A READ-ONLY RUN DOES NOT MINT THE GRAPH IT MEASURES (review round 8,
        # P2-1). The flag pair keeps the CONSTRUCTOR write-free, and that fix was
        # measured at the OPEN — which is not where the next `GRAPH.QUERY`
        # happens. `count_nodes` issues one, and FalkorDB creates the key on any
        # `GRAPH.QUERY` (measured on an embedded store: `GRAPH.LIST` empty, the
        # count returns `[[0]]`, the list then holds the name), so a read-only run
        # pointed at a name the store did not hold still MINTED it — the exact
        # write the pair was introduced to stop, one statement later. A typo, a
        # wrong box or a wrong name therefore left a stray graph behind, which a
        # later `--execute` run's `reset_graph` then sees as "exists". The guard
        # is here, before any statement reaches the graph, because "read-only"
        # has to be true of the FIRST query as well as of the constructor.
        #
        # ⛔ THE QUESTION IS ASKED OF `GRAPH.LIST`, which does not mint, and an
        # UNREADABLE list is its own answer: `_graphs_held` returns `None` there
        # and the run refuses. "I could not tell whether it exists" is not a
        # licence to create it. The predicate itself is `_mint_guard` below, so
        # the three read-only answers AND the `--execute` exemption are pinned by
        # their own arms instead of being reachable only through a full `main`.
        refusal = _mint_guard(probe.db, args.graph, execute=args.execute)
        if refusal is not None:
            print(refusal, file=sys.stderr)
            return 3
        reset = reset_graph(probe.db, args.graph, execute=args.execute)
    finally:
        probe.close()
    # ⛔ THE SECOND OPEN AND THE FIXTURE ARE INSIDE THE EXIT-CODE CONTRACT TOO
    # (review round 11, P2-1). Only the FIRST construction was wrapped, with the
    # comment "the exit code IS the verdict here" — so a store that died between
    # the probe and this open, or that refused the fixture `CREATE` under
    # `--execute`, left the process through an uncaught traceback (exit 1). The
    # tool publishes a CLOSED vocabulary — 0 measured · 2 usage or refusal · 3
    # could not measure — and 1 is not in it, so a caller scripting that vocabulary
    # read "lost store" as a generic error AND the run published no report at all.
    # A store that will not open or build is `could not measure`, which is a
    # verdict the caller can act on (`tools/cache_evict.py` repairs this same
    # class: "a REFUSAL (3), not a traceback and not exit 1").
    try:
        proj = FalkorProjection(host=args.host, port=args.port,
                                password=args.password, graph_name=args.graph,
                                skip_health_check=True,
                                ensure_indexes=args.execute)
    except Exception as exc:
        print(f"could not measure: the projection would not open at "
              f"{args.host}:{args.port} ({type(exc).__name__}: {exc})",
              file=sys.stderr)
        return 3
    # ⛔ NO FIXTURE WITHOUT `--execute`. The fixture was created UNCONDITIONALLY,
    # so a run whose own help called itself "read-only and issues no GRAPH.DELETE"
    # still `CREATE`d ~9,040 nodes into whatever graph it was pointed at — and the
    # protected-name refusal presented `--i-mean-it` as the way to MEASURE a
    # production graph, so the documented route to reading one wrote to it. Every
    # write is behind the same switch the delete is — the fixture and growth
    # `CREATE`s here, the constructor's health probe and DDL above, and the graph
    # MINT guarded above that — so a read-only run measures the graph as it stands
    # and leaves it byte-identical, or refuses when there is nothing there to
    # measure.
    planned = 0
    if args.execute:
        try:
            planned = build_graph(proj, points=args.points, hubs=args.hubs,
                                  sources=args.sources)
        except Exception as exc:
            # The fixture is a WRITE; a store that will not take it is not a
            # measurement of anything, and it must not read as a generic error.
            proj.close()
            print(f"could not measure: the fixture could not be built in "
                  f"{args.graph!r} ({type(exc).__name__}: {exc})",
                  file=sys.stderr)
            return 3
    record = FakeRecord(args.org, args.graph_id)
    folded = ledger_fold(points=args.points, hubs=args.hubs,
                         sources=args.sources)
    for (_tenant, label, key) in list(folded.rows):
        if label == "Source":
            record.put("Source", key)
        elif label == "Object":
            record.put("Object", key)
        else:
            record.put("Point", key)

    before = _reading(proj)
    live_mb = before.total_mb or 0.0
    # ⛔ A BROKEN METER IS NOT A 0 MB GRAPH. `graph_storage._failed_reading`
    # reports `total_mb=0.0`, and every stage below divides that 0.0 into a
    # verdict — so an unmeasurable projection would publish "0 MB → 0 MB, both
    # reachabilities false" as if it had measured something. That is exit 3's
    # only honest meaning, and it is why the code documents one.
    if not getattr(before, "ok", False):
        proj.close()
        print(f"could not measure: {args.graph!r} returned no usable storage "
              f"reading ({getattr(before, 'error', None) or 'no reading'})",
              file=sys.stderr)
        return 3
    nodes = count_nodes(proj)
    report: dict[str, Any] = {
        "measured_at": datetime.now(UTC).isoformat(),
        "graph": args.graph, "org": args.org,
        # WHICH port this measured, and how it was known — so a figure can be
        # audited on the axis that decides whether it is OURS. `"fallback"` can
        # only ever appear on a read-only run (a mutating one is refused above).
        # ⛔ AND WHICH HOST (review round 15, P3): the port alone cannot tell a
        # lane-local store from a remote one, so an artifact from another box was
        # indistinguishable from ours. `host` is the other half of that axis.
        "host": args.host,
        "port": args.port, "port_source": port_source,
        # What the graph HOLDS (read back) beside what the fixture was asked to
        # create — a failed/partial reset shows up as a gap between them instead
        # of being announced as the planned number. `nodes_planned` is 0 without
        # `--execute`, because no fixture was created.
        "nodes": nodes,
        "nodes_planned": planned,
        # ⛔ TOP-LEVEL `execute` (review round 9, P3): the README tells a reader to
        # read `graph_reset` BESIDE `execute`, and there was no such field here —
        # only the two seam arms carried one. Every other field in this report is
        # conditional on it (the fixture was written, the graph was reset, an
        # eviction is this run's), so it belongs at the top level, where a reader
        # arriving from the artifact can find it without descending into a stage.
        "execute": bool(args.execute),
        "graph_reset": reset,
        "live_graph_mb": live_mb,
        "cap_mb": args.cap_mb,
        "stages": {},
    }
    try:
        # GROWTH FIRST — the graph keeps accepting writes between the sweep and
        # the refusal, and that gap is exactly what makes a delta-derived refresh
        # understate the org. Measured with the same instrument, not assumed.
        # ⛔ GATED: this is a WRITE, and a read-only run writes nothing, so the
        # growth is 0 points and the figure it publishes is the graph's own.
        if args.execute:
            # ⛔ THE GROWTH BUILD IS A WRITE ON THE SAME PATH AS THE FIXTURE, AND IT
            # IS INSIDE THE EXIT-CODE CONTRACT TOO (review round 12, P2). The
            # fixture build above is guarded and this one was not, so a store that
            # refused the SECOND batch left through an uncaught traceback (exit 1)
            # — not in the published vocabulary (0 measured · 2 usage or refusal ·
            # 3 could not measure) — and published no report, losing the stages
            # that would have run. `could_not_measure` and exit 3 is the verdict a
            # caller can act on.
            try:
                build_graph(proj, points=args.growth_points, hubs=0, sources=0,
                            start=args.points)
            except Exception as exc:
                print(f"could not measure: the growth fixture could not be "
                      f"built in {args.graph!r} ({type(exc).__name__}: {exc})",
                      file=sys.stderr)
                report["could_not_measure"] = (
                    f"the growth fixture could not be built in {args.graph!r} "
                    f"({type(exc).__name__}: {exc}); every stage below derives "
                    f"its figures from it, so no stage ran")
                _publish(report, args.out)
                return 3
            report["growth_points"] = args.growth_points
        else:
            report["growth_points"] = 0
        grown = _reading(proj)
        grown_unmeasured = _unmeasured_reason(grown)
        report["live_graph_grown_mb"] = (None if grown_unmeasured
                                         else grown.total_mb)
        if grown_unmeasured:
            # ⛔ NO NUMERIC TARGET FOR A MUTATING PASS. Every stage below takes
            # `target_mb=max(0.0, grown_mb - shed_mb)`; with `grown_mb = 0.0` that
            # is a target of ZERO, and with `--execute` stage A sweeps up to
            # `batch × max_passes` nodes toward it. A failed reading must never
            # become a figure a mutating pass acts on, so nothing runs.
            report["could_not_measure"] = (
                f"the growth storage reading failed ({grown_unmeasured}); every "
                f"stage below derives its figures from it — no stage ran and no "
                f"mutating pass was given a target")
            _publish(report, args.out)
            return 3
        grown_mb = float(grown.total_mb)

        # D FIRST, and the order is load-bearing: the shadow pass must see the
        # fixture as BUILT. Run after A, its coldest `batch` candidates are the
        # nodes A already deleted, so its dry run reports "200 unresolvable" —
        # an ordering artefact of the tool, not a property of the policy (the
        # review's P2, and the reason the stage order is stated here).
        report["stages"]["D_shadow"] = stage_d_shadow(
            proj, folded, graph_id=args.graph_id,
            target_mb=max(0.0, grown_mb - args.shed_mb),
            record=record, org_id=args.org)
        # E: the sanctioned signal, and whether it can rank the same pool.
        report["stages"]["E_usage_signal"] = stage_e_signal(folded)

        # A: the seam, on a real graph — BOTH handle shapes.
        #
        # A1 passes the PROJECTION itself, which is the object a caller naturally
        # reaches for (and the thing `make_room`'s docstring names inside its
        # suggested `measure=lambda: measure_projection_storage(proj)` closure —
        # ⛔ that sentence documents the MEASURE argument, not what to pass as the
        # graph), and is what the fakes in the test suite accept. A2 passes the guarded
        # graph handle (`proj.g`), which is the shape the executor's statements
        # are written against. Never `--execute` on A1: it cannot resolve anything,
        # and a mutation there would be a mutation by accident.
        report["stages"]["A_seam_projection_handle"] = stage_a_seam(
            proj, record, folded, org_id=args.org, graph_id=args.graph_id,
            target_mb=max(0.0, grown_mb - args.shed_mb), execute=False)
        report["stages"]["A_seam_graph_handle"] = stage_a_seam(
            proj, record, folded, org_id=args.org, graph_id=args.graph_id,
            target_mb=max(0.0, grown_mb - args.shed_mb),
            execute=args.execute, handle=proj.g)
        after_a = _reading(proj)
        after_unmeasured = _unmeasured_reason(after_a)
        report["live_graph_after_mb"] = (None if after_unmeasured
                                         else after_a.total_mb)
        if after_unmeasured:
            # ⛔ B AND C ARE DERIVED FROM THIS FIGURE, so a failed reading is not
            # published as `live_graph_after_mb: 0` with a `freed_mb` and a
            # "cannot bring the org under the CAP or the STOP" note computed over
            # it. The pass already ran on a target derived from a VALID growth
            # reading; this reading only measures its effect, so nothing mutating
            # depended on it — and the run is not a verdict.
            report["could_not_measure"] = (
                f"the post-pass storage reading failed ({after_unmeasured}); "
                f"stages B and C are derived from it and are NOT reported, "
                f"because a failed reading is not a 0 MB graph")
            _publish(report, args.out)
            return 3
        after_mb = float(after_a.total_mb)
        # B: the re-read, against the gauge recorded BEFORE the growth and the pass.
        report["stages"]["B_reread"] = stage_b_reread(
            org_id=args.org, cap_mb=args.cap_mb,
            org_recorded_mb=live_mb + args.retired_mb,
            sweep_live_mb=live_mb,
            now_live_mb=grown_mb,
            after_live_mb=after_mb)
        # C: the units, on the graph as it stands after the pass.
        report["stages"]["C_units"] = stage_c_units(
            after_mb, cap_mb=args.cap_mb, retired_mb=args.retired_mb)

    except Exception as exc:
        # ⛔ THE STAGE BLOCK IS INSIDE THE EXIT-CODE CONTRACT TOO (review round 12,
        # P2). The handlers above cover a failed READING; none covers a stage
        # RAISING — a store fault mid-stage, or a defect in a stage — so an
        # exception here left through an uncaught traceback (exit 1), which is not
        # in the tool's published vocabulary (0 measured · 2 usage or refusal · 3
        # could not measure) and published no report at all, discarding the stages
        # that had already completed. The report is published with
        # `could_not_measure` naming the failure, so a caller reads a verdict.
        print(f"could not measure: a stage raised ({type(exc).__name__}: "
              f"{exc})", file=sys.stderr)
        report["could_not_measure"] = (
            f"a stage raised ({type(exc).__name__}: {exc}); the report carries "
            f"only the stages that completed")
        _publish(report, args.out)
        return 3
    finally:
        proj.close()

    # ⛔ AN UNWRITABLE `--out` IS A USAGE REFUSAL, not exit 1 (review round 14,
    # P3). The measurement is complete and the report exists — the operator named a
    # destination this process cannot write, which is `2`, the same verdict a bad
    # `--cap-mb` gets. `_publish` reports the OS error on stderr either way.
    return 0 if _publish(report, args.out) else 2


if __name__ == "__main__":
    raise SystemExit(main())
