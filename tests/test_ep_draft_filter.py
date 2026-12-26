"""#780 — EP draft filter + draft operator nodes (DE2E-4).

Shared live-only predicate `_live_only(clause, include_draft=False)` applied at
ALL FOUR factor-extraction call sites:

1. TortoiseEP._affected_claims / _affected_factors (ep.py) — via run()
2. extract_svbp_factors (projection/__init__.py — graph-wide SVBP path)
3. _bfs_select_operators (analyze.py)
4. _select_subgraph (sdk.py)

DE2E-4 (epic insight-mining-p2p4 §7): a DELIBERATE LEAK fixture — a pre-existing
LIVE operator from a live claim to one draft Point. With include_draft=False the
live claim's posterior is INVARIANT; with include_draft=True the same graph
CHANGES the posterior — proving the filter (not the wiring) is causal.
"""
from __future__ import annotations

import pytest

from tortoise.ep import TortoiseEP
from tortoise.sdk import TortoiseSDK


@pytest.fixture()
def sdk(tmp_path):
    return TortoiseSDK(db_path=str(tmp_path / "t.db"))


def set_evidence(sdk: TortoiseSDK, pid: str, alpha: float, beta: float) -> None:
    sdk._get_proj().g.query(
        "MATCH (n:Point {id:$id}) SET n.ep_alpha=$al, n.ep_beta=$be, n.baseline_set=true",
        params={"id": pid, "al": alpha, "be": beta},
    )


def posterior_mean(sdk: TortoiseSDK, pid: str) -> float:
    rows = sdk._get_proj().g.query(
        "MATCH (n:Point {id:$id}) "
        "RETURN coalesce(n.posterior_alpha, n.ep_alpha, 1.0), "
        "       coalesce(n.posterior_beta, n.ep_beta, 1.0)",
        params={"id": pid},
    ).result_set
    a, b = float(rows[0][0]), float(rows[0][1])
    return a / (a + b)


def make_leak_graph(sdk: TortoiseSDK):
    """s (live, strong) IMPL l (live, neutral) via live operator O1;
    live operator O2 (leak) wired l IMPL d where d is DRAFT."""
    s = sdk._create_point("statement", "strong source", status="live")
    l = sdk._create_point("statement", "live claim", status="live")  # noqa: E741
    d = sdk._create_point("statement", "draft leak target",
                         status="draft")  # #1088: draft is explicit now
    set_evidence(sdk, s["id"], 8.0, 1.0)
    set_evidence(sdk, l["id"], 1.0, 1.0)
    set_evidence(sdk, d["id"], 12.0, 1.0)  # strong draft — would pull l if leaked
    o1 = sdk._create_operator("IMPL", s["id"], [l["id"]])
    o2 = sdk._create_operator("IMPL", l["id"], [d["id"]])  # leak: live op -> draft
    return {"s": s["id"], "l": l["id"], "d": d["id"], "o1": o1["id"], "o2": o2["id"]}


def run_ep(sdk: TortoiseSDK, seeds: list[str], include_draft: bool = False
           ) -> tuple[int, bool]:
    """Run EP the canonical way: graph baselines become run evidence (the
    posterior computation consumes run_evidence, not raw graph priors)."""
    proj = sdk._get_proj()
    rows = proj.g.query(
        "MATCH (n:Point) WHERE n.baseline_set = true AND n.ep_alpha IS NOT NULL "
        "RETURN n.id, n.ep_alpha, n.ep_beta"
    ).result_set
    evidence = {r[0]: (r[1], r[2]) for r in rows} if rows else {}
    ep = TortoiseEP(proj, damping=0.5, n_quad=12, max_iter=50, tol=1e-3,
                    evidence=evidence)
    return ep.run(seeds, max_hops=2, include_draft=include_draft)


# ── DE2E-4: leak fixture proves the filter is causal ──────────────

