"""#14911 — the layered eval's own claims, pinned to its own artifacts.

WHY THIS FILE EXISTS. `docs/evidence/14911-layered-eval/REPORT.md` reports 36
threshold verdicts, a NAND recall against a baseline, two alias numbers and a cost,
and every one of them is a claim about a committed artifact. Prose has no compiler:
nothing would redden if a scorer rule drifted from the pre-registration, if a
"1.0" became a vacuous pass over an empty population, or if the report quoted a
number the artifacts no longer contain.

Each test names the mutation that reds it. Every one settles from committed files
only — no DB, no docker, no model, no network — and the bundle root is resolved from
this file, so a moved bundle reds loudly instead of pinning nothing.

⛔ Several tests pin a FAILING measurement. That is deliberate: #14911's most
valuable output is the tiers that fail, and a fix that flips one should red here and
force the report and the numbers to move together.
"""

from __future__ import annotations

import importlib.util
import json
import re
import subprocess

import pytest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
BUNDLE = REPO / "docs" / "evidence" / "14911-layered-eval"


def _module(name: str = "score_tiers"):
    path = BUNDLE / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"e14911_{name}", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _corpus() -> dict:
    return json.loads((BUNDLE / "corpus" / "corpus.json").read_text())


def _packs() -> dict:
    return json.loads((BUNDLE / "corpus" / "packs.json").read_text())


def _score() -> dict:
    return json.loads((BUNDLE / "out" / "scores.json").read_text())


def _report() -> str:
    return (BUNDLE / "REPORT.md").read_text()


# ── synthetic artifacts (the shape `run_tiers.py` commits) ──────────────────

def artifact(entities=(), links=(), points=(), tax=None, tax_series=None,
             probes=None, expanded=None) -> dict:
    """A minimal tier artifact: entities, entity→entity links, points, counts.

    `links` are (predicate, src_id, dst_id); every link is emitted from BOTH
    endpoints' walks, which is what the real door does, so a test that passes here
    is not passing on a one-sided fixture.
    """
    index = {e["id"]: e for e in entities}
    neighbours: dict = {}
    for eid in index:
        neighbours[eid] = {"walk": {"ok": True, "reply": {
            "entity": {"id": eid, "name": index[eid]["name"],
                       "type": index[eid].get("layer", "Object").capitalize(),
                       "objectKind": index[eid].get("kind", "")},
            "connected": {"objects": [], "subjects": [], "points": []}}}}
    for pred, src, dst in links:
        for me, other in ((src, dst), (dst, src)):
            row = {"id": other, "name": index.get(other, {}).get("name", ""),
                   "_relationship": pred, "_from": src, "_to": dst}
            layer = "subjects" if index.get(other, {}).get("layer") == "subject" else "objects"
            neighbours[me]["walk"]["reply"]["connected"][layer].append(row)
    tax = tax or {}
    return {
        "graph": "t14911_test_x",
        "ok": True,
        "entities": [{"id": e["id"], "name": e["name"],
                      "kind": e.get("kind", ""), "layer": e.get("layer", "object")}
                     for e in entities],
        "neighbours": neighbours,
        "receipts": [{"ok": True, "result": {"points": [
            {"id": p["id"], "text": p["text"], "kind": "statement"} for p in points]}}],
        "expanded": expanded or {},
        "probes": probes or {},
        "taxonomy_final": tax,
        "taxonomy_series": tax_series or [tax],
        "overview_sections": {"taxonomy": tax},
    }


PROFILE = {"id": "test", "families": {
    "hasPart": {"declared": None, "accept": ["hasPart", "IMPL"]},
    "opposes": {"declared": None, "accept": ["NAND"]}}}


def tier(expect: dict, name: str = "T-x") -> dict:
    return {"tier": name, "expect": expect,
            "docs": [{"doc_id": "d1", "turns": [{"role": "user",
                                                 "content": "the corpus text"}]}]}


# ── the two guards that decide where a write can land ──────────────────────

def test_live_v5_is_refused_by_name():
    """Reddens if someone relaxes the URI guard: a lane default URI is `live-v5`."""
    module = _module("run_tiers")
    assert module.refusable_uri("docker://:@127.0.0.1:6379/live-v5")
    assert module.refusable_uri("bolt://host:6379/live_v5")


def test_a_private_lane_uri_is_not_refused():
    """The FALSE BLOCK. A lane's URI ends in `tortoise_test_matrix`; the per-tier
    graph is passed as `graph_name=`. A prefix rule applied to the URI would refuse
    every correct lane, which is why the prefix lives on `graph_name()` only."""
    module = _module("run_tiers")
    assert module.refusable_uri(
        "docker://:@127.0.0.1:16416/tortoise_test_matrix") is None


def test_per_tier_graph_name_carries_the_prefix():
    """Reddens if the isolation prefix is dropped from the graph this runner mints."""
    module = _module("run_tiers")
    name = module.graph_name("Product Strategy", "T-same-name-different-parent")
    assert name.startswith("t14911_")
    assert re.fullmatch(r"t14911_[a-z0-9_]+", name)


def test_freshness_refusal_raises_on_content_and_on_an_unmeasured_section():
    """Reddens if the guard stops refusing a populated graph, or if an ABSENT
    taxonomy section starts counting as 'measured empty'."""
    module = _module("run_tiers")
    empty = {"taxonomy": {"Point": 0, "Object": 0, "Subject": 0, "Event": 0, "Source": 0},
             "structure": {"total": 0}, "status": {"connected": True}}
    module.refuse_if_not_fresh(empty, "t14911_x")

    populated = json.loads(json.dumps(empty))
    populated["taxonomy"]["Point"] = 3
    try:
        module.refuse_if_not_fresh(populated, "t14911_x")
    except SystemExit as exc:
        assert "NOT FRESH" in str(exc)
    else:                                              # pragma: no cover
        raise AssertionError("a populated graph was accepted as fresh")

    unmeasured = {"taxonomy": {}, "structure": {}, "status": {"connected": True}}
    try:
        module.refuse_if_not_fresh(unmeasured, "t14911_x")
    except SystemExit as exc:
        assert "no measurement" in str(exc)
    else:                                              # pragma: no cover
        raise AssertionError("an unmeasured graph was accepted as fresh")


# ── the matching rules the pre-registration fixed ─────────────────────────

def test_entity_match_is_exact_after_normalisation_with_no_fuzzy_band():
    """Reddens if a fuzzy band is reintroduced (it would score a near-miss as a hit,
    which is how a precision number gets manufactured)."""
    module = _module()
    assert module.names_match("The Tortoise", "tortoise.")
    assert module.names_match("memory re-injection", "memory re injection")
    assert not module.names_match("login", "login feature")
    assert not module.names_match("Tortoise", "Tortoise Cloud")


def test_the_hyphen_fold_only_joins_spellings_of_one_string():
    module = _module()
    assert module.norm_hyphen("hot-region compaction") == module.norm_hyphen(
        "hot region compaction")
    assert module.norm_hyphen("red") != module.norm_hyphen("blue")


def test_a_statement_needle_ignores_function_words_but_not_content():
    """Reddens if the scorer goes back to substring matching, which paired the
    mitigation needle with nothing and reported a landed mitigation as absent."""
    module = _module()
    point = "Slow onboarding causes customer churn: every account that reached value renewed"
    assert module.says(point, "slow onboarding causes the churn")
    assert not module.says(point, "slow onboarding causes price rises")


def test_a_raw_transcript_turn_is_not_a_claim_point():
    """Reddens if episodic turns are allowed to satisfy a statement needle: the turn
    carries no operator, so resolving to it reported a NAND that exists as absent."""
    module = _module()
    assert module.is_episodic_turn("nand-01_t1", "[assistant] We will use red.")
    assert module.is_episodic_turn("x", "  [user] hello")
    assert not module.is_episodic_turn(
        "pt_1", "Red was believed to be the right dashboard palette")


def test_an_episodic_turn_never_satisfies_a_declared_pair():
    """The end-to-end form of the two tests above, through `score_tier`."""
    module = _module()
    art = artifact(
        points=[{"id": "nand-01_t1", "text": "[assistant] We will use red for the palette."},
                {"id": "nand-01_t2", "text": "[assistant] On reflection, blue is the right palette."}])
    score = module.score_tier(
        tier({"nand_pairs": [{"a_contains": "we will use red for the palette",
                              "a_any": [["red", "palette"]],
                              "b_contains": "blue is the right palette",
                              "b_any": [["blue", "palette"]]}]}),
        art, PROFILE)
    assert score["measured"]["nand_recall"] == 0.0
    assert score["measured"]["nand_unresolved"] == 1
    assert score["nand_pairs"][0]["a_turn_only"] is True


# ── the cosine baseline, and what it is allowed to claim ──────────────────

def test_token_cosine_is_high_on_both_a_paraphrase_and_a_negation():
    """Pins the baseline's OWN claim: similarity does not separate 'X is' from
    'X is not'. If a future change makes this test fail, the comparison the issue
    asks for has changed shape and the report must say so."""
    module = _module()
    paraphrase = module.token_cosine("the dashboard palette is red",
                                     "the dashboard palette is red and blue")
    negation = module.token_cosine("the dashboard palette is red",
                                   "the dashboard palette is not red")
    assert paraphrase > 0.6 and negation > 0.6
    # …and the reversal in the corpus, which a threshold at 0.80 misses entirely
    assert module.token_cosine("we will use red for the dashboard palette",
                               "on reflection blue is the right palette for the dashboard") < 0.8


def test_best_threshold_is_the_baselines_upper_bound_not_a_pre_registered_number():
    module = _module()
    pairs = [{"similarity": 0.9, "positive": True},
             {"similarity": 0.85, "positive": False},
             {"similarity": 0.2, "positive": False}]
    best = module.best_threshold_accuracy(pairs)
    # The sweep reports the best achievable recall subject to ZERO false positives —
    # here recall 1.0 at tau 0.90, the point that separates the positive from the
    # nearer negative. It is an upper bound, and this test pins that it is found.
    assert best["recall"] == 1.0 and best["false_positives"] == 0
    assert 0.85 < best["tau"] <= 0.90

    # …and when no tau catches the positive without flagging a negative, the same
    # sweep must report the ZERO-FP arm with recall 0.0 — never a threshold that
    # buys recall by mis-flagging a paraphrase
    unseparable = [{"similarity": 0.70, "positive": True},
                   {"similarity": 0.85, "positive": False},
                   {"similarity": 0.90, "positive": False}]
    worst = module.best_threshold_accuracy(unseparable)
    assert worst["recall"] == 0.0 and worst["false_positives"] == 0
    assert 0.90 < worst["tau"] <= 0.95   # ties break to the MOST conservative tau


# ── the metrics that were vacuous in earlier cuts, and must never be again ──

def test_a_related_edge_does_not_satisfy_hasPart():
    """The #14691 T6 collapse: `team -> role` landed as `related`. Crediting it would
    score the failure as a success."""
    module = _module()
    art = artifact(
        entities=[{"id": "a", "name": "Tortoise", "kind": "product"},
                  {"id": "b", "name": "memory re-injection", "kind": "feature"}],
        links=[("related", "a", "b")])
    score = module.score_tier(
        tier({"entities": [{"role": "product", "names": ["Tortoise"]},
                           {"role": "feature", "names": ["memory re-injection"]}],
              "relations": [{"subject": "Tortoise", "object": "memory re-injection",
                             "family": "hasPart"}]}), art, PROFILE)
    assert score["measured"]["relation_recall"] == 0.0
    assert score["relations"][0]["found"] is False


def test_a_reversed_edge_is_reported_reversed_not_as_a_plain_miss():
    """Pins the orientation axis the real run turned up (a `hasPart` written
    feature->product). The pre-registered number stays the directional one; the
    orientation-agnostic number exists so a miss can be read correctly."""
    module = _module()
    art = artifact(
        entities=[{"id": "a", "name": "Tortoise", "kind": "product"},
                  {"id": "b", "name": "the graph", "kind": "architecture"}],
        links=[("hasPart", "b", "a")])
    score = module.score_tier(
        tier({"entities": [{"role": "product", "names": ["Tortoise"]},
                           {"role": "feature", "names": ["the graph"]}],
              "relations": [{"subject": "Tortoise", "object": "the graph",
                             "family": "hasPart"}]}), art, PROFILE)
    assert score["measured"]["relation_recall"] == 0.0
    assert score["measured"]["relation_recall_orientation_agnostic"] == 1.0
    assert score["measured"]["relation_reversed"] == 1


