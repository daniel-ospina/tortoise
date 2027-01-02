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
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urljoin, urlsplit, urlunsplit

from . import document_ingest as _document_ingest
from .admission import build_raw_source_index, verify_entity_in_source
from .product_identity import (
    analyze_products,
    deployment_variant_base,
    ownership_verdict,
    product_mention_in,
)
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

WEBSITE_CHANNEL_KIND = "marketing:channel"
PRODUCT_KIND = "product-strategy:product"
VALUE_PROPOSITION_KIND = "product-strategy:valueProposition"

_BUCKET_KEYS = ("products", "segments", "pain_points", "features", "other")

# Day-1 seeding prefers the homepage and product information; pricing stays a
# low-priority fallback so pricing tiers do not crowd out the core story.
_HIGH_SIGNAL_PATHS: dict[str, int] = {
    "product": 100,
    "products": 100,
    "features": 95,
    "feature": 95,
    "platform": 85,
    "use-cases": 80,
    "usecases": 80,
    "about": 75,
    "how-it-works": 75,
    "docs": 70,
    "documentation": 70,
    "solutions": 65,
    "solution": 65,
    "why": 65,
    "mission": 60,
    "vision": 60,
    "values": 55,
    "manifesto": 55,
    "customers": 55,
    "customer": 55,
    "brand": 50,
    "company": 45,
    "team": 40,
    "pricing": 30,
    "price": 28,
}
_EXCLUDED_LINK_WORDS = frozenset({
    "login", "logout", "signin", "sign-in", "signup", "sign-up", "register",
    "cart", "checkout", "account", "privacy", "terms", "legal", "cookies",
    "cookie", "dpa", "tos", "terms-of-service", "subprocessors", "gdpr",
    "security", "compliance", "imprint",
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
    quotes: tuple[str, ...] = ()
    meta_description: str = ""
    structured_text: str = ""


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
        self._md_parts: list[str] = []
        self._heading_level = 0
        self._heading_parts: list[str] = []
        self._meta_description = ""
        self._skipped_parts: list[str] = []
        self._quote_parts: list[str] = []
        self._quote_depth = 0
        self._raw_links: list[str] = []

    def _capture_meta(self, attrs: list[tuple[str, str | None]]) -> None:
        if self._meta_description:
            return
        attr_map = {str(k or "").lower(): str(v or "") for k, v in attrs}
        key = (attr_map.get("name") or attr_map.get("property") or "").strip().lower()
        if key in ("description", "og:description"):
            content = _clean_text(attr_map.get("content") or "", max_chars=500)
            if content:
                self._meta_description = content

    def _flush_heading(self) -> None:
        if not self._heading_level:
            return
        heading = _clean_text("".join(self._heading_parts), max_chars=500)
        if heading:
            self._md_parts.append(f"\n{'#' * self._heading_level} {heading}\n")
        self._heading_level = 0
        self._heading_parts = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        if tag == "meta":
            self._capture_meta(attrs)
            return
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
        if tag in ("blockquote", "q"):
            self._quote_depth += 1
        if tag in ("h1", "h2", "h3"):
            self._flush_heading()
            self._heading_level = int(tag[1])
            self._heading_parts = []
        elif tag in _BLOCK_TAGS:
            # Block boundaries close an unclosed heading so it cannot swallow
            # the rest of the page; <br> inside a heading is a word boundary.
            if tag == "br" and self._heading_level > 0:
                self._heading_parts.append(" ")
            else:
                if self._heading_level > 0:
                    self._flush_heading()
                if tag == "li":
                    self._md_parts.append("\n- ")
                else:
                    self._md_parts.append("\n")
        if tag in _BLOCK_TAGS:
            self._parts.append("\n")
            if self._quote_depth > 0:
                self._quote_parts.append("\n")

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        if tag == "meta":
            self._capture_meta(attrs)
            return
        if tag == "a" and self._opaque_depth == 0:
            href = dict(attrs).get("href")
            if href and len(self._raw_links) < MAX_PARSED_LINKS:
                self._raw_links.append(href)
            return
        if self._skip_depth > 0:
            return
        if tag in ("br", "hr"):
            self._parts.append("\n")
            if tag == "br" and self._heading_level > 0:
                self._heading_parts.append(" ")
            else:
                if self._heading_level > 0:
                    self._flush_heading()
                self._md_parts.append("\n")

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
        if tag in ("blockquote", "q") and self._quote_depth > 0:
            self._quote_depth -= 1
        if tag in ("h1", "h2", "h3") and self._heading_level == int(tag[1]):
            self._flush_heading()
        elif tag in _BLOCK_TAGS:
            if self._heading_level > 0:
                self._flush_heading()
            self._md_parts.append("\n")
        if tag in _BLOCK_TAGS:
            self._parts.append("\n")
            if self._quote_depth > 0:
                self._quote_parts.append("\n")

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
        if self._heading_level > 0:
            self._heading_parts.append(data)
        else:
            self._md_parts.append(data)
        if self._quote_depth > 0:
            self._quote_parts.append(data)

    def close(self) -> None:
        # HTML5 auto-closes an unclosed skip tag at EOF; without this an
        # unterminated <nav>/<footer> drops every remaining visible word.
        if self._skip_depth > 0:
            self._parts.extend(self._skipped_parts)
            self._md_parts.extend(self._skipped_parts)
            self._skipped_parts = []
            self._skip_depth = 0
            self._opaque_depth = 0
        self._flush_heading()
        super().close()

    @property
    def title(self) -> str:
        return _clean_text("".join(self._title_parts))

    @property
    def text(self) -> str:
        return _clean_text("".join(self._parts))

    @property
    def structured_text(self) -> str:
        return _clean_text("".join(self._md_parts))

    @property
    def meta_description(self) -> str:
        return self._meta_description

    @property
    def raw_links(self) -> tuple[str, ...]:
        return tuple(self._raw_links)

    @property
    def quotes(self) -> tuple[str, ...]:
        cleaned = _clean_text("".join(self._quote_parts))
        return tuple(line.strip() for line in cleaned.splitlines() if line.strip())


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
        parser.quotes,
        meta_description=parser.meta_description,
        structured_text=parser.structured_text,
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
})

# A customer logo wall names customers, not the segments the product targets.
_AUTO_EXCLUDED_ENTITY_TOKENS = frozenset({
    "customersegment", "segment", "customer", "customerprofile", "buyer",
    "account", "market", "persona", "audience", "icp",
    # Marketing discount/eligibility blurbs are not contracts; initial website
    # onboarding never auto-extracts customer agreements (#17068 indicator 3).
    "agreement", "contract", "dpa", "sla", "license",
})

# Owner decision (#17067, 22 Dec): initial website onboarding includes people
# with host-team evidence (linking a stated role) but never auto-extracts
# customers, named customer organizations, or testimonial authors.
_TEAM_PAGE_SEGMENTS = frozenset({
    "team", "our-team", "about", "about-us", "company", "leadership",
    "people", "founders", "management", "who-we-are",
})
_GENERIC_TITLE_WORDS = frozenset({
    "home", "welcome", "index", "homepage", "untitled", "page",
})
_CUSTOMER_CONTEXT_RE = re.compile(
    r"(?:\b(?:our|happy|existing|current|trusted)\s+(?:customers?|clients?)\b(?!\s+success\b)|"
    r"\btrusted\s+by\b|"
    r"\bis\s+our\s+(?:customer|client)\b(?!\s+success\b)|"
    r"\b(?:customers?|clients?)\s+(?:say|love|story|stories|testimonial|review|quote|case\s+study)\b|"
    r"\b(?:testimonials?|case\s+studies|partner\s+stories|reviews?|customers)\b)",
    re.IGNORECASE,
)
_TEAM_HEADING_RE = re.compile(
    r"^(?:meet\s+(?:the\s+|our\s+)?|our\s+|the\s+)?"
    r"(?:team|leadership|founders?|management|people|who\s+we\s+are)"
    r"(?:\s+(?:team|members?|page|overview))?:?$",
    re.IGNORECASE,
)
_LONG_QUOTE_RE = re.compile(r'["\u201c][^"\u201d]{24,}["\u201d]')
_REPORTING_VERB_RE = re.compile(
    r"\b(?:said|says|told|tells|explains?|explained|shares?|shared|"
    r"notes?|noted|adds?|added|comments?|commented|according to)\b",
    re.IGNORECASE,
)
_TEAM_CUE_RE = re.compile(
    r"\b(founded|co-?founded|founder|co-?founder|our team|on the team|"
    r"joined\s+[A-Z]|leads?\s+our|is our|our\s+(?:head|team|company|mission))\b",
    re.IGNORECASE,
)
_CUSTOMER_ROLE_WORDS = frozenset({
    "customer", "customers", "client", "clients", "buyer", "buyers", "user",
    "users", "prospect", "prospects", "supplier", "suppliers", "vendor",
    "vendors",
})
_HOST_TOKEN_IGNORED = frozenset({
    "the", "and", "www", "com", "net", "org", "inc", "llc", "ltd", "co",
    "corp", "corporation", "tools", "app", "apps", "cloud", "labs", "tech",
    "technologies", "technology", "company", "group", "solutions", "software",
    "platform", "services", "systems", "studio", "studios", "digital", "media",
    "global", "international", "ai",
})
_ROLE_TITLE_RE = re.compile(
    r"\b(?:co[\s-]?founder|founder|ceo|cto|coo|cfo|cpo|cmo|"
    r"chief\s+[a-z][a-z ]{1,30}?\s+officer|"
    r"(?:head|director|vp|vice\s+president|lead)\s+of\s+[a-z][a-z &/-]{1,30}|"
    r"(?:vice\s+president|vp)\s+[a-z][a-z &/-]{1,30}|"
    r"(?:senior\s+|staff\s+|lead\s+)?(?:product|engineering|design|marketing|"
    r"sales|operations|growth|people|finance|legal)\s+(?:manager|lead|director))\b",
    re.IGNORECASE,
)
_ROLE_WORD_RE = re.compile(
    r"\b(?:founder|co[\s-]?founder|ceo|cto|coo|cfo|cpo|cmo|chief|president|"
    r"vice\s+president|vp|head|director|manager|lead|principal|senior|staff|"
    r"engineer|developer|designer|scientist|analyst|architect|consultant|"
    r"specialist|coordinator|officer|executive|representative|recruiter|"
    r"accountant|counsel|owner|intern|administrator|strategist|producer|"
    r"editor|writer|marketer|partner)\b",
    re.IGNORECASE,
)


def _name_key(text: str | None) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(text or "").lower())


def _is_team_page(url: str) -> bool:
    try:
        path = urlsplit(url).path or "/"
    except ValueError:
        return False
    segments = [seg for seg in re.split(r"/+", path.lower()) if seg]
    return any(
        seg in _TEAM_PAGE_SEGMENTS
        or any(part in _TEAM_PAGE_SEGMENTS for part in re.split(r"[-_]", seg))
        for seg in segments
    )


def _host_tokens(*values: str | None) -> set[str]:
    tokens: set[str] = set()
    for value in values:
        for tok in re.split(r"[^a-z0-9]+", str(value or "").lower()):
            if len(tok) >= 3 and tok not in _HOST_TOKEN_IGNORED:
                tokens.add(tok)
    return tokens


def _company_words(company: str) -> set[str]:
    return {
        word
        for word in re.split(r"[^a-z0-9]+", str(company or "").lower())
        if word and word not in _HOST_TOKEN_IGNORED
    }


