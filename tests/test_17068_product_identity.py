"""#17068 — product identity, commercial-term suppression, value propositions and relations.

Covers the four indicators from the 5-site document/website benchmark:

1. single-product sites yield <=1 `product-strategy:product` node (pricing
   tiers, add-ons, variants, versions, taglines and defined-term aliases are
   folded or recorded as statement points instead);
2. value propositions are emitted as declared entities / homepage proposals;
3. marketing content does not mint testimonial people or discount agreements;
4. product ownership writes the declared `product ownedBy organization` pair
   and unsupported kind pairs never reach the writer as refused writes.
"""

from __future__ import annotations

import json
import os
import socket
from pathlib import Path
from urllib.parse import urlsplit

import pytest

os.environ.setdefault("TORTOISE_SECRET_PEPPER", "test-static-pepper")
os.environ.setdefault("RATE_LIMIT_DISABLED", "1")

import tortoise.sdk as sdk_mod
from tortoise import extractor_v2 as v2
from tortoise import product_identity as pid
from tortoise import website_seed as seed
from tortoise.sdk import TortoiseSDK

# The real offline extractor stand-in, captured before any test monkeypatches
# `sdk_mod._V2SessionMock` with its own local mock class (#18072). The D3
# entity-resolution pass runs only on a real server backend, so a mock that
# calls `sdk_mod._V2SessionMock._resolution_answer` after monkeypatching
# resolves to itself and crashes with AttributeError.
_RESOLUTION_ANSWER = sdk_mod._V2SessionMock._resolution_answer

PUBLIC_IP = "93.184.216.34"


def _resolver_for(address: str = PUBLIC_IP):
    def resolve(host, port, *, type=None):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, port))]

    return resolve


def _transport(routes):
    def get(pinned_url: str, *, host_header: str, sni: str | None, timeout_s: float,
            max_bytes: int, accept: str):
        parts = urlsplit(pinned_url)
        host = host_header.split(":", 1)[0].lower()
        return routes.get(
            (host, parts.path or "/"),
            (404, {"content-type": "text/html"}, b"not found"),
        )

    return get


