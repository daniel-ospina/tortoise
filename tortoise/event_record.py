"""The change feed's RECORD HOME — `:GraphEvent` → `public.graph_event` (#13094).

WHAT THIS MODULE IS. Steps 1 and 2 of the store re-home that `#13094`'s own
remaining-scope comment (7065026251) records, in the order the constraints
force: **a dedicated record table mirroring the node's five properties**
(`supabase/migrations/20261201000001_record_graph_event.sql`), and **the writes
mirrored first** — `event_store.append_event` writes the record row when the
mirror is armed, while `read_after` keeps reading the GRAPH.

WHY THE GRAPH STAYS THE AUTHORITY AT THIS HEAD. A half-done flip's failure mode
is a SILENT SUBSCRIBER GAP — a cursor that moves by one past an event the new
home never received — which is strictly worse than the RAM the move buys. So
the order is not tidiness: the graph is the authority for as long as there is
any doubt, and it stops being the authority only in a later change whose
precondition is step 3's measurement (`compare()` below), taken on the real
tenant in the same process that would flip it. This module ships the home and
the mirror; it does NOT flip a reader, and `read_after` is untouched.

WHY NOT `public.journal_event` (the issue body's cheap hope). Three refutations,
two of them executed in `tests/test_13094_graphevent_home.py`:

1. a payload-only emit writes a `:GraphEvent` row and NO journal row at all
   (`sdk._emit_event` returns before the JSONL half when it carries no
   point/id/turns, and the turn hard-delete lane calls exactly that shape);
2. the two `seq`s are different COORDINATES, deliberately — `:GraphEvent.seq`
   is the change feed's own allocator, `journal_event.seq` is the replay
   journal's ordinal — and `20261116000001_record_cursor_allocator.sql`'s
   header forbids the conflation;
3. `journal_event` has no `event_id`, the store's identity and dedupe key.

WHY NOT A `NODE_TABLES` ENTRY / `cache_tier` (the prescribed mechanism).
`cache_projection.read_record_view` builds `SELECT * FROM public.<table>` for
every label it is asked for, and a record view is what `rebuild_from_record`
materialises INTO THE GRAPH — so registering `:GraphEvent` there would make a
rebuild RESURRECT the shape, while `#4664` establishes that a rebuild does not
replay these rows: it comes back EMPTY and carries only the watermark. The
record home is therefore a STORE, not a projection, and it is absent from
`NODE_TABLES` and from `node_identity`'s label CHECK by design.

──────────────────────────────────────────────────────────────────────────────
THE ARMING SURFACE, AND WHAT EACH ARM MEANS
──────────────────────────────────────────────────────────────────────────────
Two facts, both required, in the direction `record_writer.record_owns_position`
establishes for the ordinal cutover:

* :data:`MIRROR_ENV` — ``TORTOISE_RECORD_GRAPH_EVENT_MIRROR``, read through
  ``env_truthy.env_flag(..., False)`` at CALL time (never cached), so an
  operator rolls it without a redeploy and a typo reads OFF;
* a usable record DSN + tenant (``record_writer.record_dsn`` /
  ``record_tenant_effective``). An armed flag with no DSN is
  ``REFUSED(unarmed)`` — a NAMED refusal, never a silent skip — because "I was
  asked to mirror and could not" is a different fact from "nobody asked".

⛔ DEFAULT OFF IS NOT A PREFERENCE. Unarmed is byte-identical for every
deployment: zero statements, no socket, no fold (§2.0's "the cache stays fully
populated while the sequence lands"). An armed mirror costs THREE statements plus a commit per
append — the tenant-scope prologue (`set_config` + its read-back/role-posture
verify, `record_projection.scope_connection`) and then the INSERT, on a possibly
POOLED borrow. A real cost, paid only by a deployment that asked for it, which is
why the flag is per-box and explicit rather than implied by the DSN alone. ⛔ The
prologue is not removable: it is what makes the INSERT legal under RLS (measured —
without it the policy refuses the row), and hoisting it to a per-connection
decision is step 3's call, not this module's.

──────────────────────────────────────────────────────────────────────────────
A MIRROR FAILURE LOSES NOTHING *YET*, AND IS STILL NEVER SILENT
──────────────────────────────────────────────────────────────────────────────
The graph write happens FIRST and is the authority, so a refused mirror row
has NOT lost an event — today. What it has done is open a hole that a future
cutover must not cross, and a hole nobody can see is the same defect wearing a
different hat. So a refusal is (a) logged as a WARNING naming the stage and the
event type, never the payload, and (b) recorded in a process-level NAMED
deficit map (:func:`deficits`) — the shape ``event_store``'s `#9208` degraded
state uses — and (c) `compare()` reports it as ``short`` rather than ``covered``
the moment it is visible in the population. It is deliberately NOT the same map
as `event_store`'s: that one means "the FEED is dead and `poll_events` must
refuse", and a mirror hole is not that.
"""
from __future__ import annotations

import contextlib
import json
import logging
import math
import threading
from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from .env_truthy import env_flag, env_flag_from_value

logger = logging.getLogger(__name__)

__all__ = [
    "COVERED",
    "DUPLICATE",
    "GRAPH_EVENT_TABLE",
    "MIRRORED",
    "MIRRORED_COLUMNS",
    "MIRROR_ENV",
    "NOT_ARMED",
    "NO_VERDICT",
    "REFUSED",
    "SHORT",
    "MirrorOutcome",
    "clear_deficits",
    "compare",
    "deficits",
    "mirror_armed",
    "mirror_event",
    "record_refusal",
    "record_rows",
    "record_span",
]

#: The record table this module owns. Named once: the migration, the
#: `RECORD_MIGRATIONS`/`THE_RECORD_TABLES` registries and every reader here
#: resolve the same string, so a rename cannot half-land (the `record_allocator`
#: precedent, #12894).
GRAPH_EVENT_TABLE = "graph_event"

#: The five node properties this home mirrors, in the order the INSERT binds
#: them. `ts`/`type`/`event_id`/`payload` are the node's own property names
#: (`event_store.append_event`), so a reader can compare field-for-field without
#: a mapping table — the reason the issue asks for a MIRROR and not a redesign.
MIRRORED_COLUMNS: tuple[str, ...] = ("seq", "ts", "type", "event_id", "payload")

#: The per-box arming switch. Default OFF; read per call, never cached.
MIRROR_ENV = "TORTOISE_RECORD_GRAPH_EVENT_MIRROR"