def _looks_like_role(candidate: str) -> bool:
    """A role phrase names a job title, not just a capitalized company name."""
    words = candidate.split()
    if not (1 <= len(words) <= 10):
        return False
    if candidate.endswith((".", "!", "?")):
        return False
    if not _ROLE_WORD_RE.search(candidate):
        return False
    connectors = {"of", "and", "&", "for", "the", "in", "at"}
    return all(
        word.lower() in connectors or not word[0].islower()
        for word in words
    )


@dataclass
class _LineEvidence:
    role: str = ""
    quote_marked: bool = False
    customer_context: bool = False
    dash_byline: bool = False
    external: bool = False
    host_affiliation: bool = False


def _line_evidence(
    line: str, person_name: str, host_tokens: set[str]
) -> _LineEvidence:
    """Classify one line that names a person (role and testimony signals)."""
    low = line.lower()
    pos = low.find(person_name.lower())
    if pos < 0:
        return _LineEvidence()
    before = line[:pos].rstrip()
    raw_after = line[pos + len(person_name):]
    after = raw_after.strip(" \t,|:;\u2013\u2014-")
    evidence = _LineEvidence(
        customer_context=bool(_CUSTOMER_CONTEXT_RE.search(line)),
        dash_byline=bool(before and not before.strip("\u2014\u2013 \t")),
    )
    if re.search(r'["\u201d\u2019\']\s*[\u2014\u2013-]\s*$', before):
        evidence.quote_marked = True
    if re.search(r'["\u201d]', before):
        evidence.quote_marked = True
    if _REPORTING_VERB_RE.search(raw_after):
        # "Name, VP of Operations, said ..." is a customer quote.
        evidence.quote_marked = True
    role = ""
    if after:
        candidate = re.split(r"[;|(,]|\s+(?:at|@)\s+", after, maxsplit=1)[0]
        candidate = candidate.strip(" \t,\u2013\u2014-")
        candidate = re.sub(r"[.!?]+$", "", candidate).strip()
        candidate_words = set(re.findall(r"[a-z]+", candidate.lower()))
        if candidate_words and candidate_words <= _CUSTOMER_ROLE_WORDS:
            role = ""
        elif candidate:
            if _looks_like_role(candidate):
                role = candidate[:120]
            else:
                found_role = _ROLE_TITLE_RE.search(candidate)
                if found_role and _looks_like_role(found_role.group(0)):
                    role = found_role.group(0).strip()[:120]
            role = re.sub(r"\s+(?:and|of|for|the|&)\s*$", "", role, flags=re.IGNORECASE)
    for aff in re.finditer(
        r"(?:\bat\s+|\b@\s*)([A-Z][\w.&'\-]*(?:\s+[A-Z][\w.&'\-]*){0,3})",
        raw_after,
    ):
        company = aff.group(1)
        if _looks_like_role(company):
            continue
        company_words = _company_words(company)
        if not company_words or company_words <= _CUSTOMER_ROLE_WORDS:
            continue
        if company_words <= host_tokens:
            evidence.host_affiliation = True
        else:
            evidence.external = True
            break
    if not role:
        match = _ROLE_TITLE_RE.search(line)
        if match and match.start() < pos and _looks_like_role(match.group(0)):
            role = match.group(0).strip()[:80]
    evidence.role = role
    return evidence


def _role_only_line(text: str) -> str:
    """A standalone title line (team card next line), never a name+comma."""
    line = str(text or "").strip(" \t,.;|\u2013\u2014-")
    if not line or "," in line:
        return ""
    if _looks_like_role(line):
        return line[:120]
    return ""


def _next_role(lines: list[str], index: int, quoted_lines: set[str]) -> str:
    for nxt in lines[index + 1:]:
        if not nxt.strip():
            continue
        if nxt.strip().lower() in quoted_lines:
            return ""
        return _role_only_line(nxt)
    return ""


def _host_team_evidence(
    page_entries: list[dict[str, Any]], person_name: str, host_tokens: set[str]
) -> tuple[bool, str, str]:
    """Find independent host-team evidence: returns (found, role, page_url)."""
    name = str(person_name or "").strip()
    if not name:
        return False, "", ""
    pattern = re.compile(r"\b" + re.escape(name) + r"\b", re.IGNORECASE)
    best = (False, "", "")
    for entry in page_entries:
        text = str(entry.get("text") or "")
        if not pattern.search(text):
            continue
        page_url = str(entry.get("page_url") or "")
        team_page = _is_team_page(page_url)
        quoted_lines = {
            str(q).strip().lower() for q in (entry.get("quotes") or ()) if str(q).strip()
        }
        lines = text.splitlines()
        previous = ""
        previous_quote_statement = False
        previous_quote_mark = False
        established = False
        customer_section = False
        for index, line in enumerate(lines):
            stripped = line.strip()
            if not pattern.search(line):
                if stripped:
                    in_quote_line = stripped.lower() in quoted_lines
                    heading_like = (
                        len(stripped.split()) <= 6
                        and not stripped.endswith((".", "!", "?"))
                    )
                    if heading_like and _TEAM_HEADING_RE.match(stripped):
                        # A team section heading establishes team context for
                        # the cards that follow it.
                        established = True
                        customer_section = False
                    elif _CUSTOMER_CONTEXT_RE.search(stripped):
                        established = False
                        if heading_like or stripped.endswith("?"):
                            customer_section = True
                    elif (
                        heading_like
                        and "," not in stripped
                        and not _ROLE_WORD_RE.search(stripped)
                    ):
                        # Another section heading ends the team context.
                        established = False
                        customer_section = False
                    previous = stripped
                    previous_quote_statement = bool(
                        in_quote_line or _LONG_QUOTE_RE.search(stripped)
                    )
                    previous_quote_mark = bool(
                        re.search(r'["\u201c\u201d]', stripped)
                    )
                continue
            evidence = _line_evidence(line, name, host_tokens)
            in_quote = stripped.lower() in quoted_lines
            line_previous_quote = bool(previous and previous_quote_statement)
            previous_quote_mark = bool(
                previous and (previous_quote_mark or re.search(r'["\u201c\u201d]', previous))
            )
            previous = stripped
            previous_quote_statement = in_quote
            if (
                evidence.external
                or in_quote
                or line_previous_quote
                or evidence.quote_marked
                or evidence.customer_context
                or customer_section
            ):
                continue
            effective_role = evidence.role or _next_role(
                lines, index, quoted_lines
            )
            if team_page:
                if effective_role:
                    return True, effective_role, page_url
                if not best[0]:
                    best = (True, "", page_url)
                continue
            if evidence.dash_byline or previous_quote_mark:
                continue
            cue = bool(_TEAM_CUE_RE.search(line))
            if cue:
                established = True
            if effective_role and (
                established or cue or evidence.host_affiliation
            ):
                return True, effective_role, page_url
            if (cue or established) and not best[0]:
                best = (True, "", page_url)
    return best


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


def _read_rows(sdk: Any, cypher: str, params: dict[str, Any] | None = None) -> list:
    return list(
        sdk._get_proj().g.ro_query(cypher, params=params or {}).result_set or ()
    )


def _graph_snapshot(sdk: Any) -> dict[str, Any]:
    """One read of entities and point ids for anchor and pruning lookups."""
    try:
        rows = _read_rows(
            sdk,
            "MATCH (n) WHERE n:Object OR n:Subject OR n:Point "
            "RETURN labels(n), coalesce(n.id, n.eventId), properties(n), id(n)",
        )
    except Exception:
        return {"ok": False, "entities": {}, "points": set()}
    entities: dict[str, tuple[list[str], dict[str, Any]]] = {}
    points: set[str] = set()
    node_keys: dict[str, str] = {}
    internal_keys: set[str] = set()
    for labels, eid, props, node_key in rows:
        if node_key is not None:
            internal_keys.add(str(node_key))
        if not eid:
            continue
        labels = [str(label) for label in (labels or ())]
        if "Point" in labels:
            points.add(str(eid))
        else:
            entities[str(eid)] = (labels, dict(props or {}))
            if node_key is not None:
                node_keys[str(eid)] = str(node_key)
    return {
        "ok": True,
        "entities": entities,
        "points": points,
        "node_keys": node_keys,
        "internal_keys": internal_keys,
    }


def _snapshot_kind_token(snapshot: dict[str, Any] | None, eid: str) -> str:
    pair = ((snapshot or {}).get("entities") or {}).get(str(eid))
    if not pair:
        return ""
    labels, props = pair
    return _normalize_kind_token(
        (props or {}).get("objectKind")
        or (props or {}).get("subjectKind")
        or (labels[0] if labels else "")
    )


def _seed_snapshot(sdk: Any) -> dict[str, Any] | None:
    snapshot = _graph_snapshot(sdk)
    return snapshot if snapshot.get("ok") else None


def _site_origin(url: str) -> str:
    try:
        parts = urlsplit(url)
    except ValueError:
        return ""
    scheme = (parts.scheme or "").lower()
    netloc = (parts.netloc or "").lower()
    if not scheme or not netloc:
        return ""
    return f"{scheme}://{netloc}"


def _site_hostname(url: str) -> str:
    try:
        return (urlsplit(url).hostname or "").lower().rstrip(".")
    except ValueError:
        return ""


def _sdk_org_id(sdk: Any) -> str | None:
    """Best-effort org id from the SDK's tenancy binding (hosted default)."""
    namespace = getattr(sdk, "_namespace", None)
    if isinstance(namespace, str) and namespace.strip():
        return namespace.strip()
    graph_name = getattr(sdk, "_graph_name", None)
    if not isinstance(graph_name, str):
        return None
    for prefix in ("org_", "team_"):
        if graph_name.startswith(prefix):
            tail = graph_name[len(prefix):].strip()
            if not tail:
                return None
            # Per-graph namespaces are <prefix><org_id>_<graph_id>; graph ids
            # minted by provisioning carry the ``g_<hex>`` shape, so split that
            # suffix first and fall back to the last underscore segment.
            if "_g_" in tail:
                return tail.split("_g_", 1)[0]
            return tail.rsplit("_", 1)[0] if "_" in tail else tail
    return None


def _hostname_brand(hostname: str) -> str:
    label = (hostname or "").split(".")[0]
    words = [word for word in re.split(r"[-_]+", label) if word]
    return " ".join(word[:1].upper() + word[1:] for word in words)


def _clean_site_title(title: str | None, hostname: str) -> str:
    text = re.sub(r"\s+", " ", str(title or "")).strip()
    if not text:
        return hostname
    parts = re.split(r"\s+[|\u2014\u2013-]\s+", text)
    if len(parts) > 1:
        host_label = _name_key((hostname or "").split(".")[0])
        chosen = ""
        if host_label:
            for part in parts:
                if host_label in _name_key(part):
                    chosen = part.strip()
                    break
        if not chosen:
            for part in parts:
                if part.strip() and part.strip().lower() not in _GENERIC_TITLE_WORDS:
                    chosen = part.strip()
                    break
        if chosen and len(chosen) >= 2:
            text = chosen
    if text.lower() in _GENERIC_TITLE_WORDS:
        brand = _hostname_brand(hostname)
        if brand:
            text = brand
    return text[:200]


