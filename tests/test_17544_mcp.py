"""Confidence reads and subgraph authoring through the HTTP MCP transport."""
from __future__ import annotations

import json
import re
import time
from itertools import combinations

import pytest

from tests.test_13036_capstone_v2 import seeded as _seeded
from tests.test_17544_batch import sdk as _batch_sdk

seeded = _seeded
batch_sdk = _batch_sdk


def test_fresh_read_only_key(seeded, monkeypatch):
    door, ids, sdk = seeded
    door.use_read_only_key(ids["org"])
    target = ids["claim"]
    graph = sdk._get_proj().g
    graph.query("MATCH (p:Point {id:$id}) SET p.ep_dirty=true",
                params={"id": ids["calibrated"]})
    _, results = door.call("tortoise_search", {"query": "A calibrated seeded claim for the confidence arm."})
    row = next(r for r in results["results"] if r["id"] == ids["calibrated"])
    assert row["confidence_freshness"] == "pending", row
    graph.query("MATCH (p:Point {id:$id}) SET p.ep_dirty=null, p.stale_unresolved=true",
                params={"id": ids["calibrated"]})
    _, results = door.call("tortoise_search", {"query": "A calibrated seeded claim for the confidence arm."})
    row = next(r for r in results["results"] if r["id"] == ids["calibrated"])
    assert row["confidence_freshness"] == "pending", row
    writes = []
    query = type(graph).query

    def observe(self, cypher, *args, **kwargs):
        if re.search(r"\b(SET|MERGE|CREATE|DELETE|REMOVE)\b", cypher, re.I):
            writes.append(cypher)
        return query(self, cypher, *args, **kwargs)

    monkeypatch.setattr(type(graph), "query", observe)
    started = time.monotonic()
    _, got = door.call("tortoise_get", {"id_or_url": target, "fresh": True})
    elapsed = time.monotonic() - started
    assert got.get("confidence_freshness") == "fresh", got
    assert got["confidence_percent"] == round(100 * got["fresh"]["overlay"]["confidence"])
    assert not writes, writes
    print(f"Read-only scenario took {elapsed * 1000:.1f} ms")


def _commit(door, bundle, **kwargs):
    return door.call("tortoise_write_tool", {
        "name": "commit_subgraph", "arguments": {"bundle": bundle, **kwargs},
    })[1]


def test_commit_validation_and_quota(seeded, monkeypatch):
    from tortoise import mcp_server
    from tortoise.quota import QuotaExceededError

    door, _, sdk = seeded
    points = [{"kind": "statement", "content": "This must not land."}]
    assert _commit(door, {"points": points * 101})["code"] == "invalid_arguments"
    bad = _commit(door, {"points": points, "connections": [
        {"relation": "hasMember", "from": "bad", "to": "member"}]})
    assert bad.get("violations"), bad

    def deny(*args, **kwargs):
        raise QuotaExceededError("limit reached", resource="points", used=1, limit=1)

    monkeypatch.setattr(mcp_server, "_enforce_quota", deny)
    refused = _commit(door, {"points": points})
    assert refused["code"] == mcp_server.ERR_QUOTA, refused
    assert not sdk._get_proj().g.ro_query(
        "MATCH (p:Point {content:$text}) RETURN p.id",
        params={"text": points[0]["content"]}).result_set


