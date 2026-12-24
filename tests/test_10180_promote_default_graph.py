"""#10180 — nothing could MOVE the default graph: the promote verb, its
invariant, and the receipt that names where a capture landed.

The defect (measured 2026-10-27 on the issue): a team could create graphs and
mint a key bound to one, but every writer of ``kind='default'`` was a CREATION
path, so the default a team got was the default it kept for the life of the
account. Moving a team onto a graph it outgrew needed a hand-edited
``public.graphs`` row — unversioned, untested, and invisible to the readers that
derive the default from it.

What these tests pin, and what each one FAILS ON:

* the verb moves the ``kind='default'`` marker AND the org's default namespace
  (``organizations.graph_name``), in ONE RPC → the graph the default names and
  the namespace it lands in cannot disagree;
* the one-live-default INVARIANT is the DB's (``uq_graphs_org_default_active``,
  migration ``20261028000001``) — asserted in the PGlite suite
  ``supabase/tests/20261102000001_graphs_promote_default.sql`` and emulated by
  the control-plane double here, so a verb that left TWO defaults cannot pass;
* refusals name the reason (unknown/foreign 404, trash 409 with the restore
  verb, non-active 409, current default idempotent 200);
* an org-wide credential follows the promoted default (``_data_sdk`` /
  ``_data_graph_name``), byte-identically when nothing was promoted;
* the capture receipt NAMES the graph (``resp["graph"]``), additively.
"""

from __future__ import annotations

import os
import re
import sys
import tempfile

os.environ.setdefault("TORTOISE_SECRET_PEPPER", "test-static-pepper")
os.environ.setdefault("RATE_LIMIT_DISABLED", "1")

import pytest
from fastapi.testclient import TestClient

import tortoise.hosted_api as ha
from tests._http_fixtures import patched_tortoise_sdk
from tests.fake_control_plane import FakeControlPlane
from tests.test_export_delete import _close_seed_sdks, _enable_supabase
from tortoise import mcp_auth

#: The transport wait bound this FILE runs under (#10452 / #9001). Generous on
#: purpose: these requests do the promote carry inline, so their duration is a
#: property of the HOST, and the shipped 10 s user-patience budget must never be
#: what this file measures. Applied by the ``sb`` fixture; see the note there.
_TEST_WAIT_BOUND_S = 600.0

TEAM = "team-10180"
OTHER_TEAM = "team-10180-other"
OWNER = "9f2c1a40-0000-4a00-8000-0000000000a1"
MEMBER = "9f2c1a40-0000-4a00-8000-0000000000a2"
OLD_ID = "g_10180default0001"
NEW_ID = "g_10180promote0002"
OTHER_ID = "g_10180foreign0003"

_ORG = {
    "id": TEAM, "name": "Promote Org", "tier": "team",
    "max_users": None, "max_graphs": None, "graph_size_cap": 500000,
    "ops_allowance": None,
    # The org's DEFAULT namespace (graph 0) — what a pre-promotion org-wide
    # credential opens, and what the promotion must move off.
    "graph_name": f"org_{TEAM}",
}


def _seed(fake: FakeControlPlane) -> None:
    fake.seed("organizations", [dict(_ORG)])
    fake.seed("org_memberships", [
        {"id": "m-own", "org_id": TEAM, "user_id": OWNER, "role": "owner",
         "status": "active"},
        {"id": "m-mem", "org_id": TEAM, "user_id": MEMBER, "role": "member",
         "status": "active"},
    ])
    fake.seed("graphs", [
        {"id": OLD_ID, "org_id": TEAM, "name": "default", "kind": "default",
         "namespace": f"org_{TEAM}", "status": "active", "recording": None},
        {"id": NEW_ID, "org_id": TEAM, "name": "new-extractor",
         "kind": "custom", "namespace": f"org_{TEAM}_{NEW_ID}",
         "status": "active", "recording": None},
    ])


@pytest.fixture
def sb(monkeypatch):
    """Supabase-mode TestClient with a fake control plane + temp DB.

    #10180: quiesced via the documented seam (``tests/_http_fixtures``), because
    the promote path now touches the GRAPH as well as the control plane (the
    onboarding carry), which put its latency across the window in which the
    lifespan's un-quiesced boot sweep lands its own
    ``metering_repair_period_bounds`` RPC — the exact `rpc_calls` race that
    helper exists to remove. Without it the three exact-`rpc_calls` assertions
    below read that unrelated sweep as a second call of the verb.
    """
    from tests._http_fixtures import quiesce_testclient_background_work

    # #10180: this file asserts NAMED-GRAPH semantics, so it must run on the
    # embedded store the fixture binds and not on the lane server.
    #
    # Epic #1647's docker-lane redirect (`FalkorProjection.__init__`, the
    # `explicit_path and _uri and TORTOISE_TEST_MODE` block) does not merely
    # move a construction: with a `TORTOISE_DB_URI` in the ambient env it
    # flips the fixture's explicit-`db_path` construction ONTO that server and
    # REPLACES `graph_name` with a session+path hashed one. So the seeds below
    # land on the lane server under a name like
    # `test_promote_<hash(session+path+name)>` rather than at `org_{TEAM}`,
    # while `_registry_existing_graphs()` lists that same server's hashed
    # names. One backend, but the name this file reasons about — the org
    # namespace and its per-graph `org_{org_id}_{gid}` sibling — is a fiction
    # there: it is never in the listing, so the projection's existence verdict
    # answers False over graph state the test had just written and
    # `onboarding_complete` falls back to the legacy jsonb flag. Measured:
    # green embedded, RED under every CI shard and under `tools/test_lane.py`,
    # both of which export the URI (in the failing shards, `org_team-10180`
    # was absent from the listing while the seed's node was readable from the
    # hashed graph it actually landed in).
    #
    # `TORTOISE_TEST_NO_REDIRECT` (the seam `test_org_graph_open_tripwire.py`
    # uses) would keep the URI set and exempt only the redirect. Not used here
    # on purpose: nothing in this file asserts about the redirect, the
    # probe's URI branch or its cache lifecycle — those are pinned where they
    # live (`test_org_graph_open_tripwire.py`, and the #4661 probe-reuse tests
    # in `test_hosted_api.py`) — so borrowing the exemption would add
    # machinery without coverage, and leave this file's premise implicit.
    # DELIBERATE_EMBEDDED_LANE (declared in test_uri_env_mutations_declared).
    monkeypatch.delenv("TORTOISE_DB_URI", raising=False)

    quiesce_testclient_background_work(monkeypatch)
    # #10452 fix lane / #9001: THIS FILE'S VERDICT MUST NOT BE A LATENCY VERDICT.
    #
    # The promote verb carries an org's onboarding record between graphs inside
    # the request, so its duration is a function of the HOST, and every request
    # in this file runs under `WaitBoundMiddleware` — the REST arm of the #3834
    # owner decision (a user-patience budget, ``_TRANSPORT_WAIT_BOUND_S`` = 10 s).
    # On a loaded box that budget is what the test measures instead of the verb:
    # measured here 2026-11-02, `test_the_carried_anchor_is_the_orgs_identity_not_
    # an_id_only_stub` answered **504** (the wait-bound refusal) with the same
    # tree green on the two runs before it — the cold embedder load retries the
    # hermetic egress guard forces were what pushed the carry past 10 s.
    #
    # ⛔ NOT AN EXEMPTION, and deliberately NOT in `_TRANSPORT_WAIT_BOUND_EXEMPT`:
    # that set is the recorded decision's own scope, and adding `POST
    # /v1/graphs/{id}/promote` to it would widen an owner ruling (see the
    # `OVERRIDES:` line beside the constant — "do not `fix` them by making the
    # bounds uniform"). The product question the breach raises (can a real
    # promote outlive a 10 s user-patience budget, and what does the caller do
    # with a 504 for a verb that keeps running) is OPEN on #9001; this line only
    # stops a slow host from being read as the verb refusing.
    #
    # Raised rather than set to 0.0: 0.0 is this repo's idiom for "breach
    # NOW" (it forces the refusal, `test_egress_bytes` / the #5049 controls),
    # not for "disable the bound". Pinned by
    # `test_the_promote_verdict_is_not_the_transport_budget` below.
    monkeypatch.setattr(mcp_auth, "_TRANSPORT_WAIT_BOUND_S", _TEST_WAIT_BOUND_S)
    fake = FakeControlPlane({"organizations": [], "api_keys": [],
                             "org_memberships": [], "invitations": [],
                             "graphs": []})
    _enable_supabase(monkeypatch, fake)
    _seed(fake)
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = os.path.join(tmpdir, "promote.db")
        with patched_tortoise_sdk(db_path):
            try:
                with TestClient(ha.app) as tc:
                    yield tc, fake, db_path
            finally:
                _close_seed_sdks()


def _as_session(user_id: str = OWNER, org_id: str = TEAM) -> None:
    ctx = {"org_id": org_id, "session_user_id": user_id, "auth_lane": "session"}
    ha.app.dependency_overrides[ha.get_current_org_session] = lambda: ctx


def _as_key(*, scopes: list[str], org_id: str = TEAM) -> None:
    ctx = {"org_id": org_id, "key_id": "k-10180", "scopes": list(scopes),
           "delegation_depth": None, "legacy_full_access": not scopes}
    ha.app.dependency_overrides[ha.get_current_org_session] = lambda: ctx


@pytest.fixture(autouse=True)
def _clear_overrides():
    yield
    ha.app.dependency_overrides.pop(ha.get_current_org_session, None)


def test_the_promote_verdict_is_not_the_transport_budget(sb):
    """#10452 fix lane / #9001 — a slow HOST must not be readable as the verb
    refusing.

    FAIL-ON: drop the ``sb`` fixture's raise and the shipped 10 s
    user-patience budget (``mcp_auth._TRANSPORT_WAIT_BOUND_S``, the #3834 owner
    ruling) is what the request is measured against, so a promote whose inline
    carry outlives it answers 504 and every assertion in this file about the
    carry becomes a coin-flip on host load. Measured at f2d88a4df+ on
    2026-11-02: ``test_the_carried_anchor_is_the_orgs_identity_not_an_id_only_
    stub`` red on ``assert 504 == 200``, green on the two runs either side.

    The pin is STATIC rather than a sleep-past-the-bound arm on purpose: an arm
    that discriminates has to sleep >10 s, which buys nothing this line does not
    (the flake it guards is probabilistic, so a green sleep proves nothing a
    green assertion below does not), and the second assertion is the one that
    matters — it reds if the raise is ever "fixed" by WIDENING the recorded
    decision's exemption set instead of by tuning the test.
    """
    assert mcp_auth._TRANSPORT_WAIT_BOUND_S == _TEST_WAIT_BOUND_S
    assert not any(path.endswith("/promote")
                   for _method, path in ha._TRANSPORT_WAIT_BOUND_EXEMPT), \
        "the promote verb must stay BOUNDED — #3834's exemption set is a recorded decision"
    tc, fake, _ = sb
    _as_session()
    r = tc.post(f"/v1/graphs/{NEW_ID}/promote?org_id={TEAM}")
    assert r.status_code == 200, r.text
    assert fake._live_default_rows(TEAM), "the verb ran"


def _defaults(fake: FakeControlPlane, org_id: str = TEAM) -> list[dict]:
    return fake._live_default_rows(org_id)


# ── 1. The verb ────────────────────────────────────────────────────────────

def test_promote_moves_the_kind_and_the_org_namespace(sb):
    """ONE call: the row that is the default AND the namespace org-wide
    credentials open both move to the target.

    FAIL-ON: a verb that flipped only `kind` leaves the target's `namespace`
    (its own storage) at odds with `organizations.graph_name` — then
    `graph_metadata` publishes the default with the OLD namespace while
    `stable_id` names the NEW row, and the backup sweep dumps the old graph
    under the "default" label. Asserting the org row here is what catches it.
    """
    tc, fake, _ = sb
    _as_key(scopes=[])
    r = tc.post(f"/v1/graphs/{NEW_ID}/promote?org_id={TEAM}")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["graph_id"] == NEW_ID
    assert body["already_default"] is False
    assert body["previous_default_graph_id"] == OLD_ID
    assert body["namespace"] == f"org_{TEAM}_{NEW_ID}"
    assert body["record_tenant"] == {"org_id": TEAM, "graph_id": NEW_ID}

    rows = {g["id"]: g for g in fake.tables["graphs"]}
    assert rows[NEW_ID]["kind"] == "default"
    assert rows[OLD_ID]["kind"] == "custom", "the old graph must be KEPT"
    # The old graph keeps its OWN namespace: no data moved.
    assert rows[OLD_ID]["namespace"] == f"org_{TEAM}"
    # The org's default data-plane pointer follows the promoted graph.
    assert fake.tables["organizations"][0]["graph_name"] == rows[NEW_ID]["namespace"]
    assert len(_defaults(fake)) == 1


def test_promote_preserves_physical_graph_bindings(sb):
    """#17295: promotion flips kind/namespace on the SAME graph rows; it never
    retargets a key. Keys bound by real g_<hex> id stay bound to their physical
    row, and the promoted row becomes undeletable as the default."""
    from tortoise.supabase_control import (
        count_graph_keys,
        graph_metadata,
    )
    tc, fake, _ = sb
    fake.seed("api_keys", [
        {"id": "k-old", "org_id": TEAM, "lookup_hash": "hold",
         "graph_id": OLD_ID, "revoked_at": None},
        {"id": "k-new", "org_id": TEAM, "lookup_hash": "hnew",
         "graph_id": NEW_ID, "revoked_at": None},
        {"id": "k-org", "org_id": TEAM, "lookup_hash": "horg",
         "graph_id": None, "revoked_at": None},
    ])
    _as_session()
    r = tc.post(f"/v1/graphs/{NEW_ID}/promote?org_id={TEAM}")
    assert r.status_code == 200, r.text
    by_id = {row["id"]: row for row in fake.tables["api_keys"]}
    assert by_id["k-old"]["graph_id"] == OLD_ID
    assert by_id["k-new"]["graph_id"] == NEW_ID
    assert by_id["k-org"]["graph_id"] is None
    default = next(g for g in graph_metadata(fake, TEAM) if g["kind"] == "default")
    assert default["stable_id"] == NEW_ID
    assert default["namespace"] == f"org_{TEAM}_{NEW_ID}"
    assert count_graph_keys(fake, TEAM, NEW_ID) == 1
    assert count_graph_keys(fake, TEAM, OLD_ID) == 1
    # The promoted row is the default and cannot be deleted (403); the old,
    # now-custom row is still its own graph.
    r = tc.delete(f"/v1/graphs/{NEW_ID}?org_id={TEAM}")
    assert r.status_code == 403, r.text
    assert next(g for g in fake.tables["graphs"] if g["id"] == NEW_ID)["kind"] == "default"


def test_graph_metadata_publishes_the_defaults_own_namespace_and_id():
    """#10452 review P2: the default's `namespace` and its `stable_id` are answers
    about ONE `public.graphs` row, so one read must answer both.

    This function took the namespace off `organizations.graph_name` and the id
    off a LATER `public.graphs` statement. Two statements are two snapshots
    under READ COMMITTED (PostgreSQL 18 §13.2.1), so a
    `promote_default_graph` committing between them published the default with
    the DEMOTED namespace beside a `stable_id` naming the PROMOTED row — the
    torn pair, three files from where this PR closed it for credentials.
    `backup_sweep.enumerate_org_graphs` keys the dump off exactly this
    namespace and labels it `"default"`, so the torn instant dumps the demoted
    graph's data under the default object key (and again as a custom graph).

    This double IS that instant: the org pointer still names the namespace the
    promotion moved OFF, while `graphs` already carries the promoted
    `kind='default'` row. FAIL-ON: resolve the namespace from the org row (the
    pre-fix code) and the default is described by two different graphs.
    """
    from tortoise.supabase_control import graph_metadata

    fake = FakeControlPlane({"organizations": [], "api_keys": [],
                             "org_memberships": [], "invitations": [],
                             "graphs": []})
    # t0, BEFORE the promotion commits: the org row still names the old default.
    fake.seed("organizations", [dict(_ORG)])
    # t1, AFTER it commits: NEW_ID is the live default; the org's old graph is a
    # plain custom graph carrying the namespace the org row still names.
    fake.seed("graphs", [
        {"id": OLD_ID, "org_id": TEAM, "name": "default", "kind": "custom",
         "namespace": f"org_{TEAM}", "status": "active", "recording": None},
        {"id": NEW_ID, "org_id": TEAM, "name": "new-extractor",
         "kind": "default", "namespace": f"org_{TEAM}_{NEW_ID}",
         "status": "active", "recording": None},
    ])

    default = next(r for r in graph_metadata(fake, TEAM) if r["kind"] == "default")
    assert default["stable_id"] == NEW_ID
    assert default["namespace"] == f"org_{TEAM}_{NEW_ID}", (
        "the default is published with the DEMOTED graph's namespace while its "
        "stable_id names the PROMOTED row — that pair is what makes the backup "
        "sweep dump the wrong graph under the 'default' key; resolve both halves "
        "from ONE row")
    # …and the two halves name ONE row: the row the sentinel resolves to.
    row = next(r for r in fake.tables["graphs"] if r["id"] == default["stable_id"])
    assert default["namespace"] == row["namespace"]
    # The degrade arm is unchanged: no live default row → the org pointer is the
    # answer and `stable_id` refuses, exactly as before.
    for row in fake.tables["graphs"]:
        row["status"] = "deleted"
    degraded = next(r for r in graph_metadata(fake, TEAM)
                    if r["kind"] == "default")
    assert degraded["stable_id"] is None
    assert degraded["namespace"] == f"org_{TEAM}"


def test_the_response_states_the_in_flight_consequence(sb):
    """The switch must say what happens to work already admitted — a caller
    cannot infer it from the id, and 'silently re-home them' would be wrong."""
    tc, _, _ = sb
    _as_session()
    r = tc.post(f"/v1/graphs/{NEW_ID}/promote?org_id={TEAM}")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["org_wide_credentials_land_in"] == f"org_{TEAM}_{NEW_ID}"
    assert "not re-homed" in body["in_flight_captures"]


def test_promoting_the_current_default_is_idempotent_not_an_error(sb):
    """Retry/refresh safety: no error, and NO write (so a retry cannot demote
    and re-promote the same row)."""
    tc, fake, _ = sb
    _as_session()
    r = tc.post(f"/v1/graphs/{OLD_ID}/promote?org_id={TEAM}")
    assert r.status_code == 200, r.text
    assert r.json()["already_default"] is True
    assert {g["id"]: g["kind"] for g in fake.tables["graphs"]} == {
        OLD_ID: "default", NEW_ID: "custom"}
    assert fake.tables["organizations"][0]["graph_name"] == f"org_{TEAM}"
    # The idempotent arm still goes through the ONE RPC (which is what knows
    # the current default); it is the SQL that performs no write.
    assert [fn for fn, _ in fake.rpc_calls] == ["promote_default_graph"]


def test_the_literal_default_sentinel_resolves_to_a_real_id(sb):
    """The neighbouring endpoints accept the `default` sentinel; so does this
    one — and it resolves it to the row that IS the default (idempotent)."""
    tc, _, _ = sb
    _as_session()
    r = tc.post("/v1/graphs/default/promote?org_id=" + TEAM)
    assert r.status_code == 200, r.text
    assert r.json()["graph_id"] == OLD_ID
    assert r.json()["already_default"] is True


# ── 2. Refusals that name the reason ───────────────────────────────────────

def test_unknown_graph_is_404(sb):
    tc, _, _ = sb
    _as_session()
    r = tc.post(f"/v1/graphs/g_doesnotexist/promote?org_id={TEAM}")
    assert r.status_code == 404, r.text
    assert r.json()["detail"]["error_code"] == "GRAPH_NOT_FOUND"


def test_a_graph_of_another_org_is_404_no_existence_oracle(sb):
    """Cross-org must not even reveal that the id exists: same 404 as unknown."""
    tc, fake, _ = sb
    fake.seed("graphs", [{"id": OTHER_ID, "org_id": OTHER_TEAM,
                          "name": "theirs", "kind": "custom",
                          "namespace": "org_theirs", "status": "active"}])
    _as_session()
    r = tc.post(f"/v1/graphs/{OTHER_ID}/promote?org_id={TEAM}")
    assert r.status_code == 404, r.text
    assert r.json()["detail"]["error_code"] == "GRAPH_NOT_FOUND"
    assert {g["id"]: g["kind"] for g in fake.tables["graphs"]}[OLD_ID] == "default"


def test_a_trashed_graph_is_refused_and_names_the_restore_verb(sb):
    """A tombstone is not a silent 404: the remedy differs, so the refusal
    must say it (the trash surface is `POST /v1/graphs/trash/{id}/restore`)."""
    tc, fake, _ = sb
    for g in fake.tables["graphs"]:
        if g["id"] == NEW_ID:
            g["status"] = "deleted"
    _as_session()
    r = tc.post(f"/v1/graphs/{NEW_ID}/promote?org_id={TEAM}")
    assert r.status_code == 409, r.text
    detail = r.json()["detail"]
    assert detail["error_code"] == "GRAPH_IN_TRASH"
    assert "/trash/" in detail["message"] and "restore" in detail["message"]
    # Refused means NOTHING moved.
    assert {g["id"]: g["kind"] for g in fake.tables["graphs"]}[OLD_ID] == "default"
    assert fake.tables["organizations"][0]["graph_name"] == f"org_{TEAM}"


def test_a_non_active_status_is_refused(sb):
    """`graphs.status` is free text with no CHECK — promoting a row no reader
    can see would mint a default that resolves for nobody."""
    tc, fake, _ = sb
    for g in fake.tables["graphs"]:
        if g["id"] == NEW_ID:
            g["status"] = "archived"
    _as_session()
    r = tc.post(f"/v1/graphs/{NEW_ID}/promote?org_id={TEAM}")
    assert r.status_code == 409, r.text
    assert r.json()["detail"]["error_code"] == "GRAPH_NOT_ACTIVE"


def test_a_key_without_team_manage_is_403(sb):
    """A data-plane key must not move an org-wide pointer."""
    tc, fake, _ = sb
    _as_key(scopes=["graphs:write"])
    r = tc.post(f"/v1/graphs/{NEW_ID}/promote?org_id={TEAM}")
    assert r.status_code == 403, r.text
    assert {g["id"]: g["kind"] for g in fake.tables["graphs"]}[OLD_ID] == "default"


def test_a_non_owner_member_is_403(sb):
    tc, _, _ = sb
    _as_session(user_id=MEMBER)
    r = tc.post(f"/v1/graphs/{NEW_ID}/promote?org_id={TEAM}")
    assert r.status_code == 403, r.text


def test_a_cross_org_credential_is_404(sb):
    tc, _, _ = sb
    _as_session(org_id=OTHER_TEAM)
    r = tc.post(f"/v1/graphs/{NEW_ID}/promote?org_id={TEAM}")
    assert r.status_code == 404, r.text


# ── 3. THE INVARIANT: exactly one live default row per org ─────────────────

def test_promotion_never_leaves_two_defaults(sb):
    """The move is demote-then-promote INSIDE one transaction, so the org
    always has exactly one live default.

    FAIL-ON: a verb that promoted the target and left the old row's kind alone
    (the obvious wrong implementation) puts TWO live defaults in the table —
    every singular reader (`rows[0]`) then picks arbitrarily, one org's record
    rows split across two graph ids, and `stable_id`/the displayed default name
    flicker per request. This test reads the ROWS, not the response.
    """
    tc, fake, _ = sb
    _as_session()
    r = tc.post(f"/v1/graphs/{NEW_ID}/promote?org_id={TEAM}")
    assert r.status_code == 200, r.text
    live = _defaults(fake)
    assert len(live) == 1, f"expected exactly one live default, got {live}"
    assert live[0]["id"] == NEW_ID


def test_the_double_rejects_a_second_live_default():
    """The invariant is the DATABASE's, so the double enforces it too.

    If the fake let two live defaults accumulate, every assertion above could
    pass against a state real Postgres rejects — a false-green generator for
    exactly the defect #10180 closes. This seeds the pair directly and proves
    the check fires (real Postgres: `uq_graphs_org_default_active`, executed in
    `supabase/tests/20261028000001_graphs_default_row_stable_id.sql` §2).
    """
    fake = FakeControlPlane({"organizations": [], "api_keys": [],
                             "org_memberships": [], "invitations": [],
                             "graphs": []})
    _seed(fake)
    fake.tables["graphs"].append(
        {"id": "g_10180dupe00004", "org_id": TEAM, "name": "dupe",
         "kind": "default", "namespace": "org_dupe", "status": "active"})
    with pytest.raises(RuntimeError, match="uq_graphs_org_default_active"):
        fake._assert_one_live_default(TEAM)


