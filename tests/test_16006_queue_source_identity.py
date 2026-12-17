"""#16006 — carry verified document source identities through the capture queue.

Coarse end-to-end coverage across the Python spool, document ingest adapter,
and extraction hand-off (`_edus_from_conversation`), plus TS golden parity:
1. Verified multi-author document turns flow through `source_turn_from_document`
   -> `write_spool_entry` -> `flush_spool` -> `extractor_v2._edus_from_conversation`
   preserving `doc_id`/`source_id`/`source_ref`, while unlabelled turns remain
   byte-identical and identity changes force a log rewrite.
2. Ingest adapter refuses tampered digests, invalid keys, whitespace-only
   identities, and payloads exceeding `MAX_INGEST_BINARY_BYTES` (before hashing).
3. Corrupt or whitespace-only identities non-destructively preserve any existing
   spooled entry + its byte count and deduplicate refusal records (`_record_refusal`).
4. Standing `409 capture_recording_disabled` outranks transient `402`/`429` refusals.
"""
from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tortoise import capture_spool as spool
from tortoise import document_ingest as ingest
from tortoise import extractor_v2 as v2
from tortoise.capture_spool import (
    DISCARD_CORRUPT_IDENTITY,
    FlushSummary,
    PostOutcome,
    Snapshot,
    _record_capture_status,
    capture_key,
    content_digest,
    flush_spool,
    read_capture_status,
    read_discards,
    read_spool_turns,
    write_spool_entry,
)
from tortoise.document_ingest import (
    REASON_DIGEST_MISMATCH,
    REASON_NOT_BYTES,
    REASON_SOURCE_IDENTITY_INVALID,
    REASON_TOO_LARGE,
    DocumentIngestError,
    source_turn_from_document,
)
from tortoise.source_identity import SourceKey, compute_content_hash


def _snapshot(session_id: str, turns: list[dict], **kw) -> Snapshot:
    return Snapshot(
        session_id=session_id,
        turns=turns,
        source="t.claude.jsonl",
        machine_id="m" * 64,
        harness="claude",
        **kw,
    )


# Golden values pinned IDENTICAL across Python and TS (`tortoise-capture.test.ts`).
UNLABELLED = [{"role": "user", "content": "one"}]
UNLABELLED_DIGEST = (
    "6136cfdc4a52aac46eb1b49e59677d5f568d7b93b0b79cb9187eacf5905cd092")
UNLABELLED_KEY = (
    "4a57c8aaa69b17b64d2962b31f9f0d05ff49b8c606b7edacc82aba5a17664701")

LABELLED = [
    {"role": "user", "content": "one", "doc_id": "doc-a", "source_ref": "r"},
]
LABELLED_DIGEST = (
    "fb8c5bc199d064b72bc15aba546868de60bbfba0da5649730e408d0d0c44fb47")
LABELLED_KEY = (
    "baf711085198664267dba7fc14000bc27715e42a5d61b83c4c475c094d4b04d1")


