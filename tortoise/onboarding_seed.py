"""Optional website-URL seed for the onboarding Business Spine (#16989).

Fetches a user-supplied public website (plus optional extra URLs) through the
repo's ONE SSRF-guarded fetch (:func:`tortoise.document_ingest.fetch_document`),
extracts readable text with stdlib ``html.parser``, and feeds each page into
the existing ingestion/extraction pipeline (``TortoiseSDK.ingest_knowledge``).
Every seeded entity is linked back to its fetched ``:Source`` so Business Spine
cards carry real provenance.

What this module owns: the page selection, HTML-to-text cleaning, the bounds,
and the preview summary. What it does NOT own: URL safety (``security`` /
``document_ingest``), extraction prompts (``#16175`` / ``extractor_v2``), or
graph write mechanics (the SDK's own ingest path).
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urljoin, urlsplit, urlunsplit

from . import document_ingest as _document_ingest
from .security import validate_public_url

DEFAULT_MAX_PAGES = 5
MAX_PAGES = 10
DEFAULT_TIME_BUDGET_S = 15.0
MAX_PAGE_TEXT_CHARS = 24_000
MAX_SEED_URL_LEN = 2048
MAX_PREVIEW_ENTITIES = 25
SPINE_PATH = "/map/spine"

ERR_INVALID_URL = "invalid_url"
ERR_BLOCKED_URL = "blocked_url"
ERR_FETCH_FAILED = "fetch_failed"

_BUCKET_KEYS = ("products", "segments", "pain_points", "features", "other")

_HIGH_SIGNAL_PATHS: dict[str, int] = {
    "pricing": 100,
    "price": 95,
    "product": 90,
    "products": 90,
    "features": 85,
    "feature": 85,
    "about": 75,
    "docs": 70,
    "documentation": 70,
    "customers": 65,
    "customer": 65,
    "solutions": 65,
    "solution": 65,
    "platform": 55,
    "use-cases": 55,
    "usecases": 55,
    "company": 45,
    "team": 40,
}
_EXCLUDED_LINK_WORDS = frozenset({
    "login", "logout", "signin", "sign-in", "signup", "sign-up", "register",
    "cart", "checkout", "account", "privacy", "terms", "legal", "cookies",
    "cookie",
})
_ASSET_EXTENSIONS = (
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".ico", ".css", ".js",
    ".mjs", ".json", ".xml", ".pdf", ".zip", ".gz", ".mp4", ".mp3", ".webm",
    ".woff", ".woff2", ".ttf", ".eot",
)
_SKIP_TAGS = frozenset({
    "script", "style", "noscript", "template", "svg", "nav", "footer",
    "aside",
})
_VOID_TAGS = frozenset({
    "area", "base", "br", "col", "embed", "hr", "img", "input", "link",
    "meta", "param", "source", "track", "wbr",
})
_BLOCK_TAGS = frozenset({
    "address", "article", "blockquote", "br", "dd", "div", "dl", "dt",
    "figcaption", "figure", "h1", "h2", "h3", "h4", "h5", "h6", "header",
    "hr", "li", "main", "ol", "p", "pre", "section", "table", "td", "th",
    "tr", "ul",
})


class OnboardingSeedError(ValueError):
    """A structured refusal from the website seed (code + HTTP status)."""

    def __init__(self, message: str, *, code: str, status_code: int = 422) -> None:
        super().__init__(message)
        self.message = message
        self.code = code
        self.status_code = status_code


@dataclass(frozen=True)
class ParsedPage:
    title: str
    text: str
    links: tuple[str, ...]


class _ReadableHTML(HTMLParser):
    """Collect visible text, title and links while dropping boilerplate."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._in_title = False
        self._title_parts: list[str] = []
        self._parts: list[str] = []
        self._href: str | None = None
        self._anchor_parts: list[str] = []
        self._raw_links: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        if tag == "title" and self._skip_depth == 0:
            self._in_title = True
            return
        if tag in _SKIP_TAGS:
            if tag not in _VOID_TAGS:
                self._skip_depth += 1
            return
        if self._skip_depth > 0:
            return
        if tag == "a":
            href = dict(attrs).get("href")
            if href:
                self._href = href
                self._anchor_parts = []
        if tag in _BLOCK_TAGS:
            self._parts.append("\n")

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        if self._skip_depth > 0:
            return
        if tag == "a":
            href = dict(attrs).get("href")
            if href:
                self._raw_links.append(href)
        elif tag in ("br", "hr"):
            self._parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag == "title":
            if self._in_title:
                self._in_title = False
            return
        if tag in _SKIP_TAGS:
            if self._skip_depth > 0:
                self._skip_depth -= 1
            return
        if self._skip_depth > 0:
            return
        if tag == "a":
            if self._href is not None:
                self._raw_links.append(self._href)
            self._href = None
            self._anchor_parts = []
        if tag in _BLOCK_TAGS:
            self._parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self._title_parts.append(data)
            return
        if self._skip_depth > 0:
            return
        self._parts.append(data)
        if self._href is not None:
            self._anchor_parts.append(data)

    @property
    def title(self) -> str:
        return _clean_text("".join(self._title_parts))

    @property
    def text(self) -> str:
        return _clean_text("".join(self._parts))

    @property
    def raw_links(self) -> tuple[str, ...]:
        return tuple(self._raw_links)


