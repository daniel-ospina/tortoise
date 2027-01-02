"""#16154 — an empty issue lookup does not wait for the claim-search encoder.

The reported failure was an issue lookup on a workspace holding imported
GitHub issues and no Point claims: the semantic stage entered the title encoder
before reading the repository history, so a held/slow encoder consumed the
caller's whole budget. The reviewed plan narrows the shortcut to a *proven*
absence (complete graph count, configured record scoped check, and no joinable
fallback build) and leaves every uncertain case on the ordinary path.

These are behavior-boundary tests: they drive the real GitHub indexer and
compare whole replies with the ordinary warm lookup. The controlled encoder
pause signals actual query-model entry and is always released in cleanup.
"""
from __future__ import annotations

import asyncio
import os
import threading

os.environ.setdefault("TORTOISE_SECRET_PEPPER", "test-static-pepper")

import httpx
import numpy as np
import pytest

from tests._github_mock import MockGitHubTransport, gh_issue
from tests._record_driver_doubles import Psycopg2ConnectionDouble
from tortoise.embeddings import EmbeddingModel
from tortoise.indexer.github_indexer import GitHubIndexer
from tortoise.sdk import TortoiseSDK

pytestmark = pytest.mark.record_postgres

TITLE = "Login crashes after refresh"
REPO = "acme/widget"