def test_commit_and_rank(seeded, monkeypatch, tmp_path):
    monkeypatch.setenv("TORTOISE_EVENT_LOG_BASE_DIR", str(tmp_path / "events"))
    door, ids, sdk = seeded
    options = ["rail", "bus", "bike"]
    links = [{"from": name, "to": "trip", "relation": "consideredIn"}
             for name in options]
    links.extend({"from": f"p{i}", "to": name, "operator": "IMPL", "label": "supports", "direction": "->", "reify": True}
                 for i in range(3) for name in (options[i], options[(i + 1) % 3]))
    links[-1]["mitigation"] = {
        "reason": "The route estimate excludes delays.",
        "charge": "decrease", "magnitude": "moderate", "credibility": "high",
        "annotation": dict(bias=0.7, precision=0.8, consistency=0.9, directness=0.6),
    }
    bundle = {
        "entities": [{"ref": "trip", "type": "event", "eventKind": "decision",
                      "name": "Choose a route", "key": "route-17544"}] + [
            {"ref": name, "type": "object", "name": name,
             "objectKind": "core:plan", "status": "draft"} for name in options],
        "points": [{"ref": f"p{i}", "kind": "statement",
                    "content": f"The {name} route is open.", "credibility": "high"}
                   for i, name in enumerate(options)],
        "connections": links,
        "choice_sets": [{"source": "trip", "word": "mutuallyExclusive", "members": options}],
    }
    from tortoise import hosted_api
    from tortoise import sdk as sdk_module

    queued = []
    monkeypatch.setattr(sdk_module, "_WRITE_REFRESH_HOSTED_FALLBACK",
                        hosted_api._hosted_write_refresh_fallback)
    monkeypatch.setattr(hosted_api, "_schedule_dream_enqueue",
                        lambda org, roots, **kw: queued.append((org, roots)) or True)
    result = _commit(door, bundle, promotion_policy="auto")
    assert "refs" in result, result
    assert len(queued) == 1 and queued[0][0] == ids["org"] and queued[0][1], queued
    refs = result["refs"]
    _, ranked = door.call("tortoise_read_tool", {
        "name": "rank_options", "arguments": {"decision": refs["trip"]}})
    assert {row["option_id"] for row in ranked["options"]} == {refs[o] for o in options}
    assert all(row["confidence"] is not None for row in ranked["options"])
    _, got = door.call("tortoise_get", {"id_or_url": refs["bus"], "fresh": True})
    assert got["confidence_freshness"] == "fresh", got
    assert _commit(door, bundle, promotion_policy="auto")["refs"] == refs
    assert sdk._get_proj().g.ro_query(
        "MATCH (op:Point)-[:mitigated_by]->(m:Point) RETURN count(m)").result_set == [[1]]


def test_fresh_read_refuses_hidden_draft_boundary(seeded, monkeypatch):
    from tortoise import mcp_server, mcp_v2
    from tortoise.ep_visibility import ep_visibility_scope

    _, _, sdk = seeded
    monkeypatch.setattr(mcp_server, "_get_org_sdk", lambda: sdk)
    visible = sdk._create_point("statement", "Visible result", status="live")["id"]
    sdk._set_point_baseline(visible, 8, 2)
    token = mcp_server._transport_mode.set("stdio")
    try:
        with ep_visibility_scope({visible}):
            assert mcp_v2.tortoise_get(visible, fresh=True)["confidence_percent"] == 80
        hidden = sdk._create_point("statement", "Hidden draft", status="draft")["id"]
        sdk._set_point_baseline(hidden, 9, 1)
        sdk._create_operator("IMPL", hidden, [visible], direction="->", promote_source=False)
        with ep_visibility_scope({visible}):
            result = mcp_v2.tortoise_get(visible, fresh=True)
            assert result["confidence_freshness"] == "pending", result
            assert result["fresh"]["overlay"] == {"available": False}
    finally:
        mcp_server._transport_mode.reset(token)


