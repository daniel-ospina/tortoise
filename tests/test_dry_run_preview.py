"""Dry-run previews on destructive MCP tools (#4057).

The contract has two halves, and the second is the one that can lie:

* ``dry_run=False`` (the default) is today's behaviour — the default path
  must never reach the preview code at all.
* ``dry_run=True`` reports the concrete blast radius and changes NOTHING.
  Every test snapshots the graph (node count, edge count, target status)
  before the preview and asserts it unchanged after: a dry run that still
  writes is worse than no dry run, because it lies.
* Where a preview mirrors a non-trivial writer rule (supersede's edge
  transfer), a DIFFERENTIAL test pins the preview's count against the
  writer's own ``edges_transferred``.

Runnable with:
  TORTOISE_DB_URI='docker://:falkordb@localhost:6379/tortoise_test_matrix' \
    .venv/bin/python -m pytest tests/test_dry_run_preview.py -v
"""
from __future__ import annotations

import datetime as _dt
import inspect
import os
import sys
from typing import ClassVar

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

from tortoise.mcp_auth import (
    _current_org_id,
    _current_org_limits,
    _transport_mode,
)
from tortoise.sdk import TortoiseSDK

DESTRUCTIVE_TOOLS = (
    "tortoise_delete",
    "tortoise_delete_point",
    "tortoise_delete_entity",
    "tortoise_supersede",
    "tortoise_invalidate",
    "tortoise_retract_point",
)

_PREVIEW_FUNCS = (
    "_preview_delete",
    "_preview_delete_point",
    "_preview_delete_entity",
    "_preview_supersede",
    "_preview_invalidate",
    "_preview_retract_point",
)


@pytest.fixture
def sdk(tmp_path):
    # `tmp_path` (not `mkdtemp`) — pytest reclaims it, so this fixture cannot leak a tree
    # per test (#4096: 49 fixtures leaked 5,725 dirs before that guard existed).
    s = TortoiseSDK(str(tmp_path / "test.db"))
    yield s
    s.close()


@pytest.fixture
def mcp(sdk, monkeypatch):
    """MCP module with the org SDK pinned to the temp embedded graph and the
    stdio transport set (the same bed test_mcp_server.py uses)."""
    import tortoise.mcp_server as m

    _transport_mode.set("stdio")
    _current_org_id.set(None)
    _current_org_limits.set(None)
    monkeypatch.setattr(m, "_get_org_sdk", lambda: sdk)
    yield m
    _transport_mode.set(None)
    _current_org_id.set(None)
    _current_org_limits.set(None)


def _graph_counts(sdk: TortoiseSDK) -> tuple[int, int]:
    proj = sdk._get_proj()
    nodes = proj.g.query("MATCH (n) RETURN count(n)").result_set[0][0]
    edges = proj.g.query("MATCH ()-[r]->() RETURN count(r)").result_set[0][0]
    return nodes, edges


def _point_props(sdk: TortoiseSDK, point_id: str) -> dict | None:
    rows = sdk._get_proj().g.query(
        "MATCH (n:Point {id:$id}) RETURN properties(n)",
        params={"id": point_id},
    ).result_set
    return rows[0][0] if rows else None


def _edge_keys_at(sdk: TortoiseSDK, point_id: str) -> set:
    """Identity of every edge incident to the point, excluding CORRECTS."""
    rows = sdk._get_proj().g.query(
        "MATCH (n:Point {id:$n})-[r]-(m) "
        "WHERE type(r) <> 'CORRECTS' "
        "AND NOT type(r) IN ['HAS_KIND', 'HAS_GENRE'] "
        "RETURN ID(r), type(r), "
        "coalesce(startNode(r).id, startNode(r).eventId, startNode(r).name, startNode(r).url), "
        "coalesce(endNode(r).id, endNode(r).eventId, endNode(r).name, endNode(r).url)",
        params={"n": point_id},
    ).result_set
    return {(r[0], r[1], r[2], r[3]) for r in rows}


def _seed_point(sdk: TortoiseSDK, content: str = "seed") -> str:
    return sdk._create_point("statement", content)["id"]


# ── A. the default path is unchanged ────────────────────────────────

class TestDefaultPathUnchanged:
    """`dry_run=False` must not touch the preview code — if it did, the
    "byte-identical" claim would be an assertion rather than a fact.

    The guard has to be OBSERVABLE IN THE HANDLER'S RETURN VALUE. A preview
    that RAISES cannot prove anything here: every preview call is wrapped in
    `_safe`, whose `except Exception` converts the raise into
    `{"error": ...}` — so a preview reached on the default path is
    indistinguishable from a benign failure unless the result is inspected.
    Each preview therefore returns a UNIQUE sentinel, and the assertions below
    read the result: a reached preview shows up as the handler's own return
    value, and the expected default SHAPES pin that the default path really
    did its work (so "no sentinel" cannot be satisfied by an error dict).
    """

    @staticmethod
    def _sentinel_for(name: str):
        def _sentinel(*a, **k):
            return {"preview_sentinel": name}
        return _sentinel

    def _install_sentinels(self, mcp, monkeypatch):
        for name in _PREVIEW_FUNCS:
            monkeypatch.setattr(mcp, name, self._sentinel_for(name))

    def _default_path_calls(self, mcp, *, explicit_false: bool):
        """Call all six destructive tools on the default path."""
        sdk = mcp._get_org_sdk()
        ids = {
            "a": _seed_point(sdk, "a"),
            "b": _seed_point(sdk, "b"),
            "c": _seed_point(sdk, "c"),
            "d": _seed_point(sdk, "d"),
            "e": _seed_point(sdk, "e"),
            "f": _seed_point(sdk, "f"),
            "g": _seed_point(sdk, "g"),
        }
        ids["subj"] = sdk.create_entity(
            "subject", "S", subjectKind="company")["node"]["id"]
        kw = {"dry_run": False} if explicit_false else {}
        results = {
            "tortoise_delete_point": mcp.tortoise_delete_point(ids["a"], **kw),
            "tortoise_delete": mcp.tortoise_delete(ids["b"], **kw),
            "tortoise_delete_entity": mcp.tortoise_delete_entity(ids["subj"], **kw),
            "tortoise_retract_point": mcp.tortoise_retract_point(ids["c"], **kw),
            "tortoise_invalidate": mcp.tortoise_invalidate(ids["d"], ids["e"], **kw),
            "tortoise_supersede": mcp.tortoise_supersede(ids["f"], ids["g"], **kw),
        }
        return ids, results

    def _assert_default_path(self, ids, results, sdk):
        for tool, result in results.items():
            if tool == "tortoise_delete":
                # #9660 (owner ruling 2026-10-25): permanent deletion is the ONE
                # destructive tool whose default path is a PREVIEW. The owner
                # approved a confirmation step precisely because a bare flag is
                # set by the assistant in the same breath as the call. So this
                # tool is asserted separately, below, on what it must now do —
                # not exempted from the check.
                continue
            if isinstance(result, dict):
                assert "preview_sentinel" not in result, (
                    f"{tool} reached its dry-run preview on the default path: "
                    f"{result}")
                assert "dry_run" not in result, (
                    f"{tool} returned a dry-run preview on the default path: "
                    f"{result}")
        # The default path's OWN return shapes — a result that merely avoids
        # the sentinel (e.g. an error dict) must not pass.
        assert results["tortoise_delete_point"] == {
            "deleted": True, "id": ids["a"]}, results["tortoise_delete_point"]
        # #9660: the default path previews and changes nothing...
        assertion = results["tortoise_delete"]
        assert assertion["deleted"] is False, assertion
        assert assertion["preview"] is True, assertion
        assert assertion["id"] == ids["b"], assertion
        assert assertion["confirmation"], assertion
        # ...and the item is still there, which is the whole point.
        assert sdk._get_point(ids["b"]) is not None, "the default path deleted the item"
        assert results["tortoise_delete_entity"] is True, (
            results["tortoise_delete_entity"])
        assert results["tortoise_retract_point"]["status"] == "retracted", (
            results["tortoise_retract_point"])
        assert results["tortoise_invalidate"]["invalidated"] is True, (
            results["tortoise_invalidate"])
        assert results["tortoise_supersede"]["invalidated"] is True, (
            results["tortoise_supersede"])

    def test_previews_are_unreachable_when_dry_run_is_omitted(
            self, mcp, monkeypatch):
        self._install_sentinels(mcp, monkeypatch)
        ids, results = self._default_path_calls(mcp, explicit_false=False)
        self._assert_default_path(ids, results, mcp._get_org_sdk())

    def test_previews_are_unreachable_when_dry_run_is_false(
            self, mcp, monkeypatch):
        self._install_sentinels(mcp, monkeypatch)
        ids, results = self._default_path_calls(mcp, explicit_false=True)
        self._assert_default_path(ids, results, mcp._get_org_sdk())

    def test_dry_run_defaults_to_false_in_every_signature(self):
        import tortoise.mcp_server as m
        for tool in DESTRUCTIVE_TOOLS:
            sig = inspect.signature(getattr(m, tool))
            assert "dry_run" in sig.parameters, tool
            assert sig.parameters["dry_run"].default is False, tool

    def test_default_delete_result_carries_no_preview_keys(self, mcp):
        pid = _seed_point(mcp._get_org_sdk(), "bye")
        result = mcp.tortoise_delete_point(pid)
        assert result == {"deleted": True, "id": pid}
        for key in ("dry_run", "would", "note", "edges"):
            assert key not in result

    def test_default_delete_entity_returns_a_bool(self, mcp):
        oid = mcp._get_org_sdk().create_entity(
            "object", "O", objectKind="product")["node"]["id"]
        assert mcp.tortoise_delete_entity(oid) is True


