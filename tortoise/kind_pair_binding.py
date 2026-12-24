"""#11656 — Endpoint-kind binding gate for declared pack & Core relations.

Enforces the owner's 2026-12-20 ruling on #11656 (Option A + Explicit
Cross-Pack Enforcement, refining the 2026-11-09 D1/D2/D3/D5 rulings):

1. Core ↔ Core rules live in ``CORE_RELATIONS`` and bind on every graph.
2. Same-pack and Pack ↔ Core rules bind whenever that Expansion Pack is
   installed on the graph (``pack ∪ core``).
3. Cross-pack rules declared by pack ``P`` referencing foreign pack ``Q``
   require ``Q`` in ``P.depends_on`` (acyclic) and bind ONLY when both
   ``P`` and ``Q`` are installed (or under the ``None`` catalog union).

This module deliberately lives SEPARATE from ``tortoise/relation_guards.py``:
``relation_guards.py`` preserves the non-refusing `#14263` advisory contract,
while this module produces refusals (``KindPairViolationError``) under D1's
default-``block`` policy (explicit ``extraction.enforcement.relations[pred]``
always wins — ``OVERRIDES`` `#1934`'s warn-not-block default for declared-pair
contradictions).

At replay folds (``replay=True``), ``enforce_kind_pair`` computes the same
verdict, emits the violation, updates ``stats``, and NEVER raises or skips
writes (``derived == replay(journal)``).
"""
from __future__ import annotations

import logging
import threading
import weakref
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any, Literal

log = logging.getLogger(__name__)

VerdictKind = Literal["ok", "unbound", "unknown_kind", "mismatch"]

_SEV_ORDER: dict[str, int] = {"warn": 0, "retry": 1, "block": 2}
_VALID_LEVELS = frozenset(_SEV_ORDER)

#: Ontology kind-bearing node properties in precedence order (matching
#: ``sdk._endpoint_kind_map`` and ``pack_state.graph_kind_namespaces``).
KIND_PROPERTY_ORDER: tuple[str, ...] = (
    "pointKind",
    "objectKind",
    "subjectKind",
    "eventKind",
    "documentKind",
    "actionKind",
    "sourceKind",
    "kind",
)

#: Cypher ``coalesce(...)`` expression reading an epistemic node's kind in the
#: exact same precedence order as :data:`KIND_PROPERTY_ORDER`.
def kind_coalesce_cypher(alias: str = "n") -> str:
    """Return the Cypher ``coalesce(...)`` expression for node *alias*."""
    return "coalesce(" + ", ".join(f"{alias}.{p}" for p in KIND_PROPERTY_ORDER) + ")"


#: Universal Core stewardship predicates always valid toward any ``Subject``.
#: Kept separate from ``CORE_RELATIONS`` so ``allowed_relations_for_pair``
#: continues returning only explicit manifest + ``CORE_RELATIONS`` declarations.
CORE_UNIVERSAL_STEWARDSHIP_RULES: tuple[dict[str, Any], ...] = (
    {"pack": "core", "predicate": "ownedBy", "fromKind": "Object", "toKind": "Subject", "mechanism": "IMPL", "vocab_namespaces": frozenset({"core"})},
    {"pack": "core", "predicate": "ownedBy", "fromKind": "Point", "toKind": "Subject", "mechanism": "IMPL", "vocab_namespaces": frozenset({"core"})},
    {"pack": "core", "predicate": "ownedBy", "fromKind": "Event", "toKind": "Subject", "mechanism": "IMPL", "vocab_namespaces": frozenset({"core"})},
    {"pack": "core", "predicate": "ownedBy", "fromKind": "Subject", "toKind": "Subject", "mechanism": "IMPL", "vocab_namespaces": frozenset({"core"})},
    {"pack": "core", "predicate": "ownedBy", "fromKind": "Document", "toKind": "Subject", "mechanism": "IMPL", "vocab_namespaces": frozenset({"core"})},
    {"pack": "core", "predicate": "ownedBy", "fromKind": "Source", "toKind": "Subject", "mechanism": "IMPL", "vocab_namespaces": frozenset({"core"})},
    {"pack": "core", "predicate": "managedBy", "fromKind": "Object", "toKind": "Subject", "mechanism": "IMPL", "vocab_namespaces": frozenset({"core"})},
    {"pack": "core", "predicate": "managedBy", "fromKind": "Point", "toKind": "Subject", "mechanism": "IMPL", "vocab_namespaces": frozenset({"core"})},
    {"pack": "core", "predicate": "managedBy", "fromKind": "Event", "toKind": "Subject", "mechanism": "IMPL", "vocab_namespaces": frozenset({"core"})},
    {"pack": "core", "predicate": "managedBy", "fromKind": "Subject", "toKind": "Subject", "mechanism": "IMPL", "vocab_namespaces": frozenset({"core"})},
    {"pack": "core", "predicate": "managedBy", "fromKind": "Document", "toKind": "Subject", "mechanism": "IMPL", "vocab_namespaces": frozenset({"core"})},
    {"pack": "core", "predicate": "managedBy", "fromKind": "Source", "toKind": "Subject", "mechanism": "IMPL", "vocab_namespaces": frozenset({"core"})},
    {"pack": "core", "predicate": "authoredBy", "fromKind": "Object", "toKind": "Subject", "mechanism": "IMPL", "vocab_namespaces": frozenset({"core"})},
    {"pack": "core", "predicate": "authoredBy", "fromKind": "Point", "toKind": "Subject", "mechanism": "IMPL", "vocab_namespaces": frozenset({"core"})},
    {"pack": "core", "predicate": "authoredBy", "fromKind": "Event", "toKind": "Subject", "mechanism": "IMPL", "vocab_namespaces": frozenset({"core"})},
    {"pack": "core", "predicate": "authoredBy", "fromKind": "Document", "toKind": "Subject", "mechanism": "IMPL", "vocab_namespaces": frozenset({"core"})},
    {"pack": "core", "predicate": "authoredBy", "fromKind": "Source", "toKind": "Subject", "mechanism": "IMPL", "vocab_namespaces": frozenset({"core"})},
)

