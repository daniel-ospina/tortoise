"""Two-layer CSV / TSV / XLSX ingestion — #15761 Slice 3.

Handing a spreadsheet to a claim extractor as flat text fails in two opposite
ways: a 1,000-row financial model explodes into 1,000 low-value numeric
statements (corrupting EP confidence propagation and burning extraction
tokens), while a binary ``.xlsx`` cannot be read as text at all. This module is
the deterministic half of the fix — the owner-approved **two-layer** pattern
(decision D2 on #15761, relayed 2026-12-10; competitor research recorded on
#15761#issuecomment-7597301114):

* **Layer 1 — schema & structure.** Parse the payload deterministically and
  return ``schema_summary`` (sheets, dimensions, headers, formula count,
  classification) for the ``:Source``'s ``summary`` — the navigator and
  provenance anchor. The raw file stays the authoritative calculation
  artifact; the graph records *what the file is*, not its cells.
* **Layer 2 — bounded narrative.** Build ``brief_markdown``: a compact brief
  that keeps the epistemic content (explicit assumptions, drivers, constraints,
  labelled summary rows, and the text cells of qualitative sheets) and
  **omits bulk raw numeric rows**. Only this brief reaches
  ``_ingest_document_text``'s extractor seam, so ``#4911`` redaction,
  ``#3892`` no-provider degradation and §17.1 journal durability are inherited
  unchanged rather than re-implemented.

Nothing here writes to the graph. ``tortoise/tabular_ingest.py`` is pure: bytes
in, a frozen ``TabularParseResult`` out.

Fail-closed, never a silent empty body
-------------------------------------
Every refusal raises ``TabularIngestError`` (a ``ValueError``) with a named
reason: encrypted/corrupt zip, ``.xls`` legacy binary, a decompression bomb,
too many sheets, an unreadable CSV encoding. The caller maps the exception to
the surface's own error code (``ERR_INVALID`` / ``ERR_QUOTA``); a parse that
returns zero sheets is not reachable — it is a refusal.

Untrusted input
---------------
The workbook is hostile input, so the zip container is measured **before**
``openpyxl`` opens it (``zipfile.ZipFile.infolist()``: entry count, summed
``file_size``, compression ratio). XML entity-expansion defence relies on
CPython's built-in Expat limits (``XML_BLAP_ACT_THRES`` / ``XML_AT_MAX_AMP``);
no separate ``defusedxml`` dependency is declared.

Formulas are read from a **second, ``data_only=False`` pass** (the Split 3 plan
on #15761). ``data_only=True`` yields the cached evaluated value, which is what
the brief needs, but it hides the formula itself — and on a financial model the
formula *is* the driver ("`=B2*(1+C2)` is the growth assumption"). Two
``read_only`` streaming passes cost one extra read of a bounded container and
buy both halves: evaluated numbers from pass A, per-sheet formula counts and the
formula strings from pass B. Pass B is skipped entirely for a workbook whose
container scan proves it holds no ``<f>`` element at all, so the formula-free
majority pays nothing.

A formula cell with no cached value (a workbook written by a library that skips
the calc chain) reads as empty under ``data_only=True``. That is counted and
reported in-band — a sheet that is entirely formula-only must never read as an
empty sheet.
"""
from __future__ import annotations

import contextlib
import csv
import io
import re
import zipfile
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any

# ── Bounds ────────────────────────────────────────────────────────────────────
#: Hard decoded-byte cap for one tabular payload. This is the SDK / stdio bound.
#: ⛔ The hosted HTTP MCP arm carries a *wire* cap it cannot exceed — see the
#: "TWO CAPS" note below — so this number is reachable from the SDK and from
#: stdio, and the hosted arm refuses earlier with its own named reason.
MAX_TABULAR_BYTES = 5_000_000

#: Sheets beyond this are REFUSED (not truncated): a workbook that silently
#: drops tabs produces a brief describing a file the caller did not send.
MAX_SHEETS = 25

#: Hard byte bound on the generated brief. Must stay well under
#: ``tortoise.quota.MAX_INGEST_TEXT_BYTES`` (100 KB UTF-8 bytes) because the
#: brief is what the extractor seam ingests — enforcing bytes rather than
#: characters guarantees non-ASCII (e.g. CJK) briefs never breach the 100 KB
#: downstream cap.
MAX_BRIEF_BYTES = 48_000
MAX_BRIEF_CHARS = MAX_BRIEF_BYTES

#: Summed uncompressed size of every zip entry, checked before ``openpyxl``
#: sees the workbook.
MAX_UNCOMPRESSED_BYTES = 50_000_000

#: Entry-count bound — a valid ``.xlsx`` has tens of parts; thousands is a bomb.
MAX_ZIP_ENTRIES = 2_000

#: Uncompressed-to-compressed ratio bound. A real workbook's XML compresses
#: roughly 10-30x; 200x is already pathological.
MAX_COMPRESSION_RATIO = 200

#: Rows scanned per sheet. Beyond this the sheet is still COUNTED (``rows`` is
#: exact) but cell content stops being inspected, so one pathological sheet
#: cannot consume the whole request's budget.
MAX_SCAN_ROWS_PER_SHEET = 20_000

#: Cells inspected per sheet (rows x cols bound, whichever binds first).
MAX_SCAN_CELLS_PER_SHEET = 200_000

#: Rows retained per sheet for the brief (headers + text rows + labelled rows).
MAX_RETAINED_ROWS = 120

#: Fraction of non-empty, non-numeric cells at which a sheet reads as prose.
TEXT_RATIO_QUALITATIVE = 0.5

