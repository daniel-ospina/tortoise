"""D1/D2 website onboarding seed: anchors, crawl hygiene, and proposals (#17067)."""
from __future__ import annotations

import json
import os
import socket
from urllib.parse import urlsplit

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


class _WebsiteMockModel:
    document_mode = True
    provider = "mock"
    last_prompt_tokens = 0
    last_completion_tokens = 0

    def complete(self, *, system: str, user: str, max_tokens: int | None = None) -> str:
        self.last_prompt_tokens = max(1, (len(system) + len(user)) // 4)
        self.last_completion_tokens = 1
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
                "about_entities": ["Acme Tools", "Slow handoffs", "Shared workspace"],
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
            "MATCH (n:Object {objectKind: 'product-strategy:product'}) RETURN count(n)"
        ).result_set
        assert int(product_rows[0][0]) == 1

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
