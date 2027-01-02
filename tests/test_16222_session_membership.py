"""Session detail after recovery, including a statement reused across captures."""
import asyncio
import json
import os
from contextlib import closing

import pytest

from tortoise import extractor_v2, hosted_api, record_writer
from tortoise.sdk import TortoiseSDK

pytestmark = pytest.mark.record_postgres

FACT = "The museum opens on Tuesdays at noon."


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    monkeypatch.delenv("TORTOISE_SESSION_EXTRACTOR", raising=False)
    monkeypatch.delenv("TORTOISE_DOCUMENT_FINGERPRINT", raising=False)


def _sdk(root, tag, *, journal=None):
    folder = root / tag
    folder.mkdir()
    return TortoiseSDK(str(folder / "graph.db"), event_log_path=str((journal or folder) / "events.jsonl"),
                       _skip_embed_warmup=True)


def _capture(sdk, monkeypatch, sid, route, pid=None, *, success=True, fingerprint=False, fact=FACT, reply="Understood.", witness=None):
    point = dict(content=fact, pointKind="statement", confidence=0.8, c_cal=0.8,
                 id=pid or "pt_local", quote=fact, about_entities=[], reason="NEW",
                 source_ref="session.md", status="live")
    prior = dict(point_id=pid, reason="identical", overlap=1.0, content=fact,
                 session_ref=sid, about_entities=[])
    result = dict(payload=dict(entities=[], events=[], operators=[],
                               points=[point] if route == "new" else []),
                  noops=[prior] if route == "noop" else [],
                  merges=[prior] if route == "merge" else [],
                  minted_kinds=[], supersessions=[], chain_notes=[], link_before_create=[],
                  story_arc="", errors=[], warnings=[], stats={}, search={}, consolidation=witness)
    monkeypatch.setattr(extractor_v2, "extract_session_v2", lambda *a, **kw: result)
    receipt = sdk._capture_session([{"role": "user", "content": fact},
                                    {"role": "assistant", "content": reply}],
                                   session_id=sid, document_fingerprint=fingerprint or route == "fingerprint")
    assert receipt["ok"] is success, receipt
    return receipt


def _listing(sdk, sid):
    data = sdk._get_session(sid)
    assert data and data["id"] == sid
    return (sorted((p["id"], p["content"]) for p in data["extracted_points"]),
            data["extracted"], data["turns"], data["turn_points"])


def _hosted(sdk):
    from tests.test_commit_supersession_parity import (
        NEW_PT_CONTENT,
        OLD_PT_CONTENT,
        SESSION_ID,
        _commit_payload_and_plan,
        _pt_id,
    )
    payload, plan = _commit_payload_and_plan(_pt_id(OLD_PT_CONTENT), _pt_id(NEW_PT_CONTENT))
    payload.supersessions.clear()
    payload.summary = ""
    hosted_api._execute_commit_writes(sdk, payload, plan)
    return SESSION_ID, [(_pt_id(NEW_PT_CONTENT), NEW_PT_CONTENT)]


def _members(proj, sid):
    rows = proj.g.query(
        "MATCH (:Session {id:$sid})-[:CONTAINS]->(p:Point) RETURN p.id, p.content",
        params={"sid": sid}).result_set
    return sorted((pid, text) for pid, text in rows)


def _assert_capture_event(sdk, pid, event_id):
    rows = sdk._get_proj().g.query(
        "MATCH (p:Point {id:$pid}), (e:Event {eventId:$eid}) "
        "WHERE p.eventId = e.eventId RETURN e.eventKind",
        params={"pid": pid, "eid": event_id}).result_set
    assert [r[0] for r in rows] == ["sessionCaptured"]


def _restore(sdk, path):
    sdk._get_proj().rebuild_all(str(path), confirm_destructive=True)