TABULAR_EXTENSIONS = (".csv", ".tsv", ".xlsx", ".xls", ".xlsm", ".xlsb", ".ods")

#: Legacy/OpenDocument spreadsheet extensions read through calamine (#17486):
#: openpyxl handles only OOXML .xlsx, so these go through the Rust-backed
#: reader instead of being refused with a "save as .xlsx" dead end.
CALAMINE_EXTENSIONS = (".xls", ".xlsb", ".ods")

#: Extensions we RECOGNISE as tabular but do not parse, each with the reason.
#: Kept as a mapping (empty today) so a future unreadable variant has one home.
UNSUPPORTED_TABULAR_EXTENSIONS: dict[str, str] = {}

CLASSIFICATION_QUALITATIVE = "qualitative_or_assumptions"
CLASSIFICATION_NUMERIC = "numeric_model"

_XLSX_REQUIRED_PART = "xl/workbook.xml"
_OLE2_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"

#: ``<f>`` / ``<f …>`` in a worksheet's XML. NOT ``<formula1``, and a *string*
#: carrying ``<f`` is escaped by the writer, so this cannot over-count.
_FORMULA_ELEMENT = re.compile(rb"<f[ >]")

#: A worksheet part in the archive. Used only by the cheap pre-scan that
#: decides whether the ``data_only=False`` pass is worth running.
_SHEET_XML = re.compile(r"^xl/worksheets/[^/]+\.xml$")

#: Bound on the formula strings quoted per sheet — a driver list, not a dump.
MAX_FORMULA_SAMPLES = 8

#: Bound on the per-column numeric summary printed for a model sheet.
MAX_SUMMARY_COLUMNS = 12

#: Bound on the prose rows quoted from a NUMERIC sheet. The qualitative path
#: quotes every retained row; the numeric path quotes a handful of notes, which
#: is the whole distinction the two classifications exist to draw.
MAX_PROSE_ROWS = 40

#: A cell that reads as a labelled figure — assumption, driver, constraint, or
#: a headline conclusion. Matched case-insensitively as a SUBSTRING of the row's
#: first non-empty cell, so "Total revenue" / "ARR (base case)" both hit.
_SIGNAL_ROW_TOKENS = (
    "assumption", "assume", "driver", "constraint", "scenario", "forecast",
    "total", "subtotal", "sum", "runway", "arr", "mrr", "revenue", "burn",
    "margin", "headcount", "growth", "churn", "cac", "ltv", "pricing", "price",
    "cost", "budget", "target", "note", "conclusion", "takeaway", "risk",
)

_NUMERIC_STRIP = str.maketrans("", "", "$€£¥% ,()\u00a0")


class TabularIngestError(ValueError):
    """A named refusal from the tabular parser.

    ``code`` is the surface error token the caller should emit
    (``ERR_INVALID`` for a malformed/unsupported payload, ``ERR_QUOTA`` for a
    payload that is well-formed but over a bound). Subclasses ``ValueError`` so
    an SDK caller that already catches ``ValueError`` from ``ingest_knowledge``
    keeps working.
    """

    def __init__(self, message: str, *, code: str = "ERR_INVALID") -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class SheetStats:
    """Layer 1 for one sheet (or, for CSV/TSV, the single implicit table)."""

    name: str
    rows: int
    cols: int
    headers: tuple[str, ...]
    text_ratio: float
    formula_count: int
    classification: str
    #: Formula cells that had NO cached value, so pass A read them as empty.
    #: Non-zero is the honest explanation for a sparse-looking model sheet.
    uncached_formulas: int = 0
    #: True when ``rows`` / the column walk hit a scan bound, so the stats
    #: describe the scanned prefix rather than the whole sheet. Reported rather
    #: than hidden — a caller reading ``rows`` needs to know.
    truncated: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "rows": self.rows,
            "cols": self.cols,
            "headers": list(self.headers),
            "text_ratio": round(self.text_ratio, 3),
            "formula_count": self.formula_count,
            "uncached_formulas": self.uncached_formulas,
            "classification": self.classification,
            "truncated": self.truncated,
        }


@dataclass(frozen=True)
class TabularParseResult:
    """The two layers, ready to hand to ``_ingest_document_text``."""

    #: ``"csv"`` | ``"tsv"`` | ``"xlsx"`` | ``"xls"`` | ``"xlsm"`` | ``"xlsb"`` | ``"ods"``
    kind: str
    filename: str
    sheets: tuple[SheetStats, ...]
    total_rows: int
    classification: str
    formula_count: int
    #: True when the reader cannot expose formula cells (legacy/OpenDocument
    #: formats via calamine) — the brief/metadata must not claim "0 formulas".
    formulas_unmeasured: bool = False
    #: Layer 1: JSON-serialisable structure, for ``:Source.summary`` and the
    #: response's ``tabular_metadata``.
    schema_summary: dict[str, Any] = field(default_factory=dict)
    #: Layer 2: the bounded Markdown brief the extractor reads.
    brief_markdown: str = ""

    def as_metadata(self) -> dict[str, Any]:
        """The ``tabular_metadata`` block returned on the ingest receipt."""
        return {
            "kind": self.kind,
            "filename": self.filename,
            "sheets": [s.as_dict() for s in self.sheets],
            "sheet_count": len(self.sheets),
            "total_rows": self.total_rows,
            "formula_count": self.formula_count,
            "formulas_unmeasured": self.formulas_unmeasured,
            "classification": self.classification,
        }

    def summary_text(self) -> str:
        """The ``:Source.summary`` line: Layer 1 in one searchable string.

        This is what makes the source *findable* by structure ("the workbook
        with the Assumptions tab"), which is the whole point of registering it
        rather than only extracting claims from it.
        """
        if self.formulas_unmeasured:
            formula_phrase = "formula cells not read for this format"
        else:
            formula_phrase = (
                f"{self.formula_count} formula cell"
                f"{'s' if self.formula_count != 1 else ''}"
            )
        parts = [
            f"Spreadsheet source ({self.kind}) with {len(self.sheets)} "
            f"sheet{'s' if len(self.sheets) != 1 else ''}, "
            f"{self.total_rows} data rows, {formula_phrase}; "
            f"classified {self.classification}."
        ]
        for sheet in self.sheets:
            header_note = (
                f"; columns: {', '.join(sheet.headers[:12])}"
                if sheet.headers else ""
            )
            sheet_formulas = ("formulas not read" if self.formulas_unmeasured
                              else f"{sheet.formula_count} formulas")
            parts.append(
                f"[{sheet.name}] {sheet.rows}x{sheet.cols}, "
                f"{sheet.classification}, {sheet_formulas}"
                f"{header_note}"
            )
        return " ".join(parts)


