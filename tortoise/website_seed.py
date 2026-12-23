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

import hashlib
import json
import logging
import re
import time
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urljoin, urlsplit, urlunsplit

from . import document_ingest as _document_ingest
from .security import validate_public_url
from .source_identity import normalize_source_url

logger = logging.getLogger(__name__)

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
    "docs": 70,
    "documentation": 70,
    "solutions": 65,
    "solution": 65,
    "customers": 55,
    "customer": 55,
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
        self._quote_parts: list[str] = []
        self._quote_depth = 0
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
        if tag in ("blockquote", "q"):
            self._quote_depth += 1
        if tag in _BLOCK_TAGS:
            self._parts.append("\n")
            if self._quote_depth > 0:
                self._quote_parts.append("\n")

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
        if tag in ("blockquote", "q") and self._quote_depth > 0:
            self._quote_depth -= 1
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
        if self._quote_depth > 0:
            self._quote_parts.append(data)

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
    return _hostname_brand(_site_hostname(url)) or url[:200]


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
        parts = urlsplit(normalize_source_url(url))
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
    from .entity_identity import name_key_space_same_entity

    where, params = name_key_space_same_entity("n", name)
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
        # Legacy rows can occupy a name before the SDK has assigned an ID.
        if eid and ignore_ids and str(eid) in ignore_ids:
            continue
        if layer and layer not in list(labels or ()):
            continue
        out.append((str(eid or ""), dict(props or {})))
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


def _site_product_write_name(sdk: Any, name: str, url: str) -> str:
    """Keep a website product distinct from an existing same-name feature."""
    from .entity_resolver import normalize_entity_name

    holders = _name_holders(sdk, name, layer="Object")
    if all(_normalize_kind_token(p.get("objectKind")) == "product" for _, p in holders):
        return name
    # A repeat import must find the same disambiguated product on this site.
    rows = _read_rows(
        sdk, "MATCH (p:Object {siteOrigin: $origin}) "
        "WHERE p.websiteProductName IS NOT NULL RETURN p.name, p.websiteProductName, p.objectKind",
        {"origin": _site_origin(url)},
    )
    key = normalize_entity_name(name)
    matches = [label for label, supplied, kind in rows
               if label and _normalize_kind_token(kind) == "product"
               and normalize_entity_name(supplied) == key]
    if len(matches) == 1:
        return str(matches[0])
    return _free_entity_name(sdk, name, "Product", layer="Object")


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


def _site_mentions(name: str, text: str) -> bool:
    """A label may recur, but must not be just part of another word."""
    key = " ".join(name.split()).casefold()
    folded = " ".join(text.split()).casefold()
    return bool(key and re.search(r"(?<!\w)" + re.escape(key) + r"(?!\w)", folded))


def _propose_value_proposition(
    homepage_text: str, product_name: str = ""
) -> dict[str, str] | None:
    lines = [line.strip() for line in (homepage_text or "").splitlines() if line.strip()]
    candidates: list[tuple[int, int, str]] = []
    fallback = ""
    for line in lines:
        for sentence in _SENTENCE_SPLIT_RE.split(line):
            text = sentence.strip()
            if product_name and not _site_mentions(product_name, text):
                continue
            words = text.split()
            if not fallback and len(words) >= 3:
                fallback = text
            if len(words) < 5 or len(words) > 45:
                continue
            score = 0
            if _VALUE_PROPOSAL_HINT_RE.search(text):
                score += 2
            if text.endswith((".", "!", "?")):
                score += 1
            candidates.append((-score, len(candidates), text))
    best = min(candidates)[2] if candidates else fallback
    if not best:
        return None
    return {"text": best[:240], "quote": best}


def _canonical_product_name(
    site_title: str,
    homepage_url: str,
    products_found: list[tuple[str, str]] | None = None,
) -> str:
    brand = _clean_site_title(site_title, _site_hostname(homepage_url)) or homepage_url
    if not products_found:
        return brand
    brand_key = _name_key(brand)
    host_key = _name_key(_site_hostname(homepage_url).split(".")[0])
    # This picks one suggestion only. It must never determine what survives.
    names = sorted({name for _, name in products_found}, key=lambda n: (n.casefold(), n))
    for key in (brand_key, host_key):
        if key:
            for name in names:
                if _name_key(name) == key:
                    return name
    return names[0]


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
    sdk: Any, entity_ids: set[str], point_ids: set[str],
    *, unsupported_products: set[str], page_text: dict[str, str],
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
            "collect(DISTINCT coalesce(m.id, m.eventId)), p.quote",
            {"pids": sorted(point_ids), "nids": sorted(entity_ids)},
        )
    except Exception:
        return
    for row in rows:
        if not row or not row[0]:
            continue
        point_id = str(row[0])
        targets = {str(target) for target in (row[1] or ()) if target}
        # An unsupported expansion of a product name does not invalidate a
        # literal price on the same page. Never transfer it to the suggestion.
        if targets <= unsupported_products and row[2] and row[2] in page_text.get(point_id, ""):
            continue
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