#: Universal Core composition rules kept separate from ``CORE_RELATIONS`` so
#: ``allowed_relations_for_pair`` and ``list_relations()`` stay unchanged.
CORE_UNIVERSAL_COMPOSITION_RULES: tuple[dict[str, Any], ...] = (
    {
        "pack": "core",
        "predicate": "hasPart",
        "fromKind": "Document",
        "toKind": "Document",
        "mechanism": "IMPL",
        "vocab_namespaces": frozenset({"core"}),
    },
)

#: Open association predicates: matching a declared pair yields ``ok``, while
#: non-matching pairs yield ``unbound`` (never ``mismatch`` / never refused).
OPEN_ASSOCIATION_PREDICATES: frozenset[str] = frozenset({"related"})

_CLOSURE_CACHE_MAX = 512
_CLOSURE_LOCK = threading.Lock()
_CLOSURE_CACHE: weakref.WeakKeyDictionary[Any, OrderedDict[str, frozenset[str]]] = (
    weakref.WeakKeyDictionary()
)


@dataclass(frozen=True)
class KindPairVerdict:
    """Result of evaluating ``(predicate, from_kind, to_kind)`` under #11656."""

    verdict: VerdictKind
    predicate: str
    from_kind: str | None
    to_kind: str | None
    reversed: bool = False
    declared_pairs: tuple[tuple[str, str], ...] = ()
    alternatives: tuple[str, ...] = ()
    matched_pack: str | None = None
    message: str = ""


class KindPairViolationError(ValueError):
    """D1 refusal raised when a declared relation's endpoint kinds mismatch."""

    def __init__(self, verdict: KindPairVerdict):
        self.verdict = verdict
        super().__init__(verdict.message)


def extract_kind_from_props(props: dict[str, Any] | None) -> str | None:
    """Return the first non-blank ontology kind property from *props*."""
    if not isinstance(props, dict):
        return None
    for key in KIND_PROPERTY_ORDER:
        val = props.get(key)
        if isinstance(val, str):
            stripped = val.strip()
            if stripped:
                return stripped
    return None


def _get_registry(registry: Any = None) -> Any:
    if registry is not None:
        return registry
    try:
        from tortoise.domain_loader import _get_registry as _loader_reg

        return _loader_reg()
    except Exception:  # noqa: BLE001, RUF100
        return None


_UNKNOWN_KIND_SENTINELS = frozenset({"unclassified", "other", "unknown"})


def _is_unknown_kind(kind: Any) -> bool:
    if not isinstance(kind, str):
        return True
    cleaned = kind.strip().lower()
    if not cleaned:
        return True
    local = cleaned.rpartition(":")[2] if ":" in cleaned else cleaned
    return local in _UNKNOWN_KIND_SENTINELS


def _kind_ns(raw_kind: str) -> str:
    """Namespace of a DECLARED endpoint kind (bare values are Core)."""
    cleaned = str(raw_kind or "").strip()
    if ":" in cleaned:
        return cleaned.split(":", 1)[0].strip().lower()
    return "core"


_PACK_KIND_ATTRS: tuple[str, ...] = (
    "object_kinds",
    "subject_kinds",
    "event_kinds",
    "point_kinds",
    "document_kinds",
    "source_kinds",
    "action_kinds",
)


def _declared_namespaces_direct(
    cleaned: str,
    registry: Any,
    core_low: frozenset[str],
) -> frozenset[str]:
    """Resolve direct declared namespace(s) without alias lookup."""
    low = cleaned.lower()
    if ":" in cleaned:
        ns, _, local = cleaned.partition(":")
        ns_low = ns.strip().lower()
        local_low = local.strip().lower()
        if not ns_low or not local_low:
            return frozenset()
        if ns_low == "core":
            return frozenset({"core"}) if local_low in core_low else frozenset()
        if registry is not None:
            for p_ns, pack in getattr(registry, "packs", {}).items():
                if str(p_ns).lower() != ns_low:
                    continue
                for attr in _PACK_KIND_ATTRS:
                    vals = getattr(pack, attr, None) or ()
                    if any(str(v).lower() == local_low for v in vals):
                        return frozenset({ns_low})
        return frozenset()

    if low in core_low:
        return frozenset({"core"})
    matched: set[str] = set()
    if registry is not None:
        for ns, pack in getattr(registry, "packs", {}).items():
            for attr in _PACK_KIND_ATTRS:
                vals = getattr(pack, attr, None) or ()
                if any(str(v).lower() == low for v in vals):
                    matched.add(ns.lower())
    return frozenset(matched)


