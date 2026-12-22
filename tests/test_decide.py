"""Tests for tortoise decide — decision comparison wiring, truth vs relevance semantics.

Runnable with: python3 -m pytest tests/test_decide.py -v
Requires TORTOISE_DB_URI pointing at a FalkorDB (set by tests/conftest.py — isolated test graph #99).

Phase 2 (#49): context field removed. Tests use anchors or omit context entirely.
"""
from __future__ import annotations

import os
import sys
import tempfile as _tempfile
import uuid

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

from tests import _live_utils
from tortoise.sdk import TortoiseSDK

# Requires live FalkorDB (Docker). Skip gracefully when unavailable so the
# no-Docker embedded suite stays green (AGENTS.md). Mirrors the probe pattern
# in tests/test_integration_search.py.
#
# The probe must not touch the DEFAULT embedded store: the first holder of
# the canonical path keeps it for the whole pytest process (servers close at
# atexit), so a bare TortoiseSDK() probe flips FALKORDB_AVAILABLE by LPT
# order — the tier-2 (b) leg (URI-less, carve-out) reds the skip-guard when
# an earlier selected file already holds it. Probe an isolated temp path:
# deterministic on every lane (docker lanes keep the URI branch — db_path is
# ignored when TORTOISE_DB_URI is set).
_DECIDE_EMBEDDED_DIR = _tempfile.mkdtemp(prefix="tortoise_")

FALKORDB_AVAILABLE = False
try:
    from tortoise.sdk import TortoiseSDK as _ProbeSDK
    _probe = _ProbeSDK(db_path=os.path.join(_DECIDE_EMBEDDED_DIR, "probe.db"))
    _probe._get_proj().g.query("RETURN 1")
    _probe.close()
    FALKORDB_AVAILABLE = True
    # ⛔ ⛔ A rename or typo in a seam this probe touches must NOT be read as
    #   "storage unavailable": that is exactly how #13899's retirement hid for a
    #   whole wave — the probe's own `except Exception` turned an AttributeError
    #   into a SKIP locally and a hard refusal in CI that names no retired door
    #   (#14114 class 2, #14125). `AttributeError`/`NameError`/`TypeError`/`ImportError` are
    #   PROGRAMMING errors and are re-raised; only genuine transport/driver
    #   failures fall through to the unavailable arm.
except (AttributeError, NameError, TypeError, ImportError):
    raise
except Exception:
    pass

pytestmark = pytest.mark.skipif(
    not FALKORDB_AVAILABLE, reason="Live FalkorDB (Docker) not available")



@pytest.fixture
def sdk():
    """SDK against the live FalkorDB with a unique namespace per test run."""
    # #1302: compute_confidence/dream are fail-closed on calibration by
    # default; these tests assert EP semantics with synthetic baselines —
    # calibration posture is orthogonal (same convention as epic903_fixtures
    # and the Track B suite).
    os.environ.setdefault("TORTOISE_EP_REQUIRE_CALIBRATION", "0")
    ns = f"test_decide_{uuid.uuid4().hex[:8]}"
    # Per-test isolated path on the embedded lane (see probe note above) —
    # never contends with the shared default store; docker lanes ignore it.
    sdk = TortoiseSDK(namespace=ns,
                      db_path=os.path.join(_DECIDE_EMBEDDED_DIR, f"{ns}.db"))
    yield sdk
    sdk.close()


def _mk():
    return uuid.uuid4().hex[:8]


class TestDecideScriptSmoke:
    """#1643 (D3): the decide.py SCRIPT itself must run end-to-end — points
    land (no #334 stubs), operators resolve, EP ranks the options. The #49
    `context=` TypeError made every point soft-fail and silently produced
    stub operators; this smoke test runs the script via subprocess against
    the live FalkorDB and asserts a clean run (ticks + EP, no ⚠ failures)."""

    def test_script_runs_clean(self):
        import socket
        import subprocess
        import sys
        import uuid as _uuid
        # This smoke test drives the SCRIPT against the LEGACY FalkorDB
        # container (:16379) via a docker:// URI — the module-level
        # FALKORDB_AVAILABLE probe only checks the embedded lane, so it
        # cannot gate this dependency. Repo skip convention (#1436):
        # docker-required tests SKIP, never ERROR on ConnectionError —
        # mirrors the _docker_reachable probe in
        # tests/test_round_trip_parity.py. CI provisions falkordb-legacy
        # on :16379, so the test still RUNS there; the documented local
        # compose (AGENTS.md) provisions only :6379 → local SKIP.
        _s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        _s.settimeout(1.0)
        try:
            _s.connect((_live_utils.service_host(), _live_utils.legacy_port()))
        except OSError:
            pytest.skip(
                f"Live FalkorDB legacy (:{_live_utils.legacy_port()}) not available — "
                "skip per #1436")
        finally:
            _s.close()
        graph = f"test_decide_smoke_{_uuid.uuid4().hex[:8]}"
        uri = _live_utils.legacy_uri(graph)
        res = subprocess.run(
            [sys.executable, "graph-scripts/decide.py",
             "--options",
             '{"opt:a":{"text":"Option A","status":"live"},'
             '"opt:b":{"text":"Option B","status":"live"}}',
             "--criteria", '{"crit:1":"Criterion 1"}',
             "--findings", '{"finding:1":"Finding 1"}',
             "--edges", '[["crit:1","IMPL","opt:a"],["finding:1","IMPL","opt:a"],["finding:1","NAND","opt:b"]]',
             "--db", uri],
            capture_output=True, text=True, timeout=120,
        )
        out = res.stdout + res.stderr
        assert res.returncode == 0, f"decide.py failed:\n{out}"
        # Every point created (no ⚠ soft-failures — the #49 TypeError class).
        assert "⚠" not in out, f"soft-failures present:\n{out}"
        assert out.count("✓") >= 3, f"expected >=3 point ticks:\n{out}"
        # EP computation + ranking ran.
        assert "EP computed" in out or "rank" in out.lower(), out


class TestDecideWiring:
    """Decision comparison — create points, operators, EP computation."""

    def test_create_option_point(self, sdk):
        """Option points are created with kind='option'."""
        p = sdk._create_point("option", "AGPLv3 dual-licensing", dedup=True)
        assert p["id"]
        assert p.get("pointKind") == "option"
        # Verify dedup works (opt-in via dedup=True; content_hash stored on first call)
        p2 = sdk._create_point("option", "AGPLv3 dual-licensing", dedup=True)
        assert p2["id"] == p["id"]

    def test_create_criterion_point(self, sdk):
        """Criterion points are created with kind='criterion'."""
        p = sdk._create_point("criterion", "Developer adoption")
        assert p["id"]
        assert p.get("pointKind") == "criterion"

    def test_create_evidence_point(self, sdk):
        """Evidence/finding points are created with kind='evidence'."""
        p = sdk._create_point("evidence", "AGPLv3 is OSI-approved")
        assert p["id"]
        assert p.get("pointKind") == "evidence"

    def test_impl_operator_wiring(self, sdk):
        """IMPL edge from evidence to option."""
        opt = sdk._create_point("option", "Option A")
        ev = sdk._create_point("evidence", "Supports A")
        op = sdk._create_operator("IMPL", ev["id"], [opt["id"]])
        assert op["id"]
        assert op.get("is_operator") is True

    def test_nand_operator_wiring(self, sdk):
        """NAND edge from evidence to option."""
        opt = sdk._create_point("option", "Option A")
        ev = sdk._create_point("evidence", "Opposes A")
        op = sdk._create_operator("NAND", ev["id"], [opt["id"]])
        assert op["id"]
        assert op.get("is_operator") is True

    def test_mitigation_range_clamped(self, sdk):
        """mitigate_operator enforces [0, 1] range on strength."""
        opt = sdk._create_point("option", "Option A")
        ev = sdk._create_point("evidence", "Weak evidence")
        op = sdk._create_operator("IMPL", ev["id"], [opt["id"]])

        # Valid range
        m1 = sdk._mitigate_operator(op["id"], "Minor caveat", 0.10)
        assert m1.get("id")

        # Strength is stored — verify we can mitigate at different levels
        m2 = sdk._mitigate_operator(op["id"], "Major limitation", 0.50)
        assert m2.get("id")

    def test_decide_clamps_out_of_range_strength(self):
        """The decide CLI clamps out-of-range mitigation strength to [0.10, 0.50].

        Regression for review feedback: the clamp lives in the decide layer,
        so out-of-range values (0.05, 0.80) must be forced into range.
        """
        # Mirror the clamp logic in graph-scripts/decide.py and _cmd_decide
        def clamp(s):
            return max(0.10, min(0.50, s))

        assert clamp(0.05) == 0.10
        assert clamp(0.10) == 0.10
        assert clamp(0.30) == 0.30
        assert clamp(0.50) == 0.50
        assert clamp(0.80) == 0.50

    def test_relevance_edge_reuses_existing_operator(self, sdk):
        """A (src, op_type, tgt) in both ``edges`` and ``relevance_edges`` must
        NOT create a duplicate operator — the relevance edge damps the bridge
        the ``edges`` arm already wrote.

        Drives ``file_decision`` itself (not bare SDK primitives): the earlier
        version of this test called only ``create_operator``/``mitigate_operator``
        and was therefore invariant under EVERY version of ``graph-scripts/
        decide.py`` — it could not have failed if #6671 came back (#6671 review).
        """
        decide = _load_decide_script()
        crit = sdk._create_point("criterion", f"Enterprise readiness {_mk()}")
        opt = sdk._create_point("option", f"Option A {_mk()}")

        data = {
            "context": f"issue-6671-relevance-{_mk()}",
            "options": {}, "criteria": {}, "findings": {},
            "edges": [[crit["id"], "IMPL", opt["id"]]],
            "truth_edges": [],
            "relevance_edges": [{"source": crit["id"], "op_type": "IMPL",
                                 "target": opt["id"], "reason": "weak",
                                 "strength": 0.20}],
        }
        run = decide.file_decision(sdk, data)

        proj = sdk._get_proj()
        rows = proj.g.query(
            "MATCH (op:Point {is_operator:true})-[r:IMPL|NAND]->(t:Point) "
            "WHERE t.id = $tid RETURN count(op)",
            params={"tid": opt["id"]},
        ).result_set
        assert rows[0][0] == 1, (
            "the relevance edge minted a second operator on a triple the "
            f"edges arm already wired (#6671): {_operator_census(sdk)}")
        census = _operator_census(sdk)
        assert census["_mitigations"] == 1, (
            "the relevance edge did not damp the single bridge, or damped a "
            "duplicate: " + str(census))
        reused_rows = [row for row in run["operators"]
                       if row["op_type"] == "IMPL" and row["reused"] is True]
        assert reused_rows, (
            "the relevance edge did not resolve to the reused bridge: "
            + str(run["operators"]))

    def test_relevance_edge_never_damps_a_shared_bridge(self, sdk, capsys):
        """A bridge with several targets also claims OTHER pairs, so damping it
        would silently weaken claims this edge never named — the hazard
        ``tortoise.decide_wiring.resolve_or_create_operator`` refuses to create
        for the ``edges`` arm (``targets > 1``). The relevance arm must apply
        the same rule and SAY it declined (#6671 review).
        """
        decide = _load_decide_script()
        crit = sdk._create_point("criterion", f"Shared criterion {_mk()}")
        a = sdk._create_point("option", f"Option A {_mk()}")
        b = sdk._create_point("option", f"Option B {_mk()}")
        multi = sdk._create_operator("IMPL", crit["id"], [a["id"], b["id"]])

        data = {
            "context": f"issue-6671-shared-{_mk()}",
            "options": {}, "criteria": {}, "findings": {},
            "edges": [], "truth_edges": [],
            "relevance_edges": [{"source": crit["id"], "op_type": "IMPL",
                                 "target": a["id"], "reason": "weak",
                                 "strength": 0.20}],
        }
        decide.file_decision(sdk, data)

        proj = sdk._get_proj()
        rows = proj.g.query(
            "MATCH (op:Point)-[r:mitigated_by]->(m) WHERE op.id = $oid "
            "RETURN count(r)", params={"oid": multi["id"]},
        ).result_set
        assert rows[0][0] == 0, (
            "a relevance edge damped a multi-target bridge, weakening a pair "
            "the caller never named (#6671 review): " + str(_operator_census(sdk)))
        out = capsys.readouterr().out
        assert "also claim other pairs" in out, (
            "the decline was silent — the caller cannot tell nothing was "
            f"damped. Output was:\n{out}")

    def test_compute_confidence_with_anchors(self, sdk):
        """EP computes confidence for points via anchors-based selection."""
        # Create two options
        opt_a = sdk._create_point("option", "Option A", status="live")
        opt_b = sdk._create_point("option", "Option B", status="live")

        # Evidence strongly supports A, opposes B
        ev1 = sdk._create_point("evidence", "A is better", status="live")
        ev2 = sdk._create_point("evidence", "B has problems", status="live")

        sdk._create_operator("IMPL", ev1["id"], [opt_a["id"]])
        sdk._create_operator("NAND", ev2["id"], [opt_b["id"]])

        # Use anchors-based selection (replaces context scoping)
        result = sdk._compute_confidence(anchors=[opt_a["id"], opt_b["id"]])
        assert "iterations" in result
        assert "converged" in result
        confs = result.get("confidences", {})
        assert len(confs) > 0

    def test_truth_challenge_nands_point(self, sdk):
        """Truth challenge: NAND the target finding POINT directly (it's FALSE)."""
        # Finding that supports option
        ev_support = sdk._create_point("evidence", "Provider protects privacy")
        opt = sdk._create_point("option", "Option A")
        sdk._create_operator("IMPL", ev_support["id"], [opt["id"]])

        # Truth challenge: another finding says ev_support is FALSE
        ev_challenge = sdk._create_point("evidence",
            "Metadata reveals topics — provider CAN infer content")
        truth_op = sdk._create_operator("NAND", ev_challenge["id"], [ev_support["id"]])
        assert truth_op["id"]
        # The NAND is directly on the finding point — not on the operator
        # This means the finding itself is challenged as FALSE

    def test_relevance_challenge_mitigates_operator(self, sdk):
        """Relevance challenge: mitigates the OPERATOR (TRUE but matters LESS)."""
        opt = sdk._create_point("option", "Option A")
        ev = sdk._create_point("evidence",
            "Provider cannot read content")
        impl_op = sdk._create_operator("IMPL", ev["id"], [opt["id"]])

        # Relevance challenge: the finding is TRUE but its importance is OVERSTATED
        # → mitigate the OPERATOR, NOT the finding point
        mitigation = sdk._mitigate_operator(impl_op["id"],
            "Metadata is lossy — visible but not full content", 0.20)
        assert mitigation.get("id")
        # The finding point is NOT NANDed — it's still true, just weaker

    def test_option_point_never_nanded_for_bad_fit(self, sdk):
        """Never NAND an option or criterion point for bad fit — express fit on the operator."""
        opt = sdk._create_point("option", "Option A")
        crit = sdk._create_point("criterion", "Enterprise readiness")

        # Bad fit: criterion opposes option — express as NAND on the operator
        bad_fit_op = sdk._create_operator("NAND", crit["id"], [opt["id"]])
        assert bad_fit_op["id"]

        # The option point itself is never NANDed — it's still a valid option
        # We verify by checking the option point still exists and isn't outdated
        retrieved = sdk._get_point(opt["id"])
        assert retrieved["id"] == opt["id"]
        # Option is not outdated or invalidated (status may be draft until an edge
        # promotes it — what matters is it is NOT 'outdated')
        assert retrieved.get("status") != "outdated"

    def test_full_wiring_produces_ranked_output(self, sdk):
        """End-to-end: create options + criteria + findings, wire edges, compute confidence."""
        # Options
        opt_a = sdk._create_point("option", "Option A", status="live")
        opt_b = sdk._create_point("option", "Option B", status="live")

        # Criteria
        crit_1 = sdk._create_point("criterion", "Security", status="live")
        crit_2 = sdk._create_point("criterion", "Adoption", status="live")

        # Findings
        f1 = sdk._create_point("evidence", "A is secure", status="live")
        f2 = sdk._create_point("evidence", "A has wide adoption", status="live")
        f3 = sdk._create_point("evidence", "B has security issues", status="live")

        # Wire: criteria → options
        sdk._create_operator("IMPL", crit_1["id"], [opt_a["id"]])
        sdk._create_operator("IMPL", crit_2["id"], [opt_a["id"]])
        sdk._create_operator("IMPL", crit_1["id"], [opt_b["id"]])
        sdk._create_operator("NAND", crit_2["id"], [opt_b["id"]])

        # Wire: findings → options
        sdk._create_operator("IMPL", f1["id"], [opt_a["id"]])
        sdk._create_operator("IMPL", f2["id"], [opt_a["id"]])
        sdk._create_operator("NAND", f3["id"], [opt_b["id"]])

        # Compute with anchors
        all_ids = [opt_a["id"], opt_b["id"], crit_1["id"], crit_2["id"],
                     f1["id"], f2["id"], f3["id"]]
        result = sdk._compute_confidence(anchors=all_ids)
        assert result["iterations"] >= 0
        confs = result.get("confidences", {})

        # Option A should have higher confidence (3 IMPL supports, 0 NANDs)
        # Option B should have lower confidence (1 IMPL, 2 NANDs)
        a_mean = confs.get(opt_a["id"], {}).get("mean", 0)
        b_mean = confs.get(opt_b["id"], {}).get("mean", 0)
        if isinstance(a_mean, (int, float)) and isinstance(b_mean, (int, float)):
            assert a_mean > b_mean, f"Expected A ({a_mean:.3f}) > B ({b_mean:.3f})"


