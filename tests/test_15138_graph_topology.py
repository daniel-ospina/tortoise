"""#15138 — every reader must resolve the graph the WRITER opens, for one tenant.

THE FAILURE THIS FILE PINS
--------------------------
`#15138` measured a tenant where the credential, the discovery surface and the
report each named a different thing, because "which graph" was answered in six
places: the write path READ `graphs.namespace`; the ACL DERIVED
`org_{org_id}_{graph_id}`; the backup sweep (and therefore the storage meter)
read `organizations.graph_name` for the default and the row's namespace for
customs; and the "third naming scheme" the issue recorded (`g_311d…`) was a graph
**ID** read as a graph **name**.

They agree on every row this repo mints. They DISAGREE on a stored pre-`#3543`
`team_{org_id}_{gid}` row, which `supabase_control.moved_default_namespace`
states is still live for older graphs — and there the ACL governed a graph
holding nothing while the graph holding the data was not governed by it.

So the contract, tested here in both directions:

1. for one `(org_id, graph_id)`, the sweep's dump/meter name, the ACL pattern and
   the REST data-path name are the SAME string;
2. a name shaped like a graph ID is REFUSED at every one of those seams (and at
   the MCP open), because opening one creates a graph no resolver can address.

⛔ A test that only asserted (1) on freshly-minted rows would pass against the
un-fixed code — every mint is `org_{org}_{gid}`. The discriminating cases are the
LEGACY row (1) and the ID-SHAPED row (2), and each is marked below.
"""
from __future__ import annotations

import logging

import pytest

from tortoise import acl_graph_users, graph_identity, mcp_auth
from tortoise.graph_identity import GraphIdentityError

ORG = "3326a01ea34ae595d84de5d8f9"
GID = "g_311d79c684de4d0e8953d189ed"


# ── the resolver itself ────────────────────────────────────────────────────
def test_an_id_is_never_a_name_and_a_name_is_never_an_id():
    assert graph_identity.is_graph_id_shaped(GID)
    assert graph_identity.is_graph_id_shaped("g_2b7e4c9d1a6f8035")  # 16 hex
    # The prefixed forms are NAMES even when they embed an id.
    assert not graph_identity.is_graph_id_shaped(f"org_{ORG}_{GID}")
    assert not graph_identity.is_graph_id_shaped(f"team_{ORG}_{GID}")
    assert not graph_identity.is_graph_id_shaped("org_x_g_backup")
    assert not graph_identity.is_graph_id_shaped("tortoise")


def test_the_guard_refuses_an_id_and_says_what_to_use_instead():
    with pytest.raises(GraphIdentityError) as excinfo:
        graph_identity.assert_openable_graph_name(GID)
    message = str(excinfo.value)
    assert GID in message
    # The message must name the REPAIR, not just the refusal: an operator who
    # only learns "no" edits the guard instead of the row.
    assert "namespace" in message.lower()


def test_the_declared_row_wins_over_the_derivation():
    """The writer reads the row; every reader must too — including a legacy row."""
    legacy = f"team_{ORG}_{GID}"
    assert graph_identity.namespace_for(ORG, GID, legacy) == legacy
    # …and with nothing declared, the historical derivation is unchanged.
    assert graph_identity.namespace_for(ORG, GID) == f"org_{ORG}_{GID}"
    assert graph_identity.namespace_for(ORG, None) == f"org_{ORG}"


@pytest.mark.parametrize("graph_id, expected", [(GID, f"org_{ORG}_{GID}"), (None, f"org_{ORG}")])
def test_namespace_fallback_warns_without_disclosing_the_row(graph_id, expected, caplog):
    rejected = "foreign-namespace-marker"
    with caplog.at_level(logging.WARNING, logger=graph_identity.__name__):
        assert graph_identity.namespace_for(ORG, graph_id, rejected) == expected

    assert any(r.name == graph_identity.__name__ and r.levelno == logging.WARNING
               and "namespace" in r.getMessage() for r in caplog.records)
    for value in (rejected, ORG, GID):
        assert value not in caplog.text


def test_namespace_lookup_failure_keeps_control_plane_details_out_of_logs(monkeypatch, caplog):
    from tortoise import hosted_api, supabase_control

    def unavailable():
        raise RuntimeError("control-plane-marker")

    monkeypatch.setattr(supabase_control, "is_supabase_enabled", lambda: True)
    monkeypatch.setattr(supabase_control, "get_control_plane", unavailable)
    with caplog.at_level(logging.DEBUG, logger=hosted_api.__name__):
        assert hosted_api._declared_graph_namespace(ORG, GID) is None

    diagnostics = [r for r in caplog.records if r.name == hosted_api.__name__
                   and r.levelno == logging.DEBUG and "namespace" in r.getMessage()]
    assert diagnostics
    for value in (ORG, GID, "control-plane-marker"):
        assert value not in caplog.text
    assert all(r.exc_info is None for r in diagnostics)


def test_both_arms_of_the_resolver_check_the_tenant_id():
    """DISCRIMINATING: the two arms must not disagree about an id being checked.

    #15138 review, P2 — measured before the fix: the `graph_id` arm RAISED and the
    `graph_id=None` arm composed `org_bad id!!`. An id carrying a space, a quote or
    a newline breaks the Cypher pattern the ACL writes and a line-oriented backup
    object key, so the default arm — the one a new caller is likeliest to take with
    an id it did not mint — may not be the unguarded one.
    """
    for graph_id in (GID, None):
        with pytest.raises(GraphIdentityError):
            graph_identity.namespace_for("bad id!!", graph_id)
    # …and the guard is not so wide that a legitimate id stops resolving.
    assert graph_identity.namespace_for(ORG, None) == f"org_{ORG}"


def test_a_row_that_declares_its_own_id_is_refused_not_quietly_replaced():
    # DISCRIMINATING: falling back to the derived name here would hide the
    # defect while the data stayed in the unmetered graph.
    with pytest.raises(GraphIdentityError):
        graph_identity.namespace_for(ORG, GID, GID)


def test_a_namespace_for_a_different_graph_id_is_not_accepted():
    other = "g_0000aaaa1111bbbb"
    assert not graph_identity.accepts_as_namespace(ORG, GID, f"org_{ORG}_{other}")
    assert graph_identity.accepts_as_namespace(ORG, GID, f"org_{ORG}_{GID}")
    assert graph_identity.accepts_as_namespace(ORG, None, f"org_{ORG}_{GID}")


# ── the seams agree with each other ────────────────────────────────────────
def test_the_acl_resolves_the_name_the_writer_opens_for_a_legacy_row():
    """DISCRIMINATING: this is the row where deriving and reading disagreed.

    Before #15138 the ACL always returned `org_{org}_{gid}` — a graph that, for a
    pre-#3543 row, holds nothing — while the writer opened `team_{org}_{gid}`.
    """
    legacy = f"team_{ORG}_{GID}"
    assert acl_graph_users._graph_namespace(ORG, GID, declared=legacy) == legacy
    # …and the mint of a NEW graph is byte-identical to before this change.
    assert acl_graph_users._graph_namespace(ORG, GID) == f"org_{ORG}_{GID}"


def test_the_mint_gives_the_ACL_the_namespace_the_row_declares(monkeypatch):
    """The headline claim, PINNED at its call site (#15138 round 8, P3).

    ⛔ It was pinned by NOTHING. Every existing stub accepts and discards the kwarg
    (`lambda gid, org, **kw: ...`), and nothing referenced `_declared_graph_namespace` outside
    `hosted_api.py` — so deleting `namespace=_declared_graph_namespace(...)` from the mint, i.e.
    reverting "the ACL must govern the graph the WRITER opens" to a re-derivation, left the whole
    suite green. This grades the CHAIN, not the helper: the resolver is the one the writer reads,
    so a row that declares `team_{org}_{gid}` must reach `create_acl_user` as that string.
    """
    import tortoise.hosted_api as ha

    legacy = f"team_{ORG}_{GID}"
    captured: dict[str, object] = {}

    # ⛔ The double mirrors the REAL signature — `create_acl_user(graph_id, org_id, *,
    # namespace=None)` (`acl_graph_users.py:532`) — rather than taking `**kw`: with
    # `**kw` a MIS-NAMED keyword (a typo'd `namesapce=`) was absorbed here and failed
    # only in production. A duplicate `graph_id`/`org_id` in the kwargs is refused by
    # Python's own argument binding before this body runs, so there is nothing for the
    # body to re-check (#15138 review cycle 2, P2: the former `clash` guard here was
    # UNREACHABLE and asserted a discrimination the code could not perform).
    def _fake_create(graph_id, org_id, *, namespace=None):
        nonlocal captured
        captured |= {"graph_id": graph_id, "org_id": org_id,
                     "namespace": namespace}
        return type("R", (), {"status": type("S", (), {"value": "provisioned"})(),
                              "reason": "", "detail": ""})()

    monkeypatch.setattr("tortoise.acl_graph_users.create_acl_user", _fake_create)
    # The chain: `_declared_graph_namespace` → `supabase_control._graph_namespace_for`, which is
    # the resolver the write path itself reads. A registry/embedded lane (no Supabase) declares
    # nothing and the historical derivation stands — that arm is asserted too, below.
    monkeypatch.setattr("tortoise.supabase_control.is_supabase_enabled", lambda: True,
                        raising=False)
    monkeypatch.setattr("tortoise.supabase_control.get_control_plane", lambda: object(),
                        raising=False)
    monkeypatch.setattr("tortoise.supabase_control._graph_namespace_for",
                        lambda cp, org_id, graph_id, declared: legacy, raising=False)

    ha._acl_user_create_hook(GID, ORG)
    assert captured.get("namespace") == legacy, (
        "the mint did NOT hand the row's declared namespace to the ACL seam — the ACL is then "
        "confined to a re-derived graph while the writer opens the declared one, which is the "
        f"divergence this PR removes (captured: {captured!r})")
    assert captured.get("graph_id") == GID and captured.get("org_id") == ORG

    # ⛔ The FALLBACK arm: an unreadable declaration degrades to the pre-#15138 behaviour
    # (`None` → `acl_graph_users` derives), rather than to some other name or to a refusal.
    monkeypatch.setattr("tortoise.supabase_control.is_supabase_enabled", lambda: False,
                        raising=False)
    assert ha._declared_graph_namespace(ORG, GID) is None
    captured.clear()
    ha._acl_user_create_hook(GID, ORG)
    assert captured.get("namespace") is None, captured


