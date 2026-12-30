"""Navigation — entity-centric graph traversal and profiling.

entityProfile: BFS from entity, categorize connected nodes by type.
tortoise_traverse: multi-hop traversal following ALL relationship types.
"""
from __future__ import annotations

import logging
import re
from typing import Any, NamedTuple

from .ep_visibility import (
    is_id_visible,
    operator_visible_endpoints,
    resolve_visible_ids,
    strip_internal_ep_props,
)

# #11702: the ONE Python belief reader — `belief_value`, which applies the
# shared presence predicate AND the #2206 precedence — so this surface cannot
# re-decide either for itself. Imported in the module header, not beside its
# first use: a module-level import below any statement is an E402 finding.
from .search_engine import belief_value

_logger = logging.getLogger(__name__)

#: #15429 / #16596: stored embedding vectors and their bookkeeping keys never
#: leave navigation payloads (root or neighbours). Matches ``sdk._ROW_VECTOR_PROPS``.
_NAV_VECTOR_PROPS: frozenset[str] = frozenset({
    "embedding", "embeddingText", "embedding_verbatim",
    "embedding_width", "embedding_omitted", "embedding_model",
    "embedding_preserved", "embedding_revision", "embedding_text_hash",
})

#: Root-lookup branches for _resolve_root (issue #327). Every branch is a
#: labeled lookup so the planner uses Node By Index Scan instead of All Node
#: Scan. Mirrors the legacy `MATCH (n) WHERE n.id = $eid` semantics for the
#: canonical entity labels + Session: nodes are matched by their property id
#: (Event.id == eventId, so the eventId branch is equivalent).
#:
#: #5448: this is the THIRD label->identity table (the canonical declaration is
#: `projection._CANONICAL_ENTITY_ID_PROPS` + `_CANONICAL_ENTITY_SECONDARY_ID_PROPS`,
#: resolved by `FalkorProjection._RESOLVE_BRANCHES`). It used to be id-only, so a
#: url-only ingestion stub — the shape `create_point(extractedFrom=...)` ->
#: `_link_source` -> `_mint_source_stub` mints, and the read path has always
#: resolved — could not be a traversal ROOT: `entityProfile`/`tortoise_traverse`
#: answered `{}` for a node `get_entity` resolves. The `Source`/`url` branch closes
#: that, and the set is now PINNED to the canonical declaration by
#: `tests/test_navigation.py::test_navigation_roots_every_canonical_identity_key`
#: so the two tables cannot drift silently again. `Session` is the one deliberate
#: addition (a legacy root outside `_CANONICAL_ENTITY_ID_PROPS`).
#: Org/APIKey roots are intentionally out of scope (they carry id but live in
#: the registry graph / control plane).
_ROOT_BRANCHES = (
    ("Point", "id"), ("Subject", "id"), ("Object", "id"),
    ("Source", "id"), ("Session", "id"),
    ("Event", "id"), ("Event", "eventId"), ("Source", "url"),
)

#: The identity properties a traversal frontier may be matched by (#5448). Bounded
#: to the canonical identity keys for the same reason `_resolve_entity` asserts its
#: own set: the key is interpolated into query text, so a data-derived value must
#: never reach it.
_HOP_KEYS = frozenset({"id", "eventId", "url"})

#: The canonical identity keys in PRIORITY order — the order a node's identity is
#: resolved in when it carries more than one. Mirrors the coalesce the SDK's own
#: endpoint resolver uses (``sdk._fetch_endpoint_info``:
#: ``coalesce(n.id, n.url, n.eventId)``) and the declaration at
#: ``projection._CANONICAL_ENTITY_ID_PROPS`` (``id`` per canonical label,
#: ``eventId`` for a legacy id-less ``:Event``) plus
#: ``_CANONICAL_ENTITY_SECONDARY_ID_PROPS`` (``url`` — a ``:Source``'s secondary
#: identity, #4649). The SET is pinned equal to ``_HOP_KEYS`` and a superset of
#: every declared identity key by
#: ``tests/test_navigation.py::test_identity_key_order_covers_every_declared_identity_key``,
#: so a fourth identity key cannot be added to the canonical tables and silently
#: left out of the traversal identity here.
_IDENTITY_KEY_ORDER = ("id", "url", "eventId")


def _node_identity(props: dict) -> tuple[Any, str | None]:
    """A node's canonical identity as ``(value, key)``, or ``(None, None)``.

    ``key`` is the property the value came from, so the next hop can bind THAT
    property (``{key:$eid}``) instead of assuming ``id``. The assumption is the
    defect #8538 fixes: a url-keyed ``:Source`` carries no ``id``, so a hop that
    bound ``{id:$eid}`` off it matched nothing and the node was unreachable for
    every hop after the one that discovered it.
    """
    for key in _IDENTITY_KEY_ORDER:
        value = props.get(key)
        if value:
            return value, key
    return None, None