def _subject_rows(
    snapshot: dict[str, Any] | None,
) -> list[tuple[str, dict[str, Any]]]:
    out: list[tuple[str, dict[str, Any]]] = []
    for eid, (labels, props) in ((snapshot or {}).get("entities") or {}).items():
        if "Subject" in labels:
            out.append((str(eid), dict(props or {})))
    return out


def _name_holders(
    sdk: Any,
    name: str,
    *,
    layer: str | None = None,
    ignore_ids: set[str] | None = None,
) -> list[tuple[str, dict[str, Any]]]:
    from .entity_identity import name_key_space_same_entity, name_space_row_ok

    try:
        _seed_graph = sdk._get_proj().g
    except Exception:
        _seed_graph = None
    where, params = name_key_space_same_entity(
        "n", name, graph=_seed_graph, labels=("Object", "Subject"))
    if not where:
        return []
    rows = _read_rows(
        sdk,
        "MATCH (n) WHERE (n:Object OR n:Subject) AND "
        + where
        + " RETURN coalesce(n.id, n.eventId), labels(n), properties(n)",
        params,
    )
    out: list[tuple[str, dict[str, Any]]] = []
    for eid, labels, props in rows:
        if not eid:
            continue
        _props = dict(props or {})
        if not name_space_row_ok(
                _props.get("name"), _props.get("canonical_name"),
                _props.get("aliases"), name):
            continue
        if ignore_ids and str(eid) in ignore_ids:
            continue
        if layer and layer not in list(labels or ()):
            continue
        out.append((str(eid), _props))
    return out


def _free_entity_name(
    sdk: Any,
    base: str,
    suffix: str,
    *,
    layer: str | None = None,
    ignore_ids: set[str] | None = None,
) -> str:
    """A name this graph does not already hold on the same layer."""
    name = (base or "").strip() or suffix
    if not _name_holders(sdk, name, layer=layer, ignore_ids=ignore_ids):
        return name
    candidate = f"{name} ({suffix})"
    index = 2
    while _name_holders(sdk, candidate, layer=layer, ignore_ids=ignore_ids):
        candidate = f"{name} ({suffix} {index})"
        index += 1
    return candidate


def _ensure_identity_anchors(
    sdk: Any,
    *,
    homepage_url: str,
    homepage_title: str,
    org_name: str | None = None,
    org_id: str | None = None,
    user_name: str | None = None,
    user_id: str | None = None,
    person_email: str | None = None,
    snapshot: dict[str, Any] | None = None,
    ignore_ids: set[str] | None = None,
) -> dict[str, Any]:
    """Seed/reuse the deterministic Organization, person, and website anchors."""
    hostname = _site_hostname(homepage_url)
    subjects = _subject_rows(snapshot)

    orgs = [
        (eid, props)
        for eid, props in subjects
        if _normalize_kind_token(props.get("subjectKind") or props.get("kind"))
        == "organization"
        and (props.get("org_id") or props.get("websiteSeedAnchor"))
    ]
    if org_id:
        matching = [pair for pair in orgs if pair[1].get("org_id") == org_id]
        if not matching:
            graph_name = str(getattr(sdk, "_graph_name", "") or "")
            for pair in orgs:
                oid = str(pair[1].get("org_id") or "")
                if not oid:
                    continue
                if graph_name in (f"org_{oid}", f"team_{oid}") or (
                    graph_name.startswith(f"org_{oid}_")
                    or graph_name.startswith(f"team_{oid}_")
                ):
                    matching.append(pair)
        orgs = matching
    if orgs:
        orgs.sort(key=lambda pair: pair[0])
        org_node_id, org_props = orgs[0]
        org_created = False
    else:
        name = (
            str(org_name or "").strip()
            or _clean_site_title(homepage_title, hostname)
            or hostname
            or homepage_url
        )
        props: dict[str, Any] = {}
        if org_id:
            props["org_id"] = org_id
        props["websiteSeedAnchor"] = "organization"
        safe_name = _free_entity_name(
            sdk, name, suffix="Organization", layer="Subject", ignore_ids=ignore_ids
        )
        result = sdk.create_entity(
            "subject", safe_name, subjectKind="organization", **props
        )
        org_props = dict(result.get("node") or {})
        org_node_id = str(org_props.get("id") or "")
        org_created = True

    persons = [
        (eid, props)
        for eid, props in subjects
        if _normalize_kind_token(props.get("subjectKind") or props.get("kind"))
        == "naturalperson"
        and (
            props.get("user_id")
            or props.get("email")
            or props.get("websiteSeedAnchor")
        )
    ]
    actor_id = None
    try:
        from .sdk import _current_actor_user_id

        actor_id = _current_actor_user_id.get()
    except Exception:
        actor_id = None

    person_match = None
    ref_user = user_id or actor_id
    if ref_user:
        for pair in persons:
            if pair[1].get("user_id") == ref_user:
                person_match = pair
                break
    if person_match is None and not ref_user and person_email:
        for pair in persons:
            if (
                pair[1].get("email") == person_email
                and pair[1].get("user_id") is None
            ):
                person_match = pair
                break
    if (
        person_match is None
        and not ref_user
        and not person_email
        and (user_name or "").strip()
    ):
        wanted_name = re.sub(r"\s+", " ", str(user_name)).strip().lower()
        for pair in persons:
            if pair[1].get("user_id") is not None:
                continue
            if re.sub(r"\s+", " ", str(pair[1].get("name") or "")).strip().lower() == wanted_name:
                person_match = pair
                break
    identifying = bool(ref_user or person_email or (user_name or "").strip())
    if person_match is None and not identifying and len(persons) == 1:
        person_match = persons[0]

    person_info = None
    if person_match is not None:
        person_id, person_props = person_match
        person_created = False
    elif (user_name or "").strip():
        props = {}
        if ref_user:
            props["user_id"] = ref_user
        if person_email:
            props["email"] = person_email
        props["websiteSeedAnchor"] = "naturalPerson"
        safe_name = _free_entity_name(
            sdk,
            str(user_name).strip(),
            suffix="Person",
            layer="Subject",
            ignore_ids=ignore_ids,
        )
        result = sdk.create_entity(
            "subject", safe_name,
            subjectKind="naturalPerson", **props,
        )
        person_props = dict(result.get("node") or {})
        person_id = str(person_props.get("id") or "")
        person_created = True
    else:
        person_id = ""
        person_props = {}
        person_created = False

    if person_id and org_node_id:
        existing = _read_rows(
            sdk,
            "MATCH (p:Subject)-[r:memberOf]->(o:Subject) "
            "WHERE coalesce(p.id, p.eventId) = $pid "
            "AND coalesce(o.id, o.eventId) = $oid RETURN count(r)",
            {"pid": person_id, "oid": org_node_id},
        )
        if not (existing and int(existing[0][0] or 0) > 0):
            sdk.link_entities("memberOf", person_id, org_node_id)
        person_info = {
            "id": person_id,
            "name": _entity_name(person_props, person_id),
            "created": person_created,
        }

    return {
        "organization": {
            "id": org_node_id,
            "name": _entity_name(org_props, org_node_id),
            "created": org_created,
        },
        "person": person_info,
    }


def _ensure_website_channel(
    sdk: Any,
    *,
    homepage_url: str,
    site_title: str,
    org_id: str,
    source_urls: list[str],
    warnings: list[str],
    snapshot: dict[str, Any] | None = None,
    ignore_ids: set[str] | None = None,
) -> dict[str, Any]:
    origin = _site_origin(homepage_url) or homepage_url
    hostname = _site_hostname(homepage_url)
    existing = None
    for eid, (labels, props) in ((snapshot or {}).get("entities") or {}).items():
        if "Object" not in labels:
            continue
        props = dict(props or {})
        kind = str(props.get("objectKind") or "")
        if kind.lower() not in (WEBSITE_CHANNEL_KIND.lower(), "core:channel"):
            continue
        site_origin = str(props.get("siteOrigin") or _site_origin(
            str(props.get("url") or "")
        ))
        if site_origin == origin:
            existing = (str(eid), props)
            break

    if existing is None:
        name = hostname or _clean_site_title(site_title, hostname) or origin
        safe_name = _free_entity_name(
            sdk, name, suffix="Website", layer="Object", ignore_ids=ignore_ids
        )
        props: dict[str, Any] = {
            "objectKind": WEBSITE_CHANNEL_KIND,
            "url": homepage_url,
            "siteOrigin": origin,
            "siteTitle": site_title or "",
        }
        result = sdk.create_entity(
            "object",
            safe_name,
            source={"url": homepage_url, "sourceKind": "website"},
            **props,
        )
        node = dict(result.get("node") or {})
        channel_id = str(node.get("id") or "")
        channel_props = node
        channel_created = True
    else:
        channel_id, channel_props = existing
        channel_created = False

    if org_id and channel_id:
        try:
            sdk.link_entities("ownedBy", channel_id, org_id)
        except Exception:
            warnings.append("Saved your website, but could not link it to your Organization.")

    for source_url in dict.fromkeys(
        url for url in source_urls if isinstance(url, str) and url.strip()
    ):
        try:
            sdk.link_entities(
                "references",
                source_url,
                channel_id,
                entity_label="Object",
                source_kind="website",
            )
        except Exception:
            warnings.append("Saved your website, but could not link one of its pages to the site.")

    return {
        "id": channel_id,
        "name": _entity_name(channel_props, channel_id),
        "kind": WEBSITE_CHANNEL_KIND,
        "url": str(channel_props.get("url") or homepage_url),
        "site_title": str(channel_props.get("siteTitle") or site_title or ""),
        "created": channel_created,
    }


_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+")
_VALUE_PROPOSAL_HINT_RE = re.compile(
    r"\b(helps?|lets?|makes?|gives?|enables?|allows?|turns?|finds?|fixes?|"
    r"builds?|creates?|so that|without|faster|easier|simpler|better)\b",
    re.IGNORECASE,
)


def _propose_value_proposition(
    homepage_text: str,
    product_name: str = "",
    *,
    meta_description: str = "",
    structured_text: str = "",
) -> dict[str, str] | None:
    lines = [line.strip() for line in (homepage_text or "").splitlines() if line.strip()]
    hero_lines: set[str] = set()
    if structured_text:
        md_lines = [line.strip() for line in structured_text.splitlines() if line.strip()]
        for idx, md_line in enumerate(md_lines):
            if md_line.startswith("# "):
                hero_heading = md_line[2:].strip()
                if hero_heading:
                    hero_lines.add(hero_heading.lower())
                if idx + 1 < len(md_lines) and not md_lines[idx + 1].startswith("#"):
                    hero_lines.add(md_lines[idx + 1].strip().lower())
                break
    candidates: list[tuple[int, int, str]] = []
    for line in lines:
        line_in_hero = line.lower() in hero_lines
        for sentence in _SENTENCE_SPLIT_RE.split(line):
            text = sentence.strip()
            words = text.split()
            if len(words) < 5 or len(words) > 45:
                continue
            score = 0
            low = text.lower()
            if line_in_hero:
                score += 3
            if product_name and product_name.lower() in low:
                score += 3
            if _VALUE_PROPOSAL_HINT_RE.search(text):
                score += 2
            if text.endswith((".", "!", "?")):
                score += 1
            candidates.append((-score, len(candidates), text))
    meta = str(meta_description or "").strip()
    if meta:
        meta_words = meta.split()
        if 5 <= len(meta_words) <= 45:
            score = 1
            if product_name and product_name.lower() in meta.lower():
                score += 3
            if _VALUE_PROPOSAL_HINT_RE.search(meta):
                score += 2
            if meta.endswith((".", "!", "?")):
                score += 1
            candidates.append((-score, len(candidates), meta))
    if not candidates:
        for line in lines:
            if len(line.split()) >= 3:
                return {"text": line[:240], "quote": line}
        if meta and len(meta.split()) >= 3:
            return {"text": meta[:240], "quote": meta}
        return None
    candidates.sort()
    best = candidates[0][2]
    return {"text": best[:240], "quote": best}


