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
from contextlib import contextmanager
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urljoin, urlsplit, urlunsplit

from . import document_ingest as _document_ingest
from .security import validate_public_url

DEFAULT_MAX_PAGES = 5
MAX_PAGES = 10
MAX_FETCH_ATTEMPTS = 15
MAX_PARSED_LINKS = 2000
MAX_CANDIDATE_LINKS = 200
DEFAULT_TIME_BUDGET_S = 6.0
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
_OPAQUE_TAGS = frozenset({
    "script", "style", "noscript", "template", "svg",
})
_BOILERPLATE_TEXT_TAGS = frozenset({
    "nav", "footer", "aside",
})
_SKIP_TAGS = _OPAQUE_TAGS | _BOILERPLATE_TEXT_TAGS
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


@dataclass(frozen=True)
class CrawledPageRef:
    """The final URL of a crawled page — the raw body is never retained."""

    url: str


class _ReadableHTML(HTMLParser):
    """Collect visible text, title and links while dropping boilerplate text.

    Navigation links inside ``<nav>``, ``<footer>``, and ``<aside>`` are still
    collected for same-origin discovery (pricing, product, features, docs),
    while their chrome text is kept out of the extracted page body.
    """

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._opaque_depth = 0
        self._in_title = False
        self._title_parts: list[str] = []
        self._parts: list[str] = []
        self._skipped_parts: list[str] = []
        self._raw_links: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        if tag == "title" and self._skip_depth == 0:
            self._in_title = True
            return
        if tag in _SKIP_TAGS:
            if tag not in _VOID_TAGS:
                self._skip_depth += 1
                if tag in _OPAQUE_TAGS:
                    self._opaque_depth += 1
            return
        if tag == "a" and self._opaque_depth == 0:
            href = dict(attrs).get("href")
            if href and len(self._raw_links) < MAX_PARSED_LINKS:
                self._raw_links.append(href)
        if self._skip_depth > 0:
            return
        if tag in _BLOCK_TAGS:
            self._parts.append("\n")

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        if tag == "a" and self._opaque_depth == 0:
            href = dict(attrs).get("href")
            if href and len(self._raw_links) < MAX_PARSED_LINKS:
                self._raw_links.append(href)
            return
        if self._skip_depth > 0:
            return
        if tag in ("br", "hr"):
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
                if self._skip_depth == 0:
                    self._skipped_parts = []
            if tag in _OPAQUE_TAGS and self._opaque_depth > 0:
                self._opaque_depth -= 1
            return
        if self._skip_depth > 0:
            return
        if tag in _BLOCK_TAGS:
            self._parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self._title_parts.append(data)
            return
        if self._opaque_depth > 0:
            return
        if self._skip_depth > 0:
            self._skipped_parts.append(data)
            return
        self._parts.append(data)

    def close(self) -> None:
        # HTML5 auto-closes an unclosed skip tag at EOF; without this an
        # unterminated <nav>/<footer> drops every remaining visible word.
        if self._skip_depth > 0:
            self._parts.extend(self._skipped_parts)
            self._skipped_parts = []
            self._skip_depth = 0
            self._opaque_depth = 0
        super().close()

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
    if content.startswith((b"%PDF-", b"PK\x03\x04")) or b"\x00" in content[:1024]:
        return ParsedPage("", "", ())
    ctype = (content_type or "").split(";", 1)[0].strip().lower()
    text_raw = _decode_html(content, content_type)
    looks_html = (
        "html" in ctype
        or text_raw.lstrip()[:1] == "<"
        or "<html" in text_raw.lower()
        or "<body" in text_raw.lower()
    )
    if ctype and not (
        ctype.startswith("text/")
        or ctype in ("application/xhtml+xml", "application/xml")
        or looks_html
    ):
        return ParsedPage("", "", ())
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
    links: tuple[str, ...],
    *,
    homepage_url: str,
    skip_keys: set[str],
    deadline: float | None = None,
) -> list[str]:
    origin = _origin_of(homepage_url)
    if origin is None:
        return []
    seen = set(skip_keys)
    candidates: list[tuple[int, int, str]] = []
    for link in links:
        if deadline is not None and time.monotonic() > deadline:
            break
        if _origin_of(link) != origin:
            continue
        key = _url_key(link)
        if key in seen:
            continue
        seen.add(key)
        path = (urlsplit(link).path or "/").lower()
        if path.endswith(_ASSET_EXTENSIONS):
            continue
        score = _link_score(link)
        if score < 0:
            continue
        candidates.append((-score, len(path), link))
    candidates.sort()
    return [link for _, _, link in candidates][:MAX_CANDIDATE_LINKS]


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
        "WITH s "
        "MATCH (s)-[:references]->(n) WHERE (n:Object OR n:Subject) "
        "RETURN coalesce(n.id, n.eventId) AS id, labels(n), properties(n) "
        "UNION "
        "MATCH (s:Source) WHERE s.url = $u OR s.canonicalUrl = $u OR s.id = $u "
        "WITH s "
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


