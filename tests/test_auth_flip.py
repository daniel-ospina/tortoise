"""REST + MCP auth-flip tests (#767, plan Task 3) — Supabase-backed resolution.

Covers the flip end-to-end with the in-memory FakeControlPlane (zero network):
- REST get_current_org: valid key auths, revoked key 401, registry-only key
  401 (E2E-7-negative), Supabase error → 500 (fail-closed), header semantics.
- E2E-2 session-key round-trip: /v1/session/key mint → api_keys row
  (lookup_hash/created_via/expires_at) → resolves on REST → revoked rejected.
- MCP TeamResolutionMiddleware: resolves via the SAME shared function;
  registry-only/revoked → 401 JSON-RPC; Supabase error → 503.

Env-gated: SUPABASE_URL + SUPABASE_SERVICE_ROLE_KEY set → Supabase mode;
TORTOISE_CONTROL_PLANE=registry (or unset creds) keeps the registry path —
covered by the unchanged existing suites (test_hosted_api, test_mcp_http).
"""
from __future__ import annotations

import os
import tempfile
import time
from contextlib import asynccontextmanager

import pytest
from fastapi.testclient import TestClient
from starlette.applications import Starlette
from starlette.routing import Mount

os.environ.setdefault("TORTOISE_SECRET_PEPPER", "test-static-pepper")
os.environ.setdefault("RATE_LIMIT_DISABLED", "1")

from tortoise.auth import lookup_hash  # noqa: I001
from tortoise.hosted_api import app, get_current_org, get_current_user  # noqa: F401
from tortoise.mcp_server import create_http_app

from tests._http_fixtures import patched_tortoise_sdk
from tests._verdict import verdict_async_client, verdict_client
from tests.fake_control_plane import ErrorControlPlane, FakeControlPlane
from tests.test_supabase_control import (
    FREE_TEAM, TEAM_TIER_TEAM, TOKEN, _key_row, _membership_row,
)

# #1719 (Task 3): real UUIDs — JWT subjects + org_memberships.user_id are
# uuid in prod; non-UUID literals would 22P02 (the fake now enforces it).
_USER1 = "9f2c1a40-0000-4a00-8000-000000000001"
_USER2 = "9f2c1a40-0000-4a00-8000-000000000002"
_USER9 = "9f2c1a40-0000-4a00-8000-000000000009"

# Supabase mode token (deterministic via conftest pepper)


# ── Fixtures ────────────────────────────────────────────────────────────────

def _enable_supabase(monkeypatch, cp) -> FakeControlPlane:
    """Turn Supabase mode on and inject the fake control plane."""
    import tortoise.supabase_control as sc
    monkeypatch.setenv("SUPABASE_URL", "https://test.supabase.co")
    monkeypatch.setenv("SUPABASE_SERVICE_ROLE_KEY", "svc_role_key_test")
    monkeypatch.setattr(sc, "get_control_plane", lambda: cp)
    return cp


@pytest.fixture
def supabase_fake() -> FakeControlPlane:
    """Fake control plane pre-seeded with one free team."""
    return FakeControlPlane({
        "api_keys": [],
        "org_memberships": [],
        "organizations": [dict(FREE_TEAM)],
    })


@pytest.fixture
def rest_client(monkeypatch, supabase_fake):
    """TestClient over the real app with REAL get_current_org (no override)
    resolving against the fake Supabase control plane."""
    _enable_supabase(monkeypatch, supabase_fake)
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = os.path.join(tmpdir, "auth.db")
        # #2127: shared helper (tests._http_fixtures.patched_tortoise_sdk) —
        # patch __init__ → temp DB + #1950 TORTOISE_DB_PATH pin + close-then-
        # clear at enter; pop-pin → restore __init__ → deterministic anchor
        # close → clear overrides at exit (replaces the local
        # _patch_tortoise_sdk_init copy).
        with patched_tortoise_sdk(db_path), verdict_client(app) as tc:
            yield tc, supabase_fake



def _drain_last_used(timeout_s: float = 5.0):
    """#10893: settle the detached telemetry writes before asserting on them.

    ``hosted_api`` schedules the ``last_used_at`` bump and does not await it, so
    a boundary test must wait for the SCHEDULING, not for a response. Bounded:
    an unsettled write is a real failure of this change, and the bound is task
    latency, not a network budget.
    """
    from tortoise import hosted_api as _ha

    deadline = time.monotonic() + timeout_s
    while _ha._DETACHED_TELEMETRY and time.monotonic() < deadline:
        time.sleep(0.01)


# ── REST flip ───────────────────────────────────────────────────────────────

class TestRestAuthFlip:
    def test_valid_key_auths(self, rest_client):
        """A Supabase api_keys row (lookup_hash match) authenticates REST."""
        tc, fake = rest_client
        fake.seed("api_keys", [_key_row()])
        r = tc.get("/v1/team/keys",
                   headers={"Authorization": f"Bearer {TOKEN}"})
        assert r.status_code == 200, r.text
        assert "keys" in r.json()

    def test_last_used_at_write_through(self, rest_client):
        """#685: successful auth writes api_keys.last_used_at (best-effort).

        ⛔ #10893: the write is DETACHED — scheduled, never awaited by the
        request — so the property to assert is "it LANDS", not "it landed before
        the response". Asserting the latter would pin the very behaviour the
        change removes (and raced it: the old assertion read the row one line
        after the response, which the detached task is not obliged to have
        beaten). The bound below is loop/task scheduling, not a network budget.
        """
        tc, fake = rest_client
        fake.seed("api_keys", [_key_row()])
        r = tc.get("/v1/team/keys", headers={"Authorization": f"Bearer {TOKEN}"})
        assert r.status_code == 200
        _drain_last_used()
        assert fake.tables["api_keys"][0]["last_used_at"] is not None, (
            "the detached last_used_at write never landed — a dropped bump is "
            "the #1854 class (a live credential that reads as never-used)")

    def test_revoked_key_401(self, rest_client):
        """P1-2: api_keys.revoked_at rejects on REST."""
        tc, fake = rest_client
        fake.seed("api_keys", [_key_row(revoked_at="2026-08-01T00:00:00Z")])
        r = tc.get("/v1/team/keys", headers={"Authorization": f"Bearer {TOKEN}"})
        assert r.status_code == 401

    def test_registry_only_key_401(self, rest_client):
        """E2E-7-negative: a key that exists only in the FalkorDB registry
        does NOT authenticate REST anymore."""
        tc, _ = rest_client  # fake has NO api_keys/org_memberships rows
        r = tc.get("/v1/team/keys", headers={"Authorization": f"Bearer {TOKEN}"})
        assert r.status_code == 401

    def test_missing_header_401(self, rest_client):
        tc, _ = rest_client
        assert tc.get("/v1/team/keys").status_code == 401

    def test_bad_scheme_401(self, rest_client):
        tc, _ = rest_client
        r = tc.get("/v1/team/keys", headers={"Authorization": f"Basic {TOKEN}"})
        assert r.status_code == 401

    def test_wrong_prefix_401(self, rest_client):
        tc, _ = rest_client
        r = tc.get("/v1/team/keys", headers={"Authorization": "Bearer not-a-tt-key"})
        assert r.status_code == 401

    def test_supabase_down_500_fail_closed(self, monkeypatch, rest_client):
        """P1-3: a Supabase error is a 500 — never a 401, never a 200, never
        a registry fallback."""
        import tortoise.supabase_control as sc
        monkeypatch.setattr(sc, "get_control_plane", lambda: ErrorControlPlane())
        tc, _ = rest_client
        r = tc.get("/v1/team/keys", headers={"Authorization": f"Bearer {TOKEN}"})
        assert r.status_code == 500
        assert r.json()["detail"] == "Auth error"


# ── E2E-2 session-key round-trip ────────────────────────────────────────────