@pytest.fixture(autouse=True)
def _isolated_inherited_streams(tmp_path, monkeypatch):
    """Isolate both inherited streams for the ENTIRE module (#16154 R2).

    An inherited environment may point the read ledger and usage signal at
    sentinel files, force a tenant override and set one-byte caps. Every test
    here redirects both paths to fresh temporary files and clears the flag,
    tenant override and caps so the SDK's real carried Organization reaches
    the ledger and inherited state is never written.
    """
    stream_dir = tmp_path / "_streams_16154"
    stream_dir.mkdir()
    for key in (
        "TORTOISE_READ_LEDGER",
        "TORTOISE_USAGE_SIGNAL",
        "TORTOISE_READ_LEDGER_TENANT",
        "TORTOISE_READ_LEDGER_MAX_BYTES",
        "TORTOISE_USAGE_SIGNAL_MAX_BYTES",
        "TORTOISE_USAGE_SIGNAL_WINDOW_DAYS",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("TORTOISE_READ_LEDGER_PATH",
                       str(stream_dir / "ledger.jsonl"))
    monkeypatch.setenv("TORTOISE_USAGE_SIGNAL_PATH",
                       str(stream_dir / "usage.jsonl"))
    return stream_dir


def _sdk(tmp_path) -> TortoiseSDK:
    return TortoiseSDK(os.path.join(str(tmp_path), "t.db"),
                       namespace=f"test_16154_{os.urandom(4).hex()}")


def _import_issues(sdk: TortoiseSDK, repo: str, issues: list[dict]) -> dict:
    transport = MockGitHubTransport(issues_by_repo={repo: issues}, repos=[repo])
    indexer = GitHubIndexer(
        "fake-token", httpx_client=httpx.AsyncClient(transport=transport))
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(indexer.index_repo(sdk, repo))
    finally:
        loop.close()


def _seed_imported_issues(sdk: TortoiseSDK, repo: str, total: int = 126,
                          open_count: int = 84) -> None:
    """Seed the issue Objects/Events the indexer writes (126 / 84 open R1 set)."""
    from tortoise import github_map

    proj = sdk._get_proj()
    for number in range(1, total + 1):
        state = "open" if number <= open_count else "closed"
        issue = {
            "number": number,
            "title": TITLE if number == 1 else f"Imported issue {number}",
            "state": state,
            "created_at": "2026-07-10T10:00:00Z",
            "closed_at": (None if state == "open"
                          else "2026-07-12T09:00:00Z"),
            "html_url": f"https://github.com/{repo}/issues/{number}",
            "labels": [],
            "assignees": [],
            "user": {"login": "reporter"},
            "body": "",
        }
        proj.apply(github_map.issue_to_object(issue, repo))
        proj.apply(github_map.issue_to_event(issue, repo))


@pytest.fixture()
def imported(tmp_path, _isolated_inherited_streams):
    """Real imported issue Objects, zero Points (small fixture for speed)."""
    sdk = _sdk(tmp_path)
    issues = [
        gh_issue(n, state=("open" if n <= 3 else "closed"),
                 title=(TITLE if n == 1 else f"Imported issue {n}"),
                 repo=REPO,
                 closed_at=(None if n <= 3 else "2026-07-12T09:00:00Z"))
        for n in range(1, 5)
    ]
    _import_issues(sdk, REPO, issues)
    return sdk


class _EncoderGate:
    """Pause at the real query-encoder call boundary; always releasable."""

    def __init__(self, monkeypatch):
        self.entered = threading.Event()
        self.release = threading.Event()
        self.calls: list[str] = []
        self.armed = False
        self.wait_timeout = 15

        def _ready(cls, budget):
            return None

        def _get(cls, load_timeout=None):
            class _GateModel:
                model_id = "test-16154-gate"

                def encode(self, texts, batch_size=32, show_progress_bar=False):
                    return np.ones((len(texts), 384), dtype=np.float32)

            return _GateModel()

        def _encode(text):
            if self.armed:
                self.calls.append(text)
                self.entered.set()
                self.release.wait(timeout=self.wait_timeout)
            return None

        monkeypatch.setattr(EmbeddingModel, "await_read_ready_reason",
                            classmethod(_ready))
        monkeypatch.setattr(EmbeddingModel, "get", classmethod(_get))
        import tortoise.sdk as sdk_mod
        monkeypatch.setattr(sdk_mod._embed_seam, "encode_query", _encode)

    def arm(self, wait_timeout=15):
        self.entered.clear()
        self.release.clear()
        self.calls.clear()
        self.wait_timeout = wait_timeout
        self.armed = True

    def release_gate(self):
        self.armed = False
        self.release.set()


@pytest.fixture()
def encoder_gate(monkeypatch):
    gate = _EncoderGate(monkeypatch)
    try:
        yield gate
    finally:
        gate.release_gate()


def _start_bounded(fn):
    """Run ``fn`` in a daemon thread with this context; return (thread, box)."""
    import contextvars

    box: dict = {}

    def _run():
        try:
            box["result"] = fn()
        except BaseException as exc:  # surfaced to the caller below
            box["error"] = exc

    ctx = contextvars.copy_context()
    t = threading.Thread(target=lambda: ctx.run(_run), daemon=True)
    t.start()
    return t, box


# ── plan step 1: prove the cost before changing anything ───────────────────


def test_empty_imported_lookup_does_not_wait_for_withheld_encoder(
        imported, encoder_gate, monkeypatch):
    """The unchanged base enters the model and misses this short bound."""
    sdk = imported
    # Force the ordinary search for the control (an ineligible required-embedder
    # request) so the comparison is shortcut-vs-ordinary, not shortcut-vs-shortcut.
    with monkeypatch.context() as m:
        m.setattr(EmbeddingModel, "_embedder_required", classmethod(lambda cls: True))
        control = sdk._issue_insight(title=TITLE, repo=REPO)

    encoder_gate.arm()
    worker = None
    try:
        worker, box = _start_bounded(
            lambda: sdk._issue_insight(title=TITLE, repo=REPO))
        worker.join(timeout=5.0)
        assert not worker.is_alive(), (
            "an emptied-title lookup waited on the withheld query encoder instead "
            "of using the proven repository history")
        assert "error" not in box, box.get("error")
        assert not encoder_gate.calls, (
            f"the empty lookup entered the query model: {encoder_gate.calls!r}")
        assert box["result"] == control, (
            f"shortcut reply differs from the ordinary warm reply: "
            f"{box.get('result')!r} != {control!r}")
    finally:
        encoder_gate.release_gate()
        if worker is not None:
            worker.join(timeout=15)


def test_populated_point_lookup_still_enters_the_model(
        tmp_path, encoder_gate):
    """Positive control: a populated graph keeps the ordinary model search."""
    sdk = _sdk(tmp_path)
    _import_issues(sdk, REPO, [
        gh_issue(1, state="open", title="Other issue", repo=REPO),
    ])
    sdk._create_point(
        kind="decision",
        content="decision: login crashes come from stale refresh tokens")
    control = sdk._issue_insight(title=TITLE, repo=REPO)
    assert any(dp.get("kind") != "repo" for dp in control["data_points"]), control

    encoder_gate.arm()
    worker = None
    try:
        worker, box = _start_bounded(
            lambda: sdk._issue_insight(title=TITLE, repo=REPO))
        assert encoder_gate.entered.wait(timeout=5), (
            "a populated lookup must not skip the ordinary query model")
        assert worker.is_alive(), "the pause should have withheld the encoder"
        encoder_gate.release_gate()
        worker.join(timeout=15)
        assert not worker.is_alive(), "the released lookup never finished"
        assert "error" not in box, box.get("error")
        assert box["result"] == control
    finally:
        encoder_gate.release_gate()
        if worker is not None:
            worker.join(timeout=15)


# ── boundary fakes for the optional record probe ────────────────────────────

class _FakeCursor:
    def __init__(self, db):
        self._db = db

    def execute(self, sql, params=None):
        import tortoise.record_projection as rp

        db = self._db
        db.executed.append((sql, params))
        db.on_execute(sql, params)
        if sql == rp.TENANT_GUC_SQL:
            db.guc = params[0] if params else None
            db._next_row = (db.guc, False, None, None)
        elif sql == rp.TENANT_GUC_SCOPE_SQL:
            db.guc = params[0] if params else None
            db._next_row = (db.guc, False)
        elif sql == rp.TENANT_SCOPE_SQL:
            db._next_row = (db.guc, False)
        elif "EXISTS (SELECT 1 FROM public.point" in sql:
            idx = db.check_index
            db.check_index += 1
            db.check_params.append(params)
            db.on_check(idx, params)
            if idx < len(db.check_rows):
                row = db.check_rows[idx]
            else:
                row = db.check_rows[-1] if db.check_rows else None
            if callable(row):
                row = row(params)
            db._next_row = row
        else:
            db._next_row = None

    def fetchone(self):
        row = self._db._next_row
        self._db._next_row = None
        return row


class _FakeConn(Psycopg2ConnectionDouble):
    def __init__(self, db):
        self._db = db

    def cursor(self):
        return _FakeCursor(self._db)

    def rollback(self):
        db = self._db
        if db.stuck_rollback:
            db.rollback_started.set()
            db.rollback_release.wait(timeout=15)
        db.rolled_back.set()
        db.on_cleanup("rollback")

    def close(self):
        self._db.closed.set()
        self._db.on_cleanup("close")


class _FakeRecordDB:
    def __init__(self, rows=None, *, on_open=None, on_execute=None,
                 on_check=None, on_cleanup=None):
        self.check_rows = list(rows or [])
        self.open_kwargs: list = []
        self.check_index = 0
        self.check_params: list = []
        self.executed: list = []
        self._next_row = None
        self.guc = None
        self.rolled_back = threading.Event()
        self.rollback_started = threading.Event()
        self.rollback_release = threading.Event()
        self.stuck_rollback = False
        self.closed = threading.Event()
        self.cleaned = threading.Event()
        self.cleanup_order: list[str] = []
        self.opened = False
        self.on_open = on_open
        self.on_execute = on_execute or (lambda sql, params: None)
        self.on_check = on_check or (lambda idx, params: None)
        self.on_cleanup_cb = on_cleanup
        self._cleanup_count = 0

    def on_cleanup(self, which):
        self.cleanup_order.append(which)
        try:
            if self.on_cleanup_cb is not None:
                self.on_cleanup_cb(which)
        finally:
            if which == "close":
                self.cleaned.set()


def _assert_cleanup_ordered(db):
    """Release closes through the pooled read path; no rollback on release."""
    assert db.cleaned.wait(timeout=5), "probe cleanup never finished"
    assert not db.rolled_back.is_set(), (
        "an extra rollback on release is forbidden: the pool resets at the next "
        "borrow (#9558)")
    assert db.cleanup_order, "no cleanup was recorded"
    assert set(db.cleanup_order) == {"close"}, db.cleanup_order


def _assert_scope_ran(db, org_id):
    """The existing record door scoped the tenant and role before the read."""
    import tortoise.record_projection as rp

    sqls = [sql for sql, _params in db.executed]
    prologue_at = next((i for i, sql in enumerate(sqls)
                        if sql in rp.TENANT_GUC_PROLOGUE_SQLS), None)
    assert prologue_at is not None, sqls
    # #14524: the combined prologue carries the read-back + role posture; the
    # separate legacy TENANT_SCOPE_SQL is no longer issued on this path.
    assert rp.TENANT_SCOPE_SQL not in sqls, sqls
    check_at = next(i for i, sql in enumerate(sqls)
                    if "EXISTS (SELECT 1 FROM public.point" in sql)
    assert prologue_at < check_at
    assert db.guc == org_id


def _replace_ro_query(monkeypatch, proj, *, rows=None, exc=None):
    """Intercept only the Point-count read on the existing read-only helper."""
    real_ro = proj._ro_query
    from types import SimpleNamespace

    def _fake(sql, *args, **kwargs):
        if "n:Point" in sql and "count(" in sql:
            if exc is not None:
                raise exc
            return SimpleNamespace(result_set=rows)
        return real_ro(sql, *args, **kwargs)

    monkeypatch.setattr(proj, "_ro_query", _fake)
    return real_ro


def _row(snapshot="10:10:", present=False, primary=True,
         iso="read committed", tenant="org-1"):
    return (primary, iso, tenant, snapshot, present)


@pytest.fixture()
def fake_record(monkeypatch):
    """Wire a configured record (carried scope) to a boundary fake DB."""
    import tortoise.record_serve as rs

    dbs: list[_FakeRecordDB] = []
    created: list[_FakeRecordDB] = []

    def install(db):
        monkeypatch.setenv("TORTOISE_RECORD_DSN", "postgresql://u@h:1/db")
        dbs.append(db)

        def _capture_open(dsn, **kw):
            db.open_kwargs.append(kw)
            return _open(db)

        monkeypatch.setattr(rs, "open_record", _capture_open)
        return db

    def _open(db):
        db.opened = True
        if db.on_open is not None:
            db.on_open(db)
        return _FakeConn(db)

    def _make(rows=None, **kw):
        db = _FakeRecordDB(rows, **kw)
        created.append(db)
        install(db)
        return db

    yield _make
    for db in created:
        # Never leave a boundary fake blocked at test teardown.
        for attr in ("open_release", "cleanup_release", "rollback_release"):
            ev = getattr(db, attr, None)
            if ev is not None:
                ev.set()
    # reclaim any probe workers still cleaning up (bounded)
    import time as _time
    deadline = _time.monotonic() + 5
    while _time.monotonic() < deadline and any(
            db.opened and not db.cleaned.is_set() for db in created):
        _time.sleep(0.01)


def _scoped_sdk(imported):
    imported._record_tenant = ("org-1", "graph-1")
    return imported


def _assert_shortcut(sdk, encoder_gate, *, title=TITLE, repo=REPO, limit=2,
                     control="__compute__"):
    if control == "__compute__":
        control = _ordinary_empty_control(
            sdk, title=title, repo=repo, limit=limit)
    import time

    encoder_gate.arm()
    worker = None
    try:
        start = time.monotonic()
        worker, box = _start_bounded(
            lambda: sdk._issue_insight(title=title, repo=repo, limit=limit))
        worker.join(timeout=0.5)
        assert not worker.is_alive(), (
            "lookup waited on the withheld encoder instead of the proven absence")
        assert time.monotonic() - start < 0.5, (
            "proven shortcut exceeded the 500 ms caller guard")
        assert "error" not in box, box.get("error")
        assert not encoder_gate.calls, (
            f"proven-empty lookup entered the query model: {encoder_gate.calls!r}")
        if control is not None:
            assert box["result"] == control
        return box["result"]
    finally:
        encoder_gate.release_gate()
        if worker is not None:
            worker.join(timeout=15)


def _assert_ordinary_search(sdk, encoder_gate, *, title=TITLE, repo=REPO,
                            limit=2, control="__compute__"):
    if control == "__compute__":
        control = sdk._issue_insight(title=title, repo=repo, limit=limit)
    encoder_gate.arm()
    worker = None
    try:
        worker, box = _start_bounded(
            lambda: sdk._issue_insight(title=title, repo=repo, limit=limit))
        assert encoder_gate.entered.wait(timeout=5), (
            "uncertain/refused lookup skipped the ordinary query model")
        assert worker.is_alive(), "the pause should have withheld the encoder"
        encoder_gate.release_gate()
        worker.join(timeout=15)
        assert not worker.is_alive(), "the released lookup never finished"
        assert "error" not in box, box.get("error")
        if control is not None:
            assert box["result"] == control
        return box["result"]
    finally:
        encoder_gate.release_gate()
        if worker is not None:
            worker.join(timeout=15)


def _ordinary_empty_control(sdk, *, title=TITLE, repo=REPO, limit=2):
    """Compare a configured shortcut with an ordinary warm lookup, not another
    shortcut: forcing the required-embedder refusal branch makes the proof
    decline while the original search still answers on the empty graph."""
    from unittest.mock import patch

    with patch.object(
            EmbeddingModel, "_embedder_required",
            classmethod(lambda cls: True)):
        return sdk._issue_insight(title=title, repo=repo, limit=limit)


def _prove_two_slots(sdk, fake_record, encoder_gate):
    """Hold one permit and prove a fresh shortcut still runs on the other."""
    blocker = fake_record([_row(), _row()])
    blocker.open_release = threading.Event()
    opened = threading.Event()

    def _open_blocked(db_):
        opened.set()
        assert db_.open_release.wait(timeout=15)

    blocker.on_open = _open_blocked
    lookup_worker = None
    try:
        lookup_worker, _box = _start_bounded(
            lambda: sdk._issue_insight(title=TITLE, repo=REPO))
        assert opened.wait(timeout=5), "blocker probe never opened"
        # Let the blocker's caller finish its ordinary search so the encoder gate
        # armed below can only be entered by the second-slot candidate.
        lookup_worker.join(timeout=5)
        assert not lookup_worker.is_alive()
        good = fake_record([_row(), _row()])
        _assert_shortcut(sdk, encoder_gate, control=None)
        assert good.cleaned.wait(timeout=5)
        _assert_cleanup_ordered(good)
    finally:
        blocker.open_release.set()
        if lookup_worker is not None:
            lookup_worker.join(timeout=15)
    assert blocker.cleaned.wait(timeout=5), "blocker probe did not clean up"
    _assert_cleanup_ordered(blocker)


def test_scoped_primary_negative_skips_withheld_encoder(
        imported, fake_record, encoder_gate):
    import tortoise.issue_insight_absence as absmod

    sdk = _scoped_sdk(imported)
    control = _ordinary_empty_control(sdk)
    db = fake_record([_row(), _row()])
    _assert_shortcut(sdk, encoder_gate, control=control)
    _assert_cleanup_ordered(db)
    assert db.check_index >= 2
    assert all(params == ("org-1", "graph-1")
               for params in db.check_params)
    _assert_scope_ran(db, "org-1")
    assert db.open_kwargs, "record open never ran"
    assert all(kw.get("statement_timeout_ms")
               == absmod.PROBE_STATEMENT_TIMEOUT_MS
               for kw in db.open_kwargs), db.open_kwargs


@pytest.mark.parametrize("rows", [
    [_row(primary=False)],
    [_row(iso="repeatable read")],
    [_row(tenant="org-other")],
    [_row(snapshot="not-a-snapshot")],
    [_row(present=True)],
    [_row(snapshot="10:10:"), _row(snapshot="10:11:")],
    [_row(present=False), _row(present=True)],
    [(True, "read committed")],
    [None],
    [(*_row(), "extra")],
    [_row(snapshot="15:10:")],
    [_row(snapshot="10:15:10,,13")],
    [_row(snapshot="10:15:15")],
    [_row(snapshot="10:10:\n")],
    [_row(snapshot="10:20:14,10")],
    [_row(snapshot="10:20:10,10")],
    [_row(snapshot="010:10:")],
    [_row(snapshot="10:10: 10")],
    [_row(snapshot="10:18446744073709551616:")],
    [_row(snapshot="10:184467440737095516161:")],
    [_row(snapshot="4294967296:4294967301:")],
    [_row(snapshot="4294967295:4294967296:")],
    [_row(iso="read committed ")],
    [(True, "read committed", "org-1", 123, False)],
    [(True, "read committed", "org-1", None, False)],
    [(True, "read committed", "org-1", "10:10:", None)],
])
def test_uncertain_record_proof_keeps_ordinary_search(
        imported, fake_record, encoder_gate, rows):
    sdk = _scoped_sdk(imported)
    control = sdk._issue_insight(title=TITLE, repo=REPO)
    db = fake_record(rows)
    _assert_ordinary_search(sdk, encoder_gate, control=control)
    _assert_cleanup_ordered(db)


@pytest.mark.parametrize("snapshot", [
    "10:10:",
    "10:11:10",
    "10:20:10,14,15",
    "4294967299:4294967306:4294967301",
])
def test_valid_snapshot_shapes_prove_absence(
        imported, fake_record, encoder_gate, snapshot):
    sdk = _scoped_sdk(imported)
    control = _ordinary_empty_control(sdk)
    db = fake_record([_row(snapshot=snapshot), _row(snapshot=snapshot)])
    _assert_shortcut(sdk, encoder_gate, control=control)
    _assert_cleanup_ordered(db)


def test_absent_record_scope_keeps_ordinary_search(
        imported, fake_record, encoder_gate):
    imported._record_tenant = None
    # DSN configured, but no carried or ambient tenant resolves.
    fake_record([_row()])
    _assert_ordinary_search(imported, encoder_gate)


def test_carried_scope_wins_over_conflicting_ambient(
        imported, fake_record, encoder_gate):
    from tortoise.record_writer import use_record_tenant

    sdk = _scoped_sdk(imported)
    sdk._record_tenant = ("org-carried", "graph-carried")
    control = sdk._issue_insight(title=TITLE, repo=REPO)
    db = fake_record([_row(tenant="org-carried"), _row(tenant="org-carried")])
    with use_record_tenant("org-ambient", "graph-ambient"):
        _assert_shortcut(sdk, encoder_gate, control=control)
    _assert_cleanup_ordered(db)
    assert all(params == ("org-carried", "graph-carried")
               for params in db.check_params)
    _assert_scope_ran(db, "org-carried")


def test_probe_budget_bounds_wait_despite_blocked_connection(
        imported, fake_record, encoder_gate):
    import time

    db = fake_record([_row(), _row()])
    db.open_release = threading.Event()
    opened = threading.Event()

    def _open_blocked(db_):
        opened.set()
        assert db_.open_release.wait(timeout=15)

    db.on_open = _open_blocked
    sdk = _scoped_sdk(imported)
    encoder_gate.arm()
    worker = None
    try:
        start = time.monotonic()
        worker, box = _start_bounded(
            lambda: sdk._issue_insight(title=TITLE, repo=REPO))
        assert encoder_gate.entered.wait(timeout=0.5), (
            "a blocked record open consumed the caller budget before ordinary search")
        elapsed = time.monotonic() - start
        assert elapsed < 0.5, f"ordinary search entered late: {elapsed:.3f}s"
        encoder_gate.release_gate()
        worker.join(timeout=15)
        assert not worker.is_alive()
        assert "error" not in box, box.get("error")
    finally:
        encoder_gate.release_gate()
        db.open_release.set()
        if worker is not None:
            worker.join(timeout=15)
    assert db.cleaned.wait(timeout=5), "probe cleanup never finished after release"
    _assert_cleanup_ordered(db)


def test_probe_holds_permit_until_cleanup_and_recovers(
        imported, fake_record, encoder_gate):
    import time

    # A successful probe whose cleanup is withheld holds its admission slot.
    cleanup_release = threading.Event()
    db1 = fake_record([_row(), _row()])
    db1.cleanup_release = cleanup_release

    def _slow_cleanup(which):
        assert cleanup_release.wait(timeout=15)

    db1.on_cleanup_cb = _slow_cleanup
    sdk = _scoped_sdk(imported)
    control = _ordinary_empty_control(sdk)

    encoder_gate.arm()
    worker = None
    try:
        worker, box = _start_bounded(
            lambda: sdk._issue_insight(title=TITLE, repo=REPO))
        worker.join(timeout=5.0)
        assert not worker.is_alive(), "shortcut did not complete while cleanup ran"
        assert "error" not in box, box.get("error")
        assert box["result"] == control
        assert not encoder_gate.calls
        assert not db1.cleaned.is_set(), "cleanup was expected to still be running"
    finally:
        encoder_gate.release_gate()
        if worker is not None:
            worker.join(timeout=15)

    # Occupy the second slot with another blocked probe.
    db2 = fake_record([_row(), _row()])
    db2.open_release = threading.Event()
    opened2 = threading.Event()

    def _open_blocked2(db_):
        opened2.set()
        assert db_.open_release.wait(timeout=15)

    db2.on_open = _open_blocked2
    encoder_gate.release_gate()
    worker2 = worker3 = None
    try:
        worker2, _ = _start_bounded(
            lambda: sdk._issue_insight(title=TITLE, repo=REPO))
        assert opened2.wait(timeout=5)
        # Let worker2's caller finish with the encoder unarmed; its probe worker
        # remains blocked in open(), holding the second permit.
        worker2.join(timeout=5)
        assert not worker2.is_alive()
        # Third lookup has no permit: it must reach ordinary search immediately.
        encoder_gate.arm()
        start3 = time.monotonic()
        worker3, box3 = _start_bounded(
            lambda: sdk._issue_insight(title=TITLE, repo=REPO))
        assert encoder_gate.entered.wait(timeout=0.5), (
            "a lookup queued behind two live probes instead of using ordinary search")
        elapsed3 = time.monotonic() - start3
        assert elapsed3 < 0.5, (
            f"lookup with no free permit waited {elapsed3:.3f}s instead of declining "
            "immediately (no waiting queue)")
        encoder_gate.release_gate()
        worker3.join(timeout=15)
        assert not worker3.is_alive()
        assert "error" not in box3, box3.get("error")
    finally:
        encoder_gate.release_gate()
        db2.open_release.set()
        cleanup_release.set()
        for w in (worker2, worker3):
            if w is not None:
                w.join(timeout=15)
    assert db1.cleaned.wait(timeout=5)
    assert db2.cleaned.wait(timeout=5)
    _assert_cleanup_ordered(db1)
    _assert_cleanup_ordered(db2)
    # Both slots recovered: holding one still leaves the other usable.
    _prove_two_slots(sdk, fake_record, encoder_gate)


def test_probe_close_error_preserves_answer_and_releases_slot(
        imported, fake_record, encoder_gate):
    sdk = _scoped_sdk(imported)
    control = _ordinary_empty_control(sdk)

    def _close_boom(which):
        if which == "close":
            raise RuntimeError("close failed")

    db = fake_record([_row(), _row()], on_cleanup=_close_boom)
    _assert_shortcut(sdk, encoder_gate, control=control)
    _assert_cleanup_ordered(db)
    _prove_two_slots(sdk, fake_record, encoder_gate)


def test_probe_never_calls_rollback_on_release_even_if_it_would_block(
        imported, fake_record, encoder_gate):
    sdk = _scoped_sdk(imported)
    control = _ordinary_empty_control(sdk)
    db = fake_record([_row(), _row()])
    db.stuck_rollback = True
    try:
        result = _assert_shortcut(sdk, encoder_gate, control=control)
        assert result == control
        _assert_cleanup_ordered(db)
        assert not db.rollback_started.is_set(), (
            "probe called rollback on release; only the pooled close is allowed")
    finally:
        db.rollback_release.set()
    _prove_two_slots(sdk, fake_record, encoder_gate)


def test_probe_holds_both_slots_at_close_after_proven_and_inconclusive(
        imported, fake_record, encoder_gate):
    import time

    sdk = _scoped_sdk(imported)
    control = _ordinary_empty_control(sdk)

    # Two proven proofs whose close is held occupy both admission slots; both
    # callers already have their warm answer.
    release_proven = threading.Event()
    proven_dbs = []

    def _slow_proven(which):
        assert release_proven.wait(timeout=15)

    for _ in range(2):
        db = fake_record([_row(), _row()])
        db.on_cleanup_cb = _slow_proven
        proven_dbs.append(db)
        encoder_gate.arm()
        worker, box = _start_bounded(
            lambda: sdk._issue_insight(title=TITLE, repo=REPO))
        worker.join(timeout=5)
        assert not worker.is_alive()
        encoder_gate.release_gate()
        assert "error" not in box, box.get("error")
        assert box["result"] == control
        assert not encoder_gate.calls
    assert all(db.opened and not db.cleaned.is_set() for db in proven_dbs)

    # Third caller has no free permit: ordinary search without waiting.
    third_control = sdk._issue_insight(title=TITLE, repo=REPO)
    encoder_gate.arm()
    start3 = time.monotonic()
    worker3, box3 = _start_bounded(
        lambda: sdk._issue_insight(title=TITLE, repo=REPO))
    assert encoder_gate.entered.wait(timeout=0.5), (
        "third caller queued behind two held permits instead of ordinary search")
    assert time.monotonic() - start3 < 0.5
    encoder_gate.release_gate()
    worker3.join(timeout=15)
    assert not worker3.is_alive()
    assert "error" not in box3, box3.get("error")
    assert box3["result"] == third_control
    release_proven.set()
    for db in proven_dbs:
        _assert_cleanup_ordered(db)
    time.sleep(0.1)

    # Inconclusive proofs (second read sees a row) also keep their slots until
    # close finishes while their callers proceed to ordinary search.
    release_inconclusive = threading.Event()
    inconclusive_dbs = []

    def _slow_inconclusive(which):
        assert release_inconclusive.wait(timeout=15)

    for _ in range(2):
        db = fake_record([_row(), _row(present=True)])
        db.on_cleanup_cb = _slow_inconclusive
        inconclusive_dbs.append(db)
        worker, box = _start_bounded(
            lambda: sdk._issue_insight(title=TITLE, repo=REPO))
        worker.join(timeout=5)
        assert not worker.is_alive()
        assert "error" not in box, box.get("error")
        assert box["result"] == control
    assert all(db.opened and not db.cleaned.is_set()
               for db in inconclusive_dbs)

    valid_db = fake_record([_row(), _row()])
    encoder_gate.arm()
    start4 = time.monotonic()
    worker4, box4 = _start_bounded(
        lambda: sdk._issue_insight(title=TITLE, repo=REPO))
    assert encoder_gate.entered.wait(timeout=0.5), (
        "third caller skipped ordinary search; a permit was returned before close")
    assert time.monotonic() - start4 < 0.5
    encoder_gate.release_gate()
    worker4.join(timeout=15)
    assert not worker4.is_alive()
    assert "error" not in box4, box4.get("error")
    assert box4["result"] == control
    assert not valid_db.opened, (
        "third caller opened a probe while both permits were held at close")
    release_inconclusive.set()
    for db in inconclusive_dbs:
        _assert_cleanup_ordered(db)
    time.sleep(0.1)
    # Both slots are usable again after the held cleanups finish.
    final_db = fake_record([_row(), _row()])
    _assert_shortcut(sdk, encoder_gate, control=control)
    _assert_cleanup_ordered(final_db)


def test_graph_error_notifies_probe_and_recovers_slot(
        imported, fake_record, encoder_gate, monkeypatch):
    import tortoise.issue_insight_absence as absmod

    sdk = _scoped_sdk(imported)
    db = fake_record([_row(), _row()])
    proj = sdk._get_proj()
    real_ro = _replace_ro_query(monkeypatch, proj, exc=RuntimeError("graph count failed"))
    # A long budget makes a missing abort notification visible immediately:
    # the worker otherwise sleeps on count_done until this deadline.
    with monkeypatch.context() as m:
        m.setattr(absmod, "PROBE_BUDGET_S", 2.0)
        with pytest.raises(RuntimeError, match="graph count failed"):
            sdk._issue_insight(title=TITLE, repo=REPO)
        assert db.cleaned.wait(timeout=0.5), (
            "worker was not notified/cleaned promptly after graph error")
    monkeypatch.setattr(proj, "_ro_query", real_ro)
    _assert_cleanup_ordered(db)
    # Both permits are still available: holding one still leaves the other usable.
    _prove_two_slots(sdk, fake_record, encoder_gate)


def test_probe_start_failure_releases_permit(
        imported, fake_record, encoder_gate, monkeypatch):
    import threading as _threading
    import types

    import tortoise.issue_insight_absence as absmod

    sdk = _scoped_sdk(imported)
    control = _ordinary_empty_control(sdk)
    db = fake_record([_row(), _row()])
    real_threading = absmod.threading

    class _NoThread:
        def __init__(self, *args, **kwargs):
            pass

        def start(self):
            raise RuntimeError("thread start refused")

    monkeypatch.setattr(
        absmod, "threading",
        types.SimpleNamespace(Event=_threading.Event, Thread=_NoThread))
    try:
        _assert_ordinary_search(sdk, encoder_gate, control=control)
        _assert_ordinary_search(sdk, encoder_gate, control=control)
    finally:
        monkeypatch.setattr(absmod, "threading", real_threading)
    # Both failed startups released their permits: a real shortcut still works.
    _assert_shortcut(sdk, encoder_gate, control=control)
    assert db.cleaned.wait(timeout=5)
    _assert_cleanup_ordered(db)


def test_probe_exception_declines_within_guard_and_recovers(
        imported, fake_record, encoder_gate):
    import time

    sdk = _scoped_sdk(imported)
    control = _ordinary_empty_control(sdk)

    def _boom_exec(sql, params):
        if "EXISTS (SELECT 1 FROM public.point" in sql:
            raise RuntimeError("scoped existence failed")

    db = fake_record([_row(), _row()], on_execute=_boom_exec)
    encoder_gate.arm()
    worker = None
    try:
        start = time.monotonic()
        worker, box = _start_bounded(
            lambda: sdk._issue_insight(title=TITLE, repo=REPO))
        assert encoder_gate.entered.wait(timeout=0.5), (
            "probe failure did not fall back to ordinary search")
        assert time.monotonic() - start < 0.5
        encoder_gate.release_gate()
        worker.join(timeout=15)
        assert not worker.is_alive()
        assert "error" not in box, box.get("error")
        assert box["result"] == control
    finally:
        encoder_gate.release_gate()
        if worker is not None:
            worker.join(timeout=15)
    assert db.cleaned.wait(timeout=5)
    _assert_cleanup_ordered(db)
    _prove_two_slots(sdk, fake_record, encoder_gate)


def test_committed_point_is_found_after_previous_shortcut(
        imported, encoder_gate):
    sdk = _scoped_sdk(imported)
    control = sdk._issue_insight(title=TITLE, repo=REPO)
    _assert_shortcut(sdk, encoder_gate, control=control)
    sdk._create_point(
        kind="decision",
        content="decision: login crashes come from stale refresh tokens")
    result = sdk._issue_insight(title=TITLE, repo=REPO)
    assert any(dp.get("kind") == "decision" for dp in result["data_points"]), result


def test_negative_is_not_reused_across_record_scopes(
        imported, fake_record, encoder_gate):
    sdk = _scoped_sdk(imported)
    control = sdk._issue_insight(title=TITLE, repo=REPO)

    def _row_for(params):
        org_id, graph_id = params
        return _row(tenant=org_id, present=(graph_id == "graph-b"))

    db = fake_record([_row_for])
    sdk._record_tenant = ("org-a", "graph-a")
    _assert_shortcut(sdk, encoder_gate, control=control)
    sdk._record_tenant = ("org-b", "graph-b")
    _assert_ordinary_search(sdk, encoder_gate, control=control)
    _assert_cleanup_ordered(db)
    assert db.check_params == [
        ("org-a", "graph-a"), ("org-a", "graph-a"), ("org-b", "graph-b")]



def test_scoped_checks_bracket_graph_count_and_mid_request_commit_is_found(
        imported, fake_record, encoder_gate, monkeypatch):
    import tortoise.issue_insight_absence as absmod
    import tortoise.record_projection as rp

    # Give the deliberately slow write helper enough room to land between the
    # two scoped reads; this test is about bracketing, not the budget bound.
    monkeypatch.setattr(absmod, "PROBE_BUDGET_S", 5.0)
    sdk = _scoped_sdk(imported)
    proj = sdk._get_proj()
    committed = {"done": False}
    events: list[str] = []

    def _row_for(params):
        org_id, _graph_id = params
        return _row(tenant=org_id, present=committed["done"])

    def _on_check(idx, params):
        events.append("first" if idx == 0 else "second")

    db = fake_record([_row_for], on_check=_on_check)
    real_ro = proj._ro_query

    def _observing_ro(sql, *args, **kwargs):
        result = real_ro(sql, *args, **kwargs)
        if "n:Point" in sql and "count(" in sql:
            events.append("count")
        return result

    import tortoise.record_vector as rv

    real_scope = rv._resolve_scope
    scope_calls = {"n": 0}

    def _resolve_and_commit(carried=None):
        scope_calls["n"] += 1
        if "count" in events and not committed["done"]:
            sdk._create_point(
                kind="decision",
                content="decision: login crashes after refresh from stale tokens")
            committed["done"] = True
        return real_scope(carried=carried)

    monkeypatch.setattr(proj, "_ro_query", _observing_ro)
    monkeypatch.setattr(rv, "_resolve_scope", _resolve_and_commit)
    result = sdk._issue_insight(title=TITLE, repo=REPO)
    assert events == ["first", "count", "second"], events
    assert any(dp.get("kind") == "decision"
               for dp in result["data_points"]), result
    _assert_cleanup_ordered(db)
    assert all(params == ("org-1", "graph-1") for params in db.check_params)
    # The snapshot check saw the same first snapshot on both reads via fake rows;
    # the committed Point forced the second read positive and ordinary search.
    assert any(sql in rp.TENANT_GUC_PROLOGUE_SQLS
               for sql, _ in db.executed)


def test_real_operator_point_prevents_combined_zero_shortcut(
        imported, encoder_gate):
    sdk = _scoped_sdk(imported)
    sdk._create_point(kind="decision", content="operator point",
                      props={"is_operator": True})
    _assert_ordinary_search(sdk, encoder_gate)


def test_fallback_states_block_shortcut_nonblocking(
        imported, fake_record, encoder_gate):
    import time as _time

    import tortoise.fallback_snapshot as fs

    fs._store.clear()
    try:
        sdk = _scoped_sdk(imported)
        proj = sdk._get_proj()
        key = fs.snapshot_key(proj, sdk._namespace)
        # A populated snapshot may serve a decision: do not skip the search.
        fs._store.put(key, {
            "built_at": _time.monotonic(), "dirty": False,
            "model_id": "test-16154-gate",
            "doc_vecs": np.ones((1, 384), dtype=np.float32),
            "points": [{
                "id": "p1",
                "content": "decision: login crashes after refresh",
                "pointKind": "decision", "status": "active",
                "outdated": False, "search_keys": "",
                "has_answer": False, "quote": "",
                "_aliasText": "",
            }]})
        served = _assert_ordinary_search(sdk, encoder_gate)
        assert any(dp.get("kind") == "decision" for dp in served["data_points"]), served
        # An empty well-formed snapshot is safe.
        fs._store.put(key, {"built_at": _time.monotonic(), "dirty": False,
                            "points": []})
        _assert_shortcut(sdk, encoder_gate)
        # Clear the empty cache so the joinable flight is what serves the read.
        fs._store.invalidate(key)
        # A joinable build for the same generation (even completed) is unsafe.
        gen = fs._store.generation(key)
        flight = fs._Flight()
        flight.done.set()
        flight.result = {"points": [{
            "id": "p2",
            "content": "decision: login crashes after refresh",
            "pointKind": "decision", "status": "active",
            "outdated": False, "search_keys": "",
            "has_answer": False, "quote": "", "_aliasText": "",
        }]}
        flight.waiters = 1
        fs._FLIGHTS[fs._flight_slot(fs._store, key, gen)] = flight
        try:
            joined = _assert_ordinary_search(sdk, encoder_gate)
            assert any(dp.get("kind") == "decision"
                       for dp in joined["data_points"]), joined
        finally:
            fs._FLIGHTS.pop(fs._flight_slot(fs._store, key, gen), None)
        _assert_shortcut(sdk, encoder_gate)
        # Lock contention must decline without blocking.
        control = sdk._issue_insight(title=TITLE, repo=REPO)
        locked = threading.Event()
        release = threading.Event()

        def _hold():
            with fs._store._lock:
                locked.set()
                release.wait(timeout=10)

        holder = threading.Thread(target=_hold, daemon=True)
        holder.start()
        assert locked.wait(timeout=5)
        encoder_gate.arm()
        worker = None
        try:
            start = _time.monotonic()
            worker, box = _start_bounded(
                lambda: sdk._issue_insight(title=TITLE, repo=REPO))
            assert encoder_gate.entered.wait(timeout=0.5), (
                "lock contention skipped the ordinary search instead of declining")
            assert _time.monotonic() - start < 1.0
        finally:
            encoder_gate.release_gate()
            release.set()
            holder.join(timeout=10)
            if worker is not None:
                worker.join(timeout=15)
        assert not worker.is_alive()
        assert "error" not in box, box.get("error")
        assert box["result"] == control
        fs._store.invalidate(key)
        _assert_shortcut(sdk, encoder_gate)
    finally:
        fs._store.clear()


def test_fallback_get_samples_clock_under_lock(imported, monkeypatch):
    """A snapshot published while a reader waits for the lock must not look
    future-dated and be evicted: the clock is sampled after acquiring it."""
    import tortoise.fallback_snapshot as fs

    fs._store.clear()
    try:
        sdk = _scoped_sdk(imported)
        proj = sdk._get_proj()
        key = fs.snapshot_key(proj, sdk._namespace)
        clock = {"t": 100.0}
        monkeypatch.setattr(fs.time, "monotonic", lambda: clock["t"])

        class _PublishingLock:
            def __enter__(self):
                clock["t"] = 100.1
                fs._store._store[key] = {
                    "built_at": 100.1, "dirty": False, "points": []}
                return self

            def __exit__(self, *args):
                return False

        monkeypatch.setattr(fs._store, "_lock", _PublishingLock())
        snap = fs._store.get(key)
        assert snap is not None
        assert snap["points"] == []
        assert key in fs._store._store
    finally:
        fs._store.clear()


def test_fallback_malformed_or_changed_during_count_blocks_shortcut(
        imported, fake_record, encoder_gate, monkeypatch):
    import time as _time

    import tortoise.fallback_snapshot as fs

    fs._store.clear()
    try:
        sdk = _scoped_sdk(imported)
        proj = sdk._get_proj()
        key = fs.snapshot_key(proj, sdk._namespace)
        control = _ordinary_empty_control(sdk)
        for bad in (
            "not-a-dict",
            {"built_at": _time.monotonic(), "dirty": True, "points": []},
            {"built_at": _time.monotonic(), "dirty": False, "points": ""},
            {"built_at": _time.monotonic(), "dirty": False,
             "points": "not-a-list"},
            {"built_at": _time.monotonic(), "dirty": False, "points": {}},
            {"built_at": "not-a-number", "dirty": False, "points": []},
            {"dirty": False, "points": []},
            {"built_at": _time.monotonic() - fs.SNAPSHOT_TTL_SECONDS - 1,
             "dirty": False, "points": []},
            {"built_at": float("nan"), "dirty": False, "points": []},
            {"built_at": float("inf"), "dirty": False, "points": []},
            {"built_at": float("-inf"), "dirty": False, "points": []},
            {"built_at": _time.monotonic() + 86400,
             "dirty": False, "points": []},
        ):
            fs._store.clear()
            fs._store.put(key, bad)
            assert fs._absence_proof_token(proj, sdk._namespace) is None
            _assert_ordinary_search(sdk, encoder_gate, control=control)
        for bad_stamp in (
            float("nan"), float("inf"), float("-inf"),
            _time.monotonic() + 86400,
        ):
            fs._store.clear()
            fs._store.put(key, {
                "built_at": bad_stamp, "dirty": False,
                "points": [{
                    "id": "p1",
                    "content": "decision: login crashes after refresh",
                    "pointKind": "decision", "status": "active",
                    "outdated": False, "search_keys": "",
                    "has_answer": False, "quote": "", "_aliasText": "",
                }],
            })
            assert fs._store.get(key) is None
            assert key not in fs._store._store
        fs._store.clear()

        fake_record([_row(), _row()])
        real_ro = proj._ro_query
        mutated = {"done": False}

        def _mutate(sql, *args, **kwargs):
            result = real_ro(sql, *args, **kwargs)
            if ("n:Point" in sql and "count(" in sql
                    and not mutated["done"]):
                mutated["done"] = True
                fs._store.put(key, {
                    "built_at": _time.monotonic(), "dirty": False,
                    "model_id": "test-16154-gate",
                    "doc_vecs": np.ones((1, 384), dtype=np.float32),
                    "points": [{
                        "id": "p1",
                        "content": "decision: login crashes after refresh",
                        "pointKind": "decision", "status": "active",
                        "outdated": False, "search_keys": "",
                        "has_answer": False, "quote": "", "_aliasText": "",
                    }],
                })
            return result

        monkeypatch.setattr(proj, "_ro_query", _mutate)
        result = _assert_ordinary_search(sdk, encoder_gate, control=None)
        assert mutated["done"]
        assert any(dp.get("kind") == "decision"
                   for dp in result["data_points"]), result
    finally:
        fs._store.clear()


@pytest.mark.parametrize("field", ["namespace", "projection", "dsn", "scope"])
def test_mid_request_identity_change_disqualifies_proof(
        imported, fake_record, encoder_gate, monkeypatch, field):
    import tortoise.record_vector as rv

    sdk = _scoped_sdk(imported)
    control = _ordinary_empty_control(sdk)
    fake_record([_row(), _row()])
    proj = sdk._get_proj()
    real_ro = proj._ro_query
    real_scope = rv._resolve_scope
    mutated = {"done": False}
    scope_calls = {"n": 0}
    if field == "scope":
        def _flip_scope(carried=None):
            scope_calls["n"] += 1
            if scope_calls["n"] >= 2 and not mutated["done"]:
                mutated["done"] = True
                return type("S", (), {
                    "org_id": "org-other", "graph_id": "graph-other"})()
            return real_scope(carried=carried)
        monkeypatch.setattr(rv, "_resolve_scope", _flip_scope)

    def _mutate(sql, *args, **kwargs):
        result = real_ro(sql, *args, **kwargs)
        if ("n:Point" in sql and "count(" in sql
                and not mutated["done"]):
            if field == "namespace":
                mutated["done"] = True
                sdk._namespace = sdk._namespace + "-changed"
            elif field == "projection":
                mutated["done"] = True

                class _ProjProxy:
                    def __init__(self, inner):
                        self._inner = inner

                    def __getattr__(self, name):
                        return getattr(self._inner, name)

                proxy = _ProjProxy(proj)
                monkeypatch.setattr(sdk, "_get_proj", lambda: proxy)
            elif field == "dsn":
                mutated["done"] = True
                monkeypatch.setenv("TORTOISE_RECORD_DSN",
                                   "postgresql://u@h:2/db")
        return result

    monkeypatch.setattr(proj, "_ro_query", _mutate)
    _assert_ordinary_search(sdk, encoder_gate, control=control)
    assert mutated["done"]


def test_ledger_and_metering_contract_on_shortcut(
        imported, fake_record, encoder_gate, _isolated_inherited_streams,
        monkeypatch):
    import json

    import tortoise.retrieval_metering as rm

    ledger = _isolated_inherited_streams / "ledger.jsonl"
    usage = _isolated_inherited_streams / "usage.jsonl"
    for key in (
        "TORTOISE_READ_LEDGER_TENANT",
        "TORTOISE_READ_LEDGER_MAX_BYTES",
        "TORTOISE_USAGE_SIGNAL_MAX_BYTES",
        "TORTOISE_USAGE_SIGNAL_WINDOW_DAYS",
    ):
        assert key not in os.environ
    monkeypatch.setenv("TORTOISE_READ_LEDGER", "1")
    monkeypatch.setenv("TORTOISE_USAGE_SIGNAL", "1")
    sdk = _scoped_sdk(imported)
    control = sdk._issue_insight(title=TITLE, repo=REPO)
    db = fake_record([_row(tenant="org-1"), _row(tenant="org-1")])

    def _events():
        if not ledger.exists():
            return []
        return [json.loads(line) for line in
                ledger.read_text().splitlines() if line.strip()]

    # Shortcut: one caller query event, no Point read/credit, zero engine work.
    before = len(_events())
    rm.arm()
    try:
        _assert_shortcut(sdk, encoder_gate, control=control)
        tally = rm.take_and_reset()
    finally:
        rm.take_and_reset()
    new_events = _events()[before:]
    assert [e for e in new_events if e.get("event") == "read"] == []
    queries = [e for e in new_events if e.get("event") == "query"]
    assert len(queries) == 1, new_events
    assert queries[0]["kind"] == "vector"
    assert queries[0]["label"] == "Point"
    assert queries[0]["returned"] == 0
    assert queries[0]["tenant"] == "org-1"  # real carried Organization, no override
    assert tally is not None
    assert tally.queries == 0 and tally.wall_ms == 0.0
    assert tally.leg_runs == 0
    assert not usage.exists() or usage.read_text().strip() == "", (
        "the shortcut wrote a usage-serve credit for no Point")

    # Ordinary control (missing repository history -> regular search): same
    # query event shape, one engine query with legs.
    control2 = sdk._issue_insight(title=TITLE, repo="acme/nothing")
    before2 = len(_events())
    rm.arm()
    try:
        _assert_ordinary_search(sdk, encoder_gate, title=TITLE,
                                repo="acme/nothing", control=control2)
        tally2 = rm.take_and_reset()
    finally:
        rm.take_and_reset()
    new2 = _events()[before2:]
    q2 = [e for e in new2 if e.get("event") == "query"]
    assert len(q2) == 1, new2
    assert q2[0]["kind"] == "vector" and q2[0]["label"] == "Point"
    assert q2[0]["returned"] == 0
    assert q2[0]["tenant"] == "org-1"
    assert tally2 is not None and tally2.queries == 1
    assert tally2.leg_runs > 0

    # Ledger off stays off.
    off = _isolated_inherited_streams / "ledger-off.jsonl"
    monkeypatch.setenv("TORTOISE_READ_LEDGER_PATH", str(off))
    monkeypatch.delenv("TORTOISE_READ_LEDGER", raising=False)
    _assert_shortcut(sdk, encoder_gate, control=control)
    assert not off.exists()
    db.cleaned.wait(timeout=5)
    _assert_cleanup_ordered(db)


def test_limits_and_missing_history_preserve_behavior(
        imported, encoder_gate):
    sdk = _scoped_sdk(imported)
    with pytest.raises(ValueError):
        sdk._issue_insight(title=TITLE, repo=REPO, limit=0)
    # 2000 -> pool window 10000 stays eligible; 2001 -> 10005 declines and
    # keeps the existing tool-level refusal.
    _assert_shortcut(sdk, encoder_gate, title=TITLE, repo=REPO, limit=2000)
    with pytest.raises(ValueError, match="limit must be 1-10000"):
        sdk._issue_insight(title=TITLE, repo=REPO, limit=2001)

    result = _assert_ordinary_search(
        sdk, encoder_gate, title=TITLE, repo="acme/nothing")
    assert result["repo_not_indexed"] is True


def test_required_embedding_error_is_preserved(
        imported, monkeypatch):
    import time

    from tortoise.exceptions import EmbedderUnavailableError

    sdk = _scoped_sdk(imported)
    monkeypatch.setenv("TORTOISE_EMBEDDING_MODEL_REQUIRED", "1")
    monkeypatch.setattr(EmbeddingModel, "_instance", None)
    monkeypatch.setattr(EmbeddingModel, "_last_failed_at", time.monotonic())
    monkeypatch.setattr(EmbeddingModel, "_last_failure_kind", "load_failed")
    monkeypatch.setattr(EmbeddingModel, "_last_error", "torch OOM")
    with pytest.raises(EmbedderUnavailableError) as ei:
        sdk._issue_insight(title=TITLE, repo=REPO)
    assert ei.value.failure_kind == "load_failed"


@pytest.mark.parametrize("count_rows", [
    [[0]], [[False, 0]], [[0, False]], [[0, 1]], [], [[]],
    [[0, 0, 99]], [[0, 0], [1, 0]], [[0, 0], [0, 0]], [{0: 0, 1: 0}],
])
def test_malformed_counts_never_prove_absence(
        imported, encoder_gate, monkeypatch, count_rows):
    sdk = _scoped_sdk(imported)
    control = sdk._issue_insight(title=TITLE, repo=REPO)
    proj = sdk._get_proj()
    _replace_ro_query(monkeypatch, proj, rows=count_rows)
    if count_rows == [[]]:
        # Original conversion (`count_rows[0][0]`) raises and is preserved.
        with pytest.raises(IndexError):
            sdk._issue_insight(title=TITLE, repo=REPO)
    else:
        _assert_ordinary_search(sdk, encoder_gate, control=control)


def test_null_count_row_preserves_original_conversion_error(
        imported, monkeypatch):
    sdk = _scoped_sdk(imported)
    proj = sdk._get_proj()
    _replace_ro_query(monkeypatch, proj, rows=[[None, None]])
    with pytest.raises(TypeError):
        sdk._issue_insight(title=TITLE, repo=REPO)


def test_graph_and_repository_faults_propagate(
        imported, encoder_gate, monkeypatch):
    sdk = _scoped_sdk(imported)
    proj = sdk._get_proj()
    real_ro = _replace_ro_query(monkeypatch, proj, exc=RuntimeError("count boom"))
    with pytest.raises(RuntimeError, match="count boom"):
        sdk._issue_insight(title=TITLE, repo=REPO)
    monkeypatch.setattr(proj, "_ro_query", real_ro)

    def _repo_boom(proj_, repo_):
        raise RuntimeError("repo boom")

    monkeypatch.setattr(sdk, "_issue_insight_repo_issues", _repo_boom)
    with pytest.raises(RuntimeError, match="repo boom"):
        sdk._issue_insight(title=TITLE, repo=REPO)


def test_probe_cumulative_budget_across_open_scope_and_statement(
        imported, fake_record, encoder_gate):
    """Three 200ms phases must not reset the 300ms budget."""
    import time

    import tortoise.record_projection as rp

    db = fake_record([_row(), _row()])

    def _slow_open(_db):
        time.sleep(0.2)

    def _slow_execute(sql, _params):
        if sql in (*rp.TENANT_GUC_PROLOGUE_SQLS, rp.TENANT_SCOPE_SQL) \
                or "EXISTS (SELECT 1 FROM public.point" in sql:
            time.sleep(0.2)

    db.on_open = _slow_open
    db.on_execute = _slow_execute
    sdk = _scoped_sdk(imported)
    encoder_gate.arm()
    worker = None
    try:
        start = time.monotonic()
        worker, box = _start_bounded(
            lambda: sdk._issue_insight(title=TITLE, repo=REPO))
        assert encoder_gate.entered.wait(timeout=0.5), (
            "the ordinary search did not begin after the cumulative budget expired")
        elapsed = time.monotonic() - start
        assert elapsed < 0.5, (
            f"budget was reset across phases; ordinary search began at {elapsed:.3f}s")
    finally:
        encoder_gate.release_gate()
        if worker is not None:
            worker.join(timeout=15)
    assert worker is not None and not worker.is_alive()
    assert "error" not in box, box.get("error")
    assert db.cleaned.wait(timeout=5)
    _assert_cleanup_ordered(db)


def test_probe_delayed_statement_and_cleanup_do_not_extend_caller_budget(
        imported, fake_record, encoder_gate):
    """A slow statement or cleanup never holds the caller past the deadline."""
    import time

    db = fake_record([_row(), _row()])

    def _slow_statement(sql, _params):
        if "EXISTS (SELECT 1 FROM public.point" in sql:
            time.sleep(0.4)

    def _slow_cleanup(_which):
        time.sleep(0.4)

    db.on_execute = _slow_statement
    db.on_cleanup_cb = _slow_cleanup
    sdk = _scoped_sdk(imported)
    encoder_gate.arm()
    worker = None
    try:
        start = time.monotonic()
        worker, box = _start_bounded(
            lambda: sdk._issue_insight(title=TITLE, repo=REPO))
        assert encoder_gate.entered.wait(timeout=0.5), (
            "slow statement/cleanup held the caller past the probe budget")
        assert time.monotonic() - start < 0.5
        assert not db.cleaned.is_set(), "cleanup was expected to lag the caller"
    finally:
        encoder_gate.release_gate()
        if worker is not None:
            worker.join(timeout=15)
    assert worker is not None and not worker.is_alive()
    assert "error" not in box, box.get("error")
    assert db.cleaned.wait(timeout=5)
    _assert_cleanup_ordered(db)


def test_probe_deadline_is_cumulative_across_open_scope_and_statement(
        monkeypatch):
    """Fake clock: 3 x 120ms phases with a 300ms deadline must not prove absence.
    Resetting the worker deadline after open/scope would set first_ok on the
    first check and fail this test."""
    from types import SimpleNamespace

    import tortoise.issue_insight_absence as absmod
    import tortoise.record_projection as rp
    import tortoise.record_serve as rs

    clock = SimpleNamespace(t=1000.0)
    clock.monotonic = lambda: clock.t
    monkeypatch.setattr(absmod, "time", clock)
    cleanup: list[str] = []

    class _Conn:
        def rollback(self):
            cleanup.append("rollback")

        def close(self):
            cleanup.append("close")

    class _Permits:
        def __init__(self):
            self.released = 0

        def release(self):
            self.released += 1

    conn = _Conn()
    permits = _Permits()
    signals = absmod._Signals()
    signals.count_done.set()
    result = {"first_ok": False, "second_ok": False}

    def _open(dsn, **kw):
        assert kw.get("statement_timeout_ms") == absmod.PROBE_STATEMENT_TIMEOUT_MS
        clock.t += 0.12
        return conn

    def _scope(conn_, org_id):
        assert conn_ is conn
        clock.t += 0.12
        return SimpleNamespace()

    def _check(cur, org_id, graph_id):
        clock.t += 0.12
        return "10:10:"

    monkeypatch.setattr(rs, "open_record", _open)
    monkeypatch.setattr(rp, "scope_connection", _scope)
    monkeypatch.setattr(absmod, "_scoped_negative", _check)
    deadline = clock.t + absmod.PROBE_BUDGET_S
    absmod._run_probe(signals, result, "dsn", "org", "graph", deadline, permits)
    assert result == {"first_ok": False, "second_ok": False}, result
    assert permits.released == 1
    assert cleanup == ["close"], cleanup


def test_probe_wait_does_not_reset_budget_between_checks(monkeypatch):
    """Fake events/clock: first wait consumes 200ms; the second wait has only
    ~100ms remaining, not a fresh 300ms."""
    from types import SimpleNamespace

    import tortoise.issue_insight_absence as absmod

    clock = SimpleNamespace(t=2000.0)
    clock.monotonic = lambda: clock.t
    monkeypatch.setattr(absmod, "time", clock)

    class _Event:
        def __init__(self, advance, outcome):
            self.advance = advance
            self.outcome = outcome

        def wait(self, timeout=None):
            clock.t += min(self.advance, timeout if timeout is not None else self.advance)
            return self.outcome

    signals = absmod._Signals()
    signals.first_done = _Event(0.2, True)
    signals.second_done = _Event(0.5, False)
    result = {"first_ok": True, "second_ok": False}
    probe = absmod._Probe(clock.t + absmod.PROBE_BUDGET_S, signals, result)
    assert probe.wait_first() is True
    assert probe.wait_second() is False
    elapsed = clock.t - 2000.0
    assert elapsed <= 0.31, (
        f"second wait got a fresh budget; elapsed {elapsed:.3f}s instead of <= 0.31s")


def test_probe_rechecks_original_deadline_on_wakeup(monkeypatch):
    """A caller that wakes after the deadline must decline even if the worker
    published a successful result before it."""
    from types import SimpleNamespace

    import tortoise.issue_insight_absence as absmod

    clock = SimpleNamespace(t=3000.0)
    clock.monotonic = lambda: clock.t
    monkeypatch.setattr(absmod, "time", clock)

    class _LateEvent:
        def __init__(self, wake_at):
            self.wake_at = wake_at

        def wait(self, timeout=None):
            clock.t = self.wake_at
            return True

    # First wait wakes past the deadline: reject the published first proof.
    signals = absmod._Signals()
    signals.first_done = _LateEvent(3000.310)
    signals.second_done = _LateEvent(3000.310)
    result = {"first_ok": True, "second_ok": True}
    probe = absmod._Probe(3000.300, signals, result)
    assert probe.wait_first() is False
    assert signals.abort.is_set()

    # First wait on time, second wait wakes at 434.5 ms: reject at handoff.
    clock.t = 3000.0
    signals2 = absmod._Signals()
    signals2.first_done = _LateEvent(3000.010)
    signals2.second_done = _LateEvent(3000.4345)
    result2 = {"first_ok": True, "second_ok": True}
    probe2 = absmod._Probe(3000.300, signals2, result2)
    assert probe2.wait_first() is True
    assert probe2.wait_second() is False
    assert signals2.abort.is_set()


def test_probe_joins_active_fallback_build_then_declines_when_invalidated(
        imported, fake_record, encoder_gate, monkeypatch):
    """R2 window: build reads a decision, graph copy is removed pre-invalidation,
    the lookup joins and serves that decision, and invalidation drops it."""
    import threading as _threading
    import time as _time

    import tortoise.fallback_snapshot as fs
    import tortoise.retrieval_metering as rm
    import tortoise.search_engine as se

    sdk = _scoped_sdk(imported)
    point = sdk._create_point(
        kind="decision",
        content="decision: login crashes come from stale refresh tokens")
    point_id = point.get("id") if isinstance(point, dict) else getattr(point, "id", None)
    assert point_id, point
    proj = sdk._get_proj()
    monkeypatch.setenv("TORTOISE_BM25_LEXICAL", "0")
    monkeypatch.setattr(se, "degradation_chain", lambda *a, **k: {})
    fs._store.clear()
    key = fs.snapshot_key(proj, sdk._namespace)
    generation_before = fs._store.generation(key)
    built = _threading.Event()
    release = _threading.Event()

    def _builder(proj_):
        snap = fs.build_snapshot(proj_)
        assert snap is not None
        assert any(p.get("id") == point_id for p in snap["points"]), snap
        built.set()
        assert release.wait(timeout=15)
        return snap

    leader = _threading.Thread(
        target=lambda: fs.get_or_build(proj, key, builder=_builder), daemon=True)
    leader.start()
    worker = None
    db = fake_record([_row(), _row()])
    try:
        assert built.wait(timeout=5), "fallback build did not start"
        # Remove only the disposable graph copy, bypassing SDK invalidation so
        # the generation stays unchanged while the build still holds the decision.
        deleted = proj._delete_entity_by_id(point_id, "Point")
        assert deleted == 1, deleted
        remaining = proj._ro_query(
            "MATCH (n:Point) RETURN count(n)").result_set[0][0]
        assert remaining == 0
        assert fs._store.generation(key) == generation_before
        assert fs._store.get(key) is None
        rm.arm()
        worker, box = _start_bounded(
            lambda: sdk._issue_insight(title=TITLE, repo=REPO))
        _time.sleep(0.15)
        assert worker.is_alive(), (
            "lookup returned while a joinable fallback build held the decision")
        release.set()
        worker.join(timeout=10)
        leader.join(timeout=10)
        assert not worker.is_alive(), "lookup never finished after build release"
        assert "error" not in box, box.get("error")
        tally = rm.take_and_reset()
        assert tally is not None and tally.queries == 1, tally
        assert tally.leg_runs == 0, tally
        result = box["result"]
        assert any(dp.get("kind") == "decision"
                   for dp in result["data_points"]), result
        # Warm configured/ordinary control stands on the same populated cache.
        control = sdk._issue_insight(title=TITLE, repo=REPO)
        assert result == control
        # Invalidate the cache: the stale decision must disappear.
        fs._store.invalidate(key)
        rm.arm()
        try:
            after = _assert_shortcut(sdk, encoder_gate, control=None)
            tally2 = rm.take_and_reset()
        finally:
            rm.take_and_reset()
        assert tally2 is not None and tally2.queries == 0, tally2
        assert not any(dp.get("kind") == "decision"
                       for dp in after["data_points"]), after
        assert db.cleaned.wait(timeout=5)
        _assert_cleanup_ordered(db)
    finally:
        release.set()
        leader.join(timeout=10)
        encoder_gate.release_gate()
        if worker is not None:
            worker.join(timeout=15)
        rm.take_and_reset()
        fs._store.clear()



def test_authenticated_http_mcp_and_rest_issue_lookup_shortcut(
        tmp_path, encoder_gate, fake_record, monkeypatch):
    """Real HTTP + real API-key auth: MCP search in issue mode and REST
    both proxy the SDK shortcut with 126 imported issues (84 open), with both
    unconfigured and scoped-record states."""
    import json
    from contextlib import asynccontextmanager

    from fastapi.testclient import TestClient
    from starlette.applications import Starlette
    from starlette.routing import Mount
    from starlette.testclient import TestClient as StarletteClient

    import tortoise.hosted_api as ha
    from tortoise.mcp_server import create_http_app

    db_path = str(tmp_path / "http-auth.db")
    monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
    monkeypatch.setenv("TORTOISE_DB_PATH", db_path)
    monkeypatch.setenv("TORTOISE_SECRET_PEPPER", "test-static-pepper")
    reg = TortoiseSDK(db_path=db_path, namespace="registry")
    team = reg._org_create("team-16154-http")
    org_id = team["id"]
    key = reg._apikey_create(
        org_id, "fixture", scopes=["graphs:read"])["api_key"]
    denied_key = reg._apikey_create(
        org_id, "fixture-denied", scopes=["keys:manage"])["api_key"]
    data_sdk = TortoiseSDK(db_path=db_path, namespace=org_id)
    _seed_imported_issues(data_sdk, REPO, total=126, open_count=84)
    control = _ordinary_empty_control(data_sdk)
    assert control["repo_stats"] == {
        "repo": REPO, "prior_issues": 126, "open": 84}, control
    auth = {"Authorization": f"Bearer {key}"}

    def _parse_mcp(r):
        text = r.text
        if r.status_code != 200:
            return None
        if text.startswith("event:") or "\ndata: " in text:
            for line in text.splitlines():
                if line.startswith("data: "):
                    return json.loads(line[len("data: "):])
            return None
        return r.json()

    def _mcp_result(body):
        result = body["result"]
        return result.get("structuredContent") or json.loads(
            result["content"][0]["text"])

    rest = TestClient(ha.app)
    with rest:
        assert rest.get("/v1/issue-insight",
                        params={"title": TITLE, "repo": REPO}).status_code == 401
        assert rest.get(
            "/v1/issue-insight", params={"title": TITLE, "repo": REPO},
            headers={"Authorization": f"Bearer {denied_key}"}).status_code == 403

        # Unconfigured record: REST via real auth/HTTP and encoder withheld.
        encoder_gate.arm(wait_timeout=1.0)
        r = rest.get("/v1/issue-insight",
                     params={"title": TITLE, "repo": REPO}, headers=auth)
        assert r.status_code == 200, r.text
        assert not encoder_gate.calls, encoder_gate.calls
        assert r.json() == control

        mcp_app = create_http_app(allowed_origins=[], _registry_sdk=reg)

        @asynccontextmanager
        async def _lifespan(parent_app):
            async with mcp_app.lifespan(mcp_app):
                yield

        parent = Starlette(lifespan=_lifespan,
                           routes=[Mount("/mcp", app=mcp_app)])
        with StarletteClient(parent) as mcp:
            headers = {
                "Accept": "application/json, text/event-stream",
                "Content-Type": "application/json",
            }
            issue_args = {
                "query": TITLE, "mode": "issue_insight",
                "title": TITLE, "repo": REPO}
            unauth = mcp.post("/mcp", headers=headers, json={
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": "tortoise_search",
                           "arguments": issue_args}})
            assert unauth.status_code == 401
            denied_resp = mcp.post(
                "/mcp",
                headers={**headers,
                         "Authorization": f"Bearer {denied_key}"},
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                      "params": {"name": "tortoise_search",
                                 "arguments": issue_args}})
            assert denied_resp.status_code == 200, denied_resp.text
            denied_body = _parse_mcp(denied_resp)
            denied_result = denied_body.get("result", {})
            assert denied_result.get("isError") is True, denied_body
            denied_text = " ".join(
                item.get("text", "") for item in
                denied_result.get("content", []))
            assert "lacks a graph data scope" in denied_text, denied_body
            mcp_headers = {**headers, **auth}
            encoder_gate.arm(wait_timeout=1.0)
            r = mcp.post("/mcp", headers=mcp_headers, json={
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": "tortoise_search",
                           "arguments": issue_args}})
            assert r.status_code == 200, r.text
            assert not encoder_gate.calls, encoder_gate.calls
            assert _mcp_result(_parse_mcp(r)) == control

            # Configured idle scoped primary with no Point: both HTTP surfaces
            # keep the scoped probe and skip the withheld encoder.
            db = fake_record([
                _row(tenant="org-http"), _row(tenant="org-http")])
            monkeypatch.setenv("TORTOISE_RECORD_ORG_ID", "org-http")
            monkeypatch.setenv("TORTOISE_RECORD_GRAPH_ID", "graph-http")
            monkeypatch.setenv("TORTOISE_RECORD_SINGLE_TENANT", "1")
            encoder_gate.arm(wait_timeout=1.0)
            r = rest.get("/v1/issue-insight",
                         params={"title": TITLE, "repo": REPO}, headers=auth)
            assert r.status_code == 200, r.text
            assert not encoder_gate.calls, encoder_gate.calls
            assert r.json() == control
            encoder_gate.arm(wait_timeout=1.0)
            r = mcp.post("/mcp", headers=mcp_headers, json={
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": "tortoise_search", "arguments": {
                    "query": TITLE, "mode": "issue_insight",
                    "title": TITLE, "repo": REPO}}})
            assert r.status_code == 200, r.text
            assert not encoder_gate.calls, encoder_gate.calls
            assert _mcp_result(_parse_mcp(r)) == control
            assert db.cleaned.wait(timeout=5)
            _assert_cleanup_ordered(db)

            # Real populated response: both HTTP surfaces serve a decision.
            data_sdk._create_point(
                kind="decision",
                content="decision: login crashes after refresh from stale tokens")
            encoder_gate.release_gate()
            r = rest.get("/v1/issue-insight",
                         params={"title": TITLE, "repo": REPO}, headers=auth)
            assert r.status_code == 200, r.text
            assert any(dp.get("kind") == "decision"
                       for dp in r.json()["data_points"]), r.text
            r = mcp.post("/mcp", headers=mcp_headers, json={
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": "tortoise_search", "arguments": {
                    "query": TITLE, "mode": "issue_insight",
                    "title": TITLE, "repo": REPO}}})
            assert r.status_code == 200, r.text
            assert any(dp.get("kind") == "decision"
                       for dp in _mcp_result(_parse_mcp(r))["data_points"])
    encoder_gate.release_gate()