def _normalize_kind_token(kind: str | None) -> str:
    raw = str(kind or "").strip().lower()
    tail = raw.rsplit(":", 1)[-1]
    return re.sub(r"[^a-z0-9]+", "", tail)


_FEATURE_BUCKET_TOKENS = frozenset({
    "feature", "capability", "productfeature",
})
_PRODUCT_BUCKET_TOKENS = frozenset({
    "product", "valueproposition", "offer", "offering", "pricing",
    "pricingplan", "pricingtier",
})
_PAIN_POINT_BUCKET_TOKENS = frozenset({
    "customerproblem", "painpoint", "jobtobedone", "jtbd", "problem", "need",
    "customerneed", "opportunity", "requirement", "friction", "challenge",
})
_SEGMENT_BUCKET_TOKENS = frozenset({
    "customersegment", "segment", "market", "persona", "audience", "icp",
    "customer", "customerprofile", "buyer", "account", "user",
})


def classify_entity_bucket(kind: str | None) -> str:
    """Map an entity kind to a calm Spine preview bucket using exact tokens."""
    token = _normalize_kind_token(kind)
    if token in _FEATURE_BUCKET_TOKENS:
        return "features"
    if token in _PRODUCT_BUCKET_TOKENS:
        return "products"
    if token in _PAIN_POINT_BUCKET_TOKENS:
        return "pain_points"
    if token in _SEGMENT_BUCKET_TOKENS:
        return "segments"
    return "other"


@contextmanager
def _visibility_scope(visibility: Any):
    if visibility is None:
        yield
        return
    from .decision_readings import visibility_scope

    with visibility_scope(visibility):
        yield


def _admitter(visibility: Any):
    if visibility is None:
        return None
    from .sense_making import _admit_node

    return lambda eid: _admit_node(visibility, eid)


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


_SAFE_WARNING_BY_CODE = {
    ERR_INVALID_URL: "Skipped one secondary link because its address was invalid.",
    ERR_BLOCKED_URL: "Skipped one secondary link because its address is not public.",
    ERR_FETCH_FAILED: "Skipped one secondary page because it could not be reached.",
}


def validate_seed_inputs(
    url: str,
    extra_urls: list[str] | str | None = None,
    max_pages: int = DEFAULT_MAX_PAGES,
) -> tuple[str, list[str], int]:
    """Validate primary + extra URLs and page cap before any I/O or SDK open."""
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
        if not raw.strip():
            continue
        validated = validate_website_url(raw)
        key = _url_key(validated)
        if key in seen_keys:
            continue
        seen_keys.add(key)
        extras.append(validated)
    return primary, extras, cap


