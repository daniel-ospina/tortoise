"""The hosted multi-tenant error boundary (#16026).

A HOSTED customer's response must never carry a foreign exception's own text:
an upstream provider's URL, a `402 Payment Required` from a provider balance, a
`Key limit exceeded` from a reseller, a driver/database message, a filesystem
path, or the name of a server-side environment switch. Those describe how WE are
built and whose credit ran out — not anything the customer can act on — so they
fail closed behind a customer-safe sentence plus a quotable server reference.

Three precedents this module composes rather than re-invents:

* ``#15356`` — ``hosted_api._error_ref()`` (``err_<12hex>``): a ref the tenant can
  quote, logged server-side beside the full text so a report can be matched to
  the failure. This module OWNS the allocator now; ``hosted_api`` delegates.
* ``#15352`` — ``security.redact_for_publication(..., redact_paths=False)``: the
  one scrubber for credential shapes (vendor tokens, URI userinfo, signed
  object-store query params, the Telegram bot-token shape, the R2 endpoint). It
  is reused VERBATIM so there is no second regex table to drift.
* ``#2335 WI-2`` — ``sdk._capture_error_to_known_headline``: the curated
  capture-error vocabulary. Hosted reuses it instead of restating the headlines.

⛔ ONE NAMED DEPARTURE from "no server facts reach a tenant": the THREE curated
capture disclosures `sanitize_hosted_capture_warnings` preserves verbatim
(`sdk._CAPTURE_NO_PROVIDER_WARNING` and the two refused-retry notices). They are
owner-decided wording (#3892, #4258) whose job is to state the session's STATE out
loud — stored-not-extracted, replayed-not-retried — and two of them do that by
naming `TORTOISE_SESSION_EXTRACTOR=m2`, a switch the tenant cannot set. That is a
known, recorded exception, not an oversight: do not "tidy it away", and do not
apply "does it name a setting?" as the criterion for the next disclosure — the
criterion is whether a recorded ruling requires the receipt to say it.

⛔ SCOPE — hosted multi-tenant ONLY. Self-hosted, the local SDK, the eval lane,
stdio MCP and every ``SELFHOST_ORG_ID`` request keep the raw ``diagnostics`` and
unmapped passthrough the SDK contract promises (``#2335 WI-2``). This module is
never called from those paths, and nothing here changes what the SDK returns.

⛔ stdlib-only at import time. ``tortoise.security``, ``tortoise.sdk`` and
``tortoise.sentry`` are imported INSIDE the functions that need them: importing
``tortoise.sdk`` here would pull the engine into every caller (and an import
cycle back through ``hosted_api``).
"""

from __future__ import annotations

import contextlib
import hashlib
import logging
import re
import uuid
from typing import Any

_log = logging.getLogger("tortoise.hosted_errors")

#: The customer-safe replacement for an extraction failure we cannot explain in
#: the curated vocabulary. Names the two things the customer can DO (retry, or
#: quote the ref to support) and nothing about our internals.
_HOSTED_EXTRACTION_FALLBACK = (
    "Extraction could not be completed. Retry the capture — if this continues, "
    "contact support with reference {ref}."
)

#: The customer-safe replacement for a post-extraction step (an embed call, a
#: bookkeeping write) that failed. The capture itself succeeded, and saying so is
#: the point — the alternative is a customer re-capturing a session already stored.
_HOSTED_POST_STEP_FALLBACK = (
    "A post-extraction step did not complete ({ref}). Your session was still "
    "stored."
)


def error_ref() -> str:
    """A quotable reference for a tenant-facing refusal (``#15356``).

    ``err_`` so an id pasted into a support ticket reads as a server-side
    reference, not a key or a graph id.
    """
    return "err_" + uuid.uuid4().hex[:12]


