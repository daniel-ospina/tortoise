"""End-to-end behavioural tests for #15761 Slice 2: binary documents and `url=` on the ingest door.

WHAT THIS SUITE PROVES (behaviour, at the coarsest grain that still
discriminates — the owner's ruling that one test per FUNCTIONALITY beats ten
that pin a shape):

1. A **PDF, a DOCX and an HTML page** handed to `tortoise_ingest_knowledge` over
   hosted HTTP MCP as `content_base64=` + `filename=` are distilled through the
   `#14718` parse layer: `:Source` + `extractedFrom` provenance + searchable
   Points, with the parsed facts (`document` block) in the receipt.
2. The **unparseable shapes are refused BY NAME** — `scanned_pdf_no_text`,
   `encrypted_pdf`, `corrupt_document`, `zip_bomb_refused` — and file NOTHING.
   "0 silent empty bodies" is the acceptance criterion, so the assertion is
   about the absence of a `:Source`, not about the message.
3. The **`url=` arm** fetches a public document, ingests it, and reports the
   final hop as provenance — while the SSRF guard refuses every private
   destination (scheme, loopback name, private resolution, a redirect INTO a
   private address, an error page, an empty body, the size cap), each with the
   surface code a caller can act on.
4. An oversized document is refused with **the numbers** (parsed bytes, pages,
   estimated tokens) under `ERR_QUOTA` — never truncated, because a truncated
   ingest reported as success is silent data loss.

No network and no DNS: the fetch's transport and resolver are injected, so the
pinning/redirect/bound logic runs for real against a fake wire.
"""
from __future__ import annotations

import base64
import importlib.util
import sys
from pathlib import Path

import tortoise.document_ingest as di
import tortoise.mcp_server as ms
from tortoise import doc_parser
from tortoise.quota import MAX_INGEST_TEXT_BYTES
from tortoise.sdk import TortoiseSDK

REPO_ROOT = Path(__file__).resolve().parent.parent
CORPUS_TOOL = REPO_ROOT / "tools" / "measure_doc_corpus.py"


def _load_corpus_tool():
    """Load the pinned in-memory document corpus by path (``tools/`` is not a package)."""
    spec = importlib.util.spec_from_file_location("_doc_corpus_15761_s2", CORPUS_TOOL)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


mdc = _load_corpus_tool()


def _install_sdk(monkeypatch, tmp_path, mode="http"):
    """Bind a hermetic journal-backed embedded SDK to mcp_server._get_org_sdk()."""
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "slice2.db"),
        event_log_path=str(tmp_path / "events.jsonl"),
    )
    monkeypatch.setattr(ms, "_get_org_sdk", lambda: sdk)
    monkeypatch.setattr(ms, "_quota_gated", lambda fn, *a, **k: fn)
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    tok = ms._transport_mode.set(mode)
    return sdk, tok


def _b64(payload: bytes) -> str:
    return base64.b64encode(payload).decode("ascii")


def _filed_sources(sdk) -> list[str]:
    # `ro_query`, not `query`: BOTH are reads here, but `query` is a RETIRED public SDK name that
    # `tools/sdk_privatise.py` ratchets downward-only, so a read-only test probe spelled the other
    # way spends the gate's budget for nothing.
    rows = sdk._get_proj().g.ro_query(
        "MATCH (s:Source) RETURN s.url").result_set
    return [r[0] for r in rows]


def _pin_to_public(monkeypatch, address="93.184.216.34"):
    """Make DNS answer one public address, without touching a resolver."""
    monkeypatch.setattr(
        di, "resolve_global_addresses",
        lambda host, port, resolver=None, cap=None: (address,))


# ── 1 + 2: binary documents, and the refusals that must never land ─────────


