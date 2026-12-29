"""Shared payload-operator application (#1532 D3).

Both the derived-commit endpoint (``hosted_api._execute_commit_writes`` §7)
and the capture path (``sdk._extract_session_v2``) write Layer-1 payload
operators with IDENTICAL commit semantics — IMPL/NAND first via
``sdk.create_operator`` (promote_source=False, #780), then MITIGATES via
``sdk.mitigate_operator`` with the same same-commit-map → Cypher-fallback →
deep-miss-drop resolution. Extracted here so the two write paths cannot
drift again (the commit endpoint used to apply them inline and the capture
path applied none — a parity hole the issue names).

The helper consumes RAW payload operator dicts (the exact
``extractor_v2.execute_embed`` shape: ``{src, dst, op_type, target,
strength}``) OR ``commit_schema`` Operator models (the commit reconcile
records) — field access is normalized for both.
"""
from __future__ import annotations

import logging

from .entity_identity import (  # #3633 structured non-folded record
    display_holder_ids,
    name_key_space_same_entity,  # #12120: the writer's key space, node-returning
    name_space_row_ok,
    record_non_folded,
)
from .entity_resolver import (  # #12120: the merge hop (entity grouping) + the fold
    follow_resolved_from,
    normalize_entity_name,
)
from .exceptions import UnaddressableClaimError  # #9754 per-item refusal

# #11824 S0: the ONE lifecycle write vocabulary — the Subject set below is the
# same closed four words every knowledge kind uses, imported so the family
# declarations cannot drift from the door that writes them.
from .lifecycle_vocabulary import (
    LIFECYCLE_STATUS_VALUES as _LIFECYCLE_STATUS_VALUES,
)
from .live import (
    epistemic_disjunction,  # #7902 epistemic-label traversal clause
    is_terminal_status,  # #2498 shared terminal vocabulary
)

_logger = logging.getLogger(__name__)

# ═════════════════════════════════════════════════════════════════════════
# #3301 — THE canonical OBJECT terminal vocabulary for the SEARCH/RECALL
# read surfaces. ONE declaration; nothing on those surfaces re-literals it
# (``TortoiseSDK.recall_state`` and the four search legs both consume THIS
# object). The OBJECT family is NOT the Point family, so this set is the
# recall/read-surface tuple and it is deliberately narrower than
# ``live.TERMINAL_EXCLUDED_STATUSES`` (which adds ``outdated``). A
# retracted/superseded/deprecated/archived Object is a dead Object — no current
# state to report. (§4.3 is where a family's declared words live: it still lists
# ``draft``, ``live``, ``superseded``, ``deprecated``, ``archived``,
# ``in_progress`` and ``completed``. ⚠️ The last two are read as POSITIONS by
# #11824 S0 — the write door REFUSES them on every knowledge kind (they are
# pipeline stages, design §3.2/§4) — so §4.3's row is the legacy shape that
# #11824 S4 reverses; it is quoted here as the document says it, not as a list
# of writable words. An earlier cut of this comment claimed the Object family
# had "no ``draft`` state", which was false — `create_object(status='draft')` is
# accepted, and the object fold seeds `draft` for a birth-record carrier — so the
# claim was deleted rather than reworded.)
#
# ⛔ "No ``outdated`` concept" is NOT "nothing holds it". It used to read
# *"``update_entity`` accepts ``status='outdated'`` on an Object today, and
# ``tests/test_11926_derived_invalidation.py`` pins it"* — and **#11824 S0 closed
# that door**: every knowledge kind's ``status`` is read through
# ``tortoise/lifecycle_vocabulary.py``, which REFUSES ``outdated`` (it names two
# different words without saying which) and stores ``archived``/``retracted`` as
# ``deprecated``. So no in-tree writer mints the word now — but STORED rows keep
# whatever they hold (no backfill, #11824 §1), and a legacy graph, a raw Cypher
# producer or a JSONL replay can still carry one. That is the population this
# read decision serves, and
# ``tests/test_11926_derived_invalidation.py`` now writes it OUT OF BAND to
# prove exactly that. This paragraph used to claim *"no writer sets ``outdated``
# on an Object"*, which was false when it was written; it is now true of the
# DOOR and still false of the STORED population, which is the distinction the
# exclusion above rests on.
#
# The render-time successor-existence probe in assembly.py
# (``assembly._RECALL_OBJECT_EXCLUDED_STATUSES``) dropped its former
# ``outdated`` divergence in #12855 after the write door closed and the stored
# rows were rewritten (live-v4 preview: 0 legacy rows), so it now aliases this
# same canonical set.
#
# This is NOT ``TortoiseSDK.STATE_EXCLUDED_STATUS`` (a class attr missing
# 'archived' and used for the POINT pool).
OBJECT_TERMINAL_STATUSES = frozenset(
    {"superseded", "deprecated", "archived", "retracted"})

# The recall view's name for the same set — an ALIAS, never a second literal
# (``commit_ops.apply_supersessions`` and ``projection/entities.py`` consume
# it; ``sdk.recall_state`` consumes ``OBJECT_TERMINAL_STATUSES`` itself). A
# supersession fold is only valid when a successor VISIBLE to that view
# remains.
_RECALL_OBJECT_EXCLUDED_STATUS = OBJECT_TERMINAL_STATUSES

# ═════════════════════════════════════════════════════════════════════════
# #1423 — THE canonical SUBJECT terminal vocabulary for the SEARCH/RECALL read
# surfaces. The Subject twin of ``OBJECT_TERMINAL_STATUSES`` above, and the
# family arm ``search_engine._status_vocab_for`` now returns explicitly
# (before #1423 it fell through to the Object set by ACCIDENT of the
# dispatcher's fallback, while the four legs gated on
# ``label in ("Point", "Object")`` so a :Subject was never filtered at all).
#
# ONTOLOGY §4.2 declares the Subject lifecycle vocabulary as draft / live /
# superseded / deprecated / archived. The TERMINAL members are the read-surface
# exclusion; ``draft`` is NOT terminal (a draft Subject is retrievable, exactly
# as a draft Point is).
#
# ``retracted`` is NOT declared in §4.2, and ``SUBJECT_STATUS_VALUES`` below
# refuses it on WRITE — yet it IS excluded here, deliberately, on the Object
# family's own precedent (#2977): a read vocabulary answers "which STORED
# states are dead", not "which states a writer may mint". The Object read set
# kept ``retracted`` while no in-tree writer produced it, because a graph can
# hold one from a legacy/pre-fix SDK, a raw Cypher producer, or a JSONL replay
# of either. Before #1423 the leg gate skipped ``:Subject`` entirely, so such
# a node was served as CURRENT state on all four retrieval legs. The read set
# is the NET; ``SUBJECT_STATUS_VALUES`` is the DOOR. The set matches
# ``OBJECT_TERMINAL_STATUSES``.
SUBJECT_TERMINAL_STATUSES = frozenset(
    {"superseded", "deprecated", "archived", "retracted"})

# #1423 (review P1) — the DECLARED, WRITABLE Subject lifecycle.
# #11824 S0: the Subject lifecycle is the SAME closed FOUR-word knowledge-kind
# vocabulary every other knowledge kind uses (`lifecycle_vocabulary`), imported
# rather than restated so the two cannot drift:
#
#     draft · live · deprecated · superseded
#
# ``retracted`` and ``outdated`` are gone from the WRITE set — a retraction or a
# withdrawal is `deprecated` (ended, nothing replaced it), and `outdated` is
# refused with the choice named. Both remain in the READ set
# (``SUBJECT_TERMINAL_STATUSES`` above), which is the net that stays wider than
# the door: stored rows keep whatever they hold (no backfill, #11824 §1), and a
# read vocabulary answers "which STORED states are dead", not "which states a
# writer may mint" (#2977).
#
# The generic entity write surface (``create_entity("subject", ...)`` and
# ``update_entity``) validates a Subject ``status`` against the ONE lifecycle
# door and raises for anything it refuses, so an undeclared value (``"dead"``)
# can no longer be STORED and leak on every read leg.
#
# ⛔ #11824 S0 ALSO RETIRES the recorded foreclosure below: the OBJECT family now
# has the same write-side vocabulary guard as Points and Subjects, and the
# reason the old note gave — a pack's own words (`active`, `prospective`,
# `invested`, …) would be refused — is answered by moving a pack's words onto
# the POSITION axis (its pipeline stages) rather than by widening the status
# list. A pack still validates against its own declaration; the declaration
# changes axis (design §4.2, §8 `OVERRIDES` (2), approved on PR #12895).
# `tests/test_10371_nonpoint_lifecycle_guard.py` still pins that the TRANSITION
# guard does not become a vocabulary — and it still does not: the vocabulary
# lives in `lifecycle_vocabulary`, one door, not in that guard.
SUBJECT_STATUS_VALUES = frozenset(_LIFECYCLE_STATUS_VALUES)


def _op_attr(op, name, default=None):
    """Field access for raw payload dicts OR commit_schema Operator models."""
    if isinstance(op, dict):
        return op.get(name, default)
    return getattr(op, name, default)


def _sr_attr(record, name, default=None):
    """Field access for raw supersession dicts OR commit_schema
    SupersessionRecord models (``.superseded`` / ``.supersedes_by`` /
    ``.evidence``) — same normalization as ``_op_attr``."""
    if isinstance(record, dict):
        return record.get(name, default)
    return getattr(record, name, default)


def _target_attr(target, name, default=None):
    """Field access for an OperatorTarget model OR a raw target dict."""
    if isinstance(target, dict):
        return target.get(name, default)
    return getattr(target, name, default)


def _payload_point_content_by_id(payload: dict, pid: str) -> str:
    """Dict-payload twin of hosted_api._point_content_by_id — the capture
    payload is a raw dict (the commit endpoint's is a CommitPayload model).

    Events are searched after points: a MITIGATES record may name an Event as its
    ``src`` (the decision that warrants the mitigation), and an event-only lookup
    miss degraded the mitigation reason to the opaque event id (#11237).
    """
    for section in ("points", "events"):
        for item in payload.get(section, []) or []:
            if item.get("id") == pid:
                return str(item.get("content", ""))
    return ""


def remap_operator_endpoint_refs(operators: list, id_map: dict) -> list:
    """#4716 Part 1 — rewrite payload operator endpoint refs through the
    capture commit's ``payload id -> resolved graph id`` map.

    Two id spaces meet at the commit: the payload's content-addressed
    ``pt_<sha>`` ids and the ids the graph actually holds. The capture point
    loop re-resolves each payload point by content hash and keeps the
    EXISTING node's id on a hit (``sdk.py`` — ``_find_point_by_content`` →
    ``resolved = hit_id``), but the operator refs used to travel verbatim to
    ``create_operator`` (called from ``apply_payload_operators``). A payload
    id that resolved to a different graph id then named nothing,
    ``create_operator`` raised, and ``apply_payload_operators`` swallowed it
    (``operator write skipped (inputs missing?)``) — the silent edge drop of
    #4654.

    This restores, on the v2 capture path, the invariant the v1 builder
    ``_stream_to_payload`` already enforces ("REMAP operator src/dst +
    MITIGATES target triples to the re-derived ids, else Layer-1 referential
    integrity fails", #1272).

    ⚠️ Scope (updated by **#4970**): BOTH write paths now wire this remap —
    the call site is no longer capture-only. The hosted commit
    (``hosted_api._execute_commit_writes`` §5/§7) used to pass the RAW payload
    ``Operator`` models while its ``create_point(..., dedup=True)`` re-keyed
    to an existing-content node, so the refs named nothing and the edge
    dropped silently (#4654). #4970 closed that residual: the hosted §5 point
    loop surfaces the id ``create_point`` actually RESOLVED to (its
    ``point_resolved_ids`` payload→graph map) and §7 passes the refs through
    THIS helper — the same graph-id precondition the capture commit satisfies.

    Pure and total: only refs present in ``id_map`` are rewritten, everything
    else (graph ids, event ids, empty refs) passes through untouched — so an
    operator referencing an Event, or an id already canonical, is
    byte-identical. Accepts raw payload dicts (the capture shape) and
    ``commit_schema`` Operator models; rewritten entries are copies, entries
    needing no change are returned as the original object, and the INPUTS are
    never mutated in place.

    ⛔ Caller contract — the map MUST be keyed by PAYLOAD ids, and ONLY by
    payload ids (ONE id space): a key the payload never named resolves
    nothing, and a server-recomputed id (``supersede_id``) mixed into the map
    could collide with another record's payload id (``point_content_id``
    hashes content only). On a ``supersede`` reconcile action the payload
    point id IS the PRIOR node's graph id, and the map keys it to the RESOLVED
    successor — deliberate, and consistent with ``supersede_point``'s own edge
    transfer (an operator edge on a superseded point belongs to its
    successor); pinned by
    ``tests/test_commit_endpoint.py::TestRekeyedPointResolvedIds::
    test_supersede_operator_ref_follows_the_successor``.
    """
    if not id_map:
        return list(operators or [])
    out: list = []
    for op in operators or []:
        updates: dict = {}
        src = _op_attr(op, "src")
        dst = _op_attr(op, "dst")
        if isinstance(src, str) and src in id_map:
            updates["src"] = id_map[src]
        if isinstance(dst, str) and dst in id_map:
            updates["dst"] = id_map[dst]
        target = _op_attr(op, "target")
        if target is not None:
            t_src = _target_attr(target, "src")
            t_dst = _target_attr(target, "dst")
            t_updates: dict = {}
            if isinstance(t_src, str) and t_src in id_map:
                t_updates["src"] = id_map[t_src]
            if isinstance(t_dst, str) and t_dst in id_map:
                t_updates["dst"] = id_map[t_dst]
            if t_updates:
                updates["target"] = (
                    {**target, **t_updates} if isinstance(target, dict)
                    else target.model_copy(update=t_updates))
        if not updates:
            out.append(op)
        elif isinstance(op, dict):
            out.append({**op, **updates})
        else:
            out.append(op.model_copy(update=updates))
    return out


def reverse_point_id_map(id_map: dict) -> dict:
    """Invert a payload-id → resolved-graph-id map for reason lookups.

    ``apply_payload_operators`` resolves a MITIGATES reason from the SAME ref
    it passes to ``sdk.mitigate_operator`` — but that ref has already been
    remapped into GRAPH-id space, while the caller's content lookup is keyed
    by PAYLOAD id. Handing the helper the naive resolver then degrades a
    re-keyed dampener's reason to its bare graph id (#4716 review P1,
    reproduced end-to-end). This builds the reverse lookup both write paths
    pass as ``point_content_by_id``.

    **FIRST payload id wins** when several ids resolved to one graph node
    (``setdefault`` over the map's insertion order). The rule is stated HERE,
    once, so the two call sites cannot drift on it. Both write paths key the
    map by PAYLOAD point id alone, so the winner is always a real
    ``payload.points`` entry and the reason resolves: two ids resolve to one
    node only when content+kind match (``_find_point_by_content``), so their
    normalized content is equal and either winner yields the same reason
    TEXT. ⛔ Do NOT add a non-payload key (e.g. the server-recomputed
    ``supersede_id``) to a caller's map: it has no ``payload.points`` entry,
    so if it won the lookup the reason would degrade to the bare graph id —
    exactly the #4716 review-P1 degradation this helper exists to prevent —
    and, being a second id space (``point_content_id`` hashes CONTENT only),
    it could collide with another record's payload id. See the §5 note in
    ``hosted_api._execute_commit_writes``.
    """
    reverse: dict[str, str] = {}
    for payload_id, resolved_id in (id_map or {}).items():
        reverse.setdefault(resolved_id, payload_id)
    return reverse


def remap_supersession_point_refs(records: list, id_map: dict) -> list:
    """#4716 Part 1 (adjacent hole) — same remap for the supersession
    reference that is a payload id BY CONSTRUCTION.

    ``supersessions`` records carry two point ids: ``superseded`` (resolved by
    the extractor against the S3 search, so ALREADY a real graph id) and
    ``supersedes_by`` (the NEW payload point's content-addressed ``pt_<sha>``
    id). A ``supersedes_by`` whose payload point resolved to an existing graph
    node under a different id is the SAME two-id-space mismatch the operators
    had: ``sdk.supersede_knowledge(prior, '<payload id>')`` targets a node that does not
    exist, RAISES, and ``apply_supersessions`` swallows it as ``point
    supersede '<prior>' → '<payload id>' failed: …`` — so the CORRECTS fold
    would be lost. (It is NOT the ``point supersession ref '<payload id>' not
    found — skipped (fail-open)`` warning: that fires only when the
    already-graph-id ``superseded`` side is absent.)

    ``superseded`` is deliberately NOT remapped (code-review P2): it is the
    record's LANE DISCRIMINATOR downstream — ``apply_supersessions`` dispatches
    on ``ref.startswith("pt_")`` and ``_supersession_fold_order`` excludes
    ``pt_`` refs from its entity-lane pre-pass. Running it through the map
    would let a payload id that maps to a NON-``pt_`` graph id silently flip
    the record to the entity lane, degrading a CORRECTS fold into "successor is
    not an Object in the payload". It is already a graph id, so the map has
    nothing to do for it.

    ``about_entities`` does NOT share the hole either: its values are Object
    NAMES matched by name at attach time, never ids.
    """
    if not id_map:
        return list(records or [])
    out: list = []
    for record in records or []:
        updates: dict = {}
        for side in ("supersedes_by",):
            ref = _sr_attr(record, side)
            if isinstance(ref, str) and ref in id_map:
                updates[side] = id_map[ref]
        if not updates:
            out.append(record)
        elif isinstance(record, dict):
            out.append({**record, **updates})
        else:
            out.append(record.model_copy(update=updates))
    return out


def remap_conflict_point_refs(
    records: list,
    id_map: dict,
    *,
    advisories: list[dict] | None = None,
    warn=None,
) -> list:
    """Rewrite ONLY ``src`` of cross-capture conflict records to graph ids.

    ``dst`` is already a prior graph ``pt_<sha>`` id (never emitted in this
    commit), so remapping only ``src`` mirrors ``remap_supersession_point_refs``.
    If remapping collapses ``src == dst``, the record is dropped with a warning
    (and an optional advisory) so a re-keyed point never writes a self-NAND.
    """
    out: list = []
    for record in records or []:
        src = _op_attr(record, "src")
        dst = _op_attr(record, "dst")
        new_src = id_map.get(src, src) if (id_map and isinstance(src, str)) else src
        if new_src and dst and new_src == dst:
            msg = (
                f"conflict skipped: remapping src {src!r} collapsed onto "
                f"dst {dst!r} (self-NAND refused)"
            )
            _logger.warning("%s", msg)
            if warn is not None:
                warn(msg)
            if advisories is not None:
                advisories.append({
                    "code": "conflict_self_edge_skipped",
                    "src": new_src,
                    "dst": dst,
                    "message": msg,
                })
            continue
        if new_src != src:
            if isinstance(record, dict):
                out.append({**record, "src": new_src})
            else:
                out.append(record.model_copy(update={"src": new_src}))
        else:
            out.append(record)
    return out