def test_the_reconcile_gives_the_ACL_the_rows_own_graph_name(monkeypatch):
    """The SECOND call site of the same claim (#15138 round 8, P3).

    `acl-reconcile` passes `namespace=row.get("graph_name")` — the namespace the reconcile ALREADY
    read from the control plane. Nothing pinned it either, and the two sites can drift
    independently: the mint reads through `_declared_graph_namespace`, the reconcile reuses its own
    row. This asserts the reconcile's own spelling rather than a shared helper, because that is
    what it actually calls.
    """
    import tortoise.hosted_api as ha

    legacy = f"team_{ORG}_{GID}"
    captured: dict[str, object] = {}

    # ⛔ The double mirrors the REAL signature — `create_acl_user(graph_id, org_id, *,
    # namespace=None)` (`acl_graph_users.py:532`) — rather than taking `**kw`: with
    # `**kw` a MIS-NAMED keyword (a typo'd `namesapce=`) was absorbed here and failed
    # only in production. A duplicate `graph_id`/`org_id` in the kwargs is refused by
    # Python's own argument binding before this body runs, so there is nothing for the
    # body to re-check (#15138 review cycle 2, P2: the former `clash` guard here was
    # UNREACHABLE and asserted a discrimination the code could not perform).
    def _fake_create(graph_id, org_id, *, namespace=None):
        nonlocal captured
        captured |= {"graph_id": graph_id, "org_id": org_id,
                     "namespace": namespace}
        return type("R", (), {"status": type("S", (), {"value": "provisioned"})(),
                              "reason": "", "detail": ""})()

    monkeypatch.setattr("tortoise.acl_graph_users.create_acl_user", _fake_create)
    monkeypatch.setattr(ha, "_backup_config_safe", lambda: object())
    monkeypatch.setattr(ha, "_control_plane_source", lambda: object())
    monkeypatch.setattr("tortoise.backup_sweep.enumerate_eligible_orgs",
                        lambda source: [ORG])
    monkeypatch.setattr("tortoise.backup_sweep._sweep_graph_list",
                        lambda source, org_id: [{"graph_id": GID, "kind": "custom",
                                                 "namespace": legacy,
                                                 "graph_name": legacy}])
    summary = ha._reconcile_acl_users_sync()
    assert summary["results"][ORG]["errors"] == [], summary
    assert captured.get("namespace") == legacy, (
        "the reconcile did not pass the row's own `graph_name` to the ACL seam — the two call "
        f"sites of this claim have drifted (captured: {captured!r})")


def test_the_reconcile_COUNTS_a_row_defect_instead_of_reporting_it_reconciled(monkeypatch):
    """A refusal must be VISIBLE in the reconcile report (#15138 round 17, P3).

    `_sweep_graph_list` marks a row `_invalid` when its namespace is id-shaped or embeds another
    graph's id — a class of ACTIVE custom graphs this rebuild never attempts. Before this PR the arm
    was reachable only for a row missing id/namespace, and a refusal reported as `status: reconciled`
    with `errors: []` is invisible to the DR operator who just ran the step. Measured: deleting the
    `row_defects += 1` bookkeeping left 420 tests green, so the reporting the comment promises was
    prose. This pins the count AND the named reason.
    """
    import tortoise.hosted_api as ha

    monkeypatch.setattr(ha, "_backup_config_safe", lambda: object())
    monkeypatch.setattr(ha, "_control_plane_source", lambda: object())
    monkeypatch.setattr("tortoise.backup_sweep.enumerate_eligible_orgs", lambda source: [ORG])
    monkeypatch.setattr(
        "tortoise.backup_sweep._sweep_graph_list",
        lambda source, org_id: [{"graph_id": GID, "kind": "custom",
                                 "namespace": GID, "graph_name": GID,
                                 "_invalid": True,
                                 "_invalid_reason": f"{GID} is a graph ID, not a graph name"}])

    summary = ha._reconcile_acl_users_sync()
    org = summary["results"][ORG]
    assert org["row_defect_skipped"] == 1, org
    assert org["row_defect_reasons"] == {
        f"{GID} is a graph ID, not a graph name": 1}, org
    assert org["errors"] == [], org


def test_the_acl_seam_ABSORBS_the_declared_namespace(monkeypatch):
    """The OTHER END of the two call sites above (#15138 round 10, P2).

    ⛔ The round-8 pair grades the WIRING — that `hosted_api` hands the row's namespace to
    `create_acl_user`. It does not grade the seam's ABSORPTION of it, and the mutation below
    measured the gap: deleting `declared=namespace` from `_graph_namespace(...)` inside
    `create_acl_user` — the most natural "cleanup" of a parameter no test call site passes — left
    `test_15138_graph_topology.py` + `test_acl_layer_posture_8617.py` + `test_acl_graph_users.py` at
    49 passed / 14 skipped, and silently restored the pre-#15138 ACL scope on every legacy row.

    Three arms, each measured at this head:
      * a legacy `team_{org}_{gid}` declaration WINS over the derivation (the fix itself);
      * no declaration keeps the historical `org_{org}_{gid}` (nothing changes for a fresh row);
      * a name that is NOT a legal locator for THIS tenant is never absorbed — it falls back rather
        than granting the ACL a pattern for another tenant's graph.

    The `absent_by_design` path is used deliberately: `result.graph` is filled before any server
    contact, so this grades the resolution without a client stub that could hide the value.
    """
    monkeypatch.setenv(acl_graph_users.ACL_LAYER_ENV, "off")
    derived = f"org_{ORG}_{GID}"
    legacy = f"team_{ORG}_{GID}"

    declared = acl_graph_users.create_acl_user(GID, ORG, namespace=legacy)
    assert declared.status is acl_graph_users.AclStatus.ABSENT_BY_DESIGN, declared
    assert declared.graph == legacy, (
        "the ACL seam DISCARDED the row's declared namespace and re-derived one — on a legacy "
        f"`team_` row that confines the tenant's user to an empty graph (got {declared.graph!r})")
    assert declared.graph != derived

    assert acl_graph_users.create_acl_user(GID, ORG).graph == derived

    foreign = acl_graph_users.create_acl_user(
        GID, ORG, namespace=f"team_{'0' * 24}_{GID}")
    assert foreign.graph == derived, (
        "a namespace belonging to a DIFFERENT tenant was absorbed — the ACL would then govern "
        f"another tenant's graph (got {foreign.graph!r})")


def test_the_acl_refuses_an_id_shaped_pattern():
    with pytest.raises(acl_graph_users.AclLayerError):
        acl_graph_users._graph_namespace(ORG, GID, declared=GID)


def test_the_rest_data_path_refuses_an_id_shaped_namespace():
    """Fail CLOSED (403 via a falsy name), never widened onto another graph."""
    from tortoise.hosted_api import _data_graph_name

    assert _data_graph_name({"org_id": ORG, "graph_id": GID,
                             "graph_namespace": GID}) is None
    # The legal row still resolves, unchanged.
    assert _data_graph_name({"org_id": ORG, "graph_id": GID,
                             "graph_namespace": f"org_{ORG}_{GID}"}) \
        == f"org_{ORG}_{GID}"


def test_the_EXPORT_ENDPOINT_delivers_the_409_instead_of_a_500(monkeypatch):
    """The typed refusal must survive `export_org`'s own error handling (#15138 round 18, P2).

    ⛔ The round-4 fix gave `_org_graph_name` a 409 naming the defective column, and the pin called
    THAT HELPER directly — so it could not see the wrapper. `export_org` computed the name inside a
    `try:` whose `except Exception:` catches `HTTPException` too, and replaced the 409 with an
    unclassified `500 "Export failed"`. Measured before the fix: driving the endpoint on an
    id-shaped `organizations.graph_name` returned 500, i.e. the operator was told to retry a request
    that can never succeed until a human repairs the row — exactly the shape `GraphLocatorRefused`'s
    docstring says the typed refusal exists to remove. This drives the ENDPOINT.
    """
    import asyncio

    from fastapi import HTTPException

    import tortoise.hosted_api as ha

    async def _node(org_id):
        return {"org_id": ORG, "graph_name": GID}

    monkeypatch.setattr(ha, "_org_node", _node, raising=False)

    async def _owner(*a, **kw):
        return None

    monkeypatch.setattr(ha, "_require_owner", _owner, raising=False)
    # If the snapshot is ever reached the test has already failed its subject; a sentinel keeps the
    # failure legible rather than hanging on a real graph read.
    def _boom(*a, **kw):  # pragma: no cover - the assertion IS the red
        raise AssertionError("the export read a graph it must have refused to open")

    monkeypatch.setattr(ha, "_export_graph_snapshot", _boom, raising=False)
    from datetime import UTC, datetime
    fresh_user = {"user_id": "u1", "auth_time": datetime.now(UTC).isoformat()}

    with pytest.raises(HTTPException) as excinfo:
        asyncio.run(ha.export_org(ORG, request=None, user=fresh_user))

    assert excinfo.value.status_code == 409, (
        f"the export door answered {excinfo.value.status_code} where the row defect is a 409 — a "
        "500 tells the operator to retry a request that can never succeed")
    assert "graph locator" in str(excinfo.value.detail).lower(), excinfo.value.detail


