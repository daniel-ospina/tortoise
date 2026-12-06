"""#9080 capstone — the verdict gate and the run's refusal contract.

The issue's acceptance is two commands: ``probes/capstone_run.py`` (a real,
privileged run) and ``tools/capstone_verdict_check.py`` (the mechanical closing
rule). The CHECK is pure, so it is pinned here in full. The RUN is tested at
the only places a test can reach it without a provider key and a live graph:
its refusal chain (which is the half that ships in this lane — see
``docs/evidence/7949-capstone/README.md``) and the pure step/census observers
it derives every row from.

Why this matters beyond the two files. The epic's failure mode is *inference*:
a row marked green off a closed child, with no artifact behind it. Every
assertion below is one of the shapes that failure takes — a missing row, a
green row on a file that does not exist, a denominator inherited from a
different corpus, a green row whose evidence predates the thresholds it claims
to validate, a red row with no named cause. Each one has a stable finding code
(V1–V12) and a test that reds if the gate stops catching it.
"""
from __future__ import annotations

import ast
import importlib.util as _ilu
import json
import re
import subprocess
import sys
import tomllib
from collections import Counter
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[1]
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))

from tests._cite_resolution import locate_hint as _locate_hint  # noqa: E402
from tools import capstone_verdict_check as cvc  # noqa: E402


@pytest.fixture(autouse=True)
def _fresh_git_memos():
    """No test may inherit another's memoised git answer (#13800).

    The gate's memos are PROCESS-lifetime by design (`main()` is one shot), and
    a pytest session is exactly the long-lived process that design excludes: a
    test that wedges `_git` (or checks a throwaway repo) would otherwise answer
    for the next test's — measured, a wedge arm cached a failed
    `_record_conditional` for `HEAD` and red
    `tests/test_7949_capstone_measure.py`'s split-V5 arm in the same session.
    """
    cvc._clear_git_memos()
    yield
    cvc._clear_git_memos()


LOG = _REPO / "docs/evidence/7949-capstone/capstone.log"
PROBE = _REPO / "docs/evidence/7949-capstone/probes/capstone_run.py"

#: The bundle document the README/probe cite rules read. A MODULE-LEVEL name so the
#: pin below can point the rules at a STALE COPY and require the resolved line in the
#: message they raise (#13033 round-10 review, P2: the seven `_locate_hint` sites in
#: this file were unpinned — a constant string in every one of them left the suite
#: green).
_README = PROBE.parents[1] / "README.md"

#: The ``_MEASUREMENT_RUN_KEYS`` members the emitter writes NESTED rather than at
#: run-block level, so the run-block scan in
#: ``test_every_MEASUREMENT_key_the_emitter_writes_is_in_the_exemption_set`` cannot
#: see them: ``errors`` rides inside each ``sessions[]`` entry
#: (``capstone_measure.py`` run-block ``sessions`` comprehension) and
#: ``corpus_sha256`` rides inside ``e1_e2_artifact``. DECLARED here rather than
#: inlined into the assertion, because an inline ``- {"errors", "corpus_sha256"}``
#: is an escape hatch any later author can extend silently, and a stale entry
#: silenced that way is exactly the fail-open the arm exists to close (review P2,
#: #10982). A new entry here must name the nesting path in this comment.
_NESTED_MEASUREMENT_RUN_KEYS = ("errors", "corpus_sha256")


def _run_block_keys(source: str) -> list[str]:
    """The TOP-LEVEL keys of the emitter's ``"run": { ... }`` literal, read by PARSING.

    ⛔ NOT BY INDENT, which is how the previous cut silently SKIPPED a key. It read the
    literal line-by-line and dropped every line whose indent was not *exactly* 12, so an
    unregistered measurement key written at indent 10 or 14 — which Python allows, and
    which the very commit that adds a key is free to re-indent — left this arm GREEN
    (``unregistered=[]``) while ``_record_carries_a_measurement`` stayed blind to it, so
    ``_blocker_exempt`` would exempt a ``REFUSED`` table whose ``blocked_by`` has CLOSED
    from V12: a false PASS in a verdict gate. Measured at #11331 review round 8 with a
    14-space ``"e6_receipt": 1`` inside the run dict. That is the same fail-open the
    arm's own docstring says a skip would restore, one column off.

    The AST cannot be wrong about which keys an object literal carries, so this is the
    ONE definition of "the keys the emitter writes".

    ⛔ A ``**spread`` REFUSES. ``ast.Dict`` carries ``None`` where it cannot name a key,
    so the keys a spread brings are invisible here — reporting "no new key" over them
    would be the same fail-open with a different trigger. A computed key refuses for the
    same reason. And there must be exactly ONE run-block literal: two would make the
    scan ambiguous about which one the emitter actually writes.
    """
    found: list[list[str]] = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Dict):
            continue
        for key, value in zip(node.keys, node.values, strict=True):
            if not (isinstance(key, ast.Constant) and key.value == "run"
                    and isinstance(value, ast.Dict)):
                continue
            keys: list[str] = []
            for inner in value.keys:
                assert isinstance(inner, ast.Constant) and isinstance(inner.value, str), (
                    "the emitter's run block carries a key this scan cannot read: a "
                    "SPREAD (`**mapping`) or a computed key hides the measurements it "
                    "brings, so the arm would report 'no new key' while the record's "
                    "exemption set stayed blind. Spell the keys literally.")
                keys.append(inner.value)
            found.append(keys)
    assert len(found) == 1, (
        f"expected exactly ONE `\"run\": {{...}}` literal in the emitter, found {len(found)} "
        "— a second run block makes this scan ambiguous about which one the emitter writes")
    assert found[0], "the emitter's run-block literal carries no keys — re-derive this scan"
    return found[0]


def _load_probe():
    """Load the probe by path — the evidence dir is hyphenated (no import)."""
    spec = _ilu.spec_from_file_location("capstone_run_7949", str(PROBE))
    assert spec and spec.loader
    module = _ilu.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


probe = _load_probe()


def _git(*args: str) -> str:
    """Read a revision WITHOUT assuming history or a resolvable parent.

    ``check=False`` on purpose: CI checks this repo out at ``fetch-depth: 1``,
    so only ``HEAD`` is guaranteed to resolve. A ``check=True`` call on a
    revision the shallow clone does not have raises ``CalledProcessError`` at
    MODULE IMPORT — i.e. a collection error on every PR (no `FAILED <nodeid>`
    for the merge rail to attribute) — which is exactly what a
    ``git rev-parse HEAD~1`` here did. Anything needing two commits builds its
    own pair (``_ancestry_pair``); nothing derives ancestry from the checkout.
    """
    return subprocess.run(["git", *args], cwd=str(_REPO), capture_output=True,
                          text=True, check=False).stdout.strip()


HEAD = _git("rev-parse", "HEAD")


def _ancestry_pair(tmp_path: Path) -> tuple[Path, str, str]:
    """A throwaway repo with two commits and the cited evidence file.

    Returns ``(repo, parent_sha, child_sha)``. This is what makes the
    "evidence predates the pre-registration" case real (a genuine
    non-ancestor pair) without depending on THIS checkout's history depth.
    """
    repo = tmp_path / "ancestry"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    for key, value in (("user.email", "capstone@example.invalid"),
                       ("user.name", "capstone"),
                       ("commit.gpgsign", "false")):
        subprocess.run(["git", "-C", str(repo), "config", key, value],
                       check=True)
    evidence = repo / "docs/evidence/7949-capstone/capstone.log"
    evidence.parent.mkdir(parents=True)
    # A REAL capstone log: the refusal rows cite it, and V6 requires the cited
    # file to carry their row (so a placeholder text file would red on V6 for
    # the four rows this test is not about).
    cited = {"schema": cvc.SCHEMA,
             "rows": [{"criterion": f"E{i}"} for i in range(1, 6)]}
    evidence.write_text(f"{cvc.BEGIN}\n{json.dumps(cited)}\n{cvc.END}\n")

    def commit(message: str) -> str:
        subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-q",
                        "--allow-empty", "-m", message], check=True)
        return subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"],
                              capture_output=True, text=True,
                              check=True).stdout.strip()

    return repo, commit("parent"), commit("child")


def _record(**over) -> dict:
    """A structurally CLEAN record; each test mutates exactly one rule."""
    row = {
        "criterion": "E1", "verdict": "UNPREREGISTERED",
        "evidence_kind": "refusal",
        "evidence": "docs/evidence/7949-capstone/capstone.log",
        "sha": HEAD, "numerator": None, "denominator": None,
        "corpus_sha256": None, "sibling": None, "blocked_by": "#9075",
        "note": "no pre-registration",
    }
    rows = [dict(row, criterion=f"E{i}") for i in range(1, 6)]
    rows[0]["blocked_by"] = "#9075"
    rec = {
        "schema": cvc.SCHEMA, "issue": 9080, "epic": 7949, "head": HEAD,
        "prereg": {"sha": HEAD, "status": "ABSENT",
                   "artifact": "docs/evidence/7949-capstone/preregistration.json"},
        "corpus": {"path": "corpus.json", "sha256": None, "turns": None},
        "run": {"status": "REFUSED", "reason": "no pre-registration",
                "steps_observed": [], "steps_required": list(cvc.STEPS)},
        "rows": rows,
    }
    rec.update(over)
    return rec


def _codes(record: dict, *, require_green: bool = False,
           require_resolvable: bool = False,
           blocker_states: dict | None = None) -> list[str]:
    findings = cvc.check(record, repo=_REPO, require_green=require_green,
                         require_resolvable=require_resolvable,
                         blocker_states=blocker_states)
    return [code for code, _w, _m in findings.items]


# ── the shipped evidence ──────────────────────────────────────────────────

def test_shipped_capstone_log_is_structurally_clean():
    """The committed log parses and passes every structural/honesty rule.

    This is the pin on the artifact: if the shipped table is regenerated with a
    row whose evidence does not exist, or without a blocker, THIS reds — the
    evidence bundle cannot quietly rot the way §10's prose did.
    """
    record = cvc.extract_block(LOG.read_text())
    findings = cvc.check(record, repo=_REPO, require_green=False)
    assert not findings, findings.render()
    assert [r["criterion"] for r in record["rows"]] == list(cvc.CRITERIA)


def test_shipped_log_is_not_closeable_and_says_so():
    """--require-green (the EPIC's rule) must fail: 0/5 rows are green.

    The lane that ships this bundle must not be able to read "the check passed"
    as "the epic can close". Two distinct questions, two distinct exits.
    """
    record = cvc.extract_block(LOG.read_text())
    codes = _codes(record, require_green=True)
    assert codes == ["V9"], codes
    assert {r["verdict"] for r in record["rows"]}.isdisjoint({"GREEN"})


def test_shipped_log_names_a_blocker_on_every_row():
    """Every non-green row carries its cause — the issue's explicit demand.

    #5199 (E3 anchoring) and #9077 (E4 real path) are the per-criterion lanes;
    #9075 gates E1/E2's thresholds. E5 is NOT #7947 any more: that falsifier is
    CLOSED COMPLETED (2026-10-19T12:54:38Z), so citing it pointed every reader of
    the table at a landed issue — the misattribution #9089's review measured on
    two commits that re-touched the README AFTER the closure while still printing
    OPEN. What E5 lacks is a PRE-REGISTERED pass to re-derive it in, which is the
    same G0 gate as E1/E2.
    """
    record = cvc.extract_block(LOG.read_text())
    for row in record["rows"]:
        assert row["blocked_by"].startswith("#"), row
    owners = {r["criterion"]: r["blocked_by"] for r in record["rows"]}
    assert owners == {"E1": "#9075", "E2": "#9075", "E3": "#5199",
                      "E4": "#9077", "E5": "#9075"}, owners
    # The LANDED lane is named in the note, not dropped: a reader must be able to
    # tell "measured, needs re-deriving" from "nobody has run this".
    e5 = {r["criterion"]: r for r in record["rows"]}["E5"]
    assert "#7947 LANDED" in e5["note"], e5["note"]
    assert "CLOSED COMPLETED" in e5["note"], e5["note"]


def test_the_probes_owners_map_names_no_landed_criterion_lane():
    """REGRESSION (#9089 review): a row's OWNER must be OPEN work.

    E5 named #7947 after it closed, and the README's own dependency table printed
    that issue as OPEN two commits after it was closed — a stale value nothing
    reds on, because V6 accepts any `#NNN` with no state check (the gate is
    offline by design). The pin is therefore on the MAP: a criterion lane that
    has landed belongs in LANDED_LANES, and its owner is whatever OPEN work is
    actually left.

    Non-vacuity: with `OWNERS["E5"] = "#7947"` the first assert fails, and the
    note suffix this test also pins did not exist at all.
    """
    assert "E5" not in [c for c, lane in probe.OWNERS.items()
                        if lane in probe.LANDED_LANES.values()], probe.OWNERS
    assert probe.LANDED_LANES == {"E5": "#7947"}, probe.LANDED_LANES
    rows = {r["criterion"]: r for r in probe.refused_rows(
        "gate refused: x", prereg_ok=False)}
    assert rows["E5"]["blocked_by"] == "#9075", rows["E5"]
    assert "#7947 LANDED" in rows["E5"]["note"], rows["E5"]["note"]
    # and E1/E2's ALSO_BLOCKED_BY note is not disturbed by the criterion-lane
    # suffix. (#9075's own LANDED note DOES reach E1's note once `prereg_ok` —
    # it is the gate behind every row — so the assertion names the E5-only
    # suffix rather than the bare word; see
    # `test_a_row_that_blames_the_landed_pre_registration_says_it_landed`.)
    assert "the measurement itself is #9076" in rows["E1"]["note"]
    assert "#7947 LANDED" not in rows["E1"]["note"]


# ── V1/V3: the record's SHAPE and its vocabulary ──────────────────────────

def test_an_unrecognised_root_schema_is_a_finding():
    """V1: a schema this gate does not know is refused, never guessed at.

    #9089 review P2: this arm was pinned by NOTHING — deleting the schema test
    from `check()` left the whole suite green, so a refactor could drop it and
    the gate would go on blessing a `capstone-verdict-v2` table it cannot read
    (the same shape `capstone_preregistration_check` already refuses in the
    exemption, which is why the two must not disagree here).
    """
    codes = _codes(_record(schema="capstone-verdict-v2"))
    assert "V1" in codes, codes


def test_an_unrecognised_verdict_word_or_evidence_kind_is_a_finding():
    """V3: the vocabulary is closed. An unknown word is not a verdict.

    #9089 review P2: `VERDICTS` and `EVIDENCE_KINDS` were likewise unpinned —
    neutering both kept 95/95 green. The concrete failure they prevent: a row
    carrying `"verdict": "PASS"` produced no V3 finding, fell through to the
    blocker rule (a REFUSED row with `blocked_by` set is honest) and the table
    exited 0 "structurally sound" with a verdict word the gate does not
    understand — a green light spelled a new way.
    """
    rec = _record()
    rec["rows"][0]["verdict"] = "PASS"
    rec["rows"][0]["evidence_kind"] = "estimate"
    codes = _codes(rec)
    assert "V3" in codes, codes


# ── V2: the five-row contract ────────────────────────────────────────────

def test_missing_row_is_a_finding():
    rec = _record()
    rec["rows"] = rec["rows"][:4]
    assert "V2" in _codes(rec)


def _messages(record: dict) -> list[str]:
    return [m for _c, _w, m in
            cvc.check(record, repo=_REPO, require_green=False).items]


def test_duplicate_row_is_a_finding():
    """A DUPLICATE, with no criterion missing, so only the `n > 1` arm can fire.

    Non-vacuity (#9080 review F3): the old version relabelled row 2 to "E1",
    which ALSO deleted E2 — so the `n == 0` "row is MISSING" arm reddened the
    test no matter what the duplicate arm did. Appending a sixth row keeps
    5/5 present and the assertion now names the duplicate branch's own text.
    """
    rec = _record()
    rec["rows"].append(dict(rec["rows"][0]))
    msgs = _messages(rec)
    assert any("2 rows" in m and "decided once" in m for m in msgs), msgs


def test_unknown_criterion_is_a_finding():
    """An UNKNOWN id, with no criterion missing — the same vacuity, fixed.

    Non-vacuity: the old version relabelled E5 to "E6", which deleted E5 and let
    the missing-row arm satisfy the assertion. A sixth row keeps 5/5 present, so
    only the "not an … criterion" branch can produce this finding.

    The vocabulary widened on 2026-11-06 (`#10982`): the record now registers `A1`–`A5`, so the
    gate must RECOGNISE them (`RECOGNISED_CRITERIA`) without making them REQUIRED.

    ⛔ IT WIDENED AGAIN ON 2026-11-10 AND THIS ARM'S ID MOVED WITH IT (`#11673`). `E6` is now a
    RECOGNISED capstone row — the sixth the owner ruled on 2026-11-05 — so `E6` is no longer unknown
    and the unknown id here is `E7`. That move is REQUIRED by the new row and is the arm's whole
    point: leaving `E6` here would assert the opposite of what the tree does. ⛔ RECOGNISED is the
    ONLY half `E6` has: it is in `RECOGNISED_CRITERIA` (this arm's vocabulary) and in NEITHER
    `CRITERIA` nor the epic's closing set. `#7949`'s close condition is the five-row sentence, and
    §3.7's `A`-row precedent is that a row is registered, measured and reported before it may gate;
    `test_the_sixth_capstone_row…` pins both halves.
    """
    rec = _record()
    rec["rows"].append(dict(rec["rows"][4], criterion="E7"))
    msgs = _messages(rec)
    assert any("not an E1–E5, A1–A5 or E6 criterion" in m for m in msgs), msgs


# ── V4/V5: green means measured, with a file ─────────────────────────────

def _green(rec: dict) -> dict:
    row = rec["rows"][0]
    row.update(verdict="GREEN", evidence_kind="measurement",
               evidence="docs/evidence/7949-capstone/capstone.log",
               numerator=31, denominator=50, blocked_by=None,
               corpus_sha256="a" * 64)
    rec["corpus"] = {"path": "corpus.json", "sha256": "a" * 64, "turns": 50}
    # A green row rests on a pre-registration the run READ: the block says so.
    rec["prereg"] = {"sha": rec["prereg"]["sha"], "status": "OK",
                     "artifact": rec["prereg"]["artifact"]}
    rec["run"] = {"status": "COMPLETED", "reason": "eight steps",
                  "steps_observed": list(cvc.STEPS),
                  "steps_required": list(cvc.STEPS)}
    return rec


def test_green_row_with_missing_evidence_file_is_a_finding():
    rec = _record()
    _green(rec)
    rec["rows"][0]["evidence"] = "docs/evidence/7949-capstone/never-written.log"
    assert "V4" in _codes(rec)


def test_row_without_an_evidence_path_is_a_finding():
    rec = _record()
    rec["rows"][0]["evidence"] = ""
    assert "V4" in _codes(rec)


def test_evidence_path_escaping_the_repo_is_a_finding():
    rec = _record()
    rec["rows"][0]["evidence"] = "../../etc/passwd"
    assert "V4" in _codes(rec)


def test_green_row_on_a_refusal_record_is_a_finding():
    """A refusal cannot be a measurement wearing a green verdict."""
    rec = _record()
    _green(rec)
    rec["rows"][0]["evidence_kind"] = "refusal"
    assert "V5" in _codes(rec)


def test_green_with_empty_denominator_is_a_finding():
    rec = _record()
    _green(rec)
    rec["rows"][0]["denominator"] = 0
    assert "V5" in _codes(rec)


def test_green_with_zero_numerator_is_a_finding():
    """0 successes is the SILENT-DROP shape, never a green measurement.

    Non-vacuity (#9080 review F3): the documented rule is ``0 < numerator``, the
    code accepted ``0 <= numerator``, and no test covered 0 — so the two halves
    could disagree without a red. ``_s4_merge``'s ``kept_from_s2=0`` of 15 is
    exactly the total silent drop E4's row exists to refuse.
    """
    rec = _record()
    _green(rec)
    rec["rows"][0]["numerator"] = 0
    msgs = _messages(rec)
    assert any("at least ONE success" in m for m in msgs), msgs


def test_green_with_boolean_counts_is_a_finding():
    """A JSON ``true`` is not an integer count (#9089 review, P2).

    ``bool`` subclasses ``int``, so the pre-fix ``isinstance(num, int)`` arm
    accepted ``"numerator": true, "denominator": true`` and ``0 < True <= True``
    then passed the range arm: the gate read a malformed block as a GREEN
    *measurement* (reproduced: ``_codes`` empty, ``--require-green`` exit 0),
    which is the one wrong-typed shape this file's contract turned the wrong
    way. Both halves are asserted, because either alone still admits a count
    of one boolean and one real number.
    """
    for field in ("numerator", "denominator"):
        rec = _record()
        _green(rec)
        rec["rows"][0][field] = True
        assert "V5" in _codes(rec), field
    rec = _record()
    _green(rec)
    rec["rows"][0].update(numerator=1, denominator=True)
    assert "V5" in _codes(rec), "a true denominator is not a denominator"


def test_e4_measured_with_a_boolean_denominator_is_a_finding():
    """The same bool-is-an-int hole on V10's row arm (#9089 review, P2).

    V10 asks whether E4's measured denominator is a positive count; with
    ``denominator: true`` that question was answered ``True > 0``, so the one
    row carrying numbers could be measured against a boolean and the tally
    still printed "denominators agree".
    """
    receipt = probe.e4_receipt({"s4_merge": {"s2_items": 15,
                                           "kept_from_s2": 14}})
    rec = _completed_record(receipt)
    e4 = next(r for r in rec["rows"] if r["criterion"] == "E4")
    e4["denominator"] = True
    rec["run"]["e4_receipt"]["denominator"] = True
    msgs = _messages(rec)
    assert any("no positive" in m for m in msgs), msgs


def test_a_measurement_row_without_a_corpus_is_a_finding_without_being_green_or_red():
    """V7 applies to what a row MEASURED, not to the verdict word (#9089 cycle 8).

    The arm fired only on GREEN/RED, so a row declaring `evidence_kind:
    "measurement"` under a non-GREEN verdict — exactly the shape
    `capstone_run.py::completed_rows` writes for four of five rows — carried no
    corpus obligation: a null `corpus_sha256` against a log that identified a
    corpus produced NO finding and the tally printed "structurally sound".
    Non-vacuity: the same row as RED yields V7, which is what made the gap
    invisible.
    """
    rec = _record()
    rec["rows"][0].update({"verdict": "BLOCKED",
                           "evidence_kind": "measurement",
                           "corpus_sha256": None})
    codes = _codes(rec)
    assert "V7" in codes, codes


def test_a_receipt_with_no_denominator_key_does_not_back_the_rows_number():
    """V10: absence is the same non-agreement as a wrong value (#9089 cycle 8).

    `15/15` on E4's row with a receipt that is present but carries no
    `denominator` key was SKIPPED by the `in receipt` guard, so the row's number
    stood unbacked while the gate reported one number deciding E4. The arm's own
    rule is that the row must carry the SAME denominator the receipt computed.
    """
    receipt = probe.e4_receipt({"s4_merge": {"s2_items": 15,
                                           "kept_from_s2": 14}})
    rec = _completed_record(receipt)
    del rec["run"]["e4_receipt"]["denominator"]
    msgs = _messages(rec)
    assert any("carries no denominator" in m for m in msgs), msgs


def test_a_measured_e4_with_no_receipt_at_all_is_a_finding():
    """V10: absence covers the whole block, not just one key (#9089 review cycle 9).

    Tightening the arm for a receipt that lacks a `denominator` key left the
    broader shape open: deleting `run.e4_receipt` entirely (or making it a
    string) skipped the arm, so `15/15` stood with NO second copy and the gate
    still called the table sound. The probe always writes the block on its
    COMPLETED path, so only a hand-edited/newer-shape table reaches this — which
    is exactly the copy V10 exists to police.
    """
    for broken in (None, "15/15", [15]):
        receipt = probe.e4_receipt({"s4_merge": {"s2_items": 15,
                                               "kept_from_s2": 14}})
        rec = _completed_record(receipt)
        if broken is None:
            del rec["run"]["e4_receipt"]
        else:
            rec["run"]["e4_receipt"] = broken
        msgs = _messages(rec)
        assert any("no second copy" in m for m in msgs), (broken, msgs)


def test_a_boolean_receipt_denominator_against_a_numeric_row_is_a_finding():
    """A copy that is not a number cannot AGREE with the row's (#9089 cycle 2).

    The agreement arm is the one place where a malformed value must not merely
    be excluded: the pre-helper code fired here (``True != 15``), and a fix that
    guards the comparison with ``isinstance``-style narrowing silently SKIPPED
    it — dropping a true-positive while reporting "denominators agree" about
    ``15`` and ``true``. So the row keeps its honest count and only the receipt
    copy is corrupted.
    """
    receipt = probe.e4_receipt({"s4_merge": {"s2_items": 15,
                                           "kept_from_s2": 14}})
    rec = _completed_record(receipt)
    e4 = next(r for r in rec["rows"] if r["criterion"] == "E4")
    assert e4["denominator"] == 15, e4
    rec["run"]["e4_receipt"]["denominator"] = True
    msgs = _messages(rec)
    assert any("cannot agree" in m for m in msgs), msgs


def test_sibling_copies_disagree_when_one_is_a_boolean_count():
    """``True == 1`` must not read as two copies of one number (#9089 cycle 2).

    V8 compares carried denominators with ``!=`` on raw values, so a sibling row
    carrying ``true`` agreed with the other's ``1``. Pre-existing rather than a
    regression, but the same malformed-shape class the boolean refusal exists
    to close, at the comparison that decides whether a number was carried
    faithfully — so it is closed here too.
    """
    rec = _record()
    _green(rec)
    rec["rows"][1].update(verdict="GREEN", evidence_kind="measurement",
                          evidence=rec["rows"][0]["evidence"],
                          numerator=31, denominator=True, blocked_by=None,
                          corpus_sha256="a" * 64, sibling="E1")
    assert "V8" in _codes(rec), "true must not agree with the sibling's 50"
    # And the honest pair stays silent: the refusal is of the BOOLEAN, not of
    # the agreement arm.
    rec = _record()
    _green(rec)
    rec["rows"][1].update(verdict="GREEN", evidence_kind="measurement",
                          evidence=rec["rows"][0]["evidence"],
                          numerator=31, denominator=50, blocked_by=None,
                          corpus_sha256="a" * 64, sibling="E1")
    assert "V8" not in _codes(rec)


def test_green_row_naming_a_blocker_is_a_finding():
    rec = _record()
    _green(rec)
    rec["rows"][0]["blocked_by"] = "#9076"
    assert "V5" in _codes(rec)


def test_green_without_all_eight_steps_observed_is_a_finding():
    """The epic measures the pipeline end to end — a step probe is not a row."""
    rec = _record()
    _green(rec)
    rec["run"]["steps_observed"] = ["S0", "S1", "S2.1", "S3", "S5", "S6"]
    assert "V5" in _codes(rec)


def test_green_row_whose_evidence_predates_the_preregistration_is_a_finding(
        tmp_path):
    """`0 rows green where the evidence artifact predates the pre-registration`.

    The pair is built in a throwaway repo (parent, then child): the row is
    measured at the PARENT while the thresholds were frozen at the CHILD, so
    the evidence predates them by construction. Before this, the test read
    ``git rev-parse HEAD~1`` at MODULE IMPORT, which does not resolve in CI's
    depth-1 checkout and turned the whole file into a collection error on
    every PR.
    """
    repo, parent, child = _ancestry_pair(tmp_path)
    rec = _record()
    _green(rec)
    rec["prereg"]["sha"] = child
    # Every row is stamped with the ONE run head (V3 resolves each of them
    # against `repo`, so a row still carrying this checkout's HEAD would red on
    # V3 for the wrong reason), and that head predates the thresholds.
    for row in rec["rows"]:
        row["sha"] = parent
    findings = cvc.check(rec, repo=repo, require_green=False)
    codes = [code for code, _w, _m in findings.items]
    assert codes == ["V5"], findings.render()
    assert "PREDATES" in findings.render()


def test_green_row_without_a_frozen_preregistration_is_a_finding():
    rec = _record()
    _green(rec)
    rec["prereg"]["sha"] = None
    assert "V5" in _codes(rec)


def test_green_row_with_a_sha_that_does_not_resolve_is_a_finding():
    """A GREEN row must be provable where the commit still exists.

    Resolution is REPORTED by default and FAILS only under
    `--require-resolvable` (see V11): the acceptance command stamps the BRANCH
    head, and main carries single-parent squashes, so requiring it by default
    would red this bundle's own shipped-log test on every PR after merge.
    """
    rec = _record()
    _green(rec)
    rec["rows"][0]["sha"] = "0" * 40
    codes = _codes(rec, require_resolvable=True)
    assert "V11" in codes, codes
    # not a finding by default — but it IS reported
    findings = cvc.check(rec, repo=_REPO, require_green=False)
    assert not findings, findings.render()
    assert findings.unresolved


def test_a_green_row_under_a_log_that_says_the_prereg_was_never_read_reds():
    """REGRESSION (#9089 review cycle 5): V5 read `prereg.sha` and never
    `prereg.status`, so a table that records `status: "ABSENT"` in its own
    block — denying the read the green verdict rests on — passed 5/5 GREEN and
    `--require-green` exited 0. The epic's closing verdict was granted on a log
    that says the pre-registration was never read.
    """
    rec = _record()
    _green(rec)
    # ⛔ THE SIXTH ROW (#11673) IS OPTIONAL, AND `V9` DOES NOT FIRE FOR ITS ABSENCE. `E6` is
    # RECOGNISED, not required and not closing: `#7949`'s close condition is the FIVE-row sentence,
    # following §3.7's `A`-row precedent (registered, measured, reported — not closing). This arm's
    # claim is "the rows ARE green; the V5s are the defect", so stamping a GREEN sixth row here is a
    # FORWARD case (a table that carries `E6` is checked row-for-row, V5 included) — not, as an
    # earlier revision had it, a necessity created by a six-row `CLOSING_CRITERIA`.
    rec["rows"].append(dict(rec["rows"][0], criterion="E6"))
    for row in rec["rows"]:
        row.update(verdict="GREEN", evidence_kind="measurement",
                   evidence="docs/evidence/7949-capstone/capstone.log",
                   numerator=10, denominator=50, blocked_by=None,
                   corpus_sha256="a" * 64, sha=HEAD)
    rec["prereg"]["status"] = "ABSENT"
    codes = _codes(rec, require_green=True)
    # ONE V5 PER ROW, and the table now carries SIX (#11673's E6) — the count is the
    # row count, not a constant; a 6-row table with the frozen prereg missing V5s 6x.
    assert codes.count("V5") == 6, codes
    assert "V9" not in codes, codes


def test_an_unreadable_log_shape_is_a_usage_error_not_a_verdict(tmp_path, capsys):
    """A block that parses but is not a table, and a non-UTF-8 byte, are exit 2.

    Both used to raise and surface as exit 1 — the code that means "the table
    has findings", which a lane reads as a verdict on the evidence.
    """
    for name, body in (
        ("not-a-table.log", f"x\n{cvc.BEGIN}\n[]\n{cvc.END}\n"),
        ("null-table.log", f"x\n{cvc.BEGIN}\nnull\n{cvc.END}\n"),
    ):
        p = tmp_path / name
        p.write_text(body)
        assert cvc.main([str(p)]) == 2, name
    raw = tmp_path / "bad-bytes.log"
    raw.write_bytes(b"x\n" + cvc.BEGIN.encode() + b"\n{\xff}\n" + cvc.END.encode() + b"\n")
    assert cvc.main([str(raw)]) == 2


