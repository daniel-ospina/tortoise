"""Tests for tortoise.sdk.TortoiseSDK — TORT-SDK-001.

Runnable with: .venv/bin/python -m pytest tests/test_sdk.py -v
"""
from __future__ import annotations

import logging
import os
import shutil
import sys
import tempfile
import uuid

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

from tortoise.domain_loader import known_kinds, register_kind  # noqa: F401
from tortoise.sdk import TortoiseSDK


def _corrects_into(sdk, point_id: str) -> list:
    """CORRECTS edges pointing FROM `point_id`, read directly.

    `sdk.traverse(...)` was deleted by #4282 and these pins only ever used it as
    a READER, so the same query is inlined rather than the coverage dropped.
    """
    rows = sdk._get_proj().g.query(
        "MATCH (n:Point {id:$id})-[r:CORRECTS]->(m:Point) RETURN m.id",
        params={"id": point_id},
    ).result_set
    return [{"id": r[0]} for r in rows]

# ── Helpers ──────────────────────────────────────────────────────────

UNRECOGNIZED_KIND = "zztop_not_a_real_kind_nope"


@pytest.fixture
def sdk():
    """SDK with temp database. Closed after test."""
    db_path = os.path.join(tempfile.mkdtemp(prefix="tortoise_sdk_test_"), "test.db")
    sdk = TortoiseSDK(db_path)
    yield sdk
    sdk.close()
    shutil.rmtree(os.path.dirname(db_path), ignore_errors=True)


def _make_point(sdk: TortoiseSDK, **kw):
    """A FRESH point carrying ``content`` (default "test content").

    ⛔ ``dedup=False`` (overridable by passing ``dedup=True`` in ``kw``) because
    the helper's contract is "a point", and tests call it more than once per
    test to get TWO independent rows (``TestPromotePoint`` promotes one and
    checks the other is still draft). Since #15700 ``create_point`` folds
    identical content by default, so ``_make_point`` twice returned ONE point:
    the operator's two endpoints became the same node, and the promotion
    assertions read the wrong row (``KeyError: 'operator_nodes_promoted'``).
    Every assertion is unchanged.
    """
    kw.setdefault("dedup", False)
    return sdk._create_point(kw.pop("kind", "statement"),
                            kw.pop("content", "test content"), **kw)


# ── create_point ─────────────────────────────────────────────────────

class TestCreatePoint:
    def test_valid_kind(self, sdk):
        p = sdk._create_point("statement", "hello")
        assert p["pointKind"] == "statement"
        assert p["content"] == "hello"
        assert "id" in p

    def test_unrecognized_kind_still_creates(self, sdk, caplog):
        # ponytail: _validate_kind warns, doesn't reject
        assert UNRECOGNIZED_KIND not in known_kinds()
        with caplog.at_level(logging.WARNING):
            p = sdk._create_point(UNRECOGNIZED_KIND, "anyway")
        assert p["pointKind"] == UNRECOGNIZED_KIND
        assert len(caplog.records) >= 1

    def test_with_props(self, sdk):
        p = sdk._create_point("statement", "x", confidence=0.9)
        assert p["confidence"] == 0.9
        assert "context" not in p


# ── create_or_update_point ───────────────────────────────────────────


# ── update_point ─────────────────────────────────────────────────────

class TestUpdatePoint:
    def test_set_properties(self, sdk):
        p = _make_point(sdk)
        updated = sdk._update_point(p["id"], confidence=0.5)
        assert updated["confidence"] == 0.5

    def test_verify_with_get_point(self, sdk):
        p = _make_point(sdk, content="before")
        sdk._update_point(p["id"], content="after")
        assert sdk._get_point(p["id"])["content"] == "after"


    def test_update_content_recomputes_content_hash(self, sdk):
        """#1904: update_point(content=...) recomputes content_hash in the
        same round trip. All dedup surfaces match on the stored hash, so a
        stale hash after a content edit silently breaks dedup — the edited
        point's re-insert must dedup to the SAME point (exactly once).

        #4282 re-aimed the re-insert probe: `create_or_update_point` is one of
        the 26 deleted methods, and `create_point(..., dedup=True)` is its
        surviving equivalent — the dedup identity is the same
        `(pointKind, content_hash)` pair, so the assertion still tests the
        thing #1904 was filed about. Deleting the test instead would have lost
        the only exactly-once oracle after an EDIT: the recompute is covered
        elsewhere, this consequence is not.
        """
        import hashlib
        p = sdk._create_point("statement", "X")
        sdk._update_point(p["id"], content="Y")
        after = sdk._get_point(p["id"])
        assert after["content_hash"] == hashlib.sha256(b"Y").hexdigest()
        again = sdk._create_point("statement", "Y", dedup=True)
        assert again["id"] == p["id"]
        g = sdk._get_proj().g
        cnt = g.query(
            "MATCH (n:Point {content_hash:$ch}) WHERE n.is_operator = false "
            "RETURN count(n)",
            params={"ch": hashlib.sha256(b"Y").hexdigest()},
        ).result_set[0][0]
        assert cnt == 1

    def test_update_content_hash_not_in_event_record(self, tmp_path):
        """#1904: content_hash is DERIVED from content — the PointRevised
        record must not persist it (mirrors create_point's snapshot strip)."""
        import json
        sdk = TortoiseSDK(db_path=str(tmp_path / "t.db"),
                          event_log_path=str(tmp_path / "events.jsonl"))
        p = sdk._create_point("statement", "X")
        sdk._update_point(p["id"], content="Y")
        lines = (tmp_path / "events.jsonl").read_text().splitlines()
        revised = [json.loads(l) for l in lines  # noqa: E741
                   if json.loads(l).get("type") == "PointRevised"]
        assert revised, "PointRevised event must be emitted"
        assert "content_hash" not in revised[0]
        assert revised[0]["new_content"] == "Y"
        sdk.close()


# ── delete_point ─────────────────────────────────────────────────────

class TestDeletePoint:
    def test_existing(self, sdk):
        p = _make_point(sdk)
        assert sdk._delete_point(p["id"]) is True
        assert sdk._get_point(p["id"]) == {}

    def test_nonexistent(self, sdk):
        assert sdk._delete_point("no-such-id") is False


# ── create_operator ──────────────────────────────────────────────────

class TestCreateOperator:
    def test_impl(self, sdk):
        a, b = _make_point(sdk, content="A"), _make_point(sdk, content="B")
        op = sdk._create_operator("IMPL", a["id"], [b["id"]])
        assert op["is_operator"] is True
        assert op["op_type"] == "IMPL"
        assert "id" in op

    def test_nand(self, sdk):
        a, b = _make_point(sdk), _make_point(sdk)
        op = sdk._create_operator("NAND", a["id"], [b["id"]])
        assert op["op_type"] == "NAND"

    def test_composed_of(self, sdk):
        a, b = _make_point(sdk), _make_point(sdk)
        op = sdk._create_operator("composedOf", a["id"], [b["id"]])
        assert op["op_type"] == "composedOf"

    def test_invalid_type_raises(self, sdk):
        with pytest.raises(ValueError, match="op_type must be"):
            sdk._create_operator("FOOBAR", "x", ["y"])

    def test_mitigates_is_not_an_operator_kind(self, sdk):
        """#4937 (F1 ruling on #2552): MITIGATES left the generic operator
        menu. The refusal must NAME mitigate_operator — a bare 'invalid
        op_type' leaves the caller with no route to the mechanism."""
        a, b = _make_point(sdk), _make_point(sdk)
        with pytest.raises(ValueError) as exc:
            sdk._create_operator("MITIGATES", a["id"], [b["id"]])
        msg = str(exc.value)
        assert "MITIGATES is not an operator kind" in msg
        assert "mitigate_operator" in msg
        # No operator node was written (the raise precedes any mutation).
        assert sdk._get_proj().g.query(
            "MATCH (o:Point) WHERE o.is_operator = true RETURN count(o)"
        ).result_set[0][0] == 0

    def test_mitigates_label_is_not_a_builtin_menu_entry(self, sdk):
        """#4937: the generic operator menu is IMPL/NAND (+ pack-declared
        relations). Spelling MITIGATES as a label no longer silently rides
        the built-in fallback — it is warned as undeclared (warn-not-block)."""
        a, b = _make_point(sdk), _make_point(sdk)
        op = sdk._create_operator("IMPL", a["id"], [b["id"]], label="MITIGATES")
        assert op["op_type"] == "IMPL"
        assert any(w.get("code") == "undeclared_relation"
                   for w in op.get("warnings", [])), op.get("warnings")

    def test_ingest_mitigates_operator_is_refused_with_the_path(self, sdk):
        """#4937: the ingest operator menu is IMPL/NAND (+ part/whole); a
        MITIGATES connection is refused with the correct path named."""
        violations: list[dict] = []
        # `effective_route` is required (#9173): this probe has no endpoints,
        # so the REQUEST route is all there is (`None`).
        sdk._check_connection(0, {"operator": "MITIGATES", "from": "a",
                                  "to": "b"}, violations, None)
        msg = " ".join(v["message"] for v in violations)
        assert "MITIGATES is not an operator kind" in msg, msg
        assert "mitigate_operator" in msg, msg

    def test_invalid_direction_raises(self, sdk):
        a, b = _make_point(sdk), _make_point(sdk)
        with pytest.raises(ValueError, match="direction must be"):
            sdk._create_operator("IMPL", a["id"], [b["id"]], direction="sideways")

    def test_valid_direction_accepted(self, sdk):
        a, b = _make_point(sdk), _make_point(sdk)
        op_bi = sdk._create_operator("IMPL", a["id"], [b["id"]], direction="bidirectional")
        assert op_bi.get("direction") == "bidirectional"
        # #12067: the mechanism set is CLOSED and a pair carries at most one, so
        # the NAND probe is its own pair — the direction gate is what this test
        # is about, and reusing (a, b) would measure the closure instead.
        c, d = _make_point(sdk), _make_point(sdk)
        op_uni = sdk._create_operator("NAND", c["id"], [d["id"]], direction="unidirectional")
        assert op_uni.get("direction") == "unidirectional"

    def test_direction_default_bidirectional(self, sdk):
        a, b = _make_point(sdk), _make_point(sdk)
        op = sdk._create_operator("IMPL", a["id"], [b["id"]])
        assert op.get("direction") == "bidirectional"