#: The INSERT. `ON CONFLICT ... DO NOTHING` on the PRIMARY KEY
#: `(org_id, graph_id, event_id)` is the store's OWN idempotence contract
#: (`event_id` is a server-side ULID, so a repeat is a retry artifact, never
#: legitimate data — `event_store.append_event`'s dedupe comment), which is why
#: a duplicate is a NAMED outcome and not an error here.
INSERT_SQL = (
    f"INSERT INTO public.{GRAPH_EVENT_TABLE} "
    "(org_id, graph_id, seq, ts, type, event_id, payload) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s) "
    "ON CONFLICT (org_id, graph_id, event_id) DO NOTHING"
)


def _event_store_page_bound() -> int:
    """`event_store.MAX_PAGE` — the ONE bound the change feed declares."""
    from .event_store import MAX_PAGE as bound

    return bound

# The page bound is the FEED's, imported rather than re-typed (review round 4,
# P3-1). A second literal would make the record's reader and the graph's disagree
# about what a full page is, which is how a short page gets read as "drained"
# (`#8447`) — and nothing pinned the two numbers together, so the drift was latent
# rather than visible. `event_store` imports nothing from this module at module
# scope, so there is no cycle.
MAX_PAGE = _event_store_page_bound()

#: The DEFAULT page size, which is `event_store.read_after`'s own default and NOT
#: its maximum (review round 9, P3-2): a door that defaulted to 1000 while the door
#: it mirrors defaults to 100 would make an un-argumented call mean two different
#: pages, which is the same class as two different `MAX_PAGE`s. Pinned against
#: `read_after`'s signature rather than restated.
DEFAULT_PAGE = 100


class MirrorOutcome:
    """The result of one mirror attempt. A NAMED value, never a bare bool.

    ``status`` is one of :data:`NOT_ARMED` / :data:`MIRRORED` / ``DUPLICATE`` /
    :data:`REFUSED`. The distinction between the first and the last is the one a
    caller can act on: ``NOT_ARMED`` is a deployment that never asked to mirror
    (zero cost, zero statements), while ``REFUSED`` is an armed mirror that did
    not write — the state a coverage census will show as a hole.
    """

    __slots__ = ("detail", "refusal", "status")

    def __init__(self, status: str, refusal: str | None = None,
                 detail: str | None = None) -> None:
        self.status = status
        self.refusal = refusal
        self.detail = detail

    @property
    def mirrored(self) -> bool:
        return self.status == MIRRORED

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        extra = f", refusal={self.refusal!r}" if self.refusal else ""
        return f"MirrorOutcome({self.status}{extra})"


NOT_ARMED = "not_armed"
MIRRORED = "mirrored"
DUPLICATE = "duplicate"
REFUSED = "refused"


# ── The named deficit map ───────────────────────────────────────────────────
# Process memory, keyed by (graph, stage): the same shape `event_store`'s
# `#9208` state uses and the same stated limit — a PEER PROCESS cannot see it,
# so it is a diagnosis for the process that emitted, and `compare()` (which reads
# the two populations, not this map) is the authority on whether a tenant's
# record is complete.
_DEFICIT_LOCK = threading.Lock()
_DEFICITS: dict[tuple[str, str], dict[str, Any]] = {}


def _record_deficit(graph: str, stage: str, event_type: str,
                    event_id: str | None, reason: str) -> dict[str, Any]:
    key = (graph, stage)
    with _DEFICIT_LOCK:
        state = _DEFICITS.get(key)
        if state is None:
            state = {"graph": graph, "stage": stage, "reason": reason,
                     "lost": 0, "types": {}, "first_event_id": event_id,
                     "last_event_id": event_id}
            _DEFICITS[key] = state
        state["lost"] += 1
        state["types"][event_type] = state["types"].get(event_type, 0) + 1
        state["last_event_id"] = event_id
        return dict(state)


def deficits() -> list[dict[str, Any]]:
    """Every mirror refusal this PROCESS has recorded, one dict per (graph, stage).

    ⚠️ Process-scoped by construction: a peer process cannot see these, and
    nothing clears them but :func:`clear_deficits` (a later SUCCESS must not
    clear a hole — the rows in the gap never reached the record, so a census
    parked below them would read the record as complete when it is not; the same
    reasoning `event_store.record_degraded` states for the feed itself).
    """
    with _DEFICIT_LOCK:
        return [dict(state, types=dict(state["types"]))
                for state in _DEFICITS.values()]


def clear_deficits(graph: str | None = None) -> None:
    """Acknowledge the recorded mirror deficits — an explicit act, never a side
    effect of a later success. ``graph=None`` clears every graph's."""
    with _DEFICIT_LOCK:
        if graph is None:
            _DEFICITS.clear()
            return
        for key in [k for k in _DEFICITS if k[0] == graph]:
            del _DEFICITS[key]


# ── Arming ──────────────────────────────────────────────────────────────────
def mirror_armed(*, env: Mapping[str, str] | None = None) -> bool:
    """Is this box asked to mirror the change feed into the record?

    ONLY the flag. The DSN and the tenant are resolved at the call site because
    each has its own refusal (``unarmed`` / ``no_tenant``) that an operator must
    be able to tell apart — collapsing "nobody asked" into "asked and could not"
    is how a misconfiguration reads as a policy.

    ``env`` is the injection seam for tests and it goes through
    ``env_flag_from_value`` — the ONE resolution order — so an injected value
    cannot resolve differently from a real one (#8487).
    """
    if env is None:
        return env_flag(MIRROR_ENV, False)
    return env_flag_from_value(env.get(MIRROR_ENV), False)


def _tenant(tenant: tuple[str, str] | None) -> tuple[str, str] | None:
    from .record_writer import is_usable_tenant, record_tenant_effective

    resolved = record_tenant_effective(tenant)
    return resolved if is_usable_tenant(resolved) else None