def test_reuse_requires_the_entity_to_exist():
    """Reddens on the vacuous pass: `len(ids)=0 <= max_entities` reported 'reused,
    not re-created' about an entity the graph never had."""
    module = _module()
    art = artifact()
    score = module.score_tier(
        tier({"reuse": [{"role": "product", "names": ["Tortoise"], "max_entities": 1}]}),
        art, PROFILE)
    assert score["measured"]["reuse_ok"] == 0.0


def test_alias_merge_requires_every_surface_form_to_resolve():
    """Reddens if one entity plus an unaddressable second spelling starts scoring as
    a merge — the lossy merge the real run produced."""
    module = _module()
    art = artifact(entities=[{"id": "a", "name": "Acme", "kind": "customer"}])
    score = module.score_tier(
        tier({"alias_groups": [{"role": "org", "names": ["Acme", "Acme Corp"]}]}),
        art, PROFILE)
    assert score["measured"]["alias_merge_accuracy"] == 0.0
    assert score["measured"]["alias_surface_form_coverage"] == 0.5
    assert score["alias_groups"][0]["distinct_entities"] == 1


def test_over_merge_gate_is_unmeasured_when_it_was_never_exercised():
    """The hard gate. A 0 with an unresolved side is the absence of a test."""
    module = _module()
    art = artifact(entities=[{"id": "a", "name": "Alpha", "kind": "product"},
                             {"id": "b", "name": "Beta", "kind": "product"}])
    score = module.score_tier(
        tier({"must_stay_distinct": [{"name": "login", "parent_a": "Alpha",
                                      "parent_b": "Beta"}]},
             "T-same-name-different-parent"), art, PROFILE)
    assert score["measured"]["over_merge_unresolved"] == 1
    rows = module.apply_thresholds([score])
    gate = [r for r in rows if r["metric"] == "over_merge_count"]
    assert gate and gate[0]["verdict"] == "UNMEASURED"


def test_over_merge_gate_passes_when_two_parent_scoped_features_are_distinct():
    module = _module()
    art = artifact(
        entities=[{"id": "a", "name": "Alpha", "kind": "product"},
                  {"id": "b", "name": "Beta", "kind": "product"},
                  {"id": "la", "name": "Alpha's magic-link login", "kind": "feature"},
                  {"id": "lb", "name": "Beta's SSO-only login", "kind": "feature"}],
        links=[("hasPart", "a", "la"), ("hasPart", "b", "lb")])
    score = module.score_tier(
        tier({"must_stay_distinct": [{"name": "login", "parent_a": "Alpha",
                                      "parent_b": "Beta"}]},
             "T-same-name-different-parent"), art, PROFILE)
    assert score["measured"]["over_merge_count"] == 0
    assert score["measured"]["over_merge_unresolved"] == 0
    gate = [r for r in module.apply_thresholds([score]) if r["metric"] == "over_merge_count"]
    assert gate[0]["verdict"] == "PASS"


def test_minutiae_is_unmeasured_when_the_tier_created_no_entities():
    """0/0 read as 0.0 was a PASS about a test that never ran."""
    module = _module()
    score = module.score_tier(tier({"non_entities": ["build #812", "TICKET-4471"]}),
                              artifact(), PROFILE)
    assert "minutiae_as_node_rate" not in score["measured"]
    assert any("minutiae_as_node_rate" in row for row in score["unmeasured"])


def test_noop_invariance_reads_the_taxonomy_series_not_a_self_report():
    module = _module()
    art = artifact(tax={"Point": 5, "Object": 1, "Subject": 0, "Event": 2, "Source": 2},
                   tax_series=[{"Point": 3, "Object": 1, "Subject": 0, "Event": 1, "Source": 1},
                               {"Point": 5, "Object": 1, "Subject": 0, "Event": 2, "Source": 2}])
    score = module.score_tier(
        tier({"noop": {"kind": "invariance", "restated_doc": "d2"}}), art, PROFILE)
    assert score["noop"]["delta"]["Point"] == 2
    assert score["measured"]["noop_correct"] == 0.0


# ── the corpus and the packs ──────────────────────────────────────────────

ISSUE_TIERS = {
    "T-easy", "T-cross-sentence", "T-cross-paragraph", "T-cross-document", "T-alias",
    "T-same-name-different-parent", "T-portfolio-reuse", "T-nand", "T-mitigation",
    "T-noop", "T-enrich", "T-evidence-ordering", "T-minutiae",
}


def test_corpus_carries_every_tier_the_issue_names_with_ground_truth():
    corpus = _corpus()
    tiers = {t["tier"]: t for t in corpus["tiers"]}
    assert set(tiers) == ISSUE_TIERS
    for name, spec in tiers.items():
        assert spec.get("expect"), f"{name} has no declared ground truth"
        assert spec.get("docs"), f"{name} has no document"
        for doc in spec["docs"]:
            assert doc.get("turns"), f"{name}/{doc.get('doc_id')} has no turns"


def test_the_negative_tiers_are_present_as_negatives():
    """A set that only rewards recall measures nothing. These four are the ones that
    can PASS while the mechanism is wrong, so they must carry real declarations."""
    tiers = {t["tier"]: t for t in _corpus()["tiers"]}
    assert tiers["T-same-name-different-parent"]["expect"]["must_stay_distinct"]
    assert tiers["T-minutiae"]["expect"]["non_entities"]
    assert tiers["T-noop"]["expect"]["noop"]
    assert tiers["T-enrich"]["expect"]["enrich"]


def test_two_pack_profiles_and_one_is_an_explicit_empty_set():
    profiles = {p["id"]: p for p in _packs()["profiles"]}
    assert len(profiles) >= 2
    assert profiles["core"]["packs"] == []
    assert profiles["product-strategy"]["packs"][0]["namespace"] == "product-strategy"
    assert profiles["product-strategy"]["families"]["hasPart"]["declared"] == "contains"


def test_no_fixture_names_live_v5_and_no_script_bakes_a_credential():
    """Reddens if a fixture starts pointing at the production graph, or if a
    credential literal is committed. The refusal itself is pinned BEHAVIOURALLY by
    `test_live_v5_is_refused_by_name` — scanning prose for a keyword would red on a
    docstring that merely explains the guard, which is not a defect."""
    for path in (BUNDLE / "corpus").glob("*.json"):
        for line in path.read_text().splitlines():
            if "live-v5" in line or "live_v5" in line:
                assert re.search(r"never|refus|forbid", line, re.I), \
                    f"{path.name} names the production graph without refusing it: {line.strip()[:80]}"
    for path in (BUNDLE / "run_tiers.py", BUNDLE / "score_tiers.py",
                 BUNDLE / "run.sh", *((BUNDLE / "corpus").glob("*.json"))):
        text = path.read_text()
        assert not re.search(r"(sk-[A-Za-z0-9]{12,}|ghp_[A-Za-z0-9]{20,}|eyJ[A-Za-z0-9_-]{20,})", text), \
            f"{path.name} appears to carry a credential literal"


# ── the recorded run, and the report that quotes it ──────────────────────

def test_every_artifact_was_written_to_its_own_prefixed_graph():
    for path in (BUNDLE / "out").glob("tier-*.json"):
        art = json.loads(path.read_text())
        assert art["graph"].startswith("t14911_"), path.name
        assert art["graph"] == f"t14911_{art['profile'].replace('-', '_')}_" \
                               f"{art['tier'].lower().replace('-', '_')}", path.name


def test_the_run_covers_thirteen_tiers_on_two_profiles():
    artifacts = [json.loads(p.read_text()) for p in (BUNDLE / "out").glob("tier-*.json")]
    pairs = {(a["profile"], a["tier"]) for a in artifacts}
    assert len({p for p, _ in pairs}) == 2
    assert len({t for _, t in pairs}) == len(ISSUE_TIERS)
    assert len(pairs) == 2 * len(ISSUE_TIERS)


def test_verdicts_are_a_closed_set_and_an_unmeasured_metric_never_reads_as_a_pass():
    for row in _score()["thresholds"]:
        assert row["verdict"] in {"PASS", "FAIL", "UNMEASURED"}
        if row["value"] is None:
            assert row["verdict"] == "UNMEASURED", row


def test_the_bars_are_the_ones_the_preregistration_fixed():
    """⛔ A PRE-REGISTRATION IS ONLY ONE IF A BAR CANNOT MOVE AFTER THE RESULTS.

    `score_tiers.THRESHOLDS` is a hand transcription of `PREREGISTRATION.md` §3, and it
    was graded by NOTHING: the purity arm pins `out/scores.json`, which is regenerable
    from the same commit — so a bar retuned after seeing the numbers, with the artifact
    regenerated beside it, passed every other arm in this file. This reds on that, in
    either direction: a bar moved in `score_tiers.py` and a bar moved in the written
    pre-registration both land here.

    Only the NUMBER, the TIER and the OPERATOR are compared. The metric is spelled in
    prose in §3 (`mechanism recall − cosine best-τ recall`) and as a key in THRESHOLDS
    (`nand_minus_cosine_best`); a comparison of those two spellings would grade a
    naming convention, not the pre-registered bar.
    """
    module = _module()
    prereg = (BUNDLE / "PREREGISTRATION.md").read_text()
    section = prereg.split("## 3. Pre-registered thresholds", 1)
    assert len(section) == 2, (
        "PREREGISTRATION.md no longer carries the `## 3. Pre-registered thresholds` "
        "heading this arm reads — the table it grades has moved, so fix the anchor rather "
        "than letting the arm grade an empty population")
    table = section[1].split("### 3.1", 1)[0]

    fixed: dict[int, tuple[str, str, float]] = {}
    for line in table.splitlines():
        m = re.match(r"^\|\s*(\d+)\s*\|\s*([^|]+?)\s*\|[^|]*\|\s*([^|]+?)\s*\|\s*$", line)
        if not m:
            continue
        ref = int(m.group(1))
        if ref > 18:
            # 19 is the all-tier precision row and 20–23 are the conditional JEV rows and
            # the cost ceiling: none of them is a per-tier numeric bar, so none is
            # transcribed into THRESHOLDS. They are graded where they are applied.
            continue
        flat = m.group(3).replace("*", "").replace("`", "").strip()
        for glyph, op in (("\u2265", ">="), ("\u2264", "<="), ("==", "==")):
            if glyph in flat:
                number = re.search(r"[-+]?\d+(?:\.\d+)?", flat[flat.index(glyph):])
                assert number is not None, f"§3 row {ref} states no figure: {m.group(3)!r}"
                fixed[ref] = (m.group(2), op, float(number.group(0)))
                break
        else:
            raise AssertionError(
                f"§3 row {ref} states no operator this arm can read: {m.group(3)!r}")

    assert set(fixed) == set(range(1, 19)), (
        f"§3 rows parsed as {sorted(fixed)}, not 1–18 — the table's shape moved and this "
        "arm would be grading a subset of the pre-registration. Fix the reader.")
    committed = {int(ref): (tier, op, float(bar))
                 for tier, _metric, op, bar, ref in module.THRESHOLDS}
    assert set(committed) == set(fixed), (
        f"THRESHOLDS carries refs {sorted(committed)}, the pre-registration states "
        f"{sorted(fixed)} — a bar is present on one side only")
    drift = {ref: (committed[ref], fixed[ref])
             for ref in fixed if committed[ref] != fixed[ref]}
    assert not drift, (
        "score_tiers.THRESHOLDS is not the pre-registration — (committed, preregistered) "
        f"per ref: {drift}. A bar that moved after the results were seen is the one thing "
        "a pre-registration exists to prevent, so this reds rather than reporting the "
        "verdicts against a moved bar.")

    # ⛔ ROWS 19–23 ARE GRADED TOO, and skipping them was a measured hole (#14913 round 3,
    # P1): the reader used to `continue` on `ref > 18` with the note "graded where they are
    # applied" — but nothing compared their figures to §3, so retuning row 19's bar from
    # `≥ 0.60` to `≥ 0.15`, regenerating `scores.json` and updating the report left the
    # whole file GREEN. They are the ALL-TIER rows, which is exactly where a retune pays.
    # The live rows are read from the functions that build them, so this compares the code
    # that runs rather than a transcript of it.
    live_global = {r["ref"]: r for r in module.global_thresholds(
        {"prompt_tokens": 0, "completion_tokens": 0, "cost_usd": 0.0},
        {"precision": 0.5})}
    live_jev = {r["ref"]: r for r in module.jev_threshold_rows({"status": "unmeasured"})}
    live = {**live_global, **live_jev}
    assert set(live) == {"19", "20", "21", "22", "23a", "23b", "24"}, (
        f"the global/JEV rows are now {sorted(live)} — re-point this arm at their refs")
    pre = {}
    for line in table.splitlines():
        m = re.match(r"^\|\s*(19|2[0-3])\s*\|\s*([^|]+?)\s*\|[^|]*\|\s*([^|]+?)\s*\|\s*$", line)
        if not m:
            continue
        flat = m.group(3).replace("*", "").replace("`", "").replace(",", "")
        figures = [float(x) for x in re.findall(r"\d+(?:\.\d+)?", flat)]
        bars = [1e9 if "000000" in f else float(f) for f in re.findall(r"[\d.]+", flat)]
        pre[int(m.group(1))] = (m.group(2).strip(), figures, bars)
    assert set(pre) == {19, 20, 21, 22, 23}, (
        f"§3 rows 19–23 parsed as {sorted(pre)} — the global rows' table shape moved")
    # Row 23 states TWO ceilings in one sentence, so it owns refs 23a and 23b.
    stated_bars = {"19": [pre[19][1][0]],
                   "20": [pre[20][1][0]], "21": [pre[21][1][0]], "22": [pre[22][1][0]],
                   "23a": [pre[23][1][0]], "23b": [pre[23][1][1]]}
    # ⛔ ROW 24 IS DECLARED IN THE ADDENDUM, not in §3 — it was added 2026-12-01, after the
    # first run, and writing it into §3 would rewrite a pre-registration. Its bar is read
    # from the addendum's own table and compared to the live row the same way, so the new
    # row is graded rather than assumed.
    addendum_section = prereg.split("## 8. Instrument addendum", 1)
    assert len(addendum_section) == 2, (
        "PREREGISTRATION.md no longer carries the `## 8. Instrument addendum` heading this "
        "arm reads row 24's bar from — re-point the anchor rather than letting the added "
        "bar go ungraded")
    row24 = re.search(r"^\|\s*24\s*\|\s*([^|]+?)\s*\|[^|]*\|\s*([^|]+?)\s*\|\s*$",
                      addendum_section[1], re.M)
    assert row24 is not None, (
        "the addendum states no row 24 — the NAND-precision bar added after the first run "
        "must be a written row a reviewer can grade, not a claim in prose")
    bar24 = float(re.search(r"[-+]?\d+(?:\.\d+)?", row24.group(2)).group(0))
    stated_bars["24"] = [bar24]
    for ref, bars in stated_bars.items():
        assert live[ref]["bar"] == bars[0], (
            f"ref {ref}'s bar is {live[ref]['bar']} in the scorer but {bars[0]} in "
            "PREREGISTRATION.md §3 — a global-JEV/cost bar retuned after the results were "
            "seen is the same defect as a per-tier one, and this row has no other guard")


