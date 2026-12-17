"""Taxonomy tools — read-only entity counting and domain enumeration.

P0-5 tortoise_taxonomy, P0-6 tortoise_list_domains, P0-7 tortoise_list_topics.
One Cypher query per tool. No mutations.
"""
from __future__ import annotations

from typing import Any


def taxonomy(proj) -> dict[str, int]:
    """Count entities by node label. Returns {Point: N, Event: N, ...}.

    D10 (ONTOLOGY v3.15 §4.4): :Document is retired — a document is a :Source,
    so the count is reported under ``Source``.
    """
    from .ep_visibility import resolve_visible_ids

    labels = ("Point", "Event", "Subject", "Object", "Source")
    vis = resolve_visible_ids()
    if vis is not None and len(vis) == 0:
        return {label: 0 for label in labels}
    vis_list = sorted(vis) if vis is not None else None
    result: dict[str, int] = {}
    for label in labels:
        if vis_list is None:
            cypher = f"MATCH (n:{label}) RETURN count(n)"
            q_params = None
        else:
            if label == "Event":
                pred = "(n.id IN $_ep_vis_ids OR n.eventId IN $_ep_vis_ids)"
            elif label == "Source":
                pred = "(n.id IN $_ep_vis_ids OR n.url IN $_ep_vis_ids)"
            else:
                pred = "n.id IN $_ep_vis_ids"
            cypher = f"MATCH (n:{label}) WHERE {pred} RETURN count(n)"
            q_params = {"_ep_vis_ids": vis_list}
        n = proj.g.query(cypher, params=q_params).result_set[0][0]
        result[label] = n
    return result


def list_topics(proj, entity_id: str) -> dict:
    """entityProfile lite: connected topics grouped by kind.

    Returns {entity, pointKind, neighbors: [{pointKind}], neighborCounts: {kind: N}}.
    """
    from .ep_visibility import (
        is_id_visible,
        is_operator_payload,
        operator_visible_endpoints,
        resolve_visible_ids,
    )

    vis = resolve_visible_ids()
    if vis is not None and not is_id_visible(entity_id, vis):
        return {"error": f"Entity {entity_id} not found"}

    entity = proj.g.query(
        "MATCH (n:Point {id:$id}) RETURN properties(n)",
        params={"id": entity_id},
    ).result_set
    if not entity:
        return {"error": f"Entity {entity_id} not found"}

    props = entity[0][0]
    if vis is not None:
        if not is_id_visible(props.get("id") or entity_id, vis):
            return {"error": f"Entity {entity_id} not found"}
        if is_operator_payload(props):
            op_id = str(props.get("id") or entity_id)
            try:
                ops_with_hidden, _ = operator_visible_endpoints(proj.g, [op_id], vis)
            except Exception:
                return {"error": f"Entity {entity_id} not found"}
            if op_id in ops_with_hidden:
                return {"error": f"Entity {entity_id} not found"}

    # Connected neighbors via operators (2-hop: n ← operator → m)
    # ponytail: split into two directed queries — FalkorDB undirected
    # multi-rel-type patterns are unreliable across versions.
    q_params: dict[str, Any] = {"id": entity_id}
    vis_clause = ""
    if vis is not None:
        q_params["_ep_vis_ids"] = sorted(vis)
        vis_clause = " AND m.id IN $_ep_vis_ids"
    neighbors_impl = proj.g.query(
        "MATCH (n:Point {id:$id})<-[r1:IMPL]-(op:Point {is_operator:true})"
        "-[r2:IMPL]->(m:Point) "
        f"WHERE m.id <> n.id AND m.is_operator = false{vis_clause} "
        "RETURN m.pointKind, op.id, m.id",
        params=q_params,
    ).result_set
    neighbors_nand = proj.g.query(
        "MATCH (n:Point {id:$id})<-[r1:NAND]-(op:Point {is_operator:true})"
        "-[r2:NAND]->(m:Point) "
        f"WHERE m.id <> n.id AND m.is_operator = false{vis_clause} "
        "RETURN m.pointKind, op.id, m.id",
        params=q_params,
    ).result_set
    neighbors = neighbors_impl + neighbors_nand
    if vis is not None and neighbors:
        op_ids = list(dict.fromkeys(r[1] for r in neighbors if len(r) >= 2 and r[1]))
        try:
            ops_with_hidden, _ = operator_visible_endpoints(proj.g, op_ids, vis)
        except Exception:
            ops_with_hidden = set(op_ids)
        neighbors = [
            r for r in neighbors
            if (len(r) < 3 or is_id_visible(r[2], vis))
            and (len(r) < 2 or r[1] not in ops_with_hidden)
        ]

    neighbor_list = [
        {"pointKind": r[0]}
        for r in neighbors if r[0] is not None
    ]

    # Count by kind
    kind_counts: dict[str, int] = {}
    for n in neighbor_list:
        k = n["pointKind"] or "unknown"
        kind_counts[k] = kind_counts.get(k, 0) + 1

    return {
        "id": props.get("id"),
        "pointKind": props.get("pointKind"),
        "content": props.get("content", "")[:200],  # ponytail: preview, not full
        "neighbors": neighbor_list,
        "neighborCounts": kind_counts,
    }
