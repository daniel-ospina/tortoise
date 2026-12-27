"""Bytes → text for the document formats customers actually hold (#14718).

WHY THIS EXISTS. Every ingest door in this repo read **text**: a file whose
bytes did not decode as UTF-8 was refused with *"non-UTF-8 content (decode
failure) — never hashed"* (``sdk.TortoiseSDK._index_process_unit``), and the
only route that ever mentioned a ``.pdf`` did so in a docstring example where
the **caller** parsed it. So *"hand us a pack of documents"* meant *"hand us a
pack of already-extracted UTF-8 markdown"* — a real limit, invisible from the
outside, and the reason a cost calculator could not accept a size in bytes
(``docs/architecture/USAGE-AND-OVERAGE.md`` §6.3, C).

This module is the ONE parse layer. It is deliberately transport-agnostic and
graph-free: ``parse_document_bytes`` takes bytes and returns text, and the
existing per-item unit (:meth:`TortoiseSDK._index_process_unit`) calls it. There
is no second ingest pipeline — a parsed document flows through the SAME
``:Source`` identity, the same ``contentHash``, the same guards and the same
pack/kind resolution as a ``.md`` file.

⛔ THE ONE DECISION THAT MATTERS — A SCANNED PDF IS REFUSED, NOT OCR'd.
A scan is an image per page. Extracting it means OCR: a per-PAGE cost class
rather than a per-token one, a different failure mode (characters that are
silently wrong), and a different quality bar. This module therefore **refuses a
PDF that yields no text with a NAMED reason** (``scanned_pdf_no_text``) instead
of filing an empty document — a named refusal is a product behaviour a customer
can act on, and it is the only arm that does not quietly add an unpriced cost
class to the ingest bill. OCR is its own issue.

FORMATS AND THEIR LIBRARIES (and why each is this one):

* **PDF → ``pypdf``** (BSD-3-Clause). Pure Python, no native build, and its
  licence is compatible with this repo's BUSL-1.1 — ``PyMuPDF``/MuPDF is AGPL-3.0
  and is refused on licence grounds alone, not on quality.
* **DOCX → the standard library** (``zipfile`` + ``xml.etree``). Deliberately
  NOT ``python-docx``: that library extracts a document through ``lxml`` and
  offers **no** way to bound what it decompresses, and a decompression bound is
  not optional here (a DOCX is a ZIP, so it is the one format where a handful of
  bytes can expand to gigabytes). The bound has to be applied to the archive
  BEFORE the XML is trusted, so the archive is read with ``zipfile`` either way —
  at which point ``python-docx`` would be a second, unbounded reader of the same
  ZIP. Fewer dependencies, and the safety property is structural rather than
  borrowed.
* **HTML → ``beautifulsoup4``** with the stdlib ``html.parser`` (MIT, pure
  Python, no ``lxml`` native build). Real-world HTML is malformed, and a
  hand-rolled tag walker on ``html.parser`` is the thing that gets
  ``<script>`` boilerplate and mis-nested markup wrong silently.

⛔ A BYTE IS NOT A TOKEN, AND THIS MODULE NEVER PRETENDS OTHERWISE.
``estimated_tokens`` uses the repo's own STATED estimator (1 token ≈ 4 UTF-8
bytes — ``recall_neighborhood.estimate_tokens``), not a real BPE tokenizer: a
BPE table is a network download and a count that sometimes cannot be produced is
worse than a stated estimate that always can. The byte→token FIGURE a customer is
quoted comes from measuring a pinned corpus of real files per format
(``tools/measure_doc_corpus.py`` + the published ranges in
``docs/architecture/USAGE-AND-OVERAGE.md`` §6.3), because a PDF's bytes are
mostly layout, fonts and images while its text is not.

SHARED, NOT OWNED. ``#15761`` Slice 2 (binary document ingestion on
``tortoise_ingest_knowledge``) consumes :func:`parse_document_bytes` directly —
see the coordination note on #14718 (2026-12-10). Nothing in this module knows
about HTTP, batches or graphs, so that consumer does not have to fork it.
"""
from __future__ import annotations

import io
import re
import threading
import zipfile
from dataclasses import dataclass
from xml.etree import ElementTree

from .recall_neighborhood import estimate_tokens

# ── format identifiers (the ``format`` field on ParsedDocument) ────────────
FORMAT_PDF = "pdf"
FORMAT_DOCX = "docx"
FORMAT_HTML = "html"
FORMAT_TEXT = "text"
FORMAT_VTT = "vtt"
FORMAT_SRT = "srt"

SUPPORTED_FORMATS: tuple[str, ...] = (
    FORMAT_PDF, FORMAT_DOCX, FORMAT_HTML, FORMAT_TEXT, FORMAT_VTT, FORMAT_SRT,
)

# ── safety bounds ─────────────────────────────────────────────────────────
#: Refuse to parse anything larger than this. The ingest door has its own
#: ``TORTOISE_MAX_FILE_MB`` guard (default 50 MB) in front of this one; the
#: bound is repeated here because this module is also called directly by
#: ``#15761``'s tool surface, which has no such guard.
MAX_PARSE_BYTES = 25 * 1024 * 1024

#: ⛔ THE ZIP-BOMB BOUND (DOCX). A DOCX is a ZIP, so ``w:document`` can be a
#: 1 KB archive that expands to 10 GB. Both bounds must hold BEFORE any XML is
#: parsed: total declared uncompressed size, and the ratio of compressed to
#: uncompressed (a legitimate DOCX sits well under 20:1).
MAX_UNCOMPRESSED_BYTES = 100 * 1024 * 1024
MAX_COMPRESSION_RATIO = 100