def test_de2e4_leak_filter_causal(sdk, tmp_path):
    """Live posterior invariant under include_draft=False, changed under True."""
    ids = make_leak_graph(sdk)

    # Default run (include_draft=False): leak operator O2 is degenerate after
    # draft-stripping (only l remains live) — l's posterior must equal the
    # no-leak control run.
    run_ep(sdk, [ids["o1"], ids["o2"]])
    leak_default = posterior_mean(sdk, ids["l"])

    # Control: fresh graph WITHOUT the leak operator (separate DB).
    ctrl = TortoiseSDK(db_path=str(tmp_path / "ctrl.db"))
    c = ctrl._create_point("statement", "strong source", status="live")
    lc = ctrl._create_point("statement", "live claim", status="live")
    set_evidence(ctrl, c["id"], 8.0, 1.0)
    set_evidence(ctrl, lc["id"], 1.0, 1.0)
    o1c = ctrl._create_operator("IMPL", c["id"], [lc["id"]])
    run_ep(ctrl, [o1c["id"]])
    ctrl_mean = posterior_mean(ctrl, lc["id"])

    assert leak_default == pytest.approx(ctrl_mean, abs=1e-6), (
        "leak operator must NOT change the live posterior with include_draft=False"
    )

    # Escape hatch: include_draft=True re-includes the draft — posterior changes.
    run_ep(sdk, [ids["o1"], ids["o2"]], include_draft=True)
    leak_inclusive = posterior_mean(sdk, ids["l"])
    assert leak_inclusive != pytest.approx(leak_default, abs=1e-4), (
        "include_draft=True must re-wire the leak and change the posterior"
    )


def test_de2e4_run_default_excludes_draft_points(sdk):
    ids = make_leak_graph(sdk)
    ep = sdk._get_ep()
    affected = ep._affected_claims([ids["o2"]], include_draft=False)
    assert ids["d"] not in affected, "draft target must be excluded from affected"
    assert ids["l"] in affected
    factors = ep._affected_factors(affected, include_draft=False)
    op_ids = {f[0] for f in factors}
    assert ids["o2"] not in op_ids, (
        "leak operator must be degenerate (single live input) and skipped"
    )
    assert ids["o1"] in op_ids


def test_de2e4_include_draft_reenables_identically(sdk, tmp_path):
    """run(include_draft=True) on a draft-inclusive graph must equal the
    default run on an IDENTICAL all-live graph — the escape hatch re-includes
    drafts identically (same factor set, same posterior)."""
    ids = make_leak_graph(sdk)
    run_ep(sdk, [ids["o1"], ids["o2"]], include_draft=True)
    inclusive = posterior_mean(sdk, ids["l"])

    # Identical topology, all nodes live from creation (separate DB).
    ctrl = TortoiseSDK(db_path=str(tmp_path / "ctrl.db"))
    s2 = ctrl._create_point("statement", "strong source", status="live")
    l2 = ctrl._create_point("statement", "live claim", status="live")
    d2 = ctrl._create_point("statement", "draft leak target", status="live")
    set_evidence(ctrl, s2["id"], 8.0, 1.0)
    set_evidence(ctrl, l2["id"], 1.0, 1.0)
    set_evidence(ctrl, d2["id"], 12.0, 1.0)
    o1b = ctrl._create_operator("IMPL", s2["id"], [l2["id"]])
    o2b = ctrl._create_operator("IMPL", l2["id"], [d2["id"]])
    run_ep(ctrl, [o1b["id"], o2b["id"]])
    promoted = posterior_mean(ctrl, l2["id"])
    assert inclusive == pytest.approx(promoted, abs=1e-6), (
        "include_draft=True must reproduce the all-live run exactly"
    )


# ── Call site 1: TortoiseEP._affected_claims / _affected_factors ──

