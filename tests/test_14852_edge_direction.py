"""#14852 — can a caller state an edge's DIRECTION from a door's payload alone?

The evidence bundle this issue is the consumer half of (`#14691` T6,
`docs/evidence/14691-structure-validation/`) measured the two halves of the
defect on a real corpus:

* **D1** — *"the edge and its type are visible, its direction is not"*:
  `explore_connections`' per-hop query UNIONed `-[r]->` with `<-[r]-` and kept
  `type(r)` only, so both branches produced indistinguishable rows.
* **D6** — the product's own ownership door answered **`[]` for all four owners
  asked, on a graph holding 6 `ownedBy` rows**, because it matched ONE
  orientation (`(s)<-[:ownedBy]-(e)`) and the graph (written before `#14790`
  fixed the writer) held the other.

So each arm below is written to RED on the pre-fix payload, and each names the
mutation it was measured against. The direction is never asserted from an
assumption about which node is which — every arm derives it from the payload and,
where the two doors are compared, the comparison is DERIVED from both sides:

    out(b, c) == REST entity_relations(b).direction

which is the property the issue asks for ("the two doors report the same
orientation"), not a restatement of one door's implementation.

⛔ MEASURED, and CLOSED by #15097 — recorded here as the pre-fix state this suite's
arms were written against: `explore_connections`' `include_content=True` arm used to
return `[]` for a node whose only edges are structural (`#14691`'s D4), because the
read behind it (`search_engine.get_relationships`) promises the EPISTEMIC predicates
only. #15097 widened the ARM (not that accessor): `sdk._expand_relationships` now
unions the epistemic leg with a STRUCTURAL leg over the same `navigation.walk`, so
provenance, containment and entity edges are reported too — pinned by
`tests/test_15097_one_walk.py`. The arms below assert the profile arm's orientation
and are unaffected.
"""
from __future__ import annotations

import pytest

from tortoise import mcp_server as ms

# ─────────────────────────────────────────────────────────────────────────────
# helpers
# ─────────────────────────────────────────────────────────────────────────────


def _subject(sdk, name: str, kind: str = "core:naturalPerson") -> str:
    return sdk.create_entity("subject", name, subjectKind=kind)["node"]["id"]


def _object(sdk, name: str, kind: str = "product-strategy:feature") -> str:
    return sdk.create_entity("object", name, objectKind=kind)["node"]["id"]


def _neighbours(payload: dict) -> list[dict]:
    """Every neighbour of an `explore_connections` BFS reply, all buckets."""
    connected = (payload or {}).get("connected") or {}
    out: list[dict] = []
    for bucket in connected.values():
        if isinstance(bucket, list):
            out.extend(n for n in bucket if isinstance(n, dict))
    return out


def _by_id(payload: dict) -> dict[str, dict]:
    return {n["id"]: n for n in _neighbours(payload) if n.get("id")}


def _direction_of(node: dict, anchor_id: str) -> str | None:
    """The direction the MCP payload states for this node's edge, or `None`.

    DERIVED from `_from`/`_to` — never read off a token the door also publishes,
    so this is a check on the payload rather than a restatement of it. `None`
    means the payload does not state the orientation (which is the pre-fix
    shape, and what the arms below fail on).
    """
    edge_from, edge_to = node.get("_from"), node.get("_to")
    if edge_from == anchor_id and edge_to == node.get("id"):
        return "out"
    if edge_to == anchor_id and edge_from == node.get("id"):
        return "in"
    return None


def _rest_relations(sdk, entity_id: str) -> list[dict]:
    """The REST door behind `GET /v1/entities/{id}/relations` (#14593)."""
    from tortoise.entity_reads import entity_relations

    body, _candidates = entity_relations(sdk._get_proj(), entity_id, limit=50)
    return body["relations"]


