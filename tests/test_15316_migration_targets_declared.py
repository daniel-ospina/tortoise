"""Every `migrate_kinds` MIGRATIONS target must be a spelling the READ FILTER carries.

⚠️ WHY THAT WORDING AND NOT "a spelling a declaration produces": arm 1 grades
`read_filter_kinds(<bare kind>)`, and that set also carries legacy STORED ALIASES
(`pack_registry.LEGACY_KIND_ALIASES`), e.g. `dev:requirement` for `requirement`, which no
declaration produces (measured: `read_filter_kinds('requirement')` carries it while the pack
declares only `product-strategy:requirement`). Grading "declared" strictly would red a row that
is HARMLESS, because the defect in this file is UNREADABILITY, not provenance: a target inside
the read filter keeps the re-typed node findable under its own kind, which is the property a
migration must not break. The stronger provenance question is arm 2's, and it is graded where
it matters (the axis the row writes).

THE DEFECT THIS PINS (#15316)
-----------------------------
`_do_migrate` compiles a row to

    MATCH (n:<label> {<kindProp>: $old}) SET n.<kindProp> = $new

so the row's only job is to re-type a stored spelling. If `$new` is a spelling nothing
expands to, the node lands on a value the read filter does not carry: the read path
(`sdk._read_filter_kinds`) stops matching it under its own kind, so the sanctioned
migration HIDES the population it just migrated. A caller cannot tell that from "the
graph is empty" — this is the #11679 wrong-empty class, introduced by the migration.

Two rows shipped that way, and neither had a gate:

* ``("workflow", "product-strategy:workflow", "point")`` — `workflow` is a CORE Object
  kind (`pack_registry.CANONICAL_OBJECT_KINDS` / `extractor_v2.CORE_OBJECT_KEYS` →
  `core:workflow`) that no pack declares on either axis, so the read filter for that kind
  is `{'workflow', 'core:workflow'}` and never carries the pack spelling. Measured on a
  real graph: a `:Point {pointKind:'workflow'}` node was found by `_query(kind='workflow')`
  BEFORE the run and not after it. (SET membership is the read filter's contract; its
  list ORDER is an artefact, which is why every literal here is written as a set.)
* ``("indicator", "dev:indicator", "object")`` — `indicator` is the #7860 promotion's other
  end (a CORE Object kind), and `dev` keeps only the subclass `doraMetric: indicator`, so
  `dev:indicator` is equally a phantom
  (`{'indicator', 'core:indicator', 'dev:doraMetric'}`).

ROOT CAUSE OF THE GAP, not just the two rows
--------------------------------------------
The instrument that should have caught this is `known_kinds(bucket)` /
`kind_is_known(kind, bucket)` — the write validator. It cannot: for a namespaced ref it
strips the namespace and checks the BARE name (`kind_is_known` → `kind.split(':', 1)[-1]`),
so `kind_is_known('product-strategy:workflow', 'pointKind')` is True even though no
declaration produces that spelling. The read-filter expansion is the set that carries the
ANSWER (it enumerates every spelling this tree's read path ACCEPTS for that kind — the set a
stored value must be in to be findable at all, which is exactly what a phantom falls out of),
so that is what arm 1 grades — derived from the registry, never copied from a
manifest.

⚠️ WHAT ARM 2 IS NOT
--------------------
`known_kinds('pointKind')` is the WRITE validator, not the declaration set: it unions the
legacy flat registry in (`_BASE_KINDS`), which is why a re-added `workflow` row passes it
(measured). So arm 2 does NOT consult it — it reads the actual declarations (each pack's
namespaced axis from `PackRegistry.list_all_kinds()`, plus the canonical core sets) and
grades the BARE kind against the axis the row's property writes.

WHAT EACH ARM MEASURES
----------------------
1. `test_every_migration_target_is_a_stored_spelling` — for every row, the target is a
   member of `read_filter_kinds(<bare kind>)`. This is simultaneously the wrong-empty arm:
   the read filter is what the READ path expands to, so membership means "still findable
   AFTER the re-typing". On the pre-fix tree it reds with exactly the two rows above named.
2. `test_every_migration_target_is_declared_on_the_axis_its_row_writes` — the bare kind is
   declared on the axis `ENTITY_LABELS` maps the row's entity to (pack declarations ∪
   canonical core sets), so a row cannot re-type an Object with an Event kind while arm 1
   stays green. A property with no published declaration axis (`subjectKind`, `sourceKind`)
   is a LOUD failure, not a silent skip.
3. `test_the_row_shape_arms_still_hold` — the shape contract (`old`/`new` strings, `entity`
   an `ENTITY_LABELS` key, every target namespaced) plus the two retired rows named, so a
   revert is a red and not a silent re-ship. ⛔ `old` is deliberately NOT required to be
   bare: a repair row against an already-written phantom spelling is legitimate, and
   forbidding it here would foreclose the fix.
4. `test_recorded_exceptions_are_live_and_explained` + its own non-vacuity arm —
   `_RECORDED_EXCEPTIONS` is EMPTY at this head and is the only sanctioned way to keep a target
   ARM 1 REFUSES (the affordance #15316's "Done when" asks for). ⛔ It is deliberately NOT a
   blanket escape: arms 2 and 3 do not consult it (measured — an excused row still reds the axis
   arm), so it cannot be used to smuggle in a target declared on the wrong axis or a malformed
   row. An entry must name a row that still exists AND cite an issue, and the checker itself is
   graded so the arm cannot be the vacuous escape hatch it would otherwise be.

⛔ NO expected spelling is a hand-copied transcription: they come from the loaded registry
(`read_filter_kinds`, `list_all_kinds`) and the canonical core sets, and the row list comes
from `MIGRATIONS` — so a new row, or a manifest edit, is graded without touching this file.
"""
from __future__ import annotations

