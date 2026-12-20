"""Deterministic Business Spine kind-hygiene guard (#16987 / #16175 / #15909).

Routine coding-session extraction used to mint internal code symbols, raw
ticket references, and generic session phrases into customer-facing Business
Spine kinds (``product-strategy:*``, ``gtm:icp``, ``core:goal``). This module
is the offline-safe post-extraction guard that fixes those shapes without any
prompt change and without disabling extraction on agent sessions.

Call :func:`apply_spine_kind_hygiene` with a candidate entity's name and
proposed kind. It is pure and deterministic:

* ``keep`` — the kind is outside the Business Spine targets, or the name has
  none of the guarded shapes.
* ``reclassify`` — a code-symbol shape proposed for a Business Spine kind is
  routed to ``dev:code`` when the ``dev`` pack is installed (or available in
  the loaded catalog), falling back to ``core:artifact`` otherwise. It is never
  dropped as noise: agent sessions remain a first-class extraction source
  (#15909 Decision 3).
* ``drop`` — a bare kind-echo (``"goal"``, ``"the product"``), a bare ticket
  reference (``"#16668"``, ``"PR #16976"``), or a deictic session phrase
  (``"the pause fix"``, ``"dispatch-scout"``) proposed for a Business Spine
  kind has no semantic value as a Business Spine node.
"""
from __future__ import annotations

import re
from collections.abc import Mapping
from functools import lru_cache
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

# ── code-symbol shapes ───────────────────────────────────────────────────────
_LEADING_UNDERSCORE = re.compile(r"^_[A-Za-z][A-Za-z0-9_]*$")
_CALL_EXPR = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]*\(\)$")
_SNAKE_CASE = re.compile(r"^[A-Za-z][A-Za-z0-9]*(?:_[A-Za-z0-9]+)+$")
_FILE_PATH = re.compile(
    r"^[\w./-]+\.(?:py|ts|tsx|js|jsx|sh|yaml|yml|json|sql|toml|ini|cfg|"
    r"css|html|go|rs|java|rb)$",
    re.IGNORECASE,
)
_DOTTED_CODE_PATH = re.compile(
    r"^[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*){2,}$"
)

# ── bare ticket / PR references ──────────────────────────────────────────────
_BARE_TICKET = re.compile(r"^#?\d+$")
_LABELED_TICKET = re.compile(
    r"^(?:pr|pull\s+request|issue|ticket|bug)\s*#?\s*\d+$", re.IGNORECASE
)
_PREFIXED_TICKET = re.compile(
    r"^(?:issue|ticket|pr|bug|jira|eng)[-_]?\d+$", re.IGNORECASE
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
_SESSION_HEAD_NOUNS: frozenset[str] = frozenset({
    "fix", "patch", "page", "table", "setting", "reviewer", "orchestrator",
    "agent", "scout", "script", "diff", "branch", "commit", "refactor",
    "migration", "config", "flag", "gate", "check", "prompt", "runbook",
    "snippet", "helper", "wrapper", "invocation", "assertion", "loop",
    "pass", "round", "cycle",
})
_KEBAB_SLUG = re.compile(r"^[a-z][a-z0-9]*(?:-[a-z0-9]+)+$")


def is_business_spine_kind(kind: object) -> bool:
    """True for Business Spine kinds (namespaced or bare core spelling)."""
    k = str(kind or "").strip().casefold()
    if not k:
        return False
    if ":" in k:
        return k in _SPINE_KINDS_FOLD
    return k in _SPINE_LOCAL_KINDS


def _code_symbol_reason(name: str) -> str | None:
    if _LEADING_UNDERSCORE.match(name):
        return "code_symbol_leading_underscore"
    if _CALL_EXPR.match(name):
        return "code_symbol_call_expression"
    if _FILE_PATH.match(name) and (
        "/" in name or "." in name
    ):
        return "code_symbol_file_path"
    if _SNAKE_CASE.match(name):
        return "code_symbol_snake_case"
    if _DOTTED_CODE_PATH.match(name):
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
    if normalized.startswith("the "):
        words = normalized.split()
        if any(w in _SESSION_HEAD_NOUNS for w in words[1:]):
            return "deictic_session_phrase"
    if _KEBAB_SLUG.match(name.strip()):
        return "deictic_session_phrase"
    return None


@lru_cache(maxsize=1)
def _catalog_carries_dev_pack() -> bool:
    """Whether the loaded pack catalog declares the ``dev`` code kind."""
    try:
        from tortoise.admission import declared_kind_universe

        return "dev:code" in declared_kind_universe()
    except Exception:
        return False


def _dev_pack_available(installed_namespaces: object) -> bool:
    if installed_namespaces is None:
        return _catalog_carries_dev_pack()
    try:
        namespaces = installed_namespaces  # type: ignore[assignment]
        for namespace in namespaces:  # type: ignore[union-attr]
            value = str(namespace).strip().casefold()
            if value == "dev" or value.startswith("dev:"):
                return True
    except TypeError:
        return False
    return False


def apply_spine_kind_hygiene(
    name: object,
    kind: object,
    *,
    installed_namespaces: object = None,
    context: Mapping[str, Any] | None = None,
) -> tuple[str, str, str]:
    """Classify one extracted entity candidate against Business Spine hygiene.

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
        if _dev_pack_available(installed_namespaces):
            return "reclassify", "dev:code", code_reason
        return "reclassify", "core:artifact", code_reason

    drop_reason = _pending_drop_reason(raw_name)
    if drop_reason is not None:
        return "drop", "", drop_reason

    return "keep", kind_text, "business_entity"
