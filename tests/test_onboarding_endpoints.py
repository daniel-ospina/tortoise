"""Tests for hosted onboarding endpoints (#498).

Covers: self-service register, public demo graph, onboarding state
(GET/PATCH), session-recording toggle, hosted team creation.

Uses embedded FalkorDBLite + registry SDK (mirrors test_hosted_api.py).
"""
from __future__ import annotations

import os

os.environ.setdefault("TORTOISE_SECRET_PEPPER", "test-static-pepper")

import pytest  # noqa: I001
from fastapi.testclient import TestClient

from tests._http_fixtures import patched_tortoise_sdk
from tests._verdict import require_answered, verdict_client
from tortoise.hosted_api import app, _make_sdk
from tortoise.sdk import TortoiseSDK


def _seed_registry_team(org_id: str, state: str = "{}") -> None:
    """Create a Team node in the registry control plane for onboarding tests."""
    _make_sdk(namespace="registry")._get_registry().query(
        "CREATE (t:Team {id:$id, onboarding_state:$st})",
        params={"id": org_id, "st": state},
    )


def _detail_sentence(detail: object) -> str:
    """The refusal's human SENTENCE, whichever envelope it arrives in (#14700).

    A typed refusal carries ``{"code": …, "message": …}``; a legacy one carries a
    bare string. Reading the copy claims off ``detail`` directly would make
    ``"disabled" in detail`` a mapping-KEY test on the typed body — ``False``
    rather than an error, the silent-vacuity shape that hides a broken guard.
    """
    if isinstance(detail, dict):
        message = detail.get("message")
        return message if isinstance(message, str) else ""
    return detail if isinstance(detail, str) else ""


def _close_keepalive_anchors(anchors: dict) -> None:
    """Deterministically close every keepalive anchor (SHUTDOWN SAVE).

    #2090: replaces the clear-without-close leak (each eviction shut the
    redislite daemon down mid-test → empty reads / 403s). # mirrors
    tests/test_hosted_api.py:144-153 and tests/test_export_delete.py.
    Accepts the ``_FALLBACK_KEEPALIVE`` dict (callers import it directly).
    """
    for ns in list(anchors):
        anchor = anchors.pop(ns, None)
        if anchor is not None:
            try:  # noqa: SIM105
                anchor.close()
            except Exception:
                pass


@pytest.fixture(autouse=True)
def _hermetic_embedder(force_embedder_on):
    """#8053: no test in this file may load the REAL embedding model.

    ``POST /v1/sessions`` embeds the stored window, so the first capturing test
    in this file used to trigger a cold ``SentenceTransformer`` load — on a
    worker thread, from the capture path. Without the ``HF_HUB_OFFLINE`` /
    ``TRANSFORMERS_OFFLINE`` pair in the environment (CI sets both; every local
    and agent run does not) that load is NOT a cache hit: ``cached_file``
    revalidates each file against huggingface.co, the suite's hermetic egress
    guard turns every attempt into a ``ConnectError``, and ``http_backoff``
    then RETRIES it — measured on this host at 17 hub downloads / ~120 s for
    the one test, which is what carried the module past the 280 s
    ``faulthandler_timeout`` and into pytest-timeout's budget.

    The pin is conftest's ``force_embedder_on`` (#3223), not
    ``force_sparse_tfidf``: the SHIPPED dense leg stays live so no assertion
    here silently degrades to sparse, but no model is fetched, the vectors are
    reproducible, and the ``torch`` import that load performed is not triggered
    at all — that first concurrent torch import is the window the reported
    ``RuntimeError: dictionary changed size during iteration`` (out of
    ``inspect.getmodule``) came out of.
    """
    return force_embedder_on


@pytest.fixture
def client(tmp_path):
    """TestClient with a temp embedded DB + registry."""
    fixture_db_path = str(tmp_path / "onboarding.db")
    # #2127 wave 2: shared helper — patch __init__ → temp DB, #1950
    # TORTOISE_DB_PATH pin, close-then-clear at enter; pop-env → restore
    # __init__ → deterministic anchor close → clear overrides at exit.
    # Supersedes the inline canonical trio (patch → clear → pin → restore →
    # pop → close) — this fixture was already #2090-canonical; the helper is
    # the single source of truth now. The override must stay inside the
    # helper so its exit clear covers failure paths too.
    with patched_tortoise_sdk(fixture_db_path):
        from tortoise.hosted_api import get_current_org
        app.dependency_overrides[get_current_org] = lambda: {
            "org_id": "test-team-1", "tier": "free", "key_id": "k1",
            # C5 #2114: key_id-bearing dicts must carry the C2 owner class —
            # deleg-NULL + scopes [] resolves legacy_full_access True at auth
            # time (see test_hosted_api TEST_TEAM). A scope-less minted shape
            # would 403 the C5 _require_scope gates on the seeded endpoints.
            "legacy_full_access": True, "max_users": 1, "max_graphs": 1,
            "max_teams": 1,
            # #1922: the demo seed is now quota-gated — the team dict must
            # carry max_points (the fail-closed points cap) or the check
            # 500s. #4010: the same contract now applies to max_sessions
            # (unlimited → explicit None); a missing key is fail-closed.
            "max_points": 10000,
            "max_sessions": None,
            # #1748: the onboarding sub-team is provisioned on the USER path
            # — the session user becomes the owner member
            # (get_current_org_session attaches session_user_id for session
            # JWT auth; tests seed it here).
            "session_user_id": "user-1",
        }
        with verdict_client(app) as tc:
            yield tc


@pytest.fixture
def unauth_client(tmp_path):
    """TestClient WITHOUT the auth override — real 401s."""
    fixture_db_path = str(tmp_path / "unauth.db")
    # #2127 wave 2: shared helper (see the client fixture — the fixture was
    # already canonical; the helper now owns the patch/pin/close cycle).
    with patched_tortoise_sdk(fixture_db_path), verdict_client(app) as tc:
        yield tc


# ── Onboarding state ────────────────────────────────────────────

class TestOnboardingState:
    def test_get_state_requires_auth(self, unauth_client):
        r = unauth_client.get("/v1/onboarding/state")
        assert r.status_code == 401

    def test_get_state_default(self, client):
        r = client.get("/v1/onboarding/state")
        assert r.status_code == 200
        body = r.json()
        assert "onboarding" in body

    def test_patch_state_merge(self, client):
        r = client.patch("/v1/onboarding/state", json={"demo_created": True})
        assert r.status_code == 200
        body = r.json()
        assert body["onboarding"]["demo_created"] is True

    def test_patch_state_invalid_key(self, client):
        r = client.patch("/v1/onboarding/state", json={"not_a_field": 1})
        # Unknown keys either rejected (400) or ignored — but never 500
        assert r.status_code < 500


# ── Public demo graph ───────────────────────────────────────────

class TestPublicDemo:
    def test_demo_requires_auth(self, unauth_client):
        r = unauth_client.post("/v1/demo")
        assert r.status_code == 401

    def test_demo_creates_points(self, client):
        r = client.post("/v1/demo")
        assert r.status_code == 200
        body = r.json()
        assert "points_created" in body or "created" in body

    def test_demo_idempotent(self, client):
        r1 = client.post("/v1/demo")
        r2 = client.post("/v1/demo")
        assert r1.status_code == 200
        assert r2.status_code == 200  # no crash on re-run

    def test_demo_seed_402_at_cap(self, client):
        """#1922 quota: a team at the points cap gets 402 — the demo seed
        must not be the quota bypass (MCP twin gates the same write).

        Uses a per-test unique TEAM id (not test-*): under the docker-lane
        redirect (epic #1647) a test-* namespace maps to a shared verbatim
        server graph, so a fresh graph per test requires a unique team id
        (the per-path redirect derivation isolates it)."""
        import uuid

        from tortoise.hosted_api import _make_sdk, app, get_current_org
        tid = f"team-demo-{uuid.uuid4().hex[:8]}"
        app.dependency_overrides[get_current_org] = lambda tid=tid: {
            "org_id": tid, "tier": "free", "key_id": "k1",
            "legacy_full_access": True,
            "max_users": 1, "max_graphs": 1, "max_teams": 1,
            "max_points": 0,  # at cap — count(0) >= limit(0)
            "max_sessions": None,
        }
        r = client.post("/v1/demo")
        assert r.status_code == 402, r.text
        # Nothing may have been written: no sentinel, no metering record.
        sdk = _make_sdk(namespace=tid)
        sent = sdk._get_proj().g.query(
            "MATCH (p:Point {id: '_demo_sentinel'}) RETURN p.id"
        ).result_set
        assert not sent, "quota-gated demo seed must not write points"
        rows = _make_sdk(namespace="registry")._get_registry().query(
            "MATCH (m:MeteringRecord {org_id:$tid}) RETURN m.write_ops",
            params={"tid": tid},
        ).result_set
        assert not rows, "quota-gated demo seed must not record write ops"

    def test_demo_seed_records_write_ops(self, client):
        """#1922 metering: a successful demo seed records one write op with
        the seeded :Point count (9 points + the _demo_sentinel). Uses a
        per-test unique team id so the docker-lane redirect derives a fresh
        per-path server graph (see test_demo_seed_402_at_cap)."""
        import uuid

        from tortoise.hosted_api import _make_sdk, app, get_current_org
        tid = f"team-demo-{uuid.uuid4().hex[:8]}"
        app.dependency_overrides[get_current_org] = lambda tid=tid: {
            "org_id": tid, "tier": "free", "key_id": "k1",
            "legacy_full_access": True,
            "max_users": 1, "max_graphs": 1, "max_teams": 1,
            "max_points": 10000,
            "max_sessions": None,
        }
        r = client.post("/v1/demo")
        assert r.status_code == 200, r.text
        rows = _make_sdk(namespace="registry")._get_registry().query(
            "MATCH (m:MeteringRecord {org_id:$tid}) "
            "RETURN m.write_ops, m.nodes_written",
            params={"tid": tid},
        ).result_set
        assert rows, "expected a MeteringRecord after demo seed"
        write_ops, nodes_written = int(rows[0][0]), int(rows[0][1])
        assert write_ops == 1
        # The metered value is the `:Point` census the seed actually wrote.
        # ⛔ Was 13 (12 + _demo_sentinel) before #10000; the three `epi_turn*`
        # turn nodes are gone (§9.1/D1 — the demo's episodic layer is its
        # Session, and `_seed_demo_graph` reports `points` as the `:Point`
        # count it writes, precisely so this meter cannot bill nodes that do
        # not exist).
        assert nodes_written == 10  # 9 seeded points + _demo_sentinel


# ── Session recording toggle ────────────────────────────────────

class TestSessionRecording:
    def test_enable_recording(self, client):
        r = client.post("/v1/onboarding/session-recording", json={"enabled": True})
        assert r.status_code == 200
        assert r.json()["onboarding"]["session_recording"] is True

    def test_disable_recording(self, client):
        r = client.post("/v1/onboarding/session-recording", json={"enabled": False})
        assert r.status_code == 200
        assert r.json()["onboarding"]["session_recording"] is False

    def test_enable_writes_capture_revised(self, client):
        """#1927: the session-recording endpoint writes the OFF-SWITCH flag
        (default ON, ToS-covered) + ``capture_revised`` (kept for
        backward-compat with the registered state keys — the re-ask
        machinery it fed was removed)."""
        r = client.post("/v1/onboarding/session-recording", json={"enabled": True})
        assert r.status_code == 200, r.text
        st = r.json()["onboarding"]
        assert st["session_recording"] is True
        assert st["capture_revised"] is True

    def test_disable_writes_capture_revised(self, client):
        """#1927: toggle-off (the quiet off-switch) writes the flag False
        + ``capture_revised`` (backward-compat write)."""
        r = client.post("/v1/onboarding/session-recording", json={"enabled": False})
        assert r.status_code == 200, r.text
        st = r.json()["onboarding"]
        assert st["session_recording"] is False
        assert st["capture_revised"] is True


