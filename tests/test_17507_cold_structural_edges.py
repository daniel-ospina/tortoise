"""#17507 — structural edges on cold/evicted endpoints persist to the truth store.

Production fix landed in #17508 (8ae1ac8bdf): ``_create_structural_edge_with_denial``
falls through to record-first endpoint resolution + ``DirectEdgeCreated`` emission
when ``proj.create_edge`` misses an endpoint absent from the derived FalkorDB cache,
instead of returning ``created: false`` because ``CacheFoldDenial`` is inactive.

These are the acceptance legs #17507's DoD asked for beyond #17508's JSONL suite:
the exact decision-hot / options-cold reproduction, ``realises`` / ``references`` /
``aboutObject`` cold endpoints, validation guards on cold endpoints, and real
Postgres ``public.relation`` parity.  The Postgres leg skips without
``TEST_RECORD_DB_URI`` and is armed in the ``test-record-postgres`` CI job.
"""
from __future__ import annotations

import json
import os
from contextlib import closing

import pytest

from tortoise.allowance_gate import clear_cache_fold_denial
from tortoise.sdk import TortoiseSDK

pytestmark = pytest.mark.record_postgres

RECORD_DB_ENV = "TEST_RECORD_DB_URI"


def _evict_from_falkor(sdk: TortoiseSDK, ids: list[str]) -> None:
    """Delete *ids* ONLY from the derived FalkorDB cache (simulating eviction)."""
    proj = sdk._get_proj()
    for label in ("Point", "Subject", "Object", "Event", "Source"):
        if label == "Source":
            proj.g.query(
                "MATCH (n:Source) WHERE n.id IN $ids OR n.url IN $ids DETACH DELETE n",
                params={"ids": list(ids)},
            )
        elif label == "Event":
            proj.g.query(
                "MATCH (n:Event) WHERE n.id IN $ids OR n.eventId IN $ids DETACH DELETE n",
                params={"ids": list(ids)},
            )
        else:
            proj.g.query(
                f"MATCH (n:{label}) WHERE n.id IN $ids DETACH DELETE n",
                params={"ids": list(ids)},
            )


def _journal_events(sdk: TortoiseSDK) -> list[dict]:
    with open(sdk._event_log_path, encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]


@pytest.fixture()
def journal_sdk(tmp_path):
    clear_cache_fold_denial()
    events = tmp_path / "events"
    events.mkdir()
    sdk = TortoiseSDK(
        str(tmp_path / "test_17507.db"),
        event_log_path=str(events / "events.jsonl"),
    )
    try:
        yield sdk
    finally:
        clear_cache_fold_denial()
        sdk.close()


def _cold_world(sdk: TortoiseSDK) -> dict:
    """Create endpoints for every structural family this issue names."""
    dec_id = sdk._create_event("Cold structural decision", "decision")["id"]
    opt_a = sdk.create_entity(
        "object", "Cold option A", objectKind="core:WorkItem", status="draft"
    )["node"]["id"]
    opt_b = sdk.create_entity(
        "object", "Cold option B", objectKind="core:WorkItem", status="draft"
    )["node"]["id"]
    opt_c = sdk.create_entity(
        "object", "Cold option C", objectKind="core:WorkItem", status="draft"
    )["node"]["id"]
    goal = sdk.create_entity(
        "object", "Cold top goal", objectKind="core:goal", status="live"
    )["node"]["id"]
    subgoal = sdk.create_entity(
        "object", "Cold sub goal", objectKind="core:goal", status="live"
    )["node"]["id"]
    feature = sdk.create_entity(
        "object", "Cold feature", objectKind="product-strategy:feature"
    )["node"]["id"]
    capability = sdk.create_entity(
        "object", "Cold capability", objectKind="product-strategy:capability"
    )["node"]["id"]
    p1 = sdk._create_point("statement", "cold p1")["id"]
    p2 = sdk._create_point("statement", "cold p2")["id"]
    obj = sdk._create_object("cold obj")["id"]
    ev = sdk._create_event("cold ev", "decision")["id"]
    return {
        "dec": dec_id,
        "options": [opt_a, opt_b, opt_c],
        "goal": goal, "subgoal": subgoal,
        "feature": feature, "capability": capability,
        "p1": p1, "p2": p2, "obj": obj, "ev": ev,
    }


