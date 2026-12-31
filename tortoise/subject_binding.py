"""#1370 — write-time, confidence-gated, fail-closed Point and Event topic binding.

**The contract (owner-locked, #1353 D10 + #1370 design comments):**

- Binding happens at **write time**, never at query time.
- **Fail-closed: no subject > wrong subject.** If extraction is unsure, the
  point is left UNBOUND — an absent subject is honest, a wrong one is not.
- The subject is a **≤1-hop** fact: a direct ``(Point)-[:aboutSubject]->``
  ``(Subject)`` edge (or the point's event's edge, resolved by #1353's read
  path). Never derived through operator chains.
- Bindings are **journaled** (auditable, replayable, fixable via the existing
  edge/supersede machinery). A refusal is recorded, never silently dropped
  — **for journal-configured SDKs**. ``_emit_event`` is a no-op on a
  journal-less SDK; the hosted lane becomes journal-configured when
  ``TORTOISE_EVENT_LOG_BASE_DIR`` is set (#4240), and stays journal-less
  otherwise (``hosted_api._make_sdk`` / ``_data_sdk``). On a journal-less
  lane refusals are live-only and NOT recorded: the same qualifier
  ``session_link.py`` carries for #3664 applies here. ``live == rebuild`` is
  likewise scoped to journal-configured SDKs.

**This module is the ONLY confidence-gated ``aboutSubject`` producer.** The
legacy ``about_entities`` channel is *topic annotation*, not attribution — it
must not emit ``aboutSubject`` (an un-gated producer would bypass the gate and
the #1353 read surface cannot tell the two apart). The capture seams therefore
*skip* subject-kind names in their ``about_entities`` resolvers. That skip is
deliberate for Events too. Only an explicit, confidence-gated slot can
supply an Event's Subject topic. Neither channel implies agency or choice.

**Identity is resolved by the shared resolver.** A slot carries a NAME — a
mutable natural key — so ``_resolve_target`` resolves it through
``entity_identity.resolve_entity_id`` (#5509): exactly ONE **live** holder, or
nothing. Two live same-name carriers is a REFUSAL (the resolver records the
non-folded entry; the slot stays unbound), and a name held only by a TERMINAL
carrier is refused too (D2 ``single_terminal_holder_reference``) — the binder
used to hand ``link_entity`` a superseded node's id and attribute a fresh claim
to a dead entity. The slot and its target still cannot disagree on NAME (the
coordinate is the name); they CAN disagree on KIND: a slot whose declared kind
differs from the resolved node's stored ``subjectKind``/``objectKind`` is
REFUSED fail-closed rather than bound to a node the read surface would then
report with a contradicting kind.

**Malformed slots** (a non-dict/non-model entry, a blank name, a non-list role
value) are refused with a warning and a journaled refusal record — never a
silent drop (T4/D6) and never a raise.

**Tri-state gate (D4):** ``bound`` ≥ τ_hi / ``suspected`` ∈ [τ_lo, τ_hi) /
``unbound`` < τ_lo. The suspected band is *tracked* (journaled) but writes no
edge. Thresholds default to τ_hi=0.7 / τ_lo=0.4 (D4 "start ~0.6–0.7") and are
env-overridable; they are load-bearing, not decorative.

**Vocabulary (D2):** the declared subject kinds are the keys of
``extractor_v2.SUBJECTS``, DECLARED once in ``kind_layers`` (#9964) and
re-exported by this module — ``other`` is deliberately NOT bindable — it is the
fail-closed NIL bucket (``known_kinds("subjectKind")`` resolves empty; the
ONTOLOGY §5 ``other`` is a catch-all, not an identity). ``is_subject_kind``
delegates to ``kind_layers.declares_subject`` and accepts a declared key
EXACTLY, or its bare form when the declared key is in the ``core:`` namespace —
never an arbitrary/foreign namespace, never a leading-colon form, and never a
case/whitespace variant (T2). Unknown kinds are never invented into a Subject.
"""
from __future__ import annotations

import json
import logging
import math
import os
from contextlib import nullcontext
from typing import Any

logger = logging.getLogger(__name__)

# ── Thresholds (D4) ───────────────────────────────────────────────────────
DEFAULT_TAU_HI = 0.7
DEFAULT_TAU_LO = 0.4

BOUND = "bound"
SUSPECTED = "suspected"
UNBOUND = "unbound"

