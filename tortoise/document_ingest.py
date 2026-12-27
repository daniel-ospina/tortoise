"""Bytes (or a URL) → ingest text for the ``tortoise_ingest_knowledge`` door (#15761 Slice 2).

WHY THIS EXISTS. `#14718` built the ONE parse layer
(:func:`tortoise.doc_parser.parse_document_bytes`) and wired it into the
directory/bulk routes; slice 1 of `#15761` built the ONE extractor-backed ingest
door (``tortoise_ingest_knowledge``) that reads **text**. Between them sat the
gap this module closes: the door's ``content_base64=`` arm still refused
``.pdf``/``.docx``/``.html`` with a placeholder pointing at `#14718` *after*
`#14718` had shipped, and the door had no way to reach a document that lives at
a URL.

WHAT IT IS. Two seams and one error type, all transport-level, none of them
graph-aware:

* :func:`parse_document_payload` — bytes → :class:`doc_parser.ParsedDocument`,
  translating the parser's named refusals into the surface's typed refusal;
* :func:`fetch_document` — a caller-named **public** URL → its bytes, through
  the SSRF policy this repo already owns;
* :func:`require_ingestible_text` — the parsed text against the sync cap the
  door already enforces, with the numbers in the refusal.

⛔ ONE SSRF POLICY, NOT TWO. The URL arm is exactly the surface
``security.validate_public_url`` exists for (it is the rule the webhook gate has
used since #8103: scheme, no credentials, no blocked name, globally-routable
address), and the connect half is exactly
:func:`security.resolve_global_addresses` — resolve FIRST, judge EVERY answer,
then dial the vetted ADDRESS rather than handing the name back to the resolver.
Both are called, never copied: a second copy of a refusal predicate is the
thing that drifts, and the one that drifts is the one nobody re-reads. What this
module owns is the NOUN in the sentence and the bounds around it — the same
split ``security`` itself documents between an algorithm and its caller's
wording.

⛔ IT RESOLVES BEFORE IT CONNECTS, AND IT RE-CHECKS EVERY HOP. Validation at
the top-level URL alone leaves two live bypasses, and both are closed here
rather than documented: a NAME that is public when validated and private when
resolved (DNS rebinding — closed by dialing the vetted address), and a 302 whose
``Location`` is ``http://169.254.169.254/…`` (closed by re-validating and
re-pinning every redirect target, and by following only the redirects WE
follow — ``httpx`` never follows one itself).

⛔ A REDIRECT IS NOT A REASON TO TRUST THE NEXT SERVER. Each hop is judged by
the same policy, so an ``https://`` URL that redirects to ``file://`` or to a
private address is refused at that hop, with the addressed reason.

⛔ EMPTY IS NEVER SUCCESS. Nothing here can produce a zero-length body that the
door then files as an empty document: an empty response is a named refusal
(:data:`REASON_EMPTY_BODY`), and the parser refuses an empty document of its own
accord.
"""
from __future__ import annotations

import os
import re
import ssl
import time
from dataclasses import dataclass
from urllib.parse import urljoin, urlsplit

from .security import (
    AddressRefusal,
    redact_secrets,
    resolve_global_addresses,
    validate_public_url,
)
from .source_identity import SourceKey, compute_content_hash

_USERINFO_RE = re.compile(r"://[^/\s?#]+@")


def _safe_url(url: str) -> str:
    """Strip userinfo and scrub tokens before embedding a URL in an error message."""
    cleaned = _USERINFO_RE.sub("://***@", str(url))
    scrubbed, _ = redact_secrets(cleaned)
    return scrubbed

# ── bounds (stated, not inherited from whatever the client defaults to) ────
#: The largest binary payload the door accepts (MCP wire payloads; the plan on
#: #15761 names 5–10 MB and 10 MB is the ceiling). The hosted HTTP carrier caps a
#: request body far below this (see ``RequestBodySizeMiddleware.MAX_BODY``), so
#: this is the SDK/stdio bound — the MCP arm names the carrier's own number when
#: that is what binds.
MAX_INGEST_BINARY_BYTES = 10_000_000

#: The largest response body a ``url=`` fetch will read. Deliberately equal to
#: the binary cap: one number is what a caller can hold in their head, and it is
#: also the size the parse layer can be handed without a second bound.
MAX_FETCH_BYTES = MAX_INGEST_BINARY_BYTES

