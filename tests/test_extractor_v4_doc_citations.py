"""#4899/#8498 — the identifier-only DISCARD keeps its shipped bounds.

WHAT THIS PINS (`#14924`)
------------------------
The §7 row of `docs/architecture/EXTRACTOR-V4-ARCHITECTURE.md` that CITES this rule
is no longer graded here: which words a design document uses about a symbol is
not product behaviour, and the wording arm red on any re-cut of the row while
this module's real subject — the shipped predicate — was already asserted below.

What stays is the behaviour a lane can get wrong and a customer can be harmed by,
because `tortoise/value_gate.py`'s whole risk is DELETING memory:

  * `_REFERENCE` is `#\\d{1,6}(?!\\d)` — 1-6 digits, no anchors — so a 1-2 digit ref
    (`#12`) IS a discard, which a `^#\\d{3,}$`-style reading would have excluded;
  * `identifier_only()` is a WHOLE-RESIDUE test, not an anchored match;
  * a 7-digit run (`#1234567`) is NOT a discard, which `\\d{3,}` would have deleted.

Static, no network / DB / graph.
"""

from __future__ import annotations


def test_the_shipped_discard_rule_keeps_its_bounds():
    """The three directions a literal `^#\\d{3,}$` reading gets wrong."""
    from tortoise import value_gate

    assert value_gate._REFERENCE.pattern == r"#\d{1,6}(?!\d)"
    # The direction the natural-reading pattern denied: a 1-2 digit ref IS discarded.
    assert value_gate.identifier_only("#12") == value_gate.RULE_REFERENCE
    # The direction it wrongly included: a 7-digit run is NOT discarded.
    assert value_gate.identifier_only("#1234567") is None