def test_affected_claims_excludes_draft_operators_and_targets(sdk):
    s = sdk._create_point("statement", "s", status="live")
    live_t = sdk._create_point("statement", "live target", status="live")
    draft_t = sdk._create_point("statement", "draft target", status="draft")
    live_op = sdk._create_operator("IMPL", s["id"], [live_t["id"]])
    draft_op = sdk._create_operator("IMPL", s["id"], [draft_t["id"]],
                                   promote_source=False)
    ep = sdk._get_ep()
    affected = ep._affected_claims([live_op["id"], draft_op["id"]],
                                   include_draft=False)
    assert live_t["id"] in affected
    assert draft_t["id"] not in affected, "draft target must be excluded"
    factors = ep._affected_factors(affected, include_draft=False)
    op_ids = {f[0] for f in factors}
    assert live_op["id"] in op_ids
    assert draft_op["id"] not in op_ids, "draft operator must be excluded"

    # Escape hatch: both included.
    affected2 = ep._affected_claims([live_op["id"], draft_op["id"]],
                                    include_draft=True)
    assert draft_t["id"] in affected2
    assert draft_op["id"] in {f[0] for f in
                              ep._affected_factors(affected2, include_draft=True)}


def test_affected_factors_strips_draft_input_ids(sdk):
    """A LIVE operator with one draft input keeps its live inputs; if all
    inputs are draft it becomes degenerate and is skipped."""
    live_a = sdk._create_point("statement", "a", status="live")
    live_b = sdk._create_point("statement", "b", status="live")
    draft_c = sdk._create_point("statement", "c", status="draft")
    op = sdk._create_operator("IMPL", live_a["id"], [live_b["id"], draft_c["id"]])
    ep = sdk._get_ep()
    affected = ep._affected_claims([op["id"]], include_draft=False)
    factors = ep._affected_factors(affected, include_draft=False)
    (f,) = [f for f in factors if f[0] == op["id"]]
    assert draft_c["id"] not in f[2], "draft id must be stripped from input_ids"
    assert set(f[2]) == {live_a["id"], live_b["id"]}

    # All-draft operator (created with promote_source=False): excluded.
    d1 = sdk._create_point("statement", "d1", status="draft")
    d2 = sdk._create_point("statement", "d2", status="draft")
    op2 = sdk._create_operator("IMPL", d1["id"], [d2["id"]], promote_source=False)
    affected2 = ep._affected_claims([op2["id"]], include_draft=False)
    assert affected2 == set() or all(
        f[0] != op2["id"] for f in ep._affected_factors(affected2, include_draft=False)
    )


# ── Call site 2: extract_svbp_factors (SVBP path) ─────────────────

def test_extract_svbp_factors_excludes_drafts(sdk):
    proj = sdk._get_proj()
    s = sdk._create_point("statement", "s", status="live")
    a = sdk._create_point("statement", "a", status="live")
    b = sdk._create_point("statement", "b", status="live")
    d = sdk._create_point("statement", "d", status="draft")
    sdk._create_operator("IMPL", s["id"], [a["id"], b["id"]])
    draft_op = sdk._create_operator("IMPL", s["id"], [d["id"], a["id"]],
                                   promote_source=False)

    factors, _ = proj.extract_svbp_factors()  # default: exclude drafts
    op_ids = {f[0] for f in factors}
    assert draft_op["id"] not in op_ids, "draft operator must not feed SVBP"
    # The live operator's factor must not contain the draft input.
    for f in factors:
        if f[1] == "IMPL":
            assert d["id"] not in f[2]

    factors2, _ = proj.extract_svbp_factors(include_draft=True)
    assert draft_op["id"] in {f[0] for f in factors2}


# ── Call sites 3+4: _bfs_select_operators / _select_subgraph ──────

def test_bfs_select_operators_excludes_drafts(sdk):
    from tortoise.analyze import _bfs_select_operators
    proj = sdk._get_proj()
    s = sdk._create_point("statement", "s", status="live")
    a = sdk._create_point("statement", "a", status="live")
    b = sdk._create_point("statement", "b", status="live")
    d = sdk._create_point("statement", "d", status="draft")
    live_op = sdk._create_operator("IMPL", s["id"], [a["id"], b["id"]])
    draft_op = sdk._create_operator("IMPL", s["id"], [d["id"], b["id"]],
                                   promote_source=False)

    ops, _ = _bfs_select_operators(proj, [s["id"]], include_draft=False)
    assert live_op["id"] in ops
    assert draft_op["id"] not in ops, "draft operator must be excluded"

    # Draft anchor: excluded entirely (no expansion from a draft).
    ops2, _ = _bfs_select_operators(proj, [d["id"]], include_draft=False)
    assert draft_op["id"] not in ops2

    # Escape hatch.
    ops3, _ = _bfs_select_operators(proj, [s["id"]], include_draft=True)
    assert draft_op["id"] in ops3


