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
import gzip
import importlib.util
import sys
import time
from pathlib import Path

import httpx
import pytest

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

        # Omitting `title=` on a heading-less document falls back to `filename`
        # (never "Untitled document") — matching the `url=` and tabular arms.
        untitled_html = (
            b"<html><body><p>Enterprise support guarantees a two-hour SLA.</p></body></html>"
        )
        unnamed = ms.tortoise_ingest_knowledge(
            content_base64=_b64(untitled_html), filename="sla-policy.html")
        assert not isinstance(unnamed, ms._SafeError), unnamed
        assert unnamed["title"] == "sla-policy.html", unnamed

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
    orig_default_get = di._default_get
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

        # A successful 302 redirect to a public host re-pins Host/SNI on hop 2
        # and records the FINAL hop as provenance alongside the redirect chain.
        redir_seen: list[tuple[str, str, str | None]] = []
        final_url = "https://cdn.example.com/final/pricing.html"

        def ok_redirect(pinned_url, *, host_header, sni, timeout_s, max_bytes, accept):
            redir_seen.append((pinned_url, host_header, sni))
            if host_header == "docs.example.com":
                return 302, {"location": final_url}, None
            return 200, {"content-type": "text/html; charset=utf-8"}, html

        monkeypatch.setattr(di, "_default_get", ok_redirect)
        redir_res = ms.tortoise_ingest_knowledge(
            url="https://docs.example.com/start")
        assert not isinstance(redir_res, ms._SafeError), redir_res
        assert redir_res["source_url"] == final_url
        assert redir_res["fetched"]["requested_url"] == "https://docs.example.com/start"
        assert redir_res["fetched"]["url"] == final_url
        assert redir_res["fetched"]["redirects"] == [final_url]
        assert redir_seen[1][1] == "cdn.example.com"
        assert redir_seen[1][2] == "cdn.example.com"

        # Secret redaction (#4911): a tokenized/presigned URL (or redirect target)
        # must never echo raw credentials in `result["fetched"]`.
        raw_pat_a = "ghp_" + "A1b2C3d4E5" * 4
        raw_pat_b = "ghp_" + "Z9y8X7w6V5" * 4
        sec_start = f"https://docs.example.com/dl?token={raw_pat_a}"
        sec_final = f"https://cdn.example.com/signed/report.html?token={raw_pat_b}"

        def secret_redirect(pinned_url, *, host_header, sni, timeout_s, max_bytes, accept):
            if host_header == "docs.example.com":
                return 302, {"location": sec_final}, None
            return 200, {"content-type": "text/html; charset=utf-8"}, html

        monkeypatch.setattr(di, "_default_get", secret_redirect)
        sec_res = ms.tortoise_ingest_knowledge(url=sec_start)
        assert not isinstance(sec_res, ms._SafeError), sec_res
        assert raw_pat_a not in sec_res["fetched"]["requested_url"]
        assert raw_pat_b not in sec_res["fetched"]["url"]
        assert all(raw_pat_b not in h for h in sec_res["fetched"]["redirects"])
        assert sec_res["capture_redactions"] >= 2, sec_res

        # ── the refusals ──────────────────────────────────────────────────
        # (a) shapes the URL policy refuses outright — no DNS, no connect —
        #     every one carrying the closed `REASON_URL_REFUSED` token.
        for bad in ("file:///etc/passwd", "ftp://example.com/a.pdf",
                    "http://localhost/a.pdf", "http://127.0.0.1/a.pdf",
                    "http://[::ffff:127.0.0.1]/a.pdf",
                    "http://169.254.169.254/latest/meta-data/",
                    "https://user:supersecretpass@example.com/a.pdf",
                    "http://db/report.pdf"):
            out = ms.tortoise_ingest_knowledge(url=bad)
            assert isinstance(out, ms._SafeError), (bad, out)
            assert out["code"] == ms.ERR_INVALID, (bad, out)
            assert out["reason"] == di.REASON_URL_REFUSED, (bad, out)

        # Even direct SDK callers must never receive raw userinfo credentials
        # echoed back inside DocumentIngestError — including email-formatted
        # usernames and `@`-bearing passwords — while query-only `@` stays intact.
        for cred_url in (
            "https://user:supersecretpass@example.com/a.pdf",
            "https://alice@corp.com:supersecretpass@example.com/a.pdf",
            "https://user:p@sssupersecretpass@example.com/a.pdf",
        ):
            with pytest.raises(di.DocumentIngestError) as cred_err:
                di.fetch_document(cred_url)
            assert "supersecretpass" not in str(cred_err.value), (cred_url, cred_err.value)
            assert cred_err.value.reason == di.REASON_URL_REFUSED
        assert di._safe_url("https://example.com?email=alice@example.com") == (
            "https://example.com?email=alice@example.com"
        )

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

        # (c) a redirect INTO a private address, a non-http scheme, or a
        #     malformed Location is refused cleanly at that hop.
        monkeypatch.setattr(
            di, "_default_get",
            lambda *a, **k: (302, {"location": "http://169.254.169.254/latest"}, None))
        out = ms.tortoise_ingest_knowledge(url="https://docs.example.com/redir")
        assert isinstance(out, ms._SafeError), out
        assert out["reason"] == di.REASON_URL_REFUSED, out

        monkeypatch.setattr(
            di, "_default_get",
            lambda *a, **k: (302, {"location": "file:///etc/passwd"}, None))
        out = ms.tortoise_ingest_knowledge(url="https://docs.example.com/redir-file")
        assert isinstance(out, ms._SafeError), out
        assert out["code"] == ms.ERR_INVALID, out
        assert out["reason"] == di.REASON_URL_INVALID, out

        monkeypatch.setattr(
            di, "_default_get",
            lambda *a, **k: (302, {"location": "http://[::1"}, None))
        out = ms.tortoise_ingest_knowledge(url="https://docs.example.com/redir-bad")
        assert isinstance(out, ms._SafeError), out
        assert out["code"] == ms.ERR_INVALID, out
        assert out["reason"] == di.REASON_URL_INVALID, out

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

        # (f) real `_default_get` wire hardening via httpx.MockTransport:
        #     gzip bomb refused before decompression, streaming raw byte cap
        #     enforced, and slow-trickle wall-clock deadline enforced.
        bomb = gzip.compress(b"A" * 100_000)
        gzip_transport = httpx.MockTransport(
            lambda req: httpx.Response(
                200,
                headers={"content-type": "text/plain", "content-encoding": "gzip"},
                content=bomb,
            )
        )
        with pytest.raises(di.DocumentIngestError) as gz_err:
            di.fetch_document(
                "https://docs.example.com/bomb.txt",
                max_bytes=4096,
                transport=lambda *a, **k: orig_default_get(
                    *a, http_transport=gzip_transport, **k),
            )
        assert gz_err.value.reason == di.REASON_URL_HTTP_ERROR
        assert "gzip" in str(gz_err.value)

        class _ChunkStream(httpx.SyncByteStream):
            def __init__(self, chunks, delay_s: float = 0.0) -> None:
                self._chunks = chunks
                self._delay_s = delay_s

            def __iter__(self):
                for c in self._chunks:
                    if self._delay_s:
                        time.sleep(self._delay_s)
                    yield c

        over_transport = httpx.MockTransport(
            lambda req: httpx.Response(
                200,
                headers={"content-type": "text/plain"},
                stream=_ChunkStream([b"x" * 600, b"y" * 600]),
            )
        )
        with pytest.raises(di.DocumentIngestError) as cap_err:
            di.fetch_document(
                "https://docs.example.com/stream.txt",
                max_bytes=1000,
                transport=lambda *a, **k: orig_default_get(
                    *a, http_transport=over_transport, **k),
            )
        assert cap_err.value.code == di.ERR_QUOTA
        assert cap_err.value.reason == di.REASON_URL_TOO_LARGE

        slow_transport = httpx.MockTransport(
            lambda req: httpx.Response(
                200,
                headers={"content-type": "text/plain"},
                stream=_ChunkStream([b"a", b"b", b"c", b"d"], delay_s=0.05),
            )
        )
        with pytest.raises(di.DocumentIngestError) as slow_err:
            di.fetch_document(
                "https://docs.example.com/trickle.txt",
                timeout_s=0.08,
                transport=lambda *a, **k: orig_default_get(
                    *a, http_transport=slow_transport, **k),
            )
        assert slow_err.value.reason == di.REASON_URL_TIMEOUT

        declared_over_transport = httpx.MockTransport(
            lambda req: httpx.Response(
                200,
                headers={
                    "content-type": "application/pdf",
                    "content-length": str(di.MAX_FETCH_BYTES + 1),
                },
                content=b"%PDF-1.7",
            )
        )
        monkeypatch.setattr(
            di, "_default_get",
            lambda *a, **k: orig_default_get(
                *a, http_transport=declared_over_transport, **k),
        )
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

        # Same sync-cap refusal on `url=` keeps the URL intact (never mangled
        # by `_scrub_error`'s `at <token>` rule).
        _pin_to_public(monkeypatch)
        monkeypatch.setattr(
            di, "_default_get",
            lambda *a, **k: (200, {"content-type": "text/html"}, big))
        url_big = ms.tortoise_ingest_knowledge(
            url="https://docs.example.com/big-report.html")
        assert isinstance(url_big, ms._SafeError), url_big
        assert url_big["code"] == ms.ERR_QUOTA, url_big
        assert url_big["reason"] == di.REASON_TOO_LARGE, url_big
        assert "https://docs.example.com/big-report.html" in url_big["error"], url_big
        assert "***://" not in url_big["error"], url_big

        # Hosted HTTP wire-cap refusal on a binary document (`content_base64=`
        # past `RequestBodySizeMiddleware.MAX_BODY`) names the cap and `url=`.
        from tortoise import mcp_auth as _auth_limits
        wire_cap = _auth_limits.RequestBodySizeMiddleware.MAX_BODY
        wire_over = ms.tortoise_ingest_knowledge(
            content_base64="A" * (wire_cap + 64), filename="over-http.pdf")
        assert isinstance(wire_over, ms._SafeError), wire_over
        assert wire_over["code"] == ms.ERR_QUOTA, wire_over
        assert wire_over["transport_body_cap_bytes"] == wire_cap, wire_over
        assert "url=" in wire_over["error"], wire_over

        # `url=` is one pipeline among equals: combining it with a payload is a
        # caller error, not a silent precedence rule.
        for extra in ({"text": "hello"}, {"content_base64": "aGk=", "filename": "a.txt"},
                      {"items": [{"content": "x"}]}):
            out = ms.tortoise_ingest_knowledge(
                url="https://docs.example.com/a.pdf", **extra)
            assert isinstance(out, ms._SafeError), (extra, out)
            assert out["code"] == ms.ERR_INVALID

        # A tabular filename whose bytes are not a real workbook is refused BY
        # NAME on the bytes arm — the legacy formats are read now (#17486), so
        # garbage bytes must not silently become a text document.
        out = ms.tortoise_ingest_knowledge(
            content_base64=_b64(b"a,b\n1,2\n"), filename="legacy.xls")
        assert isinstance(out, ms._SafeError), out
        assert "could not be opened as a .xls workbook" in out["error"], out

        # A malformed base64 payload is ERR_INVALID, never a silent empty text.
        out = ms.tortoise_ingest_knowledge(
            content_base64="!!!not-base64!!!", filename="report.pdf")
        assert isinstance(out, ms._SafeError), out
        assert out["code"] == ms.ERR_INVALID, out
    finally:
        ms._transport_mode.reset(tok)
