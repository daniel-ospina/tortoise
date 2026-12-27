"""#17492 — copy-aware evidence dependence grouping (AD-3, §6.1), operational
source reliability (AD-4) and source-level dissent / calibration readiness.

Embedded real-path tests (no Docker): TortoiseSDK on a temp db file. Pure
helpers are exercised directly and through the full graph path
`register_source → create_point → _apply_source_inheritance → provenance /
source reliability`.
"""
from __future__ import annotations

import contextlib
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

from tortoise.commit_schema import verbatim_span_hash
from tortoise.sdk import TortoiseSDK
from tortoise.source_credibility import (
    DERIVATIVE_DISCLOSURE_BADGE,
    SOURCE_CALIBRATION_MIN_SAMPLES,
    TIER_PRIORS,
    aggregate_prior,
    build_evidence_clusters,
    source_dissent,
    suspected_derivative_overlaps,
)

FRESH = "2024-01-01T10:00:00+00:00"
LATER = "2024-01-01T10:20:00+00:00"
FAR = "2024-01-03T10:00:00+00:00"


@pytest.fixture(autouse=True)
def _pin_env(monkeypatch):
    monkeypatch.setenv("TORTOISE_EP_RECENCY_DECAY", "1.0")
    monkeypatch.setenv("TORTOISE_EP_REINHERIT_INTERVAL", "0")


@pytest.fixture
def sdk():
    td = tempfile.mkdtemp(prefix="tt_17492_")
    s = TortoiseSDK(os.path.join(td, "test.db"))
    try:
        yield s
    finally:
        with contextlib.suppress(Exception):
            s.close()


def _source(sdk, url, kind="document", tier="T2", *, date=FRESH, **props):
    kwargs = {"sourceDate": date, **props}
    if tier is not None:
        kwargs["tier"] = tier
    sdk.register_source(url, kind, **kwargs)


def _inherit(sdk):
    sdk._apply_source_inheritance(recency_decay=1.0, recompute_interval=0)


def _alpha(sdk, pid):
    return sdk._get_point(pid)["ep_alpha"]


def _ep_mean(sdk, pid):
    return sdk._get_confidence(pid, require_calibration=False)["mean"]


# ═══════════════════════════════════════════════════════════════════════
# Pure model — structural clustering, disclosure, dissent metrics
# ═══════════════════════════════════════════════════════════════════════

