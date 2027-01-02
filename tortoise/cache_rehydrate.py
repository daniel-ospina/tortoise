"""Automatic cache replacing — admission-controlled re-hydration into FalkorDB (#16698).

`STORAGE-ARCHITECTURE.md` §2.0 / §3 and `SEARCH-ARCHITECTURE.md` §7 make
FalkorDB a derived hot cache of the authoritative Record Postgres
(`derived = replay(journal)`). Bounded-cache eviction
(`TORTOISE_PROJECTION_EVICTION_ARMED=1`) removes cold nodes from that cache,
and this module is its paired half: **a walk materialises its seeds first** —
a node the cache cannot see is written back (seed + closed 1-hop closure) from
the record before the graph is traversed, and a hot faulted-in search hit is
promoted asynchronously once admission control admits it.

Three properties are enforced rather than promised:

* **Bounded admission.** General read misses are admitted only after
  `>= 2` touches inside the window (`TORTOISE_REHYDRATE_MIN_TOUCHES`), while an
  explicit graph-walk seed miss promotes immediately; every promotion stamps a
  cooldown (`TORTOISE_REHYDRATE_COOLDOWN_S`) so repeated misses cannot thrash.
* **Bounded closure.** At most `TORTOISE_REHYDRATE_MAX_NEIGHBORS` incident
  relations are materialised per seed; a fan-out past the bound is truncated
  cleanly and reported (`RehydrateResult.truncated`).
* **Cache-only writes.** The record is read inside a read-only, tenant-scoped
  transaction and is NEVER written; the JSONL journal is NEVER appended. The
  only writes are `cache_projection.project_records(proj.g, plan)` inside
  `projection._replay_write_scope()` and — for materialised `:Point`s — the
  paired EP baseline re-derivation `_hydrate_rebuilt_point_baselines`, i.e.
  derived state recomputed from its authoritative source (`#13990` C11 parity
  boundary). Seed initiation is gated on `ENTITY_UNION_LABELS` (`Point`,
  `Object`, `Subject`), while the bounded 1-hop neighbour closure materialises
  connected neighbours across any label in `cache_projection.NODE_TABLES`.
"""
from __future__ import annotations

import contextlib
import logging
import math
import os
import threading
import time
from collections import OrderedDict
from collections.abc import Iterable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any

from .env_truthy import FALSY, TRUTHY

_logger = logging.getLogger(__name__)

#: Module-local monotonic clock — tests patch this binding instead of the
#: process-global `time.monotonic` attribute.
_monotonic = time.monotonic

#: Explicit arming flag. When unset/blank the default follows the pair it
#: exists to pair: residency armed AND projection eviction armed.
REHYDRATE_ENV = "TORTOISE_CACHE_REHYDRATE"
REHYDRATE_MIN_TOUCHES_ENV = "TORTOISE_REHYDRATE_MIN_TOUCHES"
REHYDRATE_WINDOW_S_ENV = "TORTOISE_REHYDRATE_WINDOW_S"
REHYDRATE_COOLDOWN_S_ENV = "TORTOISE_REHYDRATE_COOLDOWN_S"
REHYDRATE_MAX_NEIGHBORS_ENV = "TORTOISE_REHYDRATE_MAX_NEIGHBORS"
REHYDRATE_TIMEOUT_S_ENV = "TORTOISE_REHYDRATE_TIMEOUT_S"
REHYDRATE_RESIDENT_TTL_S_ENV = "TORTOISE_REHYDRATE_RESIDENT_TTL_S"

_DEFAULT_MIN_TOUCHES = 2
_DEFAULT_WINDOW_S = 3600.0
_DEFAULT_COOLDOWN_S = 60.0
_DEFAULT_MAX_NEIGHBORS = 50
_DEFAULT_TIMEOUT_S = 1.5
_DEFAULT_RESIDENT_TTL_S = 3600.0

#: Bounded admission state: never grows without limit under scan traffic.
_MAX_TRACKED_KEYS = 4096
#: Bounded known-resident cache (process-local, TTL-bounded LRU).
_MAX_RESIDENT_KEYS = 16384
#: Bounded background backlog: excess promotions are dropped, not queued.
_MAX_PENDING = 256

_COUNTER_NAMES: tuple[str, ...] = (
    "skipped_over_budget",
    "attempts",
    "hydrated",
    "skipped_disabled",
    "skipped_cooldown",
    "skipped_admission",
    "skipped_resident",
    "skipped_unserved_label",
    "not_found",
    "errors",
    "truncated",
)
_COUNTS: dict[str, int] = {name: 0 for name in _COUNTER_NAMES}
_COUNTS_LOCK = threading.Lock()


def _count(name: str, delta: int = 1) -> None:
    with _COUNTS_LOCK:
        _COUNTS[name] = _COUNTS.get(name, 0) + int(delta)


def rehydrate_counts() -> dict[str, int]:
    """A copy of the process's re-hydration counters."""
    with _COUNTS_LOCK:
        return dict(_COUNTS)


def reset_rehydrate_counts() -> None:
    """Zero the counters — for a test, or for a meter that reports deltas."""
    with _COUNTS_LOCK:
        for name in _COUNTER_NAMES:
            _COUNTS[name] = 0


def enabled() -> bool:
    """Is automatic cache replacing armed? Never raises.

    Explicit values of `TORTOISE_CACHE_REHYDRATE` win in both directions; an
    unset/blank (or unrecognised) value follows the pair this feature exists to
    pair: residency armed AND projection eviction armed.
    """
    try:
        raw = os.environ.get(REHYDRATE_ENV)
        if raw is not None:
            token = str(raw).strip().lower()
            if token in TRUTHY:
                return True
            if token in FALSY:
                return False
        from . import projection_eviction
        from .residency import residency_enabled

        return bool(residency_enabled() and projection_eviction.eviction_armed())
    except Exception:  # noqa: BLE001, RUF100 — a broken install must not arm anything
        return False


