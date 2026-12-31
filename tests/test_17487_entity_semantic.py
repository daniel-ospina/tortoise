"""Entity review must retain semantic evidence beyond the former 2,000-row cutoff."""
from __future__ import annotations

import random
import string
import tracemalloc
from types import SimpleNamespace

import pytest

from tortoise import embeddings
from tortoise.entity_resolver import EntityScanUnavailable, entity_candidates


def _scan(names, **kwargs):
    rows = [[str(i), name, None, "role", i, None, None, []]
            for i, name in enumerate(names)]
    graph = SimpleNamespace(query=lambda _: SimpleNamespace(result_set=rows))
    return entity_candidates(graph, labels=("Subject",), limit=None, **kwargs)


def test_semantic_tail_pair_with_bounded_batches_and_no_dense_pair_matrix():
    rng = random.Random(17487)
    names = ["".join(rng.choices(string.ascii_lowercase, k=15)) for _ in range(4096)]
    names.extend(["abc one", "abc zzzzz"])
    seen = []

    def encode(texts):
        seen.append(texts)
        return [[float(t in names[-2:]), 0.0] for t in texts], False

    _scan(names[-2:], encode_fn=encode)
    seen.clear()
    visible = frozenset(map(str, range(len(names))))
    tracemalloc.start()
    try:
        rows = _scan([*names, "hidden"], visible_ids=visible, encode_fn=encode)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert [(r["id"], r["existing_id"], r["method"], r["auto_mergeable"])
            for r in rows if r["id"] == "4097"] == [("4097", "4096", "semantic", False)]
    assert max(map(len, seen)) <= 256
    assert sorted(t for batch in seen for t in batch) == sorted(names)
    assert peak < 48 * 1024**2


def test_degraded_batches_share_one_vocabulary(monkeypatch):
    names = ["alpha zebra"] + [f"{i:03x}entry" for i in range(255)] + ["alpha tango"]
    # A batch-local feature at column zero has no meaning across fits.
    monkeypatch.setattr(embeddings, "_encode", lambda texts: ([[1.0]] * len(texts), True))
    row = next(r for r in _scan(names) if r["id"] == "256")
    assert row["method"] == "fuzzy" and 0 < row["semantic_similarity"] < 0.5


def test_bad_vectors_preserve_exact_pair_but_graph_failure_is_loud(caplog):
    rows = _scan(["same", "same"], encode_fn=lambda _: ([[float("nan")], [1]], False))
    assert rows[0]["method"] == "exact" and rows[0]["semantic_similarity"] is None
    assert "semantic" in caplog.text
    with pytest.raises(EntityScanUnavailable):
        entity_candidates(SimpleNamespace())


def test_index_outage_keeps_lexical_results_but_bad_tenant_aborts(monkeypatch, caplog):
    from tortoise import record_projection, record_serve, record_writer

    monkeypatch.setattr(record_writer, "record_dsn", lambda: "configured")

    def scan():
        return _scan(["same", "same"], encode_fn=lambda _: ([[1], [1]], False),
                     carried=("org", "graph"))

    def unavailable(_):
        raise TimeoutError("sensitive")

    monkeypatch.setattr(record_serve, "open_record", unavailable)
    assert scan()[0]["method"] == "exact"
    assert "TimeoutError" in caplog.text and "sensitive" not in caplog.text
    conn = SimpleNamespace(rollback=lambda: None, close=lambda: None)
    monkeypatch.setattr(record_serve, "open_record", lambda _: conn)

    def unverified(*args):
        raise record_projection.RecordProjectionError("unverified")

    monkeypatch.setattr(record_projection, "scope_connection", unverified)
    with pytest.raises(EntityScanUnavailable):
        scan()
