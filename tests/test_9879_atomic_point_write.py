"""#9879 — the atomic point write: concurrent identical writers mint ONE Point.

Two stores, two mechanisms, one invariant: 0 duplicate Points minted by two
concurrent identical writes.

* Embedded (no Postgres record): the process-local striped lock in
  ``dedup_service.claim_write_locks`` serialises every identity of the write
  (content hash, key, explicit id), so a key write and a content write of the
  same claim share a stripe and the second writer resolves the dedup hit.
* Hosted / record-armed (Postgres is the system of record): a session-level
  Postgres advisory lock per identity is taken in the ``_create_point`` wrapper
  and the authoritative record dedup hit is resolved under it, before minting.
  The PointAdded record commits before the cache fold while the locks stay held
  until after the fold, so a writer in another process waits and then folds onto
  the committed row instead of reading absent and creating a second one.

The 2026-11-17 hosted reproduction in the issue is the overlapping-refused-call
shape: an abandoned first dispatch is still running when the retry arrives. The
regression test forces that ordering deterministically on the embedded lane and
drives the record path through a shared in-memory record double with a real
blocking advisory-lock implementation (and, when ``TEST_RECORD_DB_URI`` is set,
against real Postgres).
"""
from __future__ import annotations

import contextlib
import os
import threading
import time

import pytest

from tortoise import dedup_service as svc
from tortoise import record_projection, record_serve, record_writer
from tortoise.sdk import TortoiseSDK


@pytest.fixture(autouse=True)
def _hermetic_record_env(monkeypatch):
    for name in (
        record_writer.RECORD_DSN_ENV,
        record_writer.RECORD_ORG_ENV,
        record_writer.RECORD_GRAPH_ENV,
        record_writer.RECORD_SINGLE_TENANT_ENV,
    ):
        monkeypatch.delenv(name, raising=False)
    yield


def _point_count(sdk: TortoiseSDK, content: str) -> int:
    rows = sdk._get_proj().g.query(
        "MATCH (n:Point {content:$c}) RETURN n.id",
        params={"c": content},
    ).result_set
    return len(rows)


# ── embedded / SDK lane ────────────────────────────────────────────────────

