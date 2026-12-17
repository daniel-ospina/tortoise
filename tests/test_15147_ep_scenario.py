"""#15147 S8 — the non-persisting calculation arm (`TortoiseEP.scenario`).

The design of record
(``docs/plans/2026-12-03-decision-process-and-options.md`` §5, branch
``docs/decision-process-and-options`` @ ``f315c6f421``) requires a scenario that
computes over a caller-supplied scope INCLUDING drafts while writing **no**
posterior, **no** edge message, **no** journal record and **no** dirty flag.

The check that proves it is differential, and it is what this file implements:

1. capture every ``n.confidence``/``posterior_*``/``ep_*`` and every persisted
   edge message (``msg_alpha``/``msg_beta``/``back_msg_alpha``/``back_msg_beta``)
   — plus the ``ep_dirty`` flags and the ``:EpMeta.ep_version`` epoch — before
   and after a scenario, and assert they are BYTE-IDENTICAL;
2. run a second scenario and assert the first did not affect it;
3. run a second scenario on a DIFFERENT scope (sharing boundary nodes) and
   assert it is unaffected too;
4. run an ordinary ``run()`` after a scenario and assert it behaves EXACTLY as
   it does on a twin graph that never saw a scenario.

The boundary condition is also tested directly: the boundary is CLAMPED to the
committed marginal, so moving the boundary's committed belief must move the
interior result (a silent cut would not), while the boundary itself never moves.

Fixtures are built with raw Cypher (fixed ids, no auto ``_mark_dirty``) so two
twin graphs are literally identical, including id sort order — a global
``random.seed`` then makes ``run()``'s shuffle sequence comparable.

⛔ WHICH VERB, AND WHY IT IS NOT COSMETIC. ``tools/sdk_privatise.py --check`` is a
RATCHET on untyped ``.query(``/``.update(``/``.delete(`` receivers: ``query`` is a
retired public SDK name, so an ordinary-word ``.query(`` whose receiver the sweep
cannot type counts as residue, and a NEW file that raises that count reds
``surface-guard`` (measured on this file: ``g.query`` 0 -> 3 and ``proj.g.query``
0 -> 8, +12 with ``participants.update``). So read-only statements go through the
vendor's own READ verb ``ro_query`` — ``GRAPH.RO_QUERY`` rejects CREATE / SET /
DELETE / write-capable MERGE, so the verb also *states* that the statement cannot
write, which is exactly this file's subject. The fixture WRITES go through
``_query``, the guarded entry point the vendor's ``query`` and ``ro_query`` both
delegate to (``tortoise/cypher_guard.py:2038``; it re-runs the same
``_guard_query``). Neither name is on the sweep's rename map, so neither is
residue, and nothing this file asserts changes.
"""
from __future__ import annotations

import random
import sys

import pytest

from tortoise.ep import TortoiseEP
from tortoise.live import EPISTEMIC_LABELS

# ── Graph fixtures ───────────────────────────────────────────────

#: The fixture's graph-wide EP epoch and the ``ep_dirty_at`` stamp its dirty
#: nodes carry. Deliberately NON-ZERO and asserted by value: a 0 here is what an
#: arm that never read ``:EpMeta`` would also report, so it cannot distinguish
#: reading the epoch from inventing it.
_FIXTURE_EPOCH = 41


def _build_graph(proj) -> dict:
    """A boundary/interior/draft graph with an untouched out-of-scope arm.

        BND (committed boundary, baseline 9,1)  --OP1-->  MID (interior)
        MID                                     --OP2-->  DFT (draft, interior)
        MID                                     --OP3-->  OTHER (boundary)
        OTHER                                   --OP4-->  FAR (out of scope)

    ``OTHER`` is a factor participant with no belief of its own (uniform) and
    ``FAR``/``OP4`` are the control arm: the scenario must not even reach them.
    """
    g = proj.g
    points = [
        {"id": "scn-bnd", "status": "live", "a": 9.0, "b": 1.0, "baseline": True},
        {"id": "scn-mid", "status": "live", "a": 1.0, "b": 1.0, "baseline": False},
        {"id": "scn-dft", "status": "draft", "a": 1.0, "b": 1.0, "baseline": False},
        {"id": "scn-other", "status": "live", "a": 1.0, "b": 1.0, "baseline": False},
        {"id": "scn-far", "status": "live", "a": 1.0, "b": 1.0, "baseline": False},
        # No edges at all: the isolated-baseline control for the immutability
        # of an explicit baseline (a factor-bearing baseline is pulled by its
        # own neighbourhood, which is correct EP — not what that test asks).
        {"id": "scn-iso", "status": "live", "a": 7.0, "b": 1.0, "baseline": True},
        # No edges AND no baseline: an ordinary claim the graph commits a belief
        # for, which no factor constrains. In scope it must keep that belief
        # rather than be rebuilt from messages alone (Beta(1,1) = 0.5).
        {"id": "scn-lone", "status": "live", "a": 9.0, "b": 1.0, "baseline": False},
    ]
    g._query(
        "UNWIND $rows AS r "
        "CREATE (n:Point {id: r.id, is_operator: false, status: r.status, "
        "                 ep_alpha: r.a, ep_beta: r.b, "
        "                 baseline_set: r.baseline})",
        params={"rows": points},
    )
    ops = [
        {"id": "scn-op1", "src": "scn-bnd", "tgt": "scn-mid"},
        {"id": "scn-op2", "src": "scn-mid", "tgt": "scn-dft"},
        {"id": "scn-op3", "src": "scn-mid", "tgt": "scn-other"},
        {"id": "scn-op4", "src": "scn-other", "tgt": "scn-far"},
    ]
    g._query(
        "UNWIND $rows AS r "
        "CREATE (o:Point {id: r.id, op_type: 'IMPL', is_operator: true, "
        "                 direction: 'bidirectional', status: 'live'})",
        params={"rows": ops},
    )
    g._query(
        "UNWIND $rows AS r "
        "MATCH (o:Point {id: r.id}), (s:Point {id: r.src}), (t:Point {id: r.tgt}) "
        "CREATE (o)-[:IMPL {idx: 0}]->(s), (o)-[:IMPL {idx: 1}]->(t)",
        params={"rows": ops},
    )
    # ⛔ A DIRTY NODE AND A NON-ZERO EPOCH, deliberately. `scenario()`'s basis
    # claims to carry the graph-wide `:EpMeta.ep_version` it READ, and the
    # dirty-flag half of the differential is only a claim if a flag EXISTS to be
    # cleared. Built here, with raw Cypher, for two reasons:
    #   * without an `:EpMeta` the epoch reads 0 and `before == after` compares
    #     `0 == 0` — an arm that hardcoded the epoch would pass the assertion
    #     while breaking the contract S9 keys its cache invalidation on;
    #   * without a dirty node `ep_dirty` is None on both sides, so a scenario
    #     that CLEARED a flag (`_sweep_dirty_roots`-shaped, the plausible
    #     regression) would pass every assertion in this file.
    # `scn-mid` and `scn-other` are an interior node and a clamped boundary node,
    # so both arms a scenario actually touches carry a flag.
    g._query(
        "MATCH (n:Point) WHERE n.id IN $ids "
        "SET n.ep_dirty = true, n.ep_dirty_at = $epoch",
        params={"ids": ["scn-mid", "scn-other"], "epoch": _FIXTURE_EPOCH},
    )
    g._query(
        "CREATE (m:EpMeta {id: 'scn-meta', ep_version: $epoch})",
        params={"epoch": _FIXTURE_EPOCH},
    )
    return {
        "bnd": "scn-bnd",
        "mid": "scn-mid",
        "dft": "scn-dft",
        "other": "scn-other",
        "far": "scn-far",
        "iso": "scn-iso",
        "lone": "scn-lone",
        # `op1` is used by `test_the_basis_states_what_the_epoch_does_NOT_
        # invalidate` (the model-shape write); `op4` by the control-arm test.
        "op1": "scn-op1",
        "op4": "scn-op4",
    }


def _set_committed_belief(proj, node_id: str, a: float, b: float) -> None:
    """Overwrite the committed belief of a node (setup write, not scenario)."""
    proj.g._query(
        "MATCH (n:Point {id:$id}) "
        "SET n.ep_alpha=$a, n.ep_beta=$b, "
        "    n.posterior_alpha=$a, n.posterior_beta=$b",
        params={"id": node_id, "a": a, "b": b},
    )


# ── Differential capture ─────────────────────────────────────────


def _persisted_state(proj) -> dict:
    """Every value a scenario could conceivably persist, as a comparable dict.

    Nodes: the served belief (``confidence``) plus both parameter pairs and the
    dirty-flag pair, swept over EVERY label EP's flush writes through
    (``EPISTEMIC_LABELS`` — not just ``:Point``). Edges: the four message slots.
    Epoch: ``:EpMeta``.
    """
    nodes = {}
    # One label-anchored query per epistemic label — the same discipline the
    # engine's own reads use; a label-free match would full-scan.
    for label in EPISTEMIC_LABELS:
        rows = proj.g.ro_query(
            f"MATCH (n:{label}) "
            "RETURN n.id, n.confidence, n.posterior_alpha, n.posterior_beta, "
            "       n.ep_alpha, n.ep_beta, n.ep_dirty, n.ep_dirty_at"
        ).result_set
        for row in rows:
            nodes[row[0]] = tuple(row[1:])
    edges = {}
    for row in proj.g.ro_query(
        "MATCH (a)-[r:IMPL|NAND]->(b) "
        "RETURN a.id, b.id, type(r), r.msg_alpha, r.msg_beta, "
        "       r.back_msg_alpha, r.back_msg_beta"
    ).result_set:
        edges[(row[0], row[1], row[2])] = tuple(row[3:])
    epochs = proj.g.ro_query(
        "MATCH (m:EpMeta) RETURN m.ep_version").result_set
    return {"nodes": nodes, "edges": edges,
            "ep_version": tuple(epochs[0]) if epochs else ()}


def _assert_untouched(before: dict, after: dict) -> None:
    # ``repr`` makes this a byte-level comparison of the captured values, not a
    # tolerance-based one: the issue's check says "byte-identical".
    assert repr(before) == repr(after), (
        "a scenario wrote persisted EP state; first difference at "
        + _first_difference(before, after)
    )


def _first_difference(before: dict, after: dict) -> str:
    for section in ("nodes", "edges"):
        b, a = before[section], after[section]
        for key in sorted(set(b) | set(a)):
            if repr(b.get(key)) != repr(a.get(key)):
                return f"{section}[{key!r}]: {b.get(key)!r} -> {a.get(key)!r}"
    if repr(before["ep_version"]) != repr(after["ep_version"]):
        return f"ep_version: {before['ep_version']!r} -> {after['ep_version']!r}"
    return "<unknown>"


def _baseline_evidence(proj) -> dict:
    """The SDK's canonical ``run(evidence=…)`` hydration for baselines."""
    rows = proj.g.ro_query(
        "MATCH (n:Point) WHERE n.baseline_set = true AND n.ep_alpha IS NOT NULL "
        "RETURN n.id, n.ep_alpha, n.ep_beta"
    ).result_set
    return {r[0]: (float(r[1]), float(r[2])) for r in rows}


def _open(sdk_factory):
    sdk = sdk_factory()
    proj = sdk._get_proj()
    ids = _build_graph(proj)
    ep = TortoiseEP(proj, damping=0.5, n_quad=12, max_iter=50, tol=1e-6)
    return sdk, proj, ep, ids


# ── 1. The scenario writes nothing ───────────────────────────────


def test_a_scenario_writes_no_persisted_state(sdk_factory):
    sdk, proj, ep, ids = _open(sdk_factory)
    try:
        before = _persisted_state(proj)
        result = ep.scenario([ids["mid"], ids["dft"]])
        after = _persisted_state(proj)

        _assert_untouched(before, after)
        # A vacuous PASS would be "no writes because nothing was computed".
        assert result["nodes"], "the scenario computed nothing"
        assert result["basis"]["factors"] >= 3
        assert ids["mid"] in result["nodes"]
        assert ids["dft"] in result["nodes"]
    finally:
        sdk.close()