def test_all_capture_paths_recover_the_same_ids_and_text(tmp_path, monkeypatch):
    with closing(_sdk(tmp_path, "live")) as live:
        _capture(live, monkeypatch, "first", "new", fingerprint=True)
        [(pid, text)] = _listing(live, "first")[0]
        assert text == FACT
        for route in ("noop", "merge", "empty", "fingerprint"):
            _capture(live, monkeypatch, route, route, pid)
        cases = ("first", "noop", "merge", "empty", "fingerprint")
        before = {sid: _listing(live, sid) for sid in cases}
        for sid, (facts, count, turns, _) in before.items():
            assert facts == ([] if sid == "empty" else [(pid, FACT)]), sid
            assert count == len(facts) and turns == 2
        _restore(live, tmp_path / "live")
        assert {sid: _listing(live, sid) for sid in cases} == before
    with closing(_sdk(tmp_path, "fresh")) as fresh:
        _restore(fresh, tmp_path / "live")
        assert {sid: _listing(fresh, sid) for sid in cases} == before


def test_commit_without_existing_session(tmp_path):
    with closing(_sdk(tmp_path, "commit")) as sdk:
        sid, expected = _hosted(sdk)
        assert _members(sdk._get_proj(), sid) == expected
    with closing(_sdk(tmp_path, "fresh")) as fresh:
        _restore(fresh, tmp_path / "commit")
        assert _members(fresh._get_proj(), sid) == expected


def _delete(sdk, sid, monkeypatch, org):
    async def connected(org):
        return sdk

    monkeypatch.setattr(hosted_api, "_data_sdk_offloaded", connected)
    monkeypatch.setattr(hosted_api, "_reconcile_capture_receipts", lambda *a: [])
    ans = asyncio.run(hosted_api.delete_session(sid, org=org))
    assert ans["deleted"] and sdk._get_session(sid) is None


def test_document_claim_does_not_join_a_session_with_matching_id(tmp_path, monkeypatch):
    with closing(_sdk(tmp_path, "live")) as live:
        _capture(live, monkeypatch, "first", "empty")
        _capture(live, monkeypatch, "other", "new")
        rows, meta = live._extract_session_v2(
            [{"role": "user", "content": FACT}], "first", "2026-08-20T00:00:00+00:00",
            extract_mode="document", source_url="https://example.org/hours")
        assert rows and not meta["errors"]
        assert not _listing(live, "first")[0]
    with closing(_sdk(tmp_path, "cold")) as cold:
        _restore(cold, tmp_path / "live")
        assert not _listing(cold, "first")[0]


def test_legacy_duplicate_is_not_recreated(tmp_path, monkeypatch):
    class Repeated:
        version = "duplicate-test"

        def run(self, transcript, source_id, api):
            for _ in range(2):
                api.add_point(FACT, {"source": source_id})

    monkeypatch.setenv("TORTOISE_SESSION_EXTRACTOR", "m2")
    monkeypatch.setattr("tortoise.sdk._build_session_llm_extractor", Repeated)
    with closing(_sdk(tmp_path, "live")) as live:
        result = live._capture_session([{"role": "user", "content": FACT}], session_id="dup")
        assert result["ok"], result
        expected = _listing(live, "dup")
        assert len(expected[0]) == 1
    with closing(_sdk(tmp_path, "cold")) as cold:
        _restore(cold, tmp_path / "live")
        assert _listing(cold, "dup") == expected
        rows = cold._get_proj().g.query("MATCH (p:Point {content:$text}) RETURN p.id",
                                        params={"text": FACT}).result_set
        assert [r[0] for r in rows] == [expected[0][0][0]]


@pytest.mark.parametrize("removed, remaining", [("second", "first"), ("first", "second")])
def test_shared_statement_outlives_either_session(tmp_path, monkeypatch, removed, remaining):
    with closing(_sdk(tmp_path, "before")) as live:
        _capture(live, monkeypatch, "first", "new")
        before = _listing(live, "first")
        [(pid, _)] = before[0]
        event_id = live.get_entity(pid)["eventId"]
        _capture(live, monkeypatch, "second", "merge", pid)
    with closing(_sdk(tmp_path, "restored")) as sdk:
        _restore(sdk, tmp_path / "before")
        assert _listing(sdk, "second")[0] == before[0]

        _delete(sdk, removed, monkeypatch, {"org_id": "isolated"})
        assert _listing(sdk, remaining)[0] == before[0]
        if remaining == "first":
            _assert_capture_event(sdk, pid, event_id)
        _delete(sdk, remaining, monkeypatch, {"org_id": "isolated"})
        assert not sdk.get_entity(pid)


