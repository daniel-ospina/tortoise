"""#2714 — vocab gating by graph (layer 1 APPROVAL): the mechanical tests.

**Class B** per the lane's test doctrine: the decision is already made and
stated as testable indicators, so the tests are written FIRST and assert the
CONTRACT the indicators name — not the code that happens to implement it.

The doctrine requires every mechanical test to answer two questions. They are
answered inline per test as ``FAIL-ON`` and ``REACHABLE``. Read them as: *what
value makes this fail, and does the fixture actually contain a row where that
value is reachable?* An assert on a fixture with no row of the kind under test
is true for every wrong implementation.

Indicators under test (from #2714):
  1. with N packs installed, the extractor prompt and the Layer-1 write gate
     expose exactly that graph's namespaced kinds (+ core + the back-compat
     union of kinds already present in the graph);
  2. a namespaced kind from a NON-installed pack is rejected at write — unless
     the graph's own data already uses it;
  3. existing graphs/tests are unaffected — the union fallback applies where
     activation records are ABSENT (this is the one that bites: a graph with
     no ``:PackInstall`` records must behave exactly as it does today).

The two layers (owner, 2026-09-09) are deliberately not conflated here: this
file tests **APPROVAL** (which packs a graph allows). It tests no
CLASSIFICATION behaviour and adds no LLM hop — content-domain auto-detection
is explicitly NOT wanted (research: no agent-memory/KG product does it).
"""
from __future__ import annotations

import os
import uuid
from pathlib import Path

os.environ.setdefault("TORTOISE_SECRET_PEPPER", "test-static-pepper")
os.environ.setdefault("RATE_LIMIT_DISABLED", "1")

import pytest  # noqa: I001

from tortoise.commit_schema import (
    CORE_POINT_KINDS,
    EVENT_KINDS,
    compile_vocab,
    validate_payload_dict,
)
from tortoise.pack_registry import registered_source_types
from tortoise.extractor_v2 import (
    CORE_OBJECT_KEYS,
    _build_master_from_brief,
    build_master_list,
    master_kind_forms,
)
from tortoise.pack_state import (
    _ATTRIBUTABLE_BARE_KIND_KEYS,
    _KIND_PROP_KEYS,
    approved_kind_alternatives,
    bare_event_kind_owners,
    graph_installed_namespaces,
    graph_kind_namespaces,
    kind_namespace_is_approved,
    kind_named_packs,
    unapproved_kind_pack,
)
from tortoise.sdk import TortoiseSDK
from tortoise.value_extractor import compile_value_brief

# The payload factories are shared, not re-invented (the #3977 lesson: a
# second copy of a fixture drifts from the first). This is a pure import of
# module-level helpers — `tests/test_commit_schema.py` writes no env at import.
from tests.test_commit_schema import _finalize, _point, _raw_payload

DEV = "dev"
MARKETING = "marketing"

#: A real point kind per pack, so the asserts are about NAMESPACES and not about
#: a declare-vs-kindDef distinction.
DEV_POINT = "dev:technicalDebt"
MARKETING_POINT = "marketing:contentPerformance"
MARKETING_OBJECT = "marketing:campaign"

#: The #1935 tenant fixture shape (declared objectKind, no kindDef) — the
#: tenant overlay leg of the gate.
TENANT_MANIFEST = """namespace: orphan-ops
name: Orphan Operations
version: 0.1.0
tier: free
ontology:
  extends: core
  objectKinds:
  - contract
  memory_granularity: 'Durable: contract terms.'
"""


#: #5165: a SIXTH CATALOG pack whose namespace is deliberately OUTSIDE the
#: legacy hardcoded starter tuple (``PACK_NS`` in the pre-fix engine). The
#: catalog case is the one the tenant path could never reproduce: a catalog
#: pack has no ``:PackManifest`` node, so it got no ``tenant_prefixes`` entry
#: either — its kinds rode the gated brief and were dropped from the master.
VENTURE_MANIFEST = """namespace: venture
name: Venture
version: 0.1.0
tier: free
ontology:
  extends: core
  objectKinds:
  - tranche
  pointKinds:
  - thesis
  kindDefs:
    tranche:
      description: A financing tranche in a round
    thesis:
      description: An investment thesis
  memory_granularity: 'Durable: tranche terms.'
"""

VENTURE_TRANCHE = "venture:tranche"
VENTURE_THESIS = "venture:thesis"


def _brief_namespaces(brief: dict) -> set[str]:
    """The pack namespaces a compiled brief exposes (core excluded)."""
    return {k.split(":", 1)[0] for k in brief
            if ":" in k and not k.startswith("core:")}


def _master_namespaces(master: dict) -> set[str]:
    """The pack namespaces a master list exposes as pack_kinds."""
    return {k.split(":", 1)[0] for k in master.get("pack_kinds", {})}


def _dev_manifest_ontology() -> dict:
    """The dev pack's ``ontology:`` block — the ORACLE for kind-level checks.

    Read from the manifest (the compile INPUT), never from either compile
    output: an oracle that agrees with the implementation by construction
    cannot catch the implementation drifting from the decision.
    """
    import yaml

    from tortoise.pack_registry import default_packs_dir, normalize_concepts_ontology
    data = yaml.safe_load(
        (Path(default_packs_dir()) / DEV / "manifest.yaml").read_text())
    return normalize_concepts_ontology(data["ontology"], DEV)


@pytest.fixture
def venture_catalog(tmp_path, monkeypatch):
    """A hermetic default packs dir holding ONLY the venture pack (#5165).

    The default-packs-dir resolution is monkeypatched at its ONE primitive
    (``pack_registry.default_packs_dir`` — resolved by ``compile_value_brief``
    at call time), so the catalog's namespace set is exactly ``{venture}``:
    a namespace the pre-fix engine's hardcoded tuple does not contain. The
    #1350 process-global master memo is reset for the test and restored by
    monkeypatch.
    """
    from tortoise import extractor_v2

    packs_dir = tmp_path / "packs"
    (packs_dir / "venture").mkdir(parents=True)
    (packs_dir / "venture" / "manifest.yaml").write_text(VENTURE_MANIFEST)
    monkeypatch.setattr("tortoise.pack_registry.default_packs_dir",
                        lambda *a, **k: packs_dir)
    monkeypatch.setattr(extractor_v2, "_MASTER_LIST_CACHE", None)
    return packs_dir


def _seed_install(sdk, namespace: str, *, status: str = "active",
                  source: str = "starter") -> None:
    """Write ONE ``:PackInstall`` activation record directly (pack_state's own
    write path is `ensure_tenant_packs`, which activates the whole starter
    set — this test needs exactly one namespace, and the removal status)."""
    sdk._get_proj().g.query(
        "MERGE (p:PackInstall {namespace: $ns}) "
        "SET p.version = '0.0.0', p.status = $st, p.source = $src",
        params={"ns": namespace, "st": status, "src": source},
    )


def _read_install_namespaces(sdk) -> list[str]:
    rows = sdk._get_proj().g.query(
        "MATCH (p:PackInstall) RETURN p.namespace ORDER BY p.namespace",
    ).result_set
    return [r[0] for r in rows]


@pytest.fixture
def sdk(tmp_path):
    """A dedicated embedded graph per test (its own namespace ⇒ its own graph).

    Never a shared graph name: this file is about per-graph state, so a shared
    graph would make the isolation assertions unfalsifiable. (No literal
    guard is in play either way: the value is ``test_``-prefixed, which the
    namespace guard skips, and this fixture makes no ``select_graph`` call,
    which is all the select_graph guard looks at.)"""
    return TortoiseSDK(db_path=str(tmp_path / "l7-vocab-gating.db"),
                       namespace=f"test_l7_vocab_{uuid.uuid4().hex[:8]}")


# ══════════════════════════════════════════════════════════════════════════
# A. compile_value_brief — the PROMPT-side seam (pure; no graph)
# ══════════════════════════════════════════════════════════════════════════

class TestCompileValueBriefGating:

    def test_ungated_brief_is_still_the_catalog_union(self):
        """The default path is untouched (indicator 3, at the seam).

        FAIL-ON: the gate leaks into the default path — e.g. `None` starts
        meaning "no packs" — which would narrow the brief to core.
        REACHABLE: the real ``packs/`` catalog holds 7 namespaced packs, so
        ``_pack_namespaces`` is non-trivial and a narrowing is visible.
        """
        brief = compile_value_brief()
        # #14936: `agent-ops` contributes no kindDef (`rule` is CORE now and its
        # other kinds never had one), and a brief key is minted per kindDef — so
        # the pack no longer appears here even though it IS installed. That is the
        # consequence of the promotion, not a gating bug: its remaining prompt
        # surface is `memory_granularity` (a RESERVED non-kind section) and its
        # chain, and `agent-ops:ruleRevised` still reaches the classifier index.
        assert _brief_namespaces(brief) == {
            DEV, MARKETING, "product-strategy", "pm", "venture",
            "portfolio", "finance", "gtm",
        }, "the default brief must still compile the whole catalog"

    def test_explicit_none_is_byte_identical_to_the_default(self):
        """``installed_namespaces=None`` means NO GATE, not an empty gate.

        FAIL-ON: ``None`` starts behaving like the empty set (narrowing every
        existing caller to core), or a default-argument change (e.g. ``[]``
        instead of ``None``) silently gates them.
        REACHABLE: three real compiles — the ungated brief carries the real
        catalog's 7 namespaces, and the empty-gate brief is genuinely
        narrower, so the equality is distinguished from a trivial one. The
        KEY ORDER is asserted too: the brief's order is prompt-visible
        downstream (extractor_v2's pack_kinds keeps the brief's insertion
        order).
        """
        default = compile_value_brief()
        explicit = compile_value_brief(installed_namespaces=None)
        assert list(explicit) == list(default)
        assert explicit == default
        # The contrast that gives the equality its value: an EMPTY gate is a
        # different thing from None. Without this, the assertion above is a
        # tautology (None IS the default argument).
        empty_gate = compile_value_brief(installed_namespaces=frozenset())
        assert _brief_namespaces(default) == {
            DEV, MARKETING, "product-strategy", "pm", "venture", "portfolio",
            "finance", "gtm",
        }, ("fixture: the ungated brief must be non-trivially populated "
            "(#14936: `agent-ops` mints no brief key — see the sibling test)")
        assert _brief_namespaces(empty_gate) == set(), \
            "an EMPTY gate must narrow to core — otherwise None gates nothing"
        assert set(empty_gate) < set(default)

    def test_gate_narrows_the_brief_to_the_installed_namespace(self):
        """Indicator 1 at the seam: N installed ⇒ exactly those namespaces.

        FAIL-ON: the filter is a no-op, so the marketing namespace survives a
        dev-only gate.
        REACHABLE: ``marketing:campaign`` exists in the real marketing pack's
        kindDefs, so its absence under the gate is a real observation (not an
        assert over an empty fixture).
        """
        gated = compile_value_brief(installed_namespaces={DEV})
        assert _brief_namespaces(gated) == {DEV}
        assert DEV_POINT in gated
        assert MARKETING_OBJECT not in gated

    def test_gate_never_touches_the_core_vocabulary(self):
        """Core is never gated — a graph always has its core kinds.

        FAIL-ON: the gate is applied to the core dict too, so a dev-only graph
        loses ``core:Project`` etc. (and every write of a core kind 422s).
        REACHABLE: the core dict is a real, non-empty fixture (17 keys).
        """
        ungated = compile_value_brief()
        gated = compile_value_brief(installed_namespaces={DEV})
        core_keys = {k for k in ungated if k.startswith("core:")}
        assert core_keys and core_keys <= set(gated)

    def test_gate_also_applies_to_the_tenant_manifest_overlay(self):
        """The #2031 overlay is gated by the SAME namespace filter.

        FAIL-ON: the tenant overlay bypasses the gate, so a stored-but-not-
        installed tenant pack leaks kinds into the prompt. (Before the fix the
        overlay loop had no gate at all.)
        REACHABLE: the overlay fixture declares ``orphan-ops:contract`` AND a
        ``memory_granularity``, so with ``orphan-ops`` NOT in the gate both
        legs are genuinely absent, and with it IN the gate both are
        genuinely present — the positive control proves the assert can
        distinguish the two implementations. (The granularity leg was
        previously untested under a gate; the fixture is what made it so.)
        """
        manifests = {"orphan-ops": TENANT_MANIFEST}
        gated_out = compile_value_brief(
            tenant_manifests=manifests, installed_namespaces={DEV})
        assert not any(k.startswith("orphan-ops:") for k in gated_out)
        assert "orphan-ops" not in gated_out["memory_granularity"], \
            "the overlay's memory_granularity must be gated with its kinds"
        installed = compile_value_brief(
            tenant_manifests=manifests,
            installed_namespaces={DEV, "orphan-ops"})
        assert "orphan-ops:contract" in installed
        assert installed["memory_granularity"]["orphan-ops"]

    def test_granularity_follows_the_gate(self):
        """memory_granularity is compiled per namespace and must be gated too.

        FAIL-ON: granularity compiled from `ns_files` unchecked, so a
        dev-only graph still renders the marketing granularity into S1.
        REACHABLE: every real pack in the catalog declares
        memory_granularity, so a gated-out namespace's absence is observable.
        """
        gated = compile_value_brief(installed_namespaces={DEV})
        assert set(gated["memory_granularity"]) == {DEV}
        assert set(compile_value_brief()["memory_granularity"]) >= {
            DEV, MARKETING}


# ══════════════════════════════════════════════════════════════════════════
# B. compile_vocab — the WRITE-gate seam (pure; no graph)
# ══════════════════════════════════════════════════════════════════════════