def _env_int(name: str, default: int, *, minimum: int = 0) -> int:
    raw = os.environ.get(name)
    if raw is None or str(raw).strip() == "":
        return default
    try:
        number = float(str(raw).strip())
        if not math.isfinite(number):
            _logger.warning(
                "cache_rehydrate: %s=%r is not finite — using %s",
                name, raw, default)
            return default
        value = int(number)
    except (TypeError, ValueError, OverflowError):
        _logger.warning("cache_rehydrate: %s=%r is not a number — using %s",
                        name, raw, default)
        return default
    if value < minimum:
        _logger.warning("cache_rehydrate: %s=%r is below %s — using %s",
                        name, raw, minimum, default)
        return default
    return value


def _env_seconds(name: str, default: float, *, positive: bool = False) -> float:
    raw = os.environ.get(name)
    if raw is None or str(raw).strip() == "":
        return default
    try:
        value = float(str(raw).strip())
    except (TypeError, ValueError, OverflowError):
        _logger.warning("cache_rehydrate: %s=%r is not a number — using %s s",
                        name, raw, default)
        return default
    if not math.isfinite(value) or value < 0 or (positive and value <= 0):
        _logger.warning("cache_rehydrate: %s=%r is not usable — using %s s",
                        name, raw, default)
        return default
    return value


def min_touches_config() -> int:
    return _env_int(REHYDRATE_MIN_TOUCHES_ENV, _DEFAULT_MIN_TOUCHES, minimum=1)


def window_seconds() -> float:
    # A zero window makes `min_touches >= 2` unreachable (every prior touch is
    # pruned), so a non-positive value falls back to the default window.
    return _env_seconds(REHYDRATE_WINDOW_S_ENV, _DEFAULT_WINDOW_S,
                        positive=True)


def cooldown_seconds() -> float:
    return _env_seconds(REHYDRATE_COOLDOWN_S_ENV, _DEFAULT_COOLDOWN_S)


def max_neighbors_config() -> int:
    return _env_int(REHYDRATE_MAX_NEIGHBORS_ENV, _DEFAULT_MAX_NEIGHBORS)


def timeout_seconds() -> float:
    return _env_seconds(REHYDRATE_TIMEOUT_S_ENV, _DEFAULT_TIMEOUT_S)


def resident_ttl_seconds() -> float:
    return _env_seconds(REHYDRATE_RESIDENT_TTL_S_ENV, _DEFAULT_RESIDENT_TTL_S)


@dataclass(frozen=True)
class RehydrateResult:
    """What one closure re-materialisation did."""

    hydrated: bool
    nodes_written: int = 0
    relations_written: int = 0
    truncated: bool = False
    reason: str = ""


# ── Admission control & deduplication ──────────────────────────────────────


@dataclass
class _AdmissionEntry:
    touches: list[float]
    promoted_at: float | None = None


_ADMISSION_LOCK = threading.RLock()
_ADMISSION: OrderedDict[tuple[str, str, str, str], _AdmissionEntry] = OrderedDict()


def _target_scope(db_uri: str | None, db_path: str | None,
                  sdk_ref: Any) -> str:
    """Identify the backing store so request-scoped SDKs share residency state."""
    if db_uri is not None:
        return f"uri:{db_uri}"
    if db_path is not None and db_path != ":memory:":
        return f"path:{os.path.abspath(db_path)}"
    return f"mem:{id(sdk_ref)}"


_RESIDENT_LOCK = threading.RLock()
_KNOWN_RESIDENT: OrderedDict[tuple[str, str, str, str], float] = OrderedDict()


def _is_known_resident(target_scope: str, graph_name: str, label: str,
                       key: str) -> bool:
    try:
        if resident_ttl_seconds() <= 0:
            return False
        coord = (str(target_scope), str(graph_name), str(label), str(key))
        with _RESIDENT_LOCK:
            stamped = _KNOWN_RESIDENT.get(coord)
            if stamped is None:
                return False
            if _monotonic() - stamped >= resident_ttl_seconds():
                _KNOWN_RESIDENT.pop(coord, None)
                return False
            _KNOWN_RESIDENT.move_to_end(coord)
            return True
    except Exception:  # noqa: BLE001, RUF100 — never break a read
        return False


def _mark_known_resident(target_scope: str, graph_name: str, label: str,
                         key: str) -> None:
    try:
        if resident_ttl_seconds() <= 0:
            return
        coord = (str(target_scope), str(graph_name), str(label), str(key))
        with _RESIDENT_LOCK:
            _KNOWN_RESIDENT[coord] = _monotonic()
            _KNOWN_RESIDENT.move_to_end(coord)
            while len(_KNOWN_RESIDENT) > _MAX_RESIDENT_KEYS:
                _KNOWN_RESIDENT.popitem(last=False)
    except Exception:  # noqa: BLE001, RUF100 — never break a read
        return


def _clear_known_resident_coord(target_scope: str, graph_name: str,
                                label: str, key: str) -> None:
    try:
        coord = (str(target_scope), str(graph_name), str(label), str(key))
        with _RESIDENT_LOCK:
            _KNOWN_RESIDENT.pop(coord, None)
    except Exception:  # noqa: BLE001, RUF100
        return


def mark_resident(sdk: Any, *, label: str, key: str) -> None:
    """Record a materialised coordinate as known-resident. Never raises."""
    try:
        if not isinstance(label, str) or not isinstance(key, str) or not key:
            return
        db_uri, db_path, resolved_graph_name = _snapshot_projection_target(sdk)
        scope = _target_scope(db_uri, db_path, sdk)
        _mark_known_resident(scope, resolved_graph_name, label, key)
    except Exception:  # noqa: BLE001, RUF100
        return


def forget_resident(graph_name: str | None,
                    keys: Iterable[str] | None = None) -> int:
    """Drop known-resident entries for a graph (optionally named keys)."""
    try:
        if not isinstance(graph_name, str) or not graph_name:
            return 0
        graph_name = str(graph_name)
        key_set = None
        if keys is not None:
            key_set = {str(k) for k in keys
                       if isinstance(k, str) and k}
        removed = 0
        with _RESIDENT_LOCK:
            coords = list(_KNOWN_RESIDENT)
            for coord in coords:
                if coord[1] != graph_name:
                    continue
                if key_set is not None and coord[3] not in key_set:
                    continue
                _KNOWN_RESIDENT.pop(coord, None)
                removed += 1
        return removed
    except Exception:  # noqa: BLE001, RUF100
        return 0