def record_hosted_fault(
    *,
    surface: str,
    raw: object,
    org_id: str | None = None,
    session_id: str | None = None,
    extra_tags: dict[str, Any] | None = None,
    level: str = "error",
    ref: str | None = None,
    exc_info: bool = False,
    logger: logging.Logger | None = None,
) -> str:
    """Log + report ONE host-side fault and return the ref the customer sees.

    The scrubbed text goes to the log (and, best-effort, to Sentry) WITH the ref,
    the surface and the tenant — so the operator reading the customer's ``err_…``
    reaches the failure it describes. Nothing on this path can raise: a failure
    to record a fault must never become the customer's failure.

    ⛔ ORDER IS LOAD-BEARING: scrub BEFORE the ``[:500]`` truncation. Truncating a
    credential first can leave a recognisable PREFIX of it in the log, because the
    scrubber's patterns anchor on the token's own shape.
    """
    ref = ref or error_ref()
    scrubbed = _scrub(raw)
    log = logger or _log
    with contextlib.suppress(Exception):
        log.log(
            logging.ERROR if level == "error" else logging.WARNING,
            "hosted fault [%s] %s team=%r session=%r: %s",
            surface, ref, str(org_id or ""), str(session_id or ""), scrubbed,
            exc_info=exc_info,
        )
    with contextlib.suppress(Exception):
        from tortoise.sentry import capture_message_off_loop as _sentry_msg

        tags: dict[str, Any] = {
            "error_ref": ref,
            "surface": surface,
            "org_id": str(org_id or ""),
        }
        if session_id:
            tags["session_id"] = str(session_id)
        for key, value in (extra_tags or {}).items():
            if value is not None:
                tags[str(key)] = str(value)
        _sentry_msg(f"[{surface}] {ref}: {scrubbed[:500]}", level=level,
                    tags=tags)
    return ref


def _scrub(raw: object) -> str:
    """``raw`` as scrubbed, bounded text — never raising on an odd object."""
    try:
        text = raw if isinstance(raw, str) else str(raw)
    except Exception:  # noqa: BLE001, RUF100 — hostile __str__ is not our failure
        text = "<unrepresentable>"
    with contextlib.suppress(Exception):
        from tortoise.security import redact_for_publication

        text = redact_for_publication(text, redact_paths=False)
    return text[:500]


# ── internal-marker detection ────────────────────────────────────────────────
#
# One detector, shared by every surface that has to decide "is this text about
# US or about the customer?". It is a DENYLIST of shapes, and that is deliberate
# for a boundary that fails closed: a match means "replace with a curated
# message", and the curated message is always safe. The name of this function is
# the honest one — it detects MARKERS, it does not prove safety.
#
# ⛔ TWO CLASSES OF MARKER, because two questions get asked here.
#   * A CALLER'S OWN TEXT can legitimately carry a URL or a path they passed
#     in ("Source https://acme.example/doc does not exist", "no such file:
#     /tmp/report.csv"). Those surfaces pass
#     ``ignore_url_and_path_shapes=True`` so the URL itself is not disqualifying —
#     otherwise a hosted agent is told "server error, retry" for a typo it could
#     fix in one keystroke.
#   * OUR OWN text may carry the shapes below, and non-url substrings
#     (`Payment Required`, `Traceback`, a provider key name) are disqualifying
#     on EVERY surface, because no caller can produce them as their own input.

#: URL / filesystem / socket shapes. Infrastructure, but ALSO what a caller might
#: have handed us — see the note above.
_INFRA_URL_PATH_MARKERS: tuple[str, ...] = (
    "http://",
    "https://",
    "host=",
    "/app/",
    "/var/",
    "/tmp/",
    "localhost:",
    "127.0.0.1",
)

#: Server facts no hosted response may carry on ANY surface. Provider key names
#: and deployment switches are here because a misconfigured server must not
#: explain itself to a tenant; `Payment Required` / `Key limit exceeded` are the
#: provider's words for OUR credit, which is the exact class the customer must
#: never see. ⚠️ THREE curated capture disclosures are the named exception
#: (`_CAPTURE_NO_PROVIDER_WARNING`, `_CAPTURE_KEYLESS_UPGRADE_REFUSED_WARNING`,
#: `_CAPTURE_EXTRACTION_DISABLED_UPGRADE_REFUSED_WARNING`) — see
#: `sanitize_hosted_capture_warnings` and the module header.
_SERVER_FACT_MARKERS: tuple[str, ...] = (
    "DEEPSEEK_API_KEY",
    "OPENROUTER_API_KEY",
    "VENICE_API_KEY",
    "TORTOISE_EXTRACTOR_PROVIDER",
    "TORTOISE_SESSION_LLM_MOCK",
    "TORTOISE_INGEST_BASE_DIR",
    "Traceback",
    "Payment Required",
    "Key limit exceeded",
)

