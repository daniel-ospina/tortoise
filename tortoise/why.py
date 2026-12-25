"""W4 why-layer enrichment — the shared why-block assembly (epic #2080, DM-1).

ONE read-only, bounded, zero-LLM assembly feeds every enriched surface
(search / analyze / ask / MCP ``recall_state``) AND the ``/v1/context``
delivery contract (D1/D2 shared implementation). The canonical why-block
(plan §3.1.4) is::

    {point_id, support_chain, ep, conflicts, supersession, assessment,
     tradeoffs, dig_deeper}

``assessment`` is #11928's dimension: the DERIVED judgement(s) that decide the
belief, each with the reading, the target and the comparison that produced it —
the answer to "why is this goal green?". Every read here is swept over the four
epistemic labels (``live.EPISTEMIC_LABELS``), so a goal written as an ``:Object``
and a reading written as an ``:Event`` are explainable, not only the ``:Point``
lane (the block note above the queries states what is still not widened, and why).

The enriched-item projection (plan §3.1.1 / §6.1) nests ``support_chain``
under a top-level ``why`` key and promotes ``conflicts``/``supersession``/
``assessment``/``tradeoffs``/``dig_deeper`` to top-level additive item keys
(dropping the redundant ``ep`` copy — the item's flat ``ep`` stays canonical).

Contract invariants (plan §3.1.1/§3.1.3/§3.1.4/§6.1 + #2101):

- **Additive-only, backward compatible (#1353 D8):** every emitted key is NEW;
  nothing existing is renamed/removed; flag-off emission is byte-identical
  to today.
- **Budgets:** ≤ 3 support_chain entries, ≤ 2 NAND conflicts, 1 supersession
  line, ≤ 3 dig_deeper pointers, ≤ 3 assessments (#11928).
- **Deterministic dig-deeper labels:** ``{label, kind, target}`` derived from
  kind + target verb phrases (UXD 4), never LLM prose. Kinds:
  ``supports | nand | superseded | tradeoff`` (ONTOLOGY §5 vocabulary).
  ``superseded``-kind pointers appear ONLY when supersession data exists;
  at decision points the ``tradeoff`` pointer takes precedence within the
  ≤ 3 cap.
- **Flag-first (UXD 3):** ``warnings`` (derived from ``ep.contested`` /
  ``variance``) is a TOP-OF-ITEM array; ``conflicts`` is emitted before
  ``tradeoffs``/``dig_deeper``.
- **Empty/null/absent (§3.1.3):** ``null`` = unset scalar (e.g.
  ``successor_label: null``); ``[]`` = empty collection; absent key =
  dimension not computed (e.g. ``conflicts`` on an uncontested point,
  ``tradeoffs`` on a non-decision point) — or because that dimension's read
  failed for this label (see ``assemble_why_blocks``' graded fail-open: a
  dimension error is absorbed per label, so the block survives without that key
  and, today, without any signal saying so); and ⛔ ``''`` = **this layer exposes
  no ``status`` family at all** — the value ``live.status_as_reported`` renders for
  a NAMED non-status-carrying layer, emitted as ``supersession.line`` /
  ``supersession.status`` on a ``:Source`` (``:Event`` joined the status-carrying
  layers at #15147). It is NOT a missing value and NOT the same as ``live``: the layers
  that carry a ``status`` read ``live`` when it is absent. Clean empty is NEVER a
  degradation — this module raises nothing into the recall turn.
- **Bounded reads (S8):** the assembly issues a number of batch Cypher
  queries that is FIXED for a given BATCH COMPOSITION and never grows with batch
  SIZE or with result rows. The unit is the PRESENT EPISTEMIC LABEL, not the
  whole batch (#11928): the existence anchor probes labels in
  ``live.EPISTEMIC_LABELS`` order until every id resolves, then each dependent
  read (supports×2, conflicts, tradeoffs, assessments) runs once per RESOLVED
  label over THAT label's ids. So the bound is
  ``≤ 4 anchor probes + 5 × resolved-labels + 1 (supersession)``: a Point-only
  batch of EXISTING ids — the overwhelming majority of enriched recalls — costs
  exactly 7 (1 + 5 + 1), and a batch with four distinct labels costs at most
  4 + 5×4 + 1 = 25.
  ⛔ #11928 review round 7: an id that exists under NO epistemic label costs a
  probe under EVERY label (it never leaves ``unresolved``), so the 7 is a
  property of a batch whose ids ALL resolve — and ``point_ids_in_raw`` does
  produce non-epistemic candidates (it matches any ULID-shaped cell). Measured:
  ``[existing Point, one unresolvable id]`` = 10 queries, ``[unresolvable id]``
  alone = 5 and no blocks. The bound above holds in every case; only the
  per-batch number is a claim about resolved ids. The counts are
  pinned by ``tests/test_w4_why_enrichment.py::test_assembly_bounded_batch_reads``
  (Point-only == 7, size-independent) and
  ``tests/test_11928_why_explain_labels.py::test_the_batch_read_count_is_fixed_for_a_goal_batch``
  (an ``:Object`` batch is bounded by the label count, not the batch size).
  ⚠️ The ep read is DEDICATED (not riding the conflict query) so the canonical
  ``ep`` block is real for every node, including nodes with zero active
  NANDers.

The W4 flag (``TORTOISE_W4_ENRICHMENT``) is honored on every enriched
surface — a surface that emits the keys with the flag OFF, or drops them
with the flag ON, is flag drift (E2E-1).

Note: Tortoise's epistemic layer and Expectation Propagation (EP) mechanism
are patent pending (patent application filed).
"""
from __future__ import annotations

import logging
import os
import re
from concurrent.futures import ThreadPoolExecutor

from .env_truthy import is_truthy  # #4097: the declared truthy contract
from .ep_visibility import (
    INTERNAL_EP_PRESSURE_PROPS,
    INTERNAL_EP_VISIBILITY_PROPS,
    claims_with_hidden_incident_edges,
    is_id_visible,
    resolve_visible_ids,
)
from .goal_judgement import ENTITY_ANCHOR_ARMS
from .live import (
    EPISTEMIC_LABELS,  # #11928: the ONE label-set declaration (four labels)
    _live_only,  # #9962: the dampener's own predicate
    epistemic_disjunction,  # #11928: the traversal-position widening
    epistemic_identity,  # #11928: coalesce(id, eventId) — NOT a bare id
    is_terminal_status,  # #2490: terminal rows override has_ep
    kind_expression,  # #11928: the KIND, whatever property its label stores it under
    status_as_reported,  # #11928 r6: the ONE status-rendering rule (per label)
)
from .search_engine import (  # type: ignore[import-not-found]
    CONTESTED_CONFLICT_THRESHOLD,
    CONTESTED_VARIANCE_THRESHOLD,
    # #11702: the ONE presence vocabulary. The canonical ``ep`` block is the
    # block `/v1/context`, the volunteer reflex and the pushed webhook all
    # serve, so it must report the same state as `annotate_ep_batch` and the
    # rankers — otherwise the fabricated 0.5 survives on the largest
    # agent-facing read surface while search reports null for the same claim.
    EP_STATE_ABSENT,
    EP_STATE_BASELINE,
    EP_STATE_MEASURED,
    _beta_mean,  # #11702: the ONE Beta mean (replaces this module's local copy)
    _beta_variance,  # #11702: the ONE Beta width (replaces this module's local copy)
    _exclude_status_clause,
    belief_mirror,
    belief_value,  # #11702: the ONE Python belief VALUE reader
    ep_has_belief_cypher,
    ep_measured_cypher,  # #3276: has_ep == a non-baseline α persisted, less the #2490 gate
    ep_pair_stored,  # #11702: a variance needs BOTH α/β operands stored
    ep_state,
    ep_state_resolve,
    fetch_point_epistemic_state,
    numeric_operand,  # #11702: the ONE total numeric coercion (bool != number)
)
from .security import (  # #11928 r8: the ONE entity_type -> label map
    ENTITY_TYPE_LABELS,
)

logger = logging.getLogger(__name__)

# ── W4 flag ────────────────────────────────────────────────────────────────
# Default OFF (production exposure gated by the epic's user-exposure gate —
# both conditions must hold before the flip). Tests / dev / the A11 pilot set
# it explicitly, mirroring the flag-gated rollout precedent.
W4_FLAG_ENV = "TORTOISE_W4_ENRICHMENT"

# ── Budgets (plan §3.1.1 — pinned by the S6 contract test) ────────────────
W4_MAX_SUPPORT = 3
W4_MAX_CONFLICTS = 2
W4_MAX_TRADEOFFS = 5
W4_MAX_DIG_DEEPER = 3
#: #11928 — ≤ how many DERIVED assessments one point's block carries. A goal may
#: legitimately hold one live judgement PER TARGET (#7860's D4: one indicator,
#: several targets — "two marks on the same ruler"), so the dimension is a
#: bounded LIST, not a single object, and it needs its own budget rather than
#: riding the ≤2 conflict cap.
W4_MAX_ASSESSMENTS = 3

# ── Dig-deeper deterministic label registry (UXD 4 + ONTOLOGY §5) ─────────
# kind → label verb phrase. NEVER LLM prose — the label is derived from the
# kind + target only.
DIG_DEEPER_LABELS: dict[str, str] = {
    "supports": "read supports",
    "nand": "read the counterargument (NAND)",
    "tradeoff": "weigh the alternatives",
    "superseded": "see what changed",
}
DIG_DEEPER_KINDS: tuple[str, ...] = tuple(DIG_DEEPER_LABELS)

# Snippet cap for content_snippet/successor_label fields (privacy-safe
# synopses — world-visibility only, ≤ 160 chars per ux-research).
SNIPPET_MAX = 160

def w4_enrichment_enabled() -> bool:
    """Resolve the W4 enrichment flag (honored on ALL enriched surfaces).

    Default OFF — production exposure is gated by the epic's user-exposure
    gate. Truthy values: the declared contract (1/true/yes/on) — #4097.
    """
    return is_truthy(os.environ.get(W4_FLAG_ENV))


# ── The shared assembly ────────────────────────────────────────────────────
# Terminal-exclusion uses search_engine._exclude_status_clause (the canonical
# filter — ALSO excludes legacy ``outdated=true`` points with no status, so the
# why-block's active-structure reads stay consistent with the search/recall
# surfaces that feed the items).


# ⛔ #11702 cycle 12: this module used to carry its OWN `_beta_variance` and
# `_mean` ("kept local to avoid a second import surface"). That second spelling
# of the arithmetic is the defect class this issue removes, and by cycle 11 it
# had drifted: the local `_beta_variance` had no finiteness or sign guard, so
# the CANONICAL why block (`/v1/context`, the volunteer reflex, webhooks) was
# the one surface still emitting a negative `variance` (-0.25), a `NaN` onto the
# JSON wire (Starlette renders with `allow_nan=False`, so that is a 500), a 0.0
# confidence at max-disbelief for an overflowing pair, and a ZeroDivisionError
# for a subnormal one — which discarded the WHOLE batch's enrichment, not just
# the offending point (#8504's failure shape). The one definition lives in
# `search_engine`; both names are imported at the top of this module.


def _snippet(text: str) -> str:
    text = (text or "").strip()
    return text[:SNIPPET_MAX]


def _entity_label(item: dict) -> str | None:
    """The graph label an ITEM names its own layer by, or None when it does not.

    ⛔ THE MAPPING IS NOT DECLARED HERE (#11928 review round 8): it is
    ``security.ENTITY_TYPE_LABELS``, the canonical ``entity_type`` → label map
    (``document`` → ``Source``, ``operator`` → ``Point``). A local copy drifted
    on the first day (it named a ``:Document`` label no writer produces), so the
    canonical one is imported instead.

    Two spellings reach it, because two answers carry the layer:
      * ``entity_type`` — the RECALL paths: ``recall_state``'s item pool and its
        filter both key on it (``sdk.py``: the connection-target rows stamp the
        neighbour's label lower-cased; ``recall_gaps``' pool stamps
        ``"entity_type": "point"``);
      * ``kind`` — the ask-lane / ``assemble_context`` SLICE rows from
        ``assembly.synthesize_hits`` (``spine_rows`` / ``day_rows`` /
        ``window_rows``, ``kind`` = ``"point"``/``"event"``), which carry NO
        ``entity_type``. ⛔ Without this fallback the unnamed arm below took them,
        and an ``:Event`` row got the Point-lane word ``live`` on the ask lane —
        the #6976 conflation reaching the one path the search gates do not cover.

    ⛔ THREE surfaces supply NEITHER, and a widening must not assume otherwise:
      * the SEARCH lane (``SearchResult.to_dict`` emits ``point_kind`` — the
        CLAIM's kind, not the layer — and no layer key at all), whose enrichment
        is gated on the ``entity_type`` FUNCTION ARGUMENT (``entity_type ==
        "point"``), so the unnamed arm is that lane's whole population;
      * ``recall_subgraph`` (its nodes carry ``type`` — the lower-cased graph
        label — and a DISPLAY ``kind``), which nothing enriches today;
      * the SECTION rows ``synthesize_hits`` also emits (``"interval"``,
        ``"ordering"``, ``"duration-state"``, ``"class-window"``, ``"date"`` …),
        which carry other kinds and no ``id``, so ``enrich_items`` never projects
        them.
    A widening that brings any of them here must SUPPLY the layer: this lookup
    cannot infer it, and a spelled ``kind`` is not by itself a layer name
    (``ranking._enrich`` spends it on a DISPLAY kind, ``coalesce(pointKind,
    objectKind, …)``).

    An UNNAMED label is treated as STATUS-CARRYING, which is
    ``live.status_as_reported``' own rule — right for Point/Subject/Object (and for
    an operator, which IS a ``:Point``), and reachable here for an item that names
    neither spelling OF ITS LAYER (a display ``kind`` such as ``"statement"`` or a
    ``point_kind`` is not one)."""
    for _key in ("entity_type", "kind"):
        _value = item.get(_key)
        if isinstance(_value, str):
            _label = ENTITY_TYPE_LABELS.get(_value.strip().lower())
            if _label is not None:
                return _label
    return None


def _mitigation_text(text: str | None) -> str | None:
    """Mitigation display text — strips the stored ``[MITIGATION] `` prefix
    (mitigate_operator writes content='[MITIGATION] <reason>')."""
    if not text:
        return None
    text = text.strip()
    if text.startswith("[MITIGATION]"):
        text = text[len("[MITIGATION]"):].lstrip()
    return _snippet(text) or None


def _severity(mean: float) -> str:
    """Deterministic NAND severity from the counter-claim's persisted EP
    mean: a confident counterargument is a high-severity dispute."""
    return "high" if mean >= 0.6 else "medium"


