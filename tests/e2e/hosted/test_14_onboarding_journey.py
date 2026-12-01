"""E2E-12 — cross-W full onboarding journey slice (#2001 W5, epic #1976).

Boots the REAL deployment artifact (`uvicorn tortoise.hosted_api:app`,
embedded FalkorDBLite, registry control plane) and drives the journey over
real HTTP — the DOCKER-LANE leg owns the direct graph assertions (node
version=1, completed_steps match, onboards edge); THIS leg is HTTP-only
(substrate single-writer constraint: the pytest process never opens the
server's DB file).

Covers:
  1. signup → org → fork → connect → seed → decide one sitting (mock agent
     via checkpoint calls + merged GET states) → gate-complete wire.
  2. Dismissal alone never completes (no decide edge).
  3. build fork: completes on the two observed acts (harness-connected +
     first-points-filed); decide AND catalog-presented complete nothing.
  4. Grandfathered wire stability (DE2E-6): legacy wizard PATCH completes →
     wire true (guard); the FIRST agent step edge flips control to the node.
  5. Checkpoint created/noop signals (the W11 surface; event emission is
     #2006's DE2E-12 target).

Gate: RUN_HOSTED_E2E=1 (local hermetic server, #303 convention).
"""
from __future__ import annotations

from conftest import skip_unless_hosted_e2e  # type: ignore

skip_unless_hosted_e2e()


# ⛔ EVERY ORG IS REGISTERED THROUGH THE `leased_org` FIXTURE (#14858 / #14896).
# This module used to call `/v1/register` itself, so its orgs were in no ledger
# and were never deleted — six orgs and six graphs per run on a target whose
# store outlives the session. `leased_org` gives the same register shape AND the
# fixture's teardown, which fails the test if the delete is refused.


def _get_state(api, headers: dict) -> dict:
    r = api.get("/v1/onboarding/state", headers=headers)
    assert r.status == 200, r.text()
    return r.json()["onboarding"]


def _checkpoint(api, headers: dict, payload: dict):
    r = api.post("/v1/onboarding/state/checkpoint",
                 headers=headers, data=payload)
    return r


def test_full_self_journey_one_sitting(api, leased_org):
    """DE2E-12: signup → org → fork → connect → seed → decide. The eager
    node exists at first read (version=1, team-named auto-satisfied);
    fork changeable while setup is open (compact orgs keep the inherited one),
    final once complete (#14907 stage 6);
    step edges keyed-MERGE with honest created/noop signals;
    the fork-aware gate completes the org (status + wire)."""
    _org_id, headers = leased_org("self")
    # first read: eager-init node (registry lane init in the SAME statement
    # as TeamMeta) — FLOW keys present, operational keys present
    st = _get_state(api, headers)
    assert st["version"] == 1
    assert st["status"] == "active"
    assert st["fork"] is None          # first org → fork card asked once
    assert st["compact"] is False
    assert "team-named" in st["completed_steps"]
    assert st["onboarding_complete"] is False
    assert "github_connected" in st    # operational jsonb keys still served

    # fork card — CHANGEABLE_WHILE_OPEN since #14907 stage 6: the first answer
    # lands, a same-value replay is a 200, and a DIFFERENT answer on an org whose
    # setup is still open is ALSO a 200 that replaces the value. The 409 arm exists
    # only once `status` is `complete` (see the completed-org leg below, and
    # `tests/test_onboarding_state_split_checkpoint.py::
    # test_fork_changeable_while_setup_is_open` /
    # `::test_fork_is_final_once_setup_is_complete`).
    r = _checkpoint(api, headers, {"fork": "self"})
    assert r.status == 200, r.text()
    assert r.json()["onboarding"]["fork"] == "self"
    # replay same → 200; changed while incomplete → 200 (value replaced)
    r = _checkpoint(api, headers, {"fork": "self"})
    assert r.status == 200
    r = _checkpoint(api, headers, {"fork": "build"})
    assert r.status == 200, r.text()
    assert r.json()["onboarding"]["fork"] == "build"

    # connect (harness-connected) — created signal, then noop replay
    r = _checkpoint(api, headers, {"step": "harness-connected"})
    assert r.status == 200
    assert r.json()["created_steps"] == ["harness-connected"]
    assert r.json()["noop_steps"] == []
    r = _checkpoint(api, headers, {"step": "harness-connected"})
    assert r.json()["created_steps"] == []
    assert r.json()["noop_steps"] == ["harness-connected"]

    # seed (first-points-filed) + decide — gate satisfied → complete
    _checkpoint(api, headers, {"step": "first-points-filed"})
    r = _checkpoint(api, headers, {"step": "decide-completed"})
    assert r.status == 200, r.text()
    st = r.json()["onboarding"]
    assert st["status"] == "complete"
    assert st["onboarding_complete"] is True
    assert st["version"] == 1
    # monotonic: a later noop write cannot regress the wire
    st = _get_state(api, headers)
    assert st["status"] == "complete"
    assert st["onboarding_complete"] is True
    # completed_steps are the canonical edge projection
    assert {"team-named", "harness-connected", "first-points-filed",
            "decide-completed"} <= set(st["completed_steps"])

    # #14907 stage 6: the FROZEN arm — once the org is COMPLETE the fork is
    # permanent again (409). This is the leg the pre-#14907 test asserted up front
    # on an org that was still active; the change moved the boundary from
    # "answered" to "completed", so the assertion moves with it rather than
    # disappearing.
    r = _checkpoint(api, headers, {"fork": "self"})
    assert r.status == 409, r.text()
    st = _get_state(api, headers)
    assert st["fork"] == "build", "a refused change must leave the value intact"


