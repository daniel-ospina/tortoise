"""#14919 — the REST ingest door, and the tenant rule that makes it safe.

The door exists so `tortoise_ingest` can be dropped: #11609's 2026-11-12 ruling
REMOVES everything outside the approved 27, and the only reason this one door
survived lane P12 is that its only product caller (`tools/curate_graph.py`) reaches
it over the MCP wire from outside the server. The destination the ruling wanted is
`POST /v1/graphs/{graph_id}/ingest` (owner-authored #14919, option 1).

What each test FAILS ON:

* **the write contract** — the route performs the SAME write the ARCHIVED door did:
  `TortoiseSDK.write_knowledge_batch` → `_ingest`, with bulk granularity and
  content-hash dedup. A re-send folds instead of duplicating.
* **the R1 abuse record** — the door's `_quota_gated` did three things, not two:
  quota pre-gate, write-op increment, AND a WEIGHTED `EVENT_POINT_CREATE` per
  call (`abuse_weight=lambda r, a, k: int(((r or {}).get("created") or
  {}).get("points") or 0))`). A route that meters the write and forgets the
  abuse weight is a silent capability loss exactly of the kind #14919's
  acceptance forbids, and no sibling comparison catches it (`/v1/points` records
  `1`, the capture path weights by conversation length).
* **the tenant rule (P0)** — a per-graph write files the record under the SAME
  `(org_id, graph_id)` it wrote, resolved from the TARGET and scope-limited to the
  caller's org. ⛔ The naive version of this is silently wrong: `graph_metadata`
  mints the literal `"default"` in the `graph_id` field and `record_tenant_for`'s
  sentinel refusal guards `default_graph_id` ONLY, so the raw row yields
  `("o", "default")` — a pair the record's FK cannot satisfy. That leg is asserted
  first (it documents the footgun), then the route is asserted to return the REAL
  id.
* **cross-tenant refusals** — a graph-bound credential naming a sibling graph, and
  a credential naming another org's graph, are both refused before any write, with
  a fixable third part (`docs/ax/ax-principles.md` rule 2).
* **no tenant from the body** — `{"org_id": …}` / `{"graph": …}` are refused, not
  ignored.
* **the refusal contract** — a Phase-2 partial commit answers 409 carrying the
  `batch_id`; an out-of-vocabulary body answers 422 naming what to send.

Runnable with:
    uv run python tools/test_lane.py run -- tests/test_14919_rest_ingest.py -v
"""
from __future__ import annotations

import os
import tempfile

os.environ.setdefault("TORTOISE_SECRET_PEPPER", "test-static-pepper")
os.environ.setdefault("RATE_LIMIT_DISABLED", "1")

import pytest
from fastapi.testclient import TestClient

import tortoise.hosted_api as ha
from tests._http_fixtures import patched_tortoise_sdk
from tests.fake_control_plane import FakeControlPlane
from tests.test_export_delete import _close_seed_sdks, _enable_supabase
from tests.test_invites_http import _seed_team

# ⛔ `_seed_team` is the repo's EXISTING registry-lane `:Team` seeder, imported rather than
# copied: a new copy would +1 the untyped-receiver ratchet `tools/sdk_privatise.py --check`
# enforces, and that ratchet has no pin to re-cut (`_seed_team` issues its `reg.query(...)`
# in ITS module, where it is already counted). Importing a sibling test module's helper is
# this file's established pattern — the `_enable_supabase`/`_close_seed_sdks` import above
# is the same shape.

TEAM = "team-14919"
OTHER_TEAM = "team-14919-other"
DEFAULT_ID = "g_14919default01"
CUSTOM_ID = "g_14919custom002"
FOREIGN_ID = "g_14919foreign003"

_ORG = {
    "id": TEAM, "name": "Ingest Org", "tier": "free",
    "max_users": 5, "max_graphs": 5, "graph_size_cap": 500000,
    "max_points": 100000, "max_sessions": None, "ops_allowance": None,
    "graph_name": f"org_{TEAM}",
}
_OTHER_ORG = {**_ORG, "id": OTHER_TEAM, "name": "Other Org",
              "graph_name": f"org_{OTHER_TEAM}"}


def _graph_row(org_id: str, gid: str, kind: str, namespace: str) -> dict:
    return {"id": gid, "org_id": org_id, "name": f"{gid}-name", "kind": kind,
            "namespace": namespace, "status": "active", "recording": None}


def _seed(fake: FakeControlPlane) -> None:
    fake.seed("organizations", [dict(_ORG), dict(_OTHER_ORG)])
    fake.seed("graphs", [
        _graph_row(TEAM, DEFAULT_ID, "default", f"org_{TEAM}"),
        _graph_row(TEAM, CUSTOM_ID, "custom", f"org_{TEAM}_{CUSTOM_ID}"),
        _graph_row(OTHER_TEAM, FOREIGN_ID, "custom",
                   f"org_{OTHER_TEAM}_{FOREIGN_ID}"),
    ])