class TestSessionKeyRoundTrip:
    """mint → api_keys row → resolve → revoked rejected (E2E-2 indicator)."""

    @pytest.fixture
    def authed_user(self):
        app.dependency_overrides[get_current_user] = lambda: {"user_id": _USER1}
        yield
        app.dependency_overrides.pop(get_current_user, None)

    def test_mint_resolves_then_revoked_rejected(self, rest_client, authed_user):
        tc, fake = rest_client
        fake.seed("org_memberships", [_membership_row(user_id=_USER1, org_id="team-free-001")])
        fake.tables["api_keys"] = []  # ensure clean

        # bootstrap mint → api_keys row with created_via + expires_at
        r = tc.post("/v1/session/key", json={"purpose": "bootstrap"})
        assert r.status_code == 200, r.text
        key = r.json()["key"]
        assert key.startswith("tt_")
        assert r.json()["purpose"] == "bootstrap"
        assert r.json()["expires_at"] is not None

        rows = fake.tables["api_keys"]
        assert len(rows) == 1
        assert rows[0]["created_via"] == "bootstrap"
        assert rows[0]["created_by"] == _USER1
        assert rows[0]["expires_at"] is not None  # 24h
        assert rows[0]["lookup_hash"] == lookup_hash(key)
        assert rows[0]["key_prefix"] == key[:10]

        # minted key RESOLVES on REST (api_keys.lookup_hash path)
        r = tc.get("/v1/team/keys", headers={"Authorization": f"Bearer {key}"})
        assert r.status_code == 200, r.text

        # revoked → rejected (authoritative)
        rows[0]["revoked_at"] = "2026-08-03T00:00:00Z"
        r = tc.get("/v1/team/keys", headers={"Authorization": f"Bearer {key}"})
        assert r.status_code == 401

    def test_recovery_mint_persistent_no_expiry(self, rest_client, authed_user):
        tc, fake = rest_client
        fake.seed("org_memberships", [_membership_row(user_id=_USER1, org_id="team-free-001")])
        r = tc.post("/v1/session/key", json={"purpose": "recovery"})
        assert r.status_code == 200, r.text
        assert r.json()["expires_at"] is None
        assert fake.tables["api_keys"][0]["created_via"] == "recovery"

    def test_bootstrap_cap_three_active(self, rest_client, authed_user):
        tc, fake = rest_client
        fake.seed("org_memberships", [_membership_row(user_id=_USER1, org_id="team-free-001")])
        for i in range(3):
            fake.seed("api_keys", [_key_row(
                id=f"boot-{i}", created_via="bootstrap", created_by=_USER1,
                lookup_hash=f"hash-{i}")])
        r = tc.post("/v1/session/key", json={"purpose": "bootstrap"})
        assert r.status_code == 429

    def test_recovery_cap_auto_revokes_oldest_other(self, rest_client, authed_user):
        """Free tier max_api_keys=2: minting a 3rd recovery key auto-revokes
        the oldest OTHER user's key (#750.10 — never the user's own)."""
        tc, fake = rest_client
        fake.seed("org_memberships", [_membership_row(user_id=_USER1, org_id="team-free-001")])
        fake.seed("api_keys", [
            _key_row(id="other-old", created_via="recovery", created_by=_USER2,
                     lookup_hash="h1", created_at="2026-08-01T00:00:00Z"),
            _key_row(id="other-new", created_via="recovery", created_by=_USER2,
                     lookup_hash="h2", created_at="2026-08-02T00:00:00Z"),
        ])
        r = tc.post("/v1/session/key", json={"purpose": "recovery"})
        assert r.status_code == 200, r.text
        by_id = {row["id"]: row for row in fake.tables["api_keys"]}
        assert by_id["other-old"]["revoked_at"] is not None  # oldest other revoked
        assert by_id["other-new"]["revoked_at"] is None
        new_rows = [row for row in fake.tables["api_keys"]
                    if row["id"] not in ("other-old", "other-new")]
        assert len(new_rows) == 1
        assert new_rows[0]["revoked_at"] is None  # minted key lands unrevoked
        assert new_rows[0]["created_via"] == "recovery"

    def test_recovery_mint_succeeds_with_only_revoked_tombstones(
            self, rest_client, authed_user):
        """#2481 (session-key recovery lane, SUPABASE): revoked api_keys
        rows are audit tombstones — never max_api_keys budget consumers.
        A team whose every prior durable row was revoked (active = 0) mints
        a recovery key immediately (no rotation, no 402), even with a tall
        revoked-tombstone stack present."""
        tc, fake = rest_client
        fake.seed("org_memberships",
                  [_membership_row(user_id=_USER1, org_id="team-free-001")])
        fake.seed("api_keys", [
            _key_row(id=f"tomb-{i}",
                     created_via=("recovery" if i % 2 else "provisioned"),
                     created_by=_USER1, lookup_hash=f"h-tomb-{i}",
                     created_at=f"2026-08-0{1 + i}T00:00:00Z",
                     revoked_at="2026-08-09T00:00:00Z")
            for i in range(5)
        ])
        r = tc.post("/v1/session/key", json={"purpose": "recovery"})
        assert r.status_code == 200, r.text
        assert r.json()["expires_at"] is None  # recovery mint, not bootstrap
        assert r.json()["rotated"] is False    # slot was free — no rotation
        # post-mint persistent count == 1 (the fresh recovery key); the five
        # revoked tombstones consumed nothing
        persistent = [row for row in fake.tables["api_keys"]
                      if row.get("revoked_at") is None
                      and row.get("created_via") != "bootstrap"]
        assert len(persistent) == 1

    def test_recovery_cap_rotates_own_bootstrap_when_all_keys_own(
            self, rest_client, authed_user):
        """#1828 + review P2-1: at max_api_keys with only OWN keys and NO
        own recovery key to rotate (#1830 makes recovery the tier-2
        candidate — this test isolates the tier-3 bootstrap fallback by
        seeding PROVISIONED fillers), the recovery fallback rotates the
        user's own OLDEST bootstrap key (24h ephemeral — safe to rotate)
        then RE-CHECKS the persistent count — a rotated modern bootstrap was
        never in the count, so the mint fails CLOSED (402) instead of
        minting cap+1 persistent keys (the old overshoot grew persistent
        keys unboundedly per login). Persistent user-minted keys stay
        untouched (#750.10)."""
        tc, fake = rest_client
        fake.seed("org_memberships", [_membership_row(user_id=_USER1, org_id="team-free-001")])
        fake.seed("api_keys", [
            # deliberate user-created keys (never rotation candidates)
            _key_row(id="own-prov-1", created_via="provisioned", created_by=_USER1,
                     lookup_hash="h1", created_at="2026-08-01T00:00:00Z"),
            _key_row(id="own-prov-2", created_via="provisioned", created_by=_USER1,
                     lookup_hash="h2", created_at="2026-08-02T00:00:00Z"),
            _key_row(id="own-boot-1", created_via="bootstrap", created_by=_USER1,
                     lookup_hash="h3", created_at="2026-08-01T00:00:00Z"),
            _key_row(id="own-boot-2", created_via="bootstrap", created_by=_USER1,
                     lookup_hash="h4", created_at="2026-08-03T00:00:00Z"),
        ])
        r = tc.post("/v1/session/key", json={"purpose": "recovery"})
        # P2-1: fail-closed — the rotation freed NO persistent slot (modern
        # bootstraps never count), so the re-check 402s (no cap+1 overshoot).
        assert r.status_code == 402, r.text
        # #4614: the refusal is a STRUCTURED detail (a dict), not a bare string.
        detail = r.json()["detail"]
        assert detail["code"] == "quota_exceeded", detail
        assert "Key limit reached" in detail["message"], detail
        by_id = {row["id"]: row for row in fake.tables["api_keys"]}
        assert by_id["own-boot-1"]["revoked_at"] is not None  # oldest own bootstrap rotated
        assert by_id["own-boot-2"]["revoked_at"] is None
        assert by_id["own-prov-1"]["revoked_at"] is None     # provisioned keys untouched
        assert by_id["own-prov-2"]["revoked_at"] is None
        # post-mint persistent count never exceeds the cap
        persistent = [r for r in fake.tables["api_keys"]
                      if r.get("revoked_at") is None
                      and r.get("created_via") != "bootstrap"]
        assert len(persistent) <= 2

    def test_recovery_cap_rotates_own_oldest_recovery_key(
            self, rest_client, authed_user):
        """#1830: at max_api_keys with only OWN persistent keys, the
        recovery fallback now rotates the user's own OLDEST recovery key
        (tier 2 — recovery keys are SYSTEM-MINTED fallback credentials, not
        deliberate user-created keys (those are created_via='provisioned'),
        so rotating one at cap is the escape-hatch semantics). A recovery key
        COUNTS against max_api_keys, so the rotation frees a REAL slot: the
        re-check passes and the mint lands at exactly the cap (never cap+1)
        with rotated=True. Own PROVISIONED keys are never rotation
        candidates (#750.10) and stay untouched."""
        tc, fake = rest_client
        fake.seed("org_memberships", [_membership_row(user_id=_USER1, org_id="team-free-001")])
        fake.seed("api_keys", [
            # cap=2: two own RECOVERY keys fill the cap (the #1830 deadlock)…
            _key_row(id="own-rec-1", created_via="recovery", created_by=_USER1,
                     lookup_hash="h1", created_at="2026-08-01T00:00:00Z"),
            _key_row(id="own-rec-2", created_via="recovery", created_by=_USER1,
                     lookup_hash="h2", created_at="2026-08-02T00:00:00Z"),
            # …plus an own PROVISIONED key (deliberate user key, already
            # revoked) — never a rotation candidate, stays untouched.
            _key_row(id="own-prov-1", created_via="provisioned", created_by=_USER1,
                     lookup_hash="h3", created_at="2026-08-01T12:00:00Z",
                     revoked_at="2026-08-03T00:00:00Z"),
        ])
        r = tc.post("/v1/session/key", json={"purpose": "recovery"})
        assert r.status_code == 200, r.text
        assert r.json()["expires_at"] is None  # recovery mint, not bootstrap
        assert r.json()["rotated"] is True     # rotation signal → UI banner
        # #1854: the mint response names the rotated key for the UI banner
        # (own-rec-1 was rotated; it carries the shared seeded key_prefix)
        assert r.json()["rotated_key_prefix"] == "tt_unit_te"
        by_id = {row["id"]: row for row in fake.tables["api_keys"]}
        assert by_id["own-rec-1"]["revoked_at"] is not None  # oldest recovery rotated
        assert by_id["own-rec-2"]["revoked_at"] is None      # newest recovery survives
        # provisioned key untouched — its original revoke timestamp stands
        assert by_id["own-prov-1"]["revoked_at"] == "2026-08-03T00:00:00Z"
        # revoke(own-rec-1) + mint = exactly the cap, never cap+1
        persistent = [r for r in fake.tables["api_keys"]
                      if r.get("revoked_at") is None
                      and r.get("created_via") != "bootstrap"]
        assert len(persistent) <= 2
        new_rows = [r for r in fake.tables["api_keys"]
                    if r["id"] not in ("own-rec-1", "own-rec-2", "own-prov-1")]
        assert len(new_rows) == 1
        assert new_rows[0]["created_via"] == "recovery"

    def test_recovery_cap_rotates_never_used_own_recovery_over_recently_used(
            self, rest_client, authed_user):
        """#1854 (supabase lane): own_recovery rotation is last_used_at-
        aware — a recovery key that was NEVER used (last_used_at NULL) is
        rotated BEFORE a recently-used one, even when the never-used key was
        created LATER (pre-#1854 the OLDEST-created key won on every mint,
        killing a live persistent credential). The mint response names the
        rotated key (rotated_key_prefix)."""
        tc, fake = rest_client
        fake.seed("org_memberships",
                  [_membership_row(user_id=_USER1, org_id="team-free-001")])
        fake.seed(
            "api_keys",
            [
                # cap=2: two own RECOVERY keys fill the cap. own-rec-old is the
                # OLDEST-created but was USED recently (a live credential);
                # own-rec-new was created later but NEVER used (NULL).
                _key_row(
                    id="own-rec-old",
                    created_via="recovery",
                    created_by=_USER1,
                    lookup_hash="h1",
                    key_prefix="tt_oldrec1",
                    created_at="2026-08-01T00:00:00Z",
                    last_used_at="2026-08-05T00:00:00Z",
                ),
                _key_row(
                    id="own-rec-new",
                    created_via="recovery",
                    created_by=_USER1,
                    lookup_hash="h2",
                    key_prefix="tt_newrec1",
                    created_at="2026-08-04T00:00:00Z",
                    last_used_at=None,
                ),
            ],
        )
        r = tc.post("/v1/session/key", json={"purpose": "recovery"})
        assert r.status_code == 200, r.text
        assert r.json()["rotated"] is True
        # the NEVER-USED key is rotated, not the oldest-created one
        assert r.json()["rotated_key_prefix"] == "tt_newrec1"
        by_id = {row["id"]: row for row in fake.tables["api_keys"]}
        assert by_id["own-rec-old"]["revoked_at"] is None      # recently-used survives
        assert by_id["own-rec-new"]["revoked_at"] is not None  # never-used rotated
        # revoke(own-rec-new) + mint = exactly the cap, never cap+1
        persistent = [r for r in fake.tables["api_keys"]
                      if r.get("revoked_at") is None
                      and r.get("created_via") != "bootstrap"]
        assert len(persistent) <= 2

    def test_recovery_cap_prefers_own_recovery_over_own_bootstrap(
            self, rest_client, authed_user):
        """#1830 core (Supabase lane): the tier-2 own-RECOVERY candidate
        beats the tier-3 own-bootstrap — the exact deadlock scenario (own
        recovery keys + own bootstraps coexist, no legacy, no other-user
        key). Rotating the recovery key frees a REAL persistent slot so the
        re-check passes: 200, rotated=True, the OLDEST recovery key revoked,
        the bootstrap survives. (A regression swapping tiers 2/3 would
        re-introduce the 402 deadlock — the rotated bootstrap would free no
        persistent slot.)"""
        tc, fake = rest_client
        fake.seed("org_memberships", [_membership_row(user_id=_USER1, org_id="team-free-001")])
        fake.seed("api_keys", [
            # cap=2: two own RECOVERY keys fill the cap (the #1830 deadlock)...
            _key_row(id="own-rec-1", created_via="recovery", created_by=_USER1,
                     lookup_hash="h1", created_at="2026-08-01T00:00:00Z"),
            _key_row(id="own-rec-2", created_via="recovery", created_by=_USER1,
                     lookup_hash="h2", created_at="2026-08-02T00:00:00Z"),
            # ...plus an own bootstrap (24h ephemeral — rotating it would NOT
            # free a persistent slot; recovery must win the rotation order).
            _key_row(id="own-boot-1", created_via="bootstrap", created_by=_USER1,
                     lookup_hash="h3", created_at="2026-08-01T12:00:00Z"),
        ])
        r = tc.post("/v1/session/key", json={"purpose": "recovery"})
        assert r.status_code == 200, r.text
        assert r.json()["rotated"] is True  # recovery rotation → UI banner
        by_id = {row["id"]: row for row in fake.tables["api_keys"]}
        assert by_id["own-rec-1"]["revoked_at"] is not None  # oldest recovery rotated
        assert by_id["own-rec-2"]["revoked_at"] is None      # newest recovery survives
        assert by_id["own-boot-1"]["revoked_at"] is None     # own bootstrap survives (tier 3)
        # revoke(own-rec-1) + mint = exactly the cap, never cap+1
        persistent = [r for r in fake.tables["api_keys"]
                      if r.get("revoked_at") is None
                      and r.get("created_via") != "bootstrap"]
        assert len(persistent) <= 2

    def test_recovery_cap_rotates_legacy_unowned_key(self, rest_client,
                                                     authed_user):
        """#1828 review P3-4 + P2-1 + #1859 P3-1 (Supabase lane, LANE
        PARITY): a LEGACY team-scoped unowned key (created_by IS NULL) is a
        rotation candidate — it COUNTS against max_api_keys (created_via
        NULL), so rotating it frees a REAL slot: the mint lands at exactly
        the cap (never cap+1). #1859: the legacy key is EXCLUDED from the
        others list (mirroring the registry predicate ``created_by <> $uid``
        whose Cypher NULL semantics exclude unowned rows), so it falls to
        the #1828 rotation branch and the rotated flag fires — the SAME
        scenario as the registry twin
        (test_session_key_http.py::test_at_cap_rotates_legacy_unowned_key_when_it_frees_a_slot
        asserts rotated is True there)."""
        tc, fake = rest_client
        fake.seed("org_memberships", [_membership_row(user_id=_USER1, org_id="team-free-001")])
        fake.seed("api_keys", [
            _key_row(id="own-rec-1", created_via="recovery", created_by=_USER1,
                     lookup_hash="h1", created_at="2026-08-01T00:00:00Z"),
            # legacy unowned persistent key (created_by NULL, created_via NULL)
            _key_row(id="legacy-1", created_via=None, created_by=None,
                     lookup_hash="h2", created_at="2026-08-01T00:00:00Z"),
            _key_row(id="own-boot-1", created_via="bootstrap", created_by=_USER1,
                     lookup_hash="h3", created_at="2026-08-03T00:00:00Z"),
        ])
        r = tc.post("/v1/session/key", json={"purpose": "recovery"})
        assert r.status_code == 200, r.text
        # #1859 P3-1: rotation branch fires (legacy excluded from others) —
        # flag parity with the registry lane (rotated=True there too).
        assert r.json()["rotated"] is True
        by_id = {row["id"]: row for row in fake.tables["api_keys"]}
        assert by_id["legacy-1"]["revoked_at"] is not None   # legacy rotated
        assert by_id["own-rec-1"]["revoked_at"] is None      # own untouched
        assert by_id["own-boot-1"]["revoked_at"] is None     # bootstrap survives
        new_rows = [row for row in fake.tables["api_keys"]
                    if row["id"] not in ("own-rec-1", "legacy-1", "own-boot-1")]
        assert len(new_rows) == 1
        assert new_rows[0]["created_via"] == "recovery"
        # revoke(legacy) + mint = exactly the cap, never cap+1
        persistent = [r for r in fake.tables["api_keys"]
                      if r.get("revoked_at") is None
                      and r.get("created_via") != "bootstrap"]
        assert len(persistent) <= 2

    def test_mint_requires_membership(self, rest_client, authed_user):
        tc, fake = rest_client
        fake.tables["org_memberships"] = []
        r = tc.post("/v1/session/key", json={"purpose": "bootstrap"})
        assert r.status_code == 403