def _endpoint_namespaces(kind: str, registry: Any) -> frozenset[str]:
    """Resolve the namespace(s) an ACTUAL declared endpoint kind belongs to.

    Restricts prefixed ``ns:local`` kinds to DECLARED kinds (core, legacy alias,
    or declared in ``registry.packs[ns]``) so unregistered synthetic/custom kinds
    return ``frozenset()`` (``unbound``) rather than falsely tripping a pack's
    schema (#11656).
    """
    cleaned = kind.strip()
    if not cleaned:
        return frozenset()
    low = cleaned.lower()
    from tortoise.pack_registry import (
        CORE_ALIASED_KINDS,
        CORE_ENTITY_TYPES,
        CORE_KINDS,
        LEGACY_KIND_ALIASES,
        SOURCE_TYPE_ESCAPE_HATCH,
        registered_source_types,
    )

    core_low = frozenset(
        k.lower()
        for k in (
            CORE_KINDS
            | CORE_ENTITY_TYPES
            | CORE_ALIASED_KINDS
            | registered_source_types()
            | SOURCE_TYPE_ESCAPE_HATCH
        )
    )
    direct = _declared_namespaces_direct(cleaned, registry, core_low)
    if direct:
        return direct

    alias_ns: set[str] = set()
    for canon, aliases in LEGACY_KIND_ALIASES.items():
        if any(isinstance(a, str) and a.strip().lower() == low for a in aliases):
            alias_ns.update(_declared_namespaces_direct(canon.strip(), registry, core_low))
    return frozenset(alias_ns)


def _closure_for_declared(registry: Any, declared_kind: str) -> frozenset[str]:
    """D2 downward + equivalence closure for *declared_kind*, case-folded.

    Uses ``registry.read_filter_kinds`` (never ``expand_kind`` — preserves
    ``test_the_up_helper_has_exactly_one_caller``) unioned with
    ``StatusFoldIndex.kind_forms_for`` for every member so bare, ``core:``,
    namespaced, subclass, and ``equivalentTo`` forms all resolve consistently.
    """
    decl_norm = declared_kind.strip().lower()
    if decl_norm.startswith("core:"):
        decl_norm = decl_norm.partition(":")[2]
    # `registered_source_types()` is a live mutable registry (pack_registry.py),
    # so never read/store the `source` closure in `_CLOSURE_CACHE`.
    is_live_source_closure = decl_norm == "source"
    if not is_live_source_closure:
        with _CLOSURE_LOCK:
            try:
                reg_cache = _CLOSURE_CACHE.get(registry)
            except TypeError:
                reg_cache = None
            if reg_cache is not None:
                hit = reg_cache.get(declared_kind)
                if hit is not None:
                    reg_cache.move_to_end(declared_kind)
                    return hit

    members: set[str] = {declared_kind}
    try:
        for m in registry.read_filter_kinds(declared_kind):
            if isinstance(m, str) and m.strip():
                members.add(m.strip())
    except Exception:  # noqa: BLE001, RUF100
        pass

    from tortoise.pack_registry import CORE_ALIASED_KINDS, CORE_ENTITY_TYPES, CORE_KINDS

    core_all = CORE_KINDS | CORE_ENTITY_TYPES | CORE_ALIASED_KINDS
    core_low = {k.lower() for k in core_all}

    sfi = None
    try:
        sfi = registry.status_fold_index
    except Exception:  # noqa: BLE001, RUF100
        sfi = None

    folded: set[str] = set()
    for m in members:
        m_low = m.lower()
        folded.add(m_low)
        if sfi is not None:
            try:
                for form in sfi.kind_forms_for(m):
                    if isinstance(form, str) and form.strip():
                        folded.add(form.strip().lower())
            except Exception:  # noqa: BLE001, RUF100
                pass
        if ":" in m:
            ns_part, _, local_part = m.partition(":")
            local_low = local_part.lower()
            if ns_part.lower() == "core" and local_low:
                folded.add(local_low)
            elif local_low and local_low in core_low:
                # Only fold core-owned bare names; never collapse distinct pack kinds
                pass
        elif m_low in core_low:
            folded.add(f"core:{m_low}")

    if decl_norm == "document":
        from tortoise.pack_registry import CANONICAL_DOCUMENT_KINDS

        for dk in CANONICAL_DOCUMENT_KINDS:
            dk_low = dk.lower()
            folded.add(dk_low)
            folded.add(f"core:{dk_low}")
        for p_ns, pack in getattr(registry, "packs", {}).items():
            ns_low = str(p_ns).lower()
            for v in getattr(pack, "document_kinds", None) or ():
                v_low = str(v).strip().lower()
                if v_low:
                    folded.add(v_low)
                    folded.add(f"{ns_low}:{v_low}")
    elif decl_norm == "source":
        from tortoise.pack_registry import (
            SOURCE_TYPE_ESCAPE_HATCH,
            registered_source_types,
        )

        for sk in registered_source_types() | SOURCE_TYPE_ESCAPE_HATCH:
            sk_low = sk.lower()
            folded.add(sk_low)
            folded.add(f"core:{sk_low}")
        for p_ns, pack in getattr(registry, "packs", {}).items():
            ns_low = str(p_ns).lower()
            for v in getattr(pack, "source_kinds", None) or ():
                v_low = str(v).strip().lower()
                if v_low:
                    folded.add(v_low)
                    folded.add(f"{ns_low}:{v_low}")

    result = frozenset(folded)
    if not is_live_source_closure:
        with _CLOSURE_LOCK:
            try:
                reg_cache = _CLOSURE_CACHE.get(registry)
                if reg_cache is None:
                    reg_cache = OrderedDict()
                    _CLOSURE_CACHE[registry] = reg_cache
                reg_cache[declared_kind] = result
                reg_cache.move_to_end(declared_kind)
                while len(reg_cache) > _CLOSURE_CACHE_MAX:
                    reg_cache.popitem(last=False)
            except TypeError:
                pass
    return result