def _assemble_supports(rows: list, by_id: dict[str, dict], *,
                       operator_leg: bool = False,
                       seen: dict[str, dict[str, dict]] | None = None,
                       rank: dict[tuple[str, str], tuple[str, str]]
                       | None = None,
                       visible_ids: frozenset[str] | None = None,
                       hidden_ids: set[str] | None = None) -> None:
    """Fold support-chain rows into the blocks. Collect ALL candidates per
    point (dedup by the INTERNAL node id — see the ⛔ below; the emitted
    ``point_id`` is a display identity and is NOT unique), then sort by
    ``(weight is None, -weight, point_id, internal_id)`` and truncate to the ≤3
    cap — the selected subset is the strongest ≤3 and the ordering is TOTAL, so
    it does not depend on Cypher row order.

    ``seen`` is the fusion map, OWNED BY THE CALLER and SHARED BY BOTH LEGS
    (``pid -> {internal node id: entry}``): a point with BOTH operator-mediated
    supports AND direct statement→statement IMPL edges must surface the union of
    both legs (mixed-edge points were silently dropping the operator-mediated leg
    before #4081), and the union has to dedupe on a key that is actually unique.

    ⛔ THE DEDUPE KEY IS THE INTERNAL NODE ID, never the emitted ``point_id``
    (#11928 review F1). ``point_id`` reads via ``epistemic_identity``
    (``id``, with ``eventId`` fallback for pre-#15734 legacy Events); ``id(sup)``
    stays the safest dedupe key across un-healed legacy or duplicate-id graphs
    so two distinct nodes sharing an emitted id still do not collapse into one
    chain entry. ``id(sup)`` is unique per node, so it is the key; the entry still
    carries the display id for the consumer.

    ``operator_leg=True`` reads the FOUR extra columns of
    ``_SUPPORT_OP_CYPHER`` (the mediating operator's id / type / label and its
    mitigation) — #3990: objective 4 requires the operator, not just the
    supporting claim, so the block must name it. The DIRECT leg carries no
    operator and passes ``operator_leg=False``; its entries still get all four
    keys set to ``None`` so every support entry has ONE shape (a present null
    is a measured "no operator", never an unread dimension — §3.1.3)."""
    pending: dict[str, dict[str, dict]] = seen if seen is not None else {}
    # The deterministic tie-break rank per (target, supporter) is kept OUT of
    # the emitted entry so the block's key set stays exactly the contract's, and
    # it is SHARED WITH ``seen`` — they are one state: a supporter seen by the
    # first leg and again by the second must be compared against the rank that
    # already won. A per-call rank raised KeyError on exactly that row (measured).
    ranks: dict[tuple[str, str], tuple[str, str]] = rank if rank is not None else {}
    for row in rows:
        if operator_leg:
            (pid, sup_id, content, sup_conf, pa, pb, ea, eb,
             op_id, op_type, op_label, mitigation, mit_id, sup_key) = row
        else:
            pid, sup_id, content, sup_conf, pa, pb, ea, eb, sup_key = row
            op_id = op_type = op_label = mitigation = mit_id = None
        if not pid or not sup_id or sup_key is None:
            continue
        if visible_ids is not None:
            if not is_id_visible(sup_id, visible_ids):
                if hidden_ids is not None:
                    hidden_ids.add(pid)
                continue
            if operator_leg and mit_id is not None and not is_id_visible(mit_id, visible_ids):
                if hidden_ids is not None:
                    hidden_ids.add(pid)
                mitigation = None
                mit_id = None
        # #11702: `weight` is the supporter's PERSISTED belief, or None when it
        # has none -- never the 0.5 the `coalesce(…, 1.0)` default produced.
        weight = belief_value(confidence=sup_conf, posterior_alpha=pa,
                              posterior_beta=pb, ep_alpha=ea, ep_beta=eb,
                              round_to=4)
        emit_op_id = op_id or None
        emit_op_label = op_label or None
        if (
            visible_ids is not None
            and operator_leg
            and emit_op_id is not None
            and not is_id_visible(emit_op_id, visible_ids)
        ):
            emit_op_id = None
            emit_op_label = None
        entry = {
            "point_id": sup_id,
            "content_snippet": _snippet(content),
            "edge": "IMPL",
            "weight": weight,
            # #3990 — the WHY layer's operator leg. ``operator_label`` is
            # the Layer-3 predicate (ONTOLOGY §8); ``operator_type`` is the
            # epistemic mechanism. It is ``IMPL`` on every entry today
            # because this leg traverses ``-[:IMPL]->`` only — a NAND
            # operator over the same pair is a CONFLICT and surfaces in
            # ``conflicts``, never here. ``mitigation`` is on THAT operator
            # (#4937: a mitigation is a separate Point attacking the
            # operator bridge), which is why the operator id had to exist
            # first — the mitigation is unreachable without it.
            "operator_id": emit_op_id,
            "operator_type": op_type or None,
            "operator_label": emit_op_label,
            "mitigation": _mitigation_text(mitigation),
        }
        # Deterministic tie-break rank for this (target, supporter): the pair
        # (operator_id, mitigation_id). The "no operator" sentinel orders a
        # DIRECT row after every operator row, and because the rank map is SHARED
        # by both legs (#11928) that precedence holds ACROSS legs and independent
        # of which leg ran first: an operator-mediated entry ranks below a direct
        # one whatever the call order.
        key = (emit_op_id or "\uffff", mit_id or "\uffff")
        existing = pending.get(pid, {}).get(sup_key)
        if existing is None:
            pending.setdefault(pid, {})[sup_key] = entry
            ranks[(pid, sup_key)] = key
            continue
        # ONE entry per supporter (the ≤3 cap and both legs dedup by the
        # INTERNAL node id), so a supporter mediated by MORE THAN ONE operator cannot
        # be represented faithfully — and an operator mitigated MORE THAN ONCE
        # has the same shape. Pick the LOWEST (operator, mitigation) pair
        # rather than whichever row the storage layer returned first: row order
        # is not guaranteed, and an arbitrary pick made the surfaced operator —
        # and with it the surfaced mitigation TEXT — insertion-order dependent
        # (the same pair reported a different reason depending on which edge
        # was written first). #9962: the mitigation leg is read live-only, so
        # "more than once" here is several CURRENT mitigations; a withdrawn one
        # is not a candidate and can no longer win the tie-break.
        # ⛔ ``seen`` and ``rank`` are ONE state and must be passed together: a
        # missing rank would compare against a fallback, and the only fallback
        # that does not REINTRODUCE row-order dependence is none — a sentinel
        # makes every later row win (#11928 review 2, measured). So the lookup is
        # unguarded; a caller that shares one without the other raises, which the
        # dimension's own fail-open absorbs (logged) instead of silently picking
        # the wrong operator and mitigation TEXT.
        if key < ranks[(pid, sup_key)]:
            pending[pid][sup_key] = entry
            ranks[(pid, sup_key)] = key
    # Re-derive the chain from EVERYTHING seen so far, for every point in the
    # shared map — so the second leg's call re-sorts and re-caps across BOTH
    # legs (deterministic strongest ≤3) without a separate merge branch, and a
    # supporter reachable through both legs appears once (same key either way).
    for pid, chain_map in pending.items():
        # #11702: absent-supporter TIER -- `weight` is None for a supporter
        # with no persisted belief, and it sorts after EVERY weighted one so
        # the ≤3 cap cannot be filled by fabricated 0.5s (measured: two absent
        # supporters crowded a real 0.4 reading out of the chain).
        # ⛔ THE LAST TIE-BREAK IS THE FUSION KEY (the internal node id), not the
        # display id: two distinct nodes can emit the same ``point_id`` (#11928
        # review 2, measured — the chain then depended on Cypher row order). The
        # key is unique, so the order is total and row-order independent.
        chain = sorted(
            chain_map.items(),
            key=lambda kv: (kv[1]["weight"] is None,
                            -(kv[1]["weight"] or 0.0),
                            kv[1]["point_id"], kv[0]))
        by_id[pid]["support_chain"] = [e for _, e in chain][:W4_MAX_SUPPORT]


def _assemble_conflicts(rows: list, by_id: dict[str, dict], *,
                        visible_ids: frozenset[str] | None = None,
                        hidden_ids: set[str] | None = None) -> None:
    """Fold NAND rows into the blocks (dedup by the INTERNAL nander id, never
    the emitted display id — two distinct nodes can share one). Collect ALL
    candidates, then deterministic selection: highest severity first (high
    > medium), then point_id, then the internal id (the TOTAL tie-break) —
    truncated to the ≤2 cap. The TARGET's ep
    read lives in a dedicated batch query (_EP_CYPHER) so it survives for
    EVERY point — including points with zero active NANDers (this query
    only returns rows for points that HAVE NANDers)."""
    pending: dict[str, dict[str, dict]] = {}
    for row in rows:
        if not row or not row[0] or not row[1]:
            continue
        pid = row[0]
        nid = row[1]
        # #14857 review (round 4): the self-peer filter is NOT here. `nid` is
        # the COALESCED display identity and `pid` is the target's BARE `n.id`
        # — itself one of ``live.EPISTEMIC_ID_KEYS`` (``("id", "eventId")``),
        # so neither is a unique key and neither may carry a COMPARISON — two
        # distinct Events can coalesce to one value (#8879's ``:Event {id:'X'}``
        # beside ``:Event {eventId:'X'}``, and ``_event_guarded_merge``'s suffix
        # branch), and a value collision would silently drop a GENUINE
        # counter-claim. The guard is in ``_CONFLICTS_CYPHER`` on ``id(n)`` /
        # ``id(src)`` instead — the same form ``ranking.resolve_contested_relevance``
        # already uses. See the comment there.
        # #11928 review F1: the dedupe key is the INTERNAL node id (the last
        # column), never the display id — two distinct Events can share one.
        nkey = row[13]
        if nkey is None or nid is None:
            continue
        if visible_ids is not None and not is_id_visible(nid, visible_ids):
            if hidden_ids is not None:
                hidden_ids.add(pid)
            continue
        if nkey not in pending.setdefault(pid, {}):
            text = row[2]
            # #11702: the counter-claim's PERSISTED belief -- a direct Point's
            # own columns, else the NAND operator's. `None` when neither has
            # one, and that is a TIER of its own below every measured severity
            # (an absent belief used to weigh 0.5 and take a real tier, so the
            # ≤2 cap could be filled by a claim nothing measured).
            weight = belief_value(
                confidence=row[3], posterior_alpha=row[4],
                posterior_beta=row[5], ep_alpha=row[6], ep_beta=row[7])
            if weight is None:
                weight = belief_value(
                    confidence=row[8], posterior_alpha=row[9],
                    posterior_beta=row[10], ep_alpha=row[11], ep_beta=row[12])
            pending[pid][nkey] = {
                "point_id": nid,
                "content_snippet": _snippet(text),
                "severity": None if weight is None else _severity(weight),
            }
    for pid, nand_map in pending.items():
        # The internal node id is the total tie-break (see _assemble_supports).
        nands = sorted(
            nand_map.items(),
            key=lambda kv: (kv[1]["severity"] is None,
                            0 if kv[1]["severity"] == "high" else 1,
                            kv[1]["point_id"], kv[0]))
        by_id[pid]["nands"] = [n for _, n in nands][:W4_MAX_CONFLICTS]


def _assemble_tradeoffs(rows: list, by_id: dict[str, dict], *,
                        visible_ids: frozenset[str] | None = None) -> None:
    """Fold alternative rows into the blocks. A point is a DECISION point
    when it is a decision-kind point with outgoing IMPL alternatives, OR it
    carries ≥ 2 distinct outgoing alternatives with option-kind children
    (the file_decision / option structure). tradeoffs are emitted only for
    decision points (absent = dimension not computed)."""
    pending: dict[str, dict[str, dict]] = {}
    mit_ranks: dict[tuple[str, object], str] = {}
    kinds: dict[str, str] = {}
    for row in rows:
        if not row or not row[0]:
            continue
        pid = row[0]
        kinds.setdefault(pid, row[1] or "")
        alt_id = row[2]
        # #11928 review F1: dedupe on the INTERNAL node id (row[12]), never on
        # the display id — see _assemble_supports.
        alt_key = row[12]
        if not alt_id or alt_key is None:
            continue
        if visible_ids is not None and not is_id_visible(alt_id, visible_ids):
            continue
        # #16596 P1: mirror `_assemble_supports` — redact a restricted P14
        # `mitigated_by` modifier Point when `visible_ids` hides `m.id`
        # (appended at row[13], with fail-closed len guard for legacy 13-tuples).
        mit_raw = row[6]
        mit_id = row[13] if len(row) > 13 else None
        if (
            visible_ids is not None
            and (mit_id is not None or mit_raw is not None)
            and not is_id_visible(mit_id, visible_ids)
        ):
            mit_raw = None
            mit_id = None
        mit_text = _mitigation_text(mit_raw)
        mit_rank = mit_id if (mit_text is not None and mit_id is not None) else "\uffff"
        alts = pending.setdefault(pid, {})
        alt_op_id = row[5] or None
        if (
            visible_ids is not None
            and alt_op_id is not None
            and not is_id_visible(alt_op_id, visible_ids)
        ):
            alt_op_id = None
        if alt_key not in alts:
            alts[alt_key] = {
                "point_id": alt_id,
                "label": _snippet(row[3]),
                "kind": row[4] or "",
                # #3990: the connecting operator was already READ (row[5]) to
                # reach the mitigation and then discarded — the alternative's
                # own explanation needs it. Same additive-shape rule as the
                # support leg: present, ``None`` when the edge carries none.
                "operator_id": alt_op_id,
                # #11702: `None` for an alternative with no persisted belief
                # (never the 0.5 the `coalesce(…, 1.0)` default produced).
                "ep_weight": belief_value(
                    confidence=row[7], posterior_alpha=row[8],
                    posterior_beta=row[9], ep_alpha=row[10], ep_beta=row[11],
                    round_to=4),
                "mitigation": mit_text,
            }
            mit_ranks[(pid, alt_key)] = mit_rank
        elif mit_text is not None and mit_rank < mit_ranks[(pid, alt_key)]:
            alts[alt_key]["mitigation"] = mit_text
            mit_ranks[(pid, alt_key)] = mit_rank
    for pid, alts in pending.items():
        alt_list = list(alts.values())
        # Decision points only (≥ 2 alternatives — "weigh the alternatives"
        # is meaningless for a single option; a decision-kind point whose
        # other alternatives were retracted degrades to NO tradeoffs rather
        # than a one-row false decision).
        if len(alt_list) < 2:
            continue
        if kinds.get(pid) != "decision" and not any(
                a.get("kind") == "option" for a in alt_list):
            continue
        block = by_id[pid]
        # Contract shape: {point_id, label, ep_weight, mitigation,
        # operator_id} (#3990 — the connecting operator) — the option-kind
        # marker is internal detection only, never emitted.
        # Bounded: strongest W4_MAX_TRADEOFFS by EP weight (the other
        # dimensions are capped; a decision with N alternatives must not
        # make every enriched recall of it emit N entries).
        block["tradeoffs"] = [
            {k: v for k, v in t.items() if k != "kind"}
            for _, t in sorted(
                alts.items(),
                key=lambda kv: (kv[1]["ep_weight"] is None,
                                -(kv[1]["ep_weight"] or 0.0),
                                kv[1]["point_id"], kv[0]))
        ][:W4_MAX_TRADEOFFS]


def _assemble_supersession(
    by_id: dict[str, dict],
    state: dict[str, dict],
    *,
    visible_ids: frozenset[str] | None = None,
) -> None:
    """Project the flat supersession state (fetch_point_epistemic_state) into
    the canonical view: full enum status + superseded_by/supersedes +
    successor_label (plan §3.1.4 — flat keys stay canonical). Only points
    present in the state fetch get a view (the fetch returns rows only for
    existing Points — non-Point ids never get a fabricated view).

    When *visible_ids* is active (#16596), hidden successor / superseded
    pointers (and their ``content_snippet`` / ``successor_label``) are
    redacted.
    """
    for pid, block in by_id.items():
        st = state.get(pid)
        if st is None:
            continue
        status = st.get("status") or "live"
        sb = st.get("superseded_by")
        superseded_by = None
        successor_label = None
        if (
            sb
            and sb.get("id")
            and (visible_ids is None or is_id_visible(sb["id"], visible_ids))
        ):
            superseded_by = {
                "point_id": sb["id"],
                "content_snippet": _snippet(sb.get("content_snippet") or ""),
            }
            successor_label = superseded_by["content_snippet"] or sb["id"]
        block["supersession"] = {
            "status": status,
            "superseded_by": superseded_by,
            "supersedes": [
                {"point_id": s["id"],
                 "content_snippet": _snippet(s.get("content_snippet") or "")}
                for s in (st.get("supersedes") or [])
                if s.get("id")
                and (visible_ids is None or is_id_visible(s["id"], visible_ids))
            ],
            "successor_label": successor_label,
        }


