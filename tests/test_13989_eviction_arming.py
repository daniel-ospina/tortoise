"""#13989 — what stands between the eviction seam and ARMING it (measured, pinned).

PR #15087 landed the policy and the seam and left the production default inert:
*"Arming it is `#13103`'s decision and must be measured first — not a lane's
call."* The measurement lives in `docs/evidence/13989-eviction-arming/` and on
`#13989`; these tests pin the four facts that measurement produced, so a later
change cannot quietly make one of them untrue while the verdict still stands.

Each test fails for a REASON that matters, and each carries that reason:

1. `shed_target_mb` — the unit bridge. A per-ORG budget cannot be handed to a
   per-GRAPH pass; the arithmetic has a refusal case (this graph cannot reach it)
   and that case is the production shape.
2. The HANDLE CONTRACT — `make_room(proj)` resolves nothing on a real projection
   (`FalkorProjection.query` is `(cypher, **params)`, the executor issues
   `(statement, params)`), while `make_room(proj.g)` works. This is the
   "#15087 P1-2" class again: fakes accept a signature the real object refuses.
3. A DEPLOYMENT THAT NEVER WROTE A LEDGER has no candidate pool, so arming today
   frees nothing. ⛔ `TORTOISE_READ_LEDGER` gates the WRITER and
   `TORTOISE_USAGE_SIGNAL` gates the sanctioned signal, but `read_ledger.fold()`
   reads whatever `ledger_path()` resolves — it does NOT consult `enabled()`. So
   the claim is about an ABSENT FILE, not about the flags: a box that holds a
   ledger file (self-hosted, or one that ran with the flag on) is NOT inert. See
   `test_a_default_deployment_ranks_NOTHING_so_arming_frees_nothing`, which drives
   both halves.
4. The tool's own arithmetic (its stages), so the verdict is executable in CI
   rather than reviewable only by eye.

⚠️ Three more pins here are GUARDS on the harness rather than facts about the
production graph, added after review: the tool issues **no `GRAPH.DELETE` without
`--execute`**, its protected set is **name-SHAPED** (`org_*`/`team_*`, not a list
of literals), and its non-vacuity arm reports **which gate** held a node
(`record-held` vs `unresolvable`) instead of a bare `0 removed`.

⚠️ And one guard on a write `--execute` does NOT cover: **opening the projection**.
`FalkorProjection.__init__` issues a health-probe `GRAPH.QUERY` (which CREATES a
missing graph) and schema DDL unless it is given the flag PAIR
(`skip_health_check=True, ensure_indexes=False`) — so "read-only" was true of the
tool's own statements and false of its constructor. Pinned on the REAL class
(round 5), not through the fake that cannot see it.

⚠️ What is NOT here: no threshold, no budget number, no production flag, and no
assertion that arming is safe. These are the blockers, not a green light.
"""
from __future__ import annotations

import json
import os
import tempfile

import pytest

from tests._freshness import fresh_iso
from tortoise.graph_storage import GraphStorageReading
from tortoise.projection_eviction import (
    ProjectionPolicyError,
    make_room,
    rank,
    shed_target_mb,
)
from tortoise.read_ledger import LedgerFold, StockRow

# ── 1. the unit bridge: per-ORG budget → per-GRAPH target ──────────────────


def test_the_graph_sheds_only_the_orgs_excess():
    """The graph's target is its own size MINUS the org's excess over the cap.

    ⛔ Not the cap itself, and not the hard stop: the gate's figure is a SUM
    across every graph of the org, so the amount THIS graph has to give up is the
    org's excess — never a target the graph is compared against on its own.
    """
    # org 68 MB against a 50 MB cap → 18 MB over; this graph is 23 MB of it.
    assert shed_target_mb(23.0, 68.0, 50.0) == pytest.approx(5.0)
    # A bigger graph in the same org absorbs the same excess and keeps more.
    assert shed_target_mb(60.0, 68.0, 50.0) == pytest.approx(42.0)


def test_a_graph_that_cannot_reach_the_target_alone_is_REFUSED():
    """⛔ THE PRODUCTION SHAPE (#13989: live graph + a retired graph's bytes).

    The org is 48 MB over a 20 MB cap and this graph holds only 23 MB. No amount
    of eviction on THIS graph reaches the cap, so the pass would delete
    everything the executor allows and still refuse — the cost of the policy with
    none of its benefit, on a write door. `None` is the refusal, and it is the
    measurement `#13989` carries (48 MB excess against a 23 MB graph).
    """
    assert shed_target_mb(23.0, 68.0, 20.0) is None
    # …and exactly at the boundary: an excess EQUAL to the graph also cannot
    # leave anything resident, so it is the same refusal.
    assert shed_target_mb(48.0, 68.0, 20.0) is None


def test_an_under_budget_org_sheds_nothing():
    """A caller that evicts here is evicting for a budget nobody exceeded."""
    assert shed_target_mb(23.0, 18.0, 20.0) == pytest.approx(23.0)


def test_an_unmeasured_graph_is_not_zero():
    """`None` in, `None` out — a 0.0 would invent the measurement."""
    assert shed_target_mb(None, 68.0, 20.0) is None


@pytest.mark.parametrize("graph,used,target", [
    (23.0, None, 20.0),
    (23.0, 68.0, None),
    (-1.0, 68.0, 20.0),
    (23.0, -68.0, 20.0),
    # ⛔ NON-FINITE IS REFUSED LIKE NEGATIVE (review round 14, P3). It used to pass
    # through: every comparison against a `nan` is False, so the function returned
    # `nan` — which is neither the `None` a caller must stop on nor a number it can
    # compare. `make_room` admits on `total_mb <= target_mb`, i.e. False against a
    # `nan` target, so the consequence was a pass sweeping to its bound and
    # reporting "still over target".
    (float("nan"), 68.0, 20.0),
    (float("inf"), 68.0, 20.0),
    (23.0, float("nan"), 20.0),
    (23.0, float("inf"), 20.0),
    (23.0, 68.0, float("nan")),
    (23.0, 68.0, float("inf")),
])
def test_bad_figures_raise_rather_than_guess(graph, used, target):
    with pytest.raises(ProjectionPolicyError):
        shed_target_mb(graph, used, target)


# ── 2. the handle contract, on a REAL projection ────────────────────────────


def _has_falkor() -> bool:
    try:
        from redislite.falkordb_client import FalkorDB  # noqa: F401
    except ImportError:
        return False
    return True


def _tmp(name: str) -> str:
    return os.path.join(tempfile.mkdtemp(prefix="tortoise_13989_"), name)


def _proj_with(nodes: int):
    from tortoise.projection import FalkorProjection

    proj = FalkorProjection(_tmp("handle.db"), graph_name="evict_handle")
    for i in range(nodes):
        proj.g.query(f"CREATE (:Point {{id:'k{i}', content:'x'}})")
    return proj


def _by_node_count(proj, per_node_mb: float):
    """A measure derived from the node COUNT.

    The embedded engine reports `GRAPH.MEMORY USAGE` as 0 MB, so the meter is
    injected (which `make_room` is designed for) — this test is about the HANDLE
    contract, not about the meter.
    """

    def measure() -> GraphStorageReading:
        # ⛔ COUNT THE DATA POPULATION, not every node. The residency marker
        # (#15546) is a `:Meta` node the pass itself may create, and a
        # whole-graph count made the byte target depend on whether the marker had
        # been written yet — the marker was declared mid-pass to close a real
        # read-side window, and this meter must not turn that fix into a failed
        # target. The pass under test moves `:Point` nodes.
        rows = proj.g.query("MATCH (n:Point) RETURN count(n)").result_set
        count = int(rows[0][0]) if rows else 0
        total = count * per_node_mb
        return GraphStorageReading(
            graph_name=proj.graph_name, total_mb=total, indices_mb=0.0,
            samples=1, repeats=1, readings_mb=(total,), min_mb=total,
            max_mb=total, spread_mb=0.0, measured_at=fresh_iso(),
            ok=True, error=None)

    return measure


def _fold(keys: list[str]) -> LedgerFold:
    folded = LedgerFold()
    for key in keys:
        # Every key NEVER read → exactly 0.0 heat → the policy's first choice.
        folded.rows[(None, "Point", key)] = StockRow(label="Point", key=key)
    return folded


@pytest.mark.skipif(not _has_falkor(), reason="redislite falkordb unavailable")
def test_a_PROJECTION_is_UNWRAPPED_so_the_natural_handle_evicts():
    """#15822: the handle contract is now FIXED at the seam, not pushed to callers.

    Before `#15822` the shape a caller would naturally pass — the projection
    itself — resolved NOTHING, because the executor's statements are written
    against a graph handle (`query(statement, params)`) while
    `FalkorProjection.query` is `(cypher, **params)`. `make_room` now unwraps
    `getattr(graph, 'g', graph)` itself, so passing a `FalkorProjection` is the
    SUPPORTED form and the pass really evicts. ⛔ The non-vacuity companion below
    (a client handle with no graph `query`) keeps the `unresolvable` diagnosis
    reachable, so this is a fixed seam rather than a disabled check.
    """
    proj = _proj_with(3)
    try:
        report = make_room(
            proj, target_mb=40.0, measure=_by_node_count(proj, 40.0),
            record_probe=lambda c: True, folded=_fold(["k0", "k1", "k2"]),
            batch=10, max_passes=3, dry_run=False)
        assert report.removed == 3, report.as_dict()
        assert report.ok is True, report.as_dict()
    finally:
        proj.close()


@pytest.mark.skipif(not _has_falkor(), reason="redislite falkordb unavailable")
def test_the_guarded_graph_handle_evicts_on_a_real_projection():
    """The same pass through `proj.g` works — so the seam is real, and the
    handle is what was wrong in the test above."""
    proj = _proj_with(3)
    try:
        report = make_room(
            proj.g, target_mb=40.0, measure=_by_node_count(proj, 40.0),
            record_probe=lambda c: True, folded=_fold(["k0", "k1", "k2"]),
            batch=10, max_passes=3, dry_run=False)
        assert report.removed == 3, report.as_dict()
        assert report.ok is True, report.as_dict()
        # `:Point` only: the projection also holds its own `:Meta` node.
        left = proj.g.query("MATCH (n:Point) RETURN count(n)").result_set
        assert int(left[0][0]) == 0
    finally:
        proj.close()


@pytest.mark.skipif(not _has_falkor(), reason="redislite falkordb unavailable")
def test_the_non_vacuity_arm_blames_the_RECORD_gate_when_the_row_is_gone():
    """⛔ THE ARM MUST REACH THE RECORD GATE, NOT STOP AT THE HANDLE.

    The arm asks *"is a node the record cannot serve actually HELD BACK?"*. Run on
    the `FalkorProjection` (which is what it did), the policy's resolver issues
    `query(statement, params)`, `FalkorProjection.query` is `(cypher, **params)`,
    the `TypeError` is swallowed and every candidate comes back UNRESOLVABLE — so
    the arm reported `0 node(s) removed` for the WRONG REASON and the report could
    not tell the two apart, because it recorded only `report.reason` (which blames
    the pass bound for every all-held outcome) and never `errors`.
    """
    tool = _tool()
    proj = _proj_with(3)
    try:
        record = tool.FakeRecord("o", "g")
        for key in ("k0", "k1", "k2"):
            record.put("Point", key)
        # ⛔ THE PROBE MUST HAVE ANSWERED (review round 3, P3-C). `record_probe`
        # converts ANY exception into `False`, so a `record_serve.read_node` that
        # raised for every candidate yields `cause == "record-held"` and this test
        # still passed — "the probe failed" masquerading as "the record held it".
        # So: a row the record HOLDS probes True, and the fake carries the read.
        present = type("Candidate", (), {"population": "Point", "key": "k1"})()
        record.statements.clear()
        assert tool.record_probe(record, "o", "g")(present) is True, (
            "a PRESENT row must probe True, or the False below is a probe "
            "failure rather than evidence about the gate")
        sql = " ".join(" ".join(s.split()) for s, _ in record.statements)
        assert "FROM public.point" in sql, record.statements
        assert "k1" in record.statements[-1][1], record.statements[-1]
        held = tool._non_vacuity(
            proj, record, _fold(["k0", "k1", "k2"]), org_id="o", graph_id="g",
            handle=proj.g, measure=_by_node_count(proj, 40.0))
        assert held["still_resident"] is True, held
        # ⛔ `held` is a COUNT of what the gate withheld, not the negation of
        # `still_resident`: it used to publish `"held": not still`, so this arm
        # reported `still_resident: true, held: false, removed: 0` at once and a
        # reader taking `held` at its word read the opposite of the measurement.
        assert held["held"] == 1, held
        assert held["removed"] == 0, held
        # THE CAUSE, not just the count: the record gate held it.
        assert held["cause"] == "record-held", held
        assert "the record cannot serve" in " ".join(held["errors"]), held
        assert "unresolvable" not in " ".join(held["errors"]), held
        # ⛔ AND THE SELECTION WAS THE DROPPED ROW'S KEY (review round 6, P2-1):
        # the policy chooses from `rank(folded)` alone, so a fold carrying MORE
        # than this key is how the executor came to select a node nobody had
        # dropped a row for. `presented` is measured off the fold itself and
        # `considered` is the policy's own count of it.
        assert held["presented"] == ["Point/k0"], held
        assert held["considered"] == 1, held
    finally:
        proj.close()


@pytest.mark.skipif(not _has_falkor(), reason="redislite falkordb unavailable")
def test_the_non_vacuity_arm_AFTER_a_REAL_sweep_blames_the_RECORD_gate():
    """⛔ THE REAL FLOW: the arm runs AFTER the sweep deleted `rank`'s HEAD.

    `stage_a_seam` arms the non-vacuity probe only when ``execute and gone`` —
    i.e. once the pass has already deleted the cold prefix of `rank(folded)`.
    Handing the executor the FULL fold there made `select(batch=1)` pick
    `rank(folded)[0]`, a node the SAME RUN had just deleted: the resolver returned
    None, the pass reported `unresolvable`, and the arm published
    `still_resident: true` with `cause: unresolvable` — the answer it exists to
    RULE OUT. `record-held` was reachable only from a hand-built PRE-sweep state
    (the test above), so every real `--execute` run reported the wrong answer.

    Here the sweep is the real `make_room` over the same fold, and the test first
    asserts that `rank`'s head is GONE — otherwise it pins nothing.
    """
    tool = _tool()
    proj = _proj_with(6)
    try:
        record = tool.FakeRecord("o", "g")
        keys = [f"k{i}" for i in range(6)]
        for key in keys:
            record.put("Point", key)
        folded = _fold(keys)
        measure = _by_node_count(proj, 40.0)
        # The pass `stage_a_seam` runs before it arms the probe: three coldest
        # keys leave (the fixture's `:Meta` node is counted by `measure` too, so
        # 7 nodes × 40 MB → a target of 160 MB leaves exactly 3).
        sweep = make_room(
            proj.g, target_mb=measure().total_mb - 40.0 * 3, measure=measure,
            record_probe=tool.record_probe(record, "o", "g"),
            folded=folded, tenant=None, batch=3, max_passes=1, dry_run=False)
        assert sweep.removed == 3, sweep.as_dict()
        head = rank(folded)[0]
        assert proj.g.query(
            "MATCH (n:Point) WHERE n.id = $k RETURN n LIMIT 1",
            {"k": head.key}).result_set == [], (
            f"the sweep must have deleted rank's HEAD ({head.key}), or this test "
            "does not reach the defect it pins")

        held = tool._non_vacuity(
            proj, record, folded, org_id="o", graph_id="g",
            handle=proj.g, measure=measure)
        # THE MEASUREMENT: the record gate, not the handle.
        assert held["cause"] == "record-held", held
        assert "unresolvable" not in " ".join(held["errors"]), held
        assert "the record cannot serve" in " ".join(held["errors"]), held
        # …on a key the sweep did NOT delete, presented as the only candidate.
        assert held["key"] != head.key, held
        assert held["presented"] == [f"Point/{held['key']}"], held
        assert held["considered"] == 1, held
        # The executor's own counts, and the boolean beside them: the gate
        # withheld exactly the one candidate it was given, and the node is still
        # there because the gate held it.
        assert held["held"] == 1, held
        assert held["removed"] == 0, held
        assert held["still_resident"] is True, held
    finally:
        proj.close()