def test_the_verb_converges_pre_existing_duplicate_default_drift():
    """Pre-existing drift (two live defaults, raw SQL/ops) is REPAIRED by a
    promotion — the verb does not refuse it.

    Read the SQL, not the intent: the migration's demote is

        UPDATE public.graphs g SET kind = 'custom'
         WHERE g.org_id = p_org_id AND g.kind = 'default'
           AND g.status <> 'deleted' AND g.id <> p_graph_id

    with NO row-count guard, and demoting cannot violate a uniqueness index —
    so both drifted rows are demoted, one default remains, and the
    post-condition passes. The migration header lists this very state as one the
    post-condition covers, not among the refusals, and the function returns
    `ok`. This test used to assert the opposite (a raised
    `uq_graphs_org_default_active`) while the double raised on its own, and the
    fake's docstring claims it mirrors the SQL — so the mismatch would have told
    a future lane that a drift guard exists in the verb, or that the verb cannot
    converge a drifted org. It can.

    FAIL-ON: re-add a row-count refusal to the double (the pre-fix shape) and
    this reds — the promotion succeeds against production and raises here.
    """
    fake = FakeControlPlane({"organizations": [], "api_keys": [],
                             "org_memberships": [], "invitations": [],
                             "graphs": []})
    _seed(fake)
    fake.tables["graphs"].append(
        {"id": "g_10180dupe00005", "org_id": TEAM, "name": "dupe",
         "kind": "default", "namespace": "org_dupe", "status": "active"})
    assert len(fake._live_default_rows(TEAM)) == 2
    receipt = fake.rpc("promote_default_graph",
                       {"p_org_id": TEAM, "p_graph_id": NEW_ID},
                       representation=True)
    # The move happened, and the drift is GONE: exactly one live default (the
    # target) — the same after-state the DB's post-condition certifies.
    kinds = {g["id"]: g["kind"] for g in fake.tables["graphs"]}
    assert kinds[NEW_ID] == "default"
    assert kinds[OLD_ID] == "custom"
    assert kinds["g_10180dupe00005"] == "custom", (
        "the demote statement has no `id <> p_graph_id`-only narrowing — every "
        "drifted default row must be demoted")
    live = _defaults(fake)
    assert [g["id"] for g in live] == [NEW_ID], live
    # The receipt reports the FIRST demoted row (plpgsql's non-STRICT INTO).
    assert receipt["ok"] is True
    assert receipt["already_default"] is False
    assert receipt["previous_default_graph_id"] in (OLD_ID, "g_10180dupe00005")

# ── 4. ATOMICITY SHAPE: one RPC, one transaction, serialized on the org ────

def test_the_move_is_a_single_rpc_call(sb, monkeypatch):
    """Atomicity cannot be assembled from two PostgREST table writes: demote
    and promote would be two commits with a ZERO-default window between them,
    and promote-first violates the unique index. So the verb must be exactly
    ONE RPC call — and no `graphs` PATCH — per promotion.

    FAIL-ON: an implementation that patches the old row then the new one makes
    `graphs` PATCHes appear here (and a crash between them leaves the org with
    no default at all).
    """
    tc, fake, _ = sb
    _as_session()
    writes: list[str] = []
    original = fake.query

    def _recording_query(table, **kwargs):
        if kwargs.get("method", "GET") != "GET":
            writes.append(f"{kwargs.get('method')} {table}")
        return original(table, **kwargs)

    monkeypatch.setattr(fake, "query", _recording_query)
    before = len(fake.rpc_calls)
    r = tc.post(f"/v1/graphs/{NEW_ID}/promote?org_id={TEAM}")
    assert r.status_code == 200, r.text
    assert fake.rpc_calls[before:] == [
        ("promote_default_graph", {"p_org_id": TEAM, "p_graph_id": NEW_ID})]
    assert not [w for w in writes if w.endswith(" graphs")], (
        "the kind move must not be expressed as table PATCHes")


def test_the_sql_is_one_transaction_serialized_on_the_org_row():
    """The single-statement shape, pinned at the source: the function body
    takes the ORGANIZATION row `FOR UPDATE` before reading the default, so two
    concurrent promotions queue instead of both acting on the same 'current
    default' (which would surface as a unique-violation 500 for the loser).

    A real two-transaction race needs two connections, which PGlite (one
    session) does not have; the SQL suite
    (`supabase/tests/20261102000001_graphs_promote_default.sql`) drives the
    function against real Postgres, and this pin is the complement: it fails if
    the lock is dropped from the file the database will run.
    """
    from pathlib import Path

    path = (Path(__file__).resolve().parent.parent / "supabase" / "migrations"
            / "20261102000001_graphs_promote_default.sql")
    assert path.exists(), f"the migration is missing: {path}"
    sql = "\n".join(line.split("--")[0] for line in
                    path.read_text(encoding="utf-8").splitlines())
    body = sql.split("CREATE OR REPLACE FUNCTION public.promote_default_graph")
    assert len(body) == 2, "the promote RPC is not defined exactly once"
    fn = body[1]
    assert "FOR UPDATE" in fn, "the promotion is not serialized on a row"
    assert fn.index("FOR UPDATE") < fn.index("'custom'"), (
        "the lock must be taken BEFORE the demote, or it guards nothing")
    # Demote precedes promote — the ONLY order the unique index permits.
    assert fn.index("SET kind = 'custom'") < fn.index("SET kind = 'default'")


# ── 5. An org-wide credential follows the promoted default ────────────────

def test_org_wide_credential_opens_the_promoted_default(monkeypatch):
    """The record tenant is not the only thing that moves: org-wide credentials
    must WRITE where the default now is, or the graph and the record disagree.

    FAIL-ON: leave `_data_sdk` on `namespace=org_id` and this returns
    `namespace=''`/the old graph 0 — the capture lands in the demoted graph
    while its rows are filed under the promoted one.
    """
    monkeypatch.setenv("SUPABASE_URL", "https://test.supabase.co")
    monkeypatch.setenv("SUPABASE_SERVICE_ROLE_KEY", "svc_role_test")
    monkeypatch.setenv("TORTOISE_CONTROL_PLANE", "supabase")
    opened: list[dict] = []

    class _Sdk:
        def _bind_record_tenant(self, *a, **k):
            return None

    def _fake_make_sdk(**kwargs):
        opened.append(kwargs)
        return _Sdk()

    monkeypatch.setattr(ha, "_make_sdk", _fake_make_sdk)
    org = {"org_id": TEAM, "graph_id": None,
           "graph_namespace": f"org_{TEAM}_{NEW_ID}",
           "default_graph_id": NEW_ID}
    assert ha._data_graph_name(org) == f"org_{TEAM}_{NEW_ID}"
    ha._data_sdk(org)
    assert opened == [{"graph_name": f"org_{TEAM}_{NEW_ID}"}]


def test_unpromoted_org_wide_credential_is_byte_identical(monkeypatch):
    """The regression gate: for every org that has NOT promoted anything, the
    hosted lane stores `graph_name == org_{org_id}`, which is exactly what
    `namespace=org_id` derives — so the open must be unchanged."""
    monkeypatch.setenv("SUPABASE_URL", "https://test.supabase.co")
    monkeypatch.setenv("SUPABASE_SERVICE_ROLE_KEY", "svc_role_test")
    monkeypatch.setenv("TORTOISE_CONTROL_PLANE", "supabase")
    opened: list[dict] = []

    class _Sdk:
        def _bind_record_tenant(self, *a, **k):
            return None

    monkeypatch.setattr(ha, "_make_sdk",
                        lambda **kw: (opened.append(kw), _Sdk())[1])
    # A pre-#10180 credential shape: no graph_namespace at all (e.g. an OAuth
    # `oat_` token) still opens the historical default graph.
    ha._data_sdk({"org_id": TEAM, "graph_id": None})
    assert opened == [{"namespace": TEAM}]
    assert ha._data_graph_name({"org_id": TEAM, "graph_id": None}) == (
        ha._graph_name_for_namespace(TEAM))
    # …and a hosted credential whose graph_namespace IS the historical name
    # resolves to the same physical graph, so nothing moves for it either.
    assert (ha._data_graph_name({"org_id": TEAM, "graph_id": None,
                                 "graph_namespace": f"org_{TEAM}"})
            == ha._graph_name_for_namespace(TEAM))


def test_registry_lane_is_untouched_by_the_flip(monkeypatch):
    """A recorded decision in `_data_sdk` is that the selfhost registry lane's
    `org_{name}` namespace must never be used to open its default graph. The
    flip is hosted-only, so this asserts it stays that way rather than
    trusting the comment."""
    monkeypatch.delenv("SUPABASE_URL", raising=False)
    monkeypatch.delenv("SUPABASE_SERVICE_ROLE_KEY", raising=False)
    monkeypatch.setenv("TORTOISE_CONTROL_PLANE", "registry")
    org = {"org_id": TEAM, "graph_id": None, "graph_namespace": "org_named"}
    assert ha._default_graph_name(org) is None
    assert ha._data_graph_name(org) == ha._graph_name_for_namespace(TEAM)


# ── 6. The receipt names the graph (additive) ─────────────────────────────

def test_the_capture_receipt_names_the_graph_it_landed_in():
    """"Which graph did this land in?" must be SHOWN, not inferred — and it
    stopped being inferable once the default could be promoted.

    ADDITIVE: `resp["graph"]` is a NEW object; the receipt's existing fields are
    untouched (asserted by the keys still being present).
    """
    from pathlib import Path

    src = (Path(__file__).resolve().parent.parent / "tortoise"
           / "hosted_api.py").read_text(encoding="utf-8")
    # The receipt is built in ONE place and must carry the additive key there.
    assert 'resp["graph"] = {' in src
    marker = src.split('resp["graph"] = {', 1)[1].split("}", 1)[0]
    assert '"id": _receipt_tenant[1] if _receipt_tenant else None' in marker
    assert '"namespace": _data_graph_name(org)' in marker
    # No existing receipt field was renamed or removed to make room.
    for field in ('"session_id"', '"turns"', '"extracted"', '"points"',
                  '"surfaced"', '"extraction_mode"', '"errors"',
                  '"warnings"', '"diagnostics"', '"stats"',
                  '"capture_redactions"', '"first_capture"'):
        assert field in src, f"receipt field {field} disappeared"


def test_the_receipt_graph_identity_is_resolvable_without_a_capture():
    """The two halves the receipt reports are the two the request already
    resolved — no extra read, no guess: the record tenant (from the credential)
    and the physical graph name (`_data_graph_name`)."""
    from tortoise.record_writer import record_tenant_for

    org = {"org_id": TEAM, "graph_id": None, "default_graph_id": NEW_ID,
           "graph_namespace": f"org_{TEAM}_{NEW_ID}"}
    assert record_tenant_for(org, control_plane_ids=True) == (TEAM, NEW_ID)
    # A lane that cannot name a tenant reports null rather than inventing one.
    assert record_tenant_for({"org_id": TEAM, "graph_id": None},
                            control_plane_ids=True) is None


# ── 7. The gate: nothing moves for an org that never promoted ─────────────
# The guarantee is DATA-driven, not lane-driven: `moved_default_namespace`
# returns None unless the value is a PER-GRAPH namespace of THIS org
# (`org_{org_id}_{gid}`), which only a promotion can put in
# `organizations.graph_name`. These are the shapes that must NOT flip.

def _hosted(monkeypatch) -> None:
    monkeypatch.setenv("SUPABASE_URL", "https://test.supabase.co")
    monkeypatch.setenv("SUPABASE_SERVICE_ROLE_KEY", "svc_role_test")
    monkeypatch.setenv("TORTOISE_CONTROL_PLANE", "supabase")


@pytest.mark.parametrize("namespace", [
    f"org_{TEAM}",             # untouched default (the overwhelmingly common case)
    f"team_{TEAM}",            # legacy pre-#3543 shape — flipping would re-home data
    "org_some_other_name",     # registry `sdk.org_create org_{name}` shape (#2023)
    f"org_{TEAM}",             # explicit repeat: the historical value
    None, "",                  # absent namespace → historical open, never a guess
])
def test_the_gate_leaves_every_unmoved_namespace_alone(monkeypatch, namespace):
    """FAIL-ON: drop the gate (return any namespace the credential carries) and
    `team_{TEAM}` / `org_{name}` flip too — silently moving a legacy org's data
    access to a graph it never opened, the #2023 regression this pin exists to
    prevent (and, for `team_`, a graph holding none of its data).

    ⚠️ KNOWN LIMIT, not a hidden one: the gate is a PREFIX test, so a pre-#1903
    row whose stored `graph_name` were `org_{name}` with a name beginning
    `{org_id}_` would be indistinguishable from a promotion. Org ids are 26-char
    hex (a user-chosen name starting with one is not a live shape), and pinning
    the derivation properly is #10361.
    """
    from tortoise.supabase_control import moved_default_namespace

    _hosted(monkeypatch)
    assert moved_default_namespace(TEAM, namespace) is None


def test_the_gate_only_moves_a_per_graph_namespace(monkeypatch):
    from tortoise.supabase_control import moved_default_namespace

    _hosted(monkeypatch)
    assert moved_default_namespace(TEAM, f"org_{TEAM}_{NEW_ID}") == (
        f"org_{TEAM}_{NEW_ID}")
    # Another org's per-graph namespace is not this org's default.
    assert moved_default_namespace(TEAM, f"org_{OTHER_TEAM}_{NEW_ID}") is None
    # Registry mode has no `public.graphs` row to move — no flip, ever.
    monkeypatch.setenv("TORTOISE_CONTROL_PLANE", "registry")
    assert moved_default_namespace(TEAM, f"org_{TEAM}_{NEW_ID}") is None


def test_a_legacy_team_namespace_graph_is_promotable_and_followed(monkeypatch):
    """#10452 review round 8, P1: a graph minted BEFORE the #3543 rename carries
    a `team_{org_id}_{gid}` namespace, and no data migration rewrites those
    (`backup_sweep._purge` accepts both spellings for exactly that reason).

    So the verb accepts one as a target — and the ONE decision every resolver
    shares must follow it, or the promotion succeeds and then sends every
    org-wide lane back to the graph it just demoted (records filed under the
    promoted graph, nodes written to the demoted one, silently).

    FAIL-ON: narrow the gate back to `org_`-only (the pre-fix shape) and
    `moved_default_namespace` returns None here, so `_org_sdk` opens
    `namespace=TEAM` — the demoted graph.
    """
    from tortoise.supabase_control import (
        moved_default_namespace,
        per_graph_namespace_prefixes,
    )

    _hosted(monkeypatch)
    legacy_ns = f"team_{TEAM}_{NEW_ID}"
    # The shape the SQL refuses anything outside of, and the gate opens.
    assert legacy_ns.startswith(per_graph_namespace_prefixes(TEAM))
    assert moved_default_namespace(TEAM, legacy_ns) == legacy_ns

    # …and the lanes actually built from it open THAT graph, not graph 0.
    _fake_org_row(monkeypatch, legacy_ns)
    calls = _capture_make_sdk(monkeypatch)
    ha._org_sdk(TEAM)
    assert _gate_builds(calls) == [{"graph_name": legacy_ns}], (
        "an org-wide lane must open the promoted legacy graph")


def test_the_verb_refuses_a_target_its_resolvers_cannot_follow(sb, monkeypatch):
    """#10452 review round 8, P1: `promote_default_graph` writes the target's
    namespace into `organizations.graph_name`, and every resolver derives the
    default from that column through ONE shape test. A namespace outside those
    shapes would therefore be accepted and then UNFOLLOWABLE.

    FAIL-ON: drop the SQL guard (or the double's mirror of it) and this
    promotion succeeds while `moved_default_namespace` answers None — the
    resolvers open the demoted graph.
    """
    tc, fake, _ = sb
    # A shape no resolver follows: a namespace of ANOTHER name entirely.
    fake.tables["graphs"].append(
        {"id": "g_10180legacy0006", "org_id": TEAM, "name": "legacy",
         "kind": "custom", "namespace": "team_some_other_name",
         "status": "active", "recording": None})
    _as_session()
    r = tc.post("/v1/graphs/g_10180legacy0006/promote?org_id={TEAM}"
                .replace("{TEAM}", TEAM))
    assert r.status_code == 409, r.text
    assert r.json()["detail"]["error_code"] == "GRAPH_NAMESPACE_UNFOLLOWABLE"
    # Nothing moved: the refusal is not a half-applied promotion.
    kinds = {g["id"]: g["kind"] for g in fake.tables["graphs"]}
    assert kinds == {OLD_ID: "default", NEW_ID: "custom",
                     "g_10180legacy0006": "custom"}
    assert fake.tables["organizations"][0]["graph_name"] == f"org_{TEAM}"


def test_the_bare_legacy_team_namespace_is_refused_as_a_move_target(sb):
    """#10452 review round 9, P1: the guard first accepted the bare
    `team_{org_id}` as a target because it is a real stored value — but the
    historical open resolves `org_{org_id}`, NOT `team_{org_id}`
    (`moved_default_namespace` answers None for it, which is #2023's pin). A
    promotion of a legacy org-level row would therefore point every org-wide lane
    at a THIRD graph: neither the promoted one nor the demoted one.

    Reachable by the documented un-promote flow: promote a custom graph once, the
    legacy row is demoted, promote it BACK.

    FAIL-ON: re-add `AND v_target_ns <> 'team_' || p_org_id` to the SQL guard (or
    `ns == f"team_{org_id}"` to the double) and this returns 200 while
    `moved_default_namespace` answers None for the value it stored.
    """
    from tortoise.supabase_control import moved_default_namespace

    tc, fake, _ = sb
    legacy_level = f"team_{TEAM}"
    fake.tables["graphs"].append(
        {"id": "g_10180legacyorg10", "org_id": TEAM, "name": "legacy-org",
         "kind": "custom", "namespace": legacy_level,
         "status": "active", "recording": None})
    _as_session()
    r = tc.post(f"/v1/graphs/g_10180legacyorg10/promote?org_id={TEAM}")
    assert r.status_code == 409, r.text
    assert r.json()["detail"]["error_code"] == "GRAPH_NAMESPACE_UNFOLLOWABLE"
    # The property that makes the refusal right, asserted rather than assumed:
    # the resolvers do NOT follow this value, so accepting it would have been a
    # graph no org-wide lane opens.
    _hosted_parity = moved_default_namespace
    assert _hosted_parity(TEAM, legacy_level) is None
    assert fake.tables["organizations"][0]["graph_name"] == f"org_{TEAM}"
    assert {g["id"]: g["kind"] for g in fake.tables["graphs"]}[OLD_ID] == (
        "default")


def test_the_sql_guard_accepts_exactly_what_the_gate_follows():
    """The guard and the gate are two halves of ONE decision, and the SQL cannot
    call the Python function — so pin the agreement AT THE SOURCE, in BOTH
    directions: the set of shapes the SQL accepts must equal the gate's
    per-graph prefixes plus the bare `org_{org_id}`... and nothing else.

    A one-way pin ("does the SQL contain the gate's prefixes?") is green when the
    SQL accepts an EXTRA shape — which is exactly the round-9 P1. So the accepted
    set is derived from the SQL text and compared as a set.

    FAIL-ON: widen the guard by one clause (a third prefix, or the bare `team_`)
    and this reds; narrow it and this reds; change `per_graph_namespace_prefixes`
    alone and this reds.
    """
    import re
    from pathlib import Path

    from tortoise.supabase_control import per_graph_namespace_prefixes

    path = (Path(__file__).resolve().parent.parent / "supabase" / "migrations"
            / "20261102000001_graphs_promote_default.sql")
    sql = "\n".join(line.split("--")[0] for line in
                    path.read_text(encoding="utf-8").splitlines())
    assert "the target namespace is not one the org-wide lanes can follow" in sql
    # Every accepted shape is one of these two expressions in the guard; read
    # them OUT of the SQL rather than restating them (a restatement is the pin's
    # own failure mode).
    per_graph = set(re.findall(
        r"left\(v_target_ns, length\('(\w+_)' \|\| p_org_id \|\| '_'\)\)", sql))
    bare = set(re.findall(r"v_target_ns <> '(\w+_)' \|\| p_org_id\n", sql))
    gate = {prefix[:prefix.index("_") + 1]
            for prefix in per_graph_namespace_prefixes("<org>")}
    assert per_graph == gate, (
        f"the SQL accepts per-graph prefixes {sorted(per_graph)}; the gate opens "
        f"{sorted(gate)} — they must be the same set")
    assert bare == {"org_"}, (
        "only the org's OWN bare namespace is followable: the historical open "
        f"resolves `org_{{org_id}}`. The SQL accepts {sorted(bare)}; the bare "
        "`team_{org_id}` must NOT be accepted — `moved_default_namespace` answers "
        "None for it (#2023), so a promotion would point every lane at a THIRD "
        "graph")
    # Prefer LENGTH+LEFT over LIKE: `_` is a single-character wildcard in a
    # LIKE pattern, so the pattern form would accept namespaces the gate refuses.
    assert "LIKE" not in sql, (
        "a LIKE pattern would match any character where `_` stands")


# ── 8. The lanes that build their OWN SDK follow the same pointer ──────────
# Converting only `_data_sdk` was the inherited lane's defect: the dream drain,
# the event sweep, the pack catalog, the quota counter and the seed/indexing
# runners would keep reading and writing the DEMOTED graph while filing record
# rows under the promoted one.

# ⛔ `ha._make_sdk` IS A PROCESS GLOBAL, SO `opened` IS NOT SCOPED TO THE CODE
# UNDER TEST. Anything in this process that opens an SDK lands in it, including
# the health probe: `_probe_sdk()` opens `_make_sdk(namespace=None)` (and
# `_data_plane_db()`, the DR sweep's handle, opens the same shape). On shard (h)
# 2026-11-06 a probe landed inside a quota-gate window and
# `test_the_quota_gate_counts_the_promoted_graph` reported
# `[{'namespace': None}]` — BYTE-IDENTICAL to the value an eagerly-built gate
# would produce — so the test accused the gate of a build that never came from
# it (#11029). `namespace=None` has exactly two producers in `hosted_api.py`
# and neither is the quota gate (the gate's own builds are
# `_make_sdk(graph_name=…)` / `_make_sdk(namespace=org_id)`), which is why
# attribution can be exact rather than a heuristic.
#
# So the capture RECORDS ITS CALLER alongside each build, and the assertions
# that care about the gate filter the non-gate callers out. A negative list on
# purpose: a NEW non-gate builder reds the test (a false red someone fixes)
# rather than being silently ignored (a false PASS, which is the failure mode a
# money gate must never have).
#
# ⛔ AND THE RECORD IS ONE OPERATION — `(caller, kwargs)` in a SINGLE append.
# Two parallel lists (`callers` + `opened`) is the same defect one level down:
# `_make_sdk` is a process global called from ANOTHER THREAD, so a probe's build
# landing between the two appends desynchronises the pair for the rest of the
# window, and `zip(strict=True)` then pairs the gate's kwargs with `_probe_sdk`
# — filtering the gate's REAL build out and redding a gate that behaved
# correctly. A tuple cannot be split, whatever the scheduler does.
_GATE_WINDOW_NON_GATE_BUILDERS = frozenset({"_probe_sdk", "_data_plane_db"})


def _capture_make_sdk(monkeypatch):
    """Record every `_make_sdk` build as ONE list of `(caller_name, kwargs)`.

    ⛔ There is deliberately NO unattributed mode. An earlier revision kept a
    `with_callers=False` default "so the other call sites are untouched", but
    every call site wants attribution and a default is exactly how the next test
    gets the old single-list-of-kwargs return back — the unattributed shape that
    produced the shard-(h) false red this file exists to prevent. One return
    shape, one record per build.

    The pair is appended in a SINGLE operation, not as two parallel lists: the
    caller and its payload must be recorded together (see the note above).
    """
    calls: list[tuple[str, dict]] = []

    class _Sdk:
        def _get_proj(self):  # pragma: no cover - shape only
            return None

        def _bind_record_tenant(self, *a, **k):
            return None

    def _capture(**kw):
        # ONE record, one append: this pair cannot be interleaved.
        calls.append((sys._getframe(1).f_code.co_name, kw))
        return _Sdk()

    monkeypatch.setattr(ha, "_make_sdk", _capture)
    return calls


def _gate_builds(calls: list[tuple[str, dict]]) -> list[dict]:
    """The `_make_sdk` builds attributable to the QUOTA GATE.

    Everything the gate can build goes through `_gate_sdk_for` /
    `_org_sdk_for_credential` / `_check_org_limit`; the excluded callers are
    the process's own unrelated builders, named above. Each record carries its
    own caller, so there is no positional invariant to break.
    """
    return [kw for caller, kw in calls
            if caller not in _GATE_WINDOW_NON_GATE_BUILDERS]