def test_a_scenario_emits_no_journal_record(sdk_factory):
    """No journal record — the OUTCOME, pinned against a future emit path.

    ⚠️ The mechanism is STRUCTURAL, not the emitter's absence: `_load_cache`
    always creates `_node_cache`/`_msg_cache`/`_back_cache`, and
    `_write_node`/`_write_message`/`_write_back_message` return from their cache
    branch BEFORE any emit, while `_flush_cache` is never called by this arm. So
    a scenario journals nothing even when handed an emitter (measured: forcing
    the sibling to inherit the caller's emitter still passes this test). The test
    therefore does not prove `emit=None`; it pins the end-to-end property, so a
    future change that adds an emit path ahead of the cache branch reds here.
    """
    sdk, proj, _unused, ids = _open(sdk_factory)
    recorded: list = []
    ep = TortoiseEP(proj, damping=0.5, n_quad=12, max_iter=50, tol=1e-6,
                    emit=lambda *a, **kw: recorded.append((a, kw)))
    try:
        ep.scenario([ids["mid"], ids["dft"]])
        assert recorded == [], f"scenario journaled {recorded!r}"
    finally:
        sdk.close()


def test_a_scenario_leaves_the_dirty_flags_and_epoch_alone(sdk_factory):
    sdk, proj, ep, ids = _open(sdk_factory)
    try:
        before = _persisted_state(proj)
        # ⛔ The fixture CARRIES both, so these assertions can fail: a non-zero
        # epoch and two dirty nodes. Asserting the values, not just their
        # stability, is what stops "read nothing and report its default" from
        # satisfying the run-stability claim below.
        assert before["ep_version"] == (_FIXTURE_EPOCH,), before["ep_version"]
        assert before["nodes"][ids["mid"]][5] is True
        assert before["nodes"][ids["other"]][5] is True
        ep.scenario([ids["mid"], ids["dft"]])
        after = _persisted_state(proj)
        assert before["ep_version"] == after["ep_version"]
        for nid, row in after["nodes"].items():
            # ep_dirty / ep_dirty_at are positions 5 and 6 of the capture.
            assert row[5] == before["nodes"][nid][5], nid
            assert row[6] == before["nodes"][nid][6], nid
    finally:
        sdk.close()


# ── 2b. The out-of-scope control arm is never reached ────────────


def test_the_out_of_scope_arm_is_never_reached(sdk_factory):
    """FAR/OP4 are the control arm: the scenario must not even reach them.

    `_build_graph`'s own docstring claims this, so it is asserted rather than
    left as prose: the arm sits one hop past a CLAMPED boundary, and a clamp
    that silently expanded into it would still return plausible interior
    numbers. OTHER, by contrast, is a factor participant, so it MUST appear as
    a boundary id and must never be recomputed as interior.
    """
    sdk, _proj, ep, ids = _open(sdk_factory)
    try:
        result = ep.scenario([ids["mid"], ids["dft"]])
        assert ids["far"] not in result["nodes"]
        assert ids["far"] not in result["boundary"]["ids"]
        assert ids["op4"] not in {
            f.get("operator_id") for f in result["skipped_factors"]
        }, "an out-of-scope operator was assembled into the scenario"
        assert ids["other"] in result["boundary"]["ids"]
        assert ids["other"] not in result["nodes"]
    finally:
        sdk.close()


def test_a_scenario_does_not_disturb_the_global_rng(sdk_factory):
    """``run()`` shuffles the module-global stream; the arm must not."""
    sdk, _proj, ep, ids = _open(sdk_factory)
    try:
        random.seed(1234)
        state = random.getstate()
        ep.scenario([ids["mid"], ids["dft"]])
        assert random.getstate() == state, (
            "scenario consumed the module-global RNG, so a following run() "
            "would draw a different factor order"
        )
    finally:
        sdk.close()


# ── 2. Repeatability: a second scenario is unaffected by the first ──


def test_a_second_scenario_is_unaffected_by_the_first(sdk_factory):
    sdk, proj, ep, ids = _open(sdk_factory)
    try:
        before = _persisted_state(proj)
        first = ep.scenario([ids["mid"], ids["dft"]])
        second = ep.scenario([ids["mid"], ids["dft"]])
        after = _persisted_state(proj)

        assert repr(first["nodes"]) == repr(second["nodes"])
        assert first["iterations"] == second["iterations"]
        assert first["converged"] == second["converged"]
        assert first["boundary"] == second["boundary"]
        _assert_untouched(before, after)
    finally:
        sdk.close()


def test_two_nested_scopes_clamp_each_other_and_stay_deterministic(
        sdk_factory):
    """MID and DFT are each other's CLAMPED BOUNDARY — they are NOT disjoint.

    `scenario([dft])` derives its participants from OP2 (MID, DFT), so MID is a
    clamped boundary of that scope; `scenario([mid])` derives them from
    OP1/OP2/OP3, so DFT is a clamped boundary of that one. Neither is
    recomputed, and neither run persists anything that could seed the other —
    which is the property this test establishes, and it is NOT the stronger
    "independent scopes" reading the old name implied.
    """
    sdk, proj, ep, ids = _open(sdk_factory)
    try:
        before = _persisted_state(proj)
        dft_only = ep.scenario([ids["dft"]])
        # The structural claim, asserted rather than assumed.
        assert ids["mid"] in dft_only["boundary"]["ids"]
        assert ids["mid"] not in dft_only["nodes"]

        mid_scope = ep.scenario([ids["mid"]])
        assert ids["dft"] in mid_scope["boundary"]["ids"]
        assert ids["dft"] not in mid_scope["nodes"]

        dft_again = ep.scenario([ids["dft"]])
        _assert_untouched(before, _persisted_state(proj))

        # Both scopes reach MID's factors, so both are non-vacuous...
        assert mid_scope["nodes"], "MID scope computed nothing"
        # ...and the draft's number is identical before and after the MID run,
        # which is only true because MID's run persisted nothing to seed it.
        assert (repr(dft_only["nodes"][ids["dft"]])
                == repr(dft_again["nodes"][ids["dft"]]))
    finally:
        sdk.close()


# ── 3. An ordinary run() is exactly as it would have been ────────


def test_an_ordinary_run_after_a_scenario_matches_a_twin_that_never_saw_one(
        sdk_factory):
    """The 'behaves exactly as before the feature existed' arm of the check.

    Two graphs with IDENTICAL ids (separate namespaces): the control never calls
    ``scenario``. ``random.seed`` makes ``run()``'s global shuffle sequence
    comparable, so any perturbation — a persisted write, a leaked cache, a
    consumed RNG draw — shows up as a difference.
    """
    sdk_a = sdk_factory()
    sdk_b = sdk_factory()
    try:
        proj_a, proj_b = sdk_a._get_proj(), sdk_b._get_proj()
        ids_a = _build_graph(proj_a)
        ids_b = _build_graph(proj_b)

        ep_a = TortoiseEP(proj_a, damping=0.5, n_quad=12, max_iter=50, tol=1e-6)
        ep_b = TortoiseEP(proj_b, damping=0.5, n_quad=12, max_iter=50, tol=1e-6)

        # A saw the scenario first; B is the control.
        ep_a.scenario([ids_a["mid"], ids_a["dft"]])

        random.seed(7)
        run_a = ep_a.run([ids_a["mid"]], max_hops=2,
                         evidence=_baseline_evidence(proj_a))
        random.seed(7)
        run_b = ep_b.run([ids_b["mid"]], max_hops=2,
                         evidence=_baseline_evidence(proj_b))

        assert run_a == run_b, (
            f"run() after a scenario returned {run_a!r}, the control "
            f"(never-scenario) graph returned {run_b!r}"
        )
        assert repr(_persisted_state(proj_a)) == repr(_persisted_state(proj_b)), (
            "run() after a scenario persisted a different state than the "
            "control graph\n" + _first_difference(_persisted_state(proj_b),
                                                  _persisted_state(proj_a))
        )
    finally:
        sdk_a.close()
        sdk_b.close()


# ── 4. The boundary is clamped, not cut ──────────────────────────


def test_moving_the_boundary_belief_moves_the_interior_result(sdk_factory):
    """A silent cut (drop out-of-scope factors) would read as 'no evidence'
    and the result would not depend on BND's committed belief at all."""
    sdk, proj, ep, ids = _open(sdk_factory)
    try:
        strong = ep.scenario([ids["mid"], ids["dft"]])
        strong_mid = strong["nodes"][ids["mid"]]["confidence"]
        strong_dft = strong["nodes"][ids["dft"]]["confidence"]

        _set_committed_belief(proj, ids["bnd"], 1.0, 9.0)  # now negative
        weak = ep.scenario([ids["mid"], ids["dft"]])
        weak_mid = weak["nodes"][ids["mid"]]["confidence"]
        weak_dft = weak["nodes"][ids["dft"]]["confidence"]

        # Under v3.47 P5 (support only lifts; weakening a supporter removes lift
        # rather than dragging below 50%), moving BND from 0.90 to 0.10 lowers
        # MID while keeping MID >= its baseline (never inverting support into attack).
        assert strong_mid > weak_mid >= 0.5, (
            f"interior did not follow the boundary: strong={strong_mid}, "
            f"weak={weak_mid}"
        )
        assert strong_dft > weak_dft, (strong_dft, weak_dft)
        # The boundary is reported, and the interior is NOT the boundary — the
        # clamp holds it still rather than letting the scope adopt its value.
        assert ids["bnd"] in strong["boundary"]["ids"]
        assert ids["bnd"] not in strong["nodes"]
    finally:
        sdk.close()


def test_the_boundary_is_never_recomputed(sdk_factory):
    """Clamped means the boundary's own number cannot move DURING the solve.

    ⚠️ On its own this test cannot distinguish a CLAMPED boundary from a
    DROPPED one: it re-reads `scn-bnd` from the graph, which the no-writes test
    already guarantees for every node.
    `test_the_boundary_clamp_reads_the_posterior_not_the_prior` is the one that
    fails if the clamp is removed.
    """
    sdk, proj, ep, ids = _open(sdk_factory)
    try:
        before = proj.g.ro_query(
            "MATCH (n:Point {id:$id}) RETURN n.ep_alpha, n.ep_beta",
            params={"id": ids["bnd"]},
        ).result_set[0]
        ep.scenario([ids["mid"]])
        after = proj.g.ro_query(
            "MATCH (n:Point {id:$id}) RETURN n.ep_alpha, n.ep_beta",
            params={"id": ids["bnd"]},
        ).result_set[0]
        assert tuple(before) == tuple(after)
    finally:
        sdk.close()


# ── 4b. Constructor evidence survives a NON-EMPTY baseline map ────


def test_constructor_evidence_survives_a_scope_that_also_holds_a_baseline(
        sdk_factory):
    """Evidence `run()` honours must reach the arm even when a baseline is in scope.

    `test_fixed_evidence_priors_reach_the_scenario` pins the plain case, and that
    case passes on an arm which merely forwards the sibling's evidence map,
    because the prior map the recompute hands `_update_claim_posterior` is EMPTY
    there and `(run_evidence or self._evidence)` falls through to the
    constructor map by accident. Put a `baseline_set` node in the SAME scope and
    that map is non-empty, the `or` short-circuits, and a constructor prior on a
    sibling INTERIOR node is dropped again — silently, with `run()` still
    honouring it.

    This is the case that distinguishes "forwarded" from "merged", and it reds
    on a forwarding-only arm.
    """
    sdk, proj, _unused, ids = _open(sdk_factory)
    try:
        # `scn-bnd` is `baseline_set`, so it is an immutable prior and lands in
        # the recompute's baseline map as soon as it is inside the scope.
        scope = [ids["bnd"], ids["mid"]]
        plain = TortoiseEP(proj, damping=0.5, n_quad=12, max_iter=50, tol=1e-6)
        with_ev = TortoiseEP(proj, damping=0.5, n_quad=12, max_iter=50, tol=1e-6,
                             evidence={ids["mid"]: (40.0, 1.0)})

        before = _persisted_state(proj)
        a = plain.scenario(scope)["nodes"][ids["mid"]]
        b = with_ev.scenario(scope)["nodes"][ids["mid"]]
        _assert_untouched(before, _persisted_state(proj))

        assert a["alpha"] != b["alpha"], (
            "a constructor-supplied prior was dropped because the scope also "
            "carried a baseline prior: the baseline map is non-empty, so the "
            "constructor map never reached the calculation "
            f"({a['alpha']!r} == {b['alpha']!r}) while run() honours it")
        assert b["draft"] is False
    finally:
        sdk.close()