def _credential(**over) -> dict:
    """An org-wide, full-access key for TEAM — what `curate_graph` ships with."""
    ctx = {"org_id": TEAM, "key_id": "k-14919", "scopes": [],
           "legacy_full_access": True, "delegation_depth": None,
           "tier": "free", "max_points": 100000, "max_sessions": None,
           "graph_id": None}
    return {**ctx, **over}


@pytest.fixture
def sb(monkeypatch):
    """Supabase-mode TestClient: fake control plane + a temp embedded graph."""
    from tests._http_fixtures import quiesce_testclient_background_work

    monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
    quiesce_testclient_background_work(monkeypatch)
    fake = FakeControlPlane({"organizations": [], "api_keys": [],
                             "org_memberships": [], "invitations": [],
                             "graphs": []})
    _enable_supabase(monkeypatch, fake)
    _seed(fake)
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = os.path.join(tmpdir, "ingest.db")
        with patched_tortoise_sdk(db_path):
            try:
                with TestClient(ha.app) as tc:
                    yield tc, fake
            finally:
                _close_seed_sdks()


@pytest.fixture
def reg(monkeypatch):
    """Registry (self-host) lane: no control plane, so no `public.graphs` rows.

    The tenant question is different there — the registry graph id is a Falkor
    node id the record's FK cannot hold — so the route must write and bind NO
    record tenant (the declared single-tenant pair, if any, stays in charge).
    """
    from tests._http_fixtures import quiesce_testclient_background_work

    monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
    for var in ("SUPABASE_URL", "SUPABASE_SERVICE_KEY",
                "SUPABASE_SERVICE_ROLE_KEY", "TORTOISE_CONTROL_PLANE"):
        monkeypatch.delenv(var, raising=False)
    quiesce_testclient_background_work(monkeypatch)
    with tempfile.TemporaryDirectory() as tmpdir, \
            patched_tortoise_sdk(os.path.join(tmpdir, "reg.db")):
        try:
            with TestClient(ha.app) as tc:
                yield tc
        finally:
            _close_seed_sdks()


@pytest.fixture(autouse=True)
def _clear_overrides():
    yield
    ha.app.dependency_overrides.pop(ha.get_current_org, None)


def _as(credential: dict) -> None:
    ha.app.dependency_overrides[ha.get_current_org] = lambda: credential


def _bundle(content: str = "a curated statement", **extra) -> dict:
    return {"points": [{"kind": "statement", "content": content, **extra}]}


def _capture_tenant(monkeypatch) -> list[dict]:
    """Record what the route handed the tenancy resolver, and what came back.

    Three things are observed per call, and each catches a DIFFERENT defect:

    * `resolved` — the `graph_id`/`graph_namespace` handed to `_data_sdk`. This is
      the pair `record_tenant_for` reads, so a resolver that passes the `"default"`
      SENTINEL reds HERE even if a downstream ownership check would later refuse
      the request for an unrelated reason (it does: `_assert_graph_owned` 404s a
      sentinel id — which is defence in depth, not this rule).
    * `tenant` — `sdk._record_tenant`, the BY-VALUE carrier the write runs under.
    * `graph` — `sdk._graph_name`, the physical graph opened.
    """
    seen: list[dict] = []
    real = ha._data_sdk

    def _wrapped(org: dict):
        sdk = real(org)
        seen.append({"resolved": (org.get("graph_id"), org.get("graph_namespace")),
                     "tenant": sdk._record_tenant,
                     "graph": sdk._graph_name})
        return sdk

    monkeypatch.setattr(ha, "_data_sdk", _wrapped)
    return seen


# ── 1. The write contract ──────────────────────────────────────────────────