def test_decision_hot_options_cold_considered_in_persists_and_ranks(journal_sdk):
    """Exact #17507 repro: hot decision Event + evicted options, no cache denial."""
    sdk = journal_sdk
    world = _cold_world(sdk)
    dec_id = world["dec"]
    options = world["options"]

    # Evict only the options; the decision Event stays hot in FalkorDB.
    _evict_from_falkor(sdk, options)

    results = [sdk.link_entities("consideredIn", opt, dec_id) for opt in options]
    assert [r["created"] for r in results] == [True, True, True], results

    direct = {
        (e.get("src"), e.get("tgt"), e.get("edge_type"))
        for e in _journal_events(sdk)
        if e.get("type") == "DirectEdgeCreated"
    }
    for opt in options:
        assert (opt, dec_id, "consideredIn") in direct
        assert sdk._has_edge_in_record(opt, dec_id, "consideredIn") is True

    ranked = sdk._rank_options(dec_id)
    assert {r["option_id"] for r in ranked["options"]} == set(options)


def test_cold_realises_references_about_object_persist(journal_sdk):
    """Every structural family #17507 names persists from cold endpoints."""
    sdk = journal_sdk
    world = _cold_world(sdk)
    source = sdk.register_source("https://17507.test/src", sourceKind="document")
    src_url = source["url"]
    src_id = sdk._get_proj().g.query(
        "MATCH (s:Source {url:$url}) RETURN s.id LIMIT 1", params={"url": src_url},
    ).result_set[0][0]

    # Evict all endpoints involved in the writes (no CacheFoldDenial active).
    _evict_from_falkor(sdk, [
        world["dec"], world["goal"], world["subgoal"],
        world["feature"], world["capability"],
        world["p1"], world["p2"], world["obj"], world["ev"],
        src_url, src_id,
    ])

    realises = sdk.link_entities("realises", world["feature"], world["capability"])
    assert realises["created"] is True, realises

    references = sdk.link_entities("references", src_url, world["obj"])
    assert references["created"] is True, references

    about_object = sdk.link_entities("aboutObject", world["ev"], world["obj"])
    assert about_object["created"] is True, about_object

    had_part = sdk.link_entities("hasPart", world["goal"], world["subgoal"])
    assert had_part["created"] is True, had_part

    direct = {
        (e.get("src"), e.get("tgt"), e.get("edge_type"))
        for e in _journal_events(sdk)
        if e.get("type") == "DirectEdgeCreated"
    }
    assert (world["feature"], world["capability"], "realises") in direct
    assert (src_id, world["obj"], "references") in direct
    assert (world["ev"], world["obj"], "aboutObject") in direct
    assert (world["goal"], world["subgoal"], "hasPart") in direct


def test_cold_endpoint_validation_guards_still_refuse(journal_sdk):
    """The record fallback runs the same guards the FalkorDB path runs."""
    from tortoise.kind_pair_binding import KindPairViolationError

    sdk = journal_sdk
    world = _cold_world(sdk)
    # Untyped Objects let the pre-existing ownership reach the cycle guard.
    owner_a = sdk.create_entity("object", "Cold comp A")["node"]["id"]
    owner_b = sdk.create_entity("object", "Cold comp B")["node"]["id"]
    assert sdk.link_entities("ownedBy", owner_a, owner_b)["created"] is True
    non_doc_src = sdk.register_source("session:17507-non-doc", "agentSession")["url"]
    _evict_from_falkor(sdk, [
        world["goal"], world["feature"], world["capability"],
        owner_a, owner_b, non_doc_src,
    ])

    # #11656 endpoint-kind binding gate refuses the undeclared goal -> goal pair.
    with pytest.raises(KindPairViolationError):
        sdk.link_entities("realises", world["goal"], world["subgoal"])

    # #5206 aboutDocument target guard refuses a non-document Source.
    with pytest.raises(ValueError, match="aboutDocument"):
        sdk.link_entities("aboutDocument", world["goal"], non_doc_src)

    # ownedBy cycle guard refuses a cycle across cold endpoints.
    with pytest.raises(ValueError, match="Circular ownership"):
        sdk.link_entities("ownedBy", owner_b, owner_a)

    # Genuine missing endpoint and self-loop still return created=False.
    assert sdk.link_entities("hasPart", world["goal"], "missing-17507")["created"] is False
    assert sdk.link_entities("hasPart", world["goal"], world["goal"])["created"] is False