class TestPureClusterModel:
    def _rec(self, url, **kw):
        base = {"url": url, "tier": "T2", "source_date": FRESH,
                "ingested_at": None, "factor": 1.0}
        base.update(kw)
        return base

    def test_each_structural_indicator_links_copies(self):
        cases = [
            ("origin_event_id", {"origin_event_id": "evt-1"},
             {"origin_event_id": "evt-1"}),
            ("origin_source_url", {"origin_source_url": "https://origin.example/doc"},
             {"origin_source_url": "https://origin.example/doc"}),
            ("message_reply", {"message_id": "<m1@x>"}, {"in_reply_to": "<m1@x>"}),
            ("message_refs", {"message_id": "<m1@x>"},
             {"email_references": ["<m1@x>", "<m0@x>"]}),
            ("span_hash", {"span_hashes": ["abc123"]}, {"span_hashes": ["abc123"]}),
        ]
        for name, a_kw, b_kw in cases:
            records = [
                self._rec("https://a.example", **a_kw),
                self._rec("https://b.example", **b_kw),
            ]
            clusters = build_evidence_clusters(records)
            # The two copies must be in ONE cluster.
            assert len(clusters) == 1, f"{name}: expected one cluster, got {clusters}"
            assert clusters[0]["members"] == ["https://a.example", "https://b.example"]

    def test_graph_links_and_independent_sources(self):
        records = [
            self._rec("https://a.example"), self._rec("https://b.example"),
            self._rec("https://c.example"),
        ]
        clusters = build_evidence_clusters(
            records, links=[("https://a.example", "https://b.example", "wasDerivedFrom")])
        assert len(clusters) == 2
        by_url = {c["members"][0]: c for c in clusters}
        assert by_url["https://a.example"]["members"] == [
            "https://a.example", "https://b.example"]
        assert "wasDerivedFrom" in by_url["https://a.example"]["link_reasons"]
        assert by_url["https://c.example"]["members"] == ["https://c.example"]

    def test_cluster_merge_keeps_strongest_member(self):
        records = [
            self._rec("https://a.example", tier="T4", source_date="2019-01-01T00:00:00+00:00"),
            self._rec("https://b.example", tier="T1", source_date=FRESH,
                      factor=2.0, origin_event_id="e1"),
        ]
        records[0]["origin_event_id"] = "e1"
        clusters = build_evidence_clusters(records)
        assert len(clusters) == 1
        c = clusters[0]
        assert c["tier"] == "T1"
        assert c["factor"] == 2.0
        assert c["source_date"] == FRESH
        assert c["members"] == ["https://a.example", "https://b.example"]

    def test_unknown_identity_sources_stay_distinct(self):
        records = [
            {"tier": "T2", "source_date": FRESH, "factor": 1.0},
            {"tier": "T2", "source_date": FRESH, "factor": 1.0},
        ]
        clusters = build_evidence_clusters(records)
        assert len(clusters) == 2

    def test_suspected_derivative_disclosure_badge(self):
        records = [
            self._rec("https://a.example", speaker="Alice", source_date=FRESH,
                      text="we approved two million for Q3"),
            self._rec("https://b.example", speaker="Alice", source_date=LATER,
                      text="we approved two million for Q3"),
        ]
        disclosures = suspected_derivative_overlaps(records)
        assert len(disclosures) == 1
        d = disclosures[0]
        assert d["badge"] == DERIVATIVE_DISCLOSURE_BADGE == "possibly derivative — 1 likely origin"
        assert d["sources"] == ["https://a.example", "https://b.example"]
        assert d["likely_origin"] == "https://a.example"
        assert d["likely_derivative"] == "https://b.example"

    def test_no_disclosure_for_different_speaker_or_wide_window(self):
        for b_speaker, b_date in (("Bob", LATER), ("Alice", FAR)):
            records = [
                self._rec("https://a.example", speaker="Alice", source_date=FRESH,
                          text="we approved two million for Q3"),
                self._rec("https://b.example", speaker=b_speaker, source_date=b_date,
                          text="we approved two million for Q3"),
            ]
            assert suspected_derivative_overlaps(records) == []

    def test_disclosure_skips_structurally_linked_pair(self):
        records = [
            self._rec("https://a.example", speaker="Alice", source_date=FRESH,
                      text="we approved two million for Q3", origin_event_id="e1"),
            self._rec("https://b.example", speaker="Alice", source_date=LATER,
                      text="we approved two million for Q3", origin_event_id="e1"),
        ]
        clusters = build_evidence_clusters(records)
        assert len(clusters) == 1
        assert suspected_derivative_overlaps(records, clusters=clusters) == []

    def test_source_dissent_counters_brier_ece_and_readiness(self):
        events = [
            {"outcome": "dissent", "confidence": 0.8},
            {"outcome": "support", "confidence": 0.7},
        ]
        report = source_dissent(events, min_samples=2)
        assert report["resolved_count"] == 2
        assert report["dissent_count"] == 1
        assert report["support_count"] == 1
        assert report["dissent_rate"] == 0.5
        assert report["calibration"]["sample_count"] == 2
        expected_brier = ((0.8 - 0.0) ** 2 + (0.7 - 1.0) ** 2) / 2
        assert report["calibration"]["brier_score"] == pytest.approx(expected_brier)
        assert report["calibration"]["ece"] is not None
        assert report["calibration_ready"] is True
        # Below the default threshold is not "ready".
        assert source_dissent(events)["calibration_ready"] is False
        assert SOURCE_CALIBRATION_MIN_SAMPLES == 10


# ═══════════════════════════════════════════════════════════════════════
# Real graph path — echo-chamber guard, disclosure, AD-4, dissent
# ═══════════════════════════════════════════════════════════════════════

