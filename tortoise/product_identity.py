"""Product identity boundary for document and website extraction (#17068).

A ``product-strategy:product`` is a *whole offering the company sells*. Pricing
tiers, add-ons, deployment variants, release versions, marketing taglines and
legal defined-term aliases are not separate products, and one offering's
canonical name does not become a new product because a document calls it
"hosted X service", "the Service", "X 4" or "X Personal".

The extractor prompt carries the vocabulary boundary; this module is the
deterministic safety net. It is deliberately **structural**: names are folded by
normalized token content, a small closed set of commercial suffixes/tier labels,
defined-term definitions read from the document, and grounding in the document
text. It is not a list of product or competitor names and it never merges two
genuine product names (``Quill`` and ``Ink`` stay distinct).

The same analysis drives two seams:

* the document-mode payload normalizer in ``TortoiseSDK._extract_session_v2``
  (fold product aliases, drop non-product commercial terms, reattach claims to
  the product they name or describe); and
* the website seed, which passes the homepage title and products already known
  for the site origin as context so a pricing-first page and a homepage-first
  page produce the same product set.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

PRODUCT_KIND = "product-strategy:product"
VALUE_PROPOSITION_KIND = "product-strategy:valueProposition"

#: Generic offering words: they name *how* an offering is packaged/delivered,
#: never a distinct offering. A name whose whole content is drawn from this
#: set (``the Service``, ``hosted Service``) is a defined-term alias at best.
GENERIC_OFFERING_WORDS = frozenset({
    "the", "a", "an", "our", "your",
    "service", "services", "product", "products", "offering", "offerings",
    "platform", "platforms", "software", "application", "applications",
    "app", "apps", "solution", "solutions", "subscription", "subscriptions",
    "package", "packages", "plan", "plans", "tool", "tools", "system",
    "systems", "suite", "suites", "cloud", "saas", "online", "hosted",
    "managed", "selfhosted", "official", "edition", "editions", "tier",
    "tiers", "version", "versions",
})

#: Deployment/packaging qualifiers that turn a product name into a variant of
#: the same offering ("Tortoise Cloud", "hosted Tortoise service").
_VARIANT_OFFERING_WORDS = frozenset({
    "hosted", "cloud", "managed", "online", "saas", "selfhosted", "service",
    "services", "platform", "instance", "edition",
})

#: Standard commercial plan labels. A tier label only marks a commercial term
#: when it is an *affix* of a real product name or appears in pricing context;
#: a company whose product is literally named "Pro" is kept by grounding and
#: the brand/title match.
TIER_WORDS = frozenset({
    "free", "pro", "plus", "starter", "basic", "premium", "enterprise",
    "business", "personal", "growth", "scale", "hobby",
    "solo", "individual", "standard", "advanced", "ultimate", "custom",
    "trial", "lite", "essentials", "professional", "max", "ultra", "payg",
    "dedicated", "community", "developer", "developers", "student",
    "students", "nonprofit", "nonprofits", "startup", "startups", "education",
    "academic",
})

#: Package/bundle words that turn a product name into a variant of it.
COMMERCIAL_SUFFIX_WORDS = frozenset({
    "package", "plan", "tier", "edition", "bundle", "addon", "addons",
    "module", "plugin", "extension", "feature", "features",
})

_COMMERCIAL_CONTEXT_RE = re.compile(
    r"(?:[$€£¥]\s*\d"
    r"|\b(?:usd|eur|gbp|cad|aud|jpy)\b"
    r"|\b(?:per|/)\s*(?:month|mo|year|yr|seat|user|workspace|org|organization)\b"
    r"|\b(?:monthly|annually|annual|yearly|billing|billed|subscription|pricing"
    r"|price|priced|plans?|packages?|tiers?|add-?ons?|bundles?|free\s+trial"
    r"|trial|discount|% ?off|billed)\b)",
    re.IGNORECASE,
)

_DEFINED_TERM_PATTERNS = (
    re.compile(
        r"[\"“']([^\"”']{1,60})[\"”']\s*(?:means|shall mean|refers to|is defined as)\b"
    ),
    re.compile(
        r"\b(?:hereinafter|hereafter)\s+(?:called\s+|referred to as\s+)?(?:the\s+)?[\"“']?"
        r"([A-Z][\w &./-]{1,50})[\"”']?\s*(?:means|shall mean|refers to|is defined as)\b"
    ),
)

#: Words that make a definition tail prose rather than a product name.
_DEFINITION_STOPWORDS = frozenset({
    "a", "an", "the", "this", "that", "these", "those", "it", "its", "we", "us",
    "our", "your", "their", "they", "he", "she", "his", "her", "is", "are", "was",
    "were", "be", "been", "being", "to", "of", "for", "and", "or", "in", "on",
    "with", "by", "as", "at", "from", "will", "can", "should", "would",
    "could", "may", "might", "must", "do", "does", "did", "has", "have", "had",
    "not", "no", "yes", "way", "ways", "fastest", "best", "better", "great",
    "good", "more", "most", "less", "least", "new", "old", "all", "any", "some",
    "which", "who", "what", "when", "where", "how", "why",
})


def _definition_name(tail: str) -> str:
    """Return a name-shaped definition target, or ``""`` for prose.

    ``"Service" means the hosted Tortoise service`` names ``Tortoise``;
    ``"Quill" means the fastest way to focus`` or ``refers to our project
    management tool`` is a description, not a product rename.
    """
    sentence = re.split(r"[.\n;!?]", str(tail or ""), maxsplit=1)[0].strip()
    if not sentence:
        return ""
    phrase = re.split(
        r",|\b(?:that|which|who|used|to|for|is|are|was|were|we|our|you|your|"
        r"they|their|it|its)\b",
        sentence, maxsplit=1, flags=re.IGNORECASE,
    )[0].strip()
    phrase = re.sub(r"^(?:the|a|an|our|your|its|their)\s+", "", phrase,
                    flags=re.IGNORECASE).strip()
    phrase = phrase.strip("\"'“”‘’ ").strip()
    words = re.findall(r"[A-Za-z0-9][\w&+.'-]*", phrase)
    if not words or len(words) > 5:
        return ""
    if any(word.casefold() in _DEFINITION_STOPWORDS for word in words):
        return ""
    target = _strip_generic_edges(name_tokens(phrase))
    if not target or len(target) > 3:
        return ""
    substantive = [
        word for word in words
        if word.casefold() not in GENERIC_OFFERING_WORDS
        and word.casefold() not in _DEFINITION_STOPWORDS
    ]
    if not substantive or not all(word[:1].isupper() for word in substantive):
        return ""
    return phrase

_WORD_RE = re.compile(r"[a-z0-9]+")
_HEADING_STRIP_RE = re.compile(r"^[\s#>*_`~\-–—|:.!?]+|[\s#>*_`~\-–—|:.!?]+$")


def is_product_kind(kind: object) -> bool:
    """True for the canonical product kind in any declared spelling."""
    raw = str(kind or "").strip().casefold()
    return raw.rsplit(":", 1)[-1].replace("-", "").replace("_", "") == "product"


def is_value_proposition_kind(kind: object) -> bool:
    raw = str(kind or "").strip().casefold()
    return raw.rsplit(":", 1)[-1].replace("-", "").replace("_", "") == "valueproposition"


def name_tokens(name: object) -> list[str]:
    """Lowercase alphanumeric tokens (hyphens are separators)."""
    return _WORD_RE.findall(str(name or "").casefold())


def name_key(name: object) -> str:
    return " ".join(name_tokens(name))


def _strip_articles(tokens: list[str]) -> list[str]:
    out = list(tokens)
    while out and out[0] in {"the", "a", "an", "our", "your"}:
        out = out[1:]
    return out


def _strip_generic_edges(tokens: list[str]) -> list[str]:
    out = _strip_articles(tokens)
    changed = True
    while changed and out:
        changed = False
        while out and out[0] in GENERIC_OFFERING_WORDS:
            out = out[1:]
            changed = True
        while out and out[-1] in GENERIC_OFFERING_WORDS:
            out = out[:-1]
            changed = True
    return out


def _defined_terms(text: str) -> dict[str, str]:
    """Defined-term aliases found in the document, keyed by normalized tokens.

    Only a name-shaped target is recorded: a prose definition ("the fastest way
    to focus", "our project management tool") must not rename the product.
    """
    found: dict[str, str] = {}
    for pattern in _DEFINED_TERM_PATTERNS:
        for match in pattern.finditer(text or ""):
            term = str(match.group(1) or "").strip()
            key = name_key(term)
            if not key or len(key) > 60:
                continue
            tail = text[match.end(): match.end() + 240]
            target = _definition_name(tail)
            if target:
                found.setdefault(key, target)
    return found


def _is_title_or_brand_match(tokens: list[str], brand_tokens: set[str]) -> bool:
    if not tokens or not brand_tokens:
        return False
    return set(tokens) <= brand_tokens or brand_tokens <= set(tokens)


_TITLE_NOISE = frozenset({
    "home", "welcome", "index", "page", "official", "site", "pricing",
    "price", "plans", "features", "feature", "product", "products", "about",
    "docs", "blog", "terms", "privacy", "contact", "login", "signup", "app",
})


def _brand_tokens(title: str, brand: str, source_url: str) -> set[str]:
    tokens: set[str] = set()
    for value in (brand, title):
        toks = [t for t in name_tokens(value) if t not in _TITLE_NOISE]
        tokens.update(toks)
    if source_url:
        host = str(source_url).split("://", 1)[-1].split("/", 1)[0].split(":", 1)[0]
        labels = [part for part in host.casefold().split(".") if part and part != "www"]
        if labels:
            tokens.update(name_tokens(labels[0]))
    return {t for t in tokens if t and t not in GENERIC_OFFERING_WORDS}


def _surface_from_original(name: str, base_tokens: Sequence[str]) -> str:
    """Recover the candidate's own base spelling from its contiguous tokens."""
    if not base_tokens:
        return ""
    words = re.findall(r"[A-Za-z0-9][\w&+.'-]*", str(name or ""))
    token_spans: list[tuple[int, list[str]]] = []
    for index, word in enumerate(words):
        token_spans.append((index, name_tokens(word)))
    wanted = list(base_tokens)
    for start in range(len(token_spans)):
        collected: list[str] = []
        for index, toks in token_spans[start:]:
            collected.extend(toks)
            if collected == wanted:
                return " ".join(words[start: index + 1])
            if len(collected) > len(wanted):
                break
    return ""


def deployment_variant_base(name: str) -> str:
    """Return the base spelling stripped of a deployment qualifier, or ``""``."""
    core = _strip_articles(name_tokens(name))
    stripped = _strip_generic_edges(name_tokens(name))
    if not stripped or stripped == core:
        return ""
    if not ((set(core) - set(stripped)) & _VARIANT_OFFERING_WORDS):
        return ""
    return _surface_from_original(name, stripped)


def _surface_for_tokens(
    tokens: Sequence[str], title: str, brand: str
) -> str:
    """Recover the document/site spelling for a token sequence, if present."""
    wanted = " ".join(tokens)
    if not wanted:
        return ""
    for value in (brand, title):
        words = re.findall(r"[\w+&'-]+", str(value or ""))
        for start in range(len(words)):
            for size in range(len(tokens), 0, -1):
                if start + size > len(words):
                    continue
                candidate = " ".join(words[start:start + size])
                if name_key(candidate) == wanted:
                    return candidate.strip(" -|—")
    return ""


def _find_mentions(text: str, name: str) -> list[re.Match[str]]:
    toks = name_tokens(name)
    if not toks:
        return []
    pattern = r"(?<!\w)" + r"[\W_]+".join(re.escape(t) for t in toks) + r"(?!\w)"
    return list(re.finditer(pattern, text or "", flags=re.IGNORECASE))


def _mention_contexts(text: str, name: str) -> list[str]:
    """Sentence/line contexts that mention ``name`` (never the whole paragraph)."""
    units: list[str] = []
    for raw_line in (text or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        # Keep headings as their own unit, and split prose into sentences so a
        # pricing sentence later on a line does not colour an unrelated one.
        parts = re.split(r"(?<=[.!?])\s+", line)
        units.extend(part.strip() for part in parts if part.strip())
    return [unit for unit in units if _find_mentions(unit, name)]


def _is_heading_only(text: str, name: str, title: str) -> str:
    """Return ``"heading"`` when every mention is a standalone heading/title."""
    contexts = _mention_contexts(text, name)
    title_norm = name_key(title)
    key = name_key(name)
    if not contexts:
        if key and key in title_norm:
            return "heading"
        return ""
    for context in contexts:
        stripped = _HEADING_STRIP_RE.sub("", context).strip()
        if stripped.casefold() == str(name).strip().casefold():
            continue
        if re.match(r"^(?:#{1,6}\s+|title\s*[:=])", context, flags=re.IGNORECASE):
            continue
        return ""
    return "heading"


def _commercial_label(name: str) -> bool:
    """A name made only of tier/package/offering words names a plan, not a product."""
    toks = _strip_articles(name_tokens(name))
    if not toks:
        return False
    return not (set(toks) - (TIER_WORDS | COMMERCIAL_SUFFIX_WORDS | GENERIC_OFFERING_WORDS))


_PLAN_NOUN = r"(?:pricing\s+plans?|plans?|packages?|tiers?|add-?ons?|bundles?|editions?)"


def _explicit_plan_context(text: str, names: Sequence[str]) -> bool:
    """True only when every mention names the candidate AS a plan/tier/add-on.

    A bare word like "plan" elsewhere in the sentence (``Quill helps teams plan
    projects``) is the verb, not a commercial classification. The qualifier must
    sit adjacent to the candidate name itself.
    """
    contexts: list[str] = []
    for nm in names:
        contexts.extend(_mention_contexts(text, nm))
    if not contexts:
        return False
    for ctx in contexts:
        matched = False
        for nm in names:
            toks = name_tokens(nm)
            if not toks:
                continue
            name_re = r"(?<!\w)" + r"[\W_]+".join(re.escape(t) for t in toks) + r"(?!\w)"
            if re.search(
                name_re + r"\s+(?:is\s+(?:a|an|the)\s+)?pricing\s+" + _PLAN_NOUN + r"\b"
                r"|" + name_re + r"\s*[:—–-]\s*(?:pricing\s+)?" + _PLAN_NOUN + r"\b"
                r"|" + name_re + r"\s+is\s+(?:a|an|the)\s+(?:pricing\s+)?"
                + _PLAN_NOUN + r"\b",
                ctx, flags=re.IGNORECASE,
            ) or re.search(
                r"\b(?:pricing\s+)?" + _PLAN_NOUN
                + r"\s+(?:called|named)\s+" + name_re,
                ctx, flags=re.IGNORECASE,
            ):
                matched = True
                break
        if not matched:
            return False
    return True


def _has_sentence_shape(name: str, text: str, title: str) -> bool:
    """A multi-word headline with sentence punctuation is a tagline, not a name."""
    value = str(name or "").strip()
    if not value:
        return False
    if value.endswith((".", "!", "?")):
        return True
    words = value.split()
    return len(words) >= 6


@dataclass
class ProductAnalysis:
    """Result of the deterministic product-identity pass."""

    kept: list[str] = field(default_factory=list)
    aliases: dict[str, str] = field(default_factory=dict)
    dropped: dict[str, str] = field(default_factory=dict)
    canonical: str = ""
    warnings: list[str] = field(default_factory=list)


class _UnionFind:
    def __init__(self, items: Iterable[str]) -> None:
        self.parent = {item: item for item in items}

    def find(self, item: str) -> str:
        while self.parent[item] != item:
            self.parent[item] = self.parent[self.parent[item]]
            item = self.parent[item]
        return item

    def union(self, a: str, b: str) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra == rb:
            return
        if ra < rb:
            self.parent[rb] = ra
        else:
            self.parent[ra] = rb


def analyze_products(
    names: Sequence[str],
    *,
    text: str = "",
    title: str = "",
    brand: str = "",
    source_url: str = "",
    known_products: Sequence[str] = (),
) -> ProductAnalysis:
    """Classify product candidates and fold aliases/commercial terms.

    The result is order-independent: candidates are processed in normalized
    key order, so a reversed document/page order produces the same canonical
    spelling and the same kept set.
    """
    title_tokens = set(name_tokens(title))
    brand_tokens = _brand_tokens(title, brand, source_url)
    known = {name_key(p): str(p).strip() for p in known_products if str(p).strip()}
    defined = _defined_terms(text)

    # One candidate per normalized key (original spelling kept deterministically).
    by_key: dict[str, str] = {}
    for raw in names:
        name = str(raw or "").strip()
        key = name_key(name)
        if not key:
            continue
        if key not in by_key or name < by_key[key]:
            by_key[key] = name
    if not by_key:
        return ProductAnalysis()

    keys = sorted(by_key)
    uf = _UnionFind(keys)
    meta: dict[str, dict[str, Any]] = {}

    for key in keys:
        raw_tokens = name_tokens(by_key[key])
        core = _strip_articles(raw_tokens)
        stripped = _strip_generic_edges(raw_tokens)
        generic_only = not stripped or not (set(core) - GENERIC_OFFERING_WORDS)
        variant_kind = ""
        base_tokens = list(stripped)
        if base_tokens:
            # version suffix: X 4 / X v5 / X 2.0
            while base_tokens and re.fullmatch(
                r"(?:v\d+|\d{1,2})(?:\.\d+)*", base_tokens[-1]
            ):
                base_tokens.pop()
                variant_kind = "variant"
            # commercial tier/package suffix: X Personal / X Pro / X package
            while base_tokens and (
                base_tokens[-1] in TIER_WORDS
                or base_tokens[-1] in COMMERCIAL_SUFFIX_WORDS
            ):
                base_tokens.pop()
                if not variant_kind:
                    variant_kind = "commercial"
        removed_generic = set(core) - set(stripped)
        if (base_tokens and not variant_kind
                and removed_generic & _VARIANT_OFFERING_WORDS):
            variant_kind = "alias"
        base_key = " ".join(base_tokens)
        defined_text = ""
        for def_key in (key, " ".join(core)):
            if def_key and defined.get(def_key):
                defined_text = defined[def_key]
                target = _strip_generic_edges(name_tokens(defined_text))
                if target:
                    base_tokens = list(target)
                    base_key = " ".join(target)
                    variant_kind = variant_kind or "alias"
                    break
        match_tokens = list(base_tokens) or core
        meta[key] = {
            "tokens": raw_tokens,
            "core": core,
            "stripped_tokens": stripped,
            "base_key": base_key,
            "base_tokens": list(base_tokens),
            "defined_text": defined_text,
            "variant_kind": variant_kind,
            "generic_only": generic_only,
            "brand_match": bool(match_tokens)
            and _is_title_or_brand_match(match_tokens, brand_tokens),
            "title_match": bool(match_tokens)
            and bool(set(match_tokens) == title_tokens),
            "known_match": key in known or base_key in known,
        }

    # Union candidates whose structural base key is the same.
    by_base: dict[str, list[str]] = {}
    for key in keys:
        base = meta[key]["base_key"]
        if base:
            by_base.setdefault(base, []).append(key)
    for group in by_base.values():
        for other in group[1:]:
            uf.union(group[0], other)

    # A generic-only alias ("the Service", "hosted Service") joins the single
    # non-generic cluster in the document, if there is exactly one.
    clusters: dict[str, list[str]] = {}
    for key in keys:
        clusters.setdefault(uf.find(key), []).append(key)
    non_generic_clusters = [
        root for root, members in clusters.items()
        if any(not meta[m]["generic_only"] for m in members)
    ]
    if len(non_generic_clusters) == 1:
        only_root = non_generic_clusters[0]
        for key in keys:
            if meta[key]["generic_only"]:
                uf.union(only_root, key)

    # Strict-prefix variant: "Plausible" / "Plausible Analytics". Only when the
    # shorter key is a prefix of exactly ONE other candidate and one of the two
    # matches the document/site brand or title (never collapse Acme CRM and
    # Acme Analytics into two products under the shared prefix Acme).
    for key in keys:
        toks = meta[key]["core"]
        if not toks:
            continue
        extensions = [
            other for other in keys
            if other != key and meta[other]["core"][: len(toks)] == toks
            and len(meta[other]["core"]) > len(toks)
        ]
        if len(extensions) != 1:
            continue
        other = extensions[0]
        if (meta[key]["brand_match"] or meta[key]["title_match"]
                or meta[other]["brand_match"] or meta[other]["title_match"]):
            uf.union(key, other)

    # Rebuild clusters and pick one canonical spelling / disposition.
    clusters = {}
    for key in keys:
        clusters.setdefault(uf.find(key), []).append(key)

    text_lines = text or ""
    all_text = f"{title}\n{text_lines}" if title else text_lines

    def score(key: str) -> tuple:
        m = meta[key]
        if m["known_match"]:
            match = 3
        elif m["title_match"]:
            match = 2
        elif m["brand_match"]:
            match = 1
        else:
            match = 0
        return (
            match,
            0 if m["generic_only"] else 1,
            0 if not m["variant_kind"] else -1,
            -len(m["core"]),
            # deterministic last tiebreak: lexicographically smallest key sorts first
        )

    analysis = ProductAnalysis()
    for _root, members in sorted(clusters.items()):
        # A cluster's canonical is the member with the strongest title/brand/
        # known match; ties prefer the shortest core name, deterministically.
        best_key = max(
            sorted(members),
            key=lambda k: (score(k), -keys.index(k)),
        )
        canonical_name = by_key[best_key]
        # A store-bound rewrite (S3 stage-1 reuse of an earlier node) can hand
        # us an older casing of the page's own title ("ink pro" for a page
        # titled "Ink Pro"). Recover the title's surface spelling when the
        # candidate is all-lowercase, while a known stored spelling wins and an
        # already-cased candidate is never down-cased by a lowercase title
        # (#18072).
        if (title_tokens and meta[best_key]["core"]
                and set(meta[best_key]["core"]) == title_tokens):
            core_key = " ".join(meta[best_key]["core"])
            known_surface = (known.get(core_key)
                             or known.get(name_key(canonical_name)))
            title_surface = _surface_for_tokens(
                meta[best_key]["core"], title, brand)
            if known_surface:
                canonical_name = known_surface
            elif (title_surface
                  and title_surface != title_surface.lower()
                  and (canonical_name == canonical_name.lower()
                       or name_key(canonical_name) != core_key)):
                canonical_name = title_surface
            # A leading article (or another stripping rewrite) can change the
            # normalized key, not just casing. Keep the alias so the payload
            # entity and its references are renamed with the canonical; the
            # self-alias cleanup below drops case-only entries that
            # `spelling_rewrite` already covers.
            if (canonical_name != by_key[best_key]
                    and name_key(canonical_name)
                    != name_key(by_key[best_key])):
                analysis.aliases[by_key[best_key]] = canonical_name
        all_generic = all(meta[m]["generic_only"] for m in members)

        grounded = any(_find_mentions(all_text, by_key[m]) for m in members)
        if not grounded and not meta[best_key]["known_match"]:
            for m in members:
                analysis.dropped[by_key[m]] = "ungrounded"
            continue

        if all_generic:
            # A generic defined-term alias is not a product of its own. When the
            # document defines it as a named offering, carry that offering; on a
            # page where the site already has exactly one product it names that
            # product; a generic-word product matching the site title/known set
            # (e.g. a site literally named "Platform") stays; otherwise drop it.
            if meta[best_key]["base_key"]:
                defined_text = meta[best_key].get("defined_text") or ""
                surface = (
                    _surface_for_tokens(
                        meta[best_key]["base_tokens"], title, brand)
                    or _surface_for_tokens(
                        meta[best_key]["base_tokens"], defined_text, "")
                )
                if surface:
                    analysis.kept.append(surface)
                    for m in members:
                        if by_key[m] != surface:
                            analysis.aliases[by_key[m]] = surface
                    continue
            if meta[best_key]["title_match"] or meta[best_key]["known_match"]:
                surface = (
                    _surface_for_tokens(meta[best_key]["core"], title, brand)
                    or canonical_name
                )
                analysis.kept.append(surface)
                for m in members:
                    if by_key[m] != surface:
                        analysis.aliases[by_key[m]] = surface
                continue
            if len(known) == 1:
                target = next(iter(known.values()))
                for m in members:
                    analysis.aliases[by_key[m]] = target
                if not analysis.canonical:
                    analysis.canonical = target
                continue
            for m in members:
                analysis.dropped[by_key[m]] = "generic"
            continue

        # Commercial / tagline classification applies to the cluster as a whole.
        if (_commercial_label(canonical_name)
                or _explicit_plan_context(all_text, [by_key[m] for m in members])) and not (
            meta[best_key]["title_match"] or meta[best_key]["known_match"]
        ):
            for m in members:
                analysis.dropped[by_key[m]] = "commercial"
            continue

        # A known/title/brand product keeps its name; a variant-only cluster
        # whose best member is a tier/variant of an unknown base is dropped.
        if (meta[best_key]["variant_kind"]
                and not (title_tokens
                         and set(meta[best_key]["core"]) == title_tokens)):
            # Try folding onto another kept cluster whose key equals the base.
            base = meta[best_key]["base_key"]
            target_key = next(
                (k for k in members
                 if k != best_key and meta[k]["base_key"] == base
                 and not meta[k]["variant_kind"]),
                "",
            ) or next(
                (k for k in keys
                 if k != best_key and meta[k]["base_key"] == base
                 and not meta[k]["variant_kind"]),
                "",
            )
            target = by_key[target_key] if target_key else ""
            if target:
                if target not in analysis.kept:
                    analysis.kept.append(target)
                for m in members:
                    if by_key[m] != target:
                        analysis.aliases[by_key[m]] = target
                continue
            if _explicit_plan_context(all_text, [by_key[m] for m in members]):
                for m in members:
                    analysis.dropped[by_key[m]] = "commercial"
                continue
            known_target = known.get(base)
            defined_text = meta[best_key].get("defined_text") or ""
            surface = (
                known_target
                or _surface_from_original(by_key[best_key], meta[best_key]["base_tokens"])
                or _surface_for_tokens(meta[best_key]["base_tokens"], defined_text, "")
                or _surface_for_tokens(meta[best_key]["base_tokens"], title, brand)
            )
            if surface:
                # A tier/version variant ("Basecamp Personal", "Acme CRM Pro")
                # keeps the stripped base offering, not a brand name invented
                # from the site title.
                canonical_name = surface
                if canonical_name not in analysis.kept:
                    analysis.kept.append(canonical_name)
                for m in members:
                    if by_key[m] != canonical_name:
                        analysis.aliases[by_key[m]] = canonical_name
                continue
            for m in members:
                analysis.dropped[by_key[m]] = "commercial"
            continue

        if not (meta[best_key]["brand_match"] or meta[best_key]["title_match"]
                or meta[best_key]["known_match"]):
            if _is_heading_only(all_text, canonical_name, title) == "heading":
                for m in members:
                    analysis.dropped[by_key[m]] = "tagline"
                continue
            if _has_sentence_shape(canonical_name, text_lines, title):
                for m in members:
                    analysis.dropped[by_key[m]] = "tagline"
                continue

        # Member with a commercial variant suffix is a tier/alias of the kept
        # canonical (e.g. Basecamp Personal -> Basecamp), never a second product.
        for m in members:
            if m == best_key:
                continue
            if meta[m]["variant_kind"]:
                analysis.aliases[by_key[m]] = canonical_name
            else:
                analysis.aliases[by_key[m]] = canonical_name
        analysis.kept.append(canonical_name)

    if analysis.kept:
        analysis.kept = sorted(analysis.kept, key=lambda n: (name_key(n), n))
        # Suggested canonical: prefer a known/title/brand match, else the first
        # kept name deterministically.
        analysis.canonical = (
            analysis.kept[0] if len(analysis.kept) == 1 else _suggest_canonical(
            analysis.kept, title_tokens=title_tokens, brand_tokens=brand_tokens,
            known=known))
        if analysis.canonical not in analysis.kept:
            analysis.canonical = analysis.kept[0]
        for kept in analysis.kept:
            if kept != analysis.canonical:
                analysis.aliases.pop(analysis.canonical, None)

    # Drop aliases pointing to dropped names (or to themselves).
    for alias, target in list(analysis.aliases.items()):
        if name_key(alias) == name_key(target):
            analysis.aliases.pop(alias, None)
            continue
        if target in analysis.dropped:
            analysis.aliases.pop(alias, None)
            analysis.dropped[alias] = "alias"

    if analysis.aliases or analysis.dropped:
        parts = []
        if analysis.aliases:
            count = len(analysis.aliases)
            parts.append(
                f"Combined {count} product name variant{'s' if count != 1 else ''} "
                "into one product.")
        if analysis.dropped:
            count = len(analysis.dropped)
            parts.append(
                f"Ignored {count} label{'s' if count != 1 else ''} that "
                f"{'are' if count != 1 else 'is'} not a separate product.")
        analysis.warnings.append(" ".join(parts))
    return analysis


def _suggest_canonical(
    kept: Sequence[str],
    *,
    title_tokens: set[str],
    brand_tokens: set[str],
    known: Mapping[str, str],
) -> str:
    def rank(name: str) -> tuple:
        tokens = name_tokens(name)
        key = name_key(name)
        return (
            1 if key in known else 0,
            1 if set(tokens) == title_tokens and title_tokens else 0,
            1 if _is_title_or_brand_match(tokens, brand_tokens) else 0,
            -len(tokens),
            # deterministic earliest name lexicographically last in max -> invert
        )

    ordered = sorted(kept, key=lambda n: (name_key(n), n))
    best = ordered[0]
    best_rank = rank(best)
    for name in ordered[1:]:
        r = rank(name)
        if r > best_rank:
            best, best_rank = name, r
    return best


_MAKER_RE = re.compile(
    r"\b(?:makes?|offers?|sells?|builds?|provides?|develops?|launches?)\b",
    re.IGNORECASE,
)
#: Explicit third-party production markers. Incidental words like "customers"
#: or "integrates with" are NOT ownership evidence and must not turn an
#: explicit operator ownership sentence into a conflict.
_EXTERNAL_CONTEXT_RE = re.compile(
    r"\b(?:resold\s+by|distributed\s+by|white-?label(?:led)?\s+by)\b",
    re.IGNORECASE,
)
_PASSIVE_MAKER_RE = re.compile(
    r"\b(?i:built|made|offered|provided|developed|manufactured)\s+by\s+"
    r"((?i:our\s+[A-Za-z]+|we|us|the\s+company)"
    r"|[A-Z][\w&.-]*(?:\s+[A-Z][\w&.-]*){0,3})\b"
)
_MARKETING_MAKER_SUBJECT_RE = re.compile(
    r"^(?:our\s+)?(?:customers?|clients?|users?|people|fans?|community)\b",
    re.IGNORECASE,
)
_MARKETING_MAKER_TAIL_RE = re.compile(
    r"^\s+(?:better|great|easier|faster|stronger|smarter|possible|shine|work)\b",
    re.IGNORECASE,
)


def ownership_verdict(
    product_name: str,
    text: str,
    *,
    operator_names: Sequence[str] = (),
) -> str:
    """Return ``"owned"``, ``"external"``, ``"conflict"`` or ``"unknown"``.

    Ownership needs a *separately stated subject*: ``Atlas makes Quill`` / ``we
    offer Quill`` / ``Quill is our product``. A price sentence alone
    (``Quill costs $20/month``) is evidence of the offer, not of who owns it,
    and a partner sentence (``Rain makes Quill`` / ``our partner``) blocks the
    site operator from claiming it.
    """
    contexts = _mention_contexts(text, product_name)
    if not contexts:
        return "unknown"
    name_toks = name_tokens(product_name)
    if not name_toks:
        return "unknown"
    name_re = r"(?<!\w)" + r"[\W_]+".join(re.escape(t) for t in name_toks) + r"(?!\w)"
    operators = {
        " ".join(name_tokens(op)) for op in operator_names if str(op or "").strip()
    }
    operators.discard("")
    operator_tokens: set[str] = set()
    for op in operators:
        operator_tokens.update(op.split())
    owned = False
    external = False
    product_key = " ".join(name_toks)

    def _is_operator(subject: str) -> bool:
        subj_key = " ".join(name_tokens(subject))
        if not subj_key or subj_key in operators:
            return bool(subj_key)
        subj_tokens = set(subj_key.split())
        for op in operators:
            op_tokens = set(op.split())
            if subj_tokens and (subj_tokens <= op_tokens or op_tokens <= subj_tokens):
                return True
        return False

    def _is_product_self(subject: str) -> bool:
        subj_key = " ".join(name_tokens(subject))
        toks = set(subj_key.split())
        return bool(
            subj_key == product_key
            or (toks and (toks <= set(name_toks) or set(name_toks) <= toks))
        )

    for ctx in contexts:
        context_owned = False
        if _EXTERNAL_CONTEXT_RE.search(ctx):
            external = True
            continue
        passive = _PASSIVE_MAKER_RE.search(ctx)
        if passive:
            subject = passive.group(1).strip()
            subj_low = " ".join(name_tokens(subject))
            if (subj_low.startswith(("our ", "we", "us", "the company"))
                    or _is_operator(subject) or subj_low in {"we", "us"}):
                owned = True
                continue
            if not _is_product_self(subject):
                external = True
                continue
        # First-person ownership sentence ("We make Quill", "We offer Quill").
        if re.search(
            r"\b(?:we|our\s+team|the\s+company)\s+(?:also\s+)?"
            + _MAKER_RE.pattern + r"\s+(?:the\s+|a\s+|an\s+)?"
            r"(?:[\w&.-]+\s+){0,3}?" + name_re,
            ctx, flags=re.IGNORECASE,
        ) or re.search(
            r"\b(?:our|the\s+company'?s)\s+(?:product\s+|offering\s+)?" + name_re,
            ctx, flags=re.IGNORECASE,
        ) or re.search(
            name_re + r"\s+is\s+(?:our|the\s+company'?s)\b",
            ctx, flags=re.IGNORECASE,
        ):
            context_owned = True
        else:
            for op in operators:
                if re.search(
                    r"(?<!\w)" + re.escape(op) + r"(?!\w)[\w\s,]{0,30}?"
                    + _MAKER_RE.pattern + r"[\w\s,]{0,30}?" + name_re,
                    ctx, flags=re.IGNORECASE,
                ):
                    context_owned = True
                    break
        if context_owned:
            owned = True
            continue
        # A named OTHER maker before the product is external evidence; require
        # a capitalised subject (case-sensitive) and the product name after the
        # verb so product-as-subject / marketing copy is not a maker claim.
        named_maker = re.search(
            r"\b([A-Z][\w&.-]*(?:\s+[A-Z][\w&.-]*){0,3})\s+"
            r"(?i:" + _MAKER_RE.pattern + r")\s+"
            r"(?i:(?:the\s+|a\s+|an\s+)?(?:[\w&.-]+\s+){0,4}?" + name_re + r")",
            ctx,
        )
        if named_maker:
            subject = named_maker.group(1).strip()
            tail = ctx[named_maker.end(): named_maker.end() + 24]
            if (_MARKETING_MAKER_SUBJECT_RE.match(subject)
                    or _MARKETING_MAKER_TAIL_RE.match(tail)):
                continue
            if _is_operator(subject):
                owned = True
            elif not _is_product_self(subject):
                external = True
    if owned and external:
        return "conflict"
    if external:
        return "external"
    if owned:
        return "owned"
    return "unknown"


def product_mention_in(text: str, names: Sequence[str]) -> str:
    """Longest kept product name mentioned in ``text`` (deterministic)."""
    matches = [nm for nm in names if _find_mentions(text, nm)]
    if not matches:
        return ""
    matches.sort(key=lambda nm: (-len(name_tokens(nm)), name_key(nm)))
    return matches[0]


def _token_sequence_in(needle: list[str], haystack: list[str]) -> bool:
    if not needle or len(needle) > len(haystack):
        return False
    return any(
        haystack[i:i + len(needle)] == needle
        for i in range(len(haystack) - len(needle) + 1)
    )


def _dropped_endpoint_target(value: str, kept_names: Sequence[str]) -> str:
    """Resolve a dropped endpoint to a kept product by whole-token containment."""
    dropped_tokens = name_key(value).split()
    if not dropped_tokens:
        return ""
    candidates = [
        nm for nm in kept_names
        if _token_sequence_in(name_key(nm).split(), dropped_tokens)
    ]
    if not candidates:
        return ""
    candidates.sort(key=lambda nm: (-len(name_key(nm).split()), name_key(nm)))
    return candidates[0]


def normalize_document_payload(
    payload: dict,
    *,
    text: str,
    title: str = "",
    brand: str = "",
    source_url: str = "",
    known_products: Sequence[str] = (),
    relations: Sequence[dict] | None = None,
) -> tuple[dict, list[dict], ProductAnalysis]:
    """Fold/drop product candidates in a document-mode extraction payload.

    Returns ``(payload, relations, analysis)``; the caller appends
    ``analysis.warnings`` to the extraction warnings. Mutates the payload's
    entity/point/event reference lists in place so Layer-1's
    ``about_entities ⊆ entities`` contract holds after aliases are folded.
    """
    entities = payload.get("entities") or []
    product_entities = [
        e for e in entities
        if isinstance(e, dict) and is_product_kind(e.get("kind"))
    ]
    analysis = analyze_products(
        [str(e.get("name") or "") for e in product_entities],
        text=text, title=title, brand=brand, source_url=source_url,
        known_products=known_products,
    )
    kept_keys = {name_key(n): n for n in analysis.kept}
    known_names = {
        name_key(n): str(n).strip()
        for n in known_products if str(n or "").strip()
    }
    target_name_by_key = {**known_names, **kept_keys}
    alias_targets = {
        name_key(alias): target_name_by_key[name_key(target)]
        for alias, target in analysis.aliases.items()
        if name_key(target) in target_name_by_key
    }
    dropped_keys = {name_key(n) for n in analysis.dropped}
    spelling_rewrite = any(
        str(ent.get("name") or "").strip() != kept_keys.get(name_key(str(ent.get("name") or "")))
        for ent in product_entities
        if isinstance(ent, dict)
        and name_key(str(ent.get("name") or "")) in kept_keys
    )
    if not analysis.aliases and not analysis.dropped and not spelling_rewrite:
        return payload, list(relations or ()), analysis

    represented_keys = {
        name_key(str(ent.get("name") or ""))
        for ent in entities
        if isinstance(ent, dict) and is_product_kind(ent.get("kind"))
    }
    # When the canonical target of an alias is a synthesized base absent from
    # this payload (e.g. the only product is "Basecamp Personal" -> "Basecamp"),
    # promote one deterministic representative entity to carry the target name.
    alias_representative: dict[str, dict] = {}
    for ent in entities:
        if not isinstance(ent, dict) or not is_product_kind(ent.get("kind")):
            continue
        name = str(ent.get("name") or "").strip()
        key = name_key(name)
        target = alias_targets.get(key)
        if not target:
            continue
        target_key = name_key(target)
        if target_key in represented_keys:
            continue
        current = alias_representative.get(target_key)
        if current is None or (key, name) < (
            name_key(str(current.get("name") or "")),
            str(current.get("name") or ""),
        ):
            alias_representative[target_key] = ent
    kept_entities: list[Any] = []
    seen_products: set[str] = set()
    for ent in entities:
        if not isinstance(ent, dict):
            kept_entities.append(ent)
            continue
        name = str(ent.get("name") or "").strip()
        key = name_key(name)
        if is_product_kind(ent.get("kind")):
            if key in alias_targets:
                target = alias_targets[key]
                target_key = name_key(target)
                if (target_key not in represented_keys
                        and alias_representative.get(target_key) is ent
                        and target_key not in seen_products):
                    seen_products.add(target_key)
                    ent["name"] = kept_keys.get(target_key, target)
                    kept_entities.append(ent)
                continue
            if key in dropped_keys:
                continue
            if key in kept_keys:
                canonical = kept_keys[key]
                if key in seen_products:
                    continue
                seen_products.add(key)
                ent["name"] = canonical
                kept_entities.append(ent)
                continue
        kept_entities.append(ent)
    payload["entities"] = kept_entities
    kept_names = [
        str(e.get("name")) for e in kept_entities
        if isinstance(e, dict) and is_product_kind(e.get("kind"))
    ]

    def remap_ref(raw: object, context_text: str = "") -> str:
        name = str(raw or "").strip()
        if not name:
            return ""
        key = name_key(name)
        if key in alias_targets:
            return alias_targets[key]
        if key in dropped_keys:
            # A commercial term's claim belongs to the product it mentions, or
            # stays unattached (the point is evidence either way).
            return product_mention_in(context_text, kept_names)
        if key in kept_keys:
            return kept_keys[key]
        return name

    def remap_list(values: object, context_text: str) -> list[str] | None:
        if not isinstance(values, list):
            return None
        out: list[str] = []
        seen: set[str] = set()
        for value in values:
            mapped = remap_ref(value, context_text)
            if not mapped:
                continue
            mk = name_key(mapped)
            if mk in seen:
                continue
            seen.add(mk)
            out.append(mapped)
        return out

    dropped_points: list[str] = []
    surviving_points: list[dict] = []
    for pt in payload.get("points") or []:
        if not isinstance(pt, dict):
            surviving_points.append(pt)
            continue
        content = str(pt.get("content") or "")
        quote = str(pt.get("quote") or "")
        context = f"{content}\n{quote}"
        before = list(pt.get("about_entities") or [])
        about = remap_list(before, context)
        # An ungrounded claim whose every object was dropped is removal noise
        # (e.g. a fabricated tier with an invented quote); a grounded price
        # sentence survives with no product attachment.
        if about is not None:
            pt["about_entities"] = about
        slots = pt.get("slots")
        if isinstance(slots, dict):
            for role in ("subject", "object"):
                entries = slots.get(role)
                if isinstance(entries, list):
                    kept_entries = []
                    for entry in entries:
                        if isinstance(entry, dict):
                            mapped = remap_ref(entry.get("name"), context)
                            if not mapped:
                                continue
                            entry["name"] = mapped
                        kept_entries.append(entry)
                    slots[role] = kept_entries
        if before and not about:
            grounded = bool(
                (quote and _find_mentions(text, quote))
                or (content and _find_mentions(text, content))
            )
            if not grounded:
                dropped_points.append(str(pt.get("id") or content[:60]))
                continue
        surviving_points.append(pt)
    if dropped_points:
        payload["points"] = surviving_points
    for ev in payload.get("events") or []:
        if isinstance(ev, dict):
            context = str(ev.get("content") or "")
            about = remap_list(ev.get("about_entities"), context)
            if about is not None:
                ev["about_entities"] = about
            slots = ev.get("slots")
            if isinstance(slots, dict):
                for role in ("subject", "object"):
                    entries = slots.get(role)
                    if isinstance(entries, list):
                        kept_entries = []
                        for entry in entries:
                            if isinstance(entry, dict):
                                mapped = remap_ref(entry.get("name"), context)
                                if not mapped:
                                    continue
                                entry["name"] = mapped
                            kept_entries.append(entry)
                        slots[role] = kept_entries

    # Relations are assembled before the SDK write; map removed endpoints to
    # the canonical product or drop the edge (its statement point still holds
    # the assertion).
    out_relations: list[dict] = []
    for rel in relations or ():
        if not isinstance(rel, dict):
            out_relations.append(rel)
            continue
        new_rel = dict(rel)
        for field_name in ("src", "dst"):
            value = str(new_rel.get(field_name) or "").strip()
            key = name_key(value)
            if key in alias_targets:
                new_rel[field_name] = alias_targets[key]
            elif key in dropped_keys:
                base = _dropped_endpoint_target(value, kept_names)
                if base:
                    new_rel[field_name] = base
                else:
                    new_rel = {}
                    break
            elif key in kept_keys:
                new_rel[field_name] = kept_keys[key]
        if not new_rel:
            continue
        for field_name in ("stated_src", "stated_dst"):
            if field_name not in new_rel:
                continue
            value = str(new_rel.get(field_name) or "").strip()
            key = name_key(value)
            if key in alias_targets:
                new_rel[field_name] = alias_targets[key]
            elif key in dropped_keys:
                base = _dropped_endpoint_target(value, kept_names)
                if base:
                    new_rel[field_name] = base
                else:
                    new_rel.pop(field_name, None)
            elif key in kept_keys:
                new_rel[field_name] = kept_keys[key]
            continue
        if name_key(new_rel.get("src")) == name_key(new_rel.get("dst")):
            continue
        out_relations.append(new_rel)

    return payload, out_relations, analysis
