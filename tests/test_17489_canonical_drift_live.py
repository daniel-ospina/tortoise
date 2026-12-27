"""Behavioral proofs for #17489 — live canonical drift writers, normalized
prose-vs-official contradiction detection, schema/unit/FX/timezone
normalization, and D4 Option F immutable-field Drift Health Cards."""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
from datetime import UTC, datetime, timedelta

os.environ.setdefault("TORTOISE_SECRET_PEPPER", "test-static-pepper")
os.environ.setdefault("RATE_LIMIT_DISABLED", "1")

import httpx
import pytest
from fastapi.testclient import TestClient

import tortoise.hosted_api as ha
from tests._github_mock import MockGitHubTransport, gh_issue
from tortoise import canonical_schema
from tortoise.canonical_drift import (
    classify_signal_against_official,
    encode_official_state,
    evaluate_entity_drift,
    list_drift_queue,
    register_canonical_system,
    register_semantic_triage,
    reset_canonical_systems,
    reset_semantic_triage,
)
from tortoise.canonical_normalize import (
    clear_fx_rates,
    compare_money,
    normalize_period_hint,
    normalize_timestamp,
    parse_money,
    period_hints_compatible,
    register_fx_rate,
    timestamps_equivalent,
)
from tortoise.canonical_schema import (
    merge_property_authority,
    unresolved_authority_properties,
)
from tortoise.connectors.analytic_base import (
    canonical_sync_fields,
    canonical_sync_props,
    stamp_canonical_record,
)
from tortoise.hosted_api import TortoiseSDK, app, get_current_org_session_ungated
from tortoise.indexer.github_indexer import GitHubIndexer

_NAMESPACE = "team-17489"


@pytest.fixture(autouse=True)
def _clean_contract_registries():
    reset_canonical_systems()
    reset_semantic_triage()
    clear_fx_rates()
    yield
    reset_canonical_systems()
    reset_semantic_triage()
    clear_fx_rates()


def _days_ago(days: float) -> str:
    return (datetime.now(UTC) - timedelta(days=days)).isoformat()


def _base_org() -> dict:
    return {
        "org_id": "team-17489",
        "key_id": "key-17489",
        "tier": "pro",
        "graph_id": None,
        "graph_namespace": "team-17489",
        "scopes": ["graphs:read", "graphs:write"],
        "legacy_full_access": True,
        "membership_role": "owner",
        "actor_user_id": "owner-actor-17489",
        "max_users": 5,
        "max_graphs": 5,
        "max_points": 10000,
        "max_api_keys": 5,
        "max_sessions": None,
    }


@pytest.fixture
def live_env(tmp_path, monkeypatch):
    """Embedded FalkorDB + real FastAPI route + real GitHub indexer transport."""
    db_file = str(tmp_path / "c17489.db")
    monkeypatch.setenv("TORTOISE_DB_PATH", db_file)
    monkeypatch.setenv("TORTOISE_DASHBOARD_URL", "https://dash.example.test")
    monkeypatch.setattr(
        "tortoise.embeddings.compute_embedding", lambda *a, **k: None
    )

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

    monkeypatch.setattr(ha, "_check_org_limit_off_loop", _noop_limit)
    monkeypatch.setattr(ha, "_record_write_op", lambda *a, **kw: None)
    monkeypatch.setattr(ha, "_enqueue_dream", lambda *a, **kw: None)
    app.dependency_overrides[get_current_org_session_ungated] = _override_org
    client = TestClient(app)

    def _sdk() -> TortoiseSDK:
        return TortoiseSDK(db_path=db_file, namespace=_NAMESPACE)

    try:
        yield client, _sdk
    finally:
        app.dependency_overrides.pop(get_current_org_session_ungated, None)
        for ns in list(ha._FALLBACK_KEEPALIVE):
            anchor = ha._FALLBACK_KEEPALIVE.pop(ns, None)
            if anchor is not None:
                with contextlib.suppress(Exception):
                    anchor.close()


def _create_entity(sdk: TortoiseSDK, name: str, **props) -> str:
    defaults = {"objectKind": "core:Project", "status": "live"}
    defaults.update(props)
    return sdk.create_entity("object", name, **defaults)["node"]["id"]


def _attach_prose_signal(
    sdk: TortoiseSDK,
    entity_id: str,
    *,
    slug: str,
    text: str,
    observed_at: str,
    tier: str = "T1",
) -> str:
    url = f"https://signals.example.test/{slug}"
    src = sdk.register_source(
        url, "document", title=text, tier=tier, sourceDate=observed_at
    )
    sid = str(src.get("id") or (src.get("node") or {}).get("id") or url)
    from tortoise.projection_eviction import _graph_query

    _graph_query(
        sdk._get_proj().g,
        "MATCH (n:Object {id:$nid}), (s:Source) WHERE s.id = $sid OR s.url = $url "
        "MERGE (s)-[:references]->(n)",
        {"nid": entity_id, "sid": sid, "url": url},
    )
    return sid


def _raw_props(sdk: TortoiseSDK, entity_id: str) -> dict:
    rows = sdk._get_proj().g.ro_query(
        "MATCH (n) WHERE coalesce(n.id, n.eventId, n.url) = $id "
        "RETURN properties(n) LIMIT 1",
        params={"id": entity_id},
    ).result_set
    return dict(rows[0][0] or {}) if rows else {}


# ── 1. Normalization contracts ───────────────────────────────────────────────
def test_normalization_contracts_money_period_fx_and_timezone():
    # $10k/mo == $120k/yr and $4,167/mo ≈ $50k/yr: equivalent, NOT contradiction.
    for a_text, b_text in (
        ("$10k/mo", "$120k/yr"),
        ("$4,167/mo", "$50,000/yr"),
        ("$50k ARR", "$50,000/yr"),
    ):
        cmp = compare_money(parse_money(a_text), parse_money(b_text))
        assert cmp.status == "equivalent", (a_text, b_text, cmp.to_dict())

    # $50k ARR vs $40k annual: genuine contradiction.
    cmp = compare_money(parse_money("$50k ARR"), parse_money("$40k annual"))
    assert cmp.status == "contradicts"
    assert "contradiction" in cmp.reason

    # Different currency with no FX rate is incomparable, never a contradiction.
    eur = parse_money("€9.2k")
    usd = parse_money("$50,000/yr")
    assert eur is not None and eur.currency == "EUR"
    cmp = compare_money(usd, parse_money("€50k/yr"))
    assert cmp.status == "incomparable"
    assert cmp.reason == "currency_not_comparable"

    # Dated FX conversion makes it comparable again.
    register_fx_rate("EUR", "USD", "1.10", as_of="2026-01-01")
    cmp = compare_money(
        parse_money("$55k/yr"), parse_money("€50k/yr"), as_of="2026-06-01"
    )
    assert cmp.status == "equivalent"
    assert parse_money("€9.2k").amount == parse_money("€9,200").amount

    # Currency-code word boundaries: ordinary words ending in a code are not money.
    assert parse_money("The account is open 30 days with no movement") is None
    assert parse_money("fraud 500") is None

    # Week/day periods and canonicalized default periods.
    wk = parse_money("$100 per week")
    assert wk is not None and wk.period == "week"
    assert parse_money("$100 weekly").period == "week"
    assert parse_money("$100 per day").period == "day"
    assert compare_money(wk, parse_money("$20,000/yr")).status == "contradicts"
    defaulted = parse_money("$10k", default_currency="USD", default_period="monthly")
    assert defaulted.period == "month"
    assert compare_money(defaulted, parse_money("$120k/yr")).status == "equivalent"

    # ISO-8601 timezone offsets normalize to canonical UTC (#11708).
    assert normalize_timestamp("2026-01-01T12:00:00+02:00") == "2026-01-01T10:00:00Z"
    assert timestamps_equivalent(
        "2026-01-01T12:00:00+02:00", "2026-01-01T10:00:00Z"
    )
    assert not timestamps_equivalent(
        "2026-01-01T12:00:00+02:00", "2026-01-01T10:00:01Z"
    )

    # Quarter / date period hints.
    assert normalize_period_hint("renewal Q4 2026") == "2026-Q4"
    assert normalize_period_hint("2026-09-30") == "2026-09-30"
    assert normalize_period_hint("2027-01") == "2027-01"
    assert normalize_period_hint("2027-01-15T00:00:00Z") == "2027-01-15"
    assert period_hints_compatible("2026-Q3", "2026-08") is True
    assert period_hints_compatible("2026-Q3", "2026-Q4") is False
    # Partial granularity overlaps: Q3 covers 2026-09-30; month covers day.
    assert period_hints_compatible("2026-Q3", "2026-09-30") is True
    assert period_hints_compatible("2027-01", "2027-01-15") is True
    assert period_hints_compatible("2026-Q3", "2026-10-01") is False

    # Suffix words must not be swallowed as magnitude letters: "$42,000 monthly"
    # is monthly (not 42,000 million), and "$5 million per year" is annual.
    monthly = parse_money("$42,000 monthly")
    assert monthly is not None
    assert monthly.amount == parse_money("$42,000").amount
    assert monthly.period == "month"
    assert compare_money(monthly, parse_money("$504,000/yr")).status == "equivalent"
    annual_millions = parse_money("$5 million per year")
    assert annual_millions is not None
    assert annual_millions.period == "year"
    assert compare_money(annual_millions, parse_money("$5,000,000/yr")).status == "equivalent"


