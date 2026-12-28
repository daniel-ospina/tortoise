"""#17566 D8 post-signup attribution — backend, analytics, privacy, migration.

Covers the session-authenticated attribution endpoints, the strict server-side
validation, first-commit-wins / replay semantics, exact-once analytics events
(PostHog + analytics_events mirror), the atomic per-session shown receipt, the
idempotent migration (fresh DB + twice over the pre-applied reference DDL, RLS
denial, cascade, drift failure), and the zero-signup-fields guard.
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
import uuid
from pathlib import Path

os.environ.setdefault("TORTOISE_SECRET_PEPPER", "test-static-pepper")

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: I001

import tortoise.analytics as analytics
import tortoise.hosted_api as ha_mod
import tortoise.session_auth as sa
import tortoise.supabase_control as sc
from tortoise.hosted_api import app
from tests._verdict import verdict_client
from tests.fake_control_plane import FakeControlPlane

REPO_ROOT = Path(__file__).resolve().parent.parent
MIGRATION = REPO_ROOT / "supabase" / "migrations" / "20261227020000_org_attribution.sql"
SIGNUP_HTML = REPO_ROOT / "website" / "apps" / "dashboard" / "public" / "signup.html"

_Q = "d8_v1"


def _seed_org(fake: FakeControlPlane, org_id: str, *, suspended: bool = False) -> None:
    fake.tables.setdefault("organizations", []).append({
        "id": org_id,
        "name": f"Org {org_id}",
        "graph_name": f"org_{org_id}",
        "tier": "free",
        "subscription_status": "active",
        "suspended_at": "2026-01-01T00:00:00Z" if suspended else None,
        "created_at": "2026-01-01T00:00:00Z",
    })


def _seed_member(
    fake: FakeControlPlane, org_id: str, user_id: str,
    *, role: str = "owner", status: str = "active",
) -> None:
    fake.tables.setdefault("org_memberships", []).append({
        "id": str(uuid.uuid4()),
        "org_id": org_id,
        "user_id": user_id,
        "role": role,
        "status": status,
        "created_at": "2026-01-01T00:00:00Z",
        "identity": None,
        "lookup_hash": None,
    })


def _set_session_user(monkeypatch, user_id: str, *, session_id: str | None = "sess-1") -> None:
    async def _fake(_request):
        return {
            "user_id": user_id,
            "email": "person@example.com",
            "session_id": session_id,
            "app_metadata": {},
        }

    monkeypatch.setattr(sa, "verify_session_jwt", _fake)


@pytest.fixture
def fake(monkeypatch, tmp_path):
    """Supabase-mode FakeControlPlane with the analytics stream on local JSONL."""
    monkeypatch.setenv("TORTOISE_CONTROL_PLANE", "supabase")
    monkeypatch.setenv("RATE_LIMIT_DISABLED", "1")
    monkeypatch.setenv("TORTOISE_TELEMETRY_STRICT", "1")
    monkeypatch.delenv("SUPABASE_URL", raising=False)
    monkeypatch.delenv("SUPABASE_SERVICE_KEY", raising=False)
    monkeypatch.delenv("SUPABASE_SERVICE_ROLE_KEY", raising=False)
    monkeypatch.setattr(ha_mod, "_ANALYTICS_FALLBACK_PATH",
                        str(tmp_path / "analytics_fallback.jsonl"))
    cp = FakeControlPlane()
    monkeypatch.setattr(sc, "get_control_plane", lambda: cp)
    fake = cp
    fake.analytics_path = tmp_path / "analytics_fallback.jsonl"
    return fake


@pytest.fixture
def client(fake):
    with verdict_client(app) as c:
        yield c


def _analytics_events(fake: FakeControlPlane) -> list[dict]:
    path = Path(fake.analytics_path)
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def _headers() -> dict:
    return {"Authorization": "Bearer fake-session-token"}


# ── Auth / org resolution ───────────────────────────────────────────────────

class TestAttributionAuth:
    def test_requires_session_token(self, client):
        r = client.get("/v1/onboarding/attribution?org_id=org-1")
        assert r.status_code == 401
        r = client.post("/v1/onboarding/attribution?org_id=org-1",
                        json={"org_id": "org-1", "question_version": _Q,
                              "attribution_source": "x"})
        assert r.status_code == 401
        r = client.post("/v1/onboarding/attribution/shown?org_id=org-1",
                        json={"org_id": "org-1", "question_version": _Q})
        assert r.status_code == 401

    def test_api_key_is_not_a_session(self, client):
        r = client.get(
            "/v1/onboarding/attribution?org_id=org-1",
            headers={"Authorization": "Bearer tt_not_a_session_jwt"},
        )
        assert r.status_code == 401

    def test_explicit_org_id_required_no_default_first_org(self, client, fake, monkeypatch):
        user_id = str(uuid.uuid4())
        _seed_org(fake, "org-1")
        _seed_member(fake, "org-1", user_id)
        _set_session_user(monkeypatch, user_id)
        # no ?org_id= -> 422 (never silently memberships[0])
        r = client.get("/v1/onboarding/attribution", headers=_headers())
        assert r.status_code == 422
        r = client.post(
            "/v1/onboarding/attribution",
            headers=_headers(),
            json={"org_id": "org-1", "question_version": _Q, "attribution_source": "x"},
        )
        assert r.status_code == 422

    def test_membership_and_suspension_checks(self, client, fake, monkeypatch):
        user_id = str(uuid.uuid4())
        _seed_org(fake, "org-1")
        _seed_org(fake, "org-2")
        _seed_org(fake, "org-suspended", suspended=True)
        _seed_member(fake, "org-1", user_id)
        _seed_member(fake, "org-suspended", user_id)
        _set_session_user(monkeypatch, user_id)

        # non-member org
        r = client.get("/v1/onboarding/attribution?org_id=org-2", headers=_headers())
        assert r.status_code == 403
        r = client.post(
            "/v1/onboarding/attribution?org_id=org-2",
            headers=_headers(),
            json={"org_id": "org-2", "question_version": _Q, "attribution_source": "x"},
        )
        assert r.status_code == 403
        # suspended org
        r = client.get("/v1/onboarding/attribution?org_id=org-suspended", headers=_headers())
        assert r.status_code == 403
        assert (r.json().get("detail") or {}).get("code") == "SUSPENDED"

    def test_inactive_membership_is_rejected(self, client, fake, monkeypatch):
        user_id = str(uuid.uuid4())
        _seed_org(fake, "org-1")
        _seed_member(fake, "org-1", user_id, status="invited")
        _set_session_user(monkeypatch, user_id)
        r = client.get("/v1/onboarding/attribution?org_id=org-1", headers=_headers())
        assert r.status_code == 403

    def test_body_org_must_match_query(self, client, fake, monkeypatch):
        user_id = str(uuid.uuid4())
        _seed_org(fake, "org-1")
        _seed_org(fake, "org-2")
        _seed_member(fake, "org-1", user_id)
        _set_session_user(monkeypatch, user_id)
        r = client.post(
            "/v1/onboarding/attribution?org_id=org-1",
            headers=_headers(),
            json={"org_id": "org-2", "question_version": _Q, "attribution_source": "x"},
        )
        assert r.status_code == 422
        assert fake.tables.get("org_attribution", []) == []
        r = client.post(
            "/v1/onboarding/attribution/shown?org_id=org-1",
            headers=_headers(),
            json={"org_id": "org-2", "question_version": _Q},
        )
        assert r.status_code == 422

    def test_storage_failure_maps_to_503(self, client, fake, monkeypatch):
        user_id = str(uuid.uuid4())
        _seed_org(fake, "org-1")
        _seed_member(fake, "org-1", user_id)
        _set_session_user(monkeypatch, user_id)

        def _boom(*_a, **_k):
            raise RuntimeError("control plane down")

        monkeypatch.setattr(ha_mod, "_attribution_row_read", _boom)
        r = client.get("/v1/onboarding/attribution?org_id=org-1", headers=_headers())
        assert r.status_code == 503

        monkeypatch.setattr(ha_mod, "_attribution_insert", _boom)
        r = client.post(
            "/v1/onboarding/attribution?org_id=org-1",
            headers=_headers(),
            json={"org_id": "org-1", "question_version": _Q, "attribution_source": "x"},
        )
        assert r.status_code == 503


# ── Read / write semantics ──────────────────────────────────────────────────

class TestAttributionReadWrite:
    @pytest.fixture
    def env(self, client, fake, monkeypatch):
        user_id = str(uuid.uuid4())
        _seed_org(fake, "org-1")
        _seed_member(fake, "org-1", user_id)
        _set_session_user(monkeypatch, user_id)
        return client, fake, user_id, monkeypatch

    def test_get_pending_then_answer_then_get_answered_without_content(self, env):
        client, fake, _uid, _mp = env
        r = client.get("/v1/onboarding/attribution?org_id=org-1", headers=_headers())
        assert r.status_code == 200
        assert r.json() == {"question_version": _Q, "status": "pending"}

        r = client.post(
            "/v1/onboarding/attribution?org_id=org-1",
            headers=_headers(),
            json={"org_id": "org-1", "question_version": _Q,
                  "attribution_source": "x", "attribution_detail": "example!one"},
        )
        assert r.status_code == 200, r.text
        assert r.json() == {"status": "answered", "created": True}
        rows = fake.tables["org_attribution"]
        assert len(rows) == 1
        row = rows[0]
        assert row["org_id"] == "org-1"
        assert row["question_version"] == _Q
        assert row["attribution_source"] == "x"
        assert row["attribution_detail"] == "example!one"
        assert row["answered_at"] is not None
        assert row["skipped_at"] is None

        r = client.get("/v1/onboarding/attribution?org_id=org-1", headers=_headers())
        assert r.status_code == 200
        body = r.json()
        assert body == {"question_version": _Q, "status": "answered"}
        assert set(body) == {"question_version", "status"}

    def test_skip_writes_unknown_and_skipped_at_only(self, env):
        client, fake, _uid, _mp = env
        r = client.post(
            "/v1/onboarding/attribution?org_id=org-1",
            headers=_headers(),
            json={"org_id": "org-1", "question_version": _Q, "skipped": True},
        )
        assert r.status_code == 200
        assert r.json() == {"status": "skipped", "created": True}
        row = fake.tables["org_attribution"][0]
        assert row["attribution_source"] == "unknown"
        assert row["skipped_at"] is not None
        assert row["answered_at"] is None
        assert row["attribution_free_text"] is None
        r = client.get("/v1/onboarding/attribution?org_id=org-1", headers=_headers())
        assert r.json()["status"] == "skipped"

    def test_prefer_not_to_say_is_a_real_answer(self, env):
        client, fake, _uid, _mp = env
        r = client.post(
            "/v1/onboarding/attribution?org_id=org-1",
            headers=_headers(),
            json={"org_id": "org-1", "question_version": _Q,
                  "attribution_source": "prefer_not_to_say"},
        )
        assert r.status_code == 200
        row = fake.tables["org_attribution"][0]
        assert row["attribution_source"] == "prefer_not_to_say"
        assert row["answered_at"] is not None
        assert row["skipped_at"] is None

    def test_other_free_text_optional_and_bounded(self, env):
        client, fake, _uid, _mp = env
        r = client.post(
            "/v1/onboarding/attribution?org_id=org-1",
            headers=_headers(),
            json={"org_id": "org-1", "question_version": _Q,
                  "attribution_source": "other", "attribution_free_text": "a friend"},
        )
        assert r.status_code == 200
        assert fake.tables["org_attribution"][0]["attribution_free_text"] == "a friend"

    @pytest.mark.parametrize("payload", [
        {"org_id": "org-1", "question_version": _Q, "attribution_source": "unknown"},
        {"org_id": "org-1", "question_version": _Q, "attribution_source": "bogus"},
        {"org_id": "org-1", "question_version": "d8_v2", "attribution_source": "x"},
        {"org_id": "org-1", "question_version": _Q},
        {"org_id": "org-1", "question_version": _Q, "attribution_source": "x", "skipped": True},
        {"org_id": "org-1", "question_version": _Q, "attribution_source": "x", "skipped": False},
        {"org_id": "org-1", "question_version": _Q, "skipped": False},
        {"org_id": "org-1", "question_version": _Q, "attribution_source": "x", "extra_field": 1},
        {"org_id": "org-1", "question_version": _Q, "attribution_source": "x",
         "attribution_detail": "@handle"},
        {"org_id": "org-1", "question_version": _Q, "attribution_source": "x",
         "attribution_detail": "https://example.com/x"},
        {"org_id": "org-1", "question_version": _Q, "attribution_source": "x",
         "attribution_detail": "has space"},
        {"org_id": "org-1", "question_version": _Q, "attribution_source": "x",
         "attribution_detail": "UPPER"},
        {"org_id": "org-1", "question_version": _Q, "attribution_source": "x",
         "attribution_detail": "a" * 121},
        {"org_id": "org-1", "question_version": _Q, "attribution_source": "x",
         "attribution_detail": "example.com"},
        {"org_id": "org-1", "question_version": _Q, "attribution_source": "x",
         "attribution_free_text": "not other"},
        {"org_id": "org-1", "question_version": _Q, "attribution_source": "other",
         "attribution_free_text": "x" * 201},
    ])
    def test_strict_validation_rejects_without_writing(self, env, payload):
        client, fake, _uid, _mp = env
        r = client.post("/v1/onboarding/attribution?org_id=org-1",
                        headers=_headers(), json=payload)
        assert r.status_code == 422, r.text
        assert fake.tables.get("org_attribution", []) == []

    @pytest.mark.parametrize("skipped_value", [
        "yes", "true", "false", 1, 0, [], {},
    ])
    def test_non_boolean_skipped_rejected_strictly_and_org_stays_pending(
            self, env, skipped_value):
        client, fake, _uid, _mp = env
        r = client.post(
            "/v1/onboarding/attribution?org_id=org-1",
            headers=_headers(),
            json={"org_id": "org-1", "question_version": _Q,
                  "skipped": skipped_value},
        )
        assert r.status_code == 422, r.text
        assert fake.tables.get("org_attribution", []) == []
        pending = client.get(
            "/v1/onboarding/attribution?org_id=org-1", headers=_headers())
        assert pending.status_code == 200
        assert pending.json() == {"question_version": _Q, "status": "pending"}

    def test_explicit_null_skipped_rejected_without_consuming_first_write(self, env):
        client, fake, _uid, _mp = env
        r = client.post(
            "/v1/onboarding/attribution?org_id=org-1",
            headers=_headers(),
            json={"org_id": "org-1", "question_version": _Q,
                  "attribution_source": "x", "skipped": None},
        )
        assert r.status_code == 422, r.text
        assert fake.tables.get("org_attribution", []) == []
        pending = client.get(
            "/v1/onboarding/attribution?org_id=org-1", headers=_headers())
        assert pending.status_code == 200
        assert pending.json() == {"question_version": _Q, "status": "pending"}
        ok = client.post(
            "/v1/onboarding/attribution?org_id=org-1",
            headers=_headers(),
            json={"org_id": "org-1", "question_version": _Q,
                  "attribution_source": "x"},
        )
        assert ok.status_code == 200, ok.text
        assert ok.json() == {"status": "answered", "created": True}

    def test_valid_detail_forms_and_200_char_free_text_accepted(self, env):
        client, fake, _uid, _mp = env
        r = client.post(
            "/v1/onboarding/attribution?org_id=org-1",
            headers=_headers(),
            json={"org_id": "org-1", "question_version": _Q,
                  "attribution_source": "other", "attribution_detail": "ptr_x_bio",
                  "attribution_free_text": "x" * 200},
        )
        assert r.status_code == 200
        row = fake.tables["org_attribution"][0]
        assert row["attribution_detail"] == "ptr_x_bio"
        assert len(row["attribution_free_text"]) == 200

    def test_first_commit_wins_and_replay_never_updates(self, env):
        client, fake, _uid, _mp = env
        first = client.post(
            "/v1/onboarding/attribution?org_id=org-1",
            headers=_headers(),
            json={"org_id": "org-1", "question_version": _Q, "attribution_source": "x"},
        )
        assert first.json() == {"status": "answered", "created": True}
        stored = dict(fake.tables["org_attribution"][0])

        # exact replay
        replay = client.post(
            "/v1/onboarding/attribution?org_id=org-1",
            headers=_headers(),
            json={"org_id": "org-1", "question_version": _Q, "attribution_source": "github"},
        )
        assert replay.status_code == 200
        assert replay.json() == {"status": "answered", "created": False}
        # opposite submission (skip) also loses
        opposite = client.post(
            "/v1/onboarding/attribution?org_id=org-1",
            headers=_headers(),
            json={"org_id": "org-1", "question_version": _Q, "skipped": True},
        )
        assert opposite.status_code == 200
        assert opposite.json() == {"status": "answered", "created": False}
        assert fake.tables["org_attribution"] == [stored]

    def test_skip_wins_then_answer_loses(self, env):
        client, fake, _uid, _mp = env
        r = client.post(
            "/v1/onboarding/attribution?org_id=org-1",
            headers=_headers(),
            json={"org_id": "org-1", "question_version": _Q, "skipped": True},
        )
        assert r.json() == {"status": "skipped", "created": True}
        stored = dict(fake.tables["org_attribution"][0])
        r = client.post(
            "/v1/onboarding/attribution?org_id=org-1",
            headers=_headers(),
            json={"org_id": "org-1", "question_version": _Q, "attribution_source": "x"},
        )
        assert r.json() == {"status": "skipped", "created": False}
        assert fake.tables["org_attribution"] == [stored]

    def test_conflict_race_produces_one_winner_and_one_event(self, fake, monkeypatch):
        user_id = str(uuid.uuid4())
        _seed_org(fake, "org-race")
        _seed_member(fake, "org-race", user_id)
        answered = []
        skipped = []

        def _answer(distinct_id, org_id, **kw):
            answered.append((distinct_id, org_id, kw))

        def _skip(distinct_id, org_id):
            skipped.append((distinct_id, org_id))

        monkeypatch.setattr(ha_mod, "onboarding_attribution_answered", _answer)
        monkeypatch.setattr(ha_mod, "onboarding_attribution_skipped", _skip)

        Request = ha_mod.OnboardingAttributionSubmitRequest
        user = {"user_id": user_id, "email": "person@example.com", "session_id": "sess-1"}

        from starlette.requests import Request as StarletteRequest

        def _req():
            return StarletteRequest({
                "type": "http", "method": "POST", "path": "/v1/onboarding/attribution",
                "query_string": b"org_id=org-race",
                "headers": [(b"authorization", b"Bearer fake-session-token")],
                "client": ("127.0.0.1", 12345), "scheme": "http",
                "server": ("testserver", 80),
            })

        async def _submit(body):
            return await ha_mod.post_onboarding_attribution(
                Request(**body), _req(), user)

        async def _race():
            return await asyncio.gather(
                _submit({"org_id": "org-race", "question_version": _Q,
                         "attribution_source": "x"}),
                _submit({"org_id": "org-race", "question_version": _Q,
                         "skipped": True}),
            )

        results = asyncio.run(_race())
        assert len(fake.tables["org_attribution"]) == 1
        assert sorted(r["created"] for r in results) == [False, True]
        winner = fake.tables["org_attribution"][0]
        winner_status = "answered" if winner["answered_at"] is not None else "skipped"
        assert all(r["status"] == winner_status for r in results)
        assert len(answered) + len(skipped) == 1


# ── Analytics / privacy ─────────────────────────────────────────────────────

class TestAttributionAnalytics:
    @pytest.fixture
    def recorded(self, fake, monkeypatch):
        calls = {"shown": [], "answered": [], "skipped": []}

        def _shown(distinct_id, org_id):
            calls["shown"].append((distinct_id, org_id))

        def _answered(distinct_id, org_id, *, attribution_source,
                      attribution_detail=None, answer_method="select"):
            calls["answered"].append({
                "distinct_id": distinct_id, "org_id": org_id,
                "attribution_source": attribution_source,
                "attribution_detail": attribution_detail,
                "answer_method": answer_method,
            })

        def _skipped(distinct_id, org_id):
            calls["skipped"].append((distinct_id, org_id))

        monkeypatch.setattr(ha_mod, "onboarding_attribution_shown", _shown)
        monkeypatch.setattr(ha_mod, "onboarding_attribution_answered", _answered)
        monkeypatch.setattr(ha_mod, "onboarding_attribution_skipped", _skipped)
        user_id = str(uuid.uuid4())
        _seed_org(fake, "org-1")
        _seed_member(fake, "org-1", user_id)
        _set_session_user(monkeypatch, user_id)
        return fake, calls, user_id

    def test_answered_emits_once_to_each_sink_with_groups_and_no_free_text(self, recorded):
        fake, calls, user_id = recorded
        with verdict_client(app) as c:
            r = c.post(
                "/v1/onboarding/attribution?org_id=org-1",
                headers=_headers(),
                json={"org_id": "org-1", "question_version": _Q,
                      "attribution_source": "other",
                      "attribution_detail": "ptr_x_bio",
                      "attribution_free_text": "secret free text"},
            )
            assert r.status_code == 200, r.text
            assert len(calls["answered"]) == 1
            call = calls["answered"][0]
            assert call["distinct_id"] == user_id
            assert call["org_id"] == "org-1"
            assert call["attribution_source"] == "other"
            assert call["attribution_detail"] == "ptr_x_bio"
            assert call["answer_method"] == "free_text"
            assert "secret free text" not in json.dumps(call)

            events = _analytics_events(fake)
            assert [e["event_name"] for e in events] == ["onboarding_attribution_answered"]
            ev = events[0]
            assert ev["org_id"] == "org-1"
            assert ev["properties"]["question_version"] == _Q
            assert ev["properties"]["attribution_source"] == "other"
            assert ev["properties"]["attribution_detail"] == "ptr_x_bio"
            assert "secret free text" not in json.dumps(ev)
            assert "person@example.com" not in json.dumps(ev)
            assert set(ev["properties"]) <= ha_mod._ALLOWED_ANALYTICS_PROPS

            # replay emits nothing to either sink
            r2 = c.post(
                "/v1/onboarding/attribution?org_id=org-1",
                headers=_headers(),
                json={"org_id": "org-1", "question_version": _Q,
                      "attribution_source": "x"},
            )
            assert r2.json()["created"] is False
            assert len(calls["answered"]) == 1
            assert len(_analytics_events(fake)) == 1

    def test_answer_method_select_without_free_text(self, recorded):
        _fake, calls, _uid = recorded
        with verdict_client(app) as c:
            r = c.post(
                "/v1/onboarding/attribution?org_id=org-1",
                headers=_headers(),
                json={"org_id": "org-1", "question_version": _Q,
                      "attribution_source": "x"},
            )
            assert r.status_code == 200
        assert calls["answered"][0]["answer_method"] == "select"
        assert calls["answered"][0]["attribution_detail"] is None

    def test_skip_emits_once_without_answer_extras(self, recorded):
        fake, calls, user_id = recorded
        with verdict_client(app) as c:
            r = c.post(
                "/v1/onboarding/attribution?org_id=org-1",
                headers=_headers(),
                json={"org_id": "org-1", "question_version": _Q, "skipped": True},
            )
            assert r.status_code == 200
            assert calls["skipped"] == [(user_id, "org-1")]
            assert calls["answered"] == []
            events = _analytics_events(fake)
            assert [e["event_name"] for e in events] == ["onboarding_attribution_skipped"]
            assert "attribution_source" not in events[0]["properties"]
            # replay emits nothing
            c.post(
                "/v1/onboarding/attribution?org_id=org-1",
                headers=_headers(),
                json={"org_id": "org-1", "question_version": _Q, "skipped": True},
            )
            assert len(calls["skipped"]) == 1
            assert len(_analytics_events(fake)) == 1

    def test_posthog_properties_include_groups_company_and_exact_label(self, monkeypatch):
        captured = []
        monkeypatch.setattr(analytics, "capture",
                            lambda event, distinct_id, properties=None: captured.append(
                                {"event": event, "distinct_id": distinct_id, "properties": properties}))
        # The hosted_api import bound the functions at module load; they call
        # analytics.capture (module attribute) at call time, so patching the
        # module attribute above reaches them.
        analytics.onboarding_attribution_answered(
            "user-uuid", "org-9", attribution_source="community",
            attribution_detail=None, answer_method="select")
        analytics.onboarding_attribution_shown("user-uuid", "org-9")
        analytics.onboarding_attribution_skipped("user-uuid", "org-9")
        assert [c["event"] for c in captured] == [
            "onboarding_attribution_answered",
            "onboarding_attribution_shown",
            "onboarding_attribution_skipped",
        ]
        for c in captured:
            props = c["properties"]
            assert c["distinct_id"] == "user-uuid"
            assert props["org_id"] == "org-9"
            assert props["question_version"] == _Q
            assert props["step"] == "signup_attribution"
            assert props["surface"] == "dashboard_onboarding"
            assert props["screen_position"] == "post_signup_first"
            assert props["$groups"] == {"company": "org-9"}
            assert "email" not in props and "name" not in props
        answered = captured[0]["properties"]
        assert answered["attribution_source"] == "community"
        assert answered["attribution_source_raw"] == (
            "Community (Discord, Slack, forum, Reddit, Hacker News, Product Hunt)")
        assert answered["answer_method"] == "select"
        assert "attribution_free_text" not in answered
        # shown/skipped carry no answer extra props
        for c in captured[1:]:
            assert "attribution_source" not in c["properties"]

    def test_allowed_analytics_props_registers_attribution_fields(self):
        for key in ("question_version", "attribution_source", "attribution_detail"):
            assert key in ha_mod._ALLOWED_ANALYTICS_PROPS

    def test_analytics_outage_never_blocks_or_rolls_back_the_write(self, fake, monkeypatch):
        def _raise(*_a, **_k):
            raise RuntimeError("posthog down")

        monkeypatch.setattr(ha_mod, "onboarding_attribution_answered", _raise)
        user_id = str(uuid.uuid4())
        _seed_org(fake, "org-1")
        _seed_member(fake, "org-1", user_id)
        _set_session_user(monkeypatch, user_id)
        with verdict_client(app) as c:
            r = c.post(
                "/v1/onboarding/attribution?org_id=org-1",
                headers=_headers(),
                json={"org_id": "org-1", "question_version": _Q,
                      "attribution_source": "x"},
            )
            assert r.status_code == 200
            assert r.json() == {"status": "answered", "created": True}
            assert len(fake.tables["org_attribution"]) == 1
            # the mirror sink still got its event (sinks are independent)
            assert [e["event_name"] for e in _analytics_events(fake)] == [
                "onboarding_attribution_answered"]


# ── shown receipt ───────────────────────────────────────────────────────────

class TestAttributionShown:
    def test_shown_dedupes_per_session_and_writes_no_answer_row(self, fake, monkeypatch):
        shown_calls = []
        monkeypatch.setattr(ha_mod, "onboarding_attribution_shown",
                            lambda distinct_id, org_id: shown_calls.append((distinct_id, org_id)))
        user_id = str(uuid.uuid4())
        _seed_org(fake, "org-1")
        _seed_member(fake, "org-1", user_id)
        _set_session_user(monkeypatch, user_id, session_id="sess-a")
        with verdict_client(app) as c:
            r1 = c.post("/v1/onboarding/attribution/shown?org_id=org-1",
                        headers=_headers(),
                        json={"org_id": "org-1", "question_version": _Q})
            assert r1.status_code == 200
            assert r1.json() == {"created": True}
            r2 = c.post("/v1/onboarding/attribution/shown?org_id=org-1",
                        headers=_headers(),
                        json={"org_id": "org-1", "question_version": _Q})
            assert r2.json() == {"created": False}
            assert shown_calls == [(user_id, "org-1")]
            # no placeholder answer row exists
            assert fake.tables.get("org_attribution", []) == []
            receipts = fake.tables["org_attribution_shown"]
            assert len(receipts) == 1
            assert receipts[0]["session_hash"] != "sess-a"
            assert len(receipts[0]["session_hash"]) == 64
            # shown event mirrored once
            events = _analytics_events(fake)
            assert [e["event_name"] for e in events] == ["onboarding_attribution_shown"]
            assert set(events[0]["properties"]) <= ha_mod._ALLOWED_ANALYTICS_PROPS

        # a DIFFERENT auth session for the same user/org records + emits again
        _set_session_user(monkeypatch, user_id, session_id="sess-b")
        with verdict_client(app) as c:
            r3 = c.post("/v1/onboarding/attribution/shown?org_id=org-1",
                        headers=_headers(),
                        json={"org_id": "org-1", "question_version": _Q})
            assert r3.json() == {"created": True}
            assert len(shown_calls) == 2
            assert len(fake.tables["org_attribution_shown"]) == 2

    def test_shown_rejects_unsupported_version(self, fake, monkeypatch):
        user_id = str(uuid.uuid4())
        _seed_org(fake, "org-1")
        _seed_member(fake, "org-1", user_id)
        _set_session_user(monkeypatch, user_id)
        with verdict_client(app) as c:
            r = c.post("/v1/onboarding/attribution/shown?org_id=org-1",
                       headers=_headers(),
                       json={"org_id": "org-1", "question_version": "d8_v9"})
            assert r.status_code == 422
            assert fake.tables.get("org_attribution_shown", []) == []


# ── Zero signup fields ──────────────────────────────────────────────────────

class TestSignupFormUnchanged:
    def test_signup_html_has_no_attribution_field(self):
        from html.parser import HTMLParser

        class _FieldParser(HTMLParser):
            def __init__(self):
                super().__init__()
                self.fields = []

            def handle_starttag(self, tag, attrs):
                if tag in ("input", "select", "textarea"):
                    attr_map = dict(attrs)
                    self.fields.append((tag, attr_map.get("id"), attr_map.get("name")))

        html = SIGNUP_HTML.read_text(encoding="utf-8")
        parser = _FieldParser()
        parser.feed(html)
        fields = parser.fields
        # The signup form keeps ONLY its existing fields (email + password + api key).
        assert fields == [
            ("input", "email", "email"),
            ("input", "password", "password"),
            ("input", "apikey-input", None),
        ], fields
        names = [part for _tag, field_id, name in fields
                 for part in (field_id, name) if part]
        for forbidden in ("attribution", "attribution_source", "how_heard", "referral"):
            assert not any(forbidden in n.lower() for n in names), (
                f"attribution field leaked into the signup form: {names}")
        assert "How did you first hear about us" not in html
        assert "attribution_free_text" not in html

    def test_dashboard_has_no_attribution_field_on_signup_or_pending_invite_form(self):
        # The greeting/invite plumbing must not add attribution inputs either.
        signup = SIGNUP_HTML.read_text(encoding="utf-8")
        assert signup.count("id=\"email-form\"") == 1
        assert "start_free_trial" not in signup


class TestAttributionPostgrestClientContract:
    def test_production_client_sends_ignore_duplicates_prefer_for_both_inserts(self):
        from tortoise.supabase_control import SupabaseControlPlane

        class _Resp:
            status_code = 200

            def __init__(self, payload):
                self._payload = payload
                self.headers = {}
                self.content = b"[]"

            def json(self):
                return self._payload

        class _Http:
            def __init__(self, payload):
                self.payload = payload
                self.requests = []

            def post(self, url, *, params=None, headers=None, json=None, **_kwargs):
                self.requests.append({
                    "url": url,
                    "params": dict(params or {}),
                    "headers": dict(headers or {}),
                    "json": json,
                })
                return _Resp(self.payload)

        def _plane(payload):
            cp = SupabaseControlPlane(url="https://proj.supabase.co", service_key="svc")
            http = _Http(payload)
            cp._http = http
            return cp, http

        cp, http = _plane([{"org_id": "org-1", "question_version": _Q}])
        assert ha_mod._attribution_insert(cp, {
            "org_id": "org-1",
            "question_version": _Q,
            "attribution_source": "x",
            "answered_at": "2026-12-27T00:00:00+00:00",
        }) is True
        req = http.requests[0]
        assert req["url"].endswith("/rest/v1/org_attribution")
        assert req["params"]["on_conflict"] == "org_id,question_version"
        assert req["params"]["select"] == "org_id,question_version"
        assert set(req["headers"]["Prefer"].split(",")) == {
            "return=representation", "resolution=ignore-duplicates"}

        cp2, http2 = _plane([{"org_id": "org-1"}])
        assert ha_mod._attribution_shown_insert(
            cp2, org_id="org-1", session_hash="abc") is True
        req2 = http2.requests[0]
        assert req2["url"].endswith("/rest/v1/org_attribution_shown")
        assert req2["params"]["on_conflict"] == (
            "org_id,question_version,session_hash")
        assert req2["params"]["select"] == "org_id"
        assert set(req2["headers"]["Prefer"].split(",")) == {
            "return=representation", "resolution=ignore-duplicates"}


# ── Migration (static + PGlite) ─────────────────────────────────────────────

def test_migration_is_idempotent_and_declares_the_required_objects():
    sql = MIGRATION.read_text(encoding="utf-8")
    # idempotent table/index/function/policy/trigger lifecycle
    assert "CREATE TABLE IF NOT EXISTS public.org_attribution" in sql
    assert "CREATE TABLE IF NOT EXISTS public.org_attribution_shown" in sql
    assert "CREATE INDEX IF NOT EXISTS idx_org_attribution_answered_at" in sql
    assert "CREATE INDEX IF NOT EXISTS idx_org_attribution_updated_at" in sql
    assert "CREATE OR REPLACE FUNCTION public.touch_org_attribution_updated_at()" in sql
    assert "DROP POLICY IF EXISTS org_attribution_service_role_all" in sql
    assert "DROP TRIGGER IF EXISTS trg_org_attribution_updated_at" in sql
    # RLS + service-role-only grants
    assert "ALTER TABLE public.org_attribution ENABLE ROW LEVEL SECURITY" in sql
    assert "REVOKE ALL ON public.org_attribution FROM anon, authenticated, public" in sql
    assert "GRANT ALL ON public.org_attribution TO service_role" in sql
    assert "ALTER TABLE public.org_attribution_shown ENABLE ROW LEVEL SECURITY" in sql
    assert "REVOKE ALL ON public.org_attribution_shown FROM anon, authenticated, public" in sql
    # schema shape / parity
    assert "REFERENCES public.organizations(id) ON DELETE CASCADE" in sql
    assert "PRIMARY KEY (org_id, question_version)" in sql
    assert "CHECK ((answered_at IS NOT NULL) <> (skipped_at IS NOT NULL))" in sql
    assert "'prefer_not_to_say', 'unknown'" in sql
    # drift fails visibly; no growth_analytics view is touched
    assert "RAISE EXCEPTION 'org_attribution migration drift" in sql
    assert "RAISE EXCEPTION 'org_attribution_shown migration drift" in sql
    import re
    executable = re.sub(r"--[^\n]*", "", sql).lower()
    assert "drop view" not in executable
    assert "growth_analytics" not in executable


_PGLITE_SCRIPT = r"""
import { PGlite } from '@electric-sql/pglite';
import { readFileSync } from 'node:fs';

