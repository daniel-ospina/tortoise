"""#14592 Phase A — REST read parity for Objects, Subjects, Sources, relations, belief.

**The defect this file pins.** The product could CREATE four ontology layers
(Point · Object · Subject · Source) and READ back one. Measured on the live
`/openapi.json` before this change: `/v1/objects` and `/v1/subjects` were
POST-only, `/v1/sources` did not exist, and there was no route for relations or
confidence — while every one of those reads already existed behind the MCP door.
An app could hand us knowledge and could not ask *what do you know about? what is
connected to X? how sure are you?*

So each test below asserts a READ against state written through the PUBLIC write
door (or, where no door exists for the shape, through the SDK/repo the route
delegates to), because the class of bug being closed is "the write succeeded and
nothing can read it back" — a test that seeded the graph directly would pass on
the broken tree too if the route were absent … which it was, so the route's own
existence is asserted implicitly by every 200.

⛔ **Nothing here asserts a new MCP tool or a new public SDK method.** Phase A is
REST parity plus reuse: the delegation table is `tortoise/entity_reads.py`'s
module docstring, and the two reads that had no reusable function are free
functions there.

Runnable with the docker lane (a test graph — never `live-v5`):

    uv run python tools/test_lane.py run -- tests/test_14592_read_parity.py -v
"""
from __future__ import annotations

import contextlib
import os
from urllib.parse import quote

import pytest

# #67: mandatory before `tortoise.auth` import in a hosted-API test process.
os.environ.setdefault("TORTOISE_SECRET_PEPPER", "test-static-pepper")
os.environ.setdefault("RATE_LIMIT_DISABLED", "1")

_ORG = "team-14592"


def _team() -> dict:
    """The org dict `get_current_org` resolves — full limits (a stub missing
    them makes the quota gate 500 instead of passing, #310)."""
    return {
        "org_id": _ORG, "key_id": "test-key-14592", "tier": "free",
        "graph_id": None, "scopes": [], "legacy_full_access": True,
        "delegation_depth": None, "created_by_key_id": None,
        "max_users": 1, "max_graphs": 1, "max_points": 100000,
        "max_api_keys": 2, "max_sessions": None,
    }


def _seed_registry(ha) -> None:
    """The MCP/quota lanes read the quota from the REGISTRY graph, so an org
    that exists nowhere is refused before any write."""
    sdk = ha._make_sdk(namespace="registry")
    try:
        # ⛔ `_query(..., read_only=False)`, not `.query(...)`: no SDK door creates a
        # registry Team under a CALLER-CHOSEN id (`_org_create` mints its own), so
        # this is a raw write, and the vendor's unified verb states which arm it is
        # (`query`/`ro_query` both delegate to it). `.query` on an untyped raw
        # handle is the ordinary-word receiver the privatisation ratchet counts as
        # residue, so a new one is new debt in `surface-guard` — `read_only=False`
        # says "write" out loud instead.
        sdk._get_registry()._query(
            "CREATE (t:Team {id:$id})", params={"id": _ORG}, read_only=False)
    finally:
        sdk.close()


@contextlib.contextmanager
def _graph(db_path):
    from tests._http_fixtures import patched_tortoise_sdk

    with patched_tortoise_sdk(db_path):
        import tortoise.hosted_api as ha

        _seed_registry(ha)
        yield ha


@contextlib.contextmanager
def _rest_client(org=None):
    """A client with the auth dependency overridden.

    ``org`` defaults to the full-access org. The SCOPE tests pass a narrower-key
    factory: ``_require_scope`` short-circuits on ``legacy_full_access`` or
    ``key_id is None``, so a scoped 403 is only reachable through this seam
    (`get_current_org_gated`'s own docstring names the override path as the
    supported test seam).
    """
    from tests._verdict import verdict_client
    from tortoise.hosted_api import app, get_current_org

    app.dependency_overrides[get_current_org] = org or _team
    try:
        with verdict_client(app) as client:
            yield client
    finally:
        app.dependency_overrides.clear()


def _sdk(ha):
    """A handle on the SAME graph the routes resolve, for seeding shapes no
    public REST door writes (an edge, a lifecycle status, an EP baseline)."""
    return ha._make_sdk(namespace=_ORG)


def _seed_historical_object(ha, oid, name, kind):
    """Seed a stored row whose off-vocabulary kind the create door now refuses."""
    sdk = _sdk(ha)
    try:
        sdk._get_proj()._upsert_object({
            "id": oid, "name": name,
            "objectKind": kind, "object_kind": kind,
        })
    finally:
        sdk.close()


def _scoped_key() -> dict:
    """A key holding a data-unrelated scope and NO ``graphs:read``.

    ``_require_scope`` allows ``legacy_full_access`` and session auth
    unconditionally, so a key that must be REFUSED has to be a scoped key that is
    neither.
    """
    return {**_team(), "legacy_full_access": False, "scopes": ["keys:manage"]}


# ── GET /v1/objects ────────────────────────────────────────────────────────

def test_objects_list_reads_back_what_the_write_door_created(tmp_path):
    with _graph(str(tmp_path / "g.db")), _rest_client() as client:
        for name, kind in (("ACME", "goal"), ("GROW", "core:goal")):
            r = client.post("/v1/objects", json={"name": name, "objectKind": kind})
            assert r.status_code == 200, r.text
        r = client.get("/v1/objects")
        assert r.status_code == 200, r.text
        body = r.json()
        names = sorted(o["name"] for o in body["objects"])
        assert names == ["ACME", "GROW"], body
        assert body["count"] == 2, body
        # A complete page is POSITIVELY marked complete, not left un-marked.
        assert body["truncated"] is False, body
        assert "total_available" not in body, body


def test_objects_list_filters_on_the_kind_the_write_door_writes(tmp_path):
    """`objectKind` is the write door's own property; a filter on any other name
    would answer an empty page for a graph full of the thing asked for."""
    with _graph(str(tmp_path / "g.db")), _rest_client() as client:
        other = client.post(
            "/v1/objects", json={"name": "ACME", "objectKind": "core:plan"})
        assert other.status_code == 200, other.text
        grown = client.post("/v1/objects", json={"name": "GROW", "objectKind": "goal"})
        assert grown.status_code == 200, grown.text
        r = client.get("/v1/objects", params={"kind": "goal"})
        assert r.status_code == 200, r.text
        body = r.json()
        assert [o["name"] for o in body["objects"]] == ["GROW"], body


def test_objects_list_pages_over_a_total_order_and_says_it_truncated(tmp_path):
    """Paging: the marker must be true ONLY while matches remain, over a TOTAL order.

    ⚠️ Three falsifiers, because the first version of this test could not red for
    any of them:

    * **the terminal page must not claim truncation** — computed from
      ``total > page length`` (pre-fix), offsets 0 and 1 said "more remain"
      correctly, but offset 2 (the last page) and offset 3 (past the end, empty)
      ALSO said ``truncated: true``. That is the inverse of #8447: a caller paging
      ``while truncated`` never terminates, and "more remain" becomes
      indistinguishable from "this was the end".
    * **the order must be TOTAL** — two of the four carriers share a NAME
      (``#3590 D2`` makes same-named carriers legal), so ``ORDER BY name`` alone
      is not a total order and each page's separate query returns a non-adjacent
      slice: rows get dropped and repeated while the exact count still reports
      the enumeration complete (``#5346``). With distinct names the mutant was
      indistinguishable, which is why the fixture is not distinct.
    * **the total is EXACT** — a real ``count()`` under the same WHERE, not a
      lower bound wearing a total's clothes.

    ⚠️ The same-name pair is planted BELOW the write door on purpose: the door is
    idempotent by name (measured — two ``POST /v1/objects`` with one name leave
    ONE row, ``count() == 1``), so a fixture built only from it cannot carry the
    pair this test exists to page over.
    """
    with _graph(str(tmp_path / "g.db")) as ha, _rest_client() as client:
        for name in ("SAME", "B", "C"):
            client.post("/v1/objects", json={"name": name, "objectKind": "goal"})
        sdk = _sdk(ha)
        try:
            # A WRITE with no door, for the reason above. `_query(...,
            # read_only=False)` states the arm (`_seed_registry` explains why).
            sdk._get_proj().g._query(
                "CREATE (o:Object {id:$id, name:'SAME', objectKind:'goal'})",
                params={"id": "obj-dup-14592"}, read_only=False)
        finally:
            sdk.close()
        seen: list[str] = []
        # 4 rows, one per page: offsets 0-2 have rows behind them, 3 is the
        # terminal page, 4 is PAST the end and empty.
        expected_truncated = {0: True, 1: True, 2: True, 3: False, 4: False}
        for offset, truncated in expected_truncated.items():
            r = client.get("/v1/objects", params={"limit": 1, "offset": offset})
            assert r.status_code == 200, r.text
            body = r.json()
            assert body["truncated"] is truncated, (offset, body)
            if truncated:
                assert body["total_available"] == 4, (offset, body)
            else:
                # A complete answer must not advertise a total it did not cut to.
                assert "total_available" not in body, (offset, body)
            seen.extend(o["name"] for o in body["objects"])
        # Every row exactly once, none dropped or repeated — over the same-name
        # pair, which a per-page query on a non-total order cannot guarantee.
        assert sorted(seen) == ["B", "C", "SAME", "SAME"], seen


def test_sources_list_pages_with_the_same_offset_truth(tmp_path):
    """The Python-paged route asks the same question as the store-paged one.

    ``/v1/sources`` pages the whole-population answer in Python, so it carries its
    own ``offset`` into the marker; a fix applied to one route family and not the
    other would leave the same non-terminating walk here.
    """
    with _graph(str(tmp_path / "g.db")) as ha, _rest_client() as client:
        sdk = _sdk(ha)
        try:
            for i in range(2):
                sdk._create_point("statement", "extracted",
                                  extractedFrom=f"https://example.test/src-{i}")
        finally:
            sdk.close()
        pages = {
            offset: client.get("/v1/sources",
                               params={"limit": 1, "offset": offset}).json()
            for offset in (0, 1, 2)
        }
        # 2 sources, one per page: offset 0 has one behind it, offset 1 is the
        # terminal page, offset 2 is past the end. Pre-fix all three said True.
        assert [p["truncated"] for p in pages.values()] == [True, False, False], pages
        assert pages[0]["total_available"] == 2, pages
        assert "total_available" not in pages[1], pages
        assert pages[2]["sources"] == [], pages


def test_sources_list_pages_over_a_TOTAL_order_so_a_walk_cannot_drop_a_row(
        tmp_path):
    """#14593 review P2: this route sliced the CALLEE's NON-TOTAL order.

    ``_list_sources`` ends ``ORDER BY points DESC`` and the route re-issues that
    query once per page, so equal-``points`` rows (the ORDINARY shape — one
    extracted Point per provenance Source) may be returned in any order, and not
    necessarily the SAME order on the next request. A walk could then drop one
    row and repeat another while the marker positively said ``truncated: false``
    — the silent-drop class ``#5346`` names, closed on the two layer lists and
    missing here.

    ⛔ The falsifier is the ORDER, not just the set: the URLs are created in
    reverse-alphabetical order and all tie on ``points``, so a pass requires the
    documented total order ``(-points, url)`` rather than whatever the engine's
    tie order happens to be. Then a real offset walk is checked to visit every
    row exactly once, which is the property a caller actually relies on.
    """
    urls = ("https://example.test/zeta", "https://example.test/alpha",
            "https://example.test/mike")
    with _graph(str(tmp_path / "g.db")) as ha, _rest_client() as client:
        sdk = _sdk(ha)
        try:
            for u in urls:  # created in this order, every row on `points = 1`
                sdk._create_point("statement", "extracted", extractedFrom=u)
        finally:
            sdk.close()
        whole = client.get("/v1/sources", params={"limit": 50}).json()
        assert [r["url"] for r in whole["sources"]] == sorted(urls), whole

        walk: list[str] = []
        offset = 0
        while True:
            page = client.get(
                "/v1/sources", params={"limit": 1, "offset": offset}).json()
            walk += [r["url"] for r in page["sources"]]
            if not page["truncated"]:
                break
            offset += 1
            assert offset <= len(urls), ("the walk did not terminate", walk)
        assert walk == sorted(urls), walk
        assert len(set(walk)) == len(walk), walk


def test_sources_list_imposes_a_TOTAL_order_the_callee_does_not_guarantee(
        tmp_path, monkeypatch):
    """⚠️ The callee orders by `points DESC` ONLY, and `points` ties are the
    COMMON shape (a provenance Source with one extracted Point is the ordinary
    row) — so the order `/v1/sources` pages over is NOT total (#5346), and the
    route re-reads the whole population on EVERY page.

    A non-total order therefore lets an offset walk repeat one row and drop
    another while the marker still reports the enumeration complete — the exact
    silent-loss shape `entity_reads.list_layer` closes on the sibling route with
    `ORDER BY n.{order_prop}, id(n)`.

    ⛔ The callee is REPLACED here rather than seeded through the graph on
    purpose, and the reason is MEASURED: the tie order the engine returns is not
    stable across fixtures. With the sort line removed, the graph-seeded test
    above observes `mike, …, alpha` for creation order `zeta, alpha, mike` (so it
    reds there), while a five-Source probe of the same route on this tree came
    back in key order and would have passed. That is what "not total" means — the
    tier order is the engine's to choose — so a graph fixture's discriminating
    power is a property of the engine's current group order, not of the contract.
    This fixture does not depend on it: the SAME population is handed back with
    the tie order flipping between reads, which is the hazard exactly as a route
    that re-issues the read per page would meet it, on any engine.

    Pre-fix this test is RED — the walk returns `[mm, aa, aa]` (a duplicate) and
    never yields `zz` (a dropped row) — which is what makes it a pin.
    """
    from tortoise.sdk import TortoiseSDK

    rows = [
        {"url": "https://example.test/mm", "sourceKind": "web", "points": 2},
        {"url": "https://example.test/zz", "sourceKind": "web", "points": 1},
        {"url": "https://example.test/aa", "sourceKind": "web", "points": 1},
    ]
    calls = {"n": 0}

    def _callee(self, kind=None):
        calls["n"] += 1
        # Same population, tie order flipped on every read: `points DESC`
        # permits EITHER, and a per-page re-read sees both.
        ties = [rows[1], rows[2]] if calls["n"] % 2 else [rows[2], rows[1]]
        return [dict(rows[0]), *[dict(r) for r in ties]]

    with _graph(str(tmp_path / "g.db")) as _ha, _rest_client() as client:
        monkeypatch.setattr(TortoiseSDK, "_list_knowledge", _callee)
        body = client.get("/v1/sources", params={"limit": 50}).json()
        assert [r["url"] for r in body["sources"]] == [
            "https://example.test/mm",
            "https://example.test/aa",
            "https://example.test/zz",
        ], body

        walked: list[str] = []
        expected_truncated = {0: True, 1: True, 2: False, 3: False}
        for offset, truncated in expected_truncated.items():
            page = client.get("/v1/sources",
                              params={"limit": 1, "offset": offset}).json()
            assert page["truncated"] is truncated, (offset, page)
            walked.extend(r["url"] for r in page["sources"])
        # Every row exactly once, in the documented order — no drop, no repeat.
        assert walked == ["https://example.test/mm",
                          "https://example.test/aa",
                          "https://example.test/zz"], walked


def test_objects_list_excludes_ended_rows_and_the_id_still_reads(tmp_path):
    """The `/v1/points` tombstone contract, one layer over: ended rows leave the
    listing surface and stay retrievable BY ID."""
    with _graph(str(tmp_path / "g.db")) as ha, _rest_client() as client:
        node = client.post(
            "/v1/objects", json={"name": "OLD", "objectKind": "goal"}).json()
        sdk = _sdk(ha)
        try:
            # A WRITE with no door: nothing in the SDK ends an Object (the
            # lifecycle writers are Point-only) and `_delete_entity` would remove
            # the row the by-id arm below asserts is still reachable. The verb is
            # `_query(..., read_only=False)` for the reason `_seed_registry` states.
            sdk._get_proj().g._query(
                "MATCH (o:Object {id:$id}) SET o.status = 'deprecated'",
                params={"id": node["id"]}, read_only=False)
            listed = client.get("/v1/objects").json()
            assert [o["name"] for o in listed["objects"]] == [], listed
            assert client.get(f"/v1/objects/{node['id']}").status_code == 200
        finally:
            sdk.close()


def test_object_by_id_is_scoped_to_its_own_layer(tmp_path):
    """An id that names a Point is a REAL entity this LAYER-scoped route does not
    serve — 404 here, 200 at the route that owns its label.

    ⚠️ The POSITIVE CONTROL in the same test is the falsifier. On the pre-change
    tree there was no ``GET /v1/objects/{id}`` AT ALL, so "the route refuses the
    wrong label" and "the route does not exist" were INDISTINGUISHABLE from a 404
    alone — the review measured this test passing unchanged on `origin/main`.
    Asserting the SAME path answers 200 for a real Object id makes the test
    unable to pass without the route.
    """
    with _graph(str(tmp_path / "g.db")), _rest_client() as client:
        p = client.post("/v1/points", json={
            "content": "a claim", "kind": "statement"}).json()
        obj = client.post("/v1/objects", json={
            "name": "REAL", "objectKind": "goal"}).json()
        r = client.get(f"/v1/objects/{p['id']}")
        assert r.status_code == 404, r.text
        assert client.get(f"/v1/points/{p['id']}").status_code == 200
        assert client.get("/v1/objects/does-not-exist").status_code == 404
        # The positive control: this path DOES serve its own layer.
        assert client.get(f"/v1/objects/{obj['id']}").status_code == 200


def test_by_id_routes_enforce_the_same_scope_as_the_list_routes(tmp_path):
    """A narrower key must not fetch a payload it cannot even LIST.

    Review finding P0: the three by-id handlers delegated to a helper that had no
    `_require_scope`, so `GET /v1/objects` answered 403 while
    `GET /v1/objects/{id}` answered 200 for the SAME key — the contract
    `_require_scope`'s docstring states ("never post-filter: the check is the
    FIRST statement of a data handler"), violated in exactly the direction that
    leaks a payload.
    """
    with _graph(str(tmp_path / "g.db")) as _ha, _rest_client() as client:
        obj = client.post("/v1/objects", json={
            "name": "SCOPED", "objectKind": "goal"}).json()
        who = client.post("/v1/subjects", json={
            "name": "SCOPED-S", "subjectKind": "person"}).json()
    with _graph(str(tmp_path / "g.db")), _rest_client(_scoped_key) as client:
        assert client.get("/v1/objects").status_code == 403
        assert client.get("/v1/subjects").status_code == 403
        assert client.get(f"/v1/objects/{obj['id']}").status_code == 403
        assert client.get(f"/v1/subjects/{who['id']}").status_code == 403
        assert client.get("/v1/sources").status_code == 403
        assert client.get(f"/v1/sources/{quote('https://x.test/a', safe='')}"
                          ).status_code == 403
        assert client.get(f"/v1/entities/{obj['id']}/relations").status_code == 403
        assert client.get(f"/v1/entities/{obj['id']}/belief").status_code == 403


# ── GET /v1/subjects ───────────────────────────────────────────────────────

def test_subjects_list_and_by_id_mirror_the_objects_route(tmp_path):
    with _graph(str(tmp_path / "g.db")), _rest_client() as client:
        s = client.post("/v1/subjects", json={
            "name": "Daniel", "subjectKind": "person"}).json()
        client.post("/v1/subjects", json={"name": "Ops", "subjectKind": "team"})
        body = client.get("/v1/subjects").json()
        assert sorted(x["name"] for x in body["subjects"]) == ["Daniel", "Ops"], body
        assert client.get("/v1/subjects", params={
            "kind": "person"}).json()["count"] == 1
        one = client.get(f"/v1/subjects/{s['id']}")
        assert one.status_code == 200, one.text
        assert one.json()["subjectKind"] == "person", one.text
        assert client.get("/v1/subjects/nope").status_code == 404


# ── the `kind` filter is GRADED: an unknown kind is refused, not answered ──

def test_layer_lists_refuse_a_kind_no_vocabulary_declares(tmp_path):
    """#14593 review P1: an unknown `kind` answered a page marked COMPLETE.

    Pre-fix, `?kind=org` reached `entity_reads.list_layer`, matched nothing and
    returned `200 {"objects": [], "count": 0, "total_available": 0,
    "truncated": false}` — byte-identical to "this graph names no Objects of that
    kind", and POSITIVELY marked complete by the offset-aware marker this PR
    added. That is the fail-open class the PR fixes one file over (#8447), on a
    brand-new read surface, and the sibling route already refuses the input
    (`list_points` -> 400 via `known_kinds()`), so the two list surfaces must not
    grade the same bad input differently.
    """
    with _graph(str(tmp_path / "g.db")), _rest_client() as client:
        client.post("/v1/objects", json={"name": "ACME", "objectKind": "goal"})
        client.post("/v1/subjects", json={"name": "Ops", "subjectKind": "team"})
        for route in ("/v1/objects", "/v1/subjects"):
            r = client.get(route, params={"kind": "org"})
            assert r.status_code == 400, (route, r.text)
            detail = r.json()["detail"]
            # the `list_points` shape: the refusal NAMES the vocabulary it
            # refused against, so a caller can correct a typo from the response.
            assert detail.startswith("kind must be one of "), (route, detail)