# ── 2. Live GitHub indexer stamps canonical binding + drift queue ────────────
def test_github_indexer_stamps_canonical_binding_and_populates_drift(live_env, tmp_path):
    client, seed_sdk = live_env
    sdk = seed_sdk()
    try:
        transport = MockGitHubTransport(issues=[gh_issue(42)])
        indexer = GitHubIndexer(
            "fake-token", httpx_client=httpx.AsyncClient(transport=transport)
        )
        loop = asyncio.new_event_loop()
        try:
            stats = loop.run_until_complete(indexer.index_repo(sdk, "acme/repo1"))
        finally:
            loop.close()
        assert stats["processed"] == 1

        entity_id = "github-issue-acme/repo1-42"
        props = _raw_props(sdk, entity_id)
        assert props["canonicalSystem"] == "github"
        assert props["externalId"] == "github:issue:acme/repo1#42"
        assert parse_money(props["lastSyncedAt"]) is None  # timestamp, not money
        assert normalize_timestamp(props["lastSyncedAt"]) is not None
        official = json.loads(props["officialState"])
        assert official["status"] == "open"
        assert official["repo"] == "acme/repo1"
        authority = json.loads(props["propertyAuthority"])
        assert authority["status"]["authority"] == "github"
        assert authority["status"]["fieldId"] == "github.issue.state"
        schema = json.loads(props["canonicalFieldSchema"])
        assert "github.issue.state" in schema
        assert schema["github.issue.state"]["canonicalProperty"] == "status"

        from tortoise.projection_eviction import _graph_query

        # Re-poll reconciles against the STORED schema/authority: a label drift
        # emits a health card and another provider's authority conflict is
        # preserved (not clobbered by arrival order).
        stored_schema = json.loads(props["canonicalFieldSchema"])
        stored_schema["github.issue.state"]["label"] = "Old State Label"
        stored_authority = json.loads(props["propertyAuthority"])
        stored_authority["status"] = {
            "authority": "OtherSystem",
            "system": "OtherSystem",
            "fieldId": "other.status",
            "label": "Status",
        }
        _graph_query(
            sdk._get_proj().g,
            "MATCH (n:Object {id:$id}) SET n.canonicalFieldSchema = $schema, "
            "n.propertyAuthority = $authority, n.driftHealthCards = $cards",
            {
                "id": entity_id,
                "schema": json.dumps(stored_schema),
                "authority": json.dumps(stored_authority),
                "cards": "[]",
            },
        )
        transport2 = MockGitHubTransport(issues=[gh_issue(42)])
        indexer2 = GitHubIndexer(
            "fake-token", httpx_client=httpx.AsyncClient(transport=transport2)
        )
        loop = asyncio.new_event_loop()
        try:
            stats2 = loop.run_until_complete(indexer2.index_repo(sdk, "acme/repo1"))
        finally:
            loop.close()
        assert stats2["processed"] == 1, stats2
        props2 = _raw_props(sdk, entity_id)
        cards2 = json.loads(props2["driftHealthCards"])
        assert any(
            c["kind"] == "field_renamed"
            and c["field_id"] == "github.issue.state"
            and c["entity_id"] == entity_id
            for c in cards2
        )
        auth2 = json.loads(props2["propertyAuthority"])
        assert auth2["status"].get("unresolved") is True
        assert len(auth2["status"].get("candidates") or []) == 2

        # Simulate the sync having happened 2 days ago (the indexer stamps its
        # real sync instant), so a later prose observation is genuinely fresher.
        _graph_query(
            sdk._get_proj().g,
            "MATCH (n:Object {id:$id}) SET n.lastSyncedAt = $ts",
            {"id": entity_id, "ts": _days_ago(2)},
        )

        # No drift yet (clean baseline).
        clean = client.get("/v1/sense-making/drift")
        assert clean.status_code == 200, clean.text
        assert all(it["entity_id"] != entity_id for it in clean.json()["items"])

        # A fresher prose signal contradicts the live synced Official State.
        _attach_prose_signal(
            sdk,
            entity_id,
            slug="gh-42-closed-prose",
            text="The issue was closed upstream after verification",
            observed_at=_days_ago(0.1),
        )
        r = client.get("/v1/sense-making/drift")
        assert r.status_code == 200, r.text
        item = next(it for it in r.json()["items"] if it["entity_id"] == entity_id)
        assert item["system_name"] == "GitHub"
        assert item["official_state"]["status"] == "open"
        assert item["official_state_preserved"] is True
        assert item["reality_confidence"] < 1.0
        assert item["contradicting_signals"][0]["classification"] == "contradicts"
        # Official state untouched in the graph.
        assert _raw_props(sdk, entity_id)["officialState"] == props["officialState"]

        # A backdated signal older than lastSyncedAt drives no drift (#16730).
        older_id = _create_entity(
            sdk,
            "Backdated Check",
            canonicalSystem="github",
            externalId="github:issue:acme/repo1#43",
            lastSyncedAt=_days_ago(1),
            officialState=encode_official_state({"status": "open"}),
        )
        _attach_prose_signal(
            sdk,
            older_id,
            slug="gh-43-old",
            text="They paused the renewal",
            observed_at=_days_ago(5),
        )
        r2 = client.get("/v1/sense-making/drift")
        assert all(it["entity_id"] != older_id for it in r2.json()["items"])
    finally:
        sdk.close()

    # Canonical binding updates on re-poll are journaled, so a rebuild
    # reproduces the refreshed official state (derived = replay(journal)).
    events_dir = tmp_path / "events"
    events_dir.mkdir()
    logged = TortoiseSDK(
        db_path=str(tmp_path / "unused.db"),
        namespace=_NAMESPACE,
        event_log_path=str(events_dir / "events.jsonl"),
    )
    try:
        transport_open = MockGitHubTransport(issues=[gh_issue(
            4242, state="open", title="Stable",
            updated_at="2026-07-19T12:00:00Z",
        )])
        indexer_open = GitHubIndexer(
            "fake-token", httpx_client=httpx.AsyncClient(transport=transport_open)
        )
        loop = asyncio.new_event_loop()
        try:
            loop.run_until_complete(indexer_open.index_repo(logged, "acme/repo1"))
        finally:
            loop.close()
        transport_closed = MockGitHubTransport(issues=[gh_issue(
            4242, state="closed", title="Stable",
            updated_at="2026-07-20T12:00:00Z",
            closed_at="2026-07-20T12:00:00Z",
        )])
        indexer_closed = GitHubIndexer(
            "fake-token", httpx_client=httpx.AsyncClient(transport=transport_closed)
        )
        loop = asyncio.new_event_loop()
        try:
            loop.run_until_complete(indexer_closed.index_repo(logged, "acme/repo1"))
        finally:
            loop.close()
        live_props = _raw_props(logged, "github-issue-acme/repo1-4242")
        assert json.loads(live_props["officialState"])["status"] == "closed"
        logged._get_proj().rebuild_all(str(events_dir), confirm_destructive=True)
        rebuilt = _raw_props(logged, "github-issue-acme/repo1-4242")
        assert rebuilt.get("canonicalSystem") == "github"
        assert json.loads(rebuilt["officialState"])["status"] == "closed"
    finally:
        logged.close()