def test_an_unreachable_prereg_sha_does_not_accuse_the_evidence_of_predating():
    """REGRESSION (#9089 review cycle 4): the prereg commit is the OTHER operand
    of the ancestry test, and `_is_ancestor` read git's exit 128 ("cannot
    answer") as "not an ancestor".

    Measured before the fix: rows at a REAL sha with `prereg.sha` absent from
    the object DB produced five `V5 — evidence PREDATES the pre-registration`
    findings, exit 1 — a false accusation about the evidence, with a cause the
    lane cannot remediate. It is now REPORTED as unreported provenance.
    """
    rec = _record()
    _green(rec)
    for row in rec["rows"]:
        row.update(verdict="GREEN", evidence_kind="measurement",
                   evidence="docs/evidence/7949-capstone/capstone.log",
                   numerator=10, denominator=50, blocked_by=None,
                   corpus_sha256="a" * 64, sha=HEAD)
    rec["prereg"]["sha"] = "d" * 40          # well-formed, not in this repo
    findings = cvc.check(rec, repo=_REPO, require_green=False)
    codes = [c for c, _w, _m in findings.items]
    assert "V5" not in codes, findings.render()
    # ⚠️ The REASON is environment-dependent since #13800: a full clone answers
    # "not in this object DB" in ms, while a `blob:none` clone cannot prove
    # absence inside the bound and reports the clock instead. Both are correct
    # for a squashed/absent prereg sha, and NEITHER may become a V5 finding —
    # which is the property this arm exists for.
    reasons = [why for kind, sha, why in findings.unresolved
               if kind == "prereg" and sha == "d" * 40]
    assert reasons, findings.unresolved
    assert ("not in this object DB" in reasons[0]
            or "could not answer" in reasons[0]), reasons
    assert "V11" in _codes(rec, require_resolvable=True)


def test_an_unreadable_repo_is_a_usage_error_not_a_verdict(tmp_path, capsys):
    """Exit 1 means "the table has findings" — a lane reads it as a verdict.

    An unreadable `--repo` used to reach `subprocess.run(cwd=…)` and raise
    FileNotFoundError, exiting 1 on a traceback.
    """
    log = tmp_path / "capstone.log"
    log.write_text(LOG.read_text())
    assert cvc.main([str(log), "--repo", str(tmp_path / "nope")]) == 2


def test_a_wrong_typed_nested_block_is_a_usage_error_not_a_traceback(tmp_path, capsys):
    """REGRESSION (#9089 review): only the ROOT record was type-checked.

    `run` / `prereg` / `corpus` are read with `.get` UNCONDITIONALLY, so a truthy
    non-object raised `AttributeError: 'list' object has no attribute 'get'` out
    of `check()` and surfaced as **exit 1 with a traceback** — the code this
    tool reserves for "the table has findings". A lane that reads exit 1
    concludes the EVIDENCE is bad when the artifact was merely malformed, and no
    verdict was ever reached.

    Non-vacuity: measured on the pre-fix tool, every shape below raised out of
    `main()` (AttributeError) or out of the tally loop (TypeError) — the `== 2` /
    `== 1` assertions are unreachable there.
    """
    for key in ("corpus", "prereg", "run"):
        rec = _record()
        rec[key] = [1]          # truthy, not an object
        log = tmp_path / f"{key}-block.log"
        log.write_text(f"x\n{cvc.BEGIN}\n{json.dumps(rec)}\n{cvc.END}\n")
        assert cvc.main([str(log), "--repo", str(_REPO)]) == 2, key
        assert "not an object" in capsys.readouterr().err, key
    # `rows: 5` is V2's own finding (the table is five rows), so it is exit 1 —
    # but with a VERDICT on the table, not the TypeError the tally loop raised.
    rec = _record()
    rec["rows"] = 5
    log = tmp_path / "rows-block.log"
    log.write_text(f"x\n{cvc.BEGIN}\n{json.dumps(rec)}\n{cvc.END}\n")
    assert cvc.main([str(log), "--repo", str(_REPO)]) == 1
    assert "V2" in capsys.readouterr().err


def test_a_cited_block_that_is_not_a_table_is_a_V6_finding_not_a_traceback(tmp_path):
    """REGRESSION (#9089 review): `extract_block` is raw `json.loads`, so a
    cited file whose block is `[]` / `"x"` made `cited.get` raise AttributeError
    — not in the V6 except tuple — and escaped `check()` as a traceback.

    V6 reads a SECOND file (an operator-supplied artifact), which is exactly
    where the guard is easiest to miss: the shipped V6 test cites `README.md`,
    which has no markers and takes the `ValueError` arm.

    Non-vacuity: both shapes below raised AttributeError / TypeError pre-fix;
    each is now the SAME finding an unmarked prose file already produced.
    """
    cited_dir = tmp_path / "docs/evidence/7949-capstone"
    cited_dir.mkdir(parents=True)
    cases = {
        "empty-list.log": "[]",
        "a-string.log": '"x"',
        # a criterion that is a LIST is unhashable — the set comprehension in
        # V6 raised TypeError on it (the V2 census already guards this shape).
        "unhashable-criterion.log": json.dumps({"rows": [{"criterion": ["E5"]}]}),
    }
    for name, block in cases.items():
        (cited_dir / name).write_text(f"x\n{cvc.BEGIN}\n{block}\n{cvc.END}\n")
        rec = _record()
        for row in rec["rows"]:
            row["evidence"] = f"docs/evidence/7949-capstone/{name}"
        findings = cvc.check(rec, repo=tmp_path, require_green=False)
        codes = [c for c, _w, _m in findings.items]
        assert codes.count("V6") == 5, (name, findings.render())


def test_a_non_iterable_steps_observed_does_not_crash_a_green_row():
    """REGRESSION (#9089 review): `tuple(run.get("steps_observed") or ())` raised
    TypeError on a non-iterable, escaping as exit 1 on a traceback.

    Non-vacuity: `tuple(5)` raises, so the pre-fix `_codes` call errored instead
    of returning findings; a value that observes nothing is now the V5 finding
    it should be.
    """
    rec = _record()
    _green(rec)
    rec["run"]["steps_observed"] = 5
    codes = _codes(rec)
    assert "V5" in codes, codes


def test_an_unhashable_criterion_in_the_outer_row_is_a_V6_finding_not_a_traceback():
    """REGRESSION (#9089 review): the THIRD site of the unhashable-criterion shape.

    V2's census and V6's ``cited_ids`` both filter a ``criterion`` down to
    hashable scalars — but ``cid`` in ``if cid not in cited_ids`` is the OUTER
    row's value, used as a SET MEMBER, and it was never guarded. So a row whose
    criterion is ``["E5"]`` raised ``TypeError: unhashable type: 'list'`` out of
    ``check()``; ``main()`` has no handler, so the tool exited **1** — the code
    documented as "the table has findings", i.e. a verdict ON THE EVIDENCE —
    while the artifact was merely malformed. That is the exact failure mode the
    module's own comments call out on the two peer sites.

    Non-vacuity: `["E5"] not in {...}` raises, so on the pre-fix tool this call
    errored instead of returning findings (measured: ``TypeError: unhashable
    type: 'list'``). The row now gets the same "no cited log can carry it"
    finding the cited-log arm already produces for a row name that is not one.
    """
    rec = _record()
    rec["rows"][4]["criterion"] = ["E5"]
    findings = cvc.check(rec, repo=_REPO, require_green=False)
    v6 = [m for code, _w, m in findings.items if code == "V6"]
    assert v6, findings.render()
    assert "not a row name" in v6[0], findings.render()


def test_an_unhashable_sibling_does_not_crash_the_denominator_check():
    """REGRESSION (#9089 review): `by_id.get(sib)` with an unhashable sibling
    raised TypeError out of `check()` — exit 1 on a traceback.

    Non-vacuity: `dict.get(["E1"])` raises, so pre-fix this call errored; the
    shape is now V8's "sibling is not a row" finding.
    """
    rec = _record()
    rec["rows"][1]["sibling"] = ["E1"]
    codes = _codes(rec)
    assert "V8" in codes, codes


def test_a_green_table_with_no_frozen_prereg_reds_even_when_the_sha_is_absent():
    """REGRESSION (#9089 review cycle 3): the frozen-threshold rule needs no git.

    Making sha resolution report-only put the `prereg_sha is None` branch behind
    the resolvability guard, so a 5/5-green table with NO frozen
    pre-registration reported "structurally sound" (exit 0, even with
    --require-green) as soon as the row shas were absent-but-well-formed — the
    exact shape a depth-1 CI clone produces. A pre-registration that does not
    exist is not a thing git resolution can excuse.
    """
    rec = _record()
    _green(rec)
    # the sixth row because V5 fires PER ROW: this test asserts one V5 per row on a green table,
    # and #11673 registered `E6`, so the fixture carries six. (It is NOT here because V9 reads
    # E1–E6 — V9 runs over the five-row `CRITERIA`; see the sibling arm asserting `"E6" not in
    # cvc.CRITERIA`, and #7949's own close condition, which is the five-row sentence.)
    rec["rows"].append(dict(rec["rows"][0], criterion="E6"))
    for row in rec["rows"]:
        row.update(verdict="GREEN", evidence_kind="measurement",
                   evidence="docs/evidence/7949-capstone/capstone.log",
                   numerator=10, denominator=50, blocked_by=None,
                   corpus_sha256="a" * 64)
    rec["prereg"] = {"sha": None, "status": "ABSENT",
                     "artifact": "docs/evidence/7949-capstone/preregistration.json"}
    # the shas are well-formed but absent here, so ancestry cannot be answered
    for row in rec["rows"]:
        row["sha"] = "1234567890abcdef" + "0" * 24
    codes = _codes(rec, require_green=True)
    # one per row, six rows since #11673 registered E6 (see the status arm above)
    assert codes.count("V5") == 6, codes
    assert "V9" not in codes, codes      # the rows ARE green; the V5s are the defect


def test_a_NON_GREEN_row_whose_sha_is_unresolvable_is_still_RESOLVED_ON_REQUEST():
    """REGRESSION (#9089 review). The resolve check lived inside the GREEN
    branch, so it ran on ZERO rows of the shipped table — which is 0/5 green.

    Non-vacuity: five rows stamped ``"0"*40`` returned no findings at all
    before the fix, while the tool printed "5/5 rows carry an evidence
    artifact + sha". A row whose stamped commit cannot be resolved has
    provenance nobody can re-derive, whatever its verdict says.
    """
    rec = _record()
    for row in rec["rows"]:
        row["sha"] = "0" * 40
    codes = _codes(rec, require_resolvable=True)
    # ONE V11, not five: the five rows share one pointer and V11 names the
    # POINTER (a note that said "5 row sha(s)" about one sha is a wrong
    # remediation target).
    assert codes.count("V11") == 1, codes
    assert "V5" not in codes, codes
    # and it is reported (not silently dropped) without the flag
    findings = cvc.check(rec, repo=_REPO, require_green=False)
    assert {kind for kind, _p, _w in findings.unresolved} == {"row"}


def test_green_row_with_an_unparseable_sha_is_a_finding():
    rec = _record()
    _green(rec)
    rec["rows"][0]["sha"] = "not-a-sha"
    assert "V3" in _codes(rec)


# ── V6: a red row names its cause ────────────────────────────────────────

def test_non_green_row_without_a_blocker_is_a_finding():
    rec = _record()
    rec["rows"][2]["blocked_by"] = None
    assert "V6" in _codes(rec)


def test_non_green_row_with_a_non_issue_blocker_is_a_finding():
    rec = _record()
    rec["rows"][2]["blocked_by"] = "not landed yet"
    assert "V6" in _codes(rec)


def test_refusal_row_must_cite_the_log_it_is_recorded_in():
    rec = _record()
    rec["rows"][2]["evidence"] = "docs/evidence/7949-capstone/README.md"
    assert "V6" in _codes(rec)


# ── V7/V8: denominators carried, one corpus ──────────────────────────────

def test_measured_row_without_a_corpus_sha_is_a_finding():
    rec = _record()
    _green(rec)
    rec["rows"][0]["corpus_sha256"] = None
    assert "V7" in _codes(rec)


def test_measured_row_on_a_different_corpus_is_a_finding():
    rec = _record()
    _green(rec)
    rec["rows"][0]["corpus_sha256"] = "b" * 64
    assert "V7" in _codes(rec)


def test_a_measured_row_against_a_log_with_no_corpus_sha_is_a_finding():
    """REGRESSION (#9089 review): the compare used to be SKIPPED when the log
    carried no corpus sha (``and corpus.get("sha256")``), so a measured row
    naming ANY corpus passed against a log that names none.

    Non-vacuity: a GREEN row with ``corpus_sha256="b"*64`` against a log whose
    ``corpus.sha256`` is null returned no finding before the fix. "Two corpora
    cannot share one verdict" is unenforceable where nobody wrote down which
    corpus ran — so the absence IS the finding.
    """
    rec = _record()
    _green(rec)
    rec["corpus"] = {"path": "corpus.json", "sha256": None, "turns": None}
    rec["rows"][0]["corpus_sha256"] = "b" * 64
    assert "V7" in _codes(rec)


def test_a_measured_E4_with_the_4_edge_denominator_is_a_finding():
    """E4's row says it *fails if the denominator is 4* — the historical defect
    merged 4 of the 15 reachable edges, so a 4 is the defect re-appearing.

    The probe computed `denominator_is_the_4_edge_defect` and used it only in a
    NOTE, so a measured E4 with denominator 4 passed the gate (#9089 review).
    """
    rec = _record()
    _green(rec)
    e4 = rec["rows"][3]
    e4.update(verdict="GREEN", evidence_kind="measurement",
              evidence=rec["rows"][0]["evidence"], numerator=3, denominator=4,
              blocked_by=None, corpus_sha256="a" * 64)
    assert "V10" in _codes(rec)
    # E1 (denominator 50) on the same record is not the defect
    assert "V10" not in _codes(_record())


def test_sibling_denominator_disagreement_is_a_finding():
    """E1 and E2 share one corpus; a restated denominator can drift."""
    rec = _record()
    _green(rec)
    rec["rows"][1].update(verdict="GREEN", evidence_kind="measurement",
                          evidence=rec["rows"][0]["evidence"],
                          numerator=30, denominator=50, blocked_by=None,
                          corpus_sha256="a" * 64, sibling="E1")
    rec["rows"][1]["numerator"] = 30
    assert "V8" in _codes(rec)


def test_sibling_names_an_absent_row_is_a_finding():
    rec = _record()
    rec["rows"][0]["sibling"] = "E9"
    assert "V8" in _codes(rec)


# ── the extract block ────────────────────────────────────────────────────

def test_missing_markers_is_a_usage_error(tmp_path=None):
    import pytest
    with pytest.raises(ValueError):
        cvc.extract_block("no table here")


def test_reversed_markers_is_a_usage_error():
    import pytest
    with pytest.raises(ValueError):
        cvc.extract_block(f"{cvc.END}\n{{}}\n{cvc.BEGIN}")


def test_two_verdict_blocks_is_a_usage_error_not_a_stale_green(tmp_path, capsys):
    """REGRESSION (#9089 review): the gate read only the FIRST block.

    `text.index(BEGIN)`/`text.index(END)` stop at the first marker pair, so a log
    holding a valid table followed by a NEWER run answered off the older one.
    Reachable with no forgery at all: piping a re-run into the committed log
    (`capstone_run.py | tee -a capstone.log`) is enough, and the gate is the only
    thing that could have noticed.

    The two blocks are the SHIPPED log's own machine table, duplicated — the
    `tee -a` shape exactly, and a VALID table (the single-copy control below is
    exit 0), not a hand-built summary fixture. MEASURED with the parent commit's
    `extract_block` swapped back in over this same file: exit 0, "structurally
    sound", because the first copy decided and the second was never read. Post-fix
    it is a usage error.
    """
    single = LOG.read_text()
    assert cvc.main([str(LOG), "--repo", str(_REPO)]) == 0  # the control
    doubled = single + "\n" + single[single.index(cvc.BEGIN):]
    log = tmp_path / "appended.log"
    log.write_text(doubled)
    assert cvc.main([str(log), "--repo", str(_REPO)]) == 2
    err = capsys.readouterr().err
    assert "exactly one verdict block" in err, err
    assert "2" in err and str(cvc.BEGIN) in err, err
    # And the module-level contract, so a direct caller cannot bypass main().
    import pytest
    with pytest.raises(ValueError, match="exactly one verdict block"):
        cvc.extract_block(doubled)


# ── the RUN's observers — every row is derived from these ────────────────
#
# TWO fixtures, deliberately, because there are two different objects and
# conflating them is what made the original observer tests vacuous (#9080
# review F2/P1). ``_extractor_result`` is ``extractor_v2.extract_session_v2``'s
# OWN return; ``_receipt`` is what ``TortoiseSDK.capture_session`` — the entry
# point the probe actually drives — hands back. The probe holds the SECOND one.
#
# #9116's seam is what reconciles them: ``_capture_step_witness`` copies the
# stages' own facts onto the receipt's ``stats`` key, so ``_seam_receipt`` below
# is the object a CURRENT ``capture_session`` returns — built by calling the real
# SDK helper, never by hand (a hand-built witness could not red when the SDK
# stops producing one, which is the whole point of pinning this).
def _extractor_result(**over) -> dict:
    """``extract_session_v2``'s return — NOT what the probe is handed."""
    result = {
        "stats": {"edus": 12, "chunks": 1,
                  "llm": {"by_stage": {"s1": {"calls": 1},
                                       "s2": {"calls": 1}}},
                  "s4_merge": {"s2_items": 15, "kept_from_s2": 15,
                               "merged_items": 15, "s4_items": 2,
                               "corrected_by_s4": 0,
                               "verbatim_reemissions": 0, "added_by_s4": 0}},
        "story_arc": "A narrative.",
        "embed_list": {"entities": [1], "events": [1], "points": [1],
                       "operators": [1]},
        # The VET surface as ``_run_vet_pass`` really shapes it: its counts
        # under ``stats``, plus a ``decisions`` block that mirrors the embed
        # list's own text PER CANDIDATE (``vet_gate.vet_candidates``). The seam
        # must forward the first and never the second (#10214 review, P1) — the
        # text is here so a leak reds instead of passing on a thin fixture.
        "vet": {"enabled": True,
                "s2": {"stats": {"candidates": 3, "discarded": 0,
                                  "by_outcome": {"KEEP": 3},
                                  "arbiter": "none"},
                       "batch": {"size": 3},
                       "decisions": {"pt_0": {"section": "points",
                                               "index": 0,
                                               "text": "Ana Ruiz owns the "
                                                       "rollout of the "
                                                       "Postgres record",
                                               "outcome": "KEEP",
                                               "rule_id": None,
                                               "reason": None}}},
                "union": {}},
        "classify_later": {"enabled": True, "s2": {"assigned": 3}, "union": {}},
        "search": {"mode": "docker", "degraded": False, "reason": None,
                   "queries_run": 15, "entities": [{"id": "o_1"}],
                   "points": [], "events": []},
        "payload": {"points": []},
    }
    for k, v in over.items():
        if v is None:
            result.pop(k, None)
        else:
            result[k] = v
    return result


def _seam_receipt(**over) -> dict:
    """A CURRENT ``capture_session`` receipt — built by the real SDK seam.

    ``tortoise.sdk._capture_stats_with_step_witness`` is the production code that
    puts ``stats["step_witness"]`` on the receipt (#9116), so calling it here
    makes every assertion below a statement about shipped behaviour: let the SDK
    stop copying a stage's block and these tests red.
    """
    from tortoise.sdk import _capture_stats_with_step_witness

    out = _extractor_result(**over)
    return {
        "session_id": "capstone_abc123",
        "turns": 1,
        "extracted": 15,
        "points": [],
        "extraction_mode": "llm:deepseek-direct",
        "ok": True,
        "errors": [],
        "warnings": [],
        "diagnostics": [],
        "stats": _capture_stats_with_step_witness(out, 15),
        "capture_redactions": 0,
    }


def _receipt(**over) -> dict:
    """A ``capture_session`` receipt that carries NO ``step_witness``.

    The keys are the ``resp`` literal the SDK builds (minus the additive
    protocol keys, which merge flat and add no pipeline surface) with the
    ``stats`` sub-key the seam adds REMOVED — i.e. the receipt a REPLAY, a
    keyless capture or the M2 lane returns. A test that shapes this fixture
    differently from that literal is asserting a contract the caller can never
    satisfy — which is the vacuity this file was caught in.

    It is not "the receipt" any more: since #9116's seam a v2 receipt carries
    ``stats["step_witness"]``. Keeping this shape is what lets the tests below
    hold BOTH arms apart — a receipt with no seam must still witness the four
    steps ``stats`` carries and be refused for the four that need the seam.
    """
    result = {
        "session_id": "capstone_abc123",
        "turns": 1,
        "extracted": 15,
        "points": [],
        "extraction_mode": "v2",
        "ok": True,
        "errors": [],
        "warnings": [],
        "diagnostics": [],
        "stats": {"edus": 12, "chunks": 1,
                  "llm": {"by_stage": {"s1": {"calls": 1},
                                       "s2": {"calls": 1}}},
                  "s4_merge": {"s2_items": 15, "kept_from_s2": 15,
                               "merged_items": 15, "s4_items": 2,
                               "corrected_by_s4": 0,
                               "verbatim_reemissions": 0, "added_by_s4": 0}},
        "capture_redactions": 0,
    }
    for k, v in over.items():
        if v is None:
            result.pop(k, None)
        else:
            result[k] = v
    return result


def test_all_eight_steps_are_observable_on_the_object_the_probe_holds():
    """#9116, the acceptance: 8/8 through the REAL entry point's receipt.

    Both halves are the shipped code — ``tortoise.sdk._capture_stats_with_step
    _witness`` builds the ``stats`` the SDK puts on the receipt, and the probe's
    ``observe_steps`` reads it. Non-vacuity: at the pre-fix head this receipt
    carried no ``step_witness``, so the four steps that need it were absent and
    this equality reds.
    """
    result = _seam_receipt()
    assert "step_witness" in result["stats"], sorted(result["stats"])
    seen = probe.observe_steps(result)
    assert set(seen) == set(cvc.STEPS), sorted(set(cvc.STEPS) - set(seen))
    assert all(isinstance(v, str) and v for v in seen.values())


def test_a_receipt_with_no_seam_still_witnesses_the_four_stats_carry():
    """The other arm: no seam ⟹ four steps, and the gap NAMED as the instrument.

    A replay, a keyless capture and the M2 lane all return a receipt with no
    ``step_witness``. Those four are then unobservable, and that must be stated
    as the missing surface (``STEPS_NEEDING_WITNESS``) rather than as a pipeline
    that skipped VET/classify/search/commit.
    """
    seen = probe.observe_steps(_receipt())
    assert set(seen) == {"S0", "S1", "S2.1", "S5"}, sorted(seen)
    assert set(probe.STEPS_NEEDING_WITNESS) == set(cvc.STEPS) - set(seen)


def test_every_witness_block_observe_steps_reads_is_produced_by_the_seam():
    """The contract between the observer and the seam that feeds it (#9116).

    Derives BOTH sides from code, so neither can drift behind a comment:
      * the READ set — every ``w.get("X")`` in ``observe_steps`` — must equal
        ``probe.WITNESS_KEYS``;
      * the PRODUCED set — the top-level keys of
        ``tortoise.sdk._capture_step_witness``'s return, called on a real
        ``extract_session_v2``-shaped ``out`` — must cover every one of them.

    Mutations that red it: read an undeclared ``w.get("foo")``; let the SDK drop
    a block from the witness; rename a block on either side.
    """
    import ast

    from tortoise.sdk import _capture_step_witness

    tree = ast.parse(PROBE.read_text())
    fn = next(n for n in ast.walk(tree)
              if isinstance(n, (ast.FunctionDef,))
              and n.name == "observe_steps")
    read: set[str] = set()
    for node in ast.walk(fn):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue
        if node.func.attr != "get" or len(node.args) != 1:
            continue
        target, key = node.func.value, node.args[0]
        if (isinstance(target, ast.Name) and target.id == "w"
                and isinstance(key, ast.Constant) and isinstance(key.value, str)):
            read.add(key.value)
    assert read == set(probe.WITNESS_KEYS), (
        sorted(read ^ set(probe.WITNESS_KEYS)), "observer read set != declared")

    produced = _capture_step_witness(_extractor_result(), committed=15)
    assert set(probe.WITNESS_KEYS) <= set(produced), (
        sorted(set(probe.WITNESS_KEYS) - set(produced)),
        "the observer reads a witness block the seam does not produce")
    # the dead branch the review found: neither side names a receipt key that
    # does not exist, so a "just copy the extractor's keys" fix cannot sneak in
    assert "extraction" not in produced
    # and the block that carries the one fact no fallback can supply
    assert "queries_run" in produced["search"]


def test_the_witness_forwards_the_vet_counts_and_never_its_candidate_text():
    """The seam's stated bound, held against the surface's real shape (#10214).

    ``_run_vet_pass`` returns ``{"stats", "batch", "decisions"}`` and
    ``decisions`` carries one row PER CANDIDATE with that candidate's own
    ``text`` (plus a ``counterfactual`` quoting it on a discard). The receipt is
    the object ``capture_session`` returns and the hosted response body, so a
    witness that forwards the surface grows with candidate count × text length —
    the exact content ``payload``/``embed_list`` were kept off it to avoid, and
    the opposite of the docstring's "counts and the stage's OWN small stats".

    Mutation that reds it: forward the surface (``"s2": vet.get("s2") or {}``),
    which is what the pre-fix helper did — the fixture's candidate text then
    appears inside ``stats["step_witness"]``.
    """
    import json

    from tortoise.sdk import _capture_step_witness

    out = _extractor_result()
    assert out["vet"]["s2"]["decisions"], "the fixture must carry the leak"
    witness = _capture_step_witness(out, committed=15)
    assert witness["vet"]["enabled"] is True
    # the COUNTS are forwarded — a witness still says the pass did work
    assert witness["vet"]["s2"]["candidates"] == 3, witness["vet"]
    assert "decisions" not in witness["vet"]["s2"], witness["vet"]
    rendered = json.dumps(witness)
    assert "Ana Ruiz owns the rollout" not in rendered, (
        "the witness carried extracted candidate text — a per-candidate surface "
        f"was forwarded instead of its counts: {witness['vet']}")
    # a projection of the surface, not merely "smaller today": the witness's
    # vet block is measured against the surface it projects
    assert len(json.dumps(witness["vet"])) < len(json.dumps(out["vet"])), (
        "the witness is not a projection of the Vet surface: "
        f"{len(json.dumps(witness['vet']))} >= {len(json.dumps(out['vet']))}")


def test_gate_counts_reads_the_bare_classify_shape_it_documents():
    """``_gate_counts`` must answer for BOTH gate shapes it names (#10214 review, P3).

    Two shapes reach this helper and they are not the same shape:

      * the VET surface — ``_run_vet_pass``' ``{"stats", "batch", "decisions"}``,
        counts NESTED under ``stats``;
      * a classify pass's stats — the BARE dict, with no ``stats`` key at all
        (``extractor_v2``: ``s2_classify_stats = out["stats"]``).

    The docstring named both and the code implemented one, so
    ``_gate_counts(<bare classify block>)`` answered ``{}``: a pass that DID work
    reported as IDLE — the misattribution the three-state G5 split exists to
    prevent, one layer below where it was fixed. No verdict shipped wrong only
    because ``_capture_step_witness`` forwards ``classify_later`` raw; the trap was
    armed for the next caller who read the docstring and routed a classify surface
    through this helper.

    Mutation that reds it: return ``{}`` when ``surface["stats"]`` is absent (the
    pre-fix body) — the bare block then reads as an idle pass.
    """
    from tortoise.sdk import _gate_counts

    # (1) the BARE classify shape: counts only, returned as they are.
    classify_block = {"items": 7, "assigned_knn": 5, "assigned_llm": 2,
                      "unassigned": 0}
    assert _gate_counts(classify_block) == classify_block
    assert _gate_counts(classify_block), (
        "a classify pass that assigned 7 kinds was reported as an IDLE pass — "
        "the bare shape is not read"
    )

    # (2) the NESTED VET shape: only its ``stats``, never the per-candidate block.
    vet_surface = {"stats": {"candidates": 3, "kept": 2},
                   "batch": {"prompt": "…"},
                   "decisions": [{"text": "candidate text", "verdict": "keep"}]}
    assert _gate_counts(vet_surface) == {"candidates": 3, "kept": 2}

    # (3) the bound holds in the BARE shape too: a surface that carries candidate
    # material is stripped even when it has no ``stats`` key, so the fallback can
    # never become the leak the nested branch was written to prevent.
    leaked = _gate_counts({"decisions": [{"text": "candidate text"}],
                           "batch": {"prompt": "…"}, "candidates": 3})
    assert leaked == {"candidates": 3}, leaked

    # (4) a non-dict is no pass at all.
    assert _gate_counts(None) == {}
    assert _gate_counts([]) == {}

def test_the_production_capture_path_puts_the_witness_on_the_receipt(monkeypatch):
    """#9116, the WIRING: the real ``capture_session`` returns the seam's record.

    Everything above builds the receipt by calling the helper directly, so none of
    it can tell whether ``_extract_session_v2`` — the production assembly —
    actually puts the helper's output on the receipt. This drives the real entry
    point over the deterministic mock extractor and reads the receipt it hands
    back.

    Mutation that reds it: revert the meta fold to ``"stats": out.get("stats")``
    (the pre-fix line) and the ``step_witness`` key disappears from a REAL
    capture.

    ⚠️ It asserts **7 of 8**, not 8: the mock's classify pass is ENABLED and does
    NO work (``{'enabled': True, 's2': {}, 'union': {}}``), so S2.3 is not
    witnessed — and must not be. Claiming it would be the "OFF population under an
    ON label" failure the bundle already paid for once (#9823). What S2.3 needs is
    a run whose classify pass assigns kinds, not a looser rule here.

    ⚠️ Two properties of the LANE it runs in are handled here rather than
    assumed, because this file is a `core` fast-surface member and NOT
    `uri_requiring:` (and that list is re-derived from COLLECTION aborts, so a
    test-level skip/failure is never subtracted from a URI-empty leg):

      * **the graph is `test`-prefixed** — `graph_name=` binds verbatim, and
        only `test_`/`tortoise_test_*` names are DETACH-DELETEd by the
        session-end sweep (`tests/_embedded.py::wipe_server`). A
        `capstone_…` name is outside every sweep, i.e. one stray graph per run
        on the shared instance (the #5084 class).
      * **S3 is asserted only where the backend can search** — over
        embedded/no URI the extractor's own `search_graph` short-circuits
        (`queries_run=0`, `degraded=True`), so S3 is unwitnessed by the
        BACKEND's answer, not by a seam defect. The wiring claim this test
        exists for does not need S3, so it is stated for the arm it is in
        rather than reding a leg that never promised a searchable backend.
    """
    import uuid as _uuid

    from tortoise.sdk import TortoiseSDK

    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    monkeypatch.setenv("TORTOISE_VET", "1")
    monkeypatch.setenv("TORTOISE_CLASSIFY_LATER", "1")
    graph = f"test_capstone_9116_{_uuid.uuid4().hex[:10]}"
    sdk = TortoiseSDK(graph_name=graph)
    try:
        receipt = sdk._capture_session(
            [{"role": "user",
              "content": ("Daniel Ospina at Premise Labs decided on 2026-10-10 "
                          "to adopt the Postgres record as the system of "
                          "record; the rollout is owned by Ana Ruiz.")}],
            session_id=graph)
    finally:
        sdk.close()

    assert receipt.get("ok") is True, receipt.get("errors")
    stats = receipt.get("stats") or {}
    witness = stats.get("step_witness")
    assert isinstance(witness, dict) and witness, (
        "the production capture path does not put stats['step_witness'] on the "
        f"receipt — the #9116 seam is not wired into _extract_session_v2's meta "
        f"fold (stats keys: {sorted(stats)})")
    # ⛔ ONE-WAY, not equality (#15428): ``probe.WITNESS_KEYS`` is the set
    # ``observe_steps`` READS, and the seam may carry evidence blocks no step of
    # the census grades — the ``consolidation`` diagnostic is one. Every declared
    # block must be produced (the direction that catches a seam that stopped
    # emitting one); a produced block the census does not read is not a defect.
    assert set(probe.WITNESS_KEYS) <= set(witness), (
        sorted(set(probe.WITNESS_KEYS) - set(witness)))

    seen = probe.observe_steps(receipt)
    searchable, why = probe.backend_is_searchable()
    expected = set(cvc.STEPS) - {"S2.3"} - (set() if searchable else {"S3"})
    assert set(seen) == expected, (sorted(set(cvc.STEPS) - set(seen)), why)
    # S2.3's absence is the PASS's own answer, quoted from its block
    assert witness["classify_later"]["s2"] == {}, witness["classify_later"]
    assert witness["vet"]["s2"], witness["vet"]
    if searchable:
        assert witness["search"]["queries_run"], witness["search"]
    else:
        # the backend's own skip answer, NOT a seam defect — stated, not elided
        assert witness["search"]["queries_run"] == 0, (witness["search"], why)
    assert witness["commit"]["payload_produced"] is True, witness["commit"]


