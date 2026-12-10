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

#: The graded metrics the axes emit as BOOLEANS (the rest are counts).
_BOOLEAN_METRICS = frozenset({
    "paraphrase_narrow_folded",
    "authored_exact_folded",
    "authored_paraphrase_folded",
    "authored_bypass_minted",
})


def _clean_metrics(**over: object) -> dict[str, object]:
    """A metric surface in which EVERY graded metric is at its good value.

    ⛔ The good value is not "0" for the whole surface: a `higher` metric at 0
    means the good thing did not happen, and `compare()` grades an UNCHANGED
    red metric unsafe on either direction. A fixture of all-zeros is therefore
    a FAILING receipt, and asserting `safe is True` on it pinned the very
    false PASS review found (an unchanged failing `higher` metric read clean).
    `zero` -> 0, `higher` -> 1 (`True` for the four booleans the axes emit, so
    the fixture has the same TYPES as a real receipt); callers override what
    they test.
    """
    clean: dict[str, object] = {
        name: (0 if direction == "zero" else 1)
        for name, direction in baseline.METRIC_DIRECTIONS.items()
    }
    for name in _BOOLEAN_METRICS:
        clean[name] = True
    clean.update(over)
    return clean


def _red_value(metric: str) -> object:
    """The failing value of a graded metric, in its own direction."""
    if baseline.METRIC_DIRECTIONS[metric] == "zero":
        return 3
    return False if metric in _BOOLEAN_METRICS else 0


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

    # ⛔ The two hand-maintained literals must agree: a metric published by
    # `_metrics()` with no entry in `METRIC_DIRECTIONS` grades `ungraded` at
    # every head — a row in the table that `--compare` cannot score.
    assert set(receipt["metrics"]) == set(baseline.METRIC_DIRECTIONS)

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
    # a fold-only predicate cannot see a silent retirement. ⛔ Graded FAIL-CLOSED
    # on the decision WORD: for a rival the only safe decision is the ADD word,
    # so a Work Unit that RENAMES the retirement word (UPDATE -> SUPERSEDE) is
    # still counted instead of reading a silent 0 — the false PASS a
    # word-matching predicate (`== "UPDATE"`) produced on a designed rename.
    assert receipt["metrics"]["never_across_rivals_closed"] == 0
    assert all(row["decision"] == "ADD"
               for row in rows if row["kind"] == "rival"), (
                   "a rival must be decided ADD — any other word closed it")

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
    for name in ("paraphrase_duplicate_points", "paraphrase_source_attachments",
                 "paraphrase_skipped_folds"):
        assert isinstance(metrics[name], int), name
    # ⛔ The WITNESS half is graded, not merely recorded: a fold on the corpus
    # pair's second document that the shipped handler SKIPS leaves that
    # document's provenance with nowhere to land, so `duplicate_points 0` alone
    # would read as recall FIXED while the receipt lost a source. Ungraded, that
    # state compared `safe` (measured: fold-but-skip gave dup 0 / attach 0).
    assert metrics["paraphrase_skipped_folds"] == 0
    assert baseline.METRIC_DIRECTIONS["paraphrase_skipped_folds"] == "zero"

    # The model-call count is NOT MEASURED offline and is therefore NOT
    # published as a number: the ladder takes the arbiter's verdict as an
    # ARGUMENT and consults no model, so a `0` here would be a literal that
    # reads 0 after every Work Unit too (measured in review: the field was
    # initialised, read twice and never incremented). The counted figure is the
    # container capture block's, and the blind spot must be DECLARED.
    assert receipt["cost"]["graded"] is False
    assert receipt["cost"]["offline_adjudication_calls"] is None
    assert any("RE-INGEST ADJUDICATION CALLS" in entry
               for entry in receipt["coverage"]["does_not_measure"]), (
                   "an unmeasured figure must be declared in coverage")
    assert not any(k in metrics for k in ("reingest_llm_calls", "capture_llm_calls"))

    # ⛔ `source_attachments` and `folded` are two facts, not one expression
    # under two names. The attachment count is recounted here from the LEDGER's
    # own graph delta — a derivation independent of the tool's bookkeeping, which
    # reads the shipped stage-2 word: a row attached iff it linked a source to a
    # Point that already existed. `folded` is the DECISION count and cannot be
    # derived from the graph alone (a skipped fold and an idempotent same-source
    # re-read both leave the links untouched), so it is re-asserted from the row
    # flags — a consistency check, not an independent one. The SPLIT itself is
    # graded where the ledger really folds, in
    # `test_the_claim_ledger_still_separates_same_from_different`: on this corpus
    # pair both second-pass rows are ADDs at this head, so the three assertions
    # below are true-but-vacuous and guard only the aggregate arithmetic.
    corpus = receipt["axes"]["paraphrase_reingest"]["corpus_pair"]
    second = corpus["second_ingest"]
    attached = sum(1 for r in second
                   if not r["minted"] and r["source_link_delta"] == 1)
    folded = sum(1 for r in second
                 if not r["minted"] and not r["skipped_fold"])
    assert corpus["source_attachments"] == attached
    assert corpus["folded"] == folded
    # Separately derived, so they are ALLOWED to differ — and a fold that
    # skipped links nothing, so it can never count as an attachment.
    assert corpus["source_attachments"] <= corpus["folded"]
    # ⛔ And the D12/O4 content-preservation question is NOT answered here: the
    # ledger never rewrites a stored content, so `canonical_content_mutated`
    # could only ever read False — an inert self-report a reader took as
    # evidence about the PRODUCT's fold write path. Deleted, and declared
    # unmeasured, like `reingest_llm_calls`.
    assert "canonical_content_mutated" not in corpus
    assert any("CONTENT PRESERVATION" in entry
               for entry in receipt["coverage"]["does_not_measure"])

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


