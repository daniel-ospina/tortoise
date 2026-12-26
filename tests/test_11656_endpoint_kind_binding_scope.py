"""#11656 — the measured facts the endpoint-kind-binding scope rests on.

WHY THIS FILE EXISTS

`docs/plans/2026-11-09-11656-endpoint-kind-binding.md` and
`docs/research/2026-11-09-11656-kindpair-enforcement.md` carry load-bearing NUMBERS — how many declarations
exist, which predicates are declared more than once, which surfaces can write a declared label. A lane
implements against those numbers. A fresh review of the first revision found **three of them wrong**, all
produced the same way: asserted from a partial reading instead of re-measured.

  * "`hasPart` is declared 4 different ways" — it is declared **once** (`dev:theme → dev:epic`). The "four"
    counted `semantics: hasPart`, which rides four *different predicates*. A `semantics:` value is not a
    declaration.
  * "`fromKind`/`toKind` are acted on in exactly one place" — there are **four** production readers (the
    fourth — `pack_hierarchy._matching_row` + `_binding` — is the pair→writer resolver §5.5 says to reuse,
    not rebuild).
  * "a `create_edge`-only pin leaves 31 untested" — 3 declarations also bind the structural path
    (`hasPart`, `dependsOn`, and `ownedBy` since `#11001`), so 37
    (this line read "31 → 30" before `main` added three). That was the population the review counted;
    a FOURTH joining later — `realises`, once `#15666`'s relations ruling made it a predicate the
    structural writer accepts and this repo's `product-strategy` pack declared it over two kinds —
    is the change the routing guard below reds on. ⛔ The kind-bearing POPULATION is not restated
    here: it moves with every pack declaration (#15195 moved it again) and the census artifact is its
    graded home.

The assertions below read `packs/*/manifest.yaml` directly (offline: no graph, no SDK construction, no
network; the pack registry is loaded from `packs/`), so the SHAPE they grade — the mechanism set, the
routing, the kind/axis map — reds here rather than rotting in prose. ⛔ The population TOTALS
(declared / kind-bearing) are not restated: they move with every pack declaration, and their graded
home is `docs/evidence/11083/pack-relation-census.json` (held to a live re-derivation). ⛔ The PER-AXIS
PARTITION is graded by NOTHING — the artifact carries no axis cell and `_diff_hermetic` computes none,
so it must be re-measured by hand (plan §1 and §10 say the same). What reds here is the
SHAPE — which includes enumerating WHICH declarations are involved (the 6 shipped hierarchies, the
predicates that repeat), because that identity is the shape. This is the "dogfood the
repo's own declared relations" pin the brief's CI shape asks for.

It also pins the three DEFECTS the review found in the docs themselves — all are cheap, mechanical, and would
have shipped because nothing reads prose:

  * neither #11656 doc was registered in `docs/00_index.md` (the repo's ledger — how the next lane finds a
    doc);
  * a cited `.md` was written bare where the basename is ambiguous (more than one file under `docs/` is
    named `04-plan.md`), so the reference did not resolve from the citing document. ⛔ No hard count is
    carried here on purpose: the count rotted the moment this PR stopped adding an eighth `04-plan.md`,
    and the assertion's own message derives it.
  * the two docs carried **line-keyed citations**, and the branch's own final `main` merge moved every one of
    the `.py:<line>` ones into unrelated code (`sdk.py` +44…+62, `projection/__init__.py` +128) while both docs
    asserted the numbers were verified at the merge head. They are now **symbol-keyed** (`path.py::symbol`;
    a manifest by YAML key path, `packs/*/manifest.yaml::key.path`), per this repo's recorded rule
    (`S2-DECISION-SEAM.md`: *"assertions by NAME — never by line number"*), and the ban below is what keeps a
    later edit from reintroducing the class. ⛔ The ban's first revision matched **`.py` only**, so it was
    green over two `packs/*/manifest.yaml:<line>` citations the brief still carried while its header said
    none was carried (review F2 at `09f20512`); it now covers `.py`, `.yaml`/`.yml`, `.md` and `.json`, and
    `test_every_cited_yaml_locator_resolves` holds the replacement locator form to a real key. ⛔ Same
    reasoning as above: no count is written into an assertion, but this header says 40 in the scope and 33 in
    the brief at `12040d1554c1` (re-derive with the ban's own pattern; that is the maximum across every commit
    that touches either doc), because that is the size of the defect the ban covers.
  * the ban asserted only that a `path.py::symbol`-shaped TOKEN was present, never that the symbol EXISTS —
    so **three** citation classes shipped green, in **nine** occurrences at `f54f40b0c072` (six in the scope,
    two in the brief, one in this file): a method cited on the wrong class, a module attribute that is only a
    function-local import, and a method cited as a module-level name.
    `test_every_python_symbol_citation_resolves` imports the module and resolves each citation by `getattr`,
    which is the whole reason the symbol form beats the line number: a name that does not resolve is the same
    dead end in a new costume.
"""
from __future__ import annotations

import ast
import importlib
import inspect
import os
import re
import sys
from collections import Counter
from pathlib import Path