# ── #1728 Slice 3 (Task 18): Q3 prompt ↔ wizard single consent source ─────
# The AGENT_ONBOARDING.md Q3 yes/no branches write the SAME consent keys as
# the wizard's Memory-sources sessions toggle (one consent source — no
# cross-surface divergence). The Q3 executor is the MCP tool
# tortoise_onboarding_session_recording; the wizard rides the PATCH surface.
# Both must produce the identical state shape, and a stdio user who declined
# must be able to re-enable via the tool REGARDLESS of ``capture_revised``.


def _invoke_session_recording_tool(tmp_path, org_id: str, enabled: bool):
    """Invoke the MCP tool the way Q3 executes it (HTTP mode team context)
    against an isolated temp SDK, returning (result, state_after)."""
    from tortoise.mcp_auth import _current_org_id
    from tortoise.mcp_server import tortoise_onboarding_session_recording
    orig_init = TortoiseSDK.__init__

    def _patched(self, db_path_arg=None, *, namespace=None, db_path=None, **kw):
        orig_init(self, db_path=db_path if db_path_arg is None else db_path_arg,
                  namespace=namespace, **kw)

    TortoiseSDK.__init__ = _patched
    from tortoise.hosted_api import _FALLBACK_KEEPALIVE
    _FALLBACK_KEEPALIVE.clear()
    from tortoise.hosted_api import _get_onboarding_state
    _seed_registry_team(org_id)
    tok = _current_org_id.set(org_id)
    try:
        result = tortoise_onboarding_session_recording(enabled=enabled)
        state = _get_onboarding_state(org_id)
    finally:
        _current_org_id.reset(tok)
        _close_keepalive_anchors(_FALLBACK_KEEPALIVE)
        TortoiseSDK.__init__ = orig_init
    return result, state


def test_q3_and_wizard_write_same_keys(tmp_path):
    """#1728 (UX P1-b): Q3's yes-branch writes the SAME keys as the wizard's
    sessions toggle-on — the enforced ``session_recording`` flag (the data-
    plane consent) + ``capture_revised`` (re-ask resolution)."""
    result, state = _invoke_session_recording_tool(tmp_path, "team-1728-q3", True)
    assert "error" not in result, result
    assert state["session_recording"] is True
    assert state["capture_revised"] is True
    # The wizard's sessions toggle-on PATCH produces the identical state
    # shape (PATCH merge with the same two keys — the single consent source).
    # ⚠️ #2127 wave-2 audit (named block): this is a DELIBERATE db_path
    # PASS-THROUGH patch — the PATCH flow must bind the SAME registry DB the
    # Q3 tool block above used (the assertions below compare cross-surface
    # state), so it is NOT migrated onto the force-db_path shared helper.
    # GAP FIXED: the old restore restored __init__ WITHOUT closing the
    # anchor its TestClient registry read creates while TORTOISE_DB_PATH is
    # UNSET → bound the SHARED default path (#1497/#2090 shared-DB leak
    # class). The finally now closes every keepalive anchor deterministically
    # (same discipline as _invoke_session_recording_tool's restore) — the
    # shared binding while ACTIVE is the deliberate pass-through; the anchor
    # no longer survives into the next test.
    from tortoise.hosted_api import _FALLBACK_KEEPALIVE, get_current_org
    from tortoise.hosted_api import app as _app
    orig_init = TortoiseSDK.__init__

    def _patched(self, db_path_arg=None, *, namespace=None, db_path=None, **kw):
        orig_init(self, db_path=db_path if db_path_arg is None else db_path_arg,
                  namespace=namespace, **kw)

    TortoiseSDK.__init__ = _patched
    _app.dependency_overrides[get_current_org] = lambda: {
        "org_id": "team-1728-q3", "tier": "free", "key_id": "k1",
            "legacy_full_access": True,
    }
    try:
        with verdict_client(_app) as tc:
            r = tc.patch("/v1/onboarding/state",
                         json={"session_recording": True, "capture_revised": True})
            assert r.status_code == 200, r.text
            st = r.json()["onboarding"]
    finally:
        _app.dependency_overrides.clear()
        _close_keepalive_anchors(_FALLBACK_KEEPALIVE)
        TortoiseSDK.__init__ = orig_init
    assert st["session_recording"] is True
    assert st["capture_revised"] is True
    # identical state shape — the wizard PATCH and the Q3 tool write the
    # same two consent keys (single consent source)
    assert st["session_recording"] == state["session_recording"]
    assert st["capture_revised"] == state["capture_revised"]


def test_q3_decline_then_reenable_consents(tmp_path):
    """#1728 (cycle-4 P1-B): a stdio/self-hosted user who DECLINED (Q3 no /
    re-ask NO — consent cleared + capture_revised set) can re-enable via
    ``tortoise_onboarding_session_recording(enable=true)`` REGARDLESS of
    ``capture_revised`` — the tool always re-sets the enforced consent flag
    (a user-initiated enable never skips the write)."""
    # decline first (Q3 no writes the same keys as the wizard/panel decline)
    _, state = _invoke_session_recording_tool(tmp_path, "team-1728-re", False)
    assert state["session_recording"] is False
    assert state["capture_revised"] is True
    # decline writes the off-switch flag (capture stops with a 409)
    from tortoise.hosted_api import _get_onboarding_state
    assert _get_onboarding_state("team-1728-re")["session_recording"] is False
    # re-enable via the tool — the flag re-sets despite capture_revised=True
    result, state2 = _invoke_session_recording_tool(tmp_path, "team-1728-re", True)
    assert "error" not in result, result
    assert state2["session_recording"] is True
    assert state2["capture_revised"] is True


# ── #3540 — tool-surface enable parity + the tool-path partition ─────────
# Epic #1714 R6: the tool surface and the dashboard must write IDENTICAL
# state keys for the same enable intent (one state path), and NO tool
# enable/connect path may write a SERVER-OWNED key — #3552's partition is the
# contract, and a tool that could set a receipt/probe/cursor is the same
# forgery R11 forbids. #3552 owns the PATCH partition; these assert the TOOL
# half of it.


def _spy_state_router(monkeypatch) -> dict[str, set[str]]:
    """Capture the state keys each surface hands to the ONE router.

    Both the MCP tool and the PATCH route import/look up
    ``_update_onboarding_state`` at call time, so patching the module
    attribute intercepts BOTH while recording the exact key set each wrote.
    """
    import tortoise.hosted_api as ha

    captured: dict[str, set[str]] = {}

    def _spy(org_id, *a, **fields):
        captured.setdefault(org_id, set()).update(fields)
        return {}

    monkeypatch.setattr(ha, "_update_onboarding_state", _spy, raising=True)
    return captured


def test_tool_and_dashboard_enable_write_same_keys(client, monkeypatch):
    """#3540: enabling the session-recording integration from the MCP tool
    (``tortoise_onboarding_session_recording``) and from the dashboard PATCH
    write IDENTICAL state keys for the same intent — one state path, no
    cross-surface divergence (mirrors #3517's prompt/dashboard parity).

    #3517: the PATCH body below is the body the dashboard ACTUALLY sends
    (`main.jsx::toggleSessionRecording` → `{session_recording: next}`). It used
    to hand-send `capture_revised` too, which made this assertion pass while the
    real surface wrote one key — a fixture that models a caller the product does
    not have. The companion key is now written by the state ROUTER, so parity
    holds for the real body.
    """
    from tortoise import mcp_server
    from tortoise.mcp_auth import _current_org_id

    captured = _spy_state_router(monkeypatch)

    tok = _current_org_id.set("team-3540-tool")
    try:
        result = mcp_server.tortoise_onboarding_session_recording(enabled=True)
    finally:
        _current_org_id.reset(tok)
    assert "error" not in result, result

    r = client.patch("/v1/onboarding/state",
                     json={"session_recording": True})
    assert r.status_code == 200, r.text

    tool_keys = captured.get("team-3540-tool")
    dashboard_keys = captured.get("test-team-1")
    assert tool_keys, "the tool path never reached the state router"
    assert dashboard_keys, "the dashboard path never reached the state router"
    assert tool_keys == dashboard_keys, (
        f"tool wrote {sorted(tool_keys)} but dashboard wrote "
        f"{sorted(dashboard_keys)}")


def test_tool_enable_paths_never_write_server_owned_keys(monkeypatch):
    """#3540 (epic cycle-6 mandate 1 / R11): the tool enable/connect paths
    carry the SAME three-class partition as PATCH — no key a tool hands to the
    onboarding-state router may be SERVER-OWNED (a receipt, a probe, an index
    cursor, the CAS token), so a tool path cannot forge a capture status.
    Also asserts no enable tool admits ``**kwargs``, so an arbitrary state key
    cannot be smuggled through the tool surface."""
    import inspect

    from tortoise import mcp_server
    from tortoise.hosted_api import (
        _ALLOWED_STATE_KEYS,
        _PATCH_SERVER_OWNED_KEYS,
    )
    from tortoise.mcp_auth import _current_org_id

    captured = _spy_state_router(monkeypatch)
    tok = _current_org_id.set("team-3540-partition")
    try:
        result = mcp_server.tortoise_onboarding_session_recording(enabled=True)
    finally:
        _current_org_id.reset(tok)
    assert "error" not in result, result

    written = captured.get("team-3540-partition") or set()
    assert written, "the tool path never reached the state router"
    # The tool's own write surface is EXACTLY its two documented keys —
    # non-vacuous, and disjoint from the server-owned set.
    assert written == {"session_recording", "capture_revised"}, sorted(written)
    assert written <= _ALLOWED_STATE_KEYS
    assert written.isdisjoint(_PATCH_SERVER_OWNED_KEYS), sorted(
        written & _PATCH_SERVER_OWNED_KEYS)

    # Non-vacuity of the server-owned set: the capture-evidence family is in
    # it, and the CAS token is deliberately NOT a state key at all — so the
    # partition above is a real filter, not an empty set.
    assert "session_capture_receipt" in _PATCH_SERVER_OWNED_KEYS
    assert "state_version" not in _ALLOWED_STATE_KEYS

    for tool in (mcp_server.tortoise_onboarding_session_recording,
                 mcp_server.tortoise_onboarding_github_connect,
                 mcp_server.tortoise_onboarding_github_index):
        params = inspect.signature(tool).parameters.values()
        assert not any(p.kind is inspect.Parameter.VAR_KEYWORD
                       for p in params), (
            f"{tool.__name__} accepts **kwargs — an arbitrary state key could "
            "be smuggled through the tool surface")