@pytest.mark.parametrize("failure", ["refuse", "raise"])
def test_failed_append_does_not_claim_a_durable_merge(tmp_path, monkeypatch, failure):
    from tortoise.near_dup_merge import apply_merge_union

    with closing(_sdk(tmp_path, "live")) as sdk:
        _capture(sdk, monkeypatch, "first", "new")
        [(pid, _)] = _listing(sdk, "first")[0]
        _capture(sdk, monkeypatch, "second", "empty")
        emit = sdk._emit_event

        def broken(kind, *a, **kw):
            if kind == "EntityLinked" and kw.get("edge_type") == "CONTAINS":
                if failure == "raise":
                    raise OSError("unavailable journal")
                return False
            return emit(kind, *a, **kw)

        def merge(session):
            return apply_merge_union(sdk._get_proj(), {"point_id": pid},
                                     session_id=session, sdk=sdk)

        monkeypatch.setattr(sdk, "_emit_event", broken)
        result = merge("second")
        assert result["contained"] == 0 and result["warnings"]
        assert not _listing(sdk, "second")[0]
        # A live-only edge left by an older client still needs a durable retry.
        sdk._get_proj().g.query(
            "MATCH (s:Session {id:'second'}), (p:Point {id:$pid}) MERGE (s)-[:CONTAINS]->(p)",
            params={"pid": pid})
        assert _listing(sdk, "second")[0] == [(pid, FACT)]
        again = merge("second")
        assert again["contained"] == 0 and again["warnings"]
        monkeypatch.setattr(sdk, "_emit_event", emit)
        assert merge("absent")["contained"] == 0
        assert merge("second")["contained"] == 1
        assert merge("second")["contained"] == 1
        _capture(sdk, monkeypatch, "absent", "empty")
    with closing(_sdk(tmp_path, "cold")) as cold:
        _restore(cold, tmp_path / "live")
        assert _listing(cold, "second")[0] == [(pid, FACT)]
        assert not _listing(cold, "absent")[0]


@pytest.mark.parametrize("route", ["new", "noop", "merge", "fingerprint"])
def test_capture_retries_unrecorded_membership(tmp_path, monkeypatch, route):
    with closing(_sdk(tmp_path, "live")) as sdk:
        if route != "new":
            _capture(sdk, monkeypatch, "first", "new", fingerprint=route == "fingerprint")
        emit = sdk._emit_event

        def refuse(kind, *args, **kwargs):
            if kind == "EntityLinked" and kwargs.get("edge_type") == "CONTAINS":
                return False
            return emit(kind, *args, **kwargs)

        def source_count():
            return sdk._get_proj().g.ro_query(
                "MATCH (:Point {id:'pt_local'})-[:extractedFrom]->(s:Source {url:'session:second'}) "
                "RETURN count(s)").result_set[0][0]

        monkeypatch.setattr(sdk, "_emit_event", refuse)
        failed = _capture(sdk, monkeypatch, "second", route, "pt_local", success=False)
        assert failed["errors"] and failed["extracted"] == 0
        if route == "fingerprint":
            assert source_count() == 0
        assert not _listing(sdk, "second")[0]
        monkeypatch.setattr(sdk, "_emit_event", emit)
        retry = _capture(sdk, monkeypatch, "second", route, "pt_local")
        assert retry["extracted"] == 1
        if route == "fingerprint":
            assert source_count() == 1
        assert _listing(sdk, "second")[0] == [("pt_local", FACT)]
    with closing(_sdk(tmp_path, "cold")) as cold:
        _restore(cold, tmp_path / "live")
        assert _listing(cold, "second")[0] == [("pt_local", FACT)]


