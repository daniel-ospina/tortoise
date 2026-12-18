"""Pins for #14858 — the orgs a test fixture creates are TORN DOWN, strictly.

The defect: the hosted e2e suite (``tests/e2e/hosted/conftest.py::
tenant_factory``) and the record/cloud-backed ``provision_test_user`` both
created real orgs, and neither deleted them. On a URI-backed session
``provision_test_user`` minted THREE graphs per call on the server
(``test_e2e_<hex>_tortoise``, its ``_control_plane`` twin, ``org_<name>``)
while its temp dir reclaimed none of them — the population the drift reaper
(#14565) measures.

What is pinned here, so a refactor cannot drop it silently:

1. **Behaviour** — after ``teardown_org`` the org's graphs are GONE and its
   registry nodes are gone (the issue's acceptance: "the org's graph is GONE
   after teardown").
2. **The falsifier** — a drop that does not land RAISES, so the creating test
   fails instead of passing with a leak ("teardown that fails to delete the
   graph fails the test").
3. **Wiring** — both fixtures still call their teardown from a finalisation.
4. **No drift from the product** — the owner anchor the hosted teardown signs
   in as is the product's own ``reg-<sha256(email.lower())[:12]>`` identity, and the
   registry node cascade covers the labels the product's cascade covers
   (``hosted_api._purge_registry_org``, #13218).
"""

from __future__ import annotations

import os
import re
import uuid
from pathlib import Path

import pytest