def test_layer_lists_refuse_a_kind_declared_on_another_layer(tmp_path):
    """A layer mix-up is refused too — `organization` is §5's SUBJECT kind."""
    with _graph(str(tmp_path / "g.db")), _rest_client() as client:
        client.post("/v1/objects", json={"name": "ACME", "objectKind": "goal"})
        r = client.get("/v1/objects", params={"kind": "organization"})
        assert r.status_code == 400, r.text
        assert "kind must be one of " in r.json()["detail"], r.json()


def test_layer_lists_still_read_an_off_vocabulary_kind_the_graph_carries(tmp_path):
    """The GRAPH wins over the vocabulary — a refusal must not become a false block.

    Both spellings asserted here are UNDECLARED (the first two asserts measure
    that, rather than trusting it): the write doors on `<layer>Kind` are open, so
    a stored off-vocabulary kind exists, and refusing a filter over a row the
    caller can otherwise page to would be worse than the silence being fixed.
    This is also why a declared-vocabulary-ONLY validator was rejected here — it
    would refuse this file's own existing rows (`objectKind="organisation"`,
    `subjectKind="person"`).
    """
    from tortoise.kind_layers import declared_layers

    assert declared_layers("organisation") == frozenset()
    assert declared_layers("person") == frozenset()
    with _graph(str(tmp_path / "g.db")) as ha, _rest_client() as client:
        _seed_historical_object(ha, "obj-14592-acme", "ACME", "organisation")
        client.post("/v1/objects", json={"name": "GROW", "objectKind": "goal"})
        r = client.get("/v1/objects", params={"kind": "organisation"})
        assert r.status_code == 200, r.text
        assert [o["name"] for o in r.json()["objects"]] == ["ACME"], r.json()
        client.post("/v1/subjects", json={"name": "Daniel", "subjectKind": "person"})
        s = client.get("/v1/subjects", params={"kind": "person"})
        assert s.status_code == 200, s.text
        assert [x["name"] for x in s.json()["subjects"]] == ["Daniel"], s.json()


def test_layer_lists_admit_a_declared_kind_this_graph_does_not_carry(tmp_path):
    """An honest "you know nothing" is a COMPLETE EMPTY page, never a 400.

    Covers core kinds (``goal``, ``core:team``) and pack-declared subject kinds
    (``product-strategy:customer``, #16414) on a graph with zero rows of those kinds.
    """
    with _graph(str(tmp_path / "g.db")), _rest_client() as client:
        other = client.post(
            "/v1/objects", json={"name": "ACME", "objectKind": "core:plan"})
        assert other.status_code == 200, other.text
        r = client.get("/v1/objects", params={"kind": "goal"})
        assert r.status_code == 200, r.text
        assert r.json()["objects"] == [], r.json()
        assert r.json()["truncated"] is False, r.json()
        t = client.get("/v1/subjects", params={"kind": "core:team"})
        assert t.status_code == 200, t.text
        assert t.json()["subjects"] == [], t.json()
        assert t.json()["truncated"] is False, t.json()
        # #16414: pack-declared subject kind on an empty graph (no customer rows yet)
        c = client.get("/v1/subjects", params={"kind": "product-strategy:customer"})
        assert c.status_code == 200, c.text
        assert c.json()["subjects"] == [], c.json()
        assert c.json()["truncated"] is False, c.json()


def test_layer_lists_refuse_an_invented_NAMESPACE_but_read_a_carried_one(tmp_path):
    """⛔ review P2: a namespaced `kind` was admitted by stripping the namespace.

    The first validator asked `kind_layers.declared_layers(kind)`, which
    deliberately strips ANY namespace (`domain_loader.kind_is_known` splits on
    `:`). Measured: `declared_layers('zzz:goal') == ['object', 'point']`, so
    `?kind=zzz:goal` answered the empty-and-complete page the validator exists to
    remove, while `?kind=zzz:team` was refused on the Subject route — the two
    layers grading one input differently. Admission now takes the layer's own
    EXACT spellings (bare, or the repo's `core:` form) plus whatever the graph
    CARRIES, so a namespace nobody declares is refused …

    …and a namespaced kind the graph really holds is still readable (the
    fail-closed fix must not become a false block): both directions in one test.
    """
    with _graph(str(tmp_path / "g.db")) as ha, _rest_client() as client:
        client.post("/v1/objects", json={"name": "ACME", "objectKind": "goal"})
        for route, kind in (("/v1/objects", "zzz:goal"),
                            ("/v1/subjects", "zzz:team"),
                            ("/v1/subjects", "zzz:customer"),
                            ("/v1/subjects", "core:customer")):
            r = client.get(route, params={"kind": kind})
            assert r.status_code == 400, (route, kind, r.text)
            assert "kind must be one of " in r.json()["detail"], r.json()
        # A row the graph CARRIES under that spelling makes it readable.
        _seed_historical_object(ha, "obj-14592-ns", "NS", "zzz:goal")
        ok = client.get("/v1/objects", params={"kind": "zzz:goal"})
        assert ok.status_code == 200, ok.text
        assert [o["name"] for o in ok.json()["objects"]] == ["NS"], ok.json()


def test_layer_lists_treat_the_two_spellings_of_one_kind_as_one_kind(tmp_path):
    """⛔ review P2/P3: `team` and `core:team` are ONE kind on both sides.

    §5's subject vocabulary is NAMESPACED (`subject_kind_names()` = `core:team`,
    `core:role`, …), so a validator that only compared against the vocabulary's
    own spellings refused `?kind=team` — the spelling `POST /v1/subjects` itself
    writes — with a 400. And once both spellings are admitted, an EQUALITY filter
    answers `200 count: 0, truncated: false` for whichever spelling the rows do
    not happen to use, which is the misleading-complete page this whole
    validation exists to remove.

    ⛔ An ARBITRARY namespace is a different vocabulary item and stays exact:
    `zzz:goal` must not pull in the bare `goal` rows.
    """
    with _graph(str(tmp_path / "g.db")) as ha, _rest_client() as client:
        # ⛔ BEFORE any write: the BARE spelling must be admitted on an EMPTY
        # graph. This is the discriminating assertion — with a row present the
        # `carried` arm admits the spelling on its own, so the rest of this test
        # passes on the UNFIXED validator (measured). Only the empty graph
        # exercises the vocabulary arm the bare-form rule lives in.
        for k in ("team", "role"):
            r = client.get("/v1/subjects", params={"kind": k})
            # `.get`: on the UNFIXED validator the body is a 400 with no
            # `count`, and subscripting it raised KeyError instead of reporting
            # the state this assertion exists to catch.
            assert (r.status_code, r.json().get("count")) == (200, 0), (k, r.text)
        client.post("/v1/subjects", json={"name": "Ops", "subjectKind": "team"})
        client.post("/v1/subjects", json={"name": "QA", "subjectKind": "core:team"})
        client.post("/v1/objects", json={"name": "ACME", "objectKind": "goal"})
        _seed_historical_object(ha, "obj-14592-ns2", "NS", "zzz:goal")

        # The bare spelling is admitted (not a 400) and finds BOTH rows.
        for kind in ("team", "core:team"):
            r = client.get("/v1/subjects", params={"kind": kind})
            assert r.status_code == 200, (kind, r.text)
            assert sorted(s["name"] for s in r.json()["subjects"]) == ["Ops", "QA"], \
                (kind, r.json())
        # ⛔ The CARRIED arm answers the equivalence too: a graph holding the
        # BARE off-vocabulary spelling must admit its `core:` form (the filter
        # would answer correctly for either, so refusing one is a pure over-block).
        _seed_historical_object(ha, "obj-14592-bare", "BARE", "organisation")
        for kind in ("organisation", "core:organisation"):
            r = client.get("/v1/objects", params={"kind": kind})
            assert r.status_code == 200, (kind, r.text)
            assert [o["name"] for o in r.json()["objects"]] == ["BARE"], (kind, r.json())
        # …and the equivalence is `core:`-only: an arbitrary namespace is exact.
        for kind, expected in (("goal", ["ACME"]), ("core:goal", ["ACME"]),
                               ("zzz:goal", ["NS"])):
            r = client.get("/v1/objects", params={"kind": kind})
            assert r.status_code == 200, (kind, r.text)
            assert [o["name"] for o in r.json()["objects"]] == expected, (kind, r.json())


def test_layer_lists_admit_the_nil_kind_and_never_name_a_value_they_refuse(tmp_path):
    """⛔ review P2: `other` was REFUSED while the refusal listed it as allowed.

    `declared_layers('other')` is `frozenset()` BY DESIGN (`NIL_KINDS`), so the
    declared arm could never admit it and only a carried row could — yet the 400's
    `allowed` list is built from the layer vocabulary, which names `other`. A
    refusal that names a value it rejects is a false block, and `other` is the
    fold's ON CREATE default on EVERY entity layer, so it is always answerable.
    """
    from tortoise.kind_layers import NIL_KINDS

    assert NIL_KINDS  # the arm exists to be exercised, not assumed
    with _graph(str(tmp_path / "g.db")), _rest_client() as client:
        client.post("/v1/objects", json={"name": "ACME", "objectKind": "goal"})
        for route in ("/v1/objects", "/v1/subjects"):
            for kind in sorted(NIL_KINDS):
                r = client.get(route, params={"kind": kind})
                assert r.status_code == 200, (route, kind, r.text)
                assert r.json()["truncated"] is False, r.json()
        # …and a refused kind's `allowed` list never names the value it refused.
        bad = client.get("/v1/objects", params={"kind": "org"})
        allowed = bad.json()["detail"].removeprefix("kind must be one of ")
        for kind in sorted(NIL_KINDS):
            assert repr(kind) in allowed or f'"{kind}"' in allowed, (kind, allowed)



def test_layer_list_treats_a_blank_kind_as_no_filter(tmp_path):
    """#9572's rule at the READ door: blank is not a kind.

    Pre-fix a whitespace `kind` was truthy, so it filtered on
    `objectKind = "   "` and answered an empty COMPLETE page for a filter the
    caller never meant to apply — the same silence as the typo above.
    """
    with _graph(str(tmp_path / "g.db")), _rest_client() as client:
        client.post("/v1/objects", json={"name": "ACME", "objectKind": "goal"})
        r = client.get("/v1/objects", params={"kind": "   "})
        assert r.status_code == 200, r.text
        assert r.json()["count"] == 1, r.json()


# ── GET /v1/sources ────────────────────────────────────────────────────────

def test_sources_list_is_the_mcp_doors_own_population(tmp_path):
    """The list delegates to `list_knowledge(kind='source')` — the SAME arm the
    `tortoise_list_knowledge` MCP tool serves, so the doors cannot disagree about
    what a provenance Source is."""
    with _graph(str(tmp_path / "g.db")) as ha, _rest_client() as client:
        sdk = _sdk(ha)
        try:
            sdk._create_point("statement", "extracted", extractedFrom=(
                "https://example.test/doc-14592"))
            expected = sdk._list_knowledge(kind="source")
        finally:
            sdk.close()
        body = client.get("/v1/sources").json()
        assert body["sources"] == expected, body
        assert body["sources"][0]["url"] == "https://example.test/doc-14592"
        assert body["truncated"] is False


def test_source_by_id_resolves_a_url_keyed_source(tmp_path):
    """A provenance Source is keyed by `url` — it may carry NO `id` at all
    (#4649), so the url the LIST returns has to be an address."""
    url = "https://example.test/doc-14592-b"
    with _graph(str(tmp_path / "g.db")) as ha, _rest_client() as client:
        sdk = _sdk(ha)
        try:
            sdk._create_point("statement", "extracted", extractedFrom=url)
        finally:
            sdk.close()
        r = client.get(f"/v1/sources/{quote(url, safe='')}")
        assert r.status_code == 200, r.text
        assert r.json().get("url") == url, r.text
        assert client.get("/v1/sources/https%3A%2F%2Fnope.test%2Fx").status_code == 404


def test_source_by_id_resolves_a_hybrid_whose_id_differs_from_its_url(tmp_path):
    """#14593 review P2: the by-id layer gate graded the resolution BRANCH.

    ``_read_labelled_entity`` skipped an entry whose ``label`` — the BRANCH the
    union matched — was not the route's layer. A hybrid
    ``(:Object:Source {id:X, url:U})`` with ``X != U`` resolves ONCE, through
    ``Object`` (``_resolve_entity`` dedupes by identity value), so
    ``GET /v1/sources/{id:X}`` answered **404** for the very node
    ``GET /v1/sources/{url:U}`` answered **200**. Measured at `081de792`:

        GET /v1/sources/{url}  200  text WITHHELD
        GET /v1/sources/{id}   404  {"detail":"Source not found"}

    The match is now membership in the node's label SET, so both addresses answer
    the same node — and the payload stays graded, which is the half that must not
    be traded away for reachability.
    """
    hybrid_id = "hybrid-sources-by-id-14593"
    url = "https://example.test/hybrid-sources-by-id-14593"
    secret = "HYBRID SOURCE BODY THAT MUST STAY WITHHELD"
    with _graph(str(tmp_path / "g.db")) as ha, _rest_client() as client:
        sdk = _sdk(ha)
        try:
            sdk._get_proj().g._query(
                "CREATE (n:Object:Source {id:$i, url:$u, name:'HYBRID', "
                "text:$t, objectKind:'goal'})",
                params={"i": hybrid_id, "u": url, "t": secret},
                read_only=False)
        finally:
            sdk.close()

        # The {url} address resolved BEFORE the fix and must keep resolving…
        by_url = client.get(f"/v1/sources/{quote(url, safe='')}")
        assert by_url.status_code == 200, by_url.text
        # …and the {id} address now answers the SAME node instead of a 404.
        by_id = client.get(f"/v1/sources/{hybrid_id}")
        assert by_id.status_code == 200, by_id.text
        assert by_id.json().get("url") == url, by_id.text
        # Reachability did not buy the payload back: the `:Source` half is still
        # withheld on EITHER address, because the grading is by label set.
        assert "text" not in by_id.json(), by_id.text
        assert secret not in by_id.text, by_id.text
        assert secret not in by_url.text, by_url.text
        # The SAME node reached through its OTHER layer still answers.
        by_object = client.get(f"/v1/objects/{hybrid_id}")
        assert by_object.status_code == 200, by_object.text
        assert secret not in by_object.text, by_object.text


def test_source_payload_is_filtered_on_the_route(tmp_path):
    """#3998: the graph indexes a document's raw text — it is not the raw store.
    A route that handed it back would be a NEW disclosure path, so this pins the
    shared filter's presence rather than trusting it."""
    url = "https://example.test/filtered-14592"
    with _graph(str(tmp_path / "g.db")) as ha, _rest_client() as client:
        sdk = _sdk(ha)
        try:
            sdk._create_point("statement", "extracted", extractedFrom=url)
            # A WRITE with no door, and deliberately so: `_create_source` REFUSES a
            # caller-supplied `text` from `**props` (its blocklist names it), which
            # is exactly why this test plants one below the door — the route must
            # not hand back a payload the write door would not accept.
            sdk._get_proj().g._query(
                "MATCH (s:Source {url:$u}) SET s.text = $t",
                params={"u": url, "t": "RAW BODY THAT MUST NOT LEAK"},
                read_only=False)
        finally:
            sdk.close()
        body = client.get(f"/v1/sources/{quote(url, safe='')}").json()
        assert body.get("url") == url, body
        assert "text" not in body, body
        assert "RAW BODY THAT MUST NOT LEAK" not in repr(body), body


def test_the_MCP_entity_door_grades_the_label_SET_too(tmp_path):
    """#14593 review P2: the same hybrid leak, one DOOR away.

    ``TortoiseSDK._get_entity`` (the ``tortoise_get_entity`` MCP tool) tested the
    resolution BRANCH label for equality against ``"Source"``. A hybrid
    ``(:Object:Source)`` resolves through ``Object``, so the filter was skipped
    and the door published the stored map — ``text`` included — while
    ``GET /v1/objects/{id}`` withheld it after this PR's by-id fix. MEASURED at
    the pre-fix head: ``keys: ['id', 'name', 'objectKind', 'text', 'url']``.

    ⛔ This arm grades ``sdk._get_entity`` — the accessor behind
    ``tortoise_get_entity``. The tool's OTHER spelling, ``tortoise_get(id)`` with
    no ``type``, does NOT run this function (it runs
    ``mcp_server._get_auto_detect``, which gets its own arm in the test below), and
    ``TortoiseSDK.get_entity`` on an ARMED ``prefer``/``record`` deployment takes
    the record-served path, which grades no label set at all — a residual stated
    in ``hosted_api._layer_payload``'s docstring, not closed here. "Every door"
    would be the same over-claim this docstring exists to correct.
    """
    secret = "HYBRID BODY THAT MUST NOT REACH THE MCP ENTITY DOOR"
    hybrid_id = "hybrid-mcp-door-14593"
    with _graph(str(tmp_path / "g.db")) as ha:
        sdk = _sdk(ha)
        try:
            sdk._get_proj().g._query(
                "CREATE (n:Object:Source {id:$i, name:'HYBRID', url:$u, text:$t})",
                params={"i": hybrid_id, "u": "https://example.test/mcp-door-14593",
                        "t": secret}, read_only=False)
            got = sdk._get_entity(hybrid_id)
        finally:
            sdk.close()
    assert got, "the fixture did not resolve — this row would grade nothing"
    assert secret not in repr(got), "a hybrid's payload reached the MCP entity door"
    assert "text" not in got, got


def test_the_MCP_auto_detect_arm_grades_the_label_SET_too(tmp_path, monkeypatch):
    """⛔ The arm ITSELF, not the accessor it was confused with (#14593 review P2).

    The sibling test above grades ``sdk._get_entity``; ``tortoise_get(id)`` with no
    ``type`` does NOT run it — it runs ``mcp_server._get_auto_detect``, which
    applied no filter at all before this fix. So this arm drives that function
    directly, and BOTH directions it moved are pinned:

    * a hybrid ``(:Object:Source)`` — its ``text`` is withheld (the leak);
    * a plain ``:Source`` — its undeclared payload is withheld too, while the
      declared ``url``/``name`` still answer. That direction is the one the
      commit message first got wrong, and nothing asserted it.

    Without the fix this arm returns the stored map verbatim, so deleting the
    ``if not _publishable:`` block reddens it.
    """
    from tortoise import mcp_server

    secret = "AUTO-DETECT BODY THAT MUST NOT REACH tortoise_get"
    with _graph(str(tmp_path / "g.db")) as ha:
        sdk = _sdk(ha)
        try:
            proj = sdk._get_proj()
            proj.g._query(
                "CREATE (h:Object:Source {id:$h, name:'HYBRID', url:$u, text:$t}),"
                " (s:Source {id:$s, name:'PLAIN', url:$u, text:$t})",
                params={"h": "hybrid-autodetect-14593",
                        "s": "plain-autodetect-14593",
                        "u": "https://example.test/autodetect-14593", "t": secret},
                read_only=False)
            monkeypatch.setattr(mcp_server, "_get_org_sdk", lambda *a, **k: sdk)
            hybrid = mcp_server._get_auto_detect("hybrid-autodetect-14593")
            plain = mcp_server._get_auto_detect("plain-autodetect-14593")
        finally:
            sdk.close()
    assert hybrid and plain, "the fixtures did not resolve — this row would grade nothing"
    assert secret not in repr(hybrid), "a hybrid's payload reached tortoise_get(id)"
    assert "text" not in hybrid, hybrid
    assert secret not in repr(plain), "a plain :Source's payload reached tortoise_get(id)"
    assert "url" in plain and "name" in plain, (
        "the filter withheld a DECLARED field — a false block, not a fix", plain)


