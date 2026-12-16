"""#14718 — a PDF is not text: the parse layer, and the bulk route that now files it.

WHAT THIS SUITE PROVES (behaviour, at the coarsest grain that still discriminates):

* a text-native **PDF**, a **DOCX** and an **HTML** page are ingested
  end-to-end through the bulk route's own per-item runner, each with a correct
  per-item status and a materialised ``:Source``;
* a **scanned PDF** — the failure mode the issue exists for — is REFUSED with a
  named reason and files **nothing**, so a scan can never look like a successful
  ingest of an empty document;
* the other unparseable shapes (corrupt, encrypted, decompression bomb,
  non-document binary) are each refused with their OWN name;
* the ``:Source.contentHash`` of a parsed document is the hash of the text that
  was PARSED, not of the file's bytes — the identity contract the whole index
  pipeline rests on;
* the bytes-per-token range a cost calculator is built on comes from a corpus
  that reproduces byte-for-byte.

⛔ NOT PINNED HERE, ON PURPOSE: this file does not assert what
``docs/architecture/USAGE-AND-OVERAGE.md`` §6.3 SAYS. A test that reads prose
reddens on any unrelated edit and its only repair is re-pinning the prose — the
documentation treadmill (#15350). The measurement is pinned at its SOURCE
(``tools/measure_doc_corpus.py``); the doc quotes it.

No network: every document is assembled in memory by the pinned corpus tool.
"""
from __future__ import annotations

import importlib.util
import sys
import uuid
from pathlib import Path

import pytest

from tests import concurrency_harness as harness
from tortoise import doc_parser
from tortoise import hosted_api as ha
from tortoise.file_indexer import hash_text
from tortoise.sdk import TortoiseSDK

REPO_ROOT = Path(__file__).resolve().parent.parent
CORPUS_TOOL = REPO_ROOT / "tools" / "measure_doc_corpus.py"


def _load_corpus_tool():
    """Load the pinned corpus by path — ``tools/`` is not a package."""
    spec = importlib.util.spec_from_file_location("_doc_corpus_14718", CORPUS_TOOL)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


mdc = _load_corpus_tool()

ORG_ID = "org-14718-docs"
#: The corpus authority every Source url in this suite is minted under — it is
#: the ``corpus_name`` handed to the runner, NOT the directory name, because that
#: is what ``derive_source_url`` encodes into the identity.
CORPUS_NAME = "corpus-14718"
SOURCE_PREFIX = f"corpus://{CORPUS_NAME}/"


def _sdk() -> TortoiseSDK:
    return TortoiseSDK(harness.make_db(), namespace=f"test-issue-14718-{uuid.uuid4().hex[:8]}")


@pytest.fixture()
def org_root(tmp_path, monkeypatch):
    """The tenant's document root, wired the way production wires it.

    ``_batch_item_runner`` resolves every ``ref`` under
    ``$TORTOISE_INGEST_BASE_DIR/<org_id>`` (the tenancy bound, #14219) — so the
    fixture creates exactly that layout rather than handing the runner an
    absolute path it would then refuse.
    """
    base = tmp_path / "ingest"
    root = base / ORG_ID
    root.mkdir(parents=True)
    monkeypatch.setenv("TORTOISE_INGEST_BASE_DIR", str(base))
    return root


def _run_batch_item(sdk, ref: str):
    """One item through the bulk route's real per-item runner."""
    from tortoise import batch_ingest as bi

    runner = ha._batch_item_runner(sdk, CORPUS_NAME, ORG_ID)
    item = bi.BatchItem(batch_id="batch-14718", item_id=f"item-{ref}", ref=ref)
    return runner(item)


# ── the positive path: three formats, one pipeline ────────────────────────

def test_pdf_docx_and_html_are_filed_through_the_bulk_route(org_root):
    """Each format settles INDEXED and produces a Source — the issue's (a).

    ⛔ ONE TEST FOR THE THREE FORMATS, because the behaviour under test is ONE
    behaviour ("a document is ingested like a text file") and three copies of it
    would be three shape-pins that fail together for the same reason.
    """
    documents = {
        "report.pdf": mdc.make_text_pdf(),
        "memo.docx": mdc.make_docx(),
        "page.html": mdc.make_html(),
    }
    for name, payload in documents.items():
        (org_root / name).write_bytes(payload)

    sdk = _sdk()
    try:
        outcomes = {name: _run_batch_item(sdk, name) for name in documents}
        for name, outcome in outcomes.items():
            assert str(outcome.state) == "indexed", (
                f"{name} did not file: {outcome.state} / {outcome.reason}")

        g = sdk._get_proj().g
        rows = g.query(
            "MATCH (s:Source) WHERE s.url STARTS WITH $p RETURN s.url",
            params={"p": SOURCE_PREFIX},
        ).result_set
        filed = {r[0].rsplit("/", 1)[-1] for r in rows}
        assert filed == set(documents), (
            f"expected one Source per document, got {sorted(filed)}")
    finally:
        sdk.close()