@pytest.fixture
def sdk_mcp(sdk_factory, monkeypatch):
    """An SDK plus the MCP handlers bound to it — the doors, not just the arms.

    The handlers are one-line pass-throughs (`_safe(...)`,
    `_row_section_envelope(_safe(...))`), so driving them costs nothing and
    measures the reply a CLIENT receives rather than the function it calls.

    `_safe` refuses to run with no transport mode (fail-closed), and `http` is
    the mode that trusts transport-level auth — so it is set and reset here
    rather than left to the ambient process.
    """
    sdk = sdk_factory()
    # #11656 D1 overrides #1934: these read-door tests deliberately seed legacy
    # inverted `ownedBy` edges (`Subject -> Object`) to verify read reporting.
    import tortoise.kind_pair_binding as _kpb

    monkeypatch.setattr(_kpb, "resolve_kind_pair_severity", lambda *a, **kw: "warn")
    monkeypatch.setattr(ms, "_get_org_sdk", lambda: sdk)
    # `tortoise_traverse` resolves its graph from the transport (`#236`/`#9340`),
    # not from the projection, so pin it to the SDK's own graph — otherwise the
    # door answers about a graph this test never wrote to.
    monkeypatch.setattr(ms, "_dispatch_graph_name",
                        lambda: sdk._get_proj().graph_name)
    token = ms._transport_mode.set("http")
    try:
        yield sdk
    finally:
        ms._transport_mode.reset(token)


# ─────────────────────────────────────────────────────────────────────────────
# 1. the DIRECTION, through `explore_connections`
# ─────────────────────────────────────────────────────────────────────────────