#: The SHAPE of a server switch / provider credential, so a switch this list has
#: never heard of (or one added tomorrow) is still caught: an enumeration of
#: names is what let `TORTOISE_ASK_PROVIDER` through (#16026 review).
_SERVER_SWITCH_RE = re.compile(r"\bTORTOISE_[A-Z0-9_]+\b")
_API_KEY_RE = re.compile(r"\b[A-Z][A-Z0-9_]*_API_KEY\b")

#: Whole-word exception class names — the plan's list, spelled out because a bare
#: class name need not carry the trailing colon (`redis`'s own
#: `str(ConnectionError)` is "Error 111 connecting to localhost:6379…"). The
#: `…Error`/`…Exception` half is matched as a WORD, so prose that merely mentions
#: a class is caught too — a customer-facing sentence has no business naming one.
_INTERNAL_EXCEPTION_NAMES: frozenset[str] = frozenset({
    "RuntimeError", "ValueError", "TypeError", "KeyError", "OSError",
    "ConnectionError", "TimeoutError", "HTTPError", "URLError",
    "HTTPStatusError", "OperationalError", "ResponseError", "RedisError",
    "ProtocolError", "PoolError", "ProgrammingError", "InterfaceError",
    "DatabaseError", "IntegrityError", "DataError", "ConnectError",
    "ReadTimeout", "WriteTimeout", "ConnectTimeout", "PoolTimeout",
    "RemoteProtocolError", "RequestError", "RequestException", "SSLError",
    "JSONDecodeError", "FileNotFoundError", "PermissionError", "AttributeError",
    "IndexError", "ImportError", "ModuleNotFoundError", "AssertionError",
    "gaierror",
})

#: ``TypeName: …`` — how every ``f"{type(exc).__name__}: {exc}"`` warning in the
#: capture path opens (``sdk.py``'s per-point/event/fold warnings). Anchored on
#: the colon so prose that merely mentions a class name is not swallowed.
_EXCEPTION_COLON_RE = re.compile(r"\b[A-Z][A-Za-z0-9]*(?:Error|Exception)\s*:")

#: Those names as one whole-word alternation.
_EXCEPTION_NAME_RE = re.compile(
    r"\b(?:" + "|".join(sorted(_INTERNAL_EXCEPTION_NAMES)) + r")\b")


def has_internal_error_markers(
    text: object,
    *,
    ignore_url_and_path_shapes: bool = False,
) -> bool:
    """True when ``text`` carries infrastructure/provider detail (#16026).

    Used by the surfaces that must PRESERVE a customer-actionable message (a
    ``GitHubFetchError`` on the customer's own token, a ``ValueError`` from SDK
    input validation) while still failing closed on one that describes our
    plumbing. See the note above: a hit is the only thing this proves.

    ``ignore_url_and_path_shapes`` is for those two surfaces: a caller's own URL
    or path is not evidence that the text is ours. The server PROMISES below
    (`Payment Required`, `Traceback`, a key name, a switch shape, an exception
    class name) still disqualify.
    """
    try:
        value = text if isinstance(text, str) else str(text)
    except Exception:  # noqa: BLE001, RUF100 — unrepresentable ⇒ internal
        return True
    if not value:
        return False
    for marker in _SERVER_FACT_MARKERS:
        if marker in value:
            return True
    if not ignore_url_and_path_shapes:
        for marker in _INFRA_URL_PATH_MARKERS:
            if marker in value:
                return True
    if _SERVER_SWITCH_RE.search(value) or _API_KEY_RE.search(value):
        return True
    return bool(_EXCEPTION_COLON_RE.search(value)
                or _EXCEPTION_NAME_RE.search(value))


#: The customer-safe sentence a hosted intake-status read falls back to when a
#: stored reason is not one of the curated shapes (a legacy raw row, or a row
#: written before the drain recorded CLASSES). The full text is in the server log.
_HOSTED_INTAKE_REASON_FALLBACK = (
    "capture processing failed — details are in the server log")

#: The curated class shape the drain records: ``code`` or ``code (status)``.
#: ⛔ ALLOWLIST, not a denylist (#14707 review F1/F3): a punctuation-free raw
#: message (e.g. "recording off for graph g_7") passes any character-shape
#: filter, so only shapes OUR writers produce are published and everything else
#: is the generic sentence.
_CURATED_INTAKE_REASON_RE = re.compile(
    r"^[a-z][a-z0-9_]{0,63}( \([0-9]{3}\))?$")
