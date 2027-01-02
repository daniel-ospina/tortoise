"""Activation and usage have distinct lifetimes (#17705).

New graph edges gate the seed, first-use and decision milestones. A genuine
decision can re-emit after a false edge is repaired (#3912). Usage events
continue on every successful action, including after setup has completed.
"""
from __future__ import annotations

import os
import threading

os.environ.setdefault("TORTOISE_SECRET_PEPPER", "test-static-pepper")
os.environ.setdefault(
    "TORTOISE_ENCRYPTION_KEY", "I2n-E3K857hF9ENLgrOZ8YBPkEB4tu4jyrb1aJMUtnI=")

import pytest
from fastapi.testclient import TestClient

import tortoise.analytics as analytics
from tests._http_fixtures import patched_tortoise_sdk
from tortoise import hosted_api
from tortoise import mcp_server as mcp
from tortoise.hosted_api import app, get_current_org
from tortoise.mcp_auth import SELFHOST_ORG_ID, _current_org_id
from tortoise.onboarding import state as onboarding_state

ORG = "org-2006-telemetry"
# A UUID, not a placeholder: `_onboarding_distinct_id` passes only UUID-shaped
# candidates (the same gate the #2600 `actor_user_id` alias uses), so the
# funnel identity assertions below exercise the real contract.
USER = "3f1a7c2e-9b84-4d51-a0c6-71e2ab5f8d30"
# #3671: a step checkpoint now requires an AGENT credential — a session JWT is
# refused 403 — so this org is the AGENT lane (`key_id`, no `session_user_id`).
# `actor_user_id` is the #2600 alias of the key's `created_by` and keeps the
# UUID funnel identity the W11 events join on.
TEAM = {
    "org_id": ORG, "tier": "free", "key_id": "k1",
    "legacy_full_access": True, "max_users": 1, "max_graphs": 1,
    "max_teams": 1, "max_points": 10000, "max_sessions": None,
    "actor_user_id": USER,
}


class _StepEdgeStore:
    """A miniature COMPLETED_STEP edge store — the REAL once-only semantics.

    ``write_completed_step`` MERGEs the edge and reports ``created`` True only
    for the call that created it; every replay sees the edge and reports
    False. Two different writers share one store, which is how the
    multi-writer test gets the cross-writer (not per-process) dedup.
    """

    def __init__(self):
        self.edges: set[tuple[str, str]] = set()
        self.writes: list[str] = []

    def write(self, proj, org_id, step_id, *, status_from_mirror=None):
        self.writes.append(step_id)
        key = (org_id, step_id)
        created = key not in self.edges
        self.edges.add(key)
        return {"created": created, "step_id": step_id}


@pytest.fixture
def emitted(monkeypatch):
    """Capture PostHog calls (module state is env-derived at import)."""
    calls: list[dict] = []
    monkeypatch.setattr(analytics.posthog, "disabled", False)
    monkeypatch.setattr(analytics.posthog, "capture",
                        lambda **kw: calls.append(kw))
    return calls


def _events(calls, name):
    return [c for c in calls if c["event"] == name]


@pytest.fixture
def edges(monkeypatch):
    """Install the edge store + stub the graph legs it does not need."""
    store = _StepEdgeStore()
    monkeypatch.setattr(onboarding_state, "write_completed_step", store.write)
    monkeypatch.setattr(hosted_api, "_graph_available", lambda org_id: True)
    monkeypatch.setattr(hosted_api, "_org_proj", lambda org_id: object())
    monkeypatch.setattr(hosted_api, "_maybe_apply_completion",
                        lambda org_id: False)
    monkeypatch.setattr(hosted_api, "_get_onboarding_state",
                        lambda org_id: {})
    monkeypatch.setattr(hosted_api, "_get_onboarding_projection",
                        lambda org_id: {"onboarding_complete": False,
                                        "completed_steps": []})
    return store


@pytest.fixture
def client(tmp_path, edges, emitted):
    """TestClient with auth overridden to ORG (embedded temp DB, no network)."""
    with patched_tortoise_sdk(str(tmp_path / "w11.db")):
        app.dependency_overrides[get_current_org] = lambda: dict(TEAM)
        with TestClient(app) as tc:
            yield tc
        app.dependency_overrides.clear()