def test_the_route_writes_the_same_bundle_the_door_did(sb):
    """A bulk write lands, returns the SDK envelope, and dedups on a re-send."""
    tc, _fake = sb
    _as(_credential())
    first = tc.post(f"/v1/graphs/{CUSTOM_ID}/ingest",
                    json={"bundle": _bundle(), "granularity": "bulk",
                          "promotion_policy": "auto"})
    assert first.status_code == 200, first.text
    body = first.json()
    # The SDK's own envelope crosses the wire verbatim.
    for key in ("granularity", "batch_id", "created", "deduped", "ids", "nudges"):
        assert key in body, (key, sorted(body))
    assert body["granularity"] == "bulk"
    assert body["created"]["points"] == 1, body["created"]
    # ⛔ NOT MERELY KEYS THAT EXIST: the capstone case for the ARCHIVED `tortoise_ingest` door
    # asserted a real batch id and the ids it created (#15350 re-homed that case here when the
    # door was archived in #14919/#15164). Key presence alone passes `{"batch_id": "", "ids": {}}`.
    assert body["batch_id"], body
    assert body["ids"]["points"], body["ids"]
    # The target echoes the REAL id — never the display sentinel.
    assert body["target_graph_id"] == CUSTOM_ID
    assert body["target_graph_id"] != "default"

    # Content-hash dedup is preserved: the same point folds, it does not append.
    again = tc.post(f"/v1/graphs/{CUSTOM_ID}/ingest",
                    json={"bundle": _bundle(), "promotion_policy": "auto"})
    assert again.status_code == 200, again.text
    assert again.json()["created"]["points"] == 0, again.json()["created"]
    assert again.json()["deduped"]["points"] == 1, again.json()["deduped"]

    # ⛔ THE WRITE→READBACK IDENTITY, moved here from the archived door's capstone
    # case (#15367). `test_13036_capstone_v2.py` drove `tortoise_ingest`, and that
    # case asserted more than "a receipt came back": the id the receipt named must
    # be the id the graph HANDS BACK. #14919 deleted the door and #15367 offered two
    # ways to close the gap — drop the assertion, or carry it to the route. It is
    # carried, because a receipt that names an id nothing can read is a receipt over
    # a write that did not land, and no other test on this route reads a written id
    # back. (This is the route's own reader, not `_data_sdk`, so it also catches a
    # route that reports the SDK envelope of a DIFFERENT graph than it targeted.)
    # ⛔ `new_id[0]` below needs no non-emptiness guard of its own: `assert
    # body["ids"]["points"]` above IS that guard, on this same `body` object, which is
    # not mutated in between. An `assert new_id` here would be a tautology — measured:
    # emptying the receipt's `ids.points` reds the earlier line and never reaches this
    # one (#15367 review round 6, mutation pass).
    new_id = (body.get("ids") or {}).get("points") or []
    sdk = ha._make_sdk(graph_name=f"org_{TEAM}_{CUSTOM_ID}")
    try:
        got = sdk.get_entity(new_id[0])
    finally:
        sdk.close()
    assert got.get("id") == new_id[0], got


def test_the_route_records_the_r1_point_create_the_door_did(sb, monkeypatch):
    """The archived door recorded a WEIGHTED `point_create` event; so must this.

    `tortoise_ingest` wrapped `_ingest` in
    `_quota_gated(..., abuse_weight=lambda r, a, k: int(((r or {}).get("created") or {}).get("points") or 0))`,
    so besides the quota pre-gate and the write-op increment it recorded an
    `EVENT_POINT_CREATE` of weight = the Points CREATED. #14919's acceptance is
    "the door drops with no capability loss", so a route that meters the write
    and forgets the abuse weight is a silent capability loss — and one no
    comparison with its REST siblings catches, because they each weight
    differently (`/v1/points` records `1` per call, the capture path weights by
    conversation length).

    The weight is the CREATED count, not the bundle size: the door's own callable
    reads `result["created"]["points"]`, so a dedup-only re-send records zero.
    Asserted rather than assumed — `record_point_create` no-ops on `n <= 0`, so a
    route that passed the bundle size instead would over-count every re-send and
    still look right on the first call.

    Falsified: delete the `_abuse_record_points` call from the handler and `seen`
    is `[]`.
    """
    tc, _fake = sb
    seen: list[int] = []

    async def _spy(_request, _org, n):
        seen.append(n)

    monkeypatch.setattr(ha, "_abuse_record_points", _spy)
    _as(_credential())
    content = "a statement that must count toward the org R1 window"
    first = tc.post(f"/v1/graphs/{CUSTOM_ID}/ingest",
                    json={"bundle": _bundle(content), "promotion_policy": "auto"})
    assert first.status_code == 200, first.text
    assert first.json()["created"]["points"] == 1, first.json()["created"]
    assert seen == [1], (
        f"the door's R1 point_create event was not recorded by the route: {seen!r}")

    again = tc.post(f"/v1/graphs/{CUSTOM_ID}/ingest",
                    json={"bundle": _bundle(content), "promotion_policy": "auto"})
    assert again.status_code == 200, again.text
    assert again.json()["created"]["points"] == 0, again.json()["created"]
    assert seen == [1, 0], (
        f"the recorded weight must be the CREATED count, not the bundle size — "
        f"a dedup-only re-send weights 0: {seen!r}")


def test_the_default_graph_is_addressed_by_the_sentinel_the_list_publishes(sb):
    """`graph_id="default"` is accepted (the list surface publishes it) and the
    response still names the row's real id."""
    tc, _fake = sb
    _as(_credential())
    r = tc.post("/v1/graphs/default/ingest",
                json={"bundle": _bundle("point in the default graph"),
                      "promotion_policy": "auto"})
    assert r.status_code == 200, r.text
    assert r.json()["target_graph_id"] == DEFAULT_ID


# ── 2. The tenant rule — P0 ────────────────────────────────────────────────