def test_a_vet_disabled_pass_does_not_observe_s2_2():
    """The flag-off arm runs no S2.2 — so its table cannot claim S2.2."""
    seen = probe.observe_steps(_seam_receipt(vet={"enabled": False, "s2": {}}))
    assert "S2.2" not in seen
    # and the other seven are still witnessed: one gated pass is not a reason
    # to lose the run's other evidence
    assert set(seen) == set(cvc.STEPS) - {"S2.2"}, sorted(seen)


def test_a_classify_disabled_pass_does_not_observe_s2_3():
    seen = probe.observe_steps(_seam_receipt(
        classify_later={"enabled": False, "s2": {}, "union": {}}))
    assert "S2.3" not in seen


def test_a_flag_on_pass_with_no_activity_is_not_s2_2():
    """`enabled: true` with empty counters is the flag, not the pass (#9823).

    The shape an idled (empty embed list) or fail-open pass leaves. Counting it
    would report an 8/8 from a run whose VET pass never ran — the "OFF
    population under an ON label" failure one layer up.
    """
    seen = probe.observe_steps(_seam_receipt(
        vet={"enabled": True, "s2": {}, "union": {}}))
    assert "S2.2" not in seen


def test_a_pass_without_a_payload_does_not_observe_s6():
    seen = probe.observe_steps(_seam_receipt(payload=None))
    assert "S6" not in seen


def test_a_degraded_search_is_not_s3():
    """A spent budget with `degraded=True` is a search that RAISED, not S3.

    `search_graph` increments `queries_run` BEFORE each attempt and, on the
    first-query exception, returns `{"degraded": True, "reason": "S3 degraded: 
    graph search failed (...)", "queries_run": q_run, ...}`
    (`tortoise/extractor_v2.py:2662-2692`) — so the pair (queries_run > 0,
    degraded=True) is exactly the shape of a search that failed. Scoring that
    attempt as resolved let V5, the epic's ONLY closing gate, pass on a step
    that never resolved, and every E-row measured on the run was then published
    as valid. The README's `S3 RESOLVE` step row records the rule ("a degraded
    search is not S3") — cited by its SENTENCE, not a line number, because this
    branch's own README insertions moved it twice: `298` -> `305` -> `309`, each time
    correct when written, each time stale after the next insertion — and the sibling
    probe already implements it
    (`capstone_measure.py::observe_steps`, the arm that writes that sentence into
    the step's own note).

    Non-vacuity: the healthy arm is asserted FIRST, so deleting the S3 witness
    outright cannot satisfy this pin.
    """
    assert "S3" in probe.observe_steps(_seam_receipt()), (
        "the healthy receipt must still witness S3, or the arm below proves "
        "nothing but an empty stage")
    degraded = probe.observe_steps(_seam_receipt(search={
        "mode": "docker", "degraded": True,
        "reason": "S3 degraded: graph search failed (timeout)",
        "queries_run": 1, "entities": [], "points": [], "events": []}))
    assert "S3" not in degraded, (
        "a degraded search was scored as S3 observed, so V5 can pass on a step "
        f"that never resolved: {degraded.get('S3')}")


def test_a_g5_refusal_blames_the_instrument_not_the_pipeline(tmp_path, monkeypatch):
    """#9116: the refusal must be attributed to the surface, not to the pipeline.

    A bare "steps not observed" reads as "the extractor skipped VET/classify/
    search/commit" — a product finding this probe cannot support, and the one
    reading that would send the epic's readers to #5199/#9077/#7947. The
    non-vacuity: the pre-fix reason named neither #9116 nor the instrument.
    """
    import tortoise.sdk as sdk_mod

    corpus = tmp_path / "corpus.json"
    corpus.write_text(json.dumps([{"role": "user", "content": "hello"}]))
    _read_prereg_ok(monkeypatch, _frozen_prereg(
        corpus={"sha256": probe.corpus_sha256(corpus), "items": 1}))
    monkeypatch.setattr(probe, "backend_is_searchable", lambda: (True, ""))
    monkeypatch.setattr(probe, "model_key_present", lambda: (True, ""))

    class _FakeSDK:
        def _capture_session(self, _turns, session_id=None):
            return _receipt()

    monkeypatch.setattr(sdk_mod, "TortoiseSDK", _FakeSDK)
    out = tmp_path / "g5.log"
    code = probe.main(["--prereg", HEAD, "--corpus", str(corpus),
                       "--out", str(out)])
    assert code == 5, code
    reason = cvc.extract_block(out.read_text())["run"]["reason"]
    assert "INSTRUMENT gap" in reason, reason
    for step in probe.STEPS_NEEDING_WITNESS:
        assert step in reason, (step, reason)
    assert "NOT the pipeline" in reason, reason
    # and it says WHICH surface is missing, so the next lane does not have to
    # re-derive it: the receipt carries no step_witness block at all
    assert "step_witness" in reason, reason


def test_a_g5_refusal_on_a_seam_receipt_blames_the_pipeline_not_the_seam(
        tmp_path, monkeypatch):
    """The other arm (#9116): with the seam PRESENT, an absent step is the run's.

    A v2 receipt carries ``stats["step_witness"]``. If a step is then
    unobserved it is because that stage produced nothing or was gated off — a
    PIPELINE finding, quoted from the witness's own values. Conflating the two
    arms is what sent the epic's readers to the wrong issue in the first place.
    """
    import tortoise.sdk as sdk_mod

    corpus = tmp_path / "corpus.json"
    corpus.write_text(json.dumps([{"role": "user", "content": "hello"}]))
    _read_prereg_ok(monkeypatch, _frozen_prereg(
        corpus={"sha256": probe.corpus_sha256(corpus), "items": 1}))
    monkeypatch.setattr(probe, "backend_is_searchable", lambda: (True, ""))
    monkeypatch.setattr(probe, "model_key_present", lambda: (True, ""))

    class _FakeSDK:
        def _capture_session(self, _turns, session_id=None):
            # VET gated off: the seam is here and says so
            return _seam_receipt(vet={"enabled": False, "s2": {}, "union": {}})

    monkeypatch.setattr(sdk_mod, "TortoiseSDK", _FakeSDK)
    out = tmp_path / "g5-seam.log"
    code = probe.main(["--prereg", HEAD, "--corpus", str(corpus),
                       "--out", str(out)])
    assert code == 5, code
    reason = cvc.extract_block(out.read_text())["run"]["reason"]
    assert "S2.2" in reason, reason
    # the PIPELINE arm, not the instrument one
    assert "INSTRUMENT gap" not in reason, reason
    assert "PIPELINE" in reason, reason
    # and the witness's own values are quoted, so the reader can act on it
    assert '"enabled": false' in reason, reason
    assert "step_witness" in reason, reason


def test_a_g5_refusal_names_an_incomplete_seam_as_the_seam(
        tmp_path, monkeypatch):
    """The THIRD state (#10214 review, P3): present seam, MISSING block.

    G5 split on "is there any ``step_witness``", so a seam that was present but
    carried no block for a step fell into the PIPELINE arm — the refusal then
    asserted the witness *"accounts for the missing step(s)"* and rendered
    ``S2.2: {}``, publishing a defect in ``_capture_step_witness`` as the
    extractor's own report. That is the misattribution the bundle's rule forbids;
    the sibling probe keeps the three states apart (``capstone_measure._seam_cause``
    names this one "present and INCOMPLETE, which is a defect in
    _capture_step_witness").

    Non-vacuity: on the pre-fix arm the reason says ``PIPELINE`` and quotes `{}`.
    """
    import tortoise.sdk as sdk_mod

    corpus = tmp_path / "corpus.json"
    corpus.write_text(json.dumps([{"role": "user", "content": "hello"}]))
    _read_prereg_ok(monkeypatch, _frozen_prereg(
        corpus={"sha256": probe.corpus_sha256(corpus), "items": 1}))
    monkeypatch.setattr(probe, "backend_is_searchable", lambda: (True, ""))
    monkeypatch.setattr(probe, "model_key_present", lambda: (True, ""))

    class _IncompleteSeamSDK:
        def _capture_session(self, _turns, session_id=None):
            receipt = _seam_receipt()
            # the seam IS here — one of its blocks is not
            del receipt["stats"]["step_witness"]["vet"]
            return receipt

    monkeypatch.setattr(sdk_mod, "TortoiseSDK", _IncompleteSeamSDK)
    out = tmp_path / "g5-incomplete.log"
    code = probe.main(["--prereg", HEAD, "--corpus", str(corpus),
                       "--out", str(out)])
    assert code == 5, code
    reason = cvc.extract_block(out.read_text())["run"]["reason"]
    assert "INCOMPLETE" in reason, reason
    assert "_capture_step_witness" in reason, reason
    assert "'vet' block" in reason, reason
    assert "PIPELINE" not in reason, reason
    # it must NOT claim the witness accounts for the step it does not carry
    assert "accounts for the missing" not in reason, reason


def test_a_zero_candidate_g5_refusal_names_the_candidate_count_not_a_marker(
        tmp_path, monkeypatch):
    """The FOURTH idle exclusion must be named as itself (#10215 review r2 P2).

    `observe_idle` refuses an idle claim when the receipt carries no candidate count
    (or zero), because an EMPTY item set skips the pass's `try` and leaves the
    identical `enabled=true`/`s2={}`/`union={}` shape. G5's cause was still an
    ELIMINATION over two possibilities — flag off / *"a failure marker for it IS
    present on the receipt, so the fail-open path fired"* — so this receipt sent its
    reader to debug a crash that never happened, and the refusal asserted a fact
    about the receipt that is false: the error surfaces are empty and there is no
    marker.

    Non-vacuity: on the pre-fix arm the reason contains "failure marker for it IS
    present" and never mentions the candidate count (measured, #10215 review r2).
    """
    import tortoise.sdk as sdk_mod

    corpus = tmp_path / "corpus.json"
    corpus.write_text(json.dumps([{"role": "user", "content": "hello"}]))
    _read_prereg_ok(monkeypatch, _frozen_prereg(
        corpus={"sha256": probe.corpus_sha256(corpus), "items": 1},
        steps={"unconditional": [s for s in cvc.STEPS if s != "S2.3"],
               "conditional": [{"step": "S2.3", "condition": "the map typed "
                                "everything", "idle_evidence": "enabled, no "
                                "activity, no failure", "evidence_issue": 10215}]}))
    monkeypatch.setattr(probe, "backend_is_searchable", lambda: (True, ""))
    monkeypatch.setattr(probe, "model_key_present", lambda: (True, ""))

    empty_map = {"entities": [], "events": [], "points": [], "operators": []}
    classify = {"enabled": True, "s2": {}, "union": {}}

    class _ZeroCandidateSDK:
        def _capture_session(self, _turns, session_id=None):
            # flag ON, no activity, no error surface — and NOTHING to classify
            return _seam_receipt(classify_later=classify, embed_list=empty_map)

    monkeypatch.setattr(sdk_mod, "TortoiseSDK", _ZeroCandidateSDK)
    out = tmp_path / "g5-zero-candidates.log"
    code = probe.main(["--prereg", HEAD, "--corpus", str(corpus),
                       "--out", str(out)])
    assert code == 5, code
    reason = cvc.extract_block(out.read_text())["run"]["reason"]
    # the witness refuses this receipt ...
    assert probe.observe_idle(_seam_receipt(classify_later=classify,
                                            embed_list=empty_map)) == {}
    # ... and G5 names THAT cause instead of a failure marker the receipt lacks
    assert "candidate count" in reason, reason
    assert "failure marker" not in reason, reason


def test_a_degraded_search_refuses_the_completed_table(tmp_path, monkeypatch):
    """END TO END (#10214 review, P1): a degraded search cannot emit a table.

    `queries_run > 0` with `degraded=True` reaches G5 exactly like a resolved
    search did, and G2 cannot catch it (its `backend_is_searchable` is
    env-derived and issues no query). Before this pin the run took the G6 branch
    and wrote `status="COMPLETED"`, `reason="eight steps observed in one pass"`
    — a capstone table published from a step that raised.
    """
    import tortoise.sdk as sdk_mod

    corpus = tmp_path / "corpus.json"
    corpus.write_text(json.dumps([{"role": "user", "content": "hello"}]))
    _read_prereg_ok(monkeypatch, _frozen_prereg(
        corpus={"sha256": probe.corpus_sha256(corpus), "items": 1}))
    monkeypatch.setattr(probe, "backend_is_searchable", lambda: (True, ""))
    monkeypatch.setattr(probe, "model_key_present", lambda: (True, ""))

    class _FakeSDK:
        def _capture_session(self, _turns, session_id=None):
            return _seam_receipt(search={
                "mode": "docker", "degraded": True,
                "reason": "S3 degraded: graph search failed (timeout)",
                "queries_run": 1, "entities": [], "points": [],
                "events": []})

    monkeypatch.setattr(sdk_mod, "TortoiseSDK", _FakeSDK)
    out = tmp_path / "g5-degraded.log"
    code = probe.main(["--prereg", HEAD, "--corpus", str(corpus),
                       "--out", str(out)])
    record = cvc.extract_block(out.read_text())
    assert code == 5, (code, record["run"])
    assert record["run"]["status"] != "COMPLETED", record["run"]
    assert "S3" in record["run"]["reason"], record["run"]["reason"]


def test_a_completed_run_is_reachable_now_that_the_seam_landed(
        tmp_path, monkeypatch):
    """#9116's acceptance, end to end: G5 passes and G6 emits a table.

    Before the seam this was unreachable — the run refused at G5 for EVERY
    input, so no row could ever be GREEN and G6 was dead code. The pre-fix
    version of this test pinned that unreachability; this one pins the other
    side, so the gate cannot silently regress to refusing every run.
    """
    import tortoise.sdk as sdk_mod

    corpus = tmp_path / "corpus.json"
    corpus.write_text(json.dumps([{"role": "user", "content": "hello"}]))
    _read_prereg_ok(monkeypatch, _frozen_prereg(
        corpus={"sha256": probe.corpus_sha256(corpus), "items": 1}))
    monkeypatch.setattr(probe, "backend_is_searchable", lambda: (True, ""))
    monkeypatch.setattr(probe, "model_key_present", lambda: (True, ""))

    class _FakeSDK:
        def _capture_session(self, _turns, session_id=None):
            return _seam_receipt()

    monkeypatch.setattr(sdk_mod, "TortoiseSDK", _FakeSDK)
    out = tmp_path / "g6.log"
    code = probe.main(["--prereg", HEAD, "--corpus", str(corpus),
                       "--out", str(out)])
    assert code == 0, (code, out.read_text()[-800:])
    record = cvc.extract_block(out.read_text())
    assert record["run"]["status"] == "COMPLETED", record["run"]
    assert record["run"]["steps_observed"] == list(cvc.STEPS), record["run"]
    assert not record["run"].get("steps_unobserved"), record["run"]
    assert {row["evidence_kind"] for row in record["rows"]} == {"measurement"}
    # every step a table is built from was OBSERVED in this pass
    assert set(record["run"]["steps_required"]) == set(cvc.STEPS)


def test_a_completed_run_does_not_blame_the_preregistration_it_just_read():
    """REGRESSION (#9089 review): G6 is reached only after G0 READ the frozen
    pre-registration, yet its rows said `evidence_kind="refusal"` and E1/E2
    named `#9075` as the blocker — telling the next lane that the
    pre-registration is still missing and calling a measurement a refusal.

    G6 itself is unreachable while #9116 leaves the receipt witnessless, which
    is why the row construction is a pure function: a fix that lives only
    inside dead code is a fix nothing can pin.
    """
    rows = probe.completed_rows(
        head="a" * 40, corpus_sha="b" * 64,
        receipt=probe.e4_receipt({"s4_merge": {"s2_items": 15,
                                               "kept_from_s2": 14}}))
    assert [r["criterion"] for r in rows] == ["E1", "E2", "E3", "E4", "E5"]
    assert {r["evidence_kind"] for r in rows} == {"measurement"}, rows
    by_id = {r["criterion"]: r for r in rows}
    assert by_id["E1"]["blocked_by"] == probe.ALSO_BLOCKED_BY["E1"]
    assert by_id["E2"]["blocked_by"] == probe.ALSO_BLOCKED_BY["E2"]
    assert all(r["blocked_by"] != "#9075" or r["criterion"] not in ("E1", "E2")
               for r in rows)
    assert {r["sha"] for r in rows} == {"a" * 40}
    assert {r["corpus_sha256"] for r in rows} == {"b" * 64}
    # The sibling link stays (E1/E2 share one corpus) and E4 carries its receipt
    # in BOTH the row's numbers and its note.
    assert by_id["E1"]["sibling"] == "E2" and by_id["E2"]["sibling"] == "E1"
    assert "14/15" in by_id["E4"]["note"], by_id["E4"]["note"]
    assert (by_id["E4"]["numerator"], by_id["E4"]["denominator"]) == (14, 15)


def test_e4_receipt_flags_the_four_denominator():
    """E4's row fails when the denominator is 4 — the historical defect.

    ⛔ The flag is named for the NUMBER (`denominator_is_4`), not for the
    cause. E4's row is phrased over the 15-edge operator gold, but this surface
    measures the S4 merge's ITEM accounting; a name claiming "the 4-edge defect"
    would assert a quantity the receipt cannot see (#9089 review).
    """
    receipt = probe.e4_receipt({"s4_merge": {"s2_items": 4, "kept_from_s2": 4}})
    assert receipt["denominator_is_4"] is True
    assert "denominator_is_the_4_edge_defect" not in receipt, (
        "the flag must not claim a quantity (edges) this surface cannot measure")
    ok = probe.e4_receipt({"s4_merge": {"s2_items": 15, "kept_from_s2": 14}})
    assert ok["denominator_is_4"] is False
    assert (ok["numerator"], ok["denominator"]) == (14, 15)


def _completed_record(receipt: dict) -> dict:
    """The table a COMPLETED run emits, as the gate receives it."""
    rows = probe.completed_rows(head="a" * 40, corpus_sha="b" * 64,
                                receipt=receipt)
    return {
        "schema": cvc.SCHEMA, "issue": 9080, "epic": 7949, "head": "a" * 40,
        "prereg": {"sha": "a" * 40, "status": "OK", "artifact": "x"},
        "corpus": {"path": "corpus.json", "sha256": "b" * 64, "turns": 3},
        "run": {"status": "COMPLETED", "reason": "eight steps observed",
                "steps_observed": list(cvc.STEPS),
                "steps_required": list(cvc.STEPS), "e4_receipt": receipt},
        "rows": rows,
    }


def test_a_completed_run_carries_E4s_receipt_numbers_into_the_row():
    """REGRESSION (#9089 review, P2): E4's row carried `None`/`None` while the
    receipt that decides E4 sat in `run.e4_receipt` and in the row's NOTE.

    V10 fires on the ROW's denominator, so on the only table this probe can
    produce (verdict BLOCKED, evidence owned by another lane) the criterion's
    own failing condition was unreachable. Non-vacuity: before the fix the two
    asserts below read `None` — the numbers existed in the same log, unread.
    """
    receipt = probe.e4_receipt({"s4_merge": {"s2_items": 15,
                                           "kept_from_s2": 14}})
    by_id = {r["criterion"]: r for r in
             probe.completed_rows(head="a" * 40, corpus_sha="b" * 64,
                                  receipt=receipt)}
    assert (by_id["E4"]["numerator"], by_id["E4"]["denominator"]) == (14, 15)
    # The other four criteria have no receipt on this surface — a fabricated
    # zero would read as a measurement.
    assert all(r["numerator"] is None and r["denominator"] is None
               for cid, r in by_id.items() if cid != "E4")


def test_a_completed_E4_with_the_four_denominator_reds_the_gate():
    """REGRESSION (#9089 review, P2): the gate must refuse E4 on the table the
    PROBE produces, not only on a hand-written GREEN row.

    V10 required `verdict in (GREEN, RED)`, and every row of a completed run is
    `BLOCKED` (E4's evidence artifact belongs to #9077) — so the rule was
    unreachable on the shipped producer's own output. Non-vacuity: measured
    before the fix, this record returned rc=0 "structurally sound" with
    `denominator_is_4: true` sitting unread in the same log.
    """
    four = probe.e4_receipt({"s4_merge": {"s2_items": 4, "kept_from_s2": 4}})
    assert "V10" in _codes(_completed_record(four))
    # A legitimately larger merge is not the defect.
    ok = probe.e4_receipt({"s4_merge": {"s2_items": 15, "kept_from_s2": 14}})
    assert "V10" not in _codes(_completed_record(ok))


def test_a_row_and_its_e4_receipt_that_disagree_is_a_finding():
    """E4 is decided by ONE number: the row and the run's receipt are two
    copies of it, so a hand-edit of either must not pick the verdict."""
    receipt = probe.e4_receipt({"s4_merge": {"s2_items": 15,
                                           "kept_from_s2": 14}})
    rec = _completed_record(receipt)
    e4 = next(r for r in rec["rows"] if r["criterion"] == "E4")
    e4["denominator"] = 50          # the row edited away from the receipt
    assert "V10" in _codes(rec)


def test_a_measured_E4_with_an_empty_denominator_is_a_finding():
    """REGRESSION (#9089 review): V5's "an empty denominator measures
    nothing" rule lives in its GREEN arm, and E4 is never GREEN on this surface
    (`completed_rows` writes BLOCKED for every row while #9116 holds) — so 0/0
    was the one vacuous measurement the gate called sound.

    A run whose `s4_merge` is absent supplies no `s2_items`, and the receipt
    computes the denominator from it, so this shape is what the PROBE emits for
    a completed run with no merge step — not a hand-written table.

    Non-vacuity: measured on the pre-fix tool, `_codes()` came back empty for
    both shapes below and the tally printed "denominators agree".
    """
    empty = probe.e4_receipt({"s4_merge": {}})
    assert empty["denominator"] == 0, empty
    assert "V10" in _codes(_completed_record(empty))
    # And explicitly zero, the shape a fabricated row would carry.
    receipt = probe.e4_receipt({"s4_merge": {"s2_items": 15,
                                           "kept_from_s2": 14}})
    rec = _completed_record(receipt)
    e4 = next(r for r in rec["rows"] if r["criterion"] == "E4")
    e4["denominator"] = 0
    rec["run"]["e4_receipt"]["denominator"] = 0
    assert "V10" in _codes(rec)


def test_the_e3_census_instrument_is_not_shipped_unwired():
    """E3's census is #5199's to land WITH its graph reader.

    A census function the shipped path never calls reads as coverage of the run
    while measuring nothing, and a reader written blind (a Cypher filter on an
    anchor property `#5199` says does not exist yet on `:Object`/`:Event`)
    would return zero rows and read as a working instrument reporting `(0, 0)`.
    So the probe carries no census; this pins that it does not come back
    without the reader that calls it.
    """
    assert not hasattr(probe, "e3_census_from_rows")


def test_a_post_g0_refusal_does_not_blame_the_preregistration():
    """REGRESSION (#9089 review, cycle 2): `refused_rows` named `#9075` for
    E1/E2 even on a `prereg_ok=True` refusal — a table that records
    `prereg.status: OK` and, in the same breath, sends the next lane to the
    pre-registration issue it just read. The G6 half of this was fixed; this is
    the half on the REACHABLE path.
    """
    rows = probe.refused_rows("corpus missing", prereg_ok=True)
    by_id = {r["criterion"]: r for r in rows}
    assert by_id["E1"]["blocked_by"] == probe.ALSO_BLOCKED_BY["E1"]
    assert by_id["E2"]["blocked_by"] == probe.ALSO_BLOCKED_BY["E2"]
    assert by_id["E1"]["verdict"] != "UNPREREGISTERED"
    # The G0 refusal still says the prereg is the missing thing.
    g0 = {r["criterion"]: r for r in probe.refused_rows("no prereg",
                                                        prereg_ok=False)}
    assert g0["E1"]["verdict"] == "UNPREREGISTERED"
    assert g0["E1"]["blocked_by"] == probe.OWNERS["E1"]


def test_a_pre_g0_refusal_claims_nothing_about_the_preregistration(tmp_path):
    """A gate that stopped at G-1 never looked at the pre-registration.

    It must not write `prereg.status: ABSENT` (a claim about a check nobody ran)
    nor `UNPREREGISTERED` on E1/E2 (a claim that the prereg is what is
    missing). Measured on `--head not-a-sha`: the pre-fix table asserted both.
    """
    corpus = tmp_path / "corpus.json"
    corpus.write_text(json.dumps([{"role": "user", "content": "hello"}]))
    out = tmp_path / "g-1.log"
    code = probe.main(["--prereg", HEAD, "--corpus", str(corpus),
                       "--out", str(out), "--head", "not-a-sha"])
    assert code == 2, code
    record = cvc.extract_block(out.read_text())
    assert record["prereg"]["status"] == "UNREAD", record["prereg"]
    assert {r["verdict"] for r in record["rows"]} == {"BLOCKED"}
    assert "UNPREREGISTERED" not in {r["verdict"] for r in record["rows"]}
    # and the refusal table is still clean for the gate that reads it
    assert "V3" not in _codes(record), _codes(record)


def test_refused_rows_are_never_green_and_always_name_a_bug():
    rows = probe.refused_rows("no pre-registration", prereg_ok=False)
    assert [r["criterion"] for r in rows] == list(cvc.CRITERIA)
    assert {r["verdict"] for r in rows} == {"UNPREREGISTERED", "BLOCKED"}
    assert all(r["blocked_by"].startswith("#") for r in rows)
    assert all(r["evidence_kind"] == "refusal" for r in rows)


def test_after_the_preregistration_lands_the_rows_are_blocked_not_unpreregistered():
    """Distinct causes stay distinct: #9075 fixed does not fix E3/E4/E5."""
    rows = probe.refused_rows("no backend", prereg_ok=True)
    assert {r["verdict"] for r in rows} == {"BLOCKED"}


# ── the refusal chain, end to end ────────────────────────────────────────

def test_run_refuses_without_a_preregistration_and_emits_a_clean_table(tmp_path):
    """G0 refuses at HEAD: no commit carries the pre-registration artifact.

    This is the SHIPPED outcome (README: 5/5 rows not green). The assertion is
    not "it fails" — it is "it fails AND the table it leaves behind says what the
    checker needs to read": a refusal that produced an unparseable log would let
    the next lane mistake silence for a verdict.

    ⛔ THE CITATION IS THE P1 (#9089 review): every row used to carry a hard-coded
    ``EVIDENCE_DIR/capstone.log`` whatever ``--out`` said, so a run written to
    ``capstone-<sha>.log`` produced a table whose rows pointed at a DIFFERENT file
    that existed for unrelated reasons — the citation proved nothing. The rows now
    cite the artifact this run actually wrote, and here that artifact is OUTSIDE
    the repo (``tmp_path``), so the gate's V4 refuses the citation with the honest
    reason. That is the correct verdict, not a regression: an artifact the repo
    does not carry cannot be reviewed later. V4 is the ONLY finding — the table is
    otherwise sound — and ``--require-green`` still answers "not closeable".
    """
    corpus = tmp_path / "corpus.json"
    corpus.write_text(json.dumps([{"role": "user", "content": "hello"}]))
    out = tmp_path / "capstone.log"
    code = probe.main(["--prereg", HEAD, "--corpus", str(corpus),
                       "--out", str(out)])
    assert code == 2, code
    record = cvc.extract_block(out.read_text())
    assert record["run"]["status"] == "REFUSED"
    assert record["run"]["steps_observed"] == []
    # the P1: the rows cite THIS run's artifact
    assert {row["evidence"] for row in record["rows"]} == {str(out)}
    findings = cvc.check(record, repo=_REPO, require_green=False)
    codes = sorted({code for code, _w, _m in findings.items})
    assert codes == ["V4"], findings.render()
    assert "V9" in _codes(record, require_green=True)


def test_a_row_cites_the_output_path_it_was_actually_written_to(tmp_path):
    """P1 pin on the PURE half: no path is hard-coded anywhere in the rows.

    ``evidence_path`` is the one place the citation is decided. Repo-relative
    stays repo-relative (so the gate can resolve it), and the no-``--out`` case
    falls back to the acceptance command's own ``tee`` target — the single case
    where that path IS the artifact.
    """
    import os

    assert probe.evidence_path(None) == str(probe.EVIDENCE_DIR / "capstone.log")
    relative = probe.EVIDENCE_DIR / "capstone-measured-test.log"
    assert probe.evidence_path(relative) == str(relative)
    rows = probe.refused_rows("x", prereg_ok=True, evidence=str(relative))
    assert {row["evidence"] for row in rows} == {str(relative)}
    completed = probe.completed_rows(
        head=HEAD, corpus_sha="c" * 64,
        receipt={"numerator": 1, "denominator": 15, "denominator_is_4": False},
        evidence=str(relative))
    assert {row["evidence"] for row in completed} == {str(relative)}
    # and the default (no --out) is the shipped path, which is what the
    # acceptance command's `| tee` writes
    default_rows = probe.refused_rows("x", prereg_ok=True)
    assert {row["evidence"] for row in default_rows} == {
        os.path.join(str(probe.EVIDENCE_DIR), "capstone.log")}


def _frozen_prereg(**over) -> dict:
    record = {"schema": probe.PREREG_SCHEMA, "written_before_any_run": True}
    record.update(over)
    return record


def _read_prereg_ok(monkeypatch, record: dict | None = None) -> None:
    """G0 PASSES, so the run reaches G1+ — the half no test used to reach."""
    fixed = record if record is not None else _frozen_prereg()
    # The reader takes the commit the rows are STAMPED with (``head``), not the
    # worktree's: G0's ancestry test resolves against what was measured.
    monkeypatch.setattr(probe, "read_preregistration",
                        lambda _sha, _artifact, _head=None: (fixed, ""))


