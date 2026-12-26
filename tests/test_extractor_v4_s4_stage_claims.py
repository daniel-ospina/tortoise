"""#11002 — `run_s4` is REMOVED, and S2.2b-ADD is its relocated successor.

The historical #8500 guard pinned that the live S4 stage could not be deleted
by accident while its gap-filling had no ADD-capable replacement.  `#11002`
relocated that gap-filling into `S2.2b-ADD` (`run_partial_gap_fill`, armed by
default, with verifiable sourcing) and THEN removed `run_s4`.

WHAT THIS PINS NOW
------------------
  * `run_s4` no longer exists in `extractor_v2` (not a function, not in
    `__all__`) and has ZERO call sites in `extract_session_v2`;
  * `render_s4_prompt` / `S4_TMPL*` survive ONLY for the historical
    measurement instrument (`tools/s4_reeemit_tax.py`) — no pipeline path
    calls them;
  * the replacement IS the ADD stage: `run_partial_gap_fill(` is called in
    `extract_session_v2` before `search_graph` (S3), and the stage is armed
    by default (`TORTOISE_PARTIAL_GAP_FILL` unset → ON) and disarmable;
  * the replacement refuses an added point/event whose `quote` is not
    verifiable in the raw source (verifiable sourcing) — behaviourally, with
    a scripted model;
  * the fold's other half still cannot ADD: `check_batch` stays a detector
    (`BATCH_SIGNAL_ALLOW`), `apply_vet` stays removal-only, and classify only
    labels.

The behavioural tests import `tortoise.vet_gate` / `tortoise.extractor_v2`
in-process; none touches the network, the DB or the graph.
"""
from __future__ import annotations

import ast
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
EXTRACTOR = ROOT / "tortoise" / "extractor_v2.py"


def _pipeline_body() -> str:
    source = EXTRACTOR.read_text(encoding="utf-8")
    node = next(
        (n for n in ast.parse(source).body
         if isinstance(n, ast.FunctionDef) and n.name == "extract_session_v2"),
        None)
    assert node is not None, "extract_session_v2 is gone — re-point this guard"
    lines = source.splitlines()
    return "\n".join(lines[node.lineno - 1:node.end_lineno])


def test_run_s4_is_removed_and_never_called():
    """`run_s4` was removed (function + call site) only after the ADD-capable
    replacement landed — the #8500 precondition, discharged by #11002."""
    source = EXTRACTOR.read_text(encoding="utf-8")
    assert "def run_s4(" not in source, "run_s4 still exists in extractor_v2"
    tree = ast.parse(source)
    names = set()
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for tgt in node.targets:
                if isinstance(tgt, ast.Name) and tgt.id == "__all__":
                    try:
                        names = {e.value for e in ast.literal_eval(node.value)}
                    except Exception:
                        names = set()
    assert "run_s4" not in names, "run_s4 is still exported in __all__"
    assert "run_s4(" not in _pipeline_body(), (
        "extract_session_v2 still calls run_s4 — the stage was removed")
    # The retired prompt renderer may survive ONLY for the historical
    # measurement instrument; the pipeline must never reference it.
    assert "render_s4_prompt(" not in _pipeline_body(), (
        "the pipeline still renders the retired S4 prompt")


def test_the_replacement_stage_is_the_add_stage_before_s3():
    """S2.2b-ADD (`run_partial_gap_fill`) is the relocated gap-filler: it is a
    call site in the pipeline and it precedes S3 (`search_graph`) so an added
    candidate goes through identity resolution (§4.4 I1)."""
    body = _pipeline_body()
    assert body.count("run_partial_gap_fill(") == 1, (
        "the replacement ADD stage must have exactly one call site")
    assert body.index("run_partial_gap_fill(") < body.index("search_graph("), (
        "the ADD stage must run BEFORE S3 identity resolution")


def test_the_replacement_stage_is_armed_by_default_and_disarmable(monkeypatch):
    from tortoise import extractor_v2 as v2

    monkeypatch.delenv("TORTOISE_PARTIAL_GAP_FILL", raising=False)
    assert v2._partial_gap_fill_enabled() is True, (
        "after S4's removal the ADD stage is the live gap-filler — it must be "
        "armed by default or the default pipeline loses gap-filling")
    monkeypatch.setenv("TORTOISE_PARTIAL_GAP_FILL", "0")
    assert v2._partial_gap_fill_enabled() is False


