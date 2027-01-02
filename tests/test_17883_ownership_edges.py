"""Entity creation must confirm each declared authorship or ownership edge."""
from __future__ import annotations

import json
import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, nullcontext
from pathlib import Path
from threading import Event

import pytest

from tortoise.allowance_gate import CacheFoldDenial, cache_fold_denial_scope
from tortoise.exceptions import WriteNotLandedError
from tortoise.sdk import TortoiseSDK

RELATIONS = ("authoredBy", "ownedBy", "managedBy")
by_relation = pytest.mark.parametrize("relation", RELATIONS)


@pytest.fixture
def sdk(tmp_path):
    instance = TortoiseSDK(str(tmp_path / "graph.db"), event_log_path=str(tmp_path / "events.jsonl"))
    try:
        yield instance
    finally:
        instance.close()


@by_relation
def test_unconfirmed_edge_raises(sdk, relation, monkeypatch):
    with pytest.raises(WriteNotLandedError) as error:
        sdk.create_entity("object", "Unresolved", **{relation: "missing-subject"})
    assert "returned created=False" in str(error.value)
    assert error.value.point_id.endswith(f"->missing-subject:{relation}")
    assert error.value.record == "DirectEdgeCreated"

    subject = sdk.create_entity("subject", "Alice", subjectKind="naturalPerson")["node"]["id"]
    monkeypatch.setattr(sdk._get_proj(), "create_edge", lambda *_: False)
    with pytest.raises(WriteNotLandedError) as error:
        sdk.create_entity("object", "Refused", **{relation: subject})
    assert "returned created=False" in str(error.value)
    assert error.value.point_id.endswith(f"->{subject}:{relation}")


@by_relation
def test_resident_relink_keeps_one_edge(sdk, relation):
    subject = sdk.create_entity("subject", "Alice", subjectKind="naturalPerson")["node"]["id"]
    with sdk._truth_snapshot_scope():
        sdk._journal_truth_snapshot()
        entity = sdk.create_entity("object", "Report", **{relation: subject})["node"]["id"]
    graph = sdk._get_proj().g

    def count():
        return graph.ro_query(
            f"MATCH (:Object {{id:$src}})-[r:{relation}]->(:Subject {{id:$dst}}) RETURN count(r)",
            params={"src": entity, "dst": subject},
        ).result_set[0][0]

    assert count() == 1
    sdk._get_proj().rebuild_all(str(Path(sdk._event_log_path).parent), confirm_destructive=True)
    assert count() == 1
    assert sdk.link_entities(relation, entity, subject)["created"] is True
    assert count() == 1


@by_relation
def test_evicted_subject_edge_is_recorded(sdk, relation, monkeypatch):
    monkeypatch.delenv("TEST_RECORD_DB_URI", raising=False)
    assert sdk._pg_record_scope() is None
    subject = sdk.create_entity("subject", "Alice", subjectKind="naturalPerson")["node"]["id"]
    sdk._get_proj().g.query("MATCH (s:Subject {id:$id}) DETACH DELETE s", params={"id": subject})
    entity = sdk.create_entity("object", "Report", **{relation: subject})["node"]["id"]
    assert edges(sdk) == [(relation, entity, subject)]
    proj = sdk._get_proj()
    proj.rebuild_all(str(Path(sdk._event_log_path).parent), confirm_destructive=True)
    assert proj.g.ro_query(
        f"MATCH (:Object {{id:$src}})-[r:{relation}]->(:Subject {{id:$dst}}) RETURN count(r)",
        params={"src": entity, "dst": subject},
    ).result_set == [[1]]


@by_relation
def test_jsonl_registration_failure(sdk, relation, monkeypatch):
    from tortoise.log import EventLog

    monkeypatch.delenv("TEST_RECORD_DB_URI", raising=False)
    assert sdk._pg_record_scope() is None
    subject = sdk.create_entity("subject", "Alice")["node"]["id"]
    sdk._get_proj().g.query("MATCH (s:Subject {id:$id}) DETACH DELETE s", params={"id": subject})
    append = EventLog.append

    def refuse(log, event):
        if event["type"] == "ObjectRegistered":
            raise OSError("journal unavailable")
        return append(log, event)

    monkeypatch.setattr(EventLog, "append", refuse)
    with pytest.raises(WriteNotLandedError) as error:
        sdk.create_entity("object", "Report", **{relation: subject})
    assert error.value.record == "ObjectRegistered"
    check_failure(error.value, False)
    assert not edges(sdk)


@pytest.fixture
def journal_attempts(sdk, monkeypatch):
    from tortoise.log import EventLog

    monkeypatch.delenv("TEST_RECORD_DB_URI", raising=False)
    assert sdk._pg_record_scope() is None
    attempts = []
    append = EventLog.append

    def capture(log, event):
        attempts.append(event["type"])
        if event["type"] == "SubjectAdded":
            raise OSError("journal unavailable")
        return append(log, event)

    monkeypatch.setattr(EventLog, "append", capture)
    return attempts


def assert_unconfirmed(sdk, exc, attempts, relation):
    assert exc.record == "DirectEdgeCreated"
    assert exc.record_committed is False
    assert not exc.detail and "returned created=False" in str(exc)
    assert "DirectEdgeCreated" not in attempts
    assert not edges(sdk)
    proj = sdk._get_proj()
    query = f"MATCH ()-[r:{relation}]->() RETURN count(r)"
    assert proj.g.ro_query(query).result_set == [[0]]
    proj.rebuild_all(str(Path(sdk._event_log_path).parent), confirm_destructive=True)
    assert proj.g.ro_query(query).result_set == [[0]]


