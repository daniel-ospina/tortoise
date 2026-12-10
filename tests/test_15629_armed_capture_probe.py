"""``#15629`` — the capture-population probe prints the split its headline depends on.

**What these pins protect.** `docs/evidence/15629-armed-capture/replay.py` exists to
answer one question — does arming the escalate rung re-introduce the audit's spurious
contradictions — and the answer is only true PER POPULATION: the audit's 94 counted
operators (`#14911`) grade 90 of them spurious, while the 37 `graph_only` operators carry
no recorded subject and are paired on the eval's placeholder identity. The first cut of
this probe rendered only the MERGED 131-row table, and a headline read "2 of the 90" off a
number that came entirely from the 37. So the arms below hold the SHAPE of the report
rather than any measured figure:

* the two populations are rendered SEPARATELY, with their sizes DERIVED from the audit
  file — a probe that stopped splitting them, or that replayed a subset, reds here;
* the counters the README reasons about (`written_spurious` rows vs
  `written_spurious_pairs`) are related the way the README says they are — the pair count
  is a DEDUP on `(a, b)`, so it may collapse below the row count and must never exceed it
  — so a claim that the two "disagree" is falsifiable from the artifact;
* `render()` FAILS CLOSED when the split is missing, because two tables of `—` read
  exactly like "this configuration wrote nothing".

Nothing here pins a MEASURED number (caught/written/held): those are a measurement of the
shipped decision path and a better band must be free to improve them without a re-pin.
"""
from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
PROBE = REPO / "docs" / "evidence" / "15629-armed-capture" / "replay.py"
BUNDLE = REPO / "docs" / "evidence" / "15629-armed-capture"
AUDIT = REPO / "docs" / "evidence" / "14911-nand-audit" / "nand-classification.json"


def _load_probe():
    spec = importlib.util.spec_from_file_location("replay_15629", PROBE)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _audit_population() -> dict[str, int]:
    """Rows per (population, class) — DERIVED from the audit, never typed."""
    rows = json.loads(AUDIT.read_text())["operators"]
    counts: dict[str, int] = {}
    for row in rows:
        source = row.get("source", "dispatch")
        key = f"{source}:{row['class']}"
        counts[key] = counts.get(key, 0) + 1
    return counts


def test_the_probe_renders_the_two_populations_apart(tmp_path):
    """⛔ `none` needs no credential, so this arm is deterministic and free."""
    out = tmp_path / "result.json"
    proc = subprocess.run(
        [sys.executable, str(PROBE), "--mechanism", "none", "--json", str(out)],
        cwd=REPO, capture_output=True, text=True, timeout=600)
    assert proc.returncode == 0, proc.stderr[-3000:]

    expected = _audit_population()
    counted = expected.get("dispatch:c", 0) + expected.get("dispatch:a", 0)
    graph_only = expected.get("graph_only:c", 0) + expected.get("graph_only:a", 0)
    assert counted and graph_only, (
        "the audit no longer carries both populations — the split this probe reports "
        f"would be describing one of them: {expected}")

    # ⛔ The two tables come FIRST — membership alone would pass a render that put the
    # merged 131-row table on top, which is the reading the split exists to prevent.
    counted_at = proc.stdout.find("The COUNTED population")
    graph_at = proc.stdout.find("no recorded subject")
    merged_at = proc.stdout.find("BOTH populations merged")
    assert -1 not in (counted_at, graph_at, merged_at), proc.stdout[:2000]
    assert counted_at < graph_at < merged_at, (
        "the merged table must come AFTER both population tables: "
        f"counted={counted_at} graph_only={graph_at} merged={merged_at}")
    assert f"(n={expected['dispatch:c']})" in proc.stdout, (
        "the COUNTED table does not carry the audit's own spurious-row count — the "
        "population the '90 of 94' baseline grades must be visible in the output")
    assert f"(n={expected['graph_only:c']})" in proc.stdout

    result = json.loads(out.read_text())
    assert result["population"]["counted"] == counted
    assert result["population"]["by_class_counted"]["c"] == expected["dispatch:c"]

    # ⛔ THE SPLIT IS THE ARTIFACT, not just the print: every write the probe reports has
    # to be attributable to one of the two populations.
    per_source = result["by_source_class"]["none"]
    assert set(per_source) == {"dispatch", "graph_only"}, sorted(per_source)
    for source in ("dispatch", "graph_only"):
        rows = sum(c.get("rows", 0) for c in per_source[source].values())
        assert rows == (counted if source == "dispatch" else graph_only), (
            f"{source}: the per-population table covers {rows} rows, the audit has "
            f"{counted if source == 'dispatch' else graph_only}")