#: #4889 — the fail-loud reason for a structurally-empty `SearchResult.subject`,
#: beside the producer it describes. ⛔ It lives HERE and not in `search_engine`
#: since #13103: two guards could not both hold in that one file — the marker
#: must NAME the object-side predicate (tests/test_subject_layer_read_surfaces_4889
#: asserts the tokens) while docs/architecture/STORAGE-ARCHITECTURE.md §13's
#: headline sentence put `search_engine.py` at ZERO occurrences of that word as
#: the whole evidence for the `#7948` ruling. ⛔ That sentence's re-run arm was
#: DELETED with `#15474`, and the `#7948` census was DELETED by `#14948` /
#: `#15732`, so §13's read-site rows are hand-measured prose now and nothing reds
#: a spelling in `search_engine` — only the token assertion above is still live.
#: `search_engine` re-exports this name, so no importer changes.
#: #4889 — the fail-loud reason for a structurally-empty ``SearchResult.subject``.
#:
#: ``subject`` is read from ``aboutSubject`` edges. When the graph has no
#: ``aboutSubject`` producer reachable, the field is silently *absent* on every
#: hit — indistinguishable from "this point has no subject". Measured
#: read-only 2026-09-23: the whole edge inventory of the dogfood graph
#: (37,535 Points) holds **0** ``aboutSubject`` edges and **1** ``:Subject``
#: node, because the capture entity spine stores SUBJECT-kind entities as
#: ``:Object`` (issue #4934) and the document-path Subject writer is ON by
#: default since #4938 — but it writes ``(document :Source)-[:aboutSubject]->
#: (:Subject)`` edges, which this probe deliberately does NOT count because
#: they cannot resolve a Point's ``subject`` field. The marker self-clears as
#: soon as any Point/Event-sourced ``aboutSubject`` edge exists.
#:
#: ⛔ THE WORDING IS ABOUT WHAT THE PROBE MEASURED, NOT ABOUT A MISSING
#: PRODUCER. It used to say "no reachable producer" and name #1370/#1509 as
#: the tracked producers — both CLOSED (2026-09-26, 2026-10-10) while the
#: producer they describe is on `main` and is called on both capture lanes:
#: `subject_binding.bind_point_subjects`, which `docs/ONTOLOGY.md` §3.2 names
#: as "the only confidence-gated aboutSubject producer". It binds only a
#: DECLARED §5 Subject kind (`is_subject_kind` → `kind_layers.declares_subject`:
#: organization/team/role/legalPerson/naturalPerson/agent — `other` is the NIL
#: bucket and `declares_subject` REFUSES it, so it is not in this list), and the
#: capture spine routes SUBJECT-kind entities to `:Object` (#4934) — so a claim
#: about a tool or a project attaches as `aboutObject` and this probe is
#: correctly empty. A reader sent to two closed issues by a loud message chases
#: a producer that is present and has already run.
SUBJECT_BINDING_UNAVAILABLE = (
    "no Point or Event on this graph carries an aboutSubject edge, so "
    "'subject' is structurally empty rather than unknown. The producer is "
    "present — subject_binding.bind_point_subjects, the capture spine's "
    "confidence-gated binder — but it binds only DECLARED §5 Subject kinds "
    "(organization, team, role, legalPerson, naturalPerson, agent; `other` is "
    "the NIL bucket and is never bound), and the "
    "capture entity spine routes SUBJECT-kind entities to :Object (#4934), "
    "so claims attach their entities as aboutObject instead. A "
    "document-Source-sourced aboutSubject edge (#4938) cannot resolve a "
    "Point's subject and is not counted here."
)

#: roles this binder processes → (target label, edge type). The ``event`` slot
#: is deliberately absent: it binds CONTENT aboutness per the #1417 contract
#: (Point→aboutEvent), which this issue does not own.
_ROLE_TARGET = {
    "subject": ("Subject", "aboutSubject"),
    "object": ("Object", "aboutObject"),
}

#: The declared §5 Subject kind vocabulary — ``extractor_v2.SUBJECTS`` keys
#: EXACT, with ``other`` excluded on purpose (see module docstring). #9964: it is
#: DECLARED once, in ``kind_layers`` (the one authority for the kind↔layer
#: question), because the write doors now ask the same vocabulary whether a
#: Subject kind arrived at an Object door.
def _declared_subject_kinds() -> frozenset[str]:
    from tortoise.kind_layers import subject_kind_names
    return subject_kind_names()


def _normalize_kind(kind: Any) -> str:
    """Comparison form of a kind: strip a ``core:`` prefix and lowercase.

    Deliberately NOT a blind ``split(":")``: a foreign namespace must not be
    folded onto a declared bare name (``acme:team`` ≠ ``core:team``), so a
    stored kind from an arbitrary namespace still registers as a mismatch.
    """
    if kind is None:
        return ""
    k = str(kind).strip()
    if k.lower().startswith("core:"):
        k = k.split(":", 1)[1]
    return k.lower()


