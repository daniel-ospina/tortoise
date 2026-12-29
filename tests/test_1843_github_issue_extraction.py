"""#1843 Slice 2a — adapted Extractor v4 issue impact analysis + settings/metering."""
from __future__ import annotations

import json
import os
import time
import uuid
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

os.environ.setdefault("TORTOISE_SECRET_PEPPER", "test-static-pepper")
os.environ.setdefault("TORTOISE_ENCRYPTION_KEY",
                      "I2n-E3K857hF9ENLgrOZ8YBPkEB4tu4jyrb1aJMUtnI=")
os.environ.setdefault("GITHUB_CLIENT_ID", "test-client-id")
os.environ.setdefault("GITHUB_CLIENT_SECRET", "test-client-secret")

import httpx
import pytest

from tests._github_mock import MockGitHubTransport, gh_issue
from tests._http_fixtures import patched_tortoise_sdk
from tests._verdict import verdict_client
from tortoise import sdk as sdk_mod
from tortoise.indexer import github_impact as gi
from tortoise.indexer.github_indexer import GitHubIndexer
from tortoise.sdk import TortoiseSDK

ORG = "org-impact-1843"

LONG_BODY = (
    "The parser crashes when the input contains an unclosed quote character "
    "and more than fifty tokens in a row. "
    "Billing Strategy is owned by Platform Team. "
    "The billing strategy adopts annual seat pricing. "
    "enterprise customers require SSO in annual seat pricing."
)

DOC_PAYLOAD = {
    "entities": [
        {"name": "Billing Strategy", "kind": "core:strategy",
         "lifecycle": "created", "note": "annual seat pricing"},
        {"name": "Platform Team", "kind": "core:team",
         "lifecycle": "created", "note": "owns Billing Strategy"},
    ],
    "events": [{
        "content": "the billing strategy adopts annual seat pricing",
        "eventKind": "core:decision",
        "about_entities": ["Billing Strategy"],
    }],
    "points": [
        {
            "content": "Billing Strategy is owned by Platform Team",
            "pointKind": "statement",
            "about_entities": ["Billing Strategy"],
            "quote": "Billing Strategy is owned by Platform Team.",
            "slots": {
                "subject": [{"name": "Platform Team", "kind": "core:team",
                             "confidence": 0.95}],
                "object": [{"name": "Billing Strategy",
                            "kind": "core:strategy", "confidence": 0.95}],
            },
        },
        {
            "content": "enterprise customers require SSO in annual seat pricing",
            "pointKind": "statement",
            "about_entities": ["Billing Strategy"],
            "quote": "enterprise customers require SSO in annual seat pricing",
        },
    ],
    "relations": [{"src": "Billing Strategy", "predicate": "ownedBy",
                   "dst": "Platform Team"}],
    "operators": [{
        "src": "enterprise customers require SSO in annual seat pricing",
        "dst": "the billing strategy adopts annual seat pricing",
        "op_type": "IMPL",
    }],
    "chain_notes": [],
    "link_before_create": [],
}


@pytest.fixture(autouse=True)
def _no_embeddings(monkeypatch):
    monkeypatch.setattr("tortoise.embeddings.compute_embedding",
                        lambda *a, **k: None)