def test_the_pack_endpoints_refuse_an_id_shaped_namespace(monkeypatch):
    """The SIXTH opener, and the one the PR's own promise covered but did not wire (#15138 round 16).

    `graph_identity`'s docstring promises a row declaring its own id "cannot be created again", and
    five seams keep it — but `_resolve_graph_data_namespace` returned `graphs.namespace` VERBATIM,
    and both per-graph pack endpoints hand it to `_make_sdk(graph_name=…)`, the constructor whose
    open-then-probe CREATES a graph it does not hold (#11113). Measured before the fix: a row
    `{graph_id: g_…, namespace: g_…}` resolved to `g_…`, so `GET`/`PUT /v1/graphs/{gid}/packs`
    opened (and the PUT wrote) a graph named by a control-plane id while the data path answered the
    same row with 403 GRAPH_NOT_FOUND — the "the ACL governs a graph the writer does not" class this
    PR exists to remove, one endpoint over.
    """
    import asyncio

    import tortoise.hosted_api as ha

    def _list(ns):
        monkeypatch.setattr(ha, "_registry_graph_list",
                            lambda org_id: [{"graph_id": GID, "kind": "custom",
                                             "namespace": ns}], raising=False)

    # an id-shaped namespace resolves to NOTHING — the callers already turn that into a 404
    _list(GID)
    assert asyncio.run(ha._resolve_graph_data_namespace(ORG, GID)) is None

    # …and a LEGAL row still resolves, so the guard is not a blanket refusal
    legal = f"org_{ORG}_{GID}"
    _list(legal)
    assert asyncio.run(ha._resolve_graph_data_namespace(ORG, GID)) == legal

    # the DEFAULT branch has the same holes and the same guards (a promoted row carries a namespace)
    monkeypatch.setattr(ha, "_registry_graph_list",
                        lambda org_id: [{"graph_id": GID, "kind": "default",
                                         "namespace": GID}], raising=False)
    assert asyncio.run(ha._resolve_graph_data_namespace(ORG, "default")) is None

    # ⛔ AND THE EMBEDDED-ID ARM, which the default branch used to SKIP (#15138 round 19, P2): it
    # passed `graph_id=None`, and `assert_tenant_locator` returns before its embedded check when no
    # id is claimed — so a promoted row whose namespace embedded ANOTHER graph's id was opened on
    # `/v1/graphs/default/packs` while the custom arm answered 404 for the same string. The row's
    # own id is in hand, so this is not the documented "absent id" residual.
    monkeypatch.setattr(
        ha, "_registry_graph_list",
        lambda org_id: [{"graph_id": GID, "kind": "default",
                         "namespace": f"org_othertenant_{'g_' + 'f' * 16}"}], raising=False)
    assert asyncio.run(ha._resolve_graph_data_namespace(ORG, "default")) is None

    # …and a LEGITIMATE promoted default still resolves (its namespace embeds its OWN id)
    promoted = f"org_{ORG}_{GID}"
    monkeypatch.setattr(ha, "_registry_graph_list",
                        lambda org_id: [{"graph_id": GID, "kind": "default",
                                         "namespace": promoted}], raising=False)
    assert asyncio.run(ha._resolve_graph_data_namespace(ORG, "default")) == promoted

    # ⛔ AND ON THE SUPABASE LANE, WHOSE DEFAULT ROW IS SHAPED DIFFERENTLY (#15138 round 20, P1).
    # `graph_metadata` keeps the historical `graph_id="default"` SENTINEL and puts the real id in
    # `stable_id` — so reading `graph_id` here compared the namespace's embedded `g_…` against the
    # literal "default" and refused EVERY promoted default: both pack endpoints answered 404 for
    # the org's primary graph while the data path and the sweep still opened it. That regression
    # shipped in round 19 and this arm pins the shape that caught it.
    monkeypatch.setattr(
        ha, "_registry_graph_list",
        lambda org_id: [{"graph_id": "default", "stable_id": GID, "kind": "default",
                         "namespace": promoted}], raising=False)
    assert asyncio.run(ha._resolve_graph_data_namespace(ORG, "default")) == promoted, (
        "a SUPABASE promoted default was refused — the row's real id lives in `stable_id`, and "
        "reading the `graph_id` sentinel makes every primary graph's pack endpoints 404")

    # …while the embedded-id refusal still fires on that lane
    monkeypatch.setattr(
        ha, "_registry_graph_list",
        lambda org_id: [{"graph_id": "default", "stable_id": GID, "kind": "default",
                         "namespace": f"org_othertenant_{'g_' + 'f' * 16}"}], raising=False)
    assert asyncio.run(ha._resolve_graph_data_namespace(ORG, "default")) is None

    # ⛔ AND THE DEGRADE STATE, WHICH THE `or row.get("graph_id")` FALLBACK RE-BROKE (#15138 round
    # 21, P2): `graph_metadata` documents `stable_id=None` as reachable — "no row yet", or its own
    # `except` arm's "one migration behind" — and the fallback then claimed the SENTINEL `"default"`
    # as the row's id, so a promoted org's PRIMARY graph 404'd on both pack endpoints in exactly
    # that state while the data path opened it. Claiming NO id lands on the documented absent-id
    # residual instead of inventing a third behaviour.
    monkeypatch.setattr(
        ha, "_registry_graph_list",
        lambda org_id: [{"graph_id": "default", "stable_id": None, "kind": "default",
                         "namespace": promoted}], raising=False)
    assert asyncio.run(ha._resolve_graph_data_namespace(ORG, "default")) == promoted, (
        "a promoted default was refused when `stable_id` is None — the sentinel `default` is not "
        "a graph id and must not be claimed as one")


def test_a_stable_id_names_the_promoted_default_across_the_sense_making_and_pack_callers(
        monkeypatch):
    """#17260: an MCP ``workspace_url`` deep link carries ``?graph=<stable_id>``.

    On the Supabase lane the promoted default row keeps ``graph_id="default"`` and
    publishes its real id as ``stable_id``, so an id-match arm that reads only
    ``graph_id`` answered 404 for the org's primary graph on every sense-making and
    pack route while the sentinel ``default`` opened it. Measured in production
    (`live-v4`, org `3326a01ea34ae595d84de5d8f9`).

    FAIL-ON: drop the ``stable_id`` arm and every 200 below becomes 404; drop the
    deleted/namespace guards and the negatives open a tombstoned or foreign graph.
    """
    import asyncio

    from fastapi import HTTPException

    import tortoise.hosted_api as ha
    from tortoise import sense_making_routes as smr

    promoted = f"org_{ORG}_{GID}"
    row = {"graph_id": "default", "stable_id": GID, "kind": "default",
           "name": "live-v4", "namespace": promoted, "status": "active"}
    monkeypatch.setattr(ha, "_registry_graph_list", lambda org_id: [row], raising=False)

    # 1. the resolver, by the stable id instead of the sentinel
    assert asyncio.run(ha._resolve_graph_data_namespace(ORG, GID)) == promoted

    # 2. the sense-making auth seam scopes the request to the promoted namespace and
    #    the data path opens that same physical name
    org = {"org_id": ORG, "key_id": None, "legacy_full_access": True,
           "membership_role": "owner", "graph_id": None}
    scoped, _caps, _vis = asyncio.run(smr._authorize_workspace_access(
        dict(org), "read", "sense_making.goals", graph_id=GID))
    assert scoped["graph_id"] == GID
    assert scoped["graph_namespace"] == promoted
    assert ha._data_graph_name(scoped) == promoted

    # 3. the pack read route (same resolver) serves the graph instead of 404ing
    async def _org_node(_org_id):
        return {"org_id": ORG, "status": "active"}

    async def _membership(_uid, _org_id):
        return {"role": "owner"}

    monkeypatch.setattr(ha, "_org_node", _org_node, raising=False)
    monkeypatch.setattr(ha, "_membership_org", _membership, raising=False)
    monkeypatch.setattr(ha, "_ensure_not_suspended", lambda _o: None, raising=False)
    opened: list[str] = []

    def _packs_view(ns):
        opened.append(ns)
        return {"revision": 0, "configured": False, "namespaces": None}, []

    monkeypatch.setattr(ha, "_graph_packs_view_for", _packs_view, raising=False)
    payload = asyncio.run(ha._graph_packs_read(
        GID, ORG, {"org_id": ORG, "key_id": "k", "session_user_id": "u1"}))
    assert payload["graph_id"] == GID
    assert opened == [promoted]

    # 4. fail closed: a tombstoned row, a namespace embedding another graph's id, and
    #    an id belonging to no row in this org all answer 404/None
    for bad_rows in (
        [{**row, "status": "deleted"}],
        [{**row, "namespace": f"org_othertenant_{'g_' + 'f' * 16}"}],
        [],
    ):
        monkeypatch.setattr(ha, "_registry_graph_list",
                            lambda org_id, _r=bad_rows: _r, raising=False)
        assert asyncio.run(ha._resolve_graph_data_namespace(ORG, GID)) is None
        with pytest.raises(HTTPException) as excinfo:
            asyncio.run(smr._authorize_workspace_access(
                dict(org), "read", "sense_making.goals", graph_id=GID))
        assert excinfo.value.status_code == 404
        with pytest.raises(HTTPException) as pack_exc:
            asyncio.run(ha._graph_packs_read(
                GID, ORG, {"org_id": ORG, "key_id": "k", "session_user_id": "u1"}))
        assert pack_exc.value.status_code == 404


