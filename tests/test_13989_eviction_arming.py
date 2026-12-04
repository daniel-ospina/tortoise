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
3. A DEFAULT DEPLOYMENT has no usage signal at all (`TORTOISE_READ_LEDGER` and
   `TORTOISE_USAGE_SIGNAL` are both off), so arming today frees nothing.
4. The tool's own arithmetic (its stages), so the verdict is executable in CI
   rather than reviewable only by eye.

⚠️ Three more pins here are GUARDS on the harness rather than facts about the
production graph, added after review: the tool issues **no `GRAPH.DELETE` without
`--execute`**, its protected set is **name-SHAPED** (`org_*`/`team_*`, not a list
of literals), and its non-vacuity arm reports **which gate** held a node
(`record-held` vs `unresolvable`) instead of a bare `0 removed`.

⚠️ What is NOT here: no threshold, no budget number, no production flag, and no
assertion that arming is safe. These are the blockers, not a green light.
"""
from __future__ import annotations

import json
import os
import tempfile

import pytest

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
        rows = proj.g.query("MATCH (n) RETURN count(n)").result_set
        count = int(rows[0][0]) if rows else 0
        total = count * per_node_mb
        return GraphStorageReading(
            graph_name=proj.graph_name, total_mb=total, indices_mb=0.0,
            samples=1, repeats=1, readings_mb=(total,), min_mb=total,
            max_mb=total, spread_mb=0.0, measured_at="2026-12-03T00:00:00Z",
            ok=True, error=None)

    return measure


def _fold(keys: list[str]) -> LedgerFold:
    folded = LedgerFold()
    for key in keys:
        # Every key NEVER read → exactly 0.0 heat → the policy's first choice.
        folded.rows[(None, "Point", key)] = StockRow(label="Point", key=key)
    return folded


@pytest.mark.skipif(not _has_falkor(), reason="redislite falkordb unavailable")
def test_the_projection_handle_resolves_NOTHING_so_the_pass_is_a_no_op():
    """⛔ The shape a caller would naturally pass, on a REAL projection.

    `make_room`'s docstring suggests `measure=lambda:
    measure_projection_storage(proj)` — ⛔ that sentence documents the MEASURE
    argument, not what to pass as the graph. The executor's statements are
    written against a graph handle (`query(statement, params)`), and
    `FalkorProjection.query` is `(cypher, **params)` — so a caller that hands
    `make_room` the projection itself gets every candidate back UNRESOLVABLE, the
    pass deletes nothing, and the report blames the pass bound instead. Measured:
    2,000 nodes at 40 MB each, 0 removed.
    """
    proj = _proj_with(3)
    try:
        report = make_room(
            proj, target_mb=40.0, measure=_by_node_count(proj, 40.0),
            record_probe=lambda c: True, folded=_fold(["k0", "k1", "k2"]),
            batch=10, max_passes=2, dry_run=False)
        assert report.removed == 0, report.as_dict()
        assert report.ok is False
        # The diagnosis is the executor's, and it names the cause:
        joined = " ".join(report.errors)
        assert "unresolvable" in joined, report.errors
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
        assert held["removed"] == 0, held
        # THE CAUSE, not just the count: the record gate held it.
        assert held["cause"] == "record-held", held
        assert "the record cannot serve" in " ".join(held["errors"]), held
        assert "unresolvable" not in " ".join(held["errors"]), held
    finally:
        proj.close()


@pytest.mark.skipif(not _has_falkor(), reason="redislite falkordb unavailable")
def test_the_non_vacuity_arm_on_the_PROJECTION_handle_is_UNRESOLVABLE():
    """The other side of the same distinction, so `cause` cannot be a constant.

    A `0 removed` from the handle is NOT evidence about the record gate. Pinning
    both answers is what makes `cause` a measurement rather than a label.
    """
    tool = _tool()
    proj = _proj_with(3)
    try:
        record = tool.FakeRecord("o", "g")
        for key in ("k0", "k1", "k2"):
            record.put("Point", key)
        held = tool._non_vacuity(
            proj, record, _fold(["k0", "k1", "k2"]), org_id="o", graph_id="g",
            handle=proj, measure=_by_node_count(proj, 40.0))
        assert held["removed"] == 0, held
        assert held["cause"] == "unresolvable", held
        assert "unresolvable" in " ".join(held["errors"]), held
    finally:
        proj.close()


# ── 3. a default deployment has no usage signal at all ─────────────────────


def test_a_default_deployment_ranks_NOTHING_so_arming_frees_nothing(
        monkeypatch, tmp_path):
    """⛔ BOTH signals are off by default (`read_ledger` and `usage_signal`).

    The policy ranks from `read_ledger.fold`, whose WRITER only runs when
    `TORTOISE_READ_LEDGER` is set; `usage_signal` — the artifact a recorded
    decision names as the sanctioned input — is off behind its own flag. So on a
    deployment with the defaults there is no candidate pool at all, and arming
    the seam would free nothing.

    ⛔ THE PREDICATES ARE READ, not assumed, and the fold comes from the REAL
    reader. An earlier cut of this test asserted `rank(LedgerFold()) == []`,
    which is a tautology: `rank` reads no flag, so it passes with both flags ON
    and pins nothing (`#13989` review, P1). The empty result is only evidence
    when the flag it depends on is measured to be off at the same moment.
    """
    from tortoise import read_ledger, usage_signal

    monkeypatch.delenv("TORTOISE_READ_LEDGER", raising=False)
    monkeypatch.delenv("TORTOISE_USAGE_SIGNAL", raising=False)
    # A path that certainly holds no ledger, so the reader's own default cannot
    # accidentally find one on this box and make the arm look instrumented.
    monkeypatch.setenv("TORTOISE_READ_LEDGER_PATH", str(tmp_path / "absent.jsonl"))

    assert read_ledger.enabled() is False, "the ledger writer must be OFF by default"
    assert usage_signal.enabled() is False, "the sanctioned signal must be OFF by default"
    folded = read_ledger.fold()
    assert len(folded.rows) == 0, "a default deployment carries no usage rows"
    assert rank(folded) == [], "and therefore no evictable candidate at all"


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


def test_the_ONLY_graph_delete_in_the_tool_is_inside_the_execute_gate():
    """The gate above is worth nothing if a second DELETE exists elsewhere."""
    from pathlib import Path

    source = (Path(__file__).resolve().parent.parent
              / "tools" / "projection_eviction_shadow.py").read_text()
    assert source.count('"GRAPH.DELETE"') == 1, (
        "the tool issues GRAPH.DELETE from more than one place — the --execute "
        "gate in reset_graph() only governs its own")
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
        max_mb=total, spread_mb=0.0, measured_at="2026-12-03T00:00:00Z",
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

    def query(self, statement, params=None, **kwargs):
        self.queries.append((statement, params))
        flat = " ".join(statement.split())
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
    assert evidence["evicted"] == 3, evidence
    assert evidence["checked_record_rows"] == 3, evidence
    assert evidence["searched_ranked_candidates"] > evidence["checked_record_rows"], (
        "the report must name the population it searched, or a partial sweep reads "
        f"as a complete one: {evidence}")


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


def test_the_B_reread_mechanism_cannot_contradict_what_the_arms_MEASURED():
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
        verdict = "ADMITS" if refused[label]["admitted"] else "REFUSES"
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
        verdict = "ADMITS" if admitted[label]["admitted"] else "REFUSES"
        assert f"{label}={verdict}" in admitted["mechanism"], admitted["mechanism"]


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
    """
    import tortoise.graph_storage as graph_storage
    import tortoise.projection as projection_module

    tool = _tool()
    proj = _FakeProj()
    monkeypatch.setattr(projection_module, "FalkorProjection", lambda **kw: proj)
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
