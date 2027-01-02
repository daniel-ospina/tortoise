"""#16871 — core:risk promotion and composable finance/gtm domain packs.

Behaviour-level coverage for Track C #3/#4:
- `core:budget` remains in `core:objectTypes` (preserved in Core).
- `core:risk` is a core:objectTypes concept directly under core:Object, and
  `dev:risk` stays a backward-compatible read alias with no duplicate concept.
- `packs/finance/manifest.yaml` and `packs/gtm/manifest.yaml` load cleanly via
  the pack registry, with their concepts and relations wired as declared.
- No managed-provider names or hardcoded "CRM" appear in the new pack manifests.
"""

from __future__ import annotations

import re
from pathlib import Path

from tortoise.pack_registry import PackRegistry, default_packs_dir
from tortoise.skos_kind_resolver import SCHEME_IDS, resolve_kind_concept_id
from tortoise.skos_type_seeder import build_type_scheme_seed_events
from tortoise.value_extractor import _clear_kind_spec_cache, compile_kind_index_spec

REPO_ROOT = Path(__file__).resolve().parent.parent
PACKS_DIR = REPO_ROOT / "packs"


def _registry() -> PackRegistry:
    reg = PackRegistry(default_packs_dir())
    loaded = reg.load_all()
    assert loaded == 9, reg.errors
    assert reg.errors == {}, reg.errors
    assert reg.unresolved_refs == {}, reg.unresolved_refs
    return reg


def test_core_budget_and_core_risk_resolve_under_core_object_with_dev_risk_alias():
    reg = _registry()
    cache = reg.concept_cache
    obj_scheme = SCHEME_IDS["core:objectTypes"]

    # core:budget is preserved in Core, directly under core:Object.
    budget = cache.get_concept(cache.resolve_by_label("core:budget", scheme_id=obj_scheme)[0].id)
    assert budget is not None and budget.status == "live"
    obj_id = cache.resolve_by_label("core:Object", scheme_id=obj_scheme)[0].id
    assert obj_id in cache._broader.get(budget.id, ())

    # core:risk is promoted directly under core:Object, with dev:risk as a read alias.
    risk_hits = cache.resolve_by_label("core:risk", scheme_id=obj_scheme)
    assert risk_hits and risk_hits[0].slug == "core:risk"
    risk = cache.get_concept(risk_hits[0].id)
    assert risk is not None and risk.status == "live"
    assert obj_id in cache._broader.get(risk.id, ())
    assert "dev:risk" in risk.alt_labels
    assert cache.get_concept(risk.id) is not None
    # The retired pack spelling is not a second Concept (zero collision).
    dev_risk_slug_hits = [
        c for c in cache._concepts.values() if c.slug == "dev:risk"
    ]
    assert dev_risk_slug_hits == []
    assert resolve_kind_concept_id("dev:risk", table="object") == risk.id
    assert resolve_kind_concept_id("core:risk", table="object") == risk.id
    assert resolve_kind_concept_id("risk", table="object") == risk.id

    # Read paths treat risk / core:risk / dev:risk as one compatible kind.
    read_bare = set(reg.read_filter_kinds("risk"))
    read_core = set(reg.read_filter_kinds("core:risk"))
    read_dev = set(reg.read_filter_kinds("dev:risk"))
    assert read_bare == read_core == read_dev
    assert {"risk", "core:risk", "dev:risk"} <= read_bare
    assert {"core:risk", "core:Object"} <= set(reg.expand_kind("dev:risk"))

    # The dev pack no longer owns risk; the alias is supplied by Core.
    dev = reg.get_pack("dev")
    assert dev is not None
    assert "risk" not in dev.object_kinds
    assert "risk" not in dev.kind_defs

    # The extractor write gate admits core:risk (and its alias) so a
    # classifier-assigned risk is not repaired to core:other.
    from tortoise import extractor_v2 as v2

    master = v2.build_master_list()
    forms = {f.lower() for f in v2._object_kind_forms(master)}
    assert {"risk", "core:risk", "dev:risk"} <= forms
    assert "core:risk" in v2.master_kind_forms(master)
    assert v2._minted_kind_report(
        {"entities": [{"name": "Delivery risk", "kind": "core:risk"}]},
        master,
    ) == []


