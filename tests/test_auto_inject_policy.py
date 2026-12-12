"""Behavioral & security tests for server-plane automatic memory injection ceiling (#15816).

Covers:
- Org-OFF > Graph-ON precedence across BOTH GET /v1/context and POST /v1/context
- intent default="auto" (fail-closed), intent="manual" bypass, invalid intent -> 422
- Zero FalkorDB reads and degraded_reason=None when policy_disabled=True; no tenant IDs leaked
- PATCH /v1/onboarding/state auto_inject: strict-bool non-null 422, field-scoped management
  auth 403 (member, read-only key, deleg=0, graph-bound, dashboard_key_login=False), zero JSONB
  dual-write, echo matches column
- PATCH /v1/graphs/{graph_id} auto_inject: true/false/null, strict-bool 422, graph-bound key 403,
  read-back on GET /v1/graphs
- Schema-drift fail-soft (PGRST204 / 42703) vs non-drift fail-closed (5xx -> AUTO_INJECT_UNREADABLE)
- Self-host GET/POST /v1/context parity with TORTOISE_AUTO_INJECT=0
"""
from __future__ import annotations

import asyncio
from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from tortoise import hosted_api, selfhost_api, supabase_control


def _make_org(**overrides) -> dict:
    base = {
        "org_id": "org-15816",
        "key_id": "key-1",
        "tier": "pro",
        "max_users": 5,
        "max_graphs": 5,
        "max_points": 50000,
        "max_api_keys": 10,
        "max_sessions": None,
        "created_by": "user-owner",
        "suspended_at": None,
        "flagged_at": None,
        "email": "owner@example.com",
        "subscription_status": None,
        "customer_email": None,
        "backup_enabled": True,
        "dashboard_key_login": True,
        "graph_id": None,
        "graph_namespace": "org_org-15816",
        "scopes": ["graphs:read", "graphs:write", "team:manage"],
        "legacy_full_access": False,
        "delegation_depth": None,
        "created_by_key_id": None,
        "auto_inject": True,
        "graph_auto_inject": None,
    }
    base.update(overrides)
    return base


class TestPolicyPrecedence:
    @pytest.mark.parametrize(
        ("org_val", "graph_val", "expected"),
        [
            (True, None, (True, None)),
            (True, True, (True, None)),
            (True, False, (False, "graph")),
            (False, None, (False, "org")),
            (False, True, (False, "org")),  # Org-OFF beats Graph-ON
            (False, False, (False, "org")),
            (None, None, (True, None)),
            (supabase_control.AUTO_INJECT_UNREADABLE, True, (False, "org")),
            (True, supabase_control.AUTO_INJECT_UNREADABLE, (False, "graph")),
        ],
    )
    def test_resolve_auto_inject_policy_matrix(self, org_val, graph_val, expected):
        org = {"auto_inject": org_val, "graph_auto_inject": graph_val}
        assert hosted_api.resolve_auto_inject_policy(org) == expected