def _model(entities, points=None, *, relations=None):
    class _Mock:
        document_mode = True
        provider = "mock"
        last_prompt_tokens = 0
        last_completion_tokens = 0

        def complete(self, *, system, user, max_tokens=None):
            self.last_prompt_tokens = max(1, (len(system) + len(user)) // 4)
            self.last_completion_tokens = 1
            if "ENTITY RESOLUTION" in system:
                return _RESOLUTION_ANSWER(user)
            return json.dumps({
                "entities": entities,
                "events": [],
                "points": points or [],
                "operators": [],
                "relations": relations or [],
                "chain_notes": [],
                "link_before_create": [],
            })

    return _Mock


# ── prompt / pack boundary ─────────────────────────────────────────────────


def test_compact_master_render_keeps_product_boundary():
    master = v2.build_master_list()
    rendered = v2._render_master_compact(master, None)
    assert "- product-strategy:product — A marketable offering the company sells" in rendered
    assert "- product-strategy:valueProposition — Why a customer segment should choose this product over alternatives" in rendered


def test_document_policy_names_value_proposition_product_boundary_and_ownership(monkeypatch):
    policy = v2.render_s2_prompt(core_only=False, extract_mode="document")
    assert "product-strategy:valueProposition" in policy
    assert "PRODUCT IDENTITY & COMMERCIAL TERMS" in policy
    assert "product -[:ownedBy]-> organization" in policy
    assert "organization -[:produces]-> product" in policy
    assert "product -> targets -> customerSegment" in policy
    assert "feature -> addresses -> customerSegment" in policy
    assert "`realises` relation (`product -> valueProposition`)" in policy
    prompt = v2.render_s2_prompt(
        v2.build_master_list(), extract_mode="document", session_date="2026-12-22"
    )
    assert "VALUE PROPOSITIONS" in prompt
    # The gate requires BOTH kinds: dropping either half must omit the block.
    for drop in (
        ("product-strategy:product",),
        ("product-strategy:valueProposition",),
        ("product-strategy:product", "product-strategy:valueProposition"),
    ):
        partial = v2.build_master_list()
        for kind in drop:
            partial["pack_kinds"].pop(kind, None)
        rendered = v2.render_s2_prompt(
            partial, extract_mode="document", core_only=False
        )
        assert "PRODUCT IDENTITY & COMMERCIAL TERMS" not in rendered, drop
        assert "VALUE PROPOSITIONS" not in rendered, drop
    # A schema offering the product pair but neither segment kind keeps the
    # identity rules and drops the direction prose that names them.
    for drop in (
        ("product-strategy:customerSegment",),
        ("product-strategy:feature",),
        ("product-strategy:customerSegment", "product-strategy:feature"),
    ):
        partial = v2.build_master_list()
        for kind in drop:
            partial["pack_kinds"].pop(kind, None)
        rendered = v2.render_s2_prompt(
            partial, extract_mode="document", core_only=False
        )
        assert "PRODUCT IDENTITY & COMMERCIAL TERMS" in rendered, drop
        assert "product -> targets -> customerSegment" not in rendered, drop
        assert "feature -> addresses -> customerSegment" not in rendered, drop
    monkeypatch.setenv("TORTOISE_EXTRACTOR_PROMPT", "compact")
    for story, expected in [("product roadmap", True), ("tranche", False)]:
        compact = v2.render_s2_prompt(story=story, core_only=False, extract_mode="document")
        assert ("PRODUCT IDENTITY & COMMERCIAL TERMS" in compact) is expected
        assert ("VALUE PROPOSITIONS" in compact) is expected
    partial_compact = v2.build_master_list()
    partial_compact["pack_kinds"].pop("product-strategy:product", None)
    compact_partial = v2.render_s2_prompt(
        partial_compact, story="product roadmap", core_only=False, extract_mode="document"
    )
    assert "PRODUCT IDENTITY & COMMERCIAL TERMS" not in compact_partial
    assert "VALUE PROPOSITIONS" not in compact_partial
    monkeypatch.delenv("TORTOISE_EXTRACTOR_PROMPT", raising=False)
    core_prompt = v2.render_s2_prompt(
        v2.build_master_list(), core_only=True, extract_mode="document"
    )
    core_policy = core_prompt.split("DOCUMENT EXTRACTION POLICY", 1)[1].split("\n\n", 1)[0]
    for absent in ("product-strategy:", "PRODUCT IDENTITY", "VALUE PROPOSITIONS",
                   "valueProposition", "realises", "emit ONE product"):
        assert absent not in core_policy
    assert "product-strategy:product" not in core_prompt
    assert "product-strategy:valueProposition" not in core_prompt
    assert "PRODUCT IDENTITY & COMMERCIAL TERMS" not in core_prompt
    assert "VALUE PROPOSITIONS" not in core_prompt
    manifest = Path(__file__).resolve().parent.parent / "packs/product-strategy/manifest.yaml"
    text = manifest.read_text()
    assert "Self-driving project management for small teams" in text
    assert "scopeNote: The stated benefit or outcome" in text


# ── pure product identity analysis ─────────────────────────────────────────


def test_defined_term_aliases_fold_onto_the_single_product():
    analysis = pid.analyze_products(
        ["Tortoise", "hosted Tortoise service", "the Service", "hosted Service"],
        text=(
            'Tortoise is our product. The "Service" means the hosted Tortoise '
            "service. The Service runs in the cloud."
        ),
        title="Tortoise",
        brand="Premise Labs",
        source_url="https://premiselabs.co/",
    )
    assert analysis.kept == ["Tortoise"]
    assert analysis.aliases == {
        "hosted Service": "Tortoise",
        "hosted Tortoise service": "Tortoise",
        "the Service": "Tortoise",
    }
    assert analysis.dropped == {}


def test_defined_term_folds_to_the_named_product_in_a_multi_product_document():
    analysis = pid.analyze_products(
        ["Quill", "Ink", "the Service"],
        text=(
            'Quill helps teams plan. Ink helps teams budget. The "Service" means '
            "Quill. The Service costs $20/month."
        ),
        title="Atlas", brand="Atlas", source_url="https://atlas.example.com/",
    )
    assert analysis.kept == ["Ink", "Quill"]
    assert analysis.aliases == {"the Service": "Quill"}
    assert analysis.dropped == {}


def test_distinct_products_sharing_a_leading_word_are_not_merged():
    suites = pid.analyze_products(
        ["Microsoft 365", "Microsoft Teams"],
        text=(
            "Microsoft 365 keeps teams productive. Microsoft Teams connects people. "
            "Microsoft serves everyone."
        ),
        title="Microsoft", brand="Microsoft", source_url="https://microsoft.com/",
    )
    assert suites.kept == ["Microsoft 365", "Microsoft Teams"]
    assert suites.aliases == {}
    addons = pid.analyze_products(
        ["Acme CRM Pro", "Acme Billing Pro"],
        text="Acme CRM Pro helps sales. Acme Billing Pro sends invoices.",
        title="Acme", brand="Acme", source_url="https://acme.example.com/",
    )
    assert addons.kept == ["Acme Billing", "Acme CRM"]
    assert addons.aliases == {
        "Acme Billing Pro": "Acme Billing",
        "Acme CRM Pro": "Acme CRM",
    }


def test_title_matching_product_recovers_title_spelling_after_store_reuse():
    # S3 store binding can hand the extractor an older lowercase spelling of a
    # page title; product identity must keep the title surface spelling and
    # rewrite the payload entity name even when no alias/drop occurred (#18072).
    text = "Ink Pro is $20 per month for teams."
    analysis = pid.analyze_products(
        ["ink pro"], text=text, title="Ink Pro", brand="Basecamp",
        source_url="https://atlas.example.com/",
    )
    assert analysis.kept == ["Ink Pro"]
    assert analysis.dropped == {}
    payload = {
        "entities": [{"name": "ink pro", "kind": pid.PRODUCT_KIND,
                      "lifecycle": "created"}],
        "points": [],
    }
    out, _rels, _ = pid.normalize_document_payload(
        payload, text=text, title="Ink Pro", brand="Basecamp",
        source_url="https://atlas.example.com/",
    )
    assert [ent["name"] for ent in out["entities"]] == ["Ink Pro"]

    # A known stored spelling wins over the title; a cased candidate is never
    # down-cased by a lowercase title; a leading-article rewrite keeps an alias
    # so the payload entity is renamed with the canonical.
    known = pid.analyze_products(
        ["ink pro"], text=text, title="ink pro", brand="Basecamp",
        known_products=["Ink Pro"],
    )
    assert known.kept == ["Ink Pro"]
    cased = pid.analyze_products(
        ["Ink Pro"], text=text, title="ink pro", brand="Basecamp",
    )
    assert cased.kept == ["Ink Pro"]
    article = pid.analyze_products(
        ["the Ink Pro"], text="the Ink Pro is $20 per month for teams.",
        title="Ink Pro", brand="Basecamp",
    )
    assert article.kept == ["Ink Pro"]
    assert article.aliases == {"the Ink Pro": "Ink Pro"}
    dropped = pid.analyze_products(
        ["the Ink Pro"], text="Ink Pro.", title="Ink Pro", brand="Basecamp",
    )
    assert dropped.kept == []
    assert dropped.aliases == {}
    assert dropped.dropped == {"the Ink Pro": "ungrounded"}


def test_deployment_variants_fold_to_the_base_product():
    for variant in ("hosted Tortoise service", "Tortoise Cloud"):
        analysis = pid.analyze_products(
            [variant],
            text=f"{variant} helps teams work.",
            title="Tortoise", brand="Tortoise",
            source_url="https://tortoise.example.com/",
        )
        assert analysis.kept == ["Tortoise"], (variant, analysis.kept, analysis.dropped)
        assert analysis.aliases == {variant: "Tortoise"}


def test_known_variant_does_not_self_alias_away_the_extracted_base():
    analysis = pid.analyze_products(
        ["Basecamp", "Basecamp Personal"],
        text="Basecamp helps teams work. Basecamp Personal is $20/mo.",
        title="Basecamp", brand="Basecamp",
        source_url="https://basecamp.com/",
        known_products=["Basecamp Personal"],
    )
    assert analysis.kept == ["Basecamp"]
    assert analysis.aliases == {"Basecamp Personal": "Basecamp"}
    assert analysis.canonical == "Basecamp"
    assert all(
        pid.name_key(alias) != pid.name_key(target)
        for alias, target in analysis.aliases.items()
    )


def test_pricing_tiers_versions_taglines_and_unrelated_trademarks_drop():
    analysis = pid.analyze_products(
        ["Basecamp", "Basecamp Personal", "Basecamp Business", "Basecamp 4",
         "Basecamp 5", "Self-driving"],
        text=(
            "Basecamp helps teams work together. Basecamp Personal is $20/mo. "
            "Basecamp Business is $50/mo. Basecamp 4 and Basecamp 5 shipped. "
            "Self-driving."
        ),
        title="Basecamp",
        brand="Basecamp",
        source_url="https://basecamp.com/",
    )
    assert analysis.kept == ["Basecamp"]
    assert analysis.aliases["Basecamp Personal"] == "Basecamp"
    assert analysis.aliases["Basecamp 4"] == "Basecamp"
    assert analysis.dropped == {"Self-driving": "tagline"}

    plausible = pid.analyze_products(
        ["Plausible", "Plausible Analytics"],
        text="Plausible Analytics helps teams measure traffic. Plausible is simple.",
        title="Plausible Analytics",
        brand="Plausible Analytics",
        source_url="https://plausible.io/",
    )
    assert plausible.kept == ["Plausible Analytics"]
    assert plausible.aliases == {"Plausible": "Plausible Analytics"}


def test_two_products_sharing_a_tier_label_stay_distinct_and_order_independent():
    names = ["Quill", "Ink", "Quill Basic", "Ink Basic", "Basic"]
    text = (
        "Atlas makes Quill and Ink. Quill Basic is $20 billed monthly. "
        "Ink Basic is $25 billed monthly."
    )
    forward = pid.analyze_products(names, text=text, title="Atlas", brand="Atlas",
                                   source_url="https://atlas.example.com/")
    reverse = pid.analyze_products(list(reversed(names)), text=text, title="Atlas",
                                   brand="Atlas", source_url="https://atlas.example.com/")
    assert forward.kept == reverse.kept == ["Ink", "Quill"]
    assert forward.canonical == reverse.canonical
    assert forward.aliases == {"Ink Basic": "Ink", "Quill Basic": "Quill"}
    assert forward.dropped == {"Basic": "commercial"}


def test_ungrounded_and_pricing_plan_candidates_are_not_products():
    ungrounded = pid.analyze_products(
        ["Acme Tools", "Beta Addon"],
        text="Acme Tools helps operations teams.",
        title="Acme Tools", brand="Acme Tools",
        source_url="https://example.com/",
    )
    assert ungrounded.kept == ["Acme Tools"]
    assert ungrounded.dropped == {"Beta Addon": "ungrounded"}
    plan_only = pid.analyze_products(
        ["Acme Tools", "Starter"],
        text="Acme Tools helps teams. Starter pricing plan for small teams.",
        title="Acme Tools", brand="Acme Tools",
        source_url="https://example.com/",
    )
    assert plan_only.kept == ["Acme Tools"]
    assert plan_only.dropped["Starter"] == "commercial"
    # "plan" as an ordinary verb is not a commercial classification.
    genuine = pid.analyze_products(
        ["Quill", "Ink"],
        text="Quill helps teams plan projects. Ink helps teams plan budgets.",
        title="Atlas", brand="Atlas", source_url="https://atlas.example.com/",
    )
    assert genuine.kept == ["Ink", "Quill"]
    assert genuine.dropped == {}
    adjacent = pid.analyze_products(
        ["Quill"],
        text="Quill plans your projects for you. Teams plan Quill sprints together.",
        title="Atlas", brand="Atlas", source_url="https://atlas.example.com/",
    )
    assert adjacent.kept == ["Quill"]
    assert adjacent.dropped == {}
    offer_only = pid.analyze_products(
        ["Atlas Pro"],
        text="Atlas Pro is a plan.",
        title="Atlas", brand="Atlas", source_url="https://atlas.example.com/",
    )
    assert offer_only.kept == []
    assert offer_only.dropped == {"Atlas Pro": "commercial"}


def test_ownership_requires_a_stated_subject_not_a_price_sentence():
    operators = ["Atlas", "Atlas Tools"]
    assert pid.ownership_verdict("Quill", "Atlas makes Quill.", operator_names=operators) == "owned"
    assert pid.ownership_verdict("Quill", "We offer Quill.", operator_names=operators) == "owned"
    assert pid.ownership_verdict("Quill", "Rain makes Quill.", operator_names=operators) == "external"
    assert pid.ownership_verdict("Quill", "Quill costs $20/month.", operator_names=operators) == "unknown"
    assert pid.ownership_verdict(
        "Quill", "Atlas makes Quill. Rain makes Quill.", operator_names=operators
    ) == "conflict"
    assert pid.ownership_verdict(
        "Quill", "Atlas makes Quill. Customers love Quill.", operator_names=operators
    ) == "owned"
    assert pid.ownership_verdict(
        "Quill", "Atlas makes Quill. Quill integrates with Slack.", operator_names=operators
    ) == "owned"
    assert pid.ownership_verdict(
        "Quill", "Atlas makes Quill. Quill offers real-time collaboration.",
        operator_names=operators,
    ) == "owned"
    assert pid.ownership_verdict(
        "Quill", "Quill is built by Atlas.", operator_names=operators
    ) == "owned"
    assert pid.ownership_verdict(
        "Quill", "Quill is built by Rain.", operator_names=operators
    ) == "external"
    assert pid.ownership_verdict(
        "Quill", "Quill is built by our team.", operator_names=operators
    ) == "owned"
    assert pid.ownership_verdict(
        "Quill", "Quill is built by our engineers.", operator_names=operators
    ) == "owned"
    assert pid.ownership_verdict(
        "Quill", "Atlas makes Quill. Our customers make Quill better every day.",
        operator_names=operators,
    ) == "owned"
    assert pid.ownership_verdict(
        "Quill", "Atlas makes Quill. Customers make Quill better.",
        operator_names=operators,
    ) == "owned"
    assert pid.ownership_verdict(
        "Quill", "We know what makes Quill great.", operator_names=operators
    ) == "unknown"
    assert pid.ownership_verdict(
        "Quill", "Atlas makes Quill. Customers make Quill.", operator_names=operators
    ) == "owned"
    assert pid.ownership_verdict(
        "Quill", "We know what makes Quill tick.", operator_names=operators
    ) == "unknown"
    assert pid.ownership_verdict(
        "Quill", "Beta Tools makes Quill.", operator_names=["Atlas Tools"]
    ) == "external"
    assert pid.ownership_verdict(
        "Quill", "Quill is built by Beta Labs.", operator_names=["Premise Labs"]
    ) == "external"
    assert pid.ownership_verdict(
        "Quill", "Atlas makes Quill.", operator_names=["Atlas Tools"]
    ) == "owned"


def test_payload_reattaches_shared_tier_points_to_the_right_products_and_cleans_slots():
    payload = {
        "entities": [
            {"name": "Quill", "kind": "product-strategy:product"},
            {"name": "Ink", "kind": "product-strategy:product"},
            {"name": "Basic", "kind": "product-strategy:product"},
        ],
        "points": [
            {"id": "p1", "content": "Quill Basic is $20 billed monthly.",
             "quote": "Quill Basic is $20 billed monthly.", "about_entities": ["Basic"]},
            {"id": "p2", "content": "Ink Basic is $25 billed monthly.",
             "quote": "Ink Basic is $25 billed monthly.", "about_entities": ["Basic"]},
        ],
        "events": [
            {"content": "Basic launched",
             "about_entities": ["Basic"],
             "slots": {"subject": [{"name": "Basic", "kind": "product-strategy:product",
                                    "confidence": 0.9}]}},
        ],
    }
    text = (
        "Atlas makes Quill and Ink. Quill Basic is $20 billed monthly. "
        "Ink Basic is $25 billed monthly. Basic launched."
    )
    out, _rels, analysis = pid.normalize_document_payload(
        payload, text=text, title="Atlas", brand="Atlas",
        source_url="https://atlas.example.com/",
    )
    assert analysis.kept == ["Ink", "Quill"]
    assert out["points"][0]["about_entities"] == ["Quill"]
    assert out["points"][1]["about_entities"] == ["Ink"]
    assert out["events"][0]["about_entities"] == []
    assert out["events"][0]["slots"]["subject"] == []

    # Dropped endpoint maps by whole tokens, never by character substring.
    ai_payload = {
        "entities": [
            {"name": "AI", "kind": "product-strategy:product"},
            {"name": "Mail", "kind": "product-strategy:product"},
            {"name": "Pro Mail", "kind": "product-strategy:product"},
        ],
        "points": [],
        "events": [],
    }
    ai_out, ai_rels, _ = pid.normalize_document_payload(
        ai_payload,
        text="AI helps teams. Mail helps teams. Pro Mail is a package for $10.",
        title="Atlas", brand="Atlas", source_url="https://atlas.example.com/",
        relations=[{"src": "Pro Mail", "dst": "AI", "predicate": "related"}],
    )
    assert [e["name"] for e in ai_out["entities"]] == ["AI", "Mail"]
    assert ai_rels == [{"src": "Mail", "dst": "AI", "predicate": "related"}]


def test_payload_materializes_a_synthesized_variant_only_product():
    payload = {
        "entities": [
            {"name": "Basecamp Personal", "kind": "product-strategy:product"},
        ],
        "points": [
            {"id": "p1", "content": "Basecamp Personal is $20/mo for teams.",
             "quote": "Basecamp Personal is $20/mo for teams.",
             "about_entities": ["Basecamp Personal"]},
            {"id": "p2", "content": "Basecamp Personal is $20/mo for teams.",
             "quote": "Basecamp Personal is $20/mo for teams.",
             "about_entities": [],
             "slots": {"object": [{"name": "Basecamp Personal",
                                    "kind": "product-strategy:product",
                                    "confidence": 0.9}]}},
        ],
        "events": [],
    }
    out, _rels, analysis = pid.normalize_document_payload(
        payload,
        text="Basecamp Personal is $20/mo for teams.",
        title="Basecamp", brand="Basecamp",
        source_url="https://basecamp.com/",
    )
    assert analysis.kept == ["Basecamp"]
    assert [e["name"] for e in out["entities"]] == ["Basecamp"]
    assert out["points"][0]["about_entities"] == ["Basecamp"]
    assert out["points"][1]["slots"]["object"][0]["name"] == "Basecamp"

    # A generic alias to a known product absent from the payload is materialized
    # the same way; duplicate aliases collapse to one entity.
    alias_payload = {
        "entities": [
            {"name": "the Service", "kind": "product-strategy:product"},
            {"name": "hosted Service", "kind": "product-strategy:product"},
        ],
        "points": [
            {"id": "p2", "content": "The Service costs $20/month.",
             "quote": "The Service costs $20/month.",
             "about_entities": ["the Service"]},
        ],
        "events": [],
    }
    alias_out, _rels, alias_analysis = pid.normalize_document_payload(
        alias_payload,
        text="The Service costs $20/month.",
        title="Tortoise", brand="Tortoise",
        source_url="https://premiselabs.co/",
        known_products=["Tortoise"],
    )
    assert alias_analysis.kept == []
    assert [e["name"] for e in alias_out["entities"]] == ["Tortoise"]
    assert alias_out["points"][0]["about_entities"] == ["Tortoise"]


def test_defined_term_alias_only_synthesizes_its_target_without_known_products():
    service = pid.analyze_products(
        ["the Service"],
        text='The "Service" means Tortoise. The Service costs $20/month.',
        title="", brand="", source_url="",
    )
    assert service.kept == ["Tortoise"]
    assert service.aliases == {"the Service": "Tortoise"}
    service_payload = {
        "entities": [{"name": "the Service", "kind": "product-strategy:product"}],
        "points": [{"id": "p1", "content": "The Service costs $20/month.",
                    "quote": "The Service costs $20/month.",
                    "about_entities": ["the Service"]}],
        "events": [],
    }
    service_out, _rels, _analysis = pid.normalize_document_payload(
        service_payload,
        text='The "Service" means Tortoise. The Service costs $20/month.',
        title="", brand="", source_url="",
    )
    assert [e["name"] for e in service_out["entities"]] == ["Tortoise"]
    assert service_out["points"][0]["about_entities"] == ["Tortoise"]

    turtle = pid.analyze_products(
        ["Turtle"],
        text='"Turtle" means Tortoise. Turtle costs $20/month.',
        title="", brand="", source_url="",
    )
    assert turtle.kept == ["Tortoise"]
    assert turtle.aliases == {"Turtle": "Tortoise"}


def test_prose_definitions_do_not_replace_the_product_name():
    cases = [
        (
            ["Tortoise"],
            'Tortoise ("Tortoise") is a graph engine. Tortoise costs $20/month.',
            "Product Overview", "",
            ["Tortoise"],
        ),
        (
            ["Quill"],
            '"Quill" means the fastest way to focus. Quill costs $20/month.',
            "Atlas", "Atlas",
            ["Quill"],
        ),
        (
            ["Quill"],
            'In that doc "Quill" refers to our project management tool. '
            "Quill costs $20/month.",
            "Atlas", "Atlas",
            ["Quill"],
        ),
    ]
    for names, text, title, brand, expected in cases:
        analysis = pid.analyze_products(
            names, text=text, title=title, brand=brand,
            source_url="https://atlas.example.com/",
        )
        assert analysis.kept == expected, (text, analysis.kept, analysis.aliases)
        assert "is a graph engine" not in analysis.kept
        assert "fastest way to focus" not in analysis.kept
        assert "project management" not in analysis.kept
    prose = pid.analyze_products(
        ["the Service"],
        text='The "Service" means the project management platform we host. '
             "The Service costs $20/month.",
        title="Atlas", brand="Atlas", source_url="https://atlas.example.com/",
    )
    assert prose.kept == [], prose.kept
    assert pid._defined_terms(
        'Tortoise ("Tortoise") is a graph engine.'
    ) == {}


def test_generic_word_product_matching_site_title_is_kept():
    for name in ("Platform", "App", "Service"):
        analysis = pid.analyze_products(
            [name],
            text=f"{name} helps teams ship software.",
            title=name, brand=name,
            source_url="https://platform.example.com/",
        )
        assert analysis.kept == [name], (name, analysis.kept, analysis.dropped)


# ── SDK / website integration ──────────────────────────────────────────────


def test_document_ingest_suppresses_alias_products_and_keeps_prices(monkeypatch, tmp_path):
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    text = (
        "Tortoise is a graph engine. Hosted Tortoise service is available. "
        "The Service includes a workspace. Tortoise Pro is $20/month. "
        "Tortoise Free is $0."
    )
    price = "Tortoise Pro is $20/month."
    monkeypatch.setattr(sdk_mod, "_V2SessionMock", _model(
        [
            {"name": "Tortoise", "kind": "product-strategy:product",
             "lifecycle": "created", "note": "Product"},
            {"name": "hosted Tortoise service", "kind": "product-strategy:product",
             "lifecycle": "created", "note": "Hosted variant"},
            {"name": "the Service", "kind": "product-strategy:product",
             "lifecycle": "created", "note": "Legal alias"},
            {"name": "Pro", "kind": "product-strategy:product",
             "lifecycle": "created", "note": "Pricing tier"},
        ],
        points=[{"content": price, "quote": price, "pointKind": "statement",
                 "about_entities": ["Pro"]}],
    ))
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "doc.db"), event_log_path=str(tmp_path / "doc.jsonl")
    )
    try:
        result = sdk.ingest_knowledge(text=text, title="Tortoise", source_url="https://premiselabs.co/")
        assert result["product_candidates"] == ["Tortoise"]
        read = sdk._get_proj().g.ro_query
        assert read(
            "MATCH (p:Object {objectKind:'product-strategy:product'}) RETURN p.name"
        ).result_set == [["Tortoise"]]
        # The price statement survives without inventing a tier product.
        rows = read(
            "MATCH (p:Point)-[:aboutObject]->(o:Object {objectKind:'product-strategy:product'}) "
            "WHERE p.quote = $quote RETURN o.name",
            params={"quote": price},
        ).result_set
        assert rows == [["Tortoise"]]
    finally:
        sdk.close()


