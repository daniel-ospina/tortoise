"""Is there a ROW in the record for THIS tenant — asked through the tenant boundary.

`#15170` was filed on a measurement that read

    point (0, 0) · graph_event (0, 0) · session (0, 0) · source (0, 0) ·
    relation (0, 0) · object 0 · subject 0        → (rows, distinct orgs)

and concluded *"nothing has ever landed in them"*. The record was in fact being
written and committed at that moment (`/health` → `record_writes_applied: 3099`,
`record_last_write_at` equal to the instant of the read). The zero was the
RECORD'S TENANCY BOUNDARY working exactly as designed: `public` record tables
carry RLS keyed on `current_setting('app.current_org_id', true)`, and an unset
GUC makes `USING` see NULL — which Postgres reads as "no rows", never as an
error (`supabase/migrations/20261025000001_record_tenancy_role_and_guc.sql`,
item 4; pinned with an anti-vacuity guard in
`supabase/tests/20261022000001_record_tenancy_posture.sql` §8).
`record_projection.scope_connection()` sets that GUC transaction-locally, from
`TENANT_GUC_SQL` — the ONE spelling of it in production code
(`record_projection.py:365`, executed at `:8010`) — so every door that scopes
at all goes through it, and an ad-hoc `psql` on the same DSN sets nothing.

So the one command an operator reaches for is the one command that CANNOT
answer. This tool is the answer, and it is also the demonstration:

    raw    — the count with NO tenant GUC: what an ad-hoc `psql "$DSN" -c
             'select count(*) …'` sees. Under the app role this is 0 for every
             table, over a populated record.
    scoped — the same count after `scope_connection()`: the population.

Both are printed on the SAME connection in the SAME transaction, so
`raw 0 / scoped N` is not a coincidence — it is the boundary, measured. That
pair is the single most useful thing this tool emits, because it makes the
artifact impossible to repeat silently.

WHY A COUNT AND NOT `read_record_view`. The question is "is this tenant's
record empty?", not "what is in it": a per-table `count(*)` is two round trips
and no row materialisation — and every one of those statements is BOUNDED by
default (`DEFAULT_STATEMENT_TIMEOUT_MS`, overridable with `--statement-timeout`),
because the connect bound is not a scan bound and twenty-four unbounded counts over
the whole record is not "safe on a schedule". With both bounds in place it is safe to
run against production and safe to run on a schedule. ⛔ The DEFAULT is the whole
claim: `--statement-timeout 0` DISABLES the scan bound on purpose
(`#15170` post-merge review, P3 — the `if bound_ms:` guard made `0` a silent
bypass of the bound this paragraph asserted universally), and that run says so on
its own output rather than only in this docstring. The scoping is NOT
re-implemented here — it comes from
`record_projection.scope_connection`, the one declaration, which also refuses a
connection whose role bypasses RLS (a bypassing DSN would make `scoped == raw`
and the whole measurement meaningless).

⚠️ `--graph-resident` is what turns a count into a VERDICT. "The record has 0
rows for this tenant" is only a defect when the GRAPH has rows for it — with no
residency given, an empty record is reported as `EMPTY-SCOPE-UNJUDGED`, never as
a gap. This is `#13082`'s shape taken literally: the graph is a capped
projection, so a non-empty graph with an empty record is the one state that
means the record lost the data.

Usage
-----
    uv run python tools/record_tenant_count.py --org-id org_x --graph-id g_y
    uv run python tools/record_tenant_count.py --org-id org_x --graph-id g_y \
        --graph-resident 120 --json

Exit codes
----------
    0  DATA rows present for this tenant AND a residency was supplied (or the
       record is populated, so nothing is being judged). A row in a bookkeeping
       table (`record_cursor`) or a feed does NOT count — see below.
    3  RECORD-GAP: the graph has rows for this tenant and the record's DATA
       tables have none
    4  the record is NOT ARMED (no `TORTOISE_RECORD_DSN`) — a named state, and
       emphatically not a zero
    5  EMPTY-SCOPE-UNJUDGED: the record is empty and NO residency was given, or
       the graph is empty too. Its own code on purpose — see `EXIT_UNJUDGED`:
       exit 0 must never mean "not measured" on an eviction precondition
    2  usage: a tenant half was empty, `--graph-resident`, `--connect-timeout`
       or `--statement-timeout` was negative, or `record_dsn()` REFUSED the DSN
       it was given (a typo'd scheme, a hostless paste, raw whitespace)
    1  the record could not be read — a connect or posture refusal, a statement
       error or timeout, or an armed deployment with no Postgres driver installed

⛔ Never report exit 0 from this tool as "the record is healthy" without reading
the printed counts: `RECORD-PRESENT` means at least one row in at least one
**data** table, which is the boundary this issue needed and not a reconciliation.

⛔ AND `RECORD-PRESENT` MAY NOT REST ON A BOOKKEEPING ROW. The census counts
every table in `THE_RECORD_TABLES` (twelve), which includes `record_cursor` —
the per-graph POSITION ALLOCATOR's own row, which exists for every graph that
was ever seeded or is allocating (`record_allocator.SEED_SQL`;
`supabase/migrations/20261116000001_record_cursor_allocator.sql` grants the app
role SELECT on it and scopes it) — plus the journal's own record copy
(`journal_event`), the change feed built from it (`graph_event`) and the
narrative sidecar (`session_narrative`). A verdict answering `PRESENT` on any of
those answers it for a record holding **no node data at all**, which makes
`RECORD-GAP` unreachable for exactly the population this tool exists to check.
So the verdict rests on `_data_tables()` ALONE. The other rows are still counted
and printed — they are diagnostic — but they cannot satisfy the guard, and the
verdict is deliberately CONSERVATIVE in that direction: this reading is an
`#13989` eviction precondition, a guard on irreversible deletion, so it must
fail closed (#15176 review P1).
"""