def _install_doc_model(monkeypatch, payload=None, *, burn=False):
    """Deterministic document-mode mock with measured token accounting."""
    orig = sdk_mod._V2SessionMock
    state = {"calls": 0, "burn": burn}

    class _DocModel(orig):
        def __init__(self):
            self.last_prompt_tokens = 1
            self.last_completion_tokens = 1
            self.last_cost_usd = 0.0
            self.provider = "mock"
            self.route = "mock"
            self.failover_used = False

        def complete(self, *, system, user, max_tokens=None):
            state["calls"] += 1
            if payload is not None and "GRAPH MAPPER" in system:
                text = json.dumps(payload)
            else:
                text = super().complete(
                    system=system, user=user, max_tokens=max_tokens)
            if state["burn"]:
                self.last_prompt_tokens = 100_000
                self.last_completion_tokens = 100_000
            else:
                self.last_prompt_tokens = max(1, len(system) + len(user))
                self.last_completion_tokens = max(1, len(text) // 4)
            self.last_cost_usd = 0.0
            return text

    monkeypatch.setattr(sdk_mod, "_V2SessionMock", _DocModel)
    return state


@pytest.fixture
def impact_sdk(tmp_path, monkeypatch):
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    monkeypatch.setenv("TORTOISE_VET", "0")
    monkeypatch.setenv("TORTOISE_VALUE_GATE", "0")
    monkeypatch.delenv("TORTOISE_GITHUB_DOCS_TOKEN_LIMITS", raising=False)
    with patched_tortoise_sdk(str(tmp_path / "impact.db")):
        reg = TortoiseSDK(str(tmp_path / "impact.db"), namespace="registry")
        try:
            reg._get_registry().query(
                "CREATE (t:Team {id:$id, name:$id, tier:'free', max_users:1, "
                "max_graphs:1, max_api_keys:2, max_points:10000})",
                params={"id": ORG})
        finally:
            reg.close()
        sdk = TortoiseSDK(str(tmp_path / "impact.db"))
        try:
            yield sdk, ORG
        finally:
            sdk.close()


def _issue(number=1, *, state="open", title="Crash in parser",
           body=LONG_BODY, updated_at=None, closed_at=None,
           author="user1", repo="acme/repo1"):
    d = gh_issue(number, state=state, title=title, body=body,
                 updated_at=updated_at or datetime.now(UTC).isoformat(),
                 closed_at=closed_at)
    d["user"] = {"login": author}
    d["html_url"] = f"https://github.com/{repo}/issues/{number}"
    return d


# ── 1. Document-mode full business map + idempotency ──────────────────────

def test_extract_issue_document_mode_full_map_and_idempotent(
        impact_sdk, monkeypatch):
    sdk, org_id = impact_sdk
    monkeypatch.setenv(
        "TORTOISE_GITHUB_DOCS_TOKEN_LIMITS",
        json.dumps({org_id: 5_000_000}))
    _install_doc_model(monkeypatch, DOC_PAYLOAD)

    calls = []
    orig_extract = TortoiseSDK._extract_session_v2

    def _spy(self, conversation, session_id, now, *args, **kwargs):
        calls.append({
            "conversation": conversation, "session_id": session_id,
            "extract_mode": kwargs.get("extract_mode"),
            "source_url": kwargs.get("source_url"),
            "token_budget": kwargs.get("token_budget"),
            "on_usage": kwargs.get("on_usage"),
        })
        return orig_extract(self, conversation, session_id, now,
                            *args, **kwargs)

    monkeypatch.setattr(TortoiseSDK, "_extract_session_v2", _spy)

    issue = _issue(1)
    # A user-authored claim that extraction must never disturb.
    user_point = sdk._create_point(
        "statement", "user-authored claim about the billing strategy",
        is_episodic=False)
    user_points_before = sdk._get_proj().g.ro_query(
        "MATCH (p:Point) WHERE p.id = $id RETURN p.content, p.status",
        params={"id": user_point["id"]}).result_set

    res = gi.extract_issue_batch(
        sdk, [issue], repo="acme/repo1", org_id=org_id, limits={})
    assert res["issues_analyzed"] == 1, res
    assert res["issues_skipped_unchanged"] == 0, res
    assert res["issues_pending_budget"] == 0, res
    assert res["analysis_tokens_used"] > 0, res
    assert calls, "the Extractor v4 document pipeline must be invoked"
    assert calls[0]["extract_mode"] == "document", calls[0]
    assert calls[0]["source_url"] == issue["html_url"], calls[0]
    assert calls[0]["conversation"][0]["source_id"] == issue["html_url"], calls[0]
    # The operator grant cannot replenish a one-off starter budget.
    assert calls[0]["token_budget"] == 500_000, calls[0]
    assert callable(calls[0]["on_usage"])

    proj = sdk._get_proj()
    # Subjects + Objects + Events + Points + relationship/operator all mapped.
    subj = proj.g.ro_query(
        "MATCH (s:Subject) RETURN s.name").result_set
    assert any(r[0] == "Platform Team" for r in subj), subj
    objs = proj.g.ro_query("MATCH (o:Object) RETURN o.name").result_set
    assert any(r[0] == "Billing Strategy" for r in objs), objs
    evs = proj.g.ro_query(
        "MATCH (e:Event) RETURN e.content").result_set
    assert any("billing strategy adopts" in str(r[0]) for r in evs), evs
    pts = proj.g.ro_query(
        "MATCH (p:Point)-[:extractedFrom]->(s:Source {url:$u}) "
        "RETURN p.content, p.is_operator",
        params={"u": issue["html_url"]}).result_set
    assert any("Billing Strategy is owned by Platform Team" in str(r[0])
               for r in pts), pts
    ops = proj.g.ro_query(
        "MATCH (p:Point) WHERE p.is_operator = true RETURN p.op_type").result_set
    assert ops, "IMPL/relationship operator must be written"
    rels = proj.g.ro_query(
        "MATCH (:Object {name:'Billing Strategy'})-[r]->"
        "(:Subject {name:'Platform Team'}) RETURN type(r)").result_set
    assert rels, "S5 entity relation edge must be written"

    # #3998: raw issue body bytes are not stored on Source/Object/Event.
    for label in ("Source", "Object", "Event"):
        rows = proj.g.ro_query(
            f"MATCH (n:{label}) RETURN properties(n)").result_set
        for (props,) in rows:
            assert LONG_BODY not in json.dumps(props, default=str), (label, props)

    # Extracted hash recorded idempotently on the issue Source.
    source = sdk.get_entity(issue["html_url"], cache_only=True)
    assert source.get("issueAnalysisHash") == gi.issue_content_hash(
        issue, "acme/repo1")

    # Shared Ingest token metering recorded the measured spend.
    from tortoise.metering import get_capture_usage
    usage = get_capture_usage(org_id)
    assert usage["measured"] is True and usage["capture_tokens_total"] > 0

    # Re-poll unchanged: 0 LLM calls, 0 spend, skipped_unchanged=1.
    calls_before = len(calls)
    usage_before = usage["capture_tokens_total"]
    res2 = gi.extract_issue_batch(
        sdk, [issue], repo="acme/repo1", org_id=org_id, limits={})
    assert res2["issues_analyzed"] == 0, res2
    assert res2["issues_skipped_unchanged"] == 1, res2
    assert res2["analysis_tokens_used"] == 0, res2
    assert len(calls) == calls_before
    assert get_capture_usage(org_id)["capture_tokens_total"] == usage_before

    # Completion/edit re-extracts; entities do not duplicate.
    entity_count_before = proj.g.ro_query(
        "MATCH (n) WHERE n:Object OR n:Subject RETURN count(n)"
    ).result_set[0][0]
    edited = _issue(1, state="closed", closed_at=datetime.now(UTC).isoformat())
    res3 = gi.extract_issue_batch(
        sdk, [edited], repo="acme/repo1", org_id=org_id, limits={})
    assert res3["issues_analyzed"] == 1, res3
    assert res3["issues_skipped_unchanged"] == 0, res3
    entity_count_after = proj.g.ro_query(
        "MATCH (n) WHERE n:Object OR n:Subject RETURN count(n)"
    ).result_set[0][0]
    assert entity_count_after == entity_count_before, (
        "re-extraction must resolve existing entities, not duplicate them")
    assert proj.g.ro_query(
        "MATCH (p:Point) WHERE p.id = $id RETURN p.content, p.status",
        params={"id": user_point["id"]}).result_set == user_points_before, (
        "user-authored claims must not be touched")


# ── 2. Window modes, enabled toggle, pre-filter & estimator ───────────────

def test_settings_window_enabled_and_estimator(impact_sdk, monkeypatch):
    sdk, org_id = impact_sdk
    monkeypatch.setenv(
        "TORTOISE_GITHUB_DOCS_TOKEN_LIMITS",
        json.dumps({org_id: 2_000_000}))
    _install_doc_model(monkeypatch, DOC_PAYLOAD)
    now = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)
    old_ts = (now - timedelta(days=200)).isoformat()
    recent_ts = (now - timedelta(days=10)).isoformat()

    open_old = _issue(1, updated_at=old_ts)
    closed_old = _issue(2, state="closed", updated_at=old_ts,
                        closed_at=old_ts)
    closed_recent = _issue(3, state="closed", updated_at=recent_ts,
                           closed_at=recent_ts)
    pr = dict(_issue(4, updated_at=recent_ts))
    pr["pull_request"] = {"url": "https://api.github.com/repos/acme/repo1/pulls/4"}
    bot = _issue(5, author="dependabot[bot]", updated_at=recent_ts)
    renovate = _issue(6, author="renovate", updated_at=recent_ts)
    trivial = _issue(7, body="Fix bug.", updated_at=recent_ts)
    boilerplate = _issue(
        8, body="<!-- template -->\n### Steps to reproduce\n\nN/A\n",
        updated_at=recent_ts)

    assert gi.is_issue_eligible(open_old, "acme/repo1", now=now) is True
    assert gi.is_issue_eligible(closed_old, "acme/repo1", now=now) is False
    assert gi.is_issue_eligible(closed_recent, "acme/repo1", now=now) is True
    assert gi.is_issue_eligible(
        closed_old, "acme/repo1", now=now, window_mode="lifetime") is True
    assert gi.is_issue_eligible(pr, "acme/repo1", now=now) is False
    assert gi.is_issue_eligible(bot, "acme/repo1", now=now) is False
    assert gi.is_issue_eligible(renovate, "acme/repo1", now=now) is False
    assert gi.is_issue_eligible(trivial, "acme/repo1", now=now) is False
    assert gi.is_issue_eligible(boilerplate, "acme/repo1", now=now) is False

    # Custom N-day window: closed 30d old passes 60d, fails 20d.
    closed_30d = _issue(9, state="closed",
                        updated_at=(now - timedelta(days=30)).isoformat(),
                        closed_at=(now - timedelta(days=30)).isoformat())
    assert gi.is_issue_eligible(
        closed_30d, "acme/repo1", now=now, window_days=60) is True
    assert gi.is_issue_eligible(
        closed_30d, "acme/repo1", now=now, window_days=20) is False

    issues = [open_old, closed_old, closed_recent, pr, bot, renovate,
              trivial, boilerplate]
    est = gi.estimate_issue_analysis_tokens(
        issues, repo="acme/repo1", sdk=sdk, org_id=org_id, limits={}, now=now)
    assert set(est) == {
        "eligible_issues", "skipped_window", "skipped_filter",
        "skipped_unchanged", "estimated_ingest_tokens",
        "remaining_ingest_tokens"}
    assert est["eligible_issues"] == 2, est  # open_old + closed_recent
    assert est["skipped_window"] == 1, est     # closed_old
    assert est["skipped_filter"] == 5, est     # pr, bots, trivial, boilerplate
    assert est["estimated_ingest_tokens"] > 0
    assert est["remaining_ingest_tokens"] == 2_000_000
    # #14277 fitted document-mode token math (T=100 -> 45,503+2.159*100 +
    # 22,802+0.180*100 = 68,538.9 -> 68,539).
    assert gi.estimate_document_ingest_tokens("x" * 400) == 68_539

    # Lifetime window includes the old closed issue.
    est_life = gi.estimate_issue_analysis_tokens(
        issues, repo="acme/repo1", sdk=sdk, org_id=org_id, limits={},
        now=now, window_mode="lifetime")
    assert est_life["eligible_issues"] == 3, est_life
    assert est_life["skipped_window"] == 0, est_life

    # enabled=False leaves deterministic work untouched and spends 0 tokens.
    res = gi.extract_issue_batch(
        sdk, [open_old, closed_recent], repo="acme/repo1", org_id=org_id,
        limits={}, now=now, enabled=False)
    assert res["issues_analyzed"] == 0, res
    assert res["issues_pending_budget"] == 2, res
    assert res["analysis_tokens_used"] == 0, res

    # Extraction records the hash; estimator counts unchanged afterwards.
    res2 = gi.extract_issue_batch(
        sdk, [open_old], repo="acme/repo1", org_id=org_id,
        limits={}, now=now)
    assert res2["issues_analyzed"] == 1, res2
    est_after = gi.estimate_issue_analysis_tokens(
        [open_old], repo="acme/repo1", sdk=sdk, org_id=org_id,
        limits={}, now=now)
    assert est_after["eligible_issues"] == 0, est_after
    assert est_after["skipped_unchanged"] == 1, est_after
    assert est_after["estimated_ingest_tokens"] == 0, est_after