def test_the_naive_row_tenant_is_the_footgun_this_route_must_not_reproduce(sb):
    """The reason the route resolves before it files — asserted, not assumed.

    `record_tenant_for` reads the CREDENTIAL. Hand it the row the graph LIST
    built and the answer is `(org, "default")`: the sentinel is refused in the
    `default_graph_id` arm ONLY, so this pair passes the guard and then cannot
    satisfy the record's `(org_id, graph_id) -> public.graphs` FK. If this ever
    stops being true, the resolver below may be simplified — but not until.
    """
    from tortoise.mcp_auth import resolve_graph_target
    from tortoise.record_writer import record_tenant_for
    from tortoise.supabase_control import graph_metadata

    _tc, fake = sb
    rows = graph_metadata(fake, TEAM)
    default_row = resolve_graph_target(TEAM, "default", rows=rows)
    assert default_row["graph_id"] == "default"
    assert default_row["stable_id"] == DEFAULT_ID
    assert record_tenant_for(default_row, control_plane_ids=True) == (TEAM, "default")


def test_the_record_tenant_is_the_target_graphs_real_id(sb, monkeypatch):
    """The route files under `(credential org, target's REAL id)` — for both a
    named graph and the default one."""
    tc, _fake = sb
    seen = _capture_tenant(monkeypatch)
    _as(_credential())

    assert tc.post(f"/v1/graphs/{CUSTOM_ID}/ingest",
                   json={"bundle": _bundle("t1"), "promotion_policy": "auto"}).status_code == 200
    assert seen[-1]["resolved"] == (CUSTOM_ID, f"org_{TEAM}_{CUSTOM_ID}"), seen[-1]
    assert seen[-1]["tenant"] == (TEAM, CUSTOM_ID), seen[-1]
    assert seen[-1]["graph"] == f"org_{TEAM}_{CUSTOM_ID}", seen[-1]

    assert tc.post("/v1/graphs/default/ingest",
                   json={"bundle": _bundle("t2"), "promotion_policy": "auto"}).status_code == 200
    # ⛔ THE SENTINEL NEVER REACHES THE RECORD — not in what the resolver handed
    # on, and not in the tenant the write ran under.
    assert seen[-1]["resolved"] == (DEFAULT_ID, f"org_{TEAM}"), seen[-1]
    assert seen[-1]["tenant"] == (TEAM, DEFAULT_ID), seen[-1]
    assert seen[-1]["tenant"][1] != "default", seen[-1]
    assert seen[-1]["graph"] == f"org_{TEAM}", seen[-1]


def test_a_graph_bound_credential_cannot_write_a_sibling_graph(sb, monkeypatch):
    """The key's own graph or nothing — a sibling in the SAME org is refused."""
    tc, _fake = sb
    seen = _capture_tenant(monkeypatch)
    _as(_credential(graph_id=CUSTOM_ID,
                    graph_namespace=f"org_{TEAM}_{CUSTOM_ID}"))

    r = tc.post(f"/v1/graphs/{DEFAULT_ID}/ingest",
                json={"bundle": _bundle("cross-graph")})
    assert r.status_code == 404, r.text
    assert r.json()["detail"]["error_code"] == "GRAPH_NOT_FOUND"
    # Refused BEFORE any SDK was opened, so nothing could have been written.
    assert not seen

    ok = tc.post(f"/v1/graphs/{CUSTOM_ID}/ingest",
                 json={"bundle": _bundle("own graph"), "promotion_policy": "auto"})
    assert ok.status_code == 200, ok.text
    assert seen[-1]["tenant"] == (TEAM, CUSTOM_ID)


def test_another_orgs_graph_is_not_found_never_written(sb, monkeypatch):
    """The org comes from the credential: naming a foreign graph is a 404, and
    the refusal does not widen onto anything."""
    tc, _fake = sb
    seen = _capture_tenant(monkeypatch)
    _as(_credential())
    r = tc.post(f"/v1/graphs/{FOREIGN_ID}/ingest",
                json={"bundle": _bundle("foreign")})
    assert r.status_code == 404, r.text
    assert not seen


# ── 3. The body cannot name a tenant ───────────────────────────────────────

@pytest.mark.parametrize("field", ["org_id", "graph", "graph_id", "tenant"])
def test_a_tenant_or_target_in_the_body_is_refused_not_ignored(sb, field):
    """pydantic's default `extra="ignore"` would make this a silent drop; the
    model forbids it, and the refusal says what to send."""
    tc, _fake = sb
    _as(_credential())
    r = tc.post(f"/v1/graphs/{CUSTOM_ID}/ingest",
                json={"bundle": _bundle(), field: "attacker-chosen"})
    assert r.status_code == 422, (field, r.status_code, r.text)
    detail = r.json()["detail"]
    assert detail["error_code"] == "INVALID_INGEST_BODY"
    assert detail["fix"], "a refusal needs a fixable third part"