class TestTheProfileDoorStatesTheDirection:
    def test_a_declared_ownership_is_readable_as_out_of_the_anchor(self, sdk_mcp):
        """`account --ownedBy--> owner`: the neighbour carries the edge's ends.

        RED before the fix: the node carried `_relationship` and `_idx` and
        nothing that says which way the edge runs, so `_from`/`_to` were absent
        and `_direction_of` answered `None`.
        """
        sdk = sdk_mcp
        owner = _subject(sdk, "Dana Whitlock")
        account = _object(sdk, "NordicFreight account")
        sdk.link_entities("ownedBy", account, owner)

        reply = ms.tortoise_explore_connections(node_id=account, hops=1)
        node = _by_id(reply)[owner]

        assert node["_relationship"] == "ownedBy"
        assert node["_from"] == account
        assert node["_to"] == owner
        assert _direction_of(node, account) == "out"

    def test_an_edge_into_the_anchor_is_readable_as_in(self, sdk_mcp):
        """The other orientation, from the same door: `<-[r]-` must not look like `-[r]->`.

        RED before the fix for the same reason as above — and the pair of arms is
        what makes the fix falsifiable in both directions: a door that reported
        one constant would pass the first arm and fail this one.
        """
        sdk = sdk_mcp
        owner = _subject(sdk, "Jonas Bauer")
        feature = _object(sdk, "Asset Register")
        # The stored order T6 measured: the stated sentence's word order.
        sdk.link_entities("ownedBy", owner, feature)

        reply = ms.tortoise_explore_connections(node_id=feature, hops=1)
        node = _by_id(reply)[owner]

        assert node["_from"] == owner
        assert node["_to"] == feature
        assert _direction_of(node, feature) == "in"

    def test_the_QUERY_arm_carries_the_same_pair(self, sdk_mcp):
        """`query=` resolves a name and then rides the SAME walk, pair included.

        ⛔ The surface row (`config/surface-manifest.yml`, the
        `tortoise_explore_connections` response fields) recorded that the pair
        also rides the `query=` arm — and NO arm drove `query=`, so the claim had
        no test behind it (#14854 review, finding 3). What differs between the
        two arms is the entry-point RESOLUTION; the walk below it is one call, so
        the pair must arrive here exactly as it does from `node_id=`.
        """
        sdk = sdk_mcp
        anchor = sdk.create_entity(
            "point",
            "The BalticFreight account is settled through the billing queue",
        )["node"]["id"]
        target = _object(sdk, "BalticFreight billing queue")
        sdk.link_entities("dependsOn", anchor, target)

        reply = ms.tortoise_explore_connections(
            query="BalticFreight account is settled", hops=1)
        node = _by_id(reply)[target]

        assert node["_from"] == anchor
        assert node["_to"] == target
        assert _direction_of(node, anchor) == "out"

    def test_the_ends_are_the_hops_own_edge_at_depth_two(self, sdk_mcp):
        """A depth-2 neighbour's `_from`/`_to` name ITS edge, not the root's hop.

        This is why the payload carries the endpoint PAIR rather than a
        direction token: the walk dedupes on `visited`, so a depth-2 neighbour's
        edge is relative to the depth-1 node — which a bare token would not
        identify. RED before the fix (no keys at all); RED too on a fix that
        published the ROOT hop's endpoints on every node.

        ⛔ THE WALK MUST ACTUALLY BE TWO HOPS DEEP (#14854 review, P2): the first
        cut of this arm linked the anchor to TWO direct neighbours and asserted
        on both of them, so every asserted pair was a depth-1 hop and an
        implementation that stamped the FRONTIER's parent (not the row's own
        edge) passed it. `deep` below is reached only through `owner`, so its
        pair cannot be the anchor's hop.
        """
        sdk = sdk_mcp
        owner = _subject(sdk, "Amara Osei")
        account = _object(sdk, "Helio Health", "product-strategy:customer")
        feature = _object(sdk, "Grid Map")
        deep = _object(sdk, "Grid Map projection")
        sdk.link_entities("ownedBy", account, owner)
        sdk.link_entities("hasPart", account, feature)
        # …and one MORE hop, from `owner`, so a depth-2 node exists at all.
        sdk.link_entities("hasPart", owner, deep)
        # ⛔ AND ONE *INBOUND* HOP AT DEPTH 2 (#14854 review, P3): `backlink -ownedBy-> owner`
        # reaches the walk through `_hop_query`'s `<-[r]-` branch, so the row's own pair
        # (`from=backlink, to=owner`) differs from the FRONTIER-derived one
        # (`from=owner, to=backlink`). Every hop THIS ARM walked before it was forward, and on a
        # forward hop those two spellings are identical — so a depth-conditional implementation
        # that stamped the PAIR DERIVED FROM THE FRONTIER (`from=frontier, to=neighbour`) stayed
        # green here. (The file's other arms do walk inbound hops, but only at depth 1, where such
        # an implementation is indistinguishable from a correct one.)
        backlink = _object(sdk, "Helio Health archive", "product-strategy:customer")
        sdk.link_entities("ownedBy", backlink, owner)

        reply = ms.tortoise_explore_connections(node_id=account, hops=2)
        nodes = _by_id(reply)

        assert nodes[owner]["_from"] == account
        assert nodes[owner]["_to"] == owner
        # Depth 1: (account)-[:hasPart]->(feature) — its own pair, in its own order.
        assert nodes[feature]["_from"] == account
        assert nodes[feature]["_to"] == feature
        assert nodes[feature]["_relationship"] == "hasPart"
        # Depth 2: (owner)-[:hasPart]->(deep). The pair names THIS hop's ends, not
        # the root's (account) and not the frontier node it hangs off alone.
        assert nodes[deep]["_from"] == owner
        assert nodes[deep]["_to"] == deep
        assert nodes[deep]["_relationship"] == "hasPart"
        assert _direction_of(nodes[deep], owner) == "out"
        # Depth 2, INBOUND: (backlink)-[:ownedBy]->(owner). The pair is in the EDGE's order, so
        # the direction RELATIVE TO ITS PARENT (owner) is "in" — and a frontier-stamped pair
        # would say the opposite (owner→backlink), which is the mutation this node exists to catch.
        assert nodes[backlink]["_from"] == backlink
        assert nodes[backlink]["_to"] == owner
        assert nodes[backlink]["_relationship"] == "ownedBy"
        assert _direction_of(nodes[backlink], owner) == "in"

    def test_the_retired_traverse_shim_carries_the_same_pair(self, sdk_mcp):
        """`tortoise_traverse` still answers through the #3883 shim — same pair.

        The two navigation reads share one per-hop query, so a change to only
        one of them would be the drift this arm exists to catch.
        """
        sdk = sdk_mcp
        owner = _subject(sdk, "Tomas Ferreira")
        feature = _object(sdk, "Crew Dispatch")
        sdk.link_entities("ownedBy", owner, feature)

        reply = ms.tortoise_traverse(feature, max_hops=1)
        entry = reply["nodes"][0]

        assert (entry["from"], entry["to"]) == (owner, feature)
        assert entry["relationship"] == "ownedBy"


