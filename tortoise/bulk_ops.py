"""Bulk delete and bulk retract/invalidate engine (#16915).

**Public SDK only — not on the MCP surface.** Per owner ruling (2026-12-22,
#16915), ``TortoiseSDK.bulk_delete_knowledge`` and
``TortoiseSDK.bulk_retract_knowledge`` expose these operations on the public
Python SDK only; the MCP tool surface remains unchanged at 29 tools. Agents
that need bulk deletion or retraction should consult the SDK docs.

One write path, no drift
------------------------
Every write goes through the SDK's own single-item door — ``delete_knowledge``
(``_delete``), ``_retract_point`` and ``_invalidate_point`` — so the lifecycle
guards, the journal records, the rebuild replay and the change feed are the
SAME ones the single-item path produces. The ``dry_run`` preview reads through
the same selection predicate and the same guards the write runs, so it cannot
report a blast radius the write refuses (#10196 / #13114).

Chunking, locking and maintenance
---------------------------------
* **bulk delete** walks the selected targets in chunks of
  ``BULK_DELETE_CHUNK_SIZE`` (100, the Hindsight #7554 batch size).
  FalkorDB statements are not transactional, so a chunk is a **bound on the
  work per pass**, never an atomic rollback: an item that fails leaves the
  earlier items of its chunk deleted and is reported as ``error`` on its own
  result row.
* **bulk retract/invalidate** accepts at most ``BULK_RETRACT_MAX_IDS`` (1,000)
  distinct ids per call and returns one result per distinct id in request
  order — an unknown / terminal / operator id never aborts the valid ones.
* Neither path takes a new lock or holds one across chunks ("no lock
  escalation"). Targets are processed in a deterministic ``(kind, id)`` order
  (request order for retract), so concurrent ``dream_window`` and Wave-4A
  consolidation workers (``memory_consolidation.py``) see the same per-node
  lock order the single-item doors always took — the adapter adds no lock
  scope of its own.
* **One deferred maintenance pass at batch completion** — never per item. The
  default is the SDK's changed-scope confidence recompute
  (``_compute_confidence``, the body of the approved
  ``refresh_confidence(scope="changed")`` door); a caller (or a test) may
  inject ``maintenance=``. A maintenance failure is reported in the result,
  never allowed to undo or hide the completed writes.

Declared scope / residuals
--------------------------
* Selection is **node-exact**: a ``source_url`` / ``url_prefix`` selector
  selects the matching ``:Source`` nodes only. Tortoise's single delete door
  does not cascade to a Source's extracted Points, so neither does bulk
  delete; name those Points explicitly (``ids`` / ``tag`` / ``batch_id``).
* ``reason`` on bulk retract/invalidate is **operation-level metadata** in the
  result. The Point model has no invalidation-reason carrier (Hindsight's
  ``invalidation_reason`` column has no Tortoise counterpart), and inventing
  an unjournalled node property would break ``derived = replay(journal)``.
* The Hindsight deadlock fix (lock the bank row first, #6979) has no analogue
  here: there is no bank row, and this adapter takes no table/row lock.
"""
from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # pragma: no cover - typing only
    from .sdk import TortoiseSDK

#: Documents per bulk-delete chunk (Hindsight #7554 deleted 100 documents/tx).
BULK_DELETE_CHUNK_SIZE = 100

#: Most ids one bulk retract/invalidate call accepts (Hindsight #7708 cap).
BULK_RETRACT_MAX_IDS = 1000

#: The node labels bulk delete can select and remove — the five canonical
#: entity labels (``projection._CANONICAL_ENTITY_ID_PROPS``), nothing internal.
_DELETABLE_LABELS: tuple[str, ...] = ("Point", "Source", "Object", "Subject", "Event")

#: Deterministic processing order (no lock is taken across items; this only
#: fixes the order the single-item doors are called in so concurrent
#: maintenance workers see one stable order).
_KIND_ORDER = {
    "operator_point": 0,
    "point": 0,
    "source": 1,
    "object": 2,
    "subject": 3,
    "event": 4,
}

