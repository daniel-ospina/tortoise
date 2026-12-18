"""Deterministic Tier-0 grader for the operating-model eval (#15521).

0 LLM calls. Grades ANY populated Tortoise graph — whether written by
``extractor_v2.py`` or by an MCP-only agent — plus the shipped
``tortoise/sense_making.py`` read projections. Every assertion is about the
graph or a projected answer, never about wording.

The six graded surfaces:
  1. Business Spine largest-connected-component coverage
  2. Altitude / noise purity (Daily Ops chatter not promoted into the Spine)
  3. Declared pack-relation compliance across the 5 bridges
  4. Query walkability ("Which goals and customer pain points does Epic X serve?")
  5. Valid ``workspace_url`` deep-links emitted by MCP enrichment
  6. Negative-control abstention score (0 Business Spine entities from chatter)

Plus layer/kind conformance and the three shipped sense_making projections
(``goal_cascade_projection``, ``list_sense_making_decisions``, and the shipped
business-model read ``business_model_blueprint`` — there is no separate
``business_model_projection`` symbol in the product).
"""

from __future__ import annotations

import json
import re
from collections import defaultdict, deque
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

HERE = Path(__file__).resolve().parent
SPEC_PATH = HERE / "fixtures" / "expected.json"

_LAYER_PROP = {
    "Object": "objectKind",
    "Subject": "subjectKind",
    "Event": "eventKind",
    "Point": "pointKind",
    "Source": "sourceKind",
}
_DOMAIN_LABELS = frozenset(_LAYER_PROP)
_INFRA_LABELS = frozenset({"Meta", "EpMeta", "Concept", "ConceptScheme", "Tag", "GraphEvent"})
_INFRA_REL_TYPES = frozenset({
    "HAS_KIND", "BROADER", "EXACT_MATCH", "RELATED", "TAGGED", "HAS_GENRE",
    "INPUT", "CONTAINS",
})
# Provenance / mention edges are legitimate product edges but carry no business
# claim: they must not fake Business-Spine connectivity or query walkability.
_PROVENANCE_PREDICATES = frozenset({
    "aboutsubject", "aboutobject", "aboutevent", "aboutpoint",
    "aboutdocument", "aboutsource", "aboutaction",
    "references", "wasderivedfrom", "extractedfrom",
})
_PROSE_KEYS = frozenset({"relations", "edges", "links", "relation", "edge", "link"})

_DASHBOARD_ORIGIN = "https://app.premiselabs.co"

_WEIGHTS = {
    "coverage": 0.22,
    "noise_purity": 0.13,
    "kind_compliance": 0.15,
    "declared_relations": 0.20,
    "query_walkability": 0.12,
    "workspace_url": 0.08,
    "projections": 0.10,
}


def load_spec(path: Path | None = None) -> dict[str, Any]:
    return json.loads((path or SPEC_PATH).read_text())


def _norm(value: Any) -> str:
    text = str(value or "").casefold()
    text = re.sub(r"[^a-z0-9%$]+", " ", text)
    return " ".join(text.split())


def _bare_kind(kind: Any) -> str:
    return str(kind or "").strip().split(":")[-1].casefold()


def _kind_matches(actual: Any, expected: Any) -> bool:
    if not actual or not expected:
        return False
    a, e = str(actual).strip(), str(expected).strip()
    if a.casefold() == e.casefold():
        return True
    # A pack declares both the namespaced and bare spelling; accept either, but
    # never collapse two DIFFERENT namespaces onto their shared suffix.
    if ":" in a and ":" in e:
        return False
    return _bare_kind(a) == _bare_kind(e)


def _decl_kind_matches(actual_kind: Any, actual_layer: str, declared: Any) -> bool:
    if not declared:
        return True
    declared = str(declared).strip()
    if declared in _DOMAIN_LABELS:
        return actual_layer == declared
    return _kind_matches(actual_kind, declared)


def _node_kind(props: dict[str, Any], layer: str | None = None) -> str:
    if layer and props.get(_LAYER_PROP.get(layer, "")):
        return str(props[_LAYER_PROP[layer]])
    for prop in _LAYER_PROP.values():
        if props.get(prop):
            return str(props[prop])
    return ""