def test_a_hybrid_row_is_published_IDENTICALLY_on_every_door(tmp_path, monkeypatch):
    """#14659: the PARITY the doors owe each other, on a hybrid `(:Object:Source)`.

    #14659 was filed as a divergence — *"`GET /v1/objects/{id}` echoes a hybrid's
    `objectKind`; `tortoise_get_entity` withholds it"* — on the reading that
    `hosted_api._layer_payload` re-attached the layer kind with
    `LAYER_KIND_PROP`. **That reading was TRUE OF A REVISION and false of the
    tree it merged as**, so it is measured on both sides rather than assumed:
    `git show 9c42c8ded470` (`fix(14592): … the list, by-id and MCP doors
    published a hybrid :Source's denied payload`) adds exactly that echo in
    `_layer_payload` and `entity_reads`, and it survives only on unmerged
    #14621 refs, and ⛔ **that list is a COMMAND's answer, never a name typed
    here**: run `git for-each-ref --contains 9c42c8ded470` and read what it
    prints. Two lanes measuring this on two checkouts named disjoint ref sets,
    and the names rot as lanes are reaped — a typed name becomes an
    unfalsifiable claim, and a lane that cannot resolve it reads a live risk as
    retired. The reconciled squash that landed
    (`bbef0b8840d7`) carries none of it. ⛔ The `-S` check is stated PER FILE,
    because the two halves of that commit use DIFFERENT spellings and one
    command cannot see both: `hosted_api` re-attached via `_kind_prop`
    (`git log -S"_kind_prop" origin/main -- tortoise/hosted_api.py` is EMPTY),
    while `entity_reads` re-attached via `kind_name` — so
    `-S"_kind_prop"` over that file is VACUOUS, and `-S"kind_name"` is not a
    substitute either (it hits an unrelated `kind_namespace_is_approved`
    comment, `e952a6c6a6fe6`). The half that spelling defeats is proven
    POSITIVELY instead: `origin/main`'s `list_layer` returns
    `publishable_payload(dict(r[0]), …)` (`entity_reads.list_layer`) and
    `hosted_api._layer_payload` returns `publishable_payload(...)` — no
    re-attach arm exists in either. So this arm
    pins the state of MAIN, and a resurrected #14621 review branch SHOULD red it: that
    branch reintroduces the very divergence #14659 reports. What it removes is
    the possibility of a SILENT one, which is the only shape this defect class
    closes in (a divergence stays invisible until someone diffs two payloads by
    hand, which is how #14592/#14593 kept finding single-door leaks).

    ⛔ AND THE WITHHELD `objectKind` IS THE RULING, NOT A BUG — so this test asserts
    the absence deliberately, and its docstring is where the next reviewer finds
    out why. `objectKind` is **RETIRED** on the document surface
    (`docs/architecture/STORAGE-ARCHITECTURE.md` §Q3, the *document-fields* table:
    *"a document is not an Object"*, D10/ONTOLOGY v3.15 §4.4), enforced on the
    WRITE side by `_DOC_RETIRED_KEYS` (#5135 — a raw `update_entity` that forged it
    was closed) and on the READ side by `_SOURCE_NODE_PROP_NAMES`. This fixture
    seeds the shape with a raw write because no shipped door mints a two-label
    node, and `sdk.py` names it as undeclared data on the way out — the WARNING,
    quoted for THIS fixture rather than from memory: *"carries 2 undeclared
    property name(s) ['objectKind', 'text'] — WITHHELD from the read … Run
    `rebuild_all` to scrub them"*. Re-attaching the kind on one door re-opens a
    recorded decision; that is a reopen, not a fix (see
    `entity_reads.LAYER_KIND_PROP`'s docstring).

    Both DIRECTIONS are pinned, because a rule that redacts everything would pass
    the first half: a PLAIN `:Object` still answers its `objectKind`, so the
    withholding is the `:Source` half of the label set doing its job.
    """
    from tortoise import mcp_server, record_serve

    # ⛔ THIS ARM GRADES THE OFF MODE, so it PINS that mode rather than assuming it.
    # `sdk.get_entity` is one of the graded doors and it is also the entry point of
    # the armed `prefer`/`record` arm, which merges `servedFrom`/`fallbackReason`
    # into the payload. Declaring that arm an out-of-scope residual in prose does
    # not keep it out: `serve_mode()` reads the env directly, so on any box that
    # sets `TORTOISE_RECORD_SERVE=prefer` the by-value parity reds with "the doors
    # disagree … which is the #14659 defect shape" — a false red that blames the
    # exact defect class under review. Measured, not theorised. Same pattern as
    # `tests/test_read_routes_loop_responsiveness.py`.
    monkeypatch.delenv("TORTOISE_RECORD_SERVE", raising=False)
    assert record_serve.serve_mode() == record_serve.MODE_OFF, (
        "this arm grades the record-DISARMED doors; something re-armed the seam "
        f"after the pin ({record_serve.serve_mode()!r})")

    hybrid_id = "hybrid-door-parity-14659"
    secret = "HYBRID BODY THAT MUST NOT REACH ANY DOOR"
    with _graph(str(tmp_path / "g.db")) as ha, _rest_client() as client:
        created = client.post("/v1/objects", json={"name": "PLAIN-14659",
                                                    "objectKind": "goal"})
        assert created.status_code == 200, created.text
        plain_id = created.json()["id"]
        sdk = _sdk(ha)
        try:
            # No SDK door mints a two-label node (`_create_object` writes `:Object`
            # alone), which is the issue's own "below the write door" note.
            sdk._get_proj().g._query(
                "CREATE (n:Object:Source {id:$i, url:$u, name:'HYBRID', "
                "text:$t, objectKind:'goal'})",
                params={"i": hybrid_id, "u": "https://example.test/parity-14659",
                        "t": secret}, read_only=False)
            monkeypatch.setattr(mcp_server, "_get_org_sdk", lambda *a, **k: sdk)
            # ⛔ BOTH `sdk.get_entity` AND `sdk._get_entity`. The public `get_entity`
            # is the method `tortoise_get_entity` actually calls
            # (`mcp_server` -> `_get_org_sdk().get_entity`), and it routes through
            # `_get_entity_served`, a DIFFERENT function whose DEFAULT record-disarmed
            # arm is the one that reaches `_get_entity`. Pinning only the accessor
            # left the door #14659 NAMES ungraded: a key added in `_get_entity_served`'s
            # off arm would have left this parity pin green. The armed
            # `prefer`/`record` arm stays a DECLARED residual (`get_entity`'s own
            # docstring, and `_layer_payload`'s: the served row carries no label set to
            # grade and adds `servedFrom`/`fallbackReason`), so it is not pinned here —
            # it would red on a deployment mode the code declares out of scope.
            doors = {
                "sdk.get_entity (the method behind tortoise_get_entity, record disarmed)":
                    sdk.get_entity(hybrid_id),
                "sdk._get_entity (its cache accessor)":
                    sdk._get_entity(hybrid_id),
                "mcp_server._get_auto_detect (the tortoise_get(id) arm)":
                    mcp_server._get_auto_detect(hybrid_id),
            }
            plain_by_id = sdk._get_entity(plain_id)
        finally:
            sdk.close()
        for door, path in (("REST GET /v1/objects/{id}", "/v1/objects/{}"),
                           ("REST GET /v1/sources/{id}", "/v1/sources/{}")):
            r = client.get(path.format(hybrid_id))
            assert r.status_code == 200, r.text
            doors[door] = r.json()
        page = client.get("/v1/objects", params={"limit": 100}).json()
        rows = [o for o in page["objects"] if o.get("id") == hybrid_id]
        assert rows, f"the LIST door dropped the hybrid rather than redacting it: {page}"
        doors["REST GET /v1/objects (list row)"] = rows[0]
        # …and the OTHER half of the docstring's claim, which nothing else pins: the
        # `?kind=` filter still SELECTS the same redacted row rather than dropping
        # it. A change that filtered the PUBLISHED payload instead of the node would
        # drop hybrid rows from every kind-filtered page with this file still green.
        filtered = client.get("/v1/objects",
                              params={"kind": "goal", "limit": 100}).json()
        assert any(o.get("id") == hybrid_id for o in filtered["objects"]), (
            "the `?kind=` filter DROPPED the redacted hybrid instead of selecting "
            f"it — the row is redacted, never dropped: {filtered}")

    for door, payload in doors.items():
        assert payload, (
            f"{door} answered nothing — this arm would grade nothing for that door")
        assert "objectKind" not in payload, (
            f"{door} published the RETIRED `objectKind` for a hybrid — a document is "
            f"not an Object (D10/v3.15 §4.4), and the door that does this re-opens "
            f"#5135's retirement: {payload}")
        assert secret not in repr(payload), (
            f"{door} published the :Source half's body: {payload}")
    # The #14659 class itself: one node, N doors, ONE published payload — VALUES,
    # not just keys, because a key-set comparison leaves two doors free to publish
    # different values under the same names while this arm stays green.
    # ⛔ WHAT THIS LOOP BUYS IS **NOT** THE KIND, and saying otherwise invites a
    # maintainer to loosen the per-door `objectKind` assertion above on the belief
    # that this loop still holds it. The loop ABOVE runs PER DOOR and reds on a
    # single-door re-attach before this comparison is reached
    # (measured: re-attaching in `_get_entity`'s redacted arm fails with the
    # "published the RETIRED `objectKind`" message, not this one). This loop pins
    # everything the three assertions above do not NAME — a door publishing a
    # different `name`, or an extra key (measured: one added key in
    # `_layer_payload` reds here and nowhere else).
    reference_door = next(iter(doors))
    for door, payload in doors.items():
        assert payload == doors[reference_door], (
            f"the doors disagree about what a hybrid publishes — {door} vs "
            f"{reference_door}, which is the #14659 defect shape: {doors}")
    # …and the false-block direction: the rule redacts the `:Source` half, it does
    # not blanket-drop the layer's kind discriminator.
    assert plain_by_id.get("objectKind") == "goal", (
        "a PLAIN :Object lost its objectKind — that is a false block, not the "
        f"retirement: {plain_by_id}")


def test_the_belief_routes_provenance_chain_also_honours_the_source_rule(
        tmp_path):
    """#14593 review P1 (data disclosure, #3998): the SAME rule, a FOURTH door.

    ``/belief`` attaches ``sdk._provenance(id)`` verbatim, and that helper builds
    its ``delegation`` arm with ``properties(n)`` — the WHOLE node map — for
    whatever the author ``:Subject`` is connected to. A ``references`` edge to a
    ``:Source`` therefore handed the Source's raw ``text`` back inside an
    ordinary ``graphs:read`` response, on a route that never asked for a
    document body: the exact disclosure ``_layer_payload`` (by-id routes) and
    ``_endpoint_preview`` (relations) refuse, arriving by the one arm nobody
    filtered. Measured pre-fix through public doors only — the ``:Source`` and
    the edge were both created by the SDK — `provenance.delegation[0].props`
    carried ``"text": "SECRET-..."``.

    ⛔ The assertion is on the WHOLE response, not on one key: the rule is "a
    Source's raw payload never rides the route", so a future re-shape of the
    delegation arm must not re-open it by moving the payload somewhere else.
    """
    url = "https://example.test/belief-delegation-14593"
    secret = "RAW DOCUMENT BODY THAT MUST NOT RIDE THIS ROUTE"
    with _graph(str(tmp_path / "g.db")) as ha, _rest_client() as client:
        sdk = _sdk(ha)
        try:
            subj = sdk._create_subject("Reviewer", "person")
            # `_create_source`, not the `extractedFrom` auto-mint: it is the door
            # that takes the url explicitly, so the fixture states the address the
            # route is then asked to resolve. ⛔ #15735: the node's `id` is its
            # opaque canonical id; `url` is the LOOKUP property, and `create_edge`
            # resolves it through the Source/url branch.
            src = sdk._create_source(url, "web")
            assert src["url"] == url and src["id"] != url, src
            # Below the door on purpose: `_create_source` refuses a caller-supplied
            # `text`, and the route must not hand back what the write door would
            # not accept (same construction as the `/v1/sources` sibling above).
            sdk._get_proj().g._query(
                "MATCH (s:Source {url:$u}) SET s.text = $t",
                params={"u": url, "t": secret}, read_only=False)
            edge = sdk._create_edge("references", subj["id"], url)
            assert edge["created"] is True, (
                "the fixture could not write the edge it asserts on: "
                f"{edge}")
            point = sdk._create_point(
                "statement", "a claim with a documented author",
                authoredBy=subj["id"])
        finally:
            sdk.close()

        out = client.get(f"/v1/entities/{point['id']}/belief")
        assert out.status_code == 200, out.text
        body = out.json()
        # The fixture really did reach the delegation arm — otherwise this row
        # would pass while grading nothing (the non-vacuity half of the P1).
        delegation = body["evidence"]["provenance"]["delegation"]
        assert [d["node_type"] for d in delegation] == ["Source"], body
        assert delegation[0]["via"] == "references", body
        assert delegation[0]["props"].get("url") == url, body
        assert "text" not in delegation[0]["props"], body
        assert secret not in repr(body), body


def test_the_delegation_filter_grades_the_label_SET_not_just_the_first_label(
        tmp_path):
    """#14593 review P1: a hybrid neighbour is judged by ALL its labels.

    ``node_type`` is the neighbour's FIRST label. So ``(:Object:Source)``
    presented as ``node_type == "Object"`` — an allowed label — and the filter,
    keying on that single string, published the node's whole ``properties`` map
    with the ``:Source`` half included. MEASURED on this tree, through public
    doors only: a hybrid node carrying ``text`` returned it inside
    ``GET /v1/entities/{id}/belief``.

    ⛔ The hybrid is not a hand-written fixture shape: ``mcp_server.py``'s #4649
    blast-radius fix exists for ``(:Object:Source)``, #12914 and
    ``tool_registry.py`` (citing tortoise#13114) name ``(:Object:Source)`` /
    ``(:Subject:Source)`` / ``(:Object:Event)`` as shapes the supersede path
    meets, and ``relabel_legacy_documents`` leaves ``:Document:Source`` behind on
    an interrupted run. This arm creates the exact hybrid and asserts the payload
    nowhere reaches the response.
    """
    secret = "HYBRID OBJECT-SOURCE BODY THAT MUST NOT RIDE THIS ROUTE"
    hybrid_id = "hybrid-object-source-14593"
    with _graph(str(tmp_path / "g.db")) as ha, _rest_client() as client:
        sdk = _sdk(ha)
        try:
            subj = sdk._create_subject("Reviewer", "person")
            # `:Object` FIRST on purpose: that is what makes `labels(n)[0]` an
            # allowed label and reproduces the disclosure instead of pretending
            # the order does not matter.
            sdk._get_proj().g._query(
                "CREATE (n:Object:Source {id:$i, name:'HYBRID', url:$u, text:$t})",
                params={"i": hybrid_id, "u": "https://example.test/hybrid-14593",
                        "t": secret}, read_only=False)
            edge = sdk._create_edge("references", subj["id"], hybrid_id)
            assert edge["created"] is True, f"the fixture could not write the edge: {edge}"
            point = sdk._create_point(
                "statement", "a claim with a documented author",
                authoredBy=subj["id"])
        finally:
            sdk.close()

        out = client.get(f"/v1/entities/{point['id']}/belief")
        assert out.status_code == 200, out.text
        body = out.json()
        delegation = body["evidence"]["provenance"]["delegation"]
        # The fixture reached the arm, so this row grades something.
        assert [d["node_type"] for d in delegation] == ["Object"], body
        # …and the `:Source` half is still there to be seen, which is the point.
        assert set(delegation[0]["labels"]) == {"Object", "Source"}, delegation
        assert "text" not in delegation[0]["props"], delegation[0]["props"]
        assert secret not in repr(body), "a hybrid node's payload rode the route"


def test_the_delegation_filter_denies_by_default_not_by_one_spelling():
    """#14593 review P1 (the fix's OWN hole): the filter keyed on ONE spelling.

    ``_provenance`` fills ``node_type`` with ``labels(n)[0]``, and the engine does
    not guarantee the ORDER of ``labels()`` (Cypher manual, list functions:
    *"the order of returned labels is not guaranteed"*). Measured on this tree the
    two legacy shapes allocate in OPPOSITE directions: ``(:Document:Source)``
    returns ``['Source', 'Document']`` while ``(:Object:Source)`` returns
    ``['Object', 'Source']``. An equality test against ``"Source"`` therefore
    filters one and skips the other — the same node class, no code difference — so
    the guard was only as strong as the POSITION of the label it named.

    ⛔ The unit under test is the DECISION, so this pins it in both directions for
    the labels the fixture actually carries: the out-of-set ``Document`` and the
    never-heard-of ``Gadget`` are filtered, and the publishable ``Object``'s map is
    returned untouched — otherwise "deny by default" would quietly become "filter
    everything" and strip a legitimate neighbour's properties. The leaking
    ALLOW-LISTED spelling cannot be reproduced here (it needs a real allocation
    order, which a hand-built dict does not have); it is pinned end-to-end by
    ``test_the_delegation_filter_grades_the_label_SET_not_just_the_first_label``
    above.
    """
    from tortoise.hosted_api import _filter_delegation_payloads

    secret = "RAW DOC BODY THAT MUST NOT RIDE THIS ROUTE"
    url = "https://example.test/legacy-document-14593"
    provenance = {"delegation": [
        # the legacy multi-label shape: `labels(n)[0]` is `Document`, not `Source`
        {"via": "references", "node_type": "Document",
         "props": {"url": url, "id": url, "text": secret}},
        # a label the route has never heard of: deny-by-default must cover it
        {"via": "references", "node_type": "Gadget", "props": {"text": secret}},
        # ⛔ and the ABSENT arm: no `node_type` at all. `m6`, which denies every
        # KNOWN non-publishable spelling and lets a missing one through, passes
        # this test without this entry (measured) — so "deny by default" would
        # be pinned only for misspellings, never for absence.
        {"via": "references", "props": {"url": url, "text": secret}},
        # a publishable neighbour is returned AS STORED
        {"via": "dependsOn", "node_type": "Object",
         "props": {"name": "BETA", "objectKind": "goal"}},
    ]}
    out = _filter_delegation_payloads(provenance)
    assert [d.get("node_type") for d in out["delegation"]] == [
        "Document", "Gadget", None, "Object"], out
    assert out["delegation"][0]["props"] == {"url": url, "id": url}, out
    assert "text" not in out["delegation"][1]["props"], out
    assert out["delegation"][2]["props"] == {"url": url}, out
    assert out["delegation"][3]["props"] == {
        "name": "BETA", "objectKind": "goal"}, out
    assert secret not in repr(out), out
    # …and the input is not mutated in place: the route publishes what this
    # returns, so a caller holding the callee's dict must not lose the payload.
    assert provenance["delegation"][0]["props"]["text"] == secret


# ── the by-id layer routes' own label-SET rule (#14593 review P1) ──────────


def test_resolve_entity_carries_the_whole_label_set_additively(tmp_path):
    """``_resolve_entity`` now ships ``labels(n)``, and ``label`` keeps its
    BRANCH meaning — the additive contract every by-id disclosure rule reads.

    The branch answers ONE label (``MATCH (n:Object) … RETURN 'Object' AS
    label``), so it cannot answer "is this node also a ``:Source``?". Without the
    additive set, ``_layer_payload`` had nothing to grade but the branch and a
    hybrid rode the route (the end-to-end arms below). ``label`` is unchanged on
    purpose: every existing consumer (``_get_entity``, ``create_edge``'s
    resolution, the 13093/9836/4282 lanes) reads it as the branch that matched,
    so moving it would be a shape change rather than a fix.
    """
    hybrid_id = "hybrid-resolve-14593"
    with _graph(str(tmp_path / "g.db")) as ha:
        sdk = _sdk(ha)
        try:
            # `:Object` FIRST on purpose: that is the allocation order the review
            # measured the disclosure under (`labels(n)` order is not guaranteed
            # by the engine), so the branch answers `Object` while the node also
            # carries `Source`.
            sdk._get_proj().g._query(
                "CREATE (n:Object:Source {id:$i, name:'HYBRID', "
                "url:'https://example.test/hybrid-resolve-14593'})",
                params={"i": hybrid_id}, read_only=False)
            resolved = sdk._get_proj()._resolve_entity(hybrid_id)
        finally:
            sdk.close()
    assert [r["label"] for r in resolved] == ["Object"], resolved
    assert set(resolved[0]["labels"]) == {"Object", "Source"}, resolved[0]


@pytest.mark.parametrize("route_label,label", [
    ("objects", "Object"), ("subjects", "Subject")])
