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
            # A changed VALUE is the one case UPDATE exists for.
            assert row["decision"] == "UPDATE", row["category"]
    assert receipt["axes"]["never_across"]["rivals_supersedable"] == 0

    # Isolation: no external target was contacted. The temp-graph check is
    # derived from the FILESYSTEM, not from the receipt's own self-report.
    assert receipt["isolation"]["target"].startswith("none")
    assert receipt["isolation"]["temp_graph_removed"] is True

    # The authored axis drove the real SDK: it must have minted Points in its
    # own temp graph, the exact repeat must have folded onto the first, and the
    # graph's own count must agree with the row-level outcomes (a skipped write
    # and a doubled count would otherwise both read as success).
    authored = receipt["axes"]["authored_parity"]
    assert authored["rows"]["first_write"]["identity_outcome"] == "minted"
    assert authored["rows"]["exact_repeat"]["identity_outcome"] == "merged"
    assert authored["rows"]["dedup_false_bypass"]["identity_outcome"] == "minted"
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
    for name in ("paraphrase_duplicate_points", "paraphrase_source_attachments",
                 "reingest_llm_calls"):
        assert isinstance(metrics[name], int), name

    # The two id spellings answer different questions and are both reported:
    # the shipped handler gates the fold on the surviving Point's `pt_` prefix,
    # so a single spelling would hide either a fold the product cannot perform
    # or a witness it silently loses.
    by_style = receipt["axes"]["exact_reingest"]["by_id_style"]
    assert set(by_style) == {baseline._ClaimLedger.CONTENT_ADDRESSED,
                             baseline._ClaimLedger.MINTED}

    # The decision layer is deterministic: the same bytes give the same deltas,
    # so a before/after comparison can never move for a run-to-run reason.
    assert baseline._axis_exact_reingest() == receipt["axes"]["exact_reingest"]
    assert baseline._axis_never_across() == receipt["axes"]["never_across"]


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


def test_a_shared_or_live_graph_is_refused_before_anything_runs():
    """Isolation is a refusal, not a convention (#5084's shared instances)."""
    for uri in (
        "docker://:falkordb@localhost:6379/tortoise_test_matrix",
        "docker://:falkordb@localhost:16379/tortoise_test_matrix",
        "docker://:falkordb@localhost:16420/live-v5",
    ):
        with pytest.raises(baseline.IsolationError):
            baseline.assert_isolated_target(uri)

    # This lane's own ephemeral port is the shape the tool accepts.
    baseline.assert_isolated_target(
        "docker://:falkordb@127.0.0.1:16420/xv15700_probe")