def _fake_org_row(monkeypatch, graph_name: str):
    """A control plane that answers the one PK read `_org_sdk` makes."""
    fake = FakeControlPlane({"organizations": [], "api_keys": [],
                             "org_memberships": [], "invitations": [],
                             "graphs": []})
    _enable_supabase(monkeypatch, fake)
    _seed(fake)
    fake.tables["organizations"][0]["graph_name"] = graph_name
    return fake


def test_org_sdk_is_byte_identical_for_an_unpromoted_org(monkeypatch):
    """The regression gate for the 15 converted call sites: for an org that has
    not promoted, `_org_sdk` must build EXACTLY the SDK `_make_sdk(namespace=
    org_id)` built — not merely "the same graph": `graph_name=` would leave
    `sdk._namespace` None and change the fallback-snapshot identity key."""
    _hosted(monkeypatch)
    _fake_org_row(monkeypatch, f"org_{TEAM}")
    calls = _capture_make_sdk(monkeypatch)
    ha._org_sdk(TEAM)
    assert _gate_builds(calls) == [{"namespace": TEAM}]


def test_org_sdk_follows_a_promoted_default(monkeypatch):
    """FAIL-ON: leave the lanes on `namespace=org_id` and this opens the graph
    the promotion DEMOTED — the event sweep never expires the new default's
    events, the dream pass writes into the old graph while the record names the
    new one, and the points cap counts the wrong graph (money gate)."""
    _hosted(monkeypatch)
    _fake_org_row(monkeypatch, f"org_{TEAM}_{NEW_ID}")
    calls = _capture_make_sdk(monkeypatch)
    ha._org_sdk(TEAM)
    assert _gate_builds(calls) == [{"graph_name": f"org_{TEAM}_{NEW_ID}"}]


def test_org_sdk_takes_the_namespace_it_is_given_without_a_read(monkeypatch):
    """`namespace=` is the no-I/O shortcut for a caller that already holds it
    (the authenticated org dict carries `graph_name`) — and it goes through the
    SAME gate, so it cannot bypass it."""
    _hosted(monkeypatch)
    records = _capture_make_sdk(monkeypatch)
    calls: list[str] = []
    monkeypatch.setattr(ha, "_org_default_namespace",
                        lambda oid: calls.append(oid) or "SHOULD-NOT-BE-USED")
    ha._org_sdk(TEAM, namespace=f"org_{TEAM}")
    ha._org_sdk(TEAM, namespace=f"org_{TEAM}_{NEW_ID}")
    assert _gate_builds(records) == [{"namespace": TEAM},
                                     {"graph_name": f"org_{TEAM}_{NEW_ID}"}]
    assert calls == [], "the given namespace must not cost a control-plane read"


def test_org_sdk_falls_back_to_the_historical_open_when_the_read_fails(monkeypatch):
    """A control-plane blip must not turn every converted lane into an outage,
    and must never make one WORSE than the code it replaces: the historical
    open is what those lanes opened before this change."""
    _hosted(monkeypatch)

    class _Broken:
        def query(self, *a, **k):
            raise RuntimeError("postgrest down")

    monkeypatch.setattr(ha, "get_control_plane", lambda: _Broken(), raising=False)
    monkeypatch.setattr("tortoise.supabase_control.get_control_plane",
                        lambda: _Broken())
    calls = _capture_make_sdk(monkeypatch)
    ha._org_sdk(TEAM)
    assert _gate_builds(calls) == [{"namespace": TEAM}]


def _credential(**over) -> dict:
    """A RESOLVED credential dict, in the shape the auth seams actually build.

    ⚠️ Deliberately no `graph_name` key: an earlier version of this test used
    one, so the gate's no-read shortcut never fired and the assertion passed on
    a shape production cannot produce (`resolve_api_key`, `_session_user_org`
    and the OAuth resolver all stamp `graph_namespace`).
    """
    org = {"org_id": TEAM, "graph_id": None,
           "graph_namespace": f"org_{TEAM}_{NEW_ID}", "scopes": [],
           "legacy_full_access": True, "delegation_depth": None}
    org.update(over)
    return org


def _stub_allowance_resolver(monkeypatch) -> None:
    """Pin `quota.resolve_org_limits` to production's CURRENT output shape.

    `hosted_api._check_org_limit` carries any MISSING allowance key from that
    resolver at the REST seam (`allowance_gate.carry_resolved_allowances`,
    #9567 D12), and `_hosted` points the control plane at an unroutable test
    URL (`https://test.supabase.co`) with no HTTP stub — so without this stub
    the carry is a real PostgREST round-trip, the suite's hermetic egress
    guard (#4387) refuses it, and the seam (by design, #4051) refuses the
    write over a config read it could not complete. The caller then sees
    HTTP 500 "the team allowances could not be resolved", which is what these
    two tests reported after the #10180 merge brought them onto this branch.

    The stub is not a weakening: NO production resolver emits an
    `ALLOWANCE_KEYS` value today (that is the `TBD-BY-MEASUREMENT` state #4051
    rules), so the carry adds nothing and the dict handed to
    `enforce_org_limit` is the one these tests already asserted. Keeping the
    credential itself production-shaped — no allowance keys on it — is
    deliberate; the keys arrive from the RESOLVER, never from a credential.
    The file's `_org_default_namespace` `pytest.fail` pin ("the quota gate
    must not read the control plane") still binds: the #10180 no-read property
    is about the COUNT, and it is untouched.
    """
    import tortoise.quota as quota

    monkeypatch.setattr(
        quota, "resolve_org_limits",
        lambda org_id: {"org_id": org_id, "tier": "pro", "max_users": 5,
                        "max_graphs": 3, "max_points": 1000,
                        "max_api_keys": 2, "max_sessions": None})


def test_the_quota_gate_counts_the_promoted_graph(monkeypatch):
    """The money gate. `_check_org_limit` must hand the counter the DEFAULT
    graph's SDK: counting the demoted graph admits an org past its real cap
    (fail-open, revenue) or refuses writes it is under (customer).

    ⚠️ #4051: the SDK is handed over as a LAZY `sdk_factory=`, never as an eager
    `sdk=`. A gate that RETURNS before counting (`sessions` is unlimited by
    #4010) must not build a graph handle to prove it — measured as 0 -> 1
    `_make_sdk` per capture, 764 us of it embedded, on the event loop, for a
    count that never ran. So this asserts BOTH halves: the gate itself builds
    nothing, and the factory it passed opens the graph the writes land in.
    """
    import tortoise.quota as quota

    _hosted(monkeypatch)
    _stub_allowance_resolver(monkeypatch)
    seen: dict = {}
    monkeypatch.setattr(
        quota, "enforce_org_limit",
        lambda limits, resource, sdk_factory=None, **kw: seen.update(
            {"resource": resource, "sdk_factory": sdk_factory}))
    # A read here would also break the gate's fail-CLOSED contract: a read
    # failure would fall back to the demoted graph, i.e. count the wrong graph
    # silently. Prove there is no read at all.
    monkeypatch.setattr(
        ha, "_org_default_namespace",
        lambda oid: pytest.fail("the quota gate must not read the control plane"))

    calls = _capture_make_sdk(monkeypatch)
    ha._check_org_limit(_credential(), "points")
    assert _gate_builds(calls) == [], (
        "the gate must not BUILD the SDK eagerly — #4051 hands the counter a "
        "factory, so a gate that never counts never constructs one")
    assert seen["sdk_factory"] is not None
    seen["sdk_factory"]()
    assert _gate_builds(calls) == [
        {"graph_name": f"org_{TEAM}_{NEW_ID}"}], (
        "the points cap must count the graph the writes land in")

    # A control-plane-counted resource must not pay for an SDK it never touches.
    # ⚠️ the factory is handed over for EVERY resource (it is what makes the
    # resolve lazy); what must not happen is a BUILD. `_gate_sdk_for` answers
    # None for a registry-scoped count, so the counter falls back to its own
    # control-plane read and no graph handle is ever constructed.
    calls.clear()
    ha._check_org_limit(_credential(), "api_keys")
    assert _gate_builds(calls) == []
    assert seen["sdk_factory"]() is None
    assert _gate_builds(calls) == []


def test_the_gate_assertion_measures_the_gate_and_not_the_process(monkeypatch):
    """The quota-gate assertion above is scoped to the GATE — prove both halves.

    `ha._make_sdk` is a process global, so a build by anything else lands in the
    same list. FAIL-ON 1: drop the caller filter and a health probe firing
    inside the window reds `test_the_quota_gate_counts_the_promoted_graph` with
    `[{'namespace': None}]` while the gate did nothing — measured on shard (h)
    2026-11-06, and the reason this pin exists (#11029).

    FAIL-ON 2 (the direction that matters for a money gate): widen the filter
    so it also swallows the gate's own builds and the eager-build assertion
    above becomes vacuous. An eager `_gate_sdk_for` must still be attributed to
    the gate.
    """
    calls = _capture_make_sdk(monkeypatch)

    # Half 1 — the probe's build. Same kwargs AND the same caller frame name as
    # the real `hosted_api._probe_sdk()`, so this stands in for the production
    # builder rather than approximating it.
    def _probe_sdk():
        return ha._make_sdk(namespace=None)

    _probe_sdk()
    assert calls == [("_probe_sdk", {"namespace": None})], (
        "the stand-in must reproduce the exact build the real probe makes")
    assert _gate_builds(calls) == [], (
        "a probe build is NOT a gate build — the gate assertion must ignore it")

    # Half 2 — the gate's own build, through the frame the gate really builds
    # in. The filter must not hide it.
    def _gate_sdk_for(org, resource):
        return ha._make_sdk(graph_name=f"org_{TEAM}_{NEW_ID}")

    _gate_sdk_for({}, "points")
    assert _gate_builds(calls) == [
        {"graph_name": f"org_{TEAM}_{NEW_ID}"}], (
        "an eager gate build must STILL be attributed to the gate")


def test_the_non_gate_filter_cannot_drift_from_the_functions_it_names(monkeypatch):
    """P2 (review, #11029): `_GATE_WINDOW_NON_GATE_BUILDERS` is a hand-maintained
    list of FRAME NAMES, so a rename on the production side would leave the
    filter green and bring the shard-(h) false red straight back.

    ⛔ The stand-in in the two tests above defines its OWN `_probe_sdk`, which is
    the whole hazard: it proves the FILTER works and proves nothing about
    whether `hosted_api` still has a frame by that name. If `_probe_sdk` were
    renamed (or folded into another builder), the capture would record the NEW
    caller name, the filter would no longer match it, and
    `test_the_quota_gate_counts_the_promoted_graph` would again red on a probe
    build — accusing a money gate that built nothing. A list that names code
    must be pinned against that code.

    So this drives the REAL `hosted_api._probe_sdk()` and
    `hosted_api._data_plane_db()` and asserts the caller names the capture
    records ARE the names in the set (and that both are filtered out).
    """
    # 1. The functions the list names still exist, under those names.
    assert ha._probe_sdk.__name__ in _GATE_WINDOW_NON_GATE_BUILDERS, (
        "`hosted_api._probe_sdk` is no longer named `_probe_sdk`, so the filter "
        "cannot attribute its builds — update the set AND the capture")
    assert ha._data_plane_db.__name__ in _GATE_WINDOW_NON_GATE_BUILDERS, (
        "`hosted_api._data_plane_db` is no longer named `_data_plane_db` — the "
        "DR sweep's handle opens `_make_sdk(namespace=None)` too, so dropping "
        "it from the set re-arms the probe false red")

    # 2. The names the capture RECORDS are the same ones — driven for real.
    recorded: list[tuple[str, dict]] = []

    class _Handle:
        """Just enough for `_data_plane_db` to reach `._get_proj().db`."""

        db = "db"

        def _get_proj(self):
            return self

        def close(self):  # pragma: no cover - shape only
            return None

    def _make(**kw):
        recorded.append((sys._getframe(1).f_code.co_name, kw))
        return _Handle()

    monkeypatch.setattr(ha, "_make_sdk", _make)
    ha._probe_sdk_reset()          # a cached handle would suppress the build
    try:
        ha._probe_sdk()
        ha._data_plane_db()
    finally:
        ha._probe_sdk_reset()      # drop (and close) the stub we cached

    assert {caller for caller, _ in recorded} == _GATE_WINDOW_NON_GATE_BUILDERS, (
        "the builders the quota gate must IGNORE are named "
        f"{sorted(_GATE_WINDOW_NON_GATE_BUILDERS)} but production builds from "
        f"{sorted({caller for caller, _ in recorded})} — the filter and the code "
        "it names have drifted apart, which is the `[{'namespace': None}]` false "
        "red on the money gate (#11029)")
    assert all(kw == {"namespace": None} for _, kw in recorded), (
        "both non-gate builders are supposed to be `namespace=None` producers — "
        f"if one changed shape the filter no longer removes it: {recorded!r}")
    assert _gate_builds(recorded) == [], (
        "neither the health probe nor the DR sweep's handle is a QUOTA GATE "
        "build, so neither may survive the filter")


def test_a_record_interleaved_by_a_concurrent_builder_cannot_mis_pair(
        monkeypatch):
    """The caller attribution must be ORDER-INDEPENDENT — #11029, one level down.

    `ha._make_sdk` is a process global and the health probe runs on its own
    thread. FAIL-ON (pre-fix): the capture appended the caller name and the
    kwargs in TWO operations, so a probe's build could land BETWEEN them
    (`callers += [probe]; opened += [gate_kw]` → `_probe_sdk` paired with the
    GATE's payload) and the gate's real build would be filtered out — the exact
    `[{'namespace': None}]` false red measured on shard (h) 2026-11-06, one
    level down. Post-fix a record is ONE `(caller, kwargs)` tuple, so no
    ordering can pair a payload with someone else's caller.

    ⚠️ The split itself is scheduler-dependent and did NOT reproduce when this
    pin was written (20 000 gate builds against a probe thread spinning at a
    1 µs switch interval: 0 splits on this CPython), so pinning the race would
    be a flaky test rather than a gate. What IS deterministic is the invariant
    the fix establishes: attribution reads each record's OWN caller, so it is
    independent of record order. That is asserted here, and the pre-fix shape
    cannot satisfy it — it has no per-record caller to read at all.
    """
    calls = _capture_make_sdk(monkeypatch)

    def _probe_sdk():
        return ha._make_sdk(namespace=None)

    def _gate_sdk_for(org, resource):
        return ha._make_sdk(graph_name=f"org_{TEAM}_{NEW_ID}")

    _gate_sdk_for({}, "points")
    _probe_sdk()
    assert calls == [("_gate_sdk_for", {"graph_name": f"org_{TEAM}_{NEW_ID}"}),
                     ("_probe_sdk", {"namespace": None})], (
        "each build must carry its OWN caller with its own payload — the "
        "pairing is what a second append could split")

    # The order an interleave would produce is IRRELEVANT to attribution.
    calls.reverse()
    assert _gate_builds(calls) == [
        {"graph_name": f"org_{TEAM}_{NEW_ID}"}], (
            "the gate's build must be attributed to the gate whatever order "
            "the process's other builds arrived in")


def test_a_graph_bound_credential_counts_the_graph_it_writes_to(monkeypatch):
    """#4051 SUPERSEDES #10180's bound-key expectation.

    A graph-bound credential's `graph_namespace` IS a custom graph's, so the
    count must follow the BINDING — the value `_data_sdk` passes through as
    `graph_name=` — and never the org's DEFAULT graph. #10180 recorded the then
    behaviour (`namespace=TEAM`, the default) as "untouched"; #4051 measured
    what that costs: a graph-bound key whose custom graph held 5 points against
    `max_points = 5` while the default graph was empty PASSED the gate —
    present, and vacuous for exactly the credential class it bounds. A money
    gate failing OPEN is not a behaviour to keep.

    What #10180 pinned here SURVIVES: `_default_graph_name` still answers None
    for a bound credential, because the default-graph question does not apply to
    it and answering it would count a graph the credential never bound.
    """
    import tortoise.quota as quota

    _hosted(monkeypatch)
    _stub_allowance_resolver(monkeypatch)
    seen: dict = {}
    monkeypatch.setattr(
        quota, "enforce_org_limit",
        lambda limits, resource, sdk_factory=None, **kw: seen.update(
            {"sdk_factory": sdk_factory}))
    calls = _capture_make_sdk(monkeypatch)
    credential = _credential(graph_id=NEW_ID,
                             graph_namespace=f"org_{TEAM}_{NEW_ID}")
    ha._check_org_limit(credential, "points")
    assert _gate_builds(calls) == []
    assert seen["sdk_factory"] is not None
    seen["sdk_factory"]()
    assert _gate_builds(calls) == [{"graph_name": f"org_{TEAM}_{NEW_ID}"}]
    assert ha._default_graph_name(credential) is None


def test_the_mcp_lane_follows_a_promoted_default(monkeypatch):
    """MCP is the surface agents actually write through: an org-wide MCP
    credential must open the promoted graph too, or every agent capture lands in
    the demoted one while the record names the new one."""
    import tortoise.mcp_auth as ma

    _hosted(monkeypatch)
    seen: dict = {}

    class _Sdk:
        def __init__(self, **kw):
            seen.update(kw)

    monkeypatch.setattr(ma, "TortoiseSDK", _Sdk)
    tokens = [ma._transport_mode.set("http"),
              ma._current_org_id.set(TEAM),
              ma._current_graph_id.set(None),
              ma._current_graph_namespace.set(f"org_{TEAM}_{NEW_ID}")]
    try:
        ma._get_org_sdk()
    finally:
        for var, tok in zip((ma._transport_mode, ma._current_org_id,
                             ma._current_graph_id,
                             ma._current_graph_namespace), tokens,
                        strict=True):
            var.reset(tok)
    assert seen.get("graph_name") == f"org_{TEAM}_{NEW_ID}"


def test_the_mcp_lane_is_unchanged_for_an_unpromoted_org(monkeypatch):
    import tortoise.mcp_auth as ma

    _hosted(monkeypatch)
    seen: dict = {}

    class _Sdk:
        def __init__(self, **kw):
            seen.update(kw)

    monkeypatch.setattr(ma, "TortoiseSDK", _Sdk)
    tokens = [ma._transport_mode.set("http"),
              ma._current_org_id.set(TEAM),
              ma._current_graph_id.set(None),
              ma._current_graph_namespace.set(f"org_{TEAM}")]
    try:
        ma._get_org_sdk()
    finally:
        for var, tok in zip((ma._transport_mode, ma._current_org_id,
                             ma._current_graph_id,
                             ma._current_graph_namespace), tokens,
                        strict=True):
            var.reset(tok)
    assert seen.get("namespace") == TEAM
    assert "graph_name" not in seen


# ── 9. THE INVENTORY: no org-wide opener is left behind ───────────────────
# The inherited lane converted ONE call site and left the rest, which is the
# defect this test pins: every `_make_sdk(namespace=<org>)` in the file is
# either converted to `_org_sdk` or is on this list WITH the reason it must stay
# historical. A new one fails here, so the class cannot silently re-open.

_ORG_WIDE_OPENER_ALLOWLIST = {
    # → the resolvers' own historical arm (the definition of "not moved").
    #   `_org_sdk` now delegates to `_org_sdk_from_name` (split so a background
    #   job can resolve the name in a WORKER and still construct on the loop,
    #   tortoise#7500), so that split's construction is the historical arm too;
    #   `_org_sdk_for_credential` is the credential-shaped twin the quota gate uses.
    "_org_sdk_from_name": 1,
    "_org_sdk_for_credential": 1,
    # → the credential path's historical arm; the moved arm calls
    #   `_make_sdk(graph_name=...)` above it.
    "_data_sdk": 1,
    # → the canonical-name branch, reached only when `_org_default_namespace`
    #   returned None (a moved default returns earlier, by name).
    "_open_org_graph_sdk": 1,
    # → the SDK is only a `.db` handle; the DELETED graph is `graph_name or
    #   org_{org_id}`, and the purge sweep passes the stored `graph_name`.
    #   ⚠️ That means a hard delete drops the org's DEFAULT graph's storage and
    #   nothing else — every other graph's namespace is left behind. That orphan
    #   class is PRE-EXISTING (a custom graph was never dropped on org delete)
    #   and is filed as #10450; a promotion sharpens it, because after one the
    #   DEMOTED graph holds the team's principal pre-switchover data. Followed up
    #   there rather than fixed here: "follow the default" is the wrong operand
    #   for a purge (the SET of the org's graphs is), and this lane must not
    #   rewrite the #926 retry anchor.
    "_drop_org_graph_impl": 1,
    # → provisioning/creation: each of these MINTS the default row (or runs
    #   inside the same provisioning flow), so no promotion can predate it.
    #   `_eager_provision_org_graph`'s remaining site is the org being CREATED
    #   (`namespace=org_id`, materialized on purpose). Its SECOND site used to
    #   read the PRIOR org — a pre-existing org a promotion CAN predate — and
    #   was converted (review P3 at `93697f51e895`), so the count is 1 and the
    #   reason now covers only the mint. ⚠️ That prior-org open goes through
    #   `_open_org_graph_sdk` — NOT `_org_sdk_from_name`, whose single arm is
    #   the name-less one this door exists to replace: the door is the only
    #   place that gates EVERY arm (promoted namespace, canonical `org_{id}`,
    #   pre-#3543 `team_{id}`, and "neither listed") on the server's LISTING
    #   (#10510, round 7 — the name-only open minted the absent `org_{prior}`
    #   and lost the creator's fork). What the earlier round removed is not the
    #   gate: it is the COST. Every fact that prior-org read needs is sampled
    #   OFF the loop, each on the lane its own dependency uses: the
    #   `organizations.graph_name` read (`prior_moved`) in `_cp_offload`'s `org`
    #   pool (#7678); and the LISTING probe with the open and the `MATCH` it
    #   gates as ONE `_graph_offload` submission (`_prior_org_onboarding_fork`),
    #   because `db.list_graphs()` is a REGISTRY read that reaches the graph
    #   pool and never `_cp_offload` (#3718/#3773: the `org` pool charges it the
    #   10 s PostgREST bound and maps a bound miss to the SIGN-IN 503 body),
    #   and the open and the `MATCH` ride that same worker because a graph read
    #   on the loop is the #4625 class the `test_health_ready_nonblocking`
    #   guard fails on. That is why "the caller's `_cp_offload` worker", the
    #   door this reason named after review P2 at `50f0a9c53`, is no longer
    #   where the listing runs (review P2 at `6e49c4fa9` folded it back out).
    #   Nothing for that prior-org answer is left on the loop but the
    #   CONSTRUCTION the closure still performs there — the org-being-created
    #   mint already recorded above (tortoise#7500).
    "provision_tenant": 1,
    # ⛔ 3 → 2 (#1981). The THIRD site was `register_user`'s reclaim, which built
    # an inline `_make_sdk(namespace=org_id)` purely to `.delete()` a namespace —
    # a second copy of `_drop_org_graph_impl` WITHOUT its absent-graph tolerance,
    # and it ran the blocking `GRAPH.DELETE` ON the event loop. It now calls the
    # shared `_drop_org_graph` off-loop (`await asyncio.to_thread(_drop_org_graph,
    # org_id, graph_name)`), so the opener is GONE rather than moved. This
    # allowlist is the fail-on pin for exactly this class and it caught the
    # change: the count records that the site was converted, not deleted.
    "register_user": 2,
    "_eager_provision_org_graph": 1,
}


_OTHER_FILE_ALLOWLIST = {
    # `quota.py` is a LEAF consumer (it must not import hosted_api), and this
    # fallback is only reached when a caller passes no `sdk=`. Every REST caller
    # now passes the default-graph SDK (`hosted_api._check_org_limit`), so this
    # arm survives for direct callers only — and it is the same historical open
    # it always was. Converting it would duplicate the gate in a module that
    # cannot import it.
    "tortoise/quota.py": {"_count_resource": 1},
    # Provisioning: the default row is MINTED by the flow these run in, so no
    # promotion can predate them. ⚠️ `_ensure_onboarding_node_after_provision`
    # used to be counted as 2 on that reason, and it was FALSE of the fork read
    # (#10452 review, P3, the RPC-side twin of the hosted P3): the `namespace=`
    # site that read a PRIOR org's `:OnboardingState` — an org a promotion CAN
    # predate — now reads through the hosted lane's own gated door
    # (`hosted_api._prior_org_onboarding_fork` → `_open_org_graph_sdk`, listing
    # first), leaving only the mint for the org being CREATED historical. That
    # helper is what #10510 requires here: resolving the prior org's default
    # name alone still opened the absent `org_{prior}` for a pre-#3543
    # `team_{prior}` org, and opened — so MINTED — any prior graph the registry
    # listing never held (pinned by the two
    # `test_the_post_provision_hook_*` cases beside the promoted-prior pin).
    "tortoise/supabase_control.py": {"provision_org": 1,
                                     "_ensure_onboarding_node_after_provision": 1},
}