def test_git_cannot_answer_is_None_and_the_receipt_path_stays_per_worktree(
        tmp_path, monkeypatch):
    """The CONTRACT `_head()` folds, and the key the receipt path is built on.

    ⛔ Both were unpinned: reverting `_git()`'s `None` to `return
    out.stdout.strip()` (the `""`-on-failure shape that made a measurement read
    as verified-clean at commit `""`) left the suite 12/12 green, because the
    other test monkeypatches `_git` ITSELF. This drives the real function
    against a command that exits non-zero.
    """
    assert baseline._git("rev-parse", "--verify", "no-such-ref-15700") is None
    assert baseline._git("rev-parse", "HEAD")  # a real answer is a string

    # ⛔ And when git is silent the receipt path must still be per-WORKTREE: the
    # old `"nogit"` literal gave every checkout on the box the same
    # /tmp/pi-15700-receipt-nogit/<mode>.json — #729's collision, restored.
    monkeypatch.setattr(baseline, "_git", lambda *args: None)
    here = baseline._git_dir_key()
    monkeypatch.setattr(baseline, "REPO_ROOT", tmp_path)
    there = baseline._git_dir_key()
    assert len(here) == 12 and here != "nogit"
    assert here != there


def test_a_receipt_whose_provenance_is_UNKNOWN_never_reads_as_clean(receipt):
    """`_git()` failing is "we could not ask", never "verified clean".

    ⛔ `_git()` used to return `""` on OSError / a 30 s timeout / a non-zero
    exit, and `_head()` folded that into `dirty: False` at commit `""` — so a
    measurement taken where git could not answer (a loaded cell, a non-git
    checkout) published provenance nobody could verify, and the dirty-receipt
    warning could never fire for it. The marker is what a reader acts on.
    """
    blind = json.loads(json.dumps(receipt))
    blind["head"]["dirty"] = None
    assert "tree state unknown" in baseline.render_summary(blind)
    blind["head"]["dirty"] = True
    assert "dirty tree" in baseline.render_summary(blind)


def test_the_verdict_names_every_failing_graded_metric(receipt):
    """A red graded metric must appear in the machine-readable verdict.

    ⛔ `verdict` is the summary a Work-Unit-5 lane reads. At this head axis 1's
    SDK-minted leg skips three folds — the summary TABLE says "witness lost" —
    and no verdict field named it, so a receipt could read clean over its own
    red `zero` metric (measured: driving `_verdict` with the paraphrase halves
    fixed and the minted leg red returned `baseline_failures: []`). Driven here
    with crafted metric dicts, so nothing a Work Unit must MOVE is pinned — the
    live receipt is used only to prove the two agree at this head.
    """
    base = _clean_metrics()
    clean = baseline._verdict(base)
    assert clean["baseline_failures"] == []
    assert clean["precision_clean"] is True and clean["recall_clean"] is True

    for metric, label in (("exact_minted_id_skipped_folds",
                           "exact_minted_witness_lost"),
                          ("paraphrase_skipped_folds",
                           "paraphrase_witness_lost"),
                          ("paraphrase_narrow_folded",
                           "paraphrase_narrow_not_folded"),
                          ("authored_exact_folded",
                           "authored_exact_not_folded"),
                          ("authored_bypass_minted",
                           "authored_bypass_not_minted"),
                          ("exact_different_url_skipped_folds",
                           "exact_different_url_witness_lost")):
        verdict = baseline._verdict(dict(base, **{metric: _red_value(metric)}))
        assert label in verdict["baseline_failures"], metric
        if metric in ("exact_minted_id_skipped_folds",
                      "exact_different_url_skipped_folds",
                      "paraphrase_skipped_folds"):
            assert verdict["recall_clean"] is False, metric

    # ⛔ The CLASS, not the three instances: every graded metric reddened on its
    # own must reach the machine-readable summary. Measured in review, the three
    # above were read by NO field — `authored_exact_folded` and
    # `authored_bypass_minted` by none at all, so a receipt whose authored exact
    # repeat started duplicating printed `baseline_failures=none` with both
    # `*_clean` flags True.
    unread = [metric for metric in baseline.METRIC_DIRECTIONS
              if not baseline._verdict(
                  dict(base, **{metric: _red_value(metric)}))["baseline_failures"]]
    assert unread == [], f"graded metric(s) no verdict field names: {unread}"

    # ⛔ The LABEL has to name the state the number actually reports. The
    # same-URL source-link delta is a sum of per-row appends and never negative
    # (`_ClaimLedger.ingest` only ever appends a link or seeds one), so a red
    # reading there is an EXTRA/duplicated link, not a lost one — a lane
    # dispatched by a "lost" label would hunt provenance loss on the one axis
    # that structurally cannot see it.
    assert baseline._verdict(
        dict(base, exact_same_url_source_link_delta=1))["baseline_failures"] == [
            "exact_same_url_source_link_duplicated"]

    # The live receipt agrees: whatever its own numbers are, a red minted leg can
    # only appear in the verdict if the verdict reads the metric.
    if receipt["metrics"]["exact_minted_id_skipped_folds"]:
        assert "exact_minted_witness_lost" in \
            receipt["verdict"]["baseline_failures"]
        assert receipt["verdict"]["recall_clean"] is False