def test_finance_and_gtm_packs_compile_and_load_with_their_concepts_and_relations():
    reg = _registry()
    cache = reg.concept_cache
    obj_scheme = SCHEME_IDS["core:objectTypes"]

    finance = reg.get_pack("finance")
    gtm = reg.get_pack("gtm")
    assert finance is not None and gtm is not None
    assert finance.tier == "free" and gtm.tier == "free"

    revenue = cache.resolve_by_label("finance:revenueStream", scheme_id=obj_scheme)
    assert revenue and revenue[0].slug == "finance:revenueStream"
    obj_id = cache.resolve_by_label("core:Object", scheme_id=obj_scheme)[0].id
    assert obj_id in cache._broader.get(revenue[0].id, ())
    assert obj_id in cache._broader.get(
        cache.resolve_by_label("core:risk", scheme_id=obj_scheme)[0].id, ()
    )

    deal = cache.resolve_by_label("gtm:deal", scheme_id=obj_scheme)
    assert deal and deal[0].slug == "gtm:deal"
    agreement = cache.resolve_by_label("core:agreement", scheme_id=obj_scheme)[0]
    assert agreement.id in cache._broader.get(deal[0].id, ())

    icp = cache.resolve_by_label("gtm:icp", scheme_id=obj_scheme)
    assert icp and icp[0].slug == "gtm:icp"
    segment = cache.resolve_by_label("product-strategy:customerSegment", scheme_id=obj_scheme)[0]
    assert segment.id in cache._broader.get(icp[0].id, ())

    finance_relations = {
        (r["predicate"], r["fromKind"], r["toKind"]) for r in finance.relations
    }
    assert ("measuredBy", "finance:revenueStream", "core:indicator") in finance_relations
    assert ("hasTarget", "finance:revenueStream", "core:target") in finance_relations
    assert gtm.relations, "gtm pack declares its deal relation"

    # Seed events carry the new concepts and their broader links.
    events = build_type_scheme_seed_events(packs_dir=PACKS_DIR)
    created = {e.get("slug") for e in events if e.get("type") == "ConceptCreated"}
    assert {"core:risk", "finance:revenueStream", "gtm:deal", "gtm:icp"} <= created

    # The classifier candidate set carries core:risk and the new pack kinds.
    _clear_kind_spec_cache()
    spec = compile_kind_index_spec(PACKS_DIR)
    assert spec["core:risk"]["section"] == "objects"
    assert spec["finance:revenueStream"]["section"] == "objects"
    assert spec["gtm:deal"]["section"] == "objects"
    assert spec["gtm:icp"]["section"] == "objects"


def test_new_pack_manifests_carry_no_vendor_names_or_crm():
    banned = re.compile(
        r"\b(stripe|attio|posthog|salesforce|hubspot|pipedrive|intercom|"
        r"zendesk|shopify|braintree|adyen|paypal|marketo|zoho|crm)\b",
        re.IGNORECASE,
    )
    for pack_dir in ("finance", "gtm"):
        text = (PACKS_DIR / pack_dir / "manifest.yaml").read_text(encoding="utf-8")
        # The manifest itself is the contract; no hidden match in prose either.
        assert not banned.search(text), (
            f"packs/{pack_dir}/manifest.yaml names a managed provider or CRM"
        )


def test_core_risk_and_budget_owned_in_domain_loader_owner_axes_and_retype():
    from tortoise import domain_loader, pack_registry, retype

    obj_known = domain_loader.known_kinds("objectKind")
    assert "risk" in obj_known
    assert "budget" in obj_known
    assert domain_loader.kind_is_known("risk", "objectKind")
    assert domain_loader.kind_is_known("core:risk", "objectKind")
    assert domain_loader.kind_is_known("budget", "objectKind")

    assert "objectKinds" in pack_registry.canonical_kind_axes("risk")
    assert "objectKinds" in pack_registry.canonical_kind_axes("budget")

    retype_obj = retype.kind_vocab()["Object"]
    assert "risk" in retype_obj
    assert "budget" in retype_obj