def test_every_org_wide_opener_is_converted_or_accounted_for():
    """Enumerate the class with the AST, not by grep — and fail on an
    unaccounted one.

    FAIL-ON: add `_make_sdk(namespace=org_id)` anywhere new (or revert one of
    the converted sites) and this goes red, naming the function. That is the
    check the inherited lane lacked: it converted `_data_sdk` alone, which left
    five lanes writing the demoted graph while filing records under the promoted
    one.
    """
    import ast
    from pathlib import Path

    src = (Path(__file__).resolve().parent.parent / "tortoise"
           / "hosted_api.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    parents: dict = {}
    for _node in ast.walk(tree):
        for _child in ast.iter_child_nodes(_node):
            parents[_child] = _node

    def _enclosing_name(node) -> str:
        cur = node
        while cur in parents:
            cur = parents[cur]
            if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef)):
                return cur.name
        return "<module>"

    found: dict[str, int] = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        fn = node.func
        callee = (fn.id if isinstance(fn, ast.Name)
                  else fn.attr if isinstance(fn, ast.Attribute) else None)
        if callee != "_make_sdk":
            continue
        kw = next((k for k in node.keywords if k.arg == "namespace"), None)
        if kw is None:
            continue
        # Only `namespace=<org id>` counts; `namespace="registry"` / `None` are
        # a different class and are exempt by construction.
        value = kw.value
        if isinstance(value, ast.Constant) and value.value in ("registry", None):
            continue
        name = _enclosing_name(node)
        found[name] = found.get(name, 0) + 1

    assert found == _ORG_WIDE_OPENER_ALLOWLIST, (
        "an org-wide `_make_sdk(namespace=<org>)` opener changed — convert it to "
        f"`_org_sdk` or record why it must stay historical. Found: {found}")

    # The class spans `tortoise/`, not just this file (quota's counter and the
    # provisioning post-steps) — pinned too, so a NEW one there is caught.
    repo_root = Path(__file__).resolve().parent.parent
    for rel, expected in _OTHER_FILE_ALLOWLIST.items():
        other = ast.parse((repo_root / rel).read_text(encoding="utf-8"))
        o_parents: dict = {}
        for _n in ast.walk(other):
            for _c in ast.iter_child_nodes(_n):
                o_parents[_c] = _n

        def _enc(node, _p=o_parents) -> str:
            cur = node
            while cur in _p:
                cur = _p[cur]
                if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    return cur.name
            return "<module>"

        wide: dict[str, int] = {}
        for node in ast.walk(other):
            if not isinstance(node, ast.Call):
                continue
            fn = node.func
            callee = (fn.id if isinstance(fn, ast.Name)
                      else fn.attr if isinstance(fn, ast.Attribute) else None)
            kw = next((k for k in node.keywords if k.arg == "namespace"), None)
            if callee != "_make_sdk" or kw is None:
                continue
            if isinstance(kw.value, ast.Constant) and kw.value.value in (
                    "registry", None):
                continue
            wide[_enc(node)] = wide.get(_enc(node), 0) + 1
        assert wide == expected, (
            f"the org-wide opener class changed in {rel} — see "
            f"_OTHER_FILE_ALLOWLIST. Found: {wide}")


def test_the_provisioning_reason_names_the_door_the_code_opens():
    """The `provision_tenant` reason is the RECORDED justification for an
    allowlisted count, so it is an artifact a lane acts on — not prose. A
    reason naming the name-only opener as the CURRENT door does not merely
    read wrong: it tells the next lane that the shape round 7 blocked (#10510)
    is the reviewed one, and "restoring consistency" reverts the listing gate —
    the absent `org_{prior}` gets minted (read-path write pin 4) and the new
    org silently starts `fork='self'`.

    FAIL-ON, two independent reds: open the prior org with
    `_org_sdk_from_name(prior, moved)` again → the AST half reds; put the
    name-only door back in the reason WITHOUT marking it rejected (the pre-fix
    wording: "it now opens the resolved name with `_org_sdk_from_name`") → the
    reason half reds.

    The door is pinned where it now IS: the open moved into the module-level
    `_prior_org_onboarding_fork`, which the org-create lane submits to
    `_graph_offload` (#10452 CI — reading the fork on the loop is the #4625
    class). The eager init must still reach it THROUGH that one helper, so a
    later lane cannot open the prior org on its own again.
    """
    import ast
    import re
    from pathlib import Path

    src = Path(__file__).resolve().read_text(encoding="utf-8")
    start = src.index("# → provisioning/creation:")
    block = src[start:src.index('"provision_tenant": 1,', start)]

    assert "_open_org_graph_sdk" in block, (
        "the `provision_tenant` reason no longer names the door the prior-org "
        "open actually uses — a reader then has to re-derive it, which is how "
        f"the #10510 shape got mistaken for the current one: {block!r}")
    for sentence in re.split(r"[;\n]|(?<=\.)\s", block):
        if "_org_sdk_from_name" not in sentence:
            continue
        assert re.search(r"\b(NOT|never|rejected)\b", sentence), (
            "the `provision_tenant` reason presents `_org_sdk_from_name` as the "
            "CURRENT prior-org door (#10510, the shape round 7 blocked) — mark "
            f"it rejected or drop it: {sentence.strip()!r}")

    hosted = ast.parse((Path(__file__).resolve().parent.parent / "tortoise"
                        / "hosted_api.py").read_text(encoding="utf-8"))

    def _fn(name: str):
        return next(n for n in ast.walk(hosted)
                    if isinstance(n, ast.FunctionDef) and n.name == name)

    def _called(node) -> set[str]:
        return {getattr(c.func, "id", None) or getattr(c.func, "attr", None)
                for c in ast.walk(node) if isinstance(c, ast.Call)}

    prior_open = _called(_fn("_prior_org_onboarding_fork"))
    assert "_open_org_graph_sdk" in prior_open, (
        "`_prior_org_onboarding_fork` — the ONE prior-org door the eager init "
        "goes through — no longer opens with `_open_org_graph_sdk` "
        f"(calls: {sorted(c for c in prior_open if c)})")
    assert "_org_sdk_from_name" not in prior_open, (
        "the prior-org door opens with the name-only `_org_sdk_from_name` "
        "again — that is #10510: no listing gate, so an absent or pre-#3543 "
        "prior graph is opened, and so MINTED, and the fork read comes back "
        "empty")

    eager_called = _called(_fn("_eager_provision_org_graph"))
    assert "_prior_org_onboarding_fork" in eager_called, (
        "`_eager_provision_org_graph` no longer reaches the prior org through "
        f"the one gated door: {sorted(c for c in eager_called if c)}")
    assert "_org_sdk_from_name" not in eager_called, (
        "`_eager_provision_org_graph` opens with the name-only "
        "`_org_sdk_from_name` again — that is #10510: no listing gate, so an "
        "absent or pre-#3543 prior graph is opened, and so MINTED, and the fork "
        "read comes back empty")


# ── 10. The two holes a review found in the first cut of this verb ────────
# (a) a promote UPDATE that matched ZERO rows — the target trashed between the
#     read and the write — used to return `ok` over an org with no default;
# (b) the idempotent arm used to answer `ok` to an org whose `graph_name` had
#     drifted from the default row's namespace.

def test_the_idempotent_arm_repairs_a_drifted_org_namespace(sb):
    """(b): promoting the current default is the one call whose contract is
    "row and org pointer agree" — so it must converge a drift, not bless it.

    FAIL-ON: an idempotent arm that returns early without touching
    `graph_name` leaves the org's data plane on the graph the promoted row does
    not name (§3 of 20261028000001 violated) while the API answers 200.
    """
    tc, fake, _ = sb
    fake.tables["organizations"][0]["graph_name"] = "org_10180_drifted"
    _as_session()
    r = tc.post(f"/v1/graphs/{OLD_ID}/promote?org_id={TEAM}")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["already_default"] is True
    assert body["namespace_repaired"] is True
    assert fake.tables["organizations"][0]["graph_name"] == f"org_{TEAM}"
    # …and no graph row moved: the repair is not a re-promotion.
    assert {g["id"]: g["kind"] for g in fake.tables["graphs"]} == {
        OLD_ID: "default", NEW_ID: "custom"}


def test_the_idempotent_arm_checks_the_post_condition_too():
    """#10452 review round 8, P2: the `already_default` arm RETURNs before the
    demote, so it used to answer `ok, already_default: true` over an org holding
    TWO active defaults — the state the function's own post-condition exists to
    refuse, and the converging demote never ran. Both arms now enforce the SAME
    invariant.

    Reachability, stated honestly: while `uq_graphs_org_default_active` stands
    the state cannot exist in Postgres, so this is a contract-parity guard, not
    a live race — the double is where its behaviour is observable.

    FAIL-ON: delete the check from the arm (the pre-fix SQL and double) and this
    returns the `already_default` receipt over the drifted org.
    """
    from pathlib import Path

    fake = FakeControlPlane({"organizations": [], "api_keys": [],
                             "org_memberships": [], "invitations": [],
                             "graphs": []})
    _seed(fake)
    fake.tables["graphs"].append(
        {"id": "g_10180dupe00009", "org_id": TEAM, "name": "dupe",
         "kind": "default", "namespace": "org_dupe", "status": "active"})
    assert len(fake._live_default_rows(TEAM)) == 2
    with pytest.raises(RuntimeError, match="more than one active default"):
        fake.rpc("promote_default_graph",
                 {"p_org_id": TEAM, "p_graph_id": OLD_ID},
                 representation=True)
    # …and the double did not half-apply the §3 repair on its way out.
    assert fake.tables["organizations"][0]["graph_name"] == f"org_{TEAM}"

    # The SQL must carry the same check, on the same arm — and the check must
    # come BEFORE the two RETURNs of that arm, or it never runs.
    path = (Path(__file__).resolve().parent.parent / "supabase" / "migrations"
            / "20261102000001_graphs_promote_default.sql")
    sql = "\n".join(line.split("--")[0] for line in
                    path.read_text(encoding="utf-8").splitlines())
    fn = sql.split("CREATE OR REPLACE FUNCTION public.promote_default_graph")[1]
    arm = fn[fn.index("IF v_kind = 'default' THEN"):]
    assert "more than one active default" in arm.split("RETURN jsonb_build_object")[0], (
        "the already-default arm is the drift repair lever; it must refuse a "
        "drifted org rather than answer ok")


def test_every_sql_refusal_has_a_mapped_http_status():
    """The endpoint is the ONE caller of the RPC and it maps refusals by
    SUBSTRING of the SQL's own text — so a message the map does not know is a 500
    on a caller mistake. Four review rounds checked that pair by hand; this pins
    it mechanically, including the two refusals added in round 8.

    Only `… are required` is exempt: that is the function's own NULL-argument
    guard (`plpgsql` programming error), unreachable from an endpoint that
    validates the path and the org first.
    """
    import re
    from pathlib import Path

    from tortoise.supabase_control import _PROMOTE_DEFAULT_ERROR_CODES

    path = (Path(__file__).resolve().parent.parent / "supabase" / "migrations"
            / "20261102000001_graphs_promote_default.sql")
    sql = "\n".join(line.split("--")[0] for line in
                    path.read_text(encoding="utf-8").splitlines())
    raises = re.findall(r"RAISE EXCEPTION\s*'([^']*)'", sql)
    assert raises, "the function refuses in named ways; none were found"
    checked = 0
    for literal in raises:
        # `%` starts the format arguments; the runtime text is the prefix.
        prefix = literal.split("%")[0]
        if "are required" in literal:
            continue  # the NULL-argument guard: not reachable from the endpoint
        assert any(code in prefix for code in _PROMOTE_DEFAULT_ERROR_CODES), (
            f"the SQL refuses with {literal!r} but no mapped code matches, so the "
            "endpoint would answer 500")
        checked += 1
    # Bound to the SQL, not to a round number: a threshold below the real count
    # lets a refusal (or its map entry) be deleted while this stays green.
    named = [r for r in raises if "are required" not in r]
    assert checked == len(named), f"checked {checked} of {len(named)} named refusals"
    assert checked >= 5, f"expected the named refusals to be checked, saw {checked}"


def test_a_failed_post_condition_is_a_retryable_conflict_not_a_500(monkeypatch):
    """(a): the SQL function's own post-condition ("exactly one active default,
    and it is the target") is a 409 `PROMOTE_CONFLICT` — nothing was written, so
    the caller retries. Any OTHER unmodelled SQL failure stays a 500: a genuine
    outage must never be dressed up as a caller mistake."""
    from tortoise.supabase_control import (
        PromoteDefaultGraphError,
    )
    from tortoise.supabase_control import (
        promote_default_graph as sb_promote,
    )

    class _Cp:
        def __init__(self, message):
            self.message = message

        def rpc(self, fn, body, representation=True):
            raise RuntimeError(self.message)

    with pytest.raises(PromoteDefaultGraphError) as exc:
        sb_promote(
            _Cp("promote_default_graph: the default did not move (org t has "
                "no single active default at g_x after the move)"),
            TEAM, NEW_ID)
    assert exc.value.status == 409 and exc.value.code == "PROMOTE_CONFLICT"

    with pytest.raises(RuntimeError) as raw:
        sb_promote(_Cp("connection refused"), TEAM, NEW_ID)
    assert not isinstance(raw.value, PromoteDefaultGraphError)


def _move_arm_post_condition(fn_text: str) -> tuple[bool, bool]:
    """`(checks_never_zero, checks_never_two)` for the MOVE arm's post-condition.

    Scoped to the span between the promote statement and the post-condition's
    own RAISE, because the idempotent arm carries an IDENTICAL `count(*)` check
    outside that span (#10452 review P3) — a whole-function substring assertion
    cannot see the move arm lose its half.
    """
    guard = fn_text[fn_text.index("SET kind = 'default'"):
                    fn_text.index("the default did not move")]
    return "NOT EXISTS" in guard, "count(*)" in guard and "<> 1" in guard


# The move arm's "never TWO" half, as the migration spells it. Used only to
# REBUILD the pre-fix shape in the non-vacuity half below.
_DROPPED_NEVER_TWO = re.compile(
    r"OR\s*\(SELECT count\(\*\) FROM public\.graphs g.*?<> 1", re.S)


def test_the_sql_locks_the_target_row_and_checks_the_post_condition():
    """(a), pinned where it is enforced. A real two-connection race is not
    expressible in PGlite (one session) or in the double (one thread), so the
    SHAPE is pinned: the target row is locked, and the function refuses to
    return unless exactly one active default exists at the target.

    FAIL-ON: drop the `FOR UPDATE` from the target SELECT and a concurrent trash
    can empty the org's default pointer through the window between the read and
    the promote UPDATE; drop the post-condition and a zero-default state
    returns `ok` (the index cannot see it — no row, no violation); drop its
    `count(*) <> 1` half and the "never TWO" defect returns (that half is
    asserted INSIDE the promote→RAISE span, never over the whole function, since
    `count(*)` also occurs in the idempotent arm's identical check — #10452
    review P3)."""
    from pathlib import Path

    path = (Path(__file__).resolve().parent.parent / "supabase" / "migrations"
            / "20261102000001_graphs_promote_default.sql")
    sql = "\n".join(line.split("--")[0] for line in
                    path.read_text(encoding="utf-8").splitlines())
    fn = sql.split("CREATE OR REPLACE FUNCTION public.promote_default_graph")[1]
    # The org row and the target graph row are both locked, org first.
    assert fn.count("FOR UPDATE") == 2, (
        "both the organization row and the TARGET graph row must be locked")
    assert fn.index("FOR UPDATE") < fn.index("FROM public.graphs g"), (
        "the organization lock must be taken BEFORE the graph row is read")
    # The post-condition: exactly one ACTIVE default, and it is the target.
    assert "the default did not move" in fn
    never_zero, never_two = _move_arm_post_condition(fn)
    assert never_zero, ("the move arm must refuse a ZERO-default state (the "
                        "index cannot see it — no row, no violation)")
    assert never_two, ("the move arm must refuse a TWO-default state: its "
                       "`count(*) <> 1` half is missing from the "
                       "promote→RAISE span")
    post = fn.index("the default did not move")
    assert post > fn.index("SET kind = 'default'"), (
        "the post-condition must be checked AFTER the promote, not before")

    # ── NON-VACUITY: the PRE-FIX shape of this pin, reproduced. `count(*)`
    # occurs in BOTH arms, so the whole-function assertion this test used to
    # make (`"count(*)" in fn`) stayed GREEN with the move arm's half deleted —
    # the assertion is discriminating only because it is scoped to the span
    # between the promote and its own RAISE.
    prefix = _DROPPED_NEVER_TWO.sub("", fn)
    assert "count(*)" in prefix, (
        "the fixture is stale: the idempotent arm's identical `count(*)` check "
        "is what made the whole-function assertion vacuous")
    assert _move_arm_post_condition(prefix) == (True, False), (
        "the scoped assertion no longer distinguishes the pre-fix shape — a "
        "regression that deletes `count(*) <> 1` from the move arm would pass")


def test_a_lost_unique_index_race_is_the_same_retryable_conflict():
    """#10452 review P2: a promotion that LOSES the unique-index race must not
    answer 500.

    The migration header claimed a racing mint always "fails its own statement".
    For an org with NO live default row (the state
    `_mint_default_graph_row_best_effort` exists for) the demote matches
    nothing, the mint commits in the window, and the PROMOTE is the statement
    that hits `uq_graphs_org_default_active` — SQLSTATE 23505, which
    `_PROMOTE_DEFAULT_ERROR_CODES` had no arm for, so a race that is safe to
    retry surfaced as `500 {"detail":"Internal Server Error"}`.

    FAIL-ON: drop the `EXCEPTION WHEN unique_violation` arm and the handler's
    text is missing — the only thing that maps a lost race to the retryable
    409. (The executing half of this pin is the PGlite drill in
    `supabase/tests/20261102000001_graphs_promote_default.sql` §5c, which forces
    the collision and asserts the RAISE text; this half is what reds when the
    handler is edited away and the migration paths are not in the CI shard.)
    """
    import re
    from pathlib import Path

    from tortoise.supabase_control import (
        _PROMOTE_DEFAULT_ERROR_CODES,
        PromoteDefaultGraphError,
    )
    from tortoise.supabase_control import promote_default_graph as sb_promote

    root = Path(__file__).resolve().parent.parent
    path = root / "supabase" / "migrations" / "20261102000001_graphs_promote_default.sql"
    sql = "\n".join(line.split("--")[0] for line in
                    path.read_text(encoding="utf-8").splitlines())
    fn = sql.split("CREATE OR REPLACE FUNCTION public.promote_default_graph")[1]
    assert "EXCEPTION" in fn and "WHEN unique_violation THEN" in fn, (
        "the move is not guarded against the index collision a racing mint can "
        "win — that is an unhandled 23505, i.e. a 500 for a retryable race")
    handler = fn.split("WHEN unique_violation THEN", 1)[1]
    messages = re.findall(r"'promote_default_graph: [^']*'", handler)
    assert messages, "the handler re-raises no message the endpoint can map"
    mapped = [m for m in messages
              if any(code in m for code in _PROMOTE_DEFAULT_ERROR_CODES)]
    assert mapped, (
        "the 23505 handler's message is not in _PROMOTE_DEFAULT_ERROR_CODES, "
        f"so a lost race still surfaces as a 500: {messages}")
    status, detail_code = next(v for k, v in _PROMOTE_DEFAULT_ERROR_CODES.items()
                              if k in mapped[0])
    assert (status, detail_code) == (409, "PROMOTE_CONFLICT"), (
        "a lost race writes nothing, so it must be RETRYABLE (409)")

    # …and the endpoint really does map that text (the behaviour, not the map).
    class _Cp:
        def rpc(self, fn, body, representation=True):
            raise RuntimeError(mapped[0].strip("'"))

    with pytest.raises(PromoteDefaultGraphError) as exc:
        sb_promote(_Cp(), TEAM, NEW_ID)
    assert exc.value.status == 409 and exc.value.code == "PROMOTE_CONFLICT"


# ── 11. The state the move makes reachable: zero live defaults ────────────
# Before this verb nothing ever changed `kind`, so a DELETE could not tombstone
# a default row. After it, "the graph was custom a moment ago" is a statement
# about the READ, not about the row — so the tombstone must carry the predicate
# itself, not rely on the pre-read.

def test_soft_delete_cannot_tombstone_a_graph_that_became_the_default(
        monkeypatch):
    """A DELETE that read `kind='custom'` before the promotion must not tombstone
    the row afterwards.

    FAIL-ON: `soft_delete_graph`'s PATCH used to filter on id/org only, so this
    interleaving left the org with ZERO live defaults — the record then refuses
    every write `no_tenant` forever, the trashed row is not listed by
    `trash_graphs` (kind='custom' only), and `restore_graph` refuses
    kind='default'. Unreachable state, from a race the verb made possible."""
    from tortoise.supabase_control import soft_delete_graph

    fake = FakeControlPlane({"organizations": [], "api_keys": [],
                             "org_memberships": [], "invitations": [],
                             "graphs": []})
    _seed(fake)
    fake.rpc("promote_default_graph",
             {"p_org_id": TEAM, "p_graph_id": NEW_ID}, representation=True)
    assert len(_defaults(fake)) == 1

    real = fake.query
    calls = {"n": 0}

    def _stale_pre_read(table, **kwargs):
        # The DELETE endpoint reads `kind` first; that read happened BEFORE the
        # promotion and so still says `custom`.
        if calls["n"] == 0:
            calls["n"] = 1
            return [{"kind": "custom", "status": "active"}]
        return real(table, **kwargs)

    monkeypatch.setattr(fake, "query", _stale_pre_read)
    assert soft_delete_graph(fake, TEAM, NEW_ID) is False, (
        "the tombstone must be refused once the row is the default")
    monkeypatch.setattr(fake, "query", real)
    assert [g["status"] for g in fake.tables["graphs"]
            if g["id"] == NEW_ID] == ["active"]
    assert len(_defaults(fake)) == 1


# ── 12. Every hosted auth seam carries the namespace the resolver reads ────
# The resolver is only as good as the FIELD the credential carries. A seam that
# omits `graph_namespace` silently keeps the historical open — the demoted graph
# after a promotion — while its record tenant (resolved from the row) names the
# promoted one. That is how the `oat_` class was missed on the first pass.

def test_the_oauth_lane_carries_the_default_namespace(monkeypatch):
    """`resolve_oauth_access_token` must stamp `graph_namespace`.

    FAIL-ON: drop the stamp (or `graph_name` from `oauth._org_row`) and an
    `oat_` MCP credential resolves to `namespace=org_{org_id}` — the graph a
    promotion DEMOTED — while `record_tenant_for` files its rows under the
    promoted id (`default_graph_id` is stamped right beside it).
    """
    from tortoise import oauth

    _hosted(monkeypatch)
    promoted = f"org_{TEAM}_{NEW_ID}"
    fake = FakeControlPlane({"organizations": [], "api_keys": [],
                             "org_memberships": [], "invitations": [],
                             "graphs": []})
    _seed(fake)
    fake.rpc("promote_default_graph",
             {"p_org_id": TEAM, "p_graph_id": NEW_ID}, representation=True)
    assert fake.tables["organizations"][0]["graph_name"] == promoted
    token = "oat_" + "c" * 40
    fake.seed("oauth_access_tokens", [{
        "token_hash": oauth._sha256(token), "client_id": "client-10180",
        "user_id": OWNER, "org_id": TEAM, "scope": "mcp",
        "expires_at": "2099-01-01T00:00:00+00:00", "revoked_at": None,
    }])
    # No live network: the resolver otherwise reaches GoTrue for the owner
    # email (the #4387 egress guard blocks it). Same wiring the #10046 suite
    # uses for this seam.
    from tortoise import hosted_api as _ha
    from tortoise import supabase_control as _sc
    monkeypatch.delenv("SUPABASE_URL", raising=False)
    monkeypatch.setattr(_sc, "is_supabase_enabled", lambda: True)
    monkeypatch.setattr(_sc, "get_control_plane", lambda: fake)

    async def _noop(*a, **kw):
        return None

    monkeypatch.setattr(_ha, "_abuse_post_auth", _noop)
    monkeypatch.setattr(_ha, "_org_node_sync_limits", lambda oid: {})
    org = oauth.resolve_oauth_access_token(fake, token)
    assert org is not None, "the credential did not resolve"
    assert org["graph_namespace"] == promoted, (
        "the OAuth credential must carry the org's DEFAULT namespace")
    assert org["default_graph_id"] == NEW_ID
    # …and the seam the MCP lane reads answers with it.
    assert ha._default_graph_name(org) == promoted


