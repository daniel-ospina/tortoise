"""Tests for #16989: optional website URL seed with Source provenance.

Covers the SSRF-safe bounded fetcher, HTML text extraction, provenance link on
seeded Spine entities through the real ingest pipeline (embedded FalkorDB), and
the authenticated REST endpoint's error/success responses. No network or DNS:
the fetch transport and resolver are injected, or the document fetch is mocked.
"""
from __future__ import annotations

import contextlib
import json
import os
import socket
import threading
import time
from urllib.parse import urlsplit

os.environ.setdefault("TORTOISE_SECRET_PEPPER", "test-static-pepper")
os.environ.setdefault("RATE_LIMIT_DISABLED", "1")

import pytest
from fastapi.testclient import TestClient

import tortoise.document_ingest as di
import tortoise.hosted_api as ha
import tortoise.sdk as sdk_mod
import tortoise.website_seed as seed
import tortoise.website_seed_routes as seed_routes
from tortoise.sdk import TortoiseSDK

PUBLIC_IP = "93.184.216.34"


def _resolver_for(address: str = PUBLIC_IP):
    def resolve(host, port, *, type=None):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, port))]

    return resolve


def _transport(routes: dict[tuple[str, str], tuple[int, dict[str, str], bytes | None]]):
    calls: list[tuple[str, str]] = []

    def get(pinned_url: str, *, host_header: str, sni: str | None, timeout_s: float,
            max_bytes: int, accept: str):
        parts = urlsplit(pinned_url)
        host = host_header.split(":", 1)[0].lower()
        path = parts.path or "/"
        calls.append((host, path))
        status, headers, body = routes.get(
            (host, path), (404, {"content-type": "text/html"}, b"not found")
        )
        return status, headers, body

    get.calls = calls  # type: ignore[attr-defined]
    return get


HOMEPAGE_HTML = b"""<!doctype html>
<html><head><title>Acme Tools</title>
<script>window.evil = 'script-marker'</script>
<style>.hidden { display: none }</style>
</head><body>
<nav>Navigation only <a href="/pricing">Pricing</a> <a href="/docs">Docs</a></nav>
<h1>Acme Tools</h1>
<p>Acme Tools helps operations teams fix Slow handoffs with one Shared workspace.</p>
<noscript>NoScript marker</noscript>
<a href="/features">Features</a>
<a href="/about">About</a>
<a href="/blog">Blog</a>
<a href="https://other.example.com/outside">Other site</a>
<footer>Footer boilerplate <a href="/customers">Customers</a></footer>
</body></html>"""

PRICING_HTML = b"""<html><head><title>Acme Pricing</title></head>
<body><h1>Pricing</h1><p>Our starter plan costs ten dollars per seat.</p></body></html>"""


class _SeedMockModel:
    """Deterministic extractor model for document mode, emitting typed entities."""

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
                {"name": "Operations teams", "kind": "product-strategy:customerSegment",
                 "lifecycle": "created", "note": "Teams that run operations"},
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
                    "Acme Tools", "Operations teams", "Slow handoffs", "Shared workspace",
                ],
                "quote": "Acme Tools helps operations teams fix Slow handoffs with one Shared workspace.",
            }],
            "operators": [],
            "relations": [],
            "chain_notes": [],
            "link_before_create": [],
        })


# ── SSRF / URL validation ──────────────────────────────────────────────────


@pytest.mark.parametrize(
    "url, expected_code",
    [
        ("file:///etc/passwd", "invalid_url"),
        ("ftp://example.com/pricing", "invalid_url"),
        ("https://user:pass@example.com", "invalid_url"),
        ("not a url", "invalid_url"),
        ("http://localhost/", "blocked_url"),
        ("http://127.0.0.1/", "blocked_url"),
        ("http://169.254.169.254/latest/meta-data/", "blocked_url"),
        ("http://10.0.0.1/", "blocked_url"),
        ("http://172.16.0.1/", "blocked_url"),
        ("http://192.168.1.1/", "blocked_url"),
        ("http://100.64.0.1/", "blocked_url"),
        ("http://0.0.0.0/", "blocked_url"),
        ("http://224.0.0.1/", "blocked_url"),
        ("http://[::1]/", "blocked_url"),
        ("http://[::ffff:127.0.0.1]/", "blocked_url"),
    ],
)
def test_invalid_and_ssrf_urls_are_rejected(url, expected_code):
    with pytest.raises(seed.OnboardingSeedError) as excinfo:
        seed.validate_website_url(url)
    assert excinfo.value.code == expected_code
    assert excinfo.value.status_code == 422


def test_private_dns_resolution_and_redirect_to_private_ip_are_blocked():
    # A public-looking name whose resolver answer is private must be refused.
    with pytest.raises(seed.OnboardingSeedError) as excinfo:
        seed.seed_website_spine(
            sdk=None,
            url="https://public-name.example.com",
            max_pages=1,
            resolver=_resolver_for("10.0.0.1"),
            transport=_transport({}),
        )
    assert excinfo.value.code == "blocked_url"

    # A public homepage redirecting to the metadata endpoint must be refused.
    transport = _transport({
        ("example.com", "/"): (
            302,
            {"location": "http://169.254.169.254/latest/meta-data/"},
            None,
        ),
    })
    with pytest.raises(seed.OnboardingSeedError) as excinfo:
        seed.seed_website_spine(
            sdk=None,
            url="https://example.com/",
            max_pages=1,
            resolver=_resolver_for(),
            transport=transport,
        )
    assert excinfo.value.code == "blocked_url"

    # Redirect to non-HTTP(S) scheme must be refused.
    file_redirect = _transport({
        ("example.com", "/"): (302, {"location": "file:///etc/passwd"}, None),
    })
    with pytest.raises(seed.OnboardingSeedError) as excinfo:
        seed.seed_website_spine(
            sdk=None,
            url="https://example.com/",
            max_pages=1,
            resolver=_resolver_for(),
            transport=file_redirect,
        )
    assert excinfo.value.code in ("blocked_url", "invalid_url")

    # Extra URL redirecting to a private IP must fail closed with blocked_url
    # (never swallowed into HTTP 200 warnings).
    extra_redirect = _transport({
        ("example.com", "/"): (200, {"content-type": "text/html"}, HOMEPAGE_HTML),
        ("example.com", "/secret"): (
            302,
            {"location": "http://169.254.169.254/latest/meta-data/"},
            None,
        ),
    })
    with pytest.raises(seed.OnboardingSeedError) as excinfo:
        seed.crawl_website_pages(
            url="https://example.com/",
            extra_urls=["https://example.com/secret"],
            max_pages=2,
            resolver=_resolver_for(),
            transport=extra_redirect,
        )
    assert excinfo.value.code == "blocked_url"