def apply_payload_operators(proj, sdk, operators: list, *,
                            point_content_by_id=None,
                            written_links: list[dict[str, str]] | None = None) -> list[str]:
    """Apply Layer-1 payload operators with commit semantics (#1532 D3).

    IMPL/NAND first via ``sdk.create_operator`` (promote_source=False, #780);
    MITIGATES second via ``sdk.mitigate_operator`` — mitigation Point +
    (m)-[:IMPL]->(op) + (op)-[:mitigated_by]->(m), strength in [0.10, 0.50]
    (single source: tortoise/weights.py module docstring, #14936 — the payload's
    numeric ``strength`` is the LEGACY #2315 spelling and reads as the ``decrease``
    ladder's nearest step; a declared ``charge``/``magnitude`` pair modulates
    relevance in either direction, neutral exactly 1.0; NOT how true the reason
    is, NOT fused into the mitigation point's own Beta prior, #2199 knock-on
    decision 3). EP consumes the declaration through compute_operator_weight.
    Deep-miss (target IMPL edge absent) -> logged warning, mitigation dropped
    (support-edge-first convention, DE2E-11 negative). Never raises on a
    missing target. ``point_content_by_id(pid) -> str`` supplies the
    mitigation reason's content fallback when provided.

    ⛔ #4937 (F1 ruling on #2552): a payload record with ``op_type ==
    "MITIGATES"`` is a BRIDGE-ATTACK record, not a peer operator kind — the
    ``target`` names the operator bridge it modulates and ``strength`` keeps its
    legacy ``decrease`` meaning (mapped onto the ladder, never a boost). It is therefore routed ONLY to
    ``mitigate_operator``; the first pass below skips it so it can never reach
    ``create_operator``. The wire spelling stays ``MITIGATES`` inside the
    ``operators`` array for backward compatibility with older clients and
    extractors; the *semantics* are mitigation, never a second operator kind.

    ⛔ ID-SPACE PRECONDITION (#4716 P1): every ``src``/``dst`` and MITIGATES
    ``target.{src,dst}`` ref MUST be a GRAPH id by the time it reaches here. A
    caller holding a payload-id space MUST pass the refs through
    ``remap_operator_endpoint_refs`` FIRST — and, because the MITIGATES reason
    is resolved from the SAME ref, it must hand a map-aware
    ``point_content_by_id`` that still resolves the PRE-remap payload id
    (otherwise a re-keyed dampener's reason degrades to its own graph id).
    Passing payload ids here is not an error the function can detect: the
    operator write is swallowed as ``operator write skipped (inputs
    missing?)``.

    Returns the ids of the IMPL/NAND operator Points THIS call CREATED, in
    creation order (#4936). A capture must stamp exactly those nodes with its
    ``sessionCaptured`` eventId: joining on the MINTED point set instead
    misses every operator whose endpoint RE-KEYED to a pre-existing graph
    node (#4716 Part 1) — a folded-only capture has no minted ids at all,
    so the operator topology was left unstamped and invisible to the
    eventId-keyed retrievable layer (``operator_counts == {}``). Only
    CREATED nodes are returned: the MITIGATES Cypher fallback can resolve an
    operator this call did not write, and a caller stamping provenance must
    never claim a node a prior session created. The derived-commit call site
    (``hosted_api._execute_commit_writes`` §7) ignores the value — it has no
    capture eventId to stamp.

    ⛔ The return is a plain LIST, never ``target_op_ids.values()``: that
    dict is the MITIGATES same-call lookup and is keyed on
    ``(src, dst, op_type)``; it must never double as the provenance set
    (#4936). Before #4971 the two could differ — ``create_operator`` mints
    unconditionally, so two payload records that re-keyed onto the SAME
    graph triple each created their own node, and a dict keyed on the triple
    would silently drop the earlier node's id from the provenance set,
    leaving it unstamped and invisible. #4971's guard (below) now makes the
    repeat a no-op, so a triple is unique within a call and the two agree
    again — but the LIST stays the caller's contract: it is the ordered set
    of ids this call CREATED, which is what a provenance stamp needs and what
    a caller must never widen by looking at the MITIGATES dict.

    ⛔ #4971 — IDEMPOTENCY GUARD, keyed on the RESOLVED ``(op_type, src,
    dst)`` triple. ``create_operator`` mints a fresh ULID on every call with
    no existence probe, so a commit (or a failed-capture retry) that reaches
    this pass twice mints a SECOND operator Point for one bridge — and each
    duplicate is a separately weighted edge (``weights.py::
    compute_operator_weight`` is per op id), so EP propagates the same link
    twice (silent belief inflation). The probe below is the eval lane's
    dup-edge probe (``tools/longmem_eval/ingest_v2.py``, #1369 review P2)
    hoisted here so the hosted (``hosted_api._execute_commit_writes`` §7) and
    capture (``sdk._extract_session_v2``) paths share one discipline — the
    eval lane keeps its own inline copy (it does NOT call this helper).

    ⚠️ The key is the RESOLVED triple, NEVER the payload id: on a re-keyed
    endpoint the payload id names nothing in the graph (it resolved to a
    pre-existing node under a DIFFERENT id), so a payload-keyed probe would
    never match and the duplicate would survive — the identical reasoning the
    event probe in ``ingest_v2.py`` records ("the key ... NEVER the payload
    ``id``: extractor_v2's prior-graph search REUSES a prior ... so the
    payload ``id`` is NOT a stable idempotency key"). It is exactly why the
    ID-SPACE PRECONDITION above is a precondition: this helper can only be
    idempotent if its caller handed it graph ids.

    ``direction`` is deliberately NOT part of the key — the acceptance is
    ONE node per ``(op_type, src, dst)`` triple, matching the eval lane's
    probe (so the FIRST write's direction wins; pinned by
    ``test_direction_is_not_part_of_the_key_first_write_wins``). On a repeat
    the guard ``continue``s (the eval lane's semantics), so the node is
    neither re-created NOR added to the returned list: the return contract is
    CREATED ids only, and a caller stamping provenance must never claim a node
    a prior commit created (the #4936 rule above). Because the guard probes
    the GRAPH, a duplicate triple WITHIN one payload collapses too, exactly as
    it does in the eval lane — the same belief inflation otherwise survives as
    a within-call duplicate (and that is why #4936's
    ``test_fold_lane_commit_leg_stamps_every_node_when_a_triple_repeats``
    now pins the collapsed count instead of the old two-node list).

    ⚠️ SCOPE — the probe is SINGLE-TARGET: ``idx:1`` is the only target it
    reads, because every caller here passes ``[dst]``. ``sdk.create_operator``
    accepts ``target_ids: list`` and IS called with several targets elsewhere
    (``sdk.py:9895``), so a future MULTI-TARGET caller would get the first
    target idempotent and the rest duplicated. Widen the probe to read the
    whole target set before routing such a caller here.

    ⚠️ SCOPE — the MITIGATES fallback reads the DECLARED target mechanism
    (``OperatorTarget.op_type``, ``Literal["IMPL", "coherence"]``) and takes
    the storage edge type from ``ep.MECHANISM_REL_TYPES``, so the declaration is
    load-bearing: a ``MITIGATES`` declaring ``IMPL`` cannot attach to a
    ``coherence`` bridge (pinned in
    ``tests/test_12067_three_mechanisms.py::test_a_mitigation_targets_a_COHERENCE_bridge_too``,
    which reds if the probe widens back to a SET — #12067 review round 14, P1).
    The residual is the DECLARATION set, not this probe: a pair emitted as NAND
    cannot be named by a target at all (the schema has no NAND arm), so the
    extractor declines it with its own warning rather than letting it land here
    as a missing-IMPL-edge drop.
    """
    target_op_ids: dict[tuple, str] = {}
    created_ids: list[str] = []

    def _record_link(src_id: str | None, dst_id: str | None, rel: str) -> None:
        if written_links is None or not src_id or not dst_id or not rel:
            return
        entry = {"src_id": str(src_id), "dst_id": str(dst_id), "rel": str(rel)}
        if entry not in written_links:
            written_links.append(entry)
    for op in operators:
        op_type = _op_attr(op, "op_type")
        if op_type == "MITIGATES":
            continue
        src, dst = _op_attr(op, "src"), _op_attr(op, "dst")
        if not op_type or not src or not dst:
            _logger.warning(
                "operator write skipped (inputs missing?): %r", op)
            continue
        # #4971 — (op_type, src, dst) idempotency probe, on the RESOLVED
        # triple (see the docstring; a payload-keyed probe never fires on a
        # re-key). The relation type is mapped exactly as ``create_operator``
        # maps it for the edge it writes (part/whole ops use ``hasPart``; a
        # coherence operator is stored on ``IMPL`` — #12067), so the probe reads
        # the same edge the write would have created rather than inlining a raw
        # op_type that would make it miss on those ops. ⛔ ``coherence`` beside
        # IMPL/NAND is what made the probe miss: it probed ``hasPart`` while
        # ``create_operator`` writes ``IMPL``, so a retried payload re-minted the
        # operator over the same pair (#12067 review, P1).
        # #12067: the map lives in `ep.py` beside `_MECHANISM_POTENTIALS`; it is
        # imported HERE rather than at module scope because `ep` imports this
        # package's graph layer.
        from .ep import MECHANISM_REL_TYPES
        _edge_type = MECHANISM_REL_TYPES.get(op_type, "hasPart")
        _dup = proj.g.query(
            f"MATCH (o:Point {{is_operator:true, op_type:$t}})-"
            f"[:{_edge_type} {{idx:0}}]->(s) WHERE s.id = $src "
            f"MATCH (o)-[:{_edge_type} {{idx:1}}]->(d) WHERE d.id = $dst "
            "RETURN o.id LIMIT 1",
            params={"t": op_type, "src": src, "dst": dst}).result_set
        if _dup:
            # Already bridged by an earlier commit/retry — a no-op. Do NOT
            # record it in target_op_ids or created_ids: the MITIGATES second
            # pass falls back to its own Cypher probe and finds the pre-existing
            # operator, and a provenance stamp must never claim a prior node.
            _dup_id = _dup[0][0]
            if _dup_id:
                _record_link(_dup_id, src, _edge_type)
                _record_link(_dup_id, dst, _edge_type)
            continue
        try:
            # #14924: a NAND the ARITHMETIC leg proved carries the constraint that
            # makes it true — the graph is the only place the audit can read it from,
            # and class (d) is defined as recording WHICH constraint. Absent on every
            # other row, which keeps the dedupe key unchanged for them.
            _label = str(_op_attr(op, "label") or "") or None
            result = sdk._create_operator(
                op_type, src, [dst],
                label=_label,
                direction=_op_attr(op, "direction") or "unidirectional",
                promote_source=False,
            )
        except ValueError as e:
            # #12067: a CLOSED-SET refusal is not a missing-input problem, and
            # reporting it as one sends the caller to the wrong cause while the
            # operator silently vanishes from the commit.
            if "mechanism set is CLOSED" in str(e):
                _logger.warning(
                    "operator write REFUSED by the closed mechanism set "
                    "(#12067) — the pair already carries another mechanism: %s",
                    e)
            else:
                _logger.warning(
                    "operator write skipped (inputs missing?): %s", e)
            continue
        target_op_ids[(src, dst, op_type)] = result["id"]
        created_ids.append(result["id"])
        _record_link(result["id"], src, _edge_type)
        _record_link(result["id"], dst, _edge_type)
    for op in operators:
        if _op_attr(op, "op_type") != "MITIGATES":
            continue
        t = _op_attr(op, "target")
        src = _op_attr(op, "src")
        if t is None:
            _logger.warning(
                "MITIGATES operator %r has no target — dropped", src)
            continue
        t_src, t_dst = _target_attr(t, "src"), _target_attr(t, "dst")
        t_op_type = _target_attr(t, "op_type") or "IMPL"
        op_id = target_op_ids.get((t_src, t_dst, t_op_type))
        if op_id is None:
            # ⛔ THE BRIDGE MAY BE A COHERENCE OPERATOR (#12067 review round 4,
            # P2), AND IT MUST CARRY THE MECHANISM THE TARGET DECLARES (#12067
            # review round 13, P1). Round 4's widening stopped `coherence` being
            # excluded, but it widened to a SET — and a set drops the half that
            # made the declaration load-bearing: `t_op_type` is read from the
            # payload and then used only in the `target_op_ids` key, never in the
            # probe. A payload declaring IMPL therefore attached to a `coherence`
            # bridge (and the mirror), silently, on exactly the pair the
            # declaration was about — a mitigation that says "support" damping a
            # necessity. Filtering on `$t` keeps `OperatorTarget.op_type`
            # load-bearing; the EDGE half comes from the one declaration of the
            # storage spelling, `ep.MECHANISM_REL_TYPES` (coherence shares
            # `:IMPL` with IMPL; NAND lives on `:NAND`). The closed set
            # guarantees at most one mechanism per pair, so neither the filter nor
            # the parameter can double-resolve.
            from tortoise.ep import MECHANISM_REL_TYPES
            _bridge_rel = MECHANISM_REL_TYPES.get(t_op_type, "IMPL")
            rows = proj.g.query(
                "MATCH (o:Point {is_operator:true}) "
                "WHERE o.op_type = $t "
                # ⛔ THE `WITH o` IS LOAD-BEARING (#6976): without it the
                # predicate is dropped by the planner and the query returns
                # OTHER points' rows — the same shape the bounded-relationship
                # pin refuses everywhere else.
                "WITH o "
                f"MATCH (o)-[:{_bridge_rel} {{idx:0}}]->(s) "
                f"WHERE {epistemic_disjunction('s')} AND s.id = $src "
                f"MATCH (o)-[:{_bridge_rel} {{idx:1}}]->(d) "
                f"WHERE {epistemic_disjunction('d')} AND d.id = $dst "
                "RETURN o.id LIMIT 1",
                params={"src": t_src, "dst": t_dst, "t": t_op_type},
            ).result_set
            op_id = rows[0][0] if rows else None
        if op_id is None:
            # Deep-miss (DE2E-11 negative): the target mechanism edge is absent
            # — the mitigation must NOT attach (support-edge-first convention).
            _logger.warning(
                "MITIGATES target edge (%s,%s,%s) not found — "
                "mitigation dropped", t_src, t_dst, t_op_type)
            continue
        reason = point_content_by_id(src) if point_content_by_id else ""
        if not reason:
            # ``mitigate_operator`` already wraps the reason in the
            # ``[MITIGATION] `` display prefix (sdk.py; ``why.py`` strips
            # exactly one), so the old ``f"[MITIGATION] {src}"`` fallback
            # stored a DOUBLE prefix whenever the reason could not be
            # resolved (#4716 review P2). Fall back to the raw ref.
            reason = str(src)
        try:
            sdk._mitigate_operator(op_id, reason=reason,
                                  strength=_op_attr(op, "strength") or 0.5)
            _record_link(src, op_id, "MITIGATES")
        except UnaddressableClaimError as e:
            # #9754 (owner prescription, option 1): one unaddressable
            # mitigation is a PER-ITEM skip, not an abort. ``mitigate_operator``
            # REFUSES with ``UnaddressableClaimError`` when the operator's
            # existing mitigation Point carries no ``id``, because every write
            # on that path is id-keyed — it used to return ``{}``, a false
            # success. Classifying it here (rather than letting it unwind) is
            # what keeps the refusal from turning a single unrepairable node
            # into a whole payload's write loop dying mid-graph, which is why
            # #9262 shipped a silent guard instead.
            # The skip is LOUD (warning, naming the operator) and the loop
            # continues: the remaining MITIGATES records still land.
            #
            # ⛔ CATCH THE SUBCLASS, NOT ``ValueError`` (review F3). The
            # parent would swallow this door's OTHER ``ValueError`` guards —
            # strength outside [0, 1] (``sdk.py``), operator not found, point
            # is not an operator, an unknown credibility word — and turn a
            # payload that must ABORT into a warning plus ``continue``. Those
            # are defects in the CALLER's own record, not an unrepairable
            # graph node, and ``apply_payload_operators`` returns only
            # ``created_ids``, so a swallowed one survives as a log line and a
            # silently missing mitigation. ``UnaddressableClaimError`` is a
            # ``ValueError`` subclass (``exceptions.py``), so callers keep one
            # class to reason about while this site says exactly what it means.
            _logger.warning(
                "MITIGATES %r skipped — the target operator's mitigation "
                "cannot be written: %s", src, e)
            continue
    return created_ids


def apply_payload_conflicts(
    proj,
    sdk,
    conflicts: list,
    *,
    advisories: list[dict] | None = None,
    warn=None,
) -> list[str]:
    """Materialize cross-capture competing-evidence conflicts as NAND operators.

    Refuses self-edges (``src == dst``), probes endpoint existence via
    ``sdk._probe_operator_endpoints`` (surfacing missing priors in ``warn`` /
    ``advisories`` instead of silently dropping them), then delegates to
    ``apply_payload_operators`` so conflicts inherit ``#4971`` idempotency and
    created-id provenance.
    """
    if not conflicts:
        return []
    valid_ops: list[dict] = []
    for rec in conflicts:
        src = _op_attr(rec, "src")
        dst = _op_attr(rec, "dst")
        if not src or not dst:
            continue
        if src == dst:
            msg = f"conflict skipped: src and dst both equal {src!r} (self-NAND refused)"
            _logger.warning("%s", msg)
            if warn is not None:
                warn(msg)
            if advisories is not None:
                advisories.append({
                    "code": "conflict_self_edge_skipped",
                    "src": src,
                    "dst": dst,
                    "message": msg,
                })
            continue
        direction = _op_attr(rec, "direction") or "unidirectional"
        op: dict = {
            "src": src,
            "dst": dst,
            "op_type": "NAND",
            "direction": direction,
        }
        label = _op_attr(rec, "label")
        if label:
            op["label"] = label
        valid_ops.append(op)
    if not valid_ops:
        return []
    if sdk is not None and proj is not None and hasattr(sdk, "_probe_operator_endpoints"):
        probe_ids = list(dict.fromkeys(
            ep for op in valid_ops for ep in (op["src"], op["dst"])
        ))
        existing_ids, *_ = sdk._probe_operator_endpoints(proj, probe_ids)
        surviving: list[dict] = []
        for op in valid_ops:
            missing = [ep for ep in (op["src"], op["dst"]) if ep not in existing_ids]
            if missing:
                msg = (
                    f"conflict skipped: endpoint(s) {missing!r} not found in graph "
                    f"(src={op['src']!r}, dst={op['dst']!r})"
                )
                _logger.warning("%s", msg)
                if warn is not None:
                    warn(msg)
                if advisories is not None:
                    advisories.append({
                        "code": "conflict_target_missing",
                        "src": op["src"],
                        "dst": op["dst"],
                        "missing": missing,
                        "message": msg,
                    })
                continue
            surviving.append(op)
        valid_ops = surviving
    if not valid_ops:
        return []
    return apply_payload_operators(proj, sdk, valid_ops)


# ── Supersession application (#2164 Task 3) ────────────────────────────
# Canonical supersession records flow from extractor_v2._supersession_records
# (``{"superseded", "supersedes_by", "evidence"}`` — refs are an entity id
# OR name; pt_<sha> refs are point content-addressed ids, dispatched by
# prefix) OR commit_schema.SupersessionRecord models (the commit reconcile
# records). Extracted here so capture (_extract_session_v2), eval ingest_v2,
# and the hosted commit endpoint (_execute_commit_writes §6b, migrated in
# #2193) share ONE consumer-side discipline.

def _order_pt_records_by_evidence(proj, records, order):
    """#17493: order same-payload pt_ supersession records by evidence time.

    Oldest evidence first, matching chronological ingestion, so an
    out-of-order payload converges with sequential arrival. Records with no
    orderable evidence time keep their payload positions; an all-undated wave
    preserves payload order.
    """
    from .temporal_reconciliation import evidence_instant

    n = len(order)
    pt_positions = [
        pos for pos in range(n)
        if str(_sr_attr(records[order[pos]], "superseded") or "").strip()
        .startswith("pt_")]
    if len(pt_positions) < 2:
        return order

    def _pt_key(rec_idx: int) -> tuple[int, float, int]:
        sb = str(_sr_attr(records[rec_idx], "supersedes_by") or "").strip()
        ev = evidence_instant(proj, sb) if sb else None
        if ev is None:
            return (1, 0.0, rec_idx)
        return (0, float(ev["epoch"]), rec_idx)

    pt_record_indices = [order[pos] for pos in pt_positions]
    # Precision-honest: a wave with ANY undated record keeps payload order —
    # sorting dated records ahead of undated ones would move a middle link
    # ahead of its predecessor and break the chain.
    if any(_pt_key(idx)[0] != 0 for idx in pt_record_indices):
        return order
    pt_record_indices.sort(key=_pt_key)
    for slot, rec_idx in zip(pt_positions, pt_record_indices, strict=True):
        order[slot] = rec_idx
    return order


