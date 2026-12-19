"""#14431 — batch-ingested documents must enter the pending-extraction sweep.

A document filed through ``_index_process_unit`` (the per-item runner behind
``POST /v1/batches``) is registered and searchable, but its document ``:Source``
was stamped ``needs_extraction=false`` by the ``DocumentCreated`` fold coalesce,
so ``_discover_pending_documents`` returned ``[]`` even with
``include_unstamped=True``. This test pins the whole lifecycle at the coarsest
behavioural grain:

* a fresh batch document is stamped ``needs_extraction=true`` and is discovered
  by the default sweep;
* after extraction completes (``needs_extraction=false``) an unchanged re-index
  stays out of the pending sweep (idempotent — completed work is not re-queued);
* a changed document re-enters the pending sweep.
"""
from __future__ import annotations

from pathlib import Path

from tests import concurrency_harness as harness
from tortoise.api import EventAPI
from tortoise.file_indexer import derive_document_id, derive_source_url, hash_text
from tortoise.ids import ulid
from tortoise.ingest import _discover_pending_documents
from tortoise.sdk import TortoiseSDK, _InMemoryEventLog


def _index_unit(sdk: TortoiseSDK, root: Path, doc: Path) -> dict:
    """The exact per-item call ``_batch_item_runner`` makes for one document."""
    return sdk._index_process_unit(
        doc, corpus_root=root, corpus_name="corpus",
        file_type_declared="doc", extract_metadata=True,
        llm_model=None, repair_backoff=None, fast_skip_key=None,
        disposition=None, election_owner=None, single_file=True,
    )


def _state(sdk: TortoiseSDK, doc_id: str) -> tuple:
    rows = sdk._get_proj().g.ro_query(
        "MATCH (s:Source {url:$did}) "
        "RETURN s.needs_extraction, s.contentHash",
        params={"did": doc_id},
    ).result_set
    assert rows, f"no document :Source for {doc_id!r}"
    return rows[0][0], rows[0][1]


def _pending_urls(sdk: TortoiseSDK, *, include_unstamped: bool = False) -> set:
    return {
        row[0]
        for row in _discover_pending_documents(
            sdk._get_proj(), include_unstamped=include_unstamped)
    }


def _mark_extracted(sdk: TortoiseSDK, *, doc_id: str, title: str,
                    source_url: str, content_hash: str) -> None:
    """Complete extraction through the journaled DocumentCreated path."""
    log = sdk._get_event_log() or _InMemoryEventLog()
    api = EventAPI(log, initiated_by="extractor", agent_id="test-14431",
                   projection=sdk._get_proj())
    api.add_document(
        doc_id=doc_id,
        title=title,
        document_kind="brief",
        content_hash=content_hash,
        event_id=str(ulid()),
        needs_extraction=False,
        source_url=source_url,
        suppress_embedding=True,
    )


def test_batch_doc_is_pending_until_extracted_and_requeues_only_on_change(
        tmp_path):
    root = tmp_path / "corpus"
    root.mkdir()
    doc = root / "a.md"
    first_text = "# Doc A\n\nbody one\n"
    doc.write_text(first_text, encoding="utf-8")

    sdk = TortoiseSDK(harness.make_db(), namespace="test-14431")
    try:
        doc_id = derive_document_id(doc, root)
        source_url = derive_source_url(doc, root, "corpus")

        # 1. Fresh batch index: stamped pending and discovered by BOTH sweeps.
        out = _index_unit(sdk, root, doc)
        assert out["status"] == "indexed", out
        needs, stored_hash = _state(sdk, doc_id)
        assert needs is True, f"fresh batch doc not stamped pending: {needs!r}"
        assert stored_hash == hash_text(first_text)
        assert doc_id in _pending_urls(sdk)
        assert doc_id in _pending_urls(sdk, include_unstamped=True)

        # 2. Extraction completes -> unchanged re-index keeps it NOT pending.
        _mark_extracted(sdk, doc_id=doc_id, title="Doc A",
                        source_url=source_url, content_hash=stored_hash)
        assert _state(sdk, doc_id)[0] is False
        assert doc_id not in _pending_urls(sdk)

        out = _index_unit(sdk, root, doc)
        assert out["status"] == "skipped", out
        assert _state(sdk, doc_id)[0] is False, (
            "unchanged re-index re-queued an already-extracted document")
        assert doc_id not in _pending_urls(sdk)

        # 3. Changed content -> flips back to pending and is discovered again.
        second_text = "# Doc A\n\nbody TWO CHANGED\n"
        doc.write_text(second_text, encoding="utf-8")
        out = _index_unit(sdk, root, doc)
        assert out["status"] in ("updated", "indexed"), out
        needs, stored_hash = _state(sdk, doc_id)
        assert needs is True, f"changed re-index did not flip pending: {needs!r}"
        assert stored_hash == hash_text(second_text)
        assert doc_id in _pending_urls(sdk)
    finally:
        sdk.close()