@pytest.mark.parametrize("transport", ["sdk", "http"])
@pytest.mark.parametrize("case", ["Subject", "Point", "gated", "auto"])
def test_choice_only_commit_identity_and_policy(request, monkeypatch, tmp_path, transport, case):
    from tortoise.exceptions import BundleValidationError

    monkeypatch.setenv("TORTOISE_EVENT_LOG_BASE_DIR", str(tmp_path / "events"))
    if transport == "http":
        door, _, client = request.getfixturevalue("seeded")
    else:
        client = request.getfixturevalue("batch_sdk")
    graph = client._get_proj().g
    bundle = {
        "entities": [{"ref": "d", "type": "event", "name": "Pick", "eventKind": "decision",
                      "key": "choice-policy-decision"},
                     {"ref": "g", "type": "object", "name": "Gamma"},
                     {"ref": "m", "type": "object", "name": "Maple"}],
        "choice_sets": [{"source": "d", "word": "mutuallyExclusive", "members": ["g", "m"]}],
    }

    def commit(**kwargs):
        if transport == "http":
            return _commit(door, bundle, **kwargs)
        return client.write_knowledge_batch(bundle, **kwargs)

    if case in ("Subject", "Point"):
        for label in ("Object", case):
            graph.query(f"CREATE (:{label} {{id:'Gamma', name:'Gamma', status:'live'}})")
        counts = "MATCH (n) OPTIONAL MATCH (n)-[r]->() RETURN count(DISTINCT n), count(r)"
        before = graph.ro_query(counts).result_set
        if transport == "http":
            result = commit()
            assert "ambiguous" in str(result.get("violations")), result
        else:
            with pytest.raises(BundleValidationError, match="ambiguous"):
                commit()
        assert graph.ro_query(counts).result_set == before
        return

    result = commit(**({"promotion_policy": "auto"} if case == "auto" else {}))
    assert "refs" in result or "ids" in result, result
    query = ("MATCH (o:Point {op_type:'NAND', label:'mutuallyExclusive'}) "
             "RETURN o.status, count(o)")
    expected = [["live" if case == "auto" else "draft", 3]]
    assert graph.ro_query(query).result_set == expected
    # A later auto delivery must not promote an already priced draft.
    retry = commit(promotion_policy="auto")
    assert "refs" in retry or "ids" in retry, retry
    assert graph.ro_query(query).result_set == expected


@pytest.mark.parametrize("transport", ["sdk", "http"])
@pytest.mark.parametrize("case", ["member_name", "member_key", "source_name", "physical_collision",
                                  "local_ref", "unambiguous"])
def test_choice_endpoints_keep_validated_identity(request, monkeypatch, tmp_path, transport, case):
    from tortoise.exceptions import BundleValidationError

    monkeypatch.setenv("TORTOISE_EVENT_LOG_BASE_DIR", str(tmp_path / "events"))
    if transport == "http":
        door, _, client = request.getfixturevalue("seeded")
    else:
        client = request.getfixturevalue("batch_sdk")
    graph = client._get_proj().g
    external_source = case == "source_name"
    name = "Oak" if external_source else "Gamma"
    graph.query("CREATE (:Object {id:'g-real', name:$name, status:'live'})",
                params={"name": name})
    shadow = ({"type": "event", "name": "Unrelated", "eventKind": "occurrence",
               "key": "g-real" if case == "physical_collision" else name}
              if case in ("member_key", "physical_collision")
              else {"type": "subject", "name": name})
    bundle = {
        "entities": [{"ref": "d", "type": "event", "name": "Pick", "eventKind": "decision",
                      "key": "pinned-decision"},
                     shadow, {"ref": "m", "type": "object", "name": "Maple"}],
        "choice_sets": [{"source": name if external_source else "d",
                         "word": "mutuallyExclusive",
                         "members": ["m"] if external_source else [name, "m"]}],
    }

    def commit():
        if transport == "http":
            return _commit(door, bundle)
        return client.write_knowledge_batch(bundle)

    if case == "local_ref":
        graph.query("CREATE (:Object {id:'oak', name:'Oak', status:'live'})")
        client._create_operator("IMPL", "oak", ["g-real"])
        bundle = {
            "entities": [{"type": "object", "ref": "g-real", "name": "Maple", "status": "draft"}],
            "choice_sets": [{"source": "Oak", "word": "mutuallyExclusive",
                             "members": ["Gamma", "g-real"]}],
        }
    if case != "unambiguous":
        counts = "MATCH (n) OPTIONAL MATCH (n)-[r]->() RETURN count(DISTINCT n), count(r)"
        before = graph.ro_query(counts).result_set
        reason = "priced" if case == "local_ref" else "ambiguous"
        for _ in range(2):
            if transport == "http":
                result = commit()
                assert reason in str(result.get("violations")), result
                assert "batch_id" not in result
            else:
                with pytest.raises(BundleValidationError, match=reason):
                    commit()
            assert graph.ro_query(counts).result_set == before
        return

    bundle["entities"].remove(shadow)
    result = commit()
    refs = result.get("refs") or result["ids"]["refs"]
    retry = commit()
    assert (retry.get("refs") or retry["ids"]["refs"]) == refs
    source = "g-real" if external_source else refs["d"]
    members = [refs["m"]] if external_source else ["g-real", refs["m"]]
    edges = graph.ro_query(
        "MATCH (s)-[:hasMember]->(m) WHERE s.id = $source RETURN m.id",
        params={"source": source}).result_set
    assert sorted(row[0] for row in edges) == sorted(members)
    pairs = graph.ro_query(
        "MATCH (o:Point {op_type:'NAND', label:'mutuallyExclusive'})-[:NAND]->(n) "
        "RETURN o.id, collect(n.id)").result_set
    assert sorted(sorted(row[1]) for row in pairs) == sorted(
        sorted(pair) for pair in combinations([source, *members], 2))