#: Fallback only for a projection handle without ``_RESOLVE_BRANCHES`` (a
#: stub in a unit test); the real read reads the class attribute so a new
#: resolution branch is inherited without a second copy here.
_RESOLVE_BRANCHES_FALLBACK: tuple[tuple[str, str], ...] = (
    ("Point", "id"),
    ("Subject", "id"),
    ("Object", "id"),
    ("Source", "id"),
    ("Event", "id"),
    ("Event", "eventId"),
    ("Source", "url"),
)


# ── selector ──────────────────────────────────────────────────────────────


def _distinct_ids(values: Any, *, field: str = "ids") -> tuple[list[str], int]:
    """Distinct non-empty string ids in first-seen order + duplicate count."""
    if isinstance(values, (str, bytes)):
        raise ValueError(
            f"{field} must be a sequence of ids, not a single string "
            "(wrap one id in a list)"
        )
    if not isinstance(values, Iterable):
        raise ValueError(f"{field} must be an iterable of ids")
    out: list[str] = []
    seen: set[str] = set()
    duplicates = 0
    for value in values:
        if not isinstance(value, str):
            raise ValueError(
                f"{field} entries must be strings, got {type(value).__name__}"
            )
        if not value.strip():
            raise ValueError(f"{field} entries must be non-empty strings")
        if value in seen:
            duplicates += 1
            continue
        seen.add(value)
        out.append(value)
    return out, duplicates


def _normalise_url(url: str) -> str:
    try:
        from .source_identity import normalize_source_url
    except Exception:  # pragma: no cover - defensive
        return url
    normalised = normalize_source_url(url)
    return normalised if isinstance(normalised, str) and normalised else url


@dataclass(frozen=True)
class BulkDeleteSelector:
    """Which nodes a bulk delete selects. Every given filter must match (AND).

    At least one filter is required — an empty selector would select the whole
    graph, so it is refused (fail-closed, the #2944 destructive-op posture).
    ``ids`` are deduplicated (first-seen order preserved) before any read, so
    a repeated id counts once in the ``dry_run`` preview and is deleted once.
    """

    ids: tuple[str, ...] | None = None
    source_url: str | None = None
    url_prefix: str | None = None
    batch_id: str | None = None
    tag: str | None = None
    duplicate_ids_ignored: int = 0
    requested_ids: int | None = field(default=None, init=False)

    def __post_init__(self) -> None:
        if self.ids is not None:
            distinct, duplicates = _distinct_ids(self.ids)
            object.__setattr__(self, "ids", tuple(distinct))
            object.__setattr__(self, "duplicate_ids_ignored", duplicates)
            object.__setattr__(self, "requested_ids", len(distinct) + duplicates)
            if not self.ids:
                raise ValueError(
                    "bulk delete selector ids must not be empty — at least one "
                    "selector is required"
                )
        for name in ("source_url", "url_prefix", "batch_id", "tag"):
            value = getattr(self, name)
            if value is not None:
                if not isinstance(value, str):
                    raise ValueError(
                        f"bulk delete selector {name} must be a string, got "
                        f"{type(value).__name__}"
                    )
                if not value.strip():
                    raise ValueError(
                        f"bulk delete selector {name} must be a non-empty string"
                    )
        if self.is_empty():
            raise ValueError(
                "bulk delete needs at least one selector (ids, source_url, "
                "url_prefix, batch_id or tag) — an empty selector would "
                "select the whole graph"
            )
        if self.source_url is not None:
            object.__setattr__(self, "source_url", _normalise_url(self.source_url))

    def is_empty(self) -> bool:
        return (
            self.ids is None
            and self.source_url is None
            and self.url_prefix is None
            and self.batch_id is None
            and self.tag is None
        )

    def describes(self) -> dict[str, Any]:
        return {
            "ids": list(self.ids) if self.ids is not None else None,
            "source_url": self.source_url,
            "url_prefix": self.url_prefix,
            "batch_id": self.batch_id,
            "tag": self.tag,
            "duplicate_ids_ignored": self.duplicate_ids_ignored,
        }

    @classmethod
    def from_mapping(cls, mapping: Mapping[str, Any]) -> BulkDeleteSelector:
        allowed = {"ids", "source_url", "url_prefix", "batch_id", "tag"}
        unknown = set(mapping) - allowed
        if unknown:
            raise ValueError(
                "unknown bulk delete selector field(s): "
                + ", ".join(sorted(unknown))
            )
        return cls(**{k: mapping.get(k) for k in allowed})


