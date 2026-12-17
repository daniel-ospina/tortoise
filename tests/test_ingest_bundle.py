"""Tests for TortoiseSDK.ingest — heterogeneous bulk write (epic #888 W4).

Design reference: product/2026-08-11-tooling-surface-consolidation.md (PR #912) +
ontology v3.5 reification rule (PR #910): connections carrying `operator`
(IMPL/NAND) create operator Points; connections carrying `relation` stay plain
structural edges.

Runnable with: .venv/bin/python -m pytest tests/test_ingest_bundle.py -v
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

from tortoise.sdk import TortoiseSDK


@pytest.fixture
def sdk():
    """SDK with temp database. Closed after test."""
    db_path = os.path.join(tempfile.mkdtemp(prefix="tortoise_ingest_test_"), "test.db")
    sdk = TortoiseSDK(db_path)
    yield sdk
    sdk.close()
    shutil.rmtree(os.path.dirname(db_path), ignore_errors=True)


# ── Graph query helpers (raw Cypher assertions) ─────────────────────

def _query(sdk, cypher: str, params: dict | None = None):
    return sdk._get_proj().g.query(cypher, params=params or {}).result_set


def _count(sdk, cypher: str, params: dict | None = None) -> int:
    rows = _query(sdk, cypher, params)
    return int(rows[0][0]) if rows else 0


def _operator_count(sdk, op_type: str = "IMPL") -> int:
    return _count(
        sdk,
        "MATCH (o:Point {is_operator:true, op_type:$op}) RETURN count(o)",
        {"op": op_type},
    )


def _edge_count(sdk, rel: str) -> int:
    return _count(sdk, f"MATCH ()-[r:{rel}]->() RETURN count(r)")


def _point_count(sdk) -> int:
    return _count(
        sdk,
        "MATCH (n:Point) WHERE (n.is_operator IS NULL OR n.is_operator = false) "
        "RETURN count(n)",
    )


# ── Fixtures: canonical bundles ─────────────────────────────────────

def _full_bundle():
    """Points + subject + source + IMPL/structural/extractedFrom connections."""
    return {
        "points": [
            {"ref": "p1", "kind": "claim", "content": "Rust is memory-safe by default."},
            {"ref": "p2", "kind": "claim",
             "content": "Rust's borrow checker prevents use-after-free."},
        ],
        "entities": [
            {"ref": "s1", "type": "subject", "name": "Ferra Labs",
             "subjectKind": "organization"},
        ],
        "sources": [
            {"ref": "src1", "url": "https://example.com/rust-report",
             "sourceKind": "report", "tier": "T1"},
        ],
        "connections": [
            # Operator edge (reification rule → operator Point). §8 routing
            # (A3): a PLAIN {operator: IMPL} is operator-LESS; the
            # explicit-anchor reify:true path creates the operator — this
            # shared fixture uses reify so the batch_id/operator tests keep
            # exercising the operator stamping (their intent).
            {"ref": "c1", "from": "p1", "to": "p2", "operator": "IMPL",
             "reify": True},
            # Structural edge (stays plain)
            {"ref": "c2", "from": "s1", "to": "p1", "relation": "authoredBy"},
            # Point → Source provenance
            {"ref": "c3", "from": "p1", "to": "src1", "relation": "extractedFrom"},
        ],
    }


# ── ingest: full bundle ─────────────────────────────────────────────

class TestIngestFullBundle:
    def test_creates_all_sections_and_wires_connections(self, sdk):
        bundle = _full_bundle()
        res = sdk._ingest(bundle)

        assert res["created"] == {
            "points": 2, "entities": 1, "sources": 1, "connections": 3,
        }
        # ids per section, in bundle order
        assert len(res["ids"]["points"]) == 2
        assert len(res["ids"]["entities"]) == 1
        assert len(res["ids"]["sources"]) == 1
        assert len(res["ids"]["connections"]) == 3
        assert res["ids"]["refs"]["p1"] == res["ids"]["points"][0]
        assert res["ids"]["refs"]["src1"] == res["ids"]["sources"][0]

        # Graph state: all nodes exist
        assert _point_count(sdk) == 2
        assert _count(sdk, "MATCH (n:Subject {name:'Ferra Labs'}) RETURN count(n)") == 1
        assert _count(
            sdk, "MATCH (s:Source {url:'https://example.com/rust-report'}) RETURN count(s)"
        ) == 1

        # IMPL connection created an operator Point + IMPL edges
        assert _operator_count(sdk, "IMPL") == 1
        p1, p2 = res["ids"]["points"]
        assert _count(
            sdk,
            "MATCH (o:Point {is_operator:true, op_type:'IMPL'}) "
            "WHERE (o)-[:IMPL]->({id:$a}) AND (o)-[:IMPL]->({id:$b}) "
            "RETURN count(o)",
            {"a": p1, "b": p2},
        ) == 1

        # Structural edge stayed plain: authoredBy edge, no operator Point
        s1 = res["ids"]["entities"][0]
        assert _count(
            sdk,
            "MATCH (s:Subject {id:$sid})-[:authoredBy]->(p:Point {id:$pid}) RETURN count(*)",
            {"sid": s1, "pid": p1},
        ) == 1

        # extractedFrom wiring: (Point)-[:extractedFrom]->(Source)
        assert _edge_count(sdk, "extractedFrom") == 1
        assert _count(
            sdk,
            "MATCH (p:Point {id:$pid})-[:extractedFrom]->(s:Source {url:$url}) "
            "RETURN count(*)",
            {"pid": p1, "url": "https://example.com/rust-report"},
        ) == 1

    def test_refs_do_not_leak_as_node_properties(self, sdk):
        res = sdk._ingest(_full_bundle())
        p1 = res["ids"]["points"][0]
        point = sdk._get_point(p1)
        assert "ref" not in point
        subject = sdk._get_entity(res["ids"]["entities"][0])
        assert "ref" not in subject
        source = sdk._get_entity(res["ids"]["sources"][0])
        assert "ref" not in source

    def test_points_born_live_unless_explicit_draft(self, sdk):
        """#1088 owner ruling: live is the DEFAULT for everything added to the
        graph, so a no-status point under promotion_policy='auto' is born
        live — an agent asks for draft with an explicit status="draft".

        A per-item status is only allowed under 'auto' (INGEST_CONTRACT row 9:
        under gated any non-draft explicit status is a violation).
        """
        bundle = {
            "points": [
                {"kind": "claim", "content": "no status → born live"},
                {"kind": "claim", "content": "explicitly live",
                 "status": "live"},
                {"kind": "claim", "content": "explicitly draft",
                 "status": "draft"},
            ],
            "connections": [],
        }
        res = sdk._ingest(bundle, promotion_policy="auto")
        pid_default, pid_live, pid_draft = res["ids"]["points"]
        assert sdk._get_point(pid_default)["status"] == "live"
        assert sdk._get_point(pid_live)["status"] == "live"
        assert sdk._get_point(pid_draft)["status"] == "draft"

# ── promotion_policy (epic #902 W4 A0) ─────────────────────────────

class TestPromotionPolicy:
    """E2E-8: promotion policy is an explicit param with both behaviors.

    gated (default) → source stays draft; auto → source promotes on wire
    (#131 parity). Param is keyword-only on the SDK surface.
    """

    def test_signature_default_is_gated(self):
        import inspect
        sig = inspect.signature(TortoiseSDK._ingest)
        # Q2-lock contract pin: the signature default IS the guarantee (no
        # silent auto-promotion). The KEYWORD_ONLY half is behaviorally
        # covered by test_keyword_only_enforced — not re-asserted here.
        assert sig.parameters["promotion_policy"].default == "gated"

    def test_default_omit_gated_keeps_source_draft(self, sdk):
        # E2E-8 assertion 2: omitting the param defaults to gated — the
        # source stays draft (no silent mode exists; #131 behavior is the
        # opt-in, not the default).
        bundle = {
            "points": [
                {"ref": "pA", "kind": "claim", "content": "A implies B"},
                {"ref": "pB", "kind": "claim", "content": "B"},
            ],
            "connections": [{"from": "pA", "to": "pB", "operator": "IMPL",
                              "reify": True}],
        }
        res = sdk._ingest(bundle)
        pA, pB = res["ids"]["points"]
        assert sdk._get_point(pA)["status"] == "draft"  # not auto-promoted
        assert sdk._get_point(pB)["status"] == "draft"
        # operator node itself is written draft (#780 promote_source=False)
        op_id = res["ids"]["connections"][0]
        assert sdk._get_point(op_id)["status"] == "draft"

    def test_explicit_gated_keeps_source_draft(self, sdk):
        bundle = {
            "points": [
                {"ref": "pA", "kind": "claim", "content": "A implies B"},
                {"ref": "pB", "kind": "claim", "content": "B"},
            ],
            "connections": [{"from": "pA", "to": "pB", "operator": "IMPL",
                              "reify": True}],
        }
        res = sdk._ingest(bundle, promotion_policy="gated")
        pA, pB = res["ids"]["points"]
        assert sdk._get_point(pA)["status"] == "draft"

        # CYCLE-26 REVIEW FIX (P2): assert the OPERATOR node and the TARGET
        # also stay draft under explicit gated (not just the source) — closes
        # the gap that a gated-explicit operator-write regression would ship
        # green.
        op_id = next(
            i for i in res["ids"]["connections"]
            if isinstance(i, str)
        )
        assert sdk._get_point(op_id)["status"] == "draft"
        assert sdk._get_point(pB)["status"] == "draft"

    def test_invalid_promotion_policy_raises_naming_valid_values(self, sdk):
        # every invalid value raises ValueError naming the param AND the valid
        # values (cycle-21 message-content pin)
        for bad in ("atomic", "nope"):
            with pytest.raises(ValueError) as exc:
                sdk._ingest({"points": []}, promotion_policy=bad)
            msg = str(exc.value)
            assert "promotion_policy" in msg
            assert "gated" in msg and "auto" in msg

    def test_gated_granular_parity(self, sdk):
        # Policy is ORTHOGONAL to granularity (E2E-5): gated holds in both
        # modes — no silent promotion window in granular mode.
        bundle = {
            "points": [
                {"ref": "pA", "kind": "claim", "content": "A implies B"},
                {"ref": "pB", "kind": "claim", "content": "B"},
            ],
            "connections": [{"from": "pA", "to": "pB", "operator": "IMPL",
                              "reify": True}],
        }
        res = sdk._ingest(bundle, granularity="granular", promotion_policy="gated")
        pA, pB = res["ids"]["points"]
        op_id = res["ids"]["connections"][0]
        # Full status set mirrors the bulk counterpart — E2E-5's "identical
        # final graph" claim checked per-node, not just the source.
        assert sdk._get_point(pA)["status"] == "draft"
        assert sdk._get_point(pB)["status"] == "draft"
        assert sdk._get_point(op_id)["status"] == "draft"

    def test_auto_promotes_source_live(self, sdk):
        # E2E-8 assertion 1 (SDK surface): auto → source promotes live on
        # first IMPL edge; target stays draft; operator is NOT draft (the
        # live-side of the #780 promote_source asymmetry — gated writes an
        # explicit draft, auto writes 'live' since #5089; before that it wrote
        # no status, which a rebuild turned into 'live').
        bundle = {
            "points": [
                {"ref": "pA", "kind": "claim", "content": "A implies B"},
                {"ref": "pB", "kind": "claim", "content": "B"},
            ],
            "connections": [{"from": "pA", "to": "pB", "operator": "IMPL"}],
        }
        res = sdk._ingest(bundle, promotion_policy="auto")
        pA, pB = res["ids"]["points"]
        op_id = res["ids"]["connections"][0]
        assert sdk._get_point(pA)["status"] == "live"   # source promoted
        assert sdk._get_point(pB)["status"] == "draft"  # target stays draft
        # #8499 endpoint-kind gate (owner ruling 2026-10-13): a plain IMPL
        # between two :Points is REIFIED, so `ids["connections"][0]` is a real
        # operator NODE id and the promotion asymmetry is observable on it.
        # (Before the ruling this arm asserted `_operator_count == 0` plus a
        # direct-edge DESCRIPTOR — the operator-less contract the ruling
        # reverses. Inverted deliberately, not dropped.)
        assert _operator_count(sdk) == 1
        op_id = res["ids"]["connections"][0]
        assert isinstance(op_id, str)
        assert sdk._get_point(op_id)["status"] == "live"

    def test_auto_nand_promotes_source_live(self, sdk):
        # Promotion is op-type-agnostic: NAND wires the same #131 path
        # (guards against a future op-type-conditional promotion).
        bundle = {
            "points": [
                {"ref": "pA", "kind": "claim", "content": "A contradicts B"},
                {"ref": "pB", "kind": "claim", "content": "B"},
            ],
            "connections": [{"from": "pA", "to": "pB", "operator": "NAND"}],
        }
        res = sdk._ingest(bundle, promotion_policy="auto")
        pA, _ = res["ids"]["points"]
        assert sdk._get_point(pA)["status"] == "live"

    def test_auto_dual_role_point_source_wins(self, sdk):
        """A point that is the `to` of one operator connection AND the
        `from` of another must be born LIVE under auto (SOURCE WINS).

        Prevents the #1088 defect where the target-draft injection stranded
        a dual-role point in draft forever: the promotion clauses were
        narrowed to fill only a NEVER-SET status (`WHERE s.status IS NULL`),
        so the later `from` promotion can never overwrite the injected draft
        and the point is silently EP-inert. Mutation that reds this test:
        making a connection source also count as a target (dropping the
        `_auto_targets -= _auto_sources` subtraction) — pB then reads draft.
        """
        bundle = {
            "points": [
                {"ref": "pA", "kind": "claim", "content": "A implies B"},
                {"ref": "pB", "kind": "claim", "content": "B"},
                {"ref": "pC", "kind": "claim", "content": "C"},
            ],
            "connections": [
                {"from": "pA", "to": "pB", "operator": "IMPL"},
                {"from": "pB", "to": "pC", "operator": "IMPL"},
            ],
        }
        res = sdk._ingest(bundle, promotion_policy="auto")
        pA, pB, pC = res["ids"]["points"]
        assert sdk._get_point(pA)["status"] == "live"   # pure source
        assert sdk._get_point(pB)["status"] == "live"   # dual-role: source wins
        assert sdk._get_point(pC)["status"] == "draft"  # pure target

    def test_auto_goal_target_is_born_live(self, sdk):
        """#7856 on the INGEST surface: a `goal` that is only ever an
        operator-connection TARGET must still be born live.

        A draft Point that is only ever a TARGET is EP-inert while the graph
        still reports it, and a goal additionally reports converged=True
        (docs/ONTOLOGY.md §5) — so the target-draft injection must not apply
        to `goal`, for the same reason it does not apply to the #2199 decide
        parts. Mutation that reds this test: dropping `| GOAL_KINDS` from the
        exclusion, which injects status="draft" on `top`; `top` is never a
        source and the promotion clauses fill only a never-set status, so it
        would stay draft — and EP-inert — forever.
        """
        bundle = {
            "points": [
                {"ref": "top", "kind": "goal", "content": "become profitable"},
                {"ref": "mid", "kind": "goal", "content": "grow revenue"},
            ],
            "connections": [
                {"from": "mid", "to": "top", "operator": "IMPL"},
            ],
        }
        res = sdk._ingest(bundle, promotion_policy="auto")
        top, mid = res["ids"]["points"]
        assert sdk._get_point(top)["status"] == "live"   # pure target, goal
        assert sdk._get_point(mid)["status"] == "live"   # pure source

        # Under gated the same shape is draft for both — the gate is the
        # explicit draft request and it applies to goals too. A SEPARATE
        # bundle: re-ingesting the one above dedups onto those (now live)
        # points, and a dedup hit never rewrites an existing status.
        gated = sdk._ingest({
            "points": [
                {"ref": "top", "kind": "goal", "content": "ship v4"},
                {"ref": "mid", "kind": "goal", "content": "measure first"},
            ],
            "connections": [
                {"from": "mid", "to": "top", "operator": "IMPL"},
            ],
        }, promotion_policy="gated")
        g_top, g_mid = gated["ids"]["points"]
        assert sdk._get_point(g_top)["status"] == "draft"
        assert sdk._get_point(g_mid)["status"] == "draft"

    def test_auto_relation_only_source_is_born_live(self, sdk):
        # #1088 owner ruling: a relation-only source is NEITHER an
        # operator-connection source nor an operator-connection TARGET, so
        # under auto nothing asks for draft — it gets NO injected status and
        # is born live by create_point's default.
        #
        # The surviving `"operator" in conn` guard is what keeps a
        # relation-only connection from contributing to EITHER set: nothing
        # is injected, so create_point's live default supplies the status.
        # (It does NOT keep `p1` out of the TARGET set — this connection's
        # `to` is `src1`, not `p1`, so removing the guard would not red this
        # test.) The mutation that reds this test is reverting that default
        # to `draft`. The target path itself is covered by
        # tests/test_mcp_server.py's source-only pin
        # (test_mcp_auto_promotes_source_live: source live, target draft).
        bundle = {
            "points": [
                {"ref": "p1", "kind": "statement",
                 "content": "a relation-only source claim"},
            ],
            "sources": [
                {"ref": "src1", "url": "https://example.com/relation-only",
                 "sourceKind": "report"},
            ],
            "connections": [
                {"ref": "c1", "from": "p1", "to": "src1",
                 "relation": "extractedFrom"},
            ],
        }
        res = sdk._ingest(bundle, promotion_policy="auto")
        p1 = res["ids"]["points"][0]
        assert sdk._get_point(p1)["status"] == "live", (
            "a relation-only source is born live under auto — nothing "
            "asked for draft"
        )

    def test_auto_relation_point_target_is_born_live(self, sdk):
        """#1088: a point that is the `to` of a RELATION connection is NOT an
        operator-connection TARGET, so under auto nothing asks for draft —
        it is born live by create_point's default.

        The relation branch of the scan contributes no target (the
        ``if not (isinstance(_conn, dict) and "operator" in _conn): continue``
        guard). Mutation that reds this test: dropping that guard, which
        sweeps the relation connection's point `to` into ``_auto_targets``
        and injects status="draft" on it — p2 reads draft.
        """
        bundle = {
            "points": [
                {"ref": "p1", "kind": "claim", "content": "A references B"},
                {"ref": "p2", "kind": "claim", "content": "B"},
            ],
            "connections": [
                {"from": "p1", "to": "p2", "relation": "references"},
            ],
        }
        res = sdk._ingest(bundle, promotion_policy="auto")
        p1, p2 = res["ids"]["points"]
        assert sdk._get_point(p1)["status"] == "live"
        # A relation connection has no promotion path at all — neither
        # endpoint is status-injected, so the target is born live.
        assert sdk._get_point(p2)["status"] == "live", (
            "a relation connection's `to` is not a promotion target (#1088)"
        )

    def test_auto_list_to_operator_targets_are_draft(self, sdk):
        """#3263 (review P1): `to` is a LIST on a many-to-many operator
        connection, and EVERY element must be collected as an
        ``_auto_target`` — only the scalar form was, so the list endpoints
        were misclassified as STANDALONE points and inherited the live
        default under auto while the scalar shape wrote them draft.

        Mutation that reds this test: deleting the
        ``elif isinstance(_to, list)`` branch of the target collection —
        pB/pC then read live instead of the contract's draft.
        """
        bundle = {
            "points": [
                {"ref": "pA", "kind": "claim", "content": "A implies B and C"},
                {"ref": "pB", "kind": "claim", "content": "B"},
                {"ref": "pC", "kind": "claim", "content": "C"},
            ],
            "connections": [
                {"from": "pA", "to": ["pB", "pC"], "operator": "IMPL",
                 "reify": True},
            ],
        }
        res = sdk._ingest(bundle, promotion_policy="auto")
        pA, pB, pC = res["ids"]["points"]
        assert sdk._get_point(pA)["status"] == "live"   # source promoted
        assert sdk._get_point(pB)["status"] == "draft"  # list-`to` target
        assert sdk._get_point(pC)["status"] == "draft"  # list-`to` target

    def test_auto_granular_parity(self, sdk):
        # E2E-5 discriminating cell: auto holds in granular mode — the
        # promote flag must not be dropped on the granular code path.
        bundle = {
            "points": [
                {"ref": "pA", "kind": "claim", "content": "A implies B"},
                {"ref": "pB", "kind": "claim", "content": "B"},
            ],
            "connections": [{"from": "pA", "to": "pB", "operator": "IMPL"}],
        }
        res = sdk._ingest(bundle, granularity="granular", promotion_policy="auto")
        pA, pB = res["ids"]["points"]
        assert sdk._get_point(pA)["status"] == "live"
        assert sdk._get_point(pB)["status"] == "draft"
        # #8499: reified on the granular path too — the gate lives in the SHARED
        # connection loop, so bulk and granular cannot diverge here.
        assert _operator_count(sdk) == 1
        op_id = res["ids"]["connections"][0]
        assert isinstance(op_id, str)
        assert sdk._get_point(op_id)["status"] == "live"

    def test_keyword_only_enforced(self, sdk):
        # Q2-lock: positional auto-promotion must NOT silently opt in — a
        # third positional arg raises TypeError (agents opt in explicitly).
        with pytest.raises(TypeError):
            sdk._ingest({"points": []}, "bulk", "auto")

    def test_gated_rejects_explicit_live_item(self, sdk):
        # INGEST_CONTRACT row 9: under gated, an explicit status:'live' on a
        # point item is a violation — the Q2 lock is not bypassable via the
        # bundle's own status field.
        bundle = {
            "points": [
                {"ref": "pA", "kind": "claim", "content": "A",
                 "status": "live"},
            ],
            "connections": [],
        }
        with pytest.raises(ValueError) as exc:
            sdk._ingest(bundle)
        msg = str(exc.value)
        assert "status:'live' is not allowed under promotion_policy 'gated'" in msg
        assert "promotion_policy='auto'" in msg and "update_point" in msg

    def test_auto_allows_explicit_live_item(self, sdk):
        # Same item is sanctioned under auto (the row-9 route).
        bundle = {
            "points": [
                {"ref": "pA", "kind": "claim", "content": "A",
                 "status": "live"},
            ],
            "connections": [],
        }
        res = sdk._ingest(bundle, promotion_policy="auto")
        pA = res["ids"]["points"][0]
        assert sdk._get_point(pA)["status"] == "live"

    def test_gated_rejects_nested_props_status_live(self, sdk):
        # PR #1073 re-review P0: the props={"status": "live"} convention is
        # flattened by create_point (_coerce_props) — the guard must catch
        # the EFFECTIVE status, not just the top-level key.
        bundle = {
            "points": [
                {"ref": "pA", "kind": "claim", "content": "A",
                 "props": {"status": "live"}},
            ],
            "connections": [],
        }
        with pytest.raises(ValueError) as exc:
            sdk._ingest(bundle)
        assert "not allowed under promotion_policy 'gated'" in str(exc.value)

    def test_gated_rejects_case_variant_status(self, sdk):
        # PR #1073 re-review P0/P2: case/whitespace variants must not bypass
        # the guard — only the exact canonical "draft" is storable under
        # gated; every other value gets the uniform row-9 message. EP treats
        # every status except exact 'draft' as live.
        for bad in ("Live", "LIVE", "lIve", " live ", "\tlive\n",
                    "Draft", "draft ", "DRAFT"):
            bundle = {
                "points": [
                    {"ref": "pA", "kind": "claim", "content": "A",
                     "status": bad},
                ],
                "connections": [],
            }
            with pytest.raises(ValueError) as exc:
                sdk._ingest(bundle)
            assert "not allowed under promotion_policy 'gated'" in str(exc.value)

    def test_gated_rejects_explicit_none_status(self, sdk):
        # An explicit status key present with value None is a row-9 violation
        # (None would store NULL, which EP _live_only treats as LIVE) — the
        # uniform row-9 message, not the create_point vocabulary error.
        for item in (
            {"ref": "pA", "kind": "claim", "content": "A", "status": None},
            {"ref": "pA", "kind": "claim", "content": "A",
             "props": {"status": None}},
        ):
            with pytest.raises(ValueError) as exc:
                sdk._ingest({"points": [item], "connections": []})
            assert "not allowed under promotion_policy 'gated'" in str(exc.value)

    def test_gated_accepts_items_without_status_key(self, sdk):
        # Items with NO status key anywhere (top-level or nested props) are
        # accepted under gated and get the gated policy's draft default (NOT
        # create_point's implicit status, which is live since #1088) — the
        # has_status flag in the shared helper must not false-reject them.
        bundle = {
            "points": [
                {"ref": "pA", "kind": "claim", "content": "A"},
                {"ref": "pB", "kind": "claim", "content": "B",
                 "props": {"note": "no status here"}},
            ],
            "connections": [],
        }
        res = sdk._ingest(bundle)  # gated default
        for pid in res["ids"]["points"]:
            assert sdk._get_point(pid)["status"] == "draft"

    def test_gated_rejects_terminal_status(self, sdk):
        # PR #1073 re-review P1: canonical terminal statuses are EP-LIVE under
        # gated ( _live_only excludes 'draft' and every terminal status) and no fresh point
        # can legitimately carry them (terminal states come from retract/-
        # supersede flows) — fail-closed under gated, top-level and nested.
        for bad in ("retracted", "superseded", "outdated", "archived"):
            for item in (
                {"ref": "pA", "kind": "claim", "content": "A", "status": bad},
                {"ref": "pA", "kind": "claim", "content": "A",
                 "props": {"status": bad}},
            ):
                bundle = {"points": [item], "connections": []}
                with pytest.raises(ValueError) as exc:
                    sdk._ingest(bundle)
                assert "not allowed under promotion_policy 'gated'" in str(
                    exc.value)

    def test_create_point_rejects_non_canonical_status(self, sdk):
        # Fail-closed vocabulary validation on the create path (PR #1073
        # re-review P0/P1): a non-canonical status must not be STORED — it
        # would otherwise be treated as EP-live by _live_only.
        #
        # ⛔ RE-HOMED, NOT RELAXED (#11824 S0, re-measured at this head). S0
        # splits the old one-shape refusal into THREE outcomes, and this arm
        # used to pin the first two as refusals:
        #
        #   1. a re-spelling of a legal word — case, or surrounding whitespace
        #      (`'Live'`, `'draft '`, `'live\n'`) — is NORMALISED and the write
        #      PROCEEDS, silently, because the intent is unambiguous and only
        #      the form is off (`lifecycle_vocabulary`'s declared axis 1).
        #   2. a declared synonym (`archived`/`retracted`) stores `deprecated`.
        #   3. a value that is not an exact `str` is REFUSED — the shape below.
        #
        # So the property this test exists for is asserted in BOTH directions:
        # nothing non-canonical reaches the row (case 1 stores the canonical
        # word, not the caller's spelling), and a non-string is still refused.
        # Measured at this head: `'Live'` → `'live'`, `'draft '` → `'draft'`,
        # `'live\n'` → `'live'`; `['live']` / `{'x': 1}` / `None` raise
        # `ValueError: status … was refused: a status must be a plain string`.
        # ⚠️ The GATED ingest path still refuses every case variant (see
        # `test_gated_rejects_case_variant_status` below): it compares the RAW
        # spelling, which is the promotion policy's own rule — this arm is about
        # what the create door STORES.
        for spelling, canonical in (("Live", "live"), ("draft ", "draft"),
                                    ("live\n", "live")):
            # #15700: three writes of ONE content would now fold onto the first
            # (an authored repeat dedups by default), so the property this test
            # pins — what the create door STORES for a re-spelled status — would
            # never reach a second write. Distinct contents keep the assertion
            # about the stored word, which is the promise.
            made = sdk._create_point(
                "claim", f"re-spelled status {spelling!r}", status=spelling)
            assert made["status"] == canonical, (
                f"the create door must STORE the canonical word for {spelling!r}, "
                f"not the caller's spelling — got {made['status']!r}")
            assert sdk._get_point(made["id"])["status"] == canonical

        # Non-str values (including unhashable list/dict) raise ValueError, not
        # TypeError.
        for bad in (["live"], {"x": 1}, None):
            with pytest.raises(ValueError) as exc:
                sdk._create_point("claim", "junk status", status=bad)
            assert "must be a plain string" in str(exc.value), str(exc.value)

    def test_auto_not_retroactive_on_dedup(self, sdk):
        # "Promotes when its FIRST edge is created": a re-ingest under auto
        # of an already-deduped operator does NOT retro-promote the source.
        bundle = {
            "points": [
                {"ref": "pA", "kind": "claim", "content": "A implies B"},
                {"ref": "pB", "kind": "claim", "content": "B"},
            ],
            "connections": [{"from": "pA", "to": "pB", "operator": "IMPL",
                              "reify": True}],
        }
        first = sdk._ingest(bundle)  # gated default
        pA, _ = first["ids"]["points"]
        assert sdk._get_point(pA)["status"] == "draft"
        second = sdk._ingest(bundle, promotion_policy="auto")  # dedup path
        pA2, _ = second["ids"]["points"]
        assert pA2 == pA
        # Directly prove the dedup branch ran: operator deduped, not re-created
        assert second["deduped"]["connections"] == 1
        assert second["ids"]["connections"][0] == first["ids"]["connections"][0]
        assert sdk._get_point(pA)["status"] == "draft"  # not retro-promoted


# ── granularity ─────────────────────────────────────────────────────

class TestGranularity:
    def test_granular_returns_per_item_results(self, sdk):
        res = sdk._ingest(_full_bundle(), granularity="granular")
        assert res["granularity"] == "granular"
        results = res["results"]
        # one result per item, sections in write order (sources → points →
        # entities → connections)
        sections = [r["section"] for r in results]
        assert sections[:4] == ["sources", "points", "points", "entities"]
        assert sections[4:] == ["connections", "connections", "connections"]
        # each result carries the created id + deduped flag
        assert results[1]["result"]["id"] == res["ids"]["points"][0]
        assert results[1]["deduped"] is False
        assert results[4]["deduped"] is False
        # aggregate counts still present
        assert res["created"] == {
            "points": 2, "entities": 1, "sources": 1, "connections": 3,
        }

    def test_bulk_has_no_per_item_results(self, sdk):
        res = sdk._ingest(_full_bundle())
        assert res["granularity"] == "bulk"
        assert "results" not in res

    def test_invalid_granularity_raises(self, sdk):
        with pytest.raises(ValueError, match="granularity") as exc:
            sdk._ingest({"points": []}, granularity="atomic")
        # message-content half of the contract: valid values named (mirror of
        # the promotion_policy pin)
        assert "bulk" in str(exc.value) and "granular" in str(exc.value)


# ── idempotency ─────────────────────────────────────────────────────

class TestReingest:
    def test_reingest_same_bundle_no_duplicates(self, sdk):
        bundle = _full_bundle()
        first = sdk._ingest(bundle)
        second = sdk._ingest(bundle)

        # Nothing newly created on re-ingest
        assert second["created"] == {
            "points": 0, "entities": 0, "sources": 0, "connections": 0,
        }
        assert second["deduped"] == {
            "points": 2, "entities": 1, "sources": 1, "connections": 3,
        }
        # Same canonical ids returned (connection descriptors differ only by
        # their deduped flag — compare the stable parts)
        assert second["ids"]["points"] == first["ids"]["points"]
        assert second["ids"]["entities"] == first["ids"]["entities"]
        assert second["ids"]["sources"] == first["ids"]["sources"]
        assert second["ids"]["connections"][0] == first["ids"]["connections"][0]
        for i in (1, 2):
            assert second["ids"]["connections"][i]["relation"] \
                == first["ids"]["connections"][i]["relation"]
            assert second["ids"]["connections"][i]["from"] \
                == first["ids"]["connections"][i]["from"]
            assert second["ids"]["connections"][i]["to"] \
                == first["ids"]["connections"][i]["to"]

        # Graph has no duplicates
        assert _point_count(sdk) == 2
        assert _operator_count(sdk, "IMPL") == 1
        assert _edge_count(sdk, "IMPL") == 2  # one operator, two IMPL edges
        assert _edge_count(sdk, "authoredBy") == 1
        assert _edge_count(sdk, "extractedFrom") == 1
        assert _count(sdk, "MATCH (n:Subject) RETURN count(n)") == 1
        assert _count(sdk, "MATCH (n:Source) RETURN count(n)") == 1

    def test_reingest_after_extra_writes_keeps_dedup(self, sdk):
        # Re-ingest must not clobber unrelated graph state
        sdk._create_point("claim", "unrelated point")
        res = sdk._ingest(_full_bundle())  # noqa: F841
        res2 = sdk._ingest(_full_bundle())
        assert res2["created"]["points"] == 0
        assert _point_count(sdk) == 3  # 2 bundle + 1 unrelated

    def test_gated_draft_reingest_returns_duplicate_no_crash(self, sdk):
        """Issue #1905 — gated re-ingest of a draft item must return a clean
        duplicate result, never a raw ValueError.

        Regression: the dedup-hit branch forwarded the caller's status:'draft'
        (the only status gated promotion permits explicitly) into
        update_point(), which rejects any non-'live' status — so the second
        ingest of the same draft item raised a raw ValueError mid-batch.
        """
        bundle = {"points": [
            {"ref": "p1", "kind": "statement",
             "content": "#1905 gated draft re-ingest.", "status": "draft"},
        ]}
        first = sdk._ingest(bundle, promotion_policy="gated")
        assert first["created"]["points"] == 1
        assert sdk._get_point(first["ids"]["points"][0])["status"] == "draft"
        # second call: dedup hit must NOT crash; returns a clean duplicate
        second = sdk._ingest(bundle, promotion_policy="gated")
        assert second["created"]["points"] == 0
        assert second["deduped"]["points"] == 1
        assert second["ids"]["points"] == first["ids"]["points"]
        assert second.get("batch_id") is not None
        assert _point_count(sdk) == 1

    def test_gated_nested_props_status_reingest_no_crash(self, sdk):
        """Issue #1905 — same regression through the nested props= form
        (flattened by _coerce_props; status still reaches the dedup branch)."""
        bundle = {"points": [
            {"ref": "p1", "kind": "statement",
             "content": "#1905 nested status re-ingest.",
             "props": {"status": "draft", "note": "x"}},
        ]}
        first = sdk._ingest(bundle, promotion_policy="gated")
        second = sdk._ingest(bundle, promotion_policy="gated")
        assert second["created"]["points"] == 0
        assert second["deduped"]["points"] == 1
        assert second["ids"]["points"] == first["ids"]["points"]
        assert second.get("batch_id") is not None

    def test_gated_reingest_mid_bundle_no_partial_commit(self, sdk):
        """Issue #1905 — batch integrity: a dedup hit mid-bundle must not
        crash the batch and strand earlier items as committed.

        Points 1+2 are pre-existing; the re-ingest bundle re-submits them
        (dedup hits), then re-submits a draft point 3 (the #1905 crash
        trigger — a mid-bundle dedup hit that carries status:'draft') and a
        NEW point 4. The whole batch must commit: no raw ValueError, points
        3+4 created, points 1+2+3 deduped.
        """
        seed = {"points": [
            {"ref": "p1", "kind": "statement", "content": "#1905 batch A."},
            {"ref": "p2", "kind": "statement", "content": "#1905 batch B."},
            {"ref": "p3", "kind": "statement", "content": "#1905 batch C.",
             "status": "draft"},
        ]}
        sdk._ingest(seed, promotion_policy="gated")
        bundle = {"points": [
            {"ref": "p1", "kind": "statement", "content": "#1905 batch A."},
            {"ref": "p2", "kind": "statement", "content": "#1905 batch B."},
            {"ref": "p3", "kind": "statement", "content": "#1905 batch C.",
             "status": "draft"},
            {"ref": "p4", "kind": "statement", "content": "#1905 batch D."},
        ]}
        res = sdk._ingest(bundle, promotion_policy="gated")
        assert res["created"]["points"] == 1
        assert res["deduped"]["points"] == 3
        assert len(res["ids"]["points"]) == 4
        assert res.get("batch_id") is not None
        # no partial commit: the post-dedup items landed too
        assert _point_count(sdk) == 4
        p4 = sdk._get_point(res["ids"]["points"][-1])
        assert p4["content"] == "#1905 batch D."
        assert p4["status"] == "draft"


# ── local ref resolution ────────────────────────────────────────────

class TestLocalRefs:
    def test_connections_resolve_by_local_ref(self, sdk):
        res = sdk._ingest(_full_bundle())
        p1, p2 = res["ids"]["points"]
        s1 = res["ids"]["entities"][0]
        url = "https://example.com/rust-report"

        # IMPL operator connects exactly the two bundle points
        assert _count(
            sdk,
            "MATCH (o:Point {is_operator:true, op_type:'IMPL'}) "
            "WHERE (o)-[:IMPL]->({id:$a}) AND (o)-[:IMPL]->({id:$b}) "
            "RETURN count(o)",
            {"a": p1, "b": p2},
        ) == 1

        # authoredBy wired subject → point
        assert _count(
            sdk,
            "MATCH (s:Subject {id:$sid})-[:authoredBy]->(p:Point {id:$pid}) RETURN count(*)",
            {"sid": s1, "pid": p1},
        ) == 1

        # extractedFrom wired point → source url
        assert _count(
            sdk,
            "MATCH (p:Point {id:$pid})-[:extractedFrom]->(s:Source {url:$url}) RETURN count(*)",
            {"pid": p1, "url": url},
        ) == 1

    def test_mixed_ref_and_external_ids(self, sdk):
        # A connection may reference a bundle item AND a pre-existing node
        existing = sdk._create_point("claim", "pre-existing point", status="live")
        bundle = {
            "points": [{"ref": "p1", "kind": "claim", "content": "new point"}],
            "connections": [
                {"from": "p1", "to": existing["id"], "operator": "IMPL",
                 "reify": True},
            ],
        }
        res = sdk._ingest(bundle)
        p1 = res["ids"]["points"][0]
        assert _count(
            sdk,
            "MATCH (o:Point {is_operator:true, op_type:'IMPL'}) "
            "WHERE (o)-[:IMPL]->({id:$a}) AND (o)-[:IMPL]->({id:$b}) "
            "RETURN count(o)",
            {"a": p1, "b": existing["id"]},
        ) == 1

    def test_refs_in_entity_props_resolve(self, sdk):
        # authoredBy/ownedBy/managedBy + about* props may use bundle refs
        bundle = {
            "points": [
                {"ref": "p1", "kind": "claim", "content": "claim one"},
                {"ref": "p2", "kind": "claim", "content": "claim two"},
            ],
            "entities": [
                {"ref": "org", "type": "subject", "name": "Acme Corp"},
                {"ref": "evt", "type": "event", "name": "Launch event",
                 "eventKind": "launch", "aboutPoint": "p2"},
            ],
            "connections": [],
        }
        res = sdk._ingest(bundle)
        org = res["ids"]["entities"][0]
        evt = res["ids"]["entities"][1]
        p2 = res["ids"]["points"][1]
        # subject → subject ownership via ref
        # event → point about edge via ref
        assert _count(
            sdk,
            "MATCH (e:Event {id:$eid})-[:aboutPoint]->(p:Point {id:$pid}) RETURN count(*)",
            {"eid": evt, "pid": p2},
        ) == 1
        assert org  # entity created

    def test_duplicate_refs_raise(self, sdk):
        bundle = {
            "points": [
                {"ref": "p1", "kind": "claim", "content": "a"},
                {"ref": "p1", "kind": "claim", "content": "b"},
            ],
        }
        with pytest.raises(ValueError, match="ref"):
            sdk._ingest(bundle)

    def test_unresolvable_connection_endpoint_raises(self, sdk):
        bundle = {
            "points": [{"ref": "p1", "kind": "claim", "content": "a"}],
            "connections": [
                {"from": "p1", "to": "ghost-ref", "operator": "IMPL"},
            ],
        }
        with pytest.raises(ValueError):
            sdk._ingest(bundle)


# ── reification rule ────────────────────────────────────────────────

class TestReificationRule:
    def test_plain_point_connection_is_reified(self, sdk):
        """§8 routing (A3) + the endpoint-kind gate (#8499): a PLAIN
        {operator: IMPL} connection between two :Points is REIFIED into an
        operator — NOT the operator-less direct edge.

        ⛔ Owner ruling 2026-10-13 (#8499; reverses A3's plain-IMPL arm and
        #1061's operator-less Point→Point arm): Point↔Point relations are
        operator-mediated — an operator-less edge can be neither mitigated nor
        annotated, so it cannot carry the epistemic weighting a Point relation
        claims. (Durability was the original third argument — such an edge was
        journaled but never replayed, A10 #1048 — but #8499 landed the
        ``DirectEdgeCreated`` fold, so it now survives ``rebuild_all`` too.)
        ``create_direct_edge`` remains the explicit operator-less surface (see
        tests/test_8499_point_mediated_routing.py).
        """
        bundle = {
            "points": [
                {"ref": "pA", "kind": "claim", "content": "supports"},
                {"ref": "pB", "kind": "claim", "content": "supported"},
            ],
            "connections": [{"from": "pA", "to": "pB", "operator": "IMPL"}],
        }
        res = sdk._ingest(bundle, granularity="granular")
        # REIFIED: one operator node, an IMPL edge per input, no bare edge.
        assert _operator_count(sdk, "IMPL") == 1
        assert _edge_count(sdk, "IMPL") == 2
        assert _count(
            sdk,
            "MATCH (a:Point)-[r:IMPL]->(b:Point) "
            "WHERE coalesce(a.is_operator,false)=false "
            "AND coalesce(b.is_operator,false)=false RETURN count(r)",
        ) == 0
        assert _count(
            sdk, "MATCH (o:Point {is_operator:true}) RETURN count(o)") == 1
        # `ids["connections"][0]` is a real operator NODE id, and the conn_result
        # is the operator entry — the direct-edge descriptor shape is gone
        # (plan §5.5 route matrix, cycle-22).
        op_id = res["ids"]["connections"][0]
        assert isinstance(op_id, str)
        assert sdk._get_point(op_id)["is_operator"] is True
        conn_entry = next(e for e in res["results"]
                          if e["section"] == "connections")
        assert set(conn_entry["result"].keys()) == {"operator_id", "deduped"}
        assert conn_entry["result"]["deduped"] is False
        assert res["created"]["connections"] == 1
        # The override is reported, never silent.
        assert any("point_mediated_route" in w for w in res["warnings"])

    def test_reify_connection_creates_operator(self, sdk):
        """§8 routing: {operator: IMPL, reify:true} is the EXPLICIT-ANCHOR
        path — create_operator (the operator node exists)."""
        bundle = {
            "points": [
                {"ref": "pA", "kind": "claim", "content": "supports"},
                {"ref": "pB", "kind": "claim", "content": "supported"},
            ],
            "connections": [{"from": "pA", "to": "pB", "operator": "IMPL",
                              "reify": True}],
        }
        res = sdk._ingest(bundle)
        assert _operator_count(sdk, "IMPL") == 1
        op_id = res["ids"]["connections"][0]
        op = sdk._get_point(op_id)
        assert op["is_operator"] is True
        assert op["op_type"] == "IMPL"

    def test_structural_connection_stays_plain(self, sdk):
        bundle = {
            "points": [{"ref": "pA", "kind": "claim", "content": "a"}],
            "entities": [{"ref": "author", "type": "subject", "name": "Author"}],
            "connections": [{"from": "pA", "to": "author", "relation": "authoredBy"}],
        }
        res = sdk._ingest(bundle)  # noqa: F841
        # structural edge exists, NO operator node created for it
        assert _edge_count(sdk, "authoredBy") == 1
        assert _operator_count(sdk, "IMPL") == 0
        assert _count(
            sdk,
            "MATCH (o:Point {is_operator:true}) RETURN count(o)",
        ) == 0

    def test_nand_operator_connection(self, sdk):
        """§8 routing + the #8499 gate: a plain {operator: NAND} connection
        between :Points is REIFIED, and CYCLE-25's direction-absent default
        ('unidirectional') now lands on the OPERATOR node."""
        bundle = {
            "points": [
                {"ref": "pA", "kind": "claim", "content": "A"},
                {"ref": "pB", "kind": "claim", "content": "B"},
            ],
            "connections": [{"from": "pA", "to": "pB", "operator": "NAND"}],
        }
        res = sdk._ingest(bundle)
        assert _operator_count(sdk, "NAND") == 1
        # direction-absent NAND = unidirectional, carried by the operator node
        op = sdk._get_point(res["ids"]["connections"][0])
        assert op["direction"] == "unidirectional"

    def test_connection_with_both_relation_and_operator_raises(self, sdk):
        bundle = {
            "points": [{"ref": "pA", "kind": "claim", "content": "a"}],
            "connections": [
                {"from": "pA", "to": "pA", "operator": "IMPL", "relation": "uses"},
            ],
        }
        with pytest.raises(ValueError, match="exactly one"):
            sdk._ingest(bundle)

    def test_unknown_relation_raises(self, sdk):
        bundle = {
            "points": [{"ref": "pA", "kind": "claim", "content": "a"}],
            "connections": [{"from": "pA", "to": "pA", "relation": "notARelation"}],
        }
        with pytest.raises(ValueError, match="relation"):
            sdk._ingest(bundle)


# ── validation ──────────────────────────────────────────────────────

class TestValidation:
    def test_provenance_targets_validate_before_writing(self, sdk):
        from tortoise.exceptions import BundleValidationError

        url = "https://example.org/source"
        source = {"ref": "local", "url": url, "sourceKind": "document"}
        point = {"ref": "claim", "kind": "statement", "content": "A claim"}
        link = {"from": "claim", "relation": "extractedFrom"}
        bundle = {"points": [point, {"ref": "other", "content": "A different claim"}],
                  "sources": [source], "entities": [{"ref": "\t", "type": "subject", "name": "Reader"}]}
        before = _count(sdk, "MATCH (n) RETURN count(n)")
        for target in ("   ", ["local", "\t\u2003"], "", "other", "\t"):
            with pytest.raises(BundleValidationError) as exc:
                sdk.write_knowledge_batch({
                    **bundle, "connections": [{**link, "to": target}],
                })
            assert [(v["section"], v["index"]) for v in exc.value.violations] == [
                ("connections", 0),
            ]
            assert _count(sdk, "MATCH (n) RETURN count(n)") == before
            assert _edge_count(sdk, "extractedFrom") == 0

        # Source items and document entities both resolve to Source nodes.
        result = sdk.write_knowledge_batch({
            "points": [point], "sources": [{**source, "ref": "   "}],
            "entities": [{"ref": "\t", "type": "document", "name": "Brief", "documentKind": "brief"}],
            "connections": [{**link, "to": ["   ", "\t"]}],
        })
        ids = result["ids"]
        assert sorted(_query(sdk, "MATCH (p:Point)-[:extractedFrom]->(s:Source) RETURN p.id, s.id")) == sorted([
            [ids["points"][0], ids["sources"][0]], [ids["points"][0], ids["entities"][0]],
        ])

    def test_blank_provenance_rejected_before_creating_sources(self, sdk):
        from tortoise.exceptions import BundleValidationError

        source = {"ref": "   ", "url": "https://example.org/source", "sourceKind": "document"}
        point = {"content": "A claim", "extractedFrom": ["   ", "\t\u2003"]}
        before = _count(sdk, "MATCH (n) RETURN count(n)")
        for section, index, bundle in [
            ("sources", 1, {"sources": [source, {"url": " \u2003", "sourceKind": "document"}]}),
            ("points", 0, {"sources": [source], "points": [point]}),
        ]:
            with pytest.raises(BundleValidationError) as exc:
                sdk.write_knowledge_batch(bundle)
            assert [(v["section"], v["index"]) for v in exc.value.violations] == [(section, index)]
            assert _count(sdk, "MATCH (n) RETURN count(n)") == before

        # The point writer resolves source labels before linking.
        result = sdk.write_knowledge_batch({
            "sources": [source], "points": [{**point, "extractedFrom": ["   "]}],
        })
        assert _query(sdk, "MATCH (p:Point)-[:extractedFrom]->(s:Source) RETURN p.id, s.id") == [
            [result["ids"]["points"][0], result["ids"]["sources"][0]],
        ]

    def test_missing_sections_are_fine(self, sdk):
        res = sdk._ingest({})
        assert res["created"] == {
            "points": 0, "entities": 0, "sources": 0, "connections": 0,
        }
        assert res["ids"] == {
            "points": [], "entities": [], "sources": [], "connections": [],
            "refs": {},
        }

    def test_point_item_requires_content(self, sdk):
        with pytest.raises(ValueError, match="content"):
            sdk._ingest({"points": [{"kind": "claim"}]})

    def test_point_item_without_kind_defaults_to_statement(self, sdk):
        # CYCLE-25 (ontology v3.8): a point item WITHOUT pointKind DEFAULTS
        # to 'statement' (the extraction write kind) — not a violation.
        res = sdk._ingest({"points": [{"ref": "p", "content": "no kind"}]})
        pid = res["ids"]["points"][0]
        assert sdk._get_point(pid)["pointKind"] == "statement"

    def test_event_point_kind_rejected(self, sdk):
        # CYCLE-25: pointKind 'event' is REMOVED (#1013) — episodic records
        # are entity items type:'event' with eventKind.
        with pytest.raises(ValueError, match="event"):
            sdk._ingest({"points": [{"kind": "event", "content": "x"}]})

    def test_entity_requires_type_and_name(self, sdk):
        with pytest.raises(ValueError, match="type"):
            sdk._ingest({"entities": [{"name": "x"}]})
        with pytest.raises(ValueError, match="type"):
            sdk._ingest({"entities": [{"type": "gadget", "name": "x"}]})

    def test_event_entity_requires_eventKind(self, sdk):
        with pytest.raises(ValueError, match="eventKind"):
            sdk._ingest({"entities": [{"type": "event", "name": "launch"}]})

    def test_source_requires_url_and_sourceKind(self, sdk):
        with pytest.raises(ValueError, match="url"):
            sdk._ingest({"sources": [{"sourceKind": "report"}]})
        with pytest.raises(ValueError, match="sourceKind"):
            sdk._ingest({"sources": [{"url": "https://x.example"}]})

    def test_connection_requires_from_and_to(self, sdk):
        with pytest.raises(ValueError, match="from"):
            sdk._ingest({"connections": [{"to": "x", "operator": "IMPL"}]})


# ── regression ──────────────────────────────────────────────────────

class TestRegression:

    def test_create_point_dedup_still_works(self, sdk):
        p1 = sdk._create_point("claim", "same", dedup=True)
        p2 = sdk._create_point("claim", "same", dedup=True)
        assert p1["id"] == p2["id"]

# ── batch_id (epic #902 A4, §4.2) ──────────────────────────────────

@pytest.fixture
def sdk_logged():
    """SDK with a JSONL event log (for BatchIdStamped record assertions)."""
    base = tempfile.mkdtemp(prefix="tortoise_ingest_batch_id_test_")
    log = os.path.join(base, "events.jsonl")
    sdk = TortoiseSDK(os.path.join(base, "test.db"), event_log_path=log)
    sdk._log_path = log
    yield sdk
    sdk.close()
    shutil.rmtree(base, ignore_errors=True)


def _batch_records(sdk):
    """All BatchIdStamped JSONL records appended by *sdk* (in order)."""
    with open(sdk._log_path, encoding="utf-8") as f:
        return [
            json.loads(line)
            for line in f.read().splitlines()
            if line.strip()
        ]


def _batch_id_records(sdk):
    return [e for e in _batch_records(sdk) if e.get("type") == "BatchIdStamped"]


class TestBatchId:
    def test_response_carries_ulid_shaped_batch_id(self, sdk):
        import re
        ulid_re = re.compile(r"^[0-7][0-9A-HJKMNP-TV-Z]{25}$", re.IGNORECASE)
        res = sdk._ingest(_full_bundle())
        bid = res["batch_id"]
        assert isinstance(bid, str) and len(bid) == 26
        assert ulid_re.match(bid), bid

    def test_every_created_point_stamped_plain_and_operator(self, sdk):
        # E2E-5.1 assertion 2: batch_id present on EVERY bundle-created Point —
        # plain points AND the operator Point (stamped POST-WRITE keyed on the
        # returned id — create_operator accepts no props).
        res = sdk._ingest(_full_bundle())
        bid = res["batch_id"]
        stamped = _count(
            sdk,
            "MATCH (n:Point {batch_id:$b}) RETURN count(n)",
            {"b": bid},
        )
        # 2 plain points + 1 operator point
        assert stamped == 3
        unstamped = _count(
            sdk, "MATCH (n:Point) WHERE n.batch_id IS NULL RETURN count(n)")
        assert unstamped == 0
        op_id = next(i for i in res["ids"]["connections"] if isinstance(i, str))
        assert sdk._get_point(op_id)["batch_id"] == bid

    def test_batch_id_equal_across_fresh_graphs(self, sdk):
        # E2E-5.1: same canonical bundle content ⇒ same content-derived key.
        base = tempfile.mkdtemp(prefix="tortoise_ingest_batch_id_g2_")
        sdk2 = TortoiseSDK(os.path.join(base, "test.db"))
        try:
            b1 = sdk._ingest(_full_bundle())["batch_id"]
            b2 = sdk2._ingest(_full_bundle())["batch_id"]
            assert b1 == b2
        finally:
            sdk2.close()

    def test_reingest_same_bundle_same_batch_id_no_rewrite(self, sdk):
        first = sdk._ingest(_full_bundle())
        second = sdk._ingest(_full_bundle())
        assert second["batch_id"] == first["batch_id"]
        # dedup hits keep their stamp — every point still carries ONE batch_id
        # and no NEW BatchIdStamped record is emitted on a clean re-ingest.
        assert _count(
            sdk,
            "MATCH (n:Point {batch_id:$b}) RETURN count(n)",
            {"b": first["batch_id"]},
        ) == 3

    def test_reingest_does_not_duplicate_records(self, sdk_logged):
        sdk_logged._ingest(_full_bundle())
        before = len(_batch_id_records(sdk_logged))
        sdk_logged._ingest(_full_bundle())
        after = len(_batch_id_records(sdk_logged))
        assert after == before  # (h)-repair is a no-op when records exist

    def test_dedup_hit_with_different_batch_id_keeps_original(self, sdk):
        # A point already stamped with ANOTHER bundle's batch_id keeps it —
        # dedup never rewrites provenance.
        bundle = _full_bundle()
        res = sdk._ingest(bundle)
        bid = res["batch_id"]
        # simulate a point stamped with a different batch (e.g. a prior import)
        other_bid = "0AAAAAAAAAAAAAAAAAAAAAAAAA"
        pid = res["ids"]["points"][0]
        sdk._get_proj().g.query(
            "MATCH (n:Point {id:$id}) SET n.batch_id = $bid",
            params={"id": pid, "bid": other_bid},
        )
        res2 = sdk._ingest(bundle)
        assert res2["batch_id"] == bid
        assert sdk._get_point(pid)["batch_id"] == other_bid

    def test_row14_pre_existing_batch_less_point_acquires(self, sdk):
        # E2E-10 row 14: a batch-less pre-existing LIVE point that dedup-hits
        # ACQUIRES the bundle's batch_id on its first dedup-hit.
        pid = sdk._create_point("claim", "Rust is memory-safe by default.")["id"]
        sdk._update_point(pid, status="live")  # months-old LIVE graph shape
        res = sdk._ingest(_full_bundle())
        assert res["deduped"]["points"] == 1
        assert res["batch_id"] is not None
        assert sdk._get_point(pid)["batch_id"] == res["batch_id"]

    def test_stamp_when_absent_crash_position_f(self, sdk):
        # Crash position (f): create_point succeeded, the stamp never landed —
        # the retry's dedup hit applies stamp-when-absent (completing an
        # interrupted stamp, not rewriting provenance).
        pid = sdk._create_point("claim", "Rust is memory-safe by default.")["id"]
        assert "batch_id" not in sdk._get_point(pid)
        res = sdk._ingest(_full_bundle())
        assert res["deduped"]["points"] == 1
        assert sdk._get_point(pid)["batch_id"] == res["batch_id"]

    def test_h_record_repair_reemits_only_missing_record(self, sdk_logged):
        # Crash sub-position (h): the prop SET landed but the JSONL record did
        # not → the retry re-emits ONLY the missing record (never duplicates
        # existing records, never rewrites the prop).
        res = sdk_logged._ingest(_full_bundle())
        bid = res["batch_id"]
        pid = res["ids"]["points"][0]
        records = _batch_id_records(sdk_logged)
        assert len(records) == 3
        # Simulate the (h) crash: drop pid's BatchIdStamped record from the log
        kept = [e for e in records if not (
            e.get("type") == "BatchIdStamped" and e.get("id") == pid)]
        assert len(kept) == 2
        with open(sdk_logged._log_path, "w", encoding="utf-8") as f:
            for e in _batch_records(sdk_logged):
                if not (e.get("type") == "BatchIdStamped"
                        and e.get("id") == pid):
                    f.write(json.dumps(e) + "\n")
        # Prop is PRESENT (the SET survived); the record is missing.
        assert sdk_logged._get_point(pid)["batch_id"] == bid
        # Retry → repair: exactly the missing record re-emitted.
        res2 = sdk_logged._ingest(_full_bundle())
        assert res2["batch_id"] == bid
        repaired = _batch_id_records(sdk_logged)
        assert len(repaired) == 3
        assert any(
            e.get("type") == "BatchIdStamped" and e.get("id") == pid
            for e in repaired
        )
        assert sdk_logged._get_point(pid)["batch_id"] == bid  # prop untouched

    def test_operator_dedup_hit_stamp_when_absent(self, sdk):
        # Crash position (g): an operator Point created but never stamped is
        # stamped on the retry's _find_operator dedup hit.
        res = sdk._ingest(_full_bundle())
        bid = res["batch_id"]
        op_id = next(i for i in res["ids"]["connections"] if isinstance(i, str))
        sdk._get_proj().g.query(
            "MATCH (n:Point {id:$id}) REMOVE n.batch_id",
            params={"id": op_id},
        )
        assert "batch_id" not in sdk._get_point(op_id)
        res2 = sdk._ingest(_full_bundle())
        assert res2["deduped"]["connections"] == 3
        assert sdk._get_point(op_id)["batch_id"] == bid

    def test_jsonl_record_shape_and_content_hash(self, sdk_logged):
        # §4.2 rebuild-durability record: {id, batch_id, content_hash?} via
        # the JSONL branch — plain points carry the dedup-key content_hash;
        # operator Points (not content-hash dedupable) omit it.
        res = sdk_logged._ingest(_full_bundle())
        bid = res["batch_id"]
        records = _batch_id_records(sdk_logged)
        assert len(records) == 3
        plain_ids = set(res["ids"]["points"])
        op_ids = {i for i in res["ids"]["connections"] if isinstance(i, str)}
        for rec in records:
            assert rec["type"] == "BatchIdStamped"
            assert rec["batch_id"] == bid
            assert rec["id"] in plain_ids | op_ids
            assert rec.get("projection_version") == 2  # _emit_event JSONL
        plain_recs = [r for r in records if r["id"] in plain_ids]
        op_recs = [r for r in records if r["id"] in op_ids]
        assert len(plain_recs) == 2 and len(op_recs) == 1
        assert all(r.get("content_hash") for r in plain_recs)
        assert "content_hash" not in op_recs[0]

    def test_no_graph_event_store_write_for_batch_id_record(self, sdk_logged):
        # _stamp_batch_id is a single SET + JSONL-ONLY record — NO GraphEvent
        # store write (BatchIdStamped is not in _GRAPH_EVENT_TYPES).
        sdk_logged._ingest(_full_bundle())
        assert _count(
            sdk_logged,
            "MATCH (e:GraphEvent {type:'BatchIdStamped'}) RETURN count(e)",
        ) == 0

    def test_ingest_scoped_guard_rejects_batch_id_in_props(self, sdk):
        # §5.2 check 8 (INGEST-SCOPED guard): batch_id is server-managed — a
        # bundle must not forge it. (The GLOBAL _sanitize_props rejection is
        # deferred until #785 adopts _stamp_batch_id — GATE-2 Q5.)
        for section, item in (
            ("points", {"kind": "claim", "content": "x", "batch_id": "FORGED"}),
            ("entities", {"type": "subject", "name": "x", "batch_id": "FORGED"}),
            ("sources", {"url": "https://x.example", "sourceKind": "report",
                         "batch_id": "FORGED"}),
            ("connections", {"from": "a", "to": "b", "operator": "IMPL",
                             "batch_id": "FORGED"}),
        ):
            with pytest.raises(ValueError, match="batch_id"):
                sdk._ingest({section: [item]})

    def test_guard_rejects_before_any_mutation(self, sdk):
        # The ingest-scoped guard fires BEFORE any node is written (Phase 1 —
        # zero-mutation discipline, J2).
        with pytest.raises(ValueError, match="batch_id"):
            sdk._ingest({"points": [{"kind": "claim", "content": "x",
                                    "batch_id": "FORGED"}]})
        assert _point_count(sdk) == 0

    def test_e2e56_batch_id_invariance_via_ingest(self, sdk):
        # E2E-5.6 end-to-end: re-serialized bundles (shuffled keys + reordered
        # lists + renamed refs) ingest to ONE identical batch_id on fresh
        # graphs — guards cross-graph equality and crash-retry single id.
        canonical = _full_bundle()
        bid = sdk._ingest(canonical)["batch_id"]

        def _shuffle(value):
            if isinstance(value, dict):
                return {_shuffle(k): _shuffle(v)
                        for k, v in reversed(list(value.items()))}
            if isinstance(value, list):
                return [_shuffle(v) for v in value]
            return value

        renamed = {"p1": "alpha", "p2": "beta", "s1": "gamma",
                   "src1": "delta", "c1": "1", "c2": "2", "c3": "3"}

        def _rename(x):
            if isinstance(x, dict):
                return {_rename(k): _rename(v) for k, v in x.items()}
            if isinstance(x, list):
                return [_rename(v) for v in x]
            if isinstance(x, str) and x in renamed:
                return renamed[x]
            return x

        variant = _rename(_shuffle(canonical))
        variant["connections"] = list(reversed(variant["connections"]))
        base = tempfile.mkdtemp(prefix="tortoise_ingest_batch_id_v_")
        sdk2 = TortoiseSDK(os.path.join(base, "test.db"))
        try:
            assert sdk2._ingest(variant)["batch_id"] == bid
        finally:
            sdk2.close()


# ═══════════════════════════════════════════════════════════════════════
# A3 (§5.5, #1053): the operator-dedup richer return + §8 direct-edge routing
# ═══════════════════════════════════════════════════════════════════════

class TestA3DirectEdgeRouting:
    """§8 connection-routing (A3) UNDER the endpoint-kind gate (#8499).

    ⛔ Owner ruling 2026-10-13 (#8499; reverses A3's plain-IMPL/NAND arm and
    #1061's operator-less Point→Point arm): a plain {operator: IMPL|NAND}
    connection between two :Points is REIFIED into an operator — the OPERATOR
    node, not the edge, carries label / direction / batch_id. An operator-less
    edge can be neither mitigated nor annotated, so it cannot carry the
    epistemic weighting a Point relation claims. (Its old loss on
    ``rebuild_all`` — A10 #1048 — is retired: #8499 landed the
    ``DirectEdgeCreated`` fold, so it survives a rebuild now.)

    ``create_direct_edge`` is untouched and remains the explicit operator-less
    surface — the Object↔Object carve-out, and the migration path for existing
    operator-less relations
    (tests/test_8499_point_mediated_routing.py::TestDirectEdgeWriterUnchanged).
    """

    def test_plain_impl_point_pair_is_reified(self, sdk):
        bundle = {
            "points": [
                {"ref": "pA", "kind": "claim", "content": "A supports B"},
                {"ref": "pB", "kind": "claim", "content": "B"},
            ],
            "connections": [{"from": "pA", "to": "pB", "operator": "IMPL",
                              "label": "supports"}],
        }
        res = sdk._ingest(bundle, granularity="granular", promotion_policy="auto")
        assert _operator_count(sdk, "IMPL") == 1
        # label + batch_id on the OPERATOR NODE (not the edge)
        op = sdk._get_point(res["ids"]["connections"][0])
        assert op["label"] == "supports"
        assert op["batch_id"] == res["batch_id"]
        # conn_result shape (plan §5.5 route matrix, cycle-22): the direct-edge
        # descriptor is replaced by the operator entry.
        conn = next(e for e in res["results"] if e["section"] == "connections")
        assert set(conn["result"].keys()) == {"operator_id", "deduped"}
        assert conn["result"]["deduped"] is False
        assert any("point_mediated_route" in w for w in res["warnings"])
        # idempotent re-ingest → deduped, still exactly ONE operator
        r2 = sdk._ingest(bundle, granularity="granular", promotion_policy="auto")
        assert _operator_count(sdk, "IMPL") == 1
        conn2 = next(e for e in r2["results"] if e["section"] == "connections")
        assert conn2["result"]["deduped"] is True

    def test_plain_nand_direction_default_moves_to_the_operator(self, sdk):
        """CYCLE-25's direction-absent extraction default survives the gate —
        it now lands on the OPERATOR node (the edge carries no direction)."""
        bundle = {
            "points": [
                {"ref": "pA", "kind": "claim", "content": "A"},
                {"ref": "pB", "kind": "claim", "content": "B"},
            ],
            "connections": [{"from": "pA", "to": "pB", "operator": "NAND"}],
        }
        res = sdk._ingest(bundle)
        assert _operator_count(sdk, "NAND") == 1
        op = sdk._get_point(res["ids"]["connections"][0])
        assert op["direction"] == "unidirectional"


class TestA3OperatorDedupRicherReturn:
    """§5.5: _find_operator returns exact-hit | partial-absorb | decline | miss."""

    def test_exact_hit_direction_absent_matches_default(self, sdk):
        """CYCLE-17/25: a direction-ABSENT IMPL retry matches its own run-1
        operator (stored 'bidirectional') — exactly-once on the default shape."""
        bundle = {
            "points": [
                {"ref": "pA", "kind": "claim", "content": "A supports B"},
                {"ref": "pB", "kind": "claim", "content": "B"},
            ],
            "connections": [{"from": "pA", "to": "pB", "operator": "IMPL",
                              "reify": True}],
        }
        first = sdk._ingest(bundle)
        second = sdk._ingest(bundle)
        assert _operator_count(sdk, "IMPL") == 1
        assert second["deduped"]["connections"] == 1
        assert second["ids"]["connections"][0] == first["ids"]["connections"][0]

    def test_direction_absent_nand_matches_stored_unidirectional(self, sdk):
        """CYCLE-25: a direction-absent NAND retry matches its run-1
        stored-'unidirectional' operator (exactly-once)."""
        bundle = {
            "points": [
                {"ref": "pA", "kind": "claim", "content": "A"},
                {"ref": "pB", "kind": "claim", "content": "B"},
            ],
            "connections": [{"from": "pA", "to": "pB", "operator": "NAND",
                              "reify": True}],
        }
        first = sdk._ingest(bundle)  # noqa: F841
        second = sdk._ingest(bundle)
        assert _operator_count(sdk, "NAND") == 1
        assert second["deduped"]["connections"] == 1

    def test_partial_absorb_completes_input_set(self, sdk):
        """§5.5 partial-absorb: a draft partial operator on a PROPER
        SUBSET absorbs the retry — completes the written set on the REAL
        operator (is_operator:true, per-input multiplicity 1), one node per
        id, operator_absorb_completed warning."""
        pa = sdk._create_point("claim", "A")["id"]
        pb = sdk._create_point("claim", "B")["id"]
        pc = sdk._create_point("claim", "C")["id"]
        partial = sdk._create_operator("IMPL", pa, [pc], promote_source=False)
        bundle = {
            "points": [], "entities": [], "sources": [],
            "connections": [{"from": pa, "to": [pb, pc], "operator": "IMPL",
                              "reify": True}],
        }
        res = sdk._ingest(bundle, promotion_policy="auto")
        assert _operator_count(sdk, "IMPL") == 1
        assert res["deduped"]["connections"] == 1
        assert res["ids"]["connections"][0] == partial["id"]
        # EXACTLY ONE node per id (no duplicate from the edge-completion MERGE)
        for pid in (partial["id"], pa, pb, pc):
            assert _count(sdk, "MATCH (n:Point {id:$p}) RETURN count(n)",
                          {"p": pid}) == 1, f"duplicate node for {pid}"
        # the REAL operator (is_operator:true) has the full set, multiplicity 1
        n = _count(
            sdk,
            "MATCH (o:Point {is_operator:true, id:$p})-[:IMPL]->() "
            "RETURN count(*)",
            {"p": partial["id"]},
        )
        assert n == 3  # [A, B, C] completed
        assert any("operator_absorb_completed" in w for w in res["warnings"])

    def test_label_dropped_resubmit_does_not_absorb_labeled(self, sdk):
        """CYCLE-14/15: a label-ABSENT retry must NOT absorb a LABELED
        operator (the cross-absorption semantic-theft class) — strict miss →
        a fresh operator + partial_operator_residue on the old one."""
        pa = sdk._create_point("claim", "A")["id"]
        pb = sdk._create_point("claim", "B")["id"]
        sdk._create_operator("IMPL", pa, [pb], label="L", promote_source=False)
        bundle = {
            "points": [], "entities": [], "sources": [],
            "connections": [{"from": pa, "to": pb, "operator": "IMPL",
                              "reify": True}],
        }
        res = sdk._ingest(bundle)  # noqa: F841
        assert _operator_count(sdk, "IMPL") == 2  # strict miss → new operator
        # the labeled partial stays as residue (never absorbed by a no-label
        # retry — the semantic-theft class stays closed)
        labeled = sdk._get_proj().g.query(
            "MATCH (o:Point {is_operator:true, label:'L'}) RETURN count(o)"
        ).result_set[0][0]
        assert labeled == 1

    def test_decline_on_two_candidates(self, sdk):
        """§5.5: TWO+ qualifying partials → decline + partial_operator_residue
        warning; the retry creates a fresh complete operator."""
        pa = sdk._create_point("claim", "A")["id"]
        pb = sdk._create_point("claim", "B")["id"]
        pc = sdk._create_point("claim", "C")["id"]
        sdk._create_operator("IMPL", pa, [pc], promote_source=False)
        sdk._create_operator("IMPL", pa, [pb], promote_source=False)
        bundle = {
            "points": [], "entities": [], "sources": [],
            "connections": [{"from": pa, "to": [pb, pc], "operator": "IMPL",
                              "reify": True}],
        }
        res = sdk._ingest(bundle)
        assert _operator_count(sdk, "IMPL") == 3  # 2 residue + 1 fresh
        assert res["created"]["connections"] == 1
        assert any("partial_operator_residue" in w for w in res["warnings"])

    def test_rebuild_survives_absorbed_operator(self, sdk, tmp_path):
        """§5.5 cycle-13: the absorbed operator survives post-rebuild at the
        FULL input set, per-input multiplicity 1 (the #548 graph-only-point
        snapshot captures it from its edges), count()==1 per id."""
        pa = sdk._create_point("claim", "A")["id"]
        pb = sdk._create_point("claim", "B")["id"]
        pc = sdk._create_point("claim", "C")["id"]
        partial = sdk._create_operator("IMPL", pa, [pc], promote_source=False)
        bundle = {
            "points": [], "entities": [], "sources": [],
            "connections": [{"from": pa, "to": [pb, pc], "operator": "IMPL",
                              "reify": True}],
        }
        sdk._ingest(bundle)
        # pre-rebuild: the real operator at the full set
        n = _count(sdk,
                   "MATCH (o:Point {is_operator:true, id:$p})-[:IMPL]->() "
                   "RETURN count(*)", {"p": partial["id"]})
        assert n == 3
        # write a journal + rebuild (the #548 snapshot synthesizes OperatorAdded
        # for graph-only operator points from their edges)
        events_dir = tmp_path / "events"
        events_dir.mkdir()
        log_path = str(events_dir / "events.jsonl")
        sdk._event_log_path = log_path
        sdk._get_proj().rebuild_all(str(events_dir), confirm_destructive=True)
        # post-rebuild: the operator survives at the full input set
        assert _count(sdk, "MATCH (n:Point {id:$p}) RETURN count(n)",
                      {"p": partial["id"]}) == 1
        n2 = _count(sdk,
                    "MATCH (o:Point {is_operator:true, id:$p})-[:IMPL]->() "
                    "RETURN count(*)", {"p": partial["id"]})
        assert n2 == 3


# ── #5244: a connection's `mitigation` is APPLIED, never dropped ─────

def _mitigation_bundle(strength: float = 0.3,
                       reason: str = "p1 is unreliable") -> dict:
    return {
        "points": [
            {"ref": "p1", "kind": "claim", "content": "A implies B."},
            {"ref": "p2", "kind": "claim", "content": "B."},
        ],
        "entities": [], "sources": [],
        "connections": [
            {"from": "p1", "to": "p2", "operator": "IMPL",
             "mitigation": {"reason": reason, "strength": strength}},
        ],
    }


def _mitigation_rows(sdk, op_id: str):
    return _query(
        sdk,
        "MATCH (op:Point {id:$op})-[:mitigated_by]->(m:Point) "
        "RETURN m.id, m.content, m.mitigation_strength, m.is_operator",
        {"op": op_id},
    )


class TestConnectionMitigation:
    """#5244 — a connection spec's `mitigation` was validated (dict, non-empty
    `reason`, numeric `strength`) and then DROPPED: the operator was written,
    no mitigation Point existed, no `(op)-[:mitigated_by]->(m)` edge, and the
    response carried no warning. Every read-back assetion below counts 0 on
    the pre-fix code."""

    def test_mitigation_point_and_edge_are_written(self, sdk):
        res = sdk._ingest(_mitigation_bundle())
        op_id = res["ids"]["connections"][0]
        assert isinstance(op_id, str), res["ids"]["connections"]
        assert _edge_count(sdk, "mitigated_by") == 1
        rows = _mitigation_rows(sdk, op_id)
        assert len(rows) == 1, rows
        mid, content, strength, is_operator = rows[0]
        assert content == "[MITIGATION] p1 is unreliable"
        assert strength == pytest.approx(0.3)
        assert is_operator is False
        # the forward half of the bidirectional link (m)-[:IMPL]->(op)
        assert _count(
            sdk,
            "MATCH (m:Point {id:$m})-[:IMPL]->(op:Point {id:$op}) "
            "RETURN count(*)",
            {"m": mid, "op": op_id},
        ) == 1
        # the write is reported, and the operator-route result shape is
        # UNCHANGED (INGEST_CONTRACT §2.3 route matrix — no new response key)
        assert res["created"]["connections"] == 1

    def test_mitigation_is_written_on_granular_and_auto_policies(self, sdk):
        res = sdk._ingest(_mitigation_bundle(), granularity="granular",
                         promotion_policy="auto")
        op_id = res["ids"]["connections"][0]
        assert len(_mitigation_rows(sdk, op_id)) == 1
        conn_result = next(r["result"] for r in res["results"]
                           if r["section"] == "connections")
        assert set(conn_result.keys()) == {"operator_id", "deduped"}

    def test_resubmission_updates_in_place_and_warns(self, sdk):
        first = sdk._ingest(_mitigation_bundle(0.3))
        assert first["warnings"] == []
        op_id = first["ids"]["connections"][0]
        mid = _mitigation_rows(sdk, op_id)[0][0]

        second = sdk._ingest(_mitigation_bundle(0.5))
        # the operator dedups — the mitigation is applied to the SAME operator
        assert second["ids"]["connections"] == [op_id]
        assert second["deduped"]["connections"] == 1
        # updated IN PLACE: one mitigation Point, same id, new strength
        rows = _mitigation_rows(sdk, op_id)
        assert len(rows) == 1
        assert rows[0][0] == mid, "re-submission must not mint a second mitigation"
        assert rows[0][2] == pytest.approx(0.5)
        assert _edge_count(sdk, "mitigated_by") == 1
        # INGEST_CONTRACT §3.2 key 6 — the in-place update is reported
        assert len(second["warnings"]) == 1, second["warnings"]
        assert second["warnings"][0].startswith(
            f"mitigation_strength_change:{op_id}:{mid}:")
        assert second["warnings"][0].endswith("0.3->0.5")

    def test_reason_change_alone_is_reported_too(self, sdk):
        """Under ONTOLOGY v3.47 (P14), distinct relevance modifier reasons on
        the same operator coexist as independent modifier Points rather than
        overwriting the existing modifier in place."""
        first = sdk._ingest(_mitigation_bundle(0.3, "first reason"))
        op_id = first["ids"]["connections"][0]
        sdk._ingest(_mitigation_bundle(0.3, "second reason"))
        rows = _mitigation_rows(sdk, op_id)
        assert len(rows) == 2
        contents = {r[1] for r in rows}
        assert contents == {"[MITIGATION] first reason", "[MITIGATION] second reason"}

    def test_unchanged_resubmission_is_silent_and_idempotent(self, sdk):
        sdk._ingest(_mitigation_bundle(0.3))
        res2 = sdk._ingest(_mitigation_bundle(0.3))
        assert res2["warnings"] == []
        assert _count(
            sdk,
            "MATCH (m:Point) WHERE m.content STARTS WITH '[MITIGATION]' "
            "RETURN count(m)",
        ) == 1
        assert _edge_count(sdk, "mitigated_by") == 1

    def test_mitigation_point_is_batch_stamped_and_audited(self, sdk):
        # INGEST_CONTRACT §16: batch_id is stamped on EVERY new Point the
        # bundle creates — plain points, operator Points, mitigation Points —
        # and the audit surface reaches all of them.
        res = sdk._ingest(_mitigation_bundle())
        bid = res["batch_id"]
        rows = _query(
            sdk,
            "MATCH (m:Point) WHERE m.content STARTS WITH '[MITIGATION]' "
            "RETURN m.batch_id",
        )
        assert len(rows) == 1 and rows[0][0] == bid
        audit = sdk._list_batch(bid)
        assert audit["counts"]["points"] == 4, audit  # 2 points + operator + mitigation

    def test_mitigation_batch_record_carries_the_operator_link(self, sdk_logged):
        res = sdk_logged._ingest(_mitigation_bundle())
        op_id = res["ids"]["connections"][0]
        mid = _mitigation_rows(sdk_logged, op_id)[0][0]
        recs = [r for r in _batch_id_records(sdk_logged) if r["id"] == mid]
        assert len(recs) == 1, recs
        assert recs[0]["mitigates_operator_id"] == op_id
        assert recs[0]["mitigation_strength"] == pytest.approx(0.3)

    def test_mitigation_applies_on_multi_input_and_absorb(self, sdk):
        # Multi-input fan-out is the documented reason `mitigation` is also a
        # reification anchor (§2.1) — the dampener must land on the operator the
        # fan-out created.
        res = sdk._ingest({
            "points": [{"ref": "a", "content": "A."},
                       {"ref": "b", "content": "B."},
                       {"ref": "c", "content": "C."}],
            "connections": [{"from": "a", "to": ["b", "c"], "operator": "IMPL",
                             "mitigation": {"reason": "multi", "strength": 0.2}}],
        })
        oid = res["ids"]["connections"][0]
        assert [r[1] for r in _mitigation_rows(sdk, oid)] == [
            "[MITIGATION] multi"]

        # …and on the partial-ABSORB branch: a pre-existing 2-input operator is
        # completed to the wider input set, and the mitigation applies to it
        # (not to a second operator).
        pa, pb, pc = [sdk._create_point("statement", t)["id"]
                      for t in ("P.", "Q.", "R.")]
        op = sdk._create_operator("IMPL", pa, [pb], promote_source=False)
        res2 = sdk._ingest({"connections": [
            {"from": pa, "to": [pb, pc], "operator": "IMPL",
             "mitigation": {"reason": "absorbed", "strength": 0.4}}]})
        assert res2["ids"]["connections"] == [op["id"]]
        assert any(w.startswith("operator_absorb_completed:")
                   for w in res2["warnings"]), res2["warnings"]
        rows = _mitigation_rows(sdk, op["id"])
        assert len(rows) == 1
        assert rows[0][1] == "[MITIGATION] absorbed"
        assert rows[0][2] == pytest.approx(0.4)

    def test_dedup_hit_without_a_prior_mitigation_acquires_one(self, sdk):
        # The pre-fix graph shape: the operator exists (an ingest that dropped
        # the mitigation, or a direct create_operator), the mitigation does not.
        # Re-submitting the mitigation-bearing bundle must apply it to the
        # SAME operator — this is also the recovery path for graphs written
        # before the fix (the bundle's batch_id is content-derived, so an
        # identical re-submission still dedups the operator).
        pa = sdk._create_point("claim", "A implies B.")["id"]
        pb = sdk._create_point("claim", "B.")["id"]
        op = sdk._create_operator("IMPL", pa, [pb], promote_source=False)
        assert _mitigation_rows(sdk, op["id"]) == []

        res = sdk._ingest({"connections": [
            {"from": pa, "to": pb, "operator": "IMPL",
             "mitigation": {"reason": "historic loss", "strength": 0.3}}]})
        assert res["ids"]["connections"] == [op["id"]]
        assert res["deduped"]["connections"] == 1
        rows = _mitigation_rows(sdk, op["id"])
        assert len(rows) == 1
        assert rows[0][1] == "[MITIGATION] historic loss"
        assert rows[0][2] == pytest.approx(0.3)