@pytest.mark.parametrize("field,value,code", [
    ("granularity", "everything", "INVALID_GRANULARITY"),
    ("promotion_policy", "instant", "INVALID_PROMOTION_POLICY"),
])
def test_an_out_of_vocabulary_option_names_the_vocabulary(sb, field, value, code):
    tc, _fake = sb
    _as(_credential())
    r = tc.post(f"/v1/graphs/{CUSTOM_ID}/ingest",
                json={"bundle": _bundle(), field: value})
    assert r.status_code == 422, r.text
    detail = r.json()["detail"]
    assert detail["error_code"] == code
    assert detail["fix"]


# ── 4. The refusal contract ────────────────────────────────────────────────

def test_an_oversized_body_is_refused_with_the_knob_that_raises_it(sb, monkeypatch):
    """The cap is the handler's (the path is parameterised, so the middleware's
    EXACT-path table cannot express it) and the refusal names the setting."""
    tc, _fake = sb
    _as(_credential())
    monkeypatch.setattr(ha, "_batch_cap_bytes", lambda: 2048)
    r = tc.post(f"/v1/graphs/{CUSTOM_ID}/ingest",
                json={"bundle": _bundle("x" * 4096)})
    assert r.status_code == 413, r.text
    assert "TORTOISE_BATCH_MAX_INLINE_BYTES" in r.text


def test_a_partial_commit_is_a_409_that_carries_the_batch_id(sb, monkeypatch):
    """Phase 2 is NOT atomic. Reporting it as a clean 4xx would hide a
    half-written bundle, so the refusal says so and names the re-send."""
    from tortoise.exceptions import Phase2Error
    from tortoise.sdk import TortoiseSDK

    tc, _fake = sb
    _as(_credential())

    def _boom(self, bundle, granularity="bulk", *, promotion_policy="gated"):
        raise Phase2Error("connection write failed after points", batch_id="b-14919")

    monkeypatch.setattr(TortoiseSDK, "write_knowledge_batch", _boom)
    r = tc.post(f"/v1/graphs/{CUSTOM_ID}/ingest",
                json={"bundle": _bundle()})
    assert r.status_code == 409, r.text
    detail = r.json()["detail"]
    assert detail["error_code"] == "INGEST_PARTIAL_COMMIT"
    assert detail["batch_id"] == "b-14919"
    assert detail["fix"]


def test_a_shape_refusal_discloses_that_the_write_may_have_started(sb, monkeypatch):
    """⛔ A 422 IS NOT PROOF THAT NOTHING WROTE — the arm must SAY so (#8755).

    `sdk.py` states the hazard in its own words: an ENTITY item's caller-supplied
    `id`, or a belief prop the sanitizer refuses, "passes Phase 1 and raises in
    step 3 with the earlier items committed". So the `except ValueError` arm keeps
    422 (a SHAPE refusal is the right code for the common case) but must carry the
    disclosure that the caller has to audit before re-sending — otherwise this door
    makes the one claim its own block forbids: an all-or-nothing promise over a
    non-transactional writer.

    ⛔ THIS CASE EXISTS BECAUSE THE FIELD HAD NO TEST. `audit_required` could be
    deleted in a refactor and every suite stayed green — the "green while the claim
    dies" shape the round-2 review named (P2).
    """
    from tortoise.sdk import TortoiseSDK

    tc, _fake = sb
    _as(_credential())

    def _boom(self, bundle, granularity="bulk", *, promotion_policy="gated"):
        return (_ for _ in ()).throw(
            ValueError("'id' is server-managed and cannot be set via props."))

    monkeypatch.setattr(TortoiseSDK, "write_knowledge_batch", _boom)
    r = tc.post(f"/v1/graphs/{CUSTOM_ID}/ingest", json={"bundle": _bundle()})
    assert r.status_code == 422, r.text
    detail = r.json()["detail"]
    assert detail["error_code"] == "INGEST_REFUSED", detail
    assert detail["audit_required"] is True, (
        "a shape refusal that the writer can raise AFTER a partial write must disclose "
        "that the caller has to audit before re-sending (#8755); without this field the "
        "422 is a false atomicity claim")
    fix = detail["fix"].lower()
    assert "audit" in fix, detail["fix"]
    assert "before" in fix, detail["fix"]


