"""HTTP-layer tests for POST /v1/session/key — E1 (#518 chicken-and-egg fix).

Issue #748 (P1): E1 had ZERO HTTP-layer coverage — test_session_key.py only
creates APIKey nodes via raw Cypher and checks schema fields. test_auth_flip.py
covers the Supabase control-plane path (FakeControlPlane); this file covers the
REGISTRY (selfhost) path — the default embedded mode — branch-for-branch from
the audit:

- 200 mint: bootstrap (24h expiry, cap-exempt, 3-active backstop) vs recovery
  (persistent, counts against max_api_keys)
- 403 no-membership / no membership in team
- 400 multi-team without org_id
- 429 bootstrap backstop (3 active) — expired keys don't count (#742)
- 402 recovery-at-cap with NO revocable other key
- recovery-at-cap auto-revokes the OLDEST OTHER key (#750.10 — never the
  caller's own key)
- 422 bad purpose
- mint → Bearer round-trip through get_current_org (registry lookup path)

Fixture mirrors tests/test_hosted_api.py (dependency override + temp
FalkorDBLite DB via TortoiseSDK.__init__ patch).
"""
from __future__ import annotations

import os
import tempfile
from datetime import datetime, timedelta, timezone

os.environ.setdefault("TORTOISE_SECRET_PEPPER", "test-static-pepper")
os.environ.setdefault("RATE_LIMIT_DISABLED", "1")

import pytest
from fastapi.testclient import TestClient

from tests._http_fixtures import patched_tortoise_sdk
from tests._verdict import verdict_async_client, verdict_client
from tortoise.auth import hash_api_key, verify_api_key  # noqa: F401
from tortoise.hosted_api import app, get_current_user
from tortoise.sdk import TortoiseSDK

# #1719 (Task 3): org_memberships.user_id is a uuid column — real JWT
# subjects are UUIDs; non-UUID user_id literals are prod-impossible.
# Session-key api_keys.created_by mirrors the minting user's UUID (the
# cap/backstop logic compares it to the JWT subject); anon/reg identity
# values would stay TEXT, but none appear here.
_U1 = "9f2c1a40-0000-4a00-8000-000000000001"
_U2 = "9f2c1a40-0000-4a00-8000-000000000002"


# ── Fixtures ─────────────────────────────────────────────────────────────────


