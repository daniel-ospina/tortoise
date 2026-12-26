"""Regression and calibration tests for #17442: low-cosine corroboration band
[0.42, 0.52), kind_tok leak prevention, valueproposition meta word, and
off-topic dispute floor.
"""
from __future__ import annotations

from types import SimpleNamespace

from tortoise import volunteer


def test_weak_cosine_band_blocks_single_specific_plus_meta_and_concise_title():
    """In [0.42, 0.52), 1 specific token + 1 meta word (or a 1-token concise
    :Object title) must NOT pass; >= 2 specific tokens OR >= 0.52 OR un-embedded
    (None) must still pass.
    """
    window = "refactor python component error handling in local script"
    w_toks = volunteer._significant_tokens(window)

    # 1 specific ('python') + 1 meta ('component') with weak dense cosine 0.46 -> BLOCK
    weak_obj = {
        "id": "obj_weak_01",
        "content": "Python runtime component architecture",
        "objectKind": "core:component",
        "match_source": "hybrid",
        "scores": {"fts": 0.9, "vector": 0.46},
    }
    matched, _, _, _, _ = volunteer._entity_match_details(
        weak_obj,
        window_tokens=w_toks,
        entity_tokens=volunteer._significant_tokens(weak_obj["content"]),
        window_lower=window.lower(),
        content_text=weak_obj["content"],
        entity_type="object",
    )
    assert matched is False

    # Same weak cosine 0.46 with 1-token concise :Object title ('python model') -> BLOCK
    weak_concise = {
        "id": "obj_weak_02",
        "content": "python model",
        "objectKind": "core:standard",
        "match_source": "hybrid",
        "scores": {"fts": 0.9, "vector": 0.46},
    }
    matched_c, _, _, _, _ = volunteer._entity_match_details(
        weak_concise,
        window_tokens=w_toks,
        entity_tokens=volunteer._significant_tokens(weak_concise["content"]),
        window_lower=window.lower(),
        content_text=weak_concise["content"],
        entity_type="object",
    )
    assert matched_c is False

    # Same weak cosine 0.46 with >= 2 specific tokens ('python' + 'error') -> PASS
    corroborated_obj = {
        "id": "obj_corr_01",
        "content": "Python error handling policy",
        "objectKind": "core:policy",
        "match_source": "hybrid",
        "scores": {"fts": 0.9, "vector": 0.46},
    }
    matched_ok, _, spec_ok, _, _ = volunteer._entity_match_details(
        corroborated_obj,
        window_tokens=w_toks,
        entity_tokens=volunteer._significant_tokens(corroborated_obj["content"]),
        window_lower=window.lower(),
        content_text=corroborated_obj["content"],
        entity_type="object",
    )
    assert spec_ok >= 2
    assert matched_ok is True

    # Stronger cosine 0.56 (pinned by #17309/#17346) -> PASS even with 1 specific + 1 meta
    stronger_obj = {**weak_obj, "scores": {"fts": 0.9, "vector": 0.56}}
    matched_hi, _, _, _, _ = volunteer._entity_match_details(
        stronger_obj,
        window_tokens=w_toks,
        entity_tokens=volunteer._significant_tokens(stronger_obj["content"]),
        window_lower=window.lower(),
        content_text=stronger_obj["content"],
        entity_type="object",
    )
    assert matched_hi is True

    # Un-embedded row (scores.vector is None) -> PASS (#17309 invariant)
    unembedded_obj = {**weak_obj, "scores": {"fts": 0.9, "vector": None}}
    matched_none, _, _, _, _ = volunteer._entity_match_details(
        unembedded_obj,
        window_tokens=w_toks,
        entity_tokens=volunteer._significant_tokens(unembedded_obj["content"]),
        window_lower=window.lower(),
        content_text=unembedded_obj["content"],
        entity_type="object",
    )
    assert matched_none is True