@pytest.fixture(params=["sdk", "http"])
def choice_client(request, monkeypatch, tmp_path):
    monkeypatch.setenv("TORTOISE_EVENT_LOG_BASE_DIR", str(tmp_path / "events"))
    if request.param == "http":
        door, _, client = request.getfixturevalue("seeded")

        def commit(bundle, **kwargs):
            return _commit(door, bundle, **kwargs)
    else:
        client = request.getfixturevalue("batch_sdk")
        commit = client.write_knowledge_batch
    return client, client._get_proj().g, commit


def _refused_twice(graph, commit, bundle, reason, **kwargs):
    from tortoise.exceptions import BundleValidationError

    counts = "MATCH (n) OPTIONAL MATCH (n)-[r]->() RETURN count(DISTINCT n), count(r)"
    before = graph.ro_query(counts).result_set
    for _ in range(2):
        try:
            result = commit(bundle, **kwargs)
        except BundleValidationError as exc:
            assert reason in str(exc.violations)
        else:
            assert reason in str(result.get("violations")), result
            assert "batch_id" not in result
        assert graph.ro_query(counts).result_set == before


def _choice_bundle(name="Gamma"):
    return {
        "entities": [{"ref": "d", "type": "event", "name": "Pick", "eventKind": "decision",
                      "key": "pick-1"},
                     {"ref": "m", "type": "object", "name": "Maple"}],
        "choice_sets": [{"source": "d", "word": "mutuallyExclusive", "members": [name, "m"]}],
    }


@pytest.mark.parametrize("as_member", [False, True])
def test_choice_unkeyed_occurrence_uses_each_delivery(choice_client, as_member):
    _, graph, commit = choice_client
    graph.query("CREATE (:Object {id:'g-real', name:'Gamma', status:'live'})")
    bundle = _choice_bundle()
    del bundle["entities"][0]["key"]
    if as_member:
        bundle["choice_sets"][0].update(source="Gamma", members=["d", "m"])

    first, second = commit(bundle), commit(bundle)
    assert first["batch_id"] == second["batch_id"]
    a, b = [result.get("refs") or result["ids"]["refs"] for result in (first, second)]
    assert a["d"] != b["d"]
    assert a["m"] == b["m"]
    expected = ({("g-real", a["d"]), ("g-real", b["d"]), ("g-real", a["m"])}
                if as_member else
                {(refs["d"], member) for refs in (a, b) for member in ("g-real", refs["m"])})
    edges = graph.ro_query(
        "MATCH (s)-[:hasMember]->(m) RETURN coalesce(s.id,s.eventId), coalesce(m.id,m.eventId)"
    ).result_set
    assert sorted(map(tuple, edges)) == sorted(expected)