def test_an_addition_must_carry_a_verifiable_source_quote(monkeypatch):
    """The replacement adds missing facts WHILE RETAINING VERIFIABLE SOURCES
    (#14936 follow-up): a point whose quote is verbatim in the source merges;
    one whose quote is absent or fabricated is REFUSED."""
    from tortoise import extractor_v2 as v2

    monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
    monkeypatch.delenv("TORTOISE_API_URL", raising=False)
    monkeypatch.setenv("TORTOISE_VET", "0")
    monkeypatch.setenv("TORTOISE_VALUE_GATE", "0")

    conv = [{"role": "user", "content": "The lease expires after thirty seconds."},
            {"role": "assistant", "content": "Noted."}]
    narrative = "The lease expires after thirty seconds."

    def _model(gap_answer):
        class _M:
            last_finish_reason = "stop"

            def complete(self, *, system, user, max_tokens=None):
                if "STORY SUMMARIZER" in system:
                    return narrative
                if "GRAPH MAPPER" in system:
                    return json.dumps({
                        "entities": [],
                        "events": [],
                        "points": [{"content": "The lease is durable.",
                                    "pointKind": "statement"}],
                        "operators": []})
                if "GAP REVIEWER" in system:
                    return json.dumps(gap_answer)
                raise AssertionError(f"unexpected prompt: {system[:60]}")
        return _M()

    good = {"points": [{"content": "The lease expires after thirty seconds.",
                        "pointKind": "statement",
                        "quote": "The lease expires after thirty seconds.",
                        "source_turn_id": 0}]}
    out = v2.extract_session_v2(_model(good), conv)
    contents = [p.get("content") for p in out["embed_list"]["points"]]
    assert "The lease expires after thirty seconds." in contents
    assert out["stats"]["partial_gap_fill"].get("ungrounded_additions") is None

    bad = {"points": [{"content": "A fabricated addition.",
                       "pointKind": "statement",
                       "quote": "this sentence is absent from the conversation"}]}
    out2 = v2.extract_session_v2(_model(bad), conv)
    contents2 = [p.get("content") for p in out2["embed_list"]["points"]]
    assert "A fabricated addition." not in contents2, (
        "an addition whose quote is not verbatim in the source must be refused")
    assert out2["stats"]["partial_gap_fill"].get("ungrounded_additions") >= 1


BATCH_SIGNAL_ALLOW = frozenset({
    "narrative_statements", "candidates", "by_section",
    "coverage_ratio", "coverage_suspect", "partial_gaps",
    # #11534: the PARTIAL-gap detector's report — the segments no candidate
    # accounts for, each with a char span into the narrative. It is a REPORT by
    # the same test the others are: `check_batch` performs no action on it, and
    # nothing in `vet_gate` can emit a candidate. The ACTION it enables lives in
    # a separate stage (`extractor_v2.run_partial_gap_fill`, `TORTOISE_PARTIAL_
    # GAP_FILL`, DEFAULT ON since #11002), which is why the G5 record's "no successor can
    # emit a candidate" universal was reconciled rather than left standing: that
    # stage CAN add, its measured reach is 8/12 point additions and 1/9 operator
    # additions, and the record now states both halves of that.
})
#: `classify_items`' documented return keys. A key carrying ITEMS would make
#: classify a candidate producer — the successor under another name.
CLASSIFY_RETURN_ALLOW = frozenset({"assignments", "stats", "warnings"})


def _signal_violations(keys) -> list[str]:
    """New/missing `check_batch` signals — empty means report-only, as documented."""
    unknown = sorted(set(keys) - BATCH_SIGNAL_ALLOW)
    missing = sorted(BATCH_SIGNAL_ALLOW - set(keys))
    problems: list[str] = []
    if unknown:
        problems.append(
            "`check_batch` gained signal(s) " + ", ".join(unknown) + " — if one "
            "of them is ACTIONABLE (a remedy, not a report), the coverage "
            "detector became a gap-filler and the G5 record must stop saying "
            "no shipped stage can add a missing candidate")
    if missing:
        problems.append(
            "`check_batch` lost signal(s) " + ", ".join(missing) + " — the "
            "record's 'reported, never acted on' coverage claim is about these")
    return problems


def _classify_return_violations(keys) -> list[str]:
    unknown = sorted(set(keys) - CLASSIFY_RETURN_ALLOW)
    return ([
        "`classify_items` now returns " + ", ".join(unknown) + " — a return key "
        "carrying ITEMS makes S2.3 a candidate producer, i.e. the gap-filling "
        "successor the ordering obligation is waiting for. Reconcile the G5 "
        "record and this guard (they currently state classify LABELS only)"
    ] if unknown else [])