def test_by_id_route_filters_a_hybrid_that_carries_a_Source_half(
        tmp_path, route_label, label):
    """#14593 review P1: ``_layer_payload`` graded the RESOLUTION BRANCH label.

    ``_resolve_entity`` emits one entry per BRANCH, so a node carrying
    ``:Object`` (or ``:Subject``) **and** ``:Source`` answered
    ``label == "Object"`` — an allowed spelling — and this route published its
    whole stored map, ``text``/``content`` included, while
    ``GET /v1/sources/{url}`` withheld the same value. MEASURED pre-fix through
    the public routes: ``GET /v1/objects/{id}`` answered 200 with the body in it.

    ⛔ Reachability is the repo's own claim, not a contrived fixture:
    ``mcp_server.py``'s #4649 blast-radius case names ``(:Object:Source {id:X})``
    and ``tool_registry.py`` (citing #13114) names ``:Object:Source`` /
    ``:Subject:Source`` as shapes the supersede path meets. The hybrid is written
    below the doors on purpose — no public write creates it — which is the same
    construction the delegation hybrid one section up uses.
    """
    secret = (f"HYBRID {label.upper()} SOURCE BODY THAT MUST NOT RIDE THE "
              f"BY-ID ROUTE")
    hybrid_id = f"hybrid-by-id-{label.lower()}-14593"
    url = f"https://example.test/hybrid-by-id-{label.lower()}-14593"
    with _graph(str(tmp_path / "g.db")) as ha, _rest_client() as client:
        sdk = _sdk(ha)
        try:
            cypher = (f"CREATE (n:{label}:Source {{id:$i, name:'HYBRID', url:$u, "
                      f"text:$t, objectKind:'goal', subjectKind:'person'}})")
            sdk._get_proj().g._query(
                cypher, params={"i": hybrid_id, "u": url, "t": secret},
                read_only=False)
        finally:
            sdk.close()

        out = client.get(f"/v1/{route_label}/{hybrid_id}")
        assert out.status_code == 200, out.text
        body = out.json()
        # The route resolved THIS node and its non-Source half still reads back —
        # otherwise a 404/other-node answer would pass the disclosure assertion
        # vacuously (the non-vacuity half of the P1).
        assert body.get("id") == hybrid_id, body
        assert body.get("name") == "HYBRID", body
        assert body.get("url") == url, body
        assert "text" not in body, body
        assert secret not in out.text, out.text


@pytest.mark.parametrize("route_label,label", [
    ("objects", "Object"), ("subjects", "Subject")])
def test_layer_LIST_route_filters_a_hybrid_that_carries_a_Source_half(
        tmp_path, route_label, label):
    """#14593 review P1: the LIST routes published what the by-id routes withhold.

    ``GET /v1/objects`` / ``GET /v1/subjects`` page with
    ``MATCH (n:{label}) … RETURN properties(n)`` — which matches a hybrid
    ``(:Object:Source)`` / ``(:Subject:Source)`` because it carries ``{label}`` —
    and NOTHING in that pipeline graded the label set. The page query did not even
    return ``labels(n)``, so a row could not have been graded if someone had
    wanted to. MEASURED pre-fix: ``GET /v1/objects`` answered 200 with the
    hybrid's stored ``text`` in the row, while ``GET /v1/objects/{id}``
    (``_layer_payload``) withheld the same value — one read path guaranteeing what
    another does not, which is #3998's own argument.

    ⛔ The row is asserted PRESENT with its non-Source half, so the disclosure
    assertion cannot pass vacuously by the row being dropped from the page — the
    rule redacts, it does not hide the node from the layer it belongs to.
    """
    secret = f"HYBRID {label.upper()} BODY THAT MUST NOT RIDE THE LIST ROUTE"
    hybrid_id = f"hybrid-list-{label.lower()}-14593"
    url = f"https://example.test/hybrid-list-{label.lower()}-14593"
    with _graph(str(tmp_path / "g.db")) as ha, _rest_client() as client:
        sdk = _sdk(ha)
        try:
            sdk._get_proj().g._query(
                f"CREATE (n:{label}:Source {{id:$i, name:'HYBRID', url:$u, "
                f"text:$t, objectKind:'goal', subjectKind:'person'}})",
                params={"i": hybrid_id, "u": url, "t": secret},
                read_only=False)
        finally:
            sdk.close()

        out = client.get(f"/v1/{route_label}")
        assert out.status_code == 200, out.text
        rows = out.json()[route_label]
        row = next((r for r in rows if r.get("id") == hybrid_id), None)
        assert row is not None, rows
        # The layer still lists it, with its non-Source properties intact…
        assert row.get("name") == "HYBRID", row
        assert row.get("url") == url, row
        # …and the denied payload is on neither the row nor the wire.
        assert "text" not in row, row
        assert secret not in out.text, out.text


def test_belief_never_puts_a_hybrid_sources_body_in_entity_name(tmp_path):
    """#14593 review P1: ``/belief`` grades the same label SET as its siblings.

    The route publishes ``_layer_payload(resolved[0])`` as the ``entity`` block and
    coalesces ``name -> content -> url``. With the payload rule keyed on the
    BRANCH label, a ``(:Object:Source)`` that carries no ``name`` fell through to
    its ``content`` — a ``:Source``-only property ``filter_source_props`` drops
    everywhere else — so the raw body was published as ``entity.name``.
    MEASURED pre-fix: ``GET /v1/entities/{id}/belief`` answered 200 with the body
    in ``entity.name``, while ``GET /v1/sources/{url}`` withheld it.
    """
    hybrid_id = "hybrid-belief-14593"
    url = "https://example.test/hybrid-belief-14593"
    secret = "HYBRID BELIEF BODY THAT MUST NOT RIDE entity.name"
    with _graph(str(tmp_path / "g.db")) as ha, _rest_client() as client:
        sdk = _sdk(ha)
        try:
            # NO `name` on purpose — that is what makes the `content` coalesce
            # the live path, which is the leak this arm grades.
            sdk._get_proj().g._query(
                "CREATE (n:Object:Source {id:$i, url:$u, content:$c, "
                "objectKind:'goal'})",
                params={"i": hybrid_id, "u": url, "c": secret},
                read_only=False)
        finally:
            sdk.close()

        out = client.get(f"/v1/entities/{hybrid_id}/belief")
        assert out.status_code == 200, out.text
        body = out.json()
        # The node was really resolved (the fixture reached the arm)…
        assert body["entity"]["id"] == hybrid_id, body
        # …and the name fell through to the identity, not to the body.
        assert body["entity"]["name"] == url, body
        assert secret not in out.text, out.text


def test_belief_gates_PRESENCE_on_the_stored_map_not_the_redacted_one(tmp_path):
    """#14593 review P2: redaction ran BEFORE the presence gate, hiding a belief.

    ``entity = _layer_payload(resolved[0])`` was computed first and then used for
    ``ep_state``'s inputs. For a hybrid ``(:Point:Source)`` (and the
    ``:Object:Source`` / ``:Subject:Source`` shapes the review names),
    ``filter_source_props`` drops ``posterior_alpha``/``posterior_beta`` /
    ``confidence`` — they are not declared on a ``:Source`` — so the gate saw none
    of them and answered ``ep_state: "absent"`` + ``current: null`` +
    ``NO_PERSISTED_BELIEF`` over a node that HOLDS a measured posterior. That is
    this route's own forbidden class (an absence published as an answer), reached
    through the filter rather than through EP's Beta(1,1) coalesce.

    ⛔ Both halves are asserted: the belief is now REPORTED (non-vacuity — a
    handler that never gated at all would also fail the pre-fix arm), and the
    ``:Source`` half stays withheld, so the fix did not trade one disclosure for
    the opposite defect.
    """
    hybrid_id = "hybrid-belief-presence-14593"
    url = "https://example.test/hybrid-belief-presence-14593"
    secret = "HYBRID PRESENCE BODY THAT MUST STAY WITHHELD"
    with _graph(str(tmp_path / "g.db")) as ha, _rest_client() as client:
        sdk = _sdk(ha)
        try:
            # `:Point` FIRST: the branch that resolves is `Point`, which is
            # PUBLISHABLE, so pre-fix `_layer_payload` filtered this node only
            # because the *label-set* fix had already landed — and that filter is
            # exactly what erased the posterior before the gate looked.
            sdk._get_proj().g._query(
                "CREATE (n:Point:Source {id:$i, url:$u, content:$c})",
                params={"i": hybrid_id, "u": url, "c": secret},
                read_only=False)
            sdk._set_point_baseline(hybrid_id, 8.0, 2.0)
            sdk._get_proj().g._query(
                "MATCH (n:Point {id:$i}) SET n.posterior_alpha = 9.0, "
                "n.posterior_beta = 1.0, n.confidence = 0.9",
                params={"i": hybrid_id}, read_only=False)
        finally:
            sdk.close()

        out = client.get(f"/v1/entities/{hybrid_id}/belief")
        assert out.status_code == 200, out.text
        body = out.json()
        # The stored posterior is REPORTED rather than called absent…
        assert body["ep_state"] == "measured", body
        assert body["currentUnavailable"] is None, body
        assert body["current"]["mean"] == pytest.approx(0.9), body
        # …and the `content` did not become the published name.
        # ⚠️ Still not a wire-wide ``secret not in out.text`` HERE, because this
        # test's subject is the PRESENCE gate, not disclosure. (The disclosure
        # half of a hybrid ``:Point:Source`` used to be ungraded everywhere —
        # this comment claimed it was "the Point rule, by contract", and #15707
        # / 4C overruled exactly that: both arms of ``_provenance`` now route
        # through ``publishable_payload(props, labels)``, pinned by
        # ``test_the_CALLEE_point_arm_withholds_a_hybrid_sources_payload_too``.
        # A plain ``:Point``'s ``content`` is still its own published body; a
        # node that ALSO carries ``:Source`` denies every undeclared key.)
        assert body["entity"]["name"] == url, body


def test_layer_payload_grades_the_whole_label_set_not_the_branch_label():
    """The DECISION under the by-id routes, pinned in both directions.

    A rule that filtered everything would strip a legitimate layer's map (the
    over-block arm), and a rule keyed on the branch label would publish a hybrid
    (the leak arm). Both are asserted here, on hand-built entries, because the
    allocation ORDER that reproduced the leak end-to-end is not something a dict
    fixture has — the route arms above carry that half.
    """
    from tortoise.hosted_api import _layer_payload

    secret = "RAW BODY THAT MUST NOT RIDE THE BY-ID ROUTE"

    # (a) the hybrid: an ALLOWED branch label with a `:Source` half -> filtered
    hybrid = {"label": "Object", "labels": ["Object", "Source"],
              "properties": {"id": "o1", "name": "HYBRID", "url": "u",
                             "text": secret, "objectKind": "goal"}}
    out = _layer_payload(hybrid)
    assert "text" not in out, out
    assert out["name"] == "HYBRID" and out["id"] == "o1", out

    # (b) a lone `:Source` — filtered, exactly as before this change
    assert "text" not in _layer_payload(
        {"label": "Source", "labels": ["Source"],
         "properties": {"url": "u", "text": secret}})

    # (c) a pure layer is returned AS STORED, so "deny by default" has not
    # quietly become "filter everything"
    pure = {"label": "Object", "labels": ["Object"],
            "properties": {"name": "BETA", "objectKind": "goal",
                           "confidence": 0.9}}
    assert _layer_payload(pure) == pure["properties"]

    # (d) an entry carrying ONLY the branch label (an older callee, or a
    # hand-built chain) keeps the PREVIOUS behaviour rather than widening
    assert "text" not in _layer_payload(
        {"label": "Source", "properties": {"url": "u", "text": secret}})
    assert _layer_payload(
        {"label": "Object", "properties": {"name": "B"}}) == {"name": "B"}

    # …and the input is not mutated in place: the route publishes what this
    # returns, so a caller holding the resolved entry must not lose the payload.
    assert hybrid["properties"]["text"] == secret


# ── GET /v1/entities/{id}/relations ────────────────────────────────────────

def test_relations_reports_direction_predicate_and_other_endpoint(tmp_path):
    with _graph(str(tmp_path / "g.db")) as ha, _rest_client() as client:
        a = client.post("/v1/objects", json={"name": "ALPHA", "objectKind": "goal"}).json()
        b = client.post("/v1/objects", json={"name": "BETA", "objectKind": "goal"}).json()
        sdk = _sdk(ha)
        try:
            assert sdk._create_edge("dependsOn", a["id"], b["id"])
        finally:
            sdk.close()

        out = client.get(f"/v1/entities/{a['id']}/relations")
        assert out.status_code == 200, out.text
        rels = out.json()["relations"]
        assert len(rels) == 1, rels
        assert rels[0]["direction"] == "out", rels
        assert rels[0]["predicate"] == "dependsOn", rels
        assert rels[0]["other"] == {
            "id": b["id"], "label": "Object", "name": "BETA",
            "nameTruncated": False}, rels

        # The SAME edge, read from the other end, is the other DIRECTION — the
        # fact `navigation.entityProfile` cannot report (its per-hop query UNIONs
        # both orientations and keeps only the edge type).
        back = client.get(f"/v1/entities/{b['id']}/relations").json()["relations"]
        assert [r["direction"] for r in back] == ["in"], back
        assert back[0]["other"]["id"] == a["id"], back


def test_relations_bounds_and_marks_a_long_neighbour_body(tmp_path):
    """The `other.name` preview is BOUNDED, and the cut is MARKED (#14593 P2).

    MEASURED before the fix, on a real ASGI app: one `related` edge between two
    Points whose `content` was 4000 characters returned `other.name` at 4000
    characters with `truncated: false` — a `:Point` carries no `name`, so the
    blanket `coalesce(name, content, url)` landed on the body. With `limit` at
    `le=1000` that is a per-request size of `limit × largest neighbour body` on a
    brand-new public GET, and the function's own docstring gives fan-out
    amplification as its reason for not returning whole nodes.

    ⛔ The assertion is on the LENGTH AND THE FLAG, not on a prefix: a shortened
    value a caller cannot detect is the "absence read as an answer" class this PR
    removes elsewhere, so bounding without marking would trade one defect for
    another. The suite could not see any of it before — its only relation fixture
    used Object neighbours, whose `name` is short.
    """
    with _graph(str(tmp_path / "g.db")) as ha, _rest_client() as client:
        hub = client.post("/v1/points", json={
            "content": "the anchor", "kind": "statement"}).json()
        # DISTINCTIVE, not one repeated character: with "x" * 4000 the value
        # assertion below is satisfied by ANY 200 "x"s, so a mutant returning a
        # different slice stayed green (measured).
        long_body = "EDGE-OF-THE-BODY" + "y" * 4000
        far = client.post("/v1/points", json={
            "content": long_body, "kind": "statement"}).json()
        sdk = _sdk(ha)
        try:
            assert sdk._create_edge("related", hub["id"], far["id"])
        finally:
            sdk.close()

        r = client.get(f"/v1/entities/{hub['id']}/relations")
        assert r.status_code == 200, r.text
        rels = r.json()["relations"]
        assert len(rels) == 1, rels
        other = rels[0]["other"]
        assert other["id"] == far["id"], other
        # A Point is answered by its content, and the preview is capped.
        assert len(other["name"]) == 200, len(other["name"])
        assert other["name"] == long_body[:200], other["name"][:40]
        assert other["nameTruncated"] is True, other
        # The page itself was NOT truncated — the two are different facts, and a
        # route that conflated them would hide the cut behind the page flag.
        assert r.json()["truncated"] is False, r.json()["truncated"]


def test_relations_never_puts_a_Sources_payload_in_the_name_field(tmp_path):
    """A `:Source` neighbour is answered by its `url`, never by its `content`.

    The blanket `coalesce(m.name, m.content, m.url)` reached an UNDECLARED
    `content` on a `:Source` neighbour — the `#3998` class (a property no
    declaration covers, surfacing through a read path that never asked for it),
    on a route that has no business returning a source's stored text. This arm
    writes that property below the write door and asserts the payload appears
    NOWHERE in the response body (not just in `name`: a regression that moved it
    to another key would otherwise pass).
    """
    payload = "SK-SOURCE-PAYLOAD-DO-NOT-SERVE"
    url = "https://example.test/doc"
    with _graph(str(tmp_path / "g.db")) as ha, _rest_client() as client:
        hub = client.post("/v1/points", json={
            "content": "the anchor", "kind": "statement"}).json()
        sdk = _sdk(ha)
        try:
            src = sdk._create_source(url, "web")
            assert src["url"] == url and src["id"] != url, src
            # ⛔ `content`, deliberately — NOT `text`. This asserts the property
            # the blanket coalesce actually READ, and the distinction was
            # measured: `text` is filtered by `filter_source_props` and the old
            # query never looked at it, so a `text`-only fixture passes on the
            # BUGGY code (it did, on the first attempt at this arm — a vacuous
            # test is a false PASS, which is the class this PR is about).
            # `content` is neither declared on `:Source` nor read through the
            # filter, so it is a node property an out-of-band writer can leave
            # behind and the coalesce would hand straight back.
            sdk._get_proj().g._query(
                "MATCH (s:Source {url:$u}) SET s.content = $t, s.text = $t",
                params={"u": url, "t": payload}, read_only=False)
            assert sdk._create_edge("related", hub["id"], url)["created"] is True
        finally:
            sdk.close()

        r = client.get(f"/v1/entities/{hub['id']}/relations")
        assert r.status_code == 200, r.text
        assert payload not in r.text, "a Source's stored text rode the response"
        other = r.json()["relations"][0]["other"]
        assert other["label"] == "Source", other
        assert other["name"] == url, other


def test_relations_never_puts_a_hybrid_ROOTS_content_in_entity_name(tmp_path):
    """#14593 review P2: the ROOT preview graded the RESOLUTION BRANCH label.

    ``navigation._resolve_root`` filtered a root on ``label == "Source"`` — the
    branch it MATCHED (``RETURN 'Object' AS label``) — so a hybrid
    ``(:Object:Source)`` root resolved through ``Object``, skipped the ``#3998``
    filter, and ``_root_preview``'s ``name -> content -> url`` chain handed back
    the stored ``content`` as ``entity.name``. ``entity_reads._root_preview``
    justified itself by claiming the filter happened upstream; the claim was true
    of a plain ``:Source`` and false of exactly this shape.

    Fixed at BOTH ends, so either alone closes it: ``_resolve_root`` grades
    ``labels(n)``, and ``_root_preview`` grades the propagated set again before
    the coalesce.
    """
    hybrid_id = "hybrid-root-relations-14593"
    url = "https://example.test/hybrid-root-relations-14593"
    secret = "HYBRID ROOT BODY THAT MUST NOT BECOME A NAME"
    with _graph(str(tmp_path / "g.db")) as ha, _rest_client() as client:
        sdk = _sdk(ha)
        try:
            # NO `name` on purpose: that is what makes the `content` coalesce the
            # live path. `id` + `url` keep the root addressable and give the
            # preview a legitimate fallback to answer with instead.
            sdk._get_proj().g._query(
                "CREATE (n:Object:Source {id:$i, url:$u, content:$c, "
                "objectKind:'goal'})",
                params={"i": hybrid_id, "u": url, "c": secret},
                read_only=False)
            other = sdk._create_point("statement", "a neighbour")["id"]
            assert sdk._create_edge("related", hybrid_id, other)["created"] is True
        finally:
            sdk.close()

        r = client.get(f"/v1/entities/{hybrid_id}/relations")
        assert r.status_code == 200, r.text
        body = r.json()
        # The root really resolved (otherwise a 404/other-node answer would pass
        # the disclosure assertion vacuously)…
        assert body["entity"]["id"] == hybrid_id, body
        # …and its name fell through to the identity, never to the body.
        assert body["entity"]["name"] == url, body
        assert secret not in r.text, r.text


def test_relations_never_publishes_a_legacy_Documents_stored_body(tmp_path):
    """The `ELSE` arm must not reach `content` — a legacy `:Document` lives there.

    Review P2 (second round): the per-layer CASE closed the `:Source` arm but its
    `ELSE` kept the old blanket ``coalesce(m.name, m.content, m.url)``, so a bare
    ``(:Document {id})`` — pre-D10, or left behind by an interrupted
    ``relabel_legacy_documents`` — still answered ``other.name`` with its stored
    body. ``projection.entities`` names ``content`` as the retired document
    payload and ``migrate_kinds`` records that ``_upsert_document`` genuinely
    stored it, so this is the same disclosure class one label over — and the
    route's own docstring claimed the rule was "everything else by its name".

    ⛔ The fallback is `_endpoint_name`'s ELSE arm — a name if the node
    has one, else its identity (`url`, `id`, then `eventId`). Nothing legitimate
    is lost — `:Event` keeps its narrative in `session_narrative`, never on the
    node — and this fixture passes through `m.id` either way, so the arm's exact
    text is named here rather than restated (a restated copy went stale within
    one commit when `eventId` joined that arm).
    """
    secret = "PRE-D10 DOCUMENT BODY THAT MUST NOT RIDE THIS ROUTE"
    legacy_id = "doc-legacy-14593"
    with _graph(str(tmp_path / "g.db")) as ha, _rest_client() as client:
        hub = client.post("/v1/points", json={
            "content": "the anchor", "kind": "statement"}).json()
        sdk = _sdk(ha)
        try:
            # Below the door: no product writer produces this shape today, which is
            # exactly why a restored pre-D10 dump is the realistic source. The EDGE
            # is written here too — `_create_edge` resolves ids through the identity
            # table, which does not know a bare `:Document`, so a fixture that went
            # through it would fail on the fixture rather than on the route
            # (measured: `{'created': False}`).
            sdk._get_proj().g._query(
                "CREATE (d:Document {id:$i}) SET d.content = $t "
                "WITH d MATCH (a:Point {id:$a}) CREATE (a)-[:related]->(d)",
                params={"i": legacy_id, "t": secret, "a": hub["id"]},
                read_only=False)
        finally:
            sdk.close()

        r = client.get(f"/v1/entities/{hub['id']}/relations")
        assert r.status_code == 200, r.text
        assert secret not in r.text, "a legacy Document's body rode the response"
        other = r.json()["relations"][0]["other"]
        assert other["label"] == "Document", other
        # It falls back to the node's own IDENTITY, so the row is still usable.
        assert other["name"] == legacy_id, other