def reset_admission_state() -> None:
    """Clear the bounded admission window — for a test."""
    with _ADMISSION_LOCK:
        _ADMISSION.clear()
    with _RESIDENT_LOCK:
        _KNOWN_RESIDENT.clear()


def record_touch_and_should_admit(org_id: str, graph_id: str, label: str,
                                  key: str, *, immediate: bool = False,
                                  now: float | None = None) -> bool:
    """Record one touch for a node miss and decide whether to promote it.

    A coordinate inside `cooldown_s` of its last promotion is refused (the
    cooldown is checked before either arm, so `immediate` cannot bypass it).
    `immediate=True` (an explicit graph-walk seed miss) promotes at once;
    otherwise touches inside `window_s` accumulate until `min_touches` is met.
    """
    moment = time.time() if now is None else float(now)
    window = window_seconds()
    cooldown = cooldown_seconds()
    threshold = max(1, min_touches_config())
    coord = (str(org_id), str(graph_id), str(label), str(key))
    with _ADMISSION_LOCK:
        entry = _ADMISSION.get(coord)
        if entry is None:
            entry = _AdmissionEntry(touches=[])
            _ADMISSION[coord] = entry
            while len(_ADMISSION) > _MAX_TRACKED_KEYS:
                _ADMISSION.popitem(last=False)
        else:
            _ADMISSION.move_to_end(coord)
        if entry.promoted_at is not None and (moment - entry.promoted_at) < cooldown:
            with contextlib.suppress(Exception):
                _count("skipped_cooldown")
            return False
        if immediate:
            entry.promoted_at = moment
            entry.touches.clear()
            return True
        entry.touches.append(moment)
        cutoff = moment - window
        entry.touches = [t for t in entry.touches if t >= cutoff]
        if len(entry.touches) >= threshold:
            entry.promoted_at = moment
            entry.touches.clear()
            return True
        with contextlib.suppress(Exception):
            _count("skipped_admission")
        return False


# ── Record read + cache-only projection ────────────────────────────────────


def _fold_lifecycle_nodes(cur: Any, *, org_id: str, graph_id: str, label: str,
                          nodes: list[Any]) -> list[Any]:
    """Apply the record's event-stream lifecycle fold to a batch of nodes.

    Mirrors `record_serve.read_nodes_batch` (same `_lifecycle_events` stream,
    same Object carrier-population guard) so a rehydrated node carries the same
    lifecycle value a rebuild would materialise.
    """
    from .cache_projection import (
        EVENT_STREAM_FOLDS,
        _lifecycle_events,
        apply_event_stream_folds,
    )
    from .record_serve import carrier_population_nodes

    if label not in EVENT_STREAM_FOLDS or not nodes:
        return nodes
    targets: list[str] = []
    target_ids: list[str] = []
    for node in nodes:
        name = node.props.get("name")
        if isinstance(name, str) and name:
            targets.append(name)
        for coord in (node.key, str(node.key), node.props.get("id")):
            if isinstance(coord, str) and coord:
                target_ids.append(coord)
    events = _lifecycle_events(cur, org_id=org_id, graph_id=graph_id,
                               targets=targets, target_ids=target_ids)
    fold_nodes = tuple(nodes)
    if label == "Object":
        fold_nodes = carrier_population_nodes(
            cur, org_id=org_id, graph_id=graph_id, label=label,
            nodes=fold_nodes, events=events)
    folded_by_key = {n.key: n for n in apply_event_stream_folds(fold_nodes, events)}
    return [folded_by_key.get(node.key, node) for node in nodes]


def _read_seed_row(cur: Any, *, org_id: str, graph_id: str, table: str,
                   key: str) -> dict[str, Any] | None:
    """Read the anchored seed row under the #10017 graph-tier predicate.

    Mirrors `cache_projection.read_record_view` (`#10017 R2`): a
    `cache_tier = 'record_only'` row is deliberately outside the graph cache,
    so promoting it here would re-create episodic turn nodes the journal
    rebuild correctly skips. The predicate is spelled `= 'graph'` so the
    query can use the partial index `idx_point_graph_tier`; the Python check
    below is defense-in-depth for a cursor that ignores the SQL filter.
    """
    from .cache_projection import _rows
    from .record_projection import GRAPH_TIER
    from .record_serve import NODE_KEY_COLUMN, AnchorDidNotBind

    tier = " AND cache_tier = 'graph'" if table == "point" else ""
    rows = _rows(
        cur,
        f"SELECT * FROM public.{table} "
        f"WHERE org_id = %s AND graph_id = %s AND {NODE_KEY_COLUMN} = %s"
        f"{tier} LIMIT 2",
        (org_id, graph_id, key),
    )
    if len(rows) > 1:
        raise AnchorDidNotBind(
            f"{table}: the coordinate {key!r} matched more than one row — the "
            "anchor did not restrict")
    if not rows:
        return None
    row = rows[0]
    if (table == "point" and "cache_tier" in row
            and row["cache_tier"] != GRAPH_TIER):
        return None
    return dict(row)