#: A text-native PDF page carries real words. A scan carries none — pypdf may
#: scrape a handful of stray glyphs off an image page's annotations, so the
#: floor is stated rather than "exactly zero". Below this, with an embedded
#: image present, the file is a scan and is refused BY NAME.
MIN_PDF_TEXT_CHARS = 20

#: Scanned-PDF OCR bounds (#17486): page count and rendered pixels. A scan past
#: the page bound is REFUSED by name rather than partially read; the pixel
#: bounds keep one page/tab from spending unbounded CPU in the local ONNX model
#: (COGS bound, no per-page LLM call).
MAX_OCR_PAGES = 5
MAX_OCR_PIXELS_PER_PAGE = 12_000_000
MAX_OCR_TOTAL_PIXELS = 40_000_000
OCR_TARGET_PAGE_WIDTH_PX = 1600
MAX_OCR_RENDER_SCALE = 2.0
MIN_OCR_TEXT_CHARS = 5

#: ⛔ THE XML DEPTH BOUND (DOCX). ``w:sdt`` (content controls) and unknown
#: wrapper elements are RECURSED into — they wrap body content instead of being
#: it — so a crafted ``word/document.xml`` can nest deeper than CPython's frame
#: limit. A ``RecursionError`` is **not** a :class:`DocumentParseError`, so it
#: would escape the CLOSED refusal set (:data:`REASONS`) and abort a whole
#: directory run at file N (the directory loop catches nothing) or leave a bulk
#: item non-terminal for the re-drive loop. The bound is STATED rather than
#: inherited from whatever the interpreter's limit happens to be: a real
#: document nests its wrappers single digits deep, so 64 is generous by an
#: order of magnitude (the uncontrolled-recursion DoS class — CVE-2026-9769).
MAX_XML_DEPTH = 64

#: Named refusals. This is the CLOSED set — a caller may switch on it, so a new
#: reason is a deliberate addition, never an ad-hoc string.
REASON_SCANNED_PDF = "scanned_pdf_no_text"
REASON_ENCRYPTED_PDF = "encrypted_pdf"
REASON_UNSUPPORTED = "unsupported_format"
REASON_CORRUPT = "corrupt_document"
REASON_ZIP_BOMB = "zip_bomb_refused"
REASON_EMPTY = "empty_document"
REASON_TOO_LARGE = "payload_too_large"
REASON_OCR_LIMIT = "pdf_ocr_page_limit"
REASON_OCR_FAILED = "pdf_ocr_failed"

REASONS: frozenset[str] = frozenset({
    REASON_SCANNED_PDF, REASON_ENCRYPTED_PDF, REASON_UNSUPPORTED,
    REASON_CORRUPT, REASON_ZIP_BOMB, REASON_EMPTY, REASON_TOO_LARGE,
    REASON_OCR_LIMIT, REASON_OCR_FAILED,
})


class DocumentParseError(ValueError):
    """A document that cannot become text — with a NAMED, actionable reason.

    ``reason`` is the machine-readable member of :data:`REASONS`; ``str(exc)``
    is the customer-facing sentence. Both are carried because the two audiences
    differ: the per-item status machine and a caller's retry logic need the
    token, and the person whose batch item failed needs the sentence.

    ``retryable`` is False for every reason this module raises today — every one
    of them is a property of the FILE (a scan does not become text on a second
    attempt; a corrupt document does not repair itself), so a retry spends a
    worker slot to reach the same verdict.
    """

    def __init__(self, reason: str, message: str, *, retryable: bool = False) -> None:
        super().__init__(f"{message} [{reason}]")
        self.reason = reason
        self.message = message
        self.retryable = retryable


@dataclass(frozen=True)
class ParsedDocument:
    """The result of turning a document's BYTES into the TEXT we file.

    ``byte_count`` is the size of the ORIGINAL file and ``char_count`` the size
    of what came out — the pair the bytes-per-token range is built from, kept
    beside the text so any reader can re-derive the ratio with their own
    tokenizer instead of trusting ``estimated_tokens``.
    """

    text: str
    format: str
    byte_count: int
    char_count: int
    estimated_tokens: int
    page_count: int | None = None
    warnings: tuple[str, ...] = ()

    @property
    def bytes_per_token(self) -> float:
        """Original bytes per estimated token — 0.0 when there is no text."""
        if self.estimated_tokens <= 0:
            return 0.0
        return self.byte_count / self.estimated_tokens

    def as_dict(self) -> dict:
        return {
            "format": self.format,
            "byte_count": self.byte_count,
            "char_count": self.char_count,
            "estimated_tokens": self.estimated_tokens,
            "page_count": self.page_count,
            "warnings": list(self.warnings),
        }


# ── detection ─────────────────────────────────────────────────────────────

#: ``%PDF-`` must be near the start; the spec allows leading junk, real files
#: put it on byte 0. 1 KB of tolerance covers a BOM or a mail header.
_PDF_MAGIC = b"%PDF-"
_ZIP_MAGIC = b"PK\x03\x04"

#: An HTML signature: a doctype, or an ``<html``/``<head``/``<body`` tag. A
#: fragment (``<p>…``) is NOT a signature on its own — plenty of markdown
#: carries inline HTML, and re-parsing a ``.md`` as HTML would strip the
#: structure the extractor reads.
_HTML_SIGNATURE_RE = re.compile(
    r"<!doctype\s+html|<html[\s>]|<head[\s>]|<body[\s>]", re.IGNORECASE
)

