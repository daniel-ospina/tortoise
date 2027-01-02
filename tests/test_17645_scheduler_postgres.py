"""#17645 — real PostgreSQL multi-session regressions for the scheduler RPCs.

PGlite is single-connection and cannot exercise lock waits, deadlocks,
concurrent first inserts, or transaction-start vs post-lock clock behaviour.
This file runs only against a real PostgreSQL carrying the scheduler
migrations (``TEST_RECORD_DB_URI``, the existing ``test-record-postgres``
convention) and skips without that DSN. It pins:

1. production clock sampling AFTER every blocking lock/wait (clock_timestamp,
   not transaction-start now()/client p_now) for first acquisition wait,
   graph-lock wait, renewal wait and completion wait;
2. lock order organization -> graph -> schedule row, so concurrent
   promote_default_graph vs anchor/claim/complete/overdue never deadlocks
   (40P01) and the waiting RPC sees the post-promotion eligibility state;
3. concurrent first cursor insert: one INSERTS, the waiter gets cursor_moved
   (no 23505 unique_violation escapes);
4. overdue flag waiting on the schedule row lock through the due+window
   threshold revalidates with the post-wait clock and flags the missed window.

All synchronization is explicitly bounded (pg_stat_activity polling with a
deadline + statement_timeout); every test uses a run-unique tenant and cleans
up its own rows.
"""
from __future__ import annotations

import contextlib
import os
import threading
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path

import pytest

pytestmark = pytest.mark.record_postgres

POSTGRES_ENV = "TEST_RECORD_DB_URI"
REPO_ROOT = Path(__file__).resolve().parents[1]
MIGRATIONS_DIR = REPO_ROOT / "supabase" / "migrations"
MIGRATION_FILES = (
    "20261102000001_graphs_promote_default.sql",
    "20261229000000_memory_consolidation_schedule.sql",
    "20261229010000_memory_consolidation_overdue.sql",
    "20261229020000_memory_consolidation_sweep_cursor.sql",
    "20261229030000_memory_consolidation_eligibility.sql",
    "20261231180000_memory_consolidation_overdue_deadline.sql",
)

_RUN = f"{os.getpid()}-{uuid.uuid4().hex[:8]}"


def _conn(*, autocommit: bool = True, app: str = "mc-test"):
    dsn = os.environ.get(POSTGRES_ENV)
    if not dsn:
        pytest.skip(f"{POSTGRES_ENV} unset — armed in test-record-postgres")
    psycopg2 = pytest.importorskip(
        "psycopg2", reason="psycopg2-binary is the record postgres driver")
    conn = psycopg2.connect(dsn, application_name=app)
    conn.autocommit = autocommit
    with conn.cursor() as cur:
        cur.execute("SET statement_timeout = '8000ms'")
        cur.execute("SET idle_in_transaction_session_timeout = '9000ms'")
    return conn


def _ensure_schema(conn) -> None:
    """Idempotently prepare the minimal control-plane shape + scheduler RPCs.

    On the shared `test-record-postgres` container the organizations/graphs
    tables may already exist from the record preamble; add the columns the
    scheduler needs without disturbing record rows.
    """
    ddl = """
DO $$ BEGIN
  CREATE ROLE anon NOLOGIN;
EXCEPTION WHEN duplicate_object THEN NULL; END $$;
DO $$ BEGIN
  CREATE ROLE authenticated NOLOGIN;
EXCEPTION WHEN duplicate_object THEN NULL; END $$;
DO $$ BEGIN
  CREATE ROLE service_role NOLOGIN BYPASSRLS;
EXCEPTION WHEN duplicate_object THEN NULL; END $$;
GRANT USAGE ON SCHEMA public TO anon, authenticated, service_role;
CREATE TABLE IF NOT EXISTS public.organizations (
    id text PRIMARY KEY,
    name text NOT NULL,
    graph_name text,
    deleted_at timestamptz
);
ALTER TABLE public.organizations ADD COLUMN IF NOT EXISTS graph_name text;
ALTER TABLE public.organizations ADD COLUMN IF NOT EXISTS deleted_at timestamptz;
CREATE TABLE IF NOT EXISTS public.graphs (
    id text PRIMARY KEY,
    org_id text NOT NULL REFERENCES public.organizations(id),
    name text NOT NULL,
    namespace text,
    kind text NOT NULL DEFAULT 'custom',
    status text NOT NULL DEFAULT 'active',
    deleted_at timestamptz,
    UNIQUE (org_id, id)
);
ALTER TABLE public.graphs ADD COLUMN IF NOT EXISTS name text NOT NULL DEFAULT 'graph';
ALTER TABLE public.graphs ADD COLUMN IF NOT EXISTS namespace text;
ALTER TABLE public.graphs ADD COLUMN IF NOT EXISTS kind text NOT NULL DEFAULT 'custom';
ALTER TABLE public.graphs ADD COLUMN IF NOT EXISTS status text NOT NULL DEFAULT 'active';
ALTER TABLE public.graphs ADD COLUMN IF NOT EXISTS deleted_at timestamptz;
CREATE UNIQUE INDEX IF NOT EXISTS uq_graphs_org_default_active
    ON public.graphs (org_id) WHERE kind = 'default' AND status <> 'deleted';
"""
    with conn.cursor() as cur:
        cur.execute(ddl)
    for name in MIGRATION_FILES:
        text = (MIGRATIONS_DIR / name).read_text(encoding="utf-8")
        with conn.cursor() as cur:
            cur.execute(text)