@by_relation
def test_jsonl_resident_requires_recorded_subject(sdk, journal_attempts, relation):
    subject = sdk.create_entity("subject", "Alice")["node"]["id"]
    assert sdk._get_proj().g.ro_query(
        "MATCH (s:Subject {id:$id}) RETURN count(s)", params={"id": subject},
    ).result_set == [[1]]
    with pytest.raises(WriteNotLandedError) as error:
        sdk.create_entity("object", "Report", **{relation: subject})
    assert "SubjectAdded" in journal_attempts and "ObjectRegistered" in journal_attempts
    assert_unconfirmed(sdk, error.value, journal_attempts, relation)


@pytest.mark.parametrize("collision", [False, True])
def test_jsonl_cold_edge_requires_both_endpoints(sdk, journal_attempts, collision):
    if collision:
        with denied():
            sdk.create_entity("object", "Other", _server_id="cache-only")
        assert sdk._resolve_entity_in_record("cache-only")[0]["label"] == "Object"
    sdk._get_proj().g.query("CREATE (:Subject {id:'cache-only', name:'Alice'})")
    with denied(), pytest.raises(WriteNotLandedError) as error:
        sdk.create_entity("event", "Review", eventKind="meeting", managedBy="cache-only")
    assert "EventRecorded" in journal_attempts
    assert_unconfirmed(sdk, error.value, journal_attempts, "managedBy")


@pytest.mark.parametrize("cache_denied", [False, True])
def test_jsonl_append_requires_replayable_edge(sdk, monkeypatch, cache_denied):
    from tortoise.log import EventLog

    monkeypatch.delenv("TEST_RECORD_DB_URI", raising=False)
    assert sdk._pg_record_scope() is None
    subject = sdk.create_entity("subject", "Alice")["node"]["id"]
    append = EventLog.append

    def delete_after_append(log, event):
        position = append(log, event)
        if event["type"] == "DirectEdgeCreated":
            append(log, {**event, "type": "DirectEdgeDeleted"})
        return position

    monkeypatch.setattr(EventLog, "append", delete_after_append)
    with denied() if cache_denied else nullcontext(), pytest.raises(WriteNotLandedError) as error:
        sdk.create_entity("object", "Report", managedBy=subject)
    check_failure(error.value, True)
    assert edges(sdk) == [error.value.edge]
    proj = sdk._get_proj()
    proj.rebuild_all(str(Path(sdk._event_log_path).parent), confirm_destructive=True)
    assert proj.g.ro_query("MATCH ()-[r:managedBy]->() RETURN count(r)").result_set == [[0]]


def edges(sdk):
    events = map(json.loads, Path(sdk._event_log_path).read_text().splitlines())
    return [(e["edge_type"], e["src"], e["tgt"]) for e in events if e["type"] == "DirectEdgeCreated"]


def test_partial_event_error_identifies_only_missing_edge(sdk):
    author = sdk._create_subject("Author")["id"]
    with pytest.raises(WriteNotLandedError) as error:
        sdk.create_entity("event", "Review", eventKind="decision",
                          authoredBy=author, ownedBy="missing")
    [(relation, event, target)] = edges(sdk)
    assert (relation, target) == ("authoredBy", author)
    exc = error.value
    assert exc.edge == ("ownedBy", event, "missing")
    assert (exc.operation, exc.record, exc.record_committed) == ("create_edge", "DirectEdgeCreated", False)
    assert f"'ownedBy' edge '{event}' -> 'missing'" in str(exc)
    assert "may already have committed" in str(exc)
    assert "do NOT blindly re-issue" in str(exc)
    assert "the Point" not in str(exc) and "re-issue it once" not in str(exc)
    assert str(WriteNotLandedError("p", edge=None)) == str(WriteNotLandedError("p"))
    assert "the Point 'p' was not committed" in str(WriteNotLandedError("p"))


@pytest.mark.parametrize("evict_first", [True, False])
def test_restored_owner_cannot_reverse_recorded_ownership(sdk, evict_first):
    owner = sdk._create_subject("Owner")["id"]
    graph = sdk._get_proj().g
    evict = "MATCH (s:Subject {id:$id}) DETACH DELETE s"
    if evict_first:
        graph.query(evict, params={"id": owner})
    child = sdk._create_subject("Child", ownedBy=owner)["id"]
    if not evict_first:
        graph.query(evict, params={"id": owner})
    graph.query("CREATE (:Subject {id:$id, name:'Owner'})", params={"id": owner})
    with pytest.raises(ValueError, match="Circular ownership"):
        sdk.create_entity("subject", "Owner", _server_id=owner, ownedBy=child)
    assert edges(sdk) == [("ownedBy", child, owner)]


def denied():
    return cache_fold_denial_scope(CacheFoldDenial("graph_storage", 200, 150, 100, False, "test"))


def create_colliding_event(sdk, cache_denied):
    sdk.create_entity("object", "Report", _server_id="same")
    target = sdk.create_entity("subject", "Alice")["node"]["id"]
    with denied() if cache_denied else nullcontext():
        sdk.create_entity("event", "Review", eventKind="meeting", _server_id="same",
                          props=dict.fromkeys(RELATIONS, target))
    return target


@pytest.mark.parametrize("cache_denied", [False, True])
def test_jsonl_colliding_event(sdk, cache_denied):
    target = create_colliding_event(sdk, cache_denied)
    proj = sdk._get_proj()

    def live_edges():
        return sorted(proj.g.ro_query(
            "MATCH (s {id:'same'})-[r]->(:Subject {id:$target}) "
            "RETURN labels(s)[0], type(r)", params={"target": target},
        ).result_set)

    expected = [["Event", rel] for rel in sorted(RELATIONS)]
    assert live_edges() == ([] if cache_denied else expected)
    events = map(json.loads, Path(sdk._event_log_path).read_text().splitlines())
    assert sorted([e["source_label"], e["edge_type"]] for e in events
                  if e["type"] == "DirectEdgeCreated") == expected
    proj.rebuild_all(str(Path(sdk._event_log_path).parent), confirm_destructive=True)
    assert live_edges() == expected