def test_select_subgraph_excludes_drafts(sdk):
    s = sdk._create_point("statement", "s", status="live")
    a = sdk._create_point("statement", "a", status="live")
    d = sdk._create_point("statement", "d", status="draft")
    live_op = sdk._create_operator("IMPL", s["id"], [a["id"]])
    draft_op = sdk._create_operator("IMPL", s["id"], [d["id"]], promote_source=False)

    ops, _ = sdk._select_subgraph([s["id"]], include_draft=False)
    assert live_op["id"] in ops
    assert draft_op["id"] not in ops
    ops2, _ = sdk._select_subgraph([s["id"]], include_draft=True)
    # A9 derived-liveness (GATE-2 Q3): draft_op has only ONE live connected
    # point (s) — it is EP-INERT BY CONSTRUCTION even under the draft-
    # inclusive escape hatch (an operator activates only when >=2 of its
    # connected points are live; the E2E-13.1 1-live/1-draft boundary). The
    # live operator (2 live endpoints) is included in both modes.
    assert live_op["id"] in ops2
    assert draft_op["id"] not in ops2


# ── create_operator(promote_source=False) — draft operator nodes ──

def test_create_operator_promote_source_false_writes_draft_operator(sdk):
    a = sdk._create_point("statement", "A", status="draft")
    b = sdk._create_point("statement", "B", status="draft")
    op = sdk._create_operator("IMPL", a["id"], [b["id"]], promote_source=False)
    assert op.get("status") == "draft", (
        "extraction operator node must carry status:'draft'"
    )
    assert sdk._get_point(a["id"]).get("status") == "draft", (
        "promote_source=False must NOT auto-promote the source (#131 bypass)"
    )
    assert sdk._get_point(b["id"]).get("status") == "draft"


def test_create_operator_default_promotes_source(sdk):
    """Back-compat: promote_source=True (default) preserves #131 promotion."""
    a = sdk._create_point("statement", "A")
    b = sdk._create_point("statement", "B")
    # #1088: the #131 clause now fills only a NEVER-SET status, so make the
    # source genuinely NULL (legacy shape) — otherwise live-as-default makes
    # the promotion assertion vacuous.
    sdk._get_proj().g.query(
        "MATCH (n:Point {id:$id}) SET n.status = NULL", params={"id": a["id"]})
    op = sdk._create_operator("IMPL", a["id"], [b["id"]])
    # #5089: the operator node is born 'live' on the default posture. It used to be
    # born with NO status, which excluded it from the STRICT grounding selector
    # while a rebuild produced 'live' (projection/entities.py coalesce) — so the
    # rebuild alone changed its grounding participation. (EP factor extraction
    # admits a NULL status either way: live.py's _live_only spares NULL, and
    # excludes 'draft' plus every terminal status.) A status-less Point is the
    # class TORTOISE-GRAPH-BRIEF records as a leak and graph PARENT CAUSE 28
    # (1a0e9120c82) names: "Work that is recorded and does NOT vote is worse than
    # work that is not recorded, because it reads as done."
    assert op.get("status") == "live", (
        "#5089: the default door writes the status the replay reproduces"
    )
    assert sdk._get_point(a["id"]).get("status") == "live"