# ── E2E-3 invitations flip (plan Task 4) ───────────────────────────────────

class TestInvitesEndpointFlip:
    """E2E-3: owner invites by email → invite verified via lookup_hash,
    accepted → real membership with the invited role, pending invite
    consumed; a used/revoked invite cannot be re-accepted — over HTTP in
    Supabase mode with the fake control plane."""

    @pytest.fixture
    def as_user(self):
        """Override get_current_user per test (JWT session user)."""

        def _set(user_id: str, email: str | None = None):
            app.dependency_overrides[get_current_user] = lambda: {
                "user_id": user_id, "email": email}

        yield _set
        app.dependency_overrides.pop(get_current_user, None)

    @pytest.fixture
    def org_tier(self, rest_client):
        """Team-tier team with user-1 as owner (invites enabled)."""
        tc, fake = rest_client
        fake.tables["organizations"] = [dict(TEAM_TIER_TEAM)]
        fake.seed("org_memberships", [{
            "user_id": _USER1, "org_id": "team-team-001",
            "role": "owner", "status": "active"}])
        return tc, fake

    def test_mint_accept_round_trip_role_preserved(self, org_tier, as_user):
        """E2E-3 happy path: mint → lookup_hash row → accept → membership
        with the INVITED role; consumed invite cannot be re-accepted."""
        tc, fake = org_tier
        as_user(_USER1)

        r = tc.post("/v1/invites", json={
            "org_id": "team-team-001", "email": "bob@example.com",
            "role": "admin"})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["status"] == "invited"
        assert body["role"] == "admin"
        token = body["token"]
        assert token

        # invite verified via lookup_hash (token never stored plaintext)
        rows = fake.tables["invitations"]
        assert len(rows) == 1
        assert rows[0]["lookup_hash"] == lookup_hash(token)
        assert rows[0]["email"] == "bob@example.com"
        assert rows[0]["status"] == "pending"

        # accept as the invitee (JWT email must match)
        as_user(_USER2, "bob@example.com")
        r = tc.post("/v1/invites/accept", json={"token": token})
        assert r.status_code == 200, r.text
        assert r.json() == {"org_id": "team-team-001", "role": "admin"}

        mem = [m for m in fake.tables["org_memberships"]
               if m["user_id"] == _USER2]
        assert len(mem) == 1
        assert mem[0]["role"] == "admin"  # invited role preserved (O/I/T)
        assert mem[0]["status"] == "active"
        assert rows[0]["status"] == "accepted"  # pending invite consumed
        assert rows[0]["accepted_at"] is not None

        # used invite cannot be re-accepted (E2E-3)
        r = tc.post("/v1/invites/accept", json={"token": token})
        assert r.status_code == 400
        assert "accepted" in r.json()["detail"]

    def test_mint_dedup_409(self, org_tier, as_user):
        tc, fake = org_tier
        as_user(_USER1)
        payload = {"org_id": "team-team-001", "email": "bob@example.com",
                   "role": "member"}
        assert tc.post("/v1/invites", json=payload).status_code == 200
        r = tc.post("/v1/invites", json=payload)
        assert r.status_code == 409
        assert len(fake.tables["invitations"]) == 1

    def test_mint_requires_team_tier(self, rest_client, as_user):
        """Free tier → 402 (invites are a Team-tier feature, D7 #574)."""
        tc, fake = rest_client
        fake.seed("org_memberships", [{
            "user_id": _USER1, "org_id": "team-free-001",
            "role": "owner", "status": "active"}])
        as_user(_USER1)
        r = tc.post("/v1/invites", json={
            "org_id": "team-free-001", "email": "bob@example.com",
            "role": "member"})
        assert r.status_code == 402

    def test_mint_requires_owner_admin(self, org_tier, as_user):
        tc, fake = org_tier
        fake.seed("org_memberships", [{
            "user_id": _USER9, "org_id": "team-team-001",
            "role": "member", "status": "active"}])
        as_user(_USER9)
        r = tc.post("/v1/invites", json={
            "org_id": "team-team-001", "email": "bob@example.com",
            "role": "member"})
        assert r.status_code == 403

    def test_expired_invite_rejected(self, org_tier, as_user):
        tc, fake = org_tier
        as_user(_USER1)
        r = tc.post("/v1/invites", json={
            "org_id": "team-team-001", "email": "bob@example.com",
            "role": "member"})
        token = r.json()["token"]
        from datetime import datetime, timedelta, timezone
        past = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()  # noqa: UP017
        fake.tables["invitations"][0]["expires_at"] = past
        as_user(_USER2, "bob@example.com")
        r = tc.post("/v1/invites/accept", json={"token": token})
        assert r.status_code == 400
        assert "expired" in r.json()["detail"]

    def test_revoked_invite_rejected_after_rescind(self, org_tier, as_user):
        """E2E-3: rescind → revoked; a revoked invite cannot be accepted."""
        tc, fake = org_tier
        as_user(_USER1)
        r = tc.post("/v1/invites", json={
            "org_id": "team-team-001", "email": "bob@example.com",
            "role": "member"})
        invite_id = r.json()["invite_id"]
        token = r.json()["token"]

        r = tc.delete(f"/v1/invites/{invite_id}?org_id=team-team-001")
        assert r.status_code == 200, r.text
        assert r.json()["revoked"] is True
        assert fake.tables["invitations"][0]["status"] == "revoked"

        as_user(_USER2, "bob@example.com")
        r = tc.post("/v1/invites/accept", json={"token": token})
        assert r.status_code == 400
        assert "revoked" in r.json()["detail"]
        # no membership created for the invitee (user-1's row is the owner)
        assert all(m["user_id"] != _USER2
                   for m in fake.tables["org_memberships"])

    def test_rescind_requires_owner_admin(self, org_tier, as_user):
        tc, fake = org_tier
        as_user(_USER1)
        r = tc.post("/v1/invites", json={
            "org_id": "team-team-001", "email": "bob@example.com",
            "role": "member"})
        invite_id = r.json()["invite_id"]
        fake.seed("org_memberships", [{
            "user_id": _USER9, "org_id": "team-team-001",
            "role": "member", "status": "active"}])
        as_user(_USER9)
        r = tc.delete(f"/v1/invites/{invite_id}?org_id=team-team-001")
        assert r.status_code == 403
        assert fake.tables["invitations"][0]["status"] == "pending"

    def test_list_pending_invites(self, org_tier, as_user):
        tc, fake = org_tier
        as_user(_USER1)
        tokens = {}
        for email in ("bob@example.com", "carol@example.com", "dave@example.com"):
            r = tc.post("/v1/invites", json={
                "org_id": "team-team-001", "email": email,
                "role": "member"})
            assert r.status_code == 200, r.text
            tokens[email] = r.json()["token"]
        # consume one (accepted), rescind another → only one stays pending
        as_user(_USER2, "bob@example.com")
        r = tc.post("/v1/invites/accept", json={"token": tokens["bob@example.com"]})
        assert r.status_code == 200, r.text
        as_user(_USER1)
        r = tc.delete(f"/v1/invites/{fake.tables['invitations'][2]['id']}?org_id=team-team-001")
        assert r.status_code == 200, r.text

        r = tc.get("/v1/invites?org_id=team-team-001")
        assert r.status_code == 200
        rows = r.json()
        assert [i["email"] for i in rows] == ["carol@example.com"]
        assert rows[0]["status"] == "pending"

    def test_invites_fail_closed_on_control_plane_error(self, monkeypatch,
                                                        org_tier, as_user):
        """#2380 (P2): the seam's own membership read (inside
        _require_owner_admin) is now wrapped — a control-plane outage is a
        503 control_plane_unavailable (#1719 class, mirroring the #2401
        toggle/dashboard-login precedent), never a registry fallback. The
        RuntimeError previously fell out of the seam into invite_to_team's
        fail-closed `except Exception` catch-all → the raw 500 this test
        pinned (detail "Invites unavailable (control plane error)"); it now
        becomes HTTPException(503) inside the seam, which invite_to_team's
        `except HTTPException: raise` re-raises as-is. Fail-closed
        preserved.
        """
        import tortoise.supabase_control as sc
        monkeypatch.setattr(sc, "get_control_plane", lambda: ErrorControlPlane())
        tc, _ = org_tier
        as_user(_USER1)
        r = tc.post("/v1/invites", json={
            "org_id": "team-team-001", "email": "bob@example.com",
            "role": "member"})
        assert r.status_code == 503
        assert r.json().get("detail", {}).get("error_code") == "control_plane_unavailable"