def test_document_ingest_keeps_one_product_when_only_a_variant_is_emitted(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    text = "Basecamp Personal is $20/mo for teams."
    monkeypatch.setattr(sdk_mod, "_V2SessionMock", _model(
        [{"name": "Basecamp Personal", "kind": "product-strategy:product",
          "lifecycle": "created"}],
        points=[{"content": text, "quote": text, "pointKind": "statement",
                 "about_entities": ["Basecamp Personal"]}],
    ))
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "variant.db"),
        event_log_path=str(tmp_path / "variant.jsonl"),
    )
    try:
        result = sdk.ingest_knowledge(
            text=text, title="Basecamp", source_url="https://basecamp.com/"
        )
        assert result["product_candidates"] == ["Basecamp"]
        read = sdk._get_proj().g.ro_query
        assert read(
            "MATCH (p:Object {objectKind:'product-strategy:product'}) RETURN p.name"
        ).result_set == [["Basecamp"]]
        assert read(
            "MATCH (p:Point)-[:aboutObject]->(o:Object {objectKind:'product-strategy:product'}) "
            "WHERE p.quote = $quote RETURN o.name",
            params={"quote": text},
        ).result_set == [["Basecamp"]]
    finally:
        sdk.close()


def test_document_ingest_remaps_stated_endpoints_for_aliased_product_relations(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    text = "Atlas makes Basecamp Personal and Ink."
    monkeypatch.setattr(sdk_mod, "_V2SessionMock", _model(
        [
            {"name": "Atlas", "kind": "core:organization", "lifecycle": "created"},
            {"name": "Basecamp Personal", "kind": "product-strategy:product",
             "lifecycle": "created"},
            {"name": "Ink", "kind": "product-strategy:product", "lifecycle": "created"},
        ],
        points=[{"content": text, "quote": text, "pointKind": "statement",
                 "about_entities": ["Atlas", "Basecamp Personal", "Ink"]}],
        relations=[
            {"src": "Atlas", "dst": "Basecamp Personal", "predicate": "ownedBy"},
            {"src": "Ink", "dst": "Atlas", "predicate": "ownedBy"},
        ],
    ))
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "stated.db"),
        event_log_path=str(tmp_path / "stated.jsonl"),
    )
    try:
        result = sdk.ingest_knowledge(
            text=text, title="Atlas", source_url="https://atlas.example.com/"
        )
        assert result["relation_write"] is not None, result["warnings"]
        assert not any("relation write leg failed" in w for w in result["warnings"])
        read = sdk._get_proj().g.ro_query
        assert sorted(read(
            "MATCH (p:Object {objectKind:'product-strategy:product'})-[:ownedBy]->(o:Subject) "
            "RETURN p.name, o.name"
        ).result_set) == [["Basecamp", "Atlas"], ["Ink", "Atlas"]]
    finally:
        sdk.close()


