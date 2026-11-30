#!/usr/bin/env python
"""``#14910`` stages 1+2 — the acceptance cases, measured.

Every number this prints is read BACK FROM THE GRAPH (or from the pure stage-1
planner where the case is a clustering question), never restated by hand — the
same discipline ``docs/evidence/14691-noise-validation`` uses.

Run it twice to see the pre-fix/post-fix delta::

    # post-fix (this branch)
    uv run python docs/evidence/14910-batch-normalisation/run_cases.py

    # pre-fix (branch point), from a worktree of the parent commit holding a copy
    # of this file:
    PYTHONPATH=/tmp/pre14910 uv run python run_cases.py

Nothing here writes to a shared graph: each case gets its OWN temp embedded
store, so no case can see another's nodes (and ``live-v5`` is never opened).
"""
from __future__ import annotations

import json
import tempfile

CASES: list[str] = []


def _fresh_sdk():
    from tortoise.sdk import TortoiseSDK
    d = tempfile.mkdtemp()
    return TortoiseSDK(db_path=f"{d}/case.db")


def _stub(points, noops=None):
    from tortoise.ids import content_hash

    def _fake(model, conversation, **kw):
        pts = [{"id": f"pt_{content_hash(c)[:62]}", "content": c,
                "pointKind": "statement", "about_entities": [],
                "search_keys": [], "quote": c[:200]} for c in points]
        return {"payload": {"points": pts, "entities": [], "events": [],
                            "operators": [], "supersessions": []},
                "noops": list(noops or []), "errors": [], "warnings": [],
                "minted_kinds": [], "chain_notes": [], "link_before_create": [],
                "supersessions": [], "story_arc": "", "search": {}, "stats": {}}

    return _fake


def _one_shot_model(embed):
    class _Model:
        route = "mock"

        def complete(self, *, system, user, max_tokens=None):
            if "STORY SUMMARIZER" in system:
                return "Acme Corp operates Product Y, which has a login feature."
            if "ENTITY RESOLUTION" in system:
                tail = user.split("NEW ENTITY NAMES:", 1)[-1]
                names = [ln.strip()[2:].strip() for ln in tail.splitlines()
                         if ln.strip().startswith("- ")]
                return json.dumps({"resolutions": [],
                                   "new": [n for n in names
                                           if n and n != "(none)"]})
            return json.dumps(embed)

    return _Model


def _capture(embed, monkeypatch_holder):
    import tortoise.sdk as sdk_mod
    sdk_mod._V2SessionMock = _one_shot_model(embed)
    sdk = _fresh_sdk()
    res = sdk._capture_session(
        [{"role": "user", "content": "Acme Corp operates Product Y. "
                                     "Product Y has a login feature."}])
    return sdk, res


def case_both_new() -> dict:
    """⛔ Acceptance: "feature X belongs to product Y", neither existing ⇒ two
    canonical entities and ONE edge."""
    embed = {
        "entities": [{"name": "login", "kind": "product-strategy:feature"},
                     {"name": "Product Y", "kind": "core:Product"}],
        "events": [],
        "points": [{"content": "Product Y has a login feature.",
                    "pointKind": "statement",
                    "about_entities": ["Product Y", "login"],
                    "quote": "Product Y has a login feature."}],
        "operators": [], "chain_notes": [], "link_before_create": [],
        "relations": [{"src": "Product Y", "dst": "login",
                       "predicate": "hasPart"}],
    }
    sdk, res = _capture(embed, None)
    proj = sdk._get_proj()
    objects = sorted(r[0] for r in proj.g.query(
        "MATCH (n:Object) RETURN n.name").result_set)
    edges = proj.g.query(
        "MATCH (a:Object)-[r:hasPart]->(b:Object) RETURN a.name, type(r), b.name"
    ).result_set
    return {"object_names": objects, "object_count": len(objects),
            "hasPart_edges": [list(e) for e in edges],
            "errors": res.get("errors")}


def case_alias() -> dict:
    """⛔ Acceptance: ``Acme`` / ``Acme Corp`` in ONE document do not become two
    nodes."""
    embed = {
        "entities": [{"name": "Acme", "kind": "core:organization"},
                     {"name": "Acme Corp", "kind": "core:organization"}],
        "events": [],
        "points": [{"content": "Acme Corp runs the chilled-goods operation.",
                    "pointKind": "statement",
                    "about_entities": ["Acme", "Acme Corp"],
                    "quote": "Acme Corp runs the chilled-goods operation."}],
        "operators": [], "chain_notes": [], "link_before_create": [],
        "relations": [],
    }
    sdk, res = _capture(embed, None)
    proj = sdk._get_proj()
    names = sorted(r[0] for r in proj.g.query(
        "MATCH (n) WHERE n.name STARTS WITH 'Acme' RETURN DISTINCT n.name"
    ).result_set)
    return {"acme_named_nodes": names, "count": len(names),
            "errors": res.get("errors")}