def _clean_text(raw: str, *, max_chars: int = MAX_PAGE_TEXT_CHARS) -> str:
    text = (raw or "").replace("\xa0", " ")
    lines: list[str] = []
    for line in text.splitlines():
        cleaned = re.sub(r"[ \t\r\f\v]+", " ", line).strip()
        if cleaned:
            lines.append(cleaned)
    joined = "\n".join(lines)
    if len(joined) > max_chars:
        cut = joined[:max_chars]
        joined = cut.rsplit("\n", 1)[0] or cut
    return joined


def _decode_html(content: bytes, content_type: str | None) -> str:
    charset = None
    if content_type:
        match = re.search(r"charset=[\"']?([A-Za-z0-9._-]+)", content_type, re.IGNORECASE)
        if match:
            charset = match.group(1)
    for encoding in (charset, "utf-8", "latin-1"):
        if not encoding:
            continue
        try:
            return content.decode(encoding)
        except (LookupError, UnicodeDecodeError):
            continue
    return content.decode("utf-8", errors="replace")


def _normalize_links(raw_links: tuple[str, ...], base_url: str) -> tuple[str, ...]:
    out: list[str] = []
    seen: set[str] = set()
    for raw in raw_links:
        href = raw.strip()
        if not href or href.startswith(("#", "javascript:", "mailto:", "tel:", "data:")):
            continue
        try:
            resolved = urljoin(base_url, href)
            parts = urlsplit(resolved)
        except ValueError:
            continue
        if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
            continue
        cleaned = urlunsplit((parts.scheme.lower(), parts.netloc, parts.path or "/", parts[3], ""))
        if cleaned not in seen:
            seen.add(cleaned)
            out.append(cleaned)
    return tuple(out)


def extract_readable_text(
    content: bytes, *, content_type: str | None = None, base_url: str = ""
) -> ParsedPage:
    """Bytes -> (title, clean text, resolved links), stdlib only."""
    if not content or not content.strip():
        return ParsedPage("", "", ())
    text_raw = _decode_html(content, content_type)
    looks_html = (
        "html" in (content_type or "").lower()
        or text_raw.lstrip()[:1] == "<"
        or "<html" in text_raw.lower()
        or "<body" in text_raw.lower()
    )
    if not looks_html:
        return ParsedPage("", _clean_text(text_raw), ())
    parser = _ReadableHTML()
    try:
        parser.feed(text_raw)
        parser.close()
    except Exception:
        # HTMLParser is forgiving; a malformed document must still yield text.
        return ParsedPage("", _clean_text(text_raw), ())
    return ParsedPage(
        parser.title,
        parser.text,
        _normalize_links(parser.raw_links, base_url),
    )


