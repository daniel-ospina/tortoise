"""Shared display-name rules for organization, graph, and key labels (#16812).

The product-owner ruling on #2779 splits opaque identifiers from free-text
display names: user-typed text is display-only and never reaches a graph
namespace. The display-name rule is therefore NOT a charset allowlist (which
rejects real names like ``Ben O'Hara`` and drifts across JS/TS/Python) — it is:

* NFC-normalize (Unicode UAX #15 — canonical equivalence, unique binary form),
* trim outer whitespace, require non-empty,
* bound by Unicode code points (``len`` in Python counts code points),
* reject invisible / framing control characters: ASCII C0/DEL
  (``\\x00-\\x1f\\x7f``), C1 (``\\x80-\\x9f``), line/paragraph separators
  (``\\u2028\\u2029``), and BiDi embedding/override/isolate controls
  (``\\u202a-\\u202e``, ``\\u2066-\\u2069``) — Unicode UTS #39 security
  mechanisms; OWASP input validation guidance: allowlist/block controls, never
  block legitimate apostrophes,
* accept every other printable Unicode letter, mark, digit, space, and
  punctuation, including straight ``'`` (U+0027), typographic ``’`` (U+2019),
  and punctuation as the first character.
"""
from __future__ import annotations

import re
import unicodedata

ORG_DISPLAY_NAME_MAX = 64
GRAPH_DISPLAY_NAME_MAX = 200

#: C0, DEL, C1, line/paragraph separators, and BiDi embedding/override/isolate
#: controls. Mirrored in website/apps/dashboard/src/wizardFlow.js and
#: supabase/functions/tenant-provision/index.ts (parity corpus:
#: tests/fixtures/org_display_name_corpus.json).
FORBIDDEN_DISPLAY_CONTROL_RE = re.compile(
    r"[\x00-\x1f\x7f-\x9f\u2028\u2029\u202a-\u202e\u2066-\u2069]"
)


def has_forbidden_display_control(text: str) -> bool:
    """True when *text* contains a rejected invisible/framing control char."""
    return bool(FORBIDDEN_DISPLAY_CONTROL_RE.search(text))


def _nfc(value: object) -> str:
    return unicodedata.normalize("NFC", "" if value is None else str(value))


def org_display_name_error(value: object) -> str | None:
    """Return an error message for an invalid org display name, else None."""
    s = _nfc(value)
    if has_forbidden_display_control(s):
        return "Invalid organization name — control characters are not allowed"
    s = s.strip()
    if not s:
        return "Organization name is required"
    if len(s) > ORG_DISPLAY_NAME_MAX:
        return "Invalid organization name — must be 64 characters or fewer"
    return None


def normalize_org_display_name(value: object) -> str:
    """Validate and return the NFC-normalized, trimmed org display name.

    Raises ``ValueError`` with the shared message on an invalid name.
    """
    err = org_display_name_error(value)
    if err:
        raise ValueError(err)
    return _nfc(value).strip()


def clean_graph_display_name(value: object) -> str:
    """Validate and return a graph display name (NFC, trimmed, <=200 code pts).

    Graph display names are free-text labels too; they reject the same
    invisible/framing control characters and are capped at 200 code points.
    Raises ``ValueError`` on an invalid name.
    """
    s = _nfc(value)
    if has_forbidden_display_control(s):
        raise ValueError("name must not contain control characters")
    s = s.strip()
    if not s:
        raise ValueError("name must not be empty")
    if len(s) > GRAPH_DISPLAY_NAME_MAX:
        raise ValueError("name must be 200 characters or fewer")
    return s