# ── 4c. On a key collision the CONSTRUCTOR prior wins, per _hydrate_evidence ──


def test_constructor_evidence_beats_a_baseline_on_a_key_collision(sdk_factory):
    """The SDK's canonical hydration lets a CONSTRUCTOR prior beat a baseline.

    Authority is the code, not either reading of `run()`: `_hydrate_evidence`
    (sdk.py:42673) loads the graph's `baseline_set=true` rows with
    `if pid not in self._evidence`, so a persisted baseline only fills claims the
    CONSTRUCTOR did not already name. The scenario merge must use that same
    precedence, or one engine reports two numbers for one belief.

    ⚠️ A review round argued the opposite from `run_evidence.update(evidence)`.
    That is true of an EXPLICIT call-level `evidence=` argument and false of the
    canonical path, and the scenario arm mirrors the canonical path. This test is
    the written falsifier for that reading, so the question is not re-litigated a
    third time.
    """
    sdk, proj, _unused, ids = _open(sdk_factory)
    try:
        # `scn-bnd` is baseline_set at (9,1). Give an engine a CONTRADICTING
        # constructor prior on the SAME claim, and put that claim in the scope so
        # the collision is reachable at all.
        baseline_only = TortoiseEP(proj, damping=0.5, n_quad=12,
                                   max_iter=50, tol=1e-6)
        contradicted = TortoiseEP(proj, damping=0.5, n_quad=12,
                                  max_iter=50, tol=1e-6,
                                  evidence={ids["bnd"]: (40.0, 1.0)})
        scope = [ids["bnd"], ids["mid"]]
        a = baseline_only.scenario(scope)["nodes"][ids["mid"]]["alpha"]
        b = contradicted.scenario(scope)["nodes"][ids["mid"]]["alpha"]
        assert a != pytest.approx(b, abs=1e-9), (
            "the committed baseline OVERRODE constructor evidence on a key "
            "collision, but `_hydrate_evidence` only fills claims the "
            "constructor did not already name — so the arm disagrees with the "
            f"SDK's canonical path: baseline_only={a!r} contradicted={b!r}")
    finally:
        sdk.close()


# ── 5. Drafts participate, and are marked ────────────────────────


def test_a_draft_participates_and_is_marked(sdk_factory):
    sdk, proj, ep, ids = _open(sdk_factory)
    try:
        result = ep.scenario([ids["mid"], ids["dft"]])
        dft = result["nodes"][ids["dft"]]
        assert dft["draft"] is True
        assert dft["basis"] == "scenario"
        # Supported by MID, which is itself supported by BND: clearly above the
        # uniform prior a draft starts from.
        assert dft["confidence"] > 0.5, dft
        # ...and the draft's belief still exists nowhere but the result dict.
        rows = proj.g.ro_query(
            "MATCH (n:Point {id:$id}) RETURN n.confidence, n.posterior_alpha",
            params={"id": ids["dft"]},
        ).result_set
        assert rows and rows[0][0] is None and rows[0][1] is None
    finally:
        sdk.close()


# ── 6. Baselines stay immutable priors ───────────────────────────


def test_an_isolated_baseline_keeps_its_prior(sdk_factory):
    """Without re-applying baseline priors as evidence, the solve would
    recompute the node from messages alone and report Beta(1,1) = 0.5."""
    sdk, _proj, ep, ids = _open(sdk_factory)
    try:
        result = ep.scenario([ids["iso"]])
        conf = result["nodes"][ids["iso"]]["confidence"]
        assert conf == pytest.approx(7.0 / 8.0, abs=1e-9), conf
    finally:
        sdk.close()


def test_a_baseline_that_a_factor_really_messages_keeps_its_prior(sdk_factory):
    """The baseline re-application is DISCRIMINATING, not redundant.

    A baseline inside the recompute is seeded as evidence, so the factor's
    message is ADDED to its prior. Without that re-application the node is
    rebuilt from its messages alone. ⛔ MEASURED on this fixture (two
    `baseline_set` claims at (9,1), an `IMPL` operator at weight 8, scope
    `[b0, b1]`, `n_quad=12`, `damping=0.5`): with the priors re-applied
    `alpha = 9.3369`; with `prior_evidence` reduced to the constructor map
    alone, `alpha = 1.2628` — the reviewer's figure. The isolated-baseline test
    above cannot see this: an isolated baseline is never messaged, so both
    arms report (7,1) and the mechanism has zero coverage. The boundary clamp
    cannot see it either, because a clamped boundary is not recomputed.
    """
    sdk = sdk_factory()
    try:
        proj = sdk._get_proj()
        proj.g._query(
            "UNWIND $rows AS r CREATE (n:Point {id:r.id, status:'live', "
            "ep_alpha:r.a, ep_beta:r.b, posterior_alpha:r.a, "
            "posterior_beta:r.b, confidence:r.a/(r.a+r.b), "
            "baseline_set:r.base})",
            params={"rows": [
                {"id": "scn-b0", "a": 9.0, "b": 1.0, "base": True},
                {"id": "scn-b1", "a": 9.0, "b": 1.0, "base": True},
                {"id": "scn-bop", "a": 1.0, "b": 1.0, "base": False},
            ]},
        )
        proj.g._query(
            "MATCH (o:Point {id:'scn-bop'}), (a:Point {id:'scn-b0'}), "
            "      (b:Point {id:'scn-b1'}) "
            "SET o.op_type='IMPL', o.is_operator=true, "
            "    o.direction='bidirectional', o.weight=8.0 "
            "CREATE (o)-[:IMPL {idx:0}]->(a), (o)-[:IMPL {idx:1}]->(b)"
        )
        ep = TortoiseEP(proj, damping=0.5, n_quad=12, max_iter=50, tol=1e-6)
        nodes = ep.scenario(["scn-b0", "scn-b1"])["nodes"]
        for cid in ("scn-b0", "scn-b1"):
            # `scenario`, not `scenario-committed`: the factor DID reach it, so
            # the dropped prior would change the answer (1.2628).
            assert nodes[cid]["basis"] == "scenario", nodes[cid]
            assert nodes[cid]["alpha"] > 5.0, (
                "the baseline prior was not re-applied: alpha collapsed to the "
                f"message-only rebuild (measured 1.2628 without it): {nodes[cid]!r}"
            )
    finally:
        sdk.close()


def test_the_delivery_test_is_classified_on_the_operand_scale():
    """A null message is not a delivery just because the node has since collapsed.

    ⛔ The residue is produced by a subtraction at the node's magnitude IN THAT
    PASS, and damping carries the previous pass's value forward, so classifying
    the damped value against the node cache's CURRENT magnitude is unsound: after
    a collapse the node reads near (1,1) and a residue from a `(501,1)` pass
    (`6.7e-9`, measured) clears a `1e-9` floor it should fail by ~40x. The
    scale is therefore passed from the operands the caller actually used.

    This pins the CONTRACT at its smallest surface. The end-to-end shape is
    environment-dependent (it needs two passes with a collapse between them);
    the classifier is where the two values can be shown side by side.
    """
    from tortoise.ep import TortoiseEP as _EP

    ep = _EP.__new__(_EP)
    ep._node_cache = {"scn-c": (1.0, 1.0)}      # post-collapse magnitude
    ep._scenario_touched = set()
    # The residue a `(501,1)` node leaves: below its own floor (5.0e-7)...
    assert ep._message_informs("scn-c", 6.7e-9, 0.0, scale=501.0) is False
    # ...and above the collapsed node's floor, which is the trap this closes.
    assert ep._message_informs("scn-c", 6.7e-9, 0.0) is True
    # A real message still classifies as one at either scale.
    assert ep._message_informs("scn-c", 1.0, 0.0, scale=501.0) is True


def test_every_factor_path_hands_the_delivery_test_its_operands(sdk_factory,
                                                                monkeypatch):
    """The `raw=`/`scale=` plumbing itself is graded, not just the classifier.

    ⛔ Deleting both kwargs from the call sites left the suite green before this
    test (measured: 42 passed, identical to the unmutated run), because the
    classifier's unit test calls `_message_informs` directly and no scenario run
    inspected what `_write_message`/`_write_back_message` actually received.
    A delivery classified on the cache fallback is the fabrication class the
    operand scale exists to close, so "every pass-time caller passes the
    operands" is asserted here, on the real call paths.

    A CLEAR — the `(0.0, 0.0)` write that holds a `->` / `<-` direction — is
    exempt: it has no subtraction behind it and classifies as null either way.
    """
    from tortoise.ep import TortoiseEP as _EP

    seen: list[tuple[tuple[float, float], object, object]] = []
    for name in ("_write_message", "_write_back_message"):
        orig = getattr(_EP, name)

        def spy(self, *args, _orig=orig, **kwargs):
            # (msg, raw, scale) — positional are msg plus rel_type/labels.
            msg = (args[2], args[3])
            seen.append((msg, kwargs.get("raw"), kwargs.get("scale")))
            return _orig(self, *args, **kwargs)

        monkeypatch.setattr(_EP, name, spy)

    sdk = sdk_factory()
    try:
        proj = sdk._get_proj()
        ids = _build_graph(proj)
        ep = TortoiseEP(proj, damping=0.5, n_quad=12, max_iter=50, tol=1e-6)
        result = ep.scenario([ids["mid"], ids["dft"]])
        assert result["nodes"], "the scenario computed nothing"
    finally:
        sdk.close()

    delivered = [c for c in seen if c[0] != (0.0, 0.0)]
    assert delivered, f"no non-clear message was written at all: {seen!r}"
    missing = [c for c in delivered if c[1] is None or c[2] is None]
    assert not missing, (
        "a factor path classified a delivery WITHOUT the operand scale, so it "
        f"fell back to the live node magnitude: {missing!r}")


def test_the_pin_is_seeded_before_the_first_factor_pass(sdk_factory):
    """Reported == propagated from iteration ONE, not from iteration two.

    ⛔ The in-loop re-pin runs after a posterior update, so iteration 1's factor
    pass derives its messages from `_load_cache`'s `ep_alpha/ep_beta` while the
    arm REPORTS the posterior-first value (`_read_committed_beliefs`). Where the
    two differ, the same question has two answers. MEASURED pre-fix on this
    shape (`B` `ep=(9,1)`, `posterior=(1,9)`, one `IMPL direction='->'` B->T):

        scenario([B, T], max_iter=1) -> B 0.100 "scenario-committed", T 0.5867159
        scenario([T],    max_iter=1) -> T 0.4132841  (B clamped to that same 0.1)

    — 0.173 apart. Both converge, so the defect is the first-iteration lag, not
    the fixpoint.
    """
    sdk = sdk_factory()
    try:
        proj = sdk._get_proj()
        proj.g._query(
            "UNWIND $rows AS r CREATE (n:Point {id:r.id, status:'live', "
            "ep_alpha:r.ea, ep_beta:r.eb, posterior_alpha:r.pa, "
            "posterior_beta:r.pb, confidence:r.pa/(r.pa+r.pb), "
            "baseline_set:false})",
            params={"rows": [
                # The two views DISAGREE — that is the whole point of the shape.
                {"id": "scn-lag-b", "ea": 9.0, "eb": 1.0, "pa": 1.0, "pb": 9.0},
                {"id": "scn-lag-t", "ea": 1.0, "eb": 1.0, "pa": 1.0, "pb": 1.0},
                {"id": "scn-lag-op", "ea": 1.0, "eb": 1.0, "pa": 1.0, "pb": 1.0},
            ]},
        )
        proj.g._query(
            "MATCH (o:Point {id:'scn-lag-op'}), (a:Point {id:'scn-lag-b'}), "
            "      (b:Point {id:'scn-lag-t'}) "
            "SET o.op_type='IMPL', o.is_operator=true, o.direction='->' "
            "CREATE (o)-[:IMPL {idx:0}]->(a), (o)-[:IMPL {idx:1}]->(b)"
        )
        for it in (1, 2, 50):
            ep = TortoiseEP(proj, damping=0.5, n_quad=12, max_iter=it, tol=1e-6)
            both = ep.scenario(["scn-lag-b", "scn-lag-t"])["nodes"]
            alone = ep.scenario(["scn-lag-t"])["nodes"]
            assert both["scn-lag-b"]["basis"] == "scenario-committed", both
            assert both["scn-lag-t"]["alpha"] == pytest.approx(
                alone["scn-lag-t"]["alpha"], rel=1e-6, abs=1e-9), (
                f"max_iter={it}: the reported option and the propagated one "
                f"disagree — in scope {both['scn-lag-t']['alpha']!r} vs clamped "
                f"{alone['scn-lag-t']['alpha']!r}")
    finally:
        sdk.close()


