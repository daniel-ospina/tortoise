"""#16698 — automatic cache replacing (admission-controlled re-hydration).

One coarse behaviour per test, on an embedded FalkorDB store with the Record
Postgres door stubbed at the connection/cursor seam:

* a walk on an evicted seed hydrates the seed + closed 1-hop closure from the
  record (cache-only; the record and journal are never written);
* the second walk resolves from FalkorDB directly (no record read/hydrate);
* a pathological fan-out past the neighbour bound truncates cleanly and says so;
* with `TORTOISE_CACHE_REHYDRATE=0` the pre-existing 0-edge `faulted-in` answer
  is reproduced unchanged;
* a hot faulted-in search hit is promoted only after admission (2 touches),
  cooldown suppresses repeat promotions, and `usage_signal.record_serves`
  stamps the promoted node recency.
"""
from __future__ import annotations

import json
import os
import tempfile
import threading
import time
from types import SimpleNamespace

import pytest

from tortoise import cache_projection as cp
from tortoise import cache_rehydrate, record_serve, record_vector, record_writer
from tortoise.residency import (
    COVERAGE_PARTIAL,
    ResidencyDeclaration,
    declare_residency,
)
from tortoise.sdk import TortoiseSDK

_LABEL_BY_TABLE = {table: label for label, table in cp.NODE_TABLES.items()}


class _FakeRecord:
    def __init__(self, rows=None, relations=None):
        self.rows = dict(rows or {})  # {(label, key): row}
        self.relations = list(relations or [])
        self.sql: list[tuple[str, tuple]] = []
        self.tenant = "org1"


class _FakeCursor:
    """Minimal Record Postgres cursor dispatching on the SQL shape."""

    def __init__(self, conn):
        self._conn = conn
        self._record = conn.record
        self._rows: list[dict] = []
        self.description = None
        self.connection = None  # avoid the SAVEPOINT lifecycle-RPC path

    def execute(self, sql, params=None):
        text = sql or ""
        ps = tuple(params or ())
        self._record.sql.append((text, ps))
        if "current_setting('app.current_org_id'" in text:
            self._rows = [{"tenant": self._record.tenant, "bypassing": False}]
        elif "set_config('statement_timeout'" in text:
            self._rows = [{"set_config": ps[0] if ps else None}]
        elif "set_config('app.current_org_id'" in text or "record_lifecycle_events_for_batch" in text:
            self._rows = []
        elif "FROM public.relation" in text:
            _org, _graph, sl, sk, tl, tk, limit = ps
            matched = [r for r in self._record.relations
                       if (r["src_label"], r["src_key"]) == (sl, sk)
                       or (r["tgt_label"], r["tgt_key"]) == (tl, tk)]
            if "cache_tier <> 'graph'" in text:
                matched = [r for r in matched
                           if self._relation_endpoints_are_graph(r)]
            self._rows = matched[:limit]
        elif "FROM public." in text and "node_key = ANY(%s)" in text:
            table = text.split("FROM public.", 1)[1].split()[0]
            _org, _graph, keys = ps
            label = _LABEL_BY_TABLE[table]
            key_set = set(keys)
            rows = [row for (lbl, k), row in self._record.rows.items()
                    if lbl == label and k in key_set]
            if table == "point" and "cache_tier = 'graph'" in text:
                rows = [row for row in rows
                        if row.get("cache_tier", "graph") == "graph"]
            self._rows = rows
        elif "FROM public." in text and "node_key = %s" in text:
            table = text.split("FROM public.", 1)[1].split()[0]
            _org, _graph, key = ps
            label = _LABEL_BY_TABLE[table]
            row = self._record.rows.get((label, key))
            if (table == "point" and row is not None
                    and "cache_tier = 'graph'" in text
                    and row.get("cache_tier", "graph") != "graph"):
                row = None
            self._rows = [row] if row else []
        else:
            self._rows = []

    def _relation_endpoints_are_graph(self, rel):
        if "Concept" in (rel.get("src_label"), rel.get("tgt_label")):
            return False
        for side in ("src", "tgt"):
            if rel.get(f"{side}_label") == "Point":
                row = self._record.rows.get(
                    ("Point", rel.get(f"{side}_key")))
                if (row is not None
                        and row.get("cache_tier", "graph") != "graph"):
                    return False
        return True

    def fetchall(self):
        return list(self._rows)

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def close(self):
        pass


class _FakeConn:
    def __init__(self, record):
        self.record = record
        self.autocommit = False
        self.closed = False

    def cursor(self, *args, **kwargs):
        return _FakeCursor(self)

    def close(self):
        self.closed = True


def _point_row(key, content, **extra):
    return {"id": key, "content": content, "point_kind": "statement",
            "cache_tier": "graph", "props": {}, **extra}


def _object_row(key, name):
    return {"id": key, "name": name, "props": {}}


def _relation(src_label, src_key, tgt_label, tgt_key, rel_type="IMPL"):
    return {"org_id": "org1", "graph_id": "g1", "rel_type": rel_type,
            "src_label": src_label, "src_key": src_key,
            "tgt_label": tgt_label, "tgt_key": tgt_key,
            "idx": 0, "props": {}}


@pytest.fixture(autouse=True)
def _use_shared_embedded_db(shared_embedded_db):
    pass


@pytest.fixture(autouse=True)
def _reset_cache_rehydrate_state(monkeypatch):
    cache_rehydrate.reset_rehydrate_counts()
    cache_rehydrate.reset_admission_state()
    record_vector.reset_coverage_cache()
    monkeypatch.delenv("TORTOISE_RECORD_DSN", raising=False)
    monkeypatch.delenv(record_vector.ARMING_ENV, raising=False)
    for name in (cache_rehydrate.REHYDRATE_ENV, "TORTOISE_RESIDENCY",
                 "TORTOISE_PROJECTION_EVICTION_ARMED",
                 cache_rehydrate.REHYDRATE_MIN_TOUCHES_ENV,
                 cache_rehydrate.REHYDRATE_WINDOW_S_ENV,
                 cache_rehydrate.REHYDRATE_COOLDOWN_S_ENV,
                 cache_rehydrate.REHYDRATE_MAX_NEIGHBORS_ENV,
                 cache_rehydrate.REHYDRATE_TIMEOUT_S_ENV,
                 cache_rehydrate.REHYDRATE_RESIDENT_TTL_S_ENV,
                 "TORTOISE_USAGE_SIGNAL", "TORTOISE_USAGE_SIGNAL_PATH"):
        monkeypatch.delenv(name, raising=False)
    yield
    cache_rehydrate.reset_rehydrate_counts()
    cache_rehydrate.reset_admission_state()
    record_vector.reset_coverage_cache()


def _fresh_sdk(event_log_path: str | None = None):
    db_path = os.path.join(tempfile.mkdtemp(prefix="tortoise_rehydrate_"),
                           "test.db")
    return TortoiseSDK(db_path, event_log_path=event_log_path)


def _install_record(monkeypatch, record):
    conns: list[_FakeConn] = []

    def _open_record(*args, **kwargs):
        conn = _FakeConn(record)
        conns.append(conn)
        return conn

    monkeypatch.setattr(record_serve, "open_record", _open_record)
    return conns