def test_promoted_core_risk_is_offered_and_trigger_rows_do_not_steal_other_stories():
    """The promotion must not remove risk from the extractor vocabulary, and the
    new finance/gtm trigger rows must not match ordinary prose (substring match
    suppresses the all-packs fallback and drops every other pack's kinds)."""
    from tortoise import extractor_v2 as v2
    from tortoise.domain_loader import kind_is_known
    from tortoise.value_extractor import compile_kind_index_spec

    # The core:objectTypes write-gate / read-layer bucket carries the promoted kind.
    assert kind_is_known("core:risk", "objectKind") is True
    assert kind_is_known("budget", "objectKind") is True

    # The flag-off S2 master (not only the classifier index) offers core:risk.
    master = v2.build_master_list()
    assert "core:risk" in master["objects"], list(master["objects"])
    assert "core:risk" in v2.render_s2_prompt(master, core_only=False)
    _clear_kind_spec_cache()
    assert "core:risk" in compile_kind_index_spec(PACKS_DIR)

    pack_kinds = master["pack_kinds"]
    # Ordinary stories that match another pack must not be captured by finance/gtm.
    for story in (
        "The CI pipeline failed overnight — deploy the fix",
        "A marginal improvement in latency after the sprint deploy",
        "The ideal solution is to refactor and test the fix",
        "The quotation listed a unit price; deploy the change",
        "Deploy the pricing page copy rewrite",
        "Fix the test after the weather forecast",
        "The weather forecast predicted rain during the deploy",
        "The wholesale report was filed before the sprint",
        "The ideal size of the cache is 4 MB — deploy the fix",
        "We are at the ideal stage of the migration; run the test",
    ):
        hit = v2._select_pack_kinds(story, pack_kinds)
        assert "dev:issue" in hit, (story, list(hit))  # another pack genuinely matched
        assert not [k for k in hit if k.startswith(("finance:", "gtm:"))], (story, list(hit))


def test_compact_render_selects_granularity_by_the_matched_namespace():
    """A finance/gtm story gets its own granularity row plus its declared closure."""
    from tortoise import extractor_v2 as v2

    master = v2.build_master_list()
    finance_story = "Our revenue stream forecast missed the target"
    rendered = v2._render_master_compact(master, finance_story)
    headers = {
        line.split(" — ")[0].removeprefix("- ")
        for line in rendered.splitlines()
        if line.startswith("- ") and " — Durable:" in line
    }
    # dev, marketing, and pm are closure partners now that finance/product-strategy/
    # pm/dev bridges connect them; portfolio and venture are not.
    assert headers == {"finance", "gtm", "product-strategy", "dev", "marketing", "pm"}, headers
    assert "portfolio" not in headers and "venture" not in headers

    gtm_story = "The sales deal closed after the ideal customer profile review"
    gtm_rendered = v2._render_master_compact(master, gtm_story)
    gtm_headers = {
        line.split(" — ")[0].removeprefix("- ")
        for line in gtm_rendered.splitlines()
        if line.startswith("- ") and " — Durable:" in line
    }
    assert gtm_headers == {"finance", "gtm", "product-strategy", "dev", "marketing", "pm"}, gtm_headers

    # #16976's manifest bridges and cross-pack pm/dev bridges widened both stories
    # to the same six closure packs; namespace SELECTION is still distinguishable
    # by the pack kinds each story carries (finance does not pull gtm's ICP; gtm does).
    def _pack_kind_keys(rendered: str) -> set[str]:
        keys: set[str] = set()
        in_pack = False
        for line in rendered.splitlines():
            if line.strip() == "PACK KINDS":
                in_pack = True
                continue
            if in_pack:
                if not line.startswith("- "):
                    break
                keys.add(line[2:].split(" — ")[0])
        return keys

    finance_kinds = _pack_kind_keys(rendered)
    gtm_kinds = _pack_kind_keys(gtm_rendered)
    assert "finance:revenueStream" in finance_kinds, finance_kinds
    assert "gtm:icp" not in finance_kinds, finance_kinds
    assert {"gtm:deal", "gtm:icp"} <= gtm_kinds, gtm_kinds
    assert finance_kinds != gtm_kinds