def test_the_back_message_path_is_spied_too(sdk_factory, monkeypatch):
    """The `raw=`/`scale=` plumbing on the DIRECT-edge back path.

    ⛔ `_build_graph` has only operator-mediated factors, so `direct` is never
    true there and `_write_back_message` is never called: a spy over that
    fixture reports zero back-message calls and deleting the back path's kwargs
    leaves the suite green (measured, 44 passed). A direct edge is what makes
    the arm take that call site at all.
    """
    from tortoise.ep import TortoiseEP as _EP

    seen: list[tuple[str, tuple[float, float], object, object]] = []
    for name in ("_write_message", "_write_back_message"):
        orig = getattr(_EP, name)

        def spy(self, *args, _orig=orig, _name=name, **kwargs):
            seen.append((_name, (args[2], args[3]),
                         kwargs.get("raw"), kwargs.get("scale")))
            return _orig(self, *args, **kwargs)

        monkeypatch.setattr(_EP, name, spy)

    sdk = sdk_factory()
    try:
        proj = sdk._get_proj()
        proj.g._query(
            "UNWIND $rows AS r CREATE (n:Point {id:r.id, status:'live', "
            "ep_alpha:r.a, ep_beta:r.b, posterior_alpha:r.a, "
            "posterior_beta:r.b, confidence:r.a/(r.a+r.b), baseline_set:false})",
            params={"rows": [{"id": "scn-d-s", "a": 1.0, "b": 9.0},
                             {"id": "scn-d-t", "a": 1.0, "b": 1.0}]},
        )
        # A DIRECT edge: no operator node between them, direction '<-' so the
        # source receives the back-message.
        proj.g._query(
            "MATCH (a:Point {id:'scn-d-s'}), (b:Point {id:'scn-d-t'}) "
            "CREATE (a)-[:IMPL {idx:0, weight: 1.0, direction: '<-'}]->(b)"
        )
        ep = TortoiseEP(proj, damping=0.5, n_quad=12, max_iter=5, tol=1e-6)
        assert ep.scenario(["scn-d-s", "scn-d-t"])["nodes"]
    finally:
        sdk.close()

    names = {c[0] for c in seen if c[1] != (0.0, 0.0)}
    assert "_write_back_message" in names, (
        f"the direct-edge back path was never spied — this test would pass with "
        f"its plumbing deleted: {sorted(names)}")
    missing = [c for c in seen if c[1] != (0.0, 0.0)
               and (c[2] is None or c[3] is None)]
    assert not missing, f"a path classified a delivery without its operands: {missing!r}"


def test_the_operand_scale_register_is_keyed_by_operator(sdk_factory, monkeypatch):
    """An n-ary write classifies with ITS OWN operator's operand scale.

    ⛔ `_pass_scales` is reset per PASS, not per factor, so a claim-only key lets
    an EARLIER operator in the same pass contribute the magnitude that a later
    n-ary factor's write is then classified against — the same class of
    wrong-magnitude read (#15199) one level up. This pins BOTH halves of the KEY:
    the WRITE side (every entry is recorded under `(op_id, claim)`, never a bare
    claim) and the READ side (the n-ary write classifies with the register entry,
    not with the `max(|ea|, |eb|, 1.0)` fallback).

    ⛔ The read half is only visible when the two candidate values DIFFER. The
    register seeds at 1.0 and the fallback floors at 1.0, so on an all-(1,1)
    graph both sides collapse to exactly 1.0 and `scale == own_entry` holds no
    matter which key the reader used — the guard then pins nothing (#15201
    review, P1). Committing OTHER to Beta(9,1) gives it natural parameters of
    magnitude 8, so the register entry is ~8 while the fallback stays at its 1.0
    floor, and a reader reverted to the claim-only key reds.

    ⛔ The equality is asserted ONLY for calls made from `_update_nary_factor`.
    The per-pair writes from `_update_factor` legitimately pass their OWN pair's
    scale, which can be smaller than the cross-pair `max()` the register holds —
    asserting equality there would be false.
    """
    sdk = sdk_factory()
    try:
        proj = sdk._get_proj()
        ids = _build_graph(proj)
        # Commit OTHER so its operand scale exceeds the register's 1.0 floor and
        # the fallback's 1.0 floor — without this the two sides coincide and the
        # assertion below cannot tell the key shapes apart.
        proj.g._query(
            "MATCH (n:Point {id:'scn-other'}) "
            "SET n.ep_alpha=9.0, n.ep_beta=1.0"
        )
        # Two operators over MID in ONE pass: `scn-op1` is binary (BND->MID) and
        # `scn-op5` is n-ary (MID -> DF, OTHER), so MID is written by both.
        proj.g._query(
            "MATCH (a:Point {id:$mid}), (b:Point {id:$dft}), (c:Point {id:$other}) "
            "CREATE (o:Point {id:'scn-op5', op_type:'IMPL', is_operator:true, "
            "                          direction:'bidirectional', status:'live'}) "
            "CREATE (o)-[:IMPL {idx:0}]->(a), (o)-[:IMPL {idx:1}]->(b), "
            "       (o)-[:IMPL {idx:2}]->(c)",
            params={"mid": ids["mid"], "dft": ids["dft"], "other": ids["other"]},
        )
        seen: list[tuple[str, object, object, object, str]] = []
        from tortoise.ep import TortoiseEP as _EP
        orig = _EP._write_message

        def spy(self, op_id, claim_id, ma, mb, rel_type="IMPL", raw=None,
                scale=None):
            if op_id == "scn-op5":
                # The register entry the write MUST have used, read under the
                # key the fix introduced. A claim-only key makes this `None`
                # while `scale` still holds something — the difference the
                # assertion below reds on.
                reg = getattr(self, "_pass_scales", None) or {}
                caller = sys._getframe(1).f_code.co_name
                seen.append((claim_id, scale, reg.get((op_id, claim_id)),
                             reg.get(claim_id), caller))
            return orig(self, op_id, claim_id, ma, mb, rel_type,
                        raw=raw, scale=scale)

        monkeypatch.setattr(_EP, "_write_message", spy)
        ep = TortoiseEP(proj, damping=0.5, n_quad=12, max_iter=3, tol=1e-6)
        ep.scenario([ids["mid"], ids["dft"], ids["other"]])
        assert seen, "the n-ary operator wrote nothing — the shape is wrong"
        nary = [e for e in seen if e[4] == "_update_nary_factor"]
        assert nary, (
            "no write originated in `_update_nary_factor` — the register-read "
            f"path was never exercised (callers seen: {sorted({e[4] for e in seen})})")
        for claim_id, _scale, _own_entry, bare_entry, _caller in seen:
            # The WRITE half: the register must only ever hold (operator, claim)
            # keys, so a bare entry here means the key shape regressed.
            assert bare_entry is None, (
                f"{claim_id}: the register holds a BARE claim-only key "
                f"({bare_entry!r}) — the writer reverted to the claim-only shape")
        for claim_id, scale, own_entry, _bare, _caller in nary:
            assert scale is not None, (claim_id, scale)
            assert own_entry is not None, (
                f"{claim_id}: no (op_id, claim) entry in the register — the "
                f"n-ary write classified on something else")
            assert scale == own_entry, (
                f"{claim_id}: n-ary write classified with {scale!r} but this "
                f"operator's own recorded scale is {own_entry!r} — the reader "
                f"did not use the (op_id, claim) key")
        # ⛔ Without this the equality above is vacuous: with every scale at the
        # 1.0 floor, the register entry and the max(...) fallback are the SAME
        # number, so a reverted reader passes too (#15201 review, P1).
        assert any(e[2] is not None and e[2] > 1.0 for e in nary), (
            "no n-ary operand scale exceeded 1.0, so the register entry and the "
            "reader's max(...) fallback coincide and this test cannot tell the "
            "two key shapes apart (see the OTHER ep commitment above)")
    finally:
        sdk.close()


# ── 7. Honest reporting ──────────────────────────────────────────


def test_unresolved_scope_ids_are_reported_not_dropped(sdk_factory):
    sdk, _proj, ep, ids = _open(sdk_factory)
    try:
        result = ep.scenario([ids["mid"], "scn-does-not-exist"])
        assert "scn-does-not-exist" in result["unresolved"]
        assert "scn-does-not-exist" not in result["nodes"]
        # A scope that resolves to nothing is converged, not a failed solve.
        empty = ep.scenario(["scn-does-not-exist"])
        assert empty["nodes"] == {}
        assert empty["converged"] is True
        assert empty["iterations"] == 0
    finally:
        sdk.close()


def test_the_basis_carries_the_epoch_and_its_stability(sdk_factory):
    sdk, _proj, ep, ids = _open(sdk_factory)
    try:
        result = ep.scenario([ids["mid"]])
        basis = result["basis"]
        assert basis["kind"] == "scenario"
        assert basis["boundary"] == TortoiseEP.SCENARIO_BOUNDARY_MODE
        # ⛔ BY VALUE, not just stable-vs-itself: the fixture sets the epoch to
        # `_FIXTURE_EPOCH`, so "carries the epoch it read" is falsifiable. An
        # arm that never read `:EpMeta` would report 0 and still satisfy
        # `ep_version == ep_version_after`.
        assert basis["ep_version"] == _FIXTURE_EPOCH
        assert basis["ep_version_after"] == _FIXTURE_EPOCH
        assert basis["ep_version"] == basis["ep_version_after"]
        assert basis["ep_version_stable"] is True
        assert basis["scope_key"]
        assert basis["approximation"] == TortoiseEP.SCENARIO_APPROXIMATION
        assert result["truncated"] is False
    finally:
        sdk.close()


def test_an_empty_scope_is_a_no_op(sdk_factory):
    sdk, proj, ep, _ids = _open(sdk_factory)
    try:
        before = _persisted_state(proj)
        result = ep.scenario([], max_iter=3, tol=0.5)
        assert result["nodes"] == {}
        assert result["iterations"] == 0
        assert result["truncated"] is False
        # ⛔ The basis reports the limits the caller PASSED, not the engine's
        # defaults: it is the key an S9 reuse cache is built from, and the
        # non-empty path already reports the resolved arguments.
        assert result["basis"]["max_iter"] == 3, result["basis"]
        assert result["basis"]["tol"] == pytest.approx(0.5), result["basis"]
        _assert_untouched(before, _persisted_state(proj))
    finally:
        sdk.close()