def _fetch_nodes_by_label(cur: Any, *, org_id: str, graph_id: str,
                          label: str, keys: Iterable[str],
                          apply_folds: bool = True) -> list[Any]:
    """Batch-fetch nodes for one label with the `read_nodes_batch` SQL shape."""
    from .cache_projection import (
        NODE_TABLES,
        UnprojectableRecord,
        _rows,
        node_from_row,
    )
    from .record_projection import GRAPH_TIER
    from .record_serve import NODE_KEY_COLUMN, AnchorDidNotBind

    unique = sorted({k for k in keys if isinstance(k, str) and k})
    if not unique:
        return []
    table = NODE_TABLES.get(label)
    if table is None:
        return []
    # #10017 R2: only graph-tier point rows belong in the cache; the predicate
    # also lets PostgreSQL serve the partial index `idx_point_graph_tier`.
    tier = " AND cache_tier = 'graph'" if table == "point" else ""
    rows = _rows(
        cur,
        f"SELECT * FROM public.{table} "
        f"WHERE org_id = %s AND graph_id = %s AND node_key = ANY(%s){tier}",
        (org_id, graph_id, unique),
    )
    built = []
    seen: set[str] = set()
    seen_raw: set[str] = set()
    for row in rows:
        raw_key = row.get(NODE_KEY_COLUMN)
        raw_norm = raw_key if isinstance(raw_key, str) and raw_key else None
        if raw_norm is not None:
            if raw_norm in seen_raw:
                raise AnchorDidNotBind(
                    f"{table}: the coordinate {raw_norm!r} matched more than "
                    "one row — the anchor did not restrict")
            seen_raw.add(raw_norm)
        # Defense-in-depth: never materialise a record_only point even if the
        # cursor ignored the SQL tier filter.
        if (table == "point" and "cache_tier" in row
                and row["cache_tier"] != GRAPH_TIER):
            continue
        try:
            node = node_from_row(label, row)
        except UnprojectableRecord as exc:
            _logger.debug("cache_rehydrate: skipping unprojectable %s row: %s",
                          label, exc)
            continue
        key = raw_norm if raw_norm is not None else str(node.key)
        node_key = str(node.key)
        if key in seen or node_key in seen:
            raise AnchorDidNotBind(
                f"{table}: the coordinate {key!r} matched more than one row — "
                "the anchor did not restrict")
        seen.add(key)
        seen.add(node_key)
        built.append(node)
    if apply_folds:
        return _fold_lifecycle_nodes(cur, org_id=org_id, graph_id=graph_id,
                                     label=label, nodes=built)
    return built


def _read_incident_relations(cur: Any, *, org_id: str, graph_id: str,
                             label: str, key: str, limit: int) -> list[dict[str, Any]]:
    """Incident relation rows for `(label, key)`, bounded to `limit`.

    Excludes `Concept` endpoints and `record_only` Point endpoints BEFORE
    `LIMIT %s` (#10017 R2), so episodic turn relations neither enter the
    cache nor exhaust `max_neighbors` / trigger a false truncation. The
    `EXISTS` subqueries are PK-indexed on `point` rather than scanning it.
    """
    from .cache_projection import RELATION_TABLE, _rows

    return _rows(
        cur,
        f"SELECT r.* FROM public.{RELATION_TABLE} r "
        "WHERE r.org_id = %s AND r.graph_id = %s "
        "AND ((r.src_label = %s AND r.src_key = %s) OR "
        "     (r.tgt_label = %s AND r.tgt_key = %s)) "
        "AND r.src_label <> 'Concept' AND r.tgt_label <> 'Concept' "
        "AND NOT (r.src_label = 'Point' AND EXISTS ("
        "  SELECT 1 FROM public.point p "
        "  WHERE p.org_id = r.org_id AND p.graph_id = r.graph_id "
        "    AND p.node_key = r.src_key AND p.cache_tier <> 'graph'"
        ")) "
        "AND NOT (r.tgt_label = 'Point' AND EXISTS ("
        "  SELECT 1 FROM public.point p "
        "  WHERE p.org_id = r.org_id AND p.graph_id = r.graph_id "
        "    AND p.node_key = r.tgt_key AND p.cache_tier <> 'graph'"
        ")) "
        "LIMIT %s",
        (org_id, graph_id, label, key, label, key, int(limit)),
    )


def _tighten_statement_timeout(cur: Any, deadline: float,
                               ceiling_ms: int) -> bool:
    """Tighten the transaction-local statement timeout to the remaining budget.

    Returns False when the wall-time deadline has already elapsed; otherwise
    sets the remaining budget (clamped to the caller's ceiling) and returns
    True so the next Postgres read stage cannot outlive the overall budget.
    """
    remaining_ms = round((deadline - _monotonic()) * 1000)
    if remaining_ms <= 0:
        return False
    bound_ms = max(1, min(ceiling_ms, remaining_ms))
    cur.execute("SELECT set_config('statement_timeout', %s, true)",
                (str(bound_ms),))
    return True


def _omit_graph_embedding(node: Any) -> Any:
    """Drop the graph copies of stored vectors from a rehydrated node view.

    The verbatim marker describes a value, so it is removed with the vector and
    the drop is recorded on the view (`#11747`), otherwise `node_statement`
    would re-assert a storage form for a withheld value.
    """
    from dataclasses import replace

    from .stored_form import STORED_VECTOR_PROPS, VERBATIM_MARKER

    removed = sorted(p for p in STORED_VECTOR_PROPS if p in node.props)
    if not removed:
        return node
    props = {k: v for k, v in node.props.items() if k not in STORED_VECTOR_PROPS}
    props.pop(VERBATIM_MARKER, None)
    dropped = dict(node.dropped_vectors)
    for prop in removed:
        dropped[prop] = (
            "record coverage verified for this label — the graph copy is "
            "retired (#13629/#13971)")
    return replace(node, props=props, dropped_vectors=dropped)


def _retired_graph_vector_labels(nodes: list[Any], *, org_id: str,
                                 graph_id: str) -> set[str]:
    """Labels whose graph copy the MEASURED write gate says is redundant.

    One ask per label over every entity_type that addresses it (`:Source` is
    both `document` and `source`, `:Point` is `point` and `operator`), using
    this door's own tenant scope. Fail-closed: an unreadable gate keeps the
    vector (`#13629`/`#13971`).
    """
    try:
        from .record_vector import mirror_required
        from .security import ENTITY_TYPE_LABELS
        from .stored_form import STORED_VECTOR_PROPS
    except Exception:  # noqa: BLE001, RUF100 — unknown keeps the graph copy
        return set()

    types_by_label: dict[str, list[str]] = {}
    for entity_type, entity_label in ENTITY_TYPE_LABELS.items():
        types_by_label.setdefault(entity_label, []).append(entity_type)
    retired: set[str] = set()
    for node_label in {
        n.label for n in nodes
        if any(p in n.props for p in STORED_VECTOR_PROPS)
    }:
        types = types_by_label.get(node_label)
        if not types:
            continue
        try:
            if all(not mirror_required(t, scope=(org_id, graph_id))
                   for t in types):
                retired.add(node_label)
        except Exception:  # noqa: BLE001, RUF100 — unknown keeps the graph copy
            continue
    return retired