def _coerce_selector(selector: Any) -> BulkDeleteSelector:
    if isinstance(selector, BulkDeleteSelector):
        return selector
    if isinstance(selector, Mapping):
        return BulkDeleteSelector.from_mapping(selector)
    raise ValueError(
        "selector must be a BulkDeleteSelector or a mapping, got "
        f"{type(selector).__name__}"
    )


# ── selection (one predicate shared by preview and write) ────────────────


def _ro(g: Any, query: str, params: Mapping[str, Any] | None = None) -> list:
    """Read-only query against the projection's graph handle."""
    return g.ro_query(query, params=dict(params or {})).result_set or []


def _node_kind(labels: Sequence[Any], props: Mapping[str, Any]) -> str | None:
    names = {str(label) for label in labels}
    if "Point" in names:
        is_operator = bool(props.get("is_operator")) or bool(props.get("op_type"))
        return "operator_point" if is_operator else "point"
    for label, kind in (
        ("Source", "source"),
        ("Object", "object"),
        ("Subject", "subject"),
        ("Event", "event"),
    ):
        if label in names:
            return kind
    return None


def _logical_id(props: Mapping[str, Any]) -> str | None:
    """The id the single delete door resolves the node by."""
    for key in ("id", "eventId", "url"):
        value = props.get(key)
        if isinstance(value, str) and value:
            return value
    return None


def _fetch_by_ids(sdk: TortoiseSDK, ids: Sequence[str]) -> list:
    proj = sdk._get_proj()
    branches = getattr(proj, "_RESOLVE_BRANCHES", None) or _RESOLVE_BRANCHES_FALLBACK
    rows: list = []
    for start in range(0, len(ids), BULK_RETRACT_MAX_IDS):
        chunk = list(ids[start : start + BULK_RETRACT_MAX_IDS])
        if not chunk:
            continue
        for label, prop in branches:
            rows.extend(
                _ro(
                    proj.g,
                    f"UNWIND $ids AS v MATCH (n:{label} {{{prop}: v}}) "
                    "RETURN ID(n), labels(n), properties(n)",
                    {"ids": chunk},
                )
            )
    return rows


def _fetch_sources_by_url(g: Any, url: str) -> list:
    return _ro(
        g,
        "MATCH (s:Source) "
        "WHERE s.url = $u OR s.canonicalUrl = $u OR s.id = $u "
        "RETURN ID(s), labels(s), properties(s)",
        {"u": url},
    )


def _fetch_sources_by_prefix(g: Any, prefix: str) -> list:
    return _ro(
        g,
        "MATCH (s:Source) "
        "WHERE s.url STARTS WITH $p OR s.canonicalUrl STARTS WITH $p "
        "RETURN ID(s), labels(s), properties(s)",
        {"p": prefix},
    )


def _fetch_by_batch_id(g: Any, batch_id: str) -> list:
    rows: list = []
    for label in _DELETABLE_LABELS:
        rows.extend(
            _ro(
                g,
                f"MATCH (n:{label} {{batch_id: $b}}) "
                "RETURN ID(n), labels(n), properties(n)",
                {"b": batch_id},
            )
        )
    return rows