def test_post_g0_refusals_record_the_preregistration_as_read(tmp_path, monkeypatch):
    """A G1–G5 refusal must not write `prereg.status: "ABSENT"`.

    Only the G0 refusal means "#9075 is open". Every later gate reached the run
    BECAUSE the frozen pre-registration was read, so the log has to say so —
    otherwise a G2/G5 refusal tells the next lane the thresholds are still
    missing and the table it leaves behind is wrong about the one dependency
    the whole chain hangs on.
    """
    _read_prereg_ok(monkeypatch)
    out = tmp_path / "missing-corpus.log"
    code = probe.main(["--prereg", HEAD,
                       "--corpus", str(tmp_path / "absent.json"),
                       "--out", str(out)])
    assert code == 2, code
    record = cvc.extract_block(out.read_text())
    assert record["run"]["status"] == "REFUSED"
    assert record["prereg"]["status"] == "OK", record["prereg"]
    assert record["prereg"]["sha"] == HEAD


def test_a_g2_refusal_carries_the_corpus_it_read_and_the_preregistration(
        tmp_path, monkeypatch):
    """The corpus sha/turns are COMPUTED before G2, so the refusal carries them.

    A refusal that drops a sha it already computed leaves the log saying "no
    corpus" about a corpus whose bytes it hashed a line earlier.
    """
    _read_prereg_ok(monkeypatch)
    monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
    monkeypatch.delenv("TORTOISE_API_URL", raising=False)
    corpus = tmp_path / "corpus.json"
    corpus.write_text(json.dumps([{"role": "user", "content": "hello"}]))
    # G1 now fails CLOSED without a frozen corpus (#9080 review), so the record
    # must freeze the one this test feeds — otherwise the refusal happens one
    # gate earlier and this assertion would be reading the wrong gate's log.
    _read_prereg_ok(monkeypatch, _frozen_prereg(
        corpus={"sha256": probe.corpus_sha256(corpus), "items": 1}))
    out = tmp_path / "g2.log"
    code = probe.main(["--prereg", HEAD, "--corpus", str(corpus),
                       "--out", str(out)])
    assert code == 3, code
    record = cvc.extract_block(out.read_text())
    assert record["run"]["gate_failed"] == 3
    assert record["prereg"]["status"] == "OK"
    assert record["corpus"]["sha256"] == probe.corpus_sha256(corpus)
    assert record["corpus"]["turns"] == 1


def test_a_g1_sha_mismatch_refusal_carries_the_computed_corpus_sha(
        tmp_path, monkeypatch):
    """The sha-mismatch refusal is ABOUT a sha — it must record the one it read."""
    _read_prereg_ok(monkeypatch, _frozen_prereg(
        corpus={"path": "corpus.json", "sha256": "f" * 64, "items": 1}))
    corpus = tmp_path / "corpus.json"
    corpus.write_text(json.dumps([{"role": "user", "content": "hello"}]))
    out = tmp_path / "g1.log"
    code = probe.main(["--prereg", HEAD, "--corpus", str(corpus),
                       "--out", str(out)])
    assert code == 2, code
    record = cvc.extract_block(out.read_text())
    assert "sha256" in record["run"]["reason"]
    assert record["prereg"]["status"] == "OK"
    assert record["corpus"]["sha256"] == probe.corpus_sha256(corpus), (
        "the refusal discarded a sha it had already computed")


def test_root_is_the_repo_root():
    """`parents[3]` is `<repo>/docs`; every ROOT-joined path would be wrong."""
    assert probe.ROOT == _REPO, probe.ROOT


def test_the_readme_does_not_describe_the_retired_extraction_lookup():
    """The bundle must name the LIVE call path, not a construction it deleted.

    The README said `captured.get("extraction") or captured` hands
    `observe_steps` the receipt. That lookup was removed under review F1 (it is
    a DEAD lookup — `capture_session` returns no `extraction` key — and its
    fallback hid the shape mismatch), so the shipped probe binds
    `result = captured`. A bundle whose job is to be exact about what was and
    was not observed cannot present a retired expression as the live one.

    Non-vacuity: on the pre-fix README the first assertion reds (the dead
    expression was there) and the second reds too (`result = captured` was
    nowhere in it).
    """
    readme = _README.read_text()
    assert 'captured.get("extraction")' not in readme, (
        "the README names a lookup the probe deleted")
    assert "result = captured" in readme, (
        "the README must name the binding the probe actually uses")


def _cites_a_call(text: str, name: str) -> bool:
    """Does `text` CALL `name`? A call, at a name boundary — not a mention.

    ⛔ THE BOUNDARY IS THE WHOLE POINT (#14794 mutation pass, MEASURED). A bare
    `name + "("` substring is satisfied by a SIBLING function whose name ENDS
    with the cited one: `_collect_classify_items(embed_list)` contains
    `classify_items(`, so the README's `classify_items` row stayed GREEN when
    the cite was moved onto it — the exact counterexample the widening above
    was written for. A call therefore has to start where a name starts:
    `(?<![\w])` refuses a preceding WORD character — which is what
    `_collect_classify_items(` has — while still admitting an ATTRIBUTE call
    (`kind_classifier.classify_items(items)`), because the dot is a real call
    form this bundle cites and refusing it would be the false-block twin.
    """
    return re.search(r"(?<![\w])" + re.escape(name) + r"\(", text) is not None


def test_the_readmes_line_citations_resolve_to_the_symbols_they_name():
    """A cite that says it was re-derived at the head must BE the head's line.

    #9089 review finding 2: the README printed
    `` `sdk._extract_session_v2` (`sdk.py:10341`; called at `:9358`) `` in the
    same paragraph that claimed the numbers were "re-derived at the head" — the
    def is at 10422 and the call site at 9439 at this head, so BOTH were 22
    lines stale (they named a comment inside the function and an unrelated
    line), carried from an earlier revision and repeated in the PR body. The
    prose cannot be the only thing keeping a cite true; it is mechanical, so it
    is pinned. `main` moved `sdk.py` under the cites again while this branch
    was open, which is exactly the drift this test exists to catch.

    Non-vacuity: at the pre-fix head `sdk.py:10341` is a comment line inside
    `_extract_session_v2`, so the `startswith("def …")` assertion reds, and
    `:9358` carries no call to it, so the call-site assertion reds too.
    """
    readme = _README.read_text()
    sources = {
        "sdk": (_REPO / "tortoise/sdk.py").read_text().splitlines(),
        "extractor_v2": (_REPO / "tortoise/extractor_v2.py").read_text().splitlines(),
    }

    # (a) The entry-point cites: the def, the CALL site and the one-pass body.
    sdk_cites = re.search(r"`sdk\.py:(\d+)`; called at `:(\d+)`", readme)
    assert sdk_cites, "the sdk.py cite paragraph moved; re-derive it, do not drop the pin"
    def_line, call_line = (int(n) for n in sdk_cites.groups())
    assert sources["sdk"][def_line - 1].lstrip().startswith("def _extract_session_v2("), (
        f"README cites the _extract_session_v2 def at sdk.py:{def_line}, which is "
        f"{sources['sdk'][def_line - 1].strip()!r} — the line moved and the cite did "
        f"not: `def _extract_session_v2(` "
        f"{_locate_hint(sources['sdk'], 'def _extract_session_v2(', 'def', def_line)}")
    assert "self._extract_session_v2(" in sources["sdk"][call_line - 1], (
        f"README cites the call at sdk.py:{call_line}, which is "
        f"{sources['sdk'][call_line - 1].strip()!r} — the line moved and the cite did "
        f"not: `self._extract_session_v2(` "
        f"{_locate_hint(sources['sdk'], 'self._extract_session_v2(', 'line', call_line)}")
    # Anchored on the entry-point SENTENCE, not on the first backticked
    # `extractor_v2.py:NNNN` anywhere in a 40 KB document: the bundle cites
    # dozens of lines in that file (the flag reads, the gates, the surfaces),
    # so "the first one" is whichever paragraph happens to come first — it
    # pinned nothing about the entry point and red-ed the moment a cite was
    # added above it.
    entry = re.search(
        r"`extractor_v2\.extract_session_v2` \(`extractor_v2\.py:(\d+)`\)",
        readme)
    assert entry, "the extractor_v2 entry-point cite is gone"
    entry_line = int(entry.group(1))
    assert sources["extractor_v2"][entry_line - 1].lstrip().startswith(
        "def extract_session_v2("), (
    f"README cites extract_session_v2 at extractor_v2.py:{entry_line}, which is "
    f"{sources['extractor_v2'][entry_line - 1].strip()!r}")

    # (b) The eight-row step table: `` `symbol` `:NNNN` `` into the same file.
    #
    # #10833 review (P1): the population is EXACT, not a floor. It read
    # `>= 8`, so the loop below could pass while a re-chunk of the table hid a
    # row from the regex — the same shape rule (c) already refuses on the
    # probe (`== 9`), applied to the document that went stale in this PR: the
    # fold's own `+33` moved every one of these eight numbers and this
    # assertion was the thing that should have said so. A row added or removed
    # on purpose updates this number deliberately; a row that stops matching
    # reds instead of quietly shrinking the sweep.
    pairs = re.findall(r"`([A-Za-z_][\w.]*)`\s*`:(\d+)`", readme)
    assert len(pairs) == 8, (
        f"the step table is eight rows (one per step; S6 COMMIT prints no "
        f"number) — {len(pairs)} cites matched, so a row was added, removed or "
        f"reformatted and the sweep below is not reading it: {pairs}")
    for symbol, lineno in pairs:
        text = sources["extractor_v2"][int(lineno) - 1]
        # ⛔ THE CALL FORM, NOT A SUBSTRING (#14794 review, P2, MEASURED). This
        # read `name in text`, which the SIBLING `_collect_classify_items` line
        # satisfies for `classify_items` — so a re-derivation that moved the
        # cite one line up onto `items = _collect_classify_items(embed_list)`
        # passed here while naming a DIFFERENT function than the row claims.
        # The table's column is "call site", so the citation is a call, and the
        # test for a call is `name(`.
        # ⛔ `name(` ALONE IS NOT ENOUGH, and the sentence above is why: the
        # counterexample it names (`_collect_classify_items(`) CONTAINS
        # `classify_items(`, so a bare substring still passed the first cut of
        # this widening (measured in the mutation pass: the README cite moved to
        # `:15690` stayed GREEN under it). The call must start at a NAME
        # BOUNDARY — not preceded by a WORD CHARACTER, which is the `_` in
        # `_collect_classify_items(`; a preceding DOT is deliberately ADMITTED,
        # because `kind_classifier.classify_items(items)` is a real call form
        # this bundle cites and refusing it would be the false-block twin. That
        # boundary lives in `_cites_a_call()` above, and the mutation that
        # reddens this assertion is that same one-line README edit.
        assert _cites_a_call(text, symbol.split(".")[-1]), (
            f"README cites `{symbol}` at extractor_v2.py:{lineno}, which reads "
            f"{text.strip()!r} — the line moved and the cite did not: "
            f"`{symbol.split('.')[-1]}` "
            f"{_locate_hint(sources['extractor_v2'], symbol.split('.')[-1], 'line', int(lineno))}")
    # (c) The probe's nine bare step cites (#10211). They name a SYMBOL and a
    # bare `:NNNN` with no filename, so rule (b) cannot see them (it reads the
    # README) and the bundle's own sweep cannot either (`_BUNDLE_CITE` requires
    # `file.py:line`). Nothing watched them: `#10243` moved `extractor_v2.py` by
    # +88 and every cite went stale while both pin files stayed green. Same rule
    # as (b), applied to the file that carries them.
    #
    # #10214 review (blocking): this sweep accepted the cite if EITHER symbol of
    # a `a`/`b` PAIR appeared on the line (`any`), so the S2.3 pair
    # (`classify_items`/`_apply_classify_kinds` at `:8700`) passed here on
    # `classify_items` alone while `_apply_classify_kinds` sat on `:8701`. A pair
    # cite claims BOTH symbols are on that line, so the test for it is `all` —
    # and the probe now carries one cite per symbol anyway, which is the shape
    # the README's step table already had. Non-vacuity: restoring the pair at
    # `:8700` reds both this rule (all → False on `_apply_classify_kinds`) and
    # the population assert below (8 vs 9).
    probe = re.sub(r"`{2}", "`", PROBE.read_text())
    step_pairs = re.findall(
        r"`([A-Za-z_][\w.]*)`(?:\s*/\s*`([A-Za-z_][\w.]*)`)?"
        r"\s*\((?:S[\d.]+(?:\+S\d+)?|the gap filler),[^`]*`:(\d+)`",
        probe)
    assert len(step_pairs) >= 9, (
        f"the probe's step list is gone or was reformatted: {step_pairs}")
    for first, second, lineno in step_pairs:
        text = sources["extractor_v2"][int(lineno) - 1]
        named = [s.split(".")[-1] for s in (first, second) if s]
        # ⛔ Same call-form rule as (b), for the same measured reason: a bare
        # substring is satisfied by a DIFFERENT function whose name contains
        # the cited one (`_collect_classify_items` for `classify_items`, which
        # is exactly what the re-derivation landed on) — which is why (b) needs
        # the NAME BOUNDARY this delegates to and not a plain `name(`.
        assert all(_cites_a_call(text, sym) for sym in named), (
            f"the probe cites `{first}`"
            + (f" / `{second}`" if second else "")
            + f" at extractor_v2.py:{lineno}, which reads {text.strip()!r} — "
            "the line moved and the cite did not: "
            + "; ".join(f"`{sym}` {_locate_hint(sources['extractor_v2'], sym, 'line', int(lineno))}"
                        for sym in named))
    # (d) The probe's ENTRY-POINT sentence, the same (def, call) pair rule (a)
    # pins in the README (#10021 review). Rule (c) covers only the probe's nine
    # bare STEP cites, so this sentence — the one that names the entry point a
    # reader reproduces from — was the ONLY cite in the bundle that nothing
    # re-checked. It rotted exactly as rule (a)'s README twin did: the
    # re-derivation moved the `def` half and left the `called at` half
    # untouched, so the probe and the README each stated a different, both-wrong
    # call site for one fact (the numbers are not repeated here — see the preamble
    # above), and both pin files stayed
    # green. Two documents stating one fact is a claim that can only be pinned
    # where each one states it. (The numbers are deliberately NOT quoted here:
    # this paragraph outlived two heads, and a quoted line number is the very
    # drift it describes — this paragraph's own earlier revision quoted both
    # halves, and the merge that brought `origin/main` in moved them.)
    #
    # Non-vacuity: at the pre-fix head the probe named the def and left the
    # call site at a line carrying NO call to `_extract_session_v2` — measured on
    # CI, not reasoned: `tests/test_7949_capstone_verdict_check.py::
    # test_the_probes_line_citations_resolve_too` was the dispatched red, with
    # `assert 'self._extract_session_v2(' in <that line>` failing. So the
    # call-site assertion reds on the stale cite. It is the assertion that was
    # already red in the README before this round; the pin now covers the second
    # site too.
    probe_entry = re.search(r"`sdk\.py:(\d+)`, called at `:(\d+)`", probe)
    assert probe_entry, (
        "the probe's entry-point cite moved or was reformatted; re-derive it, "
        "do not drop the pin")
    p_def, p_call = (int(n) for n in probe_entry.groups())
    assert sources["sdk"][p_def - 1].lstrip().startswith("def _extract_session_v2("), (
        f"the probe cites the _extract_session_v2 def at sdk.py:{p_def}, which "
        f"is {sources['sdk'][p_def - 1].strip()!r} — the line moved and the "
        "cite did not: `def _extract_session_v2(` "
        f"{_locate_hint(sources['sdk'], 'def _extract_session_v2(', 'def', p_def)}")
    assert "self._extract_session_v2(" in sources["sdk"][p_call - 1], (
        f"the probe cites the call at sdk.py:{p_call}, which is "
        f"{sources['sdk'][p_call - 1].strip()!r} — the line moved and the cite did "
        f"not: `self._extract_session_v2(` "
        f"{_locate_hint(sources['sdk'], 'self._extract_session_v2(', 'line', p_call)}")


def test_the_readme_stamps_the_shipped_log_at_the_logs_own_head():
    """ONE head for the shipped measurement (#9089 review finding 3).

    The bundle printed a different sha for the same measurement in two places
    (`Measured at: 6ccc06a23` here, `Re-measured at 717355e67` in the re-read
    section and the probe's docstring), and the stamp itself named a commit
    that did not exist anywhere in this repo — so the Reproduce block could not
    regenerate the shipped log at its own stamp and no reader could check the
    claim. The re-read base is a statement-level re-read of the ISSUE BODY, not
    a second measurement head, and it is labelled that way now.

    Non-vacuity: the pre-fix README and probe docstring both carried
    `Re-measured at `717355e67``, so the second assertion reds there. The first
    would not (the two shas agreed) — the drift it catches is mechanical, and
    it reds the moment either the README or a re-run of the probe moves without
    the other.
    """
    readme = _README.read_text()
    log_head = re.search(r"^# head: ([0-9a-f]{40})$", LOG.read_text(),
                         re.MULTILINE)
    assert log_head, "the shipped log carries no `# head:` stamp"
    cited = re.search(r"\*\*Measured at:\*\* `([0-9a-f]{7,40})`", readme)
    assert cited, "the README carries no `Measured at` stamp"
    assert log_head.group(1).startswith(cited.group(1)), (
        f"the README stamps the bundle at {cited.group(1)}; the log it ships is "
        f"stamped {log_head.group(1)} — one measurement, one head")
    for name, text in (("README.md", readme),
                       ("probes/capstone_run.py", PROBE.read_text())):
        assert "Re-measured at" not in text, (
            f"{name} prints a SECOND head for the capstone measurement; the "
            "issue-body re-read is not the log's stamp")


def test_the_durations_row_quotes_the_test_count_it_weights():
    """The shard weight's provenance must describe the file that SHIPS.

    #9080 review: the `durations` row carried `MEASURED … (40 tests): 2.26s`
    for a file that had grown to 51 — a measurement of a smaller file used as
    the input to shard packing, and a body sentence that could not be
    reproduced (`pytest` cannot report `40 passed` for 51 tests). The count is
    mechanical, so it is pinned here: change the file's test count and the
    comment must move with it.

    Non-vacuity: at the pre-fix head the comment said 40 while the file held
    51, so this reds.
    """
    manifest = (_REPO / "config" / "ci-surfaces.yml").read_text()
    row = next((ln for ln in manifest.splitlines()
                if ln.strip().startswith(
                    "test_7949_capstone_verdict_check.py:")), None)
    assert row is not None, "the durations row is the weight this test guards"
    # The COMMENT-ONLY tail, exactly as the refresher reads it (`tools/ci_timing.py`
    # matches `^[ \t]*#\s*unmeasured\b` against the tail it CLEARS on refresh).
    # ⛔ Slicing from the first `:` instead (`row.split(':', 1)[1]`) starts at the
    # WEIGHT — ` 2.0  # unmeasured …` — so the marker could never match and the
    # tolerance below was unreachable: measured, the first post-merge sweep CLEARS
    # the tail, leaves `test_…py: 4.2`, and this test then redded `main` — the
    # exact false red the tolerance exists to prevent.
    tail = row.split("#", 1)[1] if "#" in row else ""
    unmeasured = bool(re.match(r"[ \t]*unmeasured\b", tail))
    # A sweep CUTS the file on its first measurement, so on that pass the whole
    # note is cleared away and the row is left as a bare `key: value` (measured:
    # `tools/ci_timing.py::render_refreshed_manifest` blanks the tail when it
    # LEADS with `# unmeasured`). A bare row and a still-unmeasured row are both
    # the refresher's state — the count is required only of a row that carries a
    # note this repo wrote and the sweep has not yet taken over.
    refreshed_or_unmeasured = unmeasured or not tail.strip()
    quoted = re.search(r"(\d+)\s+tests", row)
    if quoted is None:
        assert refreshed_or_unmeasured, (
            "a hand-written durations note must quote the measured test count, "
            f"or LEAD with `# unmeasured` (the refresher owns that tail): {row}")
        return
    shipped = len(re.findall(r"^def test_",
                             (Path(__file__)).read_text(), re.MULTILINE))
    assert int(quoted.group(1)) == shipped, (
        f"the durations row quotes {quoted.group(1)} tests; the file ships "
        f"{shipped} — re-measure and move the count and the weight together")


def test_the_manifest_names_only_arms_the_file_is_registered_in():
    """A comment that points at a row that does not exist sends a lane nowhere.

    #9080 review: the `core` block told the reader to "see the `eval` arm" —
    there is no `eval` arm for this file (it is in `core`, `tier1` and
    `durations` only), and the docs-only reason lives in the `tier1` arm. The
    manifest's comments ARE the rationale of record, so a dangling
    cross-reference is a defect in the artifact, not a typo.

    Non-vacuity: the `eval` reference was live at the pre-fix head, so this
    reds on it.
    """
    lines = (_REPO / "config" / "ci-surfaces.yml").read_text().splitlines()
    entries = [i for i, ln in enumerate(lines)
               if ln.strip() == "- test_7949_capstone_verdict_check.py"]
    assert entries, "the file must be registered in at least one surface arm"
    blocks: list[list[str]] = []
    for i in entries:
        block = [lines[i]]
        j = i - 1
        while j >= 0 and lines[j].lstrip().startswith("#"):
            block.append(lines[j])
            j -= 1
        blocks.append(block)
    dangling = [ln for block in blocks for ln in block if "`eval`" in ln]
    assert not dangling, (
        "the manifest cites an `eval` arm that does not exist for this file: "
        + repr(dangling[:2]))
    # and the durations row (the third home) must name a real one too
    dur = [ln for ln in lines
           if ln.strip().startswith("test_7949_capstone_verdict_check.py:")]
    assert len(dur) == 1, dur
    assert "`eval`" not in dur[0], dur[0]
    assert "`core`/`tier1`" in dur[0] or "tier1" in dur[0], dur[0]


def test_the_readme_names_the_run_s_own_blocker_not_only_the_rows(tmp_path):
    """#9080 review F1: the bundle named the ROWS' blockers and not the RUN's.

    The Reproduce block used to tell the next lane the real run needs exactly
    three things — `#9075`, a provider key, a searchable backend. At this head
    that is false and the fix commit says so: `capture_session`'s receipt
    carries no step surface, so `observe_steps` cannot witness
    S2.2/S2.3/S3/S6 and the run refuses at G5 for EVERY input once G0 lands
    (`#9116`). A bundle whose job is to stop a lane reading a claim as a
    measurement must not send that lane into a REFUSED table with the wrong
    cause in hand, and the gap is only visible in a commit message otherwise.

    Non-vacuity: this reds on the pre-fix README — `#9116` appeared nowhere in
    it (the four unwitnessable steps were named only in the fix commit), so
    `"#9116" in readme` was False and the Reproduce block asserted no
    precondition beyond `#9075`.
    """
    readme = _README.read_text()
    assert "#9116" in readme, (
        "the bundle must name the run's own blocker: S2.2/S2.3/S3/S6 are not "
        "observable on capture_session's receipt, so G5 refuses for every input")
    # the Reproduce block specifically — a mention in prose elsewhere would not
    # stop the operator following the copy-paste command into a refused run.
    reproduce = readme.split("## Reproduce", 1)
    assert len(reproduce) == 2, "the Reproduce section is what an operator copies"
    assert "#9116" in reproduce[1], (
        "the Reproduce command's own comment must carry the #9116 precondition")
    # and the step names, so the reader can see WHICH witnesses are missing
    for step in ("S2.2", "S2.3", "S3", "S6"):
        assert step in readme, step


def test_the_parser_declares_no_flag_the_run_ignores(tmp_path):
    """A documented flag the run never reads is a claim with no mechanism.

    `--e1e2-evidence` / `--e5-evidence` were accepted and ignored, while the
    README told the operator to pass them as the way E1/E2/E5 get their
    evidence. The artifacts' formats are owned by `#9076` / `#7947`, so the
    flags land with them — this pins that no dead flag (nor a README line
    telling an operator to use one) comes back first.

    `--head` is the counter-example that must NOT be dropped: it IS read, it is
    validated before it can reach a shipped log (see the `--head` tests below),
    and the README documents the single case it exists for.
    """
    parser = probe.build_parser()
    help_text = parser.format_help()
    readme = _README.read_text()
    assert "--e1e2-evidence" not in help_text
    assert "--e5-evidence" not in help_text
    assert "--e1e2-evidence" not in readme
    assert "--e5-evidence" not in readme
    import pytest
    with pytest.raises(SystemExit):
        parser.parse_args(["--prereg", HEAD, "--corpus", str(tmp_path),
                           "--e1e2-evidence", "x.json"])


def test_a_free_text_head_override_is_refused_before_it_is_stamped(tmp_path):
    """`--head` stamps EVERY row and V5 resolves the prereg against it.

    The pre-fix run stamped whatever string it was given: `head = args.head or
    rev-parse HEAD`, with no format check and no `git cat-file` resolution. That
    makes the provenance chain rest on free text — the log's `head`, every
    row's `sha`, and the ancestry rule that decides whether the evidence
    predates the thresholds it claims to validate. Refused BEFORE G0, because
    no pre-registration can make an unusable measured commit meaningful.

    Non-vacuity: on the pre-fix probe this returns the G0 refusal (code 2, the
    artifact is absent at HEAD) and writes `# head: not-a-sha` — the assertions
    on the reason and on the emitted head both red against it.
    """
    corpus = tmp_path / "corpus.json"
    corpus.write_text(json.dumps([{"role": "user", "content": "hello"}]))
    out = tmp_path / "bad-head.log"
    code = probe.main(["--prereg", HEAD, "--corpus", str(corpus),
                       "--out", str(out), "--head", "not-a-sha"])
    assert code == 2, code
    record = cvc.extract_block(out.read_text())
    assert "--head" in record["run"]["reason"], record["run"]["reason"]
    assert "not a commit sha" in record["run"]["reason"]
    assert record["head"] != "not-a-sha", (
        "an unvalidated override reached the shipped record")
    # The refusal IS a fact measured at THIS checkout, so it carries the
    # worktree's HEAD — not the string "unknown". A refusal table is piped over
    # the committed evidence file by the acceptance command (`| tee`), so a
    # stamp `git cat-file` cannot resolve would replace the shipped log with a
    # table this repo's own gate (V3) reds.
    assert record["head"] == HEAD, record["head"]
    assert {row["sha"] for row in record["rows"]} == {HEAD}
    # ⛔ V4 IS EXPECTED HERE, and only here (#9089 review P1). Every row now cites
    # the artifact THIS run wrote, and `--out` is a tmp path outside the repo — so
    # the gate refuses the citation with the honest reason (an artifact the repo
    # does not carry cannot be reviewed later). The provenance rules this test
    # guards are V3 (sha SHAPE) and V6 (a named blocker): those must stay clean.
    assert {row["evidence"] for row in record["rows"]} == {str(out)}
    codes = _codes(record)
    assert not [c for c in codes if c in ("V3", "V6")], codes


def test_a_head_that_does_not_resolve_is_refused(tmp_path):
    """A well-FORMED sha that resolves to nothing is still not a measurement.

    `--head 000...0` passes a format check and fails `git cat-file`; accepting
    it would write a sha into the evidence file that no commit in this repo
    carries, which V5's ancestry test can then only ever refuse for the wrong
    reason. Non-vacuity: the pre-fix probe stamped it verbatim.
    """
    corpus = tmp_path / "corpus.json"
    corpus.write_text(json.dumps([{"role": "user", "content": "hello"}]))
    out = tmp_path / "unresolved-head.log"
    code = probe.main(["--prereg", HEAD, "--corpus", str(corpus),
                       "--out", str(out), "--head", "0" * 40])
    assert code == 2, code
    record = cvc.extract_block(out.read_text())
    assert "does not resolve" in record["run"]["reason"]
    assert record["head"] == HEAD, record["head"]
    assert "V3" not in _codes(record), _codes(record)


def test_a_head_override_naming_a_different_tree_is_refused(tmp_path, monkeypatch):
    """#9089 review P2: the override must name the TREE this process executed.

    `--head` checked that the string was a sha and that it RESOLVED — not that the
    code that ran is that revision. Measured on the pre-fix probe: `--head HEAD~5`
    from an unmodified checkout stamped every row `HEAD~5` while executing `HEAD`,
    so the evidence bundle recorded "measured at X" for code that never ran at X
    (and V5 then resolves the pre-registration's ancestry against that false
    stamp). The honest test is the tree: a tag, or the same tree checked out
    elsewhere, has the same `^{tree}` and stays legitimate; a different tree is a
    different program.

    Non-vacuity: the pre-fix `resolve_head` returns the override unchanged for BOTH
    commits below, so the first assertion reds (no error is produced).
    """
    repo = tmp_path / "tree_repo"
    repo.mkdir()

    def git(*args: str) -> str:
        return subprocess.run(["git", "-C", str(repo), *args], check=True,
                              capture_output=True, text=True).stdout.strip()

    git("init", "-q")
    git("config", "user.email", "r@example.com")
    git("config", "user.name", "R")
    (repo / "code.txt").write_text("v1\n")
    git("add", "-A")
    git("commit", "-q", "-m", "one")
    old = git("rev-parse", "HEAD")
    (repo / "code.txt").write_text("v2\n")
    git("commit", "-q", "-am", "two")
    same_tree = git("rev-parse", "HEAD")
    git("commit", "-q", "--allow-empty", "-m", "three")
    monkeypatch.setattr(probe, "ROOT", repo)

    head, err = probe.resolve_head(old)
    assert err and "DIFFERENT tree" in err, (head, err)
    assert head == git("rev-parse", "HEAD"), head

    # the same TREE at a different commit is the documented legitimate case
    head, err = probe.resolve_head(same_tree)
    assert err == "" and head == same_tree, (head, err)


def test_a_checkout_with_no_resolvable_head_is_refused(tmp_path, monkeypatch):
    """#9089 review P2: an unborn HEAD has no commit to stamp, and `HEAD` is not one.

    `git rev-parse HEAD` in a fresh `git init` prints the literal string `HEAD`
    and exits 128, so `.stdout.strip() or "unknown"` yielded `HEAD` — and
    `emit_log` then stamped the table's `head` and EVERY row's `sha` with it. The
    emitted table is red by this repo's own V3 rule, and the documented
    `| tee docs/evidence/7949-capstone/capstone.log` would replace the shipped
    evidence with an artifact the repo reds. The docstring promises the string
    `"unknown"` never reaches a stamp without an error; this pins it.
    """
    repo = tmp_path / "unborn"
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True,
                   capture_output=True)
    monkeypatch.setattr(probe, "ROOT", repo)
    head, err = probe.resolve_head(None)
    assert err, (head, err)
    assert head == "unknown", head
    assert not probe.HEAD_SHA_RE.match(head), head


def test_a_deeply_nested_verdict_block_is_a_usage_error(tmp_path):
    """#9089 review P2: `RecursionError` is not a `JSONDecodeError`, and it must not be a verdict.

    A block nested past the parser's limit used to escape `extract_block`'s ValueError
    contract entirely and surface as a traceback with exit 1 — the code this tool
    reserves for "the table has FINDINGS" — on a document that was never read. The
    arm that converts it is only half the fix if nothing pins it: delete it and the
    traceback comes back silently.
    """
    log = tmp_path / "deep.log"
    log.write_text(f"{cvc.BEGIN}\n" + "[" * 100000 + f"\n{cvc.END}\n")
    assert cvc.main([str(log)]) == 2