def test_every_hosted_auth_seam_stamps_the_same_field():
    """Source pin for the CLASS: each hosted seam that resolves an org-wide
    credential must put `graph_namespace` on the dict, because the resolver
    reads that field and nothing else.

    FAIL-ON: a new seam (or a reverted stamp) that resolves an org-wide
    credential without it silently keeps the historical open.
    """
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent / "tortoise"
    seams = {
        "supabase_control.py": '"graph_namespace": graph_namespace',
        # ⛔ THE STAMP MOVED OUT OF THE DICT LITERAL (#10452 review F2): the
        # session lane now takes BOTH fields from one `default_graph_for_credential`
        # read, so the assignment is what has to exist — not a `row.get("graph_name")`
        # key in the literal, which is exactly the half that straddled a promotion.
        "hosted_api.py": 'org["graph_namespace"] = (',
        "oauth.py": 'org["graph_namespace"] = _pair_ns or _default_ns',
    }
    for rel, needle in seams.items():
        src = (root / rel).read_text(encoding="utf-8")
        assert needle in src, (
            f"{rel} no longer stamps the org-wide `graph_namespace`: the "
            "default-graph resolver reads that field and would silently open "
            "the demoted graph after a promotion")


def test_the_admission_key_and_the_capture_write_resolve_one_source(monkeypatch):
    """The MCP `tortoise_session_capture` tool builds its own credential dict and
    (because that file is a FROZEN served surface — `tools/surface-guard.py`)
    cannot be changed to carry the default namespace. So the shared impl stamps
    it from the credential the request was ADMITTED with.

    BEHAVIOURAL, not a source grep: the assertions below run the resolver the
    capture impl calls and check the dict it hands the data plane.

    FAIL-ON (#10452 review P2 — the split this pins shut): the dict with NOTHING
    admitted used to be answered by a control-plane READ. That is a SECOND
    instant the ADMISSION KEY can never see — the key is computed before this
    hydration, and it cannot await — so on a promoted org the capture was written
    to the PROMOTED graph while its in-flight bucket named the DEMOTED one: a
    FALSE 409 for a legitimate capture of the graph the bucket names, and TWO
    buckets for the graph actually written (the #3129 silent-loss window),
    which is the whole point of the key (#3365). The two halves now read ONE
    source — `_admitted_default_namespace` — and fall through to the SAME
    historical open, so they agree on every branch.
    """
    _fake_org_row(monkeypatch, f"org_{TEAM}_{NEW_ID}")
    reads: list[str] = []
    real_read = ha._org_default_namespace

    def _counting_read(org_id: str):
        reads.append(org_id)
        return real_read(org_id)

    monkeypatch.setattr(ha, "_org_default_namespace", _counting_read)

    # 1. An org-wide dict with NOTHING admitted cannot be answered at all — and
    #    it must NOT be answered from a second instant.
    got = ha._hydrate_default_namespace({"org_id": TEAM})
    assert "graph_namespace" not in got, got
    assert got["org_id"] == TEAM  # the rest of the dict is untouched
    assert reads == [], (
        "the hydration resolved the default namespace itself — a control-plane "
        "instant the ADMISSION KEY cannot see, so the key and the write can "
        "name different graphs (#10452 review P2)")

    # 1b. …so the key and the write agree: the key's bucket names the very graph
    #     `_data_graph_name` hands the data plane.
    key = ha._capture_session_key({"org_id": TEAM}, "sess")
    assert key == f"{TEAM}:{ha._data_graph_name(got)}:sess", key

    # 1c. NON-VACUITY — the identical dict, ADMITTED with a namespace, hydrates
    #     and keys on THAT namespace. So (1b) is agreement, not a constant.
    from tortoise import mcp_auth

    token = mcp_auth._current_graph_namespace.set(f"org_{TEAM}_{NEW_ID}")
    try:
        carried_out = ha._hydrate_default_namespace({"org_id": TEAM})
        carried_key = ha._capture_session_key({"org_id": TEAM}, "sess")
    finally:
        mcp_auth._current_graph_namespace.reset(token)
    assert carried_out["graph_namespace"] == f"org_{TEAM}_{NEW_ID}"
    assert carried_key == \
        f"{TEAM}:{ha._data_graph_name(carried_out)}:sess", carried_key

    # 2. A dict that ALREADY carries one is returned untouched.
    carried = {"org_id": TEAM, "graph_namespace": f"org_{TEAM}"}
    assert ha._hydrate_default_namespace(dict(carried)) == carried

    # 3. A GRAPH-BOUND dict is untouched: its namespace is a CUSTOM graph's, and
    #    "the default graph" is not the question it asks.
    bound = {"org_id": TEAM, "graph_id": NEW_ID,
             "graph_namespace": f"org_{TEAM}_{NEW_ID}"}
    assert ha._hydrate_default_namespace(dict(bound)) == bound


    # 4. The fix must NOT live in the frozen file: an unconditional stamp there
    #    is a surface change needing owner approval (#3863/#4282).
    from pathlib import Path

    src = (Path(__file__).resolve().parent.parent / "tortoise"
           / "mcp_server.py").read_text(encoding="utf-8")
    bridge = src.split("_gid = _current_graph_id.get()", 1)[1].split(
        'if limits.get("max_points")', 1)[0]
    stamps = [ln for ln in bridge.splitlines()
              if 'org["graph_namespace"]' in ln]
    assert stamps, (
        "the MCP capture bridge stopped stamping `graph_namespace` at all — "
        "that is the graph-BOUND half the frozen tool served before #10180")
    assert all(ln.startswith("        ") for ln in stamps), (
        "tortoise/mcp_server.py serves frozen tools — a top-level (4-space, "
        "UNCONDITIONAL) `org[\"graph_namespace\"]` stamp there is a surface "
        "change needing owner approval (#3863/#4282, tools/surface-guard.py). "
        "It must stay nested under `if _gid:`; put the org-wide fix in "
        "`_hydrate_default_namespace` instead.")


def test_the_mcp_capture_data_half_and_its_record_tenant_are_one_snapshot(monkeypatch):
    """A capture admitted BEFORE a promotion writes the graph it resolved AND
    files its rows under that same graph.

    On this lane the two halves come from two carriers: the DATA half from
    `_hydrate_default_namespace`, the RECORD half from the ambient tenant scope
    `mcp_auth.OrgResolutionMiddleware` installs out of the credential it resolved
    (`record_tenant_for` gives that scope PRECEDENCE over any SDK). A fresh
    control-plane read for the data half is therefore a SECOND instant: inside
    the resolver cache's 60 s TTL it answers the PROMOTED namespace while the
    tenant still names the DEMOTED graph — so the capture writes one graph and
    files every Object / Event / `-closed` row under the other, the
    `derived != measured` split #10025 exists to remove, on the lane agents
    write through.

    FAIL-ON: hydrate from a fresh read (the shape this test was written
    against) and the WRITE half names `org_{TEAM}_{NEW_ID}` while the FILED
    half names OLD_ID — the two assertions below disagree.
    """
    from tortoise import mcp_auth, record_writer

    _hosted(monkeypatch)
    fake = _fake_org_row(monkeypatch, f"org_{TEAM}")       # NOT promoted yet
    # What the request was ADMITTED with: ONE resolved credential dict, whose
    # two halves the MCP middleware stamps together (`_current_graph_namespace`
    # and the #9192 tenant scope).
    admitted = {"org_id": TEAM, "graph_id": None,
                "graph_namespace": f"org_{TEAM}", "default_graph_id": OLD_ID}
    graphs_by_namespace = {f"org_{TEAM}": OLD_ID,
                           f"org_{TEAM}_{NEW_ID}": NEW_ID}

    token = mcp_auth._current_graph_namespace.set(admitted["graph_namespace"])
    try:
        # The promotion commits NOW — inside the resolver's 60 s TTL.
        fake.rpc("promote_default_graph",
                 {"p_org_id": TEAM, "p_graph_id": NEW_ID},
                 representation=True)
        # A FRESH read sees the move. That is the second instant the fix must
        # not straddle, and the reason the assertion below is not vacuous.
        assert ha._org_default_namespace(TEAM) == f"org_{TEAM}_{NEW_ID}"

        hydrated = ha._hydrate_default_namespace({"org_id": TEAM})
        tenant = record_writer.record_tenant_for(admitted,
                                                control_plane_ids=True)
    finally:
        mcp_auth._current_graph_namespace.reset(token)

    assert tenant == (TEAM, OLD_ID), "the ambient tenant is the admitted one"
    data_ns = ha._data_graph_name(hydrated)
    assert graphs_by_namespace[data_ns] == tenant[1], (
        "the graph the capture WRITES and the graph its record rows are FILED "
        f"under must be ONE graph: write={data_ns!r} "
        f"({graphs_by_namespace[data_ns]!r}) vs filed-under={tenant[1]!r}")

    # ── …and the same rule the other way: once the credential is re-resolved
    # (after the TTL) BOTH halves move together. The fix must not pin the
    # capture to the demoted graph.
    refreshed = {**admitted, "graph_namespace": f"org_{TEAM}_{NEW_ID}",
                 "default_graph_id": NEW_ID}
    token = mcp_auth._current_graph_namespace.set(refreshed["graph_namespace"])
    try:
        hydrated = ha._hydrate_default_namespace({"org_id": TEAM})
        tenant = record_writer.record_tenant_for(refreshed,
                                                control_plane_ids=True)
    finally:
        mcp_auth._current_graph_namespace.reset(token)
    assert graphs_by_namespace[ha._data_graph_name(hydrated)] == tenant[1] \
        == NEW_ID


def test_the_capture_admission_key_names_the_graph_the_capture_opens(monkeypatch):
    """The in-flight capture KEY and the capture's OPEN must describe ONE graph.

    `_capture_session_key` scopes an in-flight capture by tenant AND by "the
    graph the capture will ACTUALLY write to" (#3365). The MCP
    `tortoise_session_capture` tool hands the impl a dict with no
    `graph_namespace` (it is frozen — `tools/surface-guard.py`), and the WRITE
    resolves that field inside `_hydrate_default_namespace`; the KEY is computed
    before that hydration, so it must resolve the same value from the same
    source or the two describe different graphs.

    FAIL-ON: keying the bare dict on a PROMOTED org lands the key in the DEMOTED
    graph's bucket (`org_{org_id}`) while the capture writes the promoted one.
    Both halves of the #3365 class follow: a FALSE 409 (a graph-bound key bound
    to the demoted graph shares that bucket, so a legitimate capture of another
    graph is refused) and a reopened #3129 SILENT-LOSS window (one session
    captured through two lanes on ONE physical graph keys into two buckets, so
    both pass admission and the second is served a 0-extract replay).
    """
    from tortoise import mcp_auth

    _hosted(monkeypatch)

    mcp_wide = {"org_id": TEAM}                    # what the MCP tool builds
    rest_wide = {"org_id": TEAM,                   # what the REST seam builds
                 "graph_namespace": f"org_{TEAM}_{NEW_ID}"}
    bound_demoted = {"org_id": TEAM, "graph_id": OLD_ID,
                     "graph_namespace": f"org_{TEAM}"}
    bound_custom = {"org_id": TEAM, "graph_id": OTHER_ID,
                    "graph_namespace": f"org_{TEAM}_{OTHER_ID}"}

    # The credential this request was ADMITTED with is the PROMOTED one.
    token = mcp_auth._current_graph_namespace.set(f"org_{TEAM}_{NEW_ID}")
    try:
        mcp_key = ha._capture_session_key(mcp_wide, "sess")
        rest_key = ha._capture_session_key(rest_wide, "sess")
        custom_key = ha._capture_session_key(bound_custom, "sess")
    finally:
        mcp_auth._current_graph_namespace.reset(token)

    # (1) key == write. The org-wide MCP capture writes the PROMOTED graph, and
    #     its key says so — so it lands in the SAME bucket as the equivalent
    #     org-wide REST credential, which is the graph two lanes must share.
    assert mcp_key == f"{TEAM}:org_{TEAM}_{NEW_ID}:sess", (
        "the admission key must name the graph the capture will WRITE "
        f"(the promoted default), got {mcp_key!r}")
    assert mcp_key == rest_key, (
        "two org-wide captures of one session on the SAME physical graph must "
        f"share one bucket — got {mcp_key!r} vs {rest_key!r}")

    # (2) NO FALSE 409: a graph-bound key bound to the DEMOTED graph is a
    #     DIFFERENT graph, so it must not collide with the promoted capture.
    assert ha._capture_session_key(bound_demoted, "sess") != mcp_key, (
        "a demoted-graph bucket must not refuse a promoted-graph capture")

    # (3) NON-VACUITY: with NOTHING carried (a transport that resolved no
    #     credential) the same dict keeps the historical bucket, so (1) is
    #     discriminating rather than a constant, and no org is moved by accident.
    assert ha._capture_session_key(mcp_wide, "sess") == \
        f"{TEAM}:org_{TEAM}:sess"

    # (4) NOT WIDENED onto a custom graph: a GRAPH-BOUND key answers with ITS
    #     own namespace whatever the ambient credential is — the #2023 guard
    #     that keeps org-level state out of a caller's own graph.
    assert custom_key == f"{TEAM}:org_{TEAM}_{OTHER_ID}:sess", custom_key


# ── 13. The org-id-only lanes reuse the credential — no read, one answer ────
# Round 2 of the review found the request lanes still reaching the READ form:
# `_maybe_apply_completion` (every capture) and the onboarding projection/PATCH
# both hold only an `org_id`, so each paid a control-plane read on the event loop
# — and on a read failure wrote into the DEMOTED graph. The auth seam now
# publishes the resolved value for the request and they consume it.

def test_the_org_id_only_lanes_reuse_the_requests_own_answer(monkeypatch):
    """`_org_sdk(org_id)` must not read when THIS request already resolved the
    credential, and must open the graph that credential named.

    FAIL-ON: drop the hint (or read before consulting it) and every capture's
    completion gate and every onboarding PATCH pays a synchronous PostgREST read
    on the loop, whose failure path writes onboarding status into the DEMOTED
    graph while the capture's points went to the promoted one."""
    _hosted(monkeypatch)

    class _Unreadable:
        """A control plane that RAISES: any read shows up as the fallback."""

        def query(self, *a, **k):
            raise RuntimeError("control plane unreadable (test)")

    monkeypatch.setattr("tortoise.supabase_control.get_control_plane",
                        lambda: _Unreadable())
    calls = _capture_make_sdk(monkeypatch)

    # The auth seam publishes; the lane consumes — no read, promoted graph.
    token = ha._resolved_default_namespace.set(None)
    try:
        ha._publish_default_namespace(_credential())
        ha._org_sdk(TEAM)                   # e.g. _org_proj / _graph_available
        assert _gate_builds(calls) == [{"graph_name": f"org_{TEAM}_{NEW_ID}"}]

        # The hint is ORG-scoped: a different org in the same context falls back
        # to the read (here unreadable → the historical open), never to this
        # org's graph.
        calls.clear()
        ha._org_sdk(OTHER_TEAM)
        assert _gate_builds(calls) == [{"namespace": OTHER_TEAM}]
    finally:
        ha._resolved_default_namespace.reset(token)


def test_a_graph_bound_credential_publishes_no_default_namespace(monkeypatch):
    """A graph-bound credential's `graph_namespace` is a CUSTOM graph's — and it
    passes the `org_{org_id}_` shape test, so a "default graph" consumer that
    took it would evaluate and write org-level state (the capture completion
    gate, the onboarding projection) into the caller's own graph while every
    org-level reader looked at the org's default.

    FAIL-ON: publish unconditionally and `_org_default_namespace` answers the
    caller's custom namespace for a never-promoted org — the R1 regression, on
    the graph-bound capture path (`POST /v1/sessions` admits those keys, and
    `_maybe_apply_completion` runs on every capture)."""
    _hosted(monkeypatch)
    calls = _capture_make_sdk(monkeypatch)
    fake = _fake_org_row(monkeypatch, f"org_{TEAM}")   # NEVER promoted

    token = ha._resolved_default_namespace.set(None)
    try:
        ha._publish_default_namespace(
            _credential(graph_id=NEW_ID,
                        graph_namespace=f"org_{TEAM}_{NEW_ID}"))
        # Nothing published for a bound credential → the org's default is read,
        # not the caller's binding.
        assert ha._resolved_default_namespace.get() is None
        ha._org_sdk(TEAM)
        assert _gate_builds(calls) == [{"namespace": TEAM}], (
            "an org-level lane must open the org's DEFAULT graph, never the "
            "graph-bound credential's own graph")
    finally:
        ha._resolved_default_namespace.reset(token)
    assert fake is not None


def test_the_event_sweep_takes_the_namespace_from_its_enumeration():
    """The retention sweep must not pay a read per org: `graph_name` rides the
    page it already walks, and the parse must KEEP the column.

    FAIL-ON: the enumeration fetched `graph_name` and dropped it when building
    the dict, so `_org_sdk(..., namespace=None)` took the READ branch for every
    org every hour — and on a read failure purged the DEMOTED graph's events."""
    from pathlib import Path

    src = (Path(__file__).resolve().parent.parent / "tortoise"
           / "hosted_api.py").read_text(encoding="utf-8")
    assert '"organizations", select=["id", "name", "graph_name"]' in src
    assert 'parsed.append({"org_id": rid, "name": r.get("name"),' in src, (
        "the enumeration must carry graph_name into the dict the sweep reads")
    # …and the sweep passes it, so no read is needed.
    assert '_org_sdk(org["org_id"], namespace=org.get("graph_name"))' in src


# ── 14. The lanes that build their OWN SDK open and file from ONE read ─────
# The five lanes below resolve the graph they OPEN (the org's default
# namespace) and the tenant they FILE UNDER (that same row's id). Asked as two
# reads, the pair is two instants — and `promote_default_graph` commits both
# facts in one transaction, so a promotion landing between them leaves the job
# writing the graph the promotion DEMOTED while every Object / Event / `-closed`
# row it mints names the graph the promotion PROMOTED. That is the
# `derived != measured` split #10025 exists to remove, re-created by the verb
# #10180 adds. `_org_default_graph` answers both from ONE `public.graphs` read.

_TWO_ANSWER_LANES = ("_run_indexing", "_run_docs_indexing",
                     "_run_onboarding_seed", "_run_starter_seed",
                     "_relink_sessions_after_index")


def test_the_default_graph_pair_is_read_at_one_instant(monkeypatch):
    """A promotion committing between the two reads SPLITS a lane; one read
    cannot.

    The race is driven deterministically: the fake fires a real
    `promote_default_graph` immediately after answering the FIRST `graphs` read
    — i.e. exactly between read #1 (name) and read #2 (id) of the pre-fix shape.

    FAIL-ON (measured by the non-vacuity half below): with the pair resolved by
    two reads, the namespace says "not moved" (`namespace=org_id`, the DEMOTED
    graph) while the tenant says NEW_ID (the PROMOTED graph) — the lane then
    writes one graph and files the rows under the other, permanently.
    """
    fake = _fake_org_row(monkeypatch, f"org_{TEAM}")
    orig_query = fake.query
    fired: list[bool] = []
    def _query(table, **kw):
        rows = orig_query(table, **kw)
        # Fire on the FIRST control-plane read of EITHER table: the interesting
        # instant is "a promotion commits after the first answer and before a
        # second could be asked". One read ⇒ both answers are from it; two reads
        # ⇒ the name is pre-promotion and the id is post.
        if table in ("organizations", "graphs") and not fired:
            fired.append(True)
            # The promotion commits NOW — after this read answered.
            fake.rpc("promote_default_graph",
                     {"p_org_id": TEAM, "p_graph_id": NEW_ID},
                     representation=True)
        return rows

    monkeypatch.setattr(fake, "query", _query)
    token = ha._resolved_default_namespace.set(None)
    try:
        moved, tenant = ha._org_default_graph(TEAM)
    finally:
        ha._resolved_default_namespace.reset(token)
    assert fired, "the fake never served a `graphs` read — nothing was raced"
    assert (moved, tenant) in ((None, OLD_ID),
                               (f"org_{TEAM}_{NEW_ID}", NEW_ID)), (
        "the namespace a lane OPENS and the tenant it FILES UNDER must describe "
        "the same default row: got "
        f"{(moved, tenant)!r} — that pair is a graph/data split (#10025)")

    # ── NON-VACUITY: the PRE-FIX two-read shape still splits on this fixture,
    # so the assertion above is discriminating rather than descriptive. Rebuilt
    # on a fresh control plane because the promotion above already moved it.
    from tortoise.supabase_control import default_graph_id_for

    two = _fake_org_row(monkeypatch, f"org_{TEAM}")
    name_before = ha._org_default_namespace(TEAM)          # read #1
    two.rpc("promote_default_graph",
            {"p_org_id": TEAM, "p_graph_id": NEW_ID},
            representation=True)                          # the commit
    tenant_after = default_graph_id_for(two, TEAM)        # read #2
    assert (name_before, tenant_after) == (None, NEW_ID), (
        "the fixture no longer reproduces the split — the test above would be "
        f"vacuous. got {(name_before, tenant_after)!r}")


def test_the_bind_takes_a_pre_resolved_tenant_without_reading(monkeypatch):
    """`default_graph_id=` skips the read, including when it is ``None``.

    FAIL-ON: ignore the pre-resolved id and the lane pays a SECOND read for an
    answer it already has — the read that straddles the promotion in the test
    above. A ``None`` must also skip the read: it is "no row was nameable, bind
    nothing" (fail-closed `no_tenant`), not "go read and hope".
    """
    _hosted(monkeypatch)

    class _Boom:
        def query(self, *a, **k):
            pytest.fail("a pre-resolved tenant must not read the control plane")

    monkeypatch.setattr("tortoise.supabase_control.get_control_plane",
                        lambda: _Boom())
    installed: list[tuple] = []

    class _Sdk:
        def _bind_record_tenant(self, *a):
            installed.append(a)

    ha._bind_default_graph_record_tenant(_Sdk(), TEAM, default_graph_id=NEW_ID)
    assert installed == [(TEAM, NEW_ID)], installed
    ha._bind_default_graph_record_tenant(_Sdk(), TEAM, default_graph_id=None)
    assert installed == [(TEAM, NEW_ID)], (
        "a None pre-resolved id must bind NOTHING (never a guess)")


def test_the_default_graph_pair_comes_from_the_request_own_credential(monkeypatch):
    """`_org_default_graph`'s HINT branch — the REQUEST path.

    A lane reached from an authenticated request resolves the pair from the
    credential that request was ADMITTED with (`_publish_default_namespace`), so
    it pays no control-plane read and cannot disagree with the graph the data
    plane opened for the same request. This is the branch the other pair tests
    do NOT take: `test_the_default_graph_pair_is_read_at_one_instant` clears the
    contextvar first, so it pins the READ shape only, and the hint branch (the
    one every request-path lane traverses) had no direct test.

    FAIL-ON: drop the hint branch and a request admitted against the PROMOTED
    graph resolves the DEMOTED one — the graph/data split `_org_default_graph`
    exists to remove — which the non-vacuity half below measures on this very
    fixture (the read answers `(None, OLD_ID)` where the credential said
    `(org_{TEAM}_{NEW_ID}, NEW_ID)`).
    """
    _hosted(monkeypatch)
    fake = _fake_org_row(monkeypatch, f"org_{TEAM}")   # org row: NEVER promoted
    reads: list[str] = []
    orig_query = fake.query

    def _query(table, **kw):
        reads.append(table)
        return orig_query(table, **kw)

    monkeypatch.setattr(fake, "query", _query)
    token = ha._resolved_default_namespace.set(None)
    try:
        ha._publish_default_namespace(_credential(default_graph_id=NEW_ID))
        assert ha._org_default_graph(TEAM) == (f"org_{TEAM}_{NEW_ID}", NEW_ID)
        assert reads == [], (
            "a request-resolved credential must not cost a control-plane read — "
            f"the pair came from the credential, yet {reads!r} was read")

        # The hint is ORG-scoped: another org in the same context must read its
        # own answer, never inherit this org's promoted graph.
        reads.clear()
        assert ha._org_default_graph(OTHER_TEAM) == (None, None)
        assert reads, "a different org must not be served by this org's hint"
    finally:
        ha._resolved_default_namespace.reset(token)

    # ── NON-VACUITY: with the hint cleared, this fixture's read path answers
    # the DEMOTED pair — so the assertions above are discriminating rather than
    # descriptive. (One instant per answer; two statements are two instants,
    # which is why the pair comes from one row or from one credential.)
    assert ha._org_default_graph(TEAM) == (None, OLD_ID)