def test_relations_grades_the_neighbours_WHOLE_label_set(tmp_path):
    """#14641: a neighbour's preview may read only what its WHOLE label set allows.

    The neighbour half of `GET /v1/entities/{id}/relations` selected
    `other.name` in Cypher from ONE label (`WHEN m:Source … WHEN m:Point …`),
    so a `(:Point:Document)` neighbour took the `m:Point` arm and published its
    stored `content` (up to `_ENDPOINT_NAME_MAX` characters) as `other.name`
    while the ROOT half of the same response graded the label set through
    `publishable_payload` and withheld it. `labels(m)` was already selected into
    the row and simply never graded.

    One test, three neighbours of one hub, each written below the doors and
    linked by a real edge:
      * `(:Point:Document)` — the measured hole: neither label is a Source, so
        the `m:Source` arm cannot catch it; only the whole-set allow-list does;
      * `(:Point:Source)` — a Point hybrid whose Source half must win the
        selection (`url`, never `content`);
      * `(:Object:Source)` — the production shape the issue names.
    Assertions are on the WHOLE response plus the row that must stay usable, so
    the disclosure half cannot pass vacuously by the neighbour being dropped.
    """
    secrets = {
        "point_document": "HYBRID POINT-DOCUMENT BODY THAT MUST NOT RIDE",
        "point_source": "HYBRID POINT-SOURCE BODY THAT MUST NOT RIDE",
        "object_source": "HYBRID OBJECT-SOURCE BODY THAT MUST NOT RIDE",
    }
    point_document_id = "nbr-point-document-14641"
    point_source_id = "nbr-point-source-14641"
    object_source_id = "nbr-object-source-14641"
    point_source_url = "https://example.test/nbr-point-source-14641"
    object_source_url = "https://example.test/nbr-object-source-14641"
    with _graph(str(tmp_path / "g.db")) as ha, _rest_client() as client:
        hub = client.post("/v1/points", json={
            "content": "the anchor", "kind": "statement"}).json()
        sdk = _sdk(ha)
        try:
            g = sdk._get_proj().g
            g._query(
                "MATCH (a:Point {id:$a}) "
                "CREATE (a)-[:related]->(d:Point:Document {id:$i}) "
                "SET d.name = 'HYBRID NAME', d.content = $c",
                params={"a": hub["id"], "i": point_document_id,
                        "c": secrets["point_document"]},
                read_only=False)
            g._query(
                "MATCH (a:Point {id:$a}) "
                "CREATE (a)-[:related]->(s:Point:Source {id:$i, url:$u}) "
                "SET s.content = $c, s.text = $c",
                params={"a": hub["id"], "i": point_source_id,
                        "u": point_source_url, "c": secrets["point_source"]},
                read_only=False)
            g._query(
                "MATCH (a:Point {id:$a}) "
                "CREATE (a)-[:related]->(s:Object:Source {id:$i, url:$u}) "
                "SET s.content = $c, s.text = $c",
                params={"a": hub["id"], "i": object_source_id,
                        "u": object_source_url,
                        "c": secrets["object_source"]},
                read_only=False)
        finally:
            sdk.close()

        r = client.get(f"/v1/entities/{hub['id']}/relations")
        assert r.status_code == 200, r.text
        # The fixture reached the neighbour arm — all three rows are present
        # (a route that dropped them would otherwise pass the disclosure half).
        by_id = {rel["other"]["id"]: rel["other"]
                 for rel in r.json()["relations"]}
        assert set(by_id) == {point_document_id, point_source_id,
                              object_source_id}, by_id
        # No denied payload appears anywhere in the response body.
        for secret in secrets.values():
            assert secret not in r.text, r.text
        # …and each row is still USABLE: the non-denied name/identity answers.
        assert by_id[point_document_id]["name"] == "HYBRID NAME", \
            by_id[point_document_id]
        assert by_id[point_source_id]["name"] == point_source_url, \
            by_id[point_source_id]
        assert by_id[object_source_id]["name"] == object_source_url, \
            by_id[object_source_id]


def test_relations_bounds_the_ROOT_the_same_way_it_bounds_a_neighbour(tmp_path):
    """The root's `entity.name` is capped and flagged like a neighbour's (P3).

    The code said "the root's own name, on the same coalesce as a neighbour's"
    while the neighbour side had gained a cap and a flag the root did not have —
    so a client gating display on `nameTruncated` read the root's missing flag as
    "bounded" and got an unbounded value (measured: 4000 characters). What the two
    sides now SHARE is the cap and the flag; the coalesce is deliberately not
    shared (a neighbour is selected per layer, the root reads one known map), and
    an earlier revision of this docstring overstated that as "answer identically"
    — the same claim-wider-than-code defect one level down. The full body stays
    reachable at the entity's own route.
    """
    with _graph(str(tmp_path / "g.db")) as ha, _rest_client() as client:
        body_4000 = "ROOT-BODY-MARKER-" + ("y" * 4000)
        root = client.post("/v1/points", json={
            "content": body_4000, "kind": "statement"}).json()
        far = client.post("/v1/points", json={
            "content": "a neighbour", "kind": "statement"}).json()
        sdk = _sdk(ha)
        try:
            assert sdk._create_edge("related", root["id"], far["id"])
        finally:
            sdk.close()

        r = client.get(f"/v1/entities/{root['id']}/relations")
        assert r.status_code == 200, r.text
        entity = r.json()["entity"]
        assert len(entity["name"]) == 200, len(entity["name"])
        # ⛔ The VALUE, not just the length: on an all-identical body a mutant
        # that returns a different 200-character slice — or a "nicer"
        # ``[:199] + "…"`` — stays green on a length assertion alone (review P3,
        # the same gap the neighbour arm was tightened for one commit over).
        from tortoise.entity_reads import _ENDPOINT_NAME_MAX
        assert entity["name"] == body_4000[:_ENDPOINT_NAME_MAX], entity["name"][:40]
        assert entity["nameTruncated"] is True, entity
        # The neighbour side carries the SAME flag, which is the shared half.
        assert r.json()["relations"][0]["other"]["nameTruncated"] is False
        # ⛔ AND THE ROOT'S FALSE ARM: without this, `_root_preview` forced to
        # `nameTruncated: True` unconditionally stays green (measured) — every
        # root would claim truncation and no row would notice.
        short = client.get(f"/v1/entities/{far['id']}/relations")
        assert short.status_code == 200, short.text
        assert short.json()["entity"]["nameTruncated"] is False, short.json()["entity"]


def test_a_Session_ROOT_publishes_its_own_map_as_fully_as_a_neighbour(tmp_path):
    """#14593 review P2: the root graded a legacy ``:Session`` off a session map.

    ``navigation._ROOT_BRANCHES`` carries ``Session`` as "the one deliberate
    addition (a legacy root outside ``_CANONICAL_ENTITY_ID_PROPS``)", so
    ``entityProfile`` / ``tortoise_traverse`` / ``entity_relations`` all resolve
    through it. Grading the root with ``publishable_payload`` while ``Session`` was
    OUTSIDE ``PUBLISHABLE_PAYLOAD_LABELS`` answered ``{id, type}`` for a session
    root — measured, ``turn_count`` / ``harness`` / ``model`` / ``machine_id`` /
    ``created_at`` all dropped — while the SAME stored node, reached as a
    NEIGHBOUR under a different root on the same surface, came back whole, because
    the neighbour path (``_parse_node_with_identity``) filters ``:Source`` instead of
    allow-listing. ⛔ NOT "in the same response": ``visited`` seeds the CALLER's
    ``entity_id`` while ``_hop_query`` excludes by ``coalesce(id, url, eventId)``, so
    an id-keyed ``:Session`` root never re-enters its own response (a url-addressed
    ``:Source`` that also carries an ``id`` CAN — which is why the claim is scoped to
    the root this test grades rather than stated as a property of every root), and
    the asymmetry is therefore observed across two calls (cycle-2/cycle-3 review
    P3, measured by reverting and by a url-keyed cycle probe).

    The figures are not a payload and the session doors already serve them
    (``GET /v1/sessions`` / ``GET /v1/sessions/{id}`` return ``s.id,
    s.created_at, s.turn_count, …, s.harness, s.machine_id, s.model``), so the
    asymmetry was the defect, not the disclosure. ``activation_scorecard.FUNNEL_QUERY``
    returns those same three scalars (``s.id``, ``s.created_at``, ``s.turn_count``)
    alongside two counts — ⛔ NOT ``LIFETIME_MEMORY_QUERY``, whose ``RETURN`` is
    aggregates only (``min(s.created_at)``, ``count(DISTINCT s)``); a first cut of
    this docstring named that one and was wrong about it.

    ⛔ Both directions are pinned, because the cheap "fixes" are each one-sided:
    a rule that puts ``Session`` in the set must NOT publish a ``(:Session:Source)``
    hybrid (grading is a SET, and ``Source`` fails it), and it must NOT be a licence
    to publish an unknown label — the deny-by-default arm is asserted here too, so
    "add the label I was looking at" cannot quietly become "publish everything".

    ⛔ THE NEIGHBOUR ARM IS DRIVEN THROUGH THE GRAPH, not through a hand-built row
    (review finding against this test's first cut: a literal `[1, ["Session"], …]`
    never touches FalkorDB, so the docstring's "the SAME node as a NEIGHBOUR" was
    wider than what it measured, and the set comparison it ended on was already
    implied by the asserts above it). One `:Session` node, one edge, and the hop a
    real `entityProfile`/`tortoise_traverse` call runs — so the two arms are graded
    on the SAME stored node, and a future change that narrows either one reds here.
    """
    from tortoise.navigation import _hop_query, _parse_node_with_identity, _resolve_root
    from tortoise.projection.entities import label_set_publishable, publishable_payload
    from tortoise.sdk import TortoiseSDK

    session_id = "sess-root-14593"
    hybrid_id = "sess-hybrid-14593"
    anchor_id = "point-anchor-14593"
    secret = "SESSION-HYBRID-BODY-THAT-MUST-NOT-RIDE-THE-ROOT"
    client = TortoiseSDK(str(tmp_path / "session-root.db"))
    try:
        g = client._get_proj().g
        g._query(
            "CREATE (s:Session {id:$i}) SET s.turn_count=$n, s.harness=$h, "
            "s.model=$m, s.machine_id=$mc, s.created_at=$c",
            params={"i": session_id, "n": 7, "h": "pi",
                    "m": "deepseek-flash", "mc": "box-1",
                    "c": "2026-11-25T00:00:00Z"},
            read_only=False)
        # A real neighbour hop for the SAME session node: anchor -[:CONTAINS]-> it.
        g._query(
            "CREATE (p:Point {id:$p, content:'anchor'}) "
            "WITH p MATCH (s:Session {id:$i}) CREATE (p)-[:CONTAINS]->(s)",
            params={"p": anchor_id, "i": session_id},
            read_only=False)
        g._query(
            "CREATE (s:Session:Source {id:$i, url:$u}) SET s.turn_count=$n, "
            "s.text=$t",
            params={"i": hybrid_id, "u": "https://example.test/s-14593",
                    "n": 3, "t": secret},
            read_only=False)

        label, root, _key, labels = _resolve_root(g, session_id)
        assert label == "Session", label
        assert labels == ["Session"], labels
        # The map is the node's OWN — every stored field survives the root door.
        assert root["turn_count"] == 7, root
        assert root["harness"] == "pi", root
        assert root["model"] == "deepseek-flash", root
        assert root["machine_id"] == "box-1", root
        assert root["created_at"] == "2026-11-25T00:00:00Z", root
        assert root["id"] == session_id, root
        assert root["type"] == "Session", root

        # …and the SAME stored node, reached as a NEIGHBOUR of the anchor by the
        # hop a real read runs, carries exactly those fields. This is the parity
        # the PR is about: before the fix the root answered a strictly smaller map
        # than the neighbour did for one node.
        rows = g.query(
            _hop_query("Point", "id"),
            params={"eid": anchor_id, "visited": [anchor_id]}).result_set
        neighbours = [_parse_node_with_identity(row[0])[0] for row in rows]
        session_neighbours = [n for n in neighbours if n["id"] == session_id]
        assert session_neighbours, (
            f"the anchor's hop did not return the session: "
            f"{[n.get('id') for n in neighbours]}")
        neighbour = session_neighbours[0]
        assert neighbour["type"] == "Session", neighbour
        for field in ("turn_count", "harness", "model", "machine_id",
                      "created_at"):
            assert neighbour[field] == root[field], (field, root, neighbour)
        # ⛔ Same KEYS on the same node, both arms — the defect was a key GAP.
        assert set(neighbour) - {"_relationship", "_idx"} <= set(root), (
            sorted(set(neighbour) - set(root)), sorted(root))

        # ⛔ The hybrid arm: a `:Session:Source` root withholds its body, because
        # the rule grades the whole SET and `Source` is not in it.
        h_label, h_root, _h_key, h_labels = _resolve_root(g, hybrid_id)
        # The union may answer EITHER branch (the ":Session:Source" allocation
        # order is the engine's, not ours) — which is exactly why the grading is on
        # the SET and not on `label`.
        assert h_label in {"Session", "Source"}, h_label
        assert set(h_labels) == {"Session", "Source"}, h_labels
        assert "text" not in h_root, h_root
        assert secret not in repr(h_root), h_root

        # ⛔ The deny-by-default arm is untouched: a label the set has never heard
        # of still gets the filtered map, not the whole one.
        assert label_set_publishable(["Gadget"]) is False
        assert publishable_payload(
            {"id": "g-1", "text": secret}, ["Gadget"]) == {"id": "g-1"}
    finally:
        client.close()


def test_relations_identifies_an_Event_neighbour_by_its_eventId(tmp_path):
    """⛔ review P3: the `m.eventId` identity fallback had NO pin.

    An `:Event` neighbour carries no `id` — its identity key is `eventId` — so the
    endpoint-name expression falls back through it. Measured: reverting the ELSE
    arm to `coalesce(m.name, m.url, m.id)` left the whole suite green, i.e. an
    Event neighbour would answer `name: None` with nothing noticing. The body
    (`content`) must not substitute for the identity either — that is the #3998
    direction the fallback order itself encodes.
    """
    with _graph(str(tmp_path / "g.db")) as ha, _rest_client() as client:
        root = client.post("/v1/objects", json={
            "name": "HOST", "objectKind": "goal"}).json()
        sdk = _sdk(ha)
        try:
            sdk._get_proj().g._query(
                "MATCH (n:Object {id:$id}) "
                "CREATE (e:Event {eventId:$eid, content:$body}) "
                "CREATE (n)-[:related]->(e)",
                params={"id": root["id"], "eid": "evt-14592-identity",
                        "body": "EVENT-CONTENT-BODY-MUST-NOT-BE-THE-NAME"},
                read_only=False)
        finally:
            sdk.close()
        r = client.get(f"/v1/entities/{root['id']}/relations")
        assert r.status_code == 200, r.text
        other = r.json()["relations"][0]["other"]
        assert other["label"] == "Event", other
        assert other["id"] == "evt-14592-identity", other
        assert other["name"] == "evt-14592-identity", other
        assert "EVENT-CONTENT-BODY-MUST-NOT-BE-THE-NAME" not in r.text, r.text


def test_relations_pages_and_offset_actually_advances(tmp_path):
    """`offset` must MOVE, and the page must be BOUNDED by the caller's limit.

    ⚠️ This is the regression test for a measured store behaviour, not a formality.
    With the window written flat after `UNION ALL` — ``… UNION ALL … ORDER BY …
    SKIP $skip LIMIT $limit`` — the deployed engine (FalkorDB graph module 42006)
    SILENTLY DROPS both clauses: `SKIP 0/1/2/3` each returned the SAME first rows,
    so `offset` was inert and the store returned the node's entire edge set on
    every request (`rows[:limit]` was the only bound). The single-branch form is
    unaffected, which is why the list routes were fine and this one was not. The
    fix is the `CALL { … }` wrapper in `entity_reads.entity_relations`.
    """
    with _graph(str(tmp_path / "g.db")) as ha, _rest_client() as client:
        hub = client.post("/v1/objects", json={
            "name": "HUB", "objectKind": "goal"}).json()
        spokes = [client.post("/v1/objects", json={
            "name": f"S{i}", "objectKind": "goal"}).json() for i in range(4)]
        sdk = _sdk(ha)
        try:
            for sp in spokes:
                assert sdk._create_edge("related", hub["id"], sp["id"])
        finally:
            sdk.close()

        seen: list[str] = []
        offsets = (0, 1, 2, 3, 4)
        sizes = []
        for offset in offsets:
            body = client.get(f"/v1/entities/{hub['id']}/relations",
                              params={"limit": 1, "offset": offset}).json()
            sizes.append(body["count"])
            seen.extend(r["other"]["name"] for r in body["relations"])
            # ⛔ #8447's OTHER half, pinned here: a `limit+1` probe is a LOWER
            # BOUND, never a total. Deleting `exact=False` at the call site (so
            # the probe's `candidates` is published as `total_available`) left
            # this whole file green and reported `total_available: 2` for a
            # 4-edge population — so the marker's own rule needs its own row.
            if body["truncated"]:
                assert "total_available" not in body, body
        # The bound is the CALLER's: one row per request.
        assert sizes == [1, 1, 1, 1, 0], sizes
        # …and the window MOVED: five offsets walked all four spokes, no repeats.
        assert seen == ["S0", "S1", "S2", "S3"], seen
        # A page that holds everything says so.
        whole = client.get(f"/v1/entities/{hub['id']}/relations",
                           params={"limit": 10}).json()
        assert whole["count"] == 4 and whole["truncated"] is False, whole


def test_relations_reports_a_self_loop_once(tmp_path):
    """A self-edge matches BOTH orientations, so the naive UNION returns the SAME
    edge twice and `count` double-counts it (measured: `['out', 'in']`, both with
    `other.id == self`). `create_edge` has no self-edge guard, so this is
    reachable through a public writer."""
    with _graph(str(tmp_path / "g.db")) as ha, _rest_client() as client:
        a = client.post("/v1/objects", json={
            "name": "SELF", "objectKind": "goal"}).json()
        sdk = _sdk(ha)
        try:
            assert sdk._create_edge("related", a["id"], a["id"])
        finally:
            sdk.close()
        body = client.get(f"/v1/entities/{a['id']}/relations").json()
        assert body["count"] == 1, body
        assert [r["direction"] for r in body["relations"]] == ["out"], body


def test_relations_reports_which_pack_declared_the_predicate(tmp_path):
    """`declaredBy` is THREE-valued: a pack-declared verb names its packs, a
    verb absent from the registry is `[]` — and a registry that could not be read is `null`,
    never an empty list claiming nothing declares it."""
    with _graph(str(tmp_path / "g.db")) as ha, _rest_client() as client:
        a = client.post("/v1/objects", json={"name": "ALPHA", "objectKind": "dev:bug"}).json()
        b = client.post("/v1/objects", json={"name": "BETA", "objectKind": "dev:incident"}).json()
        sdk = _sdk(ha)
        try:
            # A DOMAIN verb rides the operator path as the Layer-3 label
            # (ONTOLOGY §8 / #7852) — it is `causes`, declared by the dev pack.
            sdk.link_entities("IMPL", a["id"], b["id"], label="causes")
            url = "https://example.test/incident-report"
            sdk._create_source(url, "web")
            sdk._create_edge("references", a["id"], url)
        finally:
            sdk.close()
        body = client.get(f"/v1/entities/{a['id']}/relations").json()
        by_pred = {r["predicate"]: r for r in body["relations"]}
        assert by_pred["causes"]["declaredBy"] == ["dev"], by_pred
        assert by_pred["causes"]["mechanism"] == "IMPL", by_pred
        assert by_pred["references"]["declaredBy"] == [], by_pred
        assert body["declarationsReadable"] is True, body