from __future__ import annotations

import sys

# #5128: refuse a <3.12 interpreter before the imports below — a module-level
# 3.11+-only import would fail first (D9 shape).
if sys.version_info < (3, 12):  # noqa: UP036 — intentional RUNTIME guard
    print(
        f"tools/record_tenant_count.py requires Python >= 3.12 (got "
        f"{sys.version_info[0]}.{sys.version_info[1]}) — run it as "
        f"`uv run python tools/record_tenant_count.py`",
        file=sys.stderr,
    )
    # `EXIT_USAGE` (2), not `EXIT_ERROR` (1): 1 means "the record could not be
    # read", and an old interpreter is not a read failure. Defined below, so
    # the literal is spelled here rather than referenced before assignment.
    raise SystemExit(2)

import argparse
import contextlib
import json
from collections.abc import Iterable
from typing import Any

#: The verdict words. Closed set — a caller matching on stdout wires these names
#: (`--json`'s `verdict` field is the same word), so growing it is a change to
#: whatever consumes them rather than a wording tweak.
VERDICT_PRESENT = "RECORD-PRESENT"
VERDICT_GAP = "RECORD-GAP"
VERDICT_EMPTY_UNJUDGED = "EMPTY-SCOPE-UNJUDGED"
VERDICT_NOT_ARMED = "RECORD-NOT-ARMED"

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_USAGE = 2
EXIT_GAP = 3
EXIT_NOT_ARMED = 4
#: `EMPTY-SCOPE-UNJUDGED` gets its OWN code, not 0. Exit 0 must mean "measured
#: and present", because this tool is a PRECONDITION for irreversible graph
#: eviction (#13989): a shell consumer of the documented `if …; then evict; fi`
#: shape would otherwise arm deletion on a state that was never measured — the
#: exact "not-measured filed as a zero" collapse `#15170` is about, one layer
#: out from the count (#15176 review P2).
EXIT_UNJUDGED = 5

#: Bounds the census statements, not just the connect. Twelve `count(*)` scans
#: (twelve more unscoped) over a production record with no bound is not "safe on
#: a schedule", whatever the round-trip count says — every sibling record reader
#: bounds its own statement (`record_backup.record_row_counts:1079`,
#: `record_serve.py:1075`). Same mechanism they use: `set_config`, which takes a
#: bind parameter, never a formatted `SET`.
DEFAULT_STATEMENT_TIMEOUT_MS = 30_000


def _non_negative_int(text: str) -> int:
    """`--graph-resident` is an IDENTITY-ROW count: negative is a usage error.

    \u26d4 Not clamped, not ignored (`#15176` review, P3). `type=int` alone accepted
    `-5`, which then flowed into `verdict_for` as "the graph has no rows" and was
    reported `EMPTY-SCOPE-UNJUDGED`/exit 0 \u2014 a nonsense residency printed as an
    honest non-verdict, in a tool whose whole thesis is "never turn a
    not-measured into a zero". A usage error is the only honest answer to a
    residency that cannot describe a graph.

    `0` is legal: an empty graph is a coherent pair, not a bad flag.
    """
    value = _non_negative(text, what="identity-row count",
                          because="a graph cannot hold a negative number of "
                                  "identity rows, and accepting it would file a "
                                  "nonsense residency as an honest non-verdict")
    return value


def _non_negative_seconds(text: str) -> int:
    """`--connect-timeout` is a BOUND: negative is a usage error, `0` is not.

    \u26d4 A negative is not a driver error the caller can see: libpq reads it as
    "wait indefinitely" (`libpq-connect.html`, ``connect_timeout``), so `-5`
    removed the bound quietly \u2014 the sibling of the `--statement-timeout 0` case,
    but undocumented on every surface (#15208 review, F4). `0` stays legal
    because the door treats a falsey value as "unset"
    (`record_writer.py:1157-1158`, `connect_timeout or
    CONNECT_TIMEOUT_SECONDS`), so it selects the default bound rather than
    removing it.
    """
    return _non_negative(text, what="connect timeout in seconds",
                         because="libpq reads a negative connect timeout as "
                                 "'wait indefinitely', so it removes the bound "
                                 "this flag exists to set")


def _non_negative_ms(text: str) -> int:
    """`--statement-timeout` is a BOUND: negative is a usage error, `0` is not.

    ⛔ The same `type=int` on this flag passed a negative straight into
    `set_config('statement_timeout', …)`, which Postgres rejects \u2014 so the run
    reported "the record could not be read" (exit 1) for what is really a bad
    flag (`#15170` post-merge review, P3). `0` stays legal and MEANS something
    (`no scan bound`) \u2014 see the render, which prints it.
    """
    return _non_negative(text, what="statement timeout in milliseconds",
                         because="a negative timeout is not a bound, and passing "
                                 "it to `set_config` reports it as an unreadable "
                                 "record instead of a bad flag")