_HTML_EXTENSIONS = frozenset({".html", ".htm", ".xhtml"})
_PDF_EXTENSIONS = frozenset({".pdf"})
_DOCX_EXTENSIONS = frozenset({".docx"})
_TRANSCRIPT_EXTENSIONS = frozenset({".vtt", ".srt"})

_VTT_SIGNATURE_RE = re.compile(r"^\s*WEBVTT(?:[ \t\r\n]|$)")
_SRT_TIMING_RE = re.compile(
    r"(?m)^\s*\d{1,3}:\d{2}:\d{2}[,.]\d{3}\s*-->\s*"
    r"\d{1,3}:\d{2}:\d{2}[,.]\d{3}"
)
_SPEAKER_PREFIX_RE = re.compile(r"^([A-Z][^:\n]{0,58}):\s+(.*)$", re.DOTALL)

_DOCX_MAIN_PART = "word/document.xml"


def _suffix(filename: str | None) -> str:
    """The name's suffix, lowercased (used by ``declares_document_format`` and refusal messages)."""
    if not filename:
        return ""
    base = str(filename).replace("\\", "/").rsplit("/", 1)[-1]
    idx = base.rfind(".")
    return base[idx:].lower() if idx > 0 else ""


def _zip_names(data: bytes) -> set[str] | None:
    """The archive's part names, or ``None`` when the bytes are not a ZIP.

    ``zipfile`` is given the CENTRAL DIRECTORY only (``namelist``) — no member
    is decompressed here, so this cannot be the zip-bomb path.
    """
    if not data.startswith(_ZIP_MAGIC):
        return None
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            return set(archive.namelist())
    except (zipfile.BadZipFile, OSError, ValueError):
        return None


def detect_document_format(
    data: bytes,
    *,
    filename: str | None = None,
    mime_type: str | None = None,
) -> str:
    """Which format these bytes are — by CONTENT first, name/mime only as a hint.

    ⛔ **The extension never decides on its own.** A ``report.pdf`` that is
    really a ZIP, and a ``notes.md`` that is really a PDF, are both ordinary
    accidents; trusting the name turns the first into a confusing parse failure
    and the second into a silent empty body. The precedence is:

    1. ``%PDF-`` magic → PDF;
    2. a ZIP whose members include ``word/document.xml`` → DOCX (a ZIP WITHOUT
       that member is not a DOCX — it is an unsupported container, and saying so
       is more useful than a corrupt-document verdict);
    3. an HTML signature in the decoded head → HTML;
    4. the bytes decode as UTF-8 → text;
    5. otherwise → :data:`REASON_UNSUPPORTED`.

    ``mime_type`` and ``filename`` are accepted for the callers that hold them
    (``#15761`` receives both) and are used ONLY to break a tie the content
    leaves: a ``.pdf`` name on undecodable bytes still resolves to... nothing.
    A name can never promote bytes into a format they can be parsed as, because
    the parser would fail anyway — it can only make the REFUSAL more specific.
    """
    head = data[:4096]
    if _PDF_MAGIC in data[:1024]:
        return FORMAT_PDF

    names = _zip_names(data)
    if names is not None:
        if _DOCX_MAIN_PART in names:
            return FORMAT_DOCX
        raise DocumentParseError(
            REASON_UNSUPPORTED,
            "this file is a ZIP archive but not a DOCX (no "
            f"{_DOCX_MAIN_PART}) — only PDF, DOCX, HTML, transcripts and "
            "UTF-8 text are accepted",
        )

    try:
        decoded_head = head.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        decoded_head = head.decode("utf-8", errors="ignore")
    decoded_head = decoded_head.lstrip("\ufeff")
    if _VTT_SIGNATURE_RE.search(decoded_head):
        return FORMAT_VTT
    if _SRT_TIMING_RE.search(decoded_head):
        return FORMAT_SRT
    if _HTML_SIGNATURE_RE.search(decoded_head):
        return FORMAT_HTML

    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        # ⛔ THE OLD REFUSAL, now only for what is genuinely unreadable. The
        # name/mime that the caller supplied is echoed so the refusal names the
        # thing the customer thought they sent.
        kind = (mime_type or "").strip() or _suffix(filename) or "unknown"
        raise DocumentParseError(
            REASON_UNSUPPORTED,
            f"unsupported document format ({kind}): the bytes are neither PDF, "
            "DOCX, HTML nor UTF-8 text",
        ) from None
    return FORMAT_TEXT


# ── text normalisation shared by every format ─────────────────────────────

_SPACE_RUN_RE = re.compile(r"[ \t\u00a0]+")
_BLANK_RUN_RE = re.compile(r"\n{3,}")


def _normalize(text: str) -> str:
    """Universal newlines, no trailing spaces, at most one blank line.

    Whitespace is not free — it is billed as tokens and it is the difference
    between an extractor reading a paragraph boundary and reading 400 empty
    lines. Line STRUCTURE is preserved (a single ``\\n`` is content), runs of
    three or more collapse to one blank separator.
    """
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = _SPACE_RUN_RE.sub(" ", text)
    text = "\n".join(line.strip() for line in text.split("\n"))
    return _BLANK_RUN_RE.sub("\n\n", text).strip()


def _nonwhite_len(text: str) -> int:
    return len("".join(text.split()))


# ── PDF ───────────────────────────────────────────────────────────────────

