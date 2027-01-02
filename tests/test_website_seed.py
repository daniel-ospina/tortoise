"""D1/D2 website onboarding seed: anchors, crawl hygiene, and proposals (#17067)."""
from __future__ import annotations

import json
import os
import socket
from contextlib import suppress
from urllib.parse import urlsplit

import pytest

os.environ.setdefault("TORTOISE_SECRET_PEPPER", "test-static-pepper")
os.environ.setdefault("RATE_LIMIT_DISABLED", "1")

import tortoise.sdk as sdk_mod
import tortoise.website_seed as seed
from tortoise.sdk import TortoiseSDK

PUBLIC_IP = "93.184.216.34"

HOMEPAGE_HTML = b"""<!doctype html>
<html><head><title>Acme Tools</title></head>
<body>
<h1>Acme Tools</h1>
<p>Acme Tools helps operations teams fix Slow handoffs with one Shared workspace.</p>
<nav>
  <a href="/product">Product</a>
  <a href="/pricing">Pricing</a>
  <a href="/dpa">DPA</a>
  <a href="/tos">Terms</a>
  <a href="/terms-of-service">Terms of service</a>
  <a href="/subprocessors">Subprocessors</a>
  <a href="/gdpr">GDPR</a>
  <a href="/security">Security</a>
  <a href="/compliance">Compliance</a>
  <a href="/imprint">Imprint</a>
</nav>
</body></html>"""


def _resolver_for(address: str = PUBLIC_IP):
    def resolve(host, port, *, type=None):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, port))]

    return resolve


def _transport(routes):
    def get(pinned_url: str, *, host_header: str, sni: str | None, timeout_s: float,
            max_bytes: int, accept: str):
        parts = urlsplit(pinned_url)
        host = host_header.split(":", 1)[0].lower()
        status, headers, body = routes.get(
            (host, parts.path or "/"),
            (404, {"content-type": "text/html"}, b"not found"),
        )
        return status, headers, body

    return get


_DEFAULT_RESOLUTION_ANSWER = sdk_mod._V2SessionMock._resolution_answer


class _WebsiteMockModel:
    document_mode = True
    provider = "mock"
    last_prompt_tokens = 0
    last_completion_tokens = 0

    def complete(self, *, system: str, user: str, max_tokens: int | None = None) -> str:
        self.last_prompt_tokens = max(1, (len(system) + len(user)) // 4)
        self.last_completion_tokens = 1
        if "NEW ENTITY NAMES:" in user:
            return _DEFAULT_RESOLUTION_ANSWER(user)
        return json.dumps({
            "entities": [
                {"name": "Acme Tools", "kind": "product-strategy:product",
                 "lifecycle": "created", "note": "A workspace product"},
                {"name": "Acme Tools", "kind": "product-strategy:product",
                 "lifecycle": "created", "note": "Duplicate product"},
                {"name": "Operations teams", "kind": "product-strategy:customerSegment",
                 "lifecycle": "created", "note": "A segment"},
                {"name": "Globex", "kind": "product-strategy:customer",
                 "lifecycle": "created", "note": "A logo customer"},
                {"name": "Slow handoffs", "kind": "product-strategy:customerProblem",
                 "lifecycle": "created", "note": "Handoffs are slow"},
                {"name": "Shared workspace", "kind": "product-strategy:feature",
                 "lifecycle": "created", "note": "A shared place to work"},
            ],
            "events": [],
            "points": [{
                "content": "Acme Tools helps operations teams fix Slow handoffs with one Shared workspace.",
                "pointKind": "statement",
                "about_entities": [
                    "Acme Tools", "Operations teams", "Globex",
                    "Slow handoffs", "Shared workspace",
                ],
                "quote": "Acme Tools helps operations teams fix Slow handoffs with one Shared workspace.",
            }],
            "operators": [],
            "relations": [],
            "chain_notes": [],
            "link_before_create": [],
        })


def test_legal_links_are_excluded_and_pricing_is_not_above_product():
    for word in (
        "dpa", "tos", "terms-of-service", "subprocessors", "gdpr",
        "security", "compliance", "imprint",
    ):
        assert word in seed._EXCLUDED_LINK_WORDS
        assert seed._link_score(f"https://example.com/{word}") == -1
    assert seed._link_score("https://example.com/product") > seed._link_score(
        "https://example.com/pricing"
    )
    assert seed._link_score("https://example.com/features") > seed._link_score(
        "https://example.com/pricing"
    )

    parsed = seed.extract_readable_text(
        HOMEPAGE_HTML, content_type="text/html", base_url="https://example.com/"
    )
    selected = seed._select_candidate_links(
        parsed.links, homepage_url="https://example.com/", skip_keys=set()
    )
    assert "https://example.com/product" in selected
    for no_link in ("dpa", "tos", "terms-of-service", "subprocessors", "gdpr",
                    "security", "compliance", "imprint"):
        assert f"https://example.com/{no_link}" not in selected


def test_classify_entity_bucket_never_treats_a_customer_logo_as_a_segment():
    assert seed.classify_entity_bucket("product-strategy:customer") == "other"
    assert seed.classify_entity_bucket("core:user") == "other"
    assert seed.classify_entity_bucket("product-strategy:customerSegment") == "segments"
    assert seed.classify_entity_bucket("gtm:icp") == "segments"


def test_website_seed_creates_deterministic_anchors_proposals_and_prunes_segments(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    monkeypatch.setattr(sdk_mod, "_V2SessionMock", _WebsiteMockModel)
    routes = {
        ("example.com", "/"): (200, {"content-type": "text/html"}, HOMEPAGE_HTML),
    }
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "seed.db"),
        event_log_path=str(tmp_path / "seed.jsonl"),
    )
    try:
        result = seed.seed_website_spine(
            sdk=sdk,
            url="https://example.com/",
            max_pages=1,
            resolver=_resolver_for(),
            transport=_transport(routes),
            org_name="Acme",
            user_name="Alex Rivera",
            user_id="user-1",
        )

        anchors = result["anchors"]
        assert anchors["organization"]["name"] == "Acme"
        assert anchors["person"]["name"] == "Alex Rivera"
        assert anchors["website"]["kind"] == "marketing:channel"

        g = sdk._get_proj().g
        org_rows = g.ro_query(
            "MATCH (s:Subject {subjectKind: 'organization'}) RETURN s.id, s.name"
        ).result_set
        assert len(org_rows) == 1
        org_id = org_rows[0][0]
        person_rows = g.ro_query(
            "MATCH (s:Subject {subjectKind: 'naturalPerson'}) RETURN s.id"
        ).result_set
        assert len(person_rows) == 1
        member_rows = g.ro_query(
            "MATCH (p:Subject)-[:memberOf]->(o:Subject) "
            "RETURN coalesce(p.id, p.eventId), coalesce(o.id, o.eventId)"
        ).result_set
        assert (person_rows[0][0], org_id) in {tuple(row) for row in member_rows}

        channel_rows = g.ro_query(
            "MATCH (o:Object {objectKind: 'marketing:channel'}) RETURN o.id, o.url"
        ).result_set
        assert len(channel_rows) == 1
        channel_id = channel_rows[0][0]
        owned_rows = g.ro_query(
            "MATCH (o:Object {id: $cid})-[:ownedBy]->(s:Subject) RETURN s.id",
            params={"cid": channel_id},
        ).result_set
        assert [row[0] for row in owned_rows] == [org_id]
        source_refs = g.ro_query(
            "MATCH (s:Source)-[:references]->(o:Object {id: $cid}) RETURN count(s)",
            params={"cid": channel_id},
        ).result_set
        assert int(source_refs[0][0]) >= 1

        # Customer segments and customer logos are not auto-added.
        segment_rows = g.ro_query(
            "MATCH (n) WHERE n.objectKind = 'product-strategy:customerSegment' "
            "OR n.subjectKind = 'product-strategy:customer' OR n.objectKind = 'product-strategy:customer' "
            "RETURN count(n)"
        ).result_set
        assert int(segment_rows[0][0]) == 0
        assert result["counts"]["segments"] == 0
        product_rows = g.ro_query(
            "MATCH (n:Object {objectKind: 'product-strategy:product'}) RETURN count(n), collect(n.name)"
        ).result_set
        assert int(product_rows[0][0]) == 1
        assert product_rows[0][1] == ["Acme Tools"]

        proposal = result["proposals"]["value_proposition"]
        assert proposal["status"] == "draft"
        assert proposal["quote"] in (
            "Acme Tools helps operations teams fix Slow handoffs with one Shared workspace."
        )
        assert proposal["text"] == proposal["quote"]
        assert proposal["source_url"] == "https://example.com/"

        # Re-seeding is idempotent: one org, one channel, one product, one VP draft.
        again = seed.seed_website_spine(
            sdk=sdk,
            url="https://example.com/",
            max_pages=1,
            resolver=_resolver_for(),
            transport=_transport(routes),
        )
        assert again["anchors"]["website"]["id"] == channel_id
        assert again["proposals"]["value_proposition"]["id"] == proposal["id"]
        assert int(g.ro_query(
            "MATCH (n:Object {objectKind: 'marketing:channel'}) RETURN count(n)"
        ).result_set[0][0]) == 1
        assert int(g.ro_query(
            "MATCH (n:Object {objectKind: 'product-strategy:valueProposition'}) RETURN count(n)"
        ).result_set[0][0]) == 1
    finally:
        sdk.close()


def test_value_proposition_quote_is_verbatim_from_homepage_text():
    text = "Welcome\nAcme Tools helps operations teams fix Slow handoffs with one Shared workspace."
    proposal = seed._propose_value_proposition(text, "Acme Tools")
    assert proposal is not None
    assert proposal["quote"] in text
    assert proposal["quote"] == "Acme Tools helps operations teams fix Slow handoffs with one Shared workspace."


def test_org_id_namespace_is_used_for_created_anchor_and_reused_on_reseed(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    monkeypatch.setattr(sdk_mod, "_V2SessionMock", _WebsiteMockModel)
    routes = {
        ("example.com", "/"): (200, {"content-type": "text/html"}, HOMEPAGE_HTML),
    }
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "org.db"),
        event_log_path=str(tmp_path / "org.jsonl"),
        namespace="test_org_9",
    )
    try:
        result = seed.seed_website_spine(
            sdk=sdk,
            url="https://example.com/",
            max_pages=1,
            resolver=_resolver_for(),
            transport=_transport(routes),
        )
        g = sdk._get_proj().g
        org_rows = g.ro_query(
            "MATCH (s:Subject {subjectKind: 'organization'}) RETURN s.id, s.org_id"
        ).result_set
        assert len(org_rows) == 1
        assert org_rows[0][1] == "test_org_9"
        assert result["anchors"]["organization"]["id"] == org_rows[0][0]
    finally:
        sdk.close()


def test_identity_mismatch_does_not_adopt_another_org_or_person(monkeypatch, tmp_path):
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    monkeypatch.setattr(sdk_mod, "_V2SessionMock", _WebsiteMockModel)
    routes = {
        ("example.com", "/"): (200, {"content-type": "text/html"}, HOMEPAGE_HTML),
    }
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "ident.db"),
        event_log_path=str(tmp_path / "ident.jsonl"),
        namespace="org-target",
    )
    try:
        other_org = sdk.create_entity(
            "subject", "Other Org", subjectKind="organization", org_id="org-other"
        )["node"]
        other_person = sdk.create_entity(
            "subject", "Other Person", subjectKind="naturalPerson",
            user_id="user-other", email="shared@example.com",
        )["node"]
        result = seed.seed_website_spine(
            sdk=sdk,
            url="https://example.com/",
            max_pages=1,
            resolver=_resolver_for(),
            transport=_transport(routes),
            user_id="user-target",
            person_email="shared@example.com",
        )
        org_id = result["anchors"]["organization"]["id"]
        assert org_id != other_org["id"]
        assert result["anchors"]["person"] is None
        g = sdk._get_proj().g
        rows = g.ro_query(
            "MATCH (p:Subject)-[:memberOf]->(o:Subject) "
            "RETURN coalesce(p.id, p.eventId), coalesce(o.id, o.eventId)"
        ).result_set
        assert all(p != other_person["id"] for p, _ in rows)
    finally:
        sdk.close()


