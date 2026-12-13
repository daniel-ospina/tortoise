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
        from tortoise.sentry import capture_message as _sentry_msg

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

#: Substrings no hosted response may carry. Provider key names and deployment
#: switches are here because a misconfigured server must not explain itself to a
#: tenant; URLs, `host=`, `Traceback` and the filesystem roots are infrastructure;
#: `Payment Required` / `Key limit exceeded` are the provider's words for OUR
#: credit, which is the exact class the customer must never see.
_INTERNAL_SUBSTRINGS: tuple[str, ...] = (
    "http://",
    "https://",
    "DEEPSEEK_API_KEY",
    "OPENROUTER_API_KEY",
    "VENICE_API_KEY",
    "TORTOISE_EXTRACTOR_PROVIDER",
    "TORTOISE_SESSION_LLM_MOCK",
    "TORTOISE_INGEST_BASE_DIR",
    "host=",
    "Traceback",
    "Payment Required",
    "Key limit exceeded",
    "/app/",
    "/var/",
    "/tmp/",
)

#: Whole-word exception names that do NOT end in ``Error``/``Exception`` and so
#: are not covered by the generic shape below — timeouts, DNS, and the driver
#: classes whose names are the leak.
_INTERNAL_EXCEPTION_NAMES: frozenset[str] = frozenset({
    "ReadTimeout",
    "WriteTimeout",
    "ConnectTimeout",
    "PoolTimeout",
    "gaierror",
})

#: ``TypeName: …`` — how every ``f"{type(exc).__name__}: {exc}"`` warning in the
#: capture path opens (``sdk.py``'s per-point/event/fold warnings). Anchored on
#: the colon so prose that merely mentions a class name is not swallowed.
_EXCEPTION_COLON_RE = re.compile(r"\b[A-Z][A-Za-z0-9]*(?:Error|Exception)\s*:")

#: The bare class names listed by the contract that are not ``…Error``-shaped.
_EXCEPTION_NAME_RE = re.compile(
    r"\b(?:" + "|".join(sorted(_INTERNAL_EXCEPTION_NAMES)) + r")\b")


def has_internal_error_markers(text: object) -> bool:
    """True when ``text`` carries infrastructure/provider detail (#16026).

    Used by the surfaces that must PRESERVE a customer-actionable message (a
    ``GitHubFetchError`` on the customer's own token, a ``ValueError`` from SDK
    input validation) while still failing closed on one that describes our
    plumbing. See the note above: a hit is the only thing this proves.
    """
    try:
        value = text if isinstance(text, str) else str(text)
    except Exception:  # noqa: BLE001, RUF100 — unrepresentable ⇒ internal
        return True
    if not value:
        return False
    for marker in _INTERNAL_SUBSTRINGS:
        if marker in value:
            return True
    return bool(_EXCEPTION_COLON_RE.search(value)
                or _EXCEPTION_NAME_RE.search(value))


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

    ⛔ The keyless-capture notice is checked FIRST and preserved verbatim
    (``#3892``): it deliberately names the provider keys a customer may set, so
    the marker scan below would otherwise eat the one warning whose whole job is
    to tell them what to configure. The marker scan runs on curated warnings too,
    which is why that exact check must be an equality test — not a "contains".

    Returns the (possibly empty) ref of a warning fault as its second element, so
    the receipt can publish it beside its errors.
    """
    if not raw_warnings:
        return [], None
    from tortoise.sdk import _CAPTURE_NO_PROVIDER_WARNING

    ref_out = ref
    faulted = False
    safe: list[str] = []
    seen: set[str] = set()
    for raw in raw_warnings:
        text = str(raw)
        if text == _CAPTURE_NO_PROVIDER_WARNING:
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

#: The batch/item reasons a customer CAN act on. Exact prefixes from
#: ``batch_ingest.py``'s own vocabulary — a closed list on purpose, because the
#: alternative (scan for markers) fails open on the shapes we have not seen yet.
_BATCH_CURATED_REASON_PREFIXES: tuple[str, ...] = (
    "non-UTF-8",
    "refused before any read",
    "not a path under this team's document storage",
    "identical content already indexed",
    "content changed",
    "resumed after a process restart",
    "re-claimed by a retry pass",
    "gave up after",
    "could not be claimed",
    "could not be advanced",
    "retry ceiling",
    "lock-held",
    "index lock held",
    "retryable skip",
    "skipped by the indexer",
    "the indexer reported a failure",
    "the indexer reported a retryable failure",
)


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
    for prefix in _BATCH_CURATED_REASON_PREFIXES:
        if text.startswith(prefix):
            return text
    ref = record_hosted_fault(
        surface="batch_item_reason",
        raw=text,
        org_id=org_id,
        extra_tags={"batch_id": batch_id, "item_id": item_id},
        level="warning",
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

    Fail-closed by construction: "is this a quota refusal?" is a positive test,
    so a message shape we have never seen is replaced rather than passed.
    """
    if not errors:
        return []
    safe: list[str] = []
    for raw in errors:
        text = str(raw)
        if not has_internal_error_markers(text) and (
                "limit reached" in text
                or "Upgrade your plan" in text
                or "quota" in text.lower()):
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