@pytest.mark.parametrize("fresh_source", [False, True])
@pytest.mark.parametrize("change", ["none", "rename", "delete", "recycle", "retract", "local"])
def test_choice_partial_replay(choice_client, fresh_source, change):
    client, graph, commit = choice_client
    graph.query("CREATE (:Object {id:'g-real', name:'Gamma', status:'live'})")
    bundle = _choice_bundle()
    if fresh_source:
        del bundle["entities"][0]["key"]
    else:
        bundle["entities"].append({"ref": "u", "type": "event", "name": "Occurrence",
                                   "eventKind": "occurrence"})
        bundle["choice_sets"][0]["members"].append("u")

    first = commit(bundle)
    refs = first.get("refs") or first["ids"]["refs"]
    if change == "local":
        client.update_knowledge(refs["m"], name="Renamed Maple")
    elif change == "rename":
        client.update_knowledge("g-real", name="Changed")
    elif change == "retract":
        graph.query("MATCH (g:Object {id:'g-real'}) SET g.status='retracted'")
    elif change in ("delete", "recycle"):
        graph.query("MATCH (g:Object {id:'g-real'}) DETACH DELETE g")
        if change == "recycle":
            graph.query("CREATE (:Object {id:'g-real', name:'Gamma', status:'live'})")
    if change in ("rename", "delete", "retract"):
        graph.query("CREATE (:Subject {id:'imp', name:'Gamma', status:'live'})")
    if change not in ("none", "rename"):
        _refused_twice(graph, commit, bundle, "resolve unambiguously")
        return

    # Only the occurrence and its operators may be added outside the journal.
    counts = "MATCH (n) WHERE NOT n:GraphEvent RETURN count(n)"
    deliveries = [refs]
    for n in (2, 3):
        before = graph.ro_query(counts).result_set[0][0]
        retry = commit(bundle)
        assert retry["batch_id"] == first["batch_id"]
        current = retry.get("refs") or retry["ids"]["refs"]
        assert current["m"] == refs["m"]
        deliveries.append(current)
        fresh = "d" if fresh_source else "u"
        assert len({r[fresh] for r in deliveries}) == n
        expected = {(r["d"], member) for r in deliveries for member in ("g-real", refs["m"])}
        if not fresh_source:
            assert current["d"] == refs["d"]
            expected.update((refs["d"], r["u"]) for r in deliveries)
            assert graph.ro_query(
                "MATCH (o:Point {op_type:'NAND', label:'mutuallyExclusive'}) "
                "RETURN o.status, count(o)").result_set == [["draft", 10 if n == 2 else 15]]
        edges = graph.ro_query(
            "MATCH (s)-[:hasMember]->(m) RETURN coalesce(s.id,s.eventId), coalesce(m.id,m.eventId)"
        ).result_set
        assert sorted(map(tuple, edges)) == sorted(expected)
        added = graph.ro_query(counts).result_set[0][0] - before
        assert added == 1 + (3 if fresh_source else n + 2)
    profile = json.dumps(client.explore_connections(refs["d"], hops=2), default=str)
    assert "choiceBinding" not in profile
    assert "carrierToken" not in profile
    assert first["batch_id"] not in profile
    if fresh_source and change == "none":
        graph.query("MATCH (g:Object {id:'g-real'}) DETACH DELETE g")
        graph.query("CREATE (:Object {id:'g-real', name:'Replacement', status:'live'})")
        other = {"choice_sets": [{"source": refs["d"], "word": "mutuallyExclusive",
                                  "members": ["g-real"]}]}
        assert "batch_id" in commit(other)
        _refused_twice(graph, commit, bundle, "resolve unambiguously")


@pytest.mark.parametrize("case", ["member", "source", "external_source", "new_holder", "unreferenced"])
def test_choice_replay_rejects_changed_landing(choice_client, case):
    client, graph, commit = choice_client
    graph.query("CREATE (:Object {id:'g-real', name:'Gamma', status:'live'})")
    bundle = _choice_bundle()
    if case == "source":
        bundle["entities"][0] = {"type": "object", "name": "Oak", "ref": "d"}
    elif case == "external_source":
        graph.query("CREATE (:Object {id:'oak', name:'Oak', status:'live'})")
        bundle["entities"].pop(0)
        bundle["choice_sets"][0]["source"] = "Oak"
    elif case == "unreferenced":
        bundle["entities"].append({"type": "object", "name": "Gamma"})
    first = commit(bundle)
    refs = first.get("refs") or first["ids"]["refs"]
    if case == "unreferenced":
        client.update_knowledge("g-real", name="Changed")
    elif case == "source":
        client.update_knowledge(refs["d"], name="Renamed Oak")
    else:
        client.update_knowledge(refs["m"], name="Renamed Maple")
        if case == "new_holder":
            graph.query("CREATE (:Object {id:'other-maple', name:'Maple', status:'live'})")
    edges = "MATCH (s)-[:hasMember]->(m) RETURN coalesce(s.id,s.eventId), m.id ORDER BY m.id"
    before = graph.ro_query(edges).result_set
    assert len(before) == 2
    _refused_twice(graph, commit, bundle, "ambiguous")
    assert graph.ro_query(edges).result_set == before