@pytest.fixture(scope="module")
def schema():
    conn = _conn()
    try:
        _ensure_schema(conn)
        yield conn
    finally:
        conn.close()


@pytest.fixture()
def tenant(schema):
    org = f"mc-17645-{_RUN}-{uuid.uuid4().hex[:6]}"
    ns_a = f"org_{org}_a"
    ns_b = f"org_{org}_b"
    graph_a = f"ga-{org}"
    graph_b = f"gb-{org}"
    with schema.cursor() as cur:
        cur.execute(
            "INSERT INTO public.organizations (id, name, graph_name, deleted_at) "
            "VALUES (%s, %s, %s, NULL)", (org, org, ns_a))
        cur.execute(
            "INSERT INTO public.graphs (id, org_id, name, namespace, kind, status, deleted_at) "
            "VALUES (%s, %s, 'a', %s, 'default', 'active', NULL), "
            "       (%s, %s, 'b', %s, 'custom', 'active', NULL)",
            (graph_a, org, ns_a, graph_b, org, ns_b))
    try:
        yield {"org": org, "a": graph_a, "b": graph_b, "ns_a": ns_a, "ns_b": ns_b}
    finally:
        with schema.cursor() as cur:
            for table in ("memory_consolidation_schedule",
                          "memory_consolidation_eligibility"):
                cur.execute(f"DELETE FROM public.{table} WHERE org_id = %s", (org,))
            cur.execute("DELETE FROM public.graphs WHERE org_id = %s", (org,))
            cur.execute("DELETE FROM public.organizations WHERE id = %s", (org,))
        with schema.cursor() as cur:
            cur.execute("DELETE FROM public.memory_consolidation_sweep_cursor")


def _wait_blocked(conn, app_name: str, *, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT count(*) FROM pg_stat_activity "
                "WHERE application_name = %s AND wait_event_type = 'Lock'",
                (app_name,))
            if cur.fetchone()[0] >= 1:
                return
        time.sleep(0.02)
    raise AssertionError(f"session {app_name} did not block within {timeout}s")


def _thread_call(conn, sql: str, params=()):
    out: dict[str, object] = {}

    def _run():
        try:
            with conn.cursor() as cur:
                cur.execute(sql, params)
                out["row"] = cur.fetchone()
        except BaseException as exc:
            out["error"] = exc
        finally:
            with contextlib.suppress(Exception):
                if not conn.autocommit:
                    conn.rollback()
            with contextlib.suppress(Exception):
                conn.close()

    thread = threading.Thread(target=_run, daemon=True)
    thread.start()
    return thread, out


def _join(thread, out, *, timeout: float = 6.0):
    thread.join(timeout)
    assert not thread.is_alive(), "bounded test thread did not finish"
    if "error" in out:
        raise AssertionError(f"session failed: {out['error']!r}")
    return out["row"]


