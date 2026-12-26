"""#17426 — PointPromoted omits the duplicate float32 embedding vector.

`PointAdded` owns the vector and its model/revision/text-hash attestation; a
`PointPromoted` snapshot only records the promotion and replays onto the point
created by `PointAdded`. These pins cover the emit seam, FalkorDB replay parity
(including historical promote rows that still carry a vector and the promote-only
journal shape) and the Postgres record plan.
"""
from __future__ import annotations

import json
import struct
from pathlib import Path
from unittest import mock

import numpy as np

from tortoise import record_projection as rp
from tortoise.embeddings import (
    EMBEDDING_DIM,
    JOURNAL_EMBEDDING_OMITTED_KEY,
    JOURNAL_VECTOR_WIDTH_F32,
    JOURNAL_VECTOR_WIDTH_KEY,
    omit_journal_embedding,
    stamp_journal_embedding,
)
from tortoise.log import EventLog
from tortoise.sdk import TortoiseSDK

_EMBED_PATCH = "tortoise.embeddings.compute_embedding"
_BATCH_PATCH = "tortoise.embeddings.encode_batch_for_store"
_DIM = EMBEDDING_DIM if isinstance(EMBEDDING_DIM, int) else 384


def _embed_a(text: str, max_tokens: int = 512):
    rng = np.random.default_rng(17426 + len(text))
    vec = rng.standard_normal(_DIM).astype(np.float32)
    vec = (vec / np.linalg.norm(vec)).astype(np.float32)
    return [float(x) for x in vec]


def _batch_a(texts, expected_dim=None):
    return [_embed_a(t) for t in texts]


def _f32_bits(vec) -> list[int]:
    return [struct.unpack("<I", struct.pack("<f", float(x)))[0] for x in vec]


def _point_props(sdk: TortoiseSDK, pid: str) -> dict:
    rows = sdk._get_proj().g.query(
        "MATCH (n:Point {id:$id}) RETURN properties(n)",
        params={"id": pid},
    ).result_set
    assert rows, f"point {pid!r} missing"
    return rows[0][0] or {}


def _events(events_dir: Path) -> list[dict]:
    out: list[dict] = []
    for path in sorted(events_dir.glob("*.jsonl")):
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                out.append(json.loads(line))
    return out


def _event_bytes(ev: dict) -> int:
    return len(json.dumps(ev, ensure_ascii=False,
                          separators=(",", ":")).encode("utf-8"))


def _sdk(tmp_path: Path, name: str, events: Path) -> TortoiseSDK:
    return TortoiseSDK(str(tmp_path / f"{name}.db"),
                       event_log_path=str(events / "events.jsonl"))


# ── emit seam unit pins ──────────────────────────────────────────────────


def test_omit_journal_embedding_drops_vector_and_declares_omission():
    vec = [float(i) / 100.0 for i in range(_DIM)]
    payload = {
        "id": "p-unit", "content": "text", "status": "live",
        "embedding": vec,
        JOURNAL_VECTOR_WIDTH_KEY: JOURNAL_VECTOR_WIDTH_F32,
        "embedding_model": "m", "embedding_revision": "r",
        "embedding_text_hash": "h", "embedding_preserved": True,
        "embedding_verbatim": True,
    }
    stamped_before = json.loads(json.dumps(payload))
    stamp_journal_embedding(stamped_before, creating=False)
    before_bytes = len(json.dumps(stamped_before, separators=(",", ":")).encode())

    omitted = omit_journal_embedding(dict(payload))
    after_bytes = len(json.dumps(omitted, separators=(",", ":")).encode())

    assert "embedding" not in omitted
    assert JOURNAL_EMBEDDING_OMITTED_KEY in omitted
    assert omitted[JOURNAL_EMBEDDING_OMITTED_KEY] is True
    for k in ("embedding_model", "embedding_revision",
              "embedding_text_hash", "embedding_preserved",
              JOURNAL_VECTOR_WIDTH_KEY):
        assert k not in omitted
    # The node's declared verbatim storage form is not a journal-only marker.
    assert omitted["embedding_verbatim"] is True
    assert after_bytes <= before_bytes * 0.10, (before_bytes, after_bytes)