def test_reseed_preserves_preexisting_products_and_segments_and_visibility(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    monkeypatch.setattr(sdk_mod, "_V2SessionMock", _WebsiteMockModel)
    routes = {
        ("example.com", "/"): (200, {"content-type": "text/html"}, HOMEPAGE_HTML),
    }
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "preserve.db"),
        event_log_path=str(tmp_path / "preserve.jsonl"),
    )
    try:
        first = seed.seed_website_spine(
            sdk=sdk,
            url="https://example.com/",
            max_pages=1,
            resolver=_resolver_for(),
            transport=_transport(routes),
        )
        g = sdk._get_proj().g
        legacy = sdk.create_entity(
            "object",
            "Legacy Product",
            objectKind="product-strategy:product",
            source={"url": "https://example.com/", "sourceKind": "website"},
        )["node"]
        segment = sdk.create_entity(
            "object",
            "Curated Segment",
            objectKind="product-strategy:customerSegment",
            source={"url": "https://example.com/", "sourceKind": "website"},
        )["node"]
        again = seed.seed_website_spine(
            sdk=sdk,
            url="https://example.com/",
            max_pages=1,
            resolver=_resolver_for(),
            transport=_transport(routes),
        )
        assert again["proposals"]["value_proposition"]["id"] == first["proposals"]["value_proposition"]["id"]
        assert int(g.ro_query(
            "MATCH (n {id: $id}) RETURN count(n)", params={"id": legacy["id"]}
        ).result_set[0][0]) == 1
        assert int(g.ro_query(
            "MATCH (n {id: $id}) RETURN count(n)", params={"id": segment["id"]}
        ).result_set[0][0]) == 1

        class _Policy:
            allowed_ids = frozenset({first["proposals"]["product"]["id"]})

            def allows_node(self, entity_id):
                return entity_id in self.allowed_ids

        filtered = seed.filter_preview_for_visibility(first, _Policy())
        assert filtered["anchors"]["website"] is None
        assert filtered["proposals"]["value_proposition"] is None
        assert filtered["proposals"]["product"]["id"] == first["proposals"]["product"]["id"]
    finally:
        sdk.close()


def test_snapshot_read_failure_skips_pruning(monkeypatch, tmp_path):
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    monkeypatch.setattr(sdk_mod, "_V2SessionMock", _WebsiteMockModel)
    routes = {
        ("example.com", "/"): (200, {"content-type": "text/html"}, HOMEPAGE_HTML),
    }
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "snapshot.db"),
        event_log_path=str(tmp_path / "snapshot.jsonl"),
    )
    try:
        existing = sdk.create_entity(
            "object", "Existing Segment", objectKind="product-strategy:customerSegment"
        )["node"]
        monkeypatch.setattr(seed, "_entity_kind_snapshot", lambda _sdk: None)
        seed.seed_website_spine(
            sdk=sdk,
            url="https://example.com/",
            max_pages=1,
            resolver=_resolver_for(),
            transport=_transport(routes),
        )
        g = sdk._get_proj().g
        assert int(g.ro_query(
            "MATCH (n {id: $id}) RETURN count(n)", params={"id": existing["id"]}
        ).result_set[0][0]) == 1
        # The newly extracted segment must also survive when the snapshot read
        # fails: pruning cannot decide what is new without it.
        assert int(g.ro_query(
            "MATCH (n:Object {name: 'Operations teams'}) RETURN count(n)"
        ).result_set[0][0]) == 1
    finally:
        sdk.close()


def test_route_per_page_call_shape_reuses_org_and_only_homepage_proposes(
    monkeypatch, tmp_path
):
    from tortoise.sdk import _current_actor_user_id

    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    monkeypatch.setattr(sdk_mod, "_V2SessionMock", _WebsiteMockModel)
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "route.db"),
        event_log_path=str(tmp_path / "route.jsonl"),
        namespace="org-route",
    )
    token = _current_actor_user_id.set("user-route")
    try:
        org = sdk.create_entity(
            "subject", "Acme Org", subjectKind="organization", org_id="org-route"
        )["node"]
        person = sdk.create_entity(
            "subject", "Route User", subjectKind="naturalPerson", user_id="user-route"
        )["node"]
        home = _transport({
            ("example.com", "/"): (200, {"content-type": "text/html"}, HOMEPAGE_HTML),
        })
        pages, warnings = seed.crawl_website_pages(
            url="https://example.com/", max_pages=1, resolver=_resolver_for(), transport=home
        )
        first = seed.ingest_crawled_pages(sdk, pages, initial_warnings=warnings)
        assert first["anchors"]["organization"]["id"] == org["id"]
        assert first["anchors"]["person"]["id"] == person["id"]
        assert first["proposals"]["value_proposition"] is not None

        secondary = [(
            seed.CrawledPageRef(url="https://example.com/product"),
            seed.ParsedPage("Acme Product", "A secondary page with no value proposition here at all.", ()),
        )]
        second = seed.ingest_crawled_pages(sdk, secondary)
        assert second["anchors"]["website"]["id"] == first["anchors"]["website"]["id"]
        assert second["proposals"]["value_proposition"]["id"] == first["proposals"]["value_proposition"]["id"]
        # Without the first page's draft, a secondary page must not mint a new
        # value-proposition proposal (allow_new_proposal guard).
        sdk.delete_knowledge(first["proposals"]["value_proposition"]["id"])
        third = seed.ingest_crawled_pages(sdk, secondary)
        assert third["proposals"]["value_proposition"] is None
        g = sdk._get_proj().g
        assert int(g.ro_query(
            "MATCH (s:Source)-[:references]->(o:Object {objectKind: 'marketing:channel'}) "
            "RETURN count(DISTINCT o)"
        ).result_set[0][0]) == 1
    finally:
        _current_actor_user_id.reset(token)
        sdk.close()


def test_direct_ingest_visibility_filters_anchors_and_proposals(monkeypatch, tmp_path):
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    monkeypatch.setattr(sdk_mod, "_V2SessionMock", _WebsiteMockModel)
    routes = {
        ("example.com", "/"): (200, {"content-type": "text/html"}, HOMEPAGE_HTML),
    }
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "vis2.db"),
        event_log_path=str(tmp_path / "vis2.jsonl"),
    )
    try:
        pages, warnings = seed.crawl_website_pages(
            url="https://example.com/", max_pages=1,
            resolver=_resolver_for(), transport=_transport(routes),
        )

        class _Policy:
            allowed_ids = frozenset({"nothing-allowed"})

            def allows_node(self, entity_id):
                return entity_id in self.allowed_ids

        result = seed.ingest_crawled_pages(
            sdk, pages, initial_warnings=warnings, visibility=_Policy()
        )
        assert result["entities"] == []
        assert result["anchors"]["website"] is None
        assert result["proposals"]["product"] is None
        assert result["proposals"]["value_proposition"] is None
    finally:
        sdk.close()


def test_same_name_holders_are_never_overwritten_by_seed_creation(monkeypatch, tmp_path):
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    monkeypatch.setattr(sdk_mod, "_V2SessionMock", _WebsiteMockModel)
    routes = {
        ("example.com", "/"): (200, {"content-type": "text/html"}, HOMEPAGE_HTML),
    }
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "collide.db"),
        event_log_path=str(tmp_path / "collide.jsonl"),
        namespace="org-target",
    )
    try:
        other_org = sdk.create_entity(
            "subject", "Acme  Tools.", subjectKind="organization", org_id="org-other"
        )["node"]
        other_person = sdk.create_entity(
            "subject", "Alex  Rivera.", subjectKind="naturalPerson", user_id="user-other"
        )["node"]
        feature = sdk.create_entity(
            "object", "Acme  Tools.", objectKind="product-strategy:feature"
        )["node"]
        result = seed.seed_website_spine(
            sdk=sdk,
            url="https://example.com/",
            max_pages=1,
            resolver=_resolver_for(),
            transport=_transport(routes),
            org_name="Acme Tools",
            user_name="Alex Rivera",
            user_id="user-target",
        )
        g = sdk._get_proj().g
        assert result["anchors"]["organization"]["id"] != other_org["id"]
        assert result["anchors"]["person"]["id"] != other_person["id"]
        props = {
            row[0]: (row[1], row[2])
            for row in g.ro_query(
                "MATCH (n) RETURN n.id, n.org_id, n.user_id"
            ).result_set
        }
        assert props[other_org["id"]][0] == "org-other"
        assert props[other_person["id"]][1] == "user-other"
        feature_props = g.ro_query(
            "MATCH (n {id: $id}) RETURN n.objectKind", params={"id": feature["id"]}
        ).result_set
        assert feature_props[0][0] == "product-strategy:feature"
        product_id = result["proposals"]["product"]["id"]
        assert product_id != feature["id"]
        product_props = g.ro_query(
            "MATCH (n {id: $id}) RETURN n.objectKind", params={"id": product_id}
        ).result_set
        assert product_props[0][0] == "product-strategy:product"
    finally:
        sdk.close()


def _model_with(
    entities: list[dict],
    points: list[dict] | None = None,
    relations: list[dict] | None = None,
):
    class _Model:
        document_mode = True
        provider = "mock"
        last_prompt_tokens = 0
        last_completion_tokens = 0

        def complete(self, *, system, user, max_tokens=None):
            self.last_prompt_tokens = max(1, (len(system) + len(user)) // 4)
            self.last_completion_tokens = 1
            if "NEW ENTITY NAMES:" in user:
                return _DEFAULT_RESOLUTION_ANSWER(user)
            return json.dumps({
                "entities": entities,
                "events": [],
                "points": points or [],
                "operators": [],
                "relations": relations or [],
                "chain_notes": [],
                "link_before_create": [],
            })

    return _Model


def test_owner_boundary_keeps_host_team_with_role_and_drops_customers(monkeypatch, tmp_path):
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    model = _model_with([
        {"name": "Acme Tools", "kind": "product-strategy:product",
         "lifecycle": "created", "note": "A workspace product"},
        {"name": "Jane Doe", "kind": "core:naturalPerson",
         "lifecycle": "created", "note": "Team member"},
        {"name": "Bob Smith", "kind": "core:naturalPerson",
         "lifecycle": "created", "note": "Customer quote author"},
        {"name": "Carol Diaz", "kind": "core:naturalPerson",
         "lifecycle": "created", "note": "Quote author without company"},
        {"name": "Sam Lee", "kind": "core:naturalPerson",
         "lifecycle": "created", "note": "Non-executive team member"},
        {"name": "Ana Ruiz", "kind": "core:naturalPerson",
         "lifecycle": "created", "note": "Customer-facing title on team"},
        {"name": "Globex", "kind": "core:organization",
         "lifecycle": "created", "note": "A named customer"},
    ])
    monkeypatch.setattr(sdk_mod, "_V2SessionMock", model)
    homepage = b"""<!doctype html><html><head><title>Acme Tools</title></head><body>
    <nav><a href="/team">Team</a></nav>
    <p>Acme Tools helps operations teams fix Slow handoffs.</p>
    <p>"Great tool." &mdash; Bob Smith, Head of Ops at Globex</p>
    <p>"Love it." &mdash; Carol Diaz, Head of Ops</p>
    </body></html>"""
    team = b"""<!doctype html><html><head><title>Team - Acme Tools</title></head><body>
    <p>Jane Doe, Head of Product</p>
    <p>Sam Lee, Software Engineer</p>
    <p>Ana Ruiz, Head of Product &amp; Customer Success</p>
    </body></html>"""
    routes = {
        ("example.com", "/"): (200, {"content-type": "text/html"}, homepage),
        ("example.com", "/team"): (200, {"content-type": "text/html"}, team),
    }
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "boundary.db"),
        event_log_path=str(tmp_path / "boundary.jsonl"),
    )
    try:
        seed.seed_website_spine(
            sdk=sdk, url="https://example.com/", max_pages=2,
            resolver=_resolver_for(), transport=_transport(routes), org_name="Acme",
        )
        g = sdk._get_proj().g
        people = {
            row[0]
            for row in g.ro_query(
                "MATCH (s:Subject) "
                "WHERE s.subjectKind IN ['naturalPerson', 'core:naturalPerson'] "
                "RETURN s.name"
            ).result_set
        }
        assert {"Jane Doe", "Sam Lee", "Ana Ruiz"} <= people
        assert "Bob Smith" not in people
        assert "Carol Diaz" not in people
        orgs = [
            row[0]
            for row in g.ro_query(
                "MATCH (s:Subject) "
                "WHERE s.subjectKind IN ['organization', 'core:organization'] "
                "RETURN s.name"
            ).result_set
        ]
        assert "Globex" not in orgs
        assert len(orgs) == 1
        member = g.ro_query(
            "MATCH (p:Subject {name: 'Jane Doe'})-[:memberOf]->(o:Subject) "
            "RETURN o.subjectKind"
        ).result_set
        assert [row[0] for row in member] == ["organization"]
        roles = g.ro_query(
            "MATCH (p:Subject {name: 'Jane Doe'})-[:holdsRole]->(r:Subject {subjectKind: 'role'}) "
            "RETURN r.name"
        ).result_set
        assert [row[0] for row in roles] == ["Head of Product"]
        sam_roles = g.ro_query(
            "MATCH (p:Subject {name: 'Sam Lee'})-[:holdsRole]->(r:Subject {subjectKind: 'role'}) "
            "RETURN r.name"
        ).result_set
        assert [row[0] for row in sam_roles] == ["Software Engineer"]
    finally:
        sdk.close()