def mirror_event(seq: int, type_: str, event_id: str, payload: Any,
                 *, ts: str, tenant: tuple[str, str] | None = None,
                 graph: str = "", env: Mapping[str, str] | None = None,
                 connect: Any = None) -> MirrorOutcome:
    """Mirror ONE `:GraphEvent` append into `public.graph_event`.

    Never raises FROM THE MIRROR: ``_emit_event`` is best-effort by contract and
    the GRAPH holds the row already, so a refusal here loses nothing today. It is
    recorded as a NAMED deficit (see the module docstring) rather than swallowed.

    ⛔ THE ARMING AND TENANT RESOLUTION RUN BEFORE THE `try`, so a failure there
    propagates — and it is still never silent: the caller
    (`event_store._mirror_append`) wraps the whole call and records it through
    :func:`record_refusal`, which is the deficit map's public spelling. The two
    halves are one contract, not two: `mirror_armed()` reads the flag through
    `env_flag` (total) and `_tenant()` resolves through `record_writer` (which can
    raise on an unreadable ambient scope), and claiming "never raises" for the
    pre-`try` half would be a comment the code does not keep (#13094 review, P3).

    ``graph`` is the graph's NAME, used only to key the deficit map and the log
    line — the tenancy columns come from ``tenant`` (or the ambient scope / the
    single-tenant env pair), never from this string.

    ``connect`` is the seam for tests: a callable ``(dsn) -> connection``.
    """
    if not mirror_armed(env=env):
        return MirrorOutcome(NOT_ARMED)
    resolved = _tenant(tenant)
    if resolved is None:
        return _refused(graph, "no_tenant", type_, event_id,
                        "the mirror is armed but no (org_id, graph_id) tenant is "
                        "resolvable — the ambient scope is empty and the "
                        "single-tenant pair is not declared")
    org_id, graph_id = resolved
    from .record_writer import _default_connect, record_dsn

    try:
        dsn = record_dsn()
    except Exception as exc:
        return _refused(graph, "malformed_dsn", type_, event_id, str(exc))
    if not dsn:
        return _refused(graph, "unarmed", type_, event_id,
                        f"{MIRROR_ENV} is set but TORTOISE_RECORD_DSN is not — "
                        "the mirror needs the record's own DSN")
    opener = connect or _default_connect
    conn = None
    # ⛔ A CONNECT FAILURE IS NOT AN INSERT FAILURE (review round 9, P3-4). The two
    # were recorded under the same stage, so a report could not tell "the record is
    # unreachable" from "the statement was refused" — different operators, different
    # fixes, and the deficit map is the only place either is visible.
    try:
        conn = opener(dsn)
    except Exception as exc:
        return _refused(graph, "connect", type_, event_id,
                        f"{type(exc).__name__}: {exc}")
    try:
        # ⛔ THE TENANT GUC IS NOT DECORATION — the RLS policy on this table reads
        # it, and a missing GUC is a WRITE REFUSAL (`WITH CHECK` treats NULL as a
        # violation), not a silently-empty read. Measured on a real Postgres: the
        # insert without this prologue raised `InsufficientPrivilege: new row
        # violates row-level security policy for table "graph_event"`. The same
        # `scope_connection` the WRITE door and the READ door use, so the tenant
        # the row is filed under and the tenant the policy checks are ONE value.
        from .record_projection import scope_connection

        scope_connection(conn, org_id)
    except Exception as exc:
        # ⛔ A SCOPE REFUSAL IS NOT AN INSERT REFUSAL (round-4 review, P3). The
        # prologue sat inside the insert's `try`, so a connection that BYPASSES RLS
        # — the shape `scope_connection` exists to refuse, and it is refused BEFORE
        # any statement runs — was recorded under stage `insert`. A report grouped by
        # stage then said "the INSERT was refused" about an INSERT that was never
        # attempted, which is the same operator/harm confusion round 9 fixed one arm
        # over for `connect`. The stage names the thing that failed.
        if conn is not None:
            with contextlib.suppress(Exception):
                conn.rollback()
            with contextlib.suppress(Exception):
                conn.close()
        return _refused(graph, "scope", type_, event_id,
                        f"{type(exc).__name__}: {exc}")
    try:
        with conn.cursor() as cur:
            cur.execute(INSERT_SQL, (
                org_id, graph_id, int(seq), ts, type_, event_id,
                json.dumps(payload, ensure_ascii=False),
            ))
            inserted = cur.rowcount
        conn.commit()
    except Exception as exc:
        if conn is not None:
            with contextlib.suppress(Exception):
                conn.rollback()
        return _refused(graph, "insert", type_, event_id,
                        f"{type(exc).__name__}: {exc}")
    finally:
        if conn is not None:
            with contextlib.suppress(Exception):
                conn.close()
    if inserted:
        return MirrorOutcome(MIRRORED)
    # The row is already there with this event_id: the store's own duplicate
    # contract (`event_id` is a server-side ULID, so this is a retry artifact).
    return MirrorOutcome(DUPLICATE)


def record_refusal(graph: str, stage: str, type_: str, event_id: str,
                   detail: str) -> MirrorOutcome:
    """Record a mirror refusal as a NAMED deficit. The public spelling.

    `event_store._mirror_append`'s OUTER handler catches failures that arrive
    BEFORE `mirror_event`'s own try — the lazy import of this module,
    `mirror_armed()`, and `_tenant()`'s `record_writer` import — and those used to
    be logged and recorded NOWHERE (review round 4, P3-3), which is the half of
    "never silent" that module docstring promises. A hole nobody can see is the
    same defect wearing a different hat, whatever its stage.
    """
    return _refused(graph, stage, type_, event_id, detail)


def _refused(graph: str, stage: str, type_: str, event_id: str,
             detail: str) -> MirrorOutcome:
    state = _record_deficit(graph, stage, type_, event_id, detail)
    logger.warning(
        "event_record: the change feed's record mirror REFUSED one row "
        "(stage=%s, type=%s, event_id=%r) — %s; the graph holds it (it is the "
        "authority), so nothing is lost yet, and the coverage census will report "
        "this tenant as short until it is backfilled (%s refused in this graph "
        "so far, #13094)",
        stage, type_, event_id, detail, state["lost"])
    return MirrorOutcome(REFUSED, refusal=stage, detail=detail)