class TestCompileVocabGating:

    def test_ungated_vocab_is_still_the_catalog_union(self):
        """Indicator 3 at the write gate.

        FAIL-ON: the default vocab stops carrying pack kinds.
        REACHABLE: `marketing:contentPerformance` is a real declared pointKind.
        """
        assert MARKETING_POINT in compile_vocab().point_kinds

    def test_gate_rejects_a_non_installed_namespaced_kind(self):
        """Indicator 2 at the seam.

        FAIL-ON: the point-kinds leg is not filtered.
        REACHABLE: the marketing pack really declares contentPerformance; the
        dev vocabulary really does not.
        """
        vocab = compile_vocab(installed_namespaces={DEV})
        assert DEV_POINT in vocab.point_kinds
        assert MARKETING_POINT not in vocab.point_kinds

    def test_gate_keeps_every_core_leg_intact(self):
        """Core point/source/event legs are never gated.

        FAIL-ON: gating a core leg (e.g. the event set) 422s core writes.
        REACHABLE: all three core sets are non-empty in the real build.

        ⚠️ The core set is the CANONICAL one, not "every kind without a
        colon": a pack kind also has a bare (un-namespaced) form — the
        registry's canonical `ns:kind` plus the bare `kind` — so the
        `':' not in k` heuristic misclassifies `rationale` / `useCase` as
        core and reports a phantom loss. (This test caught exactly that on
        its first run; the fix is the canonical set, not a looser assert.)
        """
        core_by_leg = {
            "point_kinds": CORE_POINT_KINDS,
            "source_kinds": registered_source_types(),
            "event_kinds": EVENT_KINDS,
        }
        gated = compile_vocab(installed_namespaces={DEV})
        for leg, core in core_by_leg.items():
            assert core, f"fixture: {leg} has no canonical core member"
            assert core <= getattr(gated, leg), f"{leg} lost core vocabulary"


# ══════════════════════════════════════════════════════════════════════════
# C. The Layer-1 gate itself — a real payload, a graph-scoped vocab
# ══════════════════════════════════════════════════════════════════════════

class TestLayer1WriteGate:

    @staticmethod
    def _check(point_kind: str, vocab):
        raw = _raw_payload(points=[_point(0, pointKind=point_kind)])
        return validate_payload_dict(_finalize(raw), vocab=vocab)

    def test_non_installed_kind_is_rejected_at_write(self):
        """Indicator 2, end-to-end through Layer-1 (the actual 422).

        FAIL-ON: the write gate accepts a kind whose namespace the graph does
        not install — the exact "a marketing-only graph mints dev kinds"
        defect the issue exists to kill (here inverted: a dev-only graph
        minting marketing kinds).
        REACHABLE: the payload's point really carries
        ``marketing:contentPerformance``, and that string is really absent from
        the dev-scoped vocab — so the rejection is caused by the gate, not by
        an unrelated shape error (the positive control below proves it).
        """
        vocab = compile_vocab(installed_namespaces={DEV})
        result, _payload = self._check(MARKETING_POINT, vocab)
        assert not result.ok, "a non-installed kind must not pass Layer-1"
        assert "points[0].pointKind" in result.errors
        assert result.code == "calibration_mismatch"

    def test_installed_kind_is_accepted_at_write(self):
        """The positive control for the test above.

        Without this, a rejection could come from anything. FAIL-ON: the gate
        is too wide (rejects an installed kind), or the payload is invalid for
        an unrelated reason. REACHABLE: `dev:technicalDebt` is a real declared
        dev pointKind and the payload is the shared valid fixture.
        """
        vocab = compile_vocab(installed_namespaces={DEV})
        result, _payload = self._check(DEV_POINT, vocab)
        assert result.ok, f"the installed kind must pass: {result.errors}"

    def test_ungated_vocab_accepts_the_same_kind(self):
        """Indicator 3, mirrored at the write gate: no records ⇒ no narrowing.

        FAIL-ON: the baseline union stops accepting a catalog kind.
        REACHABLE: identical payload to the rejection test — only the vocab
        differs, so the two tests differ by exactly the gate.
        """
        result, _payload = self._check(MARKETING_POINT, compile_vocab())
        assert result.ok, f"the union vocab must accept it: {result.errors}"


# ══════════════════════════════════════════════════════════════════════════
# D. The graph-side resolver + the PROMPT it feeds (needs a graph)
# ══════════════════════════════════════════════════════════════════════════

# ══════════════════════════════════════════════════════════════════════════
# D2. pack_kinds is DERIVED from the brief — there is no second allowlist
#     (#5165; the pre-fix engine prefix-matched a hardcoded PACK_NS tuple)
# ══════════════════════════════════════════════════════════════════════════

class TestPackKindDerivationFromBrief:
    """#5165 — after #2714 the brief is the authority; a namespace filter in
    the master builder can only ever DROP a pack the graph installed.

    The defect: ``_build_master_from_brief`` kept a brief key only if it
    started with ``PACK_NS + tenant_prefixes``. A CATALOG pack outside
    ``PACK_NS`` has no ``:PackManifest`` node, hence no tenant prefix either,
    so its kinds were present in the gated brief and silently absent from
    ``pack_kinds`` — never offered by the prompt, never writable by the
    minted-kind gate (``master_kind_forms``).
    """

    def test_installed_catalog_pack_outside_the_legacy_tuple_reaches_pack_kinds(
            self, sdk, venture_catalog):
        """The issue's exact scenario: a catalog pack INSTALLED on a graph
        whose namespace is not in the legacy tuple.

        FAIL-ON: the master re-applies a namespace allowlist — the graph's
        approval set is ``{venture}``, so the gated brief carries the venture
        kinds and a second filter drops them (pre-fix this assertion is
        reached with an EMPTY ``pack_kinds``).
        REACHABLE: the hermetic catalog genuinely declares
        ``venture:tranche``/``venture:thesis`` (asserted on the gated brief
        itself, the compile INPUT), and the seeded ``:PackInstall`` record is
        the graph's whole approval set — so both the brief and the installed
        set really name venture.
        """
        _seed_install(sdk, "venture")
        gated_brief = compile_value_brief(
            installed_namespaces=frozenset({"venture"}))
        assert VENTURE_TRANCHE in gated_brief and VENTURE_THESIS in gated_brief, \
            "fixture: the gated brief must carry the venture kinds"
        master = build_master_list(sdk=sdk)
        assert VENTURE_TRANCHE in master["pack_kinds"]
        assert VENTURE_THESIS in master["pack_kinds"]
        assert not any(k.startswith("core:") for k in master["pack_kinds"]), \
            "core kinds belong to the objects section, never pack_kinds"
        # The consequence named in the issue: a dropped pack_kind is also
        # unwritable — master_kind_forms is S5's minted-kind gate, and it
        # reads this exact section.
        assert VENTURE_TRANCHE in master_kind_forms(master), \
            "the minted-kind gate must accept an installed catalog pack's kind"

    def test_default_path_pack_kinds_are_every_non_core_brief_key(
            self, venture_catalog):
        """The default (ungated) path too: the catalog union IS the brief's
        own key set, so a new catalog pack needs no engine edit.

        FAIL-ON: the default path still filters by a static namespace tuple
        (pre-fix: ``pack_kinds`` is empty under this fixture).
        REACHABLE: the hermetic catalog holds a namespace outside the legacy
        tuple, so the brief and a filtered pack_kinds genuinely differ —
        order included (the brief's insertion order is prompt-visible).
        """
        master = build_master_list()
        brief = compile_value_brief()
        # #4894: the brief's RESERVED non-kind sections are excluded by the
        # brief's OWN set, not by a literal here — the derivation under test
        # reads that set, so a literal would let the two drift (and did: the
        # new ``pack_hints`` section arrived with the reservation).
        from tortoise.value_extractor import RESERVED_BRIEF_KEYS
        expected = [k for k in brief
                    if k not in RESERVED_BRIEF_KEYS and not k.startswith("core:")]
        assert expected, "fixture: the hermetic brief must have pack kinds"
        assert list(master["pack_kinds"]) == expected, \
            "pack_kinds must be exactly the brief's non-core keys, in order"
        assert VENTURE_TRANCHE in master["pack_kinds"]

    def test_every_catalog_pack_reaches_the_master_list(self, venture_catalog):
        """The general guard: NO shipped catalog pack's namespace may be
        absent from `pack_kinds` — the exact property the hardcoded tuple
        violated.

        FAIL-ON: the master re-applies a namespace allowlist. The oracle is
        the registry's own `packs` (the compile INPUT), never the master —
        under this hermetic catalog the pre-fix code reds with
        `missing == ['venture']`.
        REACHABLE: the registry genuinely holds the venture namespace and its
        manifest genuinely declares kinds, so `missing` is a real comparison
        and not an empty-vs-empty tautology.
        """
        from tortoise.pack_registry import PackRegistry, default_packs_dir

        reg = PackRegistry(default_packs_dir())
        reg.load_all()
        assert "venture" in reg.packs, "fixture: the catalog must load venture"
        kinds = build_master_list()["pack_kinds"]
        missing = [ns for ns in reg.packs
                   if not any(k.startswith(f"{ns}:") for k in kinds)]
        assert not missing, f"shipped catalog packs absent from pack_kinds: {missing}"

    def test_core_namespaced_brief_key_lands_in_objects_never_pack_kinds(self):
        """A non-canonical `core:*` key must not enter `pack_kinds`.

        FAIL-ON: the derivation classifies by `CORE_OBJECT_KEYS` membership
        alone, so the stray key rides `pack_kinds` — and `render_s2_prompt`
        derives the core-only prompt's pack-namespace list from exactly that
        section, telling the model `core:` is a PACK namespace whose content
        must be `unclassified`.
        REACHABLE: `compile_value_brief` tolerates a non-canonical `core:*`
        key by design (it filters only collisions with the canonical 16 — the
        legacy/bypass `core` `:PackManifest` it defends against), so a brief
        can genuinely carry one.
        """
        brief = {
            "core:Project": {"description": "A project"},
            "core:FinancialReport": {"description": "a bypass core kind"},
            VENTURE_TRANCHE: {"description": "A financing tranche"},
            "memory_granularity": {},
        }
        master = _build_master_from_brief(brief)
        assert "core:FinancialReport" not in master["pack_kinds"]
        assert master["objects"].get("core:FinancialReport") == \
            "a bypass core kind", "the stray core kind must stay offered"
        assert VENTURE_TRANCHE in master["pack_kinds"]

    def test_brief_core_keys_are_exactly_the_canonical_object_kinds(self):
        """The derivation rests on `CORE_OBJECT_KEYS` being the brief's whole
        core key set; nothing else pins that equality.

        FAIL-ON: `compile_value_brief`'s core dict gains or renames a key
        while `CORE_OBJECT_KEYS` stays put. The consequence is NOT
        mis-sectioning — a `core:`-prefixed key is routed into `objects`
        either way — it is that the `objects` seed and the brief disagree:
        a canonical kind the brief no longer carries renders with an empty
        description, and a kind the brief adds loses its seeded position.
        No other test pins this equality.
        REACHABLE: the real brief carries 16 core keys, and the comparison is
        a SET equality, so an addition and a removal each red it.
        """
        core_keys = {k for k in compile_value_brief() if k.startswith("core:")}
        # #16871: core:risk is an additional core:objectTypes concept (like
        # core:budget) — it belongs to the brief's core vocabulary even though it
        # is not one of §5's canonical CORE_OBJECT_KEYS.
        assert core_keys == set(CORE_OBJECT_KEYS) | {"core:risk", "core:budget"}, \
            "the brief's core keys and the canonical object kinds drifted"