# ─────────────────────────────────────────────────────────────────────────────
# 2. the two doors must agree
# ─────────────────────────────────────────────────────────────────────────────


class TestTheTwoDoorsAgreeOnOrientation:
    @pytest.mark.parametrize("stored", ["declared", "inverted"])
    def test_the_profile_and_the_rest_relation_route_state_one_orientation(
            self, sdk_mcp, stored):
        """MCP's `_from`/`_to` and REST's `direction` are the same fact.

        The REST side has carried `direction` since `#14593`; this compares the
        two DOORS on the same edge, deriving each side's answer independently
        (MCP: from the endpoint pair; REST: its own token) instead of asserting a
        constant. RED before the fix: `_direction_of` answered `None`, and
        `None != "out"`.
        """
        sdk = sdk_mcp
        owner = _subject(sdk, "Owner")
        thing = _object(sdk, "Thing")
        sdk.link_entities(
            "ownedBy",
            thing if stored == "declared" else owner,
            owner if stored == "declared" else thing)

        mcp_node = _by_id(
            ms.tortoise_explore_connections(node_id=thing, hops=1))[owner]
        rest = _rest_relations(sdk, thing)
        assert len(rest) == 1, rest

        assert _direction_of(mcp_node, thing) == rest[0]["direction"]
        assert rest[0]["direction"] == ("out" if stored == "declared" else "in")


# ─────────────────────────────────────────────────────────────────────────────
# 3. the ownership door ANSWERS
# ─────────────────────────────────────────────────────────────────────────────


