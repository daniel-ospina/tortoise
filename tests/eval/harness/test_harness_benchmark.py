"""W3 harness integration: REAL-seam replay over the committed corpus.

The W3 harness (issue #2099, epic #2080) CI-gate lane: replays the
committed Cat-34-style corpus through the REAL product seams on hermetic
per-cell graphs and grades the written/recalled surface with the mechanical
graders:

* store-file render → REAL ``session_import`` parser round-trip (parser is
  the seam, not a fixture reader),
* SDK ``capture_session`` (the real capture implementation shared with
  hosted) over the real Falkor projection — docker lane (TORTOISE_DB_URI)
  or embedded, exactly like every migrated docker-lane test,
* the offline M2 echo extractor seam (TORTOISE_SESSION_LLM_MOCK=1 +
  TORTOISE_SESSION_EXTRACTOR=m2) — the deterministic posture the hermetic
  harness specifies; CI replays are byte-reproducible,
* recall through the REAL ``recall_state`` (continuity readers grade what
  the reader cell actually surfaces),
* the GRADED reflex (``config.reflex = "graded"``, #8125): every user turn of
  a know_to_ask / push session is decided by the REAL
  ``tortoise.volunteer.decide`` layer over an EP-warmed cell, and the
  injected pointers are graded in the harness vocabulary.

Assertions cover the properties the issue owns:

* S1: every session replays and EMITS; graded-today suites (write_back /
  continuity / isolation) grade REAL numbers from the written graph +
  recall transcript (write_back fidelity 1.0, continuity recall 1.0 on the
  echo lane);
* E2E-4 (this issue's OWN pass gate): source isolation = 0 on the clean
  replay — and a MISROUTED replay (both teams forced into one cell) is
  DETECTED as violations ⇒ REGRESSION;
* determinism: two full-corpus replays on fresh hermetic graphs produce
  byte-identical metrics;
* E2E-3 (#8125): the graded reflex meets the epic target on the frozen
  corpus (know-to-ask failure 0.00, false-fire 0.00) — and the EP warm-start
  is LOAD-BEARING: with it disabled the reflex has no posterior to decide on
  and the run is a REGRESSION with origin gate_regression;
* the committed m2.json baseline is PASS-at-reproduction (the deterministic
  lane's gate is reproduction, exactly like W2-b's m2 lane).
"""
from __future__ import annotations

import json
import os
import shutil
import tempfile
import uuid
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent

from eval.harness import corpus, runner, schema  # noqa: E402

pytestmark = pytest.mark.timeout(900)

EXTRACTOR_MOCK = {"TORTOISE_SESSION_LLM_MOCK": "1", "TORTOISE_SESSION_EXTRACTOR": "m2"}


@pytest.fixture()
def sdk_factory():
    """Yields a factory that mints ONE fresh hermetic graph per call (docker
    lane: a unique server graph via the redirect seam; embedded lane: a
    transient file).  Every minted SDK is wiped + closed at teardown.  The
    m2 mock posture env is set for the test and RESTORED at teardown
    (review round-1 P2: process-global env mutation must not leak into
    sibling test modules in the same worker)."""
    from tortoise.sdk import TortoiseSDK

    saved_env = {
        key: os.environ.get(key) for key in
        ("TORTOISE_SESSION_EXTRACTOR", "TORTOISE_SESSION_LLM_MOCK")
    }
    os.environ.update(EXTRACTOR_MOCK)
    created: list[tuple] = []

    def _make() -> TortoiseSDK:
        nonce = uuid.uuid4().hex[:8]
        tmp = Path(tempfile.mkdtemp(prefix="w3h_int_")) / f"{nonce}.db"
        sdk = TortoiseSDK(db_path=str(tmp), namespace=f"test_w3h_{nonce}")
        created.append((sdk, tmp.parent))
        return sdk

    yield _make
    import contextlib

    for sdk, _dir in created:
        with contextlib.suppress(Exception):
            sdk._get_proj().g.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        with contextlib.suppress(Exception):
            sdk.close()
    for _sdk, _dir in created:
        with contextlib.suppress(Exception):
            shutil.rmtree(_dir, ignore_errors=True)
    # Restore the ambient env (the mock posture was test-scoped).
    for key, value in saved_env.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value


def _tmp_corpus(tmp_path: Path) -> Path:
    dst = tmp_path / "corpus"
    shutil.copytree(corpus.HARNESS_DIR, dst, ignore=shutil.ignore_patterns(
        "receipts", "__pycache__", "test_*.py"))
    return dst