def _assemble_ep_rows(rows: list, by_id: dict[str, dict]) -> None:
    """Fold the dedicated persisted α/β read into the canonical ``ep``
    sub-block (flag-first pairing for agents — variance/contested ride the
    block; same formula as annotate_ep_batch / TortoiseEP). Every row is an
    EXISTING epistemic node — any of the four labels, since #11928 — and the
    query is the existence anchor. A point with NO
    persisted belief in any form carries ``confidence_mean: None`` and
    ``ep_state: "absent"`` (#11702) — never the Beta(1,1) mean 0.5, which
    admitted a never-measured claim through any floor at or under 0.5 as if it
    carried neutral evidence. ``variance`` is ``0.0`` unless BOTH operands of
    the α/β pair are stored (`search_engine.ep_pair_stored`, the same rule
    `annotate_ep_batch` and all three rankers apply): the `coalesce(…, 1.0)`
    inputs otherwise answer the Beta(1,1) MAXIMUM 1/12, i.e. "there is no
    belief here, and it is maximally uncertain", and an α-only half pair
    turned `contested` on so the volunteer surfaced "read the
    counterargument" for a claim with zero counterarguments. ``has_ep``/
    ``measured`` are unchanged by #11702. "Absence of measurement is not low
    support" still holds — the belief term simply does not participate.

    #2490: the gate is a PROJECTION-side has_ep OVERRIDE, NOT a WHERE
    insertion — why() explicitly serves terminal ids in the supersession
    block, so filtering them out of _EP_CYPHER's WHERE would drop the very
    rows why must present. Terminal rows — ended on EITHER axis (#13034):
    status in the terminal vocab, the legacy outdated flag, ``isClosed``, or
    a stage in the resolved ``terminal`` slot — read has_ep=False +
    contested=False even when EP measured them pre-terminalization (their
    posterior decayed to vacuity at the write)."""
    for row in rows:
        if not row or not row[0]:
            continue
        pid = row[0]
        # #11702 cycle 16: TOTAL coercion on both operands and the MIRROR. A
        # stored non-numeric value raised here and the caller's guard dropped
        # the whole block map (`{}`), so `why` disappeared for every id in the
        # batch — measured: `W4 ep read failed: could not convert string to
        # float` and no `ep` block at all, on the surface every agent read
        # goes through.
        a, b = numeric_operand(row[1]) or 0.0, numeric_operand(row[2]) or 0.0
        has_ep = bool(row[3])
        # #2490: terminal rows never surface a decayed posterior as measured
        # EP — has_ep=False + contested=False (projection-side override).
        # #14796: BOTH axes, not just the word one. `_EP_CYPHER` now returns
        # the position columns (13/14) for exactly this call; the len guards
        # keep the pre-#14796 row shape (and the contract doubles the existing
        # suite builds) answering from the word axis alone rather than raising.
        terminal = len(row) > 5 and is_terminal_status(
            row[4], bool(row[5]),
            is_closed=row[13] if len(row) > 13 else None,
            stage_slot=row[14] if len(row) > 14 else None)
        if terminal:
            has_ep = False
        # #3276: explicit measurement state — see EpBreakdown. baseline_set
        # (index 6) marks a declared #2199 baseline; it does NOT by itself mean
        # "no EP measurement" — a claim can carry both, and then it is
        # `measured`. That is why the prior-only FLAG below is DERIVED from it
        # (AND NOT measured, NOT terminal, resolved state `baseline`). When it
        # IS prior-only, its confidence_mean is the PRIOR mean — or the
        # readable `n.confidence` MIRROR's value, which LEADS it (R1 in
        # `search_engine`) — never a measured one.
        # A TERMINAL row is neither measured nor prior-only: a terminalising
        # write leaves the #2490 decayed posterior, and a BORN-terminal row
        # never had one (it reads `absent` with no value) — the terminal gate
        # also clears `baseline`.
        baseline_set = bool(row[6]) if len(row) > 6 else False
        measured = bool(has_ep)
        variance = _beta_variance(a, b)
        # #11702: the state, resolved through the SAME vocabulary every other
        # surface uses (presence from the raw columns, then the #2490 fold).
        # Index map for `_EP_CYPHER`: 0 id, 1 alpha, 2 beta, 3 measured,
        # 4 status, 5 outdated, 6 baseline_set, 7 has_belief, 8 posterior_alpha,
        # 9 ep_alpha, 10 confidence, 11 posterior_beta, 12 ep_beta,
        # 13 isClosed, 14 pipelineSlot (#14796 — the position axis). The len
        # guard covers the pre-#11702 7-col contract doubles, which carry a
        # belief by construction.
        if len(row) > 12:
            state = ep_state(posterior_alpha=row[8], ep_alpha=row[9],
                             confidence=row[10], posterior_beta=row[11],
                             ep_beta=row[12], baseline_set=baseline_set)
        else:
            state = (EP_STATE_MEASURED if measured
                     else EP_STATE_BASELINE)
        state = ep_state_resolve(state, measured=measured)
        mirror = row[10] if len(row) > 10 else None
        # #11702: the VARIANCE is only a posterior statistic when the PAIR is
        # stored. `_EP_CYPHER` coalesces α/β to `1.0`, so a row storing only
        # `posterior_alpha` (accepted by `update_point`) got `b = 1.0`, a
        # variance of the MAXIMUM 1/12, and therefore `contested: true` on a
        # block that reports `ep_state: "absent"` and `confidence_mean: null` —
        # "there is no belief here, and it is a maximum-entropy one". The
        # volunteer then emitted "read the counterargument" for a claim with
        # ZERO counterarguments, and the why-suite's false-positive arm counts
        # `ep.contested` as inventing a contradiction. Half a pair has no
        # width, exactly as it has no mean.
        # #11702 cycle 9: the rule is `search_engine.ep_pair_stored`, the same
        # one all three rankers and `annotate_ep_batch` now apply — a second
        # spelling here is how the surfaces drifted apart in the first place
        # (this guard existed only in `why`, so the rankers kept reporting a
        # fabricated 1/12 for every absent claim).
        pair_stored = (len(row) <= 12
                       or ep_pair_stored(posterior_alpha=row[8],
                                         ep_alpha=row[9],
                                         posterior_beta=row[11],
                                         ep_beta=row[12]))
        if not pair_stored:
            variance = 0.0
        ep_conflict = numeric_operand(row[15]) if len(row) > 15 else None
        if ep_conflict is not None:
            is_contested = (
                measured and state != EP_STATE_ABSENT
                and ep_conflict >= CONTESTED_CONFLICT_THRESHOLD
            )
        else:
            is_contested = (
                measured and state != EP_STATE_ABSENT
                and variance > CONTESTED_VARIANCE_THRESHOLD
            )
        ep_dict = {
            "confidence_mean": (
                None if state == EP_STATE_ABSENT
                else round(belief_mirror(mirror), 4)
                if belief_mirror(mirror) is not None
                else round(_beta_mean(a, b), 4)),
            "ep_state": state,
            "variance": round(variance, 6),
            "contested": is_contested,
            "has_ep": measured,
            "measured": measured,
            "baseline": (baseline_set and not measured and not terminal
                         and state == EP_STATE_BASELINE),
        }
        if ep_conflict is not None:
            ep_dict["conflict"] = round(ep_conflict, 4)
        by_id[pid]["ep"] = ep_dict


def _apply_ep_visibility_gate(
    by_id: dict[str, dict],
    *,
    visible_ids: frozenset[str] | None,
    hidden_ids: set[str],
) -> None:
    """Gate conflict/contested/variance fields on caller-visible evidence (#16596).

    When *visible_ids* is ``None`` (unfiltered caller), this is a complete no-op.
    Otherwise:
      - If a claim has zero caller-visible NAND conflicts, suppress
        ``ep["contested"]`` (set ``False``) and omit ``ep["conflict"]``.
      - If a claim has >= 1 hidden incident edge or relevance modifier, omit
        raw ``variance`` / ``alpha`` / ``beta`` / ``conflict`` so neither
        hidden opposing tilt nor closed-form ``alpha + beta`` sample size leaks.
    """
    if visible_ids is None:
        return
    for pid, block in by_id.items():
        ep = block.get("ep")
        if not isinstance(ep, dict):
            continue
        visible_nands = block.get("nands") or []
        if not visible_nands:
            ep["contested"] = False
            ep.pop("conflict", None)
        if pid in hidden_ids:
            ep.pop("variance", None)
            ep.pop("alpha", None)
            ep.pop("beta", None)
            ep.pop("conflict", None)


def _materialize_conflicts(by_id: dict[str, dict]) -> None:
    """Fold the top-level ``nands`` into the canonical ``conflicts`` block
    ({contested, nands}) — the §3.1.4 shape — when the point is contested
    or carries ≥ 1 active NAND (absent otherwise: an uncontested point
    carries no conflict noise)."""
    for block in by_id.values():
        nands = block.get("nands") or []
        ep = block.get("ep") or {}
        if nands or ep.get("contested"):
            block["conflicts"] = {
                "contested": bool(ep.get("contested")),
                "nands": nands,
            }
        block.pop("nands", None)


def _assemble_dig_deeper(by_id: dict[str, dict]) -> None:
    """Deterministic labeled pointers (UXD 4). Order pins the precedence
    rule: supports → nand → tradeoff → superseded, capped at 3 — at a
    decision point the tradeoff pointer therefore takes precedence over a
    superseded pointer within the ≤ 3 cap, and superseded-kind pointers
    appear ONLY when supersession data exists."""
    for block in by_id.values():
        pointers: list[dict] = []
        chain = block.get("support_chain") or []
        if chain:
            pointers.append({
                "label": DIG_DEEPER_LABELS["supports"],
                "kind": "supports",
                "target": chain[0]["point_id"],
            })
        nands = (block.get("conflicts") or {}).get("nands") or []
        if nands:
            pointers.append({
                "label": DIG_DEEPER_LABELS["nand"],
                "kind": "nand",
                "target": nands[0]["point_id"],
            })
        tradeoffs = block.get("tradeoffs") or []
        if tradeoffs:
            pointers.append({
                "label": DIG_DEEPER_LABELS["tradeoff"],
                "kind": "tradeoff",
                "target": tradeoffs[0]["point_id"],
            })
        supersession = block.get("supersession") or {}
        if supersession.get("superseded_by"):
            pointers.append({
                "label": DIG_DEEPER_LABELS["superseded"],
                "kind": "superseded",
                "target": supersession["superseded_by"]["point_id"],
            })
        if pointers:
            block["dig_deeper"] = pointers[:W4_MAX_DIG_DEEPER]


# ══════════════════════════════════════════════════════════════════════════
# #11928 — THE ``:Point``-ONLY SCOPE OF THIS BLOCK IS CLOSED. Every anchored read
# below is expanded once per PRESENT epistemic label (``live.EPISTEMIC_LABELS``:
# Point, Subject, Object, Event) and every TRAVERSAL position admits all four, so
# a goal written as an ``:Object`` and a reading written as an ``:Event`` are
# explainable — the shape the reasoning loop produces (#11822's judgement is an
# IMPL arrow INTO a goal Object; a reading is an ``:Event``).
#
# HOW THE SWEEP STAYS BOUNDED:
#
#  * ``_EP_CYPHER`` is STILL THE EXISTENCE ANCHOR and it still runs FIRST. It runs
#    once per label, FIRST-WINS in ``EPISTEMIC_LABELS`` order over the ids not yet
#    resolved (``live.epistemic_labels_of``' rule), and it RETURNS the resolution
#    (``{label: ids}``) so no separate label-resolution query is needed. A
#    Point-only batch — the overwhelming majority of enriched recalls — still
#    costs exactly ONE anchored existence read.
#  * The five dependent reads run once per RESOLVED label, over that label's ids
#    only. The count is therefore bounded by the number of distinct labels in the
#    BATCH, never by its size and never per result.
#  * The output loop still skips every id absent from ``existing_ids``: the anchor
#    is what makes a non-Point block exist. Widening a dependent read alone is
#    still a no-op, which is why the anchor moved with them.
#
# THREE TRAPS THE WIDENING MUST NOT STEP IN — each is a MEASURED #7927 defect in
# ``ranking``'s sibling conflict read, and this file mirrors that read's answers
# rather than re-deriving them:
#
#  1. IDENTITY. ``id`` is the Point lane's key; a legacy / out-of-tree ``:Event``
#     may carry ``eventId`` ONLY. A bare ``x.id <> y.id`` then evaluates NULL and
#     DROPS the row, and ``RETURN x.id`` hands back NULL. So identities are
#     RETURNED through ``live.epistemic_identity`` (``coalesce(id, eventId)``) and
#     compared on the INTERNAL node id (``id(x) <> id(y)``) — the coalesced value
#     is NOT unique (``_event_guarded_merge``'s suffix arm leaves two distinct
#     Events coalescing to one value), so it may be displayed but never compared.
#  2. TEXT. A ``:Point`` carries ``content``; an Object/Event carries ``name``. A
#     bare ``x.content`` therefore emits an EMPTY snippet for exactly the labels
#     this widening adds — "inert on the message path", the defect #8169 exists
#     to make un-repeatable. ``_text_expr`` is the one chain, and it matches
#     ``ranking``'s so the two surfaces name the same node the same way. It is
#     byte-identical on the Point lane: ``content`` is never NULL there
#     (``create_point`` requires it) and ``coalesce`` skips NULL only.
#  3. THE STATUS VOCABULARY STAYS THE POINT ONE, deliberately — this is the
#     #7927 bound RESTATED, not re-decided. ``_exclude_status_clause`` applies
#     ``TERMINAL_EXCLUDED_STATUSES`` (the superset) on every widened arm, bypassing
#     ``search_engine._status_vocab_for``. Behaviour-preserving today
#     (``live.STATUS_CARRYING_EPISTEMIC_LABELS``' families are subsets of the Point
#     set, and no entity writer sets the legacy ``outdated`` flag), but a
#     family-ONLY terminal word would be admitted as LIVE — wire the arms through
#     ``_status_vocab_for`` then.
#
# TWO RESIDUALS, recorded rather than implied — neither is an oversight:
#
#  1. THE SUPERSESSION READ stays ``:Point``-only
#     (``search_engine.fetch_point_epistemic_state``), because the
#     entity-supersession READ GATE is #11824's open work and not a why-layer
#     decision. A non-Point block therefore carries no ``supersession`` key —
#     absent-means-not-computed (§3.1.3), never a fabricated ``live``.
#  2. THE ANCHOR IS ``id``-KEYED, and that is now satisfiable for every
#     ``:Event``: #15734 made ``id`` the canonical Event identity (`MERGE
#     (e:Event {id:$eid})`) with ``eventId`` mirrored beside it, so the
#     ``eventId``-only shape this paragraph used to name — ``projection/
#     entities.py``'s old MERGE plus ``session_indexer`` — is no longer
#     mintable, and `projection._heal_event_identity` repairs the nodes an
#     older build left behind on graph open. A legacy node read BEFORE that
#     heal still answers ``{}`` as an ANCHOR while it surfaces fine as a
#     counter-claim (measured, #11928 review 2). Widening the anchor to a
#     coalesced key would have to face the non-uniqueness of that key (#8879),
#     and #15734 removed the premise instead — so it is stated here rather than
#     absorbed into this change.
# ══════════════════════════════════════════════════════════════════════════


def _for_label(template: str, label: str) -> str:
    """Instantiate an ID-ANCHORED template for ONE epistemic label.

    ``{label}`` sits in an id-anchored node's label position, so each
    instantiation keeps using that label's ``(id)`` range index — the reason
    ``live.epistemic_label_queries`` exists, and the same substitution it makes.
    """
    return template.replace("{label}", label)