def test_the_sentinel_target_is_refused_before_the_write(sb, monkeypatch):
    """The `"default"` SENTINEL is not an id: 409, and no SDK opened.

    ⛔ THIS IS THE MECHANICAL ENFORCEMENT OF THE ROUTE'S P0 CLAIM, and until this
    case existed it was justified by PROSE ALONE: the seeded fake gives the default
    row a `stable_id`, so `_resolve_ingest_target`'s `real_id == "default"` arm was
    unreachable from the suite and could have been deleted without reddening
    anything. The state it guards is REAL, not synthetic: an org whose `kind='default'`
    row does not exist yet gets the sentinel from `graph_metadata`, and its refusal
    copy ("run `POST /v1/graphs/{id}/promote` once") is never otherwise exercised.

    Reached by pinning the target row to the sentinel rather than by re-seeding the
    fake, because the fake's row shape is `_graph_row`'s and the production shape is
    the seam's — the seam is where the sentinel is minted.
    """
    import tortoise.hosted_api as _ha

    tc, _fake = sb
    seen = _capture_tenant(monkeypatch)

    def _sentinel_row(org_id, graph_ref):
        async def _inner():
            return {"id": "default", "namespace": f"org_{TEAM}", "kind": "default"}
        return _inner()

    monkeypatch.setattr(_ha, "_ingest_target_row", _sentinel_row)
    _as(_credential())

    r = tc.post(f"/v1/graphs/{DEFAULT_ID}/ingest", json={"bundle": _bundle()})
    assert r.status_code == 409, r.text
    detail = r.json()["detail"]
    assert detail["error_code"] == "INGEST_TARGET_UNRESOLVED", detail
    assert "promote" in detail["fix"], detail["fix"]
    assert not seen, "no SDK may be opened for a sentinel target — the refusal is BEFORE the write"


def test_a_phase_one_violation_writes_nothing_and_lists_every_violation(sb):
    """Phase-1 validation is the atomic half: zero mutation, all violations."""
    tc, _fake = sb
    _as(_credential())
    r = tc.post(f"/v1/graphs/{CUSTOM_ID}/ingest",
                json={"bundle": {"points": [{"content": ""}],
                                 "connections": [{"from": "nope", "to": "nah",
                                                  "relation": "about"}]},
                      "promotion_policy": "auto"})
    assert r.status_code == 422, r.text
    detail = r.json()["detail"]
    assert detail["error_code"] == "ERR_BUNDLE_INVALID"
    assert detail["violations"], detail
    assert detail["fix"]
    # Nothing landed: the graph holds none of the refused bundle.
    sdk = ha._make_sdk(graph_name=f"org_{TEAM}_{CUSTOM_ID}")
    try:
        # A PUBLIC read, not `_get_proj().g.query(...)`: the privatisation ratchet
        # (`tools/sdk_privatise.py --check`) counts untyped receivers and has no pin
        # to re-cut, so a raw count query here would red it on every PR.
        assert sdk.list_knowledge(kind="claim", limit=5)["total"] == 0
    finally:
        sdk.close()


# ── 5. The registry (self-host) lane: the same route, no record FK ─────────

def test_the_route_works_in_the_registry_lane_without_a_record_tenant(reg, monkeypatch):
    """Self-host has no `public.graphs` row, so there is no FK to file under —
    the route must NOT bind one (binding the registry graph id would displace a
    correctly declared single-tenant pair with a value the FK cannot satisfy)."""
    seen = _capture_tenant(monkeypatch)
    _as(_credential())

    sdk = ha._make_sdk(namespace="registry")
    try:
        # The quota lane reads limits off the org's `:Team` node; a graph with
        # no owning org is refused before any write (#310), so both are seeded.
        # ⛔ NEITHER SEED IS A RAW QUERY HERE. `_seed_team` is the repo's existing
        # registry seeder (`tests/test_invites_http.py`), reused rather than copied —
        # an eighth copy would +1 the privatisation ratchet
        # (`tools/sdk_privatise.py --check`, untyped `.query(` receivers, no pin to
        # re-cut). The Graph node is minted through the PUBLIC
        # `create_memory_graph`, so its id is the one the route is addressed with.
        _seed_team(sdk._get_registry(), TEAM, tier="free")
        target = sdk.create_memory_graph(TEAM, "reg", kind="custom")
    finally:
        sdk.close()
    graph_id = target["graph_id"]
    assert graph_id and graph_id != "default", target

    r = reg.post(f"/v1/graphs/{graph_id}/ingest",
                 json={"bundle": _bundle("registry lane"),
                       "promotion_policy": "auto"})
    assert r.status_code == 200, r.text
    assert r.json()["created"]["points"] == 1, r.json()
    assert seen[-1]["tenant"] is None, seen[-1]


# ── 6. The target ref: the DOOR's spellings, not a narrower set ────────────

@pytest.mark.parametrize("ref", [
    CUSTOM_ID,                              # the row id
    f"org_{TEAM}_{CUSTOM_ID}",              # the storage namespace
    f"{CUSTOM_ID}-name",                    # the unique name
    f"{CUSTOM_ID.upper()}-NAME",            # …case-insensitively
])
def test_the_target_accepts_the_refs_the_archived_door_accepted(sb, monkeypatch, ref):
    """`tools/curate_graph.py --target` takes any ref `resolve_graph_target` takes.

    The door resolved the `graph` argument by id, `stable_id`, namespace or unique
    name, so a route that accepted only an id would force the caller's migration to
    change its `--target` semantics as well as its transport — and the caller's
    `--target` goes into the PATH segment, so the route is the thing that must
    accept it. Each spelling here must land on the SAME graph.
    """
    tc, _fake = sb
    seen = _capture_tenant(monkeypatch)
    _as(_credential())
    r = tc.post(f"/v1/graphs/{ref}/ingest",
                json={"bundle": _bundle(f"ref {ref}"), "promotion_policy": "auto"})
    assert r.status_code == 200, (ref, r.text)
    assert r.json()["target_graph_id"] == CUSTOM_ID, r.json()
    assert seen[-1]["tenant"] == (TEAM, CUSTOM_ID), seen[-1]


