"""#7970 lived — the record answers the anchored read, and the answers MATCH.

WHAT THIS PINS — S4/S5's parity clause and S9's shape, on real stores:

* **PARITY, MEASURED.** A Point is created through the production SDK (the CACHE
  side), projected into Postgres through the production projection
  (``record_projection.replay``, the write door the chokepoint calls), and then
  read back through ``record_serve.read_point`` (the RECORD side). The two
  property maps are compared by ``record_serve.parity_difference``, which fails
  in BOTH directions: a field the record does not answer and the schema's
  carve-out does not explain REDDENS, and so does a field the record answers
  that the cache does not have.
* **S9 — with the CACHE DESTROYED, the record still answers.** The Point is
  deleted from the graph, the cache read is made to RAISE if it is touched at
  all, and the same read still returns the same properties from the record. That
  is the epic's central claim, and the only test that would catch it being false.

WHY IT IS A SEPARATE FILE FROM `test_record_serve.py`. Those tests are DB-free so
they run in every Python lane. This one needs BOTH a live FalkorDB
(``TORTOISE_DB_URI``) and a Postgres carrying the record migrations
(``TEST_RECORD_DB_URI``), so it skips VISIBLY with its own reason rather than
passing vacuously — the #3339 rule. ⚠️ The two live halves are separate skips on
purpose: each names the one store that is missing, so an unarmed lane says which
one to provision instead of reporting a single opaque 'needs a database'.

The two-store CI job selects the Fly keyword journey. Run the whole file
with both stores provisioned to check parity and anchored reads as well.

REUSED, NOT RE-DECLARED: ``TEST_RECORD_DB_URI``, its schema application, its
tenant seeding and the app-role DSN all come from
``tests/test_9078_record_written_by_production_path.py`` — the lane that already
owns "a record carrying these migrations, written by the production path". A
second declaration of any of them is how two record legs start testing two
different databases.

WHY THE READ CONNECTS AS THE APP ROLE. ``record_projection.scope_connection``
refuses a connection whose ``current_user`` can bypass RLS (R6, #9554), and
``TEST_RECORD_DB_URI`` is provisioned as the database's superuser — which is
every bypass at once. So the read connects the way production does, through
``_app_role_dsn``, and that refusal is itself part of what makes the read
honest: an unscoped read under RLS returns ZERO rows, which is exactly the false
absence this module promises never to invent.
"""
from __future__ import annotations

import json
import os
import tomllib
from contextlib import closing
from pathlib import Path
from time import monotonic

import pytest

from tests._live_utils import _skip_unless_live_uri
from tests.test_9078_record_written_by_production_path import (
    RECORD_DB_ENV,
    _app_role_dsn,
    _ensure_record_schema,
    _new_tenant,
    _seed_tenant,
)
from tortoise import record_serve as rs


def _record_admin():
    """The provisioning superuser: seeding and assertions (see #9078)."""
    dsn = os.environ.get(RECORD_DB_ENV)
    if not dsn:
        pytest.skip(
            f"{RECORD_DB_ENV} not set — no Postgres carrying the record "
            f"migrations for this lane")
    psycopg2 = pytest.importorskip(
        "psycopg2", reason="psycopg2-binary is the record's driver")
    conn = psycopg2.connect(dsn)
    return conn


def _record_app_dsn() -> str:
    dsn = os.environ.get(RECORD_DB_ENV)
    if not dsn:  # pragma: no cover - _record_admin has already skipped
        pytest.skip(f"{RECORD_DB_ENV} not set")
    return _app_role_dsn(dsn)


def _seed(conn, tenant) -> None:
    """The scope's two FK parents — plus the full-migrations shape's NOT NULL."""
    psycopg2 = pytest.importorskip("psycopg2")
    try:
        _seed_tenant(conn, tenant)
    except psycopg2.errors.NotNullViolation:
        # A database carrying EVERY migration (not only the record's, as CI
        # provisions) declares `organizations.graph_name NOT NULL`; a record-only
        # database does not. Supply it rather than depend on which shape ran —
        # after clearing the aborted transaction the refusal left behind.
        conn.rollback()
        org, graph = tenant
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO public.organizations (id, name, graph_name) "
                "VALUES (%s, %s, %s) ON CONFLICT (id) DO NOTHING",
                (org, org, graph))
            cur.execute(
                "INSERT INTO public.graphs (id, org_id, name, namespace) "
                "VALUES (%s, %s, %s, %s) ON CONFLICT (id) DO NOTHING",
                (graph, org, graph, f"test-{graph}"))


def _sdk(tenant):
    """The CACHE side, on a live FalkorDB named for this test."""
    _skip_unless_live_uri()
    from tortoise.sdk import TortoiseSDK

    return TortoiseSDK(graph_name="test_" + tenant[1].replace("-", "_"))


def _write_and_read_record(tenant, point_id: str, snapshot: dict) -> dict:
    """Write through the PRODUCTION projection; read back through the record."""
    from tortoise.record_projection import replay

    psycopg2 = pytest.importorskip("psycopg2")
    conn = psycopg2.connect(_record_app_dsn())
    try:
        report = replay(
            [{"type": "PointAdded", "ts": "2026-10-24T00:00:00Z",
              "id": point_id, "point": dict(snapshot)}],
            conn, org_id=tenant[0], graph_id=tenant[1])
        conn.commit()
        assert report.events == 1, report
        props = rs.read_point(conn, org_id=tenant[0], graph_id=tenant[1],
                              point_id=point_id)
    finally:
        conn.close()
    assert props is not None, (
        "the record answered nothing for a point its own projection just wrote")
    return props


@pytest.fixture
def tenant():
    """Each replay starts at position 1 in its own append-only journal."""
    pair = _new_tenant()
    with closing(_record_admin()) as conn:
        conn.autocommit = True
        _ensure_record_schema(conn)
        conn.autocommit = False
        _seed(conn, pair)
        conn.commit()
    return pair


def _fresh_point(sdk, key: str, content: str) -> str:
    point = sdk._create_point("claim", content, key=key, dedup=False)
    point_id = point["id"] if isinstance(point, dict) else point
    sdk._update_point(point_id, status="live")
    return point_id


def test_parity_a_record_served_read_equals_the_cache_answer(tenant):
    """S4/S5 — the same answer, with every difference EXPLAINED."""
    sdk = _sdk(tenant)
    point_id = _fresh_point(sdk, "T7970-PARITY",
                            "the record serves anchored reads")
    cache_props = sdk._get_point(point_id)

    record_props = _write_and_read_record(tenant, point_id, cache_props)
    diff = rs.parity_difference(cache_props, record_props, label="Point")
    print("\nPARITY MEASUREMENT " + json.dumps(
        {"cache_fields": len(cache_props), "record_fields": len(record_props),
         "diff": diff.as_dict()}, default=str, sort_keys=True))
    assert diff.clean, diff.as_dict()

    # The carve-out, not a coincidence: the fields the record did not answer are
    # exactly the ones the SCHEMA refuses, and there are none outside that set.
    from tortoise.cache_projection import _refused

    assert set(diff.explained_missing) <= _refused("point")
    assert set(diff.explained_missing) == set(cache_props) - set(record_props)
    # And the record never carries a name it is forbidden to hold as authority.
    assert not (set(record_props) & _refused("point"))


def test_s9_the_record_answers_with_the_cache_destroyed(tenant):
    """S9 — delete the cache's copy; the record still answers, unchanged."""
    sdk = _sdk(tenant)
    point_id = _fresh_point(sdk, "T7970-S9", "the record outlives the cache")
    cache_props = sdk._get_point(point_id)
    record_props = _write_and_read_record(tenant, point_id, cache_props)

    # DESTROY the cache's copy. The graph is now unable to answer this id.
    sdk._get_proj().g.query(
        "MATCH (p:Point {id:$id}) DETACH DELETE p", params={"id": point_id})
    assert sdk._get_point(point_id) == {}, "the cache copy was not destroyed"

    def _cache_was_touched():  # pragma: no cover - must never run here
        raise AssertionError("the cache was consulted while serving S9")

    answer = rs.serve_point(tenant=tenant, point_id=point_id,
                            cache_answer=_cache_was_touched,
                            record_dsn=_record_app_dsn(), mode=rs.MODE_RECORD)
    assert answer.served_from == "record"
    assert answer.props == record_props, (
        "the record answer changed once the cache was gone — then it was never "
        "the record's answer")
    print("\nS9 " + json.dumps({"read": answer.read,
                                "served_from": answer.served_from,
                                "fields": sorted(answer.props)},
                               sort_keys=True))


@pytest.fixture
def eviction_sdk(tenant, monkeypatch):
    fly = tomllib.loads((Path(__file__).parents[1] / "fly.toml").read_text())["env"]
    for key in ("TORTOISE_RESIDENCY", "TORTOISE_RECORD_TEXT_LEG",
                "TORTOISE_GRAPH_FULLTEXT_INDEX", "TORTOISE_PROJECTION_EVICTION_ARMED"):
        monkeypatch.setenv(key, fly[key])
    monkeypatch.setenv("TORTOISE_RECORD_DSN", _record_app_dsn())
    with closing(_sdk(tenant)) as sdk:
        sdk._bind_record_tenant(*tenant)
        yield sdk


def _evict_batch(sdk, tenant, events, keys, mutate=None, before=None):
    from types import SimpleNamespace

    from tortoise.projection_eviction import _open_record_probe, make_room
    from tortoise.read_ledger import LedgerFold, StockRow
    from tortoise.record_projection import replay

    with closing(pytest.importorskip("psycopg2").connect(_record_app_dsn())) as conn:
        replay([{"ts": "2026-12-13T00:00:00Z", **e} for e in events], conn,
               org_id=tenant[0], graph_id=tenant[1])
        conn.commit()

    if before:
        before()
    proj = sdk._get_proj()
    fold = LedgerFold()
    for label, key in keys:
        fold.rows[(None, label, key)] = StockRow(label=label, key=key)

    def measure():
        rows = proj.g.ro_query("MATCH (n) WHERE NOT n:Meta RETURN count(n)").result_set
        return SimpleNamespace(ok=True, total_mb=rows[0][0])

    probe, close = _open_record_probe(*tenant)
    try:
        assert probe is not None

        def verify():
            probe.verify()
            if mutate:
                mutate()

        return make_room(proj, target_mb=0.5, measure=measure, record_probe=probe.read,
                         before_delete=verify, folded=fold, dry_run=False)
    finally:
        close()


@pytest.fixture
def event_graph(eviction_sdk):
    return eviction_sdk._get_proj().g


def test_event_search_pages_over_current_matches(eviction_sdk, event_graph, tenant, monkeypatch):
    from tortoise.record_projection import replay

    monkeypatch.setenv("TORTOISE_POOL_FLOOR", "120")
    endings = {"old": {"status": "deprecated"}, "replaced": {"status": "superseded"},
               "closed": {"isClosed": True}, "finished": {"pipelineSlot": "terminal"}}
    meetings = [dict(id=k, eventId=k, eventKind="meeting", name="windlass windlass") for k in endings]
    events = [*meetings, dict(id="cold", eventKind="meeting", name="windlass mooring")]
    events.extend(dict(id=f"d{i}", eventKind="decision", name="mooring mooring") for i in range(120))
    with closing(pytest.importorskip("psycopg2").connect(_record_app_dsn())) as conn:
        replay([dict(type="EventRecorded", ts="2026-12-13T00:00:00Z", **ev) for ev in events],
               conn, org_id=tenant[0], graph_id=tenant[1])
        conn.commit()
    # The graph has newer closures than the record. None of these rows may
    # consume the single place on a current page or reappear as a cold hit.
    event_graph._query("UNWIND $rows AS row CREATE (n:Event) SET n=row",
                       {"rows": [ev | endings[ev["id"]] for ev in meetings]})
    search = eviction_sdk.search_knowledge
    for query, kind in (("windlass", None), ("mooring", "meeting")):
        hits = search(query, entity_type="event", kind=kind, scope="current", limit=1)
        assert [(r["id"], r.get("residency")) for r in hits] == [("cold", "faulted-in")]
    current = search("windlass", entity_type="event", scope="current")
    assert [r["id"] for r in current] == ["cold"]
    history = search("windlass", entity_type="event", scope="all")
    assert {r["id"] for r in history} == {*endings, "cold"}