def test_a_resolvable_head_override_is_what_the_rows_are_stamped_with(tmp_path):
    """The legitimate use stays legitimate: a real commit IS the measured head.

    Without this control, the validation above could be satisfied by refusing
    every override, which would delete the only reason `--head` exists (a
    re-run against a tagged commit that is not the worktree's HEAD).
    """
    corpus = tmp_path / "corpus.json"
    corpus.write_text(json.dumps([{"role": "user", "content": "hello"}]))
    out = tmp_path / "good-head.log"
    resolved = _git("rev-parse", HEAD)
    assert probe.HEAD_SHA_RE.match(resolved), resolved
    code = probe.main(["--prereg", HEAD, "--corpus", str(corpus),
                       "--out", str(out), "--head", resolved])
    assert code == 2, code          # still G0: #9075 has not landed
    record = cvc.extract_block(out.read_text())
    assert record["head"] == resolved
    assert {row["sha"] for row in record["rows"]} == {resolved}
    assert "--head" not in record["run"]["reason"]


def test_the_readme_documents_the_head_override_it_exposes():
    """A flag that changes provenance must be legible in the artifact of record.

    `--head` was absent from the module docstring's `Run:` block and from the
    README's Reproduce block, so a reader could not tell whether a shipped
    log's `head` was the measured commit or an override (#9080 review).
    """
    readme = _README.read_text()
    assert "--head" in readme, "the Reproduce note must name the override"
    assert "--head" in probe.__doc__


def test_read_preregistration_refuses_an_unknown_sha():
    record, why = probe.read_preregistration(
        "0" * 40, Path("docs/evidence/7949-capstone/preregistration.json"))
    assert record is None
    assert "does not resolve" in why


def test_prereg_ancestry_is_resolved_against_the_measured_head(
        tmp_path, monkeypatch):
    """REGRESSION (#9089 review): G0 resolved ancestry against ``rev-parse
    HEAD``, never against the commit the rows are stamped with.

    With ``--head <older commit>`` the two differ, and the old form then
    accepted a pre-registration committed AFTER the measured commit — emitting
    a table whose every row is stamped with a pre-threshold commit, exactly the
    state V5's "evidence PREDATES the pre-registration" rule refuses.

    Non-vacuity: the pre-fix reader returns the record (G0 PASSES) for this
    pair; the assertion below reds on it.
    """
    repo, parent, _child = _ancestry_pair(tmp_path)
    (repo / "docs/evidence/7949-capstone/preregistration.json").write_text(
        json.dumps(_frozen_prereg()))
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "prereg"],
                   check=True)
    frozen = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"],
                            capture_output=True, text=True,
                            check=True).stdout.strip()
    # `_git` shells out against `ROOT`; monkeypatch restores it for the rest of
    # the suite (a bare assignment here poisoned every later test's git calls).
    monkeypatch.setattr(probe, "ROOT", repo)
    record, why = probe.read_preregistration(
        frozen, Path("docs/evidence/7949-capstone/preregistration.json"),
        parent)
    assert record is None, ("a pre-registration committed AFTER the measured "
                            "head must not pass G0")
    assert "not an ancestor" in why, why


def test_read_preregistration_refuses_a_commit_without_the_artifact(
        tmp_path, monkeypatch):
    """The shipped log's state at its own stamp: the artifact was ABSENT (#9075).

    ⚠️ This arm used to point at THIS checkout's ``HEAD``, because that WAS the
    shipped state when it was written. `#9075` has since landed its record
    (`#9507`), so `HEAD` carries it and the old form now asserts the opposite of
    the tree — a false red. The refusal is pinned against a commit that
    genuinely lacks the artifact, which is the state it exists for; the LANDED
    record gets its own pin below (`…is_read_not_refused_for_its_claim_name`).

    Non-vacuity: the artifact is absent from that commit, so the pre-fix reader
    returns this same refusal — the arm pins the MESSAGE (the reason a lane
    reads) and the landing arm reds on the pre-fix key requirement.
    """
    repo, _parent, child = _ancestry_pair(tmp_path)
    # `_git` shells out against `ROOT`; monkeypatch restores it for the suite.
    monkeypatch.setattr(probe, "ROOT", repo)
    record, why = probe.read_preregistration(
        child, Path("docs/evidence/7949-capstone/preregistration.json"))
    assert record is None
    assert "does not carry" in why
    assert "#9075" in why


def test_the_landed_preregistration_is_read_not_refused_for_its_claim_name():
    """#9075 LANDED (#9507) — G0 must READ its record, not refuse its spelling.

    The landed record asserts ``written_before_any_scored_run`` **with its
    basis** (`PRE-REGISTRATION.md` check 3 requires exactly that, and refuses
    the unqualified ``written_before_any_run`` because it is false as soon as
    any log exists), while this probe demanded only the unqualified name. So the
    only legitimate pre-registration in the repo was refused at G0 and the
    instrument could never read one at all — an inert gate standing in front of
    the epic's closing rule.

    Non-vacuity: the pre-fix reader returns a refusal ("does not assert
    written_before_any_run") for this exact file at this head.
    """
    artifact = Path("docs/evidence/7949-capstone/preregistration.json")
    assert (_REPO / artifact).is_file(), (
        "the pre-registration is committed on `main` (#9507); if it is gone, "
        "the bundle's dependency claim changed and this pin must be re-derived")
    record, why = probe.read_preregistration(HEAD, artifact)
    assert record is not None, why
    assert record["schema"] == probe.PREREG_SCHEMA
    assert record["written_before_any_scored_run"] is True


def test_a_scored_run_claim_without_its_basis_is_refused(tmp_path, monkeypatch):
    """The landed claim form is only checkable against the reason it gives.

    ``written_before_any_scored_run: true`` with no basis is the bare boolean
    `PRE-REGISTRATION.md` check 3 rejects, so accepting the new spelling must not
    become a fail-open: the basis is part of the claim.

    Non-vacuity: the pre-fix reader refuses this record too, but for the WRONG
    reason (it never looks at the scored-run claim), and
    ``test_the_landed_preregistration_is_read_not_refused_for_its_claim_name``
    is what reds on the pre-fix code. This arm keeps the new arm honest.
    """
    for missing, fragment in ((None, "without stating its basis"),
                              ("   ", "without stating its basis")):
        payload = {"schema": probe.PREREG_SCHEMA,
                   "written_before_any_scored_run": True}
        if missing is not None:
            payload["written_before_any_scored_run_basis"] = missing
        repo, sha = _prereg_repo(tmp_path / ("none" if missing is None
                                            else "blank"), payload)
        monkeypatch.setattr(probe, "ROOT", repo)
        record, why = probe.read_preregistration(
            sha, Path("docs/evidence/7949-capstone/preregistration.json"))
        assert record is None, record
        assert fragment in why, why


def test_backend_must_be_searchable(monkeypatch):
    """G2 decides with `extractor_v2`'s gate, not a string heuristic.

    Non-vacuity, both directions (#9080 review, P1): on the pre-fix code
    ``backend_is_searchable("/tmp/graph.db")`` returned True — a file path is
    NOT a supported scheme, so `config.is_db_uri` rejects it and the SDK treats
    that store as EMBEDDED and skips S3, i.e. the gate accepted verbatim the
    lane it exists to exclude. And a hosted lane (``TORTOISE_API_URL``, no DB
    URI) was refused. Both are pinned below.
    """
    monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
    monkeypatch.delenv("TORTOISE_API_URL", raising=False)
    ok, why = probe.backend_is_searchable()
    assert not ok and ("unset" in why or "embedded" in why)

    # the fail-open the review found: a file path is the EMBEDDED store
    for not_a_backend in ("/tmp/graph.db", "~/.tortoise/tortoise.db",
                          "embedded://", "x://y", "none"):
        monkeypatch.setenv("TORTOISE_DB_URI", not_a_backend)
        ok, why = probe.backend_is_searchable()
        assert not ok, (not_a_backend, why)
        assert "embedded" in why, why

    monkeypatch.setenv("TORTOISE_DB_URI", "docker://:pw@localhost:6379/g")
    ok, why = probe.backend_is_searchable()
    assert ok, why
    monkeypatch.setenv("TORTOISE_DB_URI", "redis://localhost:6379/g")
    assert probe.backend_is_searchable()[0]

    # the false refusal the review found: the hosted lane IS searchable
    monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
    monkeypatch.setenv("TORTOISE_API_URL", "https://api.example.invalid")
    ok, why = probe.backend_is_searchable()
    assert ok, why


def test_a_missing_model_key_is_refused_not_measured_as_an_empty_extraction(monkeypatch):
    """G3 asks the adapter's question, not a hand-written key list.

    Non-vacuity (#9080 review): the pre-fix list accepted ``OPENAI_API_KEY`` /
    ``ANTHROPIC_API_KEY`` / ``TORTOISE_LLM_API_KEY`` — keys `_extract_session_v2`
    cannot consume (#1530), so such a host passed G3 and died at G4 blaming the
    entry point — and it refused a ``TORTOISE_SESSION_LLM_MOCK=1`` host, which
    would have run. Both directions are pinned.
    """
    for key in ("TORTOISE_LLM_API_KEY", "DEEPSEEK_API_KEY", "OPENAI_API_KEY",
                "OPENROUTER_API_KEY", "ANTHROPIC_API_KEY", "TORTOISE_API_KEY",
                "VENICE_API_KEY", "TORTOISE_EXTRACTOR_PROVIDER",
                "TORTOISE_SESSION_LLM_MOCK"):
        monkeypatch.delenv(key, raising=False)
    ok, why = probe.model_key_present()
    assert not ok
    assert "#3892" in why

    # keys the adapter CANNOT consume must not pass the gate
    for unusable in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY",
                     "TORTOISE_LLM_API_KEY", "TORTOISE_API_KEY"):
        monkeypatch.setenv(unusable, "sk-test")
        ok, why = probe.model_key_present()
        assert not ok, (unusable, why)
        monkeypatch.delenv(unusable, raising=False)

    # the keys it CAN consume pass
    for usable in ("DEEPSEEK_API_KEY", "OPENROUTER_API_KEY", "VENICE_API_KEY"):
        monkeypatch.setenv(usable, "sk-test")
        assert probe.model_key_present()[0], usable
        monkeypatch.delenv(usable, raising=False)

    # the offline seam (#1468) the repo's e2e lanes run must not be refused
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    assert probe.model_key_present()[0]
    monkeypatch.delenv("TORTOISE_SESSION_LLM_MOCK")

    # explicit-but-keyless fails CLOSED, with the adapter's own reason
    monkeypatch.setenv("TORTOISE_EXTRACTOR_PROVIDER", "openrouter")
    ok, why = probe.model_key_present()
    assert not ok and "explicit" in why, why


def test_a_prereg_that_freezes_no_corpus_is_refused_not_a_no_op(tmp_path, monkeypatch):
    """G1 must fail closed when the pre-registration carries no corpus block.

    Non-vacuity (#9080 review): both G1 checks used to be conditional, so a
    pre-registration freezing thresholds but no corpus made G1 a no-op — the run
    measured whatever corpus it was handed and stamped that sha on every row as
    the pre-registered one. V7 cannot see it (row sha vs the log's own sha are
    self-consistent by construction), so the refusal has to happen here.
    """
    corpus = tmp_path / "corpus.json"
    corpus.write_text(json.dumps([{"role": "user", "content": "hello"}]))
    _read_prereg_ok(monkeypatch, _frozen_prereg())  # thresholds, NO corpus
    out = tmp_path / "no-corpus.log"
    code = probe.main(["--prereg", HEAD, "--corpus", str(corpus),
                       "--out", str(out)])
    assert code == 2, code
    record = cvc.extract_block(out.read_text())
    assert "corpus.sha256" in record["run"]["reason"], record["run"]["reason"]
    assert record["prereg"]["status"] == "OK"
    assert record["corpus"]["sha256"] == probe.corpus_sha256(corpus)


# ── F3 (#9089 review): a MALFORMED pre-registration refuses, never crashes ──

def _prereg_repo(tmp_path: Path, payload: object) -> tuple[Path, str]:
    """A throwaway repo whose ONE commit carries ``payload`` as the prereg.

    The record's producer is another lane (#9075), so its SHAPE is untrusted
    input. A real commit is used (not a stubbed ``_git``) because the property
    under test is that G0 refuses a shape `git show` hands it verbatim.
    """
    tmp_path.mkdir(parents=True, exist_ok=True)
    repo, _parent, _child = _ancestry_pair(tmp_path)
    artifact = repo / "docs/evidence/7949-capstone/preregistration.json"
    artifact.write_text(json.dumps(payload))
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "prereg"],
                   check=True)
    sha = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"],
                         capture_output=True, text=True,
                         check=True).stdout.strip()
    return repo, sha


def test_a_prereg_record_that_is_not_an_object_is_refused_not_a_traceback(
        tmp_path, monkeypatch):
    """A root of ``[]`` used to raise ``AttributeError`` out of ``main()``.

    ⛔ The failure mode is not "an ugly traceback": the acceptance command is
    ``capstone_run.py … | tee docs/evidence/7949-capstone/capstone.log``, so a
    traceback (stderr only, exit 1) TRUNCATES the committed evidence file to an
    empty log and leaves no table saying why — the artifact the next lane reads
    is destroyed by the gate that exists to refuse rather than guess.

    Non-vacuity: the pre-fix reader calls ``record.get("schema")`` on a list, so
    this test raises instead of asserting (and ``out`` is never written).
    """
    repo, sha = _prereg_repo(tmp_path, [])
    monkeypatch.setattr(probe, "ROOT", repo)
    corpus = tmp_path / "corpus.json"
    corpus.write_text(json.dumps([{"role": "user", "content": "hello"}]))
    out = tmp_path / "capstone.log"
    code = probe.main(["--prereg", sha, "--corpus", str(corpus),
                       "--out", str(out)])
    assert code == 2, code
    record = cvc.extract_block(out.read_text())
    assert record["run"]["status"] == "REFUSED"
    assert "not an object" in record["run"]["reason"], record["run"]["reason"]
    # The refusal is a G0 refusal — the prereg was looked at and unusable.
    assert record["prereg"]["status"] == "ABSENT"
    # ⛔ V4 IS EXPECTED: the rows cite the artifact this run actually wrote (the
    # P1), which is a tmp file outside the repo. Everything ELSE must parse.
    assert {row["evidence"] for row in record["rows"]} == {str(out)}
    findings = cvc.check(record, repo=_REPO, require_green=False)
    assert not [item for item in findings.items if item[0] != "V4"], findings.render()
    assert "V9" in _codes(record, require_green=True)


def test_a_prereg_whose_corpus_block_is_not_an_object_is_refused(
        tmp_path, monkeypatch):
    """``corpus: "nope"`` made ``frozen.get(...)`` raise in G1, after G0 passed.

    Non-vacuity: the pre-fix reader returns the record, so ``main()`` reaches
    G1 and raises ``AttributeError`` on the string — no table, exit 1.
    """
    repo, sha = _prereg_repo(tmp_path, _frozen_prereg(corpus="nope"))
    monkeypatch.setattr(probe, "ROOT", repo)
    corpus = tmp_path / "corpus.json"
    corpus.write_text(json.dumps([{"role": "user", "content": "hello"}]))
    out = tmp_path / "capstone.log"
    code = probe.main(["--prereg", sha, "--corpus", str(corpus),
                       "--out", str(out)])
    assert code == 2, code
    record = cvc.extract_block(out.read_text())
    assert "corpus as a str" in record["run"]["reason"], record["run"]["reason"]


def test_a_prereg_whose_corpus_items_is_not_a_count_is_refused(
        tmp_path, monkeypatch):
    """``items: "fifteen"`` (or a float, or a bool) is not a turn count.

    Non-vacuity: the pre-fix G1 does ``int(frozen["items"])`` inline, so a
    non-numeric truthy value raises ``ValueError`` out of ``main()`` — no
    table, exit 1, and ``tee`` truncates the shipped log.
    """
    corpus = tmp_path / "corpus.json"
    corpus.write_text(json.dumps([{"role": "user", "content": "hello"}]))
    sha_of = probe.corpus_sha256(corpus)
    for index, (bad, fragment) in enumerate((("fifteen", "not a turn count"),
                                            (True, "BOOLEAN"),
                                            (1.5, "fractional turn count"))):
        repo, sha = _prereg_repo(tmp_path / f"bad-{index}",
                                _frozen_prereg(
                                    corpus={"sha256": sha_of, "items": bad}))
        monkeypatch.setattr(probe, "ROOT", repo)
        out = tmp_path / f"capstone-{fragment.split()[0]}.log"
        code = probe.main(["--prereg", sha, "--corpus", str(corpus),
                           "--out", str(out)])
        assert code == 2, (bad, code)
        record = cvc.extract_block(out.read_text())
        assert fragment in record["run"]["reason"], (bad, record["run"]["reason"])


def test_a_prereg_that_freezes_a_numeric_string_count_still_measures(
        tmp_path, monkeypatch):
    """``items: "1"`` is a count a producer may legitimately emit — not refused.

    The guard must not become a NEW false refusal: a JSON producer that writes
    counts as strings is normalised to an int by the reader, and G1's own
    turn-count comparison then does the deciding (1 == 1 passes, 2 fails).
    """
    corpus = tmp_path / "corpus.json"
    corpus.write_text(json.dumps([{"role": "user", "content": "hello"}]))
    _read_prereg_ok(monkeypatch, _frozen_prereg(
        corpus={"sha256": probe.corpus_sha256(corpus), "items": "1"}))
    monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
    monkeypatch.delenv("TORTOISE_API_URL", raising=False)
    out = tmp_path / "g2.log"
    code = probe.main(["--prereg", HEAD, "--corpus", str(corpus),
                       "--out", str(out)])
    # G1 passed (the count matched) and the run reached G2 — the embedded-store
    # refusal, NOT a "pre-registration is malformed" refusal.
    record = cvc.extract_block(out.read_text())
    assert code == 3, (code, record["run"]["reason"])
    assert record["run"]["gate_failed"] == 3
    assert record["prereg"]["status"] == "OK"


def test_a_row_that_blames_the_landed_pre_registration_says_it_landed():
    """#9075 closed COMPLETED (#9507) — a re-run's row must not print it bare.

    `#9075` is the ``blocked_by`` of every row on a PRE-G0 refusal, so a table
    re-generated after the landing would hand the next reader a closed issue as
    the work to do — the durable-misattribution rule ``LANDED_LANES`` already
    fixes for a criterion lane, applied to a GATE. The shipped log keeps its
    pre-landing stamp (and its bare `#9075`), which is why this is pinned on the
    ROWS the probe emits now, not on the artifact.

    Non-vacuity: pre-fix, the E5 note names `#9075` with no state at all.
    """
    assert probe.LANDED_GATES == {"#9075": "#9507"}, probe.LANDED_GATES
    for prereg_ok in (False, True):
        rows = {r["criterion"]: r for r in probe.refused_rows(
            "gate refused: x", prereg_ok=prereg_ok)}
        blamed = [r for r in rows.values() if r["blocked_by"] == "#9075"]
        assert blamed, (prereg_ok, rows)
        for row in blamed:
            assert "#9075 LANDED (#9507)" in row["note"], (prereg_ok, row["note"])


def test_the_probes_line_citations_resolve_too():
    """The README is pinned; the PROBE carried the same numbers with no pin at all.

    #9089 review P2: the probe docstring cites the same entry point and the same step call sites
    (nine cites over the eight steps, after the S2.3 pair was split — see below), and
    `test_the_readmes_line_citations_resolve_to_the_symbols_they_name` reads only
    `README.md` — so a merge-up that moves `sdk.py` re-stales the probe silently, which is exactly
    how the earlier rounds went stale. Same check, other file.

    #10214 review P2 (round 8): that same failure had ALREADY recurred one layer down. The eight
    BARE step cites (`` ``run_s1`` (S1, ``:8540``) ``) were never read by anything — the README's
    twin check pins only the README's copy — so a merge of `main` that added 88 lines to
    `extractor_v2.py` re-staled all eight by exactly +88 and every gate stayed green. The paragraph
    below the list even claimed they were "pinned only where the README's step table repeats the same
    numbers", which nothing compared. The README's own step-table check is the right shape, so this
    test now applies it here too: each `` ``symbol`` (LABEL, ``:NNNN``) `` in the header must name a
    line that CARRIES that symbol. The claim of coverage is now true rather than asserted.

    Non-vacuity: at the pre-fix head every one of the eight cited +88 lines is unrelated code
    (`:8507` is `extract_session_v2`'s docstring prose, `:8646` is a blank line, `:8845` a comment
    about `aboutObject`), so all eight assertions red; `sdk.py:11611` is a comment inside an
    unrelated M2 paragraph, so the call-site assertion reds as well.

    #10214 review (blocking): the cites were previously carried as a PAIR —
    `` ``kind_classifier.classify_items``/``_apply_classify_kinds`` (S2.3, ``:8700``) `` — and one
    line number cannot be right for two symbols on two different lines. This loop reads the LAST
    symbol of a pair, so it asserted `_apply_classify_kinds` against `classify_items`' line and the
    pin red-ed in CI while the README's one-symbol row (`:8701`) stayed right. The pair is now two
    cites on their own lines, so BOTH symbols are pinned, and the population is 9 (eight steps;
    S2.3 makes two calls). Non-vacuity of the fix: restoring the pair at `:8700` reds this loop on
    both counts — the population assert (8 vs 9) and `_apply_classify_kinds` against `:8700`.
    """
    probe = PROBE.read_text()
    sdk = (_REPO / "tortoise/sdk.py").read_text().splitlines()
    extractor = (_REPO / "tortoise/extractor_v2.py").read_text().splitlines()

    entry = re.search(r"``sdk\.py:(\d+)``, called at ``:(\d+)``", probe)
    assert entry, "the probe's sdk.py cite moved; re-derive it, do not drop the pin"
    def_line, call_line = (int(n) for n in entry.groups())
    assert sdk[def_line - 1].lstrip().startswith("def _extract_session_v2("), (
        f"probe cites the def at sdk.py:{def_line}, which is {sdk[def_line - 1].strip()!r}")
    assert "self._extract_session_v2(" in sdk[call_line - 1], (
        f"probe cites the call at sdk.py:{call_line}, which is {sdk[call_line - 1].strip()!r}")

    module_cite = re.search(r"``extractor_v2\.py:(\d+)``", probe)
    assert module_cite, "the probe's extractor_v2 entry cite is gone"
    module_line = int(module_cite.group(1))
    assert extractor[module_line - 1].lstrip().startswith("def extract_session_v2("), (
        f"probe cites the entry point at extractor_v2.py:{module_line}, which is "
        f"{extractor[module_line - 1].strip()!r}")

    # (b) The nine step call cites: `` ``symbol`` (LABEL, ``:NNNN``) `` into the same file, ONE
    # cite per symbol on the line that symbol is on. The
    # line WRAPS (`run_s4` and `_apply_classify_kinds` split their paren group), so the text is
    # whitespace-normalised before matching — the unit is the cite, not the physical line.
    flat = re.sub(r"\s+", " ", probe)
    # The entry-point cite is FILE-NAMED and asserted above; a bare step cite has no file name inside
    # the parenthesis, which is how the two shapes are told apart here.
    steps = [
        (symbol, int(lineno))
        for symbol, inner, lineno in re.findall(
            r"``([A-Za-z_][\w.]*)``\s*\(([^()]*?)``:(\d+)``\)", flat)
        if ".py:" not in inner
    ]
    assert len(steps) == 9, (
        f"the probe's nine step cites are gone (eight steps; S2.3 makes two calls): {steps}")
    for symbol, lineno in steps:
        text = extractor[lineno - 1]
        assert symbol.split(".")[-1] in text, (
            f"probe cites `{symbol}` at extractor_v2.py:{lineno}, which reads "
            f"{text.strip()!r} — the line moved and the cite did not: "
            f"`{symbol.split('.')[-1]}` "
            f"{_locate_hint(extractor, symbol.split('.')[-1], 'line', lineno)}")


def test_a_stale_cite_in_the_readme_or_probe_names_the_resolved_line(tmp_path, monkeypatch):
    """ALL SEVEN `_locate_hint` sites in this file are pinned BY MESSAGE CONTENT.

    ⛔ MEASURED (#13033 round-10 review, P2): replacing every `_locate_hint` site with a
    constant left the whole suite green (1106 passed, 1 skipped — identical to the
    unmutated run), so the README/probe rules — the half of the deliverable that lives
    HERE — could go back to naming only what the cited line *reads*. ⛔ AND MEASURED
    AGAIN (#13033 round-11 review, P2): the first cut of THIS test drove three sites and
    left four open — each `(def, call)` pair was pinned on one half only — so a constant
    at `README`'s call half, the step table, the probe step loop, or the probe `def` half
    still passed the whole suite. There is now one arm per site.

    Each arm drives the REAL rule with a document whose number is wrong and requires the
    resolved line in the message the rule raises. Deleting the `_locate_hint` call from
    the site an arm drives reds that arm; the documents are copied to `tmp_path`, so
    nothing here mutates the tree.

    Arms, in site order: 1 README entry def, 2 README entry call, 3 README step table,
    4 probe step loop (inside the README test), 5 probe entry def, 6 probe entry call,
    7 the probe-step test's own loop.
    """
    module = sys.modules[__name__]
    real_readme, real_probe = _README, PROBE
    readme = real_readme.read_text()
    raw_probe = real_probe.read_text()
    # the probe rules normalise the doubled backticks before matching, so every arm that
    # drives them does the same or it would mutate a shape the rule never sees
    probe = re.sub(r"`{2}", "`", raw_probe)

    def stale(name: str, text: str) -> Path:
        path = tmp_path / name
        path.write_text(text, encoding="utf-8")
        return path

    def bump(text: str, number: str) -> str:
        return text.replace(":" + number, ":" + str(int(number) + 1), 1)

    def drive_readme_test(exc_message: str) -> None:
        with pytest.raises(AssertionError) as exc:
            test_the_readmes_line_citations_resolve_to_the_symbols_they_name()
        assert "is at line" in str(exc.value), exc_message + f": {exc.value}"

    readme_cites = re.search(r"`sdk\.py:(\d+)`; called at `:(\d+)`", readme)
    assert readme_cites, ("the README's entry-point cite moved — the arms below cannot "
                          "drive rule (a); re-derive it, do not drop the pin")
    probe_cites = re.search(r"`sdk\.py:(\d+)`, called at `:(\d+)`", probe)
    assert probe_cites, ("the probe's entry-point cite moved — the arms below cannot "
                         "drive rule (d)")

    # ── arm 1: rule (a), the README's entry-point DEF half ──────────────────
    monkeypatch.setattr(module, "_README", stale("readme-def.md", bump(
        readme, readme_cites.group(1))))
    drive_readme_test("the README rule's DEF message must name the resolved line")

    # ── arm 2: rule (a), the README's entry-point CALL half ─────────────────
    monkeypatch.setattr(module, "_README", stale("readme-call.md", bump(
        readme, readme_cites.group(2))))
    drive_readme_test("the README rule's CALL message must name the resolved line")

    # ── arm 3: rule (b), the README's eight-row step table ──────────────────
    rows = re.search(r"`([A-Za-z_][\w.]*)`\s*`:(\d+)`", readme)
    assert rows, "the README's step table moved — arm 3 cannot drive rule (b)"
    monkeypatch.setattr(module, "_README", stale("readme-table.md", bump(
        readme, rows.group(2))))
    drive_readme_test("the README step table's message must name the resolved line")

    # ── arm 4: rule (c), the probe's bare step cites, inside the README test ─
    step = next((mm for mm in re.finditer(r"``:(\d+)``\)", raw_probe)
                 if "called at" not in raw_probe[max(0, mm.start() - 30):mm.start()]), None)
    assert step, "the probe's step cites moved — arm 4 cannot drive rule (c)"
    monkeypatch.setattr(module, "_README", real_readme)
    monkeypatch.setattr(module, "PROBE", stale("probe-rule-c.md", bump(
        raw_probe, step.group(1))))
    drive_readme_test("the probe step loop's message must name the resolved line")

    # ── arm 5: rule (d), the probe's entry-point DEF half ───────────────────
    monkeypatch.setattr(module, "PROBE", stale("probe-def.md", bump(
        probe, probe_cites.group(1))))
    drive_readme_test("the probe DEF message must name the resolved line")

    # ── arm 6: rule (d), the probe's entry-point CALL half ──────────────────
    monkeypatch.setattr(module, "PROBE", stale("probe-call.md", bump(
        probe, probe_cites.group(2))))
    drive_readme_test("the probe CALL message must name the resolved line")

    # ── arm 7: the probe-step test's own loop ───────────────────────────────
    monkeypatch.setattr(module, "PROBE", stale("probe-steps.md", bump(
        raw_probe, step.group(1))))
    with pytest.raises(AssertionError) as step_exc:
        test_the_probes_line_citations_resolve_too()
    assert "is at line" in str(step_exc.value), (
        "the probe step-cite rule's stale-cite message must name the resolved line: "
        f"{step_exc.value}")


# ── V7 across a multi-artifact table (the capstone's own rows) ────────────

def _e1e2_corpus_sha() -> str:
    """The digest ``e1-e2.log`` records for the corpus IT measured.

    Read from the artifact, never typed: the point of these tests is that a row's
    declared corpus is checked against the file, so a hard-coded digest here would
    be the same unverifiable claim one level up.
    """
    text = (_REPO / "docs/evidence/7949-capstone/e1-e2.log").read_text()
    match = re.search(r"corpus_sha256=([0-9a-f]{64})", text)
    assert match, "e1-e2.log no longer records its corpus digest"
    return match.group(1)


def _measured_row(**over) -> dict:
    """A NON-GREEN measured row citing a real artifact on ANOTHER corpus."""
    row = {
        "criterion": "E1", "verdict": "RED", "evidence_kind": "measurement",
        "evidence": "docs/evidence/7949-capstone/e1-e2.log",
        "sha": HEAD, "numerator": 2, "denominator": 15,
        "corpus_sha256": _e1e2_corpus_sha(),
        "sibling": None, "blocked_by": "#8503",
        "note": "measured on the #9076 arm run, whose corpus is not the frozen one",
    }
    row.update(over)
    return row


def _multi_artifact_record(row: dict | None = None) -> dict:
    rec = _record()
    rec["corpus"] = {"path": "tests/eval/write_path", "sha256": "f" * 64}
    rec["rows"] = [dict(r) for r in rec["rows"]]
    rec["rows"][0] = row or _measured_row()
    return rec


def test_a_non_green_row_on_another_corpus_must_declare_that_revision():
    """A row whose number comes from a DIFFERENT artifact must say so.

    The capstone's rows have not all come from one run. E1/E2 cited #9076's arm run,
    which did not measure the corpus the capstone run froze, until `#9889` re-scored
    them on the FROZEN corpus (their records now carry that digest); and E4 cited an
    operator receipt on another revision until `#7949`'s selector made it choose the
    receipt BY the frozen pin, so the CURRENT E4 row's corpus is the log's. The arm
    still matters for every log written BEFORE those two changes — the shipped
    `capstone-measured-9152448d.log` carries exactly those shapes, because `#10601`
    re-measured the table at a head that still read the pre-selector constant, so its
    E4 row declares `943a99ec…` while the log's own corpus was `dd7e8520…` — so a rule
    deleted once the current probes stop taking it would leave those recorded rows
    unverifiable. (`#10601` DELETED `capstone-measured-e0fc940b.log`, which this
    docstring used to name as "the shipped" log: a docstring that points a reader at
    a file the tree no longer holds is the same claim-vs-tree defect the arm exists
    to catch.) Refusing such rows outright would hide the only numbers they have;
    accepting them on the row's word would let any red row name any corpus. So the
    row DECLARES the revision, and the declaration is checked against the artifact.
    """
    codes = _codes(_multi_artifact_record())
    assert "V7" in codes, codes