@pytest.fixture
def org_ctx(monkeypatch):
    """The MCP plane's request-scoped org (hosted, not selfhost)."""
    token = _current_org_id.set(ORG)
    mcp._onboarding_state_cache.pop(ORG, None)
    try:
        yield ORG
    finally:
        _current_org_id.reset(token)
        mcp._onboarding_state_cache.pop(ORG, None)


def _checkpoint(client, step):
    return client.post("/v1/onboarding/state/checkpoint", json={"step": step})


# ── the core: exact-once per edge creation ────────────────────────────

@pytest.mark.parametrize("capability", ["business_map", "integration", "memory_capture"])
@pytest.mark.asyncio
async def test_workspace_use_does_not_require_an_agent(monkeypatch, emitted, edges, capability):
    from types import SimpleNamespace

    node = {"status": "active", "fork": None}
    sdk = SimpleNamespace(_get_proj=lambda: object(), close=lambda: None)
    request_thread = threading.get_ident()

    def resolve(org_id):
        assert threading.get_ident() != request_thread
        return "moved"

    def construct(org_id, moved):
        assert threading.get_ident() == request_thread
        assert (org_id, moved) == (ORG, "moved")
        return sdk

    monkeypatch.setattr(hosted_api, "_org_default_namespace", resolve)
    monkeypatch.setattr(hosted_api, "_org_sdk_from_name", construct)
    monkeypatch.setattr(onboarding_state, "read_onboarding_node", lambda *args: node)

    def complete(org_id, *, sdk):
        assert (org_id, "first-use-observed") in edges.edges
        node["status"] = "complete"
        return True

    monkeypatch.setattr(hosted_api, "_maybe_apply_completion", complete)
    await hosted_api._observe_workspace_use(ORG, capability)
    await hosted_api._observe_workspace_use(ORG, capability)
    assert node["status"] == "complete"
    expected = {(ORG, "first-use-observed")}
    if capability == "memory_capture":
        expected.add((ORG, "first-points-filed"))
    assert edges.edges == expected
    assert len(_events(emitted, "onboarding_first_use")) == 1
    assert len(_events(emitted, "capability_used")) == 2


def test_recall_is_usage_only_when_a_memory_was_returned(emitted, monkeypatch):
    from tortoise import memory_feedback

    monkeypatch.setattr(memory_feedback, "emit_injection_event", lambda *args, **kw: None)
    monkeypatch.setattr(memory_feedback, "resolve_tenant", lambda org: None)
    monkeypatch.setattr(memory_feedback, "surfaced_ids_from_session_context",
                        lambda result: result["ids"])
    for ids, manual, reason in [([], True, None), (["private"], False, "error"),
                                (["private"], True, None), (["private"], False, None)]:
        hosted_api._emit_context_injection_telemetry(
            {"org_id": ORG}, surface="session_digest", manual=manual, latency_ms=2,
            result={"ids": ids, "degraded_reason": reason})
    assert [e["properties"]["capability"] for e in emitted] == ["memory_recall", "auto_injection"]
    assert "private" not in str(emitted)