def test_event_eviction_requires_one_consistent_identity(eviction_sdk, event_graph, tenant, monkeypatch):
    from tortoise import projection

    graph = event_graph
    graph._query("CREATE (:Event {id:'legacy'}), (:Event {id:'same',eventId:'same'}), "
                 "(:Event {id:'winner',eventId:'other',name:'unrelated',eventKind:'meeting'}), "
                 "(:Event {id:'changed',eventId:'changed'}), "
                 "(:Event {id:'duplicate'}), (:Event:Subject {id:'duplicate',eventId:'foreign'}), "
                 "(:Event {id:'late'}), (:Event {id:'empty'})")

    def race():
        graph._query("MATCH (e:Event {id:'changed'}) SET e.eventId='renamed'")
        graph._query("CREATE (:Event {id:'other-late', eventId:'late'})")

    keys = ["legacy", "same", "winner", "changed", "duplicate", "late", "empty"]
    events = [dict(type="EventRecorded", id=k, eventKind="meeting",
                   subject=("windlass " if k in {"winner", "empty"} else "anchor ") + k)
              for k in keys]
    events[-1]["name"] = ""
    report = _evict_batch(eviction_sdk, tenant, events, [("Event", k) for k in keys], race)
    kept = graph.ro_query("MATCH (e:Event) RETURN e.id, e.eventId").result_set
    assert (report.removed, {tuple(row) for row in kept}) == (3, {
        ("winner", "other"), ("changed", "renamed"), ("duplicate", None),
        ("duplicate", "foreign"), ("late", None), ("other-late", "late")})

    def search(kind=None):
        hits = eviction_sdk.search_knowledge("windlass", entity_type="event", kind=kind)
        assert all(row.get("status") == "live" for row in hits), hits
        return sorted((row["id"], row["content"], row.get("residency")) for row in hits)

    expected = [("empty", "", "faulted-in"), ("winner", "windlass winner", "faulted-in")]
    assert search() == expected
    # Hybrid search also nominates the resident meeting by kind. It must
    # keep its own eventId and text, never stand in for the record winner.
    assert search("meeting") == sorted([*expected, ("other", "unrelated", None)])
    assert not search("decision")

    dispatch = projection._dispatch_decided

    def timeout(graph, verb, statement, *args, **kwargs):
        if "n:Event" in statement and "n.eventKind" in statement and "$ids" in statement:
            raise TimeoutError("resident Event lookup unavailable")
        return dispatch(graph, verb, statement, *args, **kwargs)

    monkeypatch.setattr(projection, "_dispatch_decided", timeout)
    for kind in ("meeting", None):
        status = {}
        assert not eviction_sdk._tortoise_fts_query(
            "windlass", entity_type="event", kind=kind, _lexical_only=True, read_status_out=status)
        assert status["status"] == "degraded"


@pytest.mark.parametrize(("family", "wanted", "other"), [
    ("source", "conversation", "agentSession"),
    ("document", "research", "meetingNotes"),
    ("object", "project", "product"),
    ("subject", "person", "team"),
])
def test_kind_search_preserves_matches_across_eviction(eviction_sdk, tenant, monkeypatch, family, wanted, other):
    """Stronger matches of another kind must not exhaust the record window."""
    from tortoise.retrieval import DEFAULT_POOL_SIZE

    monkeypatch.delenv("TORTOISE_POOL_FLOOR", raising=False)

    label, event_type = {
        "source": ("Source", "SourceCreated"),
        "document": ("Source", "DocumentCreated"),
        "object": ("Object", "ObjectRegistered"),
        "subject": ("Subject", "SubjectAdded"),
    }[family]

    def row(key, kind, text):
        if label != "Source":
            return {"id": key, "name": text, family + "Kind": kind}
        item = dict(id=key, url=f"https://example.org/{key}", title=text, _searchText=text)
        if family == "document":
            return dict(item, sourceKind="document", documentKind=kind)
        return dict(item, sourceKind=kind)

    target = row("guide", wanted, "windlass handbook")
    # Newer, unrelated residents prevent a recency-only candidate from
    # rescuing the target when the record text leg drops it.
    residents = [dict(target, updatedAt="2023-01-01")]
    residents.extend(dict(row(f"recent{i}", wanted, "rowing"), updatedAt="2025-01-01")
                     for i in range(DEFAULT_POOL_SIZE + 10))
    graph = eviction_sdk._get_proj().g
    records = [target]
    if label != "Source":
        # Stale records for two ended residents outrank the live match.
        for key, end in (("old", {"status": "superseded"}), ("closed", {"isClosed": True})):
            stale = row(key, wanted, "windlass windlass capstan " + key)
            records.append(stale)
            residents.append(stale | end)
        retyped = row("retyped", wanted, "windlass windlass windlass rudder")
        records.extend([retyped, row("cold-peer", other, "rudder hawser"),
                        row("mooring", wanted, "hawser")])
        residents.append(retyped | {family + "Kind": other})
        records.append(dict(row("past", wanted, "bollard"), status="deprecated"))
        records.extend([dict(id="a-new", name="cleat", createdAt="2026-01-01"),
                        dict(row("z-old", "other", "cleat"), createdAt="2025-01-01")])
    graph._query(f"UNWIND $rows AS row CREATE (n:{label}) SET n = row", {"rows": residents})
    records.extend(row(f"other{i}", other, "windlass windlass windlass") for i in range(DEFAULT_POOL_SIZE))
    events = [dict(type=event_type, **item) for item in records]

    def search():
        return eviction_sdk.search_knowledge("windlass", entity_type=family, kind=wanted,
                                              scope="current", limit=5)

    resident = []
    report = _evict_batch(eviction_sdk, tenant, events, [(label, target["id"])],
                          before=lambda: resident.extend(search()))
    assert report.removed == 1, report
    for hits, residency in ((resident, None), (search(), "faulted-in")):
        assert (target.get("url", "guide"), "windlass handbook", residency) in {
            (h["id"], h["content"], h.get("residency")) for h in hits}
        assert all(h["point_kind"] == wanted for h in hits)
        assert "retyped" not in {h["id"] for h in hits}

    if label != "Source":
        # Isolate keyword membership from unrelated dense neighbours.
        def lookup(term, *, history=False, graph_only_miss=False, **options):
            status, trace = {}, []
            result = eviction_sdk._tortoise_fts_query(
                term, entity_type=family, include_terminal=history, suppress_ended_route=True,
                _lexical_only=True, read_status_out=status, leg_trace=trace, **options)
            if graph_only_miss:
                # The graph applied its lifecycle predicate and found no
                # candidates. With no record leg, the fallback is unavailable.
                assert status["status"] == "degraded", trace
                assert any(entry["leg"] == "fts" and entry["reason"] == "empty_results"
                           and not entry["degraded"] for entry in trace), trace
                assert any(entry["reason"] == "no_fallback_applicable" for entry in trace), trace
            else:
                assert status["status"] == ("available" if result else "empty"), (term, status, trace)
            return result

        page = lookup("windlass", kind=wanted, limit=1)
        assert [(h["id"], h.get("residency")) for h in page] == [("guide", "faulted-in")]
        assert not lookup("handbook", kind=other)
        # Both record windows are shorter than two. The wrong-kind
        # nomination must neither occupy a slot nor imply truncation.
        truncation = {}
        assert [h["id"] for h in lookup("hawser", kind=wanted, pool_size=2,
                                         _truncation_out=truncation)] == ["mooring"]
        assert not truncation["truncated"]
        # The other-kind window can fill even when only one row
        # survives. The unseen remainder rules out an exact total.
        short = lookup("windlass", kind=wanted, pool_size=5, _truncation_out=truncation)
        assert [h["id"] for h in short] == ["guide"]
        assert truncation["truncated"] and "total_available" not in truncation
        assert not lookup("rudder", kind=wanted)
        mixed = lookup("rudder", kind=other)
        assert {(h["id"], h.get("residency")) for h in mixed} == {
            ("retyped", None), ("cold-peer", "faulted-in")}
        first = lookup("rudder", kind=other, pool_size=1, limit=2, _truncation_out=truncation)
        assert [h["id"] for h in first] == [mixed[0]["id"]] and truncation["truncated"]
        for enabled in ("0", "1"):
            monkeypatch.setenv("TORTOISE_RECORD_TEXT_LEG", enabled)
            assert not lookup("capstan", graph_only_miss=enabled == "0")
            history = lookup("capstan", history=True)
            assert {h["id"] for h in history} == {"old", "closed"}
        # Missing kinds take the same default as graph creation. Equal
        # scores retain recency order even when ID order disagrees.
        assert [(h["id"], h["point_kind"]) for h in lookup("cleat", kind="other")] == [
            ("a-new", "other"), ("z-old", "other")]
        assert not lookup("bollard")
        history = lookup("bollard", history=True)
        assert [(h["id"], h["status"], h.get("residency")) for h in history] == [
            ("past", "deprecated", "faulted-in")]

        # A failure checking eligibility is neither proof of absence nor
        # permission to return the unchecked nomination. A healthy graph
        # fallback can still supply the resident half of a mixed page.
        from tortoise import projection

        dispatch = projection._dispatch_decided
        with monkeypatch.context() as failed:
            failed.setenv("TORTOISE_RESIDENCY", "0")

            refused = []

            def refuse_candidates(*args, **kwargs):
                ids = (kwargs.get("params") or {}).get("ids", ())
                if refused_id in ids:
                    refused.append(refused_id)
                    raise TimeoutError("candidate verification unavailable")
                return dispatch(*args, **kwargs)

            failed.setattr(projection, "_dispatch_decided", refuse_candidates)
            for enabled, term, kind, refused_id, expected in (
                ("1", "handbook", wanted, "guide", []),
                ("1", "rudder", other, "cold-peer", ["retyped"]),
                ("0", "rudder", other, "retyped", []),
            ):
                failed.setenv("TORTOISE_RECORD_TEXT_LEG", enabled)
                status, page_info = {}, {}
                hits = eviction_sdk._tortoise_fts_query(
                    term, entity_type=family, kind=kind, _lexical_only=True,
                    read_status_out=status, _truncation_out=page_info)
                assert refused_id in refused
                assert ([h["id"] for h in hits], status["status"]) == (expected, "degraded")
                assert page_info["truncated"] and "total_available" not in page_info

        # Commit a rename and retirement from a second connection after
        # the lifecycle read. Neither snapshot has a live "tiller" match.
        from tortoise import record_lexical
        from tortoise.record_projection import replay

        rank = record_lexical._search_rows

        def retire_before_ranking(*args, **kwargs):
            with closing(pytest.importorskip("psycopg2").connect(_record_app_dsn())) as conn:
                replay([dict(type="EntityMutated", label=label, id="mooring", op="rename",
                             ts="2026-12-13T00:01:00Z", state=dict(name="tiller", status="deprecated"))],
                       conn, org_id=tenant[0], graph_id=tenant[1], start_seq=len(events) + 1)
                conn.commit()
            return rank(*args, **kwargs)

        with monkeypatch.context() as concurrent:
            concurrent.setattr(record_lexical, "_search_rows", retire_before_ranking)
            assert not lookup("tiller", kind=wanted, _elevated_timeout_ms=5000)
        history = lookup("tiller", kind=wanted, history=True)
        assert [(h["id"], h["content"], h["status"]) for h in history] == [
            ("mooring", "tiller", "deprecated")]
        assert not lookup("tiller", kind=wanted)


