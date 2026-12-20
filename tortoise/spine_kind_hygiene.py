"""Deterministic Business Spine kind-hygiene guard (#16987 / #16175 / #15909).

Routine coding-session extraction used to mint internal code symbols, raw
ticket references, and generic session phrases into customer-facing Business
Spine kinds (``product-strategy:*``, ``gtm:icp``, ``core:goal``). This module
is the offline-safe post-extraction guard that fixes those shapes without any
prompt change and without disabling extraction on agent sessions.

Call :func:`apply_spine_kind_hygiene` with a candidate entity's name, proposed
kind, and the declared-kind ``universe`` the admission test grades against. It
is pure and deterministic:

* ``keep`` — the kind is outside the Business Spine targets, or the name has
  none of the guarded shapes.
* ``reclassify`` — a code-symbol shape proposed for a Business Spine kind is
  routed to ``dev:code`` when the graph DECLARES that kind. Agent sessions
  remain a first-class extraction source (#15909 Decision 3).
* ``drop`` — a bare kind-echo (``"goal"``, ``"the product"``), a bare ticket
  reference (``"#16668"``, ``"PR #16976"``), a deictic session phrase
  (``"the pause fix"``, ``"dispatch-scout"``), or a code symbol in a graph
  whose universe declares no code kind (``code_symbol_no_declared_kind`` —
  never minted into a Business Spine kind, and never into an undeclared one).
"""
from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

__all__ = [
    "BUSINESS_SPINE_KINDS",
    "apply_spine_kind_hygiene",
    "is_business_spine_kind",
]

#: Business Spine kinds the extractor must not pollute with code symbols,
#: ticket references, or generic session phrases.
BUSINESS_SPINE_KINDS: frozenset[str] = frozenset({
    "product-strategy:product",
    "product-strategy:component",
    "product-strategy:feature",
    "product-strategy:market",
    "product-strategy:customerSegment",
    "product-strategy:customerProblem",
    "product-strategy:valueProposition",
    "gtm:icp",
    "core:goal",
})

_SPINE_KINDS_FOLD: frozenset[str] = frozenset(
    k.casefold() for k in BUSINESS_SPINE_KINDS
)
_SPINE_LOCAL_KINDS: frozenset[str] = frozenset(
    k.rpartition(":")[2].casefold() for k in BUSINESS_SPINE_KINDS
)

_DEV_CODE_KIND = "dev:code"
_CODE_KIND_SPELLINGS = frozenset({_DEV_CODE_KIND, "code"})

# ── code-symbol shapes ───────────────────────────────────────────────────────
_LEADING_UNDERSCORE = re.compile(r"^_[A-Za-z_][A-Za-z0-9_]*$")
_CALL_EXPR = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]*\(\)$")
_SNAKE_CASE = re.compile(r"^[A-Za-z][A-Za-z0-9]*(?:_[A-Za-z0-9]+)+$")
_CODE_FILE_PATH = re.compile(
    r"^[\w./-]+\.(?:py|ts|tsx|js|jsx|sh|yaml|yml|json|sql|toml|ini|cfg|"
    r"css|html|go|rs|java|rb)$",
    re.IGNORECASE,
)
# `X.js` is how libraries and products are named (Node.js, Next.js, Vue.js);
# a JS/TS file path needs a separator or a snake_case stem to count as code.
_JS_ECOSYSTEM_EXTS = frozenset({"js", "jsx", "ts", "tsx"})
_SNAKE_STEM = re.compile(r"^_?[A-Za-z][A-Za-z0-9]*(?:_[A-Za-z0-9]+)+$")
_DOTTED_CODE_PATH = re.compile(
    r"^[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*){2,}$"
)

# ── bare ticket / PR references ──────────────────────────────────────────────
_BARE_TICKET = re.compile(r"^#?\d+$")
_LABELED_TICKET = re.compile(
    r"^(?:pr|pull\s+request|issue|ticket|bug)\s*#?\s*\d+$", re.IGNORECASE
)
_PREFIXED_TICKET = re.compile(
    r"^(?:issue|ticket|pr|bug|eng)[-_]?\d+$", re.IGNORECASE
)

# ── bare generic kind-echoes ─────────────────────────────────────────────────
_KIND_ECHO_BASES: frozenset[str] = frozenset({
    "goal",
    "product",
    "feature",
    "component",
    "segment",
    "market",
    "customer",
    "pain point",
    "problem",
    "icp",
    "value proposition",
})
_KIND_ECHOES: frozenset[str] = frozenset(
    _KIND_ECHO_BASES | {f"the {b}" for b in _KIND_ECHO_BASES}
)