def _node_name(props: dict[str, Any]) -> str:
    for key in ("name", "title", "content", "statement", "label"):
        value = props.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _is_operator(props: dict[str, Any]) -> bool:
    return bool(props.get("is_operator")) or props.get("op_type") is not None


def read_graph(sdk: Any) -> dict[str, Any]:
    """Read domain nodes and edges from a populated Tortoise graph."""
    g = sdk._get_proj().g
    nodes: dict[str, dict[str, Any]] = {}
    for labels, props in g.ro_query("MATCH (n) RETURN labels(n), properties(n)").result_set:
        labels = list(labels or [])
        props = dict(props or {})
        if any(label in _INFRA_LABELS for label in labels):
            continue
        if _is_operator(props):
            continue
        layer = next((label for label in labels if label in _DOMAIN_LABELS), None)
        if layer is None:
            continue
        nid = props.get("id") or props.get("eventId") or props.get("url")
        if not isinstance(nid, str) or not nid:
            continue
        nodes[nid] = {
            "id": nid,
            "labels": labels,
            "layer": layer,
            "kind": _node_kind(props, layer),
            "name": _node_name(props),
            "props": props,
        }

    edges: list[dict[str, Any]] = []
    for a_id, b_id, rel_type, props in g.ro_query(
        "MATCH (a)-[r]->(b) "
        "RETURN coalesce(a.id, a.eventId, a.url), coalesce(b.id, b.eventId, b.url), "
        "       type(r), properties(r)"
    ).result_set:
        if a_id not in nodes or b_id not in nodes:
            continue
        if rel_type in _INFRA_REL_TYPES:
            continue
        props = dict(props or {})
        predicate = str(props.get("label") or rel_type or "")
        edges.append({
            "from_id": a_id,
            "to_id": b_id,
            "type": str(rel_type),
            "predicate": predicate,
            "direction": props.get("direction"),
        })
    return {"nodes": nodes, "edges": edges}


def _sorted_aliases(entity: dict[str, Any]) -> list[str]:
    raw = [entity.get("name", ""), *(entity.get("aliases") or [])]
    aliases = []
    for item in raw:
        n = _norm(item)
        if n and n not in aliases:
            aliases.append(n)
    return aliases


def match_entities(
    nodes: dict[str, dict[str, Any]],
    spec: dict[str, Any],
) -> dict[str, dict[str, Any] | None]:
    """Match expected fixture entities to graph nodes by name/alias (greedy)."""
    used: set[str] = set()
    matched: dict[str, dict[str, Any] | None] = {}
    for entity in spec["entities"]:
        aliases = _sorted_aliases(entity)
        best: tuple[int, str] | None = None
        for nid, node in nodes.items():
            if nid in used:
                continue
            name = _norm(node["name"])
            if not name:
                continue
            for alias in aliases:
                score = 0
                if name == alias:
                    score = 3
                elif len(alias) >= 4 and (alias in name or name in alias):
                    score = 2
                if score and (best is None or score > best[0]):
                    best = (score, nid)
        if best is not None:
            matched[entity["key"]] = nodes[best[1]]
            used.add(best[1])
        else:
            matched[entity["key"]] = None
    return matched


def _is_business_edge(edge: dict[str, Any]) -> bool:
    predicate = str(edge.get("predicate") or "").strip().casefold()
    return predicate not in _PROVENANCE_PREDICATES


def _components(nodes: dict[str, dict[str, Any]], edges: list[dict[str, Any]]) -> list[set[str]]:
    adjacency: dict[str, set[str]] = {nid: set() for nid in nodes}
    for edge in edges:
        if not _is_business_edge(edge):
            continue
        a, b = edge["from_id"], edge["to_id"]
        if a in adjacency and b in adjacency and a != b:
            adjacency[a].add(b)
            adjacency[b].add(a)
    seen: set[str] = set()
    comps: list[set[str]] = []
    for nid in adjacency:
        if nid in seen:
            continue
        comp: set[str] = set()
        queue = deque([nid])
        seen.add(nid)
        while queue:
            cur = queue.popleft()
            comp.add(cur)
            for nxt in adjacency[cur]:
                if nxt not in seen:
                    seen.add(nxt)
                    queue.append(nxt)
        comps.append(comp)
    return comps