def test_relations_reports_an_unreadable_registry_as_null_never_empty(
        tmp_path, monkeypatch):
    """The THIRD value is the point of `declaredBy`, and it needs its own test.

    Every other assertion in this file drives the two READABLE arms, so a mutant
    that collapses the third value into ``[]``
    (``list((declared or {}).get(...))``) leaves the whole suite green. That is a
    false claim, not a formatting preference: ``[]`` asserts *"no installed pack
    declares this predicate"* about a vocabulary the read could not see.

    ``declared_relation_packs`` returns ``None`` when the pack rows cannot be read
    (it returns ``{}`` only for a readable registry that declares nothing), so
    patching it to ``None`` drives exactly the state the route must not flatten.
    """
    with _graph(str(tmp_path / "g.db")) as ha, _rest_client() as client:
        a = client.post("/v1/objects", json={"name": "ALPHA", "objectKind": "goal"}).json()
        b = client.post("/v1/objects", json={"name": "BETA", "objectKind": "goal"}).json()
        sdk = _sdk(ha)
        try:
            sdk._create_edge("related", a["id"], b["id"])
        finally:
            sdk.close()

        # `entity_relations` imports the function INSIDE the call, so patching the
        # module attribute is what the read actually resolves.
        import tortoise.pack_registry as pack_registry

        monkeypatch.setattr(pack_registry, "declared_relation_packs", lambda: None)

        body = client.get(f"/v1/entities/{a['id']}/relations").json()
        assert body["relations"], body  # the row is still served
        assert body["declarationsReadable"] is False, body
        # `None`, never `[]`: an unasked registry is not a positive finding.
        assert [r["declaredBy"] for r in body["relations"]] == [None], body


def test_relations_is_layer_agnostic_and_404s_on_an_unknown_entity(tmp_path):
    with _graph(str(tmp_path / "g.db")) as ha, _rest_client() as client:
        a = client.post("/v1/objects", json={"name": "ALPHA", "objectKind": "goal"}).json()
        s = client.post("/v1/subjects", json={"name": "Daniel", "subjectKind": "person"}).json()
        sdk = _sdk(ha)
        try:
            sdk._create_edge("holdsRole", s["id"], a["id"])
        finally:
            sdk.close()
        body = client.get(f"/v1/entities/{s['id']}/relations").json()
        assert body["entity"]["label"] == "Subject", body
        assert [r["other"]["label"] for r in body["relations"]] == ["Object"], body
        assert client.get("/v1/entities/nope/relations").status_code == 404


# ── GET /v1/entities/{id}/belief ───────────────────────────────────────────

def _plant_confidence_event(sdk, point_id: str, *, confidence: float,
                            alpha: float, beta: float) -> int:
    """Write a real `ConfidenceChanged` row through the store's own writer.

    The EP emitter only journals when an event log is configured
    (`emit=self._emit_event if self._event_log_path else None`), so a test graph
    has no producer to drive; this uses the store's own append, which is exactly
    the shape the emitter commits (`id`, `confidence`, `posterior_alpha`,
    `posterior_beta`).
    """
    from tortoise import event_store

    proj = sdk._get_proj()
    seq = event_store.next_seq(proj)
    ok = event_store.append_event(
        proj, seq, "ConfidenceChanged",
        {"id": point_id, "confidence": confidence,
         "posterior_alpha": alpha, "posterior_beta": beta},
        f"ev-14592-{point_id}-{seq}")
    assert ok is True, "the fixture could not write the event it asserts on"
    return seq


def test_belief_returns_the_current_posterior_and_the_last_write(tmp_path):
    with _graph(str(tmp_path / "g.db")) as ha, _rest_client() as client:
        p = client.post("/v1/points", json={
            "content": "a measured claim", "kind": "statement"}).json()
        sdk = _sdk(ha)
        try:
            sdk._set_point_baseline(p["id"], 8.0, 2.0)
            seq = _plant_confidence_event(
                sdk, p["id"], confidence=0.8, alpha=8.0, beta=2.0)
        finally:
            sdk.close()

        r = client.get(f"/v1/entities/{p['id']}/belief")
        assert r.status_code == 200, r.text
        body = r.json()
        # EP α/β, not a substituted score: mean = α/(α+β) = 0.8.
        assert body["current"]["alpha"] == 8.0, body
        assert body["current"]["beta"] == 2.0, body
        assert body["current"]["mean"] == pytest.approx(0.8), body
        # ⛔ `ep_state` rides every belief answer (#11702): a baseline-stamped
        # prior is `baseline`, never silently reported as a measurement.
        assert body["ep_state"] == "baseline", body
        assert body["lastBeliefWrite"]["seq"] == seq, body
        # The named reason is for a null write ONLY: when the store DOES hold the
        # row, there is nothing unavailable to explain.
        assert body["lastBeliefWriteUnavailable"] is None, body
        assert body["lastBeliefWrite"]["committed"] == {
            "confidence": 0.8, "posteriorAlpha": 8.0, "posteriorBeta": 2.0,
        }, body
        # The window is PUBLISHED, not hidden: a null last write means "not in
        # this window", never "it never changed".
        assert body["lastBeliefWriteScan"]["eventType"] == "ConfidenceChanged"
        # ⛔ The window is its SIZE, and says so — a key named `eventsScanned`
        # reported 1000 on a graph holding one row (#14593 review).
        assert body["lastBeliefWriteScan"]["windowRows"] >= 1
        assert "eventsScanned" not in body["lastBeliefWriteScan"], body
        # …and it is the CONSTANT, not a count: `>= 1` cannot tell a count from a
        # limit, so pin the identity. Both arms assert it because this one can
        # SKIP under load with INCONCLUSIVE [#5049], and a skip is not a pass.
        from tortoise.event_store import LATEST_FOR_NODE_SCAN
        assert body["lastBeliefWriteScan"]["windowRows"] == LATEST_FOR_NODE_SCAN, body
        # Provenance is recorded for Points, and said so.
        assert body["evidence"]["provenanceRecordedFor"] == "Point"
        assert body["evidence"]["provenance"]["point"]["id"] == p["id"], body


def test_belief_does_not_let_a_null_last_write_read_as_never_moved(tmp_path, monkeypatch):
    """#14593 review P1: a null ``lastBeliefWrite`` must not speak for the store.

    MEASURED: the GRAPH event store receives the types its emitter ADMITS —
    ``sdk._GRAPH_EVENT_TYPES``, plus ``PointRevised`` when the change feed is on
    (every product ``append_event`` call site is ``sdk._emit_event``'s gated
    arm) — and ``ConfidenceChanged`` is in neither arm, so ``latest_for_node(..., "ConfidenceChanged", …)`` cannot return a
    row on a real graph, and the field was null while the docstring promised
    "when it last moved… from the store's own record rather than inferred".
    A client reading that null concludes the belief never moved, which is false:
    the change is durable in the event JOURNAL. The route now publishes a named
    reason beside the null — the same shape it already uses for
    ``NO_PERSISTED_BELIEF`` — so absence reads as "this store cannot record it",
    not as a measurement.

    ⛔ This test is RED before the fix (the key does not exist, so the subscript
    raises), and it asserts the emitter's OWN gate rather than a hardcoded
    list — the day ``ConfidenceChanged`` joins that set, the reason must vanish
    on its own, and the sibling test above already pins the populated case.
    """
    from tortoise.sdk import _GRAPH_EVENT_TYPES

    with _graph(str(tmp_path / "g.db")) as ha, _rest_client() as client:
        sdk = _sdk(ha)
        try:
            pid = sdk._create_point("statement", "a measured claim")["id"]
            sdk._set_point_baseline(pid, 8.0, 2.0)
        finally:
            sdk.close()
        r = client.get(f"/v1/entities/{pid}/belief")
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["lastBeliefWrite"] is None, body
        if "ConfidenceChanged" in _GRAPH_EVENT_TYPES:  # pragma: no cover
            # The emitter started recording it: the query is now answerable and
            # there must be no reason to publish.
            assert body["lastBeliefWriteUnavailable"] is None, body
            return
        reason = body["lastBeliefWriteUnavailable"]
        assert reason["error_code"] == (
            "BELIEF_CHANGES_NOT_IN_GRAPH_EVENT_STORE"), body
        # It NAMES what the store does record, so the answer is diagnosable, and
        # it points at where the change really is instead of asserting absence.
        assert "ConfidenceChanged" not in reason["recordedEventTypes"], body
        assert "CommitmentSupportMoved" in reason["recordedEventTypes"], body
        # ⛔ The enumeration must MIRROR the emitter's gate, not one arm of it:
        # `sdk._emit_event` also stores `PointRevised` when the #2353 change feed
        # is on, and a client rules types OUT from this list. Both directions are
        # graded, because `sorted(_GRAPH_EVENT_TYPES)` satisfies the two
        # assertions above (measured: the pre-fix return passes them) — which is
        # exactly how the under-publishing answer shipped.
        from tortoise.hosted_api import _graph_event_types

        monkeypatch.setenv("TORTOISE_CHANGE_FEED", "1")
        assert "PointRevised" in _graph_event_types()
        monkeypatch.delenv("TORTOISE_CHANGE_FEED", raising=False)
        assert "PointRevised" not in _graph_event_types()
        assert "journal" in reason["message"], body
        # The scan block is published here too, and its window is a LIMIT, never
        # a count (review P2) — pinned in THIS arm because under load the
        # populated-case sibling can SKIP with INCONCLUSIVE [#5049], and a
        # skip is not a pass: the contract must be observed somewhere that runs.
        from tortoise.event_store import LATEST_FOR_NODE_SCAN
        assert body["lastBeliefWriteScan"]["windowRows"] == LATEST_FOR_NODE_SCAN, body
        assert "eventsScanned" not in body["lastBeliefWriteScan"], body
        assert "windowKind" not in body["lastBeliefWriteScan"], body


def _plant_malformed_event(sdk, seq: int) -> None:
    """Write a `ConfidenceChanged` row whose `payload` is NOT JSON.

    `append_event` serialises its payload (`json.dumps`), so the one shape that
    makes `latest_for_node`'s parse arm matter cannot be produced through it; a
    store written by an older/other producer can carry it, which is the row the
    docstring's "SKIPPED, not fatal" promise is about.
    """
    proj = sdk._get_proj()
    proj.g._query(
        "CREATE (e:GraphEvent {seq:$seq, ts:'2026-01-01T00:00:00+00:00', "
        "type:'ConfidenceChanged', event_id:$eid, payload:$payload})",
        params={"seq": int(seq), "eid": f"ev-14592-malformed-{seq}",
                "payload": "not json"},
        read_only=False,
    )


def test_belief_reports_the_NEWEST_write_not_the_oldest(tmp_path):
    """#14593 review F1 (P2): the `ORDER BY e.seq DESC` had no row that could red.

    ``latest_for_node``'s central promise is "the NEWEST matching event, ordered by
    the store's own total order". Before this row, NO belief test planted a SECOND
    ``ConfidenceChanged`` for the SAME node — the ones that planted any planted exactly
    one each, and most planted none — so ``DESC`` and ``ASC`` answered identically
    wherever the ordering was reached, and the ordering SURVIVED its own revert.
    Measured: flipping to ``ASC`` left all 15 pre-existing belief rows green, while the
    flipped build reports the OLDEST committed write as ``lastBeliefWrite`` (a silently
    wrong answer on a brand-new read surface, which is exactly the class this PR exists
    to close). ⛔ Stated as a population claim, not a census: three earlier cuts tried
    to give the exact split ("every row planted exactly ONE", then "fourteen", then
    "twelve") and each count was wrong, because a row that plants NO event never
    reaches the ordering at all — the point is that the population which COULD have
    discriminated never did, and that is what this fixture changes.

    ⛔ Two writes, SAME node id, different seqs, and the assert names the NEWER
    one — the fixture is what makes the ordering load-bearing. Asserting only that
    *a* write comes back is the shape that stayed green.

    ⛔ ONE assertion, deliberately: a second `seq != older` line was cut in review
    because `seq == newer` plus the fixture guard `newer > older` already IMPLY it, so
    it could never be the line that reds — while its comment claimed it was the line
    that caught an ASC scan (review P3, agent-infra#3442's dead-weight rule). ⛔ The
    precise mechanism is implication, not unreachability: the line does execute,
    whenever the two assertions above it pass; it simply cannot FAIL.
    """
    with _graph(str(tmp_path / "g.db")) as ha, _rest_client() as client:
        p = client.post("/v1/points", json={
            "content": "a claim that is measured twice",
            "kind": "statement"}).json()
        sdk = _sdk(ha)
        try:
            sdk._set_point_baseline(p["id"], 8.0, 2.0)
            older = _plant_confidence_event(
                sdk, p["id"], confidence=0.2, alpha=2.0, beta=8.0)
            newer = _plant_confidence_event(
                sdk, p["id"], confidence=0.9, alpha=9.0, beta=1.0)
        finally:
            sdk.close()
        assert newer > older, (
            f"the fixture's second write has to be NEWER ({older=} {newer=})")

        r = client.get(f"/v1/entities/{p['id']}/belief")
        assert r.status_code == 200, r.text
        body = r.json()
        # The NEWER row, by the store's own order — and this is the whole finding:
        # revert the ordering and this line reports the OLDER seq instead.
        assert body["lastBeliefWrite"]["seq"] == newer, body["lastBeliefWrite"]
        # The committed figures ride the SAME row as the seq — a route that took
        # the seq from one write and the numbers from another would pass a
        # seq-only assertion. ⛔ An `!= older` line sat here and was removed: with
        # `seq == newer` and the fixture guard `newer > older` above it, it is
        # implied, so it can never be the line that reds — it detected nothing while
        # its comment claimed an ASC scan would be caught by it.
        assert body["lastBeliefWrite"]["committed"] == {
            "confidence": 0.9, "posteriorAlpha": 9.0, "posteriorBeta": 1.0,
        }, body


def test_belief_matches_the_parsed_id_and_skips_a_malformed_payload(tmp_path):
    """`latest_for_node`'s TWO hardening promises, each pinned by its own row.

    1. The id is matched on the PARSED payload, never by substring: a NEWER row
       whose id merely CONTAINS this node's id (`<id>-shadow`) must not be
       reported as this node's transition.
    2. A row whose payload will not parse is SKIPPED, not fatal: one bad write
       must not hide every later one (nor 500 the read).

    Both rows are planted NEWER than the real one, so each promise is the only
    thing standing between the assertion and the wrong answer — a substring
    match selects the shadow row, and an unguarded `json.loads` raises on the
    malformed one.
    """
    from tortoise import event_store

    with _graph(str(tmp_path / "g.db")) as ha, _rest_client() as client:
        p = client.post("/v1/points", json={
            "content": "a measured claim with shadowing neighbours",
            "kind": "statement"}).json()
        sdk = _sdk(ha)
        try:
            sdk._set_point_baseline(p["id"], 8.0, 2.0)
            seq = _plant_confidence_event(
                sdk, p["id"], confidence=0.8, alpha=8.0, beta=2.0)
            proj = sdk._get_proj()
            # Promise 1: the id IS A PREFIX of this newer row's id.
            shadow_seq = event_store.next_seq(proj)
            assert event_store.append_event(
                proj, shadow_seq, "ConfidenceChanged",
                {"id": f"{p['id']}-shadow", "confidence": 0.2,
                 "posterior_alpha": 2.0, "posterior_beta": 8.0},
                f"ev-14592-shadow-{shadow_seq}") is True
            # Promise 2: an unparseable payload, newer still.
            _plant_malformed_event(sdk, event_store.next_seq(proj))
        finally:
            sdk.close()

        r = client.get(f"/v1/entities/{p['id']}/belief")
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["lastBeliefWrite"]["seq"] == seq, body
        assert body["lastBeliefWrite"]["committed"] == {
            "confidence": 0.8, "posteriorAlpha": 8.0, "posteriorBeta": 2.0,
        }, body
        # The shadow row would have published the OTHER node's transition.
        assert body["current"]["alpha"] == 8.0, body
        assert body["current"]["beta"] == 2.0, body


def test_belief_refuses_an_uncalibrated_graph_rather_than_substituting_a_number(tmp_path):
    """A topology-only figure reported as EP is the silent-uncalibrated class
    #7478 targets, so the read REFUSES (409) and names the remedy.

    ⚠️ The fixture has to give the node a PERSISTED belief WITHOUT a prior: the
    gate now asks the node first, so a node carrying no belief at all answers
    `current: null` (200) and never reaches EP — there is nothing to refuse. The
    case that still refuses is exactly the one the gate exists for: a node whose
    belief the graph cannot attribute to any prior. `posterior_alpha/beta` alone
    (no `baseline_set`) is that shape — measured: `check_confidence` raises
    `CalibrationError: 1 uncalibrated evidence points`.
    """
    with _graph(str(tmp_path / "g.db")) as ha, _rest_client() as client:
        p = client.post("/v1/points", json={
            "content": "an unmeasured claim", "kind": "statement"}).json()
        sdk = _sdk(ha)
        try:
            # A raw property WRITE has no SDK door (nothing sets a posterior
            # without a prior), so it states its arm: `read_only=False`.
            sdk._get_proj().g._query(
                "MATCH (n:Point {id:$id}) "
                "SET n.posterior_alpha = 8.0, n.posterior_beta = 2.0",
                params={"id": p["id"]}, read_only=False)
        finally:
            sdk.close()
        r = client.get(f"/v1/entities/{p['id']}/belief")
        assert r.status_code == 409, r.text
        detail = r.json()["detail"]
        assert detail["error_code"] == "EP_UNCALIBRATED", detail
        assert detail["remedy"], detail


def test_belief_does_not_run_ep_for_a_node_with_no_belief(tmp_path):
    """Asking EP for a node with no belief would WRITE (the lazy-consistency
    dream) to produce a number the handler then discards.

    Pinned on the OBSERVABLE consequence rather than on call order: an
    uncalibrated graph answers `200 current: null` for such a node, which is
    reachable only if `check_confidence` was never asked (it raises
    `CalibrationError` on that same graph — see the test above).
    """
    with _graph(str(tmp_path / "g.db")), _rest_client() as client:
        p = client.post("/v1/points", json={
            "content": "no belief at all", "kind": "statement"}).json()
        r = client.get(f"/v1/entities/{p['id']}/belief")
        assert r.status_code == 200, r.text
        assert r.json()["current"] is None, r.text


def test_belief_never_puts_a_sources_body_in_entity_name(tmp_path):
    """#14593 review P1 (data disclosure, #3998): the FIFTH door, and the cheap one.

    `get_entity_belief` read `resolved[0]["properties"]` RAW — `_layer_payload`,
    which every by-id route applies, was skipped — and then coalesced
    `name -> content -> url`. `content` is NOT in `_SOURCE_NODE_PROP_NAMES`, so
    `filter_source_props` drops it everywhere else; here it was published as
    `entity.name`. Measured: the body answered as the name on `/belief` while
    `/v1/sources/{id}` withheld the same value.

    ⛔ Reachability is not contrived: the session-capture producer writes
    `:Source {url: "session:<id>"}`, a SLASH-FREE identity, so this route's single
    `{entity_id}` segment addresses it (a normal url-keyed Source cannot be
    reached here — its `/` breaks the segment, which the module documents).
    """
    url = "session:rev-14593-capture"
    secret = "SESSION CAPTURE BODY THAT MUST NOT BE A NAME"
    with _graph(str(tmp_path / "g.db")) as ha, _rest_client() as client:
        sdk = _sdk(ha)
        try:
            # ⛔ #15735: the id is the opaque canonical `src_…`; the url is the
            # LOOKUP property, and it is what the `/v1/entities/{id}` segment
            # below addresses (the route resolves by url).
            created = sdk._create_source(url, "web")
            assert created["url"] == url and created["id"] != url, created
            sdk._get_proj().g._query(
                "MATCH (s:Source {url:$u}) SET s.content = $c",
                params={"u": url, "c": secret}, read_only=False)
        finally:
            sdk.close()

        out = client.get(f"/v1/entities/{url}/belief")
        assert out.status_code == 200, out.text
        body = out.json()
        assert body["entity"]["label"] == "Source", body
        assert body["entity"]["name"] == url, body
        assert secret not in out.text, out.text
        # The sibling door withheld it before this fix and must keep doing so.
        assert secret not in client.get(f"/v1/sources/{url}").text


def test_belief_404s_on_an_unknown_entity(tmp_path):
    """A 404 for an absent entity, with a POSITIVE CONTROL in the same test: a
    404 alone was satisfiable on the pre-change tree, where the route did not
    exist (review finding)."""
    with _graph(str(tmp_path / "g.db")) as ha, _rest_client() as client:
        p = client.post("/v1/points", json={
            "content": "a measured claim", "kind": "statement"}).json()
        sdk = _sdk(ha)
        try:
            sdk._set_point_baseline(p["id"], 8.0, 2.0)
        finally:
            sdk.close()
        assert client.get("/v1/entities/nope/belief").status_code == 404
        assert client.get(f"/v1/entities/{p['id']}/belief").status_code == 200