def test_source_trust_search_survives_eviction(tenant, eviction_sdk, monkeypatch, tmp_path):
    """A second indexed match must not hide a Source whose tier just changed."""
    from tortoise.retrieval import DEFAULT_POOL_SIZE
    from tortoise.sdk import TortoiseSDK

    monkeypatch.delenv("TORTOISE_POOL_FLOOR", raising=False)
    monkeypatch.setenv("TORTOISE_RECORD_GRAPH_EVENT_MODE", "record_only")
    target, other = "https://example.org/guide", "https://example.org/other"
    with closing(TortoiseSDK(graph_name="test_trust_" + tenant[1].replace("-", "_"),
                             event_log_path=str(tmp_path / "events.jsonl"))) as sdk:
        sdk._bind_record_tenant(*tenant)
        for url, tier, text in ((target, "T2", "windlass windlass windlass"),
                                (other, "T1", "windlass handbook")):
            sdk.register_source(url, tier, title=text, _searchText=text)
        graph = sdk._get_proj().g
        # Keep the target outside the structural leg's recency window.
        recent = [dict(id=f"recent{i}", url=f"https://example.org/new{i}", sourceKind="T1",
                       title="rowing", _searchText="rowing", updatedAt="2099-01-01")
                  for i in range(DEFAULT_POOL_SIZE + 10)]
        graph._query("UNWIND $rows AS row CREATE (s:Source) SET s=row", {"rows": recent})
        sid = graph.ro_query("MATCH (s:Source {url:$url}) RETURN s.id",
                             params={"url": target}).result_set[0][0]
        assert sid and sid != target

        def hits(kind):
            return {h["id"]: (h["point_kind"], h.get("residency")) for h in sdk.search_knowledge(
                "windlass", entity_type="source", kind=kind, scope="current", limit=5)}

        assert hits("T2")[target] == ("T2", None)
        sdk.manage_source_trust(target, tier="T1")
        promoted = hits("T1")
        assert promoted[other] == promoted[target] == ("T1", None)
        assert target not in hits("T2")

        from tortoise.skos_kind_resolver import resolve_kind_concept_id

        t1_cid = resolve_kind_concept_id("T1", table="source")
        assert graph.ro_query(
            "MATCH (s:Source {id:$id}) OPTIONAL MATCH (s)-[:HAS_KIND]->(k:Concept) "
            "RETURN s.sourceKind, s.credibilityTier, s.kindConceptId, collect(k.id)",
            params={"id": sid},
        ).result_set == [["T1", "T1", t1_cid, [t1_cid]]]
        with closing(_record_admin()) as conn, conn.cursor() as cur:
            cur.execute("SELECT source_kind, credibility_tier, kind_concept_id FROM public.source "
                        "WHERE org_id=%s AND graph_id=%s AND id=%s", (*tenant, sid))
            assert cur.fetchone() == ("T1", "T1", t1_cid)
        # Trust also makes a provenance-only stub durable. Its Point
        # preceded the Source row, so the record cannot refill the edge.
        ref = "https://example.org/provenance"
        from tortoise.source_identity import deterministic_source_id

        literal_url = deterministic_source_id(ref)
        owner = sdk.register_source(literal_url, "T4", title="anchor", contentHash="first")["id"]
        # Exercise trust changes and eviction after the initial protection expires.
        with closing(_record_admin()) as conn, conn.cursor() as cur:
            cur.execute("UPDATE public.node_identity SET created_at=now()-interval '1 day' "
                        "WHERE org_id=%s AND graph_id=%s AND node_label='Source' "
                        "AND node_key IN (%s,%s)", (*tenant, owner, sid))
            assert cur.rowcount == 2
            conn.commit()
        sdk._create_point("claim", "provenance", extractedFrom=[ref], dedup=False)
        sdk.manage_source_trust(literal_url, tier="T3")
        assert _evict_batch(sdk, tenant, [], [("Source", owner)]).removed == 1

        def state():
            resident = graph.ro_query(
                "MATCH (s:Source {id:$id}) RETURN s.url, s.sourceKind, s.credibilityTier",
                params={"id": literal_url}).result_set
            with closing(_record_admin()) as conn, conn.cursor() as cur:
                cur.execute("SELECT id, url, source_kind, credibility_tier FROM public.source "
                            "WHERE org_id=%s AND graph_id=%s AND id IN (%s,%s)", (*tenant, owner, literal_url))
                durable = cur.fetchall()
                cur.execute("SELECT count(*) FROM public.journal_event WHERE org_id=%s AND graph_id=%s", tenant)
                return resident, durable, cur.fetchone()

        before = state()
        assert before[:2] == ([[ref, "document", None]], [(owner, literal_url, "T3", "T3")])
        # A wholly cold registration cannot be edited. Its URL must never
        # become permission to promote the unrelated resident by ID.
        with pytest.raises(ValueError):
            sdk.manage_source_trust(literal_url, tier="T1")
        with pytest.raises(ValueError):
            sdk.register_source(literal_url, "T1", tags=["never-seen-topic"])
        with pytest.raises(ValueError):
            sdk.register_source("https://example.org/fresh", "T1", props={"url": literal_url})
        assert state() == before
        sdk.manage_source_trust(ref, tier="T1")

        def provenance():
            return graph.ro_query(
                "MATCH (p:Point)-[:extractedFrom]->(s:Source {url:$url}) RETURN p.id, s.id",
                params={"url": ref}).result_set

        links = provenance()
        assert len(links) == 1
        report = _evict_batch(sdk, tenant, [], [("Source", sid), ("Source", links[0][1])])
        assert report.removed == 1, report
        assert provenance() == links
        assert hits("T1")[target] == ("T1", "faulted-in")
        assert target not in hits("T2")

        # Hold the canonical URL lock until the writer has resolved a
        # cold ID. Restore the same owner, then repeat with a new stub
        # claiming the ID spelling as its own URL during the handoff.
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event

        from tortoise.sdk import _source_merge_lock_for

        def ownership():
            live = graph.ro_query(
                "MATCH (s:Source) WHERE s.id=$id OR s.url IN $urls "
                "RETURN s.id, s.url, s.title ORDER BY s.id",
                params={"id": sid, "urls": [target, sid]}).result_set
            with closing(_record_admin()) as conn, conn.cursor() as cur:
                cur.execute("SELECT id, url, title FROM public.source WHERE org_id=%s AND graph_id=%s "
                            "AND (id=%s OR url IN (%s,%s)) ORDER BY id", (*tenant, sid, target, sid))
                stored = cur.fetchall()
                cur.execute("SELECT count(*) FROM public.journal_event WHERE org_id=%s AND graph_id=%s", tenant)
                return live, stored, cur.fetchone()

        waiting = Event()

        def signal_handoff(key):
            if key == target:
                waiting.set()
            return _source_merge_lock_for(key)

        monkeypatch.setattr("tortoise.sdk._source_merge_lock_for", signal_handoff)
        with ThreadPoolExecutor(1) as pool:
            for conflict in (False, True):
                with _source_merge_lock_for(target):
                    waiting.clear()
                    title = "forbidden" if conflict else "updated"
                    attempt = pool.submit(sdk.register_source, sid, "T1", title=title, contentHash=title)
                    assert waiting.wait(10)
                    if conflict:
                        # A new stub claims the ID spelling as its own URL. Mint
                        # it directly: a pin now recovers the retained owner for
                        # an extractedFrom reference by ID (#16429).
                        graph._query(
                            "MERGE (s:Source {id:$id}) SET s.url=$sid, "
                            "s.canonicalUrl=$sid, s.title='collision', "
                            "s.sourceKind='document'",
                            {"id": deterministic_source_id(sid), "sid": sid},
                        )
                        before = ownership()
                        assert before[0][0][1] == sid and before[0][0][0] != sid
                    else:
                        assert sdk.register_source(target, "T1")["id"] == sid
                if conflict:
                    with pytest.raises(ValueError):
                        attempt.result(timeout=10)
                    assert ownership() == before
                else:
                    assert attempt.result(timeout=10)["id"] == sid
                    assert ownership()[:2] == ([[sid, target, "updated"]], [(sid, target, "updated")])
                    assert _evict_batch(sdk, tenant, [], [("Source", sid)]).removed == 1


@pytest.mark.parametrize("file_replay", [False, True])
def test_source_version_search_survives_replay_and_trust(tenant, eviction_sdk, monkeypatch, tmp_path, file_replay):
    """Replay must preserve the accepted title, index text and matching vector together."""
    from tortoise.record_projection import replay
    from tortoise.sdk import TortoiseSDK

    events = tmp_path / "events.jsonl"
    expected = {}

    def encode(text, *args, **kwargs):
        return None if text == "anchor" else [0.125] * 384

    monkeypatch.setattr("tortoise.embeddings.encode_for_row", encode)
    with monkeypatch.context() as mode:
        if file_replay:
            mode.delenv("TORTOISE_RECORD_DSN")
        else:
            mode.setenv("TORTOISE_RECORD_GRAPH_EVENT_MODE", "record_only")
        with closing(TortoiseSDK(graph_name="test_versions_" + tenant[1].replace("-", "_"),
                                 event_log_path=str(events))) as sdk:
            if not file_replay:
                sdk._bind_record_tenant(*tenant)
            for name, change, text, title, vector in (
                ("rejected", {"title": "anchor", "embedding": [0.25] * 384}, "winch", "winch", "0.5"),
                ("empty", {"title": ""}, "", "", None),
                ("null", {"_searchText": None, "title": None}, "winch", "winch", "0.5"),
                ("null-text", {"_searchText": None}, "winch", None, "0.5"),
                ("absent", {}, "winch", None, "0.5"),
                ("same", {"_searchText": "winch", "title": "label", "embedding": None}, "winch", "label", "0.5"),
                ("changed", {"_searchText": "anchor"}, "anchor", None, None),
                ("supplied", {"title": "anchor", "embedding": [0.25] * 384}, "anchor", "anchor", "0.25"),
            ):
                url = "https://example.org/" + name
                source = sdk.register_source(url, "T2", title="winch", contentHash="first", embedding=[0.5] * 384)
                if name == "rejected":
                    # A retry by ID cannot re-kind the stored Source or
                    # install the vector for a rejected title.
                    sdk.register_source(source["id"], "agentSession", contentHash="first", summary="revise", **change)
                else:
                    sdk.register_source(url, "T2", contentHash="second", summary="revise", **change)
                sdk.manage_source_trust(url, tier="T1")
                expected[url] = (text, url if title is None else title, "T1", vector)

            def versions():
                rows = sdk._get_proj().g.ro_query(
                    "MATCH (s:Source) RETURN s.url, s._searchText, s.title, s.sourceKind, s.embedding").result_set
                return {url: (text, title, tier, str(vector[0]) if vector else None)
                        for url, text, title, tier, vector in rows}

            live = versions()
            if file_replay:
                sdk._get_proj().rebuild_all(str(events.parent), confirm_destructive=True)
                assert versions() == live
            assert live == expected
    if file_replay:
        with closing(pytest.importorskip("psycopg2").connect(_record_app_dsn())) as conn:
            replay([json.loads(line) for line in events.read_text().splitlines()], conn,
                   org_id=tenant[0], graph_id=tenant[1])
            conn.commit()
    with closing(_record_admin()) as conn, conn.cursor() as cur:
        cur.execute("SELECT url, _search_text, title, source_kind, embedding->>0 FROM public.source "
                    "WHERE org_id=%s AND graph_id=%s", tenant)
        assert {url: tuple(values) for url, *values in cur.fetchall()} == expected
    for term in ("winch", "anchor"):
        hits = eviction_sdk._tortoise_fts_query(term, entity_type="source", kind="T1", _lexical_only=True)
        assert {(h["id"], h["content"], h.get("residency")) for h in hits} == {
            (url, values[1], "faulted-in") for url, values in expected.items() if values[0] == term}