def test_two_graphs_with_one_name_are_refused_not_guessed(sb, monkeypatch):
    """A name matching two graphs is a 409 with the candidates.

    Picking one silently is a wrong-graph write the caller cannot detect — the
    failure class `resolve_graph_target` refuses for, and the reason the route
    resolves refs in the same precedence order (an id always wins over a name).
    """
    tc, fake = sb
    seen = _capture_tenant(monkeypatch)
    twin = "g_14919twin00004"
    fake.seed("graphs", [_graph_row(TEAM, twin, "custom", f"org_{TEAM}_{twin}")])
    # Both custom rows now carry the SAME name.
    for row in fake.tables["graphs"]:
        if row["id"] in (CUSTOM_ID, twin):
            row["name"] = "shared-name"
    _as(_credential())

    r = tc.post("/v1/graphs/shared-name/ingest", json={"bundle": _bundle()})
    assert r.status_code == 409, r.text
    detail = r.json()["detail"]
    assert detail["error_code"] == "INGEST_TARGET_AMBIGUOUS"
    assert sorted(detail["candidates"]) == sorted([CUSTOM_ID, twin]), detail
    assert detail["fix"]
    # …and NOTHING was opened, so no wrong graph could have been written.
    assert not seen
    # An ID still wins over the collided name.
    ok = tc.post(f"/v1/graphs/{twin}/ingest",
                 json={"bundle": _bundle("by id"), "promotion_policy": "auto"})
    assert ok.status_code == 200, ok.text
    assert ok.json()["target_graph_id"] == twin


def test_a_target_row_with_no_namespace_is_refused_before_the_write(sb, monkeypatch):
    """A namespace-less CUSTOM row is a 409 naming the MISSING FIELD, before any SDK.

    An earlier cut filled a namespace-less row from `_default_graph_name` and claimed
    parity with that helper's org-wide branch — but the value is consumed by
    `_data_sdk`'s GRAPH-BOUND branch, where `_assert_graph_owned` compares it to the
    row's own (EMPTY) namespace, so the route's own 409 was unreachable and the
    outcome was `_assert_graph_owned`'s 403 GRAPH_MISMATCH, whose copy tells the
    caller their credential drifted and to mint a fresh key. The fallback is gone;
    this pins that the refusal is now OURS, names the field, and opens no SDK.

    ⛔ THE DEFAULT ROW IS A DIFFERENT CASE AND IS DELIBERATELY NOT THIS ARM: the
    `list_memory_graphs` seam fills a default row's namespace from the org pointer
    (`teams.graph_name`) when the row's own is empty, so the route cannot see the
    emptiness — and a default row that disagrees with its org pointer then fails
    closed inside `_assert_graph_owned` (403), which is the pre-existing contract for
    every graph-bound write, not something this route introduced.
    """
    tc, fake = sb
    seen = _capture_tenant(monkeypatch)
    for row in fake.tables["graphs"]:
        if row["id"] == CUSTOM_ID:
            row["namespace"] = ""
    _as(_credential())

    r = tc.post(f"/v1/graphs/{CUSTOM_ID}/ingest", json={"bundle": _bundle()})
    assert r.status_code == 409, r.text
    detail = r.json()["detail"]
    assert detail["error_code"] == "INGEST_TARGET_UNRESOLVED", detail
    assert "namespace" in detail["message"], detail
    assert detail["fix"]
    assert not seen, "no SDK may be opened for a target with no namespace"


# ── 7. The FILTER, not only the resolver ───────────────────────────────────

# ⛔ THESE TWO ARMS TEST THE FUNCTION, NOT THE ENDPOINT, AND THAT IS THE POINT. At
# the HTTP layer a tombstoned or foreign row is refused TWICE — here by `_active`,
# and again downstream by `_assert_graph_owned` — so an endpoint-level assertion
# passes with the filter deleted (measured: `candidates = list(rows)` left the whole
# file green, #15164 review round 3, P2). Grading the RESOLVER is what makes the
# filter load-bearing instead of decorative.

def _resolve(ref: str, org_id: str = TEAM):
    """`_ingest_target_row` synchronously — the resolution only, no HTTP, no write."""
    import asyncio

    return asyncio.run(ha._ingest_target_row(org_id, ref))