@pytest.mark.parametrize("derived,stored", [
    (0, None), (1, None), (0, 1), (1, 0), (0, 0), (1, 1),
])
def test_choice_claim_class_preflight(choice_client, derived, stored):
    client, graph, commit = choice_client
    points = [{"ref": "a", "kind": "statement", "content": "First computed metric."},
              {"ref": "b", "kind": "statement", "content": "Second user assertion."}]
    if stored is not None:
        client.write_knowledge_batch({"points": [
            {**points[stored], "claimClass": "derived" if stored == derived else "asserted"}
        ]}, promotion_policy="auto")
    if stored != derived:
        points[derived].update({"claimClass": "derived"} if derived == 0 else {"claim_class": "derived"})
    else:
        points[derived]["claimClass"] = "asserted"  # replay cannot change provenance
    bundle = {"points": points, "choice_sets": [
        {"source": "a", "word": "mutuallyExclusive", "members": ["b"]}]}
    for policy in ("auto", "gated"):
        _refused_twice(graph, commit, bundle, "derived", promotion_policy=policy)


def test_choice_generated_mitigation_preflight(choice_client):
    _, graph, commit = choice_client
    name = "[MITIGATION] Seasonal"
    graph.query("CREATE (:Object {id:'g-real', name:$name, status:'live'}), "
                "(:Object {id:'oak', name:'Oak', status:'live'})", params={"name": name})
    bundle = _choice_bundle(name)
    bundle["connections"] = [{"operator": "IMPL", "from": "oak", "to": "m", "reify": True,
                              "mitigation": {"reason": "Seasonal", "strength": 0.5}}]
    _refused_twice(graph, commit, bundle, "ambiguous")


@pytest.mark.parametrize("label", ["Object", "Subject"])
@pytest.mark.parametrize("position", [1, 2])
def test_choice_unreferenced_upsert(choice_client, label, position):
    _, graph, commit = choice_client
    graph.query(f"CREATE (:{label} {{id:'g-real', name:'Gamma', status:'live'}})")
    bundle = _choice_bundle()
    bundle["entities"].insert(position, {"type": label.lower(), "name": "Gamma"})
    first = commit(bundle)
    assert commit(bundle)["batch_id"] == first["batch_id"]
    assert graph.ro_query("MATCH ()-[:hasMember]->(m {id:'g-real'}) RETURN count(m)").result_set == [[1]]


@pytest.mark.parametrize("word", ["mutuallyExclusive", "hasPart", "hasMember"])
@pytest.mark.parametrize("external_source", [False, True])
def test_choice_binding_survives_rename(choice_client, word, external_source):
    client, graph, commit = choice_client
    graph.query("CREATE (:Object {id:'g-real', name:'Gamma', status:'live'})")
    bundle = _choice_bundle()
    choice = bundle["choice_sets"][0]
    choice["word"] = word
    if external_source:
        choice.update(source="Gamma", members=["m"])
    elif word != "mutuallyExclusive":
        bundle["entities"][0] = {"type": "object", "name": "Oak", "ref": "d"}
    first = commit(bundle)
    assert "batch_id" in first, first
    edges = "MATCH (s)-[:hasMember]->(m) RETURN coalesce(s.id,s.eventId), m.id ORDER BY m.id"
    pairs = ("MATCH (o:Point {label:$word}) WHERE o.is_operator = true "
             "RETURN o.id, o.status ORDER BY o.id")
    before = graph.ro_query(edges).result_set
    operators = graph.ro_query(pairs, params={"word": word}).result_set
    assert len(before) == len(choice["members"])
    assert any("g-real" in row for row in before)
    if word == "mutuallyExclusive":
        assert [status for _, status in operators] == ["draft"] * (1 if external_source else 3)
    client.update_knowledge("g-real", name="Changed")
    graph.query("CREATE (:Subject {id:'imposter', name:'Gamma', status:'live'})")
    # A different batch touching exactly the same edges must not erase the first binding.
    other = {**bundle, "choice_sets": [{**choice, **(
        {"source": "g-real"} if external_source else {"members": ["g-real", "m"]})}]}
    assert commit(other)["batch_id"] != first["batch_id"]
    retry = commit(bundle)
    assert retry["batch_id"] == first["batch_id"]
    assert graph.ro_query(edges).result_set == before
    assert graph.ro_query(pairs, params={"word": word}).result_set == operators
    graph.query("MATCH (g:Object {id:'g-real'}) " + (
        "DETACH DELETE g" if external_source else "SET g.status='retracted'"))
    _refused_twice(graph, commit, bundle, "resolve unambiguously")