def test_per_page_route_ingest_keeps_one_canonical_product(monkeypatch, tmp_path):
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")

    class _TieredModel(_WebsiteMockModel):
        def complete(self, *, system, user, max_tokens=None):
            name = "Starter" if "Starter pricing" in user else "Acme Tools"
            return json.dumps({
                "entities": [
                    {"name": name, "kind": "product-strategy:product",
                     "lifecycle": "created", "note": "A product"},
                ],
                "events": [],
                "points": [],
                "operators": [],
                "relations": [],
                "chain_notes": [],
                "link_before_create": [],
            })

    monkeypatch.setattr(sdk_mod, "_V2SessionMock", _TieredModel)
    home = b"""<!doctype html><html><head><title>Acme Tools</title></head><body>
    <p>Acme Tools helps operations teams fix Slow handoffs.</p>
    <a href="/pricing">Pricing</a></body></html>"""
    pricing = b"""<!doctype html><html><head><title>Pricing - Acme Tools</title></head><body>
    <p>Starter pricing plan for small teams.</p></body></html>"""
    routes = {
        ("example.com", "/"): (200, {"content-type": "text/html"}, home),
        ("example.com", "/pricing"): (200, {"content-type": "text/html"}, pricing),
    }
    pages, _warnings = seed.crawl_website_pages(
        url="https://example.com/", max_pages=2,
        resolver=_resolver_for(), transport=_transport(routes),
    )
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "route2.db"),
        event_log_path=str(tmp_path / "route2.jsonl"),
    )
    try:
        results = []
        for page in pages:
            results.append(seed.ingest_crawled_pages(sdk, [page], initial_warnings=[]))
        merged = seed.merge_page_results(results)
        assert merged["proposals"]["product"]["name"] == "Acme Tools"
        g = sdk._get_proj().g
        names = [
            row[0]
            for row in g.ro_query(
                "MATCH (n:Object {objectKind: 'product-strategy:product'}) RETURN n.name"
            ).result_set
        ]
        assert names == ["Acme Tools"]
    finally:
        sdk.close()


def test_canonical_product_prefers_extracted_product_and_prunes_orphans(monkeypatch, tmp_path):
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    model = _model_with(
        [
            {"name": "Acme Tools", "kind": "product-strategy:product",
             "lifecycle": "created", "note": "Product"},
            {"name": "Beta Addon", "kind": "product-strategy:product",
             "lifecycle": "created", "note": "Pricing tier noise"},
        ],
        points=[],
    )
    monkeypatch.setattr(sdk_mod, "_V2SessionMock", model)
    html = b"""<!doctype html><html><head><title>Home - Acme</title></head><body>
    <p>Acme Tools helps operations teams fix Slow handoffs.</p></body></html>"""
    routes = {("example.com", "/"): (200, {"content-type": "text/html"}, html)}
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "product.db"),
        event_log_path=str(tmp_path / "product.jsonl"),
    )
    try:
        result = seed.seed_website_spine(
            sdk=sdk, url="https://example.com/", max_pages=1,
            resolver=_resolver_for(), transport=_transport(routes),
        )
        g = sdk._get_proj().g
        names = [
            row[0]
            for row in g.ro_query(
                "MATCH (n:Object {objectKind: 'product-strategy:product'}) RETURN n.name"
            ).result_set
        ]
        assert names == ["Acme Tools"]
        assert result["proposals"]["product"]["name"] == "Acme Tools"
        assert result["anchors"]["organization"]["name"] == "Acme"
    finally:
        sdk.close()


def test_email_match_never_adopts_a_person_with_a_different_user_id(tmp_path):
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "ident-email.db"),
        event_log_path=str(tmp_path / "ident-email.jsonl"),
    )
    try:
        other = sdk.create_entity(
            "subject", "Jean Other", subjectKind="naturalPerson",
            user_id="user-other", email="jean@example.com",
        )["node"]
        anchors = seed._ensure_identity_anchors(
            sdk,
            homepage_url="https://example.com/",
            homepage_title="Acme",
            org_id="org-1",
            user_name="Jean Attempt",
            person_email="jean@example.com",
            snapshot=seed._graph_snapshot(sdk),
        )
        assert anchors["person"] is not None
        assert anchors["person"]["id"] != other["id"]
        g = sdk._get_proj().g
        linked = g.ro_query(
            "MATCH (p:Subject {id: $pid})-[:memberOf]->(:Subject) RETURN count(*)",
            params={"pid": other["id"]},
        ).result_set
        assert int(linked[0][0]) == 0
    finally:
        sdk.close()


def test_person_creation_is_idempotent_for_name_only_and_ambient_actor(
    monkeypatch, tmp_path
):
    from tortoise.sdk import _current_actor_user_id

    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    monkeypatch.setattr(sdk_mod, "_V2SessionMock", _WebsiteMockModel)
    routes = {
        ("example.com", "/"): (200, {"content-type": "text/html"}, HOMEPAGE_HTML),
    }
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "person.db"),
        event_log_path=str(tmp_path / "person.jsonl"),
    )
    try:
        for _ in range(2):
            seed.seed_website_spine(
                sdk=sdk,
                url="https://example.com/",
                max_pages=1,
                resolver=_resolver_for(),
                transport=_transport(routes),
                user_name="Alex Rivera",
            )
        token = _current_actor_user_id.set("actor-123")
        try:
            seed.seed_website_spine(
                sdk=sdk,
                url="https://example.com/",
                max_pages=1,
                resolver=_resolver_for(),
                transport=_transport(routes),
                user_name="Sam Lee",
            )
            seed.seed_website_spine(
                sdk=sdk,
                url="https://example.com/",
                max_pages=1,
                resolver=_resolver_for(),
                transport=_transport(routes),
            )
        finally:
            _current_actor_user_id.reset(token)
        g = sdk._get_proj().g
        names = g.ro_query(
            "MATCH (s:Subject {subjectKind: 'naturalPerson'}) RETURN s.name, s.user_id"
        ).result_set
        assert [row[0] for row in names].count("Alex Rivera") == 1
        assert [row[0] for row in names].count("Sam Lee") == 1
        members = g.ro_query(
            "MATCH (p:Subject)-[:memberOf]->(o:Subject) RETURN count(p)"
        ).result_set
        assert int(members[0][0]) == 2
        sam = next(row for row in names if row[0] == "Sam Lee")
        assert sam[1] == "actor-123"
    finally:
        sdk.close()


def test_per_graph_org_name_reuses_onboarding_org_anchor(monkeypatch, tmp_path):
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    monkeypatch.setattr(sdk_mod, "_V2SessionMock", _WebsiteMockModel)
    routes = {
        ("example.com", "/"): (200, {"content-type": "text/html"}, HOMEPAGE_HTML),
    }
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "pergraph.db"),
        event_log_path=str(tmp_path / "pergraph.jsonl"),
        graph_name="org_acme_g_0123456789abcdef",
    )
    try:
        org = sdk.create_entity(
            "subject", "Acme Org", subjectKind="organization", org_id="acme"
        )["node"]
        result = seed.seed_website_spine(
            sdk=sdk,
            url="https://example.com/",
            max_pages=1,
            resolver=_resolver_for(),
            transport=_transport(routes),
        )
        assert result["anchors"]["organization"]["id"] == org["id"]
        g = sdk._get_proj().g
        orgs = g.ro_query(
            "MATCH (s:Subject {subjectKind: 'organization'}) RETURN count(s)"
        ).result_set
        assert int(orgs[0][0]) == 1
        owned = g.ro_query(
            "MATCH (o:Object {objectKind: 'marketing:channel'})-[:ownedBy]->(s:Subject) "
            "RETURN s.id"
        ).result_set
        assert [row[0] for row in owned] == [org["id"]]
    finally:
        sdk.close()


def test_per_page_ingest_keeps_one_canonical_product(monkeypatch, tmp_path):
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "twopage.db"),
        event_log_path=str(tmp_path / "twopage.jsonl"),
    )
    try:
        pages1, w1 = seed.crawl_website_pages(
            url="https://example.com/", max_pages=1,
            resolver=_resolver_for(), transport=_transport({
                ("example.com", "/"): (200, {"content-type": "text/html"}, HOMEPAGE_HTML),
            }),
        )
        monkeypatch.setattr(
            sdk_mod, "_V2SessionMock",
            _model_with([{"name": "Acme Tools", "kind": "product-strategy:product",
                          "lifecycle": "created", "note": "Product"}]),
        )
        first = seed.ingest_crawled_pages(sdk, pages1, initial_warnings=w1)

        page2 = [(
            seed.CrawledPageRef(url="https://example.com/product"),
            seed.ParsedPage("Acme Product", "More about the product.", ()),
        )]
        monkeypatch.setattr(
            sdk_mod, "_V2SessionMock",
            _model_with([{"name": "Acme Platform", "kind": "product-strategy:product",
                          "lifecycle": "created", "note": "Another product"}]),
        )
        second = seed.ingest_crawled_pages(sdk, page2)
        assert second["proposals"]["product"]["id"] == first["proposals"]["product"]["id"]
        assert second["proposals"]["product"]["name"] == "Acme Tools"
        g = sdk._get_proj().g
        names = [
            row[0]
            for row in g.ro_query(
                "MATCH (n:Object {objectKind: 'product-strategy:product'}) RETURN n.name"
            ).result_set
        ]
        assert names == ["Acme Tools"]
    finally:
        sdk.close()


def test_name_only_person_match_does_not_adopt_an_identified_user(monkeypatch, tmp_path):
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    monkeypatch.setattr(sdk_mod, "_V2SessionMock", _WebsiteMockModel)
    routes = {
        ("example.com", "/"): (200, {"content-type": "text/html"}, HOMEPAGE_HTML),
    }
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "nameonly.db"),
        event_log_path=str(tmp_path / "nameonly.jsonl"),
    )
    try:
        other = sdk.create_entity(
            "subject", "Alex Rivera", subjectKind="naturalPerson", user_id="user-other"
        )["node"]
        result = seed.seed_website_spine(
            sdk=sdk,
            url="https://example.com/",
            max_pages=1,
            resolver=_resolver_for(),
            transport=_transport(routes),
            user_name="Alex Rivera",
        )
        assert result["anchors"]["person"]["id"] != other["id"]
        g = sdk._get_proj().g
        linked = g.ro_query(
            "MATCH (p:Subject {id: $pid})-[:memberOf]->(:Subject) RETURN count(*)",
            params={"pid": other["id"]},
        ).result_set
        assert int(linked[0][0]) == 0
    finally:
        sdk.close()


def test_reused_extracted_product_is_tagged_and_page_two_reuses_it(monkeypatch, tmp_path):
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "tagged.db"),
        event_log_path=str(tmp_path / "tagged.jsonl"),
    )
    try:
        home = b"""<!doctype html><html><head><title>Home - Acme</title></head><body>
        <p>Acme Tools helps operations teams fix Slow handoffs.</p></body></html>"""
        pages1, w1 = seed.crawl_website_pages(
            url="https://example.com/", max_pages=1,
            resolver=_resolver_for(), transport=_transport({
                ("example.com", "/"): (200, {"content-type": "text/html"}, home),
            }),
        )
        monkeypatch.setattr(
            sdk_mod, "_V2SessionMock",
            _model_with([{"name": "Acme Tools", "kind": "product-strategy:product",
                          "lifecycle": "created", "note": "Product"}]),
        )
        first = seed.ingest_crawled_pages(sdk, pages1, initial_warnings=w1)
        page2 = [(
            seed.CrawledPageRef(url="https://example.com/about"),
            seed.ParsedPage("About Acme", "We help teams.", ()),
        )]
        monkeypatch.setattr(sdk_mod, "_V2SessionMock", _model_with([]))
        second = seed.ingest_crawled_pages(sdk, page2)
        assert second["proposals"]["product"]["id"] == first["proposals"]["product"]["id"]
        assert second["proposals"]["product"]["name"] == "Acme Tools"
        g = sdk._get_proj().g
        names = [
            row[0]
            for row in g.ro_query(
                "MATCH (n:Object {objectKind: 'product-strategy:product'}) RETURN n.name"
            ).result_set
        ]
        assert names == ["Acme Tools"]
    finally:
        sdk.close()