def relations_for_namespaces(
    registry: Any,
    bound_ns: frozenset[str] | None,
) -> list[dict[str, Any]]:
    """Return active kind-bearing relation rules for *bound_ns*.

    Honors ``ResolvedPackSet`` tri-state:
    - ``None`` → catalog union (Core + all loaded packs + valid cross-pack rules)
    - ``frozenset()`` → Core only (``CORE_RELATIONS``)
    - non-empty ``frozenset[str]`` → Core + installed packs, with cross-pack
      rules of ``P`` referencing foreign ``Q`` included ONLY when ``Q`` is in
      ``P.depends_on``, loaded in ``registry.packs``, AND in ``bound_ns``.
    """
    reg = _get_registry(registry)
    from tortoise.pack_registry import CORE_RELATIONS, effective_direction

    active: list[dict[str, Any]] = []
    seen_core: set[tuple[str, str, str]] = set()
    for row in CORE_RELATIONS:
        pred = row.get("predicate")
        fk = row.get("fromKind")
        tk = row.get("toKind")
        if not (pred and fk and tk):
            continue
        key = (pred, fk, tk)
        seen_core.add(key)
        active.append({
            **row,
            "pack": "core",
            "effective_direction": effective_direction(row),
            "vocab_namespaces": frozenset({"core"}),
        })

    if reg is None or (bound_ns is not None and len(bound_ns) == 0):
        return active

    packs = getattr(reg, "packs", {}) or {}
    bound_low = {str(n).lower() for n in bound_ns} if bound_ns is not None else None
    packs_by_low = {str(ns).lower(): (ns, p) for ns, p in packs.items()}

    for ns, pack in packs.items():
        ns_low = str(ns).lower()
        if bound_low is not None and ns_low not in bound_low:
            continue
        deps_low = {str(d).lower() for d in (getattr(pack, "depends_on", None) or ())}
        for row in (getattr(pack, "relations", None) or ()):
            if not isinstance(row, dict) or row.get("declarationOnly"):
                continue
            pred = row.get("predicate")
            fk = row.get("fromKind")
            tk = row.get("toKind")
            if not (pred and fk and tk):
                continue
            if (pred, fk, tk) in seen_core:
                continue
            end_ns = {_kind_ns(fk), _kind_ns(tk)}
            foreign = end_ns - {ns_low, "core"}
            if foreign:
                # Option A + Explicit Cross-Pack: foreign pack must be declared
                # in depends_on, loaded in registry, and installed on the graph.
                if not (foreign <= deps_low):
                    continue
                if not all(q in packs_by_low for q in foreign):
                    continue
                if bound_low is not None and not (foreign <= bound_low):
                    continue
            vocab = frozenset({ns_low, "core"} | foreign)
            active.append({
                **row,
                "pack": ns,
                "effective_direction": effective_direction(row),
                "vocab_namespaces": vocab,
            })

    # Include non-restating ontology.hierarchies[] declarations via the single
    # existing resolver (pack_hierarchy.declared_hierarchy) so a pack's own
    # hierarchy (e.g. venture's `Program -> Asset` hasPart) is authorized.
    try:
        from tortoise.pack_hierarchy import declared_hierarchy

        hier_rows = declared_hierarchy(reg)
    except Exception:  # noqa: BLE001, RUF100
        hier_rows = ()
    for dh in hier_rows:
        if getattr(dh, "restates_relation", False):
            continue
        ns_low = str(dh.pack).lower()
        if bound_low is not None and ns_low not in bound_low:
            continue
        pack_obj = packs_by_low.get(ns_low, (None, None))[1]
        deps_low = {str(d).lower() for d in (getattr(pack_obj, "depends_on", None) or ())}
        end_ns = {_kind_ns(dh.from_kind), _kind_ns(dh.to_kind)}
        foreign = end_ns - {ns_low, "core"}
        if foreign:
            if not (foreign <= deps_low):
                continue
            if not all(q in packs_by_low for q in foreign):
                continue
            if bound_low is not None and not (foreign <= bound_low):
                continue
        if (dh.predicate, dh.from_kind, dh.to_kind) in seen_core:
            continue
        h_row = {
            "predicate": dh.predicate,
            "fromKind": dh.from_kind,
            "toKind": dh.to_kind,
            "mechanism": dh.mechanism or "IMPL",
            "semantics": dh.predicate,
        }
        active.append({
            **h_row,
            "pack": dh.pack,
            "effective_direction": effective_direction(h_row),
            "vocab_namespaces": frozenset({ns_low, "core"} | foreign),
        })
    return active