import re

import pytest

from tortoise.migrate_kinds import ENTITY_LABELS, MIGRATIONS
from tortoise.pack_registry import (
    CANONICAL_DOCUMENT_KINDS,
    CANONICAL_EVENT_KINDS,
    CANONICAL_OBJECT_KINDS,
    CANONICAL_POINT_KINDS,
    PackRegistry,
    default_packs_dir,
)

#: Rows whose target is deliberately NOT a stored spelling. EMPTY at this head — the two
#: rows that used to need it were repaired, not excused. A row belongs here only when the
#: target genuinely cannot exist yet, and the reason must cite the issue that owns it.
_RECORDED_EXCEPTIONS: dict[tuple[str, str, str], str] = {}

#: kind property → (the `PackRegistry.list_all_kinds()` key that declares it, the canonical
#: core set for that axis). A property absent from this map has NO published declaration
#: axis, and arm 2 says so instead of passing it.
_AXES: dict[str, tuple[str, frozenset[str]]] = {
    "objectKind": ("objectKinds", CANONICAL_OBJECT_KINDS),
    "pointKind": ("pointKinds", CANONICAL_POINT_KINDS),
    "documentKind": ("documentKinds", CANONICAL_DOCUMENT_KINDS),
    "eventKind": ("eventKinds", CANONICAL_EVENT_KINDS),
}


def _bare(spelling: str) -> str:
    """The un-namespaced form of a kind spelling (`dev:epic` → `epic`)."""
    return spelling.split(":", 1)[-1]


@pytest.fixture(scope="module")
def registry() -> PackRegistry:
    """The SHIPPED pack registry — the same one `default_packs_dir()` gives the SDK."""
    reg = PackRegistry(default_packs_dir())
    reg.load_all()
    assert reg.packs, "no packs loaded — the arms below would grade an empty vocabulary"
    return reg


def _declared_on(registry: PackRegistry, prop: str) -> set[str]:
    """Every BARE kind declared on the axis `prop` belongs to (pack ∪ core).

    Pack declarations are namespaced (`dev:epic`), so the bare form is what is compared —
    the same normalisation `kind_is_known` does, but over the DECLARATIONS rather than over
    the write validator's legacy flat registry.
    """
    key, core = _AXES[prop]
    return {_bare(k) for k in registry.list_all_kinds()[key]} | set(core)