def test_document_ingest_emits_value_proposition_and_writes_owned_by(monkeypatch, tmp_path):
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    text = (
        "Atlas makes Quill. Quill gives small teams self-driving project management "
        "without chasing updates."
    )
    monkeypatch.setattr(sdk_mod, "_V2SessionMock", _model(
        [
            {"name": "Atlas", "kind": "core:organization", "lifecycle": "created"},
            {"name": "Quill", "kind": "product-strategy:product", "lifecycle": "created"},
            {"name": "self-driving project management",
             "kind": "product-strategy:valueProposition", "lifecycle": "created"},
        ],
        points=[
            {"content": "Quill gives small teams self-driving project management without chasing updates.",
             "quote": "Quill gives small teams self-driving project management without chasing updates.",
             "pointKind": "statement",
             "about_entities": ["Quill", "self-driving project management"]},
        ],
        relations=[
            {"src": "Quill", "dst": "Atlas", "predicate": "ownedBy"},
            {"src": "Quill", "dst": "self-driving project management",
             "predicate": "realises"},
        ],
    ))
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "vp.db"), event_log_path=str(tmp_path / "vp.jsonl")
    )
    try:
        result = sdk.ingest_knowledge(text=text, title="Atlas", source_url="https://atlas.example.com/")
        read = sdk._get_proj().g.ro_query
        assert read(
            "MATCH (p:Object {objectKind:'product-strategy:valueProposition'}) RETURN p.name"
        ).result_set == [["self-driving project management"]]
        assert sorted(read(
            "MATCH (p:Object {objectKind:'product-strategy:product'})-[:ownedBy]->(o:Subject) "
            "RETURN p.name, o.name"
        ).result_set) == [["Quill", "Atlas"]]
        assert read(
            "MATCH (p:Object {objectKind:'product-strategy:product'})-[:realises]->"
            "(v:Object {objectKind:'product-strategy:valueProposition'}) RETURN p.name"
        ).result_set == [["Quill"]]
        rw = result.get("relation_write") or {}
        assert rw.get("written", 0) >= 2, rw
        assert not [d for d in (rw.get("drops") or []) if "kind pair" in str(d)]
    finally:
        sdk.close()


def test_unsupported_org_produces_relation_is_not_refused_and_statement_survives(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    text = "Atlas makes Quill."
    monkeypatch.setattr(sdk_mod, "_V2SessionMock", _model(
        [
            {"name": "Atlas", "kind": "core:organization", "lifecycle": "created"},
            {"name": "Quill", "kind": "product-strategy:product", "lifecycle": "created"},
        ],
        points=[{"content": text, "quote": text, "pointKind": "statement",
                 "about_entities": ["Atlas", "Quill"]}],
        relations=[{"src": "Atlas", "dst": "Quill", "predicate": "produces"}],
    ))
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "rel.db"), event_log_path=str(tmp_path / "rel.jsonl")
    )
    try:
        result = sdk.ingest_knowledge(text=text, title="Atlas", source_url="https://atlas.example.com/")
        rw = result.get("relation_write") or {}
        assert rw.get("written") == 0, rw
        assert any(
            "undeclared kind pair" in str(drop.get("reason", ""))
            for drop in (rw.get("drops") or ())
        ), rw
        read = sdk._get_proj().g.ro_query
        assert read(
            "MATCH (p:Point {content:$text}) RETURN count(p)", params={"text": text}
        ).result_set == [[1]]
        assert read(
            "MATCH (:Subject {name:'Atlas'})-[:produces]->(:Object {name:'Quill'}) RETURN count(*)"
        ).result_set == [[0]]
        assert not any("#17068" in w for w in result["warnings"])
        assert not any(
            w.count("narrative relation not written") > 1 for w in result["warnings"]
        )
    finally:
        sdk.close()


def test_unsupported_direct_arm_relation_is_dropped_before_writer(monkeypatch):
    import tortoise.kind_pair_binding as kind_pairs
    from tortoise.relation_write import apply_relation_edges

    calls: list[tuple] = []
    seen_bound_ns: list[object] = []

    class _Proj:
        def get_installed_pack_namespaces(self):
            return frozenset({"product-strategy"})

    class _Writer:
        def _get_proj(self):
            return _Proj()

        def link_entities(self, *args, **kwargs):
            calls.append((args, kwargs))
            return {"created": True}

        def _create_edge(self, *args, **kwargs):
            calls.append((args, kwargs))
            return {"created": True}

        def _create_operator(self, *args, **kwargs):
            calls.append((args, kwargs))
            return {"id": "op-1"}

    orig_verdict = kind_pairs.kind_pair_verdict

    def _spy(**kwargs):
        seen_bound_ns.append(kwargs.get("bound_ns"))
        return orig_verdict(**kwargs)

    monkeypatch.setattr(kind_pairs, "kind_pair_verdict", _spy)
    index = {
        "Quill": [("q1", "product-strategy:product")],
        "Atlas": [("a1", "core:organization")],
    }
    report = apply_relation_edges(
        _Writer(),
        [{"src": "Quill", "dst": "Atlas", "predicate": "targets"}],
        index,
        filter_undeclared_kinds=True,
    )
    assert seen_bound_ns == [frozenset({"product-strategy"})], seen_bound_ns
    assert calls == [], calls
    assert report["written"] == 0, report
    assert any(
        "undeclared kind pair" in str(drop.get("reason", ""))
        for drop in (report.get("drops") or ())
    ), report

    def _warn_severity(*_args, **_kwargs):
        return "warn"

    monkeypatch.setattr(kind_pairs, "resolve_kind_pair_severity", _warn_severity)
    allowed = apply_relation_edges(
        _Writer(),
        [{"src": "Quill", "dst": "Atlas", "predicate": "targets"}],
        index,
        filter_undeclared_kinds=True,
    )
    assert calls, "a warn override must leave the write attempt to the writer"
    assert allowed["written"] == 1, allowed


def test_document_relation_filter_keeps_a_valid_tests_relation():
    from tortoise.relation_write import apply_relation_edges

    calls: list[tuple] = []

    class _Writer:
        def link_entities(self, *args, **kwargs):
            calls.append((args, kwargs))
            return {"created": True}

        def _create_edge(self, *args, **kwargs):
            calls.append((args, kwargs))
            return {"created": True}

    index = {
        "Work": [("w1", "core:WorkItem")],
        "Claim": [("p1", "statement")],
    }
    report = apply_relation_edges(
        _Writer(),
        [{"src": "Work", "dst": "Claim", "predicate": "tests"}],
        index,
        filter_undeclared_kinds=True,
    )
    assert calls, "a valid tests relation must reach its writer"
    assert report["written"] == 1, report
    assert report["drops"] == [], report


def test_relation_kind_filter_uses_canonical_predicate_for_severity(monkeypatch):
    import types

    import tortoise.kind_pair_binding as kind_pairs
    from tortoise.relation_write import apply_relation_edges

    calls: list[tuple] = []
    seen_severity: list[str] = []

    class _Writer:
        def link_entities(self, *args, **kwargs):
            calls.append((args, kwargs))
            return {"created": True}

        def _create_edge(self, *args, **kwargs):
            calls.append((args, kwargs))
            return {"created": True}

    monkeypatch.setattr(
        kind_pairs,
        "kind_pair_verdict",
        lambda **_kw: types.SimpleNamespace(
            verdict="mismatch", predicate="canonical_verb", message="mismatch"
        ),
    )

    def _severity(predicate, **_kw):
        seen_severity.append(predicate)
        return "warn"

    monkeypatch.setattr(kind_pairs, "resolve_kind_pair_severity", _severity)
    index = {
        "Quill": [("q1", "product-strategy:product")],
        "Atlas": [("a1", "core:organization")],
    }
    report = apply_relation_edges(
        _Writer(),
        [{"src": "Quill", "dst": "Atlas", "predicate": "targets"}],
        index,
        filter_undeclared_kinds=True,
    )
    assert seen_severity == ["canonical_verb"], seen_severity
    assert calls, "a warn severity must leave the write attempt to the writer"
    assert report["written"] == 1, report


def test_relation_kind_filter_mirrors_operator_writer_direction(monkeypatch):
    import types

    import tortoise.kind_pair_binding as kind_pairs
    import tortoise.relation_write as relation_write

    seen_directions: list[object] = []

    class _Writer:
        def _create_operator(self, *args, **kwargs):
            return {"id": "op-1", "created": True}

    monkeypatch.setattr(
        kind_pairs,
        "kind_pair_verdict",
        lambda **kw: (seen_directions.append(kw.get("direction")) or
                      types.SimpleNamespace(
                          verdict="unbound", predicate="serves", message="")),
    )
    edge = relation_write.RelationEdge(
        src_id="f1", dst_id="j1", predicate="coherence",
        write_path=relation_write.RELATION_OPERATOR, declared_by=None,
        stated_predicate="serves", label="serves", src_name="Feature",
        dst_name="Journey", direction="->", direction_basis="default",
        mechanism="coherence", semantics="serves",
    )
    monkeypatch.setattr(
        relation_write,
        "plan_relation_edges",
        lambda *_a, **_k: ([edge], []),
    )
    index = {
        "Feature": [("f1", "product-strategy:feature")],
        "Journey": [("j1", "product-strategy:userJourney")],
    }
    report = relation_write.apply_relation_edges(
        _Writer(), [{"src": "Feature", "dst": "Journey", "predicate": "serves"}],
        index, filter_undeclared_kinds=True,
    )
    assert seen_directions == [None], seen_directions
    assert report["written"] == 1, report


# ── website onboarding indicators ──────────────────────────────────────────