def _arm_partial_residency(sdk, monkeypatch):
    monkeypatch.setenv("TORTOISE_RESIDENCY", "1")
    declare_residency(
        sdk._get_proj().g,
        ResidencyDeclaration(coverage=COVERAGE_PARTIAL))


def _read_only_sql(sql_log):
    writers = ("INSERT", "UPDATE", "DELETE", "MERGE", "CREATE", "DROP",
               "TRUNCATE", "ALTER")
    bad = []
    for text, _params in sql_log:
        upper = text.lstrip().upper()
        if "SELECT" not in upper and "SET" not in upper:
            bad.append(text)
            continue
        # A SELECT may not smuggle a data-modifying CTE / statement.
        if any(upper.startswith(w) or f" {w} " in upper for w in writers):
            bad.append(text)
    return bad


# ── 1. first walk hydrates the seed + closed 1-hop closure, cache-only ─────


def test_first_walk_hydrates_seed_and_closed_closure_without_record_writes(
        monkeypatch, tmp_path):
    from tortoise import cache_projection

    event_log_path = str(tmp_path / "events.jsonl")
    sdk = _fresh_sdk(event_log_path=event_log_path)
    try:
        seed_key, nbr_key = "p-cold-16698", "o-nbr-16698"
        record = _FakeRecord(
            rows={("Point", seed_key): _point_row(
                      seed_key, "the demoted claim",
                      baseline_source="set-by-author",
                      baseline_alpha=7.0, baseline_beta=3.0),
                  ("Object", nbr_key): _object_row(nbr_key, "Acme Corp")},
            relations=[_relation("Point", seed_key, "Object", nbr_key)],
        )
        conns = _install_record(monkeypatch, record)
        _arm_partial_residency(sdk, monkeypatch)
        monkeypatch.setenv("TORTOISE_CACHE_REHYDRATE", "1")
        monkeypatch.setattr(sdk, "_tortoise_fts_query", lambda q, **k: [])
        # The journal / event stream must not be written.
        monkeypatch.setattr(
            sdk, "_emit_event",
            lambda *a, **k: pytest.fail("rehydration must not journal"))

        project_records_calls = []
        real_project = cache_projection.project_records

        def _spy_project(g, plan):
            project_records_calls.append(
                (len(conns), [c.closed for c in conns]))
            return real_project(g, plan)

        monkeypatch.setattr(cache_projection, "project_records", _spy_project)

        with record_writer.use_record_tenant("org1", "g1"):
            res = sdk._recall_subgraph(seed_key, depth=1, completeness="full")

        assert res["stats"]["hydrated"] is True
        assert res["stats"]["residency"] == "faulted-in"
        assert res["stats"]["truncated"] is False
        node_ids = {n["id"] for n in res["nodes"]}
        assert {seed_key, nbr_key} <= node_ids, res["nodes"]
        assert any(e["source"] == seed_key and e["target"] == nbr_key
                   for e in res["edges"]), res["edges"]
        # #13207/#16698: the rehydrated :Point's calibrated EP prior is derived
        # from the record's author-set baseline triple, so ranking sees the
        # calibrated confidence (0.7), not absent/uniform 0.5.
        seed_node = next(n for n in res["nodes"] if n["id"] == seed_key)
        assert seed_node["confidence"] == pytest.approx(0.7)
        assert seed_node["ep_state"] == "baseline"
        graph_row = sdk._get_proj().g._query(
            "MATCH (n:Point {id: $id}) "
            "RETURN n.ep_alpha, n.ep_beta, n.baseline_set",
            params={"id": seed_key}).result_set
        assert graph_row and graph_row[0][0] == pytest.approx(7.0)
        assert graph_row[0][1] == pytest.approx(3.0)
        assert graph_row[0][2] is True
        assert project_records_calls == [(2, [True, True])], (
            "the read-only record connection must be closed before the FalkorDB "
            "write")
        assert conns and all(c.closed for c in conns)
        assert _read_only_sql(record.sql) == [], (
            "rehydration must write ZERO rows to the Record Postgres")
        assert not os.path.exists(event_log_path), (
            "rehydration must write ZERO lines to the real live journal")
    finally:
        sdk.close()


def test_wall_time_deadline_bounds_every_read_stage_and_skips_projection(
        monkeypatch):
    """A record read that exceeds the wall-time budget aborts before projection."""
    from tortoise import cache_projection

    sdk = _fresh_sdk()
    try:
        seed_key, nbr_key = "p-slow-16698", "o-slow-nbr-16698"
        record = _FakeRecord(
            rows={("Point", seed_key): _point_row(seed_key, "slow claim"),
                  ("Object", nbr_key): _object_row(nbr_key, "Slow Corp")},
            relations=[_relation("Point", seed_key, "Object", nbr_key)],
        )
        _install_record(monkeypatch, record)
        clock = [0.0]
        monkeypatch.setattr(cache_rehydrate, "_monotonic",
                            lambda: clock[0])
        real_fetch = cache_rehydrate._fetch_nodes_by_label

        def _slow_fetch(*args, **kwargs):
            fetched = real_fetch(*args, **kwargs)
            clock[0] = 10.0  # exhaust the 10 s budget after the fetch
            return fetched

        monkeypatch.setattr(cache_rehydrate, "_fetch_nodes_by_label",
                            _slow_fetch)
        monkeypatch.setattr(
            cache_projection, "project_records",
            lambda *a, **k: pytest.fail(
                "timeout must abort before the FalkorDB projection"))

        res = cache_rehydrate.hydrate_node_closure(
            sdk._get_proj(), org_id="org1", graph_id="g1",
            label="Point", key=seed_key, timeout_s=10.0)

        assert res.hydrated is False
        assert res.reason == "timeout"
        assert cache_rehydrate.rehydrate_counts()["errors"] >= 1
        tightened = [(i, ps) for i, (text, ps) in enumerate(record.sql)
                     if "set_config('statement_timeout'" in text]
        assert tightened, "read stages must tighten the statement timeout"
        assert tightened[0][1] == ("10000",), tightened
        rel_idx = next(i for i, (text, _ps) in enumerate(record.sql)
                       if "FROM public.relation" in text)
        assert tightened[0][0] < rel_idx
    finally:
        sdk.close()


