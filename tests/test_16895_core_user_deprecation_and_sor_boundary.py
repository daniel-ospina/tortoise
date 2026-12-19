"""#16895 — deprecate ``core:user`` and codify the 3-level external SoR boundary.

Decision basis (`live-v4`): decision ``1a28e893245-9f5786e1b52e`` (Option B,
82.4%) — ``core:user`` in ``core:objectTypes`` violates the Subject-vs-Object
boundary and attracts bulk individual end-users at the wrong abstraction level.
It is retired from active extraction menus (mirroring ``core:tag``) while
historical ``user`` rows remain readable/resolvable.

The 3-level Sales/Marketing Ops external System-of-Record mapping boundary is
codified in the shipped gtm / marketing / product-strategy pack manifests,
strictly provider-agnostic (zero managed-provider names or hardcoded "CRM",
per #14934 D2).
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml

from tortoise import extractor_v2 as v2
from tortoise.ids import deterministic_concept_id
from tortoise.pack_registry import PackRegistry, default_packs_dir
from tortoise.skos_kind_resolver import SCHEME_IDS, resolve_kind_concept_id
from tortoise.value_extractor import _clear_kind_spec_cache, compile_kind_index_spec

REPO_ROOT = Path(__file__).resolve().parent.parent
PACKS_DIR = REPO_ROOT / "packs"
OBJ_SCHEME = SCHEME_IDS["core:objectTypes"]


def _registry() -> PackRegistry:
    reg = PackRegistry(default_packs_dir())
    assert reg.load_all() == 9, reg.errors
    assert reg.errors == {}, reg.errors
    assert reg.unresolved_refs == {}, reg.unresolved_refs
    return reg


def test_core_user_is_seeded_deprecated_but_remains_readable_and_resolvable():
    reg = _registry()
    cache = reg.concept_cache
    user_cid = deterministic_concept_id("core:objectTypes", "core:user")

    user = cache.get_concept(user_cid)
    assert user is not None
    assert user.status == "deprecated"

    # Retired from the DEFAULT active view, still resolvable for historical rows.
    assert not cache.resolve_by_label(
        "user", scheme_id=OBJ_SCHEME, include_deprecated=False
    )
    resolved = cache.resolve_by_label(
        "user", scheme_id=OBJ_SCHEME, include_deprecated=True
    )
    assert resolved and resolved[0].id == user_cid
    assert resolve_kind_concept_id("user", table="object") == user_cid
    assert resolve_kind_concept_id("core:user", table="object") == user_cid

    # Read paths keep the historical kind (and its `uses -> access(read)` leg)
    # compatible — deprecation removes it from menus, not from history.
    assert {"user", "core:user"} <= set(reg.read_filter_kinds("user"))
    assert {"user", "core:user"} <= set(reg.read_filter_kinds("core:user"))
    assert "core:user" in set(reg.expand_kind("core:user"))
    assert user_cid in {
        c.id for c in cache.concepts_in_scheme(
            OBJ_SCHEME, include_deprecated=True
        )
    }
    assert user_cid not in {
        c.id for c in cache.concepts_in_scheme(OBJ_SCHEME)
    }

    # Mirrors core:tag's retirement in the same scheme.
    tag = cache.get_concept(
        deterministic_concept_id("core:objectTypes", "core:tag")
    )
    assert tag is not None and tag.status == "deprecated"


def test_core_user_is_excluded_from_active_extraction_choosers():
    _clear_kind_spec_cache()
    spec = compile_kind_index_spec(PACKS_DIR)
    assert "core:user" not in spec
    assert "core:tag" not in spec
    assert "core:Project" in spec and "core:risk" in spec

    master = v2.build_master_list()
    assert "core:user" not in master["objects"]
    assert "core:tag" not in master["objects"]
    assert "core:Project" in master["objects"]

    forms = {f.lower() for f in v2.master_kind_forms(master)}
    assert "core:user" not in forms and "user" not in forms
    assert "core:tag" not in forms and "tag" not in forms

    for core_only in (False, True):
        prompt = v2.render_s2_prompt(master, core_only=core_only)
        assert "core:user" not in prompt
        assert "- core:user" not in prompt
        assert "core:tag" not in prompt


def test_gtm_pack_triggers_match_sales_cycle_and_sales_motion():
    master = v2.build_master_list()
    pack_kinds = master["pack_kinds"]
    for story in (
        "The sales cycle slipped while the sprint deploy waited",
        "The sales motion stalled during the sprint deploy review",
    ):
        hit = v2._select_pack_kinds(story, pack_kinds)
        assert "dev:issue" in hit, (story, list(hit))
        assert {"gtm:deal", "gtm:icp"} <= set(hit), (story, list(hit))


def test_deprecated_core_object_kinds_excluded_from_legacy_extractor_menus():
    from tortoise import extractor

    assert extractor._normalize_object_kind("user") == "other"
    assert extractor._normalize_object_kind("tag") == "other"
    assert "user" not in extractor._intersect_object_kinds(None)
    assert "tag" not in extractor._intersect_object_kinds(None)

    stage = extractor.EntityStage(object())
    assert not {"user", "tag"} & set(stage.object_kinds)
    doc_stage = extractor._SemanticStage(
        object(), object_kinds=["user", "tag", "tool"]
    )
    assert doc_stage.object_kinds == ["tool"]

    class _Model:
        def complete(self, *, system, user):
            return (
                '{"subjects": [], "objects": [{"name": "Alice", '
                '"objectKind": "user"}], "aboutEntities": []}'
            )

    out = extractor._SemanticStage(_Model()).run("t", "b", "document:x")
    assert out["objects"] == [{"name": "Alice", "objectKind": "other"}]


def test_pack_manifests_codify_sor_boundary_without_vendor_names_or_crm():
    cache = _registry().concept_cache
    banned = re.compile(
        r"\b(stripe|attio|posthog|salesforce|hubspot|pipedrive|intercom|"
        r"zendesk|shopify|braintree|adyen|paypal|marketo|zoho|crm)\b",
        re.IGNORECASE,
    )

    for pack_dir in ("gtm", "marketing", "product-strategy"):
        text = (PACKS_DIR / pack_dir / "manifest.yaml").read_text(encoding="utf-8")
        assert not banned.search(text), (
            f"packs/{pack_dir}/manifest.yaml names a managed provider or CRM"
        )
        manifest = yaml.safe_load(text)
        assert manifest["ontology"]["memory_granularity"].strip(), pack_dir

    for slug, scheme in (
        ("gtm:deal", "core:objectTypes"),
        ("gtm:icp", "core:objectTypes"),
        ("marketing:audience", "core:objectTypes"),
        ("product-strategy:customer", "core:subjectTypes"),
        ("product-strategy:customerSegment", "core:objectTypes"),
    ):
        hits = cache.resolve_by_label(slug, scheme_id=SCHEME_IDS[scheme])
        assert hits and hits[0].slug == slug, slug
        concept = cache.get_concept(hits[0].id)
        assert concept is not None and concept.scope_note, slug