def test_website_single_product_keeps_one_product_and_drops_people_and_agreements(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    text = (
        "Basecamp helps teams work together. Basecamp Personal is $20/mo. "
        "Basecamp Business is $50/mo. Self-driving. "
        "Startups get 50% off. Jane Doe says Basecamp changed her team."
    )
    model = _model(
        [
            {"name": "Basecamp", "kind": "product-strategy:product",
             "lifecycle": "created"},
            {"name": "Basecamp Personal", "kind": "product-strategy:product",
             "lifecycle": "created"},
            {"name": "Basecamp Business", "kind": "product-strategy:product",
             "lifecycle": "created"},
            {"name": "Self-driving", "kind": "product-strategy:product",
             "lifecycle": "created"},
            {"name": "Jane Doe", "kind": "core:naturalPerson",
             "lifecycle": "created"},
            {"name": "Startups", "kind": "core:agreement",
             "lifecycle": "created"},
        ],
        points=[
            {"content": "Basecamp Personal is $20/mo.", "quote": "Basecamp Personal is $20/mo.",
             "pointKind": "statement", "about_entities": ["Basecamp Personal"]},
            {"content": "Basecamp Business is $50/mo.", "quote": "Basecamp Business is $50/mo.",
             "pointKind": "statement", "about_entities": ["Basecamp Business"]},
        ],
    )
    monkeypatch.setattr(sdk_mod, "_V2SessionMock", model)
    html = f"<!doctype html><html><head><title>Basecamp</title></head><body><p>{text}</p></body></html>".encode()
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "site.db"), event_log_path=str(tmp_path / "site.jsonl")
    )
    try:
        result = seed.seed_website_spine(
            sdk=sdk, url="https://basecamp.com/", max_pages=1,
            resolver=_resolver_for(),
            transport=_transport({("basecamp.com", "/"): (200, {"content-type": "text/html"}, html)}),
        )
        assert result["proposals"]["product"]["name"] == "Basecamp"
        assert not any("#17068" in w for w in result["warnings"])
        assert result["proposals"]["value_proposition"] is not None
        assert "Basecamp helps teams work together." in result["proposals"]["value_proposition"]["quote"]
        read = sdk._get_proj().g.ro_query
        assert read(
            "MATCH (p:Object {objectKind:'product-strategy:product'}) RETURN p.name"
        ).result_set == [["Basecamp"]]
        assert read(
            "MATCH (p:Point)-[:aboutObject]->(o:Object {objectKind:'product-strategy:product'}) "
            "WHERE p.content IN $contents RETURN o.name",
            params={"contents": ["Basecamp Personal is $20/mo.", "Basecamp Business is $50/mo."]},
        ).result_set == [["Basecamp"], ["Basecamp"]]
        assert read(
            "MATCH (n:Subject) WHERE n.name='Jane Doe' RETURN count(*)"
        ).result_set == [[0]]
        assert not any(e.get("name") == "Jane Doe" for e in result["entities"])
        assert read(
            "MATCH (n:Object {objectKind:'core:agreement'}) RETURN count(*)"
        ).result_set == [[0]]
        assert {"agreement", "contract", "dpa", "sla", "license"} <= set(
            seed._AUTO_EXCLUDED_ENTITY_TOKENS
        )
    finally:
        sdk.close()


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("batch", [False, True])
def test_two_products_sharing_basic_tier_keep_their_own_prices_in_both_orders(
    monkeypatch, tmp_path, reverse, batch
):
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    products = {
        "Quill": {
            "url": "https://atlas.example.com/quill",
            "quote": "Atlas makes Quill.",
            "prices": [
                ("Quill Basic is $20 billed monthly.", "$20"),
                ("Quill Basic is $200 billed annually.", "$200"),
            ],
        },
        "Ink": {
            "url": "https://atlas.example.com/ink",
            "quote": "Atlas makes Ink.",
            "prices": [
                ("Ink Basic is $25 billed monthly.", "$25"),
                ("Ink Basic is $220 billed annually.", "$220"),
            ],
        },
    }
    pages = []
    for _name, info in products.items():
        text = " ".join([info["quote"], *(p[0] for p in info["prices"])])
        pages.append((
            seed.CrawledPageRef(info["url"]),
            seed.ParsedPage("Atlas", text, ()),
        ))
    if reverse:
        pages.reverse()

    # The model returns only the statements for the page it is reading.
    class _PageModel(_model([])):
        def complete(self, *, system, user, max_tokens=None):
            if "ENTITY RESOLUTION" in system:
                return _RESOLUTION_ANSWER(user)
            page_name = "Quill" if "Atlas makes Quill." in user else "Ink"
            prices = products[page_name]["prices"]
            return json.dumps({
                "entities": [
                    {"name": page_name, "kind": "product-strategy:product",
                     "lifecycle": "created"},
                    {"name": "Basic", "kind": "product-strategy:product",
                     "lifecycle": "created"},
                ],
                "events": [],
                "points": [
                    {"content": quote, "quote": quote, "pointKind": "statement",
                     "about_entities": ["Basic"]}
                    for quote, _price in prices
                ],
                "operators": [],
                "relations": [],
                "chain_notes": [],
                "link_before_create": [],
            })
    # Provide the org anchor so the ownedBy endpoint resolves.
    monkeypatch.setattr(sdk_mod, "_V2SessionMock", _PageModel)
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "tiers.db"), event_log_path=str(tmp_path / "tiers.jsonl")
    )
    try:
        proposal_names: set[str] = set()
        for _round in range(2):
            groups = [pages] if batch else [[p] for p in pages]
            for group in groups:
                result = seed.ingest_crawled_pages(
                    sdk, group, org_name="Atlas", org_id="org-atlas"
                )
                assert result["proposals"]["product"]["name"] in {"Quill", "Ink"}
                proposal_names.add(result["proposals"]["product"]["name"])
            read = sdk._get_proj().g.ro_query
            assert sorted(read(
                "MATCH (p:Object {objectKind:'product-strategy:product'}) RETURN p.name"
            ).result_set) == [["Ink"], ["Quill"]]
            assert read(
                "MATCH (p:Object {name:'Basic'}) RETURN count(*)"
            ).result_set == [[0]]
            assert sorted(read(
                "MATCH (p:Point)-[:aboutObject]->(o:Object {objectKind:'product-strategy:product'}) "
                "WHERE p.quote IN $quotes RETURN o.name, p.quote",
                params={"quotes": [q for info in products.values() for q, _ in info["prices"]]},
            ).result_set) == sorted([
                ["Quill", "Quill Basic is $20 billed monthly."],
                ["Quill", "Quill Basic is $200 billed annually."],
                ["Ink", "Ink Basic is $25 billed monthly."],
                ["Ink", "Ink Basic is $220 billed annually."],
            ])
        assert len(proposal_names) == 1, proposal_names
        read = sdk._get_proj().g.ro_query
        assert read(
            "MATCH (p:Object {websiteSeedCanonical:true}) RETURN count(*)"
        ).result_set == [[1]]
        sdk._get_proj().rebuild_all(str(tmp_path), confirm_destructive=True)
        read = sdk._get_proj().g.ro_query
        assert sorted(read(
            "MATCH (p:Object {objectKind:'product-strategy:product'})-[:ownedBy]->(o:Subject) "
            "RETURN p.name, o.name"
        ).result_set) == [["Ink", "Atlas"], ["Quill", "Atlas"]]
        assert sorted(read(
            "MATCH (p:Point)-[:aboutObject]->(o:Object {objectKind:'product-strategy:product'}) "
            "WHERE p.quote IN $quotes RETURN o.name, p.quote",
            params={"quotes": [q for info in products.values() for q, _ in info["prices"]]},
        ).result_set) == sorted([
            ["Quill", "Quill Basic is $20 billed monthly."],
            ["Quill", "Quill Basic is $200 billed annually."],
            ["Ink", "Ink Basic is $25 billed monthly."],
            ["Ink", "Ink Basic is $220 billed annually."],
        ])
    finally:
        sdk.close()


def test_website_price_only_page_has_no_owner_until_stated(monkeypatch, tmp_path):
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    text = "Quill costs $20/month. Atlas helps teams. Customers love Quill."
    monkeypatch.setattr(sdk_mod, "_V2SessionMock", _model(
        [{"name": "Quill", "kind": "product-strategy:product", "lifecycle": "created"}],
        points=[{"content": "Quill costs $20/month.", "quote": "Quill costs $20/month.",
                 "pointKind": "statement", "about_entities": ["Quill"]}],
    ))
    html = f"<!doctype html><html><head><title>Atlas</title></head><body><p>{text}</p></body></html>".encode()
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "owner.db"), event_log_path=str(tmp_path / "owner.jsonl")
    )
    try:
        seed.seed_website_spine(
            sdk=sdk, url="https://atlas.example.com/", max_pages=1,
            resolver=_resolver_for(),
            transport=_transport({
                ("atlas.example.com", "/"): (200, {"content-type": "text/html"}, html)
            }),
            org_name="Atlas",
        )
        read = sdk._get_proj().g.ro_query
        assert read(
            "MATCH (p:Object {objectKind:'product-strategy:product'})-[:ownedBy]->(o) "
            "RETURN p.name, o.name"
        ).result_set == []
        assert read(
            "MATCH (p:Point) WHERE p.content='Quill costs $20/month.' RETURN count(*)"
        ).result_set == [[1]]
    finally:
        sdk.close()


@pytest.mark.parametrize("reverse", [False, True])
def test_cross_page_defined_term_alias_keeps_price_with_product(
    monkeypatch, tmp_path, reverse
):
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    price = "The Service costs $20/month."
    pages = [
        (
            seed.CrawledPageRef("https://premiselabs.co/"),
            seed.ParsedPage("Tortoise", "Tortoise is a graph engine we build.", ()),
        ),
        (
            seed.CrawledPageRef("https://premiselabs.co/terms"),
            seed.ParsedPage(
                "Terms - Tortoise",
                f'The "Service" means Tortoise. {price}',
                (),
            ),
        ),
    ]
    if reverse:
        pages.reverse()

    class _Model:
        document_mode = True
        provider = "mock"
        last_prompt_tokens = 0
        last_completion_tokens = 0

        def complete(self, *, system, user, max_tokens=None):
            if "ENTITY RESOLUTION" in system:
                return _RESOLUTION_ANSWER(user)
            if price in user:
                return json.dumps({
                    "entities": [
                        {"name": "the Service", "kind": "product-strategy:product",
                         "lifecycle": "created"},
                        {"name": "Tortoise", "kind": "product-strategy:product",
                         "lifecycle": "created"},
                    ],
                    "events": [],
                    "points": [{
                        "content": price, "quote": price, "pointKind": "statement",
                        "about_entities": ["the Service"],
                    }],
                    "operators": [], "relations": [], "chain_notes": [],
                    "link_before_create": [],
                })
            return json.dumps({
                "entities": [{
                    "name": "Tortoise", "kind": "product-strategy:product",
                    "lifecycle": "created",
                }],
                "events": [], "points": [], "operators": [], "relations": [],
                "chain_notes": [], "link_before_create": [],
            })

    monkeypatch.setattr(sdk_mod, "_V2SessionMock", _Model)
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "alias.db"), event_log_path=str(tmp_path / "alias.jsonl")
    )
    try:
        for page in pages:
            seed.ingest_crawled_pages(sdk, [page])
        read = sdk._get_proj().g.ro_query
        assert read(
            "MATCH (p:Object {objectKind:'product-strategy:product'}) RETURN p.name"
        ).result_set == [["Tortoise"]]
        assert read(
            "MATCH (p:Point)-[:aboutObject]->(o:Object {objectKind:'product-strategy:product'}) "
            "WHERE p.quote = $quote RETURN o.name",
            params={"quote": price},
        ).result_set == [["Tortoise"]]
        sdk._get_proj().rebuild_all(str(tmp_path), confirm_destructive=True)
        assert read(
            "MATCH (p:Point)-[:aboutObject]->(o:Object {objectKind:'product-strategy:product'}) "
            "WHERE p.quote = $quote RETURN o.name",
            params={"quote": price},
        ).result_set == [["Tortoise"]]
    finally:
        sdk.close()