def _org_over_rehydration_budget(org_id: str) -> bool:
    try:
        from .allowance_gate import peek_org_graph_storage_headroom
        from .graph_storage import peek_org_live_storage

        headroom = peek_org_graph_storage_headroom(org_id)
        if headroom is None:
            return False
        _, warn_at, hard_stop, used = headroom
        live, _ = peek_org_live_storage(org_id)
        if live is not None and live.ok and math.isfinite(live.total_mb):
            used = live.total_mb
        return used >= warn_at or used >= hard_stop
    except Exception:
        return False


#: Relations whose live writers stamp ``idx`` and may legitimately mint parallel
#: edges between the same endpoints (operator slots). Every other relationship is
#: minted BARE by its live writer while ``public.relation`` stores ``idx=0`` — so
#: an idx-keyed MERGE would create a parallel twin beside a resident bare edge
#: (#18001 review: CONTAINS, direct IMPL/NAND, mitigated_by, CORRECTS …).
#: ``IMPL``/``NAND``/``hasPart`` are idx-keyed ONLY when the source endpoint is
#: the operator Point; a mitigation's ``(m)-[:IMPL]->(op)`` is bare and has the
#: operator as target. ``INPUT`` is idx-keyed when the target is the operator.
_IDX_KEYED_OPERATOR_RELS = frozenset({"IMPL", "NAND", "hasPart", "INPUT"})


@dataclass(frozen=True)
class ClosureRead:
    """Read-only record closure for one node (#18001 preview parity)."""

    ok: bool
    reason: str = ""
    nodes: tuple[Any, ...] = ()
    relations: tuple[Any, ...] = ()
    truncated: bool = False


def read_node_closure(*, org_id: str, graph_id: str, label: str,
                      key: str, max_neighbors: int | None = None,
                      timeout_s: float | None = None, conn: Any = None,
                      enforce_budget: bool = True,
                      count_metrics: bool = False) -> ClosureRead:
    """Read a node's seed + closed 1-hop closure from the record WITHOUT writing.

    Shared by :func:`hydrate_node_closure` (which then projects the closure)
    and the supersede dry-run preview (#18001), so truncation/failure checks and
    the record edge set come from the same reader as the write repair.
    """
    from .cache_projection import (
        NODE_TABLES,
        UnprojectableRecord,
        node_from_row,
        relation_from_row,
    )
    from .record_serve import ENTITY_UNION_LABELS

    def _bump(name: str) -> None:
        if count_metrics:
            _count(name)

    _bump("attempts")
    if enforce_budget and _org_over_rehydration_budget(org_id):
        _bump("skipped_over_budget")
        return ClosureRead(False, reason="over_budget")
    if label not in ENTITY_UNION_LABELS:
        _bump("skipped_unserved_label")
        return ClosureRead(False, reason="unserved_label")
    if not isinstance(key, str) or not key:
        _bump("not_found")
        return ClosureRead(False, reason="not_found")
    table = NODE_TABLES.get(label)
    if table is None:
        _bump("skipped_unserved_label")
        return ClosureRead(False, reason="unserved_label")

    eff_max = (max_neighbors_config() if max_neighbors is None
               else max_neighbors)
    try:
        eff_max = max(0, int(eff_max))
    except (TypeError, ValueError):
        eff_max = _DEFAULT_MAX_NEIGHBORS
    eff_timeout = (timeout_seconds() if timeout_s is None else timeout_s)
    try:
        timeout_seconds_value = float(eff_timeout)
    except (TypeError, ValueError, OverflowError):
        timeout_seconds_value = _DEFAULT_TIMEOUT_S
    if not math.isfinite(timeout_seconds_value) or timeout_seconds_value <= 0:
        timeout_seconds_value = _DEFAULT_TIMEOUT_S
    timeout_ms = max(1, round(timeout_seconds_value * 1000))
    deadline = _monotonic() + timeout_seconds_value

    from .record_projection import scope_connection

    owns_conn = False
    nodes_by_coord: dict[tuple[str, str], Any] = {}
    relations: list[Any] = []
    truncated = False
    try:
        if conn is None:
            from .record_serve import open_record
            conn = open_record(statement_timeout_ms=timeout_ms,
                               consistent_read=True)
            owns_conn = True
        cur = scope_connection(conn, org_id)
        if not _tighten_statement_timeout(cur, deadline, timeout_ms):
            _bump("errors")
            return ClosureRead(False, reason="timeout")
        row = _read_seed_row(cur, org_id=org_id, graph_id=graph_id,
                             table=table, key=key)
        if row is None:
            _bump("not_found")
            return ClosureRead(False, reason="not_found")
        try:
            seed_node = node_from_row(label, row)
        except UnprojectableRecord as exc:
            _logger.debug("cache_rehydrate: seed %s %r unprojectable: %s",
                          label, key, exc)
            _bump("errors")
            return ClosureRead(False, reason="unprojectable")
        nodes_by_coord[(seed_node.label, seed_node.key)] = seed_node

        if not _tighten_statement_timeout(cur, deadline, timeout_ms):
            _bump("errors")
            return ClosureRead(False, reason="timeout")
        rel_rows = _read_incident_relations(
            cur, org_id=org_id, graph_id=graph_id, label=label, key=key,
            limit=eff_max + 1)
        truncated = len(rel_rows) > eff_max
        if truncated:
            _bump("truncated")
        rel_rows = rel_rows[:eff_max]
        for rel_row in rel_rows:
            try:
                relations.append(relation_from_row(rel_row))
            except UnprojectableRecord as exc:
                _logger.debug("cache_rehydrate: skipping unprojectable relation "
                              "row: %s", exc)

        seed_coord = (seed_node.label, seed_node.key)
        neighbours: dict[str, set[str]] = {}
        for rel in relations:
            for coord in ((rel.src_label, rel.src_key),
                          (rel.tgt_label, rel.tgt_key)):
                if coord == seed_coord or coord[0] not in NODE_TABLES:
                    continue
                neighbours.setdefault(coord[0], set()).add(coord[1])
        for n_label, n_keys in neighbours.items():
            if not _tighten_statement_timeout(cur, deadline, timeout_ms):
                _bump("errors")
                return ClosureRead(False, reason="timeout")
            raw_fetched = _fetch_nodes_by_label(
                cur, org_id=org_id, graph_id=graph_id, label=n_label,
                keys=n_keys, apply_folds=False)
            for node in raw_fetched:
                nodes_by_coord[(node.label, node.key)] = node
        by_label: dict[str, list[Any]] = {}
        for node in nodes_by_coord.values():
            by_label.setdefault(node.label, []).append(node)
        for n_label, group in by_label.items():
            if not _tighten_statement_timeout(cur, deadline, timeout_ms):
                _bump("errors")
                return ClosureRead(False, reason="timeout")
            for node in _fold_lifecycle_nodes(
                    cur, org_id=org_id, graph_id=graph_id, label=n_label,
                    nodes=group):
                nodes_by_coord[(node.label, node.key)] = node
    except Exception as exc:  # noqa: BLE001, RUF100 — a repair must never crash a read
        _logger.debug("cache_rehydrate: record closure read failed for %s %r: %s",
                      label, key, exc)
        _bump("errors")
        return ClosureRead(False, reason="error")
    finally:
        if owns_conn and conn is not None:
            with contextlib.suppress(Exception):
                conn.close()

    filtered_relations = tuple(
        rel for rel in relations
        if (rel.src_label, rel.src_key) in nodes_by_coord
        and (rel.tgt_label, rel.tgt_key) in nodes_by_coord
    )
    written_nodes = tuple(nodes_by_coord.values())
    if not written_nodes:
        _bump("not_found")
        return ClosureRead(False, reason="not_found")
    if _monotonic() >= deadline:
        _bump("errors")
        return ClosureRead(False, reason="timeout")
    return ClosureRead(True, nodes=written_nodes,
                       relations=filtered_relations, truncated=truncated)


