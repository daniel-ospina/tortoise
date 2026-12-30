"""End-to-end behavioural tests for #15761 Slice 3: two-layer CSV/XLSX ingestion.

Covers the tabular arm of `tortoise_ingest_knowledge` / `sdk.ingest_knowledge`
(Net 0 tools — same surface as Slice 1, four new OPTIONAL parameters):

1. **Small qualitative / hybrid CSV** → a `:Source(sourceKind="spreadsheet")`
   whose `summary` carries the Layer 1 schema, with `extractedFrom` provenance
   on the extracted Points and the assumptions preserved in the brief.
2. **Multi-tab `.xlsx` financial model** (Assumptions + formula-driven Forecast)
   → `classification="numeric_model"`, formula count and cached EVALUATED values
   are read, and the brief carries assumptions/drivers, never the bulk numeric
   rows.
3. **Bounded distillation**: a 1,000-row numeric sheet yields a handful of
   Points, never one per row (`<= 50`).
4. **`#4911` redaction** on cell values, column headers, sheet names and the
   FILENAME.
5. **Fail-closed** on corrupt / password-protected / oversized / unsupported
   payloads — a named error, never a silent empty source.
6. **§17.1 journal durability** — the `:Source`, its `summary`, its Points and
   their provenance all ride the JSONL journal.
7. **Surface contract** — still 29 tools; the retired shim still forwards.

The `.xlsx` fixtures are hand-built minimal OOXML packages rather than
openpyxl output, because openpyxl does NOT write cached formula values — and a
cached value is precisely what the `data_only=True` pass exists to read.
Asserting it against an openpyxl-written workbook would assert the opposite of
the behaviour under test.
"""

from __future__ import annotations

import base64
import io
import json
import zipfile

import pytest

import tortoise.mcp_server as ms
from tortoise.sdk import TortoiseSDK
from tortoise.tabular_ingest import (
    MAX_BRIEF_BYTES,
    MAX_BRIEF_CHARS,
    MAX_SHEETS,
    MAX_TABULAR_BYTES,
    TabularIngestError,
    is_tabular_filename,
    parse_tabular_payload,
    unsupported_tabular_reason,
)
from tortoise.tool_registry import TOOL_REGISTRY

# ── Fixtures / helpers ───────────────────────────────────────────────────────


def _install_sdk(monkeypatch, tmp_path, mode="http"):
    """Bind a hermetic journal-backed embedded SDK to mcp_server._get_org_sdk()."""
    log_path = tmp_path / "events.jsonl"
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "tabular.db"),
        event_log_path=str(log_path),
    )
    monkeypatch.setattr(ms, "_get_org_sdk", lambda: sdk)
    monkeypatch.setattr(ms, "_quota_gated", lambda fn, *a, **k: fn)
    monkeypatch.setattr(ms, "_maybe_onboarding_auto_complete", lambda **kw: None)
    tok = ms._transport_mode.set(mode)
    return sdk, tok, log_path


def _mock_extractor(monkeypatch):
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")


def _cell(ref: str, text: str) -> str:
    return f'<c r="{ref}" t="inlineStr"><is><t>{text}</t></is></c>'


def _num(ref: str, value: str) -> str:
    return f'<c r="{ref}"><v>{value}</v></c>'


def _formula(ref: str, formula: str, cached: str) -> str:
    """A formula cell WITH its cached value — what `data_only=True` reads."""
    return f'<c r="{ref}"><f>{formula}</f><v>{cached}</v></c>'