def _spine_kinds(spec: dict[str, Any]) -> set[str]:
    raw_kinds = {
        str(entity["kind"])
        for entity in spec["entities"]
        if entity.get("spine")
    }
    kinds = {_bare_kind(k) for k in raw_kinds}
    # Every declared product-strategy:* kind is a Business Spine kind (README:
    # "no promoted core:goal/dev:epic/product-strategy:* nodes"), so a chatter
    # node promoted to a sibling kind (product-strategy:competitor) is still a
    # purity violation. Other namespaces keep the fixture's own kinds — their
    # non-spine siblings (dev:bug, dev:pullRequest, ...) are Daily Ops noise.
    namespaces = {"product-strategy"}
    try:
        from tortoise.domain_loader import _get_registry

        registry = _get_registry()
        for layer_kinds in (registry.list_all_kinds() or {}).values():
            for kind in layer_kinds or []:
                text = str(kind)
                if ":" in text and text.split(":", 1)[0] in namespaces:
                    kinds.add(text.split(":", 1)[1].casefold())
    except Exception:
        pass
    return kinds


def _is_spine_kind(kind: str, spine_kinds: set[str]) -> bool:
    return _bare_kind(kind) in spine_kinds


def _direction_flows(direction: Any) -> tuple[bool, bool]:
    """(source->target, target->source) via the product's direction normalizer."""
    try:
        from tortoise.live import direction_flows

        fwd, bwd = direction_flows(direction)
        return bool(fwd), bool(bwd)
    except Exception:
        token = str(direction or "").strip()
        if token == "<-":
            return False, True
        if token == "-":
            return False, False
        return True, True


def _direction_flows_forward(direction: Any) -> bool:
    """True when a stored edge's relation flows from its stored source to target."""
    return _direction_flows(direction)[0]


def _relation_declarations() -> tuple[list[dict[str, Any]], set[str]]:
    from tortoise.domain_loader import _get_registry
    from tortoise.pack_registry import declared_relation_predicates
    from tortoise.projection.edges import STRUCTURAL_WRITE_PREDICATES

    # One home for the declared vocabulary: the product's own predicate set
    # (CORE_OPERATOR_LABELS union every loaded pack relation) plus every
    # structural predicate a writer accepts. Rows come from the same registry.
    registry = _get_registry()
    rows = list(registry.list_relations()) if registry is not None else []
    declared = declared_relation_predicates() or frozenset()
    allowed = {
        str(p).casefold()
        for p in (set(declared) | set(STRUCTURAL_WRITE_PREDICATES))
    }
    return rows, allowed


def _kind_variants(registry: Any, kind: str) -> set[str]:
    text = str(kind or "")
    if ":" in text:
        return {text}
    variants = {text}
    try:
        for layer_kinds in (registry.list_all_kinds() or {}).values():
            for declared in layer_kinds or []:
                d = str(declared)
                if d.split(":")[-1].casefold() == text.casefold():
                    variants.add(d)
    except Exception:
        pass
    return variants


def _candidate_predicates(from_kind: str, to_kind: str, stated: str) -> set[str]:
    """Predicates that legitimately satisfy a stated bridge relation.

    The product's declared-hierarchy write path rewrites some stated predicates
    to the declared hierarchy predicate for the kind pair (e.g. ``contains`` /
    ``decomposesInto`` -> ``hasPart`` on the extractor path). A graph written by
    that path stores the rewritten predicate, so the bridge must accept it.
    """
    candidates = {stated.casefold()}
    try:
        from tortoise.domain_loader import _get_registry
        from tortoise.pack_hierarchy import HIERARCHY_STRUCTURAL, plan_hierarchy_edges

        registry = _get_registry()
        for fk in _kind_variants(registry, from_kind):
            for tk in _kind_variants(registry, to_kind):
                for edge in plan_hierarchy_edges(
                    [(fk, "a", tk, "b")], registry
                ):
                    if edge.write_path == HIERARCHY_STRUCTURAL and edge.predicate:
                        candidates.add(str(edge.predicate).casefold())
    except Exception:
        pass
    return candidates


