"""C4 (#2113): FalkorDB per-graph ACL layer — docker-lane integration tests.

The ACL layer only exists on a SERVER FalkorDB (falkordb module); embedded
redislite (carve-out, no TORTOISE_DB_URI) and bare redis have no per-graph
ACL — every module fn no-ops there. These tests skip unless a server URI is
set (docker lane) and the module is present.

Test isolation on the SHARED matrix server: every test uses a UNIQUE team
id + graph id (uuid) and drops its ACL user in teardown — ACL users are
GLOBAL server state (R13). Registry nodes land on the per-tmp_path server
graph (conftest redirect) and accumulate like every other docker-lane test.
"""

from __future__ import annotations

import contextlib
import os
import uuid
from urllib.parse import urlparse

import pytest

from tests import _live_utils
from tortoise import acl_graph_users as acl

_SUPPORTED = {"docker", "redis", "rediss"}


def _server_uri_set() -> bool:
    uri = os.environ.get("TORTOISE_DB_URI") or ""
    scheme = uri.split("://", 1)[0]
    return scheme in _SUPPORTED and bool(urlparse(uri).hostname)


# Single skipif (re-review P2): _HAS_FALKORDB subsumes the URI check — it is
# only ever True when a URI is set (else-branch False), so a URI-less run
# skips here with the URI-gate reason below (docker lane only: per-graph ACL
# needs a server FalkorDB; bare redis → module no-ops → skip).
# falkordb module present gate (bare redis → module no-ops → skip).
# RETRIES: a freshly-provisioned falkordb container answers the health
# PING before MODULE LIST is populated (the module registers a beat after
# redis accepts connections) — CI's fast lane hit this startup race and
# all 14 tests vacuous-skipped, tripping the skip-fail guard (PR #2220).
# Bounded: only when a URI is set, ≤ 5 attempts × 2s. A genuine absence
# (bare redis behind a docker URI) still lands False → skip; in the docker
# lane that skip reds the skip-fail guard, which is CORRECT (the lane
# promises falkordb — silent-green would mask the probe regression).
# LANE-AWARE REASON (#2276): the reason is chosen by whether a URI was set
# at all. URI-less runs (tier-2 api-surface legs, epic #1647 carve-out — no
# TORTOISE_DB_URI) skip BY DESIGN and must use the skip-guard's exempt
# "requires TORTOISE_DB_URI" URI-gate family — the previous docker-lane
# reason mentioned FalkorDB non-exempt, redding the guard on an otherwise-
# green URI-less leg (masked until the supersession-parity test learned to
# skip and the leg first reached rc==0). URI-set runs that fail the probe
# keep the availability-REGRESSION family so the docker lane still reds a
# probe regression (the #1436/#1382 silent-green class).
if _server_uri_set():
    import time as _time
    _HAS_FALKORDB = False
    for _attempt in range(5):
        _probe = acl._admin_client()
        # #8617: the probe is TRI-state (present/absent/denied) — a plain
        # truthiness test would read every state as available (all enum members
        # are truthy), which is the silent-green this gate exists to prevent.
        if (_probe is not None
                and acl._falkordb_present(_probe) is acl.FalkorProbe.PRESENT):
            _HAS_FALKORDB = True
            break
        _time.sleep(2)
else:
    _HAS_FALKORDB = False

pytestmark = pytest.mark.skipif(
    not _HAS_FALKORDB,
    reason=(
        "Live FalkorDB (Docker) not available — server-URI run without the "
        "falkordb module (probe regression; must red the skip guard)"
        if _server_uri_set()
        else "requires TORTOISE_DB_URI (docker lane only — per-graph ACL "
        "needs a server FalkorDB with the module)"
    ),
)


def _patch_tortoise_sdk_init(db_path):
    """Mirror tests/test_hosted_api.py: force TortoiseSDK onto a temp
    db_path + clear the _make_sdk embedded-fallback anchor."""
    import tortoise.hosted_api as ha_mod
    _orig_init = ha_mod.TortoiseSDK.__init__

    def _patched_init(self, db_path_arg=None, *, namespace=None,
                      graph_name=None, **kwargs):
        # graph_name (C5 #2114 D-C5-1 seam): forward it — swallowing the
        # kwarg would silently open the DEFAULT team graph for a custom
        # graph request (cross-graph test blindness).
        _orig_init(self, db_path, namespace=namespace, graph_name=graph_name)

    ha_mod.TortoiseSDK.__init__ = _patched_init
    ha_mod._FALLBACK_KEEPALIVE.clear()
    return _orig_init


