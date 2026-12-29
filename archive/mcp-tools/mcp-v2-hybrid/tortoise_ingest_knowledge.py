# Archived mcp-tool `tortoise_ingest_knowledge` — REMOVED from the product surface (#11609).
#
# batch:   mcp-v2-hybrid
# reason:  replaced by the MCP v2 hybrid 2-layer surface (#17543, AD-6/AD-6b/AD-6e/AD-6g/AD-6h); clean break archived for recoverability
# source:  tortoise/tool_registry.py @ 385aa763e7e730313026041fc4dfc3ead9943d4e
#
# This file IS the source of record. To restore: copy each block below back into the
# file named in ITS OWN `verbatim from <path>` banner (one symbol can span more than
# one file), then run `uv run python tools/archive_surface.py check` (which fails
# while `archive/` and the live surface disagree).
#
# ⛔ NOT part of the product: not importable from `tortoise`, not served over MCP, and
#    not pointed at by any retired-forward name. Do not import this file.

ARCHIVED_KIND = 'mcp-tool'
ARCHIVED_SYMBOL = 'tortoise_ingest_knowledge'
ARCHIVED_BATCH = 'mcp-v2-hybrid'
ARCHIVED_FROM = 'tortoise/tool_registry.py'
ARCHIVED_AT = '385aa763e7e730313026041fc4dfc3ead9943d4e'

# ── verbatim from tortoise/tool_registry.py ──

    ToolDefinition(
        name="tortoise_ingest_knowledge",
        id="surface.ingest_knowledge",
        description="Ingest & extract knowledge (#15761 row 16). Pass ONE of: "
                    "`text=`, `content_base64=`+`filename=`, `url=`, "
                    "`conversation=` (turns), or `items=` (batch). CONSENT "
                    "(#8547): `conversation=` needs `X-Tortoise-Capture: 1` "
                    "from client config; tell the user before you call.",
        risk="destructive",
        http_policy=True,
        sdk_method="ingest_knowledge",
    ),

# ── verbatim from tortoise/mcp_server.py ──