@pytest.mark.skipif(not _has_falkor(), reason="redislite falkordb unavailable")
def test_a_CLIENT_handle_with_no_graph_query_is_UNRESOLVABLE():
    """The other side of the same distinction, so `cause` cannot be a constant.

    A `0 removed` from a handle that cannot answer `query(statement, params)` is
    NOT evidence about the record gate. Pinning both answers is what makes
    `cause` a measurement rather than a label. Since `#15822` unwraps a
    `FalkorProjection`, the unresolvable shape is now the CLIENT handle — the
    object below `select_graph`, which has no graph `query` at all.
    """
    tool = _tool()
    proj = _proj_with(3)
    try:
        record = tool.FakeRecord("o", "g")
        for key in ("k0", "k1", "k2"):
            record.put("Point", key)
        held = tool._non_vacuity(
            proj, record, _fold(["k0", "k1", "k2"]), org_id="o", graph_id="g",
            handle=proj.db, measure=_by_node_count(proj, 40.0))
        assert held["removed"] == 0, held
        assert held["cause"] == "unresolvable", held
        assert "unresolvable" in " ".join(held["errors"]), held
        # ⛔ THE TWO CAUSES NOW DISAGREE ON `held` TOO (review round 6, P3-A).
        # `held` used to be `still_resident` as an integer, so this leg published
        # `held: 1` about a node the pass never REACHED — indistinguishable, at
        # `held`, from the record gate's answer. It is now the executor's own
        # count out of the verdict line, and an unresolved id never reaches the
        # record gate at all.
        assert held["held"] == 0, held
        assert held["still_resident"] is True, held
    finally:
        proj.close()


# ── 3. a default deployment has no usage signal at all ─────────────────────


def test_a_default_deployment_ranks_NOTHING_so_arming_frees_nothing(
        monkeypatch, tmp_path):
    """⛔ BOTH signals are off by default, AND THAT IS NOT WHAT EMPTIES THE POOL.

    ⛔ THE FLAG GATES THE **WRITER**, NOT THE READER (review round 14, P2-2). This
    docstring used to say "the policy ranks from `read_ledger.fold`, whose WRITER
    only runs when `TORTOISE_READ_LEDGER` is set … so there is no candidate pool at
    all". `fold()` never consults `enabled()` — it reads whatever `ledger_path()`
    resolves, and only returns empty when the FILE does not exist
    (`tortoise/read_ledger.py:848`). Measured counter-example: with the flag unset
    and one stock line in the file, `fold()` returns the row and `rank()` returns a
    candidate. So the honest statement is narrower and it is the one blocker D
    actually rests on: **on a deployment where nothing ever wrote the ledger** —
    the flag off AND no file — the pool is empty, so arming frees nothing. A box
    that holds a ledger file (self-hosted, or one that ran with the flag on before
    it was turned off) is NOT inert, and that is the risk the evidence must state.

    ⛔ THE PREDICATES ARE READ, not assumed, and the fold comes from the REAL
    reader. An earlier cut of this test asserted `rank(LedgerFold()) == []`,
    which is a tautology: `rank` reads no flag, so it passes with both flags ON
    and pins nothing (`#13989` review, P1). The empty result is only evidence
    when the flag it depends on is measured to be off at the same moment.

    ⚠️ And the arm must be read for what it measures: `fold()` empty here is about
    the ABSENT FILE, and the flag assertion beside it is a separate fact. The
    counter-example is pinned below so neither half can be mistaken for the other.
    """
    from tortoise import read_ledger, usage_signal

    monkeypatch.delenv("TORTOISE_READ_LEDGER", raising=False)
    monkeypatch.delenv("TORTOISE_USAGE_SIGNAL", raising=False)
    # A path that certainly holds no ledger, so the reader's own default cannot
    # accidentally find one on this box and make the arm look instrumented.
    absent = tmp_path / "absent.jsonl"
    monkeypatch.setenv("TORTOISE_READ_LEDGER_PATH", str(absent))

    assert read_ledger.enabled() is False, "the ledger writer must be OFF by default"
    assert usage_signal.enabled() is False, "the sanctioned signal must be OFF by default"
    folded = read_ledger.fold()
    assert len(folded.rows) == 0, "no ledger FILE means no usage rows"
    assert rank(folded) == [], "and therefore no evictable candidate at all"

    # ⛔ THE COUNTER-EXAMPLE, so `flag off ⇒ empty` cannot be re-asserted: the SAME
    # flag-off state, with a file present, ranks a candidate. `enabled()` gates the
    # writer; `fold()` reads the file.
    present = tmp_path / "present.jsonl"
    present.write_text(
        '{"event": "stock", "label": "Point", "key": "p1", "tenant": null, '
        '"at": "2026-12-03T00:00:00Z"}\n')
    monkeypatch.setenv("TORTOISE_READ_LEDGER_PATH", str(present))
    assert read_ledger.enabled() is False, (
        "the counter-example must run in the SAME flag state as the arm above")
    with_file = read_ledger.fold()
    assert len(with_file.rows) == 1, (
        "`fold()` consults the FILE, not the flag — if this ever turns empty, the "
        f"blocker's scope can be widened: {with_file.rows}")
    assert rank(with_file), (
        "a ledger FILE that exists yields candidates with the writer flag OFF — "
        "which is why blocker D is scoped to 'no file was ever written'")


def test_the_default_deployment_arm_plans_from_the_fold_it_COUNTS(
        monkeypatch, tmp_path):
    """⛔ ONE ROW, ONE FOLD. The default-deployment arm published
    `ranked_keys: len(rank(read_ledger.fold()))` beside a plan built from a
    hand-made empty `LedgerFold()`.

    On a deployment whose ledger is ON, that reports real candidate keys next to
    `considered: 0` / "no evictable candidates left" — a contradiction a reader
    resolves in the direction that flatters the arm ("nothing to evict"), while
    the count beside it says there was. The fold is the policy's only input, so the
    count and the plan must be the same object.
    """
    from tortoise import read_ledger

    tool = _tool()
    fold = _fold(["k0", "k1", "k2"])
    monkeypatch.setattr(read_ledger, "fold", lambda *a, **k: fold)
    record = tool.FakeRecord("o", "g")
    for key in ("k0", "k1", "k2"):
        record.put("Point", key)

    class _Rows:
        def __init__(self) -> None:
            self.result_set = [[3]]

    class _CountGraph:
        def query(self, *args, **kwargs):
            return _Rows()

    class _Proj:
        graph_name = "evict_handle"
        g = _CountGraph()

    bounded = _by_node_count(_Proj, 40.0)
    monkeypatch.setattr(tool, "_reading", lambda _proj: bounded())
    out = tool.stage_d_shadow(_Proj, fold, graph_id="g", target_mb=10.0,
                              record=record, org_id="o")
    default = out["default_deployment"]
    assert default["ranked_keys"] == 3, default
    assert default["report"]["considered"] == 3, default["report"]


# ── 4. the tool's own arithmetic, so no CI-blind code carries the verdict ───