const [migrationPath, referenceDdlPath] = process.argv.slice(1);
const migration = readFileSync(migrationPath, 'utf8');
const reference = readFileSync(referenceDdlPath, 'utf8');

const bootstrap = `
  CREATE ROLE anon NOLOGIN;
  CREATE ROLE authenticated NOLOGIN;
  CREATE ROLE service_role NOLOGIN BYPASSRLS;
  GRANT USAGE ON SCHEMA public TO anon, authenticated, service_role;
  CREATE TABLE public.organizations (id text PRIMARY KEY, name text NOT NULL, graph_name text);
  INSERT INTO public.organizations (id, name, graph_name) VALUES ('org-1', 'Org 1', 'org_org-1'), ('org-2', 'Org 2', 'org_org-2');
`;

async function freshRun() {
  const db = new PGlite();
  await db.exec(bootstrap);
  await db.exec(migration);
  await db.exec(`
    CREATE SCHEMA growth_analytics;
    CREATE VIEW growth_analytics.attribution_signups AS
      SELECT org_id, question_version, attribution_source, attribution_detail,
             answered_at, skipped_at, created_at, updated_at
        FROM public.org_attribution;
    INSERT INTO public.org_attribution
      (org_id, question_version, attribution_source, answered_at)
      VALUES ('org-1', 'd8_v1', 'x', now());
  `);
  await db.exec(migration);
  const afterReplay = (await db.query(
    "SELECT count(*)::int AS n FROM public.org_attribution")).rows[0].n;
  if (afterReplay !== 1) throw new Error('replay lost rows: ' + afterReplay);
  const viewRows = (await db.query(
    "SELECT count(*)::int AS n FROM growth_analytics.attribution_signups")).rows[0].n;
  if (viewRows !== 1) throw new Error('view lost rows: ' + viewRows);

  // conflict: first commit wins, replay/opposite insert does nothing
  const first = await db.query(`
    INSERT INTO public.org_attribution (org_id, question_version, attribution_source, answered_at)
    VALUES ('org-1', 'd8_v1', 'github', now())
    ON CONFLICT (org_id, question_version) DO NOTHING
    RETURNING attribution_source`);
  if (first.rows.length !== 0) throw new Error('conflict row was inserted twice');
  const firstRow = await db.query(`
    INSERT INTO public.org_attribution (org_id, question_version, attribution_source, answered_at)
    VALUES ('org-2', 'd8_v1', 'x', now())
    ON CONFLICT (org_id, question_version) DO NOTHING
    RETURNING attribution_source`);
  if (firstRow.rows.length !== 1) throw new Error('fresh insert did not win');
  const opposite = await db.query(`
    INSERT INTO public.org_attribution (org_id, question_version, attribution_source, skipped_at)
    VALUES ('org-2', 'd8_v1', 'unknown', now())
    ON CONFLICT (org_id, question_version) DO NOTHING
    RETURNING attribution_source`);
  if (opposite.rows.length !== 0) throw new Error('opposite submission overwrote winner');

  // CHECK constraints reject invalid rows
  for (const [label, stmt] of [
    ['both timestamps', `INSERT INTO public.org_attribution (org_id, question_version, attribution_source, answered_at, skipped_at) VALUES ('org-1','d8_v1','x',now(),now())`],
    ['no timestamp', `INSERT INTO public.org_attribution (org_id, question_version, attribution_source) VALUES ('org-1','d8_v1','x')`],
    ['invalid source', `INSERT INTO public.org_attribution (org_id, question_version, attribution_source, answered_at) VALUES ('org-1','d8_v1','bogus',now())`],
  ]) {
    let failed = false;
    try { await db.exec(stmt); } catch { failed = true; }
    if (!failed) throw new Error(label + ' check did not fire');
  }

  // Revoked privilege denies anon/authenticated outright...
  for (const role of ['anon', 'authenticated']) {
    let denied = false;
    try {
      await db.exec(`SET ROLE ${role}; SELECT count(*) FROM public.org_attribution; RESET ROLE;`);
    } catch {
      denied = true;
      await db.exec('RESET ROLE;');
    }
    if (!denied) throw new Error(role + ' could read org_attribution');
  }
  await db.exec('RESET ROLE;');
  // ...and even if a stray table grant exists, RLS has no policy for
  // authenticated -> default-deny (0 rows, never a read).
  await db.exec('GRANT SELECT ON public.org_attribution TO authenticated;');
  await db.exec('SET ROLE authenticated;');
  const rlsN = (await db.query(
    "SELECT count(*)::int AS n FROM public.org_attribution")).rows[0].n;
  await db.exec('RESET ROLE;');
  if (rlsN !== 0) throw new Error('RLS let authenticated read ' + rlsN + ' rows');
  // service_role can read through its policy
  await db.exec('SET ROLE service_role;');
  const svc = (await db.query(
    "SELECT count(*)::int AS n FROM public.org_attribution")).rows[0].n;
  await db.exec('RESET ROLE;');
  if (svc < 2) throw new Error('service_role read failed');

  // cascade from organizations
  await db.exec(`
    INSERT INTO public.org_attribution_shown (org_id, question_version, session_hash)
      VALUES ('org-2', 'd8_v1', 'hash-1');
    DELETE FROM public.organizations WHERE id = 'org-2';
  `);
  const left = (await db.query(
    "SELECT count(*)::int AS n FROM public.org_attribution WHERE org_id = 'org-2'")).rows[0].n;
  const leftShown = (await db.query(
    "SELECT count(*)::int AS n FROM public.org_attribution_shown WHERE org_id = 'org-2'")).rows[0].n;
  if (left !== 0 || leftShown !== 0) throw new Error('cascade did not delete child rows');
  await db.close();
  return true;
}