def test_postgres_record_parity_for_cold_structural_edges(tmp_path, monkeypatch):
    """A real Postgres truth store materialises every cold-endpoint edge."""
    dsn = os.environ.get(RECORD_DB_ENV)
    if not dsn:
        pytest.skip(f"{RECORD_DB_ENV} not set — no Postgres record for this lane")
    psycopg2 = pytest.importorskip(
        "psycopg2", reason="psycopg2-binary is the record's driver")

    from tests.test_9078_record_written_by_production_path import (
        _app_role_dsn,
        _ensure_record_schema,
        _new_tenant,
        _seed_tenant,
    )
    from tortoise import record_writer
    from tortoise.record_writer import use_record_tenant

    tenant = _new_tenant()
    with closing(psycopg2.connect(dsn)) as admin:
        admin.autocommit = True
        _ensure_record_schema(admin)
        _seed_tenant(admin, tenant)

    monkeypatch.setenv(record_writer.RECORD_DSN_ENV, _app_role_dsn(dsn))
    monkeypatch.setenv("TORTOISE_RECORD_SERVE", "record")
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    clear_cache_fold_denial()
    events = tmp_path / "events"
    events.mkdir()
    sdk = TortoiseSDK(
        str(tmp_path / "test_17507_pg.db"),
        event_log_path=str(events / "events.jsonl"),
        graph_name="test_17507_" + tenant[1].replace("-", "_"),
    )
    try:
        with use_record_tenant(*tenant):
            world = _cold_world(sdk)
            source = sdk.register_source("https://17507.test/pg-src", sourceKind="document")
            src_url = source["url"]
            src_id = sdk._get_proj().g.query(
                "MATCH (s:Source {url:$url}) RETURN s.id LIMIT 1", params={"url": src_url},
            ).result_set[0][0]
            owner_a = sdk.create_entity("object", "PG comp A")["node"]["id"]
            owner_b = sdk.create_entity("object", "PG comp B")["node"]["id"]
            assert sdk.link_entities("ownedBy", owner_a, owner_b)["created"] is True

            _evict_from_falkor(sdk, [
                *world["options"], world["dec"], world["goal"], world["subgoal"],
                world["feature"], world["capability"],
                world["p1"], world["p2"], world["obj"], world["ev"],
                src_url, src_id, owner_a, owner_b,
            ])

            assert sdk.link_entities("consideredIn", world["options"][0], world["dec"])["created"] is True
            assert sdk.link_entities("selectedIn", world["options"][0], world["dec"])["created"] is True
            assert sdk.link_entities("hasPart", world["goal"], world["subgoal"])["created"] is True
            assert sdk.link_entities("realises", world["feature"], world["capability"])["created"] is True
            assert sdk.link_entities("references", src_url, world["obj"])["created"] is True
            assert sdk.link_entities("aboutObject", world["ev"], world["obj"])["created"] is True
            assert sdk.link_entities("wasDerivedFrom", world["p1"], world["p2"])["derived"] is True
            with pytest.raises(ValueError, match="Circular ownership"):
                sdk.link_entities("ownedBy", owner_b, owner_a)

            ranked = sdk._rank_options(world["dec"])
            assert world["options"][0] in ranked["selected"]
            assert [r["option_id"] for r in ranked["options"]] == [world["options"][0]]

        with closing(psycopg2.connect(dsn)) as check, check.cursor() as cur:
            cur.execute(
                "SELECT rel_type, src_key, tgt_key FROM public.relation "
                "WHERE org_id = %s AND graph_id = %s AND rel_type IN "
                "('consideredIn','selectedIn','hasPart','realises',"
                "'references','aboutObject','wasDerivedFrom')",
                (*tenant,),
            )
            rows = set(cur.fetchall())
        expected = {
            ("consideredIn", world["options"][0], world["dec"]),
            ("selectedIn", world["options"][0], world["dec"]),
            ("hasPart", world["goal"], world["subgoal"]),
            ("realises", world["feature"], world["capability"]),
            ("references", src_id, world["obj"]),
            ("aboutObject", world["ev"], world["obj"]),
            ("wasDerivedFrom", world["p2"], world["p1"]),
        }
        assert expected <= rows, expected - rows
    finally:
        sdk.close()
        clear_cache_fold_denial()