def _resolve_root(
    g: Any, entity_id: str, *, visible_ids: frozenset[str] | None = None,
) -> tuple[str | None, dict, str | None, list[str]]:
    """Index-backed root lookup: ``(label, properties, key, labels)`` or the empty form.

    One UNION query over labeled branches — each branch index-backed (#327).
    ``key`` is the identity property the matched branch used (``id`` / ``eventId``
    / ``url``), so the first hop can bind the root's OWN key instead of assuming
    ``id``. A url-only `:Source` root carries no ``id``, so the old
    ``MATCH (n:Source {id:$eid})`` hop from it matched nothing: the root was
    found but came back with an empty neighbourhood (#5448).

    ``labels`` is the node's WHOLE label set (``labels(n)``), and it is returned
    rather than kept private because the readers that PUBLISH the root need it to
    grade the payload themselves (``entity_reads._root_preview``). ⛔ A reader
    that grades on ``label`` — the branch that MATCHED — grades only as strongly
    as that branch's position in the union: a hybrid ``(:Object:Source)``
    resolves through the ``Object`` branch, so a ``label == "Source"`` test
    skipped it and the root handed back its stored ``text``/``content`` (#14593
    review P2, measured on ``GET /v1/entities/{id}/relations``).
    """
    union_q = " UNION ".join(
        f"MATCH (n:{label}) WHERE n.{prop} = $eid "
        f"RETURN '{label}' AS label, properties(n) AS props, '{prop}' AS key, "
        f"labels(n) AS labels "
        f"LIMIT 1"
        for label, prop in _ROOT_BRANCHES
    )
    try:
        rows = g.query(union_q, params={"eid": entity_id}).result_set
    except Exception:  # noqa: BLE001, RUF100
        # ⛔ A ROOT RESOLUTION IS A LABEL-LEG SWEEP TOO (#15097). The UNION is ONE
        # statement, so a raise on any single branch — the shape a flaky engine or
        # an unindexed/absent label produces — killed the whole read and answered
        # "this entity does not exist" for a node that does. That is the monotone
        # doctrine every other id-anchored sweep in this tree already keeps
        # ("a leg that fails can only fail to ADD", #6976): here it is honoured by
        # falling back to the SAME branches, one statement each, so the failing
        # leg costs only its own branch. The normal path stays ONE round trip;
        # the per-branch walk is only reached when the union actually raised.
        _logger.warning(
            "root resolution: the union leg failed — retrying per branch so one "
            "label cannot hide the entity", exc_info=True)
        rows = []
        for label, prop in _ROOT_BRANCHES:
            try:
                rows = g.query(
                    f"MATCH (n:{label}) WHERE n.{prop} = $eid "
                    f"RETURN '{label}' AS label, properties(n) AS props, "
                    f"'{prop}' AS key, labels(n) AS labels LIMIT 1",
                    params={"eid": entity_id},
                ).result_set
            except Exception:  # noqa: BLE001, RUF100
                _logger.warning(
                    "root resolution: the %s.%s branch failed — the other "
                    "branches are still asked", label, prop, exc_info=True)
                continue
            if rows:
                break
    if not rows:
        return None, {}, None, []
    row = rows[0]
    label, props = row[0], row[1]
    # A 2-column row is the pre-#5448 shape (mock fixtures, legacy callers): the
    # key is then unknowable from the row, and "id" is what every one of those
    # callers matched, so it preserves their behavior exactly. Likewise a
    # 3-column row predates ``labels(n)``; the branch label is then the strongest
    # thing the row states, and grading it is exactly the previous behaviour
    # rather than a skip of the rule.
    key = row[2] if len(row) > 2 else "id"
    labels = [lbl for lbl in (row[3] or ())] if len(row) > 3 else []
    labels = labels or [label]
    # #3998 (D30): the ROOT is a read path too. `_parse_node` filters the
    # CONNECTED nodes; filtering only there left the same `:Source` root
    # handing its raw payload straight back — measured, a document created
    # with a 2400-byte `text` returned that `text` on the root through
    # `entityProfile` AND `tortoise_traverse`, while `get_entity` correctly
    # withheld it. A guarantee that holds on one read path and not another
    # is not a guarantee, so the root takes the same filter as its
    # neighbours — and, like every other door, graded over the WHOLE label set
    # (``projection.entities.publishable_payload``), never the branch label.
    raw_props = dict(props or {})
    vis = resolve_visible_ids(visible_ids)
    parsed = _sanitize_nav_payload(dict(raw_props), labels, visible_ids=vis)
    # #8538: the ROOT carries the same public identity as a discovered
    # neighbour. `key` is a public, addressable key (a url-only `:Source`'s
    # `url` is also the value the caller passed), so surfacing it as `id` keeps
    # the node shape identical on both sides of the hop and keeps this surface
    # free of the internal FalkorDB handle `_parse_node` would otherwise
    # synthesise (#44). An id-carrying node is unchanged.
    if not parsed.get("id"):
        parsed["id"] = entity_id
    if vis is not None:
        if not (
            is_id_visible(parsed.get("id"), vis) or is_id_visible(entity_id, vis)
        ):
            return None, {}, None, []
        if (
            "Operator" in labels
            or is_operator_node(raw_props)
            or is_operator_node(parsed)
        ):
            op_id = str(raw_props.get("id") or parsed.get("id") or entity_id)
            try:
                ops_with_hidden, _ = operator_visible_endpoints(g, [op_id], vis)
            except Exception:  # noqa: BLE001, RUF100
                return None, {}, None, []
            if op_id in ops_with_hidden:
                return None, {}, None, []
    parsed["type"] = label
    return label, parsed, key, labels


#: Safe label-identifier pattern — fail-closed before interpolating a graph
#: label into Cypher (issue #327 security review). Node labels are created by
#: the app's own hardcoded MERGE statements today, but a future data-derived
#: label must never reach query text.
_SAFE_LABEL_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


#: The identity expression a hop binds for a node: ``id`` | ``url`` | ``eventId``,
#: the order `_parse_node_with_identity` and `sdk._fetch_endpoint_info` resolve a
#: neighbour by, and the order this module's own `_resolve_root` reaches a
#: ``:Source`` branch's keys in (its UNION is label-scoped — ``id`` for
#: Point/Subject/Object/Source/Session, ``eventId`` for Event, ``url`` for a
#: url-only Source — so ``url`` is tried after ``id``, as this hop tries it).
#: ⛔ It is THIS module's order, not a global one: `projection`'s
#: `_RESOLVE_BRANCHES` (consumed by `TortoiseSDK.get_entity`) tries
#: ``id`` | ``eventId`` | ``url`` — ``eventId`` BEFORE ``url`` — and
#: `entity_reads.entity_relations` coalesces ``id``, ``eventId``, ``url``. A node
#: carrying both ``url`` and ``eventId`` and no ``id`` would be named differently
#: here than there; no writer in this tree sets that shape, and the three orders
#: are stated rather than assumed equal.
_HOP_ID = "coalesce({a}.id, {a}.url, {a}.eventId)"
_HOP_ID_N = _HOP_ID.format(a="n")
_HOP_ID_M = _HOP_ID.format(a="m")