def _supersession_fold_order(proj, records):
    """#2249: stable fold order for same-payload supersession chains.

    A same-payload chain (A→B and B→C in ONE payload) folds correctly only
    when A→B runs BEFORE B→C: B→C terminalizes B, and the fold-time
    visible-successor gate then skips A→B (its successor B is
    recall-excluded) leaving A live with its fold unjournaled. Payload
    emission order is NOT controllable (extractor embeds preserve LLM order;
    hosted §6b processes external client payloads verbatim) — reverse
    emission [B→C, A→B] is a natural outcome. This pre-pass returns an
    order in which every chain record folds while its successor is still
    live, making the end state order-INDEPENDENT.

    Mechanics: resolve, via TWO batched graph probes (never canonical-id
    math — legacy non-canonical-id carriers make obj-<sha26(name)> unsound;
    see test_apply_supersessions_chain_legacy_noncanonical_mid_node), the
    object each entity record's fold would terminalize (ref side, mirroring
    the loop's id-match-wins / single-name / never-guess discipline) and
    the id-carrying carriers under each successor name. Edge R→S when S's
    fold terminalizes an object in R's successor-candidate set. Stable Kahn
    (min-heap by original index) → fold order. Records that never fold
    (missing/self/pt_ lane), unresolved/ambiguous refs, and cycles + their
    transitive DEPENDENTS (records a cycle member points to) contribute no
    edges and keep PAYLOAD order (deterministic, reproduces pre-fix
    outcomes). Records that FEED a cycle (a cycle member is their
    successor) sort AHEAD of it — deterministic + monotonic (hoisting can
    only add folds; pinned by test_apply_supersessions_cycle_predecessor_hoisted).
    Self-referential successor names (a record's successor resolving back
    onto its OWN target via duplicate-name carriers) contribute no edges —
    the fold-time gate excludes the target itself (code-review P2-1). Edge
    creation excludes R's own target so a divergent same-target claim never
    hoists past its first-emitted sibling. Never raises on payload-content
    doubt — payloads with <2 entity records, unresolved/ambiguous refs, and
    cycles all fail soft to payload order; graph-QUERY failures propagate to
    the caller's try/except fallback (apply_supersessions), which preserves
    pre-fix per-record semantics. Id-less nodes can never be a VISIBLE
    successor (the fold-time gate requires an id), so chains through them as
    a middle/tail link are order-insensitive — but an id-less TARGET still
    participates as a needer of its own successor and sorts normally (its
    refusal is the MAIN LOOP's, not an ordering artifact — pinned by
    test_apply_supersessions_chain_idless_target_is_refused). The main
    loop re-probes per record at fold time (its gates are STATUS-dependent —
    the pre-pass resolves structure only, so no TOCTOU: the Object graph is
    write-static inside apply_supersessions, entities precede every call).
    """
    records = list(records or [])
    n = len(records)
    if n < 2:
        return list(range(n))
    entity = []  # (original_index, ref, supersedes_by) — entity lane only
    for idx, record in enumerate(records):
        ref = str(_sr_attr(record, "superseded") or "").strip()
        supersedes_by = str(_sr_attr(record, "supersedes_by") or "").strip()
        if not ref or not supersedes_by or ref == supersedes_by \
                or ref.startswith("pt_"):
            # missing/self are warned + skipped by the loop; pt_ records
            # ride supersede_knowledge() (separate lane) — none participate in edges
            continue
        entity.append((idx, ref, supersedes_by))
    if len(entity) < 2:
        return _order_pt_records_by_evidence(proj, records, list(range(n)))
    # Batch probe 1 — successor-name candidates (id-carrying rows only: an
    # id-less carrier can never be a VISIBLE successor — the loop's
    # has_visible_distinct requires an id).
    sb_names = sorted({sb for _, _, sb in entity})
    cand_rows = proj.g.query(
        "MATCH (o:Object) WHERE o.name IN $names RETURN o.name, o.id",
        params={"names": sb_names}).result_set
    cand_ids: dict[str, set] = {}
    for name, oid in cand_rows:
        if oid:
            cand_ids.setdefault(name, set()).add(oid)
    # Batch probe 2 — ref-side resolution, mirroring the loop's discipline
    # (apply_supersessions): an id-form ref wins (rows whose id == ref);
    # two ids claiming one ref = corruption never-guess; a name-form ref
    # resolves only via a SINGLE carrier (>1 = never-guess). Distilled to
    # the single object each fold would terminalize (its real id — None for
    # legacy id-less targets, which can never be an edge endpoint: the loop
    # folds them by name but they are id-less, and only id-carrying nodes
    # can be visible successors).
    refs_sorted = sorted({ref for _, ref, _ in entity})
    # #3633 §B.1: the `o.id IN $ids OR o.name IN $names` disjunction is a
    # name-keyed union that mixed two identity spaces in one probe. Resolve the
    # arms APART and dedupe by NODE IDENTITY (``ID(o)``) — so a node matched by
    # BOTH its id and its name is still one row, and two distinct id-less
    # same-name nodes stay two rows. The discipline below is unchanged: an
    # id-form ref wins; a name-form ref resolves only via a SINGLE carrier
    # (>1 = never-guess).
    _id_rows = proj.g.query(
        "MATCH (o:Object) WHERE o.id IN $ids RETURN ID(o), o.id, o.name",
        params={"ids": refs_sorted}).result_set
    _name_rows = proj.g.query(
        "MATCH (o:Object) WHERE o.name IN $names RETURN ID(o), o.id, o.name",
        params={"names": refs_sorted}).result_set
    _seen_nodes: set = set()
    tgt_rows = []
    for _row in list(_id_rows) + list(_name_rows):
        if _row[0] in _seen_nodes:
            continue
        _seen_nodes.add(_row[0])
        tgt_rows.append((_row[1], _row[2]))
    by_id: dict[str, list] = {}
    by_name: dict[str, list] = {}
    for oid, name in tgt_rows:
        if oid and oid in refs_sorted:
            by_id.setdefault(oid, []).append((oid, name))
        if name in refs_sorted:
            by_name.setdefault(name, []).append((oid, name))
    target_id: dict[str, str] = {}  # ref -> real id its fold terminalizes
    for ref in refs_sorted:
        if by_id.get(ref):
            if len(by_id[ref]) > 1:  # duplicate id claim — loop never-guesses
                continue
            target_id[ref] = by_id[ref][0][0]
        elif len(by_name.get(ref, [])) == 1:
            target_id[ref] = by_name[ref][0][0] or None  # legacy id-less → None
        # else ambiguous (>1 name) or dangling → no fold edge is derived, so
        # this record fails SOFT to payload order (order is cosmetic). The
        # RECORD of the refusal is not here: this pre-pass is a pure ordering
        # heuristic with no refusal semantics. The fold itself re-probes per
        # record and is where ambiguity is surfaced — `apply_supersessions`
        # warns `"… skipped (never-guess)"` for the same ref.
    # Edges over ORIGINAL record indices: R must fold before S when S's
    # fold terminalizes an object R's fold needs visible (S.target ∈ R's
    # successor-name candidates). Plan-review P0: the edge runs NEEDER→
    # TERMINALIZER — the producer record (whose visible-successor gate needs
    # its successor live) sorts BEFORE the record that would terminalize it.
    # Over-edging is harmless (fold-order cosmetics only); under-edging
    # fails soft to payload order. Index-space: entity carries ORIGINAL
    # record indices and edges/indeg are keyed by them, so a payload mixing
    # entity records with pt_/self/missing records (which contribute no
    # edges but occupy positions) wires constraints onto the RIGHT records.
    succ: dict[int, list[int]] = {}
    indeg = [0] * n
    for ridx, r_ref, sb in entity:                    # R — supersedes_by sb
        for sidx, s_ref, _s_sb in entity:             # S — terminalizes target_id[s_ref]
            if sidx == ridx:
                continue
            t = target_id.get(s_ref)
            # Exclude R's OWN target (code-review P2-1): the fold-time gate
            # has_visible_distinct excludes the target itself by construction,
            # so an edge keyed on it is spurious — it could hoist a divergent
            # same-target claim ahead of its first-emitted sibling and flip the
            # keep-first winner under duplicate-name carriers.
            if t and t in cand_ids.get(sb, set()) and t != target_id.get(r_ref):
                succ.setdefault(ridx, []).append(sidx)
                indeg[sidx] += 1
    # Stable Kahn over ALL n positions (entity members carry the edges;
    # non-entity records have indeg 0 and keep payload positions): pop the
    # lowest original index among ready nodes; leftover (cycles + their
    # transitive dependents) appends in original-index order == payload
    # order for that block (deterministic, pre-fix outcome).
    import heapq
    ready = [i for i in range(n) if indeg[i] == 0]
    heapq.heapify(ready)
    order: list[int] = []
    while ready:
        i = heapq.heappop(ready)
        order.append(i)
        for j in succ.get(i, []):
            indeg[j] -= 1
            if indeg[j] == 0:
                heapq.heappush(ready, j)
    if len(order) < n:  # cycle block — append leftovers in payload order
        remaining = sorted(set(range(n)) - set(order))
        order.extend(remaining)
    return _order_pt_records_by_evidence(proj, records, order)


#: #5654: cap on the per-record WARN emission from ``apply_supersessions``.
#: Its record loop is fail-open — ``warn(...)`` + ``continue`` per record — so
#: an over-cap batch turns malformed input into ONE WARN line per record.
#: #2243 proposes a Layer-1 cap on ``len(payload.supersessions)`` (PR #5648,
#: still OPEN at #5654's base). Until it lands the ``supersessions`` LIST is
#: Layer-1-ungated on every path — capture, hosted commit §6b and eval ingest
#: all hand this helper the uncapped records (the hosted endpoint does run
#: ``validate_layer1``, but it caps points/entities/operators only; eval splits
#: a payload into two kind-bucketed calls, so its budget is per call) — so this
#: emission bound is the only limit on the storm. It bounds the EMISSION,
#: never the writes: every record is still attempted, and the withheld count
#: is reported in ONE summary warn. 20 keeps every realistic batch (a handful
#: of records) fully verbose while capping a pathological one.
_MAX_SUPERSESSION_WARNS = 20


class _PerRecordWarnBudget:
    """Bound a per-record ``warn()`` emission to a fixed budget (#5654).

    Wraps the caller's warn callable: the first ``limit`` messages are
    emitted verbatim, later ones are counted but not emitted, so a caller
    that warns once per record cannot amplify a malformed batch into one
    WARN line per record. The bound is on the EMISSION only — the caller's
    control flow is untouched (every record is still attempted) — and
    ``suppressed`` lets the caller report the withheld count in ONE summary
    warn.
    """

    __slots__ = ("_emit", "_limit", "total")

    def __init__(self, emit, limit: int) -> None:
        self._emit = emit
        self._limit = limit
        self.total = 0

    def __call__(self, msg, *args, **kwargs) -> None:
        self.total += 1
        if self.total <= self._limit:
            self._emit(msg, *args, **kwargs)

    @property
    def suppressed(self) -> int:
        """Per-record messages counted but not emitted."""
        return max(0, self.total - self._limit)


def _fold_key(name: str) -> str:
    """The writer's folded key for ``name`` — one definition, never a second fold."""
    return normalize_entity_name(name) or ""


def _same_successor(stored: str, successor: str, candidate_names=()) -> bool:
    """Do the STORED ``supersededBy`` and this record's spelling name one successor?

    #12120: the fold stores a NODE's spelling (see :func:`_one_successor_spelling`),
    so an unchanged conversation re-ingested after a fold-equivalent success may
    compare byte-different spellings of ONE entity. Comparing the raw strings
    turned that idempotent dedup into a reported DIVERGENCE plus a ``skipped``
    entry — the fold's keep-first asymmetry inverted on the writer's own key.
    Both call sites (Object and Subject lanes) use this ONE comparison, so the
    two families cannot drift on what "same successor" means.

    ``candidate_names`` is the spelling set the successor PROBE resolved for this
    very record — the CARRIERS' spellings, flattened from ``_entity_rows``'
    groups (never the representatives: a group's representative is the
    merged-away SURVIVOR, whose spelling this record may never have resolved, and
    it can be ``None`` for a group whose survivor was deleted). It is required,
    not decoration: ``_entity_rows`` collapses a merged-away carrier onto its
    SURVIVOR, so a record whose successor is spelled ``"Acme"`` can store the
    survivor's ``"Acme Corporation"`` — a spelling that folds DIFFERENTLY, and
    the fold arm alone would then report every re-ingest of that record as a
    divergence. A stored value that exactly names one of the candidates this
    record resolved IS this record's successor, whichever spelling won.

    ``#5370`` legacy rows carry the old 200-char PREFIX of a long successor
    name, so that form stays accepted (a same-successor re-ingest of a legacy
    row stays a dedup).
    """
    stored = stored or ""
    successor = successor or ""
    if stored == successor:
        return True
    if stored and stored in {str(n) for n in candidate_names if n}:
        return True
    _a, _b = _fold_key(stored), _fold_key(successor)
    if _a and _a == _b:
        return True
    return len(successor) > 200 and stored == successor[:200]


def _one_successor_spelling(names, default: str) -> str:
    """The stored spelling the fold records in ``supersededBy``.

    #12120: ``supersededBy`` is read back BY NAME by every consumer that is not
    this fold — ``audit``'s 4b/4c carrier probes (``carrier.name =
    sup.supersededBy``), ``assembly._probe_visible_successors`` (``o.name IN
    $names``) and the renderer. Those readers are RAW; the successor PROBE here is
    the writer's folded union. Recording the record's spelling therefore records a
    value that names NO node whenever the successor resolved by a fold-equivalent
    spelling, and the ask path then reports "no successor record found" about a
    live successor — the #5370 harm, re-created from the reader side. Storing a
    candidate's OWN spelling keeps the property resolvable by all of them.

    ⛔ Two visible carriers spelled differently under one folded key make "the"
    successor spelling a choice, and choosing one by ROW ORDER is the
    backend-order dependence #2164 P2-2 forbids — so the tie is broken
    deterministically (`min`), and the record's own spelling is preferred only
    when a carrier actually carries it: the record's spelling is whatever the
    extractor wrote, and when no node is spelled that way the stored value names
    nothing, so `audit`'s ``superseded_by_unresolvable`` fires and the renderer
    reports "no successor record found" about a live successor — measured with a
    merged carrier under one folded key (review round 9, P2; a merged entity
    contributes BOTH spellings once the gate reads its carriers, which is what
    narrowed this from "candidates agree").

    ⛔ STATED RESIDUAL — the one path back to the record's spelling, and why it is
    kept. ``spellings`` is empty when EVERY visible candidate carries the folded
    key through ``canonical_name``/``aliases`` with no ``name`` of its own — and
    "visible" means id-bearing (`mid is not None`), so the shape is an
    id-PRESENT legacy row with a NULL ``name``, NOT an id-less one: an id-less
    candidate never reaches this arm (it is refused `no visible successor`
    earlier, measured). The value stored is then the record's spelling, which
    those RAW readers resolve against NO node even though the fold is CORRECT —
    the exact case ``#5370``'s prefix tolerance and ``audit``'s
    ``superseded_by_unresolvable`` exist for. Refusing the fold instead was
    considered and rejected: the successor is real and visible, refusing leaves
    the superseded entity ``live`` and search-visible (the harm this lane
    removes), and the pre-fix behaviour stored the record's spelling
    unconditionally — so this arm can only ever be reached on input the pre-fix
    code also mis-recorded, never on input it got right. That is a RESIDUAL, not
    a guarantee: the claim "never a blind fallback" would be false here, which is
    why it is written down.
    """
    spellings = {str(n) for n in names if n}
    if not spellings:
        return default
    if default in spellings:
        return default
    return min(spellings)


def _id_claimant_counts(g, label: str, rows, id_idx: int) -> dict:
    """How many NODES claim each logical id — counted in the GRAPH, not in ``rows``.

    #12120 (review round 13): :func:`_entity_rows` keeps a duplicate-id entity APART
    before the merge hop, because ``follow_resolved_from`` reads ONE node's
    ``resolved_from`` for an id (``entity_resolver.follow_resolved_from`` — a single
    ``MATCH (n:<label> {id:$id})``). Counting the claimants among ``rows`` was not
    enough: the probe's result set is a SUBSET of the graph, so a duplicate the probe
    did not return left the count at 1, the hop then read the OTHER claimant's
    pointer, and the fold addressed a survivor that no probe had returned — while the
    opposite creation order addressed the probed row instead. Measured: the same
    logical graph grouped onto ``surv`` in one order and onto the row's own id in the
    other, which is the backend-order dependence #2164 P2-2 forbids.

    One query for the whole probe (the property is indexed-free here, so batching
    matters), returning ``{}`` when no row carries an id.
    """
    ids = sorted({str(row[id_idx]) for row in rows
                  if id_idx < len(row) and row[id_idx]})
    if not ids:
        return {}
    return {str(r[0]): int(r[1]) for r in g.query(
        f"MATCH (n:{label}) WHERE n.id IN $ids RETURN n.id, count(*)",
        params={"ids": ids}).result_set}