def test_the_source_hash_is_the_hash_of_the_parsed_text(org_root):
    """The text that was PARSED is the text that was HASHED.

    ``hash_text(parsed.text)`` is what ``_index_process_unit`` derives its
    ``contentHash`` from, and the pipeline's change-detection / dedupe rests on
    it. Hashing the FILE's bytes instead would make every re-parse look like a
    content change (and two exports of one document look like two documents).
    """
    (org_root / "report.pdf").write_bytes(mdc.make_text_pdf())
    # ⛔ The extraction is the authority on "what text arrived", so the expected
    # hash is derived from the parser, not from a literal: a hand-written digest
    # would be a second, silent copy of the PDF assembler.
    expected = hash_text(
        doc_parser.parse_document_bytes(mdc.make_text_pdf(), filename="report.pdf").text
    )

    sdk = _sdk()
    try:
        assert str(_run_batch_item(sdk, "report.pdf").state) == "indexed"
        rows = sdk._get_proj().g.query(
            "MATCH (s:Source) WHERE s.url STARTS WITH $p RETURN s.contentHash",
            params={"p": SOURCE_PREFIX},
        ).result_set
        assert [r[0] for r in rows] == [expected]
    finally:
        sdk.close()


def test_html_is_filed_as_text_not_as_markup(org_root):
    """A page's site chrome never becomes graph content.

    HTML decodes as UTF-8, so before this change it was filed RAW — every
    ``<script>`` body, every ``class="…"`` and the whole navigation counted as
    tokens. The assertion is on the BEHAVIOUR (the filed hash is the parsed
    text's) plus the one thing a customer would notice: the navigation and the
    script never appear in the extracted text.
    """
    payload = mdc.make_html()
    (org_root / "page.html").write_bytes(payload)
    parsed = doc_parser.parse_document_bytes(payload, filename="page.html")

    assert "dataLayer" not in parsed.text          # <script> dropped
    assert "site-nav" not in parsed.text           # markup dropped
    assert "Northern Region Quarterly Review" in parsed.text   # content kept

    sdk = _sdk()
    try:
        assert str(_run_batch_item(sdk, "page.html").state) == "indexed"
        rows = sdk._get_proj().g.query(
            "MATCH (s:Source) WHERE s.url STARTS WITH $p RETURN s.contentHash",
            params={"p": SOURCE_PREFIX},
        ).result_set
        assert [r[0] for r in rows] == [hash_text(parsed.text)]
        # …and it is NOT the hash of the raw file, which is what the old
        # text path would have filed.
        assert rows[0][0] != hash_text(payload.decode("utf-8"))
    finally:
        sdk.close()


def test_prose_parented_by_a_plain_div_is_not_dropped(org_root):
    """A CMS/SPA page keeps the text that sits directly inside a ``div``.

    Only the ``p``/``li``/``h*``/``td`` family was emitted, so prose parented by
    ``div``/``span``/``section`` — most CMS and SPA output — vanished with no
    warning and a ``contentHash`` over the truncated text. That is silent
    content loss, the one failure mode this module exists to prevent, so the
    assertion is on what the customer ends up with: the lede is IN the filed
    text and the Source is hashed from that full text.
    """
    payload = (
        b"<!DOCTYPE html><html><body>"
        b'<div class="lede">The warehouse lease was approved.</div>'
        b"<p>Second paragraph.</p>"
        b"</body></html>"
    )
    (org_root / "page.html").write_bytes(payload)
    parsed = doc_parser.parse_document_bytes(payload, filename="page.html")
    assert "warehouse lease was approved" in parsed.text
    assert "Second paragraph." in parsed.text

    sdk = _sdk()
    try:
        assert str(_run_batch_item(sdk, "page.html").state) == "indexed"
        rows = sdk._get_proj().g.query(
            "MATCH (s:Source) WHERE s.url STARTS WITH $p RETURN s.contentHash",
            params={"p": SOURCE_PREFIX},
        ).result_set
        assert [r[0] for r in rows] == [hash_text(parsed.text)]
    finally:
        sdk.close()