def test_an_offline_run_gives_the_callers_environment_back(monkeypatch):
    """The scrub is scoped — an in-process caller keeps its own backends.

    ⛔ This is the #2062 class, measured on this file's first review: the tool
    pops `TORTOISE_DB_URI` and 16 more names, and this test suite is an
    IN-PROCESS caller. Without a restore, every module collected later in the
    same pytest process loses the lane URI and the docker leg silently
    certifies embedded behaviour (and `embedded_only` tests stop skipping).
    ⛔ `monkeypatch`, not raw `os.environ.update(...)`/`pop`: the guard's
    mutation census cannot see the `update()` spelling, so a raw write here
    was a leak shape neither arm could report — bounded only by conftest's
    autouse fixture, which the guard explicitly does not credit.
    """
    import os

    keep = {
        "TORTOISE_DB_URI": "docker://:pw@127.0.0.1:19001/probe",
        "TORTOISE_RECORD_DSN": "postgresql://u:p@127.0.0.1:5432/probe",
        "TORTOISE_SESSION_LLM_MOCK": "",
    }
    for name, value in keep.items():
        monkeypatch.setenv(name, value)
    receipt = baseline.run_offline()
    # The scrub really happened DURING the run, and is reported.
    assert set(receipt["isolation"]["ambient_scrubbed"]) >= {
        "TORTOISE_DB_URI", "TORTOISE_RECORD_DSN"}
    # …and every value is back afterwards, exactly as it was.
    for name, value in keep.items():
        assert os.environ.get(name) == value, name