class TestEchoChamberGuard:
    def test_four_tool_echo_chamber_equals_one_source_and_keeps_citations(self, sdk):
        # Meeting transcript is the origin; four downstream shapes are copies:
        # CRM note (originEventId), Slack recap (originSourceUrl), Notion
        # summary (wasDerivedFrom), forwarded email (Message-ID chain).
        _source(sdk, "https://meet.example/transcript", "meeting_transcript",
                tier=None, originEventId="evt-meeting-1", speaker="Alice")
        _source(sdk, "https://crm.example/note", tier="T2",
                originEventId="evt-meeting-1")
        _source(sdk, "https://slack.example/recap", tier="T2",
                originSourceUrl="https://meet.example/transcript")
        _source(sdk, "https://notion.example/summary", tier="T2")
        _source(sdk, "https://mail.example/forward", tier="T2",
                messageId="<fwd-1@mail>", inReplyTo="<meet-1@mail>")
        sdk._get_proj().g.query(
            "MATCH (a:Source {url:$a}), (b:Source {url:$b}) "
            "CREATE (a)-[:wasDerivedFrom]->(b)",
            params={"a": "https://notion.example/summary",
                    "b": "https://meet.example/transcript"},
        )
        # Original email message id links the forward to it.
        sdk._get_proj().g.query(
            "MATCH (s:Source {url:$u}) SET s.messageId = '<meet-1@mail>'",
            params={"u": "https://meet.example/transcript"},
        )

        p = sdk._create_point(
            "statement", "We approved two million for Q3", status="live",
            extractedFrom="https://meet.example/transcript",
            quote="we approved two million for q3",
        )["id"]
        for url in ("https://crm.example/note", "https://slack.example/recap",
                    "https://notion.example/summary", "https://mail.example/forward"):
            sdk._get_proj()._link_source(p, url)
        _inherit(sdk)

        # Exact single-source T2 prior (alpha 3.0) — zero echo-chamber inflation.
        assert _alpha(sdk, p) == pytest.approx(TIER_PRIORS["T2"][0])

        # Control claim with ONE T2 source: same EP posterior shift.
        ctrl = sdk._create_point(
            "statement", "Control claim single source", status="live",
            extractedFrom="https://crm.example/note",
        )["id"]
        _inherit(sdk)
        assert _alpha(sdk, ctrl) == pytest.approx(_alpha(sdk, p))
        assert _ep_mean(sdk, p) == pytest.approx(_ep_mean(sdk, ctrl), abs=1e-6)

        # EVERY citation stays visible (5 :extractedFrom edges intact).
        count = sdk._get_proj().g.query(
            "MATCH (n:Point {id:$p})-[:extractedFrom]->(s:Source) RETURN count(s)",
            params={"p": p},
        ).result_set[0][0]
        assert count == 5

        # Provenance inspection: effective count 1, all 5 citations, copy links.
        evidence = sdk._provenance(p)["evidence_sources"]
        assert evidence["effective_independent_count"] == 1
        assert len(evidence["citations"]) == 5
        copied = [c for c in evidence["citations"] if c["structural_link"]]
        assert copied and all("copied/derived from" in c["structural_link"]
                              for c in copied)

    def test_two_independent_witnesses_corroborate_normally(self, sdk):
        _source(sdk, "https://transcript.example", "meeting_transcript",
                tier=None, speaker="Alice", date=FRESH)
        _source(sdk, "https://interview.example", "meeting_transcript",
                tier=None, speaker="Bob", date=FAR)
        p = sdk._create_point(
            "statement", "We approved two million for Q3", status="live",
            extractedFrom="https://transcript.example",
            quote="we approved two million for q3",
        )["id"]
        sdk._get_proj()._link_source(p, "https://interview.example")
        _inherit(sdk)
        expected = aggregate_prior(
            [("T2", FRESH, None, 1.0), ("T2", FAR, None, 1.0)], recency_decay=1.0)
        assert _alpha(sdk, p) == pytest.approx(expected[0])
        assert _alpha(sdk, p) > TIER_PRIORS["T2"][0]

        evidence = sdk._provenance(p)["evidence_sources"]
        assert evidence["effective_independent_count"] == 2
        assert evidence["derivative_disclosures"] == []

        # EP posterior with two independent witnesses is strictly higher than
        # the one-source control.
        ctrl = sdk._create_point(
            "statement", "Control single witness", status="live",
            extractedFrom="https://transcript.example")["id"]
        _inherit(sdk)
        assert _ep_mean(sdk, p) > _ep_mean(sdk, ctrl)

    def test_exact_verbatim_span_hash_links_copies(self, sdk):
        _source(sdk, "https://one.example", tier="T2")
        _source(sdk, "https://two.example", tier="T2")
        _source(sdk, "https://third.example", tier="T2")
        quote = "we approved two million for q3"
        # The SAME normalised verbatim span in two separate (uniquely-attributed)
        # points — #2684 span_content_hash identity.
        sdk._create_point(
            "statement", "copy quote A", status="live",
            extractedFrom="https://one.example", quote=quote,
            span_start=0, span_end=len(quote),
        )
        sdk._create_point(
            "statement", "copy quote B", status="live",
            extractedFrom="https://two.example", quote="We approved   two million for Q3",
            span_start=0, span_end=len(quote),
        )
        assert verbatim_span_hash(quote, 0, len(quote)) == verbatim_span_hash(
            "We approved   two million for Q3", 0, len(quote))

        p = sdk._create_point(
            "statement", "Target span claim", status="live",
            extractedFrom="https://one.example")["id"]
        sdk._get_proj()._link_source(p, "https://two.example")
        _inherit(sdk)
        assert _alpha(sdk, p) == pytest.approx(TIER_PRIORS["T2"][0])

        # A third source with a DIFFERENT span hash stays independent.
        sdk._create_point(
            "statement", "distinct quote", status="live",
            extractedFrom="https://third.example", quote="a different sentence",
            span_start=0, span_end=18,
        )
        sdk._get_proj()._link_source(p, "https://third.example")
        _inherit(sdk)
        assert _alpha(sdk, p) > TIER_PRIORS["T2"][0]
        evidence = sdk._provenance(p)["evidence_sources"]
        assert evidence["effective_independent_count"] == 2
        one = next(c for c in evidence["citations"] if c["url"] == "https://one.example")
        assert any(r == "verbatim_span_hash" for cl in evidence["clusters"]
                   if "https://one.example" in cl["members"]
                   for r in cl["link_reasons"]) and one["cluster"] is not None

    def test_email_message_id_chain_links_copies(self, sdk):
        _source(sdk, "https://m1.example", tier="T2", messageId="<orig@mail>")
        _source(sdk, "https://m2.example", tier="T2", inReplyTo="<orig@mail>")
        _source(sdk, "https://m3.example", tier="T2",
                emailReferences=["<orig@mail>", "<root@mail>"])
        p = sdk._create_point(
            "statement", "Email chain claim", status="live",
            extractedFrom="https://m1.example")["id"]
        for u in ("https://m2.example", "https://m3.example"):
            sdk._get_proj()._link_source(p, u)
        _inherit(sdk)
        assert _alpha(sdk, p) == pytest.approx(TIER_PRIORS["T2"][0])
        evidence = sdk._provenance(p)["evidence_sources"]
        assert evidence["effective_independent_count"] == 1
        assert evidence["clusters"][0]["link_reasons"] == ["email_message_id"]