def test_partial_legacy_capture(tmp_path, monkeypatch):
    from tests.test_capture_session import _PartialFailingSessionExtractor

    monkeypatch.setenv("TORTOISE_SESSION_EXTRACTOR", "m2")
    monkeypatch.setattr("tortoise.sdk._build_session_llm_extractor",
                        lambda: _PartialFailingSessionExtractor())
    with closing(_sdk(tmp_path, "live")) as live:
        result = live._capture_session([{"role": "user", "content": "We decided to ship."}],
                                       session_id="partial")
        assert not result["ok"]
        expected = _listing(live, "partial")
        assert len(expected[0]) == 1
    with closing(_sdk(tmp_path, "cold")) as cold:
        _restore(cold, tmp_path / "live")
        assert _listing(cold, "partial") == expected


@pytest.mark.parametrize("prior_capture", [False, True])
def test_scoped_postgres_journal_and_table_restore(tmp_path, monkeypatch, prior_capture):
    from tests.test_9078_record_written_by_production_path import (
        RECORD_DB_ENV,
        _app_role_dsn,
        _ensure_record_schema,
        _new_tenant,
        _seed_tenant,
    )
    from tests.test_commit_supersession_parity import SESSION_ID
    from tortoise import cache_projection, record_restore
    from tortoise.sdk import _current_actor_user_id

    dsn = os.environ.get(RECORD_DB_ENV)
    if not dsn:
        pytest.skip("requires isolated record Postgres")
    db = pytest.importorskip("psycopg2")
    tenant, unrelated = _new_tenant(), _new_tenant()
    with closing(db.connect(dsn)) as admin:
        admin.autocommit = True
        _ensure_record_schema(admin)
        for pair in (tenant, unrelated):
            _seed_tenant(admin, pair)
        monkeypatch.setenv(record_writer.RECORD_DSN_ENV, _app_role_dsn(dsn))
        monkeypatch.setenv("TORTOISE_RECORD_SERVE", "record")
        with record_writer.use_record_tenant(*tenant), closing(_sdk(tmp_path, "live")) as live:
            _capture(live, monkeypatch, "first", "new")
            before = _listing(live, "first")
            [(pid, _)] = before[0]
            _capture(live, monkeypatch, "second", "merge", pid, reply="Thanks for confirming.")
            other = _listing(live, "second")
            assert other[0] == [(pid, FACT)]
            _capture(live, monkeypatch, "empty", "empty")
            token = _current_actor_user_id.set("alice")
            try:
                if prior_capture:
                    _capture(live, monkeypatch, SESSION_ID, "empty")
                    original = _metadata(live, SESSION_ID)
                _current_actor_user_id.set("bob")
                hosted, expected = _hosted(live)
            finally:
                _current_actor_user_id.reset(token)
            if not prior_capture:
                original = _metadata(live, hosted)
            created, creator = original
            assert created and creator == ("alice" if prior_capture else "bob")
            assert _metadata(live, hosted) == original
            assert _members(live._get_proj(), hosted) == expected
            for labels in ({"source_label": "Session"}, {"target_label": "Point"},
                           {"source_label": "Session", "target_label": "Subject"},
                           {"source_label": "Object", "target_label": "Point"}):
                assert live._emit_event("EntityLinked", id="empty", source_id="empty",
                                        target_id=pid, edge_type="CONTAINS", **labels)
            event_id = live.get_entity(pid)["eventId"]
        for step, sessions in enumerate((["first", "second"], ["first"])):
            with admin.cursor() as cur:
                for scope, wanted in [(unrelated, []), (tenant, sessions)]:
                    cur.execute("SELECT src_key FROM public.relation WHERE org_id=%s AND graph_id=%s "
                                "AND rel_type='CONTAINS' AND tgt_key=%s ORDER BY src_key", (*scope, pid))
                    assert [row[0] for row in cur.fetchall()] == wanted
                cur.execute("SELECT event_type, payload, recorded_at FROM public.journal_event "
                            "WHERE org_id=%s AND graph_id=%s ORDER BY seq", tenant)
                events = [dict(data, type=kind, ts=stamp.isoformat()) for kind, data, stamp in cur]
            journal = tmp_path / f"scoped-{step}"
            journal.mkdir()
            (journal / "events.jsonl").write_text("".join(json.dumps(ev) + "\n" for ev in events))
            with closing(db.connect(_app_role_dsn(dsn))) as app:
                view = cache_projection.read_record_view(app, org_id=tenant[0], graph_id=tenant[1])
            with record_writer.use_record_tenant(*tenant):
                for mode in ("journal", "tables"):
                    # Resume the tenant's journal position on the restored cache.
                    with closing(_sdk(tmp_path, f"{mode}-{step}", journal=tmp_path / "live")) as cold:
                        if mode == "journal":
                            _restore(cold, journal)
                        else:
                            proj = cold._get_proj()
                            record_restore.restore_from_record_view(
                                view, org_id=tenant[0], graph_id=tenant[1],
                                cache_graph=proj.g.name, project=proj)
                        assert _listing(cold, "first") == before, mode
                        _assert_capture_event(cold, pid, event_id)
                        if step:
                            assert cold._get_session("second") is None, mode
                        else:
                            assert _listing(cold, "second") == other, mode
                        assert not _listing(cold, "empty")[0], mode
                        assert _members(cold._get_proj(), hosted) == expected, mode
                        assert _metadata(cold, hosted) == original, mode
                        assert _sources(cold, pid) == [f"session:{sid}" for sid in sessions], mode
                        if not step and mode == "tables":
                            _delete(cold, "second", monkeypatch,
                                    {"org_id": tenant[0], "graph_id": tenant[1]})
                            assert _listing(cold, "first") == before