@pytest.mark.parametrize("cache_denied", [False, True])
def test_postgres_colliding_event(sdk, worker_store, cache_denied):
    _, drain, cur, tenant = worker_store
    drain()
    target = create_colliding_event(sdk, cache_denied)
    cur.execute(
        "SELECT src_label, src_key, rel_type, tgt_label, tgt_key FROM public.relation "
        "WHERE org_id=%s AND graph_id=%s AND rel_type = ANY(%s)", (*tenant, list(RELATIONS)),
    )
    assert sorted(cur.fetchall()) == [("Event", "same", rel, "Subject", target) for rel in sorted(RELATIONS)]


def test_missing_event_cannot_use_recorded_object(sdk):
    sdk.create_entity("object", "Report", _server_id="same")
    target = sdk.create_entity("subject", "Alice")["node"]["id"]
    with denied(), pytest.raises(WriteNotLandedError) as error:
        sdk._write_entity_relationships("Event", "same", {"managedBy": target})
    assert error.value.edge == ("managedBy", "same", target)
    assert not edges(sdk)


def test_resident_mismatched_source_label(sdk, monkeypatch):
    sdk.create_entity("object", "Report", _server_id="same")
    target = sdk.create_entity("subject", "Alice")["node"]["id"]
    proj = sdk._get_proj()
    record = proj._structural_edge_recorder
    monkeypatch.setattr(proj, "_structural_edge_recorder",
                        lambda edge: record(dict(edge, src_label="Object")))
    with pytest.raises(WriteNotLandedError) as error:
        sdk.create_entity("event", "Review", eventKind="meeting", _server_id="same", managedBy=target)
    assert error.value.edge == ("managedBy", "same", target)
    assert error.value.record_committed


def test_denied_entity_records_all_edges(sdk):
    target = sdk._create_subject("Alice")["id"]
    with denied():
        entity = sdk.create_entity("object", "Report", props=dict.fromkeys(RELATIONS, target))["node"]["id"]
    assert sorted(edges(sdk)) == sorted((rel, entity, target) for rel in RELATIONS)


@pytest.mark.parametrize("cache_denied", [True, False])
def test_edge_record_refusal(sdk, monkeypatch, cache_denied):
    target = sdk._create_subject("Alice")["id"]
    emit = sdk._emit_event

    def refuse_edge(kind, *args, **kwargs):
        return False if kind == "DirectEdgeCreated" else emit(kind, *args, **kwargs)

    monkeypatch.setattr(sdk, "_emit_event", refuse_edge)
    with denied() if cache_denied else nullcontext(), pytest.raises(WriteNotLandedError) as error:
        sdk.create_entity("object", "Report", managedBy=target)
    assert error.value.edge == ("managedBy", error.value.point_id.split("->")[0], target)
    check_failure(error.value, False)
    assert not edges(sdk)


@by_relation
@pytest.mark.parametrize("bad", [[], 123, "", "   "])
def test_invalid_target_refused(sdk, relation, bad):
    with pytest.raises(WriteNotLandedError, match="returned created=False") as error:
        sdk.create_entity("object", "Invalid", _server_id="source", props={relation: bad})
    assert error.value.edge == (relation, "source", bad)
    assert not error.value.record_committed
    journal = Path(sdk._event_log_path)
    assert not journal.exists() or not journal.read_bytes()
    assert not sdk._get_proj().g.ro_query("MATCH (n:Object {name:'Invalid'}) RETURN n").result_set


def test_invalid_target_reports_existing_source_before_any_write(sdk):
    source = sdk.create_entity("object", "Report")["node"]["id"]
    journal = Path(sdk._event_log_path)
    before = journal.read_bytes()
    with pytest.raises(WriteNotLandedError) as error:
        sdk.create_entity("object", "Report", managedBy=123)
    assert error.value.edge == ("managedBy", source, 123)
    assert journal.read_bytes() == before


@pytest.mark.parametrize("label", ["Object", "Subject"])
@pytest.mark.parametrize("bad", [[], "  "])
def test_invalid_owner_leaves_idless_holder_unchanged(sdk, label, bad):
    graph = sdk._get_proj().g
    graph.query(f"CREATE (:{label} {{name:'Legacy'}})")
    journal = Path(sdk._event_log_path)
    before = journal.read_bytes() if journal.exists() else b""
    with pytest.raises(WriteNotLandedError, match="returned created=False"):
        sdk.create_entity(label.lower(), "Legacy", ownedBy=bad)
    assert graph.ro_query(f"MATCH (n:{label}) RETURN properties(n)").result_set == [[{"name": "Legacy"}]]
    assert (journal.read_bytes() if journal.exists() else b"") == before


@pytest.mark.parametrize(("kind", "record"), [("object", "ObjectRegistered"), ("subject", "SubjectAdded")])
def test_denied_edge_failure_preserves_committed_identity(sdk, kind, record):
    with denied(), pytest.raises(WriteNotLandedError) as error:
        sdk.create_entity(kind, "Retry", managedBy="missing")
    events = map(json.loads, Path(sdk._event_log_path).read_text().splitlines())
    [committed] = [e["id"] for e in events if e["type"] == record and e["name"] == "Retry"]
    assert error.value.edge == ("managedBy", committed, "missing")
    assert sdk.create_entity(kind, "Retry")["node"]["id"] == committed


@by_relation
def test_optional_relationship(sdk, relation):
    sdk.create_entity("object", "Report", props={relation: None})
    assert not edges(sdk)