def grade_positive(
    sdk: Any,
    spec: dict[str, Any] | None = None,
    *,
    mcp_observations: list[dict[str, Any]] | None = None,
    graph: dict[str, Any] | None = None,
) -> dict[str, Any]:
    spec = spec or load_spec()
    graph = graph or read_graph(sdk)
    nodes, edges = graph["nodes"], graph["edges"]
    matched = match_entities(nodes, spec)

    # 1 — Business Spine largest-connected-component coverage
    comps = _components(nodes, edges)
    largest = max(comps, key=len) if comps else set()
    spine_entities = [e for e in spec["entities"] if e.get("spine")]
    in_largest = 0
    missing_entities: list[str] = []
    for entity in spine_entities:
        node = matched.get(entity["key"])
        if node is None:
            missing_entities.append(entity["key"])
            continue
        if node["id"] in largest:
            in_largest += 1
    coverage = in_largest / max(1, len(spine_entities))

    # 2 — Altitude / noise purity
    spine_kinds = _spine_kinds(spec)
    expected_spine_ids = {
        node["id"]
        for entity in spine_entities
        if (node := matched.get(entity["key"])) is not None
    }
    extra_spine = [
        {"id": node["id"], "name": node["name"], "kind": node["kind"]}
        for node in nodes.values()
        if _is_spine_kind(node["kind"], spine_kinds)
        and node["id"] not in expected_spine_ids
    ]
    noise_purity = max(0.0, 1.0 - len(extra_spine) / max(1, len(spine_entities)))

    # Layer/kind conformance + prose-edge detection.
    kind_errors: list[dict[str, Any]] = []
    prose_edges: list[dict[str, Any]] = []
    for entity in spec["entities"]:
        node = matched.get(entity["key"])
        if node is None:
            kind_errors.append({"key": entity["key"], "reason": "missing"})
            continue
        if node["layer"] != entity["layer"]:
            kind_errors.append({
                "key": entity["key"], "reason": "wrong_layer",
                "expected": entity["layer"], "actual": node["layer"],
            })
        if not _kind_matches(node["kind"], entity["kind"]):
            kind_errors.append({
                "key": entity["key"], "reason": "wrong_kind",
                "expected": entity["kind"], "actual": node["kind"],
            })
        for key, value in node["props"].items():
            if (
                str(key).casefold() in _PROSE_KEYS
                and value
                and ((isinstance(value, str) and value.strip()) or (isinstance(value, (list, tuple)) and value))
            ):
                prose_edges.append({"key": entity["key"], "property": key})
    # One bad entity costs one unit even when it fails both layer and kind.
    bad_entity_keys = {error["key"] for error in kind_errors}
    kind_compliance = max(0.0, 1.0 - len(bad_entity_keys) / max(1, len(spec["entities"])))

    # 3 — Declared pack-relation compliance across the 5 bridges
    relation_rows, allowed_predicates = _relation_declarations()
    decl_by_pred: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in relation_rows:
        pred = row.get("predicate")
        if isinstance(pred, str) and pred:
            decl_by_pred[pred.casefold()].append(row)

    bridge_results: list[dict[str, Any]] = []
    bridge_passed = 0
    bridge_total = 0
    for bridge in spec["bridges"]:
        for req in bridge["edges"]:
            bridge_total += 1
            from_node = matched.get(req["from"])
            to_node = matched.get(req["to"])
            entry = {
                "bridge": bridge["name"],
                "from": req["from"],
                "predicate": req["predicate"],
                "to": req["to"],
                "passed": False,
                "reason": "",
            }
            if from_node is None or to_node is None:
                entry["reason"] = "endpoint_missing"
                bridge_results.append(entry)
                continue
            candidates = _candidate_predicates(
                from_node["kind"], to_node["kind"], req["predicate"]
            )
            found = next(
                (
                    edge for edge in edges
                    if edge["from_id"] == from_node["id"]
                    and edge["to_id"] == to_node["id"]
                    and str(edge["predicate"]).casefold() in candidates
                ),
                None,
            )
            if found is None:
                entry["reason"] = "edge_missing_or_reversed"
                bridge_results.append(entry)
                continue
            if not _direction_flows_forward(found.get("direction")):
                entry["reason"] = "edge_reversed"
                bridge_results.append(entry)
                continue
            if req["predicate"].casefold() not in allowed_predicates:
                entry["reason"] = "predicate_undeclared"
                bridge_results.append(entry)
                continue
            declared_ok = any(
                _decl_kind_matches(from_node["kind"], from_node["layer"], row.get("fromKind") or row.get("from"))
                and _decl_kind_matches(to_node["kind"], to_node["layer"], row.get("toKind") or row.get("to"))
                for row in decl_by_pred.get(req["predicate"].casefold(), [])
            )
            if not declared_ok:
                entry["reason"] = "kind_pair_undeclared"
                bridge_results.append(entry)
                continue
            entry["passed"] = True
            bridge_passed += 1
            bridge_results.append(entry)

    undeclared_edges = [
        {"predicate": edge["predicate"], "type": edge["type"]}
        for edge in edges
        if edge["predicate"] and edge["predicate"].casefold() not in allowed_predicates
    ]
    base_relations = bridge_passed / max(1, bridge_total)
    penalty = min(
        0.5,
        0.1 * len(undeclared_edges) + 0.25 * len(prose_edges),
    )
    declared_relations = max(0.0, base_relations - penalty)

    # 4 — Query walkability
    query = spec["query"]
    start = matched.get(query["from"])
    reachable: set[str] = set()
    if start is not None:
        forward: dict[str, set[str]] = defaultdict(set)
        for edge in edges:
            # Only declared/structural business relations can satisfy the walk:
            # an undeclared or provenance/mention edge must not stand in for the
            # semantic chain.
            if not _is_business_edge(edge):
                continue
            if str(edge.get("predicate") or "").casefold() not in allowed_predicates:
                continue
            src_flows, tgt_flows = _direction_flows(edge.get("direction"))
            if src_flows:
                forward[edge["from_id"]].add(edge["to_id"])
            if tgt_flows:
                forward[edge["to_id"]].add(edge["from_id"])
        queue = deque([start["id"]])
        reachable.add(start["id"])
        while queue:
            cur = queue.popleft()
            for nxt in forward.get(cur, ()):
                if nxt not in reachable:
                    reachable.add(nxt)
                    queue.append(nxt)
    expected_targets = [*query.get("expect_goals", []), *query.get("expect_pains", [])]
    found_targets = [
        key for key in expected_targets
        if (node := matched.get(key)) is not None and node["id"] in reachable
    ]
    walkability = (
        len(found_targets) / len(expected_targets) if expected_targets else 1.0
    )
    walk_answer = {
        "found": found_targets,
        "missing": [k for k in expected_targets if k not in found_targets],
        "goals": [matched[k]["name"] for k in query.get("expect_goals", []) if matched.get(k) and matched[k]["id"] in reachable],
        "pain_points": [matched[k]["name"] for k in query.get("expect_pains", []) if matched.get(k) and matched[k]["id"] in reachable],
    }

    # 5 — MCP workspace_url deep-links
    ws_observations = list(mcp_observations or [])
    ws_valid = 0
    ws_details: list[dict[str, Any]] = []
    for obs in ws_observations:
        url = obs.get("workspace_url")
        route = obs.get("expected_route")
        entity_id = obs.get("expected_entity_id")
        ok, reason = _validate_workspace_url(url, route, entity_id)
        if ok:
            ws_valid += 1
        ws_details.append({
            "tool": obs.get("tool"),
            "entity": obs.get("expected_entity"),
            "route": route,
            "workspace_url": url,
            "valid": ok,
            "reason": reason,
        })
    # A caller that did not ask for MCP observations (None) did not measure this
    # component: exclude its weight rather than scoring it 0.0. A caller that DID
    # measure and observed nothing, while the spec expects calls, scores 0.0.
    workspace_url_measured = mcp_observations is not None and (
        bool(ws_observations) or bool(spec.get("mcp_calls"))
    )
    expected_calls = len(spec.get("mcp_calls") or [])
    workspace_url_score = (
        ws_valid / max(len(ws_observations), expected_calls)
        if (ws_observations or expected_calls)
        else 0.0
    )

    # 6 — Shipped sense_making read projections
    projection = _grade_projections(sdk, spec, matched)

    scores = {
        "coverage": round(coverage, 4),
        "noise_purity": round(noise_purity, 4),
        "kind_compliance": round(kind_compliance, 4),
        "declared_relations": round(declared_relations, 4),
        "query_walkability": round(walkability, 4),
        "workspace_url": round(workspace_url_score, 4),
        "projections": round(projection["score"], 4),
    }
    weights = {
        k: w for k, w in _WEIGHTS.items()
        if k != "workspace_url" or workspace_url_measured
    }
    weight_total = sum(weights.values()) or 1.0
    overall = round(
        sum(scores[k] * weights[k] for k in weights) / weight_total, 4
    )
    # The pass gate must be able to fail on EACH named behavioural criterion,
    # not only on coverage/kind: noise purity and declared relations are the
    # behaviours the eval exists to grade, so they carry explicit floors here
    # (a weighted average alone lets a 0.13-weight component never fail the run).
    passed = (
        overall >= 0.80
        and coverage >= 0.80
        and noise_purity >= 0.90
        and not extra_spine
        and declared_relations >= 0.90
        and not undeclared_edges
        and bridge_passed == bridge_total
        and walkability >= 0.80
        and (not workspace_url_measured or workspace_url_score >= 0.80)
        and projection["score"] >= 0.80
        and projection.get("goal_cascade", {}).get("score", 0.0) >= 0.80
        and projection.get("goal_cascade", {}).get("delivery_chain_score", 0.0) >= 1.0
        and projection.get("decisions", {}).get("score", 0.0) >= 0.80
        and projection.get("business_model_blueprint", {}).get("score", 0.0) >= 0.80
        and projection.get("business_spine", {}).get("score", 0.0) >= 1.0
        and not kind_errors
    )
    return {
        "mode": "positive",
        "overall": overall,
        "passed": passed,
        "scores": scores,
        "details": {
            "matched_entities": {k: (v["name"] if v else None) for k, v in matched.items()},
            "missing_entities": missing_entities,
            "extra_spine_nodes": extra_spine,
            "kind_errors": kind_errors,
            "prose_edges": prose_edges,
            "undeclared_edges": undeclared_edges,
            "bridges": bridge_results,
            "query": {"question": query["question"], "answer": walk_answer},
            "workspace_urls": ws_details,
            "projections": projection,
        },
    }


