"""#17485 — a just-written node is not evicted before it can be used, and a write
whose cache fold was skipped says so.

Two defects at the hot-capacity ceiling (measured on
`org_3326a01ea34ae595d84de5d8f9_g_2b7e4c9d1a6f8035` at 121 MB against a 77 MB
solo cap, 115.5 MB hard stop):

1. the eviction ranking had **no admission window** — a node written two minutes
   ago and a node written eight months ago both score ``booster * (0 + HEAT_FLOOR)``
   on the never-served mass, and the tie-break was the id string, so freshly
   written Value Proposition / Goal / Decision / Options were gone within one
   sweep. `#13989`'s owner criterion (*"recency of usage (searched), not recency
   of creation"*) is about the SCORE and stays true: the window is a bounded TTL
   probation that never changes the score, and an aged never-read node still
   leaves first.
2. a `CacheFoldDenial` kept a write out of FalkorDB and the MCP/SDK reply was
   byte-identical to a folded one — `tortoise_choices` then answered
   `member unresolved` with no hint that the node was record-only.
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from tests.test_13173_write_idempotency_key import (
    hosted_client as hosted_client,
)
from tests.test_13173_write_idempotency_key import (
    hosted_env as hosted_env,
)
from tests.test_13989_live_eviction_wiring import (
    ORG as _WIRING_ORG,
)
from tests.test_13989_live_eviction_wiring import wiring as wiring
from tortoise import projection_eviction as pe
from tortoise.allowance_gate import (
    MeterReading,
    clear_cache_fold_denial,
    enforce_allowances,
    reset_signal_state_for_tests,
)
from tortoise.graph_storage import GraphStorageReading
from tortoise.projection_eviction import (
    DEFAULT_WRITE_GRACE_S,
    in_write_grace,
    make_room,
    rank_from_usage_signal,
    select,
    write_grace_seconds,
)
from tortoise.usage_signal import UsageEntry, UsageReading

NOW = datetime(2026, 12, 26, 12, 0, tzinfo=UTC)
ORG = "org_17485"
MB_PER_NODE = 10.0


def _ago(days: float) -> str:
    return (NOW - timedelta(days=days)).isoformat()


def _usage(*served: tuple[str, str]) -> UsageReading:
    entries = {}
    stamp = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()
    for label, key in served:
        entries[(ORG, label, key)] = UsageEntry(
            tenant=ORG, label=label, key=key, last_served_at=stamp,
            first_served_at=stamp, serve_count=4)
    return UsageReading(
        source="test-stream", as_of=NOW.isoformat(), entries=entries,
        served_total=len(served), pruned=0, pruned_before=None, capped=False,
        lines_read=len(served), lines_skipped=0, undated_serves=0,
        unresolved_skips=0, offset=0, replayed=False, stale=False)


@pytest.fixture(autouse=True)
def _clean_admission_window():
    pe.reset_write_admission_for_tests()
    yield
    pe.reset_write_admission_for_tests()


class _Graph:
    """A resident graph of Point keys, answering the eviction scan/deletes."""

    name = ORG

    def __init__(self, nodes: dict[str, object] | list[str] | set[str], *,
                 created_at: dict[str, str] | None = None) -> None:
        self.nodes = dict.fromkeys(nodes, None)
        self.deleted: list[str] = []
        self.meta: dict[str, object] = {}
        self.created_at = dict(created_at or {})
        self.statements: list[str] = []

    def _ids(self) -> dict[str, int]:
        return {k: i + 1 for i, k in enumerate(sorted(self.nodes))}

    def reading(self) -> GraphStorageReading:
        total = len(self.nodes) * MB_PER_NODE
        return GraphStorageReading(
            graph_name=self.name, total_mb=total, indices_mb=0.0, samples=1,
            repeats=1, readings_mb=(total,), min_mb=total, max_mb=total,
            spread_mb=0.0, measured_at=datetime.now(UTC).isoformat(),
            ok=True, error=None)

    def query(self, statement: str, params: dict | None = None) -> object:
        params = params or {}
        self.statements.append(statement)

        class _R:
            result_set = []  # noqa: RUF012 — throwaway fake

        if "MERGE (n:Meta" in statement:
            for k, v in dict(params.get("props") or {}).items():
                self.meta[k] = v
            return _R()
        if ":Meta" in statement and "DETACH DELETE" not in statement:
            _R.result_set = [[self.meta.get("coverage"),
                              self.meta.get("hot_keys")]]
            return _R()
        if "DETACH DELETE" in statement:
            ids = self._ids()
            removed = 0
            for row in params.get("rows") or []:
                key = row["key"]
                if key in self.nodes and ids.get(key) == int(row["id"]):
                    self.nodes.pop(key)
                    self.deleted.append(key)
                    removed += 1
            _R.result_set = [[removed]]
            return _R()
        if "DETACH DELETE" in statement:
            pass
        if "RETURN collect([k, id(n)" in statement:
            if ":Point" not in statement:
                _R.result_set = [[[]]]
                return _R()
            keys = set(params.get("keys") or [])
            ids = self._ids()
            packed = [[k, ids[k], 1]
                      for k in sorted(self.nodes) if k in keys]
            _R.result_set = [[packed]]
            return _R()
        if "RETURN id(n)" in statement:
            if ":Point" not in statement:
                _R.result_set = []
                return _R()
            key = params.get("key")
            ids = self._ids()
            _R.result_set = [[ids[key], 1]] if key in self.nodes else []
            return _R()
        if "SKIP $start LIMIT $limit" in statement:
            if ":Point" not in statement:
                _R.result_set = [[[]]]
                return _R()
            keys = sorted(self.nodes)
            start = int(params.get("start", 0))
            page = keys[start:start + int(params["limit"])]
            _R.result_set = [[[
                [k, None, None, None, None, self.created_at.get(k)]
                for k in page
            ]]]
            return _R()
        return _R()


def _rank(graph: _Graph, write_grace_s: float = 0.0) -> list:
    return rank_from_usage_signal(
        graph, _usage(("Point", "hot")), tenant=ORG, scan_limit=500,
        write_grace_s=write_grace_s)


def test_a_just_written_node_is_held_while_aged_cold_nodes_leave():
    """The acceptance property: a 101 %-cap sweep evicts aged cold nodes only."""
    graph = _Graph(["old-1", "old-2", "old-3", "hot",
                    "vp", "goal", "decision", "opt-a", "opt-b"])
    # The cache's own admission window: the five just-written keys.
    for fresh in ("vp", "goal", "decision", "opt-a", "opt-b"):
        pe.note_recent_write("Point", fresh)
    before = graph.reading().total_mb  # 9 nodes * 10 MB = 90 MB
    report = make_room(
        graph, target_mb=before - 3 * MB_PER_NODE,
        measure=graph.reading,
        record_probe=lambda c: True,
        ranked=_rank(graph, write_grace_s=DEFAULT_WRITE_GRACE_S),
        hot_floor=pe.PRODUCTION_HOT_FLOOR,
        batch=10, max_passes=4,
        write_grace_s=DEFAULT_WRITE_GRACE_S,
        dry_run=False)

    assert report.ok, report.as_dict()
    assert sorted(graph.deleted) == ["old-1", "old-2", "old-3"], graph.deleted
    for fresh in ("vp", "goal", "decision", "opt-a", "opt-b", "hot"):
        assert fresh in graph.nodes, f"{fresh} must survive its write session"
    assert report.grace_held == 5, report.as_dict()


def test_the_admission_window_is_server_owned_not_a_node_property():
    """A `createdAt` on the node cannot put it in the window (#17485).

    The update doors let a caller rewrite `createdAt`/`ingestedAt`; the window
    is the cache's own record, so only a server write enters it.
    """
    # The node carries a FRESH createdAt; the scan returns it too, so a ranking
    # that reads a node stamp would put it in the grace window.
    graph = _Graph(["touched"],
                   created_at={"touched": datetime.now(UTC).isoformat()})
    ranked = _rank(graph, write_grace_s=DEFAULT_WRITE_GRACE_S)
    assert [c.key for c in ranked] == ["touched"]
    assert ranked[0].first_written_at is None
    # The resident scan never even ASKS for a node create stamp, and a fresh
    # createdAt supplied in the row does not enter the window either.
    scan_statements = [s for s in graph.statements
                       if "SKIP $start LIMIT $limit" in s]
    assert scan_statements
    for _stmt in scan_statements:
        assert "createdAt" not in _stmt and "ingestedAt" not in _stmt
        assert "startedAt" not in _stmt

    pe.note_recent_write("Point", "touched")
    ranked = _rank(graph, write_grace_s=DEFAULT_WRITE_GRACE_S)
    assert ranked[0].first_written_at is not None


def test_every_created_label_enters_the_admission_window(embedded_sdk):
    """Object/Subject/Event/Source/Document/Point/Operator are admitted."""
    sdk = embedded_sdk
    pe.reset_write_admission_for_tests()
    obj = sdk.create_entity("object", "Admission Object 17485")["node"]["id"]
    subj = sdk.create_entity("subject", "Admission Subject 17485")["node"]["id"]
    ev = sdk.create_entity("event", "Admission Event 17485", eventKind="decision",
                           status="live")["node"]["id"]
    src = sdk.register_source("https://example.invalid/admission-17485",
                              "web")["id"]
    doc = sdk.create_entity("document", "Admission Document 17485",
                            documentKind="note")["node"]["id"]
    pt = sdk._create_point("statement", "Admission Point 17485")["id"]
    a = sdk._create_point("statement", "Admission Op A 17485")["id"]
    b = sdk._create_point("statement", "Admission Op B 17485")["id"]
    op = sdk._create_operator("NAND", a, [b], promote_source=False)
    op_id = op["id"]
    row = sdk._get_proj().g.query(
        "MATCH (n:Point {id:$id}) RETURN n.createdAt", {"id": op_id}
    ).result_set
    assert row and row[0][0], "the operator must carry createdAt"
    keys = pe.recent_write_keys(DEFAULT_WRITE_GRACE_S)
    for label, key in (("object", obj), ("subject", subj), ("event", ev),
                       ("source", src), ("source", doc), ("point", pt),
                       ("point", op_id)):
        assert (label, key) in keys, (label, key, sorted(keys))


def test_the_admission_window_expires_so_aged_nodes_still_leave():
    """Bounded, not permanent: past the TTL the same key is evictable."""
    from tortoise.projection_eviction import ScoredKey

    created = NOW - timedelta(seconds=60)
    assert in_write_grace(created.isoformat(), NOW, grace_s=3600) is True
    later = NOW + timedelta(seconds=3601)
    assert in_write_grace(created.isoformat(), later, grace_s=3600) is False
    # No stamp -> not in grace (fail-safe to the pre-fix order).
    assert in_write_grace(None, NOW, grace_s=3600) is False

    fresh = ScoredKey(label="point", key="fresh", score=0.01, heat=0.0,
                      booster=1.0, classified=True,
                      first_written_at=created.isoformat())
    aged = ScoredKey(label="point", key="aged", score=0.01, heat=0.0,
                     booster=1.0, classified=True,
                     first_written_at=None)
    assert [c.key for c in select([aged, fresh], batch=10,
                                  write_grace_s=3600, now=NOW)] == ["aged"]
    assert {c.key for c in select([aged, fresh], batch=10,
                                  write_grace_s=3600, now=later)} == {
        "fresh", "aged"}
    # A stamp slightly in the future is clock skew; a far-future stamp is not a
    # pin (it must not hold a node out of eviction indefinitely).
    assert in_write_grace((NOW + timedelta(minutes=5)).isoformat(), NOW,
                          grace_s=3600) is True
    assert in_write_grace((NOW + timedelta(days=365)).isoformat(), NOW,
                          grace_s=3600) is False


def test_the_window_is_read_from_the_env_and_can_be_disabled(monkeypatch):
    monkeypatch.delenv(pe.WRITE_GRACE_ENV, raising=False)
    assert write_grace_seconds() == DEFAULT_WRITE_GRACE_S
    monkeypatch.setenv(pe.WRITE_GRACE_ENV, "60")
    assert write_grace_seconds() == 60.0
    monkeypatch.setenv(pe.WRITE_GRACE_ENV, "0")
    assert write_grace_seconds() == 0.0


def test_select_reports_a_window_hold_not_a_pass_bound(monkeypatch):
    graph = _Graph(["fresh"])
    pe.note_recent_write("Point", "fresh")
    report = make_room(
        graph, target_mb=0.0, measure=graph.reading,
        record_probe=lambda c: True,
        ranked=_rank(graph, write_grace_s=1800.0),
        hot_floor=pe.PRODUCTION_HOT_FLOOR, batch=10, max_passes=2,
        write_grace_s=1800.0, dry_run=False)
    assert graph.deleted == []
    assert "write-admission window" in (report.reason or "")


def test_a_spent_deadline_reports_its_deletions_instead_of_raising():
    """#17485 (b): `TimeoutError` from the executor used to discard the pass.

    The pass had already deleted nodes and the gate was never told to re-read
    its meter, so the write stayed denied. It must come back as a report.
    """
    graph = _Graph(["cold-a", "cold-b"])
    refreshed: list[bool] = []

    class _Probe:
        calls = 0

        def prefetch(self, batch):
            _Probe.calls += 1
            if _Probe.calls > 1:
                from tortoise.cache_evictor import EvictionDeadlineExceeded
                raise EvictionDeadlineExceeded(
                    "projection eviction deadline expired")
            return {(c.population, c.key): True for c in batch}

        def __call__(self, candidate):
            return True

    report = make_room(
        graph, target_mb=0.0, measure=graph.reading,
        record_probe=_Probe(), ranked=_rank(graph), now=NOW,
        hot_floor=pe.PRODUCTION_HOT_FLOOR, batch=1, max_passes=4,
        request_refresh=lambda: refreshed.append(True),
        dry_run=False)

    assert report.removed == 1, report.as_dict()
    assert "wall-time budget exhausted" in (report.reason or "")
    assert report.after_mb == MB_PER_NODE, report.as_dict()
    assert refreshed, "the gate must be told to re-read after deletions"


# ── the loud disclosure on the write reply ──────────────────────────────────


def _limits() -> dict:
    return {"org_id": ORG, "tier": "solo", "max_points": None,
            "max_api_keys": None, "max_sessions": None, "max_users": None,
            "max_graphs": None, "max_graph_storage_mb": 77}


def _publish_denial() -> None:
    """Run the gate the way the MCP door does: over the solo hard stop."""
    enforce_allowances(
        _limits(), resource="points",
        meters={"graph_storage": lambda _org: MeterReading(
            used=122.0, measured_at=datetime.now(UTC).isoformat(),
            estimated=True)},
        truth_carried=True)


@pytest.fixture()
def embedded_sdk(tmp_path):
    from tortoise.sdk import TortoiseSDK

    events = tmp_path / "events"
    events.mkdir()
    sdk = TortoiseSDK(db_path=str(tmp_path / "t.db"),
                      event_log_path=str(events / "events.jsonl"))
    reset_signal_state_for_tests()
    clear_cache_fold_denial()
    try:
        yield sdk
    finally:
        clear_cache_fold_denial()
        reset_signal_state_for_tests()
        sdk.close()


@pytest.mark.parametrize("kind,extra,label", [
    ("point", {}, "Point"),
    ("object", {}, "Object"),
    ("subject", {}, "Subject"),
    ("event", {"eventKind": "decision", "status": "live"}, "Event"),
    ("document", {"documentKind": "note"}, "Source"),
])
def test_a_denied_fold_is_disclosed_on_the_write_reply(
        embedded_sdk, kind, extra, label):
    """The MCP/REST reply must SAY record-only instead of a plain success."""
    sdk = embedded_sdk
    _publish_denial()
    res = sdk.create_entity(kind, "Value Proposition under cap", **extra)
    node = res["node"]
    assert res["cache_fold_denied"] is True, res
    assert res["residency"] == "record-only"
    assert res["used_mb"] == 122
    assert res["limit_mb"] == pytest.approx(115.5)
    assert res["cache_fold"]["dimension"] == "graph_storage"
    # The node really is record-only: a second write without a denial folds and
    # is the only one the graph holds.
    nid = node.get("id") or node.get("eventId")
    graph = sdk._get_proj().g
    present = graph.query(
        f"MATCH (n:{label} {{id:$id}}) RETURN count(n)", {"id": nid}
    ).result_set[0][0]
    assert present == 0, "the denied write must be record-only (not in FalkorDB)"

    normal = sdk.create_entity(kind, "Folded Value Proposition", **extra)
    assert "cache_fold_denied" not in normal
    assert "residency" not in normal
    nid2 = normal["node"].get("id") or normal["node"].get("eventId")
    folded_present = graph.query(
        f"MATCH (n:{label} {{id:$id}}) RETURN count(n)", {"id": nid2}
    ).result_set[0][0]
    assert folded_present == 1, "the folded write must land in FalkorDB"


# ── the coarse end-to-end behaviour at a 101 %-cap sweep ───────────────────


def test_a_sweep_at_the_cap_keeps_the_active_decision_session_usable(embedded_sdk):
    """A plan + decision built in one session survives the eviction sweep.

    A graph over its working-set budget sweeps its aged cold nodes and NOTHING
    written in the active session: the Value Proposition, Goal, Decision, its
    Options and Evidence Points stay resident, linkable (`choices`), traversable
    (`explore_connections`) and rankable (`rank_options`).
    """
    from tortoise import sense_making

    sdk = embedded_sdk
    now = datetime.now(UTC)
    # Aged cold nodes are written first, then the server-owned admission window
    # is cleared to simulate their having been written long ago; the active
    # session's writes below enter the window.
    aged_iso = (now - timedelta(days=200)).isoformat()
    aged = [sdk._create_point("statement", f"Aged cold {i}",
                              createdAt=aged_iso)["id"] for i in range(8)]
    pe.reset_write_admission_for_tests()

    vp = sdk.create_entity("object", "Value Proposition 17485")["node"]["id"]
    goal = sdk.create_entity("object", "Delivery Goal 17485")["node"]["id"]
    decision = sdk.create_entity(
        "event", "Decision 17485", eventKind="decision", status="live",
        startedAt=now.isoformat())["node"]["id"]
    opts = [sdk.create_entity("object", f"Option {i} 17485")["node"]["id"]
            for i in range(3)]
    pts = [sdk._create_point("statement", f"Evidence {i} 17485")["id"]
           for i in range(2)]
    for option in opts:
        sdk.link_entities("consideredIn", option, decision)
    assert sdk._choice_set_write(
        operation="add", word="mutuallyExclusive", source=decision,
        members=opts)["ok"]

    graph = sdk._get_proj().g

    def count() -> int:
        return int(graph.query("MATCH (n) RETURN count(n)").result_set[0][0])

    def measure() -> GraphStorageReading:
        total = float(count()) * MB_PER_NODE
        return GraphStorageReading(
            graph_name=ORG, total_mb=total, indices_mb=0.0, samples=1,
            repeats=1, readings_mb=(total,), min_mb=total, max_mb=total,
            spread_mb=0.0, measured_at=datetime.now(UTC).isoformat(),
            ok=True, error=None)

    before = measure().total_mb
    report = make_room(
        graph, target_mb=before - (len(aged) - 1) * MB_PER_NODE, measure=measure,
        record_probe=lambda c: True,
        ranked=rank_from_usage_signal(graph, _usage(("Point", "served-hot")),
                                      tenant=ORG, scan_limit=500,
                                      write_grace_s=DEFAULT_WRITE_GRACE_S),
        hot_floor=pe.PRODUCTION_HOT_FLOOR, batch=20, max_passes=4,
        write_grace_s=DEFAULT_WRITE_GRACE_S, dry_run=False)

    assert report.ok, report.as_dict()
    assert graph.query("MATCH (n:Point) WHERE n.id IN $ids RETURN count(n)",
                       {"ids": aged}).result_set[0][0] == 0
    assert graph.query("MATCH (n:Object) WHERE n.id IN $ids RETURN count(n)",
                       {"ids": [*opts, vp, goal]}).result_set[0][0] == 5
    assert graph.query("MATCH (n:Event {id:$id}) RETURN count(n)",
                       {"id": decision}).result_set[0][0] == 1
    assert graph.query("MATCH (n:Point) WHERE n.id IN $ids RETURN count(n)",
                       {"ids": pts}).result_set[0][0] == len(pts)

    # Linkable (`tortoise_choices`), traversable, and rankable on the sweep's
    # far side — every member resolves from the graph, not from the record.
    choices = sdk._choice_set_read(read="decision", decision=decision)
    assert choices["ok"], choices
    assert "member unresolved" not in (choices.get("receipt") or "")
    for i in range(3):
        assert f"Option {i} 17485" in choices["receipt"]
    explored = sdk.explore_connections(decision)
    assert len(explored["connected"]["objects"]) == 3
    ranked = sense_making.decision_argument_graph(sdk, decision, visibility=None)
    assert {o["id"] for o in ranked["options"]} == set(opts)
    scores = sdk._rank_options(decision)
    assert {o["option_id"] for o in scores["options"]} == set(opts)


def test_the_alias_and_operator_doors_disclose_a_denied_fold(embedded_sdk):
    """The flat aliases and the operator arm must not return a plain success."""
    sdk = embedded_sdk
    a = sdk.create_entity("object", "Link A 17485")["node"]["id"]
    b = sdk.create_entity("object", "Link B 17485")["node"]["id"]

    _publish_denial()
    alias = sdk._create_object("Alias Object 17485")
    assert alias.get("cache_fold_denied") is True, alias
    assert alias.get("residency") == "record-only"

    _publish_denial()
    op = sdk._create_operator("NAND", a, [b], promote_source=False)
    assert op.get("cache_fold_denied") is True, op
    assert op.get("residency") == "record-only"

    _publish_denial()
    spoof = sdk._create_object(
        "Spoof Object 17485", cache_fold_denied=False, residency="tenant-value")
    assert spoof.get("cache_fold_denied") is True, spoof
    assert spoof.get("residency") == "record-only", spoof

    normal = sdk._create_object("Folded Alias Object 17485")
    assert "cache_fold_denied" not in normal
    assert "residency" not in normal

    # A folded alias write carrying EVERY disclosure-named tenant prop must not
    # masquerade as a record-only verdict (the namespace is server-owned), and
    # the reserved props are not stored on the node.
    spoofed_folded = sdk._create_object(
        "Spoof Folded Object 17485", cache_fold_denied=True,
        residency="record-only", used_mb=122, limit_mb=115.5,
        cache_fold={"dimension": "graph_storage"})
    for _key in ("cache_fold_denied", "residency", "used_mb", "limit_mb",
                 "cache_fold"):
        assert _key not in spoofed_folded, (_key, spoofed_folded)
    _spoof_rows = sdk._get_proj().g.query(
        "MATCH (n:Object {id:$id}) RETURN n.residency, n.cache_fold_denied",
        {"id": spoofed_folded["id"]},
    ).result_set
    assert _spoof_rows and not any(_spoof_rows[0]), _spoof_rows


def test_an_event_created_without_started_at_still_gets_the_window(embedded_sdk):
    """`tortoise_create_entity(type='event')` must stamp the Event's create time."""
    sdk = embedded_sdk
    node = sdk.create_entity(
        "event", "Decision without startedAt 17485", eventKind="decision",
        status="live")["node"]
    row = sdk._get_proj().g.query(
        "MATCH (n:Event {id:$id}) RETURN n.createdAt", {"id": node["id"]}
    ).result_set
    assert row and row[0][0], "the Event node must carry createdAt"
    assert in_write_grace(row[0][0], datetime.now(UTC),
                          grace_s=DEFAULT_WRITE_GRACE_S)


def test_a_skip_from_another_door_never_leaks_onto_the_next_write(embedded_sdk):
    """A write whose door does not disclose must not mark the NEXT write."""
    sdk = embedded_sdk
    pid = sdk._create_point("statement", "Seed point for the update door")["id"]
    _publish_denial()
    sdk.update_knowledge(pid, props={"content": "Seed point updated under denial"})
    clean = sdk.create_entity("object", "Folded Object After Update 17485")
    assert "cache_fold_denied" not in clean, clean
    assert "residency" not in clean, clean

    _publish_denial()
    sdk.update_knowledge(pid, props={"content": "Seed point updated again"})
    doc = sdk._create_document("Folded Doc After Update 17485", "report")
    assert "cache_fold_denied" not in doc, doc
    assert "residency" not in doc, doc


def test_the_rest_point_response_carries_the_disclosure():
    """`POST /v1/points` projects the SDK result through `_point_response_payload`.

    The projection is the REST door's disclosure seam: a record-only point must
    come out with `cache_fold_denied` / `residency` / `used_mb` / `limit_mb`, and
    a folded point must stay the four narrow fields.
    """
    import os as _os

    _os.environ.setdefault("TORTOISE_SECRET_PEPPER", "test-static-pepper")
    from tortoise.hosted_api import (
        PointResponse,
        _idempotent_point_result,
        _point_response_payload,
        _stored_point_disclosure,
    )

    disclosure = {
        "residency": "record-only", "cache_fold_denied": True,
        "used_mb": 122, "limit_mb": 115.5,
        "cache_fold": {"dimension": "graph_storage", "used": 122.0,
                       "limit": 115.5},
    }
    denied = _point_response_payload({
        "id": "pt-1", "content": "c", "pointKind": "statement",
        "createdAt": "2026-12-26T00:00:00+00:00",
    }, disclosure)
    assert denied["cache_fold_denied"] is True
    assert denied["residency"] == "record-only"
    assert denied["used_mb"] == 122
    assert denied["limit_mb"] == 115.5
    model = PointResponse(**denied)
    assert model.cache_fold_denied is True
    assert model.residency == "record-only"

    folded = _point_response_payload({
        "id": "pt-2", "content": "c", "pointKind": "statement",
        "createdAt": "2026-12-26T00:00:00+00:00",
    })
    assert set(folded) == {"id", "content", "kind", "created_at"}

    # A tenant property named like a disclosure key — even ALL of them at once
    # — is neither reported as the cache verdict nor able to break the model.
    tenant = _point_response_payload({
        "id": "pt-3", "content": "c", "pointKind": "statement",
        "createdAt": "2026-12-26T00:00:00+00:00",
        "residency": "record-only", "cache_fold_denied": True,
        "cache_fold": {"dimension": "graph_storage"},
        "used_mb": 122, "limit_mb": 115.5,
    })
    assert set(tenant) == {"id", "content", "kind", "created_at"}
    PointResponse(**tenant)

    # The server-built idempotency record keeps the verdict on its own key, so
    # a tenant spoof in the result bag cannot ride into the replay.
    stored = _idempotent_point_result({
        "id": "pt-4", "content": "c", "pointKind": "statement",
        "createdAt": "2026-12-26T00:00:00+00:00",
        "residency": "record-only", "cache_fold_denied": True,
        "cache_fold": {"dimension": "graph_storage"},
    }, disclosure)
    assert _stored_point_disclosure(stored)["cache_fold_denied"] is True
    spoofed_store = _idempotent_point_result({
        "id": "pt-5", "content": "c", "pointKind": "statement",
        "createdAt": "2026-12-26T00:00:00+00:00",
        "residency": "record-only", "cache_fold_denied": True,
        "cache_fold": {"dimension": "graph_storage"},
    }, {})
    assert _stored_point_disclosure(spoofed_store) == {}
    replayed = _point_response_payload(
        spoofed_store, _stored_point_disclosure(spoofed_store))
    assert set(replayed) == {"id", "content", "kind", "created_at"}


def test_the_point_door_discloses_a_denied_fold_without_polluting_the_node(
        embedded_sdk):
    """The container discloses a record-only point; disclosure-named tenant
    props are reserved and never reach the reply or the node."""
    sdk = embedded_sdk
    with_prop = sdk.create_entity(
        "point", "Point with a tenant residency prop 17485",
        residency="tenant-value", topic="ordinary")["node"]
    assert "residency" not in with_prop, with_prop
    assert with_prop.get("topic") == "ordinary"
    clean = sdk.create_entity("point", "Folded point without denial 17485")
    assert "cache_fold_denied" not in clean
    assert "residency" not in clean

    _publish_denial()
    reply = sdk.create_entity("point", "Denied fold point via container 17485")
    assert reply.get("cache_fold_denied") is True, reply
    assert reply.get("residency") == "record-only"
    assert "cache_fold_denied" not in (reply.get("node") or {})
    assert "residency" not in (reply.get("node") or {})

    # The dedup/revision arm keeps the node clean too: the reserved name is
    # stripped at intake even on a hostile value equal to a disclosure value.
    sdk._create_point("statement", "Dedup base point 17485")
    _publish_denial()
    deduped = sdk.create_entity(
        "point", "Dedup base point 17485",
        residency="record-only", topic="revised")
    assert deduped.get("cache_fold_denied") is True, deduped
    deduped_node = deduped.get("node") or {}
    assert "cache_fold_denied" not in deduped_node, deduped_node
    assert "residency" not in deduped_node, deduped_node


def test_every_nested_write_of_a_composite_door_is_denied(embedded_sdk):
    """One published denial spans every nested write of a composite door."""
    sdk = embedded_sdk
    g = sdk._get_proj().g

    # 1. Multi-item batch ingest: every Point must be record-only, not just
    #    the first one to consume the verdict.
    _publish_denial()
    batch = sdk.write_knowledge_batch({"points": [
        {"kind": "statement", "content": f"Batch item {i} 17485"}
        for i in range(3)
    ]})
    assert batch.get("cache_fold_denied") is True, batch
    batch_ids = (batch.get("ids") or {}).get("points") or []
    assert len(batch_ids) == 3, batch
    resident = g.query(
        "MATCH (n:Point) WHERE n.id IN $ids RETURN count(n)",
        {"ids": batch_ids}).result_set[0][0]
    assert resident == 0, "every batch item must stay record-only"

    # 2. Bulk retract: every id must keep its live status in the graph.
    pts = [sdk._create_point("statement", f"Retract item {i} 17485")["id"]
           for i in range(3)]
    _publish_denial()
    retracted = sdk.bulk_retract_knowledge(pts)
    assert retracted.get("cache_fold_denied") is True, retracted
    statuses = g.query(
        "MATCH (n:Point) WHERE n.id IN $ids RETURN collect(n.status)",
        {"ids": pts}).result_set[0][0]
    assert statuses == ["live"] * 3, statuses

    # 3. Decision selection: the option stays draft and no selection edge lands.
    question = sdk._write_question(options=["Opt A", "Opt B"], evidence=[],
                                  choice=None)
    dec = question["decision_id"]
    opt = question["option_ids"][0]
    _publish_denial()
    decision = sdk._record_decision(decision_id=dec, selected_option_id=opt)
    assert decision.get("cache_fold_denied") is True, decision
    opt_status = g.query(
        "MATCH (n) WHERE n.id = $id RETURN properties(n).status",
        {"id": opt}).result_set[0][0]
    assert opt_status == "draft", opt_status
    edge_count = g.query(
        "MATCH (a)-[:selectedIn]->(d {id:$d}) RETURN count(a)",
        {"d": dec}).result_set[0][0]
    assert edge_count == 0, edge_count


def test_a_consumed_denial_is_attributed_once_not_reused():
    """A skip is attributed to the verdict the fold consumed, once."""
    from tortoise.allowance_gate import (
        cache_fold_skipped_denial,
        clear_cache_fold_skipped,
        note_cache_fold_skipped,
    )

    clear_cache_fold_skipped()
    _publish_denial()
    # Simulate the fold consuming the verdict and skipping.
    from tortoise.allowance_gate import cache_fold_denial

    assert cache_fold_denial() is not None
    note_cache_fold_skipped()
    assert cache_fold_skipped_denial() is not None
    clear_cache_fold_skipped()
    # No new verdict: a second skip note attributes nothing (consume-once).
    note_cache_fold_skipped()
    assert cache_fold_skipped_denial() is None


def test_a_composite_door_discloses_a_nested_skipped_fold(embedded_sdk):
    """A door that orchestrates several writes reports the skip its child saw.

    `write_question` creates a decision, evidence Points and operators and
    returns its own summary; a nested record-only write must still be disclosed
    on that summary (and by the MCP `_quota_gated` seam that wraps it).
    """
    sdk = embedded_sdk
    _publish_denial()
    result = sdk._write_question(options=["Option A 17485"],
                                evidence=["Evidence for the question 17485"])
    assert result.get("cache_fold_denied") is True, result
    assert result.get("residency") == "record-only", result

    clean = sdk._write_question(options=["Option C 17485"],
                               evidence=["Evidence for the second question 17485"])
    assert "cache_fold_denied" not in clean, clean


def test_a_backend_timeout_is_not_reported_as_budget_exhaustion():
    """Only the eviction deadline class is a "wall-time budget" report."""
    graph = _Graph(["cold-a", "cold-b"])
    calls = {"n": 0}

    def measure():
        calls["n"] += 1
        if calls["n"] == 2:
            raise TimeoutError("falkordb query timeout")
        return graph.reading()

    with pytest.raises(TimeoutError, match="falkordb query timeout"):
        make_room(
            graph, target_mb=0.0, measure=measure, record_probe=lambda c: True,
            ranked=_rank(graph), now=NOW, hot_floor=pe.PRODUCTION_HOT_FLOOR,
            batch=1, max_passes=2, dry_run=False)


def test_a_batch_write_discloses_a_denied_fold(embedded_sdk):
    """`write_knowledge_batch` orchestrates many writes and returns a summary."""
    sdk = embedded_sdk
    _publish_denial()
    batch = sdk.write_knowledge_batch({"points": [
        {"content": "Batch point under a denied fold 17485"}]})
    assert batch.get("cache_fold_denied") is True, batch
    assert batch.get("residency") == "record-only"

    clean = sdk.write_knowledge_batch({"points": [
        {"content": "Batch point after the fold returned 17485"}]})
    assert "cache_fold_denied" not in clean, clean


def test_an_event_with_an_explicit_none_created_at_is_still_stamped(
        embedded_sdk):
    """A caller passing createdAt=None must not leave the Event un-stamped."""
    sdk = embedded_sdk
    node = sdk.create_entity(
        "event", "Decision with null createdAt 17485", eventKind="decision",
        status="live", createdAt=None)["node"]
    row = sdk._get_proj().g.query(
        "MATCH (n:Event {id:$id}) RETURN n.createdAt", {"id": node["id"]}
    ).result_set
    assert row and row[0][0], "the Event node must carry a usable createdAt"
    assert in_write_grace(row[0][0], datetime.now(UTC),
                          grace_s=DEFAULT_WRITE_GRACE_S)


def test_discarding_an_unconsumed_verdict_keeps_an_earlier_skip_marker():
    """A later bare dedup hit must not erase a composite write's own skip."""
    from tortoise.allowance_gate import (
        cache_fold_denial,
        cache_fold_skipped_denial,
        clear_cache_fold_skipped,
        discard_published_cache_fold_denial,
        note_cache_fold_skipped,
    )

    clear_cache_fold_skipped()
    _publish_denial()
    assert cache_fold_denial() is not None
    note_cache_fold_skipped()
    discard_published_cache_fold_denial()
    assert cache_fold_skipped_denial() is not None


def test_the_mcp_write_gate_merges_the_fold_disclosure(monkeypatch):
    """The MCP write gate attaches the server verdict to every tool reply."""
    from tortoise import mcp_server
    from tortoise.allowance_gate import (
        cache_fold_denial,
        clear_cache_fold_skipped,
        note_cache_fold_skipped,
    )

    monkeypatch.setattr(mcp_server, "_enforce_quota", lambda *a, **k: None)
    monkeypatch.setattr(mcp_server, "_prepare_gated_operator_kwargs",
                        lambda fn, kw: "stub")

    def _folded_write():
        assert cache_fold_denial() is not None, "the denial was not published"
        note_cache_fold_skipped()
        return {"id": "mcp-17485"}

    _publish_denial()
    denied = mcp_server._quota_gated(_folded_write, "points")()
    assert denied.get("cache_fold_denied") is True, denied
    assert denied.get("residency") == "record-only", denied

    clean = mcp_server._quota_gated(lambda: {"id": "mcp-clean"}, "points")()
    assert "cache_fold_denied" not in clean, clean
    assert "residency" not in clean, clean

    # A tenant-controlled disclosure-named prop on a folded reply is stripped.
    spoofed = mcp_server._quota_gated(
        lambda: {"id": "mcp-spoof", "cache_fold_denied": True,
                 "residency": "record-only"}, "points")()
    assert "cache_fold_denied" not in spoofed, spoofed
    assert "residency" not in spoofed, spoofed

    # A stale skip marker from an earlier write must not leak onto this tool.
    clear_cache_fold_skipped()
    _publish_denial()
    assert cache_fold_denial() is not None
    note_cache_fold_skipped()
    stale = mcp_server._quota_gated(lambda: {"id": "mcp-stale"}, "points")()
    assert "cache_fold_denied" not in stale, stale
    assert "residency" not in stale, stale


def test_link_entities_discloses_a_denied_fold(embedded_sdk):
    """`tortoise_link_entities` attaches the fold verdict to its reply."""
    sdk = embedded_sdk
    a = sdk._create_point("statement", "Link Entity A 17485")["id"]
    b = sdk._create_point("statement", "Link Entity B 17485")["id"]
    _publish_denial()
    # The derivation arm returns only {derived, src, dst} from its writer, so
    # the verdict MUST come from link_entities' own merge.
    denied = sdk.link_entities("wasDerivedFrom", a, b)
    assert isinstance(denied, dict), denied
    assert denied.get("cache_fold_denied") is True, denied
    assert denied.get("residency") == "record-only", denied

    c = sdk._create_point("statement", "Link Entity C 17485")["id"]
    clean = sdk.link_entities("wasDerivedFrom", a, c)
    assert "cache_fold_denied" not in clean, clean
    assert "residency" not in clean, clean


def _drive_capture_door(monkeypatch, tmp_path, *, session_id, request):
    """Drive hosted_api._capture_session_impl over-cap for one receipt arm."""
    import asyncio

    import tortoise.record_writer as record_writer
    from tests.test_13134_capture_cache_fold import (
        _APPLIED,
        CONV,
        ORG,
        _graph_row,
        _RecordSeam,
    )
    from tortoise import hosted_api as ha
    from tortoise import metering
    from tortoise.sdk import TortoiseSDK

    monkeypatch.setenv("TORTOISE_EVENT_LOG_BASE_DIR", str(tmp_path))
    monkeypatch.setenv("TORTOISE_RECORD_DSN", "postgresql://unused/record")
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    monkeypatch.setattr(metering, "get_graph_storage_reading",
                        lambda _org: _graph_row(244.0))
    monkeypatch.setattr(record_writer, "write_live_record", _RecordSeam(_APPLIED))
    instance = TortoiseSDK(
        db_path=str(tmp_path / f"{session_id}.db"),
        event_log_path=str(tmp_path / f"{session_id}-events.jsonl"))
    instance._bind_record_tenant(ORG, f"g-{session_id}")
    monkeypatch.setattr(instance, "_truth_store_value_rows", lambda *a, **kw: {})

    async def _sdk_for(_org, **_kwargs):
        return instance

    async def _bounded(_slot, _fn, /, *_args, **_kwargs):
        return ([{"id": f"{session_id}-p0", "content": "c"}],
                {"errors": [], "warnings": [], "mode": "v2", "stats": {}})

    monkeypatch.setattr(ha, "_data_sdk_offloaded", _sdk_for)
    monkeypatch.setattr(ha, "_run_capture_bounded", _bounded)
    org = {"org_id": ORG, "graph_id": None, "key_id": None, "tier": "solo",
           "scopes": [], "legacy_full_access": True, "max_points": 100_000,
           "max_sessions": None, "max_graph_storage_mb": 77}
    body = ha.SessionRequest(conversation=CONV, session_id=session_id,
                             harness="claude")
    slot = ha._reserve_capture_slot(ha._capture_session_key(org, session_id))

    async def _drive():
        return await ha._capture_session_impl(body, request, org, slot=slot)

    try:
        return asyncio.run(_drive())
    finally:
        slot.release()


def test_both_capture_receipts_disclose_a_denied_fold_at_the_door(
        monkeypatch, tmp_path, force_sparse_tfidf):
    """Both hosted capture receipts carry the disclosure, not just the helper."""
    from types import SimpleNamespace

    from tests.test_14232_ingest_ack_split import _force_ack

    clear_cache_fold_denial()
    receipt = _drive_capture_door(
        monkeypatch, tmp_path, session_id="s-17485-sync", request=None)
    assert isinstance(receipt, dict), receipt
    assert receipt.get("cache_fold_denied") is True, receipt
    assert receipt.get("residency") == "record-only", receipt

    clear_cache_fold_denial()
    _force_ack(monkeypatch)
    ack = _drive_capture_door(
        monkeypatch, tmp_path, session_id="s-17485-ack",
        request=SimpleNamespace(state=SimpleNamespace()))
    assert isinstance(ack, dict), ack
    assert ack.get("status") == "partial", ack
    assert ack["extraction_mode"] == "deferred"
    assert ack.get("cache_fold_denied") is True, ack
    assert ack.get("residency") == "record-only", ack


def test_the_capture_receipts_disclose_a_denied_fold():
    """Both capture receipts (in-budget and async ack) share the disclosure."""
    import os as _os

    _os.environ.setdefault("TORTOISE_SECRET_PEPPER", "test-static-pepper")
    from tortoise.allowance_gate import CacheFoldDenial
    from tortoise.hosted_api import _capture_cache_fold_disclosure

    assert _capture_cache_fold_disclosure(None) == {}
    denial = CacheFoldDenial(
        dimension="graph_storage", used=122.0, limit=115.5, allowance=77.0,
        estimated=True, detail="Team graph_storage working-set window exceeded")
    out = _capture_cache_fold_disclosure(denial)
    assert out["cache_fold_denied"] is True
    assert out["residency"] == "record-only"
    assert out["used_mb"] == 122
    assert out["limit_mb"] == pytest.approx(115.5)
    assert out["cache_fold"]["dimension"] == "graph_storage"


def test_a_retouch_does_not_extend_the_admission_window(embedded_sdk):
    """A re-touch inside the window never extends the clock; expiry forgets."""
    sdk = embedded_sdk
    pe.reset_write_admission_for_tests()
    ev = sdk.create_entity(
        "event", "Retouch Event 17485", eventKind="decision",
        status="live")["node"]["id"]
    assert ("event", ev) in pe.recent_write_keys(DEFAULT_WRITE_GRACE_S)

    # Re-create the SAME Event id: `EventRecorded` folds again and the
    # projection funnel calls `note_recent_write` on the existing key. Age the
    # entry to 60 s from expiry first: the clock must not reset to a full
    # window, or deleting the no-retouch guard in `note_recent_write` would
    # leave this test green.
    pe.backdate_write_admission_for_tests(DEFAULT_WRITE_GRACE_S - 60)
    again = sdk.create_entity(
        "event", "Retouch Event 17485", eventKind="decision",
        status="live", _server_id=ev)
    assert again["node"]["id"] == ev
    pe.backdate_write_admission_for_tests(120)
    assert ("event", ev) not in pe.recent_write_keys(DEFAULT_WRITE_GRACE_S), (
        "a re-touch inside the window must not extend the admission clock")

    # Direct re-admission on the same key also cannot re-stamp inside the
    # window; only expiry forgets it.
    pe.reset_write_admission_for_tests()
    pe.note_recent_write("Point", "recreated")
    pe.backdate_write_admission_for_tests(DEFAULT_WRITE_GRACE_S - 60)
    pe.note_recent_write("Point", "recreated")
    pe.backdate_write_admission_for_tests(120)
    assert ("point", "recreated") not in pe.recent_write_keys(DEFAULT_WRITE_GRACE_S)
    # Expired entries are forgotten, so a node re-created after eviction can be
    # admitted again (the window is bounded, never a permanent ban).
    pe.backdate_write_admission_for_tests(DEFAULT_WRITE_GRACE_S * 10)
    assert pe.recent_write_keys(DEFAULT_WRITE_GRACE_S) == set()
    pe.note_recent_write("Point", "recreated")
    assert ("point", "recreated") in pe.recent_write_keys(DEFAULT_WRITE_GRACE_S)


def test_a_raw_cypher_mitigation_point_enters_the_admission_window(embedded_sdk):
    """Raw-Cypher creation doors feed the window too."""
    sdk = embedded_sdk
    pe.reset_write_admission_for_tests()
    a = sdk.create_entity("object", "Mitigate A 17485")["node"]["id"]
    b = sdk.create_entity("object", "Mitigate B 17485")["node"]["id"]
    op = sdk._create_operator("IMPL", a, [b])
    pe.reset_write_admission_for_tests()
    mit = sdk._mitigate_operator(op["id"], "because 17485")
    mid = mit.get("id") if isinstance(mit, dict) else None
    assert mid, mit
    assert ("point", mid) in pe.recent_write_keys(DEFAULT_WRITE_GRACE_S)


def test_a_remembered_object_is_not_re_admitted_by_a_re_mention(embedded_sdk):
    """`resolve_or_mint`'s resolved branch is a touch, not a creation."""
    sdk = embedded_sdk
    pe.reset_write_admission_for_tests()
    oid = sdk.create_entity("object", "Remembered Object 17485")["node"]["id"]
    assert ("object", oid) in pe.recent_write_keys(DEFAULT_WRITE_GRACE_S)
    pe.backdate_write_admission_for_tests(DEFAULT_WRITE_GRACE_S * 10)
    assert pe.recent_write_keys(DEFAULT_WRITE_GRACE_S) == set()
    again = sdk.create_entity("object", "Remembered Object 17485")
    assert again["node"]["id"] == oid
    assert ("object", oid) not in pe.recent_write_keys(DEFAULT_WRITE_GRACE_S)


def test_the_admission_registry_overflow_prunes_oldest_not_all(monkeypatch):
    """The size bound prunes old keys; a clear() would wipe a live session."""
    from types import SimpleNamespace

    clock = {"t": 1000.0}
    monkeypatch.setattr(pe, "time", SimpleNamespace(monotonic=lambda: clock["t"]))
    monkeypatch.setattr(pe, "ADMISSION_MAX_KEYS", 5)
    pe.reset_write_admission_for_tests()
    for i in range(5):
        clock["t"] += 1
        pe.note_recent_write("Point", f"old-{i}")
    clock["t"] += 1
    pe.note_recent_write("Point", "fresh")
    keys = pe.recent_write_keys(DEFAULT_WRITE_GRACE_S, now=clock["t"])
    assert ("point", "fresh") in keys, keys
    assert ("point", "old-0") not in keys, "the oldest entry must be dropped"
    assert ("point", "old-4") in keys, "clear() would wipe a live session key"
    assert len(keys) == 5, keys


def test_the_production_write_funnel_records_the_skip_verdict():
    """`live_write.write` marks the skip so the write door can disclose it."""
    from tests.test_13829_cache_cap_at_fold import (
        _Log,
        _Projection,
        _RecordWrite,
    )
    from tortoise import live_write
    from tortoise.allowance_gate import (
        cache_fold_skipped_denial,
        clear_cache_fold_skipped,
    )

    clear_cache_fold_skipped()
    _publish_denial()
    outcome = live_write.write(
        {"type": "PointAdded", "id": "p-17485-funnel"},
        log=_Log(), projection=_Projection(),
        project=lambda event, seq, journal_skipped=False: _RecordWrite())
    try:
        assert outcome.folded is False, outcome.as_dict()
        assert cache_fold_skipped_denial() is not None, (
            "the production write funnel did not record the skip verdict")
    finally:
        clear_cache_fold_skipped()


def test_checkpoint_and_human_approval_disclose_a_denied_fold(embedded_sdk):
    """Both composite receipt doors surface a denied fold."""
    sdk = embedded_sdk
    subj = sdk.create_entity("subject", "Approver 17485")["node"]["id"]
    obj = sdk.create_entity("object", "Approval Artifact 17485")["node"]["id"]
    pt = sdk._create_point("statement", "Approved claim 17485")["id"]

    _publish_denial()
    checkpoint = sdk._checkpoint([{"content": "Checkpoint item 17485"}])
    assert checkpoint.get("cache_fold_denied") is True, checkpoint
    assert checkpoint.get("residency") == "record-only", checkpoint

    _publish_denial()
    approval = sdk._record_decision(
        approver_id=subj, artifact_id=obj, point_ids=[pt])
    assert approval.get("cache_fold_denied") is True, approval
    assert approval.get("residency") == "record-only", approval


def test_the_rest_point_route_threads_the_disclosure_into_fresh_and_replay(
        hosted_client, monkeypatch, tmp_path):
    """POST /v1/points discloses on the fresh write AND its keyed replay."""
    import tortoise.hosted_api as ha
    from tortoise.allowance_gate import CacheFoldDenial

    client, _db_path = hosted_client
    _orig_make_sdk = ha._make_sdk

    def _make_sdk_with_journal(*args, **kwargs):
        sdk = _orig_make_sdk(*args, **kwargs)
        if getattr(sdk, "_event_log_path", None) is None:
            events = tmp_path / "events"
            events.mkdir(exist_ok=True)
            path = str(events / f"{id(sdk)}.jsonl")
            sdk._event_log_path = path
            sdk._get_proj()._bind_journal(path)
        return sdk

    monkeypatch.setattr(ha, "_make_sdk", _make_sdk_with_journal)
    denial = CacheFoldDenial(
        dimension="graph_storage", used=122.0, limit=115.5, allowance=77.0,
        estimated=True, detail="Team graph_storage working-set window exceeded")

    async def _deny(*_args, **_kwargs):
        return denial

    monkeypatch.setattr(ha, "_check_org_limit_off_loop", _deny)
    content = "REST denied point 17485"
    r = client.post("/v1/points", json={
        "content": content, "dedup": False,
        "idempotency_key": "rest-denied-17485"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body.get("cache_fold_denied") is True, body
    assert body.get("residency") == "record-only", body
    assert body.get("used_mb") == 122, body

    replay = client.post("/v1/points", json={
        "content": content, "dedup": False,
        "idempotency_key": "rest-denied-17485"})
    assert replay.status_code == 200, replay.text
    rb = replay.json()
    assert rb.get("id") == body["id"], rb
    assert rb.get("cache_fold_denied") is True, rb
    assert rb.get("residency") == "record-only", rb

    fresh = client.post("/v1/points", json={
        "content": "REST unkeyed denied point 17485", "dedup": False})
    assert fresh.status_code == 200, fresh.text
    fb = fresh.json()
    assert fb.get("cache_fold_denied") is True, fb
    assert fb.get("residency") == "record-only", fb


def test_the_grace_drain_cursor_advances_past_a_held_page(
        wiring, monkeypatch):
    """A grace-only pass keeps the advanced resident-scan page offset."""
    from types import SimpleNamespace

    from tortoise.projection_eviction import (
        ScoredKey,
        reset_production_state_for_tests,
    )

    reset_production_state_for_tests()
    monkeypatch.setenv("TORTOISE_EVICTION_COOLDOWN_S", "0")
    monkeypatch.setattr(pe, "write_grace_seconds", lambda: 1800.0)
    graph, hook = wiring["graph"], wiring["hook"]
    fresh_stamp = datetime.now(UTC).isoformat()

    def _fake_rank(handle, usage, **kwargs):
        if getattr(handle, "name", None) != graph.name:
            return []
        offsets = kwargs.get("scan_offsets")
        if offsets is None:
            offsets = {}
        if not offsets.get("Point"):
            # A partial scan page with more residents behind it, all held by
            # the admission window: the pass selects/removes nothing.
            offsets["Point"] = 42
            return [ScoredKey(
                label="point", key="cold1", score=0.01, heat=0.0,
                booster=1.0, classified=True,
                first_written_at=fresh_stamp)]
        # The second pass only reaches the aged node if the cursor kept the
        # advanced page offset from the grace-only pass.
        return [ScoredKey(
            label="point", key="cold1", score=0.01, heat=0.0,
            booster=1.0, classified=True, first_written_at=None)]

    monkeypatch.setattr(pe, "rank_from_usage_signal", _fake_rank)
    try:
        hook(SimpleNamespace(dimension="graph_storage"), _WIRING_ORG,
             70.0, 105.0)
        assert "cold1" not in graph.deleted, graph.deleted
        hook(SimpleNamespace(dimension="graph_storage"), _WIRING_ORG,
             70.0, 105.0)
        assert "cold1" in graph.deleted, (
            "the grace-only pass lost the advanced scan page offset "
            f"({graph.deleted})")
    finally:
        reset_production_state_for_tests()

def test_capture_turns_and_raw_event_door_enter_the_admission_window(
        embedded_sdk, monkeypatch):
    """The capture turn lanes and the raw-Cypher Event door feed the window."""
    import tortoise.sdk as sdk_mod
    from tests.test_10000_turns_record_only import _RecordSeam

    sdk = embedded_sdk
    turns = [{"role": "user", "content": "hello 17485"},
             {"role": "assistant", "content": "hi 17485"}]
    pe.reset_write_admission_for_tests()
    sdk_mod._write_session_and_turns(
        sdk._get_proj(), sdk, "s-17485-graph-turns", turns,
        now="2026-12-27T00:00:00+00:00")
    keys = pe.recent_write_keys(DEFAULT_WRITE_GRACE_S)
    for i in range(2):
        assert ("point", f"s-17485-graph-turns_t{i}") in keys, sorted(keys)

    # Record-first refusal falls back to the graph lane; that write admits too.
    monkeypatch.setenv("TORTOISE_RECORD_DSN", "postgresql://unused/record")
    monkeypatch.setattr("tortoise.record_writer.write_live_record",
                        _RecordSeam(None))
    sdk._bind_record_tenant(ORG, "g-17485")
    pe.reset_write_admission_for_tests()
    sdk_mod._write_session_and_turns(
        sdk._get_proj(), sdk, "s-17485-fallback-turns", turns,
        now="2026-12-27T00:00:00+00:00")
    keys = pe.recent_write_keys(DEFAULT_WRITE_GRACE_S)
    for i in range(2):
        assert ("point", f"s-17485-fallback-turns_t{i}") in keys, sorted(keys)

    pe.reset_write_admission_for_tests()
    ok = sdk._event_raw_write_door(
        sdk._get_proj(),
        "MERGE (e:Event {id:$eid}) SET e += $props",
        event_id="evt-raw-17485",
        props={"id": "evt-raw-17485", "name": "Raw event 17485"},
        lane="test_17485")
    assert ok is True
    assert ("event", "evt-raw-17485") in pe.recent_write_keys(
        DEFAULT_WRITE_GRACE_S)


def test_the_promote_arm_does_not_disclose_a_denied_fold(embedded_sdk):
    """The apply-first promote arm lets its cache write through — no verdict."""
    sdk = embedded_sdk
    pt = sdk._create_point("statement", "Promote me 17485", status="draft")["id"]
    _publish_denial()
    res = sdk._update(pt, status="live")
    assert res.get("status") == "live", res
    assert "cache_fold_denied" not in res, res
    assert "residency" not in res, res
    status = sdk._get_proj().g.query(
        "MATCH (n:Point {id:$id}) RETURN n.status", {"id": pt}).result_set[0][0]
    assert status == "live"


def test_a_folded_rest_point_reply_omits_disclosure_keys(hosted_client):
    """A folded REST point keeps its narrow four-field response shape."""
    client, _db_path = hosted_client
    r = client.post("/v1/points", json={"content": "REST folded point 17485",
                                        "dedup": False})
    assert r.status_code == 200, r.text
    body = r.json()
    assert set(body) == {"id", "content", "kind", "created_at"}, body


def test_source_and_helpers_never_surface_tenant_disclosure_names(embedded_sdk):
    """The source door (which bypasses _sanitize_props) and helpers strip it."""
    from tortoise.sdk import _merge_cache_fold_disclosure

    sdk = embedded_sdk
    spoof = {"residency": "record-only", "cache_fold_denied": True,
             "used_mb": 122, "limit_mb": 115.5,
             "cache_fold": {"dimension": "graph_storage"}}
    src = sdk.register_source(
        "https://example.invalid/spoof-17485", "web", **spoof)
    for key in spoof:
        assert key not in src, (key, src)
    row = sdk._get_proj().g.query(
        "MATCH (n:Source {id:$id}) RETURN n.residency, n.cache_fold_denied, "
        "n.used_mb, n.limit_mb, n.cache_fold",
        {"id": src["id"]}).result_set
    assert row and not any(row[0]), row

    cleaned = _merge_cache_fold_disclosure({"id": "x", **spoof}, {})
    assert cleaned == {"id": "x"}, cleaned
    verdict = _merge_cache_fold_disclosure(
        {"id": "x", **spoof},
        {"cache_fold_denied": True, "residency": "record-only",
         "cache_fold": {"dimension": "graph_storage"}})
    assert verdict["cache_fold_denied"] is True
    assert verdict["residency"] == "record-only"
    flat = sdk._flat_entity_result({
        "node": {"id": "x", **spoof}, "connections": {}, "nudges": []})
    for key in spoof:
        assert key not in flat, (key, flat)


def test_a_stale_skip_marker_never_leaks_onto_other_write_doors(embedded_sdk):
    """Every disclosing door clears a previous write's skip marker at entry."""
    from tortoise.allowance_gate import (
        cache_fold_denial,
        clear_cache_fold_skipped,
        note_cache_fold_skipped,
    )

    sdk = embedded_sdk
    a = sdk._create_point("statement", "Stale Link A 17485")["id"]
    b = sdk._create_point("statement", "Stale Link B 17485")["id"]
    o1 = sdk.create_entity("object", "Stale Obj 1 17485")["node"]["id"]
    o2 = sdk.create_entity("object", "Stale Obj 2 17485")["node"]["id"]
    subj = sdk.create_entity("subject", "Stale Approver 17485")["node"]["id"]
    art = sdk.create_entity("object", "Stale Artifact 17485")["node"]["id"]
    pt = sdk._create_point("statement", "Stale Approved 17485")["id"]

    def _seed():
        clear_cache_fold_skipped()
        _publish_denial()
        assert cache_fold_denial() is not None
        note_cache_fold_skipped()

    def _assert_clean(res, label):
        assert isinstance(res, dict), (label, res)
        assert "cache_fold_denied" not in res, (label, res)
        assert "residency" not in res, (label, res)

    _seed()
    _assert_clean(sdk.link_entities("wasDerivedFrom", a, b), "link_entities")
    _seed()
    _assert_clean(sdk._create_operator("NAND", a, [b], promote_source=False),
                  "_create_operator")
    _seed()
    _assert_clean(sdk.register_source(
        "https://example.invalid/stale-17485", "web"), "_create_source")
    _seed()
    _assert_clean(sdk._create_edge("related", o1, o2), "_create_edge")
    _seed()
    _assert_clean(sdk._write_question(options=["A", "B"], evidence=[],
                                     choice=None), "write_question")
    _seed()
    _assert_clean(sdk._checkpoint([{"content": "Stale checkpoint 17485"}]),
                  "_checkpoint")
    _seed()
    _assert_clean(sdk._record_decision(
        approver_id=subj, artifact_id=art, point_ids=[pt]), "human_approval")


def test_the_rest_point_route_threads_disclosure_through_both_replay_arms(
        hosted_client, hosted_env, monkeypatch):
    """The route's `resolved` and `acquired_pending` replay arms disclose."""
    import tortoise.hosted_api as ha
    import tortoise.write_idempotency as idem

    client, _db_path = hosted_client
    _ha, _db_path2, team = hosted_env
    org_id = team["org_id"]

    class _FakeStore:
        def __init__(self, acquire_result):
            self._acquire_result = acquire_result
            self.confirmed = []

        def lookup_resolved(self, _fp):
            return (False, None)

        def acquire(self, _fp, **_kwargs):
            return self._acquire_result

        def confirm(self, fp, result, *, owner=None):
            self.confirmed.append((fp, result, owner))

        def release(self, _fp, _owner):
            pass

        def mark_pending(self, *_args, **_kwargs):
            pass

    disclosure = {
        "cache_fold_denied": True, "residency": "record-only",
        "used_mb": 122, "limit_mb": 115.5,
        "cache_fold": {"dimension": "graph_storage"},
    }
    stored = {
        "id": "pt-resolved-17485", "content": "Resolved replay 17485",
        "pointKind": "statement", "createdAt": "2026-12-27T00:00:00+00:00",
        "cache_fold_disclosure": disclosure,
    }

    store = _FakeStore(("resolved", stored))
    monkeypatch.setattr(idem, "open_store", lambda: store)
    r = client.post("/v1/points", json={
        "content": "Resolved replay 17485", "dedup": False,
        "idempotency_key": "k1"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body.get("id") == "pt-resolved-17485", body
    assert body.get("cache_fold_denied") is True, body
    assert body.get("residency") == "record-only", body

    sdk = ha._make_sdk(namespace=org_id)
    try:
        target = sdk.create_entity(
            "object", "Pending Target 17485")["node"]["id"]
        point_id = sdk._create_point(
            "statement", "Pending replay 17485")["id"]
    finally:
        sdk.close()
    partial = {
        "id": point_id, "content": "Pending replay 17485",
        "pointKind": "statement", "createdAt": "2026-12-27T00:00:00+00:00",
        "cache_fold_disclosure": disclosure,
    }
    pending_store = _FakeStore(
        ("acquired_pending", ("owner-17485", partial,
                              {"about_object": target})))
    monkeypatch.setattr(idem, "open_store", lambda: pending_store)
    r2 = client.post("/v1/points", json={
        "content": "Pending replay 17485", "dedup": False,
        "idempotency_key": "k2", "about_object": target})
    assert r2.status_code == 200, r2.text
    b2 = r2.json()
    assert b2.get("id") == point_id, b2
    assert b2.get("cache_fold_denied") is True, b2
    assert b2.get("residency") == "record-only", b2
    assert pending_store.confirmed, "the completing retry must confirm the key"



def test_register_source_and_update_knowledge_disclose_a_denied_fold(embedded_sdk):
    """The public source and revise doors disclose a skipped cache fold."""
    sdk = embedded_sdk
    pt = sdk._create_point("statement", "Update me 17485")["id"]
    _publish_denial()
    src = sdk.register_source("https://example.invalid/denied-17485", "web")
    assert src.get("cache_fold_denied") is True, src
    assert src.get("residency") == "record-only", src

    _publish_denial()
    updated = sdk.update_knowledge(pt, content="Updated under denial 17485")
    assert updated.get("cache_fold_denied") is True, updated
    assert updated.get("residency") == "record-only", updated