def subject_kind_names() -> frozenset[str]:
    """The bindable subject-kind vocabulary, EXACTLY as declared in
    ``extractor_v2.SUBJECTS`` (``other`` excluded). Public alias consumed by
    the drift test in ``tests/test_subject_binding_1370.py``, which pins this
    set against the extractor's declaration so the two cannot drift — and
    DERIVED from ``kind_layers`` (#9964), the one authority the write doors
    and the classifier's partition both read."""
    return _declared_subject_kinds()


def is_subject_kind(kind: Any, *,
                    installed_namespaces: Any = None) -> bool:
    """True iff ``kind`` names a DECLARED §5 Subject kind (D2).

    ``installed_namespaces`` (#5163) gates the pack-declared subject subtypes
    to the graph's installed pack set (``None`` = catalog union).

    Accepted EXACTLY: either a declared key (``core:team``), its bare form —
    only when the declared key lives in the ``core:`` namespace (``team``) — or
    a pack-declared ``:Subject`` subtype (``product-strategy:customer``,
    ``product-strategy:competitor`` — Wave 3D, owner-approved C2-A4, resolved
    through the classifier catalog's ``subjects`` section).
    A foreign namespace (``acme:team``, ``pack:role``, ``evil.org:naturalPerson``),
    a leading-colon form (``:team``), a case/whitespace variant of a declared
    key, ``other``, and ``None``/``""`` are all False (T2). Never invent a
    Subject from an arbitrary namespace.

    #9964: DELEGATED to ``kind_layers.declares_subject`` — the ONE answer to
    "is this a Subject-layer kind". This predicate used to be a second answer
    (its own copy of the vocabulary and its own matching rules), which is how
    the write path could disagree with the classifier's partition about a
    kind's layer. The T2 contract above is unchanged and pinned by
    ``tests/test_subject_binding_1370.py``.
    """
    from tortoise.kind_layers import declares_subject
    return declares_subject(kind, installed_namespaces=installed_namespaces)


def _as_float(value: Any) -> float | None:
    """Coerce a slot confidence to a finite float, or None (fail-closed).

    Delegates to the shared ``session_link.coerce_confidence`` so the binder,
    the live writer and the replay fold cannot disagree on what a usable
    confidence is (bool/NaN/±inf/overflow/out-of-[0,1] ⇒ None).
    """
    from tortoise.session_link import coerce_confidence
    return coerce_confidence(value)


def decide_binding(confidence: Any, *, tau_hi: float = DEFAULT_TAU_HI,
                   tau_lo: float = DEFAULT_TAU_LO) -> str:
    """The tri-state confidence gate (pure).

    Returns ``bound`` / ``suspected`` / ``unbound``. A non-numeric, NaN,
    out-of-range or missing confidence is ``unbound`` (fail-closed).
    """
    c = _as_float(confidence)
    if c is None:
        return UNBOUND
    if c >= tau_hi:
        return BOUND
    if c >= tau_lo:
        return SUSPECTED
    return UNBOUND


def resolve_thresholds(tau_hi: float | None = None,
                       tau_lo: float | None = None) -> tuple[float, float]:
    """Resolve thresholds: explicit arg > env (``TORTOISE_SUBJECT_TAU_HI`` /
    ``TORTOISE_SUBJECT_TAU_LO``) > module default.

    Fail-closed validation (F11/G3): the resolved pair must be finite and
    satisfy ``0.0 < tau_hi <= 1.0`` and ``0.0 <= tau_lo <= tau_hi``. A
    parseable-but-out-of-range value (``TAU_HI=0`` / ``-1``), an ALL-ZERO
    pair (``TAU_HI=0.0`` with ``TAU_LO=0.0`` — the G3 fail-open), an inverted
    pair, and NaN/inf are all rejected — a warning is logged and the SHIPPED
    defaults are used. An unvalidated out-of-range/zero ``tau_hi`` would make
    a zero-confidence slot ``bound`` and turn the gate fail-open.
    """
    default = (DEFAULT_TAU_HI, DEFAULT_TAU_LO)

    def _pick(value, env_name, fallback):
        if value is None:
            raw = os.environ.get(env_name, "").strip()
            if not raw:
                return fallback, True
            try:
                value = float(raw)
            except ValueError:
                logger.warning("%s=%r is not a number — using defaults",
                               env_name, raw)
                return fallback, False
        try:
            f = float(value)
        except (TypeError, ValueError, OverflowError):
            logger.warning("%s=%r is unusable — using defaults",
                           env_name, value)
            return fallback, False
        if not math.isfinite(f):
            logger.warning("%s=%r is not finite — using defaults",
                           env_name, value)
            return fallback, False
        return f, True

    hi, hi_ok = _pick(tau_hi, "TORTOISE_SUBJECT_TAU_HI", DEFAULT_TAU_HI)
    lo, lo_ok = _pick(tau_lo, "TORTOISE_SUBJECT_TAU_LO", DEFAULT_TAU_LO)
    # G3: `tau_hi` must be STRICTLY positive. `0.0 <= lo <= hi <= 1.0`
    # admitted the `(0.0, 0.0)` pair, under which a 0.0-confidence slot is
    # `bound` and an edge is written — the gate fails open.
    if not (hi_ok and lo_ok) or not (0.0 < hi <= 1.0 and 0.0 <= lo <= hi):
        logger.warning(
            "subject_binding: invalid thresholds (tau_lo=%r, tau_hi=%r) — "
            "fail-closed to the shipped defaults %r", lo, hi, default)
        return default
    return hi, lo


