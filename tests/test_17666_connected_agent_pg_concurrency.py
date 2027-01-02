"""#17666 — Real multi-connection PostgreSQL 16 READ COMMITTED concurrency tests
for `patch_connected_agent_grant`, `rotate_oauth_refresh`, and
`redeem_oauth_code` (migration 20261229040000).

Exercises TWO independent PostgreSQL connections at READ COMMITTED against an
isolated scratch database carrying the control-plane migrations, verifying:
  1. Rotation starts first (uncommitted) while PATCH Read+Write waits on the
     shared `_oauth_agent_xact_lock`, commits, and PATCH then updates BOTH the
     replacement refresh token and access token (subsequent rotation keeps Write).
  2. PATCH Read+Write starts first (uncommitted) while rotation waits (zero
     deadlock), commits, and rotation then inherits the updated Read+Write scope.
  3. DELETE revocation starts first (uncommitted) while rotation waits, commits,
     and rotation returns `not_claimable` with zero zombie tokens.
  4. `redeem_oauth_code` starts first (uncommitted) while PATCH Read+Write waits,
     commits, and PATCH reconciles both newly minted tokens.
  5. Stale collapsed `mode='all'` explicit matrix rejection (`p_required_graph_actions`)
     and accurate first-edit `before.graph_scope` audit snapshot on real Postgres 16.
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import threading
import time
import uuid
from pathlib import Path
from urllib.parse import urlparse, urlunparse

import pytest

pytestmark = [
    pytest.mark.record_postgres,
    pytest.mark.skipif(
        not os.environ.get("TEST_RECORD_DB_URI"),
        reason="TEST_RECORD_DB_URI not set — requires live PostgreSQL 16",
    ),
]

REPO_ROOT = Path(__file__).resolve().parent.parent
MIGRATIONS_DIR = REPO_ROOT / "supabase" / "migrations"
BOOTSTRAP_SQL = REPO_ROOT / "supabase" / "tests" / "pglite" / "bootstrap.sql"

_CREATE_ROLE_LINE_RE = re.compile(r"^\s*CREATE\s+ROLE\s+.*;\s*$", re.I | re.M)

_IDEMPOTENT_ROLES_SQL = """
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'anon') THEN
        CREATE ROLE anon NOLOGIN;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'authenticated') THEN
        CREATE ROLE authenticated NOLOGIN;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'service_role') THEN
        CREATE ROLE service_role NOLOGIN BYPASSRLS;
    END IF;