def test_dismissal_alone_never_completes(api, leased_org):
    _org_id, headers = leased_org("dismiss")
    _checkpoint(api, headers, {"fork": "self"})
    _checkpoint(api, headers, {"step": "harness-connected"})
    _checkpoint(api, headers, {"step": "first-points-filed"})
    r = _checkpoint(api, headers, {"last_decide_attempt": "dismissed"})
    assert r.status == 200
    st = r.json()["onboarding"]
    assert st["status"] == "active"
    assert st["onboarding_complete"] is False
    assert "decide-completed" not in st["completed_steps"]
    assert st["last_decide_attempt"] == "dismissed"


def test_build_fork_completes_on_the_two_observed_acts(api, leased_org):
    _org_id, headers = leased_org("build")
    _checkpoint(api, headers, {"fork": "build"})
    _checkpoint(api, headers, {"step": "harness-connected"})
    # #3913: ONE observed act is not enough (fail-closed)
    r = api.get("/v1/onboarding/state", headers=headers)
    assert r.json()["onboarding"]["status"] == "active"
    # decide does NOT complete a build org — asserted while the org is still
    # ACTIVE. (Asserting `complete` after first-points-filed completed it is a
    # tautology: it proves nothing about the decide edge.)
    r = _checkpoint(api, headers, {"step": "decide-completed"})
    assert r.json()["onboarding"]["status"] == "active"
    # the second observed act completes the build fork
    r = _checkpoint(api, headers, {"step": "first-points-filed"})
    assert r.json()["onboarding"]["status"] == "complete"
    assert r.json()["onboarding"]["onboarding_complete"] is True
    # catalog-presented stays an accepted, optional record on the complete org
    r = api.patch("/v1/onboarding/state", headers=headers,
                  data={"catalog_presented": True})
    assert r.status == 200, r.text()
    assert r.json()["onboarding"]["status"] == "complete"


def test_grandfathered_wire_stable_then_node_governs(api, leased_org):
    """#1997 (W1, plan T7): accept-and-drop — a client PATCH
    onboarding_complete on a node-present org is DROPPED (accepted 200,
    echo node-governed); the wire follows the node. The raw-writer
    grandfathered branch (legacy jsonb true, pre-W1 org) is asserted in
    the four test_onboarding_state_split_* modules (HTTP can't raw-write)."""
    _org_id, headers = leased_org("gf")
    # legacy wizard completion attempt — the legacy jsonb write is inert on
    # node-present orgs post-W1 (the wizard no longer even calls it)
    r = api.patch("/v1/onboarding/state", headers=headers,
                  data={"onboarding_complete": True})
    assert r.status == 200, r.text()
    st = r.json()["onboarding"]
    assert st["onboarding_complete"] is False   # dropped → node governs
    assert st["status"] == "active"
    # the wire stays node-governed across a step write (no legacy flip)
    r = _checkpoint(api, headers, {"step": "harness-connected"})
    st = r.json()["onboarding"]
    assert st["onboarding_complete"] is False
    assert st["status"] == "active"


def test_unknown_step_and_extra_rejected(api, leased_org):
    _org_id, headers = leased_org("neg")
    r = _checkpoint(api, headers, {"step": "bogus-step"})
    assert r.status == 422
    r = _checkpoint(api, headers, {"step": "capture-disclosed", "fork": "self"})
    assert r.status == 400
    r = _checkpoint(api, headers, {"status": "complete"})
    assert r.status == 403