def _now(conn) -> float:
    with conn.cursor() as cur:
        cur.execute("SELECT extract(epoch FROM clock_timestamp())")
        return float(cur.fetchone()[0])


def _epoch(ts) -> float:
    if isinstance(ts, str):
        ts = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    return float(ts.timestamp())


def test_first_insert_wait_samples_clock_after_wait_and_starts_lease_fresh(
        schema, tenant):
    """Concurrent first claim: A inserts uncommitted and sleeps past its 1s
    lease; B waits on the first-insert conflict. B must sample clock_timestamp
    AFTER the wait -> it sees A's lease expired, takes over with a fresh
    lease/due (not lease_held/expired from transaction start)."""
    org, ga, ns = tenant["org"], tenant["a"], tenant["ns_a"]
    app_a = f"mc-first-a-{_RUN}"
    app_b = f"mc-first-b-{_RUN}"
    a = _conn(autocommit=False, app=app_a)
    b = _conn(autocommit=True, app=app_b)
    try:
        with a.cursor() as cur:
            cur.execute(
                "SELECT claim_memory_consolidation_window("
                "%s, %s, %s, 'wa', 'tokA', 1, 86400)", (org, ga, ns))
            ra = cur.fetchone()[0]
        assert ra["claimed"] is True
        thread, out = _thread_call(
            b,
            "SELECT claim_memory_consolidation_window("
            "%s, %s, %s, 'wb', 'tokB', 1, 86400)",
            (org, ga, ns))
        _wait_blocked(schema, app_b)
        with a.cursor() as cur:
            cur.execute("SELECT pg_sleep(1.25)")
        a.commit()
        after_commit = _now(schema)
        rb = _join(thread, out)[0]
    finally:
        with contextlib.suppress(Exception):
            a.rollback()
        a.close()
        b.close()
    assert rb["claimed"] is True, rb
    assert rb["claim_token"] == "tokB"
    assert rb["attempt"] == 2
    # If clock were sampled at B transaction start, lease would already be
    # expired (start+1s < after_commit); fresh post-wait clock is > commit.
    assert _epoch(rb["lease_expires_at"]) > after_commit
    assert _epoch(rb["lease_expires_at"]) <= after_commit + 3.0


def test_graph_lock_wait_first_lease_and_due_start_fresh(schema, tenant):
    """A holds graph FOR UPDATE across > ttl; B's first claim wait samples
    clock after the graph lock so its first lease/due start fresh."""
    org, ga, ns = tenant["org"], tenant["a"], tenant["ns_a"]
    app_a = f"mc-graph-a-{_RUN}"
    app_b = f"mc-graph-b-{_RUN}"
    a = _conn(autocommit=False, app=app_a)
    b = _conn(autocommit=True, app=app_b)
    try:
        with a.cursor() as cur:
            cur.execute("SELECT id FROM public.graphs WHERE id = %s FOR UPDATE", (ga,))
        thread, out = _thread_call(
            b,
            "SELECT claim_memory_consolidation_window("
            "%s, %s, %s, 'wb', 'tok1', 1, 86400)",
            (org, ga, ns))
        _wait_blocked(schema, app_b)
        with a.cursor() as cur:
            cur.execute("SELECT pg_sleep(1.3)")
        a.commit()
        after_commit = _now(schema)
        rb = _join(thread, out)[0]
    finally:
        with contextlib.suppress(Exception):
            a.rollback()
        a.close()
        b.close()
    assert rb["claimed"] is True, rb
    assert rb["attempt"] == 1
    assert _epoch(rb["lease_expires_at"]) > after_commit
    assert _epoch(rb["due_at"]) > after_commit - 0.25