class TestExactOnce:
    def test_checkpoints_never_mint_seed_or_usage_events(self, client, edges, emitted):
        for step in ("first-use-observed", "anchors-seeded"):
            assert _checkpoint(client, step).status_code == 422
            assert (ORG, step) not in edges.edges
        first = _checkpoint(client, "first-points-filed")
        assert first.json()["created_steps"] == ["first-points-filed"]
        assert _checkpoint(client, "first-points-filed").json()["noop_steps"] == ["first-points-filed"]
        for event in ('capability_used', 'onboarding_seed_complete', 'onboarding_first_use'):
            assert not _events(emitted, event)

    def test_decide_step_emits_decide_complete_once(self, client, edges,
                                                    emitted):
        assert _checkpoint(client, "decide-completed").status_code == 200
        assert _checkpoint(client, "decide-completed").status_code == 200
        evs = _events(emitted, "onboarding_decide_complete")
        assert len(evs) == 1, evs
        assert evs[0]["properties"] == {"org_id": ORG, "source": "checkpoint"}
        assert _events(emitted, "onboarding_seed_complete") == []

    @pytest.mark.parametrize("step", [
        "harness-connected", "catalog-presented", "capture-disclosed"])
    def test_uninstrumented_steps_emit_nothing(self, client, edges, emitted,
                                               step):
        """harness-connected / catalog-presented / capture-disclosed carry no
        W11 event (only seed + decide do)."""
        r = _checkpoint(client, step)
        assert r.status_code == 200, r.text
        assert r.json()["created_steps"] == [step]
        assert _events(emitted, "onboarding_seed_complete") == []
        assert _events(emitted, "onboarding_decide_complete") == []

    def test_usage_continues_after_first_use(self, client, edges, emitted, org_ctx):
        import time

        mcp._maybe_onboarding_auto_complete()
        mcp._onboarding_state_cache[ORG] = (time.time(), True)
        mcp._maybe_onboarding_auto_complete()
        assert len(_events(emitted, "onboarding_first_use")) == 1
        usage = _events(emitted, "capability_used")
        assert len(usage) == 2
        for event in usage:
            props = event["properties"]
            assert props["capability"] == "memory_capture"
            assert props["surface"] == "mcp"
            assert props["occurred_at"].endswith("+00:00")
            assert props["$groups"] == {"company": ORG}


# ── #4458: the one sanctioned REMOVAL path re-emits ──────────────────

class TestRepairReEmission:
    """`decide-completed` is the ONLY W11 edge with a sanctioned REMOVAL path
    — #3912's audited false-completion repair (`remove_decide_completed_edge`,
    reached only from the operator-only
    graph-scripts/repair_false_onboarding_completion.py). The invariant is
    therefore exact-once per EDGE CREATION, not per org forever: once the
    repair has removed the edge, the next GENUINE decide write recreates it and
    the org re-emits `onboarding_decide_complete`.

    That is a documented contract, not an accident —
    ``tortoise/analytics.py::onboarding_decide_complete`` names the exception —
    and this class pins it, because a funnel read keyed on "one
    onboarding_decide_complete per org" over-counts a repaired cohort unless it
    dedupes this event per org.

    The repair's own graph mutation (the edge DELETE, the write-ahead removal
    stamp, the orphan-node prune) is covered by
    tests/test_onboarding_false_completion_repair.py. The store here models its
    one relevant effect — the edge being gone — with the same MERGE semantics
    the real store has.
    """

    def test_repair_then_genuine_decide_re_emits(self, client, edges, emitted):
        """The CORE of #4458: repair → genuine re-decide → a SECOND event.

        Gating emission on a fact that SURVIVES the removal (an
        ever-completed stamp) turns this RED — which is exactly why it is not
        made here: the edge IS the fact, and #4458's option 2 would reverse the
        #2006 design decision rather than fix a defect."""
        assert _checkpoint(client, "decide-completed").status_code == 200
        assert len(_events(emitted, "onboarding_decide_complete")) == 1

        # A replay WITHOUT a repair must still emit nothing: this test pins the
        # departure from exact-once-per-org, not a weakened gate.
        assert _checkpoint(client, "decide-completed").status_code == 200
        assert len(_events(emitted, "onboarding_decide_complete")) == 1

        # The #3912 repair's effect: the edge is gone.
        edges.edges.discard((ORG, "decide-completed"))

        assert _checkpoint(client, "decide-completed").status_code == 200
        evs = _events(emitted, "onboarding_decide_complete")
        assert len(evs) == 2, (
            "#4458: after the #3912 repair the next genuine decide write "
            "recreates the edge and must RE-EMIT (the invariant is exact-once "
            f"per EDGE CREATION, not per org): {evs}")
        # Identical identity on both events is precisely why a per-org funnel
        # read double-counts a repaired cohort.
        assert [e["properties"] for e in evs] == [
            {"org_id": ORG, "source": "checkpoint"}] * 2
        assert {e["distinct_id"] for e in evs} == {USER}


# ── the property the issue names: cross-writer dedup ──────────────────