def test_jev_is_reported_unmeasured_with_the_order_it_tried():
    """Reddens if a credential-less box starts reporting a JEV number, or if the
    metric is quietly dropped from the artifact instead of named.

    ⛔ THIS ARM USED TO BE A NO-OP IN ONE DIRECTION. It read the status, and `if
    jev["status"] == "unmeasured":` with NO `else` — so flipping the committed status to
    a measured number left the whole file GREEN, which is exactly the falsification the
    docstring claims to catch. The assertion is now unconditional: this run was taken on
    a box where §3.1 MEASURED no key, so a measured status in THIS artifact is an edit
    after the run, not a measurement. If a key is provisioned and the run re-taken, the
    artifact changes and this message is the instruction to update it with it.
    """
    jev = _score()["jev"]
    assert jev["status"] == "unmeasured", (
        f"out/scores.json records JEV status {jev['status']!r}, but this run was taken on a box "
        "with no `$TYPESAFE_API_KEY` / `$JEV_API_KEY` / `~/.pi/agent/jev-config.json` / repo "
        "`.env` (PREREGISTRATION.md §3.1) — rows 20–22 would then report an agreement rate this "
        "box cannot have measured. Re-run with a key and update this arm with the artifact.")
    assert jev["tried"], "an unmeasured metric must name what it tried"
    assert "no credential" in jev["reason"] or "unimportable" in jev["reason"]


def test_deterministic_agreement_is_never_labelled_as_jev():
    """Reddens if the deterministic proxy starts being reported as a JEV number —
    the substitution this lane refused to make."""
    blurb = _module().deterministic_decisions([])
    assert set(blurb) == {"entity_match", "predicate_selection", "nli_triage"}
    report = _report()
    assert "deterministic decision agreement" in report
    assert "None of those three numbers is a JEV reliability figure" in report


def test_scoring_is_a_pure_function_of_committed_files(monkeypatch, capsys, tmp_path):
    """⛔ The purity gate, and it was a real defect: the JEV probe used to be taken
    from the SCORER, so `out/scores.json` flipped status on a reviewer's box that
    merely held a key — an evidence file describing the machine instead of the run.
    The probe is now recorded by the run (`run-index.json`). This test patches every
    socket and process-creation path shut and requires the artifact to come out
    byte-identical."""
    import socket
    import subprocess

    module = _module()
    scores_path = BUNDLE / "out" / "scores.json"
    before = scores_path.read_bytes()
    # ⛔ SCORE TO A THROWAWAY PATH (review of d3fa9abb, P2). This gate used to call
    # `main([])`, whose default `--out` IS the tracked `out/scores.json`: the write happened
    # BEFORE the byte assertion, so a mutated scorer red the test *and* left the substituted
    # artifact on disk — and the SECOND run then compared the file against the same mutated
    # scorer and went green over it. That is "a check that writes what it checks", the exact
    # defect `e490e908` fixed in the `--check` modes, surviving in the test written to guard
    # purity. `--out` is the seam, and it emits bytes identical to the committed file, so the
    # gate is exactly as strong and touches nothing tracked.
    fresh = tmp_path / "scores.json"

    def boom(*args, **kwargs):
        raise AssertionError("the scorer reached outside the committed files")

    monkeypatch.setattr(socket.socket, "connect", boom)
    monkeypatch.setattr(socket.socket, "connect_ex", boom)
    monkeypatch.setattr(socket, "create_connection", boom)
    monkeypatch.setattr(subprocess, "run", boom)
    monkeypatch.setattr(subprocess, "Popen", boom)

    assert module.main(["--out", str(fresh)]) == 0
    capsys.readouterr()
    assert fresh.read_bytes() == before, \
        "re-scoring changed out/scores.json — it is not a pure function of the artifacts"
    assert scores_path.read_bytes() == before, "the purity gate wrote the tracked artifact"

    # …and with a credential in the environment the answer must NOT move: the probe
    # belongs to the run, not to whoever re-scores it.
    monkeypatch.setenv("TYPESAFE_API_KEY", "dummy-for-the-purity-test")
    assert module.main(["--out", str(fresh)]) == 0
    capsys.readouterr()
    assert fresh.read_bytes() == before
    assert scores_path.read_bytes() == before


def _report_threshold_rows() -> list[tuple[str, str]]:
    """The report's verdict TABLE: `(tier, line)` for every `| T-… |`, `| (all) |`, `| (JEV) |` row.

    Bounded to the table's own rows so a tier name mentioned in prose cannot stand in for a
    verdict, which is how the previous version of the drift guard passed over a rewritten tally.
    ⛔ THE GLOBAL ROWS ARE INCLUDED, and excluding them was measured as a hole (#14913 round 3,
    P1): with the filter reading `| T-` only, rewriting the `| (all) | relation precision |` row
    to `**0.800 PASS**` left the suite green, because precision / cost / tokens are exactly the
    rows a report is most tempted to flatter.
    """
    return [
        (line.split("|")[1].strip(), line)
        for line in _report().splitlines()
        if (line.startswith("| T-") or line.startswith("| (all)") or line.startswith("| (JEV)"))
        and line.count("|") >= 5
    ]


#: Which report row group states which refs' verdicts. `(all)` carries ref 19 and the two
#: cost rows (23a/23b); `(JEV)` carries 20–22 as ONE sentence, which is why that group is
#: graded by PRESENCE rather than by a token count (three UNMEASURED rows are one word here).
# Row 24 (NAND precision) was added 2026-12-01 by the instrument addendum
# (PREREGISTRATION.md §8, REPORT.md §9) and belongs to the `(all)` group it is
# reported in — dropping it from this tuple is how a global row goes ungraded.
_REPORT_GROUP_REFS = {"(all)": ("19", "24", "23a", "23b"), "(JEV)": ("20", "21", "22")}


def test_the_report_quotes_the_numbers_the_artifacts_hold():
    """The drift guard. Reddens when a number moves in the artifacts and the report
    still quotes the old one — the failure mode a prose report cannot avoid alone.

    ⛔ A REVIEWER MEASURED THIS ARM PASSING WHILE THE REPORT WAS WRONG (#14913 round 2,
    P1): rewriting a precision row to `0.800 PASS` and the tally to `40/1/1` left
    `30 passed`, because the only prose checked was three aggregate numbers and the
    NAMES of FAIL rows — `where in report` is satisfied by the tier's name appearing
    anywhere, including in a sentence that now contradicts the row. The arms below grade
    the COUNT and the VERDICT TOKENS, so a row that flips verdict or a tally that drifts
    reds here rather than reading as verified.
    """
    score = _score()
    report = _report()
    usage = score["usage"]
    tokens = usage["prompt_tokens"] + usage["completion_tokens"]
    assert f"{tokens:,}" in report or str(tokens) in report, \
        f"report does not quote the run's {tokens} tokens"
    agg = score["aggregate_edges"]
    # ⛔ ADJACENCY, not a bare substring. `f"{agg['written']}" in report` was the first
    # cut and it discriminated NOTHING: measured, mutating `written` to 24, 26, 27 or 30
    # and `planted` to 7 all stayed GREEN, because a one- or two-digit string occurs
    # somewhere in a 300-line report ("26 tier runs", "3 of 16", …). The guard has to
    # read the figure WHERE THE REPORT ASSERTS IT, so the three counts must appear, in
    # order, inside one sentence.
    triple = re.compile(
        rf"\b{agg['written']}\b written\b.{{0,40}}?\b{agg['planted']}\b planted\b"
        rf".{{0,40}}?\b{agg['unplanted']}\b unplanted",
        re.DOTALL)
    assert triple.search(report) is not None, (
        "the report does not state the written/planted/unplanted counts as ONE sentence "
        f"({agg['written']} written, {agg['planted']} planted, {agg['unplanted']} unplanted) — "
        "a bare number elsewhere in the prose cannot pin them, which is how the counts drift "
        "while this arm stays green. Restate the sentence from `out/scores.json`.")
    for row in score["thresholds"]:
        if row["verdict"] == "FAIL" and row["value"] is not None:
            where = row["tier"] if row["tier"] != "(all tiers)" else row["metric"].replace("_", " ")
            assert where in report, f"failed row {where} absent from report"