def _non_negative(text: str, *, what: str, because: str) -> int:
    """Parse `text` as an int \u2265 0, or raise argparse's usage error.

    One core for EVERY integer flag, so the CLI cannot grow a second, laxer
    integer parser. The `what`/`because` pair keeps each message naming the
    operand it came from, which a shared "must be \u2265 0" would not.

    \u26d4 THE ONE-CORE CLAIM WAS FALSE WHEN THIS DOCSTRING FIRST LANDED, and the
    correction is the point of the sentence above (#15208 review, F4):
    `--statement-timeout` was routed through here while `--connect-timeout` sat
    one line away as a bare `type=int`. A negative there is not even an error \u2014
    libpq's own reference (PostgreSQL 16, `libpq-connect.html`, ``connect_timeout``)
    says *"Zero, negative, or not specified means wait indefinitely"* \u2014 so
    `--connect-timeout -5` silently removed the connect bound with no surface
    saying so. The docstring claimed a property the module did not have; every
    integer flag now routes through this core, so the claim is true rather than
    narrowed.
    """
    try:
        value = int(text)
    except (TypeError, ValueError):
        raise argparse.ArgumentTypeError(
            f"{text!r} is not an integer") from None
    if value < 0:
        raise argparse.ArgumentTypeError(
            f"{value} is not an acceptable {what} \u2014 {because}")
    return value


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="record_tenant_count",
        description=(
            "Count the record's rows for ONE (org_id, graph_id), through the "
            "tenant boundary — and show, on the same connection, what an "
            "unscoped count would have reported instead."
        ),
    )
    p.add_argument("--org-id", required=True,
                   help="the tenant org_id. Required, never guessed: an "
                        "unscoped count is the #15170 trap this tool exists to "
                        "replace, so there is no 'all orgs' mode.")
    p.add_argument("--graph-id", required=True,
                   help="the tenant graph_id (`public.graphs.id`, `g_<hex>`)")
    p.add_argument("--graph-resident", type=_non_negative_int, default=None,
                   metavar="N",
                   help="how many identity rows the GRAPH's nodes would file for "
                        "this tenant — the SAME axis the record is counted on "
                        "(`node_identity`, whose `node_label` is CHECK-limited "
                        "to the six recorded labels: Point, Event, Subject, "
                        "Object, Source, Session). ⛔ A COUNT OF NODES IS NOT "
                        "THAT NUMBER, and the difference runs in the direction "
                        "that hides a shortfall: a six-label node count misses "
                        "the nodes the record DOES file under one of the six "
                        "without carrying the label (a bare `:Document` is "
                        "projected as a `Source` row, so the RECORD counts it "
                        "while a count over those six labels does not — the "
                        "node carries `Document`, not `Source`, until "
                        "`migrate_kinds.py`'s `relabel_legacy_documents` "
                        "relabels it), and every such "
                        "omission makes the count SMALLER, so `rows < resident` "
                        "falls silent. That is why the comparison is a FLOOR "
                        "and not a reconciliation. Supplying it turns the count "
                        "into a verdict (`RECORD-GAP` when the graph has rows "
                        "and the record has none); omitting it leaves an empty "
                        "record UNJUDGED rather than calling it healthy. ⛔ Two "
                        "counting rules are NOT to be mixed: `node_identity` is "
                        "keyed `(org_id, graph_id, node_label, node_key)` and "
                        "holds ONE row per (label, key) the PROJECTION filed, "
                        "under that write's SINGLE label — so `:Tag` contributes "
                        "NO row (there is no `tag` table in `NODE_TABLES`) while "
                        "a `:Document` DOES, under `Source`. Do not derive the "
                        "figure from `labels(n)[0]`: the engine does not "
                        "guarantee label order, and this repo removed a "
                        "position-keyed rule on exactly that ground "
                        "(`hosted_api.py:16405-16419`, #14593).")

    p.add_argument("--json", action="store_true",
                   help="one JSON object on stdout (for a scheduled runner). "
                        "`rows_nodes_scoped` is the `node_identity` ROW count — "
                        "the field comparable to `--graph-resident`, and not a "
                        "six-label node count, which is smaller (an ALL-labels "
                        "one can exceed the record instead)")
    p.add_argument("--connect-timeout", type=_non_negative_seconds,
                   default=None,
                   metavar="S",
                   help="seconds to wait for the record (default: the door's "
                        "own CONNECT_TIMEOUT_SECONDS). It is a BOUND: a "
                        "negative is a usage error, because libpq reads one "
                        "as `wait indefinitely` \u2014 which would silently remove "
                        "the bound. `0` selects the default bound, not none.")
    p.add_argument("--statement-timeout", type=_non_negative_ms, default=None,
                   metavar="MS",
                   help="bound each census statement, in milliseconds "
                        f"(default: {DEFAULT_STATEMENT_TIMEOUT_MS}). The "
                        "connect bound does not bound a scan, and this tool "
                        "runs twelve tables, each counted scoped AND unscoped — "
                        "twenty-four `count(*)` statements over the whole record. "
                        "`0` DISABLES the scan bound on purpose and is the only "
                        "spelling that does — it is printed on the run's own "
                        "output so an unbounded run cannot be mistaken for a "
                        "bounded one.")
    return p