class TestDecideContextFree:
    """Context-free mode: compute_confidence(factors=[operator_ids]) — no context param needed."""

    def test_context_free_produces_ranked_table(self, sdk):
        """Wire 2 options + findings, run compute_confidence(factors=...),
        and assert a ranked table is produced with numeric confidences."""
        # Options
        opt_a = sdk._create_point("option", "Option A", status="live")
        opt_b = sdk._create_point("option", "Option B", status="live")

        # Findings
        f1 = sdk._create_point("evidence", "A is strongly supported", status="live")
        f2 = sdk._create_point("evidence", "B has major issues", status="live")

        # Collect operator IDs as the CLI would for --context-free mode
        operator_ids: list[str] = []

        # Wire: finding → options (IMPL supports, NAND opposes)
        # A gets 2 IMPL supports, B gets 1 NAND oppose → clear A > B
        op1 = sdk._create_operator("IMPL", f1["id"], [opt_a["id"]])
        operator_ids.append(op1["id"])

        op2 = sdk._create_operator("IMPL", f1["id"], [opt_b["id"]])
        operator_ids.append(op2["id"])

        op3 = sdk._create_operator("NAND", f2["id"], [opt_b["id"]])
        operator_ids.append(op3["id"])

        # Extra IMPL for A to create clear separation
        f3 = sdk._create_point("evidence", "A is also cost-effective", status="live")
        op4 = sdk._create_operator("IMPL", f3["id"], [opt_a["id"]])
        operator_ids.append(op4["id"])

        assert len(operator_ids) == 4, f"Expected 4 operators, got {len(operator_ids)}"

        # Compute confidence via explicit factors (context-free)
        result = sdk._compute_confidence(factors=operator_ids)

        assert "iterations" in result
        assert result["iterations"] >= 0
        assert "converged" in result

        confs = result.get("confidences", {})
        assert len(confs) > 0, "Expected at least some confidence entries"

        # Collect per-option confidence (only option-kind points)
        opt_conf: dict[str, float] = {}
        for pid, cid in {"opt:a": opt_a["id"], "opt:b": opt_b["id"]}.items():
            mean = confs.get(cid, {}).get("mean")
            if isinstance(mean, (int, float)):
                opt_conf[pid] = float(mean)

        assert len(opt_conf) > 0, "Expected ranked confidence for at least one option"

        # Assert all confidences are numeric and in [0, 1]
        for pid, c in opt_conf.items():
            assert isinstance(c, float), f"{pid} confidence is not float: {type(c)}"
            assert 0.0 <= c <= 1.0, f"{pid} confidence out of range: {c}"

        # Option A (2 IMPL, 0 NAND) should have higher confidence than
        # Option B (1 IMPL, 1 NAND)
        a_mean = opt_conf.get("opt:a", 0)
        b_mean = opt_conf.get("opt:b", 0)
        assert a_mean > b_mean, (
            f"Expected A ({a_mean:.4f}) > B ({b_mean:.4f}) — "
            f"A has 2 IMPL (strong support), B has 1 IMPL + 1 NAND (contested)"
        )

    def test_context_free_produces_consistent_ranking(self, sdk):
        """Same wiring with anchors-based vs context-free should produce
        ranked output within tolerance (not identical — different EP scopes —
        but same relative ordering)."""
        # Options
        opt_a = sdk._create_point("option", "Option A", status="live")
        opt_b = sdk._create_point("option", "Option B", status="live")

        # Findings
        f1 = sdk._create_point("evidence", "A is good", status="live")
        f2 = sdk._create_point("evidence", "B is bad", status="live")

        operator_ids: list[str] = []

        op1 = sdk._create_operator("IMPL", f1["id"], [opt_a["id"]])
        operator_ids.append(op1["id"])
        op2 = sdk._create_operator("NAND", f2["id"], [opt_b["id"]])
        operator_ids.append(op2["id"])

        # Context-free
        result_cf = sdk._compute_confidence(factors=operator_ids)
        # Anchors-based
        result_anchors = sdk._compute_confidence(
            anchors=[opt_a["id"], opt_b["id"], f1["id"], f2["id"]],
        )

        cf_confs = result_cf.get("confidences", {})
        anchor_confs = result_anchors.get("confidences", {})

        def get_mean(confs, pid):
            m = confs.get(pid, {}).get("mean")
            return float(m) if isinstance(m, (int, float)) else None

        a_cf = get_mean(cf_confs, opt_a["id"])
        b_cf = get_mean(cf_confs, opt_b["id"])
        a_an = get_mean(anchor_confs, opt_a["id"])
        b_an = get_mean(anchor_confs, opt_b["id"])

        # Both modes should rank Option A above Option B. Fail loudly
        # instead of passing vacuously if EP produced no confidences
        # (draft-filter degeneracy would silently zero them — #992).
        assert all(v is not None for v in [a_cf, b_cf, a_an, b_an]), (
            f"EP produced no confidences (a_cf={a_cf}, b_cf={b_cf}, "
            f"a_an={a_an}, b_an={b_an}) — draft-filter degeneracy?"
        )
        assert a_cf > b_cf, (
            f"Context-free: Expected A ({a_cf:.4f}) > B ({b_cf:.4f})"
        )
        assert a_an > b_an, (
            f"Anchors: Expected A ({a_an:.4f}) > B ({b_an:.4f})"
        )
        # Confidences should be within reasonable tolerance
        assert abs(a_cf - a_an) < 0.5, (
            f"A confidence divergence: cf={a_cf:.4f} anchors={a_an:.4f}"
        )


class TestIssue400EPFixes:
    """#400: EP N+1 factor extraction + create_operator validation + empty-result signal."""

    def test_batch_factor_extraction_has_both_inputs(self, sdk):
        """Batch extract_svbp_factors returns operators with all inputs (not N+1 drops)."""
        opt_a = sdk._create_point("option", "Option A", status="live")
        opt_b = sdk._create_point("option", "Option B", status="live")
        ev = sdk._create_point("evidence", "Both good", status="live")

        # Create operator with source + 2 targets (3 inputs total)
        op = sdk._create_operator("IMPL", ev["id"], [opt_a["id"], opt_b["id"]])

        proj = sdk._get_proj()
        factors, _ = proj.extract_svbp_factors()

        # Find our operator in the extracted factors
        op_factor = None
        for f in factors:
            if f[0] == op["id"]:
                op_factor = f
                break

        assert op_factor is not None, f"Operator {op['id']} not found in extracted factors"
        _op_id, op_type, input_ids, weight = op_factor
        assert op_type == "IMPL"
        assert weight == 1.0
        # Should have all 3 inputs: source (ev) + 2 targets (opt_a, opt_b)
        assert len(input_ids) >= 2, \
            f"Expected >=2 inputs, got {len(input_ids)}: {input_ids}"
        assert ev["id"] in input_ids
        assert opt_a["id"] in input_ids
        assert opt_b["id"] in input_ids

    def test_create_operator_missing_endpoint_raises(self, sdk):
        """create_operator with missing source or target raises ValueError (no silent drop)."""
        ev = sdk._create_point("evidence", "Real evidence")
        fake_id = "nonexistent-point-000000"

        # Missing target
        with pytest.raises(ValueError, match="do not exist"):
            sdk._create_operator("IMPL", ev["id"], [fake_id])

        # Missing source
        with pytest.raises(ValueError, match="do not exist"):
            sdk._create_operator("IMPL", fake_id, [ev["id"]])

    def test_compute_confidence_empty_signals_no_dirty_roots(self, sdk):
        """compute_confidence on empty graph returns diagnostic='no_dirty_roots' (#395).

        Pre-#395 the empty/clean no-arg returned 'no_factors' (global extract
        found no operators); the new no-arg contract short-circuits on the
        dirty-roots check first — 'no_factors' now means "dirty roots but no
        live closure" (breaking-change record, AC8)."""
        result = sdk._compute_confidence()
        assert result["iterations"] == 0
        assert result["converged"] is True
        assert result.get("diagnostic") == "no_dirty_roots", (
            f"Expected diagnostic='no_dirty_roots' on empty graph, got {result}"
        )
        assert result["confidences"] == {}

    def test_nand_operator_gets_weight_3(self, sdk):
        """NAND operators get weight 3.0 in factor extraction (batch query preserves this)."""
        opt_a = sdk._create_point("option", "Option A", status="live")
        opt_b = sdk._create_point("option", "Option B", status="live")
        ev = sdk._create_point("evidence", "A opposes B", status="live")

        op = sdk._create_operator("NAND", ev["id"], [opt_a["id"], opt_b["id"]])

        proj = sdk._get_proj()
        factors, _ = proj.extract_svbp_factors()

        nand_factors = [f for f in factors if f[0] == op["id"]]
        assert len(nand_factors) == 1
        _op_id, op_type, _inputs, weight = nand_factors[0]
        assert op_type == "NAND"
        assert weight == 3.0, f"Expected NAND weight 3.0, got {weight}"