class TestMultiWriter:
    @pytest.mark.parametrize("checkpoint_first", [True, False])
    def test_verified_use_and_checkpoint_are_distinct(
            self, client, edges, emitted, org_ctx, checkpoint_first):
        writers = [lambda: _checkpoint(client, "first-points-filed"),
                   mcp._maybe_onboarding_auto_complete]
        for write in writers if checkpoint_first else reversed(writers):
            write()
        assert edges.writes.count("first-points-filed") == 2
        assert not _events(emitted, "onboarding_seed_complete")
        assert len(_events(emitted, "onboarding_first_use")) == 1

    def test_mcp_decision_observation_emits_both_events_once(
            self, client, edges, emitted, org_ctx):
        mcp._maybe_onboarding_auto_complete(decision_observed=True)
        seed = _events(emitted, "onboarding_first_use")
        decide = _events(emitted, "onboarding_decide_complete")
        assert len(seed) == 1 and len(decide) == 1, (seed, decide)
        assert seed[0]["properties"]["source"] == "decision"
        assert decide[0]["properties"] == {"org_id": ORG,
                                          "source": "mcp_auto"}

    def test_mcp_without_a_decision_emits_no_decide_event(
            self, client, edges, emitted, org_ctx):
        """A plain write observes no decision (#3784) — and therefore must not
        claim the decide funnel event either."""
        mcp._maybe_onboarding_auto_complete(decision_observed=False)
        assert _events(emitted, "onboarding_decide_complete") == []
        assert len(_events(emitted, "onboarding_first_use")) == 1


# ── the seam's fail-safe promise ──────────────────────────────────────

class TestFailSafe:
    def test_capture_failure_never_breaks_the_write_path(
            self, client, edges, monkeypatch):
        """analytics.capture() never raises (R19): a PostHog client blowing
        up must not turn a committed checkpoint into an error."""
        def _boom(**kw):
            raise RuntimeError("posthog down")

        monkeypatch.setattr(analytics.posthog, "disabled", False)
        monkeypatch.setattr(analytics.posthog, "capture", _boom)

        r = _checkpoint(client, "first-points-filed")
        assert r.status_code == 200, r.text
        assert r.json()["created_steps"] == ["first-points-filed"]
        assert (ORG, "first-points-filed") in edges.edges  # edge committed

    def test_emitter_failure_never_breaks_the_write_path(
            self, client, edges, monkeypatch):
        """Stronger than the capture() contract: even if the emitter itself
        raised (a bug in the helper, a bad mapping), the write still lands."""
        def _boom(*a, **k):
            raise RuntimeError("emitter bug")

        monkeypatch.setattr(hosted_api, "_emit_onboarding_step_events", _boom)
        r = _checkpoint(client, "first-points-filed")
        assert r.status_code == 200, r.text
        assert r.json()["created_steps"] == ["first-points-filed"]


# ── the other writers of first-points-filed / decide-completed ─────────

class _FakeSeedSDK:
    def _get_proj(self):
        return object()

    def close(self):
        pass


_ANCHOR_REPORT = {
    "org_subject": {"id": "s-org", "name": "Acme"},
    "user_subject": {"id": "s-user", "name": "Alex"},
    "org_created": True,
    "person_created": True,
    "org_kind_normalized": False,
    "person_kind_normalized": False,
    "member_of": True,
}


@pytest.fixture
def seed_env(monkeypatch, edges):
    """The seed runners' external legs, stubbed (no graph)."""
    from tortoise.onboarding import seed as seed_mod
    monkeypatch.setattr(hosted_api, "_make_sdk",
                        lambda **kw: _FakeSeedSDK())
    monkeypatch.setattr(hosted_api, "_org_name", lambda org_id: "Acme")
    monkeypatch.setattr(seed_mod, "seed_onboarding_anchors",
                        lambda *a, **k: dict(_ANCHOR_REPORT))
    monkeypatch.setattr(onboarding_state, "read_onboarding_node",
                        lambda proj, org_id: None)
    monkeypatch.setattr(onboarding_state, "write_onboards_edge",
                        lambda proj, org_id, sid: {"created": True})
    monkeypatch.setattr(hosted_api, "_next_onboarding_step",
                        lambda org_id, proj: "done")
    return edges