# ── Entry point ──────────────────────────────────────────────────────────────


def tabular_extension(filename: str | None) -> str | None:
    """The lower-cased known tabular extension of ``filename``, or ``None``."""
    if not filename:
        return None
    name = filename.strip().rsplit("/", 1)[-1]
    _, dot, ext = name.rpartition(".")
    if not dot:
        return None
    lowered = "." + ext.lower()
    if lowered in TABULAR_EXTENSIONS:
        return lowered
    return None


def unsupported_tabular_reason(filename: str | None) -> str | None:
    """The named reason ``filename`` is tabular-but-unreadable, if it is."""
    if not filename:
        return None
    name = filename.strip().rsplit("/", 1)[-1]
    _, dot, ext = name.rpartition(".")
    if not dot:
        return None
    return UNSUPPORTED_TABULAR_EXTENSIONS.get("." + ext.lower())


def is_tabular_filename(filename: str | None) -> bool:
    return tabular_extension(filename) is not None


def parse_tabular_payload(raw_bytes: bytes, filename: str) -> TabularParseResult:
    """Parse one CSV/TSV/XLSX payload into its two layers.

    Raises :class:`TabularIngestError` (a ``ValueError``) with a named reason on
    every refusal — a corrupt/encrypted workbook, an unsupported extension, a
    decompression bomb, an over-bound payload, or a payload whose parse yields
    no readable table. It never returns an empty result silently.
    """
    if not isinstance(raw_bytes, (bytes, bytearray)) or not raw_bytes:
        raise TabularIngestError(
            "tabular payload is empty — nothing to parse (a zero-byte file is a "
            "refusal, never a silent empty source)")
    raw = bytes(raw_bytes)
    if len(raw) > MAX_TABULAR_BYTES:
        raise TabularIngestError(
            f"tabular payload is {len(raw):,} bytes, over the "
            f"{MAX_TABULAR_BYTES:,}-byte decoded cap; split the workbook by tab "
            "and ingest each part", code="ERR_QUOTA")

    name = (filename or "").strip()
    unsupported = unsupported_tabular_reason(name)
    if unsupported is not None:
        raise TabularIngestError(f"cannot ingest {name!r}: {unsupported}")
    ext = tabular_extension(name)
    if ext is None:
        raise TabularIngestError(
            f"cannot ingest {name or '<unnamed>'!r}: expected one of "
            f"{', '.join(TABULAR_EXTENSIONS)}"
        )

    if ext in (".xlsx", ".xlsm"):
        return _parse_xlsx(raw, name, kind=ext.lstrip("."))
    if ext in CALAMINE_EXTENSIONS:
        return _parse_calamine(raw, name, ext)
    return _parse_delimited(raw, name, ext)


# ── CSV / TSV ────────────────────────────────────────────────────────────────


def _decode_text(raw: bytes, filename: str) -> str:
    """UTF-8 (with BOM) first, then latin-1 for genuine text — refuse binary."""
    if b"\x00" in raw:
        raise TabularIngestError(
            f"cannot decode {filename!r} as text: payload contains NUL bytes "
            "(appears to be binary, not CSV/TSV)")
    sample = raw[:4096]
    control = sum(1 for b in sample if b < 0x20 and b not in (9, 10, 13))
    if sample and (control / len(sample)) > 0.10:
        raise TabularIngestError(
            f"cannot decode {filename!r} as UTF-8 or latin-1 text: payload "
            "contains excessive binary control bytes")
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        pass
    return raw.decode("latin-1")


def _sniff_delimiter(sample: str, ext: str) -> str:
    """Detect the delimiter, defaulting to the extension's own separator.

    ``csv.Sniffer`` raises on a one-column file (no delimiter to find), so the
    fallback is what makes a single-column CSV work instead of erroring.
    """
    default = "\t" if ext == ".tsv" else ","
    sample = sample[:65536]
    if not sample.strip():
        return default
    try:
        return csv.Sniffer().sniff(sample, delimiters=",;\t|").delimiter
    except csv.Error:
        return default