# ── the negative path: named refusals, never a silent empty body ──────────

def test_a_scanned_pdf_is_refused_by_name_and_files_nothing(org_root):
    """The headline behaviour: a scan is a NAMED refusal, not an empty document.

    An empty document looks like a successful ingest from every surface the
    customer can see — the item row says indexed, the Source exists, and the
    content is simply absent. That is the failure mode this test exists to make
    impossible.
    """
    (org_root / "scan.pdf").write_bytes(mdc.make_scanned_pdf())

    sdk = _sdk()
    try:
        outcome = _run_batch_item(sdk, "scan.pdf")
        assert str(outcome.state) == "failed"
        assert doc_parser.REASON_SCANNED_PDF in outcome.reason, outcome.reason
        # NOTHING was filed — a refused document never half-lands.
        filed = sdk._get_proj().g.query(
            "MATCH (s:Source) WHERE s.url STARTS WITH $p RETURN s.url",
            params={"p": SOURCE_PREFIX},
        ).result_set
        assert filed == []
    finally:
        sdk.close()


def test_every_unparseable_document_is_refused_with_its_own_name():
    """Each refusal has its own token, because they tell a customer different things.

    A scan is "send the source text"; a corrupt file is "re-export it"; a bomb
    is "we refused this on purpose"; an unsupported format is "we do not read
    this". Collapsing them into one "failed" makes every one of those a support
    ticket.
    """
    cases = {
        doc_parser.REASON_CORRUPT: b"%PDF-1.7\n\x00\x00 this is not a PDF body",
        doc_parser.REASON_ENCRYPTED_PDF: mdc.make_encrypted_pdf(),
        doc_parser.REASON_ZIP_BOMB: mdc.make_zip_bomb_docx(),
        doc_parser.REASON_UNSUPPORTED: bytes(range(0x80, 0x100)) * 8,
        doc_parser.REASON_EMPTY: b"",
    }
    for expected, payload in cases.items():
        with pytest.raises(doc_parser.DocumentParseError) as caught:
            doc_parser.parse_document_bytes(payload, filename="document.bin")
        assert caught.value.reason == expected, (
            f"{expected} produced {caught.value.reason}: {caught.value}")

    # The closed set is what a caller may switch on — a new reason is a
    # deliberate addition, never an ad-hoc string.
    assert set(cases) <= doc_parser.REASONS


def test_a_deeply_nested_docx_is_refused_by_name_not_crashed_on(org_root):
    """A hostile wrapper nesting is a NAMED refusal, never an unbounded walk.

    ``w:sdt`` wrappers are recursed into because that is where a template puts
    its body text, so a crafted ``word/document.xml`` walks deeper than CPython's
    frame limit. A ``RecursionError`` is not a ``DocumentParseError``: it escapes
    the closed refusal set, aborts a directory run at file N, and leaves a bulk
    item non-terminal for the re-drive loop. The file is small and well-formed —
    only its shape is hostile — so no byte or ZIP bound catches it.
    """
    payload = mdc.make_deeply_nested_docx()
    with pytest.raises(doc_parser.DocumentParseError) as caught:
        doc_parser.parse_document_bytes(payload, filename="deep.docx")
    assert caught.value.reason == doc_parser.REASON_CORRUPT, caught.value

    # …and through the bulk route the item still reaches a TERMINAL state, which
    # is what keeps one crafted document from stalling a batch.
    (org_root / "deep.docx").write_bytes(payload)
    sdk = _sdk()
    try:
        outcome = _run_batch_item(sdk, "deep.docx")
        assert str(outcome.state) == "failed", outcome.state
        assert doc_parser.REASON_CORRUPT in outcome.reason, outcome.reason
    finally:
        sdk.close()