def test_belief_reports_a_node_with_no_persisted_belief_as_null(tmp_path):
    """A node EP has never consumed must NOT come back as a plausible Beta(1,1).

    Review finding P1: `ep._read_node` coalesces absent params to `(1.0, 1.0)`, so
    an Object (and a Subject) answered 200 with
    `{mean: 0.5, alpha: 1.0, beta: 1.0, effective_n: 2.0}` — a perfectly shaped
    posterior over NO evidence, which is the substituted-number class #7478
    targets one level below the graph-level calibration 409. The route now asks the
    NODE whether a belief exists, and says why when it does not.
    """
    with _graph(str(tmp_path / "g.db")) as ha, _rest_client() as client:
        obj = client.post("/v1/objects", json={
            "name": "UNMEASURED", "objectKind": "goal"}).json()
        sdk = _sdk(ha)
        try:
            # Keep the GRAPH calibrated so this test isolates the per-node rule
            # from the graph-level 409 (a separate test pins that one).
            other = sdk._create_point("statement", "a measured claim")["id"]
            sdk._set_point_baseline(other, 8.0, 2.0)
        finally:
            sdk.close()
        r = client.get(f"/v1/entities/{obj['id']}/belief")
        body = r.json()
        assert r.status_code == 200, r.text
        assert body["current"] is None, body
        assert body["currentUnavailable"]["error_code"] == "NO_PERSISTED_BELIEF", body
        # It NAMES the labels that can carry one, so the answer is diagnosable.
        assert "Object" in body["currentUnavailable"]["beliefCarriedBy"], body
        # …and the state vocabulary says the same thing in #11702's own word.
        assert body["ep_state"] == "absent", body


def test_belief_distinguishes_a_declared_prior_from_a_measurement(tmp_path):
    """⛔ P2 (review cycle 4): a DECLARED PRIOR must not answer as a measurement.

    The handler used to decide "is there a belief?" from its own key tuple, and
    `ep_alpha`/`ep_beta`/`baseline_set` are exactly what `set_point_baseline`
    stamps — so a prior with no evidence consumed published as `current` with
    `currentUnavailable: null`, and a declared **Beta(1,1)** reproduced
    byte-for-byte the `{mean: 0.5, alpha: 1.0, beta: 1.0, effective_n: 2.0}`
    payload the absent arm above removes as fabricated. Nothing in the response
    told the two apart.

    #11702 is the recorded rule — a *measured* 0.5 and an *absent/declared* 0.5
    "must never be" the same answer — and #3415 is the second: a prior-only
    baseline's variance is the WIDTH OF THE DECLARED PRIOR, not a measured
    contention. So the route publishes `ep_state` beside `current`, and this
    test pins BOTH arms against each other on the same graph.
    """
    with _graph(str(tmp_path / "g.db")) as ha, _rest_client() as client:
        declared = client.post("/v1/points", json={
            "content": "a prior with no evidence",
            "kind": "statement"}).json()
        measured = client.post("/v1/points", json={
            "content": "a claim EP actually measured",
            "kind": "statement"}).json()
        sdk = _sdk(ha)
        try:
            # Declared Beta(1,1) — the shape whose payload is indistinguishable
            # from the fabricated one if the state is not published.
            sdk._set_point_baseline(declared["id"], 1.0, 1.0)
            sdk._set_point_baseline(measured["id"], 8.0, 2.0)
            # A posterior written beside the prior is what EP's own
            # `_flush_cache` commits, so `posterior_alpha` present is the
            # measured arm (#3276's predicate) — no EP pass needed to pin it.
            sdk._get_proj().g._query(
                "MATCH (n:Point {id:$id}) SET n.posterior_alpha = 9.0, "
                "n.posterior_beta = 1.0, n.confidence = 0.9",
                params={"id": measured["id"]}, read_only=False)
        finally:
            sdk.close()

        d = client.get(f"/v1/entities/{declared['id']}/belief").json()
        m = client.get(f"/v1/entities/{measured['id']}/belief").json()

        # ⛔ The declared prior is REPORTED (it is a real stored belief) …
        assert d["ep_state"] == "baseline", d
        assert d["current"]["alpha"] == 1.0 and d["current"]["beta"] == 1.0, d
        # …and the measured claim is distinguishable from it by the same word.
        assert m["ep_state"] == "measured", m
        assert m["current"]["mean"] == pytest.approx(0.9), m
        # The two facts a client needs are in the payload, not implied:
        assert d["ep_state"] != m["ep_state"], (d, m)


def test_belief_does_not_report_a_terminal_claims_decayed_posterior_as_measured(tmp_path):
    """⛔ P2 (review cycle 5): a terminalising write's decayed Beta(1,1) is a
    STORED VALUE, not a measurement — #2490's rule, applied through the one fold.

    `_retract_point` runs `live.decay_clause`, which stamps the claim with
    `VACUITY_BELIEF` (`confidence=0.5, posterior_alpha=1.0, posterior_beta=1.0`).
    Those columns satisfy `ep_measured_cypher`, so a route that published
    `ep_state` WITHOUT the terminal fold answered `measured` — with
    `{mean: 0.5, alpha: 1.0, beta: 1.0, effective_n: 2.0}`, byte-identical to the
    fabricated payload the absent arm removes, under the one word that claims an
    EP pass produced it. Measured before the fold: the stored row read
    `('retracted', 0.5, 1.0, 1.0, True)` and the route said `measured`.

    The fold is `search_engine.ep_state_resolve` — the ONE place #2490's gate is
    applied (`why.py`, the rankers and `annotate_ep_batch` all call it), fed by
    `live.is_terminal_status`, which is also what those callers use.
    """
    with _graph(str(tmp_path / "g.db")) as ha, _rest_client() as client:
        p = client.post("/v1/points", json={
            "content": "a claim that will be retracted",
            "kind": "statement"}).json()
        sdk = _sdk(ha)
        try:
            sdk._set_point_baseline(p["id"], 8.0, 2.0)
            before = client.get(f"/v1/entities/{p['id']}/belief").json()
            assert before["ep_state"] == "baseline", before
            sdk._retract_point(p["id"])
        finally:
            sdk.close()

        body = client.get(f"/v1/entities/{p['id']}/belief").json()
        # The POSTERIOR case: the claim is ended, its stored belief is the
        # decayed vacuity — `measured` would name an EP pass that never made it.
        assert body["ep_state"] == "baseline", body
        # The numbers themselves are still the stored ones (not invented, not
        # nulled): the state is what stops them reading as a measurement.
        assert body["current"]["alpha"] == 1.0, body
        assert body["current"]["beta"] == 1.0, body


def test_belief_folds_the_POSITION_axis_into_the_terminal_state(tmp_path):
    """⛔ review P2: the terminal fold passed the STATUS axis only.

    `live.is_terminal_status` is total over three axes (status, the legacy
    `outdated` flag, and the position axis `isClosed`/`pipelineSlot`, #13034), and
    its own docstring says a caller that fetched those properties must pass them.
    `_resolve_entity` returns `properties(n)`, so they ARE in hand here. Measured
    before this arm: an Object with `isClosed=true` (and, separately,
    `pipelineSlot='terminal'`) and a stored posterior answered
    `ep_state: "measured"` — an ended claim reported as a measurement, the same
    fail-open one axis over from the retracted-Point case above.
    """
    with _graph(str(tmp_path / "g.db")) as ha, _rest_client() as client:
        closed = client.post("/v1/objects", json={
            "name": "CLOSED", "objectKind": "goal"}).json()
        staged = client.post("/v1/objects", json={
            "name": "STAGED", "objectKind": "goal"}).json()
        sdk = _sdk(ha)
        try:
            sdk._get_proj().g._query(
                "MATCH (n:Object {id:$id}) SET n.posterior_alpha = 7.0, "
                "n.posterior_beta = 3.0",
                params={"id": closed["id"]}, read_only=False)
            sdk._get_proj().g._query(
                "MATCH (n:Object {id:$id}) SET n.posterior_alpha = 7.0, "
                "n.posterior_beta = 3.0",
                params={"id": staged["id"]}, read_only=False)
            sdk._get_proj().g._query(
                "MATCH (n:Object {id:$id}) SET n.isClosed = true",
                params={"id": closed["id"]}, read_only=False)
            sdk._get_proj().g._query(
                "MATCH (n:Object {id:$id}) SET n.pipelineSlot = 'terminal'",
                params={"id": staged["id"]}, read_only=False)
        finally:
            sdk.close()
        for entity in (closed, staged):
            body = client.get(f"/v1/entities/{entity['id']}/belief").json()
            assert body["ep_state"] == "baseline", (entity["name"], body)


def test_the_belief_route_documents_both_readings_of_baseline():
    """⛔ P3 (review): `ep_state: "baseline"` has TWO readings on this route.

    `baseline` is not only a DECLARED PRIOR (a `set_point_baseline` stamp whose
    variance is the prior's own width, #3415): `ep_state_resolve`'s #2490 fold
    also downgrades a TERMINAL claim's DECAYED posterior to `baseline` — exactly
    what `test_belief_does_not_report_a_terminal_claims_decayed_posterior_as_measured`
    above proves (a retracted Point answers `baseline` carrying
    `alpha=beta=1.0`), and `current` then carries the decay, not a prior. The
    route-level comment is the only place a
    client of THIS field is told what the word means, and it stated only the
    prior reading — so a client applying it takes a decayed vacuity for a
    declared prior, the error the surrounding prose exists to prevent.
    `docs/product/mcp-sdk-surface.md` already states both readings; this pin
    keeps the route's copy on the same contract instead of letting a future edit
    drop the second arm again.
    """
    from pathlib import Path

    source = (Path(__file__).resolve().parent.parent
              / "tortoise" / "hosted_api.py").read_text(encoding="utf-8")
    marker = '"ep_state": belief_state,'
    at = source.index(marker)
    prose = source[source.rindex("# ⛔ `measured`", 0, at):at]
    assert "DECLARED" in prose and "PRIOR" in prose, prose
    assert "TERMINAL" in prose and "DECAYED" in prose, (
        "the `ep_state` comment states only the declared-prior reading of "
        "`baseline` — the #2490 terminal fold publishes a DECAYED posterior "
        "under the same word (see "
        "test_belief_does_not_report_a_terminal_claims_decayed_posterior_as_"
        "measured), so the route must say both")


def test_relations_keeps_an_inbound_neighbour_that_carries_no_identity(tmp_path):
    """⛔ P3 (review cycle 4): the self-loop guard must not drop identity-less
    neighbours.

    The reverse branch excluded the self-loop with a COALESCED comparison
    (`coalesce(m.id, m.eventId, m.url) <> coalesce(n.id, n.eventId, n.url)`).
    For a neighbour carrying none of those properties both sides are NULL and
    `NULL <> NULL` is NULL, so the WHERE dropped the row — every INBOUND edge
    from an identity-less node silently vanished, which is the “read as
    isolated” defect this read exists to avoid (`#6976`). `id(m) <> id(n)` is
    total, so the self-loop is still excluded exactly once and no neighbour is
    lost for lacking a name.
    """
    with _graph(str(tmp_path / "g.db")) as ha, _rest_client() as client:
        a = client.post("/v1/objects", json={
            "name": "GAMMA", "objectKind": "goal"}).json()
        sdk = _sdk(ha)
        try:
            # No public door mints a node without an identity property, which is
            # why the shape is written directly (and stated, not hidden).
            sdk._get_proj().g._query(
                "MATCH (n:Object {id:$id}) "
                "CREATE (anon:Object {name:'NO-IDENTITY'})-[:addresses]->(n)",
                params={"id": a["id"]}, read_only=False)
            # A self-loop in the SAME graph proves the guard still fires once.
            assert sdk._create_edge("related", a["id"], a["id"])
        finally:
            sdk.close()
        body = client.get(f"/v1/entities/{a['id']}/relations").json()
        inbound = [r for r in body["relations"] if r["direction"] == "in"]
        assert len(inbound) == 1, body
        assert inbound[0]["predicate"] == "addresses", inbound
        # Honest about what it could not name: the id is null, not invented.
        assert inbound[0]["other"]["id"] is None, inbound
        assert inbound[0]["other"]["name"] == "NO-IDENTITY", inbound
        # The self-loop is still reported exactly once, as outgoing.
        loops = [r for r in body["relations"]
                 if r["predicate"] == "related"]
        assert [r["direction"] for r in loops] == ["out"], loops


# ── the two readers that carry a three-valued / family-specific answer ──────

def test_declared_relation_packs_reports_an_unreadable_row_set_as_none(monkeypatch):
    """`None` must mean "could not be asked", never "nothing is declared".

    `entity_relations` renders `declarationsReadable: false` + `declaredBy: null`
    off this, so a `{}` here would publish "no installed pack is named" as a
    positive finding about a vocabulary the registry could not answer for. There
    is no route-level way to reach it (a working registry always answers), so the
    reader is pinned directly — the alternative was an untested claim.

    ⚠️ `monkeypatch`, never a hand-rolled save/restore: `domain_loader` calls
    `_get_registry` as a bare module global, so an over-clever restore that drops
    the attribute breaks EVERY later test in the session (measured: nine
    `NameError: name '_get_registry' is not defined` in `tests/test_event_store.py`
    from exactly that).
    """
    import tortoise.domain_loader as dl
    from tortoise import pack_registry

    class _Reg:
        def __init__(self, rows):
            self._rows = rows

        def list_relations(self):
            return self._rows

    def _answer(rows):
        monkeypatch.setattr(dl, "_get_registry", lambda: rows_factory(rows))

    def rows_factory(rows):
        return rows if rows is None else _Reg(rows)

    # (a) rows returned, NOT ONE readable -> None (the fail-closed direction)
    _answer([1, None, {"pack": "venture"}, {"predicate": "   "}])
    assert pack_registry.declared_relation_packs() is None
    # (b) one usable row among garbage -> that row's attribution survives
    _answer(["junk", {"pack": "venture", "predicate": "causes"}])
    assert pack_registry.declared_relation_packs() == {"causes": ("venture",)}
    # (c) an EMPTY row set is a real answer: no pack declares anything.
    _answer([])
    assert pack_registry.declared_relation_packs() == {}
    # (d) declared but no pack named -> the predicate keeps a key with (),
    #     so "declared, unattributed" is distinguishable from "absent".
    _answer([{"predicate": "causes"}])
    assert pack_registry.declared_relation_packs() == {"causes": ()}
    # (e) no registry at all -> None
    _answer(None)
    assert pack_registry.declared_relation_packs() is None


def test_layer_lists_call_the_layers_own_terminal_vocabulary(monkeypatch):
    """`list_layer` must ASK for the layer's own terminal family, per layer.

    `live._terminal_excluded`'s default is the Point family ANDed with the legacy
    `outdated` flag, and its docstring says the entity read surfaces "must pass
    `commit_ops.OBJECT_TERMINAL_STATUSES` … and `include_outdated_flag=False`".
    The two families are identical SETS today — which is exactly why a revert is
    invisible in behaviour, and why the seam has to be graded where it is USED.

    ⛔ This test grades the CALL SITE, not the helper. The first version of it
    called `_layer_terminal_predicate` directly, so replacing `list_layer`'s
    `conditions = [_layer_terminal_predicate(label)]` with the pre-fix
    `conditions = [_terminal_excluded("n.status")]` left the whole suite green
    (measured). The spy below reds on exactly that mutant.
    """
    from tortoise import entity_reads
    from tortoise.commit_ops import (
        OBJECT_TERMINAL_STATUSES,
        SUBJECT_TERMINAL_STATUSES,
    )
    from tortoise.live import _terminal_excluded

    # Shape first: the helper answers each layer's own family, without the
    # Point-only `outdated` conjunct.
    obj = entity_reads._layer_terminal_predicate("Object")
    subj = entity_reads._layer_terminal_predicate("Subject")
    assert obj != _terminal_excluded("n.status"), obj
    assert "n.outdated" not in obj and "n.outdated" not in subj
    assert obj == _terminal_excluded(
        "n.status", OBJECT_TERMINAL_STATUSES, include_outdated_flag=False)
    assert subj == _terminal_excluded(
        "n.status", SUBJECT_TERMINAL_STATUSES, include_outdated_flag=False)

    # …and the CALL SITE goes through it, for the label it was handed.
    calls: list[str] = []
    real = entity_reads._layer_terminal_predicate

    def _spy(label):
        calls.append(label)
        return real(label)

    monkeypatch.setattr(entity_reads, "_layer_terminal_predicate", _spy)

    class _Graph:
        def __init__(self):
            self.queries: list[str] = []

        def ro_query(self, cypher, params=None):
            self.queries.append(cypher)
            # The COUNT answers one row; the page answers none (the assertions are
            # about the WHERE, so the rows are irrelevant and must be dict-shaped
            # or the `dict(r[0])` projection would be what fails).
            result = [[0]] if "count(n)" in cypher else []

            class _R:
                def __init__(self):
                    self.result_set = result

            return _R()

    class _Proj:
        def __init__(self):
            self.g = _Graph()

    proj = _Proj()
    for label in ("Object", "Subject"):
        entity_reads.list_layer(proj, label, limit=5)
    assert calls == ["Object", "Subject"], calls
    # The predicate it produced is the one that reached the WHERE — not the
    # Point default.
    for query in proj.g.queries:
        assert "n.outdated" not in query, query


@pytest.mark.parametrize("label", ["Object", "Subject"])
def test_layer_list_pages_over_a_TOTAL_order_at_the_call_site(label):
    """#5346: the offset walk is only safe if the PAGE statement orders totally.

    ⛔ MEASURED GAP (review at ``f775e1a990ef``): deleting ``, id(n)`` from the page
    statement left the ENTIRE file green — 40 passed. Two reasons, both measured:
    the same-name fixture asserts NAMES (two ``SAME`` rows are one string, so a
    repeated row and a dropped row look identical), and this engine happened to
    break equal-name ties the same way on every per-page re-query, so even an
    id-based assertion on that fixture would not have reddened.

    So the order is graded where it is WRITTEN — on the emitted statement — the
    way `test_layer_lists_call_the_layers_own_terminal_vocabulary` grades the
    terminal predicate. `id(n)` rather than `n.id` is the point: entity ids are
    not unique across labels (the module states it), so only the node id makes
    ``(name, id(n))`` total.
    """
    from tortoise import entity_reads

    class _Graph:
        def __init__(self):
            self.queries: list[str] = []

        def ro_query(self, cypher, params=None):
            self.queries.append(cypher)
            result = [[0]] if "count(n)" in cypher else []

            class _R:
                def __init__(self):
                    self.result_set = result

            return _R()

    class _Proj:
        def __init__(self):
            self.g = _Graph()

    proj = _Proj()
    entity_reads.list_layer(proj, label, limit=5, offset=10)

    pages = [q for q in proj.g.queries if "SKIP $skip" in q]
    assert pages, proj.g.queries
    order_prop = entity_reads.LAYER_ORDER_PROP[label]
    for query in pages:
        assert f"ORDER BY n.{order_prop}, id(n) SKIP $skip LIMIT $limit" in query, query
        # and NOT the non-total form, which is the mutant this row exists for
        assert f"ORDER BY n.{order_prop} SKIP" not in query, query


def test_the_CALLEE_delegation_arm_filters_so_every_door_inherits_it(tmp_path):
    """#14630: the filter belongs where the chain is BUILT, not per route.

    ``hosted_api._filter_delegation_payloads`` has filtered this route's own copy
    since #14593, and #14630 was filed for the other door — ``_provenance`` itself,
    reached through ``tortoise_provenance`` and
    ``tortoise_check_confidence(include_provenance=True)``, both of which
    published a neighbouring ``:Source``'s whole map including its raw ``text``.
    The callee shape was held back as an MCP surface change owed to the surface
    owner; the #15707 decision relay (2026-12-09, 4C) is that ruling
    (\"Callee-side `publishable_payload(props, labels)` across `_provenance`\").

    So this grades the SDK door itself, with no REST route in the path: a
    ``references`` neighbour that is not publishable must arrive WITHOUT its
    stored body, while a publishable neighbour's own map still arrives whole.
    Deleting the `publishable_payload` call in `_provenance` reds this test and
    leaves the route-level siblings above GREEN — which is exactly why the
    defect survived them.
    """
    url = "https://example.test/callee-delegation-14630"
    secret = "ZZ-CALLEE-DELEGATION-MARKER-14630-ZZ"
    obj_id = "obj-callee-14630"
    with _graph(str(tmp_path / "g.db")) as ha:
        sdk = _sdk(ha)
        try:
            subj = sdk._create_subject("Reviewer", "person")
            sdk._create_source(url, "web")
            sdk._get_proj().g._query(
                "MATCH (s:Source {url:$u}) SET s.text = $t",
                params={"u": url, "t": secret}, read_only=False)
            assert sdk._create_edge(
                "references", subj["id"], url)["created"] is True
            obj = sdk.create_entity(
                type="object", name="Widget", objectKind="product")
            obj_id = obj["node"]["id"]
            assert sdk._create_edge(
                "related", subj["id"], obj_id)["created"] is True
            point = sdk._create_point(
                "statement", "a claim with a documented author",
                authoredBy=subj["id"])

            out = sdk._check_confidence(
                point["id"], include_provenance=True,
                # The seed has one evidence point and no calibration run; this
                # row grades the PROVENANCE arm, not the calibration governor.
                require_calibration=False)
        finally:
            sdk.close()

    delegation = out["provenance"]["delegation"]
    by_via = {d["via"]: d for d in delegation}
    # The fixture really reached BOTH neighbours, so neither assertion is vacuous.
    assert set(by_via) == {"references", "related"}, delegation
    assert "text" not in by_via["references"]["props"], by_via["references"]
    assert secret not in repr(out), (
        "the :Source body rode the SDK provenance chain (#14630)")
    # …and the publishable neighbour is still published WHOLE: filtering is not
    # "strip every neighbour", which would be a false block of its own. ⛔ THE KEY
    # MUST BE ONE THE `:Source` DECLARED SET DOES NOT CARRY (#15744 review F1):
    # `name` IS declared (`_SOURCE_NODE_PROPS`), so it survives an over-filter and
    # the assertion could not red on the very mutant it names. `objectKind` is an
    # Object marker and never a `:Source` prop, so `filter_source_props` drops it
    # — meaning `filter_source_props(r[2])` (the label decision dropped) or
    # `label_set_publishable → False` both red here.
    assert by_via["related"]["props"].get("objectKind") == "product", \
        by_via["related"]
    assert by_via["related"]["props"].get("name") == "Widget", by_via["related"]