def _origin_of(url: str) -> tuple[str, str, int] | None:
    try:
        parts = urlsplit(url)
        scheme = parts.scheme.lower()
        host = (parts.hostname or "").lower().rstrip(".")
        port = parts.port or (443 if scheme == "https" else 80)
    except ValueError:
        return None
    if scheme not in ("http", "https") or not host:
        return None
    return scheme, host, port


def _url_key(url: str) -> str:
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return url.strip()
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower().rstrip(".")
    port = parts.port or (443 if scheme == "https" else 80)
    netloc = host if port in (80, 443) else f"{host}:{port}"
    path = (parts.path or "/").rstrip("/") or "/"
    return urlunsplit((scheme, netloc, path, parts[3], ""))


def _link_score(url: str) -> int:
    try:
        path = urlsplit(url).path or "/"
    except ValueError:
        return -1
    segments = [seg for seg in path.lower().split("/") if seg]
    best = 0
    for idx, seg in enumerate(segments):
        if seg in _EXCLUDED_LINK_WORDS:
            return -1
        weight = _HIGH_SIGNAL_PATHS.get(seg)
        if weight is not None:
            best = max(best, weight + max(0, 10 - idx))
    return best


def _select_candidate_links(
    links: tuple[str, ...], *, homepage_url: str, skip_keys: set[str]
) -> list[str]:
    origin = _origin_of(homepage_url)
    if origin is None:
        return []
    candidates: list[tuple[int, int, str]] = []
    for link in links:
        if _origin_of(link) != origin:
            continue
        key = _url_key(link)
        if key in skip_keys or key in {_url_key(c[2]) for c in candidates}:
            continue
        path = (urlsplit(link).path or "/").lower()
        if path.endswith(_ASSET_EXTENSIONS):
            continue
        score = _link_score(link)
        if score < 0:
            continue
        candidates.append((-score, len(path), link))
    candidates.sort()
    return [link for _, _, link in candidates]


def _classify_validation_message(message: str) -> str:
    low = (message or "").lower()
    if any(
        token in low
        for token in (
            "scheme", "parseable", "credentials", "no host", "invalid port",
            "outside 1-65535", "exceeds", "non-empty string",
        )
    ):
        return ERR_INVALID_URL
    return ERR_BLOCKED_URL


def validate_website_url(url: str) -> str:
    """Shape-validate a user-supplied website URL (SSRF policy reuse)."""
    if not isinstance(url, str) or not url.strip():
        raise OnboardingSeedError(
            "Enter a website URL that starts with http:// or https://.",
            code=ERR_INVALID_URL,
        )
    candidate = url.strip()
    if len(candidate) > MAX_SEED_URL_LEN:
        raise OnboardingSeedError(
            "That website URL is too long.", code=ERR_INVALID_URL
        )
    try:
        parts = urlsplit(candidate)
    except ValueError as exc:
        raise OnboardingSeedError(
            "That website URL is not valid.", code=ERR_INVALID_URL
        ) from exc
    if parts.scheme.lower() not in ("http", "https"):
        raise OnboardingSeedError(
            "Only http:// and https:// website URLs can be read.",
            code=ERR_INVALID_URL,
        )
    if not parts.hostname:
        raise OnboardingSeedError(
            "That website URL has no host.", code=ERR_INVALID_URL
        )
    try:
        validate_public_url(candidate, label="website url")
    except ValueError as exc:
        code = _classify_validation_message(str(exc))
        raise OnboardingSeedError(str(exc), code=code) from exc
    return candidate


def _code_for_ingest_error(exc: Exception) -> str:
    reason = getattr(exc, "reason", None)
    if reason == _document_ingest.REASON_URL_BLOCKED:
        return ERR_BLOCKED_URL
    if reason == _document_ingest.REASON_URL_REFUSED:
        return _classify_validation_message(str(exc))
    if reason == _document_ingest.REASON_URL_INVALID:
        return ERR_INVALID_URL
    return ERR_FETCH_FAILED


class _BudgetExhausted(Exception):
    pass