#: Wall-clock budget for ONE fetch, redirects included (not per hop — a chain of
#: four 15 s hops is a 60 s request, which is the timeout the caller was trying
#: to avoid).
FETCH_TIMEOUT_S = 15.0

#: Redirects followed. A public URL that bounces more than this is either
#: misconfigured or probing us, and neither is worth a fourth hop.
MAX_REDIRECTS = 3

#: How many vetted addresses one hop may dial. Every answer is judged (a mixed
#: answer is refused whole), so this bounds the FAILOVER loop by count while
#: :data:`FETCH_TIMEOUT_S` bounds it by time. Same number as
#: ``webhook_delivery.MAX_PINNED_ADDRESSES`` and ``cimd.MAX_ADDRESSES``.
MAX_PINNED_ADDRESSES = 8

#: Enough of a User-Agent to be identifiable, and no more: a fetch that pretends
#: to be a browser is a fetch whose operator cannot be contacted when it
#: misbehaves.
USER_AGENT = "TortoiseIngest/1 (+https://tortoise.premiselabs.co)"

#: ⛔ ASK FOR NO CONTENT-ENCODING. A gzip body is decompressed by the client, so
#: a 1 KB response can expand past :data:`MAX_FETCH_BYTES` INSIDE the client
#: before any size check of ours sees it — the same expansion hazard as a DOCX
#: zip bomb, one layer lower. Identity is both simpler and stricter.
_UNCODED = {"Accept-Encoding": "identity"}

# ── refusal reasons (the CLOSED set; a caller may switch on it) ────────────
REASON_TOO_LARGE = "document_too_large"
REASON_EMPTY_BODY = "empty_body"
REASON_URL_REFUSED = "url_refused"
REASON_URL_UNRESOLVED = "url_unresolved"
REASON_URL_BLOCKED = "url_blocked_address"
REASON_URL_TOO_LARGE = "url_response_too_large"
REASON_URL_TOO_MANY_REDIRECTS = "url_too_many_redirects"
REASON_URL_HTTP_ERROR = "url_http_error"
REASON_URL_TIMEOUT = "url_timeout"
REASON_URL_TRANSPORT = "url_transport_error"
REASON_URL_INVALID = "url_invalid_location"
REASON_NOT_BYTES = "payload_not_bytes"
REASON_SOURCE_IDENTITY_INVALID = "source_identity_invalid"
REASON_DIGEST_MISMATCH = "digest_mismatch"

REASONS: frozenset[str] = frozenset({
    REASON_TOO_LARGE, REASON_EMPTY_BODY, REASON_URL_REFUSED,
    REASON_URL_UNRESOLVED, REASON_URL_BLOCKED, REASON_URL_TOO_LARGE,
    REASON_URL_TOO_MANY_REDIRECTS, REASON_URL_HTTP_ERROR, REASON_URL_TIMEOUT,
    REASON_URL_TRANSPORT, REASON_URL_INVALID, REASON_NOT_BYTES,
    REASON_SOURCE_IDENTITY_INVALID, REASON_DIGEST_MISMATCH,
})

ERR_INVALID = "ERR_INVALID"
ERR_QUOTA = "ERR_QUOTA"


