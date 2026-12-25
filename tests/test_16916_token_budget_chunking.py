"""#16916 — token-budget chunk sizing for sessions and documents.

Coarse behaviour tests, not shape pins:

* dense code / JSON / CJK respect the token budget with zero discard;
* short conversational turns fill a chunk up to the turn guardrails;
* an oversized single turn is split inside itself and never alters or drops
  any other turn (delta-only safety, matching `capture_spool`);
* chunk budget config access is fail-loud (invalid env values raise).
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tortoise import extractor_v2 as v2  # noqa: E402, RUF100

_ENV_KNOBS = (
    "TORTOISE_EXTRACTOR_CHUNK_TOKENS",
    "TORTOISE_EXTRACTOR_CHUNK_MIN_TURNS",
    "TORTOISE_EXTRACTOR_CHUNK_MAX_TURNS",
    "TORTOISE_EXTRACTOR_DOCUMENT_PIECE_TOKENS",
)


@pytest.fixture(autouse=True)
def _clean_budget_env(monkeypatch):
    for name in _ENV_KNOBS:
        monkeypatch.delenv(name, raising=False)


def _edus(n: int, *, text_fn):
    return [{"index": i, "role": "user", "text": text_fn(i)} for i in range(n)]


def _chunk_tokens(chunk):
    return v2._chunk_token_estimate(v2._edus_to_text(chunk))


def test_dense_code_json_and_cjk_respect_the_token_budget_losslessly():
    """Dense payloads are token-bounded (not char-bounded) and lose nothing."""
    dense_json = json.dumps(
        [{"id": i, "path": f"/srv/x/{i}", "ok": True,
          "value": "a" * 40} for i in range(40)], separators=(",", ":"))
    dense_code = "\n".join(
        f"def f{i}(x): return {{'k{i}': x + {i}}}  # dense" for i in range(60))
    dense_cjk = "业务逻辑与约束条件。" * 120
    for label, text in (("json", dense_json), ("code", dense_code),
                        ("cjk", dense_cjk)):
        budget = 300
        edus = _edus(4, text_fn=lambda i, t=text, lbl=label: f"{lbl}-{i}: {t}")
        chunks = v2.chunk_transcript(edus, token_budget=budget)
        assert len(chunks) > 1, f"{label}: budget must bind"
        assert all(_chunk_tokens(c) <= budget for c in chunks), (
            f"{label}: a chunk exceeded the token budget")
        assert "".join(
            e["text"] for c in chunks for e in c) == "".join(
                e["text"] for e in edus), f"{label}: zero discard"

        doc = f"# Part\n\n{text}\n\n## Tail\n\n{text}"
        pieces = v2._split_document_pieces(doc, max_tokens=budget)
        assert len(pieces) > 1, f"{label}: document budget must bind"
        assert all(v2._chunk_token_estimate(p) <= budget for p in pieces), (
            f"{label}: a document piece exceeded the token budget")
        assert "".join(pieces) == doc, f"{label}: document zero discard"


def test_joined_chunk_never_exceeds_token_budget_with_dense_plain_turns():
    """The rendered (newline-joined) chunk never exceeds token_budget.

    Each turn's plain-ASCII count is divisible by 4, so summing per-turn
    estimates adds no ceil slack for the join newlines (#16916 review P2).
    """
    edus = [{"index": i, "role": "user", "text": "a" * 4}
            for i in range(10, 50)]
    budget = 200
    chunks = v2.chunk_transcript(edus, token_budget=budget)
    assert len(chunks) > 1
    assert all(_chunk_tokens(c) <= budget for c in chunks), (
        "a newline-joined chunk exceeded the token budget")
    assert sum(len(c) for c in chunks) == len(edus)
    assert "".join(e["text"] for c in chunks for e in c) == "a" * 4 * len(edus)


def test_short_turns_pack_up_to_the_turn_guardrails_without_a_tiny_tail():
    """Short conversational turns use the max-turns guardrail and never leave
    a 1-turn final chunk when the min-turns guardrail can absorb it."""
    edus = _edus(100, text_fn=lambda i: f"ok {i}")
    chunks = v2.chunk_transcript(edus, token_budget=4000, min_turns=3,
                                 max_turns=50)
    assert [len(c) for c in chunks] == [50, 50]
    # A token budget that binds well before max_turns still packs short turns
    # full rather than splitting each turn; 97 turns leave a 1-turn tail that
    # the min-turns guardrail must absorb from the previous chunk.
    small = v2.chunk_transcript(
        _edus(97, text_fn=lambda i: f"ok {i}"),
        token_budget=80, min_turns=3, max_turns=50)
    assert len(small) > 2
    assert all(len(c) >= 3 for c in small)
    assert sum(len(c) for c in small) == 97


def test_oversized_turn_is_split_within_itself_only():
    """An oversized turn is cut inside itself; every other turn stays
    byte-identical and the oversized text loses no character."""
    giant = "{\"k\":\"" + ("x" * 4000) + "\"}"
    edus = [
        {"index": 0, "role": "user", "text": "earlier turn A"},
        {"index": 1, "role": "assistant", "text": giant},
        {"index": 2, "role": "user", "text": "earlier turn B"},
    ]
    budget = 200
    chunks = v2.chunk_transcript(edus, token_budget=budget,
                                 min_turns=3, max_turns=50)
    flat = [e for c in chunks for e in c]
    assert all(_chunk_tokens(c) <= budget for c in chunks)
    assert flat[0] == edus[0], "the preceding turn is untouched"
    assert flat[-1] == edus[2], "the following turn is untouched"
    giant_parts = [e for e in flat if e["index"] == 1]
    assert len(giant_parts) > 1, "the oversized turn really was split"
    assert all(e["role"] == "assistant" for e in giant_parts)
    assert "".join(e["text"] for e in giant_parts) == giant, (
        "delta-only safety: only the oversized turn is sliced, zero discard")


def test_chunk_budget_config_access_is_fail_loud(monkeypatch):
    """Invalid or inconsistent chunking config raises instead of silently
    falling back to a default."""
    with monkeypatch.context() as m:
        m.setenv("TORTOISE_EXTRACTOR_CHUNK_TOKENS", "not-a-number")
        with pytest.raises(ValueError):
            v2.chunk_transcript([], token_budget=None)
    with monkeypatch.context() as m:
        m.setenv("TORTOISE_EXTRACTOR_CHUNK_TOKENS", "5")  # below the floor
        with pytest.raises(ValueError):
            v2.chunk_transcript([])
    with monkeypatch.context() as m:
        m.setenv("TORTOISE_EXTRACTOR_CHUNK_MIN_TURNS", "10")
        m.setenv("TORTOISE_EXTRACTOR_CHUNK_MAX_TURNS", "5")
        with pytest.raises(ValueError):
            v2.chunk_transcript([])
    with pytest.raises(ValueError):
        v2.chunk_transcript([], token_budget=0)
    with pytest.raises(ValueError):
        v2._split_document_pieces("some rule text", max_tokens=10)
    with pytest.raises(ValueError):
        v2._split_document_pieces("", max_chars=50, max_tokens=100)
    with pytest.raises(ValueError):
        v2._split_document_pieces("   ", max_tokens=10)


def test_default_chunk_token_budget_is_8000():
    """#14927: default mechanical chunk budget is 8,000 estimated tokens."""
    assert v2._chunk_budget_config().chunk_tokens == 8000