# ── Slot reading (dict payload OR ParticipantSlots model) ─────────────────

def _role_entries(slots: Any, role: str) -> list[Any]:
    if slots is None:
        return []
    value = slots.get(role) if isinstance(slots, dict) else getattr(slots, role, None)
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return list(value)
    logger.warning("subject_binding: slots.%s is %s, not a list — dropped",
                   role, type(value).__name__)
    return []


def _entry_fields(entry: Any) -> tuple[str, str, Any]:
    """(name, kind, confidence) for a slot entry (dict or model). Best-effort:
    a malformed entry yields blanks and is skipped by the caller.

    ``kind`` is returned RAW (no whitespace normalization) — the D2/T2 gate
    (``is_subject_kind``) compares the exact declared key, so normalizing here
    would hand the gate a value the caller never supplied and make a
    whitespace-variant kind bind. Normalization for the *post-gate* stored-kind
    comparison lives in ``_normalize_kind``, applied only after the gate has
    already accepted the raw value.
    """
    if isinstance(entry, dict):
        return (str(entry.get("name") or "").strip(),
                str(entry.get("kind") or ""),
                entry.get("confidence"))
    return (str(getattr(entry, "name", "") or "").strip(),
            str(getattr(entry, "kind", "") or ""),
            getattr(entry, "confidence", None))


def _journal_refusal(sdk, source_label: str, source_id: str, *, role: str, name: str, kind: str,
                     confidence: Any, outcome: str, reason: str) -> None:
    """Record an attempted-and-refused binding (D6: a tracked state, never a
    silent drop). Best-effort — journaling never sinks the commit."""
    if sdk is None:
        return
    try:
        sdk._emit_event(
            "EntityBindingRefused", id=source_id, source_label=source_label,
            source_id=source_id, **({"point_id": source_id} if source_label == "Point" else {}),
            role=role, name=name, kind=kind,
            # Fail-closed/honest: a NaN/inf/overflow/out-of-range value is
            # recorded as None, never as an unusable number.
            confidence=_as_float(confidence),
            outcome=outcome, reason=reason)
    except Exception:  # noqa: BLE001, RUF100 — journaling is best-effort
        logger.warning("subject_binding: refusal journal emit failed for %s",
                       source_id, exc_info=True)


def _resolve_target(proj, label: str, name: str) -> tuple[str | None, str | None]:
    """Resolve ``name`` to exactly one LIVE ``:label`` node; ``(id, kind)``.

    Never mints: an unresolved name is a refusal (D8 — the fail-open name-stub
    path is not reachable from the binder). The returned id is ONLY the
    ``{id:...}`` identity ``link_entity`` can address — an id-less/``eventId``-only
    legacy stub is unresolved (G1), never offered as a target nothing can link
    to. ``kind`` is the resolved node's
    stored ``subjectKind`` (Subject) / ``objectKind`` (Object) when present and
    non-blank, else None — the binder compares it against the slot's declared
    kind fail-closed (F10).

    ROUTE-THEN-REFUSE (#5509): the name is resolved by
    ``entity_identity.resolve_entity_id``, the ONE place that answers "which
    identity does this name mean". The former `LIMIT 2` probe had no status
    predicate, so a name held by exactly ONE **terminal** carrier resolved to
    that terminal node — measured: a fresh claim was bound to a ``superseded``
    Subject. The resolver refuses that (D2) and records it, and refuses two live
    same-name carriers instead of picking one. Both refusals surface here as
    ``(None, None)`` → the caller's existing ``unresolved`` path (warned +
    journaled), so a refusal is never a silent drop.

    ``resolve_entity_id`` is an id-OR-name resolver (an exact id match wins —
    the resolver's documented precedence). A slot name that happens to equal
    another node's id therefore resolves to that id's node; that is the one
    identity rule every surface uses, and re-deciding it here is the drift
    #3633 exists to prevent.
    """
    from tortoise.entity_identity import (
        AmbiguousEntityName,
        UnaddressableEntityName,
        resolve_entity_id_same_entity,
    )

    kind_prop = "subjectKind" if label == "Subject" else "objectKind"
    try:
        # #12120: over the WRITER's folded union. The raw resolver missed a
        # spelling the create door had resolved onto this entity, so the slot
        # was left unbound and journaled as unresolved.
        target_id = resolve_entity_id_same_entity(proj.g, label, name)
    except (AmbiguousEntityName, UnaddressableEntityName):
        # Ambiguous (2+ live carriers) or a single id-less holder: both are
        # refusals the resolver already recorded; the slot is unbound.
        return None, None
    if not target_id:
        # Absent, or held only by terminal carriers (D2 — refused + recorded).
        return None, None
    # The kind is a PROPERTY read of the id the resolver chose — id-keyed, so
    # it cannot re-introduce a name-keyed identity read.
    kind_rows = proj.g.query(
        f"MATCH (n:{label} {{id:$id}}) RETURN n.{kind_prop}",
        params={"id": target_id}).result_set
    stored = kind_rows[0][0] if kind_rows and kind_rows[0] else None
    return target_id, (stored if isinstance(stored, str) and stored.strip()
                       else None)