async function preAppliedRun() {
  const db = new PGlite();
  await db.exec(bootstrap);
  await db.exec(reference);
  await db.exec(`
    CREATE SCHEMA growth_analytics;
    CREATE VIEW growth_analytics.attribution_signups AS
      SELECT org_id, question_version, attribution_source, attribution_detail,
             answered_at, skipped_at, created_at, updated_at
        FROM public.org_attribution;
    INSERT INTO public.org_attribution
      (org_id, question_version, attribution_source, answered_at)
      VALUES ('org-1', 'd8_v1', 'x', now());
  `);
  await db.exec(migration);
  await db.exec(migration);
  const rows = (await db.query(
    "SELECT org_id, attribution_source FROM public.org_attribution")).rows;
  if (rows.length !== 1 || rows[0].attribution_source !== 'x')
    throw new Error('pre-applied rows not preserved: ' + JSON.stringify(rows));
  const viewRows = (await db.query(
    "SELECT count(*)::int AS n FROM growth_analytics.attribution_signups")).rows[0].n;
  if (viewRows !== 1) throw new Error('pre-applied view lost rows: ' + viewRows);

  // drift must fail visibly (a wrongly-typed existing table)
  const dbDrift = new PGlite();
  await dbDrift.exec(bootstrap);
  await dbDrift.exec(`
    CREATE TABLE public.org_attribution (
      org_id text NOT NULL REFERENCES public.organizations(id) ON DELETE CASCADE,
      question_version integer NOT NULL DEFAULT 1,
      PRIMARY KEY (org_id, question_version)
    );
  `);
  let drifted = false;
  try { await dbDrift.exec(migration); } catch { drifted = true; }
  if (!drifted) throw new Error('drifted table was accepted silently');
  await dbDrift.close();
  await db.close();
  return true;
}