def _quoted_speaker(entry: dict, speech: str) -> bool:
    """Quoted first-person speech alone cannot identify a site's owner."""
    if any(line and (speech in line or line in speech) for line in entry["quotes"]):
        return True
    before, found, after = entry["text"].partition(speech)
    if not found or speech in after:
        return True
    # A typographic apostrophe inside a word is not a quotation boundary.
    speech = re.sub(r"(?<=\w)’(?=\w)", "'", speech)
    before = re.sub(r"(?<=\w)’(?=\w)", "'", before)
    after = re.sub(r"(?<=\w)’(?=\w)", "'", after)
    # The cited sentence can be one part of a longer quotation. A complete
    # quotation elsewhere on the page must not disqualify the site's own copy.
    for left, right in (('"', '"'), ('“', '”'), ('«', '»'), ('‘', '’')):
        # The mapper can include the quotation marks or the attribution in
        # its excerpt. A mixed-speaker excerpt alone is insufficient.
        if left in speech or right in speech:
            return True
        inside = (before.count(left) % 2 if left == right
                  else before.rfind(left) > before.rfind(right))
        if inside and right in after:
            return True
    return False


def _select_product_proposal(
    sdk: Any,
    *,
    site_title: str,
    homepage_url: str,
    candidates: list[tuple[str, str]],
    sources: dict[str, str],
    origin: str,
    snapshot: dict[str, Any],
) -> tuple[str, str, str]:
    """Reuse the editable suggestion without manufacturing a product from a title."""
    for eid, (labels, props) in (snapshot.get("entities") or {}).items():
        if ("Object" in labels and origin and props.get("siteOrigin") == origin
                and props.get("websiteSeedCanonical")
                and _normalize_kind_token(props.get("objectKind")) == "product"):
            url = str(props.get("sourceUrl") or sources.get(str(eid)) or "")
            if _site_origin(url) != origin:
                continue
            label = props.get("websiteProductName") or _entity_name(props, str(eid))
            return str(eid), str(label), url
    if not candidates:
        return "", "", ""
    name = _canonical_product_name(site_title, homepage_url, candidates)
    eid = min(key for key, label in candidates if label == name)
    props = snapshot["entities"][eid][1]
    url = str(props.get("sourceUrl") or sources[eid])
    sdk.update_knowledge(eid, siteOrigin=origin, websiteSeedCanonical=True, sourceUrl=url)
    return eid, name, url


def _ensure_value_proposition_proposal(
    sdk: Any,
    *,
    homepage_url: str,
    homepage_text: str,
    product_name: str,
    product_id: str,
    origin: str,
    allow_new_proposal: bool = True,
    snapshot: dict[str, Any] | None = None,
    ignore_ids: set[str] | None = None,
) -> dict[str, str] | None:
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
        if status in ("archived", "retracted") or status == "live":
            return None
        text = _entity_name(props, str(eid))
        quote = str(props.get("quote") or text)
        return {
            "id": str(eid),
            "text": text,
            "quote": quote,
            "source_url": str(props.get("sourceUrl") or homepage_url),
            "status": status,
        }

    if not allow_new_proposal:
        return None
    proposal = _propose_value_proposition(homepage_text, product_name)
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
    if product_id and proposal_id:
        with suppress(Exception):
            sdk.link_entities("realises", product_id, proposal_id)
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