def test_create_operator_draft_status_survives_event_payload(sdk, tmp_path):
    """The OperatorAdded event must carry the draft status so JSONL replay
    (projection/entities.py coalesce default 'live') preserves it.

    Find the RECORD, not the last line (#9349). `create_operator` deliberately
    emits `OperatorAdded` BEFORE the derived-cache housekeeping that follows it
    — `_mark_dirty` and `invalidate_messages`, whose clear arm journals an
    `EdgeMessageChanged` record (see the comment above the emit: a lost record
    is not recoverable while a failed cache invalidation is). So the operator
    record is the last `OperatorAdded`, not the last event on the stream; the
    parity claim this test exists for is about the record's payload, and it is
    unaffected by an unrelated later invalidation.
    """
    import json

    sdk2 = TortoiseSDK(db_path=str(tmp_path / "t.db"),
                       event_log_path=str(tmp_path / "events.jsonl"))
    a = sdk2._create_point("statement", "A")
    b = sdk2._create_point("statement", "B")
    op = sdk2._create_operator("IMPL", a["id"], [b["id"]], promote_source=False)
    log = json.loads(sdk2._get_event_log().load())[-1] if hasattr(
        sdk2._get_event_log(), "load"
    ) else None
    if log is None:
        lines = open(str(tmp_path / "events.jsonl")).read().splitlines()  # noqa: SIM115
        entries = [json.loads(line) for line in lines if line.strip()]
    else:
        entries = [log]
    records = [e for e in entries if e.get("type") == "OperatorAdded"]
    assert records, (
        "OperatorAdded event must be written to the JSONL log — no such record on "
        f"the stream (types seen: {[e.get('type') for e in entries]})"
    )
    record = records[-1]
    assert record.get("point", {}).get("id") == op["id"]
    assert record["point"].get("status") == "draft", (
        "OperatorAdded event must carry status:'draft' for replay parity"
    )


# ── Review-fix regressions (#943 code review) ─────────────────────────

def test_draft_seed_runs_nothing(sdk):
    """A draft claim used as a plain-point seed must run nothing: affected
    set empty, run() early-returns (0, True)."""
    s = sdk._create_point("statement", "s", status="live")
    d = sdk._create_point("statement", "draft seed", status="draft")
    op = sdk._create_operator("IMPL", s["id"], [d["id"]])
    ep = sdk._get_ep()
    affected = ep._affected_claims([d["id"]], include_draft=False)
    assert affected == set(), (
        f"draft seed must contribute nothing, got affected={affected}"
    )
    iters, converged = ep.run([d["id"]])
    assert (iters, converged) == (0, True)
    # include_draft=True restores the seed's reachability.
    affected2 = ep._affected_claims([d["id"]], include_draft=True)
    assert s["id"] in affected2 or op["id"] in affected2


def test_live_seed_does_not_cross_draft_operator_bridge(sdk):
    """Live claim s --live op O1--> live l1, plus s --DRAFT op D--> live l2
    with a live operator O3 on l2 (l2's own chain): seeding s must NOT reach
    l2 through D, so neither l2 nor O3's factor enters the affected set."""
    s = sdk._create_point("statement", "s", status="live")
    l1 = sdk._create_point("statement", "l1", status="live")
    l2 = sdk._create_point("statement", "l2", status="live")
    c3 = sdk._create_point("statement", "c3", status="live")
    o1 = sdk._create_operator("IMPL", s["id"], [l1["id"]])
    d = sdk._create_operator("IMPL", s["id"], [l2["id"]], promote_source=False)
    o3 = sdk._create_operator("IMPL", l2["id"], [c3["id"]])
    ep = sdk._get_ep()
    affected = ep._affected_claims([s["id"]], include_draft=False)
    assert l1["id"] in affected
    assert l2["id"] not in affected, (
        "live claim reached only through a DRAFT operator bridge must be excluded"
    )
    assert c3["id"] not in affected
    factors = ep._affected_factors(affected, include_draft=False)
    factor_ops = {f[0] for f in factors}
    assert o1["id"] in factor_ops
    assert d["id"] not in factor_ops
    assert o3["id"] not in factor_ops
    # include_draft=True crosses the bridge (legacy semantics).
    affected2 = ep._affected_claims([s["id"]], include_draft=True)
    assert l2["id"] in affected2