def test_a_declared_corpus_the_artifact_never_records_is_refused():
    """The declaration must be SUPPORTED by the cited file, not merely asserted.

    Without this arm a row could invent ``artifact_corpus_sha256`` and pass — the
    declaration would be one more unverifiable claim, which is the exact shape V4
    exists to refuse for the artifact itself.
    """
    row = _measured_row(artifact_corpus_sha256="a" * 64)
    codes = _codes(_multi_artifact_record(row))
    assert "V7" in codes, codes


def test_a_declared_corpus_that_disagrees_with_the_row_is_refused():
    """One number decides a row's corpus, and two copies that differ pick neither."""
    row = _measured_row(artifact_corpus_sha256="b" * 64)
    row["corpus_sha256"] = _e1e2_corpus_sha()
    codes = _codes(_multi_artifact_record(row))
    assert "V7" in codes, codes


def test_a_non_green_row_declaring_the_artifacts_own_corpus_is_clean():
    """The honest shape passes: the digest the row declares IS in the artifact."""
    record = _multi_artifact_record(_measured_row(
        artifact_corpus_sha256=_e1e2_corpus_sha()))
    codes = _codes(record)
    assert "V7" not in codes, codes


def test_the_declaration_arm_never_relaxes_GREEN():
    """A GREEN row on another corpus is refused WHATEVER it declares.

    This is the line the multi-artifact arm must not cross: a green row on a
    corpus the run did not freeze is the failure V7 exists for, and a declaration
    cannot buy it. (GREEN also needs 8 observed steps + a completed run, so this
    record reds on V5 as well — V7 is the code under test.)
    """
    row = _measured_row(
        verdict="GREEN", blocked_by=None,
        artifact_corpus_sha256=_e1e2_corpus_sha(),
        corpus_sha256=_e1e2_corpus_sha())
    record = _multi_artifact_record(row)
    record["run"] = {"status": "COMPLETED", "steps_observed": list(cvc.STEPS)}
    record["prereg"] = {"sha": HEAD, "status": "OK",
                        "artifact": "docs/evidence/7949-capstone/preregistration.json"}
    codes = _codes(record)
    assert "V7" in codes, codes


def test_a_refused_measurement_is_not_a_red_row():
    """E1's own shape: a proxy number that cannot be scored is BLOCKED, not RED.

    The e1-e2 artifact's 25 Objects are under the frozen floor of 30, so the
    record's own ``below_floor`` rule makes the measurement REFUSED — "neither a
    pass nor a fail". A table that wrote RED there would report a verdict the
    measurement is not entitled to; a table that wrote GREEN would be worse. The
    shard this pins is the vocabulary: ``REFUSED`` must never leave the probe as
    RED or GREEN.
    """
    measure = _load_measure_probe()
    result = measure.outcome(measured=True, below_floor=True, passed=False,
                             bar="after <= 0.5 x before", value="25 objects")
    assert measure.verdict_word(result) == "BLOCKED", result


def _load_measure_probe():
    """Load the MEASUREMENT probe by path (the evidence dir is hyphenated)."""
    path = _REPO / "docs/evidence/7949-capstone/probes/capstone_measure.py"
    spec = _ilu.spec_from_file_location("capstone_measure_7949", str(path))
    assert spec and spec.loader
    module = _ilu.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_a_corpus_prefix_alone_is_not_a_different_corpus():
    """`sha256:<hex>` and `<hex>` are ONE revision, not two.

    The record, `e1-e2.log` and the operator receipt each spell the digest their
    own way. A raw string comparison reported such a row as "measured on another
    corpus" and demanded a declaration for a formatting difference — a false
    finding on a correct table, which is the direction this gate must never take.
    """
    digest = "d" * 64
    record = _record()
    record["corpus"] = {"path": "tests/eval/write_path", "sha256": f"sha256:{digest}"}
    record["rows"] = [dict(r) for r in record["rows"]]
    record["rows"][2] = _measured_row(criterion="E3", evidence="docs/evidence/7949-capstone/e1-e2.log",
                                     corpus_sha256=digest, numerator=1, denominator=2)
    codes = _codes(record)
    assert "V7" not in codes, codes


# ── V12: a blocker that has CLOSED is not a blocker (#10537) ─────────────
#
# The shipped table named #9775 / #8503 / #9738 as its blockers for up to nine
# days after those issues closed, and this gate printed "structurally sound"
# over all three: V6 verified the POINTER (`#NNN`), never the thing it pointed
# at. A pointer at closed work is stale evidence BY CONSTRUCTION — there is
# nothing to judge, only to look up — so the arm is a lookup, not a threshold.

def _instant(stamp: str):
    """Parse a UTC instant so freshness is a comparison of TIMES, not of text.

    The gate's own loader refuses an unparseable `checked_at` (#10537 review P2);
    this is the same parse on the test side, so a stamp that sorts late but
    means nothing can no longer satisfy the freshness bound.
    """
    from datetime import datetime
    return datetime.fromisoformat(stamp.replace("Z", "+00:00"))


def _states(**over) -> dict:
    """A blocker-state record covering the fixture rows, with one CLOSED entry."""
    states = {
        "_checked_at": "2026-11-02T12:09:48Z",
        "#9075": {"state": "CLOSED", "closed_at": "2026-10-21T21:49:13Z"},
        "#8503": {"state": "CLOSED", "closed_at": "2026-10-24T20:50:13Z"},
    }
    states.update(over)
    return states


def _live_record() -> dict:
    """A COMPLETED-run table: V12 applies to it (see the exemption below).

    ``_record()`` is a REFUSED run that measured nothing — the shape V12
    deliberately exempts — so the V12 fixtures need a run that completed.
    """
    record = _record()
    record["run"] = dict(record["run"], status="COMPLETED")
    return record


def test_a_row_citing_a_closed_blocker_is_a_finding():
    """The live-blocker claim is checkable, so it is checked."""
    record = _live_record()
    codes = _codes(record, blocker_states=_states())
    assert "V6" not in codes, codes            # the pointer's FORM is fine
    assert codes.count("V12") >= 1, codes
    findings = cvc.check(record, repo=_REPO, require_green=False,
                         blocker_states=_states())
    rendered = findings.render()
    assert "rows[E1]" in rendered and "#9075" in rendered, rendered


def test_a_blocker_the_record_does_not_cover_is_a_finding():
    """`#NNN` nobody looked up is not a verified blocker either."""
    record = _live_record()
    codes = _codes(record, blocker_states={"_checked_at": "x"})
    assert "V12" in codes, codes


def test_the_record_itself_decides_and_an_open_blocker_passes():
    """The control: same rows, the same blocker recorded OPEN, no finding."""
    record = _live_record()
    states = _states(**{"#9075": {"state": "OPEN", "closed_at": None}})
    codes = _codes(record, blocker_states=states)
    assert "V12" not in codes, codes
    # …and a CLOSED state on the very same row is the finding, so the arm is
    # reading the record and not the row's shape.
    closed = _states(**{"#9075": {"state": "CLOSED",
                                 "closed_at": "2026-10-21T21:49:13Z"}})
    assert "V12" in _codes(record, blocker_states=closed)


def test_an_unrecognised_state_cannot_clear_a_row():
    """⛔ "NOT THE WORD `CLOSED`" IS NOT "OPEN" (#10601 review P2).

    V12's polarity was `== "CLOSED"` … `else: pass`, so at the layer that
    DECIDES the verdict every state that was not exactly `CLOSED` resolved to a
    PASS. `main()` guards this through `load_blocker_states`, but `check()` is
    the module's documented verdict engine ("Apply V1-V12 to a parsed verdict
    table") and takes `blocker_states` from any caller — so the loader cannot be
    the only guard, and an UNREADABLE state is exactly the class the arm exists
    to refuse. Measured pre-fix on this fixture: `{"state": "closed"}`,
    `{"state": ""}` and `{"state": None}` each returned NO V12 for a row whose
    blocker is not shown open, while the same row with `{"state": "CLOSED"}`
    produced its finding.

    Non-vacuity: reds on the pre-fix tool for every word in the loop below.
    """
    record = _live_record()
    for word in ("closed", "", None, "Open", "merge"):
        codes = _codes(record, blocker_states=_states(**{"#9075": {"state": word}}))
        assert "V12" in codes, (
            f"state {word!r} cleared the row — an unrecognised state is not an "
            f"OPEN blocker, so it cannot certify one (codes: {codes})")
    # …and the two words the schema DOES define still behave as before, so this
    # pins the POLARITY rather than blanket-redding the arm: OPEN clears the
    # row, CLOSED is the finding.
    assert "V12" not in _codes(
        record, blocker_states=_states(**{"#9075": {"state": "OPEN",
                                                  "closed_at": None}}))
    assert "V12" in _codes(
        record, blocker_states=_states(
            **{"#9075": {"state": "CLOSED",
                         "closed_at": "2026-10-21T21:49:13Z"}}))


def test_a_refused_run_that_measured_nothing_is_exempt():
    """`capstone.log` is a refusal: its rows record WHY the run stopped.

    Five rows, no numbers, run.status=REFUSED. Their blockers closing is what
    the refusal was FOR — re-pointing them would be rewriting history, so the
    arm does not apply. The exemption is bounded by the ABSENCE of a
    measurement, not by the verdict word.
    """
    record = _record()                      # run.status == "REFUSED", no counts
    assert record["run"]["status"] == "REFUSED"
    assert all(not cvc._count(r.get("numerator")) for r in record["rows"])
    codes = _codes(record, blocker_states=_states())
    assert "V12" not in codes, codes


def test_the_committed_blocker_record_covers_every_cited_blocker():
    """The bundle's own table must be checkable, not merely unchecked.

    Loaded through the real loader from the real path: a record that is missing,
    malformed, or silent about a blocker a committed log cites turns V12 off (or
    into a finding) for the artifact this bundle ships.
    """
    record_path = _REPO / cvc.BLOCKER_STATES_DEFAULT
    assert record_path.is_file(), f"missing {record_path}"
    states = cvc.load_blocker_states(record_path)
    assert states["_checked_at"]
    scored = sorted((_REPO / "docs/evidence/7949-capstone").glob(
        "capstone-measured-*.log"))
    assert len(scored) == 1, [p.name for p in scored]
    table = cvc.extract_block(scored[0].read_text())
    for row in table["rows"]:
        if row.get("verdict") == "GREEN" or not row.get("blocked_by"):
            continue
        state = states.get(row["blocked_by"])
        assert state is not None, (
            f"{row['criterion']} cites {row['blocked_by']}, which the blocker-state "
            "record does not cover — refresh the record")
        assert state["state"] == "OPEN", (
            f"{row['criterion']} cites {row['blocked_by']}, recorded "
            f"{state['state']} ({state.get('closed_at')}) — a row must name the "
            "blocker that still holds")


def test_every_citation_of_the_refusal_record_names_the_rows_that_carry_it():
    """A `cited_by` is a CLAIM about a committed record, so it is checked against it.

    ⛔ BOTH entries citing the REFUSAL record were wrong, and NOTHING read them
    (#10601 review round 9, P3 ×2 — `git grep 'cited_by' -- '*.py'` finds no pin):
    `#5199` claimed "E3/E4" while E4's `blocked_by` is `#9077`, and `#9075`
    claimed that record's "four UNPREREGISTERED rows" where it has TWO (E1/E2),
    a count no row-level reading could contradict because the string named no row
    at all. This is the file V12 reads for provenance, and the OK line prints it
    as a verification — so a stale claim here is read AS provenance by the gate.

    The rule pinned is the one that makes the claim CHECKABLE, not the one that
    makes it pretty: a citation of the refusal record must NAME the rows it is
    talking about, and each named row must cite THAT issue in `capstone.log`.
    Measured pre-fix on this tree: `#5199` reds on E4 (`blocked_by` `#9077`), and
    `#9075` reds on naming no row at all.

    Only the REFUSAL record is checkable: the SUPERSEDED table's log is deleted by
    the bundle's own supersede rule, so its citations have no in-tree artifact.
    The population is pinned below, so a renamed marker cannot empty this out.
    """
    states = cvc.load_blocker_states(_REPO / cvc.BLOCKER_STATES_DEFAULT)
    table = cvc.extract_block(LOG.read_text())
    blocked_by = {row["criterion"]: row.get("blocked_by")
                  for row in table["rows"]}
    assert blocked_by, "the refusal record carries no rows to check against"
    checked, problems = set(), []
    for issue, entry in states.items():
        if issue.startswith("_"):
            continue
        text = entry.get("cited_by") or ""
        if "REFUSAL record" not in text:
            continue
        checked.add(issue)
        named = re.findall(r"\bE\d+[ab]?\b", text)
        if not named:
            problems.append(
                f"{issue} cites the REFUSAL record but names no row, so the claim "
                f"has nothing to be checked against: {text!r}")
            continue
        for row in named:
            if blocked_by.get(row) != issue:
                problems.append(
                    f"{issue} cites {row}, whose blocked_by is "
                    f"{blocked_by.get(row)!r}: {text!r}")
    assert checked == {"#5199", "#9075", "#9077"}, (
        f"the refusal-only citations are no longer readable as such (found "
        f"{sorted(checked)}) — the marker this pin reads was renamed or dropped")
    assert not problems, "\n".join(problems)


def test_a_malformed_blocker_record_is_a_usage_error_not_a_disarm(tmp_path):
    """A present-but-broken record must not answer "no V12".

    ⛔ The fixture carries a VALID `checked_at` on purpose (#10601 review round 6).
    Without it the loader raised on the read time first, so this pin proved the
    `checked_at` leg twice and the `blockers is a list, not an object` guard — the
    one whose own comment names `{"blockers": []}` as the disarm V12 must refuse —
    was exercised by NOTHING: deleting that guard left this file green, and a
    record with a good stamp then died on an uncaught `AttributeError` (exit 1)
    instead of the contracted exit 2. The stamp is what makes the malformation
    under test the ONLY malformation present.
    """
    bad = tmp_path / "states.json"
    bad.write_text('{"schema": "capstone-blocker-states-v1", '
                   '"checked_at": "2026-11-02T12:00:00Z", "blockers": []}')
    import pytest

    with pytest.raises(ValueError, match="blockers is a list"):
        cvc.load_blocker_states(bad)
    code = cvc.main([str(LOG), "--repo", str(_REPO), "--blocker-states", str(bad)])
    assert code == 2, code


def test_an_unparseable_checked_at_is_a_usage_error_not_a_verification(tmp_path):
    """The read time is PRINTED as a verification, so it has to MEAN a time.

    ⛔ Measured on the review (#10537 review P2): `checked_at` was validated only
    as non-empty text, so `"zzz-not-a-timestamp"` loaded, satisfied the
    freshness test's lexical `>=`, and the gate exited 0 with an OK line reading
    "every cited blocker verified zzz-not-a-timestamp". A gate that prints a
    string it cannot parse as the time it verified the blockers is the same lie
    V12 exists to remove, one level up.
    """
    import json

    import pytest

    for stamp in ("zzz-not-a-timestamp", "2026-11-02T12:09:48", "2026-13-45T99:99:99Z"):
        bad = tmp_path / "states.json"
        record = json.loads((_REPO / cvc.BLOCKER_STATES_DEFAULT).read_text())
        record["checked_at"] = stamp
        bad.write_text(json.dumps(record))
        with pytest.raises(ValueError, match="checked_at"):
            cvc.load_blocker_states(bad)
        code = cvc.main([str(LOG), "--repo", str(_REPO),
                         "--blocker-states", str(bad)])
        assert code == 2, f"{stamp!r} was accepted as a read time (exit {code})"
    # The shipped record still loads, and its stamp still parses.
    good = cvc.load_blocker_states(_REPO / cvc.BLOCKER_STATES_DEFAULT)
    assert _instant(good["_checked_at"]) is not None


def test_a_state_record_that_contradicts_itself_is_a_usage_error(tmp_path):
    """One entry cannot say both "live" and "closed at <stamp>" (#10601 review P2).

    The loader guarded the WORD and never read `closed_at`, so flipping the
    shipped `"CLOSED"` to `"OPEN"` — one edit, leaving the close instant in
    place — satisfied V12 while the same entry went on recording WHEN the issue
    closed. Measured pre-fix: exit 0, OK line "every cited blocker verified".
    That is the one-character disarm this loader exists to prevent (see its own
    docstring), so the record's self-consistency is checked here — the record is
    V12's only input, and its consistency is the one thing the check can verify
    without the network.

    Non-vacuity: both shapes below loaded and exited 0 on the pre-fix loader.
    """
    import json

    import pytest

    for state, closed_at in (("OPEN", "2026-11-02T08:53:06Z"),
                             ("CLOSED", None)):
        bad = tmp_path / "states.json"
        record = json.loads((_REPO / cvc.BLOCKER_STATES_DEFAULT).read_text())
        record["blockers"]["#9738"] = dict(record["blockers"]["#9738"],
                                           state=state, closed_at=closed_at)
        bad.write_text(json.dumps(record))
        with pytest.raises(ValueError, match="#9738"):
            cvc.load_blocker_states(bad)
        code = cvc.main([str(LOG), "--repo", str(_REPO),
                         "--blocker-states", str(bad)])
        assert code == 2, (f"{state} with closed_at={closed_at!r} was accepted "
                           f"as a consistent record (exit {code})")
    # The SHIPPED record satisfies both invariants, so this changes no committed
    # state: every OPEN entry carries `null`, every CLOSED entry a stamp.
    shipped = json.loads((_REPO / cvc.BLOCKER_STATES_DEFAULT).read_text())
    assert shipped["blockers"], "the shipped record must still carry entries"
    for key, value in shipped["blockers"].items():
        if value["state"] == "OPEN":
            assert value.get("closed_at") is None, key
        else:
            assert value.get("closed_at"), key
    cvc.load_blocker_states(_REPO / cvc.BLOCKER_STATES_DEFAULT)


def test_the_ok_line_names_the_blocker_verification():
    """The OK line is where the gate lied; it must state what it checked.

    ⛔ AND IT MUST STATE WHICH ARM RAN (#10601 review round 2). Asserting only
    `"blocker states:" in out` plus the record's `checked_at` is satisfied by ALL
    THREE branches of the line, so the two honesty arms — the EXEMPT count and
    the NOT-VERIFIED warning — were exercised by nothing: measured, with
    `blockers_exempt` never incrementing (the pre-fix sentence over
    `capstone.log`'s five CLOSED blockers) the old assertions still passed. The
    exempt arm is pinned here from the SAME `main()` run that prints it.
    """
    import io
    from contextlib import redirect_stdout
    record_path = _REPO / cvc.BLOCKER_STATES_DEFAULT
    states = cvc.load_blocker_states(record_path)
    # (a) the SCORED log: the "every cited blocker verified" arm
    buf = io.StringIO()
    # ⛔ THE SCORED LOG IS DISCOVERED, NEVER NAMED (#10601 review P2). This line
    # read `capstone-measured-9152448d.log` by hand, and the bundle's OWN
    # sanctioned remedy — a re-run writes `capstone-measured-<new-head8>.log`
    # and DELETES the file it supersedes (`check_single_measured_log`, stated in
    # README.md) — would have redded this pin on a FILENAME: `main()` returns 2
    # for the missing path. That is the same defect the sibling disclosure pin
    # stood down for in round 3, turned on a strictly MORE correct artifact.
    # Discover it the way the three neighbouring pins do, so what is pinned is
    # the arm (the OK line's three branches), not this run's name.
    scored = sorted((_REPO / "docs/evidence/7949-capstone").glob(
        "capstone-measured-*.log"))
    assert len(scored) == 1, [p.name for p in scored]
    with redirect_stdout(buf):
        code = cvc.main([str(scored[0]), "--repo", str(_REPO)])
    assert code == 0, code
    out = buf.getvalue()
    assert "blocker states:" in out, out
    assert states["_checked_at"] in out, out
    assert "every cited blocker verified" in out, out
    assert "EXEMPT" not in out, out
    # (b) the REFUSAL log: the EXEMPT arm, with the count the arm itself set
    buf = io.StringIO()
    with redirect_stdout(buf):
        code = cvc.main([str(LOG), "--repo", str(_REPO)])
    assert code == 0, code
    out = buf.getvalue()
    assert "are EXEMPT" in out, out
    assert "5 row(s) are EXEMPT" in out, (
        f"the OK line no longer counts the exempt rows it skipped: {out}")
    assert "every cited blocker verified" not in out, (
        "the OK line claims a verification it did not perform over exempt rows "
        f"— this is the exact sentence V12 exists to remove: {out}")


def test_the_absent_record_arm_is_LOUD_and_is_the_only_place_it_shows(tmp_path):
    """No record and no `--blocker-states` must SAY SO — and say nothing else.

    The absent-record path is the PR's stated design (exit 0, V12 inert), so the
    OK line's warning is the ONLY thing carrying it: a green `✅ … structurally
    sound` with no `NOT verified` clause would be indistinguishable from a table
    whose blockers were all checked (#10601 review round 2 — the arm had no pin
    at all). The bundle is copied to a throwaway repo WITHOUT the record so the
    default path genuinely does not resolve.
    """
    import io
    import shutil
    from contextlib import redirect_stdout
    bundle = _REPO / "docs/evidence/7949-capstone"
    dest = tmp_path / "docs/evidence/7949-capstone"
    dest.mkdir(parents=True)
    for name in ("capstone.log", "preregistration.json"):
        src = bundle / name
        if src.exists():
            shutil.copy(src, dest / name)
    assert not (dest / cvc.BLOCKER_STATES_DEFAULT.name).exists()
    buf = io.StringIO()
    with redirect_stdout(buf):
        code = cvc.main([str(LOG), "--repo", str(tmp_path)])
    out = buf.getvalue()
    assert code == 0, (code, out)
    assert "NOT verified" in out, (
        "with no blocker-state record the gate printed the ordinary OK line — "
        f"a reader cannot tell V12 never ran: {out}")
    assert "every cited blocker verified" not in out, out


def test_an_unreadable_record_at_the_default_path_is_exit_2_not_an_absent_one(tmp_path):
    """`is_file()` is not "is the path free" (#10601 review round 3, P1).

    ⛔ MEASURED ON THE REVIEW, and it is a B2-class disarm of the arm this PR
    adds. The presence test was ``states_path.is_file()``, so a DIRECTORY, a
    FIFO or a DANGLING SYMLINK at ``blocker-states.json`` made it False — the
    loader was never called, ``blocker_states`` stayed ``None``, V12 did not
    apply, and the gate exited 0 printing "no …blocker-states.json" over a path
    that EXISTS. The SAME path named through ``--blocker-states`` exited 2, so
    one unreadable record got two verdicts decided by how the path was spelled.
    ``os.path.lexists`` makes anything that was PUT there the exit 2 this arm's
    docstring promises; only a path with nothing at it is the documented
    absent-record arm (pinned separately, and asserted here as the control).

    Non-vacuity: with the pre-fix ``is_file()`` test the directory and the
    dangling symlink both return 0 and both print "NOT verified".
    """
    import io
    import os
    import shutil
    from contextlib import redirect_stderr, redirect_stdout
    bundle = _REPO / "docs/evidence/7949-capstone"
    dest = tmp_path / "docs/evidence/7949-capstone"
    dest.mkdir(parents=True)
    for name in ("capstone.log", "preregistration.json"):
        src = bundle / name
        if src.exists():
            shutil.copy(src, dest / name)
    record = dest / cvc.BLOCKER_STATES_DEFAULT.name

    def gate():
        buf, err = io.StringIO(), io.StringIO()
        with redirect_stdout(buf), redirect_stderr(err):
            code = cvc.main([str(LOG), "--repo", str(tmp_path)])
        return code, buf.getvalue(), err.getvalue()

    # 1. A DIRECTORY at the record's path. Committable as `blocker-states.json/.keep`.
    record.mkdir()
    (record / ".keep").write_text("")
    code, out, err = gate()
    assert code == 2, (
        "a DIRECTORY at the default blocker-states path was read as 'no record' "
        f"and the gate exited {code} — V12 was disarmed by the path's TYPE: {out}")
    assert "NOT verified" not in out, out
    shutil.rmtree(record)

    # 2. A DANGLING SYMLINK at the same path — nothing to read, but something
    #    was put there, and it is not the absent arm.
    os.symlink(str(tmp_path / "nope.json"), record)
    code, out, err = gate()
    assert code == 2, (
        "a DANGLING SYMLINK at the default blocker-states path was read as 'no "
        f"record' and the gate exited {code}: {out}")
    record.unlink()

    # 3. ⛔ AN UNREADABLE ANCESTOR IS NOT AN ABSENT RECORD (#10601 review round
    # 4, P1). `os.path.lexists` swallowed every OSError from `lstat`, so one
    # `chmod 000` on the enclosing DIRECTORY made a valid on-disk record read as
    # "no record": V12 disarmed, exit 0, and a sentence asserting the file is
    # absent over a file that was right there — the round-3 class, one
    # indirection lower. Only ENOENT may take the absent arm.
    (record.parent).chmod(0o000)
    try:
        code, out, err = gate()
    finally:
        record.parent.chmod(0o755)
    assert code == 2, (
        "an UNREADABLE ANCESTOR directory was read as 'no record' and the gate "
        f"exited {code} — V12 was disarmed by a permission bit one level up: "
        f"{out}{err}")
    assert "NOT verified" not in out, out

    # 4. ⛔ A NON-REGULAR FILE MUST NOT BE OPENED (#10601 review round 5, P2).
    # A FIFO at the record path made `read_text()` BLOCK with no writer: no exit
    # code, no output, a CI job wedged until its timeout — while the comment
    # beside the arm claimed the whole class exits 2. No pipe writer is created
    # here on purpose: if the guard regresses, this test hangs rather than
    # failing a string compare, which is the honest signal for a hang.
    os.mkfifo(record)
    try:
        code, out, err = gate()
    finally:
        record.unlink()
    assert code == 2, (
        "a FIFO at the record path was opened instead of refused: "
        f"exit {code}, {out}{err}")
    assert "not a regular file" in err, err

    # 5. ⛔ AN EMPTY --blocker-states IS NOT AN ABSENT ONE (#10601 review round
    # 5, P3). `args.blocker_states` was tested for truthiness, so
    # `--blocker-states "$RECORD"` with RECORD unset silently fell back to the
    # COMMITTED DEFAULT and the OK line claimed a verification of a file the
    # caller never named.
    buf, err = io.StringIO(), io.StringIO()
    with redirect_stdout(buf), redirect_stderr(err):
        code = cvc.main([str(LOG), "--repo", str(tmp_path), "--blocker-states", ""])
    assert code == 2, (
        "an EMPTY --blocker-states fell back to the committed record instead of "
        f"failing closed: exit {code}, {buf.getvalue()}")
    assert "every cited blocker verified" not in buf.getvalue(), buf.getvalue()

    # 6. CONTROL — genuinely nothing at the path is still the documented arm.
    assert not os.path.lexists(record), "the control needs the path to be empty"
    code, out, _ = gate()
    assert code == 0 and "NOT verified" in out, (
        "the absent-record arm stopped being the loud exit-0 the bundle states: "
        f"{code} {out}")


def test_a_refused_run_whose_row_carries_a_measurement_is_not_exempt():
    """The exemption needs ALL THREE legs, and this is the one that was missing.

    Measured on the review (#10537 P2): flipping `run.status` to REFUSED and
    nulling two measured rows' counts carried two CLOSED blockers past every
    other arm — V6 passed, V7's measurement arm passed (the corpus digest was
    present) and only V10's E4-specific arm redded. So a row that says
    `evidence_kind: "measurement"` is NOT a refusal, whatever the run block says.
    """
    record = _record()                       # REFUSED, refusal kind, no counts
    record["rows"] = [dict(r) for r in record["rows"]]
    record["rows"][0]["evidence_kind"] = "measurement"
    assert record["run"]["status"] == "REFUSED"
    assert "V12" in _codes(record, blocker_states=_states())


def test_a_refused_run_row_that_carries_numbers_is_not_exempt():
    """A counted row asserts a result, so its blocker's state is checkable.

    ⛔ THE TYPE OF THE NUMBER IS NOT A LICENCE TO SKIP THE CHECK (#10537 review
    P2). This leg was ``not _count(num) and not _count(den)``, and ``_count``
    deliberately refuses a float/string/bool — so the SAME measurement written
    as ``157.0`` read as "measured nothing" and the row was exempted. Reproduced
    on the shipped table: `E4`/`E5` re-pointed at the CLOSED blockers reded V12
    as integers and passed as floats. Every present value is a claim, so every
    one of these must red.
    """
    # ⛔ BOTH CELLS MUST CARRY THE NON-COUNT VALUE (#10601 review P2). This
    # loop used to vary only `numerator` and pin `denominator=2` — an INT — and
    # that made the pin VACUOUS: the pre-fix predicate `not _count(num) and not
    # _count(den)` was `not _count(value) and not True` = False on all seven
    # iterations, i.e. the row was not exempt under EITHER predicate, V12 fired
    # for an unrelated reason, and reverting `_blocker_exempt` left the suite
    # green. The hole the fix names is a row whose BOTH cells are `157.0 / 397.0`
    # — so the pair (not the numerator alone) is what has to vary, and the
    # shipped floats are the case that must be present. Measured after the fix:
    # the float/string/bool/`""` pairs are EXEMPT under the old predicate (V12
    # silent → this assert reds) and checked under `is None`; the int pairs are
    # the control that a genuinely counted row was being checked all along.
    for num, den in ((1, 2), (1.0, 2.0), ("1", "2"), (True, True),
                     (0, 2), (0.0, 2.0), ("", "2"), (157.0, 397.0)):
        record = _record()
        record["rows"] = [dict(r) for r in record["rows"]]
        record["rows"][0].update(numerator=num, denominator=den)
        assert "V12" in _codes(record, blocker_states=_states()), (
            f"numerator={num!r} ({type(num).__name__}), denominator={den!r} "
            f"({type(den).__name__}) was EXEMPTED — a row that carries "
            "anything in its count cells asserts a result, and the blocker's "
            "state is checkable against it")
    # The predicate ITSELF, asked directly: a V12 above can fire for another
    # row's reason, so the leg this test names is also asserted where it lives.
    refused = {"status": "REFUSED"}
    assert cvc._blocker_exempt(refused, "refusal", 157.0, 397.0) is False, (
        "the shipped measurement written as floats (157.0 / 397.0) is exempt — "
        "the blocker check switches off on a numeric TYPE")
    assert cvc._blocker_exempt(refused, "refusal", None, None) is True, (
        "genuine absence (the shipped `capstone.log` rows are `null`/`null`) "
        "stopped being the refusal shape")
    # Only genuine ABSENCE is the refusal record's shape (the shipped
    # `capstone.log` rows are `null`/`null`), and that stays exempt.
    record = _record()
    record["rows"] = [dict(r) for r in record["rows"]]
    record["rows"][0].update(numerator=None, denominator=None)
    assert "V12" not in _codes(record, blocker_states=_states())