def test_the_export_path_refuses_an_id_shaped_graph_name():
    """The EXPORT opener too — the seam this PR's own contract had missed (#15138 review F2).

    `_org_graph_name` returns the stored `organizations.graph_name` VERBATIM and its caller
    hands that to `_make_sdk(graph_name=...)`, whose `_get_proj()` runs `_ensure_indexes()` and
    an open-time health probe — both of which CREATE a graph the store does not hold (#11113).
    So an id-shaped column here did not merely dump the wrong graph: it could mint a graph
    NAMED BY AN ID, one door over from where `backup_sweep.org_graph_name` already refused the
    same column. Measured before the guard: `_org_graph_name({"graph_name": GID}, ORG)`
    returned the id unchanged with no exception, so nothing in this file exercised it.

    Narrow on purpose: only the id SHAPE is refused, so the fallback and the two legacy shapes
    a self-host deployment really stores still pass.
    """
    from fastapi import HTTPException

    from tortoise.hosted_api import _org_graph_name

    with pytest.raises(HTTPException) as excinfo:
        _org_graph_name({"graph_name": GID}, ORG)
    # 409, not 500: the org exists and the request is well formed — the stored locator is the
    # defect, and the detail names the column to repair rather than echoing the offending id.
    assert excinfo.value.status_code == 409
    assert "organizations.graph_name" in str(excinfo.value.detail)
    assert GID not in str(excinfo.value.detail)
    # The legal row shapes are untouched — a guard that refused these would block exports the
    # product itself mints (`org_{org_id}` since #1903, `org_{name}` from sdk.org_create, and
    # the pre-rename `team_{x}`).
    assert _org_graph_name({"graph_name": f"org_{ORG}"}, ORG) == f"org_{ORG}"
    assert _org_graph_name({"graph_name": f"team_{ORG}"}, ORG) == f"team_{ORG}"
    # The FALLBACK still composes, unchanged. ⛔ It is NOT guarded here and this test does not
    # pretend otherwise: `org_` + an id is not ID-SHAPED, so the narrow shape test passes it, and
    # refusing it needs a CLAIMED `graph_id` to compare against — which this helper does not hold
    # (the same residual `backup_sweep.org_graph_name` documents). Asserting a refusal here would
    # have been a test of a behaviour the guard does not have, which is how the seam this test
    # covers came to be missed in the first place.
    assert _org_graph_name({}, ORG) == f"org_{ORG}"


def test_the_mcp_open_refuses_an_id_shaped_namespace(monkeypatch):
    """The MCP lane must fail like the REST lane, not open a graph REST refuses."""
    monkeypatch.setattr(mcp_auth, "_current_org_id", _Const(ORG))
    monkeypatch.setattr(mcp_auth, "_current_graph_id", _Const(GID))
    monkeypatch.setattr(mcp_auth, "_current_graph_namespace", _Const(GID))
    with pytest.raises(mcp_auth.AuthorizationError) as excinfo:
        mcp_auth._get_org_sdk()
    # ⛔ The REFUSAL is caller-visible; the row VALUE is not (#15138 review).
    # `_get_org_sdk` builds an `auth_error` result the client reads, and the guard's
    # own diagnosis quotes the offending namespace — which for an embedded FOREIGN
    # id is another tenant's locator, a name `GET /v1/graphs` never exposes. The
    # diagnosis belongs in the log; the caller gets the column to repair.
    assert GID not in str(excinfo.value)
    assert "not a storage namespace this tenant may open" in str(excinfo.value)


def test_the_sweep_names_and_meters_what_the_writer_opens():
    """The sweep row for a tenant graph carries the writer's own namespace."""
    from tortoise.backup_sweep import _sweep_graph_list

    namespace = f"org_{ORG}_{GID}"
    source = _FakeSource(org_graph_name=f"org_{ORG}",
                         graphs=[{"graph_id": GID, "kind": "custom",
                                  "namespace": namespace}])
    rows = _sweep_graph_list(source, ORG)
    custom = [r for r in rows if r.get("graph_id") == GID]
    assert custom and custom[0]["graph_name"] == namespace
    # The default slot is the org namespace the writer derives for an
    # unpromoted org — the same value `_data_graph_name` returns for an
    # org-wide credential.
    assert rows[0]["graph_name"] == f"org_{ORG}"


def test_the_sweep_fails_closed_on_an_id_shaped_custom_namespace():
    """A row declaring an ID is a per-graph error, never a guessed dump target."""
    from tortoise.backup_sweep import _sweep_graph_list

    source = _FakeSource(org_graph_name=f"org_{ORG}",
                         graphs=[{"graph_id": GID, "kind": "custom",
                                  "namespace": GID}])
    rows = _sweep_graph_list(source, ORG)
    custom = [r for r in rows if r.get("graph_id") == GID]
    assert custom and custom[0].get("_invalid") is True
    assert custom[0]["graph_name"] == ""


def test_the_sweep_refuses_an_id_shaped_org_pointer():
    from tortoise.backup_sweep import GraphLocatorRefused, org_graph_name

    # ⛔ THE CLASS IS PINNED, not only the refusal: `hosted_api.import_org` answers
    # 409 by catching `GraphLocatorRefused` specifically (its `try` there has only a
    # `finally`, so an unclassified RuntimeError escaped as a 500), while every sweep
    # and meter caller keeps catching `RuntimeError`. Both properties are the reason
    # the type exists, so a widening or a narrowing of it reds here.
    with pytest.raises(GraphLocatorRefused) as excinfo:
        org_graph_name(_FakeSource(org_graph_name=GID, graphs=[]), ORG)
    assert isinstance(excinfo.value, RuntimeError)


def test_the_sweep_default_pointer_states_the_embedded_id_residual():
    """The DEFAULT pointer claims no graph id, so the embedded-id refusal does
    not apply there — and the CUSTOM arm, which DOES claim one, refuses.

    ⛔ BOTH HALVES ARE PINNED TOGETHER, and that is the point. The default arm's
    comment used to claim the embedded-foreign case was "refused by the same
    call"; it is not, because `org_graph_name` passes `graph_id=None` and
    `assert_tenant_locator` returns before its embedded check. It cannot be
    applied honestly there: the pointer is SYNTHESIZED for orgs with no
    `kind='default'` row at all (pre-`#2083`), and for a post-#3543 tenant the
    legitimate default IS `org_{org}_{gid}` (`moved_default_namespace`), so with
    no claimed id the guard cannot tell this tenant's own embedding from a
    foreign one. Asserting only the custom refusal would let that comment drift
    back to claiming a guard it does not apply; asserting only the acceptance
    would read as a fail-open instead of a deliberate, bounded residual. So the
    two arms are asserted against the SAME namespace, and the difference between
    them is exactly the claimed id.
    """
    from tortoise.backup_sweep import _sweep_graph_list, org_graph_name

    foreign = "org_othertenant_g_ffffffffffffffff"
    # 1. The default pointer: ACCEPTED, because no graph id is claimed here.
    assert org_graph_name(
        _FakeSource(org_graph_name=foreign, graphs=[]), ORG) == foreign
    # 2. The SAME namespace on a custom row: REFUSED, because the row claims `GID`
    #    and the name embeds a different one.
    source = _FakeSource(org_graph_name=f"org_{ORG}",
                         graphs=[{"graph_id": GID, "kind": "custom",
                                  "namespace": foreign}])
    rows = _sweep_graph_list(source, ORG)
    custom = [r for r in rows if r.get("graph_id") == GID]
    assert custom and custom[0].get("_invalid") is True
    assert custom[0]["graph_name"] == ""
    # 3. And the default row the list ships is the seam's own value, unreplaced —
    #    the sweep never guesses a name for a pointer it cannot validate.
    default_row = [r for r in rows if r.get("graph_id") == "default"]
    assert default_row and default_row[0]["graph_name"] == f"org_{ORG}"


# ── helpers ────────────────────────────────────────────────────────────────
class _Const:
    """A one-value stand-in for a ContextVar (`.get()` only)."""

    def __init__(self, value):
        self._value = value

    def get(self, default=None):
        return self._value


class _FakeSource:
    """A Supabase-dialect control-plane source, just enough for the sweep seams.

    `_is_supabase_source` keys on the query signature, so this mirrors the shape
    `supabase_control.get_control_plane()` exposes: `query(table, select=…,
    filters=…)` returning dict rows.
    """

    def __init__(self, *, org_graph_name: str, graphs: list[dict]):
        self._org_graph_name = org_graph_name
        # `graph_metadata` reads a `public.graphs` row by its COLUMN names —
        # `id`, not `graph_id` — so the fixture stores rows in that shape and
        # the sweep converts them to registry shape (`graph_id`) itself.
        self._graphs = [
            {"id": g["graph_id"], "org_id": ORG, "name": g.get("name", "x"),
             "kind": g.get("kind", "custom"),
             "namespace": g.get("namespace"), "status": "active",
             "recording": None}
            for g in graphs
        ]

    def query(self, table, *, select=None, filters=None, **kwargs):
        if table == "organizations":
            return [{"id": ORG, "graph_name": self._org_graph_name}]
        if table == "graphs":
            # PostgREST applies EVERY filter; a fake that only honours `kind`
            # returns the custom row for the `kind='default'` read too, so
            # `graph_metadata` would take the default's namespace/stable_id from a
            # custom row and any assertion about the default would pass for the
            # wrong reason (#15138 review F10).
            rows = list(self._graphs)
            for f in filters or ():
                col, _op, want = f[0], f[1], f[2]
                if col == "kind":
                    rows = [r for r in rows if r.get("kind") == want]
                elif col == "status":
                    rows = [r for r in rows if r.get("status") == want]
                elif col == "org_id":
                    rows = [r for r in rows if r.get("org_id") == want]
            return rows
        return []

    # supabase_control's dialect probe looks for these; a PostgREST-shaped
    # source has neither, which is what makes it the Supabase dialect.
    def rpc(self, *args, **kwargs):  # pragma: no cover - not reached
        raise AssertionError("rpc not expected")


# ── the census: the classification that decides a retirement ────────────────
def test_the_census_buckets_are_the_decision_s_vocabulary():
    """Exported names, so a report cannot drift from the code that produces it."""
    from tools import graph_topology_census as census

    assert census.BUCKETS == (census.SWEPT, census.BLIND_SPOT,
                              census.UNRESOLVED, census.SWEEP_UNREADABLE)