def _approval_inputs(sdk):
    subject = sdk._create_subject("Reviewer", "naturalPerson")["id"]
    artifact = sdk._create_object("Specification")["id"]
    claim = sdk._create_point("statement", "The specification is complete", status="live")["id"]
    return subject, artifact, claim


def _bind_approval_record(sdk, monkeypatch):
    from tests.test_9078_record_written_by_production_path import (
        _app_role_dsn,
        _ensure_record_schema,
        _new_tenant,
        _record_db,
        _seed_tenant,
    )

    tenant = _new_tenant()
    with closing(_record_db()) as admin:
        _ensure_record_schema(admin)
        _seed_tenant(admin, tenant)
    monkeypatch.setenv("TORTOISE_RECORD_DSN", _app_role_dsn(os.environ[RECORD_DB_ENV]))
    sdk._bind_record_tenant(*tenant)
    assert sdk._pg_record_scope() == tenant


@pytest.mark.parametrize("store", ["jsonl", "postgres"])
@pytest.mark.parametrize("evicted", [True, False], ids=["evicted", "resident"])
@pytest.mark.parametrize("document", [False, True], ids=["object", "source"])
def test_approval_provenance(journal_sdk, monkeypatch, store, evicted, document):
    sdk = journal_sdk
    if store == "postgres":
        _bind_approval_record(sdk, monkeypatch)
        from tortoise import projection_worker

        pending = []
        monkeypatch.setenv("TORTOISE_PROJECTION_WORKER", "1")

        def drain(timeout=None):
            while pending:
                item = pending.pop(0)
                item["project"](item["record"], item["seq"],
                                journal_skipped=item["journal_skipped"])
            return True

        def submit(**item):
            pending.append(item)
            return True

        monkeypatch.setattr(projection_worker, "wait_for_drain", drain)
        monkeypatch.setattr(projection_worker, "submit", submit)

    subject, artifact, claim = _approval_inputs(sdk)
    ref = artifact
    if document:
        doc = sdk._create_document("Specification document", "artifact")
        artifact, ref = doc["id"], doc["url"]
    if evicted:
        if store == "postgres":
            drain()
        _evict_from_falkor(sdk, [subject, artifact, claim])
    event = sdk._record_decision(subject, ref, [claim])["event_id"]
    expected = {
        ("performs", subject, event),
        ("access", event, artifact),
        ("aboutPoint", event, claim),
    }
    assert expected <= {
        (e["edge_type"], e["src"], e["tgt"])
        for e in _journal_events(sdk) if e["type"] == "DirectEdgeCreated"
    }
    for relation, src, tgt in expected:
        if store == "postgres":
            assert sdk._has_edge_in_record(src, tgt, relation)
        if not evicted:
            assert sdk._get_proj().g.ro_query(
                f"MATCH (a {{id:$src}})-[r:{relation}]->(b {{id:$tgt}}) RETURN count(r)",
                params={"src": src, "tgt": tgt},
            ).result_set == [[1]]


@pytest.mark.parametrize("evicted", [False, True], ids=["resident", "evicted"])
def test_approval_targets_point_when_source_url_matches_claim(journal_sdk, evicted):
    sdk = journal_sdk
    subject, artifact, claim = _approval_inputs(sdk)
    sdk._create_document("Unrelated document", "artifact", url=claim)
    if evicted:
        sdk._get_proj().g.query(
            "MATCH (n:Point {id:$claim}) DETACH DELETE n", params={"claim": claim},
        )
    event = sdk._record_decision(subject, artifact, [claim])["event_id"]
    assert {
        (edge["target_label"], edge["tgt"])
        for edge in _journal_events(sdk)
        if edge["type"] == "DirectEdgeCreated"
        and edge["edge_type"] == "aboutPoint"
        and edge["src"] == event
    } == {("Point", claim)}


