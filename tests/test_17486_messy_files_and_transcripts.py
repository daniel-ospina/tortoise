"""#17486 — messy files, transcripts, scanned PDFs and legacy spreadsheets.

Coarse-grained behavioural coverage for the five promises of the issue:

1. `.vtt`/`.srt` transcripts ingest end-to-end with cue timestamps and speaker
   turns preserved on the filed text, a `meeting_transcript` Source, extraction
   provenance, #4911 secret scrubbing, and content-hash idempotency.
2. A scanned PDF takes the bounded OCR path when the optional `ocr` extra is
   installed; without it (or past the page bound / with unusable output) it
   refuses BY NAME and files nothing.
3. `.xls`/`.xlsm`/`.xlsb`/`.ods` spreadsheets ingest through the two-layer
   tabular route instead of a "save as .xlsx" dead end.
4. `POST /v1/graphs/{graph_id}/documents` is the Dashboard's upload door: it
   runs the same SDK ingestion, writes to the named tenant graph, returns the
   receipt, and maps a parser refusal to a named 422/413 without filing.
5. Real OCR is exercised when the `ocr` extra is present (skipped on the base
   CI install, which ships no ONNX runtime).
"""
from __future__ import annotations

import base64
import importlib.util
import io
import json
import os
import sys
import tempfile
import time
import zipfile
from pathlib import Path

import pytest

import tortoise.doc_parser as doc_parser
import tortoise.hosted_api as ha
import tortoise.mcp_server as ms
from tortoise.sdk import TortoiseSDK
from tortoise.tabular_ingest import parse_tabular_payload

REPO_ROOT = Path(__file__).resolve().parent.parent
FIXTURES = REPO_ROOT / "tests" / "fixtures" / "messy"


def _load_corpus_tool():
    spec = importlib.util.spec_from_file_location(
        "_doc_corpus_17486", REPO_ROOT / "tools" / "measure_doc_corpus.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


mdc = _load_corpus_tool()

VTT = b"""WEBVTT

1
00:00:01.000 --> 00:00:04.000
<v Alice>Welcome to the Q3 review. Budget is 1,200,000.</v>

2
00:00:04.500 --> 00:00:08.000
<v Bob>Thanks Alice. We are hiring two engineers.</v>
"""

SRT = b"""1
00:00:01,000 --> 00:00:04,000
Alice: Welcome to the Q3 review.
Budget is 1,200,000.

2
00:00:04,500 --> 00:00:08,000
Bob: Thanks Alice. We plan to hire three designers.
"""


def _b64(payload: bytes) -> str:
    return base64.b64encode(payload).decode("ascii")


def _install_sdk(monkeypatch, tmp_path, mode="http"):
    log_path = tmp_path / "events.jsonl"
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "messy.db"),
        event_log_path=str(log_path),
    )
    monkeypatch.setattr(ms, "_get_org_sdk", lambda: sdk)
    monkeypatch.setattr(ms, "_quota_gated", lambda fn, *a, **k: fn)
    monkeypatch.setattr(ms, "_maybe_onboarding_auto_complete", lambda **kw: None)
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    tok = ms._transport_mode.set(mode)
    return sdk, tok, log_path


# ── 1. transcripts ─────────────────────────────────────────────────────────