def test_source_trust_replays_on_the_provenance_source_only(tenant, eviction_sdk, monkeypatch, tmp_path):
    """Point provenance can mint a Source before it has a record of its own."""
    from tortoise.record_projection import replay
    from tortoise.sdk import TortoiseSDK
    from tortoise.source_identity import deterministic_source_id

    url = "https://example.org/provenance"
    sid = deterministic_source_id(url)
    events = tmp_path / "events.jsonl"
    # Exercise replay from an ordinary file journal into BOTH stores.
    monkeypatch.delenv("TORTOISE_RECORD_DSN")
    with closing(TortoiseSDK(graph_name="test_replay_" + tenant[1].replace("-", "_"),
                             event_log_path=str(events))) as sdk:
        other = sdk.register_source(sid, "T4")["id"]
        sdk._create_point("claim", "provenance", extractedFrom=[url], dedup=False)
        sdk.manage_source_trust(url + "?utm_source=test", tier="high")
        expected = {(sid, url, "document", "T1"), (other, sid, "T4", "T4")}

        def sources():
            return {tuple(row) for row in sdk._get_proj().g.ro_query(
                "MATCH (s:Source) RETURN s.id, s.url, s.sourceKind, s.credibilityTier"
            ).result_set}

        assert sources() == expected
        records = [json.loads(line) for line in events.read_text().splitlines()]
        sdk._get_proj().rebuild_all(str(events.parent), confirm_destructive=True)
        rebuilt = sources()

    with closing(pytest.importorskip("psycopg2").connect(_record_app_dsn())) as conn:
        replay(records, conn, org_id=tenant[0], graph_id=tenant[1])
        conn.commit()
    with closing(_record_admin()) as conn, conn.cursor() as cur:
        cur.execute("SELECT id, url, source_kind, credibility_tier FROM public.source "
                    "WHERE org_id = %s AND graph_id = %s", tenant)
        durable = set(cur.fetchall())
    assert (rebuilt, durable) == (expected, expected)


def _healthy_keyword_query(sdk):
    """Give data checks 5 s per leg. Deadline and fallback checks use the ordinary SDK."""
    read = sdk._tortoise_fts_query

    def healthy(query, **options):
        options.setdefault("_elevated_timeout_ms", 5000)
        trace = options.get("leg_trace")
        if trace is None:
            trace = options["leg_trace"] = []
        rows = read(query, **options)
        print("keyword", query, [row.get("id") for row in rows], [leg.get("reason") for leg in trace])
        return rows

    return healthy


def test_keyword_evidence_and_current_answer_survive_eviction(eviction_sdk, tenant, monkeypatch, tmp_path):
    from tortoise import projection_eviction, usage_signal

    usage_path = tmp_path / "usage.jsonl"
    monkeypatch.setenv("TORTOISE_USAGE_SIGNAL", "1")
    monkeypatch.setenv("TORTOISE_USAGE_SIGNAL_PATH", str(usage_path))
    graph = eviction_sdk._get_proj().g
    query = "what production database do we use for the billing ledger now?"
    evidence = dict(quote="keelhaul anchor", source_turn_id=0, span_start=0, span_end=15)
    points = [dict(id="current", content="billing ledger database", validFrom="2024-01-01"),
              dict(id="future", content=query, validFrom="2099-01-01"),
              dict(id="past", content=query, validTo="2023-06-01"),
              dict(id="evidence", content="maritime policy", **evidence),
              dict(id="withdrawn", content="capstan", validFrom="2024-01-01"),
              dict(id="numeric", content="capstan", validTo=4070908800),
              dict(id="text", content="capstan", validTo="4070908800")]
    points = [dict(pointKind="claim", status="live", **p) for p in points]
    sources = [dict(id="manual", url="https://example.org/manual", documentKind="research"),
               dict(id="guide", url="https://example.org/guide"),
               dict(id="https://example.org/same", url="https://example.org/same")]
    sources = [dict(sourceKind="conversation", title="keelhaul " + s["id"],
                    _searchText="keelhaul operations", **s) for s in sources]
    graph._query("UNWIND $rows AS row CREATE (n:Point) SET n = row", {"rows": points})
    graph._query("UNWIND $rows AS row CREATE (n:Source) SET n = row", {"rows": sources})
    # A revision to the same digits as text must discard the old numeric
    # type even when another property is merged into the same row.
    events = [dict(type="PointAdded", id=p["id"],
                   point=dict(p, validTo=4070908800) if p["id"] == "text" else p) for p in points]
    events.append(dict(type="PointRevised", id="text", validTo="4070908800", validFromPrecision="day"))
    events.append(dict(type="PointInvalidated", id="withdrawn", corrected_by="numeric",
                       valid_to=None, valid_to_precision="unknown"))
    graph._query("MATCH (n:Point {id:'withdrawn'}) SET n.outdated=true, n.validToPrecision='unknown'")
    events += [dict(type="DocumentCreated" if "documentKind" in s else "SourceCreated", **s)
               for s in sources]
    keys = [("Point", p["id"]) for p in points[1:]] + [("Source", s["id"]) for s in sources]
    # Keep public scope and limit handling. Only this fixture's searches get extra time.
    monkeypatch.setattr(eviction_sdk, "_tortoise_fts_query", _healthy_keyword_query(eviction_sdk))
    search = eviction_sdk.search_knowledge

    def check_windows(residency=None):
        hits = search("keelhaul")
        assert [(r["id"], r.get("residency")) for r in hits] == [("evidence", residency)]
        assert {k: hits[0].get(k) for k in evidence} == evidence
        assert all(type(hits[0][k]) is int for k in ("source_turn_id", "span_start", "span_end"))
        history = {h["id"]: h for h in search("capstan", scope="all")}
        assert history["withdrawn"].get("residency") == residency
        assert history["withdrawn"]["end_state"] == "unknown"
        assert history["withdrawn"]["valid_to_precision"] == "unknown"
        assert history["numeric"]["end_state"] == "known"
        assert history["text"]["end_state"] == "unknown"
        assert search("what capstan do we use now?", limit=1)[0]["id"] == "numeric"

    def check_resident():
        check_windows()
        assert [row["id"] for row in search(query, limit=1)] == ["current"]
        for family in ("source", "document"):
            hits = search("keelhaul", entity_type=family)
            assert {(h["id"], h["content"], h.get("residency")) for h in hits} == {
                (s["url"], s["title"], None)
                for s in sources if ("documentKind" in s) == (family == "document")}

        # The public key is the URL. Eviction must protect the stored ID,
        # including Documents whose ID differs from their URL.
        reading = usage_signal.refresh(path=usage_path, tenant=tenant[0], force=True)
        ranked = projection_eviction.rank_from_usage_signal(graph, reading, tenant=tenant[0])
        assert {row.key for row in ranked if row.label == "source"
                and row.heat > projection_eviction.PRODUCTION_HOT_FLOOR} == {s["id"] for s in sources}

    report = _evict_batch(eviction_sdk, tenant, events, keys, before=check_resident)
    assert report.removed == len(keys), report
    check_windows("faulted-in")
    with closing(pytest.importorskip("psycopg2").connect(_record_app_dsn())) as conn:
        refill = [rs.read_point(conn, org_id=tenant[0], graph_id=tenant[1], point_id=pid)
                  for pid in ("withdrawn", "evidence")]
    graph._query("UNWIND $rows AS row CREATE (n:Point) SET n = row", {"rows": refill})
    check_windows()
    assert [row["id"] for row in search(query, limit=1)] == ["current"]
    dated = {r["id"]: r for r in search(query)}
    assert dated["past"]["valid_to"] == "2023-06-01"
    assert dated["future"]["valid_from"] == "2099-01-01"
    for family in ("source", "document"):
        hits = search("keelhaul", entity_type=family)
        assert {(h["id"], h["content"], h["point_kind"], h.get("residency")) for h in hits} == {
            (s["url"], s["title"], s.get("documentKind", s["sourceKind"]), "faulted-in")
            for s in sources if ("documentKind" in s) == (family == "document")}

    reading = usage_signal.refresh(path=usage_path, tenant=tenant[0], force=True)
    for source in sources:
        entry = reading.entry("Source", source["id"], tenant=tenant[0])
        assert entry and entry.serve_count == 2
        if source["id"] != source["url"]:
            assert reading.entry("Source", source["url"], tenant=tenant[0]) is None


def _resident_failure(dispatch, resident_timeout):
    def fail_resident(graph, verb, statement, *args, **kwargs):
        if "n.id, n.pointKind," in statement and "n.status" in statement:
            resident_timeout.set()
            raise TimeoutError("resident filters unavailable")
        return dispatch(graph, verb, statement, *args, **kwargs)
    return fail_resident


@pytest.mark.parametrize("reverse", [False, True])
def test_keyword_windows_and_corrections_follow_the_selected_point(eviction_sdk, tenant, reverse, monkeypatch):
    from threading import Event

    from tortoise import projection
    from tortoise.record_projection import replay

    graph = eviction_sdk._get_proj().g
    query = "what production database do we use for the billing ledger now?"
    points = [
        dict(id="past", content=query, status="live", validTo="2022-03-04"),
        dict(id="current", content="billing ledger database", status="live", validFrom="2024-06-01"),
    ]
    with closing(pytest.importorskip("psycopg2").connect(_record_app_dsn())) as conn:
        replay([dict(type="PointAdded", ts="2026-12-13T00:00:00Z", id=p["id"],
                     point=dict(p, pointKind="claim")) for p in points],
               conn, org_id=tenant[0], graph_id=tenant[1])
        conn.commit()

    points += [dict(id="past", content="obsolete", status="deprecated"),
               dict(id="current", content="retired", status="superseded", validTo="2021-02-03")]
    graph._query("UNWIND $rows AS row CREATE (n:Point) SET n = row SET n.pointKind = 'claim'",
                 {"rows": points[::-1] if reverse else points})
    graph._query("MATCH (n:Point {content:'retired'}) "
                 "CREATE (:Point {id:'unrelated'})-[:CORRECTS]->(n)")
    graph._query("MATCH (n:Point {id:'current',status:'live'}), (p:Point {id:'past',status:'live'}) "
                 "CREATE (n)-[:CORRECTS]->(p)")
    monkeypatch.setenv("TORTOISE_SEARCH_PROVENANCE", "1")
    graph._query("MATCH (n:Point {id:'current',status:'live'}), (old:Point {content:'retired'}) "
                 "CREATE (n)-[:extractedFrom {sourceVersion:'v1'}]->(:Source {url:'own',contentHash:'v1'}), "
                 "(n)-[:extractedFrom {sourceVersion:'v1'}]->(:Source {url:'also-own',contentHash:'v1'}), "
                 "(old)-[:extractedFrom {sourceVersion:'v1'}]->(:Source {url:'other',contentHash:'v2'})")
    search = eviction_sdk.search_knowledge
    assert [h["id"] for h in search(query, scope="current", limit=1)] == ["current"]
    for text in (query, "billing ledger"):
        hits = {h["id"]: h for h in search(text, scope="current", limit=2)}
        current, past = hits["current"], hits["past"]
        assert current["provenance"]["currency"] == "current"
        assert "fyi" not in current["provenance"]
        assert current["valid_from"] == "2024-06-01" and not current.get("valid_to")
        assert not current.get("superseded_by")
        assert [r["id"] for r in current["supersedes"]] == ["past"]
        assert [r["related_id"] for r in current["relationships"]] == ["past"]
        assert past["valid_to"] == "2022-03-04"
        assert past["superseded_by"]["id"] == "current"

    # Disclose every changed source of the selected Point, even when
    # the preliminary filter fails and hydration has to recover the page.
    graph._query("MATCH (s:Source) WHERE s.url IN ['own', 'also-own'] SET s.contentHash='v2'")
    timeout = Event()
    monkeypatch.setattr(projection, "_dispatch_decided",
                        _resident_failure(projection._dispatch_decided, timeout))
    for size in (1, 2):
        timeout.clear()
        status = {}
        page = eviction_sdk._tortoise_fts_query(query, limit=size, read_status_out=status)
        assert timeout.is_set() and status["status"] == "degraded"
        assert [hit["id"] for hit in page] == ["current", "past"][:size]
        provenance = page[0]["provenance"]
        assert provenance["currency"] == "stale"
        assert sorted(link["source"] for link in provenance["fyi"]["sources"]) == ["also-own", "own"]