@pytest.mark.parametrize("engine", ["rebuild", "rebuild_all", "recover_from_log", "backup"])
def test_deleted_endpoints_cannot_donate_old_membership(tmp_path, engine):
    from tortoise.log import EventLog

    def recorded(sid, version):
        return dict(type="SessionRecorded", id=sid, turn_count=version, is_episodic=True)

    def point(pid):
        return dict(type="PointAdded", point=dict(id=pid, content=pid, pointKind="statement"))

    def link(sid, pid):
        return dict(type="EntityLinked", source_label="Session", target_label="Point",
                    id=sid, source_id=sid, target_id=pid, edge_type="CONTAINS")

    deleted = dict(type="SessionDeleted", id="new-session", event_id="delete-session")
    events = [
        recorded("stable", 0), recorded("new-session", 0),
        link("stable", "future"), point("future"),
        point("old-claim"), dict(point("replaced"), contains_session="stable"), point("new-claim"),
        link("new-session", "old-claim"), link("stable", "replaced"),
        deleted, recorded("new-session", 1), link("new-session", "new-claim"), deleted,
        dict(type="EntityMutated", id="replaced", op="delete", label="Point"),
        link("stable", "replaced"), point("replaced"),
        link("new-session", "replaced"), link("stable", "new-claim"),
        dict(type="PointAdded", point=dict(id="unrelated", content="other",
                                           contains_session="stable")),
        dict(link("stable", "old-claim"), target_label="Object"),
    ]
    path = tmp_path / "events.jsonl"
    path.write_text("".join(json.dumps(ev) + "\n" for ev in events))
    if engine == "backup":
        from tortoise.backup import restore
        from tortoise.projection import FalkorProjection

        # No adjacent log for automatic recovery to mask a broken backup fold.
        (tmp_path / "manifest.json").write_text(json.dumps({"db": "graph.db"}))
        db = tmp_path / "backup" / "restored.db"
        db.parent.mkdir()
        restored_log = tmp_path / "log" / "restored.jsonl"
        restored_log.parent.mkdir()
        receipt = restore(str(tmp_path), str(db), events_path=str(restored_log), into_falkor=True)
        assert receipt["status"] == "ok"
        with closing(FalkorProjection(str(db))) as proj:
            _check_memberships(proj)
        return
    with closing(_sdk(tmp_path, engine)) as sdk:
        if engine == "rebuild":
            sdk._get_proj().rebuild(EventLog(str(path)), confirm_destructive=True)
        elif engine == "recover_from_log":
            from tortoise.consistency import recover_from_log

            # SDK initialization seeds concepts. Simulate a lost projection.
            proj = sdk._get_proj()
            proj.g.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
            receipt = recover_from_log(str(tmp_path), proj)
            assert receipt["recovered"], receipt
        else:
            _restore(sdk, tmp_path)
        _check_memberships(sdk._get_proj())