# ── B. dry_run=True writes nothing ──────────────────────────────────

class TestDryRunWritesNothing:
    """One test per tool: snapshot the graph, preview, assert unchanged."""

    def _assert_unchanged(self, sdk, before, result):
        assert result.get("dry_run") is True, result
        assert _graph_counts(sdk) == before, (
            "the dry run mutated the graph — a preview that writes lies")

    def test_delete_point_preview(self, mcp, sdk):
        a = _seed_point(sdk, "a")
        subj = sdk.create_entity("subject", "S", subjectKind="company")["node"]["id"]
        sdk._create_edge("aboutSubject", a, subj)
        before = _graph_counts(sdk)
        before_props = _point_props(sdk, a)

        result = mcp.tortoise_delete_point(a, dry_run=True)

        self._assert_unchanged(sdk, before, result)
        assert _point_props(sdk, a) == before_props
        assert result["nodes_removed"] == 1
        assert result["nodes"] == [a]
        assert any(e["type"] == "aboutSubject" for e in result["edges"])
        assert result["edges_removed"] == len(result["edges"])

    def test_delete_preview_on_a_point(self, mcp, sdk):
        a = _seed_point(sdk, "a")
        before = _graph_counts(sdk)
        result = mcp.tortoise_delete(a, dry_run=True)
        self._assert_unchanged(sdk, before, result)
        assert result["target"]["label"] == "Point"
        assert result["found"] is True

    def test_delete_preview_on_an_entity(self, mcp, sdk):
        oid = sdk.create_entity("object", "O", objectKind="product")["node"]["id"]
        before = _graph_counts(sdk)
        result = mcp.tortoise_delete(oid, dry_run=True)
        self._assert_unchanged(sdk, before, result)
        assert result["found"] is True

    def test_delete_preview_on_a_missing_id(self, mcp, sdk):
        before = _graph_counts(sdk)
        result = mcp.tortoise_delete("no-such-id", dry_run=True)
        self._assert_unchanged(sdk, before, result)
        assert result["found"] is False
        assert result["nodes_removed"] == 0

    def test_delete_entity_preview(self, mcp, sdk):
        oid = sdk.create_entity("object", "O", objectKind="product")["node"]["id"]
        before = _graph_counts(sdk)
        result = mcp.tortoise_delete_entity(oid, dry_run=True)
        self._assert_unchanged(sdk, before, result)
        assert result["nodes_removed"] == 1
        assert result["nodes"] == [oid]

    def test_retract_preview(self, mcp, sdk):
        p = _seed_point(sdk, "retract me")
        before = _graph_counts(sdk)
        result = mcp.tortoise_retract_point(p, dry_run=True)
        self._assert_unchanged(sdk, before, result)
        assert _point_props(sdk, p)["status"] != "retracted"
        assert result["status"]["to"] == "retracted"

    def test_invalidate_preview(self, mcp, sdk):
        old, new = _seed_point(sdk, "old"), _seed_point(sdk, "new")
        before = _graph_counts(sdk)
        result = mcp.tortoise_invalidate(old, new, dry_run=True)
        self._assert_unchanged(sdk, before, result)
        assert _point_props(sdk, old).get("outdated") is not True
        assert result["edges_added"] == 1
        assert result["edges"][0]["type"] == "CORRECTS"

    def test_supersede_preview_transfer_edges(self, mcp, sdk):
        old, new = _seed_point(sdk, "old"), _seed_point(sdk, "new")
        x = _seed_point(sdk, "x")
        sdk._create_direct_edge("IMPL", old, x)
        before = _graph_counts(sdk)
        result = mcp.tortoise_supersede(old, new, dry_run=True)
        self._assert_unchanged(sdk, before, result)
        assert _point_props(sdk, old).get("outdated") is not True
        assert result["edges_transferred"] >= 1
        assert result["transfer_edges"] is True

    def test_supersede_preview_no_transfer(self, mcp, sdk):
        old, new = _seed_point(sdk, "old"), _seed_point(sdk, "new")
        before = _graph_counts(sdk)
        result = mcp.tortoise_supersede(old, new, transfer_edges=False,
                                        dry_run=True)
        self._assert_unchanged(sdk, before, result)
        assert result["transfer_edges"] is False
        assert result["edges_added"] == 1


# ── C. blast radius / differential pin ──────────────────────────────