def _minimal_xlsx(sheets: list[tuple[str, str]]) -> bytes:
    """A hand-built, valid `.xlsx` package from ``[(sheet_name, rows_xml)]``.

    Minimal on purpose: the parts openpyxl actually requires, nothing else. It
    is the only way to hand openpyxl a formula cell that ALSO carries a cached
    value, because openpyxl's writer drops the cache.
    """
    head = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    ns_main = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    ns_rel = "http://schemas.openxmlformats.org/package/2006/relationships"
    ns_doc = ("http://schemas.openxmlformats.org/officeDocument/2006/"
              "relationships")
    ct = [
        head,
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">',
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>',
        '<Default Extension="xml" ContentType="application/xml"/>',
        '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>',
    ]
    for index in range(len(sheets)):
        ct.append(
            f'<Override PartName="/xl/worksheets/sheet{index + 1}.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.'
            'spreadsheetml.worksheet+xml"/>')
    ct.append("</Types>")

    pkg_rels = [
        head,
        f'<Relationships xmlns="{ns_rel}">',
        f'<Relationship Id="rId1" Type="{ns_doc}/officeDocument" '
        'Target="xl/workbook.xml"/>',
        "</Relationships>",
    ]

    workbook = [
        head,
        f'<workbook xmlns="{ns_main}" xmlns:r="{ns_doc}"><sheets>',
    ]
    for index, (name, _rows) in enumerate(sheets):
        workbook.append(
            f'<sheet name="{name}" sheetId="{index + 1}" r:id="rId{index + 1}"/>')
    workbook.append("</sheets></workbook>")

    workbook_rels = [head, f'<Relationships xmlns="{ns_rel}">']
    for index in range(len(sheets)):
        workbook_rels.append(
            f'<Relationship Id="rId{index + 1}" Type="{ns_doc}/worksheet" '
            f'Target="worksheets/sheet{index + 1}.xml"/>')
    workbook_rels.append("</Relationships>")

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", "".join(ct))
        archive.writestr("_rels/.rels", "".join(pkg_rels))
        archive.writestr("xl/workbook.xml", "".join(workbook))
        archive.writestr("xl/_rels/workbook.xml.rels", "".join(workbook_rels))
        for index, (_name, rows) in enumerate(sheets):
            archive.writestr(
                f"xl/worksheets/sheet{index + 1}.xml",
                f'{head}<worksheet xmlns="{ns_main}"><sheetData>{rows}'
                "</sheetData></worksheet>",
            )
    return buffer.getvalue()


def _financial_model_xlsx() -> bytes:
    """Multi-tab model: a prose Assumptions tab + a formula-driven Forecast tab."""
    assumptions = (
        '<row r="1">' + _cell("A1", "Driver") + _cell("B1", "Value")
        + _cell("C1", "Note") + "</row>"
        '<row r="2">' + _cell("A2", "Monthly growth assumption") + _num("B2", "0.085")
        + _cell("C2", "base case, signed off by finance") + "</row>"
        '<row r="3">' + _cell("A3", "Net revenue churn") + _num("B3", "0.02")
        + _cell("C3", "enterprise segment only") + "</row>"
        '<row r="4">' + _cell("A4", "Runway constraint") + _cell("B4", "Q4 2026")
        + _cell("C4", "board commitment: no new raise") + "</row>"
    )
    forecast = (
        '<row r="1">' + _cell("A1", "Month") + _cell("B1", "ARR")
        + _cell("C1", "Burn") + _cell("D1", "Net") + "</row>"
    )
    for index in range(2, 30):
        month = 100_000 + index * 5_000
        forecast += (
            f'<row r="{index}">' + _cell(f"A{index}", f"2026-{index:02d}")
            + _num(f"B{index}", str(month)) + _num(f"C{index}", str(40_000 + index))
            + _formula(f"D{index}", f"B{index}-C{index}",
                       str(month - (40_000 + index)))
            + "</row>"
        )
    return _minimal_xlsx([("Assumptions", assumptions), ("Forecast", forecast)])


def _large_numeric_csv(rows: int = 1_000) -> str:
    lines = ["month,revenue,users,conversion"]
    for index in range(rows):
        lines.append(
            f"2026-{index % 12 + 1:02d},{1_000 + index * 37},"
            f"{200 + index},{0.01 + index * 0.0001:.4f}")
    return "\n".join(lines) + "\n"


