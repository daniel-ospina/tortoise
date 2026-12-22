"""#16700 — comparisons may reuse work, never a claim decision or tenant text."""

from collections import Counter
from unittest.mock import patch

import pytest

from tortoise import extractor_v2 as ex
from tortoise.dedup_service import CallerMode, resolve_claim


def test_one_resolution_reuses_both_features_without_changing_the_decision():
    point = {"content": "Alice paid £ 50 for the December subscription."}
    priors = [
        {"id": str(i), "content": f"Bob sent {i + 2} packages to Berlin last Friday."}
        for i in range(15)
    ]
    # Count actual token and frame builds, independent of CI scheduling.
    def measure(resolve):
        counts = Counter()
        join_signs = ex._rejoin_numeric_signs
        frame = getattr(ex, "_build_frame_and_content", ex._frame_and_content)

        def tokens(seq):
            counts["tokens"] += 1
            return join_signs(seq)

        def frames(content):
            counts["frames"] += 1
            return frame(content)

        name = "_build_frame_and_content" if hasattr(ex, "_build_frame_and_content") else "_frame_and_content"
        with patch.object(ex, "_rejoin_numeric_signs", tokens), patch.object(ex, name, frames):
            decision = resolve(point, priors, mode=CallerMode.AUTHORED)
        return decision, counts

    control, before = measure(getattr(resolve_claim, "__wrapped__", resolve_claim))
    actual, after = measure(resolve_claim)
    assert actual == control
    for feature in ("tokens", "frames"):
        assert 0 < after[feature] <= before[feature] // 2, (before, after)


@pytest.mark.parametrize("mode", list(CallerMode))
@pytest.mark.parametrize(("previous", "current"), [
    ("Alice paid £ 50 at 6 pm", "Alice paid £50 at 6pm"),
    ("Alice called Bob on Monday", "Bob called Alice on Monday"),
    ("Alice approved the budget", "Alice did not approve the budget"),
    ("Zoë’s loan was €30", "Zoë’s loan was €31"),
])
def test_claim_decision_parity(mode, previous, current):
    point = {"content": current}
    priors = [{"id": "p", "content": previous}]
    expected = resolve_claim.__wrapped__(point, priors, mode=mode)
    assert resolve_claim(point, priors, mode=mode) == expected
    assert ex._claim_features(current) is None


def test_features_are_scoped_bounded_and_do_not_alias():
    text = "Bob paid £ 50 yesterday"
    with ex._claim_comparison_scope():
        state = ex._claim_features(text)
        original = ex._guard_token_seq(text)
        expected = original.copy()
        original.clear()
        ex._guard_token_seq(text).clear()
        assert ex._guard_token_seq(text) == expected
        ex._frame_and_content(text)
        assert state.tokens and state.frames
        with pytest.raises(RuntimeError, match="inner failure"), ex._claim_comparison_scope():
            inner = ex._claim_features(text)
            assert inner is not state
            ex._frame_and_content(text)
            raise RuntimeError("inner failure")
        assert not inner.frames and not inner.tokens
        assert ex._claim_features(text) is state
        assert state.tokens and state.frames
        long_text = "a" * (ex._FEATURE_TEXT_LIMIT + 1)
        assert ex._frame_and_content(long_text)[1] == ((0, long_text),)
        assert long_text not in state.tokens and long_text not in state.frames
        for i in range(ex._FEATURE_LIMIT + 1):
            assert ex._frame_and_content(f"payment {i}")[0][-1] == (1, str(i))
        assert len(state.tokens) == len(state.frames) == ex._FEATURE_LIMIT
    assert not state.tokens and not state.frames
    for _ in range(2):
        assert ex._claim_features(text) is None
        assert ex._guard_token_seq(text) == expected
    with patch.object(ex, "_build_frame_and_content", wraps=ex._build_frame_and_content) as frames, \
            patch.object(ex, "_build_guard_token_seq", wraps=ex._build_guard_token_seq) as tokens:
        ex._frame_and_content(text)
        ex._frame_and_content(text)
        assert frames.call_count == tokens.call_count == 2


def test_concurrent_resolutions_have_distinct_text_and_clear_on_failure(monkeypatch):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    from tortoise import dedup_service

    barrier = threading.Barrier(2)

    def fail(point, priors, **kwargs):
        text = point["content"]
        ex._frame_and_content(text)
        barrier.wait(timeout=10)
        state = ex._claim_features(text)
        assert set(state.frames) == set(state.tokens) == {text}
        barrier.wait(timeout=10)
        raise ValueError("classifier failure")

    monkeypatch.setattr(dedup_service, "classify_consolidation", fail)

    def attempt(text):
        with pytest.raises(ValueError, match="classifier failure"):
            resolve_claim({"content": text}, [{"id": "p", "content": "prior"}])
        assert ex._claim_features(text) is None

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(attempt, ["first claim", "second claim"]))