# ── 8. The two claims the review measured FALSE ──────────────────
#
# Both were shipped by the first cut of this arm and both are fixed here, so
# each gets a test that REDS on that cut: `test_..._reach_the_scenario` reds
# against `evidence=None`, and `test_the_basis_..._than_the_epoch` reds against
# `SCENARIO_APPROXIMATION`-only invalidation (an operator direction revise moved
# the answer with every field of the documented key identical).


def test_fixed_evidence_priors_reach_the_scenario(sdk_factory):
    """A prior `run()` honours must move a scenario on the SAME engine.

    ⚠️ The prior has to sit on an INTERIOR node. This pins the constructor-prior
    path only: a prior on a node OUTSIDE the scope is superseded by the boundary
    clamp, which reads that node's COMMITTED belief by design (measured: a prior
    on ``scn-other`` changes nothing, because ``scn-other`` is a clamped
    boundary participant, not because anything was dropped).
    """
    sdk, proj, _unused, ids = _open(sdk_factory)
    try:
        plain = TortoiseEP(proj, damping=0.5, n_quad=12, max_iter=50, tol=1e-6)
        with_ev = TortoiseEP(proj, damping=0.5, n_quad=12, max_iter=50, tol=1e-6,
                             evidence={ids["mid"]: (9.0, 1.0)})
        a = plain.scenario([ids["mid"]])["nodes"][ids["mid"]]["confidence"]
        b = with_ev.scenario([ids["mid"]])["nodes"][ids["mid"]]["confidence"]
        # ``scn-mid`` is IN the scope, so a fixed prior on it must reach the
        # calculation. Equality means the prior was dropped on the way to the
        # throwaway sibling (the defect this pins: the arm contradicted run()
        # about the same node).
        assert a != b, (
            "a constructor-supplied evidence prior did not reach the scenario, "
            f"so the arm contradicts run() about the same node: {a!r} == {b!r}"
        )
        # The boundary side of the same contract, stated so it cannot be
        # mistaken for the bug above: a prior OUTSIDE the scope is clamped.
        boundary_ev = TortoiseEP(proj, damping=0.5, n_quad=12, max_iter=50,
                                 tol=1e-6, evidence={ids["other"]: (9.0, 1.0)})
        c = boundary_ev.scenario([ids["mid"]])["nodes"][ids["mid"]]["confidence"]
        assert c == a, (
            "an out-of-scope prior moved the interior, which the boundary clamp "
            f"forbids: plain={a!r} boundary_ev={c!r}"
        )
    finally:
        sdk.close()


def test_the_basis_states_what_the_epoch_does_NOT_invalidate(sdk_factory):
    """The epoch is necessary, not sufficient — and the basis has to say so."""
    sdk, _proj, ep, ids = _open(sdk_factory)
    try:
        basis = ep.scenario([ids["mid"], ids["dft"]])["basis"]
        # The two components the contract names but the first cut omitted.
        assert basis["max_iter"] == 50, basis
        assert basis["tol"] == pytest.approx(1e-6), basis
        # ...and the limitation, stated rather than implied away.
        assert basis["invalidates_on"] == TortoiseEP.SCENARIO_INVALIDATES_ON
        assert (basis["does_not_invalidate_on"]
                == TortoiseEP.SCENARIO_DOES_NOT_INVALIDATE_ON)
        assert "MODEL-SHAPE" in basis["does_not_invalidate_on"]

        # The falsifier for the ORIGINAL claim, measured on this fixture: a
        # model-shape write moves the answer while every documented key field
        # stays put. This is why the basis must not claim "never stale".
        #
        # ⛔ #15691 RE-DERIVED THIS LIMB. The original example — a props-door
        # direction revise — no longer leaves the epoch alone: `_update_entity`
        # now calls `_mark_dirty` for a written record's DEPENDENT claims, so the
        # epoch CATCHES a model-shape write on anything a factor reads. The
        # surviving untracked case is a write with no dependent claim, and both
        # halves are pinned below — a product change that re-opens the wider gap,
        # or that loses the narrower one, reds here.
        before = ep.scenario([ids["mid"]])
        epoch_before = sdk._ep_epoch()
        sdk.update_knowledge(ids["op1"], direction="<-")
        after = ep.scenario([ids["mid"]])
        assert after["basis"]["ep_version"] > epoch_before, (
            "#15691: a props-door model-shape write on a record a factor reads "
            "must advance the epoch; if it stopped, the limitation text is "
            "stale and must be re-derived rather than left asserting a gap "
            "that closed")
        assert (before["nodes"][ids["mid"]]["confidence"]
                != after["nodes"][ids["mid"]]["confidence"])

        # …and the case that IS still untracked: a record that PARTICIPATES IN
        # NO FACTOR — no claim is about it AND it carries no `IMPL|NAND` edge EP
        # reads. `_update_entity` resolves its marking from the claims a record
        # supports, so with none there is nothing to dirty and the epoch stays.
        # ⛔ Participation, not label, is the boundary (#15768 review 3): a
        # non-`:Point` record joined to a claim by `IMPL|NAND` IS read by EP and
        # is still missed — the #7927 gap limb (i) of
        # `ep.SCENARIO_DOES_NOT_INVALIDATE_ON` names.
        eid = sdk._create_event("epoch-gap-15691", "meeting",
                                subject="a record no claim is about")["eventId"]
        epoch_before = sdk._ep_epoch()
        sdk.update_knowledge(eid, subject="corrected, and still nothing depends on it")
        assert sdk._ep_epoch() == epoch_before, (
            "a props-door write with NO dependent claim must stay outside the "
            "epoch — if it starts advancing it, the basis text overstates what "
            "is untracked")
    finally:
        sdk.close()


# ── 10. Two defects the THIRD review round measured ──────────────
#
# Both are on `67bb450c68a` (the tree that merged the evidence fix): an
# unconstrained committed claim was rebuilt into a fabricated uniform, and the
# empty-scope basis reported the ENGINE's limits instead of the call's.


def test_an_isolated_committed_claim_is_not_flattened_to_uniform(sdk_factory):
    """A claim no factor constrains keeps the belief the graph commits.

    Rebuilding it from messages alone lands on Beta(1,1) = 0.5 and presents a
    fabricated uniform as the claim's belief — the #5566 drift ("recompute that
    node from empty natural parameters as Beta(1,1) and discard its persisted
    prior") this arm already refuses for `baseline_set` claims. `scn-lone` is
    committed at (9,1) with NO edge and no baseline.
    """
    sdk, _proj, ep, ids = _open(sdk_factory)
    try:
        res = ep.scenario([ids["lone"]])
        node = res["nodes"][ids["lone"]]
        assert res["basis"]["factors"] == 0, res["basis"]
        assert node["alpha"] == pytest.approx(9.0), node
        assert node["beta"] == pytest.approx(1.0), node
        assert node["confidence"] == pytest.approx(0.9), node
        # ⛔ And it must SAY it was not computed. Every node used to carry
        # `basis: "scenario"`, so a stored belief was indistinguishable from a
        # derived one and a caller flattening the result read a claim as
        # "insensitive to the scope" when it was never recomputed at all.
        assert node["basis"] == "scenario-committed", node
        # ...and an explicit prior still OUTRANKS the committed fallback, so the
        # fallback cannot masquerade as evidence the caller did not supply.
        higher = TortoiseEP(_proj, damping=0.5, n_quad=12, max_iter=50, tol=1e-6,
                            evidence={ids["lone"]: (1.0, 9.0)})
        assert higher.scenario([ids["lone"]])["nodes"][ids["lone"]][
            "confidence"] == pytest.approx(0.1)
    finally:
        sdk.close()


def test_the_empty_scope_basis_reports_the_limits_this_call_ran_under(sdk_factory):
    """The basis must state the limits PASSED, not the engine's defaults."""
    sdk, _proj, ep, ids = _open(sdk_factory)
    try:
        empty = ep.scenario([], max_iter=5, tol=1e-2)
        assert empty["basis"]["max_iter"] == 5, empty["basis"]
        assert empty["basis"]["tol"] == pytest.approx(1e-2), empty["basis"]
        # The non-empty path already reported these; the two must agree.
        nonempty = ep.scenario([ids["mid"]], max_iter=5, tol=1e-2)
        assert nonempty["basis"]["max_iter"] == 5, nonempty["basis"]
        assert nonempty["basis"]["tol"] == pytest.approx(1e-2), nonempty["basis"]
    finally:
        sdk.close()


# ── Non-participants are reported, never computed ────────────────


def test_a_non_participating_scope_id_is_reported_not_fabricated(sdk_factory):
    """An operator-shaped node and an ENDED claim must not become computed nodes.

    `run()` never faces this decision for a caller-named id — it builds its
    working set from `_affected_claims`, which applies `_non_operator` (#9269)
    and the terminal strip (#2422). A scenario's scope is taken VERBATIM, so
    without the same check an id that merely RESOLVES is loaded and published as
    a computed node stamped `basis: "scenario"`. MEASURED before the fix: an
    `is_operator: true` scope id returned `confidence 0.5` — a claim posterior
    for a node that is not a claim — while `run()` on it reported `affected=[]`.
    """
    sdk, proj, ep, ids = _open(sdk_factory)
    try:
        # An ENDED claim carrying a committed belief of 0.8 (4.0 / 5.0).
        proj.g._query(
            "CREATE (n:Point {id:'scn-dead', is_operator:false, "
            "                 status:'superseded', ep_alpha:4.0, ep_beta:1.0, "
            "                 posterior_alpha:4.0, posterior_beta:1.0, "
            "                 baseline_set:false})"
        )
        before = _persisted_state(proj)
        result = ep.scenario([ids["op1"], "scn-dead"])
        _assert_untouched(before, _persisted_state(proj))

        # Neither is a computed node, and neither is "unresolved" — both
        # resolved fine, they are simply not participants. The scope the arm
        # answers for is empty, and it says so.
        assert result["nodes"] == {}, result["nodes"]
        assert result["scope"] == []
        assert result["unresolved"] == []
        assert set(result["non_participating"]) == {ids["op1"], "scn-dead"}
    finally:
        sdk.close()


def test_a_participating_draft_is_not_mistaken_for_a_non_participant(sdk_factory):
    """The control that keeps the participation filter honest.

    Drafts are excluded from `run()`'s DEFAULT affected set but participate in
    this arm by design, so a filter that reused the draft rule would silently
    hollow out the feature it is meant to protect.
    """
    sdk, _proj, ep, ids = _open(sdk_factory)
    try:
        result = ep.scenario([ids["mid"], ids["dft"]])
        assert ids["dft"] in result["nodes"]
        assert result["nodes"][ids["dft"]]["draft"] is True
        assert result["non_participating"] == []
    finally:
        sdk.close()


def test_an_idless_factor_input_raises_the_typed_refusal(sdk_factory):
    """`run()` raises `UnaddressableClaimError` here, so `scenario()` must too.

    A bare `TypeError: '<' not supported between instances of 'str' and
    'NoneType'` (from `sorted()` over a set holding `None`) is not a refusal: it
    carries none of the engine's diagnosis or repair recipe.
    """
    from tortoise.exceptions import UnaddressableClaimError

    sdk, proj, ep, ids = _open(sdk_factory)
    try:
        proj.g._query(
            "MATCH (s:Point {id:$sid}) "
            "CREATE (n:Point {is_operator:false, status:'live', "
            "                 ep_alpha:1.0, ep_beta:1.0}) "
            "CREATE (n)-[:IMPL {direction:'bidirectional'}]->(s)",
            params={"sid": ids["mid"]},
        )
        with pytest.raises(UnaddressableClaimError):
            ep.scenario([ids["mid"]])
    finally:
        sdk.close()


# ── The clamp is load-bearing: it reads the POSTERIOR ───────────