def _canonical_product_name(
    site_title: str,
    homepage_url: str,
    products_found: list[tuple[str, str]] | None = None,
    *,
    site_text: str = "",
    known_products: list[str] | None = None,
) -> str:
    names = [name for _eid, name in (products_found or ()) if str(name or "").strip()]
    if not names:
        return ""
    analysis = analyze_products(
        names,
        text=site_text,
        title=site_title,
        brand=site_title,
        source_url=homepage_url,
        known_products=known_products or (),
    )
    return analysis.canonical


def _origin_product_names(sdk: Any, origin: str) -> list[str]:
    """Product names already stored for this website origin."""
    if not origin:
        return []
    try:
        rows = _read_rows(
            sdk,
            "MATCH (p:Object) WHERE (p.objectKind = $kind OR p.objectKind = 'product') "
            "AND p.siteOrigin = $origin RETURN p.name",
            {"kind": PRODUCT_KIND, "origin": origin},
        )
    except Exception:
        return []
    names = {str(row[0]) for row in rows if row and row[0]}
    return sorted(names)


def _relink_points_to_product(
    sdk: Any, old_entity_id: str, target_id: str
) -> None:
    """Attach this entity's claims to the canonical product before deleting it."""
    if not old_entity_id or not target_id:
        return
    try:
        rows = _read_rows(
            sdk,
            "MATCH (p:Point)-[:aboutObject]->(n) "
            "WHERE coalesce(n.id, n.eventId) = $oid "
            "RETURN coalesce(p.id, p.eventId)",
            {"oid": old_entity_id},
        )
    except Exception:
        return
    for row in rows:
        pid = str(row[0] or "")
        if not pid:
            continue
        with suppress(Exception):
            sdk._create_edge("aboutObject", pid, target_id)


def _transfer_incident_relations(
    sdk: Any, old_entity_id: str, new_entity_id: str
) -> None:
    """Re-point every incident relation from a folded stale product to the survivor."""
    if not old_entity_id or not new_entity_id or old_entity_id == new_entity_id:
        return
    queries = (
        "MATCH (old)-[r]->(n) WHERE coalesce(old.id, old.eventId) = $oid "
        "RETURN type(r), properties(r), labels(n), coalesce(n.id, n.eventId)",
        "MATCH (n)-[r]->(old) WHERE coalesce(old.id, old.eventId) = $oid "
        "RETURN type(r), properties(r), labels(n), coalesce(n.id, n.eventId)",
    )
    for incoming, query in ((False, queries[0]), (True, queries[1])):
        try:
            rows = _read_rows(sdk, query, {"oid": old_entity_id})
        except Exception:
            continue
        for row in rows:
            rel = str(row[0] or "").strip()
            props = dict(row[1] or {}) if isinstance(row[1], dict) else {}
            labels = set(row[2] or ())
            neighbor = str(row[3] or "")
            if (not rel or not neighbor
                    or neighbor in {old_entity_id, new_entity_id}
                    or rel == "HAS_KIND" or rel.startswith("about")
                    or "Concept" in labels):
                continue
            kwargs: dict[str, Any] = {}
            if rel in {"IMPL", "NAND", "coherence"}:
                if props.get("label"):
                    kwargs["label"] = props["label"]
                if props.get("direction"):
                    kwargs["direction"] = props["direction"]
            src, dst = (
                (neighbor, new_entity_id) if incoming else (new_entity_id, neighbor)
            )
            with suppress(Exception):
                sdk.link_entities(rel, src, dst, **kwargs)


def _attach_site_points_mentioning(
    sdk: Any, origin: str, products: list[tuple[str, str]]
) -> None:
    """Attach earlier unlinked site claims to every product they name.

    A pricing-first page can drop a generic defined-term alias before the
    product exists in the graph; when the homepage later creates the product,
    the price sentence must not stay orphaned (#17068). A shared claim naming
    several products attaches to all of them, independent of crawl order.
    """
    if not origin or not products:
        return
    patterns: list[tuple[str, str]] = []
    for product_id, product_name in products:
        tokens = [t for t in re.findall(r"[a-z0-9]+", str(product_name).casefold()) if t]
        if not product_id or not tokens:
            continue
        pattern = r"(?<!\w)" + r"[\W_]+".join(re.escape(t) for t in tokens) + r"(?!\w)"
        patterns.append((str(product_id), pattern))
    if not patterns:
        return
    try:
        rows = _read_rows(
            sdk,
            "MATCH (p:Point)-[:extractedFrom]->(s:Source) "
            "WHERE (s.url = $origin OR s.url STARTS WITH $prefix) "
            "AND NOT (p)-[:aboutObject]->(:Object) "
            "RETURN coalesce(p.id, p.eventId), coalesce(p.content, ''), "
            "coalesce(p.quote, '')",
            {"origin": origin, "prefix": origin.rstrip("/") + "/"},
        )
    except Exception:
        return
    for row in rows:
        pid = str(row[0] or "")
        text = f"{row[1] or ''}\n{row[2] or ''}"
        if not pid:
            continue
        for product_id, pattern in patterns:
            if not re.search(pattern, text, flags=re.IGNORECASE):
                continue
            with suppress(Exception):
                sdk._create_edge("aboutObject", pid, product_id)


def _operator_ownership_names(
    org_name: str | None, site_title: str, homepage_url: str
) -> list[str]:
    out: list[str] = []
    if org_name and str(org_name).strip():
        out.append(str(org_name).strip())
    if site_title and str(site_title).strip():
        out.append(_clean_site_title(site_title, _site_hostname(homepage_url)))
    brand = _hostname_brand(_site_hostname(homepage_url))
    if brand:
        out.append(brand)
    return [n for n in dict.fromkeys(out) if n]


def _delete_entity_quietly(sdk: Any, entity_id: str) -> None:
    with suppress(Exception):
        sdk.delete_knowledge(entity_id)


def _entity_kind_snapshot(sdk: Any) -> dict[str, dict[str, Any]] | None:
    snapshot = _seed_snapshot(sdk)
    if snapshot is None:
        return None
    return {
        eid: dict(props or {})
        for eid, (_labels, props) in (snapshot.get("entities") or {}).items()
    }


def _delete_new_points_about(
    sdk: Any, entity_ids: set[str], point_ids: set[str]
) -> None:
    if not entity_ids or not point_ids:
        return
    try:
        rows = _read_rows(
            sdk,
            "MATCH (p:Point)-[:aboutObject|aboutSubject]->(n) "
            "WHERE coalesce(p.id, p.eventId) IN $pids "
            "AND coalesce(n.id, n.eventId) IN $nids "
            "WITH DISTINCT p "
            "MATCH (p)-[:aboutObject|aboutSubject]->(m) "
            "RETURN coalesce(p.id, p.eventId), "
            "collect(DISTINCT coalesce(m.id, m.eventId))",
            {"pids": sorted(point_ids), "nids": sorted(entity_ids)},
        )
    except Exception:
        return
    for row in rows:
        if not row or not row[0]:
            continue
        point_id = str(row[0])
        targets = {str(target) for target in (row[1] or ()) if target}
        if targets and targets <= entity_ids:
            _delete_entity_quietly(sdk, point_id)


def _link_team_member(
    sdk: Any, *, person_id: str, org_id: str, role: str, page_url: str
) -> None:
    if not person_id:
        return
    if org_id:
        try:
            existing = _read_rows(
                sdk,
                "MATCH (p:Subject)-[r:memberOf]->(o:Subject) "
                "WHERE coalesce(p.id, p.eventId) = $pid "
                "AND coalesce(o.id, o.eventId) = $oid RETURN count(r)",
                {"pid": person_id, "oid": org_id},
            )
            if not (existing and int(existing[0][0] or 0) > 0):
                sdk.link_entities("memberOf", person_id, org_id)
        except Exception:
            pass
    role = str(role or "").strip()
    if not role:
        return
    try:
        existing_roles = _read_rows(
            sdk,
            "MATCH (p:Subject)-[:holdsRole]->(r:Subject) "
            "WHERE coalesce(p.id, p.eventId) = $pid RETURN r.name",
            {"pid": person_id},
        )
    except Exception:
        existing_roles = []
    held = {str(row[0] or "").strip().lower() for row in existing_roles if row}
    if role.lower() in held:
        return
    with suppress(Exception):
        sdk.create_entity(
            "subject",
            role,
            subjectKind="role",
            roleHolder=person_id,
            source={"url": page_url, "sourceKind": "website"},
        )


def _restore_overwritten_kinds(
    sdk: Any, snapshot: dict[str, dict[str, Any]] | None
) -> None:
    """Restore pre-existing entities whose kind a same-name extractor write adopted."""
    if not snapshot:
        return
    rows = _read_rows(
        sdk,
        "MATCH (n) WHERE (n:Object OR n:Subject) "
        "RETURN coalesce(n.id, n.eventId), properties(n)",
    )
    for eid, props in rows:
        if not eid or str(eid) not in snapshot:
            continue
        original = snapshot[str(eid)]
        current = dict(props or {})
        restore: dict[str, Any] = {}
        for prop in ("objectKind", "subjectKind"):
            was = original.get(prop)
            now = current.get(prop)
            if was and now and now != was:
                restore[prop] = was
        if restore:
            with suppress(Exception):
                sdk.update_knowledge(str(eid), **restore)