def test_fly_keyword_search_after_eviction(tenant, monkeypatch):
    """#15546 — exercise the deployed switches through ranking and hydration."""
    import asyncio
    from concurrent.futures import ThreadPoolExecutor
    from contextvars import copy_context
    from threading import Event

    from tests.test_13989_eviction_arming import _by_node_count, _fold
    from tools.projection_eviction_shadow import _unwind_create
    from tortoise import claim_class, hosted_api, projection
    from tortoise.extractor_v2 import search_graph
    from tortoise.projection_eviction import _open_record_probe, make_room
    from tortoise.record_projection import replay
    from tortoise.residency import clear_residency
    from tortoise.retrieval import DEFAULT_POOL_SIZE
    from tortoise.search_engine import run_fts_query

    fly = tomllib.loads((Path(__file__).parents[1] / "fly.toml").read_text())["env"]
    for key in ("TORTOISE_RESIDENCY", "TORTOISE_RECORD_TEXT_LEG",
                "TORTOISE_GRAPH_FULLTEXT_INDEX"):
        monkeypatch.setenv(key, fly.get(key, ""))
    monkeypatch.setenv("TORTOISE_RECORD_DSN", _record_app_dsn())
    query = "dhow nungwi"
    needle = "dhow nungwi charter canvas"
    residents = [{"id": f"warm{i}", "content": "dhow sailing"}
                 for i in range(DEFAULT_POOL_SIZE)]
    cold_point = {"id": "cold", "content": needle, "claimClass": "derived", "session_id": "SS11"}
    points = [*residents, cold_point]
    with closing(_sdk(tenant)) as sdk:
        sdk._bind_record_tenant(*tenant)
        proj = sdk._get_proj()
        _unwind_create(proj, "UNWIND $rows AS r CREATE (:Point {id:r.id, content:r.content, "
                       "pointKind:'claim', status:'live'})", residents)
        _unwind_create(proj, "UNWIND $rows AS r CREATE (:Point {id:r.id, content:r.content, "
                       "pointKind:'claim', status:'live', claimClass:r.claimClass, "
                       "session_id:r.session_id})", [cold_point])
        # A graph-only closure may be newer than the last journal snapshot.
        lag = {"id": "lag", "content": "charter charter availability"}
        _unwind_create(proj, "UNWIND $rows AS r CREATE (:Point {id:r.id, content:r.content, "
                       "pointKind:'claim', status:'live', isClosed:true})", [lag])
        changed = {"id": "sess_t7", "content": "canvas canvas quay"}
        revised = {"id": "sess_t8", "content": "harbor harbor"}
        _unwind_create(proj, "UNWIND $rows AS r CREATE (:Point {id:r.id, content:r.content, "
                       "pointKind:r.kind, status:r.status})",
                       [{**changed, "kind": "decision", "status": "live"},
                        {**revised, "kind": "event", "status": "draft"}])
        with closing(pytest.importorskip("psycopg2").connect(_record_app_dsn())) as conn:
            ended = [{"id": "ended", "status": "retracted"},
                     {"id": "legacy", "outdated": True},
                     {"id": "closed", "isClosed": True},
                     {"id": "terminal", "pipelineSlot": "terminal"}]
            prior = {"id": "prior", "content": "charter charter charter"}
            # The record still matches the claim filter and the transcript
            # prefix, while the projection now carries a live decision.
            older = {**changed, "content": "[user] canvas canvas quay", "status": "draft",
                     "claimClass": "derived", "session_id": "stale"}
            cold_hits = [
                {"id": "cap-a", "content": "keel keel keel rigging rigging rigging"},
                {"id": "cap-b", "content": "keel keel rigging rigging"},
                {"id": "cap-c", "content": "rigging winch"},
                {"id": "cap-d", "content": "winch"},
                {"id": "cap-e", "content": "winch winch", "claimClass": "derived"},
                {"id": "sess_t0", "pointKind": "event", "content": "skiff skiff dinghy dinghy"},
                {"id": "sess_t1", "content": "[user] skiff skiff"},
                {"id": "sess_t2", "content": "skiff mooring ballast dinghy"},
                {"id": "other_t0", "pointKind": "event", "content": "[user] skiff"},
                {"id": "draft", "status": "draft", "content": "mooring mooring"},
                {"id": "withdrawn", "status": "retracted", "content": "ballast ballast"},
                {"id": "logbook", "content": "logbook logbook", "claimClass": "derived",
                 "sessionId": "SS12", "session_id": "older"},
                {"id": "logentry", "content": "logbook", "sessionId": "bad] tag",
                 "session_id": "SS13"},
                {"id": "SS14_t9", "content": "compass", "sessionId": 42},
                {"id": "portside", "content": "portside tack"},
                {"id": "middle", "content": "tack"},
                {"id": "late", "content": "tack"},
                {"id": "low", "content": "seabreeze seabreeze seabreeze"},
                {"id": "high", "content": "seabreeze"},
                {"id": "refilled", "content": "midstream", "claimClass": "derived"},
                {"id": "fleeting", "content": "sextant"},
                {"id": "starboard", "content": "starboard tack"},
            ]
            events = [{"type": "PointAdded", "ts": "2026-12-13T00:00:00Z",
                       "id": p["id"], "point": {"pointKind": "claim", "status": "live",
                                                "content": "charter schedule", **p}}
                      for p in [*points, lag, older, revised, *ended, prior, *cold_hits]]
            events.append({"type": "PointSuperseded", "ts": "2026-12-13T00:01:00Z",
                           "id": "prior", "new_id": "cold"})
            events.extend([
                {"type": "EventRecorded", "ts": "2026-12-13T00:02:00Z",
                 "id": "untitled", "eventKind": "meeting", "subject": "windlass inspection"},
                {"type": "EventRecorded", "ts": "2026-12-13T00:03:00Z",
                 "id": "titled", "eventKind": "meeting", "subject": "windlass repair",
                 "name": "deck maintenance"},
            ])
            replay(events, conn, org_id=tenant[0], graph_id=tenant[1])
            conn.commit()

        def claim_hits(text, wanted, **options):
            rows = sdk._tortoise_fts_query(text, claim_class=wanted, limit=1,
                                           _lexical_only=True, **options)
            return [(row["id"], row.get("claim_class"), row.get("sessionId")) for row in rows]

        before = claim_hits("nungwi", "derived")
        assert before == [("cold", "derived", "SS11")]
        assert claim_hits("nungwi", "asserted") == []
        probe, close = _open_record_probe(*tenant)
        try:
            assert probe is not None, "the test tenant's eviction lock is unavailable"
            sweep = make_room(proj, target_mb=len(residents) + 3, measure=_by_node_count(proj, 1),
                              record_probe=probe.read, before_delete=probe.verify,
                              folded=_fold(["cold"]), dry_run=False)
            assert sweep.removed == 1, sweep.as_dict()
        finally:
            close()

        # Explicit identity and provenance survive eviction. A higher-ranked
        # hit of the other class must not consume the only slot.
        assert (claim_hits("nungwi", "derived"), claim_hits("nungwi", "asserted")) == (before, [])
        # Record-only Events match either field and display the name when present.
        event_trace, event_status = [], {}
        event_hits = sdk._tortoise_fts_query(
            "windlass", entity_type="event", _lexical_only=True, _elevated_timeout_ms=5000,
            leg_trace=event_trace, read_status_out=event_status)
        assert {row["id"]: (row["content"], row["residency"]) for row in event_hits} == {
            "untitled": ("windlass inspection", "faulted-in"),
            "titled": ("deck maintenance", "faulted-in"),
        }, (event_status, event_trace)
        top = sdk._tortoise_fts_query("logbook", limit=1, _lexical_only=True)
        assert top[0]["id"] == "logbook" and "claim_class" not in top[0]
        assert claim_hits("logbook", "derived") == [("logbook", "derived", "SS12")]
        assert claim_hits("logbook", "asserted") == [("logentry", "asserted", "SS13")]
        assert claim_hits("compass", "asserted") == [("SS14_t9", "asserted", "")]
        assert claim_hits("quay", "asserted") == [("sess_t7", "asserted", "")]
        assert claim_hits("quay", "derived") == []

        # The graph closed two Points after the record was written. A
        # one-row server cap must not turn omitted residents into cold hits.
        _unwind_create(proj, "UNWIND $rows AS r CREATE (:Point {id:r.id, content:r.content, "
                       "pointKind:'claim', status:'live', confidence:0.95, "
                       "isClosed:r.closed, claimClass:r.cls})", [
            {"id": "cap-a", "content": "keel rigging", "closed": True, "cls": "asserted"},
            {"id": "cap-b", "content": "keel rigging", "closed": True, "cls": "asserted"},
            {"id": "cap-c", "content": "rigging winch resident", "closed": False, "cls": "derived"},
            {"id": "cap-d", "content": "winch resident", "closed": False, "cls": "derived"},
        ])
        dispatch = projection._dispatch_decided

        with monkeypatch.context() as capped:
            def one_row(*args, **kwargs):
                response = dispatch(*args, **kwargs)
                if hasattr(response, "result_set"):
                    response.result_set[:] = response.result_set[:1]
                return response

            capped.setattr(projection, "_dispatch_decided", one_row)
            closed_hits = sdk.search_knowledge("keel")
            single = sdk.search_knowledge("rigging", limit=1)
            # Two resident claims changed class. A third is record-only.
            derived = sdk._tortoise_fts_query("winch", claim_class="derived", limit=3,
                                               _lexical_only=True)
            observed = (closed_hits, [(r["id"], r["content"]) for r in single],
                        sorted((r["id"], r.get("claim_class")) for r in derived))
            assert observed == ([], [("cap-c", "rigging winch resident")],
                                [("cap-c", "derived"), ("cap-d", "derived"), ("cap-e", "derived")])

        # The public count and truncation marker must describe eligible
        # Points even when all candidates would fit on the requested page.
        # A full retrieval window cannot prove how many more would qualify.
        bounded = {}
        assert sdk._tortoise_fts_query("keel", pool_size=1, limit=10, _lexical_only=True,
                                       _truncation_out=bounded) == []
        assert bounded["truncated"] and "total_available" not in bounded, bounded

        resident_timeout = Event()

        fail_resident = _resident_failure(dispatch, resident_timeout)

        with monkeypatch.context() as hosted:
            hosted.setattr(hosted_api, "_data_sdk", lambda org: sdk)
            hosted.setattr(hosted_api, "_require_scope", lambda *args: None)
            hosted.setattr(sdk, "close", lambda: None)  # owned by the outer context

            async def pages(*, stalled=False):
                observed = {}
                for term, size in (("keel", 1), ("keel", 10), ("rigging", 2),
                                   ("rigging", 10), ("winch", 1)):
                    resident_timeout.clear()
                    body = await hosted_api.search(q=term, limit=size, org={})
                    if stalled:
                        assert resident_timeout.is_set(), (term, size)
                        assert body["status"] == "degraded", body
                    ids = [row["id"] for row in body["results"]]
                    if term == "rigging":
                        assert ids == ["cap-c"], body
                    if term == "winch":
                        assert len(ids) == 1 and ids[0] in {"cap-c", "cap-d", "cap-e"}, body
                    observed[term, size] = (body["count"], body["truncated"],
                                            body.get("total_available"))
                return observed

            expected_pages = {
                ("keel", 1): (0, False, None), ("keel", 10): (0, False, None),
                ("rigging", 2): (1, False, None), ("rigging", 10): (1, False, None),
                ("winch", 1): (1, True, 3),
            }
            assert asyncio.run(pages()) == expected_pages
            # Hydration can still check every candidate after the resident
            # query times out. Only the winch page actually drops a match.
            hosted.setattr(projection, "_dispatch_decided", fail_resident)
            assert asyncio.run(pages(stalled=True)) == expected_pages

        # Three lexical hits and one distinct vector hit fill the union,
        # but neither leg fills its window. Only cap-c and cap-d are live.
        with monkeypatch.context() as hybrid:
            hybrid.setenv("TORTOISE_EMBED_BACKING", "external")
            hybrid.setattr("tortoise.embed_seam.encode_query", lambda text: [1.0])
            hybrid.setattr("tortoise.sdk._record_vector_searcher",
                           lambda *args, **kwargs: lambda *a: [("cap-d", 0.95)])
            for lookup in (dispatch, fail_resident):
                hybrid.setattr(projection, "_dispatch_decided", lookup)
                resident_timeout.clear()
                marker = {}
                rows = sdk._tortoise_fts_query("rigging", limit=1, pool_size=4,
                                               _truncation_out=marker)
                assert resident_timeout.is_set() == (lookup is fail_resident)
                assert len(rows) == 1 and rows[0]["id"] in {"cap-c", "cap-d"}, rows
                assert marker["truncated"] and marker.get("total_available") == 2, marker

        # The graph can fill even the candidate pool with partial matches.
        warm = run_fts_query(proj.g, query, entity_type="point", limit=len(residents))
        assert len(warm) == len(residents) and all(pid != "cold" for pid, _ in warm)
        page = sdk.search_knowledge(query, limit=5)
        assert any(row["id"] == "cold" and row["content"] == needle
                   and row.get("residency") == "faulted-in"
                   and row.get("servedFrom") == "record"
                   and row.get("fallbackReason") == "record-not-resident"
                   for row in page), page
        # The record alone knows these points' kinds and lifecycle markers.
        claims = sdk.search_knowledge("nungwi", kind="claim")
        assert any(r["id"] == "cold" for r in claims), claims
        assert all(r["id"] != "cold" for r in sdk.search_knowledge("nungwi", kind="decision"))
        scoped = sdk._tortoise_fts_query("canvas", kind="claim", limit=1, _lexical_only=True)
        assert [r["id"] for r in scoped] == ["cold"], scoped
        # Capture and Volunteer exclude rows from the fused pool before paging.
        # A matching ID alone isn't a transcript marker. Other sessions survive.
        priors = search_graph(sdk, {"points": [{"content": "skiff"}]}, "", session_id="sess")
        assert not priors["degraded"], priors

        def first(text, limit=1, **filters):
            rows = sdk._tortoise_fts_query(text, limit=limit, _lexical_only=True, **filters)
            return [row["id"] for row in rows]

        def stalled_page(text, **filters):
            with monkeypatch.context() as stalled:
                stalled.setattr(projection, "_dispatch_decided", fail_resident)
                status = {}
                ids = first(text, read_status_out=status, **filters)
                return ids, status["status"]

        # A newer graph decision outranks the record-only claim. Even if
        # the resident lookup stalls, the claim must get the only slot.
        assert stalled_page("canvas", kind="claim") == (["cold"], "degraded")
        # With many eligible hits, the ranked first page still has one row.
        assert stalled_page(query, kind="claim") == (["cold"], "degraded")

        # The record-only leader lacks confidence. A timeout must not
        # promote a confident runner-up from outside the ranked page.
        assert first("winch") == ["cap-e"]
        assert set(first("winch", limit=3, min_confidence=0.7)) == {"cap-c", "cap-d"}
        for size in (1, 2):
            healthy, timed_out = {}, {}
            ids = first("winch", limit=size, min_confidence=0.7, _truncation_out=healthy)
            assert len(ids) == size - 1 and "cap-e" not in ids, ids
            resident_timeout.clear()
            result = stalled_page("winch", limit=size, min_confidence=0.7,
                                  _truncation_out=timed_out)
            assert resident_timeout.is_set() and result == (ids, "degraded"), result
            for marker in (healthy, timed_out):
                assert marker["truncated"] and marker.get("total_available") == 3, marker

        assert first("mooring") == ["draft"]
        assert first("dinghy") == ["sess_t0"]
        assert first("dinghy", exclude_turn_echo_session="sess") == ["sess_t2"]
        assert first("harbor") == ["sess_t8"]
        assert first("harbor", exclude_status=["draft"]) == []
        assert first("harbor", exclude_turn_echo_session="sess") == []
        assert first("ballast", include_terminal=True) == ["withdrawn"]
        observed = {
            "capture": {p["id"] for p in priors["points"]},
            "current": first("mooring", exclude_status=["draft"]),
            "history": first("ballast", include_terminal=True,
                             exclude_status=["retracted", "draft"]),
            "resident": first("quay", exclude_status=["draft"], exclude_turn_echo_session="sess"),
        }
        assert observed == {"capture": {"sess_t2", "other_t0"}, "current": ["sess_t2"],
                            "history": ["sess_t2"], "resident": ["sess_t7"]}
        # An unavailable residency probe is not proof the Point is absent.
        with monkeypatch.context() as stalled:
            def fail_resident_lookup(*args, **kwargs):
                raise TimeoutError("resident lookup unavailable")

            stalled.setattr(type(proj.g), "ro_query", fail_resident_lookup)
            assert first("quay", exclude_status=["draft"],
                         exclude_turn_echo_session="sess") == ["sess_t7"]
        # A filter timeout still leaves the SDK able to hydrate current graph
        # values. A newer draft turn must not leak through either exclusion.
        with monkeypatch.context() as stalled:
            def fail_filter(graph, verb, statement, *args, **kwargs):
                if ("statuses" in (kwargs.get("params") or {})
                        or ("n.id, n.pointKind," in statement and "n.content" in statement)
                        or "coalesce(n.claimClass" in statement):
                    raise TimeoutError("filter read unavailable")
                return dispatch(graph, verb, statement, *args, **kwargs)

            stalled.setattr(projection, "_dispatch_decided", fail_filter)
            stalled.setattr("tortoise.search_engine.fetch_point_epistemic_state",
                            lambda *args, **kwargs: {})
            assert first("quay", exclude_status=["draft"],
                         exclude_turn_echo_session="sess") == ["sess_t7"]
            assert (first("harbor", exclude_status=["draft"]),
                    first("harbor", exclude_turn_echo_session="sess")) == ([], [])
            assert claim_hits("nungwi", "asserted") == []
            after_timeout = claim_hits("logbook", "asserted")
            assert claim_hits("canvas", "derived") == [("cold", None, "SS11")]
            assert first("mooring", exclude_status=["draft"]) == ["sess_t2"]
            assert first("dinghy", exclude_turn_echo_session="sess") == ["sess_t2"]

        # A refill can race the read. Never attach the record's older class
        # to the graph content that arrived after the class lookup.
        with monkeypatch.context() as refill:
            lookup = claim_class.classes_for_ids

            def refill_after_lookup(graph, ids):
                classes = lookup(graph, ids)
                if "refilled" in ids:
                    _unwind_create(proj, "UNWIND $rows AS r CREATE (:Point {id:r.id, content:r.content, "
                                   "pointKind:'claim', status:'live', claimClass:'derived', sessionId:'SS16'})",
                                   [{"id": "refilled", "content": "midstream resident"}])
                    return classes
                _unwind_create(proj, "UNWIND $rows AS r CREATE (:Point {id:r.id, content:r.content, "
                               "pointKind:'decision', status:'live'})",
                               [{"id": "logbook", "content": "logbook resident"}])
                return classes

            refill.setattr(claim_class, "classes_for_ids", refill_after_lookup)
            after_refill = claim_hits("logbook", "derived")
            same_class = claim_hits("midstream", "derived")
        assert (after_timeout, after_refill) == ([("logentry", None, "SS13")], [])
        assert same_class == [("refilled", "derived", "SS16")]
        assert claim_hits("logbook", "asserted") == [("logbook", "asserted", "")]
        _unwind_create(proj, "UNWIND $rows AS r CREATE (:Point {id:r.id, content:r.content, "
                       "pointKind:'claim', status:'live', claimClass:'derived', sessionId:'SS15'})",
                       [{"id": "logbook", "content": "logbook derived"}])
        assert claim_hits("logbook", "derived") == [("logbook", "derived", "SS15")]
        assert claim_hits("logbook", "asserted") == [("logbook", "asserted", "")]
        # No single resident is both asserted and a claim. The eligible
        # record-only runner-up must get the slot.
        combined = claim_hits("logbook", "asserted", kind="claim")
        assert combined == [("logentry", "asserted", "SS13")]
        # Two graph nodes can share one logical ID. The lifecycle must
        # describe the selected content, regardless of insertion order.
        live = {"content": "current", "cls": "asserted", "status": "live",
                "ended": False, "slot": "active"}
        retired = {"content": "withdrawn", "cls": "derived", "status": "retracted",
                   "ended": True, "slot": "terminal"}
        healthy = _healthy_keyword_query(sdk)
        for key, pair in (("portside", [live, retired]), ("starboard", [retired, live])):
            _unwind_create(proj, "UNWIND $rows AS r CREATE (:Point {id:r.id, content:r.content, "
                           "pointKind:'claim', claimClass:r.cls, status:r.status, "
                           "confidence:CASE WHEN r.ended THEN 0.95 ELSE 0.1 END, "
                           "isClosed:r.ended, outdated:r.ended, pipelineSlot:r.slot})",
                           [{"id": key, **row} for row in pair])
            current = [("current", "live", False, False, "active")]
            withdrawn = [("withdrawn", "retracted", True, True, "terminal")]
            for filters, expected in (
                ({}, current),
                ({"claim_class": "asserted"}, current),
                ({"claim_class": "derived"}, []),
                ({"claim_class": "derived", "include_terminal": True}, withdrawn),
                ({"include_terminal": True, "exclude_status": ["retracted"]}, current),
            ):
                hits = healthy(key, _lexical_only=True, limit=1, **filters)
                assert [h["ep"]["confidence_mean"] for h in hits] == [
                    0.95 if item[0] == "withdrawn" else 0.1 for item in expected]
                assert [(h["content"], h["status"], h.get("outdated", False),
                         h.get("isClosed", False), h.get("pipelineSlot")) for h in hits] == expected, (
                    key, filters, hits)
            with monkeypatch.context() as floor:
                floor.setattr(sdk, "_tortoise_fts_query", healthy)
                assert first(key, min_confidence=0.7) == []
                assert first(key, min_confidence=0.7, include_terminal=True,
                             claim_class="derived") == [key]
        _unwind_create(proj, "UNWIND $rows AS r CREATE (:Point {id:r.id, content:'tack', "
                       "pointKind:'claim', status:'live', confidence:0.55})", [{"id": "middle"}])
        # A server row limit must not hide eligible siblings from either
        # the confidence floor or ranking. The fourth hit is record-only.
        with monkeypatch.context() as capped:
            capped.setattr(projection, "_dispatch_decided", one_row)
            capped.setattr(sdk, "_tortoise_fts_query", healthy)
            ranked = sdk.search_knowledge("tack", limit=4, order_by="confidence")
            filtered = sdk.search_knowledge("tack", limit=4, order_by="graph", min_confidence=0.05)
            assert [r["ep"]["confidence_mean"] for r in ranked] == [0.55, 0.1, 0.1, None]
            assert {r["id"]: r["graph_ranking"].get("confidence") for r in filtered} == {
                "middle": 0.55, "portside": 0.1, "starboard": 0.1,
            }
        from tortoise.ranking import GraphRanker

        class BeliefBoost(GraphRanker):
            def graph_boost(self, result, signals):
                return signals.get("confidence") or 0.0

        class ForwardingRanker:
            context = None

            def forward(self, method, *args, **kwargs):
                # A worker may inherit its context on the first request and
                # reuse it when the next search supplies a different batch.
                if self.context is None:
                    self.context = copy_context()
                with ThreadPoolExecutor(max_workers=1) as worker:
                    return worker.submit(self.context.run, method, *args, **kwargs).result()

            def rerank(self, rows, *, entity_type, query):
                return self.forward(GraphRanker(proj).rerank, rows, entity_type=entity_type, query=query)

            def _fetch_signals(self, ids, entity_type):
                # A custom reader may return a cached superset of the requested IDs.
                assert "late" not in ids
                signals = self.forward(GraphRanker(proj)._fetch_signals, ids, entity_type)
                return signals | {"late": {"confidence": 0.99, "has_prior": True}}

        for ranker in (None, BeliefBoost(proj), ForwardingRanker()):
            ordered = healthy("tack", _lexical_only=True, limit=4,
                              order_by="confidence", graph_ranker=ranker)
            assert [r["ep"]["confidence_mean"] for r in ordered] == [0.55, 0.1, 0.1, None]
            assert "informed_order" not in ordered[-1]["ep"]
            graph_order = healthy("tack", _lexical_only=True, limit=4,
                                  order_by="graph", graph_ranker=ranker)
            assert {r["id"]: r["graph_ranking"].get("confidence") for r in graph_order} == {
                "portside": 0.1, "starboard": 0.1, "middle": 0.55, "late": None,
            }
        # The displayed scores round to the same value. Sort on persisted
        # precision even when the separate EP decoration is unavailable.
        _unwind_create(proj, "UNWIND $rows AS r CREATE (:Point {id:r.id, content:r.id, "
                       "pointKind:'claim', status:'live', confidence:r.score})",
                       [{"id": "low", "score": 0.55001}, {"id": "high", "score": 0.55004}])
        assert first("seabreeze") == ["low"]
        with monkeypatch.context() as stalled:
            def fail_annotation(graph, verb, statement, *args, **kwargs):
                if "AS impl_count" in statement and "AS nand_count" in statement:
                    raise TimeoutError("EP annotation unavailable")
                return dispatch(graph, verb, statement, *args, **kwargs)

            for timeout in (False, True):
                if timeout:
                    stalled.setattr(projection, "_dispatch_decided", fail_annotation)
                ranked = sdk._tortoise_fts_query(
                    "seabreeze", _lexical_only=True, limit=2, order_by="confidence")
                assert [r["id"] for r in ranked] == ["high", "low"]
                if timeout:
                    assert all("ep" not in r for r in ranked)
                else:
                    assert all(r["ep"].get("informed_order") == "consulted" for r in ranked)
        with monkeypatch.context() as stalled:
            content_dispatch = dispatch

            def fail_content(graph, verb, statement, *args, **kwargs):
                if "OPTIONAL MATCH (sess:Session)" in statement:
                    raise TimeoutError("Point contents unavailable")
                return content_dispatch(graph, verb, statement, *args, **kwargs)

            stalled.setattr(projection, "_dispatch_decided", fail_content)
            for term, filters in (("quay", {"claim_class": "asserted"}),
                                  ("portside", {"kind": "claim"}), ("nungwi", {})):
                status = {}
                unknown = {}
                assert first(term, read_status_out=status, _truncation_out=unknown, **filters) == []
                assert status["status"] == "degraded", (term, status)
                assert unknown["truncated"] and "total_available" not in unknown, (term, unknown)
            # With both reads unavailable, the empty page proves nothing.
            content_dispatch = fail_resident
            unknown = {}
            assert first("rigging", _truncation_out=unknown) == []
            assert unknown["truncated"] and "total_available" not in unknown, unknown
        assert {r["id"] for r in sdk.search_knowledge("charter")} == {"cold"}
        # Only one of two siblings is a transcript. Selecting a non-echo
        # must not depend on which row the graph returns first.
        for index, kinds in enumerate((("event", "decision"), ("decision", "event"))):
            token = ("binnacle", "halliard")[index]
            key = f"sess_t{90 + index}"
            _unwind_create(proj, "UNWIND $rows AS r CREATE (:Point {id:r.id, content:r.content, "
                           "pointKind:r.kind, status:'live'})", [
                {"id": key, "kind": k, "content": ("[user] " if k == "event" else "") + token}
                for k in kinds])
            selected = sdk._tortoise_fts_query(token, kind="decision", limit=1,
                                               exclude_turn_echo_session="sess", _lexical_only=True)
            assert [(r["id"], r["content"]) for r in selected] == [(key, token)]
        assert [r["id"] for r in sdk.search_knowledge("charter", limit=1)] == ["cold"]
        history = {r["id"]: r for r in sdk.search_knowledge("charter", scope="all")}
        assert list(history).index("cold") < list(history).index("prior")
        assert history["prior"]["superseded_by"]["id"] == "cold"
        assert history["lag"]["isClosed"]
        for state in ended:
            assert state.items() <= history[state["id"]].items()
        # Losing optional graph annotations must never resurrect a closed hit.
        with monkeypatch.context() as no_state:
            no_state.setattr("tortoise.search_engine.fetch_point_epistemic_state",
                             lambda *args, **kwargs: {})
            assert {r["id"] for r in sdk.search_knowledge("charter")} == {"cold"}

        # Isolate the keyword leg so a missing embedder cannot degrade an honest miss.
        def keyword(text, **options):
            status = {}
            rows = sdk._tortoise_fts_query(text, _lexical_only=True, read_status_out=status, **options)
            return rows, status["status"]

        cold, status = keyword("nungwi")
        assert cold[0]["content"] == needle and status == "available"
        marker = {}
        assert keyword("absentword", _truncation_out=marker) == ([], "empty")
        assert not marker["truncated"], marker
        assert sdk.search_knowledge("absentword") == []

        # #16294: status alone must distinguish an answered miss from a
        # failed lookup of the only match, even without residency reporting.
        with monkeypatch.context() as reporting:
            reporting.setenv("TORTOISE_READ_STATUS", "1")
            reporting.setenv("TORTOISE_RESIDENCY", "0")
            assert keyword("absentword") == ([], "empty")
            with monkeypatch.context() as outage:
                def unavailable(*args, **kwargs):
                    raise TimeoutError("record unavailable")

                outage.setattr("tortoise.record_lexical.text_search", unavailable)
                status_only = {}
                assert sdk._tortoise_fts_query(
                    "nungwi", _lexical_only=True, read_status_out=status_only) == []
                assert status_only["status"] == "degraded" and "residency" not in status_only
            recovered, status = keyword("nungwi")
            assert ([hit["id"] for hit in recovered], status) == (["cold"], "available")

        # A vector-only hit ranks above the lexical match. Only the query
        # encoder is fixed here. Both legs read the tenant's real record.
        closed_vec = [1.0, 0.0] + [0.0] * 382
        open_vec = [0.0, 1.0] + [0.0] * 382
        missing_vec = [0.0, 0.0, 1.0] + [0.0] * 381
        vectors = [
            {"id": "shut", "content": "retired", "embedding": closed_vec, "isClosed": True},
            {"id": "sess_t3", "content": "[user] afloat", "embedding": open_vec,
             "status": "draft", "claimClass": "derived"},
            {"id": "unresolved", "embedding": missing_vec},
        ]
        # Distinct vector leaders let each read start cold on the same tenant.
        refills = [
            {"id": f"refill-{axis}", "content": "ocean", "claimClass": "derived",
             "embedding": [0.0] * axis + [1.0] + [0.0] * (383 - axis)}
            for axis in (3, 4, 5, 6, 7, 8)
        ]
        vectors.extend(refills)
        with closing(pytest.importorskip("psycopg2").connect(_record_app_dsn())) as conn:
            replay([{"type": "PointAdded", "ts": "2026-12-13T00:02:00Z", "id": p["id"],
                     "point": {"pointKind": "claim", "status": "live", **p}} for p in vectors],
                   conn, org_id=tenant[0], graph_id=tenant[1], start_seq=len(events) + 1)
            conn.commit()

        with monkeypatch.context() as hybrid:
            hybrid.setenv("TORTOISE_EMBED_BACKING", "external")
            hybrid.setenv("TORTOISE_VECTOR_MIN_SIMILARITY", "0.9")
            embeddings = {"nungwi": closed_vec, "portside": open_vec, "compass": missing_vec,
                          "rigging": open_vec}
            hybrid.setattr("tortoise.embed_seam.encode_query", embeddings.__getitem__)

            def mixed(term, size=1, *, unresolved=False, **filters):
                resident_timeout.clear()
                marker, status = {}, {}
                rows = sdk._tortoise_fts_query(term, limit=size, _truncation_out=marker,
                                               read_status_out=status, **filters)
                degraded = resident_timeout.is_set() or unresolved
                assert status["status"] == ("degraded" if degraded else "available"), (term, status)
                return ([(r["id"], r.get("claim_class")) for r in rows],
                        marker["truncated"], marker.get("total_available"))

            assert mixed("nungwi", include_terminal=True) == ([("shut", None)], True, 2)
            # A confidence timeout supplies no evidence for a positive floor.
            # With the floor off, both lexical and vector hits still qualify.
            with monkeypatch.context() as unavailable:
                def fail_confidence(graph, verb, statement, *args, **kwargs):
                    if "AS impl_count" in statement and "AS nand_count" in statement:
                        raise TimeoutError("confidence unavailable")
                    return dispatch(graph, verb, statement, *args, **kwargs)

                unavailable.setattr(projection, "_dispatch_decided", fail_confidence)
                assert set(first("winch", limit=3)) == {"cap-c", "cap-d", "cap-e"}
                status = {}
                assert first("winch", limit=3, min_confidence=0.7, read_status_out=status) == []
                assert status["status"] == "degraded"
                assert mixed("portside", min_confidence=0.7, unresolved=True) == ([], True, None)
            for lookup in (dispatch, fail_resident):
                hybrid.setattr(projection, "_dispatch_decided", lookup)
                for term, options, expected in (
                    ("nungwi", {}, ([("cold", None)], False, None)),
                    ("nungwi", {"size": 10}, ([("cold", None)], False, None)),
                    ("portside", {"kind": "claim"}, ([("sess_t3", None)], True, None)),
                    ("portside", {"claim_class": "derived"}, ([("sess_t3", "derived")], False, None)),
                    ("portside", {"claim_class": "asserted"}, ([("portside", "asserted")], False, None)),
                    ("portside", {"exclude_status": ["draft"]}, ([("portside", None)], False, None)),
                    ("portside", {"exclude_turn_echo_session": "sess"}, ([("portside", None)], False, None)),
                    ("compass", {"unresolved": True}, ([("SS14_t9", None)], True, None)),
                ):
                    actual = mixed(term, **options)
                    assert resident_timeout.is_set() == (lookup is fail_resident)
                    assert actual == expected, (term, options, actual)

            # A refill between filtering and hydration can disqualify the
            # leader. Both the page and its count must reflect that change.
            def refill_page(vector, size, wanted=None, term="nungwi"):
                with monkeypatch.context() as race:
                    race.setitem(embeddings, term, vector["embedding"])
                    race.setattr(projection, "_dispatch_decided", dispatch)
                    before = mixed(term, size, claim_class=wanted)

                    def refill(graph, verb, statement, *args, **kwargs):
                        if "OPTIONAL MATCH (sess:Session)" in statement:
                            race.setattr(projection, "_dispatch_decided", dispatch)
                            _unwind_create(proj, "UNWIND $rows AS r CREATE (:Point {id:r.id, "
                                           "content:r.content, pointKind:'claim', status:'live', "
                                           "isClosed:r.closed, claimClass:r.cls})",
                                           [{"id": vector["id"], "content": "ocean resident",
                                             "closed": wanted is None, "cls": "asserted" if wanted else "derived"}])
                        return dispatch(graph, verb, statement, *args, **kwargs)

                    race.setattr(projection, "_dispatch_decided", refill)
                    marker, status = {}, {}
                    rows = sdk._tortoise_fts_query(term, limit=size, claim_class=wanted,
                                                   _truncation_out=marker, read_status_out=status)
                    return before, [r["id"] for r in rows], marker, status["status"]

            # A newer resident closure overrides an otherwise eligible vector
            # even when only the vector leg uses the record.
            with monkeypatch.context() as graph_text:
                graph_text.setenv("TORTOISE_RECORD_TEXT_LEG", "0")
                graph_text.setattr(projection, "_dispatch_decided", dispatch)
                resident_runner = refill_page(vectors[1], 1, term="rigging")
                assert mixed("rigging") == ([("cap-c", None)], False, None)

            complete = {"truncated": False, "_exact": True}
            assert [refill_page(refills[0], 1), refill_page(refills[1], 10),
                    refill_page(refills[2], 1, "derived"), resident_runner] == [
                (([("refill-3", None)], True, 2), ["cold"], complete, "available"),
                (([("refill-4", None), ("cold", None)], False, None), ["cold"], complete, "available"),
                (([("refill-5", "derived")], True, None), ["cold"], {"truncated": False, "_exact": False},
                 "available"),
                (([("sess_t3", None)], True, 2), ["cap-c"], complete, "available"),
            ]

            # A refill after the content read cannot lend a new resident's
            # confidence to the older record body that actually won the page.
            def check_late_refill(vector, floor, ranker=None):
                with monkeypatch.context() as race:
                    race.setitem(embeddings, "nungwi", vector["embedding"])
                    refilled = Event()

                    def refill_after_read(graph, verb, statement, *args, **kwargs):
                        answer = dispatch(graph, verb, statement, *args, **kwargs)
                        if "OPTIONAL MATCH (sess:Session)" in statement and not refilled.is_set():
                            refilled.set()
                            _unwind_create(proj, "UNWIND $rows AS r CREATE (:Point {id:r.id, "
                                           "content:'new resident', pointKind:'claim', status:'live', "
                                           "isClosed:true, confidence:0.95})", [{"id": vector["id"]}])
                        return answer

                    race.setattr(projection, "_dispatch_decided", refill_after_read)
                    status = {}
                    rows = sdk._tortoise_fts_query("nungwi", limit=1, min_confidence=floor,
                                                   order_by="graph", graph_ranker=ranker, read_status_out=status)
                    assert refilled.is_set()
                    if floor:
                        assert rows == []
                        assert status["status"] != "degraded"
                    else:
                        assert [(r["id"], r["content"], r["ep"]["ep_state"], r["ep"]["confidence_mean"])
                                for r in rows] == [(vector["id"], "ocean", "absent", None)]
                        assert "confidence" not in rows[0]["graph_ranking"]

            check_late_refill(refills[3], 0.0)
            check_late_refill(refills[4], 0.7)
            check_late_refill(refills[5], 0.0, ForwardingRanker())

            # The record disappears after retrieval. The cached lexical
            # match survives, but the unresolved vector hit keeps the total unknown.
            entered, release, finished = Event(), Event(), Event()

            def lose_record(*args, **kwargs):
                entered.set()
                release.wait(5)
                finished.set()
                raise TimeoutError("record unavailable after retrieval")

            def disconnect_after_retrieval(graph, verb, statement, *args, **kwargs):
                if "n.id, n.pointKind," in statement and "n.status" in statement:
                    hybrid.setattr(rs, "open_record", lose_record)
                return dispatch(graph, verb, statement, *args, **kwargs)

            hybrid.setattr(projection, "_dispatch_decided", disconnect_after_retrieval)
            try:
                assert mixed("nungwi", unresolved=True) == ([("cold", None)], True, None)
                assert entered.is_set() and not finished.is_set()
            finally:
                release.set()
            assert finished.wait(2)

        # Even a graph-only search can fault in a Point evicted after FTS.
        with monkeypatch.context() as graph_only:
            graph_only.setenv("TORTOISE_RECORD_TEXT_LEG", "0")
            _unwind_create(proj, "UNWIND $rows AS r CREATE (:Point {id:r.id, "
                           "content:'sextant', pointKind:'claim', status:'live'})", [{"id": "fleeting"}])
            assert first("sextant") == ["fleeting"]
            switched = Event()

            def evict_then_refill(graph, verb, statement, *args, **kwargs):
                if "OPTIONAL MATCH (sess:Session)" not in statement or switched.is_set():
                    return dispatch(graph, verb, statement, *args, **kwargs)
                switched.set()
                graph_only.setattr(projection, "_dispatch_decided", dispatch)
                _unwind_create(proj, "UNWIND $rows AS r MATCH (p:Point {id:r.id}) DETACH DELETE p",
                               [{"id": "fleeting"}])
                result = dispatch(graph, verb, statement, *args, **kwargs)
                _unwind_create(proj, "UNWIND $rows AS r CREATE (:Point {id:r.id, content:'new', "
                               "pointKind:'claim', isClosed:true, confidence:0.95})", [{"id": "fleeting"}])
                return result

            graph_only.setattr(projection, "_dispatch_decided", evict_then_refill)
            assert first("sextant", min_confidence=0.7) == []
            assert switched.is_set()

        # Losing the record after ranking must not cost a one-slot page.
        open_record = rs.open_record
        online = True

        def disconnect(*args, **kwargs):
            nonlocal online
            if not online:
                raise ConnectionError("offline after ranking")
            online = False
            return open_record(*args, **kwargs)

        monkeypatch.setattr(rs, "open_record", disconnect)
        page = sdk._tortoise_fts_query(query, _lexical_only=True, limit=1)
        assert page and page[0]["content"] == needle, page

        # With the record offline, the graph must apply all filters to
        # one row before paging. Neither sibling qualifies on its own.
        _unwind_create(proj, "UNWIND $rows AS r CREATE (:Point {id:r.id, content:r.content, "
                       "pointKind:'claim', claimClass:r.cls, status:r.status})", [
            {"id": "mixed", "content": "rough draft", "cls": "asserted", "status": "draft"},
            {"id": "mixed", "content": "marina moorage", "cls": "derived", "status": "live"},
            {"id": "safe", "content": "marina sailing club", "cls": "asserted", "status": "live"},
        ])
        assert first("marina moorage") == ["mixed"]
        allowed = sdk._tortoise_fts_query("marina moorage", claim_class="asserted",
                                          exclude_status=["draft"], _lexical_only=True, limit=1)
        assert [(h["id"], h["isClosed"]) for h in allowed] == [("safe", False)]
        graph_page = stalled_page("marina moorage", claim_class="asserted", exclude_status=["draft"])
        assert graph_page == (["safe"], "degraded")

        # The offline record holds cap-e and the only nungwi match. Even a
        # fully hydrated graph page cannot establish coverage of either set.
        unknown = {}
        resident_timeout.clear()
        ids, status = stalled_page("winch", _truncation_out=unknown)
        assert resident_timeout.is_set() and status == "degraded"
        assert len(ids) == 1 and ids[0] in {"cap-c", "cap-d"}, ids
        assert unknown["truncated"] and "total_available" not in unknown, unknown
        unknown = {}
        assert first("nungwi", _truncation_out=unknown) == []
        assert unknown["truncated"] and "total_available" not in unknown, unknown

        # A hung connection must leave room for the graph in the same read.
        def during_stall(term, **options):
            entered, release, finished = Event(), Event(), Event()

            def unavailable(*args, **kwargs):
                entered.set()
                release.wait(5)
                finished.set()
                raise ConnectionError("record offline")

            monkeypatch.setattr(rs, "open_record", unavailable)
            try:
                result = keyword(term, **options)
                assert entered.is_set() and not finished.is_set()
            finally:
                release.set()
            assert finished.wait(2)
            return result

        fallback, _ = during_stall(query)
        assert fallback and all(row["content"] == "dhow sailing"
                                and row["match_source"] == "fts" for row in fallback)
        trace = []
        assert during_stall("windlass", entity_type="event", leg_trace=trace) == ([], "degraded"), trace
        assert any(entry.get("reason") == "record_text_declined" for entry in trace), trace
        assert keyword("nungwi") == ([], "degraded")
        # With no declaration, arming itself tells the router to ask Postgres.
        assert clear_residency(proj.g)
        assert keyword("nungwi") == ([], "degraded")