def _canonical_predicate(predicate: str, active_rules: list[dict[str, Any]]) -> str:
    """Resolve case/underscore variants against active rule predicates."""
    if not active_rules:
        return predicate
    exact = {r["predicate"] for r in active_rules if isinstance(r.get("predicate"), str)}
    if predicate in exact:
        return predicate
    folded = predicate.replace("_", "").replace("-", "").lower()
    for p in exact:
        if p.replace("_", "").replace("-", "").lower() == folded:
            return p
    return predicate


def allowed_relations_for_pair(
    from_kind: str | None,
    to_kind: str | None,
    *,
    bound_ns: frozenset[str] | None = None,
    registry: Any = None,
) -> list[dict[str, Any]]:
    """Return declared relations (manifest + ``CORE_RELATIONS``) matching pair.

    Excludes synthetic universal stewardship rules so D5 guidance and AX
    alternative suggestions reflect explicit schema declarations only.
    """
    if _is_unknown_kind(from_kind) or _is_unknown_kind(to_kind):
        return []
    reg = _get_registry(registry)
    if reg is None:
        return []
    f_low = from_kind.strip().lower()  # type: ignore[union-attr]
    t_low = to_kind.strip().lower()  # type: ignore[union-attr]
    out: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    for row in relations_for_namespaces(reg, bound_ns):
        pred = row.get("predicate")
        fk = row.get("fromKind")
        tk = row.get("toKind")
        if not (pred and fk and tk):
            continue
        if (f_low in _closure_for_declared(reg, fk)
                and t_low in _closure_for_declared(reg, tk)):
            key = (pred, fk, tk)
            if key not in seen:
                seen.add(key)
                out.append(row)
    return out


def _format_mismatch_message(
    *,
    predicate: str,
    from_kind: str,
    to_kind: str,
    declared_pairs: tuple[tuple[str, str], ...],
    alternatives: tuple[str, ...],
    is_reversed: bool,
    surface: str = "",
    direction: str | None = None,
) -> str:
    prefix = f"{surface}: " if surface else ""
    dir_note = " (reversed orientation)" if is_reversed else ""
    pairs_text = ", ".join(f"{fk} -> {tk}" for fk, tk in declared_pairs[:8])
    if len(declared_pairs) > 8:
        pairs_text += f", ... (+{len(declared_pairs) - 8} more)"
    actions: list[str] = []
    if is_reversed:
        if direction == "<-":
            actions.append(
                f"Swap the endpoints to `{to_kind} --{predicate}--> {from_kind}`"
            )
        else:
            actions.append(
                f"Swap the endpoints to `{to_kind} --{predicate}--> {from_kind}` "
                f"(or pass `direction=\"<-\"`)"
            )
    if alternatives:
        actions.append(
            f"or use a declared predicate for `{from_kind} -> {to_kind}`: "
            + ", ".join(sorted(alternatives))
        )
    elif not is_reversed:
        actions.append(
            f"no pack relation is declared specifically for `{from_kind} -> {to_kind}`"
        )
    actions.append(
        f"(pack override: set `extraction.enforcement.relations.{predicate}: warn` to downgrade)"
    )
    return (
        f"{prefix}Refused `{predicate}` for `{from_kind} -> {to_kind}`{dir_note}: "
        f"declared pairs are [{pairs_text}], actual kinds are `{from_kind} -> {to_kind}`. "
        + "; ".join(actions)
    )


_CORE_LAYER_NAMES = frozenset({"object", "subject", "event", "point", "document", "source"})


def _endpoint_matches_declared(
    reg: Any,
    declared_kind: str,
    actual_kind_low: str,
    actual_label: str | None,
) -> bool:
    if actual_kind_low in _closure_for_declared(reg, declared_kind):
        return True
    decl_low = declared_kind.strip().lower()
    if decl_low.startswith("core:"):
        decl_low = decl_low.partition(":")[2]
    if decl_low in _CORE_LAYER_NAMES and actual_label:
        return actual_label.strip().lower() == decl_low
    return False


def _pure_point_kinds_and_pack_points(reg: Any) -> tuple[frozenset[str], frozenset[str]]:
    from tortoise.pack_registry import CANONICAL_OBJECT_KINDS, CANONICAL_POINT_KINDS

    pure_base = {k.lower() for k in (CANONICAL_POINT_KINDS - CANONICAL_OBJECT_KINDS)}
    pure = set(pure_base) | {f"core:{k}" for k in pure_base}
    point_axis = set(pure) | {"point", "core:point"}
    if reg is not None:
        for ns, pack in getattr(reg, "packs", {}).items():
            ns_low = str(ns).lower()
            for pk in getattr(pack, "point_kinds", None) or ():
                pk_low = str(pk).strip().lower()
                if pk_low:
                    point_axis.add(pk_low)
                    point_axis.add(f"{ns_low}:{pk_low}")
    return frozenset(pure), frozenset(point_axis)