def _tag_internal_ids(g: Any, tag: str) -> set[int]:
    """Internal ids of nodes carrying ``tag`` as a topic concept or prop.

    ``:Concept`` is the current carrier (#15782); the ``n.tags`` list is the
    property an older/raw node may still carry. Both are read so the selector
    sees the same node a reader would call tagged.
    """
    found: set[int] = set()
    for row in _ro(
        g,
        "MATCH (n)-[:TAGGED]->(c) "
        "WHERE c.slug = $t OR c.prefLabel = $t OR c.id = $t OR c.name = $t "
        "RETURN DISTINCT ID(n)",
        {"t": tag},
    ):
        if row:
            found.add(row[0])
    for label in _DELETABLE_LABELS:
        for row in _ro(
            g,
            f"MATCH (n:{label}) WHERE $t IN n.tags RETURN ID(n)",
            {"t": tag},
        ):
            if row:
                found.add(row[0])
    return found


def _fetch_by_internal_ids(g: Any, internal_ids: Sequence[int]) -> list:
    if not internal_ids:
        return []
    return _ro(
        g,
        "UNWIND $nids AS nid MATCH (n) WHERE ID(n) = nid "
        "RETURN ID(n), labels(n), properties(n)",
        {"nids": list(internal_ids)},
    )


def _source_url_matches(props: Mapping[str, Any], wanted: str) -> bool:
    candidates: list[Any] = [props.get("url"), props.get("canonicalUrl"), props.get("id")]
    aliases = props.get("urlAliases")
    if isinstance(aliases, (list, tuple)):
        candidates.extend(aliases)
    return any(
        isinstance(c, str) and c and _normalise_url(c) == wanted
        for c in candidates
    )


def _matches_selector(
    internal_id: int,
    labels: Sequence[Any],
    props: Mapping[str, Any],
    selector: BulkDeleteSelector,
    tag_nids: set[int] | None,
) -> bool:
    """The ONE predicate ``dry_run`` and the write both apply (AND)."""
    names = {str(label) for label in labels}
    if selector.source_url is not None and (
        "Source" not in names or not _source_url_matches(props, selector.source_url)
    ):
        return False
    if selector.url_prefix is not None:
        if "Source" not in names:
            return False
        urls = [props.get("url"), props.get("canonicalUrl")]
        if not any(
            isinstance(u, str) and u.startswith(selector.url_prefix) for u in urls
        ):
            return False
    if selector.batch_id is not None and props.get("batch_id") != selector.batch_id:
        return False
    if selector.tag is not None:
        prop_tags = props.get("tags")
        prop_hit = isinstance(prop_tags, (list, tuple)) and any(
            str(t) == selector.tag for t in prop_tags
        )
        if not prop_hit and not (tag_nids is not None and internal_id in tag_nids):
            return False
    return True


def _door_delete_internal_ids(sdk: TortoiseSDK, logical_id: str) -> set[int]:
    """Internal node ids ``sdk.delete_knowledge(logical_id)`` would delete.

    The single delete door (``sdk._delete``) resolves by logical id, then takes
    one of two arms: the Point arm deletes every ``:Point`` with the id; the
    entity arm (``sdk._delete_entity``) **accumulates** across every canonical
    label, primary key first then that label's secondary keys. Mirror both arms
    here so bulk delete can refuse a target the door cannot address exactly
    instead of destroying a different node.
    """
    from .projection import _CANONICAL_ENTITY_ID_PROPS, secondary_entity_id_props

    proj = sdk._get_proj()
    point_rows = _ro(
        proj.g,
        "MATCH (n:Point {id:$id}) RETURN ID(n)",
        {"id": logical_id},
    )
    if point_rows:
        return {int(row[0]) for row in point_rows if row}
    door_ids: set[int] = set()
    for label, prop in _CANONICAL_ENTITY_ID_PROPS:
        if label == "Point":
            continue
        for match_prop in (prop, *secondary_entity_id_props(label)):
            rows = _ro(
                proj.g,
                f"MATCH (n:{label} {{{match_prop}:$id}}) RETURN ID(n)",
                {"id": logical_id},
            )
            if rows:
                door_ids |= {int(row[0]) for row in rows if row}
                # ``_delete_entity`` breaks this label's key loop on the first
                # key that deleted rows, then keeps going to the next label.
                break
    return door_ids