def test_pricing_included_ingest_tokens_maps_to_extraction_allowance(tmp_path, monkeypatch):
    from tortoise import document_budget
    from tortoise.allowance_gate import MeterReading
    from tortoise.document_budget import remaining_document_tokens
    from tortoise.quota import resolve_org_limits

    monkeypatch.delenv("TORTOISE_ARM_PAID_EXTRACTION_CAP", raising=False)
    with patched_tortoise_sdk(str(tmp_path / "pricing.db")):
        reg = TortoiseSDK(db_path=str(tmp_path / "pricing.db"),
                          namespace="registry")
        try:
            for tid, tier in (("org-impact-solo", "solo"),
                              ("org-impact-free", "free")):
                reg._get_registry().query(
                    "CREATE (t:Team {id:$id, name:$id, tier:$tier})",
                    params={"id": tid, "tier": tier})
        finally:
            reg.close()
        solo_limits = resolve_org_limits("org-impact-solo")
        free_limits = resolve_org_limits("org-impact-free")
        assert "max_extraction_tokens" not in solo_limits
        assert remaining_document_tokens(
            "org-impact-solo", solo_limits) == 2_500_000
        assert free_limits["max_extraction_tokens"] == 500_000

        # Earlier cycles still count against the one-off starter grant.
        def starter_spend(org_id, *, lifetime=False, check_drops=False):
            assert lifetime == check_drops
            return MeterReading(used=400_000 if lifetime else 5_000)

        monkeypatch.setattr(document_budget, "_extraction_tokens", starter_spend)
        monkeypatch.delenv("TORTOISE_GITHUB_DOCS_TOKEN_LIMITS", raising=False)
        assert remaining_document_tokens("org-impact-free", free_limits) == 0
        for grant, expected in [(60_000, 55_000), (250_000, 100_000)]:
            monkeypatch.setenv("TORTOISE_GITHUB_DOCS_TOKEN_LIMITS",
                               json.dumps({"org-impact-free": grant}))
            assert remaining_document_tokens("org-impact-free", free_limits) == expected


# ── 3. Shared capture_extraction metering + graceful budget halt ──────────

def test_budget_exhaustion_and_metering_fail_soft(impact_sdk, monkeypatch):
    sdk, org_id = impact_sdk
    _install_doc_model(monkeypatch, DOC_PAYLOAD)
    issue_a = _issue(1)
    issue_b = _issue(2)

    # Zero remaining allowance: 0 LLM calls, 0 tokens, all eligible pending.
    monkeypatch.setenv(
        "TORTOISE_GITHUB_DOCS_TOKEN_LIMITS", json.dumps({org_id: 0}))
    zero = gi.extract_issue_batch(
        sdk, [issue_a, issue_b], repo="acme/repo1", org_id=org_id,
        limits={})
    assert zero["issues_analyzed"] == 0, zero
    assert zero["issues_pending_budget"] == 2, zero
    assert zero["analysis_tokens_used"] == 0, zero

    # Tiny positive allowance stops inside DocumentBudget (fail-closed),
    # leaving both issues pending without touching graph points.
    monkeypatch.setenv(
        "TORTOISE_GITHUB_DOCS_TOKEN_LIMITS", json.dumps({org_id: 10}))
    tiny = gi.extract_issue_batch(
        sdk, [issue_a, issue_b], repo="acme/repo1", org_id=org_id,
        limits={})
    assert tiny["issues_analyzed"] == 0, tiny
    assert tiny["issues_pending_budget"] == 2, tiny
    assert sdk._get_proj().g.ro_query(
        "MATCH (p:Point) RETURN count(p)").result_set[0][0] == 0

    # Budget that supports one extraction then exhausts: second issue pending,
    # first analyzed and metered through record_capture_usage.
    monkeypatch.setenv(
        "TORTOISE_GITHUB_DOCS_TOKEN_LIMITS",
        json.dumps({org_id: 5_000_000}))
    first = gi.extract_issue_batch(
        sdk, [issue_a], repo="acme/repo1", org_id=org_id, limits={})
    assert first["issues_analyzed"] == 1, first
    used = first["analysis_tokens_used"]
    assert used > 0
    from tortoise.metering import get_capture_usage
    assert get_capture_usage(org_id)["capture_tokens_total"] >= used

    # Set remaining to just below the next issue's cost: it must defer.
    cap = get_capture_usage(org_id)["capture_tokens_total"] + 100
    monkeypatch.setenv(
        "TORTOISE_GITHUB_DOCS_TOKEN_LIMITS", json.dumps({org_id: cap}))
    second = gi.extract_issue_batch(
        sdk, [issue_b], repo="acme/repo1", org_id=org_id, limits={})
    assert second["issues_analyzed"] == 0, second
    assert second["issues_pending_budget"] == 1, second
    assert second["analysis_tokens_used"] == 0, second

    # No org id + no allowance: extraction still reports token usage (the
    # metering callback must be wired even when token_budget is None).
    no_org = gi.extract_issue_batch(
        sdk, [_issue(30)], repo="acme/repo1", limits={})
    assert no_org["issues_analyzed"] == 1, no_org
    assert no_org["analysis_tokens_used"] > 0, no_org

    # A configured zero allowance is exhausted, not unlimited.
    zero_allowance = gi.extract_issue_batch(
        sdk, [_issue(31)], repo="acme/repo1",
        limits={"max_extraction_tokens": 0})
    assert zero_allowance["issues_analyzed"] == 0, zero_allowance
    assert zero_allowance["issues_pending_budget"] == 1, zero_allowance