#: Fixed sentences written by our OWN non-fault writers (claim reclaim, slot
#: wait) — no exception text, so safe to publish verbatim.
_SAFE_INTAKE_REASON_SENTENCES = frozenset({
    "previous drain stopped before this item finished (claim reclaimed)",
})
_SLOT_WAIT_REASON_RE = re.compile(
    r"^no capture slot after [0-9]+ waits \([0-9.]+s each\)$")


def sanitize_hosted_intake_reason(raw: object) -> str | None:
    """The PUBLIC form of an intake row's ``last_error`` (#14707 review F1).

    ``GET /v1/sessions/{id}`` is the 202's advertised ``status_url`` and
    ``/health`` is unauthenticated, so neither may carry a raw exception
    message: the drain's own faults name a staged filesystem path, a graph id or
    a driver/provider message (#16026). The drain now records a curated CLASS
    (``code (status)``); this boundary publishes an ALLOWLISTED shape only — a
    curated class, one of our own fixed sentences, or the fallback — so a
    legacy/raw row is replaced rather than passed through.
    """
    if raw is None:
        return None
    try:
        text = raw if isinstance(raw, str) else str(raw)
    except Exception:  # noqa: BLE001, RUF100 — hostile __str__ is not our failure
        return _HOSTED_INTAKE_REASON_FALLBACK
    if not text:
        return text
    if (text == _HOSTED_INTAKE_REASON_FALLBACK
            or text in _SAFE_INTAKE_REASON_SENTENCES
            or _CURATED_INTAKE_REASON_RE.match(text)
            or _SLOT_WAIT_REASON_RE.match(text)):
        return text[:200]
    return _HOSTED_INTAKE_REASON_FALLBACK


# ── hosted capture: errors, warnings, the dashboard sub-line ─────────────────


def sanitize_hosted_capture_errors(
    raw_errors: list[str] | None,
    *,
    org_id: str | None = None,
    session_id: str | None = None,
    ref: str | None = None,
) -> tuple[list[str], list[str], str | None]:
    """The hosted capture receipt's ``(errors, diagnostics, error_ref)``.

    ``errors`` are the curated headlines: a raw error that matches the ``#2335``
    known vocabulary keeps its headline, and anything unmapped — which is where
    a provider's 402, a driver message or a URL would arrive — is replaced by ONE
    generic, ref-carrying sentence.

    ``diagnostics`` is ALWAYS ``[]`` here. The #2335 contract keeps the key (a
    consumer reading it must not see it disappear), but on a hosted multi-tenant
    response its raw strings are exactly what #16026 removes. The raw text goes
    to the log and Sentry instead, correlated by ``ref``.

    Returns ``([], [], None)`` for an empty input: no fault happened, so nothing
    is recorded and no ref is minted — a clean capture cannot carry a ref.
    """
    if not raw_errors:
        return [], [], None
    ref = ref or error_ref()
    from tortoise.sdk import _capture_error_to_known_headline

    record_hosted_fault(
        surface="capture_extraction",
        raw="\n".join(str(e) for e in raw_errors),
        org_id=org_id,
        session_id=session_id,
        level="warning",
        ref=ref,
    )
    safe: list[str] = []
    seen: set[str] = set()
    for raw in raw_errors:
        headline = _capture_error_to_known_headline(str(raw))
        text = (headline if headline is not None
                else _HOSTED_EXTRACTION_FALLBACK.format(ref=ref))
        if text not in seen:
            seen.add(text)
            safe.append(text)
    return safe, [], ref