def test_secondary_warnings_never_leak_raw_ips_and_404_attempts_are_capped():
    links = "".join(f'<a href="/dead-{i}">Dead {i}</a>' for i in range(30))
    body = f"<html><head><title>Acme</title></head><body><p>Acme content.</p>{links}</body></html>".encode()
    routes: dict[tuple[str, str], tuple[int, dict[str, str], bytes | None]] = {
        ("example.com", "/"): (200, {"content-type": "text/html"}, body),
        ("example.com", "/dead-0"): (302, {"location": "http://10.0.0.42/internal"}, None),
    }
    transport = _transport(routes)
    pages, warnings = seed.crawl_website_pages(
        url="https://example.com/",
        max_pages=5,
        resolver=_resolver_for(),
        transport=transport,
    )
    assert len(pages) == 1
    assert len(transport.calls) <= seed.MAX_FETCH_ATTEMPTS
    assert warnings
    for w in warnings:
        assert "10.0.0.42" not in w
        assert "/internal" not in w


# ── HTML extraction and bounded page selection ─────────────────────────────


def test_html_extraction_strips_boilerplate_and_resolves_links():
    parsed = seed.extract_readable_text(
        HOMEPAGE_HTML,
        content_type="text/html; charset=utf-8",
        base_url="https://example.com/",
    )
    assert parsed.title == "Acme Tools"
    assert "Acme Tools" in parsed.text
    assert "Shared workspace" in parsed.text
    for hidden in ("script-marker", ".hidden", "Navigation only", "Footer boilerplate", "NoScript marker"):
        assert hidden not in parsed.text
    assert "https://example.com/pricing" in parsed.links
    assert "https://example.com/docs" in parsed.links
    assert "https://example.com/customers" in parsed.links
    assert "https://other.example.com/outside" in parsed.links


def test_html_extraction_recovers_text_after_unclosed_skip_tag():
    parsed = seed.extract_readable_text(
        b"<html><head><title>T</title></head><body>"
        b"<nav>Menu<p>Real content about Acme</p></body></html>",
        content_type="text/html",
    )
    assert parsed.title == "T"
    assert "Real content about Acme" in parsed.text


def test_binary_payloads_are_not_decoded_as_website_text():
    pdf = b"%PDF-1.4\n\x00\x01binary payload"
    assert seed.extract_readable_text(pdf, content_type="application/pdf").text == ""
    assert seed.extract_readable_text(pdf, content_type=None).text == ""


def test_page_cap_is_bounded_to_max_pages_and_hard_cap_ten(monkeypatch, tmp_path):
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    monkeypatch.setattr(sdk_mod, "_V2SessionMock", _SeedMockModel)
    links = "".join(f'<a href="/page-{i}">Page {i}</a>' for i in range(20))
    body = f"<html><head><title>Acme</title></head><body><p>Acme content.</p>{links}</body></html>".encode()
    routes = {("example.com", "/"): (200, {"content-type": "text/html"}, body)}
    for i in range(20):
        routes[("example.com", f"/page-{i}")] = (
            200, {"content-type": "text/html"},
            f"<html><body><p>Page {i} content about Acme.</p></body></html>".encode(),
        )
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "cap.db"),
        event_log_path=str(tmp_path / "cap.jsonl"),
    )
    try:
        transport = _transport(routes)
        result = seed.seed_website_spine(
            sdk=sdk,
            url="https://example.com/",
            max_pages=3,
            resolver=_resolver_for(),
            transport=transport,
        )
        assert len(result["seeded_pages"]) == 3
        assert len(transport.calls) == 3

        transport_two = _transport(routes)
        result_two = seed.seed_website_spine(
            sdk=sdk,
            url="https://example.com/",
            max_pages=99,
            resolver=_resolver_for(),
            transport=transport_two,
        )
        assert len(result_two["seeded_pages"]) <= seed.MAX_PAGES
        assert len(transport_two.calls) <= seed.MAX_PAGES
    finally:
        sdk.close()


def test_link_selection_is_bounded_on_link_heavy_pages():
    links = "".join(f'<a href="/page-{i}">Page {i}</a>' for i in range(4000))
    body = f"<html><head><title>Acme</title></head><body><p>Acme content.</p>{links}</body></html>".encode()
    routes = {("example.com", "/"): (200, {"content-type": "text/html"}, body)}
    for i in range(4000):
        routes[("example.com", f"/page-{i}")] = (
            200, {"content-type": "text/html"},
            f"<html><body><p>Page {i} content about Acme.</p></body></html>".encode(),
        )

    started = time.monotonic()
    pages, _warnings = seed.crawl_website_pages(
        url="https://example.com/",
        max_pages=2,
        resolver=_resolver_for(),
        transport=_transport(routes),
    )
    elapsed = time.monotonic() - started
    assert len(pages) == 2
    assert elapsed < 2.0, f"link selection took {elapsed:.2f}s on a link-heavy page"
    assert all(not hasattr(page, "content") for page, _ in pages)

    parsed = seed.extract_readable_text(body, content_type="text/html", base_url="https://example.com/")
    assert len(parsed.links) >= 1000
    selected = seed._select_candidate_links(
        parsed.links, homepage_url="https://example.com/", skip_keys=set()
    )
    assert len(selected) <= seed.MAX_CANDIDATE_LINKS

    # The cap applies after scoring, so a high-signal link late in the page
    # still beats a heap of low-signal links earlier in document order.
    noisy = tuple(f"https://example.com/page-{i}" for i in range(300))
    ranked = seed._select_candidate_links(
        (*noisy, "https://example.com/pricing"),
        homepage_url="https://example.com/",
        skip_keys=set(),
    )
    assert "https://example.com/pricing" in ranked


# ── Provenance through the existing ingest pipeline ────────────────────────