def test_the_report_tally_and_every_row_verdict_are_derived_not_asserted():
    """The tally, and the verdict of EVERY row, must come from `scores.json`.

    WHY THIS IS SEPARATE from the arm above: that one asserts presence of NAMES, which a
    report can satisfy while stating the opposite verdict. This one derives the tally
    from the artifacts and requires the report to state exactly that triple, and it
    counts the verdict TOKENS on each tier's table rows against the derived ones — so a
    single flipped verdict, or a tally edited by hand, reds. Non-vacuity: the counts are
    asserted non-zero below, because a table whose verdicts are all UNMEASURED would
    satisfy an equality between two empty PASS/FAIL multisets.
    """
    rows = _score()["thresholds"]
    tally = {v: sum(1 for r in rows if r["verdict"] == v)
             for v in ("PASS", "FAIL", "UNMEASURED")}
    assert tally["PASS"] and tally["FAIL"], (
        f"the artifacts carry no PASS/FAIL split ({tally}) — every arm below compares "
        "verdict tokens, so an all-UNMEASURED run would make them vacuous")
    expected = (f"{tally['PASS']} PASS, {tally['FAIL']} FAIL, "
                f"{tally['UNMEASURED']} UNMEASURED")
    assert expected in _report(), (
        f"the report does not state the tally derived from the artifacts ({expected}) — "
        "a hand-edited tally is the drift this test exists to catch")

    table = _report_threshold_rows()
    assert table, "the report has no `| T-… |` verdict rows — re-point this guard"
    for verdict in ("PASS", "FAIL", "UNMEASURED"):
        derived = sum(1 for r in rows if r["verdict"] == verdict
                      and r["tier"] != "(all tiers)")
        stated = sum(line.count(verdict) for tier, line in table if tier.startswith("T-"))
        assert stated == derived, (
            f"the report's verdict table states {verdict} {stated} times but the artifacts "
            f"carry {derived} per-tier rows with that verdict — a row was flipped, added or "
            "dropped, and the table is the report's only per-row claim")

    # ⛔ THE GLOBAL ROWS, graded per GROUP. `(all)` states each of its three rows on its own
    # line, so the verdict TOKENS are counted against the artifacts exactly as for the
    # per-tier rows. `(JEV)` states three UNMEASURED rows in ONE word, so it is graded by
    # presence — a count there would demand the report repeat itself.
    by_ref = {r["ref"]: r for r in rows}
    for group, refs in _REPORT_GROUP_REFS.items():
        lines = [line for tier, line in table if tier.startswith(group)]
        assert lines, f"the report has no {group} verdict row — re-point this arm"
        text = " ".join(lines)
        derived_verdicts = {by_ref[ref]["verdict"] for ref in refs if ref in by_ref}
        if group == "(JEV)":
            for verdict in derived_verdicts:
                assert verdict in text, (
                    f"the report's {group} row does not state {verdict}, which the artifacts "
                    f"carry for refs {list(refs)} — the row is the only claim those refs have")
            continue
        for verdict in ("PASS", "FAIL", "UNMEASURED"):
            derived = sum(1 for ref in refs if by_ref.get(ref, {}).get("verdict") == verdict)
            stated = text.count(verdict)
            assert stated == derived, (
                f"the report's {group} rows state {verdict} {stated} times but the artifacts "
                f"carry {derived} of refs {list(refs)} with that verdict — the global rows "
                "(precision / cost / tokens) are the ones a report is most tempted to flatter")

    for tier, _line in table:
        derived_pairs = {(r["verdict"], r["value"]) for r in rows
                         if r["tier"] == tier and r["value"] is not None}
        # A tier can own SEVERAL rows (`T-cross-document` states a reuse verdict and a
        # relation-recall verdict), each on its own line, so the figures are checked against
        # the tier's rows JOINED rather than against whichever line the pair happened to
        # enumerate first — the first cut asserted per line and red a correct table.
        tier_text = " ".join(text for t, text in table if t == tier)
        for verdict, value in derived_pairs:
            if verdict == "UNMEASURED":
                continue
            rendered = f"{value:g}"
            # ⛔ THE FIGURE AND ITS VERDICT MUST SIT IN THE SAME BOLD CELL, and a bare
            # substring test did not grade that (#14913 round 4, P2): `f"{1.0:g}"` is `"1"`,
            # which occurs in a `≥ 0.80` bar, in `T-...-01`, and in every `1` figure, so
            # `7.777 FAIL` and `0.900 FAIL` both sailed through. Requiring `**…<figure>…
            # <VERDICT>**` grades the row's own claim: a bar cell is never bold, so a figure
            # borrowed from the bar cannot satisfy it. Both renderings the table uses are
            # admitted — `0` for a count and `0.000` for a rate — because the value does not
            # carry which population it came from.
            forms = {rendered, f"{value:.3f}"}
            patterns = [rf"\*\*[^*]*?(?<![\d.]){re.escape(form)}(?![\d.])[^*]*?{verdict}\*\*"
                        for form in forms]
            assert any(re.search(p, tier_text) for p in patterns), (
                f"the report's {tier} rows state no bold `{rendered} {verdict}` cell — the "
                f"artifacts carry value {rendered} with verdict {verdict} for that tier, so "
                "either the figure or the verdict beside it is not the scorer's")


# ── round-3 findings: the denominators, the negative population, row 19 ──────

def test_an_unexercised_over_merge_guard_is_not_counted_as_agreement():
    """PRE-FIX `entity_match` read `n=4, agreement=0.500` for 3 real decisions.

    `keep-apart` is read off `not same_id`, and `same_id` is False BOTH when the two
    parents resolved to different ids AND when neither resolved to anything — so an
    unexercised over-merge guard (`ids_a` and `ids_b` both empty,
    `over_merge_unresolved` 1) scored as a CORRECT decision while threshold row 8 for
    the same guard is UNMEASURED for exactly that reason.
    """
    module = _module()
    art = artifact(entities=[{"id": "a", "name": "Alpha", "kind": "product"},
                             {"id": "b", "name": "Beta", "kind": "product"}])
    score = module.score_tier(
        tier({"must_stay_distinct": [{"name": "login", "parent_a": "Alpha",
                                      "parent_b": "Beta"}]},
             "T-same-name-different-parent"), art, PROFILE)
    assert score["measured"]["over_merge_unresolved"] == 1
    dd = module.deterministic_decisions([score])
    assert dd["entity_match"]["declared"] == 1
    assert dd["entity_match"]["n"] == 0, "a guard that never ran is not a decided row"
    assert dd["entity_match"]["unexercised"] == 1
    assert dd["entity_match"]["agreement"] is None
    row = dd["entity_match"]["rows"][0]
    assert row["exercised"] is False
    assert row["observed"] is None and row["correct"] is None


def test_an_unresolved_negative_is_not_counted_as_nli_agreement():
    """The same rule on the NLI axis: `not flagged` on an unresolved pair is not a call."""
    module = _module()
    art = artifact(points=[{"id": "p1", "text": "The renewal is worth 40,000 pounds a year."}])
    score = module.score_tier(
        tier({"paraphrase_pairs": [{"a_contains": "renewal is worth 40,000 pounds a year",
                                    "b_contains": "a statement the tier never wrote"}]},
             "T-noop"), art, PROFILE)
    dd = module.deterministic_decisions([score])
    assert dd["nli_triage"]["declared"] == 1
    assert dd["nli_triage"]["n"] == 0
    assert dd["nli_triage"]["rows"][0]["exercised"] is False


def test_committed_decision_agreement_is_over_the_exercised_rows():
    """The committed artifact, not a fixture: `n` must be the exercised denominator."""
    dd = _score()["deterministic_decisions"]
    for key in ("entity_match", "nli_triage"):
        block = dd[key]
        assert block["n"] < block["declared"], (
            f"{key}: the committed run has unexercised rows, so `n` must be smaller than "
            f"`declared` (n={block['n']}, declared={block['declared']}) — an equal pair "
            "means the unexercised rows are being counted again")
        exercised = [r for r in block["rows"] if r["exercised"]]
        assert len(exercised) == block["n"]
        assert all(r["observed"] is not None for r in exercised)
        assert all(r["observed"] is None for r in block["rows"] if not r["exercised"])
    agree = dd["entity_match"]["agreement"]
    correct = sum(1 for r in dd["entity_match"]["rows"]
                  if r["exercised"] and r["correct"])
    assert abs(agree - round(correct / dd["entity_match"]["n"], 4)) < 1e-9


def test_a_noop_restatement_pair_is_scored_as_a_negative_population():
    """PRE-FIX these counters did not exist for `T-noop` at all.

    PREREGISTRATION §2.5 makes the `T-noop` restatements half the negative class. The
    counters were emitted inside `if pair_rows:`, and `T-noop` declares no positive
    pair, so its negative rows were computed and then DISCARDED.
    """
    module = _module()
    art = artifact(points=[{"id": "p1", "text": "The renewal is worth 40,000 pounds a year."},
                           {"id": "p2", "text": "The renewal term runs twelve months from April."}],
                   tax={"Point": 4}, tax_series=[{"Point": 2}, {"Point": 4}])
    score = module.score_tier(
        tier({"noop": {"kind": "invariance", "restated_doc": "d2"},
              "paraphrase_pairs": [{"a_contains": "renewal is worth 40,000 pounds a year",
                                    "b_contains": "renewal term runs twelve months"}]},
             "T-noop"), art, PROFILE)
    assert score["nand_pairs"] == []
    assert score["measured"]["nand_negatives_undisputed"] == 1
    assert score["measured"]["nand_false_positives"] == 0


def test_a_positive_only_tier_does_not_claim_zero_false_positives():
    """PRE-FIX `T-evidence-ordering` reported `nand_false_positives: 0` — a clean zero
    over an EMPTY negative population (it declares no paraphrase pair at all)."""
    module = _module()
    art = artifact(points=[{"id": "p1", "text": "Red reads as urgent."},
                           {"id": "p2", "text": "Red was wrong for an alerting surface."}])
    score = module.score_tier(
        tier({"nand_pairs": [{"a_contains": "red reads as urgent",
                              "b_contains": "red was wrong for an alerting surface"}]},
             "T-evidence-ordering"), art, PROFILE)
    for key in ("nand_false_positives", "nand_false_positives_label_corrected",
                "paraphrase_unresolved", "nand_negatives_resolved",
                "nand_negatives_undisputed"):
        assert key not in score["measured"], (
            f"{key} claims a measurement over a tier that declares no negative")


def test_enrich_is_unmeasured_when_the_artifact_records_no_snapshot_pair():
    """The same vacuous PASS as `noop`, on the other series metric: `entity_delta` is 0
    by arithmetic over two `{}` snapshots, so `enrich_correct` was 1.0."""
    module = _module()
    art = artifact(tax={"Point": 0})
    art["taxonomy_series"] = [{"Point": 0}]      # one snapshot is still not a pair
    score = module.score_tier(
        tier({"enrich": {"fact_contains": "nothing here"}}, "T-enrich"), art, PROFILE)
    assert score["enrich"]["comparable"] is False
    assert score["measured"]["enrich_correct"] is None
    rows = [r for r in module.apply_thresholds([score]) if r["metric"] == "enrich_correct"]
    assert rows and rows[0]["verdict"] == "UNMEASURED"


def test_row_19_reports_the_preregistered_ratio_beside_the_implemented_one():
    """PRE-FIX the docstring claimed BOTH the bar and the metric were verbatim, and only
    the implemented ratio was reported.

    PREREGISTRATION §3 words the quantity as `found / written-and-tested`; the scorer
    implements `planted / written`. The bar is untouched either way, so the honest move
    is to report both and say which one carries the verdict.
    """
    module = _module()
    agg = {"written": 25, "planted": 5, "unplanted": 20, "found": 3,
           "precision": 0.2, "precision_preregistered": 0.12}
    rows = module.global_thresholds({"prompt_tokens": 1, "completion_tokens": 1}, agg)
    row19 = next(r for r in rows if r["ref"] == "19")
    assert row19["value"] == 0.2 and row19["value_preregistered"] == 0.12
    assert row19["verdict"] == "FAIL" and row19["verdict_preregistered"] == "FAIL"
    doc = (module.global_thresholds.__doc__ or "").lower()
    assert "was false" in doc, "the docstring must repudiate the old 'verbatim' claim"
    assert "found / written-and-tested" in doc and "planted / written" in doc


def test_the_committed_row_19_carries_both_precision_ratios():
    row19 = next(r for r in _score()["thresholds"] if r["ref"] == "19")
    agg = _score()["aggregate_edges"]
    assert row19["value"] == agg["precision"]
    assert row19["value_preregistered"] == agg["precision_preregistered"]
    assert row19["value_preregistered"] == round(agg["found"] / agg["written"], 4)
    assert row19["verdict"] == row19["verdict_preregistered"]


def test_the_reports_endpoint_count_matches_the_corpus_measurement():
    """The report has stated this count wrong twice (6, then 6 under a criterion that
    selects 20). Pin it to a measurement rather than to prose.

    Criterion: an unplanted edge names at least one endpoint that does not occur in the
    tier's own source text. Measured per row from `scores.json` + `corpus.json`.
    """
    corpus = {t["tier"]: t for t in _corpus()["tiers"]}
    score = _score()

    def tier_text(name):
        docs = corpus[name].get("docs") or []
        return "\n".join((turn.get("content") or "") for d in docs
                         for turn in (d.get("turns") or []))

    def norm(s):
        return " ".join(s.lower().split())

    measured, listed = set(), []
    for row in score["scores"]:
        edges = row.get("relation_edges") or {}
        text = norm(tier_text(row["tier"]))
        for edge in edges.get("unplanted_rows") or []:
            absent = [e for e in (edge["src"], edge["dst"]) if norm(e) not in text]
            if absent:
                measured.add((row["tier"], row["profile"], edge["predicate"],
                              edge["src"], edge["dst"], tuple(absent)))
    assert measured, "the measurement selected nothing — the fixture or the artifact moved"

    report = _report()
    # Whitespace-tolerant: the sentence legitimately wraps across a line in the report.
    stated = re.search(r"Of the\s+(\d+)\s+unplanted\s+edges,\s+\*\*(\d+)\s+name\s+at\s+least\s+one\s+endpoint",
                       report)
    assert stated, "the report states no verifiable endpoint count"
    assert int(stated.group(1)) == score["aggregate_edges"]["unplanted"]
    assert int(stated.group(2)) == len(measured), (
        f"the report claims {stated.group(2)} unplanted edges name an absent endpoint; "
        f"the corpus yields {len(measured)}")

    # The distinct-string split is its own claim (8 strings: 5 near-misses, 3 invented).
    strings = {e for row in measured for e in row[5]}
    assert len(strings) == 8, f"expected 8 distinct absent endpoint strings, saw {sorted(strings)}"
    assert "**8 distinct absent strings**" in report, (
        "the report states a distinct-string count that the measurement does not support")

    # The endpoint table lives in §4; parse its rows locally (no shared helper), and key
    # on the profile column so the §2 verdict table cannot be mistaken for it.
    # ⛔ `report.split("## 3.")` is WRONG here: `### 3.1` CONTAINS the substring `## 3.`
    # (offset 1), so the split fragments the document at every sub-heading and yields a
    # 45-character "section" with no table. Split on a line-start `## ` instead.
    parts = re.split(r"^## ", report, flags=re.M)
    # The endpoint table is in §4 ("Per-relation-type precision … and the invention axis");
    # §3 holds the five findings and no such table.
    section = next(p for p in parts if p.startswith("4."))
    for line in section.splitlines():
        if not line.strip().startswith("| T-"):
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) >= 5 and cells[1] in ("core", "product-strategy"):
            listed.append((cells[0], cells[1], cells[2]))
    assert len(listed) == len(measured), (
        f"the report's table lists {len(listed)} rows, the measurement found {len(measured)}")