# ── query ────────────────────────────────────────────────────────────

class TestQuery:
    def test_by_kind(self, sdk):
        sdk._create_point("statement", "A")
        sdk._create_point("goal", "B")
        results = sdk._query(kind="statement")
        assert len(results) == 1
        assert results[0]["pointKind"] == "statement"

    def test_by_kind_filter(self, sdk):
        """P2 #49: context removed — query filters by kind instead."""
        sdk._create_point("statement", "X")
        sdk._create_point("observation", "Y")
        results = sdk._query(kind="statement")
        assert len(results) == 1
        assert results[0]["pointKind"] == "statement"

    def test_by_filter(self, sdk):
        sdk._create_point("statement", "A", confidence=0.99)
        sdk._create_point("statement", "B", confidence=0.01)
        results = sdk._query(confidence=0.99)
        assert len(results) == 1
        assert results[0]["confidence"] == 0.99

    def test_empty_results(self, sdk):
        assert sdk._query(kind="nonexistent") == []

    def test_filter_key_injection_rejected(self, sdk):
        sdk._create_point("statement", "A")
        # Keys that reach the filters loop (not bound by the signature)
        payloads = [
            {"kind_0": "goal"},                       # reserved (expansion prefix)
            {"x`} DETACH DELETE (n) //": 1},          # backtick breakout
            {"x' OR 1=1 //": 1},                      # quote injection
            {"émoji": 1}, {"中": 1},                   # Unicode keys
        ]
        for filters in payloads:
            with pytest.raises(ValueError):
                sdk._query(**filters)

    def test_filter_key_signature_collision_raises(self, sdk):
        # kind binds to the method signature — a caller passing it via
        # **filters together with the named arg gets TypeError at the call
        # site (MCP path), never a silently-corrupted WHERE.
        sdk._create_point("statement", "A")
        with pytest.raises(TypeError):
            sdk._query(kind="statement", **{"kind": "goal"})
        with pytest.raises(TypeError):
            sdk._paginated_query(kind="statement", **{"kind": "goal"})

    def test_filter_key_legit_still_works(self, sdk):
        # #1088: a draft must be asked for explicitly now that live is the
        # default — this keeps the test about the status FILTER, not the
        # retired implicit draft default.
        sdk._create_point("statement", "A", confidence=0.9, status="draft")
        sdk._create_point("statement", "B", confidence=0.1, status="live")
        results = sdk._query(confidence=0.9, status="draft")
        assert len(results) == 1
        assert results[0]["content"] == "A"


# ── paginated_query ──────────────────────────────────────────────────

class TestPaginatedQuery:
    def test_pagination_structure(self, sdk):
        for i in range(5):
            sdk._create_point("statement", f"point {i}")
        result = sdk._paginated_query(kind="statement", skip=0, limit=2)
        assert "results" in result
        assert "total" in result
        assert "hasMore" in result
        assert result["total"] == 5
        assert len(result["results"]) == 2
        assert result["hasMore"] is True

    def test_no_more_pages(self, sdk):
        for i in range(3):
            sdk._create_point("statement", f"point {i}")
        result = sdk._paginated_query(kind="statement", skip=0, limit=10)
        assert result["total"] == 3
        assert len(result["results"]) == 3
        assert result["hasMore"] is False

    def test_filter_key_reserved_rejected(self, sdk):
        sdk._create_point("statement", "A")
        for key in ("kind_0", "kind_7", "x`} DETACH DELETE (n) //", "émoji"):
            with pytest.raises(ValueError):
                sdk._paginated_query(kind="statement", **{key: 1})

    def test_skip_returns_correct_page(self, sdk):
        for i in range(5):
            sdk._create_point("statement", f"point {i}")
        page1 = sdk._paginated_query(kind="statement", skip=0, limit=2)
        page2 = sdk._paginated_query(kind="statement", skip=2, limit=2)
        assert page1["total"] == 5
        assert page2["total"] == 5
        assert len(page1["results"]) == 2
        assert len(page2["results"]) == 2
        # No overlap between pages
        ids1 = {r["id"] for r in page1["results"]}
        ids2 = {r["id"] for r in page2["results"]}
        assert ids1.isdisjoint(ids2)

    def test_invalid_pagination_params_rejected(self, sdk):
        # #1914: limit=0 would make hasMore = skip + 0 < total always True
        # on non-empty graphs (infinite pagination loop); negative skip/limit
        # would pass raw into Cypher. Both must fail cleanly (ValueError →
        # clean 400 at the API surface).
        sdk._create_point("statement", "A")
        for kwargs in ({"limit": 0}, {"limit": -5}, {"skip": -1},
                       {"skip": -1, "limit": 0}):
            with pytest.raises(ValueError, match="must be"):
                sdk._paginated_query(kind="statement", **kwargs)


# ── get_point ────────────────────────────────────────────────────────

class TestGetPoint:
    def test_existing(self, sdk):
        p = _make_point(sdk)
        # #8171: the claim door reports a WRITE-TIME advisory ("a claim created
        # with no source") on a COPY of the snapshot, and the journaled point
        # plus every later `get_point` are deliberately free of it — see the
        # ADVISORY ONLY note on `create_point`. Pin both halves: the advisory
        # reached THIS writer, and it did not leak into what was stored.
        adv = p.pop("advisories")
        assert [a["code"] for a in adv] == ["no_source"]
        assert adv[0]["node_id"] == p["id"], "advisory not about THIS node"
        assert sdk._get_point(p["id"]) == p

    def test_nonexistent(self, sdk):
        assert sdk._get_point("nope") == {}


# ── traverse ─────────────────────────────────────────────────────────

class TestTraverse:


    def test_navigation_surfaces_the_idx_from_a_real_graph(self, sdk):
        """#6101: `tortoise_traverse` and `entityProfile` read `r.idx` in
        `navigation._hop_query` — a REAL-graph test, because the navigation
        mocks hand back pre-seeded 3-column rows and so cannot fail when the
        `, r.idx` projection is dropped from the emitted Cypher (the recorded
        response fields for both surfaces need a producer-side guard)."""
        from tortoise.navigation import entityProfile, tortoise_traverse

        proj = sdk._get_proj()
        a, b = _make_point(sdk, content="A"), _make_point(sdk, content="B")
        op = sdk._create_operator("IMPL", a["id"], [b["id"]], label="produces")

        hops = {n["node"]["id"]: n
                for n in tortoise_traverse(proj.db, proj.graph_name, op["id"], 2)["nodes"]}
        assert hops[a["id"]]["idx"] == 0  # a is the operator's SOURCE
        assert hops[b["id"]]["idx"] == 1  # b is its TARGET

        profile = entityProfile(proj.db, proj.graph_name, op["id"], hops=1)
        connected = {p["id"]: p for p in profile["connected"]["points"]}
        assert connected[a["id"]]["_idx"] == 0
        assert connected[b["id"]]["_idx"] == 1


# ── verify_chain ─────────────────────────────────────────────────────

class TestVerifyChain:
    def test_returns_list(self, sdk):
        result = sdk._check_structure()
        assert isinstance(result, list)

    def test_no_crash_empty_db(self, sdk):
        result = sdk._check_structure()
        assert result == []  # empty db → no violations


# ── get_chain_status ─────────────────────────────────────────────────