def test_the_claim_ledger_still_separates_same_from_different(monkeypatch):
    """The measurement's own control: identical folds, unrelated does not.

    Without this a ledger that folded EVERYTHING (or nothing) would make axis 2
    read as a product finding. Both legs hold at any head, so the control does
    not have to be re-pinned when the product is fixed.
    """
    ledger = baseline._ClaimLedger()
    first = ledger.ingest(baseline.PARAPHRASE_A, "session:doc-02")
    repeat = ledger.ingest(baseline.PARAPHRASE_A, "session:doc-03")

    assert first["minted"]
    assert repeat["minted"] is None, "identical content must not mint a Point"
    assert repeat["source_link_delta"] == 1
    # ⛔ The WRITE half of the split, graded where the ledger actually folds: a
    # new source on a known fact attaches. `corpus_pair.second_ingest` is all
    # ADDs at this head, so the receipt-level aggregate cannot be the only place
    # this is asserted — a `attached` that never becomes True would pass there.
    assert repeat["attached"] is True
    assert repeat["same_source_noop"] is False

    # …and a re-read of the SAME source folds (decision) yet attaches NOTHING
    # (write): the two published counts exist to disagree, and this is the case
    # they disagree on. Before the fix both were one expression and this row
    # counted as an attachment while the graph gained no link.
    same_source = ledger.ingest(baseline.PARAPHRASE_A, "session:doc-03")
    assert same_source["minted"] is None
    assert same_source["attached"] is False
    assert same_source["same_source_noop"] is True
    assert same_source["source_link_delta"] == 0

    unrelated = ledger.ingest(
        "Priya Nair owns account onboarding.", "session:doc-04")

    assert unrelated["minted"], "an unrelated claim must never fold into it"
    assert ledger.point_count() == 2

    # ⛔ And the AGGREGATION of the split, not just the row flags: the count must
    # be of LINKS, not of folds. On these three rows the pre-fix expression
    # (`not minted and not skipped_fold`) reads 2 while only ONE source was ever
    # linked — so this pins `_attachment_count` against a discriminating row set
    # (the corpus pair itself cannot produce one: its second pass is a different
    # source and all ADDs at this head).
    #
    # ⛔ And the RECEIPT FIELD must be derived from it. Driven here with the
    # axis's two source keys set to the SAME key, which is the only state where
    # the two derivations disagree (the second pass is then an idempotent
    # re-read: it folds and attaches nothing). Reverting the field to the folded
    # expression reds this — measured.
    with monkeypatch.context() as patch:
        # Exact repeats, so the second pass is a re-read of a fact the first pass
        # already holds (and of the SAME source, which is what makes it attach
        # nothing).
        patch.setattr(baseline, "GOAL_WORDING_B_SENTENCES",
                      tuple(baseline.GOAL_WORDING_A_SENTENCES))
        same_source_axis = baseline._axis_paraphrase_reingest(
            first_source="session:doc-03", second_source="session:doc-03")
    same_pair = same_source_axis["corpus_pair"]
    assert same_pair["folded"] > 0
    assert same_pair["source_attachments"] == 0
    assert same_pair["source_attachments"] == baseline._attachment_count(
        same_pair["second_ingest"])
    rows = [first, repeat, same_source]
    assert baseline._attachment_count(rows) == 1
    assert sum(1 for r in rows
               if not r["minted"] and not r["skipped_fold"]) == 2