def test_point_baseline_hydration_is_scoped_to_the_named_points():
    """The #16698 rehydrate scopes EP hydration to the closure it wrote.

    A partial re-hydration must not rescan (or rewrite) unrelated `:Point`s;
    `point_ids` confines all three arms to the named ids, and an explicit empty
    id set is a no-op.
    """
    from tortoise.projection import _hydrate_rebuilt_point_baselines

    sdk = _fresh_sdk()
    try:
        proj = sdk._get_proj()
        target = sdk._create_point("statement", "target claim",
                                   credibility="high")
        bystander = sdk._create_point("statement", "bystander claim",
                                      credibility="high")
        proj.g._query(
            "MATCH (n:Point) WHERE n.id IN $ids "
            "REMOVE n.ep_alpha, n.ep_beta, n.baseline_set",
            params={"ids": [target["id"], bystander["id"]]})

        zero_query_graph = SimpleNamespace(
            _query=lambda *a, **k: pytest.fail(
                "empty point_ids must not query the graph"),
            query=lambda *a, **k: pytest.fail(
                "empty point_ids must not query the graph"))
        assert _hydrate_rebuilt_point_baselines(
            zero_query_graph, point_ids=[]) == {
                "author_set": 0, "system_default": 0,
                "derived_judgement": 0}

        counts = _hydrate_rebuilt_point_baselines(
            proj.g, point_ids=[target["id"]])
        assert counts["author_set"] >= 1
        restored = sdk._get_point(target["id"])
        assert restored["ep_alpha"] == pytest.approx(
            restored["baseline_alpha"])
        assert restored["ep_beta"] == pytest.approx(restored["baseline_beta"])
        assert restored["baseline_set"] is True
        untouched = sdk._get_point(bystander["id"])
        assert untouched.get("ep_alpha") is None
        assert untouched.get("baseline_set") is None
    finally:
        sdk.close()


# ── 2. second walk resolves from FalkorDB with no record read / hydrate ────


def test_second_walk_hits_hydrated_cache_without_record_read(monkeypatch):
    sdk = _fresh_sdk()
    try:
        seed_key, nbr_key = "p-cold-2-16698", "o-nbr-2-16698"
        record = _FakeRecord(
            rows={("Point", seed_key): _point_row(seed_key, "claim two"),
                  ("Object", nbr_key): _object_row(nbr_key, "Beta")},
            relations=[_relation("Point", seed_key, "Object", nbr_key)],
        )
        conns = _install_record(monkeypatch, record)
        _arm_partial_residency(sdk, monkeypatch)
        monkeypatch.setenv("TORTOISE_CACHE_REHYDRATE", "1")
        monkeypatch.setattr(sdk, "_tortoise_fts_query", lambda q, **k: [])
        with record_writer.use_record_tenant("org1", "g1"):
            sdk._recall_subgraph(seed_key, depth=1, completeness="full")

        # Now the seed is resident: the second walk must not read the record or
        # call the hydrator at all.
        cache_rehydrate.reset_rehydrate_counts()
        opens_before = len(conns)
        monkeypatch.setattr(
            cache_rehydrate, "hydrate_node_closure",
            lambda *a, **k: pytest.fail("second walk must hit the cache"))
        monkeypatch.setattr(
            record_serve, "open_record",
            lambda *a, **k: pytest.fail("second walk must not read the record"))

        with record_writer.use_record_tenant("org1", "g1"):
            res2 = sdk._recall_subgraph(seed_key, depth=1, completeness="full")

        assert "hydrated" not in res2["stats"]
        assert {seed_key, nbr_key} <= {n["id"] for n in res2["nodes"]}
        assert len(conns) == opens_before
        assert cache_rehydrate.rehydrate_counts()["hydrated"] == 0
    finally:
        sdk.close()


# ── 3. pathological fan-out truncates cleanly ───────────────────────────────


def test_pathological_fanout_truncates_cleanly(monkeypatch):
    sdk = _fresh_sdk()
    try:
        seed_key = "p-hub-16698"
        rows = {("Point", seed_key): _point_row(seed_key, "hub claim")}
        relations = []
        for i in range(8):
            nk = f"p-fan-{i}-16698"
            rows[("Point", nk)] = _point_row(nk, f"fan claim {i}")
            relations.append(_relation("Point", seed_key, "Point", nk))
        record = _FakeRecord(rows=rows, relations=relations)
        _install_record(monkeypatch, record)
        _arm_partial_residency(sdk, monkeypatch)
        monkeypatch.setenv("TORTOISE_CACHE_REHYDRATE", "1")
        monkeypatch.setenv(cache_rehydrate.REHYDRATE_MAX_NEIGHBORS_ENV, "2")
        monkeypatch.setattr(sdk, "_tortoise_fts_query", lambda q, **k: [])

        with record_writer.use_record_tenant("org1", "g1"):
            res = sdk._recall_subgraph(seed_key, depth=1, completeness="full")

        assert res["stats"]["hydrated"] is True
        assert res["stats"]["truncated"] is True
        assert len(res["nodes"]) <= 3, res["nodes"]
        assert cache_rehydrate.rehydrate_counts()["truncated"] >= 1
    finally:
        sdk.close()


# ── 4. counter-test: rehydrate disabled reproduces the pre-fix answer ───────


def test_disabled_rehydrate_keeps_the_old_faulted_in_one_node_answer(
        monkeypatch):
    sdk = _fresh_sdk()
    try:
        seed_key = "p-cold-off-16698"
        record = _FakeRecord(
            rows={("Point", seed_key): _point_row(seed_key, "still cold")})
        _install_record(monkeypatch, record)
        _arm_partial_residency(sdk, monkeypatch)
        monkeypatch.setenv("TORTOISE_CACHE_REHYDRATE", "0")
        monkeypatch.setattr(sdk, "_tortoise_fts_query", lambda q, **k: [])

        with record_writer.use_record_tenant("org1", "g1"):
            res = sdk._recall_subgraph(seed_key, depth=1, completeness="full")

        assert len(res["nodes"]) == 1
        assert res["nodes"][0]["id"] == seed_key
        assert res["nodes"][0]["residency"] == "faulted-in"
        assert res["edges"] == []
        assert res["stats"]["depth"] == 0
        assert res["stats"]["residency"] == "faulted-in"
        assert res["stats"]["truncated"] is False
        assert "hydrated" not in res["stats"]
        # Nothing was written into the cache.
        seeds_after, exact_after = sdk._resolve_subgraph_seed(
            seed_key, exact_only=True)
        assert seeds_after == [] and exact_after is False
        assert cache_rehydrate.rehydrate_counts()["attempts"] == 0
    finally:
        sdk.close()


# ── 5. fault-in admission & cooldown + recency stamping ────────────────────