def _is_slot_entry(entry: Any) -> bool:
    """True when ``entry`` is a dict or a model carrying a slot shape.

    A JSON scalar (``None``/``str``/``int``) is NOT — the caller refuses it
    with a warning + a journaled record (T4/D6: never a silent drop).
    """
    return (isinstance(entry, dict)
            or hasattr(entry, "name") or hasattr(entry, "kind"))


def bind_point_subjects(proj, sdk, *, point_id: str, slots: Any,
                        tau_hi: float | None = None,
                        tau_lo: float | None = None) -> list[dict]:
    """Bind one Point's ``subject``/``object`` slots with the tri-state gate.

    Returns a per-slot outcome list ``[{role, name, kind, confidence, outcome,
    reason}]``. Writes an ``aboutSubject``/``aboutObject`` edge **only** for a
    ``bound`` subject-kind (resp. object-kind) slot that resolves to an
    existing target; every other outcome is journaled as a refusal.
    """
    return _bind_slots(proj, sdk, "Point", point_id, slots, tau_hi=tau_hi, tau_lo=tau_lo)


def bind_event_slots(proj, sdk, *, event_id: str, slots: Any,
                     from_record: bool = False) -> list[dict]:
    """Bind topics on an Event already written by capture or hosted commit."""
    return _bind_slots(proj, sdk, "Event", event_id, slots, from_record=from_record)


def _pg_event_target(sdk, scope: tuple[str, str], label: str, name: str,
                     visible: frozenset[str] | None) -> tuple[str | None, str | None]:
    """Resolve the union of name and alias holders before testing uniqueness."""
    from tortoise.entity_visibility import alias_key, filter_scoped_entity_payload
    from tortoise.ep_visibility import is_id_visible
    from tortoise.live import is_terminal_status
    from tortoise.record_serve import read_nodes_batch

    org_id, graph_id = scope
    table = {"Object": "public.object", "Subject": "public.subject"}[label]
    key = alias_key(name)

    def matches_alias(aliases: object) -> bool:
        return bool(key) and isinstance(aliases, list) and any(
            isinstance(alias, str) and alias_key(alias) == key for alias in aliases
        )

    names = set(sdk._lookup_entity_ids_by_name_in_record(label, name))
    with sdk._scoped_pg_record(org_id) as (conn, cur):
        cur.execute(
            f"SELECT node_key, props->'aliases' FROM {table} "
            "WHERE org_id = %s AND graph_id = %s "
            "AND jsonb_typeof(props->'aliases') IN ('array', 'string')",
            (org_id, graph_id),
        )
        pending = names | {
            node_key for node_key, aliases in cur
            if matches_alias([aliases] if isinstance(aliases, str) else aliases)
        }
        seen = set()
        targets = {}
        # A shared suffix (including an alias on the survivor) counts once.
        # Process each carrier once, so cycles cannot become live endpoints.
        for depth in range(32):
            if not pending:
                break
            rows = read_nodes_batch(conn, org_id=org_id, graph_id=graph_id,
                                    label=label, keys=pending, cur=cur)
            pending = set()
            for tid, props in rows.items():
                if not is_id_visible(tid, visible) or is_terminal_status(
                        props.get("status"), props.get("outdated"),
                        is_closed=props.get("isClosed"), stage_slot=props.get("pipelineSlot")):
                    continue
                if depth == 0 and tid not in names:
                    scoped = filter_scoped_entity_payload(props, visible_ids=visible, entity=True)
                    if not matches_alias(scoped.get("aliases")):
                        continue
                seen.add(tid)
                redirect = props.get("resolved_from")
                if redirect is not None:
                    if isinstance(redirect, str) and redirect:
                        pending.add(redirect)
                    continue
                targets[tid] = props.get("subjectKind" if label == "Subject" else "objectKind")
                if len(targets) > 1:
                    return None, None
            pending.difference_update(seen)
        if pending or not targets:
            return None, None
        return next(iter(targets.items()))