def tortoise_ingest_knowledge(text: str | None = None,
                              content_base64: str | None = None,
                              url: str | None = None,
                              filename: str | None = None,
                              title: str | None = None,
                              source_url: str | None = None,
                              source_kind: str | None = None,
                              date: str | None = None,
                              domain: str | None = None,
                              conversation: Any = None,
                              session_id: str | None = None,
                              harness: str | None = None,
                              machine_id: str | None = None,
                              model: str | None = None,
                              source_id: str | None = None,
                              extract_entities: bool = True,
                              content_dedup: bool = True,
                              session_date: str | None = None,
                              participants: Any = None,
                              items: Any = None,
                              agent_name: str = "checkpoint",
                              threshold: float = 0.95) -> dict:
    """Ingest and extract knowledge from text/markdown, a spreadsheet, a document (PDF/DOCX/HTML), a URL, a session, or distilled items (#15761, row 16).

    Dispatch is BY ARGUMENT (mutually exclusive — supply exactly ONE of `text=`,
    `content_base64=`, `url=`, `conversation=`, or `items=`):

    - `text=` ingests raw plain text or Markdown (<= 100 KB sync cap) on BOTH
      hosted HTTP and stdio: scrubs secrets (#4911), registers a `:Source` with
      `contentHash` idempotency, extracts Points + IMPL/NAND operators with
      `extractedFrom` provenance, and observes onboarding completion when points
      are filed. Optional metadata: `title`, `source_url`, `source_kind`, `date`,
      `domain`. With a tabular `filename=` (`.csv`/`.tsv`) the text is parsed as
      a TABLE instead — see the tabular arm below.
    - `content_base64=` + `filename=` ingests the file's BYTES. A TABULAR name
      (`.csv`/`.tsv`/`.xlsx`) takes the Slice 3 two-layer route: the file is
      registered as a `:Source` carrying its structure (sheets, dimensions,
      headers, formula count) and only a bounded brief — explicit assumptions,
      drivers, constraints, labelled totals, and the text cells of qualitative
      tabs — reaches the extractor, so a 1,000-row model yields a handful of
      Points rather than one per row. Any OTHER name goes through `#14718`'s
      parse layer (Slice 2): PDF, DOCX and HTML are read as documents, and a
      scanned/encrypted/corrupt file is refused BY NAME (`scanned_pdf_no_text`,
      …) rather than filed as an empty `:Source`. `filename=` is REQUIRED.
      ⛔ The hosted HTTP carrier caps a request body at
      `RequestBodySizeMiddleware.MAX_BODY` (1 MB), so a base64 payload is in
      practice bounded near 730 KB decoded there — larger payloads go through
      the SDK or stdio (cap `MAX_TABULAR_BYTES` 5 MB for workbooks,
      `MAX_INGEST_BINARY_BYTES` 10 MB for documents) or through `url=`.
    - `url=` fetches a PUBLIC http(s) URL and ingests what it serves (Slice 2).
      SSRF-guarded (scheme/host policy, resolve-then-pin, every redirect
      re-validated and re-pinned) and bounded (10 MB, 15 s, 3 redirects). The
      bytes go through `#14718`'s parse layer, so a served PDF/DOCX/HTML is
      distilled as a document and a scanned/encrypted/corrupt one is refused BY
      NAME — never filed as an empty `:Source`.
    - `conversation=` files an agent session turn list (same gates/attribution as
      `tortoise_session_capture`), or a raw transcript string with `source_id=`
      (stdio/CLI only).
    - `items=` files an already-distilled batch ({wing, room, content}) with
      two-tier dedup (`agent_name`, `threshold`).

    Absorbs `tortoise_mine_knowledge_from_session`, `tortoise_checkpoint`,
    `tortoise_session_capture`, and the single-transcript arm of
    `tortoise_mine_conversations` (all retired forward via #3883, still answering).
    """
    provided = [
        name for name, val in (
            ("text", text), ("content_base64", content_base64), ("url", url),
            ("conversation", conversation), ("items", items),
        )
        if val is not None
    ]
    if len(provided) > 1:
        return _SafeError({"error": f"pass only ONE of text=, content_base64=, "
                                    f"url=, conversation=, or items= "
                                    f"(got {', '.join(provided)}) — they are different pipelines",
                           "code": ERR_INVALID})
    if source_id is not None and not isinstance(conversation, str):
        # `source_id` addresses the RAW-TRANSCRIPT arm only; on the capture or
        # text arms it would be accepted and ignored, which is the silent-drop
        # shape this container exists to avoid.
        return _SafeError({"error": "source_id= belongs to the raw-transcript arm: pass "
                                    "conversation= as a transcript STRING, or drop "
                                    "source_id= (the text arm uses source_url= and the "
                                    "capture arm keys on session_id=)",
                           "code": ERR_INVALID})
    if filename is not None and content_base64 is None and text is None and url is None:
        # A `filename=` with nothing to name is accepted-and-ignored by a
        # permissive signature — the silent-drop shape this container exists to
        # refuse.
        return _SafeError({
            "error": "filename= needs the payload it describes: pass "
                     "content_base64= (base64 .csv/.tsv/.xlsx/.pdf/.docx/.html) or "
                     "text= (inline CSV table)",
            "code": ERR_INVALID})
    if filename is not None and content_base64 is not None:
        # A tabular variant we RECOGNISE and cannot read is refused by name, on
        # both arms. For a non-tabular name `content_base64=` now takes the
        # document route (Slice 2), which decides the format by content.
        from tortoise.tabular_ingest import unsupported_tabular_reason
        unsupported = unsupported_tabular_reason(filename)
        if unsupported is not None:
            return _SafeError({"error": f"cannot ingest {filename!r}: {unsupported}",
                               "code": ERR_INVALID})
    if content_base64 is not None:
        if not filename:
            return _SafeError({
                "error": "content_base64= needs filename= — the filename is what "
                         "selects the parser (.csv, .tsv, .xlsx for spreadsheets; "
                         ".pdf, .docx, .html or any text file for documents)",
                "code": ERR_INVALID})
        if not isinstance(content_base64, str) or not content_base64.strip():
            return _SafeError({"error": "content_base64= must be a non-empty "
                                        "base64 string", "code": ERR_INVALID})
        # Bound the ENCODED form BEFORE decoding, and name the transport's own
        # cap: on the hosted carrier a body over `MAX_BODY` is rejected by the
        # ASGI middleware with a bare 413 before this function runs, so a
        # caller who only ever reads this tool would otherwise conclude the
        # cap figure is reachable there. It is not.
        #
        # The bound is the ARM's own (#15761 Slice 2): a workbook is measured
        # against MAX_TABULAR_BYTES, a document against MAX_INGEST_BINARY_BYTES.
        # One shared number would either refuse a 6 MB workbook the tabular
        # parser accepts or promise a document cap the parser refuses.
        from tortoise import mcp_auth as _auth_limits
        from tortoise.document_ingest import MAX_INGEST_BINARY_BYTES
        from tortoise.tabular_ingest import (
            MAX_TABULAR_BYTES,
        )
        from tortoise.tabular_ingest import (
            is_tabular_filename as _is_tabular_payload,
        )
        wire_cap = getattr(
            getattr(_auth_limits, "RequestBodySizeMiddleware", None),
            "MAX_BODY", 0) or 0
        is_table = _is_tabular_payload(filename)
        payload_cap = MAX_TABULAR_BYTES if is_table else MAX_INGEST_BINARY_BYTES
        what = "workbook" if is_table else "document"
        encoded_bound = payload_cap * 4 // 3 + 16
        if len(content_base64) > encoded_bound:
            return _SafeError({
                "error": (
                    f"content_base64= is {len(content_base64):,} characters, over "
                    f"the {encoded_bound:,}-character bound implied by the "
                    f"{payload_cap:,}-byte {what} cap; split the {what} "
                    + ("by tab and ingest each part" if is_table else
                       "and ingest each part, or pass its `url=`")
                ),
                "code": ERR_QUOTA,
                "transport_body_cap_bytes": wire_cap or None,
            })
        if wire_cap and _transport_mode.get() == "http" and len(content_base64) > wire_cap:
            decoded_hint = wire_cap * 3 // 4
            if is_table:
                remedy = (
                    "use the SDK "
                    "(`TortoiseSDK.ingest_knowledge(content_base64=...)`) or "
                    f"stdio, whose cap is {MAX_TABULAR_BYTES:,} bytes")
            else:
                remedy = (
                    "use the SDK "
                    "(`TortoiseSDK.ingest_knowledge(content_base64=...)`), stdio "
                    f"(cap {MAX_INGEST_BINARY_BYTES:,} bytes), or pass the "
                    "document's `url=` so its bytes never ride the request body")
            return _SafeError({
                "error": (
                    f"content_base64= is {len(content_base64):,} characters, over "
                    f"the hosted HTTP carrier's {wire_cap:,}-byte request-body cap "
                    f"(base64 inflates by 4/3, so ~{decoded_hint:,} bytes of "
                    f"{what}); {remedy}"
                ),
                "code": ERR_QUOTA,
                "transport_body_cap_bytes": wire_cap,
            })
        tabular = _safe(
            _quota_gated(
                _get_org_sdk().ingest_knowledge,
                "points",
                abuse_weight=lambda r, a, k: int((r or {}).get("points") or 0),
                truth_carried=True,
            ),
            content_base64=content_base64,
            filename=filename,
            title=title,
            source_url=source_url,
            source_kind=source_kind,
            date=date,
            domain=domain,
        )
        if not isinstance(tabular, _SafeError) and int((tabular or {}).get("points") or 0) > 0:
            _maybe_onboarding_auto_complete()
        # #16026: hosted arm 1 of 3 — the receipt's warnings pass the boundary.
        return _sanitize_hosted_ingest_result(tabular)
    if url is not None:
        # The `url=` arm (#15761 Slice 2). Everything security-relevant happens
        # BELOW this boundary, in `document_ingest.fetch_document` (one SSRF
        # policy, resolve-then-pin, every redirect re-validated) — so this arm
        # validates only the SHAPE of its own arguments and keeps the tool's
        # contract (one pipeline per call, an honest typed refusal, onboarding
        # observed after extraction).
        if not isinstance(url, str) or not url.strip():
            return _SafeError({"error": "url= must be a non-empty string",
                               "code": ERR_INVALID})
        stripped_url = url.strip()
        if stripped_url.lower().startswith(("file:", "ftp:", "data:", "gopher:")):
            # A named early refusal for the schemes a caller most plausibly
            # reaches for: `fetch_document` would refuse them anyway, but its
            # refusal is about the URL policy, while the useful sentence here is
            # "we fetch http(s) only".
            from tortoise.document_ingest import REASON_URL_REFUSED
            return _SafeError({
                "error": f"url= must be an http(s) URL, not {stripped_url.split(':', 1)[0]}: "
                         "— only public http/https documents can be fetched",
                "code": ERR_INVALID,
                "reason": REASON_URL_REFUSED,
            })
        fetched = _safe(
            _quota_gated(
                _get_org_sdk().ingest_knowledge,
                "points",
                abuse_weight=lambda r, a, k: int((r or {}).get("points") or 0),
                truth_carried=True,
            ),
            url=url,
            filename=filename,
            title=title,
            source_url=source_url,
            source_kind=source_kind,
            date=date,
            domain=domain,
        )
        if not isinstance(fetched, _SafeError) and int((fetched or {}).get("points") or 0) > 0:
            _maybe_onboarding_auto_complete()
        # #16026: hosted arm 2 of 3 (see arm 1).
        return _sanitize_hosted_ingest_result(fetched)
    if text is not None:
        if not isinstance(text, str) or not text.strip():
            return _SafeError({"error": "text= must be a non-empty string",
                               "code": ERR_INVALID})
        from tortoise.quota import MAX_INGEST_TEXT_BYTES
        raw_bytes = len(text.encode("utf-8"))
        if raw_bytes > MAX_INGEST_TEXT_BYTES:
            return _SafeError({
                "error": (
                    f"text exceeds the {MAX_INGEST_TEXT_BYTES:,}-byte synchronous "
                    f"ingest cap ({raw_bytes:,} bytes); split the document by "
                    "section and ingest each part"
                ),
                "code": ERR_QUOTA,
            })
        result = _safe(
            _quota_gated(
                _get_org_sdk().ingest_knowledge,
                "points",
                abuse_weight=lambda r, a, k: int((r or {}).get("points") or 0),
                truth_carried=True,
            ),
            text=text,
            filename=filename,
            title=title,
            source_url=source_url,
            source_kind=source_kind,
            date=date,
            domain=domain,
        )
        if not isinstance(result, _SafeError) and int((result or {}).get("points") or 0) > 0:
            _maybe_onboarding_auto_complete()
        # #16026: hosted arm 3 of 3 (see arm 1).
        return _sanitize_hosted_ingest_result(result)
    if items is not None:
        items = _parse(items)
        # #329 batch cap: one call must not create unbounded nodes
        from tortoise.quota import MAX_CHECKPOINT_ITEMS
        if isinstance(items, list) and len(items) > MAX_CHECKPOINT_ITEMS:
            return _SafeError({"error": f"items exceed the batch cap "
                                        f"({MAX_CHECKPOINT_ITEMS})",
                               "code": ERR_QUOTA})
        return _safe(_quota_gated(_get_org_sdk().ingest_knowledge,
                                  "points",
                                  abuse_weight=lambda r, a, k: int((r or {}).get("filed") or 0),
                                  truth_carried=True),
            items=items, agent_name=agent_name, threshold=threshold)
    if conversation is not None:
        if isinstance(conversation, str):
            if _transport_mode.get() == "http":
                return _SafeError({"error": "the raw-transcript arm (conversation= as a "
                                            "transcript STRING with source_id=) is stdio/CLI "
                                            "only — it keeps the retired conversations-"
                                            "mining door's tenant-HTTP exclusion. Pass "
                                            "text= for document/text ingestion, conversation= "
                                            "as a turn list (the capture arm), or items= over HTTP.",
                                   "code": ERR_INVALID})
            if not source_id:
                return _SafeError({"error": "conversation= given as a transcript string "
                                            "needs source_id= — the source the transcript "
                                            "came from. (Pass conversation= as a turn list "
                                            "for the capture arm, or text= for a document.)",
                                   "code": ERR_INVALID})
            return tortoise_mine_conversations(
                transcript=conversation, source_id=source_id,
                extract_entities=extract_entities, content_dedup=content_dedup,
                session_date=session_date, participants=participants)
        return tortoise_session_capture(conversation, harness=harness,
                                        session_id=session_id,
                                        machine_id=machine_id, model=model)
    return _SafeError({"error": "nothing to ingest — pass text= for a document, note "
                                "or inline CSV table, content_base64=+filename= for a "
                                "spreadsheet or document (PDF/DOCX/HTML), url= for a "
                                "public document URL, conversation= for a session "
                                "transcript, or items= for a distilled batch",
                       "code": ERR_INVALID})