# ── 3. Semantic prose contradictions + cost-bounded triage ───────────────────
def test_prose_vs_official_contradictions_and_normalization_no_false_alarm(live_env):
    client, seed_sdk = live_env
    register_canonical_system("CRM")
    sdk = seed_sdk()
    try:
        old_sync = _days_ago(30)
        official = {
            "status": "Negotiation",
            "stage": "Negotiation",
            "amount": "$50,000/yr",
            "renewalDate": "2026-09-30",
        }
        deal_id = _create_entity(
            sdk,
            "Acme Deal",
            canonicalSystem="CRM",
            externalId="DEAL-1",
            lastSyncedAt=old_sync,
            officialState=encode_official_state(official),
        )
        # Equivalent amount prose ($4,167/mo ≈ $50k/yr) must NOT false-alarm.
        equiv_id = _create_entity(
            sdk,
            "Equivalent Deal",
            canonicalSystem="CRM",
            externalId="DEAL-2",
            lastSyncedAt=old_sync,
            officialState=encode_official_state(official),
        )
        _attach_prose_signal(
            sdk,
            equiv_id,
            slug="deal-2-equiv",
            text="Agreed to $4,167/mo for the annual plan",
            observed_at=_days_ago(1),
        )
        # Churn/pause prose triggers ranked drift.
        _attach_prose_signal(
            sdk,
            deal_id,
            slug="deal-1-pause",
            text="Acme paused the deal until Q4",
            observed_at=_days_ago(0.5),
        )
        # Contradicting amount prose triggers drift too.
        amt_id = _create_entity(
            sdk,
            "Amount Deal",
            canonicalSystem="CRM",
            externalId="DEAL-3",
            lastSyncedAt=old_sync,
            officialState=encode_official_state(official),
        )
        _attach_prose_signal(
            sdk,
            amt_id,
            slug="deal-3-amount",
            text="They agreed to $40k annual",
            observed_at=_days_ago(0.5),
        )
        # Renewal-date congruence at partial granularity: "Q3 2026" must match
        # official 2026-09-30 with no false stage/date contradiction.
        date_ok_id = _create_entity(
            sdk,
            "Renewal Match Deal",
            canonicalSystem="CRM",
            externalId="DEAL-5",
            lastSyncedAt=old_sync,
            officialState=encode_official_state(
                {**official, "renewalDate": "2026-09-30"}
            ),
        )
        _attach_prose_signal(
            sdk,
            date_ok_id,
            slug="deal-5-renewal-ok",
            text="Renewal moved to Q3 2026",
            observed_at=_days_ago(0.5),
        )
        # "January 2027" after "moved to" is a date, not a stage contradiction.
        date_ok2_id = _create_entity(
            sdk,
            "Renewal Month Deal",
            canonicalSystem="CRM",
            externalId="DEAL-6",
            lastSyncedAt=old_sync,
            officialState=encode_official_state(
                {**official, "renewalDate": "2027-01-15"}
            ),
        )
        _attach_prose_signal(
            sdk,
            date_ok2_id,
            slug="deal-6-renewal-ok",
            text="Renewal moved to January 2027",
            observed_at=_days_ago(0.5),
        )

        # Renewal date contradiction.
        date_id = _create_entity(
            sdk,
            "Renewal Deal",
            canonicalSystem="CRM",
            externalId="DEAL-4",
            lastSyncedAt=old_sync,
            officialState=encode_official_state(official),
        )
        _attach_prose_signal(
            sdk,
            date_id,
            slug="deal-4-renewal",
            text="Renewal moved to 2027-01-15",
            observed_at=_days_ago(0.5),
        )

        r = client.get("/v1/sense-making/drift")
        assert r.status_code == 200, r.text
        body = r.json()
        by_id = {it["entity_id"]: it for it in body["items"]}
        assert deal_id in by_id
        assert by_id[deal_id]["contradicting_signals"][0]["reasons"] == [
            "prose_churn_or_pause"
        ]
        assert by_id[deal_id]["official_state"] == official
        assert amt_id in by_id
        assert "amount_contradiction" in by_id[amt_id]["contradicting_signals"][0]["reasons"]
        assert date_id in by_id
        assert "renewal_date_contradiction" in by_id[date_id]["contradicting_signals"][0]["reasons"]
        assert date_ok_id not in by_id, "partial-quarter renewal false-alarmed"
        assert date_ok2_id not in by_id, "month date parsed as a stage contradiction"
        assert equiv_id not in by_id, "normalized-equivalent amount false-alarmed"

        # Structured classifier verdicts for #17545 symmetric consumers.
        binding = {"system_name": "CRM", "system_key": "crm", "external_id": "DEAL-1"}
        equiv = classify_signal_against_official(
            {"content": "$4,167/mo"}, official, binding, deal_id
        )
        assert equiv["verdict"] == "confirms"
        assert "amount_normalized_equivalent" in equiv["reasons"]
        incomparable = classify_signal_against_official(
            {"content": "Worth €9.2k"}, official, binding, deal_id
        )
        assert incomparable["verdict"] == "neutral"
        assert "currency_not_comparable" in incomparable["reasons"]

        # Stage phrasing with trailing time words stays a confirming match,
        # qualified official stages and signed-as-won also confirm, and a
        # reopened note agrees with an official open status.
        won_official = {"status": "open", "stage": "Closed Won"}
        for phrase, target_official in (
            ("Deal stage is now Closed Won", won_official),
            ("Stage is now Negotiation for Acme",
             {"status": "open", "stage": "Negotiation"}),
            ("Deal moved to Closed Won last week", won_official),
            ("Stage is now Negotiation",
             {"status": "open", "stage": "Negotiation"}),
            ("The deal moved to the Negotiation stage",
             {"status": "open", "stage": "Negotiation"}),
            ("Deal stage is now Negotiation",
             {"status": "open", "stage": "In Negotiation"}),
            ("Stage is now Review",
             {"status": "open", "stage": "Under Review"}),
            ("Contract signed today",
             {"status": "open", "stage": "Signed"}),
        ):
            verdict = classify_signal_against_official(
                {"content": phrase}, target_official, binding, deal_id
            )
            assert verdict["verdict"] == "confirms", (phrase, verdict)
        reopened = classify_signal_against_official(
            {"content": "The issue was reopened after QA"},
            {"status": "open"}, binding, deal_id,
        )
        assert reopened["verdict"] == "confirms"
        churn_metric = classify_signal_against_official(
            {"content": "Investigate churn rate metric definition"},
            {"status": "open"}, binding, deal_id,
        )
        assert churn_metric["verdict"] == "neutral"
        # Mixed official status + negative stage: pause/churn prose agrees.
        for text_, official_ in (
            ("Deal is on hold", {"status": "active", "stage": "on hold"}),
            ("The customer churned",
             {"status": "open", "stage": "Closed Lost"}),
        ):
            mixed = classify_signal_against_official(
                {"content": text_}, official_, binding, deal_id,
            )
            assert mixed["verdict"] == "confirms", (text_, mixed)
        # Closed Won is positive: fresh churn/pause prose is genuine drift.
        won_closed = classify_signal_against_official(
            {"content": "The customer churned"},
            {"status": "closed", "stage": "Closed Won"}, binding, deal_id,
        )
        assert won_closed["verdict"] == "contradicts"
        # Generic status "open" is not a stage: unrelated closed-lost analysis
        # prose must not become a stage contradiction.
        generic_open = classify_signal_against_official(
            {"content": "Research closed lost reasons for Q3"},
            {"status": "open"}, binding, deal_id,
        )
        assert generic_open["verdict"] == "neutral"
        # Renewal date postponement that matches official date only confirms.
        postponed = classify_signal_against_official(
            {"content": "Renewal postponed to Q3 2026"},
            {"status": "Negotiation", "renewalDate": "2026-09-30"},
            binding, deal_id,
        )
        assert postponed["verdict"] == "confirms", postponed
        assert "prose_churn_or_pause" not in postponed["reasons"]
        # Negated status prose is not a closed-status contradiction.
        for neg_text, neg_official in (
            ("The issue is not closed", {"status": "open"}),
            ("The issue has not been marked as closed", {"status": "open"}),
            ("The issue was not yet marked as closed", {"status": "open"}),
            ("The issue hasn't yet been closed", {"status": "open"}),
            ("The issue wasn't yet marked as closed", {"status": "open"}),
            ("The issue has not, in fact, been closed", {"status": "open"}),
            ("The issue has not, to date, been closed", {"status": "open"}),
            ("The issue has not been reopened", {"status": "closed"}),
            ("The issue is not reopened", {"status": "closed"}),
        ):
            negated = classify_signal_against_official(
                {"content": neg_text}, neg_official, binding, deal_id,
            )
            assert negated["verdict"] == "neutral", (neg_text, negated)

        # A generic status ("open") is not a stage; stage prose must not
        # contradict the GitHub-shaped official state.
        github_shape = {
            "status": "open", "title": "x", "repo": "acme/repo1", "number": 1,
        }
        for phrase in ("Stage is now Negotiation", "The parser is now in review"):
            gh_verdict = classify_signal_against_official(
                {"content": phrase}, github_shape, binding, deal_id
            )
            assert gh_verdict["verdict"] == "neutral", (phrase, gh_verdict)

        # A cue never compares against the other date kind.
        renewal_only = classify_signal_against_official(
            {"content": "Renewal moved to 2027-06-30"},
            {"status": "Negotiation", "closeDate": "2027-01-15"},
            binding, deal_id,
        )
        assert renewal_only["verdict"] == "neutral"
        close_only = classify_signal_against_official(
            {"content": "Close date moved to 2027-01-15"},
            {"status": "Negotiation", "renewalDate": "2026-09-30"},
            binding, deal_id,
        )
        assert close_only["verdict"] == "neutral"

        # A date in a later clause is not attributed to an earlier cue.
        for phrase in (
            "Renewal date is unchanged; close date is 2027-01-15.",
            "Renewal date is unchanged but the deal will close on 2027-01-15.",
            "Renewal date is unchanged, closing on 2027-01-15.",
            "Renewal date is unchanged and the deal is expected to close on 2027-01-15.",
        ):
            clause = classify_signal_against_official(
                {"content": phrase},
                {"status": "Negotiation", "renewalDate": "2026-09-30",
                 "closeDate": "2027-01-15"},
                binding, deal_id,
            )
            assert clause["verdict"] != "contradicts", (phrase, clause)

        # Negated prose agrees with the official state and never contradicts it.
        official_with_close = {**official, "closeDate": "2027-01-15"}
        for phrase in (
            "The customer has not signed the contract yet",
            "We have not lost the deal yet",
            "Deal is not closed lost",
            "The customer will not churn",
            "The account is not paused",
            "This is not a churned customer",
            "Renewal is not 2027-01-15",
            "The customer is close to renewing in Q1 2026",
            "The deal is close to a Q1 2026 renewal",
            "The customer is close to signing in Q1 2026",
            "The deal is close to renewal in Q1 2026",
            "The deal is close to closing in Q1 2026",
            "We are close to closing in Q1 2026",
            "The deal is close to closing by Q2 2027",
            "Renewal date is unchanged, the invoice is due 2027-01-15.",
            "Renewal date is unchanged but the invoice is due 2027-01-15.",
            "Renewal date is unchanged however the invoice is due 2027-01-15.",
            "Renewal date is unchanged and the invoice is due 2027-01-15.",
            "Renewal date has not moved to 2027-01-15",
            "The renewal is not due on 2027-01-15",
            "Renewal date is not set to 2027-01-15",
            "We have not, to date, lost the deal",
            "The customer has not, in fact, signed the contract",
            "The account is not paused, nor is it closed lost",
            "We have not lost the deal, and nor has the account been paused",
        ):
            negated = classify_signal_against_official(
                {"content": phrase}, official_with_close, binding, deal_id
            )
            assert negated["verdict"] != "contradicts", (phrase, negated)

        # Negation in a prior clause must not mask a later real claim.
        for phrase in (
            "The customer has not signed the contract yet, but the account is paused.",
            "There is no renewal date and the deal is closed lost.",
            "We have not lost the deal, however the account is paused.",
            "The customer said no to the discount and the account is paused.",
            "We have not lost the deal, the account is paused.",
            "The customer has not signed the contract, the deal is paused.",
        ):
            asserted = classify_signal_against_official(
                {"content": phrase}, official, binding, deal_id
            )
            assert asserted["verdict"] == "contradicts", (phrase, asserted)

        # A corrected/asserted renewal date still contradicts a stale official.
        for phrase in (
            "Renewal is not 2026-09-30 but 2027-01-15",
            "Renewal date is not unchanged, it is 2027-01-15",
            "Renewal date has no change and is 2027-01-15",
        ):
            corrected = classify_signal_against_official(
                {"content": phrase}, official, binding, deal_id
            )
            assert corrected["verdict"] == "contradicts", (phrase, corrected)

        # ISO timestamps keep day granularity (not truncated to YYYY-MM).
        ts_wrong = classify_signal_against_official(
            {"content": "Renewal moved to 2027-01-20"},
            {"status": "Negotiation", "renewalDate": "2027-01-15T00:00:00Z"},
            binding, deal_id,
        )
        assert ts_wrong["verdict"] == "contradicts"
        ts_prose = classify_signal_against_official(
            {"content": "Renewal moved to 2027-01-20T00:00:00Z"},
            {"status": "Negotiation", "renewalDate": "2027-01-15T00:00:00Z"},
            binding, deal_id,
        )
        assert ts_prose["verdict"] == "contradicts"

        # Generic closed status agrees with closed won/lost prose.
        for phrase in ("Deal closed lost", "Deal closed won"):
            closed_verdict = classify_signal_against_official(
                {"content": phrase}, {"status": "closed"}, binding, deal_id
            )
            assert closed_verdict["verdict"] == "confirms", (phrase, closed_verdict)

        # A contradicting mention in the same prose is not masked by a matching one.
        downgrade = classify_signal_against_official(
            {"content": "Renewal dropped from $50,000/yr to $40,000/yr"},
            official, binding, deal_id,
        )
        assert downgrade["verdict"] == "contradicts"
        assert "amount_contradiction" in downgrade["reasons"]

        # A prose date matching closeDate does not confirm a wrong renewalDate,
        # and YYYY-MM official dates participate in the comparison.
        masked = classify_signal_against_official(
            {"content": "Renewal moved to 2027-01-15"},
            {
                "status": "Negotiation",
                "renewalDate": "2026-09-30",
                "closeDate": "2027-01-15",
            },
            binding, deal_id,
        )
        assert masked["verdict"] == "contradicts"
        yyyy_mm = classify_signal_against_official(
            {"content": "Renewal moved to 2028-01"},
            {"status": "Negotiation", "renewalDate": "2027-01"},
            binding, deal_id,
        )
        assert yyyy_mm["verdict"] == "contradicts"

        # Negated stage cues and negated money mentions are not claims.
        for phrase in ("We have not moved to Closed Lost", "Not moved to Closed Lost"):
            neg_stage = classify_signal_against_official(
                {"content": phrase},
                {"status": "Negotiation", "stage": "Negotiation"},
                binding, deal_id,
            )
            assert neg_stage["verdict"] != "contradicts", (phrase, neg_stage)
        neg_money = classify_signal_against_official(
            {"content": "We did not agree to $40k/yr"}, official, binding, deal_id
        )
        assert neg_money["verdict"] != "contradicts", neg_money
        for phrase in (
            "The price is not $40,000/yr, it is $50,000/yr",
            "Contract value is $50,000/yr, not $40,000/yr",
        ):
            money_ok = classify_signal_against_official(
                {"content": phrase}, official, binding, deal_id
            )
            assert money_ok["verdict"] == "confirms", (phrase, money_ok)

        # Date cues compare only their own field kind (renewal vs expiry vs close).
        renewal_only = classify_signal_against_official(
            {"content": "Renewal is 2026-12-01"},
            {"status": "Negotiation", "renewalDate": "2026-12-01",
             "contractEnd": "2027-06-30"},
            binding, deal_id,
        )
        assert renewal_only["verdict"] == "confirms", renewal_only
        expiry_only = classify_signal_against_official(
            {"content": "Contract expires 2026-09-30"},
            {"status": "Negotiation", "renewalDate": "2026-12-01",
             "expiresAt": "2026-09-30"},
            binding, deal_id,
        )
        assert expiry_only["verdict"] == "confirms", expiry_only

        # Real deal postponement in comma/and clauses still contradicts.
        for phrase in (
            "Renewal is 2026-09-30, the deal was postponed to Q4 2026",
            "The deal was postponed to Q4 2026 and renewal is 2026-09-30",
        ):
            comma_postponed = classify_signal_against_official(
                {"content": phrase}, official, binding, deal_id
            )
            assert comma_postponed["verdict"] == "contradicts", (
                phrase, comma_postponed
            )
    finally:
        sdk.close()