def test_verified_document_ingest_to_spool_flush_and_extractor_edus_preserves_multi_author_identities(
    tmp_path,
):
    """Unlabelled legacy digest/key byte-identity, TS golden parity, spool
    round-trip, append-vs-rewrite on identity change, and real `flush_spool`
    -> `_edus_from_conversation` multi-author provenance preservation.
    """
    legacy = hashlib.sha256(
        json.dumps(UNLABELLED, separators=(",", ":"), ensure_ascii=False)
        .encode("utf-8", "surrogatepass"),
    ).hexdigest()
    assert content_digest(UNLABELLED) == legacy == UNLABELLED_DIGEST
    assert capture_key("s1", UNLABELLED) == UNLABELLED_KEY
    assert content_digest([{"content": "one", "role": "user"}]) == UNLABELLED_DIGEST

    assert content_digest(LABELLED) == LABELLED_DIGEST
    assert capture_key("s1", LABELLED) == LABELLED_KEY

    key_a = SourceKey(id="src-alice", url="https://example.com/alice.md", exists=True)
    key_b = SourceKey(id="src-bob", url="https://example.com/bob.md", exists=True)
    raw_a = b"Alice states the target budget is 400k EUR."
    raw_b = b"Bob states the target budget is 600k EUR."
    turn_a = source_turn_from_document(
        key_a, raw_a, compute_content_hash(raw_a), doc_id="doc-alice", source_ref="alice.md",
    )
    turn_b = source_turn_from_document(
        key_b, raw_b, compute_content_hash(raw_b), doc_id="doc-bob", source_ref="bob.md",
    )

    line = spool._serialise_turn({**turn_a, "unrelated": "drop-me"})
    assert json.loads(line) == turn_a
    assert spool._parse_turns(line.encode("utf-8")) == [turn_a]

    # Identity change on an existing prefix turn forces a rewrite (no stale label left)
    write_spool_entry(tmp_path / "rewrite", _snapshot(
        "s-rw", [{"role": "user", "content": "one", "doc_id": "old-doc"}],
    ))
    write_spool_entry(tmp_path / "rewrite", _snapshot("s-rw", [
        {"role": "user", "content": "one", "doc_id": "new-doc"},
        {"role": "assistant", "content": "two"},
    ]))
    assert [t.get("doc_id") for t in read_spool_turns(tmp_path / "rewrite", "s-rw")] == [
        "new-doc", None,
    ]

    # End-to-end spool -> dedup -> flush -> extractor_v2._edus_from_conversation
    spool_root = tmp_path / "pipeline"
    first = write_spool_entry(spool_root, _snapshot("s-multi", [turn_a, turn_b]))
    second = write_spool_entry(spool_root, _snapshot("s-multi", [turn_a, turn_b]))
    assert first["written"] is True and second["written"] is False

    posted: list[dict] = []

    def _post(payload: dict) -> PostOutcome:
        posted.append(payload)
        return PostOutcome(ok=True, status=200, body={"extracted": 2})

    summary = flush_spool(spool_root, _post)
    assert summary.filed == 1 and len(posted) == 1
    assert posted[0]["conversation"] == [turn_a, turn_b]

    edus = v2._edus_from_conversation(posted[0]["conversation"])
    assert [edu.get("source_ref") for edu in edus] == ["doc-alice", "doc-bob"]


def test_document_ingest_refuses_tampering_oversized_and_whitespace_identities():
    """`source_turn_from_document` refuses untrusted keys, digest mismatches, non-bytes,
    oversized binary payloads before hashing, non-string identities, and whitespace strings.
    """
    raw = b"Verified body"
    digest = compute_content_hash(raw)
    key = SourceKey(id="src_abc", url="https://example.com/doc.md", exists=True)

    with pytest.raises(DocumentIngestError) as exc_bad_key:
        source_turn_from_document("not-a-SourceKey", raw, digest)
    assert exc_bad_key.value.reason == REASON_SOURCE_IDENTITY_INVALID

    with pytest.raises(DocumentIngestError) as exc_blank_id:
        source_turn_from_document(SourceKey(id="   ", url="https://example.com/doc.md"), raw, digest)
    assert exc_blank_id.value.reason == REASON_SOURCE_IDENTITY_INVALID

    with pytest.raises(DocumentIngestError) as exc_digest:
        source_turn_from_document(key, raw, "0" * 64)
    assert exc_digest.value.reason == REASON_DIGEST_MISMATCH

    with pytest.raises(DocumentIngestError) as exc_bytes:
        source_turn_from_document(key, "not bytes", digest)  # type: ignore[arg-type]
    assert exc_bytes.value.reason == REASON_NOT_BYTES

    # Oversized payload is refused with mismatched fake digest too -> proves size guard runs BEFORE sha256
    oversized = b"x" * (ingest.MAX_INGEST_BINARY_BYTES + 1)
    with pytest.raises(DocumentIngestError) as exc_big:
        source_turn_from_document(key, oversized, "0" * 64)
    assert exc_big.value.reason == REASON_TOO_LARGE

    for bad_kw in ({"doc_id": 123}, {"doc_id": "   "}, {"source_ref": "\t "}):
        with pytest.raises(DocumentIngestError) as exc_id:
            source_turn_from_document(key, raw, digest, **bad_kw)  # type: ignore[arg-type]
        assert exc_id.value.reason == REASON_SOURCE_IDENTITY_INVALID