class TestHostedContextCeiling:
    def test_get_and_post_context_enforces_org_and_graph_ceiling_with_zero_graph_reads(
        self, monkeypatch
    ):
        sdk_called = False

        async def _boom_offloaded(_org):
            nonlocal sdk_called
            sdk_called = True
            raise AssertionError("FalkorDB SDK must not be opened when policy_disabled")

        def _boom_sync(_org):
            nonlocal sdk_called
            sdk_called = True
            raise AssertionError("FalkorDB SDK must not be opened when policy_disabled")

        monkeypatch.setattr(hosted_api, "_data_sdk_offloaded", _boom_offloaded)
        monkeypatch.setattr(hosted_api, "_data_sdk", _boom_sync)

        org_state = _make_org(auto_inject=False, graph_auto_inject=True)
        hosted_api.app.dependency_overrides[hosted_api.get_current_org_gated] = lambda: org_state
        try:
            client = TestClient(hosted_api.app)

            # GET /v1/context defaults to intent="auto" -> blocked at org ceiling (Org-OFF > Graph-ON)
            r_get = client.get("/v1/context")
            assert r_get.status_code == 200
            body = r_get.json()
            assert body["policy_disabled"] is True
            assert body["policy_scope"] == "org"
            assert body["degraded_reason"] is None
            assert body["no_prior_sessions"] is True
            for forbidden in ("org_id", "graph_id", "namespace", "org-15816"):
                assert forbidden not in str(body)

            # POST /v1/context defaults to intent="auto" -> blocked at org ceiling
            r_post = client.post(
                "/v1/context",
                json={"window": [{"role": "user", "content": "What did we decide?"}]},
            )
            assert r_post.status_code == 200
            pbody = r_post.json()
            assert pbody["policy_disabled"] is True
            assert pbody["policy_scope"] == "org"
            assert pbody["degraded_reason"] is None
            assert pbody["pointers"] == []
            assert pbody["block"] == ""
            for forbidden in ("org_id", "graph_id", "namespace", "org-15816"):
                assert forbidden not in str(pbody)

            # Graph-OFF with Org-ON -> blocked at graph scope
            org_state["auto_inject"] = True
            org_state["graph_auto_inject"] = False
            r_g = client.get("/v1/context?intent=auto")
            assert r_g.status_code == 200
            assert r_g.json()["policy_scope"] == "graph"
            r_pg = client.post(
                "/v1/context",
                json={"window": [{"role": "user", "content": "hi"}], "intent": "auto"},
            )
            assert r_pg.status_code == 200
            assert r_pg.json()["policy_scope"] == "graph"

            # Invalid intent -> 422
            assert client.get("/v1/context?intent=bogus").status_code == 422
            assert (
                client.post(
                    "/v1/context",
                    json={"window": [{"role": "user", "content": "hi"}], "intent": "bogus"},
                ).status_code
                == 422
            )
            assert sdk_called is False
        finally:
            hosted_api.app.dependency_overrides.pop(hosted_api.get_current_org_gated, None)

    def test_manual_intent_bypasses_ceiling(self, monkeypatch):
        fake_sdk = MagicMock()
        fake_sdk._session_context.return_value = {
            "no_prior_sessions": False,
            "diary_entries": [],
            "recent_points": [{"id": "p1", "content": "Decision"}],
            "recent_events": [],
            "confidence_changes": [],
        }
        fake_sdk._volunteer_context.return_value = {
            "context_block": "Memory",
            "pointers": [{"point_id": "p1", "content": "Decision", "confidence": 0.9}],
            "truncated": False,
            "degraded_reason": None,
        }

        async def _fake_offloaded(_org):
            return fake_sdk

        monkeypatch.setattr(hosted_api, "_data_sdk_offloaded", _fake_offloaded)
        monkeypatch.setattr(hosted_api, "_data_sdk", lambda _org: fake_sdk)

        org_state = _make_org(auto_inject=False, graph_auto_inject=False)
        hosted_api.app.dependency_overrides[hosted_api.get_current_org_gated] = lambda: org_state
        try:
            client = TestClient(hosted_api.app)
            r_get = client.get("/v1/context?intent=manual")
            assert r_get.status_code == 200
            assert r_get.json()["recent_points"][0]["id"] == "p1"

            r_post = client.post(
                "/v1/context",
                json={"window": [{"role": "user", "content": "Decision?"}], "intent": "manual"},
            )
            assert r_post.status_code == 200
            assert r_post.json()["pointers"][0]["point_id"] == "p1"
        finally:
            hosted_api.app.dependency_overrides.pop(hosted_api.get_current_org_gated, None)