# ── MCP flip ────────────────────────────────────────────────────────────────

def _mounted_test_client(mcp_app):
    """Mount the MCP app at /mcp (mirrors hosted_api + test_mcp_http)."""

    @asynccontextmanager
    async def _lifespan(parent_app):
        async with mcp_app.lifespan(mcp_app):
            yield

    parent = Starlette(lifespan=_lifespan, routes=[Mount("/mcp", app=mcp_app)])
    return TestClient(parent)


def _mcp_headers(token: str) -> dict:
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
    }


def _parse_sse_json(r) -> dict | None:
    """Extract the JSON payload from an SSE response body."""
    text = r.text
    if text.startswith("{"):
        return r.json()
    for line in text.splitlines():
        if line.startswith("data: "):
            import json
            return json.loads(line[6:])
    return None


class TestMcpAuthFlip:
    def test_mcp_resolves_via_supabase(self, monkeypatch, supabase_fake):
        """MCP TeamResolutionMiddleware resolves tt_ keys via Supabase."""
        supabase_fake.seed("api_keys", [_key_row()])
        _enable_supabase(monkeypatch, supabase_fake)
        mcp_app = create_http_app(allowed_origins=[])
        tc = _mounted_test_client(mcp_app)
        tc.headers.update(_mcp_headers(TOKEN))
        with tc:
            r = tc.post("/mcp", json={"jsonrpc": "2.0", "method": "tools/list", "id": 1})
            assert r.status_code == 200, r.text
            body = _parse_sse_json(r)
            assert body is not None and "result" in body

    def test_mcp_supabase_resolution_writes_last_used_at(self, monkeypatch,
                                                         supabase_fake):
        """#1872 (item 2): the SUPABASE branch of the MCP #685/#1854 write-
        through — an MCP resolution in Supabase mode must bump the resolved
        api_keys row's last_used_at. The registry twin is locked by
        test_mcp_http.py::TestAuthPreLeak::test_successful_auth_writes_last_used_at;
        the Supabase wiring (mcp_auth's `is_supabase_enabled()` branch calling
        update_last_used) had no boundary test at all. Without it, a recovery
        key used ONLY via MCP in Supabase mode reads as never-used to the
        NULL-first #1854 rotation and is rotated away while live."""
        supabase_fake.seed("api_keys", [_key_row()])
        assert supabase_fake.tables["api_keys"][0].get("last_used_at") is None
        _enable_supabase(monkeypatch, supabase_fake)
        mcp_app = create_http_app(allowed_origins=[])
        tc = _mounted_test_client(mcp_app)
        tc.headers.update(_mcp_headers(TOKEN))
        with tc:
            r = tc.post("/mcp", json={"jsonrpc": "2.0",
                                       "method": "tools/list", "id": 1})
            assert r.status_code == 200, r.text
            assert supabase_fake.tables["api_keys"][0]["last_used_at"] is not None, (
                "MCP resolution in Supabase mode must write last_used_at")

    @pytest.mark.parametrize("outcome", ["refused", "raised"])
    def test_mcp_write_failure_releases_the_coalescing_window(
            self, monkeypatch, supabase_fake, outcome):
        """#10893: the MCP lane's RELEASE arms, which had no witness at all.

        MEASURED (review cycle 8, P2): deleting ``release_last_used`` from BOTH
        ``mcp_auth`` arms reds ZERO tests. The admitting twins above and in
        ``test_mcp_http.py`` only ever observe a write that LANDS, so the arms
        whose entire purpose is "let the next resolution retry instead of
        sitting out a window in which nothing was written" were unpinned.

        The two arms are not redundant: ``update_last_used`` SWALLOWS its own
        transport failure and returns ``False`` (so a degraded control plane
        never raises — the ``is False`` arm is the one it actually takes), and a
        raise from anywhere else in the block hits the ``except`` arm. Both are
        driven here, and the property asserted is the observable one — the
        credential is admitted AGAIN immediately, i.e. the window was released.

        ⛔ NON-VACUITY IS ASSERTED, NOT INHERITED (#10893 review cycle 9, P2).
        ``key_id not in _LAST_USED_SEEN`` is ALSO true when the key was never
        marked, so with the telemetry block disabled entirely
        (``if False and last_used_due(key_id)``) this test passed — measured:
        both params green, only the sibling
        ``test_mcp_supabase_resolution_writes_last_used_at`` red. The fake
        therefore asserts the window is ARMED when it is called (the block only
        runs once the gate has marked the key) and records the calls, so
        "armed, then released" is the thing measured rather than "never armed".
        """
        import tortoise.auth as auth_mod
        import tortoise.supabase_control as sc

        auth_mod.reset_last_used_gate()
        supabase_fake.seed("api_keys", [_key_row()])
        _enable_supabase(monkeypatch, supabase_fake)
        calls: list[str] = []

        def _assert_armed(key_id):
            assert key_id in auth_mod._LAST_USED_SEEN, (
                "update_last_used ran without the coalescing window armed for "
                f"{key_id!r} — this witness could not then tell a RELEASE from "
                "a key that was never marked, so it would pass with the whole "
                "telemetry block disabled")
            calls.append(key_id)

        if outcome == "refused":
            def _refused(cp, key_id):
                _assert_armed(key_id)
                return False
            monkeypatch.setattr(sc, "update_last_used", _refused)
        else:
            def _boom(cp, key_id):
                _assert_armed(key_id)
                raise RuntimeError("control plane unreachable")
            monkeypatch.setattr(sc, "update_last_used", _boom)

        mcp_app = create_http_app(allowed_origins=[])
        tc = _mounted_test_client(mcp_app)
        tc.headers.update(_mcp_headers(TOKEN))
        with tc:
            r = tc.post("/mcp", json={"jsonrpc": "2.0",
                                      "method": "tools/list", "id": 1})
            assert r.status_code == 200, (
                f"a {outcome} telemetry write failed the REQUEST — telemetry "
                f"must never gate auth: {r.text}")

        key_id = supabase_fake.tables["api_keys"][0]["id"]
        assert calls == [key_id], (
            f"expected exactly one armed telemetry attempt for {key_id!r}, got "
            f"{calls!r} — the write path did not run, so this witness would "
            "pass vacuously")
        assert key_id not in auth_mod._LAST_USED_SEEN, (
            f"a {outcome} telemetry write left {key_id!r} marked as bumped, so "
            "the next resolution sits out a whole window in which nothing was "
            "written — the release arm did not fire")
        assert auth_mod.last_used_due(key_id) is True, (
            "the credential was not admitted again after a failed write")

    def test_mcp_registry_only_key_401(self, monkeypatch, supabase_fake):
        """E2E-7-negative: registry-only key → 401 JSON-RPC on MCP."""
        _enable_supabase(monkeypatch, supabase_fake)  # no key rows at all
        mcp_app = create_http_app(allowed_origins=[])
        tc = _mounted_test_client(mcp_app)
        tc.headers.update(_mcp_headers(TOKEN))
        with tc:
            r = tc.post("/mcp", json={"jsonrpc": "2.0", "method": "tools/list", "id": 1})
            assert r.status_code == 401
            body = _parse_sse_json(r)
            assert body is not None and "error" in body
            assert "tt_" in body["error"]["message"]

    def test_mcp_revoked_key_401(self, monkeypatch, supabase_fake):
        _enable_supabase(monkeypatch, supabase_fake)
        supabase_fake.seed("api_keys",
                           [_key_row(revoked_at="2026-08-01T00:00:00Z")])
        mcp_app = create_http_app(allowed_origins=[])
        tc = _mounted_test_client(mcp_app)
        tc.headers.update(_mcp_headers(TOKEN))
        with tc:
            r = tc.post("/mcp", json={"jsonrpc": "2.0", "method": "tools/list", "id": 1})
            assert r.status_code == 401

    def test_mcp_supabase_error_503_fail_closed(self, monkeypatch):
        """A Supabase error is a 503 JSON-RPC — never 200, never a registry
        fallback."""
        import tortoise.supabase_control as sc
        monkeypatch.setenv("SUPABASE_URL", "https://test.supabase.co")
        monkeypatch.setenv("SUPABASE_SERVICE_ROLE_KEY", "svc_role_key_test")
        monkeypatch.setattr(sc, "get_control_plane", lambda: ErrorControlPlane())
        mcp_app = create_http_app(allowed_origins=[])
        tc = _mounted_test_client(mcp_app)
        tc.headers.update(_mcp_headers(TOKEN))
        with tc:
            r = tc.post("/mcp", json={"jsonrpc": "2.0", "method": "tools/list", "id": 1})
            assert r.status_code == 503
            body = _parse_sse_json(r)
            assert body is not None and "error" in body

    def test_mcp_supabase_mode_never_touches_registry(self, monkeypatch,
                                                      supabase_fake):
        """In Supabase mode the middleware must not construct the registry SDK
        (its apikey_verify would 503 on a registry-only key)."""
        import tortoise.mcp_auth as ma
        supabase_fake.seed("api_keys", [_key_row()])
        _enable_supabase(monkeypatch, supabase_fake)
        called = []

        orig = ma.OrgResolutionMiddleware._get_registry_sdk

        def _boom(self):
            called.append(True)
            raise AssertionError("registry SDK must not be used in Supabase mode")

        ma.OrgResolutionMiddleware._get_registry_sdk = _boom
        try:
            mcp_app = create_http_app(allowed_origins=[])
            tc = _mounted_test_client(mcp_app)
            tc.headers.update(_mcp_headers(TOKEN))
            with tc:
                r = tc.post("/mcp", json={"jsonrpc": "2.0", "method": "tools/list", "id": 1})
                assert r.status_code == 200, r.text
            assert called == []
        finally:
            ma.OrgResolutionMiddleware._get_registry_sdk = orig