def test_promoted_kind_keeps_legacy_rows_readable_and_extractor_vocab_wide():
    """Existing `dev:risk` rows stay readable (spelling + retired Concept id)
    and the legacy extractor admits the promoted core kinds (#16871 review)."""
    from tortoise import extractor
    from tortoise import extractor_v2 as v2
    from tortoise.entity_reads import kind_equivalents
    from tortoise.ids import deterministic_concept_id
    from tortoise.skos_kind_resolver import legacy_alias_concept_ids

    for requested in ("core:risk", "risk", "dev:risk"):
        eq = set(kind_equivalents(requested))
        assert {"core:risk", "risk", "dev:risk"} <= eq, (requested, eq)

    # Pre-promotion rows hold the retired `dev:risk` Concept id.
    old_cid = deterministic_concept_id("core:objectTypes", "dev:risk")
    for requested in ("core:risk", "risk", "dev:risk"):
        assert old_cid in legacy_alias_concept_ids(requested, table="object"), requested

    # The legacy Phase-2 extractor subset admits the promoted core Object kinds.
    assert {"risk", "budget"} <= extractor._OBJECT_KIND_VOCAB

    # `dev:risk` stays writable only when the dev pack is installed/ungated.
    from tortoise.extractor_v2 import _build_master_from_brief

    gated_forms = v2._object_kind_forms(
        _build_master_from_brief({}, installed_namespaces=frozenset({"dev:"})))
    assert "dev:risk" in gated_forms
    other_gate = v2._object_kind_forms(
        _build_master_from_brief({}, installed_namespaces=frozenset({"marketing:"})))
    assert "dev:risk" not in other_gate
    assert "core:risk" in other_gate


def test_compact_granularity_mirrors_gated_and_fallback_selection():
    """Granularity selection honours the installed-namespace gate and the
    all-packs fallback of `_select_pack_kinds`."""
    from tortoise import extractor_v2 as v2

    master = v2.build_master_list()
    gated_ns = {"product-strategy", "pm"}
    installed = frozenset(f"{ns}:" for ns in gated_ns)
    gated_master = dict(
        master,
        pack_kinds={k: v for k, v in master["pack_kinds"].items()
                    if k.split(":")[0] in gated_ns},
        pack_refs={k: v for k, v in master.get("pack_refs", {}).items()
                   if k.split(":")[0] in gated_ns},
        memory_granularity={k: v for k, v in master["memory_granularity"].items()
                            if k in gated_ns},
        _installed_namespaces=installed,
    )

    # A story matching an UNINSTALLED namespace falls back to the brief's own
    # kinds — its granularity rows must render too.
    gated_rendered = v2._render_master_compact(
        gated_master, "deploy the hotfix and fix the CI test failure")
    assert "- product-strategy — Durable:" in gated_rendered
    assert "- pm — Durable:" in gated_rendered

    # An unmatched story falls back to all pack kinds — so all rows render.
    unmatched = v2._render_master_compact(master, "lunch was fine")
    assert "- finance — Durable:" in unmatched
    assert "- dev — Durable:" in unmatched



def test_additional_core_object_kinds_work_in_guards_and_legacy_manifest_parents(tmp_path):
    """core:risk/core:budget agree across the core-kind helpers and legacy pack
    manifest validation (parent shape and subclassOf normalization)."""
    from tortoise.kind_guards import core_kind_names
    from tortoise.kind_layers import core_sections
    from tortoise.pack_registry import PackRegistry, normalize_concepts_ontology

    sections = core_sections()
    assert sections["core:risk"] == "objects"
    assert sections["core:budget"] == "objects"
    assert {"core:risk", "risk", "core:budget", "budget"} <= core_kind_names()

    normalized = normalize_concepts_ontology({
        "objectKinds": ["widget"],
        "kindDefs": {"widget": {"description": "A widget"}},
        "concepts": [{
            "slug": "demo:widget", "scheme": "core:objectTypes",
            "schemeRole": "kind", "prefLabel": "Widget",
            "broader": ["core:risk"],
        }],
    }, "demo")
    assert normalized["subclassOf"] == {"widget": "risk"}

    packs_dir = tmp_path / "packs"
    (packs_dir / "demo").mkdir(parents=True)
    (packs_dir / "demo" / "manifest.yaml").write_text("""namespace: demo
name: Demo
version: 0.1.0
tier: free
ontology:
  extends: core
  objectKinds:
  - widget
  kindDefs:
    widget:
      description: A widget
  subclassOf:
    widget: risk
""", encoding="utf-8")
    reg = PackRegistry(packs_dir)
    assert reg.load_all() == 1, reg.errors
    assert reg.errors == {}