def _entity_rows(g, label: str, rows, *, id_idx: int = 1,
                 projection: str | None = None, with_groups: bool = False):
    """One representative row per ENTITY — a merged-away carrier is not a second one.

    #12120 supersession-probe site (review round): ``apply_entity_merge`` is NON-destructive, so
    a pair the queue exists to merge keeps TWO live nodes under ONE folded key —
    the retired candidate keeps its own ``canonical_name`` and gains a
    ``resolved_from`` pointer, while the survivor records the same folded key in
    ``aliases``. A probe widened to the writer's folded union therefore returns
    two rows for ONE entity, and counting NODES there disagrees with the writer in
    BOTH directions: it can turn a self-supersession into a real fold (the
    successor arm sees a second "candidate"), and it can refuse a record the write
    door addresses (the ref arm sees a second "carrier").

    Grouping by the ``resolved_from`` hop is HALF the writer's rule
    (``entity_identity._live_holders_same_entity``); liveness is the CALLER's half,
    and this helper deliberately does NOT apply it. The writer is live-only on both
    sides (it reads live holders, then drops a terminal survivor); here a group's
    representative MAY be terminal, and the representative is a NODE carrying its
    own status, so every caller narrows on that column — in ONE of two shapes:

    * the two REF probes narrow only when the never-guess count is >1 (a single
      terminal ex-incarnation is not ambiguity, so it stays a candidate);
    * the two SUCCESSOR probes filter UNCONDITIONALLY and refuse the record when
      nothing visible remains — AT COUNT 1 AS WELL, because folding onto a
      successor no recall surface shows would bury the target behind a dead link
      (``_RECALL_OBJECT_EXCLUDED_STATUS`` / ``SUBJECT_TERMINAL_STATUSES``).

    ⛔ A caller must NOT skip its own narrowing on the strength of this helper: it
    applies NONE, so a SINGLE terminal representative reaches the caller entirely
    unfiltered. A row
    with NO pointer, or two hops to two DIFFERENT survivors, stays its own entity —
    so the never-guess refusal is unchanged for genuinely distinct carriers of one
    folded name.

    The returned row for a group is the SURVIVOR's, because folding onto a
    retired incarnation is the defect this collapse exists to prevent; when the
    survivor is not itself among ``rows`` it is fetched with ``projection`` (the
    caller's own row shape, so the representative stays readable by the caller).
    ``id_idx`` is the id column of that shape — the ref probes carry
    ``(ID(n), n.id, n.name, …)`` while ``_successor_candidates`` carries
    ``(n.id, n.name, n.status)``, and one column index cannot serve both.

    ⛔ Two rows that CLAIM the same id are NOT one entity — that is the
    raw-corruption shape this module already has a refusal for (``len(by_id) > 1``,
    ``\"ambiguous … id\"``). Such rows are kept apart BEFORE the merge hop, each as
    its own entity, so the caller's never-guess discipline still sees two — and so
    the verdict cannot depend on backend row order, which it would if the hop ran
    for a duplicated id and only one duplicate carried ``resolved_from`` (review
    rounds 2 and 6; keying a group on the ``resolved_from`` return, which is the id
    UNCHANGED when there is no pointer, otherwise merges duplicate-id nodes into
    one \"entity\"). Duplicates reached only through the survivor FETCH are caught
    there (``LIMIT 2``).

    ⛔ ``with_groups=True`` returns ``(representative, entity_key, members)``
    instead of the representative alone, and the SUCCESSOR side needs that: its
    questions are asked at two levels. *Is this candidate a different entity than
    the target* is entity-level (a merged carrier is not a second candidate), but
    *is anything under that name VISIBLE* is node-level — `recall_state` and the
    render probe show a live carrier even when the entity's survivor has since
    been retired. A survivor-only representative answered the second question with
    the survivor's own status, so a retired survivor beside a live carrier refused
    a fold that used to apply (review round 8). ``representative`` is ``None`` when
    the survivor is GONE: the group still carries its members, because a live
    carrier is exactly what the visibility question must see (review round 9).
    """
    if not rows:
        return []
    proj = projection or "ID(n), n.id, n.name, n.status, n.supersededBy"
    groups: dict = {}
    # The synthesised per-row keys, kept as a SET rather than recognised by their
    # `row:` prefix — an entity id is opaque text and may itself start with
    # `row:`, and prefix-testing would then skip the survivor fetch and hand back
    # a retired CARRIER (review round 3).
    per_row_keys: set[str] = set()
    # An id claimed by MORE THAN ONE NODE is the duplicate-id corruption. Such rows
    # are kept apart BEFORE the merge hop: `follow_resolved_from` reads one node's
    # `resolved_from` for the id, so the group key — and therefore whether the
    # caller's never-guess fires at all — would depend on backend row order when
    # only one of the claimants carries a pointer (review rounds 2 and 6).
    # ⛔ The claimant count is taken in the GRAPH (see `_id_claimant_counts`), never
    # from `rows`: a duplicate outside the probe's result set is still corruption,
    # and counting only the probed rows let the hop read the OTHER claimant's
    # pointer and address a survivor no probe returned (review round 13).
    _claimants = _id_claimant_counts(g, label, rows, id_idx)
    for row in rows:
        own = row[id_idx] if id_idx < len(row) else None
        own = str(own) if own else None
        # `follow_resolved_from` returns the id UNCHANGED when there is no
        # pointer, so this is the survivor's id for a carrier and the row's own
        # id otherwise; an id-less row cannot be keyed on an id at all.
        hop = None
        if own and _claimants.get(own, 0) <= 1:
            hop = follow_resolved_from(g, label, own)
        if hop:
            key = str(hop)
        else:
            key = f"row:{id(row)}"
            per_row_keys.add(key)
        groups.setdefault(key, []).append(row)
    out = []
    for key, group in groups.items():
        rep = next((r for r in group
                    if r[id_idx] and str(r[id_idx]) == key), None)
        if rep is None and key in per_row_keys:
            # An id-less row IS its own entity (it cannot be merged, so it cannot
            # be a carrier): its group holds exactly itself and there is no
            # survivor to fetch. Dropping it here would make the caller see
            # FEWER candidates than the graph holds — the never-guess refusal
            # stops firing for a live id-less carrier beside a fold-equal one
            # (measured: four suites red, review round 5).
            rep = group[0]
        elif rep is None:
            fetched = g.query(
                f"MATCH (n:{label} {{id:$id}}) RETURN {proj} LIMIT 2",
                params={"id": key}).result_set
            if len(fetched) > 1:
                # Two nodes claim the survivor's id: the corruption the caller's
                # never-guess discipline exists to refuse, reached THROUGH the
                # fetch (neither duplicate is among `rows`, so the pre-pass cannot
                # see it). Returning both hands the caller the same ambiguity it
                # counts for its own rows; taking `fetched[0]` would pick the
                # representative by backend row order — the #2164 P2-2 defect.
                # ⛔ The SHAPE must match the caller's: a group-aware caller
                # unpacks `(rep, key, members)`, so a bare row here raised
                # `not enough values to unpack` out of `apply_supersessions` — a
                # corrupt-id graph must be REFUSED, never an exception that
                # aborts the rest of the batch (review round 9, P1).
                if with_groups:
                    # ⛔ The MEMBERS must survive the fetch (review round 15): the
                    # group's carriers are the rows the widened probe matched, and
                    # one of them may be the record's only VISIBLE successor.
                    # Sending `[dup]` alone replaced them with nodes that MAY be
                    # terminal, or MAY be the target itself — so when that was the
                    # whole member set, the successor-visibility gate reported
                    # "no visible successor" about a live, id-bearing successor and
                    # a fold `main` applied was lost (measured round 15: applied=0,
                    # the target left live and search-visible). The spellings set
                    # lost the resolved spelling the same way.
                    out.extend((dup, key, [*group, dup])
                               for dup in fetched)
                else:
                    out.extend(fetched)
                continue
            rep = fetched[0] if fetched else None
        if rep is None:
            # The survivor is not fetchable (deleted while the `resolved_from`
            # pointer stayed). The REPRESENTATIVE must not be invented — falling
            # back to `group[0]` is the RETIRED CARRIER, and folding onto it is
            # the defect this collapse exists to prevent (review round 5) — but
            # the group is not empty of EVIDENCE either: its members are exactly
            # the carriers the graph holds, and a live one is what `recall_state`
            # shows. A REF probe addresses the representative, so it keeps
            # dropping the group and reporting (the two REF probes then fall
            # through to the Subject lane, whose refusal
            # `"ref carrier's survivor is gone"` names the true reason); a
            # GROUP-AWARE caller is handed `(None, key, group)` and decides for
            # itself — dropping it refused a fold the pre-widening raw arm
            # applied whenever the carrier was still live (review round 9, P2).
            if not with_groups:
                continue
            out.append((None, key, group))
            continue
        out.append((rep, key, group) if with_groups else rep)
    return out


def _ref_candidates(entities, label: str, *, id_idx: int = 1,
                    status_idx: int = 3) -> tuple[list, dict]:
    """The candidate ROWS a REF probe may address, from grouped entities.

    Two rules meet here and must not be traded for each other:

    * a group's representative is its SURVIVOR, and a RETIRED carrier is never
      folded onto — which is why the representative is the survivor in the first
      place (review round 5);
    * a group whose survivor is GONE still holds the carriers the graph has, and
      a carrier that is still LIVE is addressable and visible. Dropping the whole
      group made the ref probe refuse a fold the raw arm applied — the same defect
      round 9 fixed on the SUCCESSOR side, reached from the ref side, where the
      refusal ("no addressable carrier") even claimed the carrier was
      unaddressable while it sat in the graph with an id and a live status
      (review round 10).

    Which rows a group contributes — three arms, in this order:

    * a LIVE representative contributes ITSELF (the survivor is the entity);
    * a TERMINAL representative, or a gone one, contributes its LIVE members —
      a retired survivor beside a live carrier must not refuse a fold the raw arm
      applied (rounds 18/19), and folding onto a TERMINAL member is still the
      round-5 defect, so terminal members are dropped;
    * a TERMINAL representative with no live member contributes itself, because it
      IS the target and the keep-first arms own it (an idempotent re-ingest stays a
      silent dedup).

    The existing never-guess count then reproduces the raw arm's behaviour exactly
    (two live carriers → refuse, one → fold).

    Returns ``(rows, widened_ids)``. ``widened_ids`` names the rows contributed by
    a GONE-SURVIVOR group — the only rows for which the never-guess count is a
    NODE count over ONE entity (two live carriers of one merged entity), not a
    count of entities. A caller that refuses on that count must say so: the
    refusal is "this merged entity's survivor is gone, so its carriers cannot be
    addressed one-of-them", NOT the duplicate-name corruption the ordinary
    never-guess arm reports (review round 17) — otherwise the durable
    ``record_non_folded`` entry claims a repair the graph's own grouping denies and
    the dangling ``resolved_from`` is reported nowhere on this path.

    ``id_idx``/``status_idx`` are the row columns of the projection the caller
    passed to ``_entity_rows`` (the REF probes' 5-column shape by default; the
    successor probes' 3-column ``_SUCCESSOR_PROJECTION`` cannot be read here —
    indexing it blind raised ``IndexError`` out of ``apply_supersessions``, which
    the module's "corruption is a REFUSAL, never an exception" rule forbids).
    """
    terminal = (SUBJECT_TERMINAL_STATUSES if label == "Subject"
                else _RECALL_OBJECT_EXCLUDED_STATUS)
    rows = []
    # ⛔ Carrier id → the GONE-SURVIVOR GROUP it came from (review round 17, second
    # finding). A set of ids alone can only answer "every refused candidate came
    # from SOME gone-survivor group"; two distinct entities with two dangling
    # `resolved_from` pointers then report as "ONE entity whose survivor is gone"
    # and downgrade `main`'s `ambiguous-name` record to `unaddressable-name`, losing
    # the fact that there are two separate repairs to make. Keeping the group key
    # lets `_ref_is_one_gone_entity` ask the question its name states.
    widened: dict = {}
    for rep, key, members in entities:
        # ⛔ A TERMINAL representative is the same question as a GONE one (review
        # round 18): `_entity_rows` makes the representative the SURVIVOR, so a
        # merge-then-supersede graph hands back the RETIRED survivor while a LIVE
        # carrier still holds the name. Replying with the survivor alone sent the
        # ref into the keep-first arm with a terminal target, which refused a fold
        # `main` applied and left the carrier live and search-visible — measured on
        # both families. Same answer as the gone case: contribute the LIVE members.
        if rep is not None and (rep[status_idx] or "") not in terminal:
            rows.append(rep)
            continue
        contributed = False
        for m in members:
            if not m[id_idx] or (m[status_idx] or "") in terminal:
                continue
            rows.append(m)
            contributed = True
            if rep is None and m[id_idx]:
                # ONLY a genuinely GONE survivor's carriers are "widened": a
                # present-but-retired survivor is a real target, not a dangling
                # pointer, so it must not be reported as "survivor is gone".
                widened[str(m[id_idx])] = key
        if rep is not None and not contributed:
            # no live member: the retired survivor IS the target, and the keep-first
            # arms own it (an idempotent re-ingest stays a silent dedup).
            rows.append(rep)
    return rows, widened


def _ref_is_one_gone_entity(rows, widened: dict, *, id_idx: int = 1) -> bool:
    """Every refused REF candidate came from the SAME gone-survivor group.

    The never-guess refusal then means "one merged ENTITY whose survivor is gone",
    not "two entities claim this name" (review round 17). ⛔ "SAME group" is the
    load-bearing word (review round 17, second finding): `widened` maps each carrier
    to the group key it came from, because a set of ids cannot tell one entity from
    several — and two distinct entities with dangling pointers must keep `main`'s
    `ambiguous-name` record rather than be reported as one repairable entity. False
    otherwise, so a genuine duplicate-name/duplicate-id refusal keeps its own arm
    and its own ``record_non_folded`` shape.

    ⛔ The test is PER ROW, not on the surviving id set (review round 18): an
    id-less holder of the same name is NOT in ``widened``, so dropping it from the
    set makes two holders read as one gone entity — the same false report, reached
    by a row the map cannot represent. A row with no id, or an id the map does not
    carry, therefore makes this False and the ordinary never-guess arm reports.

    ``rows`` first, matching :func:`_ref_candidates`' return order: the pair is
    always unpacked together, and a transposed splat is a ``TypeError`` out of a
    corruption path.
    """
    if not widened:
        return False
    keys = set()
    for r in rows:
        rid = str(r[id_idx]) if r[id_idx] else ""
        if not rid or rid not in widened:
            return False
        keys.add(widened[rid])
    return len(keys) == 1


def _id_claimant_count(g, label: str, node_id: str) -> int:
    """How many NODES claim one logical id — the single-id form of
    :func:`_id_claimant_counts`.

    #12120 (review round 14): :func:`_entity_key_of` asks the TARGET the same
    question ``_entity_rows`` asks of its rows, so it must use the same primitive —
    a second, narrower count is how the target's entity became backend-order
    dependent.

    ⛔ Round 16 changed the ANSWER, not the place: the guard still sits in
    :func:`_entity_key_of`, but it returns the refusal (``(None, reason,
    claimants)``) for its callers to report, instead of ``None`` as an ordinary key.
    ``None`` disarmed both consumers — no candidate key can equal it, so
    ``all_candidates_are_target`` could never fire, and every key differs from it, so
    the merged-carrier exclusion stopped excluding. Refusing is what a corrupt id
    requires; where the refusal is REPORTED (after the keep-first arm, so an
    idempotent re-ingest on a corrupt graph stays a dedup) is the lanes' choice.
    """
    if not node_id:
        return 0
    return _id_claimant_counts(g, label, [(None, str(node_id))], 1).get(
        str(node_id), 0)


def _entity_key_of(g, label: str, node_id) -> tuple[str | None, str | None, tuple[str, ...]]:
    """The ENTITY a node belongs to: its survivor's id, or its own — plus the
    REFUSAL that makes the question unanswerable, and what the refusal counted.

    The same rule ``_entity_rows`` groups by, for the one node it does not hand
    back a group for — the supersession TARGET, which is resolved by its own
    probe and compared against successor candidates at entity level.

    Returns ``(key, None, ())`` when the question is answerable, and
    ``(None, reason, claimants)`` when it is NOT: the id has more than one
    claimant, which is corruption, not two incarnations. The claimant guard is
    the one `_entity_rows` applies (review round 14) — ``follow_resolved_from``
    reads ONE node for an id, so a second claimant makes the target's ENTITY, and
    every question compared against it, depend on which claimant the backend
    happened to bind (#2164 P2-2).

    ``claimants`` is what the refusal COUNTED, one entry per claiming NODE — the
    same id repeated when the corruption is a duplicated id (the shape the
    ref-side duplicate-id refusals record at ``len(by_id) > 1``), so the durable
    ``record_non_folded`` entry names the evidence rather than a single carrier
    for a two-claimant refusal (#9876/#12203 review round 16).

    ⛔ The refusal is the SECOND RETURN VALUE, never a ``None`` key
    (review round 15). ``None`` does not refuse anything at the two sites that
    consume this: no candidate key can ever equal it, so the self-supersession
    guard stops firing, and every candidate key differs from it, so the
    merged-carrier exclusion stops excluding — the target's OWN entity group is
    offered as a successor candidate — and the fold stamps EVERY node claiming
    that id, including one that is not the record's target. Measured pre-fix:
    ``applied=1, skipped=[]``, silently. A caller MUST refuse when the reason is
    non-empty, before any key comparison.

    ``(None, None, ())`` is the id-less case: no key and no refusal — both
    callers refuse an id-less target earlier, and it is not an ambiguity.
    """
    if not node_id:
        return None, None, ()
    claimants = _id_claimant_count(g, label, str(node_id))
    if claimants > 1:
        return None, f"ambiguous {label.lower()} id", (str(node_id),) * claimants
    return str(follow_resolved_from(g, label, str(node_id)) or node_id), None, ()


_SUCCESSOR_PROJECTION = "n.id, n.name, n.status"


def _successor_candidates(g, label: str, space: str, params: dict,
                          name: str) -> list:
    """The successor-name candidates of ONE family, over the writer's key space.

    ``space`` must be built against the variable ``n`` (``name_key_space_same_entity("n",
    …)``) — the predicate is per-variable and this query's variable is ``n``.
    """
    if not space:
        return []
    rows = g.query(
        f"MATCH (n:{label}) WHERE {space} "
        "RETURN n.id, n.name, n.status, n.canonical_name, n.aliases",
        params=params).result_set
    return [r[:3] for r in rows or () if r and name_space_row_ok(
        r[1] if len(r) > 1 else None,
        r[3] if len(r) > 3 else None,
        r[4] if len(r) > 4 else None,
        name)]


def _exact_subject_ref_ids(proj, ref: str) -> list:
    """`:Subject` ids whose own ``name`` IS ``ref`` — the family-defer exactness test.

    ⛔ The answer is about PRESENCE, and an ID-LESS holder counts: a `None` entry
    means "an exact-named Subject holds this name and carries no id", which is
    still a yes to the family question and still a refusal the Subject lane owns.
    See the body for the measured regression that filtering it caused.

    #12120 review: a Subject that holds the ref only by FOLD is a TIE, and a tie
    must not silently pick a family; a Subject that holds it EXACTLY is the one
    case where the Object lane was demonstrably the wrong family.
    # ⛔ ONE CALLER, and this is NOT the collapsed-carrier guard (review round 29).
    # The only caller is the family DEFER (`apply_supersessions`, `and
    # _exact_subject_ref_ids(proj, ref)`). The collapse-report guard asks
    # `_subject_family_holds_ref` instead — a DIFFERENT question, and deliberately:
    # that helper's docstring records WHY exactness is the wrong question there (a
    # Subject holding the ref by FOLD or by ID is invisible to it), and the GUARD's
    # own note records the measurement — asking this helper there dropped a fold the
    # Subject lane applies (`applied=0`, `applied=1` once the family's own space is
    # asked). Do not "reconcile the two
    # call sites" by restoring this helper at that guard: it is the bug the commit
    # that introduced `_subject_family_holds_ref` removed.
    """
    space, params = name_key_space_same_entity("s", ref, graph=proj.g, labels=("Subject",))
    if not space:
        return []
    # ⛔ FLATTENED to ids (review round 25): this returned the query's raw
    # `result_set` — one `[id]` ROW per holder — while its name, its `-> list`
    # annotation and its docstring all promise *ids*. The next caller that iterates
    # or sets it got a list of one-element lists (`unhashable type: 'list'`). The
    # siblings (`_live_holders_same_entity`) already flatten.
    # ⛔ PRESENCE, NOT IDENTITY (review round 26, P1): the filter is `if r`, NOT
    # `if r and r[0]`. The caller asks "does the SUBJECT family hold this ref by its
    # exact spelling?" — a PRESENCE question — and an ID-LESS `:Subject` still holds
    # the name. Filtering the falsy id returned `[]` for that holder, which read as
    # "no exact Subject" and let the Object lane fold a fold-only carrier where
    # `main` refused with `id-less subject target` (measured both directions on a
    # lane graph: `if r and r[0]` → `applied=1` and a journaled fold onto the wrong
    # node; `if r` → `applied=0`, the refusal `main` gives). So an id-less holder
    # contributes `None` to the list ON PURPOSE: non-empty is the answer, and a
    # caller that needs real ids must filter `None` itself rather than inherit a
    # silently different question.
    return [r[0] for r in proj.g.query(
        f"MATCH (s:Subject) WHERE {space} AND s.name = $ref RETURN s.id",
        params={**params, "ref": ref}).result_set if r]


def _subject_family_holds_ref(proj, ref: str) -> bool:
    """Does the SUBJECT family hold ``ref`` AT ALL — the space its lane resolves in?

    The guard that reports ``"ref carrier's survivor is gone"`` may only fire when
    the Subject lane cannot take the record either, so it must ask the question that
    lane actually asks. :func:`_exact_subject_ref_ids` answers the DEFER's narrower
    question (a Subject holding the ref by its EXACT name spelling, which outranks a
    fold-only Object); a Subject holding the ref by FOLD is invisible to it, and so
    is one holding it by ID.

    ⛔ BOTH arms, because ``_apply_subject_supersession`` resolves the ref in two
    steps: ``MATCH (s:Subject {id:$ref})`` first, and only then the writer's name
    space. Asking the name space alone dropped a fold the Subject lane applies by
    id, with a warning that no ``:Subject`` holds the ref about a live one
    (review round 16, second finding — measured: applied=0 against a live Subject
    whose id IS the ref; applied=1 once the id arm is asked too).
    """
    if not ref:
        return False
    if proj.g.query(
            "MATCH (s:Subject) WHERE s.id = $ref RETURN s.id LIMIT 1",
            params={"ref": ref}).result_set:
        return True
    space, params = name_key_space_same_entity(
        "s", ref, graph=proj.g, labels=("Subject",))
    if not space:
        return False
    rows = proj.g.query(
        f"MATCH (s:Subject) WHERE {space} "
        "RETURN s.id, s.name, s.canonical_name, s.aliases",
        params=params).result_set
    return any(r and name_space_row_ok(
        r[1] if len(r) > 1 else None,
        r[2] if len(r) > 2 else None,
        r[3] if len(r) > 3 else None,
        ref) for r in rows)