class TestTheGovernanceDoorAnswers:
    def test_a_declared_ownership_answers_with_its_direction(self, sdk_mcp):
        """The door returns the owned entity AND says which way the edge runs.

        RED before the fix on the `direction` key (the row was the bare
        properties map), which is the half that made an inversion invisible even
        when the read DID match.
        """
        sdk = sdk_mcp
        owner = _subject(sdk, "Dana Whitlock")
        account = _object(sdk, "NordicFreight product",
                          "product-strategy:product")
        sdk.link_entities("ownedBy", account, owner)

        rows = ms.tortoise_get(owner, type="governance")

        assert isinstance(rows, list) and len(rows) == 1, rows
        assert rows[0]["id"] == account
        assert rows[0]["direction"] == "in"
        # The row is still the entity's own properties, unrenamed.
        assert rows[0]["name"] == "NordicFreight product"
        assert rows[0]["objectKind"] == "product-strategy:product"

    def test_an_inverted_ownership_is_REPORTED_not_answered_as_empty(self, sdk_mcp):
        """⛔ THE T6 FINDING: 6 `ownedBy` rows, `[]` for all four owners asked.

        An empty list is a positive claim ("nothing is governed here"), so a
        one-sided match answering it is a false absence. The inverted edge is
        returned with `direction: "out"` — which says, in the payload, that the
        row owns the Subject and the edge is stored against the declaration.

        RED before the fix: `[]`.
        """
        sdk = sdk_mcp
        owner = _subject(sdk, "Jonas Bauer")
        feature = _object(sdk, "Asset Register")
        sdk.link_entities("ownedBy", owner, feature)  # stored order, inverted

        rows = ms.tortoise_get(owner, type="governance")

        assert isinstance(rows, list), rows
        assert [r["id"] for r in rows] == [feature]
        assert rows[0]["direction"] == "out"

    def test_both_orientations_are_returned_together_and_labelled(self, sdk_mcp):
        """One subject, both stored orientations: two rows, two directions.

        Guards the JOIN of the two arms — a fix that returned the union but
        labelled every row with one constant passes each single-edge arm above
        and fails here.
        """
        sdk = sdk_mcp
        owner = _subject(sdk, "Mixed subject")
        owned = _object(sdk, "Owned by her")
        owner_of_her = _object(sdk, "Owns her")
        sdk.link_entities("ownedBy", owned, owner)      # declared
        sdk.link_entities("ownedBy", owner, owner_of_her)  # inverted

        rows = ms.tortoise_get(owner, type="governance")
        by_id = {r["id"]: r["direction"] for r in rows}

        assert by_id == {owned: "in", owner_of_her: "out"}

    def test_the_ownership_door_and_the_relation_route_agree(self, sdk_mcp):
        """`direction` means the same thing on both doors (both relative to the anchor).

        The governance door's anchor is the SUBJECT; the relation route is asked
        about the SUBJECT too, so the two must agree row for row. RED before the
        fix: one door said `[]`, the other said `direction: "in"` — the
        disagreement the issue was filed on.
        """
        sdk = sdk_mcp
        owner = _subject(sdk, "Agreement subject")
        owned = _object(sdk, "Owned thing")
        owner_of_her = _object(sdk, "Owner thing")
        sdk.link_entities("ownedBy", owned, owner)
        sdk.link_entities("ownedBy", owner, owner_of_her)

        govern = {r["id"]: r["direction"]
                  for r in ms.tortoise_get(owner, type="governance")}
        rest = {r["other"]["id"]: r["direction"]
                for r in _rest_relations(sdk, owner)}

        assert govern == rest == {owned: "in", owner_of_her: "out"}

    def test_a_busy_declared_side_does_not_starve_the_inverted_one(self, sdk_mcp):
        """⛔ ONE WINDOW OVER THE UNION LETS THE FIRST BRANCH SPEND IT.

        The read's bound is per orientation (`LIMIT 100` inside each branch). With a
        single window over the UNION, 100 declared rows beside 1 inverted row
        returned `100 × "in"` and dropped the `"out"` — the inversion this issue is
        about, lost silently at the cap. Measured on the private lane before the fix
        and pinned here: 105 declared + 3 inverted must report the 3.

        Setup is the same write door every other arm uses (`link_entities`), so
        the arm measures the READ against data no fixture can reshape.
        """
        sdk = sdk_mcp
        owner = _subject(sdk, "Busy owner")
        # Written through the product's own doors, like every other arm: `108`
        # edges either way, which is what the bound has to survive.
        for i in range(105):
            sdk.link_entities("ownedBy", _object(sdk, f"bulk {i}"), owner)
        for i in range(3):
            sdk.link_entities("ownedBy", owner, _object(sdk, f"bulk inv {i}"))

        rows = ms.tortoise_get(owner, type="governance")
        counts: dict[str, int] = {}
        for row in rows:
            counts[row["direction"]] = counts.get(row["direction"], 0) + 1

        assert counts.get("out") == 3, (
            "the inverted edges were starved by the declared side's window: "
            f"{counts} — an inversion the caller cannot see is the defect #14852 "
            "exists to remove")
        assert counts.get("in") == 100, counts

    def test_a_self_loop_is_reported_once(self, sdk_mcp):
        """Both arms match `(s)-[:ownedBy]->(s)`; the row must not double-count.

        Same rule (and same reason) as `entity_relations`: the reverse branch
        excludes the self-loop, so it is reported once, as outgoing.
        """
        sdk = sdk_mcp
        owner = _subject(sdk, "Self owner")
        sdk.link_entities("ownedBy", owner, owner)

        rows = ms.tortoise_get(owner, type="governance")
        assert [r["id"] for r in rows] == [owner]
        assert rows[0]["direction"] == "out"