def test_transcripts_preserve_timing_and_speakers_with_scrubbing_and_idempotency(
    monkeypatch, tmp_path,
):
    sdk, tok, log_path = _install_sdk(monkeypatch, tmp_path)
    secret = "ghp_" + ("1234567890abcdef" * 2) + "1234"
    try:
        cases = (
            ("meeting.vtt", VTT, "vtt"),
            ("meeting.srt", SRT, "srt"),
        )
        ingested = {}
        for filename, payload, fmt in cases:
            with_secret = payload.replace(
                b"two engineers" if fmt == "vtt" else b"three designers",
                f"(token {secret})".encode())
            res = ms.tortoise_ingest_knowledge(
                content_base64=_b64(with_secret), filename=filename,
                title="Q3 Review", source_kind="meeting_transcript",
                date="2026-09-15")
            assert not isinstance(res, ms._SafeError), res
            assert res["status"] == "extracted", res
            assert res["points"] > 0, res
            assert res["document"]["format"] == fmt, res["document"]
            assert any(w.startswith("cues:") for w in res["document"]["warnings"])
            assert any(w.startswith("speaker_turns:") for w in res["document"]["warnings"])
            assert res["capture_redactions"] >= 1, res
            assert secret not in json.dumps(res), "secret leaked into receipt"
            assert secret not in log_path.read_text(encoding="utf-8"), (
                "raw secret leaked into the durable journal (#4911)")
            ingested[filename] = with_secret

        # The filed Source carries meeting provenance + point links, and the
        # parser's own text preserves both speaker turns and timing windows.
        parsed = doc_parser.parse_document_bytes(SRT, filename="meeting.srt")
        assert "Alice: Welcome to the Q3 review." in parsed.text
        assert "00:00:04.500 --> 00:00:08.000" in parsed.text
        assert "Bob: Thanks Alice." in parsed.text

        rows = sdk._get_proj().g.ro_query(
            "MATCH (p:Point)-[:extractedFrom]->(s:Source) "
            "WHERE s.sourceKind = 'meeting_transcript' RETURN count(p)"
        ).result_set
        assert rows and int(rows[0][0] or 0) > 0, rows

        # Re-ingesting identical bytes is content-hash idempotent.
        again = ms.tortoise_ingest_knowledge(
            content_base64=_b64(ingested["meeting.vtt"]), filename="meeting.vtt",
            title="Q3 Review", source_kind="meeting_transcript")
        assert not isinstance(again, ms._SafeError), again
        assert again["status"] == "skipped_already_processed", again
        assert again["points"] == 0
    finally:
        ms._transport_mode.reset(tok)


# ── 2. scanned PDF OCR ─────────────────────────────────────────────────────


def test_scanned_pdf_ocr_is_bounded_and_refuses_by_name(monkeypatch):
    scanned = mdc.make_scanned_pdf()

    # No optional OCR extra: the existing named refusal survives and files nothing.
    def _unavailable(_data, _pages):
        raise doc_parser._OcrUnavailable("No module named 'rapidocr'")

    monkeypatch.setattr(doc_parser, "_ocr_pdf_text", _unavailable)
    with pytest.raises(doc_parser.DocumentParseError) as exc:
        doc_parser.parse_document_bytes(scanned, filename="scan.pdf")
    assert exc.value.reason == doc_parser.REASON_SCANNED_PDF

    # Over the page bound: refuse BEFORE doing any OCR work.
    called = []
    monkeypatch.setattr(doc_parser, "_ocr_pdf_text",
                        lambda data, pages: called.append(pages) or "unused")
    with pytest.raises(doc_parser.DocumentParseError) as bound:
        doc_parser._pdf_ocr_text(scanned, doc_parser.MAX_OCR_PAGES + 1)
    assert bound.value.reason == doc_parser.REASON_OCR_LIMIT
    assert called == [], "OCR ran despite the page bound"

    # OCR that returns unusable noise is still a named refusal, not an empty source.
    monkeypatch.setattr(doc_parser, "_ocr_pdf_text", lambda data, pages: "_")
    with pytest.raises(doc_parser.DocumentParseError) as noise:
        doc_parser.parse_document_bytes(scanned, filename="scan.pdf")
    assert noise.value.reason == doc_parser.REASON_SCANNED_PDF

    # OCR failure is its own named reason, never an uncaught 500.
    def _boom(_data, _pages):
        raise RuntimeError("model crashed")

    monkeypatch.setattr(doc_parser, "_ocr_pdf_text", _boom)
    with pytest.raises(doc_parser.DocumentParseError) as failed:
        doc_parser.parse_document_bytes(scanned, filename="scan.pdf")
    assert failed.value.reason == doc_parser.REASON_OCR_FAILED


def test_corrupt_transcript_bytes_are_a_named_refusal_not_a_codec_error():
    with pytest.raises(doc_parser.DocumentParseError) as corrupt:
        doc_parser.parse_document_bytes(
            b"WEBVTT\n\n1\n00:00:01.000 --> 00:00:02.000\n\xff\n",
            filename="bad.vtt")
    assert corrupt.value.reason == doc_parser.REASON_CORRUPT


def test_calamine_zip_bounds_reject_prefixed_and_renamed_bomb_containers():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("content.xml", b"x" * 60_000_000)
    prefixed = b"STUB" + buf.getvalue()
    for name in ("bomb.ods", "bomb.xls"):
        with pytest.raises(Exception) as bomb:
            parse_tabular_payload(prefixed, name)
        assert "decompression bound" in str(bomb.value)