import yaml

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: I001
from tortoise.pack_registry import (
    CORE_KINDS,
    CORE_SUBCLASSES,
    LEGACY_KIND_ALIASES,
    PackRegistry,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
PACKS_DIR = REPO_ROOT / "packs"
SCOPE_DOC = REPO_ROOT / "docs" / "plans" / "2026-11-09-11656-endpoint-kind-binding.md"
BRIEF_DOC = REPO_ROOT / "docs" / "research" / "2026-11-09-11656-kindpair-enforcement.md"
INDEX_DOC = REPO_ROOT / "docs" / "00_index.md"

#: Roots whose `.py` files are cited but must NOT be imported here — importing a test module into a test
#: module (or a tool into the suite) is a side effect this pin does not need. A citation into one of these is
#: checked by NAME against the file's own AST instead, so an invented symbol still reds.
_NON_IMPORTABLE_ROOTS = ("tests", "tools")


def _call_window(source: str, marker: str) -> str:
    """The text of the FIRST call that opens at `marker`, up to its matching `)`.

    Exists so a source-shape pin can assert a property of ONE call instead of a whole function: `link_entities`
    carries `label=label` at three sites and `TortoiseSDK._ingest` at four, so a function-wide `in` check
    stays green when the argument passed at the door is deleted. ⛔ The LINE COUNTS are not restated: they
    were 270/955 when this sentence was written and have grown since (nothing here is bound to a number); a
    remembered figure of this shape is pure rot.
    """
    start = source.index(marker)
    open_paren = start + len(marker) - 1
    assert source[open_paren] == "(", f"`{marker}` does not end at an open paren in this source"
    depth = 0
    for idx in range(open_paren, len(source)):
        char = source[idx]
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0:
                return source[start: idx + 1]
    raise AssertionError(f"the call opened at `{marker}` never closes — the source this pin reads is malformed")


def _declared_relations() -> list[dict]:
    """Every `ontology.relations[]` row across the shipped packs, keyed by its namespace."""
    rows: list[dict] = []
    for manifest in sorted(PACKS_DIR.glob("*/manifest.yaml")):
        data = yaml.safe_load(manifest.read_text()) or {}
        namespace = data.get("namespace")
        if not namespace:
            continue  # `_template` ships nothing
        for rel in (data.get("ontology") or {}).get("relations") or []:
            if isinstance(rel, dict):
                rows.append({**rel, "_ns": namespace})
    return rows


def _kind_bearing(rows: list[dict]) -> list[dict]:
    return [r for r in rows if r.get("fromKind") and r.get("toKind")]


#: The bare LAYER spelling → the axis §1.1's partition buckets it on.
#:
#: ⛔ This is an explicit table, NOT `CORE_ENTITY_TYPES`. That constant is the *declaration* vocabulary
#: (`VALID_ENTITY_TYPES`: the 7 entity types a pack may name in `from`/`to`), not a set of axes, and mapping
#: every one of its names to `subject` bucketed `Object`, `Point`, `Event`, `Document`, `Action` and `Source`
#: on the WRONG axis — which also made the `assert a and b` guard in `_partition` unreachable for exactly
#: those six (round-26 P3: an assertion whose value cannot vary under any mutation is dead weight that
#: misleads the next reader, the same F3 class this file removes elsewhere). Measured at `ea3fd5c996da`:
#: no shipped pack spells any of the six bare, so the asserted partition was right while the map was wrong.
#: `documentKinds` fold to `object` — the same axis the pack leg of `_kind_axis_map` gives them.
#:
#: ⛔ `Action` and `Source` are deliberately ABSENT: §1.1 partitions Object/Event/Point/Subject only, so a
#: declaration naming one has no axis. Leaving them out keeps the guard REACHABLE (fail closed with the
#: "re-derive §1.1's partition" message) instead of silently bucketing them as `subject`.
_LAYER_AXES: dict[str, str] = {
    "Subject": "subject",
    "Object": "object",
    "Document": "object",
    "Event": "event",
    "Point": "point",
}


def _kind_axis_map(registry: PackRegistry) -> dict[str, str]:
    """Every kind spelling the packs or the core registry can name → the axis §1.1 partitions it on.

    Split out of the deleted `_axis_partition` helper so the map itself is testable on a synthetic registry: the pre-fix
    version's six wrong entries were unreachable from the shipped packs (none spells a bare core layer),
    so no assertion over the real partition could red on them — the wrongness was only observable here.

    ⚠️ `axis.setdefault` below resolves a `core:`-prefixed name that two canonical sets share by ITERATION
    ORDER, not by a declared rule. Measured overlaps: `decision` is in both `CANONICAL_EVENT_KINDS` and
    `CANONICAL_POINT_KINDS` (event wins), and `goal`/`plan`/`strategy`/`target` are in both
    `CANONICAL_OBJECT_KINDS` and `CANONICAL_POINT_KINDS` (object wins). No shipped declaration names any of
    them, so the partition is unaffected today — but a pack that starts writing `core:decision` would be
    bucketed `event` silently. Recorded rather than fixed (the round-26 P3 finding scoped it as a note); a
    future round that needs a verdict should make an overlapping name an ERROR here, never pick a winner.
    """
    from tortoise import pack_registry as pr

    axis: dict[str, str] = {}
    for pack in registry.packs.values():
        for attr, name in (("object_kinds", "object"), ("document_kinds", "object"),
                           ("event_kinds", "event"), ("point_kinds", "point")):
            for k in getattr(pack, attr, None) or []:
                axis[f"{pack.namespace}:{k}"] = name

    axis.update(_LAYER_AXES)
    # §6's Subject SUBKINDS are `subject` too, so a pack spelling one bare (`organization`, not
    # `core:organization`) resolves instead of tripping the guard. ONE source: `CORE_SUBCLASSES`.
    for kind in pr.CORE_SUBCLASSES["Subject"]:
        axis[kind] = "subject"
    for const, name in ((pr.CANONICAL_OBJECT_KINDS, "object"),
                        (pr.CANONICAL_EVENT_KINDS, "event"),
                        (pr.CANONICAL_POINT_KINDS, "point")):
        for k in const:
            axis.setdefault(k if ":" in k else f"core:{k}", name)
    return axis


def _partition(declarations: list[dict], axis: dict[str, str]) -> Counter:
    """Bucket `declarations` by `(fromKind axis, toKind axis)`, FAILING CLOSED on an unmapped kind.

    Split out of the deleted `_axis_partition` helper so the guard is testable: its reachability is the property the round-26
    P3 finding is about, and a declaration naming a bare core layer is the input that proves it.
    """
    partition: Counter = Counter()
    for rel in _kind_bearing(declarations):
        a, b = axis.get(rel["fromKind"]), axis.get(rel["toKind"])
        assert a and b, (
            f"{rel['_ns']}:{rel['predicate']} names a kind whose axis is unknown "
            f"({rel['fromKind']} -> {rel['toKind']}) — the kind catalog moved; re-derive §1.1's partition"
        )
        partition[(a, b)] += 1
    return partition


def _citation_path(rel: str) -> Path:
    """The file a `path.py::symbol` citation names.

    A bare `sdk.py` is relative to `tortoise/` (that is how both docs write a `tortoise/` module); an
    explicit `tortoise/…` or a non-production root (`tests/`, `tools/`) is repo-relative.
    """
    if rel.startswith("tortoise/") or rel.split("/", 1)[0] in _NON_IMPORTABLE_ROOTS:
        return REPO_ROOT / rel
    return REPO_ROOT / "tortoise" / rel


#: The citation FORM itself (`path.py::symbol`), quoted as prose in both docs — not a citation.
_CITATION_FORM_PROSE = ("path.py", "symbol")

#: One scanner for `path.py::symbol`, with NO backtick requirement.
#: ⛔ The resolver below matched closing backticks until round 24, so an UNBACKTICKED citation was invisible
#: to it: `sdk.py::NoSuchSymbol` — the same defect one character outside the quotes — shipped GREEN while its
#: backticked twin reddened. Measured at this head, the widened and the backtick-only scans return the SAME
#: set for both documents — no bare citation exists today — so widening costs nothing now and closes the
#: variant for the next edit: the same fail-open the round-18 review filed against the ban, one level down (a
#: scanner that requires a decoration, not a citation).
_PY_SYMBOL_CITATION = re.compile(r"([A-Za-z0-9_./-]+\.py)::([A-Za-z_][A-Za-z0-9_.]*)")


def _python_symbol_citations(text: str) -> set[tuple[str, str]]:
    """Every `path.py::symbol` citation in `text` — backticked or not, that is prose decoration, not identity."""
    return set(_PY_SYMBOL_CITATION.findall(text))


def _module_for(path: Path) -> str | None:
    """The import path for a citation's file, or `None` when the file is not importable as `tortoise.*`."""
    rel = path.relative_to(REPO_ROOT).as_posix()
    if not rel.startswith("tortoise/"):
        return None
    p = rel[len("tortoise/") :]
    if p == "__init__.py":
        return "tortoise"
    if p.endswith("/__init__.py"):
        return "tortoise." + p[: -len("/__init__.py")].replace("/", ".")
    return "tortoise." + p[: -len(".py")].replace("/", ".")


def _unresolved_python_citations(text: str, label: str) -> list[str]:
    """Every citation in `text` that names a file or symbol the repo does not hold, as readable failures.

    Extracted from the document row so the reach of the resolver can be proved on a SYNTHETIC string: the
    live documents no longer carry the shapes it must catch, which is exactly why a live-only pin cannot
    fail on them (the round-20 lesson this file is built on).
    """
    unresolved: list[str] = []
    for rel, symbol in sorted(_python_symbol_citations(text)):
        if (rel, symbol) == _CITATION_FORM_PROSE:
            continue
        # ⛔ The FILE is resolved FIRST, and a file that does not exist is a failure.
        # An earlier revision folded "not a `tortoise/` module" and "no such file" into one
        # `None` and skipped both, so an invented module (`sdkk.py::…`) passed green — the very
        # dead end this row exists to close, one level up. A missing file is not a scope decision.
        path = _citation_path(rel)
        if not path.exists():
            unresolved.append(f"{label}: `{rel}::{symbol}` — no such file `{rel}`")
            continue
        module_name = _module_for(path)
        if module_name is None:
            if not _ast_declares(path, symbol):
                unresolved.append(f"{label}: `{rel}::{symbol}` — `{path.name}` declares no `{symbol}`")
            continue
        node = importlib.import_module(module_name)
        try:
            for part in symbol.split("."):
                node = getattr(node, part)
        except Exception as exc:  # AttributeError in practice; an import hole surfaces too
            unresolved.append(
                f"{label}: `{rel}::{symbol}` does not resolve in `{module_name}` ({type(exc).__name__})"
            )
    return unresolved


def _ast_declares(path: Path, symbol: str) -> bool:
    """True when `symbol` resolves down `path`'s AST the way `getattr` resolves against a module.

    The first part must be declared at MODULE level; each later part must be declared in the body of the
    `ClassDef` the previous part resolved to. Flattening every name in the file into one set — the first
    revision of this helper — accepts `SomeOtherClass.method` and even a function-local variable, which is
    the same wrong-qualifier defect (`_EdgeHandlers._upsert_point_edges`) this pin exists to catch.
    """

    def _scope(body: list[ast.stmt]) -> dict[str, dict]:
        declared: dict[str, dict] = {}
        for node in body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                declared[node.name] = {}
            elif isinstance(node, ast.ClassDef):
                declared[node.name] = _scope(node.body)
            elif isinstance(node, (ast.Assign, ast.AnnAssign)):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                for target in targets:
                    if isinstance(target, ast.Name):
                        declared[target.id] = {}
        return declared

    scope = _scope(ast.parse(path.read_text()).body)
    for part in symbol.split("."):
        if part not in scope:
            return False
        scope = scope[part]
    return True


class TestTheInventoryTheScopeCites:
    """§1 of the scope: the counts that decide which doors must be gated.

    ⛔ No TOTAL is restated here: an aggregate figure moves with every pack declaration
    (#15195's charged-set decision moved it again), and a remembered one is what reddened
    `main`. What IS graded is the SHAPE of the inventory — the routing, the mechanism set, the
    kind/axis map, and the per-declaration IDENTITY of which predicates and which universes are
    involved (that identity IS the shape, so `test_every_repeated_predicate_carries_kinds_on_distinct_pairs`
    and `test_the_declarations_a_naive_binding_test_would_disable` are shape assertions,
    not remembered totals) — while the aggregate figures
    live in the census artifact
    (`docs/evidence/11083/pack-relation-census.json`, held to a live re-derivation by
    `tests/test_pack_logic_census_11083.py::test_h1_committed_artifact_equals_a_live_rederivation`).
    """

    def test_every_kind_bearing_declaration_carries_a_core_mechanism(self):
        """Every kind-bearing declaration rides a CORE mechanism (`IMPL` or `NAND`).

        This is the fact that makes the OPERATOR path the seam. ⛔ The SPLIT is deliberately not
        restated here: the per-mechanism counts move with every pack declaration (the NAND row
        `competesWith` became a declaration-only charged set under #15195), and a remembered Counter
        is what reddened main. What must hold is the invariant: no kind-bearing relation rides a
        mechanism outside the core set.
        """
        from tortoise.pack_registry import SEMANTICS_MECHANISMS
        from tortoise.projection.edges import STRUCTURAL_WRITE_PREDICATES

        bearing = _kind_bearing(_declared_relations())
        mechanisms = Counter(r.get("mechanism") for r in bearing)
        assert set(mechanisms) <= {"IMPL", "NAND", "coherence", None}, mechanisms
        for r in bearing:
            if r.get("mechanism") is None:
                assert r["predicate"] in STRUCTURAL_WRITE_PREDICATES, r
                assert r.get("semantics") not in SEMANTICS_MECHANISMS, r

    def test_the_routing_the_gate_choice_rests_on(self):
        """Which write paths each declaration binds — the number the brief's §2.1 write-path table calls for.

        ⚠️ **Not the same population as §1.1's direct-shape split.** That one excludes the ONE
        Point-involved row (`agent-ops:groundedIn`); this one is the **operator-path-only** population
        (its complement is `hasPart`/`dependsOn`/`ownedBy`/`realises`, which ALSO bind the structural
        path). The two sets differ, so citing one where the other is meant sends a lane building pin 14's
        fixture to the
        wrong set — and omits exactly the one Point-bearing row (`agent-ops:groundedIn`, `Object→Point`)
        §1.1's own paragraph requires that arm to cover.

        `relation_write_paths()` is the real routing predicate — the `mechanism` counts above are only a
        proxy for it. ⛔ NO COUNTS are restated here: they move with every pack declaration (#15195's
        charged-set decision removed one), and a remembered population is what reddened `main`. What is
        graded is the ROUTING: every kind-bearing declaration binds the OPERATOR path, and exactly four
        (`hasPart`, `dependsOn`, `ownedBy`, `realises`) ALSO bind the structural path. ⛔ That identity set
        is the SHAPE this guard exists to grade, not a remembered population: `realises` joined it when
        `#15666` put the predicate in the structural writer's accepted set, so the row this repo declares
        over `feature → capability` writes a real direct edge instead of an operator bridge. A change to
        `CORE_PREDICATES` or to `relation_write_paths` itself must red here rather than leave the scope
        silently wrong.
        """
        from tortoise.pack_registry import relation_write_paths

        bearing = _kind_bearing(_declared_relations())
        structural = [r["predicate"] for r in bearing if "structural" in relation_write_paths(r)]
        # The SET, not the multiset: the SHAPE this guard grades is WHICH predicates
        # bind the structural path, and a new ROW on one of them (declaring
        # `hasPart` a second time — as `#15643` does for
        # `component → interface`) must not red here with the routing intact.
        assert set(structural) == {
            "authoredBy", "dependsOn", "hasPart", "managedBy", "ownedBy",
            "produces", "realises", "related", "serves"}, sorted(set(structural))
        assert all(bool(relation_write_paths(r)) for r in bearing), (
            "every kind-bearing declaration binds at least one write path"
        )
        for r in bearing:
            paths = relation_write_paths(r)
            if "operator" not in paths:
                assert r.get("mechanism") is None and "structural" in paths, (r, paths)

    def test_haspart_is_declared_as_a_predicate_not_only_as_a_semantics_value(self):
        """⛔ The review's P1: revision 1 claimed "4 packs, 4 different pairs".

        `hasPart` appears as a declared *predicate* on two rows at this head — `dev:theme → dev:epic`
        (the one #11656 measured) and `product-strategy:component → product-strategy:interface`, added
        by `#15643`'s part-of row. The number is not the invariant: what reds here is a row that
        states its meaning through `semantics: hasPart` while declaring a DIFFERENT predicate, which
        is the miscount revision 1 made (`semantics` read as `predicate`).
        """
        haspart = [r for r in _declared_relations() if r.get("predicate") == "hasPart"]
        pairs = {(r["_ns"], r["fromKind"], r["toKind"]) for r in haspart}
        assert ("dev", "dev:theme", "dev:epic") in pairs, sorted(pairs)
        assert len(pairs) == len(haspart), (
            "a `hasPart` predicate row is declared twice over the same pair "
            f"— a duplicate declaration, not a second connection: {sorted(pairs)}"
        )

        # The miscount's source: `semantics: hasPart` rides SEVERAL DIFFERENT predicates. #16665 moved
        # venture's `partOf` onto the canonical `hasPart` predicate itself, so five rows over three
        # distinct predicates remain (`decomposesInto`, `contains` ×2, `partOfSprint` ×2 — the second
        # `partOfSprint` is #17016's `pm:sprint → dev:issue` bridge).
        semantics_only = [r for r in _declared_relations()
                          if r.get("semantics") == "hasPart" and r.get("predicate") != "hasPart"]
        assert len(semantics_only) == 5, [r["predicate"] for r in semantics_only]
        assert {r["predicate"] for r in semantics_only} == {
            "decomposesInto", "contains", "partOfSprint"}, sorted({r["predicate"] for r in semantics_only})

    def test_the_layer_axis_table_buckets_each_layer_and_leaves_the_guard_reachable(self):
        """Round-26 P3: six of `CORE_ENTITY_TYPES`' seven layers were mapped to `subject`.

        `_axis_partition` (since deleted with the remembered-figure row) used to do `for kind in pr.CORE_ENTITY_TYPES: axis[kind] = "subject"`. That
        constant is `VALID_ENTITY_TYPES` — the *declaration* vocabulary — so the loop did not say "a layer
        is a Subject", it said **every** core layer is one, and `Object`, `Point`, `Event`, `Document`,
        `Action` and `Source` all landed on the wrong axis. Two consequences, both attributable to the pin:

          1. a pack spelling a layer bare (`fromKind: Object` is a documented manifest convention — `Subject`
             is already spelled bare) is bucketed `subject`, so the deleted direct-shape row WOULD HAVE
             reddened with "the partition moved" and pointed the next lane at the docs or the figures instead
             of at the one line that needs changing — the same misleading-repair shape §1.1's errata records.
             ⛔ That row is gone, so NOTHING asserts the real partition now; which is why this row drives the
             map directly with a synthetic registry instead of relying on a shipped-pack assertion;
          2. the `assert a and b, "… names a kind whose axis is unknown"` guard is UNREACHABLE for those six
             names, because the map always answers for them, wrongly. That is the F3 class this file
             removes elsewhere: an assertion whose value cannot vary under any mutation.

        ⛔ Neither was reachable from the shipped packs (measured: the only bare core layer any manifest
        names is `Subject`), so no assertion over the real partition could ever red on them. This
        row is therefore the only place the wrongness is observable, which is why it drives the map
        directly with a synthetic registry. Non-vacuity: reverting `_LAYER_AXES` to `CORE_ENTITY_TYPES`
        reds the axis dict, the absent-pair leg and the guard-reachability leg at once.
        """

        class _NoPacks:
            def __init__(self) -> None:
                self.packs: dict = {}  # no pack-declared kinds — the core table is the whole subject

        axis = _kind_axis_map(_NoPacks())  # type: ignore[arg-type]

        # 1. Every layer with an axis on §1.1's partition resolves to THAT axis. `Document` folds to
        #    `object` for the same reason the pack leg maps `document_kinds` there.
        assert {k: axis.get(k) for k in ("Subject", "Object", "Document", "Event", "Point")} == {
            "Subject": "subject",
            "Object": "object",
            "Document": "object",
            "Event": "event",
            "Point": "point",
        }, "a core LAYER resolved to an axis other than its own — check `_LAYER_AXES`"

        # 2. The two layers with NO axis on this partition stay UNMAPPED, so the guard can fire for them.
        #    ⛔ `assert ... not in axis`, not `axis.get(k) is None`: the wrong direction is an entry, and
        #    the pre-fix code wrote one for every member of `CORE_ENTITY_TYPES`.
        for kind in ("Action", "Source"):
            assert kind not in axis, (
                f"`{kind}` has no axis on §1.1's partition, so mapping it buckets a declaration silently "
                f"and disables the unknown-axis guard — it must stay absent (got {axis[kind]!r})"
            )

        # 3. §6's Subject SUBKINDS resolve bare, from the SAME authority `expand_kind` reads.
        for kind in CORE_SUBCLASSES["Subject"]:
            assert axis.get(kind) == "subject", f"the §6 Subject subkind `{kind}` must be `subject`"

        # 4. The guard is REACHABLE end-to-end: a declaration naming one of the absent layers fails closed
        #    with the message that sends the reader to §1.1. Before the fix this input bucketed cleanly as
        #    `("subject", "subject")` — a silent wrong answer, which is the defect. ⛔ Both endpoints: the
        #    pre-fix loop mapped ALL SEVEN `CORE_ENTITY_TYPES` to `subject`, and the canonical legs below it
        #    only ever write the `core:`-PREFIXED spelling, so bare `Object` was never re-keyed to `object`.
        #    Re-derive it, do not read it back — an earlier revision of this comment said `object` here.
        with pytest.raises(AssertionError, match="axis is unknown"):
            _partition(
                [{"fromKind": "Action", "toKind": "Object", "predicate": "probe", "_ns": "probe"}],
                axis,
            )

    def test_every_repeated_predicate_carries_kinds_on_distinct_pairs(self):
        """D3's evidence, on the correct rows (the corrected §1.3 / brief §4.4).

        A predicate declared on more than one row is a MULTIPLICITY case only if the rows name
        DIFFERENT pairs: two declarations of one pair is a duplicate declaration, which is the
        miscount revision 1 made (`semantics: hasPart` read as `predicate: hasPart`). The counts
        are a SNAPSHOT and move with every pack declaration (`#15643` added `hasPart` and
        `realises` a second time each), so the population is pinned as a figure while the
        distinctness is asserted for EVERY repeated predicate — the name says what it grades.
        """
        bearing = _kind_bearing(_declared_relations())
        counts = Counter(r.get("predicate") for r in bearing)
        repeated = {p: n for p, n in counts.items() if n > 1}
        # `hasPart` and `realises` became multiplicity cases at `#15643`'s second rows
        # (`component → interface`, `component → capability`); the figures below are the
        # population at this head. #17016's spine bridges move `addresses` (+5),
        # `produces` (+1) and add `partOfSprint` (×2), while moving `dev`'s
        # Core↔Core duplicates back into CORE_RELATIONS drops `hasTarget` and
        # `measuredBy` out of the pack-declared repeated set. The product bundle
        # row (`product → product` `hasPart`) moves `hasPart` to 16. #17449 adds
        # `marketing:talkingPoint` -> self and -> `product-strategy:valueProposition`
        # `supports` rows, moving `supports` to 2.
        assert repeated == {
            "addresses": 36, "assignedTo": 2, "contains": 2, "dependsOn": 5,
            "hasPart": 16, "ownedBy": 8, "partOfSprint": 2, "produces": 4,
            "realises": 6, "related": 12, "serves": 8, "supports": 2,
            "targets": 2}, repeated

        # ⛔ The part the NAME promises, for every repeated predicate: each one's rows name
        # DISTINCT pairs. Without this leg the count assertion alone would pass over a
        # duplicate declaration over the same pair — the exact shape this test exists to
        # falsify — so `hasPart`/`hasTarget`/`contains`/… are covered as well as `addresses`.
        for predicate, count in repeated.items():
            rows = [r for r in bearing if r.get("predicate") == predicate]
            pairs = {(r["fromKind"], r["toKind"]) for r in rows}
            assert len(pairs) == count, (
                f"`{predicate}` is declared {count}× over only {len(pairs)} distinct "
                f"pair(s) — a duplicate declaration, not a multiplicity case: {sorted(pairs)}")

        addresses = [r for r in bearing if r.get("predicate") == "addresses"]
        assert len([r for r in addresses if r["_ns"] == "product-strategy"]) == 10

    def test_the_declarations_a_naive_binding_test_would_disable(self):
        """D3 must bind the vocabulary a declaration NAMES, not only the declaring pack's.

        Under the naive "both kinds in the declaring pack" test every row in the two
        lists below becomes permanently `unbound` — never enforced, never warned
        about — and `portfolio:marks` is load-bearing
        (`domain_validators._portfolio_mark_contract`). The `toKind: Subject` rows
        are layer-valued (the Subject layer, not a pack kind), and the others name a
        foreign/dependency namespace explicitly.

        ⚠️ The `#7860` goal-measurement rows are counted here because the naive rule
        really does disable them: a `core:` endpoint is not in `dev`'s OWN vocabulary
        list, so "both kinds in the declaring pack" would leave them unenforceable
        even though `core:goal`/`core:indicator`/`core:target` resolve in every
        universe. That is the D3 argument, not an edge case of it.

        ⛔ The lists are the population at this head: #17016 moved `dev`'s four
        Core↔Core duplicates back into CORE_RELATIONS (dropping `hasTarget`×2 and
        `measuredBy`×1 from the pack-declared cross set) and added the spine
        bridges (`addresses`×5, `produces`, `partOfSprint`, `gtm:deal → Subject`).
        #17449 adds the `marketing:talkingPoint → product-strategy:valueProposition`
        `supports` spine bridge to the cross set.
        """
        bearing = _kind_bearing(_declared_relations())
        cross, layer = [], []
        for r in bearing:
            declared = {(r["fromKind"] or "").split(":", 1)[0],
                        (r["toKind"] or "").split(":", 1)[0]}
            if r["toKind"] == "Subject":
                layer.append(r["predicate"])
            elif any(ns and ns != r["_ns"] for ns in declared):
                cross.append(r["predicate"])
        assert sorted(cross) == (
            ["addresses"] * 26 + [
                "authoredBy", "constrainedBy", "dependsOn", "deploysTo",
                "groundedIn", "hasPart", "hasPart", "hasPart", "hasTarget",
                "implements", "manifests", "marks", "measuredBy", "partOfSprint",
                "produces", "produces", "realises",
                "related", "related", "related", "related", "related", "related", "related",
                "serves", "supports"]), cross
        assert sorted(layer) == ["assignedTo", "assignedTo", "holds", "managedBy",
                                 "ownedBy", "ownedBy", "ownedBy", "ownedBy",
                                 "ownedBy", "ownedBy", "ownedBy", "ownedBy"], layer
        # ⛔ No `len(cross) + len(layer) == <N>` row here. The two exact sorted rows above FIX both lists, so
        # such a row is determined by them: any edit that makes it false has already reddened those two
        # `assert sorted(...)` rows first, and it can never be the failing row under any mutation (review F3
        # — a DEAD assertion in a file whose header says every assertion below must be able to FAIL). The
        # arithmetic is the message those two rows carry, not a third claim; neither the total nor the line
        # numbers are restated, because both move.

    def test_a_layer_valued_declaration_binds_after_11000s_six_leg(self):
        """Pin 12 (§5.3): `toKind: Subject` must **bind**, not sit `unbound` forever.

        `Subject` is a layer (`pack_registry.CORE_ENTITY_TYPES`), not a kind, so a declaration naming it is
        only enforceable if the expansion table carries ONTOLOGY §6's core hierarchy. Before `#11000`'s §6
        leg landed this measured `['Subject']` — a single element — and every layer-valued declaration
        (§5.2: `assignedTo` twice, `holds`) was permanently `unbound`: never enforced, never warned about.

        This pin is deliberately **behavioural, not textual**: it asserts the expansion, so a regression of
        the §6 leg reds here instead of silently re-`unbound`ing the layer case while the prose still says
        it binds. Measured at this head: 12 kinds — six bare plus their six `core:` spellings.
        """
        registry = PackRegistry(PACKS_DIR)
        registry.load_all()

        expanded = registry.expand_kind("Subject")
        # The §6 subtypes a layer-valued declaration has to admit, spelled both ways.
        for kind in ("organization", "team", "role", "naturalPerson"):
            assert kind in expanded, (
                f"`{kind}` missing from expand_kind('Subject') — #11000's §6 leg regressed and every "
                f"`toKind: Subject` declaration (assignedTo ×2, holds, ownedBy) is `unbound` again"
            )
            assert f"core:{kind}" in expanded, f"`core:{kind}` spelling missing from expand_kind('Subject')"
        assert "Subject" in expanded, "INVARIANT (#6146): the argument is always in its own expansion"
        # The population is DERIVED from §6's subject vocabulary, not frozen as a count. It
        # read `== 12` from `#11000`'s era, and `#15707` legitimately outgrew it when `agent`
        # became a Subject kind — the literal has been RED on `main` since, reporting a lawful
        # ontology addition as a regression of the very leg this pin guards. What the pin must
        # falsify is a MISSING kind (or a missing `core:` spelling), and that is what it now
        # compares: drop `core:role` from `SUBJECTS` in memory and this reds.
        from tortoise.extractor_v2 import SUBJECTS
        expected = {"Subject", "core:Subject", "product-strategy:customer", "product-strategy:competitor"}
        for kind in SUBJECTS:                       # the `core:<kind>` §6 rows
            expected |= {kind, kind.split(":", 1)[1]}
        assert set(expanded) == expected, (
            "expand_kind('Subject') is not exactly §6's Subject vocabulary in both spellings — a "
            f"MISSING kind re-`unbound`s every `toKind: Subject` declaration; measured {expanded}")

        # The direction D2 leans on, which #11000 Leg A added: a child carries its parent, transitively.
        issue = registry.expand_kind("dev:issue")
        assert "WorkItem" in issue, "#11000 Leg A regressed: `dev:issue` no longer carries its `subclassOf` parent"
        assert "Object" in issue, "upward closure is no longer transitive: `dev:issue` should reach `Object`"

    def test_every_carries_example_resolves_to_a_declared_kind(self):
        """The brief's transitivity examples must name KINDS the expansion really carries (§4.3).

        Review P3-1 (PR #11671) found §4.3's downward example — *"`WorkItem` carries `dev:requirement`"* —
        false, and it had survived ten review rounds because nothing resolves prose. `dev:requirement` is
        **not a kind**: it is a READ-ONLY legacy spelling of `product-strategy:requirement`
        (`pack_registry.LEGACY_KIND_ALIASES`), so it shows up inside `expand_kind("WorkItem")` without ever
        being declared — which is exactly how the sentence looked true. The row that does exist,
        `requirement: WorkItem`, is a **direct child**, so "grandchild" was wrong too.

        This pin resolves EVERY `` `X` carries `Y` `` example in the brief against the registry, the same way
        `test_every_cited_markdown_path_resolves` resolves its citations, so a wrong example reds here
        instead of rotting in prose. The depth half of the finding is
        `test_the_downward_example_is_a_pack_kind_two_levels_below_a_core_kind`.
        """
        registry = PackRegistry(PACKS_DIR)
        registry.load_all()
        declared = {kind for kinds in registry.list_all_kinds().values() for kind in kinds} | set(CORE_KINDS)
        legacy_spellings = {s for spellings in LEGACY_KIND_ALIASES.values() for s in spellings}

        examples = re.findall(r"`([A-Za-z][\w:-]*)` carries `([A-Za-z][\w:-]*)`", BRIEF_DOC.read_text())
        assert examples, (
            "the brief makes no `X` carries `Y` transitivity example at all — §4.3's job is to state the "
            "closure WITH an example, so a scanner that finds none is asserting nothing"
        )
        for parent, child in examples:
            assert child not in legacy_spellings, (
                f"the brief says `{parent}` carries `{child}`, but `{child}` is a READ-ONLY legacy spelling "
                f"({sorted(legacy_spellings)}), not a declared kind: it appears in an expansion without being "
                "a kind, which is how review P3-1's `dev:requirement` example read as true"
            )
            assert child in declared, (
                f"the brief says `{parent}` carries `{child}`, but no pack or CORE row declares `{child}`"
            )
            assert child in registry.expand_kind(parent), (
                f"the brief says `{parent}` carries `{child}`, but the expansion does not carry it — "
                f"measured {sorted(registry.expand_kind(parent))}"
            )

    def test_the_downward_example_is_a_pack_kind_two_levels_below_a_core_kind(self):
        """§4.3's corrected downward example — `Object` → `Project` → `dev:epic` — is really two levels.

        The finding's second half: the old example was one level (`requirement: WorkItem`), presented as
        "grandchildren". This pin holds the replacement to the depth the sentence claims: the grandchild is
        a PACK kind, its declared parent is a CORE kind, and that parent is itself a child of the kind the
        sentence starts from — so it cannot be restated as a direct-child example later either.
        """
        registry = PackRegistry(PACKS_DIR)
        registry.load_all()

        # The chain the sentence names, one link at a time.
        assert "Project" in CORE_SUBCLASSES["Object"], (
            "`Project` is no longer a CORE child of `Object` — §4.3's corrected example lost its middle link"
        )
        assert "dev:epic" in registry.expand_kind("Project"), (
            "`dev:epic` is no longer carried by `Project` (`packs/dev/manifest.yaml` `subclassOf`)"
        )
        assert "dev:epic" in registry.expand_kind("Object"), (
            "downward closure is no longer transitive: `Object` should reach the PACK kind `dev:epic`"
        )
        # …and NOT a direct child of `Object`, which is what makes it a grandchild rather than a restatement.
        assert "dev:epic" not in CORE_SUBCLASSES["Object"], (
            "`dev:epic` is now a DIRECT child of `Object`, so §4.3's example no longer demonstrates two levels"
        )


class TestTheSeveritySeamThePrecedenceMustAnswerFor:
    """§2.1 of the scope: the enforcement map cannot carry D1's refuse half on the shipped tree."""

    def test_no_shipped_pack_declares_a_per_relation_enforcement_level(self):
        for manifest in sorted(PACKS_DIR.glob("*/manifest.yaml")):
            data = yaml.safe_load(manifest.read_text()) or {}
            levels = ((data.get("extraction") or {}).get("enforcement") or {}).get("relations")
            assert not levels, (
                f"{manifest.parent.name} now declares per-relation enforcement {levels!r} — the scope's "
                "§2.1 rests on the shipped tree declaring NONE, which is why the kind-pair check carries its "
                "own `block` default instead of inheriting the enforcement map's `warn`"
            )

    def test_every_kind_bearing_declaration_resolves_warn_through_the_real_seam(self):
        registry = PackRegistry(PACKS_DIR)
        registry.load_all()
        resolved: Counter = Counter()
        for rel in _kind_bearing(_declared_relations()):
            pack = registry.get_pack(rel["_ns"])
            assert pack is not None, rel["_ns"]
            resolved[pack.enforcement_for_relation(rel["predicate"])] += 1
        assert set(resolved) == {"warn"}, resolved


class TestTheThirdDoorExists:
    """⛔ The review's P0: `create_direct_edge` is in scope, and this is the evidence."""

    def test_create_direct_edge_takes_a_declared_label(self):
        from tortoise.sdk import TortoiseSDK

        params = inspect.signature(TortoiseSDK._create_direct_edge).parameters
        assert "label" in params, "the direct door takes the declared predicate, so it IS a declared-relation writer"
        assert "from_kind" not in params and "to_kind" not in params

    def test_create_direct_edge_carries_no_kind_or_declaredness_check(self):
        """Nothing at this door inspects kinds today — the gate is what #11656 adds there."""
        from tortoise.sdk import TortoiseSDK

        source = inspect.getsource(TortoiseSDK._create_direct_edge)
        for absent in ("kind_pair_verdict", "undeclared_relation", "expand_kind"):
            assert absent not in source, (
                f"`{absent}` now appears in create_direct_edge — re-derive §1.2: either the gate landed "
                "(move this pin to its positive form) or a check was added at a door the scope does not name"
            )

    def test_two_public_surfaces_route_a_plain_operator_to_the_direct_door(self):
        """`link_entities`' operator-less arm, and `ingest`'s own `direct` route.

        Both pass the caller's `label` straight through and neither is kind-checked, so the door is reachable
        with a DECLARED predicate from two surfaces — not from one internal primitive.

        ⛔ **Every `label=label` assertion below is scoped to the `create_direct_edge(...)` CALL, not to the
        whole function.** `link_entities` carries `label=label` at three sites and `TortoiseSDK._ingest` at
        four; a function-wide `in` check stays green when the pass-through at the door is deleted, which is
        the exact removal this pin exists to catch (review P2-4). Lengths are deliberately not restated.
        """
        from tortoise.sdk import TortoiseSDK

        linking = inspect.getsource(TortoiseSDK._link_entities_body)
        assert 'upper in ("IMPL", "NAND") and operator is not True' in linking
        assert "label=label" in _call_window(linking, "self._create_direct_edge("), (
            "`link_entities` no longer passes the caller's `label` into `create_direct_edge` — the door would "
            "then be reachable with no declared predicate, and §1.1's direct-shape count would have to be "
            "re-derived"
        )

        ingest = inspect.getsource(TortoiseSDK._ingest)
        # ⛔ LEADING NEWLINE, not a bare substring. `sdk.py` also carries
        # `if _request_route == "direct" and _route == "operator":` — `_request_route` ENDS IN `_route`,
        # so the needle matches INSIDE it (not at the end of the line) — so a bare `in` check stayed green
        # with the real branch deleted, which is
        # the file's own F3 rule ("a weaker assertion beside a behavioural one, whose message claims
        # precedence it cannot earn"). The anchor pins the branch at a line start.
        assert '\n                if _route == "direct":\n' in ingest, (
            "the bundle writer's direct route — the second public path — no longer branches on "
            "`_route == \"direct\"` at a statement boundary. A substring test here is satisfied by the "
            "`_request_route` decoy above it, which is why this anchor is newline-delimited"
        )
        assert "label=label" in _call_window(ingest, "self._create_direct_edge("), (
            "`ingest`'s direct route no longer passes `label` into `create_direct_edge` — the second public "
            "path to the door is gone and the delta §1.1 counts would have to be re-derived"
        )

    def test_point_mediated_route_docstring_states_the_point_only_rule(self):
        """⚠️ Pins the DOCSTRING, not the behaviour — named so the title cannot promise more.

        A mutant that made `_point_mediated_route` reify an `Object↔Object` pair would keep this row green; the
        behavioural half of §1.1's claim is graded by the graph probe
        (`tests/test_pack_logic_writeprobe_11083.py`, which compares the artifact's per-row `written` cells
        against a live write probe) — NOT by `pack_relation_census.py --check`, whose `_diff_hermetic`
        deliberately EXCLUDES `written`/`written_direction`. This row exists because §1.1's *reading* of the
        code is what the scope quotes, and a silent docstring edit would change what a lane believes
        without reddening anything else (review P3).
        """
        from tortoise.sdk import TortoiseSDK

        doc = inspect.getdoc(TortoiseSDK._point_mediated_route) or ""
        assert "Object↔Object" in doc and "operator-mediated" in doc
        assert "not Point-bearing" in doc, (
            "the docstring no longer says Subject/Event endpoints are not Point-bearing — §1.1's direct-shape count rests "
            "on them taking the Object path"
        )

    def test_the_direct_door_has_its_OWN_replay_fold(self):
        """⛔ The P1 a fresh review found: there are **two** replay folds, not one.

        §1.2 of the scope listed only the operator fold (`_EdgeHandlers._create_edges`). `create_direct_edge`'s
        writes are replayed by the `DirectEdgeCreated` fold in `rebuild_all`'s pass-2b — a SEPARATE site that
        MERGEs the journaled rel type, so gating the door live and not here reproduces the
        `derived == replay(journal)` divergence on the door §1.1 calls dominant.

        ⛔ **Every assertion below is scoped to a WINDOW starting at the fold marker**, because the same
        strings occur elsewhere in this 17k-line module and a whole-file `in` check cannot fail: `MERGE
        (a)-[:{etype}]->(b)` also appears in the `DirectEdgeRepoint` leg, and `#9553 class 4` in two
        unrelated places. A file-wide assertion would stay green if the creation fold were deleted.

        The predicate is in a DIFFERENT key per producer: `edge_type` for a structural-lane record
        (the journal call in `sdk.py::TortoiseSDK._record_structural_edge`), a `label` property for a
        `create_direct_edge` record (`sdk.py::TortoiseSDK.create_direct_edge`,
        restored through `DIRECT_EDGE_ATTR_KEYS`). That distinction is the scope's §1.2 item 6.
        """
        lines = (REPO_ROOT / "tortoise" / "projection" / "__init__.py").read_text().splitlines()
        starts = [i for i, ln in enumerate(lines) if "fold ``DirectEdgeCreated``" in ln]
        assert len(starts) == 1, f"expected exactly one DirectEdgeCreated fold marker, found {len(starts)}"
        # The window ENDS where the interleaved stream begins CONSUMING (#8722).
        # The two direct-edge legs used to be adjacent blocks, so the bound was
        # `for ev in direct_repoint_events`; after #8722 they are the `_kind ==
        # 1` / `_kind == 0` branches of ONE `for … in direct_edge_replay` loop,
        # so the loop header is the boundary that excludes the repoint branch
        # (`etype = ev.get("edge_type")` occurs there too, and
        # `MERGE (a)-[:{etype}]->(b)` in it as well). Cited by SIGN, never by
        # line number: a `:<line>` here was 127 lines stale on the commit that
        # introduced it and pointed INSIDE the window it claims to exclude
        # (round-17 P2-2). Without this bound the assertion below could not
        # fail — the copy it means to exclude satisfies it.
        ends = [i for i in range(starts[0], len(lines))
                if "for _seq, _kind, _ev in direct_edge_replay:" in lines[i]]
        assert ends, (
            "the seq-ordered direct-edge stream is gone — the window's end bound "
            "has to be re-derived against whatever replays the two legs now")
        window = "\n".join(lines[starts[0]: ends[0]])

        # ⛔ The window above is this fold's TEXT, and after #8722 the interleave
        # moved everything that makes it RUN out of it: the branch that calls the
        # helper and the `DirectEdgeRepoint` branch are both BELOW the stream
        # header (the helper's only call site is at the loop's `else:`). Measured
        # on the repair that re-derived the bound alone: replacing the call with
        # `pass` — orphaning the helper — left every assertion above GREEN, and so
        # did neutering `if _kind == 1:`. That is this leg's docstring premise
        # ("there are TWO replay folds, not one") quietly ceasing to be measured,
        # so the two branches are pinned explicitly.
        #
        # SCOPED to the stream's own body, not the module: the loop header is at
        # this function's statement indent, so the first following non-blank line
        # that OUTDENTS from it ends the stream. A file-wide `in` would be
        # satisfied by the helper's `def` above and could not fail.
        _header_indent = len(lines[ends[0]]) - len(lines[ends[0]].lstrip())
        stream_end = next(
            (i for i in range(ends[0] + 1, len(lines))
             if lines[i].strip()
             and (len(lines[i]) - len(lines[i].lstrip())) <= _header_indent),
            len(lines),
        )
        stream = "\n".join(lines[ends[0]: stream_end])
        assert "if _kind == 1:" in stream, (
            "the `DirectEdgeRepoint` branch is gone from the seq-ordered "
            "direct-edge stream — the two legs are back to ONE, or the branch "
            "that replays the transfer no longer exists. This leg's premise is "
            "that there are TWO replay folds; re-derive §1.2 against the new "
            "shape before relaxing anything")
        assert "_replay_created_edge(" in stream, (
            "the stream no longer CALLS `_replay_created_edge` — the created "
            "fold is defined above and never runs, so a `DirectEdgeCreated` "
            "record is not replayed at all and the door §1.1 calls dominant is "
            "structurally absent (the failure #8499 closed). The helper's `def` "
            "is OUTSIDE this window, so this can only be satisfied by a call "
            "inside the stream")

        assert "`ownedBy`/`hasPart`/" in window, (
            "the note naming the rels a structural-lane record carries is gone from the fold — that note is "
            "the evidence that they are DECLARED predicates (scope §1.2 item 6)"
        )
        assert 'f"MERGE (a)-[:{etype}]->(b)"' in window, (
            "the fold no longer writes a PARAMETERISED rel type — if it is a literal now, a declared predicate "
            "cannot reach it and scope §1.2 item 6 has to be re-derived"
        )
        assert 'etype = ev.get("edge_type")' in window, (
            "the fold no longer reads `edge_type` — re-derive where a replay record's predicate comes from"
        )
        assert "DIRECT_EDGE_ATTR_KEYS" in window, (
            "the fold no longer restores DIRECT_EDGE_ATTR_KEYS, so a create_direct_edge record's `label` "
            "property is not replayed — the second producer's predicate key would be lost"
        )


class TestThePairHasProductionReaders:
    """⛔ The review's P1: "exactly one place" is false — there are FOUR, and one already IS the pair→writer
    resolver the prevention half must reuse rather than rebuild."""

    def test_the_fourth_reader_is_the_pair_to_writer_resolver(self):
        """`pack_hierarchy._matching_row` matches on the DECLARED pair; `_binding` resolves the writer.

        §5.5's rule is "do not add a fourth resolver". The fourth *reader* is already that resolver: it joins a
        hierarchy entry to its `relations[]` row on `(fromKind, toKind)` (plus `predicate`/`semantics`).

        ⛔ **The chain, named correctly (review finding 6).** Production reach is
        `relation_write.apply_relation_edges` (`relation_write.py::apply_relation_edges`; imported and called
        inside `sdk.py::TortoiseSDK._extract_session_v2`) → `plan_relation_edges` → `declared_hierarchy` →
        `_resolve` (`pack_hierarchy.py::_resolve`) → `_binding` (`pack_hierarchy.py::_binding`) + `_matching_row`
        (`pack_hierarchy.py::_matching_row`). The **join is in
        `_resolve`**, not in `plan_hierarchy_edges` (`pack_hierarchy.py::plan_hierarchy_edges`), which matches on the
        already-resolved `edge.from_kind`/`edge.to_kind`; and the symbol is **not** `sdk.apply_relation_edges` —
        `TortoiseSDK` has no such method, so a reader following the old sentence found an import.

        ⛔ **Every assertion below must be able to FAIL.** `callable(module_level_function)` is a tautology: it
        stayed green if the `_binding` call at `pack_hierarchy.py::_binding` or the `_matching_row` call at `pack_hierarchy.py::_matching_row`
        were deleted, while §5.5's "already IS the pair→writer resolver" became false (review finding 6, the
        same defect class as P2-4). So the two calls are pinned INSIDE `_resolve`'s own source, and the live
        path is pinned by the symbol that actually exists.
        """
        from tortoise import pack_hierarchy, relation_write
        from tortoise.sdk import TortoiseSDK

        source = inspect.getsource(pack_hierarchy._matching_row)
        assert 'rel.get("fromKind") != from_kind' in source, (
            "`_matching_row` no longer matches on the declared fromKind — re-derive §5.5's reader list"
        )
        assert 'rel.get("toKind") != to_kind' in source, "`_matching_row` no longer matches on the declared toKind"

        # ⛔ The resolver's own call sites, not `callable()` on the functions they call.
        resolver = inspect.getsource(pack_hierarchy._resolve)
        assert "_binding(pack, predicate, from_kind, to_kind)" in resolver, (
            "`_resolve` no longer calls `_binding` — the hierarchy entry is then resolved without a "
            "write-path verdict, and §5.5's 'the pair→writer resolver already exists' is false"
        )
        assert "_matching_row(" in resolver, (
            "`_resolve` no longer calls `_matching_row` — `restates_relation` would be a second, "
            "re-derived answer to the join this module exists to own"
        )

        # ⛔ The symbol the docs must name. `sdk.apply_relation_edges` does not exist; this does.
        # `assert relation_write.apply_relation_edges` was a TAUTOLOGY (a function object is always truthy,
        # and a rename reds as an `AttributeError` inside the expression rather than as an assertion) —
        # round-27 P3, in the docstring ten lines above that condemns exactly that shape. `getattr(...,
        # None)` makes the rename a real assertion failure.
        assert callable(getattr(relation_write, "apply_relation_edges", None)), (
            "`tortoise.relation_write.apply_relation_edges` is gone — re-derive §5.5's live-path claim"
        )
        assert not hasattr(TortoiseSDK, "apply_relation_edges"), (
            "`TortoiseSDK.apply_relation_edges` now exists — the docs' old symbol has become real, so the "
            "§5.5 correction (and this pin) must be re-derived rather than left claiming it is absent"
        )
        capture = inspect.getsource(TortoiseSDK._extract_session_v2)
        assert "from tortoise.relation_write import apply_relation_edges" in capture, (
            "`_extract_session_v2` no longer imports `apply_relation_edges` — the hierarchy reader is then "
            "not on the capture write path at all, and §5.5's reachability claim has to be re-derived"
        )

        registry = PackRegistry(PACKS_DIR)
        registry.load_all()
        declared = pack_hierarchy.declared_hierarchy(registry)
        rows = sorted((d.pack, d.path, d.predicate) for d in declared)
        assert len(rows) == 6, (
            "the shipped packs declare a different number of hierarchies than §5.5 measured. The rows are "
            f"{rows} — re-derive the count in the scope and in `tools/pack_relation_census.py`'s census, "
            "do not just move the number here"
        )

    def test_the_readers_exist_and_the_catalog_carries_the_pair(self, monkeypatch):
        """§5.5 readers 1 and 3, asserted as CALLS — not as `callable()` plus a source substring.

        ⛔ **Review F2: §5.5 says FOUR readers and this file pinned two of them, part of a third.**
        `callable(module_level_fn)` is a tautology, and `'"fromKind"' in source` cannot tell the
        `ontology.relations` leg from the `extraction.relationTemplates` leg (each alone satisfies it), so
        deleting EITHER `_pair(...)` call stayed green. And `domain_validators._portfolio_mark_contract` —
        the reader plan §5.2 calls the load-bearing one, the sentence §6 pin 10 is justified by — was not
        mentioned in this file at all while the `ci-surfaces.yml` entry claimed the four were pinned. Both
        are now pinned by calling them, and `test_resolve_traversal_path_…` below pins reader 2.
        """
        from tortoise import domain_validators
        from tortoise.value_extractor import _relation_endpoint_refs

        # ── Reader 3: `value_extractor._relation_endpoint_refs` ───────────────────────────────────────
        # BEHAVIOURAL: one relation + one relationTemplate in, the UNDIRECTED kind→kind adjacency out for
        # BOTH declaration sites. Reds if either `_pair(...)` line is deleted (the other leg's `fromKind`
        # literal is still in the source, which is exactly why the substring check could not fail), and reds
        # if the closure stops being undirected or stops including same-namespace partners.
        raw = {
            "ontology": {"relations": [{"fromKind": "a:x", "toKind": "b:y", "predicate": "p"}]},
            "extraction": {"relationTemplates": [{"fromKind": "a:m", "toKind": "c:n"}]},
        }
        assert _relation_endpoint_refs(raw) == {
            "a:x": ["b:y"], "b:y": ["a:x"], "a:m": ["c:n"], "c:n": ["a:m"],
        }, (
            "`_relation_endpoint_refs` no longer collects from BOTH declaration sites — §5.5 reader 3, whose "
            "output decides which kinds compact mode offers together"
        )

        # ── Reader 1: `domain_validators._portfolio_mark_contract` ────────────────────────────────────
        # §5.2 makes `portfolio:marks` the load-bearing case BECAUSE this reader reads it. The
        # manifest-edit-FOLLOWS behaviour is
        # `tests/test_investment_portfolio_manager_pack.py::test_the_mark_contract_follows_a_manifest_edit`;
        # what this file needs is the claim its own comment makes — that the reader is still there and still
        # answers from the declaration rather than from the constants it falls back to.
        # ⚠️ No `callable(...)` guard here: it is the weaker twin of the assertion below, and this file's own
        # rule (stated in `test_the_fourth_reader_is_the_pair_to_writer_resolver`) is that a weaker assertion
        # beside a behavioural one is the F3 tautology class. If the symbol vanished, the call below raises.
        mark_row = next(
            r for r in _declared_relations()
            if r["_ns"] == "portfolio" and r.get("predicate") == "marks"
        )
        assert domain_validators._portfolio_mark_contract() == (
            mark_row["fromKind"], mark_row["toKind"], mark_row["predicate"],
        ), (
            "`_portfolio_mark_contract` no longer answers with the portfolio pack's own `marks` declaration "
            "(`portfolio:valuationMark → venture:investment`) — §5.2's load-bearing case and §6 pin 10 rest "
            "on this reader reading the manifest"
        )
        # ⛔ **The derivation, not the fallback — and deliberately no `"_pack_relations()" in source`
        # check beside it.** A source-text version of this was tried first and mutation 4a (an early
        # `return MARK_KIND, POSITION_KIND, MARK_RELATION` placed BEFORE the loop) stayed GREEN under it,
        # because the loop's text is still present and unreachable. A weaker assertion beside a
        # behavioural one — whose message claims precedence it cannot earn — is the F3 class this round
        # removed elsewhere in this file, so it is not kept "for completeness". Swapping the pack's `marks`
        # row must MOVE the answer (same mechanism
        # `test_investment_portfolio_manager_pack.py::test_the_mark_contract_follows_a_manifest_edit` pins in
        # its own suite; here it is what makes §5.5's "reuse it" claim — and §6 pin 10 — non-vacuous).
        monkeypatch.setattr(
            domain_validators,
            "_pack_relations",
            lambda: [{"predicate": "marksPosition", "fromKind": "portfolio:valuationMark",
                      "toKind": "venture:position"}],
        )
        assert domain_validators._portfolio_mark_contract() == (
            "portfolio:valuationMark", "venture:position", "marksPosition",
        ), (
            "`_portfolio_mark_contract` no longer FOLLOWS the declaration — it is answering from the "
            "module constants, so a manifest edit to `marks` desynchronises the rule silently and §5.5's "
            "'reuse the reader that already exists' becomes a re-derivation with nothing red"
        )

        registry = PackRegistry(PACKS_DIR)
        registry.load_all()
        rows = registry.list_relations()
        assert any(r.get("fromKind") and r.get("toKind") for r in rows), (
            "`list_relations` must expose the pair — `_resolve_traversal_path` and `_relation_endpoint_refs` "
            "read it from here, so a scope that calls the pair map net-new is re-implementing this"
        )

    def test_resolve_traversal_path_is_a_kind_pair_to_predicate_resolver(self):
        """It IS `allowed_relations(from_kind, to_kind)` in production (scope §5.5 reader 2) — CALLED.

        ⛔ **Review F2: the existence checks this replaces stayed green over `return None` inserted as the
        first statement of the body**, while §5.5's "it IS `allowed_relations(...)` in production" became
        false. So the resolver is exercised on a REAL declared pair and its answer is held to the catalog:
        the comment must be a declared `(fromKind, toKind, predicate)` row, and its bare kind suffixes must
        be the ones the path names.
        """
        from tortoise.sdk import TortoiseSDK

        method = TortoiseSDK._resolve_traversal_path
        assert method.__doc__ and "predicate" in method.__doc__
        source = inspect.getsource(method)
        assert "list_relations" in source
        assert "fromKind" in source

        # `__new__` rather than the constructor: the resolver touches no `self` attribute and needs no DB,
        # so this exercises the real bound method without building a graph.
        resolved = TortoiseSDK.__new__(TortoiseSDK)._resolve_traversal_path("Product→Feature")
        assert resolved, (
            "`_resolve_traversal_path('Product→Feature')` resolved nothing — §5.5's reader 2 is then not a "
            "kind-pair→predicate resolver at all, and D5 would have to be implemented twice"
        )
        assert set(resolved) >= {"predicate", "fromKind", "toKind"}, resolved

        registry = PackRegistry(PACKS_DIR)
        registry.load_all()
        declared = {
            (r.get("fromKind"), r.get("toKind"), r.get("predicate"))
            for r in registry.list_relations()
        }
        assert (resolved["fromKind"], resolved["toKind"], resolved["predicate"]) in declared, (
            f"the resolver returned {resolved!r}, which is NOT a declared relation — it must answer from the "
            "catalog (§5.5 reader 2), not from a re-derived pair"
        )
        assert resolved["fromKind"].split(":")[-1].lower() == "product", resolved
        assert resolved["toKind"].split(":")[-1].lower() == "feature", resolved


class TestTheDocsAreDiscoverableAndResolve:
    """⛔ The review's P2s: both docs registered, and every cited path resolves."""

    def test_both_docs_are_registered_in_the_index(self):
        index = INDEX_DOC.read_text()
        for doc in (SCOPE_DOC, BRIEF_DOC):
            rel = doc.relative_to(REPO_ROOT).as_posix()
            assert f"`{rel}`" in index, (
                f"{rel} is not registered in docs/00_index.md — that index is the repo's ledger and how the "
                "next lane finds the doc"
            )

    @pytest.mark.parametrize("doc", [SCOPE_DOC, BRIEF_DOC], ids=["scope", "brief"])
    def test_every_cited_markdown_path_resolves(self, doc):
        """A cited `.md` must resolve from the citing doc, or be an UNAMBIGUOUS repo-wide basename.

        More than one file under `docs/` is named `04-plan.md`, so citing it bare from `docs/research/` is a
        reference that does not resolve — the exact defect the review found. The count is derived in the
        assertion message rather than written here, because a hard number in this docstring is the same
        rot this file's own header records (`31` → `33`, `three readers` → `four`).
        """
        basenames = Counter(p.name for p in (REPO_ROOT / "docs").rglob("*.md"))
        cited = set(re.findall(r"`([A-Za-z0-9_./-]+\.md)`", doc.read_text()))
        assert cited, "the doc cites no markdown path at all — the scanner is broken, not the doc"
        for token in sorted(cited):
            if "/" in token:
                target = (REPO_ROOT / token) if token.startswith("docs/") else (doc.parent / token)
                assert target.exists(), f"{doc.name} cites `{token}`, which does not resolve"
            else:
                assert basenames[token] == 1, (
                    f"{doc.name} cites `{token}` bare, but {basenames[token]} files under docs/ carry that "
                    "name — cite it with a path (0 means it resolves to nothing at all)"
                )

    def test_every_cited_yaml_locator_resolves(self):
        """A manifest citation is a YAML **key path**, and it is resolved against the manifest itself.

        The brief carried two manifest citations as line ranges (`packs/dev/manifest.yaml:33-35`,
        `packs/product-strategy/manifest.yaml:21`) while its own header asserted no line number was carried,
        and the ban below could not see either one because it matched `.py` only (review F2 at `09f20512`).
        A pack edit inserted above the cited line re-stales the claim silently and green — the exact rot this
        PR removed for python citations — so both citations now name a key path, and this row walks the
        loaded manifest to that key: a moved or renamed key reds here instead of leaving a reader with a
        pointer into a different declaration.
        """
        citations = []
        for doc in (SCOPE_DOC, BRIEF_DOC):
            for rel, keypath in re.findall(
                r"`(packs/[A-Za-z0-9_./-]+\.ya?ml)::([A-Za-z0-9_.\-\[\]]+)`", doc.read_text()
            ):
                citations.append((doc, rel, keypath))
        assert citations, (
            "neither doc cites a manifest by key path (`packs/…/manifest.yaml::key.path`) — either the "
            "scanner is broken or the manifest citations were deleted rather than re-keyed"
        )
        for doc, rel, keypath in citations:
            manifest = REPO_ROOT / rel
            assert manifest.exists(), f"{doc.name} cites `{rel}`, which does not resolve"
            node = yaml.safe_load(manifest.read_text())
            walked = ""
            for part in keypath.split("."):
                walked = f"{walked}.{part}" if walked else part
                assert isinstance(node, dict) and part in node, (
                    f"{doc.name} cites `{rel}::{keypath}` but `{walked}` is not a key in that manifest — a "
                    "key path that names nothing sends the reader to a different declaration"
                )
                node = node[part]

    @pytest.mark.parametrize("doc", [SCOPE_DOC, BRIEF_DOC], ids=["scope", "brief"])
    def test_neither_doc_cites_a_line_keyed_reference(self, doc):
        """A `file:<line>` citation is not a citation — it rots on the next `main` merge.

        Measured, not assumed: this branch's own final `main` merge (`59e27baa`) shifted `sdk.py` by +44 in
        the bulk and by +56/+62 around `_resolve_traversal_path`, and `projection/__init__.py` by +128 — so a
        reader cannot even shift by a constant, and the offsets differ per file. Both docs nonetheless stated
        the numbers were *"verified at the same merged head"*. **8 of the 45 distinct citation targets** (71
        occurrences) landed in a different enclosing symbol after that merge — measured by resolving each
        cited line to its enclosing `def`/`class` before and after — and one of them sent a lane implementing
        #11656 from `create_direct_edge` to `list_batches`.

        The repo's recorded convention is the opposite of line-keyed (`docs/architecture/S2-DECISION-SEAM.md`:
        *"assertions by NAME — never by line number"*; `tortoise/hosted_api.py`: *"Cited by SYMBOL, not line
        number"*), and nothing read these two docs' numbers, so the rot was silent. Fixing one number would
        re-rot on the next merge; this ban removes the class. The count is DERIVED for the message, never
        hard-coded in the assertion — a hard number here is the same rot in a new costume.

        ⛔ The ban's first revision matched `.py` only, and the brief was green under it while carrying two
        `packs/*/manifest.yaml:<line>` citations *and* a header claiming none was carried (review F2 at
        `09f20512`). A manifest or `.md` line number rots identically, so the class is closed for every file
        type these docs cite; the replacement locator form is held by
        `test_every_cited_yaml_locator_resolves` above.
        """
        text = doc.read_text()
        offenders = re.findall(r"[A-Za-z0-9_./-]+\.(?:py|ya?ml|md|json):[0-9]+(?:-[0-9]+)?", text)
        assert not offenders, (
            f"{doc.name} carries {len(offenders)} line-keyed citation(s) "
            f"({sorted(set(offenders))}). Cite the SYMBOL instead (`path.py::symbol`; a manifest by YAML key "
            "path, `packs/*/manifest.yaml::key.path`): a line number rots on the next `main` merge and sends "
            "the reader to unrelated code."
        )
        # The ban must not be vacuous in the other direction either: the doc DOES cite python files, by symbol.
        symbols = re.findall(r"`[A-Za-z_/]+\.py::[A-Za-z_.]+", text)
        assert symbols, (
            f"{doc.name} cites no python symbol at all — the doc's mechanism is code citations, so either "
            "the scanner is broken or the citations were deleted rather than re-keyed"
        )

    def test_every_python_symbol_citation_resolves(self):
        """`path.py::symbol` beats a line number ONLY if the symbol exists — so resolve it, do not pattern-match it.

        The ban above closes `file:<line>` and names `path.py::symbol` as the replacement, but for three
        revisions it asserted only that SOME symbol-shaped token was present (`assert symbols`). A wrong or
        invented symbol therefore shipped GREEN — and did. Measured at `f54f40b0c072`, the head this row was
        added to: **nine** occurrences across this PR's three artifacts (six in the scope, two in the brief,
        one in this file), spanning **three** distinct citation classes:

          * `projection/entities.py::_EdgeHandlers._upsert_point_edges` — `_upsert_point_edges` is a method of
            `_EntityHandlers`; `edges.py`'s `_EdgeHandlers` has no such attribute.
          * `relation_write.py::plan_hierarchy_edges` — defined in `pack_hierarchy.py` and imported INSIDE
            `plan_relation_edges`, so `relation_write.plan_hierarchy_edges` does not exist.
          * `projection/__init__.py::_rebuild_all_replay` — a method of `FalkorProjection`, not a module-level
            name.

        Two were found by a reviewer opening the citation; the third was found by the first run of this row —
        which is the asymmetry this row removes. It is the same defect the errata table records for `sdk.apply_relation_edges`: a
        locator that looks like a citation, reads like a citation, and sends the reader nowhere.

        ⛔ A file that does not exist is a FAILURE, not a skip. An earlier revision folded "not a `tortoise/`
        module" and "no such file" into one `None`, so an invented module (`sdkk.py::…`) passed GREEN — the
        dead end this row exists to close, one level up. A `tests/` or `tools/` citation is checked by NAME
        against that file's own AST instead of being imported (importing a test module into a test module is a
        side effect this pin does not need), so an invented test symbol reds too.

        ⛔ Round-24: the scanner required CLOSING BACKTICKS, so the same wrong symbol written one character
        outside them was invisible to the resolver and shipped green. The scan is now backtick-agnostic
        (`_python_symbol_citations`) and the resolution is `_unresolved_python_citations`, whose reach is
        proved on a synthetic string by `test_the_citation_resolver_sees_an_UNBACKTICKED_citation`.
        """
        unresolved: list[str] = []
        for doc in (SCOPE_DOC, BRIEF_DOC):
            unresolved += _unresolved_python_citations(doc.read_text(), doc.name)
        assert not unresolved, (
            "these citations name a symbol that does not exist, so a lane implementing the issue opens the "
            "module and lands nowhere — cite the symbol that actually holds the behaviour (or the class that "
            "holds the method):\n  " + "\n  ".join(unresolved)
        )

    def test_the_citation_resolver_sees_an_UNBACKTICKED_citation(self):
        """A citation is a citation whether or not it is wrapped in backticks — the resolver must not care.

        Round-24, measured: the resolver's regex closed on a backtick, so
        `sdk.py::TortoiseSDK.this_method_does_not_exist` — the exact defect round 18 filed, spelled the way a
        hurried edit spells it — produced an EMPTY unresolved list and the row stayed green. The live
        documents write every citation inside backticks today (the widened and the backtick-only scans agree on
        both, so there is no bare one to find), so this is
        a variant no live edit exercises: a live-only pin cannot fail on it, which is the round-20 lesson this
        file is built on. Proved here end-to-end against the resolver, in both directions.
        """
        bare_bad = "a lane should read sdk.py::TortoiseSDK.this_method_does_not_exist before writing"
        quoted_bad = "a lane should read `sdk.py::TortoiseSDK.this_method_does_not_exist` before writing"

        assert _python_symbol_citations(bare_bad) == _python_symbol_citations(quoted_bad) == {
            ("sdk.py", "TortoiseSDK.this_method_does_not_exist")
        }, "the scanner still requires the backtick decoration — an unbackticked citation is invisible to it"
        assert _unresolved_python_citations(bare_bad, "synthetic") == _unresolved_python_citations(
            quoted_bad, "synthetic"
        ), "the resolver treats an unbackticked citation differently from a backticked one"
        assert _unresolved_python_citations(bare_bad, "synthetic"), (
            "the resolver accepted a symbol that does not exist — the row could not fail on the defect it "
            "exists to catch"
        )
        # The control: a citation that DOES resolve must stay clean, or the row above would pass on any input.
        assert _unresolved_python_citations(
            "see `sdk.py::TortoiseSDK._create_direct_edge`", "synthetic"
        ) == []
        # …and the citation FORM itself, quoted as prose in both docs, is excused by NAME, not by shape.
        assert _unresolved_python_citations("cite as `path.py::symbol`", "synthetic") == []

    def test_this_pin_carries_no_line_keyed_citation(self):
        """The file that SHIPS the ban must obey the SAME ban the docs do — not a weaker one.

        Round-17 P2-2, measured: this file explained its own window bound with a bare line number that was
        **127 lines stale on the commit that introduced it**, and wrong in the most misleading direction
        available — it named a location *inside* the window the bound claims to exclude, so a reader trying
        to verify the bound landed on unrelated operator-cleanup code. The class is exactly the one the ban
        above closes for the two docs; it shipped here because nothing scanned this file.

        ⛔ Round-18 P3: the first revision of THIS row matched only a backticked bare `` `:NNN` ``, while the
        docs' ban matches `path.ext:NNN` — so this file was held to a strictly weaker ban and carried two
        `packs/*/manifest.yaml:<line>` citations (quoted below as the defect record) that its own row could
        not see. Both patterns are now scanned, and the two live historical citations are listed explicitly
        rather than hiding in a blind spot: this is a DECLARED allowlist, so a NEW one reds.
        """
        #: Citations quoted as the RECORD of a defect already fixed, not live locators. A count here is a
        #: claim about prose, so it is named rather than pattern-excluded.
        historical = {
            "packs/dev/manifest.yaml:33-35",
            "packs/product-strategy/manifest.yaml:21",
        }
        source = Path(__file__).read_text()
        offenders = re.findall(r"`:\d{3,5}`", source)
        offenders += [
            c for c in re.findall(r"[A-Za-z0-9_./-]+\.(?:py|ya?ml|md|json):[0-9]+(?:-[0-9]+)?", source)
            if c not in historical
        ]
        assert not offenders, (
            f"this pin carries {len(offenders)} line-keyed citation(s) {sorted(set(offenders))}. Cite the "
            "SYMBOL, or the literal string an assertion already reads (`for _seq, _kind, _ev in "
            "direct_edge_replay`): "
            "a line number rots on the next `main` merge and lands the reader in unrelated code. If it is the "
            "record of a defect already fixed, add it to the `historical` allowlist above so the exception is "
            "declared rather than invisible."
        )