@pytest.fixture
def worker_store(sdk, monkeypatch):
    from tests.test_9078_record_written_by_production_path import (
        RECORD_DB_ENV,
        _app_role_dsn,
        _ensure_record_schema,
        _new_tenant,
        _seed_tenant,
    )
    from tortoise import projection_worker, record_writer

    dsn = os.environ.get(RECORD_DB_ENV)
    if not dsn:
        pytest.skip(f"{RECORD_DB_ENV} required for PostgreSQL projection")
    import psycopg2

    tenant = _new_tenant()
    with closing(psycopg2.connect(dsn)) as admin:
        admin.autocommit = True
        _ensure_record_schema(admin)
        _seed_tenant(admin, tenant)
        sdk._bind_record_tenant(*tenant)
        monkeypatch.setenv(record_writer.RECORD_DSN_ENV, _app_role_dsn(dsn))
        monkeypatch.setenv("TORTOISE_RECORD_SERVE", "record")
        monkeypatch.setenv("TORTOISE_PROJECTION_WORKER", "1")
        worker = projection_worker.ProjectionWorker(max_queue=100)
        monkeypatch.setattr(projection_worker, "worker", lambda: worker)
        resume = Event()
        run = worker._run

        def paused():
            resume.wait()
            run()

        monkeypatch.setattr(worker, "_run", paused)

        def drain(expected_failures=0):
            resume.set()
            assert worker.wait_for_drain(timeout=10)
            assert worker.stats().failures == expected_failures

        with record_writer.use_record_tenant(*tenant), admin.cursor() as cur:
            try:
                yield worker, drain, cur, tenant
            finally:
                resume.set()
                assert worker.stop(timeout=10)


@by_relation
def test_worker_resident_edge(sdk, worker_store, relation, monkeypatch):
    worker, drain, cur, tenant = worker_store
    target = sdk.create_entity("subject", "Alice")["node"]["id"]
    assert worker.stats().submitted == 1
    resume_on_drain(monkeypatch, drain)
    entity = sdk.create_entity("object", "Report", **{relation: target})["node"]["id"]
    assert stored_edges(cur, tenant) == edges(sdk) == [(relation, entity, target)]
    assert worker.stats().submitted == 1


@pytest.mark.parametrize("kind", ["event", "subject"])
def test_worker_source_registered_before_edge(sdk, worker_store, kind):
    worker, drain, cur, tenant = worker_store
    target = sdk.create_entity("subject", "Alice")["node"]["id"]
    drain()
    props = {"eventKind": "meeting"} if kind == "event" else {}
    source = sdk.create_entity(kind, "Review", managedBy=target, **props)["node"]["id"]
    assert stored_edges(cur, tenant) == [("managedBy", source, target)]
    assert worker.stats().submitted == 1


@by_relation
@pytest.mark.parametrize("refuse", ["ObjectRegistered", "SubjectAdded"])
def test_worker_registration_failure(sdk, worker_store, relation, refuse, monkeypatch):
    from tortoise import record_writer

    _, drain, cur, tenant = worker_store
    write = record_writer.write_live_record

    def project(record, **kwargs):
        if record["type"] == refuse:
            return record_writer.RecordWrite(record_writer.RecordWriteOutcome.REFUSED, refusal="write_failed")
        return write(record, **kwargs)

    monkeypatch.setattr(record_writer, "write_live_record", project)
    target = sdk.create_entity("subject", "Alice")["node"]["id"]
    drain(expected_failures=int(refuse == "SubjectAdded"))
    with pytest.raises(WriteNotLandedError) as error:
        sdk.create_entity("object", "Report", **{relation: target})
    if refuse == "ObjectRegistered":
        assert error.value.record == refuse
        assert not edges(sdk)
    check_failure(error.value, True)
    assert not stored_edges(cur, tenant)


def test_concurrent_target_registered_after_edge(sdk, worker_store, monkeypatch):
    _, drain, cur, tenant = worker_store
    visible, release = Event(), Event()
    emit = sdk._emit_event

    def hold_subject(kind, *args, **kwargs):
        if kind == "SubjectAdded":
            visible.set()
            assert release.wait(20)
        return emit(kind, *args, **kwargs)

    monkeypatch.setattr(sdk, "_emit_event", hold_subject)
    drain()
    with ThreadPoolExecutor(max_workers=1) as pool:
        subject = pool.submit(sdk.create_entity, "subject", "Alice", _server_id="alice")
        try:
            assert visible.wait(10)
            with pytest.raises(WriteNotLandedError) as error:
                sdk.create_entity("object", "Report", managedBy="alice")
            check_failure(error.value, True)
        finally:
            release.set()
        assert subject.result()["node"]["id"] == "alice"
    drain()
    kinds = [json.loads(line)["type"] for line in Path(sdk._event_log_path).read_text().splitlines()]
    assert [k for k in kinds if k in ("ObjectRegistered", "DirectEdgeCreated", "SubjectAdded")] == [
        "ObjectRegistered", "DirectEdgeCreated", "SubjectAdded"]
    assert_single_edge_position(sdk, cur, tenant)
    assert not stored_edges(cur, tenant)


def arm_cutover(tenant, monkeypatch):
    from tests.test_9078_record_written_by_production_path import _record_replay_db
    from tests.test_12894_record_cursor_live import _seed_and_arm

    with closing(_record_replay_db()) as app:
        _seed_and_arm(app, *tenant, 1)
    monkeypatch.setenv("TORTOISE_RECORD_ALLOCATE", "1")


@pytest.mark.parametrize("failure", ["refused", "raised", "record_only"])
def test_worker_inline_edge_failure(sdk, worker_store, monkeypatch, failure):
    from tortoise import record_writer

    _, drain, _, tenant = worker_store
    target = sdk.create_entity("subject", "Alice")["node"]["id"]
    drain()
    write = record_writer.write_live_record
    attempts = []

    def refuse_edge(record, **kwargs):
        if record["type"] != "DirectEdgeCreated":
            return write(record, **kwargs)
        attempts.append(kwargs["journal_skipped"])
        if failure == "raised":
            raise RuntimeError("projection failed")
        return record_writer.RecordWrite(record_writer.RecordWriteOutcome.REFUSED, refusal="write_failed")

    monkeypatch.setattr(record_writer, "write_live_record", refuse_edge)
    if failure == "record_only":
        arm_cutover(tenant, monkeypatch)
    with pytest.raises(WriteNotLandedError) as error:
        sdk.create_entity("object", "Report", managedBy=target)
    assert error.value.record == "DirectEdgeCreated"
    assert attempts == [failure == "record_only"] * (1 if failure == "record_only" else 2)
    check_failure(error.value, failure != "record_only")