class TestSeedWriters:
    def test_interactive_seed_emits_once_and_replay_is_silent(
            self, seed_env, emitted):
        """W3 seed runner (shared by POST /v1/onboarding/seed AND the MCP
        seed tool) — the self-hosted/MCP write path."""
        res = hosted_api._run_onboarding_seed(
            ORG, org_name="Acme", person_name="Alex",
            person_user_id=USER)
        assert res["status"] == "seeded", res
        res2 = hosted_api._run_onboarding_seed(
            ORG, org_name="Acme", person_name="Alex",
            person_user_id=USER)
        assert res2["status"] == "seeded", res2

        evs = _events(emitted, "onboarding_seed_complete")
        assert len(evs) == 1, evs
        assert evs[0]["properties"] == {"org_id": ORG, "source": "seed"}
        assert evs[0]["distinct_id"] == USER

    def test_starter_seed_emits_once_and_replay_is_silent(
            self, seed_env, emitted):
        """The provisioning-time seed runner (#2360) — the SECOND writer of
        anchors-seeded. It must emit on its
        OWN created result, and the shared edge still yields one event."""
        res = hosted_api._run_starter_seed(
            ORG, org_name="Acme", person_name="Alex",
            person_user_id=USER)
        assert res["status"] == "seeded", res
        res2 = hosted_api._run_starter_seed(
            ORG, org_name="Acme", person_name="Alex",
            person_user_id=USER)
        assert res2["status"] == "seeded", res2

        evs = _events(emitted, "onboarding_seed_complete")
        assert len(evs) == 1, evs
        assert evs[0]["properties"] == {"org_id": ORG,
                                       "source": "starter_seed"}
        assert evs[0]["distinct_id"] == USER

    def test_starter_seed_without_person_files_no_step_and_no_event(
            self, seed_env, emitted):
        """No person anchor → no anchors-seeded edge → no funnel event."""
        res = hosted_api._run_starter_seed(ORG, org_name="Acme")
        assert res["status"] == "seeded", res
        assert _events(emitted, "onboarding_seed_complete") == []

    def test_seed_then_checkpoint_still_emits_one(
            self, client, seed_env, emitted):
        """Cross-surface: the seed runner creates the edge, a later agent
        checkpoint replay is silent — one event across both surfaces."""
        hosted_api._run_onboarding_seed(
            ORG, org_name="Acme", person_name="Alex", person_user_id=USER)
        assert _checkpoint(client, "first-points-filed").status_code == 200
        assert len(_events(emitted, "onboarding_seed_complete")) == 1


# ── identity + noise guards ───────────────────────────────────────────

def test_non_uuid_identity_never_becomes_distinct_id(monkeypatch):
    """A registry-lane key's `created_by` can be an EMAIL (or the literal
    "api"/an st_ recovery id). Those must NEVER reach PostHog as the
    `distinct_id` — that would push PII and collapse unrelated orgs onto one
    pseudo-person, breaking the web-funnel join. The helper drops any
    non-UUID candidate and falls back to the org id."""
    from tortoise.sdk import _current_actor_user_id
    token = _current_actor_user_id.set(None)
    try:
        assert hosted_api._onboarding_distinct_id(
            ORG, {"created_by": "alex@example.com"}) == ORG
        assert hosted_api._onboarding_distinct_id(
            ORG, {"created_by": "api"}) == ORG
        assert hosted_api._onboarding_distinct_id(
            ORG, {"created_by": "st_deadbeef"}) == ORG
        # …while a real UUID passes through, and the #2600 alias wins first.
        assert hosted_api._onboarding_distinct_id(
            ORG, {"created_by": USER}) == USER
        assert hosted_api._onboarding_distinct_id(
            ORG, {"actor_user_id": USER,
                  "created_by": "alex@example.com"}) == USER
    finally:
        _current_actor_user_id.reset(token)


def test_selfhost_and_stdio_orgs_emit_nothing(edges, emitted, monkeypatch):
    """The MCP auto-complete no-ops for stdio/selfhost (no hosted onboarding
    state) — so no funnel event can fire there."""
    token = _current_org_id.set(SELFHOST_ORG_ID)
    mcp._onboarding_state_cache.pop(SELFHOST_ORG_ID, None)
    try:
        mcp._maybe_onboarding_auto_complete(decision_observed=True)
    finally:
        _current_org_id.reset(token)
    assert _events(emitted, "onboarding_seed_complete") == []
    assert _events(emitted, "onboarding_decide_complete") == []