def _page_has_image(page) -> bool:
    """True when this page paints a raster image.

    The distinction decides WHICH named refusal a text-less PDF earns, and the
    two are not interchangeable to a customer: ``scanned_pdf_no_text`` means
    "your file is a scan, we cannot read it without OCR" (act on it: send the
    source text), ``empty_document`` means "your file has no content" (act on
    it: check the export). Guessing one for the other sends them down the wrong
    path.
    """
    try:
        resources = page.get("/Resources")
        if resources is None:
            return False
        resources = resources.get_object()
        xobjects = resources.get("/XObject")
        if xobjects is None:
            return False
        for obj in xobjects.get_object().values():
            resolved = obj.get_object()
            if resolved.get("/Subtype") == "/Image":
                return True
    except Exception:
        # A malformed resource dictionary is not evidence of a scan; it is
        # evidence of a malformed file, which the text check will refuse.
        return False
    return False


def _parse_pdf(data: bytes) -> ParsedDocument:
    try:
        from pypdf import PdfReader
    except ImportError as exc:  # pragma: no cover - pypdf is a declared dep
        raise DocumentParseError(
            REASON_UNSUPPORTED,
            "PDF support requires the 'pypdf' package, which is not installed "
            "on this server",
        ) from exc

    try:
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted:
            # A PDF encrypted with an EMPTY user password is readable and
            # common (exporters do this to set permissions); one with a real
            # user password is not, and must be NAMED rather than reported as
            # corrupt — the customer can fix it by re-exporting unencrypted.
            try:
                unlocked = bool(reader.decrypt(""))
            except Exception:
                unlocked = False
            if not unlocked:
                raise DocumentParseError(
                    REASON_ENCRYPTED_PDF,
                    "this PDF is password-protected — re-export it without a "
                    "password (or with an empty one) and send it again",
                )
        pages = list(reader.pages)
    except DocumentParseError:
        raise
    except Exception as exc:
        raise DocumentParseError(
            REASON_CORRUPT,
            f"this PDF could not be read ({type(exc).__name__}: {exc}) — the "
            "file is truncated or malformed",
        ) from exc

    if not pages:
        raise DocumentParseError(
            REASON_EMPTY, "this PDF has no pages, so it contains no text"
        )

    chunks: list[str] = []
    image_pages = 0
    unreadable_pages = 0
    for page in pages:
        try:
            page_text = page.extract_text() or ""
        except Exception:
            # One unreadable page must not discard the other 400. Record it and
            # carry on; the count travels as a warning on the ParsedDocument so
            # a partial extraction is VISIBLE rather than silent.
            chunks.append("")
            unreadable_pages += 1
            continue
        chunks.append(page_text)
        if _page_has_image(page):
            image_pages += 1

    text = _normalize("\n\n".join(chunk for chunk in chunks if chunk))
    nonwhite = _nonwhite_len(text)
    warnings: list[str] = []

    if nonwhite == 0:
        if image_pages or unreadable_pages:
            ocr_text = _pdf_ocr_text(data, len(pages))
            warnings.append(f"ocr_pages:{len(pages)}")
            return _build(FORMAT_PDF, data, ocr_text, page_count=len(pages),
                          warnings=warnings)
        raise DocumentParseError(
            REASON_EMPTY,
            f"this PDF produced no text from {len(pages)} page(s) — it has no "
            "content to extract",
        )
    if unreadable_pages:
        warnings.append(f"unreadable_pages:{unreadable_pages}")
    if image_pages and nonwhite < MIN_PDF_TEXT_CHARS:
        ocr_text = _pdf_ocr_text(data, len(pages))
        ocr_nonwhite = _nonwhite_len(ocr_text)
        if ocr_nonwhite > nonwhite:
            text = ocr_text
            nonwhite = ocr_nonwhite
            warnings.append(f"ocr_pages:{len(pages)}")
    if image_pages:
        warnings.append(f"pages_with_images:{image_pages}")

    return _build(FORMAT_PDF, data, text, page_count=len(pages), warnings=warnings)


# ── DOCX ──────────────────────────────────────────────────────────────────

_W_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_HEADING_STYLE_RE = re.compile(r"heading\s*([1-6])", re.IGNORECASE)


def _docx_archive(data: bytes) -> zipfile.ZipFile:
    """Open the archive, REFUSING a zip bomb before a single member is read.

    Both bounds are checked against the central directory's declared sizes:
    total uncompressed bytes, and the compressed:uncompressed ratio. Neither
    reads a byte of content, which is the point — the bomb is refused before it
    is a bomb.
    """
    if len(data) > MAX_PARSE_BYTES:
        raise DocumentParseError(
            REASON_TOO_LARGE,
            f"this file is {len(data)} bytes, over the {MAX_PARSE_BYTES}-byte "
            "parse limit",
        )
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
        infos = archive.infolist()
    except (zipfile.BadZipFile, OSError, ValueError) as exc:
        raise DocumentParseError(
            REASON_CORRUPT,
            f"this DOCX could not be opened ({type(exc).__name__}: {exc}) — it "
            "is truncated or not a DOCX archive",
        ) from exc

    total_uncompressed = sum(info.file_size for info in infos)
    if total_uncompressed > MAX_UNCOMPRESSED_BYTES:
        archive.close()
        raise DocumentParseError(
            REASON_ZIP_BOMB,
            f"this DOCX declares {total_uncompressed} bytes uncompressed, over "
            f"the {MAX_UNCOMPRESSED_BYTES}-byte limit",
        )
    total_compressed = sum(info.compress_size for info in infos)
    if total_compressed and total_uncompressed / total_compressed > MAX_COMPRESSION_RATIO:
        archive.close()
        raise DocumentParseError(
            REASON_ZIP_BOMB,
            f"this DOCX expands {total_uncompressed / total_compressed:.0f}:1 "
            "and was refused as a decompression bomb",
        )
    if _DOCX_MAIN_PART not in {info.filename for info in infos}:
        archive.close()
        raise DocumentParseError(
            REASON_CORRUPT,
            f"this DOCX has no {_DOCX_MAIN_PART} — there is no document body to "
            "extract",
        )
    return archive