def test_choice_binding_canonical_order_without_item_writes(choice_client):
    client, graph, commit = choice_client
    graph.query("CREATE (:Object {id:'east', name:'East', status:'live'}), "
                "(:Object {id:'west', name:'West', status:'live'}), "
                "(:Object {id:'north', name:'North', status:'live'})")
    both = [{"source": "East", "word": "participants", "members": ["West", "West"]},
            {"source": "North", "word": "hasMember", "members": ["East"]}]
    first = commit({"choice_sets": both})
    assert "batch_id" in first, first
    client.update_knowledge("east", name="Elsewhere")
    graph.query("CREATE (:Subject {id:'new-east', name:'East', status:'live'})")
    counts = "MATCH (n) OPTIONAL MATCH (n)-[r]->() RETURN count(DISTINCT n), count(r)"
    before = graph.ro_query(counts).result_set
    assert commit({"choice_sets": both[::-1]})["batch_id"] == first["batch_id"]
    assert graph.ro_query(counts).result_set == before
    edges = "MATCH (s)-[:hasMember]->(m) RETURN s.id, m.id ORDER BY s.id"
    assert graph.ro_query(edges).result_set == [["east", "west"], ["north", "east"]]


def test_choice_nested_claim_provenance(choice_client):
    _, graph, commit = choice_client
    points = [{"ref": "a", "content": "A measurement of pollen.", "kind": "statement",
               "props": {"claim_class": "derived"}},
              {"ref": "b", "content": "The wind speed.", "kind": "statement"}]
    bundle = {"points": points, "choice_sets": [
        {"source": "a", "word": "mutuallyExclusive", "members": ["b"]}]}
    _refused_twice(graph, commit, bundle, "derived", promotion_policy="auto")
    points[1]["props"] = {"props": {"claimClass": "derived"}}
    first = commit(bundle, promotion_policy="auto")
    assert commit(bundle, promotion_policy="auto")["batch_id"] == first["batch_id"]
    assert graph.ro_query(
        "MATCH (p:Point) WHERE p.content IN $texts RETURN p.claimClass",
        params={"texts": [point["content"] for point in points]},
    ).result_set == [["derived"], ["derived"]]


@pytest.mark.parametrize("word", ["mutuallyExclusive", "hasPart", "hasMember"])
def test_choice_binding_rejects_recycled_id(choice_client, word):
    client, graph, commit = choice_client
    graph.query("CREATE (:Object {id:'oak', name:'Oak', status:'live'}), "
                "(:Object {id:'ash', name:'Ash', status:'live'}), "
                "(:Object {id:'elm', name:'Elm', status:'live'}), "
                "(:Object {id:'fir', name:'Fir', status:'live'}), "
                "(:Object {id:'pine', name:'Pine', status:'live'})")
    bundle = {"choice_sets": [
        {"source": "Oak", "word": word, "members": ["ash", "elm"]},
        {"source": "fir", "word": word, "members": ["Pine"]},
    ]}
    first = commit(bundle)
    assert "batch_id" in first, first
    client.update_knowledge("oak", name="Changed source")
    client.update_knowledge("pine", name="Changed member")
    graph.query("CREATE (:Subject {id:'other-oak', name:'Oak', status:'live'}), "
                "(:Subject {id:'other-pine', name:'Pine', status:'live'})")
    counts = "MATCH (n) OPTIONAL MATCH (n)-[r]->() RETURN count(DISTINCT n), count(r)"
    before = graph.ro_query(counts).result_set
    assert commit(bundle)["batch_id"] == first["batch_id"]
    assert graph.ro_query(counts).result_set == before
    edges = "MATCH (s)-[:hasMember]->(m) RETURN s.id, m.id ORDER BY m.id"
    assert graph.ro_query(edges).result_set == [["oak", "ash"], ["oak", "elm"], ["fir", "pine"]]
    graph.query("MATCH (n:Object {id:'pine'}) DETACH DELETE n")
    graph.query("CREATE (:Object {id:'pine', name:'Replacement', status:'live'})")
    _refused_twice(graph, commit, bundle, "resolve unambiguously")


