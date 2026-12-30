"""Read a saved decision's neighbourhood in one tenant-scoped snapshot.

Residency in FalkorDB says nothing about completeness, even when the root is
still present. Use the record for the whole walk, without admitting any nodes.
"""

from __future__ import annotations

import contextvars
import threading
from collections import defaultdict
from contextlib import closing
from typing import Any

from . import navigation as nav
from . import record_serve as rs
from .ep_visibility import is_id_visible, resolve_visible_ids
from .record_projection import scope_connection
from .record_writer import is_usable_tenant, record_tenant_effective

Coord = tuple[str, str]
_LABELS = ("Point", "Subject", "Object", "Source", "Session", "Event")
_OPERATOR_EDGES = {"IMPL", "NAND", "hasPart"}
_MAX_EDGES = 20_000


class _Neighbourhood:
    def __init__(self, conn, cur, tenant: tuple[str, str]):
        self.conn, self.cur = conn, cur
        self.org, self.graph = tenant
        self.visible = resolve_visible_ids()
        self.nodes: dict[Coord, dict] = {}
        self.remaining = _MAX_EDGES

    def fetch(self, label, keys):
        return rs.read_nodes_batch(
            self.conn, org_id=self.org, graph_id=self.graph, label=label, keys=keys, cur=self.cur
        )

    def decision(self, key):
        # Respect navigation's id precedence. An Event alias or a historical
        # row missing its creation defaults cannot reproduce a live decision.
        labels = rs._rows(
            self.cur,
            """
            SELECT node_label FROM public.node_identity
            WHERE org_id = %s AND graph_id = %s AND node_key = %s
              AND node_label = ANY(%s)
            """,
            (self.org, self.graph, key, list(_LABELS)),
        )
        if [r["node_label"] for r in labels] != ["Event"]:
            return False
        props = self.fetch("Event", [key]).get(key)
        if not props:
            raise rs.RecordServeError("missing Event for saved identity")
        if not rs.servable_decision_event(props, key):
            return False
        self.nodes["Event", key] = props
        return True

    def adjacent(self, frontier):
        """One indexed relation query per frontier, then one batch per label."""
        labels, keys = zip(*frontier, strict=True)
        # The record stores correction links in the superseded Point's state.
        # Match cache_projection.derive_supersession_relations in both directions.
        # Visit selectedIn first so a parallel consideredIn cannot claim the option.
        rows = rs._rows(
            self.cur,
            """
            WITH frontier AS (
                SELECT * FROM unnest(%s::text[], %s::text[]) AS f(label, key)
            ), scope AS (
                SELECT %s::text AS org_id, %s::text AS graph_id
            ), incident AS (
                SELECT f.label, f.key, r.src_label, r.src_key, r.tgt_label,
                       r.tgt_key, r.rel_type, r.idx, r.label AS verb, r.id
                FROM frontier f CROSS JOIN scope s
                JOIN public.relation r USING (org_id, graph_id)
                WHERE ((r.src_label, r.src_key) = (f.label, f.key) OR
                       (r.tgt_label, r.tgt_key) = (f.label, f.key))
                  AND r.src_label = ANY(%s) AND r.tgt_label = ANY(%s)
                  AND r.rel_type NOT IN ('HAS_KIND','HAS_GENRE','BROADER','RELATED','EXACT_MATCH')
                  AND NOT EXISTS (
                      SELECT 1 FROM public.point p
                      WHERE p.org_id = r.org_id AND p.graph_id = r.graph_id
                        AND p.cache_tier <> 'graph'
                        AND (('Point', p.node_key) = (r.src_label, r.src_key)
                          OR ('Point', p.node_key) = (r.tgt_label, r.tgt_key)))
                UNION ALL
                SELECT f.label, f.key, 'Point', successor.node_key, 'Point',
                       old.node_key, 'CORRECTS', 0, NULL, NULL
                FROM frontier f CROSS JOIN scope s
                JOIN public.point old USING (org_id, graph_id)
                JOIN public.point successor ON
                    (successor.org_id, successor.graph_id, successor.node_key) =
                    (old.org_id, old.graph_id, old.props ->> 'superseded_by')
                WHERE f.label = 'Point'
                  AND f.key IN (old.node_key, successor.node_key)
                  AND (old.status = 'superseded' OR old.outdated IS TRUE)
                  AND jsonb_typeof(old.props -> 'superseded_by') = 'string'
                  AND successor.node_key <> ''
                  AND successor.node_key <> old.node_key
                  AND old.cache_tier = 'graph' AND successor.cache_tier = 'graph'
                  AND NOT EXISTS (
                      SELECT 1 FROM public.relation r
                      WHERE (r.org_id, r.graph_id) = (old.org_id, old.graph_id)
                        AND r.rel_type = 'CORRECTS'
                        AND (r.src_label, r.src_key) = ('Point', successor.node_key)
                        AND (r.tgt_label, r.tgt_key) = ('Point', old.node_key))
            )
            SELECT label, key, src_label, src_key, tgt_label, tgt_key, rel_type, idx, verb
            FROM incident
            ORDER BY (rel_type = 'selectedIn') DESC,
                     (src_label, src_key) = (label, key) DESC, id, src_key, tgt_key
            LIMIT %s
            """,
            (
                list(labels),
                list(keys),
                self.org,
                self.graph,
                list(_LABELS),
                list(_LABELS),
                self.remaining + 1,
            ),
        )
        self.remaining -= len(rows)
        if self.remaining < 0:
            raise rs.RecordServeError("decision neighbourhood exceeds read limit")
        edges = defaultdict(list)
        needed = defaultdict(set)
        # A mitigation descriptor also produces a reverse INPUT in the
        # record. The live writer publishes only IMPL and mitigated_by for
        # this pair, both without the operator-member index.
        mitigations = {
            ((r["src_label"], r["src_key"]), (r["tgt_label"], r["tgt_key"]))
            for r in rows
            if r["rel_type"] == "mitigated_by"
        }
        # Every index defaults to zero in the record. Only a matching
        # reverse INPUT identifies an indexed member rather than a plain
        # edge (even hasPart) that happens to touch an operator.
        inputs = {
            ((r["tgt_label"], r["tgt_key"]), (r["src_label"], r["src_key"]), r["idx"])
            for r in rows
            if r["rel_type"] == "INPUT"
        }
        for row in rows:
            anchor = row["label"], row["key"]
            src = row["src_label"], row["src_key"]
            tgt = row["tgt_label"], row["tgt_key"]
            if row["rel_type"] == "INPUT":
                if (src, tgt) in mitigations:
                    continue
            elif (
                row["rel_type"] not in _OPERATOR_EDGES
                or (src, tgt, row["idx"]) not in inputs
                or (tgt, src) in mitigations
            ):
                row["idx"] = None
            peer = tgt if src == anchor else src
            edges[anchor].append((peer, row, src == anchor))
            if peer not in self.nodes:
                needed[peer[0]].add(peer[1])
        for label, keys in needed.items():
            fetched = self.fetch(label, keys)
            if keys - fetched.keys():
                raise rs.RecordServeError("missing endpoint in decision neighbourhood")
            for key, props in fetched.items():
                self.nodes[label, key] = props
        return edges

    def identity(self, coord):
        identity, _ = nav._node_identity(self.nodes[coord])
        if not identity:
            raise rs.RecordServeError("unaddressable decision neighbour")
        return identity

    def payload(self, coord):
        label, _ = coord
        props = nav._sanitize_nav_payload(
            dict(self.nodes[coord]), [label], visible_ids=self.visible
        )
        props.update(id=self.identity(coord), type=label)
        if label == "Point" and isinstance(props.get("content"), str):
            from .ids import content_hash

            props["content_hash"] = content_hash(props["content"])
        return props

    def operator(self, coord):
        return nav.is_operator_node(self.nodes[coord])

    def allowed(self, peer):
        return is_id_visible(self.identity(peer), self.visible)

    def hidden_operators(self, operators, edges):
        if self.visible is None:
            return set()
        hidden = set()
        for op in operators:
            # Match operator_visible_endpoints. Mitigation affects who
            # participates in this check, never which links we expand.
            mitigated = {
                p for p, r, outgoing in edges[op] if outgoing and r["rel_type"] == "mitigated_by"
            }
            participants = {
                p
                for p, r, outgoing in edges[op]
                if not self.operator(p)
                and (
                    (r["rel_type"] == "INPUT" and not outgoing)
                    or (r["rel_type"] in _OPERATOR_EDGES and p not in mitigated)
                )
            }
            if not all(self.allowed(p) for p in participants or {op}):
                hidden.add(op)
        return hidden

    def relationships(self, root, incident, op_edges, hidden):
        """Direct and operator-mediated peers, as in get_relationships."""
        for peer, row, outgoing in incident:
            if row["rel_type"] not in _OPERATOR_EDGES or peer in hidden:
                continue
            if self.operator(peer):
                op = self.nodes[peer]
                for other, edge, _ in op_edges[peer]:
                    if (
                        edge["rel_type"] in _OPERATOR_EDGES
                        and other != root
                        and other[0] in ("Point", "Object", "Subject", "Event")
                        and not self.operator(other)
                        and self.allowed(other)
                    ):
                        yield dict(
                            related_id=self.identity(other),
                            predicate=op.get("label") or "",
                            mechanism=op.get("op_type") or "IMPL",
                            operator_id=self.identity(peer),
                            direction="outgoing" if row["idx"] == 0 else "incoming",
                        )
            elif (
                row["rel_type"] in ("IMPL", "NAND")
                and peer != root
                and peer[0] in ("Point", "Object", "Subject", "Event")
                and self.allowed(peer)
            ):
                yield dict(
                    related_id=self.identity(peer),
                    predicate=row["verb"] or "",
                    mechanism=row["rel_type"],
                    operator_id="",
                    direction="outgoing" if outgoing else "incoming",
                )

    def read(self, key, hops, include_content, point_kind):
        root = ("Event", key)
        if not self.decision(key):
            return None
        if not self.allowed(root):
            return [] if include_content else nav.profile_from_walk(nav.Walk("", {}, None, [], []))
        visited = {key}
        frontier = [root]
        walked = nav.Walk("Event", self.payload(root), "id", ["Event"], [])
        epistemic = []
        # Expand always includes direct and mediated relationships of the
        # anchor. Only its structural leg is bounded by the requested hops.
        for depth in range(1, max(hops, int(include_content)) + 1):
            if not frontier:
                break
            edges = self.adjacent(frontier)
            operators = {
                p
                for group in edges.values()
                for p, _, _ in group
                if self.operator(p) and self.identity(p) not in visited
            }
            need_ops = depth == 1 if include_content else self.visible is not None
            op_edges = self.adjacent(operators) if operators and need_ops else {}
            hidden = self.hidden_operators(operators, op_edges) if need_ops else set()
            if depth == 1 and include_content:
                epistemic = list(self.relationships(root, edges[root], op_edges, hidden))
            if depth > hops:
                break
            following = []
            for anchor in frontier:
                for peer, row, outgoing in edges[anchor]:
                    nid = self.identity(peer)
                    op = self.operator(peer)
                    if nid in visited or peer in hidden or (not op and not self.allowed(peer)):
                        continue
                    if include_content and (op or row["rel_type"] in ("IMPL", "NAND")):
                        continue
                    aid = self.identity(anchor)
                    walked.nodes.append(
                        nav.WalkedNode(
                            node=self.payload(peer),
                            identity=nid,
                            key=nav._node_identity(self.nodes[peer])[1],
                            relationship=row["rel_type"],
                            idx=row["idx"],
                            from_id=aid if outgoing else nid,
                            to_id=nid if outgoing else aid,
                            edge_label=row["verb"] or "",
                            depth=depth,
                        )
                    )
                    visited.add(nid)
                    following.append(peer)
            frontier = following
        if not include_content:
            return nav.profile_from_walk(walked, point_kind=point_kind)
        wanted = {n.identity for n in walked.nodes} | {e["related_id"] for e in epistemic}
        facts = {
            self.identity(c): nav.neighbour_fact(self.payload(c), [c[0]])
            for c in self.nodes
            if self.identity(c) in wanted and self.allowed(c)
        }
        return nav.expand_entries(key, walked, epistemic, facts)