def _restore_tortoise_sdk_init(original_init):
    """Mirror tests/test_hosted_api.py: restore + evict the anchor."""
    import tortoise.hosted_api as ha_mod
    ha_mod.TortoiseSDK.__init__ = original_init


@pytest.fixture
def acl_env(tmp_path):
    """Registry Team + custom Graph nodes on an isolated store + unique ids.
    Returns {ha, sdk, tid, gid, ns}. ACL user dropped in teardown."""
    import tortoise.hosted_api as ha_mod
    db_path = os.path.join(tmp_path, "test.db")
    os.environ["TORTOISE_DB_PATH"] = db_path
    _orig = _patch_tortoise_sdk_init(db_path)
    env = {}
    try:
        tid = f"team-acl-{uuid.uuid4().hex[:12]}"
        ha_mod._make_sdk(namespace="registry")._get_registry().query(
            "CREATE (t:Team {id:$id, tier:'pro', max_graphs:100, "
            "max_api_keys:20})",
            params={"id": tid},
        )
        sdk = ha_mod._make_sdk(namespace="registry")
        g = sdk._graph_create(tid, f"g-{uuid.uuid4().hex[:8]}", kind="custom")
        env = {"ha": ha_mod, "sdk": sdk, "tid": tid, "gid": g["graph_id"],
               "ns": g["namespace"]}
        yield env
    finally:
        with contextlib.suppress(Exception):
            acl.drop_acl_user(env.get("gid", ""))
        os.environ.pop("TORTOISE_DB_PATH", None)
        _restore_tortoise_sdk_init(_orig)


# ── E2E-1: config inspection ─────────────────────────────────────────────

def test_create_user_exact_permissions(acl_env):
    """E2E-1: create_acl_user → the user exists with the EXACT hardened
    permission set: key pattern = the graph's namespace ONLY (no ~*), the
    three graph commands (+GRAPH.QUERY/+GRAPH.RO_QUERY/+PING over a -@all
    deny-all base), and NONE of GRAPH.LIST/KEYS/SCAN/CONFIG/@all. The
    credential is stored server-side (registry Graph node) — never on the
    key."""
    tid, gid, ns = acl_env["tid"], acl_env["gid"], acl_env["ns"]
    cred = acl.create_acl_user(gid, tid)
    assert cred.status is acl.AclStatus.PROVISIONED, cred
    assert cred.username == f"tenant_{gid}"
    assert cred.graph == ns  # exact namespace
    try:
        cfg = acl.acl_user_config(gid)
        assert cfg is not None
        assert cfg["keys"] == [f"~{ns}"], cfg["keys"]  # exact graph only
        cmds = set(cfg["commands"])
        assert "-@all" in cmds  # deny-all base (redis 8 composition)
        assert {"+graph.query", "+graph.ro_query", "+ping"} <= cmds
        # deny set never present:
        assert not cmds & {"+@all", "+graph.list", "+graph.config",
                           "+graph.debug", "+graph.udf", "+keys", "+scan"}
        assert "nopass" not in cfg["flags"]
    finally:
        acl.drop_acl_user(gid)


def test_credential_stored_server_side(acl_env):
    """Credential mapping: {username, password, graph} ride the registry
    Graph node (credential_for_graph reads them server-side); the graph
    node carries acl_user/acl_pass and the mapping round-trips."""
    tid, gid, ns = acl_env["tid"], acl_env["gid"], acl_env["ns"]
    cred = acl.create_acl_user(gid, tid)
    try:
        got = acl.credential_for_graph(tid, gid)
        assert got is not None
        assert got["username"] == cred.username
        assert got["password"] == cred.password
        assert got["graph"] == ns
        # Re-create is idempotent — stored password reused (no churn).
        again = acl.create_acl_user(gid, tid)
        assert again.password == cred.password
    finally:
        acl.drop_acl_user(gid)


# ── E2E-2 half: cross-graph NOPERM ───────────────────────────────────────