# ── deictic session/process phrases ──────────────────────────────────────────
#: Unambiguous session artifacts: a lower-case `the <...> <noun>` ending in one
#: of these is a deictic reference, never a business name.
_SESSION_ARTIFACT_NOUNS: frozenset[str] = frozenset({
    "fix", "patch", "diff", "branch", "commit", "refactor", "migration",
    "reviewer", "orchestrator", "scout", "script", "snippet", "helper",
    "wrapper", "invocation", "assertion", "runbook", "config", "flag",
    "prompt", "gate",
})
#: Nouns a business name also ends in ("Pricing Page", "Adoption Cycle"); only
#: a hyphenated or compound qualifier ("the product-teams page", "the
#: per-dimension stop table") makes the reference deictic.
_AMBIGUOUS_HEAD_NOUNS: frozenset[str] = frozenset({
    "page", "table", "setting", "cycle", "loop", "round", "pass", "check",
    "agent",
})
_SESSION_HEAD_NOUNS: frozenset[str] = (
    _SESSION_ARTIFACT_NOUNS | _AMBIGUOUS_HEAD_NOUNS
)
_KEBAB_SLUG = re.compile(r"^[a-z][a-z0-9]*(?:-[a-z0-9]+)+$")


def is_business_spine_kind(kind: object) -> bool:
    """True for Business Spine kinds (namespaced or bare core spelling)."""
    k = str(kind or "").strip().casefold()
    if not k:
        return False
    if ":" in k:
        return k in _SPINE_KINDS_FOLD
    return k in _SPINE_LOCAL_KINDS


def _code_file_path_reason(name: str) -> str | None:
    if not _CODE_FILE_PATH.match(name):
        return None
    stem, _, ext = name.rpartition(".")
    if "/" in name or _SNAKE_STEM.match(stem):
        return "code_symbol_file_path"
    if ext.casefold() not in _JS_ECOSYSTEM_EXTS and stem.islower():
        return "code_symbol_file_path"
    return None


def _code_symbol_reason(name: str) -> str | None:
    if _LEADING_UNDERSCORE.match(name):
        return "code_symbol_leading_underscore"
    if _CALL_EXPR.match(name):
        return "code_symbol_call_expression"
    if _code_file_path_reason(name) is not None:
        return "code_symbol_file_path"
    if _SNAKE_CASE.match(name):
        return "code_symbol_snake_case"
    if _DOTTED_CODE_PATH.match(name):
        segments = name.split(".")
        # Reject single-letter dotted acronyms like `U.S.A` and require at
        # least one multi-character lowercase/underscore identifier segment.
        if any(
            len(seg) >= 2 and (seg.islower() or "_" in seg)
            for seg in segments
        ):
            return "code_symbol_dotted_path"
    return None


def _pending_drop_reason(name: str) -> str | None:
    normalized = " ".join(name.strip().split()).casefold()
    if _BARE_TICKET.match(name) or _LABELED_TICKET.match(normalized):
        return "bare_ticket_ref"
    if _PREFIXED_TICKET.match(name.strip()):
        return "bare_ticket_ref"
    if normalized in _KIND_ECHOES:
        return "bare_kind_echo"
    # A deictic phrase is lower-case by construction ("the pause fix"); a
    # Title-Case name ("The Adoption Cycle", "The Pricing Page") is a name,
    # and dropping it would destroy real business knowledge.
    if name.startswith("the "):
        words = normalized.split()
        if len(words) >= 2:
            head = words[-1]
            mods = words[1:-1]
            if head in _SESSION_ARTIFACT_NOUNS:
                return "deictic_session_phrase"
            if head in _AMBIGUOUS_HEAD_NOUNS and (
                len(mods) >= 2 or any("-" in m for m in mods)
            ):
                return "deictic_session_phrase"
    if _KEBAB_SLUG.match(name.strip()) and any(
        p in _SESSION_HEAD_NOUNS for p in name.strip().split("-")
    ):
        # A kebab slug is a session identifier when a segment names a session
        # object ("dispatch-scout"); business spellings ("go-to-market",
        # "soc-2", "iso-27001") stay names, never drops.
        return "deictic_session_phrase"
    return None


def _universe_declares_code_kind(universe: object) -> bool:
    if universe is None:
        from tortoise.admission import declared_kind_universe

        universe = declared_kind_universe()
    try:
        for kind in universe:  # type: ignore[union-attr]
            if str(kind).strip().casefold() in _CODE_KIND_SPELLINGS:
                return True
    except TypeError:
        return False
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
    if not is_business_spine_kind(kind_text):
        return "keep", kind_text, "not_business_spine_kind"

    raw_name = str(name or "").strip()
    if not raw_name:
        return "keep", kind_text, "empty_name"

    code_reason = _code_symbol_reason(raw_name)
    if code_reason is not None:
        if _universe_declares_code_kind(universe):
            return "reclassify", _DEV_CODE_KIND, code_reason
        return "drop", "", "code_symbol_no_declared_kind"

    drop_reason = _pending_drop_reason(raw_name)
    if drop_reason is not None:
        return "drop", "", drop_reason

    return "keep", kind_text, "business_entity"