def _check_memberships(proj):
    assert _members(proj, "stable") == [("new-claim", "new-claim")]
    assert _members(proj, "new-session") == [
        ("new-claim", "new-claim"), ("replaced", "replaced")]


def test_last_owner_delete_preserves_recaptured_event(tmp_path, monkeypatch):
    replacement = "The planetarium sells evening tickets."
    org = {"org_id": "isolated"}
    with closing(_sdk(tmp_path, "live")) as live:
        _capture(live, monkeypatch, "first", "new")
        [(old, _)] = _listing(live, "first")[0]
        old_event = live.get_entity(old)["eventId"]
        _assert_capture_event(live, old, old_event)
        _capture(live, monkeypatch, "second", "merge", old)
        _delete(live, "first", monkeypatch, org)
        _assert_event_removed(live, old_event)
        _capture(live, monkeypatch, "first", "new", "pt_replacement", fact=replacement)
        [(pid, text)] = _listing(live, "first")[0]
        assert pid != old and text == replacement
        event = live.get_entity(pid)["eventId"]
        assert event == old_event
        _assert_capture_event(live, pid, event)
        _delete(live, "second", monkeypatch, org)
        _assert_capture_event(live, pid, event)
    with closing(_sdk(tmp_path, "cold")) as cold:
        _restore(cold, tmp_path / "live")
        _assert_capture_event(cold, pid, event)


def _metadata(sdk, sid):
    [row] = sdk._get_proj().g.query(
        "MATCH (s:Session {id:$sid}) RETURN s.created_at, s.actor_user_id",
        params={"sid": sid}).result_set
    return tuple(row)


def _assert_event_removed(sdk, event_id):
    rows = sdk._get_proj().g.query(
        "MATCH (e:Event {eventId:$eid}) RETURN e.eventId",
        params={"eid": event_id}).result_set
    assert not rows


def test_legacy_unowned_event_deleted_with_its_session(tmp_path, monkeypatch):
    with closing(_sdk(tmp_path, "legacy")) as live:
        _capture(live, monkeypatch, "first", "new")
        [(pid, _)] = _listing(live, "first")[0]
        event = live.get_entity(pid)["eventId"]
        # Model a legacy graph with only the source and point as ownership evidence.
        live._get_proj().g.query(
            "MATCH (e:Event {eventId:$eid}) REMOVE e.sessionId, e.session_id",
            params={"eid": event})
        _assert_capture_event(live, pid, event)
        _delete(live, "first", monkeypatch, {"org_id": "isolated"})
        _assert_event_removed(live, event)
    with closing(_sdk(tmp_path, "restored")) as cold:
        _restore(cold, tmp_path / "legacy")
        _assert_event_removed(cold, event)


def test_shared_statement_without_source_keeps_only_surviving_session(tmp_path, monkeypatch):
    def fail_source(*args, **kwargs):
        raise RuntimeError("could not materialize session source")

    with closing(_sdk(tmp_path, "live")) as live:
        with monkeypatch.context() as m:
            m.setattr(live, "_materialize_session_source", fail_source)
            _capture(live, m, "first", "new")
        [(pid, _)] = _listing(live, "first")[0]
        event = live.get_entity(pid)["eventId"]
        _assert_capture_event(live, pid, event)
        _capture(live, monkeypatch, "second", "merge", pid)
        _delete(live, "first", monkeypatch, {"org_id": "isolated"})
        _assert_event_removed(live, event)
        assert _listing(live, "second")[0] == [(pid, FACT)]
    with closing(_sdk(tmp_path, "cold")) as cold:
        _restore(cold, tmp_path / "live")
        _assert_event_removed(cold, event)
        assert _listing(cold, "second")[0] == [(pid, FACT)]