def _parse_delimited(raw: bytes, filename: str, ext: str) -> TabularParseResult:
    text = _decode_text(raw, filename)
    if not text.strip():
        raise TabularIngestError(
            f"{filename!r} contains no readable rows (empty or whitespace only)")
    delimiter = _sniff_delimiter(text, ext)
    reader = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter)
    try:
        sheet = _accumulate_rows(reader, name=_delimited_table_name(filename),
                                 formula_count=0)
    except csv.Error as exc:
        raise TabularIngestError(
            f"cannot parse {filename!r} as a delimited table with delimiter "
            f"{delimiter!r}: {exc}") from exc
    if sheet is None:
        raise TabularIngestError(
            f"{filename!r} contains no readable rows after parsing "
            f"(delimiter {delimiter!r})")
    stats, body, _empty = sheet
    if stats.rows == 0:
        raise TabularIngestError(
            f"{filename!r} contains a header row only (0 data rows) — nothing to ingest")
    brief = _build_brief(kind=ext.lstrip("."), filename=filename,
                         sheets=[(stats, body, [])])
    return TabularParseResult(
        kind=ext.lstrip("."),
        filename=filename,
        sheets=(stats,),
        total_rows=stats.rows,
        classification=stats.classification,
        formula_count=0,
        schema_summary=_schema_summary([stats]),
        brief_markdown=brief,
    )


def _delimited_table_name(filename: str) -> str:
    base = filename.strip().rsplit("/", 1)[-1]
    stem, _, _ext = base.rpartition(".")
    return stem or base


# ── XLSX ─────────────────────────────────────────────────────────────────────


def _refuse_if_encrypted_or_not_a_zip(raw: bytes, filename: str,
                                      *, kind: str = "xlsx") -> None:
    if raw.startswith(_OLE2_MAGIC):
        # An OOXML workbook saved with a password is wrapped in an OLE2
        # container, NOT a zip — this is the common password-protected shape.
        raise TabularIngestError(
            f"{filename!r} is password-protected (an OLE2 container, not a zip) "
            f"— remove the password and re-send the .{kind}")
    if not zipfile.is_zipfile(io.BytesIO(raw)):
        raise TabularIngestError(
            f"{filename!r} is not a readable .{kind} (no zip container — the "
            "file is corrupt, truncated, or not actually a workbook)")


def _measure_archive(zf: zipfile.ZipFile, filename: str, *,
                     required_part: str | None = _XLSX_REQUIRED_PART,
                     kind: str = "xlsx") -> list[zipfile.ZipInfo]:
    """Bound the container before openpyxl ever opens it."""
    infos = zf.infolist()
    if len(infos) > MAX_ZIP_ENTRIES:
        raise TabularIngestError(
            f"{filename!r} is not a plausible workbook: {len(infos):,} zip "
            f"entries exceeds the {MAX_ZIP_ENTRIES:,} bound", code="ERR_QUOTA")
    uncompressed = sum(i.file_size for i in infos)
    if uncompressed > MAX_UNCOMPRESSED_BYTES:
        raise TabularIngestError(
            f"{filename!r} expands to {uncompressed:,} bytes, over the "
            f"{MAX_UNCOMPRESSED_BYTES:,}-byte decompression bound",
            code="ERR_QUOTA")
    compressed = max(1, sum(i.compress_size for i in infos))
    ratio = uncompressed / compressed
    if ratio > MAX_COMPRESSION_RATIO:
        raise TabularIngestError(
            f"{filename!r} has a {ratio:.0f}x compression ratio, over the "
            f"{MAX_COMPRESSION_RATIO}x bound — refusing a possible "
            "decompression bomb", code="ERR_QUOTA")
    if required_part is not None and required_part not in zf.namelist():
        raise TabularIngestError(
            f"{filename!r} is a zip but not a .{kind} workbook (no "
            f"{required_part} part)")
    return infos


def _has_formula_elements(zf: zipfile.ZipFile,
                          infos: list[zipfile.ZipInfo]) -> bool:
    """Cheap pre-scan: does any worksheet part hold an ``<f>`` element?

    This is the gate on the second (``data_only=False``) pass rather than the
    count itself: a formula-free workbook — the majority — must not pay a
    second parse just to learn it holds zero formulas.
    """
    for info in infos:
        if not _SHEET_XML.match(info.filename):
            continue
        with zf.open(info) as handle:
            tail = b""
            while True:
                chunk = handle.read(1 << 20)
                if not chunk:
                    break
                # The one-byte tail means a `<f` split across a chunk boundary
                # is still seen; it cannot DOUBLE-count because the tail is
                # re-examined only as the prefix of the next window.
                window = tail + chunk
                if _FORMULA_ELEMENT.search(window):
                    return True
                tail = window[-1:]
    return False


def _formulas_by_sheet(
    raw: bytes, filename: str,
) -> dict[str, tuple[int, list[str], dict[int, list[int]]]]:
    """Pass B: per-sheet ``(formula count, sampled strings, formula COLUMNS by row)``.

    The third element records the tuple INDEX of every formula cell, not just a
    per-row count: pass A then asks whether *that* position came back empty,
    which is the only way the "no cached value" note can be true. Counting a
    row's filled cells instead under-reports to zero on any row that also holds
    a label and a figure — i.e. on essentially every real model row — and an
    in-band note that never fires is not a note.
    

    ``data_only=False`` hands back the formula source (``=B2*(1+C2)``) rather
    than the cached value, which is what a financial model's *drivers* are made
    of. ``read_only`` keeps the pass streaming, so this is one extra read of an
    already size-bounded container.
    """
    import openpyxl

    try:
        workbook = openpyxl.load_workbook(
            io.BytesIO(raw), read_only=True, data_only=False)
    except Exception as exc:  # openpyxl raises a zoo of types here
        raise TabularIngestError(
            f"{filename!r} could not be re-read for its formulas "
            f"({type(exc).__name__}: {exc})") from exc
    out: dict[str, tuple[int, list[str], dict[int, list[int]]]] = {}
    try:
        for title in workbook.sheetnames:
            worksheet = workbook[title]
            count = 0
            samples: list[str] = []
            per_row: dict[int, list[int]] = {}
            try:
                for row_index, row in enumerate(_iter_worksheet_rows(worksheet)):
                    for column, value in enumerate(row):
                        if isinstance(value, str) and value.startswith("="):
                            count += 1
                            per_row.setdefault(row_index, []).append(column)
                            if len(samples) < MAX_FORMULA_SAMPLES:
                                samples.append(value.strip()[:160])
            except Exception:  # a part that will not stream is not a red
                out[title] = (count, samples, per_row)
                continue
            out[title] = (count, samples, per_row)
    finally:
        # A close failure must not mask the pass's own verdict.
        with contextlib.suppress(Exception):
            workbook.close()
    return out


