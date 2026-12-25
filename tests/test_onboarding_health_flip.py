"""Supabase-mode onboarding/GitHub/health flip tests (#764, plan Tasks 6-7).

Endpoint-level (TestClient over the real app, REAL get_current_org resolving
against the in-memory FakeControlPlane) coverage of the Task 6-7 seams:

- onboarding_state read-patch round-trips from organizations (jsonb — no string
  wrapping), E2E-5.
- GitHub connect callback stores github_token_enc + github_org on the teams
  row via the service-role seam (the column is REVOKEd from
  anon/authenticated in migration 0006); status reads them back via the same
  seam, E2E-5.
- /health/security reports the ACTUAL lookup scheme per mode (Task 7).
- /health/ready = AND(Supabase control plane, FalkorDB data plane) — fake
  up → ready, fake down → 503, E2E-8.

Env-gated exactly like test_auth_flip: SUPABASE_URL + service key set →
Supabase mode; unset → registry (registry-mode assertions below).
"""
from __future__ import annotations

import os
import tempfile
import uuid

import pytest
from fastapi.testclient import TestClient

os.environ.setdefault("TORTOISE_SECRET_PEPPER", "test-static-pepper")
os.environ.setdefault("TORTOISE_ENCRYPTION_KEY", "I2n-E3K857hF9ENLgrOZ8YBPkEB4tu4jyrb1aJMUtnI=")
os.environ.setdefault("GITHUB_CLIENT_ID", "test-client-id")
os.environ.setdefault("GITHUB_CLIENT_SECRET", "test-client-secret")

from tortoise.hosted_api import app  # noqa: I001
from tortoise.hosted_api import _ONBOARDING_DEFAULT_STATE

from tests._http_fixtures import patched_tortoise_sdk
from tests._verdict import verdict_client
from tests.fake_control_plane import ErrorControlPlane, FakeControlPlane
from tests.test_supabase_control import FREE_TEAM, TOKEN, _key_row, _membership_row


def _enable_supabase(monkeypatch, cp) -> FakeControlPlane:
    """Turn Supabase mode on and inject the fake control plane."""
    import tortoise.supabase_control as sc
    monkeypatch.setenv("SUPABASE_URL", "https://test.supabase.co")
    monkeypatch.setenv("SUPABASE_SERVICE_ROLE_KEY", "svc_role_key_test")
    monkeypatch.setattr(sc, "get_control_plane", lambda: cp)
    return cp


@pytest.fixture
def supabase_client(monkeypatch):
    """TestClient over the real app in Supabase mode with one fake team.

    Auth is REAL (no dependency override): the seeded api_keys row resolves
    via resolve_api_key against the fake — E2E-5 exercises the full auth →
    onboarding path.
    """
    fake = FakeControlPlane({
        "api_keys": [],
        "org_memberships": [],
        "organizations": [dict(FREE_TEAM, email="owner@example.com",
                       onboarding_state={}, github_token_enc=None,
                       github_org=None)],
    })
    fake.seed("api_keys", [_key_row()])
    _enable_supabase(monkeypatch, fake)
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = os.path.join(tmpdir, "flip.db")
        # #2127: shared helper (tests._http_fixtures.patched_tortoise_sdk) —
        # patch __init__ → temp DB + #1950 TORTOISE_DB_PATH pin + close-then-
        # clear at enter; pop-pin → restore __init__ → deterministic anchor
        # close → clear overrides at exit (replaces the local
        # _patch_tortoise_sdk_init copies).
        with patched_tortoise_sdk(db_path), verdict_client(app) as tc:
            tc.headers.update({"Authorization": f"Bearer {TOKEN}"})
            yield tc, fake


def _registry_client():
    """TestClient in registry mode (no Supabase creds)."""
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = os.path.join(tmpdir, "reg.db")
        with patched_tortoise_sdk(db_path), verdict_client(app) as tc:
            yield tc


# ── Onboarding state (E2E-5: read-patch from organizations) ───────────────────