def _affected_objects(g: Any, target_internal_ids: set[int]) -> int:
    """Distinct surviving ``:Object`` nodes adjacent to a selected target."""
    if not target_internal_ids:
        return 0
    rows = _ro(
        g,
        "MATCH (o:Object)-[r]-(t) WHERE ID(t) IN $nids RETURN DISTINCT ID(o)",
        {"nids": sorted(target_internal_ids)},
    )
    return sum(1 for row in rows if row and row[0] not in target_internal_ids)


def _select_targets(sdk: TortoiseSDK, selector: BulkDeleteSelector) -> dict[str, Any]:
    """Resolve the selector ONCE — preview and write share this call."""
    proj = sdk._get_proj()
    g = proj.g
    tag_nids: set[int] | None = None
    if selector.tag is not None:
        tag_nids = _tag_internal_ids(g, selector.tag)

    rows: list = []
    if selector.ids is not None:
        rows = _fetch_by_ids(sdk, selector.ids)
    elif selector.source_url is not None:
        rows = _fetch_sources_by_url(g, selector.source_url)
    elif selector.url_prefix is not None:
        rows = _fetch_sources_by_prefix(g, selector.url_prefix)
    elif selector.batch_id is not None:
        rows = _fetch_by_batch_id(g, selector.batch_id)
    elif selector.tag is not None:
        rows = _fetch_by_internal_ids(g, sorted(tag_nids or ()))

    targets: list[dict[str, Any]] = []
    seen: set[int] = set()
    for row in rows:
        try:
            internal_id, labels, props = row[0], list(row[1] or ()), dict(row[2] or {})
        except (TypeError, IndexError):
            continue
        if internal_id in seen:
            continue
        seen.add(internal_id)
        kind = _node_kind(labels, props)
        if kind is None:
            continue
        logical_id = _logical_id(props)
        if logical_id is None:
            continue
        if not _matches_selector(internal_id, labels, props, selector, tag_nids):
            continue
        targets.append(
            {
                "internal_id": internal_id,
                "id": logical_id,
                "kind": kind,
                "labels": [str(lbl) for lbl in labels],
            }
        )

    targets.sort(key=lambda t: (_KIND_ORDER.get(t["kind"], 9), t["id"], t["internal_id"]))
    target_internal_ids = {t["internal_id"] for t in targets}
    counts = {
        "total": len(targets),
        "sources": sum(1 for t in targets if t["kind"] == "source"),
        "points": sum(1 for t in targets if t["kind"] in ("point", "operator_point")),
        "operator_points": sum(1 for t in targets if t["kind"] == "operator_point"),
        "objects": sum(1 for t in targets if t["kind"] == "object"),
        "subjects": sum(1 for t in targets if t["kind"] == "subject"),
        "events": sum(1 for t in targets if t["kind"] == "event"),
        "affected_objects": _affected_objects(g, target_internal_ids),
    }
    return {"targets": targets, "counts": counts}


# ── deferred maintenance ──────────────────────────────────────────────────


def _run_maintenance(
    sdk: TortoiseSDK, maintenance: Callable[[], Any] | None
) -> dict[str, Any]:
    """One maintenance pass, at batch completion. Never raises."""
    report: dict[str, Any] = {"called": True, "calls": 1, "ok": True}
    try:
        result = (
            sdk._compute_confidence()
            if maintenance is None
            else maintenance()
        )
        report["result"] = result
    except Exception as exc:
        report["ok"] = False
        report["error"] = f"{type(exc).__name__}: {exc}"
    return report


# ── bulk delete ───────────────────────────────────────────────────────────