class TestGraphInstalledNamespaces:

    def test_absent_records_returns_none_and_leaves_the_prompt_untouched(self, sdk):
        """⭐ Indicator 3 — the one that bites.

        A graph with NO activation records must keep working EXACTLY as today.
        Every pre-#318 graph, every self-hosted graph, and every graph restored
        without pack state is in this class; gating them to core-only would
        break them while the new tests still passed.

        FAIL-ON: the resolver returns ``frozenset()`` (or an empty set) for an
        empty graph instead of ``None`` — the master then loses every pack kind.
        REACHABLE: this fixture has genuinely zero ``:PackInstall`` rows
        (asserted, not assumed), and the ungated brief really has 6 namespaces
        to lose — so "untouched" is measurable, not vacuous.
        """
        assert _read_install_namespaces(sdk) == [], \
            "fixture precondition: this graph must have NO :PackInstall rows"
        assert graph_installed_namespaces(sdk) is None
        master = build_master_list(sdk=sdk)
        assert _master_namespaces(master) == _brief_namespaces(
            compile_value_brief())
        assert MARKETING_OBJECT in master["pack_kinds"]

    def test_installed_records_gate_the_extractor_prompt(self, sdk):
        """Indicator 1: N packs installed ⇒ exactly those pack kinds offered.

        FAIL-ON: the resolver reads the records but the prompt ignores them
        (`build_master_list` still renders the catalog union) — the marketing
        namespace survives a dev-only graph.
        REACHABLE: the seeded record really is the only activation, and the
        marketing keys really are in the catalog brief being filtered.
        """
        _seed_install(sdk, DEV)
        assert graph_installed_namespaces(sdk) == frozenset({DEV})
        master = build_master_list(sdk=sdk)
        assert _master_namespaces(master) == {DEV}
        assert DEV_POINT in master["pack_kinds"]
        assert MARKETING_OBJECT not in master["pack_kinds"]

    def test_prompt_set_and_write_gate_set_agree(self, sdk):
        """The two seams read ONE resolver — a KIND-level mismatch is a bug.

        The 422 hazard is directional: a kind the PROMPT offers and the write
        gate then REJECTS is an extraction the graph cannot store. A
        namespace-prefix comparison cannot see it (mutation-verified: dropping
        ``dev:technicalDebt`` from the gate's point leg left a prefix-only
        version of this test green), so the POINT leg — the one whose value
        the payload's ``pointKind`` is checked against — is pinned BY KIND.

        FAIL-ON: any ``pointKinds`` entry the pack manifest declares is
        missing from the prompt, or from the write gate's point leg.
        REACHABLE: the dev manifest declares ONE point kind
        (``technicalDebt``), which the ungated compile really carries — so
        both sides have a row, and dropping ``dev:technicalDebt`` from the
        gate reds this test.

        Residual (stated, not implied): the object/document legs are NOT
        compared. They are validated by the deterministic enforcer, which is
        still ungated (#5163), so there is no write gate to agree WITH yet —
        newly relevant, since #15683 moved ``dev:risk`` off the point axis and
        into that uncompared object leg, where this test cannot see it.
        """
        _seed_install(sdk, DEV)
        declared_points = {f"{DEV}:{k}"
                           for k in _dev_manifest_ontology()["pointKinds"]}
        assert declared_points, "fixture: the dev manifest declares pointKinds"
        installed = graph_installed_namespaces(sdk)
        master = build_master_list(sdk=sdk)
        vocab = compile_vocab(installed_namespaces=installed)
        offered = set(master["pack_kinds"])
        assert declared_points <= offered, (
            "the prompt omits a kind its own installed pack declares")
        rejected = declared_points - set(vocab.point_kinds)
        assert not rejected, (
            "the prompt offers point kinds the write gate rejects (the "
            f"extractor would mint a 422): {sorted(rejected)}"
        )

    def test_historical_kind_namespaces_are_unioned_back(self, sdk):
        """Indicator 2's back-compat clause: data already using a namespace
        keeps it writable even when the pack is not installed.

        FAIL-ON: the union is record-only, so a graph carrying marketing data
        under a dev-only install set loses the ability to update that data.
        REACHABLE: the fixture writes a real ``objectKind='marketing:campaign'``
        node, so the scan has a row to find — this is the row the doctrine
        warns is usually missing.
        """
        _seed_install(sdk, DEV)
        sdk._get_proj().g.query(
            "MERGE (n:Object {id: 'l7-historical', "
            "objectKind: $kind})",
            params={"kind": MARKETING_OBJECT},
        )
        assert graph_kind_namespaces(sdk._get_proj().g) == frozenset({MARKETING})
        assert graph_installed_namespaces(sdk) == frozenset({DEV, MARKETING})
        # …and the union actually reaches the write gate.
        vocab = compile_vocab(installed_namespaces=graph_installed_namespaces(sdk))
        assert MARKETING_POINT in vocab.point_kinds

    def test_removed_install_record_stays_in_the_approval_set(self, sdk):
        """The recorded removal semantics (#2714 open decision (a)).

        The non-destructive arm is taken: ``delete_tenant_manifest`` flips the
        record to ``status='removed'`` and the namespace stays writable
        because its kinds are still in the data.

        FAIL-ON: the resolver filters to ``status == 'active'``, silently
        choosing the tombstone arm that the issue left open.
        REACHABLE: a real ``status='removed'`` record is written here, so the
        assertion is over a row of exactly the kind under test.
        """
        _seed_install(sdk, DEV)
        _seed_install(sdk, MARKETING, status="removed", source="custom")
        assert graph_installed_namespaces(sdk) == frozenset({DEV, MARKETING})

    def test_data_union_change_recompiles_the_view(self, sdk):
        """A namespace appearing in the graph's DATA after a compile must
        recompile the tenant view — the memo key includes the data union.

        This is a VGATE reviewer's counterexample turned into a test: with a
        record-only memo key, ``tenant_view`` returned the SAME memoized
        object after a marketing node had been written, so the graph's own
        history stayed invisible to the gate for as long as the key stood
        still.

        FAIL-ON: the memo key covers only ``:PackInstall`` records (plus the
        write dirty-set), so the second ``tenant_view`` is an identity hit
        and ``marketing`` never enters the approval set.
        REACHABLE: the node written between the two calls is a real
        ``objectKind='marketing:campaign'`` row, so the data union genuinely
        changes and the two views genuinely differ.
        """
        from tortoise.pack_manifest_store import tenant_view
        _seed_install(sdk, DEV)
        v1 = tenant_view(sdk)
        assert v1["installed_namespaces"] == frozenset({DEV})
        sdk._get_proj().g.query(
            "MERGE (n:Object {id: 'l7-late-ns', objectKind: $k})",
            params={"k": MARKETING_OBJECT},
        )
        v2 = tenant_view(sdk)
        assert v2 is not v1, "the memo served a stale approval set"
        assert MARKETING in v2["installed_namespaces"]

    def test_bare_event_kind_union_keeps_its_declaring_pack_writable(self, sdk):
        """#5184's fixture: the graph's data carries a BARE pack event kind and
        its only ``:PackInstall`` record is a SIBLING namespace (``dev``).

        The record leg returns a SET — not ``None`` — so the catalog-union
        fallback does not apply, and before the fix ``agent-ops`` drops out of
        the approval set even though the graph's own data carries its event
        kind. The Layer-1 gate then refuses a write of the very kind the graph
        already holds: #2714 indicator 2, inverted.

        FAIL-ON: the union is record + ``ns:``-prefix only, so the attributed
        call below stays rejected.
        REACHABLE + FAIL-ON CONTROL: the bare ``ruleRevised`` Event really is
        written, the record really is only ``dev``, and the SAME payload is
        asserted REJECTED under the record-only set (and the error is keyed to
        ``events[0].eventKind``) — so the acceptance is caused by the
        attribution, not by a permissive vocab.
        """
        _seed_install(sdk, DEV)
        sdk._get_proj().g.query(
            "MERGE (e:Event {id: 'l7-bare-event'}) SET e.eventKind = $k",
            params={"k": "ruleRevised"},
        )
        assert graph_kind_namespaces(sdk._get_proj().g) == \
            frozenset({"agent-ops"}), \
            "the bare eventKind row must be attributed to its declaring pack"
        installed = graph_installed_namespaces(sdk)
        assert installed == frozenset({DEV, "agent-ops"})

        raw = _raw_payload()
        raw["events"] = [{"id": "ev_" + "1" * 62, "eventKind": "ruleRevised",
                          "content": "the rule was revised",
                          "confidence": 0.9, "about_entities": ["Alpha"],
                          "source_ref": "session.md"}]
        raw = _finalize(raw)

        # CONTROL — the record leg alone refuses the kind the graph holds.
        record_only, _ = validate_payload_dict(
            raw, compile_vocab(installed_namespaces=frozenset({DEV})))
        assert not record_only.ok, \
            "control: the record-only set must still refuse the bare event kind"
        assert any("events[0].eventKind" in k for k in record_only.errors), \
            record_only.errors

        # …and the attributed set accepts it (the issue's indicator 2).
        result, payload = validate_payload_dict(
            raw, compile_vocab(installed_namespaces=installed))
        assert result.ok, result.errors
        assert payload.events[0].eventKind == "ruleRevised"

    def test_stored_but_uninstalled_tenant_manifest_is_gated_out(self, sdk):
        """A ``:PackManifest`` node with no activation record contributes
        nothing — the tenant leg of the gate.

        FAIL-ON: the tenant overlay is merged unconditionally (the pre-#2714
        behaviour), so an orphaned manifest's kinds reach the prompt.
        REACHABLE + POSITIVE CONTROL: the identical manifest IS exposed once
        its ``:PackInstall`` record exists, so the absence is caused by the
        gate and not by a malformed fixture or a stale memo.
        """
        _seed_install(sdk, DEV)
        g = sdk._get_proj().g
        g.query(
            "MERGE (m:PackManifest {namespace: 'orphan-ops'}) "
            "SET m.name = 'Orphan Operations', m.version = '0.1.0', "
            "    m.sha256 = 'deadbeef', m.status = 'active', m.yaml = $y",
            params={"y": TENANT_MANIFEST},
        )
        assert "orphan-ops:contract" not in build_master_list(sdk=sdk)["pack_kinds"]
        _seed_install(sdk, "orphan-ops", source="custom")
        assert "orphan-ops:contract" in build_master_list(sdk=sdk)["pack_kinds"]


# ══════════════════════════════════════════════════════════════════════════
# D2. The write-door input constraint (#5475)
# ══════════════════════════════════════════════════════════════════════════

class TestKindNamespaceIsApproved:
    """#5475: the pure closure test the write doors apply to a kind spelling.

    ``graph_kind_namespaces`` mines ``ns`` prefixes out of the graph's data,
    so an unvalidated ``ns:kind`` write widens the set that gates it. The
    constraint is that a write may only name a namespace the set ALREADY
    holds — a write can never ADD one.
    """

    def test_unapproved_namespace_is_refused(self):
        assert not kind_namespace_is_approved("marketing:x", frozenset({"dev"}))

    def test_approved_namespace_is_admitted(self):
        assert kind_namespace_is_approved("marketing:x",
                                          frozenset({"dev", "marketing"}))

    def test_bare_kind_is_admitted(self):
        """A bare kind names no pack and cannot widen the set."""
        assert kind_namespace_is_approved("project", frozenset({"dev"}))

    def test_empty_namespace_is_admitted(self):
        """``':kind'`` contributes nothing to ``graph_kind_namespaces``."""
        assert kind_namespace_is_approved(":kind", frozenset({"dev"}))

    def test_none_gate_is_the_catalog_union(self):
        """No ``:PackInstall`` records ⇒ the approval set IS the union."""
        assert kind_namespace_is_approved("marketing:x", None)

    def test_comparison_is_raw_not_case_folded(self):
        """#5339 review (P2): every other gate seam compares RAW. Case-folding
        here would make the door WIDER than the prompt and the commit gate."""
        assert not kind_namespace_is_approved("Dev:x", frozenset({"dev"}))
        assert not kind_namespace_is_approved("dev:x", frozenset({"Dev"}))
        assert kind_namespace_is_approved("Dev:x", frozenset({"Dev"}))


# ══════════════════════════════════════════════════════════════════════════
# E. The kind-scan failure direction (hermetic graph stub — no DB)
# ══════════════════════════════════════════════════════════════════════════

class _FakeResult:
    def __init__(self, rows):
        self.result_set = rows


class _FakeGraph:
    """A graph stub whose per-property kind scans are scripted, so the
    FAILURE direction of ``graph_kind_namespaces`` is testable without a DB."""

    def __init__(self, rows_by_key: dict, *, fail_key: str | None = None,
                 bad_row_key: str | None = None,
                 none_result_key: str | None = None):
        self._rows = rows_by_key
        self._fail_key = fail_key
        self._bad_row_key = bad_row_key
        self._none_result_key = none_result_key

    def query(self, cypher, params=None):
        if self._fail_key and f"n.{self._fail_key} IS NOT NULL" in cypher:
            raise RuntimeError("scripted scan failure")
        for key, values in self._rows.items():
            if f"n.{key} IS NOT NULL" in cypher:
                if self._none_result_key == key:
                    return _FakeResult(None)
                rows = [[v] for v in values]
                if self._bad_row_key == key:
                    # An un-subscriptable "row" between two real ones.
                    rows.insert(1, 1)
                return _FakeResult(rows)
        return _FakeResult([])