def test_fresh_team_defaults_to_recording_on(client):
    """#1927: a FRESH team (no stored flag) reads session_recording=True
    from the default merge — capture works out of the box, no consent gate.
    (The carve-out lane's embedded DB is shared across tests, so the team id
    is unique per run to prove the default rather than inherited state.)"""
    import uuid

    from tortoise.hosted_api import _get_onboarding_state, _make_sdk
    org_id = f"test-team-1927-default-{uuid.uuid4().hex[:8]}"
    _make_sdk(namespace="registry")._get_registry().query(
        "CREATE (t:Team {id:$id, onboarding_state:$st})",
        params={"id": org_id, "st": "{}"},
    )
    st = _get_onboarding_state(org_id)
    assert st["session_recording"] is True
    assert st["capture_revised"] is False


def test_off_switch_patch_stops_capture_409(client, monkeypatch):
    """#1927: disabling session_recording via the PATCH surface stops
    ingestion — a capture POST returns the clear 409 (not the old 403),
    writes NO Session node and NO receipt, and re-enabling restores capture.
    (The carve-out lane's embedded DB is shared across tests, so the test
    resets its own state shape first, and the registry state writer is a
    MATCH...SET — the Team node must exist.)"""
    from tortoise.hosted_api import _make_sdk
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    _make_sdk(namespace="registry")._get_registry().query(
        "CREATE (t:Team {id:$id, onboarding_state:$st})",
        params={"id": "test-team-1", "st": "{}"},
    )
    # reset to a known on state, then capture works
    r0 = client.patch("/v1/onboarding/state", json={"session_recording": True})
    assert r0.status_code == 200, r0.text
    conv = [{"role": "user", "content": "we decided to ship the memory capture slice"},
            {"role": "assistant", "content": "agreed — capture is default-on now"}]
    r1 = require_answered(client.post("/v1/sessions", json={"conversation": conv}),
                          what="POST /v1/sessions answered")
    assert r1.status_code == 200, r1.text
    sessions_after_on = _make_sdk(namespace="test-team-1")._get_proj().g.query(
        "MATCH (s:Session) RETURN count(s)").result_set[0][0]
    receipts_after_on = {
        k: v for k, v in client.get("/v1/onboarding/state")
        .json()["onboarding"].items()
        if k.startswith("session_capture_receipt") and v
    }
    # off-switch: capture stops with a clear 409
    r2 = client.patch("/v1/onboarding/state", json={"session_recording": False})
    assert r2.status_code == 200, r2.text
    r3 = client.post("/v1/sessions", json={"conversation": conv})
    assert r3.status_code == 409, r3.text
    assert "disabled" in _detail_sentence(r3.json()["detail"])
    # negative side-effects: 409 must NOT write a NEW Session node or a receipt
    st = r3.json()
    assert "session_id" not in st
    g = _make_sdk(namespace="test-team-1")._get_proj().g
    rows = g.query("MATCH (s:Session) RETURN count(s)").result_set
    assert int(rows[0][0]) == int(sessions_after_on), \
        "409 must not write a Session node"
    st2 = client.get("/v1/onboarding/state").json()["onboarding"]
    receipts_after_409 = {k: v for k, v in st2.items()
                          if k.startswith("session_capture_receipt") and v}
    assert receipts_after_409 == receipts_after_on, \
        "409 must not record a new receipt"
    # re-enable: capture works again
    r4 = client.patch("/v1/onboarding/state", json={"session_recording": True})
    assert r4.status_code == 200, r4.text
    r5 = client.post("/v1/sessions", json={"conversation": conv})
    assert r5.status_code == 200, r5.text


def test_patch_off_switch_keeps_receipts(client):
    """#1927 (T1-P8 + T2-P2e): the off-switch PATCH (toggle-off) clears the
    session_recording flag + sets capture_revised, but NEVER clears probes
    or receipts — re-enable resolves receipt-authoritative."""
    from tortoise.hosted_api import _make_sdk, _update_onboarding_state
    _make_sdk(namespace="registry")._get_registry().query(
        "CREATE (t:Team {id:$id, onboarding_state:$st})",
        params={"id": "test-team-1", "st": "{}"},
    )
    _update_onboarding_state(
        "test-team-1",
        session_recording=True,
        install_probe_claude="2026-08-25T00:00:00Z",
        session_capture_receipt_claude="2026-08-25T00:00:00Z",
    )
    r = client.patch("/v1/onboarding/state", json={
        "session_recording": False, "capture_revised": True,
        "capture_ask_shown": True,
    })
    assert r.status_code == 200, r.text
    st = r.json()["onboarding"]
    assert st["session_recording"] is False
    assert st["capture_revised"] is True
    assert st["install_probe_claude"] == "2026-08-25T00:00:00Z", \
        "decline must never clear install probes"
    assert st["session_capture_receipt_claude"] == "2026-08-25T00:00:00Z", \
        "decline must never clear receipts (re-enable is receipt-authoritative)"


# ── Hosted team creation ────────────────────────────────────────

class TestOnboardingTeam:
    def test_create_team(self, client):
        r = client.post("/v1/onboarding/team", json={"name": "acme"})
        assert r.status_code == 200
        body = r.json()
        assert body.get("org_id") or body.get("id")
        assert body.get("name") == "acme"
        assert "key" not in body  # #1716: the response never carries a key

    def test_create_team_keyless_registry(self, client):
        """#1716 registry-lane parity: the sub-team is provisioned KEYLESS —
        no tt_ mint, no api_key hash on the Team node, no APIKey node (a
        minted key whose plaintext is never returned is an unrecoverable
        dead credential; the sub-team stays keyless until a session-key
        mint)."""
        r = client.post("/v1/onboarding/team", json={"name": "keyless"})
        assert r.status_code == 200
        body = r.json()
        assert "key" not in body
        # the registry-lane SDK is the CANONICAL control plane
        # (namespace="registry" → registry_control_plane — #1748: the old
        # namespace=org_id wrote a {org_id}_control_plane graph that no
        # other registry path reads, orphaning the sub-team) — query the
        # same graph the endpoint wrote to.
        reg = _make_sdk(namespace="registry")._get_registry()
        rows = reg.query(
            "MATCH (t:Team {name:'keyless'}) RETURN t.id, t.api_key",
        ).result_set
        assert len(rows) == 1
        tid, team_key_hash = rows[0]
        assert team_key_hash is None  # no dead key hash on the Team node
        n_keys = reg.query(
            "MATCH (k:APIKey {org_id:$tid}) RETURN count(k)",
            params={"tid": tid},
        ).result_set[0][0]
        assert n_keys == 0  # no APIKey node minted for the sub-team

    def test_org_name_validation(self, client):
        r = client.post("/v1/onboarding/team", json={"name": ""})
        assert r.status_code < 500
        # #16812: shared free-text org display-name rule
        r = client.post("/v1/onboarding/team", json={"name": "Ben O'Hara"})
        assert r.status_code == 200, r.text
        assert r.json().get("name") == "Ben O'Hara"
        for bad in ("Bad\x00Name", "line\nbreak", "A" * 65):
            r = client.post("/v1/onboarding/team", json={"name": bad})
            assert r.status_code == 400, (bad, r.text)

    def test_create_team_then_session_key_mint_registry(self, client):
        """#1748 registry-lane journey (the real #1716 escape hatch):
        create sub-team (keyless, but the session user is a REAL owner
        member — no throwaway identity, no hand-inserted membership) →
        session-key mint resolves the membership → the minted key resolves
        on REST → the sub-team is listable and deletable by its owner."""
        from tortoise.hosted_api import get_current_user
        r = client.post("/v1/onboarding/team", json={"name": "journey"})
        assert r.status_code == 200, r.text
        body = r.json()
        assert "key" not in body  # #1716: keyless — no tt_ mint at onboarding
        sub_org_id = body["org_id"]
        # the session user is the owner member (registry Membership node in
        # the CANONICAL control plane — registry_control_plane)
        reg = _make_sdk(namespace="registry")._get_registry()
        rows = reg.query(
            "MATCH (m:Membership {org_id:$tid}) "
            "RETURN m.user_id, m.role, m.status",
            params={"tid": sub_org_id},
        ).result_set
        assert rows == [["user-1", "owner", "active"]], rows
        # no APIKey node minted for the keyless sub-team
        n_keys = reg.query(
            "MATCH (k:APIKey {org_id:$tid}) RETURN count(k)",
            params={"tid": sub_org_id},
        ).result_set[0][0]
        assert n_keys == 0
        # session-key mint (registry lane) — resolves the owner membership.
        # #1970 coverage preservation: under per-test isolation the registry
        # is FRESH, so user-1 has exactly ONE membership — the mint's
        # >1-membership disambiguation branch (the production multi-team
        # shape: a user with several memberships passes org_id) would go
        # silently dead. Seed a deterministic SECOND active owner membership
        # on another team so the branch is exercised, not inherited from
        # shared-session leftovers.
        import uuid
        seed_org_id = f"seed-team-{uuid.uuid4().hex[:8]}"
        assert seed_org_id != sub_org_id
        reg.query(
            "CREATE (t:Team {id:$tid, name:'seed-other', tier:'free'})",
            params={"tid": seed_org_id},
        )
        reg.query(
            "CREATE (m:Membership {org_id:$tid, user_id:'user-1', "
            "role:'owner', status:'active'})",
            params={"tid": seed_org_id},
        )
        # self-verifying precondition: the seed must be LIVE (the mint filters
        # user_id + status:'active' + org_id <> '' — a wrong shape silently
        # reverts to the single-membership branch, defeating the coverage
        # intent).
        n_active = reg.query(
            "MATCH (m:Membership {user_id:'user-1', status:'active'}) "
            "WHERE m.org_id <> '' RETURN count(m)",
        ).result_set[0][0]
        assert n_active == 2, "multi-team disambiguation seed must be active"
        app.dependency_overrides[get_current_user] = lambda: {
            "user_id": "user-1", "email": "user-1@example.com"}
        r2 = client.post("/v1/session/key", json={
            "purpose": "bootstrap", "org_id": sub_org_id})
        assert r2.status_code == 200, r2.text
        key = r2.json()["key"]
        assert key.startswith("tt_")
        assert r2.json()["org_id"] == sub_org_id
        # the minted key resolves on REST (registry APIKey node)
        app.dependency_overrides.clear()
        r3 = client.get("/v1/team",
                        headers={"Authorization": f"Bearer {key}"})
        assert r3.status_code == 200, r3.text
        assert r3.json()["org_id"] == sub_org_id
        # listable by the owner (GET /v1/organizations)
        app.dependency_overrides[get_current_user] = lambda: {
            "user_id": "user-1", "email": "user-1@example.com"}
        r4 = client.get("/v1/organizations")
        assert r4.status_code == 200, r4.text
        assert any(t["org_id"] == sub_org_id for t in r4.json())
        # deletable by the owner (DELETE /v1/organizations/{id})
        r5 = client.delete(f"/v1/organizations/{sub_org_id}")
        assert r5.status_code in (200, 202), r5.text

    def test_create_team_requires_session_user_registry(self, client):
        """#1748: no session user on the team context → 403 (never an
        owner-less orphan sub-team)."""
        from tortoise.hosted_api import get_current_org
        app.dependency_overrides[get_current_org] = lambda: {
            "org_id": "test-team-1", "tier": "free", "key_id": "k1",
            # C5 #2114: key_id-bearing dicts must carry the C2 owner class —
            # deleg-NULL + scopes [] resolves legacy_full_access True at auth
            # time (see test_hosted_api TEST_TEAM). A scope-less minted shape
            # would 403 the C5 _require_scope gates on the seeded endpoints.
            "legacy_full_access": True, "max_users": 1, "max_graphs": 1,
            "max_teams": 1,
            "session_user_id": None,
        }
        r = client.post("/v1/onboarding/team", json={"name": "orphan"})
        assert r.status_code == 403, r.text
        reg = _make_sdk(namespace="registry")._get_registry()
        assert reg.query(
            "MATCH (t:Team {name:'orphan'}) RETURN count(t)",
        ).result_set[0][0] == 0

    def test_create_team_reentry_409(self, client):
        """#1970 falsification pin: the #1877 one-shot guard is production-
        intended, not a regression. A second sub-team create on the SAME
        team must 409 ("Sub-team already created") — the wizard creates the
        sub-team ONCE. NOTE: the guard reads the MAIN team's PERSISTED
        onboarding state and `_write_onboarding_state` is a MATCH...SET that
        silently no-ops when the parent Team node is absent (`team_create`
        provisions only the SUB-team node) — so the test seeds the parent
        node first; without the seed both POSTs 200 and the guard never
        fires."""
        _make_sdk(namespace="registry")._get_registry().query(
            "CREATE (t:Team {id:$id, onboarding_state:$st})",
            params={"id": "test-team-1", "st": "{}"},
        )
        r1 = client.post("/v1/onboarding/team", json={"name": "reentry-1"})
        assert r1.status_code == 200, r1.text
        # name validation runs BEFORE the guard — a valid name is required
        # to reach the 409 (an invalid/empty name would 400 instead).
        r2 = client.post("/v1/onboarding/team", json={"name": "reentry-2"})
        assert r2.status_code == 409, r2.text
        assert r2.json()["detail"] == "Sub-team already created"