def _record_target(sdk, label: str, name: str, visible: frozenset[str] | None) -> tuple[str | None, str | None]:
    """Read a unique live target from the authoritative record, never a stale cache."""
    from tortoise.live import is_position_ended

    scope = sdk._pg_record_scope()
    if scope is not None:
        return _pg_event_target(sdk, scope, label, name, visible)

    tid = sdk._lookup_entity_id_by_name_in_record(label, name)
    if not tid:
        return None, None
    props = sdk._lookup_nodes_by_label_in_record([tid], labels=(label,)).get((label, tid))
    # The name lookup already excludes terminal statuses. Refuse closed positions
    # and stale carriers rather than binding a name to a retired identity.
    if not props or props.get("resolved_from") or is_position_ended(
            is_closed=props.get("isClosed"), stage_slot=props.get("pipelineSlot")):
        return None, None
    return tid, props.get("subjectKind" if label == "Subject" else "objectKind")


def _bind_slots(proj, sdk, source_label: str, source_id: str, slots: Any, *,
                tau_hi: float | None = None, tau_lo: float | None = None,
                from_record: bool = False) -> list[dict]:
    from tortoise.allowance_gate import has_cache_fold_denial
    from tortoise.ep_visibility import is_id_visible, resolve_visible_ids
    from tortoise.projection import _live_write_scope
    from tortoise.session_link import emit_entity_linked

    hi, lo = resolve_thresholds(tau_hi, tau_lo)
    outcomes: list[dict] = []
    if not source_id or slots is None:
        return outcomes
    is_event = source_label == "Event"
    roles = (*_ROLE_TARGET, "event") if is_event else tuple(_ROLE_TARGET)
    if not isinstance(slots, dict) and not any(hasattr(slots, role) for role in roles):
        logger.warning(
            "subject_binding: slots payload for %s is %s — neither a dict "
            "nor a slot model; no slots read", source_id, type(slots).__name__)
        return outcomes

    visible = resolve_visible_ids() if is_event else None
    denied = from_record and has_cache_fold_denial()

    def refuse(rec: dict, reason: str, outcome: str = UNBOUND, **details) -> None:
        _journal_refusal(sdk, source_label, source_id, **rec, outcome=outcome, reason=reason)
        rec.update(outcome=outcome, reason=reason, **details)

    for role in roles:
        for entry in _role_entries(slots, role):
            name, kind, confidence = _entry_fields(entry)
            rec = {"role": role, "name": name, "kind": kind, "confidence": confidence}
            outcomes.append(rec)
            if not _is_slot_entry(entry) or not name:
                logger.warning("subject_binding: %s slot entry for %s %s — refused",
                               role, source_id, "has a blank name" if _is_slot_entry(entry)
                               else f"is {type(entry).__name__}, not a dict/model")
                refuse(rec, "malformed_entry")
                continue
            if role == "event":
                # #1417 content references cannot become Event → Event edges.
                refuse(rec, "unsupported_role")
                continue
            if role == "subject" and not is_subject_kind(kind):
                refuse(rec, "kind_not_subject")
                continue
            outcome = decide_binding(confidence, tau_hi=hi, tau_lo=lo)
            if outcome != BOUND:
                refuse(rec, "confidence_band", outcome)
                continue

            label, edge_type = _ROLE_TARGET[role]
            target_id, stored_kind = (_record_target(sdk, label, name, visible) if from_record
                                      else _resolve_target(proj, label, name))
            if not target_id or not is_id_visible(target_id, visible):
                refuse(rec, "unresolved")
                continue
            target_kind = _normalize_kind(stored_kind)
            if ((is_event and not target_kind)
                    or (stored_kind is not None and target_kind != _normalize_kind(kind))):
                refuse(rec, "kind_mismatch", target_id=target_id, stored_kind=stored_kind)
                continue

            c = _as_float(confidence)
            # A missing edge is writable only if both endpoints exist. A
            # record-resolved pair may legitimately be absent from the cache.
            rows = [] if denied else proj.g.query(
                f"MATCH (s:{source_label} {{id:$sid}}), (t:{label} {{id:$tid}}) "
                f"OPTIONAL MATCH (s)-[r:{edge_type}]->(t) "
                "RETURN r IS NOT NULL, r.confidence",
                params={"sid": source_id, "tid": target_id}).result_set
            if not rows and not from_record:
                refuse(rec, "unresolved", target_id=target_id)
                continue
            present = bool(rows and rows[0][0])
            if is_event and present and rows[0][1] == c:
                rec.update(outcome=BOUND, reason="already_present", created=0,
                           target_id=target_id)
                continue

            link = dict(source_label=source_label, source_id=source_id,
                        target_id=target_id, target_label=label,
                        edge_type=edge_type, confidence=c)
            committed = emit_entity_linked(sdk, **link)
            if committed is False or (committed is None and (not rows or proj._journal_backed)):
                rec.update(outcome=UNBOUND, reason="journal_failed", target_id=target_id)
                continue

            # §17.1: only a committed record authorizes a live write. An
            # unjournaled graph needs no exemption from the handle guard.
            folded = False
            if rows:
                with _live_write_scope("create_entity") if committed else nullcontext():
                    folded = proj._fold_entity_linked(link)
                if not folded and committed is not True:
                    refuse(rec, "unresolved", target_id=target_id)
                    continue
            reason = "already_present" if present else "linked" if folded else "record_only"
            rec.update(outcome=BOUND, reason=reason, created=int(not present), target_id=target_id)
    return outcomes