def test_website_seed_links_every_seeded_entity_to_its_source(monkeypatch, tmp_path):
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    monkeypatch.setattr(sdk_mod, "_V2SessionMock", _SeedMockModel)
    routes = {
        ("example.com", "/"): (200, {"content-type": "text/html"}, HOMEPAGE_HTML),
        ("example.com", "/features"): (200, {"content-type": "text/html"}, PRICING_HTML),
    }
    transport = _transport(routes)
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "seed.db"),
        event_log_path=str(tmp_path / "seed.jsonl"),
    )
    try:
        result = seed.seed_website_spine(
            sdk=sdk,
            url="https://example.com/",
            max_pages=2,
            resolver=_resolver_for(),
            transport=transport,
        )
        assert result["spine_path"] == "/map/spine"
        assert len(result["seeded_pages"]) == 2
        assert {p["url"] for p in result["seeded_pages"]} == {
            "https://example.com/",
            "https://example.com/features",
        }
        for page in result["seeded_pages"]:
            assert page["title"]
            assert page["source_id"]
        counts = result["counts"]
        assert counts["total_entities"] == sum(
            counts[k] for k in ("products", "segments", "pain_points", "features", "other")
        )
        buckets = {e["bucket"] for e in result["entities"]}
        assert {"products", "pain_points", "features"} <= buckets
        assert counts["products"] == 1
        assert counts["segments"] == 0
        assert counts["pain_points"] == 1
        assert counts["features"] == 1
        assert isinstance(result["warnings"], list)

        g = sdk._get_proj().g
        src_rows = g.ro_query(
            "MATCH (s:Source) RETURN s.url, s.sourceKind, s.title"
        ).result_set
        assert len({r[0] for r in src_rows}) == 2
        assert all(r[1] == "website" for r in src_rows)
        for entity in result["entities"]:
            rows = g.ro_query(
                "MATCH (p:Point)-[:extractedFrom]->(s:Source) "
                "MATCH (p)-[:aboutObject|aboutSubject]->(n) "
                "WHERE coalesce(n.id, n.eventId) = $eid "
                "RETURN count(DISTINCT s)",
                params={"eid": entity["id"]},
            ).result_set
            assert int(rows[0][0]) >= 1, f"missing durable Source provenance for {entity}"
            parsed_source = urlsplit(entity["source_url"])
            assert parsed_source.scheme == "https"
            assert parsed_source.hostname == "example.com"
        point_rows = g.ro_query(
            "MATCH (p:Point)-[:extractedFrom]->(s:Source) RETURN count(p)"
        ).result_set
        assert int(point_rows[0][0]) >= 1
        from tortoise.pack_registry import registered_source_types

        assert "website" in registered_source_types()
    finally:
        sdk.close()


def test_provenance_read_failure_degrades_to_warning_and_keeps_stats(monkeypatch, tmp_path):
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    monkeypatch.setattr(sdk_mod, "_V2SessionMock", _SeedMockModel)

    def _boom(_sdk, _url):
        raise RuntimeError("provenance read failed")

    monkeypatch.setattr(seed, "_entity_rows_for_source", _boom)
    routes = {
        ("example.com", "/"): (200, {"content-type": "text/html"}, HOMEPAGE_HTML),
    }
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "prov.db"),
        event_log_path=str(tmp_path / "prov.jsonl"),
    )
    try:
        stats: dict = {}
        pages, crawl_warnings = seed.crawl_website_pages(
            url="https://example.com/",
            max_pages=1,
            resolver=_resolver_for(),
            transport=_transport(routes),
        )
        result = seed.ingest_crawled_pages(
            sdk, pages, initial_warnings=crawl_warnings, stats_out=stats
        )
        assert stats["pages_written"] == 1
        assert result["seeded_pages"][0]["url"] == "https://example.com/"
        assert any("could not read back" in w for w in result["warnings"])
    finally:
        sdk.close()


def test_seed_preview_filters_entities_outside_visibility(monkeypatch, tmp_path):
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    monkeypatch.setattr(sdk_mod, "_V2SessionMock", _SeedMockModel)
    routes = {
        ("example.com", "/"): (200, {"content-type": "text/html"}, HOMEPAGE_HTML),
    }
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "vis.db"),
        event_log_path=str(tmp_path / "vis.jsonl"),
    )
    try:
        first = seed.seed_website_spine(
            sdk=sdk,
            url="https://example.com/",
            max_pages=1,
            resolver=_resolver_for(),
            transport=_transport(routes),
        )
        ids = [entity["id"] for entity in first["entities"]]
        assert len(ids) > 1
        allowed = frozenset({ids[0]})

        class _Policy:
            allowed_ids = allowed

            def allows_node(self, entity_id):
                return entity_id in allowed

        second = seed.seed_website_spine(
            sdk=sdk,
            url="https://example.com/",
            max_pages=1,
            resolver=_resolver_for(),
            transport=_transport(routes),
            visibility=_Policy(),
        )
        assert [entity["id"] for entity in second["entities"]] == [ids[0]]
        assert second["counts"]["total_entities"] == 1
    finally:
        sdk.close()


# ── REST endpoint ──────────────────────────────────────────────────────────


def _base_org(*, membership_role: str | None = "owner"):
    org = {
        "org_id": "team-seed-001",
        "key_id": "test-seed-key",
        "tier": "pro",
        "graph_id": None,
        "graph_namespace": "team-seed-001",
        "scopes": [],
        "legacy_full_access": True,
        "delegation_depth": None,
        "created_by_key_id": None,
        "actor_user_id": "9f2c1a40-0000-4a00-8000-000000000001",
        "max_users": 5,
        "max_graphs": 5,
        "max_points": 10000,
        "max_api_keys": 5,
        "max_sessions": None,
    }
    if membership_role is not None:
        org["membership_role"] = membership_role
    return org


@pytest.fixture
def seed_client(tmp_path, monkeypatch):
    db_file = str(tmp_path / "endpoint.db")
    monkeypatch.setenv("TORTOISE_DB_PATH", db_file)
    monkeypatch.setenv("TORTOISE_DASHBOARD_URL", "https://dash.example.test")
    orig_init = TortoiseSDK.__init__

    def _patched_init(self, *args, **kwargs):
        kwargs["db_path"] = db_file
        return orig_init(self, *args, **kwargs)

    monkeypatch.setattr(ha.TortoiseSDK, "__init__", _patched_init)
    org_state = {"org": _base_org()}

    async def _override_org():
        return dict(org_state["org"])

    async def _noop_limit(*_a, **_kw):
        return {"allowed": True}

    # Freshly signed-up orgs have no operator grant in TORTOISE_GITHUB_DOCS_TOKEN_LIMITS.
    monkeypatch.delenv("TORTOISE_GITHUB_DOCS_TOKEN_LIMITS", raising=False)
    monkeypatch.delenv("TORTOISE_WEBSITE_SEED_TOKEN_BUDGET", raising=False)

    async def _limits(org_id):
        return {"org_id": org_id, "tier": "pro", "max_points": 10000}

    monkeypatch.setattr(ha, "_resolve_org_limits_off_loop", _limits)
    monkeypatch.setattr(ha, "_check_org_limit_off_loop", _noop_limit)
    monkeypatch.setattr(ha, "_record_write_op", lambda *a, **kw: None)
    monkeypatch.setattr(ha, "_enqueue_dream", lambda *a, **kw: None)
    app = ha.app
    app.dependency_overrides[ha.get_current_org_session_ungated] = _override_org
    try:
        with TestClient(app) as client:
            yield client, org_state
    finally:
        app.dependency_overrides.pop(ha.get_current_org_session_ungated, None)
        for job_id in list(seed_routes._WEBSITE_SEED_JOBS):
            seed_routes._WEBSITE_SEED_JOBS.pop(job_id, None)
        for ns in list(ha._FALLBACK_KEEPALIVE):
            anchor = ha._FALLBACK_KEEPALIVE.pop(ns, None)
            if anchor is not None:
                with contextlib.suppress(Exception):
                    anchor.close()


