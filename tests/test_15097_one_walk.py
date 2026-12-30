"""#15097 — `explore_connections`' two arms must be two VIEWS of one walk.

**Symptom 1 (the customer's).** `include_content=True` was implemented by calling
`search_engine.get_relationships` — an accessor whose own docstring promises the
EPISTEMIC relationships — so a Point wired to a `:Source` (`extractedFrom`), a
`:Session` (inbound `CONTAINS`) and an `aboutObject` target answered `[]`, or one
NAND row, and the customer read it as "the knowledge is not connected". The
`include_content=False` arm reported all of them. The tool's docstring — the
customer contract — promises the opposite: *"the full payload for one Point,
every neighbour's text included"*.

**Symptom 2.** The profile arm filed every label it did not recognise under
`points`, so a `:Source`, a `:Session` and a NAND OPERATOR came back as peer
BELIEFS while `connected.documents` / `connected.subjects` stayed empty. A
`Source` in `points` is a category error in the product's own vocabulary
(`docs/ONTOLOGY.md` §2), and an operator is the MECHANISM of a relationship, not
a peer holding a belief.

Every arm below is written to RED on the pre-fix tree, and each names the
mutation it is measured against:

* restoring `_expand_relationships` to the epistemic accessor alone reds
  `test_provenance_only_point_is_populated`,
  `test_include_content_is_a_superset_of_the_profile_walk` and
  `test_the_structural_leg_states_the_edge_it_travelled`;
* restoring the `else: stash under points` fallback in `entityProfile` reds
  `test_every_neighbour_lands_in_its_own_bucket_exactly_once` and
  `test_buckets_agree_between_the_two_arms`;
* dropping the `hops` argument the expand arm now takes reds
  `test_hops_bounds_the_structural_leg` (pre-fix the arm ignored `hops`
  entirely, so `hops=1` and `hops=5` answered the same payload);
* removing the shared `#3998` publishability filter from the expand arm's
  neighbour read reds `test_a_source_payload_is_not_handed_to_the_expand_arm`.
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

from tortoise.sdk import TortoiseSDK

try:
    # The buckets the walk declares (#15097).
    from tortoise.navigation import WALK_BUCKETS
except ImportError:
    # ⛔ Kept so this file can run against the PRE-FIX tree and produce the
    # red-on-today evidence the PR records — the bucket declaration did not exist
    # there. Those are the five buckets it had; the two symptoms are then
    # measured as BEHAVIOUR (a Source under `points`, an empty expand arm), never
    # as an import error.
    WALK_BUCKETS = ("points", "documents", "events", "subjects", "objects")

TEST_GRAPH = "tortoise_test_15097_one_walk"

#: The customer's shape, in the ONE vocabulary the graph writes: a claim with
#: provenance, containment, an entity link and an epistemic (NAND) edge.
DOC_URL = "doc://15097-customer-evidence.md"
SESSION_ID = "sess-15097-customer"


@pytest.fixture
def sdk(tmp_path):
    sdk = TortoiseSDK(str(tmp_path / "one_walk.db"), namespace=TEST_GRAPH)
    yield sdk
    try:
        sdk._test_guard()
        sdk._get_proj().g.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
    except Exception:
        pass
    sdk.close()


def _graph(sdk):
    return sdk._get_proj().g


def _customer_shaped_point(sdk):
    """One Point wired exactly as the customer's evidence Points were.

    A `:Source` through `extractedFrom`, an inbound `CONTAINS` from its
    `:Session`, an `aboutObject` target, and a NAND operator to a peer claim —
    the four families whose absence made the expand arm answer `[]`.
    """
    point = sdk._create_point("statement", "the deploy caused the outage",
                             extractedFrom=DOC_URL)["id"]
    peer = sdk._create_point("statement", "the deploy was clean")["id"]
    obj = sdk.create_entity("object", name="checkout service",
                            objectKind="product-strategy:component")["node"]["id"]
    sdk._create_edge("aboutObject", point, obj)
    sdk._create_operator("NAND", point, [peer])

    g = _graph(sdk)
    g.query("CREATE (s:Session {id:$sid})", params={"sid": SESSION_ID})
    g.query(
        "MATCH (s:Session {id:$sid}), (p:Point {id:$pid}) "
        "CREATE (s)-[:CONTAINS]->(p)",
        params={"sid": SESSION_ID, "pid": point},
    )
    source = g.query(
        "MATCH (p:Point {id:$pid})-[:extractedFrom]->(s:Source) "
        "RETURN coalesce(s.id, s.url)",
        params={"pid": point},
    ).result_set[0][0]
    return {"point": point, "peer": peer, "object": obj,
            "source": source, "session": SESSION_ID}


# ── Symptom 1 — the expensive mode is not allowed to return LESS ─────────

def test_provenance_only_point_is_populated(sdk):
    """THE customer repro: `include_content=True` on a provenance-only Point.

    Reds on the pre-fix tree with `[]` for the two evidence Points (or the one
    NAND row), because the arm read the epistemic accessor alone.
    """
    ids = _customer_shaped_point(sdk)
    entries = sdk.explore_connections(ids["point"], include_content=True)

    assert entries, (
        "the expand arm answered [] for a Point wired to a Source, a Session, "
        "an aboutObject target and a NAND peer — the customer's \"the knowledge "
        "is not connected\" read")
    by_related = {e["related_id"]: e for e in entries}
    for name in ("source", "session", "object", "peer"):
        assert ids[name] in by_related, (
            f"the {name} neighbour ({ids[name]}) is missing from the expand "
            f"payload: {entries!r}")
        assert "related_content" in by_related[ids[name]], (
            f"the {name} neighbour arrived without the text field at all: "
            f"{by_related[ids[name]]!r}")
    # …and the text is really THERE for the neighbours that carry one: a
    # `:Source`'s identity is its url, an `:Object`'s text is its name, a peer
    # claim's is its content.
    assert DOC_URL in by_related[ids["source"]]["related_content"]
    assert by_related[ids["object"]]["related_content"] == "checkout service"
    assert by_related[ids["peer"]]["related_content"] == "the deploy was clean"
    # ⛔ A `:Session` is the ONE neighbour with no text to give, and `""` is the
    # honest answer rather than a fabricated string: raw turn text lives in the
    # journal/Postgres, never on the `:Session` node (STORAGE-ARCHITECTURE §9.1
    # D1 — "not in the graph", not a Document). Its identity is already
    # `related_id`.
    assert by_related[ids["session"]]["related_content"] == ""


def test_the_structural_leg_states_the_edge_it_travelled(sdk):
    """Each neighbour names the relationship that reached it.

    `extractedFrom` / `CONTAINS` / `aboutObject` are EDGE types; the epistemic
    leg names the operator (`mechanism` = its type, `operator_id` = its id).
    """
    ids = _customer_shaped_point(sdk)
    by_related = {e["related_id"]: e
                  for e in sdk.explore_connections(ids["point"],
                                                   include_content=True)}

    assert by_related[ids["source"]]["mechanism"] == "extractedFrom"
    assert by_related[ids["session"]]["mechanism"] == "CONTAINS"
    assert by_related[ids["object"]]["mechanism"] == "aboutObject"

    # direction is relative to the ROOT and derived from the edge's own
    # endpoints: the Point is the SOURCE of extractedFrom, the TARGET of CONTAINS
    assert by_related[ids["source"]]["direction"] == "outgoing"
    assert by_related[ids["session"]]["direction"] == "incoming"
    assert by_related[ids["session"]]["to"] == ids["point"]

    # the epistemic leg is unchanged: the operator is the MECHANISM, never a peer
    peer = by_related[ids["peer"]]
    assert peer["mechanism"] == "NAND"
    assert peer["operator_id"], "the mediating operator must be named"
    assert all(e["related_id"] != peer["operator_id"] for e in
               sdk.explore_connections(ids["point"], include_content=True)), (
        "an OPERATOR was reported as a peer belief")


def test_the_operator_is_never_a_peer_in_the_expand_payload(sdk):
    """No entry's bucket may be `points` for a node the graph marks an operator."""
    ids = _customer_shaped_point(sdk)
    entries = sdk.explore_connections(ids["point"], include_content=True)
    operator_ids = {
        row[0] for row in _graph(sdk).query(
            "MATCH (n:Point) WHERE n.op_type IS NOT NULL OR n.is_operator = true "
            "RETURN n.id").result_set
    }
    assert operator_ids, "fixture must contain an operator"
    assert not {e["related_id"] for e in entries} & operator_ids, (
        "the operator node was handed to the caller as a neighbour")