def test_weak_cosine_band_on_points_and_dispute_hard_floor():
    """Points in [0.42, 0.52) require >= 2 specific hits; disputes respect the
    0.42 hard corroboration floor unless >= 3 specific hits, while keeping
    [0.42, 0.52) open for active counterarguments.
    """
    window = "refactor python component error handling in local script"
    w_toks = volunteer._significant_tokens(window)

    # Non-dispute :Point at 0.47 with only 1 specific ('python') + 1 meta ('component') -> BLOCK
    weak_pt = {
        "id": "pt_weak_01",
        "content": "Tortoise pins Python 3.12 for its core component CI",
        "match_source": "hybrid",
        "scores": {"fts": 0.8, "vector": 0.47},
    }
    assert volunteer._point_matches_window(
        weak_pt,
        window_tokens=w_toks,
        content_tokens=volunteer._significant_tokens(weak_pt["content"]),
        nand_tokens=set(),
        window_lower=window.lower(),
        content_text=weak_pt["content"],
        is_dispute=False,
    ) is False

    # Off-topic dispute below 0.42 with < 3 specific hits -> BLOCK
    # (uses 2 lexical overlaps 'python'+'component' so ONLY the 0.42 floor rejects it)
    offtopic_dispute = {
        "id": "pt_disp_01",
        "content": "Tortoise pins Python 3.12 for CI",
        "match_source": "hybrid",
        "scores": {"fts": 0.8, "vector": 0.31},
    }
    assert volunteer._point_matches_window(
        offtopic_dispute,
        window_tokens=w_toks,
        content_tokens=volunteer._significant_tokens(offtopic_dispute["content"]),
        nand_tokens=volunteer._significant_tokens("component deprecation pending"),
        window_lower=window.lower(),
        content_text=offtopic_dispute["content"],
        is_dispute=True,
    ) is False

    # Relevant dispute in [0.42, 0.52) stays open so counterarguments surface
    mid_dispute = {**offtopic_dispute, "scores": {"fts": 0.8, "vector": 0.46}}
    assert volunteer._point_matches_window(
        mid_dispute,
        window_tokens=w_toks,
        content_tokens=volunteer._significant_tokens(mid_dispute["content"]),
        nand_tokens=volunteer._significant_tokens("component deprecation pending"),
        window_lower=window.lower(),
        content_text=mid_dispute["content"],
        is_dispute=True,
    ) is True


def test_kind_tok_not_leaked_into_specific_queries_and_valueproposition_is_meta(monkeypatch):
    """Generic coding turns naming 'component'/'feature' must not get a free
    token hit from objectKind when the entity title does not mention it, while
    pure meta queries ('What are our active goals and decisions?') still work.
    """
    assert "valueproposition" in volunteer._GENERIC_TOPIC_META_WORDS

    fake_proj = SimpleNamespace(_is_embedded=True, g=None)

    def _fake_search(q, *, entity_type="point", **kw):
        if entity_type == "object":
            return [
                {
                    "id": "obj_kind_leak_1",
                    "entity_type": "object",
                    "_entity_type": "object",
                    "objectKind": "core:component",
                    "content": "Python wheel packaging",
                    "status": "live",
                    "match_source": "fts",
                    "scores": {"fts": 0.8, "vector": None},
                }
            ]
        return []

    monkeypatch.setattr(
        volunteer,
        "assemble_why_blocks",
        lambda proj, ids, **kw: {
            wid: {"point_id": wid, "support_chain": [], "ep": {"has_ep": False}}
            for wid in ids
        },
    )

    # Specific coding turn mentions 'component' + 'python' + 'retry' + 'timeout':
    # Entity title 'Python wheel packaging' only matches 1 token ('python');
    # objectKind 'core:component' must NOT supply a fake 2nd hit!
    res_coding = volunteer.run_volunteer_pipeline(
        fake_proj,
        [{"role": "user", "content": "Fix python retry timeout in this component"}],
        _search_fn=_fake_search,
    )
    assert res_coding["pointers"] == []

    # Pure meta query still uses kind_tok so untitled goals/components remain discoverable
    res_meta = volunteer.run_volunteer_pipeline(
        fake_proj,
        [{"role": "user", "content": "What active components and goals exist?"}],
        _search_fn=lambda q, *, entity_type="point", **kw: (
            [
                {
                    "id": "obj_meta_goal_1",
                    "entity_type": "object",
                    "_entity_type": "object",
                    "objectKind": "core:goal",
                    "content": "Active revenue milestone",
                    "status": "live",
                    "match_source": "fts",
                    "scores": {"fts": 0.8, "vector": None},
                }
            ]
            if entity_type == "object"
            else []
        ),
    )
    assert [p["id"] for p in res_meta["pointers"]] == ["obj_meta_goal_1"]