def test_fault_in_missing_admission_cooldown_and_recency_stamp(
        monkeypatch, tmp_path):
    from tortoise.sdk import _fault_in_missing

    sdk = _fresh_sdk()
    try:
        hot_key, nbr_key = "p-hot-16698", "o-hot-nbr-16698"
        record = _FakeRecord(
            rows={("Point", hot_key): _point_row(hot_key, "hot claim"),
                  ("Object", nbr_key): _object_row(nbr_key, "Hot Corp")},
            relations=[_relation("Point", hot_key, "Object", nbr_key)])
        _install_record(monkeypatch, record)
        monkeypatch.setenv("TORTOISE_CACHE_REHYDRATE", "1")
        usage_path = tmp_path / "usage.jsonl"
        monkeypatch.setenv("TORTOISE_USAGE_SIGNAL", "1")
        monkeypatch.setenv("TORTOISE_USAGE_SIGNAL_PATH", str(usage_path))

        scheduled: list[int] = []
        real_enqueue = cache_rehydrate.enqueue_rehydration

        def _spy_enqueue(sdk_arg, **kwargs):
            n = real_enqueue(sdk_arg, **kwargs)
            scheduled.append(n)
            return n

        monkeypatch.setattr(cache_rehydrate, "enqueue_rehydration", _spy_enqueue)
        hit_props = {hot_key: {"content": "hot claim",
                               "pointKind": "statement"}}

        with record_writer.use_record_tenant("org1", "g1"):
            first = _fault_in_missing(sdk, "point", [hot_key],
                                      hit_props=hit_props)
            assert first[hot_key]["residency"] == "faulted-in"
            second = _fault_in_missing(sdk, "point", [hot_key],
                                       hit_props=hit_props)
            third = _fault_in_missing(sdk, "point", [hot_key],
                                      hit_props=hit_props)
            fourth = _fault_in_missing(sdk, "point", [hot_key],
                                       hit_props=hit_props)
            assert second[hot_key]["residency"] == "faulted-in"
            assert third[hot_key]["residency"] == "faulted-in"
            assert fourth[hot_key]["residency"] == "faulted-in"

        # 1st touch schedules 0; 2nd promotes 1; 3rd and 4th hit the cooldown
        # check before appending touches (skipped_cooldown), so they schedule 0.
        assert scheduled == [0, 1, 0, 0], scheduled

        # The background promotion lands the node and stamps its recency.
        deadline = time.time() + 8.0
        while time.time() < deadline:
            counts = cache_rehydrate.rehydrate_counts()
            if counts["hydrated"] >= 1 and usage_path.exists() \
                    and usage_path.read_text().strip():
                break
            time.sleep(0.05)
        assert cache_rehydrate.rehydrate_counts()["hydrated"] == 1
        resident, resident_exact = sdk._resolve_subgraph_seed(
            hot_key, exact_only=True)
        assert resident_exact is True
        assert ("Point", hot_key) in resident
        events = [json.loads(line)
                  for line in usage_path.read_text().splitlines() if line]
        serves = [e for e in events if e.get("event") == "serve"]
        assert any(e.get("label") == "Point" and e.get("key") == hot_key
                   and e.get("tenant") == "org1" for e in serves), events
        # The closure neighbour was materialised for context, never served to
        # the caller — it must not enter the eviction hot set.
        assert not any(e.get("label") == "Object" and e.get("key") == nbr_key
                       for e in serves), events
    finally:
        sdk.close()


def test_fault_in_promotion_survives_closed_request_sdk(monkeypatch):
    """A request-scoped SDK closed before the worker runs stays closed."""
    from tortoise.sdk import _fault_in_missing

    real_executor = cache_rehydrate._executor

    def _gate_executor(gate_event):
        class _GatedExecutor:
            def submit(self, fn, *args, **kwargs):
                def _after_close():
                    gate_event.wait(5.0)
                    return fn(*args, **kwargs)
                return real_executor().submit(_after_close)
        return _GatedExecutor()

    db_path = os.path.join(tempfile.mkdtemp(prefix="tortoise_rehydrate_closed_"),
                           "test.db")
    sdk = TortoiseSDK(db_path)
    observer = None
    gate = None
    try:
        hot_key = "p-closed-16698"
        record = _FakeRecord(
            rows={("Point", hot_key): _point_row(hot_key, "closed sdk claim")})
        _install_record(monkeypatch, record)
        monkeypatch.setenv("TORTOISE_CACHE_REHYDRATE", "1")

        gate = threading.Event()
        monkeypatch.setattr(cache_rehydrate, "_executor",
                            lambda: _gate_executor(gate))
        hit_props = {hot_key: {"content": "closed sdk claim",
                               "pointKind": "statement"}}

        with record_writer.use_record_tenant("org1", "g1"):
            _fault_in_missing(sdk, "point", [hot_key], hit_props=hit_props)
            _fault_in_missing(sdk, "point", [hot_key], hit_props=hit_props)

        sdk.close()
        assert sdk._t_closed is True
        assert sdk._proj is None
        gate.set()

        deadline = time.time() + 8.0
        while time.time() < deadline:
            if (cache_rehydrate.rehydrate_counts()["hydrated"] >= 1
                    and cache_rehydrate._PENDING == 0):
                break
            time.sleep(0.05)
        assert cache_rehydrate.rehydrate_counts()["hydrated"] == 1
        assert sdk._t_closed is True
        assert sdk._proj is None, "worker must not reopen the closed request SDK"

        observer = TortoiseSDK(db_path)
        rows = observer._get_proj().g._query(
            "MATCH (n:Point {id: $id}) RETURN n.id",
            params={"id": hot_key}).result_set
        assert rows and rows[0][0] == hot_key
    finally:
        if gate is not None:
            gate.set()
        if observer is not None:
            observer.close()
        sdk.close()

    # Borrowed-projection arm (#16698 review R5): an embedded SDK (no db_uri /
    # file db_path) is borrowed via `sdk_ref`; once closed, the worker must
    # refuse it without touching `_get_proj()` or hydrating anything.
    stub_get_proj_calls: list[bool] = []
    stub_sdk = SimpleNamespace(
        _db_uri=None, _db_path=None, _namespace=None, _graph_name=None,
        _proj=None, _t_closed=False,
        _get_proj=lambda: stub_get_proj_calls.append(True))
    borrowed_pid = "p-borrowed-closed-16698"
    borrowed_gate = threading.Event()
    monkeypatch.setattr(cache_rehydrate, "_executor",
                        lambda: _gate_executor(borrowed_gate))
    cache_rehydrate.reset_rehydrate_counts()
    try:
        # First touch primes admission; the enqueue below is the second touch.
        assert not cache_rehydrate.record_touch_and_should_admit(
            "org1", "g1", "Point", borrowed_pid, immediate=False)
        scheduled = cache_rehydrate.enqueue_rehydration(
            stub_sdk, org_id="org1", graph_id="g1",
            items=[("Point", borrowed_pid)])
        assert scheduled == 1
        stub_sdk._t_closed = True
        borrowed_gate.set()
        deadline = time.time() + 8.0
        while time.time() < deadline:
            if cache_rehydrate._PENDING == 0:
                break
            time.sleep(0.05)
        assert cache_rehydrate._PENDING == 0
        assert stub_get_proj_calls == []
        assert cache_rehydrate.rehydrate_counts()["hydrated"] == 0
    finally:
        borrowed_gate.set()


def test_non_positive_admission_window_falls_back_to_default(monkeypatch):
    """A `<= 0` window would prune every prior touch and break min_touches>=2."""
    for raw in ("0", "-5"):
        monkeypatch.setenv(cache_rehydrate.REHYDRATE_WINDOW_S_ENV, raw)
        assert cache_rehydrate.window_seconds() == cache_rehydrate._DEFAULT_WINDOW_S