def test_comparison_grades_each_metric_in_its_own_direction():
    """A fix may not buy recall by spending precision — the comparison says so.

    Driven with two crafted receipts rather than two measured ones: the point
    is the GRADING, and a measured pair would tie the test to a commit.
    """

    def _receipt(**over):
        base = _clean_metrics()
        base.update(over)
        return {"tool": baseline.TOOL, "schema_version": baseline.SCHEMA_VERSION,
                "mode": "offline", "head": {"commit": "test", "dirty": False},
                "metrics": base}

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
    del no_baseline["metrics"]["never_across_rivals_closed"]
    unbaselined = baseline.compare(
        no_baseline, _receipt(never_across_rivals_closed=9))
    assert unbaselined["safe"] is False
    assert "never_across_rivals_closed" in unbaselined["regressions"]
    # …and with a clean value it is not a regression either.
    assert baseline.compare(
        no_baseline, _receipt())["safe"] is True

    # ⛔ A PARTIAL fix of a `zero` metric is progress, NOT a regression — and it
    # is still not permission: `3 -> 1` must be distinguishable from `3 -> 4` in
    # both directions, while neither may report the run safe.
    partial = baseline.compare(_receipt(never_across_unsafe_folds=3),
                               _receipt(never_across_unsafe_folds=1))
    assert [r["status"] for r in partial["rows"]
            if r["metric"] == "never_across_unsafe_folds"] == [
                "improved-but-failing"]
    assert partial["still_failing"] == ["never_across_unsafe_folds"]
    assert partial["regressions"] == []
    assert partial["safe"] is False
    worse = baseline.compare(_receipt(never_across_unsafe_folds=3),
                             _receipt(never_across_unsafe_folds=4))
    assert worse["regressions"] == ["never_across_unsafe_folds"]
    assert worse["still_failing"] == []
    assert worse["safe"] is False
    # …and the fully-fixed move is the only one that counts as an improvement.
    fixed = baseline.compare(_receipt(never_across_unsafe_folds=3),
                             _receipt(never_across_unsafe_folds=0))
    assert fixed["improvements"] == ["never_across_unsafe_folds"]
    assert fixed["safe"] is True

    # ⛔ A `zero` metric that did NOT move is not permission either: `3 -> 3`
    # means the AFTER receipt still reds its own precision verdict, so the
    # comparison may not certify it — the quietest route to a false PASS.
    unmoved = baseline.compare(_receipt(never_across_unsafe_folds=3),
                               _receipt(never_across_unsafe_folds=3))
    assert [r["status"] for r in unmoved["rows"]
            if r["metric"] == "never_across_unsafe_folds"] == ["unchanged"]
    assert unmoved["still_failing"] == ["never_across_unsafe_folds"]
    assert unmoved["safe"] is False

    # A metric that VANISHES is a regression, not "ungraded": a refactor that
    # renames a recall metric must not pass the gate silently.
    dropped = _receipt()
    del dropped["metrics"]["paraphrase_duplicate_points"]
    vanished = baseline.compare(_receipt(paraphrase_duplicate_points=2), dropped)
    assert vanished["safe"] is False
    assert "paraphrase_duplicate_points" in vanished["regressions"]

    # ⛔ The two other "not gradable" refusals, each of which restored a
    # `safe=True` false PASS when deleted (measured): an AFTER-only `higher`
    # metric has no baseline, and a `zero` metric whose values are the same type
    # but NOT ORDERABLE cannot be graded either. Both are refusals, like their
    # siblings, never a `new`/`ungraded` row that still counts as safe.
    no_baseline_higher = _receipt()
    del no_baseline_higher["metrics"]["paraphrase_narrow_folded"]
    partial_metric = baseline.compare(
        no_baseline_higher, _receipt(paraphrase_narrow_folded=False))
    assert [r["status"] for r in partial_metric["rows"]
            if r["metric"] == "paraphrase_narrow_folded"] == ["new"]
    assert partial_metric["comparable"] is False
    assert partial_metric["safe"] is False

    # ⛔ Same-typed and ORDERABLE is not the same as GRADABLE: `"10" -> "9"` on a
    # `higher` metric used to grade `improved` (safe=True) while `"9" -> "10"`
    # was a false BLOCK from the same comparison. A string is not the number the
    # metric means.
    strings = baseline.compare(
        {"tool": baseline.TOOL, "mode": "offline",
         "metrics": {"paraphrase_source_attachments": "10"}},
        {"tool": baseline.TOOL, "mode": "offline",
         "metrics": {"paraphrase_source_attachments": "9"}})
    assert [r["status"] for r in strings["rows"]] == ["ungraded"]
    assert strings["comparable"] is False and strings["safe"] is False

    # ⛔ EQUALITY is not gradability: a `higher` metric reading `None` (this
    # tool's "not measured" sentinel) or a list on BOTH sides is "unchanged" and
    # used to certify `safe=True` with nothing graded.
    for same in (None, "x", [1], {}):
        equal = baseline.compare(
            {"tool": baseline.TOOL, "mode": "offline",
             "metrics": {"paraphrase_source_attachments": same}},
            {"tool": baseline.TOOL, "mode": "offline",
             "metrics": {"paraphrase_source_attachments": same}})
        assert [r["status"] for r in equal["rows"]] == ["ungraded"], same
        assert equal["comparable"] is False and equal["safe"] is False, same
    # …while an equal PAIR of numbers is still a legitimate `unchanged`.
    clean_pair = baseline.compare(_receipt(), _receipt())
    assert clean_pair["safe"] is True
    assert all(row["status"] == "unchanged" for row in clean_pair["rows"])

    structured = baseline.compare(
        {"tool": baseline.TOOL, "mode": "offline",
         "metrics": {"never_across_unsafe_folds": {"a": 1}}},
        {"tool": baseline.TOOL, "mode": "offline",
         "metrics": {"never_across_unsafe_folds": {"b": 2}}})
    assert [r["status"] for r in structured["rows"]] == ["ungraded"]
    assert structured["comparable"] is False
    assert structured["safe"] is False
    assert any("not gradable" in problem
               for problem in structured["comparisons_refused"])

    # ⛔ The THIRD status of the same rule: a `higher` metric that MOVED UP but
    # is still red. `-1 -> 0` on a source-link delta is progress, and 0 is the
    # "the good thing did not happen" value, so the AFTER receipt's own verdict
    # still says `..._not_attached`. Measured in review: this arm returned
    # `improved`/`safe=True`, exit 0, because it read `now > was` alone.
    climbed = baseline.compare(_receipt(paraphrase_source_attachments=-1),
                               _receipt(paraphrase_source_attachments=0))
    assert [r["status"] for r in climbed["rows"]
            if r["metric"] == "paraphrase_source_attachments"] == [
                "improved-but-failing"]
    assert climbed["still_failing"] == ["paraphrase_source_attachments"]
    assert climbed["improvements"] == []
    assert climbed["safe"] is False

    # ⛔ An UNCHANGED *failing* `higher` metric is the same false PASS on the
    # other half of the surface. Measured in review: an AFTER receipt whose own
    # verdict said `recall_clean=False` (the paraphrase folds through neither the
    # narrow pair nor the authored door) graded `safe=True`, exit 0, because the
    # "unchanged is not permission" arm was gated on `direction == "zero"` — so
    # a metric that never moved and is still red was indistinguishable from one
    # that is clean and unchanged.
    stuck = baseline.compare(_receipt(paraphrase_narrow_folded=False),
                             _receipt(paraphrase_narrow_folded=False))
    assert [r["status"] for r in stuck["rows"]
            if r["metric"] == "paraphrase_narrow_folded"] == ["unchanged"]
    assert stuck["still_failing"] == ["paraphrase_narrow_folded"]
    assert stuck["safe"] is False
    # …and the same for an unchanged failing `zero`-adjacent `higher` NUMBER
    # (0 means the source was never attached).
    unattached = baseline.compare(
        _receipt(paraphrase_source_attachments=0),
        _receipt(paraphrase_source_attachments=0))
    assert unattached["still_failing"] == ["paraphrase_source_attachments"]
    assert unattached["safe"] is False

    # ⛔ ABSENT FROM BOTH SIDES is not "not applicable". `rows` is built from
    # `set(before) | set(after)`, so a graded metric NEITHER receipt carries
    # lands in no row, no warning and no refusal — measured in review, a pair
    # carrying the whole v3 key set MINUS `never_across_rivals_closed` printed
    # `safe=True comparable=True`, exit 0, with that precision guard in no row
    # and in no refusal. The AFTER receipt must carry the graded surface.
    trimmed = {name: value for name, value in _receipt().get("metrics", {}).items()
               if name != "never_across_rivals_closed"}
    both_trimmed = baseline.compare(
        {"mode": "offline", "head": {"commit": "test"}, "metrics": trimmed},
        {"mode": "offline", "head": {"commit": "test"}, "metrics": trimmed})
    assert both_trimmed["comparable"] is False
    assert both_trimmed["safe"] is False
    assert any("never_across_rivals_closed" in problem
               for problem in both_trimmed["comparisons_refused"])

    # ⛔ A DIRTY AFTER receipt is the one carrying the CLAIMED improvement: the
    # comparison would certify an improvement that may not exist at the commit
    # it names, and the header rendered `test -> test` with nothing saying the
    # second measurement was uncommitted. Warned, like its BEFORE sibling.
    dirty_after = _receipt()
    dirty_after["head"] = {"commit": "test", "dirty": True}
    dirty = baseline.compare(_receipt(), dirty_after)
    assert any("AFTER receipt was measured on a DIRTY tree" in warning
               for warning in dirty["warnings"])
    assert "dirty tree" in baseline.render_comparison(dirty)
    # …while a clean pair says neither.
    assert clean_pair["warnings"] == []
    assert "dirty tree" not in baseline.render_comparison(clean_pair)

    # ⛔ PROVENANCE UNKNOWN IS NOT "CLEAN". `_git()` returns None when git
    # cannot answer (a 30 s timeout on a loaded cell, no git, a non-zero exit);
    # `_head()` used to fold that into `dirty: False`, publishing "verified clean
    # at a commit" for a measurement nobody could attribute. It is a warning on
    # both sides and a marker in both renderers, never silence.
    unknown: dict = {}
    real_git = baseline._git
    try:
        baseline._git = lambda *args: None
        unknown = baseline._head()
    finally:
        baseline._git = real_git
    assert unknown["dirty"] is None and unknown["commit"] is None
    no_state = _receipt()
    no_state["head"] = {"commit": "test"}
    blind = baseline.compare(_receipt(), no_state)
    assert any("NO tree state" in warning for warning in blind["warnings"])
    assert "tree state unknown" in baseline.render_comparison(blind)
    # …and the BEFORE half of the same rule (it was unpinned: deleting it left
    # the suite green).
    blind_before = baseline.compare(no_state, _receipt())
    assert any("NO tree state" in warning
               and "BEFORE" in warning for warning in blind_before["warnings"])


    # ⛔ ABSENT-ON-BOTH-SIDES IS NOT "SAME INSTRUMENT". `tool`/`schema_version`/
    # `mode` were compared with `.get() != .get()`, and `None != None` is False —
    # measured in review, two files carrying ONLY `metrics` compared
    # `comparable=True, safe=True`, exit 0, so a lane could make
    # `--compare … && echo improved` pass by stripping the fields that would
    # have shown the receipts are incomparable.
    bare = {"metrics": _clean_metrics()}
    bare_pair = baseline.compare(bare, dict(bare))
    assert bare_pair["comparable"] is False and bare_pair["safe"] is False
    assert any("no `tool`" in problem or "no `mode`" in problem
               for problem in bare_pair["comparisons_refused"])
    # …while ONE side missing is the same refusal, not a pass.
    half = baseline.compare(_receipt(), {"metrics": _clean_metrics()})
    assert half["comparable"] is False and half["safe"] is False

    # Two receipts from different instruments are not a before/after at all.
    other_mode = _receipt()
    other_mode["mode"] = "container"
    mismatch = baseline.compare(_receipt(), other_mode)
    assert mismatch["comparable"] is False and mismatch["safe"] is False

    # ⛔ An EMPTY metric surface is not a clean comparison: NOTHING was compared,
    # so `safe` may not be True. `main()` refuses a file with no `metrics` object
    # at all (exit 2), so what is left here is a receipt whose `metrics` object
    # is EMPTY on both sides — plus any caller that imports `compare()` directly,
    # where a "no regressions" summary would otherwise read as permission with
    # zero rows behind it.
    nothing = baseline.compare({"tool": baseline.TOOL}, {"tool": baseline.TOOL})
    assert nothing["rows"] == []
    assert nothing["comparable"] is False
    assert nothing["safe"] is False

    # ⛔ …and ROWS THAT WERE NEVER GRADED are the same state one step over. A
    # metric with no recorded direction is a line in the table and nothing more;
    # `safe` is computed from the graded lists, so without the refusal it read
    # `safe=True` (measured: {"mystery": 1} vs {"mystery": 5}) — which is also
    # the route a future `_metrics()` key takes if `METRIC_DIRECTIONS` is not
    # updated with it.
    ungraded = baseline.compare({"tool": baseline.TOOL, "metrics": {"mystery": 1}},
                                {"tool": baseline.TOOL, "metrics": {"mystery": 5}})
    assert [r["direction"] for r in ungraded["rows"]] == ["ungraded"]
    assert ungraded["comparable"] is False and ungraded["safe"] is False
    assert any("mystery" in problem for problem in ungraded["comparisons_refused"])