def test_finance_pack_loads_as_a_core_only_composable_pack_and_dev_risk_is_retired(
        tmp_path):
    """Finance depends on nothing; and an upgrade retiring dev:risk supersedes
    the old Concept rather than leaving it live beside core:risk."""
    import shutil

    from tortoise.ids import deterministic_concept_id

    finance_only = tmp_path / "finance_only"
    (finance_only / "finance").mkdir(parents=True)
    shutil.copy(PACKS_DIR / "finance" / "manifest.yaml",
                finance_only / "finance" / "manifest.yaml")
    reg = PackRegistry(finance_only)
    assert reg.load_all() == 1, reg.errors
    assert reg.errors == {}

    from tortoise.concept_cache import ConceptCache
    from tortoise.projection import FalkorProjection
    from tortoise.skos_type_seeder import ensure_graph_type_schemes_seeded

    proj = FalkorProjection(str(tmp_path / "retire.db"), graph_name="test")
    try:
        obj_scheme = "core:objectTypes"
        scheme_id = SCHEME_IDS[obj_scheme]
        old_id = deterministic_concept_id(obj_scheme, "dev:risk")
        new_id = deterministic_concept_id(obj_scheme, "core:risk")
        budget_id = deterministic_concept_id(obj_scheme, "core:budget")

        # Full seed first: the graph probe must become idempotent.
        assert ensure_graph_type_schemes_seeded(proj) > 0
        assert ensure_graph_type_schemes_seeded(proj) == 0

        # Additive seeding never deletes edges, so an extra RELATED edge
        # between shipped concepts must not force repeated re-seeding.
        proj._exec_skos_cypher(
            proj.g,
            "MATCH (a:Concept {id:$a}), (b:Concept {id:$b}) "
            "MERGE (a)-[:RELATED]->(b)",
            {"a": new_id, "b": budget_id},
        )
        assert ensure_graph_type_schemes_seeded(proj) == 0

        # A stale non-null value where the expectation is None cannot be
        # cleared by ON MATCH coalesce, so the probe must ignore it.
        doc_id = next(
            ev["id"] for ev in build_type_scheme_seed_events()
            if ev.get("type") == "ConceptCreated" and ev.get("slug") == "core:Document"
        )
        proj._exec_skos_cypher(
            proj.g,
            "MATCH (c:Concept {id:$id}) SET c.definition = 'stale', "
            "c.scopeNote = 'stale'",
            {"id": doc_id},
        )
        assert ensure_graph_type_schemes_seeded(proj) == 0

        # A stale scheme field is detected and repaired by one re-seed.
        proj._exec_skos_cypher(
            proj.g,
            "MATCH (cs:ConceptScheme {id:$id}) SET cs.title = 'stale'",
            {"id": scheme_id},
        )
        assert ensure_graph_type_schemes_seeded(proj) > 0
        assert ensure_graph_type_schemes_seeded(proj) == 0
        title_rows = proj.g.ro_query(
            "MATCH (cs:ConceptScheme {id:$id}) RETURN cs.title",
            params={"id": scheme_id},
        ).result_set
        assert title_rows and title_rows[0][0] == "Object Types"

        # An upgraded graph still carrying a live dev:risk is re-seeded once
        # and the retired Concept ends superseded by core:risk.
        proj.apply({
            "type": "ConceptCreated", "id": old_id,
            "scheme_id": scheme_id, "scheme_role": "kind",
            "scheme_slug": obj_scheme, "slug": "dev:risk",
            "pref_label": "Risk", "status": "live", "origin": "pack",
        })
        assert ensure_graph_type_schemes_seeded(proj) > 0
        assert ensure_graph_type_schemes_seeded(proj) == 0
        cache = ConceptCache.load_from_graph(proj.g)
        old_rec = cache.get_concept(old_id)
        assert old_rec is not None and old_rec.status == "superseded"
        assert old_rec.superseded_by == new_id
        hits = cache.resolve_by_label("risk", scheme_id=scheme_id)
        assert hits and hits[0].id == new_id, [h.slug for h in hits]
    finally:
        proj.close()

def test_compact_granularity_with_triggerless_custom_namespace():
    """A trigger-less namespace is selected unconditionally (like pack kinds), so
    its granularity renders without falling back to every shipped pack's rows."""
    from tortoise import extractor_v2 as v2

    master = {
        "objects": {}, "subjects": {}, "points": {}, "events": {},
        "pack_kinds": {"acme:widget": "A widget", "dev:issue": "A tracked unit of work"},
        "pack_refs": {},
        "memory_granularity": {
            "acme": "Acme durable facts.",
            "dev": "Dev durable facts.",
            "finance": "Finance durable facts.",
        },
    }
    rendered = v2._render_master_compact(master, "lunch was fine")
    granularity = rendered.split("MEMORY GRANULARITY", 1)[1].split(
        "STATE-VALUE CARVE-OUT", 1)[0]
    rendered_keys = {
        line[2:].split(" — ", 1)[0]
        for line in granularity.splitlines() if line.startswith("- ")
    }
    assert rendered_keys == {"acme"}