def test_semantic_triage_is_cost_bounded_and_cached(live_env):
    _client, seed_sdk = live_env
    register_canonical_system("CRM")
    sdk = seed_sdk()
    calls: list[dict] = []

    def _triage(payload):
        calls.append(dict(payload))
        return {
            "verdict": "contradicts",
            "reason": "semantic_triage_contradiction",
            "evidence": {"by": "stub"},
        }

    register_semantic_triage(_triage, max_calls=1)
    try:
        props = {
            "name": "Triage Target",
            "objectKind": "core:Project",
            "canonicalSystem": "CRM",
            "externalId": "TRIAGE-1",
            "lastSyncedAt": _days_ago(30),
            "officialState": encode_official_state({"status": "Negotiation"}),
        }
        entity_id = _create_entity(sdk, "Triage Target", **{
            k: v for k, v in props.items() if k != "name"
        })
        signals = []
        for i in range(6):
            signals.append({
                "id": f"SIG-{i}",
                "text": f"Signal {i}: maybe things changed for the deal",
                "credibility_tier": "T2",
                "observed_at": _days_ago(1),
                "props": {"content": f"Signal {i}: maybe things changed for the deal"},
            })
        record = evaluate_entity_drift(entity_id, props, signals)
        assert record is not None
        assert len(calls) == 1, "triage must be bounded per entity evaluation"
        assert record["semantic_triage_calls"] == 1
        assert record["has_drift"] is True
        assert any(
            "semantic_triage_contradiction" in s["reasons"]
            for s in record["contradicting_signals"]
        )
        # A repeat evaluation (e.g. another drift queue read) reuses the
        # cached per-(signal, official-state) verdicts and never re-bills the
        # same pair.
        again = evaluate_entity_drift(entity_id, props, signals)
        assert again is not None and again["has_drift"] is True
        assert len({c["signal_text"] for c in calls}) == len(calls), (
            "the same (signal, official-state) pair must not be re-billed"
        )
    finally:
        sdk.close()