@pytest.mark.parametrize("relation", ["performs", "access", "aboutPoint"])
def test_approval_rejects_unconfirmed_edge(journal_sdk, monkeypatch, relation):
    from tortoise.exceptions import WriteNotLandedError

    sdk = journal_sdk
    subject, artifact, claim = _approval_inputs(sdk)
    proj = sdk._get_proj()
    name = "create_about_edge" if relation == "aboutPoint" else "create_edge"
    write = getattr(proj, name)

    def refuse(src, tgt, rel, **kwargs):
        if rel == relation:
            return False
        return write(src, tgt, rel, **kwargs)

    monkeypatch.setattr(proj, name, refuse)
    with pytest.raises(WriteNotLandedError) as error:
        sdk._record_decision(subject, artifact, [claim])
    exc = error.value
    assert exc.edge == {
        "performs": (relation, subject, exc.point_id),
        "access": (relation, exc.point_id, artifact),
        "aboutPoint": (relation, exc.point_id, claim),
    }[relation]
    assert exc.operation == "record_decision"
    assert relation in str(exc) and "do NOT blindly re-issue" in str(exc)
    assert "journal" not in str(exc).lower()


@pytest.mark.parametrize("failure", ["missing", "resident", "evicted"])
def test_approval_requires_record_confirmation(journal_sdk, monkeypatch, failure):
    from tortoise.exceptions import WriteNotLandedError

    sdk = journal_sdk
    subject, artifact, claim = _approval_inputs(sdk)
    if failure != "resident":
        _evict_from_falkor(sdk, [claim])
    emit = sdk._emit_event

    def intercept(kind, *args, **kwargs):
        if kind == "DirectEdgeCreated" and kwargs.get("edge_type") == "aboutPoint":
            return False
        return emit(kind, *args, **kwargs)

    if failure == "missing":
        # Lose the endpoint after input validation, before provenance wiring.
        create = sdk._create_event

        def lose_claim(*args, **kwargs):
            event = create(*args, **kwargs)
            monkeypatch.setattr(sdk, "_lookup_nodes_by_label_in_record", lambda *a, **kw: {})
            return event

        monkeypatch.setattr(sdk, "_create_event", lose_claim)
    else:
        monkeypatch.setattr(sdk, "_emit_event", intercept)
    with pytest.raises(WriteNotLandedError) as error:
        sdk._record_decision(subject, artifact, [claim])
    assert error.value.edge == ("aboutPoint", error.value.point_id, claim)
    assert "journal" not in str(error.value).lower()


@pytest.mark.parametrize("zero_rows", [False, True], ids=["refused", "zero-rows"])
def test_approval_marks_cache_skip_when_postgres_refuses_evicted_edge(
    journal_sdk, monkeypatch, zero_rows,
):
    from tortoise.exceptions import WriteNotLandedError

    sdk = journal_sdk
    _bind_approval_record(sdk, monkeypatch)
    subject, artifact, claim = _approval_inputs(sdk)
    _evict_from_falkor(sdk, [subject])
    project = sdk._write_record_projection
    outcomes = []

    def refuse_performs(record, *args, **kwargs):
        if record["type"] == "DirectEdgeCreated" and record["edge_type"] == "performs":
            if not zero_rows:
                return None
            result = project({**record, "tgt": "absent-approval-event"}, *args, **kwargs)
            outcomes.append(result)
            return result
        return project(record, *args, **kwargs)

    monkeypatch.setattr(sdk, "_write_record_projection", refuse_performs)
    with pytest.raises(WriteNotLandedError) as error:
        sdk._record_decision(subject, artifact, [claim])
    if zero_rows:
        assert outcomes and outcomes[0].applied
    event = error.value.point_id
    assert error.value.edge == ("performs", subject, event)
    assert not sdk._has_edge_in_record(subject, event, "performs",
                                       endpoint_labels=("Subject", "Event"))
    monkeypatch.delenv("TORTOISE_RECORD_DSN")
    assert sdk._has_edge_in_record(subject, event, "performs",
                                   endpoint_labels=("Subject", "Event"))