# ── The record READ door ────────────────────────────────────────────────────
#: The savepoint the READ door takes around its tenant scope (#13094 review, P1).
#: ⛔ THE TRANSACTION BOUNDARY BELONGS TO THE CALLER. This door used to END it —
#: a bare `conn.rollback()` labelled "release the transaction the GUC lives in" —
#: which silently DISCARDS whatever the caller had written in that same
#: transaction, from a read helper nothing looks at for transaction control. The
#: record already pays for the correct shape twice, and both citations are in
#: this repo: `record_projection._EXPORT_READ_SAVEPOINT` (#14002 review cycle 4)
#: keeps a failed presence read from aborting the caller's transaction, and
#: `record_writer._default_connect`'s own contract says the same in one line
#: ("`autocommit` is deliberately NOT touched: the transaction boundary belongs
#: to the caller"). `postgres_bytes` MEASURED the cost of getting this wrong
#: (#12781: without the savepoint the caller's `commit()` silently became a
#: ROLLBACK and the write was gone).
#:
#: `ROLLBACK TO SAVEPOINT` is also what makes the tenant GUC safe to leave
#: un-leaked: `set_config(..., true)` is TRANSACTION-local, so a read that did
#: not undo it would leave the caller's REMAINING statements on that transaction
#: scoped to THIS read's tenant — a cross-tenant read is what that scoping bug
#: buys. Rolling back to the read's own savepoint restores the caller's pre-read
#: scope and leaves the transaction USABLE, which is exactly what a bare
#: `ROLLBACK` cannot do.
_READ_SAVEPOINT = "tortoise_graph_event_read"


def _close_read_savepoint(conn: Any) -> None:
    """Undo the read (GUC included) and drop its savepoint. Caller's txn stays OPEN."""
    with conn.cursor() as cur:
        cur.execute(f"ROLLBACK TO SAVEPOINT {_READ_SAVEPOINT}")
        cur.execute(f"RELEASE SAVEPOINT {_READ_SAVEPOINT}")


def _dirty_transaction_warning(why: str) -> None:
    """Say it at WARNING when the SAVEPOINT cleanup itself failed.

    ⛔ THE RECOVERY IS THE SAFETY PROPERTY, SO ITS OWN FAILURE MUST NOT LOOK LIKE
    THE HARMLESS ONE — the split `postgres_bytes._meter_statement` and
    `record_projection._export_statement` both make, for the same measured reason
    (`#12781`). A caller whose transaction is left ABORTED (`25P02`) sees its next
    statement fail and any `commit()` become a ROLLBACK; a DEBUG line would hide
    exactly that.
    """
    logger.warning(
        "event_record: could not ROLLBACK TO / RELEASE the record read's "
        "savepoint (%s) — the caller's transaction may now be ABORTED (25P02), "
        "so its next statement fails and any `commit()` becomes a ROLLBACK. "
        "This is NOT the harmless 'the read returned nothing' path (#13094 "
        "review, P1).",
        why, exc_info=True)


@contextlib.contextmanager
def _scoped_read(conn: Any, org_id: str):
    """Apply the tenant scope inside a SAVEPOINT the CALLER's transaction survives.

    Both arms warn when the CLEANUP fails, and the success arm is not the benign
    one either: a cleanup that cannot be issued after a read that SUCCEEDED leaves
    the caller's transaction dirty while the rows it just read are thrown away with
    the raise, so the same WARNING names it before the error escapes. The ORIGINAL
    read failure is what propagates on the failure arm: the caller acts on the
    read, and a read that failed has no rows to keep.

    ⚠️ WHAT "LEAVES THE TRANSACTION OPEN" MEANS FOR A BORROWED HANDLE (round-2
    review, P3): `SAVEPOINT` opens a transaction block, and this door never ends
    one, so a connection that arrived IDLE leaves INTRANS — the state
    `record_serve.open_record` already parks its handle in on purpose
    (`record_writer._park_connection`), bounded by
    `IDLE_IN_TRANSACTION_TIMEOUT_SECONDS` and reset on the next borrow. It is the
    stated contract ("the transaction boundary belongs to the caller"), not a leak,
    and a pooled borrower still owes the end-of-use rollback it owed before.

    ⚠️ RESIDUAL, DISCLOSED RATHER THAN REPAIRED (the shape `record_projection._journal_is_export` states for its own savepoint): an AUTOCOMMIT connection is
    refused below rather than silently read unscoped —
    `SAVEPOINT` outside a transaction block is `25P01`, and on autocommit the
    transaction-local `set_config` is discarded the moment its statement ends, so
    the policy would read an empty GUC and deny every row. The production door
    (`record_serve.open_record`) is never autocommit, and `record_writer`
    normalises a borrowed handle back to False; an INJECTED `conn=` is the only
    way here, and it gets a named refusal instead of a driver error.
    """
    from .record_projection import scope_connection

    if getattr(conn, "autocommit", False):
        raise RuntimeError(
            "the record READ door needs a connection INSIDE a transaction: the "
            "tenant GUC is transaction-local (`set_config(..., true)`), so on an "
            "AUTOCOMMIT connection the policy reads an empty GUC and denies "
            "every row, and a SAVEPOINT cannot be issued outside a transaction "
            "block (25P01). Pass a non-autocommit connection — the production "
            "door, `record_serve.open_record`, is one (#13094 review, P3).")
    with conn.cursor() as cur:
        cur.execute(f"SAVEPOINT {_READ_SAVEPOINT}")
    try:
        scope_connection(conn, org_id)
        yield
    except BaseException:
        try:
            _close_read_savepoint(conn)
        except Exception:
            _dirty_transaction_warning("after a failed read")
        raise
    else:
        try:
            _close_read_savepoint(conn)
        except Exception:
            _dirty_transaction_warning("after a successful read")
            raise