def test_scanned_pdf_ocr_ingests_as_a_source_with_provenance(monkeypatch, tmp_path):
    sdk, tok, _log = _install_sdk(monkeypatch, tmp_path)
    monkeypatch.setattr(
        doc_parser, "_ocr_pdf_text",
        lambda data, pages: "Invoice total is 4,200 USD from Acme Corp.")
    try:
        res = ms.tortoise_ingest_knowledge(
            content_base64=_b64(mdc.make_scanned_pdf()), filename="invoice-scan.pdf",
            title="Scanned invoice", date="2026-09-20")
        assert not isinstance(res, ms._SafeError), res
        assert res["status"] == "extracted", res
        assert res["points"] > 0, res
        assert res["document"]["format"] == "pdf"
        assert "ocr_pages:1" in res["document"]["warnings"]
        rows = sdk._get_proj().g.ro_query(
            "MATCH (p:Point)-[:extractedFrom]->(s:Source) "
            "WHERE s.url = $url RETURN count(p)",
            params={"url": res["source_url"]}).result_set
        assert rows and int(rows[0][0] or 0) > 0, rows
    finally:
        ms._transport_mode.reset(tok)


def test_real_rapidocr_reads_a_scanned_pdf_when_the_extra_is_installed():
    pytest.importorskip("rapidocr")
    pytest.importorskip("pypdfium2")
    Image = pytest.importorskip("PIL.Image")
    ImageDraw = pytest.importorskip("PIL.ImageDraw")
    ImageFont = pytest.importorskip("PIL.ImageFont")

    img = Image.new("RGB", (1200, 300), "white")
    draw = ImageDraw.Draw(img)
    try:
        font = ImageFont.truetype(
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 48)
    except Exception:
        font = None
    draw.text((40, 100), "Invoice total 4200 USD Acme Corp", fill="black", font=font)
    buf = io.BytesIO()
    img.save(buf, format="PDF")
    parsed = doc_parser.parse_document_bytes(buf.getvalue(), filename="scan.pdf")
    assert parsed.format == "pdf"
    assert "ocr_pages:1" in parsed.warnings
    assert "4200" in parsed.text or "Invoice" in parsed.text


# ── 3. legacy / OpenDocument spreadsheets ──────────────────────────────────


def test_legacy_and_opendocument_spreadsheets_ingest_end_to_end(monkeypatch, tmp_path):
    sdk, tok, _log_path = _install_sdk(monkeypatch, tmp_path)
    try:
        # Build a macro-enabled workbook in memory from a minimal xlsx zip.
        import openpyxl
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Macro"
        ws.append(["Driver", "Value"])
        ws.append(["Assumption: churn", 0.05])
        ws.append(["Total ARR", 1000000])
        ws["C2"] = "=1+1"
        raw = io.BytesIO()
        wb.save(raw)
        xlsm = io.BytesIO()
        with zipfile.ZipFile(io.BytesIO(raw.getvalue())) as zin, \
                zipfile.ZipFile(xlsm, "w", zipfile.ZIP_DEFLATED) as zout:
            for item in zin.infolist():
                data = zin.read(item.filename)
                if item.filename == "[Content_Types].xml":
                    data = data.replace(
                        b"application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml",
                        b"application/vnd.ms-excel.sheet.macroEnabled.main+xml")
                zout.writestr(item, data)

        cases = {
            "assumptions.xls": (FIXTURES / "assumptions.xls").read_bytes(),
            "macro.xlsm": xlsm.getvalue(),
            "binary.xlsb": (FIXTURES / "binary.xlsb").read_bytes(),
            "model.ods": (FIXTURES / "model.ods").read_bytes(),
        }
        for filename, payload in cases.items():
            res = ms.tortoise_ingest_knowledge(
                content_base64=_b64(payload), filename=filename)
            assert not isinstance(res, ms._SafeError), (filename, res)
            assert res["status"] == "extracted", (filename, res)
            assert res["points"] > 0, (filename, res)
            assert res["tabular_metadata"]["kind"] == filename.rsplit(".", 1)[-1]
            if filename in ("assumptions.xls", "binary.xlsb", "model.ods"):
                assert res["tabular_metadata"]["formulas_unmeasured"] is True
            else:
                assert res["tabular_metadata"]["formulas_unmeasured"] is False
            if filename == "macro.xlsm":
                assert res["tabular_metadata"]["formula_count"] >= 1
            # The brief keeps business assumptions, not raw numeric rows.
            if filename == "assumptions.xls":
                parsed_xls = parse_tabular_payload(payload, filename)
                assert "Assumption: net revenue growth" in parsed_xls.brief_markdown
                assert "formula cells not read" in parsed_xls.summary_text()
            if filename == "model.ods":
                brief = parse_tabular_payload(payload, filename).brief_markdown
                assert "Total annual recurring revenue" in brief

        rows = sdk._get_proj().g.ro_query(
            "MATCH (s:Source) WHERE s.sourceKind = 'spreadsheet' RETURN count(s)"
        ).result_set
        assert rows and int(rows[0][0] or 0) == len(cases), rows

        # Re-sending the same workbook is content-hash idempotent.
        again = ms.tortoise_ingest_knowledge(
            content_base64=_b64(cases["assumptions.xls"]), filename="assumptions.xls")
        assert not isinstance(again, ms._SafeError), again
        assert again["status"] == "skipped_already_processed", again
    finally:
        ms._transport_mode.reset(tok)