def _ensure_canonical_product(
    sdk: Any,
    *,
    homepage_url: str,
    product_name: str,
    org_id: str,
    products_found: list[tuple[str, str]],
    new_entity_ids: set[str] | None,
    origin: str = "",
    snapshot: dict[str, Any] | None = None,
    new_point_ids: set[str] | None = None,
    ignore_ids: set[str] | None = None,
    site_text: str = "",
    site_title: str = "",
    org_name: str | None = None,
    known_products: list[str] | None = None,
    product_candidates: list[str] | None = None,
    warnings: list[str] | None = None,
) -> tuple[str, str, set[str], list[tuple[str, str]]]:
    """Choose the editable product suggestion without pruning real products.

    Pricing tiers, add-ons, taglines and defined-term aliases are already folded
    by the extractor's product-identity pass; this seam handles site-wide
    aliases across pages and preserves distinct first-party products. Any claim
    attached to a folded alias is re-linked to the surviving product before the
    alias node is removed, so pricing evidence is never deleted with a tier.
    """
    existing: list[tuple[str, str]] = []
    for eid, (labels, props) in ((snapshot or {}).get("entities") or {}).items():
        if "Object" not in labels:
            continue
        props = dict(props or {})
        if _normalize_kind_token(props.get("objectKind")) != "product":
            continue
        if origin and str(props.get("siteOrigin") or "") == origin:
            existing.append((str(eid), _entity_name(props, str(eid))))

    known = list(known_products or ())
    for _eid, name in existing:
        if name not in known:
            known.append(name)
    names = list(product_candidates or ()) + [
        name for _eid, name in products_found
        if name not in set(product_candidates or ())
    ] + [
        name for _eid, name in existing
        if name not in set(product_candidates or ())
        and name not in {n for _, n in products_found}
    ]
    analysis = analyze_products(
        names,
        text=site_text,
        title=site_title or product_name,
        brand=site_title or product_name,
        source_url=homepage_url,
        known_products=known,
    )
    if warnings is not None:
        warnings.extend(analysis.warnings)

    canonical_id = None
    canonical_name = ""
    found_by_id = {eid: name for eid, name in products_found}

    def _is_seed_canonical(eid: str) -> bool:
        return bool(
            (snapshot or {}).get("entities", {}).get(eid, (None, {}))[1]
            .get("websiteSeedCanonical")
        )

    flagged = sorted(
        ((eid, found_by_id.get(eid) or name) for eid, name in existing
         if _is_seed_canonical(eid)),
        key=lambda pair: (_name_key(pair[1]), pair[0]),
    )
    created_extra: list[tuple[str, str]] = []
    promoted_variants: dict[str, str] = {}
    deleted_ids: set[str] = set()
    logical_name_by_eid: dict[str, str] = {}
    if flagged:
        all_products = list(existing) + list(products_found)
        promoted_flagged: list[tuple[str, str]] = []
        for eid, name in flagged:
            base = deployment_variant_base(name)
            if not base:
                for alias, target in analysis.aliases.items():
                    if _name_key(alias) == _name_key(name):
                        base = target
                        break
            if not base and name not in analysis.kept and len(analysis.kept) == 1:
                base = analysis.kept[0]
            match = next(
                ((e2, n2) for e2, n2 in all_products
                 if base and _name_key(n2) == _name_key(base)),
                None,
            )
            if match is None and base:
                kept_base = next(
                    (kept for kept in analysis.kept
                     if _name_key(kept) == _name_key(base)),
                    "",
                )
                if kept_base:
                    base_id = ""
                    base_name = kept_base
                    for holder_eid, props in _name_holders(
                        sdk, kept_base, ignore_ids=ignore_ids
                    ):
                        if _normalize_kind_token(props.get("objectKind")) == "product":
                            base_id = holder_eid
                            base_name = _entity_name(props, holder_eid)
                            break
                    if not base_id:
                        safe_name = _free_entity_name(
                            sdk, kept_base, suffix="Product", layer="Object",
                            ignore_ids=ignore_ids,
                        )
                        created = sdk.create_entity(
                            "object",
                            safe_name,
                            objectKind=PRODUCT_KIND,
                            siteOrigin=origin,
                            source={"url": homepage_url, "sourceKind": "website"},
                        )
                        node = dict(created.get("node") or {})
                        base_id = str(node.get("id") or "")
                        base_name = str(node.get("name") or safe_name)
                        if base_id:
                            created_extra.append((base_id, base_name))
                            logical_name_by_eid[base_id] = kept_base
                    if base_id:
                        match = (base_id, base_name)
            if match is not None:
                promoted_flagged.append((match[0], found_by_id.get(match[0]) or match[1]))
                if str(match[0]) != str(eid):
                    promoted_variants[str(eid)] = str(match[0])
            else:
                promoted_flagged.append((eid, found_by_id.get(eid) or name))
        canonical_existing: tuple[str, str] | None = sorted(
            promoted_flagged,
            key=lambda pair: (_name_key(pair[1]), pair[0]),
        )[0]
    elif existing:
        match = next(
            ((eid, found_by_id.get(eid) or name) for eid, name in existing
             if _name_key(name) == _name_key(analysis.canonical)),
            None,
        )
        canonical_existing = match or min(
            ((eid, found_by_id.get(eid) or name) for eid, name in existing),
            key=lambda pair: (_name_key(pair[1]), pair[0]),
        )
    else:
        canonical_existing = None
    if canonical_existing is not None:
        canonical_id, canonical_name = canonical_existing
    else:
        canonical_name = analysis.canonical
        if canonical_name:
            for eid, name in products_found:
                if re.sub(r"[^a-z0-9]+", "", name.lower()) == re.sub(
                    r"[^a-z0-9]+", "", canonical_name.lower()
                ):
                    canonical_id = eid
                    canonical_name = name
                    break
    if canonical_id is None and canonical_name:
        for eid, props in _name_holders(sdk, canonical_name, ignore_ids=ignore_ids):
            if _normalize_kind_token(props.get("objectKind")) == "product":
                canonical_id = eid
                canonical_name = _entity_name(props, eid)
                break
    # Only create a product when the extraction actually supplied one (or an
    # origin product exists). A bare site title is not a product.
    if canonical_id is None and canonical_name and analysis.kept:
        logical_canonical = canonical_name
        safe_name = _free_entity_name(
            sdk, canonical_name, suffix="Product", layer="Object", ignore_ids=ignore_ids
        )
        result = sdk.create_entity(
            "object",
            safe_name,
            objectKind=PRODUCT_KIND,
            siteOrigin=origin,
            websiteSeedCanonical=True,
            source={"url": homepage_url, "sourceKind": "website"},
        )
        node = dict(result.get("node") or {})
        canonical_id = str(node.get("id") or "")
        canonical_name = str(node.get("name") or safe_name)
        if canonical_id:
            logical_name_by_eid[canonical_id] = logical_canonical
    if canonical_id and origin:
        with suppress(Exception):
            sdk.update_knowledge(
                canonical_id, siteOrigin=origin, websiteSeedCanonical=True
            )
        for other_eid, _other_name in existing:
            if other_eid != canonical_id and _is_seed_canonical(other_eid):
                with suppress(Exception):
                    sdk.update_knowledge(other_eid, websiteSeedCanonical=False)
    for old_eid, new_eid in promoted_variants.items():
        if old_eid and new_eid and old_eid != new_eid and old_eid != str(canonical_id):
            _relink_points_to_product(sdk, old_eid, new_eid)
            _transfer_incident_relations(sdk, old_eid, new_eid)
            _delete_entity_quietly(sdk, old_eid)
            deleted_ids.add(old_eid)

    kept_by_key: dict[str, tuple[str, str]] = {}
    for eid, name in products_found:
        if str(eid) in promoted_variants:
            continue
        kept_by_key.setdefault(_name_key(name), (eid, name))
    for eid, name in existing:
        if str(eid) in promoted_variants:
            continue
        kept_by_key.setdefault(_name_key(name), (eid, name))
    if canonical_id:
        kept_by_key[_name_key(canonical_name)] = (canonical_id, canonical_name)
        logical_canonical = logical_name_by_eid.get(str(canonical_id))
        if logical_canonical:
            kept_by_key[_name_key(logical_canonical)] = (canonical_id, canonical_name)
    for kept_name in analysis.kept:
        key = _name_key(kept_name)
        if not key or key in kept_by_key:
            continue
        holder_id = ""
        holder_name = ""
        for eid, props in _name_holders(sdk, kept_name, ignore_ids=ignore_ids):
            if _normalize_kind_token(props.get("objectKind")) == "product":
                holder_id = eid
                holder_name = _entity_name(props, eid)
                break
        if not holder_id:
            safe_name = _free_entity_name(
                sdk, kept_name, suffix="Product", layer="Object", ignore_ids=ignore_ids
            )
            result = sdk.create_entity(
                "object",
                safe_name,
                objectKind=PRODUCT_KIND,
                siteOrigin=origin,
                source={"url": homepage_url, "sourceKind": "website"},
            )
            node = dict(result.get("node") or {})
            holder_id = str(node.get("id") or "")
            holder_name = str(node.get("name") or safe_name)
            if holder_id:
                created_extra.append((holder_id, holder_name))
        if holder_id:
            kept_by_key[key] = (holder_id, holder_name)
    alias_by_key = {_name_key(k): v for k, v in analysis.aliases.items()}
    dropped_by_key = {_name_key(k): v for k, v in analysis.dropped.items()}
    if canonical_id:
        kept_by_key[_name_key(canonical_name)] = (canonical_id, canonical_name)

    # Fold aliases/dropped commercial terms that survived per-page extraction.
    dropped_entities: list[tuple[str, str, str]] = []
    for eid, name in products_found:
        if eid == canonical_id or str(eid) in promoted_variants:
            continue
        key = _name_key(name)
        if key in alias_by_key:
            target_name = alias_by_key[key]
            target = kept_by_key.get(_name_key(target_name))
            if target is not None:
                dropped_entities.append((eid, name, target[0]))
                continue
        if key in dropped_by_key:
            dropped_entities.append((eid, name, ""))
        else:
            # Preserve a genuine second product; tag its site origin for reuse.
            if origin and str(eid) in (new_entity_ids or set()):
                with suppress(Exception):
                    sdk.update_knowledge(eid, siteOrigin=origin)
    for eid, name, target_id in dropped_entities:
        if str(eid) not in (new_entity_ids or set()):
            continue
        if target_id:
            _relink_points_to_product(sdk, eid, target_id)
        elif dropped_by_key.get(_name_key(name)) == "commercial":
            # Commercial term: keep its statements (prices), reattached to a
            # product named in the claim when one exists.
            try:
                rows = _read_rows(
                    sdk,
                    "MATCH (p:Point)-[:aboutObject]->(n) "
                    "WHERE coalesce(n.id, n.eventId) = $oid "
                    "RETURN coalesce(p.id, p.eventId), coalesce(p.quote, ''), "
                    "coalesce(p.content, '')",
                    {"oid": eid},
                )
            except Exception:
                rows = []
            kept_names = [n for k, (_e, n) in kept_by_key.items()
                          if k in {_name_key(x) for x in analysis.kept}
                          or _e == canonical_id]
            for row in rows:
                pid = str(row[0] or "")
                text_claim = f"{row[1] or ''}\n{row[2] or ''}"
                match_name = product_mention_in(text_claim, kept_names)
                target = kept_by_key.get(_name_key(match_name))
                if pid and target is not None:
                    with suppress(Exception):
                        sdk._create_edge("aboutObject", pid, target[0])
        else:
            if new_point_ids:
                _delete_new_points_about(sdk, {eid}, new_point_ids)
        _delete_entity_quietly(sdk, eid)
        deleted_ids.add(str(eid))

    # Ownership: link the site operator only where a separately stated subject
    # (or the site's own brand product) establishes it. A price-only page keeps
    # its price statements without claiming an owner.
    operators = _operator_ownership_names(org_name, site_title, homepage_url)
    brand_tokens = set(re.findall(
        r"[a-z0-9]+",
        (_clean_site_title(site_title, _site_hostname(homepage_url))
         or site_title or "").casefold(),
    ))
    ownership_targets: list[tuple[str, str]] = []
    for _key, (eid, name) in kept_by_key.items():
        if not eid:
            continue
        if (_name_key(name) in alias_by_key
                or _name_key(name) in dropped_by_key):
            continue
        verdict = ownership_verdict(name, site_text, operator_names=operators)
        name_toks = set(re.findall(r"[a-z0-9]+", name.casefold()))
        brand_match = bool(
            brand_tokens and name_toks
            and (name_toks == brand_tokens
                 or name_toks <= brand_tokens
                 or brand_tokens <= name_toks)
        )
        if verdict == "owned" or (verdict == "unknown" and brand_match):
            ownership_targets.append((eid, name))
    if org_id:
        for eid, _name in ownership_targets:
            with suppress(Exception):
                sdk.link_entities("ownedBy", eid, org_id)
    attach_products = [
        (eid, name) for _k, (eid, name) in kept_by_key.items()
        if (eid and _name_key(name) not in alias_by_key
            and _name_key(name) not in dropped_by_key)
    ]
    _attach_site_points_mentioning(sdk, origin, attach_products)
    return canonical_id, canonical_name, deleted_ids, created_extra