def _poll_seed_job(client, job_id, *, timeout_s=10.0):
    """Pump the portal loop until the job answers (or errors)."""
    deadline = time.time() + timeout_s
    res = None
    while time.time() < deadline:
        res = client.get(f"/v1/onboarding/seed-website/{job_id}")
        if res.status_code != 200:
            return res
        if res.json().get("status") == "completed":
            return res
        time.sleep(0.01)
    raise AssertionError(f"seed job did not finish: {getattr(res, 'text', '')}")


def test_endpoint_rejects_invalid_blocked_and_unreachable_urls(seed_client, monkeypatch):
    from contextvars import ContextVar

    client, org_state = seed_client

    # TestClient propagates the caller's context to the request. The app's
    # independent health and retention tasks can also open SDKs concurrently.
    in_request = ContextVar("website_request", default=False)

    def post_invalid(payload):
        token = in_request.set(True)
        try:
            return client.post("/v1/onboarding/seed-website", json=payload)
        finally:
            in_request.reset(token)

    sdk_opened = []
    orig_init = ha.TortoiseSDK.__init__

    def _spy_init(self, *args, **kwargs):
        if in_request.get():
            sdk_opened.append(True)
        return orig_init(self, *args, **kwargs)

    monkeypatch.setattr(ha.TortoiseSDK, "__init__", _spy_init)

    invalid = post_invalid({"url": "file:///etc/passwd"})
    assert invalid.status_code == 422
    assert invalid.json()["code"] == "invalid_url"
    assert invalid.json()["error"]

    blocked = post_invalid({"url": "http://127.0.0.1/"})
    assert blocked.status_code == 422
    assert blocked.json()["code"] == "blocked_url"

    blocked_extra = post_invalid(
        {"url": "https://example.com/", "extra_urls": ["http://127.0.0.1/admin"]},
    )
    assert blocked_extra.status_code == 422
    assert blocked_extra.json()["code"] == "blocked_url"
    assert sdk_opened == [], "invalid/blocked URLs must fail fast before opening an SDK handle"

    def _fail_fetch(*_args, **_kwargs):
        raise di.DocumentIngestError(
            "cannot fetch: connection refused",
            reason=di.REASON_URL_TRANSPORT,
        )

    monkeypatch.setattr(di, "fetch_document", _fail_fetch)
    started = client.post("/v1/onboarding/seed-website", json={"url": "https://example.com/"})
    assert started.status_code == 202, started.text
    failed = _poll_seed_job(client, started.json()["job_id"])
    assert failed.status_code == 502
    assert failed.json()["code"] == "fetch_failed"
    assert "connection refused" not in failed.json()["error"]

    # Read-only role is refused before any fetch.
    org_state["org"] = _base_org(membership_role="viewer")
    forbidden = client.post("/v1/onboarding/seed-website", json={"url": "https://example.com/"})
    assert forbidden.status_code == 403
    assert "INSUFFICIENT_ROLE" in forbidden.text

    # Missing session is rejected rather than treated as an authorized write.
    org_state["org"] = _base_org()
    app = ha.app
    app.dependency_overrides.pop(ha.get_current_org_session_ungated, None)
    unauth = client.post("/v1/onboarding/seed-website", json={"url": "https://example.com/"})
    assert unauth.status_code in (401, 403)


def test_endpoint_seeds_website_and_returns_preview(seed_client, monkeypatch):
    client, _org_state = seed_client
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    monkeypatch.setattr(sdk_mod, "_V2SessionMock", _SeedMockModel)

    calls = []

    def _fake_fetch_document(url, **_kwargs):
        calls.append(url)
        return di.FetchedDocument(
            url=url,
            requested_url=url,
            content=HOMEPAGE_HTML,
            content_type="text/html; charset=utf-8",
        )

    monkeypatch.setattr(di, "fetch_document", _fake_fetch_document)
    response = client.post(
        "/v1/onboarding/seed-website",
        json={"url": "https://example.com/", "max_pages": 1},
    )
    assert response.status_code == 202, response.text
    started = response.json()
    assert started["status"] == "started"
    assert started["status_url"] == f"/v1/onboarding/seed-website/{started['job_id']}?org_id=team-seed-001"
    body = _poll_seed_job(client, started["job_id"]).json()["result"]
    stored_job = seed_routes._WEBSITE_SEED_JOBS[started["job_id"]]
    assert isinstance(stored_job.get("entity_buckets"), dict)
    assert len(stored_job["entity_buckets"]) == 3
    assert calls == ["https://example.com/"]
    assert body["spine_path"] == "/map/spine"
    assert body["seeded_pages"][0]["url"] == "https://example.com/"
    assert body["seeded_pages"][0]["source_id"]
    assert body["counts"]["total_entities"] == 3
    assert body["counts"]["products"] == 1
    assert body["counts"]["segments"] == 0
    assert {e["bucket"] for e in body["entities"]} >= {
        "products", "pain_points", "features",
    }
    assert isinstance(body["warnings"], list)

    # Cross-org polling must fail closed with 404.
    _org_state["org"] = {**_base_org(), "org_id": "team-other-999"}
    cross_org = client.get(started["status_url"])
    assert cross_org.status_code == 404