def crawl_website_pages(
    *,
    url: str,
    extra_urls: list[str] | str | None = None,
    max_pages: int = DEFAULT_MAX_PAGES,
    time_budget_s: float = DEFAULT_TIME_BUDGET_S,
    transport=None,
    resolver=None,
) -> tuple[list[tuple[Any, ParsedPage]], list[str]]:
    """Bounded SSRF-safe crawl of public pages — pure HTTP I/O, no graph access."""
    primary, extras, cap = validate_seed_inputs(url, extra_urls, max_pages)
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

    pages: list[tuple[Any, ParsedPage]] = [
        (CrawledPageRef(url=homepage.url), homepage_parsed)
    ]
    fetched_keys = {_url_key(primary), _url_key(homepage.url)}
    remaining_slots = cap - 1
    max_attempts = min(MAX_FETCH_ATTEMPTS, max(cap * 2, cap + 2))
    attempts = 1

    for extra in extras:
        if remaining_slots <= 0 or attempts >= max_attempts:
            break
        key = _url_key(extra)
        if key in fetched_keys:
            continue
        fetched_keys.add(key)
        attempts += 1
        try:
            fetched = _fetch_page(extra, deadline=deadline, transport=transport, resolver=resolver)
        except _BudgetExhausted:
            warnings.append("Stopped early because the website took too long to respond.")
            break
        except OnboardingSeedError as exc:
            if exc.code == ERR_BLOCKED_URL:
                raise
            warnings.append(
                _SAFE_WARNING_BY_CODE.get(exc.code, _SAFE_WARNING_BY_CODE[ERR_FETCH_FAILED])
            )
            continue
        parsed = extract_readable_text(
            fetched.content,
            content_type=fetched.content_type,
            base_url=fetched.url,
        )
        if not parsed.text:
            warnings.append("Skipped one secondary page because it had no readable text.")
            continue
        pages.append((CrawledPageRef(url=fetched.url), parsed))
        remaining_slots -= 1

    candidate_links: list[str] = []
    if remaining_slots > 0 and attempts < max_attempts and time.monotonic() < deadline:
        candidate_links = _select_candidate_links(
            homepage_parsed.links,
            homepage_url=homepage.url,
            skip_keys=fetched_keys,
            deadline=deadline,
        )
    for link in candidate_links:
        if remaining_slots <= 0 or attempts >= max_attempts:
            break
        key = _url_key(link)
        if key in fetched_keys:
            continue
        fetched_keys.add(key)
        attempts += 1
        try:
            fetched = _fetch_page(link, deadline=deadline, transport=transport, resolver=resolver)
        except _BudgetExhausted:
            warnings.append("Stopped early because the website took too long to respond.")
            break
        except OnboardingSeedError as exc:
            warnings.append(
                _SAFE_WARNING_BY_CODE.get(exc.code, _SAFE_WARNING_BY_CODE[ERR_FETCH_FAILED])
            )
            continue
        parsed = extract_readable_text(
            fetched.content,
            content_type=fetched.content_type,
            base_url=fetched.url,
        )
        if not parsed.text:
            warnings.append("Skipped one secondary page because it had no readable text.")
            continue
        pages.append((CrawledPageRef(url=fetched.url), parsed))
        remaining_slots -= 1

    return pages, warnings


def merge_page_results(results: list[dict[str, Any]]) -> dict[str, Any]:
    """Merge per-page ingest previews into the single onboarding preview.

    Counts are derived from UNIQUE entity ids (never by summing per-page bucket
    counts): an entity linked to more than one page appears in every page
    result, so summing would count it once per page. The full per-page id→bucket
    map (``_entity_buckets``) is used when present because the preview
    ``entities`` list is capped at :data:`MAX_PREVIEW_ENTITIES` — deriving counts
    from the capped list alone undercounts pages with more entities than that.
    """
    seeded_pages: list[dict[str, str]] = []
    seen_sources: set[str] = set()
    entities_by_id: dict[str, dict[str, Any]] = {}
    entity_buckets: dict[str, str] = {}
    warnings: list[str] = []
    for result in results:
        for page in result.get("seeded_pages") or ():
            key = str(page.get("source_id") or page.get("url") or "")
            if key and key in seen_sources:
                continue
            if key:
                seen_sources.add(key)
            seeded_pages.append(page)
        page_buckets = result.get("_entity_buckets")
        if not isinstance(page_buckets, dict):
            page_buckets = {
                str(entity["id"]): str(entity.get("bucket") or "")
                for entity in (result.get("entities") or ())
                if entity.get("id")
            }
        for eid, bucket in page_buckets.items():
            entity_buckets.setdefault(str(eid), str(bucket))
        for entity in result.get("entities") or ():
            if entity.get("id"):
                entities_by_id.setdefault(entity["id"], entity)
        warnings.extend(str(w) for w in (result.get("warnings") or ()))
    counts = {key: 0 for key in _BUCKET_KEYS}
    for bucket in entity_buckets.values():
        if bucket in counts:
            counts[bucket] += 1
    return {
        "seeded_pages": seeded_pages,
        "counts": {**counts, "total_entities": len(entity_buckets)},
        "entities": list(entities_by_id.values())[:MAX_PREVIEW_ENTITIES],
        "warnings": list(dict.fromkeys(warnings)),
        "spine_path": SPINE_PATH,
    }