class TestGetChainStatus:
    def test_expected_keys(self, sdk):
        status = sdk._summarize_structure()
        for key in ("gate0_jtbds", "gate1_use_cases", "gate2_user_journeys",
                     "gate3_workflows", "gate4_requirements",
                     "total", "operators", "gate_total"):
            assert key in status, f"missing key: {key}"
            assert isinstance(status[key], int), f"{key} should be int"

    def test_gate_total_matches_gate_sum(self, sdk):
        """#2205 total-vs-gate semantics: gate_total is the gate-kind subtotal.

        ⛔ #15147 SUBTRACTED ONE CLAIM FROM THIS TEST, deliberately. It used to
        assert `total >= gate_total` as a model invariant. Since the gate kinds
        are promoted STATE kinds (`jobToBeDone`/`useCase`/`userJourney` by #15147
        S11, `requirement` by #7848), the gate keys count Points **and** Objects
        while `total` stays the Point-only "N points" measure — so containment is
        no longer true in general and asserting it would pin a falsehood that
        happens to hold on an empty fixture. The sum identity is still a
        contract; a real graph can have `gate_total > total`.
        """
        status = sdk._summarize_structure()
        gate_keys = ("gate0_jtbds", "gate1_use_cases", "gate2_user_journeys",
                     "gate3_workflows", "gate4_requirements")
        assert status["gate_total"] == sum(status[k] for k in gate_keys)
        # ⛔ AND IT MUST BE ABLE TO FAIL (#15147 review cycle 3, P3). The line
        # above compares the property to the SUM OF ITS OWN INPUTS — the
        # implementation computes exactly that sum — so no mutation of the
        # counters could ever red it. This plants one node per gate kind, as the
        # shapes the model gives them now (an Object for a promoted state kind),
        # and asserts the total independently of the dict it came from.
        sdk.create_entity("object", "A job", objectKind="jobToBeDone", status="live")
        sdk.create_entity("object", "A use case", objectKind="useCase", status="live")
        sdk.create_entity("object", "A journey", objectKind="userJourney", status="live")
        sdk.create_entity("object", "A workflow", objectKind="workflow", status="live")
        sdk.create_entity("object", "A requirement", objectKind="requirement", status="live")
        counted = sdk._summarize_structure()
        assert counted["gate_total"] == 5, (
            f"five planted state kinds should subtotal 5: {counted}")
        for key in gate_keys:
            assert counted[key] == 1, (
                f"{key} should count the one node planted for it: {counted}")

    def test_promoted_object_kinds_are_counted_by_the_gates(self, sdk):
        """#15147 post-merge review P2-2 — a Promoted kind is an OBJECT now.

        The gate queries read `MATCH (n:Point {pointKind:$k})` alone, so after
        the promotion every gate key read 0 on a graph full of these states:
        measured before this test, an object `useCase` + an object `jobToBeDone`
        left all five keys at 0. This reds under the Point-only query.
        """
        sdk.create_entity("object", "As a PM I can see the roadmap",
                          objectKind="useCase", status="live")
        sdk.create_entity("object", "Plan the release",
                          objectKind="jobToBeDone", status="live")
        sdk.create_entity("object", "The exporter must stream",
                          objectKind="requirement", status="live")
        status = sdk._summarize_structure()
        assert status["gate1_use_cases"] >= 1, status
        assert status["gate0_jtbds"] >= 1, status
        # `requirement` was promoted by #7848 and has read 0 for the same reason.
        assert status["gate4_requirements"] >= 1, status

        # ⛔ AND THE SPELLING `migrate_kinds` WRITES (#15147 post-merge review P2).
        # A single-spelling predicate reads 0 on a migrated graph: `migrate_kinds`
        # rewrites a bare kind to its namespaced form, so the counter must expand
        # the spelling the way the repo's other read filters do. Measured before
        # the fix: only `product-strategy:requirement` present → gate4 == 0.
        #
        # ⛔ AND THE SUB-SDK IS A REAL SANDBOX (#15147 review, cycle 3): the
        # fixture's SDK is constructed from a `db_path` and has NO namespace, so
        # `namespace=f"{sdk._namespace}_ns"` built the literal name `None_ns` and
        # — with no `db_path` of its own — bound a DIFFERENT store (the user's
        # real one on an embedded box). Own temp db_path, own unique namespace,
        # closed afterwards: the shape `tests/test_decide.py`'s fixture uses.
        ns_dir = tempfile.mkdtemp(prefix="tortoise_gate_ns_")
        ns = TortoiseSDK(namespace=f"gate_ns_{uuid.uuid4().hex[:8]}",
                         db_path=os.path.join(ns_dir, "ns.db"))
        try:
            ns.create_entity("object", "Namespaced use case",
                             objectKind="product-strategy:useCase", status="live")
            ns.create_entity("object", "Namespaced requirement",
                             objectKind="product-strategy:requirement", status="live")
            ns_status = ns._summarize_structure()
            assert ns_status["gate1_use_cases"] >= 1, (
                f"the namespaced spelling migrate_kinds writes is not counted: {ns_status}")
            assert ns_status["gate4_requirements"] >= 1, ns_status
        finally:
            ns.close()
            shutil.rmtree(ns_dir, ignore_errors=True)

    def test_a_Point_Object_node_is_counted_once(self, sdk):
        """`:Point:Object` is a REAL stored shape — the legs must be disjoint.

        A node can carry both labels and both kind properties, and no production
        path mints that: `update_point` **probes** `MATCH (n:Point:Object
        {id:$id})` and writes props, it never adds a label (`git grep 'SET
        n:Object'` returns test bodies only — the shape arrives by raw Cypher, and
        `docs/plans/2026-09-11-2977-object-retraction.md` records that). Counting
        the labels in two legs sums it twice: measured before the `NOT n:Point`
        guard, one dual-labelled `workflow` node made `gate3_workflows == 2`
        while `total` said 1. `ep.py` states the rule for the same reason.

        The `SET n:Object` below is therefore the shape's ONLY in-repo producer —
        this test manufactures what a raw write leaves behind.
        """
        created = _make_point(sdk, kind="workflow")
        proj = sdk._get_proj()
        proj.g.query(
            "MATCH (n:Point {id:$id}) SET n:Object SET n.objectKind = 'workflow'",
            params={"id": created["id"]})
        assert proj.g.query(
            "MATCH (n {id:$id}) RETURN labels(n)",
            params={"id": created["id"]}).result_set[0][0] == ["Point", "Object"]

        status = sdk._summarize_structure()
        assert status["gate3_workflows"] == 1, (
            f"one dual-labelled node counted {status['gate3_workflows']} times "
            f"(the legs are not disjoint): {status}")
        assert status["total"] == 1, status


# ── file_jtbd ────────────────────────────────────────────────────────


# ── close ────────────────────────────────────────────────────────────

# ── Invalidate / Supersede (#6999 GAP-12) ──────────────────────────

class TestInvalidateSupersede:


    def test_invalidate_missing_new_raises(self, sdk):
        # #330: missing corrected_by would orphan an outdated point — must raise
        old = _make_point(sdk, content="old")
        with pytest.raises(ValueError):
            sdk._invalidate_point(old["id"], "missing-new")
        # Old point must NOT be marked outdated (no partial write)
        assert not sdk._get_point(old["id"]).get("outdated")


    def test_supersede_atomically_replaces(self, sdk):
        old = _make_point(sdk, content="old")
        new = _make_point(sdk, content="new")
        result = sdk._supersede_point(old["id"], new["id"])
        assert result["invalidated"] is True
        assert result["id"] == old["id"]
        assert result["corrected_by"] == new["id"]
        # New point should NOT be marked outdated
        new_after = sdk._get_point(new["id"])
        assert not new_after.get("outdated")

    def test_supersede_missing_old_raises(self, sdk):
        # #432: supersede_point raises ValueError for a missing old point
        # (the pre-#432 {"invalidated": False} contract was superseded by
        # the #432 terminal guard).
        new = _make_point(sdk, content="new")
        with pytest.raises(ValueError, match="No point"):
            sdk._supersede_point("missing-old", new["id"])

    def test_invalidate_sets_outdated_and_corrects_edge(self, sdk):
        old = _make_point(sdk, content="old claim")
        new = _make_point(sdk, content="new claim")
        result = sdk._invalidate_point(old["id"], new["id"])
        assert result["invalidated"] is True
        assert result["id"] == old["id"]
        assert result["corrected_by"] == new["id"]
        # Verify outdated flag persisted
        old_after = sdk._get_point(old["id"])
        assert old_after["outdated"] is True
        # Verify CORRECTS edge exists (traverse outgoing from new)
        corrected = _corrects_into(sdk, new["id"])
        assert len(corrected) == 1
        assert corrected[0]["id"] == old["id"]

    def test_invalidate_missing_old_is_false(self, sdk):
        # #330: invalidate_point must not report success for a missing old point
        new = _make_point(sdk, content="new")
        result = sdk._invalidate_point("missing-old", new["id"])
        assert result["invalidated"] is False
        assert result["id"] == "missing-old"
        assert result["corrected_by"] == new["id"]
        # No CORRECTS edge was created
        corrected = _corrects_into(sdk, new["id"])
        assert len(corrected) == 0

    def test_invalidate_self_raises(self, sdk):
        # #330: a self-CORRECTS edge poisons traversal/credibility — must raise
        old = _make_point(sdk, content="old")
        with pytest.raises(ValueError):
            sdk._invalidate_point(old["id"], old["id"])
        assert not sdk._get_point(old["id"]).get("outdated")
        assert len(_corrects_into(sdk, old["id"])) == 0

    def test_supersede_idempotent_corrects_edge(self, sdk):
        # #432: repeated supersede is an illegal transition (superseded is
        # terminal). The CORRECTS edge from the first call is still unique.
        old = _make_point(sdk, content="old-sup")
        new = _make_point(sdk, content="new-sup")
        sdk._supersede_point(old["id"], new["id"])
        with pytest.raises(ValueError, match="already terminal"):
            sdk._supersede_point(old["id"], new["id"])
        corrected = _corrects_into(sdk, new["id"])
        assert len(corrected) == 1, "CORRECTS edge duplicated on re-supersede"

    def test_invalidate_idempotent_corrects_edge(self, sdk):
        # #330: re-invalidating the same pair must not duplicate CORRECTS.
        # #2498: the repeat is now an ILLEGAL transition — the shared lifecycle
        # guard treats the `outdated=true` flag invalidate just wrote as
        # terminal, so the second call raises instead of re-asserting. The old
        # #330 re-assert moved `expiredAt` forward and MERGEd one CORRECTS edge
        # per distinct corrector onto a node every read surface already
        # excludes. The first call's CORRECTS edge stays unique.
        old = _make_point(sdk, content="old")
        new = _make_point(sdk, content="new")
        r1 = sdk._invalidate_point(old["id"], new["id"])
        assert r1["invalidated"] is True
        with pytest.raises(ValueError, match="already terminal"):
            sdk._invalidate_point(old["id"], new["id"])
        corrected = _corrects_into(sdk, new["id"])
        assert len(corrected) == 1, "CORRECTS edge duplicated on re-invalidate"

    def test_supersede_missing_new_raises(self, sdk):
        # #547: missing new point would orphan an outdated old — must raise
        old = _make_point(sdk, content="old")
        with pytest.raises(ValueError):
            sdk._supersede_point(old["id"], "missing-new")
        # Old point must NOT be marked outdated (no partial write)
        assert not sdk._get_point(old["id"]).get("outdated")
        # No CORRECTS edge
        assert len(_corrects_into(sdk, old["id"])) == 0

    def test_supersede_self_raises(self, sdk):
        # #547: a self-CORRECTS edge poisons traversal — must raise
        old = _make_point(sdk, content="old")
        with pytest.raises(ValueError):
            sdk._supersede_point(old["id"], old["id"])
        assert not sdk._get_point(old["id"]).get("outdated")
        assert len(_corrects_into(sdk, old["id"])) == 0