def test_metering_failure_fails_closed_before_writes(impact_sdk, monkeypatch):
    sdk, org_id = impact_sdk
    monkeypatch.setenv(
        "TORTOISE_GITHUB_DOCS_TOKEN_LIMITS",
        json.dumps({org_id: 5_000_000}))
    _install_doc_model(monkeypatch, DOC_PAYLOAD)
    import tortoise.metering as metering

    def _broken(*_a, **_k):
        raise RuntimeError("metering window unresolvable")

    monkeypatch.setattr(metering, "record_capture_usage", _broken)
    res = gi.extract_issue_batch(
        sdk, [_issue(1)], repo="acme/repo1", org_id=org_id, limits={})
    assert res["issues_analyzed"] == 0, res
    assert res["issues_pending_budget"] == 1, res
    assert res["issues_failed"] == 1, res
    assert res["errors"], res
    assert [(p["repo"], p["number"], p.get("failed"))
            for p in res["pending_issues"]] == [("acme/repo1", 1, True)], res
    assert sdk._get_proj().g.ro_query(
        "MATCH (p:Point) RETURN count(p)").result_set[0][0] == 0


def test_no_key_and_cohort_cap_fail_closed_without_spending(
        impact_sdk, monkeypatch):
    sdk, org_id = impact_sdk
    monkeypatch.setenv(
        "TORTOISE_GITHUB_DOCS_TOKEN_LIMITS",
        json.dumps({org_id: 5_000_000}))
    issue = _issue(1)

    # No routing-usable LLM provider/mock: defer with 0 tokens and no model call.
    monkeypatch.delenv("TORTOISE_SESSION_LLM_MOCK", raising=False)
    import tortoise.model_adapters as ma
    monkeypatch.setattr(ma, "resolve_extractor_provider", lambda: (None, None))
    no_key = gi.extract_issue_batch(
        sdk, [issue], repo="acme/repo1", org_id=org_id, limits={})
    assert no_key["issues_analyzed"] == 0, no_key
    assert no_key["issues_pending_budget"] == 1, no_key
    assert no_key["analysis_tokens_used"] == 0, no_key
    assert no_key["pending_issues"] == [{
        "repo": "acme/repo1", "number": 1, "url": issue["html_url"]}]

    # Cohort cap exceeded: defer with quota_hit and 0 tokens.
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    model_state = _install_doc_model(monkeypatch, DOC_PAYLOAD)
    import tortoise.cohort_cost as cc
    from tortoise.quota import QuotaCheckError, QuotaExceededError

    def _cap_exceeded(org, **kwargs):
        raise QuotaExceededError("cohort spend cap reached")

    monkeypatch.setattr(cc, "enforce_cohort_cost_cap", _cap_exceeded)
    capped = gi.extract_issue_batch(
        sdk, [issue], repo="acme/repo1", org_id=org_id, limits={})
    assert capped["quota_hit"] is True, capped
    assert capped["issues_pending_budget"] == 1, capped
    assert capped["analysis_tokens_used"] == 0, capped
    assert model_state["calls"] == 0

    # Cohort unreadable (QuotaCheckError): fail closed, defer, spend nothing.
    def _cap_unreadable(org, **kwargs):
        raise QuotaCheckError("cohort table unreadable")

    monkeypatch.setattr(cc, "enforce_cohort_cost_cap", _cap_unreadable)
    unreadable = gi.extract_issue_batch(
        sdk, [issue], repo="acme/repo1", org_id=org_id, limits={})
    assert unreadable["issues_analyzed"] == 0, unreadable
    assert unreadable["issues_pending_budget"] == 1, unreadable
    assert unreadable["analysis_tokens_used"] == 0, unreadable
    assert model_state["calls"] == 0

    # Master-list graph-read fault: fail closed (never fall back to the
    # ungated catalog-union master) — defer the batch, spend no tokens.
    monkeypatch.setattr(cc, "enforce_cohort_cost_cap",
                        lambda org, **kwargs: None)
    import tortoise.extractor_v2 as extractor_v2

    def _master_fail(sdk=None):
        raise RuntimeError("graph read failed")

    monkeypatch.setattr(extractor_v2, "build_master_list", _master_fail)
    no_master = gi.extract_issue_batch(
        sdk, [issue], repo="acme/repo1", org_id=org_id, limits={})
    assert no_master["issues_analyzed"] == 0, no_master
    assert no_master["issues_pending_budget"] == 1, no_master
    assert no_master["analysis_tokens_used"] == 0, no_master
    assert model_state["calls"] == 0


def test_failed_issue_is_queued_for_retry(impact_sdk, monkeypatch):
    sdk, org_id = impact_sdk
    monkeypatch.setenv(
        "TORTOISE_GITHUB_DOCS_TOKEN_LIMITS",
        json.dumps({org_id: 5_000_000}))
    _install_doc_model(monkeypatch, DOC_PAYLOAD)
    issue = _issue(1)

    def _failing_extract(self, *args, **kwargs):
        return [], {"errors": ["provider exploded"]}

    monkeypatch.setattr(TortoiseSDK, "_extract_session_v2",
                        _failing_extract)
    res = gi.extract_issue_batch(
        sdk, [issue], repo="acme/repo1", org_id=org_id, limits={})
    assert res["issues_analyzed"] == 0, res
    assert res["issues_failed"] == 1, res
    assert res["errors"], res
    assert res["pending_issues"] == [{
        "repo": "acme/repo1", "number": 1, "url": issue["html_url"],
        "failed": True}], res