def ingest_crawled_pages(
    sdk: Any,
    pages: list[tuple[Any, ParsedPage]],
    *,
    initial_warnings: list[str] | None = None,
    visibility: Any = None,
    token_budget: int | None = None,
    on_usage=None,
    stats_out: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Ingest already-fetched pages via Tortoise's existing journaled pipeline."""
    warnings = list(initial_warnings or ())
    seeded_pages: list[dict[str, str]] = []
    entities_by_id: dict[str, dict[str, Any]] = {}
    counts = {key: 0 for key in _BUCKET_KEYS}
    seen_sources: set[str] = set()
    written_pages = 0
    admit = _admitter(visibility)

    for fetched, parsed in pages:
        page_url = fetched.url
        title = _page_title(parsed, page_url)
        try:
            with _visibility_scope(visibility):
                receipt = sdk._ingest_document_text(
                    parsed.text,
                    title=title,
                    source_url=page_url,
                    source_kind="website",
                    token_budget=token_budget,
                    on_usage=on_usage,
                )
        except OnboardingSeedError:
            raise
        # Page-level ingest refusals are ValueError subclasses (DocumentIngestError,
        # TabularIngestError, oversize text). Quota and infrastructure faults must
        # propagate so the job reports 402/500 instead of blaming the website.
        except ValueError:
            warnings.append("Skipped one page because it could not be ingested.")
            continue
        source_url = str(receipt.get("source_url") or page_url)
        try:
            source_id = _source_id(sdk, source_url)
        except Exception:
            source_id = source_url
            warnings.append(
                "Saved a page from your website, but could not verify its source."
            )
        receipt_status = str(receipt.get("status") or "")
        if receipt_status != "skipped_already_processed":
            written_pages += 1
            if stats_out is not None:
                stats_out["pages_written"] = written_pages
        seeded_title = str(receipt.get("title") or title)
        if source_url not in seen_sources:
            seen_sources.add(source_url)
            seeded_pages.append({
                "url": page_url,
                "title": seeded_title,
                "source_id": source_id,
            })
        if stats_out is not None:
            stats_out["points_written"] = int(stats_out.get("points_written") or 0) + int(
                receipt.get("points") or 0
            )
            stats_out["operators_written"] = int(
                stats_out.get("operators_written") or 0
            ) + int(receipt.get("operators") or 0)
            stats_out["entities_written"] = int(
                stats_out.get("entities_written") or 0
            ) + int(receipt.get("entities_written") or 0)
            if receipt.get("budget_exhausted"):
                stats_out["budget_exhausted"] = True
            if receipt.get("budget_unmeasured"):
                stats_out["budget_unmeasured"] = True
        if receipt_status in ("stored_no_extractor", "failed", "stored_pending"):
            warnings.append(
                "Saved a page from your website, but could not map all of its details yet."
            )
        # Durable provenance: read ONLY entities linked to THIS page's :Source
        # via the journaled ingest_knowledge pipeline (zero whole-graph scans,
        # zero unjournaled direct graph edges, zero race with other sessions).
        try:
            rows = _entity_rows_for_source(sdk, source_url)
        except Exception:
            warnings.append(
                "Saved a page from your website, but could not read back its mapped items yet."
            )
            rows = {}
        for eid, (labels, props) in rows.items():
            if admit is not None and not admit(eid):
                continue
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
        stats_out.setdefault("pages_written", written_pages)
        stats_out["entities_reported"] = len(entities_by_id)
    preview_entities = list(entities_by_id.values())[:MAX_PREVIEW_ENTITIES]
    counts_with_total = {**counts, "total_entities": sum(counts.values())}
    return {
        "seeded_pages": seeded_pages,
        "counts": counts_with_total,
        "entities": preview_entities,
        "warnings": warnings,
        "spine_path": SPINE_PATH,
        # Internal full id→bucket map consumed by `merge_page_results` so an
        # entity past the preview cap is still counted/matched exactly. Popped
        # at every public boundary (`seed_website_spine`, `merge_page_results`).
        "_entity_buckets": {
            eid: str(entity.get("bucket") or "")
            for eid, entity in entities_by_id.items()
        },
    }


def filter_preview_for_visibility(
    result: dict[str, Any] | None,
    visibility: Any,
    *,
    entity_buckets: dict[str, str] | None = None,
) -> dict[str, Any] | None:
    """Re-apply a poller's read-visibility policy to a stored seed preview."""
    if not result or visibility is None:
        return result
    admit = _admitter(visibility)
    all_entities = list(result.get("entities") or ())
    entities = [row for row in all_entities if admit(str(row.get("id") or ""))]
    preview_changed = len(entities) != len(all_entities)
    counts = {key: 0 for key in _BUCKET_KEYS}
    if entity_buckets:
        hidden = False
        for eid, bucket in entity_buckets.items():
            if admit(str(eid)):
                if bucket in counts:
                    counts[bucket] += 1
            else:
                hidden = True
        if not preview_changed and not hidden:
            return result
    elif not preview_changed:
        return result
    else:
        for row in entities:
            bucket = row.get("bucket")
            if bucket in counts:
                counts[bucket] += 1
    counts["total_entities"] = sum(counts.values())
    return {**result, "entities": entities, "counts": counts}


def seed_website_spine(
    *,
    sdk: Any,
    url: str,
    extra_urls: list[str] | str | None = None,
    max_pages: int = DEFAULT_MAX_PAGES,
    time_budget_s: float = DEFAULT_TIME_BUDGET_S,
    transport=None,
    resolver=None,
    visibility: Any = None,
    stats_out: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Fetch + ingest a public website into the Business Spine, with provenance.

    ``sdk`` is a tenant-scoped ``TortoiseSDK`` (already opened by the caller).
    ``transport`` and ``resolver`` are injectable test seams forwarded to
    :func:`document_ingest.fetch_document`; production relies on its defaults.
    """
    pages, warnings = crawl_website_pages(
        url=url,
        extra_urls=extra_urls,
        max_pages=max_pages,
        time_budget_s=time_budget_s,
        transport=transport,
        resolver=resolver,
    )
    result = ingest_crawled_pages(
        sdk,
        pages,
        initial_warnings=warnings,
        visibility=visibility,
        stats_out=stats_out,
    )
    # `_entity_buckets` is internal to the per-page merge; never part of the
    # public preview shape.
    result.pop("_entity_buckets", None)
    return result


__all__ = [
    "DEFAULT_MAX_PAGES",
    "DEFAULT_TIME_BUDGET_S",
    "ERR_BLOCKED_URL",
    "ERR_FETCH_FAILED",
    "ERR_INVALID_URL",
    "MAX_CANDIDATE_LINKS",
    "MAX_FETCH_ATTEMPTS",
    "MAX_PAGES",
    "MAX_PARSED_LINKS",
    "MAX_PREVIEW_ENTITIES",
    "SPINE_PATH",
    "CrawledPageRef",
    "OnboardingSeedError",
    "ParsedPage",
    "classify_entity_bucket",
    "crawl_website_pages",
    "extract_readable_text",
    "filter_preview_for_visibility",
    "ingest_crawled_pages",
    "merge_page_results",
    "seed_website_spine",
    "validate_seed_inputs",
    "validate_website_url",
]