def _sources(sdk, pid):
    primary, all_refs, versions = _evidence(sdk, pid)
    rows = sdk._get_proj().g.query(
        "MATCH (:Point {id:$pid})-[:extractedFrom]->(s:Source) RETURN s.url, s.contentHash",
        params={"pid": pid}).result_set
    # This fixture uses one immutable version per session. Compare with the
    # source nodes independently of the retained statement's own properties.
    urls = sorted(row[0] for row in rows)
    if isinstance(versions, str):
        versions = json.loads(versions)
    assert primary in urls and sorted(all_refs) == urls
    assert sorted(versions) == sorted([url, digest] for url, digest in rows)
    assert len({digest for _, digest in rows if digest}) == len(urls)
    return urls


@pytest.mark.parametrize("removed, retained", [("first", "second"), ("second", "first")])
def test_subsequent_merge_does_not_revive_removed_evidence(tmp_path, monkeypatch, removed, retained):
    surviving = f"session:{retained}"
    with closing(_sdk(tmp_path, "live")) as live:
        _capture(live, monkeypatch, "first", "new")
        [(pid, _)] = _listing(live, "first")[0]
        _capture(live, monkeypatch, "second", "merge", pid, reply="Thanks for confirming.")
        assert _sources(live, pid) == ["session:first", "session:second"]
        _delete(live, removed, monkeypatch, {"org_id": "isolated"})
        assert _sources(live, pid) == [surviving]
        with closing(_sdk(tmp_path, "between")) as between:
            _restore(between, tmp_path / "live")
            assert _sources(between, pid) == [surviving]
        _capture(live, monkeypatch, "third", "merge", pid, reply="I have noted the hours.")
        assert _sources(live, pid) == [surviving, "session:third"]
    with closing(_sdk(tmp_path, "cold")) as cold:
        _restore(cold, tmp_path / "live")
        assert _sources(cold, pid) == [surviving, "session:third"]


def _evidence(sdk, pid):
    [row] = sdk._get_proj().g.query(
        "MATCH (p:Point {id:$pid}) RETURN p.extractedFrom, p.extractedFromAll, p.sourceVersionTransit",
        params={"pid": pid}).result_set
    return row


@pytest.mark.parametrize("case", ["confirmed", "other-point", "merge", "fingerprint", "changed", "third"])
def test_raw_source_after_creator_deletion(tmp_path, monkeypatch, case):
    """The surviving transcript has to corroborate this statement independently."""
    with closing(_sdk(tmp_path, "live")) as live:
        _capture(live, monkeypatch, "first", "new", fingerprint=True)
        [(pid, _)] = _listing(live, "first")[0]
        if case == "fingerprint":
            _capture(live, monkeypatch, "second", "fingerprint", pid)
        else:
            if case in ("merge", "third"):
                _capture(live, monkeypatch, "second", "merge", pid, reply="Recorded.")
            if case != "merge":
                prior = "unrelated" if case == "other-point" else pid
                witness = {"candidates": [{"decision": "NOOP", "surface": "point", "prior_id": prior}]}
                _capture(live, monkeypatch, "third" if case == "third" else "second",
                         "noop", pid, reply="Noted.", witness=witness)
        _delete(live, "first", monkeypatch, {"org_id": "isolated"})
        if case == "changed":
            live.register_source("session:second", "agentSession", contentHash="b" * 64)
        with closing(_sdk(tmp_path, "cold")) as cold:
            _restore(cold, tmp_path / "live")
            for sdk in (live, cold):
                assert _listing(sdk, "second")[0] == [(pid, FACT)]
                raw = sdk._provenance(pid)["raw"]
                if case in ("confirmed", "third"):
                    ref = "session:third" if case == "third" else "session:second"
                    digest = sdk.get_entity(ref)["contentHash"]
                    assert raw["available"] and (raw["source_id"], raw["content_hash"]) == (ref, digest)
                else:
                    assert not raw["available"] and raw["source_id"] is None and raw["content_hash"] is None