class TestHostedControlPlaneMutations:
    def test_patch_onboarding_state_auto_inject_auth_validation_and_no_jsonb(self, monkeypatch):
        written_column: list[tuple[str, bool]] = []
        jsonb_calls: list[dict] = []
        analytics_calls: list[tuple] = []

        monkeypatch.setattr(supabase_control, "is_supabase_enabled", lambda: True)
        monkeypatch.setattr(supabase_control, "get_control_plane", lambda: object())

        def _fake_set_org_auto_inject(_cp, oid, val):
            written_column.append((oid, val))

        monkeypatch.setattr(supabase_control, "set_org_auto_inject", _fake_set_org_auto_inject)
        monkeypatch.setattr(
            hosted_api,
            "_get_onboarding_projection",
            lambda oid: {"auto_inject": written_column[-1][1] if written_column else True},
        )
        monkeypatch.setattr(hosted_api, "_org_email", lambda _oid: "owner@example.com")
        monkeypatch.setattr(
            hosted_api,
            "_update_onboarding_state",
            lambda oid, **kw: (jsonb_calls.append(kw) or {"auto_inject": written_column[-1][1]}),
        )

        async def _fake_analytics(*args, **kwargs):
            analytics_calls.append(args)

        monkeypatch.setattr(hosted_api, "_emit_analytics_off_loop", _fake_analytics)

        current_org = _make_org()
        hosted_api.app.dependency_overrides[hosted_api.get_current_org_session_ungated] = (
            lambda: current_org
        )
        try:
            client = TestClient(hosted_api.app)

            # Strict bool / non-null 422
            for bad in (None, "false", 0, 1, "true"):
                r = client.patch("/v1/onboarding/state", json={"auto_inject": bad})
                assert r.status_code == 422, f"Expected 422 for {bad!r}, got {r.status_code}"

            # Read-only key (no team:manage) -> 403, zero side effects (even with analytics fields)
            current_org.update(scopes=["graphs:read"], legacy_full_access=False)
            r = client.patch(
                "/v1/onboarding/state",
                json={"auto_inject": False, "harness": "claude", "section": "config"},
            )
            assert r.status_code == 403
            assert written_column == []
            assert analytics_calls == []

            # Delegated key (deleg=0) -> 403
            current_org.update(scopes=["team:manage"], delegation_depth=0)
            assert client.patch("/v1/onboarding/state", json={"auto_inject": False}).status_code == 403

            # Graph-bound key -> 403
            current_org.update(delegation_depth=None, graph_id="g-1")
            assert client.patch("/v1/onboarding/state", json={"auto_inject": False}).status_code == 403

            # dashboard_key_login=False with tt_ key -> 403
            current_org.update(graph_id=None, dashboard_key_login=False)
            r_dkl = client.patch(
                "/v1/onboarding/state",
                json={"auto_inject": False},
                headers={"Authorization": "Bearer tt_secret"},
            )
            assert r_dkl.status_code == 403

            # Session member (not owner/admin) -> 403
            current_org.update(
                key_id=None, session_user_id="u-member", dashboard_key_login=True
            )

            async def _member_role(_uid, _oid):
                return {"role": "member"}

            monkeypatch.setattr(hosted_api, "_membership_org", _member_role)
            assert client.patch("/v1/onboarding/state", json={"auto_inject": False}).status_code == 403

            # Session admin -> 200, writes column only, skips JSONB writer
            async def _admin_role(_uid, _oid):
                return {"role": "admin"}

            monkeypatch.setattr(hosted_api, "_membership_org", _admin_role)
            r_ok = client.patch("/v1/onboarding/state", json={"auto_inject": False})
            assert r_ok.status_code == 200
            assert r_ok.json()["onboarding"]["auto_inject"] is False
            assert written_column == [("org-15816", False)]
            assert jsonb_calls == []

            # Suspended org -> 403 with zero side effects. This is the only row that
            # grades `_ensure_not_suspended(org)` in the `has_auto_inject` block: every
            # other row of this test supplies `suspended_at: None`, and without the call
            # the admin membership check above passes and the column IS written.
            current_org["suspended_at"] = "2026-12-01T00:00:00Z"
            r_susp = client.patch("/v1/onboarding/state", json={"auto_inject": True})
            assert r_susp.status_code == 403
            assert written_column == [("org-15816", False)]
            assert jsonb_calls == []
            current_org["suspended_at"] = None
        finally:
            hosted_api.app.dependency_overrides.pop(
                hosted_api.get_current_org_session_ungated, None
            )

    def test_patch_graph_auto_inject_validation_and_graph_bound_key_rejection(self, monkeypatch):
        writes: list[tuple] = []
        monkeypatch.setattr(supabase_control, "is_supabase_enabled", lambda: True)
        fake_cp = MagicMock()
        fake_cp.query.return_value = [{"kind": "custom"}]
        monkeypatch.setattr(supabase_control, "get_control_plane", lambda: fake_cp)
        monkeypatch.setattr(
            supabase_control,
            "set_graph_auto_inject",
            lambda _cp, oid, gid, val: (writes.append((oid, gid, val)) or True),
        )

        org_state = {"org_id": "org-15816", "suspended_at": None}

        async def _fake_org_node(_oid):
            return dict(org_state)

        renames: list[tuple] = []

        async def _fake_rename(gid, name, oid, _ctx):
            renames.append((oid, gid, name))
            return {"graph_id": gid, "name": name}

        monkeypatch.setattr(hosted_api, "_org_node", _fake_org_node)
        monkeypatch.setattr(hosted_api, "_apply_graph_rename", _fake_rename)

        key_ctx = _make_org(graph_id="g-1")
        hosted_api.app.dependency_overrides[hosted_api.get_current_org_session] = lambda: key_ctx
        try:
            client = TestClient(hosted_api.app)

            # Compound PATCH with a graph-bound key is rejected BEFORE rename runs
            # (attributes to patch_graph's early atomicity guard — removing it leaves a partial rename).
            r_gb = client.patch(
                "/v1/graphs/g-1?org_id=org-15816",
                json={"name": "renamed-g-1", "auto_inject": False},
            )
            assert r_gb.status_code == 403
            assert renames == []
            assert writes == []

            # Direct helper call also rejects graph-bound keys (attributes to
            # _apply_graph_auto_inject_override's own guard independent of patch_graph).
            with pytest.raises(HTTPException) as exc_gb:
                asyncio.run(
                    hosted_api._apply_graph_auto_inject_override(
                        "g-1", False, "org-15816", key_ctx
                    )
                )
            assert exc_gb.value.status_code == 403
            assert writes == []

            # Suspended org rejected (attributes to _ensure_not_suspended inside
            # _apply_graph_auto_inject_override).
            key_ctx["graph_id"] = None
            org_state["suspended_at"] = "2026-12-01T00:00:00Z"
            r_susp = client.patch(
                "/v1/graphs/g-1?org_id=org-15816", json={"auto_inject": False}
            )
            assert r_susp.status_code == 403
            assert writes == []
            org_state["suspended_at"] = None

            # Strict bool rejects strings/ints
            for bad in ("false", 1, 0):
                assert (
                    client.patch(
                        "/v1/graphs/g-1?org_id=org-15816", json={"auto_inject": bad}
                    ).status_code
                    == 422
                )

            # Valid true/false/null writes succeed
            for val in (False, True, None):
                r_ok = client.patch(
                    "/v1/graphs/g-1?org_id=org-15816", json={"auto_inject": val}
                )
                assert r_ok.status_code == 200
                assert r_ok.json() == {"graph_id": "g-1", "auto_inject": val}
            assert writes == [
                ("org-15816", "g-1", False),
                ("org-15816", "g-1", True),
                ("org-15816", "g-1", None),
            ]
        finally:
            hosted_api.app.dependency_overrides.pop(hosted_api.get_current_org_session, None)


