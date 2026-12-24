"""Performance and parity guards for connection_dispatch (#17245).

The lean containment rewrite (#14910) deleted the word-list machinery these
guards were written against, so only the guards that still name live behaviour
remain: the C-speed width table, the declaration verdict, the production-scale
timings, and the review regressions.
"""

from __future__ import annotations

import time
import unicodedata

from tortoise.connection_dispatch import (
    _WIDTH_TRANSLATE_TABLE,
    _dispatch_declared,
    _dispatch_part_of,
    _normalize_width_and_fold,
    admissible_predicates,
    containment_declarations,
    declared_relation_pairs,
    dispatch_connections,
)
from tortoise.relation_guards import REVERSED_PAIR, canonical_predicate, relation_pair_verdict


def _legacy_normalize_width_and_fold(text: object) -> str:
    s = str(text or "")
    if s.isascii():
        return s.casefold()
    mapped: list[str] = []
    for ch in s:
        decomp = unicodedata.decomposition(ch)
        if decomp.startswith(("<wide> ", "<narrow> ")):
            mapped.extend(chr(int(cp, 16)) for cp in decomp.split()[1:])
        else:
            mapped.append(ch)
    return unicodedata.normalize("NFC", "".join(mapped)).casefold()


def test_width_translate_table_covers_all_unicode_wide_and_narrow():
    expected = {
        cp: "".join(chr(int(part, 16)) for part in decomp.split()[1:])
        for cp in range(0x110000)
        if (decomp := unicodedata.decomposition(chr(cp))).startswith(("<wide> ", "<narrow> "))
    }
    assert expected == _WIDTH_TRANSLATE_TABLE


def test_normalize_width_and_fold_full_unicode_samples_and_parity():
    samples = [
        "",
        "Plain ASCII 123!",
        "ＡＩ　ｐｌａｔｆｏｒｍ — ｶﾞ ﾊﾟ",
        "ⒶⒾ ² ③ → ⛔ · ‘smart’ “quotes”",
        "Cafe\u0301 \u2126 \ufb01 \uff21\uff42\uff10",
        "日本語と한국어とEnglish — mixed\nline\tbreaks",
    ]
    for sample in samples:
        assert _normalize_width_and_fold(sample) == _legacy_normalize_width_and_fold(sample)
    # Check every codepoint in the translation table directly
    for cp in _WIDTH_TRANSLATE_TABLE:
        ch = chr(cp)
        assert _normalize_width_and_fold(ch) == _legacy_normalize_width_and_fold(ch)


def test_admissible_predicates_matches_uncached_relation_pair_verdict():
    declared = declared_relation_pairs()
    assert declared
    kinds: set[str] = {
        "",
        "unknown:kind",
        "product-strategy:product",
        "product-strategy:feature",
        "core:goal",
        "Subject",
    }
    for pairs in declared.values():
        for a, b in pairs:
            kinds.add(a)
            kinds.add(b)
    sorted_kinds = sorted(kinds)
    checked_kinds = sorted(set(sorted_kinds[:15]) | {"dev:api", "dev:software", "core:goal"})
    for k1 in checked_kinds:
        for k2 in checked_kinds:
            expected: list[dict] = []
            for pred in declared:
                verdict = relation_pair_verdict(
                    pred, k1, k2, declared=declared, inherit_skos_broader=True
                )
                if verdict.accepted:
                    spelling = canonical_predicate(verdict.predicate, declared) or verdict.predicate
                    expected.append({"predicate": spelling, "orientation": "forward"})
                elif verdict.outcome == REVERSED_PAIR:
                    spelling = canonical_predicate(verdict.predicate, declared) or verdict.predicate
                    expected.append({"predicate": spelling, "orientation": "reversed"})
            assert admissible_predicates(k1, k2, declared) == expected


def test_dispatch_connections_300_turns_production_scale_under_2s():
    n_prod = 4
    n_feat = 16
    entities = [
        {"name": f"Product{p}", "kind": "product-strategy:product", "type": "object"}
        for p in range(n_prod)
    ] + [
        {"name": f"Feature{f}", "kind": "product-strategy:feature", "type": "object"}
        for f in range(n_feat)
    ]
    points = [
        {
            "content": f"Product{f % n_prod} includes Feature{f}.",
            "about_entities": [f"Product{f % n_prod}", f"Feature{f}"],
            "quote": f"Product{f % n_prod} includes Feature{f}.",
        }
        for f in range(n_feat)
    ]
    embed_list = {
        "entities": entities,
        "points": points,
        "events": [],
        "relations": [],
        "operators": [],
    }
    filler = "Alpha beta gamma — delta epsilon · note → check. " * 60
    turns = []
    for i in range(300):
        t = (
            f"Turn {i} — investigating Product0 Product1 Product2 Product3 "
            f"and Feature0 Feature1 Feature2 Feature3 Feature4 — {filler}"
        )
        if i == 299:
            t += " No. Wait. That is not included."
        turns.append(t)

    # Warm pack declarations before timing
    declared_relation_pairs()
    t0 = time.perf_counter()
    res = dispatch_connections(embed_list, source_turns=turns)
    elapsed = time.perf_counter() - t0
    assert elapsed < 2.0, f"dispatch_connections took {elapsed:.3f}s on 300 turns x 3KB x 20 entities"
    assert res["stats"]["entities"] == n_prod + n_feat
    assert res["stats"]["held"] > 0
    assert len(res["decisions"]) > 0
    assert isinstance(res["relations"], list)
    assert res["warnings"] == []