@pytest.mark.parametrize("kind", ["object", "subject"])
def test_worker_denied_retry(sdk, worker_store, kind):
    _, drain, cur, tenant = worker_store
    with denied(), pytest.raises(WriteNotLandedError) as error:
        sdk.create_entity(kind, "Retry", managedBy="missing")
    committed = error.value.edge[1]
    assert sdk.create_entity(kind, "Retry")["node"]["id"] == committed
    drain()
    cur.execute(
        f"SELECT id FROM public.{kind} WHERE org_id=%s AND graph_id=%s "
        "AND name='Retry' AND superseded_by IS NULL", tenant,
    )
    assert cur.fetchall() == [(committed,)]


@pytest.mark.parametrize("kind", ["object", "subject"])
def test_worker_denied_edge(sdk, worker_store, kind):
    _, drain, cur, tenant = worker_store
    with denied():
        target = sdk.create_entity("subject", "Alice")["node"]["id"]
        entity = sdk.create_entity(kind, "Report", managedBy=target)["node"]["id"]
    drain()
    cur.execute(
        f"SELECT e.id, r.tgt_key FROM public.{kind} e JOIN public.relation r "
        "USING (org_id, graph_id) WHERE org_id=%s AND graph_id=%s AND e.name='Report' "
        "AND e.node_key=r.src_key AND r.rel_type='managedBy'", tenant,
    )
    assert cur.fetchall() == [(entity, target)]


def test_worker_edge_append_failure(sdk, worker_store, monkeypatch):
    from tortoise.log import EventLog

    append = EventLog.append

    def fail_edge(log, event):
        if event["type"] == "DirectEdgeCreated":
            raise OSError("journal unavailable")
        return append(log, event)

    monkeypatch.setattr(EventLog, "append", fail_edge)
    target = sdk.create_entity("subject", "Alice")["node"]["id"]
    with pytest.raises(WriteNotLandedError) as error:
        sdk.create_entity("object", "Report", managedBy=target)
    assert error.value.record == "DirectEdgeCreated"
    check_failure(error.value, False)
    assert not edges(sdk)


def check_failure(exc, appended):
    assert "returned created=False" not in str(exc)
    if appended:
        assert "although a journal line was appended" in exc.detail
    else:
        assert "JSONL journal append" in exc.detail or "the RECORD refused this write" in exc.detail
    assert exc.record_committed is appended
    relation, src, tgt = exc.edge
    assert f"{relation!r} edge {src!r} -> {tgt!r}" in str(exc)
    assert "do NOT blindly re-issue" in str(exc) and "the Point" not in str(exc)


def test_default_edge_record():
    assert WriteNotLandedError("id", edge=("ownedBy", "a", "b")).record == "EdgeAdded"


def test_invalid_event_target(sdk):
    with pytest.raises(WriteNotLandedError, match="returned created=False"):
        sdk.create_entity("event", "Review", eventKind="meeting", props={"managedBy": []})
    assert not Path(sdk._event_log_path).exists() or not Path(sdk._event_log_path).read_bytes()


@pytest.mark.parametrize("target", ["self", "legacy"])
def test_denied_unaddressable_edge(sdk, target):
    sdk._get_proj().g.query("CREATE (:Event {eventId:'legacy'})")
    with denied(), pytest.raises(WriteNotLandedError) as error:
        sdk.create_entity("object", "Self", _server_id="self", managedBy=target)
    assert error.value.edge == ("managedBy", "self", target)
    assert not edges(sdk)


def assert_single_edge_position(sdk, cur, tenant):
    events = map(json.loads, Path(sdk._event_log_path).read_text().splitlines())
    [original] = [seq for seq, event in enumerate(events, 1) if event["type"] == "DirectEdgeCreated"]
    cur.execute(
        "SELECT seq FROM public.journal_event WHERE org_id=%s AND graph_id=%s "
        "AND event_type='DirectEdgeCreated'", tenant,
    )
    assert cur.fetchall() == [(original,)]


def stored_edges(cur, tenant):
    cur.execute(
        "SELECT rel_type, src_key, tgt_key FROM public.relation WHERE org_id=%s AND graph_id=%s "
        "AND rel_type = ANY(%s)", (*tenant, list(RELATIONS)),
    )
    return sorted(cur.fetchall())


def resume_on_drain(monkeypatch, drain):
    from tortoise import projection_worker

    def wait(timeout):
        assert timeout == 5.0
        drain()
        return True

    monkeypatch.setattr(projection_worker, "wait_for_drain", wait)


@by_relation
@pytest.mark.parametrize("denied_target", [False, True])
def test_mixed_worker_edge(sdk, worker_store, monkeypatch, relation, denied_target):
    worker, drain, cur, tenant = worker_store
    with denied() if denied_target else nullcontext():
        target = sdk.create_entity("subject", "Alice")["node"]["id"]
    resume_on_drain(monkeypatch, drain)
    with nullcontext() if denied_target else denied():
        entity = sdk.create_entity("object", "Report", **{relation: target})["node"]["id"]
    assert worker.stats().submitted == (0 if denied_target else 1)
    assert stored_edges(cur, tenant) == edges(sdk) == [(relation, entity, target)]