def test_the_CALLEE_point_arm_withholds_a_hybrid_sources_payload_too(tmp_path):
    """#14630, the OTHER arm — the one every earlier attempt left publishing.

    The delegation arm was filtered (this file's siblings above); the POINT arm
    was not, and the owner measured the inconsistency on #14630 through a public
    door:

        GET /v1/entities/probe-belief-wire/belief -> 200
        $.evidence.provenance.point.content -> the stored content, verbatim

    — the same payload withholding `content` from `entity` while publishing it
    under `evidence.provenance.point`. The cause is that `_get_point` returns
    EVERY stored property (documented), and the arm copied `content` out of it
    with no label question at all, so a hybrid `(:Point:Source)` — the shape the
    presence test above builds as production-real — published an undeclared key.

    ⛔ The ruling that settles WHICH arm moves: #15707's 4C decision relay
    (2026-12-09), item 1 — *"Fetch `labels(p)` alongside `properties(p)` and
    route BOTH `point` and every `delegation` neighbour through
    `publishable_payload(props, labels)`"*. So the rule is graded in both
    directions here: the hybrid's `content` is withheld, and a PLAIN Point's
    `content` is still its own published body (deleting the filter's
    publishable arm would red the second row).
    """
    url = "https://example.test/point-arm-14630"
    secret = "HYBRID POINT BODY THAT MUST NOT RIDE THE PROVENANCE POINT ARM"
    hybrid_id = "hybrid-point-14630"
    with _graph(str(tmp_path / "g.db")) as ha:
        sdk = _sdk(ha)
        try:
            sdk._create_subject("ada-hybrid", subjectKind="naturalPerson")
            # `:Point` FIRST, `:Source` second: the allocation order the leak was
            # measured with. `content` AND `authoredBy` are undeclared on the
            # `:Source` half, so the filter drops both.
            sdk._get_proj().g._query(
                "CREATE (n:Point:Source {id:$i, url:$u, content:$c, "
                "authoredBy:'ada-hybrid'})",
                params={"i": hybrid_id, "u": url, "c": secret},
                read_only=False)
            plain = sdk._create_point(
                "statement", "a plainly sourced claim")
            plain_id = plain["id"]

            hybrid_chain = sdk._provenance(hybrid_id)
            plain_chain = sdk._provenance(plain_id)
        finally:
            sdk.close()

    assert hybrid_chain["point"]["id"] == hybrid_id, hybrid_chain
    assert "content" not in hybrid_chain["point"] or \
        hybrid_chain["point"]["content"] == "", hybrid_chain
    assert secret not in repr(hybrid_chain), (
        "a hybrid (:Point:Source) published its stored body through the "
        "provenance POINT arm (#14630)")
    # …and the ordinary case is untouched: a plain :Point's content IS its
    # published body, so the fix must not withhold it (a false block of its own).
    assert plain_chain["point"]["content"] == "a plainly sourced claim", \
        plain_chain
    # ⛔ `authoredBy` IS OMITTED, NEVER BLANKED (#15744 review P3). The filter
    # drops `authoredBy` on the non-publishable arm, and publishing `""` there
    # would ASSERT "no author" in the same response whose `subject` block NAMES
    # one — a meaning the data does not support. Both halves are graded, so
    # neither "publish the key anyway" nor "drop it everywhere" can pass.
    assert "authoredBy" not in hybrid_chain["point"], hybrid_chain["point"]
    assert hybrid_chain["subject"]["name"] == "ada-hybrid", hybrid_chain
    # …and the plain-Point contract is unchanged: `""` is the documented value
    # there, because the map IS publishable and the key exists.
    assert plain_chain["point"]["authoredBy"] == "", plain_chain


def test_the_CALLEE_point_arm_withholds_when_the_label_read_finds_no_row(
        tmp_path, monkeypatch):
    """#14630, the arm's FAIL-CLOSED branch — an absent label read must not assume ``Point``.

    The point arm is two statements: `_get_point` returns the properties, then
    `labels(p)` is read. A node that vanishes between them — a concurrent
    delete, a stale replica if one is ever configured — leaves the label set
    UNKNOWN, and ``label_set_publishable`` denies an empty set on purpose
    ("DENY BY DEFAULT INCLUDES ABSENCE"). The arm must therefore withhold.

    ⛔ WHY THIS IS A SECOND TEST. The sibling above grades a FOUND row, so it
    cannot see the default: reverting ``else []`` to ``else ["Point"]`` left the
    whole suite green, and that default is the one branch that fails OPEN — for
    a hybrid ``(:Point:Source)`` an assumed publishable label publishes the
    stored body this PR exists to withhold. The vanish is produced without
    stubbing the read path: ``_get_point`` is wrapped so it still returns what
    it read, then deletes the node, so the labels read that follows genuinely
    matches nothing.
    """
    url = "https://example.test/point-arm-vanish-14630"
    secret = "VANISHING HYBRID BODY THAT MUST NOT RIDE THE POINT ARM"
    hybrid_id = "hybrid-point-vanish-14630"
    with _graph(str(tmp_path / "g.db")) as ha:
        sdk = _sdk(ha)
        try:
            sdk._get_proj().g._query(
                "CREATE (n:Point:Source {id:$i, url:$u, content:$c})",
                params={"i": hybrid_id, "u": url, "c": secret},
                read_only=False)
            real_get_point = sdk._get_point

            def _vanishing_get_point(pid, **kwargs):
                props = real_get_point(pid, **kwargs)
                if pid == hybrid_id and props:
                    sdk._get_proj().g._query(
                        "MATCH (p:Point {id:$i}) DETACH DELETE p",
                        params={"i": pid}, read_only=False)
                return props

            monkeypatch.setattr(sdk, "_get_point", _vanishing_get_point)
            chain = sdk._provenance(hybrid_id)
        finally:
            sdk.close()

    assert chain["point"]["id"] == hybrid_id, chain
    assert secret not in repr(chain), (
        "the point arm published a stored body from a node whose label set it "
        "could not read — an absent label read must fail CLOSED (#14630)")


def test_rest_get_point_withholds_a_hybrid_points_source_payload(
        tmp_path, monkeypatch):
    """#16902: `GET /v1/points/{id}` grades the node's WHOLE label set (#3998).

    A hybrid ``(:Point:Source)`` withheld ``text``/``content`` on the SDK and
    MCP typed point doors (#14655/#16854), but this route read
    ``properties(p)`` with no ``labels(p)`` and published the stored body. Both
    directions are pinned: the hybrid drops the undeclared ``:Source`` payload
    while keeping its declared identity, and a PLAIN ``:Point`` preserves its
    own content (a fix that withheld everything would be a false block).
    """
    import tortoise.hosted_api as api
    from tortoise import record_serve as rs

    monkeypatch.delenv(rs.RECORD_SERVE_ENV, raising=False)
    secret = "SECRET-SOURCE-BODY-16902"
    hybrid_id = "hybrid-point-16902"
    url = "https://example.test/point-16902"
    with _graph(str(tmp_path / "g.db")) as ha, _rest_client() as client:
        sdk = _sdk(ha)
        try:
            sdk._get_proj().g._query(
                "CREATE (n:Point:Source {id:$i, url:$u, content:$c, text:$t})",
                params={"i": hybrid_id, "u": url, "c": secret, "t": secret},
                read_only=False)
            plain = sdk._create_point("statement", "a plain point body")
            plain_id = plain["id"]
        finally:
            sdk.close()

        hybrid_resp = client.get(f"/v1/points/{hybrid_id}")
        plain_resp = client.get(f"/v1/points/{plain_id}")

        # MODE_PREFER deferred-cache arm: the record misses via
        # CacheAnswerRequired, so the route reads the cache and records the
        # fallback through `answered_by_cache(..., labels=point_labels)`. The
        # hybrid's cache label set must still withhold its :Source payload.
        monkeypatch.setenv(rs.RECORD_SERVE_ENV, rs.MODE_PREFER)
        monkeypatch.setattr(api, "_resolve_record_tenant",
                            lambda _org: ("org-16902", "graph-16902"))

        def _record_miss(**_kwargs):
            raise rs.CacheAnswerRequired(rs.FALLBACK_RECORD_MISS)

        monkeypatch.setattr(rs, "serve_point", _record_miss)
        prefer_resp = client.get(f"/v1/points/{hybrid_id}")

    assert hybrid_resp.status_code == 200, hybrid_resp.text
    hybrid = hybrid_resp.json()
    assert hybrid.get("id") == hybrid_id, hybrid
    assert hybrid.get("url") == url, hybrid
    assert "text" not in hybrid, hybrid
    assert "content" not in hybrid, hybrid
    assert secret not in repr(hybrid), hybrid

    assert plain_resp.status_code == 200, plain_resp.text
    plain = plain_resp.json()
    assert plain.get("content") == "a plain point body", plain

    assert prefer_resp.status_code == 200, prefer_resp.text
    prefer = prefer_resp.json()
    assert prefer.get("id") == hybrid_id, prefer
    assert prefer.get("servedFrom") == "cache", prefer
    assert prefer.get("fallbackReason") == rs.FALLBACK_RECORD_MISS, prefer
    assert "text" not in prefer and "content" not in prefer, prefer
    assert secret not in repr(prefer), prefer


def test_rest_get_point_record_served_grades_the_answer_label_set(
        tmp_path, monkeypatch):
    """#16902: the record-served arm also grades the answer's label set.

    ``record_serve.ServedAnswer`` carries the label set internally (never on
    the wire). A hybrid record answer whose labels are ``("Point", "Source")``
    withholds ``text``/``content`` through ``GET /v1/points/{id}``, while a
    plain ``Point`` record answer keeps its content. The route opens no cache
    when the record answers.
    """
    import tortoise.hosted_api as api
    from tortoise import record_serve as rs

    secret = "SECRET-SOURCE-BODY-RECORD-16902"
    hybrid_id = "hybrid-record-16902"
    plain_id = "plain-record-16902"
    unknown_id = "unknown-label-record-16902"
    url = "https://example.test/record-16902"

    def _fake_serve_point(*, tenant, point_id, cache_answer, mode):
        if point_id == hybrid_id:
            return rs.ServedAnswer(
                read=rs.READ_POINT_BY_ID,
                coordinate=f"Point:{point_id}",
                served_from="record",
                props={"id": point_id, "url": url, "content": secret,
                       "text": secret, "status": "live",
                       "content_hash": "stored-hash-16902"},
                matched_label="Point",
                labels=("Point", "Source"))
        if point_id == unknown_id:
            return rs.ServedAnswer(
                read=rs.READ_POINT_BY_ID,
                coordinate=f"Point:{point_id}",
                served_from="record",
                props={"id": point_id, "content": secret, "status": "live"},
                # A single branch label is NOT a label set: with `labels`
                # empty the route must fail closed, never assume `Point`.
                matched_label="Point")
        return rs.ServedAnswer(
            read=rs.READ_POINT_BY_ID,
            coordinate=f"Point:{point_id}",
            served_from="record",
            props={"id": point_id, "content": "recorded plain point body",
                   "status": "live", "content_hash": "stored-hash-16902"},
            matched_label="Point",
            labels=("Point",))

    def _no_cache_open(*_a, **_k):
        raise AssertionError(
            "a record-served read must not open the cache")

    with _graph(str(tmp_path / "g.db")) as _ha, _rest_client() as client:
        monkeypatch.setenv(rs.RECORD_SERVE_ENV, rs.MODE_PREFER)
        monkeypatch.setattr(api, "_resolve_record_tenant",
                            lambda _org: ("org-16902", "graph-16902"))
        monkeypatch.setattr(api, "_data_sdk_offloaded", _no_cache_open)
        monkeypatch.setattr(rs, "serve_point", _fake_serve_point)
        hybrid_resp = client.get(f"/v1/points/{hybrid_id}")
        plain_resp = client.get(f"/v1/points/{plain_id}")
        unknown_resp = client.get(f"/v1/points/{unknown_id}")

    assert hybrid_resp.status_code == 200, hybrid_resp.text
    hybrid = hybrid_resp.json()
    assert hybrid.get("id") == hybrid_id, hybrid
    assert hybrid.get("servedFrom") == "record", hybrid
    assert "content" not in hybrid and "text" not in hybrid, hybrid
    assert "content_hash" not in hybrid, hybrid
    assert secret not in repr(hybrid), hybrid
    assert "labels" not in hybrid, hybrid

    assert plain_resp.status_code == 200, plain_resp.text
    plain = plain_resp.json()
    assert plain.get("content") == "recorded plain point body", plain
    assert plain.get("content_hash") == "stored-hash-16902", plain
    assert plain.get("servedFrom") == "record", plain

    # An answer whose label SET is unknown (empty `labels`, even with a
    # `matched_label` branch present) must fail CLOSED.
    assert unknown_resp.status_code == 200, unknown_resp.text
    unknown = unknown_resp.json()
    assert "content" not in unknown, unknown
    assert secret not in repr(unknown), unknown


def test_rest_get_point_fails_closed_when_cache_labels_are_unknown(
        monkeypatch):
    """#16902: an unknown cache label set must withhold, never assume `Point`.

    A one-column cache answer (``properties(p)`` with no ``labels(p)``) leaves
    the label set UNKNOWN. Assuming the publishable ``Point`` label would
    re-publish a hybrid ``(:Point:Source)`` node's stored ``content`` through
    ``GET /v1/points/{id}`` — the exact leak this fix closes (#14630's
    fail-closed rule, applied to this route).
    """
    import asyncio

    import tortoise.hosted_api as api
    from tortoise.hosted_api import get_point as _get_point_route

    secret = "SECRET-UNKNOWN-LABEL-CACHE-16902"
    _ONE_COLUMN = object()
    raw_labels = [_ONE_COLUMN]

    class _G:
        def query(self, *_a, **_k):
            r = type("_R", (), {})()
            row = [{"id": "unknown-cache-16902",
                    "content": secret, "pointKind": "statement",
                    "status": "live"}]
            if raw_labels[0] is not _ONE_COLUMN:
                row.append(raw_labels[0])
            r.result_set = [row]
            return r

    class _SDK:
        def _get_proj(self):
            return type("_P", (), {"g": _G()})()

    async def _sdk(_org, **_kwargs):
        return _SDK()

    monkeypatch.delenv("TORTOISE_RECORD_SERVE", raising=False)
    monkeypatch.setattr(api, "_data_sdk_offloaded", _sdk)
    monkeypatch.setattr(api, "_require_scope", lambda *_a, **_k: None)
    # A one-column row and every malformed label shape must fail CLOSED: a
    # non-string element, an empty set, a dict (whose keys would iterate as
    # labels), or a non-iterable value must never be coerced into `Point`.
    for raw in (_ONE_COLUMN, [], None, 123, {"Point": 1},
                ["Point", b"Source"]):
        raw_labels[0] = raw
        body = asyncio.run(_get_point_route(
            "unknown-cache-16902", org={"id": "org_t", "graph_id": "g_t"}))
        assert "content" not in body, (raw, body)
        assert secret not in repr(body), (raw, body)


def test_rest_list_points_withholds_a_hybrid_points_source_payload(
        tmp_path, monkeypatch):
    """#16922: `GET /v1/points` grades each row's WHOLE label set (#3998).

    The list query used to return only `properties(n)`, so a hybrid
    ``(:Point:Source)`` published its stored ``text``/``content`` (and
    ``content_hash``) on the list door while the by-id doors withheld it. The
    row is redacted, not dropped, and a plain ``(:Point)`` keeps its content.
    """
    from tortoise import record_serve as rs

    monkeypatch.delenv(rs.RECORD_SERVE_ENV, raising=False)
    secret = "SECRET-LIST-SOURCE-BODY-16922"
    url = "https://example.test/list-points-16922"
    hybrid_id = "hybrid-list-points-16922"
    with _graph(str(tmp_path / "g.db")) as ha, _rest_client() as client:
        plain = client.post("/v1/points", json={
            "content": "a plain list point body", "kind": "statement"}).json()
        sdk = _sdk(ha)
        try:
            sdk._get_proj().g._query(
                "CREATE (n:Point:Source {id:$i, url:$u, name:'HYBRID', "
                "content:$c, text:$t, content_hash:$h, "
                "pointKind:'statement', status:'live', is_operator:false, "
                "createdAt:'2026-12-19T00:00:00Z'})",
                params={"i": hybrid_id, "u": url, "c": secret, "t": secret,
                        "h": "stored-hash-16922"},
                read_only=False)
        finally:
            sdk.close()
        resp = client.get("/v1/points")

    assert resp.status_code == 200, resp.text
    body = resp.json()
    by_id = {p.get("id"): p for p in body["points"]}
    assert hybrid_id in by_id, body
    hybrid = by_id[hybrid_id]
    assert hybrid.get("id") == hybrid_id, hybrid
    assert "text" not in hybrid and "content" not in hybrid, hybrid
    assert "content_hash" not in hybrid, hybrid
    assert secret not in repr(hybrid), hybrid
    assert by_id[plain["id"]].get("content") == "a plain list point body", body


def test_rest_list_points_fails_closed_on_unknown_or_malformed_labels(
        monkeypatch):
    """#16922: an unknown/malformed label column fails CLOSED on GET /v1/points.

    One-column rows (pre-fix mocks/older drivers), empty sets, `None`,
    non-iterables, a bare string, a dict, and mixed non-`str` labels must never
    be coerced into a publishable `Point` label; each row's payload is withheld.
    """
    import asyncio

    from tortoise import hosted_api

    secret = "SECRET-LIST-UNKNOWN-LABEL-16922"
    _MISSING = object()
    malformed = [
        _MISSING, [], None, True, 123, "Point", {"Point": 1},
        ["Point", b"Source"], ["Point", ""],
    ]

    def _row(rid, content):
        return {"id": rid, "content": content, "text": content,
                "content_hash": "stored-hash-16922",
                "pointKind": "statement", "status": "live"}

    result_rows = []
    plain_id = "plain-label-list-16922"
    result_rows.append([_row(plain_id, "plain list body"), ["Point"]])
    hybrid_id = "hybrid-label-list-16922"
    result_rows.append([_row(hybrid_id, secret), ["Point", "Source"]])
    for i, raw in enumerate(malformed):
        row = [_row(f"bad-label-list-{i}-16922", secret)]
        if raw is not _MISSING:
            row.append(raw)
        result_rows.append(row)

    class _Graph:
        def query(self, *_a, **_k):
            class _R:
                pass

            r = _R()
            r.result_set = result_rows
            return r

    class _Proj:
        g = _Graph()

    class _Sdk:
        def _get_proj(self):
            return _Proj()

    async def _sdk(_org, **_kw):
        return _Sdk()

    async def _inline(fn, **_kw):
        return fn()

    monkeypatch.delenv("TORTOISE_RECORD_SERVE", raising=False)
    monkeypatch.setattr(hosted_api, "_data_sdk_offloaded", _sdk)
    monkeypatch.setattr(hosted_api, "_read_offload", _inline)
    monkeypatch.setattr(hosted_api, "_require_scope", lambda *_a, **_k: None)
    body = asyncio.run(hosted_api.list_points(
        kind=None, tag=None, limit=50, org={"legacy_full_access": True}))

    by_id = {p.get("id"): p for p in body["points"]}
    assert by_id[plain_id].get("content") == "plain list body", body
    withheld = [hybrid_id] + [
        f"bad-label-list-{i}-16922" for i in range(len(malformed))
    ]
    for rid in withheld:
        row = by_id[rid]
        assert "content" not in row and "text" not in row, (rid, row)
        assert "content_hash" not in row, (rid, row)
        assert secret not in repr(row), (rid, row)