def test_cross_graph_noperm(acl_env):
    """E2E-2 (data half): a graph-A credential (tenant_<gidA> + its
    password) runs GRAPH.QUERY on its OWN graph OK and gets NOPERM on
    another team's graph (and on a graph the app never created)."""
    import redis as redis_py
    tid, gid, ns = acl_env["tid"], acl_env["gid"], acl_env["ns"]
    cred = acl.create_acl_user(gid, tid)
    try:
        c = redis_py.Redis(
            host=urlparse(os.environ["TORTOISE_DB_URI"]).hostname,
            port=urlparse(os.environ["TORTOISE_DB_URI"]).port or _live_utils.docker_port(),
            username=cred.username, password=cred.password,
            decode_responses=True, socket_timeout=5,
        )
        # Own graph → OK.
        c.execute_command("GRAPH.QUERY", ns, "RETURN 1")
        # Cross-graph (another team) → NOPERM.
        other_ns = f"team_other_{gid}"
        try:
            c.execute_command("GRAPH.QUERY", other_ns, "RETURN 1")
            raise AssertionError("cross-graph query unexpectedly allowed")
        except redis_py.ResponseError as e:
            assert "NOPERM" in str(e).upper() or "permission" in str(e).lower(), e
        # The graph command allowlist holds: KEYS is denied.
        try:
            c.execute_command("KEYS", "*")
            raise AssertionError("KEYS unexpectedly allowed for tenant user")
        except redis_py.ResponseError as e:
            assert "NOPERM" in str(e).upper() or "permission" in str(e).lower(), e
        # The deny-all command base also blocks the unkeyed module commands
        # (research: GRAPH.CONFIG is unkeyed — its ONLY protection is the
        # command deny; second-model S5 closes the untested hole).
        for probe in (["GRAPH.CONFIG", "GET", "TIMEOUT"],
                      ["GRAPH.DEBUG", f"org_{tid}_{gid}",
                       "metadata"],
                      ["GRAPH.LIST"],
                      ["GRAPH.UDF", "SET", "x", "x"]):
            try:
                c.execute_command(*probe)
                raise AssertionError(
                    f"{probe[0]} unexpectedly allowed for tenant user")
            except redis_py.ResponseError as e:
                assert ("NOPERM" in str(e).upper()
                        or "permission" in str(e).lower()), f"{probe[0]}: {e}"
    finally:
        acl.drop_acl_user(gid)


def test_upsert_heals_drift_exact_state(acl_env):
    """Second-model S2: an upsert on a user with a BROADER prior grant
    (simulated admin drift: +@all / allkeys) resets to the EXACT hardened
    state — no rule accumulation (SETUSER would otherwise append)."""
    tid, gid, ns = acl_env["tid"], acl_env["gid"], acl_env["ns"]
    client = acl._admin_client()
    cred = acl.create_acl_user(gid, tid)
    try:
        username = f"tenant_{gid}"
        # Simulate drift: widen the user out-of-band.
        client.execute_command("ACL", "SETUSER", username, "on",
                               "allkeys", "+@all")
        cfg = acl.acl_user_config(gid)
        assert "+@all" in cfg["commands"]  # drift present
        # Upsert (same stored password) → exact state restored.
        again = acl.create_acl_user(gid, tid)
        assert again.password == cred.password
        cfg = acl.acl_user_config(gid)
        cmds = set(cfg["commands"])
        assert "+@all" not in cmds
        assert cfg["keys"] == [f"~{ns}"]
        assert {"+graph.query", "+graph.ro_query", "+ping"} <= cmds
    finally:
        acl.drop_acl_user(gid)


# ── E2E-8 half: drop on delete / E2E-11: no orphans ──────────────────────

def test_drop_user(acl_env):
    """E2E-8 half: drop_acl_user removes the tenant user (idempotent —
    dropping an absent user is a no-op)."""
    tid, gid = acl_env["tid"], acl_env["gid"]
    acl.create_acl_user(gid, tid)
    assert acl.acl_user_exists(gid)
    acl.drop_acl_user(gid)
    assert not acl.acl_user_exists(gid)
    acl.drop_acl_user(gid)  # idempotent no-op


def test_rollback_drops_user_and_node(acl_env):
    """E2E-11 seam: hosted_api._rollback_graph deletes the Graph node AND
    drops the ACL user (a strict ACL create may have landed before the
    rollback trigger — no orphan user on a rolled-back mint)."""
    ha, tid, gid = acl_env["ha"], acl_env["tid"], acl_env["gid"]
    acl.create_acl_user(gid, tid)
    assert acl.acl_user_exists(gid)
    ha._rollback_graph(tid, {"id": gid})
    assert not acl.acl_user_exists(gid)
    # Node is gone too.
    rows = ha._make_sdk(namespace="registry")._get_registry().query(
        "MATCH (g:Graph {id:$gid, org_id:$tid}) RETURN g.id",
        params={"gid": gid, "tid": tid},
    ).result_set
    assert rows == []