# ── 4. Immutable field-ID schema drift + health cards + authority ─────────────
def test_schema_health_cards_partial_sync_and_per_property_authority(live_env):
    client, seed_sdk = live_env
    register_canonical_system("CRM")
    sdk = seed_sdk()
    try:
        entity_id = _create_entity(
            sdk,
            "Schema Sync Deal",
            objectKind="core:Project",
        )
        fields_v1 = [
            {
                "field_id": "fld_stage",
                "label": "Pipeline Stage",
                "value": "Negotiation",
                "value_type": "string",
                "canonical_property": "stage",
            },
            {
                "field_id": "fld_amount",
                "label": "Deal Value",
                "value": "$50k ARR",
                "value_type": "string",
                "canonical_property": "amount",
            },
            {
                "field_id": "fld_owner",
                "label": "Owner",
                "value": "alice",
                "value_type": "string",
                "canonical_property": "owner",
            },
            {
                "field_id": "fld_title",
                "label": "Job Title",
                "value": "Engineer",
                "value_type": "string",
            },
        ]
        r1 = canonical_schema.apply_canonical_sync(
            sdk,
            entity_id,
            fields_v1,
            system="CRM",
            external_id="SCHEMA-1",
            synced_at=_days_ago(2),
        )
        assert r1["new_health_cards"] == []
        props = _raw_props(sdk, entity_id)
        assert json.loads(props["officialState"])["stage"] == "Negotiation"
        authority = json.loads(props["propertyAuthority"])
        assert authority["stage"]["authority"] == "CRM"
        assert authority["stage"]["fieldId"] == "fld_stage"
        assert authority["amount"]["fieldId"] == "fld_amount"

        # Partial sync: rename fld_stage label (same immutable ID), drop
        # fld_amount, keep syncing fld_owner.
        fields_v2 = [
            {
                "field_id": "fld_stage",
                "label": "Sales Stage",  # renamed display label, same ID
                "value": "Proposal",
                "value_type": "string",
                "canonical_property": "stage",
            },
            {
                "field_id": "fld_owner",
                "label": "Owner",
                "value": "bob",
                "value_type": "string",
                "canonical_property": "owner",
            },
            {
                "field_id": "fld_title",
                "label": "Title",  # renamed without an explicit canonical_property
                "value": "Senior Engineer",
                "value_type": "string",
            },
        ]
        r2 = canonical_schema.apply_canonical_sync(
            sdk,
            entity_id,
            fields_v2,
            system="CRM",
            external_id="SCHEMA-1",
            synced_at=_days_ago(1),
        )
        kinds = {card["kind"] for card in r2["new_health_cards"]}
        assert {"field_renamed", "field_dropped"} <= kinds

        # Partial-sync survival: remaining fields synced; dropped field keeps
        # its last known value.
        props2 = _raw_props(sdk, entity_id)
        official2 = json.loads(props2["officialState"])
        assert official2["stage"] == "Proposal"
        assert official2["owner"] == "bob"
        assert official2["amount"] == "$50k ARR"
        # A label-only rename without an explicit canonical_property keeps the
        # original bound key — no duplicated stale state/authority entry.
        assert official2["Job Title"] == "Senior Engineer"
        assert "Title" not in official2
        schema2 = json.loads(props2["canonicalFieldSchema"])
        assert schema2["fld_stage"]["label"] == "Sales Stage"
        assert schema2["fld_stage"]["status"] == "active"
        assert schema2["fld_amount"]["status"] == "dropped"
        assert schema2["fld_stage"]["canonicalProperty"] == "stage"
        assert schema2["fld_title"]["canonicalProperty"] == "Job Title"
        authority2 = json.loads(props2["propertyAuthority"])
        assert authority2["Job Title"]["fieldId"] == "fld_title"
        assert "Title" not in authority2

        # A type change discards the violating value even when the connector
        # also supplies official_state; remaining fields still sync.
        typed = canonical_schema.reconcile_canonical_sync(
            {
                "canonicalFieldSchema": json.dumps({
                    "fld_amt": {
                        "label": "Amount",
                        "type": "string",
                        "canonicalProperty": "amount",
                        "status": "active",
                    },
                    "fld_note": {
                        "label": "Note",
                        "type": "string",
                        "canonicalProperty": "note",
                        "status": "active",
                    },
                }),
                "officialState": json.dumps({"amount": "old", "note": "n1"}),
            },
            [
                {
                    "field_id": "fld_amt",
                    "label": "Amount",
                    "value": 999,
                    "value_type": "number",
                    "canonical_property": "amount",
                },
                {
                    "field_id": "fld_note",
                    "label": "Note",
                    "value": "n2",
                    "value_type": "string",
                    "canonical_property": "note",
                },
            ],
            system="CRM",
            external_id="SCHEMA-2",
            synced_at=_days_ago(0.5),
            official_state={"amount": 999, "note": "n2"},
        )
        assert any(ev["kind"] == "field_type_changed" for ev in typed["events"])
        assert typed["official_state"]["amount"] == "old"
        assert typed["official_state"]["note"] == "n2"
        assert "amount" not in typed["synced_properties"]
        assert typed["synced_properties"]["note"] == "n2"

        # Even with NO prior officialState, the violating type-changed value
        # must not be seeded from the incoming official_state.
        typed_no_prev = canonical_schema.reconcile_canonical_sync(
            {
                "canonicalFieldSchema": json.dumps({
                    "fld_amt": {
                        "label": "Amount",
                        "type": "string",
                        "canonicalProperty": "amount",
                        "status": "active",
                    },
                }),
            },
            [{
                "field_id": "fld_amt",
                "label": "Amount",
                "value": 999,
                "value_type": "number",
                "canonical_property": "amount",
            }],
            system="CRM",
            external_id="SCHEMA-3",
            synced_at=_days_ago(0.4),
            official_state={"amount": 999},
        )
        assert "amount" not in typed_no_prev["official_state"]

        # A field whose prior type was unset gets its type recorded first, so a
        # later real type change is detected and discards the violating value.
        legacy = {
            "canonicalFieldSchema": json.dumps({
                "fld_amt": {
                    "label": "Amount",
                    "type": None,
                    "canonicalProperty": "amount",
                    "status": "active",
                },
            }),
            "officialState": json.dumps({"amount": "100"}),
        }
        backfill = canonical_schema.reconcile_canonical_sync(
            legacy,
            [{"field_id": "fld_amt", "label": "Amount", "value": "200",
              "value_type": "string", "canonical_property": "amount"}],
            system="CRM", external_id="SCHEMA-4", synced_at=_days_ago(0.3),
        )
        assert backfill["field_schema"]["fld_amt"]["type"] == "string"
        assert backfill["official_state"]["amount"] == "200"
        changed = canonical_schema.reconcile_canonical_sync(
            {
                "canonicalFieldSchema": backfill["field_schema_json"],
                "officialState": backfill["official_state_json"],
            },
            [{"field_id": "fld_amt", "label": "Amount", "value": 999,
              "value_type": "number", "canonical_property": "amount"}],
            system="CRM", external_id="SCHEMA-4", synced_at=_days_ago(0.2),
            official_state={"amount": 999},
        )
        assert any(ev["kind"] == "field_type_changed" for ev in changed["events"])
        assert changed["official_state"]["amount"] == "200"

        # Drift Health Cards surface on the drift read route.
        route = client.get("/v1/sense-making/drift")
        assert route.status_code == 200, route.text
        cards = route.json()["health_cards"]
        rendered = {card["kind"] for card in cards if card.get("entity_id") == entity_id}
        assert {"field_renamed", "field_dropped"} <= rendered
        bounded = client.get("/v1/sense-making/drift?limit=1")
        assert bounded.status_code == 200
        assert len(bounded.json()["health_cards"]) <= 1

        # Per-property authority conflicts are unresolved, not arrival-order decided.
        existing = {"stage": {"authority": "CRM-A", "fieldId": "fld_stage"}}
        incoming = {"stage": {"authority": "CRM-B", "fieldId": "fld_stage"}}
        merged = merge_property_authority(existing, incoming)
        assert merged["stage"]["authority"] == "CRM-A"
        assert merged["stage"]["unresolved"] is True
        assert len(merged["stage"]["candidates"]) == 2
        assert unresolved_authority_properties(merged) == ["stage"]
        # The merged map is JSON-encodable (no self-referential candidates).
        assert len(json.loads(json.dumps(merged))["stage"]["candidates"]) == 2

        # Repeated re-syncs do not duplicate the same candidate unboundedly.
        for _ in range(5):
            merged = merge_property_authority(merged, incoming)
        assert len(merged["stage"]["candidates"]) == 2

        same_owner = merge_property_authority(
            {"stage": {"authority": "CRM", "fieldId": "fld_a"}},
            {"stage": {"authority": "CRM", "fieldId": "fld_b"}},
        )
        assert unresolved_authority_properties(same_owner) == ["stage"]

        dup = canonical_schema.reconcile_canonical_sync(
            None,
            [
                {"field_id": "f1", "label": "Stage", "value": "A",
                 "canonical_property": "stage"},
                {"field_id": "f2", "label": "Stage", "value": "B",
                 "canonical_property": "stage"},
            ],
            system="CRM",
            external_id="DUP-1",
        )
        assert dup["unresolved_authority"] == ["stage"]
        assert "stage" not in dup["official_state"]
        assert "stage" not in dup["synced_properties"]

        # A prior scalar Official State ("Negotiation") survives partial sync.
        scalar = canonical_schema.reconcile_canonical_sync(
            {
                "canonicalSystem": "CRM",
                "externalId": "D1",
                "officialState": "Negotiation",
                "canonicalFieldSchema": json.dumps({
                    "fld_stage": {
                        "system": "CRM",
                        "fieldId": "fld_stage",
                        "label": "Stage",
                        "type": "string",
                        "canonicalProperty": "stage",
                        "status": "active",
                    },
                }),
            },
            [{"field_id": "fld_owner", "label": "Owner", "value": "bob",
              "value_type": "string", "canonical_property": "owner"}],
            system="CRM", external_id="D1", synced_at=_days_ago(0.1),
        )
        assert scalar["official_state"]["stage"] == "Negotiation"
        assert scalar["official_state"]["owner"] == "bob"
    finally:
        sdk.close()