@pytest.mark.skipif(
    not os.environ.get("TEST_RECORD_DB_URI"),
    reason="TEST_RECORD_DB_URI not set — no PostgreSQL for the record proof")
def test_real_postgres_scoped_absence_and_record_only_row(
        tmp_path, encoder_gate, monkeypatch):
    """Real PG16 RLS: clean scope shortcuts; a record-only row forces search;
    two Organizations and sibling graphs stay isolated; text leg on and off."""
    import uuid

    import psycopg2

    import tortoise.record_projection as rp
    from tests.test_9078_record_written_by_production_path import (
        _app_role_dsn,
        _ensure_record_schema,
        _seed_tenant,
    )

    dsn = os.environ["TEST_RECORD_DB_URI"]
    admin = psycopg2.connect(dsn)
    admin.autocommit = True
    tag = uuid.uuid4().hex[:10]
    org = f"org-16154-{tag}"
    graph = f"graph-16154-{tag}"
    sibling = f"graph-16154-sib-{tag}"
    org2 = f"org-16154-b-{tag}"
    graph2 = f"graph-16154-b-{tag}"
    app_dsn = _app_role_dsn(dsn)
    sdk = _sdk(tmp_path)
    _import_issues(sdk, REPO, [
        gh_issue(1, state="open", title=TITLE, repo=REPO),
    ])
    sdk._record_tenant = (org, graph)
    monkeypatch.setenv("TORTOISE_RECORD_DSN", app_dsn)
    monkeypatch.setenv("TORTOISE_RECORD_TEXT_LEG", "1")
    read = None

    def _ordinary(reason):
        encoder_gate.arm()
        worker = None
        try:
            worker, box = _start_bounded(
                lambda: sdk._issue_insight(title=TITLE, repo=REPO))
            assert encoder_gate.entered.wait(timeout=5), reason
            encoder_gate.release_gate()
            worker.join(timeout=15)
            assert not worker.is_alive()
            assert "error" not in box, box.get("error")
            return box["result"]
        finally:
            encoder_gate.release_gate()
            if worker is not None:
                worker.join(timeout=15)

    try:
        _ensure_record_schema(admin)
        _seed_tenant(admin, (org, graph))
        _seed_tenant(admin, (org, sibling))
        _seed_tenant(admin, (org2, graph2))
        # Another Organization holds a row: RLS must hide it from org1.
        with admin.cursor() as cur:
            cur.execute(
                "INSERT INTO public.node_identity "
                "(org_id, graph_id, node_label, node_key) "
                "VALUES (%s, %s, 'Point', 'p-org2') "
                "ON CONFLICT DO NOTHING", (org2, graph2))
            cur.execute(
                "INSERT INTO public.point (org_id, graph_id, node_key, id, "
                "content, point_kind, is_episodic, cache_tier) "
                "VALUES (%s, %s, 'p-org2', 'p-org2', %s, "
                "'decision', false, 'record_only')",
                (org2, graph2,
                 "decision: login crashes after refresh in org2"))
        # Clean scope: proven absent through the real app-role door even while
        # another tenant has a record-only row.
        _assert_shortcut(sdk, encoder_gate)
        # An org1 record-only decision (no graph projection, no embedding) is
        # uncertainty: text leg off and on both take ordinary search; only on
        # can serve the stored text.
        with admin.cursor() as cur:
            cur.execute(
                "INSERT INTO public.node_identity "
                "(org_id, graph_id, node_label, node_key) "
                "VALUES (%s, %s, 'Point', 'p-record-only') "
                "ON CONFLICT DO NOTHING", (org, graph))
            cur.execute(
                "INSERT INTO public.point (org_id, graph_id, node_key, id, "
                "content, point_kind, is_episodic, cache_tier) "
                "VALUES (%s, %s, 'p-record-only', 'p-record-only', %s, "
                "'decision', false, 'record_only')",
                (org, graph,
                 "decision: login crashes after refresh from stale tokens"))
        monkeypatch.setenv("TORTOISE_RECORD_TEXT_LEG", "0")
        off = _ordinary("a present record-only row skipped the query model (text off)")
        assert not any(dp.get("kind") == "decision"
                       for dp in off["data_points"]), off
        monkeypatch.setenv("TORTOISE_RECORD_TEXT_LEG", "1")
        on = _ordinary("a present record-only row skipped the query model (text on)")
        assert any(dp.get("kind") == "decision"
                   for dp in on["data_points"]), on
        # Sibling graph within the same Organization stays clean and shortcuts.
        sdk._record_tenant = (org, sibling)
        _assert_shortcut(sdk, encoder_gate)
        # The second Organization sees its OWN present row and takes ordinary
        # search (its carried scope must not be dropped or replaced by ambient).
        sdk._record_tenant = (org2, graph2)
        org2_result = _ordinary(
            "the second Organization's present row was ignored")
        assert any(dp.get("kind") == "decision"
                   for dp in org2_result["data_points"]), org2_result
        # Direct RLS check as the app role: each Organization sees 1, not 2.
        read = psycopg2.connect(app_dsn)
        scoped = rp.scope_connection(read, org)
        scoped.execute("SELECT count(*) FROM public.point")
        assert scoped.fetchone()[0] == 1
        scoped.execute(
            "SELECT count(*) FROM public.point WHERE graph_id = %s", (sibling,))
        assert scoped.fetchone()[0] == 0
        read.rollback()
        scoped = rp.scope_connection(read, org2)
        scoped.execute("SELECT count(*) FROM public.point")
        assert scoped.fetchone()[0] == 1
        read.rollback()
    finally:
        if read is not None:
            read.close()
        with admin.cursor() as cur:
            for o, g in ((org, graph), (org2, graph2)):
                for table in ("node_identity", "point"):
                    cur.execute(
                        f"DELETE FROM public.{table} "
                        "WHERE org_id=%s AND graph_id=%s", (o, g))
            for g in (graph, sibling, graph2):
                cur.execute("DELETE FROM public.graphs WHERE id=%s", (g,))
            for o in (org, org2):
                cur.execute("DELETE FROM public.organizations WHERE id=%s", (o,))
        admin.close()