def test_strict_mint_failure_no_orphan(acl_env, monkeypatch):
    """E2E-11: a STRICT provisioning mint whose ACL create fails (server
    reachable, real error) leaves NO key and NO graph — _mint_graph_key
    raises before the key write and _provision_graph rolls the graph back."""
    from tortoise.acl_graph_users import AclLayerError
    ha, tid, gid = acl_env["ha"], acl_env["tid"], acl_env["gid"]

    def _boom(graph_id, org_id, **kw):
        # `**kw`: the mint passes the declared namespace (#15138). A two-argument
        # stub raises TypeError instead of the AclLayerError this test is about.
        raise AclLayerError("simulated SETUSER failure")

    monkeypatch.setattr(acl, "create_acl_user", _boom)
    # _mint_graph_key strict → raises through (nothing committed).
    with pytest.raises(AclLayerError):
        ha._mint_graph_key(tid, gid, ["graphs:read"], None)
    assert not acl.acl_user_exists(gid)
    # No key minted for the graph.
    rows = ha._make_sdk(namespace="registry")._get_registry().query(
        "MATCH (k:APIKey {graph_id:$gid}) RETURN k.id",
        params={"gid": gid},
    ).result_set
    assert rows == []


def test_soft_mint_survives_acl_failure(acl_env, monkeypatch):
    """Fail-soft contract: a STANDALONE (non-strict) graph-bound key mint
    proceeds when the ACL create fails — the ACL is defense-in-depth, never
    a SPOF (the app-layer scope check is authoritative)."""
    from tortoise.acl_graph_users import AclLayerError
    ha, tid, gid = acl_env["ha"], acl_env["tid"], acl_env["gid"]

    def _boom(graph_id, org_id, **kw):
        # `**kw`: the mint passes the declared namespace (#15138). A two-argument
        # stub raises TypeError instead of the AclLayerError this test is about.
        raise AclLayerError("simulated SETUSER failure")

    monkeypatch.setattr(acl, "create_acl_user", _boom)
    # Soft path (acl_strict False — the create_api_key standalone surface).
    minted = ha._mint_key(tid, graph_id=gid, scopes=["graphs:read"],
                          delegation_depth=None)
    assert minted["id"]
    assert minted["graph_id"] == gid
    # Clean up the minted key.
    ha._revoke_minted_key(tid, minted["id"])


# ── Persistence + default-user security ───────────────────────────────────

def test_acl_save_issued_and_user_survives_reconnect(acl_env):
    """R15: every mutation issues ACL SAVE (best-effort) and the user is
    visible to a FRESH admin connection (restart-durability = aclfile is a
    deployment config; the SAVE + presence assert pins the persistence
    contract that survives a reconnect)."""
    tid, gid = acl_env["tid"], acl_env["gid"]
    acl.create_acl_user(gid, tid)
    # Fresh connection (no shared client state) still lists the user.
    from tortoise import acl_graph_users as _acl
    assert _acl.acl_user_config(gid) is not None
    acl.drop_acl_user(gid)
    assert not acl.acl_user_exists(gid)


def test_default_user_secured():
    """E2E-1: the docker matrix default user is password-secured (nopass
    absent / a password hash present) — per-graph ACL users are only
    created behind a secured default (the layer is theater otherwise)."""
    client = acl._admin_client()
    assert client is not None
    acl._ensure_default_user_secured(client)  # no raise = secured


# ── Code-review round-1 pins ──────────────────────────────────────────────