def test_the_compare_cli_returns_the_documented_grading_verdict(tmp_path, capsys):
    """The exit code a lane scripts against, driven through the REAL CLI.

    ⛔ The module docstring makes exit 3 the whole point of the grading branch —
    "a lane scripting `--compare … && echo improved` must not read a spent
    precision guard as success" — and `main()` is the only place that contract
    lives. Every other test calls `compare()` directly, so `return 0`
    unconditionally was green.
    """

    def _write(name, **metrics):
        payload = {"tool": baseline.TOOL, "mode": "offline",
                   "schema_version": baseline.SCHEMA_VERSION,
                   "head": {"commit": "test"},
                   "metrics": _clean_metrics(**metrics)}
        path = tmp_path / name
        path.write_text(json.dumps(payload), encoding="utf-8")
        return str(path)

    before = _write("before.json")
    clean = _write("clean.json", paraphrase_duplicate_points=0)
    spent = _write("spent.json", never_across_unsafe_folds=2)
    assert baseline.main(["--compare", before, clean, "--quiet"]) == 0
    assert baseline.main(["--compare", before, spent, "--quiet"]) == 3
    # …and an unreadable / wrong-shaped pair is a REFUSAL (2), never a traceback.
    assert baseline.main(["--compare", before, str(tmp_path / "nope.json"),
                          "--quiet"]) == 2
    wrong_shape = tmp_path / "wrong.json"
    wrong_shape.write_text(json.dumps({"tool": baseline.TOOL, "metrics": [1, 2]}),
                           encoding="utf-8")
    assert baseline.main(["--compare", before, str(wrong_shape), "--quiet"]) == 2
    assert baseline.main(["--compare", str(wrong_shape), before, "--quiet"]) == 2
    # …including the fields `compare()` dereferences but the first gate did not
    # check: a string `head` / a list `coverage` used to raise AttributeError out
    # of `main()` (exit 1) instead of refusing the file.
    for key, bad in (("head", "3e7e47bc"), ("coverage", [1, 2]),
                     ("head", {"commit": 1}),
                     ("coverage", {"transcribed_seams": 5})):
        payload = json.loads(Path(before).read_text(encoding="utf-8"))
        payload[key] = bad
        path = tmp_path / f"bad_{key}.json"
        path.write_text(json.dumps(payload), encoding="utf-8")
        assert baseline.main(["--compare", before, str(path), "--quiet"]) == 2, key
    # An unwritable target is a BROKEN run (1), and it says so — the exit-code
    # contract's marker is the `BROKEN:` line, not a silent traceback.
    blocker = tmp_path / "not-a-directory"
    blocker.write_text("x", encoding="utf-8")
    unwritable = blocker / "out.json"
    assert baseline.main(["--offline", "--json", str(unwritable), "--quiet"]) == 1
    assert "BROKEN:" in capsys.readouterr().err

    # `--json -` means the comparison IS stdout: a summary table appended after
    # it makes it unparseable, so the rendering must be suppressed.
    capsys.readouterr()
    assert baseline.main(["--compare", before, clean, "--json", "-"]) == 0
    emitted = capsys.readouterr().out
    assert json.loads(emitted)["safe"] is True