def test_directional_factor_skipped_when_draft_source_stripped(sdk):
    """Non-bidirectional operator whose idx-0 SOURCE is draft: skipping beats
    renumbering a live target into the source slot (direction inversion)."""
    draft_src = sdk._create_point("statement", "draft source", status="draft")
    t1 = sdk._create_point("statement", "t1", status="live")
    t2 = sdk._create_point("statement", "t2", status="live")
    # promote_source=False keeps the source draft; the operator node starts
    # draft too — simulate the #785 promote flow making the OPERATOR live
    # while its source stays draft (reachable via update_point/manual write).
    op = sdk._create_operator("IMPL", draft_src["id"], [t1["id"], t2["id"]],
                             direction="unidirectional", promote_source=False)
    sdk._get_proj().g.query(
        "MATCH (o:Point {id:$id}) SET o.status = 'live'",
        params={"id": op["id"]},
    )
    ep = sdk._get_ep()
    # Seed the live targets so the operator is discovered via Batch 1.
    affected = {t1["id"], t2["id"]}
    factors = ep._affected_factors(affected, include_draft=False)
    assert all(f[0] != op["id"] for f in factors), (
        "draft-source unidirectional factor must be skipped, not renumbered"
    )
    # include_draft=True keeps it (legacy).
    factors2 = ep._affected_factors({draft_src["id"], t1["id"], t2["id"]},
                                    include_draft=True)
    assert any(f[0] == op["id"] for f in factors2)


def test_unary_operator_factor_kept_when_not_draft_caused(sdk):
    """A genuinely unary operator (created with empty target_ids) keeps its
    factor when the <2-input state is NOT draft-caused — matches pre-PR
    behavior (_update_factor no-ops it) and keeps include_draft parity."""
    a = sdk._create_point("statement", "a", status="live")
    op = sdk._create_operator("IMPL", a["id"], [])
    ep = sdk._get_ep()
    factors = ep._affected_factors({a["id"]}, include_draft=False)
    assert any(f[0] == op["id"] for f in factors), (
        "unary (non-draft-caused) factor must be kept for legacy parity"
    )


def test_compute_confidence_live_invariant_with_draft_subgraph(sdk, tmp_path):
    """Write-back surface: compute_confidence must leave live confidences
    unchanged when a draft subgraph is present. Two identical live graphs,
    one with the leak operator (live op wired to a draft Point): l's
    confidence must be identical — the leak must not change it."""
    def build(with_leak: bool, db: str) -> tuple[dict, dict]:
        s = TortoiseSDK(db_path=db)
        ids = make_leak_graph(s)
        if not with_leak:
            # remove the leak operator's edges (keep the draft point)
            s._get_proj().g.query(
                "MATCH (o:Point {id:$oid})-[r]->() DELETE r",
                params={"oid": ids["o2"]},
            confirm_destructive=True)
        return s, ids

    leak_sdk, leak_ids = build(True, str(tmp_path / "leak.db"))
    ctrl_sdk, ctrl_ids = build(False, str(tmp_path / "ctrl.db"))
    leak_res = leak_sdk._compute_confidence(factors=[leak_ids["o1"], leak_ids["o2"]])
    ctrl_res = ctrl_sdk._compute_confidence(factors=[ctrl_ids["o1"]])
    l_leak = leak_res["confidences"][leak_ids["l"]]["mean"]
    l_ctrl = ctrl_res["confidences"][ctrl_ids["l"]]["mean"]
    assert l_leak == pytest.approx(l_ctrl, abs=1e-9), (
        "the draft-connected leak operator must not change the live posterior "
        "through compute_confidence"
    )


# ── #6105: a dropped factor is REPORTED, not only logged ─────────────────
#
# A point wired only as an operator TARGET never votes: when it is draft the
# factor is stripped below 2 participating inputs and skipped as degenerate
# (#780/#2422) — while the run still reports `converged=True`. A caller reading
# that alone sees a healthy result over a graph whose whole arm was discarded;
# this is the canonical causality-map shape (`blockers --NAND--> GOAL`, the
# goal a pure target), where 27 of 224 operators were dropped and the run was
# still "healthy". Every skip is now stashed on `ep._last_skipped_factors` and
# surfaced by `compute_confidence`.
#
# SCOPE NOTE: the PROMOTION half of #6105 — an implicitly-drafted endpoint
# being promoted by the wiring itself — is #1088/PR #7909's (a no-status
# `create_point` becoming live). These tests pin the DIAGNOSTIC half, which is
# what keeps the residual case visible: an EXPLICITLY-draft endpoint is the one
# #1088 deliberately leaves draft, and it stays silent under that change.
# The fixtures therefore state `status="draft"` explicitly — they must not
# depend on which way the implicit default goes.