#: The traversed edge's endpoints, as the two columns every hop appends (#14852).
#: ⛔ THE PAIR, NOT A DIRECTION TOKEN — and the reason is multi-hop, not taste.
#: `entityProfile`/`tortoise_traverse` run a BFS and dedupe on `visited`, so a
#: node is reported once, by the FIRST hop that reached it: at depth 2 a bare
#: `direction` says which way the edge runs relative to the node at depth 1 — a
#: node the payload does not identify — so the token would be unreadable exactly
#: where the graph is deepest. Naming both endpoints is orientation-complete at
#: ANY depth, with nothing left to a second query.
#:
#: The correspondence to the REST door (`entity_reads.entity_relations`'s
#: `direction`, relative to the anchored entity) is what makes the two doors agree
#: without a second vocabulary: `_from == <anchor>` is that door's "out",
#: `_to == <anchor>` its "in" — for every edge whose endpoints both doors resolve
#: to the same identity (see `_HOP_ID` on the one order where they would not).
#:
#: Per-hop frontier-node match: label AND identity key on the SOURCE side in
#: BOTH directions. (Verified: `MATCH (n:Point)<-[r]-(m)` -> Index Scan; the
#: neighbor-labeled form `MATCH (n)<-[r]-(m:Point)` degrades to All Node Scan —
#: the trap.) The key is the one the frontier node was found by: the root's own
#: key (``url`` for a url-only `:Source`, #5448), and for a DISCOVERED neighbour
#: the property its identity came from (#8538 — assuming ``id`` left a url-keyed
#: `:Source` unreachable for every hop after the one that found it).
#: The edge types :func:`search_engine.get_relationships` owns — the EPISTEMIC
#: projection (`IMPL`/`NAND` operator types, `hasPart` operator edges), read by
#: that accessor as whole RELATIONSHIPS (operator or direct edge, with
#: mechanism/predicate/operator_id). ⛔ One home for the fact that these are the
#: epistemic family, so the structural leg below can declare itself the
#: complement rather than re-spell the list (#15097).
_EPISTEMIC_EDGE_TYPES = ("IMPL", "NAND")

#: The STRUCTURAL filter a `structural_only` hop applies (#15097): every edge
#: that is NOT the epistemic family, and never an OPERATOR peer.
#:
#: ⚠️ Both halves are load-bearing. Dropping the peer half would report the
#: root's own operator hops as structural neighbours — the operator is the
#: *mechanism* of a relationship, not a peer belief, and the epistemic leg
#: already names it (`operator_id`). Dropping the type half would report an
#: operator-less DIRECT `IMPL`/`NAND` edge a second time (once structural, once
#: epistemic), which is the duplicate-entry shape the merge in
#: `sdk._expand_relationships` dedupes on.
#:
#: `hasPart` is deliberately NOT in the excluded set: it is BOTH an operator
#: typed edge and ONTOLOGY §3's standing part/whole relation, and the peer test
#: is what distinguishes them — a `hasPart` edge to a non-operator is structural
#: containment (kept), one to an operator is that operator's typed edge (owned
#: by the epistemic leg). `mitigated_by` (a mitigation Point attached to an
#: operator bridge, §3.9) reaches a non-operator peer and is likewise structural.
_SKOS_TAXONOMY_WHERE = (
    "AND type(r) <> 'HAS_KIND' AND type(r) <> 'HAS_GENRE' "
    "AND type(r) <> 'BROADER' AND type(r) <> 'RELATED' "
    "AND type(r) <> 'EXACT_MATCH' "
    "AND NOT m:Concept AND NOT m:ConceptScheme "
)

_STRUCTURAL_ONLY_WHERE = (
    "AND type(r) <> 'IMPL' AND type(r) <> 'NAND' "
    "AND (m.is_operator IS NULL OR m.is_operator = false) "
    "AND m.op_type IS NULL "
)


def _hop_query(label: str, key: str = "id", *,
               structural_only: bool = False) -> str | None:
    if not _SAFE_LABEL_RE.match(label or "") or key not in _HOP_KEYS:
        # Unknown label -> no nodes match (legacy behavior: the property-id
        # lookup matched nothing for labels without an id property).
        return None
    # #8538: the dedupe filter compares the NEIGHBOUR's canonical identity, not
    # `m.id` alone. A url-keyed `:Source` has no `id` property, so `NOT m.id IN
    # $visited` evaluated to NULL for it and Cypher's WHERE dropped the row —
    # the node existed, `get_entity` resolved it, and navigation never saw it.
    # `coalesce(m.id, m.url, m.eventId)` is the same order `_node_identity`
    # resolves (and the same coalesce `sdk._fetch_endpoint_info` uses), so the
    # value compared here is exactly the value `_parse_node_with_identity`
    # records in `visited` and binds on the next hop. A node carrying NONE of
    # the three still coalesces to NULL and is skipped — unchanged, and
    # deliberate: it has no public identity any read path could address.
    structural = (_SKOS_TAXONOMY_WHERE + _STRUCTURAL_ONLY_WHERE) if structural_only else _SKOS_TAXONOMY_WHERE
    return (
        f"MATCH (n:{label} {{{key}:$eid}})-[r]->(m) "
        f"WHERE NOT coalesce(m.id, m.url, m.eventId) IN $visited "
        f"{structural}"
        f"RETURN m, type(r), r.idx, "
        # ⛔ The SAME aliases on both branches: a UNION matches columns by NAME,
        # so two anonymous `coalesce(…)` projections fail the whole statement
        # with "All sub queries in a UNION must have the same column names"
        # (measured on FalkorDB — the first cut of this change did exactly that).
        f"       {_HOP_ID_N} AS edge_from, {_HOP_ID_M} AS edge_to, "
        # #15097: the edge's own declared verb. `type(r)` is the MECHANISM; a
        # structural edge's `r.label` is the PREDICATE the caller reads
        # (`extractedFrom`, `aboutObject`, `references`, …), and the expand arm
        # reports both — so the walk carries it rather than the reader re-asking.
        f"       coalesce(r.label, '') AS edge_label UNION "
        f"MATCH (n:{label} {{{key}:$eid}})<-[r]-(m) "
        f"WHERE NOT coalesce(m.id, m.url, m.eventId) IN $visited "
        f"{structural}"
        # ⛔ #14852: the two branches used to return the SAME three columns, so
        # which way the traversed edge RUNS was gone by the time the row was
        # read — `-[r]->` and `<-[r]-` produced indistinguishable rows. Each
        # branch now names the edge's own endpoints in the EDGE's order: the
        # arrow above leaves `n`; this one leaves `m` (see `_HOP_ID_N`/`_M` for
        # why the pair, not a direction token).
        f"RETURN m, type(r), r.idx, "
        f"       {_HOP_ID_M} AS edge_from, {_HOP_ID_N} AS edge_to, "
        f"       coalesce(r.label, '') AS edge_label"
    )