def _existing_seed_vp_proposal(
    snapshot: dict[str, Any] | None,
    *,
    origin: str,
    homepage_url: str,
) -> tuple[bool, dict[str, str] | None, list[dict[str, str]]]:
    """Return ``(found_any_seed_vp_for_origin, reusable_hero, reusable_subs)``."""
    candidates: list[tuple[int, str, dict[str, str], str]] = []
    for eid, (labels, props) in ((snapshot or {}).get("entities") or {}).items():
        if "Object" not in labels:
            continue
        props = dict(props or {})
        if str(props.get("objectKind") or "").lower() != VALUE_PROPOSITION_KIND.lower():
            continue
        if str(props.get("proposedBy") or "") != "website_seed":
            continue
        proposal_origin = str(
            props.get("siteOrigin") or _site_origin(str(props.get("sourceUrl") or ""))
        )
        if proposal_origin != origin:
            continue
        status = str(props.get("status") or "draft")
        role = str(props.get("websiteSeedRole") or "")
        text = _entity_name(props, str(eid))
        quote = str(props.get("quote") or text)
        item = {
            "id": str(eid),
            "text": text,
            "quote": quote,
            "source_url": str(props.get("sourceUrl") or homepage_url),
            "status": status,
        }
        rank = 0 if role == "primary" else (1 if not role else 2)
        candidates.append((rank, str(eid), item, status))
    if not candidates:
        return False, None, []
    candidates.sort(key=lambda entry: (entry[0], entry[1]))
    rank, _eid, hero_item, hero_status = candidates[0]
    terminal_statuses = ("archived", "retracted", "live")
    if rank == 2:
        hero_item = None
    else:
        candidates = candidates[1:]
        if hero_status in terminal_statuses:
            hero_item = None
    subs = [
        item for _r, _id, item, st in candidates if st not in terminal_statuses
    ]
    return True, hero_item, subs


def _has_part_children(sdk: Any, candidate_ids: set[str]) -> dict[str, list[str]]:
    """Return ``{parent_id: [child_id, ...]}`` among ``candidate_ids`` via ``hasPart``."""
    if len(candidate_ids) < 2:
        return {}
    try:
        rows = _read_rows(
            sdk,
            "MATCH (p:Object)-[:hasPart]->(c:Object) "
            "WHERE coalesce(p.id, p.eventId) IN $ids "
            "AND coalesce(c.id, c.eventId) IN $ids "
            "RETURN coalesce(p.id, p.eventId), coalesce(c.id, c.eventId)",
            {"ids": sorted(candidate_ids)},
        )
    except Exception:
        return {}
    out: dict[str, list[str]] = {}
    for parent_id, child_id in rows:
        if parent_id and child_id and str(parent_id) != str(child_id):
            out.setdefault(str(parent_id), []).append(str(child_id))
    return out


def _vp_product_links(sdk: Any, candidate_ids: set[str]) -> dict[str, list[str]]:
    """Return ``{vp_id: [product_id, ...]}`` for existing ``realises`` links."""
    if not candidate_ids:
        return {}
    try:
        rows = _read_rows(
            sdk,
            "MATCH (p:Object)-[r]->(v:Object) "
            "WHERE (type(r) = 'realises' OR "
            "(type(r) = 'IMPL' AND r.label = 'realises')) "
            "AND coalesce(v.id, v.eventId) IN $ids "
            "RETURN coalesce(v.id, v.eventId), coalesce(p.id, p.eventId), "
            "p.objectKind",
            {"ids": sorted(candidate_ids)},
        )
    except Exception:
        return {}
    out: dict[str, list[str]] = {}
    for vp_id, product_id, kind in rows:
        if (
            vp_id
            and product_id
            and _normalize_kind_token(kind) == "product"
        ):
            out.setdefault(str(vp_id), []).append(str(product_id))
    return out


def _is_unstaged_extractor_entity(props: dict[str, Any]) -> bool:
    """True for a raw extractor-created entity that no seed has staged yet."""
    return (
        not str(props.get("proposedBy") or "")
        and props.get("status") is None
        and props.get("is_episodic") is False
        and not str(props.get("siteOrigin") or "")
        and not str(props.get("sourceUrl") or "")
        and not str(props.get("websiteSeedRole") or "")
    )


def _fallback_vp_product(
    page_product_ids: Any,
    *,
    pruned_product_ids: set[str],
    canonical_product_id: str,
) -> str:
    """Pick the product a proposition without an extracted link belongs to."""
    retained = sorted({
        str(pid) for pid in (page_product_ids or ())
        if pid and str(pid) not in pruned_product_ids
    })
    if len(retained) == 1:
        return retained[0]
    if not retained or (canonical_product_id and canonical_product_id in retained):
        return canonical_product_id
    return ""


def _staged_vp_entry(
    sdk: Any,
    eid: str,
    props: dict[str, Any],
    page_url: str,
    *,
    pending_vp_ids: set[str],
    primary_url: str,
    origin: str,
    seed_role: str,
) -> dict[str, str]:
    text = _entity_name(props, eid)
    quote = str(props.get("quote") or text)
    source_url = str(props.get("sourceUrl") or page_url or primary_url)
    updated = sdk.update_knowledge(
        eid,
        status="draft",
        quote=quote,
        sourceUrl=source_url,
        proposedBy="website_seed",
        websiteSeedRole=seed_role,
        siteOrigin=origin,
    )
    if not updated:
        raise RuntimeError("Could not stage extracted value proposition")
    pending_vp_ids.remove(eid)
    return {
        "id": eid,
        "text": text,
        "quote": quote,
        "source_url": source_url,
        "status": "draft",
    }


def _stage_extracted_value_propositions(
    sdk: Any,
    *,
    extracted_vps: list[tuple[str, dict[str, Any], str, bool]],
    pending_vp_ids: set[str],
    primary_url: str,
    origin: str,
) -> tuple[dict[str, str] | None, list[dict[str, str]]]:
    """Keep extractor-produced VPs as draft Confirm/Skip proposals (#17067 D2)."""
    seen: set[str] = set()
    ordered: list[tuple[str, dict[str, Any], str, bool]] = []
    for eid, props, page_url, is_home in extracted_vps:
        if eid in seen:
            continue
        seen.add(eid)
        ordered.append((eid, props, page_url, is_home))
    if not ordered:
        return None, []

    vp_ids = {eid for eid, *_ in ordered}
    children_by_parent = _has_part_children(sdk, vp_ids)
    # Prefer a homepage VP that parents Sub-VPs via hasPart, else first homepage VP.
    hero = max(
        enumerate(ordered),
        key=lambda item: (
            1 if item[1][3] else 0,
            len(children_by_parent.get(item[1][0], ())),
            -item[0],
        ),
    )[1]
    hero_id = hero[0]

    primary = _staged_vp_entry(
        sdk,
        hero_id,
        hero[1],
        hero[2],
        pending_vp_ids=pending_vp_ids,
        primary_url=primary_url,
        origin=origin,
        seed_role="primary",
    )
    subs: list[dict[str, str]] = []
    for eid, props, page_url, _is_home in ordered:
        if eid == hero_id:
            continue
        subs.append(_staged_vp_entry(
            sdk,
            eid,
            props,
            page_url,
            pending_vp_ids=pending_vp_ids,
            primary_url=primary_url,
            origin=origin,
            seed_role="sub",
        ))
    return primary, subs