# ── 5. Provider-agnostic analytic/CRM connector contract ─────────────────────
def test_canonical_binding_writes_survive_journal_replay(tmp_path, monkeypatch):
    from tortoise.log import EventLog

    monkeypatch.setattr(
        "tortoise.embeddings.compute_embedding", lambda *a, **k: None
    )
    events_dir = tmp_path / "events"
    events_dir.mkdir()
    journal_path = str(events_dir / "events.jsonl")
    sdk = TortoiseSDK(
        str(tmp_path / "journal.db"), event_log_path=journal_path
    )
    try:
        entity_id = sdk.create_entity(
            "object", "Journal Entity", objectKind="core:Project", status="live"
        )["node"]["id"]
        stamp_canonical_record(
            sdk,
            entity_id,
            canonical_system="CRM",
            external_id="J-1",
            official_state={"status": "open"},
            synced_at=_days_ago(1),
        )
        records = EventLog(journal_path).read_all()
        mutated = [
            r for r in records
            if r.get("type") == "EntityMutated" and r.get("id") == entity_id
        ]
        assert mutated
        before_sync = props_before = _raw_props(sdk, entity_id)["lastSyncedAt"]
        # A no-op re-sync preserves lastSyncedAt (so intervening prose signals
        # are not suppressed) and appends no journal record.
        stamp_canonical_record(
            sdk,
            entity_id,
            canonical_system="CRM",
            external_id="J-1",
            official_state={"status": "open"},
        )
        after_props = _raw_props(sdk, entity_id)
        assert after_props["lastSyncedAt"] == before_sync == props_before
        records2 = EventLog(journal_path).read_all()
        mutated2 = [
            r for r in records2
            if r.get("type") == "EntityMutated" and r.get("id") == entity_id
        ]
        assert len(mutated2) == len(mutated)
        sdk._get_proj().rebuild_all(str(events_dir), confirm_destructive=True)
        rows = sdk._get_proj().g.ro_query(
            "MATCH (o:Object {id:$id}) RETURN properties(o)",
            params={"id": entity_id},
        ).result_set
        props = dict(rows[0][0] or {})
        assert props["canonicalSystem"] == "CRM"
        assert props["externalId"] == "J-1"
        assert json.loads(props["officialState"])["status"] == "open"
    finally:
        sdk.close()


def test_canonical_sync_fields_preserves_camelcase_field_ids():
    fields = canonical_sync_fields(
        "CRM",
        None,
        [{"fieldId": "acct_status", "label": "Status", "value": "active"}],
    )
    assert fields[0]["field_id"] == "acct_status"
    fields_id = canonical_sync_fields(
        "CRM", None, [{"id": "fld_1", "label": "Stage", "value": "open"}]
    )
    assert fields_id[0]["field_id"] == "fld_1"
    fields_key = canonical_sync_fields(
        "CRM", None, [{"key": "k_1", "label": "Owner", "value": "alice"}]
    )
    assert fields_key[0]["field_id"] == "k_1"
    # An explicit camelCase valueType is preserved, not overwritten by inference.
    typed = canonical_sync_fields(
        "CRM", None,
        [{"fieldId": "fld_ts", "label": "Timestamp",
          "value": "2026-01-01T00:00:00Z", "valueType": "timestamp"}],
    )
    assert typed[0].get("value_type") is None
    assert typed[0]["valueType"] == "timestamp"
    reconciled = canonical_schema.reconcile_canonical_sync(
        None, typed, system="CRM", external_id="T-1",
    )
    assert reconciled["field_schema"]["fld_ts"]["type"] == "timestamp"


def test_analytic_connector_base_stamps_canonical_state(live_env, tmp_path):
    _client, seed_sdk = live_env
    register_canonical_system("BillingSystem")
    sdk = seed_sdk()
    try:
        entity_id = _create_entity(sdk, "Billing Account", objectKind="core:Project")
        fields = canonical_sync_fields(
            "BillingSystem",
            {"status": "active", "mrr": "$10k/mo"},
            fields=[
                {
                    "field_id": "acct_status",
                    "label": "Status",
                    "value": "active",
                    "canonical_property": "status",
                },
                {
                    "field_id": "acct_mrr",
                    "label": "MRR",
                    "value": "$10k/mo",
                    "canonical_property": "mrr",
                },
            ],
        )
        props = canonical_sync_props(
            canonical_system="BillingSystem",
            external_id="acct_123",
            official_state={"status": "active", "mrr": "$10k/mo"},
            fields=fields,
            synced_at=_days_ago(1),
        )
        assert props["canonicalSystem"] == "BillingSystem"
        assert props["externalId"] == "acct_123"
        assert json.loads(props["officialState"])["mrr"] == "$10k/mo"
        authority = json.loads(props["propertyAuthority"])
        assert authority["mrr"]["fieldId"] == "acct_mrr"

        reconciled = stamp_canonical_record(
            sdk,
            entity_id,
            canonical_system="BillingSystem",
            external_id="acct_123",
            official_state={"status": "active", "mrr": "$10k/mo"},
            fields=fields,
            synced_at=_days_ago(1),
        )
        assert reconciled["unresolved_authority"] == []
        stored = _raw_props(sdk, entity_id)
        assert stored["canonicalSystem"] == "BillingSystem"
        assert stored["externalId"] == "acct_123"
        # $120k/yr note is equivalent to the live $10k/mo Official State.
        _attach_prose_signal(
            sdk,
            entity_id,
            slug="billing-equiv",
            text="Customer said $120k/yr run rate",
            observed_at=_days_ago(0.2),
        )
        queue = list_drift_queue(sdk)
        assert all(item["entity_id"] != entity_id for item in queue["items"])
    finally:
        sdk.close()

    # The stamped canonical binding writes through the journaled door, so an
    # event-log rebuild reproduces it (derived = replay(journal)).
    events_dir = tmp_path / "events"
    events_dir.mkdir()
    logged = TortoiseSDK(
        db_path=str(tmp_path / "unused.db"),
        namespace=_NAMESPACE,
        event_log_path=str(events_dir / "events.jsonl"),
    )
    try:
        journaled_id = _create_entity(
            logged, "Journaled Billing Account", objectKind="core:Project"
        )
        stamp_canonical_record(
            logged,
            journaled_id,
            canonical_system="BillingSystem",
            external_id="acct_journal",
            official_state={"status": "active", "mrr": "$10k/mo"},
            fields=fields,
            synced_at=_days_ago(1),
        )
        assert _raw_props(logged, journaled_id)["canonicalSystem"] == "BillingSystem"
        logged._get_proj().rebuild_all(str(events_dir), confirm_destructive=True)
        rebuilt = _raw_props(logged, journaled_id)
        assert rebuilt.get("canonicalSystem") == "BillingSystem"
        assert json.loads(rebuilt["officialState"])["mrr"] == "$10k/mo"
    finally:
        logged.close()