def test_the_pair_counter_is_a_dedup_of_the_written_rows():
    """The README reasons about rows vs distinct pairs; the relation is DEDUP, not equality.

    ⛔ An earlier cut asserted `pairs == len(rows)` and called it "by construction". It is
    not: `summarise` counts `len({frozenset((a, b))})`, so two written rows with
    byte-identical statements collapse to ONE pair — and the audit population contains
    exactly that shape (`alias-02` appears four times among its class-c rows), so a
    regeneration can legitimately report 2 rows / 1 pair. Equality would then red on
    correct behaviour, and the only repair would be to loosen it.
    """
    result = json.loads((REPO / "docs" / "evidence" / "15629-armed-capture"
                         / "replay-result.json").read_text())
    probe = _load_probe()
    # ⛔ THE COUNTER IS EXERCISED, NOT JUST READ BACK. An earlier cut compared the two
    # fields of the COMMITTED artifact only — which is a fact about that JSON, not about
    # the code: measured, setting `written_spurious_pairs[mech] = 0` in `summarise()`
    # left this arm GREEN, because the artifact on disk still held the old numbers.
    # So the summary is REBUILT here from the artifact's own rows.
    rows_by_mech = {mech: [dict(r, mechanism=mech) for r in result["rows"]
                           if r["mechanism"] == mech]
                    for mech in result["mechanisms"]}
    rebuilt = probe.summarise([r for rows in rows_by_mech.values() for r in rows],
                              list(result["mechanisms"]))
    for mech in result["mechanisms"]:
        rows = rebuilt["written_spurious"][mech]
        pairs = rebuilt["written_spurious_pairs"][mech]
        assert pairs <= len(rows), (
            f"{mech}: {pairs} distinct pairs from {len(rows)} written rows — a dedup "
            "cannot report MORE pairs than it was given rows")
        # The counter is recomputable from the rows it claims to summarise, which is the
        # property that makes it checkable at all.
        assert pairs == len({frozenset((str(r["a"]), str(r["b"]))) for r in rows}), (
            f"{mech}: {pairs} distinct pairs, but the written rows carry "
            f"{len({frozenset((str(r['a']), str(r['b']))) for r in rows})}")
        # …and the committed artifact is what the code produces from those same rows, so
        # the JSON cannot drift from the probe without this reddening.
        assert rebuilt["written_spurious"][mech] == result["written_spurious"][mech], mech
        assert pairs == result["written_spurious_pairs"][mech], mech
        # A write on the COUNTED population is the number the audit's baseline grades,
        # so it must be attributable per source rather than inferred.
        for source in ("dispatch", "graph_only"):
            cell = result["by_source_class"][mech].get(source, {}).get("c", {})
            assert cell.get("nand", 0) + cell.get("supersede", 0) <= len(rows), (
                f"{mech}/{source}: more class-c writes in the per-population cell than "
                "the probe reported as spurious rows")
    # ⛔ `pairs <= len(rows)` IS THE LOOSER HALF, and on the committed artifact alone it
    # reads identically to `pairs == len(rows)`: measured, no mechanism in this run
    # collapses (0/0, 1/1, 4/4), so replacing the dedup set in `summarise()` with
    # `len(written)` left this arm GREEN. The `alias-02` shape the docstring reasons
    # about is not in this run, so the artifact cannot supply the evidence. The pair that
    # DOES discriminate is built here instead — two written rows of the same class-c
    # audit row, i.e. the same `(a, b)` twice — which is exactly what a re-run of one
    # pair looks like on the wire, and asserts the collapse against `summarise()` itself.
    # A raw row count reports 2 and reds here; the dedup reports 1.
    twin = {"class": "c", "subtype": "alias", "tier": 1, "run": "r",
            "verdict": "contradiction", "rung": "nand", "source": "dispatch",
            "doc_id": "doc", "a": "alias-02", "b": "alias-02"}
    collapsed = probe.summarise(
        [dict(twin, mechanism="none", write="nand", doc_id="doc-1"),
         dict(twin, mechanism="none", write="nand", doc_id="doc-2")],
        ["none"])
    assert len(collapsed["written_spurious"]["none"]) == 2, (
        "non-vacuity: the synthetic rows must both be class-c WRITES")
    assert collapsed["written_spurious_pairs"]["none"] == 1, (
        "two written rows carrying the same (a, b) are ONE false contradiction — a pair "
        "counter that reports 2 is counting rows, not pairs")