# ── Register (self-service provisioning) ────────────────────────

class TestRegister:
    def test_register_invalid_email(self, client):
        r = client.post("/v1/register", json={"email": "not-an-email", "password": "x"})
        assert r.status_code < 500  # 400/422 validation, not crash

    def test_register_missing_fields(self, client):
        r = client.post("/v1/register", json={})
        assert r.status_code < 500


# ── #1727 Slice 2 (Task 11): STATE-KEY REGISTRATION TABLE ────────────
# Every capture-surface key must be registered in BOTH live default-state
# dicts + _ALLOWED_STATE_KEYS + the PATCH model — an unregistered key is
# silently dropped by the _update_onboarding_state allowlist filter. The
# parametrized test below makes the registration self-verifying.

# The plan's registration table: capture receipts (bare + per-harness),
# per-harness last-attempt failures, the re-ask flags, and the install
# probes. PATCH model fields use underscores (pydantic field names cannot
# carry hyphens) — the mapping table drives both the registration check and
# the PATCH round-trip.
# #1893: TYPE-AWARE tuple form — (patch_field, sample_value). The sample
# value is PATCHed and must round-trip (bool keys take True; timestamp keys
# take an ISO string; scope keys take a small non-empty sample).
_STATE_KEY_TABLE: dict[str, tuple[str, object]] = {
    # #1924: per-source ENABLE intent. Unlike every other bool in this table —
    # which samples True — these PATCH False on purpose: the OFF direction IS
    # the bug the key exists to fix, so the round-trip must prove a False
    # survives the merge (True-only coverage would never exercise off).
    "issues_enabled": ("issues_enabled", False),
    "docs_enabled": ("docs_enabled", False),
    # #1894: last-indexed timestamps (ISO strings, server-stamped at
    # completion — registered like every other capture/state key).
    "github_indexed_at": ("github_indexed_at", "2026-08-25T00:00:00Z"),
    "github_docs_indexed_at": ("github_docs_indexed_at", "2026-08-25T00:00:00Z"),
    "capture_revised": ("capture_revised", True),
    "capture_ask_shown": ("capture_ask_shown", True),
    # #4258: the per-org "capture also extracts into memory" user setting.
    # The sample is the NON-default (False) — with the default True a dropped
    # write would be masked by the GET merge, so the round-trip could not fail.
    "capture_extract": ("capture_extract", False),
    "session_capture_receipt": ("session_capture_receipt", "2026-08-25T00:00:00Z"),
    "session_capture_receipt_claude": ("session_capture_receipt_claude", "2026-08-25T00:00:00Z"),
    "session_capture_receipt_claude-desktop": ("session_capture_receipt_claude_desktop", "2026-08-25T00:00:00Z"),
    "session_capture_receipt_claude-web": ("session_capture_receipt_claude_web", "2026-08-25T00:00:00Z"),
    "session_capture_receipt_codex": ("session_capture_receipt_codex", "2026-08-25T00:00:00Z"),
    "session_capture_receipt_cursor": ("session_capture_receipt_cursor", "2026-08-25T00:00:00Z"),
    "session_capture_receipt_pi": ("session_capture_receipt_pi", "2026-08-25T00:00:00Z"),
    # #2120: OpenClaw joins the harness vocabulary, so its two derived
    # server-owned keys need their PATCH field here — the coverage guard in
    # test_capture_verification_keys_not_client_writable is what reds when a
    # harness is added without them (no PATCH field ⇒ the 403 refusal for that
    # key can never be asserted, and the key would be silently untested).
    "session_capture_receipt_openclaw": ("session_capture_receipt_openclaw", "2026-08-25T00:00:00Z"),
    # #2121: Hermes joins the vocabulary for the same reason as OpenClaw above
    # — its derived server-owned keys need a PATCH field or the 403 refusal for
    # them can never be asserted (the coverage guard below is what reds).
    "session_capture_receipt_hermes": ("session_capture_receipt_hermes", "2026-08-25T00:00:00Z"),
    # #15607: Antigravity joins the vocabulary — its derived receipt/last-error
    # pair and its install probe need PATCH fields here for the same reason as
    # OpenClaw's and Hermes' above (the coverage guard below is what reds).
    "session_capture_receipt_antigravity": ("session_capture_receipt_antigravity", "2026-08-25T00:00:00Z"),
    "session_capture_last_error_antigravity": ("session_capture_last_error_antigravity", "2026-08-25T00:00:00Z"),
    "install_probe_antigravity": ("install_probe_antigravity", "2026-08-25T00:00:00Z"),
    # #2124: Devin CLI joins the session vocabulary so `sessions import
    # --harness devin` reaches the store; its derived capture keys need PATCH
    # fields here (the coverage guard below reds when one is missing).
    "session_capture_receipt_devin": ("session_capture_receipt_devin", "2026-08-25T00:00:00Z"),
    "session_capture_last_error_devin": ("session_capture_last_error_devin", "2026-08-25T00:00:00Z"),
    "install_probe_devin": ("install_probe_devin", "2026-08-25T00:00:00Z"),
    "record_off_devin": ("record_off_devin", "2026-08-25T00:00:00Z"),
    "session_capture_last_error_claude": ("session_capture_last_error_claude", "2026-08-25T00:00:00Z"),
    "session_capture_last_error_claude-desktop": ("session_capture_last_error_claude_desktop", "2026-08-25T00:00:00Z"),
    "session_capture_last_error_claude-web": ("session_capture_last_error_claude_web", "2026-08-25T00:00:00Z"),
    "session_capture_last_error_codex": ("session_capture_last_error_codex", "2026-08-25T00:00:00Z"),
    "session_capture_last_error_cursor": ("session_capture_last_error_cursor", "2026-08-25T00:00:00Z"),
    "session_capture_last_error_pi": ("session_capture_last_error_pi", "2026-08-25T00:00:00Z"),
    "session_capture_last_error_openclaw": ("session_capture_last_error_openclaw", "2026-08-25T00:00:00Z"),
    "session_capture_last_error_hermes": ("session_capture_last_error_hermes", "2026-08-25T00:00:00Z"),
    "install_probe_claude": ("install_probe_claude", "2026-08-25T00:00:00Z"),
    "install_probe_codex": ("install_probe_codex", "2026-08-25T00:00:00Z"),
    "install_probe_cursor": ("install_probe_cursor", "2026-08-25T00:00:00Z"),
    "install_probe_pi": ("install_probe_pi", "2026-08-25T00:00:00Z"),
    "install_probe_openclaw": ("install_probe_openclaw", "2026-08-25T00:00:00Z"),
    "install_probe_hermes": ("install_probe_hermes", "2026-08-25T00:00:00Z"),
    "record_off_claude": ("record_off_claude", "2026-08-25T00:00:00Z"),
    "record_off_codex": ("record_off_codex", "2026-08-25T00:00:00Z"),
    "record_off_cursor": ("record_off_cursor", "2026-08-25T00:00:00Z"),
    "record_off_pi": ("record_off_pi", "2026-08-25T00:00:00Z"),
    "record_off_openclaw": ("record_off_openclaw", "2026-08-25T00:00:00Z"),
    "record_off_hermes": ("record_off_hermes", "2026-08-25T00:00:00Z"),
    "record_off_antigravity": ("record_off_antigravity", "2026-08-25T00:00:00Z"),
    # #1893: persisted source-scope keys (short repo names / {repo, branch}).
    "github_issues_scope": ("github_issues_scope", ["repo-a", "repo-b"]),
    "github_docs_scope": ("github_docs_scope", [{"repo": "repo-a", "branch": "main"}]),
    # #16013: persisted Step 4 (Additional data sources) Continue marker.
    "data_sources_reviewed": ("data_sources_reviewed", True),
    # #16076 (Slice 2a): server-owned scope-aware probe map. The sample is a
    # dict (never the sentinel string), so the server-owned refusal test below
    # distinguishes the refused PATCH from the sentinel write.
    "probe_scopes": ("probe_scopes", {
        "claude": {"global": "2026-08-25T00:00:00Z", "workspaces": {}}}),
}