class TestClose:
    def test_no_crash(self, sdk):
        sdk.close()
        # should not raise on double close
        sdk.close()

    def test_can_reopen(self, sdk):
        sdk.close()
        # methods re-init the projection on next call (lazy init)
        p = sdk._create_point("statement", "after close")
        assert "id" in p


# ── annotate_operator ────────────────────────────────────────────────

class TestAnnotateOperator:
    def test_valid_operator(self, sdk):
        a, b = _make_point(sdk, content="A"), _make_point(sdk, content="B")
        op = sdk._create_operator("IMPL", a["id"], [b["id"]])
        result = sdk._annotate_operator(op["id"], 0.1, 0.8, 0.7, 0.9)
        assert result["annotator_bias"] == 0.1
        assert result["annotator_precision"] == 0.8
        assert result["annotator_consistency"] == 0.7
        assert result["annotator_directness"] == 0.9

    def test_nonexistent_id_raises(self, sdk):
        with pytest.raises(ValueError, match="not found"):
            sdk._annotate_operator("nonexistent-id", 0.5, 0.5, 0.5, 0.5)

    def test_non_operator_raises(self, sdk):
        p = _make_point(sdk, content="not an operator")
        with pytest.raises(ValueError, match="not an operator"):
            sdk._annotate_operator(p["id"], 0.5, 0.5, 0.5, 0.5)

    def test_out_of_range_raises(self, sdk):
        a, b = _make_point(sdk), _make_point(sdk)
        op = sdk._create_operator("IMPL", a["id"], [b["id"]])
        with pytest.raises(ValueError, match="bias must be 0-1"):
            sdk._annotate_operator(op["id"], -0.1, 0.5, 0.5, 0.5)
        with pytest.raises(ValueError, match="precision must be 0-1"):
            sdk._annotate_operator(op["id"], 0.5, 1.5, 0.5, 0.5)

    def test_boundary_values(self, sdk):
        a, b = _make_point(sdk), _make_point(sdk)
        op = sdk._create_operator("IMPL", a["id"], [b["id"]])
        result = sdk._annotate_operator(op["id"], 0.0, 1.0, 0.0, 1.0)
        assert result["annotator_bias"] == 0.0
        assert result["annotator_precision"] == 1.0

    def test_zombie_operator(self, sdk):
        a, b = _make_point(sdk), _make_point(sdk)
        op = sdk._create_operator("IMPL", a["id"], [b["id"]])
        sdk._delete_point(a["id"])
        sdk._delete_point(b["id"])
        # annotating orphaned operator should still succeed
        result = sdk._annotate_operator(op["id"], 0.5, 0.5, 0.5, 0.5)
        assert result["annotator_bias"] == 0.5


# ── mitigate_operator ────────────────────────────────────────────────

class TestMitigateOperator:
    def test_valid_mitigation(self, sdk):
        a, b = _make_point(sdk), _make_point(sdk)
        op = sdk._create_operator("IMPL", a["id"], [b["id"]])
        result = sdk._mitigate_operator(op["id"], "sample too small", 0.3)
        assert result["pointKind"] == "statement"
        assert "[MITIGATION] sample too small" in result["content"]
        assert result["mitigation_strength"] == 0.3

    def test_non_operator_raises(self, sdk):
        p = _make_point(sdk)
        with pytest.raises(ValueError, match="not an operator"):
            sdk._mitigate_operator(p["id"], "reason")

    def test_nonexistent_operator_raises(self, sdk):
        with pytest.raises(ValueError, match="not found"):
            sdk._mitigate_operator("nonexistent", "reason")

    def test_invalid_strength_raises(self, sdk):
        a, b = _make_point(sdk), _make_point(sdk)
        op = sdk._create_operator("IMPL", a["id"], [b["id"]])
        with pytest.raises(ValueError, match="strength must be 0-1"):
            sdk._mitigate_operator(op["id"], "reason", 1.5)

    def test_idempotent(self, sdk):
        a, b = _make_point(sdk), _make_point(sdk)
        op = sdk._create_operator("IMPL", a["id"], [b["id"]])
        first = sdk._mitigate_operator(op["id"], "reason v1", 0.3)
        # Same reason updates the existing relevance modifier in place.
        second = sdk._mitigate_operator(op["id"], "reason v1", 0.7)
        assert first["id"] == second["id"]
        assert "reason v1" in second["content"]
        assert second["mitigation_strength"] == 0.7
        # Under ONTOLOGY v3.47 (P14), a distinct reason attaches an independent
        # relevance modifier Point on the same operator rather than overwriting.
        third = sdk._mitigate_operator(op["id"], "reason v2", 0.4)
        assert third["id"] != first["id"]
        assert "reason v2" in third["content"]
        assert third["mitigation_strength"] == 0.4

    def test_strength_default(self, sdk):
        a, b = _make_point(sdk), _make_point(sdk)
        op = sdk._create_operator("IMPL", a["id"], [b["id"]])
        result = sdk._mitigate_operator(op["id"], "reason")
        assert result["mitigation_strength"] == 0.5


# ── list_tags + query_points_by_tag (#215) ─────────────────────────

class TestListTags:
    def test_empty_graph(self, sdk):
        """Empty graph returns empty list."""
        assert sdk.graph_overview("tags") == []

    def test_single_tag(self, sdk):
        p = sdk._create_point("statement", "tagged content", tags=["alpha"])  # noqa: F841
        tags = sdk.graph_overview("tags")
        assert len(tags) == 1
        assert tags[0]["name"] == "alpha"
        assert tags[0]["count"] == 1

    def test_multiple_points_same_tag(self, sdk):
        sdk._create_point("statement", "first", tags=["shared"])
        sdk._create_point("statement", "second", tags=["shared"])
        tags = sdk.graph_overview("tags")
        assert len(tags) == 1
        assert tags[0]["name"] == "shared"
        assert tags[0]["count"] == 2

    def test_multiple_tags(self, sdk):
        sdk._create_point("statement", "a", tags=["alpha", "beta"])
        sdk._create_point("statement", "b", tags=["beta", "gamma"])
        tags = sdk.graph_overview("tags")
        names = {t["name"] for t in tags}
        assert names == {"alpha", "beta", "gamma"}
        # alpha tagged 1 point, beta 2, gamma 1
        by_name = {t["name"]: t["count"] for t in tags}
        assert by_name["alpha"] == 1
        assert by_name["beta"] == 2
        assert by_name["gamma"] == 1

    def test_untagged_point_not_counted(self, sdk):
        sdk._create_point("statement", "no tags here")
        sdk._create_point("statement", "tagged", tags=["solo"])
        tags = sdk.graph_overview("tags")
        assert len(tags) == 1
        assert tags[0]["name"] == "solo"
        assert tags[0]["count"] == 1


class TestQueryPointsByTag:
    def test_no_match(self, sdk):
        """Querying a non-existent tag returns empty list."""
        assert sdk._query_points_by_tag("nonexistent") == []

    def test_single_point(self, sdk):
        p = sdk._create_point("statement", "find me", tags=["alpha"])
        results = sdk._query_points_by_tag("alpha")
        assert len(results) == 1
        assert results[0]["id"] == p["id"]
        assert results[0]["content"] == "find me"

    def test_multiple_points_same_tag(self, sdk):
        p1 = sdk._create_point("statement", "first", tags=["shared"])
        p2 = sdk._create_point("statement", "second", tags=["shared"])
        results = sdk._query_points_by_tag("shared")
        assert len(results) == 2
        ids = {r["id"] for r in results}
        assert ids == {p1["id"], p2["id"]}

    def test_point_with_multiple_tags(self, sdk):
        p = sdk._create_point("statement", "multi-tagged", tags=["alpha", "beta"])
        # Querying alpha returns the point
        alpha_results = sdk._query_points_by_tag("alpha")
        assert len(alpha_results) == 1
        assert alpha_results[0]["id"] == p["id"]
        # Querying beta also returns the same point
        beta_results = sdk._query_points_by_tag("beta")
        assert len(beta_results) == 1
        assert beta_results[0]["id"] == p["id"]

    def test_mixed_untagged_excluded(self, sdk):
        sdk._create_point("statement", "untagged")
        tagged = sdk._create_point("statement", "tagged", tags=["alpha"])
        results = sdk._query_points_by_tag("alpha")
        assert len(results) == 1
        assert results[0]["id"] == tagged["id"]

    def test_tag_case_insensitive_skos_topic(self, sdk):
        """#15782: SKOS Topic Concepts normalize case-insensitively ('Alpha' == 'alpha')."""
        p = sdk._create_point("statement", "x", tags=["Alpha"])
        assert [r["id"] for r in sdk._query_points_by_tag("alpha")] == [p["id"]]
        assert [r["id"] for r in sdk._query_points_by_tag("Alpha")] == [p["id"]]