def _tables() -> tuple[str, ...]:
    from tortoise.record_projection import THE_RECORD_TABLES

    return THE_RECORD_TABLES


def _data_tables() -> tuple[str, ...]:
    """The tables a `RECORD-PRESENT` verdict may REST on — the tenant's DATA.

    Deliberately NOT all of `THE_RECORD_TABLES`. That tuple also names the
    allocator's bookkeeping row (`record_cursor`), the journal's own record copy
    (`journal_event`) and the change feed built FROM it (`graph_event`), plus the
    narrative sidecar (`session_narrative`) — none of which is node data, and all
    of which can be non-empty over a record that holds no node at all. Deciding
    `PRESENT` on one of those is how `RECORD-GAP` becomes unreachable (#15176
    review P1).

    ⚠️ `journal_event` is excluded for a different reason from `graph_event`:
    it is not DERIVED, it is the journal itself as the record holds it and the
    thing `replay()` materialises nodes FROM. It is excluded here because the
    verdict asks whether the tenant's NODE data reached the record, and a
    journal-only record has not projected any — the fail-closed direction for a
    deletion guard.

    The node half is NOT re-spelled here: it is `record_projection.NODE_TABLES`
    — the one declaration of which table materialises which label — plus
    `node_identity` (the identity index an edge's `(label, key)` FK points into)
    and `relation` (the edges). Those two are in no `NODE_TABLES` entry and are
    squarely the tenant's data, so they are named explicitly rather than
    inferred.
    """
    from tortoise.record_projection import NODE_TABLES

    return ("node_identity", "relation", *NODE_TABLES)


def identity_labels() -> tuple[str, ...]:
    """The node labels that count toward the six-label `rows_nodes_scoped` floor.

    `public.node_identity` originally held only these six labels
    (`supabase/migrations/20261012000001_record_event_stream.sql:55` —
    `('Point','Event','Subject','Object','Source','Session')`), and since
    `#15781`/`#15783` (`20261212000010_record_skos_concept_foundation.sql`)
    also stores SKOS `'Concept'` rows (~170 Type Scheme concepts plus runtime
    concepts). `tables["node_identity"]` reports the full scoped table row
    count, whereas `rows_nodes_scoped` filters strictly to `identity_labels()`
    so SKOS `'Concept'` rows do not dilute the eviction floor warning.

    While a graph also holds labels that get NO identity row at all — `:Tag`
    has no `tag` table in `NODE_TABLES`, so "the record holds no `(Tag, key)`
    identity" (`tortoise/record_projection.py:5578-5581`, again at `:5755`) —
    `node_identity` for these six is one row per (label, key) the PROJECTION
    FILED, under that write's SINGLE label, and nothing here may call it "one
    row per node", because the graph-side figure is a FLOOR. The two directions
    that make a wrong operand dangerous:

    * a `:Point`-only operand (a shape the README's §6 note names as the wrong
      dimension, and one an operator reaches for first) grades only Point rows.
      Over a COMPLETE record the warning can never fire on it — six labels'
      worth of rows never fall below a Point-only count — which is the inert
      direction; over a short record it fires, but only when the missing rows
      happen to take the total below the Point count. Both readings are
      therefore weaker than they look.
    * an all-labels operand (what `--graph-resident`'s help said) includes
      labels that file no identity row at all and can exceed the record on a
      complete one.

    ⛔ AND THE SIX LABELS DO NOT PARTITION THE NODE SET EITHER, which is why the
    help prescribes no Cypher: a `:Document` is projected as a `Source` row and
    therefore HAS an identity row (`record_projection.py:1821-1826`), while a
    bare `:Document` node's `labels(n)[0]` is `'Document'` — so a
    first-label-keyed count silently excludes a node the record counts. Label
    ORDER is not guaranteed by the engine (the Cypher manual says so, and this
    repo removed a position-keyed rule for that reason,
    `hosted_api.py:16405-16419`, #14593). Nor does a per-label SUM reproduce it:
    it counts a multi-label node once per matching label, and multi-label nodes
    are REAL here rather than a lone raw-Cypher artifact
    (`cache_eviction.py:954-956` measures three — `(n:Point:Object)`,
    `(e:Object:Event)`, `(n:Document:Source)` — and `hosted_api.py:16394-16397`
    names four more, `(:Point:Source)`, `(:Object:Source)`, `(:Event:Source)`,
    `(:Subject:Source)`), while the identity insert is emitted ONCE per journal
    record under that record's single `node.label`
    (`record_projection.py:4174-4196`). So a node the record filed once can be
    counted twice or more by a label sum.
    So the resident operand is a FLOOR, derived by the projection's own rule at
    best — never an equality.

    Derived from `NODE_TABLES` rather than re-spelled for the same reason
    `_data_tables()` is: one declaration of which table materialises which
    label. A second hand-kept list here would be the drift this file exists to
    remove.
    """
    from tortoise.record_projection import NODE_TABLES

    return tuple(sorted(label for label, _key in NODE_TABLES.values()))