def record_rows(conn: Any, *, org_id: str, graph_id: str, after_seq: int = -1,
                types: Sequence[str] | None = None, limit: int = DEFAULT_PAGE,
                columns: Iterable[str] = MIRRORED_COLUMNS) -> list[dict[str, Any]]:
    """Read one page of the record's feed, ordered by `seq`, mirroring
    `event_store.read_after`'s shape field for field.

    ⛔ "FIELD FOR FIELD" INCLUDES THE TYPE OF `ts`, and this door has to do it
    deliberately (review finding: the claim was false when it was first made). The
    graph stores `ts` as an ISO-8601 STRING (`event_store._iso_now`) and
    `read_after` hands that string back verbatim; the record stores the same
    INSTANT in a `timestamptz` column on purpose (the migration header argues it:
    retention and the purge readers compare instants), and a DB-API cursor
    deserializes that column to `datetime`. Handing the raw value back would make
    the two doors disagree about a field's type while `compare()` — which pairs
    `event_id`/`seq`/type and never `ts` — certified `covered`, i.e. exactly the
    "field mismatch read as a mapping error" this door exists to prevent, one
    field over. So the read SERIALIZES it to the feed's own wire shape
    (:func:`_feed_iso`), and the cutover lane can swap doors without its `ts`
    consumers (string slicing, `json.dumps`) breaking.

    ⚠️ The INSTANT is what both stores agree on, not the caller's spelling of it.
    `mirror_event` writes whatever ISO-8601 `ts` it is given; Postgres normalizes
    it to UTC on the way in, so a caller-supplied `+02:00` comes back as the same
    instant spelled `+00:00`. Byte-identical round-trip is only guaranteed for the
    production writer (`_iso_now`, which is UTC), which is the population the
    census measures.

    ⛔ NOT ON THE SERVING PATH YET. `read_after` reads the graph; this reader
    exists so the cutover (steps 3–5) has a door that is already pinned against
    the same contract, and so `compare()` can measure the two populations.

    An out-of-domain `limit` is REFUSED for the same reason `read_after` refuses
    one: a silently clamped page is indistinguishable from a complete one (#8447) —
    and the DOMAIN is `read_after`'s too, not a narrower one (review round 4,
    P3-2). This door's first cut demanded `isinstance(limit, int)`, so `10.0` and
    `np.int64(10)` were accepted by the graph door and refused here, which is a
    trap for the step-3 cutover lane paging BOTH doors with one value. `read_after`'s
    rule is adopted verbatim: `int(raw)` must round-trip (so `2.9` and `"5000"` are
    refused, because reporting a page nobody asked for describes a call that never
    happened) and `bool` is refused explicitly (`int(True) == True`, so the value
    test alone would let `True` through as a 1-row page).

    ``columns`` must be a subset of :data:`MIRRORED_COLUMNS`: those names are joined
    into the ``SELECT`` (an identifier cannot be a bind parameter), so anything else
    is REFUSED rather than interpolated.
    """
    raw = limit
    try:
        limit = int(raw)
    except (TypeError, ValueError, OverflowError):
        raise ValueError(f"limit must be a whole number, got {raw!r}") from None
    if isinstance(raw, bool) or limit != raw:
        raise ValueError(f"limit must be a whole number, got {raw!r}")
    if not 1 <= limit <= MAX_PAGE:
        raise ValueError(
            f"limit must be between 1 and {MAX_PAGE}, got {limit}. An out-of-domain "
            "page size is REFUSED rather than clamped: a silently clamped page is "
            "indistinguishable from a complete one (#8447).")

    cols = list(columns)
    # ⛔ A COLUMN NAME IS NOT A BIND PARAMETER (review round 14, P3-4). Every other
    # caller-influenced value on this statement (`after_seq`, `types`, `limit`) is a
    # bind; an identifier cannot be, because Postgres binds VALUES and not names — so
    # a caller-supplied name is INTERPOLATED by construction. `columns` is kept (a
    # reader may want a subset) and checked against the module's own allowlist, so a
    # name outside the mirror contract is a REFUSAL and never reaches a statement.
    # Nobody passes this today; step 3/4's reader-derived column list is the first
    # caller that would.
    unknown = [c for c in cols if c not in MIRRORED_COLUMNS]
    if unknown:
        raise ValueError(
            f"columns must be a subset of {MIRRORED_COLUMNS}, got {unknown!r}. A "
            "column name cannot be a bind parameter, so an unvalidated one is "
            "INTERPOLATED into the SELECT — the allowlist is what keeps a "
            "caller-supplied identifier out of the statement.")
    # ⛔ EMPTY IS NOT "DEFAULT" (round-32 review, P3). An empty subset passes the
    # allowlist vacuously and renders `SELECT  FROM public.graph_event …` — a 42601 from
    # the driver, while every other bad input on this door is a ValueError naming the
    # rule. It is the same class as the unvalidated name above: the caller gets a
    # diagnosis here or a driver error there.
    if not cols:
        raise ValueError(
            f"columns must name at least one of {MIRRORED_COLUMNS} — an EMPTY subset "
            "would render `SELECT  FROM …`, which is a driver error and not a refusal")
    select = ", ".join(cols)
    params: list[Any] = [org_id, graph_id, int(after_seq)]
    where = "org_id = %s AND graph_id = %s AND seq > %s"
    if types:
        where += " AND type = ANY(%s)"
        params.append(list(types))
    params.append(limit)
    with _scoped_read(conn, org_id), conn.cursor() as cur:   # the R6 tenant GUC
        cur.execute(
            f"SELECT {select} FROM public.{GRAPH_EVENT_TABLE} "
            f"WHERE {where} ORDER BY seq ASC, event_id ASC LIMIT %s",
            tuple(params),
        )
        out = []
        for row in cur.fetchall():
            record = dict(zip(cols, row, strict=False))
            if record.get("ts") is not None:
                record["ts"] = _feed_iso(record["ts"])
            out.append(record)
    return out


def _feed_iso(value: Any) -> Any:
    """`ts` in the FEED's wire shape — the ISO-8601 string `read_after` returns.

    The record's column is `timestamptz` (deliberately: the migration header's
    retention rationale), so a cursor hands back a `datetime`; the graph's node
    property is a string, and `read_after` returns `properties(e)` untouched. Two
    doors that describe the same feed must not disagree about a field's TYPE, so
    the read normalizes to the graph's spelling — UTC-offset ISO-8601, the form
    `event_store._iso_now` writes.

    A naive `datetime` is read as UTC rather than refused: `timestamptz` cannot
    produce one, and guessing it were local would silently shift an instant by the
    host's offset — the class of bug the fractional-`seq` refusal in :func:`_seq`
    already pays for one field over. Anything that is not a `datetime` (a
    pre-serialized string, `None`) is passed through unchanged.
    """
    if not isinstance(value, datetime):
        return value
    aware = value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    return aware.astimezone(UTC).isoformat()