#: The buckets a walk's neighbours are filed under, in the order the payload
#: reports them (#15097). ⛔ This is an ONTOLOGY mapping, not a convenience list
#: (`docs/ONTOLOGY.md` §2 layer table):
#:
#:   semantic    → `objects`, `subjects`, `documents`  (a document IS a `:Source`,
#:                                                       D10 / §4.4)
#:   epistemic   → `points` (a claim) and `operators` (a RELATION, not a claim)
#:   procedural  → `events` (§2; an `:Event` carries a lifecycle since #15147)
#:   episodic    → `sessions` (the container the capture path `CONTAINS` points in)
#:
#: `other` is the ONE honest home for a label this walk does not know. Before
#: #15097 an unknown node fell through to `points` — which is how a `:Source`, a
#: `:Session` and a NAND operator came to be reported as peer BELIEFS, the
#: category error the customer read as "my knowledge is not connected".
WALK_BUCKETS: tuple[str, ...] = (
    "points", "operators", "documents", "events", "subjects", "objects",
    "sessions", "other",
)

#: Label → bucket for the labels this product writes. A label NOT in this table
#: is `other` — never `points` (see `WALK_BUCKETS`). Kept as a declaration so the
#: profile arm and the expand arm classify through ONE function.
_LABEL_BUCKETS: dict[str, str] = {
    "point": "points", "object": "objects", "subject": "subjects",
    "event": "events", "session": "sessions",
    # D10 / §4.4: a document IS a `:Source`. The bare `:Document` arm is retained
    # for a pre-rebuild graph that still holds those nodes.
    "source": "documents", "document": "documents",
}


def is_operator_node(props: dict) -> bool:
    """Is this parsed node an OPERATOR — a relationship, not a peer belief?

    The #943 parity predicate every operator read uses
    (``is_operator = true OR op_type IS NOT NULL``): a node carrying ``op_type``
    is an operator even when the boolean flag is absent, which is the shape the
    write path can produce and nothing refuses. Applied to the node's own stored
    properties, never to a `related_content` heuristic.
    """
    return props.get("op_type") is not None or props.get("is_operator") in (
        True, "true")


def bucket_for_node(node: dict) -> str:
    """The ONE bucket a parsed node belongs in (#15097).

    `node` is a `_parse_node*` result: its label in ``type`` and its stored
    properties beside it. An operator is filed under ``operators`` even though
    its label is ``Point`` — the label says how it is stored, the bucket says
    what it IS, and a caller reading ``connected.points`` is reading peer
    beliefs.
    """
    label = (node.get("type") or "").lower()
    if label == "point" and is_operator_node(node):
        return "operators"
    return _LABEL_BUCKETS.get(label, "other")


def bucket_for(labels: Any, props: dict) -> str:
    """`bucket_for_node` for a node given as `(labels, properties)`.

    Used by readers that hold a raw label set rather than a parsed node (the
    expand arm's batched neighbour read). The label set is graded in the SAME
    order `_parse_node_with_identity` publishes it — `labels[0]` is the node's
    `type` — so the two callers cannot disagree about one node's bucket.
    """
    label = next(iter(labels or ()), "") or ""
    return bucket_for_node({**props, "type": label})


#: The (label, identity property) branches a neighbour's facts are read through,
#: in `_IDENTITY_KEY_ORDER` order. ONE branch per pair so every branch stays
#: range-index backed (#7853: `:Event` carries an index on `eventId` only, so an
#: id-bound Event branch would be an unindexed label scan; `:Source` carries
#: `url` as its secondary identity, #4649).
_FACT_BRANCHES: tuple[tuple[str, str], ...] = (
    ("Point", "id"), ("Subject", "id"), ("Object", "id"),
    ("Source", "id"), ("Source", "url"), ("Session", "id"),
    ("Event", "eventId"),
)


def neighbour_facts(
    g: Any, ids: Any, *, visible_ids: frozenset[str] | None = None,
) -> dict[Any, dict]:
    """The ONE batched neighbour read behind an expand payload (#15097).

    Maps each requested identity → ``{type, labels, kind, content, status, bucket}``,
    read once for the whole fan-out (no N+1) and passed through the SAME
    ``#3998`` disclosure rule the profile arm publishes with
    (``_publishable_payload``) — so a `:Source` cannot hand its stored payload to
    the expand arm while the profile arm withholds it, and vice versa.

    ``content`` is the neighbour's text under one coalesce per layer
    (``content`` | ``name`` | its identity), the same shape
    ``search_engine.get_relationships`` uses for ``related_content`` — and it is
    deliberately NOT truncated here: this is the EXPAND side of the list/expand
    split (#1353 D14), whose whole purpose is the full payload. The 200-character
    cut belongs to the search LIST view and stays there.

    ``status`` goes through ``live.status_as_reported``, so a `:Source` or a
    `:Session` reports ``""`` (its layer has no ``status`` family) rather than a
    fabricated ``live``. An `:Event` joined the status-carrying layers at #15147
    (a deliberation's states read through one id — the reversal of #13100), so an
    UNWORDED Event reports ``live`` like any other carrying peer. ``""`` keeps its
    own meaning — "this layer exposes no ``status`` family" — and is now carried
    by ``:Source``/``:Session``.

    A label leg that RAISES is logged and skipped, never folded into an empty
    answer for every neighbour: the sweep only ever adds (the same isolation
    `_expand_relationships` applies to its status sweep, #6976's class).
    """
    vis = resolve_visible_ids(visible_ids)
    wanted: list[Any] = []
    for ident in ids or ():
        if ident is None:
            continue
        try:
            hash(ident)
        except TypeError:
            # A NON-SCALAR identity (a replayed-JSONL diagnostic row reaches the
            # expand arm as a list `related_id`, kept by design — #6976). It can
            # never match a graph property, and it is unhashable, so it must be
            # skipped HERE rather than raise: one corrupt row may cost that one
            # entry its decoration, never the batch (D1).
            continue
        if vis is not None and not is_id_visible(ident, vis):
            continue
        if ident not in wanted:
            wanted.append(ident)
    if not wanted:
        return {}
    out: dict[Any, dict] = {}
    for label, key in _FACT_BRANCHES:
        try:
            rows = g.query(
                f"MATCH (n:{label}) WHERE n.{key} IN $ids "
                f"RETURN n.{key} AS k, labels(n) AS labels, "
                "       properties(n) AS props",
                params={"ids": wanted}, timeout=200,
            ).result_set
        except Exception:  # noqa: BLE001, RUF100
            _logger.warning(
                "neighbour facts: the %s.%s leg failed — the other labels' "
                "neighbours are kept", label, key, exc_info=True)
            continue
        for row in rows:
            ident, labels, props = row[0], list(row[1] or ()), dict(row[2] or {})
            # FIRST label leg wins (a url-keyed `:Source` matches both its
            # branches; the row is the same node either way).
            if ident in out:
                continue
            published = _sanitize_nav_payload(props, labels, visible_ids=vis)
            out[ident] = neighbour_fact(published, labels)
    return out