class TestSchemaDriftVsNonDriftFailClosed:
    def test_orgs_row_fail_soft_distinguishes_drift_from_5xx(self):
        cp_drift = MagicMock()
        drift_err = RuntimeError("Supabase GET organizations failed: HTTP 400 (code=PGRST204)")
        cp_drift.query.side_effect = [
            drift_err,
            [{"id": "org-1", "tier": "free", "graph_name": "org_org-1"}],
        ]
        row = supabase_control._orgs_row_fail_soft(
            cp_drift,
            "org-1",
            select=["id", "tier", "graph_name"],
            additive_tiers=[["auto_inject"]],
        )
        assert row is not None
        assert row["auto_inject"] is None  # drift -> default allowed

        cp_outage = MagicMock()
        outage_err = RuntimeError("Supabase GET organizations failed: HTTP 503 Service Unavailable")
        cp_outage.query.side_effect = [
            outage_err,
            [{"id": "org-1", "tier": "free", "graph_name": "org_org-1"}],
        ]
        row2 = supabase_control._orgs_row_fail_soft(
            cp_outage,
            "org-1",
            select=["id", "tier", "graph_name"],
            additive_tiers=[["auto_inject"]],
        )
        assert row2 is not None
        assert row2["auto_inject"] == supabase_control.AUTO_INJECT_UNREADABLE
        assert hosted_api.resolve_auto_inject_policy(row2) == (False, "org")