def _docx_paragraph_text(paragraph) -> str:
    """The visible text of one ``w:p``: runs, tabs and explicit breaks.

    ``w:t`` carries the text; ``w:tab`` and ``w:br`` are STRUCTURE inside a
    paragraph and are rendered as the whitespace they are, or a heading and its
    dateline fuse into one token soup.
    """
    parts: list[str] = []
    for node in paragraph.iter():
        if node.tag == f"{_W_NS}t":
            parts.append(node.text or "")
        elif node.tag == f"{_W_NS}tab":
            parts.append("\t")
        elif node.tag in (f"{_W_NS}br", f"{_W_NS}cr"):
            parts.append("\n")
    return "".join(parts)


def _docx_heading_level(paragraph) -> int | None:
    """Heading level from the paragraph style, or ``None`` for body text.

    Word stores the outline level in ``w:pStyle/@w:val`` with values like
    ``Heading1``/``heading 2``. Style ids are stable across the OOXML writers
    customers actually use; the LOCALIZED display name lives in ``styles.xml``
    and is deliberately not consulted.
    """
    props = paragraph.find(f"{_W_NS}pPr")
    if props is None:
        return None
    style = props.find(f"{_W_NS}pStyle")
    if style is None:
        return None
    match = _HEADING_STYLE_RE.search(style.get(f"{_W_NS}val", "") or "")
    return int(match.group(1)) if match else None


def _docx_table_markdown(table, depth: int = 0) -> str:
    """A ``w:tbl`` as a markdown table — rows on their own line, cells ``|``.

    A table flattened into prose loses the column association, which is most of
    what a table means; keeping the pipes costs three tokens a row. Each cell
    is walked with :func:`_docx_body_blocks` so paragraphs wrapped in ``w:sdt``
    content controls or nested ``w:tbl`` cells are preserved under the same
    :data:`MAX_XML_DEPTH` bound.
    """
    if depth > MAX_XML_DEPTH:
        raise DocumentParseError(
            REASON_CORRUPT,
            f"this DOCX nests tables/wrappers more than {MAX_XML_DEPTH} deep, "
            "past the depth bound — it is refused rather than walked",
        )
    rows: list[str] = []
    for row in table.findall(f"{_W_NS}tr"):
        cells = []
        for cell in row.findall(f"{_W_NS}tc"):
            cell_blocks = _docx_body_blocks(cell, depth + 1)
            cell_text = _normalize(" ".join(cell_blocks).replace("\n", " "))
            cells.append(cell_text)
        if any(cells):
            rows.append("| " + " | ".join(cells) + " |")
    return "\n".join(rows)


def _docx_body_blocks(container, depth: int = 0) -> list[str]:
    """Blocks in DOCUMENT ORDER, headings and tables included.

    ``document.xml`` interleaves ``w:p`` and ``w:tbl`` at the body level, so the
    walk is over children and recurses into tables — sorting the blocks by type
    instead would move every table to the end of the document and break the
    narrative the extractor reads.

    ``depth`` is the wrapper-nesting budget (:data:`MAX_XML_DEPTH`). Exhausting
    it is a NAMED refusal rather than a ``RecursionError``, so the refusal set a
    caller switches on stays closed.
    """
    if depth > MAX_XML_DEPTH:
        raise DocumentParseError(
            REASON_CORRUPT,
            f"this DOCX nests wrapper elements more than {MAX_XML_DEPTH} deep, "
            "past the depth bound — it is refused rather than walked",
        )
    blocks: list[str] = []
    for child in list(container):
        if child.tag == f"{_W_NS}p":
            text = _normalize(_docx_paragraph_text(child))
            if not text:
                continue
            level = _docx_heading_level(child)
            if level:
                text = f"{'#' * level} {text}"
            blocks.append(text)
        elif child.tag == f"{_W_NS}tbl":
            table = _docx_table_markdown(child, depth + 1)
            if table:
                blocks.append(table)
        else:
            # w:sdt (content controls) and w:sectPr wrap body content rather
            # than being it — recurse so a document authored in a template is
            # not silently half-empty.
            blocks.extend(_docx_body_blocks(child, depth + 1))
    return blocks


class _OcrUnavailable(RuntimeError):
    """The optional OCR extra is not installed in this process."""


#: Lazily built once and serialized: the ONNX model is ~150 MB resident, so one
#: shared engine + one lock keeps concurrent uploads from multiplying that cost.
_OCR_ENGINE = None
_OCR_LOCK = threading.Lock()