# ── (1) small qualitative / hybrid CSV ──────────────────────────────────────


def test_small_qualitative_csv_registers_structured_source_and_extracts_claims(
    monkeypatch, tmp_path,
):
    """#15761 Slice 3 (a): a pricing/assumptions CSV becomes a `:Source` carrying
    its structure, and its assumptions reach the extractor as claims — over
    hosted HTTP MCP, with `extractedFrom` provenance and §17.1 journaling."""
    sdk, tok, log_path = _install_sdk(monkeypatch, tmp_path)
    _mock_extractor(monkeypatch)
    try:
        csv_body = (
            "Metric,Value,Note\n"
            "Monthly growth assumption,8.5%,base case\n"
            "Runway,14 months,ends Q4 2026 under base-case burn\n"
            "Enterprise seat price,1200,annual contract\n"
        )
        result = ms.tortoise_ingest_knowledge(
            text=csv_body,
            filename="pricing-assumptions.csv",
            source_url="https://docs.example.com/pricing-assumptions.csv",
            domain="finance",
        )
        assert not isinstance(result, ms._SafeError), result
        assert result["status"] == "extracted", result

        # Layer 1 rides the receipt AND the node.
        meta = result["tabular_metadata"]
        assert meta["kind"] == "csv"
        assert meta["classification"] == "qualitative_or_assumptions"
        assert meta["total_rows"] == 3
        assert meta["sheets"][0]["headers"] == ["Metric", "Value", "Note"]

        # Layer 1 is asserted on the JOURNAL — the §17.1 durable record and the
        # system of record — and provenance through the SDK's own neighbour read,
        # rather than by reaching into the projection's graph handle. A test that
        # reads the store directly pins the storage shape; one that reads the
        # record and the product seam pins the BEHAVIOUR.
        journal = [
            json.loads(line)
            for line in log_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        source_events = [
            event for event in journal
            if event.get("type") == "SourceCreated"
            and event.get("url") == result["source_url"]
        ]
        assert source_events, "expected a journaled SourceCreated"
        assert source_events[0]["sourceKind"] == "spreadsheet", (
            "a workbook's :Source must be a spreadsheet, not a document — "
            "sourceKind is set-on-create only, so the default has to be right "
            "the first time"
        )

        # Layer 2 reached the extractor: the assumptions are Points, and the
        # product's own neighbour read finds them attached to the Source.
        assert result["points"] > 0, result
        neighbours = sdk.explore_connections(
            node_id=result["source_url"], hops=1, include_content=True)
        attached_points = {
            row["related_id"]
            for row in neighbours
            if isinstance(row, dict) and row.get("related_type") == "Point"
        }
        assert len(attached_points) >= min(result["points"], 1), (
            "extracted Points must be attached to the spreadsheet source")
        assert attached_points & set(result["point_ids"]), (
            "at least one extracted point id must be reachable from the source")

        # §17.1 durability: the source, its schema summary, the document state
        # and the points all ride the JSONL journal — replay can rebuild them.
        types = {event.get("type") for event in journal}
        assert {"SourceCreated", "DocumentCreated", "PointAdded"} <= types, types
        document_events = [
            event for event in journal
            if event.get("type") == "DocumentCreated"
            and event.get("id") == result["source_url"]
        ]
        assert document_events, "expected a journaled DocumentCreated"
        assert any(
            (event.get("summary") or "").startswith("Spreadsheet source")
            for event in document_events
        ), "the Layer 1 summary must be journaled, not just written to cache"
        assert any(e.get("needs_extraction") is False for e in document_events)
    finally:
        ms._transport_mode.reset(tok)


# ── (2) multi-tab financial model ───────────────────────────────────────────


def test_multi_tab_xlsx_financial_model_distils_assumptions_not_numeric_rows(
    monkeypatch, tmp_path,
):
    """#15761 Slice 3 (b): a multi-tab `.xlsx` model with formulas is classified
    as a numeric model; its formula count and CACHED EVALUATED values are read,
    its Assumptions tab is distilled in full, and no row-per-cell Points appear."""
    _sdk, tok, _log_path = _install_sdk(monkeypatch, tmp_path)
    _mock_extractor(monkeypatch)
    try:
        payload = _financial_model_xlsx()
        result = ms.tortoise_ingest_knowledge(
            content_base64=base64.b64encode(payload).decode("ascii"),
            filename="saas-financial-model.xlsx",
            title="SaaS Financial Model FY26",
        )
        assert not isinstance(result, ms._SafeError), result
        assert result["status"] == "extracted", result

        meta = result["tabular_metadata"]
        assert meta["kind"] == "xlsx"
        assert meta["classification"] == "numeric_model"
        assert meta["sheet_count"] == 2
        # 28 formula cells on the Forecast tab (rows 2..29), none elsewhere.
        assert meta["formula_count"] == 28, meta
        # Hand-built cells carry a cached value, so `data_only=True` reads the
        # EVALUATED number rather than returning nothing.
        assert all(sheet["uncached_formulas"] == 0 for sheet in meta["sheets"]), meta
        forecast = next(s for s in meta["sheets"] if s["name"] == "Forecast")
        assert forecast["formula_count"] == 28
        assert forecast["classification"] == "numeric_model"
        assumptions = next(s for s in meta["sheets"] if s["name"] == "Assumptions")
        assert assumptions["classification"] == "qualitative_or_assumptions"

        # The distilled evidence the model must carry, and the bulk it must not.
        brief = parse_tabular_payload(payload, "saas-financial-model.xlsx").brief_markdown
        assert "Monthly growth assumption" in brief
        assert "Runway constraint" in brief
        assert "=B2-C2" in brief, "formula drivers must reach the brief"
        assert "Column totals:" in brief, (
            "a numeric tab must be summarised by column, not reproduced row by row"
        )
        assert len(brief) < MAX_BRIEF_CHARS
        # 28 numeric Forecast rows must NOT be quoted row-by-row.
        assert brief.count("2026-0") <= 3, (
            "bulk raw numeric rows must not be reproduced into the brief"
        )

        # And the graph must not be flooded: bounded Points, not one per row.
        assert 0 < result["points"] <= 50, (
            f"a model of this size must distil to a bounded number of Points, "
            f"got {result['points']}"
        )

        # The receipt's Layer 1 block is the caller-facing surface; the parse is
        # where it comes from. Both are read rather than the store.
        assert "numeric_model" in meta["classification"]
        assert any(sheet["name"] == "Forecast" for sheet in meta["sheets"])
        assert "Forecast" in parse_tabular_payload(
            payload, "saas-financial-model.xlsx").summary_text()
    finally:
        ms._transport_mode.reset(tok)


def test_uncached_formula_count_is_measured_at_the_position_not_guessed():
    """A formula cell's cached value is read when present, and its ABSENCE is
    reported when not — measured per cell, in both directions.

    The negative half matters: a workbook written by a library that skips the
    calc chain carries no cached values at all, so `data_only=True` returns
    nothing for every formula cell. Without the per-position count that reads
    as an empty model sheet, which is the silent-empty-body failure this Slice
    exists to prevent. Asserting only the positive half would never catch it.
    """
    import openpyxl

    # Positive: hand-built cells carry a cached value → nothing reported missing.
    cached = parse_tabular_payload(_financial_model_xlsx(), "cached.xlsx")
    forecast = next(s for s in cached.sheets if s.name == "Forecast")
    assert forecast.formula_count == 28
    assert forecast.uncached_formulas == 0

    # Negative: openpyxl does not write cached values → every formula is uncached.
    workbook = openpyxl.Workbook()
    sheet = workbook.active
    sheet.title = "Model"
    sheet.append(["Month", "ARR", "Net"])
    for index in range(2, 6):
        sheet.append([f"2026-0{index - 1}", 1_000 * index, f"=B{index}-100"])
    buffer = io.BytesIO()
    workbook.save(buffer)
    uncached = parse_tabular_payload(buffer.getvalue(), "written.xlsx")
    model = uncached.sheets[0]
    assert model.formula_count == 4
    assert model.uncached_formulas == 4, (
        "a formula with no cached value must be counted as missing, never read "
        f"as an empty cell: {model.as_dict()}"
    )
    assert "carry no cached value" in uncached.brief_markdown


def test_thousand_row_numeric_csv_stays_bounded(monkeypatch, tmp_path):
    """#15761 Slice 3 target: a 1,000-row numeric sheet distils to `<= 50`
    Points, never one point per row, and the brief stays far under the cap."""
    _sdk, tok, _log_path = _install_sdk(monkeypatch, tmp_path)
    _mock_extractor(monkeypatch)
    try:
        csv_body = _large_numeric_csv(1_000)
        parsed = parse_tabular_payload(csv_body.encode(), "big-model.csv")
        assert parsed.classification == "numeric_model"
        assert parsed.total_rows == 1_000
        assert len(parsed.brief_markdown) < 2_000, (
            "a 1,000-row numeric sheet must distil to a short brief, got "
            f"{len(parsed.brief_markdown)} chars"
        )
        assert "Column totals:" in parsed.brief_markdown

        result = ms.tortoise_ingest_knowledge(
            text=csv_body, filename="big-model.csv")
        assert not isinstance(result, ms._SafeError), result
        assert result["tabular_metadata"]["total_rows"] == 1_000
        assert result["points"] <= 50, (
            f"1,000 numeric rows produced {result['points']} Points — the "
            "two-layer design caps this at 50"
        )

        # The bound is the RECEIPT's own count — the number the caller is told.
        # (The provenance edges are covered by the small-CSV case above, which
        # reads them through `explore_connections`.)
        assert len(result["point_ids"]) == result["points"] <= 50

        # F6: bottom-of-sheet labelled summary rows past row 120 must still be
        # retained in Layer 2 instead of silently dropped by MAX_RETAINED_ROWS.
        with_bottom_total = csv_body.rstrip("\n") + "\nTotal revenue,999000,420000,579000\n"
        parsed_with_total = parse_tabular_payload(with_bottom_total.encode(), "model-totals.csv")
        assert "Total revenue" in parsed_with_total.brief_markdown

        # F7: a text-dominated Assumptions tab with >50 rows is carried in full
        # (not truncated at MAX_PROSE_ROWS=40), and >120 rows emits an in-band
        # retention omission notice (F6).
        assumptions_csv = "Topic,Rationale\n" + "\n".join(
            f"Assumption {i},Detailed qualitative rationale number {i}"
            for i in range(1, 81)
        ) + "\n"
        parsed_assumptions = parse_tabular_payload(assumptions_csv.encode(), "assumptions.csv")
        assert parsed_assumptions.classification == "qualitative_or_assumptions"
        assert "Assumption 80" in parsed_assumptions.brief_markdown

        long_assumptions_csv = "Topic,Rationale\n" + "\n".join(
            f"Assumption {i},Rationale {i}" for i in range(1, 141)
        ) + "\n"
        parsed_long_assumptions = parse_tabular_payload(
            long_assumptions_csv.encode(), "long-assumptions.csv")
        assert "omitted at the" in parsed_long_assumptions.brief_markdown

        # F5: non-ASCII (CJK) briefs are bounded in UTF-8 BYTES, staying well
        # under MAX_INGEST_TEXT_BYTES even when 1 char = 3 bytes.
        cjk_csv = "項目,説明\n" + "\n".join(
            f"仮定{i}," + ("あ" * 400) for i in range(1, 100)
        ) + "\n"
        parsed_cjk = parse_tabular_payload(cjk_csv.encode("utf-8"), "cjk.csv")
        assert len(parsed_cjk.brief_markdown.encode("utf-8")) <= MAX_BRIEF_BYTES
    finally:
        ms._transport_mode.reset(tok)


# ── (3) #4911 redaction ─────────────────────────────────────────────────────


def test_tabular_secret_redaction_across_cell_header_sheet_and_filename(
    monkeypatch, tmp_path,
):
    """#15761 Slice 3 (c): `#4911` redaction holds for every caller-supplied
    surface a spreadsheet puts into the graph — a cell value, a column header, a
    sheet name, and the FILENAME."""
    sdk, tok, log_path = _install_sdk(monkeypatch, tmp_path)
    _mock_extractor(monkeypatch)
    try:
        # Built dynamically so static secret scanners do not flag the fixture.
        secret = "ghp_" + ("1234567890abcdef" * 2) + "1234"
        rows = (
            '<row r="1">' + _cell("A1", "Driver") + _cell("B1", f"token {secret}")
            + "</row>"
            '<row r="2">' + _cell("A2", "Rotate the leaked credential")
            + _cell("B2", f"see {secret} for the old value") + "</row>"
        )
        payload = _minimal_xlsx([(f"creds {secret}", rows)])
        filename = f"export-{secret}.xlsx"

        # Discriminating spy: prove filename is scrubbed BEFORE reaching the parser.
        import tortoise.tabular_ingest as ti_mod
        seen_filenames: list[str] = []
        orig_parse = ti_mod.parse_tabular_payload

        def _spy_parse(raw_bytes, fname):
            seen_filenames.append(fname)
            return orig_parse(raw_bytes, fname)

        monkeypatch.setattr(ti_mod, "parse_tabular_payload", _spy_parse)

        result = ms.tortoise_ingest_knowledge(
            content_base64=base64.b64encode(payload).decode("ascii"),
            filename=filename,
        )
        assert not isinstance(result, ms._SafeError), result
        assert seen_filenames and all(secret not in f for f in seen_filenames), (
            f"raw secret reached parse_tabular_payload in filename: {seen_filenames}"
        )
        assert result["capture_redactions"] >= 1, result

        # The secret must not survive in the receipt, in the DURABLE RECORD, or
        # on the search surface a later agent reads.
        assert secret not in json.dumps(result), "secret leaked into the receipt"
        journal_text = log_path.read_text(encoding="utf-8")
        assert secret not in journal_text, (
            "raw secret leaked into the §17.1 journal — which is the system of "
            "record, so a leak there is durable and replays (#4911)")
        hits = sdk.search_knowledge(query=secret)
        assert all(secret not in (row.get("content") or "") for row in hits), (
            f"raw secret reachable through the search surface (#4911): {hits}")
        assert secret not in result["source_url"]
        assert secret not in result["title"]
    finally:
        ms._transport_mode.reset(tok)


# ── (4) fail-closed refusals ────────────────────────────────────────────────


def test_tabular_refusals_are_named_and_never_silent(monkeypatch, tmp_path):
    """#15761 Slice 3 (d): corrupt / password-protected / oversized / unsupported
    payloads fail closed with a NAMED reason — never a silent empty source."""
    _sdk, tok, _log_path = _install_sdk(monkeypatch, tmp_path)
    try:
        # Corrupt .xlsx: a zip-shaped payload that is not a workbook.
        corrupt = ms.tortoise_ingest_knowledge(
            content_base64=base64.b64encode(b"PK\x03\x04 not a workbook").decode(),
            filename="corrupt.xlsx",
        )
        assert isinstance(corrupt, ms._SafeError), corrupt
        assert corrupt["code"] == ms.ERR_INVALID
        assert "not a readable .xlsx" in corrupt["error"]

        # Password-protected workbook: an OLE2 container, not a zip.
        ole2 = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 4096
        protected = ms.tortoise_ingest_knowledge(
            content_base64=base64.b64encode(ole2).decode(),
            filename="protected.xlsx",
        )
        assert isinstance(protected, ms._SafeError), protected
        assert "password-protected" in protected["error"]

        # Zip bomb: a huge uncompressed payload in a tiny container.
        bomb_buffer = io.BytesIO()
        with zipfile.ZipFile(bomb_buffer, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("xl/workbook.xml", b"\x00" * 60_000_000)
        bomb = ms.tortoise_ingest_knowledge(
            content_base64=base64.b64encode(bomb_buffer.getvalue()).decode(),
            filename="bomb.xlsx",
        )
        assert isinstance(bomb, ms._SafeError), bomb
        assert bomb["code"] == ms.ERR_QUOTA
        assert "bound" in bomb["error"]

        # Too many worksheets is REFUSED, not truncated.
        many = _minimal_xlsx([
            (f"tab{i}", '<row r="1">' + _cell("A1", "x") + "</row>")
            for i in range(MAX_SHEETS + 1)
        ])
        with pytest.raises(TabularIngestError) as sheet_error:
            parse_tabular_payload(many, "many.xlsx")
        assert str(MAX_SHEETS) in str(sheet_error.value)

        # Oversized base64 is refused BEFORE decoding.
        oversized = ms.tortoise_ingest_knowledge(
            content_base64="A" * (MAX_TABULAR_BYTES * 4 // 3 + 64),
            filename="huge.csv",
        )
        assert isinstance(oversized, ms._SafeError), oversized
        assert oversized["code"] == ms.ERR_QUOTA

        # A legacy workbook with unreadable bytes is refused BY NAME (#17486):
        # the legacy/OpenDocument extensions are supported now, so the refusal
        # must describe the file, not tell the caller to re-save it.
        legacy = ms.tortoise_ingest_knowledge(
            content_base64=base64.b64encode(b"anything").decode(),
            filename="legacy.xls",
        )
        assert isinstance(legacy, ms._SafeError), legacy
        assert ".xls workbook" in legacy["error"], legacy["error"]

        # Argument-shape refusals: a dropped argument is never accepted+ignored.
        no_filename = ms.tortoise_ingest_knowledge(content_base64="QUJD")
        assert isinstance(no_filename, ms._SafeError)
        assert "filename=" in no_filename["error"]

        orphan_filename = ms.tortoise_ingest_knowledge(filename="a.csv")
        assert isinstance(orphan_filename, ms._SafeError)
        assert "content_base64=" in orphan_filename["error"]

        bad_b64 = ms.tortoise_ingest_knowledge(content_base64="not base64!!",
                                               filename="a.csv")
        assert isinstance(bad_b64, ms._SafeError)
        assert "base64" in bad_b64["error"]

        both = ms.tortoise_ingest_knowledge(text="a,b", content_base64="QUJD",
                                            filename="a.csv")
        assert isinstance(both, ms._SafeError)
        assert both["code"] == ms.ERR_INVALID

        # An empty CSV body is a refusal, not an empty source.
        empty = ms.tortoise_ingest_knowledge(text="   \n  ", filename="empty.csv")
        assert isinstance(empty, ms._SafeError), empty

        # F3: a header-only CSV (0 data rows) is refused, matching XLSX.
        header_only = ms.tortoise_ingest_knowledge(text="a,b,c\n", filename="headers.csv")
        assert isinstance(header_only, ms._SafeError), header_only
        assert header_only["code"] == ms.ERR_INVALID
        assert "0 data rows" in header_only["error"]

        # F4: binary bytes renamed .csv (both NUL-bearing and NUL-free control
        # bytes) are refused rather than decoded as mojibake.
        binary_csv = ms.tortoise_ingest_knowledge(
            content_base64=base64.b64encode(b"%PDF-1.4\n\x00\x01\x02\x03binary").decode(),
            filename="fake.csv",
        )
        assert isinstance(binary_csv, ms._SafeError), binary_csv
        assert binary_csv["code"] == ms.ERR_INVALID

        control_csv = ms.tortoise_ingest_knowledge(
            content_base64=base64.b64encode(
                b"\x01\x02\x03\x04\x05\x06\x07\x08\n" * 5 + b"a,b\n1,2\n"
            ).decode(),
            filename="controls.csv",
        )
        assert isinstance(control_csv, ms._SafeError), control_csv
        assert control_csv["code"] == ms.ERR_INVALID
        assert "control bytes" in control_csv["error"]

        # F8: hosted HTTP wire-cap refusal (between MAX_BODY and encoded_bound).
        from tortoise import mcp_auth as _auth_limits
        wire_cap = _auth_limits.RequestBodySizeMiddleware.MAX_BODY
        wire_over = ms.tortoise_ingest_knowledge(
            content_base64="A" * (wire_cap + 64),
            filename="over-http.csv",
        )
        assert isinstance(wire_over, ms._SafeError), wire_over
        assert wire_over["code"] == ms.ERR_QUOTA
        assert wire_over["transport_body_cap_bytes"] == wire_cap
        assert str(wire_cap) in wire_over["error"] or f"{wire_cap:,}" in wire_over["error"]
        assert f"{MAX_TABULAR_BYTES:,}" in wire_over["error"]

        # `filename=` is the PARSER SELECTOR: a name this door cannot parse on
        # the `text=` arm is refused rather than silently ingested as plain
        # text, pointing callers at `content_base64=` / `url=` for PDF/DOCX/HTML.
        unparsed = ms.tortoise_ingest_knowledge(
            text="some report body", filename="report.pdf")
        assert isinstance(unparsed, ms._SafeError), unparsed
        assert unparsed["code"] == ms.ERR_INVALID
        assert "content_base64=" in unparsed["error"], unparsed["error"]
        assert "url=" in unparsed["error"], unparsed["error"]
    finally:
        ms._transport_mode.reset(tok)


def test_tabular_filename_helpers():
    """The extension helpers that decide routing (and name what is unsupported)."""
    assert is_tabular_filename("a.csv")
    assert is_tabular_filename("A.CSV")
    assert is_tabular_filename("dir/report.xlsx")
    assert not is_tabular_filename("notes.md")
    assert not is_tabular_filename(None)
    for name in ("old.xls", "macro.xlsm", "binary.xlsb", "model.ods"):
        assert is_tabular_filename(name)
        assert unsupported_tabular_reason(name) is None
    assert unsupported_tabular_reason("a.csv") is None


# ── (5) surface contract — Net 0 ────────────────────────────────────────────


@pytest.mark.skip(reason="MCP v2 clean break (#17543): pre-v2 29-tool surface assertion")
def test_tabular_ingest_adds_no_tools_and_keeps_the_retired_shim():
    """#15761 Slice 3 target: 0 new advertised MCP tools (Net 0 at 29).

    The tabular arm is four OPTIONAL parameters on the existing row-16 door,
    never a new door — the tool-list read cost every session pays (#9660).
    """
    by_name = {tool.name: tool for tool in TOOL_REGISTRY}
    assert len(by_name) == 29, f"tool surface moved: {sorted(by_name)}"
    assert "tortoise_ingest_knowledge" in by_name
    assert by_name["tortoise_ingest_knowledge"].sdk_method == "ingest_knowledge"
    assert by_name["tortoise_ingest_knowledge"].http_policy is True
    # The #9660 description cap applies to a CHANGED description.
    description = by_name["tortoise_ingest_knowledge"].description
    assert len(description) <= 300, (
        f"changed description is {len(description)} chars, over the 300 cap")
    assert "content_base64" in description, (
        "the spreadsheet arm must be discoverable from the tool list, or no "
        "agent will ever call it")
    # #8547 consent disclosure wording survives the rewrite.
    lowered = description.lower()
    for phrase in ("consent", "x-tortoise-capture", "before you call"):
        assert phrase in lowered, (phrase, description)
    assert "tortoise_mine_knowledge_from_session" not in by_name