# ── Symptom 1, the invariant: the arms agree ─────────────────────────────

def test_include_content_is_a_superset_of_the_profile_walk(sdk):
    """Every neighbour the profile arm reports is named by the expand arm.

    Named either directly (`related_id`) or as the MEDIATING OPERATOR
    (`operator_id`) — an operator is a relationship's mechanism, so the profile
    arm's `operators` bucket is accounted for without the expand arm pretending
    it is a peer. This is the property the issue asks for: same neighbours, plus
    text.
    """
    ids = _customer_shaped_point(sdk)
    for hops in (1, 2):
        profile = sdk.explore_connections(ids["point"], hops=hops)
        reported = set()
        for bucket in WALK_BUCKETS:
            for node in profile["connected"][bucket]:
                reported.add(node["id"])
        assert reported, f"the profile arm reported nothing at hops={hops}"

        entries = sdk.explore_connections(ids["point"], hops=hops,
                                         include_content=True)
        named = {e["related_id"] for e in entries}
        named |= {e["operator_id"] for e in entries if e["operator_id"]}
        assert reported <= named, (
            f"the expand arm hides neighbours the profile arm reports at "
            f"hops={hops}: {sorted(reported - named)}")
        assert all("related_content" in e for e in entries), (
            "every expand entry carries text — that is the arm's contract")