def test_non_finite_env_overrides_fall_back_to_defaults(monkeypatch):
    """Non-finite env values must not reach int()/round() and overflow."""
    for raw in ("inf", "-inf", "nan", "1e999"):
        monkeypatch.setenv(cache_rehydrate.REHYDRATE_WINDOW_S_ENV, raw)
        assert (cache_rehydrate.window_seconds()
                == cache_rehydrate._DEFAULT_WINDOW_S)
        monkeypatch.setenv(cache_rehydrate.REHYDRATE_COOLDOWN_S_ENV, raw)
        assert (cache_rehydrate.cooldown_seconds()
                == cache_rehydrate._DEFAULT_COOLDOWN_S)
        monkeypatch.setenv(cache_rehydrate.REHYDRATE_TIMEOUT_S_ENV, raw)
        assert (cache_rehydrate.timeout_seconds()
                == cache_rehydrate._DEFAULT_TIMEOUT_S)
        monkeypatch.setenv(cache_rehydrate.REHYDRATE_MIN_TOUCHES_ENV, raw)
        assert (cache_rehydrate.min_touches_config()
                == cache_rehydrate._DEFAULT_MIN_TOUCHES)

    # An explicit non-finite timeout_s must fall back to the default rather than
    # overflow `round(inf * 1000)`.
    sdk = _fresh_sdk()
    try:
        seed_key = "p-inf-timeout-16698"
        record = _FakeRecord(
            rows={("Point", seed_key): _point_row(seed_key, "inf claim")})
        _install_record(monkeypatch, record)
        monkeypatch.setattr(cache_rehydrate, "_monotonic", lambda: 0.0)
        res = cache_rehydrate.hydrate_node_closure(
            sdk._get_proj(), org_id="org1", graph_id="g1",
            label="Point", key=seed_key, timeout_s=float("inf"))
        assert res.hydrated is True
        tightened = [ps for text, ps in record.sql
                     if "set_config('statement_timeout'" in text]
        assert tightened and tightened[0] == ("1500",), tightened
    finally:
        sdk.close()


def test_fault_in_missing_record_read_path_admits_on_second_touch(monkeypatch):
    """The `hit_props is None` (open_record) arm also enqueues on 2nd touch."""
    from tortoise.sdk import _fault_in_missing

    sdk = _fresh_sdk()
    try:
        hot_key = "p-hot-open-16698"
        record = _FakeRecord(
            rows={("Point", hot_key): _point_row(hot_key, "hot record claim")})
        _install_record(monkeypatch, record)
        monkeypatch.setenv("TORTOISE_CACHE_REHYDRATE", "1")

        scheduled: list[int] = []
        real_enqueue = cache_rehydrate.enqueue_rehydration

        def _spy_enqueue(sdk_arg, **kwargs):
            n = real_enqueue(sdk_arg, **kwargs)
            scheduled.append(n)
            return n

        monkeypatch.setattr(cache_rehydrate, "enqueue_rehydration", _spy_enqueue)

        with record_writer.use_record_tenant("org1", "g1"):
            first = _fault_in_missing(sdk, "point", [hot_key])
            second = _fault_in_missing(sdk, "point", [hot_key])

        assert first[hot_key]["residency"] == "faulted-in"
        assert first[hot_key]["content"] == "hot record claim"
        assert second[hot_key]["residency"] == "faulted-in"
        # 1st touch schedules nothing; 2nd touch admits exactly one promotion.
        assert scheduled == [0, 1], scheduled
    finally:
        sdk.close()


# ── 6. record-serve point/entity doors promote hot hits ────────────────────


def test_point_record_serve_promotes_hot_hit_and_skips_internal_accessor(
        monkeypatch):
    """A caller-facing record hit promotes on 2nd touch; served_out=None does not."""
    sdk = _fresh_sdk()
    try:
        point_id = "p-record-serve-16698"
        record = _FakeRecord(
            rows={("Point", point_id): _point_row(point_id, "record served claim")})
        _install_record(monkeypatch, record)
        monkeypatch.setenv(record_serve.RECORD_SERVE_ENV,
                           record_serve.MODE_RECORD)
        monkeypatch.setenv("TORTOISE_CACHE_REHYDRATE", "1")

        calls: list[dict] = []
        real_enqueue = cache_rehydrate.enqueue_rehydration

        def _spy_enqueue(sdk_arg, **kwargs):
            n = real_enqueue(sdk_arg, **kwargs)
            calls.append({"kwargs": dict(kwargs), "scheduled": n})
            return n

        monkeypatch.setattr(cache_rehydrate, "enqueue_rehydration", _spy_enqueue)

        with record_writer.use_record_tenant("org1", "g1"):
            # The internal accessor (served_out=None) is cache-only: no promote.
            assert sdk._get_point(point_id) == {}
            assert calls == [], calls
            served: dict = {}
            first = sdk._get_point(point_id, served_out=served)
            assert first["id"] == point_id
            assert served.get("servedFrom") == "record"
            second = sdk._get_point(point_id, served_out={})
            assert second["id"] == point_id

        assert [c["scheduled"] for c in calls] == [0, 1], calls
        assert calls[-1]["kwargs"]["org_id"] == "org1"
        assert calls[-1]["kwargs"]["graph_id"] == "g1"
        assert calls[-1]["kwargs"]["items"] == [("Point", point_id)]

        deadline = time.time() + 8.0
        while time.time() < deadline:
            if (cache_rehydrate.rehydrate_counts()["hydrated"] >= 1
                    and cache_rehydrate._PENDING == 0):
                break
            time.sleep(0.05)
        assert cache_rehydrate.rehydrate_counts()["hydrated"] >= 1
        rows = sdk._get_proj().g._query(
            "MATCH (n:Point {id: $id}) RETURN n.id",
            params={"id": point_id}).result_set
        assert rows and rows[0][0] == point_id
    finally:
        sdk.close()


def test_entity_record_serve_promotes_hot_hit_and_skips_invisible(monkeypatch):
    """A visible record hit promotes with its matched label; hidden never does."""
    from tortoise.ep_visibility import ep_visibility_scope

    sdk = _fresh_sdk()
    try:
        entity_id = "o-record-serve-16698"
        record = _FakeRecord(
            rows={("Object", entity_id): _object_row(entity_id, "Record Serve Corp")})
        _install_record(monkeypatch, record)
        monkeypatch.setenv(record_serve.RECORD_SERVE_ENV,
                           record_serve.MODE_RECORD)
        monkeypatch.setenv("TORTOISE_CACHE_REHYDRATE", "1")

        calls: list[dict] = []
        real_enqueue = cache_rehydrate.enqueue_rehydration

        def _spy_enqueue(sdk_arg, **kwargs):
            n = real_enqueue(sdk_arg, **kwargs)
            calls.append({"kwargs": dict(kwargs), "scheduled": n})
            return n

        monkeypatch.setattr(cache_rehydrate, "enqueue_rehydration", _spy_enqueue)

        with record_writer.use_record_tenant("org1", "g1"):
            # A withheld entity is filtered after the record read and before
            # any promotion — it must never be enqueued.
            with ep_visibility_scope(["some-other-id"]):
                assert sdk.get_entity(entity_id) == {}
                assert calls == [], calls
            first = sdk.get_entity(entity_id)
            assert first["id"] == entity_id
            assert first.get("servedFrom") == "record"
            second = sdk.get_entity(entity_id)
            assert second["id"] == entity_id

        assert [c["scheduled"] for c in calls] == [0, 1], calls
        assert calls[-1]["kwargs"]["items"] == [("Object", entity_id)]

        deadline = time.time() + 8.0
        while time.time() < deadline:
            if (cache_rehydrate.rehydrate_counts()["hydrated"] >= 1
                    and cache_rehydrate._PENDING == 0):
                break
            time.sleep(0.05)
        assert cache_rehydrate.rehydrate_counts()["hydrated"] >= 1
        rows = sdk._get_proj().g._query(
            "MATCH (n:Object {id: $id}) RETURN n.id",
            params={"id": entity_id}).result_set
        assert rows and rows[0][0] == entity_id
    finally:
        sdk.close()