def test_renewal_and_completion_waits_rejudge_expiry_after_lock(schema, tenant):
    """A renewal/completion that began with a live lease but waited on the
    schedule row FOR UPDATE past its expiry must be refused with lease_expired
    after the lock (post-wait clock), never accepted on transaction-start time."""
    org, ga, ns = tenant["org"], tenant["a"], tenant["ns_a"]
    for mode in ("renew", "complete"):
        app_a = f"mc-wait-a-{mode}-{_RUN}"
        app_b = f"mc-wait-b-{mode}-{_RUN}"
        # Fresh schedule row/claim per mode.
        with schema.cursor() as cur:
            cur.execute(
                "DELETE FROM public.memory_consolidation_schedule "
                "WHERE org_id = %s AND graph_id = %s", (org, ga))
            cur.execute(
                "SELECT claim_memory_consolidation_window("
                "%s, %s, %s, 'wa', 'tokW', 1, 86400)", (org, ga, ns))
            assert cur.fetchone()[0]["claimed"] is True
        a = _conn(autocommit=False, app=app_a)
        b = _conn(autocommit=True, app=app_b)
        try:
            with a.cursor() as cur:
                cur.execute(
                    "SELECT 1 FROM public.memory_consolidation_schedule "
                    "WHERE org_id = %s AND graph_id = %s FOR UPDATE", (org, ga))
            if mode == "renew":
                sql = (
                    "SELECT claim_memory_consolidation_window("
                    "%s, %s, %s, 'wa', 'tokW', 10, 86400, NULL, true)")
            else:
                sql = (
                    "SELECT complete_memory_consolidation_window("
                    "%s, %s, %s, 'tokW', 'completed_empty')")
            thread, out = _thread_call(b, sql, (org, ga, ns))
            _wait_blocked(schema, app_b)
            with a.cursor() as cur:
                cur.execute("SELECT pg_sleep(1.3)")
            a.commit()
            rb = _join(thread, out)[0]
        finally:
            with contextlib.suppress(Exception):
                a.rollback()
            a.close()
            b.close()
        if mode == "renew":
            assert rb["claimed"] is False and rb["renewed"] is False, rb
            assert rb["reason"] == "lease_expired", rb
        else:
            assert rb["completed"] is False, rb
            assert rb["reason"] == "lease_expired", rb
        with schema.cursor() as cur:
            cur.execute(
                "SELECT claim_token, last_outcome FROM public.memory_consolidation_schedule "
                "WHERE org_id = %s AND graph_id = %s", (org, ga))
            token, outcome = cur.fetchone()
        assert token == "tokW" and outcome is None


@pytest.mark.parametrize("op", ["anchor", "claim", "complete", "overdue"])
def test_promotion_locks_org_then_graph_no_deadlock(schema, tenant, op):
    """Old graph-first claim/anchor deadlocked with promote_default_graph
    (org->graph). With org FOR SHARE -> graph FOR SHARE -> schedule row, the
    operation waits cleanly on the org lock and observes the post-promotion
    state (graph a is now custom)."""
    org, ga, gb, ns = tenant["org"], tenant["a"], tenant["b"], tenant["ns_a"]
    if op in ("complete", "overdue"):
        with schema.cursor() as cur:
            cur.execute(
                "SELECT claim_memory_consolidation_window("
                "%s, %s, %s, 'setup', 'tokSetup', 300, 86400)", (org, ga, ns))
            assert cur.fetchone()[0]["claimed"] is True
    app_a = f"mc-promo-a-{op}-{_RUN}"
    app_b = f"mc-promo-b-{op}-{_RUN}"
    a = _conn(autocommit=False, app=app_a)
    b = _conn(autocommit=True, app=app_b)
    try:
        with a.cursor() as cur:
            cur.execute("SELECT id FROM public.organizations WHERE id = %s FOR UPDATE", (org,))
        if op == "anchor":
            sql = "SELECT anchor_memory_consolidation_eligibility(%s, %s, %s)"
            params = (org, ga, ns)
        elif op == "claim":
            sql = (
                "SELECT claim_memory_consolidation_window("
                "%s, %s, %s, 'wb', 'tokB', 300, 86400)")
            params = (org, ga, ns)
        elif op == "complete":
            sql = (
                "SELECT complete_memory_consolidation_window("
                "%s, %s, %s, 'tokSetup', 'completed_empty')")
            params = (org, ga, ns)
        else:
            sql = (
                "SELECT flag_memory_consolidation_overdue("
                "%s, %s, %s, 'operator:test', 86400)")
            params = (org, ga, ns)
        thread, out = _thread_call(b, sql, params)
        _wait_blocked(schema, app_b)
        with a.cursor() as cur:
            cur.execute("SELECT promote_default_graph(%s, %s)", (org, gb))
            assert cur.fetchone()[0]["ok"] is True
        a.commit()
        rb = _join(thread, out)[0]
    finally:
        with contextlib.suppress(Exception):
            a.rollback()
        a.close()
        b.close()
    assert isinstance(rb, dict), rb
    if op == "anchor":
        assert rb["anchored"] is False and rb["reason"] == "not_eligible", rb
    elif op == "claim":
        assert rb["claimed"] is False and rb["reason"] == "graph_unlisted", rb
    elif op == "complete":
        assert rb["completed"] is False and rb["reason"] == "graph_unlisted", rb
    else:
        assert rb["flagged"] is False and rb["reason"] == "not_eligible", rb