class TestDerivativeDisclosure:
    def test_suspected_derivative_badge_without_collapse(self, sdk):
        # Same speaker + narrow window + same text, NO structural link.
        _source(sdk, "https://notes1.example", tier="T2",
                speaker="Alice", date=FRESH)
        _source(sdk, "https://notes2.example", tier="T2",
                speaker="Alice", date=LATER)
        p = sdk._create_point(
            "statement", "we approved two million for q3", status="live",
            extractedFrom="https://notes1.example",
            quote="we approved two million for q3",
        )["id"]
        sdk._get_proj()._link_source(p, "https://notes2.example")
        _inherit(sdk)

        # NOT silently collapsed (both clusters still count toward the prior)…
        two_source = aggregate_prior(
            [("T2", FRESH, None, 1.0), ("T2", LATER, None, 1.0)], recency_decay=1.0)
        assert _alpha(sdk, p) == pytest.approx(two_source[0])
        assert _alpha(sdk, p) > TIER_PRIORS["T2"][0]

        # …but the unproven overlap IS disclosed with the exact badge.
        evidence = sdk._provenance(p)["evidence_sources"]
        assert evidence["effective_independent_count"] == 2
        assert any(d["badge"] == "possibly derivative — 1 likely origin"
                   for d in evidence["derivative_disclosures"])
        for c in evidence["citations"]:
            assert c.get("derivative_disclosure") == (
                "possibly derivative — 1 likely origin")

        rel = sdk._get_source_reliability("https://notes1.example")
        assert any(d["badge"] == "possibly derivative — 1 likely origin"
                   for d in rel["derivative_disclosure"])

    def test_independent_speakers_get_no_derivative_badge(self, sdk):
        _source(sdk, "https://notes1.example", tier="T2",
                speaker="Alice", date=FRESH)
        _source(sdk, "https://notes2.example", tier="T2",
                speaker="Bob", date=LATER)
        p = sdk._create_point(
            "statement", "we approved two million for q3", status="live",
            extractedFrom="https://notes1.example",
            quote="we approved two million for q3",
        )["id"]
        sdk._get_proj()._link_source(p, "https://notes2.example")
        _inherit(sdk)
        evidence = sdk._provenance(p)["evidence_sources"]
        assert evidence["derivative_disclosures"] == []
        assert sdk._get_source_reliability(
            "https://notes1.example")["derivative_disclosure"] == []