def _dict_return_key_sets(source: str, func_name: str) -> list[set[str]]:
    """The constant key-sets of `func_name`'s dict-valued `return` statements.

    Resolved by `ast.walk`, not by the top-level `_function` helper: the
    classifier's entry point is a METHOD on `KindClassifier`, not a module-level
    function. Takes SOURCE so a mutation can be judged without touching disk.
    """
    tree = ast.parse(source)
    fns = [node for node in ast.walk(tree)
           if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
           and node.name == func_name]
    assert fns, f"{func_name}() is gone — re-verify the claim"
    out: list[set[str]] = []
    for fn in fns:
        for node in ast.walk(fn):
            if not isinstance(node, ast.Return) or not isinstance(node.value, ast.Dict):
                continue
            keys = {k.value for k in node.value.keys
                    if isinstance(k, ast.Constant) and isinstance(k.value, str)}
            out.append(keys)
    return out


def _return_dict_key_sets(path: Path, func_name: str) -> list[set[str]]:
    return _dict_return_key_sets(path.read_text(encoding="utf-8"), func_name)


def test_vet_coverage_is_a_detector_and_cannot_gap_fill():
    """S2.2 VET is the design's named successor half. Measured: its COVERAGE
    signal REPORTS, and only fires in the degenerate zero-candidate case — it
    cannot emit the item a gap is missing. Pinned behaviourally, because the
    record's claim is about what the gate can DO, not about a docstring.

    Extends `tests/test_vet_gate_5005.py::test_coverage_suspect_only_on_the_
    unambiguous_loss`, which owns the narrative-less direction; the genuinely
    new half here is the PARTIAL-coverage case (it must NOT fire) and the
    `points`/`events` sections.
    """
    from tortoise import vet_gate as vg

    empty = {"entities": [], "points": [], "events": [], "operators": []}
    batch = vg.check_batch(empty, "One thing. Two things.")
    assert not _signal_violations(batch), "; ".join(_signal_violations(batch))
    assert batch["coverage_suspect"] is True, (
        "the degenerate case (prose in, nothing out) must still be reported — "
        "if even this stopped firing, VET would detect nothing at all and the "
        "record's 'only DETECTS' claim would overstate it"
    )

    # Non-vacuity: partial coverage does NOT fire — `coverage_suspect` is a
    # definite-loss signal, not a threshold. A `True` here would mean the gate
    # claims a loss on every imperfect batch (a different, unmeasured claim).
    partial = vg.check_batch(
        {"entities": [{"name": "the plan doc", "kind": "core:other"}],
         "points": [], "events": [], "operators": []},
        "One thing. Two things.")
    assert partial["coverage_suspect"] is False, (
        "coverage_suspect must stay the unambiguous zero-candidate signal; a "
        "partial batch firing it would be an unmeasured threshold claim"
    )
    assert partial["coverage_ratio"] is not None, (
        "the coverage RATIO is the reported signal — it must be present for the "
        "hand review the detector exists to serve"
    )