def test_the_boundary_clamp_reads_the_posterior_not_the_prior(sdk_factory):
    """A boundary whose `posterior_*` differs from `ep_*` must move the interior.

    `_load_cache` hydrates `ep_alpha`/`ep_beta`, but readers serve the posterior,
    so the clamp re-reads posterior-first. Every other fixture has
    `ep_* == posterior_*`, which is exactly the configuration where the two are
    indistinguishable — so the preference was unobservable and could be deleted
    with the suite green (measured: mutating `_read_committed_beliefs` to
    `return {}` left the whole file passing).
    """
    sdk, proj, ep, ids = _open(sdk_factory)
    try:
        mid, bnd = ids["mid"], ids["bnd"]
        # `scn-bnd` ships with `ep_alpha/ep_beta = (9.0, 1.0)` and NO
        # `posterior_*`, so `coalesce(posterior, ep)` reads 0.9 either way and the
        # preference is invisible. Write a posterior that DIFFERS (0.5 vs 0.9).
        proj.g._query(
            "MATCH (n:Point {id:$id}) "
            "SET n.posterior_alpha=1.0, n.posterior_beta=1.0",
            params={"id": bnd},
        )
        clamped = ep.scenario([mid])["nodes"][mid]
        # Control: with `posterior_*` absent the clamp reads `ep_*` (0.9).
        proj.g._query(
            "MATCH (n:Point {id:$id}) "
            "REMOVE n.posterior_alpha, n.posterior_beta",
            params={"id": bnd},
        )
        prior_only = ep.scenario([mid])["nodes"][mid]

        assert clamped != prior_only, (
            "the boundary clamp ignored the committed posterior — moving only "
            f"`posterior_*` on {bnd} left the interior result unchanged "
            f"({clamped!r})"
        )
        # The boundary itself is still never recomputed: clamped, not run.
        after = proj.g.ro_query(
            "MATCH (n:Point {id:$id}) RETURN n.ep_alpha, n.ep_beta",
            params={"id": bnd},
        ).result_set
        assert after == [[9.0, 1.0]], after
    finally:
        sdk.close()


def test_a_node_no_factor_writes_a_message_for_is_marked_not_computed(sdk_factory):
    """The fallback's test is "a factor WROTE a message", not "has a slot".

    Both weaker tests were measured wrong on this graph:

    * "forms no factor" — a single-input operator IS appended as a factor and
      `_update_factor` returns immediately, so the target is never recomputed;
    * "has a cache entry" — `_load_cache` manufactures a `(0.0, 0.0)` slot for
      every incoming edge via `coalesce(r.msg_alpha, 0.0)`, so a node nothing
      reached still looks messaged and comes back `0.5` stamped `"scenario"`.

    The graph below is the first shape (one input edge, so no factor to solve):
    committed `0.9` / `0.2` claims that a scenario must report, not flatten.
    """
    sdk, proj, _unused, _ids = _open(sdk_factory)
    try:
        proj.g._query(
            "CREATE (o:Point {id:'scn-opt', is_operator:false, status:'live', "
            "confidence:0.9, baseline_set:false, ep_alpha:9.0, ep_beta:1.0, "
            "posterior_alpha:9.0, posterior_beta:1.0})")
        proj.g._query(
            "CREATE (t:Point {id:'scn-out', is_operator:false, status:'live', "
            "confidence:0.2, baseline_set:false, ep_alpha:2.0, ep_beta:8.0, "
            "posterior_alpha:2.0, posterior_beta:8.0})")
        proj.g._query(
            "MATCH (t:Point {id:'scn-out'}) "
            "CREATE (op:Point {id:'scn-dir', op_type:'IMPL', is_operator:true, "
            "direction:'->', status:'live'})-[:IMPL {idx:0}]->(t)")
        ep = TortoiseEP(proj, damping=0.5, n_quad=12, max_iter=50, tol=1e-6)
        res = ep.scenario(["scn-opt", "scn-out"])
        # Neither node is reached by a factor that can move it: the operator has
        # a single input, so `_update_factor` returns without writing. Both keep
        # the belief the graph commits, and both SAY so.
        for cid, conf in (("scn-opt", 0.9), ("scn-out", 0.2)):
            node = res["nodes"][cid]
            assert node["basis"] == "scenario-committed", node
            assert node["confidence"] == pytest.approx(conf), node
        assert res["basis"]["factors"] == 1, res["basis"]
    finally:
        sdk.close()


def test_a_ZERO_ZERO_CLEAR_is_not_recorded_as_a_delivery(sdk_factory):
    """The touch record must not count a `(0,0)` CLEAR as a message reaching a node.

    `_update_nary_factor` writes `(0,0)` to an endpoint a `->` / `<-` direction
    does not reach (only where a stale message already exists), so the direction
    holds. If that write were recorded as a REACH, the endpoint would be
    classified `computed`, exempted from the committed-belief fallback, and
    rebuilt from empty natural parameters — a fabricated `Beta(1,1)` stamped
    `basis: "scenario"` for a node nothing reached.

    Pinned at the record level on purpose: the end-to-end shape reported to hit
    this (an n-ary star `->` source) did NOT reproduce on two reconstructions, so
    an end-to-end test would have been green either way, and a test that cannot
    fail is worse than none. This one reds the moment the `(0,0)` guard is
    dropped.
    """
    sdk, proj, _unused, ids = _open(sdk_factory)
    try:
        ep = TortoiseEP(proj, damping=0.5, n_quad=12, max_iter=50, tol=1e-6)
        ep._msg_cache = {}                 # cache mode: no graph write
        ep._scenario_touched = set()
        ep._write_message("scn-op1", ids["mid"], 0.0, 0.0)
        assert ep._scenario_touched == set(), (
            "a (0,0) clear was recorded as a delivery, so a node nothing "
            "reached would be published as this arm's own calculation")
        ep._write_message("scn-op1", ids["mid"], 3.0, 1.0)
        assert ids["mid"] in ep._scenario_touched, (
            "a real message was NOT recorded as a delivery, so a computed node "
            "would be reported as the graph's committed belief instead")
    finally:
        sdk.close()


def test_a_direction_minus_operator_moves_neither_end(sdk_factory):
    """`direction='-'` writes to neither endpoint — both keep their belief.

    MEASURED before the write-record fix: committed `0.9` claims came back `0.5`
    stamped `"scenario"`, i.e. published as calculations this call never made.
    """
    sdk, proj, _unused, _ids = _open(sdk_factory)
    try:
        for cid, ca, cb in (("scn-m1", 9.0, 1.0), ("scn-m2", 9.0, 1.0)):
            proj.g._query(
                "CREATE (n:Point {id:$id, is_operator:false, status:'live', "
                "confidence:0.9, baseline_set:false, ep_alpha:$a, ep_beta:$b, "
                "posterior_alpha:$a, posterior_beta:$b})",
                params={"id": cid, "a": ca, "b": cb})
        proj.g._query(
            "MATCH (a:Point {id:'scn-m1'}), (b:Point {id:'scn-m2'}) "
            "CREATE (op:Point {id:'scn-mx', op_type:'NAND', is_operator:true, "
            "direction:'-', status:'live'})-[:NAND {idx:0}]->(a)")
        proj.g._query(
            "MATCH (op:Point {id:'scn-mx'}), (b:Point {id:'scn-m2'}) "
            "CREATE (op)-[:NAND {idx:1}]->(b)")
        ep = TortoiseEP(proj, damping=0.5, n_quad=12, max_iter=50, tol=1e-6)
        res = ep.scenario(["scn-m1", "scn-m2"])
        for cid in ("scn-m1", "scn-m2"):
            assert res["nodes"][cid]["basis"] == "scenario-committed", res["nodes"]
            assert res["nodes"][cid]["confidence"] == pytest.approx(0.9), res["nodes"]
    finally:
        sdk.close()

def test_the_scope_key_identifies_the_call_not_the_computed_subset(sdk_factory):
    """Two calls asking different questions must not share a cache key.

    `scope_key` is what a reuse cache keys on (`basis` contract). Deriving it
    from the COMPUTED subset meant `scenario([mid])` and
    `scenario([mid, <superseded>])` hashed identically — the second call's extra
    id was filtered out before hashing — so a cache would serve the first call's
    answer, `non_participating: []` included, to a caller asking about an ended
    claim.
    """
    sdk, proj, ep, ids = _open(sdk_factory)
    try:
        proj.g._query(
            "CREATE (n:Point {id:'scn-ended', is_operator:false, "
            "                 status:'superseded', ep_alpha:4.0, ep_beta:1.0, "
            "                 baseline_set:false})"
        )
        plain = ep.scenario([ids["mid"]])
        widened = ep.scenario([ids["mid"], "scn-ended"])
        # The premise: the two calls really do differ in their reported scope.
        assert widened["non_participating"] == ["scn-ended"]
        assert plain["non_participating"] == []
        # ...so they must not share a key.
        assert plain["basis"]["scope_key"] != widened["basis"]["scope_key"]

        # And an id that names nothing is just as much part of the question.
        ghost = ep.scenario([ids["mid"], "no-such-id"])
        assert ghost["unresolved"] == ["no-such-id"]
        assert ghost["basis"]["scope_key"] != plain["basis"]["scope_key"]
        # Two genuinely identical requests still agree (the key is usable).
        assert (ep.scenario([ids["mid"]])["basis"]["scope_key"]
                == plain["basis"]["scope_key"])
    finally:
        sdk.close()


def test_the_three_scope_channels_partition_the_request(sdk_factory):
    """`scope` + `non_participating` + `unresolved` account for every id asked.

    The docstring says so, and a caller wiring the served surface needs the
    middle channel: without it a resolved-but-uncomputable id vanishes from
    `scope` with nothing naming the loss.
    """
    sdk, proj, ep, ids = _open(sdk_factory)
    try:
        proj.g._query(
            "CREATE (n:Point {id:'scn-ended', is_operator:false, "
            "                 status:'superseded', ep_alpha:4.0, ep_beta:1.0, "
            "                 baseline_set:false})"
        )
        result = ep.scenario([ids["mid"], ids["op1"], "scn-ended", "ghost"])
        assert result["scope"] == [ids["mid"]]
        assert set(result["non_participating"]) == {ids["op1"], "scn-ended"}
        assert result["unresolved"] == ["ghost"]
        # The partition covers the request exactly, with nothing counted twice.
        assert (set(result["scope"]) | set(result["non_participating"])
                | set(result["unresolved"])) == {
                    ids["mid"], ids["op1"], "scn-ended", "ghost"}
    finally:
        sdk.close()


def test_a_zero_iteration_cap_is_refused_not_answered_with_priors(sdk_factory):
    """`max_iter < 1` runs no iteration, so any number returned would be a prior.

    MEASURED before the guard: `scenario([mid], max_iter=0)` reported
    `iterations: 0, converged: False` and still published `mid` from
    `_node_cache` — the committed belief — stamped `basis: "scenario"`. That is
    the same defect class as the fabricated non-participant posterior: a number
    the arm did not derive, presented as its answer.
    """
    sdk, _proj, ep, ids = _open(sdk_factory)
    try:
        for cap in (0, -3):
            with pytest.raises(ValueError, match="max_iter must be >= 1"):
                ep.scenario([ids["mid"]], max_iter=cap)
        # The guard does not disturb a legitimate cap.
        assert ep.scenario([ids["mid"]], max_iter=1)["iterations"] >= 1
    finally:
        sdk.close()


def test_a_non_string_scope_id_is_reported_not_a_typeerror(sdk_factory):
    """The key is derived from the REQUESTED scope, which can hold non-str ids.

    Hashing that scope with a bare `sorted()` raised
    `TypeError: '<' not supported between instances of 'int' and 'str'` — and did
    it AFTER the whole solve, since the key is computed after the `finally`. The
    `unresolved` channel is documented to REPORT such ids, so composing `scope`
    from partially-populated records (`[n.get("id") for n in rows]`) must yield a
    report, not a traceback. `1` and `"1"` must also stay distinct in the key —
    a bare `map(str, …)` would re-merge them into the collision the key fix
    closed.
    """
    sdk, _proj, ep, ids = _open(sdk_factory)
    try:
        odd = ep.scenario([ids["mid"], 12345, None])
        assert odd["scope"] == [ids["mid"]]
        assert odd["unresolved"] == [12345, None]
        assert odd["basis"]["scope_key"]
        # Distinct ids must not collapse to one key.
        assert (ep.scenario([ids["mid"], 1])["basis"]["scope_key"]
                != ep.scenario([ids["mid"], "1"])["basis"]["scope_key"])
        # ...and the same request is still stable.
        assert (ep.scenario([ids["mid"], 12345, None])["basis"]["scope_key"]
                == odd["basis"]["scope_key"])
    finally:
        sdk.close()