class TestKindScanFailureDirection:

    def test_kind_scan_failure_narrows_never_widens(self):
        """A failed property scan may only NARROW the data union.

        This pins the behaviour the docstring states, so the comment cannot
        drift from the code (the doctrine's "a process claim can only
        re-stale" failure mode). It is a deliberate trade-off, not an
        accident: widening on error would silently disable the gate and
        re-create the defect #2714 fixes.

        FAIL-ON: the implementation swallows the error and returns an EMPTY
        union *as if it were complete* in a way that widens (it cannot here),
        or — the real risk — the handler grows a bare `except: pass` that
        returns a partially-built set indistinguishable from a complete one
        AND some leg unions the catalog back in. Also fails if the exception
        escapes at all.
        REACHABLE: the stub returns real rows for `objectKind`
        (`marketing:campaign`, `dev:code`) and then fails that exact key — so
        both the complete and the narrowed result are non-empty/observable,
        and the subset relation has a value on both sides.
        """
        rows = {"objectKind": ["marketing:campaign", "dev:code"]}
        complete = graph_kind_namespaces(_FakeGraph(rows))
        assert complete == frozenset({MARKETING, DEV}), \
            "fixture: the complete scan must find both namespaces"
        narrowed = graph_kind_namespaces(
            _FakeGraph(rows, fail_key="objectKind"))
        assert narrowed <= complete, \
            "a scan failure must never WIDEN the back-compat union"
        assert narrowed == frozenset(), \
            "the failed key's namespaces must drop out of the union"

    def test_kind_property_set_is_pinned_against_an_independent_oracle(self):
        """The scanned property set is a CONTRACT, not the loop's own variable.

        ``test_every_key_is_scanned_and_only_ns_kinds_count`` iterates
        ``_KIND_PROP_KEYS`` — the same tuple the implementation iterates — so
        dropping a member removes it from the code AND from the test's
        expectation and the test stays green (mutation-verified: removing
        ``subjectKind`` left the whole file green). A namespace carried only
        by the dropped property then becomes undiscoverable to the
        back-compat union — data the graph already holds stops being writable
        (indicator 2's "accepted if historical" clause) with no red test.

        FAIL-ON: any member is dropped from or added to ``_KIND_PROP_KEYS``
        without this canonical list and the writer-side twin moving with it.
        REACHABLE: the tuple is non-empty and the canonical set is compared as
        a SET, so an omission and an addition are both observable.
        """
        # Hard-coded HERE, deliberately independent of the implementation:
        # two copies of the same knowledge, one of which (this one) the
        # implementation cannot mutate along with its own loop.
        canonical = {
            "objectKind", "pointKind", "eventKind", "sourceKind",
            "documentKind", "subjectKind", "actionKind", "kind",
        }
        assert set(_KIND_PROP_KEYS) == canonical, (
            "the scanned kind-property set drifted; a namespace carried only "
            "by a dropped property is invisible to the back-compat union"
        )
        # The writer-side twin must agree (#3977: a second copy drifts from
        # the first). Imported lazily — hosted_api is a heavy import and this
        # is a static-constant comparison.
        from tortoise.hosted_api import _KIND_PROP_KEYS as _hosted_keys
        assert set(_hosted_keys) == canonical, (
            "hosted_api._KIND_PROP_KEYS drifted from the union's scan set"
        )

    def test_undecodable_row_narrows_instead_of_escaping(self):
        """A row the decode loop cannot read must NARROW, not escape.

        FAIL-ON: the decode loop sits outside the narrowing guard, so one
        un-subscriptable row (or a ``None`` result_set) raises out of
        ``graph_kind_namespaces`` — and because ``graph_installed_namespaces``
        does not catch it, the whole tenant view goes down instead of the
        union narrowing.
        REACHABLE: the stub returns a real decodable row BEFORE the bad one
        and a second one AFTER it, so "the bad row is skipped" and "the read
        continues" are both observable.
        """
        rows = {"objectKind": ["marketing:campaign", "dev:code"]}
        complete = graph_kind_namespaces(_FakeGraph(rows))
        assert complete == frozenset({MARKETING, DEV}), \
            "fixture: the complete scan must find both namespaces"
        truncated = graph_kind_namespaces(
            _FakeGraph(rows, bad_row_key="objectKind"))
        assert truncated == frozenset({MARKETING}), \
            "the rows before the bad one must survive; it must not raise"
        assert truncated <= complete, "decode failure must not widen"
        assert graph_kind_namespaces(
            _FakeGraph(rows, none_result_key="objectKind")) == frozenset(), \
            "a None result_set must narrow to nothing, not raise"

    def test_every_key_is_scanned_and_only_ns_kinds_count(self):
        """All eight kind properties are scanned; non-namespaced values and
        the null row are ignored (no crash, no phantom namespace).

        FAIL-ON: a key is dropped from `_KIND_PROP_KEYS` (a pack namespace
        carried only by that property becomes undiscoverable), or a bare
        `dev` value / a `None` row is treated as a namespace.
        REACHABLE: the stub returns one namespaced value, one BARE value
        (`dev`) and one `None` — so both the accept and the two reject paths
        have a row.
        """
        for key in _KIND_PROP_KEYS:
            found = graph_kind_namespaces(_FakeGraph({key: ["dev:code"]}))
            assert found == frozenset({DEV}), f"key {key} was not scanned"
        noisy = graph_kind_namespaces(
            _FakeGraph({"objectKind": ["dev", None, "marketing:campaign"]}))
        assert noisy == frozenset({MARKETING}), \
            "bare and null kind values must not become namespaces"


# ══════════════════════════════════════════════════════════════════════════
# F. The BARE-event-kind attribution (#5184)
# ══════════════════════════════════════════════════════════════════════════

class TestBareEventKindAttribution:
    """#5184: a pack's EVENT kinds reach the graph in BARE form — #1933's FIX-A
    strips the namespace off an event kind before the payload is built
    (``extractor_v2``: ``ekind.rsplit(":", 1)[-1]``) — so the ``ns:`` prefix leg
    of the back-compat union cannot see them. A namespace whose ``:PackInstall``
    record is absent (while a SIBLING namespace's record makes the record leg
    return a set) therefore dropped out of the approval set, and a write of a
    bare event kind the graph already held was refused: #2714 indicator 2,
    inverted.

    The attribution is deliberately one key wide (``eventKind``) and bounded by
    two rules — the value must not be core event vocabulary, and exactly one
    catalog pack must declare it. Each rule has a test below, plus the failure
    direction the resolver's contract requires.
    """

    def test_bare_pack_event_kind_is_attributed_to_its_declaring_pack(self):
        """Indicator 1 on the pure resolver: the bare value keeps its pack.

        FAIL-ON: the union is prefix-only, so the bare ``ruleRevised`` row
        contributes nothing and the namespace drops out.
        REACHABLE: ``ruleRevised`` is a real agent-ops eventKind in the catalog
        (asserted here), so the attribution has a declaration to find.
        """
        owners = bare_event_kind_owners()
        assert owners.get("ruleRevised") == frozenset({"agent-ops"}), \
            "fixture: the live catalog must declare ruleRevised under agent-ops"
        found = graph_kind_namespaces(
            _FakeGraph({"eventKind": ["ruleRevised"]}))
        assert found == frozenset({"agent-ops"})

    def test_bare_core_event_kinds_read_no_catalog(self, monkeypatch):
        """A CORE bare event kind names no pack — and the cost guard.

        The core leg of the write gate is never gated, so a bare ``decision``
        in the data is no evidence that any pack was ever installed;
        attributing it would let a bare core-named write widen the approval set.
        The catalog read is also the only new cost this fix adds, so a graph
        whose bare event kinds are all core must pay nothing for it.

        FAIL-ON: the core guard is absent, or the catalog is read
        unconditionally (the recording stub asserts on the call itself — a
        raising stub would be swallowed by the narrowing guard and prove
        nothing).
        REACHABLE: all three values are real CORE event kinds (asserted against
        ``EVENT_KINDS``), so the branch under test is genuinely taken.
        """
        calls: list = []
        monkeypatch.setattr(
            "tortoise.pack_state.bare_event_kind_owners",
            lambda *a, **k: calls.append((a, k)) or {})
        core = ["decision", "AgentSession", "milestone"]
        assert set(core) <= set(EVENT_KINDS), "fixture: these must be core"
        assert graph_kind_namespaces(
            _FakeGraph({"eventKind": core})) == frozenset()
        assert calls == [], \
            "the catalog must not be read for core-only bare event kinds"

    def test_bare_unknown_or_ambiguous_event_kind_contributes_nothing(
            self, monkeypatch):
        """The union never GUESSES: an undeclared bare value names no pack, and
        a value two packs declare does not name one either.

        ``PackRegistry``'s own rule for an ambiguous bare reference is a
        validation error (``_resolve_kind_ref``); the union follows it rather
        than picking a pack by dict order.

        FAIL-ON: ambiguity resolves to one owner, or an undeclared value
        becomes a namespace.
        REACHABLE: the stub supplies BOTH an ambiguous name with two real
        owners and a name no pack declares, so both reject paths have a row.
        """
        monkeypatch.setattr(
            "tortoise.pack_state.bare_event_kind_owners",
            lambda *a, **k: {"shared": frozenset({"pack-a", "pack-b"})})
        found = graph_kind_namespaces(
            _FakeGraph({"eventKind": ["shared", "noPackDeclaresThis"]}))
        assert found == frozenset()

    def test_bare_object_and_point_kinds_are_never_attributed(
            self, monkeypatch):
        """#5475 is NOT re-opened: only ``eventKind`` is attributable.

        ``POST /v1/objects`` / ``POST /v1/subjects`` persist objectKind /
        subjectKind UNGATED, so attributing a bare value from those keys would
        make the approval set writable again through the door #5475 closed: one
        bare ``campaign`` write would add ``marketing`` and the door would be
        self-widening again. Point kinds need no leg either — the classifier's
        "points" section is core-only, so no bare pack point kind is written.

        FAIL-ON: ``_ATTRIBUTABLE_BARE_KIND_KEYS`` grows, or the attribution is
        applied to every kind property (the stub map declares all three bare
        values, so a widened implementation WOULD resolve them).
        REACHABLE: the namespaced ``marketing:campaign`` row in the same fixture
        contributes ``marketing``, so the scan is running and the map is
        genuinely consulted for these keys.
        """
        assert set(_ATTRIBUTABLE_BARE_KIND_KEYS) == {"eventKind"}, (
            "the attributable kind set is a SECURITY boundary: objectKind/"
            "subjectKind ride UNGATED doors (#5475) and must never widen the "
            "approval set from a bare write")
        monkeypatch.setattr(
            "tortoise.pack_state.bare_event_kind_owners",
            lambda *a, **k: {"campaign": frozenset({"marketing"}),
                             "persona": frozenset({"marketing"}),
                             "rationale": frozenset({"agent-ops"})})
        found = graph_kind_namespaces(_FakeGraph({
            "objectKind": ["campaign", "marketing:campaign"],
            "subjectKind": ["persona"],
            "pointKind": ["rationale"],
        }))
        assert found == frozenset({"marketing"}), (
            "only the NAMESPACED value may contribute — the bare object/"
            "subject/point kinds ride ungated doors (#5475)")

    def test_bare_kind_attribution_failure_narrows_never_widens(
            self, monkeypatch):
        """A failed catalog read must NARROW the union, never raise.

        ``graph_installed_namespaces`` does not catch an exception from
        ``graph_kind_namespaces`` — an escape would abort the whole
        approval-set read rather than narrow it, taking the write gate down
        instead of refusing one kind.

        FAIL-ON: the catalog read escapes the narrowing guard.
        REACHABLE: the stub returns a real namespaced row (``dev:code``)
        alongside the bare one, so "narrowed, not emptied" is observable.
        """
        def _raise(*a, **k):
            raise RuntimeError("scripted catalog failure")
        monkeypatch.setattr("tortoise.pack_state.bare_event_kind_owners",
                            _raise)
        found = graph_kind_namespaces(_FakeGraph({
            "eventKind": ["ruleRevised"],
            "objectKind": ["dev:code"],
        }))
        assert found == frozenset({DEV}), (
            "the namespaced leg must survive; the failed attribution must "
            "contribute nothing and must not raise")

    def test_live_catalog_declares_no_ambiguous_bare_event_kind(self):
        """The "never guess" bound is LOSSLESS against the shipped catalog.

        Attribution is skipped for a bare name two packs declare. That bound is
        only safe while no such collision exists: a collision would silently
        re-open #5184 for that name (bare data whose pack can no longer be
        recovered). This test turns the collision into a red test — a decision
        for the lane that adds it — instead of a silent gap.

        FAIL-ON: two packs declare the same bare event kind.
        REACHABLE: the map is non-empty (asserted), so the scan is not vacuous.
        """
        owners = bare_event_kind_owners()
        assert owners, "fixture: the live catalog declares pack event kinds"
        ambiguous = {k: sorted(v) for k, v in owners.items() if len(v) > 1}
        assert not ambiguous, (
            "two packs declare the same bare event kind — #5184's attribution "
            f"cannot recover either one from bare data: {ambiguous}")


# ══════════════════════════════════════════════════════════════════════════
# F. #5475 residual — the SDK/MCP WRITE-DOOR chokepoint
# ══════════════════════════════════════════════════════════════════════════
#
# #8380 gated the two REST doors (``POST /v1/objects`` / ``POST /v1/subjects``).
# The verification comment on the issue (2026-10-18) reproduced the SAME defect
# on the four SDK entity doors, which is what this section pins:
#
#     door=object   APPROVED before ['dev'] -> ACCEPTED -> after ['dev','marketing']
#     door=subject  APPROVED before ['dev'] -> ACCEPTED -> after ['dev','marketing']
#     door=event    APPROVED before ['dev'] -> ACCEPTED -> after ['agent-ops','dev']
#     door=entity   APPROVED before ['dev'] -> ACCEPTED -> after ['dev','marketing']
#
# The fix is ONE input constraint at the funnel all of them share
# (``sdk._create_entity``, plus the point door's own funnel) — see
# ``TortoiseSDK._refuse_unapproved_kind``. These tests are written per DOOR, not
# per implementation site, so a future door that bypasses the funnel reds.

#: A kind per door that names a pack this graph does NOT have, and one that
#: names the pack it DOES have. Real catalog spellings on purpose: a made-up
#: namespace would pass for the wrong reason (nothing declares it) and could
#: never exercise the approved-direction control.
UNAPPROVED = {
    "object": ("objectKind", "marketing:campaign", "marketing"),
    "subject": ("subjectKind", "marketing:persona", "marketing"),
    "event": ("eventKind", "agent-ops:ruleRevised", "agent-ops"),
    "entity": ("objectKind", "marketing:campaign", "marketing"),
    "point": ("pointKind", "marketing:contentPerformance", "marketing"),
}
APPROVED = {
    "object": ("objectKind", "dev:epic", "dev"),
    "subject": ("subjectKind", "dev:person", "dev"),
    "event": ("eventKind", "dev:deployment", "dev"),
    "entity": ("objectKind", "dev:epic", "dev"),
    "point": ("pointKind", "dev:technicalDebt", "dev"),
}
#: The anti-paralysis half of the owner ruling: the general kind for each door
#: is a CORE spelling, so a writer is never blocked from classifying.
GENERAL = {
    "object": ("objectKind", "other"),
    "subject": ("subjectKind", "other"),
    "event": ("eventKind", "occurrence"),
    "entity": ("objectKind", "other"),
    "point": ("pointKind", "statement"),
}