def test_retry_projects_once_at_original_position(sdk, worker_store, monkeypatch):
    from tortoise import projection_worker

    _, drain, cur, tenant = worker_store
    target = sdk.create_entity("subject", "Alice")["node"]["id"]
    waits = []

    def wait(timeout):
        waits.append(timeout)
        if len(waits) == 1:
            return False
        drain()
        return True

    monkeypatch.setattr(projection_worker, "wait_for_drain", wait)
    entity = sdk.create_entity("object", "Report", ownedBy=target)["node"]["id"]
    assert waits == [5.0, 5.0]
    assert_single_edge_position(sdk, cur, tenant)
    assert stored_edges(cur, tenant) == edges(sdk) == [("ownedBy", entity, target)]


def test_paused_worker_missing_target(sdk, worker_store, monkeypatch):
    from tortoise import projection_worker

    worker, _, cur, tenant = worker_store
    target = sdk.create_entity("subject", "Alice")["node"]["id"]
    monkeypatch.setattr(projection_worker, "wait_for_drain", lambda timeout: False)
    with pytest.raises(WriteNotLandedError) as error:
        sdk.create_entity("object", "Report", managedBy=target)
    check_failure(error.value, True)
    assert not stored_edges(cur, tenant)
    assert worker.stats().submitted == 1
    assert len(edges(sdk)) == 1


def test_denied_event_inline(sdk, worker_store):
    worker, _, cur, tenant = worker_store
    with denied():
        target = sdk.create_entity("subject", "Alice")["node"]["id"]
        event = sdk.create_entity("event", "Review", eventKind="meeting",
                                  props=dict.fromkeys(RELATIONS, target))["node"]["id"]
    assert stored_edges(cur, tenant) == sorted((r, event, target) for r in RELATIONS)
    assert worker.stats().submitted == 0


@pytest.mark.parametrize("refuse", ["EventRecorded", "ObjectRegistered", "DirectEdgeCreated", "zero_rows"])
def test_denied_inline_refusal(sdk, worker_store, monkeypatch, refuse):
    from tortoise import record_writer

    write = record_writer.write_live_record

    def project(record, **kwargs):
        if record["type"] == refuse:
            return record_writer.RecordWrite(record_writer.RecordWriteOutcome.REFUSED, refusal="write_failed")
        if refuse == "zero_rows" and record["type"] == "DirectEdgeCreated":
            return write(dict(record, target_label="Object"), **kwargs)
        return write(record, **kwargs)

    with denied():
        target = sdk.create_entity("subject", "Alice")["node"]["id"]
        monkeypatch.setattr(record_writer, "write_live_record", project)
        if refuse in ("EventRecorded", "ObjectRegistered"):
            with pytest.raises(WriteNotLandedError) as error:
                if refuse == "EventRecorded":
                    sdk.create_entity("event", "Review", eventKind="meeting", managedBy=target)
                else:
                    sdk.create_entity("object", "Review", managedBy=target)
            assert error.value.record == refuse
            check_failure(error.value, True)
            assert not edges(sdk)
        else:
            with pytest.raises(WriteNotLandedError) as error:
                sdk.create_entity("object", "Report", managedBy=target)
            check_failure(error.value, True)
            assert len(edges(sdk)) == 1


@pytest.mark.parametrize("resident", [False, True])
@pytest.mark.parametrize("fault", ["refused_after_insert", "wrong_label", "cutover_zero_rows"])
def test_inline_requires_both_result_and_typed_row(sdk, worker_store, monkeypatch, resident, fault):
    from tortoise import record_writer

    _, _, cur, tenant = worker_store
    monkeypatch.setenv("TORTOISE_PROJECTION_WORKER", "0")
    target = sdk.create_entity("subject", "Alice")["node"]["id"]
    if not resident:
        sdk._get_proj().g.query("MATCH (s:Subject {id:$id}) DETACH DELETE s", params={"id": target})
    if fault == "wrong_label":
        # A different typed node can legitimately share the target key.
        assert sdk._emit_event("ObjectRegistered", id=target, name="Twin", object_kind="other")
    write = record_writer.write_live_record

    def project(record, **kwargs):
        if record["type"] != "DirectEdgeCreated":
            return write(record, **kwargs)
        if fault == "refused_after_insert":
            write(record, **kwargs)
            return record_writer.RecordWrite(record_writer.RecordWriteOutcome.REFUSED, refusal="write_failed")
        return write(dict(record, target_label="Object"), **kwargs)

    monkeypatch.setattr(record_writer, "write_live_record", project)
    if fault == "cutover_zero_rows":
        arm_cutover(tenant, monkeypatch)
    with pytest.raises(WriteNotLandedError) as error:
        sdk.create_entity("object", "Report", managedBy=target)
    check_failure(error.value, fault != "cutover_zero_rows")
    if not resident:
        assert sdk._has_skipped_cache_writes()
    if fault != "cutover_zero_rows":
        assert stored_edges(cur, tenant) == edges(sdk) == [error.value.edge]
    if fault == "wrong_label":
        cur.execute("SELECT tgt_label FROM public.relation WHERE org_id=%s AND graph_id=%s "
                    "AND rel_type='managedBy'", tenant)
        assert cur.fetchall() == [("Object",)]


# ── R11 unified typed-endpoint regressions (F1-F4) ─────────────────────────


def _evict_subject(sdk, subject_id):
    sdk._get_proj().g.query(
        "MATCH (s:Subject {id:$id}) DETACH DELETE s", params={"id": subject_id},
    )


def _create_same_id_object_and_evicted_subject(sdk, entity_id="bob"):
    sdk.create_entity("object", "Bob Object", _server_id=entity_id)
    sdk.create_entity("subject", "Bob Subject", _server_id=entity_id, subjectKind="naturalPerson")
    _evict_subject(sdk, entity_id)