# ── update_point tag sync + orphan Tag GC (#485) ──────────────────

class TestUpdatePointTags:
    """update_point keeps TAGGED edges consistent with the n.tags property
    (#485). Before the fix, update_point set the property but left edges
    stale, so query_points_by_tag missed updated points."""

    def test_update_adds_tags_and_query_returns_point(self, sdk):
        """Updating a point with tags creates TAGGED edges + Tag nodes."""
        p = sdk._create_point("statement", "tagged later")
        assert sdk._query_points_by_tag("alpha") == []
        sdk._update_point(p["id"], tags=["alpha"])
        results = sdk._query_points_by_tag("alpha")
        assert len(results) == 1
        assert results[0]["id"] == p["id"]
        # n.tags property and list_tags agree
        assert sdk._get_point(p["id"])["tags"] == ["alpha"]
        by_name = {t["name"]: t["count"] for t in sdk.graph_overview("tags")}
        assert by_name["alpha"] == 1

    def test_update_removes_tag_deletes_edge(self, sdk):
        """Removing a tag deletes the TAGGED edge — query stops returning it."""
        p = sdk._create_point("statement", "multi", tags=["alpha", "beta"])
        sdk._update_point(p["id"], tags=["alpha"])
        assert sdk._query_points_by_tag("beta") == []
        assert [r["id"] for r in sdk._query_points_by_tag("alpha")] == [p["id"]]
        assert sdk._get_point(p["id"])["tags"] == ["alpha"]

    def test_update_replaces_all_tags(self, sdk):
        """A full tag swap leaves no stale edges behind."""
        p = sdk._create_point("statement", "swap", tags=["old1", "old2"])
        sdk._update_point(p["id"], tags=["new1"])
        for stale in ("old1", "old2"):
            assert sdk._query_points_by_tag(stale) == [], f"{stale} edge not removed"
        assert len(sdk._query_points_by_tag("new1")) == 1

    def test_update_clears_tags_with_empty_list(self, sdk):
        """tags=[] removes all TAGGED edges for the point."""
        p = sdk._create_point("statement", "clear", tags=["alpha"])
        sdk._update_point(p["id"], tags=[])
        assert sdk._query_points_by_tag("alpha") == []
        # point still exists, just untagged
        assert sdk._get_point(p["id"])["id"] == p["id"]
        assert sdk._get_point(p["id"]).get("tags") == []

    def test_update_nested_props_tags(self, sdk):
        """MCP-style props={'tags': [...]} shape is synced too (#218)."""
        p = sdk._create_point("statement", "nested")
        sdk._update_point(p["id"], props={"tags": ["gamma"]})
        assert [r["id"] for r in sdk._query_points_by_tag("gamma")] == [p["id"]]

    def test_update_removal_gc_orphan_tag(self, sdk):
        """#15782 OD-4: untagging leaves the Topic Concept intact with count 0."""
        p = sdk._create_point("statement", "solo", tags=["only"])
        sdk._update_point(p["id"], tags=[])
        assert sdk._query_points_by_tag("only") == []
        tags = {t["name"]: t["count"] for t in sdk.graph_overview("tags")}
        assert tags.get("only") == 0

    def test_update_non_list_tags_no_crash(self, sdk):
        """Non-list tag values match create_point: property set, no edge sync."""
        p = sdk._create_point("statement", "scalar", tags=["alpha"])
        sdk._update_point(p["id"], tags="not-a-list")
        # edges untouched — old edge still there
        assert len(sdk._query_points_by_tag("alpha")) == 1

    def test_update_none_clears_tags(self, sdk):
        """tags=None normalizes to [] like create_point — clears edges, no stale
        state left behind by the 'clear' idiom (#485)."""
        p = sdk._create_point("statement", "clear-none", tags=["alpha"])
        sdk._update_point(p["id"], tags=None)
        assert sdk._query_points_by_tag("alpha") == []
        assert sdk._get_point(p["id"]).get("tags") is None

    def test_update_object_branch_tags(self, sdk):
        """The :Point:Object branch (SET n += $props whole-dict + version bump)
        also syncs TAGGED edges (#485)."""
        p = sdk._create_point("statement", "entity-ish")
        proj = sdk._get_proj()
        proj.g.query("MATCH (n:Point {id:$id}) SET n:Object", params={"id": p["id"]})
        sdk._update_point(p["id"], tags=["objtag"])
        assert [r["id"] for r in sdk._query_points_by_tag("objtag")] == [p["id"]]
        assert sdk._get_point(p["id"])["version"] == 1  # Object branch bumps version
        sdk._update_point(p["id"], tags=[])
        assert sdk._query_points_by_tag("objtag") == []

    def test_update_nonexistent_point_no_orphan(self, sdk):
        """update_point on a non-existent id must not create phantom :Tag
        nodes (empty MATCH short-circuits the MERGEs)."""
        sdk._update_point("000000000000-000000000000", tags=["phantom"])
        assert sdk.graph_overview("tags") == []

    def test_int_tag_names_roundtrip(self, sdk):
        """Non-string (int) tag names are param-bound and round-trip."""
        p = sdk._create_point("statement", "ints", tags=[123])
        assert [r["id"] for r in sdk._query_points_by_tag(123)] == [p["id"]]
        names = {t["name"] for t in sdk.graph_overview("tags")}
        assert "123" in names

    def test_update_shared_tag_survives_removal(self, sdk):
        """Removing a tag from one point leaves the Tag intact if another
        point still uses it (GC only deletes truly orphaned Tags)."""
        a = sdk._create_point("statement", "a", tags=["shared"])
        b = sdk._create_point("statement", "b", tags=["shared"])  # noqa: F841
        sdk._update_point(a["id"], tags=[])
        tags = sdk.graph_overview("tags")
        assert len(tags) == 1
        assert tags[0]["name"] == "shared"
        assert tags[0]["count"] == 1

    def test_dedup_syncs_tags(self, sdk):
        """create_point(dedup=True) routes through update_point — tags reconcile
        to the latest call (no stale edges from the earlier tags)."""
        sdk._create_point("statement", "same content", tags=["first"])
        sdk._create_point("statement", "same content", dedup=True, tags=["second"])
        assert sdk._query_points_by_tag("first") == []
        assert len(sdk._query_points_by_tag("second")) == 1


class TestOrphanTagGC:
    """delete_point garbage-collects orphaned :Tag nodes (#485)."""

    def test_delete_gc_orphan_tags(self, sdk):
        """#15782 OD-4: deleting the only tagged point keeps the Topic Concept with count 0."""
        p = sdk._create_point("statement", "only tagged", tags=["alpha"])
        assert len(sdk.graph_overview("tags")) == 1
        sdk._delete_point(p["id"])
        tags = {t["name"]: t["count"] for t in sdk.graph_overview("tags")}
        assert tags.get("alpha") == 0

    def test_delete_keeps_shared_tag(self, sdk):
        """A tag still used by another point survives GC."""
        p1 = sdk._create_point("statement", "one", tags=["shared"])
        sdk._create_point("statement", "two", tags=["shared"])
        sdk._delete_point(p1["id"])
        tags = sdk.graph_overview("tags")
        assert len(tags) == 1
        assert tags[0]["name"] == "shared"
        assert tags[0]["count"] == 1


# ── #329: write-side rejection of server-managed fields ─────────────