def _ensure_value_proposition_proposal(
    sdk: Any,
    *,
    homepage_url: str,
    homepage_text: str,
    product_name: str,
    origin: str,
    allow_new_proposal: bool = True,
    ignore_ids: set[str] | None = None,
    meta_description: str = "",
    structured_text: str = "",
) -> dict[str, str] | None:
    if not allow_new_proposal:
        return None
    proposal = _propose_value_proposition(
        homepage_text,
        product_name,
        meta_description=meta_description,
        structured_text=structured_text,
    )
    if not proposal:
        return None
    safe_name = _free_entity_name(
        sdk,
        proposal["text"],
        suffix="Value Proposition",
        layer="Object",
        ignore_ids=ignore_ids,
    )
    result = sdk.create_entity(
        "object",
        safe_name,
        objectKind=VALUE_PROPOSITION_KIND,
        status="draft",
        quote=proposal["quote"],
        sourceUrl=homepage_url,
        proposedBy="website_seed",
        siteOrigin=origin,
        source={"url": homepage_url, "sourceKind": "website"},
    )
    node = dict(result.get("node") or {})
    proposal_id = str(node.get("id") or "")
    return {
        "id": proposal_id,
        "text": proposal["text"],
        "quote": proposal["quote"],
        "source_url": homepage_url,
        "status": "draft",
    }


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
    anchors: dict[str, Any] = {}
    proposals: dict[str, Any] = {"product": None, "value_proposition": None}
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
        page_anchors = result.get("anchors")
        if isinstance(page_anchors, dict) and not anchors:
            anchors = dict(page_anchors)
        page_proposals = result.get("proposals")
        if isinstance(page_proposals, dict):
            for key in ("product", "value_proposition"):
                if proposals.get(key) is None and page_proposals.get(key) is not None:
                    proposals[key] = page_proposals[key]
            page_subs = page_proposals.get("sub_propositions")
            if isinstance(page_subs, list) and page_subs:
                existing_subs = proposals.setdefault("sub_propositions", [])
                seen_sub_ids = {
                    str(item.get("id") or "")
                    for item in existing_subs
                    if isinstance(item, dict)
                }
                for item in page_subs:
                    if not isinstance(item, dict):
                        continue
                    sub_id = str(item.get("id") or "")
                    if sub_id and sub_id in seen_sub_ids:
                        continue
                    if sub_id:
                        seen_sub_ids.add(sub_id)
                    existing_subs.append(item)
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
        "anchors": anchors,
        "proposals": proposals,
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
    homepage_url: str | None = None,
    org_name: str | None = None,
    org_id: str | None = None,
    user_name: str | None = None,
    user_id: str | None = None,
    person_email: str | None = None,
) -> dict[str, Any]:
    """Ingest already-fetched pages via Tortoise's existing journaled pipeline."""
    warnings = list(initial_warnings or ())
    seeded_pages: list[dict[str, str]] = []
    entities_by_id: dict[str, dict[str, Any]] = {}
    counts = {key: 0 for key in _BUCKET_KEYS}
    seen_sources: set[str] = set()
    written_pages = 0
    admit = _admitter(visibility)
    page_entries: list[dict[str, Any]] = []
    new_point_ids: set[str] = set()
    new_entity_ids: set[str] = set()
    skipped_page_seen = False
    before_snapshot = _seed_snapshot(sdk)
    preexisting_snapshot = _entity_kind_snapshot(sdk)
    preexisting_entity_ids = (
        set(preexisting_snapshot) if preexisting_snapshot is not None else None
    )
    page_titles = {
        fetched.url: _page_title(parsed, fetched.url) for fetched, parsed in pages
    }
    homepage_page_url = next(
        (url for url in page_titles if (urlsplit(url).path or "/") == "/"),
        pages[0][0].url if pages else "",
    )
    site_title_hint = str(page_titles.get(homepage_page_url) or "")

    for fetched, parsed in pages:
        page_url = fetched.url
        title = page_titles.get(page_url) or _page_title(parsed, page_url)
        page_origin = _site_origin(page_url)
        try:
            with _visibility_scope(visibility):
                receipt = sdk._ingest_document_text(
                    parsed.structured_text or parsed.text,
                    title=title,
                    source_url=page_url,
                    source_kind="website",
                    token_budget=token_budget,
                    on_usage=on_usage,
                    product_context={
                        "site_title": site_title_hint,
                        "brand": site_title_hint,
                        "known_products": _origin_product_names(sdk, page_origin),
                    },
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
        if receipt_status == "skipped_already_processed":
            skipped_page_seen = True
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
        # via the journaled ingest_knowledge pipeline (zero unjournaled direct
        # graph edges, zero race with other sessions).
        try:
            rows = _entity_rows_for_source(sdk, source_url)
        except Exception:
            warnings.append(
                "Saved a page from your website, but could not read back its mapped items yet."
            )
            rows = {}
        created_entity_ids = {
            str(eid) for eid in (receipt.get("entity_ids") or ()) if eid
        }
        new_entity_ids.update(created_entity_ids)
        new_point_ids.update(
            str(pid) for pid in (receipt.get("point_ids") or ()) if pid
        )
        new_point_ids.update(
            str(oid) for oid in (receipt.get("operator_ids") or ()) if oid
        )
        page_entries.append({
            "page_url": page_url,
            "source_url": source_url,
            "source_id": source_id,
            "title": seeded_title,
            "text": parsed.text,
            "structured_text": parsed.structured_text,
            "meta_description": parsed.meta_description,
            "quotes": parsed.quotes,
            "rows": rows,
            "created_entity_ids": created_entity_ids,
            "product_candidates": [
                str(name) for name in (receipt.get("product_candidates") or ())
                if str(name or "").strip()
            ],
        })

    if not seeded_pages:
        message = warnings[0] if warnings else "Nothing could be read from that website."
        raise OnboardingSeedError(message, code=ERR_FETCH_FAILED, status_code=502)

    _restore_overwritten_kinds(sdk, preexisting_snapshot)
    for entry in page_entries:
        with suppress(Exception):
            entry["rows"] = _entity_rows_for_source(sdk, entry["source_url"])

    snapshot = _seed_snapshot(sdk)
    if snapshot is None:
        raise OnboardingSeedError(
            "Saved your website, but could not read the existing map yet.",
            code=ERR_FETCH_FAILED,
            status_code=502,
        )
    new_entity_ids = {
        eid for eid in new_entity_ids
        if preexisting_entity_ids is not None
        and eid not in preexisting_entity_ids
    }
    if before_snapshot is not None and new_entity_ids:
        before_internal = before_snapshot.get("internal_keys") or set()
        after_keys = snapshot.get("node_keys") or {}
        for eid in list(new_entity_ids):
            if after_keys.get(eid) in before_internal:
                # The extraction adopted a pre-existing id-less node.
                new_entity_ids.discard(eid)
                preexisting_entity_ids.add(eid)
    new_org_ids = {
        eid
        for eid in new_entity_ids
        if _snapshot_kind_token(snapshot, eid) == "organization"
    }
    # Scope cleanup to ids THIS ingest's receipts wrote, never a whole-graph
    # delta (a concurrent writer's node is not ours to delete). Unattached
    # entities the receipt reported are claimed into their page's rows.
    if preexisting_entity_ids is not None:
        for entry in page_entries:
            rows = dict(entry.get("rows") or {})
            for eid in entry.get("created_entity_ids") or ():
                if eid in rows or eid in preexisting_entity_ids:
                    continue
                pair = (snapshot.get("entities") or {}).get(eid)
                if not pair:
                    continue
                rows[eid] = pair
            entry["rows"] = rows
    primary_entry = next(
        (
            entry
            for entry in page_entries
            if (urlsplit(entry["page_url"]).path or "/") == "/"
        ),
        page_entries[0] if page_entries else None,
    )
    primary_url = str(homepage_url or (primary_entry or {}).get("page_url") or "")
    primary_title = str((primary_entry or {}).get("title") or "")
    primary_text = str((primary_entry or {}).get("text") or "")
    primary_structured_text = str((primary_entry or {}).get("structured_text") or "")
    primary_meta_description = str((primary_entry or {}).get("meta_description") or "")
    origin = _site_origin(primary_url)

    anchors = _ensure_identity_anchors(
        sdk,
        homepage_url=primary_url,
        homepage_title=primary_title,
        org_name=org_name,
        org_id=org_id or _sdk_org_id(sdk),
        user_name=user_name,
        user_id=user_id,
        person_email=person_email,
        snapshot=snapshot,
        ignore_ids=new_org_ids,
    )
    org_info = anchors["organization"]
    org_anchor_id = str(org_info.get("id") or "")
    person_anchor_id = str((anchors.get("person") or {}).get("id") or "")
    website_info = _ensure_website_channel(
        sdk,
        homepage_url=primary_url,
        site_title=primary_title,
        org_id=org_anchor_id,
        source_urls=[str(entry["source_url"]) for entry in page_entries],
        warnings=warnings,
        snapshot=snapshot,
    )
    anchors["website"] = website_info
    site_title = str(website_info.get("site_title") or primary_title or "")
    host_tokens = _host_tokens(
        org_info.get("name"), site_title, _site_hostname(primary_url), primary_title
    )

    entity_rows: list[tuple[str, list[str], dict[str, Any], str]] = []
    products_found: list[tuple[str, str]] = []
    extracted_vps: list[tuple[str, dict[str, Any], str, bool]] = []
    vp_page_products: dict[str, list[str]] = {}
    excluded_new_ids: set[str] = set()
    team_members: dict[str, dict[str, str]] = {}
    anchor_person = anchors.get("person") or {}
    if person_anchor_id and str(anchor_person.get("name") or "").strip():
        found, role, role_page_url = _host_team_evidence(
            page_entries, str(anchor_person.get("name")), host_tokens
        )
        if found and role:
            team_members[person_anchor_id] = {
                "role": role,
                "page_url": role_page_url or primary_url,
            }
    for entry in page_entries:
        entry_product_ids: list[str] = []
        for _row_eid, (_row_labels, _row_props) in (entry.get("rows") or {}).items():
            if not _row_eid:
                continue
            _row_kind = str(
                _row_props.get("objectKind")
                or _row_props.get("subjectKind")
                or (_row_labels[0] if _row_labels else "")
            )
            if _normalize_kind_token(_row_kind) == "product":
                entry_product_ids.append(str(_row_eid))
        for eid, (labels, props) in (entry.get("rows") or {}).items():
            if not eid:
                continue
            kind = str(
                props.get("objectKind")
                or props.get("subjectKind")
                or (labels[0] if labels else "")
            )
            token = _normalize_kind_token(kind)
            is_new = str(eid) in new_entity_ids
            if token in _AUTO_EXCLUDED_ENTITY_TOKENS:
                if is_new:
                    excluded_new_ids.add(str(eid))
                continue
            if token == "valueproposition":
                is_home = (urlsplit(str(entry["page_url"])).path or "/") == "/"
                # Pre-existing un-staged VPs are leftovers from a failed
                # staging pass (e.g. the requeue write also failed); stage
                # them on retry instead of losing them behind the
                # already-processed source marker. Scope this to this site's
                # own entities so a user's draft VP is never overwritten.
                prop_origin = str(props.get("siteOrigin") or "") or _site_origin(
                    str(props.get("sourceUrl") or "")
                )
                if (
                    (
                        is_new
                        or prop_origin == origin
                        or (
                            skipped_page_seen
                            and _is_unstaged_extractor_entity(dict(props or {}))
                        )
                    )
                    and str(props.get("proposedBy") or "") != "website_seed"
                    and str(props.get("status") or "")
                    not in ("live", "archived", "retracted")
                ):
                    extracted_vps.append(
                        (str(eid), dict(props or {}), str(entry["page_url"]), is_home)
                    )
                    vp_page_products[str(eid)] = list(entry_product_ids)
                continue
            if token == "organization" and str(eid) != org_anchor_id:
                # Named customer/partner organizations are not auto-extracted.
                if is_new:
                    excluded_new_ids.add(str(eid))
                continue
            if token == "naturalperson":
                name = _entity_name(props, str(eid))
                found, role, role_page_url = _host_team_evidence(
                    page_entries, name, host_tokens
                )
                if str(eid) == person_anchor_id:
                    # The onboarding user is already host team; a stated role
                    # still links to the existing person anchor.
                    if found and role:
                        team_members[str(eid)] = {
                            "role": role,
                            "page_url": role_page_url or str(entry["page_url"]),
                        }
                elif not found:
                    # Customer titles and testimonial authors are not host team.
                    if is_new:
                        excluded_new_ids.add(str(eid))
                    continue
                else:
                    team_members[str(eid)] = {
                        "role": role,
                        "page_url": role_page_url or str(entry["page_url"]),
                    }
            if str(eid) == str(website_info.get("id") or "") or token == "role":
                continue
            if token == "product":
                products_found.append((str(eid), _entity_name(props, str(eid))))
            entity_rows.append(
                (str(eid), list(labels or ()), dict(props or {}), str(entry["source_url"]))
            )

    if excluded_new_ids:
        if new_point_ids:
            _delete_new_points_about(sdk, excluded_new_ids, new_point_ids)
        for eid in excluded_new_ids:
            _delete_entity_quietly(sdk, eid)

    site_text = "\n".join(
        str(entry.get("text") or "") for entry in page_entries
    )
    # Retry recovery for entities a failed staging pass left un-staged: the
    # source is already marked processed, so the extraction rows are empty and
    # the only durable trace is the entity still named by this site's text.
    # Ground with the extractor's own admission normaliser over the same raw
    # renderings, so a heading split by `<br>` or a smart quote does not read
    # as an unrelated name.
    raw_source_index = build_raw_source_index([
        {"text": str(value)}
        for entry in page_entries
        for value in (
            entry.get("text"),
            entry.get("structured_text"),
            entry.get("meta_description"),
        )
        if str(value or "").strip()
    ])
    seen_vp_ids = {eid for eid, *_ in extracted_vps}
    for eid, (labels, props) in (
        ((snapshot or {}).get("entities") or {}).items()
        if skipped_page_seen else ()
    ):
        if "Object" not in labels:
            continue
        props = dict(props or {})
        token = _normalize_kind_token(props.get("objectKind"))
        if token not in ("valueproposition", "product"):
            continue
        if str(props.get("proposedBy") or "") == "website_seed":
            continue
        if str(props.get("status") or "") in ("live", "archived", "retracted"):
            continue
        prop_origin = str(props.get("siteOrigin") or "") or _site_origin(
            str(props.get("sourceUrl") or "")
        )
        name = _entity_name(props, str(eid))
        same_origin = bool(prop_origin) and prop_origin == origin
        grounded = bool(name) and verify_entity_in_source(name, raw_source_index)[0]
        extractor_orphan = _is_unstaged_extractor_entity(props) and grounded
        if not same_origin and not extractor_orphan:
            continue
        if token == "product":
            if name and not any(str(pid) == str(eid) for pid, _ in products_found):
                products_found.append((str(eid), name))
            continue
        if str(eid) in seen_vp_ids:
            continue
        if not name or (not same_origin and not grounded):
            continue
        extracted_vps.append((str(eid), props, primary_url, True))
        vp_page_products[str(eid)] = []
    known_products = _origin_product_names(sdk, origin)
    product_candidates = sorted({
        name for entry in page_entries
        for name in (entry.get("product_candidates") or ())
    })
    product_name = _canonical_product_name(
        site_title, primary_url, products_found,
        site_text=site_text, known_products=known_products,
    )
    (
        canonical_product_id,
        product_name,
        pruned_product_ids,
        created_extra_products,
    ) = _ensure_canonical_product(
        sdk,
        homepage_url=primary_url,
        product_name=product_name,
        org_id=org_anchor_id,
        products_found=products_found,
        new_entity_ids=new_entity_ids,
        origin=origin,
        snapshot=snapshot,
        new_point_ids=new_point_ids,
        site_text=site_text,
        site_title=site_title,
        org_name=str(org_info.get("name") or ""),
        known_products=known_products,
        product_candidates=product_candidates,
        warnings=warnings,
    )
    if pruned_product_ids:
        entity_rows = [
            row for row in entity_rows if str(row[0]) not in pruned_product_ids
        ]
    for _eid, _name in created_extra_products:
        if not _eid or any(str(row[0]) == _eid for row in entity_rows):
            continue
        entity_rows.insert(
            0,
            (
                _eid,
                ["Object"],
                {"id": _eid, "name": _name, "objectKind": PRODUCT_KIND},
                str((primary_entry or {}).get("source_url") or primary_url),
            ),
        )
    for pid, info in team_members.items():
        _link_team_member(
            sdk,
            person_id=pid,
            org_id=org_anchor_id,
            role=str(info.get("role") or ""),
            page_url=str(info.get("page_url") or primary_url),
        )
    if canonical_product_id and not any(eid == canonical_product_id for eid, *_ in entity_rows):
        entity_rows.insert(
            0,
            (
                canonical_product_id,
                ["Object"],
                {
                    "id": canonical_product_id,
                    "name": product_name,
                    "objectKind": PRODUCT_KIND,
                },
                str((primary_entry or {}).get("source_url") or primary_url),
            ),
        )

    allow_new_proposal = bool(
        homepage_url
        or website_info.get("created")
        or (urlsplit(primary_url).path or "/") == "/"
    )
    found_existing_vp, existing_vp, existing_subs = _existing_seed_vp_proposal(
        snapshot, origin=origin, homepage_url=primary_url
    )
    pending_vp_ids = {eid for eid, *_ in extracted_vps}
    sub_propositions: list[dict[str, str]] = []
    try:
        # Stamp the site origin before any draft write so a partial failure
        # leaves a recoverable trace the retry can scope to this origin.
        for vp_eid, vp_props, _vp_page_url, _is_home in extracted_vps:
            if str(vp_props.get("siteOrigin") or "") != origin and not sdk.update_knowledge(
                vp_eid, siteOrigin=origin
            ):
                raise RuntimeError(
                    "Could not associate extracted value proposition with its site"
                )
        if found_existing_vp:
            value_proposition = existing_vp
            sub_propositions = list(existing_subs)
            for vp_eid, vp_props, vp_page_url, _is_home in extracted_vps:
                if vp_eid not in pending_vp_ids:
                    continue
                sub_propositions.append(_staged_vp_entry(
                    sdk,
                    vp_eid,
                    vp_props,
                    vp_page_url,
                    pending_vp_ids=pending_vp_ids,
                    primary_url=primary_url,
                    origin=origin,
                    seed_role="sub",
                ))
        elif extracted_vps:
            value_proposition, sub_propositions = _stage_extracted_value_propositions(
                sdk,
                extracted_vps=extracted_vps,
                pending_vp_ids=pending_vp_ids,
                primary_url=primary_url,
                origin=origin,
            )
        else:
            value_proposition = _ensure_value_proposition_proposal(
                sdk,
                homepage_url=primary_url,
                homepage_text=primary_text,
                product_name=product_name,
                origin=origin,
                allow_new_proposal=allow_new_proposal,
                meta_description=primary_meta_description,
                structured_text=primary_structured_text,
            )
        vp_id = str((value_proposition or {}).get("id") or "")
        sub_vp_ids = {str(s.get("id") or "") for s in sub_propositions if s.get("id")}
        # Every staged proposal gets its product link, not just the hero:
        # confirming a supporting proposition promotes it to live, so an unlinked
        # sub becomes an orphan. Keep an extracted product association (a
        # multi-product site can bind the VP to a different product than the
        # site canonical), and only fall back to the evidence's product when
        # extraction supplied none. Verify the link landed before returning
        # the draft for promotion.
        proposal_ids = sorted({vp_id, *sub_vp_ids} - {""})
        existing_links = _vp_product_links(sdk, set(proposal_ids))
        for proposal_id in proposal_ids:
            if existing_links.get(proposal_id):
                continue
            fallback_product = _fallback_vp_product(
                vp_page_products.get(proposal_id, ()),
                pruned_product_ids=set(pruned_product_ids or ()),
                canonical_product_id=canonical_product_id,
            )
            if fallback_product:
                sdk.link_entities("realises", fallback_product, proposal_id)
        verified_links = _vp_product_links(sdk, set(proposal_ids))
        for proposal_id in proposal_ids:
            if verified_links.get(proposal_id):
                continue
            fallback_product = _fallback_vp_product(
                vp_page_products.get(proposal_id, ()),
                pruned_product_ids=set(pruned_product_ids or ()),
                canonical_product_id=canonical_product_id,
            )
            if fallback_product:
                raise RuntimeError(
                    "Could not link website value proposition to its product"
                )
        for proposal in [value_proposition, *sub_propositions]:
            if not isinstance(proposal, dict):
                continue
            linked = verified_links.get(str(proposal.get("id") or "")) or []
            if linked:
                proposal["product_id"] = (
                    canonical_product_id if canonical_product_id in linked
                    else sorted(linked)[0]
                )
    except Exception:
        # Requeue extraction before removing intermediate entities: identical
        # page content is otherwise skipped on the next attempt. Cleanup and
        # requeue are one recoverable unit: when the requeue write itself
        # fails, keep the pending entities so a later seed retry can stage
        # them instead of losing them behind the already-processed marker.
        requeue_failed = False
        try:
            for entry in page_entries:
                if pending_vp_ids.intersection(entry["created_entity_ids"]):
                    try:
                        requeued = sdk.update_knowledge(
                            entry["source_id"], needs_extraction=True
                        )
                    except Exception:
                        requeued = False
                    if not requeued:
                        requeue_failed = True
        finally:
            if not requeue_failed:
                _delete_new_points_about(sdk, pending_vp_ids, new_point_ids)
                for eid in pending_vp_ids:
                    # Recovered pre-existing VPs stay for the next retry: a
                    # skipped source has no created_entity_ids to requeue.
                    if str(eid) in new_entity_ids:
                        sdk.delete_knowledge(eid)
        if requeue_failed:
            raise RuntimeError("Could not requeue website page extraction") from None
        raise
    for eid, labels, props, source_url in entity_rows:
        if eid == vp_id or eid in sub_vp_ids:
            continue
        if admit is not None and not admit(eid):
            continue
        if eid in entities_by_id:
            continue
        kind = str(
            props.get("objectKind")
            or props.get("subjectKind")
            or (labels[0] if labels else "")
        )
        token = _normalize_kind_token(kind)
        if token in _AUTO_EXCLUDED_ENTITY_TOKENS:
            continue
        # Preserve genuine additional products; only entities this pass
        # dropped/merged have been deleted and are absent from rows.
        bucket = classify_entity_bucket(kind)
        counts[bucket] += 1
        entities_by_id[eid] = {
            "id": eid,
            "name": _entity_name(props, eid),
            "kind": kind,
            "bucket": bucket,
            "source_url": source_url,
        }

    if stats_out is not None:
        stats_out.setdefault("pages_written", written_pages)
        stats_out["entities_reported"] = len(entities_by_id)
    preview_entities = list(entities_by_id.values())[:MAX_PREVIEW_ENTITIES]
    counts_with_total = {**counts, "total_entities": sum(counts.values())}
    proposals: dict[str, Any] = {
        "product": ({
            "id": canonical_product_id,
            "name": product_name,
            "kind": PRODUCT_KIND,
            "source_url": primary_url,
        } if canonical_product_id else None),
        "value_proposition": value_proposition,
    }
    if sub_propositions:
        proposals["sub_propositions"] = sub_propositions
    if admit is not None:
        filtered = _filter_preview_extras(
            {"anchors": anchors, "proposals": proposals}, admit
        )
        anchors = filtered.get("anchors", anchors)
        proposals = filtered.get("proposals", proposals)
    return {
        "seeded_pages": seeded_pages,
        "counts": counts_with_total,
        "entities": preview_entities,
        "warnings": warnings,
        "spine_path": SPINE_PATH,
        "anchors": anchors,
        "proposals": proposals,
        # Internal full id→bucket map consumed by `merge_page_results` so an
        # entity past the preview cap is still counted/matched exactly. Popped
        # at every public boundary (`seed_website_spine`, `merge_page_results`).
        "_entity_buckets": {
            eid: str(entity.get("bucket") or "")
            for eid, entity in entities_by_id.items()
        },
    }


def _filter_preview_extras(
    result: dict[str, Any], admit
) -> dict[str, Any]:
    updated = dict(result)
    anchors = result.get("anchors")
    if isinstance(anchors, dict):
        filtered_anchors: dict[str, Any] = {}
        for key, value in anchors.items():
            if value is None:
                filtered_anchors[key] = None
                continue
            if isinstance(value, dict):
                anchor_id = str(value.get("id") or "")
                if anchor_id and not admit(anchor_id):
                    filtered_anchors[key] = None
                    continue
            filtered_anchors[key] = value
        updated["anchors"] = filtered_anchors
    proposals = result.get("proposals")
    if isinstance(proposals, dict):
        filtered_proposals = dict(proposals)
        for key in ("product", "value_proposition", "valueProposition"):
            proposal = filtered_proposals.get(key)
            if isinstance(proposal, dict):
                proposal_id = str(proposal.get("id") or "")
                if proposal_id and not admit(proposal_id):
                    filtered_proposals[key] = None
        subs = filtered_proposals.get("sub_propositions")
        if isinstance(subs, list):
            filtered_proposals["sub_propositions"] = [
                item for item in subs
                if not isinstance(item, dict)
                or not item.get("id")
                or admit(str(item["id"]))
            ]
        updated["proposals"] = filtered_proposals
    return updated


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
            return _filter_preview_extras(result, admit)
    elif not preview_changed:
        return _filter_preview_extras(result, admit)
    else:
        for row in entities:
            bucket = row.get("bucket")
            if bucket in counts:
                counts[bucket] += 1
    counts["total_entities"] = sum(counts.values())
    return _filter_preview_extras(
        {**result, "entities": entities, "counts": counts}, admit
    )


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
    org_name: str | None = None,
    org_id: str | None = None,
    user_name: str | None = None,
    user_id: str | None = None,
    person_email: str | None = None,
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
        homepage_url=url,
        org_name=org_name,
        org_id=org_id,
        user_name=user_name,
        user_id=user_id,
        person_email=person_email,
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
    "PRODUCT_KIND",
    "SPINE_PATH",
    "VALUE_PROPOSITION_KIND",
    "WEBSITE_CHANNEL_KIND",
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