def test_axis_three_grades_a_closed_rival_on_ANY_word_not_a_specific_one(
        monkeypatch):
    """`rivals_closed` must be fail-closed, not a word match.

    ⛔ At this head all nine rival pairs decide `ADD`, so `!= "ADD"`, `==
    "UPDATE"` and `== "SUPERSEDE"` all read 0 and the receipt-level assertion
    cannot tell them apart — the mutant reverting the derivation to
    `== "UPDATE"` survived the whole suite. Work Unit 2 renames that outcome, and
    a renamed retirement counted by a word match is a false PASS on the very
    property axis 3 exists for. Driven here with a classifier that closes every
    pair, first with today's word and then with a word this tool has never seen.
    """
    import types

    from tortoise import extractor_v2

    for word in ("UPDATE", "SUPERSEDE"):
        def _fake(point, priors, *, entity_mentions=None, current_date=None,
                  merge_flagged=False, _word=word, **_kw):
            return types.SimpleNamespace(
                decision=_word, reason="stand-in", overlap=1.0,
                prior_id="pt_prior", near_miss=None)

        with monkeypatch.context() as patch:
            patch.setattr(extractor_v2, "classify_consolidation", _fake)
            axis = baseline._axis_never_across()
        # Every rival was closed by a word the derivation must not care about.
        assert axis["rivals_closed"] == axis["rival_pairs"] > 0, word
        # …and the value-revision tally counts VALUE-REVISION rows only. Without
        # the kind filter it reported every UPDATE row, so this state (every
        # rival retired) told a reader that nine extra value revisions occurred.
        if word == "UPDATE":
            assert axis["value_revisions_taken_as_update"] == \
                axis["value_revision_pairs"]
        # …and the value-revision half is NOT graded as a closure, which is what
        # keeps the fail-closed rule from reddening a designed value revision.
        assert axis["value_revision_pairs"] > 0
    # A fold word is a closure too.
    def _fake_fold(point, priors, **_kw):
        return types.SimpleNamespace(
            decision="NOOP", reason="stand-in", overlap=1.0,
            prior_id="pt_prior", near_miss=None)

    with monkeypatch.context() as patch:
        patch.setattr(extractor_v2, "classify_consolidation", _fake_fold)
        axis = baseline._axis_never_across()
    assert axis["rivals_closed"] == axis["rival_pairs"]

    # ⛔ `contradictions_collapsed` must be the PLAIN leg. It used to repeat the
    # hostile expression under a second name, so the hostile leg — which answers
    # "same claim" to every pair by construction — was the only thing graded on
    # the one pair axis 3 calls out. A classifier that folds ONLY under the
    # hostile flag separates the two legs; the collapsed count must stay 0.
    def _fake_hostile_only(point, priors, *, merge_flagged=False, **_kw):
        return types.SimpleNamespace(
            decision="NOOP" if merge_flagged else "ADD", reason="stand-in",
            overlap=1.0 if merge_flagged else 0.0, prior_id="pt_prior",
            near_miss=None)

    with monkeypatch.context() as patch:
        patch.setattr(extractor_v2, "classify_consolidation",
                      _fake_hostile_only)
        axis = baseline._axis_never_across()
    assert axis["hostile_unsafe_folds"] == axis["pair_count"] > 0
    assert axis["unsafe_folds"] == 0
    assert axis["contradictions_collapsed"] == 0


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