# ── The n-ary directional factor: arity must not change a node's answer ──
#
# A `direction='->'` factor writes only to its TARGETS and a `<-` factor only to
# its SOURCE. For an N-ARY factor that means endpoints exist which no message
# reaches, and `_update_nary_factor` writes a null message to each of them so the
# direction holds. Recording that null write as a REACH is what published a
# committed belief as a fabricated uniform, and it made one node's answer depend
# on the operator's ARITY — a star `->` source hit it while the same node under a
# binary factor did not.


def _committed_point(proj, cid: str, a: float, b: float) -> None:
    """A claim whose committed belief is ``(a, b)`` — setup write, not scenario."""
    proj.g._query(
        "CREATE (n:Point {id:$id, is_operator:false, status:'live', "
        "confidence:$c, baseline_set:false, ep_alpha:$a, ep_beta:$b, "
        "posterior_alpha:$a, posterior_beta:$b})",
        params={"id": cid, "a": a, "b": b, "c": a / (a + b)})


def _nary_impl(proj, op_id: str, direction: str, ids: list[str]) -> None:
    """One IMPL operator over ``ids`` (idx 0 = the source slot)."""
    proj.g._query(
        "CREATE (o:Point {id:$id, op_type:'IMPL', is_operator:true, "
        "direction:$d, status:'live'})", params={"id": op_id, "d": direction})
    for i, cid in enumerate(ids):
        proj.g._query(
            "MATCH (o:Point {id:$op}), (c:Point {id:$c}) "
            "CREATE (o)-[:IMPL {idx:$i}]->(c)",
            params={"op": op_id, "c": cid, "i": i})


def test_an_nary_forward_factor_leaves_its_source_committed(sdk_factory):
    """A 3-input `->` factor reaches only its targets — never its source.

    MEASURED before the write-record fix: the source came back `0.5` with
    `alpha/beta == 1.0/1.0` and `basis: "scenario"` while the same claim under a
    BINARY `->` factor correctly reported its committed `0.9` — the defect was
    invisible to a 2-input test, which is why the shapes here are 3-input.
    """
    sdk, _proj, _ep, _ids = _open(sdk_factory)
    try:
        proj = sdk._get_proj()
        _committed_point(proj, "scn-nsrc", 9.0, 1.0)
        for cid in ("scn-nt0", "scn-nt1"):
            _committed_point(proj, cid, 1.0, 1.0)
        _nary_impl(proj, "scn-nop", "->",
                   ["scn-nsrc", "scn-nt0", "scn-nt1"])
        ep = TortoiseEP(proj, damping=0.5, n_quad=12, max_iter=50, tol=1e-6)
        res = ep.scenario(["scn-nsrc", "scn-nt0", "scn-nt1"])

        src = res["nodes"]["scn-nsrc"]
        assert src["basis"] == "scenario-committed", src
        assert src["alpha"] == pytest.approx(9.0), src
        assert src["beta"] == pytest.approx(1.0), src
        # A vacuous PASS would be "nothing was computed": the targets ARE reached
        # and must be reported as this arm's own calculation.
        for cid in ("scn-nt0", "scn-nt1"):
            assert res["nodes"][cid]["basis"] == "scenario", res["nodes"][cid]
    finally:
        sdk.close()


def test_an_nary_reverse_factor_leaves_its_targets_committed(sdk_factory):
    """A 3-input `<-` factor reaches only its source — each target keeps its belief.

    MEASURED before the write-record fix: targets committed at `0.9` and `0.889`
    both came back `0.5` stamped `"scenario"`.
    """
    sdk, _proj, _ep, _ids = _open(sdk_factory)
    try:
        proj = sdk._get_proj()
        _committed_point(proj, "scn-rsrc", 1.0, 1.0)
        _committed_point(proj, "scn-rt0", 9.0, 1.0)
        _committed_point(proj, "scn-rt1", 8.0, 1.0)
        _nary_impl(proj, "scn-rop", "<-",
                   ["scn-rsrc", "scn-rt0", "scn-rt1"])
        ep = TortoiseEP(proj, damping=0.5, n_quad=12, max_iter=50, tol=1e-6)
        res = ep.scenario(["scn-rsrc", "scn-rt0", "scn-rt1"])

        for cid, alpha in (("scn-rt0", 9.0), ("scn-rt1", 8.0)):
            node = res["nodes"][cid]
            assert node["basis"] == "scenario-committed", node
            assert node["alpha"] == pytest.approx(alpha), node
        # The source IS the receiving end for `<-`, so it is computed.
        assert res["nodes"]["scn-rsrc"]["basis"] == "scenario", res["nodes"]
    finally:
        sdk.close()


def test_a_null_message_is_not_a_delivery_on_EITHER_write_path(sdk_factory):
    """Both write helpers must share ONE notion of "this message informs".

    A guard written twice is how the forward path came to be guarded while the
    back-message path was not: `_write_back_message` recorded a touch
    unconditionally, so a null back-message made its SOURCE look computed.

    ⛔ The test is on the magnitude, not on exact equality, and that is the point:
    a `weight: 0.0` direct edge — a factor that transfers nothing BY DEFINITION —
    delivered `(-8.6e-14, -1.0e-14)`, so an exact `!= (0.0, 0.0)` test counted it
    as a reach. Both paths therefore go through `_message_informs`.

    ⛔ AND THE BOUND IS RELATIVE, which this test pins by construction. The null
    message's residue is CANCELLATION in `new_eta - cav_eta`, so it scales with the
    node's own natural parameters and moves with `n_quad` — a fixed absolute floor
    holds only at the magnitude it was measured at. That was measured on the first
    version of this guard (`1e-12` absolute): it passed at `(9, 1)` and republished
    a committed `0.95` as a fabricated `0.5` at `(19, 1)`. The cases below are
    deliberately spread across magnitudes and both direction paths.
    """
    sdk, _proj, _ep, ids = _open(sdk_factory)
    try:
        ep = TortoiseEP(_proj, damping=0.5, n_quad=12, max_iter=50, tol=1e-6)
        ep._msg_cache = {}                 # cache mode: no graph write
        ep._back_cache = {}
        ep._node_cache = {}                # so the magnitude cases below can set one
        ep._scenario_touched = set()
        # A null message, and residues measured from flat-potential arithmetic at
        # a range of node magnitudes, on BOTH paths.
        for ma, mb in ((0.0, 0.0), (-8.6e-14, -1.0e-14), (1.9e-12, -1.9e-12)):
            ep._write_message("scn-op1", ids["mid"], ma, mb)
            ep._write_back_message(ids["bnd"], ids["mid"], ma, mb)
        assert ep._scenario_touched == set(), (
            "a null message was recorded as a delivery on a write path, so a "
            "node nothing reached would be published as this arm's calculation")
        # The same residue, scaled by a LARGE-committed node, must still be null:
        # this is the case an absolute floor got wrong.
        ep._node_cache[ids["mid"]] = (19.0, 1.0)
        ep._node_cache[ids["bnd"]] = (41.0, 5.1)
        ep._write_message("scn-op1", ids["mid"], 1.9e-12, -1.9e-12)
        ep._write_back_message(ids["bnd"], ids["mid"], 1.9e-12, -1.9e-12)
        assert ep._scenario_touched == set(), (
            "a cancellation residue was counted as a delivery for a strongly "
            "committed node — the floor is not scaling with the node")
        # A real message must still be recorded, on both paths, including for
        # those large-magnitude nodes — otherwise the floor would swallow real
        # information and mislabel a computed node as the graph's committed belief.
        for cid, op in ((ids["mid"], "scn-op1"), (ids["bnd"], ids["mid"])):
            ep._write_message(op, cid, 3.0, 1.0)
        assert ids["mid"] in ep._scenario_touched
        ep._write_back_message(ids["bnd"], ids["mid"], 3.0, 1.0)
        assert ids["bnd"] in ep._scenario_touched
    finally:
        sdk.close()


def test_a_factor_that_transfers_nothing_leaves_its_endpoints_committed(
        sdk_factory):
    """A `weight: 0.0` direct factor moves neither endpoint — so neither is computed.

    End-to-end, because the record-level guard is not sufficient on its own: the
    message this shape produces is `(-8.6e-14, -1.0e-14)`, i.e. the null message
    only up to floating point. MEASURED before the information floor existed: the
    source — committed `(9, 1)` — came back `alpha 0.9999999999999517`,
    `effective_n 2.0`, `basis: "scenario"`, a fabricated uniform.

    ⛔ THREE MAGNITUDES, not one, and that is load-bearing. The residue scales with
    the node's own natural parameters, so a floor that is absolute passes at
    `(9, 1)` and fails at `(19, 1)` — MEASURED on the first version of this guard:
    `(19, 1)` at `n_quad=12` returned `alpha 0.999999999999066`, `basis:
    "scenario"`, i.e. a committed `0.95` republished as a fabricated `0.5`, while
    `(28, 3.5)` was fine and `(41, 5.1)` broke again. Single-magnitude test would
    have given false confidence in an absolute threshold.
    """
    sdk, _proj, _ep, _ids = _open(sdk_factory)
    try:
        proj = sdk._get_proj()
        # Three magnitudes, because the residue scales with the node's own.
        cases = [("a", 9.0, 1.0), ("b", 19.0, 1.0), ("c", 41.0, 5.1)]
        for suffix, sa, sb in cases:
            src, tgt = f"scn-wsrc{suffix}", f"scn-wtgt{suffix}"
            _committed_point(proj, src, sa, sb)
            _committed_point(proj, tgt, 15.0, 1.0)
            # An operator-less DIRECT edge: its back-message lives on the edge, so
            # this is the path that had no guard at all.
            proj.g._query(
                "MATCH (s:Point {id:$s}), (t:Point {id:$t}) "
                "CREATE (s)-[:IMPL {idx:0, direction:'<-', weight:0.0}]->(t)",
                params={"s": src, "t": tgt})
            ep = TortoiseEP(proj, damping=0.5, n_quad=12, max_iter=50, tol=1e-6)
            res = ep.scenario([src, tgt])
            for cid, alpha, beta in ((src, sa, sb), (tgt, 15.0, 1.0)):
                node = res["nodes"][cid]
                assert node["basis"] == "scenario-committed", (suffix, cid, node)
                assert node["alpha"] == pytest.approx(alpha), (suffix, cid, node)
                assert node["beta"] == pytest.approx(beta), (suffix, cid, node)
    finally:
        sdk.close()


def test_the_per_node_numbers_are_python_floats(sdk_factory):
    """One result dict must not mix `np.float64` and `float`.

    The posterior arithmetic is numpy (`tilted_moments` in `quadrature.py`), and
    those scalars reach `_node_cache` through `_write_node`, so a node that was
    recomputed carried `np.float64` while a node served from the committed
    fallback carried `float`. A caller cannot then tell the two apart by type,
    and `type(x) is float` — the check a strict serializer or an exact-schema
    consumer makes — split on WHICH BRANCH produced the number.

    ⛔ This was a type impurity, not a serialisation bug: `np.float64` subclasses
    `float`, so `json.dumps` never failed. `exactly` is asserted rather than
    `isinstance` on purpose — the subclass is what was wrong.

    The shape is a `->` factor so BOTH branches are present in one result: its
    SOURCE is served from the committed fallback (plain `float`) and its TARGET is
    recomputed (numpy `float64` before the cast). A shape that computed every node
    would only ever have exercised one branch.
    """
    sdk, _proj, _ep, _ids = _open(sdk_factory)
    try:
        proj = sdk._get_proj()
        _committed_point(proj, "scn-fsrc", 9.0, 1.0)
        _committed_point(proj, "scn-ftgt", 1.0, 1.0)
        _nary_impl(proj, "scn-fop", "->", ["scn-fsrc", "scn-ftgt"])
        ep = TortoiseEP(proj, damping=0.5, n_quad=12, max_iter=50, tol=1e-6)
        res = ep.scenario(["scn-fsrc", "scn-ftgt"])

        assert res["nodes"], "the scenario computed nothing"
        bases = set()
        for cid, node in res["nodes"].items():
            bases.add(node["basis"])
            for field in ("confidence", "alpha", "beta", "effective_n"):
                assert type(node[field]) is float, (cid, field, node[field])
            assert type(node["draft"]) is bool
            assert type(node["basis"]) is str
        # Both branches must be present, or the assertion above would only have
        # exercised one of them.
        assert bases == {"scenario", "scenario-committed"}, bases
    finally:
        sdk.close()