def _count(cur: Any, table: str, *, scoped: bool,
           org_id: str, graph_id: str) -> int:
    """`count(*)` for one table, filtered by the tenant when `scoped`.

    The filter is spelled HERE and not composed from caller input, and so is the
    GUARD: this function refuses an undeclared table itself, at the layer that
    does the interpolation. A guard one frame up (in `measure()`) is a promise
    about a DIFFERENT function — a future caller of `_count` would inherit the
    f-string under a comment saying it was impossible, which is the same
    wrong-layer guarantee this change fixed one level up (#15176 review P3).
    """
    if table not in _tables():
        raise ValueError(
            f"not a declared record table: {table!r} — the census may only "
            f"count `THE_RECORD_TABLES`, because each name is interpolated into "
            f"the SQL")
    if scoped:
        cur.execute(
            f"SELECT count(*) FROM public.{table}"
            f" WHERE org_id = %s AND graph_id = %s", (org_id, graph_id))
    else:
        cur.execute(f"SELECT count(*) FROM public.{table}")
    row = cur.fetchone()
    if row is None:
        raise RuntimeError(f"public.{table} returned no count row")
    return int(row[0] if not isinstance(row, dict) else next(iter(row.values())))


def _count_identity_nodes(cur, *, org_id: str, graph_id: str) -> int:
    """Count scoped ``public.node_identity`` rows strictly over ``identity_labels()``."""
    labels = list(identity_labels())
    cur.execute(
        "SELECT count(*) FROM public.node_identity"
        " WHERE org_id = %s AND graph_id = %s AND node_label = ANY(%s)",
        (org_id, graph_id, labels),
    )
    row = cur.fetchone()
    if row is None:
        raise RuntimeError("public.node_identity returned no filtered count row")
    return int(row[0] if not isinstance(row, dict) else next(iter(row.values())))