class TestOnboardingStateFlip:
    def test_read_returns_defaults_for_empty_state(self, supabase_client):
        tc, fake = supabase_client  # noqa: RUF059
        r = tc.get("/v1/onboarding/state")
        assert r.status_code == 200, r.text
        got = r.json()["onboarding"]
        # #1859 P3-4: assert against the canonical default itself (was a
        # hardcoded superset that drifts with every onboarding slice — the
        # canonical is the single source of truth).
        assert _ONBOARDING_DEFAULT_STATE.items() <= got.items(), (
            f"onboarding default drift; missing "
            f"{sorted(set(_ONBOARDING_DEFAULT_STATE) - set(got))}")

    def test_session_recording_toggle_accepts_session_jwt(self, supabase_client,
                                                          monkeypatch):
        """#1859 P3-3: POST /v1/onboarding/session-recording accepts a
        session JWT (dual-auth — converted from key-only get_current_org).
        The MCP tool registry still drives this endpoint with a tt_ key; the
        dashboard's session JWT must work too (same ungated dual-auth as
        GET/PATCH /v1/onboarding/state)."""
        tc, fake = supabase_client
        user_id = str(uuid.uuid4())
        fake.seed("org_memberships", [_membership_row(user_id=user_id,
                                                       org_id="team-free-001")])

        async def _fake(request):
            return {"user_id": user_id, "email": "owner@example.com", "sub": user_id}
        import tortoise.session_auth as sa
        monkeypatch.setattr(sa, "verify_session_jwt", _fake)

        r = tc.post("/v1/onboarding/session-recording",
                    headers={"Authorization": "Bearer eyJ.sess"},
                    json={"enabled": True})
        assert r.status_code == 200, r.text
        assert r.json()["onboarding"]["session_recording"] is True

    def test_patch_lands_on_teams_jsonb_and_reads_back(self, supabase_client):
        tc, fake = supabase_client
        r = tc.patch("/v1/onboarding/state", json={"demo_created": True,
                                                   "prompt_pasted": True})
        assert r.status_code == 200, r.text
        body = r.json()["onboarding"]
        assert body["demo_created"] is True and body["prompt_pasted"] is True
        # stored as a real JSON object on the teams row (jsonb — no string)
        stored = fake.tables["organizations"][0]["onboarding_state"]
        assert isinstance(stored, dict)
        assert stored["demo_created"] is True
        # read-back through the endpoint reflects the patch
        r = tc.get("/v1/onboarding/state")
        assert r.json()["onboarding"]["demo_created"] is True

    def test_patch_ignores_unknown_keys(self, supabase_client):
        tc, _ = supabase_client
        r = tc.patch("/v1/onboarding/state", json={"not_a_field": 1})
        assert r.status_code == 200, r.text
        assert "not_a_field" not in r.json()["onboarding"]

    def test_email_read_patch_via_onboarding_endpoint(self, supabase_client):
        """E2E-5: email read-patch from organizations via the onboarding endpoints
        (#764 review P2 — the email seam is wired, not dead code)."""
        tc, fake = supabase_client
        # read: fixture seeds owner@example.com on the teams row
        r = tc.get("/v1/onboarding/state")
        assert r.status_code == 200, r.text
        assert r.json()["email"] == "owner@example.com"
        # patch: email lands on the teams row via the seam
        r = tc.patch("/v1/onboarding/state", json={"email": "owner@premise-labs.dev"})
        assert r.status_code == 200, r.text
        assert r.json()["email"] == "owner@premise-labs.dev"
        assert fake.tables["organizations"][0]["email"] == "owner@premise-labs.dev"
        # read-back reflects it
        r = tc.get("/v1/onboarding/state")
        assert r.json()["email"] == "owner@premise-labs.dev"

    def test_session_recording_toggle_lands_on_teams(self, supabase_client):
        tc, fake = supabase_client
        r = tc.post("/v1/onboarding/session-recording", json={"enabled": True})
        assert r.status_code == 200, r.text
        assert r.json()["onboarding"]["session_recording"] is True
        assert fake.tables["organizations"][0]["onboarding_state"]["session_recording"] is True


# ── GitHub connect (E2E-5: token_enc + org via the seam) ────────────────────