def _outgoing_18001(proj, pid: str) -> set[tuple[str, str]]:
    rows = proj.g.query(
        "MATCH (p:Point {id:$p})-[r]->(t) "
        "RETURN type(r), t.id, t.url",
        params={"p": pid},
    ).result_set
    out = set()
    for rtype, tid, url in rows:
        if rtype in ("HAS_KIND", "CORRECTS"):
            continue
        out.add((rtype, tid or url))
    return out


def _record_dsn() -> str | None:
    dsn = os.environ.get("TEST_RECORD_DB_URI")
    if not dsn:
        return None
    return dsn


def test_18001_record_armed_supersede_moves_edges_when_endpoints_are_evicted(
        tmp_path):
    """Record-store parity with cold/evicted endpoints (#18001 root cause).

    The hot cache is a partial projection. With the successor OR the retired
    point deleted from FalkorDB (the record still holds them), the supersede
    must repair the cache from the record and move every declared structural
    edge in BOTH stores — never leave the old edge deleted and the replacement
    empty. Skips visibly when no Postgres record database is provisioned.
    """
    dsn = _record_dsn()
    if dsn is None:
        pytest.skip("TEST_RECORD_DB_URI not set — no Postgres record database")
    psycopg2 = pytest.importorskip("psycopg2")
    from tests.test_9078_record_written_by_production_path import (
        _app_role_dsn,
        _ensure_record_schema,
        _new_tenant,
        _seed_tenant,
    )

    tenant = _new_tenant()
    with closing(psycopg2.connect(dsn)) as conn:
        conn.autocommit = True
        _ensure_record_schema(conn)
        _seed_tenant(conn, tenant)

    record_env = "TORTOISE_RECORD_DSN"
    old_dsn = os.environ.get(record_env)
    os.environ[record_env] = _app_role_dsn(dsn)
    journal = tmp_path / "journal.jsonl"
    sdk = TortoiseSDK(str(tmp_path / "graph.db"),
                      event_log_path=str(journal))
    try:
        sdk._bind_record_tenant(*tenant)
        proj = sdk._get_proj()
        for cold_side in ("new", "old"):
            old = sdk._create_point("statement", f"old-{cold_side}",
                                    status="live")["id"]
            new = sdk._create_point("statement", f"new-{cold_side}",
                                    status="live")["id"]
            obj = sdk._create_object(f"obj-{cold_side}")["id"]
            dep = sdk._create_point("statement", f"dep-{cold_side}",
                                    status="live")["id"]
            assert sdk._create_edge("aboutObject", old, obj)["created"] is True
            assert sdk._create_edge("dependsOn", old, dep)["created"] is True
            # Simulate hot-cache eviction: remove the Point from FalkorDB only.
            victim = new if cold_side == "new" else old
            proj.g.query("MATCH (n:Point {id:$id}) DETACH DELETE n",
                         params={"id": victim})

            out = sdk._supersede_point(
                old, new, _bypass_probabilistic_gate=True)
            assert out["invalidated"] is True
            assert ("aboutObject", obj) in _outgoing_18001(proj, new), cold_side
            assert ("dependsOn", dep) in _outgoing_18001(proj, new), cold_side
            assert _outgoing_18001(proj, old) == set(), cold_side

            with closing(psycopg2.connect(dsn)) as conn:
                conn.autocommit = True
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT rel_type, tgt_key FROM public.relation "
                        "WHERE org_id=%s AND graph_id=%s AND src_label='Point' "
                        "AND src_key=%s", (tenant[0], tenant[1], new))
                    moved = set(cur.fetchall())
            assert ("aboutObject", obj) in moved, cold_side
            assert ("dependsOn", dep) in moved, cold_side
    finally:
        sdk.close()
        if old_dsn is None:
            os.environ.pop(record_env, None)
        else:
            os.environ[record_env] = old_dsn