def _classify(name, *, swept=None, owner=None, failed=()):
    from tools.graph_topology_census import classify

    return classify(
        name,
        sweep_index={"org_x": [{"org_id": "org_x", "graph_id": "g_1",
                               "kind": "custom"}]} if swept else {},
        namespace_index={"org_x_g_1": {"org": "org_x", "gid": "g_1"}}
        if owner else {},
        failed_orgs=list(failed))


def test_a_graph_the_sweep_lists_is_swept():
    from tools.graph_topology_census import SWEPT

    v = _classify("org_x", swept=True)
    assert v["bucket"] == SWEPT and v["orgs"] == ["org_x"]


def test_a_graph_an_org_owns_but_the_sweep_omits_is_a_BLIND_SPOT():
    """The finding this issue exists to surface: unmetered AND unbacked-up."""
    from tools.graph_topology_census import BLIND_SPOT

    v = _classify("org_x_g_1", owner=True)
    assert v["bucket"] == BLIND_SPOT and v["orgs"] == ["org_x"]


def test_a_graph_nobody_claims_is_UNRESOLVED_never_a_deletion_candidate():
    from tools.graph_topology_census import UNRESOLVED

    v = _classify("team_y_gone")
    assert v["bucket"] == UNRESOLVED
    assert v["orgs"] == []
    # The note must say WHY it is nobody's: an unowned name is a question, not a
    # deletion candidate (the reaper's refusal 2 is the authority).
    assert v["note"] == "no control-plane row or org spelling claims this name"


def test_an_unreadable_sweep_is_NOT_measured_rather_than_blind():
    """"Not measured" and "blind spot" are different answers to different people.

    A blind spot is a defect to file; an unreadable sweep is a tool failure to
    retry. Collapsing them would report a reader's failure as the product's.
    """
    from tools.graph_topology_census import SWEEP_UNREADABLE

    v = _classify("org_x_g_1", owner=True, failed=["org_x"])
    assert v["bucket"] == SWEEP_UNREADABLE


def test_a_namespace_listed_by_two_orgs_is_reported_as_a_defect():
    from tools.graph_topology_census import SWEPT, classify

    v = classify("org_x", sweep_index={
        "org_x": [{"org_id": "org_x", "graph_id": "g_1", "kind": "custom"},
                  {"org_id": "org_y", "graph_id": "g_2", "kind": "custom"}],
    }, namespace_index={}, failed_orgs=[])
    assert v["bucket"] == SWEPT
    assert "MORE THAN ONE org" in v["note"]


def test_the_census_refuses_without_a_control_plane(monkeypatch):
    """No control plane ⇒ exit-2 with a reason, never a store-only "all clean".

    `is_supabase_enabled` is forced OFF rather than left to the ambient `.env`:
    otherwise, on a box that ships hosted credentials, this unit test would reach
    the REAL control plane and the real FalkorDB (#15138 review F9).
    """
    from tools import graph_topology_census as census

    monkeypatch.setattr("tortoise.supabase_control.is_supabase_enabled",
                        lambda: False, raising=False)
    with pytest.raises(RuntimeError) as excinfo:
        census.build_report()
    assert "control plane" in str(excinfo.value)


def test_the_census_opens_the_store_with_the_WRITE_FREE_flag_pair(monkeypatch):
    """Read-onlyness, asserted rather than promised in prose.

    `FalkorProjection.__init__` runs `_ensure_indexes()` unconditionally and an
    open-time health probe CREATES a graph it does not hold (#11113), so the pair
    (`skip_health_check=True, ensure_indexes=False`) is the whole read-only
    property. This drives the real `_read_handle` and pins it.

    ⛔ AND IT DRIVES THE CENSUS'S OWN SYMBOL, not the reaper's (#15138 review F3).
    The first cut of this test called `reaper._read_handle()` and never touched
    `tools/graph_topology_census.py`, so replacing the census's acquisition with a
    write-capable open left every arm green — the census's read-onlyness (its safety
    argument for running against production) was prose only. Two claims are now
    graded, and each reds on a different edit: the IDENTITY pin reds a
    re-implementation, and the drive reds a symbol that is the reaper's function but
    loses the flag pair.
    """
    from tools import graph_topology_census as census
    from tools import reap_empty_test_graphs as reaper

    # ONE definition, not two: the census documents that it delegates this whole
    # property to the reaper's helper (`tools/graph_topology_census.py`, WHY IT IS NOT
    # FOLDED INTO `reap_empty_test_graphs.py`). A second implementation is the
    # divergence `graph_identity` exists to remove, one seam over.
    assert census._read_handle is reaper._read_handle, (
        "the census acquired its own store handle instead of delegating to "
        "`reap_empty_test_graphs._read_handle` — the write-freedom asserted below is "
        "then a property of a DIFFERENT function than the one this tool runs")

    seen = {}

    class _FakeProjection:
        @classmethod
        def from_uri(cls, uri, **kw):
            nonlocal seen
            seen |= {**kw, "via": "uri"}
            return object()

        def __init__(self, **kw):
            nonlocal seen
            seen |= {**kw, "via": "path"}

    monkeypatch.setattr("tortoise.projection.FalkorProjection", _FakeProjection)
    monkeypatch.setenv("TORTOISE_DB_URI", "redis://localhost:6379/0")
    # ⛔ The CENSUS's symbol, so the drive grades the function the tool actually calls.
    census._read_handle()
    assert seen["skip_health_check"] is True
    assert seen["ensure_indexes"] is False


def test_the_census_claims_no_write_and_NAMES_the_window_it_cannot_close():
    """The read-only claim must be the narrow one, and it must name its own exception.

    `#15138` review (F6). The module's header asserted, absolutely, "This tool never
    creates, writes or deletes a graph". The flag PAIR makes the OPEN write-free, but
    a `MATCH (n) RETURN count(n)` against a graph DELETED between the `GRAPH.LIST` and
    that count is the same create-on-first-query mechanism `#11113` documents — so the
    absolute sentence was FALSE in the one window the code cannot close, and a reader
    trusting it would not look.

    ⛔ NON-VACUOUS AGAINST THE PRE-FIX TEXT, which is why both halves are asserted:
    the pre-fix header said `never creates, writes or deletes`, and it did NOT name
    the window. A reword that restores the absolute claim, or drops the exception,
    reds exactly one of the two arms.
    """
    from tools import graph_topology_census as census

    header = census.__doc__ or ""
    assert "never creates" not in header, (
        "the census header restates the ABSOLUTE read-only claim. The flag pair makes "
        "the OPEN write-free; it does not make a count against a graph deleted between "
        "`GRAPH.LIST` and the count write-free (#11113's create-on-first-query). State "
        "`issues no write`, which is what the code can support")
    # …and the exception itself must stay stated, not be deleted to satisfy the arm above.
    assert "create-on-first-query" in header and "ISSUES NO WRITE" in header, (
        "the header no longer names the create-on-first-query window, or dropped the "
        "`ISSUES NO WRITE` claim it narrows — deleting the exception is the same defect "
        "as making the absolute claim, one edit later")


def test_the_census_CALL_SITE_opens_through_the_write_free_handle(monkeypatch):
    """The OPEN itself, not only the helper (#15138 round 13, P1).

    ⛔ The round-10 test graded the helper (`_read_handle`) and an identity pin said the census
    delegates to it — neither observes `build_report`, which is the only place the handle is
    acquired for a real run. Measured: replacing `proj or _read_handle()` with a direct
    `FalkorProjection(path=…, graph_name=…)` — whose defaults are `skip_health_check=False,
    ensure_indexes=True`, i.e. the write-capable open whose health probe CREATES a graph (#11113) —
    left all 37 arms green. This drives the call site.

    The zero-org guard is used as the stopping point deliberately: it is a LEGAL control-plane
    answer that fails loud, so the test is deterministic and asserts nothing about the census's
    arithmetic — only that the store was opened through the write-free acquisition.
    """
    import tortoise.supabase_control as cp_mod
    from tools import graph_topology_census as census

    opened: list[str] = []

    def _sentinel():
        opened.append("_read_handle")
        return object()

    monkeypatch.setattr(census, "_read_handle", _sentinel)
    monkeypatch.setattr(cp_mod, "is_supabase_enabled", lambda: True, raising=False)
    monkeypatch.setattr(cp_mod, "get_control_plane", lambda: object(), raising=False)
    monkeypatch.setattr("tortoise.backup_sweep.enumerate_orgs", lambda cp: [], raising=False)

    with pytest.raises(RuntimeError):
        census.build_report()

    assert opened == ["_read_handle"], (
        "`build_report` did not acquire its store through `_read_handle` — a direct "
        "`FalkorProjection(...)` there defaults to skip_health_check=False and "
        "ensure_indexes=True, the write-capable open this tool must never make")


def test_the_census_refuses_an_empty_graph_list_as_unmeasured(monkeypatch):
    """`GRAPH.LIST` -> [] is a REFUSED enumeration, not "every graph is clean".

    A per-graph tenant credential is refused the command (#11113), and reporting
    an empty list as a clean census is the fail-open this bucket vocabulary
    exists to prevent.
    """
    from tools import graph_topology_census as census

    monkeypatch.setattr("tortoise.supabase_control.is_supabase_enabled",
                        lambda: True, raising=False)
    # The census reaches the org census and GRAPH.LIST through two other
    # modules; neither is what this test is about, so they are fed directly.
    monkeypatch.setattr("tortoise.backup_sweep.enumerate_orgs",
                        lambda source: [ORG])
    monkeypatch.setattr(census, "_list_graphs", lambda proj: [])
    with pytest.raises(RuntimeError) as excinfo:
        census.build_report(cp=_EmptyCp(), proj=object())
    assert "GRAPH.LIST" in str(excinfo.value)