def record_span(conn: Any, *, org_id: str, graph_id: str,
                types: Sequence[str] | None = None) -> dict[str, Any]:
    """`{"count": n, "max_seq": s, "min_seq": s, "by_type": {...}}` for a tenant.

    The AGGREGATE half of the census — the shape the graph readers need too
    (`reestablish_watermark`'s `max/min` on `:GraphEvent`, `webhook_delivery._events_head`'s
    `max`, `purge_overflow`'s count). ⛔ NOT `capture_watermark`, which reads
    `:GraphEventMeta` and only a `max` (round-5 review, P3) — the two watermarks are
    different labels and only one of them is this feed.

    ⛔ TWO STATEMENTS, AND THEREFORE TWO SNAPSHOTS (round-33 review, P3). The earlier
    docstring said "one statement and not three", and that was FALSE of this body: the
    totals and the per-type breakdown are separate `execute` calls, and the read path
    never raises its isolation (`scope_connection` sets only the tenant GUC), so under
    READ COMMITTED each statement takes its own snapshot. An armed mirror appending
    between them can therefore make `count` disagree with `sum(by_type.values())` by the
    rows appended in between — a census reading of two populations presented as one.
    The residual is STATED rather than closed: closing it means either one statement or
    an explicit snapshot, and either is a behaviour change this stage does not need
    (nothing consumes the pair yet — see the "not on the serving path" note in
    `record_rows`). A step-3 consumer that needs the two halves to agree must read them
    in one statement or set the isolation itself, and the docstring says so instead of
    claiming the problem away.
    """
    params: list[Any] = [org_id, graph_id]
    where = "org_id = %s AND graph_id = %s"
    if types:
        where += " AND type = ANY(%s)"
        params.append(list(types))
    with _scoped_read(conn, org_id), conn.cursor() as cur:
        cur.execute(
            f"SELECT count(*), max(seq), min(seq) FROM public.{GRAPH_EVENT_TABLE} "
            f"WHERE {where}",
            tuple(params),
        )
        count, max_seq, min_seq = cur.fetchone()
        cur.execute(
            f"SELECT type, count(*) FROM public.{GRAPH_EVENT_TABLE} "
            f"WHERE {where} GROUP BY type",
            tuple(params),
        )
        by_type = {row[0]: row[1] for row in cur.fetchall()}
    return {"count": int(count), "max_seq": max_seq, "min_seq": min_seq,
            "by_type": by_type}


# ── The census that gates a cutover ─────────────────────────────────────────
COVERED = "covered"
SHORT = "short"
NO_VERDICT = "no_verdict"


#: The `record_only_reading` payload, as a TEMPLATE and NOT an f-string (round-32
#: review, P1). A conditional rendering is invisible to any pin on one population:
#: the reviewer emitted round-30's harmful `record_span` instruction under
#: `if len(extra) > 3` and under `if graph_min > 1` and the whole suite read green,
#: because every leg held one or three extras above `graph_max`. One template, two
#: placeholders, so a branch cannot exist without changing this constant — which is
#: what the test hashes.
RECORD_ONLY_READING = (
    "every graph row is present at its own `seq`; the {count} "
    "extra row(s) exist ONLY in the record. Two readings, and they "
    "call for OPPOSITE actions: (1) the graph's RETENTION purged them "
    "and the record is the longer-lived copy — nothing is missing and "
    "a backfill would be the wrong response; (2) the read was OVER-"
    "BROAD (a dropped tenant filter, a bypassing role), so it pulled in "
    "another tenant's or another graph's rows. ⛔ The discriminator is "
    "`seq`, and it is only as sharp as the purge. `purge_overflow` "
    "deletes the OLDEST (`ORDER BY seq ASC`), so an absence ABOVE this "
    "verdict's `graph_min_seq` ({graph_min}) is not something THAT path "
    "produces — check your absences against that number first, and note "
    "that on a PAGE it is the page's minimum rather than the feed's, so "
    "read the whole feed (pass `graph_total`) before concluding "
    "anything. ⛔ Compare against it — never against `record_span`'s "
    "`min_seq`, which is the RECORD's: every extra row is IN the record, "
    "so that comparison is false in exactly the purge case it would be "
    "asked about (round-2 review, P2). `purge_expired` deletes on `ts`, "
    "and a caller-supplied `ts` need not agree with `seq` order, so THAT "
    "path CAN leave an absence above `graph_min_seq`: for it the `seq` "
    "test is the weaker signal, never the tie-breaker."
)