def test_pruned_duplicate_product_removes_its_points(monkeypatch, tmp_path):
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    model = _model_with(
        [
            {"name": "Acme Tools", "kind": "product-strategy:product",
             "lifecycle": "created", "note": "Product"},
            {"name": "Beta Addon", "kind": "product-strategy:product",
             "lifecycle": "created", "note": "Pricing tier"},
        ],
        points=[{
            "content": "Beta Addon costs twenty dollars per seat.",
            "pointKind": "statement",
            "about_entities": ["Beta Addon"],
            "quote": "Beta Addon costs twenty dollars per seat.",
        }],
    )
    monkeypatch.setattr(sdk_mod, "_V2SessionMock", model)
    html = b"""<!doctype html><html><head><title>Acme Tools</title></head><body>
    <p>Acme Tools helps operations teams fix Slow handoffs.</p></body></html>"""
    routes = {("example.com", "/"): (200, {"content-type": "text/html"}, html)}
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "prunepoint.db"),
        event_log_path=str(tmp_path / "prunepoint.jsonl"),
    )
    try:
        seed.seed_website_spine(
            sdk=sdk, url="https://example.com/", max_pages=1,
            resolver=_resolver_for(), transport=_transport(routes),
        )
        g = sdk._get_proj().g
        live = g.ro_query(
            "MATCH (p:Point) WHERE p.content = 'Beta Addon costs twenty dollars per seat.' "
            "RETURN count(p)"
        ).result_set
        assert int(live[0][0]) == 0
    finally:
        sdk.close()



def test_owner_boundary_rejects_customer_titles_and_keeps_prose_and_concurrent_writes(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    monkeypatch.setattr(sdk_mod, "_V2SessionMock", _model_with([
        {"name": "Acme Tools", "kind": "product-strategy:product",
         "lifecycle": "created", "note": "A product"},
        {"name": "Dana Fox", "kind": "core:naturalPerson",
         "lifecycle": "created", "note": "Customer title only"},
        {"name": "Eve Tan", "kind": "core:naturalPerson",
         "lifecycle": "created", "note": "Customer with shared brand token"},
        {"name": "Fay Kim", "kind": "core:naturalPerson",
         "lifecycle": "created", "note": "Founder in prose"},
        {"name": "Gina Park", "kind": "core:naturalPerson",
         "lifecycle": "created", "note": "Role stated in prose"},
        {"name": "Hugo Lima", "kind": "core:naturalPerson",
         "lifecycle": "created", "note": "Host mention then team cue"},
        {"name": "Inez Mora", "kind": "core:naturalPerson",
         "lifecycle": "created", "note": "Blockquote testimonial attribution"},
        {"name": "Jo Park", "kind": "core:naturalPerson",
         "lifecycle": "created", "note": "Bare Lead title"},
    ]))
    html = b"""<!doctype html><html><head><title>Acme Tools</title></head><body>
    <p>Acme Tools helps operations teams fix Slow handoffs.</p>
    <p>Dana Fox, Customer</p>
    <p>"Nice." &mdash; Eve Tan, Head of Ops at Globex Tools</p>
    <p>"We cut handoff time in half."</p>
    <p>Inez Mora, Head of Ops</p>
    <p>Fay Kim founded Acme Tools in 2019.</p>
    <p>Gina Park is our Head of Product.</p>
    <p>Hugo Lima at Acme Tools leads our design team.</p>
    <p>Jo Park, Lead at Acme Tools</p>
    </body></html>"""
    routes = {("example.com", "/"): (200, {"content-type": "text/html"}, html)}
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "boundary2.db"),
        event_log_path=str(tmp_path / "boundary2.jsonl"),
    )
    try:
        real_lookup = seed._entity_rows_for_source
        state = {"done": False}

        def wrapped(sdk_arg, source_url):
            if not state["done"]:
                state["done"] = True
                sdk_arg.create_entity(
                    "object", "Operations teams",
                    objectKind="product-strategy:customerSegment",
                )
                # Linked to the same page :Source and named in the page text, so
                # only receipt-scoped ownership can tell it is not ours.
                seg = sdk_arg.create_entity(
                    "object", "Slow handoffs", objectKind="product-strategy:customerSegment"
                )["node"]
                with suppress(Exception):
                    sdk_arg.link_entities(
                        "references", source_url, seg["id"],
                        entity_label="Object", source_kind="website",
                    )
            return real_lookup(sdk_arg, source_url)

        monkeypatch.setattr(seed, "_entity_rows_for_source", wrapped)
        seed.seed_website_spine(
            sdk=sdk, url="https://example.com/", max_pages=1,
            resolver=_resolver_for(), transport=_transport(routes), org_name="Acme",
        )
        g = sdk._get_proj().g
        people = {
            row[0]
            for row in g.ro_query(
                "MATCH (s:Subject) "
                "WHERE s.subjectKind IN ['naturalPerson', 'core:naturalPerson'] "
                "RETURN s.name"
            ).result_set
        }
        assert people == {"Fay Kim", "Gina Park", "Hugo Lima", "Jo Park"}
        gina_roles = g.ro_query(
            "MATCH (p:Subject {name: 'Gina Park'})-[:holdsRole]->(r:Subject {subjectKind: 'role'}) "
            "RETURN r.name"
        ).result_set
        assert [row[0] for row in gina_roles] == ["Head of Product"]
        hugo_member = g.ro_query(
            "MATCH (p:Subject {name: 'Hugo Lima'})-[:memberOf]->(:Subject) RETURN count(*)"
        ).result_set
        assert int(hugo_member[0][0]) == 1
        for concurrent_name in ("Operations teams", "Slow handoffs"):
            concurrent = g.ro_query(
                "MATCH (n:Object {name: $name}) RETURN count(n)",
                params={"name": concurrent_name},
            ).result_set
            assert int(concurrent[0][0]) == 1
    finally:
        sdk.close()


def test_org_anchor_keeps_clean_name_when_extraction_returns_same_org(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    monkeypatch.setattr(sdk_mod, "_V2SessionMock", _model_with([
        {"name": "Acme Tools", "kind": "product-strategy:product",
         "lifecycle": "created", "note": "A product"},
        {"name": "Acme Tools", "kind": "core:organization",
         "lifecycle": "created", "note": "Extracted host org"},
    ]))
    html = b"""<!doctype html><html><head><title>Acme Tools</title></head><body>
    <p>Acme Tools helps operations teams fix Slow handoffs.</p>
    </body></html>"""
    routes = {("example.com", "/"): (200, {"content-type": "text/html"}, html)}
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "orgname.db"),
        event_log_path=str(tmp_path / "orgname.jsonl"),
    )
    try:
        result = seed.seed_website_spine(
            sdk=sdk, url="https://example.com/", max_pages=1,
            resolver=_resolver_for(), transport=_transport(routes),
        )
        assert result["anchors"]["organization"]["name"] == "Acme Tools"
        g = sdk._get_proj().g
        names = [
            row[0]
            for row in g.ro_query(
                "MATCH (s:Subject) "
                "WHERE s.subjectKind IN ['organization', 'core:organization'] "
                "RETURN s.name"
            ).result_set
        ]
        assert names == ["Acme Tools"]
    finally:
        sdk.close()


def test_team_page_listed_people_survive_and_prefer_role_evidence(monkeypatch, tmp_path):
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    monkeypatch.setattr(sdk_mod, "_V2SessionMock", _model_with([
        {"name": "Acme Tools", "kind": "product-strategy:product",
         "lifecycle": "created", "note": "A product"},
        {"name": "Jane Doe", "kind": "core:naturalPerson",
         "lifecycle": "created", "note": "Founder"},
        {"name": "Sam Lee", "kind": "core:naturalPerson",
         "lifecycle": "created", "note": "Engineer"},
        {"name": "Ana Ruiz", "kind": "core:naturalPerson",
         "lifecycle": "created", "note": "Listed on team page"},
        {"name": "Ben Ito", "kind": "core:naturalPerson",
         "lifecycle": "created", "note": "Role stated later"},
        {"name": "Cleo Park", "kind": "core:naturalPerson",
         "lifecycle": "created", "note": "Team card separate lines"},
        {"name": "Lena Ortiz", "kind": "core:naturalPerson",
         "lifecycle": "created", "note": "Team title with location"},
        {"name": "Omar Diaz", "kind": "core:naturalPerson",
         "lifecycle": "created", "note": "Team department only"},
        {"name": "Pia Chen", "kind": "core:naturalPerson",
         "lifecycle": "created", "note": "Team city only"},
        {"name": "Quinn Roe", "kind": "core:naturalPerson",
         "lifecycle": "created", "note": "Leads customer success team"},
    ]))
    homepage = b"""<!doctype html><html><head><title>Acme Tools</title></head><body>
    <nav><a href="/team">Team</a></nav>
    <p>Acme Tools helps operations teams fix Slow handoffs.</p>
    <p>Ben Ito founded Acme Tools in 2019.</p>
    <p>Ben Ito, Head of Design</p>
    </body></html>"""
    team = b"""<!doctype html><html><head><title>Team - Acme Tools</title></head><body>
    <p>"We are hiring!"</p>
    <ul>
      <li>Jane Doe, Founder</li>
      <li>Sam Lee, Software Engineer</li>
      <li>Ana Ruiz, Customer</li>
    </ul>
    <h3>Cleo Park</h3>
    <p>Head of Data</p>
    <li>Lena Ortiz, Head of Design, London</li>
    <li>Omar Diaz, Design</li>
    <li>Pia Chen, San Francisco</li>
    <p>Quinn Roe leads our customer success team.</p>
    </body></html>"""
    routes = {
        ("example.com", "/"): (200, {"content-type": "text/html"}, homepage),
        ("example.com", "/team"): (200, {"content-type": "text/html"}, team),
    }
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "teamlist.db"),
        event_log_path=str(tmp_path / "teamlist.jsonl"),
    )
    try:
        seed.seed_website_spine(
            sdk=sdk, url="https://example.com/", max_pages=2,
            resolver=_resolver_for(), transport=_transport(routes), org_name="Acme",
        )
        g = sdk._get_proj().g
        people = {
            row[0]
            for row in g.ro_query(
                "MATCH (s:Subject) "
                "WHERE s.subjectKind IN ['naturalPerson', 'core:naturalPerson'] "
                "RETURN s.name"
            ).result_set
        }
        assert {
            "Jane Doe", "Sam Lee", "Ana Ruiz", "Ben Ito", "Cleo Park",
            "Lena Ortiz", "Omar Diaz", "Pia Chen", "Quinn Roe",
        } <= people
        sam_roles = {
            row[0]
            for row in g.ro_query(
                "MATCH (p:Subject {name: 'Sam Lee'})-[:holdsRole]->(r:Subject {subjectKind: 'role'}) "
                "RETURN r.name"
            ).result_set
        }
        assert "Software Engineer" in sam_roles
        ben_roles = {
            row[0]
            for row in g.ro_query(
                "MATCH (p:Subject {name: 'Ben Ito'})-[:holdsRole]->(r:Subject {subjectKind: 'role'}) "
                "RETURN r.name"
            ).result_set
        }
        assert "Head of Design" in ben_roles
        cleo_roles = {
            row[0]
            for row in g.ro_query(
                "MATCH (p:Subject {name: 'Cleo Park'})-[:holdsRole]->(r:Subject {subjectKind: 'role'}) "
                "RETURN r.name"
            ).result_set
        }
        assert "Head of Data" in cleo_roles
        lena_roles = {
            row[0]
            for row in g.ro_query(
                "MATCH (p:Subject {name: 'Lena Ortiz'})-[:holdsRole]->(r:Subject {subjectKind: 'role'}) "
                "RETURN r.name"
            ).result_set
        }
        assert "Head of Design" in lena_roles
    finally:
        sdk.close()