async function weakenedDriftRun() {
  const weakened = reference.replace('<>', ' OR ');
  if (!weakened.includes(' OR ') || weakened === reference)
    throw new Error('fixture did not weaken the XOR constraint');
  const db = new PGlite();
  await db.exec(bootstrap);
  await db.exec(weakened);
  let err = null;
  try { await db.exec(migration); } catch (e) { err = String(e?.message ?? e); }
  if (!err) throw new Error('weakened OR CHECK was accepted silently');
  if (!err.includes('org_attribution migration drift'))
    throw new Error('unexpected error for weakened OR CHECK: ' + err);
  await db.close();
  return true;
}

async function sourceDriftRuns() {
  const cases = [
    ['missing x', reference.replace("'x', 'linkedin'", "'linkedin'")],
    ['extra bogus_channel', reference.replace("'prefer_not_to_say', 'unknown'", "'prefer_not_to_say', 'unknown', 'bogus_channel'")],
    ['compound OR true', reference.replace(
      "'prefer_not_to_say', 'unknown'\n                            ))",
      "'prefer_not_to_say', 'unknown'\n                            ) OR true)",
    )],
  ];
  for (const [label, ddl] of cases) {
    if (ddl === reference) throw new Error('fixture did not mutate source CHECK for ' + label);
    const db = new PGlite();
    await db.exec(bootstrap);
    await db.exec(ddl);
    let err = null;
    try { await db.exec(migration); } catch (e) { err = String(e?.message ?? e); }
    await db.close();
    if (!err) throw new Error('drifted source CHECK (' + label + ') was accepted silently');
    if (!err.includes('org_attribution migration drift'))
      throw new Error('unexpected error for source drift (' + label + '): ' + err);
  }
  return true;
}