def test_seed_job_checks_owners_across_pages_after_redirect(seed_client, monkeypatch, caplog):
    client, _ = seed_client
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    site = "https://www.atlas.example.com/"
    pages = [
        (seed.CrawledPageRef(site), seed.ParsedPage("Atlas", "Atlas makes Quill. Atlas makes Ink.", ())),
        (seed.CrawledPageRef(site + "news"), seed.ParsedPage("Atlas", "Rain makes Quill.", ())),
    ]
    monkeypatch.setattr(seed_routes, "crawl_website_pages", lambda **kw: (pages, []))

    class Model(_SeedMockModel):
        def complete(self, *, system, user, max_tokens=None):
            if "ENTITY RESOLUTION" in system:
                return json.dumps({"resolutions": [], "new": ["Quill"]})
            partner = "Rain makes Quill." in user
            owner = "Rain" if partner else "Atlas"
            doc = json.loads(super().complete(system=system, user=user))
            doc["entities"], doc["points"] = [], []
            for name in (["Quill"] if partner else ["Quill", "Ink"]):
                claim = f"{owner} makes {name}."
                doc["entities"].append({
                    "name": name, "kind": "product-strategy:product", "lifecycle": "created",
                    "site_role": "external" if partner else "product",
                    "site_quote": claim, "site_owner": owner,
                })
                doc["points"].append({"content": claim, "pointKind": "statement",
                                      "about_entities": [name], "quote": claim})
            return json.dumps(doc)

    monkeypatch.setattr(sdk_mod, "_V2SessionMock", Model)
    saved = []
    drafts = []
    open_sdk = seed_routes._data_sdk_for_route

    async def observe(*args, **kwargs):
        sdk = await open_sdk(*args, **kwargs)
        close = sdk.close

        def read_then_close():
            try:
                saved.extend(sdk._get_proj().g.ro_query(
                    "MATCH (p:Object {objectKind:'product-strategy:product'})-[:ownedBy]->(o) "
                    "RETURN p.name, o.name"
                ).result_set)
                drafts.extend(sdk._get_proj().g.ro_query(
                    "MATCH (p:Object)-[:realises]->(v:Object {proposedBy:'website_seed'}) "
                    "RETURN p.id, v.id, v.quote, v.sourceUrl"
                ).result_set)
            finally:
                close()

        monkeypatch.setattr(sdk, "close", read_then_close)
        return sdk

    monkeypatch.setattr(seed_routes, "_data_sdk_for_route", observe)
    started = client.post("/v1/onboarding/seed-website",
                          json={"url": "https://atlas.example.com/", "max_pages": 2})
    assert started.status_code == 202, started.text
    done = _poll_seed_job(client, started.json()["job_id"], timeout_s=60)
    assert done.status_code == 200, done.text
    result = done.json()["result"]
    assert len(result["seeded_pages"]) == 2
    assert saved == [["Ink", "Atlas"]]
    product = result["proposals"]["product"]
    draft = result["proposals"]["value_proposition"]
    assert product["name"] == "Ink"
    assert draft["quote"] == "Atlas makes Ink."
    assert draft["source_url"] == site
    assert drafts == [[product["id"], draft["id"], draft["quote"], site]]
    assert "Conflicting product ownership" in caplog.text
    assert not any("Conflicting product ownership" in w for w in result["warnings"])


def test_preview_visibility_filter_recomputes_counts_for_filtered_poller():
    result = {
        "seeded_pages": [{"url": "https://example.com/", "title": "Acme", "source_id": "s1"}],
        "counts": {"products": 2, "segments": 0, "pain_points": 0, "features": 0, "other": 0, "total_entities": 2},
        "entities": [
            {"id": "e1", "name": "Acme", "bucket": "products", "source_url": "https://example.com/"},
            {"id": "e2", "name": "Beta", "bucket": "products", "source_url": "https://example.com/"},
        ],
    }

    class _Policy:
        allowed_ids = frozenset({"e1"})

        def allows_node(self, entity_id):
            return entity_id in self.allowed_ids

    filtered = seed.filter_preview_for_visibility(result, _Policy())
    assert [row["id"] for row in filtered["entities"]] == ["e1"]
    assert filtered["counts"]["total_entities"] == 1
    assert seed.filter_preview_for_visibility(result, None) is result


def test_seed_job_poll_requires_read_scope_and_graph_lock(seed_client):
    client, org_state = seed_client
    job_id = "job-poll-guard"
    seed_routes._WEBSITE_SEED_JOBS[job_id] = {
        "job_id": job_id,
        "org_id": "team-seed-001",
        "graph_id": "graph-a",
        "status": "completed",
        "created_at": time.time(),
        "result": {"seeded_pages": [], "counts": {}, "entities": [], "warnings": [], "spine_path": "/map/spine"},
        "error": None,
        "code": None,
        "status_code": None,
    }

    scoped = _base_org()
    scoped["key_id"] = "scoped-key"
    scoped["legacy_full_access"] = False
    scoped["scopes"] = []
    org_state["org"] = scoped
    no_scope = client.get(f"/v1/onboarding/seed-website/{job_id}")
    assert no_scope.status_code == 403
    assert "INSUFFICIENT_SCOPE" in no_scope.text

    locked = _base_org()
    locked["graph_id"] = "graph-b"
    org_state["org"] = locked
    wrong_graph = client.get(f"/v1/onboarding/seed-website/{job_id}")
    assert wrong_graph.status_code == 403
    assert "GRAPH_SCOPE_LOCKED" in wrong_graph.text

    org_state["org"] = _base_org()
    seed_routes._WEBSITE_SEED_JOBS[job_id]["graph_id"] = None
    own = client.get(f"/v1/onboarding/seed-website/{job_id}")
    assert own.status_code == 200
    assert own.json()["status"] == "completed"

    # A default-graph job (graph_id None) still refuses a graph-bound credential,
    # even when the stored job carries no graph_namespace.
    seed_routes._WEBSITE_SEED_JOBS[job_id]["graph_namespace"] = None
    org_state["org"] = locked
    bound_on_default = client.get(f"/v1/onboarding/seed-website/{job_id}")
    assert bound_on_default.status_code == 404
    org_state["org"] = _base_org()

    # Pruning evicts only terminal jobs; a started job is not silently dropped.
    seed_routes._WEBSITE_SEED_JOBS["stale-job"] = {
        "job_id": "stale-job", "org_id": "team-seed-001", "graph_id": None,
        "status": "started", "created_at": time.time() - seed_routes._JOB_EVICT_S - 5,
        "result": None, "error": None, "code": None, "status_code": None,
    }
    seed_routes._prune_jobs(time.time())
    assert "stale-job" in seed_routes._WEBSITE_SEED_JOBS
    seed_routes._WEBSITE_SEED_JOBS["stale-job"]["status"] = "completed"
    seed_routes._prune_jobs(time.time())
    assert "stale-job" not in seed_routes._WEBSITE_SEED_JOBS