def _parse_xlsx(raw: bytes, filename: str, *, kind: str = "xlsx") -> TabularParseResult:
    _refuse_if_encrypted_or_not_a_zip(raw, filename, kind=kind)
    try:
        zf = zipfile.ZipFile(io.BytesIO(raw))
    except zipfile.BadZipFile as exc:
        raise TabularIngestError(
            f"{filename!r} is not a readable .{kind} zip container: {exc}") from exc
    with zf:
        infos = _measure_archive(zf, filename, kind=kind)
        carries_formulas = _has_formula_elements(zf, infos)

    try:
        import openpyxl
    except ImportError as exc:  # pragma: no cover - declared dependency
        raise TabularIngestError(
            "spreadsheet ingestion needs the `openpyxl` dependency, which is "
            "not installed in this environment") from exc

    # Pass B first so pass A's stats can carry the per-sheet formula count, and
    # so a workbook that cannot be re-read for formulas fails BEFORE any brief
    # claims a model it did not measure.
    formulas = _formulas_by_sheet(raw, filename) if carries_formulas else {}

    try:
        # `read_only=True` streams instead of materialising the workbook;
        # `data_only=True` yields the CACHED evaluated values rather than the
        # formula source, which is what makes a financial model's numbers
        # usable without this module ever evaluating a formula.
        workbook = openpyxl.load_workbook(
            io.BytesIO(raw), read_only=True, data_only=True)
    except Exception as exc:  # openpyxl raises a zoo of types here
        raise TabularIngestError(
            f"{filename!r} could not be opened as an .{kind} workbook "
            f"({type(exc).__name__}: {exc}) — it may be corrupt, truncated, or "
            "not really a workbook") from exc

    stats_list: list[SheetStats] = []
    bodies: list[list[str]] = []
    formula_notes: list[list[str]] = []
    try:
        titles = list(workbook.sheetnames)
        if not titles:
            raise TabularIngestError(
                f"{filename!r} contains no worksheets — nothing to ingest")
        if len(titles) > MAX_SHEETS:
            raise TabularIngestError(
                f"{filename!r} has {len(titles)} worksheets, over the "
                f"{MAX_SHEETS}-worksheet bound; split the workbook and ingest "
                "the tabs you need", code="ERR_QUOTA")

        for title in titles:
            count, samples, per_row = formulas.get(title, (0, [], {}))
            accumulated = _accumulate_rows(
                _iter_worksheet_rows(workbook[title]), name=title,
                formula_count=count, formula_columns=per_row)
            if accumulated is None:
                stats_list.append(SheetStats(
                    name=title, rows=0, cols=0, headers=(),
                    text_ratio=0.0, formula_count=count,
                    classification=CLASSIFICATION_QUALITATIVE))
                bodies.append([])
                formula_notes.append(samples)
                continue
            stats, body, uncached = accumulated
            if uncached:
                stats = SheetStats(
                    name=stats.name, rows=stats.rows, cols=stats.cols,
                    headers=stats.headers, text_ratio=stats.text_ratio,
                    formula_count=stats.formula_count,
                    classification=stats.classification,
                    uncached_formulas=uncached, truncated=stats.truncated)
            stats_list.append(stats)
            bodies.append(body)
            formula_notes.append(samples)
    finally:
        # A close failure must not mask the parse's own verdict.
        with contextlib.suppress(Exception):
            workbook.close()

    if not any(s.rows for s in stats_list):
        raise TabularIngestError(
            f"{filename!r} contains no data rows in any of its "
            f"{len(stats_list)} worksheet(s) — nothing to ingest")

    total_rows = sum(s.rows for s in stats_list)
    formula_total = sum(s.formula_count for s in stats_list)
    classification = (
        CLASSIFICATION_NUMERIC
        if any(s.classification == CLASSIFICATION_NUMERIC for s in stats_list)
        else CLASSIFICATION_QUALITATIVE
    )
    brief = _build_brief(
        kind=kind, filename=filename,
        sheets=list(zip(stats_list, bodies, formula_notes, strict=True)),
        formula_count=formula_total,
    )
    return TabularParseResult(
        kind=kind,
        filename=filename,
        sheets=tuple(stats_list),
        total_rows=total_rows,
        classification=classification,
        formula_count=formula_total,
        schema_summary=_schema_summary(stats_list),
        brief_markdown=brief,
    )