def test_dispatch_connections_300_turns_unique_sentences_under_2s():
    n_prod = 4
    n_feat = 16
    entities = [
        {"name": f"Product{p}", "kind": "product-strategy:product", "type": "object"}
        for p in range(n_prod)
    ] + [
        {"name": f"Feature{f}", "kind": "product-strategy:feature", "type": "object"}
        for f in range(n_feat)
    ]
    points = [
        {
            "content": f"Product{f % n_prod} includes Feature{f}.",
            "about_entities": [f"Product{f % n_prod}", f"Feature{f}"],
            "quote": f"Product{f % n_prod} includes Feature{f}.",
        }
        for f in range(n_feat)
    ]
    embed_list = {
        "entities": entities,
        "points": points,
        "events": [],
        "relations": [],
        "operators": [],
    }
    turns = []
    for i in range(300):
        body = " ".join(
            (
                f"Note {i}s{j}: Product0 covers alpha, which is beta gamma delta epsilon check."
                if j % 10 == 0
                else f"Note {i}s{j} covers alpha beta gamma delta epsilon check."
            )
            for j in range(55)
        )
        t = (
            f"Turn {i} — investigating Product0 Product1 Product2 Product3 "
            f"and Feature0 Feature1 Feature2 Feature3 Feature4 — {body}"
        )
        if i == 299:
            t += f" No {i}. Wait. That is not included."
        turns.append(t)

    declared_relation_pairs()
    t0 = time.perf_counter()
    res = dispatch_connections(embed_list, source_turns=turns)
    elapsed = time.perf_counter() - t0
    assert elapsed < 2.0, (
        f"dispatch_connections took {elapsed:.3f}s on 300 unique-sentence turns x 3KB x 20 entities"
    )
    assert res["stats"]["entities"] == n_prod + n_feat
    assert res["stats"]["held"] > 0
    assert len(res["decisions"]) > 0
    assert res["warnings"] == []


def test_review_regressions_unhashable_kind_indices_and_concurrency():
    from concurrent.futures import ThreadPoolExecutor

    # 1. Unhashable kind in store_entities must not raise TypeError
    declared = declared_relation_pairs()
    assert declared
    decl_stats: dict = {"held": 0, "no_candidate": 0, "truncated": 0}
    res_unhash = _dispatch_declared(
        {"points": [{"content": "StratA addresses GoalA."}]},
        [{"name": "StratA", "kind": "core:strategy", "type": "object", "items": [0]}],
        declared,
        decider=None,
        escalate=None,
        stats=decl_stats,
        store_entities=[{"name": "GoalA", "kind": ["bad"], "type": "object", "id": "bad1"}],
        source_turns=["StratA addresses GoalA."],
    )
    assert res_unhash == []

    # 2. Out-of-range synthetic item indices never raise KeyError in part_of or declared
    decls = containment_declarations(declared)
    p_stats: dict = {"held": 0, "no_candidate": 0, "truncated": 0}
    assert isinstance(
        _dispatch_part_of(
            {"points": []},
            [
                {"name": "ProductA", "kind": "product-strategy:product", "type": "object", "items": [0]},
                {"name": "FeatureA", "kind": "product-strategy:feature", "type": "object", "items": [0]},
            ],
            decls,
            decider=None,
            escalate=None,
            stats=p_stats,
            source_turns=[],
        ),
        list,
    )
    d_stats: dict = {"held": 0, "no_candidate": 0, "truncated": 0}
    assert isinstance(
        _dispatch_declared(
            {"points": []},
            [
                {"name": "StratA", "kind": "core:strategy", "type": "object", "items": [0]},
                {"name": "GoalA", "kind": "core:goal", "type": "object", "items": [0]},
            ],
            declared,
            decider=None,
            escalate=None,
            stats=d_stats,
            source_turns=[],
        ),
        list,
    )

    # 3. 4-thread concurrent dispatch_connections with shared entity names
    #    across distinct captures matches the single-threaded baseline.
    conc_cases = []
    for i in range(8):
        p_name = "Product0"
        f_name = "Feature0"
        emb = {
            "entities": [
                {"name": p_name, "kind": "product-strategy:product", "type": "object"},
                {"name": f_name, "kind": "product-strategy:feature", "type": "object"},
            ],
            "points": [
                {
                    "content": f"{p_name} includes {f_name}.",
                    "quote": f"{p_name} includes {f_name}.",
                    "about_entities": [p_name, f_name],
                }
            ],
            "events": [],
            "relations": [],
            "operators": [],
        }
        turns_i = [f"{p_name} includes {f_name}."]
        if i % 2 == 1:
            turns_i.append(f"No. Wait. {p_name} does not include {f_name}.")
        conc_cases.append((emb, turns_i))
    baselines = [
        dispatch_connections(emb, source_turns=turns_i)
        for emb, turns_i in conc_cases
    ]
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(
            pool.map(
                lambda case: dispatch_connections(case[0], source_turns=case[1]),
                conc_cases,
            )
        )
    assert len(results) == 8
    for res, baseline in zip(results, baselines, strict=True):
        assert res["warnings"] == []
        assert res["decisions"] == baseline["decisions"]
        assert res["relations"] == baseline["relations"]
    # The clean single-turn capture binds deterministically; the contested one
    # abstains (held) without a decide rung.
    clean = [d for d in baselines[0]["decisions"] if d.get("family") == "part_of"]
    contested = [d for d in baselines[1]["decisions"] if d.get("family") == "part_of"]
    assert clean and clean[0]["band"] == "band"
    assert contested and contested[0]["band"] == "held"