def test_points_quota_gate_halts_analysis_fail_closed(impact_sdk, monkeypatch):
    sdk, org_id = impact_sdk
    monkeypatch.setenv(
        "TORTOISE_GITHUB_DOCS_TOKEN_LIMITS",
        json.dumps({org_id: 5_000_000}))
    _install_doc_model(monkeypatch, DOC_PAYLOAD)
    # Extraction mints non-episodic :Points, so an org at its points cap
    # must be refused before any LLM spend or Point write.
    reg = TortoiseSDK(os.environ["TORTOISE_DB_PATH"], namespace="registry")
    try:
        reg._get_registry().query(
            "MATCH (t:Team {id:$id}) SET t.max_points = 0",
            params={"id": org_id})
    finally:
        reg.close()
    res = gi.extract_issue_batch(
        sdk, [_issue(1), _issue(2)], repo="acme/repo1", org_id=org_id,
        limits={})
    assert res["quota_hit"] is True, res
    assert res["issues_analyzed"] == 0, res
    assert res["issues_pending_budget"] == 2, res
    assert res["analysis_tokens_used"] == 0, res
    assert sdk._get_proj().g.ro_query(
        "MATCH (p:Point) RETURN count(p)").result_set[0][0] == 0


def test_failed_analysis_is_requeued_not_dropped(impact_sdk, monkeypatch):
    sdk, org_id = impact_sdk
    monkeypatch.setenv(
        "TORTOISE_GITHUB_DOCS_TOKEN_LIMITS",
        json.dumps({org_id: 5_000_000}))
    _install_doc_model(monkeypatch, DOC_PAYLOAD)

    def _boom(self, *, system, user, max_tokens=None):
        raise RuntimeError("provider outage")

    monkeypatch.setattr(sdk_mod._V2SessionMock, "complete", _boom)
    issue = _issue(1)
    res = gi.extract_issue_batch(
        sdk, [issue], repo="acme/repo1", org_id=org_id, limits={})
    assert res["issues_analyzed"] == 0, res
    assert res["issues_failed"] == 1, res
    assert res["pending_issues"] == [{
        "repo": "acme/repo1", "number": 1, "url": issue["html_url"],
        "failed": True}], res


# ── 4. Hosted API settings validation + /v1/index/github integration ──────

def _provision_hosted(db_path: str, org_id: str) -> None:
    from tortoise.crypto import encrypt_token
    reg_sdk = TortoiseSDK(db_path=db_path, namespace="registry")
    try:
        reg_sdk._get_registry().query(
            "CREATE (t:Team {id:$id, name:$id, tier:'free', "
            "max_users:1, max_graphs:1, max_api_keys:2, max_points:10000})",
            params={"id": org_id})
        reg_sdk._get_registry().query(
            "MATCH (t:Team {id:$id}) "
            "SET t.github_token_enc=$tok, t.github_org=$org",
            params={"id": org_id, "tok": encrypt_token("fake-token"),
                    "org": "acme"})
    finally:
        reg_sdk.close()


@pytest.fixture
def hosted(tmp_path, monkeypatch):
    db_path = str(tmp_path / "hosted-impact.db")
    org_id = f"test-impact-{uuid.uuid4().hex[:10]}"
    with patched_tortoise_sdk(db_path):
        from tortoise.hosted_api import _INDEX_JOBS, app, get_current_org
        app.dependency_overrides[get_current_org] = lambda: {
            "org_id": org_id, "tier": "free", "key_id": "k1",
            "legacy_full_access": True, "max_users": 1, "max_graphs": 1,
            "max_teams": 1, "max_points": 10000, "max_sessions": None,
        }
        _INDEX_JOBS.clear()
        try:
            with verdict_client(app) as tc:
                ctx = SimpleNamespace(tc=tc, db_path=db_path, org_id=org_id)
                _provision_hosted(db_path, org_id)
                yield ctx
                deadline = time.time() + 5.0
                while _INDEX_JOBS and time.time() < deadline:
                    if all(j.get("status") in ("completed", "failed")
                           for j in _INDEX_JOBS.values()):
                        break
                    with suppress(Exception):
                        tc.get("/v1/onboarding/state")
                    time.sleep(0.02)
                _INDEX_JOBS.clear()
        finally:
            app.dependency_overrides.pop(get_current_org, None)


def _mock_github(monkeypatch, issues):
    transport = MockGitHubTransport(issues=issues, repos=["acme/repo1"])

    async def _fake_get_client(self):
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(transport=transport)
        return self._client

    monkeypatch.setattr(GitHubIndexer, "_get_client", _fake_get_client)
    return transport


def _poll_job(hosted, job_id, timeout=15.0):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        r = hosted.tc.get(f"/v1/index/github/{job_id}")
        if r.status_code == 200:
            last = r.json()
            if last.get("status") in ("completed", "failed"):
                return last
        time.sleep(0.02)
    raise AssertionError(f"index job did not finish: {last}")


def test_format_redacts_headers_and_hash_write_failure_is_reported(
        impact_sdk, monkeypatch):
    sdk, org_id = impact_sdk
    monkeypatch.setenv(
        "TORTOISE_GITHUB_DOCS_TOKEN_LIMITS",
        json.dumps({org_id: 5_000_000}))
    _install_doc_model(monkeypatch, DOC_PAYLOAD)
    secret = "tt_" + "ab" * 16
    issue = _issue(1, title=f"Leak {secret}")
    issue["labels"] = [{"name": secret}]
    issue["assignees"] = [{"login": secret}]
    doc = gi.format_issue_document(issue, "acme/repo1")
    assert secret not in doc, doc
    assert doc.count("[REDACTED:tortoise_api_key]") >= 3, doc

    # A failed issueAnalysisHash write must not count as analyzed or silently
    # drop the issue from the pending retry queue.
    orig_update = sdk.update_knowledge

    def _flaky(*args, **kwargs):
        if "issueAnalysisHash" in kwargs:
            raise RuntimeError("transient write failure")
        return orig_update(*args, **kwargs)

    monkeypatch.setattr(sdk, "update_knowledge", _flaky)
    res = gi.extract_issue_batch(
        sdk, [issue], repo="acme/repo1", org_id=org_id, limits={})
    assert res["issues_analyzed"] == 0, res
    assert res["issues_failed"] == 1, res
    assert any("issueAnalysisHash" in e for e in res["errors"]), res
    assert res["pending_issues"] == [{
        "repo": "acme/repo1", "number": 1, "url": issue["html_url"],
        "failed": True}], res