def test_6105_degenerate_draft_target_reported_not_silently_dropped(sdk):
    blocker = sdk._create_point("statement", "blocker", status="live")
    goal = sdk._create_point("statement", "GOAL - pure target", status="draft")
    set_evidence(sdk, blocker["id"], 8.0, 1.0)
    set_evidence(sdk, goal["id"], 1.0, 1.0)
    op = sdk._create_operator("NAND", blocker["id"], [goal["id"]])

    res = sdk._compute_confidence(factors=[op["id"]])

    # The healthy-looking report that hid the dropped arm...
    assert res["converged"] is True
    # ...now carries the diagnostic.
    assert res["diagnostic"] == "factors_skipped"
    assert [s["operator_id"] for s in res["skipped_factors"]] == [op["id"]]
    entry = res["skipped_factors"][0]
    assert entry["reason"] == "degenerate"
    assert entry["op_type"] == "NAND"
    assert entry["participating_inputs"] == 1
    assert {i["id"]: i["status"] for i in entry["inputs"]} == {
        blocker["id"]: "live", goal["id"]: "draft"}
    # The GOAL never voted — no posterior was ever written for it.
    assert sdk._get_point(goal["id"]).get("posterior_alpha") is None


def test_6105_skipped_factors_stash_resets_between_runs(sdk):
    """The stash is run-set state: reset at entry like _last_affected /
    _last_truncated, so a clean run never reports a previous run's skips."""
    blocker = sdk._create_point("statement", "blocker", status="live")
    goal = sdk._create_point("statement", "draft goal", status="draft")
    op = sdk._create_operator("NAND", blocker["id"], [goal["id"]])
    # A DISJOINT clean component (2 live inputs — nothing to strip).
    a = sdk._create_point("statement", "a", status="live")
    b = sdk._create_point("statement", "b", status="live")
    clean = sdk._create_operator("IMPL", a["id"], [b["id"]])

    ep = sdk._get_ep()
    ep.run([op["id"]])
    assert [s["operator_id"] for s in ep._last_skipped_factors] == [op["id"]]
    ep.run([clean["id"]])
    assert ep._last_skipped_factors == [], (
        "a run that drops nothing must not inherit the previous run's skips"
    )


def test_6105_skip_diagnostics_are_precise(sdk):
    """No crying wolf: a factor that still has 2 participating inputs is KEPT
    and not reported; a directional operator whose source was stripped reports
    its own reason. The read-only scope callers (no sink) stay side-effect
    free."""
    a = sdk._create_point("statement", "a", status="live")
    b = sdk._create_point("statement", "b", status="live")
    c = sdk._create_point("statement", "c", status="draft")
    partial = sdk._create_operator("IMPL", a["id"], [b["id"], c["id"]])

    ep = sdk._get_ep()
    seen: list[dict] = []
    factors = ep._affected_factors({a["id"], b["id"], c["id"]},
                                   include_draft=False, skipped=seen)
    assert any(f[0] == partial["id"] for f in factors), (
        "2 of 3 inputs live is NOT degenerate — the factor must still run"
    )
    assert seen == [], "a kept factor must not be reported as skipped"

    # Directional operator with a stripped idx-0 source — skipped for a
    # different reason (renumbering would invert the direction).
    draft_src = sdk._create_point("statement", "draft source", status="draft")
    t1 = sdk._create_point("statement", "t1", status="live")
    t2 = sdk._create_point("statement", "t2", status="live")
    op = sdk._create_operator("IMPL", draft_src["id"], [t1["id"], t2["id"]],
                             direction="unidirectional", promote_source=False)
    sdk._get_proj().g.query(
        "MATCH (o:Point {id:$id}) SET o.status = 'live'",
        params={"id": op["id"]},
    )
    seen2: list[dict] = []
    factors2 = ep._affected_factors({t1["id"], t2["id"]},
                                    include_draft=False, skipped=seen2)
    assert all(f[0] != op["id"] for f in factors2)
    assert [s["reason"] for s in seen2] == ["source_stripped"]
    assert seen2[0]["operator_id"] == op["id"]

    # The read-only callers pass no sink: the EP object's own stash is
    # untouched by a scope-only extraction.
    assert ep._last_skipped_factors == []