class TestSanitizeProps:
    def test_create_document_rejects_sourcepath_and_id(self, sdk):
        with pytest.raises(ValueError, match="server-managed"):
            sdk._create_document("Doc", "planDoc", sourcePath="/etc/passwd")
        with pytest.raises(ValueError, match="server-managed"):
            sdk._create_document("Doc", "planDoc", source_path="/etc/passwd")
        with pytest.raises(ValueError, match="server-managed"):
            sdk._create_document("Doc", "planDoc", id="/etc/passwd")

    def test_create_document_clean_has_no_sourcepath(self, sdk):
        """Positive: a clean create_document stores no sourcePath property."""
        doc = sdk._create_document("Clean", "planDoc")
        assert "sourcePath" not in doc

    def test_create_document_links_extracted_from_source(self, sdk):
        """#394 + D10: create_document wires the document Source → Source via
        extractedFrom (a document is a :Source)."""
        doc = sdk._create_document(
            "Sourced", "planDoc", extractedFrom="https://docs.example.com/spec"
        )
        proj = sdk._get_proj()
        r = proj.g.query(
            "MATCH (d:Source {url:$did})-[:extractedFrom]->(s:Source {url:$url}) "
            "RETURN count(*) > 0",
            params={"did": doc["id"], "url": "https://docs.example.com/spec"},
        ).result_set
        assert r[0][0] is True

    def test_create_document_no_extracted_from_no_edge(self, sdk):
        """#394 + D10: without extractedFrom, no extractedFrom edge is created."""
        doc = sdk._create_document("Unsourced", "planDoc")
        proj = sdk._get_proj()
        r = proj.g.query(
            "MATCH (d:Source {url:$did})-[:extractedFrom]->(s) RETURN count(s)",
            params={"did": doc["id"]},
        ).result_set
        assert r[0][0] == 0

    def test_update_entity_rejects_sourcepath_and_id(self, sdk):
        doc = sdk._create_document("Upd", "planDoc")
        did = doc["id"]
        with pytest.raises(ValueError, match="server-managed"):
            sdk.update_knowledge(did, sourcePath="/etc/passwd")
        with pytest.raises(ValueError, match="server-managed"):
            sdk.update_knowledge(did, source_path="/etc/passwd")
        # #11609 Phase 2 replaced `update_entity` with `update_knowledge`, whose
        # first parameter IS named `id` — so the TOP-LEVEL spelling binds to the
        # signature and raises TypeError at the call site, exactly like
        # `update_point` below (`test_update_point_rejects_id_and_sourcepath`
        # records that same shape). Node identity is never mutated either way.
        with pytest.raises(TypeError):
            sdk.update_knowledge(did, **{"id": "evil"})
        # ⛔ …and the guard MESSAGE is not lost with it: the nested spelling that
        # `update_knowledge` accepts reaches the named refusal, so a caller who
        # tries to set the id still learns WHY it is refused.
        with pytest.raises(ValueError, match="server-managed"):
            sdk.update_knowledge(did, props={"id": "evil"})

    def test_update_point_rejects_id_and_sourcepath(self, sdk):
        p = sdk._create_point("statement", "A")
        # id binds to the signature → TypeError at the call site (never
        # silently mutates node identity)
        with pytest.raises(TypeError):
            sdk._update_point(p["id"], **{"id": "evil"})
        with pytest.raises(ValueError, match="server-managed"):
            sdk._update_point(p["id"], sourcePath="/etc/passwd")
        with pytest.raises(ValueError, match="server-managed"):
            sdk._update_point(p["id"], source_path="/etc/passwd")

    def test_create_event_document_mint_safe_and_unsafe_ids(self, sdk):
        # Safe basename id mints a document Source (D10: a document is a :Source)
        sdk._create_event("ev1", "meeting", object="session-2026-08-07.md", objectType="Document")
        rows = sdk._get_proj().g.query(
            "MATCH (s:Source {url:$id}) RETURN count(s)",
            params={"id": "session-2026-08-07.md"},
        ).result_set
        assert rows[0][0] == 1
        # Unsafe id → ValueError at write
        with pytest.raises(ValueError, match="Invalid document id"):
            sdk._create_event("ev2", "meeting", object="/etc/passwd", objectType="Document")
        with pytest.raises(ValueError, match="Invalid document id"):
            sdk._create_event("ev3", "meeting", object="../x", objectType="Document")

    def test_create_point_explicit_id_preserved(self, sdk):
        """Operator explicit-id path (create_point props.pop('id')) still works."""
        import uuid
        pid = f"op-{uuid.uuid4().hex[:8]}"
        p = sdk._create_point("statement", "Explicit", id=pid)
        assert p["id"] == pid


class TestDocumentFtsPostRetrievalFilters:
    """D10 (#5026): ``tortoise_fts_query(entity_type='document')`` must
    address the document :Source on EVERY post-retrieval clause. The kind
    filter and the recency re-rank interpolate a graph label + id field into
    Cypher; before the fix the label was still ``:Document`` (matches nothing
    ⇒ ``kind_ids`` empty ⇒ results silently emptied) and the id field was
    ``id`` instead of ``url``."""

    def test_document_with_kind_returns_the_document(self, sdk):
        doc = sdk._create_document("Licensing Brief", "brief")
        hits = sdk._tortoise_fts_query("licensing", entity_type="document",
                                      kind="brief")
        ids = {h["id"] for h in hits}
        assert doc["id"] in ids, \
            f"document emptied by the post-retrieval kind filter: {hits}"
        assert all(h.get("point_kind") == "brief" for h in hits), hits


# ── Phase-4 promotion + draft queue (#785) ────────────────────────────
# promote_point: reviewer-gated draft→live, batch quarantine lock, R16
# zombie-operator prevention, already-live no-op (DE2E-N9).
# list_drafts: J-5 draft queue for promotion review.

def _set_status(sdk, pid, status):
    """Direct status write — test seam for pre-#780 paths (create_operator now
    writes the operator's status itself — 'live' on the default posture, 'draft'
    on the extraction one, #5089 — and auto-promotes the source, #131)."""
    sdk._get_proj().g.query(
        "MATCH (n:Point {id:$id}) SET n.status=$st",
        params={"id": pid, "st": status},
    )


def _make_draft_operator(sdk, op_type, inputs, *, label=None):
    """Hand-build a DRAFT operator node with edges (simulates #780's
    create_operator(promote_source=False) output; on main that flag does not
    exist yet). Returns the operator point dict."""
    from tortoise.ids import ulid
    proj = sdk._get_proj()
    oid = ulid()
    proj.g.query(
        "CREATE (o:Point {id:$id, is_operator:true, op_type:$op, status:'draft'"
        + (", label:$label" if label else "") + "})",
        params={"id": oid, "op": op_type, "label": label},
    )
    for i, pid in enumerate(inputs):
        proj.g.query(
            "MATCH (o:Point {id:$oid}), (s:Point {id:$sid}) "
            "CREATE (o)-[:NAND {idx:$i}]->(s)",
            params={"oid": oid, "sid": pid, "i": i},
        )
    return sdk._get_point(oid)


class TestPromotePoint:
    def test_promote_draft_to_live(self, sdk):
        p = _make_point(sdk, status="draft")
        res = sdk._promote_point(p["id"])
        assert res["promoted"] is True
        assert res["status"] == "live"
        assert res["reviewed"] is True
        live = sdk._get_point(p["id"])
        assert live["status"] == "live"
        assert live["reviewed"] is True
        assert "promotedAt" in live

    def test_promote_already_live_is_noop(self, sdk):
        # DE2E-N9: already-live promote → no-op, no error.
        p = _make_point(sdk, status="live")
        res = sdk._promote_point(p["id"])
        assert res == {"id": p["id"], "status": "live", "promoted": False,
                       "blocked": False, "reason": "already_live"}

    def test_promote_terminal_point_is_blocked(self, sdk):
        p = _make_point(sdk, status="draft")
        sdk._retract_point(p["id"])
        res = sdk._promote_point(p["id"])
        assert res["blocked"] is True
        assert res["reason"] == "not_draft"
        assert res["status"] == "retracted"

    def test_promote_missing_point_raises(self, sdk):
        with pytest.raises(ValueError, match="No point"):
            sdk._promote_point("no-such-point")

    def test_promote_blocked_on_quarantined_batch(self, sdk):
        from tortoise.mining import quarantine_batch
        p = _make_point(sdk, status="draft", batch_id="qb1")
        quarantine_batch(sdk._get_proj(), "qb1", reason="EP drift (W-3)")
        res = sdk._promote_point(p["id"])
        assert res == {"id": p["id"], "status": "draft", "promoted": False,
                       "blocked": True, "reason": "batch_quarantined",
                       "batch_id": "qb1"}
        assert sdk._get_point(p["id"])["status"] == "draft"  # stays draft

    def test_promote_not_blocked_by_unregistered_batch(self, sdk):
        p = _make_point(sdk, status="draft", batch_id="never-ran")
        res = sdk._promote_point(p["id"])
        assert res["promoted"] is True

    def test_r16_operator_promoted_once_all_endpoints_live(self, sdk):
        a = _make_point(sdk, status="draft")
        b = _make_point(sdk, status="draft")
        op = _make_draft_operator(sdk, "NAND", [a["id"], b["id"]])
        assert op["status"] == "draft"
        # promote only A → operator must stay draft (B not live yet)
        sdk._promote_point(a["id"])
        assert sdk._get_point(op["id"])["status"] == "draft"
        # promote B → all endpoints live → R16 promotes the operator
        res = sdk._promote_point(b["id"])
        assert res["operator_nodes_promoted"] == [op["id"]]
        assert sdk._get_point(op["id"])["status"] == "live"

    def test_r16_no_promote_for_operator_with_live_endpoints_only(self, sdk):
        # operator whose endpoints were ALREADY live before this promote
        a = _make_point(sdk, status="live")
        b = _make_point(sdk, status="draft")
        op = _make_draft_operator(sdk, "IMPL", [a["id"], b["id"]])
        # promoting b: endpoint a is live, b now live → operator promotes
        res = sdk._promote_point(b["id"])
        assert op["id"] in res["operator_nodes_promoted"]

    def test_r16_skips_live_operator_nodes(self, sdk):
        # an operator node already live (event-path default) is not re-promoted
        a = _make_point(sdk, status="draft")
        b = _make_point(sdk, status="draft")
        op = _make_draft_operator(sdk, "NAND", [a["id"], b["id"]])
        _set_status(sdk, op["id"], "live")
        sdk._promote_point(a["id"])
        res = sdk._promote_point(b["id"])
        assert res["operator_nodes_promoted"] == []

    def test_r16_refuses_an_operator_over_a_flag_dead_endpoint(self, sdk):
        """#10828: `outdated=true` with `status` still `live` is a DEAD endpoint.

        `invalidate_point` sets the flag and deliberately leaves the status
        alone, so the R16 gate's status-only read admitted an operator over an
        endpoint EP has already stripped: the operator flipped `live`, the
        factor degenerated, and it stayed live over a dead endpoint for good.
        The measured `(status='live', outdated=true)` shape is staged below and
        asserted before the gate is asked, so this test cannot pass on a graph
        that never held it.
        """
        live_endpoint = _make_point(sdk, status="draft", content="fresh claim")
        dead = _make_point(sdk, status="live", content="claim to be invalidated")
        replacement = _make_point(sdk, status="live", content="the correction")
        sdk._invalidate_point(dead["id"], replacement["id"])
        # The staged shape IS the defect: status untouched, flag set.
        dead_point = sdk._get_point(dead["id"])
        assert dead_point["status"] == "live", (
            "#10828's premise: invalidate_point leaves the status alone")
        assert dead_point["outdated"] is True

        op = _make_draft_operator(sdk, "NAND", [live_endpoint["id"], dead["id"]])
        res = sdk._promote_point(live_endpoint["id"])

        assert res["operator_nodes_promoted"] == [], (
            "an operator over a flag-dead endpoint must NOT be promoted — "
            "EP strips that input, so the promotion buys a degenerate factor "
            "and a permanently-live operator over a dead endpoint")
        assert sdk._get_point(op["id"])["status"] == "draft"

    def test_r16_still_promotes_over_live_endpoints_that_are_not_flag_dead(
            self, tmp_path):
        """The flag arm must not be bought with the live arm: the same shape
        with `outdated` FALSE still promotes, and the `OperatorPromoted` event
        is still journalled for it, so the fix cannot re-create #10137's "an
        operator nothing promotes" and cannot leave the graph and the JSONL
        disagreeing about a promotion (#548, review #944).

        An event log of its own, because the promotion's event is the half a
        status read alone cannot show."""
        import json

        sdk = TortoiseSDK(db_path=str(tmp_path / "t.db"),
                          event_log_path=str(tmp_path / "events.jsonl"))
        try:
            a = _make_point(sdk, status="draft", content="a")
            b = _make_point(sdk, status="live", content="b")
            op = _make_draft_operator(sdk, "NAND", [a["id"], b["id"]])
            assert sdk._get_point(b["id"]).get("outdated") is not True
            res = sdk._promote_point(a["id"])
            assert res["operator_nodes_promoted"] == [op["id"]]
            assert sdk._get_point(op["id"])["status"] == "live"
            types = [json.loads(line).get("type")
                     for line in (tmp_path / "events.jsonl").read_text().splitlines()
                     if line.strip()]
            assert "OperatorPromoted" in types, (
                "the flag arm must not cost the journalled promotion: a graph "
                "write with no event is a rebuild divergence")
        finally:
            sdk.close()

    def test_promote_emits_point_promoted_event(self, tmp_path):
        sdk = TortoiseSDK(db_path=str(tmp_path / "t.db"),
                          event_log_path=str(tmp_path / "events.jsonl"))
        p = _make_point(sdk, status="draft")
        sdk._promote_point(p["id"])
        log = sdk._get_event_log()
        assert log is not None
        types = [e["type"] for e in log.read_all() if e.get("type")]
        assert "PointPromoted" in types
        sdk.close()