def test_the_reports_decision_table_quotes_the_exercised_numbers():
    """The §5 table's `n` and agreement come from `scores.json`, not from prose.

    PRE-FIX the report stated `entity match 4 / 0.500` and `NLI triage 10 / 0.700`
    while the exercised denominators are 3 and 7 — the report was quoting the DECLARED
    counts as if every row had been decided.
    """
    dd = _score()["deterministic_decisions"]
    report = _report()
    parts = re.split(r"^## ", report, flags=re.M)
    section = next(p for p in parts if p.startswith("5."))
    rows = {}
    for line in section.splitlines():
        if not line.strip().startswith("|"):
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) >= 3:
            rows[cells[0]] = cells
    for label, key in (("entity match", "entity_match"),
                       ("predicate selection", "predicate_selection"),
                       ("NLI triage", "nli_triage")):
        cells = next((c for k, c in rows.items() if k.startswith(label)), None)
        assert cells, f"the report has no §5 decision row for {label}"
        want = dd[key]
        assert int(cells[1]) == want["n"], (
            f"{label}: the report says n={cells[1]}, the artifact's EXERCISED n is "
            f"{want['n']} (declared {want['declared']})")
        quoted = re.search(r"\*\*([\d.]+)\*\*", cells[2])
        assert quoted, f"{label}: the report quotes no agreement figure"
        assert abs(float(quoted.group(1)) - want["agreement"]) < 0.001, (
            f"{label}: the report says {quoted.group(1)}, the artifact holds "
            f"{want['agreement']}")


# ── the two vacuous-pass guards, PINNED (they were unpinned) ────────────────

def test_noop_cannot_pass_over_an_empty_taxonomy_series():
    """A mutation of the artifact must change the VERDICT, not only a private field.

    ⛔ WHY THIS EXISTS: the guard that stopped `noop_correct` reading 1.0 over an empty
    series was pinned by NOTHING (#14913 round 3, P2 — `score_tiers.py` even cited a test
    name that did not exist, which is worse than no citation). `taxonomy_at()` answers
    `{}` on both sides of a one-element (or empty) series, every delta is `0`, and
    `correct` would be TRUE by arithmetic. The scorer writes the series AFTER `ingest()`,
    so a first ingest that fails reaches exactly this state and still scores.
    """
    module = _module()
    tier = {"tier": "T-noop", "expect": {"noop": {"kind": "invariance"}},
            "docs": []}
    profile = {"id": "core", "pack": []}
    for series in ([], [{"Point": 3, "Object": 1, "Subject": 0, "Event": 1, "Source": 1}]):
        artifact = {"tier": "T-noop", "taxonomy_series": series,
                    "points": [], "point_relations": [], "entities": []}
        score = module.score_tier(tier, artifact, profile)
        assert score["measured"]["noop_correct"] is None, (
            f"a taxonomy series of {len(series)} snapshot(s) produced noop_correct="
            f"{score['measured']['noop_correct']!r} — with fewer than two snapshots there is "
            "nothing to compare, so an invariance verdict would be arithmetic, not measurement")
        rows = [r for r in module.apply_thresholds([score]) if r["ref"] == "15"]
        assert rows and all(r["verdict"] == "UNMEASURED" for r in rows), (
            f"row 15 reads {[r['verdict'] for r in rows]} over an uncomparable series — an "
            "empty population must not clear a `>= 0.90` bar")


def test_the_negative_bar_cannot_pass_without_a_resolved_undisputed_negative():
    """`nand_false_positives <= 1` is only a test when a negative was actually tested.

    ⛔ WHY THIS EXISTS: the committed run reaches the passing shape with ZERO undisputed
    negatives — one paraphrase pair unresolved, the other carrying a label the corpus itself
    concedes — so the row passed on an empty population. Both directions are pinned here,
    because a guard that never PASSes is a differently broken gate.
    """
    module = _module()

    def row(undisputed, fp):
        score = {"tier": "T-nand", "profile": "core",
                 "measured": {"nand_false_positives": fp,
                              "nand_negatives_undisputed": undisputed}}
        return next(r for r in module.apply_thresholds([score]) if r["ref"] == "13")

    empty = row(0, 0)
    assert empty["verdict"] == "UNMEASURED", (
        f"row 13 reads {empty['verdict']!r} with zero resolved, undisputed negatives — a zero "
        "that counts an unexercised population as a pass")
    exercised = row(1, 0)
    assert exercised["verdict"] == "PASS", (
        f"row 13 reads {exercised['verdict']!r} with one undisputed negative and no false "
        "positive — the guard must not refuse a real pass")
    breached = row(1, 2)
    assert breached["verdict"] == "FAIL", (
        f"row 13 reads {breached['verdict']!r} with two false positives against a `<= 1` bar")


def test_provenance_edges_are_not_counted_as_relations():
    """`aboutObject`/`aboutSubject` are how a point names its entity, not relations.

    ⛔ WHY THIS IS PINNED (#14913 round 4, P2): §7.3 says the exclusion is a fixed
    defect, and NOTHING graded it — deleting the `provenance` tuple left the suite green.
    The consequence is a headline number: counting them took `written` from 14 real
    relations to 25 rows and made relation precision read four times worse, so a silent
    regression here misreports the report's most-quoted figure.
    """
    module = _module()
    # ⛔ TWO SHAPES, because the two HAVE DIFFERENT GUARDS and a test with only the first
    # grades nothing (#14913 round 4, P2 — measured: `provenance = ()` left the suite green):
    # the walk reports provenance edges with an EMPTY `_from`, which the `not (pred and src
    # and dst)` check already drops, so that shape cannot tell the tuple from its absence. A
    # provenance edge that DOES carry both endpoints is dropped by the tuple alone, and that
    # is the case the exclusion exists for.
    provenance_walk = {"walk": {"reply": {"connected": {"objects": [
        {"_relationship": "aboutObject", "_from": "", "_to": "e1"},
        {"_relationship": "aboutSubject", "_from": "", "_to": "e2"},
        {"_relationship": "aboutObject", "_from": "e1", "_to": "e2"},
    ]}}}}
    real_walk = {"walk": {"reply": {"connected": {"objects": [
        {"_relationship": "hasPart", "_from": "e1", "_to": "e2"},
    ]}}}}
    index = {"e1": {"id": "e1", "name": "Alpha", "kind": "product"},
             "e2": {"id": "e2", "name": "audit-log", "kind": "module"}}
    provenance_only = module.edges({"neighbours": {"p1": provenance_walk, "p2": provenance_walk}}, index)
    assert provenance_only == [], (
        f"provenance edges were counted as relations: {provenance_only!r} — the exclusion in "
        "`edges()` is what keeps `written` at 14 real relations instead of 25 rows")
    mixed = module.edges({"neighbours": {"p1": provenance_walk, "p2": real_walk}}, index)
    assert [e["predicate"] for e in mixed] == ["hasPart"], (
        f"the real relation beside a provenance edge was lost or the provenance edge survived: "
        f"{mixed!r}")


def _nand_artifact(resolved: bool, unresolved: int = 0) -> dict:
    """One artibrary tier artifact carrying NAND operators between points.

    `resolved` emits the pair the declaration can score; `unresolved` emits that many
    operators whose statements no declared role matches — the shape a re-worded document
    produces, because `nand_ground_truth_role` is substring matching over prose.
    """
    points = [{"id": "pa", "text": "The dashboard palette is red."},
              {"id": "pb", "text": "The dashboard palette is blue."}]
    expanded: dict = {}
    if resolved:
        expanded.setdefault("pa", []).append({"mechanism": "NAND", "related_id": "pb"})
    for i in range(unresolved):
        pid = f"u{i}"
        points.append({"id": pid, "text": f"Agency note {i} about the quarterly renewal."})
        expanded.setdefault("pa", []).append({"mechanism": "NAND", "related_id": pid})
    return artifact(points=points, expanded=expanded)


_NAND_GT = {"roles": [{"role": "RED", "all_of": [["palette is red"]]},
                      {"role": "BLUE", "all_of": [["palette is blue"]]}],
            "classes": {"RED|BLUE": {"class": "b", "why": "k=2, C(k,2)=1"}}}


def _nand_row(module, score: dict) -> dict:
    """Row 24 is a GLOBAL row, so it comes from `global_thresholds` over the aggregate —
    read through the same seam `_aggregate_nand` the bundle uses, not rebuilt by hand."""
    rows = module.global_thresholds({}, {}, module._aggregate_nand([score]))
    return next(r for r in rows if r["ref"] == "24")


def test_nand_precision_is_unmeasured_when_the_declaration_resolves_too_little():
    """⛔ PRE-FIX ONE scored operator graded normally: the unscored share had no bound, so a
    tier whose prose no longer matches the declared needles left the denominator and row 24
    PASSed at 1.0 over a population that had shrunk to what happened to resolve.

    Mutation that reds this: delete the `population_ok` gate in `global_thresholds` (or raise
    `NAND_UNSCORED_SHARE_MAX` above 0.8) — the verdict becomes PASS at 1.0.
    """
    module = _module()
    art = _nand_artifact(resolved=True, unresolved=4)
    score = module.score_tier(tier({"nand_ground_truth": _NAND_GT}, "T-nand"), art, PROFILE)
    assert score["measured"]["nand_operators_scored"] == 1
    assert score["measured"]["nand_operators_unscored"] == 4
    row = _nand_row(module, score)
    assert row["value_scored"] == 1 and row["value_unscored"] == 4
    assert row["value_unscored_share"] == 0.8
    assert row["population_ok"] is False, (
        "4 of 5 operators resolved by the declaration is not a population row 24 may grade")
    assert row["value"] is None, "the gated value must be absent, never the remainder's ratio"
    assert row["verdict"] == "UNMEASURED", (
        f"a denominator of 1-of-5 graded as {row['verdict']} — the guard is what stops a PASS "
        "over a tier whose NANDs the declaration can no longer see")
    assert row["unscored_by_tier"] == {"T-nand": 4}


def test_nand_precision_grades_normally_when_the_population_resolves():
    """The guard must not be a wall: 0 unscored is measured, and the bar still decides."""
    module = _module()
    art = _nand_artifact(resolved=True, unresolved=0)
    score = module.score_tier(tier({"nand_ground_truth": _NAND_GT}, "T-nand"), art, PROFILE)
    row = _nand_row(module, score)
    assert row["population_ok"] is True
    assert row["value"] == 1.0
    assert row["verdict"] == "PASS"


def test_a_receipt_without_the_nand_counter_is_unmeasured_never_zero():
    """⛔ `stats.nand_contradictions` arrives with #14912, so a run of an older head cannot carry
    it. Rendering that absence as `0` is the defect the #14922 §6 polices; the aggregate must
    answer `None` and say how many tiers it could not read.

    Mutation that reds this: drop the `dispatch_absent` guard in `_aggregate_nand` (sum the
    `or 0` values unconditionally) — the committed counter reads 3 instead of None.
    """
    module = _module()
    agg = module._aggregate_nand([
        {"tier": "T-a", "measured": {"nand_dispatch_contradictions": None}},
        {"tier": "T-b", "measured": {"nand_dispatch_contradictions": 3}}])
    assert agg["dispatch_contradictions"] is None, (
        "one unreadable receipt made the whole counter look measured")
    assert agg["dispatch_contradictions_unmeasured_tiers"] == 1
    both = module._aggregate_nand([
        {"tier": "T-a", "measured": {"nand_dispatch_contradictions": 2}},
        {"tier": "T-b", "measured": {"nand_dispatch_contradictions": 3}}])
    assert both["dispatch_contradictions"] == 5
    assert both["dispatch_contradictions_unmeasured_tiers"] == 0