def test_endpoint_maps_quota_refusal_to_quota_exceeded(seed_client, monkeypatch):
    from fastapi import HTTPException

    client, _org_state = seed_client

    async def _refuse(*_a, **_kw):
        raise HTTPException(status_code=402, detail={"error_code": "QUOTA_EXCEEDED"})

    monkeypatch.setattr(ha, "_check_org_limit_off_loop", _refuse)
    monkeypatch.setattr(
        di,
        "fetch_document",
        lambda url, **_kw: di.FetchedDocument(
            url=url,
            requested_url=url,
            content=HOMEPAGE_HTML,
            content_type="text/html; charset=utf-8",
        ),
    )
    started = client.post(
        "/v1/onboarding/seed-website",
        json={"url": "https://example.com/", "max_pages": 1},
    )
    assert started.status_code == 202, started.text
    failed = _poll_seed_job(client, started.json()["job_id"])
    assert failed.status_code == 402
    assert failed.json()["code"] == "quota_exceeded"


def test_reseed_does_not_over_meter_written_entities(tmp_path, monkeypatch):
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    monkeypatch.setattr(sdk_mod, "_V2SessionMock", _SeedMockModel)

    def _fake_fetch(url, **_kwargs):
        return di.FetchedDocument(
            url=url,
            requested_url=url,
            content=HOMEPAGE_HTML,
            content_type="text/html; charset=utf-8",
        )

    monkeypatch.setattr(di, "fetch_document", _fake_fetch)
    sdk = TortoiseSDK(db_path=str(tmp_path / "reseed.db"))
    try:
        pages, crawl_warnings = seed.crawl_website_pages(url="https://example.com/", max_pages=1)
        first_stats: dict = {}
        first = seed.ingest_crawled_pages(
            sdk,
            pages,
            initial_warnings=crawl_warnings,
            stats_out=first_stats,
        )
        assert first["counts"]["total_entities"] == 3
        assert first_stats["pages_written"] == 1
        assert first_stats["entities_written"] > 0

        second_stats: dict = {}
        second = seed.ingest_crawled_pages(
            sdk,
            pages,
            initial_warnings=crawl_warnings,
            stats_out=second_stats,
        )
        assert second["counts"]["total_entities"] == 3
        assert second_stats["pages_written"] == 0
        assert second_stats["entities_written"] == 0

        # Merging two pages that reference the same entities deduplicates counts.
        merged = seed.merge_page_results([first, second])
        assert merged["counts"]["total_entities"] == 3
        assert merged["counts"]["products"] == 1
        assert "_entity_buckets" not in merged
    finally:
        sdk.close()


def test_merge_page_results_dedupes_overlaps_past_the_preview_cap():
    """Counts derive from the full entity set, not the capped preview list."""
    total = seed.MAX_PREVIEW_ENTITIES + 5
    entity_ids = [f"ent-{i:03d}" for i in range(total)]
    page = {
        "seeded_pages": [
            {"url": "https://example.com/", "title": "Acme", "source_id": "s1"}
        ],
        "counts": {
            "products": total,
            "segments": 0,
            "pain_points": 0,
            "features": 0,
            "other": 0,
            "total_entities": total,
        },
        # The preview list is capped; the full map is what merge must use.
        "entities": [
            {
                "id": eid,
                "name": eid,
                "kind": "product",
                "bucket": "products",
                "source_url": "https://example.com/",
            }
            for eid in entity_ids[: seed.MAX_PREVIEW_ENTITIES]
        ],
        "warnings": [],
        "spine_path": seed.SPINE_PATH,
        "_entity_buckets": {eid: "products" for eid in entity_ids},
    }
    merged = seed.merge_page_results([page, dict(page)])
    assert len(merged["seeded_pages"]) == 1
    assert merged["counts"]["products"] == total
    assert merged["counts"]["total_entities"] == total
    assert len(merged["seeded_pages"]) == 1
    assert "_entity_buckets" not in merged


def test_visibility_filter_keeps_full_counts_past_preview_cap():
    entities = [
        {"id": f"e{i}", "bucket": "products", "name": f"E{i}"} for i in range(30)
    ]
    result = {
        "seeded_pages": [{"url": "https://example.com/"}],
        "entities": entities[:25],
        "counts": {
            "products": 30, "segments": 0, "pain_points": 0,
            "features": 0, "other": 0, "total_entities": 30,
        },
        "warnings": [],
    }
    buckets = {f"e{i}": "products" for i in range(30)}

    class _Policy:
        allowed_ids = frozenset(f"e{i}" for i in range(29))

        def allows_node(self, entity_id):
            return entity_id in self.allowed_ids

    filtered = seed.filter_preview_for_visibility(
        result, _Policy(), entity_buckets=buckets
    )
    assert filtered["counts"]["total_entities"] == 29
    assert len(filtered["entities"]) == 25


def test_endpoint_poll_visibility_filters_from_full_entity_buckets(
    seed_client, monkeypatch
):
    """The completed job persists its full id→bucket map, so a poller's
    visibility filter counts hidden entities past the 25-item preview cap."""
    client, _org_state = seed_client
    monkeypatch.setattr(
        seed_routes, "crawl_website_pages",
        lambda **_kw: ([(seed.CrawledPageRef("https://example.com/"), "parsed")], [])
    )
    total = seed.MAX_PREVIEW_ENTITIES + 5
    entity_ids = [f"ent-{i:03d}" for i in range(total)]
    page_result = {
        "seeded_pages": [
            {"url": "https://example.com/", "title": "Acme", "source_id": "s1"}
        ],
        "counts": {
            "products": total,
            "segments": 0,
            "pain_points": 0,
            "features": 0,
            "other": 0,
            "total_entities": total,
        },
        "entities": [
            {
                "id": eid,
                "name": eid,
                "kind": "product",
                "bucket": "products",
                "source_url": "https://example.com/",
            }
            for eid in entity_ids[: seed.MAX_PREVIEW_ENTITIES]
        ],
        "warnings": [],
        "spine_path": seed.SPINE_PATH,
        "_entity_buckets": {eid: "products" for eid in entity_ids},
    }
    monkeypatch.setattr(
        seed_routes,
        "ingest_crawled_pages",
        lambda *_a, **_kw: {**page_result, "_entity_buckets": dict(page_result["_entity_buckets"])},
    )
    started = client.post(
        "/v1/onboarding/seed-website",
        json={"url": "https://example.com/", "max_pages": 1},
    )
    assert started.status_code == 202, started.text
    job_id = started.json()["job_id"]
    done = _poll_seed_job(client, job_id)
    assert done.status_code == 200, done.text
    assert done.json()["result"]["counts"]["total_entities"] == total

    class _Policy:
        allowed_ids = frozenset(entity_ids[1:])

        def allows_node(self, entity_id):
            return entity_id in self.allowed_ids

    base_org = _base_org()

    async def _authorize(_org, _access, _op, graph_id=None, **_kwargs):
        scoped = dict(base_org)
        scoped["graph_id"] = graph_id
        return scoped, set(), _Policy()

    monkeypatch.setattr(seed_routes, "_authorize_workspace_access", _authorize)
    filtered = client.get(f"/v1/onboarding/seed-website/{job_id}")
    assert filtered.status_code == 200, filtered.text
    body = filtered.json()["result"]
    assert body["counts"]["total_entities"] == total - 1
    assert body["counts"]["products"] == total - 1
    assert [row["id"] for row in body["entities"]] == entity_ids[1 : seed.MAX_PREVIEW_ENTITIES]