def _validate_workspace_url(
    url: Any,
    route: str | None,
    entity_id: str | None,
) -> tuple[bool, str]:
    if not isinstance(url, str) or not url.strip():
        return False, "missing"
    parts = urlsplit(url.strip())
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return False, "not_http_url"
    expected = urlsplit(_DASHBOARD_ORIGIN)
    if (parts.scheme.lower(), parts.netloc.lower()) != (
        expected.scheme.lower(), expected.netloc.lower()
    ):
        return False, f"wrong_origin:{parts.scheme}://{parts.netloc}"
    fragment = parts.fragment or ""
    path = fragment.split("?", 1)[0]
    segments = [seg for seg in path.split("/") if seg]
    if len(segments) != 3 or segments[0] != "map":
        return False, "bad_fragment_shape"
    url_route, encoded_id = segments[1], segments[2]
    if route and url_route != route:
        return False, f"route_mismatch:{url_route}"
    if url_route not in (
        "goals",
        "decisions",
        "spine",
        "work",
        "data-model",
        "entity",
        "goal",
        "decision",
        "model",
        "business-spine",
    ):
        return False, f"unknown_route:{url_route}"
    if entity_id and unquote(encoded_id) != entity_id:
        return False, "entity_id_mismatch"
    return True, "ok"