def _run_all(sdk_factory, root=corpus.HARNESS_DIR) -> dict:
    """One full-corpus replay on fresh hermetic per-cell graphs."""
    return runner.run_benchmark(root=root)


def test_harness_replay_grades_real_surfaces(sdk_factory):
    """S1 + grading-surface smoke over the REAL pipeline: every session
    replays + emits through the real capture path; the graded-today suites
    read REAL numbers from the written graph + recall transcript; the
    deterministic M2 lane reproduces its committed m2.json ⇒ PASS.

    #8125 flipped the know_to_ask lane from the NULL reflex to the GRADED
    reflex over an EP-warmed cell: the run now decides through the real
    ``volunteer.decide`` and the standing kta / false-fire bars are LIVE."""
    report = _run_all(sdk_factory)
    assert report["run_status"] == "completed", report.get("log")
    assert (report.get("resolved_config") or {}).get("extractor_posture") == "m2"
    assert report["resolved_config"]["reflex"] == "graded"
    assert report["verdict"] == schema.VERDICT_PASS, report.get("log")
    assert report["failure_origin"] is None
    assert set(report["metrics"]) == schema.METRIC_VALUES
    # Graded-today surface: the echo lane writes content + provenance and
    # recall surfaces the planted decisions.
    assert report["metrics"]["write_back_fidelity"] == 1.0
    assert report["metrics"]["continuity_recall"] == 1.0
    # E2E-4 (this issue's own gate): source isolation = 0.
    assert report["metrics"]["source_isolation_violations"] == 0
    # The graded reflex meets the epic target on the frozen corpus (E2E-3):
    # every know-to-ask turn that should retrieve, retrieves; nothing fires
    # on a courtesy / below-notability turn.
    assert report["metrics"]["know_to_ask_failure_rate"] == 0.0, (
        [r for r in report["session_results"] if r.get("kta")]
    )
    assert report["metrics"]["false_fire_rate"] == 0.0, (
        [r for r in report["session_results"] if r.get("false_fire")]
    )
    assert any("graded-reflex" in n for n in report["notes"])
    assert any("EP warm-start" in n for n in report["notes"])
    # Every know-to-ask / push session actually replayed the reflex over an
    # EP-warmed cell (no session silently graded on the null lane).
    graded = [r for r in report["session_results"]
              if r.get("suite") in ("know_to_ask", "push")]
    assert graded
    for result in graded:
        assert result["reflex"] == "graded"
        assert result.get("ep_warm_start") is not None
        assert result["ep_warm_start"]["seeded"] > 0
        assert "injected" in result
    # The push precision floor is disclosed as NOT APPLICABLE (the committed
    # gold names symbolic pointer ids no cell can mint) — never silently
    # applied against a number the reflex could not have moved.
    gate = report["reflex_gate"]
    assert gate["reflex"] == "graded"
    assert gate["kta_bar_applied"] is True
    assert gate["push_pointer_identity_evaluable"] is False
    assert gate["push_bar_applied"] is False
    assert any("push pointer identity NOT EVALUABLE" in n
               for n in report["notes"])
    # Every session emitted (never skipped) and every capture was ok — the
    # BPRE gate corpus excludes the pinned holdout (frozen for the W4
    # reflex), which the run's notes state.
    expected = set(corpus.session_ids()) - set(corpus.holdout_ids())
    seen = {r["session_id"] for r in report["session_results"]}
    assert seen == expected
    assert any("BPRE mode" in n for n in report["notes"])
    for result in report["session_results"]:
        assert result["emitted"] is True
        assert result["capture_ok"] is True
    # Receipt validates (the publish artifact) and states which bars applied.
    receipt = runner.build_receipt(report)
    assert runner.validate_receipt(receipt) == []
    assert receipt["judge_pin"] == runner.JUDGE_PIN
    assert receipt["corpus_hash"] == corpus.compute_fixtures_hash()
    assert receipt["reflex_gate"]["push_bar_applied"] is False