def test_binary_documents_ingest_end_to_end_and_unparseable_ones_file_nothing(
        monkeypatch, tmp_path):
    """PDF/DOCX/HTML arrive as documents; a scan/encrypted/corrupt/bomb is a NAMED refusal that files nothing.

    The two halves are ONE test on purpose: the promise is the pair. A door that
    ingests a PDF but files a scan as an empty `:Source` has not shipped the
    feature — it has shipped a silent data-loss shape with a nicer message.
    """
    sdk, tok = _install_sdk(monkeypatch, tmp_path)
    try:
        cases = (
            ("quarterly-review.pdf", mdc.make_text_pdf(), "pdf"),
            ("board-memo.docx", mdc.make_docx(), "docx"),
            ("pricing-page.html", mdc.make_html(), "html"),
        )
        for filename, payload, fmt in cases:
            res = ms.tortoise_ingest_knowledge(
                content_base64=_b64(payload), filename=filename,
                title=f"Doc {fmt}", source_url=f"https://docs.example.com/{filename}",
                source_kind="report")
            assert not isinstance(res, ms._SafeError), (filename, res)
            assert res["status"] == "extracted", (filename, res)
            assert res["points"] > 0, (filename, res)
            # The receipt says WHAT was read — the text arm cannot report this.
            assert res["document"]["format"] == fmt, (filename, res["document"])
            assert res["document"]["byte_count"] == len(payload)
            assert res["document"]["char_count"] > 0
            assert "::" not in res["source_url"]

        # Provenance: every extracted Point hangs off its own :Source document.
        rows = sdk._get_proj().g.ro_query(
            "MATCH (p:Point)-[:extractedFrom]->(s:Source) "
            "WHERE s.url CONTAINS 'docs.example.com' RETURN count(p)").result_set
        assert rows and int(rows[0][0] or 0) > 0, rows

        filed_before = len(_filed_sources(sdk))

        # Every unparseable shape is refused by its OWN name, and files NOTHING.
        refusals = {
            doc_parser.REASON_SCANNED_PDF: ("scan.pdf", mdc.make_scanned_pdf()),
            doc_parser.REASON_ENCRYPTED_PDF: ("locked.pdf", mdc.make_encrypted_pdf()),
            doc_parser.REASON_ZIP_BOMB: ("bomb.docx", mdc.make_zip_bomb_docx()),
            doc_parser.REASON_CORRUPT: ("broken.pdf", b"%PDF-1.7\n\x00\x00 not a pdf"),
            doc_parser.REASON_UNSUPPORTED: ("photo.exe", bytes(range(0x80, 0x100)) * 8),
        }
        for expected_reason, (filename, payload) in refusals.items():
            out = ms.tortoise_ingest_knowledge(
                content_base64=_b64(payload), filename=filename)
            assert isinstance(out, ms._SafeError), (filename, out)
            assert out["code"] == ms.ERR_INVALID, (filename, out)
            assert out["reason"] == expected_reason, (filename, out)
            # The refusal is not merely worded correctly — nothing landed.
            assert len(_filed_sources(sdk)) == filed_before, (
                f"{filename} filed a :Source despite being refused")
    finally:
        ms._transport_mode.reset(tok)


# ── 3: the url= arm, and the SSRF guard that gates it ──────────────────────


def test_url_arm_ingests_a_public_document_and_refuses_every_private_target(
        monkeypatch, tmp_path):
    """`url=` fetches + distils a public page, and the SSRF guard refuses each bypass class.

    The refusals are asserted through the MCP door, because the SURFACE CODE is
    half the contract: a private-target refusal that arrives as `ERR_QUOTA`
    tells an agent to split its document, which is the wrong next action.
    """
    _sdk_ignored, tok = _install_sdk(monkeypatch, tmp_path)
    html = mdc.make_html()
    _pin_to_public(monkeypatch)
    seen: list[tuple[str, str, str | None]] = []

    def fake_get(pinned_url, *, host_header, sni, timeout_s, max_bytes, accept):
        seen.append((pinned_url, host_header, sni))
        return 200, {"content-type": "text/html; charset=utf-8"}, html

    monkeypatch.setattr(di, "_default_get", fake_get)
    try:
        res = ms.tortoise_ingest_knowledge(
            url="https://docs.example.com/guide/pricing.html")
        assert not isinstance(res, ms._SafeError), res
        assert res["status"] == "extracted", res
        assert res["points"] > 0
        # Provenance is the URL the bytes came from, and the receipt says so.
        assert res["fetched"]["url"] == "https://docs.example.com/guide/pricing.html"
        assert res["fetched"]["requested_url"] == res["fetched"]["url"]
        assert res["fetched"]["content_type"].startswith("text/html")
        assert res["document"]["format"] == "html"
        assert res["source_url"] == "https://docs.example.com/guide/pricing.html"
        # The pin is real: the socket dials the VETTED ADDRESS while Host and
        # SNI keep the name (virtual hosting and the certificate are the name's).
        assert seen[0][0] == "https://93.184.216.34:443/guide/pricing.html", seen
        assert seen[0][1] == "docs.example.com"
        assert seen[0][2] == "docs.example.com"

        # ── the refusals ──────────────────────────────────────────────────
        # (a) shapes the URL policy refuses outright — no DNS, no connect.
        for bad in ("file:///etc/passwd", "ftp://example.com/a.pdf",
                    "http://localhost/a.pdf", "http://127.0.0.1/a.pdf",
                    "http://169.254.169.254/latest/meta-data/",
                    "https://user:pass@example.com/a.pdf", "http://db/report.pdf"):
            out = ms.tortoise_ingest_knowledge(url=bad)
            assert isinstance(out, ms._SafeError), (bad, out)
            assert out["code"] == ms.ERR_INVALID, (bad, out)

        # (b) a NAME that resolves somewhere private (DNS rebinding's target).
        monkeypatch.setattr(
            di, "resolve_global_addresses",
            lambda host, port, resolver=None, cap=None: (_ for _ in ()).throw(
                di.AddressRefusal(di.AddressRefusal.NON_GLOBAL, host,
                                  address="10.1.2.3")))
        out = ms.tortoise_ingest_knowledge(url="https://intranet.example.com/a.pdf")
        assert isinstance(out, ms._SafeError), out
        assert out["reason"] == di.REASON_URL_BLOCKED, out
        monkeypatch.setattr(
            di, "resolve_global_addresses",
            lambda host, port, resolver=None, cap=None: ("93.184.216.34",))

        # (c) a redirect INTO a private address is refused at that hop.
        monkeypatch.setattr(
            di, "_default_get",
            lambda *a, **k: (302, {"location": "http://169.254.169.254/latest"}, None))
        out = ms.tortoise_ingest_knowledge(url="https://docs.example.com/redir")
        assert isinstance(out, ms._SafeError), out
        assert out["reason"] == di.REASON_URL_REFUSED, out

        # (d) a redirect CHAIN longer than the bound.
        hops: list[str] = []

        def chain(pinned_url, *, host_header, sni, timeout_s, max_bytes, accept):
            hops.append(host_header)
            return 302, {"location": "/again"}, None

        monkeypatch.setattr(di, "_default_get", chain)
        out = ms.tortoise_ingest_knowledge(url="https://docs.example.com/loop")
        assert isinstance(out, ms._SafeError), out
        assert out["reason"] == di.REASON_URL_TOO_MANY_REDIRECTS, out
        assert len(hops) == di.MAX_REDIRECTS + 1, hops

        # (e) an error page is not the document; an empty body is never filed.
        monkeypatch.setattr(di, "_default_get", lambda *a, **k: (404, {}, None))
        out = ms.tortoise_ingest_knowledge(url="https://docs.example.com/missing")
        assert out["reason"] == di.REASON_URL_HTTP_ERROR, out

        monkeypatch.setattr(
            di, "_default_get", lambda *a, **k: (200, {"content-type": "text/html"}, b""))
        out = ms.tortoise_ingest_knowledge(url="https://docs.example.com/empty")
        assert out["reason"] == di.REASON_EMPTY_BODY, out

        # (f) the fetch cap — a well-formed URL serving too many bytes is a QUOTA
        # refusal, not an invalid one.
        def oversize(pinned_url, *, host_header, sni, timeout_s, max_bytes, accept):
            raise di._TooLarge(str(max_bytes + 1))

        monkeypatch.setattr(di, "_default_get", oversize)
        out = ms.tortoise_ingest_knowledge(url="https://docs.example.com/huge.pdf")
        assert isinstance(out, ms._SafeError), out
        assert out["code"] == ms.ERR_QUOTA, out
        assert out["reason"] == di.REASON_URL_TOO_LARGE, out
    finally:
        ms._transport_mode.reset(tok)


