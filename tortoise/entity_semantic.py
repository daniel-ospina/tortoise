"""Semantic evidence for the resolver's already visibility-filtered population."""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

_logger = logging.getLogger(__name__)
_BATCH_SIZE = 256


@dataclass
class NameVectors:
    rows: dict[str, Any]
    sparse: bool = False

    def cosine(self, left: str, right: str) -> float:
        a, b = self.rows[left], self.rows[right]
        if self.sparse:
            return sum(value * b.get(key, 0.0) for key, value in a.items())
        return float(a @ b)


def encode_names(entities: list[dict], encode_fn=None) -> NameVectors | None:
    """Normalize once, without allocating scores for pairs never compared."""
    if len(entities) < 2:
        return None
    try:
        import numpy as np

        if encode_fn is None:
            from .embeddings import _encode as encode_fn
        texts = [e["folded"] for e in entities]
        rows = {}
        width = None
        for start in range(0, len(texts), _BATCH_SIZE):
            batch = texts[start:start + _BATCH_SIZE]
            vectors, degraded = encode_fn(batch)
            if degraded and len(texts) > _BATCH_SIZE:
                # TF-IDF columns are local to a fit. Refit ALL visible names
                # together, even when only a late batch degraded.
                from .heavy_imports import import_tfidf_vectorizer

                matrix = import_tfidf_vectorizer()().fit_transform(texts).tocsr()
                sparse = {}
                for i, entity in enumerate(entities):
                    lo, hi = matrix.indptr[i:i + 2]
                    sparse[entity["id"]] = dict(zip(matrix.indices[lo:hi], matrix.data[lo:hi], strict=True))
                return NameVectors(sparse, sparse=True)
            mat = np.asarray(vectors, dtype=float)
            if (mat.ndim != 2 or len(mat) != len(batch) or not mat.shape[1]
                    or width not in (None, mat.shape[1]) or not np.isfinite(mat).all()):
                raise ValueError("invalid entity vectors")
            width = mat.shape[1]
            norms = np.linalg.norm(mat, axis=1, keepdims=True)
            norms[norms == 0] = 1
            for i, vector in enumerate(mat / norms, start):
                rows[entities[i]["id"]] = vector
        return NameVectors(rows)
    except Exception as exc:
        _logger.warning("entity semantic rung skipped (%s)", type(exc).__name__)
        return None


# Generate edges, never blocks containing all neighbours of a common seed.
# Each lateral lookup can use its own distance index. The resolver applies
# its normal thresholds, pair vetoes and review history afterwards.
_TRIGRAM = """
    SELECT a.pos, b.pos FROM pg_temp.er_admitted a
    CROSS JOIN LATERAL (
        SELECT pos, name OPERATOR(public.<->) a.name AS distance
        FROM pg_temp.er_admitted WHERE pos <> a.pos
        ORDER BY name OPERATOR(public.<->) a.name LIMIT 8
    ) b WHERE b.distance < 1
"""
_VECTOR = """
    SELECT a.pos, b.pos FROM pg_temp.er_admitted a
    CROSS JOIN LATERAL (
        SELECT pos FROM pg_temp.er_admitted WHERE pos <> a.pos AND v IS NOT NULL
        ORDER BY v OPERATOR(public.<=>) a.v LIMIT 8
    ) b WHERE a.v IS NOT NULL
"""


def _index_label(cur, members: list[dict], vectors: NameVectors | None) -> set[tuple[str, str]]:
    import json

    from psycopg2.extras import execute_values

    dense = vectors.rows if vectors and not vectors.sparse else {}
    width = len(dense[members[0]["id"]]) if dense else 0
    # pgvector's vector HNSW supports at most 2,000 dimensions. A larger
    # model still answers the lexical and trigram pairs in Python.
    use_vector = 0 < width <= 2000
    column = f"public.vector({width})" if use_vector else "text"
    cur.execute(f"CREATE TEMP TABLE er_admitted (pos integer, name text, v {column}) "
                "ON COMMIT DROP")

    def values():
        for pos, member in enumerate(members):
            row = dense[member["id"]] if use_vector else None
            literal = json.dumps(row.tolist()) if row is not None and row.any() else None
            yield pos, member["folded"], literal

    execute_values(cur, "INSERT INTO pg_temp.er_admitted VALUES %s", values(),
                   page_size=_BATCH_SIZE)
    cur.execute("CREATE INDEX er_name ON pg_temp.er_admitted USING gist "
                "(name public.gist_trgm_ops)")
    if use_vector:
        cur.execute("CREATE INDEX er_vector ON pg_temp.er_admitted USING hnsw "
                    "(v public.vector_cosine_ops)")
    cur.execute("ANALYZE pg_temp.er_admitted")
    pairs = set()
    for query in ((_TRIGRAM, _VECTOR) if use_vector else (_TRIGRAM,)):
        cur.execute(query)
        for i, j in cur:
            pairs.add(tuple(sorted((members[i]["id"], members[j]["id"]))))
    cur.execute("DROP TABLE pg_temp.er_admitted")
    return pairs


def indexed_pairs(entities: list[dict], vectors: NameVectors | None,
                  carried: tuple[str, str] | None) -> list[tuple[str, str]]:
    """No global ANN post-filter. Hidden rows must never compete for a slot."""
    from contextlib import closing

    from . import record_projection, record_serve, record_vector, record_writer

    scope = record_vector._resolve_scope(carried)
    if scope is None:
        return []
    dsn = record_writer.record_dsn()
    if not dsn:
        return []
    by_label: dict[str, list[dict]] = {}
    for entity in entities:
        by_label.setdefault(entity["label"], []).append(entity)
    pairs = set()
    try:
        with closing(record_serve.open_record(dsn)) as conn:
            try:
                with record_projection.scope_connection(conn, scope.org_id) as cur:
                    for members in by_label.values():
                        if len(members) > 1:
                            members.sort(key=lambda e: e["id"])
                            pairs.update(_index_label(cur, members, vectors))
            finally:
                conn.rollback()
    except record_projection.RecordProjectionError:
        raise
    except Exception as exc:
        # No partial rankings, raw SQL, DSN, or user data in diagnostics.
        _logger.warning("entity indexes unavailable (%s), using embedded blocks",
                        type(exc).__name__)
        return []
    return sorted(pairs)
