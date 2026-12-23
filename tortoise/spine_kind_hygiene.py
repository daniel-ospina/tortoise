"""Deterministic Business Spine kind-hygiene guard (#16987 / #16175 / #15909).

Routine coding-session extraction used to mint internal code symbols and raw
ticket references into customer-facing Business Spine kinds
(``product-strategy:*``, ``gtm:icp``, ``core:goal``). This module is the
offline-safe post-extraction guard that removes those SHAPE-DEFINED shapes
without any prompt change and without disabling extraction on agent sessions.

Call :func:`apply_spine_kind_hygiene` with a candidate entity's name, proposed
kind, and the declared-kind ``universe`` the admission test grades against. It
is pure and deterministic:

* ``keep`` — the kind is outside the Business Spine targets, or the name has
  none of the guarded shapes.
* ``reclassify`` — a code-symbol shape proposed for a Business Spine kind is
  routed to ``dev:code`` when the graph DECLARES that kind. Agent sessions
  remain a first-class extraction source (#15909 Decision 3).
* ``drop`` — a bare kind-echo (``"goal"``, ``"the product"``), a bare ticket
  reference (``"#16668"``, ``"PR #16976"``), or a code symbol in a graph whose
  universe declares no code kind (``code_symbol_no_declared_kind`` — never
  minted into a Business Spine kind, and never into an undeclared one).

⛔ The guard only classifies CLOSED-VOCABULARY / RIGID-FORMAT shapes (code
identifiers, file paths, ticket refs, kind echoes) — the class a regex can
decide. Generic or anaphoric noun phrases (``"the pause fix"``, ``"the pricing
page"``, ``"dispatch-scout"``) are a SEMANTIC judgment: surface heuristics
cannot separate them from real names, and three review rounds measured the
over-drop they cause. Those belong to #16175's extractor optimization loop /
#15903's nightly refinement, not here.
"""
from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

__all__ = [
    "BUSINESS_SPINE_KINDS",
    "apply_spine_kind_hygiene",
    "is_business_spine_kind",
    "is_code_or_noise_label",
]

#: Business Spine kinds the extractor must not pollute with code symbols or
#: ticket references — every kind declared by the product-strategy and gtm
#: packs (their manifests are the source of truth), plus `core:goal`.
BUSINESS_SPINE_NAMESPACES: frozenset[str] = frozenset({"product-strategy", "gtm"})
BUSINESS_SPINE_KINDS: frozenset[str] = frozenset({
    "product-strategy:capability",
    "product-strategy:competitiveAnalysis",
    "product-strategy:competitor",
    "product-strategy:component",
    "product-strategy:customer",
    "product-strategy:customerProblem",
    "product-strategy:customerSegment",
    "product-strategy:feature",
    "product-strategy:featureSpec",
    "product-strategy:interface",
    "product-strategy:jobToBeDone",
    "product-strategy:market",
    "product-strategy:marketResearch",
    "product-strategy:planningCycle",
    "product-strategy:product",
    "product-strategy:productSpec",
    "product-strategy:requirement",
    "product-strategy:useCase",
    "product-strategy:userJourney",
    "product-strategy:valueProposition",
    "product-strategy:workflow",
    "gtm:deal",
    "gtm:icp",
    "core:goal",
    "core:workflow",
})

_SPINE_LOCAL_KINDS: frozenset[str] = frozenset(
    k.rpartition(":")[2].casefold() for k in BUSINESS_SPINE_KINDS
)
_CORE_SPINE_KINDS: frozenset[str] = frozenset({"core:goal", "core:workflow"})

_DEV_CODE_KIND = "dev:code"
_CODE_KIND_SPELLINGS = frozenset({_DEV_CODE_KIND, "code"})