def measure(*, org_id: str, graph_id: str, connect_timeout: int | None = None,
            statement_timeout_ms: int | None = None,
            tables: Iterable[str] | None = None) -> dict[str, Any]:
    """Count `raw` (no GUC) and `scoped` (through the boundary) per table.

    One connection, one transaction, raw FIRST: the unscoped read has to happen
    before `scope_connection()` sets the GUC, or it is not the artifact.

    Raises `RecordWriter.NotArmed`-shaped states as its own dict (never a count)
    and lets a connect/posture/statement failure propagate — a count that cannot
    be taken is not a zero.

    Raises `ValueError` for a table name that is not in `THE_RECORD_TABLES`:
    every name is interpolated into the statement, so an undeclared one is
    refused rather than executed. That check runs BEFORE the DSN read and before
    any connection is opened.
    """
    from tortoise import record_projection, record_writer

    table_list = tuple(tables) if tables is not None else _tables()
    # ⛔ The identifier interpolated into the SQL below is checked HERE, not
    # assumed from the caller. `tables=` is a public parameter, so the old
    # docstring's "cannot be reached by anything a user typed" was true only of
    # the CLI that happens not to plumb it — the next call site reading a config
    # file would have got identifier injection under a comment promising it was
    # impossible (#15176 review P3). Refusing an undeclared table keeps the
    # interpolation closed by construction.
    unknown = [t for t in table_list if t not in _tables()]
    if unknown:
        raise ValueError(
            f"not a declared record table: {sorted(unknown)!r} — the census may "
            f"only count `THE_RECORD_TABLES`, because each name is interpolated "
            f"into the SQL")

    dsn = record_writer.record_dsn()  # raises RecordWriteError when malformed
    if not dsn:
        return {
            "verdict": VERDICT_NOT_ARMED,
            "armed": False,
            "org_id": org_id,
            "graph_id": graph_id,
            "tables": {},
            "note": (
                "TORTOISE_RECORD_DSN is unset, so there is no record to count. "
                "This is a NAMED state (record not armed) and not a zero-row "
                "record — reporting 0 here would be the same collapse the "
                "#15170 measurement made."
            ),
        }

    conn = record_writer._default_connect(dsn, connect_timeout=connect_timeout)
    try:
        # Bound the STATEMENTS, not just the connect. `_default_connect` bounds
        # connect/idle-in-transaction only, so without this the twelve census
        # scans (and their twelve unscoped twins) run unbounded over the whole
        # record — on the hosted app the unscoped `journal_event` count is an
        # all-tenants sequential scan. Every sibling record reader bounds its own
        # statement for exactly that reason (`record_backup.py:1079`,
        # `record_serve.py:1075`); this is the same `set_config`, which takes a
        # bind parameter where `SET` cannot (#15176 review P2).
        # ⛔ TRANSACTION-local (`true`), not session-local (`false`): the handle
        # is POOLED (`_PooledConnection`, #9558) and `close()` RETURNS it to the
        # pool, so a session-level SET is inherited by the next borrower — a
        # 30 s statement timeout silently imposed on whatever runs next, the
        # same leak class the pool's own `autocommit` normalisation exists for
        # (`record_writer.py:1675`). `tools/record_runner.py:434-439` is the
        # sibling idiom, and it is transaction-local for this reason. The
        # connection is not autocommit — psycopg2's default on a fresh handle,
        # and `_park_connection` normalises it OFF on release
        # (`record_writer.py:1714-1718`; the borrow path only rolls the parked
        # transaction back) — so `true` covers every statement of this
        # measurement. ⚠️ On an AUTOCOMMIT handle it bounds NOTHING — its own
        # implicit transaction ends with the statement, so the setting is
        # discarded with it: the twelve UNSCOPED counts below (the `raw = {...}`
        # comprehension, run before the scope is installed) would run unbounded,
        # and the scoped half
        # would then be refused by `scope_connection()`'s GUC read-back
        # (`record_projection._apply_tenant_scope`) rather than counted. That is
        # why the suite pins the handle's mode at EVERY statement, and not only
        # the SQL spelling or the flag at exit (#15196 review cycle 3).
        bound_ms = (DEFAULT_STATEMENT_TIMEOUT_MS if statement_timeout_ms is None
                    else statement_timeout_ms)
        if bound_ms:
            timeout_cur = conn.cursor()
            timeout_cur.execute(
                "SELECT set_config('statement_timeout', %s, true)",
                (str(int(bound_ms)),))
        cur = conn.cursor()
        # ── raw: no tenant GUC. This is the operator's ad-hoc psql, exactly.
        raw = {t: _count(cur, t, scoped=False,
                         org_id=org_id, graph_id=graph_id)
               for t in table_list}
        # ── scoped: the ONE declaration installs both halves — the GUC and the
        #    role-posture refusal (a bypassing DSN makes the two equal).
        record_projection.scope_connection(conn, org_id)
        scoped = {t: _count(cur, t, scoped=True,
                            org_id=org_id, graph_id=graph_id)
                  for t in table_list}
        rows_nodes_scoped = (
            _count_identity_nodes(cur, org_id=org_id, graph_id=graph_id)
            if "node_identity" in scoped
            else None
        )
        if hasattr(conn, "rollback"):
            conn.rollback()  # read-only; leave nothing open on a pooled handle
    finally:
        with contextlib.suppress(Exception):
            conn.close()

    total_scoped = sum(scoped.values())
    total_raw = sum(raw.values())
    # The DECISIVE reading, beside the census: rows in the data tables only. A
    # caller that passes its own `tables` may omit every data table, in which
    # case this is 0 — the fail-closed direction, never a borrowed count.
    data_tables = _data_tables()
    total_data = sum(scoped.get(t, 0) for t in data_tables)
    return {
        "verdict": None,  # decided by the caller, which knows the residency
        "armed": True,
        "org_id": org_id,
        "graph_id": graph_id,
        "tables": scoped,
        "tables_raw": raw,
        "rows_scoped": total_scoped,
        "rows_data_scoped": total_data,
        # `node_identity` holds one row per (label, key) for the six node labels
        # in `identity_labels()` PLUS `'Concept'` rows since #15781/#15783.
        # `tables["node_identity"]` keeps the full scoped table count, while
        # `rows_nodes_scoped` filters strictly to `identity_labels()` so SKOS
        # `'Concept'` rows never dilute the `--graph-resident` floor check.
        "rows_nodes_scoped": rows_nodes_scoped,
        #: The bound this run ACTUALLY installed. `0` means none, and it is
        #: carried here rather than left implicit in the argv so `--json` and the
        #: text render can both say an unbounded run happened (`#15170`
        #: post-merge review, P3: the elimination of the bound was silent in both).
        "statement_timeout_ms": int(bound_ms),
        "data_tables": [t for t in data_tables if t in scoped],
        "rows_raw": total_raw,
        "rls_hid_rows": total_raw == 0 and total_scoped > 0,
    }


def verdict_for(result: dict[str, Any], graph_resident: int | None) -> str:
    """The ONE place a count becomes a verdict (`#13082`'s shape, literally).

    An empty record is a DEFECT only when the graph holds rows for the same
    tenant; with no residency given the honest answer is UNJUDGED, because
    "0 rows" is a fact about two stores and a count is a fact about one.

    ⛔ `PRESENT` is decided on `rows_data_scoped`, NOT `rows_scoped`: the census
    includes `record_cursor`, whose row exists whenever the allocator is armed,
    so `rows_scoped > 0` is true over a record with every node table empty —
    and `GAP` would then be unreachable on precisely the deployment this tool
    was built to check (#15176 review P1). Read from the dict with `[]`, not
    `.get()`: a caller that built a result without the decisive reading must
    fail loudly rather than borrow the census and silently re-open the bug.
    """
    if result["verdict"]:
        return result["verdict"]
    if result["rows_data_scoped"] > 0:
        return VERDICT_PRESENT
    if graph_resident is None:
        return VERDICT_EMPTY_UNJUDGED
    return VERDICT_GAP if graph_resident > 0 else VERDICT_EMPTY_UNJUDGED


def _non_data_tables(result: dict[str, Any]) -> list[str]:
    """The counted tables that are NOT data, and that are non-empty here."""
    data = set(_data_tables())
    return [t for t, n in sorted(result["tables"].items())
            if n > 0 and t not in data]