@pytest.fixture
def client():
    """TestClient with get_current_user (session JWT) overridden + temp DB.

    All SDK instances inside hosted_api resolve against the same temp
    FalkorDBLite DB; the registry namespace (registry_control_plane graph) is
    where Membership/Team/APIKey nodes live for the selfhost mint path.
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = os.path.join(tmpdir, "test.db")
        app.dependency_overrides[get_current_user] = lambda: {
            "user_id": _U1,
            "email": "owner@example.com",
        }
        # #2127: shared helper (tests._http_fixtures.patched_tortoise_sdk) —
        # patch __init__ → temp DB + #1950 TORTOISE_DB_PATH pin + close-then-
        # clear at enter; pop-pin → restore __init__ → deterministic anchor
        # close → clear overrides at exit (replaces the local
        # _patch/_restore_tortoise_sdk_init copies). The _REG_SDKS hold +
        # close stay here (direct SDK constructions, not keepalive anchors).
        with patched_tortoise_sdk(db_path):
            try:
                with verdict_client(app) as tc:
                    yield tc
            finally:
                while _REG_SDKS:
                    try:  # noqa: SIM105
                        _REG_SDKS.pop().close()
                    except Exception:
                        pass


# ── Registry seeding helpers ─────────────────────────────────────────────────


@pytest.fixture
def reg():
    """Registry graph handle (same temp DB via the patched __init__).

    Holds the SDK in _REG_SDKS so close-on-GC (#1475) does not shut the
    shared temp server down before the test uses the handle (#1588).
    """
    sdk = TortoiseSDK(namespace="registry")
    _REG_SDKS.append(sdk)
    return sdk._get_registry()


# #1588: hold registry SDKs alive — the `reg` fixture returns
# _get_registry() but the SDK goes out of scope; with #1475 close-on-GC
# the server is shut down before the test uses the handle (redis.socket
# ConnectionError flake). Keep the SDK referenced for the test duration
# (same pattern as test_invites_http.py #1556).
_REG_SDKS: list = []


def _seed_team(reg, org_id: str, tier: str = "free"):
    reg.query(
        "CREATE (t:Team {id:$id, name:$id, tier:$tier})",
        params={"id": org_id, "tier": tier},
    )


def _seed_membership(reg, org_id: str, user_id: str, role: str,
                     status: str = "active"):
    reg.query(
        "CREATE (m:Membership {user_id:$uid, org_id:$tid, role:$role, "
        "status:$status, created_at:'2026-08-01T00:00:00+00:00'})",
        params={"uid": user_id, "tid": org_id, "role": role, "status": status},
    )


def _seed_api_key(reg, org_id: str, key_id: str, *, created_by: str,
                  created_via: str, created_at: str,
                  revoked_at: str | None = None,
                  expires_at: str | None = None,
                  key_prefix: str = "tt_x",
                  last_used_at: str | None = None):
    reg.query(
        "CREATE (k:APIKey {id:$id, org_id:$tid, key_hash:'h', key_prefix:$kp, "
        "created_by:$cb, created_at:$ca, revoked_at:$ra, expires_at:$ea, "
        "created_via:$cv, last_used_at:$lua})",
        params={"id": key_id, "tid": org_id, "cb": created_by, "ca": created_at,
                "ra": revoked_at, "ea": expires_at, "cv": created_via,
                "kp": key_prefix, "lua": last_used_at},
    )


def _count_active_keys(reg, org_id: str) -> int:
    rows = reg.query(
        "MATCH (k:APIKey {org_id:$tid}) WHERE k.revoked_at IS NULL RETURN count(k)",
        params={"tid": org_id},
    ).result_set
    return int(rows[0][0])


def _count_persistent_keys(reg, org_id: str) -> int:
    """Non-revoked keys that COUNT against max_api_keys (bootstrap-excluded
    — mirrors the mint's count predicate)."""
    rows = reg.query(
        "MATCH (k:APIKey {org_id:$tid}) WHERE k.revoked_at IS NULL "
        "AND (k.created_via IS NULL OR k.created_via <> 'bootstrap') RETURN count(k)",
        params={"tid": org_id},
    ).result_set
    return int(rows[0][0])


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()  # noqa: UP017


def _hours_ago(n: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(hours=n)).isoformat()  # noqa: UP017


def _hours_ahead(n: float) -> str:
    return (datetime.now(timezone.utc) + timedelta(hours=n)).isoformat()  # noqa: UP017


# ═══════════════════════════════════════════════════════════════════════════════
# E1 — POST /v1/session/key (registry/selfhost path)
# ═══════════════════════════════════════════════════════════════════════════════


class TestBootstrapMint:
    """Bootstrap purpose: 24h ephemeral, cap-exempt, 3-active backstop."""

    def test_happy_path_returns_key_and_stores_hash(self, client, reg):
        _seed_team(reg, "team-a")
        _seed_membership(reg, "team-a", _U1, "owner")
        r = client.post("/v1/session/key", json={"purpose": "bootstrap"})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["purpose"] == "bootstrap"
        assert body["org_id"] == "team-a"
        assert body["expires_at"] is not None
        assert body["key"].startswith("tt_")
        assert body["key_prefix"] == body["key"][:10]

        # Registry stores hash only — never the plaintext key
        rows = reg.query(
            "MATCH (k:APIKey {org_id:'team-a'}) RETURN k.key_hash, "
            "k.key_prefix, k.created_via, k.created_by",
        ).result_set
        assert len(rows) == 1
        stored_hash, prefix, created_via, created_by = rows[0]
        assert verify_api_key(body["key"], stored_hash)
        assert prefix == body["key"][:10]
        assert created_via == "bootstrap"
        assert created_by == _U1

    def test_bootstrap_expiry_is_24h(self, client, reg):
        _seed_team(reg, "team-a")
        _seed_membership(reg, "team-a", _U1, "owner")
        r = client.post("/v1/session/key", json={"purpose": "bootstrap"})
        assert r.status_code == 200
        expires = datetime.fromisoformat(r.json()["expires_at"])
        delta = expires - datetime.now(timezone.utc)  # noqa: UP017
        # 24h ± small clock skew between the mint's `now` and ours
        assert timedelta(hours=23, minutes=55) < delta <= timedelta(hours=24, minutes=1)

    def test_default_purpose_is_bootstrap(self, client, reg):
        _seed_team(reg, "team-a")
        _seed_membership(reg, "team-a", _U1, "owner")
        r = client.post("/v1/session/key", json={})
        assert r.status_code == 200, r.text
        assert r.json()["purpose"] == "bootstrap"
        assert r.json()["expires_at"] is not None

    def test_three_active_bootstrap_429(self, client, reg):
        """3-active backstop: the 4th bootstrap mint is rejected."""
        _seed_team(reg, "team-a")
        _seed_membership(reg, "team-a", _U1, "owner")
        for i in range(3):
            _seed_api_key(reg, "team-a", f"boot-{i}", created_by=_U1,
                          created_via="bootstrap",
                          created_at=_hours_ago(1), expires_at=_hours_ahead(1))
        r = client.post("/v1/session/key", json={"purpose": "bootstrap"})
        assert r.status_code == 429
        assert "session keys" in r.json()["detail"]

    def test_expired_bootstrap_keys_do_not_count(self, client, reg):
        """#742: expired bootstrap keys neither authenticate nor count
        against the 3-active backstop."""
        _seed_team(reg, "team-a")
        _seed_membership(reg, "team-a", _U1, "owner")
        for i in range(3):
            _seed_api_key(reg, "team-a", f"boot-exp-{i}", created_by=_U1,
                          created_via="bootstrap",
                          created_at=_hours_ago(48), expires_at=_hours_ago(1))
        r = client.post("/v1/session/key", json={"purpose": "bootstrap"})
        assert r.status_code == 200, r.text  # expired → cap slot free

    def test_bootstrap_is_cap_exempt_for_recovery_cap(self, client, reg):
        """R13: bootstrap keys do NOT count against max_api_keys — a recovery
        mint still succeeds with 2 active bootstrap keys on free tier."""
        _seed_team(reg, "team-a")
        _seed_membership(reg, "team-a", _U1, "owner")
        for i in range(2):  # free tier max_api_keys == 2
            _seed_api_key(reg, "team-a", f"boot-{i}", created_by=_U1,
                          created_via="bootstrap",
                          created_at=_hours_ago(1), expires_at=_hours_ahead(1))
        r = client.post("/v1/session/key", json={"purpose": "recovery"})
        assert r.status_code == 200, r.text
        assert r.json()["expires_at"] is None


class TestRecoveryMint:
    """Recovery purpose: persistent, revocable, capped at max_api_keys."""

    def test_recovery_key_is_persistent(self, client, reg):
        _seed_team(reg, "team-a")
        _seed_membership(reg, "team-a", _U1, "owner")
        r = client.post("/v1/session/key", json={"purpose": "recovery"})
        assert r.status_code == 200, r.text
        assert r.json()["expires_at"] is None
        rows = reg.query(
            "MATCH (k:APIKey {org_id:'team-a'}) RETURN k.created_via",
        ).result_set
        assert rows[0][0] == "recovery"

    def test_at_cap_auto_revokes_oldest_other(self, client, reg):
        """Free tier max_api_keys=2: minting a 3rd recovery key revokes the
        OLDEST OTHER user's key (#750.10 — never the caller's own)."""
        _seed_team(reg, "team-a")
        _seed_membership(reg, "team-a", _U1, "owner")
        _seed_api_key(reg, "team-a", "other-old", created_by=_U2,
                      created_via="recovery", created_at=_hours_ago(10))
        _seed_api_key(reg, "team-a", "other-new", created_by=_U2,
                      created_via="recovery", created_at=_hours_ago(1))
        assert _count_active_keys(reg, "team-a") == 2
        r = client.post("/v1/session/key", json={"purpose": "recovery"})
        assert r.status_code == 200, r.text
        rows = reg.query(
            "MATCH (k:APIKey) WHERE k.id IN ['other-old','other-new'] "
            "RETURN k.id, k.revoked_at",
        ).result_set
        by_id = {rid: revoked for rid, revoked in rows}
        assert by_id["other-old"] is not None   # oldest other revoked
        assert by_id["other-new"] is None       # newest other survives
        assert _count_active_keys(reg, "team-a") == 2  # revoke + mint = 2

    def test_lost_revoke_claim_never_resurrects_a_concurrently_revoked_victim(
            self, client, reg, monkeypatch):
        """#1879 P2: the registry lane's at-cap revoke is a CLAIM and the
        compensation is gated on it.

        Reachable interleave: a non-lock-holding writer (rotate's claim-revoke)
        revokes the SAME oldest-other victim between our SELECT and our SET, and
        a concurrent ADD consumes the freed slot so the fail-closed re-check
        still reads cap. Under the pre-fix UNCONDITIONAL revoke, our SET
        OVERWRITES the other writer's timestamp with `$now`; the compensation
        CAS (`WHERE k.revoked_at = $now`) then matches and sets NULL — UNDOING
        their deliberate revoke. With the claim the WHERE matches nothing,
        `claimed_revoke` is False, and no compensation runs.
        """
        tid = "team-a"
        _seed_team(reg, tid)
        _seed_membership(reg, tid, _U1, "owner")
        # free tier max_api_keys == 2 — two OTHER live keys fill the cap.
        _seed_api_key(reg, tid, "other-old", created_by=_U2,
                      created_via="recovery", created_at=_hours_ago(10))
        _seed_api_key(reg, tid, "other-new", created_by=_U2,
                      created_via="recovery", created_at=_hours_ago(1))
        assert _count_active_keys(reg, tid) == 2

        other_now = "2026-08-01T00:00:00+00:00"
        injected = {"done": False}
        # The production mint builds its OWN registry handle, so patching the
        # test's instance would not be seen — patch the shared graph CLASS
        # (both handles are instances of it). The spy injects only on the
        # revoke of `other-old`, so every other query passes through untouched.
        graph_cls = type(reg)
        orig_query = graph_cls.query

        def _spy(self, cypher, params=None, **kwargs):
            p = params or {}
            if (not injected["done"] and "SET k.revoked_at" in cypher
                    and p.get("id") == "other-old"):
                injected["done"] = True
                # the concurrent writer's revoke lands FIRST, with ITS stamp…
                orig_query(self,
                           "MATCH (k:APIKey {id:$id}) SET k.revoked_at = $r",
                           params={"id": "other-old", "r": other_now})
                # …and a concurrent ADD consumes the slot it freed, so our
                # fail-closed re-check still sees the org at cap.
                _seed_api_key(reg, tid, "concurrent-add", created_by=_U2,
                              created_via="recovery", created_at=_hours_ago(0.5))
            return (orig_query(self, cypher, params=params, **kwargs)
                    if params is not None else orig_query(self, cypher, **kwargs))

        monkeypatch.setattr(graph_cls, "query", _spy)
        r = client.post("/v1/session/key", json={"purpose": "recovery"})
        assert r.status_code == 402, r.text

        assert r.json()["detail"]["billing_url"] == "https://app.premiselabs.co/#/billing"
        assert injected["done"], "the spy never saw the at-cap revoke"
        rows = orig_query(
            reg,
            "MATCH (k:APIKey {id:'other-old'}) RETURN k.revoked_at",
        ).result_set
        assert rows[0][0] is not None, (
            "the revoke compensation RESURRECTED a row another writer "
            "deliberately revoked — a lost claim wrote nothing, so there is "
            "nothing to restore")

    def test_at_cap_keeps_own_keys_and_402s_when_nothing_else_to_revoke(
            self, client, reg):
        """#750.10 + #1828 fail-closed: recovery never dead-ends by killing
        the user's own PERSISTENT key — when ALL active cap-counting keys are
        the caller's own PROVISIONED keys (deliberate user-created keys via
        create_api_key — #1830: NOT rotation candidates; own RECOVERY keys
        ARE, since they are system-minted fallback credentials), the mint
        402s."""
        _seed_team(reg, "team-a")
        _seed_membership(reg, "team-a", _U1, "owner")
        _seed_api_key(reg, "team-a", "own-1", created_by=_U1,
                      created_via="provisioned", created_at=_hours_ago(10))
        _seed_api_key(reg, "team-a", "own-2", created_by=_U1,
                      created_via="provisioned", created_at=_hours_ago(1))
        r = client.post("/v1/session/key", json={"purpose": "recovery"})
        assert r.status_code == 402
        # #4614: the refusal is a STRUCTURED detail (a dict), not a bare string.
        detail = r.json()["detail"]
        assert detail["code"] == "quota_exceeded", detail
        assert "Key limit reached" in detail["message"], detail
        # Own keys untouched
        rows = reg.query(
            "MATCH (k:APIKey) WHERE k.id IN ['own-1','own-2'] RETURN k.revoked_at",
        ).result_set
        assert all(revoked is None for (revoked,) in rows)

    def test_at_cap_rotates_own_oldest_bootstrap_key(self, client, reg):
        """#1828 + review P2-1: at max_api_keys with only OWN keys and NO
        own recovery key to rotate (#1830 makes recovery the tier-2
        candidate — this test isolates the tier-3 bootstrap fallback by
        seeding PROVISIONED fillers), the recovery fallback rotates the
        user's own OLDEST bootstrap key (24h ephemeral — safe to rotate;
        EXPIRED ones included, review P3) then RE-CHECKS the persistent
        count — a rotated modern bootstrap was never in the count, so the
        mint fails CLOSED (402) instead of minting cap+1 persistent keys
        (the old overshoot grew persistent keys unboundedly per login).
        Persistent user-minted keys stay untouched (#750.10); the rotated
        ephemeral frees bootstrap headroom for the next login."""
        _seed_team(reg, "team-a")
        _seed_membership(reg, "team-a", _U1, "owner")
        # 2 own PERSISTENT PROVISIONED keys (deliberate user keys — never
        # rotation candidates, #750.10) fill the free-tier cap (2)...
        _seed_api_key(reg, "team-a", "own-prov-1", created_by=_U1,
                      created_via="provisioned", created_at=_hours_ago(10))
        _seed_api_key(reg, "team-a", "own-prov-2", created_by=_U1,
                      created_via="provisioned", created_at=_hours_ago(1))
        # ...and 2 own 24h bootstrap keys are rotatable (oldest first; the
        # OLDEST is already EXPIRED — P3: expiry is no longer a barrier).
        _seed_api_key(reg, "team-a", "own-boot-1", created_by=_U1,
                      created_via="bootstrap", created_at=_hours_ago(8),
                      expires_at=_hours_ago(1))
        _seed_api_key(reg, "team-a", "own-boot-2", created_by=_U1,
                      created_via="bootstrap", created_at=_hours_ago(2),
                      expires_at=_hours_ahead(1))
        r = client.post("/v1/session/key", json={"purpose": "recovery"})
        # P2-1: fail-closed — the rotation freed NO persistent slot (modern
        # bootstraps never count), so the re-check 402s (no cap+1 overshoot).
        assert r.status_code == 402, r.text
        detail = r.json()["detail"]
        assert detail["code"] == "quota_exceeded", detail
        assert "Key limit reached" in detail["message"], detail
        rows = reg.query(
            "MATCH (k:APIKey) WHERE k.id IN ['own-boot-1','own-boot-2'] "
            "RETURN k.id, k.revoked_at",
        ).result_set
        by_id = {rid: revoked for rid, revoked in rows}
        assert by_id["own-boot-1"] is not None  # oldest own bootstrap rotated
        assert by_id["own-boot-2"] is None      # newest own bootstrap survives
        # Persistent keys untouched (#750.10) + count never exceeds the cap
        rows = reg.query(
            "MATCH (k:APIKey) WHERE k.id IN ['own-prov-1','own-prov-2'] "
            "RETURN k.revoked_at",
        ).result_set
        assert all(revoked is None for (revoked,) in rows)
        assert _count_persistent_keys(reg, "team-a") <= 2

    def test_at_cap_rotates_own_oldest_recovery_key(self, client, reg):
        """#1830: at max_api_keys with only OWN persistent keys, the
        recovery fallback now rotates the user's own OLDEST recovery key
        (tier 2 — recovery keys are SYSTEM-MINTED fallback credentials, not
        deliberate user-created keys (those are created_via='provisioned'),
        so rotating one at cap is the escape-hatch semantics). A recovery key
        COUNTS against max_api_keys, so the rotation frees a REAL slot: the
        re-check passes and the mint lands at exactly the cap (never cap+1)
        with rotated=True. Own PROVISIONED keys are never rotation
        candidates (#750.10) and stay untouched."""
        _seed_team(reg, "team-a")
        _seed_membership(reg, "team-a", _U1, "owner")
        # cap=2: two own RECOVERY keys fill the cap (the #1830 deadlock)…
        _seed_api_key(reg, "team-a", "own-rec-1", created_by=_U1,
                      created_via="recovery", created_at=_hours_ago(10))
        _seed_api_key(reg, "team-a", "own-rec-2", created_by=_U1,
                      created_via="recovery", created_at=_hours_ago(1))
        # …plus an own PROVISIONED key (a deliberate user-created key the
        # user already revoked) — it must stay untouched: provisioned keys
        # are NOT rotation candidates, and the recovery rotation alone frees
        # the needed slot.
        _seed_api_key(reg, "team-a", "own-prov-1", created_by=_U1,
                      created_via="provisioned", created_at=_hours_ago(5),
                      revoked_at=_hours_ago(2))
        assert _count_persistent_keys(reg, "team-a") == 2
        r = client.post("/v1/session/key", json={"purpose": "recovery"})
        assert r.status_code == 200, r.text
        assert r.json()["expires_at"] is None  # recovery mint, not bootstrap
        assert r.json()["rotated"] is True     # rotation signal → UI banner
        rows = reg.query(
            "MATCH (k:APIKey) WHERE k.id IN ['own-rec-1','own-rec-2','own-prov-1'] "
            "RETURN k.id, k.revoked_at",
        ).result_set
        by_id = {rid: revoked for rid, revoked in rows}
        assert by_id["own-rec-1"] is not None   # oldest own recovery rotated
        assert by_id["own-rec-2"] is None       # newest own recovery survives
        # provisioned key untouched — its original revoke timestamp stands
        assert by_id["own-prov-1"] is not None
        assert _count_persistent_keys(reg, "team-a") <= 2  # revoke+mint = cap
        # #1854: the mint response names the rotated key for the UI banner
        assert r.json()["rotated_key_prefix"] == "tt_x"

    def test_at_cap_rotates_never_used_own_recovery_over_recently_used(
            self, client, reg):
        """#1854: own_recovery rotation is last_used_at-aware — a recovery
        key that was NEVER used (last_used_at NULL) is rotated BEFORE a
        recently-used one, even when the never-used key was created LATER.
        Pre-#1854 the OLDEST-created key won on every mint — killing a live
        persistent credential agents/other devices use. The mint response
        also names the rotated key (rotated_key_prefix) so the dashboard
        banner can point at it."""
        _seed_team(reg, "team-a")
        _seed_membership(reg, "team-a", _U1, "owner")
        # cap=2: two own RECOVERY keys fill the cap. own-rec-old is the
        # OLDEST-created but was USED 1h ago (a live credential);
        # own-rec-new was created 1h ago but NEVER used (last_used_at NULL).
        _seed_api_key(reg, "team-a", "own-rec-old", created_by=_U1,
                      created_via="recovery", created_at=_hours_ago(10),
                      key_prefix="tt_oldrec1", last_used_at=_hours_ago(1))
        _seed_api_key(reg, "team-a", "own-rec-new", created_by=_U1,
                      created_via="recovery", created_at=_hours_ago(1),
                      key_prefix="tt_newrec1")
        r = client.post("/v1/session/key", json={"purpose": "recovery"})
        assert r.status_code == 200, r.text
        assert r.json()["rotated"] is True
        # the NEVER-USED key is rotated, not the oldest-created one
        assert r.json()["rotated_key_prefix"] == "tt_newrec1"
        rows = reg.query(
            "MATCH (k:APIKey) WHERE k.id IN ['own-rec-old','own-rec-new'] "
            "RETURN k.id, k.revoked_at",
        ).result_set
        by_id = {rid: revoked for rid, revoked in rows}
        assert by_id["own-rec-old"] is None      # recently-used live credential survives
        assert by_id["own-rec-new"] is not None  # never-used key rotated
        assert _count_persistent_keys(reg, "team-a") <= 2  # revoke+mint = cap

    def test_at_cap_rotates_least_recently_used_own_recovery(self, client, reg):
        """#1854: among USED own recovery keys, the least-recently-used is
        rotated (last_used_at ASC) — NOT the oldest-created. The LRU key
        (used 10h ago) wins over the older-created key that was used 1h ago."""
        _seed_team(reg, "team-a")
        _seed_membership(reg, "team-a", _U1, "owner")
        # cap=2: own-rec-older was created 10h ago but USED 1h ago (live);
        # own-rec-lru was created 1h ago but last USED 10h ago (idle).
        _seed_api_key(reg, "team-a", "own-rec-older", created_by=_U1,
                      created_via="recovery", created_at=_hours_ago(10),
                      key_prefix="tt_usedrec1", last_used_at=_hours_ago(1))
        _seed_api_key(reg, "team-a", "own-rec-lru", created_by=_U1,
                      created_via="recovery", created_at=_hours_ago(1),
                      key_prefix="tt_lrurec1", last_used_at=_hours_ago(10))
        r = client.post("/v1/session/key", json={"purpose": "recovery"})
        assert r.status_code == 200, r.text
        assert r.json()["rotated"] is True
        assert r.json()["rotated_key_prefix"] == "tt_lrurec1"  # LRU rotated
        rows = reg.query(
            "MATCH (k:APIKey) WHERE k.id IN ['own-rec-older','own-rec-lru'] "
            "RETURN k.id, k.revoked_at",
        ).result_set
        by_id = {rid: revoked for rid, revoked in rows}
        assert by_id["own-rec-older"] is None      # recently-used survives
        assert by_id["own-rec-lru"] is not None    # least-recently-used rotated
        assert _count_persistent_keys(reg, "team-a") <= 2

    def test_bootstrap_mint_reports_no_rotation(self, client, reg):
        """#1854: rotated_key_prefix is None when no rotation happened — the
        response field is always present, so clients can read it unguarded."""
        _seed_team(reg, "team-a")
        _seed_membership(reg, "team-a", _U1, "owner")
        r = client.post("/v1/session/key", json={"purpose": "bootstrap"})
        assert r.status_code == 200, r.text
        assert r.json()["rotated"] is False
        assert r.json()["rotated_key_prefix"] is None

    def test_at_cap_recovery_rotation_prefers_own_recovery_over_bootstrap(
            self, client, reg):
        """#1830 core: the tier-2 own-RECOVERY candidate beats the tier-3
        own-bootstrap — the exact deadlock scenario (own recovery keys + own
        bootstraps coexist, no legacy, no other-user key). Rotating the
        recovery key frees a REAL persistent slot so the re-check passes:
        200, rotated=True, the OLDEST recovery key revoked, the bootstrap
        survives. (A regression swapping tiers 2/3 would re-introduce the
        402 deadlock — the rotated bootstrap would free no persistent slot.)"""
        _seed_team(reg, "team-a")
        _seed_membership(reg, "team-a", _U1, "owner")
        # cap=2: two own RECOVERY keys fill the cap (the #1830 deadlock)...
        _seed_api_key(reg, "team-a", "own-rec-1", created_by=_U1,
                      created_via="recovery", created_at=_hours_ago(10))
        _seed_api_key(reg, "team-a", "own-rec-2", created_by=_U1,
                      created_via="recovery", created_at=_hours_ago(1))
        # ...plus an own bootstrap (24h ephemeral — rotating it would NOT
        # free a persistent slot; recovery must win the rotation order).
        _seed_api_key(reg, "team-a", "own-boot-1", created_by=_U1,
                      created_via="bootstrap", created_at=_hours_ago(5),
                      expires_at=_hours_ahead(1))
        r = client.post("/v1/session/key", json={"purpose": "recovery"})
        assert r.status_code == 200, r.text
        assert r.json()["rotated"] is True  # recovery rotation → UI banner
        rows = reg.query(
            "MATCH (k:APIKey) WHERE k.id IN ['own-rec-1','own-rec-2','own-boot-1'] "
            "RETURN k.id, k.revoked_at",
        ).result_set
        by_id = {rid: revoked for rid, revoked in rows}
        assert by_id["own-rec-1"] is not None  # oldest own recovery rotated
        assert by_id["own-rec-2"] is None      # newest own recovery survives
        assert by_id["own-boot-1"] is None     # own bootstrap survives (tier 3)
        assert _count_persistent_keys(reg, "team-a") <= 2

    def test_at_cap_rotates_legacy_unowned_key_when_it_frees_a_slot(
            self, client, reg):
        """#1828 review P3-4 + P2-1: a LEGACY team-scoped unowned key
        (created_by IS NULL — a pre-created_by session credential by
        construction) COUNTS against max_api_keys, so rotating it frees a
        REAL slot: the re-check passes and the mint lands at exactly the cap
        (never cap+1). Legacy is preferred over own modern bootstraps."""
        _seed_team(reg, "team-a")
        _seed_membership(reg, "team-a", _U1, "owner")
        # cap=2: one own persistent key + one LEGACY unowned key (counted) —
        # no OTHER-user key to auto-revoke (#750.10), so the fallback runs.
        _seed_api_key(reg, "team-a", "own-rec-1", created_by=_U1,
                      created_via="recovery", created_at=_hours_ago(10))
        _seed_api_key(reg, "team-a", "legacy-1", created_by=None,
                      created_via=None, created_at=_hours_ago(6))
        # a newer own bootstrap exists — legacy must win (frees a slot)
        _seed_api_key(reg, "team-a", "own-boot-1", created_by=_U1,
                      created_via="bootstrap", created_at=_hours_ago(2),
                      expires_at=_hours_ahead(1))
        assert _count_persistent_keys(reg, "team-a") == 2
        r = client.post("/v1/session/key", json={"purpose": "recovery"})
        assert r.status_code == 200, r.text
        assert r.json()["expires_at"] is None  # recovery mint, not bootstrap
        assert r.json()["rotated"] is True     # rotation signal → UI banner
        rows = reg.query(
            "MATCH (k:APIKey) WHERE k.id IN ['legacy-1','own-boot-1','own-rec-1'] "
            "RETURN k.id, k.revoked_at",
        ).result_set
        by_id = {rid: revoked for rid, revoked in rows}
        assert by_id["legacy-1"] is not None   # legacy rotated (frees a slot)
        assert by_id["own-boot-1"] is None     # own bootstrap survives
        assert by_id["own-rec-1"] is None      # own persistent untouched
        assert _count_persistent_keys(reg, "team-a") <= 2  # revoke+mint = cap

    def test_revoked_tombstones_do_not_block_recovery_mint(self, client, reg):
        """#2481 (session-key recovery lane, REGISTRY): revoked keys are
        audit tombstones — they never count toward max_api_keys. A team
        whose every prior durable key was revoked (active = 0) mints a
        recovery key immediately (no rotation, no 402) even with a tall
        tombstone stack; only a true ACTIVE overage can 402 (covered by the
        own-provisioned-key test above)."""
        _seed_team(reg, "team-a")
        _seed_membership(reg, "team-a", _U1, "owner")
        # a pile of revoked durables (recovery + provisioned tombstones) —
        # none may consume the cap slot
        for i in range(5):
            _seed_api_key(reg, "team-a", f"tomb-{i}", created_by=_U1,
                          created_via=("recovery" if i % 2 else "provisioned"),
                          created_at=_hours_ago(20 + i),
                          revoked_at=_hours_ago(2))
        assert _count_persistent_keys(reg, "team-a") == 0
        r = client.post("/v1/session/key", json={"purpose": "recovery"})
        assert r.status_code == 200, r.text
        assert r.json()["expires_at"] is None  # recovery mint, not bootstrap
        assert r.json()["rotated"] is False    # slot was free — no rotation
        assert _count_persistent_keys(reg, "team-a") == 1


class TestMintGuards:
    """Membership / org_id / purpose validation."""

    def test_no_membership_403(self, client, reg):
        r = client.post("/v1/session/key", json={"purpose": "bootstrap"})
        assert r.status_code == 403
        assert "No team membership" in r.json()["detail"]

    def test_no_membership_in_requested_team_403(self, client, reg):
        """Multi-membership + org_id pointing at a team the user is NOT in."""
        _seed_team(reg, "team-a")
        _seed_team(reg, "team-b")
        _seed_team(reg, "team-x")
        _seed_membership(reg, "team-a", _U1, "owner")
        _seed_membership(reg, "team-b", _U1, "member")
        r = client.post("/v1/session/key",
                        json={"purpose": "bootstrap", "org_id": "team-x"})
        assert r.status_code == 403
        assert "No membership in team" in r.json()["detail"]

    def test_multi_team_requires_org_id_400(self, client, reg):
        _seed_team(reg, "team-a")
        _seed_team(reg, "team-b")
        _seed_membership(reg, "team-a", _U1, "owner")
        _seed_membership(reg, "team-b", _U1, "member")
        r = client.post("/v1/session/key", json={"purpose": "bootstrap"})
        assert r.status_code == 400
        assert "org_id required" in r.json()["detail"]

    def test_multi_team_with_org_id_ok(self, client, reg):
        _seed_team(reg, "team-a")
        _seed_team(reg, "team-b")
        _seed_membership(reg, "team-a", _U1, "owner")
        _seed_membership(reg, "team-b", _U1, "member")
        r = client.post("/v1/session/key",
                        json={"purpose": "bootstrap", "org_id": "team-b"})
        assert r.status_code == 200, r.text
        assert r.json()["org_id"] == "team-b"

    def test_bad_purpose_422(self, client, reg):
        _seed_team(reg, "team-a")
        _seed_membership(reg, "team-a", _U1, "owner")
        r = client.post("/v1/session/key", json={"purpose": "enterprise"})
        assert r.status_code == 422
        assert "purpose" in r.json()["detail"]


class TestMintedKeyRoundTrip:
    """Mint → Bearer auth on a real endpoint (registry lookup path)."""

    def test_minted_bootstrap_key_authenticates_rest(self, client, reg):
        _seed_team(reg, "team-a")
        _seed_membership(reg, "team-a", _U1, "owner")
        r = client.post("/v1/session/key", json={"purpose": "bootstrap"})
        assert r.status_code == 200
        key = r.json()["key"]
        # Same app, real get_current_org (NOT overridden): the minted key
        # resolves via key_prefix + verify_api_key against the registry.
        r2 = client.get("/v1/team/keys", headers={"Authorization": f"Bearer {key}"})
        assert r2.status_code == 200, r2.text
        keys = r2.json()["keys"]
        assert any(k["key_prefix"] == key[:10] for k in keys)

    def test_minted_recovery_key_revoked_rejects(self, client, reg):
        _seed_team(reg, "team-a")
        _seed_membership(reg, "team-a", _U1, "owner")
        r = client.post("/v1/session/key", json={"purpose": "recovery"})
        assert r.status_code == 200
        key = r.json()["key"]
        # Revoke via registry, then the same key must 401
        reg.query(
            "MATCH (k:APIKey {key_prefix:$kp}) SET k.revoked_at = $now",
            params={"kp": key[:10], "now": _now_iso()},
        )
        r2 = client.get("/v1/team/keys", headers={"Authorization": f"Bearer {key}"})
        assert r2.status_code == 401

    def test_unauthenticated_mint_401(self, client):
        """No session override — the real get_current_user rejects the mint."""
        app.dependency_overrides.clear()
        r = client.post("/v1/session/key", json={"purpose": "bootstrap"})
        assert r.status_code == 401


# ── #1855: per-team mint lock — registry lane ───────────────────────────────

#: Bounded attempts for the mint-lock observation below. The mint runs on a
#: WORKER THREAD because that is the property under test (the lock must BLOCK
#: it), and that same thread boundary is a known hazard: an auth-path registry
#: read issued from a thread other than the one that built the keepalive anchor
#: can come back EMPTY (`_membership_role`'s own note — the "inline form passes
#: 4/4" one — records the measured `test_invites_http.py` instance of it), which
#: makes `_require_owner_admin` answer the POLICY-A 403 BEFORE the lock is ever
#: reached. A 403 therefore says NOTHING about the wrapping: it is INCONCLUSIVE
#: for this property, and reading it as "the mint proceeded" is how the required
#: `test (a)` shard reddened on a healthy tree (2026-10-20, `{'err':
#: HTTPException(status_code=403, detail='Requires owner or admin role in
#: team')}`). A refused attempt mints NOTHING, so retrying cannot disturb
#: `_count_active_keys`; and the loop still fails LOUDLY when every attempt is
#: inconclusive, naming the cause instead of mislabelling the outcome.
_MINT_LOCK_ATTEMPTS = 5


class TestSessionKeyMintConcurrency:
    """#1855 — the REGISTRY (selfhost) mint holds the same per-team lock as
    the Supabase lane (_org_mint_lock in hosted_api). The embedded store is
    single-process (no multi-worker story), so the lock is belt-and-braces
    that makes the serialization explicit. The load-bearing test is
    test_registry_mint_blocks_while_team_lock_held (fails if the with-lock
    wrapping is removed); the gather E2E is a regression guard for the cap
    invariant."""

    def test_registry_mint_blocks_while_team_lock_held(self, client, reg,
                                                       monkeypatch):
        """The REGISTRY mint wraps its critical section in the per-team lock:
        a mint for a team whose lock is HELD by the test blocks until the
        lock is released. Fails if the with-lock wrapping is ever removed."""
        import asyncio
        import threading

        import tortoise.hosted_api as ha
        from tortoise.hosted_api import _org_mint_lock

        async def _noop(*_a, **_k):
            return None

        tid = "team-a"
        _seed_team(reg, tid)
        _seed_membership(reg, tid, _U1, "owner")
        # post-insert side effects run OUTSIDE the lock and need a real
        # request object — no-op them (we drive the mint directly).
        monkeypatch.setattr(ha, "_async_audit", _noop)
        monkeypatch.setattr(ha, "_abuse_evaluate_keys", _noop)

        lock = _org_mint_lock(tid)

        inconclusive: list[dict] = []
        for attempt in range(1, _MINT_LOCK_ATTEMPTS + 1):
            done = threading.Event()
            outcome: dict = {}

            def _mint(done=done, outcome=outcome):  # bind per attempt (B023)
                try:
                    asyncio.run(ha.session_key({"purpose": "recovery"}, None,
                                               {"user_id": _U1}))
                    outcome["ok"] = True
                except Exception as e:
                    outcome["err"] = repr(e)
                done.set()

            blocked = False
            lock.acquire()
            # ⛔ The `try` opens IMMEDIATELY after the acquire — before
            # `threading.Thread(...)`/`t.start()`, which can raise
            # `RuntimeError: can't start new thread` on a loaded box. This is a
            # PROCESS-GLOBAL lock (`_ORG_MINT_LOCKS`), so ANY failure between
            # acquire and release leaves it held for the rest of the pytest
            # process and every later mint for this team blocks forever.
            # Measured 2026-10-19 (main run 39264762684 `test (a)`, plus
            # 39235544056/39254836130/39255746368 on `test (c)`): exactly that
            # deadlock was the whole 20m watchdog — a 23.5m job that owned
            # `ci_crit_med` on main. A failing assertion must not be able to
            # take the shard with it.
            try:
                t = threading.Thread(target=_mint, daemon=True)
                t.start()
                blocked = not done.wait(timeout=0.75)
            finally:
                lock.release()
            if not blocked:
                # Finished BEFORE the release, so it was never held up by the
                # lock. That is a failure ONLY if the mint actually completed —
                # a POLICY-A refusal proves nothing about the wrapping (see
                # `_MINT_LOCK_ATTEMPTS`) and is retried instead of misreported.
                assert outcome.get("ok") is not True, (
                    "the registry mint COMPLETED while the team lock was held — "
                    f"the with-lock wrapping is missing (attempt {attempt}): "
                    f"{outcome}")
                inconclusive.append(outcome)
                continue
            assert done.wait(timeout=10), "registry mint blocked forever after release"
            assert outcome.get("ok") is True, f"registry mint failed: {outcome}"
            assert _count_active_keys(reg, tid) == 1
            return
        pytest.fail(
            "the registry mint never BLOCKED on the held team lock in "
            f"{_MINT_LOCK_ATTEMPTS} attempts, and every attempt was refused "
            "BEFORE the lock — an EMPTY auth-path registry read (the "
            "thread-bound read in `_membership_role`), not a missing lock "
            f"wrapping: {inconclusive}")

    def test_held_team_lock_refuses_the_mint_instead_of_hanging(self, client,
                                                                reg,
                                                                monkeypatch):
        """A held team lock must FAIL CLOSED (503) within a BOUNDED wait.

        Mutation: revert `async with _org_mint_lock_bounded(tid)` to
        `with _org_mint_lock(tid)` (an unbounded `acquire()`) and this test
        hangs until its `--timeout` — because the wait it must never do is the
        wait that cost a CI shard 20 minutes.

        Why this is the load-bearing regression guard: the mint runs on an
        `async def` endpoint, so the thread that blocks on this lock is the
        EVENT LOOP. An unbounded acquire therefore converts one leaked/wedged
        lock owner into a total stall of the process, which is precisely how
        the 2026-10-19 shard died (stack dump: `hosted_api.py ... in_session_key`
        -> `with _org_mint_lock(tid)`, twice, in two different shards).
        """
        import asyncio

        from fastapi import HTTPException

        import tortoise.hosted_api as ha
        from tortoise.hosted_api import _ORG_MINT_LOCK_MESSAGE, _org_mint_lock

        async def _noop(*_a, **_k):
            return None

        tid = "team-a"
        _seed_team(reg, tid)
        _seed_membership(reg, tid, _U1, "owner")
        monkeypatch.setattr(ha, "_async_audit", _noop)
        monkeypatch.setattr(ha, "_abuse_evaluate_keys", _noop)
        # Shrink the production bound so the test spends milliseconds, not 10s.
        # The PROPERTY under test is "bounded, not unbounded"; the magnitude is
        # not the assertion. (This patches the module read that `asynccontextmanager`
        # makes at call time — a refactor to a default argument would disarm it,
        # and the test would then simply take 10s and still pass, so it fails
        # safe rather than silently inverting.)
        monkeypatch.setattr(ha, "_ORG_MINT_LOCK_TIMEOUT_S", 0.25)

        lock = _org_mint_lock(tid)
        lock.acquire()
        try:
            with pytest.raises(HTTPException) as exc:
                asyncio.run(ha.session_key({"purpose": "recovery"}, None,
                                           {"user_id": _U1}))
        finally:
            lock.release()
        # The DETAIL is asserted, not just the status: this route legitimately
        # returns OTHER 503s (control-plane unavailability, the session-auth
        # retry), so a bare status check would let any of them satisfy the
        # "the lock refused" claim.
        assert exc.value.status_code == 503, exc.value.detail
        assert exc.value.detail == _ORG_MINT_LOCK_MESSAGE, exc.value.detail
        # A retryable-busy refusal, not an outage (#3284's contract).
        assert (exc.value.headers or {}).get("Retry-After") == "5", \
            exc.value.headers
        # Fail-closed means NOTHING was minted: the refusal is the cap-safety
        # property, not merely an error response.
        assert _count_active_keys(reg, tid) == 0
        # And the lock is usable again once the holder lets go — the bound is
        # not a one-shot poison.
        asyncio.run(ha.session_key({"purpose": "recovery"}, None,
                                   {"user_id": _U1}))
        assert _count_active_keys(reg, tid) == 1

    def test_concurrent_recovery_mints_stay_at_cap(self, client, reg):
        """#1855 verification checklist (registry lane): two CONCURRENT
        recovery mints never overshoot max_api_keys (free = 2). Regression
        guard — an all-sync section serializes on one event loop regardless
        of the lock; this catches a future await entering the section."""
        import asyncio

        from tortoise.hosted_api import app

        tid = "team-a"
        _seed_team(reg, tid)
        _seed_membership(reg, tid, _U1, "owner")
        _seed_api_key(reg, tid, "k-other", created_by=_U2,
                      created_via="recovery", created_at=_hours_ago(48))

        async def _run():
            async with verdict_async_client(app,
                                          base_url="http://test") as ac:
                async def _mint(_i):
                    return await ac.post("/v1/session/key",
                                         json={"purpose": "recovery"})

                return await asyncio.gather(*(_mint(i) for i in range(2)))

        results = asyncio.run(_run())
        assert all(r.status_code == 200 for r in results), \
            [r.text for r in results]
        assert _count_persistent_keys(reg, tid) <= 2


class TestOthersBranchFailClosedRecheck1879:
    """#1879 — the REGISTRY `others` branch re-checks the cap count AFTER its
    revoke and refuses (402) when the revoke freed no COUNTED slot.

    Why the window exists: this lane's `_org_mint_lock` is per-PROCESS and the
    session mint is not the only key writer — `_mint_key`'s callers
    (create_api_key, the per-graph mint, rotate_api_key's create leg) take no
    `_org_mint_lock` (recorded residual). A concurrent ADD from any of them
    between the cap count and the revoke consumes the slot the revoke frees,
    so the count is still at the cap afterwards; inserting then overshoots
    max_api_keys. The rotation branch already re-checked (P2-1); this closes
    the same hole on the others branch.

    The test models that concurrent writer deterministically at the revoke
    seam (a real two-thread race here would be timing-dependent, and a
    sequential double-call would prove nothing). Mutation: delete the
    re-check → the mint returns 200 and the org ends at cap+1.

    ⛔ The PROBE cache is warmed explicitly before `_make_sdk` is patched, and
    `_StubSDK` is TOTAL (an unmodelled attribute delegates to a real registry
    SDK). The two are layered, not redundant: totality means a COLD cache cannot
    surface as an `AttributeError` that reads like a product bug, while the warm
    call means the request is served by a REAL anchor (the production shape)
    instead of a stub installed into a process-global cache. Cache warmth on
    entry is a startup-thread race — 31/31 pass on an idle box, this test red in
    CI `test (e)` run 42474716785 — so it must not decide what is measured.
    """

    def test_revoke_that_frees_no_slot_refuses_instead_of_overshooting(
            self, client, reg, monkeypatch):
        import tortoise.hosted_api as ha

        tid = "team-a"
        _seed_team(reg, tid)
        _seed_membership(reg, tid, _U1, "owner")
        # free tier max_api_keys=2: one OTHER live key (the revoke target)
        # plus the caller's own provisioned key (never a rotation candidate).
        _seed_api_key(reg, tid, "other-old", created_by=_U2,
                      created_via="recovery", created_at=_hours_ago(48))
        _seed_api_key(reg, tid, "own-provisioned", created_by=_U1,
                      created_via="provisioned", created_at=_hours_ago(1))
        assert _count_persistent_keys(reg, tid) == 2

        added: list[str] = []

        def _concurrent_add():
            _seed_api_key(reg, tid, "concurrent-add", created_by=_U2,
                          created_via="recovery", created_at=_hours_ago(0.5))
            added.append("concurrent-add")

        class _Spy:
            def __init__(self, inner):
                self._inner = inner

            def __getattr__(self, name):
                return getattr(self._inner, name)

            def query(self, cypher, **kw):
                if "SET k.revoked_at" in cypher and not added:
                    # the non-lock-holding writer consumes the slot this
                    # revoke is about to free
                    _concurrent_add()
                return self._inner.query(cypher, **kw)

        spy = _Spy(reg)

        orig_make_sdk = ha._make_sdk

        class _StubSDK:
            """The REGISTRY SDK surrogate: the spy for the registry, a real SDK for anything else.

            ⛔ A one-method stub is a trap: `_make_sdk(namespace="registry")` returns this
            object, and ANY other attribute the endpoint reaches on it (`_get_proj`, on a
            code path that only some ambient states take) becomes an `AttributeError` that
            reads like a product bug. That is exactly how this test went red in a CI shard
            while passing in isolation (#11510 `test (e)`), so every unmodelled attribute
            delegates to a REAL registry SDK instead of missing.
            """

            def _get_registry(self):
                return spy

            def __getattr__(self, name):
                return getattr(orig_make_sdk(namespace="registry"), name)

        def _make_sdk_spy(*a, **kw):
            ns = kw.get("namespace") or (a[0] if a else None)
            return _StubSDK() if ns == "registry" else orig_make_sdk(*a, **kw)

        # ⛔ WARM THE PROBE CACHE **BEFORE** THE STUB IS INSTALLED.
        # The request's first registry read is `_membership_role` ->
        # `_registry_anchor()`, which in URI mode IS the cached registry probe
        # (#8098). Its cache identity is (`TORTOISE_DB_URI`, the per-test
        # `TORTOISE_DB_PATH` pin), so the entry warmed here is unreachable from
        # any other test. Two reasons, in that order:
        #   1. DETERMINISM OF WHAT IS MEASURED. Whether the cache is warm when
        #      the body starts is a STARTUP-THREAD race: a background thread
        #      binds the anchor during the `client` fixture on an idle box and
        #      loses that race on a loaded runner (measured 2026-11-08 — the
        #      whole file 31/31 locally, this test red in CI `test (e)`
        #      42474716785). Warming it here makes the request use the REAL
        #      handle on both boxes.
        #   2. THE STUB STAYS OUT OF A PROCESS GLOBAL. `_StubSDK` is total
        #      below, so a COLD cache no longer 500s — it INSTALLS the stub as
        #      the probe handle, and every later registry probe read in this
        #      test would then route through the spy. Warming first keeps the
        #      stub doing its ONE job: the mint path's registry reads.
        ha._registry_anchor()

        monkeypatch.setattr(ha, "_make_sdk", _make_sdk_spy)

        r = client.post("/v1/session/key", json={"purpose": "recovery"})
        assert added, (
            "the modelled concurrent add never fired — the revoke seam moved "
            "and this test no longer exercises the re-check window")
        assert r.status_code == 402, r.text
        assert r.json()["detail"]["code"] == "quota_exceeded", r.json()
        # and the mint really did NOT create the key it would have created
        own_recovery = reg.query(
            "MATCH (k:APIKey) WHERE k.created_via = 'recovery' "
            "AND k.created_by = $u RETURN count(k)",
            params={"u": _U1},
        ).result_set[0][0]
        assert own_recovery == 0, "the refused mint still inserted a key"
        # COMPENSATION (review P2): a refusal must not cost the caller's team a
        # key. The revoke this lane already committed is undone by a CAS on the
        # exact timestamp we wrote — unlike the Supabase lane, where the same
        # re-check runs inside the transaction and its RAISE rolls the revoke
        # back. `other-old` is live again, and the surviving count is the two
        # pre-existing keys PLUS the concurrent writer's add: this lane's mint
        # contributed nothing.
        revoked = reg.query(
            "MATCH (k:APIKey {id:'other-old'}) RETURN k.revoked_at",
        ).result_set
        assert revoked and revoked[0][0] is None, (
            f"the refused mint left its revoke committed (collateral key loss): "
            f"other-old.revoked_at={revoked!r}")
        assert _count_persistent_keys(reg, tid) == 3, (
            "2 pre-existing + the concurrent add; THIS mint must contribute 0 "
            f"— got {_count_persistent_keys(reg, tid)}")


def test_the_client_seam_turns_a_wait_bound_refusal_into_an_inconclusive_skip(
        monkeypatch):
    """#8818: the deterministic refusal pin for this module's SYNC client
    seam.

    The module has a second seam — the ``_run`` ASGI burst in
    ``test_concurrent_recovery_mints_stay_at_cap``, built with
    ``verdict_async_client`` — deliberately not pinned here: a reverted call
    site is caught statically by `_CONVERTED_CLIENT_SEAMS`, and the async
    factory's refusal behaviour is pinned by
    `test_capture_loop_responsiveness.py`'s async leg. This pin covers the
    ``client`` fixture, which is what the file's 29 route reads bind from (27
    ``POST /v1/session/key`` + 2 ``GET /v1/team/keys``).

    No load and no wall-clock wait: the bound is forced to 0 s, so the refusal
    comes from the REAL ``WaitBoundMiddleware``. ``POST /v1/session/key`` is the
    route this file reads most and it is not exempt from the bound. The
    plain-client control is the non-vacuity leg — it is the exact
    ``assert 504 == 200`` shape this conversion removes, and it goes RED if
    the route is ever exempted (the middleware stops refusing, so the
    control's 504 assertion fails).
    """
    from tortoise import mcp_auth
    from tortoise.hosted_api import _TRANSPORT_WAIT_BOUND_EXEMPT

    route = ("POST", "/v1/session/key")
    assert route not in _TRANSPORT_WAIT_BOUND_EXEMPT
    monkeypatch.setattr(mcp_auth, "_TRANSPORT_WAIT_BOUND_S", 0.0)
    with TestClient(app) as raw:
        assert raw.post(route[1], json={}).status_code == 504
    with verdict_client(app) as tc, pytest.raises(pytest.skip.Exception) as excinfo:
        tc.post(route[1], json={})
    message = str(excinfo.value)
    assert "INCONCLUSIVE [#5049]" in message
    assert "POST /v1/session/key answered" in message