_MAX_FALKOR_GID: int = (1 << 63) - 1


def _is_valid_gid(gid: object) -> bool:
    return isinstance(gid, int) and not isinstance(gid, bool) and 0 <= gid <= _MAX_FALKOR_GID


def _normalize_pin(
    pid: str,
    pin: object,
) -> tuple[tuple[str, str], int, str] | None:
    """Normalize a 2-tuple ``((label, prop), gid)`` or 3-tuple
    ``((label, prop), gid, lookup)`` pin into ``((label, prop), gid, lookup)``."""
    if not isinstance(pin, tuple) or len(pin) not in (2, 3):
        return None
    arm, gid = pin[0], pin[1]
    if (
        not isinstance(arm, tuple)
        or len(arm) != 2
        or not isinstance(arm[0], str)
        or not isinstance(arm[1], str)
        or arm[0] not in EPISTEMIC_LABELS
        or arm not in ENTITY_ANCHOR_ARMS
        or arm == ("Event", "eventId")
        or not _is_valid_gid(gid)
    ):
        return None
    lookup = pid if len(pin) == 2 else pin[2]
    if not isinstance(lookup, str) or not lookup:
        return None
    return (arm, gid, lookup)


def _for_pin(template: str, label: str, prop: str) -> str:
    """Instantiate a why-block template for one pinned ``(label, prop)`` bucket.

    Keeps the indexed ``(label, prop)`` anchor, pins ``id(n) = pair.gid`` so a
    colliding node cannot supply another node's block, and returns ``pair.pid``
    as the row key so URL-only and ``eventId``-only nodes never return ``NULL``.
    """
    header_with = "UNWIND $ids AS nid MATCH (n:{label} {id: nid}) WITH nid, n "
    header_bare = "UNWIND $ids AS nid MATCH (n:{label} {id: nid}) "
    if template.startswith(header_with):
        body = template[len(header_with):]
    elif template.startswith(header_bare):
        body = template[len(header_bare):]
    else:
        raise ValueError(f"Unexpected why-block template header: {template[:80]!r}")
    body = body.replace("RETURN n.id,", "RETURN nid,", 1)
    return (
        "UNWIND $pairs AS pair "
        f"MATCH (n:{label} {{{prop}: pair.lookup}}) "
        "WHERE id(n) = pair.gid "
        "AND NOT n:GraphEvent "
        "AND (pair.pid = pair.lookup OR CASE "
        "  WHEN coalesce(n.id, '') <> '' THEN n.id "
        "  WHEN coalesce(n.eventId, '') <> '' THEN n.eventId "
        "  ELSE n.url END = pair.pid) "
        "WITH pair.pid AS nid, n "
        f"{body}"
    )


def _text_expr(alias: str) -> str:
    """Cypher: the display text of an epistemic node, for ANY of the four labels.

    ``:Point`` stores ``content``; ``:Object``/``:Event``/``:Subject`` store
    ``name`` (and an Object usually carries an EMPTY ``title``). Read in that
    order — never a bare ``content``, which is empty for every node the
    #11928 widening adds. ``label`` stays in the chain because it is what a
    NAND operator's counter-claim is named by when it has no source.
    """
    return (f"coalesce({alias}.content, {alias}.name, {alias}.title, "
            f"{alias}.label, '')")


# Support-chain queries (bounded). Operator-mediated: the operator's INPUT
# source at idx 0 (the evidence/statement that implies the target through the
# operator — create_operator writes source → INPUT idx0 → op → IMPL → target).
# Direct: a bare statement→statement IMPL edge (the reification rule).
#
# #11928: ``{label}`` is the ANCHOR's label (substituted per present label);
# ``sup`` is a TRAVERSAL position reached from that anchor, so it is widened with
# ``epistemic_disjunction``. The operator itself stays ``:Point`` — every operator
# is one, and an operator-shaped Object would be a different model.
_SUPPORT_OP_CYPHER = (
    "UNWIND $ids AS nid MATCH (n:{label} {id: nid}) "
    # load-bearing `WITH n` barrier: keeps the indexed anchor from flipping to
    # a label/all-node scan when the operator leg traverses into it.
    "WITH nid, n "
    "MATCH (op:Point)-[:IMPL]->(n) "
    "WHERE coalesce(op.is_operator, false) = true "
    "MATCH (sup)-[r:INPUT]->(op) "
    f"WHERE r.idx = 0 AND id(sup) <> id(n) AND {epistemic_disjunction('sup')} "
    f"AND (sup.is_operator = false OR sup.is_operator IS NULL) AND {_exclude_status_clause('sup')} "
    # #3990: the operator that mediates THIS support rides the same traversal
    # — objective 4 requires the operator (id + kind) plus any mitigation on
    # it, and a second query per support would be a new read on the hot path.
    # The mitigation is OPTIONAL (an operator need not be mitigated).
    #
    # ⛔ #9962 — BOTH ``mitigated_by`` legs in this module (this one and
    # ``_TRADEOFFS_CYPHER`` below) read only mitigations that PRICE the
    # operator (``live._live_only``, the predicate ``weights.py``'s
    # ``compute_operator_weight`` applies). Before it, this leg's tie-break
    # (lowest mitigation id) picked the OLDEST mitigation, and ULIDs ascend —
    # so after mitigate → retract → re-mitigate (the #9962 re-assertion, which
    # mints a NEW Point and leaves the retracted one in place) the why-block
    # named the WITHDRAWN mitigation while the number was damped by the live
    # one. A predicate HERE, rather than a status field in the emitted entry,
    # keeps the surfaced text and the arithmetic the same object.
    "OPTIONAL MATCH (op)-[:mitigated_by]->(mit:Point) "
    f"WHERE {_live_only('mit.status')} "
    f"RETURN n.id, {epistemic_identity('sup')}, {_text_expr('sup')}, "
    # #11702: the RAW belief columns, not `coalesce(…, 1.0)` -- the default
    # supplied a missing operand and made an ABSENT supporter weigh 0.5 (and a
    # β-only one 0.25), which then ordered the ≤3 cap. `belief_value` is the
    # ONE Python reader, so this leg cannot re-decide presence.
    "  sup.confidence, sup.posterior_alpha, sup.posterior_beta, "
    "  sup.ep_alpha, sup.ep_beta, "
    # mit.id rides the same traversal so an operator mitigated MORE THAN ONCE
    # resolves deterministically (lowest mitigation id) instead of to whichever
    # row the storage layer returned first — the sibling of the operator
    # tie-break below, and the same defect shape.
    "  op.id, op.op_type, op.label, mit.content, mit.id, "
    # ⛔ #11928 review F1 — THE LAST COLUMN IS THE DEDUPE KEY. The emitted
    # ``point_id`` above reads ``epistemic_identity`` (`id`, with legacy
    # `eventId` fallback); keying the fusion on internal ``id(sup)`` still
    # avoids collapsing distinct nodes on any legacy or duplicate-id graph
    # (the same split ``ranking.resolve_contested_relevance`` made, and the rule
    # ``live.epistemic_identity`` states).
    "  id(sup)"
)
_SUPPORT_DIRECT_CYPHER = (
    "UNWIND $ids AS nid MATCH (n:{label} {id: nid}) "
    "WITH nid, n "
    "MATCH (n)<-[r:IMPL]-(sup) "
    f"WHERE id(sup) <> id(n) AND {epistemic_disjunction('sup')} "
    f"AND (sup.is_operator = false OR sup.is_operator IS NULL) AND {_exclude_status_clause('sup')} "
    f"RETURN n.id, {epistemic_identity('sup')}, {_text_expr('sup')}, "
    "  sup.confidence, sup.posterior_alpha, sup.posterior_beta, "
    "  sup.ep_alpha, sup.ep_beta, "
    "  id(sup)"  # #11928 review F1: the DEDUPE key (see _SUPPORT_OP_CYPHER)
)
# Conflicts (NANDer-only; the target ep read is the dedicated _EP_CYPHER).
# The NANDer is either a direct statement (operator-less NAND edge) or a NAND
# operator whose counterargument is its INPUT source at idx 0 and whose NAND
# edge INTO the target sits at idx > 0 (idx 0 is the operator's source link —
# a NAND operator IS the counter-claim plumbing in the Tortoise model, so
# surface the actual counterargument statement; the snippet prefers the
# counterargument's own content over the operator label).
_CONFLICTS_CYPHER = (
    "UNWIND $ids AS nid MATCH (n:{label} {id: nid}) "
    "WITH nid, n "
    "MATCH (n)<-[r:NAND]-(c) "
    "OPTIONAL MATCH (src)-[ri:INPUT]->(c) "
    "WITH nid, n, c, r, src, ri "
    # ⛔ #11928: BOTH widened positions are filtered in ONE WHERE after the WITH,
    # NOT in the OPTIONAL MATCH's own WHERE. A predicate there belongs to the
    # optional pattern, so a failing one leaves src/ri NULL instead of dropping
    # the row — and the `c` half attached there would be LOST entirely, admitting
    # a non-epistemic NANDer. Here, `src` is widened NULL-TOLERANTLY (a direct
    # operator-less NAND has no source, and an unconditional disjunction would
    # filter that arm away — the trap ``ranking`` records) and `c` strictly
    # (#7813 admits all four labels as operator endpoints).
    f"WHERE (src IS NULL OR {epistemic_disjunction('src')}) "
    f"AND {epistemic_disjunction('c')} "
    # ⛔ #14857 review (round 4): the SELF-PEER guard, and it MUST be on the
    # internal node id. `id(c) <> id(n)` alone compares the NANDER's node id,
    # which does not catch an operator-NAND whose INPUT source resolves to the
    # target itself — the shape `_supersede_point` creates when it re-points the
    # incident NAND rows onto the successor (both operator edges then land on the
    # successor). With no guard the block's only "counterargument" is the claim,
    # so the pointer renders `[contested — read the counterargument]` and names
    # ITSELF on the relations line (measured at mean .375). The comparison is on
    # `id(n)`/`id(src)`, never on the coalesced identity we RETURN: those are not
    # unique (`live.EPISTEMIC_ID_KEYS` — two distinct Events can coalesce to one
    # value), and a display-id comparison would silently DROP a genuine
    # counter-claim. Same form, same reasoning as
    # `ranking.resolve_contested_relevance` (#14894 is the producer-side defect).
    "AND id(c) <> id(n) "
    "AND (id(src) IS NULL OR id(src) <> id(n)) AND ("
    "  (c.is_operator = true AND r.idx > 0 AND ri.idx = 0) OR "
    "  (c.is_operator = false OR c.is_operator IS NULL)) "
    f"AND {_exclude_status_clause('c')} "
    # The counter-claim TEXT comes from the node that actually carries it. A
    # src that did not match is NULL, so the chain must fall THROUGH to the
    # NANDer (`c.label` first — that is the operator's Layer-3 name, and the
    # counterargument is its INPUT source), never stop at a ``''`` that would
    # make every direct operator-less NAND render an empty snippet (#11928;
    # the same chain ``ranking.resolve_contested_relevance`` reads).
    f"RETURN n.id, coalesce({epistemic_identity('src')}, {epistemic_identity('c')}), "
    "  coalesce(src.content, src.name, src.title, c.label, "
    "           c.content, c.name, c.title, ''), "
    # #11702: the RAW belief columns of the counter-claim (mirror first, then
    # its own posterior/prior pair), NOT `coalesce(…, 1.0)` -- the 1.0 default
    # supplied a missing operand, so an ABSENT nander weighed the neutral 0.5
    # and then took a real severity TIER on it.
    "  src.confidence, src.posterior_alpha, src.posterior_beta, "
    "  src.ep_alpha, src.ep_beta, "
    "  c.confidence, c.posterior_alpha, c.posterior_beta, c.ep_alpha, c.ep_beta, "
    # #11928 review F1: the DEDUPE key, on the INTERNAL id of whichever node
    # supplied the claim — the coalesced identity returned above is a display
    # value and two distinct Events can share one (measured: a genuine
    # counter-claim silently dropped).
    "  coalesce(id(src), id(c))"
)
# Dedicated persisted ep read for every requested node (single-node α/β —
# never full propagation). Runs unconditionally so the canonical ``ep`` block
# is REAL for every existing node — including nodes with zero active NANDers (a
# fabricated zeroed ep for a measured node would be wrong data).
# Also serves as the EXISTENCE ANCHOR: only ids returned here are existing
# epistemic nodes (a non-existent id never gets a fabricated block). #11928: run
# once per PRESENT label (``assemble_why_blocks``), which is also what narrows
# the dependent reads.
_ELIGIBLE_ENTITY_CLAUSE = (
    "coalesce(n.is_operator, false) = false AND n.op_type IS NULL "
    "AND NOT n:Concept AND NOT n:ConceptScheme AND NOT n:Tag AND NOT n:GraphEvent"
)
_EP_CYPHER_BASE = (
    "UNWIND $ids AS nid MATCH (n:{label} {id: nid}) "
    f"WHERE {_ELIGIBLE_ENTITY_CLAUSE} "
    "RETURN n.id, "
    "  coalesce(n.posterior_alpha, n.ep_alpha, 1.0), "
    "  coalesce(n.posterior_beta, n.ep_beta, 1.0), "
    # #3276: has_ep == a non-baseline α persisted (ep_measured_cypher) less the #2490 gate — a #2199
    # baseline prior alone is prior-only, never a measured confidence.
    f"  {ep_measured_cypher('n')}, "
    # #2490: status/outdated ride the RETURN so _assemble_ep_rows can apply
    # the projection-side has_ep override for terminal rows (why must serve
    # terminal ids in the supersession block — the exclusion is NOT a WHERE
    # insertion here).
    "  n.status, coalesce(n.outdated, false), "
    # #3276: baseline_set rides LAST-3 (index 6) so the pre-#3276 6-col row
    # shape keeps its index mapping under the len guard.
    "  coalesce(n.baseline_set, false), "
    # #11702: PRESENCE + the RAW presence columns (7/8/9). Without these the
    # block answers `_mean(coalesce(…, 1.0), …)` = 0.5 for a claim with no
    # belief at all — the defect this issue removes, one level above the
    # coalesce that was fixed in `annotate_ep_batch`.
    f"  {ep_has_belief_cypher('n')}, "
    # #11702 cycle 3: the β columns ride so `ep_state()` can apply the same
    # α+β <= 0 rule the predicate does — a stored (0, 0) pair is no belief.
    "  n.posterior_alpha, n.ep_alpha, n.confidence, "
    "  n.posterior_beta, n.ep_beta, "
    # #14796: the POSITION axis rides the TAIL (13 = ``isClosed``, 14 =
    # ``pipelineSlot``) so `_assemble_ep_rows` can hand `is_terminal_status`
    # every input it takes. Without them a record ended ONLY by the position
    # axis (``isClosed`` true, ``status`` still ``live``, no ``outdated``) took
    # neither branch of the #2490 gate, so `has_ep` stayed true and this
    # surface — the one every agent read goes through — served its stored
    # posterior as MEASURED EP. Design §6: *a read that serves a superseded
    # claim as current is wrong*. Appended, never inserted, so the 0..12 index
    # map documented in `_assemble_ep_rows` keeps its meaning under the len
    # guards that tolerate the pre-#14796 row shape.
    "  coalesce(n.isClosed, false), n.pipelineSlot, n.ep_conflict, labels(n)"
)
_EP_CYPHER_ID_ARM = (
    _EP_CYPHER_BASE
    .replace("RETURN n.id,", "RETURN n.id AS pid,", 1)
    .replace("labels(n)", "labels(n), 'id' AS __arm, id(n) AS __gid", 1)
)
_EP_CYPHER_URL_ARM = (
    _EP_CYPHER_BASE
    .replace("MATCH (n:{label} {id: nid})", "MATCH (n:{label} {url: nid})", 1)
    .replace(
        f"WHERE {_ELIGIBLE_ENTITY_CLAUSE} ",
        "WHERE coalesce(n.id, '') = '' AND coalesce(n.eventId, '') = '' "
        f"AND {_ELIGIBLE_ENTITY_CLAUSE} ",
        1,
    )
    .replace("RETURN n.id,", "RETURN nid AS pid,", 1)
    .replace("labels(n)", "labels(n), 'url' AS __arm, id(n) AS __gid", 1)
)
_EP_CYPHER_URL_ARMS = " UNION ".join(
    _EP_CYPHER_URL_ARM.replace("{label}", _lbl) for _lbl in EPISTEMIC_LABELS
)
_EP_CYPHER = _EP_CYPHER_ID_ARM + " UNION " + _EP_CYPHER_URL_ARMS
_EP_PINNED_CYPHER = _EP_CYPHER_BASE
# Tradeoffs (decision points): the point is the operator SOURCE (INPUT idx 0)
# and the alternatives are the operator's IMPL TARGETS at idx > 0 (the
# file_decision / option structure — idx 0 is the operator's source self-link,
# never an alternative); mitigations ride the connecting operator.
_TRADEOFFS_CYPHER = (
    "UNWIND $ids AS nid MATCH (n:{label} {id: nid}) "
    "WITH nid, n "
    "MATCH (n)-[ri:INPUT]->(op:Point)-[r2:IMPL]->(alt) "
    "WHERE coalesce(op.is_operator, false) = true "
    f"AND ri.idx = 0 AND r2.idx > 0 AND {epistemic_disjunction('alt')} "
    f"AND (alt.is_operator = false OR alt.is_operator IS NULL) AND {_exclude_status_clause('alt')} "
    # #9962 — the SAME liveness predicate the support leg above applies, for
    # the same reason: a withdrawn (or draft) mitigation computes no dampening,
    # so it must not be presented as one. Before it, a decision point's
    # ``tradeoffs[]`` named the retracted mitigation as the alternative's
    # explanation — and, because ``_assemble_tradeoffs`` keeps the first row it
    # sees per alternative, which of two attached mitigations won was row-order
    # dependent. Only CURRENT mitigations can satisfy the filter now, so the
    # remaining ambiguity is limited to the #2315 import artifact (two LIVE
    # mitigations on one operator compose by max, and either explains the
    # alternative); no SDK door mints that shape.
    "OPTIONAL MATCH (op)-[:mitigated_by]->(m:Point) "
    f"WHERE {_live_only('m.status')} "
    f"RETURN n.id, {kind_expression('n')}, {epistemic_identity('alt')}, {_text_expr('alt')}, "
    # #11928 review round 1: BOTH kind columns go through `kind_expression`, not
    # `pointKind`. The gate in `_assemble_tradeoffs` decides "is this a decision
    # point?" from these two cells, and an `:Object` stores its kind in
    # `objectKind` — so reading `pointKind` alone made the gate DEAD for an
    # Object decision with Object options: the traversal admitted the rows and
    # the Python fold then dropped them, emitting a block with no `tradeoffs`
    # and no reason. `:Point` rows are byte-identical (`pointKind` still wins
    # first, and NULL still coalesces to '').
    f"  {kind_expression('alt')}, op.id, m.content, "
    # #11702: raw columns (see `_CONFLICTS_CYPHER`) -- `coalesce(…, 1.0)` gave
    # an absent alternative `ep_weight` 0.5, which then SORTED it above a
    # measured 0.4 one (the same inversion the support chain just had fixed).
    "  alt.confidence, alt.posterior_alpha, alt.posterior_beta, "
    "  alt.ep_alpha, alt.ep_beta, "
    "  id(alt), m.id"  # #11928 review F1 dedupe key + #16596 P1 mitigation id
)
# Assessment (#11928): the DERIVED judgement that decides this belief, WITH the
# reading, the target and the comparison that produced it. Without it a goal's
# block answers "some claim moved it" and not "a reading crossed a target", and
# the loop's verdicts stay uninspectable — the same trust failure as a silent
# propagation cap (#11823).
#
# It is a SEPARATE read rather than extra columns on the support leg, for two
# reasons that are both contracts: (a) the ≤3 support budget shows the STRONGEST
# supporters, so the judgement can legitimately be evicted from the chain even
# though it is the verdict, and (b) a support entry's key set is a pinned
# contract (exactly 8 keys) — the comparison does not belong to the supporter,
# it belongs to the verdict.
#
# The wiring read is ``record_judgement``'s own shape (``goal_judgement.py``):
# ``(judgement:Point)-[:INPUT {idx:0}]->(op:Point:operator)-[:IMPL]->(anchor)``.
# The claim is identified by ``claimClass = 'derived'`` AND a non-null
# ``judgementState`` — the DURABLE marker that writer leaves — not by goal id or
# node kind, so a judgement recorded against any anchor label is found here.
# That marker is what keeps the dimension from claiming the support chain's
# ordinary IMPL arrows: a derived statement that is not a judgement has
# ``judgementState`` NULL.
#
# ``:Event`` and ``:Object`` are the reading's and the target's labels — a
# reading is an Event wired ``aboutObject`` (``goal_judgement.latest_readings``),
# a target is a ``target`` Object. Both legs are OPTIONAL and keyed on the
# judgement's OWN ids, so the dimension never carries an invented relationship;
# a target or reading written as another label degrades its text to the EMPTY
# STRING (``_text_expr``'s absent arm ends in ``, '')`` — never ``null``: §3.1.3
# reserves null for an unset SCALAR, and a missing text is not one) and keeps its
# id rather than dropping the whole assessment. ⛔ A consumer that branches on
# ``content_snippet is None`` never fires — test the empty string.
_ASSESSMENTS_CYPHER = (
    "UNWIND $ids AS nid MATCH (n:{label} {id: nid}) "
    "WITH nid, n "
    "MATCH (n)<-[:IMPL]-(op:Point)<-[ri:INPUT]-(j:Point) "
    "WHERE coalesce(op.is_operator, false) = true "
    "AND ri.idx = 0 AND id(j) <> id(n) "
    "  AND j.claimClass = 'derived' AND j.judgementState IS NOT NULL "
    f"  AND {_live_only('j.status')} "
    "OPTIONAL MATCH (rd:Event {id: j.readingId}) "
    "OPTIONAL MATCH (tg:Object {id: j.targetId}) "
    "RETURN n.id, j.id, j.judgementState, j.judgementReason, j.comparator, "
    "  j.threshold, j.dwell, j.indicatorId, j.targetId, j.evaluatedAt, "
    "  j.readingId, j.readingValue, "
    f"  {epistemic_identity('rd')}, {_text_expr('rd')}, rd.value, rd.unit, "
    "  rd.startedAt, "
    f"  {_text_expr('tg')}"
)