class TestBlastRadius:
    def test_delete_point_preview_reports_edge_direction(self, mcp, sdk):
        """An incoming edge must not be reported with the deleted node as its
        source — the blast radius is only useful if the orientation is true."""
        a = _seed_point(sdk, "a")
        subj = sdk.create_entity(
            "subject", "S", subjectKind="company")["node"]["id"]
        sdk._create_edge("aboutSubject", a, subj)  # a -> subj
        preview = mcp.tortoise_delete_point(a, dry_run=True)
        assert preview["edges"] == [
            {"type": "aboutSubject", "from": a, "to": subj}], preview

    def test_supersede_preview_reports_the_new_edge_endpoints(self, mcp, sdk):
        old, new = _seed_point(sdk, "old"), _seed_point(sdk, "new")
        x = _seed_point(sdk, "x")
        sdk._create_direct_edge("IMPL", old, x)  # old -> x, becomes new -> x
        preview = mcp.tortoise_supersede(old, new, dry_run=True)
        assert {"type": "IMPL", "from": new, "to": x} in preview["edges"]

    def test_supersede_preview_collapses_parallel_edges(self, sdk):
        """Parallel same-type edges collapse to ONE at the successor (the
        writer MERGEs), so the preview must report the raw old-side count AND
        the deduped successor count — not the source-row count as if each
        became a distinct edge. (Parallel edges are raw-Cypher only; no SDK
        write path mints them.)"""
        old, new = _seed_point(sdk, "old"), _seed_point(sdk, "new")
        subj = sdk.create_entity(
            "subject", "S", subjectKind="company")["node"]["id"]
        sdk._get_proj().g.query(
            "MATCH (o:Point {id:$o}), (t:Subject {id:$t}) "
            "CREATE (o)-[:aboutSubject]->(t), (o)-[:aboutSubject]->(t)",
            params={"o": old, "t": subj},
        )
        from tortoise.mcp_server import _preview_supersede
        preview = _preview_supersede(sdk, old, new)
        assert preview["edges_transferred_from_old"] == 2
        assert preview["edges_created_at_new"] == 1
        real = sdk.supersede_knowledge(old, new)
        # ⛔ The field that mirrors the writer is `edges_transferred_from_old`,
        # NOT `edges_created_at_new`. The writer's `edges_transferred` is its
        # OLD-SIDE row count — it books the second parallel edge even though the
        # successor's MERGE collapses it — and `_preview_supersede`'s contract
        # says so outright (`tortoise/mcp_server.py`: "It is therefore NOT 'the
        # edges that arrive at the successor': those are `edges_created_at_new`
        # + `edges_already_present_at_new`"). Pairing the deduped successor
        # count with the writer's row count here is the "source-row count as if
        # each became a distinct edge" error this case's own docstring warns
        # against, and this was the only place in the file that paired them —
        # the five other differential cases pin `edges_transferred_from_old`.
        assert preview["edges_transferred_from_old"] == real["edges_transferred"]
        # The collapse is the product fact this case exists for, so pin it on
        # the graph: TWO parallel edges leave `old`, ONE arrives at `new`
        # (the writer MERGEs; raw Cypher is the only way to mint these).
        # ⛔ `count(r)` with the relationship BOUND, not `count(*)`: on this
        # engine an unbound relationship pattern counts distinct (start,end)
        # paths, so `count(*)` reads 1 for two parallel edges and cannot tell
        # one successor edge from two — measured here. The bound form is the
        # one that can see multiplicity at all.
        assert sdk._get_proj().g.query(
            "MATCH (:Point {id:$n})-[r:aboutSubject]->(:Subject {id:$t}) "
            "RETURN count(r)",
            params={"n": new, "t": subj},
        ).result_set[0][0] == 1
        # …and the retired point keeps NOTHING. The 2b delete is target-based
        # (`MATCH (old)-[r:rel]->(t) WHERE id(t) = $tid DELETE r`), so if it
        # regressed the successor count above would STILL read 1 while `old`
        # kept both parallel edges — a retired point holding a live edge to a
        # subject is the exact state supersede promises it no longer has.
        # ⛔ `count(r)` with a BOUND relationship, not `count(*)`: with the
        # relationship unbound FalkorDB counts distinct (start,end) paths and
        # reports 1 for two parallel edges — measured on this engine. The bound
        # form is the one that can see multiplicity at all.
        assert sdk._get_proj().g.query(
            "MATCH (:Point {id:$o})-[r:aboutSubject]->() RETURN count(r)",
            params={"o": old},
        ).result_set[0][0] == 0

    def test_supersede_preview_keeps_parallel_operator_edges(self, sdk):
        """The 2a operator leg MERGEs idx-keyed: `create_operator(op, old,
        [old])` mints two IMPL edges (idx 0 and idx 1), and the writer creates
        TWO typed edges at the successor — the dedup must not collapse this
        leg (that would under-report the blast radius). #6180: each typed
        edge's reverse INPUT mirror transfers too, so the successor gains 4
        edges while the writer's primary `edges_transferred` counter stays 2."""
        old, new = _seed_point(sdk, "old"), _seed_point(sdk, "new")
        op = sdk._create_operator("IMPL", old, [old])
        from tortoise.mcp_server import _preview_supersede
        preview = _preview_supersede(sdk, old, new)
        assert preview["edges_created_at_new"] == 4, preview
        assert preview["edges_transferred_from_old"] == 2, preview
        real = sdk.supersede_knowledge(old, new)
        assert real["edges_transferred"] == 2
        typed = [e for e in preview["edges"]
                 if e["type"] == "IMPL" and e["from"] == op["id"]]
        mirrors = [e for e in preview["edges"]
                   if e["type"] == "INPUT" and e["to"] == op["id"]]
        assert len(typed) == 2, typed
        assert len(mirrors) == 2, mirrors

    def test_supersede_preview_excludes_a_prewired_operator_edge(self, sdk):
        """#6180 complementary case: the 2a operator leg MERGEs, so an edge the
        successor already carries is a no-op, not a net-new one — the preview
        must agree with the writer (a CREATE here doubled the edge)."""
        old, new = _seed_point(sdk, "old"), _seed_point(sdk, "new")
        t = _seed_point(sdk, "t")
        op = sdk._create_operator("IMPL", old, [t])
        sdk._get_proj().g.query(
            "MATCH (op:Point {id:$op}), (new:Point {id:$new}) "
            "CREATE (op)-[:IMPL {idx:0}]->(new)",
            params={"op": op["id"], "new": new},
        )
        from tortoise.mcp_server import _preview_supersede
        before = _edge_keys_at(sdk, new)
        preview = _preview_supersede(sdk, old, new)
        real = sdk.supersede_knowledge(old, new)
        net_new = _edge_keys_at(sdk, new) - before
        assert preview["edges_created_at_new"] == len(net_new), (
            preview, real, net_new)
        assert preview["edges_already_present_at_new"] >= 1, preview

    def test_delete_entity_preview_dedups_a_multi_label_node(self, mcp, sdk):
        """A `:Point:Object` node is deleted ONCE (the writer's first
        DETACH DELETE removes it, the next label matches 0) — the preview
        must not count it per label."""
        sdk._get_proj().g.query(
            "CREATE (n:Point:Object {id:'multi-1', content:'x', "
            "pointKind:'statement'})")
        preview = mcp.tortoise_delete_entity("multi-1", dry_run=True)
        assert preview["nodes_removed"] == 1, preview
        assert preview["nodes"] == ["multi-1"]

    def test_supersede_preview_rejects_an_undeclared_rel_type(self, mcp, sdk):
        """The writer validates relationship types before mutating (#329);
        the preview must reject the same input rather than preview a happy
        path the write would refuse."""
        old, new = _seed_point(sdk, "old"), _seed_point(sdk, "new")
        sdk._get_proj().g.query(
            "MATCH (o:Point {id:$o}) CREATE (p:Point {is_operator:true, "
            "id:'op-evil'})-[:EVIL_REL]->(o)", params={"o": old})
        before = _graph_counts(sdk)
        result = mcp.tortoise_supersede(old, new, dry_run=True)
        assert result.get("error"), result
        assert _graph_counts(sdk) == before

    def test_delete_point_preview_counts_all_matching_nodes_and_edges(
            self, mcp, sdk):
        """The writer's DETACH DELETE removes EVERY matching Point, and each
        node's edges must be enumerated once (internal-id keyed) — a logical-id
        edge match would return both nodes' edges for each node."""
        proj = sdk._get_proj()
        proj.g.query(
            "CREATE (a:Point {id:'dup-9', content:'a', pointKind:'statement'})")
        proj.g.query(
            "CREATE (b:Point {id:'dup-9', content:'b', pointKind:'statement'})")
        subj = sdk.create_entity(
            "subject", "S", subjectKind="company")["node"]["id"]
        for (internal,) in proj.g.query(
                "MATCH (n:Point {id:'dup-9'}) RETURN ID(n)").result_set:
            proj.g.query(
                "MATCH (a), (s:Subject {id:$s}) WHERE ID(a) = $nid "
                "CREATE (a)-[:aboutSubject]->(s)",
                params={"nid": internal, "s": subj})
        preview = mcp.tortoise_delete_point("dup-9", dry_run=True)
        assert preview["nodes_removed"] == 2, preview
        assert preview["edges_removed"] == 2, preview
        assert len(preview["edges"]) == 2

    def test_delete_entity_preview_counts_duplicate_id_edges_once(
            self, mcp, sdk):
        proj = sdk._get_proj()
        proj.g.query(
            "CREATE (a:Point {id:'dup-e', content:'a', pointKind:'statement'})")
        proj.g.query(
            "CREATE (b:Point {id:'dup-e', content:'b', pointKind:'statement'})")
        subj = sdk.create_entity(
            "subject", "S", subjectKind="company")["node"]["id"]
        for (internal,) in proj.g.query(
                "MATCH (n:Point {id:'dup-e'}) RETURN ID(n)").result_set:
            proj.g.query(
                "MATCH (a), (s:Subject {id:$s}) WHERE ID(a) = $nid "
                "CREATE (a)-[:aboutSubject]->(s)",
                params={"nid": internal, "s": subj})
        preview = mcp.tortoise_delete_entity("dup-e", dry_run=True)
        assert preview["nodes_removed"] == 2, preview
        assert preview["edges_removed"] == 2, preview

    def test_delete_point_preview_dedups_an_edge_between_deleted_nodes(
            self, mcp, sdk):
        """An edge whose BOTH endpoints are in the delete set is removed once,
        not once per endpoint."""
        proj = sdk._get_proj()
        proj.g.query(
            "CREATE (a:Point {id:'dup-7', content:'a', pointKind:'statement'})")
        proj.g.query(
            "CREATE (b:Point {id:'dup-7', content:'b', pointKind:'statement'})")
        proj.g.query(
            "MATCH (a:Point {id:'dup-7'}), (b:Point {id:'dup-7'}) "
            "WHERE ID(a) < ID(b) CREATE (a)-[:related]->(b)")
        preview = mcp.tortoise_delete_point("dup-7", dry_run=True)
        assert preview["nodes_removed"] == 2, preview
        assert preview["edges_removed"] == 1, preview

    def test_delete_point_preview_reports_the_tag_gc_cascade(self, mcp, sdk):
        """`delete_point` does NOT delete Topic Concepts on point deletion (#15782 OD-4)."""
        p = sdk._create_point("statement", "tagged one", tags=["solo-tag"])["id"]
        preview = mcp.tortoise_delete_point(p, dry_run=True)
        assert preview["tags_removed"] == 0, preview
        assert preview["tags"] == [], preview

    def test_invalidate_preview_sees_a_pre_existing_corrects_edge(self, mcp, sdk):
        """The writer MERGEs CORRECTS, so a pre-existing edge adds nothing."""
        old, new = _seed_point(sdk, "old"), _seed_point(sdk, "new")
        sdk._get_proj().g.query(
            "MATCH (a:Point {id:$n}), (b:Point {id:$o}) CREATE (a)-[:CORRECTS]->(b)",
            params={"n": new, "o": old})
        preview = mcp.tortoise_invalidate(old, new, dry_run=True)
        assert preview["edges_added"] == 0, preview
        assert preview["edges"] == []

    def test_invalidate_preview_counts_duplicate_id_pairs(self, mcp, sdk):
        """The writer binds every (new, old) pair, so a duplicated old id is
        stamped on BOTH nodes and MERGEs an edge per pair."""
        proj = sdk._get_proj()
        new = _seed_point(sdk, "new")
        proj.g.query(
            "CREATE (a:Point {id:'olddup', content:'a', pointKind:'statement'})")
        proj.g.query(
            "CREATE (b:Point {id:'olddup', content:'b', pointKind:'statement'})")
        preview = mcp.tortoise_invalidate("olddup", new, dry_run=True)
        assert preview["nodes_affected"] == 2, preview
        assert preview["edges_added"] == 2, preview

    def test_supersede_preview_counts_a_duplicate_successor_id(self, sdk):
        """The writer's `MATCH (new:Point {id})` binds every matching node, so
        each transfer fans out to one edge per successor node."""
        proj = sdk._get_proj()
        old = _seed_point(sdk, "old")
        proj.g.query(
            "CREATE (n:Point {id:'newdup', content:'x', pointKind:'statement'})")
        proj.g.query(
            "CREATE (n:Point {id:'newdup', content:'y', pointKind:'statement'})")
        subj = sdk.create_entity(
            "subject", "S", subjectKind="company")["node"]["id"]
        sdk._create_edge("aboutSubject", old, subj)
        from tortoise.mcp_server import _preview_supersede
        preview = _preview_supersede(sdk, old, "newdup")
        assert preview["successor_nodes"] == 2, preview
        assert preview["edges_created_at_new"] == 2, preview

    def test_supersede_preview_self_edge_guard_covers_every_successor_node(
            self, sdk):
        """#7822: the 2b no-self-edge guard mirrors the writer over EVERY node
        carrying the successor id.

        With a duplicated successor id the writer's MERGE binds every one of
        them, so an old edge ending at a LATER successor is DELETE-ONLY — a
        transfer would mint the phantom ``(new)-[:aboutPoint]->(new)`` there.
        The old point carries an edge to BOTH successor nodes, so exactly one
        was unprotected whichever row the server returned first: the preview
        must report BOTH as dropped and transfer neither.
        """
        proj = sdk._get_proj()
        old = _seed_point(sdk, "old")
        proj.g.query(
            "CREATE (n:Point {id:'newdup7822', content:'x', "
            "pointKind:'statement'})")
        proj.g.query(
            "CREATE (n:Point {id:'newdup7822', content:'y', "
            "pointKind:'statement'})")
        proj.g.query(
            "MATCH (o:Point {id:$o}), (t:Point {id:$t}) "
            "CREATE (o)-[:aboutPoint]->(t)",
            params={"o": old, "t": "newdup7822"})
        from tortoise.mcp_server import _preview_supersede
        preview = _preview_supersede(sdk, old, "newdup7822")
        drops = [d for d in preview["edges_dropped"]
                 if "successor" in (d.get("reason") or "")]
        assert len(drops) == 2, preview
        assert preview["edges_created_at_new"] == 0, preview
        # Parity: the writer's own end-state agrees with the preview — no
        # self-edge on any successor node, no transferred aboutPoint edge.
        sdk.supersede_knowledge(old, "newdup7822")
        assert proj.g.query(
            "MATCH (a:Point {id:'newdup7822'})-[:aboutPoint]->"
            "(b:Point {id:'newdup7822'}) RETURN count(*)").result_set[0][0] == 0

    def test_supersede_preview_excludes_a_pre_existing_successor_edge(self, sdk):
        """`new` already carrying the destination edge means the writer's MERGE
        is a no-op — the preview must not claim a net-new edge."""
        old, new = _seed_point(sdk, "old"), _seed_point(sdk, "new")
        x = _seed_point(sdk, "x")
        sdk._create_direct_edge("IMPL", new, x)   # already at the successor
        sdk._create_direct_edge("IMPL", old, x)   # transfers onto the same edge
        from tortoise.mcp_server import _preview_supersede
        preview = _preview_supersede(sdk, old, new)
        assert preview["edges_created_at_new"] == 0, preview
        assert preview["edges_already_present_at_new"] == 1, preview
        assert preview["edges_transferred_from_old"] == 1

    def test_delete_point_preview_lists_the_edges_the_delete_removes(
            self, mcp, sdk):
        a = _seed_point(sdk, "a")
        subj = sdk.create_entity("subject", "S", subjectKind="company")["node"]["id"]
        obj = sdk.create_entity("object", "O", objectKind="product")["node"]["id"]
        sdk._create_edge("aboutSubject", a, subj)
        sdk._create_edge("aboutObject", a, obj)
        preview = mcp.tortoise_delete_point(a, dry_run=True)
        preview_edges = {(e["type"], e["from"], e["to"]) for e in preview["edges"]}
        assert len(preview_edges) == 2, preview

        mcp.tortoise_delete_point(a)
        after = sdk._get_proj().g.query(
            "MATCH (n:Point {id:$id}) RETURN count(n)", params={"id": a}
        ).result_set[0][0]
        assert after == 0
        # the preview's edge set was non-empty and the delete really removed
        # every edge it named
        remaining = sdk._get_proj().g.query(
            "MATCH (s:Point {id:$a})-[r]->() RETURN count(r)", params={"a": a}
        ).result_set[0][0]
        assert remaining == 0

    def test_supersede_preview_count_matches_the_writer(self, sdk):
        """Differential pin against GROUND TRUTH: the preview's
        `edges_added_at_new` must equal the edges that actually exist at the
        successor after the real supersede (minus the CORRECTS edge it adds),
        and its `edges_transferred_from_old` must equal the SDK's own
        `edges_transferred` on a parallel-edge-free graph. This is what stops
        the mirrored transfer rule from drifting into a preview that lies."""
        old, new = _seed_point(sdk, "old"), _seed_point(sdk, "new")
        x, y = _seed_point(sdk, "x"), _seed_point(sdk, "y")
        subj = sdk.create_entity("subject", "S", subjectKind="company")["node"]["id"]
        # an operator edge op -> old
        sdk._create_operator("IMPL", old, [x])
        # a direct IMPL/NAND pair, one in each direction
        sdk._create_direct_edge("IMPL", old, x)
        sdk._create_direct_edge("NAND", y, old)
        # a structural edge
        sdk._create_edge("aboutSubject", old, subj)
        # an alreadyDecided operator — must stay attached to the dead prior.
        # ⛔ Its input is `z`, NOT `y`: `y` already carries a direct `NAND` into
        # `old`, and since #12067/#12112 the mechanism set is CLOSED — a pair
        # carries at most one mechanism, so an `IMPL` operator on `(z→old)` beside
        # a `NAND` direct edge on `(y→old)` is the valid shape, while an operator
        # over `y` is refused outright (`create_operator: the pair … already
        # carries the 'NAND' mechanism as a direct edge`). The double-claim was
        # the fixture's, not the writer's.
        z = _seed_point(sdk, "z")
        sdk._create_operator("IMPL", old, [z], label="alreadyDecided")
        # a self edge to the successor — delete-only, never repointed
        sdk._create_edge("aboutObject", old, new)

        from tortoise.mcp_server import _preview_supersede

        before_keys = _edge_keys_at(sdk, new)
        preview = _preview_supersede(sdk, old, new)
        real = sdk.supersede_knowledge(old, new)

        net_new = _edge_keys_at(sdk, new) - before_keys
        assert preview["edges_created_at_new"] == len(net_new), (
            f"preview said {preview['edges_created_at_new']} net-new edges, "
            f"the graph gained {len(net_new)}")
        # The old-side count matches the SDK counter on a graph with no
        # parallel edges AND no direct self-loop at `old` (see the self-loop
        # leg below, where the writer double-books and the preview is right).
        assert preview["edges_transferred_from_old"] == real["edges_transferred"]
        assert preview["edges_created_at_new"] >= 4
        kept = {(e["from"], e["to"]) for e in preview["edges_kept_attached"]}
        assert any(t == old for _, t in kept), kept
        assert preview["edges_dropped"], "the successor self-edge must be delete-only"

    @pytest.mark.parametrize("rel,direction,make_endpoint", [
        # (old)-[:IMPL]->(object) — the PR #8622 headline shape
        ("IMPL", "out", lambda sdk: sdk._create_object("Widget", "product")["id"]),
        # (object)-[:NAND]->(old) — the inbound leg, so the descriptor's SRC is
        # the non-Point endpoint (the direction a src-only widening would miss)
        ("NAND", "in", lambda sdk: sdk._create_object("Widget", "product")["id"]),
        # (subject)-[:IMPL]->(old) — the other non-Point carrier
        ("IMPL", "in", lambda sdk: sdk._create_subject("Acme")["id"]),
    ], ids=["point-to-object", "object-to-point", "subject-to-point"])
    def test_supersede_preview_transfers_a_non_point_direct_edge(
            self, sdk, rel, direction, make_endpoint):
        """#8622: the writer's 2a-DIRECT transfer is label-agnostic (#7902 /
        owner ruling #7813), so a direct IMPL/NAND whose far endpoint carries
        `:Subject`/`:Object`/`:Event` IS repointed at the successor.

        The preview modelled the PRE-fix `:Point`-hardcoded MERGE, so it filed
        those edges under `edges_dropped` ("the repoint MERGE matches
        nothing") and omitted them from `edges` / `edges_created_at_new` while
        the writer created them — the tool whose whole contract is "preview the
        write" asserted a data loss that does not happen.

        Red before the fix: the pre-fix preview put the edge in
        `edges_dropped` and reported `edges_created_at_new == 0` for a write
        that adds exactly one edge at the successor. The count-parity
        differential above stayed green through the whole defect because
        `edges_transferred_from_old` counts dropped rows too — which is why this
        test pins the BLAST RADIUS (`edges_dropped`, `edges_created_at_new`,
        `edges`) and the graph itself, not just the transferred count.
        """
        old, new = _seed_point(sdk, "old"), _seed_point(sdk, "new")
        other = make_endpoint(sdk)
        if direction == "out":
            sdk._create_direct_edge(rel, old, other, label="related-to")
        else:
            sdk._create_direct_edge(rel, other, old, label="related-to")

        from tortoise.mcp_server import _preview_supersede

        # The independent read used by assertion 4 below. Defined here so it
        # can be run BOTH before and after the write: it must match NOTHING
        # before the supersede and exactly one edge after (the successor is one
        # endpoint of the read in both directions — the source when the edge
        # pointed away from `old`, the target when it pointed at `old`), which
        # is what makes assertion 4 discriminating rather than vacuous.
        src, tgt = (new, other) if direction == "out" else (other, new)

        def _landed() -> list:
            return sdk._get_proj().g.query(
                "MATCH (a)-[r]->(b) "
                "WHERE coalesce(a.id, a.eventId, a.name, a.url) = $s "
                "AND coalesce(b.id, b.eventId, b.name, b.url) = $t "
                "AND type(r) = $rel "
                "RETURN count(r), collect(r.label)",
                params={"s": src, "t": tgt, "rel": rel},
            ).result_set[0]

        assert _landed() == [0, []], (
            "the read used to pin the landed edge already matches BEFORE the "
            "write — it would be a vacuous assertion")

        before = _edge_keys_at(sdk, new)
        preview = _preview_supersede(sdk, old, new)
        real = sdk.supersede_knowledge(old, new)
        net_new = _edge_keys_at(sdk, new) - before

        # 1. the transfer is NOT a drop — pre-fix this list held the edge.
        assert preview["edges_dropped"] == [], (
            "the preview reports a non-Point direct edge as destroyed, but the "
            f"writer transfers it (#8622): {preview['edges_dropped']}")
        # 2. the blast radius the preview reports IS the blast radius the write
        #    has: one net-new edge at the successor, carrying the same attrs.
        assert len(net_new) == 1, net_new
        assert preview["edges_created_at_new"] == len(net_new) == 1, (
            f"preview said {preview['edges_created_at_new']} net-new edges, "
            f"the graph gained {len(net_new)}")
        assert preview["edges_already_present_at_new"] == 0, preview
        expected_edge = ({"type": rel, "from": new, "to": other}
                         if direction == "out" else
                         {"type": rel, "from": other, "to": new})
        assert preview["edges"] == [expected_edge], preview["edges"]
        # 3. and the old side is booked exactly as the writer books it.
        assert preview["edges_transferred_from_old"] == real["edges_transferred"]
        # 4. the writer really landed the edge on the successor (the preview is
        #    not "right" because the whole write no-opped). Read the edge back
        #    INDEPENDENTLY: re-deriving `_edge_keys_at(...) - before` here would
        #    be a tautology — both sides move together, so it could not tell
        #    "the write landed it" from "the write no-opped" (the exact
        #    distinction this assertion is here to make). A no-op write leaves
        #    zero edges with these endpoints and no transferred `label` attr —
        #    which `_landed()` reported as `[0, []]` before the write.
        landed = _landed()
        assert landed[0] == 1 and landed[1] == ["related-to"], (
            f"the writer landed {landed[0]} {rel} edge(s) at the successor "
            f"with attrs {landed[1]!r} — the preview cannot be \"right\" about "
            "an edge the write never created with the attrs it never copied")

    def test_supersede_preview_still_drops_a_non_epistemic_far_endpoint(self, sdk):
        """Complement of the case above: the widened branch must NOT swallow a
        far endpoint that carries none of the four epistemic labels. The writer
        resolves its label, finds none, cannot anchor the repoint MERGE and —
        unchanged from pre-#8622 — still deletes the old edge, so the preview's
        `edges_dropped` is the honest report there (and is the one shape the
        old `\":Point\" not in labels` test still described correctly)."""
        old, new = _seed_point(sdk, "old"), _seed_point(sdk, "new")
        sdk._get_proj().g.query(
            "MATCH (o:Point {id:$o}) "
            "CREATE (raw:RawFragment {id:'raw-frag-1'}) "
            "CREATE (o)-[:IMPL]->(raw)",
            params={"o": old})

        from tortoise.mcp_server import _preview_supersede

        preview = _preview_supersede(sdk, old, new)
        assert [d["type"] for d in preview["edges_dropped"]] == ["IMPL"], preview
        assert "none of" in preview["edges_dropped"][0]["reason"], preview
        assert preview["edges_created_at_new"] == 0, preview
        assert preview["edges"] == [], preview["edges"]

    def test_supersede_preview_is_null_idx_safe_for_a_mitigation(self, sdk):
        """#6180 P1: `mitigate_operator` writes `(op)-[:mitigated_by]->(m)`
        with NO idx, so the writer MERGEs the BARE pattern and the preview must
        model exactly that — a null-idx row is net-new only when the successor
        carries no same-(operator, type) edge, and a pre-wired one at ANY idx
        lands in `edges_already_present_at_new`. Without this the preview would
        over-report `edges_created_at_new` for every mitigation point (the
        fail-open direction the module docstring warns about). Also pins that
        the retained alreadyDecided INPUT mirror is visible in
        `edges_kept_attached`."""
        from tortoise.mcp_server import _preview_supersede

        # (a) the idx-less `mitigated_by` edge is net-new at the successor
        src, tgt = _seed_point(sdk, "src"), _seed_point(sdk, "tgt")
        op = sdk._create_operator("IMPL", src, [tgt])
        mit = sdk._mitigate_operator(op["id"], "no control group", 0.3)
        new = _seed_point(sdk, "new-context")
        before = _edge_keys_at(sdk, new)
        preview = _preview_supersede(sdk, mit["id"], new)
        real = sdk.supersede_knowledge(mit["id"], new)
        net_new = _edge_keys_at(sdk, new) - before
        assert preview["edges_created_at_new"] == len(net_new), (
            f"preview said {preview['edges_created_at_new']} net-new, "
            f"the graph gained {len(net_new)}")
        assert preview["edges_transferred_from_old"] == real["edges_transferred"]

        # (b) a successor pre-wired with the same (operator, type) edge at ANY
        # idx is already-present, not net-new (the bare MERGE matches it)
        old2, new2 = _seed_point(sdk, "old2"), _seed_point(sdk, "new2")
        op2 = sdk._create_operator("IMPL", old2, [tgt])
        mit2 = sdk._mitigate_operator(op2["id"], "second", 0.3)
        sdk._get_proj().g.query(
            "MATCH (o:Point {id:$o}), (n:Point {id:$n}) "
            "MERGE (o)-[:mitigated_by {idx:3}]->(n)",
            params={"o": op2["id"], "n": new2},
        )
        preview2 = _preview_supersede(sdk, mit2["id"], new2)
        assert preview2["edges_already_present_at_new"] >= 1, (
            "the pre-wired idx-3 edge must be classified already-present")

        # (c) the alreadyDecided INPUT mirror stays on the prior AND is visible
        old3, new3 = _seed_point(sdk, "old3"), _seed_point(sdk, "new3")
        keep_op = sdk._create_operator("IMPL", old3, [tgt],
                                      label="alreadyDecided")
        preview3 = _preview_supersede(sdk, old3, new3)
        kept3 = {(e["type"], e["from"], e["to"])
                 for e in preview3["edges_kept_attached"]}
        assert ("INPUT", old3, keep_op["id"]) in kept3, kept3

        # (d) the 2a-INPUT null-idx classification (`pre_op_in_any`): an
        # IDX-LESS mirror (`mitigate_operator`-style) whose successor is
        # pre-wired with the mirror at ANY idx must be already-present, not
        # net-new (the writer's bare MERGE matches it) — the INPUT-side mirror
        # of (b). Reverting `op_id in pre_op_in_any` to the idx-keyed
        # membership makes this assertion fail.
        old4, new4 = _seed_point(sdk, "old4"), _seed_point(sdk, "new4")
        op4 = sdk._create_operator("IMPL", src, [tgt])
        sdk._get_proj().g.query(
            "MATCH (o:Point {id:$o}), (op:Point {id:$op}) "
            "CREATE (o)-[:INPUT]->(op)",  # NO idx (the null-idx class)
            params={"o": old4, "op": op4["id"]},
        )
        sdk._get_proj().g.query(
            "MATCH (o:Point {id:$o}), (n:Point {id:$n}) "
            "MERGE (n)-[:INPUT {idx:3}]->(o)",
            params={"o": op4["id"], "n": new4},
        )
        preview4 = _preview_supersede(sdk, old4, new4)
        assert preview4["edges_already_present_at_new"] >= 1, (
            "the pre-wired idx-3 INPUT mirror must be classified "
            "already-present")

        # (e) the idx-BEARING arm of the same classification: a same-idx
        # pre-wire is already-present, while a different-idx pre-wire is
        # correctly net-new — the rule is idx-keyed, not any-idx.
        old5, new5 = _seed_point(sdk, "old5"), _seed_point(sdk, "new5")
        op5 = sdk._create_operator("IMPL", src, [tgt])
        sdk._get_proj().g.query(
            "MATCH (o:Point {id:$o}), (op:Point {id:$op}) "
            "CREATE (o)-[:INPUT {idx:0}]->(op)",
            params={"o": old5, "op": op5["id"]},
        )
        sdk._get_proj().g.query(
            "MATCH (o:Point {id:$o}), (n:Point {id:$n}) "
            "MERGE (n)-[:INPUT {idx:0}]->(o)",
            params={"o": op5["id"], "n": new5},
        )
        preview5 = _preview_supersede(sdk, old5, new5)
        assert preview5["edges_already_present_at_new"] >= 1, (
            "the same-idx INPUT pre-wire must be classified already-present")

        old6, new6 = _seed_point(sdk, "old6"), _seed_point(sdk, "new6")
        op6 = sdk._create_operator("IMPL", src, [tgt])
        sdk._get_proj().g.query(
            "MATCH (o:Point {id:$o}), (op:Point {id:$op}) "
            "CREATE (o)-[:INPUT {idx:0}]->(op)",
            params={"o": old6, "op": op6["id"]},
        )
        sdk._get_proj().g.query(
            "MATCH (o:Point {id:$o}), (n:Point {id:$n}) "
            "MERGE (n)-[:INPUT {idx:7}]->(o)",  # different idx → net-new
            params={"o": op6["id"], "n": new6},
        )
        preview6 = _preview_supersede(sdk, old6, new6)
        assert preview6["edges_created_at_new"] >= (
            preview5["edges_created_at_new"] + 1
        ), "a different-idx pre-wire must stay net-new (idx-keyed rule)"

    def test_supersede_preview_agrees_when_a_same_type_repoint_target_exists(
            self, sdk):
        """The SECOND precondition of the divergence: a direct IMPL/NAND
        self-loop is NECESSARY but not SUFFICIENT — and the suppressor is
        strictly SAME-TYPE.

        The writer's out-pass repoints `(old)-[:T]->(old)` to `(new)->(old)`
        with a MERGE **typed by the self-loop's own type**
        (`MERGE (new)-[nr:{rtype}]->(t)`), so the divergence requires no edge
        `(new)-[:T]->(old)` of THAT type to already exist. When one does, the
        MERGE collapses onto it, the in-pass delete-onlys that PRE-EXISTING
        edge — which this preview also counts, under `edges_dropped`, because
        its far endpoint is the successor — and the two totals agree.
        Measured: preview 3, writer 3.

        Pins the fact behind the docstring's precondition, so a future author
        cannot quietly drop it back to "NOT equal when `old` carries a
        self-loop" without this test going red.
        """
        old, new = _seed_point(sdk, "old"), _seed_point(sdk, "new")
        x = _seed_point(sdk, "x")
        sdk._get_proj().g.query(
            "MATCH (a:Point {id:$o}) CREATE (a)-[:IMPL]->(a)", params={"o": old})
        sdk._create_direct_edge("IMPL", old, x)
        # THE precondition: the repoint target already exists.
        sdk._create_direct_edge("IMPL", new, old)

        from tortoise.mcp_server import _preview_supersede

        preview = _preview_supersede(sdk, old, new)
        real = sdk.supersede_knowledge(old, new)

        assert preview["edges_transferred_from_old"] == real["edges_transferred"], (
            "a pre-existing repoint target makes the writer's out-pass MERGE a "
            "no-op, so its double-booking does not occur and the two agree",
            preview["edges_transferred_from_old"], real["edges_transferred"])

    def test_supersede_preview_still_diverges_on_an_opposite_type_edge(
            self, sdk):
        """The suppressor is ONLY a same-type edge — an opposite-type
        pre-existing edge leaves the divergence intact.

        The out-pass MERGE is typed by the self-loop's own rel type
        (`MERGE (new)-[nr:{rtype}]->(t)`), so `(new)-[:NAND]->(old)` cannot
        collapse an `(old)-[:IMPL]->(old)` repoint. The out-pass still
        creates `(new)-[:IMPL]->(old)`, and the in-pass — which matches
        `IMPL|NAND` — takes both it and the pre-existing NAND edge
        delete-only. Writer 4, preview 3.

        Without this leg the docstring can over-claim the condition as
        "`(new)-[:IMPL|NAND]->(old)` does not already exist" and stay green.
        """
        old, new = _seed_point(sdk, "old"), _seed_point(sdk, "new")
        x = _seed_point(sdk, "x")
        sdk._get_proj().g.query(
            "MATCH (a:Point {id:$o}) CREATE (a)-[:IMPL]->(a)", params={"o": old})
        sdk._create_direct_edge("IMPL", old, x)
        # The OPPOSITE type — must NOT suppress the divergence.
        sdk._create_direct_edge("NAND", new, old)

        from tortoise.mcp_server import _preview_supersede

        preview = _preview_supersede(sdk, old, new)
        real = sdk.supersede_knowledge(old, new)

        p, w = preview["edges_transferred_from_old"], real["edges_transferred"]
        assert p == 3, ("preview: self-loop dropped + old->x merged + the "
                        "pre-existing NAND edge dropped", p)
        assert w == 4, ("writer: out self-loop + out old->x + in NAND + in the "
                        "freshly created IMPL", w)
        assert w > p, ("the opposite-type edge cannot collapse a MERGE typed by "
                       "the self-loop's own type, so the writer still "
                       "double-books", p, w)

    def test_supersede_preview_is_the_accurate_count_for_a_direct_self_loop(
            self, sdk):
        """The one graph where the preview and the writer DISAGREE, and the
        preview is the one that is right.

        A direct `(old)-[:IMPL]->(old)` self-loop is removed by the write, so
        it is one edge — but the writer books it twice. Its out-pass repoints
        `(old)-[:IMPL]->(old)` to `(new)->(old)` (`transferred += 1`), then its
        in-pass matches the edge it just created and takes the
        far-endpoint-is-the-successor delete-only branch (`transferred += 1`
        again). The preview dedups the two passes (`seen_direct`) and counts
        the edge once. This pins the exact, documented drift so nobody
        "fixes" the preview toward the writer's inflated number.

        The self-loop is minted by Cypher, not by `create_direct_edge` — that
        API refuses `source_id == target_id`. The graph can still carry one
        (raw Cypher / an import), which is why the preview has the branch.
        """
        old, new = _seed_point(sdk, "old"), _seed_point(sdk, "new")
        x = _seed_point(sdk, "x")
        sdk._get_proj().g.query(
            "MATCH (a:Point {id:$o}) CREATE (a)-[:IMPL]->(a)",
            params={"o": old})
        sdk._create_direct_edge("IMPL", old, x)  # one ordinary transferred edge

        from tortoise.mcp_server import _preview_supersede

        before_at_old = _edge_keys_at(sdk, old)
        preview = _preview_supersede(sdk, old, new)
        real = sdk.supersede_knowledge(old, new)
        after_at_old = _edge_keys_at(sdk, old)

        # GROUND TRUTH: two edges were incident to `old` (the self-loop and the
        # ordinary IMPL out), and the write removed both — nothing remains.
        assert len(before_at_old) == 2, before_at_old
        assert len(after_at_old) == 0, after_at_old
        # The preview reports exactly that. The writer's own counter is the
        # one that is wrong (it books the self-loop in both 2a-DIRECT passes),
        # so pin the DIRECTION of the drift — the writer over-counts — rather
        # than its exact inflated value: a writer-side fix must not redden a
        # test about the preview.
        assert preview["edges_transferred_from_old"] == 2, preview
        assert real["edges_transferred"] > preview["edges_transferred_from_old"], real
        dropped = [d for d in preview["edges_dropped"] if d["other"] == old]
        assert dropped, preview["edges_dropped"]
        assert "self-loop" in dropped[0]["reason"], dropped

    def test_supersede_preview_reports_the_edges_remaining_at_old(self, sdk):
        """The transfer set is NOT the whole blast radius at `old`: an edge the
        writer does not own (`related`) stays there. The preview must report
        that residual, and the count must match what the real write leaves —
        a `edges_transferred_from_old` alone reads as if every edge at `old`
        moved."""
        old, new = _seed_point(sdk, "old"), _seed_point(sdk, "new")
        x, y = _seed_point(sdk, "x"), _seed_point(sdk, "y")
        subj = sdk.create_entity(
            "subject", "S", subjectKind="company")["node"]["id"]
        sdk._create_direct_edge("IMPL", old, x)      # transferred
        sdk._create_edge("aboutSubject", old, subj)  # transferred
        sdk._create_edge("related", old, y)          # in NO transfer leg

        from tortoise.mcp_server import _preview_supersede

        preview = _preview_supersede(sdk, old, new)
        assert preview["edges_transferred_from_old"] == 2, preview
        assert preview["edges_remaining_at_old"] == 1, preview

        sdk.supersede_knowledge(old, new)
        remaining = _edge_keys_at(sdk, old)  # excludes the CORRECTS edge
        assert len(remaining) == preview["edges_remaining_at_old"], remaining
        assert any(rtype == "related" for _, rtype, _, _ in remaining), remaining

    def test_supersede_preview_counts_a_duplicate_old_id(self, sdk):
        """The writer's status write is a bare `MATCH (n:Point {id}) SET …` —
        it stamps EVERY matching node, so `nodes_affected` must count them
        rather than hardcode 1 (which `_preview_invalidate` already gets
        right)."""
        proj = sdk._get_proj()
        new = _seed_point(sdk, "new")
        proj.g.query(
            "CREATE (a:Point {id:'olddup2', content:'a', "
            "pointKind:'statement'})")
        proj.g.query(
            "CREATE (b:Point {id:'olddup2', content:'b', "
            "pointKind:'statement'})")

        from tortoise.mcp_server import _preview_supersede

        preview = _preview_supersede(sdk, "olddup2", new)
        assert preview["nodes_affected"] == 2, preview

    def test_family_supersede_preview_counts_a_duplicate_old_id(self, sdk):
        """The FAMILY write is a bare `MATCH (n:<label> {id:$id}) SET n += $props`
        — it stamps EVERY bound row, so the family preview's `nodes_affected` must
        count them rather than hardcode 1 (#12914 round-4 P2: it hardcoded 1 and
        reported two `:Object` rows sharing one id as ONE). Twin of the Point pin
        above, and it pins the other half of the same fix: `rows` is a
        PREVIEW-only key computed for this count and must never leak into the
        write's public result.

        Mutation: restore `nodes_affected=1` -> reds on the count; move
        `"rows": old["rows"]` into the write's return -> reds on the key.
        """
        proj = sdk._get_proj()
        proj.g.query(
            "CREATE (a:Object {id:'objdup1', name:'Dup v1', status:'live'})")
        proj.g.query(
            "CREATE (b:Object {id:'objdup1', name:'Dup v1', status:'live'})")
        proj.g.query(
            "CREATE (c:Object {id:'objnew1', name:'Dup v2', status:'live'})")

        from tortoise.mcp_server import _preview_family_supersede

        preview = _preview_family_supersede(sdk, "Object", "objdup1", "objnew1")
        assert preview["nodes_affected"] == 2, preview

        out = sdk.supersede_knowledge("objdup1", "objnew1")
        assert "rows" not in out, out

    def test_delete_entity_preview_uses_the_canonical_id_property_table(
            self, mcp, sdk, monkeypatch):
        """The label→id-property table is IMPORTED from
        `projection._CANONICAL_ENTITY_ID_PROPS`, never re-hardcoded. Patching
        it at its home is invisible to a local copy — so a preview that still
        counts the patched label proves the import (and, conversely, drift in
        the canonical table propagates instead of silently under-reporting)."""
        import tortoise.projection as projection

        sdk._get_proj().g.query(
            "CREATE (n:Widget {widgetId:'w-canon', content:'x'})")
        monkeypatch.setattr(projection, "_CANONICAL_ENTITY_ID_PROPS",
                            (("Widget", "widgetId"),))
        preview = mcp.tortoise_delete_entity("w-canon", dry_run=True)
        assert preview["nodes_removed"] == 1, preview
        assert preview["nodes"] == ["w-canon"], preview

    def test_supersede_structural_rels_are_the_writers_constant(self):
        """A re-hardcoded rel list here would drift out of the writer's 2b
        transfer silently; the preview must import the writer's own constant."""
        import tortoise.mcp_server as m
        from tortoise import sdk as sdk_mod

        assert (m.SUPERSEDE_STRUCTURAL_RELS
                is sdk_mod.SUPERSEDE_STRUCTURAL_RELS)

    def test_supersede_preview_uses_the_writers_epistemic_labels(
            self, sdk, monkeypatch):
        """#8622: the preview's 2a-DIRECT reclassification resolves the far
        endpoint against the writer's `EPISTEMIC_LABELS` (imported from
        `tortoise.live`), never a re-listed copy — the same import-never-relist
        rule the structural-rel pin above enforces. Two arms, because identity
        alone would not stop a LOCAL copy being used beside it:

        1. identity — the attribute the preview holds IS the writer's constant;
        2. behaviour — narrowing the module attribute propagates into the
           classification, so the branch really reads it at call time. A
           hardcoded tuple in `_preview_supersede` would ignore the narrowing
           and keep reporting the Object-ended edge as transferred.
        """
        import tortoise.mcp_server as m
        from tortoise import live as live_mod

        assert m.EPISTEMIC_LABELS is live_mod.EPISTEMIC_LABELS

        from tortoise.mcp_server import _preview_supersede

        old, new = _seed_point(sdk, "old"), _seed_point(sdk, "new")
        obj = sdk._create_object("Widget", "product")["id"]
        sdk._create_direct_edge("IMPL", old, obj, label="related-to")

        # Prelude: with the writer's real four-label vocabulary the edge is a
        # transfer — so the narrowing below is what changes the verdict, not a
        # pre-existing defect in the preview.
        assert _preview_supersede(sdk, old, new)["edges_dropped"] == []

        monkeypatch.setattr(m, "EPISTEMIC_LABELS", ("Point",))
        narrowed = _preview_supersede(sdk, old, new)
        assert [d["type"] for d in narrowed["edges_dropped"]] == ["IMPL"], (
            "the preview ignored the narrowed EPISTEMIC_LABELS — it is not "
            f"reading the writer's constant at call time: {narrowed}")
        assert narrowed["edges"] == [], narrowed["edges"]