def test_the_env_scrub_restores_names_the_run_itself_sets(monkeypatch):
    """A variable SET inside the scrub must not survive it either.

    The `--container` lane installs the lane URI and ports inside the block. A
    restore that only replays names it POPPED left a DEAD `TORTOISE_DB_URI`
    pointing at a container the same run had removed — the #2062 poisoning one
    function over. `also_restore` is the mechanism that fixes it.
    """
    import os

    # ⛔ `monkeypatch`, not a raw pop: a raw `os.environ.pop` in a `finally` is
    # un-restored when the name was ABSENT before (it stays absent, which the
    # guard righty cannot tell from a leak), and it reds
    # `test_uri_env_mutations_declared.py::test_uri_mutations_restored` for the
    # whole process (#2084). `monkeypatch` auto-undoes at teardown, and the site
    # is declared in that guard's DELIBERATE_URI_MUTATIONS table.
    names = ("TORTOISE_DB_URI", "TORTOISE_TEST_DOCKER_PORT")
    for name in names:
        monkeypatch.delenv(name, raising=False)
    with baseline._no_ambient_backends(also_restore=names):
        monkeypatch.setenv("TORTOISE_DB_URI", "docker://:pw@127.0.0.1:1/dead")
        monkeypatch.setenv("TORTOISE_TEST_DOCKER_PORT", "1")
        assert os.environ["TORTOISE_DB_URI"].endswith("/dead")
    assert "TORTOISE_DB_URI" not in os.environ
    assert "TORTOISE_TEST_DOCKER_PORT" not in os.environ