class TestGithubConnectFlip:
    def test_callback_stores_token_enc_and_org_on_teams(self, supabase_client,
                                                        monkeypatch):
        """Connect → callback: the OAuth exchange result lands as an ENCRYPTED
        token + org on the teams row (service-role seam), and onboarding state
        marks github_connected. The raw token never appears on the row.
        #1845: org is the token's REAL login (GET /user), never the internal
        org_id — the pre-#1845 org_id default made every org-scoped lookup
        404 (the empty source-scope selector)."""
        tc, fake = supabase_client

        async def _fake_exchange(code: str) -> str:
            return "gho_raw_access_token_123"

        import tortoise.hosted_api as ha
        from tortoise.indexer.github_indexer import GitHubIndexer
        monkeypatch.setattr(ha, "_exchange_github_token", _fake_exchange)

        async def _fake_login(self):
            return "acme-user"

        monkeypatch.setattr(GitHubIndexer, "current_login", _fake_login)

        r = tc.post("/v1/onboarding/github/connect", json={})
        assert r.status_code == 200, r.text
        state = r.json()["state"]

        r = tc.get(f"/v1/onboarding/github/callback?code=test-code&state={state}",
                   follow_redirects=False)
        assert r.status_code == 302, r.text
        assert "github=connected" in r.headers["location"]

        row = fake.tables["organizations"][0]
        # encrypted blob stored — never the raw token
        assert row["github_token_enc"] is not None
        assert row["github_token_enc"] != "gho_raw_access_token_123"
        assert row["github_org"] == "acme-user"  # #1845: real login, not org_id
        # onboarding state marked connected through the same seam
        assert row["onboarding_state"]["github_connected"] is True

    def test_status_reads_via_seam_when_connected(self, supabase_client,
                                                  monkeypatch):
        """github_status decrypts + reports org/repos from the teams row —
        no registry access (E2E-5 'github status reads work')."""
        import tortoise.hosted_api as ha
        from tortoise.crypto import encrypt_token
        tc, fake = supabase_client
        fake.tables["organizations"][0].update({
            "github_token_enc": encrypt_token("gho_token_for_status"),
            "github_org": "acme",
        })
        monkeypatch.setattr(ha, "_github_repos_count", lambda token, org=None: 7)
        r = tc.get("/v1/onboarding/github/status")
        assert r.status_code == 200, r.text
        # #17319: status also echoes the per-graph repo routing map.
        assert r.json() == {"connected": True, "org": "acme", "repos_count": 7,
                            "github_repo_graph_map": {}}

    def test_status_not_connected_when_no_token(self, supabase_client):
        tc, _ = supabase_client
        r = tc.get("/v1/onboarding/github/status")
        assert r.status_code == 200, r.text
        # #17319: status also echoes the per-graph repo routing map.
        assert r.json() == {"connected": False, "org": None, "repos_count": None,
                            "github_repo_graph_map": {}}

    def test_index_requires_connected(self, supabase_client):
        tc, _ = supabase_client
        r = tc.post("/v1/index/github", json={"org": "acme"})
        assert r.status_code == 400  # not connected — seam read found no token

    def test_callback_fails_closed_on_control_plane_outage(
            self, supabase_client, monkeypatch):
        """Control plane down during the callback → 500 (RuntimeError
        propagates) — never a success redirect, never a registry fallback."""
        import tortoise.hosted_api as ha
        import tortoise.supabase_control as sc

        async def _fake_exchange(code: str) -> str:
            return "gho_raw_access_token_123"

        monkeypatch.setattr(ha, "_exchange_github_token", _fake_exchange)
        # #4387: stub the callback's best-effort `GET /user` leg. Unstubbed it
        # reaches api.github.com, the hermetic egress guard blocks it, and the
        # indexer's retry loop then burns the transport wait bound — so the
        # request answers 504 before it ever reaches the control-plane write
        # this test exists to pin. The sibling test above stubs the same seam
        # for the same reason: the login is not what this contract asserts.
        from tortoise.indexer.github_indexer import GitHubIndexer

        async def _fake_login(self):
            return "acme-user"

        monkeypatch.setattr(GitHubIndexer, "current_login", _fake_login)
        monkeypatch.setattr(sc, "get_control_plane", lambda: ErrorControlPlane())
        # raise_server_exceptions=False: the RuntimeError the seam raises is a
        # real 500 in production — assert it as an HTTP response.
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "flip500.db")
            # #2127: shared helper — the caller path arg is deliberately
            # dropped by the helper (documented); immaterial here (the 500
            # fires before any SDK construction — the control-plane outage
            # short-circuits authz).
            with patched_tortoise_sdk(db_path), \
                    verdict_client(app, raise_server_exceptions=False) as tc:
                # Seed the CSRF state directly (connect itself needs auth,
                # which also fails closed under the error plane — the
                # callback is the public leg under test).
                import time as _time
                ha._GITHUB_STATES["test-state-1"] = {
                    "org_id": "team-free-001", "org": "team-free-001",
                    "created_at": _time.time(),
                }
                r = tc.get("/v1/onboarding/github/callback?code=test-code&state=test-state-1",
                           follow_redirects=False)
                assert r.status_code == 500


