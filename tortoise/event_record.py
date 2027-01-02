"""The change feed's RECORD HOME — `:GraphEvent` → `public.graph_event` (#13094).

WHAT THIS MODULE IS. Steps 1 and 2 of the store re-home that `#13094`'s own
remaining-scope comment (7065026251) records, in the order the constraints
force: **a dedicated record table mirroring the node's five properties**
(`supabase/migrations/20261201000001_record_graph_event.sql`), and **the writes
mirrored first** — `event_store.append_event` writes the record row when the
mirror is armed.

WHY THE GRAPH STAYS THE AUTHORITY BY DEFAULT. A half-done flip's failure mode
is a SILENT SUBSCRIBER GAP — a cursor that moves by one past an event the new
home never received — which is strictly worse than the RAM the move buys. So
the ladder's served rungs are opt-in and ordered: `graph` (the default) and
`mirror` write both homes and read the GRAPH; `record_read` and `record_only`
move reads onto the record and are turned on ONLY by an explicit
`TORTOISE_RECORD_GRAPH_EVENT_MODE`, never inferred. ⚠️ PR 1 ships the LADDER,
not the strip: the flip is operator-declared and is not gated on a measured
`compare()` — that census is the precondition for the later change that STRIPS
the graph feed (`#13094` PR 2), and `compare()` below is the tool it uses.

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
populated while the sequence lands"). An armed mirror costs TWO round trips plus a commit per
append — the combined tenant-scope prologue (`set_config` + its read-back/role-posture
verify in one simple-query message, `record_projection.scope_connection`) and then the INSERT, on a possibly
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
import dataclasses
import json
import logging
import math
import threading
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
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
    "MODES",
    "MODE_ENV",
    "MODE_GRAPH",
    "MODE_MIRROR",
    "MODE_RECORD_ONLY",
    "MODE_RECORD_READ",
    "NOT_ARMED",
    "NO_VERDICT",
    "REFUSED",
    "SHORT",
    "MirrorOutcome",
    "clear_deficits",
    "compare",
    "deficits",
    "event_store_mode",
    "is_record_only",
    "mirror_armed",
    "mirror_event",
    "mirrors_to_record",
    "open_record_for_read",
    "reads_from_record",
    "record_journal_rows",
    "record_latest_for_node",
    "record_recent_events",
    "record_refusal",
    "record_rows",
    "record_span",
    "resolve_tenant_for_proj",
    "write_event",
    "writes_to_graph",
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

#: The CUTOVER ladder (#13094 PR 1). One explicit mode, four rungs, each a
#: strictly wider departure from "the graph is the only home":
#:
#:   ``graph``       — write the graph, read the graph. Byte-identical to an
#:                     unarmed deployment; the DEFAULT.
#:   ``mirror``      — write BOTH (the graph stays the authority), read graph.
#:                     The pre-cutover dual-write, and the rung
#:                     ``TORTOISE_RECORD_GRAPH_EVENT_MIRROR=1`` selects on its
#:                     own for backwards compatibility.
#:   ``record_read`` — write BOTH, read the RECORD. The graph keeps the rows
#:                     RETENTION HAS NOT EXPIRED, so flipping back to
#:                     ``mirror``/``graph`` is a flag change — but it is not a
#:                     time machine: the purges still run on this rung (they are
#:                     neutralised only on ``record_only``), so a rollback after
#:                     events aged out loses them and cursors below the risen
#:                     floor answer the truthful 410. The rollback rung, not a
#:                     backup.
#:   ``record_only`` — write the RECORD only, read the RECORD. This is the shape
#:                     the strip leaves behind (steps 3–5): zero ``:GraphEvent``
#:                     nodes, ``:GraphEventMeta`` still the seq allocator.
#:
#: ⛔ THE LADDER IS DELIBERATELY ONE-WAY IN ITS DATA FLOW, NOT IN ITS FLAG: every
#: rung that reads the record still drains the graph's writes when it can, so no
#: rung is a point of no return. Only ``record_only`` stops writing the graph,
#: and it is the rung the cutover tool (PR 2) gates on a measured census.
MODE_ENV = "TORTOISE_RECORD_GRAPH_EVENT_MODE"
MODE_GRAPH = "graph"
MODE_MIRROR = "mirror"
MODE_RECORD_READ = "record_read"
MODE_RECORD_ONLY = "record_only"
MODES: tuple[str, ...] = (MODE_GRAPH, MODE_MIRROR, MODE_RECORD_READ, MODE_RECORD_ONLY)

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

#: The DEFAULT page size for the paged FEED readers, which is `event_store.read_after`'s
#: own default and NOT its maximum (review round 9, P3-2): a door that defaulted to 1000
#: while the door it mirrors defaults to 100 would make an un-argumented call mean two
#: different pages, which is the same class as two different `MAX_PAGE`s. Pinned against
#: `read_after`'s signature rather than restated.
#: ⛔ It is NOT the batch for `record_journal_rows`: that walk returns the WHOLE
#: population and batches internally, so its batch is a round-trip knob and not a page
#: a caller can see. It therefore takes `MAX_PAGE` (review P2): a `read_journal` over
#: 50 k rows cost ~500 round trips at `DEFAULT_PAGE`, where the batch is invisible
#: to the result and 10x fewer statements is free.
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
PARENT_CHANGED = "parent_changed"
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
    # ⛔ A NEW DEFICIT INVALIDATES THE COVERAGE VERDICT IMMEDIATELY (`#15857`).
    # The verdict is a cache and this is the one WRITE-SIDE event that can
    # make a VERIFIED one wrong BEFORE its window elapses: a mirror write was just
    # refused, so the record now has a hole the previous census could not have seen.
    # Without it the refusal would wait out `COVERAGE_VERIFIED_TTL_SECONDS`, which is
    # the silent short page this whole route exists to refuse. (The OTHER falsifier —
    # the graph growing without a mirror — is what the window is for: no process can
    # see a peer's unmirrored append.)
    # Cleared BEFORE the lock below so the two locks cannot be taken in both
    # orders by two threads.
    _invalidate_coverage_cache(graph)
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


# ── The cutover ladder ────────────────────────────────────────────────────
def _raw_mode(value: Mapping[str, str] | None) -> str | None:
    """The mode variable's RAW value, from the injected map or the process env.

    Read through ONE helper so `event_store_mode` cannot resolve differently
    from the predicates below it — the `#8487` rule (`env_flag_from_value` is the
    truthiness half; this is the string half, which a truthiness flag cannot
    express).
    """
    if value is None:
        import os

        return os.environ.get(MODE_ENV)
    return value.get(MODE_ENV)


def event_store_mode(*, env: Mapping[str, str] | None = None) -> str:
    """Which rung of the cutover ladder this box is on. See :data:`MODE_ENV`.

    Resolution order, and each clause has its own reason:

    1. an EXPLICIT, recognised ``TORTOISE_RECORD_GRAPH_EVENT_MODE`` wins. An
       unrecognised value is a ``ValueError``, never a silent fall-back: a
       typo'd rung that quietly stayed on ``graph`` would leave an operator
       believing a cutover had happened.
    2. unset (or blank) + ``TORTOISE_RECORD_GRAPH_EVENT_MIRROR`` truthy →
       ``mirror``. This is the BACKWARDS-COMPATIBILITY clause: the arming switch
       shipped first (PR #14937) and a box that set only it must keep behaving
       as it did, not silently stop mirroring because a second variable exists.
    3. otherwise ``graph`` — the default, byte-identical to pre-#13094.

    ``env`` is the injection seam for tests and goes through the same
    ``env_flag_from_value`` as a real read, so an injected switch cannot resolve
    differently from a process one (#8487).
    """
    raw = _raw_mode(env)
    if raw is not None and str(raw).strip():
        value = str(raw).strip().lower()
        if value not in MODES:
            raise ValueError(
                f"{MODE_ENV} must be one of {MODES}, got {raw!r}. An unrecognised "
                "rung is REFUSED rather than defaulted: silently staying on "
                "`graph` would leave an operator believing a cutover happened.")
        return value
    return MODE_MIRROR if mirror_armed(env=env) else MODE_GRAPH


def mirrors_to_record(*, env: Mapping[str, str] | None = None) -> bool:
    """Do writes reach `public.graph_event`? True on ``mirror``/``record_read``.

    ⛔ ``record_only`` is NOT here: that rung calls :func:`write_event`, which is
    the same INSERT without the arming gate, because in that mode the record IS
    the write home rather than a copy beside one.
    """
    return event_store_mode(env=env) in (MODE_MIRROR, MODE_RECORD_READ)


def reads_from_record(*, env: Mapping[str, str] | None = None) -> bool:
    """Do the serving readers ask the record instead of the graph's nodes?"""
    return event_store_mode(env=env) in (MODE_RECORD_READ, MODE_RECORD_ONLY)


def writes_to_graph(*, env: Mapping[str, str] | None = None) -> bool:
    """Does the append path still write a ``:GraphEvent`` node?

    False only on ``record_only``. It gates the graph DDL, the graph dedupe
    read-back and the ``CREATE`` itself, so on that rung the graph holds ZERO
    ``:GraphEvent`` nodes — which is exactly what the strip leaves behind, and
    the fact `backup_sweep`'s transition guard is told about.
    """
    return event_store_mode(env=env) != MODE_RECORD_ONLY


def is_record_only(*, env: Mapping[str, str] | None = None) -> bool:
    """Is the record the ONLY home for new events (`record_only`)?"""
    return event_store_mode(env=env) == MODE_RECORD_ONLY


def resolve_tenant_for_proj(proj: Any,
                            explicit: tuple[str, str] | None = None,
                            ) -> tuple[str, str] | None:
    """The record tenant for a read/write that arrived with a PROJECTION.

    Precedence, and why each clause exists:

    1. ``explicit`` — the caller carried it from the same request that chose the
       graph (the hosted REST lane's by-value carrier).
    2. ``proj._record_tenant`` — `sdk._get_proj` / `_bind_record_tenant` put the
       SDK's binding on the projection, so every `proj`-taking reader in
       ``event_store`` / ``choice_sets`` / ``webhook_delivery`` resolves the same
       tenant the SDK's WRITE resolved without threading an argument through
       five layers.
    3. ``record_writer.record_tenant_effective(None)`` — the ambient scope / the
       single-tenant env pair. That is the row `event_store`'s readers already
       resolved for writes, so a read and a write in one process cannot disagree.

    Returns ``None`` when no usable pair is found. ⛔ The CALLER must fail closed
    on ``None`` in a record-reading mode: an empty list is not an answer for a
    feed whose home moved (a silent `[]` is the subscriber-gap this route is
    ordered around).
    """
    from .record_writer import is_usable_tenant, record_tenant_effective

    if explicit is not None:
        return explicit if is_usable_tenant(explicit) else None
    carried = getattr(proj, "_record_tenant", None)
    resolved = record_tenant_effective(carried)
    return resolved if is_usable_tenant(resolved) else None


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
    if not mirrors_to_record(env=env):
        return MirrorOutcome(NOT_ARMED)
    return _write_event(seq, type_, event_id, payload, ts=ts, tenant=tenant,
                        graph=graph, connect=connect)


def write_event(seq: int, type_: str, event_id: str, payload: Any,
                *, ts: str, tenant: tuple[str, str] | None = None,
                graph: str = "", connect: Any = None,
                dsn: str | None = None,
                _support_head: str | None = None,
                _support_epoch_matches: Callable[[], bool] | None = None) -> MirrorOutcome:
    """Write ONE row into `public.graph_event` as the AUTHORITY (`record_only`).

    The same INSERT, scope prologue and named-refusal ladder as
    :func:`mirror_event`, WITHOUT the arming gate — because on the
    ``record_only`` rung the record is not a copy beside an authoritative graph
    row, it is the only home the event has. `event_store.append_event` therefore
    treats a ``REFUSED`` outcome here as a LOST event and latches its own `#9208`
    degraded state, where a refused MIRROR is only a named deficit (the graph
    still holds that row).

    ⛔ THE TWO OUTCOMES ARE NOT INTERCHANGEABLE AT THE CALL SITE. `NOT_ARMED` is
    impossible from this door (no flag is consulted); `DUPLICATE` is the store's
    own idempotence on a retried ``event_id`` and means "already there", which
    the caller reports as a skip, not a loss.

    ⛔ ``dsn`` NAMES THE TARGET, AND A NAMED TARGET OUTRANKS THE ENVIRONMENT
    (`#15857` review, P1). ``graphevent_cutover --record-dsn`` reads its census from
    the store it names; if the WRITE then resolved ``TORTOISE_RECORD_DSN`` instead,
    the rows landed in a different database than the one the operator authorised and
    the one the census proved coverage of — the same "the ambient credential decides
    the destination" failure `AGENTS.md` treats as P1. Passing ``dsn`` therefore
    skips ``record_dsn()`` entirely; leaving it ``None`` keeps the ambient contract
    (the mirror, and every serving-path caller) unchanged.

    ⚠️ Like the mirror, this records its own refusals and does not raise for a
    CONNECT/SCOPE/INSERT failure (the refusal is returned and named); only a
    failure inside the arming-free prologue — the ``record_writer`` import and
    ``record_dsn`` — can raise, and the caller's handler records that too
    (`event_store._write_record_append`).
    """
    return _write_event(seq, type_, event_id, payload, ts=ts, tenant=tenant,
                        graph=graph, connect=connect, dsn=dsn, support_head=_support_head,
                        support_epoch_matches=_support_epoch_matches)


def _write_event(seq: int, type_: str, event_id: str, payload: Any,
                 *, ts: str, tenant: tuple[str, str] | None,
                 graph: str, connect: Any,
                 dsn: str | None = None,
                 support_head: str | None = None,
                 support_epoch_matches: Callable[[], bool] | None = None) -> MirrorOutcome:
    """The shared INSERT behind :func:`mirror_event` and :func:`write_event`."""
    resolved = _tenant(tenant)
    if resolved is None:
        return _refused(graph, "no_tenant", type_, event_id,
                        "the mirror is armed but no (org_id, graph_id) tenant is "
                        "resolvable — the ambient scope is empty and the "
                        "single-tenant pair is not declared")
    org_id, graph_id = resolved
    from .record_writer import _default_connect, record_dsn

    # ⛔ A NAMED TARGET IS NOT OVERRIDDEN BY THE AMBIENT ONE (`#15857` review, P1):
    # see `write_event`. The environment is consulted ONLY when the caller named
    # nothing — which is every serving-path caller, and the mirror.
    explicit_target = dsn is not None
    try:
        dsn = dsn if explicit_target else record_dsn()
    except Exception as exc:
        return _refused(graph, "malformed_dsn", type_, event_id, str(exc))
    if not dsn and explicit_target:
        return _refused(
            graph, "unarmed", type_, event_id,
            "the caller named an EMPTY record DSN, so the write has no target — "
            "a named destination is never replaced by the ambient one")
    if not dsn:
        # ⛔ THE MESSAGE NAMES THE SWITCH THE OPERATOR ACTUALLY SET (review P2). This
        # helper is shared by `mirror_event` (armed by the legacy flag) and
        # `write_event`, the ARMING-FREE `record_only` door — and `mirror` /
        # `record_read` are reachable from `MODE` alone. Naming the flag on a rung
        # selected by `MODE` accuses a variable that is unset, in the 503 body and
        # in `/health` alike.
        #
        # ⛔ THE STAGE STAYS `unarmed` (review P3). It is the closed name
        # `.env.example` documents to operators — "a rung was ASKED for and the
        # DSN is missing", never "the flag is off" — and a second spelling for
        # the same fault would make two runbook entries for one fix.
        raw_mode = _raw_mode(None)
        if raw_mode is not None and str(raw_mode).strip():
            mode = event_store_mode()
            detail = (
                f"{MODE_ENV} selects {mode} but TORTOISE_RECORD_DSN is not set"
                + (" — this rung has no graph feed to fall back to"
                   if mode == MODE_RECORD_ONLY else
                   " — the record write has nowhere to land"))
        else:
            detail = (f"{MIRROR_ENV} is set but TORTOISE_RECORD_DSN is not — "
                      "the mirror needs the record's own DSN")
        return _refused(graph, "unarmed", type_, event_id, detail)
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
            if support_head is not None:
                _lock_support_movements(cur, org_id, graph_id)
                cur.execute(
                    "SELECT event_id, seq FROM public.graph_event "
                    "WHERE org_id = %s AND graph_id = %s AND type = %s "
                    "ORDER BY seq DESC LIMIT 1", (org_id, graph_id, type_),
                )
                previous_id, previous_seq = cur.fetchone() or ("", 0)
                if previous_id != support_head or previous_seq >= seq:
                    conn.rollback()
                    return MirrorOutcome(PARENT_CHANGED)
            if support_epoch_matches is not None and not support_epoch_matches():
                conn.rollback()
                return MirrorOutcome(PARENT_CHANGED)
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
    # ⛔ THE CONSEQUENCE IS NOT THE SAME ON EVERY RUNG, and the log line is what an
    # operator reads first. On a graph-writing rung the graph holds the row, so
    # "nothing is lost YET" is true. On ``record_only`` the record IS the home:
    # the row exists NOWHERE, and a line saying otherwise would send the operator
    # looking for a copy that does not exist (#13094 PR 1).
    if is_record_only():
        logger.error(
            "event_record: the change feed's RECORD REFUSED one row "
            "(stage=%s, type=%s, event_id=%r) — %s; this box is on "
            "record_only, where the record is the ONLY home, so this event "
            "exists NOWHERE — it must be re-emitted (%s refused in this graph "
            "so far, #13094)",
            stage, type_, event_id, detail, state["lost"])
        return MirrorOutcome(REFUSED, refusal=stage, detail=detail)
    if reads_from_record():
        # ⛔ THE MIRROR RUNG'S REASSURANCE IS FALSE ONCE READS MOVED (review P1).
        # `mirror`/`record_read` both WRITE the graph, but on `record_read` every
        # reader asks the RECORD — so "the graph holds it, nothing is lost" is
        # true of storage and false of delivery: the event is missing from the
        # served stream until it is re-emitted. It is still not a `record_only`
        # refusal (the row exists SOMEWHERE), so it gets its own line rather than
        # borrowing either neighbour's.
        logger.error(
            "event_record: the change feed's record mirror REFUSED one row "
            "(stage=%s, type=%s, event_id=%r) — %s; this box is on %s, where "
            "the RECORD is the READ home, so the graph's copy is one no reader "
            "consults and the event is missing from the served stream until it "
            "is re-emitted (%s refused in this graph so far, #13094)",
            stage, type_, event_id, detail, event_store_mode(), state["lost"])
        return MirrorOutcome(REFUSED, refusal=stage, detail=detail)
    logger.warning(
        "event_record: the change feed's record mirror REFUSED one row "
        "(stage=%s, type=%s, event_id=%r) — %s; the graph holds it and the graph "
        "is also this box's READ home, so nothing is lost yet (the coverage "
        "census will report this tenant as short until it is backfilled; %s "
        "refused in this graph so far, #13094)",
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


def _lock_support_movements(cur, org_id: str, graph_id: str) -> None:
    lock_key = json.dumps(["support-movement", org_id, graph_id])
    cur.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (lock_key,))


def record_rows(conn: Any, *, org_id: str, graph_id: str, after_seq: int = -1,
                types: Sequence[str] | None = None, limit: int = DEFAULT_PAGE,
                columns: Iterable[str] = MIRRORED_COLUMNS,
                exclude_types: Sequence[str] = (),
                _support_lock: bool = False) -> list[dict[str, Any]]:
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

    ⛔ ON THE SERVING PATH ON THE RECORD-READING RUNGS. `read_after` reaches this
    door through `event_store._read_after_record` whenever `reads_from_record()`
    holds (`record_read` / `record_only`); below them the graph answers and this
    door is exercised by `compare()` and by the cutover's tests. It is pinned
    against the graph door's contract either way, which is what lets one
    deployment swap doors without moving the wire shape.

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
    if exclude_types:
        where += " AND NOT (type = ANY(%s))"
        params.append(list(exclude_types))
    params.append(limit)
    with _scoped_read(conn, org_id), conn.cursor() as cur:   # the R6 tenant GUC
        # A newer refresh may read the same scores and emit nothing. Wait for
        # any in-flight append before it decides the movement head is unchanged.
        if _support_lock:
            _lock_support_movements(cur, org_id, graph_id)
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
            if "payload" in record:
                record["payload"] = _feed_payload(record["payload"])
            out.append(record)
    return out


def _feed_payload(value: Any) -> Any:
    """`payload` in the FEED's wire shape — a dict, as `read_after` returns it.

    `public.graph_event.payload` is `jsonb`, so psycopg2 hands it back as a dict
    already; `read_after` additionally PARSES a JSON string because the graph
    stores `payload` as text (`event_store.append_event` writes
    `json.dumps(payload)`). This normalizes the string arm so a record read is
    field-for-field the same shape as a graph read — the same argument
    :func:`_feed_iso` makes for `ts`, and the one `compare()` relies on when it
    asks whether the two populations agree. An unparseable string is passed
    through unchanged, exactly as `read_after` does.
    """
    if isinstance(value, str):
        try:
            return json.loads(value)
        except (json.JSONDecodeError, TypeError):
            return value
    return value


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

    ⛔ ONE STATEMENT, AND THEREFORE ONE SNAPSHOT (round-33 review, P3 — repaired
    rather than disclosed). The earlier body ran the totals and the per-type
    breakdown as two `execute` calls, and the read path never raises its
    isolation (`scope_connection` sets only the tenant GUC), so under READ
    COMMITTED each statement took its own snapshot: an armed mirror appending
    between them could make `count` disagree with `sum(by_type.values())` by the
    rows appended in between — a census reading of two populations presented as
    one. Grouping by `type` and aggregating in Python makes the whole span come
    from a single snapshot, so the two halves always agree. The shape of the
    return value is unchanged.
    """
    params: list[Any] = [org_id, graph_id]
    where = "org_id = %s AND graph_id = %s"
    if types:
        where += " AND type = ANY(%s)"
        params.append(list(types))
    with _scoped_read(conn, org_id), conn.cursor() as cur:
        cur.execute(
            f"SELECT type, count(*), max(seq), min(seq) FROM public.{GRAPH_EVENT_TABLE} "
            f"WHERE {where} GROUP BY type",
            tuple(params),
        )
        grouped = cur.fetchall()
    by_type = {row[0]: int(row[1]) for row in grouped}
    count = sum(by_type.values())
    maxes = [row[2] for row in grouped if row[2] is not None]
    mins = [row[3] for row in grouped if row[3] is not None]
    return {"count": count,
            "max_seq": max(maxes) if maxes else None,
            "min_seq": min(mins) if mins else None,
            "by_type": by_type}


# ── The serving readers (the cutover's read half) ───────────────────────────
#
# ⛔ THESE ARE THE ONLY DOORS THE SERVICE USES ONCE ``reads_from_record()`` IS
# TRUE, and each mirrors the graph reader it replaces FIELD FOR FIELD — the same
# keys, the same `ts` wire shape, the same parsed `payload` — so the cutover is a
# flag change rather than a schema change for every caller.
def open_record_for_read(record_dsn: str | None = None) -> Any:
    """Open a BOUNDED record connection for a serving read.

    Delegates to :func:`tortoise.record_serve.open_record` — the ONE record
    connection door, which resolves the DSN through the arming module, applies
    the connect bound and sets the statement timeout transaction-locally. A
    second opener here would be a second place for the bound to drift, which is
    the defect (#11691) that made `open_record` the single door to begin with.

    The returned handle is NOT a context manager (matching `open_record`): a
    caller closes it in a `finally`, exactly as `sdk`/`record_projection` do.
    """
    from .record_serve import open_record

    return open_record(record_dsn)


def record_latest_for_node(conn: Any, *, org_id: str, graph_id: str,
                           type_: str, node_id: str,
                           scan: int | None = None) -> dict | None:
    """`event_store.latest_for_node`'s record twin (#13094 PR 1).

    The newest event of ``type_`` whose payload names ``node_id``, ordered by
    ``seq DESC`` — the store's own total order, never wall-clock ``ts``. Served
    from ``idx_graph_event_type_seq`` (the migration's type-filtered range
    index), so the window is an INDEX RANGE rather than the graph's
    label-scan-then-filter; the same ``scan`` bound is applied and carries the
    same meaning (`None` = "not in the newest ``scan`` matching events", never
    "this node never changed").

    ``payload`` is matched on the PARSED value, never a substring of the stored
    text: an id that is a prefix of another would otherwise report another
    node's transition as this one's. A row whose payload will not parse is
    SKIPPED, not fatal — exactly as the graph reader does.

    The returned dict carries the node's five property names (``seq``, ``ts``,
    ``type``, ``event_id``, ``payload``) so a caller cannot tell which door
    answered.
    """
    if scan is None:
        from .event_store import LATEST_FOR_NODE_SCAN

        scan = LATEST_FOR_NODE_SCAN
    if not isinstance(scan, int) or isinstance(scan, bool) or scan < 1:
        raise ValueError(f"scan must be a positive whole number, got {scan!r}")
    with _scoped_read(conn, org_id), conn.cursor() as cur:
        cur.execute(
            f"SELECT seq, ts, type, event_id, payload FROM public.{GRAPH_EVENT_TABLE} "
            "WHERE org_id = %s AND graph_id = %s AND type = %s "
            "ORDER BY seq DESC, event_id DESC LIMIT %s",
            (org_id, graph_id, type_, scan),
        )
        rows = cur.fetchall()
    for seq, ts, row_type, event_id, payload in rows:
        parsed = _feed_payload(payload)
        if not isinstance(parsed, dict):
            continue
        if parsed.get("id") != node_id:
            continue
        return {"seq": seq, "ts": _feed_iso(ts), "type": row_type,
                "event_id": event_id, "payload": parsed}
    return None


def record_journal_rows(conn: Any, *, org_id: str, graph_id: str,
                        types: Sequence[str],
                        page: int = MAX_PAGE,
                        cur: Any = None) -> list[dict[str, Any]]:
    """EVERY row of ``types`` in journal order — `choice_sets.read_journal`'s twin.

    ⛔ KEYSET-PAGED BY ``(seq, event_id)``, NOT OFFSET-PAGED. ``seq`` is an
    ORDERING COORDINATE with a plain index and NOT a unique key (the migration
    says why: the graph has an index, not a constraint, and `read_after` dedupes
    a repeated pair app-side), so two rows CAN share a `seq`. An offset page would
    also shift under a concurrent append. ``(seq, event_id) > (last_seq,
    last_id)`` is a total order over the population because ``event_id`` is the
    PRIMARY KEY half — so the walk cannot skip a row, and it costs one index
    range per page.

    Ordering matches the graph reader verbatim (``ORDER BY seq, event_id``), and
    the result is the WHOLE population rather than a page: `read_journal` folds
    "last record wins" over all of it, so a paged-away row is a silently wrong
    set. ``page`` is a batch size, never a result cap — which is why its default
    is :data:`MAX_PAGE` and not the feed's :data:`DEFAULT_PAGE` (review P2): the
    caller cannot observe it, so the larger batch is purely fewer round trips.

    A payload that will not parse is returned as-is and the CALLER skips it (the
    graph reader warns and skips); this door does not silently drop rows, because
    a dropped row here changes a fold's answer rather than just hiding one
    record.
    """
    wanted = list(types)
    if not wanted:
        return []
    # ⛔ A PAGE IS A BATCH SIZE, AND AN OUT-OF-DOMAIN ONE IS REFUSED BY NAME
    # (review P3). `page=0` renders `LIMIT 0`, whose empty batch this function
    # reads as "the population ended" — so `choice_sets.read_journal` would fold
    # an EMPTY journal and report every choice set as empty. Its two sibling
    # doors (`record_rows`, `read_after`) refuse the same shape for the same
    # reason; this was the one page door without the guard.
    if not isinstance(page, int) or isinstance(page, bool) or not 1 <= page <= MAX_PAGE:
        raise ValueError(
            f"page must be a whole number in 1..{MAX_PAGE}, got {page!r}")
    sql = (
        f"SELECT seq, event_id, type, payload FROM public.{GRAPH_EVENT_TABLE} "
        "WHERE org_id = %s AND graph_id = %s AND type = ANY(%s) "
        "AND (seq, event_id) > (%s, %s) "
        "ORDER BY seq ASC, event_id ASC LIMIT %s"
    )

    def _drain(_cur: Any) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        last_seq = -1
        last_id = ""
        while True:
            params = (org_id, graph_id, wanted, last_seq, last_id, page)
            _cur.execute(sql, params)
            batch = _cur.fetchall()
            if not batch:
                return out
            for seq, event_id, row_type, payload in batch:
                out.append({"seq": seq, "event_id": event_id,
                            "type": row_type,
                            "payload": _feed_payload(payload)})
            last_seq = batch[-1][0]
            last_id = batch[-1][1]
            if len(batch) < page:
                return out

    # ⛔ ONE `_scoped_read` around the whole keyset walk, INCLUDING the
    # caller-supplied cursor (#16586 review P3): a read on a borrowed
    # `(conn, cur)` must take the same SAVEPOINT as the owned-connection arm,
    # or a failed statement poisons the caller's shared transaction (25P02)
    # instead of rolling back to the read's own savepoint. The scope is
    # installed once for the whole walk rather than once per page.
    with _scoped_read(conn, org_id):
        if cur is not None:
            return _drain(cur)
        with conn.cursor() as _cur:
            return _drain(_cur)


def record_coverage_rows_iter(conn: Any, *, org_id: str, graph_id: str,
                             page: int = MAX_PAGE):
    """EVERY row of the tenant's record, STREAMED page by page (`#15857`).

    The census read `compare()` measures, as a generator: ``(seq, event_id)``
    keyset paging in the total order the primary key makes possible, no type
    predicate and no result cap.

    ⛔ IT IS A GENERATOR, NOT A LIST, AND THAT IS THE POINT (`#15857` review, P1).
    `public.graph_event` is append-only and UNTRUNCATED (#13084/#9025 own any cap)
    while the graph is trimmed to `TORTOISE_EVENT_MAX_PER_TEAM`, so a tenant's record
    legitimately OUTGROWS its graph. The previous cut materialised the whole record
    and REFUSED above the graph's own bound — so a tenant with more than
    `TORTOISE_EVENT_MAX_PER_TEAM` lifetime events was refused forever (503 on every
    record-reading door) and the remedy the 503 named (`graphevent_cutover verify`)
    ran the same walk and answered `NO VERDICT`. `compare()` keeps only the rows the
    GRAPH needs while streaming, so its memory is O(graph) and this side needs no
    bound at all.

    Not `record_journal_rows` and not `record_rows`: the first takes a TYPE filter
    (a census that filtered types would certify holes in the types it skipped) and
    the second is ONE page (a census over a page is a census over part of a feed).
    """
    if not isinstance(page, int) or isinstance(page, bool) or not 1 <= page <= MAX_PAGE:
        raise ValueError(
            f"page must be a whole number in 1..{MAX_PAGE}, got {page!r}")
    last_seq = -1
    last_id = ""
    while True:
        with _scoped_read(conn, org_id), conn.cursor() as cur:
            cur.execute(
                f"SELECT seq, event_id, type FROM public.{GRAPH_EVENT_TABLE} "
                "WHERE org_id = %s AND graph_id = %s "
                "AND (seq, event_id) > (%s, %s) "
                "ORDER BY seq ASC, event_id ASC LIMIT %s",
                (org_id, graph_id, last_seq, last_id, page),
            )
            batch = cur.fetchall()
        if not batch:
            return
        for seq, event_id, row_type in batch:
            yield {"seq": seq, "event_id": event_id, "type": row_type}
        last_seq = batch[-1][0]
        last_id = batch[-1][1]
        if len(batch) < page:
            return


def record_coverage_rows(conn: Any, *, org_id: str, graph_id: str,
                         page: int = MAX_PAGE) -> list[dict[str, Any]]:
    """The same population, MATERIALISED — for an operator tool or a test.

    ⛔ The serving path never calls this (`#15857` review, P1): a worker streaming the
    whole record into a list is what made the census unable to measure a legal,
    longer-lived record at all. `verify_record_coverage` consumes
    :func:`record_coverage_rows_iter` directly.
    """
    return list(record_coverage_rows_iter(
        conn, org_id=org_id, graph_id=graph_id, page=page))


def record_recent_events(conn: Any, *, org_id: str, graph_id: str,
                         limit: int) -> tuple[list[dict[str, Any]], int]:
    """The newest ``limit`` events plus the tenant's TOTAL, in ONE snapshot.

    `hosted_api._export_graph_snapshot`'s twin. Returns ``(rows, total)`` where
    ``rows`` is newest-by-``seq`` and ``total`` is the count of EVERY row for the
    tenant — both from a single statement (`count(*) OVER ()` is computed before
    the ``LIMIT`` truncates), so the export cannot report a total that disagrees
    with the window it shipped.

    ⛔ ``limit`` IS A BATCH/WINDOW BOUND, and the caller is the one that decides
    to truncate: the export endpoint owns ``_EXPORT_MAX_EVENTS`` and reports
    ``events_truncated``/``events_total`` from these two numbers. Clamping here
    would make the endpoint's own truncation report a window nobody asked for.
    """
    if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
        raise ValueError(f"limit must be a positive whole number, got {limit!r}")
    with _scoped_read(conn, org_id), conn.cursor() as cur:
        cur.execute(
            f"SELECT seq, ts, type, event_id, payload, count(*) OVER () "
            f"FROM public.{GRAPH_EVENT_TABLE} "
            "WHERE org_id = %s AND graph_id = %s "
            "ORDER BY seq DESC, event_id DESC LIMIT %s",
            (org_id, graph_id, limit),
        )
        raw = cur.fetchall()
    total = int(raw[0][5]) if raw else 0
    rows = [{"seq": row[0], "ts": _feed_iso(row[1]), "type": row[2],
             "event_id": row[3], "payload": _feed_payload(row[4])}
            for row in raw]
    return rows, total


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
      own aggregate, read BEFORE the walk): when the walk returned FEWER rows
      than that count, the walk did not see the whole feed and no verdict about
      coverage is available.
      ⛔ THE COMPARISON IS ``total > len(graph_rows)`` AND NOT ``!=`` (#15857
      review, finding 3). A walk that returns MORE rows than the pre-count is
      ACCEPTABLE — every row the count saw was walked, plus rows appended while
      the walk ran — and treating that as ``no_verdict`` made the census
      unattainable on any feed being written to: a `record_read` tenant (where the
      graph is still a write home) that appends even once per walk would see the
      pre-count and the walk disagree on EVERY census, retry once, and then 503 its
      own feed repeatedly. ⚠️ The claim is bounded and it is NOT "provably
      complete": an APPEND-ONLY walk of an ordered keyset proves nothing about a
      row INSERTED BELOW the cursor mid-walk (an arbitrary historical `seq` is a
      measured shape in this store — `event_store.assert_integral_seq` exists for
      it). ⛔ THAT BACK-DATED INSERT IS THE ONE SHAPE THIS CHECK CANNOT SEE, and it
      is NOT the fail-closed direction: the row is invisible to BOTH the pre-count
      and the walk, so `len(rows)` equals `total` and the census answers over a
      population it never looked at — bounded by the verdict window, not by this
      comparison (#15857 review, note). What the comparison DOES prove is the
      direction that matters here — a walk that saw FEWER rows than the count may
      have been stranded (a `seq` stored as a string, a duplicated
      `(seq, event_id)` pair past a page boundary, a truncated result) and still
      fails closed.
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
      It carries ``record_only_rows`` beside it — the COUNT of those record-only
      rows — because `#15857`'s coverage gate has to ask "is this the retention
      reading?" and the key above is the operator-facing TEXT: one spelling of it
      is a contract (`test_13094_graphevent_record_home` pins the module to
      exactly one), so a consumer reads this machine-readable field instead of
      spelling the key a second time.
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
        "record_rows": 0,  # filled by the single record pass below
        "graph_total": graph_total,
        "graph_max_seq": None,
        "graph_min_seq": None,
        "record_max_seq": None,
        "missing_types": [],
        "missing_event_ids": 0,
        "extra_event_ids": 0,
        # ⛔ PUBLISHED FROM THE START, not only on the full path (`#15857` review
        # round 6, P1). `reordered_event_ids` used to be set only in the final
        # `verdict |=` block, so it was ABSENT from every EARLY return — the five
        # no-verdict arms (empty graph, empty record, unreadable `graph_total`,
        # `total > len(rows)`, unorderable `seq`). A consumer that reads a key the
        # contract only sometimes carries is one `KeyError` away from crashing, and
        # the cutover tool did exactly that: `strip --execute` on an already-stripped
        # or fresh tenant raised `KeyError: 'reordered_event_ids'` instead of the
        # refusal the operator needed. No verdict HAS no reorder evidence, and 0 is
        # that absence stated rather than omitted.
        "reordered_event_ids": 0,
        "type_mismatched": 0,  # filled by the single record pass below
        "reason": None,
    }
    # ── ONE PASS OVER THE RECORD, BOUNDED BY THE GRAPH (`#15857` review, P1) ──
    # ⛔ THE RECORD IS THE LONGER-LIVED POPULATION AND HAS NO CAP. `public.graph_event`
    # is append-only and untruncated (#13084/#9025 own any cap) while the graph is
    # trimmed to `TORTOISE_EVENT_MAX_PER_TEAM` by `purge_overflow`, so a tenant's
    # record legitimately OUTGROWS its graph — and a census that materialised the
    # whole record would refuse exactly the retention population `record_covers()`
    # exists to accept (the record walk raised above its own bound, the gate folded
    # it into `no_verdict`, and every record-reading door 503'd that tenant forever).
    # So the record is streamed ONCE, keeping only the rows the graph needs: memory
    # is O(graph) and the record's length is only COUNTED.
    graph_by_id = {row.get("event_id"): row for row in graph_rows}
    record_count = 0
    record_types: dict[str, int] = {}
    record_max: int | None = None
    record_unorderable = 0
    paired: dict[str, Mapping[str, Any]] = {}
    extra = 0
    #: ⛔ PUBLISHED SO THE GATE AND THE OPERATOR'S INSTRUMENT CANNOT DISAGREE
    #: (`#15857` review, P2). `compare()` checks that the graph's TYPES are each
    #: PRESENT in the record — never that a given `event_id` carries the same type in
    #: both — so this count is the only way a consumer can see a same-size population
    #: whose rows SWAPPED types (which reads `covered`). `record_covers()` is the ONE
    #: predicate built on it. Counted HERE, in the one pass, because the record is a
    #: STREAM: a second helper over it would consume the population before the
    #: census could.
    type_mismatched = 0
    for row in record_rows_:
        record_count += 1
        type_key = row.get("type") or ""
        record_types[type_key] = record_types.get(type_key, 0) + 1
        seq = _seq(row)
        if seq is None:
            record_unorderable += 1
        elif record_max is None or seq > record_max:
            record_max = seq
        event_id = row.get("event_id")
        if event_id in graph_by_id:
            partner = graph_by_id[event_id]
            if _seq(partner) == seq and (partner.get("type") or "") != type_key:
                type_mismatched += 1
            paired[event_id] = row
        else:
            # ⛔ COUNTED PER ROW, not per distinct id. The record's PRIMARY KEY
            # (org_id, graph_id, event_id) forbids a duplicate id on reachable data,
            # so the two readings agree there; per-row is the reading that keeps this
            # pass O(graph) instead of O(every row the retention ever left behind).
            extra += 1
    verdict["record_rows"] = record_count
    verdict["type_mismatched"] = type_mismatched
    if not graph_rows:
        verdict["reason"] = "the GRAPH feed is empty — nothing to cover"
        return verdict
    if not record_count:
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
        if total > len(graph_rows):
            verdict["reason"] = (
                f"the graph walk returned {len(graph_rows)} row(s) but the graph's "
                f"own count says {total} — the walk could not prove it "
                "reached the end of the feed, so no verdict about coverage is "
                "available")
            return verdict

    missing = [eid for eid in graph_by_id if eid not in paired]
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
                 if eid in paired and _seq(row) != _seq(paired[eid])]
    graph_types: dict[str, int] = {}
    for row in graph_rows:
        key = row.get("type") or ""
        graph_types[key] = graph_types.get(key, 0) + 1
    graph_seqs = [_seq(row) for row in graph_rows]
    # ⛔ AN UNORDERABLE COORDINATE IS A NO-VERDICT, NOT A TRACEBACK (review
    # finding 3). `max()` over a population that mixes a parseable and an
    # unparseable `seq` raises `TypeError` — the census that gates the cutover
    # would crash instead of answering. The store admits a `seq` stored as a
    # string (it is one of the three shapes that make an empty page look like the
    # end of the feed), so the mixed population is reachable and the honest answer
    # is "no verdict": a feed whose coordinates cannot all be ordered is not a
    # population any `covered` claim can be made about.
    unorderable = graph_seqs.count(None) + record_unorderable
    if unorderable:
        verdict |= {"unorderable_seqs": unorderable}
        verdict["reason"] = (
            f"{unorderable} row(s) carry a `seq` that is not an integer, so the two "
            "populations cannot be ordered against one another — a coordinate that "
            "cannot be ordered is not a cursor, and no coverage verdict is "
            "available")
        return verdict
    graph_max = max((s for s in graph_seqs if s is not None), default=None)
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
        "extra_event_ids": extra,
        "reordered_event_ids": len(reordered),
        "graph_by_type": graph_types,
        "record_by_type": record_types,
    }
    short = (
        record_count != len(graph_rows)
        or bool(missing) or bool(extra) or bool(reordered)
        or graph_max != record_max
        or graph_types != record_types
    )
    if short:
        verdict["verdict"] = SHORT
        #: ⛔ THE LIVE-WRITE RACE, PUBLISHED (`#15857` review, P1). `append_event`
        #: writes the graph row and calls `_mirror_append` immediately after, so a
        #: census taken in the microseconds between them sees the graph one or two
        #: rows ahead. Those arrive; anything below the last two rows does not, so a
        #: gap anywhere under them is a REAL hole and is never retried into a pass.
        #: Published here because THIS is the one place that holds the record rows:
        #: the gate now streams them, so re-deriving the answer there would mean
        #: keeping the population it deliberately does not keep.
        graph_seq_values = [s for s in graph_seqs if s is not None]
        tail_floor = max(graph_seq_values) - 1 if graph_seq_values else None
        verdict["missing_only_at_tail"] = bool(
            missing and tail_floor is not None
            and all((_seq(graph_by_id[eid]) is not None
                     and _seq(graph_by_id[eid]) >= tail_floor) for eid in missing))
        verdict["reason"] = (
            f"record {record_count} row(s) against the graph's "
            f"{len(graph_rows)}; max seq {record_max} vs {graph_max}; "
            f"{len(missing)} event_id(s) the graph holds are absent from the "
            f"record and {extra} the record holds are absent from the graph; "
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
            #: ⛔ THE MACHINE-READABLE HALF, set on the SAME branch as the reading and
            #: therefore never present without it: how many record-side-only rows this
            #: census tolerated. `#15857`'s gate asks THIS, never the text key — see
            #: this function's docstring.
            verdict["record_only_rows"] = extra
            verdict["record_only_reading"] = RECORD_ONLY_READING.format(
                count=extra, graph_min=graph_min)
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


# ── The runtime coverage gate (#15857 / #13094 PR 2) ────────────────────────
#
# WHY A GATE AND NOT THE `#9208` LATCH. `sdk.poll_events` raises
# `ChangeFeedDegraded` from `degraded(proj)` on EVERY rung, so the rejected
# proposal — latch the degraded state on `mirrors_to_record()` — would 503 every
# poll on the graph-honest `mirror` rung during a copy outage: a tenant whose
# reads are perfectly served from the graph would stop being served, because a
# COPY of its feed was refused. The correct detector is the coverage census:
# does the record PROVABLY hold what the graph holds? That question is answerable
# on `record_read` (the graph is still written there) and it is the same question
# the mirror-hole-after-flip case asks, so one gate answers both.
#
# ⛔ IT NEVER RUNS ON `graph` OR `mirror`. Those rungs read the graph, whose
# population IS the authority — a record-side shortfall says nothing about the
# answer they are about to give. That is not a softening of the gate; it is the
# `#9208` falsification, kept as code.

#: How long one tenant's UNVERIFIED coverage verdict is trusted (seconds).
#:
#: Both verdicts are cached and they are cached DIFFERENTLY on purpose, the same
#: discipline `record_vector.COVERAGE_TTL_SECONDS` states for the dense leg.
#: ⛔ THAT PRECEDENT IS PARTIAL, AND SAYING SO IS THE POINT (review, note): the dense
#: leg still lets a VERIFIED verdict live for the whole process, as a RECORDED
#: residual (`record_vector._cached_coverage`, `#5090` Q2) — so "the census is
#: bounded everywhere" is false, and this fix is `event_record`'s alone. Nothing
#: here should be read as the fleet-wide rule until that leg is revisited in its own
#: home.
#:
#: * a VERIFIED verdict is trusted for :data:`COVERAGE_VERIFIED_TTL_SECONDS`, not
#:   for the process's life — the census is a whole-feed walk and re-taking it on
#:   every poll would put a full two-store comparison on the serving path, so the
#:   window is minutes, not seconds. Two events falsify a verified verdict, and
#:   they are NOT the same shape:
#:   (a) a refused mirror write IN THIS PROCESS, which invalidates at the source
#:   (`_record_deficit` → `_invalidate_coverage_cache`) — the only one a process can
#:   see;
#:   (b) THE GRAPH GROWING WITHOUT A MIRROR, which this process CANNOT see at all:
#:   a peer box on the `graph` rung appends a `:GraphEvent` row and no record row,
#:   and records no deficit anywhere, so without a bound the hole would be served
#:   until the process restarted (#15857 review, P1 — the same root as the
#:   `graph_empty` arm below, which got its TTL first).
#:   ``graph_empty`` is the cheapest of the three: ONE O(1) ``count(e)`` re-takes it,
#:   so it expires on the SHORT window.
#: * an UNVERIFIED verdict expires after this window, so a backfilled tenant
#:   starts being served within 30 s of catching up, WITHOUT a worker restart.
#:   A stale negative costs a refusal it did not need to make; a stale positive
#:   would serve rows the record does not hold, which is the silent short page.
#:
#: ⛔ The window bounds the CACHE, never the measurement. The price of (b) is stated
#: rather than discovered: a verified tenant is re-censused once per window per
#: worker, and a tenant at the store's cap is a few hundred MB of transient rows
#: each time — the cost of NOT paying it is a silent short page with no end.
COVERAGE_TTL_SECONDS = 30.0

#: How long a VERIFIED coverage verdict is trusted (seconds) — see the two
#: falsifiers above. Deliberately longer than :data:`COVERAGE_TTL_SECONDS`: an
#: unverified verdict is cheap to revisit (it is a refusal), a verified one costs a
#: whole-feed census, and a `record_read` serving path already reads the record on
#: every poll — so minutes, not seconds, is the honest unit for re-proving it.
COVERAGE_VERIFIED_TTL_SECONDS = 300.0

#: The verdict names. ``COVERED`` / ``SHORT`` / ``NO_VERDICT`` are `compare()`'s
#: own vocabulary and are reused verbatim (a second spelling for the same
#: judgement is how the gate and the census drift apart).
COVERAGE_GRAPH_EMPTY = "graph_empty"
COVERAGE_NOT_APPLICABLE = "not_applicable"


@dataclasses.dataclass(frozen=True)
class CoverageVerdict:
    """One tenant's answer to "may a record-reading rung serve this graph?".

    ``verified`` is the whole gate; the rest is the DIAGNOSIS an operator needs
    and the counts `/health` publishes. ⛔ ``verified`` is never inferred from a
    count alone: the per-``event_id`` pairing `compare()` does is what makes a
    permuted or retention-masked population visible, and an aggregate would
    certify both.
    """

    verified: bool
    verdict: str
    reason: str
    graph_rows: int = 0
    record_rows: int = 0
    missing_event_ids: int = 0
    extra_event_ids: int = 0
    reordered_event_ids: int = 0
    #: Rows present at the same `seq` in both populations under DIFFERENT `type`s.
    #: Carried here because the remedy branch is chosen from it: a type swap is a
    #: RECONCILIATION, not a missing row, so `backfill` cannot clear it and must not
    #: be named as the remedy (`#15857` review, P2).
    type_mismatched: int = 0

    def as_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


#: `(store identity, graph name, dsn fingerprint, org, graph) ->
#: (checked_at, verdict)`.
_COVERAGE: dict[tuple[str, str, str, str, str],
                tuple[float, CoverageVerdict]] = {}
_COVERAGE_LOCK = threading.Lock()

#: Bumped by every invalidation. A census CAPTURES it before its two walks and
#: `_remember_coverage` DROPS the result when it has moved since (`#15857` review):
#: a walk that straddles a refused mirror write would otherwise write its stale
#: pass back *after* the invalidation and certify the hole for its whole window
#: (`COVERAGE_VERIFIED_TTL_SECONDS`).
_COVERAGE_GENERATION = 0

#: Census keys a walk is IN FLIGHT for, mapped to ``(claimed_at, token)``.
#: ⛔ ONE WALK PER TENANT AT A TIME (`#15857` review, P2). Without it, N polls that
#: arrive at the same expiry instant each start their own whole-feed two-store
#: census — so the published cost ("once per window per worker") was false exactly
#: when it mattered, and a tenant at the store's cap paid N × a few hundred MB on
#: the serving path. A caller that finds a live claim serves the LAST verdict
#: instead of starting a second walk: the staleness it accepts is bounded by THAT
#: WALK, not by the process's life.
#: ⛔ THE ENTRY IS TIME-BOUNDED ON PURPOSE. A walk that returns, raises, or is killed
#: must not be able to pin a verdict forever — an entry older than
#: :data:`COVERAGE_CENSUS_LEASE_SECONDS` is treated as dead, so a killed walk costs
#: at most one lease, never the unbounded staleness this file exists to close.
#: ⛔ AND IT CARRIES AN OWNERSHIP TOKEN (`#15857` review round 7). Without one, the
#: END of a superseded walk popped whoever held the slot: a claim reclaimed after a
#: lease lapse (or revoked by `reset_coverage_cache`) left the ORIGINAL walker alive
#: with no entry to release, so its `finally` deleted the CURRENT owner's claim and
#: admitted a third walker — the N-walk stampede this map exists to prevent, reached
#: by the mechanism meant to prevent it. A release now only succeeds for the token
#: that claimed:
_COVERAGE_INFLIGHT: dict[tuple[str, str, str, str, str], tuple[float, int]] = {}

#: Monotonic source of the ownership tokens above. Process-local and never reused, so
#: a token identifies one CLAIM rather than one key.
_COVERAGE_CLAIM_NEXT = 0

#: How long an in-flight census CLAIM stays live (seconds).
#: ⛔ IT BOUNDS A LEASE, NOT A VERDICT (`#15857` review, P2/P1). A walk that returns,
#: raises or is KILLED must not be able to wedge a tenant, so a claim older than this
#: is reclaimable. Two orders matter and they are opposite: too short and a slow
#: walk admits a second walker (bounded at two, never N); too long and a killed walk
#: refuses every poll for that long. Deliberately longer than a typical walk and much
#: shorter than :data:`COVERAGE_VERIFIED_TTL_SECONDS`.
COVERAGE_CENSUS_LEASE_SECONDS = 120.0

#: Verdicts that may NOT be cached stickily even though they are ``verified``.
#: ⛔ ``graph_empty`` IS ONE, AND THAT IS NOT A DETAIL (`#15857` review, P1):
#: "the graph holds no `:GraphEvent` rows" is a statement about a population that
#: can GROW. On `record_read` the graph is still a write home, and during a staged
#: rung rollout a box on `graph` writes `:GraphEvent` rows with no mirror at all —
#: so the graph acquiring its first rows falsifies this verdict with NO refused
#: write anywhere to invalidate it. Cached forever, it certifies "nothing to
#: cover" over a record that has meanwhile fallen behind: the silent short page
#: this whole gate exists to refuse. It is cheap to re-measure (ONE O(1)
#: `count(e)`), so it expires with the unverified verdicts.
_COVERAGE_EXPIRING = frozenset({COVERAGE_GRAPH_EMPTY})


def reset_coverage_cache(graph: str | None = None) -> None:
    """Forget coverage verdicts — every tenant's, or ONE graph's.

    For tests, and for an operator who has just finished a backfill and does not
    want to wait out :data:`COVERAGE_TTL_SECONDS`. The backfill CLI calls it for
    the same reason. ⛔ A named ``graph`` is matched on the GRAPH NAME across every
    store (the same shape `clear_deficits` uses), because that is all the caller
    has when it is a tool rather than a projection.
    """
    with _COVERAGE_LOCK:
        global _COVERAGE_GENERATION
        _COVERAGE_GENERATION += 1
        if graph is None:
            _COVERAGE.clear()
            _COVERAGE_INFLIGHT.clear()
            return
        for key in [k for k in _COVERAGE if k[1] == graph]:
            del _COVERAGE[key]
        for key in [k for k in _COVERAGE_INFLIGHT if k[1] == graph]:
            del _COVERAGE_INFLIGHT[key]


def _invalidate_coverage_cache(graph: str) -> None:
    """The named graph's verdict is no longer trusted (`_record_deficit`)."""
    reset_coverage_cache(graph)


def _coverage_key(store_key: tuple[str, str],
                  tenant: tuple[str, str]) -> tuple[str, str, str, str, str]:
    """The cache key — the DSN's FINGERPRINT, never the DSN (#2903/#2796).

    This dict is process-global and a raw DSN is secret material, so the same
    rule `record_vector._coverage_key` follows applies here. An unresolvable DSN
    still yields a key (the empty fingerprint): the census itself will refuse.
    """
    from .record_writer import dsn_fingerprint, record_dsn

    try:
        dsn = record_dsn() or ""
    except Exception:  # noqa: BLE001, RUF100 — an unreadable DSN is "unmeasured"
        dsn = ""
    return (store_key[0], store_key[1], dsn_fingerprint(dsn) if dsn else "",
            tenant[0], tenant[1])


def _coverage_generation() -> int:
    """The invalidation counter a census captures BEFORE its walks."""
    with _COVERAGE_LOCK:
        return _COVERAGE_GENERATION


def _claim_census(key: tuple[str, str, str, str, str] | None) -> int | None:
    """Claim the in-flight slot for ``key``; the TOKEN when this caller owns it.

    ⛔ NON-BLOCKING BY DESIGN. The serving path must never WAIT on a peer's
    whole-feed walk: a follower uses the last verdict instead (see
    :data:`_COVERAGE_INFLIGHT`), which is the same staleness the window already
    accepts. A stale claim is reclaimable, so a killed walk cannot wedge a key.

    The token is what makes the OWNER identifiable: a re-claim after a lapse, or a
    revocation by :func:`reset_coverage_cache`, produces a different token, so the
    superseded walker's release cannot free the new owner's slot.
    """
    if key is None:
        return None
    global _COVERAGE_CLAIM_NEXT
    now = time.monotonic()
    with _COVERAGE_LOCK:
        held = _COVERAGE_INFLIGHT.get(key)
        if held is not None and now - held[0] <= COVERAGE_CENSUS_LEASE_SECONDS:
            return None
        _COVERAGE_CLAIM_NEXT += 1
        token = _COVERAGE_CLAIM_NEXT
        _COVERAGE_INFLIGHT[key] = (now, token)
        return token


def _release_census(key: tuple[str, str, str, str, str] | None,
                    token: int | None) -> None:
    """Release ``key`` ONLY if ``token`` is still its owner.

    ⛔ AN UNCONDITIONAL POP WAS A BUG, not a simplification (`#15857` review round
    7): the slot may have been re-claimed (lease lapse) or revoked
    (`reset_coverage_cache` deletes it and the recovering walker re-claims), and the
    first walker's late release then dropped the SECOND owner's claim — every
    completion freeing a slot it did not hold, so concurrency climbed past the
    bound this map exists to enforce.
    """
    if key is None or token is None:
        return
    with _COVERAGE_LOCK:
        held = _COVERAGE_INFLIGHT.get(key)
        if held is not None and held[1] == token:
            del _COVERAGE_INFLIGHT[key]


def _cached_coverage(key: tuple[str, str, str, str, str]) -> CoverageVerdict | None:
    now = time.monotonic()
    with _COVERAGE_LOCK:
        entry = _COVERAGE.get(key)
        held = _COVERAGE_INFLIGHT.get(key)
    if entry is None:
        return None
    checked_at, verdict = entry
    age = now - checked_at
    #: A peer is re-measuring this key right now: the last verdict is worth more
    #: than a second whole-feed walk, and its staleness ends when that walk does
    #: (or when its lease lapses, which is what keeps a dead walk from pinning it).
    measuring = (held is not None
                 and now - held[0] <= COVERAGE_CENSUS_LEASE_SECONDS)
    if not verdict.verified or verdict.verdict in _COVERAGE_EXPIRING:
        # an unverified verdict is a refusal; the expiring kind is cheap to re-take
        return verdict if measuring or age <= COVERAGE_TTL_SECONDS else None
    # ⛔ A VERIFIED VERDICT IS BOUNDED TOO (`#15857` review, P1): the graph can GROW
    # without a mirror — a peer on the `graph` rung appends and records no deficit
    # anywhere — so "verified" may not mean "for the life of this process".
    if age <= COVERAGE_VERIFIED_TTL_SECONDS:
        return verdict
    return verdict if measuring else None


def _remember_coverage(key: tuple[str, str, str, str, str],
                       verdict: CoverageVerdict,
                       generation: int | None = None) -> CoverageVerdict:
    """Cache ``verdict`` unless an invalidation landed while it was being measured.

    ⛔ THE GENERATION CHECK IS THE WHOLE POINT (`#15857` review, P2). A walk of both
    populations takes long enough for a peer thread's refused mirror write to be
    recorded and to invalidate the key; storing unconditionally would then put the
    STALE PASS back — a verified pass is re-measured only when its window
    (`COVERAGE_VERIFIED_TTL_SECONDS`) elapses — so one unlucky interleaving serves
    the new hole for that whole window with nothing else to catch it.

    The generation is COMPARED here and never STORED: once the write lands under the
    current generation, a later invalidation deletes the entry outright, so there is
    nothing for a stored counter to disambiguate.
    """
    with _COVERAGE_LOCK:
        if generation is not None and generation != _COVERAGE_GENERATION:
            return verdict
        _COVERAGE[key] = (time.monotonic(), verdict)
    return verdict


#: Coverage refusals served by THIS process, by reason. Never carries a graph
#: name (the `/health` block that publishes it is unauthenticated — the same rule
#: `_change_feed_health` states for the `#9208` stages).
_COVERAGE_REFUSALS: dict[str, int] = {}
_COVERAGE_REFUSAL_LOCK = threading.Lock()

#: The CLOSED set of reasons a refusal is counted under (`#15857`). A refusal whose
#: text is not one of these is counted as ``other`` — the published map must not be a
#: carrier for a driver message (see `_note_coverage_refusal`). Every member is a
#: verdict, not prose: an operator who needs the sentence reads the 503 detail.
_COVERAGE_REFUSAL_TOKENS = frozenset({COVERED, SHORT, NO_VERDICT,
                                      COVERAGE_GRAPH_EMPTY, COVERAGE_NOT_APPLICABLE})


def _note_coverage_refusal(reason: str) -> None:
    """Count one refusal under a **CLOSED TOKEN**, never under free text (#15857).

    ⛔ A REFUSAL'S `reason` IS NOT A KEY ON AN UNAUTHENTICATED ROUTE. The census
    builds it from the underlying exception (`the record walk failed (OperationalError:
    …)`), and a driver's message carries the STORE IDENTITY — a host:port and a user
    name — beside the counter this module promises carries "no graph names, no store
    identities". Keying on the text also grows the map without bound, one entry per
    distinct diagnostic, for the life of the worker; a caller passing such a text is
    therefore folded to a fixed token rather than published.
    """
    token = reason if reason in _COVERAGE_REFUSAL_TOKENS else "other"
    with _COVERAGE_REFUSAL_LOCK:
        _COVERAGE_REFUSALS[token] = _COVERAGE_REFUSALS.get(token, 0) + 1


def coverage_refusals() -> dict[str, Any]:
    """How many coverage refusals this process has served, and why.

    ``{"total": N, "reasons": [{"reason": ..., "count": N}, ...]}`` — the shape
    `/health`'s ``change_feed`` block publishes. Counts only: no graph names, no
    store identities, for the reason the `#9208` report states.
    """
    with _COVERAGE_REFUSAL_LOCK:
        snapshot = dict(_COVERAGE_REFUSALS)
    return {
        "total": sum(snapshot.values()),
        "reasons": [{"reason": r, "count": n} for r, n in sorted(snapshot.items())],
    }


def reset_coverage_refusals() -> None:
    """Forget the refusal counters (tests; an operator's post-repair reset)."""
    with _COVERAGE_REFUSAL_LOCK:
        _COVERAGE_REFUSALS.clear()


def _deficit_present(graph_name: str) -> bool:
    """Has THIS process recorded a mirror refusal for ``graph_name``?

    ⚠️ Process-scoped by construction, like every other reader of `_DEFICITS`: a
    PEER worker's hole is invisible here, and `compare()` — which reads the two
    populations — is the authority. This is the one place a process-local fact is
    load-bearing, and it is load-bearing in the FAIL-CLOSED direction only: it can
    add a refusal, never remove one.

    ⚠️ AND IT IS NAME-SCOPED **ACROSS STORES** (`#15857` review, note) — the one
    place this file drops the store identity that `_coverage_key` and
    `event_store.coverage_store_key` carry, because a deficit row is keyed by the
    graph NAME alone. So a refused mirror write for `tortoise` on store A makes the
    `graph_empty` arm refuse a healthy, empty `tortoise` on store B, for the life of
    the process (only `clear_deficits()` removes it). The direction is fail-closed,
    so it is a disclosed limitation rather than a defect: it can cause a refusal it
    did not need to make, never a pass it should not have given.
    """
    with _DEFICIT_LOCK:
        return any(key[0] == graph_name for key in _DEFICITS)


def record_covers(census: Mapping[str, Any]) -> bool:
    """Does this census PROVE the record covers the graph? **ONE** answer, two callers.

    ⛔ THE GATE AND THE OPERATOR'S INSTRUMENT MUST NOT DISAGREE (`#15857` review, P2).
    They did: `verify_record_coverage` accepted the RETENTION reading, while
    `tools/graphevent_cutover.py verify` exited 1 on it and `strip --execute` refused
    it — so a tenant whose graph had ever purged (the ORDINARY state of an
    established tenant: `purge_expired`/`purge_overflow` are default-armed) could be
    served by the runtime gate and never verified or stripped by the tool built to
    move it. Worse, the strip's refusal message said *"stripping would delete the
    graph's only copy of them"* while the same verdict reported **0** rows missing.

    The two accepting shapes are the gate's, not a second rule:

    * ``covered`` — the populations pair row for row; AND
    * ``short`` carrying ``record_only_rows`` — every GRAPH row is present at its own
      `seq`, the record simply also holds rows the graph's RETENTION purged
      (append-only record, purging graph). `compare()` withholds that field
      whenever anything is missing, reordered, re-typed or collapsed, so this is not
      a weaker test than ``covered`` for the question a strip asks: *is every row I
      am about to delete present in the record?*

    ⛔ AND ``type_mismatched`` DISQUALIFIES BOTH. A same-size population whose rows
    SWAP types reads ``covered`` (counts and per-type counts agree), and a re-typed
    row beside a record-only extra reads ``short + record_only_rows``; either way a
    type-filtered read serves the WRONG row, so neither may pass.
    """
    if int(census.get("type_mismatched") or 0):
        return False
    raw = census.get("verdict")
    if raw == COVERED:
        return True
    return raw == SHORT and bool(census.get("record_only_rows"))


def verify_record_coverage(proj: Any = None, *,
                           tenant: tuple[str, str] | None = None,
                           graph: Any = None,
                           force: bool = False) -> CoverageVerdict:
    """Measure (or reuse) the coverage verdict for ONE tenant.

    The verdict answers `compare()`'s question, cached per
    ``(store identity, graph name, dsn fingerprint, org, graph)``. A verified one is
    trusted for :data:`COVERAGE_VERIFIED_TTL_SECONDS` (``graph_empty`` for the
    shorter :data:`COVERAGE_TTL_SECONDS`) and a refused one for
    :data:`COVERAGE_TTL_SECONDS` — see those two constants for the falsifiers each
    window is sized against.

    THE FOUR EDGE CASES, each a verified counterexample to the naive gate:

    1. **``graph_count == 0`` with no in-process deficit** → ``graph_empty``, PASS,
       ZERO Postgres round trips (an O(1) ``count(e)`` on the graph only). This is
       a fresh tenant and a post-strip ``record_only`` one, and a literal
       ``verdict == COVERED`` check would 503 both forever: `compare([], rows)`
       answers ``NO_VERDICT`` because an empty graph is the purged/mistyped-graph
       case, not a coverage claim.
       ⛔ WITH a deficit recorded in this process it REFUSES instead: a mirror hole
       that a strip then emptied the graph over is exactly the silent short page
       this gate exists for.
       ⚠️ DISCLOSED RESIDUAL: with the graph at ZERO there is no population left
       for `compare()` to be short OF, so a hole is visible only to the process
       that emitted it. `tools/graphevent_cutover.py verify` cannot see one either
       — it reads the same two populations. The deficit map is the only evidence
       that exists for that shape, which is why it is consulted here.
    2. **``COVERED``, or ``SHORT`` carrying ``record_only_reading``** → PASS. The
       second arm is retention: the record is append-only while FalkorDB purges,
       so a purged graph is legitimately SUBSET of the record. ⛔ It does not
       soften the mirror-hole detector: the retention-MASKED shape — graph
       ``{2,3,4,5}`` against record ``{1,2,4,5}``, equal count, equal ``max_seq`` —
       does NOT carry ``record_only_reading`` (`compare()` sets it only when there
       are no missing/reordered ids and no missing type), so it is REFUSED.
    3. **One immediate retry** on ``NO_VERDICT`` or a TAIL-ONLY shortfall (the
       ``missing_only_at_tail`` field `compare()` publishes) — the live-write race.
       One retry only: a gap that survives a second read is not a race.
    4. **Never on ``graph``/``mirror``** — :data:`COVERAGE_NOT_APPLICABLE`, verified,
       without touching either store.

    An unreadable store is ``no_verdict`` and REFUSES: a census that could not run
    is not a pass.
    """
    from . import event_store

    if not reads_from_record():
        return CoverageVerdict(
            verified=True, verdict=COVERAGE_NOT_APPLICABLE,
            reason=("this process is on the "
                    f"{event_store_mode()!r} rung, which reads the GRAPH (whose "
                    "population IS the authority) — the record's coverage says "
                    "nothing about that answer, so it is not consulted"))

    g = graph if graph is not None else getattr(proj, "g", None)
    resolved = tenant if tenant is not None else resolve_tenant_for_proj(proj)
    if g is None or resolved is None:
        return CoverageVerdict(
            verified=False, verdict=NO_VERDICT,
            reason=("the coverage census cannot run: "
                    + ("no graph handle" if g is None else "no (org_id, graph_id) tenant")
                    + " — a census that could not run is not a pass"))
    store_key = event_store.coverage_store_key(proj, graph=g)
    # ⛔ AN UNCACHEABLE HANDLE IS MEASURED, NEVER CACHED UNDER A GUESS (#15857
    # review, finding 2). `None` means the handle cannot name its STORE, and a key
    # that cannot name the store is not a key: the earlier cut fell back to
    # `id(graph)`, which both missed on every fresh `select_graph(...)` handle (the
    # webhook door's) and could be REUSED by CPython after a GC — a false share, the
    # one direction that certifies a store nobody measured.
    key = _coverage_key(store_key, resolved) if store_key is not None else None
    if key is not None and not force:
        cached = _cached_coverage(key)
        if cached is not None:
            return cached

    # ⛔ ONE WALK PER TENANT AT A TIME (`#15857` review, P2). A follower does not
    # wait: the cached check above already returned the last verdict for a live
    # claim. `force` also measures when a peer owns the claim — the caller asked for
    # a fresh measurement, and it does not disturb the owner's slot.
    claimed = _claim_census(key)
    if key is not None and claimed is None and not force:
        # Close the TOCTOU window between `_cached_coverage` and `_claim_census`:
        # if two callers arrive simultaneously on an expired entry, the winner
        # just installed `_COVERAGE_INFLIGHT[key]` so the stale verdict is now
        # servable (`measuring=True`), avoiding a spurious 503 on healthy tenants.
        cached = _cached_coverage(key)
        if cached is not None:
            return cached
        # ⛔ A LIVE CLAIM AND NOTHING SERVABLE: a peer is already walking this tenant
        # and there is no verdict to hand out — the entry was just INVALIDATED (a
        # refused mirror write) or this is a cold start. Measuring anyway is exactly
        # the stampede the claim exists to prevent: N whole-feed two-store censuses
        # in one worker, each holding O(graph) at the store's cap. ⛔ THE CACHE CHECK
        # ABOVE IS NOT THE SERIALISER — it only serialises the case where an entry
        # still exists (measured: with the entry cleared, every caller walked). So
        # fail CLOSED and BOUNDED here: the refusal ends when the owner's walk does
        # (or when the lease lapses, for a walk that died).
        return CoverageVerdict(
            verified=False, verdict=NO_VERDICT,
            reason=("a coverage census for this tenant is ALREADY RUNNING in this "
                    "process and no verdict is available to reuse yet, so this "
                    "caller refused instead of starting a second whole-feed walk "
                    "(see `COVERAGE_CENSUS_LEASE_SECONDS`). Retry once it "
                    "completes"))

    #: Captured BEFORE the first read, so a verdict measured across an invalidation
    #: is never written back (`_remember_coverage` drops it).
    generation = _coverage_generation()

    def _remember(answer: CoverageVerdict) -> CoverageVerdict:
        """Cache it when the handle can name its store; otherwise just return it.

        ⛔ EVERY EXIT PATH OF THIS FUNCTION RETURNS THROUGH HERE, which is why the
        in-flight slot is released here: there is exactly one place to get it wrong.
        """
        try:
            return (_remember_coverage(key, answer, generation)
                    if key is not None else answer)
        finally:
            if claimed is not None:
                _release_census(key, claimed)

    try:
        graph_count = event_store.graph_event_count(g)
    except Exception as exc:  # noqa: BLE001, RUF100 — unreadable is a verdict
        return _remember(CoverageVerdict(
            verified=False, verdict=NO_VERDICT,
            reason=f"the :GraphEvent count could not be read ({type(exc).__name__}) "
                   "— a store that could not be read is not an empty store"))

    graph_name = str(getattr(g, "name", None) or getattr(proj, "graph_name", None) or "")
    if store_key is not None and store_key[1]:
        graph_name = store_key[1]
    if graph_count == 0:
        if _deficit_present(graph_name):
            return _remember(CoverageVerdict(
                verified=False, verdict=NO_VERDICT,
                reason=("the graph holds no :GraphEvent rows AND this process has "
                        "recorded a refused mirror write for it, so the record is "
                        "known-incomplete and an empty graph must not certify it")))
        return _remember(CoverageVerdict(
            verified=True, verdict=COVERAGE_GRAPH_EMPTY,
            reason=("the graph holds no :GraphEvent rows, so there is nothing to "
                    "cover (a fresh tenant, or a post-strip `record_only` one)")))

    org_id, graph_id = resolved
    attempt = 0
    #: ⛔ NOT named `verdict`: `test_13094_graphevent_record_home`'s key pin reads any
    #: module-level binding called `verdict` as `compare()`'s own dict and parses its
    #: VALUE as a verdict-key literal, so a second local of that name reds there
    #: (measured: it raised on this very `= None`).
    answer: CoverageVerdict | None = None
    while True:
        attempt += 1
        try:
            graph_rows, total = event_store.graph_events_for_compare(g)
        except ValueError as exc:
            # The population is above the census bound: a NAMED refusal, not a
            # partial walk.
            return _remember(CoverageVerdict(
                verified=False, verdict=NO_VERDICT, reason=str(exc)))
        except Exception as exc:  # noqa: BLE001, RUF100
            return _remember(CoverageVerdict(
                verified=False, verdict=NO_VERDICT,
                reason=(f"the graph walk failed ({type(exc).__name__}: {exc}) — "
                        "no verdict about coverage is available")))
        conn = None
        try:
            conn = open_record_for_read()
            record_rows = record_coverage_rows_iter(
                conn, org_id=org_id, graph_id=graph_id)
            census = compare(graph_rows, record_rows, graph_total=total)
        except Exception as exc:  # noqa: BLE001, RUF100
            return _remember(CoverageVerdict(
                verified=False, verdict=NO_VERDICT,
                reason=(f"the record walk failed ({type(exc).__name__}: {exc}) — "
                        "no verdict about coverage is available")))
        finally:
            if conn is not None:
                with contextlib.suppress(Exception):
                    conn.close()
        raw = census.get("verdict")
        base = dict(
            graph_rows=len(graph_rows),
            record_rows=int(census.get("record_rows") or 0),
            missing_event_ids=int(census.get("missing_event_ids") or 0),
            extra_event_ids=int(census.get("extra_event_ids") or 0),
            reordered_event_ids=int(census.get("reordered_event_ids") or 0),
            type_mismatched=int(census.get("type_mismatched") or 0),
        )
        # ⛔ COMPUTED BEFORE THE `covered` ARM, NOT AFTER IT (#15857 review, P1).
        # `compare()` checks that the graph's TYPES are each PRESENT in the record and
        # never that a given `event_id` carries the same type in both — so a same-size
        # population whose two rows SWAPPED types reads `covered` (counts agree,
        # per-type counts agree, ids and `seq`s agree). Serving that certifies a
        # type-filtered page which returns the WRONG row and a `latest_for_node(<type>)`
        # that answers "never changed". Reading the mismatch only on the retention arm
        # left that harm open one branch above it. `compare()` counts it in its own
        # single record pass and publishes `type_mismatched`; the gate READS it —
        # never re-walks the record, which it now only ever sees as a stream.
        mismatched = int(census.get("type_mismatched") or 0)
        # ⛔ ONE PREDICATE WITH THE OPERATOR'S INSTRUMENT (see `record_covers`): the
        # gate once accepted a shape the tool refused, which made a purge-matured
        # tenant un-strippable.
        covers = record_covers(census)
        if raw == COVERED and covers:
            answer = CoverageVerdict(
                verified=True, verdict=COVERED,
                reason=f"the record covers all {len(graph_rows)} graph row(s)",
                **base)
            break
        # ⛔ READ THE MACHINE-READABLE FIELD, NEVER THE TEXT KEY (#15857 review):
        # `record_only_reading` is the operator-facing instruction and is pinned to
        # exactly ONE spelling in this module (`test_13094_graphevent_record_home`
        # fails on a second, because a second spelling is how a re-publication
        # branch comes back). `record_only_rows` is set on the same branch, so its
        # presence means exactly what the text key's presence means.
        retention_reading = bool(census.get("record_only_rows"))
        if raw == SHORT and retention_reading and covers:
            answer = CoverageVerdict(
                verified=True, verdict=SHORT,
                reason=("every graph row is present at its own `seq` AND at its own "
                        "`type`; the record's extra rows are the RETENTION reading "
                        "`compare()` publishes (`record_only_reading`) — nothing is "
                        "missing"),
                **base)
            break
        retryable = raw == NO_VERDICT or (
            raw == SHORT and not mismatched
            and bool(census.get("missing_only_at_tail")))
        if retryable and attempt < 2:
            continue
        answer = CoverageVerdict(
            verified=False, verdict=str(raw),
            reason=(
                (f"{mismatched} event_id(s) sit at the SAME `seq` but a "
                 "DIFFERENT `type` in the two populations (`compare()` does not "
                 "compare per-row types, so a type-filtered page would serve the "
                 "WRONG row — or a short one — and `latest_for_node(<that type>)` "
                 "would answer 'never changed')")
                if mismatched else
                f"{census.get('reason')}"
                + (" (retried once: the shortfall is not a live-write race)"
                   if raw == SHORT else "")),
            **base)
        break
    return _remember(answer)


def require_record_coverage(proj: Any = None, *,
                            tenant: tuple[str, str] | None = None,
                            graph: Any = None) -> CoverageVerdict:
    """The gate every record-reading door calls before it serves a row.

    Raises :class:`event_store.RecordCoverageRefused` (a ``ChangeFeedDegraded``,
    so ``GET /v1/events`` answers **503** — see that class for why it is a
    subclass and not the ``#9208`` latch) when the record does not provably cover
    the graph. Returns the verdict otherwise, so a caller that wants the counts
    (``_change_feed_health``) has them without a second measurement.

    ⛔ CALLED ON THE SERVING PATH, so a verified tenant costs ONE dict lookup
    between censuses: a verified verdict is re-taken once per
    :data:`COVERAGE_VERIFIED_TTL_SECONDS` (a `graph_empty` one once per the SHORTER
    :data:`COVERAGE_TTL_SECONDS`, because a count re-takes it), and a refused one
    once per :data:`COVERAGE_TTL_SECONDS`.

    The refusal message carries the populations, the diagnosis and the remedy —
    an operator reading a 503 has no way to ask a follow-up question.
    """
    from .event_store import RecordCoverageRefused

    answer = verify_record_coverage(proj, tenant=tenant, graph=graph)
    if answer.verified:
        return answer
    reason = answer.reason
    _note_coverage_refusal(answer.verdict)
    # ⛔ THE REMEDY IS BRANCHED BY VERDICT (`#15857` review, P2). `backfill` repairs
    # exactly one shape — a graph row whose `event_id` the record does not hold. A
    # REORDERED id, a same-`seq` TYPE swap and an unorderable coordinate are all
    # rows the record DOES hold, so `backfill` writes ZERO rows, the post-census
    # returns the same refusal, and the 503 would name a remedy that can never clear
    # it while promising it self-clears in 30s. Those three need reconciliation by
    # an operator, and saying so is the whole job of this message.
    unreconcilable = bool(answer.reordered_event_ids or answer.type_mismatched)
    if answer.verdict == NO_VERDICT:
        # ⛔ A NO_VERDICT IS NOT A SHORTFALL, so a backfill is not its remedy: the
        # census either could not read a population, or the coordinates disagree
        # (an unorderable `seq`), or the record is EMPTY beside a non-empty graph —
        # the last being an org/graph-id or arming question. Naming a backfill here
        # sent an operator to write rows for a problem the writes cannot fix.
        remedy = (
            "Remedy: NONE of these is a backfill — no verdict was produced, and "
            "the reason above names what could not be measured (an unreadable "
            "store, an unorderable `seq`, or a record that is EMPTY beside a "
            "non-empty graph, which is an org/graph-id or arming question rather "
            "than a shortfall). Verify the tenant and connectivity first "
            "(`python -m tools.graphevent_cutover verify`) (#15857)")
    elif unreconcilable:
        remedy = (
            "Remedy: this is NOT a backfill shape — the record holds every "
            "`event_id` the graph does, and the populations disagree about a "
            "coordinate or a `type` (a restored/replayed record, or hand-written "
            "rows). Reconcile the rows named above by hand; `backfill` writes "
            "nothing for them, so it will not clear this (#15857)")
    else:
        remedy = (
            "Remedy: backfill with `python -m tools.graphevent_cutover backfill` "
            "(preview by default), then `verify`; this refusal self-clears within "
            f"{COVERAGE_TTL_SECONDS:.0f}s of the record catching up, with no "
            "restart (#15857)")
    raise RecordCoverageRefused(
        "the change feed's RECORD does not provably cover this graph, so no page "
        f"can be served from it (mode {event_store_mode()!r}; census verdict "
        f"{answer.verdict!r}): {reason}. Graph rows {answer.graph_rows}, record "
        f"rows {answer.record_rows}; {answer.missing_event_ids} event_id(s) the "
        f"graph holds are absent from the record, {answer.extra_event_ids} the "
        f"record holds are absent from the graph, {answer.reordered_event_ids} "
        "sit at a different `seq`. Serving through this would advance every "
        "subscriber's cursor past events the new home never received — the silent "
        f"subscriber gap #4653/#8447 refuse. {remedy}")