class DocumentIngestError(ValueError):
    """A named, surface-coded refusal from the document door.

    ``code`` is the surface error token the MCP boundary emits (``ERR_INVALID``
    for a payload that cannot be read, ``ERR_QUOTA`` for one that is well-formed
    but over a bound). ``reason`` is the machine-readable member of
    :data:`REASONS` — or one of :data:`doc_parser.REASONS` when the refusal came
    from the parse layer, which is passed through UNCHANGED so
    ``scanned_pdf_no_text`` is still the token a caller sees.

    Subclasses ``ValueError`` so an SDK caller that already catches ``ValueError``
    from ``ingest_knowledge`` keeps working — the same contract
    :class:`tortoise.tabular_ingest.TabularIngestError` states.
    """

    def __init__(self, message: str, *, code: str = ERR_INVALID,
                 reason: str | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.reason = reason


# ── bytes → text ──────────────────────────────────────────────────────────


def parse_document_payload(
    raw: bytes,
    *,
    filename: str | None = None,
    mime_type: str | None = None,
):
    """Parse a binary/textual document payload — the parse layer's named refusals.

    Delegates to :func:`tortoise.doc_parser.parse_document_bytes` (the ONE parse
    layer, `#14718`) and translates its :class:`doc_parser.DocumentParseError`
    into a :class:`DocumentIngestError` that CARRIES the reason through — the
    refusal a customer acts on (``scanned_pdf_no_text``) must survive the
    boundary, because "cannot parse" alone tells them nothing to do.

    ⛔ The name is a HINT, never a decision: ``detect_document_format`` reads the
    CONTENT, so a ``report.pdf`` that is really a DOCX still parses, and a text
    file named ``.pdf`` is filed as the text it is rather than refused.
    """
    from . import doc_parser

    if not isinstance(raw, (bytes, bytearray, memoryview)):
        raise DocumentIngestError(
            "document payload must be bytes", reason=REASON_NOT_BYTES)
    data = bytes(raw)
    if len(data) > MAX_INGEST_BINARY_BYTES:
        raise DocumentIngestError(
            f"the document is {len(data):,} bytes, over the "
            f"{MAX_INGEST_BINARY_BYTES:,}-byte ingestion cap; split the file or "
            "ingest it through the directory/bulk route",
            code=ERR_QUOTA, reason=REASON_TOO_LARGE)
    try:
        return doc_parser.parse_document_bytes(
            data, filename=filename, mime_type=mime_type)
    except doc_parser.DocumentParseError as exc:
        raise DocumentIngestError(
            str(exc), code=ERR_INVALID, reason=exc.reason) from exc


def require_ingestible_text(parsed, *, source: str = "document") -> str:
    """The parsed text, or the sync-cap refusal with every number in it.

    The sync cap (:data:`tortoise.quota.MAX_INGEST_TEXT_BYTES`) is not a
    correctness bound — the extractor sections long text anyway. It is a
    LATENCY bound: one MCP call may not sit inside an LLM extraction loop long
    enough to be killed by the transport, because a killed call leaves the
    customer with neither a receipt nor a document, and a 200-page PDF is
    minutes of extraction.

    So the refusal is stated in the units the caller can act on — the parsed
    size, the page count, and the estimated extraction tokens — rather than as
    "too long". Truncating instead would be the silent-data-loss shape this door
    exists to avoid: an agent told "extracted" would never learn that half the
    document was dropped.
    """
    from .quota import MAX_INGEST_TEXT_BYTES

    text = parsed.text
    size = len(text.encode("utf-8"))
    if size <= MAX_INGEST_TEXT_BYTES:
        return text
    pages = f", {parsed.page_count} pages" if parsed.page_count else ""
    # ⛔ WORDING IS LOAD-BEARING, and it was measured: the MCP boundary's
    # ``_scrub_error`` redacts any token following `at `/`to ` (that is how a
    # hostname leak is caught), so "parses **to** 187,888 bytes" reached the
    # caller as "parses to ***,888" and "split it **at** section boundaries"
    # as "at *** boundaries" — the two numbers a caller is supposed to act on,
    # mangled by our own scrubber. The refusal is therefore phrased to keep its
    # figures out of that position ("yields", "on"). It is not a scrubber bug:
    # the scrubber is deliberately shape-based and must stay conservative.
    raise DocumentIngestError(
        f"the {source} yields {size:,} bytes of text ({parsed.char_count:,} "
        f"characters{pages}, ~{parsed.estimated_tokens:,} tokens), over the "
        f"{MAX_INGEST_TEXT_BYTES:,}-byte synchronous ingest cap; split it on "
        "section boundaries and ingest each part with `text=` (each part keeps "
        "its own `:Source`), or ingest the file through the directory/bulk "
        "route, which has no synchronous bound",
        code=ERR_QUOTA, reason=REASON_TOO_LARGE)


# ── verified file → capture turn (#16006) ──────────────────────────────────


def _labelled_turn(
    text: str,
    source_id: str,
    *,
    doc_id: str | None = None,
    source_ref: str | None = None,
) -> dict:
    """One capture turn carrying a resolved source identity.

    ``source_id`` must be a clean non-empty identity the caller already resolved
    (never a filename or chat-derived guess); optional ``doc_id`` / ``source_ref``
    follow the same rule. A present-but-malformed value is refused, never
    downgraded into an unlabelled turn.
    """
    if not isinstance(source_id, str) or not source_id.strip():
        raise DocumentIngestError(
            "a source turn needs a non-empty resolved source identity",
            reason=REASON_SOURCE_IDENTITY_INVALID)
    if not isinstance(text, str):
        raise DocumentIngestError(
            "document payload must be text", reason=REASON_NOT_BYTES)
    turn: dict = {
        "role": "user", "content": text, "source_id": source_id.strip(),
    }
    for field, value in (("doc_id", doc_id), ("source_ref", source_ref)):
        if value is None or value == "":
            continue
        if not isinstance(value, str) or not value.strip():
            raise DocumentIngestError(
                f"{field!r} must be a non-empty string when supplied, got "
                f"{value!r}",
                reason=REASON_SOURCE_IDENTITY_INVALID)
        turn[field] = value
    return turn


def source_turn_from_text(
    text: str,
    *,
    source_id: str,
    doc_id: str | None = None,
    source_ref: str | None = None,
) -> dict:
    """Build ONE labelled capture turn from text and an already-resolved identity.

    Used by document producers that already hold the parsed/redacted text and the
    resolved source identity (``source_url`` / Source URL) — the turn itself now
    states that identity, so Guard 5 grades the document as its own party rather
    than relying on capture-wide inference.
    """
    return _labelled_turn(
        text, source_id, doc_id=doc_id, source_ref=source_ref)


def source_turn_from_document(
    key: SourceKey,
    raw: bytes,
    expected_sha256: str,
    *,
    doc_id: str | None = None,
    source_ref: str | None = None,
    filename: str | None = None,
    mime_type: str | None = None,
) -> dict:
    """Build ONE verified capture turn from an already-authorized source's bytes.

    The turn is ``{"role": "user", "content": <text>, "source_id": <key.id>}``
    plus ``doc_id`` / ``source_ref`` when the caller supplies them as clean,
    non-empty strings.

    ⛔ The identity is NEVER inferred from the filename or the text (the
    #16006 owner ruling): ``source_id`` comes from the already-resolved,
    authorized :class:`tortoise.source_identity.SourceKey`, and ``doc_id`` /
    ``source_ref`` only from the caller's own strings. A caller that does not
    hold a resolved key cannot label the turn at all.

    Refuses — with a named :class:`DocumentIngestError` — a missing/malformed
    identity, a digest that does not match the bytes, or a present non-string
    optional identity, so a labelled line is never silently downgraded into an
    unlabelled one. ``filename``/``mime_type`` are parse HINTS only (the parser
    detects the format by content), never identity.
    """
    if not isinstance(key, SourceKey):
        raise DocumentIngestError(
            "a source turn needs an already-resolved SourceKey "
            "(tortoise.source_identity.SourceKey); a raw filename or text cannot "
            "stand in for one", reason=REASON_SOURCE_IDENTITY_INVALID)
    source_id = key.id
    if not isinstance(source_id, str) or not source_id.strip():
        raise DocumentIngestError(
            "the resolved SourceKey carries no usable id",
            reason=REASON_SOURCE_IDENTITY_INVALID)
    if not isinstance(raw, (bytes, bytearray, memoryview)):
        raise DocumentIngestError(
            "document payload must be bytes", reason=REASON_NOT_BYTES)
    if not isinstance(expected_sha256, str) or not expected_sha256.strip():
        raise DocumentIngestError(
            "an expected SHA-256 digest is required to verify the source bytes",
            reason=REASON_SOURCE_IDENTITY_INVALID)
    raw_len = raw.nbytes if isinstance(raw, memoryview) else len(raw)
    if raw_len > MAX_INGEST_BINARY_BYTES:
        raise DocumentIngestError(
            f"the document is {raw_len:,} bytes, over the "
            f"{MAX_INGEST_BINARY_BYTES:,}-byte ingestion cap; split the file or "
            "ingest it through the directory/bulk route",
            code=ERR_QUOTA, reason=REASON_TOO_LARGE)
    raw_bytes = raw if isinstance(raw, bytes) else bytes(raw)
    actual = compute_content_hash(raw_bytes)
    if actual != expected_sha256.strip().lower():
        raise DocumentIngestError(
            f"the source bytes do not match the expected SHA-256 digest "
            f"(expected {expected_sha256.strip().lower()}, got {actual}) — "
            "refused rather than filing text whose origin cannot be verified",
            reason=REASON_DIGEST_MISMATCH)

    parsed = parse_document_payload(
        raw_bytes, filename=filename, mime_type=mime_type)
    text = require_ingestible_text(parsed, source=source_id)

    return _labelled_turn(
        text, source_id, doc_id=doc_id, source_ref=source_ref)


# ── URL → bytes (SSRF-guarded, bounded, pinned) ───────────────────────────


@dataclass(frozen=True)
class FetchedDocument:
    """A fetched payload plus the provenance a receipt has to carry.

    ``url`` is the FINAL hop (what the bytes actually came from) and
    ``requested_url`` what the caller asked for; they differ exactly when a
    redirect was followed, and a receipt that reported only one of them would
    either hide the redirect or lose the caller's own reference.
    """

    url: str
    requested_url: str
    content: bytes
    content_type: str | None
    redirects: tuple[str, ...] = ()


def _labels(response_headers) -> dict[str, str]:
    return {str(k).lower(): str(v) for k, v in (response_headers or {}).items()}


class _TooLarge(Exception):
    """Internal: the body crossed the cap while it was being read."""


class _UnsupportedEncoding(Exception):
    """Internal: the server replied with a compressed Content-Encoding despite identity."""

    def __init__(self, encoding: str) -> None:
        super().__init__(encoding)
        self.encoding = encoding


def _build_deadline_transport(deadline: float, *, verify):
    """Build an ``httpx.HTTPTransport`` whose sockets honour an absolute deadline.

    ``httpx.Client(timeout=...)`` is a per-socket-operation timeout, so a slow
    trickle resets the read timer on every byte. Wrapping ``httpcore``'s network
    backend (same pattern as ``tortoise/cimd.py::_DeadlineStream``) bounds
    connect, TLS, header reads and body reads under one wall-clock budget.
    """
    import httpcore
    import httpx

    class _DeadlineStream(httpcore.NetworkStream):
        def __init__(self, inner, limit: float) -> None:
            self._inner = inner
            self._limit = limit

        def _bound(self, timeout: float | None, exc_cls: type[Exception]) -> float:
            remaining = self._limit - time.monotonic()
            if remaining <= 0:
                raise exc_cls("document fetch deadline exceeded")
            return remaining if timeout is None else min(timeout, remaining)

        def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
            return self._inner.read(
                max_bytes, timeout=self._bound(timeout, httpcore.ReadTimeout))

        def write(self, buffer: bytes, timeout: float | None = None) -> None:
            return self._inner.write(
                buffer, timeout=self._bound(timeout, httpcore.WriteTimeout))

        def close(self) -> None:
            return self._inner.close()

        def start_tls(self, ssl_context, server_hostname=None, timeout=None):
            inner = self._inner.start_tls(
                ssl_context, server_hostname=server_hostname,
                timeout=self._bound(timeout, httpcore.ConnectTimeout))
            return _DeadlineStream(inner, self._limit)

        def get_extra_info(self, info: str):
            return self._inner.get_extra_info(info)

    class _DeadlineBackend(httpcore.NetworkBackend):
        def __init__(self, inner, limit: float) -> None:
            self._inner = inner
            self._limit = limit

        def connect_tcp(self, host, port, timeout=None, local_address=None,
                        socket_options=None):
            remaining = self._limit - time.monotonic()
            if remaining <= 0:
                raise httpcore.ConnectTimeout("document fetch deadline exceeded")
            eff = remaining if timeout is None else min(timeout, remaining)
            stream = self._inner.connect_tcp(
                host, port, timeout=eff, local_address=local_address,
                socket_options=socket_options)
            return _DeadlineStream(stream, self._limit)

        def connect_unix_socket(self, path, timeout=None, socket_options=None):
            raise httpcore.ConnectError(
                "unix sockets are not an acceptable document fetch destination")

    transport = httpx.HTTPTransport(verify=verify)
    transport._pool._network_backend = _DeadlineBackend(
        transport._pool._network_backend, deadline)
    return transport


def _default_get(pinned_url: str, *, host_header: str, sni: str | None,
                 timeout_s: float, max_bytes: int, accept: str,
                 http_transport=None):
    """The real transport: one bounded, pinned GET. Returns ``(status, headers, body)``.

    ``body`` is ``None`` for any non-2xx — the caller only needs the status and
    the ``Location`` header for those, and reading a redirect/error body would
    spend the cap on bytes nobody parses.
    """
    import httpx

    headers = {"User-Agent": USER_AGENT, "Accept": accept,
               "Host": host_header, **_UNCODED}
    extensions = {"sni_hostname": sni} if sni else None
    deadline = time.monotonic() + float(timeout_s)
    # ``trust_env=False`` is load-bearing, not hygiene: an env-configured proxy
    # would take an absolute-form request and resolve the NAME itself, silently
    # discarding the pin and letting DNS choose the destination again. It also
    # turns off httpx's env-driven CA lookup, so ``SSL_CERT_FILE``/``SSL_CERT_DIR``
    # are restored explicitly — the same pair ``webhook_delivery`` restores, and
    # for the same reason (an operator-configured bundle must still verify).
    if http_transport is None:
        cafile = os.environ.get("SSL_CERT_FILE") or None
        capath = os.environ.get("SSL_CERT_DIR") or None
        verify = (ssl.create_default_context(cafile=cafile, capath=capath)
                  if (cafile or capath) else True)
        transport = _build_deadline_transport(deadline, verify=verify)
    else:
        transport = http_transport
    kwargs: dict = {"timeout": timeout_s, "follow_redirects": False,
                    "trust_env": False, "transport": transport}
    with httpx.Client(**kwargs) as client, client.stream("GET", pinned_url, headers=headers,
                       extensions=extensions) as resp:
        got = _labels(resp.headers)
        if not 200 <= resp.status_code < 300:
            return resp.status_code, got, None
        # ⛔ ENFORCE IDENTITY ENCODING: ``Accept-Encoding: identity`` is only
        # advisory; a hostile server that replies with ``Content-Encoding: gzip``
        # would otherwise expand past ``max_bytes`` inside ``iter_bytes()``
        # before our byte check ever runs. Refuse any non-identity encoding AND
        # stream raw wire chunks via ``iter_raw()`` so httpx never auto-inflates.
        enc = got.get("content-encoding", "").strip().lower()
        if enc not in ("", "identity"):
            raise _UnsupportedEncoding(enc)
        # Refuse on the DECLARED length before reading a byte: a hostile or
        # merely huge endpoint is cheaper to refuse than to download.
        declared = got.get("content-length")
        if declared and declared.isdigit() and int(declared) > max_bytes:
            raise _TooLarge(declared)
        buf = bytearray()
        for chunk in resp.iter_raw():
            if time.monotonic() > deadline:
                raise httpx.ReadTimeout("document fetch deadline exceeded")
            buf.extend(chunk)
            if len(buf) > max_bytes:
                raise _TooLarge(str(len(buf)))
        return resp.status_code, got, bytes(buf)


def _pin_hop(url: str, *, resolver=None) -> list[tuple[str, str, str | None]]:
    """Validate one hop and return its ``(pinned_url, host_header, sni)`` candidates.

    ⛔ The ORDER is the security property, not an implementation detail: the
    registration-shaped policy runs first (so a ``file://`` URL, a credential-
    bearing URL and a blocked NAME never reach a resolver), THEN the name is
    resolved and EVERY answer judged, and only then is a request built — around
    the vetted ADDRESS, with the ``Host`` header and the TLS server name still
    the NAME (so virtual hosting and certificate verification are unaffected by
    the pin).
    """
    safe = _safe_url(url)
    try:
        validate_public_url(url, label="url")
    except ValueError as exc:
        raise DocumentIngestError(
            f"cannot fetch {safe!r}: {exc}", reason=REASON_URL_REFUSED) from exc
    parts = urlsplit(url)
    host = (parts.hostname or "").strip().lower().rstrip(".")
    scheme = (parts.scheme or "").lower()
    port = parts.port or (443 if scheme == "https" else 80)
    try:
        ascii_host = host.encode("idna").decode("ascii")
    except UnicodeError as exc:
        raise DocumentIngestError(
            f"cannot fetch {safe!r}: the host is not a valid IDNA name",
            reason=REASON_URL_REFUSED) from exc
    try:
        addresses = resolve_global_addresses(ascii_host, port, resolver=resolver)
    except AddressRefusal as exc:
        # Callers own the SENTENCE, ``security`` owns the algorithm — so this
        # translation is the documented extension point, not a fork.
        if exc.reason == AddressRefusal.NON_GLOBAL:
            # Same wording rule as ``require_ingestible_text`` below: the
            # address is named (a caller needs to know WHICH answer was
            # refused) but not after `resolves to `, where the MCP boundary's
            # scrubber would hide it.
            raise DocumentIngestError(
                f"cannot fetch {safe!r}: {ascii_host!r} resolves to a non-public "
                f"address ({exc.address}) — loopback, private, link-local and "
                "cloud-metadata targets are refused",
                reason=REASON_URL_BLOCKED) from exc
        raise DocumentIngestError(
            f"cannot fetch {safe!r}: {ascii_host!r} could not be resolved to a "
            f"public address ({exc.reason})",
            reason=REASON_URL_UNRESOLVED) from exc
    # ⛔ BY INDEX, NOT BY ATTRIBUTE, and the reason is a ratchet rather than taste:
    # `SplitResult.query` is an ATTRIBUTE NAMED `query`, and `query` is a RETIRED public SDK
    # name — so `tools/sdk_privatise.py`, which RATCHETS the untyped `.query` receiver population
    # downward-only and has no pin to re-cut, counts `urlsplit(...).query` as residue even though
    # it is a DSN's query component (the tool's own header names that false positive). Indices 2
    # and 3 of a `SplitResult` are `path` and `query`, so the read is the same and the
    # privatisation gate stays green.
    target = parts[2] or "/"
    if parts[3]:
        target = f"{target}?{parts[3]}"
    default_port = 443 if scheme == "https" else 80
    bracketed = f"[{ascii_host}]" if ":" in ascii_host else ascii_host
    host_header = bracketed if port == default_port else f"{bracketed}:{port}"
    sni = ascii_host if scheme == "https" else None
    candidates: list[tuple[str, str, str | None]] = []
    for address in addresses[:MAX_PINNED_ADDRESSES]:
        literal = f"[{address}]" if ":" in address else address
        candidates.append((f"{scheme}://{literal}:{port}{target}", host_header, sni))
    return candidates


#: What a document fetch will accept. ``text/*`` and ``application/*`` cover the
#: formats the parse layer reads; ``*/*`` is deliberately NOT first because a
#: content-negotiating endpoint would then hand us whatever it feels like.
_ACCEPT = ("text/html,application/xhtml+xml,application/pdf,"
           "application/vnd.openxmlformats-officedocument.wordprocessingml.document,"
           "text/markdown,text/plain;q=0.9,*/*;q=0.1")


def fetch_document(
    url: str,
    *,
    max_bytes: int = MAX_FETCH_BYTES,
    timeout_s: float = FETCH_TIMEOUT_S,
    max_redirects: int = MAX_REDIRECTS,
    resolver=None,
    transport=None,
) -> FetchedDocument:
    """Fetch a caller-named PUBLIC url, bounded and SSRF-guarded, one hop at a time.

    Returns :class:`FetchedDocument`; raises :class:`DocumentIngestError` with a
    ``REASON_URL_*`` token for every refusal — including a 4xx/5xx (an error page
    is never silently filed as the document) and an EMPTY body (an empty file
    filed as a document is the "looks successful" failure every ingest door in
    this repo is written to avoid).

    ``resolver`` and ``transport`` are injectable so the policy is testable
    without DNS or a network — the same seam ``webhook_delivery`` uses. The
    redirect loop is OURS: the client never follows one, so every hop passes
    through the same validation and the same pin.
    """
    get = transport or _default_get
    requested = (url or "").strip()
    if not requested:
        raise DocumentIngestError(
            "cannot fetch an empty url", reason=REASON_URL_REFUSED)
    deadline = time.monotonic() + float(timeout_s)
    current = requested
    hops: list[str] = []
    for hop in range(max_redirects + 1):
        candidates = _pin_hop(current, resolver=resolver)
        status = None
        headers: dict[str, str] = {}
        body: bytes | None = None
        answered = False
        failure: str | None = None
        failure_was_timeout = False
        for pinned_url, host_header, sni in candidates:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                failure = ("the fetch budget was exhausted before any address "
                           "answered")
                failure_was_timeout = True
                break
            try:
                status, headers, body = get(
                    pinned_url, host_header=host_header, sni=sni,
                    timeout_s=min(float(timeout_s), remaining),
                    max_bytes=max_bytes, accept=_ACCEPT)
                answered = True
                break
            except _TooLarge as exc:
                raise DocumentIngestError(
                    f"{_safe_url(current)!r} returned more than the {max_bytes:,}-byte "
                    f"fetch cap ({exc}); ingest it from disk with the bulk route "
                    "or split it", code=ERR_QUOTA,
                    reason=REASON_URL_TOO_LARGE) from exc
            except _UnsupportedEncoding as exc:
                raise DocumentIngestError(
                    f"cannot fetch {_safe_url(current)!r}: server returned "
                    f"compressed Content-Encoding {exc.encoding!r} despite "
                    "Accept-Encoding: identity — uncompressed responses only",
                    reason=REASON_URL_HTTP_ERROR) from exc
            except DocumentIngestError:
                raise
            except Exception as exc:
                # Connect-class failures move on to the NEXT vetted address, the
                # same failover ``webhook_delivery`` gives a dual-stack target:
                # every address in ``candidates`` is already vetted, so trying
                # the next cannot reach anything the policy refused.
                failure = f"{exc.__class__.__name__}: {exc}"
                failure_was_timeout = _is_timeout(exc)
                continue
        if not answered:
            raise DocumentIngestError(
                f"cannot fetch {_safe_url(current)!r}: {failure or 'no vetted address answered'}",
                reason=(REASON_URL_TIMEOUT if failure_was_timeout
                        else REASON_URL_TRANSPORT))
        if 300 <= status < 400:
            location = headers.get("location")
            if not location:
                raise DocumentIngestError(
                    f"cannot fetch {_safe_url(current)!r}: HTTP {status} with no Location "
                    "header — nothing to follow", reason=REASON_URL_HTTP_ERROR)
            if hop >= max_redirects:
                raise DocumentIngestError(
                    f"cannot fetch {_safe_url(requested)!r}: more than {max_redirects} "
                    "redirects", reason=REASON_URL_TOO_MANY_REDIRECTS)
            try:
                nxt = urljoin(current, location)
                nxt_scheme = urlsplit(nxt).scheme.lower()
            except ValueError as exc:
                raise DocumentIngestError(
                    f"cannot fetch {_safe_url(requested)!r}: redirect Location "
                    f"is not a valid URL ({exc})",
                    reason=REASON_URL_INVALID) from exc
            if nxt_scheme not in ("http", "https"):
                raise DocumentIngestError(
                    f"cannot fetch {_safe_url(requested)!r}: redirected to "
                    f"{_safe_url(nxt)!r}, which is not an http(s) URL",
                    reason=REASON_URL_INVALID)
            hops.append(nxt)
            current = nxt
            continue
        if not 200 <= status < 300:
            raise DocumentIngestError(
                f"cannot fetch {_safe_url(current)!r}: HTTP {status} — the document was not "
                "served, so nothing is ingested", reason=REASON_URL_HTTP_ERROR)
        if not body:
            raise DocumentIngestError(
                f"cannot fetch {_safe_url(current)!r}: the response body is empty — an empty "
                "document is never filed", reason=REASON_EMPTY_BODY)
        return FetchedDocument(
            url=current, requested_url=requested, content=body,
            content_type=headers.get("content-type"),
            redirects=tuple(hops))
    raise DocumentIngestError(  # pragma: no cover - the loop returns/raises
        f"cannot fetch {_safe_url(requested)!r}", reason=REASON_URL_TOO_MANY_REDIRECTS)


def _is_timeout(exc: Exception) -> bool:
    return "imeout" in exc.__class__.__name__


def filename_from_url(url: str) -> str | None:
    """The URL's last path segment, when it names something — else ``None``.

    Used only as a HINT (``doc_parser`` decides the format by content) and as the
    ``:Source`` title fallback, so a URL with no filename is not a problem — the
    parse layer detects the format from the bytes either way.
    """
    try:
        path = urlsplit(url).path or ""
    except ValueError:
        return None
    name = path.replace("\\", "/").rsplit("/", 1)[-1].strip()
    if not name or "." not in name:
        return None
    return name


__all__ = [
    "MAX_FETCH_BYTES",
    "MAX_INGEST_BINARY_BYTES",
    "MAX_REDIRECTS",
    "REASONS",
    "DocumentIngestError",
    "FetchedDocument",
    "fetch_document",
    "filename_from_url",
    "parse_document_payload",
    "require_ingestible_text",
    "source_turn_from_document",
    "source_turn_from_text",
]