def sanitize_hosted_capture_warnings(
    raw_warnings: list[str] | None,
    *,
    org_id: str | None = None,
    session_id: str | None = None,
    ref: str | None = None,
) -> tuple[list[str], str | None]:
    """The hosted capture receipt's ``(warnings, error_ref)``.

    Curated, customer-actionable warnings pass through UNCHANGED. The two things
    that do not: an exception-shaped warning (every ``TypeName: …`` the capture
    tail appends) and one that names our infrastructure — those are logged with a
    ref and replaced by one sentence that says the capture itself succeeded.

    ⛔ The THREE curated disclosures are checked FIRST and preserved verbatim
    (``#3892`` for the keyless notice and its refused-retry sibling, ``#4258`` for
    the extraction-disabled one). They deliberately name a lever — the provider
    keys the deployment should set, and (for the two refused-retry notices) the
    ``TORTOISE_SESSION_EXTRACTOR=m2`` lane — so the switch-shape marker below would
    otherwise eat the one warning whose whole job is to say what state the session
    is in. The marker scan runs on curated warnings too, which is why that check
    must be an EQUALITY test: a sentence that merely EMBEDS one of these plus our
    internals must not ride through (the mirror of the "never a contains" rule that
    keeps a paraphrase from smuggling text past the marker).

    Returns the (possibly empty) ref of a warning fault as its second element, so
    the receipt can publish it beside its errors.
    """
    if not raw_warnings:
        return [], None
    from tortoise.sdk import (
        _CAPTURE_EXTRACTION_DISABLED_UPGRADE_REFUSED_WARNING,
        _CAPTURE_KEYLESS_UPGRADE_REFUSED_WARNING,
        _CAPTURE_NO_PROVIDER_WARNING,
    )

    #: The curated disclosures preserved verbatim by an EQUALITY test.
    #:
    #: ⛔ NOT because "the setting is one the customer can change" — on a hosted
    #: surface none of the three levers is the tenant's to pull. They are preserved
    #: because a RECORDED RULING requires the receipt to state the session's state
    #: out loud: "#3892" — the keyless capture is stored and not extracted, and the
    #: keys to configure are named so the state is actionable at all; its
    #: refused-retry sibling (the replay-disclosure branch in
    #: `hosted_api._capture_session_impl`, which cites `#3892 / #4007`) says it was
    #: NOT re-attempted and why; and "#4258" says extraction was turned OFF by the
    #: team.
    #: Two of them therefore name `TORTOISE_SESSION_EXTRACTOR=m2`, a deployment
    #: switch — the module header records that as the one named departure. That the
    #: sentence then tells a TENANT to unset it (a lever only the operator holds) is
    #: #16114: the wording is owner-decided, so it is not this module's to rewrite.
    #:
    #: The `TORTOISE_*` SHAPE exists to catch an UNWORDED leak; these three are
    #: worded, and equality-matching them is what keeps a sentence that merely
    #: EMBEDS one of them (plus our internals) from being preserved too.
    _preserved = (
        _CAPTURE_NO_PROVIDER_WARNING,
        _CAPTURE_KEYLESS_UPGRADE_REFUSED_WARNING,
        _CAPTURE_EXTRACTION_DISABLED_UPGRADE_REFUSED_WARNING,
    )

    ref_out = ref
    faulted = False
    safe: list[str] = []
    seen: set[str] = set()
    for raw in raw_warnings:
        text = str(raw)
        if text in _preserved:
            keep = text
        elif (text.startswith("S5 embed execution failed:")
                or text.startswith("capture_ok state write failed:")
                or has_internal_error_markers(text)):
            if ref_out is None:
                ref_out = error_ref()
            faulted = True
            record_hosted_fault(
                surface="capture_warning",
                raw=text,
                org_id=org_id,
                session_id=session_id,
                level="warning",
                ref=ref_out,
            )
            keep = _HOSTED_POST_STEP_FALLBACK.format(ref=ref_out)
        else:
            keep = text
        if keep not in seen:
            seen.add(keep)
            safe.append(keep)
    return safe, (ref_out if faulted else None)