def _assemble_assessments(
    rows: list,
    by_id: dict[str, dict],
    *,
    visible_ids: frozenset[str] | None = None,
    hidden_ids: set[str] | None = None,
) -> None:
    """Fold derived-judgement rows into the block's ``assessment`` dimension.

    Bounded and deterministic: ≤ ``W4_MAX_ASSESSMENTS`` per point, NEWEST first
    (``evaluatedAt`` desc, then judgement id desc — an ISO-8601 UTC instant
    sorts lexicographically as it sorts chronologically, and an absent instant
    sorts after every stamped one). Dedup is by judgement id, so one judgement
    reached by two rows cannot be counted twice.

    Absent-means-not-computed (§3.1.3): a point with no live derived judgement
    gets NO ``assessment`` key at all. Inside an entry every key is PRESENT: an
    unavailable reading is ``reading: null`` (a measured "this judgement had no
    usable reading", which ``_judgement_content`` also reports) and an
    undeclared target is ``target: null`` — never an absent key that a consumer
    would read as "not computed".

    When *visible_ids* is active (#16596), hidden judgement nodes are omitted
    (and *pid* is recorded in *hidden_ids*), and hidden ``indicator_id`` /
    ``reading`` / ``target`` references inside a visible judgement are redacted
    to ``None``.
    """
    pending: dict[str, dict[str, dict]] = {}
    for row in rows:
        if not row or not row[0] or not row[1]:
            continue
        pid, jid = row[0], row[1]
        if visible_ids is not None and not is_id_visible(jid, visible_ids):
            if hidden_ids is not None:
                hidden_ids.add(pid)
            continue
        if jid in pending.setdefault(pid, {}):
            continue
        (_nid, _jid, state, reason, comparator, threshold, dwell, indicator_id,
         target_id, evaluated_at, reading_id, reading_value, rd_id, rd_text,
         rd_value, rd_unit, rd_started_at, tg_text) = row
        # The reading's OWN columns win when the Event resolved; the judgement's
        # stored ``readingValue`` is the fallback, because a reading Event that
        # was later corrected/retired still leaves the value the judgement
        # compared against ON the judgement.
        value = rd_value if rd_value is not None else reading_value
        reading = None
        if reading_id or rd_id:
            reading_hidden = visible_ids is not None and any(
                x and not is_id_visible(x, visible_ids)
                for x in (reading_id, rd_id)
            )
            if not reading_hidden:
                reading = {
                    "point_id": reading_id or rd_id,
                    "content_snippet": _snippet(rd_text),
                    "value": value,
                    "unit": rd_unit,
                    "as_of": rd_started_at,
                }
        target = None
        if target_id and (
            visible_ids is None or is_id_visible(target_id, visible_ids)
        ):
            target = {
                "point_id": target_id,
                "content_snippet": _snippet(tg_text),
            }
        shown_indicator_id = (
            indicator_id
            if indicator_id
            and (visible_ids is None or is_id_visible(indicator_id, visible_ids))
            else None
        )
        pending[pid][jid] = {
            "judgement_id": jid,
            "state": state,
            "reason": reason,
            "comparator": comparator,
            "threshold": threshold,
            "dwell": dwell,
            "indicator_id": shown_indicator_id,
            "reading": reading,
            "target": target,
            "evaluated_at": evaluated_at,
        }
    for pid, judgements in pending.items():
        ordered = sorted(
            judgements.values(),
            key=lambda a: (a["evaluated_at"] or "", a["judgement_id"]),
            reverse=True)
        by_id[pid]["assessment"] = ordered[:W4_MAX_ASSESSMENTS]


