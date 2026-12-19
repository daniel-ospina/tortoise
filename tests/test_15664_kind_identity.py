"""Kind identity rule (#15664, owner ruling on #14936).

Two kinds declared by different packs are the same concept or different
concepts, decided by their DEFINITIONS, not their names:
- Same definition -> collapse into one kind (must not coexist in the same menu).
- Different definitions -> keep both, even when the bare name is shared
  (e.g. ``dev:issue`` vs ``pm:issue``).

Asserts on the chooser the model is actually offered — the rendered S2 prompt —
never on which section a master carries (#14936's sibling test makes the same
choice: the section is the implementation, the offered menu is the behaviour).
Lane-agnostic pure logic (manifest + menu compilation; no DB, no model).
"""

from __future__ import annotations

import re
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tortoise import extractor_v2 as v2

# Editorial pointer / annotation suffixes that are not part of the definition:
#   "(≡ pm:issue)", "— ≡ dev:issue", a bare "≡ token", and the render's
#   declared-value tail " [values: targetPct(percent, required)]".
_EDITORIAL_SUFFIX_RE = re.compile(
    r"\s*(?:\(≡[^)]*\)|—\s*≡.*|≡\s*\S+|\s*\[values: [^\]]*\])\s*$"
)
_CHOOSER_LINE_RE = re.compile(r"^- (\S+) — (.+)$")


def _normalize_definition(text: str) -> str:
    """Normalize a kind definition for exact-identity comparison.

    Strips cross-reference pointers and value-declaration tails plus
    whitespace/case so two kinds with the same definition cannot hide behind
    a suffix.
    """
    cleaned = text or ""
    while True:
        stripped = _EDITORIAL_SUFFIX_RE.sub("", cleaned)
        if stripped == cleaned:
            break
        cleaned = stripped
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


def _rendered_chooser() -> tuple[dict[str, str], dict[str, int]]:
    """Every kind the S2 prompt offers, with its rendered description, parsed
    from the prompt the model actually reads (the verbose render carries each
    kind's gloss; the chooser stops at the CHAINS section).

    Returns the menu and the count of offered kinds per rendered group, so a
    group that rendered empty (or whose lines stopped parsing) cannot silently
    disable the guard for its kinds.
    """
    prompt = v2.render_s2_prompt(v2.build_master_list(), core_only=False)
    start = prompt.index("MASTER LIST — the closed vocabulary")
    block = prompt[start:].split("\nCHAINS", 1)[0]
    menu: dict[str, str] = {}
    per_group: dict[str, int] = {}
    group = ""
    unparsed: list[str] = []
    for line in block.splitlines():
        if not line.strip() or line.startswith("MASTER LIST"):
            continue
        m = _CHOOSER_LINE_RE.match(line)
        if m:
            menu[m.group(1)] = m.group(2)
            per_group[group] = per_group.get(group, 0) + 1
        elif line.startswith("- "):
            unparsed.append(line)
        else:
            group = line.strip()
            per_group.setdefault(group, 0)
    assert not unparsed, f"chooser lines the parser did not understand: {unparsed}"
    return menu, per_group


def test_same_menu_kinds_have_distinct_definitions_and_different_definitions_stay_separate(
    monkeypatch,
):
    """No two kinds in the same extractor chooser share an identical definition,
    while differing-definition same-name pairs (dev:issue vs pm:issue) both stay.
    """
    monkeypatch.delenv("TORTOISE_EXTRACTOR_PROMPT", raising=False)
    menu, per_group = _rendered_chooser()

    # Vacuity guard: every rendered group offered kinds, and the parse covers
    # one kind from each of them (objects, subjects, points, events, pack kinds).
    assert per_group and all(n > 0 for n in per_group.values()), per_group
    assert {
        "core:Project",
        "core:organization",
        "statement",
        "core:decision",
        "dev:issue",
        "pm:issue",
    } <= set(menu)

    dups = find_same_menu_duplicate_definitions(menu)
    assert not dups, (
        f"Kinds offered in the same extractor menu share identical definitions "
        f"(collapse per #15664): {dups}"
    )

    # Positive controls, in the LIVE entry shape (plain strings): every suffix
    # shape the normalizer must see through.
    for left, right in [
        ("A deployable unit of functionality",
         "  a deployable unit of functionality (≡ pack_a:widget) "),
        ("A deployable unit of functionality",
         "A deployable unit of functionality — ≡ pack_a:widget"),
        ("A deployable unit of functionality",
         "A deployable unit of functionality ≡ pack_a:widget"),
        ("A deployable unit of functionality",
         "A deployable unit of functionality [values: targetPct(percent, required)]"),
    ]:
        flagged = find_same_menu_duplicate_definitions(
            {"pack_a:widget": left, "pack_b:gadget": right}
        )
        assert list(flagged.values()) == [["pack_a:widget", "pack_b:gadget"]], (
            f"a same-definition pair escaped the guard: {left!r} vs {right!r}"
        )

    # Owner-ruled keep-separate pair: both kinds are offered in the live chooser
    # with distinct definitions (a shared bare name is not a shared concept).
    assert _normalize_definition(menu["dev:issue"]) != _normalize_definition(menu["pm:issue"])
    assert not find_same_menu_duplicate_definitions(
        {"dev:issue": menu["dev:issue"], "pm:issue": menu["pm:issue"]}
    )