def test_render_refuses_a_summary_without_the_population_split():
    """⛔ FAIL CLOSED: two tables of `—` read exactly like "wrote nothing"."""
    probe = _load_probe()
    summary = {"mechanisms": ["none"], "by_class": {
        "none": {"c": {"rows": 1, "held": 1}}}, "by_subtype": {"none": {}},
        "by_source": {"none": {}}, "written_spurious": {"none": []},
        "written_spurious_pairs": {"none": 0}}
    with pytest.raises(SystemExit) as exc:
        probe.render(summary)
    assert "REFUSED" in str(exc.value), exc.value


def test_a_bundle_only_diff_selects_this_suite():
    """⛔ THE GUARD MUST RUN ON ITS OWN SUBJECT (#15629 review, advisory A1).

    This file's subject is the committed bundle — `replay.py` and `replay-result.json`.
    ⛔ NOT the README's tables: it QUOTES the figures those two artifacts produce, and no
    arm in this file reads its prose — `README.md` appears in the walk below only as a
    MEMBERSHIP claim (the prefix must reach it), so a hand-edited figure in the prose
    still merges green. `docs/` is a flat `NON_PYTHON_PREFIXES` entry, so before
    the `CORE_ALSO` row every one of those diffs selected NO surface. MEASURED on the
    pre-fix manifest:
    `--changed-files docs/evidence/15629-armed-capture/replay.py` -> `surfaces: []`
    and the probe ABSENT from `test_files`, and the same for `replay-result.json` and
    `README.md`. Every arm in this file therefore ran when someone edited the TEST and
    NEVER when someone edited the artifacts they pin — so a PR that rewrote the
    probe's population split, or hand-edited a number in the committed result, shipped
    with the falsifiers asleep. Same #1349/#3332/#3616 silent-drop class the selector
    closes elsewhere, and the fail-OPEN direction is the worse one here: the probe's
    job is to decide whether the escalate rung ships armed.

    ⛔ THE SUBJECT IS A PREFIX, and the assertion walks EVERY committed file the bundle
    carries rather than one representative — a new artifact added to the bundle is the
    same class again, and a single-file pin would let it in silently. No count is stated
    here: the bundle's size is `git ls-files docs/evidence/15629-armed-capture/`.
    """
    from tools import ci_selection

    manifest = ci_selection.load_manifest()
    subjects = sorted(
        p.relative_to(REPO).as_posix() for p in BUNDLE.rglob("*")
        # `__pycache__` is local bytecode from importing the probe, not part of the
        # bundle and not committed — walking it would assert about a dev-machine artefact.
        if p.is_file() and "__pycache__" not in p.parts)
    # non-vacuity: the walk must actually find the bundle's committed files
    assert {"docs/evidence/15629-armed-capture/replay.py",
            "docs/evidence/15629-armed-capture/replay-result.json",
            "docs/evidence/15629-armed-capture/README.md",
            } <= set(subjects), subjects
    blind = []
    for path in subjects:
        selection = ci_selection.select([path], "pull_request", manifest)
        files = selection.get("test_files")
        selected = files == "ALL" or "test_15629_armed_capture_probe.py" in (files or [])
        if "core" not in (selection.get("surfaces") or []) or not selected:
            blind.append((path, selection.get("surfaces")))
    assert not blind, (
        "a diff to these bundle files selects no surface, so this file's falsifiers "
        f"never run on their own subject: {blind}")
    # ⛔ THE ROW MUST STAY A CLAIM ABOUT THIS BUNDLE, not about `docs/evidence/15629-*`.
    # `CORE_ALSO` matching is `path.startswith()`, so the trailing `/` is what keeps the
    # row off the siblings — and the loop above cannot see that: it walks only the real
    # bundle, which still selects `core` after the slash is dropped. Measured, with the
    # `/` removed: both siblings below select `['core']` and every other arm stays green.
    # Precedent for the arm: `#14691`'s T6 bundle guard (since deleted by `#14948`,
    # #15732),
    # "the row must stay a CLAIM about this bundle, not about `docs/`".
    for sibling in ("docs/evidence/15629-armed-capture-extra/x.json",
                    "docs/evidence/15629-armed-captureX/replay.py"):
        assert ci_selection.select([sibling], "pull_request",
                                   manifest)["surfaces"] == [], (
            f"the 15629 CORE_ALSO row widened to a sibling bundle: {sibling}")