def neighbour_fact(published: dict, labels: list[str]) -> dict:
    """Format a visibility-filtered neighbour for either store."""
    from .live import status_as_reported

    content = (
        published.get("content")
        or published.get("name")
        or published.get("url")
        or published.get("eventId")
    )
    kind = (
        published.get("pointKind")
        or published.get("objectKind")
        or published.get("subjectKind")
        or published.get("eventKind")
    )
    first = labels[0] if labels else ""
    return {
        "type": first,
        "labels": labels,
        "kind": "" if kind is None else str(kind),
        "content": "" if content is None else str(content),
        "status": status_as_reported(published.get("status"), label=first or None),
        "bucket": bucket_for(labels, published),
    }


class WalkedNode(NamedTuple):
    """One neighbour discovered by :func:`walk`, with the edge that reached it.

    The RAW record: nothing here is annotated onto `node`, so each VIEW decides
    its own public shape (`entityProfile` publishes `_relationship`/`_idx`/
    `_from`/`_to`; `tortoise_traverse` publishes them as plain keys; the expand
    arm builds relationship entries). ⛔ Written this way on purpose — the three
    readers used to be three copies of one BFS loop (#15097).
    """

    node: dict
    identity: Any
    key: str
    relationship: str | None
    idx: Any
    from_id: Any
    to_id: Any
    edge_label: str
    depth: int
    persisted_belief: float | None = None


class Walk(NamedTuple):
    """The ONE traversal both `explore_connections` arms read (#15097)."""

    label: str
    entity: dict
    key: str | None
    labels: list[str]
    nodes: list[WalkedNode]

    @property
    def found(self) -> bool:
        return bool(self.label)


def walk(
    g: Any,
    entity_id: str,
    hops: int = 2,
    *,
    structural_only: bool = False,
    visible_ids: frozenset[str] | None = None,
) -> Walk:
    """BFS from an entity node, returning the RAW neighbour records.

    The single traversal implementation (`entityProfile`, `tortoise_traverse` and
    `sdk._expand_relationships`' structural leg all consume it, #15097). `hops`
    bounds the walk; every hop binds the frontier node's label AND identity key on
    the source side so each hop is range-index backed (#327, #5448, #8538).

    ``structural_only`` narrows the EDGE families to the structural complement
    (`_STRUCTURAL_ONLY_WHERE`): provenance, containment and entity links, which
    the epistemic accessor `search_engine.get_relationships` has never read. It
    is a filter on ONE walk, never a second traversal.
    """
    vis = resolve_visible_ids(visible_ids)
    root_label, root, root_key, root_labels = _resolve_root(
        g, entity_id, visible_ids=vis,
    )
    if root_label is None:
        return Walk("", {}, None, [], [])

    visited: set[Any] = {entity_id}
    if root.get("id"):
        visited.add(root["id"])
    frontier: list[tuple[Any, str, str]] = [(entity_id, root_label, root_key)]
    nodes: list[WalkedNode] = []

    for depth in range(1, hops + 1):
        next_frontier: list[tuple[Any, str, str]] = []
        hop_candidates: list[
            tuple[dict, Any, str, float | None, str | None, Any, Any, Any, str]
        ] = []
        for fid, flabel, fkey in frontier:
            hq = _hop_query(flabel, fkey, structural_only=structural_only)
            rows = (g.query(hq, params={"eid": fid, "visited": list(visited)})
                    .result_set if hq else [])
            for row in rows:
                node, nid, nkey, belief = _parse_node_full(row[0], visible_ids=vis)
                rel_type = row[1] if len(row) > 1 else None
                # #6101: idx 0 = the operator's SOURCE, >= 1 = a TARGET, None on
                # non-operator edges.
                edge_idx = row[2] if len(row) > 2 else None
                # #14852: the hop's edge endpoints, edge-order, on BOTH branches.
                edge_from = row[3] if len(row) > 3 else None
                edge_to = row[4] if len(row) > 4 else None
                # #15097: the edge's declared verb; absent on a pre-#15097 mock
                # row (length <= 5), which reads as "no label" not as an error.
                edge_label = (row[5] or "") if len(row) > 5 else ""
                hop_candidates.append((
                    node, nid, nkey, belief,
                    rel_type, edge_idx, edge_from, edge_to, edge_label,
                ))

        ops_with_hidden: set[str] = set()
        if vis is not None and hop_candidates:
            op_nids = list(dict.fromkeys(
                str(nid)
                for node, nid, *_ in hop_candidates
                if nid and nid not in visited and is_operator_node(node)
            ))
            if op_nids:
                try:
                    ops_with_hidden, _ = operator_visible_endpoints(g, op_nids, vis)
                except Exception:  # noqa: BLE001, RUF100
                    # Fail closed (#16596 F5): an unreadable operator visibility
                    # probe must never expose an operator or traverse through it.
                    ops_with_hidden = set(op_nids)

        for (
            node, nid, nkey, belief,
            rel_type, edge_idx, edge_from, edge_to, edge_label,
        ) in hop_candidates:
            if not nid or nid in visited:
                continue
            if vis is not None:
                if is_operator_node(node):
                    if str(nid) in ops_with_hidden:
                        visited.add(nid)
                        continue
                elif not is_id_visible(nid, vis):
                    visited.add(nid)
                    continue
            nodes.append(WalkedNode(
                node=node, identity=nid, key=nkey,
                relationship=rel_type, idx=edge_idx,
                from_id=edge_from, to_id=edge_to,
                edge_label=edge_label, depth=depth,
                persisted_belief=belief))
            visited.add(nid)
            next_frontier.append((nid, node.get("type") or "", nkey))
        frontier = next_frontier

    return Walk(root_label, root, root_key, root_labels, nodes)