def assemble_why_blocks(
    proj,
    point_ids: list[str],
    *,
    max_support: int = W4_MAX_SUPPORT,
    max_conflicts: int = W4_MAX_CONFLICTS,
    max_dig_deeper: int = W4_MAX_DIG_DEEPER,
    labels_by_id: dict[str, str] | None = None,
    compact_non_point: bool = False,
    visible_ids: set[str] | frozenset[str] | None = None,
    node_pins: dict[str, tuple] | None = None,
) -> dict[str, dict]:
    """Assemble canonical §3.1.4 why-blocks for a batch of epistemic ids.

    ONE read-only, bounded, zero-LLM assembly: a per-PRESENT-LABEL number of
    batch Cypher queries (ep anchor / supports×2 / conflicts / tradeoffs /
    assessments, each run once per distinct label in the batch — ONE for a
    Point-only batch, as before #11928) plus the supersession read. Persisted
    single-node α/β reads only — never full EP propagation, never a per-result
    loop. **Fail-open is graded, and this docstring names the grades** (#11928
    review round 4 — the old "any graph error … returns ``{}``" was false for
    four of the six arms):

    * the EXISTENCE anchor probe is per LABEL (a failed probe leaves that
      label's ids without a block, and the rest of the batch is untouched), and
      the OUTER guard returns ``{}`` — a batch in which NO label resolved also
      yields ``{}``, through the empty existence set rather than by discarding
      other labels' work;
    * a dimension's read error is absorbed PER LABEL (and, for the support
      dimension, PER LEG) and the block is still returned, with THAT dimension
      absent for that label.

    ⛔ #11928 review round 6 — a FOURTH residual, stated here because it decides
    whether these blocks reach a user: the search and recall call sites still
    gate the enrichment on the ENTITY TYPE being a point (``sdk.py``:
    ``entity_type == "point"`` and the ``entity_type == "point"`` filter before
    ``enrich_items``), so a goal ``:Object`` is explainable through
    ``tortoise_analyze`` while it existed (its MCP tool was ARCHIVED in #11609
    batch 1 — see #12480) and through direct assembly, NOT through search/recall
    yet. Widening those gates is its own change; the block is already correct.

    ⛔ The consequence is stated rather than implied: an absent dimension cannot
    currently be told apart from an empty one on the wire (``conflicts`` absent
    because the node is uncontested, or because its read failed for this label),
    and there is no ``degraded_reason`` signal. That is a KNOWN, ACCEPTED bound of
    this change, not a measured property — adding a signal is a contract change
    (``warnings`` is the block's declared home for it in ONTOLOGY §5) and belongs
    to its own decision.

    #11928: an id may be ANY of the four epistemic labels
    (``live.EPISTEMIC_LABELS``), which is what makes a goal (``:Object``) and a
    reading (``:Event``) explainable. Only ids that exist as an epistemic node
    get a block (the ep read is the existence anchor — a non-existent id never
    receives a fabricated block).

    Returns ``{point_id: canonical_block}`` where the canonical block is::

        {point_id, support_chain: [...], ep: {...}, conflicts: {...}?,
         supersession: {...}?, assessment: [...]?, tradeoffs: [...]?,
         dig_deeper: [...]?}

    ``conflicts`` / ``tradeoffs`` / ``dig_deeper`` / ``assessment`` are absent
    when their dimension is not computed / empty (uncontested / non-decision /
    never-judged) — **or when that dimension's read failed for this label** (see
    the graded fail-open above; the two are indistinguishable on the wire).
    ``supersession`` is absent for a NON-Point anchor: its read
    is still ``:Point``-only (#11824's gate), and absent-means-not-computed is
    honest where a fabricated ``live`` would not be.
    """
    vis = resolve_visible_ids(visible_ids)
    ids = [pid for pid in (point_ids or []) if pid and is_id_visible(pid, vis)]
    if not ids:
        return {}
    blocks: dict[str, dict] = {pid: {} for pid in ids}
    hidden_incident_ids: set[str] = set()
    try:
        g = proj.g
        # 1. Persisted ep read + existence anchor, swept per PRESENT label
        #    (single-node α/β — the dedicated query guarantees a REAL ep for
        #    EVERY node, including nodes with zero active NANDers; only
        #    existing epistemic ids return rows). FIRST-WINS over the ids each
        #    leg has not resolved, so a multi-labelled ``:Point:Object`` node
        #    resolves ONCE — under the FIRST label that resolves it —
        #    ``live.epistemic_labels_of``' rule.
        #
        #    ⛔ #11928 review round 6: FIRST-WINS is "the first label that
        #    RESOLVES it", not unconditionally ``Point``. Where a label's probe
        #    FAILS its ids stay in ``unresolved`` and a later label resolves them
        #    (``update_point``'s promote arm really does mint ``:Point:Object``).
        #    The outcome is identical either way — every ``{label}`` substitution
        #    in this module is the anchor ``MATCH (n:{label})``, and no block key
        #    records the resolved label — so the only thing an unconditional
        #    claim would buy is a false sentence for the next editor.
        #
        #    The resolution is RETURNED by this read rather than probed by a
        #    separate query: the hot path (a Point-only batch) keeps exactly
        #    one anchored existence read, and the dependent reads below narrow
        #    to the labels that actually resolved.
        try:
            ep_rows: list = []
            resolved: dict[str, list[str]] = {}
            resolved_pins: dict[tuple[str, str], list[dict[str, object]]] = {}
            pinned_buckets: dict[tuple[str, str], list[dict[str, object]]] = {}
            _pin_gates: dict[str, str] = {}
            unresolved = list(dict.fromkeys(ids))
            if node_pins:
                remaining_unpinned: list[str] = []
                for _pid in unresolved:
                    if _pid not in node_pins:
                        remaining_unpinned.append(_pid)
                        continue
                    _norm = _normalize_pin(_pid, node_pins[_pid])
                    if _norm is not None:
                        _arm, _gid, _lookup = _norm
                        pinned_buckets.setdefault(_arm, []).append(
                            {"pid": _pid, "lookup": _lookup, "gid": _gid}
                        )
                    # Explicitly supplied pins that fail _normalize_pin (such as
                    # non-explainable ("Event", "eventId") pins or non-epistemic
                    # ("Source", ...) pins) stay excluded instead of falling back
                    # to unpinned resolution where a colliding node could answer.
                unresolved = remaining_unpinned
            # ⛔ #11928 review round 5: the probe's `try` is PER LABEL. It used
            #    to wrap this whole sweep and `return {}`, so a failure on any
            #    label other than the first discarded the WHOLE BATCH — including
            #    the ids whose existence read had already succeeded. That is a
            #    larger blast radius than the two the rounds above fixed: one
            #    failed `:Object` probe removed the `:Point` block too, i.e. the
            #    enrichment for the entire recall turn.
            #
            #    A label whose probe fails does not resolve, so its ids fall
            #    through to the NEXT label (and, if none resolves them, get no
            #    block) — the same honesty `return {}` was reaching for, scoped
            #    to the label that actually failed. A batch where NOTHING resolves
            #    still yields `{}`, through the empty `existing_ids` in the final
            #    loop (never by discarding other labels' work).
            _g_query = g.ro_query
            _collision_buckets: dict[tuple[str, str], list[dict[str, object]]] = {}

            _url_rank = {
                lbl: idx
                for idx, (lbl, prop) in enumerate(ENTITY_ANCHOR_ARMS)
                if prop == "url"
            }

            def _split_collision_rows(
                _rows: list, _label: str,
            ) -> tuple[list, set[str]]:
                _collisions: dict[str, tuple[tuple[int, int], dict[str, object], str]] = {}
                _keep: list = []
                for _row in _rows or ():
                    if _row and len(_row) > 18 and _row[17] == "url":
                        _pid = str(_row[0])
                        _gid = int(_row[18])
                        _lbls = set(_row[16]) if len(_row) > 16 and _row[16] else set()
                        _hl = labels_by_id.get(_pid) if labels_by_id else None
                        if _hl in EPISTEMIC_LABELS:
                            if _hl not in _lbls:
                                continue
                            _alabel = _hl
                        else:
                            _eligible = [lbl for lbl in EPISTEMIC_LABELS if lbl in _lbls]
                            _alabel = (
                                min(
                                    _eligible,
                                    key=lambda lbl: _url_rank.get(lbl, len(ENTITY_ANCHOR_ARMS)),
                                )
                                if _eligible
                                else _label
                            )
                        _rank_key = (_url_rank.get(_alabel, len(ENTITY_ANCHOR_ARMS)), _gid)
                        _prev = _collisions.get(_pid)
                        if _prev is None or _rank_key < _prev[0]:
                            _collisions[_pid] = (
                                _rank_key,
                                {"pid": _pid, "lookup": _pid, "gid": _gid},
                                _alabel,
                            )
                    else:
                        _keep.append(_row)
                if _collisions:
                    _keep = [r for r in _keep if not r or str(r[0]) not in _collisions]
                    for _pid, (_rk, _entry, _alabel) in _collisions.items():
                        _collision_buckets.setdefault((_alabel, "url"), []).append(_entry)
                return _keep, set(_collisions.keys())

            def _probe_pins(
                _buckets: dict[tuple[str, str], list[dict[str, object]]],
            ) -> None:
                for (_plabel, _pprop), _pairs in _buckets.items():
                    try:
                        _pin_cypher = (
                            _for_pin(_EP_PINNED_CYPHER, _plabel, _pprop)
                            + ", CASE WHEN coalesce(n.id, '') <> '' THEN n.id "
                            "WHEN coalesce(n.eventId, '') <> '' THEN n.eventId "
                            "ELSE n.url END AS __canon_id"
                        )
                        _rows = _g_query(
                            _pin_cypher,
                            params={"pairs": _pairs},
                        ).result_set
                    except Exception as e:  # noqa: BLE001, RUF100 — per pinned bucket
                        logger.warning(
                            "W4 pinned ep probe failed for %s.%s: %s", _plabel, _pprop, e
                        )
                        continue
                    _admitted: list = []
                    for _row in _rows or ():
                        if not _row or not _row[0]:
                            continue
                        if vis is not None:
                            _canon = str(_row[17]) if len(_row) > 17 and _row[17] else str(_row[0])
                            if not is_id_visible(_canon, vis):
                                continue
                        _admitted.append(_row[:17])
                    _found = {r[0] for r in _admitted}
                    if not _found:
                        continue
                    resolved_pins.setdefault((_plabel, _pprop), []).extend(
                        p for p in _pairs if p["pid"] in _found
                    )
                    for _row in _admitted:
                        if len(_row) > 16 and _row[16]:
                            _lbls = set(_row[16])
                            _pin_gates[str(_row[0])] = next(
                                (lbl for lbl in EPISTEMIC_LABELS if lbl in _lbls), _plabel
                            )
                    ep_rows.extend(_admitted)

            _probe_pins(pinned_buckets)
            if unresolved and labels_by_id:
                hinted: dict[str, list[str]] = {}
                unhinted: list[str] = []
                for _pid in unresolved:
                    _hl = labels_by_id.get(_pid)
                    if _hl in EPISTEMIC_LABELS:
                        hinted.setdefault(_hl, []).append(_pid)
                    else:
                        unhinted.append(_pid)
                for _label in EPISTEMIC_LABELS:
                    _probe_ids = list(hinted.get(_label, ()))
                    if unhinted:
                        _probe_ids.extend(unhinted)
                    if not _probe_ids:
                        continue
                    try:
                        _rows = _g_query(_for_label(_EP_CYPHER, _label),
                                         params={"ids": _probe_ids}).result_set
                    except Exception as e:  # noqa: BLE001, RUF100 — per label
                        logger.warning("W4 ep probe failed for %s: %s", _label, e)
                        continue
                    _rows, _collision_pids = _split_collision_rows(_rows, _label)
                    _found = {r[0] for r in _rows if r and r[0]}
                    _resolved_here = _found | _collision_pids
                    if not _resolved_here:
                        continue
                    if _found:
                        resolved[_label] = [i for i in _probe_ids if i in _found]
                        ep_rows.extend(_rows)
                    unresolved = [i for i in unresolved if i not in _resolved_here]
                    if unhinted:
                        unhinted = [i for i in unhinted if i not in _resolved_here]
                _resolved_hinted = {i for ids_l in resolved.values() for i in ids_l}
                if _resolved_hinted:
                    unresolved = [i for i in unresolved if i not in _resolved_hinted]
            elif unresolved:
                for _label in EPISTEMIC_LABELS:
                    if not unresolved:
                        break
                    try:
                        _rows = _g_query(_for_label(_EP_CYPHER, _label),
                                         params={"ids": unresolved}).result_set
                    except Exception as e:  # noqa: BLE001, RUF100 — per label
                        logger.warning("W4 ep probe failed for %s: %s", _label, e)
                        continue
                    _rows, _collision_pids = _split_collision_rows(_rows, _label)
                    _found = {r[0] for r in _rows if r and r[0]}
                    _resolved_here = _found | _collision_pids
                    if not _resolved_here:
                        continue
                    if _found:
                        resolved[_label] = [i for i in unresolved if i in _found]
                        ep_rows.extend(_rows)
                    unresolved = [i for i in unresolved if i not in _resolved_here]
            if _collision_buckets:
                _probe_pins(_collision_buckets)
            if unresolved:
                _fallback_arms: list[tuple[int, str, str, str]] = []
                for _rank, (_alabel, _aprop) in enumerate(ENTITY_ANCHOR_ARMS):
                    # URL only: eventId is a coalesced, non-unique key and stays
                    # non-explainable by recorded decision (see 11928 pin).
                    if _alabel not in EPISTEMIC_LABELS or _aprop != "url":
                        continue
                    _sec = (
                        "CASE WHEN coalesce(n.id, '') = '' "
                        "AND coalesce(n.eventId, '') = '' THEN 0 ELSE 1 END"
                    )
                    _fallback_arms.append((_rank, _alabel, _aprop, _sec))
                if _fallback_arms:
                    _fql = " UNION ".join(
                        f"UNWIND $fallback_ids AS val "
                        f"MATCH (n:{_alabel} {{{_aprop}: val}}) "
                        "WHERE coalesce(n.is_operator, false) = false "
                        "AND n.op_type IS NULL "
                        "AND NOT n:Concept AND NOT n:ConceptScheme "
                        "AND NOT n:Tag AND NOT n:GraphEvent "
                        f"RETURN val, '{_alabel}' AS label, '{_aprop}' AS prop, "
                        f"id(n) AS gid, {_sec} AS sec, "
                        "CASE WHEN coalesce(n.id, '') <> '' THEN n.id "
                        "WHEN coalesce(n.eventId, '') <> '' THEN n.eventId "
                        "ELSE n.url END AS canon_id"
                        for _rank, _alabel, _aprop, _sec in _fallback_arms
                    )
                    try:
                        _frows = _g_query(
                            _fql, params={"fallback_ids": unresolved}
                        ).result_set
                    except Exception as e:  # noqa: BLE001, RUF100 — fail-open
                        logger.warning("W4 fallback identity probe failed: %s", e)
                        _frows = []
                    _rank_map = {(_l, _p): _rk for _rk, _l, _p, _s in _fallback_arms}
                    _best: dict[str, tuple[tuple[int, int, int], tuple[str, str, int]]] = {}
                    for _row in _frows or ():
                        if not _row or len(_row) < 5:
                            continue
                        _val = str(_row[0])
                        _al = str(_row[1])
                        _ap = str(_row[2])
                        if labels_by_id:
                            _hl = labels_by_id.get(_val)
                            if _hl in EPISTEMIC_LABELS and _al != _hl:
                                continue
                        if vis is not None:
                            _canon = str(_row[5]) if len(_row) > 5 and _row[5] else _val
                            if not is_id_visible(_canon, vis):
                                continue
                        _gid = int(_row[3])
                        _secv = int(_row[4]) if _row[4] is not None else 0
                        _key = (_rank_map.get((_al, _ap), len(_fallback_arms)), _secv, _gid)
                        if _val not in _best or _key < _best[_val][0]:
                            _best[_val] = (_key, (_al, _ap, _gid))
                    _fallback_buckets: dict[tuple[str, str], list[dict[str, object]]] = {}
                    for _val, (_k, (_al, _ap, _gid)) in _best.items():
                        _fallback_buckets.setdefault((_al, _ap), []).append(
                            {"pid": _val, "lookup": _val, "gid": _gid}
                        )
                    _probe_pins(_fallback_buckets)
            existing_ids = {row[0] for row in ep_rows}
            _assemble_ep_rows(ep_rows, blocks)
        except Exception as e:  # noqa: BLE001, RUF100 — whole-assembly fail-open
            logger.warning("W4 ep read failed: %s", e)
            return {}
        # 2–6. Independent dimension reads — run concurrently on remote FalkorDB
        # (`_is_embedded is False`) to avoid paying 6× network RTT sequentially,
        # while keeping embedded/test projections single-threaded and deterministic.
        _parallel_dims = getattr(proj, "_is_embedded", True) is False

        def _fetch_query(cypher: str, q_ids: list[str]):
            return g.ro_query(cypher, params={"ids": q_ids}).result_set

        def _fetch_pin_query(cypher: str, q_pairs: list[dict[str, object]]):
            return g.ro_query(cypher, params={"pairs": q_pairs}).result_set

        _resolved_pin_map: dict[str, tuple[tuple[str, str], int, str]] = {
            str(p["pid"]): ((_plabel, _pprop), int(p["gid"]), str(p["lookup"]))
            for (_plabel, _pprop), _pairs in resolved_pins.items()
            for p in _pairs
        }
        _ss_point_ids = list(dict.fromkeys([
            *resolved.get("Point", ()),
            *_resolved_pin_map.keys(),
        ]))
        _resolved_labels = tuple(dict.fromkeys([
            *resolved.keys(),
            *(_plabel for (_plabel, _pprop) in resolved_pins),
        ]))
        _spec_gate: dict[tuple, str] = {}
        _dim_specs: list[tuple[tuple, str, str, list | dict, bool]] = []
        for _label, _ids in resolved.items():
            _skey = ("label", _label)
            _spec_gate[_skey] = _label
            _dim_specs.append((_skey, _label, "ids", _ids, False))
        for (_plabel, _pprop), _pairs in resolved_pins.items():
            _by_gate: dict[str, list[dict[str, object]]] = {}
            for _p in _pairs:
                _gate = _pin_gates.get(str(_p["pid"]), _plabel)
                _by_gate.setdefault(_gate, []).append(
                    {"pid": _p["pid"], "lookup": _p["lookup"], "gid": _p["gid"]}
                )
            for _gate, _gpairs in _by_gate.items():
                _skey = ("pin", _plabel, _pprop, _gate)
                _spec_gate[_skey] = _gate
                _dim_specs.append((_skey, _plabel, "pairs", _gpairs, True))

        _dim_tasks: dict[tuple, object] = {}
        if _parallel_dims and _dim_specs:
            with ThreadPoolExecutor(max_workers=4) as _wpool:
                for _skey, _label, _pmode, _arg, _is_pin in _dim_specs:
                    _inst = (
                        (lambda t, lbl=_label, pr=_skey[2]: _for_pin(t, lbl, pr))
                        if _is_pin
                        else (lambda t, lbl=_label: _for_label(t, lbl))
                    )
                    _fn = _fetch_pin_query if _is_pin else _fetch_query
                    if not (compact_non_point and _spec_gate.get(_skey, _label) != "Point"):
                        _dim_tasks[("sup_op", _skey)] = _wpool.submit(
                            _fn, _inst(_SUPPORT_OP_CYPHER), _arg)
                        _dim_tasks[("sup_dir", _skey)] = _wpool.submit(
                            _fn, _inst(_SUPPORT_DIRECT_CYPHER), _arg)
                    _dim_tasks[("conf", _skey)] = _wpool.submit(
                        _fn, _inst(_CONFLICTS_CYPHER), _arg)
                    if not (compact_non_point and _spec_gate.get(_skey, _label) not in ("Point", "Event")):
                        _dim_tasks[("trade", _skey)] = _wpool.submit(
                            _fn, _inst(_TRADEOFFS_CYPHER), _arg)
                    if not (compact_non_point and _spec_gate.get(_skey, _label) not in ("Point", "Object")):
                        _dim_tasks[("assess", _skey)] = _wpool.submit(
                            _fn, _inst(_ASSESSMENTS_CYPHER), _arg)
                if _ss_point_ids:
                    _dim_tasks[("ss", "Point")] = _wpool.submit(
                        fetch_point_epistemic_state,
                        g,
                        _ss_point_ids,
                        visible_ids=vis,
                        node_pins=_resolved_pin_map or None,
                    )

                def _resolve_task(key, fallback_fn):
                    fut = _dim_tasks.get(key)
                    return fut.result() if fut is not None else fallback_fn()

                for _skey, _label, _pmode, _arg, _is_pin in _dim_specs:
                    if compact_non_point and _spec_gate.get(_skey, _label) != "Point":
                        continue
                    _inst = (
                        (lambda t, lbl=_label, pr=_skey[2]: _for_pin(t, lbl, pr))
                        if _is_pin
                        else (lambda t, lbl=_label: _for_label(t, lbl))
                    )
                    _fn = _fetch_pin_query if _is_pin else _fetch_query
                    _seen: dict[str, dict[str, dict]] = {}
                    _rank: dict[tuple[str, str], tuple[str, str]] = {}
                    for _leg, _tkey, _template, _operator in (
                            ("OPERATOR", ("sup_op", _skey), _SUPPORT_OP_CYPHER, True),
                            ("DIRECT", ("sup_dir", _skey), _SUPPORT_DIRECT_CYPHER, False)):
                        _seen_snap = {pid: dict(m) for pid, m in _seen.items()}
                        _rank_snap = dict(_rank)
                        try:
                            _assemble_supports(
                                _resolve_task(_tkey, lambda t=_template, f=_fn, ins=_inst, a=_arg: f(ins(t), a)),
                                blocks, operator_leg=_operator, seen=_seen, rank=_rank,
                                visible_ids=vis, hidden_ids=hidden_incident_ids,
                            )
                        except Exception as e:  # noqa: BLE001, RUF100
                            _seen.clear()
                            _seen.update(_seen_snap)
                            _rank.clear()
                            _rank.update(_rank_snap)
                            logger.warning("W4 support-chain %s leg failed for %s: %s", _leg, _label, e)
                for _skey, _label, _pmode, _arg, _is_pin in _dim_specs:
                    _inst = (
                        (lambda t, lbl=_label, pr=_skey[2]: _for_pin(t, lbl, pr))
                        if _is_pin
                        else (lambda t, lbl=_label: _for_label(t, lbl))
                    )
                    _fn = _fetch_pin_query if _is_pin else _fetch_query
                    try:
                        _assemble_conflicts(
                            _resolve_task(("conf", _skey), lambda f=_fn, ins=_inst, a=_arg: f(ins(_CONFLICTS_CYPHER), a)),
                            blocks, visible_ids=vis, hidden_ids=hidden_incident_ids,
                        )
                    except Exception as e:  # noqa: BLE001, RUF100
                        logger.warning("W4 conflict read failed for %s: %s", _label, e)
                if _ss_point_ids:
                    try:
                        _assemble_supersession(
                            blocks,
                            _resolve_task(
                                ("ss", "Point"),
                                lambda: fetch_point_epistemic_state(
                                    g,
                                    _ss_point_ids,
                                    visible_ids=vis,
                                    node_pins=_resolved_pin_map or None,
                                ),
                            ),
                            visible_ids=vis,
                        )
                    except Exception as e:  # noqa: BLE001, RUF100
                        logger.warning("W4 supersession read failed: %s", e)
                for _skey, _label, _pmode, _arg, _is_pin in _dim_specs:
                    if compact_non_point and _spec_gate.get(_skey, _label) not in ("Point", "Event"):
                        continue
                    _inst = (
                        (lambda t, lbl=_label, pr=_skey[2]: _for_pin(t, lbl, pr))
                        if _is_pin
                        else (lambda t, lbl=_label: _for_label(t, lbl))
                    )
                    _fn = _fetch_pin_query if _is_pin else _fetch_query
                    try:
                        _assemble_tradeoffs(
                            _resolve_task(("trade", _skey), lambda f=_fn, ins=_inst, a=_arg: f(ins(_TRADEOFFS_CYPHER), a)),
                            blocks, visible_ids=vis,
                        )
                    except Exception as e:  # noqa: BLE001, RUF100
                        logger.warning("W4 tradeoff read failed for %s: %s", _label, e)
                for _skey, _label, _pmode, _arg, _is_pin in _dim_specs:
                    if compact_non_point and _spec_gate.get(_skey, _label) not in ("Point", "Object"):
                        continue
                    _inst = (
                        (lambda t, lbl=_label, pr=_skey[2]: _for_pin(t, lbl, pr))
                        if _is_pin
                        else (lambda t, lbl=_label: _for_label(t, lbl))
                    )
                    _fn = _fetch_pin_query if _is_pin else _fetch_query
                    try:
                        _assemble_assessments(
                            _resolve_task(("assess", _skey), lambda f=_fn, ins=_inst, a=_arg: f(ins(_ASSESSMENTS_CYPHER), a)),
                            blocks, visible_ids=vis, hidden_ids=hidden_incident_ids,
                        )
                    except Exception as e:  # noqa: BLE001, RUF100
                        logger.warning("W4 assessment read failed for %s: %s", _label, e)
        else:
            # 2. Support chain (≤ max_support per point) — single-threaded path.
            for _skey, _label, _pmode, _arg, _is_pin in _dim_specs:
                if compact_non_point and _spec_gate.get(_skey, _label) != "Point":
                    continue
                _inst = (
                    (lambda t, lbl=_label, pr=_skey[2]: _for_pin(t, lbl, pr))
                    if _is_pin
                    else (lambda t, lbl=_label: _for_label(t, lbl))
                )
                _fn = _fetch_pin_query if _is_pin else _fetch_query
                _seen = {}
                _rank = {}
                for _leg, _template, _operator in (
                        ("OPERATOR", _SUPPORT_OP_CYPHER, True),
                        ("DIRECT", _SUPPORT_DIRECT_CYPHER, False)):
                    _seen_snap = {pid: dict(m) for pid, m in _seen.items()}
                    _rank_snap = dict(_rank)
                    try:
                        _assemble_supports(
                            _fn(_inst(_template), _arg),
                            blocks,
                            operator_leg=_operator,
                            seen=_seen,
                            rank=_rank,
                            visible_ids=vis,
                            hidden_ids=hidden_incident_ids,
                        )
                    except Exception as e:  # noqa: BLE001, RUF100 — fail-open per leg
                        _seen.clear()
                        _seen.update(_seen_snap)
                        _rank.clear()
                        _rank.update(_rank_snap)
                        logger.warning(
                            "W4 support-chain %s leg failed for %s: %s",
                            _leg, _label, e)
            # 3. NAND conflicts (≤ max_conflicts) — NANDer-only query.
            for _skey, _label, _pmode, _arg, _is_pin in _dim_specs:
                _inst = (
                    (lambda t, lbl=_label, pr=_skey[2]: _for_pin(t, lbl, pr))
                    if _is_pin
                    else (lambda t, lbl=_label: _for_label(t, lbl))
                )
                _fn = _fetch_pin_query if _is_pin else _fetch_query
                try:
                    _assemble_conflicts(
                        _fn(_inst(_CONFLICTS_CYPHER), _arg),
                        blocks,
                        visible_ids=vis,
                        hidden_ids=hidden_incident_ids,
                    )
                except Exception as e:  # noqa: BLE001, RUF100 — fail-open per label
                    logger.warning("W4 conflict read failed for %s: %s", _label, e)
            # 4. Supersession view — persisted flat state projection.
            if _ss_point_ids:
                try:
                    _assemble_supersession(
                        blocks,
                        fetch_point_epistemic_state(
                            g,
                            _ss_point_ids,
                            visible_ids=vis,
                            node_pins=_resolved_pin_map or None,
                        ),
                        visible_ids=vis,
                    )
                except Exception as e:  # noqa: BLE001, RUF100
                    logger.warning("W4 supersession read failed: %s", e)
            # 5. Tradeoffs — decision points only (≥ 2 alternatives).
            for _skey, _label, _pmode, _arg, _is_pin in _dim_specs:
                if compact_non_point and _spec_gate.get(_skey, _label) not in ("Point", "Event"):
                    continue
                _inst = (
                    (lambda t, lbl=_label, pr=_skey[2]: _for_pin(t, lbl, pr))
                    if _is_pin
                    else (lambda t, lbl=_label: _for_label(t, lbl))
                )
                _fn = _fetch_pin_query if _is_pin else _fetch_query
                try:
                    _assemble_tradeoffs(
                        _fn(_inst(_TRADEOFFS_CYPHER), _arg),
                        blocks,
                        visible_ids=vis,
                    )
                except Exception as e:  # noqa: BLE001, RUF100 — fail-open per label
                    logger.warning("W4 tradeoff read failed for %s: %s", _label, e)
            # 6. Assessments — the derived judgement that decides the belief.
            for _skey, _label, _pmode, _arg, _is_pin in _dim_specs:
                if compact_non_point and _spec_gate.get(_skey, _label) not in ("Point", "Object"):
                    continue
                _inst = (
                    (lambda t, lbl=_label, pr=_skey[2]: _for_pin(t, lbl, pr))
                    if _is_pin
                    else (lambda t, lbl=_label: _for_label(t, lbl))
                )
                _fn = _fetch_pin_query if _is_pin else _fetch_query
                try:
                    _assemble_assessments(
                        _fn(_inst(_ASSESSMENTS_CYPHER), _arg),
                        blocks,
                        visible_ids=vis,
                        hidden_ids=hidden_incident_ids,
                    )
                except Exception as e:  # noqa: BLE001, RUF100 — fail-open per label
                    logger.warning("W4 assessment read failed for %s: %s",
                                   _label, e)
        # 7. Visibility gating (#16596) + pure projections (no extra reads
        #    when unfiltered): conflicts + dig_deeper.
        if vis is not None and existing_ids:
            hidden_incident_ids |= claims_with_hidden_incident_edges(
                g,
                list(existing_ids),
                vis,
                labels=_resolved_labels,
                node_pins=_resolved_pin_map or None,
            )
            _apply_ep_visibility_gate(
                blocks, visible_ids=vis, hidden_ids=hidden_incident_ids,
            )
        _materialize_conflicts(blocks)
        _assemble_dig_deeper(blocks)
    except Exception as e:  # noqa: BLE001, RUF100 — whole-assembly fail-open
        logger.warning("W4 why-block assembly failed: %s", e)
        return {}
    out: dict[str, dict] = {}
    for pid, block in blocks.items():
        if pid not in existing_ids:
            # Not an existing epistemic node (e.g. an Event/Subject ULID that a
            # raw-row regex happened to match) — never fabricate a block.
            continue
        block = dict(block)
        block["point_id"] = pid
        if "support_chain" not in block:
            block["support_chain"] = []
        out[pid] = block
    return out