const fresh = await freshRun();
const pre = await preAppliedRun();
const weakenedRejected = await weakenedDriftRun();
const sourceDriftRejected = await sourceDriftRuns();
console.log(JSON.stringify({ fresh, preApplied: pre, weakenedRejected, sourceDriftRejected }));
"""

_REFERENCE_DDL = r"""
CREATE TABLE IF NOT EXISTS public.org_attribution (
    org_id                  text NOT NULL REFERENCES public.organizations(id) ON DELETE CASCADE,
    question_version        text NOT NULL DEFAULT 'd8_v1',
    attribution_source      text NOT NULL DEFAULT 'unknown' CHECK (attribution_source IN (
                                'x', 'linkedin', 'word_of_mouth', 'search', 'github',
                                'blog_docs', 'newsletter', 'community', 'event',
                                'ai_assistant', 'podcast_video', 'other',
                                'prefer_not_to_say', 'unknown'
                            )),
    attribution_detail      text,
    attribution_free_text   text,
    answered_at             timestamptz,
    skipped_at              timestamptz,
    created_at              timestamptz NOT NULL DEFAULT now(),
    updated_at              timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (org_id, question_version),
    CONSTRAINT org_attribution_answer_or_skip
        CHECK ((answered_at IS NOT NULL) <> (skipped_at IS NOT NULL))
);
ALTER TABLE public.org_attribution ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.org_attribution FROM anon, authenticated, public;
GRANT ALL ON public.org_attribution TO service_role;
DROP POLICY IF EXISTS org_attribution_service_role_all ON public.org_attribution;
CREATE POLICY org_attribution_service_role_all ON public.org_attribution
    FOR ALL TO service_role USING (true) WITH CHECK (true);