def test_blockquote_and_comma_attributions_and_receipt_scoped_customers(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    monkeypatch.setattr(sdk_mod, "_V2SessionMock", _model_with([
        {"name": "Acme Tools", "kind": "product-strategy:product",
         "lifecycle": "created", "note": "A product"},
        {"name": "Bob Smith", "kind": "core:naturalPerson",
         "lifecycle": "created", "note": "Blockquote testimonial author"},
        {"name": "Rita Gomez", "kind": "core:naturalPerson",
         "lifecycle": "created", "note": "Comma company attribution"},
        {"name": "Tom Hale", "kind": "core:naturalPerson",
         "lifecycle": "created", "note": "Role then company attribution"},
        {"name": "Globex Inc", "kind": "core:organization",
         "lifecycle": "created", "note": "Named customer org"},
        {"name": "Ravi Shah", "kind": "core:naturalPerson",
         "lifecycle": "created", "note": "Inline customer quote"},
    ]))
    homepage = b"""<!doctype html><html><head><title>Acme Tools</title></head><body>
    <nav><a href="/team">Team</a></nav>
    <p>Acme Tools helps operations teams fix slow handoffs for Globex Corporation.</p>
    <blockquote><p>We cut handoff time in half.</p><p>Bob Smith, Head of Ops</p></blockquote>
    <p>Rita Gomez, Globex</p>
    <p>Tom Hale, Head of Ops, Globex</p>
    <p>Ravi Shah, VP of Operations, said Acme Tools cut handoff time in half.</p>
    </body></html>"""
    team = b"""<!doctype html><html><head><title>Team - Acme Tools</title></head><body>
    <p>&mdash; Jane Doe, CEO</p>
    <blockquote><p>Great partner.</p><p>Bob Smith, Head of Ops</p></blockquote>
    </body></html>"""
    routes = {
        ("example.com", "/"): (200, {"content-type": "text/html"}, homepage),
        ("example.com", "/team"): (200, {"content-type": "text/html"}, team),
    }
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "quotes.db"),
        event_log_path=str(tmp_path / "quotes.jsonl"),
    )
    try:
        seed.seed_website_spine(
            sdk=sdk, url="https://example.com/", max_pages=2,
            resolver=_resolver_for(), transport=_transport(routes), org_name="Acme",
        )
        g = sdk._get_proj().g
        people = {
            row[0]
            for row in g.ro_query(
                "MATCH (s:Subject) "
                "WHERE s.subjectKind IN ['naturalPerson', 'core:naturalPerson'] "
                "RETURN s.name"
            ).result_set
        }
        assert "Bob Smith" not in people
        assert "Rita Gomez" not in people
        assert "Tom Hale" not in people
        assert "Ravi Shah" not in people
        assert "Ivy Chen" not in people
        assert "Cora Bell" not in people
        orgs = {
            row[0]
            for row in g.ro_query(
                "MATCH (s:Subject) "
                "WHERE s.subjectKind IN ['organization', 'core:organization'] "
                "RETURN s.name"
            ).result_set
        }
        assert "Globex Inc" not in orgs
    finally:
        sdk.close()


def test_concurrent_entity_adopted_by_extraction_is_not_pruned(monkeypatch, tmp_path):
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "adopt.db"),
        event_log_path=str(tmp_path / "adopt.jsonl"),
    )
    created: dict[str, str] = {}

    class _AdoptingModel:
        document_mode = True
        provider = "mock"
        last_prompt_tokens = 0
        last_completion_tokens = 0

        def complete(self, *, system, user, max_tokens=None):
            self.last_prompt_tokens = max(1, (len(system) + len(user)) // 4)
            self.last_completion_tokens = 1
            if "id" not in created:
                created["id"] = sdk.create_entity(
                    "object", "Slow handoffs",
                    objectKind="product-strategy:customerSegment",
                )["node"]["id"]
            return json.dumps({
                "entities": [
                    {"name": "Acme Tools", "kind": "product-strategy:product",
                     "lifecycle": "created", "note": "A product"},
                    {"name": "Slow handoffs", "kind": "product-strategy:customerSegment",
                     "lifecycle": "created", "note": "Concurrent segment"},
                ],
                "events": [],
                "points": [{
                    "content": "Acme Tools helps operations teams fix Slow handoffs.",
                    "pointKind": "statement",
                    "about_entities": ["Acme Tools", "Slow handoffs"],
                    "quote": "Acme Tools helps operations teams fix Slow handoffs.",
                }],
                "operators": [],
                "relations": [],
                "chain_notes": [],
                "link_before_create": [],
            })

    monkeypatch.setattr(sdk_mod, "_V2SessionMock", _AdoptingModel)
    routes = {
        ("example.com", "/"): (200, {"content-type": "text/html"}, HOMEPAGE_HTML),
    }
    try:
        seed.seed_website_spine(
            sdk=sdk, url="https://example.com/", max_pages=1,
            resolver=_resolver_for(), transport=_transport(routes), org_name="Acme",
        )
        g = sdk._get_proj().g
        assert int(g.ro_query(
            "MATCH (n:Object {id: $id}) RETURN count(n)",
            params={"id": created["id"]},
        ).result_set[0][0]) == 1
    finally:
        sdk.close()


def test_homepage_team_section_heading_includes_listed_people(monkeypatch, tmp_path):
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    monkeypatch.setattr(sdk_mod, "_V2SessionMock", _model_with([
        {"name": "Acme Tools", "kind": "product-strategy:product",
         "lifecycle": "created", "note": "A product"},
        {"name": "Jane Doe", "kind": "core:naturalPerson",
         "lifecycle": "created", "note": "Team section CEO"},
        {"name": "Sam Lee", "kind": "core:naturalPerson",
         "lifecycle": "created", "note": "Team section CTO"},
        {"name": "Gina Cole", "kind": "core:naturalPerson",
         "lifecycle": "created", "note": "Customer quote author"},
        {"name": "Mia Wong", "kind": "core:naturalPerson",
         "lifecycle": "created", "note": "Team section separate role line"},
    ]))
    html = b"""<!doctype html><html><head><title>Acme Tools</title></head><body>
    <p>Acme Tools helps operations teams fix Slow handoffs.</p>
    <h2>Our team</h2>
    <ul>
      <li>Jane Doe, CEO</li>
      <li>Sam Lee, CTO</li>
    </ul>
    <p>Mia Wong</p>
    <p>Head of Data</p>
    <p>"Great tool." &mdash; Gina Cole, Head of Ops at Globex</p>
    </body></html>"""
    routes = {("example.com", "/"): (200, {"content-type": "text/html"}, html)}
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "teamsection.db"),
        event_log_path=str(tmp_path / "teamsection.jsonl"),
    )
    try:
        seed.seed_website_spine(
            sdk=sdk, url="https://example.com/", max_pages=1,
            resolver=_resolver_for(), transport=_transport(routes), org_name="Acme",
        )
        g = sdk._get_proj().g
        people = {
            row[0]
            for row in g.ro_query(
                "MATCH (s:Subject) "
                "WHERE s.subjectKind IN ['naturalPerson', 'core:naturalPerson'] "
                "RETURN s.name"
            ).result_set
        }
        assert {"Jane Doe", "Sam Lee", "Mia Wong"} <= people
        assert "Gina Cole" not in people
        roles = {
            row[0]
            for row in g.ro_query(
                "MATCH (p:Subject)-[:holdsRole]->(r:Subject {subjectKind: 'role'}) "
                "RETURN r.name"
            ).result_set
        }
        assert {"CEO", "CTO", "Head of Data"} <= roles
    finally:
        sdk.close()


def test_non_team_prose_does_not_establish_team_context_and_about_quotes_are_excluded(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    monkeypatch.setattr(sdk_mod, "_V2SessionMock", _model_with([
        {"name": "Acme Tools", "kind": "product-strategy:product",
         "lifecycle": "created", "note": "A product"},
        {"name": "Rita Gomez", "kind": "core:naturalPerson",
         "lifecycle": "created", "note": "Customer title after mission prose"},
        {"name": "Jane Doe", "kind": "core:naturalPerson",
         "lifecycle": "created", "note": "Team member on about page"},
        {"name": "Bob Smith", "kind": "core:naturalPerson",
         "lifecycle": "created", "note": "About-page quote byline"},
        {"name": "Tom Hale", "kind": "core:naturalPerson",
         "lifecycle": "created", "note": "About-page reporting quote"},
        {"name": "Ivy Chen", "kind": "core:naturalPerson",
         "lifecycle": "created", "note": "Attribution after blockquote"},
        {"name": "Cora Bell", "kind": "core:naturalPerson",
         "lifecycle": "created", "note": "Is our client"},
    ]))
    homepage = b"""<!doctype html><html><head><title>Acme Tools</title></head><body>
    <nav><a href="/about">About</a></nav>
    <p>Our mission is to calm operations.</p>
    <p>Acme Tools helps operations teams fix slow handoffs.</p>
    <p>Trusted by customers.</p>
    <p>Rita Gomez, CEO</p>
    <p>Cora Bell is our client.</p>
    </body></html>"""
    about = b"""<!doctype html><html><head><title>About - Acme Tools</title></head><body>
    <nav><a href="/about">About</a></nav>
    <p>Jane Doe, Head of Product</p>
    <p>"Great partner." &mdash; Bob Smith, Head of Ops</p>
    <p>Tom Hale, VP of Sales said it is great.</p>
    <blockquote><p>Great partner.</p></blockquote>
    <p>Ivy Chen, CEO</p>
    </body></html>"""
    routes = {
        ("example.com", "/"): (200, {"content-type": "text/html"}, homepage),
        ("example.com", "/about"): (200, {"content-type": "text/html"}, about),
    }
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "prose.db"),
        event_log_path=str(tmp_path / "prose.jsonl"),
    )
    try:
        seed.seed_website_spine(
            sdk=sdk, url="https://example.com/", max_pages=2,
            resolver=_resolver_for(), transport=_transport(routes), org_name="Acme",
        )
        g = sdk._get_proj().g
        people = {
            row[0]
            for row in g.ro_query(
                "MATCH (s:Subject) "
                "WHERE s.subjectKind IN ['naturalPerson', 'core:naturalPerson'] "
                "RETURN s.name"
            ).result_set
        }
        assert "Rita Gomez" not in people
        assert "Bob Smith" not in people
        assert "Tom Hale" not in people
        assert "Jane Doe" in people
    finally:
        sdk.close()


def test_same_name_extracted_feature_survives_canonical_product_creation(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    monkeypatch.setattr(sdk_mod, "_V2SessionMock", _model_with([
        {"name": "Acme Tools", "kind": "product-strategy:feature",
         "lifecycle": "created", "note": "A feature named after the brand"},
        {"name": "Widget", "kind": "product-strategy:product",
         "lifecycle": "created", "note": "An extracted product"},
    ]))
    html = b"""<!doctype html><html><head><title>Acme Tools</title></head><body>
    <p>Acme Tools helps operations teams fix Slow handoffs with Widget.</p>
    </body></html>"""
    routes = {("example.com", "/"): (200, {"content-type": "text/html"}, html)}
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "collide2.db"),
        event_log_path=str(tmp_path / "collide2.jsonl"),
    )
    try:
        result = seed.seed_website_spine(
            sdk=sdk, url="https://example.com/", max_pages=1,
            resolver=_resolver_for(), transport=_transport(routes),
        )
        g = sdk._get_proj().g
        features = g.ro_query(
            "MATCH (n:Object {objectKind: 'product-strategy:feature'}) RETURN n.name"
        ).result_set
        assert [row[0] for row in features] == ["Acme Tools"]
        products = g.ro_query(
            "MATCH (n:Object {objectKind: 'product-strategy:product'}) RETURN n.name"
        ).result_set
        assert len(products) == 1
        assert result["counts"]["products"] == 1
        assert result["counts"]["features"] == 1
    finally:
        sdk.close()