# ── 6. Multi-provider schema isolation + prose churn precision ───────────────
def test_multi_provider_sync_keeps_schema_binding_and_authority_unresolved():
    fields_a = [
        {
            "field_id": "fld_stage",
            "label": "Stage",
            "value": "Negotiation",
            "value_type": "string",
            "canonical_property": "stage",
        },
        {
            "field_id": "fld_owner",
            "label": "Owner",
            "value": "alice",
            "value_type": "string",
            "canonical_property": "owner",
        },
    ]
    props = canonical_schema.build_canonical_props(
        None, fields_a, system="CRM-A", external_id="A1", synced_at=_days_ago(2),
    )
    fields_b = [
        {
            "field_id": "b_status",
            "label": "Status",
            "value": "active",
            "value_type": "string",
            "canonical_property": "status",
        },
        {
            "field_id": "b_stage",
            "label": "Stage",
            "value": "Proposal",
            "value_type": "string",
            "canonical_property": "stage",
        },
    ]
    out = canonical_schema.build_canonical_props(
        props, fields_b, system="CRM-B", external_id="B1", synced_at=_days_ago(1),
    )
    # A second provider never marks the first provider's fields dropped and
    # never flips the entity-level binding.
    schema = json.loads(out["canonicalFieldSchema"])
    assert schema["fld_stage"]["status"] == "active"
    assert schema["fld_owner"]["status"] == "active"
    assert schema["b_status"]["status"] == "active"
    assert out["canonicalSystem"] == "CRM-A"
    assert out["externalId"] == "A1"
    # A foreign provider's sync does not advance the bound system's freshness
    # clock (it would suppress fresh prose signals for the bound system).
    assert out["lastSyncedAt"] == props["lastSyncedAt"]
    cards = json.loads(out["driftHealthCards"])
    assert not any(c["kind"] == "field_dropped" for c in cards)
    # Different properties merge; the conflicting property keeps CRM-A's value
    # and is reported unresolved (arrival order never decides).
    official = json.loads(out["officialState"])
    assert official["status"] == "active"
    assert official["owner"] == "alice"
    assert official["stage"] == "Negotiation"
    authority = json.loads(out["propertyAuthority"])
    assert authority["stage"].get("unresolved") is True
    assert len(authority["stage"]["candidates"]) == 2
    # A legacy system-less schema entry attributed through property authority
    # to CRM-A is also not dropped by CRM-B's sync.
    legacy_prev = {
        "propertyAuthority": json.dumps({
            "stage": {"authority": "CRM-A", "system": "CRM-A", "fieldId": "s1"}
        }),
        "canonicalFieldSchema": json.dumps({
            "s1": {
                "label": "Stage", "type": "string",
                "canonicalProperty": "stage", "status": "active",
            }
        }),
        "officialState": json.dumps({"stage": "Negotiation"}),
    }
    legacy_out = canonical_schema.build_canonical_props(
        legacy_prev,
        [{"field_id": "b1", "label": "Stage", "value": "Proposal",
          "canonical_property": "stage"}],
        system="CRM-B", external_id="B1",
    )
    legacy_cards = json.loads(legacy_out["driftHealthCards"])
    assert not any(c["kind"] == "field_dropped" for c in legacy_cards)
    assert json.loads(legacy_out["canonicalFieldSchema"])["s1"]["status"] == "active"
    assert json.loads(legacy_out["officialState"])["stage"] == "Negotiation"
    # Provider identity is case-insensitive: a re-sync with "crm" is the SAME
    # provider (no duplicate schema entry or fabricated authority conflict).
    cased = canonical_schema.build_canonical_props(
        props,
        [{"field_id": "fld_stage", "label": "Stage", "value": "Proposal",
          "value_type": "string", "canonical_property": "stage"}],
        system="crm-a", external_id="A1", synced_at=_days_ago(0.5),
    )
    assert cased["canonicalSystem"] == "CRM-A"
    cased_schema = json.loads(cased["canonicalFieldSchema"])
    assert "crm-a:fld_stage" not in cased_schema
    cased_auth = json.loads(cased["propertyAuthority"])
    assert cased_auth["stage"].get("unresolved") is not True
    assert json.loads(cased["officialState"])["stage"] == "Proposal"
    # A later sync with a DIFFERENT immutable field ID for an already-bound
    # property is an unresolved authority conflict and preserves the prior
    # value instead of deciding it by arrival order.
    same_sync = canonical_schema.build_canonical_props(
        None,
        [{"field_id": "f1", "label": "Stage", "value": "Negotiation",
          "value_type": "string", "canonical_property": "stage"}],
        system="CRM", external_id="D1", synced_at=_days_ago(2),
    )
    conflict = canonical_schema.build_canonical_props(
        same_sync,
        [{"field_id": "f2", "label": "Other Stage", "value": "Proposal",
          "value_type": "string", "canonical_property": "stage"}],
        system="CRM", external_id="D1", synced_at=_days_ago(1),
    )
    assert json.loads(conflict["officialState"])["stage"] == "Negotiation"
    assert (
        json.loads(conflict["propertyAuthority"])["stage"].get("unresolved")
        is True
    )
    # The preserved owner + its own immutable field can still sync after the
    # conflict; the competing field still cannot overwrite the stored value.
    resync = canonical_schema.build_canonical_props(
        conflict,
        [{"field_id": "f1", "label": "Stage", "value": "Closed Won",
          "value_type": "string", "canonical_property": "stage"}],
        system="CRM", external_id="D1", synced_at=_days_ago(0.5),
    )
    assert json.loads(resync["officialState"])["stage"] == "Closed Won"
    assert (
        json.loads(resync["propertyAuthority"])["stage"].get("unresolved")
        is True
    )
    competitor = canonical_schema.build_canonical_props(
        resync,
        [{"field_id": "f2", "label": "Other Stage", "value": "Lost",
          "value_type": "string", "canonical_property": "stage"}],
        system="CRM", external_id="D1", synced_at=_days_ago(0.4),
    )
    assert json.loads(competitor["officialState"])["stage"] == "Closed Won"
    # A dropped field's last-known value survives an explicit official_state
    # snapshot that still carries the removed key.
    seed = canonical_schema.build_canonical_props(
        None,
        [
            {"field_id": "fld_amount", "label": "Amount",
             "value": "$50k ARR", "value_type": "string",
             "canonical_property": "amount"},
            {"field_id": "fld_stage", "label": "Stage", "value": "Negotiation",
             "value_type": "string", "canonical_property": "stage"},
        ],
        system="CRM", external_id="D1", synced_at=_days_ago(2),
    )
    dropped = canonical_schema.reconcile_canonical_sync(
        seed,
        [{"field_id": "fld_stage", "label": "Stage", "value": "Proposal",
          "value_type": "string", "canonical_property": "stage"}],
        system="CRM", external_id="D1", synced_at=_days_ago(1),
        official_state={"amount": None, "stage": "Proposal"},
    )
    assert dropped["field_schema"]["fld_amount"]["status"] == "dropped"
    assert dropped["official_state"]["amount"] == "$50k ARR"
    assert dropped["official_state"]["stage"] == "Proposal"
    # A foreign sync never stamps a freshness clock the bound system never had.
    no_clock_prev = {
        "canonicalSystem": "CRM-A",
        "externalId": "A1",
        "officialState": json.dumps({"stage": "Negotiation"}),
        "canonicalFieldSchema": json.dumps({
            "s1": {"system": "CRM-A", "fieldId": "s1", "label": "Stage",
                   "type": "string", "canonicalProperty": "stage",
                   "status": "active"},
        }),
        "propertyAuthority": json.dumps({
            "stage": {"authority": "CRM-A", "system": "CRM-A", "fieldId": "s1"},
        }),
    }
    no_clock_out = canonical_schema.build_canonical_props(
        no_clock_prev,
        [{"field_id": "b1", "label": "Status", "value": "active",
          "canonical_property": "status"}],
        system="CRM-B", external_id="B1", synced_at="2026-02-01T00:00:00Z",
    )
    assert no_clock_out["canonicalSystem"] == "CRM-A"
    assert not no_clock_out["lastSyncedAt"]
    # A scalar Official State is accepted by the connector/schema writers.
    scalar_fields = canonical_sync_fields("CRM", "Negotiation")
    assert scalar_fields and scalar_fields[0]["canonical_property"] == "status"
    scalar_props = canonical_schema.build_canonical_props(
        None, [], system="CRM", external_id="D1", official_state="Negotiation",
    )
    assert json.loads(scalar_props["officialState"])["status"] == "Negotiation"

    # Provider identity is case-insensitive: the same provider syncing with a
    # different casing is not treated as a foreign authority conflict.
    case_out = canonical_schema.build_canonical_props(
        props,
        [{
            "field_id": "fld_stage",
            "label": "Deal Stage",
            "value": "Proposal",
            "value_type": "string",
            "canonical_property": "stage",
        }],
        system="crm-a",
        external_id="A1",
        synced_at=_days_ago(0.5),
    )
    case_schema = json.loads(case_out["canonicalFieldSchema"])
    assert "fld_stage" in case_schema
    assert "crm-a:fld_stage" not in case_schema
    assert case_schema["fld_stage"]["label"] == "Deal Stage"
    assert json.loads(case_out["officialState"])["stage"] == "Proposal"
    case_authority = json.loads(case_out["propertyAuthority"])
    assert case_authority["stage"].get("unresolved") is not True