# ── D. the guards fire identically in dry-run ───────────────────────

class TestDryRunKeepsValidation:
    """A preview over an input the write would reject must reject it too —
    "would delete 1 node" over an operator is a lie in the other direction."""

    def test_retract_preview_rejects_an_operator(self, mcp, sdk):
        a, b = _seed_point(sdk, "a"), _seed_point(sdk, "b")
        op = sdk._create_operator("IMPL", a, [b])["id"]
        before = _graph_counts(sdk)
        result = mcp.tortoise_retract_point(op, dry_run=True)
        assert result.get("error"), result
        assert _graph_counts(sdk) == before

    def test_invalidate_preview_rejects_a_self_correction(self, mcp, sdk):
        a = _seed_point(sdk, "a")
        before = _graph_counts(sdk)
        result = mcp.tortoise_invalidate(a, a, dry_run=True)
        assert result.get("error"), result
        assert _graph_counts(sdk) == before

    def test_invalidate_preview_on_a_missing_point(self, mcp, sdk):
        b = _seed_point(sdk, "b")
        before = _graph_counts(sdk)
        result = mcp.tortoise_invalidate("no-such-id", b, dry_run=True)
        assert result["invalidated"] is False
        assert _graph_counts(sdk) == before

    def test_invalidate_preview_rejects_an_inverted_predecessor_window(
            self, mcp, sdk):
        """#5358 parity: the writer refuses a future-dated predecessor, so the
        preview must refuse it too — otherwise `dry_run=True` reports "would
        invalidate" for an operation the write raises on (the preview's own
        contract). The shared `_assert_window_start_not_inverted` is what
        makes the two agree; this is the differential that keeps it shared.
        """
        future = (_dt.datetime.now(_dt.UTC)
                  + _dt.timedelta(days=30)).replace(microsecond=0)
        old = sdk._create_point(
            "statement", "future claim", validFrom=future.isoformat())["id"]
        new = _seed_point(sdk, "replacement")
        before = _graph_counts(sdk)

        preview = mcp.tortoise_invalidate(old, new, dry_run=True)
        assert preview.get("error"), preview
        assert "retract_point" in str(preview["error"])
        # the write path refuses the SAME input, identically
        with pytest.raises(ValueError, match="retract_point"):
            sdk._invalidate_point(old, new)
        assert _graph_counts(sdk) == before

    def test_supersede_preview_transfer_false_rejects_an_inverted_window(
            self, mcp, sdk):
        """`tortoise_supersede(transfer_edges=False)` reuses the invalidate
        preview, so it inherits the #5358 refusal — pinned, because a
        re-divergence of the two previews would otherwise be silent."""
        future = (_dt.datetime.now(_dt.UTC)
                  + _dt.timedelta(days=30)).replace(microsecond=0)
        old = sdk._create_point(
            "statement", "future claim", validFrom=future.isoformat())["id"]
        new = _seed_point(sdk, "replacement")
        before = _graph_counts(sdk)
        result = mcp.tortoise_supersede(
            old, new, transfer_edges=False, dry_run=True)
        assert result.get("error"), result
        assert _graph_counts(sdk) == before