def test_corrupt_identity_preserves_existing_entry_bytes_and_deduplicates_refusals(tmp_path):
    """Corrupt or whitespace-only identities fail closed with ValueError (`DISCARD_CORRUPT_IDENTITY`),
    leave an existing spool entry intact + return its real byte count, deduplicate repeats via
    `_record_refusal`, and never downgrade stored lines in `_parse_turns`.
    """
    assert "DISCARD_CORRUPT_IDENTITY" in spool.__all__

    with pytest.raises(ValueError):
        spool._canonical_turn({"content": "missing role"})  # type: ignore[arg-type]

    existing_turns = [{"role": "user", "content": "keep me", "doc_id": "doc-keep"}]
    init = write_spool_entry(tmp_path, _snapshot("s-exist", existing_turns))
    assert init["written"] is True and init["bytes"] > 0

    for bad_turn in (
        {"role": "user", "content": "one", "doc_id": 123},
        {"role": "user", "content": "one", "source_ref": "   "},
        {"role": "user", "content": "one", "doc_id": 123},
    ):
        res = write_spool_entry(tmp_path, _snapshot("s-exist", [bad_turn]))
        assert res["written"] is False
        assert res["bytes"] == init["bytes"]
        assert any(d["reason"] == DISCARD_CORRUPT_IDENTITY for d in res["discards"])

    assert read_spool_turns(tmp_path, "s-exist") == existing_turns
    corrupt_discards = [d for d in read_discards(tmp_path) if d["reason"] == DISCARD_CORRUPT_IDENTITY]
    assert len(corrupt_discards) == 1

    stored_data = (
        b'{"role": "user", "content": "bad-int", "doc_id": 123}\n'
        b'{"role": "user", "content": "bad-ws", "source_id": "   "}\n'
        b'{"role": "user", "content": "good", "doc_id": "doc-ok"}\n'
    )
    assert spool._parse_turns(stored_data) == [
        {"role": "user", "content": "good", "doc_id": "doc-ok"},
    ]


def test_recording_disabled_standing_refusal_outranks_transient_quota_and_capacity(tmp_path):
    """Standing `409 capture_recording_disabled` outranks transient `402`/`429` refusals both
    in `_record_capture_status` and in real `flush_spool`, while untyped 409 yields to 402.
    """
    dir_direct = tmp_path / "direct"
    dir_direct.mkdir()
    _record_capture_status(dir_direct, FlushSummary(
        attempted=2,
        filed=0,
        quota={"code": "quota_exceeded", "status": 402},
        capacity={"code": "capture_capacity_saturated", "status": 429},
        capacity_stopped=True,
        conflict_record={"code": "capture_recording_disabled", "status": 409},
    ))
    rec = read_capture_status(dir_direct)
    assert rec["state"] == "blocked" and rec["reason"] == "capture_recording_disabled" and rec["status"] == 409

    # Real flush_spool seeing 409 recording_disabled on s1 and 402 quota on s2 keeps 409 standing
    dir_flush = tmp_path / "flush"
    write_spool_entry(dir_flush, _snapshot("s1", [{"role": "user", "content": "first"}]))
    write_spool_entry(dir_flush, _snapshot("s2", [{"role": "user", "content": "second"}]))

    def _post_409_then_402(payload: dict) -> PostOutcome:
        if payload["session_id"] == "s1":
            return PostOutcome(ok=False, status=409, detail=json.dumps({"detail": {"code": "capture_recording_disabled"}}))
        return PostOutcome(ok=False, status=402, detail=json.dumps({"detail": {"code": "quota_exceeded"}}))

    summary = flush_spool(dir_flush, _post_409_then_402)
    assert summary.quota and summary.conflict_record
    status_rec = read_capture_status(dir_flush)
    assert status_rec["reason"] == "capture_recording_disabled" and status_rec["status"] == 409

    # Reverse order: 402 on s1 then 409 recording_disabled on s2 still keeps 409 standing
    dir_rev = tmp_path / "flush_rev"
    write_spool_entry(dir_rev, _snapshot("s1", [{"role": "user", "content": "first"}]))
    write_spool_entry(dir_rev, _snapshot("s2", [{"role": "user", "content": "second"}]))

    def _post_402_then_409(payload: dict) -> PostOutcome:
        if payload["session_id"] == "s1":
            return PostOutcome(ok=False, status=402, detail=json.dumps({"detail": {"code": "quota_exceeded"}}))
        return PostOutcome(ok=False, status=409, detail=json.dumps({"detail": {"code": "capture_recording_disabled"}}))

    rev_summary = flush_spool(dir_rev, _post_402_then_409)
    assert rev_summary.quota and rev_summary.conflict_record
    rev_rec = read_capture_status(dir_rev)
    assert rev_rec["reason"] == "capture_recording_disabled" and rev_rec["status"] == 409

    # Non-standing 409 keeps existing quota > capacity > conflict precedence
    dir_momentary = tmp_path / "momentary"
    dir_momentary.mkdir()
    _record_capture_status(dir_momentary, FlushSummary(
        attempted=2,
        filed=0,
        quota={"code": "quota_exceeded", "status": 402},
        conflict_record={"code": "capture_state_conflict", "status": 409},
    ))
    assert read_capture_status(dir_momentary)["reason"] == "quota_exceeded"