@by_relation
@pytest.mark.parametrize("cache_denied", [True, False])
def test_evicted_subject_with_cached_same_id_object_jsonl(sdk, relation, cache_denied):
    _create_same_id_object_and_evicted_subject(sdk, "bob")
    with denied() if cache_denied else nullcontext():
        ev_id = sdk.create_entity(
            "event", "Review", eventKind="meeting", **{relation: "bob"},
        )["node"]["id"]
    recorded = [
        (e["source_label"], e["src"], e["edge_type"], e["target_label"], e["tgt"])
        for e in map(json.loads, Path(sdk._event_log_path).read_text().splitlines())
        if e["type"] == "DirectEdgeCreated"
    ]
    assert recorded == [("Event", ev_id, relation, "Subject", "bob")]
    proj = sdk._get_proj()
    proj.rebuild_all(str(Path(sdk._event_log_path).parent), confirm_destructive=True)
    assert proj.g.ro_query(
        f"MATCH (:Event {{id:$ev}})-[r:{relation}]->(t) RETURN labels(t)[0], t.id",
        params={"ev": ev_id},
    ).result_set == [["Subject", "bob"]]
    assert proj.g.ro_query(
        f"MATCH (:Event {{id:$ev}})-[r:{relation}]->(:Object {{id:'bob'}}) RETURN count(r)",
        params={"ev": ev_id},
    ).result_set == [[0]]


@by_relation
def test_evicted_subject_with_cached_same_id_object_postgres(sdk, worker_store, relation):
    _, drain, cur, tenant = worker_store
    _create_same_id_object_and_evicted_subject(sdk, "bob")
    drain()
    with denied():
        ev_id = sdk.create_entity(
            "event", "Review", eventKind="meeting", **{relation: "bob"},
        )["node"]["id"]
    cur.execute(
        "SELECT src_label, src_key, rel_type, tgt_label, tgt_key FROM public.relation "
        "WHERE org_id=%s AND graph_id=%s AND rel_type=%s",
        (*tenant, relation),
    )
    assert cur.fetchall() == [("Event", ev_id, relation, "Subject", "bob")]


@by_relation
def test_resident_target_label_disambiguates_same_id_point_and_object(sdk, relation):
    proj = sdk._get_proj()
    proj.g.query("CREATE (:Point {id:'bob', content:'Bob claim', status:'live'})")
    sdk.create_entity("object", "Bob Object", _server_id="bob")
    sdk.create_entity("subject", "Bob Subject", _server_id="bob", subjectKind="naturalPerson")
    ev_id = sdk.create_entity(
        "event", "Review", eventKind="meeting", **{relation: "bob"},
    )["node"]["id"]
    assert proj.g.ro_query(
        f"MATCH (:Event {{id:$ev}})-[r:{relation}]->(t) RETURN labels(t)[0], t.id",
        params={"ev": ev_id},
    ).result_set == [["Subject", "bob"]]
    proj.rebuild_all(str(Path(sdk._event_log_path).parent), confirm_destructive=True)
    assert proj.g.ro_query(
        f"MATCH (:Event {{id:$ev}})-[r:{relation}]->(t) RETURN labels(t)[0], t.id",
        params={"ev": ev_id},
    ).result_set == [["Subject", "bob"]]


@by_relation
def test_create_entity_refuses_non_subject_target_when_subject_absent(sdk, relation):
    sdk.create_entity("object", "Bob Object", _server_id="bob")
    with pytest.raises(WriteNotLandedError) as error:
        sdk.create_entity("event", "Review", eventKind="meeting", **{relation: "bob"})
    assert error.value.edge[0] == relation and error.value.edge[2] == "bob"
    assert not edges(sdk)


def _substitute_descriptor(edge, mutation, alt_target, alt_event):
    if mutation == "target":
        return dict(edge, tgt=alt_target)
    if mutation == "target_label":
        return dict(edge, tgt_label="Object")
    if mutation == "predicate":
        return dict(edge, edge_type="ownedBy")
    if mutation == "source":
        return dict(edge, src=alt_event)
    raise AssertionError(mutation)


@pytest.mark.parametrize("mutation", ["target", "target_label", "predicate", "source"])
def test_resident_confirmation_rejects_substituted_descriptor_jsonl(sdk, monkeypatch, mutation):
    alice = sdk.create_entity("subject", "Alice")["node"]["id"]
    mallory = sdk.create_entity("subject", "Mallory")["node"]["id"]
    sdk.create_entity("object", "Alice Twin", _server_id=alice)
    other_ev = sdk.create_entity("event", "Other", eventKind="meeting", _server_id="other-ev")["node"]["id"]
    proj = sdk._get_proj()
    record = proj._structural_edge_recorder
    monkeypatch.setattr(
        proj, "_structural_edge_recorder",
        lambda edge: record(_substitute_descriptor(edge, mutation, mallory, other_ev)),
    )
    with pytest.raises(WriteNotLandedError) as error:
        sdk.create_entity("event", "Review", eventKind="meeting", _server_id="ev-main", managedBy=alice)
    assert error.value.edge == ("managedBy", "ev-main", alice)
    assert error.value.record_committed is True


@pytest.mark.parametrize("mutation", ["target", "target_label", "predicate", "source"])
def test_resident_confirmation_rejects_substituted_descriptor_postgres(
    sdk, worker_store, monkeypatch, mutation,
):
    _, drain, _, _ = worker_store
    alice = sdk.create_entity("subject", "Alice")["node"]["id"]
    mallory = sdk.create_entity("subject", "Mallory")["node"]["id"]
    sdk.create_entity("object", "Alice Twin", _server_id=alice)
    other_ev = sdk.create_entity("event", "Other", eventKind="meeting", _server_id="other-ev")["node"]["id"]
    drain()
    proj = sdk._get_proj()
    record = proj._structural_edge_recorder
    monkeypatch.setattr(
        proj, "_structural_edge_recorder",
        lambda edge: record(_substitute_descriptor(edge, mutation, mallory, other_ev)),
    )
    with pytest.raises(WriteNotLandedError) as error:
        sdk.create_entity("event", "Review", eventKind="meeting", _server_id="ev-main", managedBy=alice)
    assert error.value.edge == ("managedBy", "ev-main", alice)
    assert error.value.record_committed is True