def compare(graph_rows: Sequence[Mapping[str, Any]],
            record_rows_: Sequence[Mapping[str, Any]],
            *, graph_total: int | None = None) -> dict[str, Any]:
    """Does the RECORD cover the GRAPH's feed? The cutover's precondition.

    Pure, so it is testable without either store and cannot be fooled by a
    connection it opened itself. Both populations are the SAME shape —
    `event_store.read_after`'s dicts and :func:`record_rows`' dicts, `ts`
    included (that door serializes its `timestamptz` back to the feed's ISO-8601
    string, :func:`_feed_iso`) — so a mismatch is a field mismatch, not a mapping
    error. ⚠️ `ts` is still NOT one of the fields compared below: the census is
    about COVERAGE (which rows, at which coordinates), and a retention-derived
    divergence in a timestamp is a different question with its own report.

    THE THREE VERDICTS, and why each one is drawn where it is:

    * ``no_verdict`` — EITHER population is empty, or the caller's own total
      disagrees with the page it handed over. An empty RECORD beside a non-empty
      graph is NOT "the record is short": it is the mis-typed tenant, the
      never-armed scope, or a walk that could not prove it reached the end, and
      reporting it as a shortfall sends an operator to backfill a record that was
      never asked for. An empty GRAPH is the purged/mistyped-graph case.
      ``graph_total`` is the caller's independently-measured count (the graph's
      own aggregate, read BEFORE the walk): when it disagrees with
      ``len(graph_rows)`` the walk did not see the whole feed and no verdict
      about coverage is available.
    * ``short`` — the two populations DISAGREE: a smaller record count, a missing
      type, an `event_id` the graph holds and the record does not, an `event_id`
      the RECORD holds and the graph does not, or an `event_id` that sits at a
      DIFFERENT `seq` in the two populations — a re-paired coordinate. ⛔
      "Disagree" is not "behind": the record is append-only while the graph purges,
      so a retention-purged tenant legitimately holds MORE rows than the graph, and
      the verdict still says ``short`` because these are two different populations
      and this census does not get to guess why (round-2 review, P3 — the earlier
      wording said "measurably behind" and under-described its own verdict).
      BOTH counts are always named, and each of these is counted in the verdict
      (``missing_event_ids``, ``extra_event_ids``, ``reordered_event_ids``), so the
      report is actionable without a second query. When the ONLY difference is
      record-side rows, the verdict ALSO carries ``record_only_reading``: the two
      readings that shape admits (a retention purge, or an over-broad read), the
      ``graph_min_seq`` that separates what a `seq`-ordered purge can leave from
      what it cannot, and the `ts`-based purge that can leave any hole at all.
    * ``covered`` — counts agree, per-type counts agree, the `event_id` sets are
      equal, every `event_id` sits at the same `seq` in both populations, and
      `max_seq` agrees. ⚠️ `covered` is about the POPULATION the
      caller handed over; it is not a statement that future writers will not
      diverge. The mirror's own arming and the deficit map are what speak to
      that, and this function cannot see either.
    """
    verdict: dict[str, Any] = {
        "verdict": NO_VERDICT,
        "graph_rows": len(graph_rows),
        "record_rows": len(record_rows_),
        "graph_total": graph_total,
        "graph_max_seq": None,
        "graph_min_seq": None,
        "record_max_seq": None,
        "missing_types": [],
        "missing_event_ids": 0,
        "extra_event_ids": 0,
        "reason": None,
    }
    if not graph_rows:
        verdict["reason"] = "the GRAPH feed is empty — nothing to cover"
        return verdict
    if not record_rows_:
        verdict["reason"] = (
            "the RECORD is empty while the graph holds "
            f"{len(graph_rows)} row(s) — that is a tenant/arming question, not a "
            "shortfall; check the org_id/graph_id and whether the mirror is armed")
        return verdict
    # ⛔ THE CALLER'S OWN TOTAL IS HELD TO THIS MODULE'S ONE NUMBER RULE (round-34
    # review, P3). `int(graph_total)` CONVERTED it: `2.5` (and `2.9`) became 2 and
    # certified `covered` over a walk whose length it never proved it reached, `True`
    # became 1, and `float("inf")` escaped as an uncaught `OverflowError` — while
    # `record_rows(limit=2.9)` and a fractional `seq` are refused by name through
    # `_seq`/`#8447`. So a total the caller did not state is a named `no_verdict` here
    # too. ⛔ NOT everything is converted-or-refused by SPELLING: `_seq` decides by the
    # VALUE, so `2.0` and `"2"` name the same count as `2` and still certify `covered`.
    # That is the rule, not a leftover of the floor, and
    # `test_a_floorable_graph_total_is_refused_rather_than_converted` pins both halves.
    if graph_total is not None:
        total = _seq({"seq": graph_total})
        if total is None:
            verdict["reason"] = (
                f"graph_total {graph_total!r} is not an integer COUNT — a `bool` is refused "
                f"by name here (it is an `int` subclass, so `True` would order as 1), a "
                f"fractional or infinite total describes a walk nobody measured, and a "
                f"value this module cannot read as an integer (a non-numeric string, a "
                f"`Decimal`, a numpy integer — see `_seq`) names nothing; either way it "
                f"cannot stand as the proof that this {len(graph_rows)}-row walk reached "
                f"the end of the feed")
            return verdict
        if total != len(graph_rows):
            verdict["reason"] = (
                f"the graph walk returned {len(graph_rows)} row(s) but the graph's "
                f"own count says {total} — the walk could not prove it "
                "reached the end of the feed, so no verdict about coverage is "
                "available")
            return verdict

    graph_by_id = {row.get("event_id"): row for row in graph_rows}
    record_by_id = {row.get("event_id"): row for row in record_rows_}
    missing = [eid for eid in graph_by_id if eid not in record_by_id]
    extra = [eid for eid in record_by_id if eid not in graph_by_id]
    # ⛔ PER-ROW COORDINATE PAIRING, not just the population maximum (review round
    # 13, P2). A PERMUTED population — graph `a@1 b@2 c@3`, record `a@3 b@2 c@1` —
    # passes every other check here: the counts agree, the `event_id` sets agree, the
    # types agree and `max(seq)` agrees, so the census certified `covered` over
    # exactly the silent subscriber gap this module exists to refuse (a subscriber
    # parked at 2 is served `{a, c}` by the record and `{b, c}` by the graph). A
    # permutation cannot come from the MIRROR, which copies the authority's own
    # `seq` — it comes from a BACKFILL that re-derives `seq` from journal order, and
    # refusing that is precisely what this census is for.
    reordered = [eid for eid, row in graph_by_id.items()
                 if eid in record_by_id and _seq(row) != _seq(record_by_id[eid])]
    graph_types: dict[str, int] = {}
    for row in graph_rows:
        key = row.get("type") or ""
        graph_types[key] = graph_types.get(key, 0) + 1
    record_types: dict[str, int] = {}
    for row in record_rows_:
        key = row.get("type") or ""
        record_types[key] = record_types.get(key, 0) + 1
    graph_seqs = [_seq(row) for row in graph_rows]
    record_seqs = [_seq(row) for row in record_rows_]
    # ⛔ AN UNORDERABLE COORDINATE IS A NO-VERDICT, NOT A TRACEBACK (review
    # finding 3). `max()` over a population that mixes a parseable and an
    # unparseable `seq` raises `TypeError` — the census that gates the cutover
    # would crash instead of answering. The store admits a `seq` stored as a
    # string (it is one of the three shapes that make an empty page look like the
    # end of the feed), so the mixed population is reachable and the honest answer
    # is "no verdict": a feed whose coordinates cannot all be ordered is not a
    # population any `covered` claim can be made about.
    unorderable = (graph_seqs.count(None) + record_seqs.count(None))
    if unorderable:
        verdict |= {"unorderable_seqs": unorderable}
        verdict["reason"] = (
            f"{unorderable} row(s) carry a `seq` that is not an integer, so the two "
            "populations cannot be ordered against one another — a coordinate that "
            "cannot be ordered is not a cursor, and no coverage verdict is "
            "available")
        return verdict
    graph_max = max((s for s in graph_seqs if s is not None), default=None)
    record_max = max((s for s in record_seqs if s is not None), default=None)
    #: The GRAPH's surviving minimum. It is what makes the purge reading checkable
    #: from THIS verdict (`purge_overflow` deletes the oldest first, so a purge leaves
    #: every absent `seq` below it) — the RECORD's own minimum (`record_span`) cannot
    #: answer that, because every extra row is IN the record (round-2 review, P2).
    graph_min = min((s for s in graph_seqs if s is not None), default=None)

    verdict |= {
        "graph_max_seq": graph_max,
        "graph_min_seq": graph_min,
        "record_max_seq": record_max,
        "missing_types": sorted(t for t in graph_types if t not in record_types),
        "missing_event_ids": len(missing),
        "extra_event_ids": len(extra),
        "reordered_event_ids": len(reordered),
        "graph_by_type": graph_types,
        "record_by_type": record_types,
    }
    short = (
        len(record_rows_) != len(graph_rows)
        or bool(missing) or bool(extra) or bool(reordered)
        or graph_max != record_max
        or graph_types != record_types
    )
    if short:
        verdict["verdict"] = SHORT
        verdict["reason"] = (
            f"record {len(record_rows_)} row(s) against the graph's "
            f"{len(graph_rows)}; max seq {record_max} vs {graph_max}; "
            f"{len(missing)} event_id(s) the graph holds are absent from the "
            f"record and {len(extra)} the record holds are absent from the graph; "
            f"{len(reordered)} event_id(s) sit at a DIFFERENT seq in the two "
            "populations")
        # ⛔ A RECORD THAT HOLDS **MORE** THAN THE GRAPH IS NOT AUTOMATICALLY A
        # BACKLOG (review, P2). The two populations have DIFFERENT LIFETIMES by
        # construction: the graph purges (`event_store`'s `DETACH DELETE`) and the
        # record is append-only (`20261201000001_record_graph_event.sql`: "SELECT+
        # INSERT and NO update/delete"), so a retention-purged tenant leaves rows
        # the record keeps and the graph no longer has. `short` still holds — the
        # populations disagree and this census does not get to guess why — but the
        # reason must not leave "backfill" as the only reading, because backfilling
        # a purge is how the longer-lived copy gets its own rows written a second
        # time.
        coverage_deficit = (
            bool(missing) or bool(reordered) or bool(verdict["missing_types"])
            # ⛔ A COLLAPSED POPULATION CANNOT BE PAIRED ROW-FOR-ROW (round-3 F1 /
            # round-4 R1). `missing`/`reordered` are computed over `graph_by_id`,
            # which collapses a duplicate `event_id` LAST-WINS, so a second row for
            # one `event_id` is invisible to BOTH arms — its `seq` is simply not
            # represented. `compare()` accepts any `Sequence[Mapping]`, so this is
            # the guard that catches the whole shape rather than one of its cases
            # (measured: `[{seq:9,eid:a},{seq:1,eid:a}]` vs `[{seq:1,eid:a},
            # {seq:2,eid:b}]` reads missing 0 / reordered 0 / extra 1, and no
            # `event_id`-keyed arm can see the absent `a@9`). It does NOT fire on the
            # purge shape (one id, one row there); it only gates the ANNOTATION, never
            # the verdict (see the next comment).
            or len(graph_by_id) != len(graph_rows)
            # ⛔ WHY THE VERDICT IS SAFE even though a collapse is invisible to the
            # `event_id` arms: on reachable data NEITHER side collapses — the RECORD by
            # `PRIMARY KEY (org_id, graph_id, event_id)` on `public.graph_event` and
            # the GRAPH by `tortoise_ge_uid` (`UNIQUE NODE GraphEvent PROPERTIES 1
            # event_id`) — so a collapsed GRAPH population can only be a caller-supplied
            # page, which is exactly the shape this arm is for. Where such a population
            # meets a PK-legal record the verdict is still `short`, but by EITHER arm:
            # `extra` non-empty (the round-4 shape, measured — `extra` AND
            # `graph_max != record_max`) or the COUNT differing (measured: graph
            # `[a@1, a@5, b@5]` against record `[a@5, b@5]` → 3 vs 2, `extra` 0). ⚠️ That
            # reasoning is specific to the reachable data and NOT to
            # `compare()`'s free-form `Sequence[Mapping]` domain, where a collapsed
            # graph CAN certify `covered` (`[{a@1},{a@5}]` against `[{a@5},{a@5}]`) —
            # which is the second reason this arm exists, and the reason this comment
            # does not claim the domain is covered.
            #
            # `graph_max > record_max` is IMPLIED once the population is pairable (if
            # every graph row is present at its own `seq`, `record_max >= graph_max`);
            # it is kept because it states the same fact against the coordinate the
            # reading's first clause is about, so the clause fails closed even if an
            # `event_id`-keyed arm is ever narrowed.
            or (graph_max is not None and record_max is not None
                and graph_max > record_max)
        )
        if extra and not coverage_deficit:
            verdict["record_only_reading"] = RECORD_ONLY_READING.format(
                count=len(extra), graph_min=graph_min)
        return verdict
    verdict["verdict"] = COVERED
    return verdict


