"""#2105 — the write-path receipt gate FAILS the process, not just the print.

Indicator 3 of #2105 requires a *validated* receipt (``run_status`` /
``verdict`` / ``failure_origin`` / exact commit / corpus hash / judge pin).
``tests/eval/write_path/runner.py`` has three arms that read a receipt and
one of them did not act on the answer:

===================================  ==========================================
arm                                   behaviour before this pin
===================================  ==========================================
``run``            (``_main``)        printed ``receipt valid: False (…)`` and
                                       fell through to ``EXIT_OK``  ← the hole
``bless``          (``_main``)        ``return EXIT_RUNNER_ERROR``    ✔
``validate-receipt`` (``_main``)      ``return EXIT_RUNNER_ERROR``    ✔
===================================  ==========================================

So ``runner run … && publish`` read an UNPUBLISHABLE receipt as a pass. That
is R12's failure shape — a number published on an identity that cannot back
it — arriving through the one channel nothing tested: no sibling assertion
in ``tests/eval/write_path/test_write_path_runner.py`` read the exit code of
a COMPLETED run whose receipt was invalid (the exit-code reads that file
does make are on the ``bless`` arm and on failed runs), so the gate was
fully exercised and still did not fail. The same root was already fixed once
on this issue, in
``tools/longmem_eval/w7_publish.py`` (**#10773** — "the receipt gate fails the
process, not just the print"); the 2026-11-03 comment on #2105 recorded this
second call site and deferred it because open PR #10226 was editing the file.
That PR merged 2026-11-10, and the hole was still live at this head — measured,
not inferred.

What this module pins, and what each assertion kills:

* ``test_the_run_command_refuses_an_invalid_receipt`` — FAILS IF
  ``if issues: return EXIT_RUNNER_ERROR`` is deleted from the ``run`` arm (the
  mutant is one line, and it restores the measured ``EXIT_OK``).
* ``test_the_invalid_artifact_still_survives_the_refusal`` — FAILS IF the gate
  is moved ABOVE the ``--out`` write. The write-then-fail ordering is the
  ``#10773`` rule: the invalid receipt is the evidence an auditor re-runs
  ``validate_receipt`` over, so refusing before writing destroys the finding.
* ``test_a_valid_receipt_still_exits_ok`` — the positive control. Without it
  the pin is satisfied by a runner that returns non-zero for everything.
* ``test_every_receipt_arm_refuses_an_invalid_receipt`` — the three arms that
  validate a receipt TODAY must agree. ⚠️ It pins those three by
  name; it cannot see a FOURTH arm a later PR adds (a literal mapping does not
  enumerate the parser's receipt-reading subcommands), so that arm owes its own
  case here — it does NOT inherit coverage from this one.

⛔ THIS FILE LIVES AT `tests/`, NOT THE `tests/eval/write_path/` SUBTREE
(#10194, owner decision A 2026-10-27). That subtree is subtracted from every
GATING leg, so a pin placed there never runs on a PR — a mutant it kills still
merges green, which is the exact defect this module removes. Registered in
`config/ci-surfaces.yml` under the surface that already owns the sibling
write-path pins; `tests/test_temporal_leg_non_eviction_receipt_11494.py` is
the precedent for the same relocation.

Hermetic: ``run_benchmark`` is stubbed, so there is no corpus replay, no DB, no
embedder, no judge, no network — the cost of this file is interpreting
``runner`` and its imports.

Run: TORTOISE_TEST_CARVE_OUT=1 .venv/bin/python -m pytest \\
       tests/test_write_path_receipt_gate_2105.py -q
"""
from __future__ import annotations

import json

import pytest

from tests.eval.write_path import corpus, judge, runner, schema

#: The full graded-metric vocabulary, so the ONLY thing wrong with the report
#: below is the clause under test. DERIVED from the schema rather than
#: restated, so a metric added to the vocabulary moves this dict instead of
#: reddening the positive control with a missing-metric message. Presence is
#: what `validate_receipt` checks (`schema.METRIC_VALUES - set(metrics)`), so a
#: uniform value is enough; no range is asserted over these numbers.
COMPLETE_METRICS = {metric: 1.0 for metric in schema.METRIC_VALUES}


def _report(*, judge_pin: str | None = judge.JUDGE_PIN_MECHANICAL) -> dict:
    """A COMPLETED, PASSING run report — every field `build_receipt` reads.

    `judge_pin=None` is the one lever that makes the resulting receipt invalid
    for a completed run (`validate_receipt`: *"completed run requires a pinned
    judge"*), which is what lets the pins below separate "the receipt is good"
    from "the process noticed".
    """
    return {
        "run_id": "w2b-2105-gate-pin",
        "date": "2026-09-01T00:00:00Z",
        "run_status": "completed",
        "verdict": schema.VERDICT_PASS,
        "failure_origin": None,
        "commit": "0" * 40,
        "corpus_hash": "sha256:" + "0" * 64,
        "judge_pin": judge_pin,
        "resolved_config": dict(corpus.BASELINE_CONFIG),
        "cost_usd": 0.0,
        "metrics": dict(COMPLETE_METRICS),
        "session_results": [],
        "notes": [],
        "log": [],
    }