def test_poll_visibility_filter_uses_full_entity_buckets(seed_client, monkeypatch):
    import tortoise.sense_making_routes as smr

    client, _org_state = seed_client
    job_id = "job-vis-full"
    result = {
        "seeded_pages": [{"url": "https://example.com/"}],
        "entities": [
            {"id": f"e{i}", "bucket": "products", "name": f"E{i}"}
            for i in range(25)
        ],
        "counts": {
            "products": 30, "segments": 0, "pain_points": 0,
            "features": 0, "other": 0, "total_entities": 30,
        },
        "warnings": [],
        "spine_path": "/map/spine",
    }
    seed_routes._WEBSITE_SEED_JOBS[job_id] = {
        "job_id": job_id,
        "org_id": "team-seed-001",
        "graph_id": None,
        "graph_namespace": "team-seed-001",
        "status": "completed",
        "created_at": time.time(),
        "result": result,
        "entity_buckets": {f"e{i}": "products" for i in range(30)},
        "error": None,
        "code": None,
        "status_code": None,
    }

    class _Policy:
        allowed_ids = frozenset(f"e{i}" for i in range(29))

        def allows_node(self, entity_id):
            return entity_id in self.allowed_ids

    monkeypatch.setattr(smr, "_resolve_read_visibility", lambda _org: _Policy())
    res = client.get(f"/v1/onboarding/seed-website/{job_id}")
    assert res.status_code == 200
    body = res.json()["result"]
    assert body["counts"]["total_entities"] == 29


def test_cohort_cost_cap_refusal_is_402_quota_exceeded(seed_client, monkeypatch):
    """A cohort spend-cap refusal is the calm 402 limit notice, not a 500."""
    client, _org_state = seed_client
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    monkeypatch.setattr(sdk_mod, "_V2SessionMock", _SeedMockModel)

    def _fake_fetch(url, **_kwargs):
        return di.FetchedDocument(
            url=url,
            requested_url=url,
            content=HOMEPAGE_HTML,
            content_type="text/html; charset=utf-8",
        )

    monkeypatch.setattr(di, "fetch_document", _fake_fetch)

    import tortoise.cohort_cost as cohort_cost

    def _cap_exceeded(_org, **_kwargs):
        raise cohort_cost.CohortCostCapExceeded("cohort spend cap reached: $12.34")

    monkeypatch.setattr(cohort_cost, "enforce_cohort_cost_cap", _cap_exceeded)
    started = client.post(
        "/v1/onboarding/seed-website",
        json={"url": "https://example.com/", "max_pages": 1},
    )
    assert started.status_code == 202, started.text
    failed = _poll_seed_job(client, started.json()["job_id"])
    assert failed.status_code == 402, failed.text
    body = failed.json()
    assert body["code"] == "quota_exceeded"
    assert body["error"] == seed_routes._SAFE_ERROR_MESSAGES["quota_exceeded"]
    assert "12.34" not in failed.text


def test_conflicting_seed_request_is_refused_not_aliased(seed_client, monkeypatch):
    """An in-flight seed job must not be aliased to a different target."""
    client, _org_state = seed_client
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    monkeypatch.setattr(sdk_mod, "_V2SessionMock", _SeedMockModel)

    crawl_started = threading.Event()
    release_crawl = threading.Event()

    def _blocking_crawl(*, url, extra_urls=None, max_pages=None, **_kwargs):
        crawl_started.set()
        release_crawl.wait(timeout=10)
        return [], []

    monkeypatch.setattr(seed_routes, "crawl_website_pages", _blocking_crawl)
    first = client.post("/v1/onboarding/seed-website", json={"url": "https://example.com/"})
    assert first.status_code == 202, first.text
    assert crawl_started.wait(timeout=5)
    first_job_id = first.json()["job_id"]

    # The same target still reuses the in-flight job.
    repeat = client.post("/v1/onboarding/seed-website", json={"url": "https://example.com/"})
    assert repeat.status_code == 202, repeat.text
    assert repeat.json()["job_id"] == first_job_id

    # A DIFFERENT website is refused (409 busy), never handed the first job's id.
    other = client.post(
        "/v1/onboarding/seed-website", json={"url": "https://other.example.com/"}
    )
    assert other.status_code == 409, other.text
    assert other.json()["code"] == "busy"
    assert "job_id" not in other.json()

    # Same primary URL with different extra URLs is also a different request.
    extra = client.post(
        "/v1/onboarding/seed-website",
        json={"url": "https://example.com/", "extra_urls": ["https://example.com/pricing"]},
    )
    assert extra.status_code == 409, extra.text
    assert extra.json()["code"] == "busy"

    # A different graph is a different single-flight lane and starts its own job.
    async def _resolve_ns(org_id, gid):
        return f"{org_id}-{gid}"

    monkeypatch.setattr(ha, "_resolve_graph_data_namespace", _resolve_ns)
    monkeypatch.setattr(ha, "_assert_graph_owned", lambda *a, **kw: None)
    other_graph = client.post(
        "/v1/onboarding/seed-website",
        json={"url": "https://example.com/", "graph_id": "graph-2"},
    )
    assert other_graph.status_code == 202, other_graph.text
    graph_job_id = other_graph.json()["job_id"]
    assert graph_job_id != first_job_id

    # A third concurrent graph for the SAME org hits the per-org cap (429 busy),
    # preventing one tenant from exhausting global slots for other tenants.
    third_graph = client.post(
        "/v1/onboarding/seed-website",
        json={"url": "https://example.com/", "graph_id": "graph-3"},
    )
    assert third_graph.status_code == 429, third_graph.text
    assert third_graph.json()["code"] == "busy"

    # A DIFFERENT org is unaffected by the first org's per-org cap.
    _org_state["org"] = {
        **_base_org(),
        "org_id": "team-other-002",
        "graph_namespace": "team-other-002",
    }
    other_org = client.post(
        "/v1/onboarding/seed-website",
        json={"url": "https://example.com/"},
    )
    assert other_org.status_code == 202, other_org.text
    other_org_job_id = other_org.json()["job_id"]

    release_crawl.set()
    _org_state["org"] = _base_org()
    for jid in (first_job_id, graph_job_id):
        failed = _poll_seed_job(client, jid)
        assert failed.status_code == 502, failed.text
        assert failed.json()["code"] == "fetch_failed"
    _org_state["org"] = {
        **_base_org(),
        "org_id": "team-other-002",
        "graph_namespace": "team-other-002",
    }
    other_failed = _poll_seed_job(client, other_org_job_id)
    assert other_failed.status_code == 502, other_failed.text