def test_a_census_over_a_zero_org_control_plane_is_a_tool_failure(monkeypatch):
    """`enumerate_orgs` -> [] is a REFUSED census, not "this store has no blind spots".

    `enumerate_orgs` documents `Confirmed-empty returns []` as a LEGAL return
    (`tortoise/backup_sweep.py:1178`), so this state is reachable — a restored-empty or
    mis-scoped control plane, which is exactly the DR/migration state this census is run
    for. With no org entering the ownership index EVERY graph falls to `unresolved`,
    `blind-spot` reads 0 and the run exits 0, over a store that still holds the unrowed
    `team_{org}` graphs `docs/ops/multi-graph-migration-runbook.md` §7.4 step 1 says to
    dump FIRST ("they are currently unprotected"). Measured before the guard, against the
    real `_namespace_index`/`classify` with only the store reads faked:

        orgs_censused: 0 | graphs_total: 2
        counts: {'blind-spot': 0, 'unresolved': 2}

    so the live `team_3326…` blind spot reported `unresolved` and the forced durability
    action was silently skipped. This is the third member of the "a run that measured
    NOTHING is a tool failure" family here — beside the empty `GRAPH.LIST` refusal above
    and the all-sweeps-unreadable one below — and it was the one with no arm.
    """
    from tools import graph_topology_census as census

    monkeypatch.setattr("tortoise.supabase_control.is_supabase_enabled",
                        lambda: True, raising=False)
    monkeypatch.setattr("tortoise.backup_sweep.enumerate_orgs",
                        lambda source: [])
    # ⛔ THE REACHABLE STATE, not the masked one: the control plane READS but answers no
    # org rows, so `_namespace_index` returns `{}` and does NOT raise — which is what makes
    # this a fail-open rather than an already-refused arm. Patching it to raise here would
    # grade the sibling refusal instead (measured: with only `enumerate_orgs` faked, the
    # unfixed code reds on "namespace index unreadable" and this arm passes for the wrong
    # reason). Everything below is fed so the UNFIXED code returns a report.
    monkeypatch.setattr(census, "_namespace_index", lambda cp: {})
    monkeypatch.setattr(census, "_sweep_index", lambda orgs, source=None: ({}, []))
    monkeypatch.setattr(census, "_node_count", lambda proj, name: 7388)
    monkeypatch.setattr(census, "_used_memory", lambda proj: 36 * 1024 * 1024)
    # The two shapes such a store answers: the unrowed legacy blind spot and a
    # namespaced tenant graph. Neither may be reported over an unmeasured census.
    monkeypatch.setattr(census, "_list_graphs",
                        lambda proj: [f"team_{ORG}", f"org_{ORG}"])
    with pytest.raises(RuntimeError) as excinfo:
        census.build_report(cp=_EmptyCp(), proj=object())
    assert "ZERO organizations" in str(excinfo.value)


class _EmptyCp:
    def query(self, *a, **k):
        return []

    def rpc(self, *a, **k):  # pragma: no cover
        return {}


def test_an_unreadable_namespace_index_is_a_REFUSAL_not_a_zero_blind_spot(monkeypatch):
    """Ownership is an INPUT to the classification, so it cannot degrade to {}.

    `_namespace_index` raises on an unreadable control plane by design. Swallowing
    it here would send every graph the sweep omits to UNRESOLVED, so BLIND_SPOT
    would read 0 for a run that measured nothing — a clean-looking census over an
    unmeasured control plane (#15138 review F1).
    """
    from tools import graph_topology_census as census

    def _boom(cp):
        raise RuntimeError("graphs read failed")

    monkeypatch.setattr(census, "_namespace_index", _boom)
    monkeypatch.setattr("tortoise.supabase_control.is_supabase_enabled",
                        lambda: True, raising=False)
    monkeypatch.setattr("tortoise.backup_sweep.enumerate_orgs",
                        lambda source: [ORG])
    monkeypatch.setattr(census, "_list_graphs", lambda proj: [f"org_{ORG}"])
    # The sweep must SUCCEED here, or the "no sweep list at all" guard fires
    # first and this test would grade the wrong refusal.
    monkeypatch.setattr("tortoise.backup_sweep._sweep_graph_list",
                        lambda source, org_id: [{"graph_id": "default",
                                                 "kind": "default",
                                                 "namespace": f"org_{ORG}",
                                                 "graph_name": f"org_{ORG}"}])
    with pytest.raises(RuntimeError) as excinfo:
        census.build_report(cp=_EmptyCp(), proj=object())
    assert "namespace index unreadable" in str(excinfo.value)


def test_a_census_that_measured_no_sweep_list_at_all_is_a_tool_failure(monkeypatch):
    """Every org unreadable ⇒ exit 2, not "every graph is SWEEP_UNREADABLE, exit 0"."""
    from tools import graph_topology_census as census

    monkeypatch.setattr("tortoise.supabase_control.is_supabase_enabled",
                        lambda: True, raising=False)
    monkeypatch.setattr("tortoise.backup_sweep.enumerate_orgs",
                        lambda source: [ORG])
    monkeypatch.setattr(census, "_list_graphs", lambda proj: [f"org_{ORG}"])

    def _fail(source, org_id):
        raise RuntimeError("sweep unreadable")

    monkeypatch.setattr("tortoise.backup_sweep._sweep_graph_list", _fail)
    with pytest.raises(RuntimeError) as excinfo:
        census.build_report(cp=_EmptyCp(), proj=object())
    assert "nothing could be classified" in str(excinfo.value)


def test_the_org_filter_reports_one_tenant_without_inventing_a_blind_spot(monkeypatch):
    """`--org A` must not grade B's SWEPT graph as a blind spot (#15141 review, P2).

    `classify` reads "an org OWNS this name" from the INSTANCE-WIDE ownership
    index, so narrowing the ORG LIST before the sweep enumeration consulted only
    the filtered tenant's sweep list — and then every OTHER tenant's swept graph
    matched "an org's row/spelling claims this name, the sweep omits it" and was
    reported as `BLIND_SPOT` when the sweep was never asked. That bucket is what a
    human is meant to ACT on, and the runbook's retirement order is stated as
    forced by the blind spots, so a false one is a durability action aimed at
    another tenant's graph. The filter narrows the ROWS, never the inputs.

    ⛔ AND THIS FIXTURE ALONE DOES NOT GRADE THAT FIX (measured, #15138 round 6): every org here is
    given its OWN namespace in `_sweep_graph_list`, so narrowing the sweep index to the filtered
    tenant produces the same report and this test stays green under the pre-fix call shape. The
    discriminating case is the CROSS-ORG listing, and it lives in
    `test_the_org_filter_classifies_with_the_WHOLE_instance_s_sweep` below — kept separate rather
    than folded in, because the two assert different properties (row selection here, bucket
    truth there) and merging them would hide which one a change broke.
    """
    from tools import graph_topology_census as census

    other = "org_bbbbbbbbbbbbbbbbbbbbbbbb"
    monkeypatch.setattr("tortoise.supabase_control.is_supabase_enabled",
                        lambda: True, raising=False)
    monkeypatch.setattr("tortoise.backup_sweep.enumerate_orgs",
                        lambda source: [ORG, other])
    monkeypatch.setattr(census, "_list_graphs",
                        lambda proj: [f"org_{ORG}", f"org_{other}"])
    # `_namespace_index` yields the ORG ROW under `org` (`_namespace_owners` reads
    # `org.get("id")`), so the fake mirrors that shape rather than a bare id.
    monkeypatch.setattr(census, "_namespace_index", lambda cp: {
        f"org_{ORG}": {"org": {"id": ORG}, "gid": None},
        f"org_{other}": {"org": {"id": other}, "gid": None},
    })
    monkeypatch.setattr(census, "_node_count", lambda proj, name: 1)
    monkeypatch.setattr(census, "_used_memory", lambda proj: 0)
    monkeypatch.setattr("tortoise.backup_sweep._sweep_graph_list",
                        lambda source, org_id: [{"graph_id": f"{org_id}-g",
                                                 "kind": "default",
                                                 "namespace": f"org_{org_id}",
                                                 "graph_name": f"org_{org_id}"}])

    report = census.build_report(org_filter=ORG, cp=object(), proj=object())

    assert report["orgs_censused"] == 1
    assert report["org_filter"] == ORG
    # every graph the store answered is still ACCOUNTED for in the header figure …
    assert report["graphs_on_instance"] == 2
    # … while the rows are this tenant's only, and B's swept graph is NOT a blind spot
    assert {r["graph"]: r["bucket"] for r in report["rows"]} == {
        f"org_{ORG}": census.SWEPT}


