"""Edge creation and linking methods for FalkorProjection."""
from __future__ import annotations

import json
import logging
import weakref
from collections.abc import Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone
from operator import methodcaller
from typing import Any
from uuid import uuid4

from tortoise.entity_identity import display_holder_ids, record_non_folded
from tortoise.live import epistemic_disjunction

# #5048: the ONE home for the two mitigation predicates, shared with
# `_upsert_point_props` in this package (imported before this module by
# `projection/__init__.py`): the identity rule, and the separate requirement
# that the record carries a strength a live writer could have written. See
# their docstrings for why the polarity is ``is False`` and why presence of the
# strength is not enough.
from tortoise.projection.entities import (
    _resolve_source_stub,
    has_usable_mitigation_strength,
    is_non_operator_payload,
)
from tortoise.record_projection import JOURNAL_ENVELOPE_KEYS
from tortoise.source_identity import (
    SourceKey,
    resolve_source,
    resolve_source_key,
)

logger = logging.getLogger(__name__)


@dataclass
class _LinkCheckpoint:
    """Only the scoped worker write may attach its recovery record."""

    projection: Any
    key: str
    owner: str
    data: dict[str, Any]

    def matches(self, projection: Any, src: str, dst: str) -> bool:
        return (self.projection is projection and self.data["from_id"] == src
                and self.data["to_id"] == dst)

    def on_create(self, predicate: str, params: dict[str, Any], src_label: str, tgt_label: str) -> tuple[str, str]:
        # A match, including a concurrent human write, confers no authorship.
        self.data.update(edge_type=predicate, src_label=src_label, tgt_label=tgt_label)
        params |= {"key": self.key, "owner": self.owner, "data": json.dumps(self.data)}
        return ("MATCH (w:ConsolidationWatermark {id:$key, owner:$owner}) ",
                "ON CREATE SET w.progressJson=$data, w.attempt=$owner, r.batch_id=$owner "
                "WITH r WHERE r.batch_id=$owner ")

    def verify_owner(self) -> None:
        """A suspended writer may have lost its reservation since saving the intent."""
        if not self.projection.g.ro_query(
            "MATCH (w:ConsolidationWatermark {id:$key, owner:$owner}) "
            "RETURN w.id",
            params={"key": self.key, "owner": self.owner},
        ).result_set:
            raise RuntimeError("link reservation expired")

    def save_intent(self, **payload: Any) -> None:
        from tortoise.projection_eviction import _graph_query

        self.data.update(payload)
        result = _graph_query(
            self.projection.g,
            "MATCH (w:ConsolidationWatermark {id:$key, owner:$owner}) "
            "SET w.progressJson=$data, w.attempt=$owner, w.expiresAt=timestamp()+300000 RETURN w.id",
            {"key": self.key, "owner": self.owner, "data": json.dumps(self.data)},
        )
        if not result.result_set:
            raise RuntimeError("link reservation lost")


_link_checkpoint: ContextVar[_LinkCheckpoint | None] = ContextVar("link_checkpoint", default=None)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()  # noqa: UP017


# ── #2489 structural-edge transfer parity: shared rel→(label,key) resolver ──
# ONE home for the key map supersede_point 2b EMISSION (sdk.py), the pass-2b
# DirectEdgeRepoint structural REPLAY branch (projection/__init__.py), and the
# resurrection-DELETE leg. Two divergent copies would drift: _create_about_edges'
# auto-detect (Subject-first order) cannot mint a specific aboutObject/
# aboutEvent/aboutDocument edge for an absent node (it would attach the
# descriptor's rel to a wrong-label node), so replay resolution is LABEL-SCOPED
# and never auto-detects.

# Snapshot-derivable structural rel set — the rels supersede's 2b transfer
# journals as DirectEdgeRepoint descriptors because rebuild pass-2 re-creates
# them at the OLD point from its immutable snapshot (extractedFrom prop +
# aboutEntities list -> _upsert_point_edges / entities.py). They are the edges
# whose resurrection the replay delete-leg must clean. aboutSource,
# aboutAction (Action dissolved in Ontology v3.0) and wasDerivedFrom are NOT
# derivable — never snapshot-recreated, never resurrect at old. ⛔ Membership is
# NOT the same question as "does 2b journal a descriptor for it": `aboutAction`
# and `wasDerivedFrom` DO carry one since #9836, as the ID-ADDRESSED family
# (`ID_ADDRESSED_STRUCTURAL_RELS` below — the target is keyed by its own
# IDENTITY property, `ID_ADDRESSED_TARGET_ADDRESSING`: `id`, or `eventId` for an
# `Event` — never by a natural key). A rel added here is one pass-2 RE-CREATES at
# old; the
# two properties are independent, and conflating them is what left that family
# moved-but-unjournalled.
DERIVABLE_STRUCTURAL_RELS = frozenset({
    'aboutSubject', 'aboutObject', 'aboutEvent', 'aboutPoint',
    'aboutDocument', 'extractedFrom',
})

#: The per-edge attributes a supersede TRANSFER carries — one definition, read
#: by every writer and replay leg that moves an edge, so they cannot drift.
#:
#: The consumers, all reading THIS tuple (#10139 named the structural half;
#: before it the same five keys were also spelled out as literal tuples at each
#: emission and replay site, which is the drift class this constant removes):
#:
#:   * ``sdk.supersede_point`` 2a-DIRECT descriptor emission (live read-back);
#:   * ``sdk.supersede_point`` 2a-DIRECT live carry (``_keep``);
#:   * ``sdk.supersede_point`` structural 2b descriptor emission;
#:   * ``projection._rebuild_all_replay`` — the 2a-DIRECT fold and the structural
#:     (pass-2b ``DirectEdgeRepoint``) fold, i.e. the ONE place the values are
#:     re-applied post-rebuild.
#:
#: A whitelist spelled separately on each side is how a carried value becomes a
#: dropped one: the structural replay re-created the edge BARE while the live
#: transfer carried `confidence` (#10139), and nothing in the code said the two
#: lists were meant to be the same list. Named `DIRECT_EDGE_ATTR_KEYS` rather
#: than `STRUCTURAL_…` because the 2a-DIRECT legs carry it too — the tuple is
#: the graph's edge-attribute vocabulary, not a structural-only one.
#:
#: ⛔ ``source_version`` is deliberately NOT a member, on either side. It is the
#: RECORD column name (``RelationUpsert.attrs``), while the graph writes this
#: anchor as ``sourceVersion`` (``_anchor_on_create`` below) — nothing writes
#: ``r.source_version``, so the entry could never match and would only imply a
#: carry that never happens. It is also the one key the record contract forbids
#: re-applying on a re-link ("a re-link must not ADVANCE a recorded version").
#: ⚠️ CONSEQUENCE, stated rather than implied: ``extractedFrom``'s
#: ``sourceVersion`` anchor is dropped by a supersede transfer AND by its
#: replay. That is a separate, pre-existing loss; this vocabulary does not own
#: it and must not appear to.
DIRECT_EDGE_ATTR_KEYS: tuple[str, ...] = (
    'direction', 'confidence', 'weight', 'label', 'batch_id',
)

# rel -> entity label of the structural TARGET (label-scoped resolution). The
# source side of a supersede transfer is always a Point. Public — sdk.py's 2b
# emission and the projection replay both import it (no duplicate key map).
STRUCTURAL_REL_LABELS = {
    'aboutSubject': 'Subject',
    'aboutObject': 'Object',
    'aboutEvent': 'Event',
    'aboutPoint': 'Point',
    # D10 (ONTOLOGY v3.15 §4.4): a document is a :Source, not a graph node.
    # The label and the replay key MUST move together (below) — a retargeted
    # label with the old key resolves to nothing and silently mis-points the
    # rebuilt edge. aboutDocument is NOT collapsed into aboutSource: it stays
    # in DERIVABLE_STRUCTURAL_RELS (above) and aboutSource stays out.
    'aboutDocument': 'Source',
    'extractedFrom': 'Source',
}
# ⛔ `consideredIn` (#15147 S4) is deliberately NOT a row here, and this is a
# decision rather than an omission. This map is `rel -> ONE label addressed by
# that label's NATURAL key` — `stub_key` reads it to emit a supersede
# `DirectEdgeRepoint`, and the name/handle about-seam reads it to scope a
# resolution. `consideredIn` is written by `create_edge` (id/eventId-addressed)
# and is carried by a `DirectEdgeCreated` descriptor whose label the producer
# OBSERVED (`_record_structural_edge`), so replay resolves its endpoints through
# the fold's `EPISTEMIC_LABELS` id sweep — `RECORD_ADDRESSABLE_EDGE_LABELS` — and
# never through this map. A row here would claim a natural-key resolution and a
# supersede transfer that do not exist for it: it is not in
# `SUPERSEDE_STRUCTURAL_RELS`, so no repoint descriptor is ever emitted. The
# target label it does have (`:Event`) is a property of the writer, not of this
# vocabulary.

#: The about* rels an ``EventRecorded`` record may carry replay links for
#: (#8398). A subset of ``STRUCTURAL_REL_LABELS`` — ``extractedFrom`` is not an
#: about* prop a caller can set on ``create_event``.
_ABOUT_REPLAY_RELS = frozenset({
    'aboutSubject', 'aboutObject', 'aboutEvent', 'aboutPoint', 'aboutDocument',
})

#: The labels a structural target may carry — the values of
#: ``STRUCTURAL_REL_LABELS`` as a SET. A journaled ``target_label`` is checked
#: against it before it reaches ``resolve_structural_target``, which raises
#: (deliberately: the label is interpolated into query text) and would abort a
#: post-wipe replay.
_STRUCTURAL_LABEL_SET = frozenset(STRUCTURAL_REL_LABELS.values())


def stub_key(rel: str, target: dict):
    """Extract the replayable (label, key) for a structural edge's target node.

    ``target`` is the target node's property dict (the 2b SELECT returns
    ``properties(target)``). Descriptors address targets by ``id`` first, falling back to
    legacy natural keys (``url`` for Sources, ``eventId``/``name`` for Events,
    ``name`` for Subject/Object/Point) only when ``id`` is absent. Returns None
    for a rel outside the derivable set or an unresolvable empty/non-str key.

    ⚠️ DISCLOSED CONSEQUENCE of preferring ``id``, for a target that is ABSENT at
    replay (#16019 review, P3): the key handed to ``_mint_subject_stub`` is the
    target's canonical ``id``, so the replay-time ``:Subject`` stub is
    ``{id:<id>, name:<id>, canonical_name:<folded id>}`` where the pre-#15736
    key was the display ``name`` (which gave that stub a human name). The name is
    not recoverable from the descriptor — it was never in it — and the ``id`` is
    what makes the descriptor rename-proof, so the trade is taken deliberately
    and stated here rather than silently changed. It is reachable only where the
    target is missing while its descriptor survives (an unjournaled producer, a
    truncated creation line, or a hard delete folded before pass-2b).
    """
    label = STRUCTURAL_REL_LABELS.get(rel)
    if label is None:
        return None
    if rel in ('aboutDocument', 'extractedFrom'):
        candidates = (target.get('id'), target.get('url'))
    elif rel == 'aboutEvent':
        candidates = (target.get('id'), target.get('eventId'), target.get('name'))
    else:
        candidates = (target.get('id'), target.get('name'))
    key = next((v for v in candidates if isinstance(v, str) and v), None)
    if key is None:
        return None
    return (label, key)


def id_addressed_target(labels, target: dict):
    """The ``(label, key)`` a repoint descriptor addresses its target by.

    The id-addressed twin of :func:`stub_key` (#9836). ``labels`` is the target
    node's label list (the 2b SELECT's ``labels(target)``) and ``target`` its
    property map; the result is the label the node is filed under on BOTH replay
    routes and the key they address it by — which is :data:`EPISTEMIC_LABEL_ORDER`
    for an epistemic node and ``Source`` (a URL) for a provenance/document node.

    ⛔ ONE identity rule for both routes, and it is the tree's existing one, not
    this helper's invention: the label is chosen in
    :data:`EPISTEMIC_LABEL_ORDER` (Point-first, the fold's own sweep order, so a
    multi-labelled node resolves the same way the 2a-DIRECT transfer resolves it)
    and the key is that label's OWN identity property
    (:data:`ID_ADDRESSED_TARGET_ADDRESSING`) — ``id`` for Point/Subject/Object and
    ``eventId`` for **Event**, which is the property the record already files an
    Event under (``public.event.node_key = event_id``
    ``chk_event_node_key_is_contract_key``, matched by
    ``record_projection._ENTITY_MATCH_COLUMNS['event'] = ('node_key',)``) and the
    property the fold declares as an Event's PRIMARY identity
    (``projection._CANONICAL_ENTITY_ID_PROPS``). The label and the key move
    TOGETHER, exactly as :func:`stub_key`'s docstring warns for the name-keyed
    family.

    ⛔ ``eventId`` RATHER THAN ``id`` FOR EVENT, and this is not a detail. The
    meeting guard (``entities._event_guarded_merge``) MERGEs its SUFFIX branch on
    ``eventId`` while the props it writes keep ``id = <candidate>`` — so two
    distinct Events of one candidate BOTH carry the candidate in ``id``
    (``tortoise/live.py::EPISTEMIC_ID_KEYS`` states the same and forbids using
    the coalesced value as an identity). Keying an Event descriptor on ``id``
    therefore names no identity: the graph's replay finds 2 nodes and refuses,
    and the record's ``node_key`` lookup names the other one. ``eventId`` is what
    makes the two routes single-valued again, and what lets each row of the 2b
    transfer keep its own target.

    ⛔ A ``:Source`` TARGET IS ADDRESSED, BY ITS ``url`` (#9836 review P1). The
    id sweep above is about EPISTEMIC nodes, and an earlier revision of this
    helper refused a Source on the false premise that "not addressable by id"
    meant "not addressable": both routes already resolve a ``:Source`` by url —
    the graph through :func:`resolve_structural_target`'s Source arm (the one
    ``extractedFrom``/``aboutDocument`` use), the record through
    ``public.source.node_key``, which IS a Source's url (`chk_source_node_key_is_
    contract_key`) and is what `relation.tgt_key` holds for a Source target. So a Source target is journalled by the SAME key live's edge
    carries (the node's ``url`` property, observed at the transfer), and the
    addressing is a property of the LABEL (:data:`ID_ADDRESSED_TARGET_ADDRESSING`),
    never of the descriptor.

    Returns ``None`` — the caller must SKIP emission — only when the target is
    neither epistemic (no addressable label, or a label whose identity property
    is missing) NOR a ``:Source`` carrying a usable ``url``. Filing a descriptor
    for such a node would make the record RICHER than the graph, the one
    direction Interface A forbids. Such an edge still dies at rebuild, as it does
    today; it is NOT half-journaled.
    """
    held = {str(label) for label in (labels or ())}
    props = target or {}
    for label in EPISTEMIC_LABEL_ORDER:
        if label in held:
            prop = ID_ADDRESSED_TARGET_ADDRESSING.get(label)
            ident = props.get(prop) if prop is not None else None
            if not isinstance(ident, str) or not ident:
                return None
            return (label, ident)
    if "Source" in held:
        # #15702 slice 2 — addressed by the IMMUTABLE `id`
        # (`ID_ADDRESSED_TARGET_ADDRESSING`). The `url` fallback covers a target
        # a pre-#15735 writer minted without an id; it names the same node.
        ident = (target or {}).get('id') or (target or {}).get('url')
        if not isinstance(ident, str) or not ident:
            return None
        return ("Source", ident)
    return None


def _mint_subject_stub(g, name: str) -> tuple[int, str] | None:
    """MERGE the Subject stub the about-edge Name-CASCADE falls back to.

    ⚠️ **#3590 retired this construction and the retirement was WITHDRAWN —
    this mint stays, and both halves of why are recorded here (#8398).** The
    branch briefly made this helper ``resolve_fold_name(..., mention=True)``,
    i.e. resolve-only, on the argument that "the projection never mints an id"
    (D9). That argument is true for the mint D9 forbids — an OPAQUE id minted
    during a fold, which replay re-mints differently, so ``rebuild != live`` by
    construction. It is FALSE for THIS construction, and applying it here broke
    a shipped contract:

    * ``MERGE (s:Subject {id:$id}) ON CREATE SET s.name=$name`` (with ``id := name``)
      is ID-KEYED AND NAME-DETERMINISTIC: the id is a pure function of the
      legacy stub name, so live and replay produce the byte-identical node. It is
      the construction ``#8398``'s replay contract is written against (#15736).
    * It is the ONLY construction that gives a name no producer registered a
      node at all, and the journal is append-only, so a resolve-only helper
      makes every ``how:"name"`` record already in a journal
      UN-REPLAYABLE (measured: ``replay_about_links`` → ``(0, 1)``, no node;
      ``tests/test_8398_aboutobject_replay.py
      ::test_a_LEGACY_name_link_record_still_replays``). It also contradicts
      ``_count_about_out``'s own documented premise ("``_create_about_edges``
      MINTS a Subject stub when nothing in the graph matches, so for any
      writable value a name link leaves an outgoing edge") and the shipped pins
      that read the stub: ``tests/test_projection.py
      ::test_falkor_subject_stub_resolves_canonical_id`` and
      ``::test_5026_b1_live_aboutdocument_ignores_non_document_source``,
      ``tests/test_pointsuperseded_rebuild.py
      ::test_resolver_stub_mint_equivalence_for_absent_entities``,
      ``tests/test_9079_edge_lane_declared.py`` (this helper IS a declared
      writer) and ``tests/test_cache_projection.py`` (the ``subjectKind`
      literal below).

    What D9 asks of the LIVE path is NOT here, and #3590 D1 (RULED 2026-10-26)
    says it must not be: the SDK's Event door no longer registers the names its
    record mentions (`subject` / `object` / `uses[]` / an unresolved `about*`
    name), because "an unresolvable mention drops its link, records the miss, and
    mints nothing". So for a name nothing registered, this helper IS the mint —
    the fold-side creation #8914 filed as a bug — and it is kept only because
    every `how:"name"` record already in a journal needs it to replay (the
    shipped pins above). Moving it is #8914's work, on both passes at once; it is
    not a producer duty the SDK door can discharge.

    #7369: `name` supplies both `id` (the MERGE key) and `name`, so an
    unwritable one aborts the replay after the wipe. Skip rather than raise.

    ⛔ **#12120 finding 1 (P1): RESOLVE-**OR**-MINT, over the WRITER'S key space.**
    The mint used to be unconditional on the RAW spelling, so a mention of an
    already-registered Subject under a VARIANT spelling ("the owner" beside
    "The Owner") opened a SECOND live carrier carrying the same folded key — and
    from then on ``entity_identity.resolve_or_mint`` refused EVERY spelling of
    that name with a non-exempt ``ambiguous-name``: one mention create-poisoned
    the entity, while ``main`` still succeeded. Every writer resolves on the
    folded union (``name`` · ``canonical_name`` · ``aliases``, raw and folded), so
    this read asks the same question —
    :func:`entity_identity._live_holders_same_entity`, the one definition of
    "which entity does this name land on" — and mints only when NOTHING live
    holds the folded name.

    Returns ``(internal_id, logical_id)`` of the node this call ADDRESSES — the
    existing live holder when there is one, the freshly minted stub when there is
    none — because a fold-only holder does not carry the MENTION'S spelling: a
    caller that re-matched ``{name: $name}`` after the mint would find nothing and
    drop a link live had already wired. ``None`` means nothing was written and
    nothing is addressable: an unwritable name, a folded name held by two or more
    live carriers (minting there would open a THIRD — the refusal is the point),
    or a single id-less legacy holder (stamping an id here would not replay).
    """
    from tortoise.entity_identity import (
        _live_holders_same_entity,
        entity_create_lock,
    )
    from tortoise.projection import _log_identity_skip, _writable_id
    if not _writable_id(name):
        _log_identity_skip("Subject stub", name, "id/name (MERGE key)")
        return None
    # ⛔ THE SAME ``(label, name)`` LOCK THE CREATE DOOR TAKES (#9876 review).
    # Although this stub MERGEs on ``{id:$id}`` with ``id := name`` (#15736),
    # the create door (`entity_identity.resolve_or_mint`) mints an opaque ULID
    # id and MERGEs on that ULID — so the two MERGEs still target disjoint keys
    # unless serialized. Interleaved (stub mint between the create's resolve and
    # its write) they would leave a name with TWO live carriers: one ``:Subject
    # {id:"X", name:"X"}`` (this stub) and one with the minted ULID id.
    # Every later by-name create then refuses `ambiguous-entity-name`, which is
    # NON-exempt, so `rebuild_all` stops over a name this door split.
    #
    # Under the shared lock the two orderings both converge: stub first -> the
    # create's resolve finds the stub as the single live holder and ADOPTS it;
    # create first -> `_live_holders_same_entity` finds that node and skips minting.
    # Reentrant, and the replay callers (`replay_about_links`, create_event's
    # fold) take it harmlessly.
    with entity_create_lock("Subject", name):
        # #12120 finding 1 (P1): the HOLDER probe sits ABOVE the mint, over the
        # folded union (`name` · `canonical_name` · `aliases`, raw and folded) and
        # COLLAPSED onto merged-away survivors — the same question the create door
        # asks. One live holder means this name IS that entity: address it and
        # write nothing.
        holders, _name_props = _live_holders_same_entity(g, "Subject", name)
        if len(holders) > 1:
            # route-then-refuse: neither this stub nor a create may pick a
            # carrier, and minting would open a third under the same folded key.
            logger.warning(
                "projection: the about-edge Subject stub for %r was NOT minted — "
                "the folded name already has %d live carriers %s. Minting here is "
                "what create-poisons a name (#12120 finding 1); resolve that "
                "duplicate through the review queue instead.",
                name, len(holders), display_holder_ids(holders))
            return None
        if holders:
            ident = holders[0]
            if not ident:
                # A live legacy row carrying no id: this helper cannot address it
                # without stamping an id, and an id minted here is not
                # replay-deterministic (D9). Minting BESIDE it is the twin this
                # branch forbids, so neither.
                logger.warning(
                    "projection: the about-edge Subject stub for %r resolved to a "
                    "live id-less holder — NOT minting a twin and not stamping an "
                    "id here (D9: a fold-time mint is not replay-deterministic).",
                    name)
                return None
            rows = g.query(
                "MATCH (s:Subject {id:$id}) RETURN ID(s), s.id LIMIT 2",
                params={"id": str(ident)}).result_set
            if len(rows) != 1:
                logger.warning(
                    "projection: the about-edge Subject stub for %r resolved to "
                    "carrier %r, which %s — not addressing it.", name, ident,
                    "is ambiguous" if rows else "is no longer in the graph")
                return None
            return (rows[0][0], str(rows[0][1]))
        # Nothing live holds the folded name: mint the id==name Subject stub. #12047: the
        # stub carries the SAME folded key every other writer stores. Without
        # `canonical_name`, the create-side resolver could not see the stub by its fold:
        # `create_subject("the owner")` beside a stub named "The Owner" missed the
        # raw-name arm (names differ) AND the folded arm (no key), minting the twin
        # this stub's own docstring says the shared lock must prevent. Computed
        # from the JOURNALED `name` and written in the same ON CREATE, so live and
        # replay stay byte-identical.
        from tortoise.entity_resolver import normalize_entity_name
        g.query(
            "MERGE (s:Subject {id:$id}) "
            "ON CREATE SET s.name=$name, s.subjectKind='other', "
            "              s.canonical_name=$folded "
            "ON MATCH SET s.name=coalesce(s.name, $name), "
            "             s.canonical_name=coalesce(s.canonical_name, $folded)",
            params={"id": name, "name": name, "folded": normalize_entity_name(name)},
        )
        rows = g.query(
            "MATCH (s:Subject {id:$id}) RETURN ID(s), s.id LIMIT 2",
            params={"id": name}).result_set
        if len(rows) != 1:
            logger.warning(
                "projection: the Subject stub for %r matched %d carriers by its own "
                "MERGE key — not addressing one.", name, len(rows))
            return None
        return (rows[0][0], str(rows[0][1]) if rows[0][1] else name)


_SOURCE_GRAPH_CONCEPT_CACHE: weakref.WeakKeyDictionary[
    Any, tuple[Any, Any, set[str]]
] = weakref.WeakKeyDictionary()
_SOURCE_NONWEAK_CONCEPT_CACHE: dict[int, tuple[Any, Any, set[str]]] = {}
# Sentinel revision for graphs that cannot answer the Meta token query (mocks).
_NO_SKOS_REVISION = object()


def _clear_source_kind_concept_cache(g: Any | None = None) -> None:
    """Clear per-graph cached Source ConceptCache / negative misses."""
    if g is None:
        _SOURCE_GRAPH_CONCEPT_CACHE.clear()
        _SOURCE_NONWEAK_CONCEPT_CACHE.clear()
        return
    try:
        _SOURCE_GRAPH_CONCEPT_CACHE.pop(g, None)
    except TypeError:
        _SOURCE_NONWEAK_CONCEPT_CACHE.pop(id(g), None)


def _resolve_source_kind_concept_id(g: Any, raw_kind: str | None) -> str | None:
    """Resolve *raw_kind* against source kinds using registry/graph ConceptCache."""
    if not isinstance(raw_kind, str) or not raw_kind.strip():
        return None
    cleaned = raw_kind.strip()
    from tortoise.skos_kind_resolver import resolve_kind_concept_id

    reg_cc = None
    try:
        from tortoise.domain_loader import _get_registry

        reg = _get_registry()
        if reg is not None:
            reg_cc = reg.concept_cache
    except Exception:
        reg_cc = None
    cid = resolve_kind_concept_id(
        cleaned, table="source", concept_cache=reg_cc, fallback_to_other=False,
    )
    if cid is not None or g is None:
        return cid

    miss_key = cleaned.lower()
    use_weak = True
    try:
        entry = _SOURCE_GRAPH_CONCEPT_CACHE.get(g)
    except TypeError:
        use_weak = False
        entry = _SOURCE_NONWEAK_CONCEPT_CACHE.get(id(g))

    from tortoise.concept_cache import ConceptCache

    try:
        token = ConceptCache.graph_revision(g)
    except Exception:
        # A minimal/mock graph that cannot answer the revision query keeps the
        # legacy cached-until-cleared behaviour instead of breaking resolution.
        token = _NO_SKOS_REVISION

    if entry is not None and entry[0] == token:
        _, graph_cc, misses = entry
    else:
        try:
            graph_cc = ConceptCache.load_from_graph(g)
        except Exception:
            return None
        misses = set()
        entry = (token, graph_cc, misses)
        if use_weak:
            _SOURCE_GRAPH_CONCEPT_CACHE[g] = entry
        else:
            _SOURCE_NONWEAK_CONCEPT_CACHE[id(g)] = entry
    cid = resolve_kind_concept_id(
        cleaned, table="source", concept_cache=graph_cc, fallback_to_other=False,
    )
    if cid is not None:
        misses.discard(miss_key)
        return cid
    if miss_key in misses:
        return None
    misses.add(miss_key)
    return None


def _mint_source_stub(
    g, url: str, source_kind: str | None = None, now: str | None = None,
) -> str | None:
    """Compatibility door for callers that need only the stored URL."""
    source = _mint_source_identity(g, url, source_kind, now)
    return source.url if source else None