def _drive_door(sdk, door: str, prop: str, value: str) -> dict:
    """Drive ONE write door with ``prop=value``; return the created node.

    The point door takes its kind positionally; every entity door takes the
    labelled keyword. ``entity`` is driven through ``create_entity`` itself so
    the FOURTH mandated door is exercised directly and not only via an alias.
    """
    if door == "point":
        return sdk._create_point(value, "point for the #5475 door probe")
    if door == "entity":
        return sdk.create_entity("object", f"probe-{value}", **{prop: value})["node"]
    # ⛔ #12901 FINAL batch: `create_object` / `create_subject` / `create_event` were
    # PRIVATISED — the bodies are unchanged under the underscore, and the public
    # spellings are tombstones that raise. The door is the same door; only the
    # spelling moved, so the probe drives the private one.
    return getattr(sdk, f"_create_{door}")(f"probe-{value}", **{prop: value})


class TestSdkWriteDoorsRefuseUnapprovedPacks5475:
    """#5475: no SDK/MCP write door may name a pack the graph has not approved.

    Every test here answers the doctrine's two questions inline: *what fails it*
    (``FAIL-ON``) and *is that value reachable in this fixture* (``REACHABLE``).
    """

    @pytest.mark.parametrize("door", ["object", "subject", "event", "entity",
                                      "point"])
    def test_door_refuses_an_unapproved_namespace(self, sdk, door):
        """The four mandated doors (+ the point door, which widened too).

        FAIL-ON (pre-fix, measured at HEAD): the write is ACCEPTED and
        ``graph_installed_namespaces`` goes ``['dev']`` → ``['dev', <pack>]``
        — the door installs the pack it is supposed to be gated by.
        REACHABLE: the fixture seeds ONE ``dev`` ``:PackInstall`` record and the
        kind is a real catalog spelling from another pack, so the widening
        really is observable (asserted BEFORE the write, not assumed).
        """
        _seed_install(sdk, DEV)
        prop, kind, pack_ns = UNAPPROVED[door]
        before = graph_installed_namespaces(sdk)
        assert before == frozenset({DEV}), "fixture: a dev-only graph"

        with pytest.raises(ValueError) as excinfo:
            _drive_door(sdk, door, prop, kind)

        from tortoise.mcp_server import _scrub_error
        message = str(excinfo.value)
        assert _scrub_error(message) == message, (
            "the refusal is mangled by the MCP error scrubber; the next "
            "wording must be re-checked against its regex")
        # Option A (the owner ruling, 2026-10-17): WHAT happened…
        assert kind in message and pack_ns in message, message
        assert "NOT stored" in message, message
        # …WHY (namespace/kind ballooning)…
        assert "balloon" in message, message
        # …and WHAT TO DO (core/approved packs, add a pack with user approval,
        # or the general kind), so the writer is never simply stonewalled.
        assert "core vocabulary" in message, message
        # the approved-set clause, not a 3-character substring match
        assert "HAS approved (dev)" in message, message
        assert "Next steps:" in message, message
        # ⛔ and the message must SURVIVE the MCP layer's error scrubber, which
        # redacts whatever follows ANY ``at ``/``to `` — SUBSTRING included, so
        # the ``at`` inside "that" counts — unless that token is on its prose
        # stoplist, on the transport this issue names. "What next" is safe now
        # ("next" is listed); "that pack" is NOT ("pack" is redacted). Asserted
        # on the RAW exception text: re-scrubbing an already-scrubbed string is a
        # no-op and would prove nothing.
        assert "PUT /v1/graphs/{graph_id}/packs" in message, message
        assert "always writes" in message, message

        # The durable half: a refused write leaves NO row for the data leg to
        # mine back into the approval set.
        assert graph_installed_namespaces(sdk) == before, (
            "a refused write must not widen the approval set")

    @pytest.mark.parametrize("door", ["object", "subject", "event", "entity",
                                      "point"])
    def test_door_still_writes_an_approved_namespace(self, sdk, door):
        """A guard that always refuses is worthless — the legitimate case passes.

        FAIL-ON: a fix that refuses by NAMESPACE PREFIX (or by "any namespaced
        kind") instead of by membership in the approval set.
        REACHABLE: ``dev`` is a seeded record, so the kind is genuinely
        namespaced AND genuinely approved — not a bare kind sneaking through the
        bare-kind exemption. This test PASSES pre-fix by design: it is the
        non-vacuity control for the refusals above.
        """
        _seed_install(sdk, DEV)
        prop, kind, pack_ns = APPROVED[door]
        assert ":" in kind and pack_ns == DEV
        node = _drive_door(sdk, door, prop, kind)
        assert node, f"{door} door returned no node for an approved kind"
        assert graph_installed_namespaces(sdk) == frozenset({DEV})

    @pytest.mark.parametrize("door", ["object", "subject", "event", "entity",
                                      "point"])
    def test_door_still_writes_the_general_kind(self, sdk, door):
        """The anti-paralysis half of the ruling: a writer is never stuck.

        FAIL-ON: a fix that refuses EVERY write on a graph with pack records,
        or that treats the general core kind as an uninstalled pack namespace.
        REACHABLE: the graph is genuinely gated (one ``dev`` record), so a
        blanket refusal would red here. PASSES pre-fix by design — it is the
        control that keeps the gate from becoming paralyzing bureaucracy.
        """
        _seed_install(sdk, DEV)
        prop, kind = GENERAL[door]
        node = _drive_door(sdk, door, prop, kind)
        assert node, f"{door} door refused the general kind {kind!r}"
        assert graph_installed_namespaces(sdk) == frozenset({DEV})

    def test_core_spelling_is_admitted_because_it_names_no_pack(self, sdk):
        """``core:<kind>`` is the engine's own spelling, not an ontology pack.

        The extractor emits ``core:Project`` / ``core:meeting`` (and
        ``compile_value_brief`` emits the same form), the hosted commit door
        persists ``entities[].kind`` through ``create_entity``, and
        ``pack_registry._resolve_kind_ref`` treats ``core:`` as the bare kind.
        Refusing it would have broken every capture on any graph with pack
        records — the one regression this gate must not cause.

        FAIL-ON: the gate compares the raw prefix and refuses ``core``,
        because no ``:PackInstall`` record is ever named ``core``.
        REACHABLE: the graph HAS a record (so the gate is live, not skipped by
        the no-records back-compat arm) and the spelling is a real persisted
        form. PASSES pre-fix by design (pre-fix nothing was gated).
        """
        _seed_install(sdk, DEV)
        node = _drive_door(sdk, "object", "objectKind", "core:Project")
        assert node, "the extractor's core:Project spelling must keep writing"
        node = _drive_door(sdk, "event", "eventKind", "core:meeting")
        assert node, "the extractor's core:meeting spelling must keep writing"
        assert graph_installed_namespaces(sdk) == frozenset({DEV, "core"}), (
            "a core: write may only add the non-pack `core` namespace")

    def test_no_records_graph_keeps_writing_any_pack_kind(self, sdk):
        """#2714 indicator 3 back-compat: no ``:PackInstall`` records ⇒ no gate.

        Every pre-#318 graph, every self-hosted graph and every graph restored
        without pack state is in this class; gating them would break them while
        the new tests still passed.

        FAIL-ON: the gate treats ``None`` (no records) as an empty approval set.
        REACHABLE: the fixture genuinely has zero records (asserted).
        """
        assert graph_installed_namespaces(sdk) is None
        assert _drive_door(sdk, "object", "objectKind", MARKETING_OBJECT)
        assert _drive_door(sdk, "point", "pointKind", MARKETING_POINT)

    def test_historical_data_namespace_stays_writable(self, sdk):
        """#2714 indicator 2 at the SDK doors: mined data keeps a pack writable.

        FAIL-ON: the gate reads the RECORDS only, so a namespace the graph's own
        data already carries is refused (old data becomes un-updatable).
        REACHABLE: the marketing row is a real node in the same graph the
        resolver scans, and the seeded record is ``dev`` only.
        """
        _seed_install(sdk, DEV)
        sdk._get_proj().g.query(
            "MERGE (n:Object {id: 'l7-sdk-historical'}) "
            "SET n.objectKind = 'marketing:campaign'")
        assert graph_installed_namespaces(sdk) == frozenset({DEV, MARKETING})
        assert _drive_door(sdk, "object", "objectKind", MARKETING_OBJECT)

    def test_document_door_is_covered_by_the_same_chokepoint(self, sdk):
        """``create_document`` reaches ``_create_entity`` DIRECTLY (no alias).

        The point of gating the funnel rather than ``create_entity`` is exactly
        this door: it is not a relay, so a check placed in ``create_entity``
        would leave ``documentKind`` widening the approval set.

        FAIL-ON (pre-fix): the document write is accepted and ``legal`` joins
        the approval set.
        REACHABLE: ``legal`` is a real catalog pack namespace, absent from the
        seeded records.
        """
        _seed_install(sdk, DEV)
        before = graph_installed_namespaces(sdk)
        with pytest.raises(ValueError, match="documentKind"):
            sdk._create_document("a contract", "legal:contract")
        assert graph_installed_namespaces(sdk) == before

    def test_bare_attributable_event_kind_is_constrained_too(self, sdk):
        """BOTH spellings — the bare one widened as well (#5184, comment
        2026-10-13: "a fix for the door must constrain BOTH spellings").

        ``graph_kind_namespaces`` attributes a BARE ``eventKind`` back to the
        one catalog pack that declares it, so ``eventKind='ruleRevised'`` adds
        ``agent-ops`` to the approval set on a ``dev``-only graph even though
        the value carries no prefix at all.

        FAIL-ON (pre-fix, measured): the bare write is accepted and the set
        becomes ``['agent-ops', 'dev']``.
        REACHABLE: ``ruleRevised`` IS a live catalog event kind of exactly one
        pack (asserted through ``bare_event_kind_owners``, not assumed).
        """
        owners = bare_event_kind_owners().get("ruleRevised") or frozenset()
        assert owners == frozenset({"agent-ops"}), (
            "fixture: ruleRevised must be declared by exactly one pack")
        _seed_install(sdk, DEV)
        before = graph_installed_namespaces(sdk)
        with pytest.raises(ValueError) as excinfo:
            sdk._create_event("bare rule", "ruleRevised")
        assert "agent-ops" in str(excinfo.value)
        assert graph_installed_namespaces(sdk) == before, (
            "the bare spelling must not attribute a pack into the set either")

    def test_bare_attributable_event_kind_writes_when_its_pack_is_approved(self, sdk):
        """The other direction for the bare leg — this is not a ban on bare events.

        FAIL-ON: a fix that refuses every bare event kind once the gate is live
        (which would break #1933 FIX-A's whole stripping design).
        REACHABLE: the attributable pack IS installed here, so the same write
        that is refused above is admitted — the difference is the approval set,
        not the spelling. PASSES pre-fix by design.
        """
        owners = bare_event_kind_owners().get("ruleRevised") or frozenset()
        assert owners == frozenset({"agent-ops"})
        _seed_install(sdk, DEV)
        _seed_install(sdk, "agent-ops")
        assert sdk._create_event("bare rule ok", "ruleRevised")


class TestMCPEntityDoors5475:
    """The MCP tools are the transport the issue names, and they were the hole.

    ``tortoise_create_object`` / ``-subject`` / ``-event`` relay to the SDK
    methods, so the funnel gate closes them without touching the tool registry
    (which needs owner approval to change at all). Pinned here so a future tool
    that bypasses the SDK relay reds.
    """

    @pytest.fixture
    def mcp_sdk(self, monkeypatch, tmp_path):
        """An embedded, pack-seeded SDK wired into the MCP boundary.

        Mirrors ``tests/test_source_version_window_3644.py::mcp_sdk``: ``_safe``
        fail-CLOSES on an unset transport mode, so stdio must be set even though
        ``_get_org_sdk`` is patched.
        """
        from tortoise import mcp_server
        from tortoise.mcp_auth import (
            _current_org_id,
            _current_org_limits,
            _transport_mode,
        )
        sdk = TortoiseSDK(db_path=str(tmp_path / "mcp_5475.db"),
                          namespace=f"test_l7_mcp_{uuid.uuid4().hex[:8]}")
        _seed_install(sdk, DEV)
        monkeypatch.setattr("tortoise.mcp_server._get_org_sdk", lambda: sdk)
        monkeypatch.delenv("TORTOISE_API_KEY", raising=False)
        # All three context vars are RESTORED to their prior values: a leaked
        # ``stdio`` transport would silently un-gate every later MCP test in
        # this process (``_safe`` fail-CLOSES on an unset mode).
        tokens = [(_transport_mode, _transport_mode.set("stdio")),
                  (_current_org_id, _current_org_id.set(None)),
                  (_current_org_limits, _current_org_limits.set(None))]
        try:
            yield mcp_server, sdk
        finally:
            for var, token in reversed(tokens):
                var.reset(token)
            sdk.close()

    @pytest.mark.parametrize("tool,prop,kind,sdk_method", [
        ("tortoise_create_object", "objectKind", "marketing:campaign",
         "_create_object"),
        ("tortoise_create_subject", "subjectKind", "marketing:persona",
         "_create_subject"),
        ("tortoise_create_event", "eventKind", "agent-ops:ruleRevised",
         "_create_event"),
    ])
    def test_mcp_entity_tool_refuses_and_does_not_widen(self, mcp_sdk, tool,
                                                        prop, kind,
                                                        sdk_method):
        """FAIL-ON (pre-fix): the tool returns a created node and the approval
        set gains the pack — the exact widening the issue measured through the
        MCP surface. REACHABLE: the tool is called through the real MCP wrapper
        (``_safe``/``_quota_gated``/server-managed-prop boundary included) over
        a graph seeded with ONE ``dev`` record.
        """
        mcp_server, sdk = mcp_sdk
        before = graph_installed_namespaces(sdk)
        assert before == frozenset({DEV})
        kwargs = {"name": "mcp probe", prop: kind}
        out = getattr(mcp_server, tool)(**kwargs)
        assert isinstance(out, dict) and out.get("error"), (
            f"{tool} accepted an unapproved kind: {out!r}")
        # The refusal must arrive at an MCP client INTACT. `_safe` runs every
        # exception message through `_scrub_error`, which redacts whatever
        # follows any ``at ``/``to `` — SUBSTRING included, so the `at` inside
        # "that" counts — unless that token is on its prose stoplist. It silently
        # ate the remedy heading and the pack clause when the message was worded
        # naively (review finding).
        # The assertion is EQUALITY with the refusal the SDK raises for the same
        # write, so a scrubbed word cannot pass: re-scrubbing ``out["error"]``
        # would prove nothing (it is already scrubbed).
        with pytest.raises(ValueError) as excinfo:
            getattr(sdk, sdk_method)("raw refusal probe", **{prop: kind})
        raw = str(excinfo.value)
        assert out["error"] == raw, (
            "the MCP transport altered the refusal text")
        assert "Next steps:" in out["error"], out["error"]   # WHAT TO DO
        assert "balloon" in out["error"], out["error"]       # WHY
        assert "always writes" in out["error"], out["error"]
        assert graph_installed_namespaces(sdk) == before

    def test_mcp_entity_tool_still_writes_an_approved_kind(self, mcp_sdk):
        """The MCP control: the same tool writes an APPROVED pack kind.

        FAIL-ON: an over-broad gate (or one wired into the MCP boundary as a
        refusal of all namespaced kinds). REACHABLE: ``dev`` is installed.
        PASSES pre-fix by design.
        """
        mcp_server, sdk = mcp_sdk
        out = mcp_server.tortoise_create_object(
            name="mcp approved", objectKind="dev:epic")
        assert out and not out.get("error"), out
        assert graph_installed_namespaces(sdk) == frozenset({DEV})