# ── #1855: per-team mint lock (cap integrity under concurrency) ─────────────

class TestSessionKeyMintConcurrency:
    """#1855 — the session-key mint critical section (cap read → revoke →
    recheck → insert) runs under a per-team in-process lock (_org_mint_lock
    in hosted_api). The load-bearing pair is test_supabase_mint_blocks_while_
    team_lock_held + the lock mechanics tests (they FAIL if the with-lock
    wrapping is removed); the gather E2E tests are regression guards for the
    cap invariant (an all-sync section serializes on one event loop with or
    without the lock — they catch a future await being introduced into the
    section)."""

    @pytest.fixture
    def authed_user(self):
        app.dependency_overrides[get_current_user] = lambda: {"user_id": _USER1}
        yield
        app.dependency_overrides.pop(get_current_user, None)

    def test_team_mint_lock_serializes_same_team(self):
        """The lock is mutually exclusive — a second mint for the SAME team
        blocks until the first releases (deterministic: a non-blocking
        acquire must fail while held and succeed after release)."""
        import threading

        from tortoise.hosted_api import _org_mint_lock

        lock = _org_mint_lock("team-lock-same")
        inside = threading.Event()
        release = threading.Event()

        def worker():
            with lock:
                inside.set()
                release.wait(timeout=5)

        t = threading.Thread(target=worker, daemon=True)
        t.start()
        assert inside.wait(timeout=5), "worker never entered the critical section"
        assert not lock.acquire(blocking=False), \
            "lock NOT held while worker is inside"
        release.set()
        t.join(timeout=5)
        assert lock.acquire(blocking=False), \
            "lock NOT released after worker exited"
        lock.release()

    def test_team_mint_lock_isolates_different_teams(self):
        """Locks are per-TEAM — a mint for team A never blocks team B."""
        from tortoise.hosted_api import _org_mint_lock

        lock_a = _org_mint_lock("team-lock-iso-a")
        lock_b = _org_mint_lock("team-lock-iso-b")
        assert lock_a is not lock_b
        with lock_a:
            assert lock_b.acquire(blocking=False), \
                "team B's mint blocked by team A's lock"
            lock_b.release()
        # cache is stable: same team → same lock object
        assert _org_mint_lock("team-lock-iso-a") is lock_a

    def test_supabase_mint_blocks_while_team_lock_held(self, monkeypatch,
                                                       rest_client,
                                                       authed_user):
        """The SUPABASE mint actually wraps its critical section in the
        per-team lock: a mint for a team whose lock is HELD by the test
        blocks (cannot even reach the cap read) until the lock is released.
        Fails if the with-lock wrapping is ever removed."""
        import asyncio
        import threading

        import tortoise.hosted_api as ha
        from tortoise.hosted_api import _org_mint_lock

        async def _noop(*_a, **_k):
            return None

        _, fake = rest_client
        tid = "team-free-001"
        fake.seed("org_memberships",
                  [_membership_row(user_id=_USER1, org_id=tid)])
        # the mint's post-insert side effects run OUTSIDE the lock and need a
        # real request object — no-op them (we drive the mint directly).
        monkeypatch.setattr(ha, "_async_audit", _noop)
        monkeypatch.setattr(ha, "_abuse_evaluate_keys", _noop)

        lock = _org_mint_lock(tid)
        lock.acquire()
        done = threading.Event()
        outcome = {}

        def _mint():
            try:
                asyncio.run(ha._session_key_supabase(
                    {"purpose": "recovery"}, None, {"user_id": _USER1}))
                outcome["ok"] = True
            except Exception as e:
                outcome["err"] = repr(e)
            done.set()

        t = threading.Thread(target=_mint, daemon=True)
        # ⛔ The `try` opens IMMEDIATELY after the acquire — before `t.start()`,
        # which can raise `RuntimeError: can't start new thread` on a loaded
        # box. This is a PROCESS-GLOBAL lock (`_ORG_MINT_LOCKS`), so ANY failure
        # between acquire and release leaves it held for the rest of the pytest
        # process and every later mint for this team blocks forever. Measured
        # 2026-10-19 (main run 39264762684 `test (a)`, plus 39235544056 /
        # 39254836130 / 39255746368 on `test (c)`): exactly that deadlock was
        # the whole 20m watchdog — a 23.5m job that owned `ci_crit_med` on main.
        # A failing assertion must not be able to take the shard with it.
        try:
            t.start()
            assert not done.wait(timeout=0.75), \
                f"mint proceeded while the team lock was held (wrapping missing?): {outcome}"
        finally:
            lock.release()
        assert done.wait(timeout=10), "mint blocked forever after lock release"
        assert outcome.get("ok") is True, f"mint failed after release: {outcome}"
        assert len(fake.tables["api_keys"]) == 1

    def test_supabase_held_team_lock_refuses_instead_of_hanging(
            self, monkeypatch, rest_client, authed_user):
        """The SUPABASE lane's held lock must also FAIL CLOSED (503), bounded.

        The registry lane has the behavioural twin in
        `test_session_key_http.py`; without this, the bounded acquire could be
        reverted on ONE lane and every behavioural guard would stay green
        (`test_no_bare_mint_lock_scope_entry` is the static net across both).

        Mutation: `with _org_mint_lock(tid)` instead of
        `async with _org_mint_lock_bounded(tid)` here and this hangs until its
        `--timeout` mark rather than returning the refusal.
        """
        import asyncio

        from fastapi import HTTPException

        import tortoise.hosted_api as ha
        from tortoise.hosted_api import _ORG_MINT_LOCK_MESSAGE, _org_mint_lock

        async def _noop(*_a, **_k):
            return None

        _, fake = rest_client
        tid = "team-free-001"
        fake.seed("org_memberships",
                  [_membership_row(user_id=_USER1, org_id=tid)])
        monkeypatch.setattr(ha, "_async_audit", _noop)
        monkeypatch.setattr(ha, "_abuse_evaluate_keys", _noop)
        monkeypatch.setattr(ha, "_ORG_MINT_LOCK_TIMEOUT_S", 0.25)

        lock = _org_mint_lock(tid)
        lock.acquire()
        try:
            with pytest.raises(HTTPException) as exc:
                asyncio.run(ha._session_key_supabase(
                    {"purpose": "recovery"}, None, {"user_id": _USER1}))
        finally:
            lock.release()
        assert exc.value.status_code == 503, exc.value.detail
        assert exc.value.detail == _ORG_MINT_LOCK_MESSAGE, exc.value.detail
        assert (exc.value.headers or {}).get("Retry-After") == "5", \
            exc.value.headers
        # Fail-closed: the refusal wrote nothing.
        assert fake.tables["api_keys"] == []
        # The lock is not poisoned once the holder lets go.
        asyncio.run(ha._session_key_supabase(
            {"purpose": "recovery"}, None, {"user_id": _USER1}))
        assert len(fake.tables["api_keys"]) == 1

    @pytest.mark.timeout(15)
    @pytest.mark.timeout(15)
    def test_lock_released_when_mint_fails_closed(self, rest_client,
                                                  authed_user):
        """A mint that fails CLOSED (402 at cap with nothing rotatable) must
        release the team lock — the next mint (after a slot frees) succeeds
        instead of deadlocking on a leaked lock (per-test timeout: a leaked
        lock would otherwise hang the suite red instead of failing)."""
        tc, fake = rest_client
        tid = "team-free-001"
        fake.seed("org_memberships",
                  [_membership_row(user_id=_USER1, org_id=tid)])
        # cap reached with ONLY the user's own PROVISIONED keys — #750.10 /
        # #1828: provisioned keys are NEVER rotation candidates → 402.
        fake.seed("api_keys", [
            _key_row(id="own-1", created_via="provisioned", created_by=_USER1,
                     lookup_hash="h1", created_at="2026-08-01T00:00:00Z"),
            _key_row(id="own-2", created_via="provisioned", created_by=_USER1,
                     lookup_hash="h2", created_at="2026-08-02T00:00:00Z"),
        ])
        r = tc.post("/v1/session/key", json={"purpose": "recovery"})
        assert r.status_code == 402, r.text
        # free a slot (admin revokes one of the user's own keys)
        fake.tables["api_keys"][0]["revoked_at"] = "2026-08-03T00:00:00Z"
        r = tc.post("/v1/session/key", json={"purpose": "recovery"})
        assert r.status_code == 200, r.text

    def test_concurrent_recovery_mints_stay_at_cap(self, rest_client,
                                                   authed_user):
        """Issue #1855 verification checklist: two CONCURRENT recovery mints
        (real parallel HTTP dispatch via asyncio.gather) never overshoot
        max_api_keys (free = 2). Regression guard — an all-sync section
        serializes on one event loop regardless of the lock, so this catches
        a future await entering the section (the lock then becomes
        load-bearing), not today's interleaving."""
        import asyncio

        from tortoise.hosted_api import app

        _, fake = rest_client
        tid = "team-free-001"
        fake.seed("org_memberships",
                  [_membership_row(user_id=_USER1, org_id=tid)])
        # at cap-1: one OTHER user's recovery key occupies a slot
        fake.seed("api_keys", [
            _key_row(id="other-1", created_via="recovery", created_by=_USER2,
                     lookup_hash="h-other", created_at="2026-08-01T00:00:00Z"),
        ])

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
        active = [k for k in fake.tables["api_keys"]
                  if k.get("org_id") == tid and k.get("revoked_at") is None
                  and k.get("created_via") != "bootstrap"]
        assert len(active) <= 2, \
            f"cap overshot: {len(active)} active non-bootstrap keys"


