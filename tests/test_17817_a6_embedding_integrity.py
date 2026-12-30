"""#17817 Slice 1 — A6 embedding integrity & Record splitter parity.

The frozen A6 outcome requires the Record turn-row splitter to keep its three
distinct batching rules apart — 4-row embedded batches, 100-row vectorless
batches, and the 32,000-character text threshold — and requires the embedding
seam to keep dimensional validity and its SKIP accounting honest (a silently
zero figure must never be readable as "the embedder ran and produced nothing",
#4488).

These are pure unit assertions over the production splitter/writer helpers, so a
better implementation of the same behaviour cannot fail them: they assert the
OBSERVABLE batch boundaries (row counts, char budget), never the SQL text.
"""

from __future__ import annotations

import pytest

from tortoise import embeddings as emb
from tortoise import record_projection as rp


def _row(key: str, *, chars: int = 10, embedding: bool = False):
    col_values: dict = {
        "content": "c" * chars,
        "search_keys": None,
        "quote": None,
    }
    if embedding:
        col_values["embedding"] = [0.1, 0.2, 0.3]
    return (key, col_values, {})


def test_record_splitter_bounds_embedded_batches_to_four_rows() -> None:
    """An embedded batch is at most `_TURN_POINT_EMBEDDED_BATCH_SIZE` (4) rows.

    The 4-row cap is what keeps a turn's Point insert inside the 5 s live write
    statement timeout under HNSW maintenance.
    """
    assert rp._TURN_POINT_EMBEDDED_BATCH_SIZE == 4
    rows = [_row(f"p{i}", embedding=True) for i in range(12)]
    chunks = rp._iter_turn_row_chunks(rows)
    assert [len(c) for c in chunks] == [4, 4, 4]
    assert [item[0] for c in chunks for item in c] == [r[0] for r in rows]


def test_record_splitter_bounds_vectorless_batches_to_one_hundred_rows() -> None:
    """A vectorless batch keeps the cheap `_TURN_ROW_BATCH_SIZE` (100) cap."""
    assert rp._TURN_ROW_BATCH_SIZE == 100
    rows = [_row(f"p{i}") for i in range(250)]
    chunks = rp._iter_turn_row_chunks(rows)
    assert [len(c) for c in chunks] == [100, 100, 50]
    assert [item[0] for c in chunks for item in c] == [r[0] for r in rows]


def test_record_splitter_splits_on_the_32000_character_threshold() -> None:
    """The text threshold is a THIRD, independent split rule."""
    assert rp._TURN_POINT_TEXT_BATCH_MAX_CHARS == 32_000
    # Each row contributes 20,000 chars: two rows exceed 32,000, so every chunk
    # holds exactly one row even though the row cap (100) is nowhere near hit.
    rows = [_row(f"p{i}", chars=20_000) for i in range(3)]
    chunks = rp._iter_turn_row_chunks(rows)
    assert [len(c) for c in chunks] == [1, 1, 1]

    # Under the threshold two rows still share a chunk.
    small = [_row(f"q{i}", chars=10_000) for i in range(2)]
    assert [len(c) for c in rp._iter_turn_row_chunks(small)] == [2]

    # A single row larger than the threshold is not dropped: it rides alone.
    huge = [_row("h0", chars=40_000), _row("h1", chars=10)]
    chunks = rp._iter_turn_row_chunks(huge)
    assert [len(c) for c in chunks] == [1, 1]
    assert chunks[0][0][0] == "h0"


def test_turn_row_has_embedding_rejects_empty_and_null_shapes() -> None:
    """An unembedable row must not be counted as embedded (ordering/coverage)."""
    assert rp._turn_row_has_embedding({"embedding": [0.1]}) is True
    assert rp._turn_row_has_embedding({"embedding": None}) is False
    assert rp._turn_row_has_embedding({}) is False
    assert rp._turn_row_has_embedding({"embedding": []}) is False
    assert rp._turn_row_has_embedding({"embedding": "[ ]"}) is False
    assert rp._turn_row_has_embedding({"embedding": "null"}) is False


def test_embed_width_degrade_drops_only_wrong_width_vectors() -> None:
    """Dimensional validity: a wrong-width vector is dropped, never stored.

    The surviving rows keep their INPUT ORDER — the caller's `vectors` list and
    the rows it embeds are the same ordering, so a drop must leave `None` in the
    dropped slot rather than shifting neighbours.
    """
    vectors = [[0.1, 0.2], [0.1, 0.2, 0.3], [0.4, 0.5]]
    out = emb._degrade_to_width(vectors, 2)
    assert out == [[0.1, 0.2], None, [0.4, 0.5]], (
        "a dropped vector must stay in its own slot so input-to-vector ordering is preserved"
    )

    # No expected width -> nothing is dropped.
    assert emb._degrade_to_width(vectors, None) == vectors


def test_note_embed_skip_is_counted_separately_from_encoded_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Skipped rows are counted as skips, never as zero-output encodes."""
    counts = {"skip": 0, "encode": 0}
    monkeypatch.setattr(
        "tortoise.embed_metering.note_skip",
        lambda n=1: counts.__setitem__("skip", counts["skip"] + int(n)),
    )
    monkeypatch.setattr(
        "tortoise.embed_metering.note_encode",
        lambda *a, **k: counts.__setitem__("encode", counts["encode"] + 1),
    )

    emb._note_embed_skip(3)
    assert counts == {"skip": 3, "encode": 0}