def test_colon_team_heading_and_long_role_titles_are_preserved(monkeypatch, tmp_path):
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    monkeypatch.setattr(sdk_mod, "_V2SessionMock", _model_with([
        {"name": "Acme Tools", "kind": "product-strategy:product",
         "lifecycle": "created", "note": "A product"},
        {"name": "Jane Doe", "kind": "core:naturalPerson",
         "lifecycle": "created", "note": "Colon heading CEO"},
        {"name": "Sam Lee", "kind": "core:naturalPerson",
         "lifecycle": "created", "note": "Colon heading no title"},
        {"name": "Lena Ortiz", "kind": "core:naturalPerson",
         "lifecycle": "created", "note": "Long director title"},
        {"name": "Omar Diaz", "kind": "core:naturalPerson",
         "lifecycle": "created", "note": "Long VP title"},
    ]))
    homepage = b"""<!doctype html><html><head><title>Acme Tools</title></head><body>
    <nav><a href="/team">Team</a></nav>
    <h2>Our Team:</h2>
    <p>Jane Doe, CEO</p>
    <p>Sam Lee</p>
    </body></html>"""
    team = b"""<!doctype html><html><head><title>Team - Acme Tools</title></head><body>
    <p>Lena Ortiz, Director of Product Marketing and Communications</p>
    <p>Omar Diaz, Senior Vice President of Global Sales and Marketing</p>
    </body></html>"""
    routes = {
        ("example.com", "/"): (200, {"content-type": "text/html"}, homepage),
        ("example.com", "/team"): (200, {"content-type": "text/html"}, team),
    }
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "longroles.db"),
        event_log_path=str(tmp_path / "longroles.jsonl"),
    )
    try:
        seed.seed_website_spine(
            sdk=sdk, url="https://example.com/", max_pages=2,
            resolver=_resolver_for(), transport=_transport(routes), org_name="Acme",
        )
        g = sdk._get_proj().g
        people = {
            row[0]
            for row in g.ro_query(
                "MATCH (s:Subject) "
                "WHERE s.subjectKind IN ['naturalPerson', 'core:naturalPerson'] "
                "RETURN s.name"
            ).result_set
        }
        assert {"Jane Doe", "Sam Lee", "Lena Ortiz", "Omar Diaz"} <= people
        roles = {
            row[0]
            for row in g.ro_query(
                "MATCH (p:Subject)-[:holdsRole]->(r:Subject {subjectKind: 'role'}) "
                "RETURN r.name"
            ).result_set
        }
        assert "CEO" in roles
        assert "Director of Product Marketing and Communications" in roles
        assert "Senior Vice President of Global Sales and Marketing" in roles
    finally:
        sdk.close()


def test_about_page_customer_section_authors_are_excluded_and_team_kept(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    monkeypatch.setattr(sdk_mod, "_V2SessionMock", _model_with([
        {"name": "Acme Tools", "kind": "product-strategy:product",
         "lifecycle": "created", "note": "A product"},
        {"name": "Bob Smith", "kind": "core:naturalPerson",
         "lifecycle": "created", "note": "Customer section attribution"},
        {"name": "Dan Fox", "kind": "core:naturalPerson",
         "lifecycle": "created", "note": "Is our customer phrase"},
        {"name": "Jane Doe", "kind": "core:naturalPerson",
         "lifecycle": "created", "note": "Team section CEO"},
    ]))
    about = b"""<!doctype html><html><head><title>About - Acme Tools</title></head><body>
    <h2>What our customers say</h2>
    <p>Acme Tools cut our handoff time in half.</p>
    <p>Bob Smith, Head of Operations</p>
    <p>Dan Fox is our customer.</p>
    <h2>Our team</h2>
    <p>Jane Doe, CEO</p>
    </body></html>"""
    routes = {("example.com", "/"): (200, {"content-type": "text/html"}, about)}
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "aboutsection.db"),
        event_log_path=str(tmp_path / "aboutsection.jsonl"),
    )
    try:
        seed.seed_website_spine(
            sdk=sdk, url="https://example.com/", max_pages=1,
            resolver=_resolver_for(), transport=_transport(routes), org_name="Acme",
        )
        g = sdk._get_proj().g
        people = {
            row[0]
            for row in g.ro_query(
                "MATCH (s:Subject) "
                "WHERE s.subjectKind IN ['naturalPerson', 'core:naturalPerson'] "
                "RETURN s.name"
            ).result_set
        }
        assert "Bob Smith" not in people
        assert "Dan Fox" not in people
        assert "Jane Doe" in people
        roles = {
            row[0]
            for row in g.ro_query(
                "MATCH (p:Subject {name: 'Jane Doe'})-[:holdsRole]->(r:Subject {subjectKind: 'role'}) "
                "RETURN r.name"
            ).result_set
        }
        assert roles == {"CEO"}
    finally:
        sdk.close()


def test_anchor_person_gets_stated_role_from_team_page(monkeypatch, tmp_path):
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    monkeypatch.setattr(sdk_mod, "_V2SessionMock", _model_with([
        {"name": "Acme Tools", "kind": "product-strategy:product",
         "lifecycle": "created", "note": "A product"},
        {"name": "Alex Rivera", "kind": "core:naturalPerson",
         "lifecycle": "created", "note": "Extracted team member"},
    ]))
    html = b"""<!doctype html><html><head><title>Team - Acme</title></head><body>
    <h2>Our team</h2>
    <p>Alex Rivera, CEO</p>
    </body></html>"""
    routes = {("example.com", "/"): (200, {"content-type": "text/html"}, html)}
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "anchorrole.db"),
        event_log_path=str(tmp_path / "anchorrole.jsonl"),
        namespace="org-route",
    )
    try:
        org = sdk.create_entity(
            "subject", "Acme", subjectKind="organization", org_id="org-route"
        )["node"]
        person = sdk.create_entity(
            "subject", "Alex Rivera", subjectKind="naturalPerson", user_id="u-1"
        )["node"]
        seed.seed_website_spine(
            sdk=sdk, url="https://example.com/", max_pages=1,
            resolver=_resolver_for(), transport=_transport(routes),
            user_id="u-1",
        )
        g = sdk._get_proj().g
        rows = g.ro_query(
            "MATCH (p:Subject {id: $pid})-[:holdsRole]->(r:Subject {subjectKind: 'role'}) "
            "RETURN r.name",
            params={"pid": person["id"]},
        ).result_set
        assert [row[0] for row in rows] == ["CEO"]
        member = g.ro_query(
            "MATCH (p:Subject {id: $pid})-[:memberOf]->(o:Subject) RETURN o.id",
            params={"pid": person["id"]},
        ).result_set
        assert [row[0] for row in member] == [org["id"]]
    finally:
        sdk.close()


def test_snapshot_read_failure_fails_closed_instead_of_minting_duplicates(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    monkeypatch.setattr(sdk_mod, "_V2SessionMock", _WebsiteMockModel)
    routes = {("example.com", "/"): (200, {"content-type": "text/html"}, HOMEPAGE_HTML)}
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "snapfail.db"),
        event_log_path=str(tmp_path / "snapfail.jsonl"),
    )
    try:
        monkeypatch.setattr(seed, "_seed_snapshot", lambda _sdk: None)
        try:
            seed.seed_website_spine(
                sdk=sdk, url="https://example.com/", max_pages=1,
                resolver=_resolver_for(), transport=_transport(routes),
            )
            raised = False
        except seed.OnboardingSeedError:
            raised = True
        assert raised
        g = sdk._get_proj().g
        orgs = g.ro_query(
            "MATCH (s:Subject) WHERE s.subjectKind IN ['organization', 'core:organization'] "
            "RETURN count(s)"
        ).result_set
        assert int(orgs[0][0]) == 0
    finally:
        sdk.close()


def test_long_quoted_testimonial_before_attribution_on_about_page(monkeypatch, tmp_path):
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    monkeypatch.setattr(sdk_mod, "_V2SessionMock", _model_with([
        {"name": "Acme Tools", "kind": "product-strategy:product",
         "lifecycle": "created", "note": "A product"},
        {"name": "Rita Gomez", "kind": "core:naturalPerson",
         "lifecycle": "created", "note": "Testimonial after long quote"},
        {"name": "Jane Doe", "kind": "core:naturalPerson",
         "lifecycle": "created", "note": "Team CEO"},
    ]))
    about = ("""<!doctype html><html><head><title>About - Acme</title></head><body>
    <p>\u201cAcme cut our onboarding time in half.\u201d</p>
    <p>Rita Gomez, Head of Ops, Globex</p>
    <h2>Our team</h2>
    <p>Jane Doe, CEO</p>
    </body></html>""").encode()
    routes = {("example.com", "/"): (200, {"content-type": "text/html"}, about)}
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "longquote.db"),
        event_log_path=str(tmp_path / "longquote.jsonl"),
    )
    try:
        seed.seed_website_spine(
            sdk=sdk, url="https://example.com/", max_pages=1,
            resolver=_resolver_for(), transport=_transport(routes), org_name="Acme",
        )
        g = sdk._get_proj().g
        people = {
            row[0]
            for row in g.ro_query(
                "MATCH (s:Subject) "
                "WHERE s.subjectKind IN ['naturalPerson', 'core:naturalPerson'] "
                "RETURN s.name"
            ).result_set
        }
        assert "Rita Gomez" not in people
        assert "Jane Doe" in people
    finally:
        sdk.close()


def test_preexisting_idless_node_adopted_by_extraction_is_not_deleted(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    monkeypatch.setattr(sdk_mod, "_V2SessionMock", _model_with([
        {"name": "Acme Tools", "kind": "product-strategy:product",
         "lifecycle": "created", "note": "A product"},
        {"name": "Legacy Seg", "kind": "product-strategy:customerSegment",
         "lifecycle": "created", "note": "Adopts pre-existing raw node"},
    ]))
    routes = {("example.com", "/"): (200, {"content-type": "text/html"}, HOMEPAGE_HTML)}
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "idless.db"),
        event_log_path=str(tmp_path / "idless.jsonl"),
    )
    try:
        g = sdk._get_proj().g
        g.query(
            "CREATE (n:Object {name: 'Legacy Seg', "
            "objectKind: 'product-strategy:customerSegment'})"
        )
        seed.seed_website_spine(
            sdk=sdk, url="https://example.com/", max_pages=1,
            resolver=_resolver_for(), transport=_transport(routes), org_name="Acme",
        )
        remaining = g.ro_query(
            "MATCH (n:Object {name: 'Legacy Seg'}) RETURN count(n)"
        ).result_set
        assert int(remaining[0][0]) == 1
    finally:
        sdk.close()


def test_about_testimonials_and_customers_headings_exclude_attributions(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    monkeypatch.setattr(sdk_mod, "_V2SessionMock", _model_with([
        {"name": "Acme Tools", "kind": "product-strategy:product",
         "lifecycle": "created", "note": "A product"},
        {"name": "Jane Doe", "kind": "core:naturalPerson",
         "lifecycle": "created", "note": "Testimonial author with role"},
        {"name": "Ivy Chen", "kind": "core:naturalPerson",
         "lifecycle": "created", "note": "Customer title under Customers"},
        {"name": "Sam Lee", "kind": "core:naturalPerson",
         "lifecycle": "created", "note": "Team CTO"},
    ]))
    about = b"""<!doctype html><html><head><title>About - Acme</title></head><body>
    <h2>Testimonials</h2>
    <p>Jane Doe, CEO, Globex</p>
    <h2>Customers</h2>
    <p>Ivy Chen, Customer</p>
    <h2>Our team</h2>
    <p>Sam Lee, CTO</p>
    </body></html>"""
    routes = {("example.com", "/"): (200, {"content-type": "text/html"}, about)}
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "testimonialheads.db"),
        event_log_path=str(tmp_path / "testimonialheads.jsonl"),
    )
    try:
        seed.seed_website_spine(
            sdk=sdk, url="https://example.com/", max_pages=1,
            resolver=_resolver_for(), transport=_transport(routes), org_name="Acme",
        )
        g = sdk._get_proj().g
        people = {
            row[0]
            for row in g.ro_query(
                "MATCH (s:Subject) "
                "WHERE s.subjectKind IN ['naturalPerson', 'core:naturalPerson'] "
                "RETURN s.name"
            ).result_set
        }
        assert "Jane Doe" not in people
        assert "Ivy Chen" not in people
        assert "Sam Lee" in people
    finally:
        sdk.close()


def test_website_seed_errors_use_business_map_copy():
    from tortoise.website_seed_routes import _SAFE_ERROR_MESSAGES

    for error_code in ("quota_exceeded", "forbidden"):
        message = _SAFE_ERROR_MESSAGES[error_code]
        assert "Business Map" in message
        assert "Business Spine" not in message