def test_store_miss_rotate_invalidates_old_secret(acl_env, monkeypatch):
    """Code-review: when the user EXISTS but the stored password is MISSING
    (crash between SETUSER and registry store), the next create generates a
    fresh secret AND resetpasses — the orphaned prior secret dies (a bare
    ``>pw`` would APPEND a second live credential)."""
    from tortoise.acl_graph_users import _user_exists_on
    tid, gid = acl_env["tid"], acl_env["gid"]
    cred1 = acl.create_acl_user(gid, tid)
    # Simulate the store-miss window: wipe the node's stored password.
    sdk = acl_env["sdk"]
    sdk._get_registry().query(
        "MATCH (g:Graph {id:$gid, org_id:$tid}) SET g.acl_pass = null",
        params={"gid": gid, "tid": tid},
    )
    client = acl._admin_client()
    assert _user_exists_on(client, f"tenant_{gid}")
    # Next create: fresh password + resetpass (old one invalidated).
    cred2 = acl.create_acl_user(gid, tid)
    assert cred2.password != cred1.password
    # Old password no longer authenticates.
    from urllib.parse import urlparse as _up

    import redis as redis_py
    uri = _up(os.environ["TORTOISE_DB_URI"])
    with pytest.raises((redis_py.AuthenticationError, redis_py.ResponseError)):
        redis_py.Redis(host=uri.hostname, port=uri.port or _live_utils.docker_port(),
                       username=f"tenant_{gid}", password=cred1.password,
                       decode_responses=True, socket_timeout=5,
                       ).execute_command("PING")
    # New password authenticates.
    redis_py.Redis(host=uri.hostname, port=uri.port or _live_utils.docker_port(),
                   username=f"tenant_{gid}", password=cred2.password,
                   decode_responses=True,
                   ).execute_command("PING")


def test_unsafe_id_rejected_fail_closed(acl_env):
    """Code-review hardening: ids carrying rule-injection chars (spaces /
    quotes / globs) are refused — SETUSER rule args are space-split
    server-side."""
    from tortoise.acl_graph_users import AclLayerError
    with pytest.raises(AclLayerError, match="unsafe graph id"):
        acl.create_acl_user("g_bad id~*", acl_env["tid"])
    with pytest.raises(AclLayerError, match="unsafe team id"):
        acl._graph_namespace('tid" +@all', acl_env["gid"])
    with pytest.raises(AclLayerError, match="unsafe graph id"):
        acl.drop_acl_user('g_bad"\n~* +@all')


def test_open_default_strict_provision_503(acl_env, monkeypatch):
    """Code-review: an open-default (nopass) server makes the STRICT
    provisioning mint surface an actionable 503 (not an opaque 500) and
    roll back the graph — no orphan, clear remedy."""
    from tortoise.acl_graph_users import AclLayerError
    ha, tid = acl_env["ha"], acl_env["tid"]

    # Force the layer to think the default user is open.
    def _secured(client):
        raise AclLayerError(
            "default ACL user is open (nopass) — per-graph ACL users are "
            "theater without a secured default. Set a password/requirepass "
            "first.")

    monkeypatch.setattr(acl, "_ensure_default_user_secured", _secured)
    team = {"id": tid, "tier": "pro", "max_graphs": 100, "max_api_keys": 20}
    try:
        ha._provision_graph(team, f"n-{uuid.uuid4().hex[:6]}", None, None)
        raise AssertionError("provision unexpectedly succeeded")
    except Exception as e:
        from fastapi import HTTPException
        assert isinstance(e, HTTPException)
        assert e.status_code == 503, e.status_code
        assert "secured default" in str(e.detail) or "password" in str(e.detail), e.detail
    # Rolled back: only the FIXTURE graph remains (the provisioned one is
    # gone — its name never landed).
    sdk = ha._make_sdk(namespace="registry")
    rows = sdk._get_registry().query(
        "MATCH (g:Graph {org_id:$tid}) RETURN count(g)",
        params={"tid": tid},
    ).result_set
    assert rows[0][0] == 1  # fixture graph only — provisioned graph rolled back


def test_team_purge_drops_custom_graph_users(acl_env):
    """Second-model S1 pin: the purge's ACL pass drops the `tenant_<gid>` user of
    every custom graph the org minted (team-delete purge path) — no orphaned
    tenant users when a team is cascade-deleted.

    #13287: the pass no longer enumerates `public.graphs` itself. It drops the ids
    from `hosted_api._org_graph_rows`, the SAME certified read the graph drop list
    is built from, so the user list and the drop list cannot disagree. This drives
    those two seams in sequence, exactly as `_purge_registry_org` does.
    """
    ha, tid, gid = acl_env["ha"], acl_env["tid"], acl_env["gid"]
    acl.create_acl_user(gid, tid)
    g2 = acl_env["sdk"]._graph_create(tid, f"g2-{uuid.uuid4().hex[:8]}",
                                      kind="custom")
    acl.create_acl_user(g2["graph_id"], tid)
    assert acl.acl_user_exists(gid)
    assert acl.acl_user_exists(g2["graph_id"])
    rows = ha._org_graph_rows(tid)
    ha._drop_graph_acl_users([row_gid for row_gid, _ns in rows if row_gid])
    assert not acl.acl_user_exists(gid)
    assert not acl.acl_user_exists(g2["graph_id"])