@pytest.mark.parametrize("word,other_word,recycled", [
    (word, "hasMember", key)
    for word in ("mutuallyExclusive", "hasPart", "hasMember")
    for key in ("g-real", "oak", None)
] + [
    ("mutuallyExclusive", other, key)
    for other in ("mutuallyExclusive", "hasPart")
    for key in ("g-real", "oak")
] + [
    # An intact pair cannot simultaneously carry NAND and IMPL.
    ("mutuallyExclusive", "mutuallyExclusive", None), ("hasPart", "hasPart", None),
])
def test_choice_replay_after_overlapping_batch(choice_client, word, other_word, recycled):
    _, graph, commit = choice_client
    graph.query("CREATE (:Object {id:'oak', name:'Oak', status:'live', createdAt:'same'}), "
                "(:Object {id:'g-real', name:'Gamma', status:'live', createdAt:'same'})")
    original = {
        "entities": [{"ref": "u", "type": "event", "eventKind": "occurrence", "name": "Occurrence"}],
        "choice_sets": [{"source": "oak", "word": word, "members": ["Gamma", "u"]}],
    }
    other = {"choice_sets": [{"source": "oak", "word": other_word, "members": ["g-real"]}]}
    first = commit(original)
    assert "batch_id" in first, first
    if recycled:
        graph.query("MATCH (n:Object {id:$key}) DETACH DELETE n", params={"key": recycled})
        # Even identical birth timestamps cannot substitute for the original edge.
        graph.query("CREATE (:Object {id:$key, name:'Replacement', status:'live', createdAt:'same'})",
                    params={"key": recycled})
        _refused_twice(graph, commit, original, "resolve unambiguously")

    second = commit(other)
    assert second["batch_id"] != first["batch_id"]
    assert graph.ro_query(
        "MATCH (:Object {id:'oak'})-[r:hasMember]->(:Object {id:'g-real'}) RETURN count(r)"
    ).result_set == [[1]]
    if recycled:
        # Check identities as well as the total node and edge counts in _refused_twice.
        occurrences_and_nands = (
            "MATCH (n) WHERE n:Event OR (n:Point AND n.op_type='NAND') "
            "RETURN coalesce(n.id, n.eventId) AS key ORDER BY key")
        before = graph.ro_query(occurrences_and_nands).result_set
        _refused_twice(graph, commit, original, "resolve unambiguously")
        assert graph.ro_query(occurrences_and_nands).result_set == before
    else:
        assert commit(original)["batch_id"] == first["batch_id"]
        assert commit(other)["batch_id"] == second["batch_id"]


@pytest.mark.parametrize("key", ["oak", "g-real"])
def test_choice_replay_checks_birth_even_with_original_edge(choice_client, key):
    _, graph, commit = choice_client
    graph.query("CREATE (:Object {id:'oak', name:'Oak', status:'live', createdAt:'first'}), "
                "(:Object {id:'g-real', name:'Gamma', status:'live', createdAt:'first'})")
    bundle = {"choice_sets": [{"source": "oak", "word": "hasMember", "members": ["Gamma"]}]}
    assert "batch_id" in commit(bundle)
    graph.query("MATCH (n:Object {id:$key}) SET n.createdAt='later'", params={"key": key})
    _refused_twice(graph, commit, bundle, "resolve unambiguously")