def hydrate_node_closure(proj: Any, *, org_id: str, graph_id: str, label: str,
                         key: str, max_neighbors: int | None = None,
                         timeout_s: float | None = None, conn: Any = None,
                         tenant_id: str | None = None,
                         record_usage: bool = True,
                         enforce_budget: bool = True,
                         merge_relations_by_endpoints: bool = False) -> RehydrateResult:
    """Read a node's seed + closed 1-hop closure from the record into the cache.

    The record transaction is read-only and tenant-scoped; the only write is
    the cache projection inside `projection._replay_write_scope()`. Any failure
    degrades to `RehydrateResult(hydrated=False, reason=...)` — a caller's read
    must never crash because a background repair could not run.
    """
    from .cache_projection import project_records, record_plan

    read = read_node_closure(
        org_id=org_id, graph_id=graph_id, label=label, key=key,
        max_neighbors=max_neighbors, timeout_s=timeout_s, conn=conn,
        enforce_budget=enforce_budget, count_metrics=True)
    if not read.ok:
        return RehydrateResult(False, reason=read.reason)
    nodes_by_coord = {(node.label, node.key): node for node in read.nodes}
    written_nodes = list(read.nodes)
    filtered_relations = list(read.relations)
    truncated = read.truncated

    try:
        retired_labels = _retired_graph_vector_labels(
            written_nodes, org_id=org_id, graph_id=graph_id)
        if retired_labels:
            written_nodes = [
                _omit_graph_embedding(n) if n.label in retired_labels else n
                for n in written_nodes
            ]
        if merge_relations_by_endpoints:
            from .cache_projection import (
                ProjectionPlan,
                hygiene_relations,
                relation_statement,
            )

            def _is_operator(coord):
                node = nodes_by_coord.get(coord)
                props = getattr(node, "props", None) or {}
                return bool(props.get("is_operator")) or (
                    props.get("op_type") is not None)

            def _by_endpoints(rel):
                # Default to the endpoint-only MERGE: the live writers mint
                # nearly every relationship BARE (no `idx`), while
                # public.relation stores idx=0 — an idx-keyed MERGE would mint
                # a parallel twin beside a resident live edge. Only live
                # OPERATOR-SLOT edges carry a real identity idx and can have
                # parallel same-type edges between one pair, so those alone
                # keep the standard idx-keyed statement. Direction pins the
                # side the operator sits on: typed operator edges have the
                # operator as SOURCE (a mitigation's `(m)-[:IMPL]->(op)` is
                # bare, operator as TARGET); INPUT has the operator as TARGET.
                if rel.rel_type not in _IDX_KEYED_OPERATOR_RELS:
                    return True
                if rel.rel_type == "INPUT":
                    return not _is_operator((rel.tgt_label, rel.tgt_key))
                return not _is_operator((rel.src_label, rel.src_key))

            projected_relations = hygiene_relations(
                written_nodes, filtered_relations)
            _node_plan = record_plan(written_nodes, ())
            _rel_stmts = tuple(
                relation_statement(rel, by_endpoints=_by_endpoints(rel))
                for rel in projected_relations)
            plan = ProjectionPlan(
                statements=_node_plan.statements + _rel_stmts,
                nodes=_node_plan.nodes,
                relations=projected_relations)
        else:
            plan = record_plan(written_nodes, filtered_relations)
        graph = getattr(proj, "g", None)
        if graph is None:
            raise RuntimeError("projection has no graph handle")
        from .projection import (
            _hydrate_rebuilt_point_baselines,
            _replay_write_scope,
        )

        point_ids = [node.key for node in written_nodes
                     if node.label == "Point"]
        if enforce_budget and _org_over_rehydration_budget(org_id):
            _count("skipped_over_budget")
            return RehydrateResult(False, reason="over_budget")
        with _replay_write_scope():
            # Parity boundary: `fill_missing_row_vectors` is intentionally
            # omitted on this read/repair path (`#13447` — no embedding model
            # calls on read or repair); vectorless rows stay lexically
            # searchable via FalkorDB until a rebuild/backfill supplies them.
            project_records(graph, plan)
            if point_ids:
                # #13207/#16698: `ep_alpha`/`ep_beta`/`baseline_set` are derived
                # and refused by the record, so re-derive them for the points
                # just materialised (scoped, not a whole-graph scan).
                _hydrate_rebuilt_point_baselines(graph, point_ids=point_ids)
    except Exception as exc:  # noqa: BLE001, RUF100 — keep the read surface up
        _logger.warning("cache_rehydrate: cache projection failed for %s %r: %s",
                        label, key, exc)
        _count("errors")
        return RehydrateResult(False, reason="error")

    # Best-effort invalidation of any projection-owned cache/snapshot so a
    # materialised taxonomy node is visible to the next read.
    with contextlib.suppress(Exception):
        invalidate = getattr(proj, "_invalidate_graph_concept_cache", None)
        if callable(invalidate):
            invalidate()

    # Best-effort recency stamping: the requested seed was served and must
    # score hot, not like a fresh miss, or the next eviction pass would
    # immediately remove it. Closure neighbours were only materialised as
    # supporting context — they were never served to the caller, so stamping
    # them would inject un-served coordinates into the eviction hot set.
    if record_usage:
        with contextlib.suppress(Exception):
            from . import usage_signal

            if usage_signal.enabled():
                use_tenant = tenant_id or org_id
                usage_signal.record_serves(
                    label, [{"id": key}], tenant_id=use_tenant)

    _count("hydrated")
    return RehydrateResult(
        hydrated=True,
        nodes_written=len(written_nodes),
        relations_written=len(plan.relations),
        truncated=truncated,
    )