# ── #6107: a plainly-created point is born LIVE (the #1088 default) ──────
#
# The measured failure this pins (2026-09-28, a live causality map: 1
# incident, 1 goal, 1 risk, 27 causes, 224 operators). The GOAL was created
# with no explicit status and was born draft. It is an operator TARGET in all
# 27 edges, so nothing ever promoted it, and EP discarded the whole arm:
# `converged=True`, 14 iterations, 18 of 29 scored points at their prior, and
# the goal holding no confidence at all. Nothing said so.
#
# The kind here is `statement`, NOT `goal`, on purpose: by the time #1088
# landed, #7856 had already made `GOAL_KINDS` born live, so a `goal` can no
# longer reproduce the birth — `statement` is the kind that carried the old
# draft default, and it is the one still able to carry it.
#
# #1088 (owner OVERRIDES recorded on #6107) inverted the default: `live` for
# everything added to the graph, `draft` only when a caller deliberately asks.
# This is that inversion's end-to-end rail — created plainly, wired ONLY as a
# target, the factor must be KEPT and the target must vote.
#
# Non-vacuous, and precisely so: reverting the default literal alone yields
# `statuses: draft draft` on a copy — the source is NOT promoted, because
# #1088 narrowed the promotion clauses to never-set-only, so the arm never
# enters the live selector at all: `converged=True`, `iterations=0`,
# `confidences={}`, no posterior. The HISTORICAL pre-#1088 end state is
# `live draft` (its `IS NULL OR = 'draft'` clause promoted the operator's
# SOURCE while the pure target stayed draft) — the shape that produced
# `1/2 inputs stripped — degenerate`. Both shapes must red, which is why the
# run-is-not-empty assertions below are separate from the degenerate guard:
# `not skipped_factors` alone is satisfied by a run that scored nothing.

def test_6107_plainly_created_target_is_live_and_not_degenerate(sdk):
    blocker = sdk._create_point("statement", "blocker")           # no status
    goal = sdk._create_point("statement", "GOAL - pure target")   # no status
    assert sdk._get_point(blocker["id"])["status"] == "live"
    assert sdk._get_point(goal["id"])["status"] == "live", (
        "a plainly-created point must be EP-visible (#1088/#6107)"
    )
    set_evidence(sdk, blocker["id"], 8.0, 1.0)
    set_evidence(sdk, goal["id"], 1.0, 1.0)

    op = sdk._create_operator("NAND", blocker["id"], [goal["id"]])
    res = sdk._compute_confidence(factors=[op["id"]])

    # The run DID work — positive evidence, not just the absence of a skip.
    # `not skipped_factors` is also true of a run that selected nothing
    # (`iterations=0`, `confidences={}`), so it cannot carry the claim alone.
    assert (res.get("iterations") or 0) >= 1, res
    assert goal["id"] in (res.get("confidences") or {}), res.get("confidences")
    # The factor is NOT dropped as degenerate ("1/2 inputs stripped")...
    assert not res.get("skipped_factors"), res.get("skipped_factors")
    assert res.get("diagnostic") is None, res.get("diagnostic")
    # ...and the TARGET actually votes. This is the assertion the measured
    # map failed: the goal held no confidence while the run reported healthy.
    scored = sdk._get_point(goal["id"])
    assert scored.get("posterior_alpha") is not None
    assert scored.get("confidence") is not None