# ── code-symbol shapes ───────────────────────────────────────────────────────
#: A single alphanumeric token with ≥2 word boundaries is a code identifier
#: (`BusinessModelMap`, `assertAccountSurface`, `HTTPRequestHandler`). One
#: boundary is NOT shape-decidable: genuine brand spellings (GitHub, YouTube,
#: JavaScript, iPhone) share that shape.
_CAMEL_IDENTIFIER = re.compile(r"^[A-Za-z][A-Za-z0-9]*$")
#: Word boundaries inside an identifier token: lower/digit→Upper, and an
#: acronym run ending in a word (`HTTPRequestHandler` → HTTP|Request|Handler).
_CAMEL_BOUNDARY = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
_LEADING_UNDERSCORE = re.compile(r"^_[A-Za-z_][A-Za-z0-9_]*$")
#: A label beginning with a `:Type` ontology tag (`:Source canonical id`) is an
#: internal schema placeholder, never a customer-facing name (#17142).
_COLON_LABEL = re.compile(r"^:[A-Za-z]")
_CALL_EXPR = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]*\(\)$")
_SNAKE_CASE = re.compile(r"^[A-Za-z][A-Za-z0-9]*(?:_[A-Za-z0-9]+)+$")
_CODE_FILE_PATH = re.compile(
    r"^[\w./-]+\.(?:py|ts|tsx|js|jsx|sh|yaml|yml|json|sql|toml|ini|cfg|"
    r"css|html|go|rs|java|rb)$",
    re.IGNORECASE,
)
# `X.js` is how JS libraries and products are named (Node.js, Next.js, Vue.js);
# a JS/TS name counts as a file path unless its stem is a product name (a
# proper noun, or one of the closed list of lowercase library names). `*.ts`
# and `*.tsx` are source filenames, never product names.
_JS_ECOSYSTEM_EXTS = frozenset({"js", "jsx", "ts", "tsx"})
_JS_PRODUCT_STEMS = frozenset({
    "node", "next", "vue", "react", "express", "d3", "three", "nuxt",
    "angular", "svelte", "ember", "preact", "jquery", "socket", "chart",
    "moment", "lodash", "axios", "vite",
})
_SNAKE_STEM = re.compile(r"^_?[A-Za-z][A-Za-z0-9]*(?:_[A-Za-z0-9]+)+$")
_DOTTED_CODE_PATH = re.compile(
    r"^[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)+$"
)
#: A dotted name whose final segment is a TLD is a DOMAIN (`api.example.com`),
#: never a module path (`module.sub.attr`) — a closed-vocabulary check.
_DOMAIN_TLDS: frozenset[str] = frozenset({
    "com", "org", "net", "edu", "gov", "mil", "int", "io", "ai", "app",
    "dev", "co", "uk", "de", "fr", "es", "it", "nl", "se", "no", "fi", "dk",
    "pl", "pt", "eu", "ca", "us", "mx", "br", "au", "nz", "jp", "cn", "kr",
    "in", "sg", "ch", "at", "be", "ie", "il", "xyz", "info", "biz", "me",
    "tv", "sh", "gg", "cloud", "tech", "site", "online", "store", "shop",
    "page", "so", "to", "ly", "fm", "am", "travel", "agency", "solutions",
    "technology", "media", "design", "health", "global", "group", "team",
    "life", "world", "today", "news", "blog", "wiki", "academy", "education",
    "school", "institute", "foundation", "community", "network", "systems",
    "services", "works", "studio", "digital", "marketing", "consulting",
    "finance", "capital", "fund", "bank", "insurance", "legal", "law",
    "realty", "estate", "homes", "house", "land", "farm", "food", "restaurant",
    "hotel", "art", "photo", "video", "music", "games", "care", "clinic",
    "science", "engineering", "software", "computer", "email", "live",
})
_WWW_PREFIX = re.compile(r"^www\.", re.IGNORECASE)

# ── bare ticket / PR references ──────────────────────────────────────────────
_BARE_TICKET = re.compile(r"^#\d+$")
_LABELED_TICKET = re.compile(
    r"^(?:pr|pull\s+request|issue|ticket|bug)\s*#?\s*\d+$", re.IGNORECASE
)
_PREFIXED_TICKET = re.compile(
    r"^(?:issue|ticket|pr|bug|eng)[-_]?\d+$", re.IGNORECASE
)

# ── bare generic kind-echoes (closed vocabulary) ─────────────────────────────
# Derived from the spine kinds themselves so a newly declared pack kind is
# covered without editing a second list (a bare `workflow` / `capability` is a
# kind echo just like a bare `goal` / `product`).

def _kind_echo_spellings(kind: str) -> frozenset[str]:
    local = kind.rpartition(":")[2]
    spaced = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", local).casefold()
    return frozenset({local.casefold(), spaced})


_KIND_ECHO_BASES: frozenset[str] = frozenset(
    {"segment", "pain point", "problem"}
).union(
    *(_kind_echo_spellings(k) for k in BUSINESS_SPINE_KINDS)
)
_KIND_ECHOES: frozenset[str] = frozenset(
    _KIND_ECHO_BASES | {f"the {b}" for b in _KIND_ECHO_BASES}
)

# ── deictic session/process phrases ──────────────────────────────────────────
# ⛔ DELETED ON PURPOSE (see module docstring): a generic/anaphoric noun phrase
# is a semantic judgment, not a shape. The classes above are the guard.


def is_business_spine_kind(kind: object, universe: object = None) -> bool:
    """True for Business Spine kinds (namespaced or bare local spelling).

    A namespaced kind is Business Spine by NAMESPACE (`product-strategy:*`,
    `gtm:*`, `core:goal`), so a kind a pack adds later is covered without
    editing a list here; a bare local (`capability`, `goal`) needs the static
    set or the declared ``universe`` to attribute it.
    """
    k = str(kind or "").strip().casefold()
    if not k:
        return False
    if ":" in k:
        namespace, _, local = k.partition(":")
        if not local:
            return False
        return (
            namespace in BUSINESS_SPINE_NAMESPACES
            or k in _CORE_SPINE_KINDS
        )
    if k in _SPINE_LOCAL_KINDS:
        return True
    if universe is not None:
        return any(
            f"{ns}:{k}" in universe  # type: ignore[operator]
            for ns in BUSINESS_SPINE_NAMESPACES
        )
    return False