# ── Async background promotion queue ───────────────────────────────────────

_EXECUTOR_LOCK = threading.Lock()
_EXECUTOR: ThreadPoolExecutor | None = None
_PENDING = 0
_MAX_UNVERIFIED_PENDING = _MAX_PENDING // 4
_PENDING_UNVERIFIED = 0


def _node_exists_in_graph(proj: Any, *, label: str, key: str) -> bool | None:
    """Read-only cache existence probe for background residency verification.

    Returns True when the node is resident, False when the query ran and found
    nothing, and None when the probe cannot run (unknown label, invalid key
    property, or no graph handle). Query errors propagate so the caller counts
    them as errors rather than inventing an absence.
    """
    from .cache_projection import KEY_PROPERTY
    from .record_serve import ENTITY_UNION_LABELS

    if label not in ENTITY_UNION_LABELS:
        return None
    key_prop = KEY_PROPERTY.get(label)
    if not isinstance(key_prop, str) or not key_prop.isidentifier():
        return None
    graph = getattr(proj, "g", None)
    if graph is None:
        return None
    query_fn = getattr(graph, "ro_query", None) or getattr(graph, "_query", None)
    if not callable(query_fn):
        return None
    try:
        res = query_fn(
            f"MATCH (n:{label} {{{key_prop}: $key}}) RETURN 1 LIMIT 1",
            params={"key": key})
    except Exception as exc:  # noqa: BLE001, RUF100
        from .projection import is_missing_graph_error

        # A graph key that does not exist yet holds no nodes (RO_QUERY answers
        # "Invalid graph operation on empty key" for it): that is absence, not
        # a failed probe. Every other error propagates so the caller counts it.
        if is_missing_graph_error(exc):
            return False
        raise
    return bool(getattr(res, "result_set", None))


def _executor() -> ThreadPoolExecutor:
    global _EXECUTOR
    with _EXECUTOR_LOCK:
        if _EXECUTOR is None:
            _EXECUTOR = ThreadPoolExecutor(
                max_workers=1, thread_name_prefix="cache-rehydrate")
        return _EXECUTOR


def _snapshot_projection_target(sdk: Any) -> tuple[str | None, str | None, str]:
    """Snapshot immutable projection coordinates synchronously from `sdk`.

    A request-scoped SDK is closed as soon as the request returns; holding it
    into a detached background worker would let the promotion write into a
    closing projection or lazily reopen one on a closed SDK. The target graph
    name is derived once, here, via the SDK's ONE canonical derivation.
    """
    from .sdk import _derive_graph_name, _uri_graph_name

    db_uri = getattr(sdk, "_db_uri", None)
    db_path = getattr(sdk, "_db_path", None)
    existing_proj = getattr(sdk, "_proj", None)
    resolved_graph_name = (
        getattr(existing_proj, "graph_name", None)
        or _derive_graph_name(
            namespace=getattr(sdk, "_namespace", None),
            graph_name=getattr(sdk, "_graph_name", None),
            uri_graph=_uri_graph_name(db_uri),
        )
    )
    return db_uri, db_path, resolved_graph_name


def _run_promotion(*, db_uri: str | None, db_path: str | None,
                   resolved_graph_name: str, sdk_ref: Any,
                   org_id: str, graph_id: str, label: str, key: str,
                   tenant_id: str | None,
                   verify_absent: bool = False,
                   target_scope: str = "") -> None:
    global _PENDING, _PENDING_UNVERIFIED
    own_proj: Any = None
    owns_proj = False
    try:
        if db_uri is not None or (db_path is not None
                                  and db_path != ":memory:"):
            from .projection import FalkorProjection

            if db_uri is not None:
                own_proj = FalkorProjection.from_uri(
                    db_uri, graph_name=resolved_graph_name,
                    skip_health_check=True, ensure_indexes=False)
            else:
                own_proj = FalkorProjection(
                    db_path, graph_name=resolved_graph_name,
                    skip_health_check=True, ensure_indexes=False)
            owns_proj = True
        else:
            # Embedded `:memory:` (or a stub test double): the database only
            # exists inside the SDK's own process-local handle, so it has to
            # be borrowed — but never from an SDK that has already closed.
            if sdk_ref is None or getattr(sdk_ref, "_t_closed", False):
                return
            own_proj = sdk_ref._get_proj()
        if verify_absent:
            exists = _node_exists_in_graph(own_proj, label=label, key=key)
            if exists is True:
                _mark_known_resident(target_scope, resolved_graph_name,
                                     label, key)
                _count("skipped_resident")
                return
            if exists is None:
                _count("errors")
                return
        res = hydrate_node_closure(own_proj, org_id=org_id, graph_id=graph_id,
                                   label=label, key=key, tenant_id=tenant_id)
        if res.hydrated:
            _mark_known_resident(target_scope, resolved_graph_name, label, key)
    except Exception:  # noqa: BLE001, RUF100 — background repair, never fatal
        _logger.debug("cache_rehydrate: background promotion failed for %s %r",
                      label, key, exc_info=True)
        _count("errors")
    finally:
        if owns_proj and own_proj is not None:
            with contextlib.suppress(Exception):
                own_proj.close()
        with _EXECUTOR_LOCK:
            _PENDING = max(0, _PENDING - 1)
            if verify_absent:
                _PENDING_UNVERIFIED = max(0, _PENDING_UNVERIFIED - 1)


