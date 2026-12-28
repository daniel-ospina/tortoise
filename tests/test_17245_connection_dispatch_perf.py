"""Parity and production-scale performance tests for connection_dispatch (#17245)."""

from __future__ import annotations

import json
import time
import unicodedata

from tortoise.connection_dispatch import (
    _MAX_CHOICE_PASSAGE_CHARS,
    _WIDTH_TRANSLATE_TABLE,
    _build_source_sentence_index,
    _choice_passage,
    _dispatch_declared,
    _dispatch_part_of,
    _norm_ws_fold,
    _normalize_width_and_fold,
    _prepare_source_turns,
    _split_sentences,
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


def test_choice_passage_parity_whitespace_duplicates_quotes_and_budget():
    turns = [
        "  First turn mentioning Alpha and Beta.  ",
        "  First turn mentioning Alpha and Beta.  ",  # consecutive duplicate -> collapsed
        "Intervening note — unrelated.",
        "  First turn mentioning Alpha and Beta.  ",  # repeated after intervening -> kept
        "Second turn: Alpha includes Beta.",
    ]
    prepared = [(pt.raw_turn, pt.raw_norm_turn) for pt in _prepare_source_turns(turns)]
    got_fast = _choice_passage(
        {},
        set(),
        turns,
        anchors=["Alpha", "Beta"],
        required_quotes=["Alpha includes Beta."],
        _prepared_raw_turns=prepared,
    )
    got_slow = _choice_passage(
        {},
        set(),
        turns,
        anchors=["Alpha", "Beta"],
        required_quotes=["Alpha includes Beta."],
    )
    assert got_fast == got_slow
    assert got_fast is not None
    # Unstripped raw turn bytes preserved
    assert json.dumps(turns[0], ensure_ascii=False) in got_fast

    # Exact budget boundary (2048 chars serialized) passes; 2049 fails
    pad_len = _MAX_CHOICE_PASSAGE_CHARS - len(json.dumps("Alpha ", ensure_ascii=False))
    exact_turn = "Alpha " + ("x" * pad_len)
    assert len(json.dumps(exact_turn, ensure_ascii=False)) == _MAX_CHOICE_PASSAGE_CHARS
    exact_prep = [(exact_turn, _norm_ws_fold(exact_turn))]
    assert (
        _choice_passage(
            {},
            set(),
            [exact_turn],
            anchors=["Alpha"],
            _prepared_raw_turns=exact_prep,
        )
        == json.dumps(exact_turn, ensure_ascii=False)
    )
    over_turn = exact_turn + "y"
    over_prep = [(over_turn, _norm_ws_fold(over_turn))]
    assert (
        _choice_passage(
            {},
            set(),
            [over_turn],
            anchors=["Alpha"],
            _prepared_raw_turns=over_prep,
        )
        is None
    )

    # Full-width space inside required quote matches identically across fast/slow paths
    fw_turns = ["Alpha\u3000Beta"]
    fw_prep = [(fw_turns[0], _norm_ws_fold(fw_turns[0]))]
    for rq in ("Alpha\u3000Beta", "  Alpha\u3000Beta  "):
        got_fw_fast = _choice_passage(
            {},
            set(),
            fw_turns,
            anchors=["Alpha"],
            required_quotes=[rq],
            _prepared_raw_turns=fw_prep,
        )
        got_fw_slow = _choice_passage(
            {},
            set(),
            fw_turns,
            anchors=["Alpha"],
            required_quotes=[rq],
        )
        assert got_fw_fast == got_fw_slow
        assert got_fw_fast == json.dumps(fw_turns[0], ensure_ascii=False)
    # Bare retraction turn still matches when anchored
    ret_turns = ["Correction: that was withdrawn."]
    ret_prep = [(ret_turns[0], _norm_ws_fold(ret_turns[0]))]
    assert (
        _choice_passage(
            {},
            set(),
            ret_turns,
            anchors=["Correction: that was withdrawn."],
            required_quotes=["Correction: that was withdrawn."],
            _prepared_raw_turns=ret_prep,
        )
        == json.dumps(ret_turns[0], ensure_ascii=False)
    )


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
                if pred == "tests":
                    continue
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


def test_source_and_item_dispatch_parity():
    from tortoise.connection_dispatch import batch_entities

    turns = [
        "Harbor includes Quickstart. It works great.",
        "Correction: that was withdrawn.",
        "Is Harbor including Quickstart? Wait — maybe not.",
        "Quickstart is listed. Does it include anything?",
        "Harbor was discussed earlier. It is not included.",
        "Quickstart has no problems. Actually, maybe it does.",
        "Plain filler sentence with zero endpoints.",
        "Harbor; Quickstart — part of the suite, and maybe optional.",
        "No. Wait. Is it included?",
        "Quickstart alpha beta gamma delta epsilon.",
        "Quickstart covers alpha, which is beta gamma delta.",
        "Harbor alpha beta gamma delta epsilon.",
        "Has-and-bar Quickstart Harbor.",
        "日本語の名前と English name.",
        "!!! ... ???",
        "   ",
    ]
    pairs = [
        ("Quickstart", "Harbor"),
        ("Beta", "Alpha"),
        ("X", "Harbor"),
        ("Quickstart", "Y"),
        ("日本語", "Harbor"),
    ]
    chunks = [
        "Harbor contains search, export, and Quickstart",
        "Harbor contains features, and Quickstart is separate",
        "Unlike Acme, Harbor contains Quickstart",
        "Once installed, Harbor contains Quickstart",
        "If upgraded, Harbor contains Quickstart",
        "Harbor — a product — contains Quickstart",
        "Harbor contains search: Quickstart runs fast",
        "Harbor ships Quickstart; Beta doesn't include it",
        "foo-and-bar includes Quickstart's SSO",
        "Harbor provides X and includes Y, but I think Beta won't ship it",
        "In Harbor, Quickstart is included",
    ]
    decls = containment_declarations()
    adversarial = [f"Harbor{sep}and{sep}within Harbor works Quickstart."
                   for sep in ("’", "‘", "ʼ", "-")]
    adversarial.extend(["Harbor ships Quickstart. Is it included?",
                        "Harbor ships Quickstart. Correction: that was withdrawn.",
                        "Plain filler. Really?"])
    for text in turns + chunks + adversarial:
        for part, parent in pairs:
            for tags in ([], [part], [part, parent]):
                batch = {"entities": [{"name": part, "kind": "product-strategy:feature"},
                                      {"name": parent, "kind": "product-strategy:product"}],
                         "points": [{"content": text, "about_entities": tags}]}
                outcomes = []
                for source in (None, [text]):
                    rows = _dispatch_part_of(
                        batch, batch_entities(batch), decls, source_turns=source,
                        decider=None, escalate=None, stats={"held": 0, "no_candidate": 0})
                    outcomes.append([(r.src, r.dst, r.predicate, r.band) for r in rows])
                assert outcomes[0] == outcomes[1], (text, tags)


def test_build_source_sentence_index_prepared_parity():
    turns = [
        "First sentence. Second sentence!",
        "Line one\nline two. Paragraph break\n\nNext paragraph.",
        "Version 1.2.3 shipped via Acme Inc. and Dr. Smith, e.g. fast, i.e. ready.",
        "Ｆｕｌｌｗｉｄｔｈ　ｓｅｎｔｅｎｃｅ． Ａｎｏｔｈｅｒ！",
        "Long s te\u017ft vs\u017f. More text.",
        "Greek q Alpha\u037e Beta. Ligatures \ufb05. Paul and \ufb06. Paul.",
        "Other folds: \u00df \u0149 \u1e97 \u1e9e \ufb01 \ufb02 \ufb03 \ufb04.",
        "A. B. C!",
        "‘Smart’ “quoted” note. Repeat filler. Repeat filler.",
        "   ",
        "!!! ...",
    ]
    prepared = _prepare_source_turns(turns)
    fast = _build_source_sentence_index(turns, _prepared_turns=prepared)
    slow = _build_source_sentence_index(turns)
    assert fast == slow


def test_split_sentences_single_pass_parity():
    import re

    def _legacy_split(text: object) -> list[tuple[str, str]]:
        _text = str(text or "")
        _text = re.sub(r"(?<=\d)\.(?=\d)", "\u2024", _text)
        _text = re.sub(r"\b(Inc|Ltd|Co|Corp|vs|Dr|Mr|Mrs|Ms|St|etc)[.]",
                       "\\1\u2024", _text, flags=re.IGNORECASE)
        _text = re.sub(r"\b([ei])[.]g[.]", "\\1\u2024g\u2024", _text,
                       flags=re.IGNORECASE)
        _text = re.sub(r"\b([ei])[.]e[.]", "\\1\u2024e\u2024", _text,
                       flags=re.IGNORECASE)
        pieces = re.split(r"([.!?;]+|\n+)", _text)
        return [
            (pieces[i].replace("\u2024", "."),
             pieces[i + 1] if i + 1 < len(pieces) else "")
            for i in range(0, len(pieces), 2)
        ]

    samples = [
        "",
        "No periods here",
        "Acme Inc. released v2.5.1 vs. Beta Ltd. — e.g. fast, i.e. ready.",
        "DR. WHO? Mr. X! Mrs. Y; Ms. Z. St. Paul, etc. Done.",
        "Line 1\nLine 2\n\nLine 3... Really?!",
        "Decimal 3.14 and 0.99. Next sentence.",
        "Already\u2024protected. Next.",
    ]
    for sample in samples:
        assert _split_sentences(sample) == _legacy_split(sample)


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


def test_budget_early_exit_parity():
    declared = declared_relation_pairs()
    assert declared
    decls = containment_declarations(declared)

    # part_of: store-backed choice passage fits under 2048, hits exact 2048, and exceeds 2048
    part_embed = {
        "entities": [{"name": "FeatureX", "kind": "product-strategy:feature", "type": "object"}],
        "points": [{"content": "FeatureX is mentioned.", "about_entities": ["FeatureX"]}],
        "events": [],
        "relations": [],
        "operators": [],
    }
    part_entities = [{"name": "FeatureX", "kind": "product-strategy:feature", "type": "object", "items": [0]}]
    store_entities = [{"name": "ProductZ", "kind": "product-strategy:product", "type": "object", "id": "p1"}]

    prefix = "  FeatureX is maybe not included. "
    pad_exact = _MAX_CHOICE_PASSAGE_CHARS - len(json.dumps(prefix, ensure_ascii=False))
    exact_turn = prefix + ("a" * pad_exact)
    assert len(json.dumps(exact_turn, ensure_ascii=False)) == _MAX_CHOICE_PASSAGE_CHARS
    over_turn = exact_turn + "b"

    def _run_part(turns_list):
        captured: list[str] = []
        def _decider(items):
            captured.append(items[0][1])
            return {items[0][0]: items[0][2][0]}, {}
        stats = {"held": 0, "no_candidate": 0, "truncated": 0}
        conns = _dispatch_part_of(
            part_embed,
            part_entities,
            decls,
            decider=_decider,
            confirm=lambda *args: args[-1],
            escalate=None,
            stats=stats,
            store_entities=store_entities,
            source_turns=turns_list,
        )
        return conns, captured

    exact_conns, exact_prompts = _run_part([exact_turn])
    assert len(exact_prompts) == 3
    assert exact_conns[0].band == "choice"

    from unittest.mock import patch

    import tortoise.connection_dispatch as cd_mod

    with patch.object(
        cd_mod,
        "_choice_passage",
        side_effect=AssertionError("_choice_passage must be skipped on budget early exit"),
    ):
        over_conns, over_prompts = _run_part([over_turn])
        assert over_prompts == []
        assert over_conns[0].band == "held"
        assert "budget" in over_conns[0].evidence

        # Multi-turn combined > 2048
        t1 = "No. Wait. " + ("x" * 1050)
        t2 = "Really? " + ("y" * 1050)
        multi_conns, multi_prompts = _run_part([t1, t2])
        assert multi_prompts == []
        assert multi_conns[0].band == "held"

    # Combining-mark / whitespace turn that matches after NFC fold
    comb_turn = "  cafe\u0301 FeatureX is not included.  "
    comb_conns, comb_prompts = _run_part([comb_turn])
    assert len(comb_prompts) == 3
    assert comb_conns[0].band == "choice"

    # _dispatch_declared: singleton band passes when fitting, holds when blocking turn exceeds 2048
    decl_embed = {
        "entities": [
            {"name": "StratA", "kind": "core:strategy", "type": "object"},
            {"name": "GoalA", "kind": "core:goal", "type": "object"},
        ],
        "points": [
            {
                "content": "StratA addresses GoalA.",
                "quote": "StratA addresses GoalA.",
                "about_entities": ["StratA", "GoalA"],
            }
        ],
        "events": [],
        "relations": [],
        "operators": [],
    }
    decl_entities = [
        {"name": "StratA", "kind": "core:strategy", "type": "object", "items": [0]},
        {"name": "GoalA", "kind": "core:goal", "type": "object", "items": [0]},
    ]
    decl_small = ["StratA addresses GoalA.", "No. Wait. Is it true?"]
    decl_stats_ok = {"held": 0, "no_candidate": 0, "truncated": 0}
    decl_prompts_ok: list[str] = []
    res_ok = _dispatch_declared(
        decl_embed,
        decl_entities,
        declared,
        decider=lambda items: (decl_prompts_ok.append(items[0][1]) or ({items[0][0]: items[0][2][0]}, {})),
        escalate=None,
        confirm=lambda *args: args[-1],
        stats=decl_stats_ok,
        source_turns=decl_small,
    )
    assert res_ok
    assert res_ok[0].band == "choice"
    assert len(decl_prompts_ok) == 3

    decl_over = ["StratA addresses GoalA.", "No. Wait. " + ("z" * 2100)]
    decl_stats_over = {"held": 0, "no_candidate": 0, "truncated": 0}
    decl_prompts_over: list[str] = []
    with patch.object(
        cd_mod,
        "_choice_passage",
        side_effect=AssertionError("_choice_passage must be skipped on budget early exit"),
    ):
        res_over = _dispatch_declared(
            decl_embed,
            decl_entities,
            declared,
            decider=lambda items: (decl_prompts_over.append(items[0][1]) or ({items[0][0]: items[0][2][0]}, {})),
            escalate=None,
            stats=decl_stats_over,
            source_turns=decl_over,
        )
    assert decl_prompts_over == []
    assert res_over[0].band == "held"
    assert "budget" in res_over[0].evidence

    # Verify declared singleton band actually fires (regression test for tuple pred_variants!)
    decl_stats_band = {"held": 0, "no_candidate": 0, "truncated": 0}
    res_band = _dispatch_declared(
        decl_embed,
        decl_entities,
        declared,
        decider=None,
        escalate=None,
        stats=decl_stats_band,
        source_turns=["StratA addresses GoalA."],
    )
    assert res_band
    assert res_band[0].band == "band"
    assert res_band[0].predicate == "addresses"


def test_review_regressions_apostrophe_has_bare_unhashable_and_concurrency():
    from concurrent.futures import ThreadPoolExecutor

    # The apostrophe variants and retractions are exercised by the observable
    # source/item dispatch comparison above.

    # 3. Unhashable kind in store_entities must not raise TypeError in _admissible_cached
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

    # 4. Out-of-range synthetic item indices never raise KeyError in part_of or declared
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

    # 5. Non-consecutive duplicate turns stay counted twice in _choice_passage budget check
    dup_a = "Alpha note " + ("x" * 1020)
    mid = "Intervening note unrelated."
    assert len(json.dumps(dup_a, ensure_ascii=False)) * 2 + 1 > _MAX_CHOICE_PASSAGE_CHARS
    dup_turns = [dup_a, mid, dup_a]
    dup_prep = [(pt.raw_turn, pt.norm_turn) for pt in _prepare_source_turns(dup_turns)]
    assert (
        _choice_passage(
            {},
            set(),
            dup_turns,
            anchors=["Alpha", "Intervening"],
            _prepared_raw_turns=dup_prep,
        )
        is None
    )
    # Single consecutive duplicate collapses and fits
    consec_turns = [dup_a, dup_a]
    consec_prep = [(pt.raw_turn, pt.norm_turn) for pt in _prepare_source_turns(consec_turns)]
    assert (
        _choice_passage(
            {},
            set(),
            consec_turns,
            anchors=["Alpha"],
            _prepared_raw_turns=consec_prep,
        )
        == json.dumps(dup_a, ensure_ascii=False)
    )

    # 6. 4-thread concurrent dispatch_connections with shared entity names across distinct captures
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
        turns_i = (
            [f"Turn {j}. Unrelated operational status note." for j in range(9)]
            + [f"{p_name} includes {f_name}."]
        )
        contested = i % 2 == 1
        if contested:
            turns_i.append(f"No. Wait. {p_name} does not include {f_name}.")
        conc_cases.append((emb, turns_i, "held" if contested else "band"))
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(
            pool.map(
                lambda case: dispatch_connections(case[0], source_turns=case[1]),
                conc_cases,
            )
        )
    assert len(results) == 8
    for res, (_emb, _turns, expected_band) in zip(results, conc_cases, strict=True):
        assert res["warnings"] == []
        part_of = [d for d in res["decisions"] if d.get("family") == "part_of"]
        assert len(part_of) == 1
        assert part_of[0]["band"] == expected_band


def test_dispatch_connections_declared_300_turns_under_2s():
    n_feat = 4
    entities = [
        {"name": f"Feature{f}", "kind": "product-strategy:feature", "type": "object"}
        for f in range(n_feat)
    ] + [
        {"name": "Segment0", "kind": "product-strategy:customerSegment", "type": "object"},
    ]
    points = [
        {
            "content": f"Feature{f} addresses Segment0.",
            "about_entities": [f"Feature{f}", "Segment0"],
            "quote": f"Feature{f} addresses Segment0.",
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
    turns = [
        f"Turn {i} — Feature0 Feature1 Feature2 Feature3 Segment0 — {filler}"
        for i in range(300)
    ]
    singleton_decl = {
        "addresses": (("product-strategy:feature", "product-strategy:customerSegment"),),
    }
    declared_relation_pairs()
    t0 = time.perf_counter()
    res = dispatch_connections(embed_list, declared=singleton_decl, source_turns=turns)
    elapsed = time.perf_counter() - t0
    assert elapsed < 2.0, f"declared dispatch_connections took {elapsed:.3f}s on 300 turns x 3KB"
    assert res["stats"]["entities"] == n_feat + 1
    declared = [d for d in res["decisions"] if d["family"] == "declared"]
    assert len(declared) == n_feat
    assert {(d["src"], d["dst"]) for d in declared} == {(f"Feature{f}", "Segment0") for f in range(n_feat)}
    assert all(d["declared"] == ["addresses"] and d["band"] == d["rung"] == "held"
               and d["evidence"] == "passage budget" for d in declared)
    assert res["stats"]["held"] > 0
    assert res["warnings"] == []


def test_dispatch_connections_hierarchy_300_turns_under_2s():
    stored_theme = {"id": "obj-theme-1", "name": "Reliability Theme", "kind": "dev:theme"}
    entities = [
        {"name": "Fix retry loop", "kind": "dev:issue"},
        {"name": "Retry Hardening Epic", "kind": "dev:epic"},
    ]
    child_pt = {
        "content": "Fix retry loop belongs to Retry Hardening Epic.",
        "pointKind": "statement",
        "about_entities": ["Fix retry loop", "Retry Hardening Epic"],
        "quote": "belongs to Retry Hardening Epic",
    }
    epic_pt = {
        "content": "Retry Hardening Epic advances Reliability Theme.",
        "pointKind": "statement",
        "about_entities": ["Retry Hardening Epic"],
        "quote": "advances Reliability Theme",
    }
    embed_list = {
        "entities": entities,
        "points": [child_pt, epic_pt],
        "events": [],
        "relations": [],
        "operators": [],
    }
    filler = "Alpha beta gamma — delta epsilon · note → check. " * 60
    turns = [
        child_pt["content"],
        epic_pt["content"],
        *[f"Turn {i} — {filler}" for i in range(298)],
    ]
    prompts: list[str] = []

    def _decider(items):
        ans = {}
        for item_id, text, offered in items:
            prompts.append(text)
            ans[item_id] = (
                "Reliability Theme" if "Reliability Theme" in offered else offered[0]
            )
        return ans, {"calls": 1, "cost_usd": 0.0001, "cost_reported": True}

    declared_relation_pairs()
    t0 = time.perf_counter()
    res = dispatch_connections(
        embed_list,
        decider=_decider,
        confirm=lambda *args: args[-1],
        store_entities={"reliability theme": dict(stored_theme)},
        source_turns=turns,
    )
    elapsed = time.perf_counter() - t0
    assert elapsed < 2.0, f"hierarchy dispatch_connections took {elapsed:.3f}s on 300 turns x 3KB"
    rels = {(r["src"], r["dst"]) for r in res["relations"]}
    assert ("Reliability Theme", "Retry Hardening Epic") in rels
    epic_prompts = [p for p in prompts if "Element (potential part): Retry Hardening Epic" in p]
    assert epic_prompts
    assert all("Fix retry loop" not in p for p in epic_prompts)