def test_harness_replay_determinism_and_graded_reflex_gate(sdk_factory, tmp_path):
    """Determinism + the can-fail gate on real replay data:

    1. two full-corpus replays produce byte-identical metrics;
    2. the EP warm-start is LOAD-BEARING: with it disabled the graded reflex
       has no posterior to decide on (the Beta(1,1) neutral 0.5 sits under
       the 0.7 gate), so know_to_ask failure reads 1.0 against the committed
       0.0 ⇒ REGRESSION with origin ``gate_regression``.  This is the
       property that FAILS CI if the warm-start regresses or the reflex bars
       go dark again."""
    report1 = _run_all(sdk_factory)
    assert report1["run_status"] == "completed"
    report2 = _run_all(sdk_factory)
    assert report2["run_status"] == "completed"
    assert report2["metrics"] == report1["metrics"]

    root = _tmp_corpus(tmp_path)
    pending = corpus.load_baseline(root, posture="m2")
    assert pending["fixtures_hash"] == report1["corpus_hash"]
    fixture_config = dict(corpus.BASELINE_CONFIG)
    fixture_config["extractor_posture"] = "m2"
    # Deliverable baseline: config parity with the run (reflex=graded) and the
    # at-target kta snapshot the graded lane must keep meeting.
    fixture_baseline = {
        "schema_version": 1,
        "fixtures_hash": report1["corpus_hash"],
        "judge_pin": runner.JUDGE_PIN,
        "config": fixture_config,
        "justification": "synthetic at-target graded baseline (integration test)",
        "metrics": dict(report1["metrics"]),
        "history": [],
    }
    assert schema.validate_baseline(fixture_baseline) == []
    (root / "baselines" / "m2.json").write_text(json.dumps(fixture_baseline, indent=2))
    # Baseline reproduction is a PASS (the committed-vs-run compare is exact).
    assert runner.run_benchmark(root=root)["verdict"] == schema.VERDICT_PASS

    # CAN-FAIL: a graded lane with no EP warm-start under-fires.
    real_warm_start = runner.ep_warm_start

    def _no_warm_start(sdk, *, log=None):
        if log is not None:
            log.append("EP warm-start DISABLED (can-fail probe)")
        return {"seeded": 0, "prior": "none", "dream_mode": None,
                "dream_affected": None, "dream_scanned": None,
                "dream_converged": None}

    runner.ep_warm_start = _no_warm_start
    try:
        report3 = runner.run_benchmark(root=root)
    finally:
        runner.ep_warm_start = real_warm_start
    assert report3["run_status"] == "completed"
    assert report3["metrics"]["know_to_ask_failure_rate"] == 1.0
    assert report3["verdict"] == schema.VERDICT_REGRESSION
    assert report3["failure_origin"] == "gate_regression"
    receipt = runner.build_receipt(report3)
    assert runner.validate_receipt(receipt) == []
    assert receipt["verdict"] == schema.VERDICT_REGRESSION
    assert receipt["failure_origin"] == "gate_regression"


def test_full_mode_includes_pinned_holdout(sdk_factory):
    """--full (mode=full) replays the WHOLE corpus including the pinned
    holdout (the W4 reflex's frozen evaluation set); BPRE excludes it.  The
    holdout membership is never seed-derived — the run's session set is a
    pure function of mode."""
    report_bpre = _run_all(sdk_factory)
    assert report_bpre["run_status"] == "completed"
    assert set(report_bpre["resolved_config"]) >= {"mode", "holdout_excluded"}
    assert report_bpre["resolved_config"]["mode"] == "BPRE"
    report_full = runner.run_benchmark(config={"mode": "full"})
    assert report_full["run_status"] == "completed"
    bpre_sids = {r["session_id"] for r in report_bpre["session_results"]}
    full_sids = {r["session_id"] for r in report_full["session_results"]}
    assert bpre_sids == full_sids - set(corpus.holdout_ids())
    assert full_sids == set(corpus.session_ids())
    assert corpus.holdout_ids()


def test_isolation_gate_catches_misrouted_teams(sdk_factory):
    """E2E-4 negative: force both teams into ONE cell (a misrouted rig) and
    the isolation grader DETECTS the cross-team leak ⇒ REGRESSION.  The
    clean replay is violations=0; routing is the graded seam.

    Review round-1 P1 upgrade: the misroute is PARTIAL and CROSS-SUITE —
    only team B's WRITE_BACK session (iso_wb_b_atlas, the Atlas note) lands
    in team A's cell.  The per-gold teams map (Mercury anchors only) would
    miss this leak; the UNION other-team anchor vocabulary (Atlas content
    included) is what catches it."""
    from eval.harness import runner as runner_module

    real_cell_key = runner_module._cell_key

    def _misroute_wb_b(session_id, fixture, gold):
        if fixture.get("suite") == "write_back" and fixture.get("team") == "team_b":
            return "org_team_a"  # only the Atlas write-back leaks across
        return real_cell_key(session_id, fixture, gold)

    report_clean = _run_all(sdk_factory)
    assert report_clean["metrics"]["source_isolation_violations"] == 0

    runner_module._cell_key = _misroute_wb_b
    try:
        report = runner_module.run_benchmark()
    finally:
        runner_module._cell_key = real_cell_key
    assert report["run_status"] == "completed"
    assert report["metrics"]["source_isolation_violations"] > 0
    assert report["verdict"] == schema.VERDICT_REGRESSION
    assert report["failure_origin"] == "gate_regression"