def sanitize_hosted_capture_stats(
    stats: object,
    *,
    org_id: str | None = None,
    session_id: str | None = None,
    ref: str | None = None,
) -> tuple[object, str | None]:
    """``(stats, ref)`` with any RAW exception copy inside it replaced.

    ⛔ The receipt copies extractor telemetry verbatim (`"stats":
    meta.get("stats")`), and one stage folds a raw `TypeName: …` into it on the
    same failure the receipt's `errors` are sanitized for: the partial-gap-fill
    stage records `gap_fill_stats["error"] = f"{type(e).__name__}: {e}"`
    (`extractor_v2.run_partial_gap_fill`) and it rides
    `stats.partial_gap_fill.error` onto the response. So sanitizing `errors`,
    `warnings` and `diagnostics` is not enough — the boundary has to reach the
    one nested field the telemetry carries a foreign message in (#16026 review
    cycle 1, P1).

    Returns the object UNCHANGED when there is nothing to sanitize (so a clean
    receipt's `stats` is the extractor's own object, byte-identical), and the
    ref only when something was actually replaced.
    """
    if not isinstance(stats, dict) or not stats:
        return stats, None
    ref_out = ref
    out: dict | None = None
    for key, value in stats.items():
        if not isinstance(value, dict):
            continue
        # ONE mutable copy per stats block, carried across subkeys: replacing
        # `error` and then rebuilding from the ORIGINAL `value` for
        # `sourcing_check_error` restored the raw text of the first key.
        inner: dict | None = None
        for sub in ("error", "errors", "sourcing_check_error",
                    "retry_failed"):
            raw = value.get(sub)
            texts = ([raw] if isinstance(raw, str)
                     else [x for x in raw if isinstance(x, str)]
                     if isinstance(raw, (list, tuple)) else [])
            if not texts:
                continue
            if not any(has_internal_error_markers(t) for t in texts):
                continue
            if ref_out is None:
                ref_out = error_ref()
            for text in texts:
                record_hosted_fault(
                    surface="capture_stats",
                    raw=text,
                    org_id=org_id,
                    session_id=session_id,
                    level="warning",
                    ref=ref_out,
                )
            if out is None:
                out = dict(stats)
            if inner is None:
                inner = dict(value)
            replacement = _HOSTED_POST_STEP_FALLBACK.format(ref=ref_out)
            inner[sub] = (replacement if isinstance(raw, str)
                          else [replacement])
        if inner is not None:
            out[key] = inner
    if out is None:
        return stats, None
    return out, ref_out


def hosted_capture_last_error(
    safe_errors: list[str] | None,
    skipped: int,
    *,
    error_ref: str | None = None,
) -> str:
    """The per-harness ``session_capture_last_error_<harness>`` sub-line.

    The dashboard (``captureStatus.js``) renders this string directly, so it is a
    PUBLIC surface by another route: it is built from the SANITIZED errors and
    never from the raw ones (``#3520`` reads the same outcome the receipt does, so
    one fact still reaches both surfaces).

    ``skipped`` is the post-write-verification shortfall — nothing raised, but a
    capture that claims a point it cannot find is not "ok".
    """
    parts: list[str] = []
    safe_errors = list(safe_errors or [])
    if safe_errors:
        first = str(safe_errors[0])
        rest = len(safe_errors) - 1
        parts.append(first if rest <= 0 else f"{first} (+{rest} more)")
    if skipped:
        parts.append(
            f"{skipped} extracted point(s) missing from the graph post-write")
    detail = "; ".join(parts) or "extraction did not complete"
    if error_ref:
        detail = f"{detail} (ref: {error_ref})"
    return f"session stored, extraction failed — {detail}"


# ── hosted batches / async jobs ──────────────────────────────────────────────

#: Refs already minted for a batch-item reason, so a POLL does not mint a new one
#: on every read (#16026 review): the status endpoint is polled continuously, and
#: a fresh ref per poll means a fresh WARNING + Sentry event per poll for one
#: unchanged failure, plus a different ref in every response body for the one
#: failure a support ticket would quote. Bounded; cleared wholesale when full
#: (a fault re-logged after a 4096-entry sweep is better than unbounded growth).
_BATCH_REASON_REFS: dict[str, str] = {}
_BATCH_REASON_REF_CAP = 4096


def _stable_ref(*parts: str) -> str:
    """A deterministic ``err_<12hex>`` for facts that are re-READ, not re-made."""
    digest = hashlib.sha256(
        "\x1f".join(parts).encode("utf-8", "replace")).hexdigest()
    return "err_" + digest[:12]