def entityProfile(
    db: Any,               # FalkorDB client (duck-typed: needs .select_graph())
    graph_name: str,        # e.g. "tortoise", "episodic"
    entity_id: str,
    hops: int = 2,
    pointKind: str | None = None,
    confidenceMin: float | None = None,
) -> dict:
    """BFS from an entity node, following all edge types up to `hops` depth.

    Returns {entity: {...}, connected: {points, operators, documents, events,
    subjects, objects, sessions, other}} — every bucket ALWAYS present, and each
    neighbour filed under the ONE bucket its type declares (`WALK_BUCKETS`, an
    ontology mapping from `docs/ONTOLOGY.md` §2, #15097). ⛔ A `:Source`/`:Session`
    is NEVER a `point`, and an OPERATOR is filed under `operators` rather than
    presented as a peer belief — before #15097 every unrecognised label fell
    through to `points`, which is how a provenance-only claim read as
    "no connections" to a caller reading the typed buckets.

    Categorizes connected nodes by label, optionally filtering by pointKind and confidenceMin.
    Each connected node carries ``_relationship`` (edge type) and ``_idx`` (#6101 —
    the traversed edge's idx: on an operator's IMPL/NAND/hasPart edge 0 names the
    operator's SOURCE and >= 1 a TARGET; ``None`` when the edge carries no idx),
    plus ``_from``/``_to`` (#14852) — the traversed edge's two endpoint ids, in
    the edge's own order, so a caller can state whether it runs `A → B` or
    `B → A` **from this payload** rather than inferring it from the order two
    nodes happen to be listed in. Both are identity strings (``id`` | ``url`` |
    ``eventId``), the same values ``node.id`` carries. ⛔ NEITHER IS NULL on a
    live row: `_hop_query`'s ``WHERE NOT coalesce(m.id, m.url, m.eventId) IN
    $visited`` drops a neighbour carrying none of the three BEFORE it can be
    emitted, and the frontier end is non-null by construction. A ``None`` here is
    therefore a SHORT/MALFORMED row (the pre-#14852 mock shape), never a
    null-identity endpoint — which is what the manifest row states.
    """
    g = db.select_graph(graph_name)

    # The walk is `navigation.walk` — the SAME traversal the expand arm reads
    # (#15097). This function is a VIEW over it: it publishes the neighbours
    # bucketed, it does not traverse.
    return profile_from_walk(
        walk(g, entity_id, hops), point_kind=pointKind, confidence_min=confidenceMin
    )


def _profile_node(node: dict) -> dict:
    # Queue state belongs to the graph cache, not the durable connection
    # profile. Leave the walk intact for readers that inspect freshness.
    return {k: v for k, v in node.items()
            if k not in {"ep_dirty", "ep_dirty_at", "ep_retry_attempts"}}


def profile_from_walk(
    walked: Walk,
    *,
    point_kind: str | None = None,
    confidence_min: float | None = None,
) -> dict:
    """Publish a :class:`Walk` as the `entityProfile` shape.

    Split out of :func:`entityProfile` so the record-backed walk in
    :mod:`tortoise.decision_connections` renders through the SAME view (one bucketing
    rule, one filter rule, one payload shape) instead of a second copy.
    """
    if not walked.found:
        return {"entity": {}, "connected": {b: [] for b in WALK_BUCKETS}}
    root = _profile_node(walked.entity)

    # Categorize by the node's DECLARED type, one bucket each.
    result: dict[str, list] = {b: [] for b in WALK_BUCKETS}
    for walked_node in walked.nodes:
        node = _profile_node(walked_node.node)
        node["_relationship"] = walked_node.relationship
        node["_idx"] = walked_node.idx
        node["_from"] = walked_node.from_id
        node["_to"] = walked_node.to_id
        # Apply filters
        if point_kind and node.get("pointKind") != point_kind:
            continue
        if confidence_min is not None:
            # #11702: `node.get("confidence", 0.5)` fabricated the neutral
            # Beta(1,1) mean for a claim with NO persisted belief, so a floor at
            # or below 0.5 admitted it as if it carried neutral evidence — the
            # same defect `min_confidence` on search/recall had.
            #
            # ⚠️ But the mirror is not the only place a belief is PERSISTED: a
            # claim written by any path other than the EP flush carries
            # posterior/prior α/β and NO `n.confidence` mirror (the population
            # `_fetch_point_signals`' "a node the flush never reached" fallback
            # exists for). Reading the mirror alone made a claim MEASURED at 0.9
            # read `conf is None` and drop out of every floor — a recall
            # regression, and a second presence rule on a read surface.
            #
            # `_persisted_belief` delegates to `search_engine.belief_value`, the
            # ONE Python reader, so this surface cannot re-decide precedence or
            # presence for itself (which is how `analyze` came to answer 1/4 for
            # a half pair). An absent belief still has no number to clear a
            # floor with: it is kept only by the no-op default (0.0 / None) and
            # excluded by any real floor.
            conf = (
                walked_node.persisted_belief
                if walked_node.persisted_belief is not None
                else _persisted_belief(node)
            )
            if conf is None:
                if confidence_min > 0.0:
                    continue
            elif conf < confidence_min:
                continue
        # Categorize — ONE function, the same one the expand arm buckets with.
        result[bucket_for_node(node)].append(node)

    return {"entity": root, "connected": result}