def test_hosted_settings_validation_and_persistence(hosted):
    tc = hosted.tc
    state = tc.get("/v1/onboarding/state").json()["onboarding"]
    assert state["github_issues_analysis_enabled"] is True
    assert state["github_issues_analysis_window_mode"] == "days"
    assert state["github_issues_analysis_window_days"] == 90

    r = tc.patch("/v1/onboarding/state", json={
        "github_issues_analysis_enabled": False,
        "github_issues_analysis_window_mode": "lifetime",
        "github_issues_analysis_window_days": 30,
    })
    assert r.status_code == 200, r.text
    got = r.json()["onboarding"]
    assert got["github_issues_analysis_enabled"] is False
    assert got["github_issues_analysis_window_mode"] == "lifetime"
    assert got["github_issues_analysis_window_days"] == 30
    got_get = tc.get("/v1/onboarding/state").json()["onboarding"]
    assert got_get["github_issues_analysis_enabled"] is False
    assert got_get["github_issues_analysis_window_mode"] == "lifetime"

    for body in (
        {"github_issues_analysis_window_mode": "weeks"},
        {"github_issues_analysis_window_mode": 7},
        {"github_issues_analysis_window_days": 0},
        {"github_issues_analysis_window_days": 3651},
        {"github_issues_analysis_window_days": "90"},
        {"github_issues_analysis_window_days": True},
        {"github_issues_analysis_enabled": "yes"},
        {"github_issues_analysis_enabled": 1},
    ):
        bad = tc.patch("/v1/onboarding/state", json=body)
        assert bad.status_code == 422, (body, bad.status_code, bad.text)

    ok = tc.patch("/v1/onboarding/state", json={
        "github_issues_analysis_enabled": True,
        "github_issues_analysis_window_mode": "days",
        "github_issues_analysis_window_days": 3650,
    })
    assert ok.status_code == 200, ok.text
    assert ok.json()["onboarding"]["github_issues_analysis_window_days"] == 3650

    # The server-owned pending-analysis retry queue is not client-writable.
    bad_queue = tc.patch("/v1/onboarding/state", json={
        "github_issues_analysis_pending": [
            {"repo": "../victim/x", "number": 1, "attempts": 0}]})
    assert bad_queue.status_code == 403, bad_queue.text
    assert bad_queue.json()["detail"] == {
        "message": "server_owned_key",
        "keys": ["github_issues_analysis_pending"]}, bad_queue.text
    assert tc.get("/v1/onboarding/state").json()["onboarding"].get(
        "github_issues_analysis_pending") == []


def test_hosted_index_disabled_and_budget_halt_keep_sync_and_cursor(
        hosted, monkeypatch):
    tc = hosted.tc
    transport = _mock_github(monkeypatch, [_issue(1)])
    monkeypatch.delenv("TORTOISE_GITHUB_DOCS_TOKEN_LIMITS", raising=False)
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    monkeypatch.setenv("TORTOISE_VET", "0")
    monkeypatch.setenv("TORTOISE_VALUE_GATE", "0")
    _install_doc_model(monkeypatch, DOC_PAYLOAD)

    # 1. Disabled: deterministic sync still runs; analysis pending; cursor saved.
    r = tc.patch("/v1/onboarding/state",
                 json={"github_issues_analysis_enabled": False})
    assert r.status_code == 200, r.text
    post = tc.post("/v1/index/github", json={"org": "acme", "repo": "repo1"})
    assert post.status_code == 200, post.text
    body = _poll_job(hosted, post.json()["job_id"])
    assert body["status"] == "completed", body
    assert body["issues_analyzed"] == 0, body
    assert body["issues_pending_budget"] == 1, body
    assert body["analysis_tokens_used"] == 0, body
    sdk = TortoiseSDK(db_path=hosted.db_path, namespace=hosted.org_id)
    try:
        proj = sdk._get_proj()
        assert proj.g.ro_query(
            "MATCH (o:Object {id:'github-issue-acme/repo1-1'}) "
            "RETURN o.id").result_set, "deterministic Object sync must run"
        assert proj.g.ro_query(
            "MATCH (e:Event {eventId:'github-issue-acme/repo1-1-created'}) "
            "RETURN e.eventId").result_set, "deterministic Event sync must run"
        assert proj.g.ro_query(
            "MATCH (p:Point) RETURN count(p)").result_set[0][0] == 0
    finally:
        sdk.close()
    cursor = tc.get("/v1/onboarding/state").json()["onboarding"]
    assert cursor.get("github_index_cursor", {}).get("acme/repo1"), cursor
    queued_before = {
        p["number"]: p["queued_at"]
        for p in (cursor.get("github_issues_analysis_pending") or [])}
    assert 1 in queued_before, cursor

    # 2. Enabled but exhausted budget: same cursor/sync guarantee, 0 LLM calls.
    transport.issues_by_repo["acme/repo1"] = [
        _issue(2, updated_at=(datetime.now(UTC) + timedelta(hours=1)).isoformat())]
    monkeypatch.setenv(
        "TORTOISE_GITHUB_DOCS_TOKEN_LIMITS",
        json.dumps({hosted.org_id: 0}))
    r = tc.patch("/v1/onboarding/state", json={
        "github_issues_analysis_enabled": True,
        "github_issues_analysis_window_mode": "days",
        "github_issues_analysis_window_days": 90,
    })
    assert r.status_code == 200, r.text
    fetch_calls: list[tuple[str, int]] = []

    async def _spy_fetch(self, repo, number, *, on_progress=None):
        fetch_calls.append((repo, number))
        return await orig_fetch(self, repo, number, on_progress=on_progress)

    orig_fetch = GitHubIndexer.fetch_issue
    monkeypatch.setattr(GitHubIndexer, "fetch_issue", _spy_fetch)
    post2 = tc.post("/v1/index/github", json={"org": "acme", "repo": "repo1"})
    assert post2.status_code == 200, post2.text
    body2 = _poll_job(hosted, post2.json()["job_id"])
    assert body2["status"] == "completed", body2
    assert body2["issues_analyzed"] == 0, body2
    assert body2["issues_pending_budget"] == 1, body2
    assert body2["analysis_tokens_used"] == 0, body2
    assert fetch_calls == [], "a budget-0 run must not fetch pending issues"
    state2 = tc.get("/v1/onboarding/state").json()["onboarding"]
    assert state2.get("github_index_cursor", {}).get("acme/repo1"), state2
    pending2 = {
        p["number"]: p
        for p in (state2.get("github_issues_analysis_pending") or [])}
    assert pending2[1]["queued_at"] == queued_before[1], state2
    assert any(
        p.get("repo") == "acme/repo1" and p.get("number") == 2
        for p in (state2.get("github_issues_analysis_pending") or [])), state2

    # 3. Topping up allowance retries the deferred issue even though the sync
    #    cursor already advanced past it.
    monkeypatch.setenv(
        "TORTOISE_GITHUB_DOCS_TOKEN_LIMITS",
        json.dumps({hosted.org_id: 5_000_000}))
    post3 = tc.post("/v1/index/github", json={"org": "acme", "repo": "repo1"})
    assert post3.status_code == 200, post3.text
    body3 = _poll_job(hosted, post3.json()["job_id"])
    assert body3["status"] == "completed", body3
    assert body3["issues_analyzed"] == 1, body3
    assert body3["issues_pending_budget"] == 0, body3
    assert body3["analysis_tokens_used"] > 0, body3
    state3 = tc.get("/v1/onboarding/state").json()["onboarding"]
    assert state3.get("github_issues_analysis_pending") == [], state3


def test_hosted_index_reports_analysis_quota_hit(hosted, monkeypatch):
    tc = hosted.tc
    _mock_github(monkeypatch, [_issue(1)])
    monkeypatch.setenv(
        "TORTOISE_GITHUB_DOCS_TOKEN_LIMITS",
        json.dumps({hosted.org_id: 5_000_000}))
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    monkeypatch.setenv("TORTOISE_VET", "0")
    monkeypatch.setenv("TORTOISE_VALUE_GATE", "0")
    _install_doc_model(monkeypatch, DOC_PAYLOAD)
    reg = TortoiseSDK(db_path=hosted.db_path, namespace="registry")
    try:
        reg._get_registry().query(
            "MATCH (t:Team {id:$id}) SET t.max_points = 0",
            params={"id": hosted.org_id})
    finally:
        reg.close()
    post = tc.post("/v1/index/github", json={"org": "acme", "repo": "repo1"})
    assert post.status_code == 200, post.text
    body = _poll_job(hosted, post.json()["job_id"])
    assert body["status"] == "completed", body
    assert body["quota_hit"] is True, body
    assert body["issues_analyzed"] == 0, body
    assert body["issues_pending_budget"] == 1, body