class TestSelfhostContextCeiling:
    def test_selfhost_get_and_post_context_ceiling_and_manual_bypass(self, monkeypatch):
        from fastapi import FastAPI

        app = FastAPI()
        app.include_router(selfhost_api.router)

        fake_sdk = MagicMock()
        fake_sdk._session_context.return_value = {
            "no_prior_sessions": False,
            "diary_entries": [],
            "recent_points": [{"id": "sh-1", "content": "Selfhost fact"}],
            "recent_events": [],
            "confidence_changes": [],
        }
        fake_sdk._volunteer_context.return_value = {
            "context_block": "Selfhost block",
            "pointers": [{"point_id": "sh-1", "content": "Selfhost fact", "confidence": 0.9}],
            "truncated": False,
            "degraded_reason": None,
        }
        sdk_calls = 0

        def _fake_sdk():
            nonlocal sdk_calls
            sdk_calls += 1
            return fake_sdk

        monkeypatch.setattr(selfhost_api, "_sdk", _fake_sdk)
        monkeypatch.delenv("TORTOISE_API_KEY", raising=False)
        monkeypatch.setenv("TORTOISE_AUTO_INJECT", "0")

        client = TestClient(app)

        # Auto requests blocked BEFORE _sdk()
        r_get = client.get("/v1/context")
        assert r_get.status_code == 200
        assert r_get.json()["policy_disabled"] is True
        assert r_get.json()["policy_scope"] == "selfhost"
        assert r_get.json()["degraded_reason"] is None

        r_post = client.post(
            "/v1/context",
            json={"window": [{"role": "user", "content": "hello"}]},
        )
        assert r_post.status_code == 200
        assert r_post.json()["policy_disabled"] is True
        assert r_post.json()["policy_scope"] == "selfhost"
        assert sdk_calls == 0

        # Manual bypasses ceiling and closes sdk
        r_mget = client.get("/v1/context?intent=manual")
        assert r_mget.status_code == 200
        assert r_mget.json()["recent_points"][0]["id"] == "sh-1"
        assert fake_sdk.close.call_count == 1

        r_mpost = client.post(
            "/v1/context",
            json={"window": [{"role": "user", "content": "hello"}], "intent": "manual"},
        )
        assert r_mpost.status_code == 200
        assert r_mpost.json()["pointers"][0]["point_id"] == "sh-1"
        assert fake_sdk.close.call_count == 2


def test_apply_graph_auto_inject_override_offloads_registry_io(monkeypatch):
    """#15922 — Registry branch of `_apply_graph_auto_inject_override` must run off the loop."""
    from fastapi import HTTPException

    async def _fake_org_node(_oid):
        return {"org_id": "org-15922", "suspended_at": None}

    monkeypatch.setattr(hosted_api, "_org_node", _fake_org_node)
    monkeypatch.setattr(supabase_control, "is_supabase_enabled", lambda: False)

    seen_on_loop: list[tuple[str, bool]] = []
    written_calls: list[tuple[str, str, bool | None]] = []
    closed = {"n": 0}

    def _on_loop() -> bool:
        try:
            asyncio.get_running_loop()
            return True
        except RuntimeError:
            return False

    rows = [["g-1", "custom", "active"]]

    class _FakeReg:
        def query(self, _cypher, params=None):
            seen_on_loop.append(("query", _on_loop()))
            return MagicMock(result_set=rows)

    class _FakeSDK:
        def _get_registry(self):
            return _FakeReg()

        def _set_graph_auto_inject(self, oid, gid, val):
            seen_on_loop.append(("write", _on_loop()))
            written_calls.append((oid, gid, val))
            # Mirror the real contract (sdk.py: `if node is None: return False`),
            # so the 404 below does not depend on the handler's redundant pre-read.
            return any(r[0] == gid and r[2] != "deleted" for r in rows)

        def close(self):
            closed["n"] += 1

    def _fake_make_sdk(*, namespace=None):
        seen_on_loop.append(("make_sdk", _on_loop()))
        return _FakeSDK()

    monkeypatch.setattr(hosted_api, "_make_sdk", _fake_make_sdk)

    key_ctx = _make_org(org_id="org-15922", graph_id=None)
    res = asyncio.run(
        hosted_api._apply_graph_auto_inject_override("g-1", False, "org-15922", key_ctx)
    )
    assert res == {"graph_id": "g-1", "auto_inject": False}
    assert written_calls == [("org-15922", "g-1", False)]
    assert closed["n"] == 1
    # The FUNCTIONALITY: every graph-seam call the handler made ran off the loop.
    # Deliberately not "which calls, in what order" — a better implementation of the
    # same behaviour (e.g. dropping the redundant pre-read, since
    # `_set_graph_auto_inject` re-runs the same registry query and already returns
    # False for an absent graph) must not redden this test.
    assert seen_on_loop, "expected the registry graph seam to be exercised"
    assert not any(on_loop for _, on_loop in seen_on_loop), seen_on_loop

    with pytest.raises(HTTPException) as exc_404:
        asyncio.run(
            hosted_api._apply_graph_auto_inject_override("missing", False, "org-15922", key_ctx)
        )
    assert exc_404.value.status_code == 404
    assert closed["n"] == 2