class TestSessionKeyMintSerialization1879:
    """#1879 — a Supabase session-key mint is ONE `session_key_mint` RPC.

    Migration 20261001000002 opens that RPC with
    ``SELECT id FROM organizations WHERE id = p_org_id FOR NO KEY UPDATE``, so
    the whole cap/revoke/recheck/insert section runs in ONE transaction that
    holds the org row — the serialization point that survives a second worker
    process. The in-process `_org_mint_lock` cannot (each worker has its own
    lock table) and PostgREST cannot (one transaction per HTTP request, so a
    lock taken by a WRAPPER RPC is released before the section runs).

    ⚠️ What these tests can and cannot show: the FakeControlPlane's per-org
    lock MODELS the row lock (acquired and released inside one `rpc()` call,
    exactly like a transaction), so these tests prove the LANE routes through
    one serialized transaction and that the emulation is load-bearing — they
    are not a two-connection Postgres contention test. The SQL itself (lock
    mode, lock scope, re-check order) is covered by the PGlite suite
    `supabase/tests/20260927000001_api_key_mint_serialization.sql`, which is
    single-connection BY CONSTRUCTION and therefore also cannot show
    contention.
    """

    @pytest.fixture
    def authed_user(self):
        app.dependency_overrides[get_current_user] = lambda: {"user_id": _USER1}
        yield
        app.dependency_overrides.pop(get_current_user, None)

    def test_mint_routes_through_one_rpc_and_no_direct_row_write(
            self, monkeypatch, rest_client, authed_user):
        """The mint is ONE RPC and touches api_keys through NO direct
        PostgREST write. Pre-#1879 the section was a Python check-then-act
        (GET count → PATCH revoke → POST insert): four separate requests, each
        its own transaction, so two workers could both pass the count and both
        insert. Fails if the lane ever goes back to direct api_keys writes.
        """
        tc, fake = rest_client
        tid = "team-free-001"
        fake.seed("org_memberships", [_membership_row(user_id=_USER1, org_id=tid)])
        fake.tables["api_keys"] = []

        direct_writes: list[str] = []
        orig_query = fake.query

        def _spy(table, *, method="GET", **kw):
            if table == "api_keys" and method in ("POST", "PATCH", "DELETE"):
                direct_writes.append(method)
            return orig_query(table, method=method, **kw)

        monkeypatch.setattr(fake, "query", _spy)
        r = tc.post("/v1/session/key", json={"purpose": "recovery"})
        assert r.status_code == 200, r.text

        rpcs = [fn for fn, _ in fake.rpc_calls]
        assert rpcs.count("session_key_mint") == 1, (
            f"the mint must be exactly ONE session_key_mint RPC, got: {rpcs}")
        assert direct_writes == [], (
            f"the mint still writes api_keys through direct PostgREST "
            f"requests ({direct_writes}) — that is the racy shape #1879 "
            f"replaces (each request its own transaction)")
        # the RPC really is the writer: the returned plaintext resolves to the
        # row it created (lookup_hash + created_via + created_by parity).
        assert len(fake.tables["api_keys"]) == 1
        row = fake.tables["api_keys"][0]
        assert row["lookup_hash"] == lookup_hash(r.json()["key"])
        assert row["created_by"] == _USER1
        assert row["created_via"] == "recovery"
        assert row["revoked_at"] is None

    def test_two_concurrent_mints_serialize_and_never_overshoot_cap(
            self, supabase_fake):
        """A REAL two-thread interleave at the transaction seam: two mints for
        the SAME org, cap=2, with two OTHER users' live keys occupying both
        slots. Both must take the 'revoke the oldest OTHER key' path (the
        losing interleaving when unserialized is: both read count=2, both pick
        the SAME oldest key, both revoke it — the second revoke frees nothing
        — both re-check and still see a free slot, and both insert → cap+1).

        The rendezvous runs INSIDE the emulated transaction (org lock held), so
        an unserialized critical section is detected directly (two threads
        inside at once) rather than inferred from a count. Mutation: make
        `FakeControlPlane._mint_org_lock` hand out a fresh lock per call (i.e.
        no serialization) → `overlaps` becomes non-empty and this fails.
        """
        import threading
        import time

        fake = supabase_fake
        tid = "team-free-001"
        fake.seed("org_memberships", [_membership_row(user_id=_USER1, org_id=tid)])
        fake.seed("api_keys", [
            _key_row(id="other-old", created_via="recovery", created_by=_USER2,
                     lookup_hash="h-old", created_at="2026-08-01T00:00:00Z"),
            _key_row(id="other-new", created_via="recovery", created_by=_USER2,
                     lookup_hash="h-new", created_at="2026-08-02T00:00:00Z"),
        ])

        inside = threading.Event()
        overlaps: list[str] = []

        def _rendezvous():
            # inside the transaction, holding the org row
            if inside.is_set():
                overlaps.append("second thread inside the critical section")
            inside.set()
            time.sleep(0.05)  # widen the window a non-serialized impl exploits
            inside.clear()

        fake.mint_rendezvous = _rendezvous
        results: list[object] = []
        errors: list[str] = []

        def _mint(i: int):
            try:
                results.append(fake.rpc_value("session_key_mint", {
                    "p_org_id": tid,
                    "p_user_id": _USER1,
                    "p_purpose": "recovery",
                    "p_key_id": f"session-{i}",
                    "p_lookup_hash": f"h-session-{i}",
                    "p_key_prefix": f"tt_session{i}"[:10],
                    "p_created_at": f"2026-08-1{i}T00:00:00Z",
                    "p_expires_at": None,
                    "p_max_api_keys": 2,
                    "p_bootstrap_cap": 3,
                }))
            except Exception as e:  # pragma: no cover - diagnostic only
                errors.append(repr(e))

        threads = [threading.Thread(target=_mint, args=(i,), daemon=True)
                   for i in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)
        assert not any(t.is_alive() for t in threads), "a mint thread hung"

        assert errors == [], errors
        assert len(results) == 2, results
        assert overlaps == [], (
            "two mints were inside the critical section at once — the "
            "per-org serialization point is gone")
        # and the cap INVARIANT, which is what the serialization buys. The
        # serialized outcome is DETERMINISTIC: each mint finds a live OTHER key
        # (other-old, then other-new) and takes the revoke path, so both succeed
        # and exactly the two new keys survive.
        live = [k for k in fake.tables["api_keys"]
                if k.get("org_id") == tid and k.get("revoked_at") is None
                and k.get("created_via") != "bootstrap"]
        assert len(live) <= 2, (
            f"cap overshot under concurrent mints: {len(live)} live keys "
            f"(ids={[k['id'] for k in live]})")
        assert {k["id"] for k in live} == {"session-0", "session-1"}, (
            "both serialized mints must take the 'revoke the oldest OTHER key' "
            f"path and land their own key: live={sorted(k['id'] for k in live)}")
        # ...and neither fell through to the ROTATION branch (which reports
        # rotated=True): this pins that the interleave really exercises the
        # `others` branch — the branch that loses the race when unserialized.
        assert results == [{"rotated": False, "rotated_key_prefix": None}] * 2, results

    def test_at_cap_others_revoke_emits_no_phantom_key_create_event(
            self, rest_client, authed_user):
        """#1879 P2(a) pin: the at-cap `others`-branch mint emits exactly ONE
        `key_create` abuse event — for the key it CREATED, and NONE for the row
        it REVOKED. The real trigger is `AFTER INSERT ON public.api_keys` only
        (0015_abuse_events.sql), so a revoke is not a create.
        `_abuse_evaluate_keys` consumes these events, so a phantom event would
        silently inflate key_create telemetry.

        Mutation pin: re-adding `self._trigger_key_create(org_id,
        others[0]["id"], None)` after the revoke in
        `FakeControlPlane.session_key_mint` makes the count 2 and this REDs.
        """
        tc, fake = rest_client
        tid = "team-free-001"
        fake.seed("org_memberships",
                  [_membership_row(user_id=_USER1, org_id=tid)])
        # free tier max_api_keys == 2: two OTHER live keys fill the cap, so the
        # mint MUST take the `others` revoke path.
        fake.seed("api_keys", [
            _key_row(id="other-old", created_via="recovery", created_by=_USER2,
                     lookup_hash="h-old", created_at="2026-08-01T00:00:00Z"),
            _key_row(id="other-new", created_via="recovery", created_by=_USER2,
                     lookup_hash="h-new", created_at="2026-08-02T00:00:00Z"),
        ])
        r = tc.post("/v1/session/key", json={"purpose": "recovery"})
        assert r.status_code == 200, r.text

        created = next(k for k in fake.tables["api_keys"]
                       if k.get("lookup_hash") == lookup_hash(r.json()["key"]))
        assert created["id"] != "other-old"
        revoked = next(k for k in fake.tables["api_keys"]
                       if k["id"] == "other-old")
        assert revoked["revoked_at"] is not None, (
            "this test is only meaningful if the mint really took the "
            "others-branch revoke")

        events = [e for e in fake.tables.get("abuse_events", [])
                  if e.get("event_type") == "key_create"]
        assert len(events) == 1, (
            f"the revoke path emitted a phantom key_create event: {events}")
        assert events[0]["key_id"] == created["id"], (
            f"the single key_create event must name the CREATED key "
            f"({created['id']}), got {events[0]}")
        assert all(e["key_id"] != "other-old" for e in events), events