def test_every_migration_target_is_a_stored_spelling(registry: PackRegistry) -> None:
    """A row's target must be a spelling the registry expands `<bare kind>` to.

    `read_filter_kinds(<bare>)` is the exact set the read path matches with
    (`sdk._read_filter_kinds` → `n.pointKind IN [...]` / `n.objectKind IN [...]`), so a
    target inside it is a target the re-typed node can still be read by. A target outside
    it is a node the migration made UNREACHABLE under its own kind.
    """
    unreachable: list[str] = []
    for old, new, entity in MIGRATIONS:
        if (old, new, entity) in _RECORDED_EXCEPTIONS:
            continue
        stored = set(registry.read_filter_kinds(_bare(new)))
        if new not in stored:
            unreachable.append(
                f"{old!r} -> {new!r} ({entity}): no declaration produces {new!r}; "
                f"read_filter_kinds({_bare(new)!r}) = {sorted(stored)}"
            )
    assert not unreachable, (
        "`migrate_kinds` re-types a row to a spelling NO declaration produces, so the "
        "read path stops finding the node under its own kind — the migration hides its "
        "own population (the #11679 wrong-empty, #15316):\n  "
        + "\n  ".join(unreachable)
        + "\n\nRetarget to a stored spelling, retire the row, or record it in "
        "_RECORDED_EXCEPTIONS with the issue that owns it."
    )


def test_every_migration_target_is_declared_on_the_axis_its_row_writes(
    registry: PackRegistry,
) -> None:
    """The bare kind must be DECLARED for the axis the row's entity writes.

    Arm 1 alone would accept a row that re-types an Object with a kind only declared as an
    Event, because `read_filter_kinds` spans every axis. `ENTITY_LABELS` says which property
    a row writes; `_declared_on` says what is declared there.

    ⛔ Deliberately NOT `known_kinds(prop)`: that is the write validator, and it folds the
    legacy flat registry into the point bucket (`domain_loader._BASE_KINDS`), which is
    exactly the looseness that let the `workflow` row ship — measured, a re-added
    `("workflow", "product-strategy:workflow", "point")` PASSES `known_kinds` while both this
    arm and arm 1 red it (`workflow` is not in `CANONICAL_POINT_KINDS`). Its point is not that
    it catches the row `known_kinds` misses; it is that `known_kinds` cannot be the gate.
    """
    uncheckable: list[str] = []
    wrong_axis: list[str] = []
    for old, new, entity in MIGRATIONS:
        assert entity in ENTITY_LABELS, (
            f"{old!r} -> {new!r} names entity {entity!r}, which ENTITY_LABELS does not "
            f"map to a label; known: {sorted(ENTITY_LABELS)}"
        )
        _, prop = ENTITY_LABELS[entity]
        if prop not in _AXES:
            uncheckable.append(f"{old!r} -> {new!r} writes {prop!r}")
            continue
        if _bare(new) not in _declared_on(registry, prop):
            wrong_axis.append(
                f"{old!r} -> {new!r} writes {prop} = {new!r}, but {_bare(new)!r} is not "
                f"declared on that axis"
            )
    assert not uncheckable, (
        "a MIGRATIONS row writes a kind property this test has no declaration axis for, so "
        "its axis is UNGRADED — add the axis to `_AXES` (and say where its declarations "
        "live) rather than widening this map silently:\n  " + "\n  ".join(uncheckable)
    )
    assert not wrong_axis, (
        "a MIGRATIONS row writes a kind property with a kind declared on ANOTHER axis "
        "(measured against the packs' own axis declarations + the canonical core "
        "sets):\n  " + "\n  ".join(wrong_axis)
    )