# ── 7. residency-gated record-serve doors + queue isolation ────────────────


def test_point_record_serve_skips_already_resident_until_evicted(monkeypatch):
    """Resident hot nodes are skipped by the known-resident LRU, re-admitted after eviction."""
    from tortoise import cache_evictor

    sdk = _fresh_sdk()
    try:
        point_id = "p-resident-16698"
        record = _FakeRecord(
            rows={("Point", point_id): _point_row(point_id, "resident claim")})
        _install_record(monkeypatch, record)
        monkeypatch.setenv(record_serve.RECORD_SERVE_ENV,
                           record_serve.MODE_RECORD)
        monkeypatch.setenv("TORTOISE_CACHE_REHYDRATE", "1")
        monkeypatch.setenv(cache_rehydrate.REHYDRATE_COOLDOWN_S_ENV, "0")

        proj = sdk._get_proj()
        proj.g._query(
            "CREATE (n:Point {id: $id, content: $content})",
            params={"id": point_id, "content": "resident claim"})
        node_id = proj.g._query(
            "MATCH (n:Point {id: $id}) RETURN id(n)",
            params={"id": point_id}).result_set[0][0]

        hydrate_calls: list[tuple[str, str]] = []
        real_hydrate = cache_rehydrate.hydrate_node_closure

        def _spy_hydrate(*args, **kwargs):
            hydrate_calls.append((kwargs.get("label"), kwargs.get("key")))
            return real_hydrate(*args, **kwargs)

        monkeypatch.setattr(cache_rehydrate, "hydrate_node_closure",
                            _spy_hydrate)
        scheduled: list[int] = []
        real_enqueue = cache_rehydrate.enqueue_rehydration

        def _spy_enqueue(sdk_arg, **kwargs):
            n = real_enqueue(sdk_arg, **kwargs)
            scheduled.append(n)
            return n

        monkeypatch.setattr(cache_rehydrate, "enqueue_rehydration",
                            _spy_enqueue)

        def _wait_pending():
            deadline = time.time() + 8.0
            while time.time() < deadline:
                if cache_rehydrate._PENDING == 0:
                    return
                time.sleep(0.05)
            pytest.fail("background rehydration did not drain")

        with record_writer.use_record_tenant("org1", "g1"):
            assert sdk._get_point(point_id, served_out={})["id"] == point_id
            assert sdk._get_point(point_id, served_out={})["id"] == point_id
            _wait_pending()
            assert hydrate_calls == [], hydrate_calls
            assert cache_rehydrate.rehydrate_counts()["hydrated"] == 0
            assert cache_rehydrate.rehydrate_counts()["skipped_resident"] >= 1

            resident_skips = cache_rehydrate.rehydrate_counts()["skipped_resident"]
            assert sdk._get_point(point_id, served_out={})["id"] == point_id
            assert sdk._get_point(point_id, served_out={})["id"] == point_id
            assert scheduled[-2:] == [0, 0], scheduled
            assert cache_rehydrate.rehydrate_counts()["skipped_resident"] >= (
                resident_skips + 2)

            graph_name = sdk._get_proj().graph_name
            scope = cache_rehydrate._target_scope(
                sdk._db_uri, sdk._db_path, sdk)
            assert cache_rehydrate._is_known_resident(
                scope, graph_name, "Point", point_id) is True
            cache_evictor._delete_nodes(
                sdk._get_proj().g,
                [cache_evictor.Candidate(
                    node_id=int(node_id), key=point_id, population="Point")],
                "id")
            assert cache_rehydrate._is_known_resident(
                scope, graph_name, "Point", point_id) is False

            assert sdk._get_point(point_id, served_out={})["id"] == point_id
            assert sdk._get_point(point_id, served_out={})["id"] == point_id
        assert scheduled[-2:] == [0, 1], scheduled
        _wait_pending()
        assert len(hydrate_calls) == 1, hydrate_calls
        assert cache_rehydrate.rehydrate_counts()["hydrated"] == 1
        rows = sdk._get_proj().g._query(
            "MATCH (n:Point {id: $id}) RETURN n.id",
            params={"id": point_id}).result_set
        assert rows and rows[0][0] == point_id
    finally:
        sdk.close()


def test_unverified_probe_backlog_never_starves_confirmed_misses(monkeypatch):
    """A saturated unverified backlog refuses unverified probes but admits confirmed misses."""
    sdk = _fresh_sdk()
    try:
        unverified_pid = "p-unverified-16698"
        confirmed_pid = "p-confirmed-16698"
        record = _FakeRecord(
            rows={("Point", confirmed_pid): _point_row(confirmed_pid, "confirmed")})
        _install_record(monkeypatch, record)
        monkeypatch.setenv("TORTOISE_CACHE_REHYDRATE", "1")

        submitted: list[tuple] = []

        class _FakeExecutor:
            def submit(self, fn, *args, **kwargs):
                submitted.append((fn, args, kwargs))
                return None

        monkeypatch.setattr(cache_rehydrate, "_executor",
                            lambda: _FakeExecutor())

        try:
            cache_rehydrate._PENDING = cache_rehydrate._MAX_UNVERIFIED_PENDING
            cache_rehydrate._PENDING_UNVERIFIED = (
                cache_rehydrate._MAX_UNVERIFIED_PENDING)
            skipped_before = cache_rehydrate.rehydrate_counts()["skipped_admission"]
            assert cache_rehydrate.enqueue_rehydration(
                sdk, org_id="org1", graph_id="g1",
                items=[("Point", unverified_pid)],
                verify_absent=True) == 0
            assert cache_rehydrate.rehydrate_counts()["skipped_admission"] == (
                skipped_before + 1)

            # First touch primes admission; the confirmed-miss enqueue is the
            # second touch and must still schedule despite the unverified backlog.
            assert not cache_rehydrate.record_touch_and_should_admit(
                "org1", "g1", "Point", confirmed_pid, immediate=False)
            assert cache_rehydrate.enqueue_rehydration(
                sdk, org_id="org1", graph_id="g1",
                items=[("Point", confirmed_pid)],
                verify_absent=False) == 1
            assert len(submitted) == 1
            _fn, _args, kwargs = submitted[0]
            assert kwargs["verify_absent"] is False
            assert kwargs["key"] == confirmed_pid
        finally:
            cache_rehydrate._PENDING = 0
            cache_rehydrate._PENDING_UNVERIFIED = 0
            submitted_fn = submitted[0] if submitted else None
        if submitted_fn is not None:
            _fn, _args, kwargs = submitted_fn
            _fn(*_args, **kwargs)
            assert cache_rehydrate.rehydrate_counts()["hydrated"] == 1
        assert cache_rehydrate._PENDING == 0
        assert cache_rehydrate._PENDING_UNVERIFIED == 0
    finally:
        cache_rehydrate._PENDING = 0
        cache_rehydrate._PENDING_UNVERIFIED = 0
        sdk.close()