# An Object can also carry a stray pointKind. Only its own kind identifies
# an endpoint, both at write time and when diagnosing historical records.
TEST_ENDPOINT_FIELDS = {"Object": "objectKind", "Event": "eventKind", "Point": "pointKind"}


def structural_endpoint_kind(predicate: str, endpoint: dict) -> str | None:
    props = endpoint.get("properties") or {}
    if predicate != "tests":
        return extract_kind_from_props(props)
    key = TEST_ENDPOINT_FIELDS.get(endpoint.get("label", ""))
    value = props.get(key) if key else None
    return value if isinstance(value, str) else None


def valid_test_target_shape(source: str | None, target: str | None, operator: bool | None) -> bool:
    """Immutable carrier shape, independent of today's installed packs (#17200)."""
    return source in ("Object", "Event") and target == "Point" and not operator


def _test_target_verdict(
    reg: Any, from_kind: str | None, to_kind: str | None,
    from_label: str | None, to_label: str | None, from_is_operator: bool | None,
    to_is_operator: bool | None, direction: str | None, surface: str,
) -> KindPairVerdict:
    # Positive binding only. In particular, a legacy plan Point cannot act
    # as a plan Object. Use the existing SKOS closure for pack specializations.
    from tortoise.pack_registry import CORE_RELATIONS

    pairs = tuple((r["fromKind"], r["toKind"]) for r in CORE_RELATIONS
                  if r["predicate"] == "tests")
    # Reject reuse as a label on the operator, direct and ingest paths.
    if surface not in ("", "create_edge", "DirectEdgeCreated.replay"):
        return KindPairVerdict(
            "mismatch", "tests", from_kind, to_kind, declared_pairs=pairs,
            message=f"{surface}: tests is structural. Use link_entities('tests', work_id, statement_id).",
        )
    if (reg is not None
            and direction in (None, "->") and not from_is_operator
            and valid_test_target_shape(from_label, to_label, to_is_operator)
            and isinstance(from_kind, str) and isinstance(to_kind, str)
            and not _is_unknown_kind(from_kind) and not _is_unknown_kind(to_kind)):
        for fk, tk in pairs:
            source_layer = "Event" if fk == "core:experiment" else "Object"
            if (from_label == source_layer
                    and from_kind.strip().lower() in _closure_for_declared(reg, fk)
                    and to_kind.strip().lower() in _closure_for_declared(reg, tk)):
                return KindPairVerdict("ok", "tests", from_kind, to_kind, matched_pack="core")
    return KindPairVerdict(
        "mismatch", "tests", from_kind, to_kind, declared_pairs=pairs,
        message=(f"{surface}: tests requires a structural link from a WorkItem or plan "
                 "Object or an experiment Event to a non-operator statement Point "
                 f"(got {from_label} {from_kind} -> {to_label} {to_kind}). "
                 + ("Kind registry unavailable." if reg is None else "")),
    )