def _apply_subject_supersession(proj, sdk, ref, supersedes_by,
                                sb_entities, *,
                                session_id, evidence, warn, _skip) -> bool:
    """#1423: apply ONE entity supersession whose endpoints are `:Subject`.

    The Subject twin of the Object lane in ``apply_supersessions`` — people
    change roles, teams reorganise, a role is replaced — sequenced after the
    Object path by owner decision 3a on #1350, and consuming the SAME
    kind-agnostic supersession records the extractor already produces
    (``extractor_v2._supersession_records``).

    WHY the write is a ``supersede`` ``EntityMutated`` record and not a
    dedicated event type: the projection-owned status the issue asks for is
    ALREADY the generic entity surface's job. The live write applies the map
    and journals it through the ONE record builder
    (``_journal_entity_mutation``, op ``supersede``), and the ONE generic
    ``SET n += $state`` fold replays it on every canonical label in all four
    replay engines (``rebuild_all`` / ``rebuild`` / ``recover_from_log`` /
    ``backup.restore``) plus the consistency reference fold. A
    ``SubjectSuperseded`` event would have re-cut that machinery per label —
    three hand-synced type lists, a fourth refusal/accept parity gate and a
    second deferred sweep (#2977's correction 5 is the measured cost of that
    route). MEASURED end to end before this landed:
    ``update_entity(subject, status='superseded', supersededBy=...,
    supersededAt=...)`` already round-tripped byte-identically through
    ``rebuild_all``; only the PRODUCER was missing.

    Gates (all mirroring the Object lane, so the two families cannot drift on
    the never-guess / keep-first / visible-successor discipline):

    * **keep-first** — a target already terminal is an idempotent no-op, never
      a re-fold (the Object lane's ``_RECALL_OBJECT_EXCLUDED_STATUS`` check).
    * **never-guess** — an id-form ref must match exactly one Subject; a
      name-form ref must match exactly one carrier. Two id-claimants or two
      name-carriers are ambiguous and are refused with a warning. The TARGET's
      own id is asked the same question: a name-form ref that resolves to ONE
      node whose ``id`` is claimed by two is corruption too, and it is refused
      (``"ambiguous subject id"``) rather than compared against a key
      ``_entity_key_of`` could not resolve.
    * **visible distinct successor** — the successor must carry an id, differ
      from the target, and not itself be terminal; otherwise folding would
      bury the target with no successor a recall surface can show.
    * **reproducible-only** — an id-less target is REFUSED rather than
      name-folded. The journaled fold is id-keyed
      (``MATCH (n:$label {id:$rid}) SET n += $s``); a name-keyed live write
      would therefore journal a record replay cannot re-apply, i.e. it would
      introduce exactly the live≠replay divergence this lane exists to remove.
      No in-tree producer mints an id-less `:Subject` (``_upsert_subject``
      early-returns without one), so the gate is a boundary, not a hot path.

    Returns True iff a supersession was applied (the caller's ``applied``
    counter). Every refusal is warned AND reported through ``_skip`` (the
    caller's ``skipped`` channel, #5365) — never silent.

    STATED BOUND — same-payload Subject CHAINS fold in PAYLOAD order. The
    Object lane's #2249 pre-pass (``_supersession_fold_order``) reorders a
    same-payload chain so each fold runs while its successor is still live;
    that pre-pass probes ``:Object`` only, so a Subject chain contributes no
    edges and is folded in emission order. A payload carrying BOTH ``A→B`` and
    ``B→C`` in the REVERSED order therefore terminalizes B first and the
    visible-successor gate then skips ``A→B``, leaving A live until the next
    capture. Not new exposure (the gate is the same one the Object lane had
    pre-#2249) and not a replay defect — the fold is idempotent in journal
    order — but it IS an asymmetry between the two families. Extending the
    pre-pass means making its two carrier probes label-aware AND resolving a
    record's family the same way the fold does (successor-probe-first) — a
    rewrite of that heuristic, filed as its own issue (#8082) rather than
    smuggled in here.
    """
    # ── ref-side resolution INSIDE the Subject family ────────────────────
    # Resolving the ref in `:Subject` (not `:Object`) is what makes a
    # cross-family record — a Subject successor with an Object ref, or the
    # reverse — refuse here rather than fold half a replacement onto one node.
    by_id = proj.g.query(
        "MATCH (s:Subject) WHERE s.id = $ref "
        "RETURN ID(s), s.id, s.name, s.status, s.supersededBy",
        params={"ref": ref},
    ).result_set
    # Every row the ref RESOLVED to, from either arm — the keep-first arm reads
    # the TARGET ENTITY'S rows (never the whole arm) to keep an idempotent
    # re-ingest silent when the entity's representative (the SURVIVOR) stores
    # something else (rounds 19-20).
    _subj_raw: list = []
    # ⛔ Bound HERE, not inside the name arm (review round 20/21, P1): the
    # keep-first arm below reads it from EITHER arm, so an ID-matched terminal
    # Subject with a divergent successor hit `UnboundLocalError` — and because an
    # exception is not a refusal, one such record aborted the whole batch (the
    # module's contract is the opposite), 500-ing the hosted §6b caller whose
    # earlier steps had already written. The name branch narrows it to the
    # target's own group.
    _subj_target_rows = list(by_id)
    if len(by_id) > 1:
        # #1423 review P2: the Object twin records this refusal durably
        # (``record_non_folded``) as well as warning — the entry IS the
        # record, the log line is only operator visibility
        # (``entity_identity``'s own doctrine). Mirror it, ``label="Subject"``.
        record_non_folded("Subject", ref, [r[1] for r in by_id],
                          shape="duplicate-id")
        warn(f"subject supersession {ref!r} matches {len(by_id)} Subjects "
             f"by id — skipped (never-guess)")
        _skip(ref, supersedes_by, "ambiguous subject id")
        return False
    if by_id:
        _nid, target_id, target_name, target_status, target_sb = by_id[0]
    else:
        # #12120 supersession-probe site: the RAW `name` here was narrower than the write this
        # fold describes, so a fold-equivalent Subject REF was skipped with
        # "ref is not a Subject" and its successor stayed live. The union comes
        # from `entity_identity.name_key_space_same_entity`; the >1 never-guess
        # below is unchanged — it counts candidates over the writer's space, and
        # the rows are grouped by ENTITY first so a merged-away carrier is not
        # counted as a second carrier (see `_entity_rows`).
        _ref_space, _ref_params = name_key_space_same_entity(
            "s", ref, graph=proj.g, labels=("Subject",))
        _subj_rows = (
            proj.g.query(
                f"MATCH (s:Subject) WHERE {_ref_space} "
                "RETURN ID(s), s.id, s.name, s.status, s.supersededBy, "
                "s.canonical_name, s.aliases",
                params=_ref_params,
            ).result_set if _ref_space else [])
        if _ref_space:
            _subj_rows = [
                r[:5] for r in _subj_rows if r and name_space_row_ok(
                    r[2] if len(r) > 2 else None,
                    r[5] if len(r) > 5 else None,
                    r[6] if len(r) > 6 else None,
                    ref)]
        _subj_raw = _entity_rows(
            proj.g, "Subject", _subj_rows,
            with_groups=True)
        by_name, _ref_widened = _ref_candidates(_subj_raw, "Subject")
        # ⛔ The terminal-target rescue below reads the TARGET'S OWN GROUP, never the
        # whole name arm (review round 20): `_subj_raw` is every holder the WIDENED
        # key space matched — multi-entity by construction — so asking all of it
        # whether "the fold happened" answers for other nodes. Measured: one
        # unrelated terminal Subject with a dangling survivor (its rows are dropped
        # by `_ref_candidates`, leaving the target the only candidate) made a
        # GENUINE divergence vanish — `applied=0, skips=[], warns=[]` where `main`
        # warned and where the same graph minus that node reported
        # `terminal subject target`. That is the Object twin's round-19 finding, in
        # the arm the Object twin's fix did not reach.
        if by_name:
            _the_target_node = str(by_name[0][0])
            for _rep, _k2, _members in _subj_raw:
                _group_rows = ([_rep] if _rep is not None else []) + list(_members)
                if any(str(_r[0]) == _the_target_node for _r in _group_rows):
                    _subj_target_rows = _group_rows
                    break
        if len(by_name) > 1:
            # ⛔ A DUPLICATE-ID pair is CORRUPTION, not two incarnations, and the
            # live narrowing below cannot tell them apart: with one claimant
            # terminal it collapses the pair to ONE row, the never-guess refusal
            # never fires, and the fold is applied to a corrupt graph — measured
            # (review round 14) `applied=1, skipped=[]` with two nodes sharing an
            # id, one live and one superseded, where `main` refused. Two rows
            # claiming one id therefore refuse here, BEFORE any narrowing, which is
            # the apart-ness `_entity_rows` documents it preserves.
            _claimed_ids = [str(r[1]) for r in by_name if r[1]]
            if len(_claimed_ids) != len(set(_claimed_ids)):
                record_non_folded("Subject", ref,
                                  display_holder_ids(_claimed_ids),
                                  shape="duplicate-id")
                warn(f"subject supersession {ref!r} matches "
                     f"{len(by_name)} Subjects claiming duplicate ids — "
                     f"skipped (never-guess)")
                _skip(ref, supersedes_by, "ambiguous subject id")
                return False
        if len(by_name) > 1:
            # #12120 review round 6: count the writer's question — LIVE carriers
            # only (`entity_identity._live_holders_same_entity` is live-only, so a
            # terminal ex-incarnation beside a live one is not ambiguity). Narrow
            # to the live rows when one is live; keep the full set when all are
            # terminal (the keep-first arms below own that case).
            _live_rows = [r for r in by_name
                          if (r[3] or "") not in SUBJECT_TERMINAL_STATUSES]
            if _live_rows:
                by_name = _live_rows
        if len(by_name) > 1:
            if _ref_is_one_gone_entity(by_name, _ref_widened):
                # ⛔ One merged ENTITY, not two carriers claiming a name: every
                # refused candidate came from a GONE-survivor group, so the true
                # condition is the dangling `resolved_from`, and the durable
                # shape says so instead of claiming duplicate-name corruption
                # the graph's own grouping denies (review round 17).
                record_non_folded("Subject", ref,
                                  display_holder_ids([r[1] for r in by_name]),
                                  shape="unaddressable-name")
                warn(f"subject supersession {ref!r} resolves to "
                     f"{len(by_name)} carriers of ONE entity whose merged "
                     f"survivor is gone — skipped (no addressable carrier)")
                _skip(ref, supersedes_by, "ref carrier's survivor is gone")
                return False
            # #1423 review P2: durable record, not just a log line — the
            # Object twin's `:1184` call mirrored with `label="Subject"`.
            record_non_folded("Subject", ref,
                              display_holder_ids([r[1] for r in by_name]),
                              shape="ambiguous-name")
            warn(f"subject supersession {ref!r} matches {len(by_name)} "
                 f"Subjects by name — skipped (never-guess)")
            _skip(ref, supersedes_by, "ambiguous subject name")
            return False
        if not by_name:
            # ⛔ `by_name` can be empty because `_ref_candidates` DROPPED the
            # matched carriers (terminal, under a gone survivor) — not because the
            # graph has no such `:Subject`. Saying so was measurably false about a
            # node the graph holds (review round 18), and it also turned an
            # idempotent re-ingest into a fresh refusal where `main` was silent.
            _matched_subj = [r for _rep, _key, _members in _subj_raw
                             for r in _members]
            _matched_subj += [rep for rep, _key, _members in _subj_raw
                              if rep is not None]
            # ⛔ Same requirement as the Object twin below (review round 19): the
            # successor's CARRIER spellings, flattened from the probe's groups —
            # never the representatives, whose spelling this record may never have
            # resolved.
            # ⛔ ONE ENTITY only (review round 21, P3 — the Object twin below):
            # this set is the whole widened probe, so an unrelated dangling
            # incarnation storing this successor must not answer for the record.
            # The group key alone (review round 22, as the Object twin above).
            _matched_is_one_entity = (
                len({_k for _rep, _k, _m in _subj_raw}) <= 1)
            if (_matched_is_one_entity and any(_same_successor(
                    str(r[4] or ""), supersedes_by,
                    candidate_names=[mname
                                     for _rep, _key, members in sb_entities
                                     for _mid, mname, _mst in members])
                   for r in _matched_subj if len(r) > 4)):
                return False
            if _matched_subj:
                # ⛔ Same ENTITY-COUNT classification as the Object twin below
                # (review round 25): `unaddressable-name` tells a repair consumer
                # to fix ONE dangling pointer, which is true only when the matched
                # carriers are carriers of ONE entity. Two distinct entities with
                # dangling pointers keep `main`'s `ambiguous-name` record — the
                # rule `_ref_is_one_gone_entity` states for the sibling arm
                # (round 17) and `test_an_id_less_holder_is_not_a_gone_entity`
                # pins. Answering both shapes alike was the round-23 mis-classification.
                if not _matched_is_one_entity:
                    record_non_folded(
                        "Subject", ref,
                        display_holder_ids(
                            [r[1] for r in _matched_subj if r[1]]),
                        shape="ambiguous-name")
                    warn(f"subject supersession {ref!r} matches "
                         f"{len({_k for _rep, _k, _m in _subj_raw})} Subject "
                         f"entities by name, none addressable — skipped "
                         f"(never-guess)")
                    _skip(ref, supersedes_by, "ambiguous subject name")
                    return False
                record_non_folded(
                    "Subject", ref,
                    display_holder_ids([r[1] for r in _matched_subj if r[1]]),
                    shape="unaddressable-name")
                warn(f"subject supersession {ref!r} matched "
                     f"{len(_matched_subj)} Subject carrier(s) of ONE entity "
                     f"whose merged survivor is gone — skipped "
                     f"(no addressable carrier)")
                _skip(ref, supersedes_by, "ref carrier's survivor is gone")
                return False
            warn(f"subject supersession {ref!r} not found in the graph as "
                 f"a :Subject — skipped (fail-open)")
            _skip(ref, supersedes_by, "ref is not a Subject")
            return False
        _nid, target_id, target_name, target_status, target_sb = by_name[0]
    # Keep-first: a terminal target is never re-folded. Same-successor is a
    # silent idempotent dedup (an unchanged conversation re-ingested); a
    # DIVERGENT successor warns — the Object lane's exact asymmetry, so a
    # conflict stays auditable instead of vanishing.
    if (target_status or "") in SUBJECT_TERMINAL_STATUSES:
        # ⛔ A node matched for the REF may already store exactly this successor
        # while the entity's representative (the SURVIVOR) does not — the Object
        # twin's round-19 guard, and the same reading of the re-ingest rule: an
        # unchanged conversation re-ingested is a dedup, not a divergence.
        if not (
                _same_successor(
                    target_sb or "", supersedes_by,
                    candidate_names=[mname
                                     for _rep, _key, members in sb_entities
                                     for _mid, mname, _mst in members])
                or (not _same_successor(target_sb or "", supersedes_by)
                    and any(_same_successor(
                        str(r[4] or ""), supersedes_by,
                        candidate_names=[mname
                                         for _rep, _key, members in sb_entities
                                         for _mid, mname, _mst in members])
                        for r in _subj_target_rows if len(r) > 4))):
            warn(f"subject supersession {ref!r} already terminal "
                 f"(status={target_status!r}, supersededBy={target_sb!r}) — "
                 f"conflict with {supersedes_by!r} skipped "
                 f"(keep-first, the fold never blind-overwrites)")
            # #5365 + round-3 review: the DIVERGENT arm is a refusal and must
            # reach the caller's `skipped`; only the same-successor arm above
            # stays silent (an unchanged conversation re-ingested is an
            # idempotent dedup, not a refusal).
            _skip(ref, supersedes_by, "terminal subject target")
        return False
    if not target_id:
        warn(f"subject supersession {ref!r} resolved to an id-less "
             f"`{target_name}` — skipped: the journaled fold is id-keyed, so "
             f"a name-keyed live write would not be replayable (#1423)")
        _skip(ref, supersedes_by, "id-less subject target")
        return False
    # ── successor must be a VISIBLE, DISTINCT Subject ────────────────────
    _target_key, _target_refusal, _target_claimants = _entity_key_of(
        proj.g, "Subject", target_id)
    if _target_refusal:
        # ⛔ REFUSE, never compare against a key that was never resolved
        # (review round 15): two nodes claiming one id is corruption, and the
        # entity-level questions below answer "the successor is distinct" for
        # every candidate when the key is ``None`` — the fold would then stamp
        # both claimants, including one that is not this record's target.
        # Ordering is deliberate: this sits where the key used to be computed,
        # AFTER the keep-first arm above. Keep-first never WRITES (it dedups or
        # refuses), so nothing corrupt can be folded before the refusal — and
        # moving it above keep-first would turn every idempotent re-ingest on a
        # corrupt graph into a new reported refusal (the Object twin's placement
        # is the same, review round 16).
        record_non_folded("Subject", ref, _target_claimants,
                          shape="duplicate-id")
        warn(f"subject supersession {ref!r} resolves to an id "
             f"{target_id!r} claimed by more than one Subject — skipped "
             f"(never-guess)")
        _skip(ref, supersedes_by, _target_refusal)
        return False
    _visible_successors = [
        (mid, mname)
        for _rep, key, members in sb_entities
        if key != _target_key
        for mid, mname, mst in members
        if mid is not None and str(mid) != str(target_id)
        and (mst or "") not in SUBJECT_TERMINAL_STATUSES]
    has_visible_distinct = bool(_visible_successors)
    if not has_visible_distinct:
        warn(f"subject supersession {ref!r} skipped — successor "
             f"{supersedes_by!r} resolves only to id-less, target-identical, "
             f"or terminal Subjects (no visible successor under that name)")
        _skip(ref, supersedes_by, "no visible successor")
        return False
    # #16672 (Wave 2C.2): evaluate 3-band probabilistic supersession before
    # folding a guarded/established Subject to terminal status.
    _succ_id = str(_visible_successors[0][0])
    # §4.7 contiguous window (#3644): resolve the predecessor's validTo from
    # the successor's start before any metadata is written; a refusal is a
    # warn+skip on this best-effort lane, never a mutation.
    from tortoise.projection import _now_iso
    from tortoise.sdk import _family_supersession_window
    _instant = _now_iso()
    try:
        _win_to, _win_prec = _family_supersession_window(
            proj, label="Subject", old_id=str(target_id),
            new_id=_succ_id, now=_instant, door="apply_supersessions")
    except ValueError as exc:
        warn(f"subject supersession {ref!r} -> {supersedes_by!r} refused: {exc}")
        _skip(ref, supersedes_by, "inverted window")
        return False
    from tortoise.probabilistic_supersession import (
        evaluate_and_record_supersession,
        stamp_settled_supersession,
    )
    _should_settle, _prob_meta = evaluate_and_record_supersession(
        sdk, str(target_id), _succ_id, label="Subject",
    )
    if not _should_settle:
        return True
    # ── the write: ONE journaled path, live == journal == replay ─────────
    # The stamp is minted HERE and carried in the journaled `state` map, so
    # replay restores the ORIGINAL instant verbatim instead of a rebuild-time
    # one — the #2164-P4 drift class, which the Object twin still exhibits
    # (its live fold falls back to `now` while replay reads the journaled ts).
    #
    # The live statement is `_update_entity`'s non-Point branch VERBATIM (`SET
    # n += $props` with the applied values read back in the SAME statement)
    # rather than a call to it: that surface has no provenance channel, and
    # `session_id` + `evidence` are what makes the record auditable against
    # the conversation it came from — the Object lane's `ObjectSuperseded`
    # carries both. The record itself still goes through the ONE builder
    # (`_journal_entity_mutation`), so the shape cannot drift.
    # #12120: record the SUCCESSOR's spelling, not the record's — every RAW
    # name-keyed reader of `supersededBy` (audit 4b/4c, assembly's
    # visible-successor probe, the renderer) must be able to resolve it, and the
    # probe that found this successor was the WRITER's folded union. See
    # `_one_successor_spelling`.
    _stored_successor = _one_successor_spelling(
        [sname for _sid, sname in _visible_successors], supersedes_by)
    state = {"status": "superseded", "supersededBy": _stored_successor,
             "supersededAt": _instant, "validTo": _win_to,
             "validToPrecision": _win_prec}
    keys = list(state)
    try:
        applied = proj.g.query(
            "MATCH (s:Subject {id:$id}) SET s += $s "
            "RETURN [k IN $keys | properties(s)[k]] AS vals",
            params={"id": target_id, "s": state, "keys": keys},
        )
    except Exception as exc:
        warn(f"subject supersession write failed for {target_name!r}: {exc}")
        _skip(ref, supersedes_by, f"write failed: {exc}")
        return False
    if not applied.result_set:
        # The write matched no `:Subject` at that id (a concurrent delete, or
        # an id another label owns). Nothing was written, so nothing may be
        # journaled — a phantom record would refuse replay.
        warn(f"subject supersession {ref!r} → {supersedes_by!r} did not "
             f"land (the write matched no :Subject {target_id!r}; the "
             f"record is NOT journaled)")
        _skip(ref, supersedes_by, "write matched no subject")
        return False
    vals = list(applied.result_set[0][0])
    if len(vals) != len(keys):
        # Impossible by construction — `[k IN $keys | ...]` is
        # length-preserving — so this is an engine contract breach. LOUD, per
        # the same guard `_update_entity` carries: a silent truncation would
        # journal a state that never existed.
        warn(f"subject supersession state arity mismatch for {target_name!r}: "
             f"{len(keys)} keys vs {len(vals)} values — journalling the "
             f"shorter of the two")
    provenance = {k: v for k, v in
                  (("session_id", session_id), ("evidence", evidence))
                  if v}
    try:
        sdk._journal_entity_mutation(
            "Subject", target_id, "supersede",
            state=dict(zip(keys, vals, strict=False)),
            provenance=provenance or None)
    except Exception as exc:
        # The live write LANDED and the journal append did not. Report it as
        # such (the divergence is real until the next write) instead of
        # counting an applied supersession whose replay will not reproduce it.
        warn(f"subject supersession {ref!r} → {supersedes_by!r} wrote live but "
             f"the journal append FAILED ({exc}) — live != replay until the "
             f"next write")
        _skip(ref, supersedes_by, f"journal append failed: {exc}")
        return False
    stamp_settled_supersession(
        proj, str(target_id), _succ_id, _prob_meta, sdk=sdk, label="Subject")
    return True