class TestKindPackReading5475:
    """The pure reading the doors share — one home, so they cannot disagree."""

    def test_namespaced_spelling_names_its_pack(self):
        assert kind_named_packs("marketing:campaign") == ("marketing",)

    def test_bare_spelling_names_no_pack_by_default(self):
        """Only the attributable keys opt into the #5184 attribution leg."""
        assert kind_named_packs("ruleRevised") == ()
        assert kind_named_packs("ruleRevised", attribute_bare=True) == (
            "agent-ops",)

    def test_core_spelling_names_no_pack(self):
        assert kind_named_packs("core:Project") == ()

    def test_empty_namespace_names_no_pack(self):
        assert kind_named_packs(":kind") == ()

    def test_core_namespace_is_admitted_by_the_shared_predicate(self):
        """The core leg, stated on the predicate the REST doors also use — a
        second copy of this rule would be the drift #5475 keeps producing."""
        assert kind_namespace_is_approved("core:Project", frozenset({"dev"}))
        assert not kind_namespace_is_approved("marketing:campaign",
                                             frozenset({"dev"}))

    def test_unapproved_kind_pack_names_the_offending_namespace(self):
        assert unapproved_kind_pack("marketing:x", frozenset({"dev"})) == (
            "marketing")
        assert unapproved_kind_pack("dev:x", frozenset({"dev"})) is None
        assert unapproved_kind_pack("marketing:x", None) is None

    def test_alternatives_only_offer_spellings_the_graph_may_write(self):
        """The "normalize" half of the ruling, offered rather than applied.

        FAIL-ON: the suggestion names a pack the graph has NOT approved (the
        caller would be told to make the same refused write again).
        REACHABLE: ``issue`` is declared by ``dev`` in the live catalog, so the
        approved alternative exists; ``marketing:issue`` is the refused spelling.
        """
        assert ("dev:issue" in
                approved_kind_alternatives("marketing:issue",
                                           frozenset({"dev"}),
                                           prop="objectKind"))
        assert approved_kind_alternatives("marketing:issue",
                                          frozenset(), prop="objectKind") == []
        # No catalog bucket to suggest from (subjectKind) ⇒ no suggestion.
        assert approved_kind_alternatives("marketing:issue",
                                          frozenset({"dev"}),
                                          prop="subjectKind") == []


class TestSdkKindLegsTheDoorsDoNotName5475:
    """The kind legs a door carries WITHOUT naming them as a kind.

    Review of the first cut of this change found two: the point door's props
    passthrough (``objectKind=`` handed to ``create_point``) and the Event
    fold's ``uses[].kind`` (an Object stub's ``objectKind``). Both were measured
    widening a ``dev``-only graph with the gate in place on every NAMED kind
    property, which is why the funnel reads the whole mined key set plus the
    fold's own leg rather than a per-door list.
    """

    def test_point_door_props_passthrough_is_gated(self, sdk):
        """``create_point(..., objectKind='<unapproved>:x')``.

        FAIL-ON (measured pre-fix): accepted, set ``{dev}`` → ``{dev, marketing}``.
        REACHABLE: the prop is persisted on the Point (the same passthrough the
        capture path uses) and ``graph_kind_namespaces`` mines every node's
        ``objectKind``.
        """
        _seed_install(sdk, DEV)
        before = graph_installed_namespaces(sdk)
        with pytest.raises(ValueError, match="objectKind"):
            sdk._create_point("statement", "point carrying a foreign objectKind",
                             objectKind=MARKETING_OBJECT)
        assert graph_installed_namespaces(sdk) == before

    def test_event_uses_stub_is_gated(self, sdk):
        """``create_event(..., uses=[{'name': ..., 'kind': '<unapproved>:x'}])``.

        The fold (``projection._upsert_event``) MERGEs an ``:Object`` stub per
        use item with ``objectKind = item['kind']`` — an objectKind write the
        door never sees as a kind property.

        FAIL-ON (measured pre-fix): accepted, an ``:Object {objectKind:
        'marketing:campaign'}`` stub landed and the set went ``{dev}`` →
        ``{dev, marketing}``.
        REACHABLE: the stub is a real node in the same graph the resolver
        scans (asserted absent after the refusal, not just "no widening").
        """
        _seed_install(sdk, DEV)
        before = graph_installed_namespaces(sdk)
        with pytest.raises(ValueError, match="objectKind"):
            sdk._create_event("ev with uses", "dev:deployment",
                             uses=[{"name": "campaignX",
                                    "kind": MARKETING_OBJECT}])
        assert graph_installed_namespaces(sdk) == before
        assert sdk._get_proj().g.query(
            "MATCH (o:Object) RETURN o.name").result_set == []

    def test_event_uses_with_an_approved_kind_still_writes(self, sdk):
        """The control for the leg above: an APPROVED use kind keeps working.

        FAIL-ON: a gate that refuses every ``uses[]`` item (the capture and
        ingest paths write them constantly).
        REACHABLE: ``dev`` is installed. PASSES pre-fix by design.
        """
        _seed_install(sdk, DEV)
        assert sdk._create_event("ev ok", "dev:deployment",
                                uses=[{"name": "epicOne", "kind": "dev:epic"}])

    def test_no_catalog_pack_namespace_is_core(self):
        """The ``core:`` admission is safe only while ``core`` names no pack.

        ``core:<kind>`` is admitted because it names no ontology pack (it is the
        engine's own spelling); that reasoning collapses if a manifest ever
        declares ``namespace: core`` — a ``core:`` write would then grant it.
        This turns that into a red test for the lane that adds such a pack.
        """
        from tortoise.pack_registry import PackRegistry, default_packs_dir
        registry = PackRegistry(default_packs_dir())
        registry.load_all()
        assert registry.packs, "fixture: the catalog loaded"
        assert "core" not in registry.packs, (
            "a pack may not claim the `core` namespace: `core:` kinds are "
            "admitted ungated as the engine's own spelling (#5475)")

    def test_refusal_is_a_named_type_for_transport_boundaries(self):
        """The refusal is a NAMED ``ValueError`` (#5363 precedent).

        The hosted commit door maps it to an actionable 422; a transport that
        had to parse prose to tell this deterministic refusal from a transient
        failure would be one reworded message away from a retry-advising 500.
        """
        from tortoise.sdk import UnapprovedKindNamespace
        assert issubclass(UnapprovedKindNamespace, ValueError)


# ══════════════════════════════════════════════════════════════════════════
# G. #5475 — the seam the CREATE-side fix left open: UPDATE and JOURNAL writes
# ══════════════════════════════════════════════════════════════════════════
#
# The create-side doors are gated at their funnels, but #5475's closure property
# — **no write may widen the graph's approved pack set** — is about WRITES, not
# about creates. Two write seams were still ungated and re-measured WIDENED at
# HEAD (#8968, #8982):
#
#     update_point          ['dev'] -> ACCEPTED -> ['dev','marketing']  WIDENED
#     update_entity         ['dev'] -> ACCEPTED -> ['dev','marketing']  WIDENED
#     EventAPI.add_point    ['dev'] -> ACCEPTED -> ['dev','marketing']  WIDENED
#     EventAPI.add_object   ['dev'] -> ACCEPTED -> ['dev','marketing']  WIDENED
#
# Both are the same defect the issue names — an unvalidated kind value on a
# live write path installs a pack — so both are pinned here, per DOOR, against
# the same observable (``graph_installed_namespaces`` before vs after).


def _journal_types_event_api(api) -> list[str]:
    """The event types already COMMITTED to the journal behind an ``EventAPI``."""
    return [e.get("type") for e in api.log.read_all()]


def _event_api(sdk, tmp_path, name: str = "journal"):
    from tortoise.api import EventAPI
    from tortoise.log import EventLog
    return EventAPI(EventLog(str(tmp_path / f"{name}.jsonl")),
                    initiated_by="extractor", projection=sdk._get_proj())


class TestUpdateDoorsRefuseUnapprovedPacks5475:
    """#8968: the UPDATE doors are writes, and they widened the same set."""

    def test_update_point_refuses_an_unapproved_namespace(self, sdk):
        """``pointKind`` is a mined property, so an update installs a pack.

        FAIL-ON (measured at HEAD): the update is accepted and the set goes
        ``['dev']`` → ``['dev','marketing']`` — the create-side gate is
        bypassed by first creating with the general kind and then updating.
        REACHABLE: the graph genuinely starts gated to ``dev`` (asserted) and
        the point exists before the update, so the only write is the update.
        """
        _seed_install(sdk, DEV)
        point = sdk._create_point("statement", "an update-door probe")
        before = graph_installed_namespaces(sdk)
        assert before == frozenset({DEV}), "fixture: a dev-only graph"

        with pytest.raises(ValueError) as excinfo:
            sdk._update_point(point["id"], pointKind=MARKETING_POINT)

        assert MARKETING in str(excinfo.value)
        assert graph_installed_namespaces(sdk) == before, (
            "a refused update must not widen the approval set")

    @pytest.mark.parametrize("prop,kind,pack_ns", [
        ("objectKind", "marketing:campaign", MARKETING),
        ("subjectKind", "marketing:persona", MARKETING),
        ("eventKind", "agent-ops:ruleRevised", "agent-ops"),
        ("documentKind", "legal:contract", "legal"),
    ])
    def test_update_entity_refuses_an_unapproved_namespace(
            self, sdk, prop, kind, pack_ns):
        """``update_entity`` is the documented tenant route onto EVERY label.

        FAIL-ON (measured at HEAD): accepted, ``['dev']`` →
        ``['dev', <pack>]``.
        REACHABLE: each prop really is one ``graph_kind_namespaces`` mines
        (``_KIND_PROP_KEYS``), and the target node exists first.
        """
        _seed_install(sdk, DEV)
        node = sdk._create_object(f"update-door-{prop}", objectKind="other")
        before = graph_installed_namespaces(sdk)
        assert before == frozenset({DEV}), "fixture: a dev-only graph"

        with pytest.raises(ValueError) as excinfo:
            sdk.update_knowledge(node["id"], **{prop: kind})

        assert pack_ns in str(excinfo.value)
        assert graph_installed_namespaces(sdk) == before

    def test_update_entity_batch_checks_every_kind_it_carries(self, sdk):
        """A single update can carry several mined keys; each must be refused.

        FAIL-ON: a gate that checks only the FIRST kind prop it sees (the props
        dict is unordered from the caller's point of view).
        REACHABLE: ``objectKind`` is approved-first in the payload and
        ``subjectKind`` is not, so a first-only check would pass.
        """
        _seed_install(sdk, DEV)
        node = sdk._create_object("update-door-batch", objectKind="other")
        before = graph_installed_namespaces(sdk)
        with pytest.raises(ValueError) as excinfo:
            sdk.update_knowledge(node["id"], objectKind="dev:epic",
                              subjectKind="marketing:persona")
        assert MARKETING in str(excinfo.value)
        assert graph_installed_namespaces(sdk) == before

    def test_update_point_still_writes_approved_and_general_kinds(self, sdk):
        """The non-vacuity control: the guard is not a blanket update ban.

        FAIL-ON: a fix that gates `update_point` on "any kind present".
        REACHABLE: ``dev:technicalDebt`` is a real declaration of the installed
        pack and ``statement`` is the general core kind, so both really are
        admissible — the refusal above is about membership, not spelling.
        """
        _seed_install(sdk, DEV)
        point = sdk._create_point("statement", "a keep-writable probe")
        sdk._update_point(point["id"], pointKind=DEV_POINT)
        sdk._update_point(point["id"], pointKind="statement")
        assert graph_installed_namespaces(sdk) == frozenset({DEV})

    def test_no_records_graph_keeps_updating_any_pack_kind(self, sdk):
        """#2714 indicator 3 at the UPDATE doors: no records ⇒ no gate.

        FAIL-ON: the update gate treats ``None`` (no records) as an empty set,
        which would break every pre-#318 / self-hosted graph.
        REACHABLE: the fixture genuinely has zero ``:PackInstall`` rows, and the
        post-condition reads the NODE's kind — ``graph_installed_namespaces``
        returns ``None`` on this branch whether or not the write landed, so
        asserting on it would be true by construction and could not catch a
        refusal (reported by the #5475 review of this diff).
        """
        assert graph_installed_namespaces(sdk) is None
        point = sdk._create_point("statement", "an ungated update probe")
        sdk._update_point(point["id"], pointKind=MARKETING_POINT)
        stored = sdk._get_point(point["id"])
        assert stored.get("pointKind") == MARKETING_POINT, (
            "the ungated (no-records) arm must actually WRITE, not merely "
            "avoid raising")
        assert graph_installed_namespaces(sdk) is None

    def test_historical_data_namespace_stays_writable_on_update(self, sdk):
        """#2714 indicator 2 at the UPDATE doors — old data must stay updatable.

        The gate checks membership in the RESOLVED set (records ∪ data), so a
        namespace the graph's own data already carries is IN the set even
        though no ``:PackInstall`` record names it. Without this, a fix could
        quietly regress into "records only" and make historical rows
        un-updatable — the regression #2714 indicator 2 exists to prevent.

        FAIL-ON: the update gate reads the RECORDS (the ``:PackInstall`` rows)
        only.
        REACHABLE: the marketingrow is a real node in the same graph the
        resolver scans, and the seeded record is ``dev`` only (asserted).
        """
        _seed_install(sdk, DEV)
        sdk._get_proj().g.query(
            "MERGE (n:Object {id: 'l7-update-historical'}) "
            f"SET n.objectKind = '{MARKETING_OBJECT}'")
        assert graph_installed_namespaces(sdk) == frozenset({DEV, MARKETING})
        point = sdk._create_point("statement", "a historical-namespace probe")
        sdk._update_point(point["id"], pointKind=MARKETING_POINT)
        node = sdk._create_object("historical-namespace object",
                                 objectKind="other")
        sdk.update_knowledge(node["id"], objectKind=MARKETING_OBJECT)
        assert sdk._get_point(point["id"]).get("pointKind") == MARKETING_POINT


