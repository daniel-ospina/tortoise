"""`architecture` → `component` + `interface` (#15643, owner ruling on #14936).

`architecture` was not a SORTAL: it supplied no identity criterion, took 31 % of
assignments on a real document and produced 11 of the 14 misses with a stated
gold label. The ruling replaces it with two kinds that do carry one, and names
the four things that break — the `productDelivery` chain's terminal step, the
declared `requirement —addresses→ …` relation, the `kindDef`, and rows already
stored under the old label — none of which may be left dangling.

Each test below is one FUNCTIONALITY (a surface the change produces), at the
coarsest grain that can still fail, rather than one assertion per declaration:

1. what the extractor is offered to label an item with,
2. whether a stored `product-strategy:architecture` row is still readable,
3. the chain's terminal step,
4. the `requirement` relation's target,
5. `api` is NOT a peer kind for `interface`: `dev:api` stays declared under SKOS
   (`broader: [product-strategy:interface]`, superseding the dropped `typeValues` key per the
   #15643 owner decision) and declares no `kindDef`, so the offered-label list cannot carry it.
   The `broader` link itself is pinned in `tests/test_15783_skos_type_schemes.py`
   (`test_type_schemes_seeded_and_all_10_owner_rulings_applied`), not in this file.

Lane-agnostic pure logic (manifest + registry reads; no DB, no model).
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest  # noqa: E402, RUF100

from tortoise.pack_registry import PackRegistry  # noqa: E402, RUF100

REPO_PACKS_DIR = Path(__file__).resolve().parents[1] / "packs"

#: The kind the ruling removed. Kept as a constant so every assertion below reads
#: as "the old label", not as a string someone could quietly re-spell.
RETIRED_KIND = "product-strategy:architecture"
REPLACEMENTS = ("product-strategy:component", "product-strategy:interface")


@pytest.fixture(scope="module")
def registry():
    r = PackRegistry(REPO_PACKS_DIR)
    r.load_all()
    assert not r.errors, f"whole-registry compile must be clean: {r.errors}"
    return r


@pytest.fixture(scope="module")
def master():
    from tortoise.extractor_v2 import build_master_list

    return build_master_list()


class TestWhatTheExtractorIsOffered:
    """Functionality: which kinds an item can be labelled with."""

    def test_retired_kind_is_gone_and_the_two_replacements_are_offered(
            self, registry, master):
        """The MENU is what the model is asked to choose from.

        `architecture` must not be in it (it answered neither "how many of these
        are there?" nor "is this the same one?"), and both replacements must be —
        a menu that drops the old label without offering the new ones leaves the
        model nothing to say about a built solution.

        `dev:architectureDoc` is deliberately NOT asserted absent: it is a
        document GENRE on its own axis, and the ruling puts it out of scope.
        """
        offered = set(master["pack_kinds"]) | set(master["objects"])

        assert RETIRED_KIND not in offered
        assert not [k for k in offered if k.split(":")[-1] == "architecture"]
        assert set(REPLACEMENTS) <= offered

        ps = registry.get_pack("product-strategy")
        assert "architecture" not in ps.object_kinds
        # The retired spelling is not a DECLARED kind either — otherwise it would
        # ride `equivalentTo`/`bare_index` back into a resolved reference.
        declared = {f"product-strategy:{k}"
                    for k in registry._pack_kind_set(ps)}
        assert RETIRED_KIND not in declared


class TestStoredRowsStayReadable:
    """Functionality: the migration — pre-existing writes are not rewritten."""

    def test_a_stored_architecture_row_is_reached_from_the_new_kind(self, registry):
        """The #7848 precedent: `LEGACY_KIND_ALIASES` is the READ path.

        Both directions are asserted, because either one alone passes while the
        migration is half-done: reading `component` must surface a row stored as
        `product-strategy:architecture`, and reading the OLD spelling must still
        resolve (so an audit by the old label is not an empty result).
        """
        assert RETIRED_KIND in registry.read_filter_kinds("component")
        assert RETIRED_KIND in registry.read_filter_kinds(
            "product-strategy:component")
        assert "product-strategy:component" in registry.read_filter_kinds(
            RETIRED_KIND)


class TestProductDeliveryChain:
    """Functionality: the chain has a declared terminal step that exists."""

    def test_terminal_step_is_declared_and_every_step_resolves(
            self, registry, master):
        """Re-pointed, not merely deleted: a chain that ends at nothing silently
        stops enforcing its last hop.

        Resolution is asserted through the MASTER (`_chain_positions`), because
        that is what the enforcer reads — a step that is textually present in the
        manifest but not a kind has no position, so the terminal hop is
        unenforceable while the manifest looks correct.
        """
        from tortoise.extractor_v2 import CHAINS, _chain_positions

        chain = next(c for c in registry.get_pack("product-strategy").chains
                     if c["id"] == "productDelivery")
        steps = chain["steps"]
        assert steps[-1] == "component"
        assert "architecture" not in steps

        positions = _chain_positions(master)
        assert positions["component"][0] == "productDelivery"
        assert positions["component"][1] == len(steps) - 1
        assert "architecture" not in positions

        # The engine keeps its own canonical copy of this chain, and the two must
        # agree: the manifest's terminal step is compared against it rather than
        # re-read, so a change to either home alone reds here.
        assert CHAINS["productDelivery"]["path"] == steps


class TestRequirementRelation:
    """Functionality: `requirement`'s declared relation target resolves."""

    def test_the_addresses_row_points_at_a_declared_kind(self, registry):
        """A `toKind` naming no kind does not warn — it reports the declaring
        pack as a TYPO and ISOLATES it, which is why the fixture above asserts a
        clean whole-registry compile as well as this row.
        """
        ps = registry.get_pack("product-strategy")
        rows = [r for r in ps.relations
                if r.get("fromKind") == "product-strategy:requirement"
                and r.get("predicate") == "addresses"]
        assert len(rows) == 1, f"expected one requirement→? addresses row: {rows}"
        assert rows[0]["toKind"] == "product-strategy:component"

        declared = {f"{p.namespace}:{k}" for p in registry.packs.values()
                    for k in registry._pack_kind_set(p)}
        assert rows[0]["toKind"] in declared


class TestTheNewKindsAreConnectable:
    """Functionality: a component and an interface can be linked to something.

    Without these rows BOTH new kinds are island objects — a kind you can create
    and never connect, which is the dead end `architecture` already was. The
    ruling asks for the links through `#15642`'s vocabulary rather than a new one
    (process requirement (b)), so the rows use the shipped `realises` semantics
    (concrete thing → the capability it embodies) and `hasPart` (item 2's own
    words: an interface is "a part of a component", never a peer of it).

    This is graded here rather than left to the relation CENSUS, because the
    census artifact is derived: it would report a drifting generated file, which
    is a weaker signal than an assertion naming the behaviour.
    """

    def test_component_realises_the_capability_and_contains_its_interfaces(
            self, registry):
        ps = registry.get_pack("product-strategy")
        by_pair = {(r.get("fromKind"), r.get("toKind")): r for r in ps.relations}

        # The ruling's process requirement (b) names the CAPABILITY/component/
        # interface links, and `realises` is "concrete thing → the capability it
        # embodies" — so the component realises the capability, not a feature.
        # (`#15684` made `capability` its own kind on `main`; while it was only a
        # synonym of `feature` this edge could not name it.)
        realises = by_pair[("product-strategy:component",
                            "product-strategy:capability")]
        assert realises["semantics"] == "realises"
        assert "mechanism" not in realises

        part = by_pair[("product-strategy:component",
                        "product-strategy:interface")]
        assert part["semantics"] == "hasPart"
        assert part["mechanism"] == "coherence"

        # …and every kind each row names is DECLARED, so the census cannot record
        # either new kind as `dangling` (declared, and named by no relation).
        declared = {f"{p.namespace}:{k}" for p in registry.packs.values()
                    for k in registry._pack_kind_set(p)}
        for row in (realises, part):
            assert row["fromKind"] in declared
            assert row["toKind"] in declared


class TestApiIsASpecialisationNotAPeerKind:
    """Functionality: `dev:api` specialises `interface` via SKOS `broader`, never a peer kind."""

    def test_api_has_no_kinddef_so_the_s2_menu_cannot_offer_it(
            self, registry, master):
        """Both halves of the ruling, which pull in opposite directions — and
        ONLY the halves this mechanism actually delivers.

        It must exist (`dev`'s `code` near-misses it and a `dependsOn` row starts
        at it), and it must not be a second KIND for the same concept. The
        mechanism is that it declares no `kindDef`, and the S2 PACK KINDS section
        and the LLM tail menu are compiled from `kindDefs`.

        ⚠️ What this does NOT claim, because it is measured FALSE: a declared
        kind without a `kindDef` is still synthesized into the classify-later kNN
        index (`compile_kind_index_spec` carries `dev:api`, `section: objects`),
        so that leg can assign `api` while the write gate refuses the label. That
        is a residual, tracked as #15715 and stated in the changelog — it is not
        asserted here, because a test that pins a defect's output reds the day the
        defect is fixed.
        """
        dev = registry.get_pack("dev")
        assert "api" in dev.object_kinds
        assert "api" not in dev.kind_defs
        assert "interface" in registry.get_pack("product-strategy").object_kinds
        assert "dev:api" not in master["pack_kinds"]
        assert "dev:api" not in master["points"]