def test_the_committed_row_24_population_is_gradable():
    """The committed run resolved every operator it wrote, so the guard cannot be masking it."""
    row = next(r for r in _score()["thresholds"] if r["ref"] == "24")
    assert row["value_written"] == row["value_scored"] + row["value_unscored"]
    assert row["population_ok"] is True
    assert row["value_unscored_share"] == 0.0
    assert row["value_unscored_share_max"] == 0.20


def test_the_audit_scripts_check_mode_reports_drift_and_writes_nothing(tmp_path):
    """⛔ PRE-FIX `--check` REBUILT the artifact and wrote it before checking it, so the mode
    could never report drift against the committed population and a failed check still left a
    substituted file on disk next to a non-zero exit.

    The fixture is a COPY of the bundle with one artifact perturbed, and the sibling evidence
    directories symlinked: a correct `--check` exits non-zero and leaves the perturbed file
    exactly as it found it. The pre-fix scripts overwrite it with a fresh build, so the byte
    assertion is what separates the two behaviours — running this against the pristine tree
    would pass either way.
    """
    import shutil
    import subprocess
    import sys

    bundle = REPO / "docs" / "evidence"
    audit = bundle / "14911-nand-audit"
    copy = tmp_path / "14911-nand-audit"
    shutil.copytree(audit, copy, ignore=shutil.ignore_patterns("__pycache__"))
    for sibling in ("14911-rerun-stages14", "14911-layered-eval"):
        (tmp_path / sibling).symlink_to(bundle / sibling)

    # perturb both artifacts so the build and the committed bytes MUST disagree
    operators = copy / "nand-operators.json"
    perturbed = operators.read_text().replace('"tier_profiles_with_operators": 20',
                                               '"tier_profiles_with_operators": 19', 1)
    assert '"tier_profiles_with_operators": 19' in perturbed, (
        "the fixture did not perturb the census — pick a field the build writes")
    operators.write_text(perturbed)
    table = copy / "TABLE.md"
    table.write_text(table.read_text() + "\na line this tool did not write\n")

    for script, artifact in (("enumerate_nand.py", operators),
                             ("classify_nand.py", table)):
        before = artifact.read_bytes()
        done = subprocess.run([sys.executable, str(copy / script), "--check"],
                              capture_output=True, text=True)
        assert done.returncode == 1, (
            f"{script} --check accepted a drifted artifact "
            f"(rc={done.returncode}):\n{done.stdout}\n{done.stderr}")
        assert "DRIFT" in (done.stdout + done.stderr), done.stdout + done.stderr
        assert artifact.read_bytes() == before, (
            f"{script} --check REWROTE {artifact.name} — a check that writes can never "
            "report drift, and a failing check leaves a substituted artifact behind")


def test_nand_precision_is_unmeasured_when_any_tier_loses_its_whole_population():
    """⛔ THE CORPUS SHARE ALONE IS BLIND TO THIS (review of e490e90, P2). A tier that holds less
    than the share of the population can go 100 % unscored and the row still grades: 20 resolved in
    `T-big` + 4 fully unscored in `T-small` gives share 0.1667 — under the 0.20 bound — so the
    first guard returned population_ok and row 24 read VALUE 1.0 / PASS with `T-small`'s four NANDs
    gone. Rows 8 and 13 are absolute for exactly this reason.

    Mutation that reds this: drop `and not invisible` from `_nand_population_guard` — the verdict
    becomes PASS at 1.0.
    """
    module = _module()

    def several(n: int, tier_name: str) -> dict:
        """`n` resolved operators between distinct role-matching pairs — one pair alone would
        give the small tier too large a share of the corpus to test the ABSOLUTE rule."""
        points, expanded = [], {}
        for i in range(n):
            red, blue = f"red{i}", f"blue{i}"
            points += [{"id": red, "text": f"The dashboard palette is red, note {i}."},
                       {"id": blue, "text": f"The dashboard palette is blue, note {i}."}]
            expanded.setdefault(red, []).append({"mechanism": "NAND", "related_id": blue})
        art = artifact(points=points, expanded=expanded)
        art["tier"], art["profile"] = tier_name, "core"
        return art

    big = several(10, "T-big")
    small = _nand_artifact(resolved=False, unresolved=1)
    small["tier"], small["profile"] = "T-small", "core"
    # the profile id is what `_aggregate_nand` names in `fully_unscored`, so pin it
    core = {**PROFILE, "id": "core"}
    scores = [module.score_tier(tier({"nand_ground_truth": _NAND_GT}, "T-big"), big, core),
              module.score_tier(tier({"nand_ground_truth": _NAND_GT}, "T-small"), small, core)]
    assert scores[0]["measured"]["nand_operators_scored"] == 10
    assert scores[1]["measured"]["nand_operators_unscored"] == 1
    agg = module._aggregate_nand(scores)
    assert agg["unscored"] * 1.0 / agg["written"] <= module.NAND_UNSCORED_SHARE_MAX, (
        "the fixture must sit UNDER the corpus bound, or it proves the share rule instead")
    assert agg["fully_unscored"] == ["T-small/core"]
    row = next(r for r in module.global_thresholds({}, {}, agg) if r["ref"] == "24")
    assert row["population_ok"] is False
    assert row["value"] is None and row["verdict"] == "UNMEASURED", (
        f"a tier that lost every operator still graded ({row['value']} / {row['verdict']})")
    assert row["fully_unscored"] == ["T-small/core"]


def test_unscored_by_tier_sums_both_profiles_instead_of_overwriting_one():
    """⛔ One score dict per (tier, profile), so a tier-only key overwrote the first profile with
    the second (review of e490e90, P3): `unscored_by_tier` reported 2 while the row's own
    `value_unscored` said 5, in the field that exists to make the loss auditable.

    Mutation that reds this: key the dict by `tier` alone — the value drops to 2.
    """
    module = _module()
    scores = []
    for profile, unresolved in (("core", 3), ("product-strategy", 2)):
        art = _nand_artifact(resolved=False, unresolved=unresolved)
        art["tier"], art["profile"] = "T-alias", profile
        scores.append(module.score_tier(
            tier({"nand_ground_truth": _NAND_GT}, "T-alias"), art, {**PROFILE, "id": profile}))
    agg = module._aggregate_nand(scores)
    assert agg["unscored"] == 5
    assert agg["unscored_by_tier"] == {"T-alias": 5}, (
        "the per-tier count must sum both profiles, not keep the last one")
    assert sum(agg["unscored_by_tier"].values()) == agg["unscored"]


def test_a_drifted_check_never_prints_the_ok_token(tmp_path):
    """⛔ A drifted `--check` printed `OK` and THEN `DRIFT` (review of e490e90, P3): the exit code
    was right but the token a CI step or a human greps said the artifact was fine.

    Mutation that reds this: call `check(report)` (announce on) instead of
    `check(report, announce=False)` in the `--check` branch.
    """
    import shutil
    import subprocess
    import sys

    bundle = REPO / "docs" / "evidence"
    copy = tmp_path / "14911-nand-audit"
    shutil.copytree(bundle / "14911-nand-audit", copy,
                    ignore=shutil.ignore_patterns("__pycache__"))
    for sibling in ("14911-rerun-stages14", "14911-layered-eval"):
        (tmp_path / sibling).symlink_to(bundle / sibling)
    operators = copy / "nand-operators.json"
    operators.write_text(operators.read_text().replace(
        '"tier_profiles_with_operators": 20', '"tier_profiles_with_operators": 19', 1))
    done = subprocess.run([sys.executable, str(copy / "enumerate_nand.py"), "--check"],
                          capture_output=True, text=True)
    assert done.returncode == 1
    assert "DRIFT" in done.stderr
    assert "OK" not in done.stdout.split(), (
        f"a drifted --check still printed the OK token:\n{done.stdout}")


def test_an_unknown_argument_never_reaches_the_write_path(tmp_path):
    """⛔ THE WRITE MODE WAS REACHABLE FROM ANY ARGUMENT (review of 86a069dc, P3): `main` dispatched on
    `if "--check" in argv`, so `--help`, a typo or any future flag SILENTLY rewrote the committed
    population and still printed `OK`. Same family as the round-3 "a check that wrote what it checked"
    fix, which guarded only `--check`.

    ⛔ AND NOTHING PINNED THE FIX (review of 2ab43c3, P3): deleting the `if argv:` guard in a copy left
    the suite green with the original defect fully restored. This test is that pin — it perturbs the
    artifact first, so a write is OBSERVABLE as a byte change, and then requires the usage error.

    Mutation that reds it: delete the `if argv:` block from `enumerate_nand.py`'s `main` (the unknown
    argument rewrites the perturbed artifact and exits 0), or move it below `OUT.write_text`.
    """
    import shutil
    import subprocess
    import sys

    bundle = REPO / "docs" / "evidence"
    copy = tmp_path / "14911-nand-audit"
    shutil.copytree(bundle / "14911-nand-audit", copy,
                    ignore=shutil.ignore_patterns("__pycache__"))
    for sibling in ("14911-rerun-stages14", "14911-layered-eval"):
        (tmp_path / sibling).symlink_to(bundle / sibling)
    operators = copy / "nand-operators.json"
    # perturb it: a write now RESTORES the committed bytes, so `--help` doing a write is visible
    # as a byte change rather than as an invisible no-op.
    # ⛔ AND ASSERT THE PERTURBATION TOOK (review of 869a5cc, P3): when the committed census was not
    # the literal `20` the replace NO-OPED, `perturbed` was the pristine bytes, and the ordering
    # claim this test exists for went unpinned while it stayed green — measured as a control pair
    # (write-order defect → FAILED on the shipped census, `1 passed` in a no-drift world). The
    # census is a regenerable measurement (it has already moved 63/52 ↔ 61/51 in this PR), so the
    # literal WILL drift again; the sibling fixture 140 lines up already guards this way.
    original = operators.read_text()
    perturbed = original.replace('"tier_profiles_with_operators": 20',
                                 '"tier_profiles_with_operators": 19', 1)
    # ⛔ ASSERT A CHANGE, NOT A PRESENCE (review of abb1de1, P3): the presence form asks
    # "is `": 19` in perturbed", which the PRISTINE bytes already satisfy when the committed census
    # happens to be 19 — the replace no-ops and the write-order pin goes green with the defect live
    # (measured: a consistent census-19 bundle, `--check` exit 0, mutation A -> `1 passed`). A change
    # check cannot be satisfied by an unchanged file.
    assert perturbed != original, (
        "the fixture did not perturb the census — pick a field the build writes")
    operators.write_text(perturbed)
    perturbed = operators.read_bytes()

    for argv in (["--help"], ["--chek"], ["--write"]):
        done = subprocess.run([sys.executable, str(copy / "enumerate_nand.py"), *argv],
                              capture_output=True, text=True)
        assert done.returncode == 2, (
            f"{argv} is an unknown argument and must be a usage error, not the write path: "
            f"rc={done.returncode} stdout={done.stdout!r} stderr={done.stderr!r}")
        assert operators.read_bytes() == perturbed, (
            f"{argv} REWROTE the artifact it was not asked to write — the write mode is reachable "
            f"from any argument")


def _run_bundle_script(script: Path, *args: str) -> subprocess.CompletedProcess[str]:
    import sys
    return subprocess.run([sys.executable, str(script), *args],
                          capture_output=True, text=True)


