"""Shared display-name rules for organization, graph, and key labels (#16812).

The product-owner ruling on #2779 splits opaque identifiers from free-text
display names: user-typed text is display-only and never reaches a graph
namespace. The display-name rule is therefore NOT a charset allowlist (which
rejects real names like ``Ben O'Hara`` and drifts across JS/TS/Python) — it is:

* NFC-normalize (Unicode UAX #15 — canonical equivalence, unique binary form),
* reject invisible / framing control characters: ASCII C0/DEL
  (``\\x00-\\x1f\\x7f``), C1 (``\\x80-\\x9f``), soft hyphen, Arabic letter mark,
  zero-width/join/BiDi marks (``\\u061c``, ``\\u200b-\\u200f``), line/paragraph
  separators (``\\u2028\\u2029``), BiDi embedding/override/isolate and
  invisible operator controls (``\\u202a-\\u202e``, ``\\u2060-\\u206f``),
  and unpaired UTF-16 surrogates (not printable UTF-8) — Unicode UTS #39
  security mechanisms; OWASP input validation guidance: filter controls, never
  block legitimate apostrophes,
* trim outer whitespace, require non-empty, bound by Unicode code points
  (``len`` in Python counts code points),
* accept every other printable Unicode letter, mark, digit, space, and
  punctuation, including straight ``'`` (U+0027), typographic ``’`` (U+2019),
  and punctuation as the first character.

Error codes are structured (``required`` / ``too_long`` / ``control`` /
``not_text``) so callers map them to HTTP statuses without parsing prose.
"""
from __future__ import annotations

import re
import unicodedata

ORG_DISPLAY_NAME_MAX = 64
GRAPH_DISPLAY_NAME_MAX = 200

#: C0, DEL, C1, soft hyphen, ALM, zero-width/join/BiDi marks, line/paragraph
#: separators, BiDi embedding/override/isolate + invisible operators, and
#: unpaired surrogates. Mirrored (minus the surrogate range, handled by a
#: lone-surrogate check because JS regexes see UTF-16 code units) in
#: website/apps/dashboard/src/wizardFlow.js and
#: supabase/functions/tenant-provision/index.ts (parity corpus:
#: tests/fixtures/org_display_name_corpus.json).
FORBIDDEN_DISPLAY_CONTROL_RE = re.compile(
    r"[\x00-\x1f\x7f-\x9f\u00ad\u061c\u200b-\u200f\u2028\u2029"
    r"\u202a-\u202e\u2060-\u206f\ufeff\ud800-\udfff]"
)


class DisplayNameError(ValueError):
    """A display-name validation failure with a machine-readable ``code``."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


def has_forbidden_display_control(text: str) -> bool:
    """True when *text* contains a rejected invisible/framing control char."""
    return bool(FORBIDDEN_DISPLAY_CONTROL_RE.search(text))


def _nfc(value: str) -> str:
    return unicodedata.normalize("NFC", value)


ORG_DISPLAY_NAME_MESSAGES: dict[str, str] = {
    "required": "Organization name is required",
    "too_long": "Invalid organization name — must be 64 characters or fewer",
    "control": "Invalid organization name — control characters are not allowed",
    "not_text": "Invalid organization name — must be a string",
}


def org_display_name_error_code(value: object) -> str | None:
    """Return the structured error code for an org display name, else None."""
    if value is None:
        raw = ""
    elif not isinstance(value, str):
        return "not_text"
    else:
        raw = value
    s = _nfc(raw)
    if has_forbidden_display_control(s):
        return "control"
    s = s.strip()
    if not s:
        return "required"
    if len(s) > ORG_DISPLAY_NAME_MAX:
        return "too_long"
    return None


def org_display_name_error(value: object) -> str | None:
    """Return an error message for an invalid org display name, else None."""
    code = org_display_name_error_code(value)
    return ORG_DISPLAY_NAME_MESSAGES.get(code) if code else None


def normalize_org_display_name(value: object) -> str:
    """Validate and return the NFC-normalized, trimmed org display name.

    Raises :class:`DisplayNameError` (a ``ValueError`` carrying ``code``) on an
    invalid name.
    """
    code = org_display_name_error_code(value)
    if code:
        raise DisplayNameError(code, ORG_DISPLAY_NAME_MESSAGES[code])
    return _nfc(value).strip()  # type: ignore[arg-type]


def clean_graph_display_name(value: object) -> str:
    """Validate and return a graph display name (NFC, trimmed, <=200 code pts).

    Graph display names are free-text labels too; they reject the same
    invisible/framing control characters and are capped at 200 code points.
    Raises :class:`DisplayNameError` on an invalid name.
    """
    if value is None:
        s = ""
    elif not isinstance(value, str):
        raise DisplayNameError("not_text", "name must be a string")
    else:
        s = _nfc(value)
    if has_forbidden_display_control(s):
        raise DisplayNameError("control",
                               "name must not contain control characters")
    s = s.strip()
    if not s:
        raise DisplayNameError("required", "name must not be empty")
    if len(s) > GRAPH_DISPLAY_NAME_MAX:
        raise DisplayNameError("too_long",
                               "name must be 200 characters or fewer")
    return s