def test_the_row_shape_arms_still_hold() -> None:
    """The shape contract, kept so a malformed row cannot masquerade as a vocabulary red.

    ⛔ `old` is NOT required to be bare: a repair row that matches an already-written
    phantom spelling (`$old = 'dev:indicator'`) is a legitimate future shape, and this
    test must not foreclose the fix for the residual it documents.
    """
    assert MIGRATIONS, "MIGRATIONS is empty — the arms above would grade nothing"
    for entry in MIGRATIONS:
        assert len(entry) == 3, f"expected (old, new, entity), got {entry!r}"
        old, new, entity = entry
        assert old, f"{old!r} is empty — a row with no source spelling matches nothing"
        assert ":" in new, f"{new!r} must be namespaced (it is what gets STORED)"
        ns, kind = new.split(":", 1)
        assert ns and kind, f"malformed namespace/kind in {new!r}"
        assert entity in ENTITY_LABELS, f"{entity!r} is not an ENTITY_LABELS key"
    # The two #15316 rows, named so a revert is a red and not a silent re-ship.
    assert ("workflow", "product-strategy:workflow", "point") not in MIGRATIONS, (
        "the retired `workflow` row is back: it wrote a spelling no declaration "
        "produces, hiding the `:Point {pointKind:'workflow'}` population (#15316)"
    )
    assert ("indicator", "dev:indicator", "object") not in MIGRATIONS, (
        "the `dev:indicator` row is back: #7860 promoted `indicator` to a CORE Object "
        "kind and `dev` declares only `doraMetric: indicator`, so `dev:indicator` is "
        "a phantom (#15316)"
    )
    # ... and its REPAIR row must STAY. #15316: a graph migrated before #7860 stores
    # `objectKind:'dev:indicator'`, which no read filter expands to; that row is the only
    # thing in the tree that re-types it (measured on a real graph: the node goes
    # unfindable -> findable, and the row is inert where no damage exists). Named here
    # because a silent deletion would restore the residual while every other arm stays
    # green — no other arm requires a `$old` that is not a stored spelling.
    assert ("dev:indicator", "core:indicator", "object") in MIGRATIONS, (
        "the `dev:indicator` REPAIR row is gone: without it a graph that ran the retired "
        "`indicator` row keeps rows on a spelling no read filter carries (the #15316 "
        "residual, #15319)"
    )


def _exception_problem(
    key: tuple[str, str, str], reason: str, live: set[tuple[str, str, str]]
) -> str | None:
    """Why `key`/`reason` is not an acceptable recorded exception, or None if it is.

    Split out so the arm below can be graded by `test_the_exception_checker_rejects_...`:
    a membership rule nobody can make fail is not coverage.
    """
    if key not in live:
        return (
            f"_RECORDED_EXCEPTIONS names {key!r}, which is not a MIGRATIONS row — a stale "
            "exception silently excuses whatever row later takes its place"
        )
    if not reason.strip():
        return f"_RECORDED_EXCEPTIONS[{key!r}] carries no reason"
    if not re.search(r"#\d+", reason):
        return (
            f"_RECORDED_EXCEPTIONS[{key!r}] does not cite the issue that owns the "
            f"exception ({reason!r}) — an exception with no owner is the escape hatch "
            "this gate exists to close"
        )
    return None


def test_recorded_exceptions_are_live_and_explained() -> None:
    """An exception must name a row that still exists and cite the issue that owns it."""
    live = set(MIGRATIONS)
    for key, reason in _RECORDED_EXCEPTIONS.items():
        problem = _exception_problem(key, reason, live)
        assert problem is None, problem


def test_the_exception_checker_rejects_a_vacuous_entry() -> None:
    """Non-vacuity: the arm above must be ABLE to fail (it has no entries at this head)."""
    live = set(MIGRATIONS)
    assert _exception_problem(("ghost", "dev:ghost", "object"), "blocked by #15316", live)
    assert _exception_problem(next(iter(MIGRATIONS)), "TODO", live)
    assert _exception_problem(next(iter(MIGRATIONS)), "  ", live)
    assert _exception_problem(next(iter(MIGRATIONS)), "known bad until #15319 lands", live) is None