def _render(result: dict[str, Any], graph_resident: int | None = None) -> str:
    """Render a `measure()` result — the residency is a PARAMETER, not a key.

    It used to be read out of `result["graph_resident"]`, a key only `main()`
    sets, so on the natural library path (`measure()` → `verdict_for()` →
    `_render()`) the count line carried NO `graph resident` figure at all: the
    reader who had just supplied a residency could not see what the record was
    being compared against (#15176 review P3).

    ⚠️ The caller must still stamp `result["verdict"]` via `verdict_for()` —
    `_render` prints the verdict word and does not derive it, so an unstamped
    result renders a first line starting `None —`. That is a caller contract, not
    something this parameter changes (#15196 review cycle 2).
    """
    if result["verdict"] == VERDICT_NOT_ARMED:
        return (f"{VERDICT_NOT_ARMED}: {result['note']}")
    data_scoped = result["rows_data_scoped"]
    resident = graph_resident
    #: One row per (label, key) the projection FILED, over the six recorded labels
    #: (`identity_labels()`) — NOT one row per node, so this is the only reading on
    #: this line dimensionally comparable to a `--graph-resident` operand stated on
    #: the same axis — never to a node count over all labels, and never to a single
    #: label's count.
    nodes = result.get("rows_nodes_scoped")
    # The resident count is on the ALWAYS-ON line, not only in the warning: an
    # eviction lane comparing the pair must not have to trigger a warning to see
    # what it is comparing NODES against (#15176 review round 3 nit). `data rows`
    # is labelled as the ROW SUM it is, so the two figures beside each other
    # cannot be read as one reconciled pair — a healthy record holds ~2 rows per
    # node plus one per edge, so 12,000 rows beside 10,000 nodes is not a
    # surplus (#15176 review P3).
    # ⚠️ The label is derived from what THIS run counted: `measure(tables=…)` is
    # public and may omit data tables, so "all data tables" printed over a subset
    # would be a completeness claim the run's own dict contradicts (#15196 review
    # cycle 2).
    counted = set(result.get("data_tables") or ())
    data_label = ("data rows, all data tables"
                  if counted == set(_data_tables())
                  else "data rows, data tables counted")
    counts = (f"  scoped rows: {result['rows_scoped']}  "
              f"({data_label}: {data_scoped}  "
              f"unscoped rows: {result['rows_raw']}")
    if nodes is not None:
        counts += f"  identity rows: {nodes}"
    if resident is not None:
        counts += f"  graph resident: {resident}"
    lines = [
        f"{result['verdict']} — org_id={result['org_id']} "
        f"graph_id={result['graph_id']}",
        counts + ")",
    ]
    if result["verdict"] != VERDICT_PRESENT and result["rows_scoped"] > data_scoped:
        # ⛔ Only where it is a REASON, never beside a PRESENT. Under a PRESENT
        # verdict this line said rows "do not satisfy RECORD-PRESENT" on a
        # healthy, actively-written tenant (one data row plus any journal row
        # was enough) — the verdict contradicting itself one line later, which is
        # the very class this PR fixed for the EMPTY-SCOPE parenthetical and then
        # reintroduced here (#15176 review P1).
        lines.append(
            f"  ⚠️ {result['rows_scoped'] - data_scoped} row(s) are in "
            f"bookkeeping/feed tables only ({', '.join(_non_data_tables(result))}"
            f") — a cursor or a feed row is not node DATA and cannot satisfy "
            f"RECORD-PRESENT, which is why this record reads {result['verdict']}.")
    if (resident is not None and nodes is not None
            and result["verdict"] == VERDICT_PRESENT and nodes < resident):
        # PRESENT is a FLOOR, and `node_identity` is the ONE reading on the
        # same axis as `--graph-resident`: one row per (label, key) the
        # projection FILED, under that write's single label. Comparing the SUM
        # of eight data tables against a node count (an earlier version) could
        # not fire until the record was below roughly half the graph — an inert
        # warning in the dangerous direction, on an eviction gate (#15176 review
        # P2). The operand is still a FLOOR, not an equality, and the message
        # says so: a six-label node count omits rows the record files (a bare
        # `:Document` lands under `Source`) and an all-labels one exceeds it.
        # ⛔ AND THE AXIS IS NAMED IN THE MESSAGE, not only in this comment: the
        # warning is read by whoever is about to arm an eviction, and the operand
        # it fires against is caller-supplied. A message that says "the graph's
        # resident nodes" over a six-label count invited a `:Point`-only operand
        # (which grades one label's rows and so falls silent over a real
        # shortfall) or an all-labels one (which fires on a complete record)
        # (#15170 post-merge review, P1).
        labels = identity_labels()
        lines.append(
            f"  ⚠️ identity rows ({nodes}) < resident identity rows on the six "
            f"recorded labels ({resident}) — PRESENT is a FLOOR, not a "
            f"reconciliation: this tenant's record may be missing nodes. ⛔ The "
            f"operand is ROWS on the record's axis; a six-label NODE count is "
            f"smaller and silences this line.")
        lines.append(
            f"  ⚠️ the comparison is over {', '.join(labels)} ONLY, and "
            f"`node_identity` is keyed `(org_id, graph_id, node_label, "
            f"node_key)` — so it holds one row per (label, key) the projection "
            f"FILED, not one row per graph node. A `:Tag` node has no identity "
            f"row at all (no `tag` table); a `:Document` DOES, under `Source`. "
            f"A resident figure taken from `labels(n)[0]` is not this operand — "
            f"the engine does not guarantee label order.")
    if result.get("rls_hid_rows"):
        lines.append(
            "  ⚠️ the unscoped count is 0 while the scoped count is not — this "
            "IS the #15170 artifact: the tenant GUC is the difference, and an "
            "ad-hoc `psql` on this DSN cannot see the rows.")
    if result.get("statement_timeout_ms") == 0:
        # ⛔ The bound is the tool's own safety claim (`:37-40`). It can be
        # disabled, and when it IS, the run says so: a figure produced by
        # twenty-four unbounded `count(*)` scans must not be indistinguishable
        # from one produced under the default bound (#15170 post-merge review,
        # P3 — `if bound_ms:` made `--statement-timeout 0` a SILENT bypass in
        # text and `--json` alike).
        lines.append(
            "  ⚠️ NO SCAN BOUND: `--statement-timeout 0` was passed, so THIS "
            "TOOL installed no statement timeout on the `count(*)` scans "
            "below. ⛔ That is a statement about what this run set, not about "
            "the session's effective timeout: `_default_connect` PRESERVES the "
            "operator's own startup options (`record_writer.py:1163-1170`), so "
            "a DSN carrying `options=-c statement_timeout=5000` still bounds "
            "them and was not read here. The connect bound does not bound a "
            "scan.")
    width = max((len(t) for t in result["tables"]), default=0)
    for table, scoped in sorted(result["tables"].items()):
        raw = result["tables_raw"].get(table, 0)
        lines.append(f"  {table:<{width}}  scoped={scoped:<8} raw={raw}")
    if result["verdict"] == VERDICT_EMPTY_UNJUDGED:
        # The parenthetical must match what was ACTUALLY supplied: `--graph-resident 0`
        # is a legal invocation, and echoing `graph resident: 0` on the line above
        # while claiming no residency was given made the output contradict itself
        # (#15176 review round 4).
        if resident is None:
            lines.append(
                "  (no --graph-resident given: an empty record is UNJUDGED, not "
                "healthy. Re-run with the graph's IDENTITY-ROW count on the six "
                "recorded labels — not a six-label node count, which understates "
                "(and not an all-labels one, which can overstate) — to get "
                "RECORD-GAP or a clean scope.)")
        else:
            lines.append(
                f"  (the identity-row figure supplied is {resident}, so it "
                f"says nothing is resident for the record to be missing — an "
                f"empty record beside that is a coherent pair, not a gap. "
                f"\u26a0 0 identity rows is NOT 0 nodes: a `:Tag` node files no "
                f"identity row of its own, so if you passed a node count, re-run "
                f"with the identity-row figure.)")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    org_id = (args.org_id or "").strip()
    graph_id = (args.graph_id or "").strip()
    if not org_id:
        print("record_tenant_count: --org-id must be non-empty — an empty org "
              "would fall back to an unscoped count, which is the trap",
              file=sys.stderr)
        return EXIT_USAGE
    if not graph_id:
        print("record_tenant_count: --graph-id must be non-empty — the record's "
              "tables are keyed (org_id, graph_id) and a half pair files "
              "nothing", file=sys.stderr)
        return EXIT_USAGE

    from tortoise.record_writer import RecordWriteError, record_dsn

    # A malformed/absent DSN is a USAGE fact about the invocation; everything
    # else `RecordWriteError` carries (no driver installed, a refused connect, a
    # statement that failed) is "the record could not be read" — exit 1. The two
    # were collapsed into EXIT_USAGE, so a host without the `postgres` extra
    # reported a usage error for a working invocation (#15176 review P3).
    try:
        record_dsn()
    except RecordWriteError as exc:
        print(f"record_tenant_count: {exc}", file=sys.stderr)
        return EXIT_USAGE

    try:
        result = measure(org_id=org_id, graph_id=graph_id,
                         connect_timeout=args.connect_timeout,
                         statement_timeout_ms=args.statement_timeout)
    except RecordWriteError as exc:
        print(f"record_tenant_count: the record could not be read ({exc})",
              file=sys.stderr)
        return EXIT_ERROR
    except Exception as exc:
        print(f"record_tenant_count: the record could not be read "
              f"({type(exc).__name__}: {exc})", file=sys.stderr)
        return EXIT_ERROR

    result["verdict"] = verdict_for(result, args.graph_resident)
    if args.graph_resident is not None:
        # `--json` carries the residency; the TEXT render takes it as a
        # parameter, so the two surfaces cannot disagree about what was given.
        result["graph_resident"] = args.graph_resident

    if args.json:
        print(json.dumps(result, sort_keys=True))
    else:
        print(_render(result, args.graph_resident))

    if result["verdict"] == VERDICT_NOT_ARMED:
        return EXIT_NOT_ARMED
    if result["verdict"] == VERDICT_GAP:
        return EXIT_GAP
    if result["verdict"] == VERDICT_EMPTY_UNJUDGED:
        return EXIT_UNJUDGED
    return EXIT_OK


if __name__ == "__main__":  # pragma: no cover - CLI entry
    raise SystemExit(main())