def audit_subject_binding(graph, journal_path: str | None = None) -> dict:
    """Attribution audit: the bound / unbound / suspected fractions.

    Numerator and denominator are the SAME population (F8): the point-level
    ``bound_fraction`` is ``DISTINCT bound Points / all Points`` (an EDGE count
    over a POINT count could exceed 1.0 — reproduced 3 edges / 2 points = 1.5),
    and the raw edge count is reported separately as ``bound``. The journal
    count is scoped to Point-sourced ``EntityLinked`` records — permitted
    ``Document→Subject`` / ``Event→Subject`` records must not inflate a
    Point-only denominator.

    Graph-derived counts are always available; the *unbound* denominator (the
    attempted-but-refused population) lives in the JSONL journal. Without one —
    or with a path that does not exist — the report says so honestly
    (``journal: None``) rather than inventing a denominator.
    """
    rows = graph.query(
        "MATCH (p:Point) RETURN count(p)").result_set
    points_total = int(rows[0][0]) if rows and rows[0][0] is not None else 0
    rows = graph.query(
        "MATCH (:Point)-[r:aboutSubject]->(:Subject) "
        "RETURN count(r), count(r.confidence)"
    ).result_set
    bound = int(rows[0][0]) if rows else 0
    with_conf = int(rows[0][1]) if rows and rows[0][1] is not None else 0
    rows = graph.query(
        "MATCH (p:Point)-[:aboutSubject]->(:Subject) "
        "RETURN count(DISTINCT p)").result_set
    bound_points = int(rows[0][0]) if rows and rows[0][0] is not None else 0
    rows = graph.query("MATCH (s:Subject) RETURN count(s)").result_set
    subjects_total = int(rows[0][0]) if rows and rows[0][0] is not None else 0

    journal_exists = bool(journal_path) and os.path.exists(journal_path)
    report = {
        "points_total": points_total,
        "subjects_total": subjects_total,
        "bound": bound,               # EDGES (reported separately from the rate)
        "bound_points": bound_points,  # DISTINCT Points (the rate numerator)
        "edges_with_confidence": with_conf,
        "bound_fraction": (
            (bound_points / points_total) if points_total else 0.0),
        "journal": journal_path if journal_exists else None,
        "attempted": None,
        "unbound": None,
        "suspected": None,
        "unbound_fraction": None,
    }
    if journal_exists:
        attempted = bound_journal = suspected = unbound = 0
        # F14/G5: a path that EXISTS but cannot be READ (a directory, a
        # chmod-000 file) must not crash the report — the graph counts are
        # already computed and the honest answer is "denominator UNKNOWN".
        # Leave `journal` as the path (it does exist) and `unbound_fraction`
        # None, so the CLI prints its UNKNOWN branch instead of formatting a
        # None metric.
        try:
            # Split so only the OPEN is guarded (a read-time OSError is
            # equally non-fatal); the handle is closed by `with fh:` below.
            fh = open(journal_path)  # noqa: SIM115
        except OSError:
            logger.warning(
                "subject_binding: journal %r exists but is unreadable — "
                "unbound denominator stays UNKNOWN", journal_path,
                exc_info=True)
            return report
        with fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                t = ev.get("type")
                if (t == "EntityLinked"
                        and ev.get("edge_type") == "aboutSubject"
                        and ev.get("source_label") == "Point"):
                    bound_journal += 1
                elif t == "EntityBindingRefused" and ev.get("source_label", "Point") == "Point":
                    attempted += 1
                    outcome = ev.get("outcome")
                    if outcome == SUSPECTED:
                        suspected += 1
                    elif outcome == UNBOUND:
                        unbound += 1
        attempted += bound_journal
        report.update(
            attempted=attempted, unbound=unbound, suspected=suspected,
            unbound_fraction=(unbound / attempted) if attempted else 0.0,
        )
    return report