def test_churn_pause_prose_requires_deal_like_official_state():
    gh_binding = {
        "system_key": "github",
        "system_name": "GitHub",
        "external_id": "acme/repo#42",
    }
    gh_official = {
        "status": "open",
        "title": "Bug",
        "repo": "acme/repo",
        "number": 42,
    }
    for text in (
        "Bug: deferred jobs not retried in Q1",
        "The plan was postponed after review",
        "Cache churned under load and retried",
        "Add test for expired certificate; it will not renew automatically",
        "Fix: subscription cancelled event not emitted",
        "Bug: closed-loop controller oscillates on startup",
        "The bug in the closed source dependency",
        "Fix: button item was closed twice",
        "The record was closed after merge",
        "The PR was closed as duplicate",
        "The account is closed for maintenance",
        "The ticket is closed for comments",
        "The item was closed twice",
    ):
        verdict = classify_signal_against_official(
            {"content": text},
            gh_official,
            gh_binding,
            "github-issue-acme-repo-42",
        )
        assert verdict["verdict"] == "neutral", (text, verdict)

    # Negated / unrelated reopened prose does not contradict a closed issue.
    for text in (
        "The issue was not reopened",
        "The issue hasn't been reopened after the fix",
        "Connection leak reopened in production",
        "Retro: we reopened the discussion about caching",
        "The connection was reopened in production",
        "The socket was reopened after the timeout",
        "The file was reopened for editing",
        "The connection pool has been reopened",
    ):
        neg = classify_signal_against_official(
            {"content": text}, {"status": "closed"}, gh_binding,
            "github-issue-acme-repo-42",
        )
        assert neg["verdict"] == "neutral", (text, neg)
    # An earlier-clause negation must not suppress a later genuine claim.
    for text in (
        "We have not seen any issues and the ticket was closed",
        "We haven't seen any regressions since the refactor and the issue was closed yesterday",
        "Not only was it fixed but the issue was closed",
    ):
        claim = classify_signal_against_official(
            {"content": text}, gh_official, gh_binding,
            "github-issue-acme-repo-42",
        )
        assert claim["verdict"] == "contradicts", (text, claim)
    reopened_claim = classify_signal_against_official(
        {"content": "We have not seen issues and the issue was reopened"},
        {"status": "closed"}, gh_binding, "github-issue-acme-repo-42",
    )
    assert reopened_claim["verdict"] == "contradicts", reopened_claim
    # Parenthetical adverbials do not break the negation scope.
    for text in (
        "The issue was not, in fact, marked as closed",
        "The issue was not, however, marked as closed",
        "The issue is not, in fact, marked as closed",
    ):
        parenthetical = classify_signal_against_official(
            {"content": text}, gh_official, gh_binding,
            "github-issue-acme-repo-42",
        )
        assert parenthetical["verdict"] == "neutral", (text, parenthetical)
    # Common trailing phrases still count as a closed-status claim.
    for text in (
        "The issue was closed last week",
        "The issue was closed on Friday",
        "The issue was closed because it was fixed",
        "The issue was closed in v2.0",
    ):
        closed_claim = classify_signal_against_official(
            {"content": text}, gh_official, gh_binding,
            "github-issue-acme-repo-42",
        )
        assert closed_claim["verdict"] == "contradicts", (text, closed_claim)

    deal_official = {
        "status": "Negotiation",
        "stage": "Negotiation",
        "amount": "$50k/yr",
        "renewalDate": "2026-09-30",
    }
    deal_binding = {"system_key": "crm", "system_name": "CRM", "external_id": "DEAL-1"}
    # Routine meeting/context prose AND ordinary engineering prose are not a
    # deal pause/churn even when the official state is deal-like.
    for text in (
        "Customer cancelled the meeting",
        "The customer postponed the kickoff",
        "Deal review deferred to next week",
        "Proposal stalled in legal",
        "Fix: subscription cancelled event not emitted",
        "Cache churned under load and retried",
        "Add test for expired certificate; it will not renew automatically",
        "We paused the subscription migration script",
        "Deferred the contract test suite to Friday",
        "Paused the order book sync job",
        "The release was put on hold",
        "Customer churn dashboard needs a new chart",
        "Discuss churn trends with the account team",
    ):
        routine = classify_signal_against_official(
            {"content": text}, deal_official, deal_binding, "deal-1",
        )
        assert routine["verdict"] == "neutral", (text, routine)
    for text in (
        "Acme paused the deal until Q4",
        "Deal is on hold",
        "The customer said no to the discount and the account is paused",
    ):
        verdict = classify_signal_against_official(
            {"content": text},
            deal_official,
            deal_binding,
            "deal-1",
        )
        assert verdict["verdict"] == "contradicts", (text, verdict)
        assert "prose_churn_or_pause" in verdict["reasons"]
    # "No evidence/sign/indication that ..." negates a churn/pause claim.
    for text in (
        "There is no indication whatsoever that the customer churned",
        "We see no sign that the customer has churned",
        "No evidence that the account was paused",
        "There is no indication the deal is dead",
        "No signs that the customer churned",
        "There are no indications the deal is on hold",
        "We see no signs the account is paused",
    ):
        negated = classify_signal_against_official(
            {"content": text}, deal_official, deal_binding, "deal-1",
        )
        assert negated["verdict"] == "neutral", (text, negated)
    # Generic verbs followed by a stage-like word are not stage claims.
    for text in (
        "We moved to review the contract terms with legal",
        "They advanced to review the proposal with procurement",
        "We moved to closed the loop with the customer",
        "Deal lost momentum after the pricing call",
        "The deal lost steam in Q2",
        "Analysis of closed-won vs closed-lost reasons",
        "The contract signed copy is in the shared drive",
    ):
        generic_cue = classify_signal_against_official(
            {"content": text}, deal_official, deal_binding, "deal-1",
        )
        assert generic_cue["verdict"] == "neutral", (text, generic_cue)
    # Month-name day dates participate in prose and official date comparison.
    assert normalize_period_hint("September 30, 2026") == "2026-09-30"
    for text in (
        "The renewal is now September 30, 2027",
        "Renewal moved to March 31, 2027",
        "Renewal date is now Jan 15, 2027",
    ):
        month_date = classify_signal_against_official(
            {"content": text}, deal_official, deal_binding, "deal-1",
        )
        assert month_date["verdict"] == "contradicts", (text, month_date)
        assert "renewal_date_contradiction" in month_date["reasons"]
    month_official = classify_signal_against_official(
        {"content": "Renewal moved to 2027-01-15"},
        {"status": "Negotiation", "renewalDate": "September 30, 2026"},
        deal_binding, "deal-1",
    )
    assert month_official["verdict"] == "contradicts", month_official
    # A non-finite numeric official amount is incomparable, never a crash.
    nan_official = {
        "status": "Negotiation",
        "stage": "Negotiation",
        "amount": float("nan"),
    }
    nan_verdict = classify_signal_against_official(
        {"content": "They agreed to $40k/yr"}, nan_official, deal_binding, "deal-1",
    )
    assert nan_verdict["verdict"] != "contradicts", nan_verdict
    rec = evaluate_entity_drift(
        "NAN-1",
        {
            "name": "NaN Deal",
            "canonicalSystem": "CRM",
            "externalId": "NAN-1",
            "lastSyncedAt": "2026-01-01T00:00:00Z",
            "officialState": encode_official_state(nan_official),
        },
        [{
            "id": "S-nan",
            "credibility_tier": "T2",
            "observed_at": "2026-02-01T00:00:00Z",
            "props": {"content": "They agreed to $40k"},
        }],
    )
    assert rec is not None
    # Renewal-date postponement is clause-scoped: a compatible renewal date
    # confirms, while a real deal postponement in another clause still drifts.
    postponed = classify_signal_against_official(
        {"content": "Renewal postponed to Q3"},
        deal_official, deal_binding, "deal-1",
    )
    assert postponed["verdict"] != "contradicts", postponed
    assert "prose_churn_or_pause" not in postponed["reasons"]
    cross_clause = classify_signal_against_official(
        {"content": "Renewal is 2026-09-30; the deal was postponed to Q4 2026"},
        deal_official, deal_binding, "deal-1",
    )
    assert cross_clause["verdict"] == "contradicts", cross_clause
    # A malformed as_of date cannot be dated to an FX rate → incomparable.
    register_fx_rate("EUR", "USD", 1.1, as_of="2026-06-01")
    fx = compare_money(
        parse_money("€50k/yr"),
        parse_money("$55k/yr"),
        as_of="June 2026",
    )
    assert fx.status == "incomparable"
    with pytest.raises(ValueError):
        register_fx_rate("EUR", "USD", float("nan"), as_of="2026-06-01")
    # Dates merely mentioned near a cue word are not date claims.
    dated_official = {
        "status": "Negotiation",
        "stage": "Negotiation",
        "amount": "$50,000/yr",
        "closeDate": "2026-09-30",
        "renewalDate": "2027-03-31",
    }
    for text in (
        "Renewal call scheduled for 2026-10-05",
        "The team will close the loop with legal on 2026-10-05",
        "We are close to finishing the security review by 2026-10-05",
        "Discussed renewal pricing on 2026-10-05",
    ):
        v = classify_signal_against_official(
            {"content": text}, dated_official, deal_binding, "deal-1",
        )
        assert v["verdict"] != "contradicts", (text, v)