class _ProductOwnership:
    """Hosted ingestion commits each page separately. Decide ownership once per crawl."""

    def __init__(self) -> None:
        self.claims: dict[str, tuple[str, str]] = {}
        self.roles: dict[str, set[str]] = {}
        self.drafts: dict[str, str] = {}
        self.retained: dict[str, str] = {}
        self.removed: set[str] = set()
        self.pending_vp: dict[str, Any] = {}

    @staticmethod
    def key(name: str) -> str:
        return hashlib.sha256(" ".join(name.split()).casefold().encode()).hexdigest()

    @staticmethod
    def _saved_roles(stored: str) -> dict:
        """An invalid channel property is never an ownership claim."""
        try:
            cache = json.loads(stored)
        except (ValueError, TypeError, RecursionError):
            return {}
        if not isinstance(cache, dict) or len(cache) > 2 * MAX_PAGES:
            return {}
        digest = re.compile(r"[0-9a-f]{64}")
        allowed = {"product", "unknown", "conflict", "unverified", "plan",
                   "billing", "feature", "bundle", "external", "former"}
        for page, item in cache.items():
            if (not digest.fullmatch(page) or not isinstance(item, list) or len(item) != 2
                    or not isinstance(item[0], str) or not digest.fullmatch(item[0])
                    or not isinstance(item[1], dict)):
                return {}
            for key, kinds in item[1].items():
                if (not digest.fullmatch(key) or not isinstance(kinds, list)
                        or not all(isinstance(k, str) and k in allowed for k in kinds)):
                    return {}
        return cache

    def collect(
        self, sdk: Any, entries: list[dict], channel_id: str, snapshot: dict,
        org_id: str, operator: str,
    ) -> None:
        """Journal resolved roles, never quotes. The document cursor skips extraction
        on retry, including pages whose original product row has since been pruned.
        """
        if not entries or not channel_id or not org_id:
            return
        props = snapshot["entities"].get(channel_id, (None, {}))[1]
        stored = props.get("websiteSeedRoles") or "{}"
        cache = self._saved_roles(stored)
        for entry in entries:
            url = entry["source_url"]
            # The SDK skips identical content at the same canonical Source,
            # including URLs that differ only by tracking or a trailing slash.
            page = hashlib.sha256(normalize_source_url(url).encode()).hexdigest()
            scope = [channel_id, org_id, operator, page, entry["text"], entry["quotes"]]
            fingerprint = hashlib.sha256(json.dumps(scope).encode()).hexdigest()
            resolved: dict[str, list[str]] = {}
            if entry["skipped"]:
                saved = cache.get(page)
                if saved and saved[0] == fingerprint:
                    resolved = saved[1]
                    # A minted product may have had no Point to link it to the page.
                    for eid, pair in snapshot["entities"].items():
                        product = pair[1]
                        if (product.get("sourceUrl") == url
                                and "websiteSeedCanonical" in product
                                and product.get("siteOrigin") == _site_origin(url)):
                            entry["rows"].setdefault(eid, pair)
            else:
                for key, mentions in entry["site_roles"].items():
                    roles = set()
                    for role, named_owner, speech in mentions:
                        if speech and (_quoted_speaker(entry, speech)
                                       or (named_owner and named_owner != operator)):
                            role = "conflict"
                        elif named_owner and named_owner != operator:
                            # The name is grounded but the claimed speaker may not
                            # be the operator. Never use this to grant ownership.
                            role = "unverified"
                        roles.add(role)
                    resolved[self.key(key)] = sorted(roles)
                cache.pop(page, None)
                if resolved:
                    cache[page] = [fingerprint, resolved]
            entry["site_roles"] = resolved
            for key, kinds in resolved.items():
                self.roles.setdefault(key, set()).update(kinds)
        # Bound the channel property even across many crawls of different URLs.
        encoded = json.dumps(dict(list(cache.items())[-2 * MAX_PAGES:]), separators=(",", ":"))
        if encoded != stored:
            sdk.update_knowledge(channel_id, websiteSeedRoles=encoded)

    def apply(
        self, sdk: Any, warnings: list[str], results: list[dict] | None = None,
        visibility: Any = None,
    ) -> None:
        for result in results or ():
            if self.removed:
                result["entities"] = [row for row in result["entities"] if row["id"] not in self.removed]
                for eid in self.removed:
                    bucket = result["_entity_buckets"].pop(eid, None)
                    if bucket:
                        result["counts"][bucket] -= 1
                        result["counts"]["total_entities"] -= 1
                proposals = result["proposals"]
                if (proposals.get("product") or {}).get("id") in self.removed:
                    proposals["product"] = None
        if results and self.pending_vp and self.pending_vp["product_id"] not in self.removed:
            # Wait until the last page before creating a draft about a possible tier.
            snapshot = _seed_snapshot(sdk)
            if snapshot and self.pending_vp["product_id"] in snapshot["entities"]:
                vp = _ensure_value_proposition_proposal(sdk, snapshot=snapshot, **self.pending_vp)
                admit = _admitter(visibility)
                if vp and (admit is None or admit(vp["id"])):
                    results[0]["proposals"]["value_proposition"] = vp
        claims = {}
        for key, roles in self.roles.items():
            if roles - {"product", "unknown"}:
                if "product" in roles or "conflict" in roles:
                    logger.warning("Conflicting product ownership evidence needs review.")
            elif key in self.claims:
                eid, org = self.claims[key]
                claims[eid] = org
        if not claims:
            return
        existing = _read_rows(
            sdk, "MATCH (p:Object)-[:ownedBy]->(o) WHERE coalesce(p.id, p.eventId) IN $ids "
            "RETURN coalesce(p.id, p.eventId), coalesce(o.id, o.eventId)",
            {"ids": list(claims)},
        )
        for eid, owner in existing:
            if eid in claims and owner != claims[eid]:
                logger.warning("Kept an existing product owner despite conflicting evidence.")
            claims.pop(eid, None)
        for eid, org in claims.items():
            sdk.link_entities("ownedBy", eid, org)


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
    ownership: _ProductOwnership | None = None,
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
    point_text: dict[str, str] = {}
    new_entity_ids: set[str] = set()
    before_snapshot = _seed_snapshot(sdk)
    preexisting_snapshot = _entity_kind_snapshot(sdk)
    preexisting_entity_ids = (
        set(preexisting_snapshot) if preexisting_snapshot is not None else None
    )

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
                    website_seed=True,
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
        point_text.update({str(pid): parsed.text for pid in receipt.get("point_ids") or () if pid})
        new_point_ids.update(
            str(oid) for oid in (receipt.get("operator_ids") or ()) if oid
        )
        page_entries.append({
            "page_url": page_url,
            "source_url": source_url,
            "title": seeded_title,
            "text": parsed.text,
            "quotes": parsed.quotes,
            "rows": rows,
            "created_entity_ids": created_entity_ids,
            "site_roles": receipt.get("site_roles") or {},
            "skipped": receipt_status == "skipped_already_processed",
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
    primary_url = homepage_url or pages[0][0].url
    origin = _site_origin(primary_url)
    site_entries = [
        e for e in page_entries
        if origin and _site_origin(e["page_url"]) == origin == _site_origin(e["source_url"])
    ]
    primary_entry = next(
        (e for e in site_entries if _url_key(e["page_url"]) == _url_key(primary_url)), None
    )
    primary_title = str((primary_entry or {}).get("title") or "")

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
        source_urls=[str(entry["source_url"]) for entry in site_entries],
        warnings=warnings,
        snapshot=snapshot,
    )
    anchors["website"] = website_info
    site_title = str(website_info.get("site_title") or primary_title or "")
    host_tokens = _host_tokens(
        org_info.get("name"), site_title, _site_hostname(primary_url), primary_title
    )

    entity_rows: list[tuple[str, list[str], dict[str, Any], str]] = []
    products_found: dict[str, str] = {}
    product_sources: dict[str, str] = {}
    evidence = ownership or _ProductOwnership()
    operator = " ".join(str(org_info.get("name") or "").split()).casefold()
    evidence.collect(sdk, site_entries, website_info["id"], snapshot, org_anchor_id, operator)
    mentioned_products: set[str] = set()
    excluded_new_ids: set[str] = set()
    team_members: dict[str, dict[str, str]] = {}
    anchor_person = anchors.get("person") or {}
    if person_anchor_id and str(anchor_person.get("name") or "").strip():
        found, role, role_page_url = _host_team_evidence(
            site_entries, str(anchor_person.get("name")), host_tokens
        )
        if found and role:
            team_members[person_anchor_id] = {
                "role": role,
                "page_url": role_page_url or primary_url,
            }
    for entry in page_entries:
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
                if is_new and str(props.get("proposedBy") or "") != "website_seed":
                    excluded_new_ids.add(str(eid))
                continue
            if token == "organization" and str(eid) != org_anchor_id:
                # Named customer/partner organizations are not auto-extracted.
                if is_new:
                    excluded_new_ids.add(str(eid))
                continue
            if token == "naturalperson":
                name = _entity_name(props, str(eid))
                found, role, role_page_url = _host_team_evidence(
                    site_entries, name, host_tokens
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
                name = str(props.get("websiteProductName") or _entity_name(props, str(eid)))
                products_found[eid] = name
                key = evidence.key(name)
                if _site_mentions(name, entry["text"]):
                    mentioned_products.add(eid)
                if entry in site_entries:
                    if is_new:
                        evidence.drafts[eid] = key
                    # Never adopt a curated product simply because a Source references it.
                    seeded = (
                        props.get("siteOrigin") == origin
                        and "websiteSeedCanonical" in props
                        and _site_origin(str(props.get("sourceUrl") or "")) == origin
                    )
                    if seeded and eid not in evidence.drafts:
                        evidence.retained[eid] = key
                    roles = entry["site_roles"].get(key, ())
                    if (is_new or seeded) and (
                        "product" in roles or (
                            ("unknown" in roles or "unverified" in roles) and eid not in product_sources
                        )
                    ):
                        product_sources[eid] = str(entry["source_url"])
            entity_rows.append(
                (str(eid), list(labels or ()), dict(props or {}), str(entry["source_url"]))
            )

    # An extra product is not a duplicate. Only discard ungrounded drafts
    # from this import. A plan can still have real, independently sourced terms.
    product_roles = {
        eid: evidence.roles.get(evidence.key(name), set())
        for eid, name in products_found.items()
    }
    own = {eid for eid, roles in product_roles.items() if roles - {"unknown"} == {"product"}}
    excluded_names = {
        key for key, kinds in evidence.roles.items()
        if kinds - {"unknown", "unverified"} and kinds.isdisjoint({"product", "conflict"})
    }
    non_products = {
        eid for eid, name in products_found.items()
        if evidence.key(name) in excluded_names
    }
    unsupported = (products_found.keys() & new_entity_ids) - mentioned_products
    excluded_new_ids.update(unsupported - non_products)
    for eid, key in evidence.drafts.items():
        if key in excluded_names and eid not in evidence.removed:
            sdk.delete_knowledge(eid)
            evidence.removed.add(eid)
            snapshot["entities"].pop(eid, None)
    # A retry can inherit a price-only suggestion from a prior page commit.
    # Withdraw it from the preview without deleting the earlier record.
    for eid, key in evidence.retained.items():
        if key in excluded_names:
            evidence.removed.add(eid)
            props = snapshot["entities"].get(eid, (None, {}))[1]
            if props.get("websiteSeedCanonical"):
                sdk.update_knowledge(eid, websiteSeedCanonical=False)
                props["websiteSeedCanonical"] = False
        else:
            evidence.removed.discard(eid)

    if excluded_new_ids:
        _delete_new_points_about(
            sdk, excluded_new_ids, new_point_ids.union(point_text),
            unsupported_products=unsupported, page_text=point_text,
        )
        for eid in excluded_new_ids:
            _delete_entity_quietly(sdk, eid)
            evidence.drafts.pop(eid, None)

    candidates = [
        (eid, products_found[eid]) for eid in product_sources
        if eid not in excluded_new_ids and (
            product_roles[eid] <= {"product", "unknown"}
            or product_roles[eid] <= {"unknown", "unverified"}
        )
    ]
    suggested = [(eid, name) for eid, name in candidates if eid in own]
    canonical_product_id, product_name, product_url = _select_product_proposal(
        sdk, site_title=site_title, homepage_url=primary_url,
        candidates=suggested or candidates, sources=product_sources, origin=origin, snapshot=snapshot,
    )
    for eid in product_sources.keys() & new_entity_ids:
        if eid != canonical_product_id and eid not in (excluded_new_ids | non_products):
            sdk.update_knowledge(eid, siteOrigin=origin, websiteSeedCanonical=False,
                                 sourceUrl=product_sources[eid])
    for eid, name in candidates:
        if eid in own and org_anchor_id:
            evidence.claims[evidence.key(name)] = (eid, org_anchor_id)
    if ownership is None:
        evidence.apply(sdk, warnings)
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
                product_url,
            ),
        )

    product_text = next(
        (e["text"] for e in site_entries if e["source_url"] == product_url), ""
    )
    allow_new_proposal = primary_entry is not None and (
        homepage_url or website_info.get("created") or (urlsplit(primary_url).path or "/") == "/"
    )
    vp_args = dict(
        homepage_url=product_url or primary_url, homepage_text=product_text,
        product_name=product_name, product_id=canonical_product_id, origin=origin,
    )
    propose = bool(allow_new_proposal and canonical_product_id and product_text)
    if ownership is not None and propose:
        ownership.pending_vp = vp_args
    value_proposition = _ensure_value_proposition_proposal(
        sdk, **vp_args, allow_new_proposal=ownership is None and propose, snapshot=snapshot,
    )
    vp_id = str((value_proposition or {}).get("id") or "")

    for eid, labels, props, source_url in entity_rows:
        if eid == vp_id:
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
        if (
            token == "product"
            and eid != canonical_product_id
            and eid in (excluded_new_ids | non_products)
        ):
            continue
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
    proposals = {
        "product": {
            "id": canonical_product_id,
            "name": product_name,
            "kind": PRODUCT_KIND,
            "source_url": product_url,
        } if canonical_product_id else None,
        "value_proposition": value_proposition,
    }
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
        homepage_url=pages[0][0].url,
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