def test_the_rescored_artifacts_are_what_the_committed_scorer_emits(tmp_path):
    """⛔ NOTHING TESTED THESE FILES, AND THEY ROTTED (review of 552f4e6, P1).

    `rescored-{before,after-run1,after-run2}.json` are quoted by `REPORT.md` §3.1/§5, `README.md`,
    `PREREGISTRATION.md` §8.4 and `docs/00_index.md`, and by 552f4e6 they predated the row-24
    population guard (`63d956f`): none carried `population_ok` / `value_unscored_share` /
    `fully_unscored`, and re-scoring `before/` with the shipped scorer returned
    `value: null, verdict: UNMEASURED, population_ok: false` — not the committed `0.5652 FAIL`.
    The report's headline "precision drops by roughly half" was resting on a verdict its own
    instrument refuses to produce, because the tier-profile `T-cross-document/product-strategy`
    wrote one operator whose role pair (`NIGHTLY_REWRITE|BELIEVED_ROUTINE`) the declared matrix
    has no cell for, which the absolute per-row rule makes UNMEASURED.

    This test is the drift pin the bundle was missing: it re-derives each file and demands exact
    equality, so re-scoring without regenerating — or regenerating without moving the prose — reds.
    Mutation that reds it: revert `_nand_population_guard`'s `and not invisible` (row 24 returns
    0.5652 FAIL again), or edit any rescored file without re-running the scorer.
    """
    audit = REPO / "docs" / "evidence" / "14911-nand-audit"
    runs = REPO / "docs" / "evidence" / "14911-rerun-stages14"
    for run in ("before", "after-run1", "after-run2"):
        out = tmp_path / f"{run}.json"
        done = _run_bundle_script(BUNDLE / "score_tiers.py",
                                  "--artifacts", str(runs / run), "--out", str(out))
        assert done.returncode == 0, done.stderr
        fresh = json.loads(out.read_text())
        committed = json.loads((audit / f"rescored-{run}.json").read_text())
        assert fresh == committed, (
            f"rescored-{run}.json is STALE — the committed scorer no longer emits it. "
            "Regenerate with `score_tiers.py --artifacts ../14911-rerun-stages14/"
            f"{run} --out ../14911-nand-audit/rescored-{run}.json` and move the prose with it.")

    # The specific verdict this PR had to stop quoting: `before/` cannot be graded.
    row = next(r for r in committed["thresholds"] if r["ref"] == "24")
    before_row = next(r for r in json.loads(
        (audit / "rescored-before.json").read_text())["thresholds"] if r["ref"] == "24")
    assert before_row["value"] is None and before_row["verdict"] == "UNMEASURED", before_row
    assert before_row["population_ok"] is False
    assert before_row["fully_unscored"] == ["T-cross-document/product-strategy"], before_row
    # …and the leg that DOES grade the pre-regression sample is the one the report rests on.
    assert row["ref"] == "24"
    r13 = next(r for r in _score()["thresholds"] if r["ref"] == "24")
    assert r13["value"] == 0.6087 and r13["population_ok"] is True, r13


def test_row_24_reports_the_read_back_shortfall_its_denominator_cannot_see():
    """⛔ EVERY ROW-24 RULE IS DEFINED OVER THE READ-BACK, so the ABSENT-IS-NOT-ZERO failure it
    polices could happen in the one direction it cannot look (review of 552f4e6, P2).

    `nand_operators` is the `expanded` read-back, which `REPORT.md` §6 declares a LOWER BOUND (80
    ids per artifact). A `(tier, profile)` row whose `stats.nand_contradictions` attests operators
    the read-back does not list therefore counts as "wrote nothing" and passes. Measured in the
    committed re-scores: 6 such rows in after-run 1 and 4 in after-run 2, one operator each — so
    the second witness is already in the dict and was simply not read. (7 and 5 were the values
    before the pair-key fix in e521762 merged two operators per directed pair; the committed
    `read_back_shortfall` is 6 / 4 and `REPORT.md` §6 states the same.)

    The shortfall is REPORTED and named, never graded: the audit enumerates
    `connection_dispatch.nand[]` itself, so its 94 is the counter's population, while row 24's
    denominator is the read-back. Mutation that reds it: drop the `read_back_shortfall`
    accumulation from `_aggregate_nand`, or key the row name by tier alone.
    """
    module = _module()
    big = artifact(points=[{"id": "red", "text": "The dashboard palette is red."},
                           {"id": "blue", "text": "The dashboard palette is blue."}],
                   expanded={"red": [{"mechanism": "NAND", "related_id": "blue"}]})
    big["tier"], big["profile"] = "T-big", "core"
    # the counter `score_tier` reads lives on the receipts, not on the artifact top level
    big["receipts"] = [{"ok": True, "result": {"stats": {"nand_contradictions": 3}}}]
    small = artifact(points=[{"id": "x", "text": "Nothing contradicts anything here."}])
    small["tier"], small["profile"] = "T-small", "core"
    small["receipts"] = [{"ok": True, "result": {"stats": {"nand_contradictions": 2}}}]
    core = {**PROFILE, "id": "core"}
    scores = [module.score_tier(tier({"nand_ground_truth": _NAND_GT}, "T-big"), big, core),
              module.score_tier(tier({"nand_ground_truth": _NAND_GT}, "T-small"), small, core)]
    agg = module._aggregate_nand(scores)
    assert agg["written"] == 1, agg                      # the read-back population is unchanged
    assert agg["read_back_shortfall"] == 4, agg          # (3-1) + (2-0)
    assert agg["read_back_shortfall_rows"] == ["T-big/core", "T-small/core"], agg
    row = next(r for r in module.global_thresholds({}, {}, agg) if r["ref"] == "24")
    assert row["read_back_shortfall"] == 4, row
    assert row["read_back_shortfall_rows"] == ["T-big/core", "T-small/core"], row
    assert "read_back_shortfall" in row["note"]


def test_the_ground_truth_check_names_a_block_nothing_authors_any_more(tmp_path):
    """⛔ `block_for()` RETURNS `None` PRE-FIX, AND THE LOOP `continue`d (review of 552f4e6, P2).

    So a corpus tier that still CARRIES `expect.nand_ground_truth` while the authored adjudication
    no longer declares it was skipped instead of compared: `--check` printed "corpus ground truth
    matches the authored adjudication", exited 0, and the stale block stayed in the corpus, while
    row 24 kept grading that tier against an adjudication whose source is gone. Verified on a
    sandbox copy by deleting a tier's ROLES+MATRIX: rc 0 pre-fix.

    Mutation that reds it: restore the bare `continue` (the check goes green over the orphan), or
    let write mode publish instead of refusing.
    """
    import shutil
    bundle = REPO / "docs" / "evidence"
    copy = tmp_path / "14911-nand-audit"
    shutil.copytree(bundle / "14911-nand-audit", copy,
                    ignore=shutil.ignore_patterns("__pycache__"))
    for sibling in ("14911-rerun-stages14", "14911-layered-eval"):
        (tmp_path / sibling).symlink_to(bundle / sibling)
    # de-register the tier BY APPENDING, not by surgery on the source: the copy keeps its corpus
    # block while the authored adjudication loses its ROLES and MATRIX entries. (A source-slice
    # edit here is fragile — the MATRIX entries span several lines with nested literals.)
    classifier = copy / "classify_nand.py"
    classifier.write_text(classifier.read_text() +
                          '\n\n# test fixture: de-register one tier\n'
                          'ROLES.pop("T-alias", None)\n'
                          'MATRIX.pop("T-alias", None)\n')
    assert "T-alias" in classifier.read_text()

    corpus = tmp_path / "14911-layered-eval" / "corpus" / "corpus.json"
    before = corpus.read_bytes()
    done = _run_bundle_script(copy / "sync_corpus_ground_truth.py", "--check")
    assert done.returncode == 1, (
        f"--check accepted a corpus block nothing authors:\n{done.stdout}\n{done.stderr}")
    assert "T-alias" in done.stderr and "DRIFT" in done.stderr, done.stderr
    write = _run_bundle_script(copy / "sync_corpus_ground_truth.py")
    assert write.returncode == 1, (
        f"write mode published an adjudication with an orphaned block:\n{write.stdout}")
    assert corpus.read_bytes() == before, "write mode rewrote the corpus despite the orphan"


def test_classify_refuses_to_publish_an_unclassified_row_in_WRITE_mode(tmp_path):
    """⛔ THE DOCSTRING'S PROMISE HELD ONLY UNDER `--check` (review of 552f4e6, P3).

    "A row whose two roles are not both recognised FAILS the run (`unclassified`), so no row is
    silently bucketed into 'spurious'" — but the `return 1` sat inside `if "--check" in argv:`, so
    the documented regeneration (`python3 classify_nand.py`) printed the warning to stderr, WROTE
    `nand-classification.json` and `TABLE.md`, and returned 0. `sync_corpus_ground_truth.py` then
    wrote that incomplete adjudication into the corpus. The exit status is the only thing a lane or
    CI reads.

    Mutation that reds it: put the `return 1` back behind `if "--check" in argv:`.
    """
    import shutil
    bundle = REPO / "docs" / "evidence"
    copy = tmp_path / "14911-nand-audit"
    shutil.copytree(bundle / "14911-nand-audit", copy,
                    ignore=shutil.ignore_patterns("__pycache__"))
    for sibling in ("14911-rerun-stages14", "14911-layered-eval"):
        (tmp_path / sibling).symlink_to(bundle / sibling)
    # drop one MATRIX cell the committed rows USE (6 rows in T-alias), so re-classifying them
    # can only come out `unclassified` — the labels are genuinely incomplete. The fixture line
    # goes BEFORE the `__main__` guard: appended after it, it would run once `main()` had already
    # returned, and the run would exit 0 over a module it never touched.
    classifier = copy / "classify_nand.py"
    text = classifier.read_text()
    guard = 'if __name__ == "__main__":'
    assert guard in text
    classifier.write_text(text.replace(
        guard,
        'MATRIX["T-alias"].pop(("REGISTERED_ENTITY", "RENEWAL_SIGNED"), None)  '
        '# test fixture: an incomplete adjudication\n\n' + guard, 1))

    classification = copy / "nand-classification.json"
    table = copy / "TABLE.md"
    keep = (classification.read_bytes(), table.read_bytes())
    for mode in ([], ["--check"]):
        done = _run_bundle_script(copy / "classify_nand.py", *mode)
        assert done.returncode == 1, (
            f"classify_nand.py {' '.join(mode) or '(write mode)'} exited "
            f"{done.returncode} over an incomplete adjudication:\n{done.stdout}\n{done.stderr}")
        assert "UNCLASSIFIED" in done.stderr, done.stderr
        assert (classification.read_bytes(), table.read_bytes()) == keep, (
            f"classify_nand.py {' '.join(mode) or '(write mode)'} WROTE an incomplete "
            "adjudication — a run that fails must publish nothing")


def test_the_three_check_modes_pass_on_the_PRISTINE_tree(tmp_path):
    """⛔ THE ONLY `--check` INVOCATION WAS AGAINST A PERTURBED COPY, so the invariant those
    modes exist for was never actually gated (review of d3fa9abb, P2).

    Every other test in this file proves a check mode REJECTS drift. None proved it ACCEPTS the
    committed tree, and no workflow runs the scripts either — measured: widening one authored
    needle in `classify_nand.py` (`("RENEWAL_SIGNED", [("signed",)])` → `[("sign",)]`), which
    changes no classification, left the whole suite green at 57 passed / rc 0 while
    `sync_corpus_ground_truth.py --check` reported `DRIFT — 1 tier(s) … do not match the authored
    roles/matrix` and exited 1. So a lane could edit the authored adjudication, regenerate
    `TABLE.md` / `nand-classification.json`, and leave `expect.nand_ground_truth` — the ground
    truth row 24 GRADES AGAINST — stale, with every test and the rescored drift pin green.

    Mutation that reds it: widen or re-word any needle in `classify_nand.ROLES`, or hand-edit
    `corpus.json`'s `expect.nand_ground_truth`, without regenerating the other side.
    """
    import hashlib

    audit = REPO / "docs" / "evidence" / "14911-nand-audit"
    witness = {"corpus/corpus.json", "nand-operators.json", "nand-classification.json", "TABLE.md"}
    roots = (audit, REPO / "docs" / "evidence" / "14911-layered-eval")
    before = {rel: hashlib.sha256((p / rel).read_bytes()).hexdigest()
              for p in roots for rel in witness if (p / rel).exists()}
    assert len(before) >= 4, before
    for script in ("enumerate_nand.py", "classify_nand.py", "sync_corpus_ground_truth.py"):
        done = _run_bundle_script(audit / script, "--check")
        assert done.returncode == 0, (
            f"{script} --check fails on the PRISTINE committed tree — the bundle is internally "
            f"inconsistent right now:\n{done.stdout}\n{done.stderr}")
    after = {rel: hashlib.sha256((p / rel).read_bytes()).hexdigest()
             for p in roots for rel in witness if (p / rel).exists()}
    assert after == before, (
        "a `--check` mode REWROTE a committed artifact — a check that writes can never report "
        f"drift against the committed bytes. Changed: "
        f"{sorted(k for k in before if before[k] != after.get(k))}")