def test_deeply_nested_html_is_refused_by_name_not_crashed_on(org_root):
    """Deeply nested HTML wrappers are refused BY NAME under MAX_XML_DEPTH.

    Mirrors ``test_a_deeply_nested_docx_is_refused_by_name_not_crashed_on``:
    a small HTML file with >64 nested wrapper ``<div>``s around a ``<p>``
    must raise ``DocumentParseError(corrupt_document)`` instead of
    ``RecursionError``, and must settle as a terminal per-item failure through
    the bulk route.
    """
    depth = doc_parser.MAX_XML_DEPTH + 10
    payload = (
        b"<!DOCTYPE html><html><body>"
        + b"<div>" * depth
        + b"<p>Nested prose.</p>"
        + b"</div>" * depth
        + b"</body></html>"
    )
    with pytest.raises(doc_parser.DocumentParseError) as caught:
        doc_parser.parse_document_bytes(payload, filename="deep.html")
    assert caught.value.reason == doc_parser.REASON_CORRUPT, caught.value

    (org_root / "deep.HTML").write_bytes(payload)
    sdk = _sdk()
    try:
        outcome = _run_batch_item(sdk, "deep.HTML")
        assert str(outcome.state) == "failed", outcome.state
        assert doc_parser.REASON_CORRUPT in outcome.reason, outcome.reason
    finally:
        sdk.close()


def test_docx_table_cell_inside_content_control_is_not_dropped():
    """DOCX table cells wrapped in ``w:sdt`` content controls preserve text."""
    xml = (
        b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        b'<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        b"<w:body>"
        b"<w:p><w:r><w:t>Before table.</w:t></w:r></w:p>"
        b"<w:tbl><w:tr><w:tc>"
        b"<w:sdt><w:sdtContent><w:p><w:r><w:t>cell-inside-content-control</w:t></w:r></w:p></w:sdtContent></w:sdt>"
        b"</w:tc><w:tc>"
        b"<w:tbl><w:tr><w:tc><w:p><w:r><w:t>nested-cell-text</w:t></w:r></w:p></w:tc></w:tr></w:tbl>"
        b"</w:tc></w:tr></w:tbl>"
        b"<w:p><w:r><w:t>After table.</w:t></w:r></w:p>"
        b"</w:body></w:document>"
    )
    payload = mdc._zip({"word/document.xml": xml})
    parsed = doc_parser.parse_document_bytes(payload, filename="template.docx")
    assert "cell-inside-content-control" in parsed.text
    assert "nested-cell-text" in parsed.text
    assert "Before table." in parsed.text
    assert "After table." in parsed.text


# ── the measurement: a reproducible range per format ──────────────────────

def test_the_byte_to_token_range_is_measured_and_reproducible():
    """The published range comes from a corpus that reproduces byte-for-byte.

    A cost estimate is only as good as its input: if the corpus drifted between
    runs, the published "PDF ≈ N bytes/token" would describe no document anyone
    can hand us. So the pin is BOTH the bytes and the ratio — and the shape of
    the answer (a RANGE, not one flattering number) is asserted too, because a
    single figure per format is the position that made §6.3 refuse a byte input
    in the first place.
    """
    first = mdc.corpus()
    second = mdc.corpus()
    assert first == second, "the pinned corpus is not reproducible"

    rows = mdc.measure()
    assert {row["corpus"] for row in rows} == set(mdc.CORPUS)

    by_corpus = {row["corpus"]: row for row in rows}
    for name, row in by_corpus.items():
        assert row["estimated_tokens"] > 0, f"{name} produced no tokens"
        assert row["bytes_per_token"] > 0, f"{name} produced no ratio"

    # The range is REAL: the same prose costs ~4× more bytes when the exporter
    # embedded a figure, and flate-compressed text is smaller than markdown.
    assert (by_corpus["pdf_with_figure"]["bytes_per_token"]
            > by_corpus["pdf_text_only"]["bytes_per_token"])
    assert by_corpus["docx"]["bytes_per_token"] < by_corpus["markdown"]["bytes_per_token"]

    # The estimator is the repo's stated 4-bytes-per-token rule, so TEXT bytes
    # per token is 4.00 by construction — if this moves, the doc's arithmetic
    # and the product's budget accounting have diverged.
    for name, row in by_corpus.items():
        assert 3.9 <= row["text_bytes_per_token"] <= 4.1, (name, row)

    # One range per customer-facing format, each spanning a real spread.
    ranges = mdc.ranges(rows)
    assert set(ranges) == {"pdf", "docx", "html", "markdown"}
    assert ranges["pdf"]["variants"] == 2
    assert ranges["pdf"]["high"] > ranges["pdf"]["low"]