def expand_entries(
    point_id: str,
    walked: Walk,
    epistemic: list[dict],
    facts: dict[Any, dict],
) -> list[dict]:
    """Assemble the `explore_connections(include_content=True)` payload.

    Shared by the graph walk in :meth:`TortoiseSDK._expand_relationships` and
    the record-backed walk (#17795) so both stores publish the SAME entry shape,
    direction rule and bucket rule; both legs are already rows (epistemic and
    structural) and ``facts`` is the batched neighbour-fact map.
    """
    if not walked.found:
        return []
    # An OPERATOR anchor contributes no structural entries: its own typed edges
    # are the relationship it IS (#6976 / #8996 R4).
    structural = [] if is_operator_node(walked.entity) else walked.nodes

    def _fact(rid: Any) -> dict:
        # A non-scalar `related_id` (a replayed-JSONL diagnostic) is unhashable:
        # it must cost that one entry its decoration, never the whole read (D1).
        try:
            return facts.get(rid) or {}
        except TypeError:
            return {}

    entries: list[dict] = []
    for rel in epistemic:
        fact = _fact(rel.get("related_id"))
        entry = dict(rel)
        entry["related_content"] = fact.get("content") or rel.get("related_content") or ""
        entry["related_kind"] = fact.get("kind") or rel.get("related_kind") or ""
        entry["related_status"] = fact.get("status", "")
        entry["related_type"] = fact.get("type", "")
        entry["bucket"] = fact.get("bucket") or "points"
        entry["relationship"] = rel.get("mechanism", "")
        # 1 hop for a direct edge, 2 through the operator that mediates it.
        entry["depth"] = 2 if rel.get("operator_id") else 1
        entries.append(entry)

    for walked_node in structural:
        fact = _fact(walked_node.identity)
        endpoints = (walked_node.from_id, walked_node.to_id)
        entries.append(
            {
                "predicate": walked_node.edge_label or walked_node.relationship or "",
                "mechanism": walked_node.relationship or "",
                "related_id": walked_node.identity,
                "related_kind": fact.get("kind", ""),
                "related_content": fact.get("content", ""),
                # Relative to the ROOT only when the edge touches it; deeper hops
                # state the edge's own endpoints (`from`/`to`) instead, as #14852
                # requires (a token relative to an unlisted node is unreadable at
                # depth).
                "direction": (
                    None
                    if point_id not in endpoints
                    else ("outgoing" if walked_node.from_id == point_id else "incoming")
                ),
                "operator_id": "",
                "related_status": fact.get("status", ""),
                "related_type": fact.get("type", ""),
                "bucket": fact.get("bucket", "other"),
                "relationship": walked_node.relationship or "",
                "from": walked_node.from_id,
                "to": walked_node.to_id,
                "depth": walked_node.depth,
            }
        )

    return entries


def tortoise_traverse(
    db: Any,               # FalkorDB client
    graph_name: str,        # e.g. "tortoise"
    entity_id: str,
    max_hops: int = 2,
) -> dict:
    """Multi-hop graph traversal from an entity following ALL relationship types.

    Returns {entity: {...}, nodes: [{"node": {...}, "relationship": "...",
    "idx": N, "from": id, "to": id, "depth": N}, ...]}. Each connected node
    includes the relationship type, BFS depth, the traversed edge's ``from``/
    ``to`` (#14852 — its two endpoint ids in the edge's own order, so the edge's
    direction is readable from the payload at any depth) and its ``idx`` (#6101)
    — the position of
    the OPERATOR-INPUT end of the edge. On an operator's IMPL/NAND/hasPart edge
    that is 0 for the operator's SOURCE and >= 1 for a TARGET; without ``idx``
    an operator's two endpoints are an unordered pair, so a cycle reads as its
    reverse. The key is ``None`` when the edge carries no ``idx`` (non-operator
    edges, and edges predating the property).
    """
    g = db.select_graph(graph_name)

    # ONE traversal (#15097): the same `walk` `entityProfile` and the expand arm
    # read. This function is a VIEW over it — it publishes the neighbours with
    # their plain-key edge metadata, it does not re-implement the BFS.
    walked = walk(g, entity_id, max_hops)
    nodes: list[dict] = [
        {
            "node": node.node,
            "relationship": node.relationship,
            "idx": node.idx,
            "from": node.from_id,
            "to": node.to_id,
            "depth": node.depth,
        }
        for node in walked.nodes
    ]

    return {"entity": walked.entity, "nodes": nodes}


# ── Shared helper ──────────────────────────────────────

def _persisted_belief(node: dict) -> float | None:
    """The claim's PERSISTED belief mean, or ``None`` when it has none (#11702).

    The repo-wide precedence, so this surface cannot disagree with the rankers
    and the `ep` block about one claim:

    * the served ``n.confidence`` MIRROR first (the EP flush writes it, and the
      staleness is fixed at ALL THREE write paths — ``set_point_baseline``
      refreshes it, the EP evidence pre-write clears it with the posterior, and
      ``update_point`` clears it when it moves the pair);
    * then the persisted pair mean. Each operand is coalesced on its OWN —
      ``posterior_alpha or ep_alpha`` for α, ``posterior_beta or ep_beta`` for β
      — exactly the precedence ``ep_has_belief_cypher``/``ep_state`` apply in
      Cypher, so all three agree on every stored shape. ⛔ That means a HALF
      posterior beside a complete prior DOES mix the pairs (α from the
      posterior, β from the prior); it is the coalesce that is authoritative,
      not a same-pair rule, and a reader must not "restore" one here.
    * **absence is decided by the shared presence predicate**, never by the
      value: no mirror and no complete α/β pair means there is nothing to
      report, and a read must answer ``None`` rather than the Beta(1,1) ``0.5``
      this used to fabricate.

    A pair that is complete but sums to zero is ``absent`` — Beta(0, 0) is not a
    distribution — so it answers ``None`` too, which is the same rule
    ``ep_has_belief_cypher`` spells in Cypher.

    ⛔ This function DELEGATES to :func:`search_engine.belief_value` rather than
    implementing the rule: two implementations of "what is a belief" is the
    defect class #11702 removes, and the next reader would have to keep them in
    step by hand.
    """
    return belief_value(
        confidence=node.get("confidence"),
        posterior_alpha=node.get("posterior_alpha"),
        posterior_beta=node.get("posterior_beta"),
        ep_alpha=node.get("ep_alpha"),
        ep_beta=node.get("ep_beta"),
    )