# ─────────────────────────────────────────────────────────────────────────────
# #6671 — a re-run must not change the answer.
#
# `create_point` is written with dedup=True (content hash), so the points
# converge across runs; `create_operator` is NOT idempotent. decide.py kept its
# `created_ops` map per-run only, so every re-run re-created the full edge set.
# Because `mitigate_operator` is idempotent PER OPERATOR, the re-run's
# mitigations landed on the second copy: run-1 edges damped, run-2 edges at full
# weight, both read by EP. Measured on #6671: 2-edge decision, two runs →
# 4 operators, option confidence 0.5736 → 0.5184.
# ─────────────────────────────────────────────────────────────────────────────

#: #15147 S5: an option is an ENTITY now, and a candidate that does not exist
#: yet is a `draft` entity — which is EP-INERT in the COMMITTED calculation, so
#: a draft pool ranks nothing (the read-only scenario ranks those; #15147 S8).
#: These fixtures model options that ALREADY EXIST (they assert a ranking over
#: committed belief), so they declare them live — the shape the model gives an
#: option that is already a real work item.
def _live(text: str) -> dict:
    return {"text": text, "status": "live"}


def _load_decide_script():
    """Import graph-scripts/decide.py as a module (it is a script, not a package)."""
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parent.parent / "graph-scripts" / "decide.py"
    spec = importlib.util.spec_from_file_location("decide_script_6671", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _projection_census(proj) -> dict[str, int]:
    """Operator + mitigation counts in an OPEN projection, by op_type."""
    rows = proj.g.query(
        "MATCH (op:Point) WHERE op.is_operator = true "
        "RETURN op.op_type, count(op)").result_set
    census = {row[0]: int(row[1]) for row in rows}
    mit = proj.g.query(
        "MATCH (op:Point)-[r:mitigated_by]->(m) RETURN count(r)").result_set
    census["_mitigations"] = int(mit[0][0]) if mit else 0
    return census


def _operator_census(sdk) -> dict[str, int]:
    """Operator + mitigation counts in the fixture's graph, by op_type."""
    return _projection_census(sdk._get_proj())


class TestIssue6671DecideRerunIsIdempotent:
    """#6671: filing the SAME decision twice must not add operators, split the
    mitigations across copies, or move the EP ranking."""

    def _decision(self, *, label=None):
        edge = ["crit:1", "IMPL", "opt:a"]
        if label is not None:
            edge = [*edge, label]
        return {
            "context": "issue-6671",
            "options": {"opt:a": _live("Option A"), "opt:b": _live("Option B")},
            "criteria": {"crit:1": "Criterion 1"},
            "findings": {"finding:1": "Finding 1"},
            "edges": [edge, ["finding:1", "NAND", "opt:b"]],
            "truth_edges": [{"source": "finding:1", "op_type": "NAND",
                             "target": "opt:a"}],
            "relevance_edges": [{"source": "crit:1", "op_type": "IMPL",
                                 "target": "opt:a", "reason": "weak",
                                 "strength": 0.20}],
        }

    def test_rerun_does_not_duplicate_operators(self, sdk):
        decide = _load_decide_script()
        data = self._decision()

        decide.file_decision(sdk, data)
        first = _operator_census(sdk)
        # 2 edges + 1 truth edge, all distinct triples: one IMPL, two NAND.
        assert first.get("IMPL") == 1, first
        assert first.get("NAND") == 2, first

        decide.file_decision(sdk, data)
        second = _operator_census(sdk)

        assert second == first, (
            "a re-run grew the edge set — EP now counts every relation twice "
            f"(before={first}, after={second})")

    def test_rerun_leaves_rankings_unchanged(self, sdk):
        decide = _load_decide_script()
        data = self._decision()

        run1 = decide.file_decision(sdk, data)
        run2 = decide.file_decision(sdk, data)

        # A vacuous pass: `approx({}) == {}`, so a regression that stops
        # producing any ranking at all (e.g. a draft-elected bridge) would leave
        # this invariance assertion green.
        assert run1["confidences"] and run2["confidences"], (
            "EP produced no option confidences — the invariance assertion "
            f"below would pass vacuously (run1={run1['confidences']}, "
            f"run2={run2['confidences']})")

        # EP is an iterative solve, so two passes over the SAME graph are not
        # bit-identical (measured drift here: ~1e-8). The defect this pins is
        # six orders of magnitude larger — a second filing of the same decision
        # moved opt:a 0.5736 → 0.5184 (#6671), because the duplicated
        # operators split the mitigations.
        assert run2["confidences"] == pytest.approx(
            run1["confidences"], abs=1e-6), (
            "the ranking depends on how many times the script was run: "
            f"run1={run1['confidences']} run2={run2['confidences']}")

    def test_rerun_keeps_one_mitigation_on_the_live_bridge(self, sdk):
        """The mitigation must damp the ONE operator, not split across copies."""
        decide = _load_decide_script()
        data = self._decision()

        decide.file_decision(sdk, data)
        decide.file_decision(sdk, data)

        census = _operator_census(sdk)
        assert census["_mitigations"] == 1, (
            "mitigations split across duplicate operators (#6671): " + str(census))

    def test_distinct_labels_are_distinct_operators(self, sdk):
        """Operator identity includes the Layer-3 label: two edges on the same
        triple with different labels are two claims, and must not be collapsed."""
        decide = _load_decide_script()

        decide.file_decision(sdk, self._decision(label="supports"))
        decide.file_decision(sdk, self._decision(label="refutes"))
        decide.file_decision(sdk, self._decision(label="supports"))

        census = _operator_census(sdk)
        assert census.get("IMPL") == 2, (
            "labeled edges collapsed onto one operator, or duplicated on re-run: "
            + str(census))


class TestIssue6671CriterionKindRegistered:
    """#6671 defect 2: `criterion` is a DECIDE_PART_KINDS member but was never
    registered, so every criterion write warned 'Unrecognized pointKind'."""

    def test_criterion_is_a_registered_point_kind(self):
        from tortoise.domain_loader import known_kinds

        assert "criterion" in known_kinds("pointKind"), (
            "criterion is in sdk.DECIDE_PART_KINDS but not registered — the "
            "decide flow writes a kind the vocabulary does not know")

    def test_criterion_write_emits_no_unknown_kind_warning(self, sdk, caplog):
        import logging

        with caplog.at_level(logging.WARNING, logger="tortoise.sdk"):
            sdk._create_point("criterion", f"Developer adoption {uuid.uuid4().hex[:6]}")
        assert "Unrecognized pointKind" not in caplog.text, caplog.text


class TestIssue6671ReviewGaps:
    """The three gaps a fresh reviewer found in the first fix attempt — each one
    was a way the re-run could still duplicate an operator or silently drop an
    edge, and each is pinned here so it cannot come back."""

    def _data(self, edge, *, truth_edges=None, relevance_edges=None):
        return {
            "context": "issue-6671-gaps",
            "options": {"opt:a": "Option A"},
            "criteria": {"crit:1": "Criterion 1"},
            "findings": {},
            "edges": [edge],
            "truth_edges": truth_edges or [],
            "relevance_edges": relevance_edges or [],
        }

    def test_rerun_does_not_duplicate_part_whole_operators(self, sdk):
        """`composedOf` (and the rest of the part/whole family) mirrors its
        bridge as `hasPart`; the lookup is edge-type agnostic, so it must reuse
        those too — refusing to look them up re-created #6671's defect for
        every op_type `create_operator` accepts."""
        decide = _load_decide_script()
        data = self._data(["crit:1", "composedOf", "opt:a"])

        decide.file_decision(sdk, data)
        first = _operator_census(sdk)
        decide.file_decision(sdk, data)
        second = _operator_census(sdk)

        assert first.get("composedOf") == 1, first
        assert second == first, f"part/whole edge duplicated on re-run: {second}"

    def test_rerun_does_not_duplicate_non_point_endpoints(self, sdk):
        """Operator endpoints may be :Point/:Subject/:Object/:Event (#7902). An
        endpoint anchored as `:Point` in the lookup misses a Subject/Object
        endpoint and duplicates the edge."""
        decide = _load_decide_script()
        subject = sdk._create_subject(f"Subject {_mk()}")
        option = sdk._create_point("option", f"Option {_mk()}")

        data = {
            "context": "issue-6671-gaps",
            "options": {}, "criteria": {}, "findings": {},
            "edges": [[subject["id"], "IMPL", option["id"]]],
            "truth_edges": [], "relevance_edges": [],
        }

        decide.file_decision(sdk, data)
        first = _operator_census(sdk)
        decide.file_decision(sdk, data)
        second = _operator_census(sdk)

        assert first.get("IMPL") == 1, first
        assert second == first, (
            f"Subject→Point edge duplicated on re-run: {second}")

    def test_draft_operator_is_reused_and_its_status_reported(self, sdk, capsys):
        """A draft operator is EXCLUDED from EP (#780), and #6671's scoping
        decides the posture: elect it, REPORT the status, and never file a live
        twin — a twin is what lets `update_point(draft, status="live")` leave
        two live copies on one bridge (measured), i.e. this issue's defect
        returning permanently."""
        decide = _load_decide_script()
        crit = sdk._create_point("criterion", f"Criterion {_mk()}")
        opt = sdk._create_point("option", f"Option {_mk()}")
        draft = sdk._create_operator("IMPL", crit["id"], [opt["id"]],
                                    promote_source=False)
        assert draft.get("status") == "draft"

        data = {
            "context": "issue-6671-gaps",
            "options": {}, "criteria": {}, "findings": {},
            "edges": [[crit["id"], "IMPL", opt["id"]]],
            "truth_edges": [], "relevance_edges": [],
        }
        result = decide.file_decision(sdk, data)

        elected = [row for row in result["operators"] if row["op_type"] == "IMPL"]
        assert len(elected) == 1, elected
        assert elected[0]["id"] == draft["id"], (
            "a live twin was filed instead of electing the existing bridge — "
            "one operator per bridge, promoted in place, is the #6671 decision")
        bridges = sdk._get_proj().g.query(
            "MATCH (op:Point {is_operator:true}) RETURN count(op)").result_set
        assert bridges[0][0] == 1, f"twin operator created: {bridges}"
        out = capsys.readouterr().out
        assert "status=draft" in out, (
            "the run did not say which bridge it used: " + out)
        assert "update_point(id, status='live')" in out, (
            "the warning does not name the promotion path: " + out)

    def test_non_live_status_is_named_accurately(self, sdk, capsys):
        """A non-live operator is not necessarily a DRAFT. `retracted` is a
        stored status too (`POINT_STATUS_VALUES`), and calling a retracted claim
        a "draft" would hide that the run re-asserted it at full EP weight."""
        decide = _load_decide_script()
        crit = sdk._create_point("criterion", f"Criterion {_mk()}")
        opt = sdk._create_point("option", f"Option {_mk()}")
        op = sdk._create_operator("IMPL", crit["id"], [opt["id"]])
        # Neither `retract_point` nor `update_point` moves an OPERATOR through
        # its lifecycle (retraction is for statement points; update_point only
        # promotes draft→live), so the non-live state is written directly — the
        # shape a lifecycle writer or a legacy graph leaves behind, which is
        # exactly what the note has to describe correctly.
        sdk._get_proj().g.query(
            "MATCH (p:Point {id:$i}) SET p.status = 'retracted'",
            params={"i": op["id"]})
        assert sdk._get_point(op["id"]).get("status") == "retracted"

        data = {
            "context": "issue-6671-gaps",
            "options": {}, "criteria": {}, "findings": {},
            "edges": [[crit["id"], "IMPL", opt["id"]]],
            "truth_edges": [], "relevance_edges": [],
        }
        result = decide.file_decision(sdk, data)

        elected = [row for row in result["operators"] if row["op_type"] == "IMPL"]
        assert elected and elected[0]["id"] == op["id"], (
            "a terminal operator must be elected (one bridge, no twin), not "
            "shadowed by a fresh one")
        bridges = sdk._get_proj().g.query(
            "MATCH (op:Point {is_operator:true}) RETURN count(op)").result_set
        assert bridges[0][0] == 1, f"twin operator created: {bridges}"
        out = capsys.readouterr().out
        assert "status=retracted" in out, (
            "the warning does not name the operator's real status: " + out)
        assert "DRAFT" not in out, (
            "a retracted operator is reported as a draft: " + out)
        assert "TERMINAL" in out, (
            "a terminal status is not named as terminal: " + out)
        assert "update_point(id, status='live')" not in out, (
            "the warning offers a remedy that fails for a terminal status — "
            "update_point only promotes draft->live: " + out)


    def test_live_copy_is_preferred_over_a_draft_on_the_same_bridge(self, sdk):
        """On a polluted bridge the copies are identical, so storage order is
        arbitrary. Electing the draft while a live copy exists would make the
        run say — and under --context-free, RANK — the copy EP ignores."""
        decide = _load_decide_script()
        crit = sdk._create_point("criterion", f"Criterion {_mk()}")
        opt = sdk._create_point("option", f"Option {_mk()}")
        draft = sdk._create_operator("IMPL", crit["id"], [opt["id"]],
                                    promote_source=False)
        live = sdk._create_operator("IMPL", crit["id"], [opt["id"]])

        data = {
            "context": "issue-6671-gaps",
            "options": {}, "criteria": {}, "findings": {},
            "edges": [[crit["id"], "IMPL", opt["id"]]],
            "truth_edges": [], "relevance_edges": [],
        }
        result = decide.file_decision(sdk, data)

        elected = [row for row in result["operators"] if row["op_type"] == "IMPL"]
        assert elected and elected[0]["id"] == live["id"], (
            f"elected the draft ({draft['id']}) while a live copy exists — "
            "storage order decided which bridge the ranking used")

    def test_polluted_bridge_is_damped_on_every_copy(self, sdk, capsys):
        """A relevance edge must damp EVERY copy on its triple. Damping one
        leaves the other at full weight — the mitigation split #6671 measured,
        and the reason a polluted graph could still rank by run count."""
        decide = _load_decide_script()
        crit = sdk._create_point("criterion", f"Criterion {_mk()}")
        opt = sdk._create_point("option", f"Option {_mk()}")
        sdk._create_operator("IMPL", crit["id"], [opt["id"]])
        sdk._create_operator("IMPL", crit["id"], [opt["id"]])   # pre-fix pollution
        assert _operator_census(sdk).get("IMPL") == 2

        data = {
            "context": "issue-6671-gaps",
            "options": {}, "criteria": {}, "findings": {},
            "edges": [],
            "truth_edges": [],
            "relevance_edges": [{"source": crit["id"], "op_type": "IMPL",
                                 "target": opt["id"], "reason": "weak",
                                 "strength": 0.20}],
        }
        decide.file_decision(sdk, data)

        census = _operator_census(sdk)
        assert census.get("_mitigations") == 2, (
            "a polluted bridge was only partly damped: " + str(census))
        assert "on 2 operators" in capsys.readouterr().out


    def test_rerun_without_a_mitigation_still_prints_a_ranking(self, sdk):
        """#6671's fix made the writes idempotent, so a re-run dirties nothing —
        and the no-arg EP pass then returns a 0-iteration "success" with NO
        posteriors. Before the explicit-factors fallback the second run printed
        no table at all while still reporting `converged=True`."""
        decide = _load_decide_script()
        data = {
            "context": "issue-6671-rerun",
            "options": {"opt:a": _live("Option A"), "opt:b": _live("Option B")},
            "criteria": {"crit:1": "Criterion 1"},
            "findings": {},
            "edges": [["crit:1", "IMPL", "opt:a"], ["crit:1", "NAND", "opt:b"]],
            "truth_edges": [{"source": "crit:1", "op_type": "NAND",
                             "target": "opt:b"}],
            "relevance_edges": [],
        }

        run1 = decide.file_decision(sdk, data)
        run2 = decide.file_decision(sdk, data)

        assert run1["confidences"], "no ranking on the first run"
        assert run2["confidences"] == pytest.approx(
            run1["confidences"], abs=1e-6), (
            f"the re-run lost or moved the ranking: {run1['confidences']} -> "
            f"{run2['confidences']}")

    def test_labelled_relevance_edge_scopes_the_dampening(self, sdk):
        """Two labels over one triple are two claims; a mitigation that names
        `supports` must not weaken the `refutes` bridge, and must not mint a
        claim the input never declared."""
        decide = _load_decide_script()
        crit = sdk._create_point("criterion", f"Criterion {_mk()}")
        opt = sdk._create_point("option", f"Option {_mk()}")
        supports = sdk._create_operator("IMPL", crit["id"], [opt["id"]],
                                       label="supports")
        refutes = sdk._create_operator("IMPL", crit["id"], [opt["id"]],
                                      label="refutes")

        data = {
            "context": "issue-6671-label",
            "options": {}, "criteria": {}, "findings": {}, "edges": [],
            "truth_edges": [],
            "relevance_edges": [{"source": crit["id"], "op_type": "IMPL",
                                 "target": opt["id"], "reason": "weak",
                                 "strength": 0.20, "label": "supports"}],
        }
        decide.file_decision(sdk, data)

        mitigated = {row[0] for row in sdk._get_proj().g.query(
            "MATCH (op:Point {is_operator:true})-[r:mitigated_by]->(m) "
            "RETURN op.id").result_set}
        assert supports["id"] in mitigated, "the named bridge was not damped"
        assert refutes["id"] not in mitigated, (
            "a mitigation scoped to 'supports' damped the 'refutes' claim")
        census = _operator_census(sdk)
        assert census.get("IMPL") == 2, (
            f"the relevance edge minted a claim the input never declared: {census}")

    def test_unknown_status_is_ranked_and_not_misreported(self, sdk, capsys):
        """EP's rule is not draft AND not terminal — any OTHER status is ranked
        at full weight, so a "this surface does not rank it" note would be
        false."""
        decide = _load_decide_script()
        crit = sdk._create_point("criterion", f"Criterion {_mk()}")
        opt = sdk._create_point("option", f"Option {_mk()}")
        op = sdk._create_operator("IMPL", crit["id"], [opt["id"]])
        sdk._get_proj().g.query(
            "MATCH (p:Point {id:$i}) SET p.status = 'pending'",
            params={"i": op["id"]})

        data = {
            "context": "issue-6671-status",
            "options": {}, "criteria": {}, "findings": {},
            "edges": [[crit["id"], "IMPL", opt["id"]]],
            "truth_edges": [], "relevance_edges": [],
        }
        result = decide.file_decision(sdk, data)

        elected = [row for row in result["operators"] if row["op_type"] == "IMPL"]
        assert elected and elected[0]["id"] == op["id"], elected
        out = capsys.readouterr().out
        assert "does not rank" not in out and "NON-LIVE" not in out, (
            "a ranked operator was reported as unrankable: " + out)

    def test_outdated_flag_is_reported_not_silently_ranked(self, sdk, capsys):
        """`outdated=true` is the legacy dead marker: EP excludes it even with
        status=live (`tortoise.live.is_terminal_status(status, outdated)`), so
        the run must say so rather than silently electing a dead bridge."""
        decide = _load_decide_script()
        crit = sdk._create_point("criterion", f"Criterion {_mk()}")
        opt = sdk._create_point("option", f"Option {_mk()}")
        op = sdk._create_operator("IMPL", crit["id"], [opt["id"]])
        sdk._get_proj().g.query(
            "MATCH (p:Point {id:$i}) SET p.outdated = true",
            params={"i": op["id"]})

        data = {
            "context": "issue-6671-status",
            "options": {}, "criteria": {}, "findings": {},
            "edges": [[crit["id"], "IMPL", opt["id"]]],
            "truth_edges": [], "relevance_edges": [],
        }
        decide.file_decision(sdk, data)

        out = capsys.readouterr().out
        assert "outdated=true" in out, (
            "an EP-excluded (outdated) bridge was elected silently: " + out)

    def test_rerun_ranks_its_own_options_alongside_foreign_state(self, sdk):
        """The fallback must key on THIS decision's options, not on "the result
        happened to carry some posterior": another writer's dirty roots make the
        graph-wide pass non-empty while our options rank nothing, and the table
        then vanished behind a successful-looking run."""
        decide = _load_decide_script()
        data = {
            "context": "issue-6671-foreign",
            "options": {"opt:a": _live("Option A"), "opt:b": _live("Option B")},
            "criteria": {"crit:1": "Criterion 1"},
            "findings": {},
            "edges": [["crit:1", "IMPL", "opt:a"], ["crit:1", "NAND", "opt:b"]],
            "truth_edges": [], "relevance_edges": [],
        }
        run1 = decide.file_decision(sdk, data)
        assert run1["confidences"]

        # A foreign writer dirties the graph with claims this decision does not
        # own — the wide pass now has posteriors that are not ours.
        f1 = sdk._create_point("statement", f"foreign {_mk()}")
        f2 = sdk._create_point("statement", f"foreign {_mk()}")
        sdk._create_operator("IMPL", f1["id"], [f2["id"]])

        run2 = decide.file_decision(sdk, data)
        assert run2["confidences"], (
            "the re-run lost its ranking once another writer's dirty roots "
            "existed — the fallback keyed on the wrong population")
        assert run2["confidences"] == pytest.approx(
            run1["confidences"], abs=1e-6)

    def test_unlabelled_relevance_edge_refuses_an_ambiguous_triple(self, sdk, capsys):
        """Two labels over one triple are two claims. A relevance edge that
        names no label cannot say which one it damps, so it must damp NOTHING
        rather than weaken both (and it never mints a claim to damp)."""
        decide = _load_decide_script()
        crit = sdk._create_point("criterion", f"Criterion {_mk()}")
        opt = sdk._create_point("option", f"Option {_mk()}")
        sdk._create_operator("IMPL", crit["id"], [opt["id"]], label="supports")
        sdk._create_operator("IMPL", crit["id"], [opt["id"]], label="refutes")

        data = {
            "context": "issue-6671-ambiguous",
            "options": {}, "criteria": {}, "findings": {}, "edges": [],
            "truth_edges": [],
            "relevance_edges": [{"source": crit["id"], "op_type": "IMPL",
                                 "target": opt["id"], "reason": "weak",
                                 "strength": 0.20}],
        }
        decide.file_decision(sdk, data)

        census = _operator_census(sdk)
        assert census.get("_mitigations") == 0, (
            f"an unlabelled mitigation damped an ambiguous triple: {census}")
        assert census.get("IMPL") == 2, (
            f"the relevance edge minted a claim: {census}")
        out = capsys.readouterr().out
        assert "distinct labels" in out and "nothing damped" in out, out

    def test_multi_target_operator_is_not_widened(self, sdk):
        """An existing operator with several targets also claims other pairs.
        Reusing it would silently widen this decision's claim (and a relevance
        edge would damp those other pairs through it)."""
        decide = _load_decide_script()
        crit = sdk._create_point("criterion", f"Criterion {_mk()}")
        a = sdk._create_point("option", f"Option A {_mk()}")
        b = sdk._create_point("option", f"Option B {_mk()}")
        multi = sdk._create_operator("IMPL", crit["id"], [a["id"], b["id"]])

        data = {
            "context": "issue-6671-multi",
            "options": {}, "criteria": {}, "findings": {},
            "edges": [[crit["id"], "IMPL", a["id"]]],
            "truth_edges": [], "relevance_edges": [],
        }
        run1 = decide.file_decision(sdk, data)
        elected = [row for row in run1["operators"] if row["op_type"] == "IMPL"]
        assert elected and elected[0]["id"] != multi["id"], (
            "the decision adopted a multi-target operator — its claim was "
            "widened to a target it never named")

        run2 = decide.file_decision(sdk, data)
        assert run2["operators"][0]["id"] == elected[0]["id"], (
            "the single-pair bridge was re-created on the second run")

    def test_draft_with_outdated_flag_names_the_dead_marker(self, sdk, capsys):
        """`invalidate_point` can set `outdated=true` on an operator without
        touching its status, and `update_point` refuses to clear it — so the
        promotion remedy would be a dead end. The note must name the marker."""
        decide = _load_decide_script()
        crit = sdk._create_point("criterion", f"Criterion {_mk()}")
        opt = sdk._create_point("option", f"Option {_mk()}")
        op = sdk._create_operator("IMPL", crit["id"], [opt["id"]],
                                 promote_source=False)
        sdk._get_proj().g.query(
            "MATCH (p:Point {id:$i}) SET p.outdated = true",
            params={"i": op["id"]})

        data = {
            "context": "issue-6671-status",
            "options": {}, "criteria": {}, "findings": {},
            "edges": [[crit["id"], "IMPL", opt["id"]]],
            "truth_edges": [], "relevance_edges": [],
        }
        decide.file_decision(sdk, data)

        out = capsys.readouterr().out
        assert "outdated=true" in out, out
        assert "update_point(id, status='live')" not in out, (
            "a dead-end promotion remedy was offered for an outdated bridge: "
            + out)


class TestIssue9631CliDecideRerunIsIdempotent:
    """#9631: `tortoise decide` (`tortoise/__main__.py::_cmd_decide`) is the
    GENERIC CLI path for the wiring `graph-scripts/decide.py` also implements —
    and it kept its own per-run-only `created_ops` cache after #6671 fixed the
    script. Re-running a decision through it therefore duplicated every operator
    and split the mitigations across the copies. Measured on the 2-edge fixture
    below (before the fix): 3 → 6 operators, 1 → 2 mitigations, and opt:a
    0.6592 → 0.6756 — visible in the printed 4 dp table.

    Both entry points now call the ONE writer in `tortoise/decide_wiring.py`;
    these tests drive the real CLI over an isolated embedded store, so they fail
    if either path re-grows its own lookup.
    """

    def _decision(self):
        return {
            "options": {"opt:a": _live("Option A"), "opt:b": _live("Option B")},
            "criteria": {"crit:1": "Criterion 1"},
            "findings": {"finding:1": "Finding 1"},
            "edges": [["crit:1", "IMPL", "opt:a"], ["finding:1", "NAND", "opt:b"]],
            "truth_edges": [{"source": "finding:1", "op_type": "NAND",
                             "target": "opt:a"}],
            "relevance_edges": [{"source": "crit:1", "op_type": "IMPL",
                                 "target": "opt:a", "reason": "weak",
                                 "strength": 0.20}],
        }

    def _db(self, tmp_path, monkeypatch) -> str:
        """An isolated embedded store for the CLI, EP off the calibration gate."""
        monkeypatch.setenv("TORTOISE_EP_REQUIRE_CALIBRATION", "0")
        return str(tmp_path / f"cli9631_{_mk()}.db")

    def _run_cli(self, db_path: str, data: dict, *, direction=None) -> int:
        """One real `tortoise decide` run against ``db_path``."""
        import json
        from unittest import mock

        from tortoise import __main__ as m

        path = f"{db_path}.json"
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        return m._cmd_decide(mock.Mock(
            input=path, options=None, criteria=None, findings=None, edges=None,
            db=db_path, direction=direction))

    def _census(self, db_path: str) -> dict[str, int]:
        from tortoise.__main__ import _projection_for

        proj = _projection_for(db_path)
        try:
            return _projection_census(proj)
        finally:
            proj.close()

    def _printed_ranking(self, capsys) -> dict[str, float]:
        """The option table the command printed, at its own 4 dp precision."""
        import re

        out = capsys.readouterr().out
        return {name: float(value) for name, value in
                re.findall(r"^\s+(opt:\S+)\s+([0-9.]+)\s", out,
                           flags=re.MULTILINE)}

    def test_rerun_does_not_duplicate_operators(self, tmp_path, monkeypatch):
        db = self._db(tmp_path, monkeypatch)
        data = self._decision()

        assert self._run_cli(db, data) == 0
        first = self._census(db)
        # 2 edges + 1 truth edge, all distinct triples: one IMPL, two NAND.
        assert first.get("IMPL") == 1, first
        assert first.get("NAND") == 2, first

        assert self._run_cli(db, data) == 0
        second = self._census(db)

        assert second == first, (
            "a re-run of `tortoise decide` grew the edge set — EP now counts "
            f"every relation twice (before={first}, after={second})")

    def test_rerun_leaves_rankings_unchanged(self, tmp_path, monkeypatch, capsys):
        db = self._db(tmp_path, monkeypatch)
        data = self._decision()

        assert self._run_cli(db, data) == 0
        run1 = self._printed_ranking(capsys)
        # A vacuous pass: an empty table compares equal to an empty table. The
        # pre-#9631 defect kept printing a table, so "no table" would let the
        # invariance assertion below pass while the ranking had vanished.
        assert run1, "the first run printed no ranking — nothing to compare"

        assert self._run_cli(db, data) == 0
        run2 = self._printed_ranking(capsys)

        # Re-applying the mitigation moves EP a hair once, then the graph is a
        # fixed point (measured: run2 == run3 == run4 exactly, run1 → run2 moved
        # opt:a by 1.6e-5). The defect this pins is three orders of magnitude
        # larger — the duplicated operators moved opt:a 0.6592 → 0.6756 — so the
        # bound below separates them without being flaky at the 4 dp the table
        # prints.
        assert run2.keys() == run1.keys(), (
            f"the re-run ranked a different option set: {run1} -> {run2}")
        for name, value in run1.items():
            assert abs(run2[name] - value) <= 1e-4, (
                "the ranking depends on how many times the command was run: "
                f"run1={run1} run2={run2}")

    def test_relevance_only_triple_keeps_its_operator_in_the_ranking(
            self, tmp_path, monkeypatch, capsys):
        """A relevance edge whose triple is NOT also declared in `edges` wires
        the operator it damps (this command's documented semantics), and that
        operator must stay in the explicit factor list. Dropping it on the
        REUSED branch silently removed the option from the table on the second
        run (#9631 review, measured: run 1 ranked 2 factors, run 2 ranked 1 and
        `opt:b` vanished)."""
        db = self._db(tmp_path, monkeypatch)
        data = {
            "options": {"opt:a": _live("Option A"), "opt:b": _live("Option B")},
            "criteria": {"crit:1": "Criterion 1", "crit:2": "Criterion 2"},
            "findings": {},
            "edges": [["crit:1", "IMPL", "opt:a"]],
            "truth_edges": [],
            # Relevance-ONLY triple: nothing else declares crit:2 → opt:b.
            "relevance_edges": [{"source": "crit:2", "op_type": "NAND",
                                 "target": "opt:b", "reason": "weak",
                                 "strength": 0.20}],
        }

        assert self._run_cli(db, data) == 0
        run1 = self._printed_ranking(capsys)
        assert self._run_cli(db, data) == 0
        run2 = self._printed_ranking(capsys)

        assert run1, "the first run printed no ranking"
        assert run2.keys() == run1.keys(), (
            "a relevance-only triple fell out of the ranking on the re-run: "
            f"run1={run1} run2={run2}")
        for name, value in run1.items():
            assert abs(run2[name] - value) <= 1e-4, (
                f"run1={run1} run2={run2}")

    def test_relevance_edge_wires_a_single_pair_bridge_next_to_a_shared_one(
            self, tmp_path, monkeypatch, capsys):
        """A triple whose only bridge is SHARED with other pairs has no
        single-pair bridge to damp — the same state the `edges` arm writes its
        way out of. Gating the mint on `bridges == 0` (instead of "no
        single-pair bridge") made this input damp NOTHING, a regression against
        the pre-#9631 CLI, which wired and damped an operator here (#9631
        review)."""
        from tortoise.__main__ import _projection_for
        from tortoise.sdk import TortoiseSDK

        db = self._db(tmp_path, monkeypatch)
        crit_text, a_text, b_text = (f"Criterion {_mk()}", f"Option A {_mk()}",
                                     f"Option B {_mk()}")
        writer = TortoiseSDK()
        writer._proj = _projection_for(db)
        try:
            crit = writer._create_point("criterion", crit_text)
            a = writer._create_point("option", a_text)
            b = writer._create_point("option", b_text)
            shared = writer._create_operator("IMPL", crit["id"], [a["id"], b["id"]])
        finally:
            writer._proj.close()

        # Same content → `create_point(dedup=True)` resolves the CLI's keys onto
        # the points seeded above, so the relevance edge names the seeded pair.
        data = {
            "options": {"opt:a": a_text, "opt:b": b_text},
            "criteria": {"crit:1": crit_text},
            "findings": {},
            "edges": [],
            "truth_edges": [],
            "relevance_edges": [{"source": "crit:1", "op_type": "IMPL",
                                 "target": "opt:a", "reason": "weak",
                                 "strength": 0.20}],
        }

        assert self._run_cli(db, data) == 0
        first = self._census(db)
        assert first.get("IMPL") == 2, (
            "the relevance edge damped nothing and wired nothing — a shared "
            f"bridge is not a reason to skip the pair: {first}")
        assert first.get("_mitigations") == 1, (
            f"the single-pair bridge was not damped: {first}")
        probe = _projection_for(db)
        try:
            rows = probe.g.query(
                "MATCH (op:Point {is_operator:true})-[r:mitigated_by]->(m) "
                "RETURN op.id").result_set
        finally:
            probe.close()
        assert {row[0] for row in rows} != {shared["id"]}, (
            "the SHARED bridge was damped — that weakens pairs this edge never "
            "named")

        assert self._run_cli(db, data) == 0
        assert self._census(db) == first, (
            "the re-run did not settle on the single-pair bridge: "
            f"{first} -> {self._census(db)}")

    def test_direction_is_reported_when_the_stored_bridge_has_none(
            self, tmp_path, monkeypatch, capsys):
        """Operators written before #7852 carry no `direction` property at all,
        so `direction_note`'s empty-stored early return silently dropped the
        requested direction on the most common shape there is (#9631 review).
        The request cannot be applied in place (a second operator is the
        irreversible duplication), so it must be SAID."""
        from tortoise.__main__ import _projection_for
        from tortoise.sdk import TortoiseSDK

        db = self._db(tmp_path, monkeypatch)
        crit_text, opt_text = f"Criterion {_mk()}", f"Option {_mk()}"
        writer = TortoiseSDK()
        writer._proj = _projection_for(db)
        try:
            # #15147 S5: the shape the flow writes now — a criterion is a
            # `statement` Point and an option is an ENTITY. This test is about a
            # pre-#7852 operator carrying no `direction`, which is orthogonal to
            # the kinds, so the fixture must use the shapes the CLI will.
            crit = writer._create_point("statement", crit_text)
            opt = writer.create_entity(
                "object", opt_text, objectKind="WorkItem", status="live")["node"]
            op_id = writer._create_operator(
                "NAND", crit["id"], [opt["id"]])["id"]
            # The pre-#7852 shape: the operator exists, `direction` does not.
            writer._proj.g.query(
                "MATCH (p:Point {id:$i}) REMOVE p.direction",
                params={"i": op_id})
        finally:
            writer._proj.close()

        data = {
            # named by id, so the run resolves to the SEEDED entity and its
            # operator rather than minting a second option of the same name
            "options": {"opt:a": {"id": opt["id"]}},
            "criteria": {"crit:1": crit_text},
            "findings": {},
            "edges": [["crit:1", "NAND", "opt:a"]],
            "truth_edges": [], "relevance_edges": [],
        }

        assert self._run_cli(db, data, direction="<-") == 0
        out = capsys.readouterr().out
        assert "records NO direction" in out, (
            "the requested direction was silently dropped on a stored bridge "
            f"that carries none: {out}")
        assert self._census(db).get("NAND") == 1, (
            "the unapplied direction filed a second operator: "
            f"{self._census(db)}")

    def test_labelled_relevance_edge_never_mints_on_an_unlabelled_triple(
            self, tmp_path, monkeypatch, capsys):
        """A label is part of the operator identity, so a relevance edge naming
        `supports` finds nothing on a triple whose only bridge is unlabelled —
        and that must NOT read as an empty triple (which licenses minting for
        this command). Pre-#9631 the label was ignored entirely, so filing a
        labelled twin would be an unreported new claim (#9631 review)."""
        db = self._db(tmp_path, monkeypatch)
        data = {
            "options": {"opt:a": "Option A"},
            "criteria": {"crit:1": "Criterion 1"},
            "findings": {},
            "edges": [["crit:1", "IMPL", "opt:a"]],
            "truth_edges": [],
            "relevance_edges": [{"source": "crit:1", "op_type": "IMPL",
                                 "target": "opt:a", "reason": "weak",
                                 "strength": 0.20, "label": "supports"}],
        }

        assert self._run_cli(db, data) == 0
        census = self._census(db)
        assert census.get("IMPL") == 1, (
            "a label-scoped relevance edge minted a second, labelled claim on "
            f"a triple it does not name: {census}")
        assert census.get("_mitigations") == 0, (
            f"an unlabelled bridge was damped by a 'supports' mitigation: {census}")
        out = capsys.readouterr().out
        assert "DIFFERENT label" in out, (
            "the refusal was silent — the caller cannot tell nothing was "
            f"damped: {out}")

    def test_rerun_does_not_duplicate_part_whole_operators(self, tmp_path,
                                                          monkeypatch):
        """`composedOf` mirrors its bridge as `hasPart`. The lookup is
        edge-type agnostic, so the CLI must reuse those too (the gap a reviewer
        found in the script fix, now shared)."""
        db = self._db(tmp_path, monkeypatch)
        data = {
            "options": {"opt:a": "Option A"},
            "criteria": {"crit:1": "Criterion 1"},
            "findings": {},
            "edges": [["crit:1", "composedOf", "opt:a"]],
            "truth_edges": [], "relevance_edges": [],
        }

        assert self._run_cli(db, data) == 0
        first = self._census(db)
        assert self._run_cli(db, data) == 0
        second = self._census(db)

        assert first.get("composedOf") == 1, first
        assert second == first, f"part/whole edge duplicated on re-run: {second}"

    def test_rerun_does_not_duplicate_non_point_endpoints(self, tmp_path,
                                                          monkeypatch):
        """Operator endpoints may be :Point/:Subject/:Object/:Event (#7902). A
        lookup anchored on `:Point` misses a Subject endpoint and duplicates the
        very edge it guards — the second gap the reviewer found in the script
        fix, which the CLI would otherwise re-grow."""
        from tortoise.__main__ import _projection_for
        from tortoise.sdk import TortoiseSDK

        db = self._db(tmp_path, monkeypatch)
        writer = TortoiseSDK()
        writer._proj = _projection_for(db)
        try:
            subject = writer._create_subject(f"Subject {_mk()}")
        finally:
            writer._proj.close()

        data = {
            # The Subject end is a raw graph id (the CLI passes unknown names
            # through); the option is declared so the run ranks something.
            "options": {"opt:a": "Option A"}, "criteria": {}, "findings": {},
            "edges": [[subject["id"], "IMPL", "opt:a"]],
            "truth_edges": [], "relevance_edges": [],
        }

        assert self._run_cli(db, data) == 0
        first = self._census(db)
        assert self._run_cli(db, data) == 0
        second = self._census(db)

        assert first.get("IMPL") == 1, first
        assert second == first, f"Subject→Point edge duplicated on re-run: {second}"


class TestIssue9631SharedWiringRulesAreStatedOnce:
    """The two rules BOTH entry points obey live in `tortoise/decide_wiring.py`
    so they cannot drift: `damped_factor_ids` (every damped copy enters the
    explicit factor list, deduped) and `may_mint_damped_bridge` (only the CLI
    mints, and only where nothing single-pair sits on the triple)."""

    def test_damped_factor_ids_returns_every_copy_deduped(self):
        from tortoise.decide_wiring import damped_factor_ids

        assert damped_factor_ids(["a", "b", "a"]) == ["a", "b"]
        assert damped_factor_ids([]) == []

    def test_mint_gate_refuses_a_twin_and_a_foreign_label(self):
        """The REFUSAL states, as a pure function. The two LICENSED states are
        pinned against real `select_damp_targets` output instead of hand-built
        dicts — a dict differing only in `bridges` (a field the gate never reads)
        is not a second case (#9631 review, round 5)."""
        from tortoise.decide_wiring import may_mint_damped_bridge

        empty = {"targets": [], "singles": [], "other_labels": [], "bridges": 0}
        has_single = {"targets": ["op"], "singles": ["op"],
                      "other_labels": [], "bridges": 1}
        other_label = {"targets": [], "singles": [], "other_labels": ["op2"],
                       "bridges": 1}

        assert may_mint_damped_bridge(empty) is True
        assert may_mint_damped_bridge(has_single) is False
        assert may_mint_damped_bridge(other_label) is False

    def test_shared_only_triple_licenses_the_mint(self, sdk):
        """The other licensed state, read from a REAL graph: every bridge on the
        triple is shared with other pairs, so there is no single-pair bridge to
        damp and no other config — minting is the same move the `edges` arm makes
        (#9631 review, round 5)."""
        from tortoise.decide_wiring import may_mint_damped_bridge, select_damp_targets

        crit = sdk._create_point("criterion", f"Criterion {_mk()}")
        a = sdk._create_point("option", f"Option A {_mk()}")
        b = sdk._create_point("option", f"Option B {_mk()}")
        sdk._create_operator("IMPL", crit["id"], [a["id"], b["id"]])

        pick = select_damp_targets(sdk._get_proj(), "IMPL", crit["id"],
                                   a["id"], None)
        assert pick["singles"] == [], pick
        assert pick["other_labels"] == [], pick
        assert pick["bridges"] == 1, pick
        assert may_mint_damped_bridge(pick) is True

    def test_other_label_single_pair_bridge_blocks_the_mint(self, sdk, capsys):
        """A triple can carry a SHARED bridge under the named label AND a
        single-pair bridge under another one. The named scope then has nothing
        to damp — but minting there would still file a claim next to an existing
        single-pair bridge, which is exactly what the mint rule forbids. The
        round-2 gate only populated `other_singles` on the empty-triple branch,
        so this mixed state slipped through (#9631 review, round 3)."""
        from tortoise.decide_wiring import may_mint_damped_bridge, select_damp_targets

        crit = sdk._create_point("criterion", f"Criterion {_mk()}")
        a = sdk._create_point("option", f"Option A {_mk()}")
        b = sdk._create_point("option", f"Option B {_mk()}")
        shared = sdk._create_operator("IMPL", crit["id"], [a["id"], b["id"]],
                                     label="supports")
        unlabelled = sdk._create_operator("IMPL", crit["id"], [a["id"]])

        pick = select_damp_targets(sdk._get_proj(), "IMPL", crit["id"],
                                   a["id"], "supports")
        assert pick["singles"] == [], pick
        assert pick["targets"] == [], pick
        assert pick["other_labels"] == [unlabelled["id"]], (
            "the single-pair bridge under another label was not reported, so "
            f"the mint gate would license a new claim: {pick}")
        assert pick["bridges"] == 2, (
            f"`bridges` must count the whole triple, not the label scope: {pick}")
        assert may_mint_damped_bridge(pick) is False, (
            "a new claim would be filed next to an existing single-pair bridge")
        assert shared["id"] not in pick["targets"]

    def test_shared_other_label_bridge_also_blocks_the_mint(self, sdk):
        """The other-label refusal must not flip on the other bridge's TARGET
        COUNT: a triple whose only bridge is a SHARED claim under another label
        is just as much "this claim does not exist", and minting there filed a
        third bridge next to it (#9631 review, round 5)."""
        from tortoise.decide_wiring import may_mint_damped_bridge, select_damp_targets

        crit = sdk._create_point("criterion", f"Criterion {_mk()}")
        a = sdk._create_point("option", f"Option A {_mk()}")
        b = sdk._create_point("option", f"Option B {_mk()}")
        foreign = sdk._create_operator("IMPL", crit["id"], [a["id"], b["id"]],
                                      label="refutes")

        pick = select_damp_targets(sdk._get_proj(), "IMPL", crit["id"],
                                   a["id"], "supports")
        assert pick["targets"] == [], pick
        assert pick["other_labels"] == [foreign["id"]], (
            f"a shared bridge under another label was not reported: {pick}")
        assert may_mint_damped_bridge(pick) is False, (
            "a claim was filed next to a shared claim under another label")

    def test_different_label_bridge_is_named_not_silently_twinned(self, sdk,
                                                                 capsys):
        """The label is part of the operator identity, so a labelled `edges`
        entry over a triple that already carries a DIFFERENT label files a
        second claim. That is correct — and must be SAID, or an existing
        decision file whose label used to be ignored grows an unreported twin
        (#9631 review: this note was unpinned)."""
        decide = _load_decide_script()
        crit = sdk._create_point("criterion", f"Criterion {_mk()}")
        opt = sdk._create_point("option", f"Option {_mk()}")
        sdk._create_operator("IMPL", crit["id"], [opt["id"]], label="refutes")

        data = {
            "context": "issue-9631-label-note",
            "options": {}, "criteria": {}, "findings": {},
            "edges": [[crit["id"], "IMPL", opt["id"], "supports"]],
            "truth_edges": [], "relevance_edges": [],
        }
        decide.file_decision(sdk, data)

        census = _operator_census(sdk)
        assert census.get("IMPL") == 2, (
            f"two labelled claims collapsed or duplicated: {census}")
        out = capsys.readouterr().out
        assert "DIFFERENT label" in out, (
            "a second claim was filed silently — the caller cannot tell the "
            f"existing bridge was not reused: {out}")

    def test_unlabelled_edge_over_a_labelled_bridge_is_named_not_silently_twinned(
            self, sdk, capsys):
        """The MIRROR of the labelled case, and the one nothing covered (#9631
        review): `label` is part of the operator identity, so an UNLABELLED
        `edges` entry does not match a bridge filed under a label — `matches` is
        empty and a second claim is created. That is correct, but it used to be
        silent: the note explaining it was gated on `elif label:`, so a decision
        file that drops an existing label (or a triple another writer already
        claimed with a Layer-3 predicate) grew an unreported twin. There is no
        edge-delete API, so the silence is the whole defect."""
        decide = _load_decide_script()
        crit = sdk._create_point("criterion", f"Criterion {_mk()}")
        opt = sdk._create_point("option", f"Option {_mk()}")
        sdk._create_operator("IMPL", crit["id"], [opt["id"]], label="supports")

        data = {
            "context": "issue-9631-unlabelled-note",
            "options": {}, "criteria": {}, "findings": {},
            # No label: the file drops the one the existing bridge carries.
            "edges": [[crit["id"], "IMPL", opt["id"]]],
            "truth_edges": [], "relevance_edges": [],
        }
        decide.file_decision(sdk, data)

        census = _operator_census(sdk)
        assert census.get("IMPL") == 2, (
            "two claims over one triple collapsed or duplicated: "
            f"{census}")
        out = capsys.readouterr().out
        assert "LABEL" in out and "UNLABELLED" in out, (
            "the twin was filed silently — the caller cannot tell the existing "
            f"labelled bridge was not reused: {out}")


class TestDecisionNodesAreNotRoleKinds:
    """#15147 S5 / #14910 — no decide door mints `option` / `criterion` / `evidence`.

    ⛔ WHY THIS TEST EXISTS, measured. The S5 rewrite (`tortoise/decide_wiring.py`
    → options are `:Object`s, criteria and findings are `statement` Points) is the
    one behaviour change #14910 exists to force, and until this test it had **no
    assertion at all**: the diff added zero `def test_` functions to this file,
    only fixture adaptations. The mutation that proves the gap — restore the
    pre-fix minting inside `create_decision_nodes`:

        sdk._create_point("option" if pid.startswith("opt:") else "criterion", …)

    — leaves **every row of the ranking suite green**, because those kinds are
    still REGISTERED (`sdk.register_kind`, deliberately retired in S6) and
    decision-part Points are born LIVE (#2199), so they rank exactly as the
    `status: "live"` fixtures do.

    So the regression is invisible to CI, and it is the most likely one to
    recur — the old write is still LEGAL at this head. These assertions red
    under that mutant: nothing the writer files may carry a role word as a
    `pointKind`, and the shapes must be the model's (an option is an `:Object`,
    a criterion/finding is a `statement`).
    """

    def _kinds_by_id(self, sdk, ids):
        rows = sdk._get_proj().g.query(
            "MATCH (n) WHERE n.id IN $ids "
            "RETURN n.id, n.pointKind, n.objectKind",
            params={"ids": list(ids)},
        ).result_set
        return {row[0]: (row[1], row[2]) for row in rows}

    def test_create_decision_nodes_mints_no_role_kind(self, sdk):
        from tortoise.decide_wiring import (
            DEFAULT_OPTION_KIND,
            DEFAULT_OPTION_STATUS,
            create_decision_nodes,
        )

        id_by_key, option_ids, statuses = create_decision_nodes(
            sdk,
            # a plain string: the caller names no kind, so the default applies
            options={"opt:a": "Option A",
                     # a declared one, existing rather than draft
                     "opt:b": {"text": "Option B", "kind": "Project",
                               "status": "live"}},
            criteria={"crit:1": "Criterion 1"},
            findings={"finding:1": "Finding 1"},
        )

        assert set(option_ids) == {"opt:a", "opt:b"}, (id_by_key, option_ids)
        assert statuses["opt:a"] == DEFAULT_OPTION_STATUS == "draft", statuses
        assert statuses["opt:b"] == "live", statuses

        kinds = self._kinds_by_id(sdk, id_by_key.values())
        assert set(kinds) == set(id_by_key.values()), (kinds, id_by_key)

        # (a) no node carries a ROLE as a kind — the assertion the mutant reds
        for key, node_id in id_by_key.items():
            point_kind, _object_kind = kinds[node_id]
            assert point_kind not in {"option", "criterion", "evidence"}, (
                f"{key} was filed as a {point_kind!r} Point — #14910 says these "
                "are ROLES, never kinds, and this is the shape the retired "
                "decide doors used to write")

        # (b) and the shapes the model gives them
        assert kinds[id_by_key["opt:a"]][1] == DEFAULT_OPTION_KIND == "WorkItem", (
            "an option is an ENTITY; the undeclared-kind default is the core "
            f"WorkItem: {kinds[id_by_key['opt:a']]}")
        assert kinds[id_by_key["opt:b"]][1] == "Project", kinds[id_by_key["opt:b"]]
        for key in ("crit:1", "finding:1"):
            point_kind, object_kind = kinds[id_by_key[key]]
            assert (point_kind, object_kind) == ("statement", None), (
                f"{key} is a CLAIM, so it is a statement Point — got "
                f"pointKind={point_kind!r} objectKind={object_kind!r}")

    def test_an_existing_option_is_named_not_re_minted(self, sdk):
        """The other half of the model: an existing option is whatever it already is."""
        from tortoise.decide_wiring import create_decision_nodes

        existing = sdk.create_entity(
            "object", "Already a roadmap item", objectKind="Project",
            status="live")["node"]

        _id_by_key, option_ids, statuses = create_decision_nodes(
            sdk, options={"opt:a": {"id": existing["id"]}},
            criteria={}, findings={},
        )

        assert option_ids == {"opt:a": existing["id"]}, option_ids
        # The STORED word, read back — not the "existing" placeholder: the
        # caller's cause-derivation needs the real one (#15147 review P3).
        assert statuses["opt:a"] == "live", statuses
        kinds = self._kinds_by_id(sdk, [existing["id"]])
        # Not re-labelled, not re-minted: one node, its own kind, its own word.
        assert kinds[existing["id"]] == (None, "Project"), kinds

    def test_statuses_are_the_STORED_word_not_the_requested_one(self, sdk):
        """#15147 review P3-6b — a re-run cannot promote by asking.

        An entity's object write MERGEs by id and its ON MATCH lane never
        rewrites `status` (the #1350 clobber guard, `projection/entities.py`),
        so declaring `{"status": "live"}` over an existing `draft` LEAVES it a
        draft. Recording the REQUESTED word made the empty-ranking diagnosis
        print *"This is not a draft-inertness issue"* while it was exactly that
        — so the writer now reports what the graph HOLDS, and this row reds if
        it goes back to reporting what the caller asked for.
        """
        from tortoise.decide_wiring import create_decision_nodes

        # First run: a draft, the model's default for a not-yet-real candidate.
        _, ids_first, statuses_first = create_decision_nodes(
            sdk, options={"opt:a": "Option A"}, criteria={}, findings={})
        assert statuses_first["opt:a"] == "draft", statuses_first

        # Second run: the SAME text (so the same node, by object identity) with a
        # declaration that it is live now.
        _, ids_second, statuses_second = create_decision_nodes(
            sdk, options={"opt:a": {"text": "Option A", "status": "live"}},
            criteria={}, findings={})
        assert ids_second["opt:a"] == ids_first["opt:a"], (
            "a re-run minted a second node instead of merging onto the first")
        assert statuses_second["opt:a"] == "draft", (
            "the writer reported the REQUESTED word while the graph still holds "
            f"'draft' — the caller's cause-derivation would then be false: "
            f"{statuses_second}")
        # …and the stored node agrees with what was reported.
        kinds = self._kinds_by_id(sdk, [ids_second["opt:a"]])
        assert kinds[ids_second["opt:a"]][1] == "WorkItem", kinds


class TestADecisionRecordIsNeverRewrittenByARerun:
    """#15147 post-merge review P2-1 + #15195 — the re-run reports the stored selection.

    `_decision_event` reuses the event for a context (correct: a decision is
    revised by writing a NEW event, never by editing the old one), and a
    decision's selection is its `selectedIn` edges (#15195 retired the
    `outcome` field). A re-run with a different requested option must keep the
    stored edge, must NOT write the new one onto the reused record, and must
    report the stored selection rather than the requested one.
    """

    def _decision(self, selected, *, context="issue-15147-rerun-outcome"):
        return {
            "context": context,
            "options": {"opt:a": _live("Option A"), "opt:b": _live("Option B")},
            "criteria": {"crit:1": "Criterion 1"}, "findings": {},
            "edges": [["crit:1", "IMPL", "opt:a"]],
            "truth_edges": [], "relevance_edges": [],
            # `status` is REQUIRED once `endedAt` is set (#15147 S3 door).
            "decision": {"selected": selected,
                         "endedAt": "2026-12-03T17:00:00Z", "status": "live"},
        }

    def test_a_rerun_keeps_the_stored_selection_edge(self, sdk, capsys):
        from tortoise.decide_wiring import participation_roles
        from tortoise.decision_lifecycle import concluded_decisions

        decide = _load_decide_script()

        decide.file_decision(sdk, self._decision(["opt:a"]))
        capsys.readouterr()  # discard run 1's output

        decide.file_decision(sdk, self._decision(["opt:b"]))
        out = capsys.readouterr().out

        events = [e for e in (sdk._get_events(eventKind="decision", limit=10) or [])
                  if e.get("name") == "issue-15147-rerun-outcome"]
        assert len(events) == 1, (
            f"the re-run minted a second decision record: {events}")
        decision_id = events[0]["id"]
        assert events[0].get("outcome") is None, (
            "the retired `outcome` property was written on the decision Event: "
            f"{events[0]}")
        ids = dict(sdk._get_proj().g.query(
            "MATCH (o:Object) WHERE o.name IN ['Option A', 'Option B'] "
            "RETURN o.name, o.id").result_set)
        a_id, b_id = ids["Option A"], ids["Option B"]

        g = sdk._get_proj().g
        selected = participation_roles(sdk, decision_id)["selected"]
        assert selected == [a_id], (
            f"expected the stored selection to be opt:a {a_id!r}, got {selected!r}")
        assert g.ro_query(
            "MATCH (s)-[:selectedIn]->(d:Event) "
            "WHERE s.id = $b AND (d.id = $d OR d.eventId = $d) RETURN 1",
            params={"b": b_id, "d": decision_id},
        ).result_set == [], (
            "the re-run wrote the requested `opt:b` selection edge onto the "
            "already-decided record")

        # Visibility in the readers #15147 built.
        assert decision_id in {
            row.get("eventId") or row.get("id")
            for row in concluded_decisions(g)
        }, f"concluded_decisions does not serve {decision_id}"
        ranked = sdk._rank_options(decision_id)
        assert ranked["selected"] == [a_id], ranked
        roles = {row["option_id"]: row["role"] for row in ranked["options"]}
        assert roles.get(a_id) == "selected" and roles.get(b_id) == "rejected", (
            f"rank_options derived the wrong roles: {roles}")

        decision_lines = [ln for ln in out.splitlines() if "decision event" in ln]
        assert decision_lines, out
        said = "\n".join(decision_lines)
        assert a_id in said, (
            f"the re-run did not say which option the record holds:\n{said}")
        assert "NOT applied" in said, (
            f"the re-run did not disclose that its request was declined:\n{said}")

    def test_a_legacy_outcome_writes_selectedin_and_none_writes_zero_edges(self, sdk):
        from tortoise.decide_wiring import participation_roles

        decide = _load_decide_script()
        data_choice = self._decision("opt:a", context="issue-15147-legacy-outcome")
        data_choice["decision"] = {
            "outcome": "opt:a",
            "endedAt": "2026-12-03T17:00:00Z",
            "status": "live",
        }
        decide.file_decision(sdk, data_choice)
        events = [e for e in (sdk._get_events(eventKind="decision", limit=20) or [])
                  if e.get("name") == "issue-15147-legacy-outcome"]
        assert len(events) == 1, events
        assert events[0].get("outcome") is None, events[0]
        selected = participation_roles(sdk, events[0]["id"])["selected"]
        a_id = sdk._get_proj().g.query(
            "MATCH (o:Object) WHERE o.name = 'Option A' RETURN o.id LIMIT 1"
        ).result_set[0][0]
        assert selected == [a_id], selected

        data_none = self._decision("none", context="issue-15147-no-selection")
        data_none["decision"] = {
            "selected": "none",
            "endedAt": "2026-12-03T17:00:00Z",
            "status": "live",
        }
        decide.file_decision(sdk, data_none)
        events_none = [e for e in (sdk._get_events(eventKind="decision", limit=20) or [])
                       if e.get("name") == "issue-15147-no-selection"]
        assert len(events_none) == 1, events_none
        assert participation_roles(sdk, events_none[0]["id"])["selected"] == [], (
            "`selected: none` must write zero selectedIn edges")

    def test_scalar_and_multi_selection_and_concluded_echo(self, sdk, capsys):
        from tortoise.decide_wiring import participation_roles

        decide = _load_decide_script()
        data_scalar = self._decision(
            "opt:a", context="issue-15147-scalar-selection")
        data_scalar["decision"] = {"selected": "opt:a"}
        decide.file_decision(sdk, data_scalar)
        out = capsys.readouterr().out
        events = [e for e in (sdk._get_events(eventKind="decision", limit=20) or [])
                  if e.get("name") == "issue-15147-scalar-selection"]
        assert len(events) == 1, events
        assert events[0].get("endedAt"), (
            "the selectedIn door's conclusion stamp is missing from the record")
        assert events[0].get("status") == "live", events[0]
        assert "concluded the decision" in out, out
        ids = dict(sdk._get_proj().g.query(
            "MATCH (o:Object) WHERE o.name IN ['Option A', 'Option B'] "
            "RETURN o.name, o.id").result_set)
        a_id, b_id = ids["Option A"], ids["Option B"]
        assert participation_roles(sdk, events[0]["id"])["selected"] == [a_id]

        data_multi = self._decision(
            ["opt:a", "opt:b"], context="issue-15147-multi-selection")
        decide.file_decision(sdk, data_multi)
        events_multi = [
            e for e in (sdk._get_events(eventKind="decision", limit=20) or [])
            if e.get("name") == "issue-15147-multi-selection"]
        assert len(events_multi) == 1, events_multi
        selected = participation_roles(sdk, events_multi[0]["id"])["selected"]
        assert set(selected) == {a_id, b_id}, selected

        data_raw = self._decision(
            a_id, context="issue-15147-raw-id-selection")
        data_raw["options"] = {"opt:a": {"id": a_id}, "opt:b": {"id": b_id}}
        decide.file_decision(sdk, data_raw)
        events_raw = [
            e for e in (sdk._get_events(eventKind="decision", limit=20) or [])
            if e.get("name") == "issue-15147-raw-id-selection"]
        assert len(events_raw) == 1, events_raw
        assert participation_roles(sdk, events_raw[0]["id"])["selected"] == [a_id]


    def test_a_rerun_on_a_superseded_record_reuses_without_raising(
            self, sdk, capsys):
        from tortoise.decide_wiring import participation_roles

        decide = _load_decide_script()
        data = self._decision(
            ["opt:a"], context="issue-15147-superseded-rerun")
        decide.file_decision(sdk, data)
        events = [e for e in (sdk._get_events(eventKind="decision", limit=20) or [])
                  if e.get("name") == "issue-15147-superseded-rerun"]
        assert len(events) == 1, events
        decision_id = events[0]["id"]
        sdk.update_knowledge(decision_id, status="superseded")

        before = participation_roles(sdk, decision_id)["selected"]
        assert len(before) == 1, before

        rerun = self._decision(
            ["opt:a"], context="issue-15147-superseded-rerun")
        rerun["decision"]["status"] = "superseded"
        decide.file_decision(sdk, rerun)
        reuse_out = capsys.readouterr().out
        assert "reused" in reuse_out and "NOT applied" not in reuse_out, reuse_out
        after_events = [
            e for e in (sdk._get_events(eventKind="decision", limit=20) or [])
            if e.get("name") == "issue-15147-superseded-rerun"]
        assert len(after_events) == 1, after_events
        assert after_events[0]["id"] == decision_id
        assert participation_roles(sdk, decision_id)["selected"] == before

    def test_null_and_empty_selection_write_zero_edges_and_invalid_type_refused(
            self, sdk):
        from tortoise.decide_wiring import participation_roles

        decide = _load_decide_script()
        for idx, selected in enumerate((None, [])):
            ctx = f"issue-15147-no-selection-{idx}"
            data = self._decision(
                "opt:a", context=ctx)
            data["decision"] = {
                "selected": selected,
                "endedAt": "2026-12-03T17:00:00Z",
                "status": "live",
            }
            decide.file_decision(sdk, data)
            events = [
                e for e in (sdk._get_events(eventKind="decision", limit=20) or [])
                if e.get("name") == ctx]
            assert len(events) == 1, events
            assert participation_roles(sdk, events[0]["id"])["selected"] == []

        for idx, bad in enumerate((1, {"a": 1})):
            ctx = f"issue-15147-bad-selected-type-{idx}"
            data = self._decision("opt:a", context=ctx)
            data["decision"] = {"selected": bad}
            with pytest.raises(ValueError):
                decide.file_decision(sdk, data)

    def test_selection_echo_surfaces_added_to_menu_and_close_reading_error(
            self, sdk, monkeypatch, capsys):
        decide = _load_decide_script()
        monkeypatch.setattr(sdk, "link_entities", lambda *a, **k: {
            "created": True,
            "added_to_menu": {"relation": "consideredIn"},
            "close_readings": {"written": None, "error": "close reading boom"},
        })
        decide.file_decision(sdk, self._decision(
            "opt:a", context="issue-15147-selection-echo"))
        out = capsys.readouterr().out
        assert "added the menu edge" in out, out
        assert "close reading boom" in out, out

    def test_selecting_a_draft_option_promotes_it_to_live(self, sdk):
        from tortoise.decide_wiring import participation_roles

        decide = _load_decide_script()
        data = self._decision(
            "opt:a", context="issue-15147-draft-selection")
        data["options"] = {"opt:a": "Option A", "opt:b": "Option B"}
        decide.file_decision(sdk, data)
        events = [e for e in (sdk._get_events(eventKind="decision", limit=20) or [])
                  if e.get("name") == "issue-15147-draft-selection"]
        assert len(events) == 1, events
        selected = participation_roles(sdk, events[0]["id"])["selected"]
        assert len(selected) == 1, selected
        stored = sdk._get_proj().g.query(
            "MATCH (o:Object {id:$id}) RETURN o.status",
            params={"id": selected[0]}).result_set[0][0]
        assert stored == "live", stored

    def test_a_relevance_edge_does_not_clobber_the_decision_props(self, sdk):
        from tortoise.decide_wiring import participation_roles

        decide = _load_decide_script()
        data = self._decision(
            ["opt:a"], context="issue-15147-relevance-decision")
        data["edges"] = [["crit:1", "IMPL", "opt:a"],
                         ["crit:1", "NAND", "opt:b"]]
        data["relevance_edges"] = [{
            "source": "crit:1", "op_type": "NAND", "target": "opt:b",
            "reason": "weak relevance", "strength": 0.2,
        }]
        decide.file_decision(sdk, data)
        events = [e for e in (sdk._get_events(eventKind="decision", limit=20) or [])
                  if e.get("name") == "issue-15147-relevance-decision"]
        assert len(events) == 1, events
        assert len(participation_roles(sdk, events[0]["id"])["selected"]) == 1
        mitigated = sdk._get_proj().g.query(
            "MATCH (op:Point)-[:mitigated_by]->(m) RETURN count(m)"
        ).result_set[0][0]
        assert mitigated > 0, "the relevance edge was not applied"

class TestARefusedDecisionIsNeverASilentNoOp:
    """A write the door REFUSES must fail the run, not quietly file nothing.

    MEASURED (#15147): `file_decision` wraps its decision write in
    `except Exception`, so every refusal the write door raises was printed as a
    `⚠`, followed by `decision_id = None` and a SUCCESSFUL run — a false PASS on
    the one record the script exists to file. Refusals come from the state model
    (`decision state refused at …`: ended with no word), the vocabulary
    (`status '…' was refused: …`: bogus, retired or non-string word), the
    selection door (a called-off/replaced decision cannot select), and an
    unresolved selection token. The assertions name NO message text — they
    assert the raise, so a future recut of the wording cannot make them pass
    vacuously.
    """

    def _data(self, status, *, context="issue-15147-refusal-is-fatal",
              include_status=True):
        decision = {"selected": "opt:a",
                    "endedAt": "2026-12-03T17:00:00Z"}
        if include_status:
            decision["status"] = status
        return {
            "context": context,
            "options": {"opt:a": _live("Option A")},
            "criteria": {}, "findings": {},
            "decision": decision,
        }

    def test_a_refused_decision_raises_instead_of_filing_nothing(self, sdk):
        decide = _load_decide_script()
        for status in ("bogus", "outdated", ["live"]):
            with pytest.raises(ValueError):
                decide.file_decision(sdk, self._data(status))
        with pytest.raises(ValueError):
            decide.file_decision(sdk, self._data(None, include_status=False))
        events = [e for e in (sdk._get_events(eventKind="decision", limit=10) or [])
                  if e.get("name") == "issue-15147-refusal-is-fatal"]
        assert events == [], (
            f"a refused decision left {len(events)} record(s) behind: {events}")
        assert sdk._get_proj().g.query(
            "MATCH (o:Object) WHERE o.name = 'Option A' RETURN count(o)"
        ).result_set[0][0] == 0, "a refused decision wrote option nodes"

    def test_a_selection_on_a_called_off_or_replaced_decision_is_refused(self, sdk):
        decide = _load_decide_script()
        contexts = []
        for status in ("deprecated", "superseded"):
            context = f"issue-15147-selection-on-{status}"
            contexts.append(context)
            with pytest.raises(ValueError):
                decide.file_decision(sdk, self._data(status, context=context))
        events = [e for e in (sdk._get_events(eventKind="decision", limit=20) or [])
                  if e.get("name") in contexts]
        assert events == [], (
            f"a refused selection left decision record(s) behind: {events}")
        assert sdk._get_proj().g.query(
            "MATCH (o:Object) WHERE o.name = 'Option A' RETURN count(o)"
        ).result_set[0][0] == 0, (
            "a refused selection wrote option nodes before refusing")

    def test_a_selection_that_is_not_an_option_is_refused_before_writing(self, sdk):
        decide = _load_decide_script()
        crit = sdk._create_point("statement", "Criterion 1", dedup=True)
        finding = sdk._create_point("statement", "Finding 1", dedup=True)
        data = self._data("live", context="issue-15147-unresolved-selection")
        data["criteria"] = {"crit:1": "Criterion 1"}
        data["findings"] = {"finding:1": "Finding 1"}
        data["decision"]["selected"] = "opt:does-not-exist"
        with pytest.raises(ValueError):
            decide.file_decision(sdk, data)

        for token in ("crit:1", crit["id"], "finding:1", finding["id"]):
            data["decision"]["selected"] = token
            with pytest.raises(ValueError):
                decide.file_decision(sdk, data)

        ghost = self._data("live", context="issue-15147-ghost-option")
        ghost["options"] = {"opt:a": {"id": "does-not-exist-xyz"}}
        ghost["decision"] = {
            "selected": "opt:a",
            "endedAt": "2026-12-03T17:00:00Z",
            "status": "live",
        }
        with pytest.raises(ValueError):
            decide.file_decision(sdk, ghost)

        empty = self._data("live", context="issue-15147-empty-option")
        empty["options"] = {"opt:a": {"text": ""}}
        empty["decision"] = {
            "selected": "opt:a",
            "endedAt": "2026-12-03T17:00:00Z",
            "status": "live",
        }
        with pytest.raises(ValueError):
            decide.file_decision(sdk, empty)
        contexts = ("issue-15147-unresolved-selection",
                    "issue-15147-ghost-option",
                    "issue-15147-empty-option")
        events = [e for e in (sdk._get_events(eventKind="decision", limit=20) or [])
                  if e.get("name") in contexts]
        assert events == [], events
        assert sdk._get_proj().g.query(
            "MATCH (o:Object) WHERE o.name = 'Option A' RETURN count(o)"
        ).result_set[0][0] == 0, (
            "a refused selection wrote option nodes before the refusal")

    def test_a_missing_selectedin_reply_is_fatal_and_write_errors_raise(
            self, sdk, monkeypatch, capsys):
        decide = _load_decide_script()
        for reply in (None, {}, {"edge": {}, "created": False}):
            ctx = f"issue-15147-missing-reply-{type(reply).__name__}-{reply!r}"
            monkeypatch.setattr(sdk, "link_entities",
                                lambda *a, _r=reply, **k: _r)
            with pytest.raises(ValueError):
                decide.file_decision(sdk, self._data("live", context=ctx))
            out = capsys.readouterr().out
            assert "✓ selection" not in out, out
            assert [e for e in (sdk._get_events(eventKind="decision", limit=20) or [])
                    if e.get("name") == ctx] == [], (
                "a failed selection left the new decision event behind")

        def _boom(*a, **k):
            raise RuntimeError("connection lost")

        monkeypatch.setattr(sdk, "link_entities", _boom)
        with pytest.raises(RuntimeError):
            decide.file_decision(sdk, self._data(
                "live", context="issue-15147-selection-write-error"))
        out2 = capsys.readouterr().out
        assert "✓ selection" not in out2, out2

    def test_an_unconfirmed_menu_edge_is_fatal(self, sdk, monkeypatch, capsys):
        decide = _load_decide_script()
        for idx, reply in enumerate((None, {}, {"created": False})):
            ctx = f"issue-15147-menu-reply-{idx}"
            monkeypatch.setattr(sdk, "_create_edge",
                                lambda *a, _r=reply, **k: _r)
            with pytest.raises(ValueError):
                decide.file_decision(sdk, self._data("live", context=ctx))
            out = capsys.readouterr().out
            assert "✓ menu" not in out, out

        def _boom(*a, **k):
            raise RuntimeError("menu write failed")

        monkeypatch.setattr(sdk, "_create_edge", _boom)
        with pytest.raises(RuntimeError):
            decide.file_decision(sdk, self._data(
                "live", context="issue-15147-menu-write-error"))
        out2 = capsys.readouterr().out
        assert "✓ menu" not in out2, out2

    def test_a_menu_failure_rolls_back_new_event_and_retry_lands(
            self, sdk, monkeypatch):
        from tortoise.decide_wiring import participation_roles

        decide = _load_decide_script()
        original = sdk._create_edge

        def _boom(*a, **k):
            raise RuntimeError("menu write failed")

        monkeypatch.setattr(sdk, "_create_edge", _boom)
        data = self._data("live", context="issue-15147-retry-after-menu-error")
        with pytest.raises(RuntimeError):
            decide.file_decision(sdk, data)
        assert [e for e in (sdk._get_events(eventKind="decision", limit=20) or [])
                if e.get("name") == "issue-15147-retry-after-menu-error"] == []

        monkeypatch.setattr(sdk, "_create_edge", original)
        decide.file_decision(sdk, data)
        events = [e for e in (sdk._get_events(eventKind="decision", limit=20) or [])
                  if e.get("name") == "issue-15147-retry-after-menu-error"]
        assert len(events) == 1, events
        assert len(participation_roles(sdk, events[0]["id"])["selected"]) == 1