def _ocr_pdf_text(data: bytes, page_count: int) -> str:
    """OCR a scanned PDF via pypdfium2 + RapidOCR (optional `ocr` extra).

    This is the seam tests replace; raising :class:`_OcrUnavailable` keeps the
    existing ``scanned_pdf_no_text`` refusal when the extra is absent.
    """
    try:
        import pypdfium2 as pdfium
        from rapidocr import RapidOCR
    except Exception as exc:  # pragma: no cover - exercised by the no-extra env
        raise _OcrUnavailable(f"{type(exc).__name__}: {exc}") from exc

    global _OCR_ENGINE
    with _OCR_LOCK:
        if _OCR_ENGINE is None:
            _OCR_ENGINE = RapidOCR()
        engine = _OCR_ENGINE
        document = pdfium.PdfDocument(data)
        pages: list[str] = []
        total_pixels = 0
        try:
            limit = min(page_count, len(document), MAX_OCR_PAGES)
            for index in range(limit):
                page = document[index]
                width, height = page.get_size()
                scale = min(
                    MAX_OCR_RENDER_SCALE,
                    max(1.0, OCR_TARGET_PAGE_WIDTH_PX / max(width, 1.0)),
                )
                pixels = width * scale * height * scale
                if pixels > MAX_OCR_PIXELS_PER_PAGE:
                    scale *= (MAX_OCR_PIXELS_PER_PAGE / pixels) ** 0.5
                    pixels = width * scale * height * scale
                if total_pixels + pixels > MAX_OCR_TOTAL_PIXELS:
                    raise DocumentParseError(
                        REASON_OCR_LIMIT,
                        f"this scanned PDF exceeds the OCR pixel budget "
                        f"({int(MAX_OCR_TOTAL_PIXELS):,} rendered pixels across "
                        f"at most {MAX_OCR_PAGES} pages); split it and ingest "
                        "the pages you need",
                    )
                image = page.render(scale=scale).to_pil()
                result = engine(image)
                texts = [str(t).strip() for t in (getattr(result, "txts", None) or ())
                         if str(t).strip()]
                total_pixels += int(pixels)
                if texts:
                    pages.append("\n".join(texts))
        finally:
            document.close()
        return "\n\n".join(pages)


def _pdf_ocr_text(data: bytes, page_count: int) -> str:
    """Bounded OCR fallback for a scanned PDF; refuses BY NAME on every edge."""
    if page_count > MAX_OCR_PAGES:
        raise DocumentParseError(
            REASON_OCR_LIMIT,
            f"this PDF is a scan with {page_count} page(s), over the "
            f"{MAX_OCR_PAGES}-page OCR bound; split it and ingest the pages "
            "you need, or upload clear source text instead",
        )
    try:
        ocr_text = _ocr_pdf_text(data, page_count)
    except DocumentParseError:
        raise
    except _OcrUnavailable as exc:
        raise DocumentParseError(
            REASON_SCANNED_PDF,
            f"this PDF is a scan — its {page_count} page(s) yield no "
            f"extractable text, and OCR is not enabled on this server ({exc}); "
            "install the 'ocr' extra (pypdfium2 + rapidocr + onnxruntime) or "
            "send the source text",
        ) from exc
    except Exception as exc:
        raise DocumentParseError(
            REASON_OCR_FAILED,
            f"OCR failed on this scanned PDF ({type(exc).__name__}: {exc})",
        ) from exc
    normalized = _normalize(ocr_text)
    if _nonwhite_len(normalized) < MIN_OCR_TEXT_CHARS:
        raise DocumentParseError(
            REASON_SCANNED_PDF,
            f"this PDF is a scan — OCR across {page_count} page(s) produced "
            "no usable text; send the source text or a clearer scan",
        )
    return normalized


# ── transcripts (WebVTT / SRT, #17486) ────────────────────────────────────


def _parse_transcript(data: bytes, fmt: str) -> ParsedDocument:
    """Read a .vtt/.srt transcript preserving cue times and speaker turns.

    The extractor reads text, so each cue becomes one line carrying its own
    timestamp window and speaker label (``[00:00:01.000 --> 00:00:04.000]
    Alice: …``). Stripping timing metadata (the #14934 finding) or merging a
    speaker's turn into anonymous prose would lose the provenance a meeting
    transcript exists to provide.
    """
    try:
        import webvtt
    except ImportError as exc:  # pragma: no cover - declared base dependency
        raise DocumentParseError(
            REASON_UNSUPPORTED,
            "transcript support requires the 'webvtt-py' package, which is "
            "not installed on this server",
        ) from exc

    try:
        raw_text = data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise DocumentParseError(
            REASON_CORRUPT,
            f"this {fmt.upper()} transcript is not valid UTF-8 "
            f"({type(exc).__name__}: {exc})",
        ) from exc
    try:
        captions = (
            webvtt.from_string(raw_text)
            if fmt == FORMAT_VTT
            else webvtt.from_string(raw_text, format="srt")
        )
        cues = list(captions)
    except Exception as exc:
        raise DocumentParseError(
            REASON_CORRUPT,
            f"this {fmt.upper()} transcript could not be parsed "
            f"({type(exc).__name__}: {exc})",
        ) from exc

    lines: list[str] = []
    speaker_turns = 0
    for cue in cues:
        cue_text = str(getattr(cue, "text", "") or "").strip()
        if not cue_text:
            continue
        speaker = str(getattr(cue, "voice", None) or "").strip() or None
        if speaker is None:
            first_line, _sep, rest = cue_text.partition("\n")
            match = _SPEAKER_PREFIX_RE.match(first_line)
            if match:
                speaker = match.group(1).strip()
                cue_text = (
                    f"{match.group(2)}\n{rest}".strip() if rest else match.group(2).strip()
                )
        body = " ".join(part.strip() for part in cue_text.splitlines() if part.strip())
        if not body:
            continue
        stamp = f"[{cue.start} --> {cue.end}]"
        label = f"{speaker}: " if speaker else ""
        lines.append(f"{stamp} {label}{body}")
        if speaker:
            speaker_turns += 1
    if not lines:
        raise DocumentParseError(
            REASON_EMPTY,
            f"this {fmt.upper()} transcript contains no cue text",
        )
    text = _normalize("\n".join(lines))
    warnings = [f"cues:{len(lines)}"]
    if speaker_turns:
        warnings.append(f"speaker_turns:{speaker_turns}")
    return _build(fmt, data, text, warnings=warnings)