# ── 4. REST document upload door ───────────────────────────────────────────


TEAM = "team-17486"
GRAPH_ID = "g_17486custom001"
_ORG = {
    "id": TEAM, "name": "Messy Org", "tier": "free",
    "max_users": 5, "max_graphs": 5, "graph_size_cap": 500000,
    "max_points": 100000, "max_sessions": None, "ops_allowance": None,
    "graph_name": f"org_{TEAM}",
}


def _graph_row(org_id: str, gid: str, kind: str, namespace: str) -> dict:
    return {"id": gid, "org_id": org_id, "name": f"{gid}-name", "kind": kind,
            "namespace": namespace, "status": "active", "recording": None}


def _credential(**over) -> dict:
    ctx = {"org_id": TEAM, "key_id": "k-17486", "scopes": [],
           "legacy_full_access": True, "delegation_depth": None,
           "tier": "free", "max_points": 100000, "max_sessions": None,
           "graph_id": None}
    return {**ctx, **over}


@pytest.fixture
def rest_client(monkeypatch):
    from fastapi.testclient import TestClient

    from tests._http_fixtures import patched_tortoise_sdk, quiesce_testclient_background_work
    from tests.fake_control_plane import FakeControlPlane
    from tests.test_export_delete import _close_seed_sdks, _enable_supabase

    monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    quiesce_testclient_background_work(monkeypatch)
    fake = FakeControlPlane({"organizations": [], "api_keys": [],
                             "org_memberships": [], "invitations": [],
                             "graphs": []})
    _enable_supabase(monkeypatch, fake)
    fake.seed("organizations", [dict(_ORG)])
    fake.seed("graphs", [_graph_row(TEAM, GRAPH_ID, "custom",
                                    f"org_{TEAM}_{GRAPH_ID}")])
    monkeypatch.setattr(ha, "_abuse_record_points", _noop_async)
    monkeypatch.setattr(ha, "_async_record_write_op", _noop_async)
    monkeypatch.setattr(ha, "_async_audit", _noop_async)
    with tempfile.TemporaryDirectory() as tmpdir, \
            patched_tortoise_sdk(os.path.join(tmpdir, "upload.db")):
        try:
            with TestClient(ha.app) as tc:
                ha.app.dependency_overrides[ha.get_current_org] = lambda: _credential()
                yield tc
        finally:
            ha.app.dependency_overrides.clear()
            _close_seed_sdks()


async def _noop_async(*_args, **_kwargs):
    return None