def test_state_keys_registered_parametrized(client):
    """Task 11 (cycle-3 P1-2 fix, self-verifying): every capture-surface key is
    REGISTERED — present in BOTH live default-state dicts, the allowlist, and
    the PATCH model — so a key added to the table without registering it
    anywhere fails here (the allowlist filter would otherwise silently drop it
    in production). The OPERATIONAL keys then round-trip through PATCH + GET;
    the server-owned capture/install evidence keys are covered here for
    REGISTRATION only and skipped for the round-trip — their refusal (403, no
    write) is pinned with the value assertion this test never made, in
    ``test_capture_verification_keys_not_client_writable`` below."""
    from tortoise.hosted_api import (
        _ALLOWED_STATE_KEYS,
        _CAPTURE_SERVER_OWNED_KEYS,
        _ONBOARDING_DEFAULT_STATE,
        DEFAULT_ONBOARDING_STATE,
        OnboardingStatePatchRequest,
        _make_sdk,
    )
    from tortoise.sdk import TortoiseSDK  # noqa: F401 (module anchored)
    # Provision the Team node so the round-trip asserts REAL persistence
    # (the state writer is MATCH...SET — a silent no-op without the node;
    # mirrors the #1893 scope tests).
    _make_sdk(namespace="registry")._get_registry().query(
        "CREATE (t:Team {id:$id, onboarding_state:$st})",
        params={"id": "test-team-1", "st": "{}"},
    )
    for state_key, (patch_field, patch_value) in _STATE_KEY_TABLE.items():
        assert state_key in _ONBOARDING_DEFAULT_STATE, \
            f"{state_key} missing from _ONBOARDING_DEFAULT_STATE"
        assert state_key in DEFAULT_ONBOARDING_STATE, \
            f"{state_key} missing from DEFAULT_ONBOARDING_STATE (provision default)"
        assert state_key in _ALLOWED_STATE_KEYS, \
            f"{state_key} missing from _ALLOWED_STATE_KEYS"
        assert patch_field in OnboardingStatePatchRequest.model_fields, \
            f"{state_key} missing from the live PATCH model (field {patch_field})"
        # PATCH round-trip: the type-aware sample value must survive the
        # merge (bool keys take True; timestamp keys take an ISO string;
        # scope keys take a small non-empty sample) AND read back via GET
        # (the node is provisioned, so this is a real persisted round-trip).
        #
        # #3681/#3552: the capture/install EVIDENCE keys (receipts, per-harness
        # last-errors, install probes) are SERVER-OWNED. The registration
        # assertions above still apply to them IN FULL — they must exist on
        # both default dicts, the allowlist and the PATCH model — but the PATCH
        # half of this test now covers CLIENT-WRITABLE keys only (#3552 Target:
        # "the parametrized registration test covers client-writable keys
        # only"). Their refusal is pinned — together with the value assertion
        # this test never made — in
        # ``test_capture_verification_keys_not_client_writable`` below.
        if state_key in _CAPTURE_SERVER_OWNED_KEYS:
            continue
        r = client.patch("/v1/onboarding/state",
                         json={patch_field: patch_value})
        assert r.status_code == 200, r.text
        assert r.json()["onboarding"][state_key] == patch_value, \
            f"{state_key} did not round-trip through PATCH"
        r = client.get("/v1/onboarding/state")
        assert r.json()["onboarding"][state_key] == patch_value, \
            f"{state_key} did not read back through GET"


def test_capture_verification_keys_not_client_writable(client):
    """#3552 Target — an authenticated client PATCH cannot green the capture
    surface: every ``_CAPTURE_SERVER_OWNED_KEYS`` member is refused with 403
    ``server_owned_key`` **and leaves the stored value UNCHANGED**.

    Why the value half is the assertion that matters, and cannot be folded
    into the registration test above: a 403 that still MUTATED the row would
    satisfy any status-only check, and these are exactly the keys that make
    the capture sentence's TENSE true in ``captureStatus.js`` — a
    client-writable receipt fabricates a present-tense claim with nothing
    filed. That is the #3671 false-claim class, one key further down (#3681).

    The endpoint-accepts-writes control is deliberately NOT re-added here. A
    refusal test is satisfiable by a route that simply never writes anything,
    so it is only meaningful beside the writes that DO land — and those already
    exist and pass: ``test_install_probe_round_trip`` (BELOW this test in the
    file) proves ``POST /v1/sessions/install-probe`` still records
    ``install_probe_{h}``, ``test_install_probe_unregistered_harness_422`` pins
    the supported-harnesses-only asymmetry as DELIBERATE rather than a coverage
    gap, and the ``POST /v1/sessions`` 2xx path is proven to record receipts in
    ``tests/test_capture_session.py`` (truthy ``session_capture_receipt_claude``
    assertions). The off-switch test in THIS file is deliberately NOT cited as
    a positive control: it only asserts ``receipts_after_409 ==
    receipts_after_on``, which passes empty-vs-empty.

    What this test adds over the existing refusal coverage
    (``test_onboarding_truth_surface.py::TestPatchRefusesFabricatedReceipt`` —
    stronger on the CREDENTIAL axis, parametrized over the agent-key and
    session-JWT lanes and asserting the state setter received NOTHING at all)
    is the PERSISTED-VALUE assertion against a provisioned node, which a
    monkeypatched setter call cannot make. The two are complements, not two
    independent coverages.
    """
    from tortoise.hosted_api import (
        _CAPTURE_SERVER_OWNED_KEYS,
        _make_sdk,
        _update_onboarding_state,
    )
    _make_sdk(namespace="registry")._get_registry().query(
        "CREATE (t:Team {id:$id, onboarding_state:$st})",
        params={"id": "test-team-1", "st": "{}"},
    )
    # Coverage guard: every DERIVED server-owned key must be exercised here.
    # A harness added to _SESSION_HARNESS_VALUES mints new receipt/last-error
    # members, and ``install_probe_*`` is derived from the registration table
    # — so a key can become server-owned with no PATCH field to send it under,
    # which would leave it silently untested (the exact hole the split closes).
    uncovered = _CAPTURE_SERVER_OWNED_KEYS - set(_STATE_KEY_TABLE)
    assert not uncovered, (
        "server-owned key(s) with no PATCH field in _STATE_KEY_TABLE, so their "
        f"refusal cannot be asserted: {sorted(uncovered)}")
    # ...and the OTHER direction, which the guard above cannot see. Dropping a
    # key from the DERIVATION makes it client-writable while leaving THIS test
    # vacuously green (the loop iterates the derived set) and the registration
    # test green too (a client-writable key simply round-trips, which is what
    # it asserts). Three checks follow and their strengths DIFFER — measured,
    # not assumed. Only the middle one is independent:
    #   * the harness loop is NOT independent: _CAPTURE_SERVER_OWNED_KEYS is
    #     computed FROM _SESSION_HARNESS_VALUES, so dropping a harness shrinks
    #     the loop along with the mutation and it stays GREEN (reproduced). It
    #     catches a hand-edited comprehension, not a vocabulary change;
    #   * `_evidence` below IS independent, and it is the check that actually
    #     closes this direction: it derives the receipt/last-error family from
    #     _ALLOWED_STATE_KEYS — a DIFFERENT source from the
    #     _SESSION_HARNESS_VALUES that production derives from — so an evidence
    #     key registered without becoming server-owned is RED here (reproduced:
    #     dropping "pi" reddens at _evidence while the loop stays green);
    #   * `_probes` is a HAND-EDIT CANARY of the same class as the loop, NOT an
    #     independence check: it is one of the union TERMS of
    #     _CAPTURE_SERVER_OWNED_KEYS — character-identical over the same frozen
    #     set — so it holds by construction and cannot fail on any
    #     registration-driven change.
    # A vocabulary change is also caught outside this file
    # (test_cross_surface_harness_vocab_contract pins the exact 6-member set;
    # two test_5051 harness-set assertions), so these are defence in depth
    # rather than the primary guard.
    from tortoise.hosted_api import (
        _ALLOWED_STATE_KEYS,
        _SESSION_HARNESS_VALUES,
    )
    assert "session_capture_receipt" in _CAPTURE_SERVER_OWNED_KEYS, (
        "the bare (harness-less) receipt is server-owned — the legacy hooks' "
        "member and the session-JWT lane's member")
    for _h in _SESSION_HARNESS_VALUES:
        assert f"session_capture_receipt_{_h}" in _CAPTURE_SERVER_OWNED_KEYS, (
            f"receipt for harness {_h!r} is NOT server-owned — it became "
            "client-writable, so a PATCH can fabricate a capture")
        assert f"session_capture_last_error_{_h}" in _CAPTURE_SERVER_OWNED_KEYS, (
            f"last-error for harness {_h!r} is NOT server-owned — it became "
            "client-writable")
    # Derive the same family from the REGISTRATION surface, which the loop
    # above cannot do for itself (see the note): this is the INDEPENDENT check
    # and what catches a receipt key registered for a harness the vocabulary
    # does not name.
    _evidence = {k for k in _ALLOWED_STATE_KEYS
                 if k.startswith(("session_capture_receipt",
                                  "session_capture_last_error"))}
    assert _evidence <= _CAPTURE_SERVER_OWNED_KEYS, (
        "registered capture-evidence keys that are NOT server-owned, so a "
        f"PATCH can fabricate one: {sorted(_evidence - _CAPTURE_SERVER_OWNED_KEYS)}")
    _probes = {k for k in _ALLOWED_STATE_KEYS if k.startswith("install_probe_")}
    assert _probes <= _CAPTURE_SERVER_OWNED_KEYS, (
        "install probes missing from the server-owned set, so a PATCH can "
        f"claim an install that never happened: {sorted(_probes - _CAPTURE_SERVER_OWNED_KEYS)}")

    # A value DISTINCT from the sample the table PATCHes, so "unchanged" is a
    # real assertion rather than a comparison of two identical writes.
    sentinel = "2020-01-01T00:00:00Z"
    for state_key in sorted(_CAPTURE_SERVER_OWNED_KEYS):
        patch_field, sample = _STATE_KEY_TABLE[state_key]
        assert sample != sentinel, (
            f"{state_key}: the sentinel must differ from the PATCHed sample, "
            "or 'unchanged' proves nothing")
        # The TRUSTED path writes it — this is what a client must not reach.
        _update_onboarding_state(
            "test-team-1", _echo=False, **{state_key: sentinel})
        before = client.get("/v1/onboarding/state").json()["onboarding"]
        assert before.get(state_key) == sentinel, (
            f"{state_key}: the server-side write did not land "
            f"({before.get(state_key)!r}) — the assertions below would be "
            "vacuous against a value that was never there")
        r = client.patch("/v1/onboarding/state", json={patch_field: sample})
        assert r.status_code == 403, (
            f"server-owned key {state_key} was client-writable: {r.text}")
        assert r.json()["detail"] == {
            "message": "server_owned_key", "keys": [state_key]}, r.text
        after = client.get("/v1/onboarding/state").json()["onboarding"]
        assert after.get(state_key) == sentinel, (
            f"{state_key}: the refused PATCH still mutated the stored value "
            f"({before.get(state_key)!r} -> {after.get(state_key)!r})")


def test_issues_off_does_not_disconnect_github(client):
    """#1924: the Issues off-toggle is an ENABLE flag, not a disconnect.

    Before #1924 the dashboard's off-toggle PATCHed ``github_connected=False``
    — a full GitHub disconnect that also killed the docs source and forced a
    fresh OAuth round-trip just to hide issues. The dashboard now PATCHes
    ``issues_enabled=False``; this pins the server-side invariant the fix
    rides on: turning the Issues source off leaves the CONNECTION and the
    sibling docs source intact (so re-enabling needs no re-authorization).
    """
    _make_sdk(namespace="registry")._get_registry().query(
        "CREATE (t:Team {id:$id, onboarding_state:$st})",
        params={"id": "test-team-1", "st": "{}"},
    )
    r = client.patch("/v1/onboarding/state", json={"github_connected": True})
    assert r.status_code == 200, r.text
    # the off-toggle's write: issues intent only — nothing about the connection
    r = client.patch("/v1/onboarding/state", json={"issues_enabled": False})
    assert r.status_code == 200, r.text
    body = r.json()["onboarding"]
    assert body["issues_enabled"] is False
    assert body["github_connected"] is True, \
        "turning the Issues source off must NOT disconnect GitHub (#1924)"
    assert body["docs_enabled"] is True, \
        "the sibling docs source must be untouched (#1924)"
    st = client.get("/v1/onboarding/state").json()["onboarding"]
    assert st["github_connected"] is True
    assert st["issues_enabled"] is False