def _seq(row: Mapping[str, Any]) -> int | None:
    """The row's `seq` as an integer, or ``None`` when it cannot be one.

    ⛔ A NON-INTEGER COORDINATE IS NOT COERCED AND NOT ORDERED (review findings 3
    and 4). Coercing it to `0` would merge it into the FRONT of the order and could
    make a short record read as covered; returning the RAW value (this module's
    first cut) made `max()` over a mixed population raise `TypeError`; and a bare
    `int(value)` — the second cut — was wrong in the two ways `event_store`'s own
    bound parser (`#8447`) already paid to learn:

    * `int(float("inf"))` raises ``OverflowError``, which is NEITHER a ``TypeError``
      nor a ``ValueError``, so it escaped this function and the comprehension around
      it and CRASHED the census that gates the cutover;
    * `int(3.5) == 3` TRUNCATES, so two populations whose coordinates differ by 0.5
      compared EQUAL and the census certified ``covered`` across a coordinate
      mismatch — a subscriber parked at 3.4 is served the 3.5 row by the graph and
      skipped by the record, i.e. the silent subscriber gap this route is ordered
      around. A fractional `seq` is a MEASURED shape here, not a hypothetical one:
      `tests/test_8098_webhook_retry_sweep.py` seeds `e.seq = 3.5` deliberately and
      rules that such a coordinate must never be floored.

    So the accepted domain is explicit: a ``bool`` is refused (it is an ``int``
    subclass, so `True` would order as 1); an ``int`` is itself; a ``float`` is
    accepted ONLY when it is finite AND integral (4.0 names the same cursor as 4);
    a ``str`` is accepted only when it parses as an integer (a numeric string names
    the same cursor as the integer it spells); anything else — ``Decimal``, a
    fractional float, an infinity, `None` — is ``None``, which fails closed to
    ``no_verdict`` at the one caller.
    """
    value = row.get("seq")
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not math.isfinite(value) or not value.is_integer():
            return None
        return int(value)
    if isinstance(value, str):
        try:
            return int(value)
        except ValueError:
            return None
    return None