def test_the_org_filter_classifies_with_the_WHOLE_instance_s_sweep(monkeypatch):
    """The filter narrows the ROWS, never the sweep the classification reads (#15138 round 6, P3).

    ⛔ THE SIBLING TEST ABOVE DOES NOT DISCRIMINATE, and a round-6 review measured it: its
    fixture gives every org its OWN namespace in `_sweep_graph_list`, so narrowing the sweep
    index to the filtered tenant produces the same report. Re-run with the pre-fix call shape
    (sweep index built from `orgs = [org_filter]`) and that test is still GREEN — measured.

    The case the fix exists for is a CROSS-ORG listing: the graph is `org_{ORG}` in the store and
    ORG owns it, but ORG's own sweep list does not name it — ANOTHER tenant's does. Then
    - pre-fix (index narrowed to ORG): nothing swept it, so "an org claims this name, the sweep
      omits it" holds and it is reported `blind-spot`;
    - this code (index built over `all_orgs`): the other tenant's own list names it, so it is
      `swept` — which is the truth, and which the runbook's retirement order depends on, since a
      false blind spot aims a durability action at a graph somebody is already dumping.
    """
    from tools import graph_topology_census as census

    other = "org_bbbbbbbbbbbbbbbbbbbbbbbb"
    monkeypatch.setattr("tortoise.supabase_control.is_supabase_enabled",
                        lambda: True, raising=False)
    monkeypatch.setattr("tortoise.backup_sweep.enumerate_orgs",
                        lambda source: [ORG, other])
    monkeypatch.setattr(census, "_list_graphs", lambda proj: [f"org_{ORG}"])
    monkeypatch.setattr(census, "_namespace_index", lambda cp: {
        f"org_{ORG}": {"org": {"id": ORG}, "gid": None},
    })
    monkeypatch.setattr(census, "_node_count", lambda proj, name: 1)
    monkeypatch.setattr(census, "_used_memory", lambda proj: 0)

    def _sweep(source, org_id):
        # ONLY the other tenant lists ORG's graph — the cross-org case the fixture above misses.
        if org_id == other:
            return [{"graph_id": f"{other}-g", "kind": "default",
                     "namespace": f"org_{ORG}", "graph_name": f"org_{ORG}"}]
        return []

    monkeypatch.setattr("tortoise.backup_sweep._sweep_graph_list", _sweep)

    report = census.build_report(org_filter=ORG, cp=object(), proj=object())
    # ⛔ The row is NOT in the report at all once the sweep attributes it to `other` — the filter
    # narrows ROWS by owner, so a graph another tenant already dumps is not this tenant's row. The
    # graded property is therefore the ABSENCE of a false blind spot, not the presence of a row:
    # `BLIND_SPOT` here is the bucket a human is meant to ACT on, and it must never appear for a
    # graph somebody is already dumping.
    assert census.BLIND_SPOT not in {r["bucket"] for r in report["rows"]}, report["rows"]
    assert report["counts"][census.BLIND_SPOT] == 0, report["counts"]

    # ⛔ NON-VACUITY, the other direction: with the PRE-FIX narrowing the SAME fixture must
    # produce `blind-spot`. Without this the assertion above could pass for the wrong reason (a
    # bucket that is `swept` however the index is built), which is exactly what made the sibling
    # test decoration.
    real_index = census._sweep_index
    monkeypatch.setattr(
        census, "_sweep_index",
        lambda orgs, *, source: (real_index([o for o in orgs if o == ORG], source=source)[0], []))
    narrowed = census.build_report(org_filter=ORG, cp=object(), proj=object())
    monkeypatch.setattr(census, "_sweep_index", real_index)
    assert {r["graph"]: r["bucket"] for r in narrowed["rows"]} == {
        f"org_{ORG}": census.BLIND_SPOT}, (
        "the pre-fix narrowing does NOT reproduce the false blind spot, so this fixture does "
        "not discriminate the fix — it is grading something else: "
        f"{[r for r in narrowed['rows']]}")


def test_a_restore_of_a_row_defect_does_not_blame_a_deletion(monkeypatch):
    """An `_invalid` row is a ROW DEFECT; "deleted or unknown" sends the operator
    looking for a tombstone that does not exist (#15138 review F4)."""
    from tortoise import backup_sweep

    monkeypatch.setattr(backup_sweep, "_sweep_graph_list",
                        lambda source, org_id: [{"graph_id": GID, "kind": "custom",
                                                 "namespace": "", "graph_name": "",
                                                 "_invalid": True}])
    with pytest.raises(ValueError) as excinfo:
        backup_sweep.resolve_active_graph(object(), ORG, GID)
    message = str(excinfo.value)
    assert "ACTIVE" in message and "repair" in message
    assert "deleted or unknown" not in message
    # ⛔ The message must not BLAME A SHAPE it cannot know. `_invalid` is reached by
    # three arms — an id-shaped namespace, a namespace embedding another graph's id,
    # and a row with no usable namespace at all (the arm THIS fixture drives: see
    # `namespace: ""` above) — so a parenthetical that names only the two id shapes
    # sends the operator hunting for an id in a column that is empty. Measured: this
    # arm's own row carries `"namespace": ""`, and the message used to read "it is
    # either shaped like a graph ID or it embeds another graph's id" (#15138 review).
    assert "no usable namespace" in message
    assert "either" not in message


# ── the shape the id guard alone let through: a DIFFERENT graph's id ───────
# A row whose namespace EMBEDS another graph's id (`org_{other}_{other_gid}`) is
# not id-SHAPED, so `assert_openable_graph_name` passed it at the four seams that
# called only that guard: the sweep dumped and METERED that graph under this org's
# key, and REST/MCP opened it, while the ACL — which resolves through
# `namespace_for`/`accepts_as_namespace` — fell back to this tenant's derived
# pattern. `assert_tenant_locator` is the same rule plus the embedded-id check.
OTHER_GID = "g_ffffffffffffffff"
EMBEDDING_FOREIGN = f"org_othertenant_{OTHER_GID}"


def test_a_namespace_embedding_a_DIFFERENT_graph_id_is_refused():
    from tortoise.graph_identity import assert_tenant_locator

    for name in (EMBEDDING_FOREIGN, f"org_{ORG}_{OTHER_GID}",
                 f"team_{ORG}_{OTHER_GID}"):
        with pytest.raises(GraphIdentityError):
            assert_tenant_locator(name, org_id=ORG, graph_id=GID)
    # The row's OWN id, in either spelling, is the name it may open.
    for name in (f"org_{ORG}_{GID}", f"team_{ORG}_{GID}", f"org_{ORG}"):
        assert assert_tenant_locator(name, org_id=ORG, graph_id=GID) == name


def test_a_freely_named_graph_and_the_stored_shapes_are_left_alone():
    """The narrow guard's whole point, and the FALSE-BLOCK regression pin.

    `accepts_as_namespace` additionally requires the name to belong to THIS
    tenant, and the repo's stored data does not always satisfy it —
    `tests/test_backup_sweep.py` pins `team_s_g_a` for org `team_s` and
    `team_myapp`/`team_beta` for defaults, and `organizations.graph_name` is a
    free-form stored NAME. A tenant-prefix test refused 8 of those fixtures when
    measured, so this guard refuses only a mismatched EMBEDDED id — pinned here so
    the tightening cannot creep back.
    """
    from tortoise.graph_identity import assert_tenant_locator

    for name in ("tortoise", "registry_tortoise", "live-v5",
                 "team_s_g_a", "team_myapp", "team_beta",
                 # a foreign locator with the SAME or no id is the documented
                 # residual: a control-plane defect, not a string predicate.
                 f"org_othertenant_{GID}"):
        assert assert_tenant_locator(name, org_id=ORG, graph_id=GID) == name


def test_the_sweep_fails_closed_on_a_namespace_naming_another_graph():
    """The row this guard exists for: another graph's id on this org's row."""
    from tortoise.backup_sweep import _sweep_graph_list, org_graph_name

    source = _FakeSource(org_graph_name=f"org_{ORG}",
                         graphs=[{"graph_id": GID, "kind": "custom",
                                  "namespace": EMBEDDING_FOREIGN}])
    rows = _sweep_graph_list(source, ORG)
    custom = [r for r in rows if r.get("graph_id") == GID]
    assert custom and custom[0].get("_invalid") is True
    assert custom[0]["graph_name"] == ""
    # …and a restore of that row blames the COLUMN, not a tombstone.
    with pytest.raises(ValueError) as excinfo:
        from tortoise import backup_sweep
        backup_sweep.resolve_active_graph(source, ORG, GID)
    assert "repair" in str(excinfo.value)
    # …and the fixture shapes the sweep is pinned on still sweep (no false block).
    source = _FakeSource(org_graph_name="team_myapp",
                         graphs=[{"graph_id": GID, "kind": "custom",
                                  "namespace": f"team_{ORG}_{GID}"}])
    rows = _sweep_graph_list(source, ORG)
    assert rows[0]["graph_name"] == "team_myapp"
    assert org_graph_name(source, ORG) == "team_myapp"


def test_the_rest_and_mcp_lanes_refuse_the_same_embedded_id(monkeypatch):
    """Both refuse, and they refuse the SAME row: no lane opens what another won't."""
    from tortoise.hosted_api import _data_graph_name

    assert _data_graph_name({"org_id": ORG, "graph_id": GID,
                             "graph_namespace": EMBEDDING_FOREIGN}) is None
    monkeypatch.setattr(mcp_auth, "_current_org_id", _Const(ORG))
    monkeypatch.setattr(mcp_auth, "_current_graph_id", _Const(GID))
    monkeypatch.setattr(mcp_auth, "_current_graph_namespace", _Const(EMBEDDING_FOREIGN))
    with pytest.raises(mcp_auth.AuthorizationError) as excinfo:
        mcp_auth._get_org_sdk()
    # ⛔ AND THE REFUSAL MUST NOT QUOTE THE ROW (#15138 review, P2). This is the
    # arm that exists for the embedded-FOREIGN id, so the row value here IS another
    # tenant's locator — and `GET /v1/graphs` never exposes a namespace, so a
    # message that quotes one is the only way org A ever learns org B's graph name.
    # Pinned on BOTH spellings the diagnosis could carry.
    message = str(excinfo.value)
    assert EMBEDDING_FOREIGN not in message
    assert "othertenant" not in message

    # ⛔ AND THE FOURTH SEAM HAS ITS OWN MESSAGE, so it needs its own pin: both
    # assertions above drive `mcp_auth._get_org_sdk`, and a mutation in
    # `mcp_server._dispatch_graph_name` — the seam that hands `db.select_graph`
    # the name itself — shipped green without this (round-14 review, P3: measured,
    # reinstating `({exc})` there left `test_15138` at 32 passed).
    from tortoise import mcp_server

    # read through `_mcp_auth` (mcp_server rebinds neither name, by design — see
    # the seam's own comment), so the context vars are set on the module it reads
    monkeypatch.setattr(mcp_server, "_current_org_id", _Const(ORG))
    monkeypatch.setattr(mcp_server, "_current_graph_id", _Const(GID))
    monkeypatch.setattr(mcp_server._mcp_auth, "_current_graph_namespace",
                        _Const(EMBEDDING_FOREIGN))
    with pytest.raises(mcp_auth.AuthorizationError) as dispatch_exc:
        mcp_server._dispatch_graph_name()
    dispatch_message = str(dispatch_exc.value)
    assert EMBEDDING_FOREIGN not in dispatch_message
    assert "othertenant" not in dispatch_message
    assert "not a storage" in dispatch_message