def _run_pair_create(sdk: TortoiseSDK, content: str, **props) -> list[str | None]:
    barrier = threading.Barrier(2)
    ids: list[str | None] = [None, None]
    errors: list[BaseException] = []

    def _go(slot: int, _sdk=sdk, _content=content,
            _barrier=barrier, _ids=ids, _errors=errors) -> None:
        try:
            _barrier.wait(timeout=10)
            point = _sdk._create_point("statement", _content, dedup=True, **props)
            _ids[slot] = point.get("id")
        except BaseException as exc:
            _errors.append(exc)

    threads = [threading.Thread(target=_go, args=(i,)) for i in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert not errors, errors
    return ids


def test_concurrent_identical_creates_mint_exactly_one_point(sdk_factory):
    """Two threads, same content, dedup=True -> one Point, same id (5 rounds)."""
    for round_no in range(5):
        sdk = sdk_factory()
        try:
            content = f"9879 concurrent identical content {round_no}"
            ids = _run_pair_create(sdk, content)
            assert _point_count(sdk, content) == 1, (
                f"round {round_no}: concurrent identical writes minted "
                f"{_point_count(sdk, content)} Points")
            assert ids[0] == ids[1] and ids[0], (
                f"round {round_no}: writers returned different ids {ids!r}")
        finally:
            sdk.close()


def test_17669_concurrent_and_nested_retries_share_the_stored_kind(sdk_factory):
    sdk = sdk_factory()
    try:
        content = "Concurrent observations of the same event"
        ids = _run_pair_create(sdk, content, pointKind="observation")
        retry = sdk._create_point(
            "statement", content, dedup=True, props={"pointKind": "observation"})
        assert _point_count(sdk, content) == 1
        assert ids[0] == ids[1] == retry["folded_into"] == retry["id"]
        assert retry["pointKind"] == "observation"
    finally:
        sdk.close()


def test_concurrent_key_and_content_writer_fold_to_one_point(sdk_factory):
    """A key write and a plain content write of the same claim share a stripe.

    Pre-fix the lock keyed on ``props.get("id") or props.get("key") or
    content_hash``, so writer A (key) and writer B (content) held DIFFERENT
    stripes and both minted on every round.
    """
    sdk = sdk_factory()
    try:
        content = "9879 cross-identity key/content claim"
        barrier = threading.Barrier(2)
        ids: list[str | None] = [None, None]
        errors: list[BaseException] = []

        def _go(slot: int) -> None:
            try:
                barrier.wait(timeout=10)
                props = {"dedup": True}
                if slot == 0:
                    props["key"] = "9879-cross-identity-key"
                point = sdk._create_point("statement", content, **props)
                ids[slot] = point.get("id")
            except BaseException as exc:
                errors.append(exc)

        threads = [threading.Thread(target=_go, args=(i,))
                   for i in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)

        assert not errors, errors
        assert _point_count(sdk, content) == 1, (
            f"key/content concurrent writers minted "
            f"{_point_count(sdk, content)} Points")
        assert ids[0] == ids[1] and ids[0], ids
    finally:
        sdk.close()


def test_concurrent_same_key_writers_fold_to_one_point(sdk_factory):
    """The issue's CASE J: two writers with the SAME key (different content)."""
    sdk = sdk_factory()
    try:
        dedup_label = "9879-case-j"
        barrier = threading.Barrier(2)
        ids: list[str | None] = [None, None]
        errors: list[BaseException] = []

        def _go(slot: int) -> None:
            try:
                barrier.wait(timeout=10)
                point = sdk._create_point(
                    "statement", f"9879 keyed claim content {slot}",
                    dedup=True, key=dedup_label)
                ids[slot] = point.get("id")
            except BaseException as exc:
                errors.append(exc)

        threads = [threading.Thread(target=_go, args=(i,))
                   for i in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)

        assert not errors, errors
        rows = sdk._get_proj().g.query(
            "MATCH (n:Point {key:$k}) RETURN n.id",
            params={"k": dedup_label},
        ).result_set
        assert len(rows) == 1, (
            f"concurrent same-key writers minted {len(rows)} Points")
        assert ids[0] == ids[1] == rows[0][0], ids
    finally:
        sdk.close()


def test_overlapping_retry_during_abandoned_write_mints_one_point(sdk_factory):
    """The 2026-11-17 reproducer: a retry arrives while the first is in flight.

    Writer A's dedup READ completed BEFORE writer B (the retry) ran, then A's
    write was held (an abandoned dispatch still running after a wait-bound
    refusal). Pre-fix B read absent too and minted, then A minted -> 2 Points.
    With the atomic write B blocks behind A and folds onto the one Point.
    """
    sdk = sdk_factory()
    try:
        content = "9879 overlapping abandoned retry claim"
        entered = threading.Event()
        release = threading.Event()
        original = sdk._resolve_dedup_hit

        def _slow_resolve(*args, **kwargs):
            result = original(*args, **kwargs)
            if threading.current_thread().name == "abandoned-write":
                entered.set()
                assert release.wait(15), "test never released the abandoned write"
            return result

        sdk._resolve_dedup_hit = _slow_resolve
        results: dict[str, dict] = {}
        errors: list[BaseException] = []

        def _first() -> None:
            try:
                results["first"] = sdk._create_point(
                    "statement", content, dedup=True)
            except BaseException as exc:
                errors.append(exc)

        def _retry() -> None:
            try:
                results["retry"] = sdk._create_point(
                    "statement", content, dedup=True)
            except BaseException as exc:
                errors.append(exc)

        first = threading.Thread(target=_first, name="abandoned-write")
        first.start()
        assert entered.wait(15), "abandoned write never reached its dedup read"

        retry = threading.Thread(target=_retry, name="retry")
        retry.start()
        # The retry arrives while the first write is still in flight and must
        # NOT complete into a duplicate while the first is held.
        time.sleep(0.2)
        release.set()
        first.join(30)
        retry.join(30)

        assert not errors, errors
        assert _point_count(sdk, content) == 1, (
            f"overlapping retry minted {_point_count(sdk, content)} Points")
        assert results["first"]["id"] == results["retry"]["id"]
    finally:
        sdk.close()


# ── hosted / record lane ───────────────────────────────────────────────────

class _FakeRecordStore:
    """A shared in-memory record double with real blocking advisory locks."""

    def __init__(self, *, query_sleep_s: float = 0.05) -> None:
        self.rows: list[dict] = []
        self.query_sleep_s = query_sleep_s
        self.fail_next_commit = False
        self.fail_commit_with_pending = False
        self.fail_next_lock = False
        self.fail_next_query = False
        self.fail_next_unlock = False
        self.contended = threading.Event()
        self.events: list[str] = []
        self._cv = threading.Condition()
        self._locks: dict[int, int] = {}

    def acquire(self, key: int, conn_id: int, timeout: float = 10.0) -> None:
        if self.fail_next_lock:
            self.fail_next_lock = False
            raise TimeoutError(f"simulated advisory lock timeout for {key}")
        with self._cv:
            if key in self._locks and self._locks[key] != conn_id:
                self.contended.set()
            ok = self._cv.wait_for(
                lambda: key not in self._locks or self._locks[key] == conn_id,
                timeout=timeout,
            )
            if not ok:
                raise TimeoutError(f"advisory lock {key} timed out")
            self._locks[key] = conn_id

    def release(self, key: int, conn_id: int) -> None:
        with self._cv:
            if self._locks.get(key) == conn_id:
                del self._locks[key]
            self._cv.notify_all()

    def release_all(self, keys: list[int], conn_id: int) -> None:
        with self._cv:
            for key in keys:
                if self._locks.get(key) == conn_id:
                    del self._locks[key]
            self._cv.notify_all()

    def lookup(self, *, graph_id: str, point_kind: str, content: str | None,
               key_trimmed: str | None, key_only: bool) -> str | None:
        # Simulate a slow authoritative read so an un-serialised pair both read
        # absent before either commits.
        if self.query_sleep_s:
            time.sleep(self.query_sleep_s)
        with self._cv:
            rows = list(self.rows)
        if key_trimmed:
            for row in rows:
                if (row["graph_id"] == graph_id
                        and row["point_kind"] == point_kind
                        and row.get("key") == key_trimmed
                        and not row.get("is_operator")):
                    return row["node_key"]
        if not key_only and content is not None:
            for row in rows:
                if (row["graph_id"] == graph_id
                        and row["point_kind"] == point_kind
                        and row.get("content") == content
                        and not row.get("is_operator")):
                    return row["node_key"]
        return None

    def row_raw(self, node_key: str) -> dict | None:
        with self._cv:
            for row in self.rows:
                if row["node_key"] == node_key:
                    return dict(row)
        return None

    def read_node(self, node_key: str) -> dict | None:
        with self._cv:
            for row in self.rows:
                if row["node_key"] == node_key:
                    return {"id": node_key, "content": row.get("content"),
                            "pointKind": row.get("point_kind")}
        return None


class _FakeCursor:
    def __init__(self, conn: _FakeConn) -> None:
        self.conn = conn
        self.store = conn.store
        self._row: tuple | None = None

    def execute(self, sql: str, params=None) -> None:
        s = sql.strip()
        if "pg_advisory_unlock" in s:
            key = int(params[0])
            if self.store.fail_next_unlock:
                self.store.fail_next_unlock = False
                self._row = (False,)
                return
            if key in self.conn.held_locks:
                self.conn.held_locks.remove(key)
            self.store.release(key, self.conn.conn_id)
            self._row = (True,)
            return
        if "pg_advisory_lock" in s:
            key = int(params[0])
            self.store.acquire(key, self.conn.conn_id)
            self.conn.held_locks.append(key)
            self._row = None
            return
        if "FROM public.point" in s and "node_key" in s:
            norm = " ".join(s.split())
            where_part = norm.split("WHERE", 1)[1]
            if any(tok in where_part
                   for tok in ("point_kind", "is_operator", "op_type")):
                raise AssertionError(
                    "explicit-id lookup must address the row by its primary "
                    f"key alone, not filter kind/operator: {where_part!r}")
            _org, graph_id, node_key = params
            row = self.store.row_raw(node_key)
            if row is not None and row.get("graph_id") != graph_id:
                row = None
            self._row = ((row["node_key"], row.get("content"),
                          row.get("point_kind"),
                          row.get("is_operator"),
                          row.get("op_type"))
                         if row else None)
            return
        if "FROM public.relation" in s:
            self._row = None
            return
        if s.upper().startswith(("SAVEPOINT", "RELEASE", "ROLLBACK TO")):
            self._row = None
            return
        if "record_point_dedup_hit" in s:
            if self.store.fail_next_query:
                self.store.fail_next_query = False
                raise RuntimeError("simulated record dedup query failure")
            graph_id, kind, content, key_trimmed, key_only = params
            hit = self.store.lookup(
                graph_id=graph_id, point_kind=kind, content=content,
                key_trimmed=key_trimmed, key_only=bool(key_only))
            self._row = (hit,) if hit is not None else None
            return
        raise AssertionError(f"unexpected fake record SQL: {sql!r}")

    def fetchone(self):
        return self._row

    def fetchall(self):
        return [self._row] if self._row is not None else []

    def close(self) -> None:
        return None


class _FakeConn:
    _next_id = 100
    _id_lock = threading.Lock()

    def __init__(self, store: _FakeRecordStore) -> None:
        with _FakeConn._id_lock:
            _FakeConn._next_id += 1
            self.conn_id = _FakeConn._next_id
        self.store = store
        self.autocommit = False
        self.pending_rows: list[dict] = []
        self.held_locks: list[int] = []
        self.closed = False
        self.rollbacks = 0
        self.commits = 0

    def cursor(self) -> _FakeCursor:
        return _FakeCursor(self)

    def commit(self) -> None:
        if self.store.fail_commit_with_pending and self.pending_rows:
            self.store.fail_commit_with_pending = False
            raise RuntimeError("simulated record commit failure")
        if self.store.fail_next_commit:
            self.store.fail_next_commit = False
            raise RuntimeError("simulated record commit failure")
        # Mirror public.point's PRIMARY KEY (org_id, graph_id, node_key) and
        # the record write's ON CONFLICT upsert: a duplicate address replaces
        # the row, it never appends a second one.
        with self.store._cv:
            for row in self.pending_rows:
                for i, existing in enumerate(self.store.rows):
                    if (existing["graph_id"] == row["graph_id"]
                            and existing["node_key"] == row["node_key"]):
                        self.store.rows[i] = row
                        break
                else:
                    self.store.rows.append(row)
        self.pending_rows.clear()
        self.commits += 1

    def rollback(self) -> None:
        self.pending_rows.clear()
        self.rollbacks += 1

    def close(self) -> None:
        # Closing the session releases any session advisory lock (a socket
        # close does the same on real Postgres).
        if self.held_locks:
            self.store.release_all(self.held_locks, self.conn_id)
            self.held_locks.clear()
        self.closed = True


def _fake_record_armed_sdk(tmp_path, store, org, graph, *, fake):
    sdk = TortoiseSDK(
        db_path=str(tmp_path / f"g-{fake}.db"),
        event_log_path=str(tmp_path / f"log-{fake}.jsonl"),
    )
    sdk._record_tenant = (org, graph)
    sdk._pg_record_scope = lambda: (org, graph)  # type: ignore[method-assign]

    def _fake_project(record, seq, *, journal_skipped=False):
        active = record_writer._ANALYTIC_TX_CONN.get()
        if active is None:
            # A normal record write (e.g. a dedup-hit fold): emulate
            # write_live_record's own connection + commit-before-return.
            own = record_serve.open_record()
            try:
                if record.get("type") == "PointAdded":
                    point = record.get("point") or {}
                    own.pending_rows.append({
                        "graph_id": graph,
                        "point_kind": point.get("pointKind") or record.get("kind"),
                        "content": point.get("content"),
                        "key": point.get("key"),
                        "node_key": point.get("id"),
                        "is_operator": bool(point.get("is_operator")),
                    })
                own.commit()
            except Exception:
                own.close()
                return record_writer.RecordWrite(
                    outcome=record_writer.RecordWriteOutcome.REFUSED,
                    refusal="write_failed", events=1, statements=0,
                    first_seq=seq or 1, last_seq=seq or 1)
            own.close()
            store.events.append("record_committed")
            return record_writer.RecordWrite(
                outcome=record_writer.RecordWriteOutcome.APPLIED,
                events=1, statements=1,
                first_seq=seq or 1, last_seq=seq or 1)
        conn = active[0]
        if record.get("type") == "PointAdded":
            point = record.get("point") or {}
            conn.pending_rows.append({
                "graph_id": graph,
                "point_kind": point.get("pointKind") or record.get("kind"),
                "content": point.get("content"),
                "key": point.get("key"),
                "node_key": point.get("id"),
                "is_operator": bool(point.get("is_operator")),
            })
        return record_writer.RecordWrite(
            outcome=record_writer.RecordWriteOutcome.APPLIED,
            events=1, statements=1,
            first_seq=seq or 1, last_seq=seq or 1)

    sdk._write_record_projection = _fake_project
    return sdk


def _install_fake_record(monkeypatch):
    store = _FakeRecordStore()
    org, graph = "org-9879", "graph-9879"
    conns: list[_FakeConn] = []

    def _open_record(*_a, **_k):
        conn = _FakeConn(store)
        conns.append(conn)
        return conn

    monkeypatch.setattr(record_serve, "open_record", _open_record)
    monkeypatch.setattr(
        record_projection, "scope_connection",
        lambda conn, _org: conn.cursor())
    monkeypatch.setattr(
        record_serve, "read_node",
        lambda _conn, *, org_id, graph_id, label, key: store.read_node(key))
    monkeypatch.setattr(
        svc, "claim_write_locks", lambda *a, **k: contextlib.nullcontext())
    monkeypatch.setattr(
        svc, "claim_write_locks_scoped",
        lambda *a, **k: contextlib.nullcontext())
    return store, conns, org, graph


def test_concurrent_record_writers_mint_one_point_across_processes(
        tmp_path, monkeypatch):
    """Two writers with NO shared process lock (simulating two processes).

    Only the Postgres session advisory lock + record resolve can serialise
    them. ``claim_write_locks`` is disabled to model two separate processes;
    both writers otherwise share the same in-memory record double.
    """
    store, conns, org, graph = _install_fake_record(monkeypatch)
    sdk_a = _fake_record_armed_sdk(tmp_path, store, org, graph, fake="a")
    sdk_b = _fake_record_armed_sdk(tmp_path, store, org, graph, fake="b")
    results: dict[str, dict] = {}
    errors: list[BaseException] = []
    barrier = threading.Barrier(2)
    content = "9879 record concurrent identical claim"

    def _go(name: str, sdk: TortoiseSDK) -> None:
        try:
            barrier.wait(timeout=10)
            results[name] = sdk._create_point(
                "statement", content, dedup=True)
        except BaseException as exc:
            errors.append(exc)

    threads = [
        threading.Thread(target=_go, args=("a", sdk_a)),
        threading.Thread(target=_go, args=("b", sdk_b)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    try:
        assert not errors, errors
        assert len(store.rows) == 1, (
            f"two cross-process writers minted {len(store.rows)} record rows: "
            f"{store.rows!r}")
        assert results["a"]["id"] == results["b"]["id"] == store.rows[0]["node_key"]
        # The session advisory lock was actually taken and released.
        assert any(conn.commits >= 1 for conn in conns)
    finally:
        sdk_a.close()
        sdk_b.close()


@pytest.fixture
def record_alias_sdk(tmp_path, monkeypatch):
    from tests.test_9078_record_written_by_production_path import (
        _app_role_dsn,
        _ensure_record_schema,
        _new_tenant,
        _record_db,
        _seed_tenant,
    )

    tenant = _new_tenant()
    with contextlib.closing(_record_db()) as admin:
        _ensure_record_schema(admin)
        _seed_tenant(admin, tenant)
    monkeypatch.setenv("TORTOISE_RECORD_DSN", _app_role_dsn(os.environ["TEST_RECORD_DB_URI"]))
    sdk = TortoiseSDK(db_path=str(tmp_path / "alias.db"),
                      event_log_path=str(tmp_path / "alias.jsonl"))
    sdk._record_tenant = tenant
    try:
        cap = svc.CLAIM_CANDIDATE_BUDGET * 8
        sdk._get_proj().g.query(
            "UNWIND range(1, $count) AS i CREATE (:Point {id:'n'+tostring(i), "
            "pointKind:'observation', content:'noise'+tostring(i), updatedAt:'9999-01-01'})",
            params={"count": cap})
        yield sdk
    finally:
        sdk.close()
        # The record pool is process-global; hand its idle connections back.
        with contextlib.suppress(Exception):
            record_writer._release_pooled_connections()


_ALIAS = "Orchard harvest scheduling"
_PRIOR = {"id": "old", "kind": "observation", "content": _ALIAS + " starts in September",
          "key": "held", "aliases": [_ALIAS]}


@pytest.mark.parametrize("source", ["stored", "bundle", "transient", "fts"])
def test_17669_record_seeded_alias_outside_window_rejects_terminal_fold(
        record_alias_sdk, source, monkeypatch):
    from tortoise import record_lexical
    from tortoise.exceptions import BundleValidationError

    sdk = record_alias_sdk
    g = sdk._get_proj().g
    sdk._create_point("observation", "Berry", id="dead", status="retracted")
    points = [
        {"content": _ALIAS, "pointKind": "observation", "key": "fresh"},
        {"kind": "observation", "content": "Berry", "key": "fresh"},
    ]
    if source == "bundle":
        points.insert(0, dict(_PRIOR))
    else:
        sdk._create_point(**_PRIOR)
        assert "old" not in {r["id"] for r in sdk._claim_candidate_rows("observation")}
        assert "old" in svc.record_claim_seed_ids(sdk, content=_ALIAS, limit=120)
        assert sdk._resolve_authored_paraphrase(_ALIAS, "observation").prior_id == "old"
    if source in ("transient", "fts"):
        module, name = ((svc, "record_claim_seed_ids") if source == "transient"
                        else (record_lexical, "text_search"))
        original = getattr(module, name)
        failed = False

        def fail_once(*args, **kwargs):
            nonlocal failed
            if not failed:
                failed = True
                raise TimeoutError("record search timed out")
            return original(*args, **kwargs)

        monkeypatch.setattr(module, name, fail_once)
        match = "record.*seed"
    else:
        match = rf"points\[{len(points) - 1}\].*terminal point 'dead'"
    with pytest.raises(BundleValidationError, match=match):
        sdk._ingest({"points": points}, promotion_policy="auto")
    assert not g.query("MATCH (n:Point) WHERE n.batch_id IS NOT NULL RETURN n.id").result_set
    if source == "bundle":
        assert not g.query("MATCH (n:Point {id:'old'}) RETURN n.id").result_set


@pytest.mark.parametrize("ending", ["sibling", "outdated", "isClosed", "pipelineSlot"])
def test_17669_r5_record_alias_cannot_stamp_a_terminal_sibling(record_alias_sdk, ending):
    from tortoise.exceptions import BundleValidationError

    sdk = record_alias_sdk
    sdk._create_point(**_PRIOR)
    g = sdk._get_proj().g
    g.query("MATCH (n:Point {id:'old'}) SET n.updatedAt='1998', n.aliases=NULL")
    g.query("CREATE (:Point {id:'old', pointKind:'observation', updatedAt:'2000', "
            "status:$status, content:'nothing'}), "
            "(:Point {id:'old', pointKind:'observation', updatedAt:'2001', "
            "content:'Garden', aliases:[$alias], outdated:$outdated, "
            "isClosed:$closed, pipelineSlot:$slot})",
            params={"alias": _ALIAS, "status": "retracted" if ending == "sibling" else "live",
                    "outdated": ending == "outdated", "closed": ending == "isClosed",
                    "slot": "terminal" if ending == "pipelineSlot" else "active"})
    assert sdk._resolve_authored_paraphrase(_ALIAS, "observation").prior_id == "old"
    with pytest.raises(BundleValidationError, match=r"terminal.*'old'"):
        sdk._ingest({"points": [
            {"content": _ALIAS, "pointKind": "observation", "key": "fresh"},
        ]}, promotion_policy="auto")
    assert g.query("MATCH (n:Point {id:'old'}) RETURN n.batch_id").result_set == [[None]] * 3


@pytest.mark.parametrize("update", [False, True])
def test_17669_r5_reuses_validated_seeds_with_earlier_alias_writes(record_alias_sdk, monkeypatch, update):
    sdk = record_alias_sdk
    alias = "New lighthouse maintenance schedule"
    first = {**_PRIOR, "aliases": [alias]}
    if update:
        sdk._create_point(**_PRIOR)
        first.pop("id")
    calls = []
    original = svc.record_claim_seed_ids

    def lookup(*args, **kwargs):
        calls.append(kwargs["content"])
        return original(*args, **kwargs)

    monkeypatch.setattr(svc, "record_claim_seed_ids", lookup)
    result = sdk._ingest({"points": [
        first, {"content": alias, "pointKind": "observation", "key": "fresh"},
    ]}, promotion_policy="auto")
    assert result["ids"]["points"] == ["old", "old"]
    assert calls.count(alias) == 1
    assert sdk._get_point("old")["key"] == "held"


def test_record_lane_key_and_content_writers_fold_to_one_row(
        tmp_path, monkeypatch):
    """The record advisory-lock set covers key + content identities."""
    store, _conns, org, graph = _install_fake_record(monkeypatch)
    sdk = _fake_record_armed_sdk(tmp_path, store, org, graph, fake="kc")
    results: dict[str, dict] = {}
    errors: list[BaseException] = []
    barrier = threading.Barrier(2)
    content = "9879 record cross-identity key/content claim"

    def _go(name: str, key: str | None) -> None:
        try:
            barrier.wait(timeout=10)
            kwargs = {"dedup": True}
            if key is not None:
                kwargs["key"] = key
            results[name] = sdk._create_point("statement", content, **kwargs)
        except BaseException as exc:
            errors.append(exc)

    threads = [
        threading.Thread(target=_go, args=("keyed", "9879-record-key")),
        threading.Thread(target=_go, args=("content", None)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    try:
        assert not errors, errors
        assert len(store.rows) == 1, store.rows
        assert results["keyed"]["id"] == results["content"]["id"] == store.rows[0]["node_key"]
    finally:
        sdk.close()


def test_record_lane_same_key_different_content_folds_to_one_row(
        tmp_path, monkeypatch):
    """Issue CASE J on the record lane: same key, different content."""
    store, _conns, org, graph = _install_fake_record(monkeypatch)
    sdk = _fake_record_armed_sdk(tmp_path, store, org, graph, fake="sk")
    results: dict[str, dict] = {}
    errors: list[BaseException] = []
    barrier = threading.Barrier(2)
    dedup_label = "9879-case-j"

    def _go(slot: int) -> None:
        try:
            barrier.wait(timeout=10)
            results[str(slot)] = sdk._create_point(
                "statement", f"9879 record keyed content {slot}",
                dedup=True, key=dedup_label)
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=_go, args=(i,)) for i in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    try:
        assert not errors, errors
        assert len(store.rows) == 1, store.rows
        assert results["0"]["id"] == results["1"]["id"] == store.rows[0]["node_key"]
    finally:
        sdk.close()


def test_record_commit_failure_leaves_no_cache_point(tmp_path, monkeypatch):
    """The PointAdded record commits BEFORE the cache fold (#17646 finding 2)."""
    store, _conns, org, graph = _install_fake_record(monkeypatch)
    sdk = _fake_record_armed_sdk(tmp_path, store, org, graph, fake="cf")
    content = "9879 record commit failure must not land in the cache"
    # Fail the PointAdded commit specifically, not the resolve transaction's
    # own commit (which has no pending rows).
    store.fail_commit_with_pending = True
    try:
        with pytest.raises(RuntimeError, match="simulated record commit failure"):
            sdk._create_point("statement", content, dedup=True)
        assert store.rows == []
        assert _point_count(sdk, content) == 0, (
            "the cache fold ran before the record committed")
    finally:
        sdk.close()


def test_record_lock_contention_fails_closed_not_fallback(tmp_path, monkeypatch):
    """A lock-wait/query failure propagates instead of minting unguarded."""
    store, _conns, org, graph = _install_fake_record(monkeypatch)
    sdk = _fake_record_armed_sdk(tmp_path, store, org, graph, fake="cf2")
    content = "9879 lock contention must not mint unguarded"
    store.fail_next_lock = True
    try:
        with pytest.raises(TimeoutError, match="simulated advisory lock timeout"):
            sdk._create_point("statement", content, dedup=True)
        assert store.rows == []
        assert _point_count(sdk, content) == 0
    finally:
        sdk.close()


def test_record_dedup_query_error_fails_closed_not_fallback(
        tmp_path, monkeypatch):
    """A dedup-resolve query error propagates instead of minting unguarded."""
    store, _conns, org, graph = _install_fake_record(monkeypatch)
    sdk = _fake_record_armed_sdk(tmp_path, store, org, graph, fake="qf")
    content = "9879 query error must not mint unguarded"
    store.fail_next_query = True
    try:
        with pytest.raises(RuntimeError, match="simulated record dedup query"):
            sdk._create_point("statement", content, dedup=True)
        assert store.rows == []
        assert _point_count(sdk, content) == 0
    finally:
        sdk.close()


def test_record_lock_is_held_across_the_cache_fold(tmp_path, monkeypatch):
    """A contending writer blocks until the winner's cache fold finishes."""
    store, _conns, org, graph = _install_fake_record(monkeypatch)
    sdk = _fake_record_armed_sdk(tmp_path, store, org, graph, fake="fold")
    in_fold = threading.Event()
    release_fold = threading.Event()
    orig_write = sdk._graph_write_with_retry

    def _slow_write(fn, *args, **kwargs):
        what = kwargs.get("what", "")
        if ("create_point CREATE" in what
                and threading.current_thread().name == "fold-winner"):
            in_fold.set()
            assert release_fold.wait(10), "test never released the fold"
        return orig_write(fn, *args, **kwargs)

    sdk._graph_write_with_retry = _slow_write
    content = "9879 lock held across cache fold"
    results: dict[str, dict] = {}
    errors: list[BaseException] = []

    def _go(name: str) -> None:
        try:
            results[name] = sdk._create_point(
                "statement", content, dedup=True)
        except BaseException as exc:
            errors.append(exc)

    first = threading.Thread(target=_go, args=("a",), name="fold-winner")
    first.start()
    assert in_fold.wait(10), "winner never reached the cache fold"
    second = threading.Thread(target=_go, args=("b",), name="fold-waiter")
    second.start()
    try:
        assert store.contended.wait(5), (
            "the second writer did not block while the winner was in the "
            f"cache fold — locks={store._locks!r} results={results!r} "
            f"errors={errors!r}")
        assert "b" not in results, (
            "the second writer finished while the winner's fold was pending")
        release_fold.set()
        first.join(30)
        second.join(30)
        assert not errors, errors
        assert len(store.rows) == 1, store.rows
        assert results["a"]["id"] == results["b"]["id"] == store.rows[0]["node_key"]
    finally:
        release_fold.set()
        sdk.close()


def test_explicit_id_mint_with_graph_content_hit_is_still_guarded(
        tmp_path, monkeypatch):
    """An explicit-id mint that discards a graph content hit still takes the lock.

    #17646 review finding 1: the explicit-id override used to run after the
    guard-entry decision, so a seeded graph content hit skipped the guard and
    two concurrent writers minted the same explicit id with no serialisation.
    """
    from tortoise.sdk import _content_hash

    store, _conns, org, graph = _install_fake_record(monkeypatch)
    sdk = _fake_record_armed_sdk(tmp_path, store, org, graph, fake="eid")
    content = "9879 explicit id with seeded graph content hit"
    sdk._get_proj().g.query(
        "CREATE (n:Point {id:'aaa-old', content:$c, pointKind:'statement', "
        "content_hash:$h, is_operator:false})",
        params={"c": content, "h": _content_hash(content)},
    )
    results: dict[str, dict] = {}
    errors: list[BaseException] = []
    barrier = threading.Barrier(2)

    def _go(slot: int) -> None:
        try:
            barrier.wait(timeout=10)
            results[str(slot)] = sdk._create_point(
                "statement", content, id="zzz-new")
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=_go, args=(i,)) for i in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    try:
        assert not errors, errors
        assert len(store.rows) == 1, (
            f"explicit-id writers bypassed the record guard: {store.rows!r}")
        rows = sdk._get_proj().g.query(
            "MATCH (n:Point {id:'zzz-new'}) RETURN n.id").result_set
        assert len(rows) == 1, rows
        assert results["0"]["id"] == results["1"]["id"] == "zzz-new"
    finally:
        sdk.close()


def test_record_hit_discarded_by_explicit_id_still_holds_lock_for_mint(
        tmp_path, monkeypatch):
    """A record hit the explicit-id override discards keeps the lock for the mint.

    #17646 review finding 1: the hit path used to release the advisory lock
    before yielding, so an explicit-id caller that cleared the hit minted with
    no cross-process lock held.
    """
    store, _conns, org, graph = _install_fake_record(monkeypatch)
    content = "9879 record hit discarded by explicit id"
    store.rows.append({
        "graph_id": graph, "point_kind": "statement", "content": content,
        "key": None, "node_key": "aaa-old", "is_operator": False,
    })
    sdk = _fake_record_armed_sdk(tmp_path, store, org, graph, fake="eid2")
    in_mint = threading.Event()
    release_mint = threading.Event()
    orig_project = sdk._write_record_projection

    def _wrapped_project(record, seq, *, journal_skipped=False):
        if (record.get("type") == "PointAdded"
                and threading.current_thread().name == "mint-winner"):
            in_mint.set()
            assert release_mint.wait(10), "test never released the mint"
        return orig_project(record, seq, journal_skipped=journal_skipped)

    sdk._write_record_projection = _wrapped_project
    results: dict[str, dict] = {}
    errors: list[BaseException] = []

    def _go(name: str) -> None:
        try:
            results[name] = sdk._create_point(
                "statement", content, id="zzz-new")
        except BaseException as exc:
            errors.append(exc)

    first = threading.Thread(target=_go, args=("a",), name="mint-winner")
    first.start()
    assert in_mint.wait(10), "winner never reached its record write"
    second = threading.Thread(target=_go, args=("b",), name="mint-waiter")
    second.start()
    try:
        assert store.contended.wait(5), (
            "the second writer did not block on the lock while the first "
            "minted after its record hit was discarded by the explicit id")
        release_mint.set()
        first.join(30)
        second.join(30)
        assert not errors, errors
        assert results["a"]["id"] == results["b"]["id"] == "zzz-new"
        zzz_rows = [r for r in store.rows if r["node_key"] == "zzz-new"]
        assert len(zzz_rows) == 1, zzz_rows
        zzz_graph = sdk._get_proj().g.query(
            "MATCH (n:Point {id:'zzz-new'}) RETURN n.id").result_set
        assert len(zzz_graph) == 1, zzz_graph
    finally:
        release_mint.set()
        sdk.close()


def test_hit_fold_record_commit_precedes_cache_fold(tmp_path, monkeypatch):
    """A dedup-hit fold commits its record before updating the cache (#17646 P2)."""
    from tortoise.sdk import _content_hash

    store, _conns, org, graph = _install_fake_record(monkeypatch)
    sdk = _fake_record_armed_sdk(tmp_path, store, org, graph, fake="hf")
    content = "9879 hit fold commit ordering"
    store.rows.append({
        "graph_id": graph, "point_kind": "statement", "content": content,
        "key": None, "node_key": "aaa-old", "is_operator": False,
    })
    sdk._get_proj().g.query(
        "CREATE (n:Point {id:'aaa-old', content:$c, pointKind:'statement', "
        "content_hash:$h, is_operator:false, status:'live'})",
        params={"c": content, "h": _content_hash(content)},
    )
    orig_update = sdk._update_point

    def _traced_update(*args, **kwargs):
        store.events.append("fold_start")
        try:
            return orig_update(*args, **kwargs)
        finally:
            store.events.append("fold_done")

    sdk._update_point = _traced_update
    try:
        point = sdk._create_point("statement", content,
                                  summary="revised summary")
        assert point.get("id") == "aaa-old"
        events = store.events
        assert "record_committed" in events, events
        assert events.index("fold_start") < events.index("record_committed") < (
            events.index("fold_done")), (
            "the hit fold's record did not commit before the cache fold: "
            f"{events!r}")
    finally:
        sdk.close()


def test_guard_hit_fold_record_commits_under_held_lock(tmp_path, monkeypatch):
    """A guard-hit fold record commits normally while the advisory lock is held.

    #17646 review P3: the graph-hit ordering test never enters the guard. A
    record hit on a cache miss with extractedFrom goes through guard-hit
    repair and emits a PointAdded fold record; it must use a normal committed
    connection (not the guard's borrowed tx) while the lock is still held.
    """
    store, _conns, org, graph = _install_fake_record(monkeypatch)
    sdk = _fake_record_armed_sdk(tmp_path, store, org, graph, fake="ghfold")
    content = "9879 guard hit fold record under lock"
    store.rows.append({
        "graph_id": graph, "point_kind": "statement", "content": content,
        "key": None, "node_key": "guard-hit-id", "is_operator": False,
    })
    writes: list[tuple[str, bool, bool]] = []
    orig_project = sdk._write_record_projection

    def _traced_project(record, seq, *, journal_skipped=False):
        active = record_writer._ANALYTIC_TX_CONN.get()
        writes.append((record.get("type"), active is not None,
                       bool(store._locks)))
        return orig_project(record, seq, journal_skipped=journal_skipped)

    sdk._write_record_projection = _traced_project
    try:
        point = sdk._create_point(
            "statement", content, dedup=True,
            extractedFrom="https://example.com/src-9879")
        assert point.get("id") == "guard-hit-id", point
        assert writes == [("PointAdded", False, True)], writes
        assert "record_committed" in store.events, store.events
        assert len(store.rows) == 1, store.rows
        assert _point_count(sdk, content) == 1
    finally:
        sdk.close()


def test_record_guard_hit_repairs_cache_miss(tmp_path, monkeypatch):
    """A surviving record hit on a cache miss heals the cache (#17646 P2)."""
    from tortoise import ep_visibility as ep

    store, _conns, org, graph = _install_fake_record(monkeypatch)
    monkeypatch.setattr(ep, "_WRITE_HOOK", lambda event: None)
    sdk = _fake_record_armed_sdk(tmp_path, store, org, graph, fake="rep")
    content = "9879 record hit repairs cache miss"
    store.rows.append({
        "graph_id": graph, "point_kind": "statement", "content": content,
        "key": None, "node_key": "rep-old", "is_operator": False,
    })
    try:
        point = sdk._create_point("statement", content, dedup=True)
        assert point.get("id") == "rep-old", point
        repaired = sdk._get_point("rep-old")
        assert repaired, "the record hit did not repair the cache node"
        assert _point_count(sdk, content) == 1
        assert len(store.rows) == 1
    finally:
        sdk.close()


@pytest.mark.parametrize("occupied", [
    {"content": "a different claim", "point_kind": "statement",
     "is_operator": False, "op_type": None},
    {"content": None, "point_kind": "decision",
     "is_operator": False, "op_type": None},
    {"content": None, "point_kind": "statement",
     "is_operator": True, "op_type": "IMPL"},
    {"content": None, "point_kind": "statement",
     "is_operator": None, "op_type": "IMPL"},
])
def test_explicit_id_occupied_by_different_row_refuses_mint(
        tmp_path, monkeypatch, occupied):
    """An occupied explicit id is one address: differing row refuses, no upsert.

    public.point's primary key is (org_id, graph_id, node_key) and its write
    upserts on conflict; treating a differing row as absent would overwrite it
    and leave two graph nodes at the same id (#17646 review P1).
    """
    store, _conns, org, graph = _install_fake_record(monkeypatch)
    sdk = _fake_record_armed_sdk(tmp_path, store, org, graph, fake="scope")
    content = "9879 explicit id occupied conflict"
    existing_content = (
        content if occupied["content"] is None else occupied["content"])
    store.rows.append({
        "graph_id": graph, "content": existing_content, "key": None,
        "node_key": "shared-id", "point_kind": occupied["point_kind"],
        "is_operator": occupied["is_operator"], "op_type": occupied["op_type"],
    })
    try:
        with pytest.raises(
                ValueError,
                match="already exists in record with different content or kind"):
            sdk._create_point(
                "statement", content, id="shared-id", dedup=True)
        assert len(store.rows) == 1, store.rows
        assert store.rows[0]["content"] == existing_content
        assert _point_count(sdk, content) == 0
        graph_rows = sdk._get_proj().g.query(
            "MATCH (n:Point {id:'shared-id'}) RETURN n.id").result_set
        assert graph_rows == [], graph_rows
    finally:
        sdk.close()


def test_explicit_id_hybrid_point_row_folds_not_conflicts(
        tmp_path, monkeypatch):
    """A hybrid Point (is_operator=false + op_type) still folds by address."""
    store, _conns, org, graph = _install_fake_record(monkeypatch)
    sdk = _fake_record_armed_sdk(tmp_path, store, org, graph, fake="hybrid")
    content = "9879 explicit id hybrid point row"
    store.rows.append({
        "graph_id": graph, "content": content, "key": None,
        "node_key": "hybrid-id", "point_kind": "statement",
        "is_operator": False, "op_type": "IMPL",
    })
    try:
        point = sdk._create_point(
            "statement", content, id="hybrid-id", dedup=True)
        assert point.get("id") == "hybrid-id", point
        assert len(store.rows) == 1, store.rows
        assert _point_count(sdk, content) == 1
    finally:
        sdk.close()


def test_explicit_id_props_kind_repeat_is_idempotent(
        tmp_path, monkeypatch):
    """A props pointKind is the record row's kind for id/conflict/lock keys."""
    store, _conns, org, graph = _install_fake_record(monkeypatch)
    sdk = _fake_record_armed_sdk(tmp_path, store, org, graph, fake="pkind")
    lock_calls: list[tuple] = []
    real_lock = svc.claim_write_locks_scoped

    def _spy_lock(graph_key: str = "", scopes=()):
        norm = tuple((k, tuple(ids)) for k, ids in scopes)
        lock_calls.append(norm)
        return real_lock(graph_key, scopes)

    monkeypatch.setattr(svc, "claim_write_locks_scoped", _spy_lock)
    key_kinds: list[str] = []
    orig_keys = sdk._record_dedup_lock_keys

    def _spy_keys(org_id, graph_id, point_kind, **kwargs):
        key_kinds.append(point_kind)
        return orig_keys(org_id, graph_id, point_kind, **kwargs)

    sdk._record_dedup_lock_keys = _spy_keys
    content = "9879 explicit id props pointKind repeat"
    try:
        first = sdk._create_point(
            "claim", content, pointKind="statement", id="props-id", dedup=True)
        second = sdk._create_point(
            "claim", content, pointKind="statement", id="props-id", dedup=True)
        assert first.get("id") == second.get("id") == "props-id"
        assert len(store.rows) == 1, store.rows
        assert store.rows[0]["point_kind"] == "statement"
        assert len(lock_calls) == 2, lock_calls
        lock_kinds = {k for call in lock_calls for k, _ids in call}
        assert lock_kinds == {"claim", "statement"}, lock_calls
        assert key_kinds and set(key_kinds) == {"claim", "statement"}, (
            key_kinds)
    finally:
        sdk.close()


def test_explicit_id_record_lookup_wins_over_older_content_row(
        tmp_path, monkeypatch):
    """The exact explicit-id row wins over an older content-matching row."""
    store, _conns, org, graph = _install_fake_record(monkeypatch)
    sdk = _fake_record_armed_sdk(tmp_path, store, org, graph, fake="pos")
    content = "9879 explicit id beats older content row"
    store.rows.extend([
        {"graph_id": graph, "point_kind": "statement", "content": content,
         "key": None, "node_key": "aaa-old", "is_operator": False},
        {"graph_id": graph, "point_kind": "statement", "content": content,
         "key": None, "node_key": "zzz-exact", "is_operator": False},
    ])
    try:
        point = sdk._create_point(
            "statement", content, id="zzz-exact", dedup=True)
        assert point.get("id") == "zzz-exact", point
        assert len(store.rows) == 2, store.rows
        assert sdk._get_point("zzz-exact").get("id") == "zzz-exact"
    finally:
        sdk.close()


def test_record_snapshot_read_failure_fails_closed(tmp_path, monkeypatch):
    """A read_node failure on a hit propagates rather than minting unguarded."""
    store, _conns, org, graph = _install_fake_record(monkeypatch)
    sdk = _fake_record_armed_sdk(tmp_path, store, org, graph, fake="snap")
    content = "9879 snapshot read failure fails closed"
    store.rows.append({
        "graph_id": graph, "point_kind": "statement", "content": content,
        "key": None, "node_key": "snap-old", "is_operator": False,
    })

    def _boom(*_a, **_k):
        raise RuntimeError("simulated snapshot read failure")

    monkeypatch.setattr(record_serve, "read_node", _boom)
    try:
        with pytest.raises(RuntimeError, match="simulated snapshot read failure"):
            sdk._create_point("statement", content, dedup=True)
        assert len(store.rows) == 1, store.rows
        assert _point_count(sdk, content) == 0
    finally:
        sdk.close()


def test_record_guard_open_failure_degrades_to_local_lock(
        tmp_path, monkeypatch):
    """An unreachable record degrades to the process-local lock, not a refusal."""
    store, _conns, org, graph = _install_fake_record(monkeypatch)
    sdk = _fake_record_armed_sdk(tmp_path, store, org, graph, fake="deg")
    sdk._write_record_projection = lambda record, seq, *, journal_skipped=False: (
        record_writer.RecordWrite(
            outcome=record_writer.RecordWriteOutcome.NOT_ARMED,
            events=0, statements=0, first_seq=seq or 1, last_seq=seq or 1))

    def _down(*_a, **_k):
        raise RuntimeError("simulated record outage")

    monkeypatch.setattr(record_serve, "open_record", _down)
    content = "9879 degraded record guard still writes the point"
    try:
        point = sdk._create_point("statement", content, dedup=True)
        assert point.get("id")
        assert _point_count(sdk, content) == 1
    finally:
        sdk.close()


def test_record_lock_unlock_failure_discards_connection(tmp_path, monkeypatch):
    """A failed advisory unlock discards the connection instead of parking it."""
    store, _conns, org, graph = _install_fake_record(monkeypatch)
    sdk = _fake_record_armed_sdk(tmp_path, store, org, graph, fake="uf")
    discarded: list[object] = []
    real_discard = record_writer.discard_connection

    def _spy_discard(conn):
        discarded.append(conn)
        return real_discard(conn)

    monkeypatch.setattr(record_writer, "discard_connection", _spy_discard)
    store.fail_next_unlock = True
    content = "9879 unlock failure discards the connection"
    try:
        point = sdk._create_point("statement", content, dedup=True)
        assert point.get("id")
        assert discarded, "failed unlock did not discard the connection"
        assert not store._locks, store._locks
    finally:
        sdk.close()


def test_embedded_explicit_id_is_in_the_local_lock_identities(
        sdk_factory, monkeypatch):
    """The process-local lock set includes a caller-supplied id."""
    seen: list[tuple[str, ...]] = []
    real = svc.claim_write_locks_scoped

    def _spy(graph_key: str = "", scopes=()):
        seen.append(tuple(
            ident for _kind, ids in scopes for ident in ids))
        return real(graph_key, scopes)

    monkeypatch.setattr(svc, "claim_write_locks_scoped", _spy)
    sdk = sdk_factory()
    try:
        explicit = "1a2bdaa0000-abcdef123456"
        sdk._create_point("statement", "9879 local explicit id lock",
                          dedup=True, id=explicit)
        assert any(explicit in ident for ids in seen for ident in ids), seen
    finally:
        sdk.close()


def test_address_lock_identity_is_kind_independent():
    """Same explicit id under different kinds shares one local stripe."""
    import threading

    addr = ""
    for n in range(10_000):
        cand = f"shared-addr-{n}"
        if (hash(f"g\x00statement\x00address:{cand}") % svc._LOCK_STRIPES
                != hash(f"g\x00decision\x00address:{cand}")
                % svc._LOCK_STRIPES):
            addr = cand
            break
    assert addr, "could not find an id whose kind-scoped stripes differ"
    acquired = threading.Event()
    release = threading.Event()

    def _hold() -> None:
        with svc.claim_write_locks("g", "statement", (f"address:{addr}",)):
            acquired.set()
            assert release.wait(5)

    holder = threading.Thread(target=_hold)
    holder.start()
    assert acquired.wait(5)
    entered = threading.Event()

    def _wait() -> None:
        with svc.claim_write_locks("g", "decision", (f"address:{addr}",)):
            entered.set()

    waiter = threading.Thread(target=_wait)
    waiter.start()
    try:
        assert not entered.wait(0.2), (
            "a different-kind writer on the same explicit id did not block")
    finally:
        release.set()
        holder.join(5)
        waiter.join(5)
    assert entered.is_set()


def test_claim_write_locks_acquires_stripes_in_sorted_order(monkeypatch):
    """Multi-identity locks acquire (and release) in deterministic stripe order."""
    class _Recorder:
        def __init__(self, index: int, inner, log):
            self.index = index
            self.inner = inner
            self.log = log

        def acquire(self):
            self.log.append(("acq", self.index))
            return self.inner.acquire()

        def release(self):
            self.log.append(("rel", self.index))
            return self.inner.release()

    base = "9879-order"
    ids: list[str] = []
    indices: list[int] = []
    for n in range(5000):
        cand = f"{base}-{n}"
        idx = hash(f"g\x00statement\x00{cand}") % svc._LOCK_STRIPES
        if idx not in indices:
            ids.append(cand)
            indices.append(idx)
        if len(ids) == 2:
            break
    assert len(ids) == 2, "could not find two distinct stripes"
    ordered = sorted(zip(indices, ids, strict=True))
    log: list[tuple[str, int]] = []
    locks = list(svc._LOCKS)
    for idx, _ident in ordered:
        locks[idx] = _Recorder(idx, locks[idx], log)
    monkeypatch.setattr(svc, "_LOCKS", locks)
    # Pass identities in reverse stripe order: the context manager must still
    # acquire smallest-to-largest and release largest-to-smallest.
    with svc.claim_write_locks("g", "statement",
                               (ordered[1][1], ordered[0][1])):
        pass
    assert log == [
        ("acq", ordered[0][0]), ("acq", ordered[1][0]),
        ("rel", ordered[1][0]), ("rel", ordered[0][0]),
    ], log


def test_claim_write_locks_scoped_acquires_all_scopes_in_sorted_order(
        monkeypatch):
    """Scoped lock acquisitions are sorted across ALL scopes, not per group."""
    class _Recorder:
        def __init__(self, index: int, inner, log):
            self.index = index
            self.inner = inner
            self.log = log

        def acquire(self):
            self.log.append(("acq", self.index))
            return self.inner.acquire()

        def release(self):
            self.log.append(("rel", self.index))
            return self.inner.release()

    content = key = addr = ""
    indices: list[int] = []
    for n in range(10_000):
        c = f"scope-content-{n}"
        k = f"scope-key-{n}"
        a = f"address:scope-eid-{n}"
        cand = [svc._claim_stripe("g", "claim", c),
                svc._claim_stripe("g", "statement", k),
                svc._claim_stripe("g", "statement", a)]
        if len(set(cand)) == 3:
            content, key, addr, indices = c, k, a, cand
            break
    assert content, "could not find three distinct stripes"
    scopes = [
        ("statement", (addr,)),
        ("claim", (content,)),
        ("statement", (key,)),
    ]
    expected = sorted(set(indices))
    log: list[tuple[str, int]] = []
    locks = list(svc._LOCKS)
    for idx in expected:
        locks[idx] = _Recorder(idx, locks[idx], log)
    monkeypatch.setattr(svc, "_LOCKS", locks)
    with svc.claim_write_locks_scoped("g", scopes):
        pass
    assert log == (
        [("acq", i) for i in expected]
        + [("rel", i) for i in reversed(expected)]), log


def test_create_point_wrapper_acquires_all_scopes_in_global_sorted_order(
        sdk_factory, monkeypatch):
    """The create wrapper's full address+kind lock order is globally sorted."""
    from tortoise.sdk import _content_hash

    class _Recorder:
        def __init__(self, index: int, inner, log):
            self.index = index
            self.inner = inner
            self.log = log

        def acquire(self):
            self.log.append(("acq", self.index))
            return self.inner.acquire()

        def release(self):
            self.log.append(("rel", self.index))
            return self.inner.release()

    sdk = sdk_factory()
    graph_key = str(getattr(sdk, "_graph_name", "") or "")
    content = "9879 wrapper global lock order"
    ch = str(_content_hash(content))
    eid = ""
    stripes: list[int] = []
    for n in range(10_000):
        cand = f"eid-order-{n}"
        s_claim = svc._claim_stripe(graph_key, "claim", ch)
        s_stmt = svc._claim_stripe(graph_key, "statement", ch)
        s_addr = svc._claim_stripe(
            graph_key, "statement", f"address:{cand}")
        grouped = [s_addr, s_claim, s_stmt]
        if len(set(grouped)) == 3 and grouped != sorted(grouped):
            eid, stripes = cand, sorted(set(grouped))
            break
    assert eid, "could not find an interleaved address/content stripe pair"
    log: list[tuple[str, int]] = []
    locks = list(svc._LOCKS)
    for idx in stripes:
        locks[idx] = _Recorder(idx, locks[idx], log)
    monkeypatch.setattr(svc, "_LOCKS", locks)
    try:
        sdk._create_point(
            "claim", content, pointKind="statement", id=eid, dedup=True)
        assert log == (
            [("acq", i) for i in stripes]
            + [("rel", i) for i in reversed(stripes)]), log
    finally:
        sdk.close()


def test_post_commit_fold_records_use_committed_connection(
        tmp_path, monkeypatch):
    """Fold records written after commit_early commit outside the borrowed tx.

    #17646 review P2: _flush_record_commit must exit the guard's borrowed tx
    # context before the cache fold. If it did not, a later fold record
    (EntityTagged from tags) would borrow the already-committed guard
    connection, never commit, and be rolled back at unlock.
    """
    store, _conns, org, graph = _install_fake_record(monkeypatch)
    sdk = _fake_record_armed_sdk(tmp_path, store, org, graph, fake="foldrec")
    sdk._overlay_record_skos_into_cache = lambda *a, **k: (None, set())
    writes: list[tuple[str, bool, bool]] = []
    orig_project = sdk._write_record_projection

    def _traced_project(record, seq, *, journal_skipped=False):
        active = record_writer._ANALYTIC_TX_CONN.get()
        writes.append((record.get("type"), active is not None,
                       bool(store._locks)))
        return orig_project(record, seq, journal_skipped=journal_skipped)

    sdk._write_record_projection = _traced_project
    content = "9879 fold record after early commit"
    try:
        point = sdk._create_point(
            "statement", content, dedup=True, tags=["9879-fold-tag"])
        assert point.get("id")
        point_added = [w for w in writes if w[0] == "PointAdded"]
        fold_records = [w for w in writes if w[0] == "EntityTagged"]
        assert point_added and point_added[0][1:] == (True, True), writes
        assert fold_records, f"tags emitted no fold record: {writes!r}"
        assert all(active is False and lock_held
                   for _typ, active, lock_held in fold_records), writes
        assert "record_committed" in store.events, store.events
        assert len(store.rows) == 1 and store.rows[0]["node_key"] == point["id"]
        assert _point_count(sdk, content) == 1
    finally:
        sdk.close()


def test_record_write_is_never_deferred_while_guard_tx_is_active(
        tmp_path, monkeypatch):
    """The projection worker must never defer a record write inside the guard.

    #17646 finding 1: a deferred write runs on another thread after the guard
    released its lock, reopening the cross-process duplicate window.
    """
    from tortoise import projection_worker

    store, _conns, org, graph = _install_fake_record(monkeypatch)
    monkeypatch.setattr(projection_worker, "armed", lambda: True)
    monkeypatch.setattr(
        record_writer, "record_dsn", lambda *_a, **_k: "postgresql://fake/db")

    submitted: list[object] = []

    def _submit(**kwargs):
        submitted.append(kwargs)
        return True

    monkeypatch.setattr(projection_worker, "submit", _submit)
    sdk = _fake_record_armed_sdk(tmp_path, store, org, graph, fake="pw")
    try:
        point = sdk._create_point(
            "statement", "9879 projection worker deferral", dedup=True)
        assert point.get("id")
        assert len(store.rows) == 1
        assert submitted == [], (
            "record write was deferred to the projection worker while the "
            "dedup guard transaction was active")
    finally:
        sdk.close()


def test_record_dedup_lock_keys_cover_content_key_and_id():
    keys_content = TortoiseSDK._record_dedup_lock_keys(
        "org", "graph", "statement", content_hash="ch")
    keys_content_dec = TortoiseSDK._record_dedup_lock_keys(
        "org", "graph", "decision", content_hash="ch")
    keys_key = TortoiseSDK._record_dedup_lock_keys(
        "org", "graph", "statement", content_hash="ch", key="  K  ")
    keys_id = TortoiseSDK._record_dedup_lock_keys(
        "org", "graph", "statement", content_hash="ch", explicit_id="pid-1")
    keys_id_dec = TortoiseSDK._record_dedup_lock_keys(
        "org", "graph", "decision", content_hash="ch", explicit_id="pid-1")
    assert len(keys_content) == 1
    assert len(keys_key) == 2 and keys_key == sorted(keys_key)
    assert len(keys_id) == 2 and keys_id == sorted(keys_id)
    # Content keys are kind-scoped; the address key is kind-independent.
    assert keys_content != keys_content_dec
    shared = set(keys_id) & set(keys_id_dec)
    assert len(shared) == 1, (keys_id, keys_id_dec)
    assert shared.isdisjoint(keys_content)
    # The same identity yields the same key (trimmed spelling included).
    assert TortoiseSDK._record_dedup_lock_keys(
        "org", "graph", "statement", content_hash="ch", key="K") == keys_key


@pytest.mark.skipif(
    not os.environ.get("TEST_RECORD_DB_URI"),
    reason="TEST_RECORD_DB_URI not set — live Postgres record concurrency leg",
)
def test_concurrent_record_writers_live_postgres(tmp_path, monkeypatch):
    """The same invariant against a real Postgres carrying the record schema."""
    pytest.importorskip("psycopg2")
    from tests.test_9078_record_written_by_production_path import (
        _app_role_dsn,
        _ensure_record_schema,
        _new_tenant,
        _record_db,
        _seed_tenant,
    )

    tenant = _new_tenant()
    org, graph = tenant
    with contextlib.closing(_record_db()) as admin:
        _ensure_record_schema(admin)
        _seed_tenant(admin, tenant)
    monkeypatch.setenv(
        "TORTOISE_RECORD_DSN",
        _app_role_dsn(os.environ["TEST_RECORD_DB_URI"]))
    monkeypatch.setattr(
        svc, "claim_write_locks", lambda *a, **k: contextlib.nullcontext())
    monkeypatch.setattr(
        svc, "claim_write_locks_scoped",
        lambda *a, **k: contextlib.nullcontext())

    sdk_a = TortoiseSDK(
        db_path=str(tmp_path / "live-a.db"),
        event_log_path=str(tmp_path / "live-a.jsonl"))
    sdk_b = TortoiseSDK(
        db_path=str(tmp_path / "live-b.db"),
        event_log_path=str(tmp_path / "live-b.jsonl"))
    sdk_a._record_tenant = tenant
    sdk_b._record_tenant = tenant
    content = "9879 live postgres concurrent identical claim"
    results: dict[str, dict] = {}
    errors: list[BaseException] = []
    barrier = threading.Barrier(2)

    def _go(name: str, sdk: TortoiseSDK) -> None:
        try:
            barrier.wait(timeout=10)
            results[name] = sdk._create_point(
                "statement", content, dedup=True)
        except BaseException as exc:
            errors.append(exc)

    threads = [
        threading.Thread(target=_go, args=("a", sdk_a)),
        threading.Thread(target=_go, args=("b", sdk_b)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)
    try:
        assert not errors, errors
        with contextlib.closing(_record_db()) as admin, admin.cursor() as cur:
            cur.execute(
                "SELECT node_key FROM public.point "
                "WHERE org_id=%s AND graph_id=%s AND content=%s "
                "AND (is_operator IS NULL OR is_operator = false)",
                (org, graph, content))
            rows = cur.fetchall()
        assert len(rows) == 1, f"live postgres holds {len(rows)} duplicate rows"
        assert results["a"]["id"] == results["b"]["id"] == rows[0][0]
        # An occupied explicit id with differing content is a conflict, never
        # a silent upsert overwriting the committed row (#17646 review P1).
        try:
            sdk_a._create_point(
                "statement", "9879 live explicit id conflicting content",
                id=results["a"]["id"], dedup=True)
        except ValueError as exc:
            assert "already exists in record with different content or kind" in str(exc)
        else:
            raise AssertionError(
                "occupied explicit id accepted a differing content row")
        with contextlib.closing(_record_db()) as admin, admin.cursor() as cur:
            cur.execute(
                "SELECT content FROM public.point "
                "WHERE org_id=%s AND graph_id=%s AND node_key=%s",
                (org, graph, results["a"]["id"]))
            assert cur.fetchone() == (content,)
    finally:
        sdk_a.close()
        sdk_b.close()