def _mint_source_identity(
    g, url: str, source_kind: str | None = None, now: str | None = None,
    *, provenance: tuple[str, str, dict[str, str]] | None = None,
) -> SourceKey | None:
    """Return the exact identity merged for use through the final edge write.

    ``source_kind`` defaults to the ref-appropriate value. Ontology §4.6 +
    #909 §4.3 #6 register **agentSession** as the source-kind VALUE for session
    Sources (the four-node capture model's provenance bridge); everything else
    defaults to ``document``. Minting `session:` refs as ``document`` was a
    documented wart that `_materialize_session_source` had to upgrade IN PLACE
    (sdk.py) — resolving the default here means a replay-minted stub is already
    correct, and the eval ingest lane (which never materializes session sources)
    stops mislabelling every session Source as a document. Callers that know
    better still pass it explicitly.

    ``now`` (#8501) is the capture's OWN instant. The capture path calls this
    stub mint FIRST now (before extraction), so for a capture that creates no
    Point this mint is the ONLY writer of ``ingestedAt`` — and its twin
    ``SourceCreated`` record carries the capture's instant. Minting from
    ``_now_iso()`` there would put a LATER clock on the live node than the
    replay folds in, a live≠replay divergence on a path (a keyless capture) that
    previously had none. ``None`` keeps the historical clock read for every
    other caller.
    """
    # A blank reference has no provenance endpoint. Reject it before
    # deriving an ID that would let an ID-based match link a phantom Source.
    if not isinstance(url, str) or not url.strip():
        return None
    if source_kind is None:
        source_kind = "agentSession" if str(url).startswith("session:") else "document"
    # S0b (#5012): resolve a URL variant to the node its canonical identity
    # already names, so the stub path cannot mint a second :Source either.
    # #15702 slice 2: the resolver now yields BOTH halves — `sid` is the
    # IMMUTABLE id every `:Source` MERGE keys on, `key` is the mutable `url`
    # lookup property (what this function returns, and what every by-url reader
    # and the journal still address). For an identity that names no node yet the
    # id is the DETERMINISTIC `src_<sha256(canonical_url)[:16]>`, so a mint here
    # and the same mint on replay derive ONE key (#3590 D9 — a fold must never
    # mint a random ULID).
    resolved, canonical, pinned_kind, pinned_genre = _resolve_source_stub(g, url)
    key, sid = resolved.url, resolved.id
    # #7369: `sid` is the Source MERGE key (`MERGE (s:Source {id:$id})`); `key`
    # is the `url` property written beside it.
    from tortoise.projection import _log_identity_skip, _writable_id
    if not _writable_id(key) or not _writable_id(sid):
        _log_identity_skip("Source stub", key or sid, "id/url (MERGE key)")
        return None
    # `raw_url` is the ALIAS to record: the caller's spelling, or the node's own
    # url when the caller named it by its identity (never the id — an identity
    # is not a spelling; see `source_identity.SourceKey.alias`).
    source_kind = pinned_kind.raw_or(source_kind)
    _sk_cid = pinned_kind.concept or _resolve_source_kind_concept_id(g, source_kind)
    params = {"id": sid, "url": key, "raw_url": resolved.alias, "cu": canonical,
              "sk": source_kind, "kcid": _sk_cid, "dk": pinned_genre.raw,
              "gcid": pinned_genre.concept, "now": now or _now_iso()}
    ep_clause = ""
    if str(key).startswith("session:"):
        params["ep"] = True
        ep_clause = ", s.is_episodic=$ep"
    # A permalink can supersede a connector fallback at any time. Claim
    # the Source and link the evidence in the same graph write so cleanup
    # always sees either the old state or a referenced Source.
    link = ""
    if provenance is not None:
        label, origin, versions = provenance
        prop = "url" if label == "Source" else "id"
        params["pid"] = origin
        # Replay carries the raw spelling. Live callers may have resolved it.
        version = versions.get(key)
        params["v"] = versions.get(url) if version is None else version
        # Stub creation also supports out-of-order ingestion. Only the
        # relationship requires an existing origin.
        link = (f"WITH s MATCH (n:{label} {{{prop}:$pid}}) "
                "MERGE (n)-[r:extractedFrom]->(s) " + _anchor_on_create("$v") + " ")
    _stub_res = g.query(
        "MERGE (s:Source {id:$id}) "
        "ON CREATE SET s.url=$url, s.sourceKind=$sk, s.kindConceptId=$kcid, s.title=$url, "
        "    s.documentKind=$dk, s.genreConceptId=$gcid, "
        "    s.canonicalUrl=$cu, s.urlAliases=[$raw_url], "
        f"    s.contentHash='', s.ingestedAt=$now{ep_clause} "
        # The `url` is the LOOKUP property, so it is healed rather than
        # overwritten: a node that already answers to a different spelling
        # keeps it (its canonical identity is `canonicalUrl`/`urlAliases`), and
        # an id-keyed node a legacy writer created with no `url` at all gets
        # the one this identity resolves under — otherwise it would become
        # invisible to every by-url reader.
        "ON MATCH SET s.url = coalesce(s.url, $url), "
        "    s.sourceKind = coalesce(s.sourceKind, 'document'), "
        "    s.kindConceptId = coalesce(s.kindConceptId, $kcid), "
        "    s.canonicalUrl = coalesce(s.canonicalUrl, $cu), "
        "    s.ingestedAt = coalesce(s.ingestedAt, $now), "
        "    s.urlAliases = CASE WHEN $raw_url IN coalesce(s.urlAliases, []) "
        "        THEN s.urlAliases "
        "        ELSE coalesce(s.urlAliases, []) + [$raw_url] END "
        + link + "RETURN s.kindConceptId",
        params=params,
    ).result_set
    if provenance is not None and not _stub_res:
        # MATCH filtered out the row. Keep the stub's actual classification
        # rather than overwriting its edge with the requested default.
        _stub_res = g.ro_query(
            "MATCH (s:Source {id:$id}) RETURN s.kindConceptId",
            params={"id": sid},
        ).result_set
    _eff_stub_kcid = (_stub_res[0][0] if _stub_res else None) or _sk_cid
    for rel, cid in (("HAS_KIND", _eff_stub_kcid), ("HAS_GENRE", pinned_genre.concept)):
        if not isinstance(cid, str) or not cid.strip():
            continue
        methodcaller(
            "query",
            f"MATCH (s:Source {{id:$id}})-[r:{rel}]->(c:Concept) "
            "WHERE c.id <> $cid DELETE r",
            params={"id": sid, "cid": cid},
        )(g)
        methodcaller(
            "query",
            "MATCH (s:Source {id:$id}), (c:Concept {id:$cid}) "
            f"MERGE (s)-[:{rel}]->(c)",
            params={"id": sid, "cid": cid},
        )(g)
    return resolved


def resolve_structural_target(g, label: str, key: str, rel: str, *,
                              mint: bool = True, by_id: bool = False,
                              by_url: bool = False):
    """Resolve the label-scoped structural target node by its replay key.

    ``by_id=True`` (#9836) switches the match from the label's NATURAL key
    (`name`/`url`) to the node's OWN identity property
    (:data:`ID_ADDRESSED_TARGET_ADDRESSING` — ``id``, or ``eventId`` for Event) —
    the addressing the id-addressed repoint family uses, and the only one that
    resolves for a target whose rel fixes no label (`wasDerivedFrom`) or whose
    label has no natural key at all (a Point, the `aboutAction`/`aboutPoint`
    shape). Callers pass ``by_id=True`` for exactly
    :data:`ID_ADDRESSED_STRUCTURAL_RELS` — the flag is a per-REL property of the
    descriptor, never a descriptor-supplied choice, so a forged journal cannot
    ask for a different resolution; which PROPERTY the flag then matches is a
    per-LABEL property, so a forged ``target_label`` cannot choose it either.

    ``by_url=True`` (#9836 review P1) is the OTHER addressing of that same
    family, for a ``:Source`` target: an exact ``MATCH (s:Source {url:$url})``
    and nothing else. It differs from the ``label == "Source"`` arms below in
    the two ways that matter for a REPLAY of an observed edge — it never mints
    (a phantom Source mis-points the rebuilt edge, adversarial class B1) and it
    never canonicalises through ``resolve_source_key`` (a write lane: the
    descriptor already carries the ``url`` the live node HAS, so resolving
    anything else could land the edge on a different node than live's transfer
    did). Which of ``by_id``/``by_url`` applies is decided by the target LABEL
    (:data:`ID_ADDRESSED_TARGET_ADDRESSING`), itself a fixed vocabulary — never
    a descriptor-supplied choice.

    Create-if-missing semantics survive for ONE arm — ``extractedFrom``
    (Source): it MERGEs the provenance stub by ``url`` exactly as the live
    ``_link_source`` writes it, so replay reproduces a node the live graph
    really has, and a Source's identity IS its ``url`` (ONTOLOGY §3.2 — nothing
    is derived from a name). Every other arm resolves only:

    * **``aboutSubject`` (Subject) mints its NAME-KEYED stub** when no LIVE holder
      of the FOLDED key exists (``_mint_subject_stub`` asks the create door's own
      question, ``entity_identity._live_holders_same_entity``) — ``_mint_subject_stub``'s ``ON CREATE SET s.id=$name``
      construction, which is name-DETERMINISTIC (so replay reproduces the same
      node) and is what ``#8398``'s replay contract and the shipped pins are
      written against. ⚠️ #3590 briefly made this arm resolve-only; that was
      withdrawn — see ``_mint_subject_stub``'s docstring, which records why the
      D9 rule against fold-time mints does not apply to a name-keyed stub.
      ⛔ It is NOT discharged upstream: since #3590 D1 (RULED 2026-10-26) the
      SDK's Event door registers NOTHING for a mention, so a NEW journal carries
      no ``SubjectAdded`` for this name and this replay-time mint is the LIVE
      mint too — a node whose `id` IS its `name`, the R1 shape, open as #8914.
      (An earlier revision of this sentence claimed the door registered the
      Subject; D1 deleted that door behaviour and the claim was not deleted
      with it — #9876 review P2.)
    * **``aboutDocument`` (Source) is RESOLVE-ONLY**, and for a sharper reason: a
      miss is logged and skipped, never minted, because a phantom Source would
      silently mis-point the resurrected edge (adversarial class B1). D10 §4.4
      makes the document node a ``:Source``, so this is the ``rel`` that decides
      the target-KIND contract — this resolver therefore does NOT
      create-if-missing for every Source; read the branch, not the label.
    * **every other label is RESOLVE-ONLY.** NEVER
      auto-detect labels (Subject-first auto-detect would attach an aboutObject
      descriptor to a same-name Subject node) and NEVER mint Point stubs by name
      (an absent Point target => skip — absent Documents/Objects/Events return
      None too; those entities are journaled by their own creation events, and an
      absent one is an unjournaled-producer edge that dies at rebuild).

    ``mint=False`` (#8398 review P1-2) forbids the stub mint — the
    ``extractedFrom`` Source one and the ``aboutSubject`` one — and leaves pure
    resolution (``resolve_source_key`` instead, which only canonicalises the
    key). A #8398 link whose live
    cascade RESOLVED an existing node must not mint a replacement when that node
    is missing at replay: live created nothing, so a minted stub would be a node
    the live graph never had. The missing endpoint is then reported as a failed
    link instead — the honest outcome for an unjournaled producer.

    Returns {"internal": <FalkorDB internal node id>, "logical": <node.id>}
    or None. ``g`` is the projection graph handle (``self.g`` on
    FalkorProjection / the guarded proxy). """
    if label not in STRUCTURAL_REL_LABELS.values():
        # label is interpolated into the query STRUCTURE — fail loudly on
        # anything outside the fixed constant set (parity with
        # _resolve_entity's runtime defense).
        raise RuntimeError(
            f"resolve_structural_target: unsafe label {label!r} "
            "(contract: STRUCTURAL_REL_LABELS values only)")
    if by_url:
        # #9836 — the URL-keyed arm of the id-addressed family (a `:Source`
        # target). RESOLVE-ONLY and EXACT: the descriptor's key is the `url`
        # property the live target node carried, so anything but an exact match
        # could land the rebuilt edge on a different node than live's transfer
        # did. `LIMIT 2` + the same #5509 discipline as the other two arms: a
        # url held by two nodes names no identity (the MERGE key makes that
        # shape unproducible live, so this is a defensive refusal, stated as
        # such rather than measured).
        rows = g.query(
            f"MATCH (x:{label} {{url:$url}}) RETURN ID(x), x.id LIMIT 2",
            params={"url": key}).result_set
        if len(rows) > 1:
            return _refuse_ambiguous_target(label, key, rows, rel)
        if not rows:
            return None
        return {"internal": rows[0][0], "logical": rows[0][1]}
    if by_id:
        # #9836 — the id-addressed arm. RESOLVE-ONLY, exactly like every
        # non-stubbable label below: the node's identity property is one its OWN
        # creation record registered, so a miss means the journal never created
        # it (or hard-deleted it), and minting one here would fabricate a node
        # the live graph does not have. `LIMIT 2` + the same #5509 discipline as
        # the name arm: a value held by two nodes of one label names no identity,
        # and picking one would land the edge on a different node than live's
        # transfer did.
        #
        # ⛔ #9836 review (P2): the match property is the LABEL's OWN
        # (`ID_ADDRESSED_TARGET_ADDRESSING`) — ``eventId`` for Event, ``id`` for the
        # rest — not ``id`` for every label. The earlier blanket ``{id:$id}`` was
        # justified as "a live producer cannot create that shape for these rels",
        # and that premise is FALSE in this tree for Event:
        # ``entities._event_guarded_merge``'s SUFFIX branch MERGEs on the suffixed
        # ``eventId`` while ``id`` keeps the candidate, so two distinct meeting
        # Events legitimately share one ``id`` (``live.py::EPISTEMIC_ID_KEYS``
        # states it). Under the blanket match this arm hit the ambiguity refusal
        # and DROPPED the descriptor while live had already moved every edge, and
        # the record — which files an Event under ``node_key`` = ``event_id`` —
        # resolved a different Event than the graph had. Keying on the label's own
        # identity makes the refusal genuinely defensive again (the graph's MERGE
        # key IS ``eventId``) and puts both routes on the same node.
        prop = ID_ADDRESSED_TARGET_ADDRESSING.get(label)
        if prop is None or prop == "url":
            # Not an ID-addressed label. `Source` IS addressable but by its
            # `url`, i.e. through the ``by_url`` arm above — the caller picks the
            # arm from the SAME map (:data:`ID_ADDRESSED_TARGET_ADDRESSING`), so
            # reaching here with a url-scheme label means the caller passed the
            # wrong flag; refuse rather than silently resolve under it.
            return None
        rows = g.query(
            f"MATCH (x:{label} {{{prop}:$id}}) RETURN ID(x), x.{prop} LIMIT 2",
            params={"id": key}).result_set
        if not rows and label == "Source":
            # ⛔ LABELLED LEGACY FALLBACK (#15702 slice 2), the same shape
            # #15734 gave `eventId` in `record_projection._key_value`: a
            # descriptor emitted BEFORE this slice carries the Source's `url`,
            # and for every pre-#15735 row that url IS its id — so the id match
            # above finds it. This arm covers the population where it does not:
            # a row whose id was healed to `src_<sha>` while its descriptor
            # still names the old url. Reading the url as a fallback resolution
            # is not a second identity — it is the SAME node, addressed by the
            # property it was filed under at the time the descriptor was written.
            rows = g.query(
                "MATCH (x:Source {url:$url}) RETURN ID(x), x.id LIMIT 2",
                params={"url": key}).result_set
        if len(rows) > 1:
            return _refuse_ambiguous_target(label, key, rows, rel)
        if not rows:
            return None
        return {"internal": rows[0][0], "logical": rows[0][1]}
    if label == "Subject":
        rows = g.ro_query(
            "MATCH (s:Subject {id:$key}) RETURN ID(s), s.id LIMIT 2",
            params={"key": key}).result_set
        if len(rows) > 1:
            return _refuse_ambiguous_target("Subject", key, rows, rel)
        if rows:
            return {"internal": rows[0][0], "logical": rows[0][1]}
        if mint:
            target = _mint_subject_stub(g, key)
            if target is not None:
                return {"internal": target[0], "logical": target[1]}
        rows = g.query(
            "MATCH (s:Subject {name:$name}) RETURN ID(s), s.id LIMIT 2",
            params={"name": key}).result_set
        if len(rows) > 1:
            return _refuse_ambiguous_target("Subject", key, rows, rel)
        if not rows:
            return None
        return {"internal": rows[0][0], "logical": rows[0][1]}
    if label == "Source":
        # D10 (ONTOLOGY §4.4): aboutDocument's target is a document :Source
        # keyed by ``url``. RESOLVE-ONLY — never mint: a miss must be logged
        # and skipped, never turned into a phantom Source that silently
        # mis-points the resurrected edge (adversarial class B1). By contrast,
        # extractedFrom keeps its create-if-missing stub (live _link_source
        # parity).
        if rel == "aboutDocument":
            # D10 B1: aboutDocument's target is a DOCUMENT — a :Source carrying
            # `documentKind` and addressable by `url` (ONTOLOGY §4.4). This
            # replay match carries that target-KIND contract and it is
            # load-bearing rather than defensive on the DESCRIPTOR route: a
            # supersede descriptor is keyed on `url` ALONE (`stub_key` cannot
            # tell a document from a provenance :Source), and supersede 2b
            # enumerates `(old:Point)-[rel]->` only — so a descriptor written by
            # a pre-#5206 build (when `create_edge` refused nothing) would be
            # RE-ATTACHED to a provenance :Source at rebuild unless the kind
            # test runs in this match. Refusing SKIPS the descriptor (the edge is
            # absent from the rebuild) instead of minting a mis-pointed one —
            # the #2489 "one create path / byte-identical stubs" invariant.
            # ⚠️ The descriptor route is not the only caller: the name-path arm
            # of `replay_about_links` below calls this same match — with
            # `rel='aboutDocument'`, `target_label='Source'` and the journaled
            # `resolve_key` — whenever a pinned endpoint value does not resolve
            # by id (its `resolve_key` fallback; the key `resolve_about_link`
            # pins there is a DOCUMENT's `url`, guarded by that arm's own
            # `documentKind IS NOT NULL`). So the predicate is load-bearing on
            # the descriptor route only; on that arm the key already came from a
            # document and the kind test is a defence, not the witness.
            # Pinned by tests/test_pointsuperseded_rebuild.py::
            # test_pre_5206_aboutdocument_descriptor_never_repoints_to_a_provenance_source
            # (delete the predicate below and it reds), and the
            # `replay_about_links` route below by
            # tests/test_8398_aboutobject_replay.py::
            # test_the_name_path_aboutdocument_arm_reaches_the_kind_guarded_resolver.
            # ⚠️ This replay arm is STRICTER than two live writers, which apply
            # NO kind test at all: `create_about_edge` — the about* name/handle
            # seam `create_event(aboutDocument=…)` reaches, label filter only —
            # and `session_link.link_entity`, which validates the ONTOLOGY §3.2
            # triple only. `about_document_target_reason` is called from
            # `create_edge` alone. The two live paths that DO carry the
            # contract are the auto-detect (`_resolve_about_edge_target`:
            # `e.documentKind IS NOT NULL`) and `create_edge` (#5206). Closing
            # those two writers is #9679, deliberately not done here — never
            # loosen this guard on the strength of that gap.
            # ⛔ #15702 slice 2 — a `:Source` is addressed by its canonical
            # `id`, and the journaled `resolve_key` this arm receives is that id
            # for every descriptor written since; a descriptor written BEFORE
            # the slice carries the document's `url`. Matching BOTH is a
            # labelled legacy fallback, not a second identity: for a pre-#15735
            # row `id = url`, and for a row written since, the url is the
            # property the document was filed under — the same node either way.
            rows = g.query(
                "MATCH (s:Source) WHERE (s.id = $key OR s.url = $key) "
                "AND s.documentKind IS NOT NULL "
                "RETURN ID(s), s.id LIMIT 1",
                params={"key": key}).result_set
            if not rows:
                logger.warning(
                    "aboutDocument replay: no Source at id/url=%r — descriptor "
                    "skipped (never minted, never mis-pointed)", key)
                return None
            return {"internal": rows[0][0], "logical": rows[0][1]}
        source = _mint_source_identity(g, key) if mint else resolve_source(g, key)
        if not source:
            return None
        rows = g.query(
            "MATCH (s:Source {id:$sid}) RETURN ID(s), s.id LIMIT 1",
            params={"sid": source.id}).result_set
        if not rows:
            return None
        return {"internal": rows[0][0], "logical": rows[0][1]}
    # Non-stubbable labels — resolve-only (never mint). Event nodes match by
    # name (set by create_event).
    #
    # #5509: a NAME is a mutable natural key (D2: two live carriers are legal),
    # so "the" target is not the backend's arbitrary first row. `LIMIT 1`
    # silently picked one — a rebuilt edge could land on a different same-name
    # carrier than the one live pointed at, i.e. replay was order-dependent —
    # and the Object arm is exactly the identity read #5509 owns. Resolve
    # EXACTLY ONE holder or refuse: two or more records the non-folded entry and
    # skips the descriptor (the honest outcome for a name that does not name one
    # identity). NO status filter here, deliberately: this is REPLAY resolution
    # of an already-written edge, which must reach the node live addressed even
    # when it has since gone terminal — routing it through the live resolver
    # would make rebuild disagree with the graph it is rebuilding.
    # #15736: canonical id-first match for Object/Event/Point (covers renames),
    # with Event's legacy `eventId` alias and pre-#15736 `name` fallback (#5509
    # LIMIT 2 + _refuse_ambiguous_target).
    rows = g.ro_query(
        f"MATCH (x:{label} {{id:$key}}) RETURN ID(x), x.id LIMIT 2",
        params={"key": key}).result_set
    if len(rows) > 1:
        return _refuse_ambiguous_target(label, key, rows, rel)
    if rows:
        return {"internal": rows[0][0], "logical": rows[0][1]}
    if label == "Event":
        rows = g.ro_query(
            "MATCH (x:Event {eventId:$key}) RETURN ID(x), x.id LIMIT 2",
            params={"key": key}).result_set
        if len(rows) > 1:
            return _refuse_ambiguous_target(label, key, rows, rel)
        if rows:
            return {"internal": rows[0][0], "logical": rows[0][1]}
    q = (f"MATCH (x:{label} {{name:$key}}) "
         f"RETURN ID(x), x.id LIMIT 2")
    rows = g.query(q, params={"key": key}).result_set
    if len(rows) > 1:
        return _refuse_ambiguous_target(label, key, rows, rel)
    if not rows:
        return None
    return {"internal": rows[0][0], "logical": rows[0][1]}


def delete_refused_structural_target(g, old_id: str, rel: str, key: str,
                                     exempt_internals=()) -> int:
    """Clean the pass-2 resurrection a REFUSED structural descriptor leaves
    behind (#5228).

    A ``None`` from :func:`resolve_structural_target` means "no node at the
    replay key". That key predicate matches the resurrection predicate for
    every derivable rel except ``aboutDocument``: D10 keys its replay on
    id/url while pass-2's name cascade also matches a document ``:Source`` by
    ``title``. A pre-D10 title-keyed descriptor is therefore correctly
    refused, yet its edge WAS resurrected at the terminal old point — so
    without this cleanup the refusal is half-complete and the edge ends on
    neither node. Deletes only ``rel`` edges out of ``old_id`` whose target
    the resurrection could have matched (same ``documentKind`` guard; no
    mint, no re-point). The caller keeps the terminal-src guard. Returns the
    number of edges deleted.
    """
    if rel != "aboutDocument" or not isinstance(key, str) or not key:
        return 0
    rows = g.query(
        "MATCH (old:Point {id:$old})-[r:aboutDocument]->(t:Source) "
        "WHERE (t.url = $key OR t.title = $key) "
        "AND t.documentKind IS NOT NULL "
        "RETURN ID(t)",
        params={"old": old_id, "key": key},
    ).result_set
    deleted = 0
    for row in rows or ():
        tid = int(row[0])
        if tid in exempt_internals:
            continue
        g.query(
            "MATCH (old:Point {id:$old})-[r:aboutDocument]->(t) "
            "WHERE ID(t) = $tid DELETE r",
            params={"old": old_id, "tid": tid},
        )
        deleted += 1
    return deleted


def _refuse_ambiguous_target(label: str, key: str, rows, rel: str):
    """Record + report a name held by 2+ carriers; never pick one.

    ``rows`` are the `(internal, logical)` pairs of every holder. Returns None
    so the caller skips the structural edge: a name that does not name ONE
    identity has no target, and picking an arbitrary holder is what #5509
    removes. The entry (not the log line) is the record.
    """
    record_non_folded(label, key, display_holder_ids([r[1] for r in rows]))
    logger.warning(
        "structural edge %s: target %s %r has %d carriers %s — descriptor "
        "skipped (never guess a name-keyed identity, #5509)",
        rel, label, key, len(rows),
        display_holder_ids([r[1] for r in rows]))
    return None


# Canonical structural-edge predicate vocabulary (ONTOLOGY §3.2/§3.3 + #391).
# Hoisted from create_edge so SDK surfaces (e.g. TortoiseSDK.ingest, epic #888
# W4) can validate relation names WITHOUT string-duplicating the set.
_VALID_EDGE_PREDICATES = frozenset({
    # #15674 (owner decision 2026-12-10): `uses` is an ALIAS of
    # `access(read)`, not a second edge type — `create_edge` normalises it to
    # `access`, so no new `:uses` edge is minted beside an `:access` one.
    'performs', 'produces', 'authoredBy', 'ownedBy', 'managedBy',
    'hasMember', 'holdsRole', 'memberOf', 'reportsTo',
    'participatesIn', 'hasPart', 'related', 'dependsOn', 'references',
    'wasDerivedFrom',
    # #15147 S4 — THE DECISION MENU. `(any entity)-[:consideredIn]->(:Event)`,
    # one edge per weighed option, NO properties. The option may be a `:Point`,
    # `:Subject`, `:Object` or `:Event` (all four are epistemic endpoints,
    # #7813/#7902), which is why the menu is its OWN predicate rather than one
    # of the label-typed `about*` rels: a decision whose menu holds a Point and
    # an Object cannot be expressed by `aboutObject` without mis-typing one
    # (#15147 review, measured at `decide.py:386`).
    #
    # ⛔ NOT `participatesIn`. That rel is `Subject -> Event`, means
    # `schema:attendee`, and is written AUTOMATICALLY by the event write path
    # from the event's own participant list (ONTOLOGY §3.6/:203) — reusing it
    # would say an option ATTENDED the decision and would let that writer mint
    # these edges itself.
    #
    # ⛔ AND NO ROLE ATTRIBUTE, on purpose. The role (considered / selected /
    # rejected) is DERIVED from the `consideredIn`/`selectedIn` edges, never
    # stored (#15195 retired the `outcome` slot it used to be read from): the
    # structural-edge verbs take no property parameter (§9.6, pinned by
    # `tests/test_references_boundary_5213.py`) and `_record_structural_edge`
    # declines to journal properties, so a role written here would be lost by
    # the next `rebuild_all`. One predicate + the outcome slot is strictly
    # stronger: it cannot disagree with itself. `decide_wiring.participation_roles`
    # is the ONE derivation.
    'consideredIn',
    # #15195 — THE DECISION SELECTION. `(any entity)-[:selectedIn]->(:Event)`, one
    # edge per CHOSEN option, no properties. It is the selection counterpart of
    # the menu above and shares its reasons: an option may be a Point, Subject,
    # Object or Event, so it needs its own predicate rather than a label-typed
    # `about*` rel; the ROLE is derived (`decide_wiring.participation_roles`) and
    # never stored; and several edges are ordinary, which is what a decision that
    # ratified more than one option looks like — the reason the single-valued
    # `outcome` field it replaces could not express it.
    'selectedIn',
    # #391: about* edges (ONTOLOGY §3.2/§3.3) were only creatable via
    # create_about_edge — the generic create_edge set missed them.
    'aboutSubject', 'aboutObject', 'aboutEvent', 'aboutDocument',
    'aboutSource', 'aboutAction',
    # #15642 (owner ruling 2026-12-09): the operating-model relations. All three
    # are STRUCTURAL and mechanism-free (pack_registry.SEMANTICS_MECHANISMS
    # carries no row for them), so the plain-edge writer is their ONLY write
    # path — `relation_write.plan_relation_edges` reads this set through
    # `STRUCTURAL_WRITE_PREDICATES` and would otherwise DROP every one of them
    # with "neither in the structural writer's predicate set nor bound to a
    # mechanism", i.e. a vocabulary entry nothing can write.
    # ⛔ `access`'s qualifier does NOT ride the edge: the structural mint takes
    # no property parameter (§9.6), so the qualifier is validated on the
    # relation RECORD (extractor_v2 / relation_write) and on pack declarations,
    # never stored on the graph edge. Said here so the absence is not read as an
    # oversight — carrying it needs an SDK surface change (#15642 residual).
    #
    # ⛔ AND THAT IS WHY `access` IS IN THIS SET BUT NOT IN ANY GENERIC DOOR'S
    # REACH (#14936 review P1-C): the mint must accept it, because the qualified
    # writer (`relation_write`, where the qualifier IS validated) reaches this
    # mint through `TortoiseSDK._create_edge`; but a door with no qualifier
    # parameter — `link_entities` / `tortoise_create_edge` — REFUSES it rather
    # than write an unqualified `access`, which says no more than `dependsOn`
    # (ONTOLOGY §8). The requirement itself is declared once, in
    # `pack_registry.RELATION_QUALIFIER_REQUIRED`, and
    # `pack_registry.bare_edge_refusal` is the refusal every generic door calls.
    'realises', 'serves', 'access',
    # #17200: neutral structural test-target relation (WorkItem/plan Object or
    # experiment Event -> non-operator statement Point). Structural only: no
    # operator mechanism and no Layer-2 semantics.
    'tests',
})


#: The predicates `create_about_edge` accepts — the about* family, hoisted out
#: of the verb so the §17.1 lane's write set (#9195) can NAME it instead of
#: re-spelling the literal in the suite. Deliberately NOT the same constant as
#: `_ABOUT_REPLAY_RELS` above: that one describes what an `EventRecorded`
#: record may carry, and coupling the two would let a replay-set edit change
#: which edge types the verb accepts.
_VALID_ABOUT_EDGE_PREDICATES = frozenset({
    'aboutSubject', 'aboutObject', 'aboutEvent', 'aboutPoint', 'aboutDocument',
})