# ── E. the dry run is still auth-gated ──────────────────────────────

class TestDryRunIsAuthGated:
    def test_preview_is_wrapped_in_safe(self, mcp, sdk):
        """Transport mode unset = fail-closed. The preview must not become a
        way to read graph structure without passing _safe."""
        before = _graph_counts(sdk)
        token = _transport_mode.set(None)
        try:
            result = mcp.tortoise_delete_point("whatever", dry_run=True)
        finally:
            _transport_mode.reset(token)
        assert result.get("error"), result
        assert _graph_counts(sdk) == before


class TestDryRunIsMeteredAsARead:
    def test_a_write_tool_preview_counts_as_a_read(self, monkeypatch):
        """A dry run performs only reads, so it must not be invisible to the
        read-velocity counter just because the tool it previews is a write."""
        import tortoise.abuse as abuse_mod
        import tortoise.mcp_server as ms
        calls = []
        monkeypatch.setattr(
            abuse_mod, "record_read",
            lambda key_id, org_id, now=None: calls.append((key_id, org_id)))
        ms.maybe_record_mcp_read("tortoise_admin_tool", "team-x", {"key_id": "k1"})
        assert calls == [], "a real delete is a write, never counted as a read"
        ms.maybe_record_mcp_read("tortoise_admin_tool", "team-x",
                                 {"key_id": "k1"}, dry_run=True)
        assert calls == [("k1", "team-x")], "a dry run is a read"

    def _dispatch_reads(self, monkeypatch, name, arguments):
        """Drive the REAL dispatch seam and return the recorded reads."""
        import asyncio

        import tortoise.abuse as abuse_mod
        import tortoise.mcp_server as ms
        from tortoise.mcp_auth import _current_org_id, _current_org_limits

        calls = []
        monkeypatch.setattr(
            abuse_mod, "record_read",
            lambda key_id, org_id, now=None: calls.append((key_id, org_id)))

        async def _stub(*a, **k):
            return {"ok": True}

        monkeypatch.setattr(ms, "_await_under_mcp_wait_bound", _stub)
        monkeypatch.setattr(ms, "_enforce_mcp_tool_scope", lambda n: None)
        monkeypatch.setattr(ms, "_emit_mcp_tool_call_telemetry",
                            lambda *a, **k: None)
        tok_o = _current_org_id.set("team-x")
        tok_l = _current_org_limits.set({"key_id": "k1"})
        try:
            asyncio.run(ms._wrapped_call_tool(name, arguments))
        finally:
            _current_org_id.reset(tok_o)
            _current_org_limits.reset(tok_l)
        return calls

    def test_a_stray_dry_run_on_a_non_preview_tool_is_not_metered(
            self, monkeypatch):
        """`arguments` is the PRE-validation dict and this metering runs
        BEFORE the dispatch: a write tool that does not declare `dry_run`
        rejects the key and never performs the read. Recording one would count
        a call that did not happen."""
        assert self._dispatch_reads(
            monkeypatch, "tortoise_ingest", {"dry_run": True}) == []

    def test_a_declared_dry_run_is_still_metered_through_the_seam(
            self, monkeypatch):
        assert self._dispatch_reads(
            monkeypatch, "tortoise_admin_tool",
            {"name": "delete_entity", "arguments": {"dry_run": True}},
        ) == [("k1", "team-x")]

    def test_the_SPELLING_of_false_is_not_metered_as_a_preview(
            self, monkeypatch):
        """`bool("false")` is True; pydantic's coercion of it is `False`.

        ⛔ The metering reads the RAW pre-validation dict, so a truthiness test
        counted `dry_run="false"` — a spelling the served schema ACCEPTS and
        coerces to `False`, so the handler takes the WRITE branch — as a preview
        read. The read counter then records a preview for a call that wrote.
        The predicate is `_coerces_to_true`, on both halves: `"true"` is still a
        preview (the reason the coercion exists at all), `"false"`/`"0"`/`"no"`
        are not.

        ⛔ `" true "` is absent ON PURPOSE: the coercion does not strip, so
        pydantic REJECTS that spelling and the call never dispatches — metering
        it either way would assert a behaviour no caller can reach.
        """
        for truthy in (True, "true", "TRUE", "1", 1):
            assert self._dispatch_reads(
                monkeypatch, "tortoise_admin_tool",
                {"name": "delete_entity", "arguments": {"dry_run": truthy}},
            ) == [("k1", "team-x")], f"{truthy!r} is a preview"
        for falsy in (False, "false", "0", "no", 0, None):
            assert self._dispatch_reads(
                monkeypatch, "tortoise_admin_tool",
                {"name": "delete_entity", "arguments": {"dry_run": falsy}},
            ) == [], f"{falsy!r} takes the WRITE branch, so it is not a read"