def test_html_extraction_preserves_headings_bullets_and_meta_description():
    html = b"""<!doctype html>
<html><head>
<title>Acme Tools</title>
<meta name="description" content="Acme Tools keeps operations teams aligned with live beliefs.">
</head><body>
<nav><a href="/mission">Mission</a><a href="/how-it-works">How it works</a></nav>
<h1>Ship faster without guesswork</h1>
<p>Acme Tools maps product promises to customer proof.</p>
<h2>Evidence-backed decisions</h2>
<ul><li>Tracks every source quote</li><li>Updates confidence automatically</li></ul>
</body></html>"""
    parsed = seed.extract_readable_text(
        html, content_type="text/html", base_url="https://example.com/"
    )
    assert parsed.meta_description == "Acme Tools keeps operations teams aligned with live beliefs."
    assert "# Ship faster without guesswork" in parsed.structured_text
    assert "## Evidence-backed decisions" in parsed.structured_text
    assert "- Tracks every source quote" in parsed.structured_text
    assert "# " not in parsed.text

    hero_br = seed.extract_readable_text(
        b"<html><body><h1>Ship<br>faster</h1><p>Body text.</p></body></html>",
        content_type="text/html", base_url="https://example.com/",
    )
    assert "# Ship faster" in hero_br.structured_text

    unclosed = seed.extract_readable_text(
        b"<html><body><h1>Acme Tools<p>Paragraph one.</p>"
        b"<p>Paragraph two.</p></body></html>",
        content_type="text/html", base_url="https://example.com/",
    )
    assert unclosed.structured_text.splitlines() == [
        "# Acme Tools", "Paragraph one.", "Paragraph two.",
    ]
    assert seed._link_score("https://example.com/mission") > 0
    assert seed._link_score("https://example.com/how-it-works") > 0


def test_propose_value_proposition_prefers_hero_or_meta_description():
    text = (
        "Long paragraph in the footer area that helps teams do routine tasks faster.\n"
        "Acme Tools\n"
        "Map every product promise to live customer evidence."
    )
    structured = (
        "# Acme Tools\n"
        "Map every product promise to live customer evidence.\n"
        "## Details\n"
        "Long paragraph in the footer area that helps teams do routine tasks faster."
    )
    proposal = seed._propose_value_proposition(
        text, "Acme Tools", structured_text=structured
    )
    assert proposal is not None
    assert proposal["quote"] == "Map every product promise to live customer evidence."

    meta_only = seed._propose_value_proposition(
        "Welcome\nShort line",
        "Acme Tools",
        meta_description="Acme Tools helps teams keep strategy aligned with evidence.",
    )
    assert meta_only is not None
    assert meta_only["quote"] == "Acme Tools helps teams keep strategy aligned with evidence."


def test_website_seed_preserves_extractor_value_propositions_as_draft_proposals(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    monkeypatch.setattr(sdk_mod, "_V2SessionMock", _model_with([
        {"name": "Acme Tools", "kind": "product-strategy:product",
         "lifecycle": "created", "note": "A workspace product"},
        {"name": "Unify operations truth across teams",
         "kind": "product-strategy:valueProposition",
         "lifecycle": "created", "note": "Hero value proposition"},
        {"name": "Eliminate stale handoffs automatically",
         "kind": "product-strategy:valueProposition",
         "lifecycle": "created", "note": "Supporting benefit pillar"},
    ]))
    vp_html = b"""<!doctype html>
<html><head><title>Acme Tools</title></head>
<body>
<h1>Unify operations truth across teams</h1>
<p>Acme Tools helps operations teams ship reliably.</p>
<h2>Eliminate stale handoffs automatically</h2>
<p>Keep every team aligned with live evidence.</p>
</body></html>"""
    routes = {
        ("example.com", "/"): (200, {"content-type": "text/html"}, vp_html),
    }
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "vps.db"),
        event_log_path=str(tmp_path / "vps.jsonl"),
    )
    try:
        update = sdk.update_knowledge
        g = sdk._get_proj().g

        def fail_supporting_draft(eid, **props):
            if props.get("websiteSeedRole") == "sub":
                raise RuntimeError("draft write failed")
            return update(eid, **props)

        with monkeypatch.context() as patch:
            patch.setattr(sdk, "update_knowledge", fail_supporting_draft)
            with pytest.raises(RuntimeError, match="draft write failed"):
                seed.seed_website_spine(
                    sdk=sdk,
                    url="https://example.com/",
                    max_pages=1,
                    resolver=_resolver_for(),
                    transport=_transport(routes),
                    org_name="Acme",
                )
        result = seed.seed_website_spine(
            sdk=sdk,
            url="https://example.com/",
            max_pages=1,
            resolver=_resolver_for(),
            transport=_transport(routes),
            org_name="Acme",
        )
        vp = result["proposals"]["value_proposition"]
        subs = result["proposals"].get("sub_propositions") or []
        assert vp is not None
        assert vp["status"] == "draft"
        assert {vp["text"], *(s["text"] for s in subs)} == {
            "Unify operations truth across teams",
            "Eliminate stale handoffs automatically",
        }
        for item in (vp, *subs):
            assert item["status"] == "draft"

        vp_rows = g.ro_query(
            "MATCH (n:Object {objectKind: 'product-strategy:valueProposition'}) "
            "RETURN n.name, n.status, n.proposedBy"
        ).result_set
        assert len(vp_rows) == 2
        assert all(row[1] == "draft" and row[2] == "website_seed" for row in vp_rows)
        realises_rows = g.ro_query(
            "MATCH (p:Object {objectKind: 'product-strategy:product'})-[:realises]->"
            "(v:Object {objectKind: 'product-strategy:valueProposition'}) RETURN v.id"
        ).result_set
        assert {row[0] for row in realises_rows} == {vp["id"], *(s["id"] for s in subs)}

        g.query(
            "MATCH (:Object {id: $product})-[r:realises]->(v:Object) "
            "WHERE v.id IN $vps DELETE r",
            {
                "product": result["proposals"]["product"]["id"],
                "vps": [vp["id"], *(s["id"] for s in subs)],
            },
        )
        # Re-seeding restores the links to the same drafts.
        again = seed.seed_website_spine(
            sdk=sdk,
            url="https://example.com/",
            max_pages=1,
            resolver=_resolver_for(),
            transport=_transport(routes),
        )
        assert again["proposals"]["value_proposition"]["id"] == vp["id"]
        assert {
            row[0]
            for row in g.ro_query(
                "MATCH (:Object {id: $product})-[:realises]->(v:Object) RETURN v.id",
                {"product": again["proposals"]["product"]["id"]},
            ).result_set
        } == {vp["id"], *(s["id"] for s in subs)}
    finally:
        sdk.close()


def test_website_seed_retains_unstaged_vps_for_retry_when_requeue_write_fails(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    monkeypatch.setattr(sdk_mod, "_V2SessionMock", _model_with([
        {"name": "Acme Tools", "kind": "product-strategy:product",
         "lifecycle": "created", "note": "A workspace product"},
        {"name": "Unify operations truth across teams",
         "kind": "product-strategy:valueProposition",
         "lifecycle": "created", "note": "Hero value proposition"},
        {"name": "Eliminate stale handoffs automatically",
         "kind": "product-strategy:valueProposition",
         "lifecycle": "created", "note": "Supporting benefit pillar"},
    ]))
    vp_html = b"""<!doctype html>
<html><head><title>Acme Tools</title></head>
<body>
<h1>Unify operations truth across teams</h1>
<p>Acme Tools helps operations teams ship reliably.</p>
<h2>Eliminate stale handoffs automatically</h2>
<p>Keep every team aligned with live evidence.</p>
</body></html>"""
    routes = {
        ("example.com", "/"): (200, {"content-type": "text/html"}, vp_html),
    }
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "requeue.db"),
        event_log_path=str(tmp_path / "requeue.jsonl"),
    )
    try:
        update = sdk.update_knowledge
        g = sdk._get_proj().g

        def fail_draft_and_requeue(eid, **props):
            if props.get("websiteSeedRole") == "sub" or props.get("needs_extraction"):
                raise RuntimeError("write failed")
            return update(eid, **props)

        with monkeypatch.context() as patch:
            patch.setattr(sdk, "update_knowledge", fail_draft_and_requeue)
            with pytest.raises(
                RuntimeError, match="Could not requeue website page extraction"
            ):
                seed.seed_website_spine(
                    sdk=sdk,
                    url="https://example.com/",
                    max_pages=1,
                    resolver=_resolver_for(),
                    transport=_transport(routes),
                    org_name="Acme",
                )
        # The un-staged entity is retained when the requeue write failed so
        # the retry can recover it instead of losing it behind the source's
        # already-processed marker.
        assert sorted(
            str(row[0])
            for row in g.ro_query(
                "MATCH (n:Object {objectKind: 'product-strategy:valueProposition'}) "
                "RETURN n.name"
            ).result_set
        ) == [
            "Eliminate stale handoffs automatically",
            "Unify operations truth across teams",
        ]
        retried = seed.seed_website_spine(
            sdk=sdk,
            url="https://example.com/",
            max_pages=1,
            resolver=_resolver_for(),
            transport=_transport(routes),
            org_name="Acme",
        )
        hero = retried["proposals"]["value_proposition"]
        subs = retried["proposals"].get("sub_propositions") or []
        assert hero["status"] == "draft"
        assert {hero["text"], *(s["text"] for s in subs)} == {
            "Unify operations truth across teams",
            "Eliminate stale handoffs automatically",
        }
        assert all(item["status"] == "draft" for item in (hero, *subs))
        rows = g.ro_query(
            "MATCH (n:Object {objectKind: 'product-strategy:valueProposition'}) "
            "RETURN n.status, n.proposedBy"
        ).result_set
        assert len(rows) == 2
        assert all(row == ["draft", "website_seed"] for row in rows)
    finally:
        sdk.close()


def test_second_page_call_stages_new_extracted_vp_as_sub_proposal(monkeypatch, tmp_path):
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    hero_vp = {"name": "Unify operations truth across teams",
               "kind": "product-strategy:valueProposition",
               "lifecycle": "created", "note": "Hero value proposition"}
    product = {"name": "Acme Tools", "kind": "product-strategy:product",
               "lifecycle": "created", "note": "A workspace product"}
    monkeypatch.setattr(sdk_mod, "_V2SessionMock", _model_with([product, hero_vp]))
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "perpage.db"),
        event_log_path=str(tmp_path / "perpage.jsonl"),
    )
    try:
        home = [(seed.CrawledPageRef(url="https://example.com/"),
                 seed.ParsedPage("Acme Tools", "Acme Tools: Unify operations truth across teams.", ()))]
        first = seed.ingest_crawled_pages(sdk, home)
        hero_id = first["proposals"]["value_proposition"]["id"]

        sub_vp = {"name": "Eliminate stale handoffs automatically",
                  "kind": "product-strategy:valueProposition",
                  "lifecycle": "created", "note": "Supporting benefit pillar"}
        monkeypatch.setattr(
            sdk_mod, "_V2SessionMock", _model_with([product, hero_vp, sub_vp])
        )
        page2 = [(seed.CrawledPageRef(url="https://example.com/features"),
                  seed.ParsedPage("Features", "Eliminate stale handoffs automatically. Handoffs stay in sync.", ()))]
        second = seed.ingest_crawled_pages(sdk, page2)

        assert second["proposals"]["value_proposition"]["id"] == hero_id
        subs = second["proposals"].get("sub_propositions") or []
        assert [item["text"] for item in subs] == ["Eliminate stale handoffs automatically"]
        assert subs[0]["status"] == "draft"
        merged = seed.merge_page_results([first, second])
        assert [s["id"] for s in merged["proposals"]["sub_propositions"]] == [subs[0]["id"]]
        g = sdk._get_proj().g
        rows = g.ro_query(
            "MATCH (n:Object {objectKind: 'product-strategy:valueProposition'}) "
            "WHERE n.id = $id RETURN n.status, n.proposedBy, n.websiteSeedRole",
            params={"id": subs[0]["id"]},
        ).result_set
        assert rows == [["draft", "website_seed", "sub"]]
        linked = g.ro_query(
            "MATCH (:Object {objectKind: 'product-strategy:product'})-[:realises]->(v:Object) "
            "WHERE v.id = $id RETURN v.id",
            params={"id": subs[0]["id"]},
        ).result_set
        assert linked == [[subs[0]["id"]]]
    finally:
        sdk.close()