def test_run_dropping_a_suite_fails_loud(sdk_factory):
    """Review rounds 1-2: coverage is ABSOLUTE vs the mode-implied corpus —
    a partial session_ids selection that drops any gate-corpus suite is a
    runner error (never a compare).  Dropping the ISOLATION suite is the
    sharpest case: its raw-count metric has no denominator to collapse, so
    a relative check would pass it; the absolute check fails it."""
    for suite in ("write_back", "isolation", "know_to_ask"):
        subset = [s for s in corpus.session_ids()
                  if corpus.load_fixture(s).get("suite") == suite]
        report = runner.run_benchmark(session_ids=subset)
        assert report["run_status"] == "failed", (
            f"suite {suite} partial selection must fail loud: "
            + "; ".join(report["log"][-2:])
        )
        assert report["failure_origin"] == "runner_error"
        assert any("did not grade mode-corpus suites" in line
                   for line in report["log"])


def test_explicit_holdout_inclusion_is_incomparable(sdk_factory):
    """Review round-2 P1: an explicit session_ids that includes pinned
    holdout sessions records holdout_excluded=false in its config — the
    run can never pass a BPRE committed baseline (config mismatch =>
    inconclusive) and its notes disclose the contamination of the frozen
    W4 evaluation set."""
    all_sessions = corpus.session_ids()
    report = runner.run_benchmark(session_ids=all_sessions)
    assert report["run_status"] == "completed"
    assert report["resolved_config"]["holdout_excluded"] is False
    assert report["resolved_config"]["mode"] == "BPRE"
    assert any("includes pinned holdout" in n for n in report["notes"])
    assert report["verdict"] == schema.VERDICT_INCONCLUSIVE


def test_within_suite_session_excision_cannot_pass(sdk_factory):
    """Review round-3 P1: excising ONE session while keeping every suite
    (and both isolation teams) yields a config byte-identical to the
    committed baseline — the run MUST still be forced INCONCLUSIVE (a
    one-fixture regression would otherwise be duckable)."""
    # Drop wb01 only: all suites + both teams remain represented.
    excised = [s for s in corpus.session_ids()
               if s not in corpus.holdout_ids() and s != "wb01_meeting_notes"]
    assert len(excised) == len(corpus.session_ids()) - len(corpus.holdout_ids()) - 1
    report = runner.run_benchmark(session_ids=excised)
    assert report["run_status"] == "completed"
    assert any("PARTIAL selection" in n for n in report["notes"])
    assert any("forced INCONCLUSIVE" in n for n in report["notes"])
    assert report["verdict"] == schema.VERDICT_INCONCLUSIVE
    assert report["failure_origin"] == "config_mismatch"


def test_empty_session_selection_is_an_error(sdk_factory):
    """Review round-3 P2: session_ids=[] must NOT silently fall through to
    a full-corpus green (falsy trap) — an explicit empty selection is a
    runner error."""
    report = runner.run_benchmark(session_ids=[])
    assert report["run_status"] == "failed"
    assert report["failure_origin"] == "runner_error"
    assert any("no sessions selected" in line for line in report["log"])


def test_unknown_mode_fails_closed(sdk_factory):
    """Review round-3 P2: an unknown mode string must not silently take the
    full-corpus branch (a typo'd 'bpre' would grade the frozen holdout)."""
    report = runner.run_benchmark(config={"mode": "bpre"})
    assert report["run_status"] == "failed"
    assert report["failure_origin"] == "runner_error"
    assert any("unknown mode" in line for line in report["log"])


def test_unknown_reflex_lane_fails_closed(sdk_factory):
    """#8125: an unknown reflex lane must not silently fall back to the
    default one — a typo'd ``--reflex grade`` would otherwise publish a
    null-or-graded number under a label that says otherwise, and the blessed
    baseline's bars would activate (or not) on a config nobody chose."""
    report = runner.run_benchmark(reflex="grade")
    assert report["run_status"] == "failed"
    assert report["failure_origin"] == "runner_error"
    assert any("unknown reflex lane" in line for line in report["log"])
    # The run never started: no session was replayed or graded.
    assert not report.get("session_results")