# ── Symptom 2 — the buckets ──────────────────────────────────────────────

def test_every_neighbour_lands_in_its_own_bucket_exactly_once(sdk):
    """A Source is never a `point`; a Session is never a `point`; an operator
    is not a peer belief, and no node appears in two buckets."""
    ids = _customer_shaped_point(sdk)
    profile = sdk.explore_connections(ids["point"])
    by_bucket = {b: [n["id"] for n in profile["connected"][b]]
                 for b in WALK_BUCKETS}

    assert ids["source"] in by_bucket["documents"], (
        "a :Source was not filed under `documents` — D10/§4.4: a document IS a "
        f"Source. buckets={by_bucket}")
    assert ids["session"] in by_bucket["sessions"], (
        f"a :Session was not filed under `sessions`: {by_bucket}")
    assert all(ids["source"] != nid for nid in by_bucket["points"]), (
        "a :Source was reported as a POINT — the category error the customer "
        "read as \"no connections\"")
    assert all(ids["session"] != nid for nid in by_bucket["points"])
    assert ids["peer"] in by_bucket["points"], (
        "a peer CLAIM is still a point — the fix must not empty the bucket that "
        "legitimately holds beliefs")
    assert ids["object"] in by_bucket["objects"]

    # the operator lands in its own bucket, not among the beliefs
    operator_ids = {
        row[0] for row in _graph(sdk).query(
            "MATCH (n:Point) WHERE n.op_type IS NOT NULL OR n.is_operator = true "
            "RETURN n.id").result_set}
    assert operator_ids & set(by_bucket["operators"]), (
        f"the operator was not filed under `operators`: {by_bucket}")
    assert not operator_ids & set(by_bucket["points"]), (
        "an operator was filed as a peer belief")

    # exactly once: no id in two buckets
    seen: dict[str, str] = {}
    for bucket, id_list in by_bucket.items():
        for nid in id_list:
            assert nid not in seen, (
                f"{nid} appears in both {seen[nid]} and {bucket}")
            seen[nid] = bucket