def test_concurrent_first_cursor_insert_returns_cursor_moved_no_unique_error(
        schema, tenant):
    """Two concurrent first advances: A inserts uncommitted; B's ON CONFLICT
    DO NOTHING waits, then returns cursor_moved with A's value (no 23505)."""
    with schema.cursor() as cur:
        cur.execute("DELETE FROM public.memory_consolidation_sweep_cursor")
    a = _conn(autocommit=False, app=f"mc-cur-a-{_RUN}")
    b = _conn(autocommit=True, app=f"mc-cur-b-{_RUN}")
    try:
        with a.cursor() as cur:
            cur.execute(
                "SELECT advance_memory_consolidation_sweep_cursor(%s, %s)",
                ("org-cur-a", "g-cur-a"))
            ra = cur.fetchone()[0]
        assert ra["advanced"] is True
        thread, out = _thread_call(
            b,
            "SELECT advance_memory_consolidation_sweep_cursor(%s, %s)",
            ("org-cur-b", "g-cur-b"))
        _wait_blocked(schema, f"mc-cur-b-{_RUN}")
        a.commit()
        rb = _join(thread, out)[0]
    finally:
        with contextlib.suppress(Exception):
            a.rollback()
        a.close()
        b.close()
    assert rb["advanced"] is False, rb
    assert rb["reason"] == "cursor_moved", rb
    assert rb["after_org_id"] == "org-cur-a"
    assert rb["after_graph_id"] == "g-cur-a"