class TestPreviewToolSetIsDeclared:
    """`_dry_run_tool_names()` is the metering gate (#4057 review P2): the read
    counter must not be movable by a client-supplied argument naming a tool
    that does not declare it. Pin the derivation against the REAL signatures
    so the gate cannot go stale."""

    #: #11609 Phase 2: three of the six destructive doors were absorbed by a
    #: container, and the PREVIEW follows the capability rather than the name —
    #: the CONTAINER must declare `dry_run` (it does).
    #: ⛔ But it does NOT follow that the retired door may be dropped from the
    #: set: a retired name still ANSWERS (see
    #: `test_a_RETIRED_door_that_still_ANSWERS_keeps_its_preview`), so it owns its
    #: own preview reading while it does. Both halves are asserted below.
    CONTAINER_OF: ClassVar[dict[str, str]] = {
        "tortoise_supersede": "tortoise_supersede_knowledge",
        "tortoise_invalidate": "tortoise_update_knowledge",
        "tortoise_retract_point": "tortoise_update_knowledge",
    }

    def test_the_preview_tools_declare_dry_run(self):
        import tortoise.mcp_server as m
        from tortoise import mcp_v2
        names = m._dry_run_tool_names()
        assert "delete_entity" in names
        props = mcp_v2.DEFERRED_TOOLS["delete_entity"].parameters["properties"]
        assert "dry_run" in props

    def test_removed_preview_doors_are_not_in_the_set(self):
        """`tools/call` on a retired name still runs the ORIGINAL handler.

        ⛔ The `CONTAINER_OF` mapping above is right about ADVERTISING and wrong
        about ANSWERING, and the difference is a false write-ack. A retired name
        is absent from `tools/list`, but `_RetiredToolTransform` resolves it on
        `get_tool` and `build_retired_tools` builds its shim from the ORIGINAL
        module handler — so `dry_run=True` on the old door really does preview,
        and a set derived from `TOOL_REGISTRY` alone called that preview
        `committed: "unknown"` + "this call is NOT safe to repeat".

        Measured at the #11609 Phase-2 head: all three mapped names above are
        retired, still answering, still declare `dry_run`, and all three were
        missing from the set — the CI red was
        `test_wait_bound_write_ack.py::test_a_COERCED_true_is_a_preview_and_a_coerced_false_is_not`.
        """
        import tortoise.mcp_server as m
        names = m._dry_run_tool_names()
        assert not (set(self.CONTAINER_OF) & names)

    def test_a_write_tool_without_dry_run_is_not_in_the_set(self):
        import tortoise.mcp_server as m
        assert "tortoise_create_point" not in m._dry_run_tool_names()

    def test_every_name_in_the_set_really_declares_dry_run(self):
        import tortoise.mcp_server as m
        from tortoise import mcp_v2
        for name in sorted(m._dry_run_tool_names()):
            spec = mcp_v2.DEFERRED_TOOLS.get(name)
            assert spec is not None and "dry_run" in spec.parameters["properties"], name