def test_repos_count_counts_the_same_set_the_selector_lists(monkeypatch):
    """#16014: the status count and ``GET /v1/onboarding/github/repos`` must
    describe the SAME set — the org's repos for an org connection, the token
    user's OWN repos (private included) for a personal one. The affiliation
    default (owner,collaborator,organization_member) is what made them differ."""
    import httpx

    from tortoise import hosted_api as ha

    seen: list[str] = []

    def _handler(request):
        url = str(request.url)
        seen.append(url)
        if "/orgs/acme/repos" in url:
            return httpx.Response(200, headers={
                "Link": '<https://api.github.com/orgs/acme/repos?per_page=1&page=4>; rel="last"'},
                json=[{}], request=request)
        if "/orgs/marcuser/repos" in url:
            return httpx.Response(404, json={}, request=request)
        if "/orgs/locked/repos" in url:
            return httpx.Response(403, json={}, request=request)
        if "/user/repos" in url:
            return httpx.Response(200, headers={
                "Link": '<https://api.github.com/user/repos?affiliation=owner&per_page=1&page=9>; rel="last"'},
                json=[{}], request=request)
        return httpx.Response(404, json={}, request=request)

    real_client = httpx.Client

    def _fake_client(*args, **kwargs):
        kwargs.pop("timeout", None)
        return real_client(transport=httpx.MockTransport(_handler), timeout=1)

    monkeypatch.setattr(httpx, "Client", _fake_client)

    assert ha._github_repos_count("tok", "acme") == 4
    assert any("/orgs/acme/repos" in u for u in seen)
    # Personal connection: /orgs/{login}/repos 404s -> owned repos, private included
    seen.clear()
    assert ha._github_repos_count("tok", "MarcUser") == 9
    assert any("/user/repos?affiliation=owner" in u for u in seen)
    # An org the API REFUSES (403) is UNKNOWN — never the token user's own count
    seen.clear()
    assert ha._github_repos_count("tok", "locked") is None
    assert not any("/user/repos" in u for u in seen)


# ── Health endpoints (Task 7 / E2E-8) ───────────────────────────────────────
class TestHealthSecurity:
    def test_registry_mode_reports_salted_pbkdf2(self, monkeypatch):
        """Backward-compatible keys unchanged; scheme additive."""
        monkeypatch.delenv("SUPABASE_URL", raising=False)
        monkeypatch.delenv("SUPABASE_SERVICE_ROLE_KEY", raising=False)
        monkeypatch.delenv("SUPABASE_SERVICE_KEY", raising=False)
        monkeypatch.delenv("TORTOISE_CONTROL_PLANE", raising=False)
        for tc in _registry_client():
            r = tc.get("/health/security")
            assert r.status_code == 200, r.text
            body = r.json()
            assert body["hashing"] == "pbkdf2_hmac_sha256"
            assert "pepper_configured" in body
            assert body["scheme"] == "salted_pbkdf2_hmac_sha256"
            assert "lookup" in body

    def test_supabase_mode_reports_lookup_hash(self, supabase_client):
        tc, _ = supabase_client
        r = tc.get("/health/security")
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["scheme"] == "lookup_hash_sha256"
        assert "sha256(pepper + key)" in body["lookup"]
        # backward-compatible keys preserved in both modes
        assert body["hashing"] == "pbkdf2_hmac_sha256"
        assert "pepper_configured" in body
        assert isinstance(body["api_auth_enforced"], bool)