def test_a_graph_named_default_does_not_hijack_the_sentinel_request(sb, monkeypatch):
    """The sentinel is answered by KIND, before any name match — deliberately.

    ⛔ THIS PINS BEHAVIOUR THE DOCSTRING USED TO GET BACKWARDS (#15164 review round 3, P2).
    `_ingest_target_row`'s ladder listed the name arm as step 4 and the `"default"`
    sentinel as step 5, i.e. the reverse of what the code does, so a graph uniquely NAMED
    `default` read as reachable by name and was not. The behaviour is the right one —
    a caller asking for `default` means the ORGANIZATION'S default graph, not a graph
    somebody happened to name `default` — so the ladder is documented as it is, and this
    arm keeps it from being "fixed" into the name-first order later.

    The door diverges here on purpose (`mcp_auth.resolve_graph_target` has no kind arm),
    which the docstring now states instead of claiming the whole ladder is the door's.
    """
    _tc, _fake = sb
    real = ha._registry_graph_list

    def _with_named_default(org_id: str) -> list[dict]:
        return [*real(org_id),
                {"graph_id": "g_14919nameddefault", "stable_id": None, "org_id": TEAM,
                 "name": "default", "kind": "custom",
                 "namespace": f"org_{TEAM}_named", "status": "active"}]

    monkeypatch.setattr(ha, "_registry_graph_list", _with_named_default)

    resolved = _resolve("default")
    assert resolved is not None, "the sentinel request resolved to nothing"
    assert resolved["id"] == DEFAULT_ID, (
        f"a graph NAMED `default` hijacked the sentinel request: resolved {resolved!r}. "
        "Asking for `default` means the organization's DEFAULT graph (by kind); a "
        "same-named custom graph must not be picked silently — that is a wrong-graph "
        "write the caller cannot detect")


def test_a_tombstoned_row_does_not_resolve(sb, monkeypatch):
    """`_active`'s status rule: a soft-deleted row must stop resolving on the next call.

    The registry lane can carry `status='deleted'` on a node; the reader is patched to
    return one, because the shipped readers drop it themselves — which is exactly why
    the rule needs its OWN arm. ⛔ THIS ARM PINS THE RULE, IT DOES NOT DISCRIMINATE
    THE SPELLING: `!= "deleted"` also refuses a tombstone. The spelling's difference is
    the ORG predicate (below) and free-text junk statuses (`graphs.status` is free text
    with no CHECK — `20261028000001` §"status is free text"), so the arm that falsifies
    a re-spelling is `test_a_foreign_org_row_does_not_resolve`.
    """
    _tc, _fake = sb
    real = ha._registry_graph_list

    def _with_tombstone(org_id: str) -> list[dict]:
        return [*real(org_id),
                {"graph_id": "g_14919tombstone", "stable_id": None, "org_id": TEAM,
                 "name": "tombstoned", "kind": "custom",
                 "namespace": f"org_{TEAM}_dead", "status": "deleted"}]

    monkeypatch.setattr(ha, "_registry_graph_list", _with_tombstone)
    for ref in ("g_14919tombstone", f"org_{TEAM}_dead", "tombstoned"):
        assert _resolve(ref) is None, (
            f"{ref!r} resolved to a soft-deleted row — the tombstone rule is graded "
            "by nothing at this call site")


def test_a_foreign_org_row_does_not_resolve(sb, monkeypatch):
    """`_active`'s workspace rule: another org's row is not nameable from here.

    `_active`'s docstring says this predicate exists so a future reader change cannot
    turn the resolver into the IDOR the decision names. The reader is patched to hand
    back a foreign row; the resolver must refuse it by id, by namespace AND by name.
    Falsified: with `candidates = list(rows)` or with the pre-review spelling
    `status != "deleted"` (which dropped this predicate) all three refs resolve —
    measured, this arm reds under that spelling.
    """
    _tc, _fake = sb
    real = ha._registry_graph_list

    def _with_foreign(org_id: str) -> list[dict]:
        return [*real(org_id),
                {"graph_id": FOREIGN_ID, "stable_id": None, "org_id": OTHER_TEAM,
                 "name": "foreign-graph", "kind": "custom",
                 "namespace": f"org_{OTHER_TEAM}_{FOREIGN_ID}", "status": "active"}]

    monkeypatch.setattr(ha, "_registry_graph_list", _with_foreign)
    for ref in (FOREIGN_ID, f"org_{OTHER_TEAM}_{FOREIGN_ID}", "foreign-graph"):
        assert _resolve(ref) is None, (
            f"{ref!r} resolved to ANOTHER workspace's row — a token for this org "
            "could open and write a graph it does not hold")
    # …and the ACTIVE, owned row still resolves, so the arm is not passing because
    # the patched reader broke resolution altogether.
    assert _resolve(CUSTOM_ID) == {"id": CUSTOM_ID,
                                   "namespace": f"org_{TEAM}_{CUSTOM_ID}",
                                   "kind": "custom"}, "the patched reader broke the happy path"