def case_login_guard() -> dict:
    """⛔ Acceptance: two products that each have a ``login`` feature stay TWO
    entities — parent-scoped clustering, not global similarity.

    Read off the stage-1 planner, because the guard is a CLUSTERING decision
    (the graph can only hold what the batch named, and the point is that the
    batch must not be normalised into one).
    """
    from tortoise.batch_normalise import cluster_mentions, plan_batch
    same_parent = [
        {"mention_id": "a", "name": "login", "kind": "product-strategy:feature",
         "scope": frozenset({"product a"})},
        {"mention_id": "b", "name": "Login", "kind": "product-strategy:feature",
         "scope": frozenset({"product a"})},
    ]
    two_parents = [
        {"mention_id": "a", "name": "login", "kind": "product-strategy:feature",
         "scope": frozenset({"product a"})},
        {"mention_id": "b", "name": "Login", "kind": "product-strategy:feature",
         "scope": frozenset({"product b"})},
    ]
    store = {"entities": [{"id": "obj_login_a", "name": "login",
                           "kind": "product-strategy:feature",
                           "scope": ["Product A"]}]}
    plan = plan_batch(
        {"entities": [{"name": "login", "kind": "product-strategy:feature"},
                      {"name": "Product B", "kind": "core:Product"}],
         "relations": [{"src": "Product B", "dst": "login",
                        "predicate": "hasPart"}], "points": [], "events": []},
        store)
    login_plan = next(c["plan"] for c in plan["clusters"]
                      if c["canonical"].casefold() == "login")
    return {"clusters_same_parent": len(cluster_mentions(same_parent)),
            "clusters_two_parents": len(cluster_mentions(two_parents)),
            "store_binding_decision": login_plan["decision"],
            "store_scope_refusals": plan["stats"]["store_scope_refusals"]}


def case_identity_outcomes() -> dict:
    """⛔ Acceptance: same-source restatement ⇒ NOOP; new source ⇒ attached with
    the NODE COUNT UNCHANGED."""
    import tortoise.extractor_v2 as ev2
    content = "the cash buffer is 31,000 pounds and is committed to March"
    ev2.extract_session_v2 = _stub([content])
    sdk = _fresh_sdk()
    first = sdk._capture_session([{"role": "user", "content": "hello"}])
    pid = first["points"][0]["id"]
    proj = sdk._get_proj()

    def points() -> int:
        return proj.g.query(
            "MATCH (p:Point) WHERE NOT p.id CONTAINS '_t' AND p.id <> 'session_' "
            "AND p.is_operator <> true RETURN count(p)").result_set[0][0]

    def sources() -> list[str]:
        return sorted(str(r[0]) for r in proj.g.query(
            "MATCH (p:Point {id:$id})-[:extractedFrom]->(s:Source) RETURN s.url",
            params={"id": pid}).result_set)

    before = {"points": points(), "sources": sources(),
              "sources_attached": first.get("sources_attached")}
    ev2.extract_session_v2 = _stub([], noops=[
        {"point_id": pid, "reason": "identical", "overlap": 1.0,
         "evidence": "exact"}])
    second = sdk._capture_session([{"role": "user", "content": "hello again"}])
    after = {"points": points(), "sources": sources(),
             "sources_attached": second.get("sources_attached"),
             "outcome": (second.get("points") or [{}])[0].get(
                 "identity_outcome", {}).get("outcome")}

    # Same source + same fact: nothing at all may be written.
    proj.g.query(
        "MERGE (s:Source {url:$url}) WITH s MATCH (p:Point {id:$pid}) "
        "MERGE (p)-[:extractedFrom]->(s)",
        params={"url": "session:same-doc", "pid": pid})
    mid = {"points": points(), "sources": sources()}
    ev2.extract_session_v2 = _stub([], noops=[
        {"point_id": pid, "reason": "identical", "overlap": 1.0,
         "evidence": "exact"}])
    third = sdk._capture_session([{"role": "user", "content": "hello"}],
                                 session_id="same-doc")
    after_same = {"points": points(), "sources": sources(),
                  "sources_attached": third.get("sources_attached"),
                  "outcome": (third.get("points") or [{}])[0].get(
                      "identity_outcome", {}).get("outcome")}
    return {"before": before, "after_new_source": after,
            "after_same_source": after_same, "pid": pid, "mid_sources": mid}


def main() -> None:
    import os
    os.environ.setdefault("TORTOISE_SESSION_LLM_MOCK", "1")
    os.environ.setdefault("TORTOISE_TEST_CARVE_OUT", "1")
    out = {}
    for name, fn in (("both_new", case_both_new), ("alias", case_alias),
                     ("login_guard", case_login_guard),
                     ("identity_outcomes", case_identity_outcomes)):
        try:
            out[name] = fn()
        except Exception as exc:  # noqa: BLE001 — a missing stage is a RESULT here
            out[name] = {"error": f"{type(exc).__name__}: {exc}"}
        print(f"── {name} ──")
        print(json.dumps(out[name], indent=2, default=str))


if __name__ == "__main__":
    main()