class TestJournalSeamRefusesUnapprovedPacks5475:
    """#8982: ``EventAPI`` is the journal-first write seam for every pipeline."""

    def test_add_point_refuses_and_appends_nothing(self, sdk, tmp_path):
        """The refusal must land BEFORE the journal append (the commit point).

        FAIL-ON (measured at HEAD): the point is accepted, the journal grows,
        and the set goes ``['dev']`` → ``['dev','marketing']``.
        REACHABLE: the graph is genuinely gated to ``dev`` and the kind is a
        real marketing declaration.
        """
        _seed_install(sdk, DEV)
        api = _event_api(sdk, tmp_path)
        before = graph_installed_namespaces(sdk)
        assert before == frozenset({DEV}), "fixture: a dev-only graph"
        committed = _journal_types_event_api(api)

        with pytest.raises(ValueError) as excinfo:
            api.add_point("a journal seam probe", {"run_id": "r1"},
                          pointKind=MARKETING_POINT)

        assert MARKETING in str(excinfo.value)
        assert _journal_types_event_api(api) == committed, (
            "the refusal must precede the journal append: a committed-then-"
            "refused record is replay-faithful and widens on the next rebuild")
        assert graph_installed_namespaces(sdk) == before

    @pytest.mark.parametrize("door,call,pack_ns", [
        ("add_object", lambda api: api.add_object("journal object",
                                                  "marketing:campaign"), MARKETING),
        ("add_subject", lambda api: api.add_subject("journal subject",
                                                    "marketing:persona"), MARKETING),
        ("add_document", lambda api: api.add_document(
            "a contract", "a contract title",
            document_kind="legal:contract"), "legal"),
        ("add_event", lambda api: api.add_event("ev-1",
                                                "agent-ops:ruleRevised"), "agent-ops"),
        # add_point's kind rides the ``fields`` passthrough, so it is the one
        # door whose spelling is the SDK's (camelCase) rather than snake_case.
        ("add_point", lambda api: api.add_point(
            "a journal probe", {"run_id": "r1"},
            pointKind="marketing:contentPerformance"), MARKETING),
    ])
    def test_entity_doors_refuse_an_unapproved_namespace(
            self, sdk, tmp_path, door, call, pack_ns):
        """Every ``EventAPI`` entity door funnels through ``_emit``.

        The payload spellings DIFFER per door (``object_kind``/``subject_kind``
        are snake_case, ``eventKind`` is camelCase — the projection normalizes
        each to the same node property), which is exactly why a gate keyed on
        one spelling would be bypassable by the other.
        """
        _seed_install(sdk, DEV)
        api = _event_api(sdk, tmp_path)
        before = graph_installed_namespaces(sdk)
        committed = _journal_types_event_api(api)

        with pytest.raises(ValueError) as excinfo:
            call(api)

        assert pack_ns in str(excinfo.value), door
        assert _journal_types_event_api(api) == committed
        assert graph_installed_namespaces(sdk) == before

    def test_uses_item_kind_is_refused(self, sdk, tmp_path):
        """``uses[].kind`` becomes an ``:Object`` stub's ``objectKind``.

        The event fold MERGEs one Object per use item with
        ``objectKind = item['kind']``, so the leg widens the set without the
        door naming it as a kind at all (the same leg #8988 had to close on
        ``create_event``).
        """
        _seed_install(sdk, DEV)
        api = _event_api(sdk, tmp_path)
        before = graph_installed_namespaces(sdk)
        with pytest.raises(ValueError) as excinfo:
            api.add_event("ev-uses", "occurrence",
                          uses=[{"name": "stub", "kind": MARKETING_OBJECT}])
        assert MARKETING in str(excinfo.value), (
            "the refusal must NAME the pack, not merely raise (a differently "
            "broken gate would satisfy a bare raises())")
        assert graph_installed_namespaces(sdk) == before

    def test_approved_and_general_kinds_still_write(self, sdk, tmp_path):
        """The non-vacuity control for the journal seam.

        FAIL-ON: a gate that refuses the whole seam once any pack record exists
        (the ingest, mining and extractor lanes all write through it).
        REACHABLE: ``dev`` is installed and ``statement`` names no pack.
        """
        _seed_install(sdk, DEV)
        api = _event_api(sdk, tmp_path)
        api.add_point("an approved journal probe", {"run_id": "r1"},
                      pointKind=DEV_POINT)
        api.add_point("a general journal probe", {"run_id": "r1"},
                      pointKind="statement")
        api.add_object("approved journal object", "dev:epic")
        assert graph_installed_namespaces(sdk) == frozenset({DEV})

    def test_no_records_graph_keeps_writing_any_pack_kind(self, sdk, tmp_path):
        """#2714 indicator 3 at the journal seam.

        FAIL-ON: ``None`` (no records) read as an empty approval set.
        REACHABLE: zero ``:PackInstall`` rows, asserted — and the POST-CONDITION
        reads the FOLDED NODE's kind, because ``graph_installed_namespaces``
        returns ``None`` on this branch whether or not the write landed, so
        asserting on it would be true by construction (reported by the #5475
        review for the twin of this test).
        """
        assert graph_installed_namespaces(sdk) is None
        api = _event_api(sdk, tmp_path)
        api.add_object("ungated journal object", MARKETING_OBJECT)
        assert graph_installed_namespaces(sdk) is None
        rows = sdk._get_proj().g.query(
            "MATCH (o:Object) WHERE o.objectKind = $k RETURN o.id",
            params={"k": MARKETING_OBJECT}).result_set
        assert rows, "the ungated (no-records) arm must actually WRITE"

    def test_projection_less_lane_still_journals(self, tmp_path):
        """A ``projection=None`` lane has no graph to widen — it must not raise.

        ``EventAPI`` is constructed projection-less ONLY by the two demo sites
        (``__main__``'s demo subcommand and ``m0.py``'s fold demo) — no
        production lane does, and ``ingest``/``docs_miner``/``mining``/``sdk``
        all pass a projection. The gate has no graph handle there, so it
        abstains rather than inventing an approval set.
        """
        from tortoise.api import EventAPI
        from tortoise.log import EventLog
        api = EventAPI(EventLog(str(tmp_path / "projectionless.jsonl")),
                       initiated_by="extractor")
        api.add_object("projectionless object", MARKETING_OBJECT)
        assert "ObjectRegistered" in _journal_types_event_api(api)


class TestApprovalSetOfAGraphHandle5475:
    """``EventAPI`` has a projection, not an SDK — the read core must serve both.

    ``resolved_pack_set`` took an SDK only, so a seam holding a bare graph had
    no way to ask the ONE question this whole issue is about. The graph-level
    reader is that question; it must answer IDENTICALLY to the SDK one, or the
    two surfaces could disagree about a graph's own approval set.
    """

    def test_graph_reader_agrees_with_the_sdk_reader(self, sdk):
        _seed_install(sdk, DEV)
        sdk._get_proj().g.query(
            "MERGE (n:Object {id: 'graph-reader-historical'}) "
            f"SET n.objectKind = '{MARKETING_OBJECT}'")
        from tortoise.pack_state import graph_approval_namespaces
        assert graph_approval_namespaces(sdk._get_proj().g) == (
            graph_installed_namespaces(sdk))
        assert graph_installed_namespaces(sdk) == frozenset({DEV, MARKETING})

    def test_graph_reader_keeps_the_no_records_none(self, sdk):
        from tortoise.pack_state import graph_approval_namespaces
        assert graph_approval_namespaces(sdk._get_proj().g) is None


class TestRecordBuildingSeamsRefuseUnapprovedPacks5475:
    """The other live doors that build a RECORD and then journal-then-fold.

    They bypass the create funnels by construction (a caller hands a fully
    built record, or frontmatter supplies the kind), so closing the funnels
    alone left them as widening paths. Each is gated on the record in the
    record's OWN spelling — ``object_kind``/``document_kind`` here, not the
    ``objectKind`` the SDK keywords use — because the projection persists both
    spellings onto the same node property.
    """

    def test_apply_and_journal_refuses_before_the_append(self, sdk):
        """``_apply_and_journal`` is the live door for a PRE-BUILT record.

        FAIL-ON (measured on this seam's class at HEAD): the record is
        appended, folded, and the approval set goes ``['dev']`` →
        ``['dev','marketing']``.
        REACHABLE: the record names a real marketing kind and the graph is
        genuinely gated to ``dev``.
        """
        _seed_install(sdk, DEV)
        before = graph_installed_namespaces(sdk)
        assert before == frozenset({DEV}), "fixture: a dev-only graph"
        with pytest.raises(ValueError) as excinfo:
            sdk._apply_and_journal(sdk._get_proj(), {
                "type": "ObjectRegistered",
                "id": "record-door-object",
                "name": "record door",
                "object_kind": MARKETING_OBJECT,
            })
        assert MARKETING in str(excinfo.value)
        assert graph_installed_namespaces(sdk) == before
        assert sdk._get_proj().g.query(
            "MATCH (o:Object) WHERE o.id = 'record-door-object' "
            "RETURN o.id").result_set == [], "a refused record must not fold"

    def test_apply_and_journal_still_writes_an_approved_record(self, sdk):
        """The control: an approved record still lands (journal + fold).

        FAIL-ON: a gate that refuses every pre-built record once pack records
        exist — the indexer's provenance writes would stop.
        REACHABLE: ``dev`` is installed, so the same shape is admitted.
        """
        _seed_install(sdk, DEV)
        sdk._apply_and_journal(sdk._get_proj(), {
            "type": "ObjectRegistered",
            "id": "record-door-approved",
            "name": "approved record",
            "object_kind": "dev:epic",
        })
        assert graph_installed_namespaces(sdk) == frozenset({DEV})

    def test_apply_and_journal_gates_the_TARGET_graph_not_the_sdk(self, sdk,
                                                                 tmp_path):
        """The gate must read the approval set of the graph the record lands in.

        ``_apply_and_journal(proj, record)`` takes the projection as an
        ARGUMENT, so the caller — not ``self`` — decides which graph is
        written. A gate that resolved ``self``'s set would admit a namespace
        into a graph that never approved it (and refuse a legitimate write the
        other way round), which is the widening #5475 exists to close, moved
        one argument to the right. Latent today (every caller passes its own
        projection), so it is pinned at the seam instead of left to be
        discovered by the first caller that does not.

        FAIL-ON (measured): with the gate reading ``self``'s set, a
        ``marketing``-approved SDK writes ``marketing:campaign`` into a
        ``dev``-only graph, whose approval set then holds ``marketing`` too.
        REACHABLE: both graphs are real projections on the same embedded DB,
        the ``self`` SDK genuinely has ``marketing`` approved, and the target
        genuinely does not — so the two reads disagree, which is the only way
        this test can fail.
        """
        _seed_install(sdk, DEV)
        _seed_install(sdk, MARKETING)
        target = TortoiseSDK(
            db_path=str(tmp_path / "l7-vocab-gating.db"),
            namespace=f"test_l7_vocab_{uuid.uuid4().hex[:8]}")
        _seed_install(target, DEV)
        target_g = target._get_proj().g
        self_set = graph_installed_namespaces(sdk)
        assert self_set == frozenset({DEV, MARKETING}), "fixture: self admits it"
        assert graph_installed_namespaces(target) == frozenset({DEV}), (
            "fixture: the WRITE TARGET does not")
        with pytest.raises(ValueError) as excinfo:
            sdk._apply_and_journal(target._get_proj(), {
                "type": "ObjectRegistered",
                "id": "target-graph-object",
                "name": "target graph object",
                "object_kind": MARKETING_OBJECT,
            })
        assert MARKETING in str(excinfo.value)
        assert graph_installed_namespaces(target) == frozenset({DEV}), (
            "a refused record must not widen the TARGET graph's approval set")
        assert target_g.query(
            "MATCH (o:Object) WHERE o.id = 'target-graph-object' "
            "RETURN o.id").result_set == [], "a refused record must not fold"

    def test_doc_write_refuses_a_frontmatter_kind(self, sdk, tmp_path):
        """``_doc_write`` takes ``document_kind`` from the file's FRONTMATTER.

        That is a caller-controlled value on the indexing path, and
        ``documentKind`` is one of the mined properties, so indexing a file
        that says ``type: legal:contract`` installed the ``legal`` pack.

        FAIL-ON: the doc is written and ``legal`` joins the approval set.
        REACHABLE: ``legal`` is a real catalog namespace absent from the
        seeded records.
        """
        _seed_install(sdk, DEV)
        before = graph_installed_namespaces(sdk)
        doc = tmp_path / "a-contract.md"
        doc.write_text("# A contract\n")
        with pytest.raises(ValueError) as excinfo:
            sdk._doc_write({"type": "legal:contract"}, "doc-legal", "A contract",
                           doc, None)
        assert "legal" in str(excinfo.value)
        assert graph_installed_namespaces(sdk) == before

    def test_mining_own_envelope_is_gated(self, sdk, tmp_path):
        """``mining`` builds its own nested envelope, bypassing ``_emit``.

        FAIL-ON: the record is appended (nested ``event.eventKind``) and
        ``agent-ops`` joins the approval set.
        REACHABLE: ``agent-ops:ruleRevised`` is a real catalog event kind.
        """
        from tortoise.mining import ConversationMiner
        _seed_install(sdk, DEV)
        api = _event_api(sdk, tmp_path, "mining")
        committed = _journal_types_event_api(api)
        with pytest.raises(ValueError) as excinfo:
            ConversationMiner._emit_event(api, {
                "eventId": "mining-event-1",
                "eventKind": "agent-ops:ruleRevised",
                "subject": "probe",
            })
        assert "agent-ops" in str(excinfo.value)
        assert _journal_types_event_api(api) == committed
        assert graph_installed_namespaces(sdk) == frozenset({DEV})