def test_sdk_point_promoted_event_omits_duplicate_payload(tmp_path):
    events = tmp_path / "events"
    events.mkdir()
    with mock.patch(_EMBED_PATCH, _embed_a), mock.patch(_BATCH_PATCH, _batch_a):
        sdk = _sdk(tmp_path, "emit", events)
        try:
            pid = sdk._create_point("statement", "promote payload probe",
                                    status="draft")["id"]
            sdk._promote_point(pid)
        finally:
            sdk.close()

    evs = _events(events)
    added = [e for e in evs if e.get("type") == "PointAdded"
             and e["point"].get("id") == pid]
    promoted = [e for e in evs if e.get("type") == "PointPromoted"
                and e["point"].get("id") == pid]
    assert len(added) == 1 and len(promoted) == 1
    add_payload = added[0]["point"]
    prom_payload = promoted[0]["point"]
    assert "embedding" in add_payload
    assert add_payload["embedding_model"]
    assert "embedding_revision" in add_payload
    assert "embedding_text_hash" in add_payload

    assert "embedding" not in prom_payload
    assert prom_payload.get(JOURNAL_EMBEDDING_OMITTED_KEY) is True
    assert prom_payload["status"] == "live"
    assert "embedding_model" not in prom_payload
    assert "embedding_revision" not in prom_payload
    assert "embedding_text_hash" not in prom_payload

    # A historical PointPromoted would have re-emitted the identical vector.
    historical = dict(prom_payload)
    historical.pop(JOURNAL_EMBEDDING_OMITTED_KEY)
    historical["embedding"] = add_payload["embedding"]
    historical[JOURNAL_VECTOR_WIDTH_KEY] = JOURNAL_VECTOR_WIDTH_F32
    before = _event_bytes({"type": "PointPromoted", "point": historical})
    after = _event_bytes(promoted[0])
    assert after < before * 0.20, (before, after)


def test_point_promoted_payload_reduction_exceeds_90_percent_on_corpus_shape():
    """The issue's acceptance measure on the committed PointPromoted row shape."""
    corpus = Path(__file__).resolve().parent.parent / (
        "supabase/tests/fixtures/record_projection_journal.jsonl")
    record = next(
        r for r in (json.loads(line) for line in
                    corpus.read_text(encoding="utf-8").splitlines()
                    if line.strip())
        if r.get("type") == "PointPromoted")
    rng = np.random.default_rng(5612)
    vec = rng.standard_normal(_DIM).astype(np.float32)
    vec = (vec / np.linalg.norm(vec)).astype(np.float32)
    before_payload = dict(record["point"])
    before_payload["embedding"] = [float(x) for x in vec]
    before_payload = stamp_journal_embedding(before_payload, creating=False)
    after_payload = omit_journal_embedding(dict(before_payload))
    before = len(json.dumps(before_payload, separators=(",", ":")).encode())
    after = len(json.dumps(after_payload, separators=(",", ":")).encode())
    assert (before - after) / before >= 0.90, (before, after)


# ── FalkorDB replay parity ────────────────────────────────────────────────


def test_point_added_to_promoted_rebuild_preserves_embedding_without_reembed(
        tmp_path):
    events = tmp_path / "events"
    events.mkdir()
    with mock.patch(_EMBED_PATCH, _embed_a), mock.patch(_BATCH_PATCH, _batch_a):
        sdk = _sdk(tmp_path, "parity", events)
        try:
            pid = sdk._create_point("statement", "rebuild parity probe",
                                    status="draft")["id"]
            live_before = _point_props(sdk, pid)["embedding"]
            sdk._promote_point(pid)
            live_after = _point_props(sdk, pid)["embedding"]
            assert _f32_bits(live_after) == _f32_bits(live_before)

            def _boom(*_a, **_k):
                raise AssertionError("embedder was re-invoked during replay")

            with mock.patch(_EMBED_PATCH, side_effect=_boom), \
                    mock.patch(_BATCH_PATCH, side_effect=_boom):
                sdk._get_proj().rebuild_all(str(events), confirm_destructive=True)
            rebuilt = _point_props(sdk, pid)
            assert rebuilt.get("status") == "live"
            assert _f32_bits(rebuilt["embedding"]) == _f32_bits(live_before), (
                "PointAdded -> PointPromoted rebuild changed or dropped the "
                "journaled vector")
        finally:
            sdk.close()


def test_promote_of_cleared_vector_keeps_the_owned_null_clear(tmp_path):
    events = tmp_path / "events"
    events.mkdir()
    with mock.patch(_EMBED_PATCH, _embed_a), mock.patch(_BATCH_PATCH, _batch_a):
        sdk = _sdk(tmp_path, "cleared", events)
        try:
            pid = sdk._create_point("statement", "clear then promote",
                                    status="draft")["id"]
            assert _point_props(sdk, pid).get("embedding") is not None
            sdk._update_point(pid, embedding=None)
            assert _point_props(sdk, pid).get("embedding") is None
            sdk._promote_point(pid)
            evs = _events(events)
            prom = next(e for e in evs if e.get("type") == "PointPromoted"
                        and e["point"].get("id") == pid)
            assert "embedding" in prom["point"]
            assert prom["point"]["embedding"] is None, (
                "a vectorless node must keep the owned-null clear, not the "
                "omission marker")
            assert JOURNAL_EMBEDDING_OMITTED_KEY not in prom["point"]

            def _boom(*_a, **_k):
                raise AssertionError("embedder was re-invoked during replay")

            with mock.patch(_EMBED_PATCH, side_effect=_boom), \
                    mock.patch(_BATCH_PATCH, side_effect=_boom):
                sdk._get_proj().rebuild_all(str(events), confirm_destructive=True)
            assert _point_props(sdk, pid).get("embedding") is None, (
                "replay resurrected the cleared vector after promote")
        finally:
            sdk.close()