def sanitize_hosted_batch_reason(
    state: str | None,
    reason: str | None,
    *,
    org_id: str | None = None,
    batch_id: str | None = None,
    item_id: str | None = None,
) -> str:
    """One batch item's ``reason``, as a hosted customer may read it.

    A cancelled item's reason is the customer's own act, and the curated
    ``batch_ingest`` prefixes are the vocabulary the status surface promises. Any
    other text is a foreign exception's message (the runner records the indexer's
    own string), so it is logged with a ref and replaced.
    """
    text = str(reason or "")
    if not text:
        return ""
    if str(state or "") == "cancelled":
        return text
    from tortoise.batch_ingest import CURATED_ITEM_REASON_PREFIXES

    for prefix in CURATED_ITEM_REASON_PREFIXES:
        if text.startswith(prefix):
            return text
    # Deterministic per (batch, item, reason): this function runs on the READ
    # doors, which a customer polls, so the ref must not depend on how many times
    # the status has been read.
    key = "\x1f".join((str(batch_id or ""), str(item_id or ""),
                       str(state or ""), text))
    ref = _stable_ref(str(batch_id or ""), str(item_id or ""), text)
    if key not in _BATCH_REASON_REFS:
        if len(_BATCH_REASON_REFS) >= _BATCH_REASON_REF_CAP:
            _BATCH_REASON_REFS.clear()
        _BATCH_REASON_REFS[key] = ref
        record_hosted_fault(
            surface="batch_item_reason",
            raw=text,
            org_id=org_id,
            extra_tags={"batch_id": batch_id, "item_id": item_id},
            level="warning",
            ref=ref,
        )
    return (f"This document could not be processed ({ref}). Retry it — if this "
            f"continues, quote the reference when you report it.")


def sanitize_hosted_batch_body(
    org_id: str | None,
    batch_id: str | None,
    body: dict[str, Any],
) -> dict[str, Any]:
    """The batch status payload with every item ``reason`` sanitized.

    Returns a NEW body (and new item dicts): the shared ``status_body`` object is
    not ours to mutate — the same dict feeds server-side consumers.
    """
    items = body.get("items")
    if not isinstance(items, list):
        return body
    out = dict(body)
    safe_items: list[Any] = []
    for item in items:
        if not isinstance(item, dict):
            safe_items.append(item)
            continue
        entry = dict(item)
        if "reason" in entry:
            entry["reason"] = sanitize_hosted_batch_reason(
                entry.get("status"), entry.get("reason"),
                org_id=org_id, batch_id=batch_id,
                item_id=entry.get("item_id"))
        safe_items.append(entry)
    out["items"] = safe_items
    return out


def hosted_index_item_errors(
    errors: list[str] | None,
    *,
    org_id: str | None = None,
    job_id: str | None = None,
) -> list[str]:
    """A hosted index job's per-item ``errors``, as a customer may read them.

    ``github_indexer.index_repo`` records one entry per failed item, shaped
    ``f"{repo}#{n}: {e}"`` — the exception's own text, which on a graph or
    provider fault names our plumbing. The ONE entry a customer can act on is a
    quota refusal (the upgrade prompt), so that is the only shape kept; every
    other entry is logged against its own ref and replaced.

    Fail-closed by construction: "is this a quota refusal?" is a positive test
    over the words ``quota_refusal_payload`` OUR raise sites put in the message,
    so a message shape we have never seen is replaced rather than passed.
    ⛔ It must be the PROMPT vocabulary, not the word "quota": a `QuotaCheckError`
    reads "quota check failed: could not read plan table …", which this surface
    must sanitize, and a bare `"quota" in text` let it through verbatim
    (#16026 review cycle 1, P2).
    """
    if not errors:
        return []
    safe: list[str] = []
    for raw in errors:
        text = str(raw)
        if not has_internal_error_markers(text) and (
                "limit reached" in text or "Upgrade your plan" in text):
            safe.append(text)
            continue
        ref = record_hosted_fault(
            surface="index_item_error",
            raw=text,
            org_id=org_id,
            extra_tags={"job_id": job_id},
            level="warning",
        )
        safe.append(f"This item could not be indexed ({ref}). Retry the job — "
                    f"if this continues, quote the reference when you report it.")
    return safe


# ── hosted async index jobs ─────────────────────────────────────────────────


def hosted_job_failure(
    surface: str,
    exc: object,
    *,
    org_id: str | None = None,
    job_id: str | None = None,
    prefix: str | None = None,
) -> str:
    """The terminal ``error`` text a hosted index job may publish.

    ``prefix`` is OUR words for what failed (``"state persist failed"``); the
    exception's own text stays in the log and Sentry beside the ref, never on the
    job body a customer polls.
    """
    ref = record_hosted_fault(
        surface=surface,
        raw=exc,
        org_id=org_id,
        extra_tags={"job_id": job_id},
        exc_info=True,
    )
    if prefix:
        return f"{prefix} ({ref}). Quote the reference if you report this."
    return (f"Indexing could not be completed ({ref}). Retry the job — if this "
            f"continues, quote the reference when you report it.")