def test_the_client_seam_turns_a_wait_bound_refusal_into_an_inconclusive_skip(
        monkeypatch):
    """#8802: the deterministic refusal pin for this module's client seams.

    No load and no wall-clock wait: the bound is forced to 0 s, so the refusal
    comes from the REAL ``WaitBoundMiddleware``. ``POST /v1/session/key`` is the
    route the concurrency legs read and it is not exempt from the bound. The
    plain-client control is the non-vacuity leg — it is the exact
    ``assert 504 == 200`` shape this conversion removes, and it goes RED if
    the route is ever exempted (the middleware stops refusing, so the
    control's 504 assertion fails).

    ONE client in this module stays plain, declared in
    `test_verdict_contract.py::_CONVERTED_CLIENT_SEAMS`: ``_mounted_test_client``
    wraps a local ``Mount("/mcp", ...)`` parent that carries no
    ``WaitBoundMiddleware``, so the REST 504 arm cannot reach it. (The MCP
    seam's own refusal is answered **200** with an error envelope —
    ``mcp_server._await_under_mcp_wait_bound`` — and a bare
    ``assert status_code == 200`` PASSES on that; that is the false-PASS arm,
    #8763's subject, and this file makes no ``tools/call`` request at all.)
    """
    from fastapi.testclient import TestClient

    from tortoise import mcp_auth
    from tortoise.hosted_api import _TRANSPORT_WAIT_BOUND_EXEMPT

    route = ("POST", "/v1/session/key")
    assert route not in _TRANSPORT_WAIT_BOUND_EXEMPT
    monkeypatch.setattr(mcp_auth, "_TRANSPORT_WAIT_BOUND_S", 0.0)
    with TestClient(app) as raw:
        assert raw.post("/v1/session/key", json={}).status_code == 504
    with verdict_client(app) as tc, pytest.raises(pytest.skip.Exception) as excinfo:
        tc.post("/v1/session/key", json={})
    message = str(excinfo.value)
    assert "INCONCLUSIVE [#5049]" in message
    assert "POST /v1/session/key answered" in message