def test_apply_vet_cannot_emit_an_item():
    """The removal-only half, pinned as a SET relation over a prior-LESS list so
    it cannot pass vacuously: with no `prior` handed in, `apply_vet` may drop
    items, never introduce one.

    Scoped to `prior=None` deliberately — that is the only configuration in
    which the subset relation holds. The function's ONE append path is Rule 4's
    Layer-1 entity RESTORE, which needs a `prior` removal pool; the second half
    below pins what that restore may add (an entity an EARLIER pass discarded,
    never a candidate the narrative yielded). The record's conclusion survives
    because of exactly that: a restore cannot fire from a coverage gap, since it
    needs a surviving candidate to reference the name.

    Extends `tests/test_vet_gate_5005.py::test_apply_vet_removes_only_explicit_
    discard` (nothing dropped AND nothing added for KEEP/NOOP/MERGE/no-decision)
    and `::test_cross_pass_reference_restores_entity_and_payload_validates` (the
    restore leg, owned there) rather than re-asserting either.
    """
    from tortoise import vet_gate as vg

    def texts(el):
        return [(section, vg._item_text(section, item))
                for section, _i, item in vg._iter_items(el)]

    el = {
        "entities": [{"name": "plan doc", "kind": "core:other"},
                     {"name": "the roadmap", "kind": "core:other"}],
        "points": [{"content": "the plan doc is stale", "pointKind": "statement",
                    "about_entities": ["plan doc"]}],
        "events": [], "operators": [],
    }
    before = texts(el)
    kept, _w = vg.apply_vet(el, {})
    assert set(texts(kept)) <= set(before), (
        "`apply_vet` introduced an item with no verdict and NO `prior` — the "
        "gate is not removal-only any more, so it CAN gap-fill and the G5 "
        "record's successor claim is false"
    )
    assert set(texts(kept)) == set(before), (
        "with NO decisions nothing may be dropped (fail-open) — otherwise the "
        "subset assertion above is not about additions"
    )

    # Non-vacuity: a real DISCARD must SHRINK the set, or the subset relation
    # could hold because apply_vet does nothing at all.
    discards = {vg._item_id("points", i, item): {"outcome": vg.DISCARD}
                for i, item in enumerate(el["points"])}
    shrunk, _w2 = vg.apply_vet(el, discards)
    assert len(texts(shrunk)) < len(before), (
        "the DISCARD fixture must remove something, or this test proves nothing "
        "about apply_vet's removal half"
    )

    # The ONE permitted addition: Rule 4's restore from `prior`. It re-emits an
    # entity an EARLIER pass discarded, because a SURVIVING candidate references
    # it — which is why the record's "no shipped stage can emit a candidate a
    # coverage check found missing" survives: the restored item comes from the
    # removal pool, not from the narrative.
    restored_item = {"name": "pytest", "kind": "core:tool"}
    refs = {
        "entities": [{"name": "the plan doc", "kind": "core:other"}],
        "points": [{"content": "pytest is slow", "pointKind": "statement",
                    "about_entities": ["pytest"]}],
        "events": [], "operators": [],
    }
    refs_before = texts(refs)
    with_prior, prior_warnings = vg.apply_vet(
        refs, {}, prior={"removed_entities": {"pytest": restored_item}})
    added = set(texts(with_prior)) - set(refs_before)
    assert added == {("entities", vg._item_text("entities", restored_item))}, (
        "a prior-carrying apply_vet may add EXACTLY the restored item and "
        f"nothing else — it added {sorted(added)}. An addition sourced from "
        "anywhere but `prior` is the gap-filling successor the G5 record says "
        "does not exist"
    )
    assert any("restored" in w for w in prior_warnings), (
        "the restore must be REPORTED, or it is an invisible emission")

    # …and it cannot conjure the name: with a pool that removed something ELSE
    # the same reference adds nothing, because the restore reads `prior`'s
    # entity entries, never the narrative. (The pool is non-empty so the
    # early-return branch is not what is being measured.)
    empty_pool, empty_warnings = vg.apply_vet(
        refs, {},
        prior={"removed_texts": {"some earlier discarded point"},
               "removed_entities": {}})
    assert set(texts(empty_pool)) <= set(refs_before), (
        "the restore sourced an item from a pool that never held it — it is "
        "reading something other than the earlier pass's removals, i.e. it "
        "can gap-fill from the narrative")
    assert any("cannot be restored" in w for w in empty_warnings), (
        "an unrestorable reference must be reported rather than silently "
        "dropped or silently invented")


def test_classify_labels_and_never_adds_items():
    """S2.3 CLASSIFY is the fold's other named half. Measured: it returns KIND
    ASSIGNMENTS for ids that already exist, and the write-back edits items in
    place — it produces no candidate. That is what makes 'the fold's stages are
    present' different from 'the successor landed'.
    """
    from tortoise import extractor_v2 as v2

    key_sets = _return_dict_key_sets(
        ROOT / "tortoise" / "kind_classifier.py", "classify_items")
    assert key_sets, "`classify_items` has no dict-valued return to inspect"
    for keys in key_sets:
        problems = _classify_return_violations(keys)
        assert not problems, "; ".join(problems)

    el = {"entities": [{"name": "plan doc", "kind": "core:plan"}],
          "points": [], "events": [], "operators": []}
    item = el["entities"][0]
    key = f"{v2._classify_item_id('entities', item)}#0"
    out = v2._apply_classify_kinds(el, {key: {"kind": "core:other"}})
    assert out is el, (
        "`_apply_classify_kinds` must write back IN PLACE — a copy could "
        "silently diverge from the list the pipeline merges"
    )
    lengths = {s: len(out.get(s) or []) for s in ("entities", "points", "events")}
    assert lengths == {"entities": 1, "points": 0, "events": 0}, (
        "the classify write-back changed the item COUNT — it is labelling, not "
        f"candidate production: {lengths}"
    )
    assert item["kind"] == "core:other", (
        "the non-vacuity half: the assignment must actually LAND, or the "
        "count assertion above holds because the function does nothing"
    )