CREATE OR REPLACE FUNCTION public.touch_org_attribution_updated_at()
RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    NEW.updated_at = now();
    RETURN NEW;
END;
$$;
DROP TRIGGER IF EXISTS trg_org_attribution_updated_at ON public.org_attribution;
CREATE TRIGGER trg_org_attribution_updated_at
    BEFORE UPDATE ON public.org_attribution
    FOR EACH ROW EXECUTE FUNCTION public.touch_org_attribution_updated_at();
CREATE INDEX IF NOT EXISTS idx_org_attribution_answered_at
    ON public.org_attribution (answered_at DESC);
CREATE INDEX IF NOT EXISTS idx_org_attribution_updated_at
    ON public.org_attribution (updated_at DESC);
"""


def test_migration_fresh_db_and_twice_over_preapplied_ddl_rls_and_cascade(tmp_path):
    pglite = REPO_ROOT / "supabase" / "tests" / "pglite"
    pglite_mod = pglite / "node_modules" / "@electric-sql" / "pglite"
    node_bin = shutil.which("node")
    if not node_bin or not pglite_mod.exists():
        pytest.skip("PGlite not installed — run `npm ci` in supabase/tests/pglite")
    ref_path = tmp_path / "org_attribution_reference.sql"
    ref_path.write_text(_REFERENCE_DDL, encoding="utf-8")
    proc = subprocess.run(
        [node_bin, "--input-type=module", "-e", _PGLITE_SCRIPT,
         str(MIGRATION), str(ref_path)],
        cwd=str(pglite), capture_output=True, text=True, check=False,
    )
    assert proc.returncode == 0, (
        f"PGlite migration drill failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
    out = json.loads(proc.stdout.strip().splitlines()[-1])
    assert out == {
        "fresh": True,
        "preApplied": True,
        "weakenedRejected": True,
        "sourceDriftRejected": True,
    }