def _parse_node_full(
    node: Any, *, visible_ids: frozenset[str] | None = None,
) -> tuple[dict, Any, str, float | None]:
    """Parse FalkorDB Node → ``(sanitized dict, identity value, identity key, belief)``.

    Applies the SAME ``#3998`` whole-label-set publishability rule, ``#16596``
    EP internal/visibility stripping, and ``#15429`` vector stripping as
    ``_resolve_root`` so root and neighbours never diverge. The persisted
    belief mean (shared EP mean) is evaluated before stripping α/β under an
    active visibility scope so ``entityProfile(confidenceMin=...)`` still
    honours posterior-only claims without exposing raw α/β operands.
    """
    if hasattr(node, 'properties'):
        raw_props = dict(node.properties)
        labels = list(node.labels or [])
        raw_id = str(node.id)
    else:
        # Raw list form: [id, [labels], [[k, v], ...]]
        raw_props = {k: v for k, v in node[2]}
        labels = list(node[1] or [])
        raw_id = str(node[0])
    value, key = _node_identity(raw_props)
    belief = _persisted_belief(raw_props)
    props = _sanitize_nav_payload(raw_props, labels, visible_ids=visible_ids)
    if value is None:
        # No public identity at all: the internal handle is the only dedupe key
        # available (test mocks, and a corrupt node). Such a node is
        # unreachable through every read path AND is skipped by `_hop_query`'s
        # coalesce filter (NULL there too), so in production this value never
        # leaves the BFS's own `visited` set.
        value, key = raw_id, "id"
    props["id"] = value
    props["type"] = labels[0] if labels else "unknown"
    return props, value, key, belief


def _parse_node_with_identity(
    node: Any, *, visible_ids: frozenset[str] | None = None,
) -> tuple[dict, Any, str]:
    """Parse FalkorDB Node → ``(flat dict, identity value, identity key)``.

    The identity is resolved from the RAW property map, BEFORE the public
    ``id`` is synthesised. That order is load-bearing (#8538): a url-keyed
    ``:Source`` given ``id = url`` and then asked for its identity would report
    key ``id``, and the next hop would bind ``{id:$eid}`` — matching nothing.
    Resolving first keeps the key the node is ACTUALLY addressable by.

    The public ``id`` is the node's canonical identity (``id`` | ``url`` |
    ``eventId``), so a url-keyed ``:Source`` surfaces as ``id = url``: the same
    value ``_resolve_root``/``get_entity``/``_RESOLVE_BRANCHES`` resolve it by,
    and never the internal FalkorDB numeric handle (#44).
    """
    props, value, key, _ = _parse_node_full(node, visible_ids=visible_ids)
    return props, value, key


def _parse_node(node: Any) -> dict:
    """Parse FalkorDB Node → flat dict {id, type, ...properties}.

    Handles FalkorDB Node objects (1.6+) and raw list form for testing.

    Prefers the public ``id`` property (ULID) from node properties over the
    internal FalkorDB numeric node ID.  Falls back to the internal ID only
    when nodes lack any public identity property (``id`` | ``url`` |
    ``eventId``) — edge case, typically test mocks.  See #44: traverse was
    leaking internal IDs downstream; see #8538: a url-keyed ``:Source`` has no
    ``id``, and its public identity is its ``url``, so that is what ``id``
    becomes.
    """
    return _parse_node_with_identity(node)[0]


def _filter_source_props(props: dict) -> dict:
    """#3998 (D30): a `:Source` bag must not leave the graph unfiltered.

    `entityProfile` and `tortoise_traverse` are LIVE MCP tools, and a graph
    written before the `:Source` passthrough closed still holds payload-bearing
    Sources — so an unfiltered bag here re-hands the bytes the read filter
    closes elsewhere, one module away from it. The filter runs BEFORE the
    synthetic `type` key is set: `type` is not a stored property, so the
    declaration filter would drop it.
    """
    from tortoise.projection.entities import filter_source_props

    return filter_source_props(props)[0]


def _publishable_payload(props: dict, labels: list[str]) -> dict:
    """A root's property map under the shared ``#3998`` rule, graded as a SET.

    Delegates to ``projection.entities.publishable_payload`` — the one
    composition of the shared decision (``label_set_publishable``) and the
    shared filter (``filter_source_props``) — for the reason
    ``_filter_source_props`` above delegates a single label: a second spelling of
    the rule here is a second rule, and this module's root is a read path that
    ``entityProfile``, ``tortoise_traverse`` AND ``entity_relations`` all
    publish.
    """
    from tortoise.projection.entities import publishable_payload

    return publishable_payload(props, labels)


def _sanitize_nav_payload(
    props: dict,
    labels: list[str],
    *,
    visible_ids: frozenset[str] | None = None,
) -> dict:
    """Sanitize any navigation node map (root or neighbour) for wire output.

    Enforces ``#3998`` label-set publishability, ``#16596`` internal EP
    pressure & visibility-scoped accumulator/conflict stripping, and ``#15429``
    embedding vector stripping uniformly across root and neighbour nodes.
    """
    cleaned = _publishable_payload(dict(props), labels)
    cleaned = strip_internal_ep_props(cleaned, visible_ids=visible_ids)
    if any(k in cleaned for k in _NAV_VECTOR_PROPS):
        cleaned = {k: v for k, v in cleaned.items() if k not in _NAV_VECTOR_PROPS}
    return cleaned
