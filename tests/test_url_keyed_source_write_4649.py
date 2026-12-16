"""#4649 — a ``:Source`` named by its ``url`` is addressable through every door.

WHAT THIS SUITE IS FOR, after ``#15702`` slice 2 (``#15735``):

    ``id`` is minted once and never moves; ``url`` is a mutable LOOKUP property.

``#4649``'s class was "a url-only ``:Source`` (a node with NO ``id``) is
writable, not just readable": the read path addressed a ``:Source`` by ``url``
while the write paths matched ``Source {id:$id}`` only, so a url-keyed node was
a silent write loss. ``#15735`` removed the *cause* — every ``:Source`` a door,
a stub mint, a fold replay or a connector registers now carries an immutable
canonical ``id`` — but NOT the class: ``url`` is still how the public surface
and every pre-slice-2 journal NAME a source, so every door below must keep
resolving it. That is what these tests assert. They do NOT assert the retired
premise (that the node has no ``id``, that ``id == url``, or that the journal
carries the url as the record key) — pinning it would be pinning the design the
slice removed.

Two identity behaviours are separately pinned:

  * a door/stub/fold mint produces an OPAQUE canonical ``id`` (``src_…``) and
    keeps ``url`` as the lookup property, so a rename is an ordinary column
    patch on the graph and never a key move;
  * the RECORD's key is that canonical id, so a rebuild reproduces the node and
    its edges under the same identity instead of re-deriving a key.

The residual this suite does NOT paper over is pinned as a ``strict=True``
xfail and cited to its root: a source whose only creation carrier is a Point's
``extractedFrom`` is minted during ``rebuild_all``'s PASS 2, while
``EntityMutated`` folds run in pass 1b — the pass-ordering class consolidated at
**#5048** (see ``TestPassTwoMintOrderingResidual``).

Runnable with the docker lane:
  TORTOISE_DB_URI='docker://:falkordb@localhost:6379/tortoise_test_matrix' \\
    uv run pytest tests/test_url_keyed_source_write_4649.py -q
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import logging

import pytest

from tortoise.api import EventAPI
from tortoise.log import EventLog
from tortoise.sdk import TortoiseSDK

# The one journaled write-contract record type (#3299).
_REC = "EntityMutated"
# The fold's "I could not replay this mutation" marker (#3299 non-folded set).
_MISS = "fold matched no entity"


@pytest.fixture
def env(tmp_path):
    """(sdk, events_dir) with the JSONL journal wired (mirrors
    ``tests/test_entity_delete_rebuild.py``)."""
    events = tmp_path / "events"
    events.mkdir()
    sdk = TortoiseSDK(str(tmp_path / "urlkeyed.db"),
                      event_log_path=str(events / "events.jsonl"))
    yield sdk, events
    sdk.close()


def _rows(proj, cypher: str, **params):
    return proj.g.query(cypher, params=params or None).result_set


def _journal(events) -> list[dict]:
    return EventLog(str(events / "events.jsonl")).read_all()


def _mutations(events) -> list[dict]:
    return [e for e in _journal(events) if e.get("type") == _REC]


def _fold_warnings(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records
            if _MISS in r.getMessage()]


def _source(proj, url: str):
    """The ``:Source`` a caller names by ``url``: ``(id, status)``.

    ⛔ ``id`` is NOT ``None`` — since ``#15735`` every registered source carries
    an opaque canonical id, and this helper returns it so a caller can address
    the node the way the record does.
    """
    rows = _rows(proj, "MATCH (s:Source {url:$u}) RETURN s.id, s.status", u=url)
    assert rows, f"fixture did not mint the Source for {url!r}"
    return rows[0]


def _assert_canonical_id(node_id, url: str) -> None:
    """The mint produces an OPAQUE canonical id, and ``url`` stays the lookup.

    This is the shape ``#15735`` installed. Asserting it (rather than the
    retired ``id is None`` / ``id == url``) is what keeps a regression to
    url-as-identity from passing this suite.
    """
    assert isinstance(node_id, str) and node_id, node_id
    assert node_id != url, (
        f"the :Source for {url!r} is keyed on its url ({node_id!r}) — url is "
        "the LOOKUP property since #15735, not the identity")
    assert not str(node_id).isdigit(), (
        "the internal FalkorDB handle leaked as the public id (#44)")


def _graph_shape(sdk) -> tuple[int, int]:
    """(node count, edge count) — a dry run must leave this untouched."""
    proj = sdk._get_proj()
    return (_rows(proj, "MATCH (n) RETURN count(n)")[0][0],
            _rows(proj, "MATCH ()-[r]->() RETURN count(r)")[0][0])


def _corpus_source(sdk, events, source_url: str, doc_id: str) -> None:
    """Create the corpus ``:Source`` the way the ingest route does.

    ``EventAPI.add_document`` emits the JOURNALED ``DocumentCreated`` (so a
    rebuild re-creates the document), and its projection apply reaches
    ``_upsert_document`` → ``link_source_to_entity(source_url or id, …,
    "Source")``. Unlike a ``create_source`` door, that route carries no
    caller-supplied id, so it exercises the FOLD's own mint — the population a
    replay meets before any ``EntityMutated`` row can be folded.
    """
    api = EventAPI(EventLog(str(events / "events.jsonl")),
                   initiated_by="extractor", agent_id="test",
                   projection=sdk._get_proj())
    api.add_document(doc_id, "Corpus Paper", document_kind="brief",
                     source_url=source_url, suppress_embedding=True)


# ══════════════════════════════════════════════════════════════════════════
# The premise — a source is NAMED by url even though its key is the id
# ══════════════════════════════════════════════════════════════════════════

class TestReadPathPremise:
    def test_get_entity_resolves_a_source_named_by_its_url(self, env):
        """A caller names a source by ``url`` (the public surface always has);
        the read path resolves it, and the node it lands on carries the opaque
        canonical id the write doors key on.

        Reachable because ``create_point``'s ``extractedFrom`` mints exactly
        that node through ``_link_source`` — a FOLD mint, not a door, so it is
        also the population a replay meets.
        """
        sdk, _ = env
        url = "https://example.com/report"
        sdk._create_point("statement", "the claim", extractedFrom=url)

        node_id, _status = _source(sdk._get_proj(), url)
        _assert_canonical_id(node_id, url)

        got = sdk.get_entity(url)
        assert got.get("url") == url, (
            "get_entity must resolve a source named by its url (the read path)")
        assert got.get("id") == node_id, (
            "get_entity returned a node under a different identity than the "
            "one the mint stamped")

    def test_a_door_registered_source_is_keyed_on_an_opaque_id(self, env):
        """The ``register_source`` door, for contrast with the fold mint: the
        id is a MINTED canonical id (``src_…``), ``url`` is written beside it,
        and a url variant of the same spelling folds onto the ONE node.
        """
        sdk, _ = env
        url = "https://example.com/keyed"
        src = sdk.register_source(url, "document")
        assert src["url"] == url, src
        _assert_canonical_id(src["id"], url)

        variant = "HTTPS://Example.com/keyed/?utm_source=x#frag"
        again = sdk.register_source(variant, "document")
        assert again["id"] == src["id"], (
            "a url variant minted a second :Source identity — S0a/S0b is the "
            "lookup layer and must still fold the spellings onto one node")
        assert len(_rows(sdk._get_proj(),
                         "MATCH (s:Source {url:$u}) RETURN s.id", u=url)) == 1


# ══════════════════════════════════════════════════════════════════════════
# The NAVIGATION path must ROOT the source named by url (#5448)
# ══════════════════════════════════════════════════════════════════════════

class TestUrlKeyedSourceIsRootable:
    """#5448: `navigation._ROOT_BRANCHES` was a THIRD, id-only copy of the
    identity declaration (`_CANONICAL_ENTITY_ID_PROPS` +
    `_CANONICAL_ENTITY_SECONDARY_ID_PROPS`), so `entityProfile` /
    `tortoise_traverse` could not root a `:Source` named by its url — the very
    node the read path above resolves. Since #15735 the node HAS an id, so the
    url branch is the legacy/lookup arm (a pre-slice-2 journal, a raw producer
    node), and it must keep working: a caller addresses it the same way.
    """

    def test_entity_profile_roots_a_source_named_by_url(self, env):
        from tortoise.navigation import entityProfile

        sdk, _ = env
        url = "https://example.com/nav-root"
        point = sdk._create_point("statement", "the claim", extractedFrom=url)
        proj = sdk._get_proj()
        node_id, _ = _source(proj, url)

        profile = entityProfile(proj.db, proj.graph_name, url, hops=1)

        assert profile["entity"].get("url") == url, (
            "entityProfile returned an empty root for a source the read path "
            "resolves (#5448)")
        assert {n.get("id") for n in profile["connected"]["points"]} == {
            point["id"]}, (
            "the hop OFF the root must bind the root's OWN identity — the "
            "hardcoded `{id:$eid}` hop left the neighbourhood empty (#5448)")
        assert profile["entity"].get("id") == node_id, profile["entity"]

    def test_tortoise_traverse_roots_a_source_named_by_url(self, env):
        from tortoise.navigation import tortoise_traverse

        sdk, _ = env
        url = "https://example.com/nav-root"
        point = sdk._create_point("statement", "the claim", extractedFrom=url)
        proj = sdk._get_proj()
        node_id, _ = _source(proj, url)

        result = tortoise_traverse(proj.db, proj.graph_name, url, max_hops=1)

        assert result["entity"].get("url") == url, (
            "tortoise_traverse returned an empty root for a source named by "
            "its url (#5448)")
        assert {n["node"].get("id") for n in result["nodes"]} == {
            point["id"]}, (
            "tortoise_traverse must reach the root's neighbour by the root's "
            "own identity key")
        assert result["entity"].get("id") == node_id


# ══════════════════════════════════════════════════════════════════════════
# The source is visible as a NEIGHBOUR (#8538)
# ══════════════════════════════════════════════════════════════════════════

class TestUrlKeyedSourceIsVisibleAsNeighbour:
    """#8538: the NEIGHBOUR-side sibling of #5448. The hop's dedupe filter was
    `NOT m.id IN $visited`, which evaluates to NULL — hence false in Cypher's
    WHERE — for a `:Source` that carried no id, so the ENGINE dropped the row:
    the node existed, the edge existed, `get_entity(url)` resolved it, and
    navigation never surfaced it as a neighbour. Both halves are pinned: the
    filter must not key on `m.id` alone, and the BFS must bind the identity key
    the discovered node actually carries.
    """

    URL = "https://example.com/nav-neighbour"

    def test_entity_profile_sees_the_source_as_a_neighbour(self, env):
        from tortoise.navigation import entityProfile

        sdk, _ = env
        point = sdk._create_point("statement", "the claim",
                                  extractedFrom=self.URL)
        proj = sdk._get_proj()
        node_id, _ = _source(proj, self.URL)

        profile = entityProfile(proj.db, proj.graph_name, point["id"], hops=1)
        neighbours = [n for ns in profile["connected"].values() for n in ns]

        assert [n.get("url") for n in neighbours] == [self.URL], (
            "the extractedFrom source is invisible as a neighbour (#8538)")
        assert neighbours[0]["_relationship"] == "extractedFrom"
        assert neighbours[0]["id"] == node_id

    def test_tortoise_traverse_sees_the_source_as_a_neighbour(self, env):
        from tortoise.navigation import tortoise_traverse

        sdk, _ = env
        point = sdk._create_point("statement", "the claim",
                                  extractedFrom=self.URL)
        proj = sdk._get_proj()

        result = tortoise_traverse(proj.db, proj.graph_name, point["id"],
                                   max_hops=1)

        assert [(n["node"].get("url"), n["relationship"])
                for n in result["nodes"]] == [(self.URL, "extractedFrom")], (
            "tortoise_traverse did not surface the source (#8538)")

    def test_the_surfaced_id_is_the_canonical_id_and_is_addressable(self, env):
        """The read-surface decision #8538 asks for: the surfaced `id` is the
        node's PUBLIC identity — its canonical id since #15735 — never the
        internal FalkorDB numeric handle (#44), and it is addressable: feeding
        it back to the read path resolves the same node.
        """
        from tortoise.navigation import tortoise_traverse

        sdk, _ = env
        point = sdk._create_point("statement", "the claim",
                                  extractedFrom=self.URL)
        proj = sdk._get_proj()
        node_id, _ = _source(proj, self.URL)

        node = tortoise_traverse(proj.db, proj.graph_name, point["id"],
                                 max_hops=1)["nodes"][0]["node"]

        assert node["id"] == node_id, node
        assert not str(node["id"]).isdigit(), (
            "the internal FalkorDB handle leaked as the public id (#44)")
        assert sdk.get_entity(node["id"]).get("url") == self.URL, (
            "the surfaced id is not addressable through the read path")

    def test_a_hop_through_the_source_reaches_its_other_neighbour(self, env):
        """The SECOND half of #8538, and the one a filter-only fix misses. A
        DISCOVERED node's next hop must bind the key its identity came from.
        Graph: Point -[extractedFrom]-> Source -[related]-> Point2. The far
        Point is reached ONLY if the frontier carried the Source's own identity
        key; assuming `id` on a node that has none left the far Point
        invisible.
        """
        from tortoise.navigation import entityProfile, tortoise_traverse

        sdk, _ = env
        point = sdk._create_point("statement", "the claim",
                                  extractedFrom=self.URL)
        far = sdk._create_point("statement", "beyond the source")
        proj = sdk._get_proj()
        assert proj.create_edge(self.URL, far["id"], "related") is True

        profile = entityProfile(proj.db, proj.graph_name, point["id"], hops=2)
        reached = {n.get("id")
                   for ns in profile["connected"].values() for n in ns}
        assert far["id"] in reached, (
            "the hop through the source bound the wrong identity key — its "
            "neighbour is unreachable (#8538)")

        nodes = tortoise_traverse(proj.db, proj.graph_name, point["id"],
                                  max_hops=2)["nodes"]
        assert {n["node"].get("id") for n in nodes} == {
            _source(proj, self.URL)[0], far["id"]}, nodes

    def test_the_root_carries_the_same_public_identity_as_a_neighbour(self, env):
        """Both sides of the hop carry ONE addressable identity: the root bag's
        `id` is the node's canonical id, exactly what a discovered neighbour
        carries — not an omitted id, and not the internal handle.
        """
        from tortoise.navigation import entityProfile

        sdk, _ = env
        sdk._create_point("statement", "the claim", extractedFrom=self.URL)
        proj = sdk._get_proj()
        node_id, _ = _source(proj, self.URL)

        root = entityProfile(proj.db, proj.graph_name, self.URL,
                             hops=1)["entity"]

        assert root.get("id") == node_id, root
        assert not str(root["id"]).isdigit(), (
            "the internal FalkorDB handle leaked as the root's id (#44)")


# ══════════════════════════════════════════════════════════════════════════
# The write doors resolve a source NAMED by url
# ══════════════════════════════════════════════════════════════════════════

class TestUrlKeyedSourceIsWritable:
    def test_update_writes_a_source_named_by_url_and_journals(self, env):
        """``#4649``'s own defect, still a live contract: the public surface
        names a source by its url, so the update door must resolve it, write it,
        return the UPDATED node, and journal the mutation under the node's
        CANONICAL id — the key a replay folds on.
        """
        sdk, events = env
        url = "https://example.com/report"
        sdk._create_point("statement", "the claim", extractedFrom=url)
        node_id, _ = _source(sdk._get_proj(), url)

        returned = sdk.update_knowledge(url, status="retired")

        assert _source(sdk._get_proj(), url)[1] == "retired", (
            "update_knowledge on a source named by its url wrote nothing — the "
            "stored node is unchanged while the call reported success (#4649)")
        assert returned.get("status") == "retired", (
            "the returned node must be the updated one — returning the "
            "pre-write node is the silent-success signature")
        recs = [r for r in _mutations(events) if r.get("id") == node_id]
        assert recs and recs[0]["label"] == "Source", (
            f"the write must journal an {_REC} label='Source' record under the "
            f"node's canonical id {node_id!r}; got {recs!r}")
        assert recs[0]["op"] == "restatus" and recs[0]["state"] == {
            "status": "retired"}, recs[0]

    def test_the_consolidated_update_entry_point_routes_by_url(self, env):
        """``SDK.update()`` is the canonical entry (epic #888 W2). Pre-#4649 it
        resolved WITHOUT ``by_url`` and returned ``{}``; the failing value is
        the empty return / unchanged ``status``."""
        sdk, _ = env
        url = "https://example.com/report"
        sdk._create_point("statement", "the claim", extractedFrom=url)

        returned = sdk._update(url, status="retired")

        assert returned, "update() must resolve a source named by its url"
        assert _source(sdk._get_proj(), url)[1] == "retired"

    def test_a_rekeying_update_returns_the_node_at_its_new_address(self, env):
        """The return must resolve through the address the write LEAVES
        BEHIND. `update()`/`get_entity` document `{}` as "unknown id, nothing
        written", so returning it for a write that landed and was journalled is
        the success/no-op ambiguity #4649 removes — merely inverted: the caller
        cannot tell "updated and re-keyed" from "no such id".

        ⛔ #15735 is what makes this a plain column patch: the re-key moves the
        LOOKUP property, and the node's canonical id does not move with it.
        """
        sdk, events = env
        proj = sdk._get_proj()
        old = "https://corpus.example.com/ret-before"
        new = "https://corpus.example.com/ret-after"
        _corpus_source(sdk, events, old, "doc_ret")
        node_id, _ = _source(proj, old)

        returned = sdk.update_knowledge(old, url=new)

        assert returned.get("url") == new, (
            "a re-keying update returned the no-write sentinel for a write "
            f"that landed: {returned!r}")
        assert _rows(proj, "MATCH (s:Source {url:$u}) RETURN s.url", u=new), (
            "the write itself must land at the new address")
        assert _rows(proj, "MATCH (s:Source {url:$u}) RETURN s.id",
                     u=new)[0][0] == node_id, (
            "a url re-key moved the node's canonical id — url is the LOOKUP "
            "property since #15735")

    def test_delete_finds_and_removes_a_source_named_by_url(self, env):
        """The delete door resolves by url, removes the node, and journals the
        delete under the canonical id — a delete that journals the url
        re-applies to nothing on replay."""
        sdk, events = env
        url = "https://example.com/report"
        sdk._create_point("statement", "the claim", extractedFrom=url)
        proj = sdk._get_proj()
        node_id, _ = _source(proj, url)

        assert sdk._delete(url) is True, (
            "delete() must find a source named by its url (#4649)")
        assert not _rows(proj, "MATCH (s:Source {url:$u}) RETURN s.url", u=url)

        recs = [r for r in _mutations(events)
                if r.get("id") == node_id and r.get("op") == "delete"]
        assert recs and recs[0]["label"] == "Source", (
            f"the delete must journal an {_REC} op=delete label='Source' "
            f"record under the canonical id {node_id!r}; got {recs!r}")

    def test_delete_entity_also_finds_a_source_named_by_url(self, env):
        """The entity-scoped door (``delete_entity`` → ``_delete_entity``) is
        the implementation both entry points reach; it must honour the same
        OR-set. Failing value: ``False`` + the surviving node."""
        sdk, _ = env
        url = "https://example.com/report"
        sdk._create_point("statement", "the claim", extractedFrom=url)

        assert sdk._delete_entity__svc(url) is True
        assert not _rows(sdk._get_proj(),
                         "MATCH (s:Source {url:$u}) RETURN s.url", u=url)


# ══════════════════════════════════════════════════════════════════════════
# Public-surface sharing (mcp_server delete preview) — no under-reporting
# ══════════════════════════════════════════════════════════════════════════

class TestDeletePreviewAgreesWithTheWriter:
    def test_preview_counts_a_source_named_by_url(self, env):
        """(1) Failing value is ``nodes_removed`` (0 pre-#4649) while the
        writer WOULD delete 1 node; (2) the extractedFrom stub. The preview must
        not under-report the blast radius — that is the dangerous direction
        (see ``mcp_server._preview_delete_entity``)."""
        from tortoise.mcp_server import _preview_delete_entity

        sdk, _ = env
        url = "https://example.com/report"
        sdk._create_point("statement", "the claim", extractedFrom=url)

        preview = _preview_delete_entity(sdk, url)
        assert preview["nodes_removed"] == 1, preview
        assert preview["found"] is True, preview

    def test_the_delete_dispatcher_previews_the_source(self, env):
        """The DISPATCHER behind the canonical destructive tool
        (``tortoise_delete(dry_run=True)`` → ``_preview_delete``), not just the
        leaf preview. It resolves the label itself, so it needs the same
        ``by_url`` the writer got — otherwise it reports ``found=False`` for a
        node ``sdk.delete`` deletes (a dry run that lies on an irreversible
        op), while the (already OR-set-aware) leaf preview disagrees.
        """
        from tortoise.mcp_server import _preview_delete, _preview_delete_entity

        sdk, _ = env
        url = "https://example.com/report"
        sdk._create_point("statement", "the claim", extractedFrom=url)
        before = _graph_shape(sdk)

        preview = _preview_delete(sdk, url)

        assert preview["found"] is True, (
            "tortoise_delete(dry_run=True) reported the source as absent while "
            "sdk.delete(url) deletes it — the dispatcher resolves without "
            "by_url (#4649)")
        assert preview["nodes_removed"] == 1, preview
        assert preview["nodes_removed"] == _preview_delete_entity(
            sdk, url)["nodes_removed"], (
            "the dispatcher and the leaf preview must agree on the blast radius")
        assert _graph_shape(sdk) == before, "a dry run must never write"

    def test_preview_does_not_underreport_a_multilabel_source(self, env):
        """The fall-through must be the WRITER's, not "did this key match
        anything". `_delete_entity` breaks on the DETACH DELETE's count, so a
        primary key whose only match was ALREADY removed by an earlier label
        returns 0 and falls through to the secondary key. A preview that
        breaks on a raw match stops one label early.

        Graph: `(:Object:Source {id:X})` plus a DISTINCT `(:Source {url:X})`.
        The writer deletes BOTH (Object/id takes the first, Source/id returns 0
        because it is gone, Source/url takes the second).

        (1) Failing value is `nodes_removed == 1` where the writer removes 2 —
        an UNDER-report, the dangerous direction on an irreversible op;
        (2) reachable in the fixture, stated honestly: the `:Source` is the
        `extractedFrom` stub (production-minted), while the multi-label node is
        CONSTRUCTED here because this test needs a NON-Point multi-label node
        (`_preview_delete_entity`'s own `:Point:Object` example;
        `tests/test_hosted_backup.py:223`'s `:Point:Source`), and the `:Point`
        variant would route the dispatcher to `_preview_delete_point` rather
        than the entity preview under test.
        """
        from tortoise.mcp_server import _preview_delete, _preview_delete_entity

        sdk, _ = env
        proj = sdk._get_proj()
        addr = "https://example.com/multilabel"
        sdk._create_point("statement", "the claim", extractedFrom=addr)
        proj.g.query("CREATE (n:Object:Source {id:$v})", params={"v": addr})

        nodes_before = _graph_shape(sdk)[0]
        preview = _preview_delete(sdk, addr)

        assert preview["nodes_removed"] == 2, (
            "the dispatcher preview under-reported the blast radius: the "
            "writer removes the multi-label node AND the extractedFrom "
            f"source, the preview claimed {preview['nodes_removed']} (#4649)")
        assert _preview_delete_entity(sdk, addr)["nodes_removed"] == 2, (
            "the leaf preview stops one label early — its fall-through is "
            "gated on a raw match, not on the key having CONTRIBUTED a node")

        # Ground truth: the preview must equal the writer's own node delta.
        assert sdk._delete(addr) is True
        assert nodes_before - _graph_shape(sdk)[0] == preview["nodes_removed"], (
            "the dry run and the write disagree on the blast radius")


# ══════════════════════════════════════════════════════════════════════════
# The fold honours the same OR-set (replay parity)
# ══════════════════════════════════════════════════════════════════════════

class TestFoldHonoursTheOrSet:
    def test_state_fold_matches_a_legacy_url_only_source(self, env):
        """A PRE-#15735 journal names a source by its url alone, and the node a
        replay meets for such a line carries no id (nothing recorded one). The
        fold must still match it by url — the labelled legacy arm — or the
        mutation is silently dropped on rebuild.

        (1) Failing value is the fold's return count (0 pre-#4649) and the
        unmet ``status``; (2) the fixture creates that legacy node directly,
        which is the shape a pre-slice-2 replay materialises.
        """
        sdk, _ = env
        proj = sdk._get_proj()
        proj.g.query("CREATE (:Source {url:'u-only'})")

        matched = proj._fold_entity_mutation({
            "type": _REC, "op": "restatus", "label": "Source",
            "id": "u-only", "state": {"status": "retired"},
        })

        assert matched == 1, "the state fold must match by url, not only by id"
        assert _source(proj, "u-only")[1] == "retired"

    def test_scoped_delete_fold_matches_a_legacy_url_only_source(self, env):
        """(1) Failing value is the deleted-row count (0 pre-#4649); (2) same
        directly-created legacy node."""
        sdk, _ = env
        proj = sdk._get_proj()
        proj.g.query("CREATE (:Source {url:'u-only'})")

        assert proj._delete_entity_by_id("u-only", "Source") == 1
        assert not _rows(proj, "MATCH (s:Source {url:'u-only'}) RETURN s.url")

    def test_a_fold_minted_source_survives_rebuild_with_its_mutation(
            self, env, caplog):
        """The fold-minted source — ``DocumentCreated``'s corpus ``:Source``,
        which no door created — must (a) carry a DETERMINISTIC canonical id, so
        a replay reproduces it instead of deriving a new one, and (b) hold a
        journalled mutation across ``rebuild_all``.

        A random mint here would make live and replay disagree about the
        identity; the id is a pure function of the canonical url precisely so
        they cannot (#3590 D9).
        """
        sdk, events = env
        proj = sdk._get_proj()
        url = "https://corpus.example.com/paper"
        _corpus_source(sdk, events, url, "doc_1")
        node_id, _ = _source(proj, url)
        _assert_canonical_id(node_id, url)

        sdk.update_knowledge(url, status="retired")
        assert _source(proj, url)[1] == "retired"

        caplog.clear()
        with caplog.at_level(logging.WARNING):
            proj.rebuild_all(str(events), confirm_destructive=True)

        assert _fold_warnings(caplog) == [], (
            f"a valid journal produced a fold-miss: {_fold_warnings(caplog)}")
        assert _source(proj, url)[1] == "retired", (
            "rebuild_all reverted a journaled mutation of a fold-minted source")
        assert _source(proj, url)[0] == node_id, (
            "rebuild_all reproduced the source under a DIFFERENT id — the fold "
            "mint is not deterministic")

    def test_delete_of_a_fold_minted_source_survives_rebuild(
            self, env, caplog):
        """The delete half of the same shape: (1) failing value is the
        resurrected node after rebuild; (2) reachable via the journaled
        ``DocumentCreated`` corpus source."""
        sdk, events = env
        proj = sdk._get_proj()
        url = "https://corpus.example.com/paper2"
        _corpus_source(sdk, events, url, "doc_2")

        assert sdk._delete(url) is True
        assert not _rows(proj, "MATCH (s:Source {url:$u}) RETURN s.url", u=url)

        caplog.clear()
        with caplog.at_level(logging.WARNING):
            proj.rebuild_all(str(events), confirm_destructive=True)

        assert _fold_warnings(caplog) == [], _fold_warnings(caplog)
        assert not _rows(proj, "MATCH (s:Source {url:$u}) RETURN s.url", u=url), (
            "the deleted corpus source resurrected on rebuild_all")


# ══════════════════════════════════════════════════════════════════════════
# The journalled state is read in the SAME statement as the write
# ══════════════════════════════════════════════════════════════════════════

class TestTheStateReadBackIsTheSameStatement:
    """``url`` is a WRITABLE prop. The ``name`` branch of ``_update_entity``
    wrote and then read the journalled state back with a SEPARATE ``MATCH`` by
    the key that matched; when the same call re-keys the node, that second query
    runs AFTER the ``SET`` and misses, so the write lands and NO ``EntityMutated``
    record is emitted at all — ``rebuild_all`` then silently reverts the
    ``url``, and there is no fold-miss warning because there is no record to
    miss. The generic branch below it already applied and read in ONE statement.
    """

    def test_a_name_update_that_rekeys_a_source_still_journals(self, env):
        """(1) Failing values are `len(records) == 0` and the reverted `url`
        after rebuild; (2) reachable via the JOURNALED corpus source, so the
        node exists at fold time and the missing record is the ONLY defect (a
        pass-2-minted stub would confuse this with the #5048 residual).
        """
        sdk, events = env
        proj = sdk._get_proj()
        old = "https://corpus.example.com/rekey-before"
        new = "https://corpus.example.com/rekey-after"
        _corpus_source(sdk, events, old, "doc_rekey")
        node_id, _ = _source(proj, old)

        sdk.update_knowledge(old, name="Renamed", url=new)

        recs = [r for r in _mutations(events) if r.get("label") == "Source"]
        assert recs, (
            "the `name` branch re-keyed the node (url is a writable prop on the "
            "identity itself) and journalled NOTHING — a separate post-write "
            "read-back by the old url cannot find the re-keyed node (#4649)")
        assert recs[0]["id"] == node_id, recs[0]
        assert recs[0]["state"]["url"] == new
        assert recs[0]["state"]["name"] == "Renamed"

        proj.rebuild_all(str(events), confirm_destructive=True)
        assert _rows(proj, "MATCH (s:Source {url:$u}) RETURN s.id, s.canonicalUrl", u=new) == [
            [node_id, new]
        ], "rebuild_all lost the Source identity or the new canonical URL"
        # ⛔ #3590: the same record must carry the NAME half too — a rename is a
        # state write on the stable identity, so a record that shipped only the
        # url would rebuild the re-key and silently lose the new name.
        assert _rows(proj, "MATCH (s:Source {url:$u}) RETURN s.name", u=new) \
            == [["Renamed"]], (
            "rebuild_all reverted the rename the same record claims to carry")


# ══════════════════════════════════════════════════════════════════════════
# No regression on the shapes the OR-set touches
# ══════════════════════════════════════════════════════════════════════════

class TestNoRegressionOnExistingShapes:
    def test_one_mutation_journals_one_record(self, env):
        """A door-registered source is reachable by BOTH its id and its url, so
        the match loop must journal the mutation exactly ONCE — a double write
        would emit TWO records (and the fold would apply twice)."""
        sdk, events = env
        url = "https://example.com/keyed"
        src = sdk.register_source(url, "document")

        sdk.update_knowledge(url, status="retired")

        recs = [r for r in _mutations(events) if r.get("id") == src["id"]]
        assert len(recs) == 1, (
            f"one mutation must journal ONE record, got {recs!r}")
        assert _source(sdk._get_proj(), url)[1] == "retired"

    def test_one_delete_journals_one_record(self, env):
        """Same shape on the delete path — a double ``DETACH DELETE`` would
        journal two delete records."""
        sdk, events = env
        url = "https://example.com/keyed"
        src = sdk.register_source(url, "document")

        assert sdk._delete(url) is True
        recs = [r for r in _mutations(events)
                if r.get("id") == src["id"] and r.get("op") == "delete"]
        assert len(recs) == 1, recs

    def test_an_absent_id_is_still_a_silent_no_op(self, env):
        """The pre-existing contract the fix must not break: an id that
        resolves nowhere performs no write, journals nothing, and does not
        raise (the OR-set widening must not make a miss an error).

        (1) Failing value is a raised exception / a phantom record; (2) the id
        is simply absent from an otherwise populated graph."""
        sdk, events = env
        sdk._create_point("statement", "an unrelated claim")

        assert sdk.update_knowledge("no-such-id", status="retired") == {}
        assert sdk._update("no-such-id", status="retired") == {}
        assert sdk._delete("no-such-id") is False
        assert _mutations(events) == []

    def test_point_update_still_journals_only_the_annotator_dim(self, env):
        """The Point branch (status/annotator) is untouched by the OR-set
        widening — a Point has one identity key. (1) Failing value is a
        missing ``PointRevised`` or a stray Source record; (2) a Point with no
        Source linkage."""
        sdk, events = env
        pt = sdk._create_point("statement", "claim", annotator_bias=0.5)
        pid = pt["id"]

        sdk.update_knowledge(pid, annotator_bias=0.77)

        assert _rows(sdk._get_proj(),
                     "MATCH (p:Point {id:$i}) RETURN p.annotator_bias",
                     i=pid)[0][0] == 0.77
        assert [r for r in _mutations(events) if r.get("label") == "Source"] == []


# ══════════════════════════════════════════════════════════════════════════
# The write OR-set and the READ router cannot drift
# ══════════════════════════════════════════════════════════════════════════

class TestIdentityTablesCannotDrift:
    def test_the_read_router_covers_every_write_identity_key(self, env):
        """Every key in the write OR-set must have an ENABLED read branch, or
        the silent no-op this issue fixed is rebuilt for the new key: the
        writers (and both folds) would match it while `sdk.update`/`delete`
        resolution could not route to the node.

        (1) The failing state is a declared write-identity key that
        `_resolve_entity(..., by_url=True)` cannot return; (2) reachability is
        by construction — the loop iterates the DECLARED tables
        (`_CANONICAL_ENTITY_ID_PROPS` + `_CANONICAL_ENTITY_SECONDARY_ID_PROPS`)
        and the fixture creates one minimal node per declared key.
        """
        from tortoise.projection import (
            _CANONICAL_ENTITY_ID_PROPS,
            _CANONICAL_ENTITY_SECONDARY_ID_PROPS,
        )

        sdk, _ = env
        proj = sdk._get_proj()
        declared = (*_CANONICAL_ENTITY_ID_PROPS,
                    *_CANONICAL_ENTITY_SECONDARY_ID_PROPS)
        assert ("Source", "url") in declared, (
            "the Source/url lookup this suite pins is no longer declared")
        assert ("Source", "id") in declared, (
            "#15735 moved Source's canonical key to `id` — the primary row "
            "must be declared")
        for i, (label, prop) in enumerate(declared):
            value = f"route-probe-{i}"
            proj.g.query(f"CREATE (n:{label} {{{prop}:$v}})",
                         params={"v": value})
            resolved = proj._resolve_entity(value, by_id=True, by_eventId=True,
                                            by_url=True)
            assert any(r["label"] == label and r["key"] == prop
                       for r in resolved), (
                f"the write/fold identity ({label}, {prop}) has no enabled "
                f"read branch — a write to it would silently no-op (#4649)")


# ══════════════════════════════════════════════════════════════════════════
# The residual this fix does NOT close — pinned, cited, and LOUD
# ══════════════════════════════════════════════════════════════════════════

class TestPassTwoMintOrderingResidual:
    """A source whose ONLY creation carrier is a Point's ``extractedFrom`` is
    re-minted during ``rebuild_all``'s PASS 2 (``_upsert_point_edges`` →
    ``_link_source``), while ``EntityMutated`` records fold in pass 1b — so the
    fold runs before the node exists and the mutation/delete is lost on replay.
    Same root as the ``EntityLinked`` deferral (#3664) and the pass-ordering
    class consolidated at **#5048** ("Ordered. the folds consume a monotonic
    sequence in order; deferred, order-insensitive sweeps are removed").

    ⛔ ``#15735`` makes the id agree across live and replay (the stub's mint is
    deterministic), so this is no longer an IDENTITY divergence — the node comes
    back under the same key. It is a LOSS of the journalled state, and the fold
    still emits its ``fold matched no entity`` warning, so it is disclosed, not
    silent. These pins are ``strict=True``: closing #5048 XPASSes them, which
    FAILS the suite on purpose so the xfail cannot be forgotten.
    """

    @pytest.mark.xfail(strict=True, reason=(
        "#5048 — rebuild_all pass ordering: a pass-2-minted source does not "
        "exist when the pass-1b EntityMutated fold runs"))
    def test_update_of_a_pass2_minted_source_survives_rebuild(self, env):
        """(1) Failing value is the reverted ``status`` after ``rebuild_all``;
        (2) the fixture is the ``extractedFrom`` stub — the shape whose only
        creation carrier is pass 2."""
        sdk, events = env
        url = "https://example.com/report"
        sdk._create_point("statement", "the claim", extractedFrom=url)
        sdk.update_knowledge(url, status="retired")

        sdk._get_proj().rebuild_all(str(events), confirm_destructive=True)

        assert _source(sdk._get_proj(), url)[1] == "retired"

    @pytest.mark.xfail(strict=True, reason=(
        "#5048 — rebuild_all pass ordering: the delete fold runs in pass 1b, "
        "before pass 2 re-mints the extractedFrom stub, so the delete is lost"))
    def test_delete_of_a_pass2_minted_source_survives_rebuild(self, env):
        """(1) Failing value is the resurrected stub after ``rebuild_all``;
        (2) same ``extractedFrom``-stub fixture."""
        sdk, events = env
        url = "https://example.com/report"
        sdk._create_point("statement", "the claim", extractedFrom=url)
        assert sdk._delete(url) is True

        sdk._get_proj().rebuild_all(str(events), confirm_destructive=True)

        assert not _rows(sdk._get_proj(),
                         "MATCH (s:Source {url:$u}) RETURN s.url", u=url)

    def test_the_pass2_gap_is_loud_not_silent(self, env, caplog):
        """The residual above must not be a second silent loss: the fold emits
        its ``fold matched no entity`` warning, naming the identity it could
        not replay, so a journaled mutation the fold could not apply is
        disclosed, not silent.

        #3585 (P1-2) narrowed the FAIL-CLOSED record to labels the reference
        fold models. ``Source`` is not one (no ``SourceCreated`` shape in
        ``_ENTITY_CREATION``), so the graph fold no longer refuses this journal
        — refusing it made ``rebuild_all`` reject a journal
        ``check_consistency`` accepts. The warning is now the loud channel, so
        this pin asserts the warning rather than an exception.

        ⛔ The name it must carry is the CANONICAL ID, not the url: since
        ``#15735`` that is the key the record and the fold both address the node
        by, so it is the only value a reader could act on.
        """
        sdk, events = env
        url = "https://example.com/report"
        sdk._create_point("statement", "the claim", extractedFrom=url)
        node_id, _ = _source(sdk._get_proj(), url)
        sdk.update_knowledge(url, status="retired")

        caplog.clear()
        with caplog.at_level(logging.WARNING):
            sdk._get_proj().rebuild_all(str(events), confirm_destructive=True)

        assert "fold matched no entity" in caplog.text, (
            "the pass-2 ordering gap silently dropped a journaled mutation — "
            "the fold must name the misfold")
        assert node_id in caplog.text, (
            "the misfold warning must NAME the identity it could not replay "
            f"({node_id!r}); got: {caplog.text[-600:]}")