def _fetch_page(url: str, *, deadline: float, transport, resolver):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise _BudgetExhausted("time budget exhausted")
    try:
        return _document_ingest.fetch_document(
            url,
            timeout_s=min(_document_ingest.FETCH_TIMEOUT_S, remaining),
            resolver=resolver,
            transport=transport,
        )
    except _document_ingest.DocumentIngestError as exc:
        code = _code_for_ingest_error(exc)
        raise OnboardingSeedError(
            str(exc),
            code=code,
            status_code=422 if code in (ERR_INVALID_URL, ERR_BLOCKED_URL) else 502,
        ) from exc


def _page_title(parsed: ParsedPage, url: str) -> str:
    if parsed.title.strip():
        return parsed.title.strip()[:200]
    first_line = parsed.text.splitlines()[0].strip() if parsed.text else ""
    if first_line:
        return first_line[:120]
    try:
        return (urlsplit(url).hostname or url).strip()[:200]
    except ValueError:
        return url[:200]


def _entity_snapshot(sdk: Any) -> set[str]:
    rows = sdk._get_proj().g.ro_query(
        "MATCH (n) WHERE (n:Object OR n:Subject) AND coalesce(n.id, n.eventId) IS NOT NULL "
        "RETURN coalesce(n.id, n.eventId)",
    ).result_set
    return {str(r[0]) for r in rows if r and r[0]}


def _source_id(sdk: Any, source_url: str) -> str:
    rows = sdk._get_proj().g.ro_query(
        "MATCH (s:Source) WHERE s.url = $u OR s.canonicalUrl = $u OR s.id = $u "
        "RETURN coalesce(s.id, s.url) LIMIT 1",
        params={"u": source_url},
    ).result_set
    if rows and rows[0] and rows[0][0]:
        return str(rows[0][0])
    return source_url


def _entity_rows_for_source(sdk: Any, source_url: str) -> dict[str, tuple[list[str], dict]]:
    rows = sdk._get_proj().g.ro_query(
        "MATCH (s:Source) WHERE s.url = $u OR s.canonicalUrl = $u OR s.id = $u "
        "MATCH (s)-[:references]->(n) WHERE (n:Object OR n:Subject) "
        "RETURN coalesce(n.id, n.eventId) AS id, labels(n), properties(n) "
        "UNION "
        "MATCH (s:Source) WHERE s.url = $u OR s.canonicalUrl = $u OR s.id = $u "
        "MATCH (p:Point)-[:extractedFrom]->(s) "
        "MATCH (p)-[:aboutObject|aboutSubject]->(n) WHERE (n:Object OR n:Subject) "
        "RETURN coalesce(n.id, n.eventId) AS id, labels(n), properties(n)",
        params={"u": source_url},
    ).result_set
    out: dict[str, tuple[list[str], dict]] = {}
    for eid, labels, props in rows:
        if eid:
            out[str(eid)] = (list(labels or ()), dict(props or {}))
    return out


def _entity_rows_for_ids(sdk: Any, ids: set[str]) -> dict[str, tuple[list[str], dict]]:
    if not ids:
        return {}
    rows = sdk._get_proj().g.ro_query(
        "MATCH (n) WHERE coalesce(n.id, n.eventId) IN $ids "
        "AND (n:Object OR n:Subject) "
        "RETURN coalesce(n.id, n.eventId), labels(n), properties(n)",
        params={"ids": sorted(ids)},
    ).result_set
    out: dict[str, tuple[list[str], dict]] = {}
    for eid, labels, props in rows:
        if eid:
            out[str(eid)] = (list(labels or ()), dict(props or {}))
    return out


def _normalize_kind_token(kind: str | None) -> str:
    raw = str(kind or "").strip().lower()
    tail = raw.rsplit(":", 1)[-1]
    return re.sub(r"[^a-z0-9]+", "", tail)