# Every structural predicate a WRITER accepts — the union of the three
# structural write surfaces this module owns:
#   * create_edge            -> `_VALID_EDGE_PREDICATES`
#   * create_about_edge      -> the about* set, whose keys are
#                               `STRUCTURAL_REL_LABELS` (it accepts `aboutPoint`,
#                               which the generic create_edge set misses #391)
#   * TortoiseSDK.ingest     -> `_VALID_EDGE_PREDICATES`, plus an explicit
#                               `extractedFrom` exemption (sdk.py)
# Consumers that ask "can the runtime write this predicate?" (the #2766
# write-path verdict) read THIS set, not one of the three subsets, so a
# predicate added to any single writer moves the answer with it.
STRUCTURAL_WRITE_PREDICATES = frozenset(
    _VALID_EDGE_PREDICATES | set(STRUCTURAL_REL_LABELS)
)


#: Every predicate the §17.1 STRUCTURAL-EDGE lane (#9195) can WRITE — the union
#: of the two declared mints' allow-lists (`create_edge` →
#: `_VALID_EDGE_PREDICATES`, `create_about_edge` → `_VALID_ABOUT_EDGE_PREDICATES`).
#: The suite partitions THIS set against `structural_edge_carrier`, so a
#: predicate accepted by either mint and classified by neither half is a red
#: test rather than a silent widening (`aboutPoint` is the one member the
#: generic verb does not accept — #9195 review P2-1).
#: ⚠️ Neither verb reads this constant to VALIDATE input: it is the lane's
#: surface for auditors, not a shared allow-list (widening it widens nothing).
STRUCTURAL_EDGE_LANE_PREDICATES = frozenset(
    _VALID_EDGE_PREDICATES | _VALID_ABOUT_EDGE_PREDICATES
)


def about_document_target_reason(label: str | None,
                                 properties: dict | None) -> str | None:
    """Why this node cannot be an ``aboutDocument`` target, or ``None`` when
    it can.

    ``aboutDocument``'s target is a DOCUMENT — a ``:Source`` carrying
    ``documentKind`` and addressable by ``url`` (ONTOLOGY §4.4). The replay path
    enforces all three, but in two places: the resolver matches
    ``(:Source {url:$url}) WHERE documentKind IS NOT NULL``, and the supersede
    descriptor is keyed by ``stub_key``, which emits nothing for an empty or
    non-string key (the ``isinstance(x, str) and x`` rule ``_writable_id``
    applies). Before #5206 the live auto-detect refused a non-document Source
    and so did replay, but the live producer (``create_edge``) refused nothing —
    an edge created through it was built, transferred at supersede and then
    dropped by ``rebuild_all``, ending on NEITHER node (#5206; the two writers
    that still refuse nothing are #9679). ``url`` is part
    of the contract because the supersede descriptor is keyed on it
    (``stub_key``), so a source with no usable ``url`` is lost the same way.
    """
    props = properties or {}
    if label != "Source":
        return f"a {label or 'unknown'}-labelled node, not a :Source"
    if props.get("documentKind") is None:
        return "a :Source without documentKind"
    url = props.get("url")
    if not (isinstance(url, str) and url):
        # Parity with `stub_key` and `_writable_id`: an empty (or non-string)
        # identity is not an identity — `stub_key` emits no DirectEdgeRepoint
        # descriptor for it, so the edge is un-replayable and dies the same way.
        return ("a :Source with no usable url — an aboutDocument target is "
                "addressed by url, and an empty one emits no descriptor")
    return None


# `references` targets whose node is BUILT FROM the source's content, and therefore
# carry the version anchor `sourceVersion` (owner-approved option A, 2026-09-25, #5199;
# the operative record is `STORAGE-ARCHITECTURE.md` §9.6). The anchor is set at LINK
# TIME from the source's current `contentHash`, which is why the public SDK signature
# does not change.
#
# ⚠️ Source of authority: the approved scope is "the `contentHash` of the source version
# the target was built from", and it is the CODE's writers that the set is pinned to —
# NOT a §3.4 enumeration. ONTOLOGY §3.4 declares the `references` target list as
# `Event|Object|Source` (noting a document is itself a `:Source`) and §4.6 still scopes
# the anchor to `extractedFrom` (Point-level); that wording is deliberately frozen on
# this branch, in owner review on #5199.
#
# `Object` is deliberately ABSENT. Every in-repo writer of a Source→Object
# `references` link is identity/mention — a connector artifact whose Source `url`
# IS the artifact — so a version there would be a non-answer, not a stale mark.
# `Subject` is deliberately ABSENT for the same reason, and it is the newest
# member of the set's complement: #15707's 4C ruling made it a `references`
# target (`valid` below), and its writers are identity/mention too, so a version
# there would be a non-answer rather than a stale mark
# (`tests/test_references_edge.py` pins the empty `keys(r)`).
# Referential-containment links (Source→Source) carry no `sourceVersion`: a "Source"
# caller lands in the un-anchored branch below, and the in-repo containment
# writers (the session→external MERGE in `hosted_api.py`) write them outside this
# method. `references` is in NEITHER `STRUCTURAL_REL_LABELS` nor
# `DERIVABLE_STRUCTURAL_RELS`, so this anchor adds nothing to the replay surface.
#
# The discriminator is the caller-supplied RELATION spelling (`entity_label`), not the
# target's node label — a proxy for "derived", and the only signature-preserving signal
# available. `Document` is a member because in-repo writers
# do mint a DOCUMENT-DERIVATION link (`projection/entities.py::_upsert_document`, the
# session->document link in `hosted_api.py`, the doc classifier of the ingest path);
# excluding it would leave that derivation half unanchored. If the ontology rules that
# the connector `Event` is identity rather than derivation, only this set moves.
#
# !! POST-D10 the `:Document` LABEL is retired (a document is a `:Source`), so this set
# member is reachable ONLY through the retained deprecated alias: those writers keep
# passing `"Document"` as the RELATION's spelling, and `link_source_to_entity` reads it
# for exactly this decision BEFORE remapping the identity onto `:Source`. Those are two
# separate facts — the stored edge is `(Source)-[:references]->(Source)` either way,
# while the alias is what still marks it a DERIVATION rather than containment. A
# "tidy-up" that switches those call sites to `"Source"` therefore simplifies nothing:
# it silently drops the anchor from every document link. That is not hypothetical — it
# is the merge regression pinned by `test_document_derivation_through_the_production_path_anchors`.
_DERIVATION_REFERENCES_LABELS = frozenset({"Event", "Document"})

# CQL suffix stamping a version anchor on a link MERGE, `ON CREATE` only.
#
# `ON CREATE` is load-bearing: connectors re-poll and the `link_source_to_*` writers are
# idempotent MERGEs, so advancing a recorded version on a re-link would erase exactly the
# staleness the anchor exists to expose. And `''` must NOT be stamped: it is the
# auto-created-Source placeholder (and the "no recorded hash" value on an Event), and
# `'' = ''` compares equal to the source's current hash — a FALSE current.
#
# `version_expr` names the version the edge was READ at. Three expressions are passed:
# ``s.contentHash`` on the `references` writers (which re-read the Source, including on the
# rebuild path — ``_upsert_document`` and ``_materialize_connector_source`` in pass 1b),
# ``e.file_hash`` on the repair path — see
# :meth:`_EdgeHandlers.link_source_to_legacy_event` — and the caller-bound ``$v`` on the
# `extractedFrom` writer (:meth:`_EdgeHandlers._link_source`), which LIVE fills from
# :func:`resolve_source_versions` and REPLAY passes from the Point's own journaled snapshot
# (``sourceVersionTransit``), so that anchor needs no graph read at replay.
#
# ⚠️ KNOWN LIMITATION — the anchor does not advance when the TARGET is rewritten in place
# (#5199, under owner review). ``ON CREATE`` means a target rebuilt from a NEWER version
# through the same node id (the agent-session re-index path reuses
# ``event_id = f"session_{session_id}"``) keeps the ORIGINAL anchor and so reads STALE
# while the target is in fact current — the converse of the false-current guarded below,
# and the conservative direction the model prefers (``stale != wrong``, §4.6). Advancing
# it safely requires distinguishing a target rebuild from a source-only re-poll, which
# the ON CREATE/ON MATCH pair alone cannot; see the question recorded on #5199.
def _anchor_on_create(version_expr: str) -> str:
    return (
        "ON CREATE SET r.sourceVersion = "
        f"CASE WHEN {version_expr} IS NULL OR {version_expr} = '' "
        f"THEN NULL ELSE {version_expr} END"
    )


_DERIVATION_ANCHOR_SET = _anchor_on_create("s.contentHash")
_BACKFILL_ANCHOR_SET = _anchor_on_create("e.file_hash")


def resolve_source_versions(g, source_ref) -> dict[str, str]:
    """LIVE-only: map each source ref to its :Source's non-blank ``contentHash``.

    #5256 — the create-path ``extractedFrom`` read-version anchor. This is the
    ONLY place the ``extractedFrom`` read version is read from a Source in
    Python (the separate ``references`` anchors read ``s.contentHash`` inside
    their own MERGE — see ``_DERIVATION_ANCHOR_SET``); it runs on the LIVE write
    path and its result is carried in the Point's own journaled snapshot, so the
    REPLAY never re-reads the Source for the ``extractedFrom`` anchor (the separate
    ``references`` anchors DO re-read it on the rebuild path). That distinction is
    load-bearing:
    ``_upsert_source``'s in-place ``contentHash`` bump is unjournalled (#5024),
    so a Source read at replay time can have advanced since the Point was read —
    a FALSE current.

    Keys are the **raw ``extractedFrom`` ref** — the journal-stable spelling —
    NOT ``resolve_source_key(g, ref)``'s live-time resolution. ``_link_source``
    at replay looks the raw ref up directly, and a value keyed by a
    *resolution* is unstable: the Source node's stored ``url`` can differ
    between live and replay (an unjournaled stub minted by an earlier Point is
    absent when pass-1 builds the Source, so the same ref resolves to a
    different key), and the lookup then misses and leaves the edge bare with no
    error. The raw ref is the one spelling both lanes share — it is the Point's
    own payload key. ``resolve_source_key`` is still called for every ref, but
    ONLY to FIND the Source node whose ``contentHash`` to read; it is never
    this dict's key. Empty / missing / ``''`` / blank
    hashes are OMITTED: ``''`` compares equal to a Source's ``''`` and reads as
    a false CURRENT, so absent is the honest value (ONTOLOGY §4.6). The same
    rule is applied on the replay side by ``_valid_transit_pairs`` — this
    function must agree with it or a blank hash is live-only (a live≠replay
    divergence).

    ``source_ref`` is normalized exactly as ``_link_source`` does — a bare
    ``str`` is ONE ref, never iterated character-wise.

    Side effect: ``resolve_source_key``'s idempotent adopt-on-touch (it stamps
    ``canonicalUrl``/``urlAliases`` on an EXISTING pre-canonical node) — the
    same side effect ``_link_source``/``_mint_source_stub`` already has. It
    never mints a Source.
    """
    refs = [source_ref] if isinstance(source_ref, str) else list(source_ref)
    out: dict[str, str] = {}
    for ref in refs:
        if not ref:
            continue
        source, _, _, _ = _resolve_source_stub(g, ref)
        if not source.id:
            continue
        rows = g.query(
            "MATCH (s:Source {id:$sid}) RETURN s.contentHash",
            params={"sid": source.id}).result_set
        if not rows:
            continue
        h = rows[0][0]
        # #5256: blank is ABSENT, exactly as the replay-side
        # `_valid_transit_pairs` treats it. A truthiness test would admit a
        # whitespace-only `contentHash` ("   " is truthy): the LIVE writers
        # would then stamp `r.sourceVersion="   "` (`_anchor_on_create` only
        # nulls `''`) and carry `[['url','   ']]` on the node, while the
        # REPLAY predicate drops the pair — a live≠replay divergence reachable
        # from `create_source(url, kind, contentHash="   ")`.
        if isinstance(h, str) and h.strip():
            # Keyed by the RAW ref, not `key`: see the docstring — the
            # resolution is a live-time fact, the raw ref is journal-stable.
            out[ref] = h
    return out


def _source_version_transit(versions: dict[str, str] | None):
    """The Point-node transit for the ``extractedFrom`` read version (#5256).

    A list of ``[raw_ref, contentHash]`` pairs, keyed by the Point's own
    ``extractedFrom`` spelling (journal-stable — see ``resolve_source_versions``)
    — the EDGE carries the
    per-link scalar ``r.sourceVersion``; this list is the prop-as-transit that
    puts the value into the Point's own journaled snapshot (``get_point`` →
    ``ev["point"]``) so pass-2 can re-stamp the edge without reading the
    Source. Nested arrays of scalars are persistable (#2894), so this is a
    legal node property.

    Returns ``None`` when there is nothing to record, so the key is OMITTED
    entirely — never ``[]`` and never ``''``: an absent anchor must be ABSENT,
    not an empty value the replay/gate would compare as present.
    """
    if not versions:
        return None
    return [[ref, h] for ref, h in versions.items()]


def source_change_notices(g, source_refs, current_versions: dict[str, str] | None):
    """#5516 — the advisory write-time notice: was this Source read at a version
    that is no longer current?

    For each ref, compares the Source's CURRENT ``contentHash`` (read by the
    caller into ``current_versions`` via :func:`resolve_source_versions`) against
    the versions recorded on the Source's ``extractedFrom`` links (#5256's
    ``r.sourceVersion``). The Source has changed for the writer iff its current
    version has **never been recorded as read** — so the decision is
    order-independent and cannot re-fire once the current version has been read.

    Advisory by construction: it writes nothing, and the caller treats any
    failure as "no notice" rather than as a write failure. Returns a list of
    ``{"source", "previousVersion", "currentVersion"}`` dicts — empty when
    every Source is unchanged, or when nothing comparable was recorded.

    ⚠ It does carry a read's own side effect: :func:`resolve_source_key` performs
    its documented idempotent adopt-on-touch (it stamps ``canonicalUrl`` /
    ``urlAliases`` on an existing PRE-canonical node). At the ``create_point``
    call site the identical resolution has already run inside
    :func:`resolve_source_versions`, so no NEW write occurs there — but a direct
    caller on a pre-canonical Source does mutate it, and this docstring will not
    claim otherwise.

    Blank/absent on EITHER side is honest-absent and produces NO notice: ``''``
    compares equal to a Source's ``''`` and reads as a false *current* (#5256),
    and a Source read for the first time has no prior version to compare
    against. The comparison is exact string equality, exactly as
    :func:`tortoise.search_engine.currency_status` compares one link's pair —
    content hashes carry no ordering, so there is no "newer" to infer.

    The fire/silence decision deliberately does NOT order by ``p.createdAt``:
    that is a CALLER-owned logical date (the ingest path passes document
    frontmatter dates), so a read recorded later can carry an earlier
    ``createdAt``. Ordering the decision by it would fire a notice for an
    UNCHANGED Source whenever a newer read happens to carry an older date.
    ``createdAt`` orders only which prior version the notice NAMES.

    ⚠ The recorded side is the **Source's** recorded reads, not a per-writer
    one: the create seam records no writer identity on the ``extractedFrom``
    link, so a per-writer scoping is not derivable here. On a multi-writer graph
    it answers "has this Source changed since its last recorded read" — the
    stronger, still-true statement.

    ``source_refs`` is normalized exactly as :func:`resolve_source_versions`
    does — a bare ``str`` is ONE ref, never iterated character-wise — and
    ``current_versions`` is keyed by the RAW ``extractedFrom`` ref (that
    function's journal-stable key).
    """
    refs = [source_refs] if isinstance(source_refs, str) else list(source_refs)
    versions = current_versions or {}
    notices: list[dict] = []
    seen: set[str] = set()
    for raw_ref in refs:
        if not raw_ref:
            continue
        current = versions.get(raw_ref)
        if not isinstance(current, str) or not current.strip():
            continue
        # Resolve to the ONE Source node identity `resolve_source_versions`
        # addressed (see the adopt-on-touch note above). Dedup on the RESOLVED
        # key, not the raw ref: two refs that alias one Source describe ONE
        # change, and reporting it twice would inflate the notice list.
        key = resolve_source_key(g, raw_ref)
        if key in seen:
            continue
        seen.add(key)
        # (1) DECISION — order-independent. Has this Source already been read at
        # its CURRENT version? If so it has not changed since that read and a
        # notice would be a FALSE change. `LIMIT 1` exits on the first edge that
        # proves it.
        hit = g.query(
            "MATCH (p:Point)-[r:extractedFrom]->(s:Source {url:$url}) "
            "WHERE r.sourceVersion = $current "
            "RETURN 1 LIMIT 1",
            params={"url": key, "current": current}).result_set
        if hit:
            continue
        # (2) LABEL — `previousVersion` names a prior recorded read. When
        # several exist, `createdAt` picks which (BEST-EFFORT: it is a
        # caller-owned logical date); the decision above is already made, so a
        # caller-owned date cannot flip fire/silence.
        rows = g.query(
            "MATCH (p:Point)-[r:extractedFrom]->(s:Source {url:$url}) "
            "WHERE r.sourceVersion IS NOT NULL AND r.sourceVersion <> '' "
            "AND r.sourceVersion <> $current "
            "RETURN r.sourceVersion "
            "ORDER BY p.createdAt DESC, p.id DESC LIMIT 1",
            params={"url": key, "current": current}).result_set
        if not rows:
            continue
        recorded = rows[0][0]
        if isinstance(recorded, str) and recorded.strip():
            notices.append({
                "source": raw_ref,
                "previousVersion": recorded,
                "currentVersion": current,
            })
    return notices


# ═══════════════════════════════════════════════════════════════════════════
# §17.1 (#9195) — the STRUCTURAL-EDGE write lane is DECLARED.
#
# `docs/architecture/STORAGE-ARCHITECTURE.md` §17.1 (from the §2.0 owner
# ruling: Postgres is the record, FalkorDB a derived cache) forbids a SECOND
# writer of the cache. `#7951` enforced that at the fold (`FalkorProjection.
# apply`) and at the public raw-query lane (`FalkorProjection.query`); `#9079`
# decomposes closing the third door — the guarded write handle the SDK itself
# uses, `proj.g.query` — into the writers that legitimately reach it FIRST, and
# `#9124` is the guard that lands last. This is the FOURTH and last declaration
# child (`#9123` the `:EpMeta` epoch, `#9121` onboarding metadata, `#9122` the
# raw `:Event` writers) — ⚠️ "last declaration child" is NOT "#9124 may arm":
# the about NAME lane and the provenance lane listed under WHAT THIS LANE DOES
# NOT COVER are still unscoped, so `#9124` must census (or scope) them first.
#
# WHAT THE WRITES ARE. `create_edge` and `create_about_edge` each issue exactly
# ONE mutating statement,
#
#   MATCH (s:L {k:$sv}) MATCH (t:M {k:$tv}) MERGE (s)-[:<predicate>]->(t)
#
# and `create_edge`'s three typed wrappers (`create_owned_by`,
# `create_managed_by`, `create_authored_by`) are `return self.create_edge(...)` —
# so the lane is two mints over one statement shape. The write mints NO node
# (`MATCH` on both endpoints, never `MERGE`: an absent endpoint returns `False`
# and writes nothing), NO property (no `SET` on the relationship, no value
# parameter — the verbs take none, see
# `docs/architecture/STORAGE-ARCHITECTURE.md` §9.6) and NO identity. Its whole
# content is `(source, predicate, target)` between two entities that already
# exist, so the write adds no state of its own: it is a DERIVATION.
#
# The ONE exception is the consolidation worker's recovery checkpoint: under
# `_link_checkpoint` the same CREATE stamps `r.batch_id` and the reservation
# node's `progressJson` in one atomic `ON CREATE`, so a lost response can tell
# its own mint from an existing human edge (#17659). Outside that scope the
# lane writes the bare relationship above.
#
# WHY DECLARED AND NOT JOURNALLED, PRECISELY. Two shapes would have made this
# write honest without a declaration, and the evidence rejects BOTH:
#   * `_live_write_scope` — its contract is "journal appended first, then the
#     fold". ✅ That is now TRUE of this lane (`#9553` class 4): the mints journal
#     a flat `DirectEdgeCreated` next to the edge, so the lane COULD declare it.
#     It keeps the narrower `_structural_edge_write_scope` because the write is
#     still not gated on the append (the append is best-effort, and a refused
#     append must not refuse a product write) — the declaration names the write,
#     not the ordering.
#   * journalling — ✅ LANDED (`#9553` class 4, `_record_structural_edges`).
#     `DirectEdgeCreated` is a flat `{src, tgt, edge_type, source_label,
#     target_label}` record whose pass-2b fold re-creates exactly this edge shape,
#     and `record_projection`'s `RelationUpsert` materialises the same descriptor
#     as a `relation` row — so ONE carrier serves both rebuild routes. The
#     emission lives at the mint and reaches the journal through the recorder the
#     journal-owning door binds; a REPLAY never emits (`replay_window_open`),
#     because a recovery write that appended to the truth store would make the
#     log a function of itself. The record-store epic that owns this half is
#     `#7879` (R5), and the write-class row this lane's LIVE side already carried
#     is on `#9079`'s census.
# And the ORDERING is settled the other way round regardless: the declaration
# lands BEFORE the guard, because a guard that refuses the product's own edge
# mints is not a guard, it is a regression (measured on `#9079`'s lane: arming it
# refused these writers; the seed path's REST caller answers 500 — see
# `selfhost_api.py::POST /onboarding/seed` and
# `hosted_api.py::POST /v1/onboarding/seed`).
#
# ⛔ WHAT THIS LANE CLAIMS, PER RELATION — not one global claim, because one
# global claim would be false. ``structural_edge_carrier`` answers it from the
# ONE set the replay engines read, and both halves are MEASURED (an embedded
# journal-backed SDK, two endpoints, `rebuild_all` from the journal):
#   * **snapshot-carried** — `DERIVABLE_STRUCTURAL_RELS` (`aboutSubject`,
#     `aboutObject`, `aboutEvent`, `aboutPoint`, `aboutDocument`,
#     `extractedFrom`): the endpoint Point's immutable snapshot
#     (`aboutEntities` / the `extractedFrom` prop, resurrected by
#     `entities._upsert_point_edges` at replay) is a carrier, so an edge minted
#     HERE is resurrected when that snapshot already carries the same link —
#     which is how the sanctioned writers write it (`create_point(aboutSubject=
#     …)`, `extractedFrom=…`). ⚠️ The snapshot half is NOT the only carrier for a
#     bare `about*` mint any more: since #9553 the record half carries it too
#     (`RECORD_CARRIED_STRUCTURAL_RELS` below), so "a bare assertion on a node
#     whose record never held it" is carried by the record rather than lost.
#   * **record-carried** — every predicate in `RECORD_CARRIED_STRUCTURAL_RELS`,
#     via `structural_edge_record_carrier`: the mint journals a flat
#     `DirectEdgeCreated` (`related`, `dependsOn`, `ownedBy`, `managedBy`,
#     `authoredBy`, `memberOf`, `hasMember`, `holdsRole`, `reportsTo`,
#     `participatesIn`, `hasPart`, `performs`, `produces`, `uses`,
#     `wasDerivedFrom`, `references`, plus the epistemic-targeted `about*`:
#     `aboutSubject`, `aboutObject`, `aboutEvent`, `aboutPoint`, `aboutAction`).
#     ⚠️ Of those five, the FIRST FOUR are snapshot-carried as well; `aboutAction`
#     is NOT (`DERIVABLE_STRUCTURAL_RELS` omits it, and the snapshot cascade has no
#     `aboutAction` entry) — the RECORD half is its only carrier, which is exactly
#     why it is named in the supersede residual below. MEASURED after this landed: mint them live
#     and `rebuild_all` restores each one (they used to report `edges: 0`), and
#     the record's `relation` table gains one row each — the same family, one
#     carrier, both routes.
#   * **Carried per write, including `:Source` endpoints** —
#     `SOURCE_ENDPOINT_CANONICAL_RELS` (`aboutDocument`, `aboutSource`): the
#     producer journals both their epistemic-endpoint and canonical `:Source`
#     shapes; pass-2b sweeps `:Source` by its canonical `id` alongside
#     `EPISTEMIC_LABELS`. A legacy `:Source` with no `id` (or any endpoint whose
#     node carries no `id`) is still DECLINED per write and REPORTED through
#     `projection._log_identity_skip` (`drops_record=True`); a SELF-EDGE is
#     skipped (the fold's `E2E-11.6` no-self contract) and warned once per
#     relation.
#
# ⛔ WHAT THIS LANE DOES NOT COVER — stated, so a reader does not infer it from
# a green suite. `_EdgeHandlers` holds OTHER edge-minting verbs; they are not
# this lane and deliberately keep their own shape (each reason below is
# MEASURED at this head, not inferred from a name):
#   * `_create_about_edges` / `wire_about_link` — the NAME-resolved `about*`
#     path: the caller resolves a name through the Subject→Object→Event→Source→
#     Point cascade and the resolved decision is JOURNALLED (`resolve_about_link`,
#     `EventRecorded`'s replay links, #8398), so their write belongs to their
#     journalling door's scope — the live-scoped shape, not this one.
#     `wire_about_link` also MINTS a `:Subject` stub (a node), so an edge lane
#     must not authorize it. ⚠️ They are NOT refusal-safe today either: the
#     about links are written AFTER `_live_write_scope("create_entity")` closes
#     (`sdk.py`'s about path), so `#9124` would refuse them — measured. That is a
#     residual this lane discloses and does NOT absorb; `#9124` must census it.
#   * `_link_source` / `link_source_to_entity` / `link_source_to_event` /
#     `link_source_to_legacy_event` — the PROVENANCE lane: they `MERGE` a
#     `:Source` NODE and stamp `r.sourceVersion` (a `:Source` mint under an edge
#     lane would be the `#9068` shape). ⚠️ They are NOT refusal-safe today
#     either, exactly like the about lane above: the write funnels through
#     `self.g.query` in `_link_source` with no scope in flight, and its live
#     callers — `create_entity`'s `extractedFrom` leg and
#     `link_source_to_entity` (reached from the REST surface) — issue it AFTER
#     their enclosing scope closes, so `#9124` would refuse them. Stated as a
#     residual this lane does NOT absorb: `#9124` must census it.
#   * `_sync_tags` — `TAGGED` edges plus a `:Tag` MERGE, written from
#     `create_point`'s own declared scope.
#   * `_create_edges` / `replay_about_links` — the FOLD: they run inside
#     `_live_write_scope` / `_replay_write_scope` already.
# `tests/test_9079_edge_lane_declared.py::test_every_edge_minting_verb_is_
# declared_or_stated` enumerates those verbs from this module's own AST, so a
# NEW one fails the suite instead of appearing undeclared.
#
# ⛔ AND `references` KEEPS ITS OWN SHAPE. The generic verb writes that edge
# BARE: no `sourceVersion` anchor, and a later `link_source_to_*` `MERGE`
# cannot repair it because its stamp is `ON CREATE`-only (`#5213` option 3;
# §9.6; pinned by `tests/test_references_boundary_5213.py`). This lane does not
# route it through the anchor and does not claim the anchor for it.
#
# ⚠️ THE DECLARATION IS NOT A BYPASS. It is a per-call `with` block — no
# instance attribute, constructor argument or env var can set it — and it wraps
# the MUTATING statement only, so a read on this path is not swept into a lane
# it does not belong to, and a write that does not go through `create_edge`
# still fails closed.
# ═══════════════════════════════════════════════════════════════════════════

#: The declared lane name. A refusal never prints it (a refusal fires when NO
#: reason is in flight), so this value is what a test reads back AT THE WRITE
#: and what the projection's declaration ledger cites — stable on purpose, so a
#: reader can grep it.
STRUCTURAL_EDGE_WRITE_LANE = "structural-edge.derived"