# ── A supplied prior is not a computation (#15151 review round 6) ──


def _skipped_operator_with_stale_message(proj, *, baseline=False):
    """`scn-sk` committed (2,8), its operator skipped, a stale (5,0) message.

    The operator's second input is `superseded`, so the factor is skipped as
    degenerate and this call writes no message — but the edge already carries
    one, and `_update_claim_posterior` sums every LOADED slot.
    """
    proj.g._query(
        "CREATE (c:Point {id:'scn-sk', is_operator:false, status:'live', "
        "confidence:0.2, baseline_set:$b, ep_alpha:$ea, ep_beta:1.0, "
        "posterior_alpha:2.0, posterior_beta:8.0})",
        params={"b": bool(baseline), "ea": 7.0 if baseline else 2.0})
    proj.g._query(
        "CREATE (d:Point {id:'scn-sk-dead', is_operator:false, "
        "status:'superseded', confidence:0.5, baseline_set:false, "
        "ep_alpha:1.0, ep_beta:1.0})")
    proj.g._query(
        "MATCH (c:Point {id:'scn-sk'}) "
        "CREATE (op:Point {id:'scn-sk-op', op_type:'NAND', is_operator:true, "
        "direction:'<->', status:'live'})-[:NAND {idx:0, msg_alpha:5.0, "
        "msg_beta:0.0}]->(c)")
    proj.g._query(
        "MATCH (op:Point {id:'scn-sk-op'}), (d:Point {id:'scn-sk-dead'}) "
        "CREATE (op)-[:NAND {idx:1}]->(d)")


def test_a_constructor_prior_is_not_moved_by_a_skipped_factors_stale_message(
        sdk_factory):
    """`evidence=` equal to the committed belief must be a NO-OP.

    MEASURED before this fix: committed `(2,8)=0.2`, `evidence={'scn-sk':
    (2,8)}` and a skipped operator's persisted `(5,0)` message → `(7,8)=0.4667`
    stamped `basis: "scenario"`, while the same result dict reported
    `skipped_factors: ['scn-sk-op']` and `factors: 0`. A number no assembled
    factor produced, presented as this call's calculation.
    """
    sdk, proj, _unused, _ids = _open(sdk_factory)
    try:
        _skipped_operator_with_stale_message(proj)
        bare = TortoiseEP(proj, damping=0.5, n_quad=12, max_iter=50, tol=1e-6)
        supplied = TortoiseEP(proj, damping=0.5, n_quad=12, max_iter=50,
                              tol=1e-6, evidence={"scn-sk": (2.0, 8.0)})
        base = bare.scenario(["scn-sk"])
        assert base["basis"]["factors"] == 0, base["basis"]
        assert [f["operator_id"] for f in base["skipped_factors"]] == [
            "scn-sk-op"], base
        assert base["skipped_factors"][0]["reason"] == "degenerate", base
        assert base["nodes"]["scn-sk"]["confidence"] == pytest.approx(0.2), base
        assert base["nodes"]["scn-sk"]["basis"] == "scenario-committed", base
        # A prior that says exactly what the graph already commits must not move
        # the number — and must not smuggle the stale message in either.
        same = supplied.scenario(["scn-sk"])
        assert same["nodes"]["scn-sk"]["alpha"] == pytest.approx(2.0), same
        assert same["nodes"]["scn-sk"]["beta"] == pytest.approx(8.0), same
        assert same["nodes"]["scn-sk"]["confidence"] == pytest.approx(0.2), same
        # ...and a prior that DIFFERS is echoed verbatim, not summed with it.
        other = TortoiseEP(proj, damping=0.5, n_quad=12, max_iter=50, tol=1e-6,
                           evidence={"scn-sk": (1.0, 9.0)})
        assert other.scenario(["scn-sk"])["nodes"]["scn-sk"][
            "confidence"] == pytest.approx(0.1)
    finally:
        sdk.close()


def test_a_stored_baseline_nothing_moved_is_reported_as_committed(sdk_factory):
    """A persisted `baseline_set` prior is a STORED fact, not a calculation.

    MEASURED before this fix: immutable prior `(7,1)`, committed posterior
    `(2,8)`, skipped operator with a stale `(5,0)` message → `(12,1)=0.9231`
    stamped `basis: "scenario"` — prior plus a message this call never wrote,
    while `_read_committed_beliefs` on the same node returns `(2,8)`.
    """
    sdk, proj, _unused, _ids = _open(sdk_factory)
    try:
        _skipped_operator_with_stale_message(proj, baseline=True)
        ep = TortoiseEP(proj, damping=0.5, n_quad=12, max_iter=50, tol=1e-6)
        res = ep.scenario(["scn-sk"])
        node = res["nodes"]["scn-sk"]
        assert res["basis"]["factors"] == 0, res["basis"]
        assert node["alpha"] == pytest.approx(2.0), node
        assert node["beta"] == pytest.approx(8.0), node
        assert node["basis"] == "scenario-committed", node
    finally:
        sdk.close()


def test_a_numeric_boundary_participant_does_not_break_the_boundary_sort(
        sdk_factory):
    """`run()` supports a numeric id (ep.py:3752-3758); the boundary sort must too.

    MEASURED before this fix: a numeric node that is a BOUNDARY participant
    beside string ones raised `TypeError: '<' not supported between instances of
    'int' and 'str'` — after the whole solve, from `sorted(boundary)`. The scope
    KEY has its own guard and its own test; this is the other ordering.
    """
    sdk, proj, _unused, ids = _open(sdk_factory)
    try:
        proj.g._query(
            "CREATE (n:Point {id:4242, is_operator:false, status:'live', "
            "confidence:0.4, baseline_set:false, ep_alpha:4.0, ep_beta:6.0, "
            "posterior_alpha:4.0, posterior_beta:6.0})")
        proj.g._query(
            "CREATE (o:Point {id:'scn-numop', op_type:'IMPL', is_operator:true, "
            "direction:'bidirectional', status:'live'})")
        proj.g._query(
            "MATCH (o:Point {id:'scn-numop'}), (n:Point {id:4242}), "
            "(m:Point {id:'scn-mid'}) "
            "CREATE (o)-[:IMPL {idx:0}]->(n), (o)-[:IMPL {idx:1}]->(m)")
        ep = TortoiseEP(proj, damping=0.5, n_quad=12, max_iter=50, tol=1e-6)
        res = ep.scenario([ids["mid"]])
        assert 4242 in res["boundary"]["ids"], res["boundary"]
        assert ids["mid"] in res["nodes"], res["nodes"]
    finally:
        sdk.close()


def test_an_in_scope_driver_feeds_the_same_belief_a_clamped_one_does(sdk_factory):
    """An unwritten node must not PROPAGATE a fabricated uniform.

    MEASURED before this fix — `S` committed `(9,1)=0.9`, `T` uniform, one
    `IMPL direction='->'` S->T (which writes no message to its source):

    * `scenario([S, T])` → `S 0.900 ("scenario-committed")`, `T 0.5000003`;
    * `scenario([T])` → `T 0.6501732` (S clamped as a boundary);
    * `scenario([S, T], max_iter=1)` → `T 0.5867159` — iteration 1 DID use 9.0.

    The published option and the propagation that produced the outcome
    disagreed: `_update_claim_posterior` rebuilt the unwritten source to
    Beta(1,1) at the end of iteration 1, and every later factor pass computed
    the target's message from THAT. Adding the option to the scope moved its own
    outcome by 0.15 — the primary use case of the arm.
    """
    sdk, proj, _unused, _ids = _open(sdk_factory)
    try:
        proj.g._query(
            "CREATE (s:Point {id:'drv-s', is_operator:false, status:'live', "
            "confidence:0.9, baseline_set:false, ep_alpha:9.0, ep_beta:1.0, "
            "posterior_alpha:9.0, posterior_beta:1.0})")
        proj.g._query(
            "CREATE (t:Point {id:'drv-t', is_operator:false, status:'live', "
            "confidence:0.5, baseline_set:false, ep_alpha:1.0, ep_beta:1.0, "
            "posterior_alpha:1.0, posterior_beta:1.0})")
        proj.g._query(
            "CREATE (o:Point {id:'drv-op', op_type:'IMPL', is_operator:true, "
            "direction:'->', status:'live'})")
        proj.g._query(
            "MATCH (o:Point {id:'drv-op'}), (s:Point {id:'drv-s'}), "
            "(t:Point {id:'drv-t'}) "
            "CREATE (o)-[:IMPL {idx:0}]->(s), (o)-[:IMPL {idx:1}]->(t)")
        ep = TortoiseEP(proj, damping=0.5, n_quad=12, max_iter=50, tol=1e-6)
        both = ep.scenario(["drv-s", "drv-t"])
        clamped = ep.scenario(["drv-t"])
        assert both["nodes"]["drv-s"]["confidence"] == pytest.approx(0.9), both
        assert both["nodes"]["drv-s"]["basis"] == "scenario-committed", both
        # The outcome must be the SAME whether the option is in scope (and so
        # unwritten, hence pinned) or out of scope (clamped).
        assert both["nodes"]["drv-t"]["confidence"] == pytest.approx(
            clamped["nodes"]["drv-t"]["confidence"], abs=1e-9), both
        # ...and it must not be the uniform a flattened source would produce.
        assert both["nodes"]["drv-t"]["confidence"] > 0.6, both
    finally:
        sdk.close()


def test_an_overlay_only_scenario_participant_keeps_its_label_for_factor_sweeps(
        sdk_factory, monkeypatch):
    """Overlay-only interior participants must reach `_affected_factors`' label set.

    `_scenario_participants` hydrated overlay-only ids AFTER capturing
    `_participant_labels`, so a scope whose participating interior is entirely
    overlay-only yielded `present_labels=[]` and pruned every Batch 1/3 factor
    sweep (#16586 review P3). The fix records the overlay participant's own
    label once hydrated and keeps the list in EPISTEMIC_LABELS order.
    """
    sdk, _proj, ep, _ids = _open(sdk_factory)
    try:
        ov_id = "scn-overlay-only"
        overlay = {
            "nodes": {ov_id: {"id": ov_id, "status": "live",
                              "ep_alpha": 1.0, "ep_beta": 1.0}},
            "labels": {ov_id: "Subject"},
            "operators": {},
            "direct_edges": [],
        }
        ep._record_overlay_provider = lambda _interior: overlay
        seen: list[list[str] | None] = []
        orig = TortoiseEP._affected_factors

        def _capture(self, affected_claims, include_draft=False,
                     skipped=None, present_labels=None):
            seen.append(list(present_labels)
                        if present_labels is not None else None)
            return orig(self, affected_claims, include_draft=include_draft,
                        skipped=skipped, present_labels=present_labels)

        monkeypatch.setattr(TortoiseEP, "_affected_factors", _capture)
        result = ep.scenario([ov_id])
        assert seen, "scenario did not call _affected_factors"
        assert seen[-1] == ["Subject"], (
            "overlay-only participant label was dropped from present_labels: "
            f"{seen[-1]!r}")
        assert ov_id in result["nodes"], result["nodes"]
    finally:
        sdk.close()