def bulk_delete(
    sdk: TortoiseSDK,
    selector: BulkDeleteSelector | Mapping[str, Any],
    *,
    dry_run: bool,
    chunk_size: int = BULK_DELETE_CHUNK_SIZE,
    maintenance: Callable[[], Any] | None = None,
) -> dict[str, Any]:
    """Delete every node a selector matches — preview first, then chunked write.

    ``dry_run`` is a REQUIRED keyword (no default): the destructive door cannot
    be called without the caller stating preview-or-write. ``dry_run=True``
    reads only and returns the impact preview; ``dry_run=False`` deletes in
    chunks of ``chunk_size`` (default ``BULK_DELETE_CHUNK_SIZE`` = 100) through
    the single-item ``delete_knowledge`` door and runs ONE maintenance pass at
    the end.

    Returns ``{operation, dry_run, selector, counts, targets, chunks,
    chunk_size, maintenance, ...}``; a write adds ``deleted`` / ``results`` /
    ``errors``.
    """
    if not isinstance(dry_run, bool):
        raise ValueError("dry_run must be a bool")
    if not isinstance(chunk_size, int) or isinstance(chunk_size, bool) or chunk_size < 1:
        raise ValueError("chunk_size must be a positive integer")
    resolved = _coerce_selector(selector)
    selected = _select_targets(sdk, resolved)
    targets = selected["targets"]
    counts = selected["counts"]
    chunks = [targets[i : i + chunk_size] for i in range(0, len(targets), chunk_size)]

    out: dict[str, Any] = {
        "operation": "bulk_delete",
        "dry_run": dry_run,
        "selector": resolved.describes(),
        "requested_ids": resolved.requested_ids,
        "distinct_ids": len(resolved.ids) if resolved.ids is not None else None,
        "duplicate_ids_ignored": resolved.duplicate_ids_ignored,
        "counts": counts,
        "targets": [
            {"id": t["id"], "kind": t["kind"], "labels": t["labels"]} for t in targets
        ],
        "chunks": len(chunks),
        "chunk_size": chunk_size,
    }
    if dry_run:
        out["deleted"] = 0
        out["maintenance"] = {"called": False, "calls": 0}
        return out

    results: list[dict[str, Any]] = []
    deleted = 0
    errors = 0
    selected_internal_ids = {t["internal_id"] for t in targets}
    deleted_internal_ids: set[int] = set()
    for chunk_index, chunk in enumerate(chunks):
        for target in chunk:
            entry: dict[str, Any] = {
                "id": target["id"],
                "kind": target["kind"],
                "chunk": chunk_index,
            }
            internal_id = target["internal_id"]
            if internal_id in deleted_internal_ids:
                entry["status"] = "deleted"
                deleted += 1
                results.append(entry)
                continue
            try:
                door_ids = _door_delete_internal_ids(sdk, target["id"])
            except Exception as exc:
                entry["status"] = "error"
                entry["error"] = f"{type(exc).__name__}: {exc}"
                errors += 1
                results.append(entry)
                continue
            if not door_ids:
                entry["status"] = "not_found"
                results.append(entry)
                continue
            if internal_id not in door_ids or not door_ids <= selected_internal_ids:
                entry["status"] = "refused"
                entry["error"] = (
                    f"delete_knowledge({target['id']!r}) would delete node(s) "
                    f"{sorted(door_ids)}, not exactly the selected "
                    f"{target['kind']} {internal_id!r}; refusing the wrong-node delete"
                )
                results.append(entry)
                continue
            try:
                found = sdk.delete_knowledge(target["id"])
            except Exception as exc:
                entry["status"] = "error"
                entry["error"] = f"{type(exc).__name__}: {exc}"
                errors += 1
            else:
                if found:
                    deleted_internal_ids |= door_ids
                    entry["status"] = "deleted"
                    deleted += 1
                else:
                    entry["status"] = "not_found"
            results.append(entry)

    out["deleted"] = deleted
    out["errors"] = errors
    out["results"] = results
    out["maintenance"] = (
        _run_maintenance(sdk, maintenance)
        if deleted > 0
        else {"called": False, "calls": 0}
    )
    return out


# ── bulk retract / invalidate ─────────────────────────────────────────────


def _corrector_for(corrected_by: Any, point_id: str) -> str | None:
    if corrected_by is None:
        return None
    if isinstance(corrected_by, str):
        return corrected_by
    if isinstance(corrected_by, Mapping):
        value = corrected_by.get(point_id)
    elif callable(corrected_by):
        try:
            value = corrected_by(point_id)
        except Exception:
            return None
    else:
        return None
    return value if isinstance(value, str) and value else None


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()  # noqa: UP017