def _tool():
    """The measurement tool, imported rather than re-implemented.

    `tools/` is not a package; the repo's own tests import operator verbs this
    way (`importlib` from the repo root), which is what makes the stage
    arithmetic in the evidence artifact executable by CI instead of reviewable
    only by eye (`#13989` review, P2 — 700 lines no test touched).
    """
    import importlib.util
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    spec = importlib.util.spec_from_file_location(
        "projection_eviction_shadow", root / "tools" / "projection_eviction_shadow.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def test_the_units_stage_reports_BOTH_reachabilities():
    """A pass is admitted by the WEAKER target, so one number cannot serve.

    The gate refuses at `used >= refuse_at` (1.5× the cap), so "can this graph
    clear the STOP?" and "can it leave HEADROOM under the CAP?" are different
    questions. Reporting only the cap overstates the refusal; reporting only the
    stop overstates the eviction budget.

    ⛔ The stop is asserted as `cap × HARD_STOP_MULTIPLE`, not as `150.0`: a copy
    of the gate's band inside this stage is a number the gate can move out from
    under it (review round 3, P3-A).
    """
    from tortoise import allowance_gate

    tool = _tool()
    # 100 MB graph, org 160 MB, cap 100 MB → stop 150 MB.
    # excess over cap 60 < 100 → reachable; excess over stop 10 → also reachable.
    both = tool.stage_c_units(100.0, cap_mb=100.0, retired_mb=60.0)
    assert both["hard_stop_mb"] == pytest.approx(
        100.0 * allowance_gate.HARD_STOP_MULTIPLE)
    assert both["per_graph_target_mb"] == pytest.approx(40.0)
    assert both["per_graph_target_at_stop_boundary_mb"] == pytest.approx(90.0)
    assert both["reachable"] is True and both["reachable_at_stop"] is True

    # The one-directional case the reporting exists for: a graph that can clear
    # the STOP but NOT the CAP. org = 160, stop = 150, cap = 100 → excess over the
    # stop is 10 (the 40 MB graph covers it) while excess over the cap is 60 (it
    # does not). A single cap-based number would call this unreachable and hide
    # that a pass would have admitted the write.
    stop_only = tool.stage_c_units(40.0, cap_mb=100.0, retired_mb=120.0)
    assert stop_only["org_excess_mb"] == pytest.approx(60.0)
    assert stop_only["org_excess_over_stop_mb"] == pytest.approx(10.0)
    assert stop_only["reachable"] is False
    assert stop_only["reachable_at_stop"] is True
    assert stop_only["per_graph_target_at_stop_boundary_mb"] == pytest.approx(30.0)

    # And the production shape: neither is reachable.
    neither = tool.stage_c_units(23.0, cap_mb=20.0, retired_mb=45.0)
    assert neither["reachable"] is False and neither["reachable_at_stop"] is False
    assert neither["per_graph_target_mb"] is None


def test_the_stop_arm_publishes_a_BOUNDARY_and_the_boundary_does_not_admit():
    """⛔ `used >= refuse_at` REFUSES, so a pass that lands exactly on the stop
    still refuses — and `shed_target_mb(size, org, stop)` returns exactly the
    figure that lands there.

    Publishing that figure as `per_graph_target_at_stop_mb` (which this stage did)
    told an operator to shed TO the stop, i.e. to a projection that is refused on
    arrival, while `reachable_at_stop: true` said the graph could clear it. The
    two were answers to different questions wearing one number.
    """
    tool = _tool()
    # org 160, cap 100 → stop 150; a 40 MB graph can shed the 10 MB excess.
    stop_only = tool.stage_c_units(40.0, cap_mb=100.0, retired_mb=120.0)
    assert stop_only["per_graph_target_at_stop_boundary_mb"] == pytest.approx(30.0)
    # …and the org lands ON the stop, which is refused: the boundary is not a target.
    assert stop_only["org_after_at_stop_boundary_mb"] == pytest.approx(150.0)
    assert stop_only["org_after_at_stop_boundary_mb"] == pytest.approx(
        stop_only["hard_stop_mb"])
    assert stop_only["admits_at_stop_boundary"] is False
    # `reachable_at_stop` is the STRICT predicate: the graph can land somewhere
    # strictly inside `[0, stop)` without being emptied — which is what makes the
    # boundary figure avoidable rather than merely unfortunate.
    assert stop_only["reachable_at_stop"] is True

    # The production shape: the graph cannot reach the stop AT ALL, so there is no
    # boundary to publish and nothing to be strictly inside of.
    neither = tool.stage_c_units(23.0, cap_mb=20.0, retired_mb=45.0)
    assert neither["per_graph_target_at_stop_boundary_mb"] is None
    assert neither["org_after_at_stop_boundary_mb"] is None
    assert neither["admits_at_stop_boundary"] is False

    # ⛔ THE BOUNDARY IS NOT ALWAYS A REFUSING FIGURE, AND THE FIELD IS NOT A
    # CONSTANT (review rounds 8 and 10). Two blocks used to re-run this SAME call and
    # re-assert the same three values, so the second added nothing a reader could
    # distinguish from the first. `shed_target_mb` returns the graph's FULL SIZE when
    # the org is already at or under the target (`projection_eviction.py::
    # shed_target_mb`'s `excess <= 0` branch returns the graph's FULL SIZE, not
    # `size - excess` — cited by NAME because a line anchor here has rotted twice,
    # first `:461-465` and then `:477-480`, each shift landing the reader on a
    # different branch than the sentence names), not `size - excess` — so this arm lands on the
    # ORG figure, not the stop, and it DOES admit. Pinned in both directions in ONE
    # arm, so the field cannot quietly become a label.
    under = tool.stage_c_units(23.0, cap_mb=100.0, retired_mb=0.0)
    assert under["per_graph_target_at_stop_boundary_mb"] == pytest.approx(23.0)
    assert under["org_after_at_stop_boundary_mb"] == pytest.approx(23.0), under
    assert under["org_after_at_stop_boundary_mb"] != pytest.approx(
        under["hard_stop_mb"]), under
    assert under["admits_at_stop_boundary"] is True, under

    # ⛔ AND EXACTLY ON THE STOP IS NOT "UNDER" IT (review round 15, P2-3): the gate
    # admits only while `used < refuse_at`, so an org equal to the stop is refused
    # with or without a pass — the boundary figure is the graph's whole size and it
    # does NOT admit. Prose that said "at or under … is True" told a caller the
    # opposite for this input.
    on_it = tool.stage_c_units(20.0, cap_mb=20.0, retired_mb=10.0)
    assert on_it["hard_stop_mb"] == pytest.approx(30.0), on_it
    assert on_it["org_after_at_stop_boundary_mb"] == pytest.approx(30.0), on_it
    assert on_it["admits_at_stop_boundary"] is False, (
        "an org exactly ON the stop must NOT admit — the gate's comparison is "
        f"strict, so `used >= refuse_at` refuses with or without a pass: {on_it}")


def test_the_boundary_verdict_is_computed_on_the_UNROUNDED_org_figure():
    """⛔ THE BOOLEAN COMPARES ARITHMETIC, AND THE PUBLISHED PAIR AGREES WITH IT.

    `hard_stop_mb` is `cap * HARD_STOP_MULTIPLE`, unrounded. When
    `org_after_at_stop_boundary_mb` was published rounded to 3 dp, TWO things went
    wrong at a fractional cap: the verdict compared the publication to the
    unrounded stop (`45.15 < 45.150000000000006` -> `True`, so the field published
    "admits" for a figure the gate refuses), and a reader recomputing the verdict
    from the published pair got the same wrong answer independently. At
    `cap_mb=30.1` the boundary target lands the org on exactly
    `45.150000000000006` — the stop itself, where the gate's `used >= refuse_at`
    REFUSES. Every pinned cap in this file is an integer (`20.0` / `100.0`) and
    `measurement.json` predates both fields, so neither those pins nor that
    artifact could see it; this arm is the one that can.

    `org_after_at_stop_boundary_mb` is now published UNROUNDED (the only `C_units`
    figure that is), so the published pair is the arithmetic: the org lands
    exactly ON the stop, and the verdict is derivable from what is printed.
    """
    tool = _tool()
    fractional = tool.stage_c_units(23.0, cap_mb=30.1, retired_mb=45.0)
    # the boundary lands ON the stop, not inside it — exactly, not approximately …
    assert fractional["org_after_at_stop_boundary_mb"] == \
        fractional["hard_stop_mb"], fractional
    # … so a reader recomputing `org_after < hard_stop` from the published pair
    # reaches the published verdict rather than contradicting it …
    assert not fractional["org_after_at_stop_boundary_mb"] < \
        fractional["hard_stop_mb"], fractional
    # … and the verdict refuses, exactly as the integer-cap arm above does.
    assert fractional["admits_at_stop_boundary"] is False, fractional


def test_an_org_already_under_the_cap_is_not_described_as_reaching_it():
    """⛔ THE `note` MUST NOT DESCRIBE A PASS FOR AN ORG THAT NEEDS NONE.

    `shed_target_mb` returns the graph's WHOLE size on its `excess <= 0` branch, so
    `at_cap` is not None for an org that is ALREADY under the cap and the note's
    last arm — "the live graph can reach the cap on its own" — fired for it. That
    is the default shape of a run that does not pass `--retired-mb` (org == the
    live graph, under any reasonable cap), so the tool's ordinary output told a
    reader an eviction policy had something to reach.
    """
    tool = _tool()
    under_budget = tool.stage_c_units(23.0, cap_mb=100.0, retired_mb=0.0)
    assert under_budget["org_sum_mb"] < under_budget["cap_mb"]
    assert "already under the cap" in under_budget["note"], under_budget["note"]
    # …and the arm above it still fires for an org that IS over the cap.
    over_budget = tool.stage_c_units(23.0, cap_mb=20.0, retired_mb=45.0)
    assert "already under the cap" not in over_budget["note"], over_budget["note"]


def test_the_tool_refuses_a_protected_graph_name():
    """The measurement tool must not be pointable at production by accident."""
    tool = _tool()
    assert tool.main(["--graph", "tortoise", "--org", "o", "--cap-mb", "10"]) == 2
    for name in ("live-v5", "production", "default"):
        assert tool.main(["--graph", name, "--org", "o", "--cap-mb", "10"]) == 2


def test_an_org_or_team_prefixed_graph_name_needs_the_override():
    """⛔ THE PRODUCTION POPULATION IS NAME-SHAPED, NOT NAME-LISTED.

    The hosted door mints every org's graph as `org_{org_id}`
    (`hosted_api`: `graph_name = f"org_{org_id}"`), so `PROTECTED_GRAPHS` — a set of
    literals — contained not one hosted production graph and a lane handed
    `--graph org_team_acme` was addressable with no override at all. The guard
    therefore refuses the SHAPES too, in both separators, because the door
    validates which one it minted and this is not the place to guess.
    """
    tool = _tool()
    for name in ("org_team_acme", "org-acme", "team_13989", "team-13989",
                 "ORG_team_acme"):
        assert tool.protected_name(name) is True, name
        assert tool.main(["--graph", name, "--org", "o", "--cap-mb", "10"]) == 2
    # A lane-local fixture name still needs no ceremony, or the guard would be
    # refusing the population the tool exists to measure.
    assert tool.protected_name("sha13989a") is False
    assert tool.protected_name("evict_handle") is False


def test_a_run_without_execute_issues_NO_graph_delete():
    """⛔ A READ-ONLY RUN MUST NOT DELETE THE GRAPH IT IS MEASURING.

    The delete used to be issued unconditionally, before any stage ran, so
    `--execute` gated stage A only — the reset was unguarded — and the one barrier
    in front of it was a name test whose own help text offered `--i-mean-it` as
    the way to *measure* a protected graph. A reader following the tool's own
    instruction destroyed the graph it told them to measure.
    """
    tool = _tool()

    class _DB:
        def __init__(self) -> None:
            self.calls: list[tuple] = []

        def execute_command(self, *args) -> None:
            self.calls.append(args)

    db = _DB()
    assert tool.reset_graph(db, "sha13989a", execute=False) is False
    assert db.calls == [], f"a non-execute run issued {db.calls}"
    # …and `--execute` is still the mutation opt-in it says it is.
    assert tool.reset_graph(db, "sha13989a", execute=True) is True
    assert db.calls == [("GRAPH.DELETE", "sha13989a")], db.calls

    # ⛔ "NOTHING TO DELETE" IS NOT "THE DELETE WAS REFUSED" (review round 5).
    # With the constructor write-free, a first `--execute` run hits FalkorDB's
    # `Invalid graph operation on empty key` on a graph the store does not hold —
    # which the old path avoided only because OPENING the projection minted the
    # graph. An absent graph means the run DID start empty, so `graph_reset` must
    # not read as "residue survived". A refused delete on a graph that EXISTS still
    # reports `False`, because there the previous run's nodes really are still in
    # place.
    class _Refuses(_DB):
        def __init__(self, graphs: list[str]) -> None:
            super().__init__()
            self.graphs = graphs

        def execute_command(self, *args) -> None:
            super().execute_command(*args)
            raise RuntimeError("ResponseError Invalid graph operation on empty key")

        def list_graphs(self) -> list[str]:
            return list(self.graphs)

    absent = _Refuses([])
    assert tool.reset_graph(absent, "sha13989a", execute=True) is True, (
        "an ABSENT graph was reported as a failed reset — there was nothing to "
        "delete, so the run still started empty")
    assert absent.calls == [("GRAPH.DELETE", "sha13989a")], absent.calls
    survivor = _Refuses(["sha13989a"])
    assert tool.reset_graph(survivor, "sha13989a", execute=True) is False, (
        "a REFUSED delete on a graph that exists must still report False — the "
        "previous run's nodes are still there")


def test_an_unwritable_out_is_a_USAGE_refusal_not_exit_1(monkeypatch, tmp_path,
                                                       capsys):
    """⛔ THE REPORT DESTINATION IS PRE-FLIGHTED, BEFORE ANYTHING DIALS.

    (review round 14, P3 → round 16, P2) `_publish` was unguarded I/O, so an
    unwritable `--out` exited 1 after the run had dialled and measured. Guarding
    `_publish` alone answered `2` but still let the harm through: the destination
    was first touched at the END, so an `--execute` run `GRAPH.DELETE`d and rebuilt
    the named graph and THEN discarded the entire report, while `2` reads as "usage
    error, nothing happened". The destination is now pre-flighted in the guard
    block with the other operator inputs, so a refused one means NOTHING dialled
    and NOTHING mutated — which is what this arm asserts, rather than the message.
    """
    import tortoise.projection as projection_module

    tool = _tool()
    opened: list[dict] = []
    monkeypatch.setattr(projection_module, "FalkorProjection",
                        lambda **kw: opened.append(kw) or _FakeProj())
    monkeypatch.setattr(tool, "_reading", lambda _proj: _reading(50.0))
    # A DIRECTORY as the destination: opening it raises IsADirectoryError, on every
    # platform and without needing a permission bit (root ignores those).
    code = tool.main(["--graph", "sha13989a", "--org", "o", "--cap-mb", "20",
                      "--points", "4", "--hubs", "0", "--sources", "0",
                      "--port", "16393", "--out", str(tmp_path),
                      # ⛔ `--execute` ON PURPOSE: that is the shape whose whole
                      # measurement used to be lost after the DELETE.
                      "--execute"])
    assert code == 2, f"an unwritable --out answered {code}, not 2 (usage)"
    assert "refusing --out" in capsys.readouterr().err, (
        "the refusal must name the destination it could not write")
    assert opened == [], (
        "a refused --out still OPENED the projection — the guard must fire before "
        f"anything dials, or a destructive --execute happens and loses its own "
        f"artifact: {opened}")


def test_the_boundary_verdict_and_the_published_figure_AGREE():
    """⛔ THE VERDICT AND THE FIGURE BESIDE IT MUST NOT DISAGREE BY ONE ULP.

    (review round 15, P3) The verdict was decided by the RECONSTRUCTION
    `org_mb - (live_mb - at_stop)`, and float subtraction puts that one ulp off the
    stop: at `(100.0, cap_mb=7.7, retired_mb=0.0)` the stop is `11.55`, the
    reconstruction `11.549999999999997`, so an org NINE TIMES over its stop
    published `admits_at_stop_boundary: true`. The verdict became the semantic
    predicate (`org_mb < stop`).

    ⛔ AND ROUND 17 CLOSED THE OTHER HALF: the PUBLISHED figure was still the
    reconstruction, so at the same input a reader recomputing
    `org_after_at_stop_boundary_mb < hard_stop_mb` from the JSON got TRUE beside
    `admits_at_stop_boundary: false`. The figure is `min(org_mb, stop)` now —
    float-exact, and exactly what the arithmetic means (over the stop lands ON it;
    under it stays put). This arm asserts the two AGREE, which is the property both
    rounds were about.
    """
    tool = _tool()
    over = tool.stage_c_units(100.0, cap_mb=7.7, retired_mb=0.0)
    assert over["org_sum_mb"] > over["hard_stop_mb"], over
    assert over["org_after_at_stop_boundary_mb"] == over["hard_stop_mb"], (
        "an org over its stop must be published AS LANDING ON it, exactly — not "
        f"one ulp off: {over}")
    assert over["admits_at_stop_boundary"] is False, (
        "an org over its stop was published as admitting at the boundary: "
        f"{over}")
    # The pair agrees at EVERY cap, including the fractional ones that used to
    # disagree: the reader's own recomputation is the verdict.
    for cap in (7.7, 30.1, 0.3, 12.345, 99.99):
        for retired in (0.0, 45.0, 123.456):
            arm = tool.stage_c_units(23.0, cap_mb=cap, retired_mb=retired)
            published = arm["org_after_at_stop_boundary_mb"]
            recomputed = (published is not None
                          and published < arm["hard_stop_mb"])
            assert recomputed is arm["admits_at_stop_boundary"], (
                f"the published pair disagrees with the verdict at cap={cap}, "
                f"retired={retired}: {arm}")

    # …and the under-budget arm is unchanged: nothing to shed, so it admits and the
    # org does not move.
    under = tool.stage_c_units(23.0, cap_mb=100.0, retired_mb=0.0)
    assert under["org_sum_mb"] < under["hard_stop_mb"], under
    assert under["org_after_at_stop_boundary_mb"] == under["org_sum_mb"], under
    assert under["admits_at_stop_boundary"] is True, under


def test_a_mutating_run_refuses_a_NON_LOOPBACK_host(monkeypatch, capsys):
    """⛔ THE HOST IS THE OTHER HALF OF THE AXIS THE PORT IS GUARDED ON.

    (review round 15, P3) `--execute` required a NAMED port because a guessed one
    can land on a sibling lane's container, but nothing constrained the HOST: a
    reachable remote server would be reset and rebuilt, while the tool's own
    docstring says it never touches production. Refused (exit 2) before anything
    dials, and the host is published in the report so an artifact from another box
    cannot pass for a lane-local one.
    """
    import tortoise.projection as projection_module

    tool = _tool()
    opened: list[dict] = []
    monkeypatch.setattr(projection_module, "FalkorProjection",
                        lambda **kw: opened.append(kw) or _FakeProj())
    code = tool.main(["--graph", "sha13989a", "--org", "o", "--cap-mb", "20",
                      "--points", "4", "--hubs", "0", "--sources", "0",
                      "--host", "203.0.113.9", "--port", "16393",
                      "--execute"])
    assert code == 2, f"--execute on a remote host answered {code}, not 2"
    assert "LOOPBACK" in capsys.readouterr().err
    assert opened == [], (
        f"a refused host still OPENED a projection: {opened}")

    # …and a loopback host is still allowed through the guard, and recorded.
    monkeypatch.setattr(tool, "_reading", lambda _proj: _reading(50.0))
    out = tempfile.mkdtemp(prefix="tortoise_13989_host_") + "/r.json"
    code = tool.main(["--graph", "sha13989a", "--org", "o", "--cap-mb", "20",
                      "--points", "4", "--hubs", "0", "--sources", "0",
                      "--host", "127.0.0.1", "--port", "16393",
                      "--out", out])
    assert code == 0, f"a loopback read-only run answered {code}, not 0"
    with open(out) as handle:
        report = json.loads(handle.read())
    assert report["host"] == "127.0.0.1", report.get("host")
    assert report["port"] == 16393, report.get("port")


def test_the_ONLY_graph_delete_in_the_tool_is_inside_the_execute_gate():
    """The gate above is worth nothing if a second DELETE exists elsewhere.

    ⛔ BOUND TO THE OPERATION, NOT TO ONE SPELLING (review round 14, P3). The count
    used to be `source.count('"GRAPH.DELETE"')`, so a second delete written
    `'GRAPH.DELETE'` (single quotes) — or reached through a variable — counted 0 and
    left this guard green. That is the same "matcher grades a spelling" class the
    tool's own delta-claim matcher was widened to close, so the guard now matches
    the CALL and either quote.
    """
    from pathlib import Path

    source = (Path(__file__).resolve().parent.parent
              / "tools" / "projection_eviction_shadow.py").read_text()
    found = _re.findall(
        r"execute_command\(\s*['\"]GRAPH\.DELETE['\"]", source)
    assert len(found) == 1, (
        "the tool issues GRAPH.DELETE from more than one place — the --execute "
        f"gate in reset_graph() only governs its own: {found}")
    tool = _tool()
    gated = tool.reset_graph.__doc__ or ""
    assert "--execute" in gated, "reset_graph's docstring must state the gate"


def test_main_answers_3_when_it_cannot_measure():
    """The documented exit code 3 must be one `main` can actually RETURN.

    The docstring advertised `3 could not measure (not a verdict)` while `main`
    only ever returned 0 or 2 — so a caller scripting over the exit code treated a
    dead connection as a usage error. The connection failure is now the 3.
    """
    import tortoise.projection as projection_module

    tool = _tool()

    def _boom(**kwargs):
        raise RuntimeError("no server on this port")

    monkey = pytest.MonkeyPatch()
    try:
        monkey.setattr(projection_module, "FalkorProjection", _boom)
        assert tool.main(["--graph", "sha13989a", "--org", "o",
                          "--cap-mb", "10"]) == 3
    finally:
        monkey.undo()


def test_the_reported_node_count_is_read_BACK_from_the_graph():
    """⛔ `build_graph` returns the arithmetic it was ASKED to create, not a count.

    `reset_graph` returns `False` when `--execute` was not passed *and* when the
    delete raised — its failure is contained (`except Exception: return False`),
    not suppressed-and-forgotten as the old `contextlib.suppress` did — so a
    read-only run or a refused delete leaves the previous graph in place, and the
    report published the arithmetic number anyway, as what the run had measured.
    """
    tool = _tool()

    class _Boom:
        def query(self, *args, **kwargs):
            raise RuntimeError("the graph cannot be read")

    assert tool.count_nodes(_Boom()) is None, (
        "a count nobody could read is not an empty graph")

    class _Rows:
        def __init__(self, rows):
            self.result_set = rows

    class _Graph:
        def __init__(self, rows):
            self._rows = rows

        def query(self, *args, **kwargs):
            return _Rows(self._rows)

    assert tool.count_nodes(type("P", (), {"g": _Graph([[8240]])})()) == 8240
    assert tool.count_nodes(type("P", (), {"g": _Graph([])})()) is None


# ── 5. a failed reading is never published as a measurement (review round 3) ──
#
# `graph_storage._failed_reading` reports `total_mb=0.0, ok=False`. Every figure
# the report publishes is derived from a reading, so `reading.total_mb or 0.0`
# turned a BROKEN INSTRUMENT into a measurement: a fabricated `freed_mb`, a
# `live_graph_mb: 0` behind "the live graph alone cannot bring the org under the
# CAP or the STOP", and — worst — `target_mb = 0.0` for a pass that MUTATES the
# graph. The first reading was guarded; these pin the rest.


def _reading(mb: float, *, ok: bool = True, error: str | None = None):
    total = mb if ok else 0.0
    return GraphStorageReading(
        graph_name="sha13989a", total_mb=total, indices_mb=0.0, samples=1,
        repeats=1, readings_mb=(total,) if ok else (), min_mb=total,
        max_mb=total, spread_mb=0.0, measured_at=fresh_iso(),
        ok=ok, error=error)


class _Rows:
    def __init__(self, rows) -> None:
        self.result_set = rows


class _FakeGraph:
    """Just enough graph for `main` to run: real statements, no server.

    ``resident`` is how many "does the graph still hold this key?" probes answer
    YES before the rest come back empty, which is what makes a PARTIAL sweep
    reproducible — i.e. what lets a test tell the searched population apart from
    the evicted one.
    """

    def __init__(self, *, resident: int = 10_000) -> None:
        self.queries: list[tuple[str, object]] = []
        self.resident = resident
        self.marker: dict = {}

    def query(self, statement, params=None, **kwargs):
        self.queries.append((statement, params))
        flat = " ".join(statement.split())
        if "MERGE (n:Meta" in flat:
            self.marker = dict(params["props"])
            return _Rows([])
        if ":Meta" in flat and "DETACH DELETE" not in flat:
            return _Rows([[self.marker.get("coverage"), self.marker.get("hot_keys")]])
        if "count(n)" in flat:
            return _Rows([[3]])
        if "RETURN id(n) LIMIT 1" in flat:
            return _Rows([[7]])
        if "RETURN n LIMIT 1" in flat:
            if self.resident > 0:
                self.resident -= 1
                return _Rows([[{"id": "x"}]])
            return _Rows([])
        return _Rows([])

    def deletes(self) -> list[str]:
        return [q for q, _ in self.queries if "DELETE" in q.upper()]


class _DB:
    def __init__(self) -> None:
        self.calls: list[tuple] = []

    def execute_command(self, *args) -> None:
        self.calls.append(args)

    def list_graphs(self) -> list[str]:
        """`GRAPH.LIST`, the one question the tool may ask without minting.

        ⛔ NOT RECORDED IN `calls`, deliberately: `calls` is what the
        write-freedom arms assert is EMPTY, and `GRAPH.LIST` creates nothing —
        it is the call that exists so the tool does NOT have to mint a graph to
        find out whether one is there (review round 8). Recording it would make
        the no-writes assertion mean "no statements at all", which is not the
        promise (a read-only run measures, so it reads). Answered as "held"
        because these arms point at `sha13989a`, the graph they measure.
        """
        return ["sha13989a"]


class _FakeProj:
    graph_name = "sha13989a"

    def __init__(self) -> None:
        self.g = _FakeGraph()
        self.db = _DB()
        self.closed = 0

    def close(self) -> None:
        self.closed += 1


def test_a_failed_GROWTH_reading_gives_NO_target_to_a_mutating_pass(
        monkeypatch, tmp_path):
    """⛔ THE DANGEROUS HALF OF THE SAME HOLE (review round 3, P2-1).

    Every stage derives its target from the growth reading
    (`max(0.0, grown_mb - shed_mb)`). A failed reading reports `total_mb=0.0`, so
    the target became `0.0` — "sweep toward nothing" — and with `--execute` stage
    A acts on it: up to `batch × max_passes` nodes deleted on the strength of an
    instrument that never answered. Nothing may run, and the run is not a verdict.
    """
    import tortoise.graph_storage as graph_storage
    import tortoise.projection as projection_module

    tool = _tool()
    proj = _FakeProj()
    monkeypatch.setattr(projection_module, "FalkorProjection", lambda **kw: proj)
    # Stage A's own instrument answers, so the pass is genuinely willing to act:
    # without this the arm below could pass because make_room refused for its OWN
    # (failed) measure rather than because the growth guard stopped anything.
    monkeypatch.setattr(
        graph_storage, "measure_projection_storage", lambda _proj: _reading(50.0))

    calls = {"n": 0}

    def meter(_proj):
        calls["n"] += 1
        if calls["n"] == 2:  # …the GROWTH reading, the second `_reading`
            return _reading(0.0, ok=False, error="GRAPH.MEMORY USAGE refused")
        return _reading(50.0)

    monkeypatch.setattr(tool, "_reading", meter)
    out = tmp_path / "growth.json"
    # 60 fixture points, so the never-read mass the policy ranks first exists: the
    # fixture's first 3 are hot and the next 40 warm (`ledger_fold`), i.e. a small
    # fixture has NOTHING evictable and "no DELETE" would then hold for the wrong
    # reason.
    code = tool.main(["--graph", "sha13989a", "--org", "o", "--cap-mb", "20",
                      "--retired-mb", "45", "--points", "60", "--hubs", "0",
                      "--sources", "0", "--growth-points", "2", "--execute",
                      # ⛔ THE PORT IS NAMED: `--execute` on a GUESSED port is a
                      # REFUSAL (exit 2) since round 9, so with none named this arm
                      # would test the port guard instead of the growth reading —
                      # and would pass or fail with the box's environment.
                      "--port", "16393",
                      "--out", str(out)])
    assert code == 3, "a failed growth reading is not a verdict"
    report = json.loads(out.read_text())
    assert report["live_graph_grown_mb"] is None, report
    assert report["stages"] == {}, report["stages"]
    assert "could_not_measure" in report, report
    # THE POINT: no target of zero was handed to a pass that deletes.
    assert proj.g.deletes() == [], (
        "a failed growth reading became target_mb=0.0 and the pass swept toward "
        f"it: {proj.g.deletes()}")


def test_a_failed_POST_PASS_reading_is_NOT_published_as_a_0_MB_graph(
        monkeypatch, tmp_path):
    """⛔ THE HEADLINE FIGURES CAME FROM AN UNCHECKED READING (P2-1).

    `after_a.total_mb or 0.0` fed stage B a fabricated `freed_mb` and stage C a
    `live_graph_mb: 0`, which then announced "the live graph alone cannot bring
    the org under the CAP or the STOP" as if it had measured a graph that holds
    nothing. A run that cannot read its own result did not measure it.
    """
    import tortoise.graph_storage as graph_storage
    import tortoise.projection as projection_module

    tool = _tool()
    proj = _FakeProj()
    monkeypatch.setattr(projection_module, "FalkorProjection", lambda **kw: proj)
    monkeypatch.setattr(
        graph_storage, "measure_projection_storage", lambda _proj: _reading(50.0))
    monkeypatch.setattr(tool, "stage_e_signal",
                        lambda *a, **k: {"skipped": "run-local file IO"})

    # Arm the failure exactly at the POST-pass reading: stage A's own instrument
    # is `measure_projection_storage`, so flipping the flag after a seam returns
    # leaves A2 and the stage-D dry run unaffected.
    state = {"fail_after_pass": False}
    real_seam = tool.stage_a_seam

    def seam(*args, **kwargs):
        result = real_seam(*args, **kwargs)
        state["fail_after_pass"] = True
        return result

    monkeypatch.setattr(tool, "stage_a_seam", seam)

    def meter(_proj):
        if state["fail_after_pass"]:
            return _reading(0.0, ok=False, error="GRAPH.MEMORY USAGE timed out")
        return _reading(50.0)

    monkeypatch.setattr(tool, "_reading", meter)
    out = tmp_path / "after.json"
    code = tool.main(["--graph", "sha13989a", "--org", "o", "--cap-mb", "20",
                      "--retired-mb", "45", "--points", "4", "--hubs", "0",
                      "--sources", "0", "--growth-points", "2",
                      "--out", str(out)])
    assert code == 3, "a failed post-pass reading is not a verdict"
    report = json.loads(out.read_text())
    assert report["live_graph_after_mb"] is None, report
    assert "B_reread" not in report["stages"], report["stages"]
    assert "C_units" not in report["stages"], report["stages"]
    assert "could_not_measure" in report, report
    # The fabricated headline is gone, not merely qualified.
    assert "cannot bring the org" not in json.dumps(report), report


def test_the_SEAM_does_not_turn_a_failed_reading_into_a_freed_mb(monkeypatch):
    """`stage_a_seam`'s own `freed_mb` had the identical hole (P2-1, :370).

    `(before.total_mb or 0) - (after.total_mb or 0)` publishes "freed 50 MB" when
    the instrument never answered — the figure the whole stage exists to produce.
    """
    import tortoise.graph_storage as graph_storage

    tool = _tool()
    calls = {"n": 0}

    def measure(_proj):
        calls["n"] += 1
        if calls["n"] == 1:
            return _reading(50.0)
        return _reading(0.0, ok=False, error="GRAPH.MEMORY USAGE refused")

    monkeypatch.setattr(graph_storage, "measure_projection_storage", measure)
    proj = _FakeProj()
    keys = ["p000", "p001"]
    record = tool.FakeRecord("o", "g")
    for key in keys:
        record.put("Point", key)
    out = tool.stage_a_seam(proj, record, _fold(keys), org_id="o", graph_id="g",
                            target_mb=1.0, execute=False, handle=proj.g)
    assert out["before_mb"] == pytest.approx(50.0), out
    assert out["after_mb"] is None, out
    assert out["freed_mb"] is None, (
        f"a failed reading was published as a measurement: freed_mb={out['freed_mb']!r}")
    assert "after" in (out["unmeasured"] or {}), out


def test_the_evicted_arm_publishes_the_population_it_SEARCHED(monkeypatch):
    """⛔ `checked` EQUALS `evicted` BY CONSTRUCTION (review round 3, P3-B).

    It increments only inside `for label, key in gone`, so a partial sweep read
    "checked 3 / evicted 3" — as if three were the population the graph probe
    searched. The denominator that exists is how many ranked candidates were
    visited, and it must be published beside it.
    """
    import tortoise.graph_storage as graph_storage

    tool = _tool()
    monkeypatch.setattr(
        graph_storage, "measure_projection_storage", lambda _proj: _reading(50.0))
    keys = [f"p{i:03d}" for i in range(5)]
    record = tool.FakeRecord("o", "g")
    for key in keys:
        record.put("Point", key)
    proj = _FakeProj()
    proj.g.resident = 2  # only the first two probes still hold their node
    out = tool.stage_a_seam(proj, record, _fold(keys), org_id="o", graph_id="g",
                            target_mb=1.0, execute=False, handle=proj.g)
    evidence = out["evidence"]
    assert evidence["searched_ranked_candidates"] == 5, evidence
    assert evidence["absent_from_graph"] == 3, evidence
    # ⛔ A READ-ONLY RUN EVICTED NOTHING (review round 9, P2): `gone` is "the graph
    # does not hold it", which on `execute=False` is an ABSENCE, not this run's
    # deletion — it used to be published as `evicted: 3`.
    assert evidence["evicted_by_this_run"] is None, evidence
    assert evidence["checked_record_rows"] == 3, evidence
    assert evidence["searched_ranked_candidates"] > evidence["checked_record_rows"], (
        "the report must name the population it searched, or a partial sweep reads "
        f"as a complete one: {evidence}")


def test_a_READ_ONLY_run_cannot_publish_an_EVICTION():
    """Review round 9, P2: `evicted` was `len(gone)` — "the graph does not hold it".

    On a read-only run against a graph that never held the fixture (the
    `--i-mean-it org_acme` route now permits any name already in `GRAPH.LIST`, i.e.
    a real production graph) that is the WHOLE rank order, so the arm published
    "200 evicted, 200/200 still readable from the record" for a run that deleted
    nothing. `evicted_by_this_run` is the only field allowed to say "evicted", and
    it is `None` unless `--execute` was passed.
    """
    import tortoise.graph_storage as graph_storage

    tool = _tool()
    graph_storage_orig = graph_storage.measure_projection_storage
    try:
        graph_storage.measure_projection_storage = lambda _proj: _reading(50.0)
        keys = [f"p{i:03d}" for i in range(4)]
        record = tool.FakeRecord("o", "g")
        for key in keys:
            record.put("Point", key)
        proj = _FakeProj()
        proj.g.resident = 0  # NOTHING is resident: a graph that never held the fixture
        out = tool.stage_a_seam(proj, record, _fold(keys), org_id="o", graph_id="g",
                                target_mb=1.0, execute=False, handle=proj.g)
    finally:
        graph_storage.measure_projection_storage = graph_storage_orig
    evidence = out["evidence"]
    assert evidence["absent_from_graph"] == len(keys), evidence
    assert evidence["evicted_by_this_run"] is None, (
        "a read-only run published an eviction count")
    # ⛔ AND THE MAIN-PASS FIGURE IS `None` ON A READ-ONLY RUN TOO (attestation
    # review of this PR, P3 — the same class the CAPPED arm's pin closes for the
    # `execute=True` branch). Measured BEFORE this assertion existed: dropping only
    # the `execute` conjunct from `evicted_main_pass` (`getattr(report, "removed",
    # None)` with no `if execute`) left the whole file green — i.e. a run that deleted
    # NOTHING published `0` evictions where the sibling field above publishes
    # `None`. That is the "an absence is not an eviction" confusion this very arm
    # exists to prevent, guarded on one field and not on the other; the assertion
    # below is what kills that mutant now.
    # ⛔ NO TOTAL IS TYPED ABOVE OR BELOW, ON PURPOSE: this file grows, so a count
    # written beside an assertion is falsified by the next row added to it. Three
    # review cycles here were spent on exactly that, so the claim is stated as
    # history ("before this assertion existed") and the count is left out.
    assert evidence["evicted_main_pass"] is None, (
        "a read-only run published a main-pass count")
    assert evidence["evicted_probe_limit"] == tool._EVICTED_PROBE_LIMIT, evidence


def test_the_eviction_count_is_the_EXECUTORS_and_the_probe_ceiling_is_published():
    """Review round 13, P3: `evicted_by_this_run` was `len(gone)`, a SAMPLE.

    `_evicted_coordinates` reads one key per Cypher and is bounded at `limit=200`,
    so on the artifact's own 2,000-node sweep that field read **200** while the
    executor's `removed` read **2,000** — two figures under one name, one of them a
    ceiling. The field now carries the executor's own figure, and the ceiling is
    published beside the reading so a reader can see the probe is a sample.
    """
    import tortoise.graph_storage as graph_storage

    tool = _tool()
    graph_storage_orig = graph_storage.measure_projection_storage
    try:
        graph_storage.measure_projection_storage = lambda _proj: _reading(50.0)
        keys = [f"p{i:03d}" for i in range(3)]
        record = tool.FakeRecord("o", "g")
        for key in keys:
            record.put("Point", key)
        proj = _FakeProj()
        proj.g.resident = 0
        out = tool.stage_a_seam(proj, record, _fold(keys), org_id="o", graph_id="g",
                                target_mb=1.0, execute=True, handle=proj.g)
    finally:
        graph_storage.measure_projection_storage = graph_storage_orig
    evidence = out["evidence"]
    assert evidence["evicted_main_pass"] == out["report"]["removed"], evidence
    # ⛔ THIS ARM DOES NOT PIN THE SUM — the arm after the next one does (a finding
    # of the review of this rebase). `proj.g.resident = 0` leaves the run no
    # resident candidate, so `_non_vacuity` returns `no-resident-candidate` with NO
    # `removed` key at all: measured here, `report.removed=3`,
    # `non_vacuity={"checked": 0, "held": 0, "cause": "no-resident-candidate"}`,
    # so a sum assertion here would be `3 + 0` and a
    # `evicted_by_this_run = report.removed` implementation would pass it
    # unchanged — exactly the pre-round-17 defect.
    assert "removed" not in out["non_vacuity"], out["non_vacuity"]
    assert evidence["evicted_by_this_run"] == evidence["evicted_main_pass"], evidence
    assert evidence["evicted_probe_limit"] == tool._EVICTED_PROBE_LIMIT, evidence


def test_the_eviction_count_reads_the_EXECUTOR_when_the_probe_is_CAPPED(monkeypatch):
    """⛔ THE DISCRIMINATING ARM (review round 18, P3): 3 keys cannot prove a cap.

    The arm above runs a 3-key fold under a 200-key probe limit, where the probe's
    count and the executor's are BOTH 3 — so it would stay green for the defect it
    names (`len(gone)`), which is what the reviewer caught. This arm makes the two
    numbers differ: the executor reports **2,000** removals while the bounded probe
    finds **2** absent keys, so a `len(gone)` implementation reads 2 and this one
    2,000.
    """
    import types

    import tortoise.graph_storage as graph_storage
    import tortoise.projection_eviction as projection_eviction

    tool = _tool()
    graph_storage_orig = graph_storage.measure_projection_storage
    make_room_orig = projection_eviction.make_room
    evicted_orig = tool._evicted_coordinates
    non_vacuity_orig = tool._non_vacuity
    try:
        graph_storage.measure_projection_storage = lambda _proj: _reading(50.0)

        def fake_make_room(*_a, **_kw):
            return types.SimpleNamespace(
                removed=2000, considered=2000, reason=None, errors=[],
                as_dict=lambda: {"removed": 2000, "considered": 2000})

        monkeypatch.setattr(projection_eviction, "make_room", fake_make_room)
        # The bounded probe found 2 absent keys out of a 2,000-key population.
        monkeypatch.setattr(
            tool, "_evicted_coordinates", lambda *_a, **_k: ([("Point", "p000"),
                                                              ("Point", "p001")], 2000))
        monkeypatch.setattr(tool, "_non_vacuity", lambda *_a, **_k: {
            "checked": 0, "held": 0, "cause": "no-evicted-candidate"})
        keys = [f"p{i:03d}" for i in range(3)]
        record = tool.FakeRecord("o", "g")
        for key in keys:
            record.put("Point", key)
        proj = _FakeProj()
        proj.g.resident = 0
        out = tool.stage_a_seam(proj, record, _fold(keys), org_id="o", graph_id="g",
                                target_mb=1.0, execute=True, handle=proj.g)
    finally:
        graph_storage.measure_projection_storage = graph_storage_orig
        projection_eviction.make_room = make_room_orig
        tool._evicted_coordinates = evicted_orig
        tool._non_vacuity = non_vacuity_orig
    evidence = out["evidence"]
    assert evidence["absent_from_graph"] == 2, evidence
    # ⛔ THE MAIN-PASS FIGURE IS A PUBLISHED EVIDENCE FIGURE TOO (agent-infra#3442
    # rule 3 — a field with no assertion that can redden is a finding).
    # `evicted_by_this_run` reads `report.removed` DIRECTLY, so mutating THIS field
    # alone moved nothing a suite looked at: before the assertions below existed,
    # `"evicted_main_pass": len(gone) if execute else None` was green. This is the
    # arm where the executor's 2,000 and the bounded probe's 2 both appear, so it is
    # the arm that tells them apart. A read-only run cannot: the mutant's own
    # `else None` branch makes it publish `None` there too, so no read-only arm —
    # whatever its `gone` population — can distinguish the correct field from THAT
    # mutant. And the 3-key arm above compares the field to a `report.removed`
    # that is *also* 3 — which is why the defect was invisible there.
    assert evidence["evicted_main_pass"] == out["report"]["removed"] == 2000, (
        "the main-pass figure must read the EXECUTOR's count; `len(gone)` would "
        f"publish the bounded probe's 2 here: {evidence}")
    assert evidence["evicted_by_this_run"] == 2000, (
        "the field must read the EXECUTOR's count; `len(gone)` would publish the "
        f"bounded probe's 2: {evidence}")
    assert evidence["evicted_by_this_run"] != evidence["absent_from_graph"], evidence
    assert evidence["evicted_probe_limit"] == tool._EVICTED_PROBE_LIMIT, evidence


def test_the_main_pass_figure_is_None_when_the_executor_report_HAS_NO_REMOVED_FIELD(
        monkeypatch):
    """⛔ THE THIRD BRANCH OF THE SAME EXPRESSION (attestation review, P3).

    `"evicted_main_pass": getattr(report, "removed", None) if execute else None`
    has THREE paths, and the two arms above pin only two of them. The third is the
    `getattr` DEFAULT: `execute=True` with a report that carries no `removed`.
    Before this row existed, replacing only that default with `0`
    (`getattr(report, "removed", 0) if execute else None`) was green, because
    nothing called the tool with such a report.

    It matters because the field's own doctrine is that an ABSENT reading is not a
    zero: `0` here would publish "this pass removed nothing" for a reporter that
    never said how much it removed. The correct answer is `None` ("not measured"),
    which is what the `getattr` default already returns — this row is what makes
    that a contract instead of an accident.

    P3 and not higher: in production `report` is always `MakeRoomReport`, whose
    `removed: int = 0` always exists (`tortoise/projection_eviction.py:366`), so
    this path is reachable only through a substituted report.

    ⛔ ITS SIBLING `evicted_by_this_run` IS THE SAME QUESTION, AND THE ANSWER
    DIFFERS. That field coalesces an absent reading to 0 —
    `(getattr(report, "removed", 0) or 0) + …` — so on this very run it publishes
    **0** where the field above publishes **None**. Before the `== 0` assertion below
    existed, changing that default to `777` was green — nothing pinned it. It is
    pinned below AS IT BEHAVES, not as the doctrine would want it: making
    it publish `None` is a production change to that expression and does not belong
    in a test-only change. The number here is the pin; the README should not be read
    as saying the two fields agree on an unmeasured pass.
    """
    import types

    import tortoise.graph_storage as graph_storage
    import tortoise.projection_eviction as projection_eviction

    tool = _tool()
    graph_storage_orig = graph_storage.measure_projection_storage
    make_room_orig = projection_eviction.make_room
    evicted_orig = tool._evicted_coordinates
    try:
        graph_storage.measure_projection_storage = lambda _proj: _reading(50.0)

        def fake_make_room(*_a, **_kw):
            # An executor that reports what it CONSIDERED but not what it REMOVED.
            return types.SimpleNamespace(
                considered=5, errors=[],
                as_dict=lambda: {"considered": 5})

        monkeypatch.setattr(projection_eviction, "make_room", fake_make_room)
        # ⛔ `_evicted_coordinates` returns NO gone keys, so `if execute and gone:`
        # at the call site is False and `_non_vacuity` is never called — patching it
        # here would be dead code that reads as if the non-vacuity arm took part.
        monkeypatch.setattr(tool, "_evicted_coordinates", lambda *_a, **_k: ([], 0))
        keys = [f"p{i:03d}" for i in range(3)]
        record = tool.FakeRecord("o", "g")
        for key in keys:
            record.put("Point", key)
        proj = _FakeProj()
        proj.g.resident = 0
        out = tool.stage_a_seam(proj, record, _fold(keys), org_id="o", graph_id="g",
                                target_mb=1.0, execute=True, handle=proj.g)
    finally:
        graph_storage.measure_projection_storage = graph_storage_orig
        projection_eviction.make_room = make_room_orig
        tool._evicted_coordinates = evicted_orig
    evidence = out["evidence"]
    # `None` is ALSO the read-only answer, so pin the arm itself or this could pass
    # for the wrong reason if a regression made the run read-only.
    assert out["execute"] is True, out["execute"]
    assert evidence["evicted_main_pass"] is None, (
        "a report that never stated its removals must publish NOT MEASURED, not a "
        f"`0` that reads as `this pass removed nothing`: {evidence}")
    assert evidence["evicted_by_this_run"] == 0, (
        "the SUM deliberately coalesces an absent reading to 0 (see the row's "
        "docstring: it disagrees with the field above, and that is pinned as it "
        f"behaves): {evidence}")


def test_a_MEASURED_zero_is_not_published_as_NOT_MEASURED(monkeypatch):
    """⛔ THE OTHER DIRECTION OF THE SAME CONFUSION (attestation review, P3).

    The row above pins an ABSENT reading to `None`. The mirror case is a reporter
    that DID measure and found zero: `getattr(report, "removed", None)` returns `0`
    there, and collapsing it (`getattr(report, "removed", None) or None`) publishes
    "not measured" for a measurement — the same absence/zero confusion in the
    opposite direction. It was unpinned: that mutant was green before this row existed.
    """
    import types

    import tortoise.graph_storage as graph_storage
    import tortoise.projection_eviction as projection_eviction

    tool = _tool()
    graph_storage_orig = graph_storage.measure_projection_storage
    make_room_orig = projection_eviction.make_room
    evicted_orig = tool._evicted_coordinates
    try:
        graph_storage.measure_projection_storage = lambda _proj: _reading(50.0)

        def fake_make_room(*_a, **_kw):
            # A reporter that MEASURED, and measured zero.
            return types.SimpleNamespace(
                removed=0, considered=5, errors=[],
                as_dict=lambda: {"removed": 0, "considered": 5})

        monkeypatch.setattr(projection_eviction, "make_room", fake_make_room)
        monkeypatch.setattr(tool, "_evicted_coordinates", lambda *_a, **_k: ([], 0))
        keys = [f"p{i:03d}" for i in range(3)]
        record = tool.FakeRecord("o", "g")
        for key in keys:
            record.put("Point", key)
        proj = _FakeProj()
        proj.g.resident = 0
        out = tool.stage_a_seam(proj, record, _fold(keys), org_id="o", graph_id="g",
                                target_mb=1.0, execute=True, handle=proj.g)
    finally:
        graph_storage.measure_projection_storage = graph_storage_orig
        projection_eviction.make_room = make_room_orig
        tool._evicted_coordinates = evicted_orig
    evidence = out["evidence"]
    assert out["execute"] is True, out["execute"]
    assert evidence["evicted_main_pass"] is not None, (
        "a reporter that MEASURED zero must not be published as NOT MEASURED: "
        f"{evidence}")
    assert evidence["evicted_main_pass"] == 0, evidence


def test_the_SUM_coalesces_a_None_removed_one_clause_PAST_the_getattr_default(
        monkeypatch):
    """⛔ `or 0` IS A SECOND COALESCE, PAST THE `getattr` DEFAULT (attestation review, P3).

    `evicted_by_this_run` is `(getattr(report, "removed", 0) or 0) + …`. The `getattr`
    default covers an ABSENT attribute; `or 0` covers one that EXISTS and is `None`,
    which would otherwise raise `TypeError` out of the stage. Deleting `or 0` was green
    before this row existed, because no arm called the tool with `removed=None`.
    """
    import types

    import tortoise.graph_storage as graph_storage
    import tortoise.projection_eviction as projection_eviction

    tool = _tool()
    graph_storage_orig = graph_storage.measure_projection_storage
    make_room_orig = projection_eviction.make_room
    evicted_orig = tool._evicted_coordinates
    try:
        graph_storage.measure_projection_storage = lambda _proj: _reading(50.0)

        def fake_make_room(*_a, **_kw):
            # The attribute exists, and is `None` — not absent, not zero.
            return types.SimpleNamespace(
                removed=None, considered=5, errors=[],
                as_dict=lambda: {"removed": None, "considered": 5})

        monkeypatch.setattr(projection_eviction, "make_room", fake_make_room)
        monkeypatch.setattr(tool, "_evicted_coordinates", lambda *_a, **_k: ([], 0))
        keys = [f"p{i:03d}" for i in range(3)]
        record = tool.FakeRecord("o", "g")
        for key in keys:
            record.put("Point", key)
        proj = _FakeProj()
        proj.g.resident = 0
        out = tool.stage_a_seam(proj, record, _fold(keys), org_id="o", graph_id="g",
                                target_mb=1.0, execute=True, handle=proj.g)
    finally:
        graph_storage.measure_projection_storage = graph_storage_orig
        projection_eviction.make_room = make_room_orig
        tool._evicted_coordinates = evicted_orig
    evidence = out["evidence"]
    assert out["execute"] is True, out["execute"]
    assert evidence["evicted_main_pass"] is None, evidence
    assert evidence["evicted_by_this_run"] == 0, (
        "the SUM's `or 0` is what keeps a present-but-`None` reading from raising "
        f"`TypeError` out of the stage: {evidence}")


def test_the_SUM_coalesces_a_None_from_the_NON_VACUITY_arm_too(monkeypatch):
    """⛔ THE SECOND ADDEND HAS ITS OWN `or 0` (attestation review, P3).

    `evicted_by_this_run` is `(getattr(report, "removed", 0) or 0) + (held.get("removed")
    or 0)`. The row above pins the FIRST coalesce; this one drives the second, for a
    non-vacuity arm that reports `None` where a number belongs, and the sum raises
    `TypeError: unsupported operand type(s) for +: 'int' and 'NoneType'` when it is
    dropped.

    ⛔ IT IS NOT THE SECOND COALESCE'S ONLY PIN, AND AN EARLIER CUT OF THIS
    DOCSTRING SAID IT WAS (attestation review, P3 — MEASURED). Dropping that `or 0`
    on the PRE-PR test file reddens two rows that already existed
    (`test_the_eviction_count_is_the_EXECUTORS_and_the_probe_ceiling_is_published`,
    `test_the_eviction_count_reads_the_EXECUTOR_when_the_probe_is_CAPPED`): `2
    failed, 63 passed`. What this row owns is the CONTRACT — and, since the
    executor's `2` here differs from `len(gone)`'s `1`, its value assertions can
    redden a `len(gone)` mutant, which the equal-numbered arms above cannot.

    `gone` is NON-EMPTY here on purpose: with nothing gone the
    call site never reaches `_non_vacuity`, and patching it would be dead code — the
    trap the no-`removed` row documents.
    """
    import types

    import tortoise.graph_storage as graph_storage
    import tortoise.projection_eviction as projection_eviction

    tool = _tool()
    graph_storage_orig = graph_storage.measure_projection_storage
    make_room_orig = projection_eviction.make_room
    evicted_orig = tool._evicted_coordinates
    non_vacuity_orig = tool._non_vacuity
    try:
        graph_storage.measure_projection_storage = lambda _proj: _reading(50.0)

        def fake_make_room(*_a, **_kw):
            # ⛔ `2`, NOT `_evicted_coordinates`' ONE gone key: equal numbers make
            # every assertion below pass under a `len(gone)` mutant as well, which is
            # the vacuous shape the 3-key arms above are documented as having.
            return types.SimpleNamespace(
                removed=2, considered=1, errors=[],
                as_dict=lambda: {"removed": 2, "considered": 1})

        monkeypatch.setattr(projection_eviction, "make_room", fake_make_room)
        monkeypatch.setattr(
            tool, "_evicted_coordinates",
            lambda *_a, **_k: ([("Point", "p000")], 3))
        monkeypatch.setattr(tool, "_non_vacuity", lambda *_a, **_k: {
            "checked": 1, "held": 1, "removed": None,
            "presented": 1, "considered": 1})
        keys = [f"p{i:03d}" for i in range(3)]
        record = tool.FakeRecord("o", "g")
        for key in keys:
            record.put("Point", key)
        proj = _FakeProj()
        proj.g.resident = 0
        out = tool.stage_a_seam(proj, record, _fold(keys), org_id="o", graph_id="g",
                                target_mb=1.0, execute=True, handle=proj.g)
    finally:
        graph_storage.measure_projection_storage = graph_storage_orig
        projection_eviction.make_room = make_room_orig
        tool._evicted_coordinates = evicted_orig
        tool._non_vacuity = non_vacuity_orig
    evidence = out["evidence"]
    assert out["execute"] is True, out["execute"]
    assert evidence["evicted_main_pass"] == 2, evidence
    assert evidence["evicted_by_this_run"] == 2, (
        "the non-vacuity addend's `or 0` is what keeps a `None` there from raising "
        f"`TypeError`: {evidence}")


def test_the_eviction_count_INCLUDES_the_non_vacuity_arms_own_deletions(monkeypatch):
    """⛔ THE SUM IS PINNED HERE, AND NOWHERE ELSE (review of this rebase, P2).

    `evicted_by_this_run` is `evicted_main_pass + non_vacuity.removed`, because the
    non-vacuity arm runs a SECOND `make_room(dry_run=False)`. The arms above cannot
    prove that: they drive a graph with no resident candidate, so `_non_vacuity`
    returns before the second pass and publishes no `removed` at all, leaving both
    sides of a sum assertion at `report.removed + 0`. This arm makes the two
    addends DIFFER — the main pass removes **3**, the non-vacuity arm **7** — so a
    single-pass restatement (`evicted_by_this_run = report.removed`) reads 3 here
    and reddens, while the sum reads 10.
    """
    import tortoise.graph_storage as graph_storage

    tool = _tool()
    graph_storage_orig = graph_storage.measure_projection_storage
    non_vacuity_orig = tool._non_vacuity
    try:
        graph_storage.measure_projection_storage = lambda _proj: _reading(50.0)
        # The arm RAN, held the key back, and its own pass deleted 7 nodes.
        monkeypatch.setattr(tool, "_non_vacuity", lambda *_a, **_k: {
            "checked": 1, "held": 1, "removed": 7,
            "presented": 1, "considered": 1})
        keys = [f"p{i:03d}" for i in range(3)]
        record = tool.FakeRecord("o", "g")
        for key in keys:
            record.put("Point", key)
        proj = _FakeProj()
        proj.g.resident = 0
        out = tool.stage_a_seam(proj, record, _fold(keys), org_id="o", graph_id="g",
                                target_mb=1.0, execute=True, handle=proj.g)
    finally:
        graph_storage.measure_projection_storage = graph_storage_orig
        tool._non_vacuity = non_vacuity_orig
    evidence = out["evidence"]
    assert out["non_vacuity"]["removed"] == 7, out["non_vacuity"]
    assert evidence["evicted_main_pass"] == out["report"]["removed"] == 3, evidence
    assert evidence["evicted_by_this_run"] == 10, (
        "the published figure must be BOTH passes' deletions; a single-pass "
        f"restatement reads the main pass's 3: {evidence}")
    assert evidence["evicted_by_this_run"] != evidence["evicted_main_pass"], evidence
    # …and the sum does not leak into the read-only reading, which stays `None`.
    proj2 = _FakeProj()
    read_only = tool.stage_a_seam(proj2, record, _fold(keys), org_id="o",
                                  graph_id="g", target_mb=1.0, execute=False,
                                  handle=proj2.g)
    assert read_only["evidence"]["evicted_by_this_run"] is None, read_only["evidence"]


def test_the_units_stage_DERIVES_the_stop_from_the_gates_band(monkeypatch):
    """⛔ A COPY OF THE GATE'S BAND IS NOT THE GATE'S BAND (P3-A).

    `stop = cap_mb * 1.5` restated `allowance_gate.HARD_STOP_MULTIPLE`, so a band
    change left stage C measuring a stop that no longer exists while its test went
    on pinning the copy. Moving the constant must move the stage.
    """
    from tortoise import allowance_gate

    tool = _tool()
    assert tool.stage_c_units(100.0, cap_mb=100.0, retired_mb=60.0)[
        "hard_stop_mb"] == pytest.approx(100.0 * allowance_gate.HARD_STOP_MULTIPLE)
    monkeypatch.setattr(allowance_gate, "HARD_STOP_MULTIPLE", 2.0)
    moved = tool.stage_c_units(100.0, cap_mb=100.0, retired_mb=60.0)
    assert moved["hard_stop_mb"] == pytest.approx(200.0), moved
    assert moved["org_excess_over_stop_mb"] == pytest.approx(-40.0), moved


def test_the_B_reread_mechanism_cannot_contradict_what_the_arms_MEASURED(
        monkeypatch):
    """⛔ THE SENTENCE EXISTED TO PREVENT OVERCLAIMING AND THEN MADE ONE (P2-2).

    `mechanism` asserted the gate "…accepts a delta-refreshed one" while the same
    call recorded `delta_refresh.admitted: false` (64 MB against a 30 MB stop, on
    `#13989`'s own input). The string must be composed FROM the arms' verdicts, so
    this test derives the expected token from `admitted` on both an all-refuse
    input and one where the delta refresh genuinely passes.
    """
    tool = _tool()

    refused = tool.stage_b_reread(
        org_id="o", cap_mb=20.0, org_recorded_mb=70.0, sweep_live_mb=25.0,
        now_live_mb=29.0, after_live_mb=23.0)
    assert refused["today_reader"]["admitted"] is False, refused
    assert refused["delta_refresh"]["admitted"] is False, refused
    mechanism = refused["mechanism"]
    for label in ("today_reader", "delta_refresh"):
        verdict = tool._verdict_token(refused[label])
        assert f"{label}={verdict}" in mechanism, mechanism
    assert "accepts" not in mechanism, (
        "the mechanism string claims an outcome the arms did not produce: "
        + mechanism)
    assert "understates the true org figure by 4.0 MB" in mechanism, mechanism

    # …and the other direction, so the token is a measurement and not a constant.
    admitted = tool.stage_b_reread(
        org_id="o", cap_mb=20.0, org_recorded_mb=40.0, sweep_live_mb=25.0,
        now_live_mb=25.0, after_live_mb=10.0)
    assert admitted["today_reader"]["admitted"] is False, admitted
    assert admitted["delta_refresh"]["admitted"] is True, admitted
    for label in ("today_reader", "delta_refresh"):
        verdict = tool._verdict_token(admitted[label])
        assert f"{label}={verdict}" in admitted["mechanism"], admitted["mechanism"]

    # ⛔ AND THE THIRD STATE IS NOT A REFUSAL (review round 13, P2-2). Round 12 made
    # `QuotaCheckError` publish `admitted: None` — "the gate could not be asked" —
    # while this composition still tested truthiness, so both arms rendered as
    # REFUSES and the sentence narrated "the bytes … between the sweep and the
    # refusal" for a check that never answered. The token is derived from the
    # field, so this arm reddens on the falsy reading.
    from tortoise.quota import QuotaCheckError

    def boom(*_a, **_k):
        raise QuotaCheckError("allowance unreadable")

    monkeypatch.setattr("tortoise.allowance_gate.enforce_allowances", boom)
    unasked = tool.stage_b_reread(
        org_id="o", cap_mb=20.0, org_recorded_mb=70.0, sweep_live_mb=25.0,
        now_live_mb=29.0, after_live_mb=23.0)
    for label in ("today_reader", "delta_refresh"):
        assert unasked[label]["admitted"] is None, unasked[label]
        assert f"{label}=COULD-NOT-ASK" in unasked["mechanism"], (
            "a check that could not be asked was published as a refusal: "
            + unasked["mechanism"])
        assert f"{label}=REFUSES" not in unasked["mechanism"], unasked["mechanism"]
    assert "NOT a refusal" in unasked["mechanism"], unasked["mechanism"]


# ── 6. the tool's WRITE gate and its PORT (review round 4) ─────────────────────
#
# Two guards the earlier rounds left: `--execute` gated the DELETE and stage A, but
# the FIXTURE was built unconditionally — so a run that documented itself as
# read-only still wrote thousands of nodes — and the port default was a hard-coded
# literal that can be a SIBLING lane's container.

#: Every clause that MUTATES a graph. The guard below scans the WHOLE statement
#: stream for these, so "writes nothing" is asserted over every verb a stage could
#: use — not over the one (`GRAPH.DELETE`) that was pinned.
import re as _re  # noqa: E402  (placed with the guards it serves)

_WRITE_CLAUSE = _re.compile(
    r"\b(CREATE|MERGE|DELETE|DETACH\s+DELETE|SET|REMOVE|DROP)\b")


def test_a_run_without_execute_WRITES_NOTHING_at_all(monkeypatch, tmp_path):
    """⛔ "READ-ONLY" WAS ONLY TRUE OF `GRAPH.DELETE` (P2-1).

    `build_graph` ran UNCONDITIONALLY, so a run without `--execute` — the call the
    tool's own help called "read-only" and its protected-name refusal presented as
    the way to MEASURE a graph — still `CREATE`d the fixture (~9,040 nodes at the
    defaults) and the growth batch into whatever graph it was handed. The only
    pinned fact was the delete, so CI was green over the write: this arm asserts
    the mode over EVERY statement the fake transport saw.

    ⛔ AND OVER THE CONSTRUCTOR'S ARGUMENTS (review round 5, P1-1 / P3-A). The
    fake below replaces `FalkorProjection`, so the CONSTRUCTOR's own writes — the
    health probe's `GRAPH.QUERY` and the schema DDL — were invisible to it by
    construction, and the pair of flags `main` passes was pinned nowhere. The
    factory records the kwargs `main` actually asks for, so this arm sees them;
    the real-store arm in
    `test_a_read_only_run_opens_the_projection_with_the_flag_PAIR` proves those
    kwargs are the ones that keep a store untouched.
    """
    import tortoise.graph_storage as graph_storage
    import tortoise.projection as projection_module

    tool = _tool()
    proj = _FakeProj()
    opened: list[dict] = []

    def factory(**kwargs):
        opened.append(dict(kwargs))
        return proj

    monkeypatch.setattr(projection_module, "FalkorProjection", factory)
    monkeypatch.setattr(
        graph_storage, "measure_projection_storage", lambda _proj: _reading(23.0))

    out = tmp_path / "readonly.json"
    code = tool.main(["--graph", "sha13989a", "--org", "o", "--cap-mb", "20",
                      "--retired-mb", "45", "--points", "60", "--hubs", "5",
                      "--sources", "2", "--growth-points", "2",
                      "--out", str(out)])
    assert code == 0, "a read-only run is still a run that measures"
    writes = [q for q, _ in proj.g.queries if _WRITE_CLAUSE.search(q)]
    assert writes == [], (
        "a run WITHOUT --execute wrote to the graph: " + repr(writes))
    assert proj.db.calls == [], f"a non-execute run issued {proj.db.calls}"
    report = json.loads(out.read_text())
    assert report["graph_reset"] is False, report
    # The REPORT says the fixture was not built either, so `nodes` cannot be read
    # as a measurement of this fixture.
    assert report["nodes_planned"] == 0, report
    assert report["growth_points"] == 0, report
    # ⛔ THE OPEN ITSELF IS WRITE-FREE: the PAIR, on every construction. Half the
    # rule looks like it works — `ensure_indexes=False` alone still WRITES, via the
    # health probe (`test_10017_turn_parity_census.py::
    # test_write_freedom_needs_the_flag_PAIR_not_ensure_indexes_alone`).
    assert len(opened) >= 2, opened
    for kwargs in opened:
        assert kwargs.get("skip_health_check") is True, (
            "the projection was opened without `skip_health_check=True`, so its "
            f"health probe issued a GRAPH.QUERY on a 'read-only' run: {kwargs}")
        assert kwargs.get("ensure_indexes") is False, (
            "the projection was opened with schema DDL enabled on a 'read-only' "
            f"run: {kwargs}")
    # ⛔ The residual zeros say WHICH zero they are (round 5, P3-E).
    assert report["stages"]["A_seam_graph_handle"]["non_vacuity"]["cause"] == (
        "not-run-read-only"), report["stages"]["A_seam_graph_handle"]


def test_the_port_default_is_the_LANES_OWN_not_a_hard_coded_number(monkeypatch):
    """⛔ A HARD-CODED DEFAULT PORT CAN BE A SIBLING LANE'S CONTAINER (P2-2).

    `tools/test_lane.py::pick_port` publishes a lane's container on the first FREE
    port in `PORT_RANGE` (16390–16499), so on a clean box that is 16390 — never the
    tool's old `16393` literal. With `--execute` this tool deletes and rebuilds
    whatever graph answers on the port it is handed, so a default that is not this
    lane's either exits 3 or measures (and rewrites) ANOTHER lane's graph and
    publishes those figures as this one's.
    """
    tool = _tool()
    monkeypatch.delenv(tool.PORT_ENV, raising=False)
    assert tool.default_port() == tool.FALLBACK_PORT
    monkeypatch.setenv(tool.PORT_ENV, "16390")
    assert tool.default_port() == 16390
    # An unusable value is a REFUSAL, never a silent fall back to a port this run
    # has no reason to believe is ours.
    monkeypatch.setenv(tool.PORT_ENV, "not-a-port")
    with pytest.raises(ValueError):
        tool.default_port()
    monkeypatch.setenv(tool.PORT_ENV, "70000")
    with pytest.raises(ValueError):
        tool.default_port()
    assert tool.main(["--graph", "sha13989a", "--org", "o",
                      "--cap-mb", "10"]) == 2, (
        "an unusable TORTOISE_TEST_DOCKER_PORT must be a usage refusal, not a "
        "measurement on some other port")

    # …and the RESOLVED port is the one the run dials: the env when `--port` is
    # absent, the explicit flag when it is given.
    import tortoise.projection as projection_module

    seen: list[object] = []

    def _boom(**kwargs):
        seen.append(kwargs.get("port"))
        raise RuntimeError("no server on this port")

    monkeypatch.setenv(tool.PORT_ENV, "16390")
    monkeypatch.setattr(projection_module, "FalkorProjection", _boom)
    assert tool.main(["--graph", "sha13989a", "--org", "o",
                      "--cap-mb", "10"]) == 3
    assert seen == [16390], seen
    assert tool.main(["--graph", "sha13989a", "--org", "o", "--cap-mb", "10",
                      "--port", "16499"]) == 3
    assert seen[-1] == 16499, seen


def test_execute_on_a_GUESSED_port_is_refused(monkeypatch):
    """⛔ A GUESSED PORT MUST NOT AUTHORISE A WRITE (review round 9, P3-2).

    `default_port()` falls back to the tool's own historical literal `16393` when
    nothing names a port, and `tools/test_lane.py::pick_port` publishes lanes on
    the same 16390–16499 range. Its own docstring already says what that means —
    "a wrong default does not fail; it measures — and, with `--execute`, rewrites —
    a SIBLING lane's graph" — while the code let the guess through to
    `GRAPH.DELETE`. Read-only measurement on the fallback stays legal (a box that
    really serves it is a real target); MUTATING mode requires a port something
    named.

    Driven in BOTH directions so the arm cannot be a constant: a run that supplies
    the port (env, the way `test_lane.py` exports it) must NOT be refused, or the
    guard would block the documented path.
    """
    import tortoise.projection as projection_module

    tool = _tool()
    seen: list[object] = []

    def _boom(**kwargs):
        seen.append(kwargs.get("port"))
        raise RuntimeError("no server on this port")

    monkeypatch.setattr(projection_module, "FalkorProjection", _boom)
    monkeypatch.delenv(tool.PORT_ENV, raising=False)

    # ⛔ THE SOURCE IS PART OF THE ANSWER, and it is asserted DIRECTLY: the guard's
    # behaviour was pinned while the value it PUBLISHES was not, so a future
    # `port_source = PORT_SOURCE_FLAG` in the report would have stayed green.
    monkeypatch.delenv(tool.PORT_ENV, raising=False)
    assert tool.resolved_port(None) == (tool.FALLBACK_PORT,
                                       tool.PORT_SOURCE_FALLBACK)
    monkeypatch.setenv(tool.PORT_ENV, "16402")
    assert tool.resolved_port(None) == (16402, tool.PORT_SOURCE_ENV)
    assert tool.resolved_port(16499) == (16499, tool.PORT_SOURCE_FLAG), (
        "an explicit --port wins over the env and says so — the precedence lives in "
        "`resolved_port` alone, so this arm is what keeps the flag branch reachable")
    monkeypatch.delenv(tool.PORT_ENV, raising=False)

    # The guess: refused BEFORE the projection is even opened, so nothing on that
    # port is touched — assert that directly rather than trusting the exit code.
    assert tool.main(["--graph", "sha13989a", "--org", "o", "--cap-mb", "10",
                      "--execute", "--i-mean-it", "sha13989a"]) == 2
    assert seen == [], (
        "the refused run still OPENED the projection — the guard must fire before "
        f"anything dials the guessed port: {seen}")

    # …and a port something NAMED is not refused: the documented path (`test_lane.py`
    # exports this env) must reach the dial, or the guard breaks the workflow.
    monkeypatch.setenv(tool.PORT_ENV, "16390")
    assert tool.main(["--graph", "sha13989a", "--org", "o", "--cap-mb", "10",
                      "--execute", "--i-mean-it", "sha13989a"]) == 3
    assert seen == [16390], seen

    # The explicit flag counts too, with the env unset — that is the shape the
    # evidence README documents.
    monkeypatch.delenv(tool.PORT_ENV, raising=False)
    assert tool.main(["--graph", "sha13989a", "--org", "o", "--cap-mb", "10",
                      "--execute", "--i-mean-it", "sha13989a",
                      "--port", "16411"]) == 3
    assert seen == [16390, 16411], seen

    # ⚠️ A READ on the guessed port is still allowed — refusing it would break the
    # legit "this box serves 16393" case the fallback exists for. (It exits 3 here
    # because the fake raises, not 2.)
    assert tool.main(["--graph", "sha13989a", "--org", "o", "--cap-mb", "10",
                      "--i-mean-it", "sha13989a"]) == 3
    assert seen[-1] == tool.FALLBACK_PORT, seen


# ── 7. the OPEN is a write too (review round 5, P1-1) ──────────────────────
#
# `--execute` gated the tool's OWN statements. It did not gate the CONSTRUCTOR's:
# `FalkorProjection.__init__` runs `_auto_health_recover()` (a `GRAPH.QUERY` — and
# on a graph the store does not hold, the first one CREATES it) unless
# `skip_health_check=True`, then `_ensure_indexes()` (schema DDL) unless
# `ensure_indexes=False`. Both constructions omitted `ensure_indexes`, and the
# first omitted `skip_health_check` too, so a run promising "WRITES NOTHING" still
# issued DDL — through the one route (`--i-mean-it org_acme`) an operator would use
# to read a PRODUCTION graph.


@pytest.mark.skipif(not _has_falkor(), reason="redislite falkordb unavailable")
def test_a_read_only_run_opens_the_projection_with_the_flag_PAIR(
        monkeypatch, tmp_path):
    """⛔ MEASURED ON THE REAL CONSTRUCTOR, not through a fake that cannot see it.

    The other guard in this file replaces `FalkorProjection` with `_FakeProj`, so
    the constructor's writes are invisible BY CONSTRUCTION — the fake has no health
    probe and no DDL, so a test over it passes whatever flags `main` passes. Here a
    recording factory forwards to the REAL class (on an embedded store, so the
    flags take effect for real) and snapshots `GRAPH.LIST` immediately after each
    open: that snapshot is the constructor's whole write surface, and it is the
    same predicate `tests/test_10017_turn_parity_census.py::
    test_write_freedom_needs_the_flag_PAIR_not_ensure_indexes_alone` pins —
    "`ensure_indexes=False` ALONE still WRITES — the pair is the guarantee".
    """
    import tortoise.projection as projection_module
    from tortoise.projection import FalkorProjection as Real

    tool = _tool()
    # A real embedded store that HOLDS one graph, so "the target was not minted"
    # is a statement about a store rather than about an empty directory. No
    # TORTOISE_DB_URI: the test redirect would otherwise send this to the shared
    # docker lane, where the graph names are the lane's and not this test's.
    monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
    store = str(tmp_path / "open_pair.db")
    seed = Real(store, graph_name="tortoise")
    seed.close()
    # ⛔ THE TARGET EXISTS, WITH NO INDEXES (review round 8, sharpened in round
    # 9). A read-only run on a name the store does not hold is now REFUSED (see
    # `test_a_read_only_run_does_not_MINT_an_absent_graph`), so this arm — whose
    # subject is a run that COMPLETES — seeds the graph it measures. It is minted
    # with a bare `RETURN 1` under the flag PAIR, i.e. the key exists and NOTHING
    # else does: `ensure_indexes` is the write that leaves `GRAPH.LIST` unchanged
    # (measured: a default open of an EXISTING graph leaves the list at
    # `['sha13989a', 'tortoise']` while adding 6 indexes), so a store proof that
    # only reads `GRAPH.LIST` cannot see the DDL at all.
    target = Real(store, graph_name="sha13989a", skip_health_check=True,
                  ensure_indexes=False)
    target.g.query("RETURN 1")
    target.close()

    opened: list[dict] = []
    opened_projs: list[object] = []
    writes_after_open: list[tuple[list[str], int]] = []

    def _index_count(proj) -> int:
        return len(proj.g.query("CALL db.indexes()").result_set)

    def factory(**kwargs):
        opened.append(dict(kwargs))
        # `get` with the REAL defaults on purpose: a regression must redden on the
        # STORE assertion below (the graph got minted / indexed), not on a KeyError
        # from a kwarg that stopped being passed — the write is the defect.
        real = Real(store, graph_name=kwargs["graph_name"],
                    skip_health_check=kwargs.get("skip_health_check", False),
                    ensure_indexes=kwargs.get("ensure_indexes", True))
        opened_projs.append(real)
        # THE MEASUREMENT: the WHOLE store write surface the instant this open
        # returned — the graph list (a mint) AND the index count (a DDL write that
        # a mint-only reading is blind to).
        writes_after_open.append(
            (sorted(real.db.list_graphs()), _index_count(real)))
        return real

    monkeypatch.setattr(projection_module, "FalkorProjection", factory)
    monkeypatch.setattr(tool, "_reading", lambda _proj: _reading(23.0))

    out = tmp_path / "open_pair.json"
    code = tool.main(["--graph", "sha13989a", "--org", "o", "--cap-mb", "20",
                      "--retired-mb", "45", "--points", "4", "--hubs", "0",
                      "--sources", "0", "--out", str(out)])
    assert code == 0, "a read-only run is still a run that measures"
    # ⛔ THE PROOF, ON THE STORE, FIRST — because the WRITE is the defect, not the
    # kwarg: with either flag at its default the FIRST construction either MINTs
    # the graph or adds its 6 indexes, and this is the assertion that reddens.
    # Both halves are read because the two flags cover different writes, and the
    # mint-only reading the round-8 arm used could not see the DDL at all.
    assert writes_after_open, "the factory was never called"
    for graphs, indexes in writes_after_open:
        assert graphs == ["sha13989a", "tortoise"], (
            "opening the projection MINTED a graph — the constructor's health "
            f"probe wrote to a 'read-only' run: {graphs}")
        assert indexes == 0, (
            "opening the projection issued schema DDL — the constructor added "
            f"{indexes} index(es) to a 'read-only' run")
    # …and the arguments the pin above rests on, so a future regression names the
    # flag it dropped instead of only the symptom.
    assert len(opened) >= 2, opened
    for kwargs in opened:
        assert kwargs.get("skip_health_check") is True, kwargs
        assert kwargs.get("ensure_indexes") is False, kwargs
    # ⛔ THE PROBE HANDLE IS CLOSED (round 5, P3-C). The first construction only
    # supplied `db` to the reset and was then REBOUND, so its connection (and its
    # atexit registration) leaked for the life of the process — every `main` call
    # in a long-lived harness. `main` closes both handles now.
    assert all(getattr(p, "_closed", False) for p in opened_projs), (
        "a projection handle `main` opened was never closed: "
        f"{[getattr(p, '_closed', None) for p in opened_projs]}")


@pytest.mark.skipif(not _has_falkor(), reason="redislite falkordb unavailable")
def test_a_read_only_run_does_not_MINT_an_absent_graph(
        monkeypatch, tmp_path, capsys):
    """⛔ "READ-ONLY" WAS FALSE AT THE FIRST `GRAPH.QUERY` (review round 8, P2-1).

    Round 5 made the CONSTRUCTOR write-free (the flag pair) and measured that at
    the OPEN — but `count_nodes` issues a `MATCH (n) RETURN count(n)` after it,
    and FalkorDB CREATES a graph on any `GRAPH.QUERY`. Measured on an embedded
    store: `GRAPH.LIST` empty, the count returns `[[0]]`, and the list then holds
    the name. So a run without `--execute` pointed at a name the store did not
    hold still minted it — the write the pair exists to stop, one statement
    later — and a typo left a stray graph that a later `--execute` run's
    `reset_graph` reads as "exists".

    On a REAL store, with a graph already in it, so "was not minted" is a
    statement about the store rather than about an empty directory.
    """
    import tortoise.projection as projection_module
    from tortoise.projection import FalkorProjection as Real

    tool = _tool()
    monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
    store = str(tmp_path / "mint.db")
    seed = Real(store, graph_name="tortoise")
    seed.close()

    def factory(**kwargs):
        # The REAL class on the embedded store, so the tool's own statements —
        # not a fake's — are what the store sees.
        return Real(store, graph_name=kwargs["graph_name"],
                    skip_health_check=kwargs.get("skip_health_check", False),
                    ensure_indexes=kwargs.get("ensure_indexes", True))

    monkeypatch.setattr(projection_module, "FalkorProjection", factory)

    code = tool.main(["--graph", "sha13989_absent", "--org", "o",
                      "--cap-mb", "20", "--points", "4", "--hubs", "0",
                      "--sources", "0"])
    assert code == 3, (
        "a read-only run on a graph the store does not hold must refuse, not "
        f"measure it into existence (exit {code})")
    err = capsys.readouterr().err
    assert "does not hold" in err, err
    # ⛔ THE ASSERTION THAT REDDENS: the store still holds ONLY the seeded graph.
    after = Real(store, graph_name="tortoise")
    try:
        graphs = sorted(after.db.list_graphs())
    finally:
        after.close()
    assert graphs == ["tortoise"], (
        "the read-only run MINTED the absent graph with its first GRAPH.QUERY: "
        f"{graphs}")


def test_the_mint_guard_answers_all_FOUR_ways(monkeypatch, tmp_path):
    """⛔ EVERY ANSWER OF THE GUARD IS PINNED, NOT JUST THE TWO A RUN CAN SHOW
    (review round 9, P2-2/P2-3).

    Inline in `main` only "held" and "absent" were reachable, both on a real
    store, so two silent regressions were green:

      * `_graphs_held` answering `True` on an UNREADABLE list — the read-only run
        mints the graph again, which is the round-8 defect returning, with the
        README still publishing the fail-closed promise; and
      * the `execute` exemption disappearing — the documented reproduce command
        (`--execute` on a graph a fresh lane container does not hold) becomes
        `exit 3 … Pass --execute` while telling the operator to pass the flag
        they just passed.

    `--execute` is also asserted to ask the store NOTHING: an exempt run must not
    depend on an unreadable `GRAPH.LIST`.
    """
    tool = _tool()

    class _Held(_DB):
        def list_graphs(self):
            return ["sha13989a"]

    class _Absent(_DB):
        def list_graphs(self):
            return []

    class _Unreadable(_DB):
        def list_graphs(self):
            raise RuntimeError("GRAPH.LIST timed out")

    class _Watched(_Unreadable):
        asked = 0

        def list_graphs(self):
            type(self).asked += 1
            return super().list_graphs()

    # 1 — held: no refusal, the run proceeds.
    assert tool._mint_guard(_Held(), "sha13989a", execute=False) is None
    # 2 — absent: refuse, and the message says the graph is not there.
    absent = tool._mint_guard(_Absent(), "sha13989a", execute=False)
    assert absent is not None and "does not hold" in absent, absent
    # 3 — UNREADABLE: refuse too. "I could not tell" is not a licence to create.
    unknown = tool._mint_guard(_Unreadable(), "sha13989a", execute=False)
    assert unknown is not None and "UNKNOWN" in unknown, unknown
    # 4 — `--execute` is exempt at every answer, and asks the store nothing.
    watched = _Watched()
    assert tool._mint_guard(watched, "sha13989a", execute=True) is None
    assert watched.asked == 0, (
        "the --execute exemption consulted GRAPH.LIST — an exempt run must not "
        "depend on a list it does not need")
    for db in (_Held(), _Absent(), _Unreadable()):
        assert tool._mint_guard(db, "sha13989a", execute=True) is None, db


def test_a_probe_that_RAISED_is_not_published_as_record_held(monkeypatch):
    """⛔ A BROKEN RECORD INSTRUMENT IS NOT `record-held` (review round 11, P2-2).

    The executor's gate 3 HOLDS a node whose record probe raises, and its verdict
    line says `N held (the record cannot serve them)` — the same words it uses
    when the record ANSWERED NO. `_held_cause` reads the executor's own words, so
    without the probe's error record this arm's headline conclusion (`cause:
    record-held`) is published for a run in which the transport raised on every
    candidate: a broken instrument reported as the measurement.
    """
    from types import SimpleNamespace

    from tortoise import record_serve

    tool = _tool()

    def boom(*_a, **_k):
        raise RuntimeError("transport closed")

    monkeypatch.setattr(record_serve, "read_node", boom)
    probe = tool.record_probe(tool.FakeRecord("o", "g"), "o", "g")
    assert probe(SimpleNamespace(population="Point", key="p1")) is False, (
        "a raising probe must HOLD the node — that is the executor's gate 3")
    assert len(probe.raised) == 1 and "transport closed" in probe.raised[0], (
        f"the probe did not record that it never answered: {probe.raised}")

    held = SimpleNamespace(
        removed=0, errors=["1 held (the record cannot serve them)"])
    assert tool._held_cause(held) == "record-held"
    assert tool._non_vacuity_cause(held, probe) == "record-unreadable", (
        "a probe that raised was published as the record answering NO")

    # …and the ordinary answer is unchanged: a probe that ANSWERED, or a pass that
    # removed something, still reads `record-held` — the field is not a constant.
    answered = tool.record_probe(tool.FakeRecord("o", "g"), "o", "g")
    assert tool._non_vacuity_cause(held, answered) == "record-held"
    removed = SimpleNamespace(
        removed=1, errors=["1 held (the record cannot serve them)"])
    assert tool._non_vacuity_cause(removed, probe) == "removed", (
        "a pass that removed something must never read as an instrument failure")


def test_an_unusable_figure_is_refused_and_a_failed_QUOTA_CHECK_is_not_a_refusal(
        monkeypatch, tmp_path, capsys):
    """⛔ TWO WAYS A BAD ALLOWANCE USED TO ESCAPE THE EXIT-CODE CONTRACT.

    (review round 12, P2-1) `--cap-mb` went straight into the gate as an allowance,
    so `-20`, `nan` or `inf` reached `allowance_gate`'s FAIL-CLOSED arm —
    `QuotaCheckError`, a SIBLING of the `QuotaExceededError` stage B caught — and
    left `main` as a traceback: exit 1, which is not in this tool's closed
    vocabulary (0 measured · 2 usage or refusal · 3 could not measure), with no
    report written, and only after the graph had been reset and swept under
    `--execute`.

    Both halves are pinned here: the INPUT is refused as usage (exit 2, before
    anything dials), and — for every other way the gate's check can fail — the arm
    publishes `admitted: None`, never `False` (nothing was refused) and never a
    traceback.
    """
    import tortoise.projection as projection_module
    from tortoise.quota import QuotaCheckError

    tool = _tool()
    opened: list[dict] = []
    monkeypatch.setattr(projection_module, "FalkorProjection",
                        lambda **kw: opened.append(kw) or _FakeProj())

    for bad in ("-20", "nan", "inf", "0"):
        code = tool.main(["--graph", "sha13989a", "--org", "o",
                          "--cap-mb", bad, "--points", "4", "--hubs", "0",
                          "--sources", "0", "--port", "16393"])
        assert code == 2, f"--cap-mb {bad} answered {code}, not 2 (usage)"
        assert "cannot be one" in capsys.readouterr().err
    assert opened == [], (
        "a refused figure still OPENED the projection — the guard must fire before "
        f"anything dials: {opened}")

    # …and the OTHER failure mode: the gate's check itself failing. Patched at its
    # own seam so the arm sees the sibling exception rather than the refusal.
    def boom(*_a, **_k):
        raise QuotaCheckError("allowance unreadable")

    monkeypatch.setattr("tortoise.allowance_gate.enforce_allowances", boom)
    out = tool.stage_b_reread(org_recorded_mb=23.0, sweep_live_mb=23.0,
                              now_live_mb=23.0, after_live_mb=17.0, cap_mb=20.0,
                              org_id="o")
    for label in ("today_reader", "delta_refresh"):
        arm = out[label]
        assert arm["admitted"] is None, (
            f"{label} published a REFUSAL for a check that never answered: {arm}")
        assert "fail-closed" in arm["error"], arm


def test_a_store_that_refuses_the_second_open_or_the_fixture_answers_3(
        monkeypatch, tmp_path, capsys):
    """⛔ THE SECOND OPEN AND THE FIXTURE ARE INSIDE THE EXIT-CODE CONTRACT.

    Only the FIRST construction was wrapped, so a store dying between the probe
    and the second open — or refusing the fixture `CREATE` under `--execute` — left
    through an uncaught traceback (exit 1), which is not in the tool's published
    vocabulary (0 measured · 2 usage or refusal · 3 could not measure) and
    published no report at all.
    """
    import tortoise.projection as projection_module

    tool = _tool()
    calls = {"n": 0}
    held = _FakeProj()

    def factory(**kwargs):
        calls["n"] += 1
        if calls["n"] >= 2:
            raise RuntimeError("connection reset")
        return held

    monkeypatch.setattr(projection_module, "FalkorProjection", factory)
    code = tool.main(["--graph", "sha13989a", "--org", "o", "--cap-mb", "20",
                      "--points", "4", "--hubs", "0", "--sources", "0"])
    assert code == 3, (
        f"a store that will not open the measurement answered {code}, not 3")
    assert "would not open" in capsys.readouterr().err, "the refusal must name it"

    # …and the FIXTURE failure is the same verdict, on the --execute path.
    calls["n"] = 0

    def factory_ok(**kwargs):
        calls["n"] += 1
        return held

    monkeypatch.setattr(projection_module, "FalkorProjection", factory_ok)

    def boom(*_a, **_k):
        raise RuntimeError("store read-only")

    monkeypatch.setattr(tool, "build_graph", boom)
    code = tool.main(["--graph", "sha13989a", "--org", "o", "--cap-mb", "20",
                      "--points", "4", "--hubs", "0", "--sources", "0",
                      # The port is NAMED so this arm tests the fixture refusal:
                      # `--execute` on a guessed port is refused (exit 2) first.
                      "--execute", "--port", "16393"])
    assert code == 3, f"a refused fixture answered {code}, not 3"
    assert "fixture could not be built" in capsys.readouterr().err


def test_a_refused_GROWTH_or_a_RAISING_STAGE_is_could_not_measure(
        monkeypatch, tmp_path, capsys):
    """⛔ THE GROWTH BUILD AND THE STAGE BLOCK ARE INSIDE THE SAME CONTRACT.

    Round 11 wrapped the second open and the fixture; the GROWTH `build_graph` on
    the same `--execute` path and every `stage_*` call were left inside a `try`
    whose only handler was `finally: proj.close()`. So a store that refused the
    growth batch — or any stage that raised — left through an uncaught traceback
    (exit 1), which is not in the tool's published vocabulary (0 measured · 2
    usage or refusal · 3 could not measure), and published NO report at all: the
    stages that had already completed were discarded with it. `could_not_measure`
    and exit 3 is the verdict a caller can act on.
    """
    import tortoise.graph_storage as graph_storage
    import tortoise.projection as projection_module

    tool = _tool()
    proj = _FakeProj()
    monkeypatch.setattr(projection_module, "FalkorProjection", lambda **kw: proj)
    monkeypatch.setattr(
        graph_storage, "measure_projection_storage", lambda _proj: _reading(50.0))
    argv = ["--graph", "sha13989a", "--org", "o", "--cap-mb", "20",
            "--retired-mb", "45", "--points", "60", "--hubs", "0",
            "--sources", "0", "--growth-points", "2", "--execute",
            # ⛔ the port is NAMED — `--execute` on a GUESSED port is exit 2.
            "--port", "16393"]

    # ARM 1 — the SECOND build (the growth batch) is refused by the store.
    real_build = tool.build_graph
    builds = {"n": 0}

    def build_then_refuse(*args, **kwargs):
        builds["n"] += 1
        if builds["n"] >= 2:
            raise RuntimeError("store refused the growth CREATE")
        return real_build(*args, **kwargs)

    monkeypatch.setattr(tool, "build_graph", build_then_refuse)
    out = tmp_path / "growth-refused.json"
    code = tool.main([*argv, "--out", str(out)])
    assert code == 3, f"a refused growth answered {code}, not 3"
    assert "growth fixture could not be built" in capsys.readouterr().err, (
        "the refusal must name the GROWTH, not the fixture")
    report = json.loads(out.read_text())
    assert report["stages"] == {}, report["stages"]
    assert "could_not_measure" in report, report
    assert proj.g.deletes() == [], proj.g.deletes()

    # ARM 2 — the growth succeeds and a STAGE raises. The stages that completed
    # are still published; the run is still not a verdict.
    monkeypatch.setattr(tool, "build_graph", real_build)

    def boom(*_a, **_k):
        raise RuntimeError("stage E blew up")

    monkeypatch.setattr(tool, "stage_e_signal", boom)
    out2 = tmp_path / "stage-raised.json"
    code = tool.main([*argv, "--out", str(out2)])
    assert code == 3, f"a raising stage answered {code}, not 3"
    assert "a stage raised" in capsys.readouterr().err
    report = json.loads(out2.read_text())
    assert "could_not_measure" in report, report
    # ⛔ D runs BEFORE E, so it completed and must not be lost with the failure.
    assert "D_shadow" in report["stages"], (
        f"the completed stage was discarded by the raising one: "
        f"{report['stages']}")
    assert "E_usage_signal" not in report["stages"], report["stages"]


def test_the_fixtures_rows_are_ROWS_the_real_reader_accepts(monkeypatch):
    """⛔ THE FIXTURE INVENTED TWO COLUMNS THE RECORD DOES NOT HAVE (round 14, P1-1).

    `_row_for` added `sourceKind` / `objectKind` — the GRAPH's property names — to
    the fixture's `public.source` / `public.object` rows. Neither is a column, so
    `record_serve.read_node` raises `UnknownRecordColumn` (the placement table
    classifies them, the schema does not, and the reader refuses to drop a column
    silently). Measured on the pre-fix code: a probe against a row the fixture had
    just written answered `False` with `UnknownRecordColumn: source.sourceKind …`
    — i.e. the executor was told the record could not serve rows the record held —
    and the evidence loop's unguarded read RAISED out of the stage, so a legitimate
    READ-ONLY run of the tool against its own fixture exited 3 with no verdict.

    Both labels are driven, because only two of the three carried the invented
    keys and a one-label arm would have passed on the third.
    """
    from types import SimpleNamespace

    tool = _tool()
    record = tool.FakeRecord("o", "g")
    for label, key in (("Point", "p1"),
                       ("Object", "h1"),
                       ("Source", "https://example.test/s0")):
        record.put(label, key)
        probe = tool.record_probe(record, "o", "g")
        assert probe(SimpleNamespace(population=label, key=key)) is True, (
            f"the fixture's {label} row is not one the record reader accepts: "
            f"{probe.raised}")
        assert probe.raised == [], probe.raised


def test_a_record_read_that_RAISES_is_counted_and_never_fatal(monkeypatch):
    """⛔ A READ THAT RAISED IS NOT A MISSING ROW (review round 14, P1-1).

    The evidence loop called `record_serve.read_node` unguarded, so any refusal or
    transport fault raised OUT of the stage: exit 3, no verdict, on a read-only run
    that had done nothing wrong. It is now counted in `record_read_failures` and
    named in `record_read_errors`, and it does NOT increment
    `missing_from_record` — which would publish "the record lost this node" for a
    record nobody could read.
    """
    import tortoise.graph_storage as graph_storage
    from tortoise import record_serve

    tool = _tool()
    monkeypatch.setattr(
        graph_storage, "measure_projection_storage", lambda _proj: _reading(50.0))
    keys = [f"p{i:03d}" for i in range(3)]
    record = tool.FakeRecord("o", "g")
    for key in keys:
        record.put("Point", key)
    proj = _FakeProj()
    proj.g.resident = 1          # two of the three ranked keys are absent

    def boom(*_a, **_k):
        raise RuntimeError("record transport closed")

    monkeypatch.setattr(record_serve, "read_node", boom)
    out = tool.stage_a_seam(proj, record, _fold(keys), org_id="o", graph_id="g",
                            target_mb=1.0, execute=False, handle=proj.g)
    evidence = out["evidence"]
    assert evidence["absent_from_graph"] == 2, evidence
    assert evidence["record_read_failures"] == 2, evidence
    assert evidence["checked_record_rows"] == 0, evidence
    assert evidence["missing_from_record"] == 0, (
        "a read that raised was published as a row the record had lost: "
        f"{evidence}")
    assert evidence["record_read_errors"] and all(
        "transport closed" in e for e in evidence["record_read_errors"]), evidence
    # The denominators stay additive, so a short count cannot hide.
    assert (evidence["checked_record_rows"] + evidence["record_read_failures"]
            == evidence["absent_from_graph"]), evidence


def test_an_UNWRITABLE_out_is_2_not_a_traceback(monkeypatch, tmp_path, capsys):
    """⛔ AN UNWRITABLE `--out` IS A USAGE REFUSAL, NOT EXIT 1.

    `_publish` was unguarded I/O, so an unwritable `--out` exited **1** with a
    traceback — outside the closed vocabulary (0 · 2 · 3) — after the run had
    already dialled and measured. Measured on the pre-fix code:
    `FileNotFoundError: '/proc/nope'`, exit 1, no report. The measurement is
    complete and the operator named a destination this process cannot write, which
    is a USAGE refusal (`2`), the same verdict a bad `--cap-mb` gets. Round 16
    moved the check to the guard block, so the refusal now happens before anything
    dials and the message says so.
    """
    import tortoise.projection as projection_module

    tool = _tool()
    proj = _FakeProj()
    monkeypatch.setattr(projection_module, "FalkorProjection", lambda **kw: proj)
    monkeypatch.setattr(
        "tortoise.graph_storage.measure_projection_storage", lambda _p: _reading(23.0))

    code = tool.main(["--graph", "sha13989a", "--org", "o", "--cap-mb", "20",
                      "--points", "4", "--hubs", "0", "--sources", "0",
                      "--port", "16393", "--out", "/proc/nope/report.json"])
    assert code == 2, f"an unwritable --out answered {code}, not 2"
    assert "refusing --out" in capsys.readouterr().err


def test_stage_D_publishes_which_probes_never_ANSWERED(monkeypatch):
    """⛔ STAGE D DROPPED ITS PROBES, SO A THROW READ AS A RECORD ANSWER (round 15).

    Both `_RecordProbe`s were built as inline arguments, so a transport that raised
    published the executor's own words — "5 held (record cannot serve)" — with
    nothing in the report able to tell that from a record that answered NO. That is
    the class round 14 fixed one stage earlier, and stage D is where blocker D ("a
    default deployment frees nothing") is measured.
    """
    import tortoise.graph_storage as graph_storage
    from tortoise import record_serve

    tool = _tool()
    monkeypatch.setattr(
        graph_storage, "measure_projection_storage", lambda _proj: _reading(50.0))
    keys = [f"p{i:03d}" for i in range(5)]
    record = tool.FakeRecord("o", "g")
    for key in keys:
        record.put("Point", key)
    proj = _FakeProj()

    def boom(*_a, **_k):
        raise RuntimeError("record transport closed")

    monkeypatch.setattr(record_serve, "read_node", boom)
    out = tool.stage_d_shadow(proj, _fold(keys), graph_id="g", target_mb=1.0,
                              record=record, org_id="o")
    # BOTH arms carry the field (so a reader can tell "no probe raised" from "the
    # field does not exist"); the INSTRUMENTED arm is the one with candidates, so
    # it is the one that must name the errors. The default arm has an empty pool on
    # a box with no ledger file, i.e. it probes nothing — `None` there is the
    # measurement, not a hole.
    for arm in ("instrumented", "default_deployment"):
        assert "record_probe_errors" in out[arm], out[arm]
    assert out["instrumented"]["record_probe_errors"], (
        "the arm WITH candidates published a record-gate verdict with no evidence "
        f"the record answered: {out['instrumented']}")
    assert all("transport closed" in e
               for e in out["instrumented"]["record_probe_errors"])


def test_a_label_OUTSIDE_the_contract_is_counted_not_silently_dropped(tmp_path):
    """⛔ A SKIP NOTHING COUNTS IS A SILENT DROP (review round 16, P2-1).

    The `continue` for a label outside `read_ledger.KEY_FIELDS` runs BEFORE
    `usage_signal.record_serves`, so the signal never receives the row and
    `reading.unresolved_skips` — which counts rows the signal GOT without a key —
    stays 0. The comment claimed the skip would "show up in `unresolved_skips`";
    it could not. The drop also inflates `unserved_of_pool` in the direction that
    flatters "the sanctioned signal cannot rank this pool", so it is counted.
    """
    tool = _tool()
    folded = LedgerFold()
    folded.rows[(None, "Point", "p1")] = StockRow(
        label="Point", key="p1", read_count=3)
    folded.rows[(None, "Widget", "w1")] = StockRow(
        label="Widget", key="w1", read_count=2)   # not in KEY_FIELDS
    out = tool.stage_e_signal(folded, tmpdir=tmp_path)
    assert out["out_of_contract_rows"] == 1, out
    assert out["out_of_contract_examples"] == ["Widget/w1"], out
    assert out["served_coordinates"] == 1, out
    # …and the field is a measurement, not a constant: a contract-only fold reads 0.
    clean = LedgerFold()
    clean.rows[(None, "Point", "p1")] = StockRow(
        label="Point", key="p1", read_count=3)
    assert tool.stage_e_signal(clean, tmpdir=tmp_path)["out_of_contract_rows"] == 0


def test_the_signal_stage_keys_a_Source_serve_by_its_CONTRACT_field(tmp_path):
    """⛔ EVERY ROW WAS EMITTED AS `{"id": key}` (review round 5, P3-B).

    The identity contract keys `Source` on `url` and `Event` on `eventId`
    (`read_ledger.KEY_FIELDS`, reached through `usage_signal.row_key`), so a served
    `Source` resolved to `None`, was counted UNRESOLVED and dropped: it left
    `served_coordinates` short and pushed the same key into `unserved_of_pool` —
    inflating the exact gap this stage exists to measure, in the direction that
    flatters the "the sanctioned signal cannot rank this pool" conclusion.
    """
    tool = _tool()
    folded = LedgerFold()
    folded.rows[(None, "Point", "p1")] = StockRow(
        label="Point", key="p1", read_count=2)
    folded.rows[(None, "Source", "https://example.test/s0")] = StockRow(
        label="Source", key="https://example.test/s0", read_count=3)
    folded.rows[(None, "Event", "e1")] = StockRow(
        label="Event", key="e1", read_count=1)
    folded.rows[(None, "Point", "p2")] = StockRow(
        label="Point", key="p2", read_count=0)

    out = tool.stage_e_signal(folded, tmpdir=tmp_path)
    assert out["pool"] == 4, out
    assert out["served_coordinates"] == 3, (
        "a served Source/Event was dropped instead of counted — the contract "
        f"field is not `id`: {out}")
    assert out["unserved_of_pool"] == 1, out
    assert out["unresolved_skips"] == 0, (
        f"rows the signal could not key: {out}")


def test_the_non_vacuity_zeros_say_WHY_they_are_zero(monkeypatch):
    """⛔ `{"checked": 0, "held": 0}` READS THE SAME WHATEVER HAPPENED (P3-E).

    A read-only run publishes exactly the zeros an arm that RAN and held nothing
    would publish, so "measured, nothing held" and "never ran" were
    indistinguishable — the same hole round 3 closed for `0 removed`. The zero now
    carries its cause.
    """
    import tortoise.graph_storage as graph_storage

    tool = _tool()
    monkeypatch.setattr(
        graph_storage, "measure_projection_storage", lambda _proj: _reading(50.0))
    proj = _FakeProj()
    record = tool.FakeRecord("o", "g")
    record.put("Point", "p000")
    out = tool.stage_a_seam(proj, record, _fold(["p000"]), org_id="o",
                            graph_id="g", target_mb=1.0, execute=False,
                            handle=proj.g)
    assert out["non_vacuity"]["checked"] == 0, out["non_vacuity"]
    assert out["non_vacuity"]["held"] == 0, out["non_vacuity"]
    assert out["non_vacuity"]["cause"] == "not-run-read-only", out["non_vacuity"]

    # …and a DIFFERENT zero carries a DIFFERENT cause, so this field is a
    # measurement rather than a constant: here the arm ran and the graph held no
    # ranked candidate at all.
    class _EmptyGraph:
        def query(self, *args, **kwargs):
            return _Rows([])

    empty = type("P", (), {"g": _EmptyGraph()})()
    other = tool._non_vacuity(empty, record, _fold(["p000"]), org_id="o",
                              graph_id="g", handle=empty.g,
                              measure=lambda: _reading(50.0))
    assert other["cause"] == "no-resident-candidate", other
    assert other["cause"] != out["non_vacuity"]["cause"], other

    # …and a THIRD zero, which is a different fact from the second (review round
    # 6, P2-1). Here something IS resident — but every still-resident key has
    # been READ, and `select` skips those (``heat > hot_floor``), so the policy
    # would evict nothing. Measuring the record gate there would report a
    # working-set refusal as a record-gate result.
    read_fold = LedgerFold()
    from datetime import UTC, datetime

    read_fold.rows[(None, "Point", "p000")] = StockRow(
        label="Point", key="p000", read_count=3,
        last_read_at=datetime.now(UTC).isoformat())
    warm = tool._non_vacuity(_FakeProj(), record, read_fold, org_id="o",
                             graph_id="g", handle=_FakeProj().g,
                             measure=lambda: _reading(50.0))
    assert warm["cause"] == "no-cold-resident-candidate", warm
    assert warm["checked"] == 0, warm


def test_the_non_vacuity_arm_stays_SHUT_without_execute_even_when_keys_ARE_gone(
        monkeypatch):
    """⛔ THE `execute` CONJUNCT IS NOT DECORATION — and this row pins its EFFECT,
    not a story about it.

    ⛔ WHAT IS NEW HERE IS THE ASSERTION, NOT THE FIXTURE. Two read-only rows above
    already drive a gone-key graph through `stage_a_seam` —
    `test_a_READ_ONLY_run_cannot_publish_an_EVICTION` (nothing resident, 4 keys gone)
    and `test_a_record_read_that_RAISES_is_counted_and_never_fatal` (2 keys gone) —
    but NEITHER reads `out["non_vacuity"]`, so under the mutation both go on passing.
    The `_non_vacuity` rows above call the helper DIRECTLY and never pass through the
    call-site conjunct at all. Delete `execute and` and the whole 64-row suite stays
    green; that is what makes this row necessary rather than decorative.

    ⛔ MEASURED, not assumed — the first draft of this row claimed the mutant would
    run a mutating pass and publish `record-held`, and it does NEITHER: with the
    conjunct deleted the arm is ENTERED on a run the tool calls read-only, and the
    published cause flips `not-run-read-only` → `no-resident-candidate`. That flip is
    what discriminates.

    `deletes() == []` is asserted beside it as a SHAPE guard, and what keeps it true
    here is the run being READ-ONLY, not residency: this fake DOES record a
    `DETACH DELETE` at `resident = 0` once `execute` is true (measured: the main pass
    runs `dry_run=False` and removes 3). Here the main pass is `dry_run=True` and, on
    the mutant, `_non_vacuity` returns at `no-resident-candidate` before its own
    `dry_run=False` call. The real deletion needs a graph that still holds OTHER
    resident nodes.
    """
    import tortoise.graph_storage as graph_storage

    tool = _tool()
    monkeypatch.setattr(
        graph_storage, "measure_projection_storage", lambda _proj: _reading(23.0))
    keys = [f"p{i:03d}" for i in range(5)]
    record = tool.FakeRecord("o", "g")
    for key in keys:
        record.put("Point", key)
    proj = _FakeProj()
    proj.g.resident = 0   # every probe: NOT resident, i.e. `gone` is non-empty
    out = tool.stage_a_seam(proj, record, _fold(keys), org_id="o", graph_id="g",
                            target_mb=1.0, execute=False, handle=proj.g)
    assert proj.g.deletes() == [], (
        f"a run WITHOUT --execute issued a DELETE: {proj.g.deletes()}")
    assert out["non_vacuity"]["cause"] == "not-run-read-only", (
        "the non-vacuity arm RAN on a read-only run — the `execute` conjunct is "
        f"what stops it: {out['non_vacuity']}")
    assert out["non_vacuity"]["checked"] == 0, out["non_vacuity"]



def test_the_help_and_refusal_text_promise_only_what_the_CODE_does(capsys):
    """The text and the write gate must not disagree again (P2-1's other half).

    `--execute`'s help said "WITHOUT this the run is read-only" and the protected
    refusal said "without it this run deletes nothing", while the FIXTURE was
    created either way — so the documented way to MEASURE a graph wrote to it. The
    sentences the operator actually reads are read here (argparse's own `--help`
    render, and the refusal's stderr), and they must name the writes the gate now
    covers.
    """
    tool = _tool()
    with pytest.raises(SystemExit):
        tool.main(["--help"])
    help_text = capsys.readouterr().out
    assert "WRITES NOTHING at all" in help_text, help_text
    assert "no fixture CREATE" in help_text, help_text
    # ⛔ AND THE MINT IS NAMED (review round 8, P2-1): the promise is about the
    # FIRST query too, not only the constructor, so the sentence an operator reads
    # must say the run REFUSES rather than creates a name the store does not hold.
    assert "minting it" in help_text, help_text
    assert "refusing (exit" in help_text, help_text
    assert "the run is read-only" not in help_text, (
        "the help still calls the mode read-only while names the code no longer "
        "honours: " + help_text)

    assert tool.main(["--graph", "org_acme", "--org", "o",
                      "--cap-mb", "10"]) == 2
    refusal = capsys.readouterr().err
    assert "writes nothing at all" in refusal, refusal
    assert "fixture is created there and nowhere else" in refusal, (
        "the refusal must say the FIXTURE is a write too, or a reader takes "
        "`--i-mean-it` as a way to measure a production graph read-only: "
        + refusal)
    assert "would create the graph" in refusal, (
        "the protected-graph refusal is the text an operator reads before "
        "pointing this tool at PRODUCTION, so it must carry the mint promise "
        "too: " + refusal)


def test_a_tool_only_diff_selects_this_pin():
    """`tools/` is a flat `NON_PYTHON_PREFIXES` entry, so a diff that touches ONLY the
    instrument drops to the docs-only early return and selects NO surface.

    Measured before the `CORE_ALSO` entry (PR #15135 review round 8):
    `--changed-files tools/projection_eviction_shadow.py --event pull_request` →
    `surfaces: []`, `full: false`, with THIS suite absent from `test_files` — so a PR
    that changed only the tool ran none of the pins above: the `--execute` write gate,
    the port default, the `skip_health_check`/`ensure_indexes` PAIR and the
    failed-reading guards, which are exactly the defects rounds 4-6 fixed.
    """
    from tools import ci_selection

    manifest = ci_selection.load_manifest()
    selection = ci_selection.select(
        ["tools/projection_eviction_shadow.py"], "pull_request", manifest)
    assert "core" in (selection.get("surfaces") or []), selection.get("surfaces")
    files = selection.get("test_files")
    if files == "ALL":
        return
    assert "test_13989_eviction_arming.py" in files, (
        "a diff to the instrument no longer selects its own pins — the `CORE_ALSO` "
        "entry was dropped or the tool-prefix behaviour changed")


def test_a_MIXED_batch_reports_the_RECORD_gates_answer_not_unresolvable():
    """A batch carrying BOTH an unreadable id and a record-held node.

    Review round 8, P3: `_held_cause` tested `"unresolvable"` first, so a mixed
    batch published `unresolvable` and discarded the record gate's own answer —
    the only one this arm exists to publish. The record clause now wins.
    """
    tool = _tool()

    class _Mixed:
        removed = 0
        errors = ("2 held (the record cannot serve them); 1 unresolvable "
                  "(no id could be read)",)

    assert tool._held_cause(_Mixed()) == "record-held"

    class _OnlyUnresolvable:
        removed = 0
        errors = ("1 unresolvable (no id could be read)",)

    assert tool._held_cause(_OnlyUnresolvable()) == "unresolvable", (
        "the record clause must not swallow a batch that has no record-held node")