def _parse_calamine(raw: bytes, filename: str, ext: str) -> TabularParseResult:
    """Parse .xls/.xlsm/.xlsb/.ods through python-calamine (Rust-backed).

    The zip-shaped variants are measured BEFORE calamine opens them (the same
    zip-bomb/entry-count bounds the xlsx path applies); a legacy .xls is an
    OLE2 compound file and is bounded by the decoded-byte cap alone. Errors are
    mapped to the module's named refusals — never a silent empty workbook.
    """
    kind = ext.lstrip(".")
    # Trust `zipfile.is_zipfile`, not the extension or magic prefix: calamine
    # sniffs content, so an OOXML/ODS ZIP renamed `.xls` would otherwise reach
    # the Rust reader with no decompression bounds; and `is_zipfile` tolerates a
    # prepended stub that a startswith check would let bypass them.
    is_zip = zipfile.is_zipfile(io.BytesIO(raw))
    if kind in ("xlsb", "ods") and not is_zip:
        raise TabularIngestError(
            f"{filename!r} is not a readable .{kind} zip container")
    if is_zip:
        try:
            zf = zipfile.ZipFile(io.BytesIO(raw))
        except (zipfile.BadZipFile, OSError, ValueError) as exc:
            raise TabularIngestError(
                f"{filename!r} is not a readable .{kind} zip container: {exc}") from exc
        with zf:
            required = {"xlsb": "xl/workbook.bin",
                        "ods": "content.xml"}.get(kind)
            _measure_archive(zf, filename, required_part=required, kind=kind)

    try:
        from python_calamine import CalamineWorkbook
    except ImportError as exc:  # pragma: no cover - declared dependency
        raise TabularIngestError(
            "spreadsheet ingestion needs the `python-calamine` dependency, "
            "which is not installed in this environment") from exc

    try:
        workbook = CalamineWorkbook.from_filelike(io.BytesIO(raw))
        titles = list(workbook.sheet_names or [])
    except Exception as exc:
        lowered = f"{type(exc).__name__}: {exc}".lower()
        if "password" in lowered or "encrypt" in lowered:
            raise TabularIngestError(
                f"{filename!r} is password-protected — remove the password and "
                f"re-send the .{kind}") from exc
        raise TabularIngestError(
            f"{filename!r} could not be opened as a .{kind} workbook "
            f"({type(exc).__name__}: {exc}) — it may be corrupt, truncated, or "
            "not really a workbook") from exc

    if not titles:
        raise TabularIngestError(
            f"{filename!r} contains no worksheets — nothing to ingest")
    if len(titles) > MAX_SHEETS:
        raise TabularIngestError(
            f"{filename!r} has {len(titles)} worksheets, over the "
            f"{MAX_SHEETS}-worksheet bound; split the workbook and ingest the "
            "tabs you need", code="ERR_QUOTA")

    stats_list: list[SheetStats] = []
    bodies: list[list[str]] = []
    formula_notes: list[list[str]] = []
    for title in titles:
        try:
            sheet = workbook.get_sheet_by_name(title)
            rows = sheet.iter_rows()
        except Exception as exc:
            raise TabularIngestError(
                f"{filename!r} sheet {title!r} could not be read "
                f"({type(exc).__name__}: {exc})") from exc
        accumulated = _accumulate_rows(
            (tuple(row or ()) for row in rows), name=title, formula_count=0)
        if accumulated is None:
            stats_list.append(SheetStats(
                name=title, rows=0, cols=0, headers=(),
                text_ratio=0.0, formula_count=0,
                classification=CLASSIFICATION_QUALITATIVE))
            bodies.append([])
            formula_notes.append([])
            continue
        stats, body, _uncached = accumulated
        stats_list.append(stats)
        bodies.append(body)
        formula_notes.append([])

    if not any(s.rows for s in stats_list):
        raise TabularIngestError(
            f"{filename!r} contains no data rows in any of its "
            f"{len(stats_list)} worksheet(s) — nothing to ingest")
    total_rows = sum(s.rows for s in stats_list)
    classification = (
        CLASSIFICATION_NUMERIC
        if any(s.classification == CLASSIFICATION_NUMERIC for s in stats_list)
        else CLASSIFICATION_QUALITATIVE
    )
    brief = _build_brief(
        kind=kind, filename=filename,
        sheets=list(zip(stats_list, bodies, formula_notes, strict=True)),
        formula_count=0,
        formulas_unmeasured=True,
    )
    return TabularParseResult(
        kind=kind,
        filename=filename,
        sheets=tuple(stats_list),
        total_rows=total_rows,
        classification=classification,
        formula_count=0,
        formulas_unmeasured=True,
        schema_summary={**_schema_summary(stats_list),
                         "formulas_unmeasured": True},
        brief_markdown=brief,
    )


def _iter_worksheet_rows(worksheet: Any) -> Iterator[tuple[Any, ...]]:
    """Yield raw value tuples, tolerating openpyxl's ragged read-only rows."""
    for row in worksheet.iter_rows(values_only=True):
        yield row if isinstance(row, tuple) else tuple(row or ())


# ── Row accumulation (shared by both readers) ────────────────────────────────