def test_buckets_agree_between_the_two_arms(sdk):
    """The expand entries carry the SAME bucket the profile arm filed the node in.

    One classifier (`navigation.bucket_for`), two views — the two payloads cannot
    disagree about what a node IS.
    """
    ids = _customer_shaped_point(sdk)
    profile = sdk.explore_connections(ids["point"], hops=2)
    filed = {node["id"]: bucket
             for bucket in WALK_BUCKETS
             for node in profile["connected"][bucket]}
    entries = sdk.explore_connections(ids["point"], hops=2, include_content=True)

    assert entries
    for entry in entries:
        bucket = entry.get("bucket")
        assert bucket in WALK_BUCKETS, (
            f"entry carries no ontology bucket: {entry!r}")
        if entry["related_id"] in filed:
            assert filed[entry["related_id"]] == bucket, (
                f"{entry['related_id']} is `{filed[entry['related_id']]}` in the "
                f"profile arm and `{bucket}` in the expand arm")


# ── `hops` reaches the arm now ───────────────────────────────────────────

def test_hops_bounds_the_structural_leg(sdk):
    """A 2-hop structural neighbour appears at `hops=2`, not at `hops=1`.

    Pre-fix, `include_content=True` DROPPED `hops` entirely: this test cannot
    even be expressed against that arm.
    """
    point = sdk._create_point("statement", "a claim about a product family")["id"]
    part = sdk.create_entity("object", name="checkout")["node"]["id"]
    whole = sdk.create_entity("object", name="payments platform")["node"]["id"]
    sdk._create_edge("aboutObject", point, part)
    sdk._create_edge("hasPart", whole, part)

    one = sdk.explore_connections(point, hops=1, include_content=True)
    two = sdk.explore_connections(point, hops=2, include_content=True)
    assert {e["related_id"] for e in one} == {part}
    assert whole in {e["related_id"] for e in two}, (
        f"the 2-hop structural neighbour is missing at hops=2: {two!r}")
    deeper = next(e for e in two if e["related_id"] == whole)
    assert deeper["depth"] == 2
    # and the deeper entry states the edge's own endpoints rather than a
    # direction token relative to a node the payload does not name (#14852)
    assert deeper["direction"] is None
    assert {deeper["from"], deeper["to"]} == {whole, part}


# ── The disclosure rule is NOT opened by the wider arm ───────────────────

def test_a_source_payload_is_not_handed_to_the_expand_arm(sdk):
    """#3998/D30: the expand arm publishes what the profile arm publishes.

    A `:Source` may carry a stored `text`; neither arm may hand it back. The
    neighbour's identity (`url`) is the text this entry legitimately carries.
    """
    url = "doc://15097-payload-bearing.md"
    point = sdk._create_point("statement", "a claim with a payload-bearing source",
                             extractedFrom=url)["id"]
    # ⛔ #15735 — the neighbour is identified by its CANONICAL id now; the url
    # rides `related_content` (the entry's legitimate text). Reading the url out
    # of `related_id` was asserting the pre-slice-2 `id == url` shape.
    src_id = _graph(sdk).query(
        "MATCH (s:Source {url:$u}) "
        "SET s.text = $secret, s.content = $secret "
        "RETURN s.id",
        params={"u": url, "secret": "UNPUBLISHABLE-SOURCE-PAYLOAD"},
    ).result_set[0][0]
    entries = sdk.explore_connections(point, include_content=True)
    source_entries = [e for e in entries if e["related_id"] == src_id]
    assert source_entries, f"the Source neighbour vanished: {entries!r}"
    assert all("UNPUBLISHABLE-SOURCE-PAYLOAD" not in e["related_content"]
               for e in source_entries), (
        "the expand arm handed back a :Source's stored payload that every other "
        f"read path withholds: {source_entries!r}")
    assert url in source_entries[0]["related_content"]
