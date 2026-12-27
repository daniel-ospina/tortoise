"""#16006 — shipped producers stamp turn/document source identity so Guard 5 fires.

The capture spool already preserves `doc_id` / `source_id` / `source_ref` and
`extractor_v2.stamp_batch_source_identity` grades them, but the shipped
producers that build turns/documents must actually state the resolved identity:

* document text ingest (`sdk._ingest_document_text`),
* GitHub issue document analysis (`indexer.github_impact`),
* the legacy extractor / docs miner / ingest producers (top-level `source_ref`),

and a multi-source capture driven through the shipped SDK capture door must
still turn a cross-source replacement into a conflict (NAND) while a same-source
revision supersedes cleanly.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import tortoise.sdk as sdk_mod
from tortoise.document_ingest import (
    REASON_SOURCE_IDENTITY_INVALID,
    DocumentIngestError,
    source_turn_from_document,
    source_turn_from_text,
)
from tortoise.sdk import TortoiseSDK
from tortoise.source_identity import SourceKey, compute_content_hash

LEASE_A = "The lease says 1000."
LEASE_B = "The lease now says 1200."


def test_source_turn_from_text_labels_and_refuses_malformed_identities():
    turn = source_turn_from_text(
        LEASE_A, source_id="https://docs.example/a", doc_id="doc-a",
        source_ref="a.md",
    )
    assert turn == {
        "role": "user", "content": LEASE_A,
        "source_id": "https://docs.example/a", "doc_id": "doc-a",
        "source_ref": "a.md",
    }
    for bad in ({"source_id": "   "}, {"source_id": 123}):
        with pytest.raises(DocumentIngestError) as exc:
            source_turn_from_text(LEASE_A, **bad)  # type: ignore[arg-type]
        assert exc.value.reason == REASON_SOURCE_IDENTITY_INVALID
    for bad in ({"doc_id": " "}, {"source_ref": 7}):
        with pytest.raises(DocumentIngestError) as exc:
            source_turn_from_text(
                LEASE_A, source_id="https://docs.example/a", **bad)  # type: ignore[arg-type]
        assert exc.value.reason == REASON_SOURCE_IDENTITY_INVALID


def _embedded_sdk(tmp_path, name="producer"):
    return TortoiseSDK(
        db_path=str(tmp_path / f"{name}.db"),
        event_log_path=str(tmp_path / f"{name}.events.jsonl"),
    )


def test_document_text_producer_passes_labelled_turn_to_extractor(
        monkeypatch, tmp_path):
    """The shipped document-ingest producer states its resolved URL identity on
    the turn itself (not only via the batch-level `source_url` fallback)."""
    import tortoise.extractor_v2 as ev2

    sdk = _embedded_sdk(tmp_path)
    captured: list[dict] = []

    def _fake_extract(model, conversation, **kw):
        captured.append({"conversation": conversation, **kw})
        return {
            "session_id": "ignored", "story_arc": "", "embed_list": {},
            "search": {"mode": "embedded", "degraded": True},
            "payload": {
                "session_id": "ignored", "story_arc": "", "entities": [],
                "events": [], "points": [], "operators": [],
                "supersessions": [], "client_commit_id": "ccid-16006",
            },
            "chain_notes": [], "link_before_create": [], "supersessions": [],
            "warnings": [], "minted_kinds": [], "stats": {}, "errors": [],
        }

    monkeypatch.setattr(ev2, "extract_session_v2", _fake_extract)
    url = "https://docs.example/lease"
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    try:
        sdk._ingest_document_text(
            LEASE_A, title="Lease", source_url=url, point_model=object())
    finally:
        sdk.close()
    assert captured, "document ingest did not reach extraction"
    assert captured[0]["conversation"][0].get("source_id") == url
    assert captured[0]["conversation"][0].get("content") == LEASE_A
    assert captured[0]["source_url"] == url


def test_hosted_session_capture_preprocessing_preserves_turn_identity():
    """The hosted POST /v1/sessions preprocessing shares these helpers; a
    labelled turn must keep its identity through the stored/extraction views."""
    from tortoise.hosted_api import SessionRequest
    from tortoise.sdk import (
        _capture_extraction_window,
        _capture_turn_window,
        _redact_turn_contents,
    )

    req = SessionRequest(conversation=[
        {"role": "user", "content": "The lease says 1000.",
         "source_id": "https://docs.example/alice"},
    ])
    windowed = _capture_turn_window(req.conversation)
    extraction = _capture_extraction_window(req.conversation)
    assert windowed[0]["source_id"] == "https://docs.example/alice"
    assert extraction[0]["source_id"] == "https://docs.example/alice"
    scrubbed, _counts = _redact_turn_contents(extraction)
    assert scrubbed[0]["source_id"] == "https://docs.example/alice"


def test_legacy_extractor_stamps_source_ref_on_points():
    from tortoise.extractor import MockExtractor

    class _Api:
        def __init__(self):
            self.points: list[dict] = []
            self.operators: list[dict] = []

        def add_point(self, content, provenance, **fields):
            self.points.append({"content": content, **fields})
            return f"p{len(self.points)}"

        def add_operator(self, *args, **kwargs):
            self.operators.append((args, kwargs))

    api = _Api()
    MockExtractor().run(
        "User: The lease is annual.\nAssistant: The lease is 12 months.",
        "https://docs.example/lease", api)
    assert api.points
    assert {p.get("source_ref") for p in api.points} == {
        "https://docs.example/lease"}


class _Guard5Model:
    """Scripted v2 model that emits one point per lease sentence, quoted verbatim."""

    route = "mock"
    provider = "mock"

    def complete(self, *, system: str, user: str, max_tokens=None) -> str:
        if "STORY SUMMARIZER" in system:
            return " ".join((LEASE_A, LEASE_B))
        if "ENTITY RESOLUTION" in system:
            return json.dumps({"resolutions": [], "new": ["the lease"]})
        if "GAP REVIEWER" in system:
            return "{}"
        points = [
            {"content": text, "pointKind": "statement",
             "about_entities": ["the lease"], "quote": text}
            for text in (LEASE_A, LEASE_B)
        ]
        return json.dumps({
            "entities": [{"name": "the lease", "kind": "core:workflow"}],
            "events": [], "points": points, "operators": [],
            "chain_notes": [], "link_before_create": [], "relations": [],
        })


def _drive_capture(monkeypatch, tmp_path, turns, *, session_id):
    from tortoise import llm_choice

    monkeypatch.setenv("TORTOISE_CAPTURE", "1")
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    monkeypatch.delenv("TORTOISE_S3_DISPATCH_ESCALATE", raising=False)
    monkeypatch.delenv("TORTOISE_S3_DISPATCH_JEV", raising=False)
    monkeypatch.delenv("TORTOISE_S2_DECISION_SEAM", raising=False)
    monkeypatch.delenv("TORTOISE_CLASSIFY_LATER", raising=False)
    monkeypatch.setenv("TORTOISE_VET", "0")
    monkeypatch.setenv("TORTOISE_VALUE_GATE", "0")
    monkeypatch.setattr("tortoise.embeddings.compute_embedding",
                        lambda *a, **k: None)

    def _fake_escalate(model=None, *, model_id_override=None, stats=None):
        def escalate(item_id, text, offered):
            return "replacement" if "replacement" in offered else None
        return escalate

    monkeypatch.setattr(llm_choice, "as_escalate", _fake_escalate)
    monkeypatch.setattr(sdk_mod, "_V2SessionMock", _Guard5Model)


    base = tmp_path / session_id
    base.mkdir(parents=True, exist_ok=True)
    sdk = _embedded_sdk(base, session_id)
    try:
        out = sdk.ingest_knowledge(
            conversation=turns, session_id=session_id, harness="test")
        ops = sdk._get_proj().g.ro_query(
            "MATCH (p:Point) WHERE p.is_operator = true "
            "RETURN p.id, p.content, p.op_type",
        ).result_set
    finally:
        sdk.close()
    out["_graph_nand_ops"] = [
        tuple(r) for r in ops if len(r) > 2 and r[2] == "NAND"]
    return out


def test_shipped_capture_cross_source_conflict_and_same_source_supersession(
        monkeypatch, tmp_path):
    raw_a, raw_b = LEASE_A.encode("utf-8"), LEASE_B.encode("utf-8")
    turn_a = source_turn_from_document(
        SourceKey(id="src_alice", url="https://docs.example/alice",
                  exists=True),
        raw_a, compute_content_hash(raw_a),
    )
    turn_b = source_turn_from_document(
        SourceKey(id="src_bob", url="https://docs.example/bob",
                  exists=True),
        raw_b, compute_content_hash(raw_b),
    )

    out_cross = _drive_capture(
        monkeypatch, tmp_path, [turn_a, turn_b], session_id="s-cross-16006")
    assert not out_cross.get("errors"), out_cross.get("errors")
    dispatch = out_cross.get("connection_dispatch") or {}
    assert dispatch.get("nand"), dispatch
    verdict = dispatch["nand"][0]
    assert verdict.get("provenance_downgraded") is True, verdict
    assert not dispatch.get("supersede_pairs"), (
        "a cross-source replacement must never land as a supersession; got "
        f"{dispatch.get('supersede_pairs')!r}")
    assert out_cross.get("_graph_nand_ops"), (
        "the downgraded cross-source conflict must still write a NAND operator")

    out_same = _drive_capture(
        monkeypatch, tmp_path, [turn_a, {**turn_a, "content": LEASE_B}],
        session_id="s-same-16006")
    assert not out_same.get("errors"), out_same.get("errors")
    dispatch_same = out_same.get("connection_dispatch") or {}
    assert dispatch_same.get("supersede_pairs"), dispatch_same
    assert not any(v.get("provenance_downgraded")
                   for v in dispatch_same.get("nand") or ()), dispatch_same
    assert not out_same.get("_graph_nand_ops"), (
        "a same-source revision must supersede cleanly, not write a NAND")