def test_pending_queue_drops_gone_issue_and_retries_by_number(
        hosted, monkeypatch):
    tc = hosted.tc
    _mock_github(monkeypatch, [_issue(1)])
    monkeypatch.setenv(
        "TORTOISE_GITHUB_DOCS_TOKEN_LIMITS",
        json.dumps({hosted.org_id: 5_000_000}))
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    monkeypatch.setenv("TORTOISE_VET", "0")
    monkeypatch.setenv("TORTOISE_VALUE_GATE", "0")
    _install_doc_model(monkeypatch, DOC_PAYLOAD)
    from tortoise.hosted_api import _update_onboarding_state
    _update_onboarding_state(
        hosted.org_id, _echo=False,
        github_issues_analysis_pending=[
            {"repo": "acme/repo1", "number": 999, "attempts": 0}])
    post = tc.post("/v1/index/github", json={"org": "acme", "repo": "repo1"})
    assert post.status_code == 200, post.text
    body = _poll_job(hosted, post.json()["job_id"])
    assert body["status"] == "completed", body
    state = tc.get("/v1/onboarding/state").json()["onboarding"]
    assert state.get("github_issues_analysis_pending") == [], state


def test_pending_fetch_failure_is_retained(hosted, monkeypatch):
    tc = hosted.tc
    _mock_github(monkeypatch, [])
    monkeypatch.setenv(
        "TORTOISE_GITHUB_DOCS_TOKEN_LIMITS",
        json.dumps({hosted.org_id: 5_000_000}))
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    monkeypatch.setenv("TORTOISE_VET", "0")
    monkeypatch.setenv("TORTOISE_VALUE_GATE", "0")
    _install_doc_model(monkeypatch, DOC_PAYLOAD)
    from tortoise.hosted_api import _update_onboarding_state
    _update_onboarding_state(
        hosted.org_id, _echo=False,
        github_issues_analysis_pending=[
            {"repo": "acme/repo1", "number": 7, "attempts": 0}])

    async def _fail_fetch(self, repo, number, *, on_progress=None):
        raise RuntimeError("rate limited")

    monkeypatch.setattr(GitHubIndexer, "fetch_issue", _fail_fetch)
    post = tc.post("/v1/index/github", json={"org": "acme", "repo": "repo1"})
    assert post.status_code == 200, post.text
    body = _poll_job(hosted, post.json()["job_id"])
    assert body["status"] == "completed", body
    state = tc.get("/v1/onboarding/state").json()["onboarding"]
    pending = state.get("github_issues_analysis_pending") or []
    assert [(p["repo"], p["number"], p["attempts"]) for p in pending] == [
        ("acme/repo1", 7, 1)], state


def test_hosted_index_extracts_with_budget_and_skips_unchanged(
        hosted, monkeypatch):
    tc = hosted.tc
    transport = _mock_github(monkeypatch, [_issue(1)])
    monkeypatch.setenv(
        "TORTOISE_GITHUB_DOCS_TOKEN_LIMITS",
        json.dumps({hosted.org_id: 5_000_000}))
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    monkeypatch.setenv("TORTOISE_VET", "0")
    monkeypatch.setenv("TORTOISE_VALUE_GATE", "0")
    model_state = _install_doc_model(monkeypatch, DOC_PAYLOAD)

    post = tc.post("/v1/index/github", json={"org": "acme", "repo": "repo1"})
    assert post.status_code == 200, post.text
    body = _poll_job(hosted, post.json()["job_id"])
    assert body["status"] == "completed", body
    assert body["issues_analyzed"] == 1, body
    assert body["issues_skipped_unchanged"] == 0, body
    assert body["issues_pending_budget"] == 0, body
    assert body["analysis_tokens_used"] > 0, body
    assert model_state["calls"] > 0
    sdk = TortoiseSDK(db_path=hosted.db_path, namespace=hosted.org_id)
    try:
        proj = sdk._get_proj()
        assert proj.g.ro_query(
            "MATCH (p:Point)-[:extractedFrom]->(s:Source {url:$u}) "
            "RETURN count(p)", params={"u": _issue(1)["html_url"]}
        ).result_set[0][0] >= 1
    finally:
        sdk.close()

    calls_before = model_state["calls"]
    # A re-poll that fetches the same issue content (updated_at moved, content
    # unchanged) must skip extraction with 0 tokens / 0 LLM calls.
    transport.issues_by_repo["acme/repo1"] = [
        _issue(1, updated_at=(datetime.now(UTC) + timedelta(hours=1)).isoformat())]
    post2 = tc.post("/v1/index/github", json={"org": "acme", "repo": "repo1"})
    assert post2.status_code == 200, post2.text
    body2 = _poll_job(hosted, post2.json()["job_id"])
    assert body2["status"] == "completed", body2
    assert body2["issues_analyzed"] == 0, body2
    assert body2["issues_skipped_unchanged"] == 1, body2
    assert body2["analysis_tokens_used"] == 0, body2
    assert model_state["calls"] == calls_before


def test_pending_queue_persistence_is_bounded(monkeypatch):
    from tortoise import hosted_api as ha
    monkeypatch.setattr(ha, "_MAX_ANALYSIS_PENDING", 2)
    totals = {
        "repos_processed": 0,
        "analysis_pending": [
            {"repo": "acme/repo1", "number": n, "attempts": 0,
             "queued_at": f"2026-01-0{n}T00:00:00+00:00"}
            for n in (1, 2, 3)],
    }
    out = ha._index_state_updates({}, totals)
    kept = out["github_issues_analysis_pending"]
    assert len(kept) == 2
    assert [p["number"] for p in kept] == [2, 3]