# ── Enriched-item projection (§3.1.1 / §6.1 — search/recall surfaces) ─────

def _contested_from_item(
    item: dict,
    block: dict | None,
    *,
    visibility_filtered: bool = False,
) -> bool:
    """Derive the item's contestation signal: opposing-evidence ``conflict``
    (ONTOLOGY v3.47 P16) takes precedence when present on either the item or
    its canonical block; otherwise fall back to ``item["ep"]`` / ``block["ep"]``.
    Tolerant coercion: non-numeric values never raise into the recall turn."""
    ep = item.get("ep")
    block_ep = block.get("ep") if isinstance(block, dict) else None
    effective_vis_filtered = visibility_filtered or (
        isinstance(block_ep, dict)
        and bool(block_ep.get("has_ep"))
        and "variance" not in block_ep
    )
    if effective_vis_filtered and isinstance(block_ep, dict):
        return bool(block_ep.get("contested"))
    if isinstance(ep, dict):
        if ep.get("conflict") is not None:
            c = numeric_operand(ep.get("conflict"))
            if c is not None:
                return c >= CONTESTED_CONFLICT_THRESHOLD
        if isinstance(block_ep, dict) and block_ep.get("conflict") is not None:
            return bool(block_ep.get("contested"))
        if ep.get("contested"):
            return True
        if ep.get("has_ep"):
            variance = numeric_operand(ep.get("variance")) or 0.0
            if variance > CONTESTED_VARIANCE_THRESHOLD:
                return True
    if isinstance(block_ep, dict):
        return bool(block_ep.get("contested"))
    return False


_UNFILTERED_EP_REDACT_KEYS: frozenset[str] = frozenset({
    "variance",
    "conflict",
    "ep_conflict",
    "alpha",
    "beta",
    "effective_n",
    "posterior_alpha",
    "posterior_beta",
    "ep_alpha",
    "ep_beta",
    "ep_support_pressure",
    "ep_attack_pressure",
    "evidence",
    "contention",
})


def _redact_unfiltered_item_for_visibility(
    item: dict,
    visible_ids: frozenset[str] | None = None,
) -> dict:
    """Fail-closed strip of unfiltered EP side-channel fields from *item*
    under an active visibility scope (W4-disabled, missing-block, degraded
    paths, AND the clean baseline for visibility-filtered ``project_item``
    projection).

    Retains the shared ``confidence_mean`` per the locked shared-EP model
    while neutralizing ``contested`` and removing variance/conflict/evidence/
    pressure/accumulator operands so hidden-edge-derived signals can never
    pass through untouched (#16596).
    """
    drop_props = INTERNAL_EP_PRESSURE_PROPS | INTERNAL_EP_VISIBILITY_PROPS
    out = {k: v for k, v in item.items() if k not in drop_props}
    item_ep = out.get("ep")
    if isinstance(item_ep, dict):
        ep_copy = {
            k: v for k, v in item_ep.items()
            if k not in _UNFILTERED_EP_REDACT_KEYS
        }
        if "contested" in ep_copy:
            ep_copy["contested"] = False
        if ep_copy.get("ep_state") == "contested":
            ep_copy.pop("ep_state", None)
        out["ep"] = ep_copy
    if isinstance(out.get("warnings"), list):
        kept_warnings = [w for w in out["warnings"] if w != "contested"]
        if kept_warnings:
            out["warnings"] = kept_warnings
        else:
            out.pop("warnings", None)
    for _w4_key in (
        "why",
        "conflicts",
        "supersession",
        "assessment",
        "tradeoffs",
        "dig_deeper",
    ):
        out.pop(_w4_key, None)
    if visible_ids is not None:
        if (
            isinstance(out.get("superseded_by"), dict)
            and not is_id_visible(out["superseded_by"].get("id"), visible_ids)
        ) or (
            isinstance(out.get("superseded_by"), str)
            and not is_id_visible(out["superseded_by"], visible_ids)
        ):
            out.pop("superseded_by", None)
        if isinstance(out.get("supersedes"), list):
            out["supersedes"] = [
                s for s in out["supersedes"]
                if (
                    (isinstance(s, dict) and is_id_visible(s.get("id"), visible_ids))
                    or (isinstance(s, str) and is_id_visible(s, visible_ids))
                )
            ]
    else:
        # Fail-closed when invoked without a concrete visible_ids set (e.g.
        # direct ``project_item(..., visibility_filtered=True)``): drop flat
        # unfiltered supersession pointers unless the filtered block authorizes
        # them below.
        out.pop("superseded_by", None)
        if "supersedes" in out:
            out["supersedes"] = []
    return out