def test_talking_points_index_under_tenant_rls(tenant):
    from tortoise.talking_points import MARKETING_TALKING_POINT_KIND as kind

    org, graph = tenant
    with closing(_record_admin()) as conn, conn.cursor() as cur:
        # Roll back the large fixture, including the statistics, on close.
        cur.execute(
            """INSERT INTO public.node_identity (org_id, graph_id, node_label, node_key)
               SELECT %s, %s, 'Point', i::text FROM generate_series(1, 6000) i""",
            tenant,
        )
        cur.execute(
            """INSERT INTO public.point
                   (org_id, graph_id, node_key, id, point_kind, props, is_operator)
               SELECT %s, %s, i::text, i::text,
                      CASE WHEN i IN (1, 3, 4) THEN %s ELSE 'statement' END,
                      CASE WHEN i IN (2, 3) THEN jsonb_build_object('kind', %s::text)
                           ELSE '{}'::jsonb END, i = 4
               FROM generate_series(1, 6000) i""",
            (*tenant, kind, kind),
        )
        cur.execute("ANALYZE public.point")
        cur.execute("SET LOCAL ROLE tortoise_record_app")
        cur.execute("SELECT set_config('app.current_org_id', %s, true)", (org,))

        def listing(**options):
            rows, total = rs.read_points_listing(
                conn, org_id=org, graph_id=graph, cur=cur,
                expanded_kinds=[kind], include_retracted=True, **options,
            )
            return [row["id"] for row in rows], total

        assert listing(limit=None, include_legacy_kind=True) == (["3", "2", "1"], 3)
        cur.execute(b"EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + cur.query)
        plan = cur.fetchone()[0][0]["Plan"]
        assert "idx_point_talking_points" in json.dumps(plan), plan
        assert "Seq Scan" not in json.dumps(plan), plan
        assert listing(limit=1, include_legacy_kind=True) == (["3"], 3)
        assert listing(limit=None, offset=4, include_legacy_kind=True) == ([], 3)
        assert listing(limit=None) == (["3", "1"], 2)
        assert listing(limit=None, visible_ids={"2"}, include_legacy_kind=True) == (["2"], 1)


def test_talking_points_index_migration_retries_after_writer(tenant):
    from psycopg2.errors import LockNotAvailable

    migration = (
        Path(__file__).resolve().parents[1]
        / "supabase/migrations/20270102043000_record_talking_points_index.sql"
    ).read_text()
    with closing(_record_admin()) as conn, conn.cursor() as cur:
        with conn:
            cur.execute("SET lock_timeout = '8s'")
            cur.execute("DROP INDEX IF EXISTS public.idx_point_talking_points")
        try:
            with closing(_record_admin()) as writer, writer, writer.cursor() as writer_cur:
                writer_cur.execute("LOCK TABLE public.point IN ROW EXCLUSIVE MODE")
                started = monotonic()
                with pytest.raises(LockNotAvailable) as failure, conn:
                    cur.execute(migration)
                assert failure.value.pgcode == "55P03"
                # Leave scheduling headroom while distinguishing the migration
                # timeout from the fallback if its SET LOCAL is removed.
                assert monotonic() - started < 6
        finally:
            with conn:
                cur.execute(migration)

        with conn:
            cur.execute(migration)
            cur.execute(
                "SELECT to_regclass('public.idx_point_talking_points') IS NOT NULL"
            )
            assert cur.fetchone() == (True,)