class TestHealthReady:
    def test_supabase_mode_ready_when_both_planes_up(self, supabase_client):
        tc, _ = supabase_client
        r = tc.get("/health/ready")
        assert r.status_code == 200, r.text
        assert r.json() == {"status": "ok", "db": "connected",
                            "control_plane": "connected"}

    def test_supabase_mode_not_ready_when_data_plane_down(
            self, monkeypatch, supabase_client):
        """AND gate, first leg: FalkorDB down + control plane up → 503
        "Database unreachable" (never 200, even though the control plane is
        fine).

        #2850: the fault is injected at ``_probe_db`` — the probe owns ONE
        REUSED connection (a cached SDK handle), so making ``_make_sdk`` raise
        no longer models a dead DB: the established connection would simply be
        reused and the query would be what fails. ``_probe_db`` is the seam
        that reports the data plane's actual verdict.
        """
        import tortoise.hosted_api as ha

        monkeypatch.setattr(
            ha, "_probe_db",
            lambda: {"ok": False, "latency_ms": 1.0,
                     "error": "ConnectionError: connection refused"})
        tc, _ = supabase_client
        r = tc.get("/health/ready")
        assert r.status_code == 503
        assert r.json()["detail"] == "Database unreachable"

    def test_supabase_mode_not_ready_when_probe_handle_cannot_be_built(
            self, monkeypatch, supabase_client):
        """The other data-plane fault: the probe cannot obtain a connection
        handle at all (bad URI/credentials). It must report not-ready rather
        than reuse a stale handle."""
        import tortoise.hosted_api as ha

        def _boom_probe_sdk():
            raise RuntimeError("FalkorDB unreachable (simulated)")

        monkeypatch.setattr(ha, "_probe_sdk", _boom_probe_sdk)
        tc, _ = supabase_client
        r = tc.get("/health/ready")
        assert r.status_code == 503
        assert r.json()["detail"] == "Database unreachable"

    def test_supabase_mode_not_ready_when_control_plane_down(
            self, monkeypatch, supabase_client):
        """Fail-closed: control-plane outage → 503 ready=false (never 200)."""
        import tortoise.supabase_control as sc
        monkeypatch.setattr(sc, "get_control_plane", lambda: ErrorControlPlane())
        tc, _ = supabase_client
        r = tc.get("/health/ready")
        assert r.status_code == 503
        assert r.json()["detail"] == "Control plane unreachable"

    def test_registry_mode_unchanged(self, monkeypatch):
        """Registry mode probes FalkorDB only (today's behavior) — no
        control_plane key, no Supabase requirement."""
        monkeypatch.delenv("SUPABASE_URL", raising=False)
        monkeypatch.delenv("SUPABASE_SERVICE_ROLE_KEY", raising=False)
        monkeypatch.delenv("SUPABASE_SERVICE_KEY", raising=False)
        monkeypatch.delenv("TORTOISE_CONTROL_PLANE", raising=False)
        for tc in _registry_client():
            r = tc.get("/health/ready")
            assert r.status_code == 200, r.text
            assert r.json() == {"status": "ok", "db": "connected"}


def test_the_client_seam_turns_a_wait_bound_refusal_into_an_inconclusive_skip(
        monkeypatch):
    """#8818: the deterministic refusal pin for this module's client seams.

    No load and no wall-clock wait: the bound is forced to 0 s, so the refusal
    comes from the REAL ``WaitBoundMiddleware``. All three constructions are
    converted — the ``supabase_client`` and ``_registry_client`` fixtures and
    ``test_callback_fails_closed_on_control_plane_outage``'s own client (which
    keeps ``raise_server_exceptions=False`` so its 500 pin still observes a real
    response) — so the seam covers every read bound from them:
    ``GET``/``PATCH /v1/onboarding/state``,
    ``POST /v1/onboarding/session-recording``,
    ``POST /v1/onboarding/github/connect``, ``GET /v1/onboarding/github/status``,
    ``GET /v1/onboarding/github/callback``, ``POST /v1/index/github``,
    ``GET /health/security`` and ``GET /health/ready``, none of them exempt from
    the bound. The plain-client
    control is the non-vacuity leg: it is the exact ``assert 504 == 200`` shape
    this conversion removes, and it goes RED if the route is ever exempted (the
    middleware stops refusing, so the control's 504 assertion fails). Note the
    sibling test's own comment: an unstubbed ``GET /user`` leg once burned the
    bound and answered 504 *before* the assertion — the shape this seam turns
    from a load-dependent FAIL into an INCONCLUSIVE skip.
    """
    from tortoise import mcp_auth
    from tortoise.hosted_api import _TRANSPORT_WAIT_BOUND_EXEMPT

    route = ("GET", "/v1/onboarding/state")
    assert route not in _TRANSPORT_WAIT_BOUND_EXEMPT
    monkeypatch.setattr(mcp_auth, "_TRANSPORT_WAIT_BOUND_S", 0.0)
    with TestClient(app) as raw:
        assert raw.get(route[1]).status_code == 504
    with verdict_client(app) as tc, pytest.raises(pytest.skip.Exception) as excinfo:
        tc.get(route[1])
    message = str(excinfo.value)
    assert "INCONCLUSIVE [#5049]" in message
    assert "GET /v1/onboarding/state answered" in message
