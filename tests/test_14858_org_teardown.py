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
   in as is the product's own ``reg-<sha256(email)[:12]>`` identity, and the
   registry node cascade covers the labels the product's cascade covers
   (``hosted_api._purge_registry_org``, #13218).
"""

from __future__ import annotations

import os
import re
from pathlib import Path

import pytest

from tests._org_teardown import (
    OrgTeardownError,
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

    before = sorted(g for g in db.list_graphs() if g.startswith(namespace))
    assert before, ("fixture mint should have produced a namespace graph; "
                    "an empty set would make this test vacuous")
    assert team["graph_name"] in db.list_graphs(), (
        f"the org's default graph {team['graph_name']!r} must exist before "
        f"teardown, else the assertion below proves nothing")

    dropped = teardown_org(sdk, team["id"], namespace=namespace,
                           team_graph_name=team["graph_name"])
    assert dropped, "teardown reported nothing dropped — it did no work"

    after = [g for g in db.list_graphs()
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
        still = [g for g in raw.db.list_graphs()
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

    def _refuse(db, name, **kwargs):
        return False  # the guard's "ambiguous" answer: nothing transmitted

    monkeypatch.setattr(guard, "safe_graph_delete", _refuse)

    with pytest.raises(OrgTeardownError) as exc:
        teardown_org(sdk, team["id"], namespace=namespace,
                     team_graph_name=team["graph_name"])
    assert "survived teardown" in str(exc.value)
    # The name must appear, so an operator reading the red knows WHICH graph.
    assert team["graph_name"] in str(exc.value)


def test_register_identity_is_the_products_own_anchor():
    """The hosted teardown signs in as the identity the PRODUCT seeds.

    ``hosted_api.register_user`` passes ``p_identity=f"reg-{sha256(email)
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

    labels = re.findall(r"MATCH \((?:m|k|i|t):(\w+)", product_body)
    assert labels, "could not read the product cascade's labels — fix this pin"
    for label in sorted(set(labels)):
        assert label in helper_body, (
            f"the product's org cascade deletes :{label} nodes but "
            f"tests/_org_teardown._purge_registry_org_nodes does not — "
            f"a torn-down org would leave them behind (#14858)")


def test_both_fixtures_still_call_their_teardown():
    """Wiring pin: the finalisations that make the teardown unskippable.

    A teardown that exists but is not CALLED is the original defect. Both
    fixtures must invoke it after their ``yield`` (a fixture finaliser runs on
    a failed test too — a test-body call would not).
    """
    hosted = (REPO_ROOT / "tests" / "e2e" / "hosted" / "conftest.py").read_text(
        encoding="utf-8")
    assert "yield _register" in hosted, (
        "tenant_factory's yield moved — re-check its finalisation")
    assert "    _teardown_tenants(api, hosted_env, created)" in hosted, (
        "tenant_factory no longer calls _teardown_tenants after its yield: a "
        "hosted-e2e run would leak every org it registers (#14858)")

    root_conftest = (REPO_ROOT / "tests" / "conftest.py").read_text(encoding="utf-8")
    start = root_conftest.index("def provision_test_user")
    body = root_conftest[start:root_conftest.index("@pytest.fixture\ndef test_user")]
    assert "from tests._org_teardown import teardown_org" in body, (
        "provision_test_user's finalisation no longer imports the teardown — "
        "a TORTOISE_DB_URI session would leave its graphs on the server "
        "(#14858)")
    assert "teardown_org(rec[\"sdk\"], rec[\"org_id\"]" in body, (
        "provision_test_user no longer tears its org down (#14858)")
    # And it must be gated on the URI-backed session, which is the only shape
    # where the temp dir does NOT hold the graphs. An unconditional drop would
    # be WRONG in the embedded lane (the graphs are in the temp dir, and a
    # drop there is pure churn).
    assert '_uri_backed = bool(os.environ.get("TORTOISE_DB_URI"))' in body, (
        "the record/cloud-backed gate that decides whether a temp dir actually "
        "reclaims the graphs was removed or reworded (#14858)")