@pytest.mark.parametrize("cache_denied", [False, True])
def test_cross_label_shared_id_non_cycle_jsonl(sdk, cache_denied):
    sdk.create_entity("subject", "Bob", _server_id="bob", subjectKind="naturalPerson")
    sdk.create_entity("object", "Project", _server_id="project")
    assert sdk.link_entities("ownedBy", "bob", "project")["created"] is True
    with denied() if cache_denied else nullcontext():
        ev = sdk.create_entity(
            "event", "Project Review", eventKind="meeting", _server_id="project", ownedBy="bob",
        )["node"]["id"]
    assert ev == "project"
    with denied() if cache_denied else nullcontext(), pytest.raises(ValueError, match="Circular ownership"):
        sdk.link_entities("ownedBy", "project", "bob")
    sdk.create_entity("object", "Mid Obj", _server_id="mid")
    sdk.create_entity("event", "Mid Ev", eventKind="meeting", _server_id="mid")
    sdk.create_entity("event", "Project 2", eventKind="meeting", _server_id="project2")
    assert sdk.link_entities("ownedBy", "bob", "mid")["created"] is True
    # Seed the legacy Event->Event edge directly so the test exercises typed cycle traversal.
    sdk._get_proj().g.query(
        "MATCH (a:Event {id:'mid'}), (b:Event {id:'project2'}) MERGE (a)-[:ownedBy]->(b)",
    )
    assert sdk._emit_event(
        "DirectEdgeCreated",
        id="mid->project2:ownedBy",
        src="mid",
        tgt="project2",
        edge_type="ownedBy",
        source_label="Event",
        target_label="Event",
    ) is True
    with denied() if cache_denied else nullcontext():
        assert sdk._create_structural_edge_with_denial(
            "project2", "bob", "ownedBy", source_label="Event", target_label="Subject",
            require_confirmation=True,
        ) is True
    proj = sdk._get_proj()
    proj.rebuild_all(str(Path(sdk._event_log_path).parent), confirm_destructive=True)
    rebuilt = sorted(proj.g.ro_query(
        "MATCH (s)-[:ownedBy]->(t) RETURN labels(s)[0], s.id, labels(t)[0], t.id",
    ).result_set)
    assert ["Subject", "bob", "Object", "project"] in rebuilt
    assert ["Event", "project", "Subject", "bob"] in rebuilt
    assert ["Event", "project2", "Subject", "bob"] in rebuilt


@pytest.mark.parametrize("cache_denied", [False, True])
def test_cross_label_shared_id_non_cycle_postgres(sdk, worker_store, cache_denied):
    _, drain, cur, tenant = worker_store
    sdk.create_entity("subject", "Bob", _server_id="bob", subjectKind="naturalPerson")
    sdk.create_entity("object", "Project", _server_id="project")
    assert sdk.link_entities("ownedBy", "bob", "project")["created"] is True
    drain()
    with denied() if cache_denied else nullcontext():
        ev = sdk.create_entity(
            "event", "Project Review", eventKind="meeting", _server_id="project", ownedBy="bob",
        )["node"]["id"]
    assert ev == "project"
    drain()
    with denied() if cache_denied else nullcontext(), pytest.raises(ValueError, match="Circular ownership"):
        sdk.link_entities("ownedBy", "project", "bob")
    cur.execute(
        "SELECT src_label, src_key, tgt_label, tgt_key FROM public.relation "
        "WHERE org_id=%s AND graph_id=%s AND rel_type='ownedBy'",
        tenant,
    )
    rows = sorted(cur.fetchall())
    assert ("Subject", "bob", "Object", "project") in rows
    assert ("Event", "project", "Subject", "bob") in rows


def test_reentrant_recorder_callback_not_filtered_by_outer_event_scope(sdk, monkeypatch):
    alice = sdk.create_entity("subject", "Alice")["node"]["id"]
    left = sdk.create_entity("object", "Left")["node"]["id"]
    right = sdk.create_entity("object", "Right")["node"]["id"]
    sdk.create_entity("object", "Twin", _server_id="same")
    proj = sdk._get_proj()
    record = proj._structural_edge_recorder
    entered = False
    nested_results = []

    def reentrant(edge):
        nonlocal entered
        if not entered:
            entered = True
            nested_results.append(proj.create_edge(left, right, "related"))
        return record(edge)

    monkeypatch.setattr(proj, "_structural_edge_recorder", reentrant)
    sdk.create_entity("event", "Review", eventKind="meeting", _server_id="same", managedBy=alice)
    assert nested_results == [True]
    assert proj.g.ro_query(
        "MATCH (:Object {id:$left})-[r:related]->(:Object {id:$right}) RETURN count(r)",
        params={"left": left, "right": right},
    ).result_set == [[1]]
    assert proj.g.ro_query(
        "MATCH (:Event {id:'same'})-[r:managedBy]->(:Subject {id:$alice}) RETURN count(r)",
        params={"alice": alice},
    ).result_set == [[1]]
    proj.rebuild_all(str(Path(sdk._event_log_path).parent), confirm_destructive=True)
    assert proj.g.ro_query(
        "MATCH (:Object {id:$left})-[r:related]->(:Object {id:$right}) RETURN count(r)",
        params={"left": left, "right": right},
    ).result_set == [[1]]
    assert proj.g.ro_query(
        "MATCH (:Event {id:'same'})-[r:managedBy]->(:Subject {id:$alice}) RETURN count(r)",
        params={"alice": alice},
    ).result_set == [[1]]