def classify_entity_bucket(kind: str | None) -> str:
    """Map an entity kind to a calm Spine preview bucket."""
    token = _normalize_kind_token(kind)
    if any(part in token for part in ("feature", "capability")):
        return "features"
    if any(
        part in token
        for part in ("product", "valueproposition", "offer", "pricing")
    ):
        return "products"
    if any(
        part in token
        for part in (
            "customerproblem", "painpoint", "jobtobedone", "problem", "need",
            "opportunity", "requirement", "friction", "challenge",
        )
    ):
        return "pain_points"
    if any(
        part in token
        for part in (
            "customersegment", "segment", "market", "persona", "audience",
            "icp", "customer", "buyer", "account", "user",
        )
    ):
        return "segments"
    return "other"


def _entity_name(props: dict, entity_id: str) -> str:
    return str(
        props.get("name")
        or props.get("title")
        or props.get("content")
        or entity_id
    ).strip()


def _int_page_cap(max_pages: Any) -> int:
    try:
        value = int(max_pages)
    except (TypeError, ValueError):
        value = DEFAULT_MAX_PAGES
    return max(1, min(MAX_PAGES, value))


def seed_website_spine(
    *,
    sdk: Any,
    url: str,
    extra_urls: list[str] | str | None = None,
    max_pages: int = DEFAULT_MAX_PAGES,
    time_budget_s: float = DEFAULT_TIME_BUDGET_S,
    transport=None,
    resolver=None,
    stats_out: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Fetch + ingest a public website into the Business Spine, with provenance.

    ``sdk`` is a tenant-scoped ``TortoiseSDK`` (already opened by the caller).
    ``transport`` and ``resolver`` are injectable test seams forwarded to
    :func:`document_ingest.fetch_document`; production relies on its defaults.
    """
    primary = validate_website_url(url)
    cap = _int_page_cap(max_pages)
    raw_extras: list[str] = []
    if isinstance(extra_urls, str):
        raw_extras = [extra_urls]
    elif extra_urls:
        raw_extras = [str(item) for item in extra_urls]
    extras: list[str] = []
    seen_keys: set[str] = set()
    for raw in raw_extras:
        validated = validate_website_url(raw)
        key = _url_key(validated)
        if key in seen_keys:
            continue
        seen_keys.add(key)
        extras.append(validated)

    deadline = time.monotonic() + max(0.1, float(time_budget_s or DEFAULT_TIME_BUDGET_S))
    warnings: list[str] = []

    homepage = _fetch_page(primary, deadline=deadline, transport=transport, resolver=resolver)
    homepage_parsed = extract_readable_text(
        homepage.content,
        content_type=homepage.content_type,
        base_url=homepage.url,
    )
    if not homepage_parsed.text:
        raise OnboardingSeedError(
            "We could not read any text from that website.",
            code=ERR_FETCH_FAILED,
            status_code=502,
        )

    pages: list[tuple[Any, ParsedPage]] = [(homepage, homepage_parsed)]
    fetched_keys = {_url_key(primary), _url_key(homepage.url)}
    remaining_slots = cap - 1
    for extra in extras:
        if remaining_slots <= 0:
            break
        key = _url_key(extra)
        if key in fetched_keys:
            continue
        fetched_keys.add(key)
        try:
            fetched = _fetch_page(extra, deadline=deadline, transport=transport, resolver=resolver)
        except _BudgetExhausted:
            warnings.append("Stopped early because the website took too long to respond.")
            break
        except OnboardingSeedError as exc:
            warnings.append(f"Skipped {extra}: {exc.message}")
            continue
        parsed = extract_readable_text(
            fetched.content,
            content_type=fetched.content_type,
            base_url=fetched.url,
        )
        if not parsed.text:
            warnings.append(f"Skipped {extra}: no readable text.")
            continue
        pages.append((fetched, parsed))
        remaining_slots -= 1

    candidate_links = _select_candidate_links(
        homepage_parsed.links,
        homepage_url=homepage.url,
        skip_keys=fetched_keys,
    )
    for link in candidate_links:
        if remaining_slots <= 0:
            break
        key = _url_key(link)
        if key in fetched_keys:
            continue
        fetched_keys.add(key)
        try:
            fetched = _fetch_page(link, deadline=deadline, transport=transport, resolver=resolver)
        except _BudgetExhausted:
            warnings.append("Stopped early because the website took too long to respond.")
            break
        except OnboardingSeedError as exc:
            warnings.append(f"Skipped {link}: {exc.message}")
            continue
        parsed = extract_readable_text(
            fetched.content,
            content_type=fetched.content_type,
            base_url=fetched.url,
        )
        if not parsed.text:
            warnings.append(f"Skipped {link}: no readable text.")
            continue
        pages.append((fetched, parsed))
        remaining_slots -= 1

    seeded_pages: list[dict[str, str]] = []
    entities_by_id: dict[str, dict[str, Any]] = {}
    counts = {key: 0 for key in _BUCKET_KEYS}
    seen_sources: set[str] = set()
    written_entities: set[str] = set()
    written_pages = 0

    for fetched, parsed in pages:
        page_url = fetched.url
        title = _page_title(parsed, page_url)
        before = _entity_snapshot(sdk)
        try:
            receipt = sdk.ingest_knowledge(
                text=parsed.text,
                title=title,
                source_url=page_url,
                source_kind="website",
            )
        except ValueError as exc:
            warnings.append(f"Skipped {page_url}: {exc}")
            continue
        source_url = str(receipt.get("source_url") or page_url)
        source_id = _source_id(sdk, source_url)
        receipt_status = str(receipt.get("status") or "")
        if receipt_status != "skipped_already_processed":
            written_pages += 1
        seeded_title = str(receipt.get("title") or title)
        if source_url not in seen_sources:
            seen_sources.add(source_url)
            seeded_pages.append({
                "url": page_url,
                "title": seeded_title,
                "source_id": source_id,
            })
        status = receipt_status
        if status in ("stored_no_extractor", "failed", "stored_pending"):
            warnings.append(
                f"Saved {page_url} but could not map all of its details yet."
            )
        after = _entity_snapshot(sdk)
        new_ids = after - before
        written_entities.update(new_ids)
        rows = {**_entity_rows_for_source(sdk, source_url),
                **_entity_rows_for_ids(sdk, new_ids)}
        for eid, (labels, props) in rows.items():
            label = "Subject" if "Subject" in labels else "Object"
            try:
                sdk._link_source_to_entity(source_url, eid, label, "website")
            except Exception as exc:  # pragma: no cover - defensive provenance warning
                warnings.append(f"Could not link {eid} to its source: {exc}")
            if eid in entities_by_id:
                continue
            kind = str(
                props.get("objectKind")
                or props.get("subjectKind")
                or (labels[0] if labels else "")
            )
            bucket = classify_entity_bucket(kind)
            counts[bucket] += 1
            entities_by_id[eid] = {
                "id": eid,
                "name": _entity_name(props, eid),
                "kind": kind,
                "bucket": bucket,
                "source_url": source_url,
            }

    if not seeded_pages:
        message = warnings[0] if warnings else "Nothing could be read from that website."
        raise OnboardingSeedError(message, code=ERR_FETCH_FAILED, status_code=502)

    if stats_out is not None:
        stats_out["entities_written"] = len(written_entities)
        stats_out["pages_written"] = written_pages
    preview_entities = list(entities_by_id.values())[:MAX_PREVIEW_ENTITIES]
    counts_with_total = {**counts, "total_entities": sum(counts.values())}
    return {
        "seeded_pages": seeded_pages,
        "counts": counts_with_total,
        "entities": preview_entities,
        "warnings": warnings,
        "spine_path": SPINE_PATH,
    }


__all__ = [
    "DEFAULT_MAX_PAGES",
    "DEFAULT_TIME_BUDGET_S",
    "ERR_BLOCKED_URL",
    "ERR_FETCH_FAILED",
    "ERR_INVALID_URL",
    "MAX_PAGES",
    "MAX_PREVIEW_ENTITIES",
    "SPINE_PATH",
    "OnboardingSeedError",
    "ParsedPage",
    "classify_entity_bucket",
    "extract_readable_text",
    "seed_website_spine",
    "validate_website_url",
]