def structural_edge_carrier(rel: str) -> str | None:
    """The SNAPSHOT carrier an edge of relation ``rel`` has, if any.

    ``"endpoint-snapshot"`` — the endpoint Point's own record is the carrier
    (`DERIVABLE_STRUCTURAL_RELS`, resurrected by
    `entities._upsert_point_edges`), so an edge the lane mints survives a
    rebuild when that record already carries the same link.

    ``None`` — the endpoint snapshot carries no such link. ⛔ THIS IS NOT "no
    carrier at all" any more (#9553 class 4): :func:`structural_edge_record_carrier`
    answers the RECORD half. Read the two together; a `None` here reads "no
    snapshot carrier", never "nothing carried it".

    ⚠️ And do NOT read the sibling as "every write is carried": it answers
    `"record"` for the whole lane write set (`RECORD_CARRIED_STRUCTURAL_RELS`),
    while the EMISSION is per write and declines a `:Source` endpoint —
    `SOURCE_ENDPOINT_CANONICAL_RELS` names the two predicates whose canonical
    shape that hits (`aboutDocument`, `aboutSource`). The function answers per
    CARRIER; the decline is `_record_addressable`'s, reported through
    `projection._log_identity_skip`.

    DERIVED from ``DERIVABLE_STRUCTURAL_RELS`` — the one set the replay engines
    read — rather than a second hand-maintained table, so adding a rel to that
    set moves this answer with it and the lane's per-relation claim cannot
    drift from replay's actual behaviour.
    """
    return "endpoint-snapshot" if rel in DERIVABLE_STRUCTURAL_RELS else None


#: The node labels a `DirectEdgeCreated` descriptor's endpoints can address on
#: REPLAY: pass-2b's `DirectEdgeCreated` leg sweeps the four epistemic labels
#: (`Point`, `Subject`, `Object`, `Event`) plus `Source`, probing `p.id IN $ids`
#: (`projection/__init__.py`, "fold `DirectEdgeCreated`"). `:Source` carries its
#: canonical `id` (#15702 slice 2), so an `aboutDocument`/`aboutSource` edge or a
#: `:Source`-anchored `references` edge is addressable on both rebuild routes.
RECORD_ADDRESSABLE_EDGE_LABELS = frozenset(
    {"Point", "Subject", "Object", "Event", "Source"})

#: The same four labels as an ORDERED tuple. `EPISTEMIC_LABELS`
#: (`tortoise/live.py`) is the fold's sweep order — Point-first — and the two
#: must agree, because a node carrying two labels must resolve to the SAME one
#: on the write, the transfer and both replay routes (the first-wins rule
#: `_epistemic_label` applies in `sdk.supersede_point`'s 2a leg). Pinned to the
#: fold's own tuple by `tests/test_9836_id_addressed_repoint.py`.
EPISTEMIC_LABEL_ORDER = ("Point", "Subject", "Object", "Event")

#: The structural predicates this lane now JOURNALS a `DirectEdgeCreated` for
#: (#9553 class 4) — the whole lane write set, as a LITERAL: derived from
#: `STRUCTURAL_EDGE_LANE_PREDICATES`, every assertion about it would be a
#: tautology, so the drift test compares the two and adding a predicate to either
#: mint must classify it here, by hand.
#:
#: ⛔ "CARRIED" IS A PRODUCER STATEMENT, NOT A PROMISE ABOUT EVERY WRITE. The
#: emission is per WRITE and declines an endpoint the replay fold cannot address
#: (`:data:`RECORD_ADDRESSABLE_EDGE_LABELS` — a `:Source`, or a node whose value
#: is not its `id`), warning once per relation. Which predicates that hits most
#: is named in :data:`SOURCE_ENDPOINT_CANONICAL_RELS`.
RECORD_CARRIED_STRUCTURAL_RELS = frozenset({
    "performs", "produces", "authoredBy", "ownedBy", "managedBy",
    "hasMember", "holdsRole", "memberOf", "reportsTo", "participatesIn",
    "hasPart", "related", "dependsOn", "references", "wasDerivedFrom",
    "aboutSubject", "aboutObject", "aboutEvent", "aboutPoint", "aboutAction",
    "aboutDocument", "aboutSource",
    # #15147 S4: the decision menu MUST be here or it is live-only — the edge
    # would exist until the next `rebuild_all` and then vanish, taking "what did
    # we weigh" with it. Registered in the same change that made it writable
    # (the rule this set's docstring states: "adding a predicate to either mint
    # must classify it here, by hand"). Its target is always an `:Event`, which
    # is addressable by the fold's id sweep, so the emission is never declined.
    "consideredIn",
    # #15642 (owner ruling 2026-12-09): the operating-model relations. Same rule
    # as the row above — each is classified here in the change that made it
    # writable, or the edge is live-only and a `rebuild_all` loses "who does what
    # for whom", which is the whole point of the addition. Their endpoints are
    # the ordinary epistemic labels the pass-2b sweep addresses, so the emission
    # is never declined (unlike the `:Source`-targeted rows below).
    "realises", "serves", "access",
    # #17200: `tests` is structural and record-carried like the rows above; an
    # unlisted predicate is live-only and a rebuild would delete it.
    "tests",
    # #15195: the decision SELECTION — `(entity)-[:selectedIn]->(:Event)`, one edge
    # per chosen option, so several (or none) are expressible. It is here for the
    # same reason as `consideredIn` above: an unlisted predicate is live-only, and
    # the next `rebuild_all` would silently delete what the decision chose. Its
    # target is always an `:Event`, so the fold's id sweep always addresses it.
    "selectedIn",
})

#: The lane predicates whose CANONICAL target is a `:Source`, and which are
#: therefore usually declined at the write — NAMED, and deliberately NOT excluded
#: from :data:`RECORD_CARRIED_STRUCTURAL_RELS`, because the exclusion was
#: measurably wrong in both directions and a peer review caught it:
#:
#:   * `create_edge` type-checks ONLY `aboutDocument`'s target
#:     (`about_document_target_reason`), so an `aboutSource` between two
#:     epistemic endpoints IS journaled and record-carried (measured);
#:   * `create_about_edge` type-checks none, so `aboutDocument` between two
#:     Points is journaled too (measured).
#:
#: So these two are carried exactly like every other predicate, including their
#: CANONICAL `:Source` shape (`(Point)-[:aboutDocument]->(a document :Source)`)
#: now that pass-2b sweeps `:Source` by its canonical `id`.
#:
#: `TAGGED` is the ONE family with no carrier at all: no record `tag` table for
#: `relation.tgt_key`'s composite FK, and `_sync_tags` reaches neither this lane
#: nor this producer (nor a warning) — declared in `04-projection.md` §3 and
#: doc 08 §R5.
SOURCE_ENDPOINT_CANONICAL_RELS = frozenset({"aboutDocument", "aboutSource"})

assert STRUCTURAL_EDGE_LANE_PREDICATES == RECORD_CARRIED_STRUCTURAL_RELS, (
    "every predicate this lane can write must be carried by the producer — a new "
    "one needs the emission classified, not silently left out")
assert SOURCE_ENDPOINT_CANONICAL_RELS <= RECORD_CARRIED_STRUCTURAL_RELS


def structural_edge_record_carrier(rel: str) -> str | None:
    """The RECORD carrier this lane emits for an edge of relation ``rel``.

    ``"record"`` — the mint journals a flat `DirectEdgeCreated` descriptor
    (`{src, tgt, edge_type, source_label, target_label}`) next to the edge, which
    pass-2b re-creates on a journal-sourced rebuild and which
    `record_projection` materialises as a `relation` row (the descriptor is
    §4.4's canonical shape, shared with `DirectEdgeRepoint`).

    ``None`` — not a predicate this lane writes.

    ⚠️ Per RELATION, and the emission is per WRITE: a write whose endpoint is not
    :data:`RECORD_ADDRESSABLE_EDGE_LABELS` or carries no addressable `id` (a
    legacy id-less `:Source`) is DECLINED at the mint and reported through
    `projection._log_identity_skip` (`absent_is_ordinary=False`,
    `drops_record=True`), which also RECORDS it. `"record"` therefore means
    "the producer carries this relation for the endpoints the record can
    address", not "every instance of it is carried" — and
    :data:`SOURCE_ENDPOINT_CANONICAL_RELS` names the two whose canonical shape is
    always declined.
    """
    return "record" if rel in RECORD_CARRIED_STRUCTURAL_RELS else None


#: The structural rels `TortoiseSDK.supersede_point`'s 2b leg MOVES from the old
#: point to the successor live. Mirrored from the writer's own
#: `sdk.SUPERSEDE_STRUCTURAL_RELS` (the single source of truth the MCP dry-run
#: preview also imports) and pinned equal by
#: `tests/test_9553_class4_structural_edge_records.py::test_the_supersede_transfer_set_matches_the_writer`.
#:
#: ⛔ WHY IT LIVES HERE. `rebuild_all`'s `DirectEdgeCreated` fold must not skip a
#: creation whose endpoint was superseded UNLESS a supersede actually MOVED that
#: edge — and leg 2b moves only the OUTGOING side. The fold cannot import
#: `tortoise.sdk` (cycle), so the set is mirrored and drift-pinned.
SUPERSEDE_TRANSFERRED_RELS = frozenset({
    "aboutSubject", "aboutObject", "aboutAction", "aboutEvent",
    "aboutPoint", "aboutDocument", "extractedFrom", "wasDerivedFrom",
})

#: The structural rels a supersede TRANSFERS whose target is addressed by the
#: node's OWN `id`, not by a name/url natural key (#9836).
#:
#: ⛔ WHY THIS IS A SEPARATE FAMILY, and not two more rows in
#: :data:`STRUCTURAL_REL_LABELS`. That map is `rel -> ONE label` and
#: :func:`stub_key` reads the label's key off the target's properties
#: (`name` for Subject/Object/Event/Point; `id` for Source since #15735, with
#: a `url` fallback only for pre-#15735 id-less nodes). Both facts hold for
#: the snapshot-derivable family and hold for NEITHER of these two:
#:
#:   * `aboutAction` is `Point -> Point` (ONTOLOGY §3.2, the legacy pre-v3.0
#:     Action edge) and a Point has no `name` — `stub_key` cannot mint a key for
#:     it, and the graph's `MATCH (x:Point {name:$key})` arm would never resolve
#:     one, which is the `aboutPoint` defect #10313 owns;
#:   * `wasDerivedFrom` is `Object -> Object` per ONTOLOGY §3.2, and its writers
#:     do NOT type-check (`create_derivation` and `create_edge` accept any
#:     resolvable pair), so its target label is not a function of the rel at all.
#:
#: Both are nevertheless MOVED by `supersede_point`'s 2b leg (they are in
#: :data:`SUPERSEDE_TRANSFERRED_RELS`) and, because they are not snapshot-
#: recreatable, neither `rebuild_all` pass-2 nor the `DirectEdgeCreated` fold puts
#: them back at the old point. So the whole 2b contract — journal the move,
#: replay the move — can be extended to them by addressing the target the way the
#: rest of the tree addresses it: by `id` for an EPISTEMIC node (the same sweep
#: the 2a-DIRECT leg runs, `EPISTEMIC_LABELS` on `p.id`) and by `url` for a
#: `:Source` (:data:`ID_ADDRESSED_TARGET_ADDRESSING` — a Source's identity IS its
#: url, and BOTH replay routes already resolve one that way). The descriptor
#: therefore carries the label it OBSERVED LIVE in `target_label`, which is the
#: field's own meaning on the structural route.
#:
#: ⛔ These are NOT in :data:`DERIVABLE_STRUCTURAL_RELS` and must never be added
#: there: that set is the snapshot-resurrection set, and a member is an edge
#: pass-2 re-creates at OLD from the point's immutable snapshot. Neither of these
#: is ever snapshot-recreated, so claiming membership would make the replay's
#: delete-leg guard reason about a resurrection that does not exist.
ID_ADDRESSED_STRUCTURAL_RELS = frozenset({"aboutAction", "wasDerivedFrom"})

#: label → HOW an ID-ADDRESSED descriptor's target is addressed (#9836): the
#: label's OWN identity property. The pair the descriptor carries is
#: ``(label, target[prop])``, and the SAME pair decides the graph's replay match
#: (`resolve_structural_target(..., by_id=/by_url=)`) and the key the record
#: resolves (`record_projection._endpoint_resolution` → the label's canonical
#: column), so a label listed here cannot be addressed one way on the graph and
#: another way in the record.
#:
#: ⛔ THE ADDRESSING IS A PROPERTY OF THE LABEL, NOT OF THE DESCRIPTOR, and the
#: label set is fixed — so a forged journal cannot ask for a resolution scheme
#: this map does not grant. It exists because "not addressable by `id`" is NOT
#: "not addressable": a `:Source` has no interesting `id` to match (its identity
#: is its `url`, `chk_source_node_key_is_contract_key`) and BOTH replay routes
#: already resolve one by url — the graph through
#: :func:`resolve_structural_target`'s ``by_url`` arm, the record through
#: ``relations.tgt_key``, which holds the Source's ``node_key`` (= its url). An
#: earlier revision of this lane read the id sweep's boundary as the family's
#: boundary and DECLINED a `:Source` target; the edge then moved live and
#: vanished on both rebuilds, which is the divergence class this lane exists to
#: remove (review P1, measured).
#:
#: ⛔ ``Source`` → ``url``, EVERYTHING ELSE → ``id``, and the split is the
#: tree's own, not this table's opinion:
#:
#:   * ``projection._CANONICAL_ENTITY_ID_PROPS`` declares ``id`` for Point,
#:     Subject, Object **and Event** (Event since #15734 — the last holdout),
#:     and ``url`` for a ``:Source``;
#:   * the record files every node under ``node_key``, and ``public.event``
#:     pins ``node_key = id`` since ``20261210000005_record_event_id_key.sql``,
#:     exactly as ``public.source`` pins ``node_key = url``;
#:   * ``live.EPISTEMIC_ID_KEYS`` orders ``id`` first for every epistemic label.
#:
#: The Event arm CHANGED in #15734, and the change is a repair rather than a
#: preference. It used to be ``eventId`` because
#: `entities._event_guarded_merge`'s SUFFIX branch MERGEd on the suffixed
#: ``eventId`` while the props kept ``id = <candidate>`` — two distinct Events
#: sharing one ``id``, so keying by ``id`` made the graph's replay see 2 nodes
#: and pointed the record at the OTHER Event's row. That writer bug is fixed at
#: the writer (`id` and `eventId` both follow the RESOLVED id) and the legacy
#: shape is healed on graph open (`projection._heal_event_identity`), so
#: ``eventId`` is now what it was always documented to be: the mirrored read
#: alias, never the addressing key. Keying this route by ``eventId`` while the
#: rest of the tree keys Event by ``id`` would re-open the divergence from the
#: other side.
ID_ADDRESSED_TARGET_ADDRESSING: dict[str, str] = {
    "Point": "id",
    "Subject": "id",
    "Object": "id",
    "Event": "id",
    # #15702 slice 2 — `:Source` joins the id-addressed family. It was the one
    # member addressed by its NATURAL key (`url`) because a Source had no
    # guaranteed `id` to address; that absence is exactly what this slice
    # removes. The descriptor emitter (`stub_key` / `id_addressed_target`) and
    # the record's twin map moved with it, so the graph's replay match and the
    # record's row resolution still name the same property.
    "Source": "id",
}

#: Every structural rel whose 2b transfer carries a `DirectEdgeRepoint`
#: descriptor — the SNAPSHOT-DERIVABLE family (key-addressed) plus the
#: ID-ADDRESSED family (#9836). This is the REPLAY leg's discriminator: the branch
#: that reads a descriptor's `tgt` as a target key rather than as a bare node id.
STRUCTURAL_REPOINT_RELS = (DERIVABLE_STRUCTURAL_RELS
                           | ID_ADDRESSED_STRUCTURAL_RELS)


#: Logged once per relation, not once per write: the decline is a DECLARED gap
#: ("this endpoint class has no record carrier"), and a per-write line on the
#: `references`/`about*` fan-out would bury every other log in the process. The
#: reason is stated at the code site and in `04-projection.md` §3 — never left to
#: be found. Also used by `TortoiseSDK._record_structural_edge` for the self-edge
#: skip, so the two per-write declines share ONE once-per-relation register.
#:
#: ⚠️ NAMED DECLINES LIKE THE ENDPOINT ONE GO THROUGH `_log_identity_skip`, not
#: through this register: that reporter is the package's ONE seam for "a record
#: was not written because an endpoint could not be addressed", it also RECORDS
#: the skip (`record_identity_skip`) so a run boundary can count it, and a second
#: register would make the same event visible in one place and invisible in the
#: other (#9827's review asked for exactly this seam). This set is left for the
#: SELF-EDGE skip alone, which is not an identity defect — both ids are fine, the
#: fold's `E2E-11.6` contract refuses the shape.
_RECORD_GAP_WARNED: set[str] = set()


def _record_addressable(end: Mapping[str, Any]) -> bool:
    """Can a `DirectEdgeCreated` descriptor address this resolved endpoint?

    TWO conditions, both the fold's rather than this module's invention:

    * the LABEL is one pass-2b sweeps (:data:`RECORD_ADDRESSABLE_EDGE_LABELS`);
    * the node really carries an `id` property — the fold's `WHERE p.id IN $ids`
      probe, exact. An `Event` resolved through its `eventId` branch is
      addressable only when the node really carries `id` (`_upsert_event` sets
      both; an eventId-only legacy node does not). A `:Source` may be resolved
      through its `url` branch while its canonical record identity is `id`; the
      descriptor uses that `id` via :func:`_descriptor_endpoint_key`.

    Reading `id` back from the resolved PROPERTIES is deliberate: the invariant
    "Event.id == eventId" is what `_upsert_event` writes, not what every node in
    every graph carries, and filing a descriptor for a node the fold will not
    find is exactly the record-richer-than-graph defect this gate exists to
    prevent.
    """
    if end.get("label") not in RECORD_ADDRESSABLE_EDGE_LABELS:
        return False
    props = end.get("properties") or {}
    ident = props.get("id")
    if not isinstance(ident, str) or not ident:
        return False
    if end.get("label") == "Source":
        return True
    return ident == end.get("value")


def _descriptor_endpoint_key(end: Mapping[str, Any]) -> Any:
    """The key a `DirectEdgeCreated` descriptor carries for an endpoint."""
    if end.get("label") == "Source":
        return (end.get("properties") or {}).get("id") or end.get("value")
    return end.get("value")


@dataclass
class _EdgeEndpointFilter:
    """One-shot typed endpoint constraint bound to a single create_edge call."""

    projection: Any
    source_id: str
    target_id: str
    predicate: str
    source_label: str | None = None
    target_label: str | None = None
    consumed: bool = False
    call_id: object | None = None

    def consume(
        self,
        projection: Any,
        source_id: str,
        target_id: str,
        predicate: str,
        call_id: object,
    ) -> tuple[str | None, str | None]:
        if (
            self.consumed
            or self.projection is not projection
            or self.source_id != source_id
            or self.target_id != target_id
            or self.predicate != predicate
        ):
            return None, None
        self.consumed = True
        self.call_id = call_id
        return self.source_label, self.target_label


_EDGE_ENDPOINT_FILTER: ContextVar[_EdgeEndpointFilter | None] = ContextVar(
    "edge_endpoint_filter", default=None,
)
_ACTIVE_EDGE_CALL: ContextVar[object | None] = ContextVar(
    "active_edge_call", default=None,
)


@contextmanager
def _scoped_edge_endpoints(
    projection: Any,
    source_id: str,
    target_id: str,
    predicate: str,
    source_label: str | None = None,
    target_label: str | None = None,
):
    """Bind source/target labels to one create_edge invocation."""
    canon_pred = "access" if predicate == "uses" else predicate
    scope = _EdgeEndpointFilter(
        projection=projection,
        source_id=source_id,
        target_id=target_id,
        predicate=canon_pred,
        source_label=source_label,
        target_label=target_label,
    )
    token = _EDGE_ENDPOINT_FILTER.set(scope)
    try:
        yield scope
    finally:
        _EDGE_ENDPOINT_FILTER.reset(token)


def _structural_edge_write_scope():
    """The §17.1 declaration for the structural-edge lane's ONE statement.

    Lazy import on purpose: `tortoise.projection` imports THIS module, so a
    module-level import would be circular (the same reason `state.py`'s
    ``_onboarding_write_scope`` imports late, #9121).
    """
    from tortoise.projection import _cache_write_authorized

    return _cache_write_authorized(STRUCTURAL_EDGE_WRITE_LANE)