def test_state_question_keeps_ordinary_path(imported, encoder_gate):
    """A state question with imported history and no Point keeps ordinary search."""
    sdk = _scoped_sdk(imported)
    title = "what are we currently committed to"
    result = _assert_ordinary_search(
        sdk, encoder_gate, title=title, repo=REPO)
    assert result["repo_stats"]["prior_issues"] == 4, result


@pytest.mark.skipif(
    not os.environ.get("TEST_RECORD_DB_URI"),
    reason="TEST_RECORD_DB_URI not set — no PostgreSQL for the record proof")
def test_real_postgres_mid_check_record_commit_remains_findable(
        tmp_path, encoder_gate, monkeypatch):
    """Commit a record-only decision between scoped checks with no graph copy:
    the second check sees it and ordinary record search finds it."""
    import uuid

    import psycopg2

    import tortoise.record_vector as rv
    from tests.test_9078_record_written_by_production_path import (
        _app_role_dsn,
        _ensure_record_schema,
        _seed_tenant,
    )

    dsn = os.environ["TEST_RECORD_DB_URI"]
    admin = psycopg2.connect(dsn)
    admin.autocommit = True
    tag = uuid.uuid4().hex[:10]
    org = f"org-16154-mid-{tag}"
    graph = f"graph-16154-mid-{tag}"
    app_dsn = _app_role_dsn(dsn)
    sdk = _sdk(tmp_path)
    _import_issues(sdk, REPO, [
        gh_issue(1, state="open", title=TITLE, repo=REPO),
    ])
    sdk._record_tenant = (org, graph)
    monkeypatch.setenv("TORTOISE_RECORD_DSN", app_dsn)
    monkeypatch.setenv("TORTOISE_RECORD_TEXT_LEG", "1")
    worker = None
    try:
        _ensure_record_schema(admin)
        _seed_tenant(admin, (org, graph))
        real_scope = rv._resolve_scope
        calls = {"n": 0, "inserted": False}

        def _scope_and_insert(carried=None):
            calls["n"] += 1
            if calls["n"] == 2 and not calls["inserted"]:
                with admin.cursor() as cur:
                    cur.execute(
                        "INSERT INTO public.node_identity "
                        "(org_id, graph_id, node_label, node_key) "
                        "VALUES (%s, %s, 'Point', 'p-mid') "
                        "ON CONFLICT DO NOTHING", (org, graph))
                    cur.execute(
                        "INSERT INTO public.point (org_id, graph_id, node_key, "
                        "id, content, point_kind, is_episodic, cache_tier) "
                        "VALUES (%s, %s, 'p-mid', 'p-mid', %s, "
                        "'decision', false, 'record_only')",
                        (org, graph,
                         "decision: login crashes after refresh between checks"))
                calls["inserted"] = True
            return real_scope(carried=carried)

        monkeypatch.setattr(rv, "_resolve_scope", _scope_and_insert)
        encoder_gate.arm()
        worker, box = _start_bounded(
            lambda: sdk._issue_insight(title=TITLE, repo=REPO))
        assert encoder_gate.entered.wait(timeout=5), (
            "record row committed between checks did not force ordinary search")
        encoder_gate.release_gate()
        worker.join(timeout=15)
        assert not worker.is_alive()
        assert "error" not in box, box.get("error")
        assert calls["inserted"] is True
        result = box["result"]
        assert any(dp.get("kind") == "decision"
                   for dp in result["data_points"]), result
        graph_points = sdk._get_proj()._ro_query(
            "MATCH (n:Point) RETURN count(n)").result_set[0][0]
        assert graph_points == 0
    finally:
        encoder_gate.release_gate()
        if worker is not None:
            worker.join(timeout=15)
        with admin.cursor() as cur:
            for table in ("node_identity", "point"):
                cur.execute(
                    f"DELETE FROM public.{table} "
                    "WHERE org_id=%s AND graph_id=%s", (org, graph))
            cur.execute("DELETE FROM public.graphs WHERE id=%s", (graph,))
            cur.execute("DELETE FROM public.organizations WHERE id=%s", (org,))
        admin.close()