def test_historical_promoted_with_embedding_still_replays_bit_exact(tmp_path):
    events = tmp_path / "events"
    events.mkdir()
    pid = "p-hist-17426"
    e1 = [0.125] * _DIM
    e2 = [0.5] * _DIM
    add = {"type": "PointAdded", "initiated_by": "sdk", "projection_version": 2,
           "point": {"id": pid, "content": "historical", "status": "draft",
                     "embedding": e1,
                     JOURNAL_VECTOR_WIDTH_KEY: JOURNAL_VECTOR_WIDTH_F32,
                     "embedding_model": "m", "embedding_revision": "r",
                     "embedding_text_hash": "th"}}
    # Pre-#17426 shape: the promotion carries its own embedding and no marker.
    hist = {"type": "PointPromoted", "initiated_by": "sdk",
            "projection_version": 2,
            "point": {"id": pid, "content": "historical", "status": "live",
                      "embedding": e2,
                      JOURNAL_VECTOR_WIDTH_KEY: JOURNAL_VECTOR_WIDTH_F32}}
    log = EventLog(events / "events.jsonl")
    log.append(add)
    log.append(hist)

    def _boom(*_a, **_k):
        raise AssertionError("embedder was re-invoked during historical replay")

    sdk = TortoiseSDK(str(tmp_path / "hist.db"))
    try:
        with mock.patch(_EMBED_PATCH, side_effect=_boom), \
                mock.patch(_BATCH_PATCH, side_effect=_boom):
            sdk._get_proj().rebuild_all(str(events), confirm_destructive=True)
        props = _point_props(sdk, pid)
        assert props.get("status") == "live"
        assert _f32_bits(props["embedding"]) == _f32_bits(e2), (
            "historical PointPromoted embedding must remain backward-compatible")
    finally:
        sdk.close()


def test_promote_without_prior_point_added_materializes_without_vector(tmp_path):
    events = tmp_path / "events"
    events.mkdir()
    pid = "p-promote-only-17426"
    log = EventLog(events / "events.jsonl")
    log.append({
        "type": "PointPromoted", "initiated_by": "sdk",
        "projection_version": 2,
        "point": {"id": pid, "content": "only promotion survives",
                  "pointKind": "statement", "status": "live",
                  JOURNAL_EMBEDDING_OMITTED_KEY: True},
    })

    def _boom(*_a, **_k):
        raise AssertionError("promote-only replay must not re-embed")

    sdk = TortoiseSDK(str(tmp_path / "promote_only.db"))
    try:
        with mock.patch(_EMBED_PATCH, side_effect=_boom), \
                mock.patch(_BATCH_PATCH, side_effect=_boom):
            sdk._get_proj().rebuild_all(str(events), confirm_destructive=True)
        props = _point_props(sdk, pid)
        assert props.get("status") == "live"
        assert props.get("content") == "only promotion survives"
        assert props.get("embedding") is None, (
            "a promote-only journal must materialize the point without "
            "inventing or re-encoding a vector")
    finally:
        sdk.close()


# ── Postgres record projection arm ────────────────────────────────────────


def _point_insert(record: dict) -> rp.Statement:
    plan = rp.mutations_for(record, org_id="o", graph_id="g")
    hits = [s for s in plan
            if "INSERT INTO public.point" in s.sql]
    assert hits, [s.sql for s in plan]
    return hits[0]


def _insert_columns(statement: rp.Statement) -> list[str]:
    return [c.strip() for c in
            statement.sql.split("(", 1)[1].split(")", 1)[0].split(",")]


def test_record_point_promoted_omitted_embedding_preserves_existing_column():
    record = {"type": "PointPromoted", "ts": "T",
              "point": {"id": "p1", "status": "live", "content": "c",
                        JOURNAL_EMBEDDING_OMITTED_KEY: True}}
    stmt = _point_insert(record)
    columns = _insert_columns(stmt)
    assert "embedding" not in columns, (
        "an omitted-embedding PointPromoted must not name the embedding column")
    assert "status" in columns
    assert "embedding_omitted" not in columns
    assert "embedding_omitted" not in stmt.sql
    assert all("embedding_omitted" not in p for p in stmt.params
               if isinstance(p, str))
    # Even a malformed payload carrying both the marker and a vector must keep
    # the existing row's vector: the marker wins at the record boundary too.
    both = {"type": "PointPromoted", "ts": "T",
            "point": {"id": "p1", "status": "live",
                      "embedding": [0.1, 0.2],
                      JOURNAL_EMBEDDING_OMITTED_KEY: True}}
    assert "embedding" not in _insert_columns(_point_insert(both))


def test_record_historical_point_promoted_with_embedding_still_writes_vector():
    vector = [0.125, 0.5, 0.25]
    record = {"type": "PointPromoted", "ts": "T",
              "point": {"id": "p1", "status": "live", "embedding": vector}}
    stmt = _point_insert(record)
    assert "embedding" in _insert_columns(stmt)
    assert json.dumps(vector) in stmt.params