def test_midwalk_failure_queues_processed_repo_issues(hosted, monkeypatch):
    tc = hosted.tc
    transport = MockGitHubTransport(
        issues_by_repo={
            "acme/repo1": [_issue(1, repo="acme/repo1")],
            "acme/repo2": [_issue(2, repo="acme/repo2")],
        },
        repos=["acme/repo1", "acme/repo2"])

    async def _fake_get_client(self):
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(transport=transport)
        return self._client

    monkeypatch.setattr(GitHubIndexer, "_get_client", _fake_get_client)
    monkeypatch.setenv(
        "TORTOISE_GITHUB_DOCS_TOKEN_LIMITS",
        json.dumps({hosted.org_id: 5_000_000}))
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    monkeypatch.setenv("TORTOISE_VET", "0")
    monkeypatch.setenv("TORTOISE_VALUE_GATE", "0")
    from tortoise.hosted_api import _update_onboarding_state
    _update_onboarding_state(hosted.org_id, _echo=False, github_indexed=True)
    from tortoise.indexer.github_indexer import GitHubFetchError
    orig_index = GitHubIndexer.index_repo

    async def _fail_second(self, sdk, repo, *, cursor=None, on_progress=None):
        if repo == "acme/repo2":
            raise GitHubFetchError("auth failed at second repo")
        return await orig_index(self, sdk, repo, cursor=cursor,
                                on_progress=on_progress)

    monkeypatch.setattr(GitHubIndexer, "index_repo", _fail_second)
    post = tc.post("/v1/index/github", json={"org": "acme"})
    assert post.status_code == 200, post.text
    body = _poll_job(hosted, post.json()["job_id"])
    assert body["status"] == "failed", body
    state = tc.get("/v1/onboarding/state").json()["onboarding"]
    pending = state.get("github_issues_analysis_pending") or []
    assert [(p["repo"], p["number"], p["attempts"]) for p in pending] == [
        ("acme/repo1", 1, 0)], state
    assert state.get("github_index_cursor", {}).get("acme/repo1"), state


def test_wholesale_analysis_failure_filters_pending_queue(
        hosted, monkeypatch):
    tc = hosted.tc
    now = datetime.now(UTC)
    issues = [
        _issue(1),
        _issue(2),  # PR
        _issue(3, author="dependabot[bot]"),
        _issue(4, body="   "),
        _issue(5, state="closed",
               updated_at=(now - timedelta(days=400)).isoformat(),
               closed_at=(now - timedelta(days=400)).isoformat()),
        _issue(6),  # unchanged (stored hash below)
    ]
    issues[1]["pull_request"] = {"url": "https://api.github.com/x"}
    _mock_github(monkeypatch, issues)
    monkeypatch.setenv(
        "TORTOISE_GITHUB_DOCS_TOKEN_LIMITS",
        json.dumps({hosted.org_id: 5_000_000}))
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    monkeypatch.setenv("TORTOISE_VET", "0")
    monkeypatch.setenv("TORTOISE_VALUE_GATE", "0")
    _install_doc_model(monkeypatch, DOC_PAYLOAD)

    sdk = TortoiseSDK(db_path=hosted.db_path, namespace=hosted.org_id)
    try:
        proj = sdk._get_proj()
        proj.g.query(
            "CREATE (s:Source {url:$u, issueAnalysisHash:$h})",
            params={"u": issues[5]["html_url"],
                    "h": gi.issue_content_hash(issues[5], "acme/repo1")})
    finally:
        sdk.close()

    from tortoise.hosted_api import _update_onboarding_state
    _update_onboarding_state(
        hosted.org_id, _echo=False,
        github_issues_analysis_pending=[
            {"repo": "acme/repo1", "number": 999, "attempts": 0}])

    def _boom(*args, **kwargs):
        raise RuntimeError("wholesale analysis outage")

    monkeypatch.setattr(gi, "extract_issue_batch", _boom)
    post = tc.post("/v1/index/github", json={"org": "acme", "repo": "repo1"})
    assert post.status_code == 200, post.text
    body = _poll_job(hosted, post.json()["job_id"])
    assert body["status"] == "completed", body
    state = tc.get("/v1/onboarding/state").json()["onboarding"]
    pending = state.get("github_issues_analysis_pending") or []
    assert [(p["repo"], p["number"], p["attempts"]) for p in pending] == [
        ("acme/repo1", 1, 0)], state


def test_format_redacts_header_fields_and_zero_cap_is_fail_closed():
    secret = "ghp_" + "a" * 36
    issue = _issue(1, title=f"leaked {secret}")
    doc = gi.format_issue_document(issue, "acme/repo1")
    assert secret not in doc
    assert gi._remaining_tokens(None, {"max_extraction_tokens": 0}) == 0
    assert gi._remaining_tokens(None, {"max_extraction_tokens": None}) == 0


def test_hash_write_silent_noop_is_reported_as_failure(
        impact_sdk, monkeypatch):
    sdk, org_id = impact_sdk
    monkeypatch.setenv(
        "TORTOISE_GITHUB_DOCS_TOKEN_LIMITS",
        json.dumps({org_id: 5_000_000}))
    _install_doc_model(monkeypatch, DOC_PAYLOAD)
    issue = _issue(1)
    monkeypatch.setattr(sdk, "update_knowledge", lambda *a, **k: {})
    res = gi.extract_issue_batch(
        sdk, [issue], repo="acme/repo1", org_id=org_id, limits={})
    assert res["issues_analyzed"] == 0, res
    assert res["issues_failed"] == 1, res
    assert any("issueAnalysisHash" in e for e in res["errors"]), res
    assert res["pending_issues"] == [{
        "repo": "acme/repo1", "number": 1, "url": issue["html_url"],
        "failed": True}], res


def test_no_org_allowance_is_decremented_across_batch(impact_sdk, monkeypatch):
    sdk, _org_id = impact_sdk
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    from tortoise.document_budget import DocumentBudgetStopped
    seen = []

    def _fake_extract(self, conversation, sid, now, **kw):
        seen.append(kw.get("token_budget"))
        if kw.get("token_budget") is not None and kw["token_budget"] < 200_000:
            raise DocumentBudgetStopped("budget")
        kw["on_usage"](SimpleNamespace(last_cost_usd=0.0), 150_000, 50_000)
        return {}, {}

    monkeypatch.setattr(TortoiseSDK, "_extract_session_v2", _fake_extract)
    res = gi.extract_issue_batch(
        sdk, [_issue(1), _issue(2)], repo="acme/repo1",
        limits={"max_extraction_tokens": 250_000})
    assert res["issues_analyzed"] == 1, res
    assert [p["number"] for p in res["pending_issues"]] == [2], res
    assert seen == [250_000, 50_000], seen


def test_dropped_metering_write_still_bounds_batch(impact_sdk, monkeypatch):
    sdk, org_id = impact_sdk
    monkeypatch.setenv(
        "TORTOISE_GITHUB_DOCS_TOKEN_LIMITS",
        json.dumps({org_id: 250_000}))
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    import tortoise.metering as metering
    # record_capture_usage returns None on a dropped increment write.
    monkeypatch.setattr(metering, "record_capture_usage",
                        lambda *a, **k: None)

    def _fake_extract(self, conversation, sid, now, **kw):
        if kw.get("token_budget") is not None and kw["token_budget"] < 200_000:
            from tortoise.document_budget import DocumentBudgetStopped
            raise DocumentBudgetStopped("budget")
        kw["on_usage"](SimpleNamespace(last_cost_usd=0.0), 150_000, 50_000)
        return {}, {}

    monkeypatch.setattr(TortoiseSDK, "_extract_session_v2", _fake_extract)
    res = gi.extract_issue_batch(
        sdk, [_issue(1), _issue(2)], repo="acme/repo1", org_id=org_id,
        limits={})
    assert res["issues_analyzed"] == 1, res
    assert [p["number"] for p in res["pending_issues"]] == [2], res