def test_fetch_nodes_by_label_raises_anchor_did_not_bind_on_duplicate_key():
    """A duplicate node_key is an unbound-anchor refusal, not last-writer-wins."""
    row = _point_row("p-dup-16698", "dup claim")
    row["node_key"] = "p-dup-16698"

    class _DupCursor:
        description = None

        def execute(self, sql, params=None):
            self._rows = [dict(row), dict(row)]

        def fetchall(self):
            return [dict(r) for r in self._rows]

    with pytest.raises(record_serve.AnchorDidNotBind):
        cache_rehydrate._fetch_nodes_by_label(
            _DupCursor(), org_id="org1", graph_id="g1", label="Point",
            keys=["p-dup-16698"])

    # hydrate_node_closure catches the refusal and degrades cleanly.
    sdk = _fresh_sdk()
    try:
        seed_key = "p-seed-16698"
        nbr_key = "o-dup-16698"
        record = _FakeRecord(
            rows={("Point", seed_key): _point_row(seed_key, "seed"),
                  ("Object", nbr_key): _object_row(nbr_key, "dup object")},
            relations=[_relation("Point", seed_key, "Object", nbr_key)])

        class _DupFakeCursor(_FakeCursor):
            def execute(self, sql, params=None):
                super().execute(sql, params)
                text = sql or ""
                if "FROM public." in text and "node_key = ANY(%s)" in text:
                    self._rows = list(self._rows) + list(self._rows)

        class _DupConn(_FakeConn):
            def cursor(self, *args, **kwargs):
                return _DupFakeCursor(self)

        monkeypatch_conn = _DupConn(record)
        import tortoise.cache_rehydrate as cr
        original_open = record_serve.open_record
        record_serve.open_record = lambda *a, **k: monkeypatch_conn
        try:
            res = cr.hydrate_node_closure(
                sdk._get_proj(), org_id="org1", graph_id="g1",
                label="Point", key=seed_key)
        finally:
            record_serve.open_record = original_open
        assert res == cache_rehydrate.RehydrateResult(False, reason="error")
        assert cache_rehydrate.rehydrate_counts()["errors"] >= 1
        assert sdk._get_proj().g._query(
            "MATCH (n) WHERE n.id = $id OR n.id = $nbr RETURN n.id",
            params={"id": seed_key, "nbr": nbr_key}).result_set == []
    finally:
        sdk.close()



# ── 8. #10017 R2: record_only points never enter the graph cache ───────────


def test_record_only_points_are_never_hydrated_as_seed_or_neighbor(monkeypatch):
    """A `cache_tier='record_only'` point stays out of FalkorDB on every door."""
    from tortoise.sdk import _fault_in_missing

    sdk = _fresh_sdk()
    try:
        point_id = "p-record-only-16698"
        record = _FakeRecord(
            rows={("Point", point_id): _point_row(
                point_id, "episodic turn", cache_tier="record_only")})
        _install_record(monkeypatch, record)
        _arm_partial_residency(sdk, monkeypatch)
        monkeypatch.setenv(record_serve.RECORD_SERVE_ENV,
                           record_serve.MODE_RECORD)
        monkeypatch.setenv("TORTOISE_CACHE_REHYDRATE", "1")
        monkeypatch.setenv(cache_rehydrate.REHYDRATE_COOLDOWN_S_ENV, "0")
        monkeypatch.setattr(sdk, "_tortoise_fts_query", lambda q, **k: [])

        def _wait_pending():
            deadline = time.time() + 8.0
            while time.time() < deadline:
                if cache_rehydrate._PENDING == 0:
                    return
                time.sleep(0.05)
            pytest.fail("background rehydration did not drain")

        with record_writer.use_record_tenant("org1", "g1"):
            # Door 1: graph-walk seed.
            res = sdk._recall_subgraph(point_id, depth=1, completeness="full")
            assert res["stats"]["residency"] == "faulted-in"
            # Door 2: fault-in of a missing search hit (2 touches to admit).
            first = _fault_in_missing(sdk, "point", [point_id])
            second = _fault_in_missing(sdk, "point", [point_id])
            assert first[point_id]["content"] == "episodic turn"
            assert first[point_id]["residency"] == "faulted-in"
            assert second[point_id]["residency"] == "faulted-in"
            # Door 3: record-serve point door (2 caller-facing touches).
            assert sdk._get_point(point_id, served_out={})["id"] == point_id
            assert sdk._get_point(point_id, served_out={})["id"] == point_id

        _wait_pending()
        assert cache_rehydrate.rehydrate_counts()["hydrated"] == 0
        assert sdk._get_proj().g._query(
            "MATCH (n:Point) RETURN n.id").result_set == []
    finally:
        sdk.close()


def test_record_only_neighbor_never_consumes_max_neighbors_or_truncates(
        monkeypatch):
    """A record_only edge is excluded BEFORE LIMIT so a graph nbr still lands."""
    sdk = _fresh_sdk()
    try:
        seed_key = "p-tier-seed-16698"
        ro_key = "p-tier-ro-16698"
        graph_key = "p-tier-graph-16698"
        record = _FakeRecord(
            rows={
                ("Point", seed_key): _point_row(seed_key, "seed claim"),
                ("Point", ro_key): _point_row(
                    ro_key, "turn claim", cache_tier="record_only"),
                ("Point", graph_key): _point_row(graph_key, "graph claim"),
            },
            relations=[
                _relation("Point", seed_key, "Point", ro_key),
                _relation("Point", seed_key, "Point", graph_key),
            ],
        )
        _install_record(monkeypatch, record)

        res = cache_rehydrate.hydrate_node_closure(
            sdk._get_proj(), org_id="org1", graph_id="g1",
            label="Point", key=seed_key, max_neighbors=1)

        assert res.hydrated is True
        assert res.truncated is False
        g = sdk._get_proj().g
        node_ids = {row[0] for row in g._query(
            "MATCH (n:Point) RETURN n.id").result_set}
        assert node_ids == {seed_key, graph_key}, node_ids
        edge_ids = {row[0] for row in g._query(
            "MATCH (a)-[r]->(b) RETURN b.id").result_set}
        assert ro_key not in edge_ids, edge_ids
    finally:
        sdk.close()