def test_two_distinct_operators_on_one_directed_pair_are_both_counted():
    """⛔ `point_relations` KEYED ON `(mechanism, src, dst)`, so a pair carrying two DISTINCT NAND
    operator ids kept only the first (review of a526e1fa, P1).

    `score_tier` dedupes "ONCE, by id" (its own comment) — which it could never do for a pair whose
    second id was dropped upstream. Measured on the committed runs: the artifact read-backs hold
    **63** distinct operator ids in after-run 1 and **52** in after-run 2, while row 24's
    denominator read **61** and **51**. All three collapsed operators are class (c), so the graded
    precision was the FLATTERING one — `18/61 = 0.2951` where the declared population gives
    `18/63 = 0.2857`, and `12/51 = 0.2353` where it gives `12/52 = 0.2308`.

    Mutation that reds it: restore `key = (mech, pid, peer)` in `point_relations` (the count drops
    to 1 and the pair-derived population shrinks by one).
    """
    module = _module()
    art = artifact(
        points=[{"id": "red", "text": "The dashboard palette is red."},
                {"id": "blue", "text": "The dashboard palette is blue."}],
        # the read-back reports the same directed pair from two distinct operators, and again
        # from the far endpoint — exactly the shape the committed artifacts carry
        expanded={"red": [{"mechanism": "NAND", "related_id": "blue", "operator_id": "op-1"},
                          {"mechanism": "NAND", "related_id": "blue", "operator_id": "op-2"}],
                  "blue": [{"mechanism": "NAND", "related_id": "red", "operator_id": "op-1"},
                           {"mechanism": "NAND", "related_id": "red", "operator_id": "op-2"}]})
    art["tier"], art["profile"] = "T-cross-document", "core"
    core = {**PROFILE, "id": "core"}
    score = module.score_tier(tier({"nand_ground_truth": _NAND_GT}, "T-cross-document"), art, core)
    assert score["measured"]["nand_operators"] == 2, (
        f"two distinct operators on one directed pair must be TWO operators, not one: "
        f"{score['measured']['nand_operators']}")
    ids = {r["operator_id"] for r in score["nand_operators"]}
    assert ids == {"op-1", "op-2"}, ids


def test_row_24_is_unmeasured_when_a_declared_tier_profile_wrote_no_artifact(tmp_path):
    """⛔ EVERY GUARD IN `_aggregate_nand` ITERATES THE ROWS IT WAS GIVEN, so a declared
    `(tier, profile)` with NO artifact vanished from row 24's denominator with nothing naming it —
    the "a tier would otherwise vanish unnoticed" failure the absolute per-row rule exists for, one
    level up (review of a526e1fa, P2).

    Reproduced on a copy of `after-run1/` with the two `t_mitigation` artifacts removed: the row
    read `0.3396 FAIL`, `population_ok: true`, `fully_unscored: []` over 53 operators, silently.
    `main` now compares the scored set against the corpus × profile cross-product and makes the row
    UNMEASURED, naming the absent rows.

    Mutation that reds it: drop `and not missing` from `_nand_population_guard`, or stop passing
    `missing_rows` from `main`.
    """
    import json as _json
    import shutil

    runs = REPO / "docs" / "evidence" / "14911-rerun-stages14" / "after-run1"
    copy = tmp_path / "after-run1"
    shutil.copytree(runs, copy)
    for name in ("tier-core-t_mitigation.json", "tier-product_strategy-t_mitigation.json"):
        (copy / name).unlink()
    out = tmp_path / "scores.json"
    done = _run_bundle_script(BUNDLE / "score_tiers.py", "--artifacts", str(copy), "--out", str(out))
    assert done.returncode == 0, done.stderr
    row = next(r for r in _json.loads(out.read_text())["thresholds"] if r["ref"] == "24")
    assert row["missing_rows"] == ["T-mitigation/core", "T-mitigation/product-strategy"], row
    assert row["population_ok"] is False, (
        "a declared (tier, profile) that wrote NO artifact graded as a smaller population "
        f"instead of an unmeasured one: {row}")
    assert row["value"] is None and row["verdict"] == "UNMEASURED", row


@pytest.mark.parametrize("arm", ["refused", "error"])
def test_row_24_is_unmeasured_when_a_declared_artifact_is_refused_or_crashed(
        tmp_path, arm):
    """⛔ THE ARTIFACT EXISTS AND GRADED NOTHING — the same rule as `missing_rows`, one step
    further in (review of e521762, P2).

    `run_tiers.py` writes `ok: False` with a `refused` reason (staleness) or an `error` (any
    exception). The scorer used to record only the REFUSED arm as unmeasured; the CRASHED arm fell
    through to `score_tier`, produced an empty measurement, and then counted as PRESENT — outside
    `missing_rows` and outside `fully_unscored`, i.e. graded by nothing and named by nothing.

    Reproduced on a copy of `after-run1/` with 25 of its 26 artifacts replaced by `ok: False`
    stubs (one clean row kept): row 24 read `value 1.0 / PASS / population_ok true /
    missing_rows [] / fully_unscored []` over ONE operator. Both arms (refused and crashed) did.

    ⛔ EACH ARM GETS ITS OWN FIXTURE (review of 3ba08f78, P3): the first version stubbed both arms in
    ONE fixture that kept two REFUSED rows, so those two rows satisfied every assertion on their own
    and the CRASHED arm could be reverted — measured — with the test still green (`unmeasured_rows`
    fell 25 → 2 and the row stayed UNMEASURED only because `missing_rows` caught it). Parameterised
    over the arm, so a regression of either one reds the case that owns it.

    Mutation that reds it: restore the `and artifact["refused"]` condition (kills the `error` case),
    or stop naming non-`ok` artifacts in `unmeasured_rows`.

    ⛔ IT DOES NOT PIN THE GUARD TERM, and saying it did was false (measured, review of 86a069dc P3):
    this fixture stubs ALL 26 artifacts, so `written == 0` and `population_ok` is already False via
    `bool(written)` — dropping `and not unmeasured` from `_nand_population_guard` left the whole file
    green. The PARTIAL bundle, where the term is the only thing that decides, is
    `test_row_24_is_unmeasured_when_some_artifacts_are_ok_and_some_graded_nothing` below; without it
    that one-term revert grades a denominator that silently lost two rows (a false `population_ok`).
    """
    import json as _json
    import shutil

    runs = REPO / "docs" / "evidence" / "14911-rerun-stages14" / "after-run1"
    copy = tmp_path / "after-run1"
    shutil.copytree(runs, copy)
    stubbed = 0
    for path in sorted(copy.glob("tier-*.json")):
        payload = _json.loads(path.read_text())
        if not payload.get("ok"):
            continue
        # THIS ARM ONLY: a refused stub carries `refused`, a crashed one carries `error`.
        payload = {"tier": payload["tier"], "profile": payload["profile"], "ok": False,
                   arm: "test stub"}
        path.write_text(_json.dumps(payload))
        stubbed += 1
    assert stubbed == 26, f"the fixture stubs every ok artifact ({stubbed} of 26)"

    out = tmp_path / "scores.json"
    done = _run_bundle_script(BUNDLE / "score_tiers.py", "--artifacts", str(copy), "--out", str(out))
    assert done.returncode == 0, done.stderr
    row = next(r for r in _json.loads(out.read_text())["thresholds"] if r["ref"] == "24")
    assert len(row["unmeasured_rows"]) == stubbed, (
        f"every declared row whose artifact is `ok: false` (arm={arm}) graded NOTHING and must be "
        f"named — {len(row['unmeasured_rows'])} of {stubbed}: {row}")
    # ⛔ DISJOINT from `missing_rows`: the file EXISTS, it just graded nothing. A row in both lists
    # means the published definition ("produced NO artifact at all") is false.
    assert not (set(row["unmeasured_rows"]) & set(row["missing_rows"])), (
        f"a row with an artifact on disk was reported as MISSING as well: "
        f"{sorted(set(row['unmeasured_rows']) & set(row['missing_rows']))}")
    assert row["population_ok"] is False, (
        f"a {arm} artifact graded as a smaller population instead of an unmeasured one: {row}")
    assert row["value"] is None and row["verdict"] == "UNMEASURED", row


def test_row_24_is_unmeasured_when_some_artifacts_are_ok_and_some_graded_nothing(tmp_path):
    """⛔ THE PARTIAL BUNDLE IS THE CASE THE GUARD TERM DECIDES, and nothing pinned it (review of
    86a069dc, P3). The all-stubbed fixture above leaves `written == 0`, so `population_ok` is
    already False via `bool(written)` and `and not unmeasured` never decides anything; dropping it
    left the whole file green.

    With 2 of 26 artifacts `ok: false` and 24 healthy, `written` is **57** — a population that GRADES.
    Measured on this fixture: the shipped scorer gives `population_ok: false` / `value: null` /
    `UNMEASURED`; a mutant that drops `and not unmeasured` gives `population_ok: true` /
    **0.2632 (15/57)** / `FAIL` over a denominator that silently lost two rows. The mutant is a graded
    FAIL, not a PASS — what it manufactures is a FALSE `population_ok`, which is the admission that
    lets a shrunken denominator be graded at all.

    Mutation that reds it: drop `and not unmeasured` from `_nand_population_guard`, or stop passing
    `unmeasured_rows` from `main` into `_aggregate_nand`.
    """
    import json as _json
    import shutil

    runs = REPO / "docs" / "evidence" / "14911-rerun-stages14" / "after-run1"
    copy = tmp_path / "after-run1"
    shutil.copytree(runs, copy)
    stubbed = 0
    for path in sorted(copy.glob("tier-*.json")):
        payload = _json.loads(path.read_text())
        if not payload.get("ok") or stubbed >= 2:
            continue
        path.write_text(_json.dumps({"tier": payload["tier"], "profile": payload["profile"],
                                     "ok": False, "error": "test stub"}))
        stubbed += 1
    assert stubbed == 2, stubbed

    out = tmp_path / "scores.json"
    done = _run_bundle_script(BUNDLE / "score_tiers.py", "--artifacts", str(copy), "--out", str(out))
    assert done.returncode == 0, done.stderr
    row = next(r for r in _json.loads(out.read_text())["thresholds"] if r["ref"] == "24")
    assert len(row["unmeasured_rows"]) == 2, row["unmeasured_rows"]
    assert row["value_written"] and row["value_written"] > 10, (
        f"the fixture must leave a population that could otherwise GRADE: {row['value_written']}")
    assert row["population_ok"] is False, (
        f"24 healthy rows plus 2 that graded nothing is an UNMEASURED population, not a smaller "
        f"one: {row}")
    assert row["value"] is None and row["verdict"] == "UNMEASURED", row


def test_row_24_denominator_equals_the_read_backs_distinct_operator_count():
    """The drift pin for the P1 above, at the bundle level: row 24's `value_written` must equal the
    number of DISTINCT NAND operator ids the scored artifacts' read-backs hold (63 / 52 for the two
    after runs), and the audit's census must agree with that same number.

    This pins the committed FILES against the artifacts; the scorer regression that produced the
    61 / 51 denominator is pinned by `test_two_distinct_operators_on_one_directed_pair_are_both_counted`
    (a behavioural test on a synthetic artifact), and the reverse direction — a regenerated scorer
    whose output was never written back to `rescored-*.json` — by
    `test_the_rescored_artifacts_are_what_the_committed_scorer_emits`. Together they bracket it; this
    one alone would stay green if the scorer regressed without the artifacts being regenerated.

    Mutation that reds it: hand-edit a `rescored-*.json`'s `value_written`, or an audit census that
    stops counting distinct operator ids.
    """
    import glob
    audit = REPO / "docs" / "evidence" / "14911-nand-audit"
    runs = REPO / "docs" / "evidence" / "14911-rerun-stages14"
    census = json.loads((audit / "nand-operators.json").read_text())["census"]
    for run, expected in (("after-run1", 63), ("after-run2", 52)):
        ids = set()
        for path in glob.glob(str(runs / run / "tier-*.json")):
            art = json.loads(Path(path).read_text())
            for pid, rows in (art.get("expanded") or {}).items():
                for rel in rows:
                    if (rel.get("mechanism") or "").upper() != "NAND":
                        continue
                    ids.add(rel.get("operator_id") or f"pair:{pid}:{rel.get('related_id')}")
        assert len(ids) == expected, (run, len(ids))
        rescored = json.loads((audit / f"rescored-{run}.json").read_text())
        row = next(r for r in rescored["thresholds"] if r["ref"] == "24")
        assert row["value_written"] == expected, (
            f"{run}: row 24 grades {row['value_written']} operators but the read-back holds "
            f"{expected} distinct ids — a pairwise dedupe is dropping operators")
        assert census[run]["distinct_graph_operators"] == expected, census[run]