END
$$;
"""


def _db_uri_with_name(base_uri: str, db_name: str) -> str:
    parsed = urlparse(base_uri)
    return urlunparse(parsed._replace(path=f"/{db_name}"))


@contextlib.contextmanager
def _scratch_control_plane_db(base_uri: str, *, _setup_hook=None):
    psycopg2 = pytest.importorskip("psycopg2")
    db_name = f"tt_17666_{uuid.uuid4().hex[:12]}"

    admin = psycopg2.connect(base_uri)
    admin.autocommit = True
    try:
        with admin.cursor() as cur:
            cur.execute(f'CREATE DATABASE "{db_name}"')
    finally:
        admin.close()

    dsn = _db_uri_with_name(base_uri, db_name)
    try:
        setup = psycopg2.connect(dsn)
        setup.autocommit = True
        try:
            with setup.cursor() as cur:
                # Roles are cluster-wide and may already exist from earlier
                # tests sharing the CI Postgres container (`test-record-postgres`).
                cur.execute(_IDEMPOTENT_ROLES_SQL)
                bootstrap_body = _CREATE_ROLE_LINE_RE.sub(
                    "", BOOTSTRAP_SQL.read_text(encoding="utf-8"))
                cur.execute(bootstrap_body)
                if _setup_hook is not None:
                    _setup_hook(db_name)
                # Apply the complete control-plane baseline through the OAuth mint
                # RPCs (20261013000002), then the connected-agent migrations.
                for mig_path in sorted(MIGRATIONS_DIR.glob("*.sql")):
                    if mig_path.name <= "20261013000002_oauth_mint_rpcs.sql":
                        cur.execute(mig_path.read_text(encoding="utf-8"))
                for name in (
                    "20261228030000_agent_grants.sql",
                    "20261229040000_connected_agent_rpcs.sql",
                    "20261229050000_redeem_oauth_code_grant_clamp.sql",
                    "20270102005000_patch_connected_agent_empty_scopes_non_legacy.sql",
                ):
                    cur.execute((MIGRATIONS_DIR / name).read_text(encoding="utf-8"))
                cur.execute(
                    """
                    INSERT INTO public.organizations (id, name, graph_name)
                    VALUES ('org-pg16', 'Org PG16', 'org_pg16');
                    INSERT INTO public.oauth_clients (id, client_name)
                    VALUES ('cid-pg16', 'PG16 Agent');
                    """
                )
        finally:
            setup.close()
        yield dsn
    finally:
        teardown = psycopg2.connect(base_uri)
        teardown.autocommit = True
        try:
            with teardown.cursor() as cur:
                cur.execute(f'DROP DATABASE IF EXISTS "{db_name}" WITH (FORCE)')
        finally:
            teardown.close()


@pytest.fixture
def pg_control_plane_dsn():
    with _scratch_control_plane_db(os.environ["TEST_RECORD_DB_URI"]) as dsn:
        yield dsn


def _wait_for_advisory_waiter(dsn: str, waiter_pid: int, timeout: float = 5.0) -> None:
    """Confirm via `pg_locks` that `waiter_pid` is actively blocked on an
    advisory lock held by the peer transaction."""
    import psycopg2

    deadline = time.monotonic() + timeout
    probe = psycopg2.connect(dsn)
    probe.autocommit = True
    try:
        while time.monotonic() < deadline:
            with probe.cursor() as cur:
                cur.execute(
                    """
                    SELECT 1
                      FROM pg_locks
                     WHERE pid = %s
                       AND locktype = 'advisory'
                       AND granted = false
                    """,
                    (waiter_pid,),
                )
                if cur.fetchone():
                    return
            time.sleep(0.02)
        pytest.fail(f"pid {waiter_pid} never blocked on shared advisory lock")
    finally:
        probe.close()


def _call_patch_rpc(
    cur,
    *,
    agent_id: str,
    capabilities: list[str],
    graph_scope: dict | None = None,
    status: str = "active",
    update_capabilities: bool = True,
    update_graph_scope: bool = False,
    update_status: bool = False,
    revoke_credential: bool = False,
    audit_event: dict | None = None,
    required_graph_actions: list[str] | None = None,
    initial_graph_scope: dict | None = None,
    credential_kind: str = "oauth",
    client_id: str | None = "cid-pg16",
    key_id: str | None = None,
) -> dict:
    cur.execute(
        """
        SELECT public.patch_connected_agent_grant(
            %s, 'org-pg16', 'usr-pg16', %s, %s, %s, 'PG16 Agent',
            %s::jsonb, %s::jsonb, %s, now(),
            %s, %s, %s, false,
            '["read","write","delete"]'::jsonb, true, %s,
            %s::jsonb, %s::jsonb, %s::jsonb
        )
        """,
        (
            agent_id,
            credential_kind,
            client_id,
            key_id,
            json.dumps(capabilities),
            json.dumps(graph_scope if graph_scope is not None else {"mode": "all"}),
            status,
            update_capabilities,
            update_graph_scope,
            update_status,
            revoke_credential,
            json.dumps(audit_event) if audit_event is not None else None,
            json.dumps(required_graph_actions) if required_graph_actions is not None else None,
            json.dumps(initial_graph_scope) if initial_graph_scope is not None else None,
        ),
    )
    return cur.fetchone()[0]


def test_pg16_concurrent_rotation_and_patch_never_lose_write(pg_control_plane_dsn):
    """Finding 1 (both orderings + DELETE race + redeem race) on two real
    PostgreSQL 16 READ COMMITTED connections."""
    import psycopg2
    from psycopg2.extensions import ISOLATION_LEVEL_READ_COMMITTED

    def _connect():
        c = psycopg2.connect(pg_control_plane_dsn)
        c.set_isolation_level(ISOLATION_LEVEL_READ_COMMITTED)
        c.autocommit = False
        return c

    # Seed initial Read-only OAuth agent + refresh/access pair.
    seed = _connect()
    try:
        with seed.cursor() as cur:
            cur.execute(
                """
                INSERT INTO public.oauth_refresh_tokens
                    (id, token_hash, client_id, user_id, org_id, scope, expires_at)
                VALUES ('rt-1', 'rth-1', 'cid-pg16', 'usr-pg16', 'org-pg16',
                        'mcp:read offline_access', now() + interval '1 day');
                INSERT INTO public.oauth_access_tokens
                    (id, token_hash, client_id, user_id, org_id, scope,
                     expires_at, refresh_token_id)
                VALUES ('at-1', 'ath-1', 'cid-pg16', 'usr-pg16', 'org-pg16',
                        'mcp:read', now() + interval '1 hour', 'rt-1');
                INSERT INTO public.agent_grants
                    (agent_id, org_id, user_id, credential_kind, client_id,
                     label, capabilities, graph_scope, status)
                VALUES ('agt_pg16_oauth', 'org-pg16', 'usr-pg16', 'oauth',
                        'cid-pg16', 'PG16 Agent', '["read"]'::jsonb,
                        '{"mode":"all"}'::jsonb, 'active');
                """
            )
        seed.commit()
    finally:
        seed.close()

    # ── Case 1: rotate starts first (uncommitted), PATCH Read+Write blocks on
    #    shared lock, rotate commits, PATCH unblocks & updates rt-2 + at-2 ──
    conn_rot = _connect()
    conn_patch = _connect()
    patch_out: dict[str, object] = {}
    patch_err: list[BaseException] = []
    try:
        with conn_rot.cursor() as cur:
            cur.execute(
                """
                SELECT public.rotate_oauth_refresh(
                    'rt-1', 'rt-2', 'rth-2', 'at-2', 'ath-2',
                    now(), now() + interval '1 day', now() + interval '1 hour'
                )
                """
            )
            rot_res = cur.fetchone()[0]
            assert rot_res["status"] == "rotated"

        patch_pid = conn_patch.get_backend_pid()

        def _run_patch():
            try:
                with conn_patch.cursor() as cur:
                    patch_out["res"] = _call_patch_rpc(
                        cur,
                        agent_id="agt_pg16_oauth",
                        capabilities=["read", "write"],
                    )
                conn_patch.commit()
            except BaseException as exc:
                patch_err.append(exc)

        t = threading.Thread(target=_run_patch)
        t.start()
        _wait_for_advisory_waiter(pg_control_plane_dsn, patch_pid)
        conn_rot.commit()
        t.join(timeout=5.0)
        assert not t.is_alive(), "PATCH thread stalled after rotate commit"
        assert not patch_err, patch_err
        assert patch_out["res"]["capabilities"] == ["read", "write"]
    finally:
        conn_rot.close()
        conn_patch.close()

    # Verify grant, at-2, rt-2 ALL hold Write AND subsequent rotation keeps Write.
    chk = _connect()
    try:
        with chk.cursor() as cur:
            cur.execute("SELECT capabilities FROM public.agent_grants WHERE agent_id = 'agt_pg16_oauth'")
            assert cur.fetchone()[0] == ["read", "write"]
            cur.execute("SELECT scope FROM public.oauth_access_tokens WHERE id = 'at-2'")
            assert cur.fetchone()[0] == "mcp:read mcp:write offline_access"
            cur.execute("SELECT scope FROM public.oauth_refresh_tokens WHERE id = 'rt-2'")
            assert cur.fetchone()[0] == "mcp:read mcp:write offline_access"

            cur.execute(
                """
                SELECT public.rotate_oauth_refresh(
                    'rt-2', 'rt-3', 'rth-3', 'at-3', 'ath-3',
                    now(), now() + interval '1 day', now() + interval '1 hour'
                )
                """
            )
            rot3 = cur.fetchone()[0]
            assert rot3["status"] == "rotated"
            assert rot3["scope"] == "mcp:read mcp:write offline_access"
        chk.commit()
    finally:
        chk.close()

    # ── Case 2: PATCH Read-only starts first (uncommitted), rotate blocks with
    #    zero deadlock, PATCH commits, rotate inherits Read-only ────────────
    conn_p2 = _connect()
    conn_r2 = _connect()
    rot_out: dict[str, object] = {}
    rot_err: list[BaseException] = []
    try:
        with conn_p2.cursor() as cur:
            res_p2 = _call_patch_rpc(
                cur, agent_id="agt_pg16_oauth", capabilities=["read"])
            assert res_p2["capabilities"] == ["read"]

        rot_pid = conn_r2.get_backend_pid()

        def _run_rot2():
            try:
                with conn_r2.cursor() as cur:
                    cur.execute(
                        """
                        SELECT public.rotate_oauth_refresh(
                            'rt-3', 'rt-4', 'rth-4', 'at-4', 'ath-4',
                            now(), now() + interval '1 day', now() + interval '1 hour'
                        )
                        """
                    )
                    rot_out["res"] = cur.fetchone()[0]
                conn_r2.commit()
            except BaseException as exc:
                rot_err.append(exc)

        t2 = threading.Thread(target=_run_rot2)
        t2.start()
        _wait_for_advisory_waiter(pg_control_plane_dsn, rot_pid)
        conn_p2.commit()
        t2.join(timeout=5.0)
        assert not t2.is_alive(), "rotate thread stalled after PATCH commit"
        assert not rot_err, rot_err
        assert rot_out["res"]["status"] == "rotated"
        assert rot_out["res"]["scope"] == "mcp:read offline_access"
    finally:
        conn_p2.close()
        conn_r2.close()

    # ── Case 3: DELETE revocation starts first (uncommitted), rotate blocks,
    #    DELETE commits, rotate returns not_claimable with zero zombie tokens
    conn_del = _connect()
    conn_r3 = _connect()
    rot3_out: dict[str, object] = {}
    rot3_err: list[BaseException] = []
    try:
        with conn_del.cursor() as cur:
            del_res = _call_patch_rpc(
                cur,
                agent_id="agt_pg16_oauth",
                capabilities=["read"],
                status="revoked",
                update_capabilities=False,
                update_status=True,
                revoke_credential=True,
            )
            assert del_res["status"] == "revoked"

        rot3_pid = conn_r3.get_backend_pid()

        def _run_rot3():
            try:
                with conn_r3.cursor() as cur:
                    cur.execute(
                        """
                        SELECT public.rotate_oauth_refresh(
                            'rt-4', 'rt-zombie', 'rth-z', 'at-zombie', 'ath-z',
                            now(), now() + interval '1 day', now() + interval '1 hour'
                        )
                        """
                    )
                    rot3_out["res"] = cur.fetchone()[0]
                conn_r3.commit()
            except BaseException as exc:
                rot3_err.append(exc)

        t3 = threading.Thread(target=_run_rot3)
        t3.start()
        _wait_for_advisory_waiter(pg_control_plane_dsn, rot3_pid)
        conn_del.commit()
        t3.join(timeout=5.0)
        assert not t3.is_alive()
        assert not rot3_err, rot3_err
        assert rot3_out["res"]["status"] == "not_claimable"
    finally:
        conn_del.close()
        conn_r3.close()

    verify_z = _connect()
    try:
        with verify_z.cursor() as cur:
            cur.execute("SELECT count(*) FROM public.oauth_refresh_tokens WHERE id = 'rt-zombie'")
            assert cur.fetchone()[0] == 0
            cur.execute("SELECT count(*) FROM public.oauth_access_tokens WHERE id = 'at-zombie'")
            assert cur.fetchone()[0] == 0
    finally:
        verify_z.close()

    # ── Case 4: redeem_oauth_code starts first (uncommitted) while PATCH
    #    Read+Write waits, commits, and PATCH reconciles newly minted pair ──
    seed_code = _connect()
    try:
        with seed_code.cursor() as cur:
            cur.execute(
                """
                INSERT INTO public.oauth_clients (id, client_name)
                VALUES ('cid-pg16-redeem', 'PG16 Redeem Agent');
                INSERT INTO public.oauth_codes
                    (code_hash, client_id, user_id, org_id, redirect_uri,
                     code_challenge, scope, expires_at)
                VALUES ('ch-1', 'cid-pg16-redeem', 'usr-pg16', 'org-pg16',
                        'http://127.0.0.1/cb', 'cc-1',
                        'mcp:read offline_access', now() + interval '10 minutes')
                RETURNING id
                """
            )
            code_id = cur.fetchone()[0]
        seed_code.commit()
    finally:
        seed_code.close()

    conn_red = _connect()
    conn_pr = _connect()
    pr_out: dict[str, object] = {}
    pr_err: list[BaseException] = []
    try:
        with conn_red.cursor() as cur:
            cur.execute(
                """
                SELECT public.redeem_oauth_code(
                    %s, 'ch-1', 'cid-pg16-redeem', 'usr-pg16', 'org-pg16',
                    'mcp:read offline_access', 'red-1',
                    'rt-red-1', 'rth-red-1', 'at-red-1', 'ath-red-1',
                    now(), now() + interval '1 day', now() + interval '1 hour', false
                )
                """,
                (code_id,),
            )
            assert cur.fetchone()[0]["status"] == "minted"

        pr_pid = conn_pr.get_backend_pid()

        def _run_pr():
            try:
                with conn_pr.cursor() as cur:
                    pr_out["res"] = _call_patch_rpc(
                        cur,
                        agent_id="agt_pg16_redeem",
                        client_id="cid-pg16-redeem",
                        capabilities=["read", "write"],
                        graph_scope={"mode": "selected", "graphs": {"g_one": ["read", "write"]}},
                        update_capabilities=True,
                        update_graph_scope=True,
                        audit_event={
                            "id": "aud-pg16-first-graph",
                            "actor_user_id": "usr-pg16",
                            "operation": "agent_scope_update",
                            "resource_type": "agent",
                            "resource_id": "agt_pg16_redeem",
                            "detail": {"kind": "oauth"},
                        },
                        initial_graph_scope={
                            "mode": "selected",
                            "graphs": {"g_prev": ["read"]},
                        },
                    )
                conn_pr.commit()
            except BaseException as exc:
                pr_err.append(exc)

        t4 = threading.Thread(target=_run_pr)
        t4.start()
        _wait_for_advisory_waiter(pg_control_plane_dsn, pr_pid)
        conn_red.commit()
        t4.join(timeout=5.0)
        assert not t4.is_alive()
        assert not pr_err, pr_err
        assert pr_out["res"]["capabilities"] == ["read", "write"]
        assert pr_out["res"]["before"]["graph_scope"] == {
            "mode": "selected",
            "graphs": {"g_prev": ["read"]},
        }
    finally:
        conn_red.close()
        conn_pr.close()

    chk_red = _connect()
    try:
        with chk_red.cursor() as cur:
            cur.execute("SELECT scope FROM public.oauth_refresh_tokens WHERE id = 'rt-red-1'")
            assert cur.fetchone()[0] == "mcp:read mcp:write offline_access"
            cur.execute("SELECT scope FROM public.oauth_access_tokens WHERE id = 'at-red-1'")
            assert cur.fetchone()[0] == "mcp:read mcp:write offline_access"
            cur.execute("SELECT detail FROM public.audit_events WHERE id = 'aud-pg16-first-graph'")
            det = cur.fetchone()[0]
            assert det["before"]["graph_scope"] == {
                "mode": "selected",
                "graphs": {"g_prev": ["read"]},
            }
            assert det["after"]["graph_scope"] == {
                "mode": "selected", "graphs": {"g_one": ["read", "write"]},
            }
    finally:
        chk_red.close()

    # ── Case 5 (Round-5 P1): DELETE starts first (uncommitted), waiting
    #    redeem_oauth_code blocks on shared lock, DELETE commits revocation,
    #    and redeem_oauth_code burns the code with ZERO unrevoked token rows ──
    seed_del_code = _connect()
    try:
        with seed_del_code.cursor() as cur:
            cur.execute(
                """
                INSERT INTO public.oauth_codes
                    (code_hash, client_id, user_id, org_id, redirect_uri,
                     code_challenge, scope, expires_at)
                VALUES ('ch-race-del', 'cid-pg16-redeem', 'usr-pg16', 'org-pg16',
                        'http://127.0.0.1/cb', 'cc-race-del',
                        'mcp:read offline_access', now() + interval '10 minutes')
                RETURNING id
                """
            )
            race_code_id = cur.fetchone()[0]
        seed_del_code.commit()
    finally:
        seed_del_code.close()

    conn_del2 = _connect()
    conn_red2 = _connect()
    red2_out: dict[str, object] = {}
    red2_err: list[BaseException] = []
    try:
        with conn_del2.cursor() as cur:
            del2_res = _call_patch_rpc(
                cur,
                agent_id="agt_pg16_redeem",
                client_id="cid-pg16-redeem",
                capabilities=["read", "write"],
                status="revoked",
                update_capabilities=False,
                update_status=True,
                revoke_credential=True,
            )
            assert del2_res["status"] == "revoked"

        red2_pid = conn_red2.get_backend_pid()

        def _run_red2():
            try:
                with conn_red2.cursor() as cur:
                    cur.execute(
                        """
                        SELECT public.redeem_oauth_code(
                            %s, 'ch-race-del', 'cid-pg16-redeem', 'usr-pg16', 'org-pg16',
                            'mcp:read offline_access', 'red-race-del',
                            'rt-zombie-redeem', 'rth-zr', 'at-zombie-redeem', 'ath-zr',
                            now(), now() + interval '1 day', now() + interval '1 hour', false
                        )
                        """,
                        (race_code_id,),
                    )
                    red2_out["res"] = cur.fetchone()[0]
                conn_red2.commit()
            except BaseException as exc:
                red2_err.append(exc)

        t5 = threading.Thread(target=_run_red2)
        t5.start()
        _wait_for_advisory_waiter(pg_control_plane_dsn, red2_pid)
        conn_del2.commit()
        t5.join(timeout=5.0)
        assert not t5.is_alive()
        assert not red2_err, red2_err
        assert red2_out["res"]["status"] == "burned"
    finally:
        conn_del2.close()
        conn_red2.close()

    verify_del_red = _connect()
    try:
        with verify_del_red.cursor() as cur:
            cur.execute(
                """
                SELECT count(*) FROM public.oauth_refresh_tokens
                 WHERE client_id = 'cid-pg16-redeem' AND revoked_at IS NULL
                """
            )
            assert cur.fetchone()[0] == 0
            cur.execute(
                """
                SELECT count(*) FROM public.oauth_access_tokens
                 WHERE client_id = 'cid-pg16-redeem' AND revoked_at IS NULL
                """
            )
            assert cur.fetchone()[0] == 0
            cur.execute(
                "SELECT redemption_state FROM public.oauth_codes WHERE id = %s",
                (race_code_id,),
            )
            assert cur.fetchone()[0] == "burned"
    finally:
        verify_del_red.close()

    # ── Case 6: PATCH-first narrowing starts first (uncommitted) while waiting
    #    redeem_oauth_code blocks on shared `_oauth_agent_xact_lock`, PATCH
    #    commits `["read","delete"]`, and waiting redeem_oauth_code with
    #    `mcp:read mcp:write` (no offline_access) mints exact intersection
    #    `mcp:read` while holding an exclusive `FOR UPDATE` row lock on
    #    `agent_grants` (verified via `FOR KEY SHARE NOWAIT`). Also verifies
    #    conditional `offline_access` preservation on a second code. ──
    seed_narrow = _connect()
    try:
        with seed_narrow.cursor() as cur:
            # Deliberate re-authorization reactivates the revoked grant at
            # consent time before inserting the new codes.
            cur.execute(
                """
                UPDATE public.agent_grants
                   SET status = 'active',
                       revoked_at = NULL,
                       capabilities = '["read","write","delete"]'::jsonb
                 WHERE agent_id = 'agt_pg16_redeem'
                """
            )
            cur.execute(
                """
                INSERT INTO public.oauth_codes
                    (code_hash, client_id, user_id, org_id, redirect_uri,
                     code_challenge, scope, expires_at)
                VALUES ('ch-race-narrow', 'cid-pg16-redeem', 'usr-pg16', 'org-pg16',
                        'http://127.0.0.1/cb', 'cc-race-narrow',
                        'mcp:read mcp:write', now() + interval '10 minutes')
                RETURNING id
                """
            )
            narrow_code_id = cur.fetchone()[0]
            cur.execute(
                """
                INSERT INTO public.oauth_codes
                    (code_hash, client_id, user_id, org_id, redirect_uri,
                     code_challenge, scope, expires_at)
                VALUES ('ch-race-narrow-off', 'cid-pg16-redeem', 'usr-pg16', 'org-pg16',
                        'http://127.0.0.1/cb', 'cc-race-narrow-off',
                        'mcp:read mcp:write offline_access', now() + interval '10 minutes')
                RETURNING id
                """
            )
            narrow_off_code_id = cur.fetchone()[0]
        seed_narrow.commit()
    finally:
        seed_narrow.close()

    conn_patch_n = _connect()
    conn_red_n = _connect()
    red_n_out: dict[str, object] = {}
    red_n_err: list[BaseException] = []
    redeem_holding_lock = threading.Event()
    probe_done = threading.Event()
    try:
        with conn_patch_n.cursor() as cur:
            pn_res = _call_patch_rpc(
                cur,
                agent_id="agt_pg16_redeem",
                client_id="cid-pg16-redeem",
                capabilities=["read", "delete"],
                update_capabilities=True,
                update_graph_scope=False,
                update_status=False,
            )
            assert pn_res["capabilities"] == ["read", "delete"]

        red_n_pid = conn_red_n.get_backend_pid()

        def _run_red_n():
            try:
                with conn_red_n.cursor() as cur:
                    cur.execute(
                        """
                        SELECT public.redeem_oauth_code(
                            %s, 'ch-race-narrow', 'cid-pg16-redeem', 'usr-pg16', 'org-pg16',
                            'mcp:read mcp:write', 'red-race-narrow',
                            'rt-narrow-mint', 'rth-nm', 'at-narrow-mint', 'ath-nm',
                            now(), now() + interval '1 day', now() + interval '1 hour', false
                        )
                        """,
                        (narrow_code_id,),
                    )
                    red_n_out["res"] = cur.fetchone()[0]
                redeem_holding_lock.set()
                assert probe_done.wait(timeout=5.0), "NOWAIT row-lock probe timed out"
                conn_red_n.commit()
            except BaseException as exc:
                redeem_holding_lock.set()
                red_n_err.append(exc)

        t6 = threading.Thread(target=_run_red_n)
        t6.start()
        _wait_for_advisory_waiter(pg_control_plane_dsn, red_n_pid)
        conn_patch_n.commit()
        assert redeem_holding_lock.wait(timeout=5.0), "redeem_oauth_code did not finish"
        # Prove `redeem_oauth_code` holds an EXCLUSIVE row-level `FOR UPDATE`
        # lock on `agent_grants` (not merely the advisory lock or a weaker
        # `FOR SHARE`/`FOR KEY SHARE`/`FOR NO KEY UPDATE` lock — only
        # `FOR UPDATE` conflicts with `FOR KEY SHARE NOWAIT`).
        probe_lock = _connect()
        try:
            with (
                pytest.raises(psycopg2.errors.LockNotAvailable) as lock_exc,
                probe_lock.cursor() as pcur,
            ):
                pcur.execute(
                    "SELECT agent_id FROM public.agent_grants "
                    "WHERE agent_id = 'agt_pg16_redeem' FOR KEY SHARE NOWAIT"
                )
            assert lock_exc.value.pgcode == "55P03"
            probe_lock.rollback()
        finally:
            probe_done.set()
            probe_lock.close()
        t6.join(timeout=5.0)
        assert not t6.is_alive()
        assert not red_n_err, red_n_err
        assert red_n_out["res"]["status"] == "minted"
        assert red_n_out["res"]["scope"] == "mcp:read"
    finally:
        probe_done.set()
        conn_patch_n.close()
        conn_red_n.close()

    verify_narrow = _connect()
    try:
        with verify_narrow.cursor() as cur:
            cur.execute(
                "SELECT scope FROM public.oauth_refresh_tokens WHERE id = 'rt-narrow-mint'"
            )
            assert cur.fetchone()[0] == "mcp:read"
            cur.execute(
                "SELECT scope FROM public.oauth_access_tokens WHERE id = 'at-narrow-mint'"
            )
            assert cur.fetchone()[0] == "mcp:read"
            # Confirm conditional `offline_access` preservation when present on the code.
            cur.execute(
                """
                SELECT public.redeem_oauth_code(
                    %s, 'ch-race-narrow-off', 'cid-pg16-redeem', 'usr-pg16', 'org-pg16',
                    'mcp:read mcp:write offline_access', 'red-race-narrow-off',
                    'rt-narrow-off', 'rth-nmo', 'at-narrow-off', 'ath-nmo',
                    now(), now() + interval '1 day', now() + interval '1 hour', false
                )
                """,
                (narrow_off_code_id,),
            )
            off_res = cur.fetchone()[0]
            assert off_res["status"] == "minted"
            assert off_res["scope"] == "mcp:read offline_access"
            cur.execute(
                "SELECT scope FROM public.oauth_refresh_tokens WHERE id = 'rt-narrow-off'"
            )
            assert cur.fetchone()[0] == "mcp:read offline_access"
            cur.execute(
                "SELECT scope FROM public.oauth_access_tokens WHERE id = 'at-narrow-off'"
            )
            assert cur.fetchone()[0] == "mcp:read offline_access"
        verify_narrow.commit()
    finally:
        verify_narrow.close()


def test_pg16_scratch_db_cleanup_on_setup_failure():
    """Verify the fixture drops the scratch database even when setup raises."""
    psycopg2 = pytest.importorskip("psycopg2")
    base_uri = os.environ["TEST_RECORD_DB_URI"]
    created: list[str] = []

    def _boom(db_name: str) -> None:
        created.append(db_name)
        raise RuntimeError("injected setup failure")

    with (
        pytest.raises(RuntimeError, match="injected setup failure"),
        _scratch_control_plane_db(base_uri, _setup_hook=_boom),
    ):
        pass

    assert len(created) == 1
    check = psycopg2.connect(base_uri)
    check.autocommit = True
    try:
        with check.cursor() as cur:
            cur.execute(
                "SELECT count(*) FROM pg_database WHERE datname = %s",
                (created[0],),
            )
            assert cur.fetchone()[0] == 0, f"leaked scratch database {created[0]}"
    finally:
        check.close()


def test_pg16_narrowing_non_delegated_api_key_to_empty_scopes_never_flips_legacy(
    pg_control_plane_dsn,
):
    """#17846: on real PostgreSQL 16 (with chk_minted_key_no_escalation enforced),
    narrowing a non-delegated API key (`delegation_depth IS NULL`) to `[]`
    stamps `delegation_depth = 0`, never flips into `legacy_full_access`, and
    preserves `delegation_depth IS NULL` when non-data extra scopes remain."""
    import psycopg2

    conn = psycopg2.connect(pg_control_plane_dsn)
    conn.autocommit = False
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO public.api_keys
                    (id, org_id, lookup_hash, scopes, delegation_depth)
                VALUES
                    ('key-pg16-ro', 'org-pg16', 'lh-ro', '["graphs:read"]'::jsonb, NULL),
                    ('key-pg16-adm', 'org-pg16', 'lh-adm', '["graphs:read","keys:manage"]'::jsonb, NULL)
                """
            )
            res_ro = _call_patch_rpc(
                cur,
                agent_id="agt_pg16_ro",
                capabilities=[],
                graph_scope={"mode": "selected", "graphs": {}},
                update_capabilities=True,
                update_graph_scope=True,
                credential_kind="api_key",
                client_id=None,
                key_id="key-pg16-ro",
            )
            assert res_ro["capabilities"] == []
            cur.execute(
                "SELECT scopes, delegation_depth, "
                "public._actions_from_api_scopes(scopes, delegation_depth) "
                "FROM public.api_keys WHERE id = 'key-pg16-ro'"
            )
            scopes, deleg, acts = cur.fetchone()
            assert scopes == []
            assert deleg == 0
            assert acts == []

            # Follow-up widening attempt must be rejected with api_key_scope_exceeded.
            cur.execute("SAVEPOINT sp_widen")
            with pytest.raises(psycopg2.Error, match="api_key_scope_exceeded"):
                _call_patch_rpc(
                    cur,
                    agent_id="agt_pg16_ro",
                    capabilities=["read", "write", "delete"],
                    update_capabilities=True,
                    credential_kind="api_key",
                    client_id=None,
                    key_id="key-pg16-ro",
                )
            cur.execute("ROLLBACK TO SAVEPOINT sp_widen")

            # Retained admin extra scope satisfies chk_minted_key_no_escalation
            # by keeping delegation_depth IS NULL while scopes remain non-empty.
            _call_patch_rpc(
                cur,
                agent_id="agt_pg16_adm",
                capabilities=[],
                graph_scope={"mode": "selected", "graphs": {}},
                update_capabilities=True,
                update_graph_scope=True,
                credential_kind="api_key",
                client_id=None,
                key_id="key-pg16-adm",
            )
            cur.execute(
                "SELECT scopes, delegation_depth, "
                "public._actions_from_api_scopes(scopes, delegation_depth) "
                "FROM public.api_keys WHERE id = 'key-pg16-adm'"
            )
            adm_scopes, adm_deleg, adm_acts = cur.fetchone()
            assert adm_scopes == ["keys:manage"]
            assert adm_deleg is None
            assert adm_acts == []
        conn.commit()
    finally:
        conn.close()