@pytest.mark.parametrize("bad_scope_factory", [
    lambda: None,
    lambda: type("S", (), {"org_id": 123, "graph_id": "graph-1"})(),
    lambda: type("S", (), {"org_id": "org-1", "graph_id": None})(),
    lambda: object(),
])
def test_ill_typed_or_missing_resolved_scope_keeps_ordinary_search(
        imported, fake_record, encoder_gate, monkeypatch, bad_scope_factory):
    sdk = _scoped_sdk(imported)
    control = sdk._issue_insight(title=TITLE, repo=REPO)
    fake_record([_row()])
    import tortoise.record_vector as rv
    monkeypatch.setattr(rv, "_resolve_scope",
                        lambda carried=None: bad_scope_factory())
    _assert_ordinary_search(sdk, encoder_gate, control=control)


@pytest.mark.skipif(
    not os.environ.get("TEST_RECORD_DB_URI"),
    reason="TEST_RECORD_DB_URI not set — no PostgreSQL for the record proof")
def test_real_postgres_pool_reset_at_borrow_and_probe_reuse(monkeypatch):
    """R4 on real PG16: one physical connection, alternating Organizations,
    reset before reuse (including after an aborted statement), clean initial
    scope/bound each borrow, slow borrow reset declines proof inside the
    caller guard, and both probe permits reusable after close."""
    import time
    import uuid
    from urllib.parse import parse_qs, quote, urlencode, urlsplit, urlunsplit

    import psycopg2

    import tortoise.issue_insight_absence as absmod
    import tortoise.record_projection as rp
    import tortoise.record_serve as rs
    from tests.test_9078_record_written_by_production_path import (
        _app_role_dsn,
        _ensure_record_schema,
        _seed_tenant,
    )
    from tortoise.record_writer import _release_pooled_connections

    dsn = os.environ["TEST_RECORD_DB_URI"]
    admin = psycopg2.connect(dsn)
    admin.autocommit = True
    tag = uuid.uuid4().hex[:10]
    org = f"org-16154-reuse-{tag}"
    graph = f"graph-16154-reuse-{tag}"
    org2 = f"org-16154-reuse-b-{tag}"
    graph2 = f"graph-16154-reuse-b-{tag}"
    parts = urlsplit(_app_role_dsn(dsn))
    query = parse_qs(parts[3])
    query["application_name"] = [f"t16154-{tag}"]
    unique_dsn = urlunsplit(parts._replace(
        query=urlencode(query, doseq=True, quote_via=quote)))
    pids: list[int] = []
    try:
        _ensure_record_schema(admin)
        _seed_tenant(admin, (org, graph))
        _seed_tenant(admin, (org2, graph2))

        def _borrow(org_id, bound_ms):
            conn = rs.open_record(unique_dsn, statement_timeout_ms=bound_ms)
            cur = conn.cursor()
            cur.execute(
                "SELECT pg_backend_pid(), "
                "current_setting('transaction_isolation'), "
                "current_setting(%s, true), "
                "current_setting('statement_timeout')",
                (rp.TENANT_GUC,))
            pid, isolation, inherited_tenant, timeout = cur.fetchone()
            assert isolation == "read committed"
            assert inherited_tenant in (None, ""), inherited_tenant
            assert timeout == f"{bound_ms}ms", timeout
            pids.append(pid)
            scoped = rp.scope_connection(conn, org_id)
            scoped.execute(
                "SELECT current_setting(%s, true), "
                "current_setting('statement_timeout'), "
                "(SELECT count(*) FROM public.point)",
                (rp.TENANT_GUC,))
            tenant, bounded, count = scoped.fetchone()
            assert tenant == org_id
            assert bounded == f"{bound_ms}ms"
            assert count == 0
            return conn, scoped

        conn, _cur = _borrow(org, 250)
        conn.close()
        conn, _cur = _borrow(org2, 275)
        with pytest.raises(psycopg2.Error):
            _cur.execute("SELECT 1/0")
        conn.close()
        conn, _cur = _borrow(org, 300)
        conn.close()
        conn, _cur = _borrow(org2, 325)
        conn.close()
        assert len(pids) == 4 and len(set(pids)) == 1, pids

        # Delay the borrow-time reset: the caller must decline proof inside
        # the 500 ms guard while the worker later finishes cleanup.
        import tortoise.record_writer as rw_mod
        conn, _cur = _borrow(org, 250)
        conn.close()
        real_reset = rw_mod._reset_parked_transaction

        def _slow_reset(c):
            time.sleep(0.6)
            return real_reset(c)

        monkeypatch.setattr(rw_mod, "_reset_parked_transaction", _slow_reset)
        try:
            slow_probe = absmod.start_record_absence_probe(
                unique_dsn, org, graph)
            assert slow_probe is not None
            t0 = time.monotonic()
            assert slow_probe.wait_first() is False
            assert time.monotonic() - t0 < 0.5
            slow_probe.abort()
            time.sleep(0.8)
        finally:
            monkeypatch.setattr(
                rw_mod, "_reset_parked_transaction", real_reset)

        def _start_probe(org_id, graph_id):
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                probe = absmod.start_record_absence_probe(
                    unique_dsn, org_id, graph_id)
                if probe is not None:
                    return probe
                time.sleep(0.01)
            raise AssertionError("a probe permit was not recovered")

        for org_id, graph_id in (
                (org, graph), (org2, graph2),
                (org, graph), (org2, graph2)):
            probe = _start_probe(org_id, graph_id)
            assert probe.wait_first() is True
            probe.signal_count_done()
            assert probe.wait_second() is True
        # Both permits are simultaneously available once the workers close.
        first = _start_probe(org, graph)
        assert first.wait_first() is True
        second = _start_probe(org2, graph2)
        assert second.wait_first() is True
        first.signal_count_done()
        second.signal_count_done()
        assert first.wait_second() is True
        assert second.wait_second() is True
        time.sleep(0.05)
        _release_pooled_connections()
    finally:
        _release_pooled_connections()
        with admin.cursor() as cur:
            for o, g in ((org, graph), (org2, graph2)):
                for table in ("node_identity", "point"):
                    cur.execute(
                        f"DELETE FROM public.{table} "
                        "WHERE org_id=%s AND graph_id=%s", (o, g))
            for g in (graph, graph2):
                cur.execute("DELETE FROM public.graphs WHERE id=%s", (g,))
            for o in (org, org2):
                cur.execute("DELETE FROM public.organizations WHERE id=%s", (o,))
        admin.close()
