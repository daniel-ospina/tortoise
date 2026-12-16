"""Kind identity rule (#15664, owner ruling on #14936).

Two kinds declared by different packs are the same concept or different
concepts, decided by their DEFINITIONS, not their names:
- Same definition -> collapse into one kind (must not coexist in the same menu).
- Different definitions -> keep both, even when the bare name is shared
  (e.g. ``dev:issue`` vs ``pm:issue``).

Lane-agnostic pure logic (manifest + menu compilation; no DB, no model).
"""

from __future__ import annotations

import re
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tortoise.extractor_v2 import build_master_list

# The kind chooser the model is actually offered: the sections the master
# render puts in the prompt (see ``_render_master_*``). ``document_kinds`` is
# deliberately NOT here — #14936 moved document kinds out of the chooser, so
# they are never a choice the model can be asked to make.
_MENU_SECTIONS = ("objects", "subjects", "points", "events", "pack_kinds")

_EDITORIAL_EQUIV_RE = re.compile(r"\s*(?:\(≡[^)]*\)|—\s*≡.*|\b≡\s*\S+)")


def _normalize_definition(text: str) -> str:
    """Normalize a kind definition for exact-identity comparison.

    Strips cross-reference pointers (``(≡ pm:issue)``) and whitespace/case so
    two kinds with the same definition cannot hide behind a pointer suffix.
    """
    cleaned = _EDITORIAL_EQUIV_RE.sub("", text or "")
    return " ".join(cleaned.lower().split())


def find_same_menu_duplicate_definitions(
    menu_entries: dict[str, dict | str],
) -> dict[str, list[str]]:
    """Return normalized definitions shared by 2+ kinds in the same menu."""
    by_def: dict[str, list[str]] = defaultdict(list)
    for kind, entry in sorted(menu_entries.items()):
        raw = entry.get("description") if isinstance(entry, dict) else str(entry)
        norm = _normalize_definition(raw or "")
        if norm:
            by_def[norm].append(kind)
    return {norm: kinds for norm, kinds in by_def.items() if len(kinds) > 1}


def test_same_menu_kinds_have_distinct_definitions_and_different_definitions_stay_separate():
    """No two kinds in the same extractor menu share an identical definition,
    while differing-definition same-name pairs (dev:issue vs pm:issue) both stay.
    """
    master = build_master_list()

    # The live chooser as ONE menu: every section the model is offered, compared
    # across sections too (a duplicate across two sections is the same coin flip).
    menu: dict[str, dict | str] = {}
    for section in _MENU_SECTIONS:
        entries = master.get(section)
        assert isinstance(entries, dict), f"master list has no {section!r} section"
        assert entries, f"master list section {section!r} is empty"
        menu.update(entries)

    dups = find_same_menu_duplicate_definitions(menu)
    assert not dups, (
        f"Kinds offered in the same extractor menu share identical definitions "
        f"(collapse per #15664): {dups}"
    )

    # Positive control, in the LIVE entry shape (plain strings): a synthetic
    # identical-definition pair MUST be flagged.
    synthetic_same = {
        "pack_a:widget": "A deployable unit of functionality",
        "pack_b:gadget": "  a deployable unit of functionality (≡ pack_a:widget) ",
    }
    flagged = find_same_menu_duplicate_definitions(synthetic_same)
    assert list(flagged.values()) == [["pack_a:widget", "pack_b:gadget"]]

    # Owner-ruled keep-separate pair: both kinds stay offered in the live menu
    # with distinct definitions (a shared bare name is not a shared concept).
    assert "dev:issue" in master["pack_kinds"]
    assert "pm:issue" in master["pack_kinds"]
    dev_desc = master["pack_kinds"]["dev:issue"]
    pm_desc = master["pack_kinds"]["pm:issue"]
    assert _normalize_definition(dev_desc) != _normalize_definition(pm_desc)
    assert not find_same_menu_duplicate_definitions(
        {"dev:issue": dev_desc, "pm:issue": pm_desc}
    )