def test_every_default_graph_lane_resolves_both_answers_once():
    """Source pin for the CLASS, AST-based (not a grep of one lane).

    Each of the five lanes that build their own SDK must resolve the pair
    through `_org_default_graph` — and hand the tenant to the bind — so a new
    lane that copies `_org_default_namespace(...)` + `_bind_default_graph_record_tenant(...)`
    (the pre-fix spelling, which reds the test above) cannot pass unnoticed.

    FAIL-ON: reintroduce the two-read spelling in any of these lanes and this
    names it.
    """
    import ast
    from pathlib import Path

    tree = ast.parse((Path(__file__).resolve().parent.parent / "tortoise"
                      / "hosted_api.py").read_text(encoding="utf-8"))
    fns = {n.name: n for n in ast.walk(tree)
           if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
    for lane in _TWO_ANSWER_LANES:
        assert lane in fns, f"{lane} is gone — update this pin's inventory"
        calls = [c for c in ast.walk(fns[lane]) if isinstance(c, ast.Call)]
        callees = {getattr(c.func, "id", None) for c in calls}
        assert "_org_default_graph" in callees, (
            f"{lane} no longer resolves the default graph's name AND tenant "
            "from one read (`_org_default_graph`) — two reads straddle a "
            "promotion and split the graph it writes from the rows it files")
        assert "_org_default_namespace" not in callees, (
            f"{lane} still resolves the default NAMESPACE on its own — that is "
            "the read the promotion straddles; take the pair from "
            "`_org_default_graph`")
        binds = [c for c in calls
                 if getattr(c.func, "id", None) ==
                 "_bind_default_graph_record_tenant"]
        assert binds, f"{lane} no longer binds the default-graph tenant"
        assert any(k.arg == "default_graph_id" for k in binds[0].keywords), (
            f"{lane} binds without handing over the tenant it just read — the "
            "bind then READS again, which is the split")


# ── 14b. …and the CREDENTIAL lanes take the same pair from one read ────────
# §14's argument, applied to the three resolvers that build the DICT every
# request lane consumes. They carried the namespace from the `organizations`
# row and the id from a later `public.graphs` read — two statements, two
# snapshots — so a promotion committing between them handed the credential the
# DEMOTED namespace with the PROMOTED id (#10452 review F2).
_CREDENTIAL_PAIR_LANES = (
    ("supabase_control.py", "resolve_api_key"),
    ("hosted_api.py", "_session_user_org"),
    ("oauth.py", "resolve_oauth_access_token"),
)


def test_the_credential_pair_describes_one_graph(monkeypatch):
    """An org-wide API KEY's `(graph_namespace, default_graph_id)` name ONE row.

    The race is driven deterministically: the fake fires a real
    `promote_default_graph` immediately after answering the FIRST
    `organizations`/`graphs` read, i.e. exactly between read #1 (the namespace,
    off the org row) and read #2 (the id, off `public.graphs`) of the pre-fix
    shape.

    FAIL-ON: with the pair resolved by two reads this credential opens the
    DEMOTED graph (`org_{TEAM}`) while `record_tenant_for` files every row under
    the PROMOTED graph (`NEW_ID`) — the graph/data split #10025 exists to
    remove, on the credential class with the most production instances. The
    non-vacuity half below measures that split on this very fixture.
    """
    from tortoise.auth import lookup_hash
    from tortoise.supabase_control import default_graph_id_for, resolve_api_key

    key = "tt_10180pair0123456789"

    def _key_row() -> dict:
        return {"id": "key-10180", "org_id": TEAM,
                "lookup_hash": lookup_hash(key), "key_prefix": key[:10],
                "created_via": "bootstrap", "created_by": "user-1",
                "expires_at": None, "revoked_at": None}

    fake = _fake_org_row(monkeypatch, f"org_{TEAM}")   # org row: NEVER promoted
    fake.seed("api_keys", [_key_row()])
    orig_query = fake.query
    fired: list[bool] = []

    def _query(table, **kw):
        rows = orig_query(table, **kw)
        if table in ("organizations", "graphs") and not fired:
            fired.append(True)
            # The promotion commits NOW — after this read answered and before
            # the next could be asked.
            fake.rpc("promote_default_graph",
                     {"p_org_id": TEAM, "p_graph_id": NEW_ID},
                     representation=True)
        return rows

    monkeypatch.setattr(fake, "query", _query)
    cred = resolve_api_key(fake, key)
    assert fired, "the fake never served an organizations/graphs read — nothing was raced"
    assert (cred["graph_namespace"], cred["default_graph_id"]) in (
        (f"org_{TEAM}", OLD_ID), (f"org_{TEAM}_{NEW_ID}", NEW_ID)), (
        "the namespace this credential OPENS and the tenant it FILES UNDER must "
        "describe the same default row: got "
        f"{(cred['graph_namespace'], cred['default_graph_id'])!r} — that pair "
        "is a graph/data split (#10025)")

    # ── NON-VACUITY: the PRE-FIX two-read shape still splits on this fixture,
    # so the assertion above is discriminating rather than descriptive. Rebuilt
    # on a fresh control plane because the promotion above already moved it.
    two = _fake_org_row(monkeypatch, f"org_{TEAM}")
    name_before = f"org_{TEAM}"                      # read #1: the org row
    two.rpc("promote_default_graph",
            {"p_org_id": TEAM, "p_graph_id": NEW_ID},
            representation=True)                     # the commit
    tenant_after = default_graph_id_for(two, TEAM)   # read #2: public.graphs
    assert (name_before, tenant_after) == (f"org_{TEAM}", NEW_ID), (
        "the fixture no longer reproduces the split — the test above would be "
        f"vacuous. got {(name_before, tenant_after)!r}")


def test_every_credential_resolver_takes_the_default_pair_from_one_read():
    """Source pin for the CLASS: all THREE credential resolvers, AST-based.

    The API-key, SESSION/JWT and OAuth resolvers are three copies of one
    question, and the pair they stamp is the pair a request's data plane and its
    record both consume — so none of them may take half the answer from the org
    row and half from `public.graphs`.

    FAIL-ON: revert any of them to `default_graph_id_for_credential` (or a bare
    `default_graph_id_for` / `default_graph_row_for`) and that lane reds here
    even if its own behaviour test is out of scope for the shard that ran it.
    """
    import ast
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent / "tortoise"
    halves = {"default_graph_id_for_credential", "default_graph_id_for",
              "default_graph_row_for"}
    for rel, fn_name in _CREDENTIAL_PAIR_LANES:
        tree = ast.parse((root / rel).read_text(encoding="utf-8"))
        fns = {n.name: n for n in ast.walk(tree)
               if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
        assert fn_name in fns, f"{rel}::{fn_name} is gone — update this pin"
        callees = {getattr(c.func, "id", None) or getattr(c.func, "attr", None)
                   for c in ast.walk(fns[fn_name]) if isinstance(c, ast.Call)}
        assert "default_graph_for_credential" in callees, (
            f"{rel}::{fn_name} no longer takes the default graph's namespace AND "
            "id from one read (`default_graph_for_credential`) — two reads "
            "straddle a promotion and split the graph it opens from the rows "
            "it files")
        assert not (callees & halves), (
            f"{rel}::{fn_name} reads half the pair on its own "
            f"({sorted(callees & halves)}) — that is a SECOND read of a "
            "fact the pair already answers in one")


# ── 15. No SDK is constructed inside a CONTROL-PLANE worker pool (#7500) ────
# `_cp_offload` submits to a POOLED worker (`control_plane_worker(pool).submit`)
# WITHOUT copying the caller's context (cpython#78195), so an `_make_sdk` built
# there resolves its store path from the thread's stale INHERITED stamp once the
# pool reuses it — the job then writes a store the test's reader never looks at
# (tortoise#7500, measured as 3 reds under #4645). The READ may ride the worker;
# the CONSTRUCTION stays on the loop. `_graph_offload` and `asyncio.to_thread`
# DO copy the caller's context (`contextvars.copy_context()`), which is why
# `_data_sdk`'s construction is legitimately off-loaded through them.

_CP_WORKER_SDK_BUILDERS = ("_make_sdk", "_org_sdk", "_org_sdk_from_name",
                           "_org_sdk_for_credential", "_data_sdk")


def test_no_sdk_is_constructed_inside_a_control_plane_worker():
    """AST pin over EVERY `_cp_offload` call in `hosted_api`.

    FAIL-ON: `sdk = await _cp_offload(lambda: _org_sdk(org_id), op="org_sdk")`
    — the spelling this PR shipped in `import_org` — builds `_make_sdk` inside
    a pooled worker, i.e. the #7500 shape whose measured signature is a job
    writing a store its reader never reads, and it is precisely the placement
    `_org_sdk_from_name`'s docstring forbids while the other lanes (the
    indexing runners) get it right. The fix off-loads only the READ
    (`_org_default_namespace`) and builds with `_org_sdk_from_name` on the loop.
    """
    import ast
    from pathlib import Path

    tree = ast.parse((Path(__file__).resolve().parent.parent / "tortoise"
                      / "hosted_api.py").read_text(encoding="utf-8"))

    def _callee(node):
        return getattr(node, "id", None) or getattr(node, "attr", None)

    scanned = 0
    offenders: list[tuple[str, str]] = []
    for fn in ast.walk(tree):
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for call in ast.walk(fn):
            if not isinstance(call, ast.Call) \
                    or _callee(call.func) != "_cp_offload":
                continue
            scanned += 1
            built = sorted({_callee(n.func) for n in ast.walk(call)
                            if isinstance(n, ast.Call)}
                           & set(_CP_WORKER_SDK_BUILDERS))
            if built:
                offenders.append((fn.name, ",".join(built)))
    assert scanned >= 40, (
        f"only {scanned} `_cp_offload` calls were scanned — this pin is not "
        "seeing the surface it guards (an empty/vacuous match would pass)")
    assert not offenders, (
        f"{offenders} construct an SDK inside `_cp_offload`'s POOLED worker. "
        "That pool does not copy the context, so `_make_sdk` resolves its store "
        "path from the thread's stale stamp and the job writes a store its "
        "reader never reads (#7500). Off-load the READ and build on the loop "
        "with `_org_sdk_from_name`.")


# ── 9. The org's onboarding record follows the move (#10180, review P2) ────
#
# :OnboardingState + its COMPLETED_STEP edges are the ONE org-level record kept
# INSIDE a default graph, and every org-level reader in this change now opens
# the PROMOTED default. A move that left the record behind serves
# `flow_defaults()` over an org that had completed — onboarding re-opens, the
# tool group is re-exposed to agents, the `fork`/`compact` choice is lost — so
# the verb carries it and reports the outcome.

_OLD_NS = f"org_{TEAM}"
_NEW_NS = f"org_{TEAM}_{NEW_ID}"
_COMPLETE_STEPS = ("team-named", "harness-connected", "first-points-filed",
                   "decide-completed")


def _onboarding_state():
    from tortoise.onboarding import state as _os
    return _os


def _seed_onboarding(namespace: str, *, steps=_COMPLETE_STEPS,
                     status: str | None = None, fork: str | None = None,
                     compact: bool = False) -> None:
    """Write a REAL OnboardingState into `namespace` (the embedded lane)."""
    _os = _onboarding_state()
    sdk = ha._make_sdk(graph_name=namespace)
    try:
        proj = sdk._get_proj()
        _os.ensure_onboarding_state_node(proj, TEAM, fork=fork, compact=compact)
        if fork is not None:
            # `ensure_onboarding_state_node` sets the flow keys ON CREATE only,
            # so seeding a fork into a graph that already holds a node (the
            # second promotion of a chain) must go through the real fork WRITER
            # or the seed would silently be a no-op. (#14907 stage 6 retired the
            # word "set-once" — this writer is `CHANGEABLE_WHILE_OPEN` now; the
            # seed relies on a narrower fact — the node carried into this chain has
            # `fork = NULL`, so the writer's `set` arm always stores the value. Its
            # CONFLICT arm persists no NEW value (the SET is still issued —
            # `SET n.fork = CASE … ELSE n.fork END`, with the code's own note on why
            # both non-null arms are spelled out), so "the writer always writes what
            # you asked" would be the over-broad claim this correction replaced.)
            _os.write_fork(proj, TEAM, fork)
        for step in steps:
            _os.write_completed_step(proj, TEAM, step)
        if status is not None:
            _os.write_status(proj, TEAM, status)
    finally:
        sdk.close()


def _read_onboarding(namespace: str) -> dict | None:
    _os = _onboarding_state()
    sdk = ha._make_sdk(graph_name=namespace)
    try:
        proj = sdk._get_proj()
        node = _os.read_onboarding_node(proj, TEAM)
        return None if node is None else {
            **node, "completed_steps": _os.completed_steps(proj, TEAM)}
    finally:
        sdk.close()


def test_the_promotion_carries_the_orgs_onboarding_record(sb):
    """FAIL-ON (the P2 this pins): the record stays in the DEMOTED graph, so the
    projection — which now opens the promoted default — serves `flow_defaults()`
    and `onboarding_complete` falls back to the legacy jsonb flag, i.e. a
    promotion silently re-opens onboarding for an org the gate documents as
    MONOTONIC."""
    tc, _, _ = sb
    _seed_onboarding(_OLD_NS, steps=_COMPLETE_STEPS, status="complete",
                     fork="build")
    before = ha._get_onboarding_projection(TEAM)
    assert before["onboarding_complete"] is True, before
    assert before["fork"] == "build"

    _as_session()
    r = tc.post(f"/v1/graphs/{NEW_ID}/promote?org_id={TEAM}")
    assert r.status_code == 200, r.text
    carried = r.json()["onboarding_state"]
    assert carried == {"migrated": True, "reason": "copied", "from": _OLD_NS,
                       "to": _NEW_NS, "steps": len(_COMPLETE_STEPS),
                       "status": "complete",
                       # no `org_subject_id` seeded, so there is no anchor to
                       # carry — reported rather than silently omitted
                       # (`test_the_carried_anchor_is_the_orgs_identity...`
                       # pins the seeded case).
                       "subject_anchor": "absent"}, carried

    # The new default graph really holds the record ...
    node = _read_onboarding(_NEW_NS)
    assert node is not None
    assert node["status"] == "complete"
    assert node["fork"] == "build"
    assert sorted(node["completed_steps"]) == sorted(_COMPLETE_STEPS)

    # ... and the surface the agent/dashboard read follows it, unchanged.
    after = ha._get_onboarding_projection(TEAM)
    assert after["onboarding_complete"] is True, after
    assert after["status"] == "complete"
    assert after["fork"] == "build"
    assert sorted(after["completed_steps"]) == sorted(_COMPLETE_STEPS)
    # The old graph is untouched: the move copies, it does not steal.
    assert _read_onboarding(_OLD_NS) is not None


def test_the_carry_is_a_union_so_a_partial_record_never_regresses(sb):
    """A target that already holds a node keeps the more-advanced state: status
    is monotonic (`complete` never regresses) and steps only ever GAIN."""
    tc, _, _ = sb
    _seed_onboarding(_OLD_NS, steps=_COMPLETE_STEPS, status="complete")
    _seed_onboarding(_NEW_NS, steps=("harness-connected",), fork="build")

    _as_session()
    r = tc.post(f"/v1/graphs/{NEW_ID}/promote?org_id={TEAM}")
    assert r.status_code == 200, r.text
    node = _read_onboarding(_NEW_NS)
    assert node["status"] == "complete", node
    assert set(node["completed_steps"]) >= set(_COMPLETE_STEPS)


def test_the_promotion_of_an_org_that_never_onboarded_says_so(sb):
    """No node in the previous default → nothing to carry, and the response says
    `absent` rather than implying a migration that never happened."""
    tc, _, _ = sb
    _as_session()
    r = tc.post(f"/v1/graphs/{NEW_ID}/promote?org_id={TEAM}")
    assert r.status_code == 200, r.text
    assert r.json()["onboarding_state"] == {
        "migrated": False, "reason": "absent", "from": _OLD_NS,
        "to": _NEW_NS, "steps": 0, "status": None}
    assert _read_onboarding(_NEW_NS) is None


def test_re_promoting_the_current_default_repairs_a_stranded_record(
        sb, monkeypatch):
    """The pre-fix state, reproduced: a move whose carry did not run leaves the
    record behind and the projection loses it (asserted FIRST — that is the
    non-vacuity half). Re-promoting the CURRENT default is the repair lever: the
    idempotent arm carries from the most-advanced listed candidate."""
    tc, _, _ = sb
    _seed_onboarding(_OLD_NS, steps=_COMPLETE_STEPS, status="complete")
    real_carry = ha._carry_onboarding_state
    monkeypatch.setattr(ha, "_carry_onboarding_state", lambda *_a, **_k: {
        "migrated": False, "reason": "carry_failed", "from": None,
        "to": None, "steps": 0, "status": None})
    _as_session()
    r = tc.post(f"/v1/graphs/{NEW_ID}/promote?org_id={TEAM}")
    assert r.status_code == 200, r.text
    assert r.json()["onboarding_state"]["reason"] == "carry_failed"
    stranded = ha._get_onboarding_projection(TEAM)
    assert stranded["completed_steps"] == [], stranded
    assert stranded["onboarding_complete"] is False, stranded

    monkeypatch.setattr(ha, "_carry_onboarding_state", real_carry)
    r = tc.post("/v1/graphs/default/promote?org_id=" + TEAM)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["already_default"] is True
    assert body["onboarding_state"]["migrated"] is True
    assert body["onboarding_state"]["from"] == _OLD_NS
    repaired = ha._get_onboarding_projection(TEAM)
    assert repaired["onboarding_complete"] is True, repaired
    assert sorted(repaired["completed_steps"]) == sorted(_COMPLETE_STEPS)

    # Idempotent in the other direction: the node is now PRESENT, so a further
    # promote writes nothing and says so.
    r = tc.post("/v1/graphs/default/promote?org_id=" + TEAM)
    assert r.json()["onboarding_state"]["reason"] == "already_present"
    assert _read_onboarding(_NEW_NS)["status"] == "complete"


def test_a_failed_registry_probe_is_not_reported_as_nothing_to_carry(
        sb, monkeypatch):
    """#10452 review P2: the idempotent REPAIR arm is the ONLY recovery path a
    failed carry has, and the registry probe behind it is TRI-STATE. Collapsing
    a failed probe (`None` = "could not look") into an empty listing (`set()` =
    "the server lists no graph") reported `no_source` — "nothing to carry", the
    verdict the runbook tells an operator to accept without acting — over a
    probe that never looked, while the record was still stranded in the
    DEMOTED graph. The two states need opposite operator actions, and this
    receipt is the only evidence a caller ever gets.

    FAIL-ON: `listed = _registry_existing_graphs() or set()` (the pre-fix
    shape) answers `no_source` at the second promote, where this asserts
    `probe_failed` — and the retry half below is then unreachable."""
    tc, _, _ = sb
    _seed_onboarding(_OLD_NS, steps=_COMPLETE_STEPS, status="complete")
    # Strand the record exactly as a real failed carry does (the pre-fix state
    # the sibling repair test reproduces): the move commits, the carry does not.
    real_carry = ha._carry_onboarding_state
    monkeypatch.setattr(ha, "_carry_onboarding_state", lambda *_a, **_k: {
        "migrated": False, "reason": "carry_failed", "from": None,
        "to": None, "steps": 0, "status": None})
    _as_session()
    r = tc.post(f"/v1/graphs/{NEW_ID}/promote?org_id={TEAM}")
    assert r.status_code == 200, r.text
    assert r.json()["onboarding_state"]["reason"] == "carry_failed"
    monkeypatch.setattr(ha, "_carry_onboarding_state", real_carry)
    assert _read_onboarding(_NEW_NS) is None

    # The recovery attempt runs while the registry probe CANNOT look.
    real_probe = ha._registry_existing_graphs
    monkeypatch.setattr(ha, "_registry_existing_graphs", lambda: None)
    r = tc.post("/v1/graphs/default/promote?org_id=" + TEAM)
    assert r.status_code == 200, r.text
    state = r.json()["onboarding_state"]
    assert state["reason"] == "probe_failed", state
    assert state["migrated"] is False
    # Nothing was written on the arm that could not look, and the record is
    # still where it was — so the receipt says RETRY, not "fine".
    assert _read_onboarding(_NEW_NS) is None
    assert _read_onboarding(_OLD_NS)["status"] == "complete"

    # The retry the runbook's `probe_failed` row prescribes, once the probe
    # answers again: the repair converges and nothing is lost.
    monkeypatch.setattr(ha, "_registry_existing_graphs", real_probe)
    r = tc.post("/v1/graphs/default/promote?org_id=" + TEAM)
    assert r.status_code == 200, r.text
    assert r.json()["onboarding_state"]["reason"] == "copied"
    assert r.json()["onboarding_state"]["from"] == _OLD_NS
    assert _read_onboarding(_NEW_NS)["status"] == "complete"


def test_the_existence_gate_follows_a_promoted_default(monkeypatch):
    """The projection's existence verdict is about the org's DEFAULT namespace,
    not `org_{org_id}`: the demoted graph is an ordinary custom graph and can be
    deleted, and keying on the historical name would then serve `flow_defaults`
    over a present graph."""
    _hosted(monkeypatch)
    monkeypatch.setattr(ha, "_org_default_namespace", lambda _oid: _NEW_NS)
    assert ha._graph_has_org_namespace(TEAM, listed={_NEW_NS}) is True
    assert ha._graph_has_org_namespace(TEAM, listed={_OLD_NS}) is False
    # An unpromoted org keeps the historical answer (both tenant prefixes).
    monkeypatch.setattr(ha, "_org_default_namespace", lambda _oid: None)
    assert ha._graph_has_org_namespace(TEAM, listed={_OLD_NS}) is True
    assert ha._graph_has_org_namespace(TEAM, listed={f"team_{TEAM}"}) is True
    assert ha._graph_has_org_namespace(TEAM, listed={_NEW_NS}) is False


# ── 9b. The repair reads the LIVE record, not an older snapshot (#10452 P2)
#
# `copy_org_state` is a UNION-style merge that never deletes its SOURCE, so
# every graph that was EVER the default keeps its own frozen copy. An org that
# promoted more than once therefore holds a stale record in `org_{org_id}` and
# the live one in a per-graph namespace, and the repair arm is the only path
# that can tell them apart.

_MID_ID = "g_10180middle0004"
_MID_NS = f"org_{TEAM}_{_MID_ID}"


def _seed_mid_graph(fake: FakeControlPlane) -> None:
    """A SECOND custom graph, i.e. the second destination of a two-step move."""
    fake.seed("graphs", [
        {"id": _MID_ID, "org_id": TEAM, "name": "mid-extractor",
         "kind": "custom", "namespace": _MID_NS, "status": "active",
         "recording": None},
    ])


def _strand_the_record_in_a_per_graph_namespace(tc, fake, monkeypatch) -> None:
    """The exact shape the defect needs: promote once (the record moves to a
    per-graph namespace and `org_{org_id}` keeps a STALE copy), let the org make
    progress in the NEW default, then promote again with the carry failing so
    the live record stays behind in that per-graph namespace."""
    _seed_mid_graph(fake)
    # The ORIGINAL record, sparse — this is the snapshot `org_{org_id}` keeps.
    _seed_onboarding(_OLD_NS, steps=("team-named",), status="active")
    _as_session()
    r = tc.post(f"/v1/graphs/{_MID_ID}/promote?org_id={TEAM}")
    assert r.status_code == 200, r.text
    assert r.json()["onboarding_state"]["from"] == _OLD_NS
    # Progress made while `_MID_NS` IS the default — the state a repair that
    # reads `org_{org_id}` would silently drop.
    _seed_onboarding(_MID_NS,
                     steps=("harness-connected", "first-points-filed",
                            "decide-completed"),
                     status="complete", fork="build")
    # The second move commits, the carry does not (a graph hiccup).
    real_carry = ha._carry_onboarding_state
    monkeypatch.setattr(ha, "_carry_onboarding_state", lambda *_a, **_k: {
        "migrated": False, "reason": "carry_failed", "from": None,
        "to": None, "steps": 0, "status": None})
    r = tc.post(f"/v1/graphs/{NEW_ID}/promote?org_id={TEAM}")
    assert r.status_code == 200, r.text
    assert r.json()["onboarding_state"]["reason"] == "carry_failed"
    monkeypatch.setattr(ha, "_carry_onboarding_state", real_carry)
    assert _read_onboarding(_NEW_NS) is None
    assert _read_onboarding(_MID_NS)["status"] == "complete"
    assert _read_onboarding(_OLD_NS)["status"] == "active"


def test_the_repair_candidates_are_the_orgs_per_graph_namespaces_first():
    """The candidate LIST, pinned directly: a record that moved more than once
    lives in a per-graph namespace, while `org_{org_id}` holds a snapshot frozen
    at the first promotion — so per-graph ranks FIRST, and another org's graphs
    and the promotion target are never candidates."""
    listed = {_OLD_NS, _MID_NS, f"team_{TEAM}", "org_someone-else_g_abc"}
    assert ha._historical_onboarding_sources(TEAM, None, listed) == [
        _MID_NS, _OLD_NS, f"team_{TEAM}"]
    # The target is never a source of itself.
    assert ha._historical_onboarding_sources(TEAM, _MID_NS, listed) == [
        _OLD_NS, f"team_{TEAM}"]
    # A pre-#3543 per-graph spelling is a candidate too.
    legacy = f"team_{TEAM}_g_legacy"
    assert ha._historical_onboarding_sources(TEAM, None, {legacy}) == [legacy]


def test_the_repair_keeps_the_fork_choice_a_progress_tie_hides(sb):
    """FAIL-ON (#10452 review P2): the ranking asked only ``(status, steps,
    members)`` and broke a tie on CANDIDATE ORDER, so a snapshot that tied on
    progress but held a DIFFERENT flow state lost silently — the tie-break kept
    the earlier candidate, which along a promotion chain is the STALE one.

    This is that shape and nothing else: equal progress, `complete` in both, and
    the only difference is the owner's ENGAGED fork question (the frozen census
    carries neither key — it was never asked — while the live record carries
    `'build'`; #14907 stage 6 retired set-once, so what the ranking orders is
    engagement, not the answer's permanence). Pre-fix the picker returns the
    stale graph and `copy_org_state`
    writes `fork = None` into the fresh default, i.e. the fork choice the carry
    exists to preserve is dropped.
    """
    # The census `org_{org_id}` keeps: frozen at the first promotion, unanswered.
    _seed_onboarding(_OLD_NS, steps=_COMPLETE_STEPS, status="complete")
    # The live record: the SAME progress, and the owner HAS answered the fork.
    _seed_onboarding(_MID_NS, steps=_COMPLETE_STEPS, status="complete",
                     fork="build")
    assert _read_onboarding(_OLD_NS).get("fork") is None
    assert _read_onboarding(_MID_NS).get("fork") == "build"

    picked = ha._pick_onboarding_source([_OLD_NS, _MID_NS], TEAM)
    assert picked == _MID_NS, (
        f"the repair read its source from {picked!r}: the two snapshots tie on "
        "progress, and the tie-break kept the EARLIER candidate — carrying the "
        "stale `fork = None` over the owner's answered fork")

    # Order-independence: the same answer with the candidates REVERSED, so the
    # FLOW half of the ranking decided it and not the list order.
    assert ha._pick_onboarding_source([_MID_NS, _OLD_NS], TEAM) == _MID_NS

    # NON-VACUITY: with the flow state EQUAL the earlier candidate still wins,
    # so the assertions above are discriminating rather than "always the last".
    _seed_onboarding(_NEW_NS, steps=_COMPLETE_STEPS, status="complete",
                     fork="build")
    assert ha._pick_onboarding_source([_MID_NS, _NEW_NS], TEAM) == _MID_NS


def test_the_ranking_orders_ENGAGEMENT_not_which_fork_key_is_set():
    """#14907 stage 6: the fork ANSWER and the DEFERRAL are mutually clearing,
    so the ranking must order the FACT of engagement — which is monotonic — and
    must not claim an order between the two, because neither direction is later.

    ⛔ WHY BOTH DIRECTIONS ARE ASSERTED EQUAL. The tempting fix for the stale
    answer is to swap the two keys, and that only moves the stale win to the
    other transition: with `(fork, unsure)` an older ANSWERED snapshot outranks
    a newer DEFERRAL; with `(unsure, fork)` an older DEFERRAL outranks a newer
    ANSWER. Both are wrong, because stage 6 makes both transitions legal (each
    verb clears the other's key). So the pair is ONE bit here, and this test
    reds if a future edit re-splits it in either order.

    What stays monotonic — and what #10452 needs — is engagement: every legal
    transition leaves at least one key set, so an engaged snapshot must still
    beat an unengaged one.
    """
    answered = {"status": "active", "fork": "self"}
    deferred = {"status": "active",
                "fork_unsure_at": "2026-12-01T00:00:00+00:00"}
    unengaged = {"status": "active"}
    steps = ["team-named"]
    key_answered = ha._onboarding_progress(answered, steps)
    key_deferred = ha._onboarding_progress(deferred, steps)
    key_unengaged = ha._onboarding_progress(unengaged, steps)
    assert key_answered == key_deferred, (
        "an ANSWERED and a DEFERRED snapshot must rank EQUAL: the two writers "
        f"clear each other, so neither is provably later — got {key_answered} "
        f"vs {key_deferred}. A ranking that separates them prefers a superseded "
        "answer (or a superseded deferral) over the state that replaced it")
    assert key_answered > key_unengaged, (
        "engagement must still beat the UNENGAGED snapshot — that is #10452's "
        f"premium, got {key_answered} vs {key_unengaged}")
    assert key_deferred > key_unengaged, (
        f"a deferral is engagement too — got {key_deferred} vs {key_unengaged}")


def test_the_repair_reads_the_live_record_not_an_older_snapshot(
        sb, monkeypatch):
    """FAIL-ON (#10452 review P2): the repair arm considered ONLY `org_{org_id}`
    and `team_{org_id}`, so for an org that promoted twice it carried the census
    frozen at the FIRST promotion into the new default and reported
    `reason: copied, migrated: true` — a success receipt over every step,
    member-progress entry and status gained in between being silently dropped.
    Pre-fix this reads `from == org_{TEAM}` and a target holding one step in
    `active`; post-fix it reads the per-graph namespace and `complete`.
    """
    tc, fake, _ = sb
    _strand_the_record_in_a_per_graph_namespace(tc, fake, monkeypatch)

    r = tc.post("/v1/graphs/default/promote?org_id=" + TEAM)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["already_default"] is True
    carried = body["onboarding_state"]
    assert carried["from"] == _MID_NS, (
        f"the repair carried from {carried['from']} — the stale snapshot — "
        "instead of the graph the record actually moved to")
    assert carried["migrated"] is True
    assert carried["reason"] == "copied"
    assert carried["status"] == "complete", carried
    assert carried["steps"] == len(_COMPLETE_STEPS), carried

    repaired = _read_onboarding(_NEW_NS)
    assert repaired is not None, "the repair wrote nothing into the new default"
    assert repaired["status"] == "complete", repaired
    assert set(repaired["completed_steps"]) == set(_COMPLETE_STEPS), repaired
    assert repaired["fork"] == "build", repaired


def test_the_repair_finds_the_record_when_the_historical_graph_is_gone(
        sb, monkeypatch):
    """FAIL-ON: the demoted graph is an ordinary custom graph the verb lets a
    team list, read, back up — and therefore DELETE. Once `org_{org_id}` is gone
    from the listing, the pre-fix candidate set was empty and the repair
    answered `no_source`, the verdict the runbook tells the operator to ACCEPT
    WITHOUT ACTING, over a record still stranded in the per-graph namespace.
    """
    tc, fake, _ = sb
    _strand_the_record_in_a_per_graph_namespace(tc, fake, monkeypatch)

    real_probe = ha._registry_existing_graphs
    monkeypatch.setattr(
        ha, "_registry_existing_graphs",
        lambda: {g for g in (real_probe() or set()) if g != _OLD_NS})

    r = tc.post("/v1/graphs/default/promote?org_id=" + TEAM)
    assert r.status_code == 200, r.text
    carried = r.json()["onboarding_state"]
    assert carried["reason"] == "copied", carried
    assert carried["from"] == _MID_NS, carried
    assert carried["status"] == "complete", carried
    repaired = _read_onboarding(_NEW_NS)
    assert repaired is not None
    assert set(repaired["completed_steps"]) == set(_COMPLETE_STEPS), repaired


def test_the_projection_answers_both_questions_from_one_resolution(sb, monkeypatch):
    """FAIL-ON: the existence VERDICT and the graph OPEN are two questions about
    ONE graph, so they must be ONE resolution of the org's default namespace.

    The #10180 lanes convert every org-level reader onto the PROMOTED default,
    and `_get_onboarding_projection` asks twice — "does the org have a default
    graph?" (`_graph_has_org_namespace`) and "which name do I open?"
    (`_open_org_graph_sdk`). Each helper resolving for itself makes the two
    answers come from two instants: a promotion landing between them has the
    verdict made about one graph and the open about another — the `derived !=
    measured` class #10025 exists to remove — and on a lane with no credential
    hint (the MCP onboarding gate, a background pass) it pays TWO control-plane
    reads per projection instead of one.

    Counting the resolver is the only way to see it: the number is not visible
    in any answer the projection returns, which is exactly why it drifted.
    """
    _seed_onboarding(_OLD_NS, steps=_COMPLETE_STEPS, status="complete")
    seen: list[str] = []
    real = ha._org_default_namespace

    def _counting(org_id: str):
        seen.append(org_id)
        return real(org_id)

    monkeypatch.setattr(ha, "_org_default_namespace", _counting)
    projection = ha._get_onboarding_projection(TEAM)
    assert projection["onboarding_complete"] is True, projection
    assert seen == [TEAM], (
        "the projection resolved the default namespace "
        f"{len(seen)} times — the verdict and the open must share ONE answer")


# ── 12. The carried ANCHOR is an anchor, not an id-only stub ───────────────
# Review P2 at `93697f51e895`. `copy_org_state` linked the carried node to the
# org's DM-1 Subject through `write_onboards_edge`, whose
# `MERGE (s:Subject {id: $sid})` is a LINK only where the anchor ALREADY
# exists — which is true of every caller that writer was written for (the seed
# core files the Subject first, and its docstring says so). The promote carry's
# target graph holds no copied data BY DESIGN, so there that MERGE MINTS: a
# Subject carrying an `id` and nothing else. `find_subject_by_name` resolves BY
# NAME, so it cannot see such a node — the next seed cannot recognise it as
# ours and files a SECOND Organization Subject in the org's new DEFAULT graph,
# while `_count_resource("points")` counts the anonymous one as a tenant point.

def _seed_org_anchor(namespace: str, *, name: str = "Team 10180") -> str:
    """File the DM-1 Organization Subject in `namespace` and link the node."""
    from tortoise.onboarding.seed import ORG_ANCHOR_KIND
    _os = _onboarding_state()
    sdk = ha._make_sdk(graph_name=namespace)
    try:
        proj = sdk._get_proj()
        subj = sdk._create_subject(name=name, subjectKind=ORG_ANCHOR_KIND,
                                  org_id=TEAM)
        _os.write_onboards_edge(proj, TEAM, str(subj["id"]))
        return str(subj["id"])
    finally:
        sdk.close()


def _subjects(namespace: str) -> list[dict]:
    """Every `:Subject` in `namespace`, with the identity properties that decide
    whether it IS an anchor (the seed's collision check reads the NAME)."""
    _os = _onboarding_state()
    sdk = ha._make_sdk(graph_name=namespace)
    try:
        res = _os._run(sdk._get_proj(),
                       "MATCH (s:Subject) RETURN s.id, s.name, s.subjectKind, "
                       "s.org_id", {})
        return [{"id": r[0], "name": r[1], "subjectKind": r[2],
                 "org_id": r[3]} for r in res.result_set]
    finally:
        sdk.close()


def test_the_carried_anchor_is_the_orgs_identity_not_an_id_only_stub(sb):
    """FAIL-ON: the promoted graph is the org's DEFAULT graph, and an anonymous
    `:Subject` standing in for its identity there is state a tenant cannot see
    and cannot repair by re-seeding."""
    tc, _, _ = sb
    _seed_onboarding(_OLD_NS, steps=_COMPLETE_STEPS, status="complete")
    sid = _seed_org_anchor(_OLD_NS)

    _as_session()
    r = tc.post(f"/v1/graphs/{NEW_ID}/promote?org_id={TEAM}")
    assert r.status_code == 200, r.text
    assert r.json()["onboarding_state"]["subject_anchor"] == "carried", r.text

    subjects = _subjects(_NEW_NS)
    assert len(subjects) == 1, subjects
    carried = subjects[0]
    assert carried["id"] == sid
    # The identity the seed's collision check reads BY NAME travels with the
    # id — otherwise the next seed files a SECOND anchor beside it.
    assert carried["name"] == "Team 10180", carried
    assert carried["subjectKind"] == "organization", carried
    assert carried["org_id"] == TEAM, carried
    # ... and the carried node really points at it.
    _os = _onboarding_state()
    sdk = ha._make_sdk(graph_name=_NEW_NS)
    try:
        node = _os.read_onboarding_node(sdk._get_proj(), TEAM)
    finally:
        sdk.close()
    assert node is not None and node["org_subject_id"] == sid, node
    # The demoted graph keeps its own anchor: the move copies, it does not steal.
    assert [s["id"] for s in _subjects(_OLD_NS)] == [sid]


def test_the_carry_never_mints_an_anchor_it_cannot_identify(sb):
    """The other half of the same rule: when there is no identity to carry, the
    carry DECLINES (and says so) instead of writing an id-only stub."""
    tc, _, _ = sb
    _seed_onboarding(_OLD_NS, steps=_COMPLETE_STEPS, status="complete")
    # A node whose `org_subject_id` names a Subject with no identity anywhere —
    # `write_onboards_edge` is what mints that id-only node in the SOURCE.
    _os = _onboarding_state()
    sdk = ha._make_sdk(graph_name=_OLD_NS)
    try:
        _os.write_onboards_edge(sdk._get_proj(), TEAM, "subj-anonymous")
    finally:
        sdk.close()

    _as_session()
    r = tc.post(f"/v1/graphs/{NEW_ID}/promote?org_id={TEAM}")
    assert r.status_code == 200, r.text
    assert r.json()["onboarding_state"]["subject_anchor"] == "not_in_target", r.text
    # Nothing was minted into the graph that is now the org's default.
    assert _subjects(_NEW_NS) == []


def _write_anchor_row(proj, sid: str, *,
                      name: str | None = None, kind: str | None = None,
                      org_id: str | None = None) -> None:
    """MERGE an anchor row in `proj` carrying exactly the properties given."""
    _os = _onboarding_state()
    props = {k: v for k, v in (("name", name), ("subjectKind", kind),
                               ("org_id", org_id)) if v is not None}
    assign = "".join(f" SET s.{k} = ${k}" for k in props)
    _os._run(proj, f"MERGE (s:Subject {{id: $sid}}){assign}",
             {"sid": sid, **props})


def test_the_anchor_carry_links_a_target_that_already_holds_the_anchor(sb):
    """The historical arm stays a LINK: a target that already holds the real
    anchor (a re-promotion, or a graph the org's seed already wrote into) gains
    no second Subject and no rewritten identity."""
    _os = _onboarding_state()
    src_sdk = ha._make_sdk(graph_name=_OLD_NS)
    dst_sdk = ha._make_sdk(graph_name=_NEW_NS)
    try:
        src, dst = src_sdk._get_proj(), dst_sdk._get_proj()
        _write_anchor_row(src, "subj-real", name="Team 10180",
                          kind="organization", org_id=TEAM)
        _write_anchor_row(dst, "subj-real", name="Team 10180",
                          kind="organization", org_id=TEAM)
        assert _os.carry_onboards_edge(src, dst, TEAM, "subj-real") == "linked"
        assert [s["id"] for s in _subjects(_NEW_NS)] == ["subj-real"]
    finally:
        src_sdk.close()
        dst_sdk.close()


def test_the_anchor_carry_repairs_the_stub_an_older_head_minted(sb):
    """An org promoted by an earlier head already has the id-only stub. The
    carry REPAIRS that node's identity in place (same id, now nameable) rather
    than adding a second anchor — so re-promoting the current default heals
    the state that head created."""
    _os = _onboarding_state()
    src_sdk = ha._make_sdk(graph_name=_OLD_NS)
    dst_sdk = ha._make_sdk(graph_name=_NEW_NS)
    try:
        src, dst = src_sdk._get_proj(), dst_sdk._get_proj()
        _write_anchor_row(src, "subj-10180", name="Team 10180",
                          kind="organization", org_id=TEAM)
        _write_anchor_row(dst, "subj-10180")          # the old head's stub
        assert _os.carry_onboards_edge(src, dst, TEAM, "subj-10180") == "carried"
        subjects = _subjects(_NEW_NS)
        assert len(subjects) == 1, subjects
        assert subjects[0]["name"] == "Team 10180", subjects
        assert subjects[0]["org_id"] == TEAM, subjects
    finally:
        src_sdk.close()
        dst_sdk.close()


# ── 13. The new org inherits the fork from the PRIOR org's DEFAULT graph ───
# Review P3 at `93697f51e895`. `_eager_provision_org_graph` read the creator's
# prior org through `_make_sdk(namespace=prior)`, i.e. the historical
# `org_{prior}`. After a promotion that name holds no `:OnboardingState` (the
# carry moves the org onto the promoted graph, and any onboarding finished
# SINCE the promotion was only ever written there), so `read_prior_org_fork`
# answered None and `resolve_init_fork_compact` silently started the new org in
# `fork='self'` — a different onboarding mode than the creator chose.

def test_a_new_org_inherits_the_fork_from_the_prior_promoted_default(sb):
    """FAIL-ON: the record exists ONLY in the namespace the org now has as its
    default, which is the realistic post-promotion state."""
    tc, fake, _ = sb
    _seed_onboarding(_NEW_NS, steps=_COMPLETE_STEPS, status="complete",
                     fork="build")
    _as_session()
    promoted = tc.post(f"/v1/graphs/{NEW_ID}/promote?org_id={TEAM}")
    assert promoted.status_code == 200, promoted.text
    # the promotion really moved the org's default off `org_{TEAM}`
    assert fake.tables["organizations"][0]["graph_name"] == _NEW_NS

    new_org = "team-10180-second"
    graph_name = ha._eager_provision_org_graph(
        fake, new_org, "Second Org", OWNER, prior_org_ids=[TEAM])
    _os = _onboarding_state()
    sdk = ha._make_sdk(graph_name=graph_name)
    try:
        node = _os.read_onboarding_node(sdk._get_proj(), new_org)
    finally:
        sdk.close()
    assert node is not None, "the eager init wrote no OnboardingState"
    assert node["fork"] == "build", (
        "the new org did not inherit the creator's prior fork — the prior-org "
        f"read opened the DEMOTED graph: {node}")


# ── 14. The SAME prior-org fork read on the RPC-side provisioning hook ─────
# The hosted conversion above fixes `_eager_provision_org_graph`, but the
# signup / register arms initialize `:OnboardingState` through
# `supabase_control._ensure_onboarding_node_after_provision` instead, and it
# read the prior org the same historical way — so the same promotion made the
# same fork silently wrong on a lane the hosted fix does not reach.

def test_the_post_provision_hook_follows_the_prior_promoted_default(sb):
    """FAIL-ON: the hook reads `org_{prior}` (the DEMOTED graph), so a prior org
    that onboarded after its move inherits `fork='self'` instead of the
    creator's choice — on the signup/register arms, which never go through
    `_eager_provision_org_graph`."""
    import tortoise.supabase_control as sc

    tc, fake, _ = sb
    _seed_onboarding(_NEW_NS, steps=_COMPLETE_STEPS, status="complete",
                     fork="build")
    _as_session()
    promoted = tc.post(f"/v1/graphs/{NEW_ID}/promote?org_id={TEAM}")
    assert promoted.status_code == 200, promoted.text
    assert fake.tables["organizations"][0]["graph_name"] == _NEW_NS
    # The post-RPC hook runs in a worker with no request credential in scope.
    ha._resolved_default_namespace.set(None)

    new_org = "team-10180-rpc-heir"
    sc._ensure_onboarding_node_after_provision(
        fake, new_org, {"p_org_id": new_org, "p_user_id": OWNER},
        prior_org_ids=[TEAM])

    _os = _onboarding_state()
    sdk = ha._make_sdk(namespace=new_org)
    try:
        node = _os.read_onboarding_node(sdk._get_proj(), new_org)
    finally:
        sdk.close()
    assert node is not None, "the hook wrote no OnboardingState"
    assert node.get("fork") == "build", (
        "the hook inherited the fork from the DEMOTED graph: the prior org's "
        f"record lives in the promoted default. node={node}")


def test_the_post_provision_hook_opens_the_legacy_team_graph(sb, monkeypatch):
    """#10510, rows 3 and 4, on the RPC-side hook: the door is GATED by the
    registry listing, not merely resolved.

    The prior org predates the `team_` → `org_` rename, so
    `moved_default_namespace` refuses its bare `team_{prior}` shape by design
    (#10505) and the historical arm is the only one that names the graph
    holding its record. `_org_sdk` resolved the name correctly here — `None` —
    but opened it through the `namespace=` form, i.e. the ABSENT `org_{prior}`:
    no node, so the creator's fork was lost, and the open MATERIALIZED that
    graph (FalkorDB creates a graph on the first `GRAPH.QUERY` against it;
    read-path write pin 4 bans it, and this lane has no
    `journal_mint_write_ahead`).

    FAIL-ON, both assertions: restore `_ha._org_sdk(prior_ids[0])._get_proj()`
    at `supabase_control._ensure_onboarding_node_after_provision` and the new
    org starts `fork='self'` (read from the minted, empty `org_{TEAM}`) while
    `org_{TEAM}` appears in the store.
    """
    import tortoise.supabase_control as sc

    _, fake, _ = sb
    legacy = f"team_{TEAM}"
    fake.tables["organizations"][0]["graph_name"] = legacy
    _seed_onboarding(legacy, steps=_COMPLETE_STEPS, status="complete",
                     fork="build")
    # The resolver refuses the bare legacy shape on purpose: the open below is
    # what keeps these orgs on the graph that actually holds their record.
    assert ha._org_default_namespace(TEAM) is None
    assert f"org_{TEAM}" not in _store_graphs()
    # The listing the gate decides on: a REAL one, naming only what exists.
    monkeypatch.setattr(ha, "_registry_existing_graphs",
                        lambda *_a, **_k: set(_store_graphs()))
    ha._resolved_default_namespace.set(None)

    new_org = "team-10180-rpc-legacy-heir"
    sc._ensure_onboarding_node_after_provision(
        fake, new_org, {"p_org_id": new_org, "p_user_id": OWNER},
        prior_org_ids=[TEAM])

    assert f"org_{TEAM}" not in _store_graphs(), (
        f"the hook MINTED the absent canonical graph org_{TEAM} — it must open "
        f"the listed legacy graph, never a re-derived name (pin 4)")
    sdk = ha._make_sdk(namespace=new_org)
    try:
        node = _onboarding_state().read_onboarding_node(sdk._get_proj(), new_org)
    finally:
        sdk.close()
    assert node is not None, "the hook wrote no OnboardingState"
    assert node.get("fork") == "build", (
        "the hook lost the legacy `team_` fork — it opened a name the listing "
        f"never held instead of the one holding the record: node={node}")


def test_the_post_provision_hook_skips_an_unlisted_prior_org(sb, monkeypatch):
    """#10510, row 4: neither prior name is listed (probe failure → `None`, or
    a hard-deleted graph — the #10450 arm). The fork read must be SKIPPED, not
    attempted through a name the probe never observed.

    FAIL-ON: the pre-fix `_org_sdk` open reads `org_{prior}` regardless — the
    read runs, and it MINTS that absent graph (pin 4). Both assertions red.

    ⚠️ The mutation this test does NOT catch, measured so the FAIL-ON is not
    read as wider than it is: this hook's `except Exception` also swallows a
    `None._get_proj()` into the same `fork=None` answer, so on its own the
    `read_prior_org_fork` spy is what distinguishes "skipped" from "raised".
    The GATE is what prevents the mint.
    """
    import tortoise.supabase_control as sc

    _, fake, _ = sb
    _os = _onboarding_state()
    reads: list[str] = []
    real_read = _os.read_prior_org_fork

    def _record_read(proj, prior_org_id):
        reads.append(prior_org_id)
        return real_read(proj, prior_org_id)

    monkeypatch.setattr(_os, "read_prior_org_fork", _record_read)
    monkeypatch.setattr(ha, "_registry_existing_graphs", lambda *_a, **_k: set())
    ha._resolved_default_namespace.set(None)
    before = _store_graphs()
    assert f"org_{TEAM}" not in before, before

    new_org = "team-10180-rpc-nolist"
    sc._ensure_onboarding_node_after_provision(
        fake, new_org, {"p_org_id": new_org, "p_user_id": OWNER},
        prior_org_ids=[TEAM])

    assert reads == [], (
        "the hook read a prior graph the listing never had — the pre-fix shape "
        f"mints and reads an ABSENT graph (pin 4): {reads}")
    after = _store_graphs()
    assert f"org_{TEAM}" not in after and f"team_{TEAM}" not in after, (
        f"the skipped prior-org read still MINTED a graph: {after - before}")


# ── 15. The REGISTRY lane's publish must carry the guard's own predicate ────
# `_publish_default_namespace` is ORG-WIDE ONLY: it suppresses the publish when
# the credential carries a `graph_id`, because a graph-bound key's
# `graph_namespace` is a CUSTOM graph's — and that namespace passes the
# `org_{org_id}_` shape test, so a consumer of the hint would evaluate and write
# org-level state into the caller's own graph. `get_current_org`'s registry
# branch was the one call site that built its own dict and omitted `graph_id`,
# so the guard could not fire there and the helper silently did not do what its
# docstring says (every Supabase sibling passes the resolved `org` dict, which
# carries it). Self-host only, so it cannot misroute a hosted org's state —
# which is exactly why it survived six review rounds and two CI cycles.

def _registry_with_bound_and_wide_keys(tmp_path, monkeypatch):
    """A real embedded registry: one org, one custom graph, and the two key
    shapes `get_current_org` distinguishes (`graph_id` set / NULL)."""
    from tortoise.sdk import TortoiseSDK

    monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
    monkeypatch.delenv("SUPABASE_URL", raising=False)
    monkeypatch.delenv("SUPABASE_SERVICE_ROLE_KEY", raising=False)
    monkeypatch.setenv("TORTOISE_CONTROL_PLANE", "registry")
    db_path = str(tmp_path / "registry-10180.db")
    monkeypatch.setenv("TORTOISE_DB_PATH", db_path)

    reg = TortoiseSDK(db_path=db_path, namespace="registry")
    try:
        org = reg._org_create("org-10180-bound")
        org_id = org["id"]
        # ⛔ `sdk.org_update` was deleted by #4282 (tenancy administration is a
        # console operation in the approved tenancy block, no recorded
        # destination), so there is no in-process door to raise this org's
        # limits — and none is needed: the fixture exists for the two KEY
        # SHAPES (`graph_id` set / NULL), and no assertion below reads a limit.
        graph = reg._graph_create(org_id, "graph-10180-bound", kind="custom")
        bound = reg._apikey_create(org_id, "bound-10180",
                                  graph_id=graph["graph_id"],
                                  scopes=["graphs:read"], prefix="tk_")
        wide = reg._apikey_create(org_id, "wide-10180", prefix="tk_")
        return {
            "org_id": org_id,
            "custom_ns": graph["namespace"],
            "bound_key": bound["api_key"],
            "wide_key": wide["api_key"],
        }
    finally:
        reg.close()


def _registry_request(token: str):
    """The Request `get_current_org` reads: bearer + path/state, nothing else."""
    from starlette.requests import Request

    return Request({
        "type": "http", "http_version": "1.1", "method": "GET",
        "scheme": "http", "path": "/v1/test-lane-registry",
        "raw_path": b"/v1/test-lane-registry", "query_string": b"",
        "root_path": "", "headers": [(b"authorization", f"Bearer {token}".encode())],
        "client": ("127.0.0.1", 54321), "server": ("testserver", 80),
        "state": {},
    })


def test_the_registry_lane_publishes_no_default_namespace_for_a_graph_bound_key(
        tmp_path, monkeypatch):
    """FAIL-ON: the registry branch of `get_current_org` published
    `{"org_id", "graph_namespace"}` with no `graph_id`, so
    `if org_id and not org.get("graph_id")` in `_publish_default_namespace` was
    vacuously true for a GRAPH-BOUND key and the caller's own graph namespace was
    published as "the org's default" — the precise thing the guard exists to
    prevent. The same run also pins the ORG-WIDE leg, so the assertion cannot
    pass by publishing nothing at all.

    Behavioural, not a source pin: it drives the real auth dependency against a
    real embedded registry, so a future call site that forgets the field fails
    here even if it is spelled differently."""
    import asyncio

    from tortoise import sdk as sdk_mod

    info = _registry_with_bound_and_wide_keys(tmp_path, monkeypatch)
    # The three post-auth calls this seam does not own (telemetry + abuse
    # accounting + the actor alias) — stubbed so the lane is exercised for the
    # publish alone, exactly as the sibling tests patch `_make_sdk`.
    monkeypatch.setattr(ha, "first_api_call_pending", lambda _org: False)

    async def _noop(*_a, **_k):  # local stub
        return None
    monkeypatch.setattr(ha, "_abuse_post_auth", _noop)
    monkeypatch.setattr(sdk_mod, "_alias_actor_user_id", lambda x: x)

    token = ha._resolved_default_namespace.set(None)

    async def _publish_seen_by(token_: str):
        """Drive the REAL dependency and read the hint from ITS context.

        `_resolved_default_namespace` is a ContextVar and `asyncio.run` runs the
        coroutine in a task with a COPY of this context, so a read after the
        call would always answer the pre-set `None` — vacuously, for every
        credential. The read has to happen inside the task.
        """
        await ha.get_current_org(_registry_request(token_))
        return ha._resolved_default_namespace.get()

    try:
        assert asyncio.run(_publish_seen_by(info["bound_key"])) is None, (
            "a GRAPH-BOUND registry key published a default namespace: the "
            "publish dict omits `graph_id`, so the helper's ORG-WIDE-ONLY "
            "guard cannot fire and its custom namespace reaches org-level "
            "consumers")

        hint = asyncio.run(_publish_seen_by(info["wide_key"]))
        assert hint is not None, (
            "an ORG-WIDE registry key must still publish its resolved value — "
            "otherwise this test proves nothing about the bound leg")
        assert hint[0] == info["org_id"]
        assert hint[1] != info["custom_ns"], (
            "the org-wide leg published a custom graph's namespace")
    finally:
        ha._resolved_default_namespace.reset(token)


# ── 16. The runbook's `reason` table is the code's own return set ───────────

def test_the_runbook_lists_exactly_the_carry_reasons_the_code_returns():
    """FAIL-ON: the operator table listed `no_move` — a value
    `_carry_onboarding_state` only ever holds as an unreachable initial default,
    because every `return` overrides it — and omitted `no_namespace`, the value
    a promotion actually reports when the RPC names no target. An operator
    reading the table to diagnose a promotion would look up a reason that cannot
    occur and not find the one that can.

    Pinned against the function's RETURN statements (not every `"reason": …`
    literal), because that is precisely the distinction the defect was: an
    assigned default is not a reported one."""
    import ast
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    tree = ast.parse((root / "tortoise" / "hosted_api.py").read_text(
        encoding="utf-8"))
    fn = next(n for n in ast.walk(tree)
              if isinstance(n, ast.FunctionDef)
              and n.name == "_carry_onboarding_state")
    returned: set[str] = set()
    for node in ast.walk(fn):
        if not isinstance(node, ast.Return) or node.value is None:
            continue
        for sub in ast.walk(node.value):
            if not isinstance(sub, ast.Dict):
                continue
            for k, v in zip(sub.keys, sub.values, strict=True):
                if (isinstance(k, ast.Constant) and k.value == "reason"
                        and isinstance(v, ast.Constant)
                        and isinstance(v.value, str)):
                    returned.add(v.value)
    assert returned == {"copied", "absent", "already_present", "no_source",
                        "no_namespace", "carry_failed",
                        "probe_failed"}, returned

    doc = (root / "docs" / "ops" / "multi-graph-migration-runbook.md").read_text(
        encoding="utf-8")
    # The table that follows the "Read `reason`" sentence.
    start = doc.index("Read `reason` on every promotion")
    table = doc[start:doc.index("\n\n", doc.index("| `carry_failed`", start))]
    tokens = {tok for line in table.splitlines() if line.startswith("|")
              for tok in line.replace("`", " \x00").split("\x00")[:-1]
              if tok and " " not in tok.strip()}
    documented = {tok.strip() for tok in tokens}
    assert returned <= documented, (
        f"returned but undocumented: {sorted(returned - documented)}")
    assert "no_move" not in documented, (
        "the runbook documents `no_move`, which the code never returns")


# ── 17. The same table, for the anchor the copy leaves in the NEW default ───

def test_the_runbook_documents_exactly_the_subject_anchor_states_the_code_returns():
    """FAIL-ON: `41e7bc7b2` added `"subject_anchor"` to the promotion response
    (values `linked | carried | not_in_target | absent`) and documented neither
    the key nor its states — `git grep subject_anchor -- docs/` returned nothing
    at the reviewed head. An operator diagnosing a promotion then sees
    `subject_anchor: "not_in_target"` — the state in which the org's DEFAULT
    graph holds no identity anchor at all — with no place in the playbook that
    says what it means or whether anything must be done about it.

    Pinned against `carry_onboards_edge`'s RETURN statements (the three values
    that arm can produce) plus `copy_org_state`'s `absent` assignment (the state
    where there was nothing to follow), so the table cannot silently drift in
    either direction: a new arm must be documented, a retired one must be
    removed."""
    import ast
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    state_src = (root / "tortoise" / "onboarding" / "state.py").read_text(
        encoding="utf-8")
    fn = next(n for n in ast.walk(ast.parse(state_src))
              if isinstance(n, ast.FunctionDef)
              and n.name == "carry_onboards_edge")
    returned = {n.value.value for n in ast.walk(fn)
                if isinstance(n, ast.Return)
                and isinstance(n.value, ast.Constant)
                and isinstance(n.value.value, str)}
    assert returned == {"linked", "carried", "not_in_target"}, returned
    # The fourth state is NOT a return of `carry_onboards_edge`: `copy_org_state`
    # reports it when the node carries no `org_subject_id` to follow.
    assert 'anchor = "absent"' in state_src, (
        "`copy_org_state` no longer starts the anchor verdict at \"absent\" — "
        "the runbook's fourth state has lost its code")

    doc = (root / "docs" / "ops" / "multi-graph-migration-runbook.md").read_text(
        encoding="utf-8")
    start = doc.index("| `subject_anchor` |")
    table = doc[start:doc.index("\n\n", start)]
    documented = set()
    for line in table.splitlines():
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        head = cells[0].strip("`").strip() if cells else ""
        if head and head != "subject_anchor" and " " not in head \
                and set(head) != {"-"}:
            documented.add(head)
    assert documented == returned | {"absent"}, (
        "the runbook's `subject_anchor` table does not match the code: "
        f"undocumented={sorted((returned | {'absent'}) - documented)}, "
        f"documented-but-impossible={sorted(documented - (returned | {'absent'}))}")


# ── 18. The org-create lane resolves the PRIOR org's default OFF the loop ───
# Review P2 at `50f0a9c53`. `_eager_provision_org_graph` is SYNC and
# `_create_org_supabase_lane` calls it DIRECTLY (not off-loaded), so the two
# round trips the prior-org open cost ran ON THE EVENT LOOP of an org-create
# request: `_open_org_graph_sdk`'s server-wide listing probe
# (`db.list_graphs()`) and `_org_default_namespace`'s primary-key read of
# `organizations.graph_name`. That is the class two earlier rounds of this PR
# removed from request sites, on the lane whose own comment measures a ~9.5 s
# pass against the 10 s transport bound under load (#4816), so it must not be
# reintroduced by the fix for the fork inheritance.

def test_the_org_create_lane_resolves_the_prior_default_off_the_loop(sb, monkeypatch):
    """FAIL-ON, two independent reds:

    * move the namespace read back onto the loop (drop the caller's
      `_cp_offload`) → the loop-presence assertion below reds;
    * stop sampling the listing (`prior_listed`) and go back to opening from
      the NAME alone → ``probes`` is empty and the "sampled at all" assertion
      reds. That is the #10510 regression: a name says which graph the org's
      default holds, NOT which names the server lists, so without the listing
      the open cannot tell the legacy `team_{prior}` arm from the canonical one
      and cannot skip an absent graph.

    The loop check is the call's OWN view of the loop (a worker thread has no
    running loop), not a source grep for `to_thread`, so a differently-spelled
    refactor that puts the read back on the loop fails here too."""
    import asyncio

    tc, fake, _ = sb
    # The prior org's default has MOVED, so the namespace the eager init owes
    # cannot be re-derived from `org_{prior}`: it has to be resolved.
    _as_session()
    assert tc.post(f"/v1/graphs/{NEW_ID}/promote?org_id={TEAM}").status_code == 200
    moved = f"org_{TEAM}_{NEW_ID}"
    assert fake.tables["organizations"][0]["graph_name"] == moved

    def _on_loop() -> bool:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return False
        return True

    probes: list[bool] = []

    def _probe(*_a, **_k):
        probes.append(_on_loop())
        return {moved}   # a REAL listing: the promoted default IS listed

    monkeypatch.setattr(ha, "_registry_existing_graphs", _probe)

    namespace_reads: list[tuple[str | None, bool]] = []
    real_query = fake.query

    def _query(table, *, select=None, filters=None, **kwargs):
        if table == "organizations" and select == ["graph_name"]:
            wanted = {f[0]: f[2] for f in (filters or ()) if len(f) == 3}
            namespace_reads.append((wanted.get("id"), _on_loop()))
        return real_query(table, select=select, filters=filters, **kwargs)

    monkeypatch.setattr(fake, "query", _query)

    # Which graph the prior-org open actually used — BOTH sampled facts must be
    # THREADED into the gated door, not merely resolved somewhere.
    opened: list[tuple[str, set | None, str | None,
                       tuple[str | None, str | None] | None]] = []
    real_open = ha._open_org_graph_sdk

    def _record_open(org_id, **kwargs):
        sdk = real_open(org_id, **kwargs)
        opened.append((org_id, kwargs.get("listed"), kwargs.get("moved"),
                       None if sdk is None
                       else (sdk._graph_name, sdk._namespace)))
        return sdk

    monkeypatch.setattr(ha, "_open_org_graph_sdk", _record_open)

    # MEMBER owns no org (ownership, not membership, is what the one-free-org
    # gate counts), so this is an ordinary create by a user with a prior org.
    out = asyncio.run(ha._create_org_supabase_lane(
        fake, "Second Org", {"user_id": MEMBER}))

    assert out["name"] == "Second Org"
    # The PRIOR org's reads. TWO are owed and both must be off-loop: the eager
    # init's (this finding) and the post-RPC hook's (`provision_org` ->
    # `_ensure_onboarding_node_after_provision`, already off-loaded). A count is
    # deliberately NOT pinned here — this test is about WHERE they run, and the
    # read-once property is pinned by tests/test_org_create_pool_7678.py.
    prior_reads = [on_loop for org_id, on_loop in namespace_reads if org_id == TEAM]
    assert prior_reads, (
        "the prior org's default namespace was never resolved — with nothing "
        f"resolved this test proves nothing: {namespace_reads}")
    assert not any(prior_reads), (
        "a prior-org default-namespace read ran ON THE EVENT LOOP "
        f"(loop-presence per read: {prior_reads}, all: {namespace_reads}) — the "
        "eager init is sync and called from the loop, so it belongs in the "
        "caller's `_cp_offload` block")
    assert probes, (
        "the lane never sampled the server-wide graph listing — the prior-org "
        "open then has no gate at all and opens (and so MINTS) an absent "
        f"graph: #10510 ({probes})")
    assert not any(probes), (
        "the listing probe ran ON THE EVENT LOOP — it is a graph read and "
        f"belongs in the graph lane's offload worker (#3718) ({probes})")
    prior_opens = [o for o in opened if o[0] == TEAM]
    assert prior_opens, f"the eager init never opened the prior org: {opened}"
    assert prior_opens[0][1] == {moved}, (
        "the prior-org open did not receive the server's listing — the gate "
        f"that keeps it off an absent graph was dropped: {prior_opens[0]}")
    assert prior_opens[0][2] == moved, (
        "the prior-org open did not receive the RESOLVED default namespace, "
        f"so it re-derived a name off the registry: {prior_opens[0]}")
    assert prior_opens[0][3] == (moved, None), (
        "the eager init opened the prior org somewhere other than the resolved "
        f"default: {prior_opens[0][3]}")


def test_the_prior_org_fork_read_is_submitted_to_the_graph_worker(sb, monkeypatch):
    """#4625 / #10452 CI: the fork `MATCH` is graph I/O too — it belongs in the
    graph worker, not on the org-create request's loop.

    The round that fixed the LISTING (#10510) still READ the fork inline from
    the sync `_eager_provision_org_graph`: `_open_org_graph_sdk` and
    `read_prior_org_fork` both ran on the loop of the slowest write lane in
    this file, which is the class the #4625 guard in
    `tests/test_health_ready_nonblocking.py` fails on and the reason that guard
    is a whole-file scan rather than a per-call-site allowance.

    FAIL-ON: resolve the fork back inside `_eager_provision_org_graph` (drop
    the caller's `_graph_offload` submission and let the sentinel arm run) —
    every read recorded here then sees a running loop and the second assertion
    reds. The first assertion reds if the read is dropped altogether, so
    "no reads, no problem" cannot pass.

    Loop-presence is the CALL's own view (a worker thread has no running
    loop), not a source grep for `to_thread`, so a differently-spelled
    refactor that puts the read back on the loop fails here too.

    ⚠️ THIS TEST IS THE ONLY PIN ON THAT ARM, and the #4625 guard cannot be
    it: `_prior_org_onboarding_fork` is handed to `_graph_offload` BY NAME
    from the async lane, which puts it in that guard's off-loaded-callable set
    and closes its body out of the on-loop closure — so a caller that resolves
    the fork inline through it (i.e. passes the sentinel) is invisible there.
    Measured: with the caller's submission removed the guard stays GREEN while
    this test reds. Do not delete it as "already covered"."""
    import asyncio

    tc, fake, _ = sb
    _as_session()
    assert tc.post(f"/v1/graphs/{NEW_ID}/promote?org_id={TEAM}").status_code == 200
    moved = f"org_{TEAM}_{NEW_ID}"

    def _on_loop() -> bool:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return False
        return True

    # A REAL listing naming the promoted default, so the gated open proceeds
    # and the fork read is reached at all (the embedded lane's physical graph
    # name is rewritten per test, so a fresh probe would not list `moved`).
    monkeypatch.setattr(ha, "_registry_existing_graphs", lambda *_a, **_k: {moved})

    reads: list[bool] = []
    _os = _onboarding_state()
    real_read = _os.read_prior_org_fork

    def _record_read(proj, prior_org_id):
        reads.append(_on_loop())
        return real_read(proj, prior_org_id)

    monkeypatch.setattr(_os, "read_prior_org_fork", _record_read)

    out = asyncio.run(ha._create_org_supabase_lane(
        fake, "Third Org", {"user_id": MEMBER}))

    assert out["name"] == "Third Org"
    assert reads, (
        "the prior-org fork was never read — with no read this test proves "
        "nothing about WHERE it runs")
    assert not any(reads), (
        "the prior-org fork read ran ON THE EVENT LOOP (loop-presence per "
        f"read: {reads}) — the sync eager init is called directly from "
        "`_create_org_supabase_lane`, so it belongs in that caller's "
        "`_graph_offload` submission (`_prior_org_onboarding_fork`)")


def _store_graphs() -> set[str]:
    """Every graph the embedded store currently holds (a REAL listing)."""
    sdk = ha._make_sdk(namespace="registry")
    try:
        return set(sdk._get_proj().db.list_graphs() or ())
    finally:
        sdk.close()


def test_a_pre_3543_prior_org_is_opened_through_its_legacy_graph(sb):
    """A prior org that predates the `team_` → `org_` rename keeps its data in
    `team_{prior}`: `moved_default_namespace` answers **None** for that bare
    shape (deliberately — #10505), so the caller takes the historical open.

    FAIL-ON: open the historical arm with `_make_sdk(namespace=prior)` (the
    pre-fix `_org_sdk_from_name(prior, None)`) and BOTH assertions red — that
    opens, and so MINTS, the absent `org_{prior}` (read-path write pin 4), where
    there is no `:OnboardingState`, so the creator's fork is lost and the new
    org starts `fork='self'`."""
    _tc, fake, _ = sb
    legacy = f"team_{TEAM}"
    fake.tables["organizations"][0]["graph_name"] = legacy
    _seed_onboarding(legacy, steps=_COMPLETE_STEPS, status="complete",
                     fork="build")
    # The resolver refuses the bare legacy shape on purpose: the open below is
    # what keeps these orgs on the graph that actually holds their record.
    assert ha._org_default_namespace(TEAM) is None
    assert f"org_{TEAM}" not in _store_graphs()

    new_org = "team-10180-legacy-heir"
    ha._eager_provision_org_graph(fake, new_org, "Legacy Heir", OWNER,
                                  prior_org_ids=[TEAM], prior_moved=None,
                                  prior_listed={legacy})

    assert f"org_{TEAM}" not in _store_graphs(), (
        f"the prior-org open minted the absent canonical graph org_{TEAM} — "
        "the read-path write pin 4, and a read of a graph that never held "
        "this org's onboarding record")
    sdk = ha._make_sdk(namespace=new_org)
    try:
        node = _onboarding_state().read_onboarding_node(sdk._get_proj(), new_org)
    finally:
        sdk.close()
    assert node is not None, "the eager init wrote no OnboardingState"
    assert node["fork"] == "build", (
        "the new org did not inherit the creator's prior fork — the legacy "
        f"`team_` graph was not opened: {node}")


def test_the_checkout_replay_arm_still_gates_the_legacy_spelling(sb):
    """`prior_moved`/`prior_listed` both default to their sentinels for the
    checkout-replay lane, which is sync and already issues its control-plane
    calls inline, so the helper resolves and probes IN PLACE. That arm must
    behave exactly as it did at `50f0a9c53`: probe, resolve, and — for a
    pre-#3543 prior org — open the `team_` graph.

    It is the one prior-org caller with no worker to thread a listing down, so
    nothing else in this file exercises it: the two cases above both pass
    `prior_moved`/`prior_listed` explicitly.

    FAIL-ON: make the sentinel arm resolve the name and open it with
    `_org_sdk_from_name` (the P2 shape this PR started with) and the legacy
    prior org is opened on the re-derived `org_{TEAM}` — fork lost, absent
    graph minted — on the lane nobody is looking at."""
    _, fake, _ = sb
    legacy = f"team_{TEAM}"
    fake.tables["organizations"][0]["graph_name"] = legacy
    _seed_onboarding(legacy, steps=_COMPLETE_STEPS, status="complete",
                     fork="build")
    assert ha._org_default_namespace(TEAM) is None
    assert f"org_{TEAM}" not in _store_graphs()

    new_org = "team-10180-replay-heir"
    # NO `prior_moved` / `prior_listed`: exactly how the replay lane calls it.
    ha._eager_provision_org_graph(fake, new_org, "Replay Heir", OWNER,
                                  prior_org_ids=[TEAM])

    assert f"org_{TEAM}" not in _store_graphs(), (
        f"the sentinel arm minted the absent canonical graph org_{TEAM} — it "
        "must probe, then open the listed legacy graph (pin 4)")
    sdk = ha._make_sdk(namespace=new_org)
    try:
        node = _onboarding_state().read_onboarding_node(sdk._get_proj(), new_org)
    finally:
        sdk.close()
    assert node is not None, "the eager init wrote no OnboardingState"
    assert node["fork"] == "build", (
        "the sentinel arm lost the legacy `team_` fork — the checkout-replay "
        f"lane opened the wrong graph: {node}")


def test_an_unlisted_prior_org_skips_the_fork_read_instead_of_minting(sb, monkeypatch):
    """Neither tenant name is listed (or the probe failed → `None`): the fork
    read must be SKIPPED, not attempted through a `namespace=` guess.

    FAIL-ON: the pre-fix unguarded open reads `org_{prior}` anyway — the read
    runs, and it mints that absent graph (pin 4). Both assertions below red.

    ⚠️ One mutation this test does NOT catch, measured so the FAIL-ON is not
    read as wider than it is: removing the `if prior_sdk is not None:` guard
    alone leaves it green, because `None._get_proj()` raises `AttributeError`
    and the surrounding `except Exception` swallows it. The GATE is what
    prevents the mint; the guard is the readable statement of the skip."""
    _tc, fake, _ = sb
    _os = _onboarding_state()
    reads: list[str] = []
    real_read = _os.read_prior_org_fork

    def _record_read(proj, prior_org_id):
        reads.append(prior_org_id)
        return real_read(proj, prior_org_id)

    monkeypatch.setattr(_os, "read_prior_org_fork", _record_read)
    before = _store_graphs()
    assert f"org_{TEAM}" not in before, before

    new_org = "team-10180-nolist"
    ha._eager_provision_org_graph(fake, new_org, "No Listing", OWNER,
                                  prior_org_ids=[TEAM], prior_moved=None,
                                  prior_listed=set())

    assert reads == [], (
        "the eager init read a prior graph the listing never had — the "
        f"pre-fix shape mints and reads an ABSENT graph (pin 4): {reads}")
    after = _store_graphs()
    assert f"org_{TEAM}" not in after and f"team_{TEAM}" not in after, (
        f"the skipped prior-org read still MINTED a graph: {after - before}")