def _parse_docx(data: bytes) -> ParsedDocument:
    archive = _docx_archive(data)
    try:
        xml = archive.read(_DOCX_MAIN_PART)
    except (KeyError, zipfile.BadZipFile, OSError, ValueError) as exc:
        raise DocumentParseError(
            REASON_CORRUPT,
            f"this DOCX's document body could not be read ({type(exc).__name__}: "
            f"{exc})",
        ) from exc
    finally:
        archive.close()

    try:
        root = ElementTree.fromstring(xml)
    except ElementTree.ParseError as exc:
        raise DocumentParseError(
            REASON_CORRUPT,
            f"this DOCX's document body is not valid XML ({exc})",
        ) from exc

    body = root.find(f"{_W_NS}body")
    if body is None:
        raise DocumentParseError(
            REASON_CORRUPT, "this DOCX has no document body to extract"
        )
    blocks = _docx_body_blocks(body)
    text = _normalize("\n\n".join(blocks))
    if not text:
        raise DocumentParseError(
            REASON_EMPTY, "this DOCX contains no text"
        )
    return _build(FORMAT_DOCX, data, text)


# ── HTML ──────────────────────────────────────────────────────────────────

#: Boilerplate that is not content. ``nav``/``footer``/``aside`` are the
#: site-chrome family; ``script``/``style``/``noscript``/``template`` are the
#: code family. Leaving either in files tag soup and JavaScript as "tokens" the
#: extractor then has to reason about as if a customer wrote it.
_HTML_DROP_TAGS = (
    "script", "style", "noscript", "template", "nav", "footer", "aside",
    "svg", "iframe", "form",
)

#: Block-level elements that carry prose. A block BOUNDS a text run: the run
#: before it is flushed and the block's own text starts a new line, so two
#: sibling blocks never fuse. A container that holds no block tag at all
#: (``div``, ``span``, ``section``, ``article``, ``address``, ``a``, ``body``)
#: is CONTENT, and its text is emitted like any other run — see
#: :func:`_html_collect`.
_HTML_BLOCK_TAGS = (
    "h1", "h2", "h3", "h4", "h5", "h6",
    "p", "li", "pre", "blockquote", "td", "th", "dd", "dt", "figcaption", "caption",
)
_HTML_BLOCK_TAG_SET = frozenset(_HTML_BLOCK_TAGS)

_HTML_HEADING_LEVELS = {f"h{i}": i for i in range(1, 7)}


def _html_containers_with_blocks(root) -> set[int]:
    """``id()`` of every element that contains a block-tag descendant.

    Computed BOTTOM-UP in ONE pass: ``find_all`` yields document order, so
    reversing it visits every child before its parent, and one glance at an
    element's direct children answers the question for its whole subtree.

    ⛔ It is a precomputed SET and not a per-element ``element.find_all(True)``
    because that test is quadratic in nesting depth: a 1 MB page of nested
    ``<blockquote>``s (13 bytes a level, and ``blockquote`` is a block tag) is
    ~3·10⁹ bs4 visits with no timeout anywhere on the parse path. The byte and
    ZIP bounds in this module bound the INPUT SIZE, never the traversal SHAPE,
    so this single pass is what bounds the shape (the unbounded-DOM-search DoS
    class — CVE-2026-9769 / PYSEC-2026-3854).
    """
    marked: set[int] = set()
    for element in reversed(root.find_all(True)):
        for child in element.children:
            name = getattr(child, "name", None)
            if name is not None and (name in _HTML_BLOCK_TAG_SET or id(child) in marked):
                marked.add(id(element))
                break
    return marked


def _html_collect(node, blocks: list[str], level: int, has_block: set[int],
                  text_type: type, depth: int = 0) -> None:
    """Emit ``node``'s prose as lines, in DOCUMENT ORDER.

    A text run is the text between block boundaries: it is flushed whenever a
    block element starts, so an ``h2`` and the ``div`` beside it never fuse into
    one line, while text nested inside INLINE markup (``<p>a <em>b</em></p>``)
    stays in ONE line instead of being split at the ``<em>``.

    ``depth`` enforces :data:`MAX_XML_DEPTH` so deeply nested HTML wrappers or
    block tags raise a NAMED :class:`DocumentParseError` instead of a
    ``RecursionError`` that would escape the closed refusal set.

    ⛔ A container that holds no block tag is CONTENT, not structure. Emitting
    only the ``p``/``li``/``h*`` family dropped every word a CMS or an SPA put
    directly in a ``div``/``span``/``section`` — silent content loss, with no
    warning and a ``contentHash`` over the truncated text, which is the failure
    mode this whole module exists to prevent.
    """
    if depth > MAX_XML_DEPTH:
        raise DocumentParseError(
            REASON_CORRUPT,
            f"this HTML nests block/wrapper elements more than {MAX_XML_DEPTH} deep, "
            "past the depth bound — it is refused rather than walked",
        )
    buffer: list[str] = []

    def flush() -> None:
        text = _normalize(" ".join(buffer))
        buffer.clear()
        if not text:
            return
        blocks.append(f"{'#' * level} {text}" if level else text)

    for child in node.children:
        name = getattr(child, "name", None)
        if name is None:
            # Text, not markup commentary: ``Comment``/``Doctype``/``PI`` are
            # NavigableString SUBCLASSES, so an ``isinstance`` test here would
            # file ``<!-- TODO -->`` and ``<!DOCTYPE html>`` as customer prose.
            if type(child) is text_type:  # exact type is the point, not isinstance
                buffer.append(str(child))
        elif name in _HTML_BLOCK_TAG_SET:
            flush()
            _html_collect(child, blocks, _HTML_HEADING_LEVELS.get(name, 0),
                          has_block, text_type, depth + 1)
        elif id(child) in has_block:
            # A wrapper (``div``, ``section``, a ``li``'s nested list, …) that
            # holds blocks of its own: its direct text ends this run, and its
            # blocks are emitted where they sit in the document.
            flush()
            _html_collect(child, blocks, level, has_block, text_type, depth + 1)
        else:
            buffer.append(child.get_text(" ", strip=True))
    flush()