def _classify_point(
    sdk: TortoiseSDK,
    point_id: str,
    *,
    mode: str,
    corrector: str | None,
    valid_to: str | None,
    end_precision: str | None,
    planned_terminal: set[str] | None = None,
) -> tuple[str, bool, dict[str, Any]]:
    """Shared guard read for preview and write.

    Returns ``(status, ready, detail)`` where ``status`` is the per-id outcome
    when the item cannot be acted on (``not_found`` / ``already_terminal`` /
    ``operator`` / ``refused``) or the ready marker; ``ready`` says the write
    door should be called. The write door re-runs every guard itself — this
    read is only so one bad id is classified rather than aborting the batch.
    """
    method = "retraction" if mode == "retract" else "invalidation"
    role = "point" if mode == "retract" else "source"
    try:
        guard = sdk._assert_lifecycle_guard(
            point_id, method=method, role=role, missing_ok=True
        )
    except ValueError as exc:
        message = str(exc)
        if "is an operator" in message:
            return "operator", False, {"error": message}
        if "already terminal" in message:
            return "already_terminal", False, {"error": message}
        return "refused", False, {"error": message}
    if guard is None:
        return "not_found", False, {}

    if mode == "invalidate":
        if corrector is None:
            return (
                "refused",
                False,
                {"error": f"no corrected_by point supplied for {point_id!r}"},
            )
        if corrector == point_id:
            return (
                "refused",
                False,
                {
                    "error": (
                        "invalidate_point: corrected_by cannot be the point "
                        f"itself ({point_id!r})"
                    )
                },
            )
        if planned_terminal is not None and corrector in planned_terminal:
            return "refused", False, {
                "error": f"Point {corrector!r} is already terminal"
            }
        try:
            sdk._assert_lifecycle_guard(
                corrector, method="invalidation", role="corrector"
            )
        except ValueError as exc:
            return "refused", False, {"error": str(exc)}
        from .validity import PRECISION_UNKNOWN

        if end_precision != PRECISION_UNKNOWN:
            end = valid_to if valid_to is not None else _now_iso()
            try:
                sdk._assert_window_start_not_inverted(point_id, end)
            except ValueError as exc:
                return "refused", False, {"error": str(exc)}
    elif valid_to is not None:
        try:
            sdk._assert_window_start_not_inverted(
                point_id, valid_to, door="retract_point"
            )
        except ValueError as exc:
            return "refused", False, {"error": str(exc)}

    detail = {"current_status": guard.get("status")}
    return ("would_retract" if mode == "retract" else "would_invalidate"), True, detail