@pytest.mark.parametrize("reverse", [False, True])
def test_pricing_first_tier_page_price_reattaches_when_homepage_creates_product(
    monkeypatch, tmp_path, reverse
):
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    price = "Quill Pro is $20/month."
    pages = [
        (
            seed.CrawledPageRef("https://atlas.example.com/"),
            seed.ParsedPage("Atlas", "Quill helps teams plan projects. Quill is our product.", ()),
        ),
        (
            seed.CrawledPageRef("https://atlas.example.com/pricing"),
            seed.ParsedPage("Pricing - Atlas", price, ()),
        ),
    ]
    if reverse:
        pages.reverse()

    class _Model:
        document_mode = True
        provider = "mock"
        last_prompt_tokens = 0
        last_completion_tokens = 0

        def complete(self, *, system, user, max_tokens=None):
            if "ENTITY RESOLUTION" in system:
                return _RESOLUTION_ANSWER(user)
            if price in user:
                return json.dumps({
                    "entities": [{"name": "Pro", "kind": "product-strategy:product",
                                  "lifecycle": "created"}],
                    "events": [],
                    "points": [{"content": price, "quote": price,
                                "pointKind": "statement",
                                "about_entities": ["Pro"]}],
                    "operators": [], "relations": [], "chain_notes": [],
                    "link_before_create": [],
                })
            return json.dumps({
                "entities": [{"name": "Quill", "kind": "product-strategy:product",
                              "lifecycle": "created"}],
                "events": [], "points": [], "operators": [], "relations": [],
                "chain_notes": [], "link_before_create": [],
            })

    monkeypatch.setattr(sdk_mod, "_V2SessionMock", _Model)
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "reattach.db"),
        event_log_path=str(tmp_path / "reattach.jsonl"),
    )
    try:
        for page in pages:
            seed.ingest_crawled_pages(sdk, [page])
        read = sdk._get_proj().g.ro_query
        assert read(
            "MATCH (p:Object {objectKind:'product-strategy:product'}) RETURN p.name"
        ).result_set == [["Quill"]]
        assert read(
            "MATCH (p:Point)-[:aboutObject]->(o:Object {objectKind:'product-strategy:product'}) "
            "WHERE p.quote = $quote RETURN o.name",
            params={"quote": price},
        ).result_set == [["Quill"]]
    finally:
        sdk.close()


@pytest.mark.parametrize("reverse", [False, True])
def test_website_cross_page_variant_alias_relinks_its_points(
    monkeypatch, tmp_path, reverse
):
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    price = "Tortoise Cloud is $20/month."
    pages = [
        (
            seed.CrawledPageRef("https://premiselabs.co/"),
            seed.ParsedPage("Tortoise", "Tortoise is our graph engine.", ()),
        ),
        (
            seed.CrawledPageRef("https://premiselabs.co/pricing"),
            seed.ParsedPage("Pricing - Tortoise", price, ()),
        ),
    ]
    if reverse:
        pages.reverse()

    class _Model:
        document_mode = True
        provider = "mock"
        last_prompt_tokens = 0
        last_completion_tokens = 0

        def complete(self, *, system, user, max_tokens=None):
            if "ENTITY RESOLUTION" in system:
                return _RESOLUTION_ANSWER(user)
            if price in user:
                return json.dumps({
                    "entities": [{"name": "Tortoise Cloud", "kind": "product-strategy:product",
                                  "lifecycle": "created"}],
                    "events": [],
                    "points": [{"content": price, "quote": price,
                                "pointKind": "statement",
                                "about_entities": ["Tortoise Cloud"]}],
                    "operators": [], "relations": [], "chain_notes": [],
                    "link_before_create": [],
                })
            return json.dumps({
                "entities": [{"name": "Tortoise", "kind": "product-strategy:product",
                              "lifecycle": "created"}],
                "events": [], "points": [], "operators": [], "relations": [],
                "chain_notes": [], "link_before_create": [],
            })

    monkeypatch.setattr(sdk_mod, "_V2SessionMock", _Model)
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "variant.db"),
        event_log_path=str(tmp_path / "variant.jsonl"),
    )
    try:
        for page in pages:
            seed.ingest_crawled_pages(sdk, [page])
        read = sdk._get_proj().g.ro_query
        assert read(
            "MATCH (p:Object {objectKind:'product-strategy:product'}) RETURN p.name"
        ).result_set == [["Tortoise"]]
        assert read(
            "MATCH (p:Point)-[:aboutObject]->(o:Object {objectKind:'product-strategy:product'}) "
            "WHERE p.quote = $quote RETURN o.name",
            params={"quote": price},
        ).result_set == [["Tortoise"]]
    finally:
        sdk.close()


def test_website_site_level_drop_does_not_fall_back_to_a_tier_candidate(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")

    class _Model:
        document_mode = True
        provider = "mock"
        last_prompt_tokens = 0
        last_completion_tokens = 0

        def complete(self, *, system, user, max_tokens=None):
            if "ENTITY RESOLUTION" in system:
                return _RESOLUTION_ANSWER(user)
            if "Pro is a plan for teams." in user:
                return json.dumps({
                    "entities": [{"name": "Pro", "kind": "product-strategy:product",
                                  "lifecycle": "created"}],
                    "events": [], "points": [], "operators": [], "relations": [],
                    "chain_notes": [], "link_before_create": [],
                })
            return json.dumps({
                "entities": [], "events": [], "points": [], "operators": [],
                "relations": [], "chain_notes": [], "link_before_create": [],
            })

    monkeypatch.setattr(sdk_mod, "_V2SessionMock", _Model)
    pages = [
        (
            seed.CrawledPageRef("https://atlas.example.com/"),
            seed.ParsedPage("Atlas", "Atlas helps teams work.", ()),
        ),
        (
            seed.CrawledPageRef("https://atlas.example.com/pro"),
            seed.ParsedPage("Pro", "Pro is a plan for teams.", ()),
        ),
    ]
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "dropped.db"),
        event_log_path=str(tmp_path / "dropped.jsonl"),
    )
    try:
        result = seed.ingest_crawled_pages(sdk, pages, org_name="Atlas")
        assert result["proposals"]["product"] is None
        assert result["counts"]["products"] == 0
        assert not any(e.get("name") == "Pro" for e in result["entities"])
        assert result["warnings"] == [
            "Ignored 1 label that is not a separate product."
        ]
        assert not any("#" in w for w in result["warnings"])
        assert sdk._get_proj().g.ro_query(
            "MATCH (p:Object {objectKind:'product-strategy:product'}) RETURN p.name"
        ).result_set == []
    finally:
        sdk.close()


def test_website_spelling_variants_fold_by_key_and_leave_no_stale_preview(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    pages = [
        (
            seed.CrawledPageRef("https://atlas.example.com/"),
            seed.ParsedPage("Basecamp", "Basecamp helps teams work.", ()),
        ),
        (
            seed.CrawledPageRef("https://atlas.example.com/ink-pro-lower"),
            seed.ParsedPage("Ink Pro", "ink pro is $20 per month for teams.", ()),
        ),
        (
            seed.CrawledPageRef("https://atlas.example.com/ink-pro-upper"),
            seed.ParsedPage("Ink Pro", "Ink Pro is $20 per month for teams.", ()),
        ),
    ]

    class _Model:
        document_mode = True
        provider = "mock"
        last_prompt_tokens = 0
        last_completion_tokens = 0

        def complete(self, *, system, user, max_tokens=None):
            if "ENTITY RESOLUTION" in system:
                return _RESOLUTION_ANSWER(user)
            if "Basecamp helps teams work." in user:
                return json.dumps({
                    "entities": [{"name": "Basecamp", "kind": "product-strategy:product",
                                  "lifecycle": "created"}],
                    "events": [], "points": [], "operators": [], "relations": [],
                    "chain_notes": [], "link_before_create": [],
                })
            if "ink pro is $20 per month for teams." in user:
                name = "ink pro"
                return json.dumps({
                    "entities": [{"name": name, "kind": "product-strategy:product",
                                  "lifecycle": "created"}],
                    "events": [], "points": [], "operators": [], "relations": [],
                    "chain_notes": [], "link_before_create": [],
                })
            if "Ink Pro is $20 per month for teams." in user:
                name = "Ink Pro"
                return json.dumps({
                    "entities": [{"name": name, "kind": "product-strategy:product",
                                  "lifecycle": "created"}],
                    "events": [], "points": [], "operators": [], "relations": [],
                    "chain_notes": [], "link_before_create": [],
                })
            return json.dumps({
                "entities": [], "events": [], "points": [], "operators": [],
                "relations": [], "chain_notes": [], "link_before_create": [],
            })

    monkeypatch.setattr(sdk_mod, "_V2SessionMock", _Model)
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "spelling.db"),
        event_log_path=str(tmp_path / "spelling.jsonl"),
    )
    try:
        result = seed.ingest_crawled_pages(sdk, pages, org_name="Atlas")
        read = sdk._get_proj().g.ro_query
        names = sorted(
            row[0] for row in read(
                "MATCH (p:Object {objectKind:'product-strategy:product'}) RETURN p.name"
            ).result_set
        )
        assert names == ["Basecamp", "Ink"]
        preview_names = {e.get("name") for e in result["entities"]}
        assert "ink pro" not in preview_names
        assert "Ink Pro" not in preview_names
    finally:
        sdk.close()


def test_website_single_variant_only_page_keeps_the_base_product(monkeypatch, tmp_path):
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    text = "Basecamp Personal is $20/mo for teams."
    monkeypatch.setattr(sdk_mod, "_V2SessionMock", _model(
        [{"name": "Basecamp Personal", "kind": "product-strategy:product",
          "lifecycle": "created"}],
        points=[{"content": text, "quote": text, "pointKind": "statement",
                 "about_entities": ["Basecamp Personal"]}],
    ))
    html = f"<!doctype html><html><head><title>Basecamp</title></head><body><p>{text}</p></body></html>".encode()
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "variant_site.db"),
        event_log_path=str(tmp_path / "variant_site.jsonl"),
    )
    try:
        result = seed.seed_website_spine(
            sdk=sdk, url="https://basecamp.com/", max_pages=1,
            resolver=_resolver_for(),
            transport=_transport({
                ("basecamp.com", "/"): (200, {"content-type": "text/html"}, html)
            }),
        )
        assert result["proposals"]["product"]["name"] == "Basecamp"
        assert result["counts"]["products"] == 1
        assert sdk._get_proj().g.ro_query(
            "MATCH (p:Object {objectKind:'product-strategy:product'}) RETURN p.name"
        ).result_set == [["Basecamp"]]
    finally:
        sdk.close()


def test_website_brand_match_does_not_use_flattened_substring(monkeypatch, tmp_path):
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    text = "Drink costs $20/month."
    monkeypatch.setattr(sdk_mod, "_V2SessionMock", _model(
        [{"name": "Drink", "kind": "product-strategy:product", "lifecycle": "created"}],
        points=[{"content": text, "quote": text, "pointKind": "statement",
                 "about_entities": ["Drink"]}],
    ))
    html = f"<!doctype html><html><head><title>Ink</title></head><body><p>{text}</p></body></html>".encode()
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "substr.db"),
        event_log_path=str(tmp_path / "substr.jsonl"),
    )
    try:
        seed.seed_website_spine(
            sdk=sdk, url="https://ink.example.com/", max_pages=1,
            resolver=_resolver_for(),
            transport=_transport({
                ("ink.example.com", "/"): (200, {"content-type": "text/html"}, html)
            }),
            org_name="Ink",
        )
        read = sdk._get_proj().g.ro_query
        assert read(
            "MATCH (p:Object {objectKind:'product-strategy:product'})-[:ownedBy]->(o) "
            "RETURN p.name, o.name"
        ).result_set == []
        assert read(
            "MATCH (p:Point) WHERE p.content='Drink costs $20/month.' RETURN count(*)"
        ).result_set == [[1]]
    finally:
        sdk.close()