def kind_pair_verdict(
    *,
    predicate: str | None,
    from_kind: str | None,
    to_kind: str | None,
    from_label: str | None = None,
    to_label: str | None = None,
    direction: str | None = None,
    bound_ns: frozenset[str] | None = None,
    registry: Any = None,
    surface: str = "",
    from_is_operator: bool | None = None,
    to_is_operator: bool | None = None,
) -> KindPairVerdict:
    """Evaluate endpoint-kind binding for ``(predicate, from_kind, to_kind)``."""
    if not predicate or not isinstance(predicate, str) or not predicate.strip():
        return KindPairVerdict(
            verdict="unbound",
            predicate=str(predicate or ""),
            from_kind=from_kind,
            to_kind=to_kind,
        )
    from tortoise.relation_guards import _fold

    reg = _get_registry(registry)
    if _fold(predicate) == "tests":
        return _test_target_verdict(
            reg, from_kind, to_kind, from_label, to_label,
            from_is_operator, to_is_operator, direction, surface,
        )
    if reg is None:
        return KindPairVerdict(
            verdict="unbound",
            predicate=predicate,
            from_kind=from_kind,
            to_kind=to_kind,
        )

    active = relations_for_namespaces(reg, bound_ns)
    stewardship = list(CORE_UNIVERSAL_STEWARDSHIP_RULES)
    composition = list(CORE_UNIVERSAL_COMPOSITION_RULES)
    canon = _canonical_predicate(predicate.strip(), active + stewardship + composition)
    matching_rules = [r for r in active if r.get("predicate") == canon]
    steward_rules = [r for r in stewardship if r.get("predicate") == canon]
    comp_rules = [r for r in composition if r.get("predicate") == canon]
    all_rules = matching_rules + steward_rules + comp_rules
    if not all_rules:
        return KindPairVerdict(
            verdict="unbound",
            predicate=canon,
            from_kind=from_kind,
            to_kind=to_kind,
        )

    if _is_unknown_kind(from_kind) or _is_unknown_kind(to_kind):
        return KindPairVerdict(
            verdict="unknown_kind",
            predicate=canon,
            from_kind=from_kind,
            to_kind=to_kind,
        )

    f_clean = from_kind.strip()  # type: ignore[union-attr]
    t_clean = to_kind.strip()  # type: ignore[union-attr]
    f_low = f_clean.lower()
    t_low = t_clean.lower()

    # Pure epistemic :Point claim exemption for non-Point-axis predicates:
    # `statement --addresses--> statement` / `statement --measuredBy--> core:goal`
    # remain unbound while Point-axis pack rules (e.g. `agent-ops:groundedIn`)
    # still enforce strictly.
    pure_points, point_axis = _pure_point_kinds_and_pack_points(reg)
    if f_low in pure_points or t_low in pure_points:
        has_point_rule = any(
            str(r.get("fromKind") or "").strip().lower() in point_axis
            or str(r.get("toKind") or "").strip().lower() in point_axis
            for r in all_rules
        )
        if not has_point_rule:
            return KindPairVerdict(
                verdict="unbound",
                predicate=canon,
                from_kind=f_clean,
                to_kind=t_clean,
            )

    def _match_rules(
        rules: list[dict[str, Any]],
        fk_low: str,
        tk_low: str,
        fl: str | None,
        tl: str | None,
    ) -> dict[str, Any] | None:
        for rule in rules:
            if (_endpoint_matches_declared(reg, rule["fromKind"], fk_low, fl)
                    and _endpoint_matches_declared(reg, rule["toKind"], tk_low, tl)):
                return rule
        return None

    # Orientation dispatch (#11656):
    # - `direction != "<-"`: match strictly forward `(from, to)` against all rules.
    # - `direction == "<-"`:
    #   1. First check rules whose declared or semantics-derived direction is
    #      `"<-"` in forward order `(from, to)`.
    #   2. Next check rules that do NOT carry an explicit row-level
    #      `direction: "<-"` in swapped order `(to, from)`.
    #   3. Fall through to the matching orientation for open-association,
    #      reversal, and mismatch reporting.
    if direction != "<-":
        hit = _match_rules(all_rules, f_low, t_low, from_label, to_label)
        if hit is not None:
            return KindPairVerdict(
                verdict="ok",
                predicate=canon,
                from_kind=f_clean,
                to_kind=t_clean,
                matched_pack=hit.get("pack"),
            )
        j_f, j_t, j_fl, j_tl = f_clean, t_clean, from_label, to_label
    else:
        rev_effective_rules = [
            r for r in all_rules
            if r.get("effective_direction") == "<-" or r.get("direction") == "<-"
        ]
        hit = _match_rules(rev_effective_rules, f_low, t_low, from_label, to_label)
        if hit is not None:
            return KindPairVerdict(
                verdict="ok",
                predicate=canon,
                from_kind=f_clean,
                to_kind=t_clean,
                matched_pack=hit.get("pack"),
            )
        swappable_rules = [r for r in all_rules if r.get("direction") != "<-"]
        hit = _match_rules(swappable_rules, t_low, f_low, to_label, from_label)
        if hit is not None:
            return KindPairVerdict(
                verdict="ok",
                predicate=canon,
                from_kind=t_clean,
                to_kind=f_clean,
                matched_pack=hit.get("pack"),
            )
        forward_only_rules = [
            r for r in all_rules
            if r.get("effective_direction") != "<-" and r.get("direction") != "<-"
        ]
        if _match_rules(forward_only_rules, f_low, t_low, from_label, to_label) is not None:
            j_f, j_t, j_fl, j_tl = t_clean, f_clean, to_label, from_label
        elif rev_effective_rules:
            j_f, j_t, j_fl, j_tl = f_clean, t_clean, from_label, to_label
        else:
            j_f, j_t, j_fl, j_tl = t_clean, f_clean, to_label, from_label
    j_f_low, j_t_low = j_f.lower(), j_t.lower()

    if canon in OPEN_ASSOCIATION_PREDICATES:
        return KindPairVerdict(
            verdict="unbound",
            predicate=canon,
            from_kind=j_f,
            to_kind=j_t,
        )

    # Reverse match check.
    declared_pairs = tuple(
        dict.fromkeys((r["fromKind"], r["toKind"]) for r in all_rules)
    )
    is_reversed = any(
        _endpoint_matches_declared(reg, r["fromKind"], j_t_low, j_tl)
        and _endpoint_matches_declared(reg, r["toKind"], j_f_low, j_fl)
        for r in all_rules
    )
    if is_reversed:
        alts = tuple(
            dict.fromkeys(
                r["predicate"]
                for r in allowed_relations_for_pair(
                    j_f, j_t, bound_ns=bound_ns, registry=reg
                )
            )
        )
        msg = _format_mismatch_message(
            predicate=canon,
            from_kind=j_f,
            to_kind=j_t,
            declared_pairs=declared_pairs,
            alternatives=alts,
            is_reversed=True,
            surface=surface,
            direction=direction,
        )
        return KindPairVerdict(
            verdict="mismatch",
            predicate=canon,
            from_kind=j_f,
            to_kind=j_t,
            reversed=True,
            declared_pairs=declared_pairs,
            alternatives=alts,
            message=msg,
        )

    # Option A + Explicit Cross-Pack scope test:
    # Mismatch ONLY when both actual endpoints lie inside an active rule's
    # declared vocabulary ({core}, {P, core}, or {P, Q, core} when both P & Q
    # are installed).
    f_ns = _endpoint_namespaces(j_f, reg)
    t_ns = _endpoint_namespaces(j_t, reg)
    in_scope = any(
        bool(f_ns & r["vocab_namespaces"]) and bool(t_ns & r["vocab_namespaces"])
        for r in matching_rules
    )
    if not in_scope and steward_rules:
        # Universal stewardship predicates (`ownedBy`/`managedBy`/`authoredBy`)
        # bind on any known entity pair (e.g. `core:goal --ownedBy--> core:goal`
        # or `dev:api --ownedBy--> dev:database` must mismatch).
        in_scope = bool(f_ns) and bool(t_ns)

    if not in_scope:
        return KindPairVerdict(
            verdict="unbound",
            predicate=canon,
            from_kind=j_f,
            to_kind=j_t,
        )

    alts = tuple(
        dict.fromkeys(
            r["predicate"]
            for r in allowed_relations_for_pair(
                j_f, j_t, bound_ns=bound_ns, registry=reg
            )
        )
    )
    msg = _format_mismatch_message(
        predicate=canon,
        from_kind=j_f,
        to_kind=j_t,
        declared_pairs=declared_pairs,
        alternatives=alts,
        is_reversed=False,
        surface=surface,
        direction=direction,
    )
    return KindPairVerdict(
        verdict="mismatch",
        predicate=canon,
        from_kind=j_f,
        to_kind=j_t,
        reversed=False,
        declared_pairs=declared_pairs,
        alternatives=alts,
        message=msg,
    )