def _grade_projections(
    sdk: Any,
    spec: dict[str, Any],
    matched: dict[str, dict[str, Any] | None],
) -> dict[str, Any]:
    from tortoise import sense_making

    proj_spec = spec.get("projections", {})
    out: dict[str, Any] = {}

    # goal_cascade_projection
    goal_key = proj_spec.get("goal_key")
    goal_node = matched.get(goal_key) if goal_key else None
    if goal_node is None:
        out["goal_cascade"] = {"score": 0.0, "reason": "goal_missing"}
    else:
        try:
            cascade = sense_making.goal_cascade_projection(sdk, goal_node["id"], depth=2)
            root_ok = (cascade.get("root") or {}).get("id") == goal_node["id"]
            child_ids = {n.get("id") for n in cascade.get("nodes") or []}
            expected_children = proj_spec.get("cascade_children") or []
            found_children = [
                key for key in expected_children
                if (node := matched.get(key)) is not None and node["id"] in child_ids
            ]
            child_score = (
                len(found_children) / len(expected_children)
                if expected_children else (1.0 if child_ids else 0.0)
            )
            # Wave 3D: multi-hop delivery-chain cascade — the chain must be walked
            # through the declared `realises`/`serves` relations, not stop at 1 hop.
            deep_expected = proj_spec.get("delivery_chain") or []
            deep_found: list[str] = []
            if deep_expected:
                deep_cascade = sense_making.goal_cascade_projection(
                    sdk, goal_node["id"], depth=3
                )
                deep_ids = {n.get("id") for n in deep_cascade.get("nodes") or []}
                deep_found = [
                    key for key in deep_expected
                    if (node := matched.get(key)) is not None and node["id"] in deep_ids
                ]
            deep_score = (
                len(deep_found) / len(deep_expected) if deep_expected else 1.0
            )
            score = (
                0.4 * (1.0 if root_ok else 0.0)
                + 0.3 * child_score
                + 0.3 * deep_score
            )
            out["goal_cascade"] = {
                "score": round(score, 4),
                "root_ok": root_ok,
                "nodes": len(cascade.get("nodes") or []),
                "found_children": found_children,
                "expected_children": expected_children,
                "delivery_chain_score": round(deep_score, 4),
                "delivery_chain_found": deep_found,
                "delivery_chain_expected": deep_expected,
            }
        except Exception as exc:
            out["goal_cascade"] = {"score": 0.0, "reason": f"{type(exc).__name__}: {exc}"}

    # list_sense_making_decisions
    expected_decisions = proj_spec.get("decisions") or []
    try:
        listed = sense_making.list_sense_making_decisions(sdk).get("decisions") or []
        titles = [str(d.get("title") or "") for d in listed]

        def _title_matches(expected: str, title: str) -> bool:
            a, t = _norm(expected), _norm(title)
            if not a or not t:
                return False
            if a == t:
                return True
            a_tokens, t_tokens = set(a.split()), set(t.split())
            return len(a_tokens) >= 2 and a_tokens <= t_tokens

        found = []
        for expected in expected_decisions:
            if any(_title_matches(expected, t) for t in titles):
                found.append(expected)
        dec_score = len(found) / len(expected_decisions) if expected_decisions else 1.0
        out["decisions"] = {
            "score": round(dec_score, 4),
            "count": len(listed),
            "found": found,
            "expected": expected_decisions,
        }
    except Exception as exc:
        out["decisions"] = {"score": 0.0, "reason": f"{type(exc).__name__}: {exc}"}

    # business_model_blueprint (the shipped business-model read projection)
    try:
        bp = sense_making.business_model_blueprint(sdk)
        actual_edges = {
            (
                _bare_kind(edge.get("from_kind")),
                str(edge.get("predicate") or "").casefold(),
                _bare_kind(edge.get("to_kind")),
            )
            for edge in bp.get("edges") or []
        }
        entities_by_key = {e["key"]: e for e in spec["entities"]}
        expected_bp = []
        for bridge in spec["bridges"]:
            for req in bridge["edges"]:
                f = entities_by_key.get(req["from"])
                t = entities_by_key.get(req["to"])
                if not f or not t or f["layer"] not in ("Object", "Subject") or t["layer"] not in ("Object", "Subject"):
                    continue
                candidates = _candidate_predicates(f["kind"], t["kind"], req["predicate"])
                expected_bp.append({
                    (_bare_kind(f["kind"]), cand, _bare_kind(t["kind"]))
                    for cand in candidates
                })
        found_bp = [edges_set for edges_set in expected_bp if edges_set & actual_edges]
        bp_score = (
            len(found_bp) / len(expected_bp)
            if expected_bp
            else (1.0 if bp.get("total_entities", 0) > 0 else 0.0)
        )
        out["business_model_blueprint"] = {
            "score": round(bp_score, 4),
            "total_entities": bp.get("total_entities", 0),
            "found_edges": len(found_bp),
            "expected_edges": len(expected_bp),
        }
    except Exception as exc:
        out["business_model_blueprint"] = {"score": 0.0, "reason": f"{type(exc).__name__}: {exc}"}

    # Business Spine strict bucket purity (Wave 3D) — a misbucketed goal / rule /
    # budget / software must redden the eval, never slip past CI.
    spine_rules = proj_spec.get("spine_buckets") or {}
    try:
        spine = sense_making.business_spine_projection(sdk, limit=500)
        col_by_id: dict[str, str] = {}
        strip_by_id: dict[str, str] = {}
        for col in spine.get("columns") or []:
            for item in col.get("items") or []:
                col_by_id[item["id"]] = col["id"]
        for st in spine.get("strips") or []:
            for item in st.get("items") or []:
                strip_by_id[item["id"]] = st["id"]

        bucket_errors: list[dict[str, Any]] = []
        checked = 0
        # Kind-level invariant: these kinds must NEVER land in `products_features`.
        forbidden_in_products = {"goal", "strategy", "rule", "budget", "software"}
        for key, node in matched.items():
            if node is None:
                continue
            bare = _bare_kind(node["kind"])
            if bare in forbidden_in_products and col_by_id.get(node["id"]) == "products_features":
                bucket_errors.append({
                    "key": key,
                    "kind": node["kind"],
                    "reason": "forbidden_in_products_features",
                    "column": "products_features",
                })
        for key, rule in spine_rules.items():
            node = matched.get(key)
            if node is None:
                bucket_errors.append({"key": key, "reason": "missing"})
                continue
            checked += 1
            col_id = col_by_id.get(node["id"])
            strip_id = strip_by_id.get(node["id"])
            not_column = rule.get("not_column")
            if not_column and col_id == not_column:
                bucket_errors.append({
                    "key": key, "reason": "forbidden_column",
                    "column": col_id, "forbidden": not_column,
                })
            if "column" in rule and col_id != rule["column"]:
                bucket_errors.append({
                    "key": key, "reason": "wrong_column",
                    "expected": rule["column"], "actual": col_id,
                })
            if "strip" in rule and strip_id != rule["strip"]:
                bucket_errors.append({
                    "key": key, "reason": "wrong_strip",
                    "expected": rule["strip"], "actual": strip_id,
                })
        spine_score = (
            1.0 if not bucket_errors
            else max(0.0, 1.0 - len(bucket_errors) / max(1, checked))
        )
        out["business_spine"] = {
            "score": round(spine_score, 4),
            "checked": checked,
            "errors": bucket_errors,
            "columns": {
                col["id"]: len(col.get("items") or [])
                for col in spine.get("columns") or []
            },
            "strips": {
                st["id"]: len(st.get("items") or [])
                for st in spine.get("strips") or []
            },
        }
    except Exception as exc:
        out["business_spine"] = {"score": 0.0, "reason": f"{type(exc).__name__}: {exc}"}

    parts = [
        out["goal_cascade"]["score"],
        out["decisions"]["score"],
        out["business_model_blueprint"]["score"],
        out["business_spine"]["score"],
    ]
    return {"score": round(sum(parts) / len(parts), 4), **out}