def test_18054_funding_agreement_lifecycle_starter_finance_exactmatch_and_values(tmp_path):
    """#18054 — close the three fundingAgreement ontology pack gaps:
    1. Terminal non-awarded outcomes (`declined`/`lost`, `withdrawn`/`withdrawn`) on both packs.
    2. Starter `finance:fundingAgreement` works standalone without `venture`, with symmetric
       SKOS `exactMatch` from `venture:fundingAgreement` when both packs are loaded, plus
       declared `grantedBy`/`ownedBy`/`funds`/`addresses` relations.
    3. Both `money` (`committedAmount`) and non-cash `quantity` (`creditAllocation`) value
       fields are declared on `fundingAgreement` and rendered into extraction prompts.
    """
    import shutil

    from tortoise import extractor_v2 as v2

    # 1. Standalone starter finance pack (no venture pack installed) loads cleanly.
    starter_dir = tmp_path / "packs"
    starter_dir.mkdir()
    for pack_name in ("product-strategy", "finance"):
        shutil.copytree(PACKS_DIR / pack_name, starter_dir / pack_name)
    starter_reg = PackRegistry(starter_dir)
    assert starter_reg.load_all() == 2, starter_reg.errors
    assert starter_reg.errors == {}, starter_reg.errors
    assert starter_reg.unresolved_refs == {}, starter_reg.unresolved_refs
    fin_only = starter_reg.get_pack("finance")
    assert fin_only is not None
    assert "fundingAgreement" in fin_only.object_kinds
    fin_rels = {(r["predicate"], r["fromKind"], r["toKind"]) for r in fin_only.relations}
    assert {
        ("grantedBy", "finance:fundingAgreement", "Subject"),
        ("ownedBy", "finance:fundingAgreement", "Subject"),
        ("funds", "finance:fundingAgreement", "core:Project"),
        ("addresses", "finance:fundingAgreement", "core:goal"),
    } <= fin_rels

    # 2. Full catalog: symmetric exactMatch + venture relations + terminal outcomes.
    reg = _registry()
    assert "finance:fundingAgreement" in reg.expand_kind("venture:fundingAgreement")
    assert "venture:fundingAgreement" in reg.expand_kind("finance:fundingAgreement")
    assert "core:agreement" in reg.expand_kind("finance:fundingAgreement")
    assert {"finance:fundingAgreement", "venture:fundingAgreement"} <= set(
        reg.read_filter_kinds("finance:fundingAgreement")
    )
    assert {"finance:fundingAgreement", "venture:fundingAgreement"} <= set(
        reg.read_filter_kinds("venture:fundingAgreement")
    )

    ven = reg.get_pack("venture")
    assert ven is not None
    ven_rels = {(r["predicate"], r["fromKind"], r["toKind"]) for r in ven.relations}
    assert {
        ("grantedBy", "venture:fundingAgreement", "Subject"),
        ("ownedBy", "venture:fundingAgreement", "Subject"),
        ("addresses", "venture:fundingAgreement", "core:goal"),
        ("addresses", "venture:program", "core:goal"),
    } <= ven_rels

    expected_terminals = {
        "closed": ("terminal", "completed"),
        "declined": ("terminal", "lost"),
        "withdrawn": ("terminal", "withdrawn"),
    }
    for ns in ("finance", "venture"):
        pack = reg.get_pack(ns)
        assert pack is not None
        kd = pack.kind_defs["fundingAgreement"]
        stages = {s["id"]: (s["slot"], s.get("outcome")) for s in kd["pipeline"]["stages"]}
        for stage_id, expected in expected_terminals.items():
            assert stages.get(stage_id) == expected, (ns, stage_id, stages)
        values = {(v["name"], v["valueKind"], v.get("required")) for v in kd["values"]}
        assert values == {
            ("committedAmount", "money", False),
            ("creditAllocation", "quantity", False),
        }, (ns, values)

    # 3. Value-field declarations reach the extractor prompt surface.
    master = v2.build_master_list()
    suffixes = v2._values_suffixes(master)
    for kind in ("finance:fundingAgreement", "venture:fundingAgreement"):
        assert kind in suffixes, suffixes
        assert "committedAmount(money)" in suffixes[kind], suffixes[kind]
        assert "creditAllocation(quantity)" in suffixes[kind], suffixes[kind]