def test_website_defined_term_alias_only_page_synthesizes_target(monkeypatch, tmp_path):
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    text = 'The "Service" means Tortoise. The Service costs $20/month.'
    monkeypatch.setattr(sdk_mod, "_V2SessionMock", _model(
        [{"name": "the Service", "kind": "product-strategy:product",
          "lifecycle": "created"}],
        points=[{"content": "The Service costs $20/month.",
                 "quote": "The Service costs $20/month.",
                 "pointKind": "statement", "about_entities": ["the Service"]}],
    ))
    html = f"<!doctype html><html><head><title>Terms</title></head><body><p>{text}</p></body></html>".encode()
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "defined.db"),
        event_log_path=str(tmp_path / "defined.jsonl"),
    )
    try:
        result = seed.seed_website_spine(
            sdk=sdk, url="https://premiselabs.co/", max_pages=1,
            resolver=_resolver_for(),
            transport=_transport({
                ("premiselabs.co", "/"): (200, {"content-type": "text/html"}, html)
            }),
        )
        assert result["proposals"]["product"]["name"] == "Tortoise"
        read = sdk._get_proj().g.ro_query
        assert read(
            "MATCH (p:Object {objectKind:'product-strategy:product'}) RETURN p.name"
        ).result_set == [["Tortoise"]]
        assert read(
            "MATCH (p:Point)-[:aboutObject]->(o:Object {objectKind:'product-strategy:product'}) "
            "WHERE p.quote = 'The Service costs $20/month.' RETURN o.name"
        ).result_set == [["Tortoise"]]
    finally:
        sdk.close()


def test_website_site_level_commercial_fold_reattaches_each_price_to_its_product(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    quill_price = "Quill Pro costs $20/month."
    ink_price = "Ink Pro costs $25/month."
    pages = [
        (
            seed.CrawledPageRef("https://atlas.example.com/"),
            seed.ParsedPage(
                "Atlas",
                "Atlas makes Quill and Ink. Quill costs $20/month. Ink costs $25/month.",
                (),
            ),
        ),
        (
            seed.CrawledPageRef("https://atlas.example.com/pro"),
            seed.ParsedPage(
                "Pro", f"{quill_price} {ink_price} Workspace has plans.", ()
            ),
        ),
    ]

    class _Model:
        document_mode = True
        provider = "mock"
        last_prompt_tokens = 0
        last_completion_tokens = 0

        def complete(self, *, system, user, max_tokens=None):
            if "ENTITY RESOLUTION" in system:
                return _RESOLUTION_ANSWER(user)
            if quill_price in user:
                return json.dumps({
                    "entities": [
                        {"name": "Pro", "kind": "product-strategy:product",
                         "lifecycle": "created"},
                        {"name": "Workspace", "kind": "product-strategy:feature",
                         "lifecycle": "created"},
                    ],
                    "events": [],
                    "points": [
                        {"content": quill_price, "quote": quill_price,
                         "pointKind": "statement",
                         "about_entities": ["Pro", "Workspace"]},
                        {"content": ink_price, "quote": "",
                         "pointKind": "statement",
                         "about_entities": ["Pro", "Workspace"]},
                    ],
                    "operators": [], "relations": [], "chain_notes": [],
                    "link_before_create": [],
                })
            return json.dumps({
                "entities": [
                    {"name": "Quill", "kind": "product-strategy:product",
                     "lifecycle": "created"},
                    {"name": "Ink", "kind": "product-strategy:product",
                     "lifecycle": "created"},
                ],
                "events": [], "points": [], "operators": [], "relations": [],
                "chain_notes": [], "link_before_create": [],
            })

    monkeypatch.setattr(sdk_mod, "_V2SessionMock", _Model)
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "commercial.db"),
        event_log_path=str(tmp_path / "commercial.jsonl"),
    )
    try:
        result = seed.ingest_crawled_pages(sdk, pages, org_name="Atlas")
        read = sdk._get_proj().g.ro_query
        assert sorted(read(
            "MATCH (p:Object {objectKind:'product-strategy:product'}) RETURN p.name"
        ).result_set) == [["Ink"], ["Quill"]]
        assert read(
            "MATCH (o:Object {objectKind:'product-strategy:feature', name:'Workspace'}) "
            "RETURN count(*)"
        ).result_set == [[1]]
        assert sorted(read(
            "MATCH (p:Point)-[:aboutObject]->(o:Object {objectKind:'product-strategy:product'}) "
            "WHERE p.content IN $contents RETURN o.name, p.content",
            params={"contents": [quill_price, ink_price]},
        ).result_set) == sorted([
            ["Quill", quill_price],
            ["Ink", ink_price],
        ])
        # The empty-quote Ink point keeps its Workspace anchor, so the attach
        # scan cannot rescue it: the commercial-fold branch itself must read
        # content and add the product edge.
        assert sorted(
            row[0] for row in read(
                "MATCH (p:Point {content:$content})-[:aboutObject]->(o:Object) "
                "RETURN o.name",
                params={"content": ink_price},
            ).result_set
        ) == ["Ink", "Workspace"]
        assert not any(e.get("name") == "Pro" for e in result["entities"])
    finally:
        sdk.close()


def test_website_clears_duplicate_canonical_flags_on_reingest(monkeypatch, tmp_path):
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    origin = seed._site_origin("https://atlas.example.com/")
    monkeypatch.setattr(sdk_mod, "_V2SessionMock", _model(
        [{"name": "Ink", "kind": "product-strategy:product", "lifecycle": "created"}],
    ))
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "flags.db"),
        event_log_path=str(tmp_path / "flags.jsonl"),
    )
    try:
        for name in ("Quill", "Ink"):
            sdk.create_entity(
                "object", name, objectKind="product-strategy:product",
                siteOrigin=origin, websiteSeedCanonical=True,
            )
        page = [(
            seed.CrawledPageRef("https://atlas.example.com/"),
            seed.ParsedPage("Atlas", "Ink helps teams.", ()),
        )]
        result = seed.ingest_crawled_pages(sdk, page, org_name="Atlas")
        assert result["proposals"]["product"]["name"] in {"Quill", "Ink"}
        read = sdk._get_proj().g.ro_query
        assert read(
            "MATCH (p:Object {websiteSeedCanonical:true}) RETURN count(*)"
        ).result_set == [[1]]
    finally:
        sdk.close()


def test_website_flagged_variant_without_extracted_product_promotes_base(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    origin = seed._site_origin("https://tortoise.example.com/")
    monkeypatch.setattr(sdk_mod, "_V2SessionMock", _model([]))
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "flagged_noext.db"),
        event_log_path=str(tmp_path / "flagged_noext.jsonl"),
    )
    try:
        sdk.create_entity(
            "object", "Tortoise Cloud", objectKind="product-strategy:product",
            siteOrigin=origin, websiteSeedCanonical=True,
        )
        page = [(
            seed.CrawledPageRef("https://tortoise.example.com/"),
            seed.ParsedPage("Tortoise", "Tortoise helps teams work.", ()),
        )]
        result = seed.ingest_crawled_pages(sdk, page, org_name="Tortoise")
        assert result["proposals"]["product"]["name"] == "Tortoise"
        read = sdk._get_proj().g.ro_query
        assert read(
            "MATCH (p:Object {objectKind:'product-strategy:product'}) RETURN p.name"
        ).result_set == [["Tortoise"]]
        assert read(
            "MATCH (p:Object {websiteSeedCanonical:true}) RETURN count(*)"
        ).result_set == [[1]]
    finally:
        sdk.close()


def test_website_attach_scan_does_not_cross_url_prefix_origins(monkeypatch, tmp_path):
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    price = "Quill costs $20/month."
    monkeypatch.setattr(sdk_mod, "_V2SessionMock", _model(
        [{"name": "Quill", "kind": "product-strategy:product", "lifecycle": "created"}],
        points=[{"content": price, "quote": price, "pointKind": "statement",
                 "about_entities": []}],
    ))
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "prefix.db"),
        event_log_path=str(tmp_path / "prefix.jsonl"),
    )
    try:
        # Community page at a URL that merely starts with https://acme.com.
        sdk.ingest_knowledge(
            text=price, title="Community", source_url="https://acme.community/terms"
        )
        html = (
            b"<!doctype html><html><head><title>Acme</title></head><body>"
            b"<p>Quill helps teams work.</p></body></html>"
        )
        seed.seed_website_spine(
            sdk=sdk, url="https://acme.com/", max_pages=1,
            resolver=_resolver_for(),
            transport=_transport({
                ("acme.com", "/"): (200, {"content-type": "text/html"}, html)
            }),
            org_name="Acme",
        )
        read = sdk._get_proj().g.ro_query
        assert read(
            "MATCH (p:Point)-[:aboutObject]->(o:Object {objectKind:'product-strategy:product'}) "
            "WHERE p.quote = $quote RETURN o.name",
            params={"quote": price},
        ).result_set == []
    finally:
        sdk.close()


def test_website_single_page_deployment_variant_uses_base_product(monkeypatch, tmp_path):
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    text = "Tortoise Cloud is $20/month."
    monkeypatch.setattr(sdk_mod, "_V2SessionMock", _model(
        [{"name": "Tortoise Cloud", "kind": "product-strategy:product",
          "lifecycle": "created"}],
        points=[{"content": text, "quote": text, "pointKind": "statement",
                 "about_entities": ["Tortoise Cloud"]}],
    ))
    html = f"<!doctype html><html><head><title>Tortoise</title></head><body><p>{text}</p></body></html>".encode()
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "variant_page.db"),
        event_log_path=str(tmp_path / "variant_page.jsonl"),
    )
    try:
        result = seed.seed_website_spine(
            sdk=sdk, url="https://tortoise.example.com/", max_pages=1,
            resolver=_resolver_for(),
            transport=_transport({
                ("tortoise.example.com", "/"): (
                    200, {"content-type": "text/html"}, html
                )
            }),
        )
        assert result["proposals"]["product"]["name"] == "Tortoise"
        assert sdk._get_proj().g.ro_query(
            "MATCH (p:Object {objectKind:'product-strategy:product'}) RETURN p.name"
        ).result_set == [["Tortoise"]]
    finally:
        sdk.close()