def _coerce_cell(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


def _looks_numeric(cell: str) -> bool:
    if not cell:
        return False
    candidate = cell.translate(_NUMERIC_STRIP)
    if not candidate or candidate in {"-", "+", ".", "-.", "+."}:
        return False
    try:
        float(candidate)
    except ValueError:
        return False
    return True


#: Row/column keys that carry no prose: a period ("2026-01", "2026/Q1"),
#: a short code ("SKU-14", "Q1"), or a single character.
_LABEL_LIKE = re.compile(
    r"^(?:\d{4}(?:[-/]?\d{1,2}){0,3}|\d{4}[-/]?Q[1-4]|Q[1-4]"
    r"|[A-Za-z]{1,4}[-_]?\d{1,6}|[^A-Za-z0-9]{0,2})$"
)


def _is_label_like(cell: str) -> bool:
    """True for a period/code cell — a row key, not a sentence.

    This is what keeps a numeric sheet's brief from reproducing 600 rows of
    ``month: 2026-01; revenue: 1000``: those rows have no prose in them, they
    are a label plus figures, which is exactly the shape the two-layer design
    exists to keep OUT of the belief graph.
    """
    if len(cell) <= 2:
        return True
    return bool(_LABEL_LIKE.match(cell))


def _numeric_value(cell: str) -> float | None:
    if not _looks_numeric(cell):
        return None
    try:
        return float(cell.translate(_NUMERIC_STRIP))
    except ValueError:  # pragma: no cover - _looks_numeric already parsed it
        return None


def _accumulate_rows(
    reader: Iterator[Any], *, name: str, formula_count: int,
    formula_columns: dict[int, list[int]] | None = None,
) -> tuple[SheetStats, list[str], int] | None:
    """One streaming pass: stats, quoted rows, and the count of empty cells.

    Bounded on purpose. A 20,000-row export is held as counters plus at most
    ``MAX_RETAINED_ROWS`` retained rows, never as the full table, so peak memory
    is a function of the bounds rather than of the caller's file.

    ``formula_columns`` maps a yielded row index to the tuple POSITIONS the
    ``data_only=False`` pass found formulas at. The third return element is the
    count of those positions the values pass delivered as EMPTY — measured at
    the position the claim is about, in both directions: a sheet with fully
    cached formulas is never told it is missing values, and a formula-only
    workbook is never told it is empty.
    """
    headers: tuple[str, ...] = ()
    rows = 0
    cols = 0
    non_empty = 0
    empty = 0
    numeric = 0
    retained_signal: list[list[str]] = []
    retained_other: list[list[str]] = []
    omitted_signal = 0
    omitted_other = 0
    truncated = False
    cells_scanned = 0
    # Per-column (min, max, sum, count) for the first MAX_SUMMARY_COLUMNS
    # columns. This is the "numeric column min/max/sum where applicable" half
    # of Layer 1: it lets the brief state a column's range without carrying a
    # single row of it.
    column_stats: list[list[float]] = [[] for _ in range(MAX_SUMMARY_COLUMNS)]

    uncached = 0
    for row_index, raw_row in enumerate(reader):
        cells = [_coerce_cell(v) for v in raw_row]
        for column in (formula_columns or {}).get(row_index, ()):
            # A position the values pass did not even yield is missing too.
            if column >= len(cells) or not cells[column]:
                uncached += 1
        if not any(cells):
            empty += len(cells)
            continue
        if not headers:
            headers = tuple(cells)
            cols = len(cells)
            continue
        if rows >= MAX_SCAN_ROWS_PER_SHEET or cells_scanned >= MAX_SCAN_CELLS_PER_SHEET:
            truncated = True
            break
        rows += 1
        cols = max(cols, len(cells))
        for index, cell in enumerate(cells):
            if not cell:
                empty += 1
                continue
            non_empty += 1
            cells_scanned += 1
            if not _looks_numeric(cell):
                continue
            numeric += 1
            if index >= MAX_SUMMARY_COLUMNS:
                continue
            value = _numeric_value(cell)
            if value is None:
                continue
            bucket = column_stats[index]
            if not bucket:
                bucket.extend((value, value, value, 1.0))
            else:
                bucket[0] = min(bucket[0], value)
                bucket[1] = max(bucket[1], value)
                bucket[2] += value
                bucket[3] += 1
        label = next((c for c in cells if c), "").lower()
        is_signal = any(token in label for token in _SIGNAL_ROW_TOKENS)
        if is_signal:
            if len(retained_signal) < MAX_RETAINED_ROWS:
                retained_signal.append(cells)
            else:
                omitted_signal += 1
        else:
            if len(retained_other) < MAX_RETAINED_ROWS:
                retained_other.append(cells)
            else:
                # Only count dropped rows that carry prose (not pure numeric
                # period rows like "2026-01, 1000"), so the retention notice
                # reflects genuinely omitted content.
                if any(
                    cell and not _looks_numeric(cell) and not _is_label_like(cell)
                    for cell in cells
                ):
                    omitted_other += 1

    if not headers and not retained_signal and not retained_other:
        return None

    text_ratio = 0.0
    if non_empty:
        text_ratio = (non_empty - numeric) / non_empty
    data_rows = rows
    # Classify text-dominated sheets as qualitative/assumptions so an
    # Assumptions/Notes tab (>50 rows) is carried in full (up to the retention
    # and brief byte bounds) rather than clipped at MAX_PROSE_ROWS.
    classification = (
        CLASSIFICATION_QUALITATIVE
        if text_ratio >= TEXT_RATIO_QUALITATIVE
        else CLASSIFICATION_NUMERIC
    )
    stats = SheetStats(
        name=name,
        rows=data_rows,
        cols=cols,
        headers=headers,
        text_ratio=text_ratio,
        formula_count=formula_count,
        classification=classification,
        truncated=truncated,
    )
    body = _render_sheet_body(
        stats,
        retained_signal,
        retained_other,
        column_stats,
        omitted_signal=omitted_signal,
        omitted_other=omitted_other,
    )
    return stats, body, uncached


# ── Layer 2: the brief ───────────────────────────────────────────────────────


def _render_sheet_body(
    stats: SheetStats,
    retained_signal: list[list[str]],
    retained_other: list[list[str]],
    column_stats: list[list[float]] | None = None,
    *,
    omitted_signal: int = 0,
    omitted_other: int = 0,
) -> str:
    """The per-sheet body: every retained row for a qualitative/assumptions
    sheet, signal rows (preferentially retained across the full scan) plus note
    cells for a numeric model."""
    if not retained_signal and not retained_other:
        return ""
    header = stats.headers or ()
    lines: list[str] = []

    def quote(cells: list[str]) -> str:
        if header:
            pairs = [
                f"{header[i] if i < len(header) and header[i] else f'col{i + 1}'}: {cell}"
                for i, cell in enumerate(cells) if cell
            ]
        else:
            pairs = [f"col{i + 1}: {cell}" for i, cell in enumerate(cells) if cell]
        return "- " + "; ".join(pairs)

    if stats.classification == CLASSIFICATION_QUALITATIVE:
        for cells in (*retained_signal, *retained_other):
            lines.append(quote(cells))
        omitted_total = omitted_signal + omitted_other
        if omitted_total:
            lines.append(
                f"- ({omitted_total:,} further rows omitted at the "
                f"{MAX_RETAINED_ROWS}-row retention bound)")
        return "\n".join(lines)

    # Numeric model: keep signal rows retained anywhere in the scanned sheet
    # (so bottom Total/Runway/ARR rows survive), plus rows that carry PROSE.
    prose = [
        cells for cells in retained_other
        if any(
            cell and not _looks_numeric(cell) and not _is_label_like(cell)
            for cell in cells
        )
    ]
    if retained_signal:
        lines.append("Labelled assumptions, totals and drivers:")
        lines.extend(quote(c) for c in retained_signal)
        if omitted_signal:
            lines.append(
                f"- ({omitted_signal:,} further labelled rows omitted at the "
                f"{MAX_RETAINED_ROWS}-row retention bound)")
    if prose:
        lines.append("")
        lines.append("Text / note cells:")
        lines.extend(quote(c) for c in prose[:MAX_PROSE_ROWS])
        dropped_prose = max(0, len(prose) - MAX_PROSE_ROWS) + omitted_other
        if dropped_prose:
            lines.append(
                f"- ({dropped_prose:,} further text rows omitted "
                "at the brief's bound)")
    summary = _render_column_summary(header, column_stats)
    if summary:
        lines.append("")
        lines.append(summary)
    if stats.truncated:
        lines.append("")
        lines.append(
            f"(only the first {MAX_SCAN_ROWS_PER_SHEET:,} rows of this sheet "
            "were inspected)")
    return "\n".join(lines)


def _render_column_summary(
    header: tuple[str, ...], column_stats: list[list[float]] | None,
) -> str:
    """One line per numeric column: range and total, never the rows."""
    if not column_stats:
        return ""
    rows: list[str] = []
    for index, bucket in enumerate(column_stats):
        if len(bucket) < 4 or bucket[3] < 2:
            continue
        name = header[index] if index < len(header) and header[index] else f"col{index + 1}"
        rows.append(
            f"- {name}: min {bucket[0]:g}, max {bucket[1]:g}, sum {bucket[2]:g} "
            f"over {int(bucket[3])} numeric cells")
    if not rows:
        return ""
    return "Column totals:\n" + "\n".join(rows)


def _build_brief(
    *, kind: str, filename: str,
    sheets: list[tuple[SheetStats, str, list[str]]],
    formula_count: int = 0,
    formulas_unmeasured: bool = False,
) -> str:
    """Assemble the bounded Markdown brief — the ONLY thing the extractor sees.

    Structure per sheet: a heading carrying the Layer 1 facts (so a claim read
    off the brief can be attributed back to a tab), the formula drivers when
    the workbook has any, then the sheet body. The whole document is capped at
    ``MAX_BRIEF_CHARS``; on a cap hit the brief says so in-band rather than
    truncating silently mid-sentence.
    """
    out: list[str] = [
        f"# Spreadsheet brief — {filename}",
        "",
        f"Source format: {kind}. Sheets: {len(sheets)}. "
        + ("Formula cells: not read for this legacy/OpenDocument format "
           "(cached values only). " if formulas_unmeasured else
           f"Formula cells: {formula_count}. ")
        + "Raw numeric rows are summarised, not reproduced: the file itself "
        "remains the authoritative calculation artifact.",
        "",
    ]

    for stats, body, formula_samples in sheets:
        out.append(
            f"## Sheet: {stats.name} — {stats.rows} rows x {stats.cols} cols, "
            f"{stats.classification}, "
            + ("formulas not read" if formulas_unmeasured else
               f"{stats.formula_count} formulas"))
        if stats.headers:
            out.append("")
            out.append("Columns: " + " | ".join(stats.headers[:24]))
        if stats.uncached_formulas:
            out.append("")
            out.append(
                f"({stats.uncached_formulas} of this sheet's formula cells "
                "carry no cached value, so they read as empty here)")
        if formula_samples:
            out.append("")
            out.append("Formula drivers:")
            out.extend(f"- {sample}" for sample in formula_samples[:MAX_FORMULA_SAMPLES])
        if body:
            out.append("")
            out.append(body)
        out.append("")

    text = "\n".join(out).strip() + "\n"
    encoded = text.encode("utf-8")
    if len(encoded) > MAX_BRIEF_BYTES:
        notice = (
            f"\n\n(brief truncated at the {MAX_BRIEF_BYTES:,}-byte "
            "bound; the remaining sheets/rows are registered in the source's "
            "schema summary but were not distilled)\n"
        )
        budget = max(0, MAX_BRIEF_BYTES - len(notice.encode("utf-8")))
        cut = encoded[:budget].decode("utf-8", errors="ignore")
        # Cut on a line boundary so a quoted row is never half-stated.
        newline = cut.rfind("\n")
        if newline > len(cut) // 2:
            cut = cut[:newline]
        text = cut.rstrip() + notice
    return text


def _schema_summary(stats_list: list[SheetStats]) -> dict[str, Any]:
    """Layer 1 as JSON-serialisable data (the response's ``tabular_metadata``)."""
    return {
        "sheet_count": len(stats_list),
        "sheets": [s.as_dict() for s in stats_list],
    }