def resolve_kind_pair_severity(
    predicate: str,
    *,
    bound_ns: frozenset[str] | None = None,
    registry: Any = None,
) -> str:
    """Resolve explicit ``extraction.enforcement.relations[predicate]`` over active packs.

    Defaults to ``"block"`` when no active pack explicitly sets a level for
    *predicate* (#11656 D1; ``OVERRIDES`` #1934's warn-not-block default for
    declared-pair contradictions).
    """
    reg = _get_registry(registry)
    if reg is None:
        return "block"
    packs = getattr(reg, "packs", {}) or {}
    bound_low = {str(n).lower() for n in bound_ns} if bound_ns is not None else None
    best: str | None = None
    best_sev = -1
    for ns, pack in packs.items():
        if bound_low is not None and str(ns).lower() not in bound_low:
            continue
        extraction = getattr(pack, "extraction", None) or {}
        if not isinstance(extraction, dict):
            continue
        enforcement = extraction.get("enforcement") or {}
        if not isinstance(enforcement, dict):
            continue
        rels = enforcement.get("relations") or {}
        if not isinstance(rels, dict):
            continue
        lv = rels.get(predicate)
        if lv in _VALID_LEVELS and _SEV_ORDER[lv] > best_sev:
            best = lv
            best_sev = _SEV_ORDER[lv]
            if best == "block":
                break
    return best if best is not None else "block"


def enforce_kind_pair(
    *,
    predicate: str | None,
    from_kind: str | None,
    to_kind: str | None,
    from_label: str | None = None,
    to_label: str | None = None,
    bound_ns: frozenset[str] | None = None,
    registry: Any = None,
    direction: str | None = None,
    replay: bool = False,
    stats: dict[str, int] | None = None,
    mismatch_sink: list[dict[str, Any]] | None = None,
    surface: str = "",
    from_is_operator: bool | None = None,
    to_is_operator: bool | None = None,
) -> KindPairVerdict:
    """Check, record, and (on live ``block``) refuse a kind-pair mismatch."""
    verdict = kind_pair_verdict(
        predicate=predicate,
        from_kind=from_kind,
        to_kind=to_kind,
        from_label=from_label,
        to_label=to_label,
        direction=direction,
        bound_ns=bound_ns,
        registry=registry,
        surface=surface,
        from_is_operator=from_is_operator,
        to_is_operator=to_is_operator,
    )
    if stats is not None:
        stats[verdict.verdict] = stats.get(verdict.verdict, 0) + 1
    if verdict.verdict == "mismatch":
        from tortoise.enforcement import emit_violation

        emit_violation(
            code="kind_pair_mismatch",
            relation=verdict.predicate,
            detail=verdict.message,
        )
        if mismatch_sink is not None:
            mismatch_sink.append({
                "predicate": verdict.predicate,
                "from_kind": verdict.from_kind,
                "to_kind": verdict.to_kind,
                "reversed": verdict.reversed,
                "declared_pairs": [list(p) for p in verdict.declared_pairs],
                "alternatives": list(verdict.alternatives),
                "surface": surface,
                "message": verdict.message,
            })
        if not replay:
            sev = resolve_kind_pair_severity(
                verdict.predicate, bound_ns=bound_ns, registry=registry
            )
            if verdict.predicate == "tests" or sev == "block":
                raise KindPairViolationError(verdict)
    return verdict