@pytest.mark.parametrize("reverse", [False, True])
def test_website_attach_scan_attributes_shared_claim_to_all_named_products(
    monkeypatch, tmp_path, reverse
):
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    shared = "Quill and Ink both cost $20/month."
    pages = [
        (
            seed.CrawledPageRef("https://atlas.example.com/"),
            seed.ParsedPage("Atlas", "Quill and Ink are our products.", ()),
        ),
        (
            seed.CrawledPageRef("https://atlas.example.com/pricing"),
            seed.ParsedPage("Pricing - Atlas", shared, ()),
        ),
    ]
    if reverse:
        pages.reverse()

    class _Model:
        document_mode = True
        provider = "mock"
        last_prompt_tokens = 0
        last_completion_tokens = 0

        def complete(self, *, system, user, max_tokens=None):
            if "ENTITY RESOLUTION" in system:
                return _RESOLUTION_ANSWER(user)
            if shared in user:
                return json.dumps({
                    "entities": [], "events": [],
                    "points": [{"content": shared, "quote": shared,
                                "pointKind": "statement", "about_entities": []}],
                    "operators": [], "relations": [], "chain_notes": [],
                    "link_before_create": [],
                })
            return json.dumps({
                "entities": [
                    {"name": "Quill", "kind": "product-strategy:product",
                     "lifecycle": "created"},
                    {"name": "Ink", "kind": "product-strategy:product",
                     "lifecycle": "created"},
                ],
                "events": [], "points": [], "operators": [], "relations": [],
                "chain_notes": [], "link_before_create": [],
            })

    monkeypatch.setattr(sdk_mod, "_V2SessionMock", _Model)
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "shared.db"),
        event_log_path=str(tmp_path / "shared.jsonl"),
    )
    try:
        seed.ingest_crawled_pages(sdk, pages, org_name="Atlas")
        assert sorted(
            row[0] for row in sdk._get_proj().g.ro_query(
                "MATCH (p:Point {content:$content})-[:aboutObject]->(o:Object) "
                "RETURN o.name",
                params={"content": shared},
            ).result_set
        ) == ["Ink", "Quill"]
    finally:
        sdk.close()


def test_website_flagged_deployment_variant_merges_into_base(monkeypatch, tmp_path):
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    origin = seed._site_origin("https://tortoise.example.com/")
    monkeypatch.setattr(sdk_mod, "_V2SessionMock", _model(
        [{"name": "Tortoise", "kind": "product-strategy:product",
          "lifecycle": "created"}],
    ))
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "flagged_variant.db"),
        event_log_path=str(tmp_path / "flagged_variant.jsonl"),
    )
    try:
        old = sdk.create_entity(
            "object", "Tortoise Cloud", objectKind="product-strategy:product",
            siteOrigin=origin, websiteSeedCanonical=True,
        )["node"]
        teams = sdk.create_entity(
            "object", "Teams", objectKind="product-strategy:customerSegment"
        )["node"]
        suite = sdk.create_entity(
            "object", "Suite", objectKind="product-strategy:product"
        )["node"]
        sdk.link_entities("targets", old["id"], teams["id"])
        sdk.link_entities("hasPart", suite["id"], old["id"])
        source = sdk.register_source("https://tortoise.example.com/", "website")
        source_node = source.get("node") or source
        source_id = source_node.get("id")
        if source_id:
            sdk._create_edge("references", source_id, old["id"])
        point = sdk.create_entity(
            "point", "Tortoise Cloud costs $20/month.", pointKind="statement"
        )
        point_node = point.get("node") or {}
        point_id = point_node.get("id") or point.get("id")
        sdk._create_edge("aboutObject", point_id, old["id"])
        vp = sdk.create_entity(
            "object", "Tortoise helps teams work.",
            objectKind="product-strategy:valueProposition",
            status="draft", proposedBy="website_seed", siteOrigin=origin,
            quote="Tortoise helps teams work.",
            sourceUrl="https://tortoise.example.com/",
        )["node"]
        sdk.link_entities("realises", old["id"], vp["id"])
        extractor_vp = sdk.create_entity(
            "object", "Extractor value prop.",
            objectKind="product-strategy:valueProposition",
            status="draft", proposedBy="extract",
            quote="Extractor value prop.",
        )["node"]
        sdk.link_entities("realises", old["id"], extractor_vp["id"])
        page = [(
            seed.CrawledPageRef("https://tortoise.example.com/"),
            seed.ParsedPage("Tortoise", "Tortoise costs $20/month.", ()),
        )]
        result = seed.ingest_crawled_pages(sdk, page, org_name="Tortoise")
        assert result["proposals"]["product"]["name"] == "Tortoise"
        read = sdk._get_proj().g.ro_query
        assert sorted(
            row[0] for row in read(
                "MATCH (p:Object {objectKind:'product-strategy:product'}) RETURN p.name"
            ).result_set
        ) == ["Suite", "Tortoise"]
        assert read(
            "MATCH (p:Point {content:'Tortoise Cloud costs $20/month.'})"
            "-[:aboutObject]->(o:Object {objectKind:'product-strategy:product'}) "
            "RETURN o.name"
        ).result_set == [["Tortoise"]]
        assert read(
            "MATCH (p:Object {websiteSeedCanonical:true}) RETURN count(*)"
        ).result_set == [[1]]
        assert sorted(
            row[0] for row in read(
                "MATCH (p:Object {name:'Tortoise'})-[:realises]->"
                "(v:Object {objectKind:'product-strategy:valueProposition'}) "
                "RETURN v.name"
            ).result_set
        ) == ["Extractor value prop.", "Tortoise helps teams work."]
        assert read(
            "MATCH (:Object {name:'Tortoise'})-[r]->(:Object {name:'Teams'}) "
            "RETURN type(r), r.label"
        ).result_set == [["IMPL", "targets"]]
        assert read(
            "MATCH (:Object {name:'Suite'})-[:hasPart]->(p:Object {name:'Tortoise'}) "
            "RETURN count(*)"
        ).result_set == [[1]]
        assert result["counts"]["products"] == 1
        assert not any(
            e.get("name") == "Tortoise Cloud" for e in result["entities"]
        )
    finally:
        sdk.close()


def test_website_flagged_tier_base_reextract_keeps_the_extracted_base(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    origin = seed._site_origin("https://basecamp.example.com/")
    text = "Basecamp costs $20/month."
    monkeypatch.setattr(sdk_mod, "_V2SessionMock", _model(
        [{"name": "Basecamp", "kind": "product-strategy:product",
          "lifecycle": "created"}],
        points=[{"content": text, "quote": text, "pointKind": "statement",
                 "about_entities": ["Basecamp"]}],
    ))
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "tier_base.db"),
        event_log_path=str(tmp_path / "tier_base.jsonl"),
    )
    try:
        sdk.create_entity(
            "object", "Basecamp Personal", objectKind="product-strategy:product",
            siteOrigin=origin, websiteSeedCanonical=True,
        )
        page = [(
            seed.CrawledPageRef("https://basecamp.example.com/"),
            seed.ParsedPage("Basecamp", f"Basecamp helps teams work. {text}", ()),
        )]
        result = seed.ingest_crawled_pages(sdk, page, org_name="Basecamp")
        assert result["proposals"]["product"]["name"] == "Basecamp"
        read = sdk._get_proj().g.ro_query
        assert read(
            "MATCH (p:Object {objectKind:'product-strategy:product'}) RETURN p.name"
        ).result_set == [["Basecamp"]]
        assert read(
            "MATCH (p:Point {content:$text})-[:aboutObject]->(o:Object) RETURN o.name",
            params={"text": text},
        ).result_set == [["Basecamp"]]
    finally:
        sdk.close()


@pytest.mark.parametrize(
    ("stale_name", "page_title", "page_text", "expected"),
    [
        (
            "Basecamp Personal",
            "Basecamp",
            "Basecamp helps teams work.",
            "Basecamp",
        ),
        (
            "Basecamp 4",
            "Basecamp",
            "Basecamp helps teams work.",
            "Basecamp",
        ),
        (
            "the Service",
            "Tortoise",
            'The "Service" means Tortoise. Tortoise helps teams work.',
            "Tortoise",
        ),
    ],
)
def test_website_flagged_stale_variants_promote_base_without_extraction(
    monkeypatch, tmp_path, stale_name, page_title, page_text, expected
):
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    origin = seed._site_origin("https://basecamp.example.com/")
    monkeypatch.setattr(sdk_mod, "_V2SessionMock", _model([]))
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "stale_variant.db"),
        event_log_path=str(tmp_path / "stale_variant.jsonl"),
    )
    try:
        sdk.create_entity(
            "object", stale_name, objectKind="product-strategy:product",
            siteOrigin=origin, websiteSeedCanonical=True,
        )
        page = [(
            seed.CrawledPageRef("https://basecamp.example.com/"),
            seed.ParsedPage(page_title, page_text, ()),
        )]
        result = seed.ingest_crawled_pages(sdk, page, org_name=page_title)
        assert result["proposals"]["product"]["name"] == expected
        read = sdk._get_proj().g.ro_query
        assert read(
            "MATCH (p:Object {objectKind:'product-strategy:product'}) RETURN p.name"
        ).result_set == [[expected]]
        assert read(
            "MATCH (p:Object {websiteSeedCanonical:true}) RETURN count(*)"
        ).result_set == [[1]]
    finally:
        sdk.close()


@pytest.mark.parametrize("stale_variant", [False, True])
def test_website_product_collision_with_nonproduct_object_creates_one_product(
    monkeypatch, tmp_path, stale_variant
):
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    origin = seed._site_origin("https://tortoise.example.com/")
    model_entities = [] if stale_variant else [
        {"name": "Tortoise", "kind": "product-strategy:product",
         "lifecycle": "created"}
    ]
    monkeypatch.setattr(sdk_mod, "_V2SessionMock", _model(model_entities))
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "collision.db"),
        event_log_path=str(tmp_path / "collision.jsonl"),
    )
    try:
        sdk.create_entity(
            "object", "Tortoise", objectKind="product-strategy:feature"
        )
        if stale_variant:
            sdk.create_entity(
                "object", "Tortoise Cloud", objectKind="product-strategy:product",
                siteOrigin=origin, websiteSeedCanonical=True,
            )
        page = [(
            seed.CrawledPageRef("https://tortoise.example.com/"),
            seed.ParsedPage("Tortoise", "Tortoise helps teams work.", ()),
        )]
        result = seed.ingest_crawled_pages(sdk, page, org_name="Tortoise")
        read = sdk._get_proj().g.ro_query
        products = read(
            "MATCH (p:Object {objectKind:'product-strategy:product'}) RETURN p.name"
        ).result_set
        assert len(products) == 1, products
        assert products[0][0].startswith("Tortoise")
        assert result["proposals"]["product"] is not None
        assert result["counts"]["products"] == 1
        assert read(
            "MATCH (o:Object {objectKind:'product-strategy:feature', name:'Tortoise'}) "
            "RETURN count(*)"
        ).result_set == [[1]]
    finally:
        sdk.close()