# ── 4: bounds, and the mutual exclusivity the door promises ────────────────


def test_oversized_document_and_argument_conflicts_are_refused_with_the_numbers(
        monkeypatch, tmp_path):
    """A document past the sync cap is refused under ERR_QUOTA naming its size; `url=` is exclusive.

    Truncation would be the alternative, and it is exactly the silent-data-loss
    shape this door exists to prevent: an agent told "extracted" would never
    learn that half its document was dropped.
    """
    sdk, tok = _install_sdk(monkeypatch, tmp_path)
    try:
        paragraphs = "".join(
            f"<p>Section {i}: enterprise pricing includes sso and audit logs.</p>"
            for i in range(3000))
        big = f"<html><body>{paragraphs}</body></html>".encode()
        assert len(big) > MAX_INGEST_TEXT_BYTES

        out = ms.tortoise_ingest_knowledge(
            content_base64=_b64(big), filename="big-report.html")
        assert isinstance(out, ms._SafeError), out
        assert out["code"] == ms.ERR_QUOTA, out
        assert out["reason"] == di.REASON_TOO_LARGE, out
        assert f"{MAX_INGEST_TEXT_BYTES:,}" in out["error"], out
        assert "tokens" in out["error"], out
        assert _filed_sources(sdk) == [], "an over-cap document must file nothing"

        # `url=` is one pipeline among equals: combining it with a payload is a
        # caller error, not a silent precedence rule.
        for extra in ({"text": "hello"}, {"content_base64": "aGk=", "filename": "a.txt"},
                      {"items": [{"content": "x"}]}):
            out = ms.tortoise_ingest_knowledge(
                url="https://docs.example.com/a.pdf", **extra)
            assert isinstance(out, ms._SafeError), (extra, out)
            assert out["code"] == ms.ERR_INVALID

        # A `filename=` naming a tabular variant this door cannot read is still
        # refused by name on the bytes arm (the document route must not swallow
        # the "save as .xlsx" sentence).
        out = ms.tortoise_ingest_knowledge(
            content_base64=_b64(b"a,b\n1,2\n"), filename="legacy.xls")
        assert isinstance(out, ms._SafeError), out
        assert "save as .xlsx" in out["error"], out

        # A malformed base64 payload is ERR_INVALID, never a silent empty text.
        out = ms.tortoise_ingest_knowledge(
            content_base64="!!!not-base64!!!", filename="report.pdf")
        assert isinstance(out, ms._SafeError), out
        assert out["code"] == ms.ERR_INVALID, out
    finally:
        ms._transport_mode.reset(tok)