class TestOperationalSourceReliability:
    def test_ad4_operational_kind_baselines_drive_inheritance(self, sdk):
        expected = {
            "meeting_transcript": "T2",
            "meeting_minutes": "T3",
            "meeting_summary": "T4",
        }
        alphas = {}
        means = {}
        for kind, tier in expected.items():
            url = f"https://{kind}.example"
            _source(sdk, url, kind, tier=None, date=FRESH)
            p = sdk._create_point(
                "statement", f"claim from {kind}", status="live",
                extractedFrom=url)["id"]
            _inherit(sdk)
            alphas[kind] = _alpha(sdk, p)
            assert alphas[kind] == pytest.approx(TIER_PRIORS[tier][0])
            rel = sdk._get_source_reliability(url)
            assert rel["components"]["tier"] == tier
            means[kind] = rel["reliability"]
            assert rel["source_dissent"]["resolved_count"] == 0
        assert means["meeting_transcript"] > means["meeting_minutes"] > means["meeting_summary"]

    def test_source_dissent_from_resolved_contradiction_and_calibration(self, sdk):
        _source(sdk, "https://win.example", tier="T3")
        _source(sdk, "https://lose.example", tier="T3")
        a = sdk._create_point("statement", "claim A wins", status="live",
                              extractedFrom="https://win.example")["id"]
        b = sdk._create_point("statement", "claim B loses", status="live",
                              extractedFrom="https://lose.example")["id"]
        sdk._create_operator("NAND", b, [a])
        _inherit(sdk)

        # NAND never changes the prior (#6151).
        assert _alpha(sdk, a) == pytest.approx(TIER_PRIORS["T3"][0])
        assert _alpha(sdk, b) == pytest.approx(TIER_PRIORS["T3"][0])

        # Unresolved contradiction: no resolved counters yet.
        before = sdk._get_source_reliability("https://lose.example")["source_dissent"]
        assert before["resolved_count"] == 0

        # Resolve the contradiction: B invalidated in favour of a replacement.
        c = sdk._create_point("statement", "claim C replacement", status="live",
                              extractedFrom="https://win.example")["id"]
        sdk._invalidate_point(b, corrected_by_id=c)

        lose = sdk._get_source_reliability("https://lose.example")["source_dissent"]
        win = sdk._get_source_reliability("https://win.example")["source_dissent"]
        assert lose["dissent_count"] == 1
        assert lose["support_count"] == 0
        assert lose["resolved_count"] == 1
        assert lose["dissent_rate"] == 1.0
        assert lose["calibration"]["sample_count"] == 1
        assert lose["calibration"]["brier_score"] is not None
        assert lose["calibration_ready"] is False
        assert win["support_count"] == 1
        assert win["dissent_count"] == 0
        assert win["dissent_rate"] == 0.0

        # The prior still never folds the dissent in.
        assert _alpha(sdk, a) == pytest.approx(TIER_PRIORS["T3"][0])