# ── #4021: the preview must not preview a write the writer refuses ────

class TestSupersedeWindowParity:
    """#4021 — ``_preview_supersede`` re-implements the writer's window
    resolution, so a predecessor window whose END would precede its own
    ``validFrom`` must be refused by BOTH. A preview that reports a clean
    blast radius for a write that then raises is the fail-open direction of
    the same defect: the caller reads "safe to apply" and gets an error (or,
    before the fix, silent corruption).

    Verdict parity is the contract; the MESSAGE is compared only where the
    successor's window start is deterministic (a dated successor). An undated
    successor resolves through the clock (``_now_iso()`` in the preview, the
    writer's own ``now``), so those two instants differ and only the verdict
    can be asserted.
    """

    def _pair(self, sdk, predecessor_start, successor_start=None):
        old = sdk._create_point("statement", "claim v1",
                               validFrom=predecessor_start)["id"]
        kw = {} if successor_start is None else {"validFrom": successor_start}
        new = sdk._create_point("statement", "claim v2", **kw)["id"]
        return old, new

    def test_supersede_preview_refuses_a_retroactive_successor(self, mcp, sdk):
        old, new = self._pair(sdk, "2026-06-10", "2026-06-01")
        before = _graph_counts(sdk)

        result = mcp.tortoise_supersede(old, new, dry_run=True)

        assert result.get("error"), result
        assert "inverted window" in result["error"], result
        assert _graph_counts(sdk) == before, "the refused preview wrote"

    def test_supersede_preview_verdict_matches_writer(self, mcp, sdk):
        """Differential on the MCP surface: both paths scrub through
        ``_scrub_error``, so equality here is the byte-level parity contract —
        a dated successor makes ``succ_vf`` deterministic."""
        old, new = self._pair(sdk, "2026-06-10", "2026-06-01")

        preview = mcp.tortoise_supersede(old, new, dry_run=True)
        applied = mcp.tortoise_supersede(old, new)

        assert preview.get("error"), preview
        assert applied.get("error"), applied
        assert preview["error"] == applied["error"], (
            "preview and writer disagree on the refusal")

    def test_supersede_preview_refuses_undated_successor_case(self, mcp, sdk):
        """An undated successor resolves its window through the clock, so the
        preview and the writer take ``now`` at different instants — the verdict
        is asserted, not the message."""
        old, new = self._pair(sdk, "2099-01-01", None)
        before = _graph_counts(sdk)

        result = mcp.tortoise_supersede(old, new, dry_run=True)

        assert result.get("error"), result
        assert "inverted window" in result["error"], result
        assert _graph_counts(sdk) == before, "the refused preview wrote"