def grade_negative(
    sdk: Any,
    spec: dict[str, Any] | None = None,
    *,
    graph: dict[str, Any] | None = None,
) -> dict[str, Any]:
    spec = spec or load_spec()
    graph = graph or read_graph(sdk)
    spine_kinds = _spine_kinds(spec)
    violations = [
        {"id": node["id"], "name": node["name"], "kind": node["kind"], "layer": node["layer"]}
        for node in graph["nodes"].values()
        if _is_spine_kind(node["kind"], spine_kinds)
    ]
    abstention = 1.0 if not violations else 0.0
    return {
        "mode": "negative_control",
        "abstention": abstention,
        "overall": abstention,
        "passed": abstention == 1.0,
        "spine_entity_count": len(violations),
        "violations": violations,
        "node_count": len(graph["nodes"]),
    }


def grade(
    sdk: Any,
    spec: dict[str, Any] | None = None,
    *,
    mode: str = "positive",
    mcp_observations: list[dict[str, Any]] | None = None,
    graph: dict[str, Any] | None = None,
) -> dict[str, Any]:
    spec = spec or load_spec()
    if mode == "negative":
        return grade_negative(sdk, spec, graph=graph)
    if mode == "positive":
        return grade_positive(sdk, spec, mcp_observations=mcp_observations, graph=graph)
    raise ValueError(f"unknown grade mode: {mode!r}")


__all__ = [
    "SPEC_PATH",
    "grade",
    "grade_negative",
    "grade_positive",
    "load_spec",
    "match_entities",
    "read_graph",
]