def test_capture_surface_keys_shared_across_defaults():
    """Task 11: the two live default-state dicts expose the SAME capture
    surface — a key registered in one but not the other would diverge
    depending on whether the team was provisioned pre/post-registration."""
    from tortoise.hosted_api import (
        _ONBOARDING_DEFAULT_STATE,
        DEFAULT_ONBOARDING_STATE,
    )
    capture_keys = {k for k in _STATE_KEY_TABLE}
    assert capture_keys <= set(_ONBOARDING_DEFAULT_STATE)
    assert capture_keys <= set(DEFAULT_ONBOARDING_STATE)


# ── #1893: persisted GitHub source-scope keys ────────────────────────────
# The client fixture does NOT provision a Team node, and the state writer is
# MATCH...SET (a silent no-op without the node) — each test provisions
# test-team-1 explicitly (test_install_probe_round_trip pattern) so the
# PATCH→GET round-trips below assert REAL persistence, never in-memory-only
# responses.


def test_scope_keys_explicit_empty_round_trip(client):
    """#1893: [] is a VALID scope value (all repos) and must round-trip as
    [] — the persist path never omits empty (unlike the job builders).
    Provisions the Team node so the write is real, GETs between the seed
    and the clear so BOTH phases are pinned, and asserts the RAW STORED
    jsonb directly (a GET cannot distinguish absent-vs-[] because the
    defaults are [] — the raw read pins the wire form)."""
    import json as _json

    from tortoise.hosted_api import _make_sdk
    from tortoise.sdk import TortoiseSDK  # noqa: F401 (module anchored)
    registry = _make_sdk(namespace="registry")._get_registry()
    registry.query(
        "CREATE (t:Team {id:$id, onboarding_state:$st})",
        params={"id": "test-team-1", "st": "{}"},
    )
    # seed non-empty for BOTH keys — the selection must persist (journey
    # steps 1-2: multi-repo issues + named-branch docs round-trip)
    r = client.patch("/v1/onboarding/state", json={
        "github_issues_scope": ["repo-a", "repo-b"],
        "github_docs_scope": [{"repo": "repo-a", "branch": "dev"}],
    })
    assert r.status_code == 200, r.text
    r = client.get("/v1/onboarding/state")
    assert r.json()["onboarding"]["github_issues_scope"] == ["repo-a", "repo-b"]
    assert r.json()["onboarding"]["github_docs_scope"] == [{"repo": "repo-a", "branch": "dev"}]
    # clear to [] — the clear must land as [] not absent
    r = client.patch("/v1/onboarding/state",
                     json={"github_issues_scope": [], "github_docs_scope": []})
    assert r.status_code == 200, r.text
    got = r.json()["onboarding"]
    assert got["github_issues_scope"] == []
    assert got["github_docs_scope"] == []
    r = client.get("/v1/onboarding/state")
    assert r.json()["onboarding"]["github_issues_scope"] == []
    assert r.json()["onboarding"]["github_docs_scope"] == []
    # WIRE-FORM pin: the raw stored jsonb must contain both keys as [] — a
    # GET readback cannot detect a storage-layer omit-empty regression
    # (the merge default is already []), so read the node directly.
    rows = registry.query(
        "MATCH (t:Team {id:$id}) RETURN t.onboarding_state",
        params={"id": "test-team-1"},
    ).result_set
    assert len(rows) == 1, rows
    stored_raw = rows[0][0]
    stored = _json.loads(stored_raw) if isinstance(stored_raw, str) else (stored_raw or {})
    assert stored.get("github_issues_scope") == []
    assert stored.get("github_docs_scope") == []


def test_scope_keys_invalid_400(client):
    """#1893: PATCH-boundary validation — invalid repo/branch scope entries
    are rejected (400), never stored (mirrors the index endpoints). Seeds a
    valid scope first, then asserts the 400 attempts leave it intact (real
    storage, non-vacuous)."""
    from tortoise.hosted_api import _make_sdk
    from tortoise.sdk import TortoiseSDK  # noqa: F401 (module anchored)
    _make_sdk(namespace="registry")._get_registry().query(
        "CREATE (t:Team {id:$id, onboarding_state:$st})",
        params={"id": "test-team-1", "st": "{}"},
    )
    r = client.patch("/v1/onboarding/state", json={"github_issues_scope": ["ok-repo"]})
    assert r.status_code == 200, r.text
    r = client.patch("/v1/onboarding/state", json={"github_issues_scope": ["bad name!"]})
    assert r.status_code == 400, r.text
    # P3-1 contract: a blank entry INSIDE a non-empty list is rejected
    # (silently dropping it would turn a client bug into an org-wide diff)
    r = client.patch("/v1/onboarding/state", json={"github_issues_scope": ["ok-repo", ""]})
    assert r.status_code == 400, r.text
    r = client.patch("/v1/onboarding/state",
                     json={"github_docs_scope": [{"repo": "ok", "branch": "../../x"}]})
    assert r.status_code == 400, r.text
    r = client.patch("/v1/onboarding/state", json={"github_docs_scope": [{"repo": 123}]})
    assert r.status_code == 400, r.text
    r = client.patch("/v1/onboarding/state",
                     json={"github_docs_scope": [{"repo": "ok", "branch": 123}]})
    assert r.status_code == 400, r.text  # non-str branch → 400 (type-guard before strip, never 500)
    # pydantic boundary: a non-dict docs entry never reaches the validator
    # (list[dict] element type error) — pinned as the deliberate 422.
    r = client.patch("/v1/onboarding/state", json={"github_docs_scope": ["repo-a"]})
    assert r.status_code == 422, r.text
    r = client.get("/v1/onboarding/state")
    # the valid seed survived; nothing invalid was stored
    assert r.json()["onboarding"]["github_issues_scope"] == ["ok-repo"]
    assert r.json()["onboarding"]["github_docs_scope"] == []


def test_scope_branch_normalized_to_null(client):
    """#1893: a docs entry with branch "" (default contract) is persisted as
    null (normalized at the PATCH boundary) — GET returns null, and a repeat
    PATCH of the GET value is stable (no drift). Note: pydantic v2 lax mode
    coerces int→str, so `{"github_issues_scope": [123]}` would store
    ["123"] (a syntactically legal short name) — the 400 contract targets
    genuinely invalid inputs, not lax-coercible ones."""
    from tortoise.hosted_api import _make_sdk
    from tortoise.sdk import TortoiseSDK  # noqa: F401 (module anchored)
    _make_sdk(namespace="registry")._get_registry().query(
        "CREATE (t:Team {id:$id, onboarding_state:$st})",
        params={"id": "test-team-1", "st": "{}"},
    )
    r = client.patch("/v1/onboarding/state", json={
        "github_docs_scope": [{"repo": "repo-a", "branch": ""}]})
    assert r.status_code == 200, r.text
    # REAL persistence: GET reads back the normalized form (null, not "")
    r = client.get("/v1/onboarding/state")
    assert r.json()["onboarding"]["github_docs_scope"] == [{"repo": "repo-a", "branch": None}]
    # re-PATCH the GET value — stable (null stays null)
    r2 = client.patch("/v1/onboarding/state", json={
        "github_docs_scope": [{"repo": "repo-a", "branch": None}]})
    assert r2.status_code == 200, r2.text
    assert r2.json()["onboarding"]["github_docs_scope"] == [{"repo": "repo-a", "branch": None}]


def test_scope_keys_normalized_at_patch(client):
    """#1893: strip/dedupe normalization at the PATCH boundary — issues
    repos are stripped + deduped (_validate_repo_scope); docs entries are
    deduped by repo with a STRIPPED branch. Padded or duplicated values
    never persist."""
    from tortoise.hosted_api import _make_sdk
    from tortoise.sdk import TortoiseSDK  # noqa: F401 (module anchored)
    _make_sdk(namespace="registry")._get_registry().query(
        "CREATE (t:Team {id:$id, onboarding_state:$st})",
        params={"id": "test-team-1", "st": "{}"},
    )
    r = client.patch("/v1/onboarding/state", json={"github_issues_scope": [" a ", "a"]})
    assert r.status_code == 200, r.text
    assert r.json()["onboarding"]["github_issues_scope"] == ["a"]
    r = client.patch("/v1/onboarding/state", json={
        "github_docs_scope": [
            {"repo": "ok", "branch": " dev "},
            {"repo": "ok", "branch": "main"},
        ]})
    assert r.status_code == 200, r.text
    assert r.json()["onboarding"]["github_docs_scope"] == [{"repo": "ok", "branch": "dev"}]


def test_onboarding_defaults_fresh_lists(client):
    """#1893 (code-review P2): the list-typed default keys must NOT be shared
    across teams — _onboarding_defaults() returns fresh list objects per
    call, so an in-place mutation on one team's state never leaks into
    another team's defaults (or the module-level constant)."""
    from tortoise.hosted_api import _onboarding_defaults
    a = _onboarding_defaults()
    b = _onboarding_defaults()
    assert a["github_issues_scope"] == [] and b["github_issues_scope"] == []
    assert a["github_issues_scope"] is not b["github_issues_scope"]
    assert a["github_docs_scope"] is not b["github_docs_scope"]
    # mutating one default must not touch the module-level constant
    a["github_issues_scope"].append("leak")
    from tortoise.hosted_api import _ONBOARDING_DEFAULT_STATE
    assert _ONBOARDING_DEFAULT_STATE["github_issues_scope"] == []
    assert b["github_issues_scope"] == []


# ── #1727 Slice 2 (Task 14, T2-P1): install-probe round-trip ────────────