def _parse_html(data: bytes) -> ParsedDocument:
    try:
        from bs4 import BeautifulSoup, NavigableString
    except ImportError as exc:  # pragma: no cover - bs4 is a declared dep
        raise DocumentParseError(
            REASON_UNSUPPORTED,
            "HTML support requires the 'beautifulsoup4' package, which is not "
            "installed on this server",
        ) from exc

    try:
        soup = BeautifulSoup(data, "html.parser")
    except Exception as exc:
        raise DocumentParseError(
            REASON_CORRUPT,
            f"this HTML could not be parsed ({type(exc).__name__}: {exc})",
        ) from exc

    for tag in soup(list(_HTML_DROP_TAGS)):
        tag.decompose()

    # ⛔ No whole-document fallback any more: the walk emits EVERY text node, so
    # a fragment (only ``<p>…``) and a bare-text page are covered by the same
    # pass — the old fallback only ever fired when there was no block markup,
    # which is exactly the case that used to rescue text the block-only loop
    # dropped.
    #
    # The walk starts at ``<body>``: ``<title>`` is head METADATA, and on
    # essentially every real page it repeats the ``h1`` verbatim — emitting both
    # bills the customer twice for one piece of content. It is still the
    # fallback below, so a page whose ONLY prose is its title is filed rather
    # than refused as empty.
    root = soup.body or soup
    blocks: list[str] = []
    _html_collect(root, blocks, 0, _html_containers_with_blocks(root),
                  NavigableString)
    if not blocks and soup.title is not None:
        title = _normalize(soup.title.get_text(" ", strip=True))
        if title:
            blocks = [title]

    text = _normalize("\n\n".join(blocks))
    if not text:
        raise DocumentParseError(
            REASON_EMPTY, "this HTML contains no text after scripts and site "
                          "chrome were removed"
        )
    return _build(FORMAT_HTML, data, text)


# ── assembly ──────────────────────────────────────────────────────────────

def _build(
    fmt: str,
    data: bytes,
    text: str,
    *,
    page_count: int | None = None,
    warnings: list[str] | None = None,
) -> ParsedDocument:
    return ParsedDocument(
        text=text,
        format=fmt,
        byte_count=len(data),
        char_count=len(text),
        estimated_tokens=estimate_tokens(text),
        page_count=page_count,
        warnings=tuple(warnings or ()),
    )


def parse_document_bytes(
    data: bytes,
    *,
    filename: str | None = None,
    mime_type: str | None = None,
) -> ParsedDocument:
    """Turn a document's bytes into the text this product files.

    The ONE entry point. Raises :class:`DocumentParseError` carrying a member of
    :data:`REASONS` for every document that cannot become text — including a
    scanned PDF, which is the failure mode that matters: it must never be filed
    as an empty document, because an empty document looks like a successful
    ingest from every surface the customer can see.

    ``filename`` and ``mime_type`` are HINTS for the refusal message only; the
    format is decided by content (see :func:`detect_document_format`).
    """
    if not isinstance(data, (bytes, bytearray, memoryview)):
        raise TypeError(f"parse_document_bytes expects bytes, got {type(data).__name__}")
    data = bytes(data)
    if not data:
        raise DocumentParseError(REASON_EMPTY, "this file is empty")
    if len(data) > MAX_PARSE_BYTES:
        raise DocumentParseError(
            REASON_TOO_LARGE,
            f"this file is {len(data)} bytes, over the {MAX_PARSE_BYTES}-byte "
            "parse limit",
        )

    fmt = detect_document_format(data, filename=filename, mime_type=mime_type)
    if fmt == FORMAT_PDF:
        return _parse_pdf(data)
    if fmt == FORMAT_DOCX:
        return _parse_docx(data)
    if fmt == FORMAT_HTML:
        return _parse_html(data)
    if fmt in (FORMAT_VTT, FORMAT_SRT):
        return _parse_transcript(data, fmt)
    text = _normalize(data.decode("utf-8"))
    if not text:
        raise DocumentParseError(REASON_EMPTY, "this file contains no text")
    return _build(FORMAT_TEXT, data, text)


def declares_document_format(filename: str | None) -> bool:
    """True when the NAME claims a format this module parses (PDF/DOCX/HTML/transcripts).

    The ingest door uses this to decide whether a file that decoded as UTF-8
    should still be PARSED. It exists as a function so the extension list has
    ONE definition: an HTML file decodes fine — it is valid text — and filing it
    raw would put every ``<script>`` and every ``class="…"`` into the graph as
    if a customer had written it.

    Matching is CASE-INSENSITIVE: the directory walker still applies
    :func:`index_walk.is_indexable_name`'s case-sensitive gate before reaching
    this door, while the bulk route bypasses the walker and hands refs such as
    ``Report.HTML`` straight to ``_index_process_unit`` — so case-insensitive
    matching keeps uppercase HTML uploads from being filed raw as markup.
    """
    return _suffix(filename) in (
        _HTML_EXTENSIONS | _PDF_EXTENSIONS | _DOCX_EXTENSIONS | _TRANSCRIPT_EXTENSIONS
    )