def _seed_gate_graph(proj, rows: list[dict]) -> None:
    """Seed one ``:Subject``/``:Object`` node per distinct ``(label, name)``
    across every row's ``graph_nodes`` — the row-carried mini-graph the quality
    gate resolves against. First-seen kind wins for a repeated name."""
    seen: set[tuple[str, str]] = set()
    idx = 0
    for row in rows:
        for node in (row.get("graph_nodes") or []):
            if not isinstance(node, dict):
                continue
            nname = str(node.get("name") or "").strip()
            nkind = str(node.get("kind") or "").strip()
            if not nname:
                continue
            label = "Subject" if is_subject_kind(nkind) else "Object"
            if (label, nname) in seen:
                continue
            seen.add((label, nname))
            idx += 1
            kind_prop = "subjectKind" if label == "Subject" else "objectKind"
            proj.g.query(
                f"MERGE (n:{label} {{id:$id}}) "
                f"SET n.name=$name, n.{kind_prop}=$kind",
                params={"id": f"sbgate_node_{idx}", "name": nname,
                        "kind": nkind})


def quality_gate_metrics(gold_path: str, *, tau_hi: float | None = None,
                         tau_lo: float | None = None) -> dict:
    """Sampled review of the binding POLICY against authored ground truth.

    Each gold row is ``{id, name, kind, confidence, gold_subject|null,
    graph_nodes}``. The metric is LOAD-BEARING (F9): it seeds a throwaway graph
    from every row's ``graph_nodes`` and runs the REAL resolution/decision path
    (``bind_point_subjects`` → ``_resolve_target`` → the tri-state gate) once
    per row, then reads the resolved subject back off the graph edge. A binding
    is a **misattribution** when an edge exists but the resolved subject is not
    the row's gold (including ``gold_subject: null`` — a row that should have
    stayed unbound). ``unbound_rate`` is the fraction of rows that SHOULD have
    bound (gold subject present) but did not.

    This is NOT a static-flag computation: a row's outcome depends on its
    ``graph_nodes`` (a name absent from the mini-graph is unresolvable even at
    confidence 1.0) and on the resolved node's stored kind (a kind mismatch is
    refused fail-closed, F10). Flipping a row's ``graph_nodes`` changes the
    computed rate.

    Honest limitation: this measures the *policy* (threshold + fail-closed +
    resolution) against AUTHORED labels, not the LLM's extraction quality — the
    labels are not model-produced. Real per-model τ calibration (D4) needs
    model calls against a ~100–500-fact gold set and is out of scope here.
    """
    hi, lo = resolve_thresholds(tau_hi, tau_lo)
    rows = []
    with open(gold_path) as fh:
        for line in fh:
            line = line.strip()
            if line:
                rows.append(json.loads(line))

    import shutil
    import tempfile
    import uuid

    from tortoise.projection import FalkorProjection

    tmp = tempfile.mkdtemp(prefix="tt_sbgate_")
    graph_name = f"test_sbgate_{uuid.uuid4().hex[:12]}"
    proj = FalkorProjection(os.path.join(tmp, "gate.db"),
                            graph_name=graph_name)
    try:
        _seed_gate_graph(proj, rows)
        bound = misattributed = 0
        gold_rows = unmet = 0
        for row in rows:
            name = str(row.get("name") or "")
            kind = str(row.get("kind") or "")
            gold = row.get("gold_subject")
            pid = f"sbgate_pt_{row.get('id')}"
            proj.g.query("MERGE (p:Point {id:$pid})", params={"pid": pid})
            bind_point_subjects(
                proj, None, point_id=pid,
                slots={"subject": [{"name": name, "kind": kind,
                                     "confidence": row.get("confidence")}]},
                tau_hi=hi, tau_lo=lo)
            edges = proj.g.query(
                "MATCH (:Point {id:$pid})-[:aboutSubject]->(s:Subject) "
                "RETURN s.name", params={"pid": pid}).result_set
            resolved = edges[0][0] if len(edges) == 1 else None
            if gold is not None:
                gold_rows += 1
            if resolved is not None:
                bound += 1
                if gold is None or gold != resolved:
                    misattributed += 1
            elif gold is not None:
                unmet += 1

        return {
            "tau_hi": hi, "tau_lo": lo, "rows": len(rows),
            "bound": bound, "misattributed": misattributed,
            "misattribution_rate": (misattributed / bound) if bound else 0.0,
            "gold_rows": gold_rows, "unmet": unmet,
            "unbound_rate": (unmet / gold_rows) if gold_rows else 0.0,
        }
    finally:
        try:
            proj.db.select_graph(graph_name).delete()
        except Exception:  # noqa: BLE001, RUF100 — best-effort cleanup
            logger.warning("quality_gate_metrics: gate graph cleanup failed",
                           exc_info=True)
        shutil.rmtree(tmp, ignore_errors=True)