def enqueue_rehydration(sdk: Any, *, org_id: str, graph_id: str,
                        items: Sequence[tuple[str, str]],
                        tenant_id: str | None = None,
                        verify_absent: bool = False) -> int:
    """Admission-control and enqueue background promotions. Returns scheduled.

    Never raises: an unarmed or saturated queue simply schedules nothing, and
    the caller's read proceeds unaffected. With `verify_absent=True` the
    background worker verifies cache absence before hydrating (for reads that
    consult the record first without probing the cache), and a bounded
    known-resident LRU suppresses already-resident coordinates before they
    consume admission touches or queue slots.
    """
    global _PENDING, _PENDING_UNVERIFIED
    try:
        if not enabled():
            with contextlib.suppress(Exception):
                _count("skipped_disabled", max(1, len(items)))
            return 0
        if not isinstance(org_id, str) or not isinstance(graph_id, str):
            return 0
        if _org_over_rehydration_budget(org_id):
            _count("skipped_over_budget", max(1, len(items)))
            return 0
        try:
            from .record_serve import ENTITY_UNION_LABELS
        except Exception:  # pragma: no cover
            return 0
        seen: set[tuple[str, str]] = set()
        scheduled = 0
        try:
            db_uri, db_path, resolved_graph_name = (
                _snapshot_projection_target(sdk))
        except Exception:  # noqa: BLE001, RUF100
            _logger.debug("cache_rehydrate: projection target snapshot failed",
                          exc_info=True)
            return 0
        target_scope = _target_scope(db_uri, db_path, sdk)
        owns_own_projection = (
            db_uri is not None
            or (db_path is not None and db_path != ":memory:"))
        sdk_ref = None if owns_own_projection else sdk
        for item in items or ():
            if not (isinstance(item, tuple) and len(item) == 2):
                continue
            label, key = item
            if not isinstance(label, str) or not isinstance(key, str) or not key:
                continue
            if (label, key) in seen:
                continue
            seen.add((label, key))
            if label not in ENTITY_UNION_LABELS:
                with contextlib.suppress(Exception):
                    _count("skipped_unserved_label")
                continue
            if verify_absent:
                if _is_known_resident(target_scope, resolved_graph_name,
                                      label, key):
                    with contextlib.suppress(Exception):
                        _count("skipped_resident")
                    continue
                # Capacity first: a saturated backlog must not consume a
                # promotion's cooldown/admission slot only to drop the work.
                with _EXECUTOR_LOCK:
                    pending_now = _PENDING
                    unverified_now = _PENDING_UNVERIFIED
                if (unverified_now >= _MAX_UNVERIFIED_PENDING
                        or pending_now >= _MAX_PENDING):
                    with contextlib.suppress(Exception):
                        _count("skipped_admission")
                    continue
            else:
                # Confirmed miss: clear any stale known-resident marker so it
                # can be re-admitted and promoted.
                _clear_known_resident_coord(target_scope, resolved_graph_name,
                                            label, key)
                with _EXECUTOR_LOCK:
                    pending_now = _PENDING
                    unverified_now = _PENDING_UNVERIFIED
                if ((pending_now - unverified_now) >= _MAX_PENDING
                        or pending_now >= _MAX_PENDING):
                    with contextlib.suppress(Exception):
                        _count("skipped_admission")
                    continue
            if not record_touch_and_should_admit(
                    org_id, graph_id, label, key, immediate=False):
                continue
            with _EXECUTOR_LOCK:
                if _PENDING >= _MAX_PENDING or (
                        verify_absent
                        and _PENDING_UNVERIFIED >= _MAX_UNVERIFIED_PENDING) or (
                        not verify_absent
                        and (_PENDING - _PENDING_UNVERIFIED) >= _MAX_PENDING):
                    with contextlib.suppress(Exception):
                        _count("skipped_admission")
                    continue
                _PENDING += 1
                if verify_absent:
                    _PENDING_UNVERIFIED += 1
            try:
                _executor().submit(
                    _run_promotion,
                    db_uri=db_uri,
                    db_path=db_path,
                    resolved_graph_name=resolved_graph_name,
                    sdk_ref=sdk_ref,
                    org_id=org_id,
                    graph_id=graph_id,
                    label=label,
                    key=key,
                    tenant_id=tenant_id,
                    verify_absent=verify_absent,
                    target_scope=target_scope,
                )
                scheduled += 1
            except Exception:  # noqa: BLE001, RUF100
                with _EXECUTOR_LOCK:
                    _PENDING = max(0, _PENDING - 1)
                    if verify_absent:
                        _PENDING_UNVERIFIED = max(0, _PENDING_UNVERIFIED - 1)
                _logger.debug("cache_rehydrate: enqueue failed", exc_info=True)
                _count("errors")
        return scheduled
    except Exception:  # noqa: BLE001, RUF100 — never let promotion break a read
        _logger.debug("cache_rehydrate: enqueue_rehydration failed", exc_info=True)
        return 0