from tests._org_teardown import (
    OrgTeardownError,
    graph_names,
    register_identity,
    teardown_org,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def _make_org(sdk, name: str = "e2e-ab12cd34"):
    """One org + its default graph, exactly as the fixtures build it."""
    team = sdk._org_create(name)
    return team


@pytest.fixture
def uri_shaped_sdk(tmp_path):
    """A SDK shaped exactly like the fixture's: random namespace, session store.

    Built with NO explicit db path (unlike ``provision_test_user``'s temp dir)
    so the SESSION decides the store: under ``TORTOISE_DB_URI`` this lands on
    the server (where the leak is real and the post-close check is
    meaningful), and in an embedded carve-out lane it stays local.
    """
    from tortoise.sdk import TortoiseSDK

    namespace = f"test_e2e_{os.urandom(4).hex()}"
    sdk = TortoiseSDK(namespace=namespace)
    try:
        yield sdk, namespace
    finally:
        sdk.close()


def _write_free_handle():
    """A raw handle that does NOT materialise what it looks at (#11113).

    ``skip_health_check=True, ensure_indexes=False`` is the declared pair for
    write-freedom; a plain projection bind CREATES an absent graph (that is
    how a "gone" graph came back to life in an earlier draft of this test).
    """
    from tortoise.projection import FalkorProjection

    uri = os.environ.get("TORTOISE_DB_URI", "")
    return FalkorProjection.from_uri(uri, graph_name="tortoise",
                                     skip_health_check=True,
                                     ensure_indexes=False)


def test_teardown_org_drops_every_graph_and_the_org(uri_shaped_sdk):
    """#14858 acceptance: the org's graph is GONE after teardown.

    "Gone" is asserted over the WHOLE set the teardown enumerates — the
    fixture family mints more than one graph, and reclaiming only the org's
    default would leave the SDK's data graph and its control plane behind.

    ⛔ The ORDER in this test is load-bearing, and an earlier draft got it
    wrong: reading the REGISTRY (``sdk._get_registry()``) after the drops
    re-materialises the control-plane graph (#11113) — the graph comes back
    and the "gone" claim becomes false one line later. So the test asserts
    graphs first, closes, and only then re-reads with a write-free handle.
    """
    sdk, namespace = uri_shaped_sdk
    team = _make_org(sdk)
    db = sdk._get_proj().db

    before = sorted(g for g in graph_names(db) if g.startswith(namespace))
    assert before, ("fixture mint should have produced a namespace graph; "
                    "an empty set would make this test vacuous")
    assert team["graph_name"] in graph_names(db), (
        f"the org's default graph {team['graph_name']!r} must exist before "
        f"teardown, else the assertion below proves nothing")

    dropped = teardown_org(sdk, team["id"], namespace=namespace,
                           team_graph_name=team["graph_name"])
    assert dropped, "teardown reported nothing dropped — it did no work"

    after = [g for g in graph_names(db)
             if g.startswith(namespace) or g == team["graph_name"]]
    assert after == [], f"graphs survived teardown: {after} (dropped={dropped})"

    # The host of the leak is the SERVER; an embedded store is disposed with
    # its temp dir, so there is nothing durable to re-read there.
    from tortoise.config import is_db_uri

    if not is_db_uri(os.environ.get("TORTOISE_DB_URI")):
        pytest.skip("embedded store — the temp dir disposes it; durable check "
                    "runs on the URI lane")
    sdk.close()
    raw = _write_free_handle()
    try:
        still = [g for g in graph_names(raw.db)
                 if g.startswith(namespace) or g == team["graph_name"]]
    finally:
        try:  # noqa: SIM105
            raw.close()
        except Exception:
            pass
    assert still == [], (
        f"graphs came BACK after the SDK closed: {still} — a late projection "
        f"bind re-materialised them (#11113), so the teardown is not durable")


def test_teardown_is_strict_when_a_drop_does_not_land(uri_shaped_sdk, monkeypatch):
    """#14858 falsifier: a teardown that fails to delete the graph FAILS.

    Two silent-pass shapes are covered by the same contract:

    * the guarded delete refuses (lock) and transmits nothing;
    * a drop "succeeds" but the graph is still there.

    Both must surface as ``OrgTeardownError`` — a fixture finalisation raise is
    what turns them into a red test.
    """
    sdk, namespace = uri_shaped_sdk
    team = _make_org(sdk)

    import tortoise.graph_delete_guard as guard

    real = guard.safe_graph_delete

    def _refuse(db, name, **kwargs):
        return False  # the guard's "ambiguous" answer: nothing transmitted

    monkeypatch.setattr(guard, "safe_graph_delete", _refuse)
    try:
        with pytest.raises(OrgTeardownError) as exc:
            teardown_org(sdk, team["id"], namespace=namespace,
                         team_graph_name=team["graph_name"])
    finally:
        # ⛔ CLEAN UP AFTER THE FALSIFIER. A test that mints the leak population
        # to prove the teardown refuses would otherwise LEAVE it — three graphs
        # per run, in the very file whose subject is not leaking.
        monkeypatch.setattr(guard, "safe_graph_delete", real)
        teardown_org(sdk, team["id"], namespace=namespace,
                     team_graph_name=team["graph_name"])

    assert "survived teardown" in str(exc.value)
    # The name must appear, so an operator reading the red knows WHICH graph.
    assert team["graph_name"] in str(exc.value)


def test_a_REGISTRY_READ_FAILURE_refuses_to_tear_down(uri_shaped_sdk, monkeypatch):
    """Fail CLOSED: an unreadable registry must not delete the naming rows.

    The ``:Graph`` rows are the ONLY place a custom graph's namespace is
    recorded, and the cascade deletes them moments later. Swallowing a query
    error (returning ``[]``) would therefore orphan every custom graph
    *permanently* while the teardown reported success — the #13205 leak made
    irreversible by its own fix (#14858 review round 2, reproduced).
    """
    sdk, namespace = uri_shaped_sdk
    team = _make_org(sdk)

    import tests._org_teardown as teardown_mod

    real = teardown_mod._registry_graph_rows
    calls = {"n": 0}

    def _boom_once(inner_sdk, org_id):
        calls["n"] += 1
        if calls["n"] == 1:
            raise OrgTeardownError("registry unreadable")
        return real(inner_sdk, org_id)

    monkeypatch.setattr(teardown_mod, "_registry_graph_rows", _boom_once)
    with pytest.raises(OrgTeardownError):
        teardown_org(sdk, team["id"], namespace=namespace,
                     team_graph_name=team["graph_name"])
    assert calls["n"] == 1, "the refused teardown issued further registry reads"
    # Nothing may have been dropped: refusing means NOT HALF-DOING IT.
    still_there = teardown_mod.org_graph_names(
        sdk, team["id"], namespace=namespace,
        team_graph_name=team["graph_name"])
    assert team["graph_name"] in still_there, (
        "the refused teardown dropped a graph anyway")
    assert sum(teardown_mod.org_nodes_present(sdk, team["id"]).values()) > 0, (
        "the refused teardown deleted registry rows — the custom graphs' only names")

    monkeypatch.undo()
    teardown_org(sdk, team["id"], namespace=namespace,
                 team_graph_name=team["graph_name"])


def test_one_raising_drop_does_not_abort_the_OTHERS(uri_shaped_sdk):
    """A mid-list raise must not leave every LATER graph resident AND unreported.

    Measured in round 2: a transient ``GRAPH.LIST`` error inside the presence
    read aborted the per-graph loop, so all three graphs of the org survived and
    the ``:Graph`` rows (already deleted by then) no longer named them.

    The contract now: the remaining graphs are still dropped, and the one that
    could not be dropped is NAMED in the raised error (a leaked graph that
    nothing names is unrecoverable).
    """
    sdk, namespace = uri_shaped_sdk
    db = sdk._get_proj().db          # captured once; never re-bound below
    team = _make_org(sdk)

    import tests._org_teardown as teardown_mod

    real = teardown_mod._drop_graph
    seen: list[str] = []

    def _explode_on_the_first(db, name, **kwargs):
        seen.append(name)
        if len(seen) == 1:
            raise TimeoutError("transient GRAPH.LIST failure")
        return real(db, name, **kwargs)

    teardown_mod._drop_graph = _explode_on_the_first
    try:
        with pytest.raises(OrgTeardownError) as exc:
            teardown_org(sdk, team["id"], namespace=namespace,
                         team_graph_name=team["graph_name"])
    finally:
        teardown_mod._drop_graph = real

    assert len(seen) > 1, "one raise aborted the remaining drops"
    assert seen[0] in str(exc.value), (
        "the graph that could not be dropped is not named in the error — "
        "a leaked graph nothing names is unrecoverable")
    # The retry after the injected fault disposes whatever the first drop missed.
    teardown_org(sdk, team["id"], namespace=namespace,
                 team_graph_name=team["graph_name"])
    # ⛔ PHYSICAL FIRST, REGISTRY SECOND — AND THAT ORDER IS THE TEST.
    # `org_nodes_present` binds the registry, and a query on an ABSENT graph
    # MATERIALISES it (#11113), so the registry read re-creates the empty
    # control-plane graph. Checking nodes first and graphs second reported a
    # leftover the teardown had not left (#14858 review 6): the property is
    # "the teardown dropped everything", measured on a handle that binds
    # nothing, before any registry read happens.
    residue = teardown_mod._physical_graphs_for(
        db, team["id"], namespace=namespace,
        team_graph_name=team["graph_name"])
    assert residue == [], f"graphs survived the follow-up teardown: {residue}"
    assert not any(teardown_mod.org_nodes_present(sdk, team["id"]).values()), (
        "registry nodes survived the follow-up teardown")
    # …and the registry read that check just did re-materialised the control
    # plane, which is why the graph check above could not come second.
    assert teardown_mod._physical_graphs_for(
        db, team["id"], namespace=namespace,
        team_graph_name=team["graph_name"]), (
        "the registry read after teardown did NOT re-materialise the control "
        "plane — the ordering hazard this test documents has changed")


def test_teardown_drops_a_CUSTOM_graph_named_by_its_registry_node(uri_shaped_sdk):
    """A custom graph is named ``org_{org_id}_{gid}`` — NOT by the namespace.

    ``sdk._graph_create`` writes a ``:Graph`` node whose ``namespace`` is that
    shape (``sdk.py::_graph_create``). An enumeration that only matched the
    fixture's own random namespace would drop nothing for it and then delete
    the row that could still name it — a silent leak of exactly the #13205
    shape, in the branch whose purpose is stopping it.
    """
    sdk, namespace = uri_shaped_sdk
    team = _make_org(sdk)
    custom = sdk._graph_create(team["id"], "demo", kind="custom")
    custom_ns = custom["namespace"]
    assert custom_ns.startswith(f"org_{team['id']}_"), (
        f"the custom namespace shape moved ({custom_ns!r}) — re-derive the "
        f"ownership prefix this teardown matches on")

    db = sdk._get_proj().db
    # Materialise the namespace so there is a real graph to drop (a custom
    # namespace is not minted until a consumer exists — `_graph_create` only
    # records it).
    # ⛔ `.query(`, not `.ro_query(`: this statement's job is to MATERIALISE the
    # namespace, and `GRAPH.RO_QUERY` refuses a graph that does not exist yet
    # (measured: `Invalid graph operation on empty key`), so the read-only verb
    # cannot stand in here. The residue it leaves is deliberate.
    db.select_graph(custom_ns).query("RETURN 1")
    assert custom_ns in graph_names(db), "custom graph did not materialise"

    teardown_org(sdk, team["id"], namespace=namespace,
                 team_graph_name=team["graph_name"])

    assert custom_ns not in graph_names(db), (
        f"custom graph {custom_ns!r} survived teardown")
    reg = sdk._get_registry()
    rows = reg.query("MATCH (g:Graph {org_id:$tid}) RETURN count(g)",
                     params={"tid": team["id"]}).result_set
    assert int(rows[0][0]) == 0, "the org's :Graph nodes survived teardown"


def test_a_transient_lock_refusal_is_RETRIED_not_red(uri_shaped_sdk, monkeypatch):
    """One refusal is contention on a shared instance, not a leak.

    ``safe_graph_delete`` refuses while a peer holds ``tortoise:graph-delete-lock``
    — real on a shared ``TORTOISE_DB_URI`` where several lanes delete graphs at
    once. Reporting that as ``OrgTeardownError`` would red an innocent test
    that merely used `test_user`: a false red with no defect behind it.

    Pinned as RETRY SEMANTICS, not as "it did not raise": a permanently-refusing
    fake (the falsifier test) also rides through the attempts, so a teardown
    with ``attempts=1`` would satisfy it. Here the fake refuses, then succeeds —
    so this test reds if the retry loop is removed.
    """
    sdk, namespace = uri_shaped_sdk
    team = _make_org(sdk)

    import tests._org_teardown as teardown_mod
    import tortoise.graph_delete_guard as guard

    real = guard.safe_graph_delete
    calls = {"n": 0, "waits": []}

    def _refuse_once(db, name, **kwargs):
        calls["n"] += 1
        # ⛔ PIN THE WAIT SCHEDULE, not just "it retried". The round-2 finding was
        # that three DEFAULT attempts cost ~30 s per graph because each call is
        # itself a full lock wait. `**kwargs` alone would absorb either form, so
        # the schedule is asserted here: every attempt must carry an explicit
        # `wait_s` from the short-then-long constant.
        calls["waits"].append(kwargs.get("wait_s", "<default>"))
        if calls["n"] == 1:
            return False  # a peer holds the lock: nothing transmitted
        return real(db, name, **kwargs)

    monkeypatch.setattr(guard, "safe_graph_delete", _refuse_once)
    dropped = teardown_org(sdk, team["id"], namespace=namespace,
                           team_graph_name=team["graph_name"])

    assert calls["n"] > 1, (
        "the refusal was not retried — one contention would red an innocent "
        "test with no defect behind it")
    assert calls["waits"][:2] == list(teardown_mod._DELETE_WAIT_S[:2]), (
        f"the retry does not use the short-then-long schedule: {calls['waits']}. "
        f"Default waits per attempt would cost ~30 s per graph (a full lock "
        f"wait each), ~90 s per fixture finalisation, on the shared instance "
        f"the retry exists for (#14858 review 2)")
    assert sum(teardown_mod._DELETE_WAIT_S) <= 12.0, (
        "the delete-attempt schedule can block a finalisation for too long")
    assert dropped, "teardown reported nothing dropped"


def test_an_UNATTRIBUTABLE_graph_row_FAILS_CLOSED(uri_shaped_sdk, monkeypatch):
    """A row whose namespace is not this org's must STOP the teardown (#14858 r4).

    The cascade deletes every `:Graph` row of the org. If one of those rows names
    a namespace the ownership filter refuses, deleting the row would leave the
    physical graph unnameable by anything, and deleting the graph could hit
    another tenant. Warning-and-continuing did exactly the first: the row was
    destroyed, the graph stayed, and `survivors` could not see it because it was
    never enumerated — a clean report over a permanent leak.
    """
    sdk, namespace = uri_shaped_sdk
    team = _make_org(sdk)

    import tests._org_teardown as teardown_mod

    real = teardown_mod._registry_graph_rows
    monkeypatch.setattr(
        teardown_mod, "_registry_graph_rows",
        lambda _sdk, _tid: [("someone-elses-namespace", "g-foreign")])

    try:
        with pytest.raises(OrgTeardownError) as exc:
            teardown_org(sdk, team["id"], namespace=namespace,
                         team_graph_name=team["graph_name"])
    finally:
        monkeypatch.setattr(teardown_mod, "_registry_graph_rows", real)

    assert "someone-elses-namespace" in str(exc.value), (
        f"the unattributable row was not named in the refusal: {exc.value!r}")
    # Nothing may have been dropped: refusing means the org is left intact for a
    # human, not half-disposed with its rows gone.
    assert sum(teardown_mod.org_nodes_present(sdk, team["id"]).values()) > 0, (
        "the refused teardown deleted registry rows anyway — the graph is now "
        "unnameable")

    teardown_org(sdk, team["id"], namespace=namespace,
                 team_graph_name=team["graph_name"])


def test_a_raise_INSIDE_org_create_leaks_nothing(uri_shaped_sdk, monkeypatch):
    """The setup-ERROR path, end to end against a real instance (#14858 r5).

    `_org_create` materialises the org's DEFAULT graph as the opaque
    `org_<tid>` (#16812) — which does NOT start with the fixture's
    `test_e2e_<hex>` namespace — and its own rollback deletes only the `Team`
    node. So a namespace-only teardown reported `[]` while the default graph
    stayed: permanent, and unreapable (the reaper refuses a graph that maps to
    no org). The fixture captures the minted `ulid` at its source; this test
    reads the surviving Team row (the audit raise is outside `_org_create`'s
    rollback try) for the deterministic `org_{tid}` name.
    """
    import tests._org_teardown as teardown_mod

    sdk, namespace = uri_shaped_sdk
    org_name = f"e2e-{uuid.uuid4().hex[:8]}"

    # The audit write is the last thing `_org_create` does, AFTER its rollback
    # window (sdk.py) — so this leaves the graphs behind exactly as a real
    # failure there would.
    monkeypatch.setattr(sdk, "_audit",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")),
                        raising=False)
    with pytest.raises(RuntimeError):
        sdk._org_create(org_name)

    rows = sdk._get_registry().query(
        "MATCH (t:Team {name:$n}) RETURN t.id, t.graph_name",
        params={"n": org_name}).result_set
    assert len(rows) == 1, rows
    team_id, graph_name = rows[0]
    assert graph_name == f"org_{team_id}", (team_id, graph_name)
    present = graph_names(sdk._get_proj().db)
    assert graph_name in present, (
        "the reproduction did not leave the org's default graph behind — the "
        f"test would prove nothing; present={present}")
    record = {"sdk": sdk, "org_id": None, "namespace": namespace,
              "graph_name": graph_name, "uri_backed": True}

    # ⛔ `teardown_record` — the FIXTURE'S OWN DOOR, not the helper by hand.
    # Mutation-attribution (#14858 review 12) showed the hand-built helper call
    # left the fixture's forwarding unpinned: deleting the provisional
    # `org_<name>` argument from the fixture kept this test GREEN, because the
    # test re-supplied the argument itself.
    left = teardown_mod.teardown_record(record)

    assert left == [], f"the failed setup's graphs survived teardown: {left}"
    after = [g for g in graph_names(sdk._get_proj().db)
             if (g.startswith(namespace) or g == graph_name)]
    assert after == [], f"graphs still present after the teardown: {after}"


def test_a_graph_CREATED_AFTER_the_listing_is_still_dropped(uri_shaped_sdk,
                                                           monkeypatch):
    """The registry read materialises a graph the first listing cannot see r6.

    `sdk._get_registry()` binds a graph, and a query on an ABSENT graph creates
    its key (#11113). So the ordering matters: a name list built BEFORE the
    registry work cannot contain the graph that work just created, and that name
    is then missing from the drop loop, the survivor check, the raise and the
    returned list — a clean report over a graph the teardown itself minted.
    """
    sdk, namespace = uri_shaped_sdk
    team = _make_org(sdk)

    import tests._org_teardown as teardown_mod

    real = teardown_mod._registry_graph_rows
    late_name = f"{namespace}_late"

    def _materialise_a_graph(_sdk, _tid):
        # Exactly what the bind does: a graph absent at enumeration time comes
        # into existence during the registry work.
        # `.query(` for the same reason as above: it is what CREATES the graph.
        _sdk._get_proj().db.select_graph(late_name).query("RETURN 1")
        return real(_sdk, _tid)

    monkeypatch.setattr(teardown_mod, "_registry_graph_rows",
                        _materialise_a_graph)
    try:
        dropped = teardown_org(sdk, team["id"], namespace=namespace,
                               team_graph_name=team["graph_name"])
    finally:
        monkeypatch.setattr(teardown_mod, "_registry_graph_rows", real)

    assert late_name in dropped, (
        f"the graph created during the registry read was not dropped: "
        f"dropped={dropped}")
    residue = teardown_mod._physical_graphs_for(
        sdk._get_proj().db, team["id"], namespace=namespace,
        team_graph_name=team["graph_name"])
    assert residue == [], f"graphs survived: {residue}"


def test_a_NAMELESS_graph_row_also_fails_closed(uri_shaped_sdk, monkeypatch):
    """A `:Graph` row with no namespace is the sibling of the foreign one.

    The cascade deletes the row moments later, so a warning-and-continue leaves
    the physical graph unnameable by anything — the same hazard round 4 fixed
    for a *foreign* namespace, left open for a *missing* one (#14858 review 5).
    """
    sdk, namespace = uri_shaped_sdk
    team = _make_org(sdk)

    import tests._org_teardown as teardown_mod

    real = teardown_mod._registry_graph_rows
    monkeypatch.setattr(teardown_mod, "_registry_graph_rows",
                        lambda _sdk, _tid: [(None, "g-nameless")])

    try:
        with pytest.raises(OrgTeardownError) as exc:
            teardown_org(sdk, team["id"], namespace=namespace,
                         team_graph_name=team["graph_name"])
    finally:
        monkeypatch.setattr(teardown_mod, "_registry_graph_rows", real)

    assert "no usable namespace" in str(exc.value)
    assert sum(teardown_mod.org_nodes_present(sdk, team["id"]).values()) > 0, (
        "the refused teardown deleted registry rows anyway")

    teardown_org(sdk, team["id"], namespace=namespace,
                 team_graph_name=team["graph_name"])


def test_drop_namespace_graphs_disposes_a_FAILED_setup(uri_shaped_sdk):
    """A raise inside `_org_create` leaves graphs with no org id (#14858 r4).

    The SDK's redirect materialises `test_e2e_<ns>_tortoise` and its
    `_control_plane` twin on its FIRST lookups, before any org exists, and
    `_org_create`'s own rollback deletes only the `Team` node. The provisional
    record carries the namespace so those graphs can still be found.
    """
    import tests._org_teardown as teardown_mod

    sdk, namespace = uri_shaped_sdk
    # Touch the two lookups the way `_org_create` does, without an org.
    sdk._get_proj()
    sdk._get_registry()

    before = [g for g in graph_names(sdk._get_proj().db)
              if g.startswith(namespace)]
    assert before, "the setup did not materialise the expected graphs"

    left = teardown_mod.drop_namespace_graphs(sdk, namespace)

    assert left == [], f"graphs survived the namespaced teardown: {left}"
    assert not [g for g in graph_names(sdk._get_proj().db)
                if g.startswith(namespace)], (
        "the namespace still holds graphs after drop_namespace_graphs")


def test_register_identity_is_the_products_own_anchor():
    """The hosted teardown signs in as the identity the PRODUCT seeds.

    ``hosted_api.register_user`` passes ``p_identity=f"reg-{sha256(email.lower())
    [:12]}"`` to ``provision_org`` (Supabase lane) and, since #14858, writes
    the same anchor as the registry lane's OWNER membership. A teardown that
    derived its own string would 403 on the delete door — so the derivation is
    pinned against the product's source, not against a copy of itself.
    """
    src = (REPO_ROOT / "tortoise" / "hosted_api.py").read_text(encoding="utf-8")
    assert re.search(
        r'"p_identity":\s*f"reg-\{_hashlib\.sha256\(\s*email\.lower\(\)\.encode\(\)'
        r'\)\.hexdigest\(\)\[:12\]\}"', src), (
        "the product's register anchor composition changed — "
        "tests/_org_teardown.register_identity must be re-derived from it")

    import hashlib
    for email in ("e2e-ab12cd34@e2e.premise-labs.dev", "Mixed.Case@Example.COM"):
        assert register_identity(email) == (
            "reg-" + hashlib.sha256(email.lower().encode()).hexdigest()[:12])


def test_registry_lane_seeds_the_owner_membership():
    """#14858: an API-registered org must HAVE an owner, or it can never be deleted.

    Supabase's ``provision_org`` upserts an owner membership on the ``reg-``
    identity; the registry lane wrote none, so ``_require_owner`` (export /
    delete) answered 403 to every principal and the org was unclosable — which
    is why the hosted suite's teardown had no door to use. This pins the
    parity, in the register function's own body.
    """
    src = (REPO_ROOT / "tortoise" / "hosted_api.py").read_text(encoding="utf-8")
    body = src[src.index("async def register_user"):]
    body = body[:body.index("\n# ── Email signup")]
    # Narrow to the REGISTRY lane's own branch: the Supabase lane legitimately
    # mentions memberships (`provision_org`, `membership_by_identity`), so a
    # check over the whole function would stay green with the registry fix
    # deleted — a pin that grades nothing.
    reg_lane = body[body.index('sdk = _make_sdk(namespace="registry")'):]
    assert "_reg_identity" in reg_lane and "role: 'owner'" in reg_lane, (
        "the registry register lane no longer seeds the owner membership — "
        "a register-created org becomes undeletable again (#14858)")


def test_the_registry_cascade_covers_the_products_node_set():
    """The teardown's node cascade must not fall behind the product's (#13218).

    ``hosted_api._purge_registry_org`` is the ONE org cascade; this helper
    mirrors its node statements because it runs in-process on a fixture's own
    SDK. If the product adds a labelled node to an org, a teardown that did not
    follow would leave it behind — so the label sets are compared.
    """
    product = (REPO_ROOT / "tortoise" / "hosted_api.py").read_text(encoding="utf-8")
    start = product.index("def _purge_registry_org")
    product_body = product[start:start + 3000]

    helper = (REPO_ROOT / "tests" / "_org_teardown.py").read_text(encoding="utf-8")
    helper_body = helper[helper.index("def _purge_registry_org_nodes"):
                         helper.index("def org_nodes_present")]

    # ⛔ MATCH THE LABEL, NOT THE PRODUCT'S VARIABLE NAME. Keying the pattern on
    # `(?:m|k|i|t)` made a statement spelled `MATCH (g:Graph …)` invisible, and
    # left the helper's own `:Graph` step unpinned — delete that step from
    # `_purge_registry_org_nodes` and this pin stayed green (#14858 review 11).
    labels = re.findall(r"MATCH \((\w+):(\w+)", product_body)
    # NOTE: the product's cascade does NOT include `:Graph` (its `_Graph` rows
    # are removed elsewhere); the helper deliberately deletes them too, because
    # they are the only rows that name a custom graph. That extra step is pinned
    # by name below — a label-set comparison cannot see it.
    labels = [lbl for _, lbl in labels]
    assert labels, "could not read the product cascade's labels — fix this pin"
    for label in sorted(set(labels)):
        assert f":{label}" in helper_body, (
            f"the product's org cascade deletes :{label} nodes but "
            f"tests/_org_teardown._purge_registry_org_nodes does not — "
            f"a torn-down org would leave them behind (#14858)")
    # The `:Graph` step is the one whose absence is INVISIBLE at runtime when the
    # row is gone: `org_nodes_present` reports `graph: 0` either way, and the
    # custom graph's only name is the row. Pin it by name.
    assert "MATCH (g:Graph {org_id:$tid}) DETACH DELETE g" in helper_body, (
        "the helper no longer deletes the org's :Graph rows — every custom "
        "graph becomes unnameable")


def test_both_fixtures_still_call_their_teardown():
    """Wiring pin: the finalisations that make the teardown unskippable.

    A teardown that exists but is not CALLED is the original defect. Both
    fixtures must invoke it after their ``yield`` (a fixture finaliser runs on
    a failed test too — a test-body call would not).
    """
    hosted = (REPO_ROOT / "tests" / "e2e" / "hosted" / "conftest.py").read_text(
        encoding="utf-8")
    # ⛔ SCOPE IT TO `tenant_factory`'S OWN BODY. `leased_org` contributes the
    # byte-identical `_teardown_tenants(...)` line and `yield _register` also
    # appears in tenant_factory's docstring, so the file-wide form of this
    # assertion stayed GREEN with tenant_factory's finalisation deleted — the
    # original #14858 defect, graded as fixed (#14858 review 11).
    tf = hosted[hosted.index("def tenant_factory("):hosted.index("def leased_org(")]
    assert "yield _register" in tf, (
        "tenant_factory's yield moved — re-check its finalisation")
    assert "_teardown_tenants(api, hosted_env, created)" in tf, (
        "tenant_factory no longer calls _teardown_tenants after its yield: a "
        "hosted-e2e run would leak every org it registers (#14858)")

    root_conftest = (REPO_ROOT / "tests" / "conftest.py").read_text(encoding="utf-8")
    start = root_conftest.index("def provision_test_user")
    body = root_conftest[start:root_conftest.index("@pytest.fixture\ndef test_user")]
    assert "from tests._org_teardown import teardown_record" in body, (
        "provision_test_user's finalisation no longer imports the teardown — "
        "a TORTOISE_DB_URI session would leave its graphs on the server "
        "(#14858)")
    # ⛔ AND ONE ORG'S FAILURE MUST NOT ABORT THE OTHERS. A bare call in the
    # loop would leak every remaining org's graphs and skip the close/reclaim
    # loops — the defect amplified. The collected-error shape is the fix, so it
    # is pinned, not just the call.
    assert "_teardown_errors" in body and "except Exception as exc" in body, (
        "the per-org try/except that keeps one failed teardown from aborting "
        "the rest (and the close/rmtree) was removed (#14858) — one transient "
        "failure would now leak every later org in the same fixture call")
    # And it must be gated on the URI-backed session, which is the only shape
    # where the temp dir does NOT hold the graphs. An unconditional drop would
    # be WRONG in the embedded lane (the graphs are in the temp dir, and a
    # drop there is pure churn). The gate is a FACT recorded at setup, not a
    # second environment read at teardown (#14858 review 4).
    # ⛔ THE GATE MUST ASK THE REDIRECT'S OWN PREDICATE. `config.is_db_uri`
    # compares the scheme verbatim while the SDK's redirect lowercases it, so a
    # `DOCKER://…` URI made the gate say "embedded" while the graphs went to the
    # SERVER — and the teardown was skipped with every test green (#14858 r10).
    assert "from tortoise.projection import (" in body and (
        "_is_supported_uri_scheme as _supported_uri" in body), (
        "the gate no longer asks the redirect's own scheme predicate")
    assert '_uri_backed = bool(_db_uri) and (' in body, (
        "the record/cloud-backed gate that decides whether a temp dir actually "
        "reclaims the graphs was removed or reworded (#14858)")
    assert 'if not rec.get("uri_backed"):' in body, (
        "the teardown no longer reads the recorded gate — a teardown decision "
        "re-derived from the environment can disagree with the setup that "
        "minted the graphs (#14858)")
    # ⛔ AND THE RECORD MUST PREDATE `_org_create`. A raise INSIDE `_org_create`
    # (its first lookups materialise the server graphs; its rollback deletes
    # only the Team node) would otherwise abort the factory with nothing
    # recorded — the leak in the state nobody inspects (a setup ERROR).
    assert body.index("created.append(record)") < body.index(
        'team = sdk._org_create('), (
        "the fixture records the org AFTER `_org_create` returns, so a raise "
        "inside `_org_create` leaks the graphs its own lookups materialised "
        "with nothing recording them (#14858)")
    # The provisional record must be able to name the org's DEFAULT graph too:
    # `_org_create` materialises `org_<org_name>`, which the fixture's
    # `test_e2e_<hex>` namespace does NOT cover (#14858 review 5).
    assert body.index("_org_name = f\"e2e-") < body.index("created.append(record)"), (
        "the org name is generated AFTER the provisional record, so "
        "`org_<org_name>` cannot be named on the setup-failure path")
    # #16812: the opaque org_{tid} name is captured at its source (the module
    # `ulid`) — a refactor dropping the wrapper would leak the default graph on
    # a URI-backed setup error with every test green.
    assert "import tortoise.sdk as _sdk_mod" in body and (
        "_sdk_mod.ulid = _record_ulid" in body), (
        "the setup-failure provisional record no longer captures the minted ulid")
    assert 'f"org_{_minted_ids[-1]}"' in body, (
        "the provisional record no longer derives graph_name from the minted id")
    # ⛔ AND THE LOOP MUST NOT INTERPRET THE RECORD ITSELF. Round 12's mutation
    # attribution found that the fixture built the `org_<name>` call inline, so
    # deleting that argument left every behavioural test GREEN — the only pin
    # was a substring match, which goes green when the argument is present but
    # wrong. `teardown_record` is now the single door (pinned behaviourally by
    # `test_a_raise_INSIDE_org_create_leaks_nothing`), and this asserts the loop
    # actually goes through it.
    assert "teardown_record(rec)" in body, (
        "the fixture loop does not go through `teardown_record`, so the "
        "per-record teardown can be edited without any behavioural test "
        "noticing (#14858 review 12)")
    assert "drop_namespace_graphs(" not in body, (
        "the fixture interprets a record itself instead of calling "
        "`teardown_record` — that is exactly the duplication whose forwarding "
        "no behavioural test could see (#14858 review 12)")


def test_a_failed_provision_teardown_FAILS_the_test(monkeypatch):
    """The falsifier, driven through the FIXTURE itself (#14858 review, P2).

    ``provision_test_user``'s finaliser collects per-org failures and re-raises,
    so the creating test goes RED instead of passing with a leak. Until now the
    ONLY pin on that ``raise`` was a source-substring match
    (``"_teardown_errors" in body and "except Exception as exc" in body``,
    ``test_both_fixtures_still_call_their_teardown``), which stays GREEN when
    the terminating ``raise`` is deleted outright or downgraded to a log line:
    the collection still happens, the two substrings still match, and a drop
    that did not take reports clean — the #14858 falsifier defeated silently,
    in the fixture that hosts the PRIMARY leak.

    So drive the generator directly and make the door RAISE.

    ⛔ The fake delegates to the REAL door BEFORE reporting failure, so this
    test cannot leak what it creates: a test about leaks that leaked would be
    its own contradiction. What it then exercises is exactly the contract —
    the finaliser must turn a reported failure into a red test, and must still
    attempt every remaining org.
    """
    import tests._org_teardown as teardown_mod
    from tests import conftest as root_conftest
    from tortoise.config import is_db_uri
    from tortoise.projection import _is_supported_uri_scheme

    uri = os.environ.get("TORTOISE_DB_URI")
    # Mirror the fixture's OWN gate rather than approximating it: on an
    # embedded session the graphs die with the temp dir, so the loop is skipped
    # by design and there is no raise to observe.
    if not (uri and (_is_supported_uri_scheme(uri) or is_db_uri(uri))):
        pytest.skip("needs a URI-backed session — the embedded lane reclaims "
                    "its graphs with the temp dir, so the teardown loop never "
                    "runs and this pin would prove nothing")

    real = teardown_mod.teardown_record
    attempted: list = []

    def drop_then_report_failure(rec):
        real(rec)  # the drop genuinely lands — no residue from this test
        attempted.append(rec.get("org_id"))
        raise OrgTeardownError(
            f"refused: simulated post-drop survivor for org {rec.get('org_id')!r}")

    monkeypatch.setattr(teardown_mod, "teardown_record",
                        drop_then_report_failure, raising=True)

    gen = root_conftest.provision_test_user.__wrapped__()
    factory = next(gen)
    first = factory(tier="free", demo_seed=False)
    second = factory(tier="free", demo_seed=False)
    assert first["org_id"] and second["org_id"], (
        "the factory did not mint two orgs — the fixture's return shape moved")

    with pytest.raises(RuntimeError) as excinfo:
        next(gen)  # run the finaliser
    message = str(excinfo.value)

    # ⛔ ONE FAILURE MUST NOT ABORT THE OTHERS. A bare call in the loop would
    # leak every remaining org's graphs, which is the defect amplified — so the
    # ORDER is asserted, not just the count.
    assert attempted == [first["org_id"], second["org_id"]], (
        "the finaliser stopped at the first failing teardown, so the second "
        f"org's graphs would leak as well (#14858): attempted={attempted}")
    assert first["org_id"] in message and second["org_id"] in message, (
        "the raised message does not name every org that failed, so a reader "
        f"cannot tell what leaked (#14858): {message!r}")
