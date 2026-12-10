"""#15700 Work Unit 0 — the baseline receipt's own coarse behaviour.

Four behaviours, at the grain the owner's rule asks for (#14948): what the
baseline MEASURES, that precision is kept separate from recall, that the run is
DETERMINISTIC and ISOLATED with the measurement's own control intact, and that
its before→after grading cannot reward a regression.

⛔ Nothing here pins a number a later Work Unit is supposed to MOVE. The
baseline's failures (a paraphrase that is not folded) are what #15700 exists to
fix, so an assertion of the form `paraphrase_duplicate_points > 0` would red on
the very commit that lands the fix and push the next lane onto the re-pin
treadmill AGENTS.md forbids. The values live in the RECEIPT; the assertions here
are the properties that must hold at every head — precision is never spent, the
measurement machinery still separates same from different, the run stays
hermetic, and the grading stays one-directional per metric.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools import measure_reingest_dedup as baseline

REQUIRED_AXES = ("exact_reingest", "paraphrase_reingest", "never_across",
                 "authored_parity")


@pytest.fixture(scope="module")
def receipt():
    """One offline receipt, reused: the run is the expensive part."""
    return baseline.run_offline()


def test_a_tool_only_diff_selects_its_own_pins():
    """The instrument's own diff must run the cases that pin it.

    `tools/` is swallowed by `ci_selection`'s `NON_PYTHON_PREFIXES`, so before
    this change the one diff that can silently break the before/after evidence
    Work Unit 5 must attach (a wrong gate transcription, a metric that stops
    reading) selected NO surface and ran none of this file.
    """
    import subprocess

    from tools import ci_selection

    manifest = ci_selection.load_manifest()
    result = ci_selection.select(["tools/measure_reingest_dedup.py"],
                                 "pull_request", manifest)
    assert "core" in result["surfaces"], result["surfaces"]
    assert "test_15700_baseline_script.py" in result["test_files"]
    # And the public CLI agrees (the path a maintainer would use).
    out = subprocess.run(
        [sys.executable, str(Path(__file__).resolve().parent.parent
                             / "tools" / "ci_selection.py"),
         "--changed-files", "tools/measure_reingest_dedup.py"],
        capture_output=True, text=True, timeout=120, check=False)
    assert out.returncode == 0, out.stderr[-400:]
    assert "test_15700_baseline_script.py" in out.stdout


def test_the_offline_receipt_measures_the_four_axes_within_isolation(receipt):
    """Every axis reports, precision is clean, and nothing ambient was used.

    The assertions are the PROPERTIES #15700 WU 0 must hold at any commit:
    the receipt is machine-readable, all four axes are present, the
    never-across guard folds NOTHING (a fold there is silent memory loss —
    D12/O4), the run contacted no external backend, and the authored door is
    actually driving the real SDK (an axis that silently measured nothing
    would otherwise read as a pass).
    """
    from tortoise.extractor_v2 import fold_allowed

    assert receipt["tool"] == baseline.TOOL
    assert receipt["mode"] == "offline"
    assert "commit" in receipt["head"]

    # A receipt that can be written and read back is the deliverable.
    assert json.loads(json.dumps(receipt)) == receipt

    for axis in REQUIRED_AXES:
        assert axis in receipt["axes"], f"axis {axis} is missing from the receipt"

    # Precision: the adversarial fixture never folds, with or without a hostile
    # adjudicator — and the fixture really is adversarial (each pair is refused
    # by the production boundary, so a passing test cannot be a fixture that
    # quietly stopped asking the question).
    assert receipt["metrics"]["never_across_unsafe_folds"] == 0
    assert receipt["metrics"]["never_across_hostile_unsafe_folds"] == 0
    assert receipt["metrics"]["never_across_contradictions_collapsed"] == 0
    rows = receipt["axes"]["never_across"]["pairs"]
    assert len(rows) == len(baseline.NEVER_ACROSS_PAIRS) >= 10
    for row in rows:
        # Every pair is refused a fold, and the receipt names the dimension the
        # refusal rests on — a dimension-less refusal would mean the fixture
        # stopped being adversarial.
        assert not fold_allowed(row["a"], row["b"]), row["category"]
        assert row["boundary_dimension"] is not None, row["category"]
        if row["kind"] == "rival":
            # A rival may be neither folded nor superseded by the lexical
            # boundary, so both flags must hold together.
            assert row["identity_dimensions"], row["category"]
            assert row["supersede_allowed"] is False, row["category"]
        else:
            # A changed VALUE is the one case a value revision exists for. ⛔ The
            # OUTCOME WORD is not asserted: the tool discloses that a value
            # revision is "recorded, not graded", and Work Unit 2 renames this
            # outcome (`UPDATE` -> `SUPERSEDE`). Pinning the word would red on a
            # designed change and invite a re-pin.
            assert isinstance(row["decision"], str) and row["decision"], row["category"]
    assert receipt["axes"]["never_across"]["rivals_supersedable"] == 0
    # The other half of D12/O4: a rival may be neither folded NOR superseded, and
    # a fold-only predicate cannot see a silent retirement.
    assert receipt["metrics"]["never_across_rivals_superseded"] == 0

    # Isolation: no external target was contacted. The temp-graph check is
    # derived from the FILESYSTEM, not from the receipt's own self-report.
    assert receipt["isolation"]["target"].startswith("none")
    assert receipt["isolation"]["temp_graph_removed"] is True

    # The authored axis drove the real SDK: it must have minted Points in its
    # own temp graph, the exact repeat must have folded onto the first, and the
    # graph's own count must agree with the row-level outcomes (a skipped write
    # and a doubled count would otherwise both read as success).
    authored = receipt["axes"]["authored_parity"]
    # ⛔ The OUTCOME WORDS are not asserted: #15144's `identity.outcome`
    # vocabulary (`minted`/`merged`) is Work Unit 2's to rename, and pinning it
    # here would red on that designed change. What must hold at every head is
    # the DELTA: the first write mints, the exact repeat does not, and the
    # `dedup=False` bypass mints regardless of the word.
    assert authored["rows"]["first_write"]["point_delta"] == 1
    assert authored["rows"]["exact_repeat"]["point_delta"] == 0
    assert authored["rows"]["dedup_false_bypass"]["point_delta"] == 1
    for row in authored["rows"].values():
        assert isinstance(row["identity_outcome"], str) and row["identity_outcome"]
    minted_rows = sum(1 for row in authored["rows"].values() if row["minted"])
    assert authored["points_total"] == minted_rows > 0


def test_the_receipt_keeps_precision_separate_from_recall(receipt):
    """Precision must hold at every head; recall is reported, never asserted.

    Axis 3 is the property that may never be spent: a fold across a
    distinguishing difference is silent memory loss (D12/O4), so it is asserted
    at ZERO whatever the recall half reports. The recall half is asserted
    STRUCTURALLY only — that the receipt states a verdict for it and reports
    both id spellings — because Work Units 1-5 change what those numbers read.
    """
    metrics = receipt["metrics"]
    verdict = receipt["verdict"]

    assert verdict["precision_clean"] is True
    assert isinstance(verdict["recall_clean"], bool)
    assert isinstance(verdict["baseline_failures"], list)

    # Recall metrics are RECORDED (the receipt is the baseline) and are ints,
    # not pinned to a value: after the fix they are expected to move.
    for name in ("paraphrase_duplicate_points", "paraphrase_source_attachments"):
        assert isinstance(metrics[name], int), name

    # The model-call count is REPORTED, never graded: 0 is what today's ladder
    # costs AND the defect, so a `zero` direction would call the fix a
    # regression. It must be visible, and it must be outside `metrics`.
    assert receipt["cost"]["graded"] is False
    assert isinstance(receipt["cost"]["offline_adjudication_calls"], int)
    assert not any(k in metrics for k in ("reingest_llm_calls", "capture_llm_calls"))

    # ⛔ A fold the shipped handler SKIPPED links nothing. Recounted here from the
    # rows so a regression in the tool's own bookkeeping cannot pass: the recall
    # metric must never improve on a witness-loss state.
    corpus = receipt["axes"]["paraphrase_reingest"]["corpus_pair"]
    attachable = sum(1 for r in corpus["second_ingest"]
                     if not r["minted"] and not r["skipped_fold"])
    assert corpus["source_attachments"] == attachable
    assert corpus["folded"] == attachable

    # The two id spellings answer different questions and are both reported:
    # the shipped handler gates the fold on the surviving Point's `pt_` prefix,
    # so a single spelling would hide either a fold the product cannot perform
    # or a witness it silently loses.
    # ⛔ Property, not enumeration: the two id spellings are what the axis
    # measures, but a later Work Unit may legitimately collapse them (work unit 3
    # deletes the `pt_`-prefix gate the difference rests on), so the test asserts
    # that BOTH spellings are reported with the per-scenario counters, not the
    # ledger's internal key names as a closed set.
    by_style = receipt["axes"]["exact_reingest"]["by_id_style"]
    assert len(by_style) >= 2
    for style_rows in by_style.values():
        for scenario in ("same_url", "different_url"):
            assert "skipped_folds" in style_rows[scenario]
            assert "source_link_delta" in style_rows[scenario]

    # The decision layer is deterministic: the same bytes give the same deltas,
    # so a before/after comparison can never move for a run-to-run reason.
    assert baseline._axis_exact_reingest() == receipt["axes"]["exact_reingest"]
    assert baseline._axis_never_across() == receipt["axes"]["never_across"]


def test_an_offline_run_gives_the_callers_environment_back():
    """The scrub is scoped — an in-process caller keeps its own backends.

    ⛔ This is the #2062 class, measured on this file's first review: the tool
    pops `TORTOISE_DB_URI` and 16 more names, and this test suite is an
    IN-PROCESS caller. Without a restore, every module collected later in the
    same pytest process loses the lane URI and the docker leg silently
    certifies embedded behaviour (and `embedded_only` tests stop skipping).
    """
    import os

    keep = {
        "TORTOISE_DB_URI": "docker://:pw@127.0.0.1:19001/probe",
        "TORTOISE_RECORD_DSN": "postgresql://u:p@127.0.0.1:5432/probe",
        "TORTOISE_SESSION_LLM_MOCK": "",
    }
    os.environ.update(keep)
    try:
        receipt = baseline.run_offline()
        # The scrub really happened DURING the run, and is reported.
        assert set(receipt["isolation"]["ambient_scrubbed"]) >= {
            "TORTOISE_DB_URI", "TORTOISE_RECORD_DSN"}
        # …and every value is back afterwards, exactly as it was.
        for name, value in keep.items():
            assert os.environ.get(name) == value, name
    finally:
        for name in keep:
            os.environ.pop(name, None)


def test_the_claim_ledger_still_separates_same_from_different():
    """The measurement's own control: identical folds, unrelated does not.

    Without this a ledger that folded EVERYTHING (or nothing) would make axis 2
    read as a product finding. Both legs hold at any head, so the control does
    not have to be re-pinned when the product is fixed.
    """
    ledger = baseline._ClaimLedger()
    first = ledger.ingest(baseline.PARAPHRASE_A, "session:doc-02")
    repeat = ledger.ingest(baseline.PARAPHRASE_A, "session:doc-03")
    unrelated = ledger.ingest(
        "Priya Nair owns account onboarding.", "session:doc-04")

    assert first["minted"]
    assert repeat["minted"] is None, "identical content must not mint a Point"
    assert repeat["source_link_delta"] == 1
    assert unrelated["minted"], "an unrelated claim must never fold into it"
    assert ledger.point_count() == 2


def test_comparison_grades_each_metric_in_its_own_direction():
    """A fix may not buy recall by spending precision — the comparison says so.

    Driven with two crafted receipts rather than two measured ones: the point
    is the GRADING, and a measured pair would tie the test to a commit.
    """

    def _receipt(**over):
        base = {name: 0 for name in baseline.METRIC_DIRECTIONS}
        base.update({"authored_exact_folded": True,
                     "authored_bypass_minted": True})
        base.update(over)
        return {"mode": "offline", "head": {"commit": "test"}, "metrics": base}

    # A genuine improvement: the paraphrase folds, nothing else moves.
    improved = baseline.compare(
        _receipt(paraphrase_duplicate_points=2),
        _receipt(paraphrase_duplicate_points=0,
                 paraphrase_source_attachments=2))
    assert improved["safe"] is True
    assert "paraphrase_duplicate_points" in improved["improvements"]

    # The regression the split exists to catch: recall bought with precision.
    traded = baseline.compare(_receipt(), _receipt(never_across_unsafe_folds=1))
    assert traded["safe"] is False
    assert traded["regressions"] == ["never_across_unsafe_folds"]

    # ⛔ A `zero` metric the BEFORE receipt never carried is graded on its own
    # value, never waved through as "new": measured in review, an after-receipt
    # with 9 rivals superseded graded `new` and the comparison said safe while
    # that receipt's own verdict said `precision_clean=False`.
    no_baseline = _receipt()
    del no_baseline["metrics"]["never_across_rivals_superseded"]
    unbaselined = baseline.compare(
        no_baseline, _receipt(never_across_rivals_superseded=9))
    assert unbaselined["safe"] is False
    assert "never_across_rivals_superseded" in unbaselined["regressions"]
    # …and with a clean value it is not a regression either.
    assert baseline.compare(
        no_baseline, _receipt())["safe"] is True

    # A metric that VANISHES is a regression, not "ungraded": a refactor that
    # renames a recall metric must not pass the gate silently.
    dropped = _receipt()
    del dropped["metrics"]["paraphrase_duplicate_points"]
    vanished = baseline.compare(_receipt(paraphrase_duplicate_points=2), dropped)
    assert vanished["safe"] is False
    assert "paraphrase_duplicate_points" in vanished["regressions"]

    # Two receipts from different instruments are not a before/after at all.
    other_mode = _receipt()
    other_mode["mode"] = "container"
    mismatch = baseline.compare(_receipt(), other_mode)
    assert mismatch["comparable"] is False and mismatch["safe"] is False


def test_a_shared_or_live_graph_is_refused_before_anything_runs():
    """Isolation is a refusal, not a convention (#5084's shared instances)."""
    for uri in (
        "docker://:falkordb@localhost:6379/tortoise_test_matrix",
        "docker://:falkordb@localhost:16379/tortoise_test_matrix",
        "docker://:falkordb@localhost:16420/live-v5",
    ):
        with pytest.raises(baseline.IsolationError):
            baseline.assert_isolated_target(uri)

    # A private port on a REMOTE host is not this lane's throwaway graph either:
    # the port check alone certified it (measured in review).
    for uri in (
        "docker://:pw@prod-falkor.example.com:16420/scratch",
        "docker://:pw@10.0.0.5:16420/scratch",
    ):
        with pytest.raises(baseline.IsolationError):
            baseline.assert_isolated_target(uri)

    # This lane's own ephemeral port is the shape the tool accepts.
    baseline.assert_isolated_target(
        "docker://:falkordb@127.0.0.1:16420/xv15700_probe")


def test_the_env_scrub_restores_names_the_run_itself_sets():
    """A variable SET inside the scrub must not survive it either.

    The `--container` lane installs the lane URI and ports inside the block. A
    restore that only replays names it POPPED left a DEAD `TORTOISE_DB_URI`
    pointing at a container the same run had removed — the #2062 poisoning one
    function over. `also_restore` is the mechanism that fixes it.
    """
    import os

    for name in ("TORTOISE_DB_URI", "TORTOISE_TEST_DOCKER_PORT"):
        os.environ.pop(name, None)
    try:
        with baseline._no_ambient_backends(
                also_restore=("TORTOISE_DB_URI", "TORTOISE_TEST_DOCKER_PORT")):
            os.environ["TORTOISE_DB_URI"] = "docker://:pw@127.0.0.1:1/dead"
            os.environ["TORTOISE_TEST_DOCKER_PORT"] = "1"
        assert "TORTOISE_DB_URI" not in os.environ
        assert "TORTOISE_TEST_DOCKER_PORT" not in os.environ
    finally:
        for name in ("TORTOISE_DB_URI", "TORTOISE_TEST_DOCKER_PORT"):
            os.environ.pop(name, None)