def enrich_items(
    proj,
    items: list[dict],
    *,
    visible_ids: set[str] | frozenset[str] | None = None,
) -> list[dict]:
    """Add the W4 additive keys to SearchResult-style item dicts.

    The items' own ``ep`` (already computed by the search path) stays
    canonical — only the NEW keys are added. ``warnings`` is inserted
    TOP-OF-ITEM (after ``content`` — flag-first, UXD 3); the W4 keys are
    appended at the tail in contract order (why → conflicts → supersession
    → assessment → tradeoffs → dig_deeper). Fail-open when unfiltered
    (``visible_ids is None``): any assembly error returns the items unchanged
    (never breaks the recall turn). Fail-closed under an active visibility
    scope: unfiltered ``ep`` side-channels are stripped on W4-disabled,
    missing-block, and degraded paths (#16596).
    """
    if not items:
        return items
    vis = resolve_visible_ids(visible_ids)
    if vis is not None:
        # #16596 F2: fail-closed drop hidden items under an active visibility
        # scope before enrichment so hidden items can never pass through
        # unchanged when block assembly skips them or degrades. Preserve
        # id-less synthesized rows (e.g. assembly._assemble_connected) so only
        # items carrying a hidden id are dropped.
        items = [
            i for i in items
            if not i.get("id") or is_id_visible(i.get("id"), vis)
        ]
        if not items:
            return []
    if not w4_enrichment_enabled():
        if vis is not None:
            return [_redact_unfiltered_item_for_visibility(i, vis) for i in items]
        return items
    try:
        ids = [i["id"] for i in items if i.get("id")]
        if not ids:
            blocks = {}
        else:
            blocks = (
                assemble_why_blocks(proj, ids, visible_ids=vis)
                if vis is not None
                else assemble_why_blocks(proj, ids)
            )
    except Exception as e:  # noqa: BLE001, RUF100
        logger.warning("W4 enrichment failed: %s", e)
        if vis is not None:
            return [_redact_unfiltered_item_for_visibility(i, vis) for i in items]
        return items
    out: list[dict] = []
    try:
        for item in items:
            pid = item.get("id")
            if vis is not None and pid and not is_id_visible(pid, vis):
                continue
            block = blocks.get(pid) if pid else None
            if block is None:
                if vis is not None:
                    out.append(_redact_unfiltered_item_for_visibility(item, vis))
                else:
                    out.append(item)
                continue
            out.append(
                project_item(
                    item, block, visibility_filtered=True, visible_ids=vis,
                )
                if vis is not None
                else project_item(item, block)
            )
    except Exception as e:  # noqa: BLE001, RUF100 — projection fail-open
        # A projection error (e.g. a non-float-coercible ep.variance on a
        # rogue item) must never break the recall turn — degrade to "no
        # enrichment keys" for the whole batch, byte-identical to flag-off.
        logger.warning("W4 projection failed: %s", e)
        if vis is not None:
            return [_redact_unfiltered_item_for_visibility(i, vis) for i in items]
        return items
    return out


def project_item(
    item: dict,
    block: dict,
    *,
    visibility_filtered: bool = False,
    visible_ids: set[str] | frozenset[str] | None = None,
) -> dict:
    """Project one canonical why-block onto an item dict (§3.1.1 shape).

    Pure dict projection (no graph reads). Emits ONLY the additive keys,
    per the empty/null/absent conventions:
      - ``warnings: ["contested"]`` — contested items only, TOP-OF-ITEM;
      - ``why: {support_chain}`` — when the block carries supports (an
        empty support_chain is an empty collection — no why marker,
        normally not a degradation; ⛔ but see ``assemble_why_blocks``'
        graded fail-open: a support read that FAILED for that label also
        leaves it empty, and the wire cannot currently tell the two
        apart);
      - ``conflicts`` — contested OR ≥ 1 active NAND; absent otherwise
        (an uncontested point carries no conflict noise);
      - ``supersession`` — the §3.1.4 VIEW ({line, successor_label} — the
        flat status/superseded_by/supersedes keys stay canonical);
      - ``assessment`` — #11928: the derived judgement(s) that decide this
        belief, with the reading, the target and the comparison; present only
        when one is wired, because "not judged by the loop" is a different
        fact from "judged and unknown";
      - ``tradeoffs`` — decision points only;
      - ``dig_deeper`` — when ≥ 1 pointer exists.
    """
    vis = resolve_visible_ids(visible_ids)
    block_ep = (block or {}).get("ep")
    effective_vis_filtered = (
        visibility_filtered
        or (vis is not None)
        or (
            isinstance(block_ep, dict)
            and bool(block_ep.get("has_ep"))
            and "variance" not in block_ep
        )
    )
    # #16596 F2: scrub caller-supplied unfiltered warnings/conflicts/EP
    # accumulators/supersession BEFORE projecting the visibility-filtered
    # block so stale unfiltered ``warnings: ["contested"]`` or ``conflicts``
    # can never survive when the filtered block has no visible conflicts.
    base_item = (
        _redact_unfiltered_item_for_visibility(item, vis)
        if effective_vis_filtered
        else item
    )
    out = dict(base_item)
    contested = _contested_from_item(
        base_item, block, visibility_filtered=effective_vis_filtered,
    )
    if contested:
        # TOP-OF-ITEM (flag-first, UXD 3): warnings rides directly after
        # content, before point_kind — a top-down parser sees the dispute
        # first. id/content keep their canonical leading positions.
        out = {}
        if "id" in base_item:
            out["id"] = base_item["id"]
        if "content" in base_item:
            out["content"] = base_item["content"]
        existing_warnings = (
            [w for w in base_item["warnings"] if w != "contested"]
            if isinstance(base_item.get("warnings"), list)
            else []
        )
        out["warnings"] = ["contested", *existing_warnings]
        for k, v in base_item.items():
            if k in ("id", "content", "warnings"):
                continue
            out[k] = v
    # §3.1.4 "top-level ep is canonical": the flag-ON enriched item's ep
    # must be the CANONICAL posterior mean α/(α+β) over the persisted
    # posterior_alpha/ep_alpha coalesce. Post-#2206 annotate_ep_batch
    # computes the identical number (same coalesce + 4dp rounding), so this
    # override is a defensive no-op when both reads agree — retained so an
    # item whose ep came from a legacy/edge-ratio source still projects the
    # canonical belief. Applied AFTER the contested rebuild (which re-copies
    # from base_item). Copy-then-override — never mutate the caller's dict (out
    # is a shallow copy, ep would alias base_item["ep"]). Cross-surface
    # consistency: ask/analyze/search report the same belief number for the
    # same point.
    item_ep = base_item.get("ep")
    if (
        isinstance(item_ep, dict)
        and isinstance(block_ep, dict)
        and (block_ep.get("has_ep") or effective_vis_filtered)
    ):
        ep_copy = dict(item_ep)
        if block_ep.get("has_ep"):
            ep_copy["confidence_mean"] = block_ep["confidence_mean"]
        if effective_vis_filtered:
            ep_copy["contested"] = bool(block_ep.get("contested"))
            if "variance" in block_ep:
                ep_copy["variance"] = block_ep["variance"]
            if "conflict" in block_ep:
                ep_copy["conflict"] = block_ep["conflict"]
        ep_copy.pop("ep_support_pressure", None)
        ep_copy.pop("ep_attack_pressure", None)
        out["ep"] = ep_copy
    if block.get("support_chain"):
        out["why"] = {"support_chain": block["support_chain"]}
    if (block.get("conflicts") or {}).get("nands") or contested:
        out["conflicts"] = {
            "contested": contested,
            "nands": (block.get("conflicts") or {}).get("nands") or [],
        }
    ss = block.get("supersession") or {}
    # §3.1.4: the view is a projection of the FLAT canonical keys. When the
    # block's state-fetch degraded (no supersession data on the block), fall
    # back to the item's OWN flat status/superseded_by — NEVER fabricate a
    # "live" line for a point whose flat status is terminal (a superseded
    # predecessor reads superseded even on a degraded read; absent = not
    # computed is honest, a false "live" is a wrong-side degradation).
    successor_label = ss.get("successor_label")
    if (
        successor_label is None
        and not ss.get("superseded_by")
        and not effective_vis_filtered
    ):
        flat_sb = item.get("superseded_by")
        if isinstance(flat_sb, dict) and flat_sb.get("id"):
            successor_label = (
                _snippet(flat_sb.get("content_snippet") or "")
                or flat_sb["id"])
    # ⛔ #11928 review round 6: `line` is rendered by the ONE rule for a status
    # (`live.status_as_reported`), not by a "live" default. The block omits
    # `supersession` for a NON-Point anchor by design (the read is Point-only,
    # #11824), so the projection's fallback is what a goal `:Object` / reading
    # `:Event` gets — and the old blanket `or "live"` put a POINT-LANE lifecycle
    # word on an `:Event`, whose layer carries no `status` family at all (it has
    # no lifecycle, #13100; the #6976 conflation). An ABSENT status still
    # reads `live` on the status-carrying layers, which is the recorded rule and
    # is why an `:Object` keeps the word.
    out["supersession"] = {
        "line": ss.get("status") or item.get("status") or status_as_reported(
            None, label=_entity_label(item)),
        "successor_label": successor_label,
    }
    if effective_vis_filtered and "supersession" in block:
        vis_sb_id = (
            ss["superseded_by"].get("point_id")
            if isinstance(ss.get("superseded_by"), dict)
            else None
        )
        if vis_sb_id is None:
            out.pop("superseded_by", None)
        elif vis is None:
            raw_sb = item.get("superseded_by")
            if (
                (isinstance(raw_sb, dict) and raw_sb.get("id") == vis_sb_id)
                or (isinstance(raw_sb, str) and raw_sb == vis_sb_id)
            ):
                out["superseded_by"] = raw_sb
        vis_pred_ids = {
            s["point_id"] for s in (ss.get("supersedes") or [])
            if isinstance(s, dict) and s.get("point_id")
        }
        if vis is None and isinstance(item.get("supersedes"), list):
            out["supersedes"] = [
                s for s in item["supersedes"]
                if (
                    (isinstance(s, dict) and s.get("id") in vis_pred_ids)
                    or (isinstance(s, str) and s in vis_pred_ids)
                )
            ]
        elif isinstance(out.get("supersedes"), list):
            out["supersedes"] = [
                s for s in out["supersedes"]
                if (
                    (isinstance(s, dict) and s.get("id") in vis_pred_ids)
                    or (isinstance(s, str) and s in vis_pred_ids)
                )
            ]
    if block.get("assessment"):
        out["assessment"] = block["assessment"]
    if block.get("tradeoffs"):
        out["tradeoffs"] = block["tradeoffs"]
    if block.get("dig_deeper"):
        out["dig_deeper"] = block["dig_deeper"]
    return out


def item_to_why_entry(item: dict) -> dict | None:
    """Project an enriched item back to the canonical §3.1.4 why entry.

    Used by the ask lane (its pool hits flow through the search-path
    enrichment) — zero extra graph reads. Returns None when the item was
    not enriched (no W4 data).
    """
    if "why" not in item and "conflicts" not in item and \
            "dig_deeper" not in item and "tradeoffs" not in item and \
            "assessment" not in item:
        return None
    why = item.get("why") or {}
    entry: dict = {
        "point_id": item.get("id"),
        "support_chain": why.get("support_chain") or [],
    }
    ep = item.get("ep")
    if isinstance(ep, dict):
        # #11702: `None` passes through as `None` — the `0.0` defaults read as
        # "maximum disbelief" for a claim nothing measured, and they are the
        # same coercion this change removed from `why_snapshot`. The state NAME
        # rides along too: without it a consumer cannot tell a `None` value
        # from an absent belief (the §6.3 contract is value + state, always).
        entry["ep"] = {
            "confidence_mean": ep.get("confidence_mean"),
            "contested": bool(ep.get("contested", False)),
            "ep_state": ep.get("ep_state"),
            "has_ep": bool(ep.get("has_ep", False)),
            # #3276: carry the explicit measurement state through the
            # projection (a pre-#3276 item with only has_ep stays honest:
            # measured mirrors has_ep, baseline defaults False).
            "measured": bool(ep.get("measured", ep.get("has_ep", False))),
            "baseline": bool(ep.get("baseline", False)),
        }
        if "variance" in ep and ep.get("variance") is not None:
            entry["ep"]["variance"] = ep.get("variance")
        if "conflict" in ep and ep.get("conflict") is not None:
            entry["ep"]["conflict"] = ep.get("conflict")
    if "conflicts" in item:
        entry["conflicts"] = item["conflicts"]
    # Canonical supersession from the item's flat canonical keys + view.
    # ⛔ #11928 review round 6: the `status` follows the ONE rendering rule
    # (`live.status_as_reported`) with the item's own label, exactly as
    # `project_item` does — an absent status reads `live` on every status-carrying
    # layer, `:Event` INCLUDED since #15147; `''` means "no status family at all".
    superseded_by = item.get("superseded_by")
    entry["supersession"] = {
        "status": item.get("status") or status_as_reported(
            None, label=_entity_label(item)),
        "superseded_by": (
            {"point_id": superseded_by["id"],
             "content_snippet": _snippet(superseded_by.get("content_snippet") or "")}
            if isinstance(superseded_by, dict) and superseded_by.get("id")
            else None
        ),
        "supersedes": [
            {"point_id": s["id"],
             "content_snippet": _snippet(s.get("content_snippet") or "")}
            for s in (item.get("supersedes") or [])
            if isinstance(s, dict) and s.get("id")
        ],
        "successor_label": (item.get("supersession") or {}).get("successor_label"),
    }
    if "assessment" in item:
        entry["assessment"] = item["assessment"]
    if "tradeoffs" in item:
        entry["tradeoffs"] = item["tradeoffs"]
    if "dig_deeper" in item:
        entry["dig_deeper"] = item["dig_deeper"]
    return entry


# ── Analyze-surface helpers (point ids inside raw rows) ───────────────────

# ULID ids ("<timestamp-hex>-<uuid12>") and deterministic pt_<hash> ids (commit
# endpoint). Conservative: a cell that doesn't match is ignored; a match that is
# not an existing EPISTEMIC node produces no block (the anchor admits all four
# labels since #11928 — but still keyed on `id`, see the block note's residual).
_POINT_ID_RE = re.compile(r"^(?:[0-9a-f]{10,16}-[0-9a-f]{12}|pt_[0-9a-f]+)$")


def point_ids_in_raw(raw_rows: list[list[str]]) -> list[str]:
    """Extract candidate epistemic ids from analyze()'s raw rows (row cells).

    The analyze patterns return point ids as the first column (and the
    paired id at column 3 for pair patterns); scanning every cell is
    robust to future patterns. Unmatched cells are ignored.
    """
    seen: list[str] = []
    for row in raw_rows or []:
        for cell in row:
            if isinstance(cell, str) and _POINT_ID_RE.match(cell) and cell not in seen:
                seen.append(cell)
    return seen


#: Depth bound for :func:`point_ids_in_payload` — the event payloads the
#: ``:GraphEvent`` store carries are 1-2 levels deep (``{id}``,
#: ``{id, op_type, source_id, target_ids[]}``); the bound is what keeps a
#: pathological/attacker-shaped payload from becoming a deep walk.
PAYLOAD_MAX_DEPTH = 4


def point_ids_in_payload(payload: object, *,
                         max_depth: int = PAYLOAD_MAX_DEPTH) -> list[str]:
    """Extract the Point ids a durable event payload references, in order.

    The #2081 delivery path has to answer "which points does this event
    touch?" for a payload it does NOT shape: ``PointAdded`` carries
    ``{id}``, ``OperatorAdded`` carries ``{id, source_id, target_ids[]}``,
    the promote/dedupe types carry a candidate id, and future producers may
    nest. Scanning every string cell against the SAME conservative id
    grammar :func:`point_ids_in_raw` uses (one regex, one home) is robust to
    that; a cell that is not id-shaped is ignored, and a match that is not a
    real Point node produces no block (the caller's existence anchor).

    Order is first-appearance, de-duplicated — deterministic for a given
    payload, which is what makes the pushed ``why`` list deterministic. The
    ``set``/``frozenset`` branch is walked in SORTED order for exactly that
    reason: a set's iteration order varies across processes (``PYTHONHASHSEED``),
    so an unsorted walk would push the same event's ``why`` list in a different
    order on a different worker (#8099 review F3 sub-note).
    """
    seen: list[str] = []

    def walk(value: object, depth: int) -> None:
        if depth > max_depth:
            return
        if isinstance(value, str):
            if _POINT_ID_RE.match(value) and value not in seen:
                seen.append(value)
        elif isinstance(value, dict):
            for cell in value.values():
                walk(cell, depth + 1)
        elif isinstance(value, (set, frozenset)):
            # Sorted by rendered form: elements need not be mutually orderable
            # (a set can hold a str and a dict), so the key is the type name
            # plus repr, which is total and stable within a process.
            for cell in sorted(value, key=lambda c: (type(c).__name__, repr(c))):
                walk(cell, depth + 1)
        elif isinstance(value, (list, tuple)):
            for cell in value:
                walk(cell, depth + 1)

    walk(payload, 0)
    return seen