def test_a_refused_run_whose_RECORD_still_carries_a_measurement_is_not_exempt():
    """The row's two cells are not the record's reader (#10601 review P1).

    ⛔ MEASURED ON THE REVIEW, and it was a FAIL-OPEN in the arm this PR adds.
    ``_blocker_exempt`` read only ``row["numerator"]``/``row["denominator"]``, and
    the SAME one-field edit that nulls them (``evidence_kind: "refusal"``) also
    turns V10's receipt arm off. A copy of the shipped scored log with E4 set to
    ``verdict: BLOCKED``, ``evidence_kind: "refusal"``, both counts ``null`` and
    ``blocked_by: "#8503"`` (CLOSED 2026-10-24) therefore EXITED 0 — printing
    "structurally sound … 1 row(s) are EXEMPT" — while ``run.e4_receipt`` still
    carried ``{"numerator": 2, "denominator": 15}`` and ``run.steps_observed``
    still listed all eight steps. The measurement was in the same record and V12
    never looked at it.

    The repair is that the RUN block is read too: a record that still holds a
    counted receipt or a non-empty step list is not a refusal that measured
    nothing. Non-vacuity: with ``_record_carries_a_measurement`` returning False
    unconditionally, the first assertion reds (the row is exempted).
    """
    # The predicate, asked directly, on the three shapes that must differ.
    measured = {"status": "REFUSED",
                "e4_receipt": {"numerator": 2, "denominator": 15}}
    assert cvc._blocker_exempt(measured, "refusal", None, None) is False, (
        "a REFUSED run whose e4_receipt still carries 2/15 was EXEMPTED — the "
        "measurement is in the record and V12 must read it")
    witnessed = {"status": "REFUSED", "steps_observed": ["S0", "S1"]}
    assert cvc._blocker_exempt(witnessed, "refusal", None, None) is False, (
        "a REFUSED run that still lists observed steps was EXEMPTED")
    # ⛔ AND NOT JUST THE TWO KEYS THE FIRST FIX NAMED (#10601 review round 2,
    # P1). Round 1's repair read `e4_receipt` and `steps_observed` only, so
    # EMPTYING exactly those two and flipping status/evidence_kind still exited 0
    # over five CLOSED blockers while the record's own census stayed behind
    # (`sessions` 7 / `sum(extracted) = 150`, all eight `step_witnesses`,
    # `e5_rescore.raw_recovery = 0.48`, `e1_e2_artifact.after_share = 0.6`).
    # Every one of the emitter's measurement keys must refuse the exemption on
    # its own — that is the whole point of deriving the set from the emitter.
    for key, value in (
            ("sessions", [{"session_id": "wp01", "extracted": 25}]),
            ("step_witnesses", {"S5": "the graph write landed"}),
            ("e3_census", {"anchored": 157, "derived": 397}),
            ("e4_receipt", {"numerator": 2, "denominator": 15}),
            ("e5_rescore", {"raw_recovery": 0.48}),
            ("e1_e2_artifact", {"after_share": 0.6}),
            ("errors", ["boom"]),
            ("corpus_sha256", "7dff2436deadbeef"),
            # #10982: the newest key the emitter grew. Without it this arm passed
            # while a `REFUSED` table carrying only `a_row_census` was EXEMPTED
            # from V12's CLOSED-blocker refusal (#10982 review round 4, F1).
            ("a_row_census", {"A1": {"edges_total": 7}}),
    ):
        run = {"status": "REFUSED", key: value}
        assert cvc._blocker_exempt(run, "refusal", None, None) is False, (
            f"a REFUSED run whose `{key}` still carries a measurement was "
            "EXEMPTED — emptying the two keys the first fix named is a "
            "one-field disarm of V12")
    # Only a record with NEITHER is the refusal shape — which is what the
    # shipped `capstone.log` is (verified: it carries neither key).
    refusal = {"status": "REFUSED", "e4_receipt": None, "steps_observed": []}
    assert cvc._blocker_exempt(refusal, "refusal", None, None) is True, (
        "a genuine refusal record (no receipt, no observed steps) stopped being "
        "the exempt shape the shipped `capstone.log` relies on")

    # And on the SHIPPED record: the scored log really does carry both keys, so
    # the reads above are not empty on the artifact this repository ships.
    scored = sorted((_REPO / "docs/evidence/7949-capstone").glob(
        "capstone-measured-*.log"))
    assert len(scored) == 1, [q.name for q in scored]
    table = cvc.extract_block(scored[0].read_text())
    assert cvc._record_carries_a_measurement(table["run"]) is True, (
        "the shipped scored log's run block no longer reads as a measurement — "
        "re-derive this pin")
    # …and the shipped REFUSAL record does not, which is why V12 keeps its five
    # rows exempt instead of rewriting the history of a refusal.
    refusal = cvc.extract_block(LOG.read_text())
    assert cvc._record_carries_a_measurement(refusal["run"]) is False, (
        "the shipped `capstone.log` refusal now reads as carrying a measurement "
        "— its five rows would red V12 on historical causes")


def test_every_MEASUREMENT_key_the_emitter_writes_is_in_the_exemption_set():
    """A NEW emitter measureMENT key must red HERE, not fail open (#10982 review round 4, F1).

    ⛔ WHY THE HAND-WRITTEN LOOP ABOVE IS NOT ENOUGH, and why this is a separate arm:
    the construction has now been reopened TWICE by the same defect. #10601 round 2
    found a fail-open because the set named two keys and the emitter wrote nine;
    #10982 then added ``a_row_census`` to the emitter's run block and the set did not
    grow, so a record whose only surviving measurement was the A-row census read as
    "measured nothing" and V12 EXEMPTED it from its CLOSED-blocker refusal. A
    hand-listed pin can only pin the keys somebody remembered to list. This arm reads
    the emitter's own ``"run": {`` literal and demands every key in it is EITHER a
    registered measurement (fail closed) or a declared non-measurement, so the next
    added key reds HERE instead of reopening V12 a third time.

    ⛔ AND THE SCAN MUST NOT BE ABLE TO SKIP A KEY IT CANNOT PARSE (review P1, #10982).
    The first cut of this arm matched ``^ {12}"([a-z0-9_]+)":``, so a key spelled with
    a capital, a dot or a dash — ``"E6_receipt"``, the naming the ``E``-rows already
    use — was silently SKIPPED, and a ``**spread`` hid every key it carried: measured,
    ``"e6_receipt"`` reds this arm while ``"E6_receipt"`` leaves it GREEN, i.e. the
    arm promised exactly the guarantee it did not provide. The capture now accepts any
    quoted key, and a 12-space line that is neither blank, a comment, nor a quoted key
    REFUSES rather than being skipped — the residual fail-open a skip would restore.
    """
    measure = _load_measure_probe()
    emitter_keys = _run_block_keys(Path(measure.__file__).read_text())
    # A declared NON-measurement must name a key the emitter really writes: otherwise the
    # declaration list drifts into a dumping ground of names nothing produces, and the
    # forward check below silently accepts a key that no longer exists.
    stale_non_measurement = sorted(set(cvc._NON_MEASUREMENT_RUN_KEYS) - set(emitter_keys))
    assert not stale_non_measurement, (
        f"{stale_non_measurement} are declared NON-measurement run-block keys but the "
        "emitter never writes them — a stale declaration is how the hand-listed escape "
        "hatch stops describing the emitter")
    unregistered = sorted(
        key for key in emitter_keys
        if key not in cvc._MEASUREMENT_RUN_KEYS
        and key not in cvc._NON_MEASUREMENT_RUN_KEYS)
    assert not unregistered, (
        f"the emitter writes run-block key(s) {unregistered} that the V12 exemption does not "
        "know about — a record carrying only one of them is read as 'measured nothing' and "
        "EXEMPTED from the CLOSED-blocker refusal. Register it in _MEASUREMENT_RUN_KEYS "
        "(the fail-closed direction) unless it genuinely carries no number")
    # …and the other direction, so a RENAME cannot hide behind a stale entry: a key the
    # set defends but the emitter can no longer write is a key no run produces. The two
    # set members the emitter writes NESTED rather than at run-block level are excluded
    # BY NAME from a declared constant, not from an inline literal that any future
    # author could extend silently (review P2, #10982).
    phantom = sorted((set(cvc._MEASUREMENT_RUN_KEYS) - set(emitter_keys))
                     - set(_NESTED_MEASUREMENT_RUN_KEYS))
    assert not phantom, (
        f"{phantom} are registered as measurement keys but the emitter never writes them — a "
        "stale entry masks the moment the emitter's real key is renamed")


#: The emitter symbols this file's own PROSE names, each with the fragment that must still
#: carry the claim (a markdown/code comment WRAPS, so the fragment is matched on any one line —
#: the symbols and their order are what the assertion holds).
#:
#: ⛔ WHY A PIN AT ALL: `_BUNDLE_CITE` resolves `sdk|edges|extractor_v2` only, so the BUNDLE
#: sweep never reads a `capstone_measure.py:<n>` cite — but that is NOT "nothing reads them":
#: `tests/test_7949_capstone_measure.py`'s `_CROSS_FILE_PROBE_CITES` reads both paragraphs OUT of
#: `tools/capstone_verdict_check.py` (a cite TARGET) and asserts the pair number → symbol on that
#: line of the probe. What it never does is RE-DERIVE the number, so the pair stays green only
#: while the symbol still sits on the line the stale number names. Measured on #11837's review
#: (P2-1): the three `capstone_measure.py:<n>`
#: cites were correct at the PR's merge-base, and the PR's own commit message claimed to have
#: re-derived them while they had landed on unrelated code (an `e3_census` rule line, a comment
#: in `main()` above the `with measured_arm()` block, and prose inside an f-string) — the exact "a claim nothing re-checks
#: can rot silently" defect this bundle exists to catch, in the gate's own source. ⛔ The cites
#: therefore STAY (deleting them reds `_CROSS_FILE_PROBE_CITES`; a pin forbidding them was round
#: 4's P1-B). What this pin adds is the half that pin cannot do — it keeps the SYMBOLS honest and
#: in the ORDER the sentences assert, so a re-pointed number lands on the right code.
_EMITTER_PROSE_CLAIMS = (
    # `_MEASUREMENT_RUN_KEYS`'s `a_row_census` entry: where the emitter WRITES that key.
    ("the A-row census is written INTO the run block by the emitter",
     ('"a_row_census": a_census,',)),
    # `_NON_MEASUREMENT_RUN_KEYS`'s `door` paragraph: `main`'s door check BEFORE the render.
    # The CALL, not the `def` (a `def` anchor would resolve 3,700 lines above the call
    # site and would stay green if `main` stopped calling it).
    ("BEFORE it reaches", ("    require_door_entered(runs)", "text = render_log(")),
)


def test_the_emitter_symbols_in_this_files_own_prose_resolve():
    """FAILS IF this gate's prose names an emitter symbol the emitter no longer has.

    TWO clauses, because the paragraphs make two claims: the sentence is still THERE, and the
    symbols it names EXIST in the emitter (and the `door` pair in the order the sentence
    asserts). ⛔ It asserts NOTHING about line numbers, on purpose: the numbers these paragraphs
    carry are pinned by `tests/test_7949_capstone_measure.py::_CROSS_FILE_PROBE_CITES`, which
    reads each number OUT of this file and asserts the symbol on that line of the probe. An
    earlier cut of this arm forbade the number outright, which contradicted that pin — no content
    of this file could satisfy both, so one of the two was red at every head (#11837 review
    round 4, P1-B). The number clause was deleted; the pin that actually reads the number stays.

    Non-vacuity: deleting either sentence fragment reds clause 1, and renaming either call in the
    emitter — `require_door_entered` or `render_log` — reds clause 2 instead of leaving the
    sentence asserting something the code no longer has.
    """
    emitter = (_REPO / "docs/evidence/7949-capstone/probes/capstone_measure.py"
               ).read_text(encoding="utf-8").splitlines()
    gate_path = Path(cvc.__file__)
    gate_text = gate_path.read_text(encoding="utf-8")
    gate = gate_text.splitlines()
    failures: list[str] = []
    # 1. the sentence is still stated (a pin on a DELETED claim passes vacuously).
    for fragment, _symbols in _EMITTER_PROSE_CLAIMS:
        if not any(fragment in ln for ln in gate):
            failures.append(
                f"the sentence fragment {fragment!r} is gone from "
                "tools/capstone_verdict_check.py — if the claim moved, re-point this pin; if it "
                "was dropped, drop the pin with it (a pin on a deleted sentence proves nothing)")
    # 2. …and every symbol it names resolves, in the order the sentence asserts.
    for fragment, symbols in _EMITTER_PROSE_CLAIMS:
        where = {symbol: [i for i, ln in enumerate(emitter) if symbol in ln]
                 for symbol in symbols}
        for symbol in symbols:
            if not where[symbol]:
                failures.append(
                    f"`{symbol}` (named by the {fragment!r} paragraph) appears nowhere in "
                    "capstone_measure.py — the sentence names code the emitter no longer has "
                    "(re-derive the symbol at YOUR head)")
        if len(symbols) == 2 and all(where.values()) and where[symbols[0]][0] > where[symbols[1]][0]:
            failures.append(
                f"the sentence asserts `{symbols[0]}` runs BEFORE `{symbols[1]}`, but the "
                f"emitter has the first at line {where[symbols[0]][0] + 1} and the second at "
                f"{where[symbols[1]][0] + 1}")
    assert not failures, "\n".join(failures)


def test_the_emitter_key_scan_cannot_be_defeated_by_INDENTATION():
    """The scan reads keys by PARSING, so re-indenting the literal cannot hide one (#11331).

    The arm above is only as strong as its ability to see every key the emitter writes.
    Its previous cut read the literal line-by-line and skipped any line whose indent was
    not exactly 12 — so a measurement key at indent 10 or 14 escaped the scan while the
    run block really carried it. This test drives the scan directly with a re-indented
    literal and with the shapes it must still refuse; the emitter itself is not mutated.
    """
    measure = _load_measure_probe()
    source = Path(measure.__file__).read_text()
    baseline = _run_block_keys(source)
    assert "a_row_census" in baseline, baseline

    # (1) A key written at 14 spaces is still SEEN. This is the measured fail-open: the
    #     indent-filtered cut returned unregistered=[] over exactly this mutation.
    reindented = source.replace('            "a_row_census":',
                                '              "a_row_census":', 1)
    assert reindented != source, "the emitter's a_row_census line is no longer at 12 spaces"
    assert "a_row_census" in _run_block_keys(reindented), (
        "a run-block key that is merely re-indented became invisible to the scan — which is "
        "the fail-open that lets an unregistered measurement key reach the V12 exemption")

    # (2) A SPREAD inside the run block REFUSES rather than reporting "no new key".
    spread = source.replace('        "run": {',
                            '        "run": {**{"e6_receipt": 1},', 1)
    assert spread != source
    try:
        _run_block_keys(spread)
    except AssertionError as exc:
        assert "SPREAD" in str(exc) or "cannot read" in str(exc), exc
    else:  # pragma: no cover - the assertion below is the failure
        raise AssertionError(
            "a `**spread` inside the run block was expanded or ignored instead of refused — "
            "the keys it carries are invisible, so this arm would certify a set it never read")

    # (3) A SECOND run-block literal is ambiguous and refuses.
    doubled = source + "\n_OTHER = {\"run\": {\"e6_receipt\": 1}}\n"
    try:
        _run_block_keys(doubled)
    except AssertionError as exc:
        assert "exactly ONE" in str(exc), exc
    else:  # pragma: no cover
        raise AssertionError(
            "a second `run` dict literal did not refuse — the scan would then pick one "
            "arbitrarily and could certify the emitter against the wrong block")


def test_the_blocker_record_was_refreshed_with_the_log_it_covers():
    """`checked_at` older than the log it judges is the same decay, one level up.

    V12's states are a committed snapshot, so the snapshot can itself go stale —
    a blocker closing after the read makes the gate say "verified <old date>"
    while the row's cause is gone. The cheapest honest bound needs no network:
    the record must have been read no earlier than the newest SCORED log was
    generated, i.e. the two were refreshed together. V12 then reports the read
    time on its OK line, so the residual (a blocker closing between that read
    and today) is visible rather than silent (#10537 review P2).
    """
    states = cvc.load_blocker_states(_REPO / cvc.BLOCKER_STATES_DEFAULT)
    scored = sorted((_REPO / "docs/evidence/7949-capstone").glob(
        "capstone-measured-*.log"))
    assert len(scored) == 1, [p.name for p in scored]
    generated = re.search(r"^# generated: (\S+)$", scored[0].read_text(),
                          re.MULTILINE)
    assert generated, scored[0].name
    checked = states["_checked_at"]
    # ⛔ COMPARE INSTANTS, NOT STRINGS (#10537 review P2). A lexical `>=` accepts
    # any text that sorts late, so `"zzz-not-a-timestamp"` satisfied this test
    # while the gate printed it on the OK line as a verification time. The
    # loader now refuses an unparseable stamp (exit 2); this comparison is what
    # makes the freshness BOUND a bound.
    assert _instant(checked) >= _instant(generated.group(1)), (
        f"the blocker-state record was read at {checked}, BEFORE the scored log "
        f"was generated at {generated.group(1)} — the two describe different "
        "trees; refresh and re-measure together")

# ── V5's step ACCOUNTING (#10215) ────────────────────────────────────────────
#
# V5 required all EIGHT steps unconditionally, and S2.3 has no work whenever the
# S2 map types every candidate (`_collect_classify_items` collects only
# missing/unclassified kinds), so no run of any corpus could satisfy it. The
# restatement keeps the gate strong by requiring every step to be ACCOUNTED FOR:
# the seven unconditional observed, and the conditional one either observed or
# witnessed IDLE — with the conditional set read from the FROZEN record, never
# from the log, so conditionality cannot be self-declared.

REAL_RECORD = "docs/evidence/7949-capstone/preregistration.json"


def _idle_green(rec: dict, *, artifact: str = REAL_RECORD,
                state: str = "idle",
                basis: str = "flag ON, no activity, no failure marker") -> dict:
    """A GREEN record whose S2.3 is accounted conditional instead of observed."""
    _green(rec)
    required = [s for s in cvc.STEPS if s != "S2.3"]
    rec["run"]["steps_observed"] = list(required)
    rec["run"]["steps_required"] = list(required)
    rec["run"]["steps_conditional"] = [
        {"step": "S2.3", "state": state, "basis": basis}]
    rec["prereg"]["artifact"] = artifact
    return rec


def test_the_frozen_record_really_declares_s2_3_conditional():
    """The fixture the rest of this section leans on — pinned, so a record edit reds HERE."""
    declared, why = cvc._record_conditional(_REPO, HEAD, REAL_RECORD)
    assert declared == {"S2.3"}, (declared, why)


def test_a_conditional_step_witnessed_idle_does_not_red_the_gate():
    """S2.3 idle + the record declaring it conditional = an honest, complete accounting."""
    rec = _idle_green(_record())
    findings = cvc.check(rec, repo=_REPO, require_green=False)
    assert not findings, findings.render()


def test_a_conditional_step_the_record_does_not_declare_is_a_finding():
    """A log may not promote a step to conditional on its own authority.

    `e5-rescore.json` is a committed record carrying no `steps` block, so the
    declaration the log relies on does not exist where the gate reads it.
    """
    rec = _idle_green(_record(),
                      artifact="docs/evidence/7949-capstone/e5-rescore.json")
    codes = _codes(rec)
    assert "V5" in codes, codes
    assert any("conditional" in m for m in _messages(rec)), _messages(rec)


def test_a_log_may_not_read_the_conditional_set_out_of_a_file_of_its_CHOOSING():
    """#10215 review P1 — the artifact path is PINNED, not taken from the log.

    `_record_conditional` used to `git show <sha>:<artifact>` with `artifact` read
    verbatim from the log, and demanded only a `steps.conditional` list of the
    blob — so a hand-edited log (this gate's stated threat model) could name any
    committed JSON, declare `S3` conditional inside it, and drop `S3` out of
    `steps_required` while the gate reported nothing. `e5-rescore.json` is a
    committed sibling record, so it is exactly the reachable wrong target; the
    refusal must be about the PATH even when the file it names would satisfy the
    comparison.
    """
    declared, why = cvc._record_conditional(
        _REPO, HEAD, "docs/evidence/7949-capstone/e5-rescore.json")
    assert declared is None, "a non-record artifact must not be readable as the record"
    assert "preregistration.json" in why and "any other file" in why, why


def test_an_artifact_named_with_a_DIFFERENT_spelling_is_refused_too():
    """The pin is normalised, so `./docs/…` or a backslash path is not a way round it."""
    for spelling in ("./docs/evidence/7949-capstone/preregistration.json",
                     "docs\\evidence\\7949-capstone\\preregistration.json"):
        assert cvc._record_conditional(_REPO, HEAD, spelling)[0] == {"S2.3"}, spelling
    assert cvc._record_conditional(
        _REPO, HEAD,
        "docs/evidence/7949-capstone/../7949-capstone/e1-e2.log")[0] is None


def test_a_conditional_step_called_OBSERVED_without_the_observation_is_a_finding():
    """#10215 review P2 — `observed` is the strongest claim, so it needs the fact.

    `state` was only checked for membership in the vocabulary, so a log could
    account S2.3 as `"observed"` while `steps_observed` (the pass's own
    observation set) omitted it — the one claim that should need the most
    evidence needed none.
    """
    rec = _idle_green(_record(), state="observed")
    assert "S2.3" not in rec["run"]["steps_observed"]
    codes = _codes(rec)
    assert "V5" in codes, codes
    assert any("absent from the run's own" in m for m in _messages(rec)), _messages(rec)


def test_an_idle_claim_with_no_basis_is_a_finding():
    """`{step, state: idle}` alone is a claim; the basis is the run's own evidence."""
    rec = _idle_green(_record(), basis="")
    assert "V5" in _codes(rec)


def test_an_unknown_conditional_state_is_a_finding():
    rec = _idle_green(_record(), state="skipped")
    assert "V5" in _codes(rec)


def test_a_step_dropped_from_both_lists_is_a_finding():
    """The silent-drop shape: not required, not conditional, simply absent."""
    _green(rec := _record())
    rec["run"]["steps_observed"] = [s for s in cvc.STEPS if s != "S2.3"]
    rec["run"]["steps_required"] = [s for s in cvc.STEPS if s != "S2.3"]
    codes = _codes(rec)
    assert "V5" in codes, codes
    assert any("neither observed-required nor declared conditional" in m
               for m in _messages(rec)), _messages(rec)


def test_a_step_declared_both_required_and_conditional_is_a_finding():
    """Conditionality is not an escape hatch for a step that did not run."""
    rec = _idle_green(_record())
    rec["run"]["steps_required"] = list(cvc.STEPS)
    rec["run"]["steps_observed"] = [s for s in cvc.STEPS if s != "S2.3"]
    codes = _codes(rec)
    assert "V5" in codes, codes
    assert any("BOTH required and conditional" in m for m in _messages(rec)), _messages(rec)


def test_a_conditional_step_that_is_observed_is_accounted_as_observed():
    """A pass that DID run needs no idle claim — observed outranks it.

    DISCRIMINATING on purpose, and the basis is deliberately EMPTY: that same record
    without the observation is a finding (`test_an_idle_claim_with_no_basis_is_a_finding`),
    so the only thing keeping this one green is the `step in observed` precedence. Delete
    that branch and this test reds instead of passing for a reason nobody pinned.
    """
    rec = _idle_green(_record(), basis="")
    rec["run"]["steps_observed"] = list(cvc.STEPS)
    findings = cvc.check(rec, repo=_REPO, require_green=False)
    assert not findings, findings.render()


def test_a_non_string_step_id_is_a_finding_not_a_traceback():
    """A malformed log must REFUSE, not crash: `', '.join` on an int raised TypeError,
    i.e. exit 1 on a traceback — indistinguishable from a real refusal (V3/V8's class)."""
    rec = _idle_green(_record())
    rec["run"]["steps_required"] = [1, *rec["run"]["steps_required"]]
    codes = _codes(rec)
    assert "V5" in codes, codes
    assert any("not step ids" in m for m in _messages(rec)), _messages(rec)


def test_a_required_step_still_missing_reds_alongside_a_conditional_one():
    """The restatement must not soften the SEVEN that really are unconditional."""
    rec = _idle_green(_record())
    rec["run"]["steps_observed"] = [s for s in rec["run"]["steps_required"]
                                    if s != "S2.2"]
    codes = _codes(rec)
    assert "V5" in codes, codes
    assert any("steps not observed in the run: S2.2" in m
               for m in _messages(rec)), _messages(rec)


# ── the probe's idle witness and the conditional step gate (#10215) ──────────


def _idle_block_result(**over) -> dict:
    """The extractor's own return with the classify pass ENABLED and idle.

    Carries a POSITIVE candidate count on the receipt's own witness
    (``stats['step_witness']['map']['items']``), because an idle claim is only
    honest where there WERE candidates the map typed — an empty candidate list
    skips the pass's ``try`` entirely and leaves the same empty block (#10215
    review P2). Pass ``map_items={}`` to build that no-candidates shape.
    """
    over.setdefault("stats", {
        **_extractor_result()["stats"],
        "step_witness": {"map": {"items": {"entities": 4, "events": 1,
                                             "points": 2}}},
    })
    return _extractor_result(
        classify_later={"enabled": True, "s2": {}, "union": {}}, **over)


def test_an_enabled_pass_with_no_activity_and_no_failure_is_idle():
    """The positive state the gate needs: enabled, no work, and NOT a fail-open crash."""
    idle = probe.observe_idle(_idle_block_result())
    assert set(idle) == {"S2.3"}, idle
    assert "EMPTY ITEM SET" in idle["S2.3"], idle
    # the basis states the count it actually read, never a remembered one
    assert "7 candidate(s)" in idle["S2.3"], idle


def test_a_pass_with_NO_candidates_is_not_claimed_idle():
    """⛔ #10215 review P2 — `if classify_later and embed_list:` means an EMPTY
    embed list skips the pass's `try` too, and leaves the identical
    `enabled=true`/`s2={}`/`union={}` shape with no error marker. Without the
    candidate count the witness would write *"the map had already typed every
    candidate"* over a run that had no candidates at all — a false fact in a
    verdict's evidence.
    """
    no_candidates = _idle_block_result(stats={
        **_extractor_result()["stats"],
        "step_witness": {"map": {"items": {}}}})
    assert probe.observe_idle(no_candidates) == {}
    # and with no witness block at all there is no count to read: same refusal
    no_witness = _extractor_result(
        classify_later={"enabled": True, "s2": {}, "union": {}})
    assert probe.observe_idle(no_witness) == {}


def test_a_flag_off_pass_is_not_idle():
    """The flag was off — the pass was never asked to run, so nothing was idled."""
    assert probe.observe_idle(
        _extractor_result(classify_later={"enabled": False, "s2": {},
                                          "union": {}})) == {}


def test_a_pass_that_did_work_is_not_idle():
    assert probe.observe_idle(_extractor_result()) == {}


def test_a_failed_classify_pass_is_not_idle():
    """⛔ The whole reason idle needs a WITNESS: the fail-open `except` leaves the SAME
    empty counters as an idle pass, so without the error surface a crash would read as
    'nothing to do' and V5's restatement would hand it a GREEN."""
    crashed = _idle_block_result(
        errors=["classify(S2) failed: RuntimeError: boom"])
    assert probe.observe_idle(crashed) == {}
    # the raw string rides `diagnostics` on the real receipt (`errors` carries the
    # human headline) — both counted, because either alone can be the one present
    crashed_diag = _idle_block_result(
        diagnostics=["classify(union) failed: TimeoutError: slow"])
    assert probe.observe_idle(crashed_diag) == {}


def test_the_idle_witness_reads_the_receipt_sub_key_the_9116_seam_forwards():
    """The shipped caller hands back `stats` only; the pass surface rides
    `stats['step_witness']` (#9116), so an idle claim can be made off the receipt."""
    receipt = _receipt(stats={
        **_receipt()["stats"],
        "step_witness": {"classify_later": {"enabled": True, "s2": {}, "union": {}},
                         "map": {"items": {"entities": 4}},
                         "vet": {"enabled": True, "s2": {"kept": 3}, "union": {}}}})
    idle = probe.observe_idle(receipt)
    assert set(idle) == {"S2.3"}, idle


def test_declared_conditional_reads_only_a_well_formed_record():
    assert probe.declared_conditional({}) == ({}, "")
    declared, why = probe.declared_conditional(
        {"steps": {"conditional": [{"step": "S2.3", "condition": "x"}]}})
    assert set(declared) == {"S2.3"} and why == ""
    # malformed declarations REFUSE rather than degrading to "all eight required"
    for broken in ({"steps": []},
                   {"steps": {"conditional": "S2.3"}},
                   {"steps": {"conditional": [{"nope": 1}]}},
                   {"steps": {"conditional": [{"step": "S4"}]}}):
        declared, why = probe.declared_conditional(broken)
        assert declared == {} and why, broken


def test_a_conditional_step_g5_can_witness_idle_passes_the_gate(tmp_path, monkeypatch):
    """END TO END: 7 observed + S2.3 witnessed idle + a record declaring it conditional
    emits a COMPLETED table whose step accounting V5 accepts — and the SAME receipt with
    a failed classify pass is refused."""
    import tortoise.sdk as sdk_mod

    corpus = tmp_path / "corpus.json"
    corpus.write_text(json.dumps([{"role": "user", "content": "hello"}]))
    _read_prereg_ok(monkeypatch, _frozen_prereg(
        corpus={"sha256": probe.corpus_sha256(corpus), "items": 1},
        steps={"unconditional": [s for s in cvc.STEPS if s != "S2.3"],
               "conditional": [{"step": "S2.3", "condition": "the map typed "
                                "everything", "idle_evidence": "enabled, no "
                                "activity, no failure", "evidence_issue": 10215}]}))
    monkeypatch.setattr(probe, "backend_is_searchable", lambda: (True, ""))
    monkeypatch.setattr(probe, "model_key_present", lambda: (True, ""))

    # the pipeline surfaces `observe_steps` reads, plus the idle classify block.
    # The receipt is built by the REAL seam (`_seam_receipt`), because G5 reads
    # `stats['step_witness']` — a seamless fixture would refuse as the #9116
    # INSTRUMENT gap before the conditional-step arm is ever reached.
    surfaces = {"classify_later": {"enabled": True, "s2": {}, "union": {}}}

    class _FakeSDK:
        def _capture_session(self, _turns, session_id=None):
            return _seam_receipt(**surfaces)

    monkeypatch.setattr(sdk_mod, "TortoiseSDK", _FakeSDK)
    out = tmp_path / "completed.log"
    code = probe.main(["--prereg", HEAD, "--corpus", str(corpus),
                       "--out", str(out)])
    assert code == 0, (code, out.read_text()[:2000])
    run = cvc.extract_block(out.read_text())["run"]
    assert run["steps_required"] == [s for s in cvc.STEPS if s != "S2.3"]
    assert run["steps_conditional"] == [
        {"step": "S2.3", "state": "idle",
         "basis": next(iter(probe.observe_idle(_seam_receipt(**surfaces)).values()))}]
    assert run["status"] == "COMPLETED"
    # ...and the gate accepts the accounting it just emitted, against the REAL record
    rec = cvc.extract_block(out.read_text())
    _green(rec)
    rec["run"] = dict(run)
    rec["prereg"] = dict(rec["prereg"], sha=HEAD, status="OK", artifact=REAL_RECORD)
    rec["rows"][0].update(verdict="GREEN", evidence_kind="measurement",
                          numerator=31, denominator=50, blocked_by=None,
                          corpus_sha256="a" * 64)
    rec["corpus"] = {"path": "corpus.json", "sha256": "a" * 64, "turns": 50}
    # ONLY the step half is under test here: the emitted rows cite a tmp_path
    # artifact and carry the run's own corpus digest, so V4/V7/V8 rightly red on
    # this fixture — a V5 finding is what must NOT appear.
    codes = [code for code, _w, _m in
             cvc.check(rec, repo=_REPO, require_green=False).items]
    assert "V5" not in codes, codes