def bulk_retract(
    sdk: TortoiseSDK,
    ids: Sequence[str],
    *,
    corrected_by: str | Mapping[str, str] | Callable[[str], str | None] | None = None,
    valid_to: str | None = None,
    valid_to_precision: str | None = None,
    reason: str | None = None,
    dry_run: bool = False,
    maintenance: Callable[[], Any] | None = None,
) -> dict[str, Any]:
    """Retract or invalidate up to 1,000 Points in one call, one maintenance pass.

    ``corrected_by=None`` → **retract** each Point (``_retract_point``, terminal
    ``status='retracted'``). ``corrected_by`` supplied (one id for all, a
    ``{point_id: corrector_id}`` mapping, or a callable) → **invalidate** each
    Point (``_invalidate_point``, ``outdated=true`` + a ``CORRECTS`` edge).

    Returns one result per distinct id in request order. An id that is unknown,
    already terminal, an operator, or whose guard refuses is reported on its
    own row and never aborts the valid ids. A write runs ONE maintenance pass
    at the end (default: the SDK's changed-scope confidence recompute,
    ``_compute_confidence``).

    ``reason`` is carried on the operation result only: the Point model has no
    invalidation-reason carrier, and an unjournalled node property would
    diverge from the replay fold.
    """
    if not isinstance(dry_run, bool):
        raise ValueError("dry_run must be a bool")
    distinct, duplicates = _distinct_ids(ids, field="ids")
    if not distinct:
        raise ValueError("bulk_retract: ids must not be empty")
    if len(distinct) > BULK_RETRACT_MAX_IDS:
        raise ValueError(
            f"bulk_retract: at most {BULK_RETRACT_MAX_IDS} ids per call "
            f"(got {len(distinct)} distinct)"
        )
    if reason is not None and not isinstance(reason, str):
        raise ValueError("bulk_retract: reason must be a string or None")
    if corrected_by is not None and not (
        isinstance(corrected_by, (str, Mapping)) or callable(corrected_by)
    ):
        raise ValueError(
            "bulk_retract: corrected_by must be a string id, a mapping of "
            "point id → corrector id, or a callable"
        )
    if isinstance(corrected_by, str) and not corrected_by.strip():
        raise ValueError("bulk_retract: corrected_by must be a non-empty string")
    mode = "invalidate" if corrected_by is not None else "retract"
    if mode == "retract" and valid_to_precision is not None:
        raise ValueError(
            "bulk_retract: valid_to_precision is an invalidate-only parameter "
            "(pass corrected_by= to invalidate)"
        )
    end_precision: str | None = None
    if mode == "invalidate":
        from .validity import normalize_precision

        end_precision = normalize_precision(
            valid_to_precision, field="valid_to_precision"
        )

    results: list[dict[str, Any]] = []
    acted = 0
    would_act = 0
    planned_terminal: set[str] = set()
    status_counts: dict[str, int] = {}
    for point_id in distinct:
        corrector = _corrector_for(corrected_by, point_id) if mode == "invalidate" else None
        status, ready, detail = _classify_point(
            sdk,
            point_id,
            mode=mode,
            corrector=corrector,
            valid_to=valid_to,
            end_precision=end_precision,
            planned_terminal=planned_terminal if dry_run else None,
        )
        entry: dict[str, Any] = {"id": point_id, "status": status, **detail}
        if ready and dry_run:
            would_act += 1
            planned_terminal.add(point_id)
        elif ready and not dry_run:
            try:
                if mode == "invalidate":
                    outcome = sdk._invalidate_point(
                        point_id,
                        corrector,
                        valid_to=valid_to,
                        valid_to_precision=end_precision,
                    )
                    if isinstance(outcome, Mapping) and outcome.get("invalidated") is True:
                        entry["status"] = "invalidated"
                        acted += 1
                    elif isinstance(outcome, Mapping) and outcome.get("invalidated") is False:
                        entry["status"] = "not_found"
                    else:
                        entry["status"] = "refused"
                        entry["error"] = (
                            "invalidate_point returned no invalidation confirmation: "
                            f"{outcome!r}"
                        )
                else:
                    sdk._retract_point(point_id, valid_to=valid_to)
                    entry["status"] = "retracted"
                    acted += 1
            except ValueError as exc:
                entry["status"] = "refused"
                entry["error"] = str(exc)
            except Exception as exc:
                entry["status"] = "error"
                entry["error"] = f"{type(exc).__name__}: {exc}"
        status_counts[entry["status"]] = status_counts.get(entry["status"], 0) + 1
        results.append(entry)

    out: dict[str, Any] = {
        "operation": "bulk_retract" if mode == "retract" else "bulk_invalidate",
        "mode": mode,
        "dry_run": dry_run,
        "reason": reason,
        "reason_recorded": False,
        "requested_ids": len(distinct) + duplicates,
        "distinct_ids": len(distinct),
        "duplicate_ids_ignored": duplicates,
        "acted": acted,
        "would_act": would_act if dry_run else 0,
        "status_counts": status_counts,
        "results": results,
    }
    if dry_run:
        out["maintenance"] = {"called": False, "calls": 0}
    elif acted > 0:
        out["maintenance"] = _run_maintenance(sdk, maintenance)
    else:
        out["maintenance"] = {"called": False, "calls": 0}
    return out