def test_zero_token_allowance_degrades_to_stored_pending_not_402(seed_client, monkeypatch):
    """Explicit zero/exhausted token allowance stores the Source cleanly instead of 402."""
    client, _org_state = seed_client
    saved = []
    ingest = seed_routes.ingest_crawled_pages

    def read_back(sdk, *args, **kwargs):
        result = ingest(sdk, *args, **kwargs)
        read = sdk._get_proj().g.ro_query
        saved.append((
            read("MATCH (s:Source {url: 'https://example.com/'}) "
                 "RETURN s.needs_extraction").result_set,
            read("MATCH (p:Object {objectKind: 'product-strategy:product'}) "
                 "RETURN p.name").result_set,
        ))
        return result

    monkeypatch.setattr(seed_routes, "ingest_crawled_pages", read_back)
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    monkeypatch.setattr(sdk_mod, "_V2SessionMock", _SeedMockModel)
    monkeypatch.setenv(
        "TORTOISE_GITHUB_DOCS_TOKEN_LIMITS",
        json.dumps({"team-seed-001": 0}),
    )

    def _fake_fetch(url, **_kwargs):
        return di.FetchedDocument(
            url=url,
            requested_url=url,
            content=HOMEPAGE_HTML,
            content_type="text/html; charset=utf-8",
        )

    monkeypatch.setattr(di, "fetch_document", _fake_fetch)
    started = client.post(
        "/v1/onboarding/seed-website",
        json={"url": "https://example.com/", "max_pages": 1},
    )
    assert started.status_code == 202, started.text
    done = _poll_seed_job(client, started.json()["job_id"])
    assert done.status_code == 200, done.text
    result = done.json()["result"]
    assert len(result["seeded_pages"]) == 1
    assert result["seeded_pages"][0]["url"] == "https://example.com/"
    # The page is stored for later extraction. A site title alone cannot
    # establish a product or supply an editable product suggestion.
    assert saved == [([[True]], [])]
    assert result["seeded_pages"][0]["source_id"]
    assert result["counts"]["total_entities"] == 0
    assert result["counts"]["products"] == 0
    assert result["entities"] == []
    assert result["proposals"]["product"] is None
    assert any("could not map all of its details yet" in w for w in result["warnings"])


def test_effective_seed_limits_fail_closed_on_malformed_env(monkeypatch):
    monkeypatch.delenv("TORTOISE_WEBSITE_SEED_TOKEN_BUDGET", raising=False)
    monkeypatch.setenv("TORTOISE_GITHUB_DOCS_TOKEN_LIMITS", "{not-json")
    assert seed_routes._effective_seed_limits("org-a", {}) == {}
    monkeypatch.setenv("TORTOISE_GITHUB_DOCS_TOKEN_LIMITS", "[1, 2]")
    assert seed_routes._effective_seed_limits("org-a", {}) == {}
    monkeypatch.delenv("TORTOISE_GITHUB_DOCS_TOKEN_LIMITS", raising=False)
    monkeypatch.setenv("TORTOISE_WEBSITE_SEED_TOKEN_BUDGET", "not-an-int")
    assert seed_routes._effective_seed_limits("org-a", {})["max_extraction_tokens"] == 0
    monkeypatch.setenv("TORTOISE_WEBSITE_SEED_TOKEN_BUDGET", "-5")
    assert seed_routes._effective_seed_limits("org-a", {})["max_extraction_tokens"] == 0



def test_ingest_quota_fault_propagates_instead_of_blaming_the_website():
    """Quota/infra faults must reach the job error mapper, not become a page warning."""
    from tortoise.quota import QuotaExceededError

    class _QuotaSDK:
        def _ingest_document_text(self, *_args, **_kwargs):
            raise QuotaExceededError("cache fold denied")

    class _PageValueSDK:
        def _ingest_document_text(self, *_args, **_kwargs):
            raise ValueError("text is too large")

    page = (
        seed.CrawledPageRef(url="https://example.com/"),
        seed.ParsedPage("Acme", "Acme content.", ()),
    )
    with pytest.raises(QuotaExceededError):
        seed.ingest_crawled_pages(_QuotaSDK(), [page])
    with pytest.raises(seed.OnboardingSeedError) as excinfo:
        seed.ingest_crawled_pages(_PageValueSDK(), [page])
    assert excinfo.value.code == seed.ERR_FETCH_FAILED

    quota = seed_routes._error_for_exception(QuotaExceededError("points cap"))
    assert (quota["code"], quota["status_code"]) == ("quota_exceeded", 402)
    denied = seed_routes._error_for_exception(PermissionError("declined"))
    assert (denied["code"], denied["status_code"]) == ("forbidden", 403)


@pytest.mark.parametrize(
    "kind, expected_bucket",
    [
        ("product-strategy:product", "products"),
        ("product-strategy:valueProposition", "products"),
        ("product-strategy:feature", "features"),
        ("product-strategy:capability", "features"),
        ("product-strategy:customerProblem", "pain_points"),
        ("product-strategy:jobToBeDone", "pain_points"),
        ("product-strategy:customerSegment", "segments"),
        ("gtm:icp", "segments"),
        ("marketing:audience", "segments"),
        ("product-strategy:customer", "other"),
        ("core:user", "other"),
        # Exact token matching must not collide on substrings like "user",
        # "market", "feature", or "product".
        ("product-strategy:userJourney", "other"),
        ("product-strategy:marketResearch", "other"),
        ("product-strategy:featureSpec", "other"),
        ("product-strategy:productSpec", "other"),
        ("product-strategy:useCase", "other"),
        ("core:workflow", "other"),
        ("finance:revenueStream", "other"),
        ("userStory", "other"),
        ("userFlow", "other"),
    ],
)
def test_classify_entity_bucket_uses_exact_tokens(kind, expected_bucket):
    assert seed.classify_entity_bucket(kind) == expected_bucket