def test_g5_refuses_when_the_conditional_pass_FAILED_instead_of_idling(
        tmp_path, monkeypatch):
    """The fail-open arm: present surface, empty counters, and a failure marker — refused."""
    import tortoise.sdk as sdk_mod

    corpus = tmp_path / "corpus.json"
    corpus.write_text(json.dumps([{"role": "user", "content": "hello"}]))
    _read_prereg_ok(monkeypatch, _frozen_prereg(
        corpus={"sha256": probe.corpus_sha256(corpus), "items": 1},
        steps={"unconditional": [s for s in cvc.STEPS if s != "S2.3"],
               "conditional": [{"step": "S2.3", "condition": "c",
                                "idle_evidence": "e", "evidence_issue": 10215}]}))
    monkeypatch.setattr(probe, "backend_is_searchable", lambda: (True, ""))
    monkeypatch.setattr(probe, "model_key_present", lambda: (True, ""))

    class _FakeSDK:
        def _capture_session(self, _turns, session_id=None):
            receipt = _seam_receipt(
                classify_later={"enabled": True, "s2": {}, "union": {}})
            receipt["errors"] = ["classify(S2) failed: RuntimeError: boom"]
            return receipt

    monkeypatch.setattr(sdk_mod, "TortoiseSDK", _FakeSDK)
    out = tmp_path / "failed-classify.log"
    code = probe.main(["--prereg", HEAD, "--corpus", str(corpus),
                       "--out", str(out)])
    assert code == 5, code
    reason = cvc.extract_block(out.read_text())["run"]["reason"]
    assert "S2.3" in reason, reason
    # the CAUSE is named, not the union of possibilities (#9823's distinction)
    assert "failure marker for it IS present" in reason, reason


def test_g5_refuses_a_conditional_step_whose_surface_is_absent(tmp_path, monkeypatch):
    """An absent surface is the #9116 INSTRUMENT gap — never a claim that the pass idled."""
    import tortoise.sdk as sdk_mod

    corpus = tmp_path / "corpus.json"
    corpus.write_text(json.dumps([{"role": "user", "content": "hello"}]))
    _read_prereg_ok(monkeypatch, _frozen_prereg(
        corpus={"sha256": probe.corpus_sha256(corpus), "items": 1},
        steps={"unconditional": [s for s in cvc.STEPS if s != "S2.3"],
               "conditional": [{"step": "S2.3", "condition": "c",
                                "idle_evidence": "e", "evidence_issue": 10215}]}))
    monkeypatch.setattr(probe, "backend_is_searchable", lambda: (True, ""))
    monkeypatch.setattr(probe, "model_key_present", lambda: (True, ""))

    class _FakeSDK:
        def _capture_session(self, _turns, session_id=None):
            return _receipt(search={"found": []}, payload={"points": []},
                            vet={"enabled": True, "s2": {"kept": 3}})

    monkeypatch.setattr(sdk_mod, "TortoiseSDK", _FakeSDK)
    out = tmp_path / "absent-classify.log"
    code = probe.main(["--prereg", HEAD, "--corpus", str(corpus),
                       "--out", str(out)])
    assert code == 5, code
    reason = cvc.extract_block(out.read_text())["run"]["reason"]
    assert "#9116" in reason and "INSTRUMENT gap" in reason, reason


def test_g5_refuses_a_malformed_step_declaration(tmp_path, monkeypatch):
    """A record whose `steps` block cannot be read must not silently mean 'all eight'.

    ⛔ And it must be refused WITHOUT spending a pass (#10215 review). The
    declaration lives in the FROZEN RECORD, so the extraction's outcome cannot
    change the answer — but this arm used to run the real `TortoiseSDK`, refuse
    at G5 only after G4 had returned, and therefore answer **4** (the pipeline
    refusal) on any machine where the pass raised or carried no `stats.llm`
    instead of **5**. That is not hypothetical: it red exactly like this on
    `pi-runner-vm-2` while passing on another runner, which is a verdict that
    depends on the box, not on the record.

    The exploding SDK is the lever, not decoration: it makes "no pass was spent"
    an assertion. Pre-fix the raise is caught by G4 and answers 4; post-fix the
    refusal happens above G4 and the fake is never constructed.
    """
    import tortoise.sdk as sdk_mod

    corpus = tmp_path / "corpus.json"
    corpus.write_text(json.dumps([{"role": "user", "content": "hello"}]))
    _read_prereg_ok(monkeypatch, _frozen_prereg(
        corpus={"sha256": probe.corpus_sha256(corpus), "items": 1},
        steps={"conditional": "S2.3"}))
    monkeypatch.setattr(probe, "backend_is_searchable", lambda: (True, ""))
    monkeypatch.setattr(probe, "model_key_present", lambda: (True, ""))

    class _ExplodingSDK:
        def __init__(self):
            raise AssertionError(
                "the malformed declaration was refused AFTER a pass was spent")

    monkeypatch.setattr(sdk_mod, "TortoiseSDK", _ExplodingSDK)
    out = tmp_path / "malformed-steps.log"
    code = probe.main(["--prereg", HEAD, "--corpus", str(corpus),
                       "--out", str(out)])
    assert code == 5, code
    reason = cvc.extract_block(out.read_text())["run"]["reason"]
    assert "step declaration is unreadable" in reason, reason
    assert "BEFORE the pass" in reason, reason


def test_the_sixth_capstone_row_is_RECOGNISED_and_does_NOT_gate_the_close():
    """`E6` is a capstone row the scorer must ACCEPT, and one the epic does NOT close on (`#11673`).

    The two halves, and which constant carries which is the whole finding:

    * RECOGNISED — before this, a table carrying an `E6` row was refused as *"not an E1–E5 or A1–A5
      criterion"*, so the pre-registration's own §8 precondition (its add-commit strictly earlier
      than any `E6` scored log) could never be exercised, because no `E6` log could exist;
    * NOT CLOSING — `#7949`'s recorded close condition is the FIVE-row sentence (*"Close this epic
      only when **E1–E5** all have evidence attached to this issue"*), and §3.7 records the
      precedent `E6` follows: the `A`-rows were *"registered here, before any `A`-row run is
      scored … registered, measured, reported, **not closing**"*. An interim revision of the tool
      grew a `CLOSING_CRITERIA = (*CRITERIA, "E6")` and made `V9` run over six rows; that was
      reverted, and the arms below are the NON-VACUITY proof it is gone: a five-GREEN table with NO
      `E6` row IS closeable (it was refused pre-fix), and a RED `E6` row does NOT block the close;
    * NOT IN `CRITERIA` — that constant is the rows every TABLE must structurally carry (`V2`), and
      the tables predating the sixth row are frozen evidence whose bytes §7 item 2 forbids revising
      in place. Demanding `E6` of them would permanently red the bundle's own structural pin on two
      artifacts nobody may edit.

    ⚠️ The consequence is stated rather than implied: an epic CAN close 5-of-5 with `E6` red. That is
    the recorded rule, not an oversight — promoting a row into the closing set is a re-registration
    (`V2`'s row set, `V9`'s `5/5` and §3.1 all change), which is the owner's call, not a lane's.
    """
    assert "E6" in cvc.RECOGNISED_CRITERIA
    assert "E6" not in cvc.CRITERIA
    assert cvc.CRITERIA == ("E1", "E2", "E3", "E4", "E5")
    # ⛔ There is ONE closing set and it is `CRITERIA`. Pinned by absence so a second constant
    # cannot come back and silently re-widen the epic's close (#11673 review round 1).
    assert not hasattr(cvc, "CLOSING_CRITERIA"), (
        "a second closing set re-opens the divergence between #7949's recorded close condition "
        "and V9; the close is CRITERIA")
    rec = _record()
    rec["rows"].append(dict(rec["rows"][4], criterion="E6"))
    msgs = _messages(rec)
    assert not any("not an E1–E5, A1–A5 or E6 criterion" in m for m in msgs), msgs
    assert not any("row is MISSING" in m for m in msgs), msgs
    # …and it is held to the DECIDED-ONCE rule as a recognised row: two `E6` rows are a finding.
    rec["rows"].append(dict(rec["rows"][4], criterion="E6"))
    assert any("2 rows" in m and "decided once" in m for m in _messages(rec))

    # ⛔ THE CLOSE, AND ITS NON-VACUITY. Five GREEN rows and no `E6` row IS the epic's close:
    # `--require-green` reports no `V9` finding. This arm IS the evidence the six-row
    # `CLOSING_CRITERIA` is gone — against it, this same fixture raised `V9` for the absent row.
    five_green = _record()
    for row in five_green["rows"]:
        row["verdict"] = "GREEN"
    assert [r["criterion"] for r in five_green["rows"]] == list(cvc.CRITERIA)
    assert "V9" not in _codes(five_green, require_green=True), (
        _codes(five_green, require_green=True))
    # …and a RED `E6` beside five GREEN rows does NOT block the close either: `E6` is reported,
    # never the bar. ⛔ NOT "the same record closes": `_record()`'s rows stay UNPREREGISTERED with
    # no evidence, so this fixture still reports V5/V10 and exits non-zero — the claim here is
    # about `V9`'s subject (the row SET), and saying more would assert an outcome the assert below
    # does not measure.
    red_six = _record()
    for row in red_six["rows"]:
        row["verdict"] = "GREEN"
    red_six["rows"].append(dict(red_six["rows"][4], criterion="E6", verdict="RED"))
    assert "V9" not in _codes(red_six, require_green=True), (
        _codes(red_six, require_green=True))
    # The arm is not vacuous in the OTHER direction either: a RED member OF THE CLOSING SET does
    # refuse the close, so `V9` is still load-bearing.
    red_core = _record()
    for row in red_core["rows"]:
        row["verdict"] = "GREEN"
    red_core["rows"][0]["verdict"] = "RED"
    assert "V9" in _codes(red_core, require_green=True), (
        _codes(red_core, require_green=True))


def test_the_soundness_line_reports_the_two_facts_separately(capsys):
    """REGRESSION (`#11673` review round 1, finding 2): the OK line printed a TAUTOLOGY.

    It read ``{len(CRITERIA)}/{len(CRITERIA)} rows carry an evidence artifact + sha``. That ratio
    could only ever print `5/5` — it proved nothing while reading as a computed count — and on a
    table that legitimately carries MORE rows than the closing set (an `A`-row, or the now-recognised
    `E6`) it also UNDERSTATED what the gate had just checked. The two facts are now reported apart:
    how many rows the TABLE carried, and how many rows `V2` requires.

    Measured on the shipped table. ⚠️ It is NOT measured on a six-row table, and that is stated
    rather than glossed: `V6` requires a row's `evidence` log to carry a row for that criterion, and
    no shipped log carries `E6`/`A*` (that missing producer is `#11695`), so a structurally clean
    six-row table cannot be built from the committed artifacts.

    Non-vacuity: the pre-fix line over THIS table reads ``5/5 rows carry an evidence artifact + sha``
    — so `"5 row(s) carry"` and `"all 5 rows V2 requires are present"` both fail there, and pass only
    once the two facts are separate.
    """
    assert cvc.main([str(LOG), "--repo", str(_REPO)]) == 0
    out = capsys.readouterr().out
    assert "5 row(s) carry an evidence artifact" in out, out
    assert f"all {len(cvc.CRITERIA)} rows V2 requires are present" in out, out
    # …and the tautology's shape is gone: no `N/N rows carry` anywhere on the line.
    sound = [ln for ln in out.splitlines() if "structurally sound" in ln]
    assert len(sound) == 1, sound
    assert "5/5 rows carry" not in sound[0], sound[0]


# ── #13800: every git probe is BOUNDED, and an expiry is a VERDICT ───────────
#
# The failure this section pins was not a wrong verdict, it was a missing one.
# Ten tests in this file build a record around a deliberately unresolvable sha
# (`"a"*40`); `_resolves` shells `git cat-file -e`, and in a `blob:none` partial
# clone proving ABSENCE costs ~85 s of git CPU (85.1 s measured, against 0.008 s
# for a present sha in the same checkout). Ten of those walked past this file's
# `pytest-timeout` budget and reported `Failed: Timeout (>300.0s)` — ten reds
# that named no citation, on a tree whose citations were all correct.
#
# So the properties that matter are: a probe carries a clock, an expiry is
# indistinguishable from a failed invocation at the call sites (never a raised
# exception, never a hang), and the answer to one question is asked once.
def test_a_probe_that_runs_out_of_clock_is_a_FAILED_invocation_not_a_raise(
        monkeypatch):
    """Expiry is `rc 124`, the shell's `timeout(1)` convention — not an exception.

    Every caller reads `returncode`, so this is what keeps the change from
    being an API break: `_resolves` maps it to "not in this object DB" and
    `_is_ancestor` to its existing "cannot answer" arm.
    """
    seen: dict[str, object] = {}

    def _expire(argv, **kwargs):
        seen["timeout"] = kwargs.get("timeout")
        raise subprocess.TimeoutExpired(argv, kwargs.get("timeout"))

    monkeypatch.setattr(cvc.subprocess, "run", _expire)
    proc = cvc._git(_REPO, "cat-file", "-e", "a" * 40 + "^{commit}")
    assert proc.returncode == 124, proc
    assert seen["timeout"] == cvc.GIT_TIMEOUT, seen
    assert "exceeded" in proc.stderr, proc.stderr


def test_an_expired_object_probe_reads_as_ABSENT(monkeypatch):
    """The documented reading of an expiry: the sha is not in this object DB.

    Deliberate: a full clone answers `False` for an absent sha in milliseconds,
    so `False` is the verdict the same question earns — and it keeps ONE return
    type, so no caller learns a third state (all three call sites read
    truthiness, so a `None` would have flowed through unchanged; the reason is
    the type, not the plumbing). The cost is that an expiry looks like absence
    AT THE CALL SITES, which is why the messages below a probe name the clock
    (#13800 review P2).
    """

    def _expire(argv, **kwargs):
        raise subprocess.TimeoutExpired(argv, kwargs.get("timeout"))

    monkeypatch.setattr(cvc.subprocess, "run", _expire)
    cvc._clear_git_memos()
    assert cvc._resolves(_REPO, "2" * 40) is False


def test_every_git_call_carries_a_bound_and_the_blob_read_gets_the_wider_one(
        monkeypatch):
    """No probe may be unbounded, and the ONE network read is bounded wider.

    The object probes are local lookups (8 ms on this repo); `git show
    <sha>:<path>` in a partial clone lazy-FETCHES the blob, so it gets its own
    bound rather than being squeezed into the local-lookup budget.
    """
    seen: list[tuple[list[str], object]] = []

    def _capture(argv, **kwargs):
        seen.append((list(argv), kwargs.get("timeout")))
        return subprocess.CompletedProcess(argv, 1, "", "")

    monkeypatch.setattr(cvc.subprocess, "run", _capture)
    cvc._clear_git_memos()
    cvc._is_git_repo(_REPO)
    cvc._resolves(_REPO, "1" * 40)
    cvc._is_ancestor(_REPO, "1" * 40, "2" * 40)
    cvc._record_conditional(_REPO, "3" * 40, cvc.RECORD_ARTIFACT)
    assert seen, "no git call reached the runner — the pins below would be vacuous"
    assert all(bound is not None for _argv, bound in seen), seen
    blob = [bound for argv, bound in seen if argv[1:2] == ["show"]]
    assert blob == [cvc.BLOB_TIMEOUT], seen
    assert all(bound == cvc.GIT_TIMEOUT
               for argv, bound in seen if argv[1:2] != ["show"]), seen


def test_the_object_existence_answer_is_asked_ONCE_per_checkout_and_sha(
        monkeypatch):
    """Five rows share one `head`; the probe must not pay five times.

    Non-vacuity: without the memo the same question is shelled out once per
    CALL, so the count below is 1 only when the answer is reused.
    """
    calls: list[list[str]] = []

    def _count(argv, **kwargs):
        calls.append(list(argv))
        return subprocess.CompletedProcess(argv, 1, "", "")

    monkeypatch.setattr(cvc.subprocess, "run", _count)
    cvc._clear_git_memos()
    assert cvc._resolves(_REPO, "e" * 40) is False
    assert cvc._resolves(_REPO, "e" * 40) is False
    assert len(calls) == 1, calls
    # …and the memo is per (checkout, sha), not per sha: a second sha and a
    # second checkout are separate questions.
    assert cvc._resolves(_REPO, "f" * 40) is False
    assert cvc._resolves(_REPO / "elsewhere", "e" * 40) is False
    assert len(calls) == 3, calls


def test_an_expired_ancestry_probe_is_UNKNOWN_not_a_PREDATES_finding(
        tmp_path, monkeypatch):
    """A merge-base that runs out of clock must not accuse the evidence.

    This is the same false accusation `_is_ancestor`'s 128/None arm exists to
    prevent, reached by the clock instead of by a missing object: reading an
    expiry as "not an ancestor" would print five `V5 — evidence PREDATES the
    pre-registration` findings about a pair this checkout could not answer
    about. The reason string must also stop claiming "not in this object DB",
    which both operands here disprove.
    """
    repo, parent, child = _ancestry_pair(tmp_path)
    rec = _record()
    _green(rec)
    rec["prereg"]["sha"] = child
    for row in rec["rows"]:
        row["sha"] = parent
    real_git = cvc._git

    def _expire_merge_base(repo_path, *args, timeout=cvc.GIT_TIMEOUT):
        if args[:1] == ("merge-base",):
            return subprocess.CompletedProcess(
                ["git", *args], 124, "", "git merge-base exceeded 15s")
        return real_git(repo_path, *args, timeout=timeout)

    monkeypatch.setattr(cvc, "_git", _expire_merge_base)
    cvc._clear_git_memos()
    findings = cvc.check(rec, repo=repo, require_green=False)
    codes = [code for code, _w, _m in findings.items]
    assert "V5" not in codes, findings.render()
    assert "PREDATES" not in findings.render()
    reasons = [why for _kind, _sha, why in findings.unresolved]
    assert any("merge-base" in why for why in reasons), reasons
    assert not any("not in this object DB" in why for why in reasons), reasons
    # …and it is still only REPORTED by default: `--require-resolvable` is what
    # turns unreported provenance into a finding (V11), exactly as for an
    # unresolvable sha.
    strict = cvc.check(rec, repo=repo, require_green=False,
                       require_resolvable=True)
    assert "V11" in [code for code, _w, _m in strict.items], strict.render()


def test_an_expiry_never_names_a_cause_it_cannot_establish(monkeypatch):
    """Both message sites an expiry reaches must say CLOCK, not "absent".

    `_repo_refusal` and `_record_conditional` are the two places a bounded probe
    reports a reason a lane reads: labelling a wedge "not a git work tree", or a
    slow blob fetch "does not resolve in this checkout", would charge the record
    (or the checkout) with a defect the clock caused — the same class as V5's
    ancestry arm (#13800 review, P1/P2).
    """

    def _expire(argv, **kwargs):
        raise subprocess.TimeoutExpired(argv, kwargs.get("timeout"))

    monkeypatch.setattr(cvc.subprocess, "run", _expire)
    probe = cvc._git(_REPO, "rev-parse", "--is-inside-work-tree")
    assert probe.returncode == 124, probe
    why = cvc._repo_refusal(probe)
    assert "could not answer" in why and "work tree (a wedged git" in why, why
    assert why != "not a git work tree", why
    declared, reason = cvc._record_conditional(
        _REPO, "4" * 40, cvc.RECORD_ARTIFACT)
    assert declared is None
    assert "exceeded" in reason, reason
    # The message may name the usual cause as a POSSIBILITY, never as a finding:
    # proving ABSENCE is the slow case in this same clone (85 s measured), so
    # "slow fetch, not a missing object" would be a claim the clock cannot make.
    assert "is NOT evidence the object is missing" in reason, reason
    assert "does not resolve" not in reason, reason
    # …and the THIRD site: the reason V3 reports for a row whose probe expired.
    # Reading the expiry as plain absence made `main()` advice the reader that a
    # squash merge explains it — a cause, and a remediation, that a wedged git
    # did not establish (#13800 review round 3).
    for sha in ("5" * 40,):
        state = cvc._resolve_state(_REPO, sha)
        assert state == cvc.EXPIRED, state
        why = cvc._resolve_reason(state, sha)
        assert "could not answer" in why and "NOT a finding of absence" in why, why
        assert why != "not in this object DB", why
    assert cvc._resolve_reason(cvc.ABSENT, "5" * 40) == "not in this object DB"


def _pytest_budget() -> int:
    """The configured per-test budget, parsed as TOML (not matched as text).

    #13800 review round 2, P2: a regex could not cross a `[`, so a stanza that
    gained a `filterwarnings` list above `timeout` made the pin report "no
    longer configured" about a config it had simply not read.
    """
    ini = tomllib.loads((_REPO / "pyproject.toml").read_text())
    ini = ini.get("tool", {}).get("pytest", {}).get("ini_options", {})
    assert "timeout" in ini, "the pytest per-test budget is no longer configured"
    budget = ini["timeout"]
    assert isinstance(budget, int), budget
    return budget


def _bounded_probes(monkeypatch, *, object_db_answers: bool,
                    criteria: tuple[str, ...] = cvc.CRITERIA) -> Counter:
    """Every bound ONE `check()` asks for, on an N-GREEN `criteria`-row shape.

    The shape is the worst one this gate can be handed at that cardinality: N
    GREEN rows with DISTINCT shas (the memos are per sha) and a run that
    declares a conditional step (so `_step_accounting` reads the frozen record,
    the ONE blob read). ``criteria`` is a parameter because N is NOT fixed at
    five — the vocabulary V2 accepts is `RECOGNISED_CRITERIA` (11 ids), which is
    the real ceiling (#13800 review round 4).
    """
    bounds: list[float] = []

    def _probe(repo_path, *args, timeout=cvc.GIT_TIMEOUT):
        # `rev-parse` is the WORK-TREE probe: it answers in both shapes, because
        # a wedged work-tree probe short-circuits the row loop and would measure
        # one probe instead of the sum this pin is about.
        if object_db_answers or args[:1] == ("rev-parse",):
            bounds.append(timeout)
            return subprocess.CompletedProcess(["git", *args], 0,
                                               "true\n" if args[:1] == ("rev-parse",) else "",
                                               "")
        bounds.append(timeout)
        return subprocess.CompletedProcess(["git", *args], 124, "", "exceeded")

    monkeypatch.setattr(cvc, "_git", _probe)
    cvc._clear_git_memos()
    rec = _idle_green(_record())
    lead = rec["rows"][0]
    # ⛔ `_green()` greens rows[0] ONLY. Rebuilding the row set as one copy of
    # that row PER CRITERION is what makes this an N/N table — without it the
    # fixture is 1 green + 4 refused, the ancestry arm runs once, and the
    # measured sum proves nothing about the shape the epic actually ships.
    rec["rows"] = [dict(lead, criterion=c) for c in criteria]
    for i, row in enumerate(rec["rows"]):
        row["sha"] = f"{i + 1:040x}"
    assert [r["verdict"] for r in rec["rows"]] == ["GREEN"] * len(criteria), rec["rows"]
    cvc.check(rec, repo=_REPO, require_green=False)
    assert bounds, "no probe reached the runner — the sum below would be vacuous"
    return Counter(bounds)


def test_a_wedged_git_costs_less_than_the_pytest_budget(monkeypatch):
    """The SUM of every bound one `check()` can spend must fit the budget.

    ⛔ Comparing ONE bound to the budget is what the first version of this pin
    did, and it passed with `BLOB_TIMEOUT=250` while five blob reads would have
    cost 1250 s (#13800 review round 3). pytest-timeout kills the TEST, so the
    quantity that has to fit is the sum of the probes one `check()` makes.

    ⛔ AND THE ROW COUNT IS NOT FIVE EITHER (#13800 review round 4): five is
    the required MINIMUM, not the ceiling — `RECOGNISED_CRITERIA` (11 ids) is
    what V2 accepts, and the sum is `(2N + 2) x GIT_TIMEOUT + BLOB_TIMEOUT`, so
    a guard that builds a 5-row table proves the fixture, not the bound. The
    vocabulary-ceiling arm below builds the table the gate actually permits, and
    the bound is derived from `len(RECOGNISED_CRITERIA)` rather than typed in.

    MEASURED, same fixture and runner (this test asserts them):

    | shape | before the memos (`4bd26f535f`, `GIT_TIMEOUT=15`) | this head (`=8`) |
    |---|---|---|
    | 5/5 GREEN, every probe answers (the 5-row shape) | 26 probes / **615 s** | 13 / **156 s** |
    | object DB wedged (the #13800 shape) | 20 / 525 s | 7 / 108 s |
    | the VOCABULARY ceiling (11 GREEN rows) | — | 25 / **252 s** |

    So the sum assertion is RED on the reviewed head — this is a real guard, not
    a restatement. The `Counter` equality per shape is deliberate: it makes the
    ENUMERATION a pinned fact, so a new probe call site (or an un-memoised one)
    reds here with its own count instead of being recounted in a comment.
    """
    budget = _pytest_budget()
    five_rows = _bounded_probes(monkeypatch, object_db_answers=True)
    # 1 work-tree probe (memoised) + 5 distinct row shas + 1 prereg sha (a
    # distinct key) + 5 `merge-base` (one per GREEN row) and the ONE blob read.
    assert five_rows == Counter({cvc.GIT_TIMEOUT: 12, cvc.BLOB_TIMEOUT: 1}), (
        "the enumerated call sites or their bounds changed — re-derive the "
        "count in `GIT_TIMEOUT`'s comment, then this row", dict(five_rows))
    assert sum(b * n for b, n in five_rows.items()) < budget, (
        sum(b * n for b, n in five_rows.items()), dict(five_rows), budget)

    wedged = _bounded_probes(monkeypatch, object_db_answers=False)
    # A row sha that does not resolve SKIPS that row's ancestry probe, so the
    # wedged shape is strictly cheaper — stated as an assertion so a change that
    # makes the cheaper shape the expensive one is visible.
    assert wedged == Counter({cvc.GIT_TIMEOUT: 6, cvc.BLOB_TIMEOUT: 1}), dict(wedged)
    assert sum(b * n for b, n in wedged.items()) < budget, (
        sum(b * n for b, n in wedged.items()), dict(wedged), budget)

    # ⛔ THE CEILING, at the cardinality the gate ACCEPTS (11 recognised ids).
    # This is the arm that reds if the constant is raised "inside the budget" by
    # the five-row arithmetic, and it reds if the vocabulary grows past what the
    # constant can carry — two axes, one assertion.
    rows_max = len(cvc.RECOGNISED_CRITERIA)
    vocabulary = _bounded_probes(monkeypatch, object_db_answers=True,
                                 criteria=cvc.RECOGNISED_CRITERIA)
    assert vocabulary == Counter({cvc.GIT_TIMEOUT: 2 + 2 * rows_max,
                                 cvc.BLOB_TIMEOUT: 1}), (
        "the vocabulary-ceiling enumeration changed — re-derive `GIT_TIMEOUT`'s "
        "comment, then this row", dict(vocabulary))
    worst = (2 + 2 * rows_max) * cvc.GIT_TIMEOUT + cvc.BLOB_TIMEOUT
    assert sum(b * n for b, n in vocabulary.items()) == worst, (
        sum(b * n for b, n in vocabulary.items()), worst)
    assert worst < budget, (
        f"(2 + 2 x {rows_max}) x {cvc.GIT_TIMEOUT} + {cvc.BLOB_TIMEOUT} = {worst} s "
        f"is at or past the {budget} s per-test budget — a table the gate ACCEPTS "
        "can restore `Failed: Timeout`. Lower a bound (or bound the row count).",
        worst, budget)
    assert budget > cvc.GIT_TIMEOUT, (cvc.GIT_TIMEOUT, budget)
    assert budget > cvc.BLOB_TIMEOUT, (cvc.BLOB_TIMEOUT, budget)


def test_the_default_note_does_not_name_a_squash_merge_for_a_clock(tmp_path, monkeypatch,
                                                                  capsys):
    """`main()`'s ONE note is the whole message a DEFAULT run shows.

    A wedged git lands in the same `unresolved` list as a genuinely absent sha,
    and the note used to assert the benign cause — *"expected after a squash
    merge"* — plus a remediation, for both. The three sites that RENDER a reason
    had been fixed; `main()` discards `why` (`for kind, _p, _w in unresolved`) and
    printed past them, so the one string the shipped invocation shows still named
    a cause the clock had not established (#13800 review round 4, P2).

    Both arms, so this cannot pass by naming the clock unconditionally.
    """
    def _expire(repo_path, *args, timeout=cvc.GIT_TIMEOUT):
        return subprocess.CompletedProcess(["git", *args], 124, "", "exceeded")

    log = tmp_path / "expired.log"
    log.write_text(f"{cvc.BEGIN}\n{json.dumps(_record())}\n{cvc.END}\n")
    monkeypatch.setattr(cvc, "_git", _expire)
    cvc._clear_git_memos()
    assert cvc.main([str(log), "--repo", str(_REPO)]) == 0
    out = capsys.readouterr().out
    assert "expected after a squash merge" not in out, out
    assert "did not answer within" in out, out
    assert "NOT a finding of absence" in out, out

    # CONTROL: a genuinely ABSENT sha keeps the benign cause and its remediation.
    absent = _record()
    for row in absent["rows"]:
        row["sha"] = "0" * 40
    absent_log = tmp_path / "absent.log"
    absent_log.write_text(f"{cvc.BEGIN}\n{json.dumps(absent)}\n{cvc.END}\n")
    monkeypatch.undo()
    cvc._clear_git_memos()
    assert cvc.main([str(absent_log), "--repo", str(_REPO)]) == 0
    out = capsys.readouterr().out
    assert "expected after a squash merge" in out, out
    assert "did not answer" not in out, out


def test_the_epic_scopes_verdict_gate_cites_resolve_where_they_say():
    """`02-scope.md`'s F1 row cites this gate twice — the site round 2 MISSED.

    Inserting the bounded-`_git` block moved `_step_accounting` and
    `RECOGNISED_CRITERIA`'s refusal loop; the re-derivation re-pointed
    `E1-E5-PROOFS.md`, `04-plan.md` and `03-test-design.md`, and skipped this
    document because it is not in `_BUNDLE_DOCS`, so no sweep reads its numbers
    (#13800 review round 3, P1). Pinned here so the next insertion cannot
    re-stale it silently: the paragraph must carry the numbers, and each number
    must land on the statement it names.
    """
    text = (_REPO / "docs/epics/2026-11-04-7949-extractor-v4-capstone"
            "/02-scope.md").read_text()
    m = re.search(r"`capstone_verdict_check\.py`'s `RECOGNISED_CRITERIA`.*?"
                  r"at `:(\d+)`, refused at the V2 loop `:(\d+)-(\d+)`",
                  text, re.DOTALL)
    assert m is not None, ("the F1 row no longer cites this gate the way this "
                           "pin reads it — re-point the pin, not the document")
    enum_line, lo, hi = (int(g) for g in m.groups())
    lines = (_REPO / "tools/capstone_verdict_check.py").read_text().splitlines()
    assert lines[enum_line - 1].startswith("RECOGNISED_CRITERIA = ("), lines[enum_line - 1]
    assert "for criterion in RECOGNISED_CRITERIA:" in lines[lo - 1], lines[lo - 1]
    assert "if criterion not in RECOGNISED_CRITERIA" in lines[hi - 1], lines[hi - 1]