class TestSecondWritersOfAKindProperty5475:
    """A gated DOOR is not the same as a gated PROPERTY.

    ``create_source`` is gated at the entity funnel, but the property it writes
    (``sourceKind``) has a SECOND writer — ``link_source_to_entity`` — which
    auto-mints the ``:Source`` itself. Closing the door and leaving the second
    writer open is the same class of gap as gating creates and not updates, one
    property over: measured on a ``dev``-only graph,
    ``link_source_to_entity(url, id, 'Object', source_kind='marketing:campaign')``
    left ``['dev','marketing']`` (reported by the review of this diff).
    """

    def test_link_source_to_entity_refuses_an_unapproved_namespace(self, sdk):
        """The auto-created ``:Source`` must not install a pack either.

        FAIL-ON (measured pre-fix): the link is created, the Source is minted
        with the caller's ``sourceKind``, and the set goes ``['dev']`` →
        ``['dev','marketing']``.
        REACHABLE: the graph is genuinely gated to ``dev`` and the url is new,
        so the ``ON CREATE`` branch really mints the node.
        """
        _seed_install(sdk, DEV)
        target = sdk._create_object("link target", objectKind="other")
        before = graph_installed_namespaces(sdk)
        assert before == frozenset({DEV}), "fixture: a dev-only graph"

        with pytest.raises(ValueError) as excinfo:
            sdk._link_source_to_entity(
                "https://example.test/a-source", target["id"], "Object",
                source_kind=MARKETING_OBJECT)

        assert MARKETING in str(excinfo.value)
        assert graph_installed_namespaces(sdk) == before
        assert sdk._get_proj().g.query(
            "MATCH (s:Source) WHERE s.url = 'https://example.test/a-source' "
            "RETURN s.url").result_set == [], (
            "a refused link must not have minted the Source")

    def test_link_source_to_entity_still_links_an_approved_kind(self, sdk):
        """The control: an approved or bare ``sourceKind`` still links.

        FAIL-ON: a gate that refuses every ``link_source_to_entity`` call once
        pack records exist (the ingest/corpus paths call it constantly with the
        default ``'document'``).
        REACHABLE: ``dev`` is installed, and the default ``document`` names no
        pack — both real call shapes are exercised.
        """
        _seed_install(sdk, DEV)
        target = sdk._create_object("link target 2", objectKind="other")
        sdk._link_source_to_entity("https://example.test/bare-kind", target["id"],
                                  "Object")  # default source_kind="document"
        sdk._link_source_to_entity("https://example.test/dev-kind", target["id"],
                                  "Object", source_kind="dev:epic")
        assert graph_installed_namespaces(sdk) == frozenset({DEV})


class TestReplayIsDeliberatelyUngated5475:
    """#8982's second acceptance half — the REPLAY boundary is stated AND pinned.

    Refusing at ``rebuild_all`` would make a committed record unfoldable, which
    is strictly worse than the widening it prevents: the journal is the truth.
    So replay MUST stay ungated, and this pins it.

    ⛔ WHAT IT DOES NOT COVER, measured during the #5475 review round: a gate
    added inside the FOLD that reads the graph at fold time would ALSO pass this
    test, because ``rebuild_all`` wipes the graph before replay and restores
    the ``:PackInstall`` config from the sidecar AFTER it — so at fold time the
    approval set is empty and such a gate abstains for EVERY record. It does
    catch the other natural variant (a fold gate fed a captured PRE-WIPE set),
    which was verified by patching one in. Closing the fold-time variant needs a
    test that installs a pack mid-replay, which the current rebuild shape cannot
    express; that residual is written down here rather than implied away.
    """

    def test_rebuild_reproduces_an_unapproved_namespace_without_refusing(
            self, sdk, tmp_path):
        """A legacy journal record naming an unapproved pack must reproduce.

        The record is written STRAIGHT to the journal (``log.append``),
        bypassing ``EventAPI._emit`` — that is exactly what a journal written
        before this gate existed looks like, and what a projection-less lane
        produces today.

        FAIL-ON: a replay path that consults an approval set (a pre-wipe
        capture, or a caller-supplied one) raises instead of reproducing — the
        graph comes back missing a record the journal holds. See the class
        docstring for the variant this pin cannot catch.
        REACHABLE: the graph is genuinely gated to ``dev`` (asserted) and the
        record genuinely names ``marketing``, so a replay that consulted that
        set WOULD refuse — the assertion is not vacuous.
        """
        import json

        from tortoise.log import EventLog

        _seed_install(sdk, DEV)
        assert graph_installed_namespaces(sdk) == frozenset({DEV})
        log_path = tmp_path / "legacy.jsonl"
        log = EventLog(str(log_path))
        record = {
            "event_id": "legacy-1",
            "ts": "2026-01-01T00:00:00Z",
            "type": "ObjectRegistered",
            "initiated_by": "extractor",
            "id": "legacy-object-1",
            "name": "a legacy object",
            "object_kind": MARKETING_OBJECT,
            "createdAt": "2026-01-01T00:00:00Z",
        }
        log.append(record)
        assert json.loads(log_path.read_text().splitlines()[0])["id"] == (
            "legacy-object-1")

        sdk._get_proj().rebuild_all(str(tmp_path), confirm_destructive=True)

        rows = sdk._get_proj().g.query(
            "MATCH (o:Object) WHERE o.id = 'legacy-object-1' "
            "RETURN o.objectKind").result_set
        assert rows and rows[0][0] == MARKETING_OBJECT, (
            "the rebuilder must reproduce a journal record the live gate would "
            "have refused — refusing here would lose a committed write")
        # …and that replay is what can widen the set, which is why the write
        # doors refuse BEFORE the append rather than after.
        assert MARKETING in (graph_installed_namespaces(sdk) or frozenset())


class TestIngestCorpusEventKind5475:
    """``ingest_corpus(eventKind=...)`` is caller-supplied and writes RAW Cypher.

    It never meets a gated seam (``MERGE … SET e += $props``), so it was one
    more way to install a pack from a public SDK method — reported by the review
    of this change with the measurement
    ``ingest_corpus(dir, eventKind='marketing:meeting')`` on a ``dev``-only
    graph leaving ``['dev','marketing']``.
    """

    def test_ingest_corpus_refuses_an_unapproved_event_kind(self, sdk, tmp_path):
        """FAIL-ON (measured pre-fix): accepted, and the set widens.

        REACHABLE: the graph is gated to ``dev`` and the kind is a real
        marketing event kind, so the widening was observable.
        """
        _seed_install(sdk, DEV)
        corpus = tmp_path / "corpus"
        corpus.mkdir()
        (corpus / "a.md").write_text("# a session\n\nbody\n")
        before = graph_installed_namespaces(sdk)
        with pytest.raises(ValueError) as excinfo:
            sdk._ingest_corpus(str(corpus), eventKind=MARKETING_OBJECT)
        assert MARKETING in str(excinfo.value)
        assert graph_installed_namespaces(sdk) == before

    def test_scope_note_no_longer_lists_this_closed_seam_as_ungated(self):
        """The ``compile_vocab`` map must not name a seam this PR CLOSED.

        ``compile_vocab``'s docstring carries the authoritative "what is still
        open" map — it is what a later lane reads to decide whether a write
        path needs work, and the PR body leans on it for the same reason. The
        paragraph this test pins listed ``sdk.ingest_corpus(eventKind=...)``'s
        raw ``SET e += $props`` among the writers that "never meet a door at
        all"; this PR gated that argument BEFORE the raw write, so the map had
        to drop the clause and say what is really left on that method.

        FAIL-ON: the sentence still names ``ingest_corpus(eventKind=...)`` as
        ungated — the state at ``origin/main`` and at this PR's first head. A
        lane reading it re-investigates landed work, or files a duplicate of
        #9068 against it.
        REACHABLE: the seam really IS gated (the refusal above is the
        evidence), so "not listed as ungated" is true rather than convenient,
        and the paragraph is still present and still names the writers that
        genuinely never meet a door (``pipeline.py``,
        ``migrate_kinds.py``/``retype.py``) — while the connector folds, which
        #9068 GATED, are no longer listed as ungated.
        """
        doc = compile_vocab.__doc__ or ""
        marker = "never meets a door at all"
        assert marker in doc, (
            "the ungated-writers map must still exist — deleting it would make "
            "'not listed as ungated' vacuous rather than true")
        ungated = doc.split(marker, 1)[1].split("This function still gates", 1)[0]
        assert "ingest_corpus(eventKind" not in ungated, (
            "``ingest_corpus``'s eventKind is gated before the raw write, so "
            "the scope note may not list it as a writer that never meets a door")
        # #9068 gated the connector folds (`github`/`linear`/`slack`, ingest and
        # both webhook arms). That is a statement about the CONNECTORS' call
        # sites, NOT about the projection seam, so the map must drop the
        # connector clause while KEEPING the seam itself named: the projection's
        # own sinks still widen the set on a direct call (measured, XFAIL-pinned,
        # and stated in `docs/EXPANSION_PACKS.md`). A note that drops the sink is
        # how "the connector folds are gated" comes to be read as "the seam is
        # closed".
        #
        # Keyed on the connector NAMES, not on the old note's phrasing: a
        # phrase-keyed assertion let any other wording re-list them.
        for connector in ("github", "linear", "slack"):
            assert connector not in ungated, (
                f"the `{connector}` fold is gated before the first `apply` "
                "(#9068), so the scope note may not list it as a writer that "
                "never meets a door")
        # The sink must stay named, and named by its MEASUREMENT rather than by
        # the shape: `link_source_to_entity` has no `_journal_backed` check, so
        # it is open on both shapes and a "journal-less" framing understates it.
        assert "link_source_to_entity" in ungated and "sourceKind" in ungated, (
            "the projection's OWN sinks still widen the approval set on a "
            "direct call (`FalkorProjection.apply` when `_journal_backed` is "
            "false, `link_source_to_entity`'s `sourceKind` on BOTH shapes) — "
            "the gate is per CONNECTOR CALL SITE, not at the seam — so the "
            "scope note must keep naming them as writers that never meet a door")
        # ...and it must state the SECOND sink's exposure, because the narrow
        # "journal-less" framing is the one that got this note wrong: a fixer
        # mirroring `apply`'s `if not _journal_backed: refuse` leaves the
        # journal-backed half open while every literal above still passes.
        # Matched on a WHITESPACE-NORMALISED copy: the docstring wraps at 79
        # columns, so a literal spanning a line break is not a substring of the
        # raw text (this assertion red-ed on its first run for exactly that
        # reason, against a note that already said "both shapes").
        flat = " ".join(ungated.split())
        assert "both shapes" in flat, (
            "`link_source_to_entity` has no `_journal_backed` check at all, so "
            "it widens on both shapes — a note that scopes it to a journal-less "
            "projection understates the gap and sends the next fix after the "
            "wrong half")
        assert "NOT closed" in ungated, (
            "the scope note must say plainly that these gaps are not closed — "
            "a sink named under an implied closure is what a lane acts on next")
        for still_ungated in ("pipeline.py", "migrate_kinds.py", "retype.py"):
            assert still_ungated in ungated, (
                f"{still_ungated} is genuinely ungated and must stay named — "
                "a scope note that drops the real residuals is the same defect "
                "in the other direction")