def test_tier_filter_python_defense_in_depth_refuses_record_only_rows():
    """Even a cursor ignoring the SQL tier predicate cannot hydrate record_only."""
    sdk = _fresh_sdk()
    try:
        seed_key = "p-dd-seed-16698"
        ro_key = "p-dd-ro-16698"
        seed_row = _point_row(seed_key, "seed claim")
        ro_row = _point_row(ro_key, "turn claim", cache_tier="record_only")

        class _TierIgnoringCursor:
            description = None

            def __init__(self, mode):
                self._mode = mode
                self._rows = []

            def execute(self, sql, params=None):
                text = sql or ""
                ps = tuple(params or ())
                if "current_setting('app.current_org_id'" in text:
                    self._rows = [{"tenant": "org1", "bypassing": False}]
                elif "set_config('statement_timeout'" in text:
                    self._rows = [{"set_config": ps[0] if ps else None}]
                elif "set_config(" in text or "record_lifecycle_events_for_batch" in text:
                    self._rows = []
                elif "FROM public.relation" in text:
                    if self._mode == "neighbour":
                        limit = ps[6] if len(ps) > 6 else len(ps)
                        self._rows = [_relation(
                            "Point", seed_key, "Point", ro_key)][:limit]
                    else:
                        self._rows = []
                elif "FROM public.point" in text and "node_key = ANY" in text:
                    self._rows = ([dict(ro_row)]
                                  if self._mode == "neighbour" else [])
                elif "FROM public.point" in text and "node_key = %s" in text:
                    self._rows = [dict(ro_row)
                                  if self._mode == "seed" else dict(seed_row)]
                else:
                    self._rows = []

            def fetchall(self):
                return list(self._rows)

            def fetchone(self):
                return self._rows[0] if self._rows else None

            def close(self):
                pass

        class _TierIgnoringConn:
            def __init__(self, mode):
                self._mode = mode
                self.closed = False

            def cursor(self, *args, **kwargs):
                return _TierIgnoringCursor(self._mode)

            def close(self):
                self.closed = True

        seed_res = cache_rehydrate.hydrate_node_closure(
            sdk._get_proj(), org_id="org1", graph_id="g1",
            label="Point", key=ro_key, conn=_TierIgnoringConn("seed"))
        assert seed_res.hydrated is False
        assert seed_res.reason == "not_found"

        nbr_res = cache_rehydrate.hydrate_node_closure(
            sdk._get_proj(), org_id="org1", graph_id="g1",
            label="Point", key=seed_key, conn=_TierIgnoringConn("neighbour"))
        assert nbr_res.hydrated is True
        node_ids = {row[0] for row in sdk._get_proj().g._query(
            "MATCH (n:Point) RETURN n.id").result_set}
        assert node_ids == {seed_key}, node_ids
    finally:
        sdk.close()


def _verify_coverage(monkeypatch, *labels, scope=("org1", "g1")):
    """Cache a VERIFIED coverage verdict for each label through the real gate."""
    monkeypatch.setenv("TORTOISE_RECORD_DSN", "postgresql://localhost/record")
    monkeypatch.setattr(record_vector, "_record_vector_count",
                        lambda *a, **k: 5, raising=True)
    for label in labels:
        verdict = record_vector.coverage(
            label, record_vector._Scope(*scope), graph_vectors=5)
        assert verdict.verified is True


def test_hydrate_omits_embedding_when_record_coverage_is_verified(monkeypatch):
    _verify_coverage(monkeypatch, "subject", "object")
    sdk = _fresh_sdk()
    try:
        vec = [0.25] * 384
        subj_key, obj_key = "s-vec-13629", "o-vec-13629"
        record = _FakeRecord(
            rows={
                ("Subject", subj_key): {
                    "id": subj_key,
                    "name": "Daniel",
                    "embedding": vec,
                    "props": {},
                },
                ("Object", obj_key): {
                    "id": obj_key,
                    "name": "Tortoise",
                    "embedding": vec,
                    "props": {},
                },
            },
            relations=[_relation("Subject", subj_key, "Object", obj_key, "related")],
        )
        _install_record(monkeypatch, record)
        res = cache_rehydrate.hydrate_node_closure(
            sdk._get_proj(), org_id="org1", graph_id="g1",
            label="Subject", key=subj_key)
        assert res.hydrated is True
        rows = sdk._get_proj().g._query(
            "MATCH (n) WHERE n.id IN ['s-vec-13629', 'o-vec-13629'] "
            "RETURN n.id, n.embedding"
        ).result_set
        by_id = {row[0]: row[1] for row in rows}
        assert set(by_id) == {subj_key, obj_key}
        assert by_id[subj_key] is None
        assert by_id[obj_key] is None
    finally:
        sdk.close()


def test_hydrate_preserves_embedding_when_coverage_is_unproven(monkeypatch):
    sdk = _fresh_sdk()
    try:
        vec = [0.25] * 384
        subj_key = "s-vec-keep-13629"
        record = _FakeRecord(
            rows={
                ("Subject", subj_key): {
                    "id": subj_key,
                    "name": "Daniel",
                    "embedding": vec,
                    "props": {},
                },
            },
            relations=[],
        )
        _install_record(monkeypatch, record)
        res = cache_rehydrate.hydrate_node_closure(
            sdk._get_proj(), org_id="org1", graph_id="g1",
            label="Subject", key=subj_key)
        assert res.hydrated is True
        rows = sdk._get_proj().g._query(
            "MATCH (n:Subject {id: 's-vec-keep-13629'}) RETURN n.embedding"
        ).result_set
        assert len(rows) == 1
        assert rows[0][0] is not None
        assert len(rows[0][0]) == 384
    finally:
        sdk.close()


def test_hydrate_preserves_embedding_when_an_addressing_type_is_unproven(
        monkeypatch):
    """:Point` is addressed by both `point` and `operator` — ALL must stop."""
    _verify_coverage(monkeypatch, "point")
    sdk = _fresh_sdk()
    try:
        vec = [0.25] * 384
        point_key = "p-partial-13629"
        record = _FakeRecord(
            rows={
                ("Point", point_key): _point_row(
                    point_key, "a claim", embedding=vec),
            },
            relations=[],
        )
        _install_record(monkeypatch, record)
        res = cache_rehydrate.hydrate_node_closure(
            sdk._get_proj(), org_id="org1", graph_id="g1",
            label="Point", key=point_key)
        assert res.hydrated is True
        rows = sdk._get_proj().g._query(
            "MATCH (n:Point {id: 'p-partial-13629'}) RETURN n.embedding"
        ).result_set
        assert len(rows) == 1
        assert rows[0][0] is not None
        assert len(rows[0][0]) == 384
    finally:
        sdk.close()


def test_hydrate_omitting_point_embedding_does_not_write_verbatim_marker(monkeypatch):
    _verify_coverage(monkeypatch, "point", "operator")
    sdk = _fresh_sdk()
    try:
        vec = [0.25] * 384
        point_key = "p-verbatim-13629"
        record = _FakeRecord(
            rows={
                ("Point", point_key): _point_row(
                    point_key, "a claim",
                    embedding=vec, embedding_verbatim=True),
            },
            relations=[],
        )
        _install_record(monkeypatch, record)
        res = cache_rehydrate.hydrate_node_closure(
            sdk._get_proj(), org_id="org1", graph_id="g1",
            label="Point", key=point_key)
        assert res.hydrated is True
        rows = sdk._get_proj().g._query(
            "MATCH (n:Point {id: 'p-verbatim-13629'}) "
            "RETURN n.embedding, n.embedding_verbatim"
        ).result_set
        assert len(rows) == 1
        assert rows[0][0] is None
        assert rows[0][1] is None
    finally:
        sdk.close()