def test_text_only_confirm_read_skips_labelled_turns_and_confirms_plain_turns(monkeypatch):
    """#16006 Part 2: `GET /v1/sessions/<id>` serves only turn ids, roles, and
    text — never per-turn `doc_id` / `source_id` / `source_ref`. After a 504
    refusal, `confirm_capture` / `_session_post` must issue zero confirmation
    reads and return UNKNOWN/refusal for any turn carrying source identity,
    while still confirming plain turns (including empty/None keys).
    """
    import io
    import urllib.error
    import urllib.request

    from tortoise import __main__ as main
    from tortoise.session_confirm import FILED, UNKNOWN, confirm_capture, expected_turns

    read_calls: list[str] = []
    post_calls: list[str] = []

    def _fake_urlopen(req, timeout=None):
        post_calls.append(getattr(req, "full_url", ""))
        raise urllib.error.HTTPError(
            "https://api.example/v1/sessions",
            504,
            "Gateway Timeout",
            {"Content-Type": "application/json"},
            io.BytesIO(b'{"detail":"wait bound exceeded"}'),
        )

    def _fake_session_detail(api_url, api_key, session_id, *, timeout=None):
        read_calls.append(session_id)
        turns = [{"role": "user", "content": "plain"}, {"role": "assistant", "content": "ok"}]
        rows = [
            {"id": tid, "role": role, "content": body}
            for tid, (role, body) in expected_turns(session_id, turns).items()
        ]
        return {"id": session_id, "turns": len(turns), "extracted": 2, "turn_points": rows}

    monkeypatch.setattr(urllib.request, "urlopen", _fake_urlopen)
    monkeypatch.setattr("tortoise.session_verify.session_detail", _fake_session_detail)
    post = main._session_post("tt_key", "https://api.example")

    for idx, turn in enumerate([
        {"role": "user", "content": "claim", "doc_id": "doc-1"},
        {"role": "user", "content": "claim", "source_id": "src-1"},
        {"role": "user", "content": "claim", "source_ref": "https://example.com/a.md"},
        {"role": "user", "content": "claim", "doc_id": "   "},
        {"role": "user", "content": "claim", "source_id": 123},
    ]):
        read_calls.clear()
        sid = f"s-labelled-{idx}"
        out = post({"session_id": sid, "conversation": [turn]})
        assert out.ok is False and out.status == 504
        assert read_calls == [], f"labelled turn must skip text-only GET read: {turn!r}"
        assert confirm_capture(_fake_session_detail, "u", "k", sid, [turn]) == UNKNOWN
        assert read_calls == []

    plain_turns = [
        {"role": "user", "content": "plain", "doc_id": ""},
        {"role": "assistant", "content": "ok", "source_id": None},
    ]
    read_calls.clear()
    out_plain = post({"session_id": "s-plain", "conversation": plain_turns})
    assert out_plain.ok is True and out_plain.status == 200
    assert read_calls == ["s-plain"]
    assert confirm_capture(_fake_session_detail, "u", "k", "s-plain", plain_turns) == FILED