@pytest.fixture()
def stub_run(monkeypatch):
    """Replace the replay so `_main("run")` costs nothing and is deterministic."""
    monkeypatch.setenv("TORTOISE_SESSION_EXTRACTOR", "m2")

    def _stub(report: dict):
        monkeypatch.setattr(runner, "run_benchmark", lambda **_kw: report)

    return _stub


def test_the_run_command_refuses_an_invalid_receipt(stub_run, capsys):
    """The hole #2105 indicator 3 names: a printed refusal that exits 0.

    FAILS IF `if issues: return EXIT_RUNNER_ERROR` is removed from the `run`
    arm of `_main` — measured at this head, the mutant returns 0 here and 0 is
    exactly what `run … && publish` reads as "go".
    """
    stub_run(_report(judge_pin=None))
    exit_code = runner._main(["run"])
    out = capsys.readouterr().out
    # The verdict is still NAMED on stdout (the operator's diagnosis) …
    assert "receipt valid: False" in out, out
    # … and the PROCESS now agrees with it. The CLAUSE itself is not asserted
    # here: its wording belongs to `validate_receipt`, and
    # `test_the_invalid_artifact_still_survives_the_refusal` already re-runs the
    # validator over the written artifact, which is the behavioural check.
    # Pinning the clause fragment here would red on a legitimate reword.
    assert exit_code == runner.EXIT_RUNNER_ERROR, (
        "the run arm printed an invalid receipt and returned "
        f"{exit_code} — a false PASS is what #2105 indicator 3 exists to stop")
    assert exit_code != runner.EXIT_OK


def test_the_invalid_artifact_still_survives_the_refusal(stub_run, tmp_path):
    """Write-THEN-fail (#10773): the invalid receipt is the evidence.

    FAILS IF the gate is hoisted above the `--out` write. An auditor re-runs
    `validate_receipt` over the artifact that failed, so a refusal that
    removes it destroys the only record of what was wrong.
    """
    out_path = tmp_path / "refused-receipt.json"
    stub_run(_report(judge_pin=None))
    exit_code = runner._main(["run", "--out", str(out_path)])
    assert exit_code == runner.EXIT_RUNNER_ERROR
    assert out_path.exists(), (
        "the refusal must not delete the artifact it refused — #10773's "
        "write-then-fail rule is what lets the finding be re-derived")
    written = json.loads(out_path.read_text(encoding="utf-8"))
    # The artifact still says what the process refused, clause included.
    assert runner.validate_receipt(written), (
        "the written receipt re-validates clean, so it is not the artifact "
        "this test refused")


def test_a_valid_receipt_still_exits_ok(stub_run):
    """Positive control: the gate is a check, not a blanket non-zero.

    FAILS IF the gate fires unconditionally (e.g. `return EXIT_RUNNER_ERROR`
    hoisted above the `if issues:`), which would 'pass' the two pins above
    while making every real run unpublishable.
    """
    stub_run(_report())
    assert runner._main(["run"]) == runner.EXIT_OK


def test_every_receipt_arm_refuses_an_invalid_receipt(stub_run, tmp_path):
    """The three arms that validate a receipt today agree on the same receipt.

    `run` gated nothing while its two siblings (`bless`, `validate-receipt`)
    already refused. Pinning those three together keeps them from drifting
    apart. ⚠️ This mapping is LITERAL: a FOURTH arm added later is invisible
    here, so it owes its own case rather than inheriting coverage from this
    one.
    """
    stub_run(_report(judge_pin=None))
    receipt_path = tmp_path / "invalid-receipt.json"
    receipt_path.write_text(
        json.dumps(runner.build_receipt(_report(judge_pin=None))), encoding="utf-8")
    verdicts = {
        "run": runner._main(["run"]),
        "bless": runner._main([
            "bless", "--receipt", str(receipt_path),
            "--justification", "never reached — the receipt is refused first",
            "--root", str(tmp_path),
        ]),
        "validate-receipt": runner._main([
            "validate-receipt", str(receipt_path),
        ]),
    }
    for arm, exit_code in verdicts.items():
        assert exit_code == runner.EXIT_RUNNER_ERROR, (
            f"the {arm!r} arm read an invalid receipt and did not refuse it "
            f"(exit {exit_code})")