def test_overdue_deadline_stays_fixed_while_failures_advance_retry_clock(
        schema, tenant):
    """#17957: successful completion sets observation_due_at; repeated failed
    attempts advance retry due_at but not the daily deadline; at one full
    window past the missed deadline the flag fires even with a recent failed
    outcome inside the trailing window, and successful recovery advances it."""
    org, ga, ns = tenant["org"], tenant["a"], tenant["ns_a"]
    t0 = datetime.fromisoformat("2026-12-29T00:00:00+00:00")
    w = 86400
    with schema.cursor() as cur:
        cur.execute(
            "SELECT claim_memory_consolidation_window(%s, %s, %s, "
            "'w1', 'tok-1', 300, %s, %s) AS r", (org, ga, ns, w, t0))
        assert cur.fetchone()[0]["claimed"] is True
        cur.execute(
            "SELECT complete_memory_consolidation_window(%s, %s, %s, "
            "'tok-1', 'completed_empty', NULL, %s, NULL, false, %s) AS r",
            (org, ga, ns, w, t0 + timedelta(seconds=10)))
        assert cur.fetchone()[0]["completed"] is True
        cur.execute(
            "SELECT observation_due_at, due_at "
            "FROM public.memory_consolidation_schedule "
            "WHERE org_id = %s AND graph_id = %s", (org, ga))
        obs_due, due = cur.fetchone()
        deadline = t0 + timedelta(seconds=10 + w)
        assert obs_due == deadline and due == deadline

        # First failure: retry due moves to deadline+70s; observation deadline
        # stays at the missed daily deadline.
        cur.execute(
            "SELECT claim_memory_consolidation_window(%s, %s, %s, "
            "'w2', 'tok-2', 300, %s, %s) AS r",
            (org, ga, ns, w, deadline))
        assert cur.fetchone()[0]["claimed"] is True
        cur.execute(
            "SELECT complete_memory_consolidation_window(%s, %s, %s, "
            "'tok-2', 'unavailable', 'observation_timeout', %s, 60, false, %s) AS r",
            (org, ga, ns, w, deadline + timedelta(seconds=10)))
        assert cur.fetchone()[0]["completed"] is True
        cur.execute(
            "SELECT observation_due_at, due_at "
            "FROM public.memory_consolidation_schedule "
            "WHERE org_id = %s AND graph_id = %s", (org, ga))
        obs_due, due = cur.fetchone()
        assert obs_due == deadline
        assert due == deadline + timedelta(seconds=70)

        threshold = deadline + timedelta(seconds=w)
        # Pre-boundary refusal.
        cur.execute(
            "SELECT flag_memory_consolidation_overdue(%s, %s, %s, "
            "'operator:test', %s, %s) AS r",
            (org, ga, ns, w, threshold - timedelta(seconds=1)))
        pre = cur.fetchone()[0]
        assert pre["flagged"] is False and pre["reason"] == "not_yet_overdue"
        # Exact boundary: flagged despite the failed outcome in the window.
        cur.execute(
            "SELECT flag_memory_consolidation_overdue(%s, %s, %s, "
            "'operator:test', %s, %s) AS r",
            (org, ga, ns, w, threshold))
        flagged = cur.fetchone()[0]
        assert flagged["flagged"] is True and flagged["overdue"] is True
        assert flagged["overdue_count"] == 1
        assert datetime.fromisoformat(
            flagged["observation_due_at"].replace("Z", "+00:00")) == deadline
        assert datetime.fromisoformat(
            flagged["overdue_after"].replace("Z", "+00:00")) == threshold
        # Successful recovery resets the deadline to recovery + window.
        recover_at = threshold + timedelta(minutes=5)
        cur.execute(
            "SELECT claim_memory_consolidation_window(%s, %s, %s, "
            "'w3', 'tok-3', 300, %s, %s) AS r",
            (org, ga, ns, w, recover_at))
        assert cur.fetchone()[0]["claimed"] is True
        cur.execute(
            "SELECT complete_memory_consolidation_window(%s, %s, %s, "
            "'tok-3', 'completed_observed', NULL, %s, NULL, false, %s) AS r",
            (org, ga, ns, w, recover_at))
        assert cur.fetchone()[0]["completed"] is True
        cur.execute(
            "SELECT observation_due_at FROM public.memory_consolidation_schedule "
            "WHERE org_id = %s AND graph_id = %s", (org, ga))
        assert cur.fetchone()[0] == recover_at + timedelta(seconds=w)


def test_overdue_flag_waiting_through_due_plus_window_flags_fresh(
        schema, tenant):
    """A locks the schedule row while the due+window threshold passes; B's
    flag call waits on the row lock and revalidates with the post-lock clock,
    flagging the missed window instead of returning not_yet_overdue."""
    org, ga, ns, = tenant["org"], tenant["a"], tenant["ns_a"]
    with schema.cursor() as cur:
        cur.execute(
            "INSERT INTO public.memory_consolidation_schedule "
            "(org_id, graph_id, graph_namespace, due_at, window_seconds) "
            "VALUES (%s, %s, %s, clock_timestamp() - interval '59 seconds', 60)",
            (org, ga, ns))
    app_a = f"mc-ov-a-{_RUN}"
    app_b = f"mc-ov-b-{_RUN}"
    a = _conn(autocommit=False, app=app_a)
    b = _conn(autocommit=True, app=app_b)
    try:
        with a.cursor() as cur:
            cur.execute(
                "SELECT 1 FROM public.memory_consolidation_schedule "
                "WHERE org_id = %s AND graph_id = %s FOR UPDATE", (org, ga))
        thread, out = _thread_call(
            b,
            "SELECT flag_memory_consolidation_overdue(%s, %s, %s, 'operator:test', 60)",
            (org, ga, ns))
        _wait_blocked(schema, app_b)
        with a.cursor() as cur:
            cur.execute("SELECT pg_sleep(1.25)")
        a.commit()
        rb = _join(thread, out)[0]
    finally:
        with contextlib.suppress(Exception):
            a.rollback()
        a.close()
        b.close()
    assert rb["flagged"] is True, rb
    assert rb["overdue"] is True, rb
    assert rb["overdue_count"] == 1