def test_seed_recovers_when_origin_stamp_and_requeue_both_fail(monkeypatch, tmp_path):
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    monkeypatch.setattr(sdk_mod, "_V2SessionMock", _model_with([
        {"name": "Acme Tools", "kind": "product-strategy:product",
         "lifecycle": "created", "note": "A workspace product"},
        {"name": "Unify operations truth across teams",
         "kind": "product-strategy:valueProposition",
         "lifecycle": "created", "note": "Hero value proposition"},
        {"name": "Eliminate stale handoffs automatically",
         "kind": "product-strategy:valueProposition",
         "lifecycle": "created", "note": "Supporting benefit pillar"},
    ]))
    vp_html = b"""<!doctype html>
<html><head><title>Acme Tools</title></head>
<body>
<h1>Unify operations truth across teams</h1>
<p>Acme Tools helps operations teams ship reliably.</p>
<h2>Eliminate stale<br>handoffs automatically</h2>
<p>Keep every team aligned with live evidence.</p>
</body></html>"""
    routes = {
        ("example.com", "/"): (200, {"content-type": "text/html"}, vp_html),
    }
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "stampfail.db"),
        event_log_path=str(tmp_path / "stampfail.jsonl"),
    )
    try:
        update = sdk.update_knowledge

        def fail_stamp_and_requeue(eid, **props):
            if props.get("siteOrigin") or props.get("needs_extraction"):
                raise RuntimeError("write failed")
            return update(eid, **props)

        with monkeypatch.context() as patch:
            patch.setattr(sdk, "update_knowledge", fail_stamp_and_requeue)
            with pytest.raises(
                RuntimeError, match="Could not requeue website page extraction"
            ):
                seed.seed_website_spine(
                    sdk=sdk,
                    url="https://example.com/",
                    max_pages=1,
                    resolver=_resolver_for(),
                    transport=_transport(routes),
                    org_name="Acme",
                )
        def fail_draft(eid, **props):
            if props.get("websiteSeedRole"):
                raise RuntimeError("draft failed")
            return update(eid, **props)

        with monkeypatch.context() as patch:
            patch.setattr(sdk, "update_knowledge", fail_draft)
            with pytest.raises(RuntimeError, match="draft failed"):
                seed.seed_website_spine(
                    sdk=sdk,
                    url="https://example.com/",
                    max_pages=1,
                    resolver=_resolver_for(),
                    transport=_transport(routes),
                    org_name="Acme",
                )
        retried = seed.seed_website_spine(
            sdk=sdk,
            url="https://example.com/",
            max_pages=1,
            resolver=_resolver_for(),
            transport=_transport(routes),
            org_name="Acme",
        )
        hero = retried["proposals"]["value_proposition"]
        subs = retried["proposals"].get("sub_propositions") or []
        assert {hero["text"], *(s["text"] for s in subs)} == {
            "Unify operations truth across teams",
            "Eliminate stale handoffs automatically",
        }
        assert all(item["status"] == "draft" for item in (hero, *subs))
        product_id = retried["proposals"]["product"]["id"]
        assert product_id
        assert {item.get("product_id") for item in (hero, *subs)} == {product_id}
        linked = sdk._get_proj().g.ro_query(
            "MATCH (:Object {id: $product})-[:realises]->"
            "(v:Object {objectKind: 'product-strategy:valueProposition'}) "
            "RETURN v.id",
            params={"product": product_id},
        ).result_set
        assert {row[0] for row in linked} == {hero["id"], *(s["id"] for s in subs)}
    finally:
        sdk.close()


def test_multi_product_seed_keeps_extracted_vp_product_association(monkeypatch, tmp_path):
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    monkeypatch.setattr(sdk_mod, "_V2SessionMock", _model_with([
        {"name": "Quill", "kind": "product-strategy:product",
         "lifecycle": "created", "note": "A planning product"},
        {"name": "Quill plans projects",
         "kind": "product-strategy:valueProposition",
         "lifecycle": "created", "note": "Hero value proposition"},
    ]))
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "multiproduct.db"),
        event_log_path=str(tmp_path / "multiproduct.jsonl"),
    )
    try:
        home = [(
            seed.CrawledPageRef(url="https://example.com/"),
            seed.ParsedPage(
                "Atlas",
                "Atlas makes Quill and Ink. Quill plans projects.",
                (),
            ),
        )]
        first = seed.ingest_crawled_pages(sdk, home)
        hero_id = first["proposals"]["value_proposition"]["id"]

        ink_vp = "Ink budgets projects"
        monkeypatch.setattr(sdk_mod, "_V2SessionMock", _model_with([
            {"name": "Ink", "kind": "product-strategy:product",
             "lifecycle": "created", "note": "A budgeting product"},
            {"name": ink_vp, "kind": "product-strategy:valueProposition",
             "lifecycle": "created", "note": "Ink value proposition"},
        ], relations=[
            {"src": "Ink", "dst": ink_vp, "predicate": "realises"},
        ]))
        page2 = [(
            seed.CrawledPageRef(url="https://example.com/ink"),
            seed.ParsedPage(
                "Atlas",
                "Atlas makes Quill and Ink. Ink budgets projects.",
                (),
            ),
        )]
        second = seed.ingest_crawled_pages(sdk, page2)

        assert second["proposals"]["value_proposition"]["id"] == hero_id
        subs = second["proposals"].get("sub_propositions") or []
        assert [item["text"] for item in subs] == [ink_vp]
        g = sdk._get_proj().g
        names = g.ro_query(
            "MATCH (p:Object {objectKind:'product-strategy:product'})"
            "-[:realises]->(v:Object {objectKind:'product-strategy:valueProposition'}) "
            "WHERE v.id = $id RETURN p.name",
            params={"id": subs[0]["id"]},
        ).result_set
        assert names == [["Ink"]]
        ink_id = g.ro_query(
            "MATCH (p:Object {name:'Ink'}) RETURN p.id"
        ).result_set[0][0]
        assert subs[0]["product_id"] == str(ink_id)
    finally:
        sdk.close()


def test_seed_does_not_adopt_unrelated_user_vp(monkeypatch, tmp_path):
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    monkeypatch.setattr(sdk_mod, "_V2SessionMock", _model_with([
        {"name": "Acme Tools", "kind": "product-strategy:product",
         "lifecycle": "created", "note": "A workspace product"},
        {"name": "Unify operations truth across teams",
         "kind": "product-strategy:valueProposition",
         "lifecycle": "created", "note": "Hero value proposition"},
    ]))
    vp_html = b"""<!doctype html>
<html><head><title>Acme Tools</title></head>
<body>
<h1>Unify operations truth across teams</h1>
<p>Acme Tools helps operations teams ship reliably.</p>
</body></html>"""
    routes = {
        ("example.com", "/"): (200, {"content-type": "text/html"}, vp_html),
    }
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "user_vp.db"),
        event_log_path=str(tmp_path / "user_vp.jsonl"),
    )
    try:
        first = seed.seed_website_spine(
            sdk=sdk,
            url="https://example.com/",
            max_pages=1,
            resolver=_resolver_for(),
            transport=_transport(routes),
            org_name="Acme",
        )
        assert first["proposals"]["value_proposition"]["status"] == "draft"
        # A status-less user-authored draft whose name is grounded in the site
        # text. The source is already processed, so the retry recovery loop is
        # the code path that could adopt it.
        user_vp = sdk.create_entity(
            "object",
            "operations teams",
            objectKind="product-strategy:valueProposition",
        )["node"]["id"]
        result = seed.seed_website_spine(
            sdk=sdk,
            url="https://example.com/",
            max_pages=1,
            resolver=_resolver_for(),
            transport=_transport(routes),
            org_name="Acme",
        )
        proposals = [
            result["proposals"]["value_proposition"],
            *(result["proposals"].get("sub_propositions") or []),
        ]
        assert user_vp not in {item["id"] for item in proposals}
        row = sdk._get_proj().g.ro_query(
            "MATCH (n:Object {id: $id}) RETURN n.proposedBy, n.siteOrigin, n.status",
            params={"id": user_vp},
        ).result_set
        assert row == [[None, None, None]]
    finally:
        sdk.close()


def test_retry_recovers_supporting_vp_when_heading_has_line_break(monkeypatch, tmp_path):
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    monkeypatch.setattr(sdk_mod, "_V2SessionMock", _model_with([
        {"name": "Acme Tools", "kind": "product-strategy:product",
         "lifecycle": "created", "note": "A workspace product"},
        {"name": "Unify operations truth across teams",
         "kind": "product-strategy:valueProposition",
         "lifecycle": "created", "note": "Hero value proposition"},
        {"name": "Eliminate stale handoffs automatically",
         "kind": "product-strategy:valueProposition",
         "lifecycle": "created", "note": "Supporting benefit pillar"},
    ]))
    vp_html = b"""<!doctype html>
<html><head><title>Acme Tools</title></head>
<body>
<h1>Unify operations truth across teams</h1>
<p>Acme Tools helps operations teams ship reliably.</p>
<h2>Eliminate stale<br>handoffs automatically</h2>
<p>Keep every team aligned with live evidence.</p>
</body></html>"""
    routes = {
        ("example.com", "/"): (200, {"content-type": "text/html"}, vp_html),
    }
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "heading_break.db"),
        event_log_path=str(tmp_path / "heading_break.jsonl"),
    )
    try:
        update = sdk.update_knowledge

        def fail_draft_and_requeue(eid, **props):
            if props.get("websiteSeedRole") == "sub" or props.get("needs_extraction"):
                raise RuntimeError("write failed")
            return update(eid, **props)

        with monkeypatch.context() as patch:
            patch.setattr(sdk, "update_knowledge", fail_draft_and_requeue)
            with pytest.raises(
                RuntimeError, match="Could not requeue website page extraction"
            ):
                seed.seed_website_spine(
                    sdk=sdk,
                    url="https://example.com/",
                    max_pages=1,
                    resolver=_resolver_for(),
                    transport=_transport(routes),
                    org_name="Acme",
                )
        retried = seed.seed_website_spine(
            sdk=sdk,
            url="https://example.com/",
            max_pages=1,
            resolver=_resolver_for(),
            transport=_transport(routes),
            org_name="Acme",
        )
        hero = retried["proposals"]["value_proposition"]
        subs = retried["proposals"].get("sub_propositions") or []
        assert hero["status"] == "draft"
        assert {hero["text"], *(s["text"] for s in subs)} == {
            "Unify operations truth across teams",
            "Eliminate stale handoffs automatically",
        }
        assert all(item["status"] == "draft" for item in (hero, *subs))
    finally:
        sdk.close()


def test_seed_refuses_when_product_link_cannot_be_verified(monkeypatch, tmp_path):
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    monkeypatch.setattr(sdk_mod, "_V2SessionMock", _model_with([
        {"name": "Acme Tools", "kind": "product-strategy:product",
         "lifecycle": "created", "note": "A workspace product"},
        {"name": "Unify operations truth across teams",
         "kind": "product-strategy:valueProposition",
         "lifecycle": "created", "note": "Hero value proposition"},
    ]))
    vp_html = b"""<!doctype html>
<html><head><title>Acme Tools</title></head>
<body>
<h1>Unify operations truth across teams</h1>
<p>Acme Tools helps operations teams ship reliably.</p>
</body></html>"""
    routes = {
        ("example.com", "/"): (200, {"content-type": "text/html"}, vp_html),
    }
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "linkfail.db"),
        event_log_path=str(tmp_path / "linkfail.jsonl"),
    )
    try:
        link = sdk.link_entities

        def swallow_realises(relation, from_id, to_id, **kwargs):
            if relation == "realises":
                return {}
            return link(relation, from_id, to_id, **kwargs)

        monkeypatch.setattr(sdk, "link_entities", swallow_realises)
        with pytest.raises(
            RuntimeError, match="Could not link website value proposition"
        ):
            seed.seed_website_spine(
                sdk=sdk,
                url="https://example.com/",
                max_pages=1,
                resolver=_resolver_for(),
                transport=_transport(routes),
                org_name="Acme",
            )
    finally:
        sdk.close()


def test_extractor_v2_surfaces_semantic_pack_relations_and_near_miss_gloss():
    import tortoise.extractor_v2 as v2

    rendered_rels = v2._pack_relations_text(
        {"_installed_namespaces": frozenset({"product-strategy"})}
    )
    assert "ownedBy(product-strategy:product->Subject)" in rendered_rels
    assert "realises(product-strategy:product->product-strategy:valueProposition)" in rendered_rels
    assert "addresses(product-strategy:valueProposition->product-strategy:customerSegment)" in rendered_rels
    assert "related(" not in rendered_rels

    master = v2.build_master_list()
    kind = "product-strategy:product"
    master["pack_kinds"][kind] = "Marketable offering"
    compact = v2._render_master_compact(master, "Our product solves customer pain points")
    assert any(line.startswith(f"- {kind} — Marketable offering") for line in compact.splitlines())