def explore_decision(carried, key, *, mode, **options):
    """Return None to retain the graph path for other kinds of anchor."""
    from .monitoring import record_read_timeout_s

    tenant = record_tenant_effective(carried)
    if not is_usable_tenant(tenant):
        if mode == rs.MODE_RECORD:
            raise rs.RecordServeError("decision read requires a record tenant")
        rs.note_fallback(rs.FALLBACK_RECORD_TENANT_UNRESOLVED)
        return None
    done = threading.Event()
    box: dict[str, Any] = {}

    def run():
        try:
            with (
                closing(rs.open_record(consistent_read=True)) as conn,
                scope_connection(conn, tenant[0]) as cur,
            ):
                box["answer"] = _Neighbourhood(conn, cur, tenant).read(key, **options)
        except BaseException as exc:
            box.update(error=exc, tb=exc.__traceback__)
        finally:
            done.set()

    threading.Thread(
        target=contextvars.copy_context().run, args=(run,), name="decision-connections", daemon=True
    ).start()
    try:
        return rs._await_bounded(done, box, record_read_timeout_s())
    except Exception as exc:
        if not isinstance(exc, (rs.RecordReadBoundMiss, rs.RecordUnavailable)):
            if isinstance(exc, rs.RecordServeError):
                raise
            from psycopg2 import InterfaceError, OperationalError

            if not isinstance(exc, (InterfaceError, OperationalError)):
                raise
        # The SDK can still recognize a resident non-decision anchor.
        raise rs.RecordUnavailable("decision read unavailable") from exc