def test_install_probe_round_trip(client):
    """Task 14 (T2-P1): POST /v1/sessions/install-probe records the
    install_probe_{harness} REGISTERED state key (harness + server timestamp
    only — no content) and reads back. The probe is NOT consent-gated (it's
    install telemetry, so the dashboard can show install status before
    consent), but it IS get_current_org-gated (auth required — probes are
    per-team state)."""
    # Provision the Team node so state writes persist (the state writer is
    # MATCH...SET — a silent no-op without the node).
    from tortoise.hosted_api import _get_onboarding_state, _make_sdk
    from tortoise.sdk import TortoiseSDK  # noqa: F401 (module anchored)
    _make_sdk(namespace="registry")._get_registry().query(
        "CREATE (t:Team {id:$id, onboarding_state:$st})",
        params={"id": "test-team-1", "st": "{}"},
    )
    r = client.post("/v1/sessions/install-probe",
                    json={"harness": "claude"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["harness"] == "claude", body
    assert body["probe_at"], "server must stamp the probe time"
    state = _get_onboarding_state("test-team-1")
    assert state.get("install_probe_claude") == body["probe_at"], \
        "install_probe_claude must be recorded verbatim (server-stamped)"
    # pi probe lands on its own registered key (per-harness isolation).
    r2 = client.post("/v1/sessions/install-probe",
                     json={"harness": "pi"})
    assert r2.status_code == 200, r2.text
    state2 = _get_onboarding_state("test-team-1")
    assert state2.get("install_probe_pi") == r2.json()["probe_at"]
    # #14958 / #15764: all capture-capable harnesses (e.g. codex) can probe, and
    # active=False records record_off_<h> while a subsequent active=True clears it.
    r_codex = client.post("/v1/sessions/install-probe",
                          json={"harness": "codex"})
    assert r_codex.status_code == 200, r_codex.text
    assert _get_onboarding_state("test-team-1").get("install_probe_codex") == r_codex.json()["probe_at"]
    r_off = client.post("/v1/sessions/install-probe",
                        json={"harness": "claude", "active": False})
    assert r_off.status_code == 200, r_off.text
    assert r_off.json()["active"] is False
    st_off = _get_onboarding_state("test-team-1")
    assert st_off.get("record_off_claude") == r_off.json()["probe_at"]
    r_on = client.post("/v1/sessions/install-probe",
                       json={"harness": "claude", "active": True})
    assert r_on.status_code == 200, r_on.text
    st_on = _get_onboarding_state("test-team-1")
    assert st_on.get("record_off_claude") is None
    assert st_on.get("install_probe_claude") == r_on.json()["probe_at"]


def test_install_probe_unregistered_harness_422(client):
    """Task 14: a harness with no REGISTERED install_probe_ key (claude-desktop /
    claude-web — non-recorder teach-human harnesses) → 422 at the model
    boundary, never a silent drop (an unregistered key would be discarded by
    the allowlist filter and look like a recorded probe)."""
    from tortoise.hosted_api import _make_sdk
    _make_sdk(namespace="registry")._get_registry().query(
        "CREATE (t:Team {id:$id, onboarding_state:$st})",
        params={"id": "test-team-1", "st": "{}"},
    )
    r = client.post("/v1/sessions/install-probe",
                    json={"harness": "claude-desktop"})
    assert r.status_code == 422, r.text


def test_install_probe_requires_auth(unauth_client):
    """Task 14: the probe is get_current_org-gated — no auth, no probe."""
    r = unauth_client.post("/v1/sessions/install-probe",
                           json={"harness": "claude"})
    assert r.status_code == 401, r.text


def test_install_probe_not_gated_by_off_switch(client):
    """#1927: a team with recording DISABLED (session_recording=False)
    still records the probe — the probe is unconditional install telemetry
    (harness + timestamp only), deliberately NOT gated on the off-switch so
    the dashboard can show install status. The capture POST itself returns
    the off-switch 409."""
    from tortoise.hosted_api import _get_onboarding_state, _make_sdk, _update_onboarding_state
    _make_sdk(namespace="registry")._get_registry().query(
        "CREATE (t:Team {id:$id, onboarding_state:$st})",
        params={"id": "test-team-1", "st": "{}"},
    )
    _update_onboarding_state("test-team-1", session_recording=False)
    r = client.post("/v1/sessions/install-probe",
                    json={"harness": "claude"})
    assert r.status_code == 200, r.text
    assert _get_onboarding_state("test-team-1").get("install_probe_claude")
    # the off-switch is untouched: a disabled capture POST is a clear 409.
    r2 = client.post("/v1/sessions",
                     json={"conversation": [
                         {"role": "user", "content": "hello"}]})
    assert r2.status_code == 409, r2.text
    assert "disabled" in _detail_sentence(r2.json()["detail"])


def test_install_probe_scope_lifecycle_and_backward_compat(client):
    """#16076 (Slice 2a): one coarse behavioral pass over the scope-aware
    install-probe transition — legacy unscoped compat, workspace/global/both
    transitions, the conditional ``record_off_antigravity`` gate (#16054), the
    64-workspace cap, and 422 validation."""
    from tortoise.hosted_api import (
        _PROBE_SCOPES_MAX_WORKSPACES,
        _apply_install_probe_state,
        _get_onboarding_state,
    )
    _seed_registry_team("test-team-1")
    probe = lambda **kw: client.post("/v1/sessions/install-probe", json=kw)  # noqa: E731

    # ── legacy unscoped compat: additive response fields, global semantics ──
    r = probe(harness="antigravity")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["harness"] == "antigravity"
    assert body["scope"] is None
    assert body["installed_scopes"] == "global", body
    assert body["workspace_count"] == 0, body
    assert body["record_off_stamped"] is False, body
    state = _get_onboarding_state("test-team-1")
    assert state.get("install_probe_antigravity") == body["probe_at"]
    assert state.get("record_off_antigravity") is None
    entry = state["probe_scopes"]["antigravity"]
    assert entry["global"] == body["probe_at"]
    assert entry["workspaces"] == {}

    # ── workspace on → global + workspace coexist ("both") ──
    r = probe(harness="antigravity", active=True, scope="workspace",
              workspace_id="ws_abc")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["scope"] == "workspace", body
    assert body["installed_scopes"] == "both", body
    assert body["workspace_count"] == 1, body
    entry = _get_onboarding_state("test-team-1")["probe_scopes"]["antigravity"]
    assert set(entry["workspaces"]) == {"ws_abc"}
    assert entry["global"]  # still set from the legacy on

    # ── off --scope global with a live workspace → repo-only, NO record_off ──
    r = probe(harness="antigravity", active=False, scope="global")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["installed_scopes"] == "repo-only", body
    assert body["workspace_count"] == 1, body
    assert body["record_off_stamped"] is False, body  # #16054: repo seam alive
    state = _get_onboarding_state("test-team-1")
    assert state.get("record_off_antigravity") is None, \
        "record_off must NOT stamp while a workspace seam still captures"
    assert state["probe_scopes"]["antigravity"]["global"] is None

    # ── off --scope workspace removes ONLY that wid → fully off, record_off ──
    r = probe(harness="antigravity", active=False, scope="workspace",
              workspace_id="ws_abc")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["installed_scopes"] == "none", body
    assert body["workspace_count"] == 0, body
    assert body["record_off_stamped"] is True, body
    state = _get_onboarding_state("test-team-1")
    assert state.get("record_off_antigravity") == body["probe_at"]
    assert state["probe_scopes"]["antigravity"]["workspaces"] == {}

    # ── unscoped active=False refuses to stamp while a workspace is live ──
    probe(harness="antigravity", active=True, scope="workspace",
          workspace_id="ws_x")  # re-arm: also clears record_off
    r = probe(harness="antigravity", active=False)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["installed_scopes"] == "repo-only", body
    assert body["record_off_stamped"] is False, body
    assert _get_onboarding_state("test-team-1").get("record_off_antigravity") is None

    # ── 64-workspace cap evicts the OLDEST timestamp (pure transition) ──
    state: dict = {}
    for i in range(_PROBE_SCOPES_MAX_WORKSPACES + 1):
        _, count, _ = _apply_install_probe_state(
            state, harness="antigravity", now=f"t{i:03d}",
            active=True, scope="workspace", workspace_id=f"ws_{i}")
    assert count == _PROBE_SCOPES_MAX_WORKSPACES
    workspaces = state["probe_scopes"]["antigravity"]["workspaces"]
    assert len(workspaces) == _PROBE_SCOPES_MAX_WORKSPACES
    assert "ws_0" not in workspaces, "the oldest workspace was not evicted"
    assert "ws_1" in workspaces
    assert f"ws_{_PROBE_SCOPES_MAX_WORKSPACES}" in workspaces

    # ── 422 validation ──
    assert probe(harness="antigravity", scope="invalid").status_code == 422
    assert probe(harness="antigravity", scope="global",
                 workspace_id="ws_x").status_code == 422
    assert probe(harness="antigravity", scope="workspace",
                 workspace_id="a/b").status_code == 422
    assert probe(harness="antigravity", scope="workspace",
                 workspace_id="a..b").status_code == 422
    assert probe(harness="antigravity", scope="workspace",
                 workspace_id="x" * 65).status_code == 422


def test_cross_surface_harness_vocab_contract():
    """#1727 (Task 11, T2-P2d): the analytics harness values are a subset of
    the SessionRequest harness Literal — one value set across surfaces (both
    code comments in hosted_api.py pin this contract; this test enforces it).

    #2936: the second half is the WIZARD contract — every leaf the chooser can
    select must resolve, through the SAME alias table the beacon uses, into
    that vocabulary. It used to read `HARNESS_ORDER`, which has no
    `codexDesktop` row: #2912 added that leaf as a UI-only SURFACE id, so the
    check that exists to catch wizard/server drift could not see the drift the
    issue is about. The frontend set is now the chooser vocabulary
    (`HARNESS_FAMILIES`) mapped through `HARNESS_ANALYTICS_ALIASES`.
    """
    import re
    from pathlib import Path

    from tortoise.hosted_api import (
        _HARNESS_ANALYTICS_VALUES,
        _SECTION_ANALYTICS_VALUES,
        _SESSION_HARNESS_VALUES,
    )

    # 1. server-side subset contract (analytics ⊆ SessionRequest Literal).
    assert _HARNESS_ANALYTICS_VALUES <= _SESSION_HARNESS_VALUES
    # The analytics vocabulary is the DASHBOARD copy-attribution beacon's set —
    # it must stay exactly the wizard's leaf population (asserted below).  The
    # SessionRequest vocabulary is a SUPERSET: #2120 added OpenClaw (which ships
    # no live dashboard copy row — it installs through `tortoise sessions
    # import`, and no HARNESS_INSTALL entry is rendered for it), and #2121 added
    # Hermes.  #15545 stage 3 then made Hermes a LIVE chooser leaf, so it gained
    # a copy row and joined the analytics set too — the analytics enum is not
    # the receipt-key set, and `hermes` was already a session member.
    assert set(_HARNESS_ANALYTICS_VALUES) == {
        "claude", "claude-desktop", "claude-web", "codex", "cursor", "pi",
        "hermes",
        # #15607 stage 3: Antigravity is a LIVE chooser leaf, so its copy
        # beacons must be attributable. It is also a SUCCESS-seam member, so
        # #1701's "one value set" reading holds: no new receipt key is minted
        # beyond the one its session membership already derives.
        "antigravity",
    }
    assert frozenset({
        "claude", "claude-desktop", "claude-web", "codex", "cursor", "pi",
        "openclaw", "hermes", "antigravity", "devin",
    }) == _SESSION_HARNESS_VALUES

    # 2. the WIZARD contract (#2936). The client declares only the EXCEPTIONS
    # (`HARNESS_ANALYTICS_ALIASES`); the vocabulary itself stays server-owned,
    # so it is never restated in JS where it could drift.
    root = Path(__file__).resolve().parent.parent
    harnesses_js = (root / "website/apps/dashboard/src/harnesses.js").read_text()

    alias_src = re.search(
        r"export const HARNESS_ANALYTICS_ALIASES\s*=\s*Object\.freeze\(\{([^}]*)\}\)",
        harnesses_js)
    assert alias_src, "HARNESS_ANALYTICS_ALIASES not found in harnesses.js"
    aliases: dict[str, str | None] = {}
    for entry in alias_src.group(1).split(","):
        entry = entry.strip()
        if not entry:
            continue
        key, _, value = entry.partition(":")
        value = value.strip()
        aliases[key.strip().strip("'\"")] = None if value == "null" else value.strip("'\"")

    # The chooser's leaf population: family ids + surface ids (a single-surface
    # family's surface IS its id, so the union dedupes).
    fam_src = harnesses_js[
        harnesses_js.index("export const HARNESS_FAMILIES"):
        harnesses_js.index("export const HARNESS_FAMILY_IDS")]
    chooser_leaves = set(re.findall(r"id:\s*'([^']+)'", fam_src))
    # #9660 owner ruling (2026-10-23): `chatgpt` joined the chooser as a
    # single-choice family — the selection it reverses is the #2698/#2912
    # EXCLUSION, not the #1701 vocabulary decision (see 2b, unchanged).
    assert chooser_leaves == {
        "claude", "claude-desktop", "claude-web", "codex", "codexDesktop",
        "cursor", "pi", "hermes", "chatgpt", "antigravity", "grokbot",
    }, ("the chooser leaf population moved — re-check the analytics bridge "
        "(HARNESS_ANALYTICS_ALIASES) for the new leaf; #2936")

    def attributed(leaf: str) -> str | None:
        """`analyticsHarnessOf`'s rule, verbatim: an alias wins (a `null` alias
        means NOT attributable), anything else is its own value."""
        return aliases.get(leaf, leaf)

    # 2a. Every leaf the LIVE wizard can put on screen resolves into the
    # vocabulary — and the resolved set IS the vocabulary, so a narrowed or
    # renamed server enum reds here too. #9660: `chatgpt` is now reachable but
    # DELIBERATELY inert (its alias is null — #1701 keeps the session vocabulary
    # closed to a harness that never files one), so it is excluded here and
    # pinned as the ONLY such leaf immediately below.
    attributed_leaves = chooser_leaves - {"chatgpt", "grokbot"}
    emitted = {attributed(leaf) for leaf in attributed_leaves}
    assert None not in emitted, (
        f"a chooser leaf has no analytics value — the beacon would emit nothing: "
        f"{sorted(leaf for leaf in attributed_leaves if attributed(leaf) is None)}")
    assert emitted == set(_HARNESS_ANALYTICS_VALUES), (
        f"the wizard's copy attribution must cover exactly the server vocabulary: "
        f"{sorted(emitted)} != {sorted(_HARNESS_ANALYTICS_VALUES)}")
    # The exception list is PINNED: a new non-attributable chooser leaf cannot
    # appear without editing this line, and the reason is recorded next to it.
    assert {leaf for leaf in chooser_leaves if attributed(leaf) is None} == {"chatgpt", "grokbot"}, (
        "#1701: chatgpt and grokbot are the cloud-connector chooser leaves whose copy beacons are inert "
        "(they never file a session, so the server vocabulary stays closed to them) — "
        "widening the vocabulary is a REOPEN of #1701, not a refactor")

    # 2b. The ARCHIVED #1643 render maps the full HARNESS_ORDER, so every tab it
    # can select is either attributable or DELIBERATELY excluded — and the one
    # exclusion is pinned, so a second one cannot appear unnoticed. #1701: the
    # server Literal is NOT widened for chatgpt (it never files sessions), and
    # `test_patch_chatgpt_harness_beacon_is_inert` pins the server stays inert.
    order_m = re.search(r"export const HARNESS_ORDER\s*=\s*\[([^\]]*)\]", harnesses_js)
    assert order_m, "HARNESS_ORDER not found in website/apps/dashboard/src/harnesses.js"
    order = [s.strip().strip("'\"") for s in order_m.group(1).split(",") if s.strip()]
    assert {leaf for leaf in order if attributed(leaf) is None} == {"chatgpt", "grokbot"}
    assert {attributed(leaf) for leaf in order} - {None} == set(_HARNESS_ANALYTICS_VALUES)

    # 2c. The beacon's OTHER enum, same drift class: every section named at a
    # `wizardBeacon(...)` call site must be one the PATCH handler accepts, or
    # the event is dropped exactly like an out-of-vocabulary harness.
    main_jsx = (root / "website/apps/dashboard/src/main.jsx").read_text()
    sections = set(re.findall(r"wizardBeacon\([^,]+,\s*'([^']+)'\)", main_jsx))
    assert sections, "no wizardBeacon(...) call sites found in main.jsx (#2936)"
    assert sections <= _SECTION_ANALYTICS_VALUES, (
        f"a beacon section is outside the server enum: "
        f"{sorted(sections - _SECTION_ANALYTICS_VALUES)}")
    assert sections == {"both", "config", "prompt"}, (
        "the beacon's section population changed — the vocabulary bridge covers "
        "both enums; re-check _SECTION_ANALYTICS_VALUES (#2936)")


# #3552: the last two key families the issue names beside the capture EVIDENCE
# set — the per-repo index cursor and the one-time legacy `-closed` backfill
# marker. Both have a legitimate SERVER writer, which is the issue's own
# precondition for making a key server-owned ("otherwise marking it server-owned
# bricks a client path"): the index walk stores the cursor via
# ``updates = {"github_index_cursor": cursors}`` and the backfill sets
# ``github_legacy_backfill_done=True``. Both are ALSO in the live PATCH model, so
# while they are unowned a normal authenticated client can rewind the cursor
# (re-walk, or SKIP issues) or resurrect the one-time backfill.
#
# Held as a literal set rather than derived from a registration table: unlike
# ``install_probe_*`` these are not minted per harness, so there is no source
# that could generate them, and a derived-only guard would iterate an empty set
# and stay vacuously green (the exact failure mode the sibling test documents).
_OPERATIONAL_SERVER_OWNED_KEYS: dict[str, str] = {
    "github_index_cursor": "github_index_cursor",
    "github_legacy_backfill_done": "github_legacy_backfill_done",
    "github_legacy_backfill_done_by_graph": "github_legacy_backfill_done_by_graph",
    "github_repo_graph_map": "github_repo_graph_map",
    "github_issues_analysis_pending": "github_issues_analysis_pending",
}


def test_operational_keys_not_client_writable(client):
    """#3552 residual — a client PATCH cannot rewind the index cursor or clear
    the one-time legacy backfill marker.

    Complements ``test_capture_verification_keys_not_client_writable``: that one
    covers the capture EVIDENCE family (receipts, per-harness last-errors,
    install probes); this covers the two OPERATIONAL keys #3552 names in the
    same breath, which the derivation there does not reach. Every key must be
    refused with 403 ``server_owned_key`` AND leave its stored value UNCHANGED —
    the value half is what makes this a real assertion, since a 403 that still
    mutated the row would satisfy a status-only check.
    """
    from tortoise.hosted_api import (
        _ALLOWED_STATE_KEYS,
        _PATCH_SERVER_OWNED_KEYS,
        _make_sdk,
        _update_onboarding_state,
    )
    from tortoise.hosted_api import (
        _OPERATIONAL_SERVER_OWNED_KEYS as _HA_OPERATIONAL_SERVER_OWNED_KEYS,
    )
    # Both directions, because the literal above keeps the loop non-vacuous but
    # cannot see the PRODUCTION set: dropping a key from production shrinks this
    # literal along with it, and adding one to production leaves this literal
    # untouched — either way the new key would get no refusal/value coverage.
    # The equality is what closes the drift in both directions.
    assert set(_OPERATIONAL_SERVER_OWNED_KEYS) == set(
        _HA_OPERATIONAL_SERVER_OWNED_KEYS), (
        "the test literal and hosted_api._OPERATIONAL_SERVER_OWNED_KEYS have "
        "drifted — an operational key on one side only is untested: "
        f"{sorted(set(_OPERATIONAL_SERVER_OWNED_KEYS) ^ set(_HA_OPERATIONAL_SERVER_OWNED_KEYS))}")
    # Provision the Team node so the assertions below read REAL persisted state
    # (the state writer is MERGE...SET — a silent no-op without the node).
    _make_sdk(namespace="registry")._get_registry().query(
        "CREATE (t:Team {id:$id, onboarding_state:$st})",
        params={"id": "test-team-1", "st": "{}"},
    )
    for state_key, patch_field in sorted(_OPERATIONAL_SERVER_OWNED_KEYS.items()):
        assert state_key in _ALLOWED_STATE_KEYS, (
            f"{state_key} is not a registered state key — the refusal below "
            "would be vacuous")
        # THE HAZARD, asserted first so a regression fails on the cause and not
        # on a downstream KeyError.
        assert state_key in _PATCH_SERVER_OWNED_KEYS, (
            f"{state_key} is client-writable: an authenticated PATCH can set "
            "it with no server action (rewind the index cursor / re-run the "
            "one-time backfill) — #3552")
        # A value DISTINCT from the sample the client sends, so "unchanged" is a
        # real comparison rather than two identical writes.
        if state_key == "github_index_cursor":
            sentinel: object = {
                "repo-a": {"updated_at": "2020-01-01T00:00:00Z", "number": 1}}
            sample: object = {
                "repo-b": {"updated_at": "2026-08-25T00:00:00Z", "number": 9}}
        elif state_key == "github_issues_analysis_pending":
            sentinel = [{"repo": "acme/sentinel", "number": 1,
                         "attempts": 0}]
            sample = [{"repo": "acme/sample", "number": 2,
                       "attempts": 0}]
        elif state_key == "github_repo_graph_map":
            sentinel = {"acme/sentinel": "g_0000000000000001"}
            sample = {"acme/sample": "g_0000000000000002"}
        elif state_key == "github_legacy_backfill_done_by_graph":
            sentinel = {"g_0000000000000001": True}
            sample = {"g_0000000000000002": True}
        else:
            sentinel = True
            sample = False
        assert sample != sentinel
        # The TRUSTED path writes it — this is what a client must not reach.
        _update_onboarding_state(
            "test-team-1", _echo=False, **{state_key: sentinel})
        before = client.get("/v1/onboarding/state").json()["onboarding"]
        assert before.get(state_key) == sentinel, (
            f"{state_key}: the server-side write did not land "
            f"({before.get(state_key)!r}) — the refusal below would be vacuous "
            "against a value that was never there")
        r = client.patch("/v1/onboarding/state", json={patch_field: sample})
        assert r.status_code == 403, (
            f"server-owned key {state_key} was client-writable: {r.text}")
        assert r.json()["detail"] == {
            "message": "server_owned_key", "keys": [state_key]}, r.text
        after = client.get("/v1/onboarding/state").json()["onboarding"]
        assert after.get(state_key) == before.get(state_key), (
            f"{state_key} CHANGED despite the 403: "
            f"{before.get(state_key)!r} -> {after.get(state_key)!r}")


def test_the_client_seam_turns_a_wait_bound_refusal_into_an_inconclusive_skip(
        monkeypatch):
    """#8802: the deterministic refusal pin for this module's client seams.

    No load and no wall-clock wait: the bound is forced to 0 s, so the refusal
    comes from the REAL ``WaitBoundMiddleware``. ``/v1/onboarding/state`` is the
    route every fixture in this file reads and it is not exempt from the bound.
    The plain-client control is the non-vacuity leg — it is the exact
    ``assert 504 == 200`` shape this conversion removes, and it goes RED if
    the route is ever exempted (the middleware stops refusing, so the
    control's 504 assertion fails).
    """
    from tortoise import mcp_auth
    from tortoise.hosted_api import _TRANSPORT_WAIT_BOUND_EXEMPT

    route = ("GET", "/v1/onboarding/state")
    assert route not in _TRANSPORT_WAIT_BOUND_EXEMPT
    monkeypatch.setattr(mcp_auth, "_TRANSPORT_WAIT_BOUND_S", 0.0)
    with TestClient(app) as raw:
        assert raw.get("/v1/onboarding/state").status_code == 504
    with verdict_client(app) as tc, pytest.raises(pytest.skip.Exception) as excinfo:
        tc.get("/v1/onboarding/state")
    message = str(excinfo.value)
    assert "INCONCLUSIVE [#5049]" in message
    assert "GET /v1/onboarding/state answered" in message