class _EdgeHandlers:
    """Mixin: edge creation, about edges, source linking, edge stats."""

    def _repoint_operator_hops(self, supersede_last, operator_created_seq):
        """Fold chronological supersessions identically live and on rebuild."""
        from tortoise.security import validate_rel_type

        def _op_would_collapse(
                _op_id: str, _oid: str, _nid: str,
                _by_node: dict[str, set],
                _typed_pairs: set[tuple[str, str]]) -> bool:
            _new_idxs = _by_node.get(_nid, set())
            if not _new_idxs:
                return False
            if ((_op_id, _oid) not in _typed_pairs
                    and (_op_id, _nid) not in _typed_pairs):
                return False
            _union = _by_node.get(_oid, set()) | _new_idxs
            return (0 in _union
                    and any(_i is not None and _i != 0
                            for _i in _union))

        # #2423 + #14894: replay operator edges HOP-BY-HOP in journal
        # order with the SAME collapse guard as live's 2a / 2a-INPUT.
        # When moving old→new would leave new_id occupying more than
        # one slot of the operator (the motivating-correction shape),
        # keep old's edges on the superseded prior as provenance
        # instead of re-pointing them (§3.1). Hop-by-hop — not
        # _final — is load-bearing: a fold skipped at one hop leaves
        # the edge on the intermediate prior where a later hop sees
        # only the other slot; resolving every fold to _final would
        # re-point it anyway and diverge from live.
        for _hseq, _hev in sorted(
                supersede_last.values(), key=lambda _item: _item[0]):
            oid = _hev.get("id")
            nid = _hev.get("new_id")
            if not isinstance(oid, str) or not isinstance(nid, str):
                continue
            if oid == nid:
                continue
            # ⛔ The CANONICAL operator population, not ``is_operator``
            # alone — the same disjunction the live 2a leg reads (#10418
            # review P3).
            typed_rows = self.g.query(
                "MATCH (op:Point)-[r]->(old:Point {id:$id}) "
                "WHERE (op.is_operator = true OR op.op_type IS NOT NULL) "
                "RETURN op.id, type(r), r.idx, ID(r), op.label",
                params={"id": oid},
            ).result_set
            input_rows = self.g.query(
                "MATCH (old:Point {id:$id})-[ri:INPUT]->(op:Point) "
                "WHERE (op.is_operator = true OR op.op_type IS NOT NULL) "
                "RETURN op.id, ri.idx, ID(ri), op.label",
                params={"id": oid},
            ).result_set
            if not typed_rows and not input_rows:
                continue
            _cand_ops = {
                row[0] for row in typed_rows
                if isinstance(row[0], str)}
            _cand_ops |= {
                row[0] for row in input_rows
                if isinstance(row[0], str)}
            _slot_rows = self.g.query(
                "MATCH (op:Point) WHERE op.id IN $op_ids "
                "AND (op.is_operator = true OR op.op_type IS NOT NULL) "
                "WITH op "
                "MATCH (op)-[r]-(p) "
                "WHERE (p.id = $old_id OR p.id = $new_id) "
                "AND type(r) IN ['IMPL','NAND','hasPart','coherence','INPUT'] "
                "RETURN op.id, p.id, r.idx, type(r)",
                params={"op_ids": sorted(_cand_ops), "old_id": oid,
                        "new_id": nid},
            ).result_set
            _slots: dict[str, dict[str, set]] = {}
            _typed_pairs: set[tuple[str, str]] = set()
            for _op_id, _pid, _idx, _rtype in _slot_rows:
                _slots.setdefault(_op_id, {}).setdefault(
                    _pid, set()).add(_idx)
                if _rtype != "INPUT":
                    _typed_pairs.add((_op_id, _pid))

            collapsed_ops = {
                _op_id for _op_id, _by_node in _slots.items()
                if _op_would_collapse(
                    _op_id, oid, nid, _by_node, _typed_pairs)
            }
            repointed_seen: set[tuple] = set()
            for row in typed_rows:
                op_id, rtype, idx, rid = (
                    row[0], row[1], row[2], row[3])
                op_label = row[4] if len(row) > 4 else None
                # Validate ONLY the rel type here.
                validate_rel_type(rtype)
                if op_label == "alreadyDecided":
                    continue
                op_seq = operator_created_seq.get(op_id)
                if op_seq is not None and op_seq > _hseq:
                    continue  # operator postdates the supersede
                if op_id in collapsed_ops:
                    continue
                # #2423 review P2-3 (id-reuse double-supersede):
                # dedupe on the exact (op, type, idx, new) key.
                key = (op_id, rtype, idx, nid)
                if key in repointed_seen:
                    continue
                repointed_seen.add(key)
                # #6180: MERGE, not CREATE — mirror live's 2a exactly.
                # null-idx merges on the bare pattern.
                if idx is None:
                    self.g.query(
                        f"MATCH (op:Point {{id:$op_id}}), "
                        f"(new:Point {{id:$nid}}) "
                        f"MERGE (op)-[:{rtype}]->(new)",
                        params={"op_id": op_id, "nid": nid},
                    )
                else:
                    self.g.query(
                        f"MATCH (op:Point {{id:$op_id}}), "
                        f"(new:Point {{id:$nid}}) "
                        f"MERGE (op)-[:{rtype} {{idx:$idx}}]->(new)",
                        params={"op_id": op_id, "nid": nid,
                                "idx": idx},
                    )
                self.g.query(
                    f"MATCH (op:Point {{id:$op_id}})-[r:{rtype}]->"
                    f"(old:Point {{id:$oid}}) WHERE ID(r)=$rid DELETE r",
                    params={"op_id": op_id, "oid": oid,
                            "rid": rid},
                )
            input_seen: set[tuple] = set()
            for row in input_rows:
                op_id, idx, rid = row[0], row[1], row[2]
                op_label = row[3] if len(row) > 3 else None
                if op_label == "alreadyDecided":
                    continue
                op_seq = operator_created_seq.get(op_id)
                if op_seq is not None and op_seq > _hseq:
                    continue  # operator postdates the supersede
                if op_id in collapsed_ops:
                    continue
                key = (op_id, idx, nid)
                if key in input_seen:
                    continue
                input_seen.add(key)
                # #6180 null-idx leg (mirror live's 2a-INPUT).
                if idx is None:
                    self.g.query(
                        "MATCH (new:Point {id:$nid}), "
                        "(op:Point {id:$op_id}) "
                        "MERGE (new)-[:INPUT]->(op)",
                        params={"nid": nid, "op_id": op_id},
                    )
                else:
                    self.g.query(
                        "MATCH (new:Point {id:$nid}), "
                        "(op:Point {id:$op_id}) "
                        "MERGE (new)-[:INPUT {idx:$idx}]->(op)",
                        params={"nid": nid, "op_id": op_id,
                                "idx": idx},
                    )
                self.g.query(
                    "MATCH (old:Point {id:$oid})-[ri:INPUT]->"
                    "(op:Point {id:$op_id}) "
                    "WHERE ID(ri) = $rid DELETE ri",
                    params={"oid": oid, "op_id": op_id,
                            "rid": rid},
                )

    def _record_structural_edges(self, rel: str, sources: list[dict],
                                 targets: list[dict], *, batch_id: str | None = None) -> None:
        """Hand the edges this mint just wrote to the RECORD producer (#9553).

        ONE producer for the lane's two mints, called with the endpoints
        `_resolve_entity` ALREADY returned — so the descriptor names the node the
        MERGE actually wrote to, not a re-resolution that a concurrent write could
        point elsewhere.

        The RECORDER is bound by the journal-owning door
        (`TortoiseSDK._get_proj` → `_bind_structural_edge_recorder`), because the
        journal handle lives there: a projection constructed on its own (a test,
        a replay engine, `FalkorProjection.from_uri`) has none and emits
        nothing, which is the pre-#9553 behaviour rather than a silent half-write.

        ⛔ AND A REPLAY NEVER EMITS, even on a BOUND projection. `apply()` and
        `rebuild_all`'s pass-2b drive `replay_about_links` → this very mint, on the
        SDK's own live projection — so without the guard a RECOVERY WRITE would
        append to the append-only journal it is reading: one `DirectEdgeCreated`
        per journaled link per rebuild, unbounded, built from the endpoints
        resolved AT REPLAY TIME (so any live↔replay drift becomes new durable
        truth). Measured before the guard: a journal of 4 records re-grew to 5, 6,
        7 over three successive `rebuild_all` runs. The journal is APPEND-ONLY; a
        rebuild reads it and never extends it — its standing is
        `docs/durability-posture.md`'s to state (`projection.replay_window_open`).

        ⛔ THE NEXT GATE IS THE FOLD'S OWN PROBE, not a guess. Pass-2b addresses a
        `DirectEdgeCreated` endpoint by sweeping `RECORD_ADDRESSABLE_EDGE_LABELS`
        (the four epistemic labels plus `:Source`) for `p.id IN $ids`, and the
        returned endpoint must actually carry an `id` property. Such a write is
        DECLINED (no partial descriptor) and REPORTED through the package's one
        skip reporter,
        `projection._log_identity_skip` (`absent_is_ordinary=False`,
        `drops_record=True`), rather than dropped in silence — the failure mode
        that let R5 sit. That seam also RECORDS the skip, so a run boundary can
        count what a rebuild will not restore instead of reading a log.
        """
        # #12943 (reopened, review cycle 2): RECORD THIS LANE'S TARGET TOO.
        # A structural edge is a live cache write that does NOT pass
        # `FalkorProjection.apply` — both mints (`create_edge` and the
        # about-lane) raw-`MERGE` under `_structural_edge_write_scope` — so
        # without this a process whose writes are edges registers NO target and
        # `metrics()['cache_write_targets']` reads `{}`, byte-identical to "this
        # process took no live cache write": the same illusion the registry
        # exists to end. This is the ONE producer both mints call, after the
        # MERGE, so it is the point where a write has LANDED rather than an
        # attempt. ⚠️ Read that precisely: the callers gate on `created`, and
        # `created` comes from `MERGE … RETURN count(*) > 0` — TRUE for an
        # idempotent re-MERGE of an edge that already existed (`create_edge`
        # says it itself: "there is no created-only gate"). So a repeated
        # `create_edge` is counted once per mint, which is defensible (a write
        # was issued and landed) but is NOT the stronger "only a genuinely new
        # row" claim this comment used to make (#12943 review cycle 3, P3).
        # Replay is excluded by the helper ITSELF, before any target is recorded
        # (a projection with no recorder still WROTE the cache, so the count must
        # not depend on the recorder gate below). The local `replay_window_open()`
        # check further down is the RECORDER's, and it sits AFTER that gate.
        # Lazy import: `tortoise.projection` imports THIS module, and this
        # mixin's `self` IS the projection. The helper is total and excludes a
        # replay itself.
        from tortoise.projection import note_live_write_target

        note_live_write_target(self)
        recorder = getattr(self, "_structural_edge_recorder", None)
        if recorder is None:
            return
        # Lazy import: `tortoise.projection` imports THIS module.
        from tortoise.projection import _log_identity_skip, replay_window_open

        if replay_window_open():
            # Expected and silent: a replay reconstructs a graph from records that
            # ALREADY describe these edges. Nothing is disclosed because nothing
            # is missing — the journal is the source, not a consumer.
            return
        for s in sources:
            for t in targets:
                for end in (s, t):
                    if not _record_addressable(end):
                        # `where` carries the reason, because the reporter's own
                        # message states the refused SHAPE (absent / non-str /
                        # NUL-bearing), and the shape is only half the story
                        # here: this endpoint may be perfectly well-formed and
                        # still unaddressable — e.g. a legacy `:Source` with no
                        # `id`, which the fold's `p.id IN $ids` probe cannot find.
                        _log_identity_skip(
                            f"structural edge {rel!r} {end.get('label')} "
                            "endpoint",
                            end.get("value"),
                            "id (record endpoint)",
                            where=(
                                "structural edge (mint): the fold sweeps "
                                f"{sorted(RECORD_ADDRESSABLE_EDGE_LABELS)} on "
                                "`p.id` only, so this endpoint is not "
                                "addressable — the edge is in the graph and no "
                                "`DirectEdgeCreated` is journaled (#9553 class "
                                "4, `04-projection.md` §3)"),
                            absent_is_ordinary=False,
                            drops_record=True,
                        )
                        break
                else:
                    recorder({
                        **({"batch_id": batch_id} if batch_id else {}),
                        "edge_type": rel,
                        "src": _descriptor_endpoint_key(s),
                        "src_label": s["label"],
                        "tgt": _descriptor_endpoint_key(t),
                        "tgt_label": t["label"],
                    })

    def _create_edges(self, p: dict) -> None:
        """Create typed edges for an operator Point. Auto-creates stub nodes
        for missing source endpoints referenced by short IDs (#6713).
        Operator endpoints may carry any of the four epistemic labels
        :Point/:Subject/:Object/:Event (#7902, owner ruling #7813) — the
        existence checks and edge MERGEs match all four
        (#7902 fold-parity: live create_operator writes the same typed +
        INPUT edges this replay does)."""
        op = p.get("operator")
        if not isinstance(op, dict):
            # #331 (review r4): a truthy non-dict operator value must
            # degrade to no edges, not AttributeError in op.get().
            return
        # #331 (review r3): .get() — a malformed operator dict without
        # op_type/inputs must degrade to no typed edges, not KeyError.
        # #12067: the third mechanism reuses the IMPL edge type (the mechanism of
        # record is the operator's `op_type`, and `sdk.create_operator` writes
        # `:IMPL` for `coherence`). Omitting it here minted INPUT edges ONLY on
        # replay, so a rebuilt graph priced a coherence operator as inert while
        # the live graph priced it — live/replay divergence, silently.
        # ⛔ READ the declaration, never restate it: this map and the writer
        # drifted once already, and the drift is silent (live and replay priced
        # the same operator differently). `ep.MECHANISM_REL_TYPES` is the single
        # home for the mechanism half; the composition spellings are the fold's
        # own.
        from tortoise.ep import MECHANISM_REL_TYPES as _MECH
        from tortoise.kind_pair_binding import (
            enforce_kind_pair,
            kind_coalesce_cypher,
        )
        rel_type = ({**_MECH, "composedOf": "hasPart", "decomposesInto": "hasPart",
                     "contains": "hasPart", "wraps": "hasPart"}
                    .get(op.get("op_type")))
        import logging as _logging
        _log = _logging.getLogger(__name__)
        # #7902: the operator endpoint may carry any of :Point/:Subject/
        # :Object/:Event (owner ruling #7813). The fold is the SHARED
        # live+replay writer, so its existence probes and edge MERGEs must
        # admit the same labels the live ``create_operator`` writer does —
        # otherwise a non-Point input is skipped (long id) or phantom-stubbed
        # (short id) on replay, diverging live from rebuilt.
        _epi_s = epistemic_disjunction("s")
        _kind_expr_s = kind_coalesce_cypher("s")
        _kp_label = p.get("label") or op.get("label")
        _kp_raw_dir = p.get("direction") or op.get("direction")
        _kp_dir_basis = p.get("direction_basis") or op.get("direction_basis")
        _kp_direction = (
            _kp_raw_dir if _kp_dir_basis not in ("semantics", "default") else None
        )
        _kp_source_kind: str | None = None
        _kp_source_label: str | None = None
        for idx, src in enumerate(op.get("inputs") or []):
            # #331 (review r4): non-string inputs members are malformed —
            # skip (len()/Cypher param would raise).
            if not isinstance(src, str):
                continue
            _src_kind: str | None = None
            _src_label: str | None = None
            # ponytail: auto-create stub if source endpoint doesn't exist.
            # Short numeric IDs are orphan refs from cross-file wiring scripts.
            if len(src) < 20:  # short IDs (non-ULID) are suspect
                # #7369 review r5 (P1): the stub CREATE below passes `src` as a
                # plain VALUE position, not a MERGE key, so the parameter
                # boundary DEGRADES an unwritable id to None and mints
                # `CREATE (s:Point {id:null})` — a node with no identity that
                # no later MERGE can ever match, left behind on every replay.
                # An unwritable id is not a stub worth minting, so skip the
                # edge exactly as the per-instance cap path below does.
                from tortoise.projection import _writable_id
                if not _writable_id(src):
                    _log.warning(
                        "input source %r is not a writable identity (empty, "
                        "or NUL/lone-surrogate bearing) — stub not created, "
                        "INPUT edge skipped",
                        src,
                    )
                    continue
                _rows = self.g.query(
                    "MATCH (s) WHERE " + _epi_s + " "
                    f"AND (s.id = $sid OR s.eventId = $sid) "
                    f"RETURN s.id, {_kind_expr_s}, labels(s)[0] LIMIT 1",
                    params={"sid": src}
                ).result_set
                exists = bool(_rows)
                if exists and len(_rows[0]) > 1 and isinstance(_rows[0][1], str):
                    _src_kind = _rows[0][1].strip() or None
                if exists and len(_rows[0]) > 2 and isinstance(_rows[0][2], str):
                    _src_label = _rows[0][2]
                if not exists:
                    # #329: bounded stub auto-creation — at the per-instance cap
                    # we STOP creating stubs and SKIP the edge to the missing
                    # node (fail-safe: no partial edge, no crash, warning logged).
                    if getattr(self, "_autocreated_stubs", 0) >= getattr(
                            self, "_max_autocreated_stubs", 500):
                        _log.warning(
                            "stub auto-creation cap reached (%d) — skipping "
                            "missing source %r (edge not created)",
                            getattr(self, "_max_autocreated_stubs", 500), src,
                        )
                        continue
                    self.g.query(
                        "CREATE (s:Point {id:$sid}) "
                        "SET s.content='[missing]', "
                        "    s.is_operator=false",
                        params={"sid": src}
                    )
                    self._autocreated_stubs = getattr(self, "_autocreated_stubs", 0) + 1
            else:
                # #1917: long IDs are presumed real ULIDs — never stub them.
                # A source that doesn't resolve would silently match nothing
                # in the MERGE below; warn instead of dropping the input.
                _rows = self.g.query(
                    "MATCH (s) WHERE " + _epi_s + " "
                    f"AND (s.id = $sid OR s.eventId = $sid) "
                    f"RETURN s.id, {_kind_expr_s}, labels(s)[0] LIMIT 1",
                    params={"sid": src},
                ).result_set
                exists = bool(_rows)
                if exists and len(_rows[0]) > 1 and isinstance(_rows[0][1], str):
                    _src_kind = _rows[0][1].strip() or None
                if exists and len(_rows[0]) > 2 and isinstance(_rows[0][2], str):
                    _src_label = _rows[0][2]
                if not exists:
                    _log.warning(
                        "input source %r (id length %d >= 20) does not "
                        "resolve to an existing epistemic node — INPUT edge "
                        "skipped",
                        src, len(src),
                    )
                    continue
            if idx == 0:
                _kp_source_kind = _src_kind
                _kp_source_label = _src_label
            elif _kp_label:
                # #11656 Pin 15: classify & count on operator replay fold.
                # NEVER raise and NEVER skip the MERGE below.
                _ns_fn = getattr(self, "get_installed_pack_namespaces", None)
                enforce_kind_pair(
                    predicate=_kp_label,
                    from_kind=_kp_source_kind,
                    to_kind=_src_kind,
                    from_label=_kp_source_label,
                    to_label=_src_label,
                    bound_ns=_ns_fn() if callable(_ns_fn) else None,
                    direction=_kp_direction,
                    replay=True,
                    stats=getattr(self, "_kind_pair_replay_stats", None),
                    mismatch_sink=getattr(self, "_kind_pair_replay_mismatches", None),
                    surface="OperatorAdded.replay",
                )
            if rel_type is not None:
                # Known op_type → typed edge + reverse INPUT
                self.g.query(
                    f"MATCH (o:Point {{id:$oid}}), (s) "
                    f"WHERE {_epi_s} AND (s.id = $sid OR s.eventId = $sid) "
                    "WITH o, s ORDER BY CASE WHEN s.id = $sid THEN 0 ELSE 1 END LIMIT 1 "
                    f"MERGE (o)-[:{rel_type} {{idx:$idx}}]->(s) "
                    f"MERGE (s)-[:INPUT {{idx:$idx}}]->(o)",
                    params={"oid": p["id"], "sid": src, "idx": idx},
                )
                # #5048: a MITIGATION point's edge is BIDIRECTIONAL live —
                # ``mitigate_operator`` writes ``(m)-[:IMPL]->(op)`` AND the
                # canonical reverse ``(op)-[:mitigated_by]->(m)`` — but the
                # ``OperatorAdded`` payload only names the IMPL direction, so
                # the reverse edge rode no record and the fold above rebuilt
                # only one half. ``compute_operator_weight`` reads
                # ``mitigated_by``, so a rebuild silently reverted w_eff to the
                # undecayed base (measured 0.5 -> 1.0, 1 -> 0 edges).
                #
                # The gate is the record's OWN stated non-operator identity
                # AND a strength a live writer could have written — the two
                # shared predicates, so the identity half and the edge half of
                # this record's replay agree by construction. A mitigation is a
                # NON-operator Point that carries an operator EDGE descriptor
                # solely so this fold can rebuild ``(m)-[:IMPL]->(op)``
                # (`#4937` — ``mitigated_by`` is canonical only from a
                # mitigation Point, NEVER a generic operator).
                #
                # Neither half alone is enough. The identity must be EXPLICITLY
                # false: ``not p.get("is_operator")`` is ALSO true when the key
                # is ABSENT, and the EventAPI / extractor / ingest producer
                # (`api.py::_point`) emits an ``OperatorAdded`` with no
                # ``is_operator`` at all — that widened every generic IMPL
                # operator on the main ingest path. And the strength must be
                # USABLE: the descriptor is attachable by any low-level producer
                # (``EventAPI.add_point(**fields)``), so descriptor-alone minted
                # the edge for a payload that was never a mitigation, while a
                # present-but-malformed strength is either dropped by the writer
                # or ignored at read time (#6151: the read degrades an unusable
                # strength to the fallback rather than raising). ``is False`` also excludes the
                # SDK's generic operator (``is_operator: true``) and
                # ``rebuild_all``'s #548 graph-only synthesis, whose
                # ``op_type``-bearing node may carry no flag.
                # ``rel_type == "IMPL"`` pins WHICH relation the record names
                # (the live writer hardcodes IMPL); the identity pins whether
                # its source is a mitigation. `o` is the mitigation Point, `s`
                # the operator it damps — matching the live writer's
                # direction, and ONTOLOGY §3.9's ``(op)-[:mitigated_by]->(m)``.
                #
                # NOT gated on ``s.is_operator = true``, deliberately, though
                # §3.9's hard rule (#2315) wants exactly that and
                # ``mitigate_operator`` enforces it. Measured: this fold is the
                # SHARED live+replay writer, and in `#329`'s stub case (a
                # mitigation whose short-id ``src`` does not resolve yet, so the
                # stub above is created ``is_operator=false``) the two engines
                # reach this MERGE with DIFFERENT origins — ``apply()`` folds the
                # mitigation before the operator exists and never re-attempts
                # the edge when it arrives, while ``rebuild_all`` pass-1a hoists
                # the operator first. The predicate therefore made rebuild mint
                # ``(op)-[:mitigated_by]->(m)`` where apply minted nothing: a
                # live!=replay divergence, and that invariant is the whole point
                # of this fold. The rule it would enforce concerns an edge
                # ONTOLOGY itself calls dead structure (no EP factor addresses a
                # non-operator), so the fold keeps its parity and the rule stays
                # with the SDK writer. Recorded on #5048 with the measurement.
                if (rel_type == "IMPL" and is_non_operator_payload(p)
                        and has_usable_mitigation_strength(p)):
                    self.g.query(
                        "MATCH (o:Point {id:$oid}), (s) "
                        "WHERE " + _epi_s + " AND (s.id = $sid OR s.eventId = $sid) "
                        "WITH o, s ORDER BY CASE WHEN s.id = $sid THEN 0 ELSE 1 END LIMIT 1 "
                        "MERGE (s)-[:mitigated_by]->(o)",
                        params={"oid": p["id"], "sid": src},
                    )
            else:
                # Unknown op_type → INPUT edge only (convention: source → operator)
                self.g.query(
                    "MATCH (o:Point {id:$oid}), (s) "
                    "WHERE " + _epi_s + " AND (s.id = $sid OR s.eventId = $sid) "
                    "WITH o, s ORDER BY CASE WHEN s.id = $sid THEN 0 ELSE 1 END LIMIT 1 "
                    "MERGE (s)-[:INPUT {idx:$idx}]->(o)",
                    params={"oid": p["id"], "sid": src, "idx": idx},
                )

    def _sync_tags(
        self,
        point_id: str,
        tags,
        *,
        concept_map: dict | None = None,
    ) -> dict:
        """Reconcile ``TAGGED`` edges for a Point against SKOS Topic ``:Concept``s (#485, #15782).

        Upgraded from flat ``:Tag`` nodes to ``:Concept`` nodes in ``cs_core:topics``:
        - Live writes supply resolved ``ConceptRecord`` entries in *concept_map*
          (from :class:`tortoise.concept_resolver.ConceptResolver`).
        - Replay of legacy ``Point.tags`` journals (``concept_map=None``) reuses
          any matching live ``:Concept`` in ``cs_core:topics`` or mints a
          deterministic ID via ``deterministic_concept_id("core:topics", norm)``
          (#3590 D9).
        - Replay of #15782 journals consults ``_replay_tag_concept_hints`` when
          *concept_map* is omitted so alias/proposal tags reuse the journaled Concept.
        - Zero orphan garbage collection (``#3856 OD-4``): untagged ``:Concept``
          nodes survive with their hierarchy, definitions, and ``altLabels`` intact.
        """
        if concept_map is None:
            hints_map = getattr(self, "_replay_tag_concept_hints", None)
            if isinstance(hints_map, dict) and isinstance(tags, (list, tuple)):
                pt_hints = hints_map.get(point_id)
                if pt_hints:
                    derived: dict = {}
                    for tag in tags:
                        if not isinstance(tag, (str, int, float, bool)):
                            continue
                        lbl = str(tag).strip()
                        if not lbl:
                            continue
                        lbl_l = lbl.lower()
                        matches = [
                            (et_seq, rec)
                            for et_seq, r_lbl, rec in pt_hints
                            if r_lbl == lbl or r_lbl.lower() == lbl_l
                        ]
                        if not matches:
                            continue
                        # Entries are seq-sorted. Whenever a replay seq is in
                        # force, resolve to the LATEST hint AT OR BEFORE that
                        # seq — a later snapshot must not leak backwards. This
                        # applies to rebuild_all's pass 2 as well: the
                        # point_tags timeline entry performs the final-snapshot
                        # sync at the point's last tag seq.
                        cur_seq = getattr(self, "_replay_seq", -1)
                        if isinstance(cur_seq, int) and cur_seq >= 0:
                            upto = [m for m in matches if m[0] <= cur_seq]
                            chosen = upto[-1][1] if upto else matches[0][1]
                        else:
                            chosen = matches[-1][1]
                        derived[tag] = chosen
                        derived[lbl] = chosen
                    if derived:
                        concept_map = derived
        return self._sync_entity_tags(
            "Point",
            point_id,
            tags,
            concept_map=concept_map,
        )

    def _sync_entity_tags(
        self,
        entity_label: str,
        entity_id: str,
        tags,
        *,
        concept_map: dict | None = None,
    ) -> dict:
        """Reconcile ``TAGGED`` edges for any of the 5 core entity layers (#15782)."""
        from tortoise.concept_cache import (
            DEFAULT_TOPIC_SCHEME_ID,
            DEFAULT_TOPIC_SCHEME_SLUG,
            TOPIC_ENTITY_LABELS,
            _ro_query,
        )
        from tortoise.ids import deterministic_concept_id, normalize_tag_name

        if entity_label not in TOPIC_ENTITY_LABELS:
            raise ValueError(f"unsupported entity label for TAGGED: {entity_label!r}")
        if not isinstance(tags, (list, tuple)):
            return {"matched": False, "wanted_cids": [], "added_cids": [], "removed_cids": []}

        if entity_label == "Event":
            entity_match = "MATCH (e:Event) WHERE e.id = $eid OR e.eventId = $eid "
        else:
            entity_match = f"MATCH (e:{entity_label} {{id:$eid}}) "

        # Read pre-existing TAGGED Concept IDs once so we can compute exact added/removed diffs
        # and detect whether the target entity exists at all.
        _ro_q = _ro_query(self.g)
        existing_rows = _ro_q(
            entity_match + "OPTIONAL MATCH (e)-[:TAGGED]->(c:Concept) RETURN count(e), collect(c.id)",
            params={"eid": entity_id},
        ).result_set
        entity_hits = int(existing_rows[0][0]) if existing_rows and existing_rows[0] else 0
        existing_cids = {
            cid for cid in (existing_rows[0][1] if existing_rows and len(existing_rows[0]) > 1 else ())
            if isinstance(cid, str) and cid
        }
        if entity_hits == 0:
            # Target absent (e.g. non-existent id or vanished during rebuild):
            # still validate non-primitive tags if any, else return without minting Concepts.
            for tag in tags:
                if not isinstance(tag, (str, int, float, bool)):
                    self.g.query(
                        entity_match + "RETURN $bad",
                        params={"eid": entity_id, "bad": tag},
                    )
            return {"matched": False, "wanted_cids": [], "added_cids": [], "removed_cids": []}

        wanted_cids: list[str] = []
        wanted_cid_set: set[str] = set()
        tag_labels_by_cid: dict[str, list[str]] = {}
        alias_mapped_cids: list[str] = []
        alias_mapped_set: set[str] = set()

        for tag in tags:
            if not isinstance(tag, (str, int, float, bool)):
                # Preserve FalkorDB's own ResponseError for non-primitive values (e.g. dicts).
                self.g.query(
                    entity_match + "MERGE (c:Concept {id:$tag}) MERGE (e)-[:TAGGED]->(c)",
                    params={"eid": entity_id, "tag": tag},
                )
                continue
            pref_label = str(tag).strip()
            norm_slug = normalize_tag_name(tag)
            if not pref_label or not norm_slug:
                continue
            raw_lower = pref_label.lower()

            rec = None
            if concept_map is not None:
                rec = concept_map.get(tag)
                if rec is None:
                    rec = concept_map.get(pref_label)

            if rec is not None:
                cid = rec.id
                scheme_id = rec.scheme_id
                scheme_slug = rec.scheme_slug or DEFAULT_TOPIC_SCHEME_SLUG
                slug = rec.slug
                c_pref = rec.pref_label
                alt_labels = list(rec.alt_labels)
                status = rec.status
                origin = rec.origin
                known_lbls = {
                    str(c_pref or "").strip().lower(),
                    *(str(a or "").strip().lower() for a in alt_labels if isinstance(a, str)),
                }
                if raw_lower not in known_lbls and norm_slug != slug and cid not in alias_mapped_set:
                    alias_mapped_set.add(cid)
                    alias_mapped_cids.append(cid)
            else:
                # Replay / legacy fallback: reuse existing live/draft/superseded Concept in
                # core:topics by slug/prefLabel/altLabel, or mint deterministic ID (#3590 D9).
                found = _ro_q(
                    "MATCH (c:Concept {schemeId:$scheme_id}) "
                    "WHERE coalesce(c.status, 'live') IN ['live', 'draft', 'superseded'] "
                    "AND (c.slug = $norm OR toLower(c.prefLabel) = $norm "
                    "OR toLower(c.prefLabel) = $raw_lower "
                    "OR $norm IN [a IN coalesce(c.altLabels, []) | toLower(a)] "
                    "OR $raw_lower IN [a IN coalesce(c.altLabels, []) | toLower(a)]) "
                    "RETURN c.id, c.slug, c.prefLabel, c.altLabels, c.status, c.origin "
                    "ORDER BY CASE coalesce(c.status, 'live') "
                    "  WHEN 'live' THEN 0 WHEN 'draft' THEN 1 ELSE 2 END, "
                    "  CASE WHEN c.slug = $norm THEN 0 ELSE 1 END, "
                    "  c.id "
                    "LIMIT 1",
                    params={
                        "scheme_id": DEFAULT_TOPIC_SCHEME_ID,
                        "norm": norm_slug,
                        "raw_lower": raw_lower,
                    },
                ).result_set
                if found:
                    cid, slug, c_pref, alts_raw, status, origin = found[0]
                    if status == "superseded":
                        seen_sup = {cid}
                        cur_cid = cid
                        for _ in range(10):
                            srow = _ro_q(
                                "MATCH (c:Concept {id:$cid}) "
                                "RETURN c.id, c.slug, c.prefLabel, c.altLabels, "
                                "c.status, c.origin, c.supersededBy",
                                params={"cid": cur_cid},
                            ).result_set
                            if not srow:
                                break
                            s_cid, s_slug, s_pref, s_alts, s_st, s_orig, s_by = srow[0]
                            cid, slug, c_pref, alts_raw, status, origin = (
                                s_cid, s_slug, s_pref, s_alts, s_st, s_orig
                            )
                            if (
                                s_st == "superseded"
                                and isinstance(s_by, str)
                                and s_by
                                and s_by not in seen_sup
                            ):
                                seen_sup.add(s_by)
                                cur_cid = s_by
                            else:
                                break
                    alt_labels = list(alts_raw) if isinstance(alts_raw, (list, tuple)) else []
                    scheme_id = DEFAULT_TOPIC_SCHEME_ID
                    scheme_slug = DEFAULT_TOPIC_SCHEME_SLUG
                else:
                    cid = deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, norm_slug)
                    scheme_id = DEFAULT_TOPIC_SCHEME_ID
                    scheme_slug = DEFAULT_TOPIC_SCHEME_SLUG
                    slug = norm_slug
                    c_pref = pref_label
                    alt_labels = []
                    status = "live"
                    origin = "runtime"

            lbls_for_cid = tag_labels_by_cid.setdefault(cid, [])
            if pref_label not in lbls_for_cid:
                lbls_for_cid.append(pref_label)

            self.g.query(
                entity_match
                + "MERGE (rev:Meta {key:'skos_revision'}) "
                + "MERGE (s:ConceptScheme {id:$scheme_id}) "
                + "ON CREATE SET s.slug=$scheme_slug, s.role='topic', "
                + "              s.governanceMode='open', s.title='Topics', rev.token=$revision "
                + "MERGE (c:Concept {id:$cid}) "
                + "ON CREATE SET c.schemeId=$scheme_id, c.schemeRole='topic', c.slug=$slug, "
                + "              c.prefLabel=$pref_label, c.altLabels=$alt_labels, "
                + "              c.status=$status, c.origin=$origin, rev.token=$revision "
                + "MERGE (e)-[:TAGGED]->(c)",
                params={
                    "eid": entity_id,
                    "revision": uuid4().hex,
                    "scheme_id": scheme_id,
                    "scheme_slug": scheme_slug,
                    "cid": cid,
                    "slug": slug,
                    "pref_label": c_pref,
                    "alt_labels": alt_labels,
                    "status": status,
                    "origin": origin,
                },
            )
            if cid not in wanted_cid_set:
                wanted_cid_set.add(cid)
                wanted_cids.append(cid)

        # Delete stale TAGGED edges to Concepts no longer in wanted_cid_set (NO Concept GC: OD-4).
        removed_cids: list[str] = []
        for old_cid in sorted(existing_cids - wanted_cid_set):
            self.g.query(
                entity_match
                + "MATCH (e)-[r:TAGGED]->(c:Concept {id:$cid}) DELETE r",
                params={"eid": entity_id, "cid": old_cid},
            )
            removed_cids.append(old_cid)

        # Clean up any legacy (:Tag) TAGGED edges on this entity when tags are re-synced,
        # and garbage-collect orphaned (:Tag) nodes without touching :Concept nodes (OD-4).
        stale_legacy = _ro_q(
            entity_match + "MATCH (e)-[:TAGGED]->(t:Tag) RETURN t.name",
            params={"eid": entity_id},
        ).result_set
        for row in stale_legacy:
            self.g.query(
                entity_match
                + "MATCH (e)-[r:TAGGED]->(t:Tag {name:$tag}) DELETE r "
                + "WITH t WHERE NOT (t)<-[:TAGGED]-() DELETE t",
                params={"eid": entity_id, "tag": row[0]},
            )

        added_cids = [cid for cid in wanted_cids if cid not in existing_cids]
        return {
            "matched": True,
            "wanted_cids": wanted_cids,
            "added_cids": added_cids,
            "removed_cids": removed_cids,
            "tag_labels_by_cid": tag_labels_by_cid,
            "alias_mapped_cids": alias_mapped_cids,
        }

    #: The cascading name path's label/rel order — Subject → Object → Event →
    #: Source → Point, then a Subject stub. Declared ONCE so the resolver, the
    #: live write and the replay cannot drift apart: this order IS the live
    #: semantics (first match wins), and it is what ``stub_key``'s replay keys
    #: were chosen for.
    _ABOUT_NAME_CASCADE = (
        ("Subject", "aboutSubject"),
        ("Object", "aboutObject"),
        ("Event", "aboutEvent"),
        ("Source", "aboutDocument"),
        ("Point", "aboutPoint"),
    )

    def resolve_about_link(self, entity_name: str
                           ) -> tuple[dict | None, list[int] | None]:
        """RESOLVE — without writing — the link the cascading name path produces.

        #8398 (review P1-2): ``_create_about_edges`` is the rel-IGNORING
        Subject→Object→Event→Source→Point cascade, so what it wires is not
        necessarily the caller's ``rel`` at all: ``create_event(aboutObject=
        "Acme")`` with no ``Acme`` node in the graph wired **aboutSubject** to a
        fresh Subject stub. Journaling that as ``how:"name"`` and re-running the
        cascade at replay made replay ask a LATER graph — once the caller
        registered the Object, the cascade answered ``aboutObject``. Measured on
        the shipped code: live ``[['aboutSubject', ['Subject'], 'Acme']]`` vs
        replay ``[['aboutObject', ['Object'], 'Acme']]`` — a different rel AND a
        different node, reported as success because ``_count_about_out`` only
        asks "is the source joined to anything".

        So the RESOLVED decision is journaled, pinned to the write that produced
        it. Returns ``(journal_link, target_internal_id)``:

        ``journal_link`` — ``{"rel", "how": "id", "targets": [<live endpoint>],
        "target_label", "resolve_key", "mint_if_absent"}``, the same ``how:"id"``
        vocabulary as an id-resolved link, plus what replay needs to repeat this
        exact decision instead of re-deriving it:

        * ``rel``/``target_label`` — the cascade's answer, PINNED. Replay must
          never re-run the cascade: it asks a different graph.
        * ``resolve_key`` — the natural key the live match used (``name``, or
          ``url`` for a document ``:Source``; ``stub_key``'s map, so live and
          replay agree on WHICH key identifies the label).
        * ``mint_if_absent`` — may replay CREATE the endpoint? True only when
          the endpoint live resolved IS the Subject stub (its id equals its
          name — the ``ON CREATE SET s.id=$name`` construction), because that
          is the one construction that may legitimately mint. A Subject live
          merely MATCHED is not a mint (see ``_resolve_about_edge_target``), and
          every other label is resolve-only live, so minting one at replay would
          fabricate a node live never had.

          ⚠️ **#3590 briefly retired the construction this flag describes, and
          that retirement was WITHDRAWN (#8398).** ``_mint_subject_stub`` was
          made resolve-only at that head, which made this flag inert on the
          Subject arm and left a journaled ``mint_if_absent: true`` replaying as
          a bare resolve — so a name no producer registered lost its link on
          every replay, including the ``how:"name"`` records an append-only
          journal cannot repair. The helper mints again, so the flag means what
          it says on BOTH arms (its own docstring records the reasoning and the
          shipped pins that depend on it). It is journaled ``true`` on the
          Subject-stub fallback below because that is the RECORD shape
          (``tests/test_8398_aboutobject_replay.py`` pins it).

        ``target_internal_ids`` — the FalkorDB internal ids the LIVE write must
        address, so the journal and the write come from ONE resolution rather
        than two reads that could disagree. A LIST because a name — or a
        document ``title`` — may legally have several carriers, and EVERY one of
        them is journaled in ``targets``: BOTH arms of ``_resolve_about_edge_target``
        (the name-keyed labels and the url-or-title-keyed document ``Source``)
        resolve all their carriers, so no arm pins an arbitrary row and live
        writes exactly what the record says. ``None`` for the stub fallback (no
        node yet). ⛔ It MUST NEVER be journaled: internal ids die at rebuild.

        Returns ``(None, None)`` when the cascade wires nothing (an unwritable
        name — refused and logged, #7369).

        ⚠️ **Resolving PRE-fold means the ``Event`` arm can no longer match the
        record being written — DELIBERATELY (#8398, 5th review P2-2).** This call
        happens before the ``Event`` exists, so a name equal to the Event's OWN
        name (``create_event("SelfName", "event", aboutSubject="SelfName")``)
        now resolves to the ``:Subject`` arm — ``(Event)-[:aboutSubject]->
        (:Subject {id:"SelfName"})``, which SURVIVES a rebuild — where
        ``origin/main`` wired a self-``aboutEvent`` edge ``(Event)->(Event)``
        that was never journaled and which ``rebuild_all`` therefore LOSES. The
        change in live wiring is accepted: the retired self-edge could never
        survive a rebuild, and it is traded for a link whose record and edge
        come from ONE resolution (the property this method exists to keep —
        moving the resolution post-fold to restore the self-edge would let the
        record and the write disagree again). Pinned by
        ``test_a_name_equal_to_the_Events_OWN_name_resolves_to_the_SUBJECT_arm``.
        """
        for label, rel in self._ABOUT_NAME_CASCADE:
            link, internals = self._resolve_about_edge_target(
                entity_name, label, rel)
            if link is not None:
                return link, internals
        # ⛔ #12120 finding 1 (P1): RAW cascade MISSED — retry the SUBJECT arm over
        # the writer's folded key space BEFORE falling to the stub mint. The arms
        # above probe `{name: $name}`, i.e. the raw spelling only, while every
        # writer merges on `name` · `canonical_name` · `aliases` (raw and folded).
        # A mention of a registered Subject under a variant spelling therefore
        # missed the Subject arm and fell to the Subject-STUB fallback below. (The
        # stub no longer MINTS a twin — `_mint_subject_stub` resolves-or-mints —
        # but a stub-fallback link journals the mention's SPELLING as its target,
        # which replay cannot resolve: measured `targets: ["the owner"]`,
        # `mint_if_absent: true` for a mention of the registered "The Owner", i.e.
        # a live/replay divergence waiting for the node to be absent.)
        #
        # It sits AFTER the raw cascade on purpose: the raw arms keep their
        # precedence for every shape that resolves today (no cross-label
        # re-routing), and this runs only when NOTHING matched by raw spelling.
        # Live and replay move together (#9836): the record carries the RESOLVED
        # endpoint's id (`how:"id"`, `mint_if_absent: false`), so replay wires the
        # same node instead of re-deriving a stub from a spelling it does not hold.
        link, internals = self._resolve_subject_fold_target(entity_name)
        if link is not None:
            return link, internals
        # Nothing matched — live defaults to a Subject stub (label-agnostic
        # source). #2489 routed that mint through the SHARED helper
        # (_mint_subject_stub) so live wiring and rebuild replay produced
        # byte-identical stubs (one create path). ⚠️ #3590 made the helper
        # resolve-only for a while and that is WITHDRAWN: the stub is
        # name-KEYED, so its id is a pure function of the MERGE key and replay
        # reproduces it exactly — the mint D9 forbids is the OPAQUE one, not
        # this one (see the helper's docstring). ⛔ It is NOT covered upstream:
        # since #3590 D1 (RULED 2026-10-26) the SDK's Event door registers
        # NOTHING for a mention — "an unresolvable mention drops its link,
        # records the miss, and mints nothing" — so a NEW journal carries no
        # ``SubjectAdded`` for this name and DOES depend on this replay-time
        # mint. That mint writes `id` = `name` (the R1 shape): the residual is
        # #8914, not a producer duty the door discharges (#9876 review P2).
        #
        # `mint_if_absent` is True on purpose: it is the record's claim about
        # the construction this fallback names, and BOTH arms now honour it
        # (``resolve_structural_target(mint=…)``).
        from tortoise.projection import _log_identity_skip, _writable_id
        if not _writable_id(entity_name):
            _log_identity_skip("Subject stub", entity_name, "name (MERGE key)")
            return None, None
        return ({
            "rel": "aboutSubject",
            "how": "id",
            "targets": [entity_name],
            "target_label": "Subject",
            "resolve_key": entity_name,
            "mint_if_absent": True,
        }, None)

    def _resolve_subject_fold_target(self, target_name: str
                                     ) -> tuple[dict | None, list[int] | None]:
        """The FOLDED-union retry for the Subject arm: raw first, then the writer's key.

        #12120 finding 1 (P1). See the call site in :meth:`resolve_about_link` for
        why this exists and why it runs only after the raw cascade.

        ⛔ It asks the WRITER'S question through the WRITER'S function —
        :func:`entity_identity._live_holders_same_entity`, the same call the create
        door makes — not a hand-written MATCH over the same spellings. Review at
        this head measured why the spelling set alone is a NARROWER question in two
        directions, both reachable through normal journaled verbs:

        * **terminal** — ``apply_subject_supersession`` stamps
          ``status='superseded'``. Without the writer's live filter this arm
          attributed a variant mention to the BURIED incarnation, while the same
          record's ``subject`` fold records that name as having no live holder
          (``resolve_fold_name``) and ``resolve_or_mint`` would mint a new one. One
          record, two different answers about whether the entity exists.
        * **merged-away** — ``apply_entity_merge`` writes the candidate's folded
          name into the SURVIVOR's ``aliases`` and leaves the candidate live with
          its own ``canonical_name``, so BOTH match the spelling union. Live then
          wired and journaled a second about edge onto the carrier that
          ``_collapse_resolved_holders`` exists to say is "not the entity any
          more".

        Both are fixed by delegation: the collapsed, live-only holders ARE the
        answer to "which entity does this name land on".

        An ID-LESS legacy row is left out (no ``id`` to journal, and stamping one
        is the fold-time mint D9 forbids) — journaling its NAME as a target would
        write a record replay cannot follow, because replay resolves ``how:"id"``
        targets by ``id``/``eventId``, never by name (review P2 at this head).

        Every collapsed live holder is journaled in ``targets`` and written — the
        same rule the raw arm above applies to its own carriers, so live writes
        exactly what the record says and replay repeats it by id.

        Returns ``(journal_link, internal_ids)`` like every cascade arm, or
        ``(None, None)`` when no LIVE :Subject holds the folded name (the stub
        fallback below is then the honest arm, exactly as before this change).
        """
        from tortoise.entity_identity import _live_holders_same_entity
        holders, _name_props = _live_holders_same_entity(
            self.g, "Subject", target_name)
        ids = [str(h) for h in holders if h]
        if not ids:
            return None, None
        rows = self.g.query(
            "MATCH (e:Subject) WHERE e.id IN $ids "
            "RETURN ID(e), e.id, e.name ORDER BY ID(e)",
            params={"ids": ids},
        ).result_set
        if not rows:
            return None, None
        targets = [str(row[1]) for row in rows]
        internals = [row[0] for row in rows]
        # ``resolve_key`` is the resolved node's OWN stored name — the only value
        # the legacy repair (``resolve_structural_target``, a raw-NAME read) can
        # use to land on the same node again. The mention's spelling cannot: by
        # construction it is not on the node this folded match found, so a repair
        # keyed on it could only miss or land on an unrelated same-spelling node.
        resolve_key = str(rows[0][2]) if rows[0][2] else target_name
        # ``mint_if_absent`` is FALSE: live resolved an EXISTING node, so a replay
        # that cannot find it must report a failed link, never fabricate a stub
        # (the fabrication direction `_resolve_about_edge_target` already pins).
        return ({
            "rel": "aboutSubject",
            "how": "id",
            "targets": targets,
            "target_label": "Subject",
            "resolve_key": resolve_key,
            "mint_if_absent": False,
        }, internals)

    def _resolve_about_edge_target(self, target_name: str, label: str,
                                   rel: str
                                   ) -> tuple[dict | None, list[int] | None]:
        """One cascade attempt: resolve a NAMED node of ``label``; never writes.

        D10 (ONTOLOGY v3.15 §4.4/§9.5 Q1): a document is a ``:Source``, so the
        ``aboutDocument`` target is a document-bearing Source matched on ``url``
        (its identity key — the document id) or ``title`` (its display name,
        the old Document convention). The ``documentKind IS NOT NULL`` guard
        keeps a session/connector/provenance Source from ever becoming an
        ``aboutDocument`` target. The journaled ``resolve_key`` for that branch
        is the node's ``url``, so replay's ``resolve_structural_target`` (which
        matches ``:Source {url}``, url-keyed since #2489) reaches the same node
        even when LIVE matched by title.

        Returns ``(journal_link, internal_ids)``: ``internal_ids`` is EVERY
        FalkorDB internal id this attempt resolved (a name with several legal
        carriers resolves to all of them — see the ambiguity note in the
        non-``Source`` arm), or ``None`` when nothing matched. ⛔ Internal ids
        MUST NEVER be journaled: they die at rebuild.

        ⛔ **NEITHER arm may ``LIMIT`` its probe.** A name — and a document's
        ``title``, which is the same kind of mutable natural key (D2) — may be
        held by several carriers, and the retired ``_try_about_edge`` MERGE'd
        the edge against EVERY one of them. Both arms therefore resolve ALL
        carriers and journal all of them in ``targets``; the ambiguity notes in
        each arm are one argument, stated where the removal happened.
        """
        # #7369: `target_name` rides as a READ parameter here, and the engine
        # parses every parameter regardless of clause — an unwritable one
        # aborts the replay after the wipe just as a write would.
        from tortoise.projection import _log_identity_skip, _writable_id
        if not _writable_id(target_name):
            _log_identity_skip(
                "aboutDocument edge", target_name, "name (read parameter)")
            return None, None
        if label == 'Source':
            # ⛔ NEVER limit this probe either (review at b26bf2a2c). The
            # retired ``_try_about_edge`` limited only its EXISTENCE probe and
            # then MERGE'd the edge against EVERY matching document Source
            # (``WHERE (e.url = $name OR e.title = $name) AND e.documentKind IS
            # NOT NULL``), so a ``title`` held by several documents wired all of
            # them. ``LIMIT 1`` here made live wire ONE — and wrote that
            # backend-row-order pick into an append-only journal — so it cost
            # every other carrier an edge ``origin/main`` gave it. That is both
            # an undisclosed behaviour regression and the identical defect the
            # non-``Source`` arm below removes; a title is a mutable natural key
            # exactly as a name is (D2). Measured with three document Sources
            # sharing ``title="Same Title"``: ``LIMIT 1`` wired and journaled
            # one, the retired behaviour wired all three. So resolve ALL of
            # them, journal EVERY url, and write every one.
            # ⛔ #15702 slice 2 — the journaled target is the node's IMMUTABLE
            # canonical `id`, not its `url`. `url` is the LOOKUP property (this
            # probe still MATCHES on it — that is what a caller names a document
            # by), but the descriptor has to carry the key the node is addressed
            # by everywhere else, or the graph's replay match and the record's
            # row resolution would name two different properties for one node.
            # A descriptor written before this slice carries the url and still
            # resolves: `resolve_structural_target`'s `by_id` arm keeps a
            # labelled `url` fallback for exactly that population.
            rows = self.g.query(
                "MATCH (e:Source) WHERE (e.url = $name OR e.title = $name) "
                "AND e.documentKind IS NOT NULL "
                "RETURN ID(e), e.id, e.url",
                params={"name": target_name},
            ).result_set
            if not rows:
                return None, None
            # A carrier with no id has nothing to journal, and live-wiring it
            # would be an edge replay could never address — `url` alone is no
            # longer an identity. Kept aligned so the invariant ("the live edge
            # set IS the journaled `targets` set") is true by construction.
            targets = [eid for _i, eid, _u in rows if eid]
            internals = [row[0] for row in rows if row[1]]
            key = targets[0] if targets else None
            # A ``:Source`` is never a mintable stub here (aboutDocument is
            # resolve-only, D10 B1), so this link makes no mint claim.
            mint = False
        else:
            # ⛔ NEVER limit this probe (review at 2b9626072). A name is a
            # mutable natural key (D2: two live carriers are legal), and the
            # retired ``_try_about_edge`` MERGE'd the edge against EVERY
            # same-name carrier. The probe here was ``LIMIT 1``: live wired one
            # arbitrary carrier, that backend row-order pick was written into an
            # append-only journal, and live and replay then ran OPPOSITE
            # policies (live guessed; replay refused via
            # ``_refuse_ambiguous_target``). It also cost every OTHER carrier an
            # edge it used to get. ``LIMIT 2`` is not a fix either — it tells
            # one from many but still truncates at the third carrier, so live
            # would disagree with the retired behaviour AND with its own
            # journal. So resolve ALL of them: every endpoint is journaled in
            # ``targets`` (already a list, the id path journals several values
            # the same way) and every one of them is written. Nothing is picked,
            # so nothing arbitrary is pinned, and live writes exactly what the
            # record says. The ``Source`` arm above applies the SAME rule to a
            # title — it carried the identical ``LIMIT 1`` until review at
            # b26bf2a2c.
            rows = self.g.query(
                f"MATCH (e:{label} {{name:$name}}) "
                "RETURN ID(e), coalesce(e.id, e.eventId, e.name)",
                params={"name": target_name},
            ).result_set
            if not rows:
                return None, None
            key = target_name
            targets = [ident for _i, ident in rows if ident]
            # ⛔ Mint ONLY when the endpoint live resolved IS the stub (review
            # at 2b9626072): the stub construction is
            # ``MERGE (s:Subject {id:$id}) ON CREATE SET s.name=$name`` with
            # ``id := name`` (#15736), so its id equals its name. Keying the
            # claim on the LABEL alone
            # claimed a mint for a Subject live merely MATCHED — measured: a
            # link to the existing real Subject ``sub-6772…`` journaled
            # ``mint_if_absent: true``, and a replay where that Subject was
            # absent minted a duplicate same-name stub (``id == name``) and
            # reported ``wired=1, failed=0``. That is
            # ``derived == replay(journal)`` broken in the FABRICATION
            # direction — the invariant this whole path exists to establish.
            mint = label == "Subject" and any(
                ident == target_name for _i, ident in rows)
            # Same alignment as the ``Source`` arm: the live edge set is exactly
            # the journaled ``targets`` set. (``name`` is the MATCH key on this
            # arm, so ``coalesce`` can never be empty here — the filter is for
            # the invariant, not for a reachable case.)
            internals = [row[0] for row in rows if row[1]]
        return ({
            "rel": rel,
            "how": "id",
            "targets": targets,
            "target_label": label,
            "resolve_key": key,
            "mint_if_absent": mint,
        }, internals)

    def _create_about_edges(self, source_id: str, entity_name: str) -> dict | None:
        """Link entity (Point, Document, Event, or Object) to a named entity.

        Auto-detects entity type from the legacy flat aboutEntities list.
        Tries Subject → Object → Event → Source → Point (``_ABOUT_NAME_CASCADE``),
        creates a Subject stub if none matched.
        ONTOLOGY v2.5 §2.2: Point/Doc/Event → Subject/Object/Action; Point/Doc → Event; Event → Point/Document.
        #125: source MATCH is label-agnostic so Document/Event sources work too.

        Returns the RESOLVED journal link (see ``resolve_about_link``) or
        ``None``: #8398's ``create_event`` seam journals it, so the record
        carries the rel/label this cascade actually produced rather than the
        caller's request and a promise to re-run the cascade later.
        """
        link, internals = self.resolve_about_link(entity_name)
        if link is None:
            return None
        self.wire_about_link(source_id, link, internals)
        return link

    def wire_about_link(self, source_id: str, link: dict,
                        target_internal: int | Sequence[int] | None) -> bool:
        """Write ONE resolved about link — the single construction for live.

        ``target_internal`` is the id (or, for a name with several legal
        carriers, the ids) ``resolve_about_link`` resolved; ``None`` means the
        live path must RESOLVE-OR-MINT the ``:Subject`` stub the cascade's
        fallback named (``_mint_subject_stub`` — the name-keyed construction
        live and replay share; the caller may have registered that name already,
        in which case this resolves that node. ⛔ NOT "the SDK door has normally
        registered it": since D1 (RULED 2026-10-26) the door mints nothing for a
        mention, so nothing is registered for an unregistered reference — the
        stub is what makes the link wire on both passes). Writing by the RESOLVED internal id — rather than
        re-matching the name inside the MERGE — is what makes the journaled link
        and the edge the same decision, with no second read that could answer
        differently. Every resolved id is written, so the live edge set is
        exactly the journaled ``targets`` set — and the return value is that
        write's MEASURED effect (the edge exists after the MERGE), never the
        loop's progress, so a target that is gone reports ``False``.
        """
        rel = link["rel"]
        if rel not in _ABOUT_REPLAY_RELS:
            raise ValueError(
                f"wire_about_link: {rel!r} is not an about* rel "
                f"({sorted(_ABOUT_REPLAY_RELS)})")
        if target_internal is None:
            target = _mint_subject_stub(self.g, link["resolve_key"])
            if target is None:
                return False
            internals: list[int] = [target[0]]
        elif isinstance(target_internal, int):
            internals = [target_internal]
        else:
            internals = list(target_internal)
        if not internals:
            return False
        wrote = False
        for n in self._resolve_entity(source_id, by_id=True):
            for internal in internals:
                rows = self.g.query(
                    f"MATCH (n:{n['label']} {{{n['key']}:$sid}}), (t) "
                    f"WHERE ID(t)=$tid MERGE (n)-[:{rel}]->(t) "
                    f"RETURN count(*)",
                    params={"sid": n["value"], "tid": internal},
                ).result_set
                # #8398 4th review P2-3: the WRITE's own effect, not the loop's
                # progress. ``wrote = True`` used to be unconditional, so a target
                # the graph no longer holds — the MATCH half of the MERGE finds
                # nothing and the row is dropped — returned True for an edge that
                # was never created. Measured:
                # ``wire_about_link(ev, {"rel":"aboutObject"}, 999999)`` → True
                # while ``count(r) == 0``. This boolean is what feeds
                # ``wired += 1`` in ``replay_about_links``, i.e. it is the
                # difference between "the replay restored the link" and "the
                # replay reported it restored".
                # ⚠️ ``count(*)`` AGGREGATES, so a match-less MERGE still yields
                # ONE row holding 0 — the VALUE must be read, not the row count
                # (``bool(rows)`` alone would stay True).
                if rows and rows[0] and rows[0][0]:
                    wrote = True
        return wrote

    def create_about_edge(self, source_id: str, target_id: str, edge_type: str, *,
                          target_label: str | None = None,
                          emit_record: bool = True) -> bool:
        """Create a specific about* edge by source/target IDs. Validates edge type.
        
        Args:
            source_id: ID of source node (Point, Document, or Event)
            target_id: ID of target node
            edge_type: one of aboutSubject, aboutObject, aboutEvent, aboutPoint, aboutDocument
            target_label: restrict the target to this node label (#3586).
                ``None`` (default) keeps the historical label-agnostic id/eventId
                resolution — callers that deliberately wire a structural edge
                whose target label is not the one the rel implies (Point→Point
                ``aboutSubject`` transfer tests) must keep working. The about*
                name/handle seam passes ``STRUCTURAL_REL_LABELS[edge_type]`` so a
                value that collides with ANOTHER label's id/eventId cannot steal
                the rel from its intended target.
        
        Returns True if edge was created.
        """
        valid = _VALID_ABOUT_EDGE_PREDICATES
        if edge_type not in valid:
            raise ValueError(
                f"Invalid about edge type: {edge_type}. Must be one of "
                f"{sorted(valid)}")
        
        # Resolve endpoints via index-backed labeled lookups (issue #327).
        # Source predicate is id-only; target is id OR eventId (legacy OR-set),
        # optionally SCOPED to ``target_label`` (#3586) so the label-agnostic
        # union cannot let a same-spelling node of a different label win and
        # strand the intended target.
        sources = self._resolve_entity(source_id, by_id=True)
        # ⛔ #15702 slice 2 — `by_url` joins the target OR-set. A `:Source` used
        # to be reachable by `by_id` alone because its `id` WAS its `url`; now
        # the id is opaque, so a caller naming a document by its url (every
        # `create_event(aboutDocument=…)` call, and the `aboutDocument` contract
        # itself) would address nothing and wire no edge. `url` exists on
        # `:Source` only, so no other label's target resolution widens.
        targets = self._resolve_entity(
            target_id, by_id=True, by_eventId=True, by_url=True)
        if target_label is not None:
            targets = [t for t in targets if t["label"] == target_label]
        if not sources or not targets:
            return False
        # #11656: endpoint-kind binding gate on create_about_edge (uses resolved props).
        from tortoise.kind_pair_binding import enforce_kind_pair, extract_kind_from_props

        _ns_fn = getattr(self, "get_installed_pack_namespaces", None)
        _bound_ns = _ns_fn() if callable(_ns_fn) else None
        for s in sources:
            for t in targets:
                enforce_kind_pair(
                    predicate=edge_type,
                    from_kind=extract_kind_from_props(s.get("properties")),
                    to_kind=extract_kind_from_props(t.get("properties")),
                    from_label=s.get("label"),
                    to_label=t.get("label"),
                    bound_ns=_bound_ns,
                    surface="create_about_edge",
                )
        created = False
        # §17.1 (#9195): the about-lane's ONE mutating statement, DECLARED. Both
        # endpoints were just resolved by `MATCH` above, so this writes a bare
        # relationship and nothing else — the same shape and the same claim as
        # `create_edge`; read the block above `STRUCTURAL_EDGE_WRITE_LANE`.
        with _structural_edge_write_scope():
            for s in sources:
                for t in targets:
                    r = self.g.query(
                        f"MATCH (s:{s['label']} {{{s['key']}:$sv}}) "
                        f"MATCH (t:{t['label']} {{{t['key']}:$tv}}) "
                        f"MERGE (s)-[:{edge_type}]->(t) "
                        f"RETURN count(*) > 0",
                        params={"sv": s["value"], "tv": t["value"]},
                    )
                    if r.result_set and r.result_set[0][0]:
                        created = True
        # #9553 class 4: the RECORD carrier, emitted after the MERGE (the
        # `create_direct_edge` discipline — a crash between the write and the
        # emission is recovered by the retry's idempotent MERGE + emission, so
        # there is no created-only gate).
        if created and emit_record:
            self._record_structural_edges(edge_type, sources, targets)
        return created

    def replay_about_links(self, payload: dict, hard_delete_seqs=None,
                           seq: int | None = None) -> tuple[int, int]:
        """Re-wire the ``about*`` edges journaled WITH an ``EventRecorded`` record.

        #8398: ``create_event(aboutObject=…)`` wires its links as GRAPH EDGES,
        so they were never among the writes ``rebuild_all`` replays —
        ``derived == replay(journal)`` was false for exactly this class (a
        rebuild dropped the Event→entity links while ``create_operator``'s IMPL
        edges, which journal an ``OperatorAdded`` record, survived).

        ⚠️ **The CALLER must run this in a TRAILING SWEEP, after every entity
        registration has folded** — not inline in the record loop. The replay
        stream is filename order, not chronology (``sorted(os.listdir(…))``),
        and pass-1a hoists only ``PointAdded``/``OperatorAdded``: invoked inline,
        a rotated journal whose ``ObjectRegistered`` lands in a later file would
        replay this record while the target does not exist yet, and
        ``create_about_edge`` would return False and drop the link silently —
        the very defect this fixes. This mirrors ``edge_message_events``, which
        is buffered for the same reason ("making the target edge exist").

        ``how == "id"`` carries the values RESOLVED at write time, so replay
        repeats an exact endpoint instead of re-running the id-or-name cascade
        against a graph whose answers may differ (the drift this method exists
        to avoid).

        ⛔ **A name-path link is pinned, never re-derived (review P1-2).**
        ``create_event(aboutObject="Acme")`` with nothing named ``Acme`` wired
        ``aboutSubject`` to a fresh Subject stub, because the live name path is
        the rel-IGNORING cascade. Journaling that as ``how:"name"`` made replay
        run the cascade against the END-OF-JOURNAL graph — measured on the
        shipped code: live ``aboutSubject``→Subject vs replay
        ``aboutObject``→Object once the caller registered the Object. Different
        rel, different node, ``failed == 0`` (``_count_about_out`` only asks "is
        the source joined to anything"). So the writer now journals the RESOLVED
        decision — ``rel``, ``target_label``, ``resolve_key`` and
        ``mint_if_absent`` — and replay repeats THAT: the endpoint by id when it
        resolves, else the same label/key live matched on, minting only when the
        live construction minted.

        ``how:"name"`` is DEFENSIVE, not a legacy path with data behind it.
        ``aboutLinks`` is introduced by this unmerged change — it does not exist
        on ``origin/main`` and no released version writes it — so no journal in
        the wild can hold a ``how:"name"`` link. The only records that could
        were written by an earlier commit of THIS branch, which did journal
        ``{"rel", "value", "how": "name"}``; this branch is append-only too, so
        a journal written by such a build still replays. The branch therefore
        defends a form only this branch ever produced — delete it (and
        ``test_a_LEGACY_name_link_record_still_replays``) freely if it becomes
        dead weight. It is kept because dropping it would turn such a record
        into a counted loss rather than the pre-fix behaviour it had.

        Returns ``(wired, failed)`` — the caller reports ``failed`` so a rebuild
        that could not re-wire a journaled link is never silent. Every skip that
        costs a journaled link counts as ``failed``: a mystery ``how``, a ``rel``
        outside the set, a ``targets`` that is not a list, an empty ``targets``,
        a pinned link with an unusable ``target_label``, and a record whose id
        cannot address an Event at all (its links are counted, not dropped).
        "Wired" on the legacy ``name`` path is MEASURED, never assumed — but by
        the LINK's presence, not by ``rel``: a name link's own rel resolved to
        nothing at write time, so live wired whatever the rel-ignoring cascade
        found.

        ⛔ **A link whose TARGET the journal hard-deletes later is STALE, not
        lost (#8398 review).** ``hard_delete_seqs`` + ``seq`` are the replay's
        own hard-delete map (``journal_hard_delete_seqs``) and this record's
        seq; a target endpoint the journal hard-deletes at a later seq is
        SKIPPED — never counted as ``failed``, never re-minted — because live
        has no such edge either (``delete`` DETACH-DELETEs it) and a mint would
        FABRICATE a node the live graph no longer holds. This mirrors
        ``fold_deferred_entity_links`` (``entities.py``), which tests BOTH
        endpoints for exactly this reason, and it REUSES the same
        ``_hard_delete_suppresses`` predicate rather than re-deriving "stale".
        Measured at 208f96eb8 before this: ``create_event(aboutObject="Acme")``
        (Subject-stub fallback) → ``delete("Acme")`` → ``rebuild_all``
        RESURRECTED ``(:Subject {id:"Acme"})`` and its edge and reported
        ``wired=1, failed=0``; for an id-resolved ``Object`` target it instead
        reported one false failure with the warning "the target node was not
        restored by this replay … the live graph had these edges", both halves
        false.

        ``hard_delete_seqs is None`` means "no staleness information" (the
        ``apply``-style callers that see ONE record with no journal-wide view),
        which keeps the pre-existing behaviour exactly.
        """
        # The label-aware staleness helper lives next to its sibling reader; the
        # lazy import mirrors ``entities.py`` and avoids the import cycle.
        # ``_about_link_payload`` is the SHARED resolver for this record's
        # nested-vs-flat shape — imported from the same place so the gate that
        # decides whether this reader runs cannot drift from the rule below
        # (#8398 6th review P2).
        from tortoise.projection import _about_link_payload, _hard_delete_suppresses

        def _target_stale(endpoint_id, endpoint_label) -> bool:
            """True when the journal hard-DELETES this target AFTER ``seq``.

            ONE definition of "stale" (``_hard_delete_suppresses``), label-
            scoped, so a delete that cannot remove THIS label never suppresses
            the edge (#3722 cycle 6). ``seq is None`` disables the check.
            """
            if hard_delete_seqs is None or seq is None:
                return False
            return _hard_delete_suppresses(
                hard_delete_seqs, endpoint_id, endpoint_label, seq)

        # ⛔ Unwrap the NESTED record format ONLY when the inner dict actually
        # ADDRESSES this record (#8398, 5th review P2-1), through the ONE
        # resolver ``_about_link_payload`` — the same function the gate ahead of
        # this reader calls, so the two cannot disagree about which dict is the
        # payload (#8398 6th review P2). ``event`` is not a
        # reserved name on every writer (``EventAPI.add_event`` and the miner
        # journal ``{event: {id, …}}``; a caller PROP may legally be called
        # ``event``), so the two shapes are ambiguous at this key — and an
        # unconditional ``payload.get("event", payload)`` resolved the
        # ambiguity in the ONE direction that silently destroys journal data:
        # MEASURED at 742ff7246,
        # ``create_event("withprop", "event", event={"payload": "x"},
        # aboutObject=oid)`` writes the record
        # ``{"type": "EventRecorded", "id": "1a14…", "event": {"payload":
        # "x"}, "aboutLinks": [{"rel": "aboutObject", "how": "id",
        # "targets": ["obj-…"]}]}`` — the caller prop became ``inner``, so
        # ``source`` was ``None`` and this reader returned ``(0, 0)``: NO
        # count, NO warning, while the record demonstrably claimed a link. A
        # journaled link claim was discarded in the exact silence this method
        # exists to end.
        #
        # So: the nested form is authoritative only when its payload carries
        # the record's address (``id``/``eventId``, the two keys
        # ``_upsert_event`` reads). Otherwise the record IS the payload — its
        # own ``aboutLinks`` are read and the caller prop is inert data. The
        # residual ambiguity is removed at the WRITE end too (the SDK drops a
        # caller ``event`` prop at the Event door), but a journal written by
        # any other build must still be READ correctly: this reader cannot
        # assume the intake strip ran.
        inner = _about_link_payload(payload)
        source = inner.get("id") or inner.get("eventId")
        # The record's OWN link field wins when the nested payload has none: a
        # ``_journal_extra`` field is written at the RECORD's top level even
        # for a nested-shaped record, so reading only ``inner`` would hide it.
        links = inner.get("aboutLinks") or payload.get("aboutLinks") or []
        if not isinstance(source, str):
            # an unaddressable record still CLAIMED links; a (0, 0) here would
            # drop them without a signal — the class this fix exists to end
            return (0, len(links)) if isinstance(links, list) and links else (0, 0)
        if not isinstance(links, list):
            return (0, 1)
        wired = failed = 0
        for link in links:
            if not isinstance(link, dict):
                failed += 1
                continue
            rel = link.get("rel")
            if rel not in _ABOUT_REPLAY_RELS:
                # a journaled link this replay does not understand is a loss,
                # not a non-event — it must be counted, not skipped.
                # ⚠️ TRIPWIRE: if the writer ever gains a rel this set lacks,
                # this reports one failure per record on EVERY rebuild until the
                # set is extended. Fail-loud is the intended direction; the
                # remedy is to add the rel to ``_ABOUT_REPLAY_RELS``.
                failed += 1
                continue
            if isinstance(link.get("resolve_key"), str) and link.get("resolve_key"):
                # #8398 (review P1-2): a NAME-path link, PINNED to the rel/label
                # the live cascade produced. Replay must NEVER re-run the
                # cascade for these: the cascade is rel-ignoring, so it answers
                # whatever a LATER graph happens to hold (measured: live
                # aboutSubject/Subject, replay aboutObject/Object once the
                # caller registered the Object). Two steps, most-faithful
                # first: the endpoint live produced (by id), else the same
                # label/key live matched on — whose presence is a mint claim
                # only when ``mint_if_absent`` set it.
                label = link.get("target_label")
                key = link["resolve_key"]
                if (not isinstance(label, str)
                        or label not in _STRUCTURAL_LABEL_SET):
                    # Do NOT let a malformed record reach
                    # ``resolve_structural_target`` (it raises on an unsafe
                    # label — aborting a post-wipe replay).
                    failed += 1
                    continue
                # P2-8 (review at 2b9626072): a ``targets`` that is not a LIST
                # is malformed, and iterating it as a sequence walks a STRING
                # character by character — ``targets: "abcd"`` could WIRE to a
                # node whose id is one character and then "repair" the rest via
                # the key fallback, instead of counting the loss. Same
                # validation the ``how:"id"`` arm below already applies.
                targets = link.get("targets")
                if not isinstance(targets, list):
                    failed += 1
                    continue
                # #8398 4th review P2-2: an EMPTY ``targets`` journals NO
                # endpoint, so it is a malformed record and it is counted as one
                # loss HERE — before the key fallback below can "repair" it.
                # Measured before this boundary: a
                # ``{"targets": [], "resolve_key": "Ghost-True",
                # "mint_if_absent": true}`` record MINTED the ``:Subject``
                # ``Ghost-True``, wired an edge and returned ``(1, 0)`` — a
                # record that names no endpoint fabricating a node + edge and
                # reporting ``derived == replay(journal)`` clean, contradicting
                # this method's docstring. The sibling ``how:"id"`` arm counts
                # the same record as one loss, so the two arms disagreed about
                # the SAME record, and the fallback's own failure was the only
                # reason the ``else`` arm ever agreed with it.
                if not targets:
                    failed += 1
                    continue
                # #8398 review: drop the endpoints the journal hard-deletes
                # AFTER this record. A stale endpoint is not a loss and must
                # never be re-minted (``resolve_structural_target`` would mint
                # a Subject stub the live graph no longer has).
                key_stale = _target_stale(key, label)
                live_targets = [
                    value for value in targets
                    if not (isinstance(value, str)
                            and _target_stale(value, label))]
                if not live_targets:
                    # EVERY journaled endpoint was hard-deleted after this
                    # record: live has no such edge either, and the key fallback
                    # below must NOT mint one back. (``key_stale`` is not the
                    # test: a link whose endpoints are all stale is stale as a
                    # LINK, and repairing it by key would fabricate the node
                    # this very commit exists to stop fabricating.)
                    continue
                wired_before = wired
                for value in live_targets:
                    if (isinstance(value, str) and value
                            and self.create_about_edge(
                                source, value, rel, target_label=label)):
                        wired += 1
                # P2-2 (review at b26bf2a2c): account PER TARGET, exactly as
                # the ``how:"id"`` arm below does. Collapsing a multi-carrier
                # link into ONE boolean reported full success for a PARTIAL
                # loss — measured: three same-name ``:Event`` carriers in one
                # pinned link with one carrier gone returned ``(1, 0)`` while
                # only two of the three journaled edges existed, so a journaled
                # endpoint was lost with ``failed == 0`` and no warning. The
                # contract above is per journaled ENDPOINT ("every skip that
                # costs a journaled link counts as ``failed``"), not per link.
                # Counted over the LIVE endpoints only: a stale target is not
                # a missing one.
                missing = len(live_targets) - (wired - wired_before)
                if wired > wired_before:
                    failed += missing
                    continue
                # Nothing resolved by VALUE. The legacy repair — ask the ONE key
                # the record pinned — resolves AT MOST ONE node
                # (``resolve_structural_target`` refuses an ambiguous key), so
                # it is attempted once per LINK, never once per missing value:
                # run per value it would re-wire (and re-count) the same node
                # for every carrier that did not resolve, inventing wires. It
                # covers the one-value link whose value is not a resolvable id
                # (a url-keyed document Source), which is what it was added
                # for.
                # ⛔ A hard-deleted key must NOT reach here: the repair MINTS
                # when ``mint_if_absent`` (the Subject-stub fallback journals
                # exactly that), which is how a rebuild FABRICATED a node the
                # live graph had deleted.
                target = None
                if not key_stale:
                    target = resolve_structural_target(
                        self.g, label, key, rel,
                        mint=bool(link.get("mint_if_absent")))
                if bool(target) and self.wire_about_link(
                        source, link, target["internal"]):
                    wired += 1
                    # ... and it repaired exactly ONE of the missing values.
                    failed += max(missing - 1, 0)
                else:
                    # Every LIVE endpoint is a loss. ``missing`` is at least 1
                    # here — the empty-``targets`` record was counted and
                    # skipped above, and an all-stale link never reaches this
                    # arm — so there is no artificial floor left. Before #8398's
                    # 4th review this read ``max(missing, 1)`` (whose floor was
                    # the ONLY thing counting an empty ``targets``, and only
                    # when the fallback failed) beside a ``key_stale`` arm
                    # adding the same ``missing``: two arms, one verdict.
                    failed += missing
            elif link.get("how") == "id":
                targets = link.get("targets")
                if not isinstance(targets, list) or not targets:
                    failed += 1
                    continue
                # #8398 review: same staleness rule on the id-resolved form —
                # the target label is the one the rel implies.
                label = STRUCTURAL_REL_LABELS.get(rel)
                live_targets = [
                    value for value in targets
                    if not (isinstance(value, str)
                            and _target_stale(value, label))]
                if not live_targets:
                    # every journaled endpoint was hard-deleted after this
                    # record: live has no such edge, so this is not a loss
                    continue
                for value in live_targets:
                    ok = bool(value) and isinstance(value, str) and \
                        self.create_about_edge(
                            source, value, rel,
                            target_label=STRUCTURAL_REL_LABELS.get(rel))
                    if ok:
                        wired += 1
                    else:
                        failed += 1
            elif link.get("how") == "name" and isinstance(link.get("value"), str):
                # ⚠️ DEFENSIVE only — see "``how:"name"`` is DEFENSIVE" above:
                # no released version and no ``origin/main`` writes this form,
                # so only a journal written by an EARLIER COMMIT OF THIS BRANCH
                # can carry one. Such a link carries no resolved endpoint, so
                # replay has nothing to repeat but the rel-ignoring cascade.
                # The journal is append-only, so those records cannot be
                # repaired — they keep the pre-fix behaviour (and its drift)
                # rather than being silently counted as losses. New writes carry
                # ``resolve_key`` above.
                #
                # ⚠️ ``_create_about_edges`` is the rel-IGNORING
                # Subject→Object→Event→Source→Point cascade, and a "name" link is
                # one whose OWN rel resolved to nothing at write time — so live
                # did NOT wire ``rel`` either; it wired whatever the cascade
                # found. Measuring ``rel`` here would report failure for the
                # reproduction live just made (and would report failure on every
                # re-run of an already-wired link, because MERGE adds nothing).
                self._create_about_edges(source, link["value"])
                if self._count_about_out(source) > 0:
                    wired += 1
                else:
                    failed += 1
            else:
                failed += 1
        return (wired, failed)

    def _count_about_out(self, source: str) -> int:
        """Count the source's outgoing about edges — by ID only, never by name.

        The ``how: "name"`` success test (DEFENSIVE records only — see
        ``replay_about_links``: no released version writes that form). A name
        link's own rel resolved to nothing at write time, so the cascade is
        rel-ignoring and the honest question is only "did this record leave the
        Event joined to anything".

        ⛔ It is deliberately NOT "is the Event joined to a node carrying this
        VALUE": that is a name-keyed identity read, and #3633's guard refuses one
        from ``tortoise/projection/edges.py`` precisely because it reopens the
        route-then-refuse decision — identity resolves in ONE place
        (``tortoise/entity_identity.py``), not in a diagnostic.

        ⚠️ **What this can and cannot tell you.** ``_create_about_edges`` MINTS a
        Subject stub when nothing in the graph matches, so for any writable value
        a name link leaves an outgoing edge and ``failed`` is effectively
        unreachable — this count therefore does NOT detect a link that landed on
        a stub of the wrong label instead of the real target. On an Event that
        carries NO other about* edge it detects the two cases that are
        reachable: a cascade that produced no edge at all, and a value the
        cascade could not use. (That precondition is load-bearing — the sentence
        was unqualified before #8398's second review, and it is false on an
        Event that already carries any about* edge: measured ``wired=1,
        failed=0`` for a link nothing wired.) That is weaker than "the right edge
        is there", and it is what is available without the refused identity
        read.
        The direction of the error is OVER-counting ``wired``, never a false
        failure: a source that ALREADY carried another about* edge counts as
        wired even if this record's call was a no-op, so a no-op name link reads
        as success. (Stated the other way round before #8398's review P2-3, and
        it was backwards: this predicate can never report a GOOD link as failed —
        every writable value leaves an edge — so its only failure direction is a
        generous count. A false failure would train readers to ignore the
        warning, which is why the count errs toward success.)

        Idempotent: an already-wired source counts, so a re-run reports no
        failure that did not happen.
        """
        rows = self.g.query(
            "MATCH (s:Event) WHERE s.id=$sv OR s.eventId=$sv "
            # #6976: the predicate filters `s` and the next clause RE-BINDS it, so
            # without this `WITH s` the engine drops the predicate and counts
            # OTHER events' edges.
            "WITH s "
            "MATCH (s)-[r:aboutSubject|aboutObject|aboutEvent|aboutPoint|aboutDocument]->() "
            "RETURN count(r)",
            params={"sv": source}).result_set
        return int(rows[0][0]) if rows and rows[0] else 0

    def _link_source(self, point_id: str, source_ref: str | Sequence[str], source_kind: str | None = None, *, label: str = "Point", source_versions: dict[str, str] | None = None) -> None:
        """Link entity → Source via extractedFrom edge (Ontology v3.3).

        Creates stub Source if missing, keyed on url. ``source_kind`` defaults
        per-ref (``agentSession`` for ``session:`` refs, else ``document``) —
        connectors and the Document path pass specific values (github_issue,
        slack_message, linear_card, ...). ``label`` selects the source-side
        entity label — Point (default) or Source (the ``create_document``
        provenance caller, #394). D10 §4.4 makes the document node a
        ``:Source``, so no caller passes the retired ``Document`` label here.

        ``source_ref`` is **many-to-many** (ontology §3.3, amended #3263): a
        claim extracted from several sources carries one edge per source, so a
        list/tuple of refs is fanned out to N edges. Previously a list was not
        rejected but silently MERGEd a SINGLE Source whose ``url`` was an ARRAY
        (or, for the inferred path, stringified the list into a bogus
        ``session:['s1', 's2']`` ref) — a corrupt provenance node with no error.

        Session-provenance refs (`session:<id>`, written by the capture
        extractors) stamp `is_episodic=true` ON CREATE — the backfill's
        condition 4 (graph-scripts/backfill_is_episodic.py) treats
        Session-linked Sources as episodic; a new capture creating a
        flag-less Source would otherwise keep matching the one-time backfill
        (issue #1486). Non-session Sources (documents, connectors) are
        untouched.

        ``source_versions`` (#5256) maps a source ref — keyed by the Point's
        own RAW ``extractedFrom`` spelling, the journal-stable key — to the
        ``contentHash`` the Point was read from. It is **handed** to this writer
        by the caller — the LIVE create path resolves it from the Source; the
        REPLAY passes the value from the Point's own journaled snapshot
        (``sourceVersionTransit``, whose pairs are raw-ref keyed by the same
        contract). This method therefore NEVER
        reads ``s.contentHash`` itself: pass-2 resurrection calls the same
        writer, and the Source's hash may have advanced since live time
        (``_upsert_source``'s in-place bump is unjournalled, #5024), so reading
        it here would record a FALSE current. Absent / empty ⇒ no property at
        all (``ON CREATE SET r.sourceVersion = NULL`` is a no-op), never ``''``.
        """
        # #8171 (review P1): a ref that is neither a string nor a list/tuple of
        # them is NOT a source identity. `list(source_ref)` on a DICT yielded
        # its KEYS, and each key was minted as its own `:Source` — an INVENTED
        # provenance, which "is worse than none" (design contract #3). Measured
        # pre-fix: `{"url": ..., "kind": ...}` minted Sources named `url` and
        # `kind`, each with an `extractedFrom` edge. A per-member type check
        # cannot catch this — the keys ARE strings — so the gate has to be on
        # the CONTAINER. The doors that can validate ATOMICALLY do
        # (`create_entity`, `create_point`) and raise pre-write; this choke
        # point guarantees the remaining callers cannot fabricate whatever
        # they pass.
        if isinstance(source_ref, str):
            refs = [source_ref]
        elif isinstance(source_ref, (list, tuple)):
            refs = list(source_ref)
        else:
            return
        versions = source_versions or {}
        for raw_ref in refs:
            if not raw_ref or not isinstance(raw_ref, str):
                continue
            # #7951 R2-P2: a `session:<id>` edge whose ORIGINATING record
            # precedes a later `SessionDeleted` belongs to the incarnation the
            # delete `DETACH DELETE`d. Live, that delete severed the edge, and
            # a later record re-materialising a FRESH Source does not restore
            # it. Pass 2 re-derives from every `PointAdded`, so the gate lives
            # here: skip both the mint and the edge for a pre-delete ref.
            # `_replay_session_deleted_seq` is set only for the duration of
            # `rebuild_all`'s pass 2, so live/`rebuild()` are untouched.
            _replay_del = self._replay_session_deleted_seq
            if (_replay_del is not None and isinstance(raw_ref, str)
                    and raw_ref.startswith("session:")
                    and _replay_del.get(raw_ref[8:], -1) > self._replay_seq):
                continue
            _mint_source_identity(
                self.g, raw_ref, source_kind, provenance=(label, point_id, versions),
            )

    def link_source_to_entity(self, source_url: str, entity_id: str, entity_label: str,
                              source_kind: str = "document", *, document_id: str | None = None) -> None:
        """Create Source → Entity references edge (Ontology v3.1 §3.4).

        Auto-creates the Source node if it doesn't exist (MERGE + ON CREATE SET)
        so the edge works even when no Point extracted the source yet (#205).

        Args:
            source_url: the Source node's url (auto-created if missing)
            entity_id: the Source/Event/Object/Subject node id the source references
            entity_label: the entity label (Source|Event|Object|Subject) for the
                MATCH. The retired ``"Document"`` is accepted as a DEPRECATED
                ALIAS and resolved to ``Source`` (D10, ONTOLOGY v3.15 §4.4).
            source_kind: sourceKind to set on auto-created Source (default: "document")

        ⛔ ``Subject`` IS A TARGET AS OF #15707 (owner ruling 2026-12-09, the 4C
        decision relay on that issue). It was excluded while ``references`` was
        declared ``Source -> Event | Object | Source``, and the exclusion leaked
        into the write doors as a REFUSAL whose remedy was the indirect
        ``Source -> Event <- Subject`` chain. A ``:Subject`` is a first-class
        target: identity-bearing assertions about a person, team or agent are
        read from documents too, and the backfill has been writing these edges
        for longer than the validator admitted them (``tests/test_references_
        edge.py`` pins ``(Source)-[:references]->(:Subject)``). ``docs/ONTOLOGY.md``
        §3.4's widening rides #15733; this writer and its readers move first so
        the model does not gate a link the tree already stores.

        ⛔ NOT A DERIVATION LINK. ``Subject`` is deliberately ABSENT from
        ``_DERIVATION_REFERENCES_LABELS`` (pinned by a test): like ``Object``, a
        subject carries no ``sourceVersion`` anchor — the anchor answers "which
        version was this READ from", and the readers of a subject link do not
        consult it.

        Anchor (#5199, owner-approved 2026-09-25): a DERIVATION link
        (``entity_label`` in ``_DERIVATION_REFERENCES_LABELS``) records the version
        it was read from as ``sourceVersion`` — the source's current
        ``contentHash``, read HERE so that no caller passes it and the public SDK
        signature is unchanged. Identity/mention links (``Object``) carry no
        ``sourceVersion`` — this writer sets no property on them at all (the
        non-derivation branch is a bare ``MERGE``), which is why nothing here
        needs a version anchor. Written ``ON CREATE`` only:
        a re-link must NOT advance the recorded version, or staleness would
        silently read as current.

        ⛔ NO SELF-LOOP (#5151). A source and a ``Source`` entity are the SAME
        ``:Source`` node when their keys are equal, so the edge would be
        ``(:Source {url:'X'})-[:references]->(:Source {url:'X'})`` — a node
        referencing itself, which states nothing (ONTOLOGY §3.4's ``references``
        is source→entity containment/derivation). Before D10 the two sides were
        different LABELS and equal keys could not degenerate; D10 made a document
        a ``:Source``, which made it reachable. The guard is HERE, not in the
        callers, because a caller-side ``if ref and ref != did`` is defeated by
        two things a caller cannot see:

        * key RESOLUTION — ``resolve_source_key`` maps a URL variant
          (``…/a/?utm_source=x``) onto the node stored as ``…/a``, so the raw
          spellings differ while the RESOLVED key equals the entity id (measured:
          the caller-side guard passes it through and the edge is a self-loop);
        * the next caller — every new ``Source``→``Source`` writer would have to
          re-derive the same rule, and #5140 showed what a misplaced guard costs
          in the other direction: the *legacy* no-``source_url`` path silently
          minted no edge at all, repaired by re-pointing ``get_provenance_chain``'s
          reader.

        SCOPE, precisely: only the ``references`` MERGE is suppressed. The
        ``:Source`` MERGE above still runs (every property it sets, including the
        ``sourceKind``/``canonicalUrl``/``urlAliases`` bookkeeping, is unchanged),
        because collapsing source and entity onto one node leaves the NODE right
        and only the EDGE degenerate — the same suppression shape as
        ``_upsert_document``'s and ``session_source_migration``'s. Nothing is
        dropped that a reader needs: the node IS its own provenance, which is what
        ``get_provenance_chain`` already serves for the collapsed path, and live
        and replay now agree (a journaled ``DocumentCreated`` whose ``source_url``
        equals its document id no longer mints a self-loop on ``rebuild_all``).

        ⚠️ Deliberately NOT narrowed to "``references`` is a Source→Source
        predicate": its target set is legitimately ``Event`` | ``Object`` |
        ``Source`` | ``Subject`` (docs/ONTOLOGY.md §3.4's own set, widened to
        subjects by #15707's 4C ruling — the doc edit itself rides #15733), so a
        Source-only declaration would reject legal links. The degenerate class
        is SAME-NODE, not same-label — which is why the guard tests identity and
        the ``Event``/``Object`` labels (where an equal ``id`` string addresses a
        DIFFERENT node) are untouched.

        Raises:
            ValueError: if entity_label is not one of Source, Event, Object,
                Subject (Action was dissolved in Ontology v3.0).
        """
        # #5199 × D10 (merge resolution): the DERIVATION question is about the
        # LINK's meaning, so it is answered from the label the CALLER passed,
        # BEFORE D10's identity remap below collapses ``Document`` onto
        # ``Source``. Reading it afterwards would make the ``Document`` member of
        # ``_DERIVATION_REFERENCES_LABELS`` unreachable — a ``Document`` link is a
        # derivation link and would silently stop being anchored (caught by
        # ``test_document_link_records_the_version_read``). Anchoring by the
        # remapped label instead would wrongly stamp every ``Source -> Source``
        # referential-containment link, which the model leaves without a
        # ``sourceVersion`` anchor.
        _is_derivation = entity_label in _DERIVATION_REFERENCES_LABELS
        if entity_label == "Document":
            # D10: :Document is retired — a document is a :Source. Kept as a
            # deprecated alias so existing callers/journal replay converge on
            # the same node instead of creating a second label.
            entity_label = "Source"
        # #15707 (4C, owner ruling 2026-12-09): ``Subject`` joins the target set.
        # The non-derivation branch below already matches on ``{id: …}`` for every
        # non-``Source`` label, so a subject link is the same bare ``MERGE`` an
        # ``Object`` link is — no anchor, which is the declared shape.
        valid = {"Source", "Event", "Object", "Subject"}
        if entity_label not in valid:
            raise ValueError(
                f"Invalid entity_label: {entity_label}. Must be one of {valid} "
                f"(Action was dissolved in Ontology v3.0; 'Document' is a "
                f"deprecated alias for 'Source')."
            )
        # MERGE Source with auto-create (mirrors _link_source) — #205
        # Keep the resolved ID through both the self-loop check and the edge write.
        _src, canonical, pinned_kind, pinned_genre = _resolve_source_stub(self.g, source_url)
        key, sid = _src.url, _src.id
        # #7369: `sid` is the Source MERGE key, and `source_url` is a
        # first-class JOURNALED field of `DocumentCreated` (sdk.py), forwarded
        # verbatim by `_upsert_document` — an unwritable one aborts the replay
        # after the wipe. Same gate as its three siblings (_mint_source_stub,
        # _materialize_connector_source, _upsert_source).
        from tortoise.projection import _log_identity_skip, _writable_id
        if not _writable_id(key) or not _writable_id(sid):
            _log_identity_skip("Source link", key or sid, "id/url (MERGE key)")
            return False
        source_kind = pinned_kind.raw_or(source_kind)
        _sk_cid = pinned_kind.concept
        if not _sk_cid and isinstance(source_kind, str) and source_kind.strip():
            _resolver = getattr(self, "_resolve_live_kind_concept_id", None)
            if callable(_resolver):
                _sk_cid = _resolver(
                    source_kind, table="source", fallback_to_other=False,
                )
            else:
                _sk_cid = _resolve_source_kind_concept_id(self.g, source_kind)
        _lnk_res = self.g.query(
            "MERGE (s:Source {id:$id}) "
            "ON CREATE SET s.url=$url, s.sourceKind=$sk, s.kindConceptId=$kcid, s.title=$url, "
            "    s.documentKind=$dk, s.genreConceptId=$gcid, s.canonicalUrl=$cu, s.urlAliases=[$raw_url], "
            "    s.contentHash='', s.ingestedAt=$now "
            "ON MATCH SET s.url = coalesce(s.url, $url), "
            "    s.sourceKind = coalesce(s.sourceKind, 'document'), "
            "    s.kindConceptId = coalesce(s.kindConceptId, $kcid), "
            "    s.canonicalUrl = coalesce(s.canonicalUrl, $cu), "
            "    s.ingestedAt = coalesce(s.ingestedAt, $now), "
            "    s.urlAliases = CASE WHEN $raw_url IN coalesce(s.urlAliases, []) "
            "        THEN s.urlAliases "
            "        ELSE coalesce(s.urlAliases, []) + [$raw_url] END "
            "RETURN s.kindConceptId",
            params={"id": sid, "url": key, "raw_url": _src.alias,
                    "cu": canonical, "sk": source_kind, "kcid": _sk_cid, "dk": pinned_genre.raw,
                    "gcid": pinned_genre.concept, "now": _now_iso()},
        )
        _lnk_rows = getattr(_lnk_res, "result_set", None) or ()
        _eff_lnk_kcid = _lnk_rows[0][0] if _lnk_rows and _lnk_rows[0] else _sk_cid
        _sync_fn = getattr(self, "_sync_entity_kind_concept_edges", None)
        if callable(_sync_fn):
            _sync_fn("Source", "id", sid, kind_concept_id=_eff_lnk_kcid, genre_concept_id=pinned_genre.concept)
        # D10/#15702 slice 2: a document is a :Source, and a Source is now
        # addressed by its canonical ``id`` — like every other label. ⛔ But
        # ``entity_id`` here is the caller's/journalled document id, which is
        # the node's ``url``, so it has to be RESOLVED to the id before the
        # MATCH: `create_edge(…, target_id=<source url>)` is the documented
        # public shape and would otherwise silently wire nothing, and a
        # replayed `DocumentCreated` carries the same url spelling.
        entity_ident = None
        if entity_label == "Source":
            entity_ident = document_id or resolve_source(self.g, entity_id).id
            entity_id = entity_ident
        key_clause = "{id:$eid}"
        # #5151: the self-loop guard, at the CHOKE POINT (read this method's
        # docstring paragraph "NO SELF-LOOP" for why not in the caller).
        # ⛔ #15735 review (P1) — this compared `key == entity_id` back when BOTH
        # were urls (a Source's identity WAS its url). It now compares the two
        # nodes' canonical IDS: `key` is the source side's `url` and
        # `entity_id` was rewritten to the target's `id` two lines above, so the
        # old test was between two different NAMESPACES — it could essentially
        # never fire, and a collapsed-provenance write minted
        # `(:Source)-[:references]->(:Source)` on ONE node. Resolving both
        # through the SAME resolver is also what the paragraph below claims: a
        # URL VARIANT of one identity resolves onto the stored node, and only
        # node identity decides.
        #
        # Scoped to ``Source`` because for ``Event``/``Object`` the target is
        # matched under a DIFFERENT label, so an equal string addresses a
        # distinct node and the edge is legitimate.
        # Deliberately NOT logged: there is no link to lose (source and entity are
        # one node), so this is the ordinary case, not a degraded one — a warning
        # here would fire on every collapsed-provenance write and train readers to
        # ignore it, the direction `_count_about_out`'s ``wired`` count errs away
        # from for the same reason.
        if entity_label == "Source" and sid == entity_ident:
            return False
        if _is_derivation:
            _lnk_edge = self.g.query(
                f"MATCH (s:Source {{id:$sid}}), (e:{entity_label} {key_clause}) "
                f"MERGE (s)-[r:references]->(e) " + _DERIVATION_ANCHOR_SET
                + " RETURN count(r) > 0",
                params={"sid": sid, "eid": entity_id},
            ).result_set
        else:
            _lnk_edge = self.g.query(
                f"MATCH (s:Source {{id:$sid}}), (e:{entity_label} {key_clause}) "
                f"MERGE (s)-[r:references]->(e) RETURN count(r) > 0",
                params={"sid": sid, "eid": entity_id},
            ).result_set
        return bool(_lnk_edge and _lnk_edge[0] and _lnk_edge[0][0])

    def link_source_to_event(self, source_key: str, event_id: str) -> None:
        """MERGE ``(Source {url})-[:references]->(Event {eventId})`` — the
        ``eventId``-keyed derivation writer, anchoring the version the SOURCE holds.

        Separate from :meth:`link_source_to_entity` because legacy raw-Cypher Events
        carry no ``id``, so that method's id-keyed MATCH would silently no-op on them.
        Used by the connector choke point and the capture path. Every provenance
        writer of a DERIVATION link stamps, so such an edge cannot be anchored on one
        such path and unanchored on another (the generic ``create_edge`` escape hatch
        and ``graph-scripts/backfill_references.py`` are not provenance writers and are
        not auto-anchored; nor are the CONTAINMENT writers — the session->external
        link in ``hosted_api.py`` and the connector ``Source``->``Object`` link in
        ``projection/entities.py`` — which are deliberately left without a
        ``sourceVersion`` anchor; see ``STORAGE-ARCHITECTURE.md`` §9.6).

        ``source_key`` is passed through AS the Source key — callers pass the same
        value they used for the Source MERGE, so this adds no new resolution step.

        NOTE: on the repair path use :meth:`link_source_to_legacy_event` instead — the
        Source there is deliberately NOT the version the Event was read from.
        """
        import sys as _sys_edge_fence

        _sdk_mod = _sys_edge_fence.modules.get("tortoise.sdk")
        _repair_fence = (
            _sdk_mod._analytic_cache_apply_fence.get()
            if _sdk_mod is not None and hasattr(_sdk_mod, "_analytic_cache_apply_fence")
            else None
        )
        _is_guarded_repair = bool(
            isinstance(_repair_fence, dict)
            and _repair_fence.get("allow_same_id_repair")
            and _repair_fence.get("event_id") in ("", event_id)
        )
        if _is_guarded_repair:
            from tortoise.connectors.analytic_base import (
                _cypher_effective_event_source_revision,
                _cypher_event_not_terminal,
            )

            _rf_rev = int(_repair_fence.get("fencing_revision") or 0)
            _rf_coord = str(_repair_fence.get("fencing_coordinate") or "").strip()
            self.g.query(
                "MATCH (s:Source {url: $url}), (e:Event {eventId: $eid}) "
                f"WHERE {_cypher_effective_event_source_revision('e')} <= $__frev "
                f"AND {_cypher_event_not_terminal('e')} "
                "AND coalesce(e.supersededBy, '') = '' "
                "AND ($__coord = '' OR coalesce(e.snapshotCoordinate, '') = $__coord) "
                "MERGE (s)-[r:references]->(e) " + _DERIVATION_ANCHOR_SET,
                params={"url": source_key, "eid": event_id, "__frev": _rf_rev, "__coord": _rf_coord},
            )
        else:
            self.g.query(
                "MATCH (s:Source {url: $url}), (e:Event {eventId: $eid}) "
                "MERGE (s)-[r:references]->(e) " + _DERIVATION_ANCHOR_SET,
                params={"url": source_key, "eid": event_id},
            )

    def link_source_to_legacy_event(self, source_key: str, event_id: str) -> None:
        """Repair-link a LEGACY ``Event`` to its ``Source``, anchoring the version
        **the Event records it was read from** — never the Source's current hash.

        Why this cannot be :meth:`link_source_to_event`: `backfill_sources` (the
        SDK method, deleted by #4282) moved the
        Source to the file's **CURRENT** hash while the legacy Event keeps the
        ``file_hash`` it was captured with (W2, "file edited since capture"). The
        Source's hash there is therefore NOT the version this Event was built from, and
        anchoring ``s.contentHash`` would report a STALE Event as **current** — the
        precise failure ``sourceVersion`` exists to expose. ``e.file_hash`` *is* that
        version (it equals ``s.contentHash`` whenever the file has not changed), so it
        is the honest anchor; an Event with no recorded hash anchors **nothing** rather
        than guessing.
        """
        self.g.query(
            "MATCH (s:Source {url: $url}), (e:Event {eventId: $eid}) "
            "MERGE (s)-[r:references]->(e) " + _BACKFILL_ANCHOR_SET,
            params={"url": source_key, "eid": event_id},
        )

    # ponytail: SDK compat alias (Phase 1b will rename caller)
    _link_extracted_from = _link_source

    def edge_stats(self) -> dict:
        """Return {operators, impl_edges, nand_edges, input_edges} for diagnostics."""
        ops = self.g.query(
            "MATCH (n:Point) WHERE n.is_operator = true RETURN count(n)"
        ).result_set[0][0]
        impl = self.g.query(
            "MATCH ()-[r:IMPL]->() RETURN count(r)"
        ).result_set[0][0]
        nand = self.g.query(
            "MATCH ()-[r:NAND]->() RETURN count(r)"
        ).result_set[0][0]
        inp = self.g.query(
            "MATCH ()-[r:INPUT]->() RETURN count(r)"
        ).result_set[0][0]
        return {"operators": ops, "impl_edges": impl, "nand_edges": nand,
                "input_edges": inp}

    def create_edge(self, source_id: str, target_id: str, predicate: str) -> bool:
        """Create a named edge between two entities by their IDs.
        Matches target by id OR eventId (Event nodes use eventId as key).

        ⛔ This verb takes NO property parameter and NO ``**kwargs`` — §9.6's
        boundary (a derivation edge minted here carries no ``sourceVersion``
        anchor and nothing can supply one) is pinned by
        ``tests/test_references_boundary_5213.py``. The record CARRIER for the
        edge is emitted one level up, by the SDK door, which resolves the
        endpoints and writes ``DirectEdgeCreated`` (#9553, R5 class 4).
        """
        # #15674 (owner decision 2026-12-10): `uses` is a synonym/alias of
        # `access(read)`, never a separate competing edge type. Every
        # structural door funnels through this mint, so mapping it here is what
        # stops `(a)-[:uses]->(b)` and `(a)-[:access]->(b)` both landing for
        # one fact (the double count #15674 item 2 names).
        if predicate == "uses":
            predicate = "access"
        valid_predicates = _VALID_EDGE_PREDICATES
        if predicate not in valid_predicates:
            # ── AX Rule 2 (#14263): a refusal carries its CORRECTIVE THIRD PART ─
            # `docs/ax/ax-principles.md` §1 Rule 2: a refusal states (1) that it
            # refused, (2) exactly what failed, (3) exactly what to do. This one
            # said the bare sentence `Unknown predicate: blocks` — the caller
            # learned the word was not accepted and got nothing else: not which
            # words ARE, and not the door that would take its verb. The third
            # part is writable here, so the refusal stays (Rule 2 permits it) and
            # says both.
            #
            # ⛔ The route must be one that can actually record the verb, AND one
            # the caller can reach. The two doors this message used to name —
            # `create_operator(op_type=..., label=<verb>)` and
            # `create_direct_edge(...)` — were RETIRED from the approved SDK
            # surface by `#12901`, so the third part named actions the caller
            # could not perform: `docs/ax/ax-principles.md` §1 Rule 2's admission
            # test, failed on the one refusal this door exists to make. Since
            # `#15144`, `link_entities` itself writes a pack-declared DOMAIN verb
            # (it routes it through the declaration's mechanism BEFORE reaching
            # this writer), so naming it is performable — and no longer circular,
            # because the pack arm intercepts the call one level up.
            raise ValueError(
                f"Unknown predicate: {predicate}"
                f". This writer mints the STRUCTURAL edges ONTOLOGY §3.2/§3.3 "
                f"declare and nothing else: {', '.join(sorted(valid_predicates))}"
                f". For a DOMAIN verb the packs declare (blocks, "
                f"contains, fixes, addresses …) pass it as `relation` to "
                f"link_entities (SDK) / tortoise_link_entities (MCP): a verb a "
                f"pack declares is written there through its declared mechanism, "
                f"with the verb as the Layer-3 label (#7852, #15144)."
            )
        # Resolve endpoints via index-backed labeled lookups (issue #327).
        # Source OR-set: id | eventId | url ; target OR-set: id | eventId | url.
        # ⛔ #15702 slice 2 — the TARGET gained `by_url`, and it is a repair
        # rather than a widening: a `:Source`'s identity used to BE its `url`
        # (`s.id = url`), so `by_id` alone reached it and a url target resolved
        # by accident. Now a Source's `id` is opaque (`src_…`) and its `url` is
        # the lookup property, so a caller passing a Source url — the documented
        # shape, and what `create_edge(target_id=…)` has always accepted — would
        # silently wire NOTHING. `url` exists on `:Source` only, so no other
        # label's target resolution is widened by this.
        call_id = object()
        call_token = _ACTIVE_EDGE_CALL.set(call_id)
        try:
            scope = _EDGE_ENDPOINT_FILTER.get()
            want_source_label = want_target_label = None
            if scope is not None:
                want_source_label, want_target_label = scope.consume(
                    self, source_id, target_id, predicate, call_id,
                )
                if scope.consumed:
                    # Clear before resolution or recorder callbacks can re-enter create_edge.
                    _EDGE_ENDPOINT_FILTER.set(None)
            sources = self._resolve_entity(
                source_id, by_id=True, by_eventId=True, by_url=True,
                only_label=want_source_label,
            )
            if want_source_label is not None:
                sources = [s for s in sources if s.get("label") == want_source_label]
            targets = self._resolve_entity(
                target_id, by_id=True, by_eventId=True, by_url=True,
                only_label=want_target_label,
            )
            if want_target_label is not None:
                targets = [t for t in targets if t.get("label") == want_target_label]
            if not sources or not targets:
                return False

            # D10 B1 (#5206): ``aboutDocument``'s target is a DOCUMENT-bearing
            # :Source (ONTOLOGY v3.15 §4.4); a provenance/session/connector Source is
            # an `aboutSource` target instead. The replay resolver enforces this
            # (`resolve_structural_target`) but this live producer path did not, so a
            # producer-created edge to a non-document Source was created live,
            # transferred at supersede, then refused on `rebuild_all` — ending on
            # NEITHER node. Refusing here makes live and replay agree on the
            # TARGET KIND; it is not a durability guarantee — a document-bearing
            # :Source that replay does not re-materialize is dropped regardless,
            # which is the separate write-surface question tracked in #2296.
            if predicate == 'aboutDocument':
                for t in targets:
                    why = about_document_target_reason(
                        t['label'], t.get('properties'))
                    if why is not None:
                        raise ValueError(
                            f"aboutDocument target {target_id!r} is not a "
                            f"document-bearing :Source — it is {why}. "
                            "`aboutDocument` targets a DOCUMENT (ontology §4.4); "
                            "for a provenance/session/connector Source use "
                            "`aboutSource`. A live edge on a non-document Source "
                            "cannot survive `rebuild_all` (#5206), so accepting "
                            "it loses it silently.")
            # #390: mirror create_owned_by's circular-DAG guard for ownedBy — the
            # generic create_edge path must not bypass it. The new edge is
            # source -[:ownedBy]-> target; a cycle would close iff target already
            # (transitively) owns source. Same varlen 1..10 traversal + all
            # resolved (target, source) pairs as create_owned_by.
            if predicate == 'ownedBy':
                for t in targets:
                    for s in sources:
                        cycle = self.g.query(
                            f"MATCH (t:{t['label']} {{{t['key']}:$tid}}) "
                            f"MATCH (s:{s['label']} {{{s['key']}:$sid}}) "
                            f"MATCH path = (t)-[:ownedBy*1..10]->(s) RETURN count(path) > 0",
                            params={"tid": t["value"], "sid": s["value"]},
                        )
                        if cycle.result_set and cycle.result_set[0][0]:
                            raise ValueError(
                                f"Circular ownership: {target_id} already owned by {source_id}")
            # #11656: endpoint-kind binding gate on create_edge (uses resolved props).
            from tortoise.kind_pair_binding import enforce_kind_pair, structural_endpoint_kind
            from tortoise.navigation import is_operator_node

            _ns_fn = getattr(self, "get_installed_pack_namespaces", None)
            _bound_ns = _ns_fn() if callable(_ns_fn) else None
            for s in sources:
                for t in targets:
                    enforce_kind_pair(
                        predicate=predicate,
                        from_kind=structural_endpoint_kind(predicate, s),
                        to_kind=structural_endpoint_kind(predicate, t),
                        from_label=s.get("label"),
                        to_label=t.get("label"),
                        from_is_operator=is_operator_node(s.get("properties") or {}),
                        to_is_operator=is_operator_node(t.get("properties") or {}),
                        bound_ns=_bound_ns,
                        surface="create_edge",
                    )
            written: list[tuple[dict, dict, str | None]] = []
            # §17.1 (#9195): the lane's ONE mutating statement, DECLARED. Both
            # endpoints were just resolved by `MATCH` above, so this writes a bare
            # relationship (plus the atomic checkpoint stamp when one is in flight)
            # — read the block above
            # `STRUCTURAL_EDGE_WRITE_LANE` for what the lane claims per relation and
            # for the carrier gap it discloses rather than blesses.
            with _structural_edge_write_scope():
                for s in sources:
                    for t in targets:
                        params = {"sv": s["value"], "tv": t["value"]}
                        prefix = suffix = ""
                        checkpoint = _link_checkpoint.get()
                        if checkpoint and checkpoint.matches(self, s["value"], t["value"]):
                            prefix, suffix = checkpoint.on_create(
                                predicate, params, s["label"], t["label"])
                        r = self.g.query(
                            f"{prefix}MATCH (s:{s['label']} {{{s['key']}:$sv}}) "
                            f"MATCH (t:{t['label']} {{{t['key']}:$tv}}) "
                            f"MERGE (s)-[r:{predicate}]->(t) {suffix}"
                            f"RETURN count(*) > 0, r.batch_id",
                            params=params,
                        )
                        if r.result_set and r.result_set[0][0]:
                            written.append((s, t, r.result_set[0][1]))
            # Re-emitting a matched edge must preserve its creation identity.
            for s, t, batch_id in written:
                self._record_structural_edges(predicate, [s], [t], batch_id=batch_id)
            return bool(written)
        finally:
            _ACTIVE_EDGE_CALL.reset(call_token)

    def create_owned_by(self, entity_id: str, subject_id: str) -> bool:
        """Create ownedBy edge with circular ownership DAG check."""
        # Resolve endpoints by id (index-backed, issue #327); the varlen
        # traversal itself has no index in FalkorDB and is accepted.
        # All resolved (s, t) pairs are checked (original cartesian semantics).
        sources = self._resolve_entity(subject_id, by_id=True)
        targets = self._resolve_entity(entity_id, by_id=True)
        found_cycle = False
        for s in sources:
            for t in targets:
                cycle = self.g.query(
                    f"MATCH (s:{s['label']} {{{s['key']}:$sid}}) "
                    f"MATCH (t:{t['label']} {{{t['key']}:$tid}}) "
                    f"MATCH path = (s)-[:ownedBy*1..10]->(t) RETURN count(path) > 0",
                    params={"sid": s["value"], "tid": t["value"]},
                )
                if cycle.result_set and cycle.result_set[0][0]:
                    found_cycle = True
                    break
            if found_cycle:
                break
        if found_cycle:
            raise ValueError(f"Circular ownership: {subject_id} already owned by {entity_id}")
        return self.create_edge(entity_id, subject_id, 'ownedBy')

    def create_managed_by(self, entity_id: str, subject_id: str) -> bool:
        return self.create_edge(entity_id, subject_id, 'managedBy')

    def create_authored_by(self, entity_id: str, subject_id: str) -> bool:
        return self.create_edge(entity_id, subject_id, 'authoredBy')

    def _fold_concept_linked(self, ev: dict) -> tuple[int, str]:
        """Fold a SKOS ``ConceptLinked`` event onto ``(:Concept)-[:BROADER|RELATED|EXACT_MATCH]->(:Concept)``.

        Enforces DAG acyclicity on ``BROADER`` by refusing self-loops and any
        edge that closes an ancestor path. Live writes raise
        :class:`BroaderCycleError`; journal replay (inside
        :func:`replay_window_open`) skips the cyclic event with a warning so
        ``rebuild_all()`` / ``rebuild()`` stays total (#16039).
        """
        from tortoise.concept_cache import SKOS_REL_TYPES, BroaderCycleError
        from tortoise.projection import _writable_id, replay_window_open
        from tortoise.security import validate_rel_type

        if not isinstance(ev, dict):
            return 0, "malformed"
        src_id = ev.get("src_id") or ev.get("srcId") or ev.get("src")
        tgt_id = ev.get("tgt_id") or ev.get("tgtId") or ev.get("tgt")
        rel_type = ev.get("rel_type") or ev.get("edge_type") or ev.get("relType")
        if (
            not isinstance(rel_type, str)
            or rel_type not in SKOS_REL_TYPES
            or not _writable_id(src_id)
            or not _writable_id(tgt_id)
        ):
            return 0, "malformed"
        validate_rel_type(rel_type)

        # Strip event-envelope, recording-audit, and placement keys so live,
        # journal-replayed, and record-rebuilt edges carry identical properties
        # (2026-12-09 owner ruling: recorded_by / actor_user_id never land on
        # graph nodes or edges).
        envelope_and_audit_keys = frozenset({
            *JOURNAL_ENVELOPE_KEYS,
            "src_id", "srcId", "src", "tgt_id", "tgtId", "tgt",
            "rel_type", "edge_type", "relType", "props",
            "actor_user_id", "agent_id", "recorded_by", "recording_context",
            "cache_tier", "embedding_width", "embedding_omitted",
            "contains_session", "embedding",
        })
        # `_norm` splices a nested `point` payload over the event
        # (`{**ev, **ev["point"]}`), so its keys reach the fold as top-level
        # names. They are envelope payload, never edge properties.
        point_payload = ev.get("point")
        if isinstance(point_payload, Mapping):
            envelope_and_audit_keys = envelope_and_audit_keys | frozenset(point_payload)
        edge_props: dict[str, Any] = {}
        raw_props = ev.get("props")
        if isinstance(raw_props, Mapping):
            for k, v in raw_props.items():
                if isinstance(k, str) and k not in envelope_and_audit_keys and v is not None:
                    edge_props[k] = v
        for k, v in ev.items():
            if isinstance(k, str) and k not in envelope_and_audit_keys and v is not None:
                edge_props[k] = v

        if rel_type == "BROADER":
            if src_id == tgt_id:
                if replay_window_open():
                    logger.warning(
                        "replay: skipping cyclic SKOS BROADER self-loop %r -> %r (#16039)",
                        src_id,
                        tgt_id,
                    )
                    return (0, "cycle")
                raise BroaderCycleError(
                    f"SKOS BROADER self-loop refused: {src_id!r} -> {tgt_id!r}"
                )
            cycle = self._ro_query(
                "MATCH (p:Concept {id:$tgt})-[:BROADER*1..]->(c:Concept {id:$src}) "
                "RETURN count(c)",
                params={"src": src_id, "tgt": tgt_id},
            ).result_set
            if cycle and int(cycle[0][0]) > 0:
                if replay_window_open():
                    logger.warning(
                        "replay: skipping cyclic SKOS BROADER edge %r -> %r (#16039)",
                        src_id,
                        tgt_id,
                    )
                    return (0, "cycle")
                raise BroaderCycleError(
                    f"SKOS BROADER cycle refused: adding {src_id!r} -> {tgt_id!r} creates a cycle"
                )
        if edge_props:
            import json as _json

            def _falkor_edge_val(val: Any) -> Any:
                if isinstance(val, Mapping):
                    return _json.dumps(val, sort_keys=True)
                if isinstance(val, (list, tuple)):
                    if any(isinstance(item, (Mapping, list, tuple, set)) for item in val):
                        return _json.dumps(list(val), sort_keys=True)
                    return list(val)
                return val

            clean_props = {k: _falkor_edge_val(v) for k, v in edge_props.items()}
            cypher = (
                "MATCH (s:Concept {id:$sid}), (t:Concept {id:$tid}) "
                f"MERGE (s)-[r:{rel_type}]->(t) SET r += $props RETURN count(s)"
            )
            params: dict[str, Any] = {"sid": src_id, "tid": tgt_id, "props": clean_props}
        else:
            cypher = (
                "MATCH (s:Concept {id:$sid}), (t:Concept {id:$tid}) "
                f"MERGE (s)-[:{rel_type}]->(t) RETURN count(s)"
            )
            params = {"sid": src_id, "tid": tgt_id}
        r = self._write_taxonomy(self.g, cypher, params)
        matched = int(r.result_set[0][0]) if r.result_set else 0
        if matched > 0:
            inv = getattr(self, "_invalidate_graph_concept_cache", None)
            if inv is not None:
                inv()
            return (1, "ok")
        return (0, "absent")

    def _fold_entity_tagged(self, ev: dict) -> tuple[int, str]:
        """Fold ``EntityTagged`` onto ``(Entity)-[:TAGGED]->(:Concept)`` (#15782)."""
        from tortoise.concept_cache import TOPIC_ENTITY_LABELS, _ro_query
        from tortoise.projection import _writable_id

        if not isinstance(ev, dict):
            return 0, "malformed"
        entity_label = ev.get("entity_label") or ev.get("entityLabel")
        entity_id = ev.get("entity_id") or ev.get("entityId")
        concept_id = ev.get("concept_id") or ev.get("conceptId")
        if (
            not isinstance(entity_label, str)
            or entity_label not in TOPIC_ENTITY_LABELS
            or not _writable_id(entity_id)
            or not _writable_id(concept_id)
        ):
            return 0, "malformed"

        # Follow supersededBy chain (up to 10 hops) so late-arriving tags land on survivor.
        resolved_cid = concept_id
        seen = {resolved_cid}
        _ro_q = _ro_query(self.g)
        for _ in range(10):
            row = _ro_q(
                "MATCH (c:Concept {id:$cid}) RETURN c.status, c.supersededBy",
                params={"cid": resolved_cid},
            ).result_set
            if not row:
                break
            c_status, sup_by = row[0]
            if c_status == "superseded" and isinstance(sup_by, str) and sup_by and sup_by not in seen:
                seen.add(sup_by)
                resolved_cid = sup_by
            else:
                break

        if entity_label == "Event":
            src_match = "MATCH (e:Event) WHERE e.id = $eid OR e.eventId = $eid "
        else:
            src_match = f"MATCH (e:{entity_label} {{id:$eid}}) "
        r = self._exec_skos_cypher(
            self.g,
            src_match + "MATCH (c:Concept {id:$cid}) MERGE (e)-[:TAGGED]->(c) RETURN count(e)",
            {"eid": entity_id, "cid": resolved_cid},
        )
        matched = int(r.result_set[0][0]) if r.result_set else 0
        # Reconcile speculative deterministic placeholder Concept minted when apply()
        # processed PointAdded/PointRevised before this EntityTagged arrived (#15782).
        raw_labels = ev.get("tag_labels") or ev.get("tagLabels") or ev.get("tag_label") or ev.get("tagLabel")
        labels_list: list[str] = []
        if isinstance(raw_labels, str) and raw_labels.strip():
            labels_list = [raw_labels.strip()]
        elif isinstance(raw_labels, (list, tuple)):
            labels_list = [str(x).strip() for x in raw_labels if isinstance(x, str) and x.strip()]
        if labels_list and matched > 0:
            from tortoise.concept_cache import DEFAULT_TOPIC_SCHEME_SLUG
            from tortoise.ids import deterministic_concept_id, normalize_tag_name

            for lbl in labels_list:
                norm_lbl = normalize_tag_name(lbl)
                if not norm_lbl:
                    continue
                det_cid = deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, norm_lbl)
                if not det_cid or det_cid == resolved_cid:
                    continue
                self._exec_skos_cypher(
                    self.g,
                    src_match
                    + "MATCH (e)-[r:TAGGED]->(det:Concept {id:$det_cid}) "
                    + "WHERE coalesce(det.origin, 'runtime') = 'runtime' "
                    + "AND coalesce(det.status, 'live') = 'live' "
                    + "AND coalesce(det.supersededBy, '') = '' "
                    + "AND coalesce(det.definition, '') = '' "
                    + "AND coalesce(det.scopeNote, '') = '' "
                    + "AND size(coalesce(det.altLabels, [])) = 0 "
                    + "AND NOT (det)-[:BROADER]-() "
                    + "AND NOT (det)-[:RELATED]-() "
                    + "AND NOT (det)-[:EXACT_MATCH]-() "
                    + "DELETE r "
                    + "WITH det "
                    + "WHERE NOT (det)<-[:TAGGED]-() "
                    + "DELETE det",
                    {"eid": entity_id, "det_cid": det_cid},
                )
        return (1, "ok") if matched > 0 else (0, "absent")

    def _fold_entity_untagged(self, ev: dict) -> tuple[int, str]:
        """Fold ``EntityUntagged`` removing ``(Entity)-[:TAGGED]->(:Concept)`` (#15782)."""
        from tortoise.concept_cache import TOPIC_ENTITY_LABELS
        from tortoise.projection import _writable_id

        if not isinstance(ev, dict):
            return 0, "malformed"
        entity_label = ev.get("entity_label") or ev.get("entityLabel")
        entity_id = ev.get("entity_id") or ev.get("entityId")
        concept_id = ev.get("concept_id") or ev.get("conceptId")
        if (
            not isinstance(entity_label, str)
            or entity_label not in TOPIC_ENTITY_LABELS
            or not _writable_id(entity_id)
            or not _writable_id(concept_id)
        ):
            return 0, "malformed"

        if entity_label == "Event":
            src_match = "MATCH (e:Event) WHERE e.id = $eid OR e.eventId = $eid "
        else:
            src_match = f"MATCH (e:{entity_label} {{id:$eid}}) "
        r = self._exec_skos_cypher(
            self.g,
            src_match
            + "MATCH (e)-[r:TAGGED]->(c:Concept {id:$cid}) "
            + "WITH e, r DELETE r RETURN count(*)",
            {"eid": entity_id, "cid": concept_id},
        )
        deleted = int(r.result_set[0][0]) if r.result_set else 0
        return (deleted, "ok") if deleted > 0 else (0, "absent")