def _apply_supersessions_impl(proj, sdk, records, *, session_id, warn=None,
                        skipped=None):
    """Apply canonical supersession records — the ONE consumer-side
    discipline (producer side: extractor_v2._supersession_records).
    pt_ records → supersede_point() CORRECTS (terminal-probed, idempotent);
    entity records → ObjectSuperseded event (id-style, journaled with
    full provenance) + _fold_object_superseded (count-verified).
    #2164/#2193: shared by capture (_extract_session_v2), eval ingest_v2,
    and the hosted commit endpoint (_execute_commit_writes §6b). warn()
    receives the skip/failure of every record UP TO
    ``_MAX_SUPERSESSION_WARNS`` per call; the per-record messages beyond that
    budget are COUNTED, not emitted, and the call then closes with ONE
    summary warn carrying the batch size, the true warning total and the
    withheld count (#5654). An over-cap batch therefore stays SIZED — the
    summary reports the batch size and the true warning total — but its
    records past the budget are not named individually, and the summary does
    not distinguish a withheld benign warning from a withheld malformed one.
    The bound is on the EMISSION only — every record is still
    attempted by the same gates below. The per-record guarantees recorded
    earlier (#2242's "exactly one warn" on a lost concurrent fold, #2164's
    "unresolved refs warn loudly") hold verbatim for any call raising at
    most ``_MAX_SUPERSESSION_WARNS`` per-record warnings; a call above the
    budget has
    its withheld warnings counted, sized and reported in the summary but not
    named individually — whatever their cause (a legitimate batch can exceed
    the budget, e.g. many concurrent-race losses, so exceeding it is not by
    itself evidence of malformed input). The caller-side comments that used to
    promise a per-record "never a silent drop" (``sdk._extract_session_v2``'s
    docstring and call site, ``hosted_api`` §6b,
    ``tools/longmem_eval/ingest_v2``) now state this bounded contract — #5723
    updated them. With ONE explicit
    asymmetry (final-review
    P3): terminal pt_ olds are treated as idempotent re-ingests and
    skipped SILENTLY regardless of the claimed successor (no
    divergence probe — supersede_point would raise on a terminal old);
    terminal ENTITY olds warn keep-first when the claimed successor
    diverges from the stored one. The entity terminal branch is
    REACHABLE, not out-of-band-only: the extractor's S3 search_graph
    calls tortoise_fts_query(entity_type='object', include_terminal=True)
    directly — #3301 made the four search legs exclude terminal Objects by
    DEFAULT, and this prior/RESOLUTION leg opts back into the
    terminal-inclusive view (a prior set is never a surfaced result; the
    same reasoning as assembly's resolver) — so overlapping capture
    (session 2 re-derives a
    supersession whose target session 1 already folded) routes a real
    entity record against a terminal target, and this branch is the
    idempotency mechanism (dedup same-successor / keep-first
    divergence). pt_ terminal olds remain unreachable via capture
    (S3 point exclusion + supersede_point's own guard); their silent
    idempotent skip guards out-of-band delivery. Same-commit supersession
    CHAINS (A→B and B→C in one payload) fold in DEPENDENCY order regardless
    of emission order (#2249): the pre-pass orders records so each fold
    runs while its successor is still live, and the visible-successor gate
    (which warns + skips a fold whose successor is recall-excluded) stays
    the same-payload-vs-cross-commit discriminator at fold time — a
    successor terminalized EARLIER IN THIS PAYLOAD folds after its
    producer; one terminal BEFORE the payload still skips (guard-(h)
    semantics). Returns the number of
    records applied.

    #1423 — TWO entity families. The successor probe is Object-first;
    when no Object carries the successor NAME it probes `:Subject` and
    dispatches to ``_apply_subject_supersession`` (see that docstring for
    why the Subject lane is a ``supersede`` ``EntityMutated`` record rather
    than a dedicated event type, and for the gates it mirrors). Everything
    above applies to BOTH families; only the fold differs, because the
    Object fold (``ObjectSuperseded``) predates the generic entity surface.
    The Object path is byte-identical when an Object carries the name.

    ``skipped`` (#5365) is an OPTIONAL caller-supplied list. When given, one
    ``{"ref", "successor", "reason"}`` dict is appended for every record the
    function did NOT apply. The return stays an ``int`` so existing callers
    are untouched, but a caller that passes ``skipped`` can tell a clean
    batch from one that dropped records — which the callback warning alone
    does not give it, because a caller that does not read logs sees only the
    int. The fail-open posture is UNCHANGED and deliberate: a bad record
    still never aborts the ingest; it just stops being invisible.
    """
    if warn is None:
        warn = _logger.warning
    applied = 0

    def _skip(ref, successor, reason):
        """Record a record that did NOT apply, in the caller's ``skipped``.

        #5365: the fail-open gates below deliberately swallow a bad record
        rather than abort the ingest, but before this channel existed the
        ONLY trace was a callback warning — so a caller that did not read
        logs (the hosted commit endpoint, eval ingest) could not distinguish
        a fully-applied batch from one that silently dropped records. #4021
        made this acute: a retroactive supersession that previously
        SUCCEEDED (while writing an inverted predecessor window) now raises
        into the catch below and became a silent unapplied record.
        """
        if skipped is not None:
            skipped.append({"ref": ref, "successor": successor,
                            "reason": reason})
    # #2249: same-payload chains fold in DEPENDENCY order (a silent stable
    # pre-pass — payloads with <2 entity records or any resolution doubt
    # fall through to payload order). The per-record gates below re-run
    # unchanged at fold time on LIVE status — they remain the
    # same-payload/cross-commit discriminator (guard (h)). A pre-pass
    # failure (transient graph error) fails SOFT to payload order with one
    # warn — pre-fix partial-progress semantics are preserved exactly (the
    # hosted §6b caller runs this bare; capture wraps the whole call).
    records = list(records or [])
    try:
        fold_order = _supersession_fold_order(proj, records)
    except Exception as exc:  # pragma: no cover - transient graph failure
        warn(f"supersession fold-order pre-pass failed ({exc}) — "
             f"falling back to payload order")
        fold_order = list(range(len(records)))
    # #5654: bound the EMISSION of the per-record warns in the loop below.
    # Write semantics are untouched — every record is still attempted by the
    # same fail-open gates — this only stops a malformed batch from producing
    # one WARN line per record. `warn` is caller-supplied (capture passes
    # ``warnings.append``, hosted passes a counting logger delegate, eval
    # passes ``logger.warning``), so the bound applies at this one seam shared
    # by every path. Deliberately a BLANKET bound, not a per-class exemption:
    # exempting the actionable classes would let a broken graph (every fold
    # failing) storm again. The cost is that a warning past the budget is not
    # emitted individually — the summary below reports the withheld count so
    # the malfunction stays visible.
    _raw_warn = warn
    warn = _PerRecordWarnBudget(warn, _MAX_SUPERSESSION_WARNS)
    for i in fold_order:
        record = records[i]
        ref = str(_sr_attr(record, "superseded") or "").strip()
        supersedes_by = str(_sr_attr(record, "supersedes_by") or "").strip()
        evidence = str(_sr_attr(record, "evidence") or "")
        if not ref or not supersedes_by:
            warn(f"supersession record skipped (missing superseded or "
                 f"supersedes_by): {record!r}")
            _skip(ref, supersedes_by, "missing superseded or supersedes_by")
            continue
        if ref == supersedes_by:
            # self-supersession — meaningless, would fold an Object to
            # supersede itself (entity lane) or trip supersede_point's
            # old==new raise (pt_ lane). Every sibling path guards this
            # (the replaced eval inline loop's old_id == new_id → continue;
            # supersede_point raises on old==new; the producer-side
            # id-match short-circuits before its kind filter) — this
            # consumer-side guard is the defense-in-depth sink, placed
            # BEFORE the pt_/entity dispatch so it guards both lanes.
            warn(f"supersession record skipped (self-supersession): {record!r}")
            _skip(ref, supersedes_by, "self-supersession")
            continue
        if ref.startswith("pt_"):
            # Point-level → the canonical supersede_point() CORRECTS (outdated +
            # edge transfer). Terminal-probed first: supersede_point RAISES
            # on a terminal old point (sdk.py supersede_point guard), so a
            # re-ingested/overlapping terminal record is an idempotent
            # silent skip, never a warning and never a raised error.
            rows = proj.g.query(
                "MATCH (n:Point) WHERE n.id IN $ids "
                # #14796: the POSITION columns ride the same probe, so the
                # verdict below asks the two-axis rule the `sdk.supersede_point`
                # guard asks (its Cypher arms read `_live_only`, which has always
                # carried both). Without them a ref closed only by `isClosed` / a
                # `terminal` slot read live here and the call fell through to a
                # door that RAISES — the spurious warning #2498 removed.
                "RETURN n.id, n.status, coalesce(n.outdated, false), "
                "coalesce(n.isClosed, false), n.pipelineSlot",
                params={"ids": [ref, supersedes_by]},
            ).result_set
            # #7822: the verdict is over EVERY node carrying the id. The
            # pre-#7822 last-row-wins dict made it depend on server row order
            # — and disagree with the guard the ``sdk.supersede_knowledge`` below runs,
            # which refuses on ANY terminal row (point ids are not unique, and
            # a bare MATCH binds every matching node).
            present: set[str] = set()
            terminal: set[str] = set()
            for r in rows:
                present.add(r[0])
                if is_terminal_status(
                        r[1], bool(r[2]),
                        is_closed=r[3] if len(r) > 3 else None,
                        stage_slot=r[4] if len(r) > 4 else None):
                    terminal.add(r[0])
            if ref not in present:
                warn(f"point supersession ref {ref!r} not found — "
                     f"skipped (fail-open)")
                _skip(ref, supersedes_by, "ref not found")
                continue
            if ref in terminal and sum(row[0] == ref for row in rows) > 1:
                # #7822: ambiguous terminal references are silent no-ops.
                continue
            # #17493: evidence-time ordering. When the arriving claim is
            # historically older than the claim it is paired against, insert it
            # into its chronological interval instead of letting arrival order
            # replace today's live winner (or refuse as an inverted window).
            try:
                from .temporal_reconciliation import (
                    reconcile_point_supersession,
                )
                _temporal = reconcile_point_supersession(
                    proj, sdk, ref, supersedes_by)
            except Exception as _temporal_exc:
                warn(f"point temporal reconciliation {ref!r} → "
                     f"{supersedes_by!r} failed: {_temporal_exc}")
                _skip(ref, supersedes_by,
                      f"temporal reconciliation failed: {_temporal_exc}")
                continue
            if _temporal is not None:
                if _temporal.get("applied"):
                    applied += 1
                continue
            # #2498: the SHARED terminal vocabulary (status set + the legacy
            # `outdated=true` flag) — the pre-#2498 3-status tuple let an
            # `outdated` / `deprecated` / flag-dead ref fall through to
            # sdk.supersede_knowledge, which now RAISES, turning this documented
            # idempotent no-op into a spurious warning.
            if ref in terminal:
                # already terminal — idempotent re-ingest no-op
                continue
            try:
                sdk.supersede_knowledge(ref, supersedes_by)
                applied += 1
            except Exception as exc:
                warn(f"point supersede {ref!r} → {supersedes_by!r} failed: {exc}")
                # #5365: the fail-open skip this issue is about. #4021 made
                # an inverted successor RAISE where it previously succeeded
                # (while writing the bad window), so this pre-existing,
                # deliberate catch turned a REFUSAL into a silently
                # unapplied record. Record it for the caller.
                _skip(ref, supersedes_by, f"supersede refused: {exc}")
            continue
        # Entity-level — successor FIRST: supersedes_by must be visible
        # (payload entities were already written when capture calls this;
        # eval/hosted write entities before supersessions too). A dangling
        # successor would be INVISIBLE — recall_state excludes superseded
        # Objects — so it is warned + skipped before any fold. Never-guess:
        # duplicate names (distinct ids) are ambiguous — the successor probe
        # must NOT pick one by LIMIT 1 (the same discipline the ref-side
        # probe below applies to ITS >1-name matches).
        #
        # #12120 supersession-probe site: the successor probe asked the RAW `name` while every
        # write this fold describes resolves the FOLDED union (`name` ·
        # `canonical_name` · `aliases`, raw and folded). A record whose successor
        # is named by a fold-equivalent spelling therefore found NO Object, fell
        # through to the Subject lane, and was then skipped as a "dangling
        # successor" (#1183-1188) — the superseded entity stayed `live` and
        # search-visible. The key space is the writer's, from
        # `entity_identity.name_key_space_same_entity` (the ONE definition of who
        # holds a name) — the `has_visible_distinct` / self-alias gates below are
        # unchanged and still see EVERY candidate, so this widens the spelling
        # set, never the decision.
        # The successor arms are written against ONE variable (`n`), which is the
        # variable `_successor_candidates` queries per family: the predicate is
        # per-variable, so an `o.` clause inside `MATCH (s:Subject)` would be a
        # Cypher error (`'o' not defined`), not a miss.
        _sb_space, _sb_params = name_key_space_same_entity("n", supersedes_by, graph=proj.g, labels=("Object", "Subject"))
        # The successor rows are grouped by ENTITY (a merged-away carrier is not
        # a second candidate): the self-alias guard below asks "is every candidate
        # the target", and that question is about entities, not nodes (#12120
        # finding 2 review).
        sb_entities = _entity_rows(
            proj.g, "Object",
            _successor_candidates(proj.g, "Object", _sb_space, _sb_params,
                                  supersedes_by),
            id_idx=0, projection=_SUCCESSOR_PROJECTION, with_groups=True)
        sb_rows = [_rep for _rep, _key, _members in sb_entities]
        # ⛔ The CARRIERS' spellings, flattened from the GROUPS — never the
        # representatives. A representative can be None (round 9's
        # gone-survivor sentinel: a group whose `resolved_from` target has been
        # deleted keeps its members and reports `(None, key, members)`) and it
        # can be the merged-away SURVIVOR, whose spelling this record may never
        # have resolved. Unpacking the representative rows as `(id, name,
        # status)` triples raised `TypeError: cannot unpack non-iterable
        # NoneType` out of `apply_supersessions` — aborting the WHOLE batch with
        # that record in neither `skipped` nor a warn, against the contract the
        # docstring above states ("a bad record still never aborts the ingest"),
        # and on the hosted §6b path turning a deterministic payload into one
        # that can never be ingested.
        _sb_carrier_spellings = {
            str(mname)
            for _rep, _key, members in sb_entities
            for _mid, mname, _mst in members if mname}
        if not sb_rows:
            # #1423: the successor may be a :Subject. #1370 routes the
            # extractor's declared §5 Subject kinds (team / role /
            # organization / naturalPerson / legalPerson) to `:Subject`, and
            # the producer (`extractor_v2._supersession_records`) is
            # kind-AGNOSTIC — so a "team Y replaced by team Z" record resolves
            # here to two Subjects. Before #1423 this branch warned and skipped
            # ("entity supersession is Object-only"), which left a superseded
            # role/team/person `live` forever AND search-visible. The Subject
            # family has its own lane below; it is tried ONLY when no Object
            # carries the successor name, so the Object path is byte-identical.
            subj_rows = _entity_rows(
                proj.g, "Subject",
                _successor_candidates(proj.g, "Subject",
                                      _sb_space, _sb_params,
                                      supersedes_by),
                id_idx=0, projection=_SUCCESSOR_PROJECTION,
                with_groups=True)
            if subj_rows:
                if _apply_subject_supersession(
                        proj, sdk, ref, supersedes_by, subj_rows,
                        session_id=session_id, evidence=evidence,
                        warn=warn, _skip=_skip):
                    applied += 1
                continue
            warn(f"entity supersession {ref!r} skipped — successor "
                 f"{supersedes_by!r} is not an Object or a Subject in the "
                 f"payload entities or the graph (dangling successor)")
            _skip(ref, supersedes_by, "dangling successor")
            continue
        # NB: >1 successor rows are NOT skipped here — the alias scan below
        # (post ref-side resolution) decides. Duplicate names are only
        # harmful when a candidate is the target itself; otherwise the fold
        # is deterministic (display-string-only successor).
        # #5370: the fold stores the successor name in FULL — no 200-char cap.
        # That cap was the fold's OWN behaviour, never a property of the general
        # write path (`create_entity`/`_upsert_object` store Object names
        # verbatim), so it was LOSSY: a >200-char successor was stored as a
        # prefix that names NO Object, so the ask-path name-keyed probe could not
        # verify it and the renderer reported "no successor record found" (fixed
        # here + in projection/entities.py + assembly._state_header_hit).
        # ⛔ #12120: WHOSE spelling is stored changed. The value is now the
        # SUCCESSOR NODE's own spelling (`_one_successor_spelling`), not this
        # record's, because every RAW reader of `supersededBy` (audit 4b/4c,
        # `assembly._probe_visible_successors`, the renderer) compares `name` by
        # equality while the successor probe resolves the writer's folded union.
        # The DEDUP/keep-first probe below therefore compares against that stored
        # form in the writer's key space (`_same_successor`), accepting: the
        # stored value, this record's FOLD-EQUAL spelling, a spelling that IS one
        # of the candidates this record resolved, or — for rows folded BEFORE
        # #5370 — the old 200-char prefix. The stored value is also what the
        # journaled event carries (one value, live == journal == replay), so for
        # rows folded AFTER #5370 live and replay agree byte-for-byte. A LEGACY row does not: live holds the
        # old prefix while the journal holds the full name, so a rebuild
        # REWRITES the prefix to the full name. That is a benign one-way
        # healing — the journal is the reconstruction source and its value
        # is the correct one — but it IS a real live↔replay difference on
        # pre-fix rows, pinned by
        # test_rebuild_all_rewrites_a_legacy_prefix_to_the_journaled_full_name.
        # No truncation happens here — only at the compare (legacy tolerance).
        # #3633 §B.1: the `o.id IN $ids OR o.name IN $names` union is split
        # into two probes, deduped by NODE IDENTITY (``ID(o)``) — the
        # disambiguation below is unchanged (an id match is unambiguous and
        # wins; the >1-name never-guess stays).
        #
        # #12120 supersession-probe site: the NAME arm asked the RAW `name` while the write
        # this fold describes resolves the FOLDED union, so a fold-only REF was
        # skipped with the wrong reason ("ref is not a Subject" for a Subject
        # ref, "not found" for an Object one) and its successor stayed live. The
        # arm's key space is the writer's, from
        # `entity_identity.name_key_space_same_entity`; the never-guess/duplicate-
        # id discipline below is unchanged — it still counts every candidate
        # under that space.
        _id_rows = proj.g.query(
            "MATCH (o:Object) WHERE o.id = $ref "
            "RETURN ID(o), o.id, o.name, o.status, o.supersededBy",
            params={"ref": ref},
        ).result_set
        _ref_space, _ref_params = name_key_space_same_entity("o", ref, graph=proj.g, labels=("Object",))
        _name_rows = proj.g.query(
            f"MATCH (o:Object) WHERE {_ref_space} "
            "RETURN ID(o), o.id, o.name, o.status, o.supersededBy, "
            "o.canonical_name, o.aliases",
            params=_ref_params,
        ).result_set if _ref_space else []
        if _ref_space:
            _name_rows = [
                r[:5] for r in _name_rows if r and name_space_row_ok(
                    r[2] if len(r) > 2 else None,
                    r[5] if len(r) > 5 else None,
                    r[6] if len(r) > 6 else None,
                    ref)]
        # A node the ID arm already claimed is an id match, not a name match:
        # the dedupe keeps the id side's precedence (and the by_name arm must
        # not count it twice). The name arm's rows are then grouped by ENTITY, so
        # a merged-away carrier does not read as a second carrier and the
        # `len(by_name) > 1` refusal below asks the writer's question (#12120
        # supersession-probe site review).
        _id_node_keys = {_row[0] for _row in _id_rows}
        rows = [list(_row[1:]) for _row in _id_rows]
        _name_entities = _entity_rows(
            proj.g, "Object",
            [_row for _row in _name_rows if _row[0] not in _id_node_keys],
            with_groups=True)
        _name_arm_rows, _name_widened = _ref_candidates(_name_entities, "Object")
        # Does every matched row belong to ONE entity? The gone-survivor dedup
        # below may only answer for a single entity (review round 21, P3).
        # ⛔ The GROUP KEY is the entity test and nothing else may be conjoined
        # with it (review round 22): one entity legitimately holds TWO carriers
        # (a non-destructive merge of two candidates onto one survivor), so adding
        # a distinct-id count made a merged entity's idempotent re-ingest refuse as
        # "ref carrier's survivor is gone" — the regression class this branch
        # forbids. Two DIFFERENT entities can never share a key.
        _name_is_one_entity = len({_k for _rep, _k, _m in _name_entities}) <= 1
        if (not rows and _name_rows and not _name_arm_rows
                and not _subject_family_holds_ref(proj, ref)):
            # #12120 review: the name arm DID match carriers and every one of
            # them collapsed away (its `resolved_from` survivor is gone), so the
            # Object lane has nothing to fold. Reporting the WRONG reason is the
            # only defect here — and it is only a defect when the SUBJECT lane
            # cannot take the record either: a ref that is a live `:Subject`
            # whose successor is carried by both families still folds below
            # (`#1423`), and skipping it here would DROP a fold that applies.
            # So ask the FAMILY's question — `_subject_family_holds_ref`, i.e. the
            # space `_apply_subject_supersession` resolves the ref in (its `s.id`
            # arm, then the writer's name space) — not the defer's EXACTNESS test: a
            # Subject that holds the ref only by fold (or by id) is invisible to
            # that narrower test, so asking it dropped a fold the Subject lane
            # applies and reported "no :Subject holds the ref" about a live one
            # (review round 16, measured: applied=0; applied=1 once the guard asks
            # the family's own question).
            # ⛔ "Collapsed away" is now true only of groups with NO live member:
            # `_ref_candidates` hands a gone-survivor group's LIVE carriers back
            # as addressable (review round 10), so reaching this branch means the
            # matched nodes are all terminal or id-less — not merely orphaned.
            # ⛔ An IDEMPOTENT re-ingest must stay silent (review round 18): the
            # target may already carry exactly this successor, in which case the
            # keep-first arms would have deduped it without a word — but the guard
            # runs BEFORE them, so reporting here turned every re-ingest into a
            # fresh `skipped` entry and two warnings, which the branch's own rule
            # forbids ("only the same-successor arm stays silent … an idempotent
            # dedup, not a refusal"). Measured on `main`: `applied=0, skips=[],
            # warns=[]` for that shape.
            # ⛔ `candidate_names` is REQUIRED here (review round 19): the fold
            # stores the successor NODE's spelling (`_one_successor_spelling`), so
            # the ordinary success path — a successor resolved by its folded key —
            # stores a value that is NOT this record's, and the fold arm cannot see
            # that it is the same successor. Without the candidate set, a re-ingest
            # of an ALREADY-FOLDED record was reported as a fresh refusal and wrote
            # a durable `unaddressable-name` entry (the round-18 class, for the
            # shape where the stored spelling happens to equal the record's, was
            # fixed the same way).
            # ⛔ ONE ENTITY only (review round 21, P3): `_name_rows` is the whole
            # widened probe — multi-entity by construction — so one unrelated
            # dangling incarnation storing this successor must not answer for the
            # record. Measured: two gone-survivor entities, one storing this
            # successor and one storing another, were absorbed SILENTLY
            # (`applied=0, skips=[], warns=[]`) where `main` recorded
            # `ambiguous-name` with its own warn and NO `_skip` — a divergence with
            # no `skipped` entry, which is the one-entry-per-unapplied-record
            # contract (#5365). ⛔ `main` does NOT refuse this shape "with
            # `ambiguous object name`": that string does not exist in `main` at all
            # (corrected — review round 31; see the round-29/30 note below, which
            # this paragraph contradicted).
            if (_name_is_one_entity
                    and any(_same_successor(str(r[4] or ""), supersedes_by,
                                            candidate_names=_sb_carrier_spellings)
                            for r in _name_rows)):
                continue
            # ⛔ The DURABLE SHAPE is classified by ENTITY COUNT, not chosen here
            # (review round 25): the `not by_name` arm is reached by shapes the
            # `by_name > 1` arm above classifies two different ways, and answering
            # both with `unaddressable-name` told a repair consumer to fix ONE
            # dangling pointer where the graph holds two entities — the exact
            # downgrade `_ref_is_one_gone_entity` was written to prevent (round 17:
            # "two distinct entities with dangling pointers must keep `main`'s
            # `ambiguous-name` record rather than be reported as one repairable
            # entity"). ⛔ `main` refuses this SHAPE with an `ambiguous-name` record
            # and then `continue`s with NO `skipped` entry
            # (`by_name = [r for r in rows if r[1] == ref]; len(by_name) > 1`) — the
            # `_skip` below is THIS branch's #5365 fix, not parity, and `main` never
            # emits the string "ambiguous object name" at all — its only two
            # `ambiguous …` skip reasons are `ambiguous subject id` and `ambiguous
            # subject name` (main's Object duplicate-id arm records `duplicate-id` and
            # `continue`s with no `_skip` either; the Object twin's missing `_skip` is
            # exactly the gap #5365 names — review round 30).
            # `test_an_id_less_holder_is_not_a_gone_entity` already pins that rule
            # on the sibling arm — so the `_name_is_one_entity` test decides the
            # shape HERE too, rather than gating only the silent-dedup `continue`.
            if not _name_is_one_entity:
                record_non_folded(
                    "Object", ref,
                    display_holder_ids([r[1] for r in _name_rows if r[1]]),
                    shape="ambiguous-name")
                warn(f"supersession ref {ref!r} matches "
                     f"{len({_k for _rep, _k, _m in _name_entities})} Object "
                     f"entities by name, none addressable — skipped "
                     f"(never-guess)")
                _skip(ref, supersedes_by, "ambiguous object name")
                continue
            # The entry is the record (review round 18): both twin refusals
            # (`unaddressable-name` on the Subject lane and on the Object id arm)
            # write one, so a warn + `_skip` alone was invisible to the repair
            # consumer that reads `non_folded_entries()`.
            record_non_folded(
                "Object", ref,
                display_holder_ids([r[1] for r in _name_rows if r[1]]),
                shape="unaddressable-name")
            warn(f"supersession ref {ref!r} matched {len(_name_rows)} "
                 f"Object(s) of ONE entity whose merged survivor is gone, and no "
                 f":Subject holds the ref — skipped (no addressable carrier)")
            _skip(ref, supersedes_by, "ref carrier's survivor is gone")
            continue
        if not rows and not _name_arm_rows:
            # #1423 review P2: the SUCCESSOR probe above is Object-FIRST, so a
            # successor name carried by BOTH families routes this record into
            # the Object lane even when the REF is a Subject (`Subject(A)`,
            # `Subject(B)`, `Object(B)`). This ref probe is Object-only, so it
            # finds nothing and the pre-fix code warned "ref not found" and
            # `continue`d — DROPPING a fold that IS representable, and
            # reporting it nowhere in `skipped` (against
            # `apply_supersessions`' one-entry-per-unapplied-record contract,
            # #5365). Hand the record to the SUBJECT lane instead: it resolves
            # the ref inside its own family and `_skip`s with
            # "ref is not a Subject" when the ref is not one, so a miss is
            # reported exactly once rather than silently dropped. The ref
            # looks the same either way — the successor probe is what chose
            # the lane, and the successor is the family's identity.
            subj_rows = _entity_rows(
                proj.g, "Subject",
                _successor_candidates(proj.g, "Subject",
                                      _sb_space, _sb_params,
                                      supersedes_by),
                id_idx=0, projection=_SUCCESSOR_PROJECTION,
                with_groups=True)
            if _apply_subject_supersession(
                    proj, sdk, ref, supersedes_by, subj_rows,
                    session_id=session_id, evidence=evidence,
                    warn=warn, _skip=_skip):
                applied += 1
            continue
        # #12120 supersession-probe site review: a FOLD-ONLY Object ref match must not outvote
        # an EXACT Subject ref match. The lane is chosen by the SUCCESSOR probe
        # (Object-first), so once the successor probe widened, a record whose
        # successor happens to share a folded key with some Object was routed
        # here even when its REF is a Subject's own name — and the widened ref
        # probe then found the case-variant Object and superseded it instead (a
        # silent wrong-node write that replays). Defer to the Subject lane when
        # the Object match is not by id and not by an EXACT name, and the Subject
        # family holds the ref; otherwise the Object lane keeps its precedence.
        # #12120 supersession-probe site review (round 3): the defer needs the SAME exactness
        # test on BOTH sides. The Object side is "not by id and not by an exact
        # name"; a Subject that holds the ref only by FOLD is a tie, and a tie
        # must not silently pick a family — the Object lane keeps its recorded
        # Object-first precedence (the successor probe chose it), and a Subject
        # that holds the ref EXACTLY is the only case where the Object lane was
        # demonstrably the wrong family.
        # ⛔ The exactness test reads the UNGROUPED arm (`_name_rows`), not the
        # collapsed representatives: `_name_arm_rows` holds one row per ENTITY
        # and that row is the SURVIVOR's, so an Object whose OWN name IS `ref`
        # but which a merge collapsed onto a differently-named survivor would
        # read as "not exact" and hand the record to the Subject lane —
        # superseding a Subject while the exact-name Object carrier stayed live,
        # inverting the precedence this branch exists to keep (review round 13).
        _exact_object_hold = any(
            str(_row[2]) == ref for _row in _name_rows
            if _row[0] not in _id_node_keys)
        if (not rows
                and not _exact_object_hold
                and _exact_subject_ref_ids(proj, ref)):
            subj_entities = _entity_rows(
                proj.g, "Subject",
                _successor_candidates(proj.g, "Subject",
                                      _sb_space, _sb_params,
                                      supersedes_by),
                id_idx=0, projection=_SUCCESSOR_PROJECTION,
                with_groups=True)
            if _apply_subject_supersession(
                    proj, sdk, ref, supersedes_by, subj_entities,
                    session_id=session_id, evidence=evidence,
                    warn=warn, _skip=_skip):
                applied += 1
            continue
        # #2164 review (P2-2): rows[0] was backend-order-dependent — the OR
        # probe can return BOTH an id-match row (ref == an Object's id) AND a
        # DIFFERENT Object's name-match row for one ref (e.g. a legacy no-id
        # Object whose name happens to equal another Object's id). Deterministic
        # preference: when ref equals an Object's id, that row wins — an id
        # match is unambiguous, a same-string name match is the ambiguous side.
        # The >1-name-match never-guess below stays for name refs, where the
        # graph offers no tiebreak.
        by_id = [r for r in rows if r[0] == ref]
        if len(by_id) > 1:
            # two nodes claim the same id — raw-corruption artifact.
            record_non_folded("Object", ref, [r[0] for r in by_id],
                              shape="duplicate-id")
            warn(f"supersession ref {ref!r} matches {len(by_id)} Objects "
                 f"by id — skipped (never-guess)")
            _skip(ref, supersedes_by, "ambiguous object id")
            continue
        if by_id:
            obj_id, obj_name, o_status, o_sb = by_id[0]
        else:
            # The NAME arm's rows are the candidates the widened key space
            # matched — read from the arm itself rather than re-comparing
            # ``r[1] == ref``: a fold-equivalent holder (or one reached through
            # the merge's `aliases`) keeps its OWN raw name, so a spelling
            # comparison would discard exactly the rows this fix exists to see.
            # They are grouped by ENTITY (``_entity_rows``), so a merged-away
            # carrier of the SAME entity does not read as ambiguity.
            by_name = [list(_row[1:]) for _row in _name_arm_rows]
            # #12120 review round 6: the never-guess COUNT must ask the writer's
            # question, which is LIVE-only — a terminal ex-incarnation is not a
            # competing carrier (the door mints a second live node under one
            # folded key exactly because `_live_holders_same_entity` is
            # live-only). Without this, widening the probe made a SUPERSEDED
            # node's `canonical_name` count as a second carrier and a fold that
            # used to apply was refused — the reader/writer disagreement this
            # issue removes, in the other direction. Narrow to the LIVE rows when
            # one entity is live; keep the full set when every row is terminal
            # (the keep-first arms below own that case).
            if len(by_name) > 1:
                # ⛔ A DUPLICATE-ID pair is CORRUPTION, not two incarnations, and
                # the live narrowing below cannot tell them apart: with one
                # claimant terminal it collapses the pair to ONE row, the
                # never-guess refusal never fires, and a corrupt fold is APPLIED —
                # measured (review round 14) `applied=1, skipped=[]` with two
                # nodes sharing an id, one live and one superseded, and the
                # live/journal/replay paths then disagreed (`main` refused this
                # shape outright). Two rows claiming one id therefore refuse
                # here, BEFORE any narrowing — the apart-ness `_entity_rows`
                # documents it preserves.
                _claimed_ids = [str(r[0]) for r in by_name if r[0]]
                if len(_claimed_ids) != len(set(_claimed_ids)):
                    record_non_folded("Object", ref,
                                      display_holder_ids(_claimed_ids),
                                      shape="duplicate-id")
                    warn(f"supersession ref {ref!r} matches "
                         f"{len(by_name)} Objects claiming duplicate ids — "
                         f"skipped (never-guess)")
                    _skip(ref, supersedes_by, "ambiguous object id")
                    continue
            if len(by_name) > 1:
                _live_rows = [r for r in by_name
                              if (r[2] or "") not in _RECALL_OBJECT_EXCLUDED_STATUS]
                if _live_rows:
                    by_name = _live_rows
            if len(by_name) > 1:
                if _ref_is_one_gone_entity(by_name, _name_widened, id_idx=0):
                    # ⛔ One merged ENTITY, not two carriers claiming a name
                    # (review round 17): the refusal is the dangling
                    # `resolved_from`, and its durable shape must not claim the
                    # duplicate-name corruption this graph does not have.
                    record_non_folded("Object", ref,
                                      display_holder_ids(
                                          [r[0] for r in by_name]),
                                      shape="unaddressable-name")
                    warn(f"supersession ref {ref!r} resolves to "
                         f"{len(by_name)} carriers of ONE entity whose merged "
                         f"survivor is gone — skipped (no addressable carrier)")
                    _skip(ref, supersedes_by,
                          "ref carrier's survivor is gone")
                    continue
                # never-guess: two Objects claim the same name, do not pick
                # one (a blind LIMIT 1 would fold an arbitrary carrier).
                record_non_folded("Object", ref,
                                  display_holder_ids([r[0] for r in by_name]),
                                  shape="ambiguous-name")
                warn(f"supersession ref {ref!r} matches {len(by_name)} Objects "
                     f"by name — skipped (never-guess)")
                # #5365: the caller's one-entry-per-unapplied-record contract —
                # the Subject twin always reported this, the Object branch did
                # not, so the refusal was invisible to whoever reads `skipped`.
                _skip(ref, supersedes_by, "ambiguous object name")
                continue
            if not by_name:  # pragma: no cover - probe WHERE clause guarantees
                warn(f"supersession ref {ref!r} matched a row via neither id "
                     f"nor name — skipped (never-guess)")
                _skip(ref, supersedes_by, "nameless object target")
                continue
            obj_id, obj_name, o_status, o_sb = by_name[0]
        # #3590: the target's id IS the identity, and there is no synthesized
        # fallback — an id-less target is refused below. Everything downstream
        # (the alias scan, the visible-successor scan, the journal record and
        # the fold) addresses the id alone.
        real_obj_id = obj_id
        if not obj_id:
            # #2164 review (P2-1): a legacy id-less Object (raw-Cypher-created
            # BEFORE canonical obj-<sha26(name)> minting — every supported write
            # path assigns the canonical id) probes back with o.id = None.
            # Emitting id=None was a SILENT DROP: the JSONL branch of
            # sdk._emit_event early-returns when id is None and the GraphEvent
            # payload became {} — the ObjectSuperseded journaled NOWHERE (the
            # M2 provenance gap). Never guess an id when the name is also gone.
            if not obj_name:
                # #12120 review round 7: REACHABLE now, and it must report. The
                # widened arm matches `canonical_name`/`aliases`, so a legacy
                # Object carrying a folded key with NEITHER id NOR name arrives
                # here — pre-widening `o.name = $ref` could not match a NULL
                # name, so this branch fell through to the "ref is not a
                # Subject" report instead. Dropping it silently would be the
                # #5365 gap this lane closes everywhere else (and three lines
                # below for the id-less-but-named case).
                warn(f"supersession ref {ref!r} resolved to an Object with "
                     f"neither id nor name — skipped (never-guess)")
                _skip(ref, supersedes_by, "id-less nameless object target")
                continue
            # #3590: REFUSE, never synthesize. The old branch fabricated the
            # canonical name-derived id (`obj-<sha26(name)>`) so the journal
            # carried "a real, auditable id" for an id-less legacy node. That
            # id was a function of the NAME — the defect this change removes —
            # and it does not exist any more. Synthesizing one now would fold
            # onto nothing live and, worse, mint a phantom identity in the
            # journal. An id-less target is unaddressable: record it and skip.
            # ⛔ The candidates must name what the refusal COUNTED (#9876 review
            # round 14, minor): this branch is reached with exactly one holder —
            # the id-less one — and `[]` said the refusal had none. `shape` is
            # the module's own spelling for it (`entity_identity`'s
            # `_record_unaddressable`, which records `["<id-less>"]`): the target
            # IS registered, it just carries no id, so `unregistered-reference`
            # described the wrong thing.
            record_non_folded("Object", ref, display_holder_ids([obj_id]),
                              shape="unaddressable-name")
            warn(f"supersession ref {ref!r} resolves to an id-less Object "
                 f"(no id to address or journal) — skipped (#3590)")
            # #5365 (review round 6): the Subject twin already reports this
            # (`"id-less subject target"`); an id-less Object is reachable —
            # `_entity_rows` deliberately keeps an id-less row as its own
            # representative — so the drop must reach the caller's `skipped`
            # too, together with the `record_non_folded` entry above.
            _skip(ref, supersedes_by, "id-less object target")
            continue
        # #2164 review (P1 advisory + round-2 ISSUE 4): the string-equality
        # self-guard above only catches ref == supersedes_by on the SAME
        # string. Two remaining hazards share one root — a successor
        # candidate that IS the ref-side Object:
        #   (a) MIXED id/name self-reference (superseded = the canonical id,
        #       supersedes_by = that same Object's name) would fold a LIVE
        #       Object onto ITSELF (status='superseded', supersededBy=<its
        #       own name>) → it vanishes from recall_state's default view
        #       (the ISSUE A harm class via a different spelling);
        #   (b) duplicate-named successors: a blind LIMIT 1 could pick the
        #       target as "the successor" — the same self-fold in disguise.
        # Scan ALL successor rows for id equality against the ref-side
        # resolution: canonical id equality is unambiguous proof that the
        # record's successor is the target itself → skip (never-guess). When
        # NO candidate aliases the target, duplicate-named successors are
        # NOT a blocker — the fold stores only the successor DISPLAY string
        # (supersedes_by) and never references a successor node, so the fold
        # result is deterministic across same-named candidates. (Pre-
        # round-2 the >1-name probe skipped the whole record, silently
        # unfolding legit supersessions whose ref side was an unambiguous
        # canonical id.) Legacy id-less self-spellings cannot reach this
        # scan: legacy refs resolve by name (obj_name == ref), so a
        # self-alias there requires supersedes_by == ref — already absorbed
        # by the string-equality guard above.
        # Self-alias ⇔ EVERY successor candidate is the target itself — i.e.
        # no DISTINCT successor exists under that name (a pure self-fold with
        # nothing left visible as the successor). Legacy id-less rows can
        # never make this True: a legacy target resolves by name (obj_name ==
        # ref), so a self-alias there requires supersedes_by == ref — already
        # absorbed by the string-equality guard above; any id-less row
        # reaching this scan is a DISTINCT successor (different name) and
        # correctly forces all() to False.
        # The target's ENTITY, for the two entity-level questions below and the
        # node-level one in the visible-successor gate (#12120 review round 8).
        # ⛔ The refusal is NOT consumed here (review round 16): with a ``None``
        # key the self-supersession scan below can never fire (`key == None` is
        # never true), so the scan decides nothing about an unresolved key — and
        # refusing HERE would pre-empt the terminal keep-first arm, turning every
        # idempotent re-ingest on a corrupt graph into a new reported refusal
        # (the Subject twin's placement, and its reasoning, are identical).
        # `not _target_refusal` keeps that explicit rather than incidental.
        _target_key, _target_refusal, _target_claimants = _entity_key_of(
            proj.g, "Object", real_obj_id)
        all_candidates_are_target = (
            bool(sb_entities) and not _target_refusal
            and all(real_obj_id is not None and key == _target_key
                    for _rep, key, _members in sb_entities))
        if all_candidates_are_target:
            warn(f"supersession record skipped (self-supersession via "
                 f"id/name aliasing): {record!r} resolves both sides to "
                 f"{obj_name!r} (id {real_obj_id!r}) — no distinct "
                 f"successor exists under that name")
            # #5365: `apply_supersessions` promises one `{ref, successor,
            # reason}` dict for EVERY record it did not apply — the sibling
            # string-equality guard (`"self-supersession"`) and both refusals
            # above report, so this branch must too; a budgetable warn alone left
            # the drop invisible to whoever reads `skipped` (review round 2).
            _skip(ref, supersedes_by, "self-supersession via id/name aliasing")
            continue
        # round-4 review (P2-2): any target already in a recall-excluded
        # status (superseded/deprecated/archived/retracted — the #1350
        # object exclusion tuple, not just 'superseded') is terminal: a
        # re-record must dedup on same-successor or keep-first on divergence
        # — never re-fold. Pre-fix an archived/retracted/deprecated target
        # fell through to the fold, clobbering e.g. archived→superseded
        # (and for retracted, reversing the #689 leak-guard direction).
        if (o_status or "") in _RECALL_OBJECT_EXCLUDED_STATUS:
            # ⛔ A node matched for the REF may already carry exactly this
            # successor even when the TARGET's representative does not (review
            # round 19): `_entity_rows` hands back the entity's SURVIVOR, so a
            # merge-then-supersede graph reports the RETIRED survivor's stored
            # value while the live carrier that was folded stores this record's.
            # Comparing only the representative turned a second identical call
            # into a reported divergence plus a `skipped` entry — where `main`
            # (whose raw arm hit the carrier) was silent, and where hosted counts
            # a warn as a real keep-first conflict.
            # ⛔ The rescue reads the TARGET'S OWN GROUP, never the whole name arm
            # (review round 19, two passes). `_name_rows` is every holder the
            # WIDENED key space matched — multi-entity by construction — so asking
            # it whether the fold happened answered for other nodes: measured, an
            # unrelated terminal entity with a dangling survivor (whose rows
            # `_ref_candidates` drops, leaving the target the only candidate) made
            # a genuine divergence vanish — `applied=0, skips=[], warns=[]` where
            # `main` warned and where the same graph minus that node reported
            # `terminal object target`. Scoping to `_target_key` keeps the intended
            # shape (a merge-then-supersede target whose CARRIERS store this
            # record's successor) and restores the refusal + warn otherwise.
            _stored_here = (o_sb or "")
            _carrier_rows = [m for _rep, _key, _members in _name_entities
                             if _key == _target_key for m in _members]
            # ⛔ `candidate_names` here too (review round 20): the fold stores
            # `_one_successor_spelling`, i.e. a CARRIER spelling that may fold
            # differently from the record's, so a rescue without it reports the
            # very divergence this arm exists to prevent - measured on a
            # merge-then-supersede shape: second apply `skips=[{'reason':
            # 'terminal object target'}]` + a divergence warn, silent once the
            # candidate set is passed.
            if (not _same_successor(_stored_here, supersedes_by)
                    and any(_same_successor(str(r[4] or ""), supersedes_by,
                                            candidate_names=_sb_carrier_spellings)
                            for r in _carrier_rows if len(r) > 4)):
                continue
            # #5370/#12120: the fold stores the successor NODE's spelling; rows
            # folded BEFORE #5370 carry the old 200-char prefix (#2164's fold
            # cap) and rows folded after it may store a spelling that folds
            # differently from this record's. All three forms are one successor,
            # so `_same_successor` accepts them — a same-successor re-ingest
            # stays a silent dedup on new AND legacy rows.
            stored = o_sb or ""
            _candidate_spellings = _sb_carrier_spellings
            same_successor = _same_successor(
                stored, supersedes_by,
                candidate_names=_candidate_spellings)
            if same_successor:
                if stored != supersedes_by and stored not in \
                        _candidate_spellings and not (
                            _fold_key(stored) and
                            _fold_key(stored) == _fold_key(supersedes_by)):
                    # Matched via the 200-char-prefix tolerance: the
                    # stored value is a 200-char name, so a DIVERGENT
                    # successor sharing those 200 chars is indistinguishable
                    # from an idempotent re-ingest. Keep-first outcome is
                    # identical (the fold never blind-overwrites), but be
                    # loud that identity beyond the prefix is unverified
                    # rather than silently absorbing a possible divergence.
                    #
                    # NB the message below deliberately does NOT call the
                    # stored value a "legacy fold": the same arithmetic is
                    # reached by a POST-#5370 row folded onto a successor
                    # whose name is EXACTLY 200 chars (a genuine full name),
                    # and the row alone cannot say which it is.
                    #
                    # The other three arms are deliberately SILENT: exact
                    # equality (the ordinary re-ingest), a FOLD-EQUAL
                    # spelling (`_same_successor` — a fold-variant re-ingest
                    # of an unchanged conversation), and a stored value that
                    # IS one of the candidates this record resolved (the
                    # merged-away-carrier hop, which may store a spelling
                    # that folds differently). Only the 200-char-prefix
                    # tolerance stays loud, because a stored 200-char value
                    # that was really a legacy prefix is indistinguishable
                    # from a genuinely 200-char successor name. That
                    # ambiguity is inherent to the width of the old cap, not
                    # introduced here.
                    warn(f"supersession ref {ref!r} re-folded to a "
                         f"successor sharing a 200-char prefix with the "
                         f"stored fold — treated as idempotent "
                         f"(keep-first); identity beyond that prefix "
                         f"is not verified")
                # same successor already folded — idempotent dedup no-op
                continue
            warn(f"supersession ref {ref!r} already terminal "
                 f"(status={o_status!r}, supersededBy={o_sb!r}) — "
                 f"conflict with {supersedes_by!r} skipped "
                 f"(keep-first, the fold never blind-overwrites)")
            # #5365 (review round 5): the DIVERGENT arm is a refusal and must
            # reach the caller's `skipped` — its Subject twin already does
            # (`"terminal subject target"`). Only the same-successor arm above
            # stays silent: an unchanged conversation re-ingested is an
            # idempotent dedup, not a refusal.
            _skip(ref, supersedes_by, "terminal object target")
            continue
        # round-4 review: the fold-through decision (target is LIVE) needs a
        # successor VISIBLE to recall_state's default Object view. That view
        # (sdk.py recall_state, #1350 filter) requires BOTH:
        #   (a) an id — SDK object reads (recall_state, fts_query, kind
        #       scan, get_entity) key retrieval on o.id and drop id-less
        #       rows before presenting results; a raw graph name probe
        #       returns an id-less node only as an id=None row (which the
        #       gate filters), never as a usable successor; and
        #   (b) status not in the canonical OBJECT vocabulary
        #       (``OBJECT_TERMINAL_STATUSES`` — superseded, deprecated,
        #       archived, retracted): after #3301 BOTH the four search legs
        #       and the recall view exclude it; "outdated" IS visible — it is
        #       not in the object vocabulary, only in the POINT-terminal
        #       set).
        # Folding a live target onto a display name whose remaining carriers
        # are all id-less or recall-excluded leaves NO visible successor =
        # the exact dangling-successor harm this lane exists to prevent.
        # Only a visible distinct candidate authorizes the fold; otherwise
        # the record's successor is effectively dangling → warn + skip.
        # (Runs AFTER the terminal check above — an idempotent re-ingest of
        # an already-folded target dedups silently even if its successor has
        # since gone terminal: the fold already happened, no new fold is
        # being made. Also: id-less legacy targets fold by name via the
        # journaled synthesized id + name fallback — their SUCCESSORS
        # carrying canonical ids are unaffected by the id-present rule.)
        # #12120 review round 8: the two halves of this question live at
        # different levels, and asking both of the SURVIVOR row refused a fold
        # that used to apply. "Is the candidate a DIFFERENT entity than the
        # target" is entity-level (a merged carrier is not a second candidate);
        # "is anything under that name VISIBLE" is node-level — recall_state and
        # the render probe show a LIVE carrier even after its entity's survivor
        # has been retired. Pre-widening the raw arm matched that live carrier
        # directly, so a retired survivor beside a live carrier applied; the
        # collapse to one representative per entity handed this gate the retired
        # survivor's own status and refused ("no visible successor").
        # The collected (id, name) pairs stay the CARRIERS' own spellings — the
        # fold records one of them (`_one_successor_spelling`), and the survivor's
        # row is the MERGE's spelling, not necessarily a live successor's.
        # ⛔ REFUSE an unresolvable target key HERE, before the comparison below
        # (review rounds 15-16). With a ``None`` key every candidate passes
        # `key != _target_key`, so the merged-carrier exclusion stops excluding —
        # the target's own entity group is offered as a successor candidate — and
        # the fold stamps EVERY node claiming that id, including one that is not
        # the record's target. The placement is deliberate: after the terminal
        # keep-first arm, which never writes (it dedups or refuses), so nothing
        # corrupt can be folded before the refusal and an idempotent re-ingest on
        # a corrupt graph stays the silent dedup it is (the Subject twin's rule).
        if _target_refusal:
            record_non_folded("Object", ref, _target_claimants,
                              shape="duplicate-id")
            warn(f"supersession ref {ref!r} resolves to an id "
                 f"{real_obj_id!r} claimed by more than one Object — skipped "
                 f"(never-guess)")
            _skip(ref, supersedes_by, _target_refusal)
            continue
        _visible_successors = [
            (mid, mname)
            for _rep, key, members in sb_entities
            if key != _target_key
            for mid, mname, mst in members
            if mid is not None and str(mid) != str(real_obj_id)
            and (mst or "") not in _RECALL_OBJECT_EXCLUDED_STATUS]
        has_visible_distinct = bool(_visible_successors)
        if not has_visible_distinct:
            warn(f"entity supersession {ref!r} skipped — successor "
                 f"{supersedes_by!r} resolves only to id-less, "
                 f"target-identical, or recall-excluded Objects (no "
                 f"visible successor under that name)")
            _skip(ref, supersedes_by, "no visible successor")
            continue
        # #16672 (Wave 2C.2): evaluate 3-band probabilistic supersession before
        # folding a guarded/established Object to terminal status.
        _succ_obj_id = str(_visible_successors[0][0])
        # §4.7 contiguous window (#3644): the predecessor's validTo is the
        # successor's start (stored validFrom -> createdAt -> now), guarded
        # against an inversion before any metadata write on this best-effort lane.
        from tortoise.projection import _now_iso
        from tortoise.sdk import _family_supersession_window
        _win_to, _win_prec = None, None
        try:
            _win_to, _win_prec = _family_supersession_window(
                proj, label="Object", old_id=str(obj_id),
                new_id=_succ_obj_id, now=_now_iso(),
                door="apply_supersessions")
        except ValueError as exc:
            warn(f"entity supersession {ref!r} -> {supersedes_by!r} refused: {exc}")
            _skip(ref, supersedes_by, "inverted window")
            continue
        from tortoise.probabilistic_supersession import (
            evaluate_and_record_supersession,
            stamp_settled_supersession,
        )
        _should_settle_obj, _prob_obj_meta = evaluate_and_record_supersession(
            sdk, str(obj_id), _succ_obj_id, label="Object",
        )
        if not _should_settle_obj:
            applied += 1
            continue
        try:
            # id-style emission: id + ALL extra kwargs ride the JSONL line
            # (event.update(extra), sdk._emit_event #548) AND ObjectSuperseded
            # ∈ _GRAPH_EVENT_TYPES (#432) synthesizes the GraphEvent payload
            # from the same kwargs — provenance reaches BOTH stores. The
            # emitted id is the synthesized canonical id for legacy nodes.
            #
            # #12120: `supersedes_by` here is the SUCCESSOR's own spelling (see
            # `_one_successor_spelling`), not the record's, so the stored value
            # is one the RAW name-keyed readers resolve — audit's 4b/4c carrier
            # probes, `assembly._probe_visible_successors` and the renderer.
            # Live, journal and replay take it from THIS one value, so R8 parity
            # is structural.
            _stored_successor = _one_successor_spelling(
                [sname for _sid, sname in _visible_successors], supersedes_by)
            _emit_kwargs = dict(
                id=obj_id, name=obj_name, supersedes_by=_stored_successor,
                session_id=session_id, evidence=evidence,
                valid_to=_win_to, valid_to_precision=_win_prec)
            sdk._emit_event("ObjectSuperseded", **_emit_kwargs)
            # #3590: the fold is ID-KEYED, and the name-keyed fallback is
            # retired (a fold that reaches a node by NAME can fold a same-name
            # carrier — the #3573/#2164 burial class). `legacy_no_id` can no
            # longer be set (the id-less target is refused above), so the id is
            # always present here.
            fold_ev = {"name": obj_name, "supersedes_by": _stored_successor,
                       "id": obj_id, "valid_to": _win_to,
                       "valid_to_precision": _win_prec}
            folded, fold_matched = proj._fold_object_superseded(
                fold_ev, cas=True)  # #2242: the LIVE path opts into the CAS
            if folded == 0:
                # #2242 classified outcome: (0,0) = no node matched (the
                # fold-miss below — event stays journaled, rebuild retains
                # the truth); (0,N) = the node exists but is ALREADY
                # terminal — a concurrent commit folded it between this
                # record's gate probe and the fold (the keep-first loser).
                # The emitted event stays journaled; the fold is NOT applied
                # and NOT counted. Sequential paths can never reach here
                # (the terminal/visible gates precede the fold in the same
                # sync block) — this warn is exactly the cross-commit
                # concurrency signal (#2242 indicator 1). The CAS relies on
                # server-mode single-statement serialization (metering.py
                # doctrine); embedded self-host threads within one process
                # can still race — out of scope, see the plan.
                if fold_matched == 0:
                    warn(f"ObjectSuperseded emitted for {obj_name!r} but the "
                         f"fold matched no Object — event stays journaled "
                         f"(rebuild retains the truth)")
                    # #5365 (review round 13): this record was NOT applied and
                    # `apply_supersessions` promises one `skipped` entry for every
                    # such record — the sibling branches in this same loop report
                    # (`ambiguous object id/name`, `id-less object target`,
                    # `terminal object target`), so ending the enumeration one
                    # branch short left the one outcome a caller can never
                    # re-derive (the fold's own result) invisible.
                    _skip(ref, supersedes_by, "fold matched no object")
                else:
                    warn(f"ObjectSuperseded emitted for {obj_name!r} but the "
                         f"fold lost a concurrent race — the Object is "
                         f"already superseded (keep-first); event stays "
                         f"journaled (rebuild retains the truth)")
                    _skip(ref, supersedes_by,
                          "fold lost a concurrent race")
            else:
                stamp_settled_supersession(
                    proj, str(obj_id), _succ_obj_id, _prob_obj_meta,
                    sdk=sdk, label="Object")
                applied += 1
        except Exception as exc:
            warn(f"ObjectSuperseded emit/fold failed for {obj_name!r}: {exc}")
            _skip(obj_name, supersedes_by, f"emit/fold failed: {exc}")
    if skipped:
        _raw_warn(
            f"supersession batch of {len(records)} record(s): "
            f"{applied} applied, {len(skipped)} SKIPPED (fail-open — the "
            f"caller's `skipped` list carries each one). First: "
            f"{skipped[0]['ref']!r} → {skipped[0]['successor']!r} "
            f"({skipped[0]['reason']})"
        )
    if warn.suppressed:
        _raw_warn(
            f"supersession batch of {len(records)} record(s): "
            f"{warn.total} per-record warning(s) raised — the first "
            f"{_MAX_SUPERSESSION_WARNS} were reported individually, "
            f"{warn.suppressed} withheld (not individually logged). "
            f"Every record was still applied or skipped by the same "
            f"fail-open gates."
        )
    return applied


def apply_supersessions(proj, sdk, records, *, session_id, warn=None,
                        skipped=None):
    """Apply supersession records under one door-wide cache-fold denial scope."""
    from .allowance_gate import cache_fold_denial_scope

    with cache_fold_denial_scope():
        return _apply_supersessions_impl(
            proj, sdk, records, session_id=session_id,
            warn=warn, skipped=skipped)


apply_supersessions.__doc__ = _apply_supersessions_impl.__doc__