def test_de2e8_contradiction_propagates_after_promotion(sdk):
    """DE2E-8 tail: after both NAND endpoints promote, the incident operator
    node goes live and the contradiction propagates through EP (live→live)."""
    from tortoise.ep import TortoiseEP

    a = _make_point(sdk, status="draft", content="A: port is 16379")
    b = _make_point(sdk, status="draft", content="B: port is 16380")
    op = _make_draft_operator(sdk, "NAND", [a["id"], b["id"]])
    # Evidence: both claims individually strong before promotion.
    for pid in (a["id"], b["id"]):
        sdk._get_proj().g.query(
            "MATCH (n:Point {id:$id}) SET n.ep_alpha=$al, n.ep_beta=$be, "
            "n.baseline_set=true",
            params={"id": pid, "al": 8.0, "be": 1.0},
        )
    sdk._promote_point(a["id"])
    sdk._promote_point(b["id"])
    assert sdk._get_point(op["id"])["status"] == "live", (
        "R16: operator must go live once ALL endpoints are live"
    )

    # The contradiction is now live→live: EP must move BOTH posteriors down
    # from their strong priors (mutual exclusion crushes equal-strength sides).
    proj = sdk._get_proj()
    rows = proj.g.query(
        "MATCH (n:Point) WHERE n.baseline_set = true AND n.ep_alpha IS NOT NULL "
        "RETURN n.id, n.ep_alpha, n.ep_beta"
    ).result_set
    evidence = {r[0]: (r[1], r[2]) for r in rows}
    ep = TortoiseEP(proj, damping=0.5, n_quad=12, max_iter=50, tol=1e-3,
                    evidence=evidence)
    iters, converged = ep.run([op["id"]], max_hops=2)  # noqa: RUF059
    assert converged
    for pid in (a["id"], b["id"]):
        r = proj.g.query(
            "MATCH (n:Point {id:$id}) "
            "RETURN coalesce(n.posterior_alpha, n.ep_alpha, 1.0), "
            "       coalesce(n.posterior_beta, n.ep_beta, 1.0)",
            params={"id": pid},
        ).result_set
        al, be = r[0][0], r[0][1]
        mean = al / (al + be)
        # Under ONTOLOGY v3.47 (P3 strong-prior resistance + P4 unified base
        # weight 4.0), mutual exclusion pulls both strong (8, 1) priors (0.889)
        # down materially without crushing them past 0.80.
        assert mean < 0.86, (
            f"NAND contradiction must suppress the promoted claim's "
            f"posterior (mean {mean:.3f} vs prior 0.889)"
        )


def test_promote_operator_node_is_blocked(sdk):
    """promote_point on an operator node must be blocked — operators only go
    live via the R16 endpoint gate (review #944)."""
    a = _make_point(sdk, status="draft", content="a")
    b = _make_point(sdk, status="draft", content="b")
    op = _make_draft_operator(sdk, "NAND", [a["id"], b["id"]])
    res = sdk._promote_point(op["id"])
    assert res["blocked"] is True
    assert res["reason"] == "is_operator"
    assert sdk._get_point(op["id"])["status"] == "draft"


def test_r16_skips_unset_status_operator(sdk):
    """Unset-status (legacy, pre-#780) operator nodes are LIVE under the
    canonical read model — R16 must NOT promote them or emit spurious
    OperatorPromoted events (review #944)."""
    import tempfile  # noqa: I001
    import json
    tmp = tempfile.mkdtemp()
    sdk2 = TortoiseSDK(db_path=os.path.join(tmp, "t.db"),
                       event_log_path=os.path.join(tmp, "events.jsonl"))
    a = _make_point(sdk2, status="draft", content="a")
    b = _make_point(sdk2, status="draft", content="b")
    # Legacy shape: operator node with NO status property. Built explicitly
    # (#5089): create_operator used to write no operator status, and now writes
    # one — the W-3 gate must still catch the legacy shape either way.
    op = _make_draft_operator(sdk2, "NAND", [a["id"], b["id"]])
    sdk2._get_proj().g.query(
        "MATCH (o:Point {id:$id}) REMOVE o.status", params={"id": op["id"]})
    assert sdk2._get_point(op["id"]).get("status") is None
    res = sdk2._promote_point(a["id"])
    assert res["operator_nodes_promoted"] == [], (
        "unset-status operator must NOT be re-promoted"
    )
    res2 = sdk2._promote_point(b["id"])
    assert res2["operator_nodes_promoted"] == []
    assert sdk2._get_point(op["id"]).get("status") is None
    lines = open(os.path.join(tmp, "events.jsonl")).read().splitlines()  # noqa: SIM115
    types = [json.loads(l).get("type") for l in lines]  # noqa: E741
    assert "OperatorPromoted" not in types, (
        "no spurious OperatorPromoted for a live-by-projection operator"
    )
    sdk2.close()


def test_update_content_replay_hash_parity(tmp_path):
    """#1904 replay parity: the live graph's stored content_hash for an
    edited point equals the hash the JSONL replay derives from the replayed
    content (PointRevised.new_content). Before the fix the stored hash stayed
    at sha256("X") while the replay content was "Y" — live graph and replay
    diverged.

    #4282 re-aimed the final re-insert probe at `create_point(..., dedup=True)`;
    `create_or_update_point` was deleted. The parity legs above it are the
    reason this test exists and none of them names a deleted method.
    """
    import hashlib
    import json

    from tortoise.projection import fold  # replay single source of truth

    event_log = tmp_path / "events.jsonl"
    sdk = TortoiseSDK(db_path=str(tmp_path / "t.db"),
                      event_log_path=str(event_log))
    p = sdk._create_point("statement", "X")
    sdk._update_point(p["id"], content="Y")
    live_hash = sdk._get_point(p["id"])["content_hash"]
    assert live_hash == hashlib.sha256(b"Y").hexdigest()

    # fold() is the replay's single source of truth (projection module
    # contract): the replayed content determines the derived hash.
    events = [json.loads(l) for l in event_log.read_text().splitlines()]  # noqa: E741
    replayed = fold(events)[p["id"]]
    assert replayed["content"] == "Y"
    assert live_hash == hashlib.sha256(
        replayed["content"].encode()).hexdigest()

    # wipe+rebuild_all: the edited content survives and the edited point is
    # still exactly-once reachable via dedup (hash-less fallback scan).
    rebuilt = sdk._get_proj().rebuild_all(str(tmp_path), confirm_destructive=True)
    assert rebuilt["events"] > 0
    row = sdk._get_proj().g.query(
        "MATCH (n:Point {id:$id}) RETURN n.content",
        params={"id": p["id"]},
    ).result_set[0]
    assert row[0] == "Y"
    again = sdk._create_point("statement", "Y", dedup=True)
    assert again["id"] == p["id"]
    sdk.close()