def test_a_defective_column_is_not_reported_as_a_MISSING_one(monkeypatch):
    """The operator text must blame the COLUMN for the row this issue measured.

    `_backup_graph` answered every `_invalid` row with "missing id/namespace", so
    the #15138 tenant — whose `graphs.namespace` is PRESENT and wrong — was sent
    to re-provision a row that exists (#15138 review). The two arms now carry
    their own reason.
    """
    from tortoise import backup_sweep

    for namespace, expect in (
        (GID, "not a storage name"),
        (EMBEDDING_FOREIGN, "not a storage name"),
    ):
        source = _FakeSource(org_graph_name=f"org_{ORG}",
                             graphs=[{"graph_id": GID, "kind": "custom",
                                      "namespace": namespace}])
        row = next(r for r in backup_sweep._sweep_graph_list(source, ORG)
                   if r.get("graph_id") == GID)
        out = backup_sweep._backup_graph(
            db=None, org_id=ORG, graph=row, registry=None, storage=None,
            config=None, now=None, incidents=None)
        assert out["status"] == "error"
        assert expect in out["error"] and "missing" not in out["error"]

    # …and a row that really IS missing its id/namespace keeps its own message.
    missing = {"graph_id": GID, "kind": "custom", "namespace": "",
               "graph_name": "", "_invalid": True}
    out = backup_sweep._backup_graph(
        db=None, org_id=ORG, graph=missing, registry=None, storage=None,
        config=None, now=None, incidents=None)
    assert "missing id/namespace" in out["error"]


# ── #17344: projection / URI / SDK / CLI choke points ──────────────────────


def test_projection_and_uri_resolver_refuse_bare_graph_id_without_creating_phantom(
    tmp_path,
):
    """Direct URI/projection opens must refuse bare g_<hex> before touching any store."""
    import tortoise.projection as proj_mod

    bare = "g_2b7e4c9d1a6f8035"
    full_ns = f"org_{ORG}_{bare}"

    # Positive validator stays strict (exact clean graph ID only).
    assert not graph_identity.is_graph_id_shaped(f"  {bare}  ")
    assert not graph_identity.is_graph_id_shaped(f"{bare}/")
    with pytest.raises(GraphIdentityError, match=bare):
        graph_identity.assert_openable_graph_name(f"  {bare}  ")

    with pytest.raises(GraphIdentityError, match=bare):
        proj_mod.resolve_db_endpoint(f"rediss://user:pw@cloud.example.com:6380/{bare}")
    with pytest.raises(GraphIdentityError, match=bare):
        proj_mod.resolve_db_endpoint(f"rediss://user:pw@cloud.example.com:6380/{bare}/")
    with pytest.raises(GraphIdentityError, match=bare):
        proj_mod.resolve_db_endpoint(
            "rediss://user:pw@cloud.example.com:6380/tortoise", graph_name=bare
        )
    with pytest.raises(GraphIdentityError, match=bare):
        proj_mod.resolve_db_endpoint(
            "rediss://user:pw@cloud.example.com:6380/tortoise", graph_name=f"  {bare}  "
        )
    # #11113 contract: empty graph_name must stay unblocked here.
    assert (
        proj_mod.resolve_db_endpoint(
            "rediss://user:pw@cloud.example.com:6380/tortoise", graph_name=""
        ).graph_name
        == ""
    )
    assert (
        proj_mod.resolve_db_endpoint(
            f"rediss://user:pw@cloud.example.com:6380/{full_ns}"
        ).graph_name
        == full_ns
    )

    db_file = tmp_path / "phantom_guard.db"
    with pytest.raises(GraphIdentityError, match=bare):
        proj_mod.FalkorProjection(str(db_file), graph_name=bare)
    with pytest.raises(GraphIdentityError, match=bare):
        proj_mod.FalkorProjection(str(db_file), graph_name=f"  {bare}  ")
    assert not db_file.exists(), "must refuse before creating an embedded DB file"

    with pytest.raises(GraphIdentityError, match=bare):
        proj_mod.FalkorProjection.from_uri(f"docker://:pw@localhost:6379/{bare}")
    with pytest.raises(GraphIdentityError, match=bare):
        proj_mod.FalkorProjection.from_uri(f"docker://:pw@localhost:6379/{bare}/")
    with pytest.raises(GraphIdentityError, match=bare):
        proj_mod.FalkorProjection.from_uri(
            "docker://:pw@localhost:6379/tortoise", graph_name=bare
        )

    class _FakeDb:
        def __init__(self) -> None:
            self.selected: list[str] = []

        def select_graph(self, name: str):
            self.selected.append(name)
            return name

    fake_proj = type("_FakeProj", (), {"db": _FakeDb()})()
    with pytest.raises(GraphIdentityError, match=bare):
        proj_mod.guarded_write_handle(fake_proj, bare)
    assert fake_proj.db.selected == []
    # Raw select_graph remains available for read-only census / cleanup tooling.
    assert fake_proj.db.select_graph(bare) == bare


def test_sdk_derive_graph_name_refuses_bare_graph_id():
    from tortoise.sdk import _derive_graph_name, _uri_graph_name

    bare = "g_2b7e4c9d1a6f8035"
    full_ns = f"org_{ORG}_{bare}"

    assert (
        _uri_graph_name(f"rediss://user:pw@cloud.example.com:6380/{bare}/") == bare
    )
    with pytest.raises(GraphIdentityError, match=bare):
        _derive_graph_name(namespace=None, graph_name=bare)
    with pytest.raises(GraphIdentityError, match=bare):
        _derive_graph_name(namespace=None, graph_name=f"  {bare}  ")
    with pytest.raises(GraphIdentityError, match=bare):
        _derive_graph_name(namespace=None, graph_name=None, uri_graph=bare)

    assert _derive_graph_name(namespace=None, graph_name=full_ns) == full_ns
    assert _derive_graph_name(namespace=None, graph_name="tortoise") == "tortoise"


def test_cli_record_reconcile_and_restore_refuse_bare_graph_id_before_opening_stores(
    monkeypatch, capsys
):
    import argparse
    import sys
    import types

    import tortoise.__main__ as main_mod
    import tortoise.cache_graph as cache_graph_mod
    import tortoise.projection as proj_mod
    from tortoise.record_reconcile import EXIT_UNAVAILABLE
    from tortoise.record_restore import EXIT_REFUSED

    bare = "g_2b7e4c9d1a6f8035"

    def _fail_store(*_args, **_kwargs):
        raise AssertionError("must not open Postgres or FalkorDB on bare graph ID")

    monkeypatch.setitem(sys.modules, "psycopg2", types.ModuleType("psycopg2"))
    monkeypatch.setattr(cache_graph_mod, "namespace_from_control_plane", lambda *a, **kw: None)
    monkeypatch.setattr(proj_mod.FalkorProjection, "from_uri", classmethod(_fail_store))
    monkeypatch.setattr(main_mod, "_connect_record", _fail_store)

    rc_rec = main_mod._cmd_record_reconcile(
        argparse.Namespace(
            record_dsn="postgresql://user:pw@db.example.com:5432/postgres",
            db="docker://:pw@localhost:6379/tortoise",
            org=ORG,
            graph=bare,
            cache_graph=bare,
            confirm_complete=None,
            writers_stopped=False,
            timeout_ms=None,
            json=False,
            journal=None,
        )
    )
    err_rec = capsys.readouterr().err
    assert rc_rec == EXIT_UNAVAILABLE
    assert bare in err_rec and "namespace" in err_rec.lower()

    rc_res = main_mod._cmd_record_restore(
        argparse.Namespace(
            record_dsn="postgresql://user:pw@db.example.com:5432/postgres",
            db="docker://:pw@localhost:6379/tortoise",
            org=ORG,
            graph=bare,
            cache_graph=bare,
            limit=None,
            allow_empty=False,
            confirm_production_graph=None,
            json=False,
        )
    )
    err_res = capsys.readouterr().err
    assert rc_res == EXIT_REFUSED
    assert bare in err_res and "namespace" in err_res.lower()


def test_cli_doctor_refuses_bare_graph_id_in_uri_without_probing_falkordb(
    monkeypatch, capsys
):
    import argparse

    import tortoise.__main__ as main_mod

    bare = "g_2b7e4c9d1a6f8035"
    secret = "s3cr3t-pw-token"
    probed: list[tuple[tuple, dict]] = []

    def _fail_probe(*args, **kwargs):
        probed.append((args, kwargs))
        raise AssertionError("doctor must not dial FalkorDB for a bare graph ID")

    monkeypatch.setattr("falkordb.FalkorDB", _fail_probe)
    monkeypatch.delenv("TORTOISE_DB_URI", raising=False)

    for uri in (
        f"rediss://user:{secret}@cloud.example.com:6380/{bare}",
        f"rediss://user:{secret}@cloud.example.com:6380/{bare}/",
    ):
        main_mod._cmd_doctor(
            argparse.Namespace(
                cmd="doctor",
                db=uri,
                path=None,
                offline=True,
            )
        )
        out = capsys.readouterr().out
        assert probed == [], f"doctor dialed FalkorDB for {uri!r}"
        assert "❌" in out
        assert "doctor --db" in out
        assert secret not in out
        assert bare in out
