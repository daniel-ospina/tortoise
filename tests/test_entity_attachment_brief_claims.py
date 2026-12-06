"""#1026/#4894 — the pack's name-pattern slots are REFUSED, and the kindDefs surface is read.

THE BEHAVIOUR THIS PINS (`#14924`)
---------------------------------
The `#1026` owner ruling is *"no name patterns; nothing is dropped at mint"*, and it
has two halves this module grades on the CODE that implements them: the
`entityPatterns` / `excludePatterns` keys are refused at manifest validation
(`pack_registry.REFUSED_EXTRACTION_KEYS`, and absent from `VALID_EXTRACTION_KEYS`),
while per-kind surface forms have exactly ONE read home —
`ontology.kindDefs.<kind>.synonyms` / `.examples`, which `compile_kind_index_spec`
(`tortoise/value_extractor.py`) reads and RENDERS into the classification surface.

⛔ WHAT IT NO LONGER PINS. It used to grade
`docs/research/2026-09-24-2730-entity-attachment/research-brief.md` §6.7 — first
that a retracted sentence was absent, then that the repaired wording was present.
Those are prose pins: they red on a re-wording of the brief and cannot see the
defect this module is really about. The code halves below are what make the
ruling true, and they red if the work is reversed. (`#8639`'s review is the
record of the substitution that made the brief wrong; the brief is a document and
gets fixed when it drifts.)

The read/render assertions are shape-and-call assertions on purpose, and their
non-vacuity is proved by mutating the render call: the function's docstring
already names both fields, so a bare `field in body` check stays green when
`_surface(k, desc, syns, exs)` is neutralised.

Static, stdlib-only, no network / DB / graph.
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PACK_REGISTRY = ROOT / "tortoise" / "pack_registry.py"
VALUE_EXTRACTOR = ROOT / "tortoise" / "value_extractor.py"

def _block(source: str, pattern: str, what: str) -> str:
    match = re.search(pattern, source, re.S)
    assert match, f"{what} has been renamed or removed — re-point this arm"
    return match.group(1)


def test_the_name_pattern_slots_are_refused_and_the_kinddefs_surface_is_read():
    """The `#1026` refusal holds, and `compile_kind_index_spec` still renders the surface.

    A revert of the underlying work reds here: the declared keys and the render
    call are what make "no name patterns; nothing is dropped at mint" true.
    """
    registry = PACK_REGISTRY.read_text(encoding="utf-8")

    # The pattern slots are REFUSED — that is the `#1026` ruling, and it is what
    # a declarable name-pattern slot would re-open.
    refused = _block(
        registry,
        r"REFUSED_EXTRACTION_KEYS\s*=\s*\{(.*?)\n\}",
        "`REFUSED_EXTRACTION_KEYS`",
    )
    for key in ("entityPatterns", "excludePatterns"):
        assert f'"{key}"' in refused, (
            f"a name-pattern declaration must be REFUSED at manifest validation "
            f"(`#1026`); `{key}` is no longer in REFUSED_EXTRACTION_KEYS."
        )

    # ... and the refusal is REAL: the keys are not in the declarable set.
    declarable = _block(
        registry,
        r"VALID_EXTRACTION_KEYS\s*=\s*frozenset\(\{(.*?)\}\)",
        "`VALID_EXTRACTION_KEYS`",
    )
    assert '"entityCues"' in declarable, (
        "`entityCues` is the declarable-but-unconsumed slot (`#4894`); it is no "
        "longer declarable."
    )
    for key in ("entityPatterns", "excludePatterns"):
        assert f'"{key}"' not in declarable, (
            f"a name-pattern declaration must be REFUSED rather than declarable "
            f"(`#1026`); `{key}` is back in VALID_EXTRACTION_KEYS."
        )

    # The read surface is real: `compile_kind_index_spec` READS the kindDefs
    # synonyms/examples AND PASSES them into the rendered surface.
    #
    # Assert the read + the render CALL SHAPE, never a bare substring: the
    # function's docstring already mentions both field names, so a
    # `field in body` check stays green when the render call is neutralised
    # (`_surface(k, desc, syns, exs)` -> `_surface(k, desc, [], [])`) — an
    # assertion passing for a reason it does not state (PR #8639 review,
    # non-blocking observation). The mutation is applied below.
    extractor = VALUE_EXTRACTOR.read_text(encoding="utf-8")
    body = _block(
        extractor,
        r"(def compile_kind_index_spec\(.*?)(?=\ndef |\nclass )",
        "`compile_kind_index_spec`",
    )
    for field in ("synonyms", "examples"):
        assert f'kd.get("{field}")' in body, (
            "`ontology.kindDefs.<kind>."
            f"{field}` is the ONE read home for per-kind surface forms; "
            "`compile_kind_index_spec` no longer "
            "reads it from the pack's kindDefs."
        )
    render = re.compile(r"_surface\(\s*k\s*,\s*desc\s*,\s*syns\s*,\s*exs\s*\)")
    assert render.search(body), (
        "the per-kind surface forms must be rendered INTO the classification "
        "surface; `compile_kind_index_spec` no longer PASSES "
        "the kindDefs synonyms/examples into `_surface` — a docstring mention "
        "is not the behaviour."
    )
    # Prove the clause above is not vacuous: apply the exact mutation that
    # leaves the docstring's wording intact and confirm the check reds on it.
    neutralised = render.sub("_surface(k, desc, [], [])", body, count=1)
    assert neutralised != body, (
        "the render-call check did not match the real source — it cannot "
        "certify the render it claims to guard."
    )
    assert not render.search(neutralised), (
        "the render-call check stays green on a neutralised render "
        "(`_surface(k, desc, [], [])`), so it passes for a reason it does not "
        "state."
    )