def test_promotion_survives_rebuild(sdk, tmp_path):
    """Rebuild parity (#548, review #944): promoted Points and R16-promoted
    operators must still be live after wipe+rebuild_all from the JSONL log."""
    import json  # noqa: F401
    event_log = tmp_path / "events.jsonl"
    sdk2 = TortoiseSDK(db_path=str(tmp_path / "t.db"),
                       event_log_path=str(event_log))
    a = _make_point(sdk2, status="draft", content="a")
    b = _make_point(sdk2, status="draft", content="b")
    op = _make_draft_operator(sdk2, "NAND", [a["id"], b["id"]])
    sdk2._promote_point(a["id"])
    sdk2._promote_point(b["id"])
    assert sdk2._get_point(op["id"])["status"] == "live"
    sdk2.close()

    proj = sdk._get_proj()
    rebuilt = proj.rebuild_all(str(tmp_path), confirm_destructive=True)
    assert rebuilt["events"] > 0
    for pid in (a["id"], b["id"], op["id"]):
        rows = proj.g.query(
            "MATCH (n:Point {id:$id}) RETURN n.status",
            params={"id": pid},
        ).result_set
        assert rows and rows[0][0] == "live", (
            f"rebuild must preserve promotion for {pid}, got {rows}"
        )


def test_event_retention_interval_rejects_nonpositive_in_sdk(monkeypatch):
    """Round-4 review P2 (PRE-EXISTING): ``TORTOISE_EVENT_RETENTION_INTERVAL``
    was parsed with a bare ``int()``, so ``0``/``-1`` made the gate
    ``now - _EVENT_PURGE_LAST < interval`` always false — a purge DELETE on
    every ``poll_events``. The validated interval must keep the gate closed.

    #3416: ``time.monotonic()`` is seconds since BOOT, so it is a few hundred
    on a CI runner booted minutes ago and millions on a long-lived dev box.
    The old setup seeded the gate with a bare ``0.0`` and leaned on uptime
    exceeding the interval for that to look like "the past" — it passed on dev
    boxes and failed on every fresh runner. Simulate a freshly-booted host and
    seed the gate monotonic-relative (never an absolute literal) so this is
    deterministic on any host."""
    import time

    import tortoise.event_store as es
    from tortoise import monitoring

    uptime = 300.0  # a runner booted 5 minutes ago
    monkeypatch.setattr(time, "monotonic", lambda: uptime)

    purges: list[str] = []
    monkeypatch.setattr(es, "purge_expired",
                        lambda *a, **k: purges.append("expired"))
    monkeypatch.setattr(es, "purge_overflow",
                        lambda *a, **k: purges.append("overflow"))
    monkeypatch.setenv("TORTOISE_EVENT_RETENTION_INTERVAL", "0")
    interval = monitoring.event_retention_interval()
    assert interval > 0, "a non-positive interval must fall back to a positive one"
    # "Last purge" one full real interval + 1s in the past → the gate is open
    # no matter what the host uptime is. monkeypatch restores the previous
    # class value afterwards, so this process-level gate does not leak into
    # neighbouring tests.
    monkeypatch.setattr(TortoiseSDK, "_EVENT_PURGE_LAST", uptime - interval - 1.0)
    # ``_maybe_purge_events`` reads only module-level state + the (patched)
    # purge fns here, so a placeholder receiver/projection is sufficient.
    TortoiseSDK._maybe_purge_events(object(), None)
    first = len(purges)
    assert first > 0, "the first gated purge did not run"
    TortoiseSDK._maybe_purge_events(object(), None)
    assert len(purges) == first, (
        "interval=0 made the purge gate always false — a DELETE on every poll")


# ── #1088: live is the default; an explicit draft is honoured ─────────

class TestExplicitDraftIsHonoured1088:
    """#1088 ruling: LIVE is the default for everything added to the graph;
    an agent that deliberately asks for draft gets draft, and no OTHER
    command may move it to live. Only an explicit promotion (``promote_point``
    or ``update_point(status="live")``) may do that.

    Non-vacuous on the paths #1088 CHANGED that this class pins — the create
    default, the two #131 edge-promotion clauses (``create_operator``,
    ``create_direct_edge``) and ``update_point``'s already-live clause. The
    third clause #1088 narrowed, ``_reapply_operator_promotion``, is not
    exercised here, so it is named and not counted. Two other families are
    deliberately NOT inversion evidence, also named rather than counted:

    (i) the four decide-part parameters of ``test_create_point_defaults_to_live``
        were born live already (#2199) — a BIRTH-STATUS pin for the universal
        ruling (#6107's acceptance rail asks for them). ``statement`` is the
        only discriminating parameter: it is the kind the pre-#1088 code
        defaulted to 'draft'.
    (ii) the guard pins pass on the pre-#1088 code as well, and none of them
        discriminates #1088:
        ``test_1088_null_status_is_still_filled_with_live`` reds only if the
        narrowed ``IS NULL`` clause is deleted outright;
        ``test_1088_explicit_draft_still_promotable`` and
        ``test_1088_explicit_draft_promotable_via_update_point`` red only if the
        draft→live admission is NARROWED so a draft is refused (deleting the
        guard outright leaves them GREEN — a wider guard still admits the
        draft); ``test_1088_update_point_still_refuses_terminal_resurrection``
        is the reverse: it reds when the already-live probe OVER-WIDENS to a
        terminal status, or the terminal refusal is dropped.
    """

    @pytest.mark.parametrize("kind", [
        "statement",   # the DISCRIMINATING case: draft pre-#1088
        "decision", "option", "criterion", "evidence",   # live pre-#1088
    ])
    def test_create_point_defaults_to_live(self, sdk, kind):
        # 'statement' is NOT in DECIDE_PART_KINDS ({decision, option,
        # criterion, evidence}), so the pre-#1088 code defaulted it to
        # 'draft'; the decide parts were already born live (#2199). Both
        # families must stay live — #1088's ruling is universal, and #6107's
        # acceptance rail is what this pin answers.
        p = sdk._create_point(kind, "the sky is blue")
        assert p["status"] == "live"
        assert sdk._get_point(p["id"])["status"] == "live"

    def test_1088_explicit_draft_survives_default_operator_promotion(self, sdk):
        """#1088 REGRESSION: a point explicitly created draft is NOT promoted
        to live as a side effect of create_operator's DEFAULT promote_source
        (the exact call the tortoise_create_operator MCP tool makes).
        """
        draft = sdk._create_point("statement", "deliberately staged",
                                 status="draft")
        other = sdk._create_point("statement", "second operand")
        assert sdk._get_point(draft["id"])["status"] == "draft"
        sdk._create_operator("IMPL", draft["id"], [other["id"]])
        assert sdk._get_point(draft["id"])["status"] == "draft", (
            "explicit draft must not be moved to live by create_operator"
        )

    def test_1088_explicit_draft_survives_default_direct_edge(self, sdk):
        """#1088 REGRESSION: the direct-edge promotion-on-created path is
        narrowed the same way — an explicit draft stays draft."""
        draft = sdk._create_point("statement", "staged draft", status="draft")
        other = sdk._create_point("statement", "peer")
        sdk._create_direct_edge("IMPL", draft["id"], other["id"])
        assert sdk._get_point(draft["id"])["status"] == "draft"

    def test_1088_null_status_is_still_filled_with_live(self, sdk):
        """The narrowed clause still fills in a never-set status: promotion
        is not simply disabled. A raw NULL-status node goes live on the first
        operator edge."""
        p = sdk._create_point("statement", "legacy node")
        _set_status(sdk, p["id"], None)
        other = sdk._create_point("statement", "peer")
        sdk._create_operator("IMPL", p["id"], [other["id"]])
        assert sdk._get_point(p["id"])["status"] == "live"

    def test_1088_explicit_draft_still_promotable(self, sdk):
        """The explicit routes still work: promote_point moves a
        deliberately-drafted point to live."""
        p = sdk._create_point("statement", "ready to ship", status="draft")
        assert sdk._get_point(p["id"])["status"] == "draft"
        res = sdk._promote_point(p["id"])
        assert res["promoted"] is True
        assert sdk._get_point(p["id"])["status"] == "live"

    def test_1088_explicit_draft_promotable_via_update_point(self, sdk):
        p = sdk._create_point("statement", "ready", status="draft")
        sdk._update_point(p["id"], status="live")
        assert sdk._get_point(p["id"])["status"] == "live"

    def test_1088_update_point_live_on_live_is_idempotent(self, sdk):
        """#1088: with live as the create default, ordinary flows reach
        update_point(status="live") on an ALREADY-live point. That is an
        idempotent success (mirrors promote_point's DE2E-N9 already_live
        no-op), not the draft-born guard's illegal transition."""
        p = sdk._create_point("statement", "already live")
        assert sdk._get_point(p["id"])["status"] == "live"
        sdk._update_point(p["id"], status="live")
        sdk._update_point(p["id"], status="live")
        assert sdk._get_point(p["id"])["status"] == "live"

    def test_1088_update_point_live_plus_props_still_applies_props(self, sdk):
        """#1088: when status="live" rides along with other props on an
        ALREADY-live point, only the status is dropped as already-satisfied —
        the remaining props are still the caller's and must be applied (the
        `len(props) > 1` branch), never silently discarded."""
        p = sdk._create_point("statement", "already live with props")
        assert sdk._get_point(p["id"])["status"] == "live"
        out = sdk._update_point(p["id"], status="live", confidence=0.42)
        assert out["confidence"] == 0.42
        after = sdk._get_point(p["id"])
        assert after["status"] == "live"
        assert after["confidence"] == 0.42

    def test_1088_update_point_still_refuses_terminal_resurrection(self, sdk):
        """The narrowing is only for the already-live case: a terminal point
        cannot be resurrected through the promote guard."""
        p = sdk._create_point("statement", "retracted claim", status="live")
        sdk._retract_point(p["id"])
        assert sdk._get_point(p["id"])["status"] == "retracted"
        with pytest.raises(ValueError):
            sdk._update_point(p["id"], status="live")