def _code_file_path_reason(name: str) -> str | None:
    if not _CODE_FILE_PATH.match(name):
        return None
    stem, _, ext = name.rpartition(".")
    if "/" in name or _SNAKE_STEM.match(stem):
        return "code_symbol_file_path"
    ext_fold = ext.casefold()
    if ext_fold in _JS_ECOSYSTEM_EXTS:
        if ext_fold in {"ts", "tsx", "jsx"}:
            return "code_symbol_file_path"
        # `X.js` is how JS libraries/products are named (Node.js, next.js,
        # d3.js); anything else with a `.js` suffix is a file.
        if stem.casefold() in _JS_PRODUCT_STEMS:
            return None
        return "code_symbol_file_path"
    return "code_symbol_file_path"


def _is_domain_like(name: str) -> bool:
    if _WWW_PREFIX.match(name):
        return True
    parts = name.casefold().split(".")
    return len(parts) >= 2 and parts[-1] in _DOMAIN_TLDS


def _code_symbol_reason(name: str) -> str | None:
    if _LEADING_UNDERSCORE.match(name):
        return "code_symbol_leading_underscore"
    if _COLON_LABEL.match(name):
        return "code_symbol_colon_label"
    if _CAMEL_IDENTIFIER.match(name) and len(_CAMEL_BOUNDARY.findall(name)) >= 2:
        return "code_symbol_camel_case"
    if _CALL_EXPR.match(name):
        return "code_symbol_call_expression"
    if _CODE_FILE_PATH.match(name):
        return _code_file_path_reason(name)
    if _SNAKE_CASE.match(name):
        return "code_symbol_snake_case"
    if _DOTTED_CODE_PATH.match(name) and not _is_domain_like(name):
        segments = name.split(".")
        # Reject single-letter dotted acronyms like `U.S.A` and require at
        # least one multi-character lowercase/underscore identifier segment.
        if any(
            len(seg) >= 2 and (seg.islower() or "_" in seg)
            for seg in segments
        ):
            return "code_symbol_dotted_path"
    return None


def is_code_or_noise_label(name: object) -> bool:
    """True when a LABEL's shape is a code symbol or a bare-noise label (#17142).

    Kind-independent on purpose: read projections filter customer-facing options
    across kinds the admission guard never classifies (`dev:software`,
    `core:product`, `marketing:audience`, bare `segment`), so they ask about the
    label alone. Same single shape classifier as :func:`apply_spine_kind_hygiene`.
    """
    raw_name = str(name or "").strip()
    if not raw_name:
        return False
    return (
        _code_symbol_reason(raw_name) is not None
        or _pending_drop_reason(raw_name) is not None
    )


def _pending_drop_reason(name: str) -> str | None:
    normalized = " ".join(name.strip().split()).casefold()
    if _BARE_TICKET.match(name) or _LABELED_TICKET.match(normalized):
        return "bare_ticket_ref"
    if _PREFIXED_TICKET.match(name.strip()):
        return "bare_ticket_ref"
    if normalized in _KIND_ECHOES and name == name.lower():
        # A capitalised name ("Segment", "The Goal") is a proper noun, not a
        # bare kind word; the live evidence is all lower-case.
        return "bare_kind_echo"
    return None


def _resolve_universe(universe: object) -> object:
    if universe is not None:
        return universe
    from tortoise.admission import declared_kind_universe

    return declared_kind_universe()


def _universe_declares_code_kind(universe: object) -> bool:
    universe = _resolve_universe(universe)
    try:
        return any(
            str(kind).strip().casefold() in _CODE_KIND_SPELLINGS
            for kind in universe  # type: ignore[union-attr]
        )
    except TypeError:
        return False


def apply_spine_kind_hygiene(
    name: object,
    kind: object,
    *,
    universe: object = None,
    context: Mapping[str, Any] | None = None,
) -> tuple[str, str, str]:
    """Classify one extracted entity candidate against Business Spine hygiene.

    ``universe`` is the declared-kind set the admission test grades against
    (``admission.declared_kind_universe``); ``None`` falls back to the catalog
    union, the same default admission takes.

    Returns ``(action, normalized_kind, reason)`` where ``action`` is ``"keep"``,
    ``"reclassify"``, or ``"drop"``. ``normalized_kind`` is ``""`` for a drop.
    """
    kind_text = str(kind or "").strip()
    declared = _resolve_universe(universe)
    if not is_business_spine_kind(kind_text, declared):
        return "keep", kind_text, "not_business_spine_kind"

    raw_name = str(name or "").strip()
    if not raw_name:
        return "keep", kind_text, "empty_name"

    code_reason = _code_symbol_reason(raw_name)
    if code_reason is not None:
        if _universe_declares_code_kind(declared):
            return "reclassify", _DEV_CODE_KIND, code_reason
        return "drop", "", "code_symbol_no_declared_kind"

    drop_reason = _pending_drop_reason(raw_name)
    if drop_reason is not None:
        return "drop", "", drop_reason

    return "keep", kind_text, "business_entity"