def test_rest_upload_door_files_the_document_and_returns_named_refusals(rest_client):
    tc = rest_client
    res = tc.post(
        f"/v1/graphs/{GRAPH_ID}/documents",
        json={
            "filename": "meeting.vtt",
            "content_base64": _b64(VTT),
            "title": "Customer Q3 review",
            "source_kind": "meeting_transcript",
            "source_date": "2026-09-15",
        },
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["target_graph_id"] == GRAPH_ID
    assert body["target_namespace"] == f"org_{TEAM}_{GRAPH_ID}"
    assert body["status"] == "extracted", body
    assert body["points"] > 0, body
    assert body["point_ids"], body
    assert body["document"]["format"] == "vtt", body["document"]
    assert body["title"] == "Customer Q3 review"

    # The companion list route surfaces the uploaded document `:Source` with
    # its metadata and claim count (GET /v1/sources deliberately excludes the
    # documentKind partition, D10).
    docs = tc.get(f"/v1/graphs/{GRAPH_ID}/documents")
    assert docs.status_code == 200, docs.text
    listed = docs.json()["documents"]
    assert len(listed) == 1, listed
    assert listed[0]["title"] == "Customer Q3 review"
    assert listed[0]["source_kind"] == "meeting_transcript"
    assert listed[0]["source_date"] == "2026-09-15"
    assert listed[0]["document_kind"] == "transcript"
    assert listed[0]["points"] > 0

    # A parser refusal keeps its named reason and files nothing new.
    bad = tc.post(
        f"/v1/graphs/{GRAPH_ID}/documents",
        json={"filename": "scan.pdf",
              "content_base64": _b64(mdc.make_scanned_pdf())},
    )
    assert bad.status_code == 422, bad.text
    detail = bad.json()["detail"]
    assert detail["error_code"] == "DOCUMENT_INGEST_REFUSED"
    assert detail["reason"] == doc_parser.REASON_SCANNED_PDF
    assert tc.get(f"/v1/graphs/{GRAPH_ID}/documents").json()["count"] == 1

    # Legacy spreadsheet upload works through the same door.
    xls = tc.post(
        f"/v1/graphs/{GRAPH_ID}/documents",
        json={"filename": "assumptions.xls",
              "content_base64": _b64((FIXTURES / "assumptions.xls").read_bytes())},
    )
    assert xls.status_code == 200, xls.text
    assert xls.json()["tabular_metadata"]["kind"] == "xls"
    assert xls.json()["points"] > 0

    # The body cannot name a tenant or target graph.
    smuggled = tc.post(
        f"/v1/graphs/{GRAPH_ID}/documents",
        json={"filename": "a.txt", "content_base64": _b64(b"hello"),
              "org_id": "someone-else"},
    )
    assert smuggled.status_code == 422, smuggled.text
    assert smuggled.json()["detail"]["error_code"] == "INVALID_DOCUMENT_BODY"


def test_document_ingest_error_curates_known_reason_for_hosted(monkeypatch):
    from tortoise.document_ingest import DocumentIngestError

    exc = DocumentIngestError(
        "this PDF is a scan — install the 'ocr' extra (rapidocr)",
        reason="scanned_pdf_no_text",
    )
    status, detail = ha._document_ingest_error(exc, "org_hosted")
    assert status == 422
    assert detail["reason"] == "scanned_pdf_no_text"
    assert "scan" in detail["message"]
    assert "install" not in detail["message"] and "rapidocr" not in detail["message"]


def test_document_upload_job_propagates_ep_write_refusals():
    import asyncio

    from tortoise.ep_visibility import EPWriteDeniedError, EPWriteQuarantinedError

    cases = [
        (EPWriteQuarantinedError("q1", "policy review", "scope-1"), 202, "quarantined"),
        (EPWriteDeniedError("write blocked"), 403, None),
    ]
    for exc, expected_status, expected_kind in cases:
        job_id = f"job-refusal-{expected_status}"
        job = {
            "job_id": job_id, "org_id": "org_test", "graph_id": "g1",
            "status": "started", "created_at": time.monotonic(),
        }
        ha._DOCUMENT_UPLOAD_JOBS[job_id] = job
        try:
            def _write(exc=exc):
                raise exc

            asyncio.run(ha._run_document_upload_job(
                job_id, None, {"org_id": "org_test"}, "org_test", "g1",
                "doc.pdf", _write))
            assert job["status"] == "failed"
            assert job["http_status"] == expected_status
            if expected_kind:
                assert job["refusal_content"]["status"] == expected_kind
            else:
                assert job["refusal_content"] == {"detail": "Write denied by policy."}
        finally:
            ha._DOCUMENT_UPLOAD_JOBS.pop(job_id, None)


def test_prune_drops_stale_reserved_placeholder_but_keeps_fresh():
    now = time.monotonic()
    stale_id, fresh_id = "job-reserved-stale", "job-reserved-fresh"
    ha._DOCUMENT_UPLOAD_JOBS[stale_id] = {
        "job_id": stale_id, "org_id": "org", "status": "started",
        "reserved": True,
        "created_at": now - ha._DOCUMENT_UPLOAD_RESERVED_TTL_S - 5,
    }
    ha._DOCUMENT_UPLOAD_JOBS[fresh_id] = {
        "job_id": fresh_id, "org_id": "org", "status": "started",
        "reserved": True, "created_at": now,
    }
    try:
        ha._prune_document_upload_jobs()
        assert stale_id not in ha._DOCUMENT_UPLOAD_JOBS
        assert fresh_id in ha._DOCUMENT_UPLOAD_JOBS
    finally:
        ha._DOCUMENT_UPLOAD_JOBS.pop(stale_id, None)
        ha._DOCUMENT_UPLOAD_JOBS.pop(fresh_id, None)


def test_hosted_upload_receipt_sanitizes_selfhost_warnings(monkeypatch):
    import tortoise.hosted_errors as hosted_errors
    from tortoise.mcp_auth import SELFHOST_ORG_ID
    from tortoise.sdk import _INGEST_NO_EXTRACTOR_WARNING

    calls = []
    monkeypatch.setattr(
        hosted_errors, "record_hosted_fault",
        lambda **kw: (calls.append(kw), "err_test123")[1],
    )
    sanctioned = {
        "warnings": [_INGEST_NO_EXTRACTOR_WARNING, "ocr_pages:1"],
        "points": 0,
    }
    safe = ha._sanitize_document_upload_result(sanctioned, "org_hosted")
    assert len(calls) == 1 and calls[0]["surface"] == "document_ingest_no_extractor"
    assert any("err_test123" in w for w in safe["warnings"])
    assert not any("extractor provider key" in w for w in safe["warnings"])
    assert "ocr_pages:1" in safe["warnings"]
    raw = ha._sanitize_document_upload_result(sanctioned, SELFHOST_ORG_ID)
    assert raw is sanctioned


def test_upload_admission_bound_returns_429_when_the_org_has_an_active_job(rest_client, monkeypatch):
    tc = rest_client
    monkeypatch.setattr(ha, "_DOCUMENT_UPLOAD_MAX_ACTIVE_PER_ORG", 1)
    ha._DOCUMENT_UPLOAD_JOBS["active-test-job"] = {
        "job_id": "active-test-job", "org_id": TEAM, "graph_id": GRAPH_ID,
        "status": "started", "created_at": time.monotonic(),
    }
    try:
        res = tc.post(
            f"/v1/graphs/{GRAPH_ID}/documents",
            json={"filename": "meeting.vtt", "content_base64": _b64(VTT)},
        )
        assert res.status_code == 429, res.text
        assert res.json()["detail"]["error_code"] == "DOCUMENT_UPLOAD_BUSY"
    finally:
        ha._DOCUMENT_UPLOAD_JOBS.pop("active-test-job", None)


def test_document_upload_post_is_exempt_from_the_transport_wait_bound():
    assert any(pattern.search("/v1/graphs/g_123/documents")
               for pattern in ha._TRANSPORT_WAIT_BOUND_EXEMPT_RE), (
        "document upload POST must carry its own long-route exemption")


def test_upload_still_returns_its_receipt_when_metering_audit_fails(rest_client, monkeypatch):
    tc = rest_client

    async def boom(*_args, **_kwargs):
        raise RuntimeError("audit store down")

    monkeypatch.setattr(ha, "_async_audit", boom)
    res = tc.post(
        f"/v1/graphs/{GRAPH_ID}/documents",
        json={"filename": "meeting.vtt", "content_base64": _b64(VTT)},
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["status"] == "extracted" and body["points"] > 0, body
    assert body["target_graph_id"] == GRAPH_ID


def test_rest_slow_upload_returns_a_pollable_job_and_completes(rest_client, monkeypatch):
    import tortoise.sdk as sdk_mod

    tc = rest_client
    original = sdk_mod.TortoiseSDK.ingest_knowledge

    def slow(self, **kwargs):
        time.sleep(0.2)
        return original(self, **kwargs)

    monkeypatch.setattr(sdk_mod.TortoiseSDK, "ingest_knowledge", slow)
    monkeypatch.setattr(ha, "_DOCUMENT_UPLOAD_SYNC_WAIT_S", 0.01)
    res = tc.post(
        f"/v1/graphs/{GRAPH_ID}/documents",
        json={"filename": "meeting.vtt", "content_base64": _b64(VTT)},
    )
    assert res.status_code == 202, res.text
    job = res.json()
    assert job["status"] == "started" and job["job_id"], job
    assert job["status_url"].startswith(
        f"/v1/graphs/{GRAPH_ID}/documents/uploads/"), job
    poll_url = job["status_url"]
    final = None
    for _ in range(60):
        poll = tc.get(poll_url)
        assert poll.status_code == 200, poll.text
        body = poll.json()
        if body.get("status") == "completed":
            final = body["result"]
            break
        assert body.get("status") == "started", body
        time.sleep(0.05)
    assert final is not None, "upload job did not complete"
    assert final["status"] == "extracted", final
    assert final["points"] > 0, final
    assert final["target_graph_id"] == GRAPH_ID
