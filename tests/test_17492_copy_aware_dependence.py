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

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

from tortoise.commit_schema import verbatim_span_hash
from tortoise.sdk import TortoiseSDK
from tortoise.source_credibility import (
    DERIVATIVE_DISCLOSURE_BADGE,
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
def sdk(tmp_path):
    s = TortoiseSDK(str(tmp_path / "test.db"))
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
            ("message_same_id", {"message_id": "<m1@x>"}, {"message_id": "<m1@x>"}),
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

    def test_thread_lineage_is_not_copy_identity(self):
        """§6.1: two independent replies that reference one root stay separate."""
        records = [
            self._rec("https://root.example", message_id="<root@x>",
                      text="root body"),
            self._rec("https://reply1.example", message_id="<r1@x>",
                      in_reply_to="<root@x>", email_references=["<root@x>"],
                      text="reply one body"),
            self._rec("https://reply2.example", message_id="<r2@x>",
                      in_reply_to="<root@x>", email_references=["<root@x>"],
                      text="reply two body"),
        ]
        clusters = build_evidence_clusters(records)
        assert len(clusters) == 3
        # Only an explicit copy signal (same Message-ID) collapses.
        records[1]["message_id"] = "<root@x>"
        clusters = build_evidence_clusters(records)
        assert len(clusters) == 2
        linked = next(c for c in clusters if len(c["members"]) == 2)
        assert linked["members"] == ["https://reply1.example", "https://root.example"]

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
        # The threshold is a configurable policy flag (#12072), not a pinned
        # correctness constant: env override changes readiness.
        monkeypatch = pytest.MonkeyPatch()
        monkeypatch.setenv("TORTOISE_SOURCE_CALIBRATION_MIN_SAMPLES", "2")
        try:
            assert source_dissent(events)["calibration_ready"] is True
        finally:
            monkeypatch.delenv("TORTOISE_SOURCE_CALIBRATION_MIN_SAMPLES")
            monkeypatch.undo()
        assert source_dissent(events)["calibration_ready"] is False
        assert "min_calibration_samples" in source_dissent(events)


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
                messageId="<meet-1@mail>",
                originSourceUrl="https://meet.example/transcript")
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
        by_url = {c["url"]: c for c in evidence["citations"]}
        for leaf in ("https://slack.example/recap", "https://notion.example/summary",
                     "https://mail.example/forward"):
            assert by_url[leaf]["structural_link"] == (
                "copied/derived from https://meet.example/transcript")
        # The origin is never labelled a copy; symmetric links are neutral.
        assert by_url["https://meet.example/transcript"]["structural_link"] is None
        assert by_url["https://crm.example/note"]["structural_link"].startswith(
            "same evidence cluster as")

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
        from urllib.parse import urlparse

        one = next(
            c for c in evidence["citations"]
            if urlparse(c["url"]).hostname == "one.example")
        assert any(r == "verbatim_span_hash" for cl in evidence["clusters"]
                   if any(urlparse(m).hostname == "one.example"
                          for m in cl["members"])
                   for r in cl["link_reasons"]) and one["cluster"] is not None

    def test_email_message_id_chain_links_copies(self, sdk):
        _source(sdk, "https://m1.example", tier="T2", messageId="<orig@mail>")
        # In-Reply-To alone is thread lineage, not copy identity.
        _source(sdk, "https://m2.example", tier="T2", inReplyTo="<orig@mail>")
        # Forwarded copy preserving the original Message-ID IS a copy.
        _source(sdk, "https://m3.example", tier="T2", messageId="<orig@mail>")
        # A different message that only references the root is independent.
        _source(sdk, "https://m4.example", tier="T2", messageId="<reply@mail>",
                emailReferences=["<orig@mail>"])
        p = sdk._create_point(
            "statement", "Email chain claim", status="live",
            extractedFrom="https://m1.example")["id"]
        for u in ("https://m2.example", "https://m3.example", "https://m4.example"):
            sdk._get_proj()._link_source(p, u)
        _inherit(sdk)
        # {m1, m3} = ONE cluster; m2 and m4 are separate -> three T2 clusters.
        expected = aggregate_prior(
            [("T2", FRESH, None, 1.0)] * 3, recency_decay=1.0)
        assert _alpha(sdk, p) == pytest.approx(expected[0])
        evidence = sdk._provenance(p)["evidence_sources"]
        assert evidence["effective_independent_count"] == 3
        by_url = {c["url"]: c for c in evidence["citations"]}
        assert by_url["https://m1.example"]["cluster"] == by_url["https://m3.example"]["cluster"]
        assert by_url["https://m2.example"]["cluster"] != by_url["https://m1.example"]["cluster"]
        assert by_url["https://m4.example"]["cluster"] != by_url["https://m1.example"]["cluster"]
        reasons = {r for cl in evidence["clusters"] for r in cl["link_reasons"]}
        assert "email_message_id" in reasons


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
        assert lose["events"][0]["confidence"] == pytest.approx(2 / 3)
        assert lose["calibration"]["brier_score"] == pytest.approx(4 / 9)
        assert lose["calibration_ready"] is False
        assert win["support_count"] == 1
        assert win["dissent_count"] == 0
        assert win["dissent_rate"] == 0.0

        # The prior still never folds the dissent in.
        assert _alpha(sdk, a) == pytest.approx(TIER_PRIORS["T3"][0])

    def test_source_dissent_ignores_operator_only_provenance(self, sdk):
        url = "https://operator.example"
        _source(sdk, url)
        a = sdk._create_point("statement", "claim A", status="live")["id"]
        b = sdk._create_point("statement", "claim B", status="live")["id"]
        op = sdk._create_operator("NAND", b, [a])["id"]
        sdk._get_proj()._link_source(op, url)

        replacement = sdk._create_point("statement", "claim C", status="live")["id"]
        sdk._invalidate_point(b, corrected_by_id=replacement)

        report = sdk._source_dissent_report(url)
        assert report["support_count"] == 0
        assert report["dissent_count"] == 0
        assert report["resolved_count"] == 0

    def test_source_dissent_ignores_op_type_only_operator(self, sdk):
        winner, loser = "https://hybrid-win.example", "https://hybrid-lose.example"
        _source(sdk, winner, tier="T3")
        _source(sdk, loser, tier="T3")
        a = sdk._create_point(
            "statement", "claim A", status="live", extractedFrom=winner)["id"]
        b = sdk._create_point("statement", "claim B", status="live", extractedFrom=loser)["id"]
        op = sdk._create_operator("NAND", b, [a])["id"]
        sdk.update_knowledge(op, is_operator=False)  # op_type NAND remains
        replacement = sdk._create_point(
            "statement", "claim C", status="live", extractedFrom=winner)["id"]
        sdk._invalidate_point(b, corrected_by_id=replacement)

        lose = sdk._source_dissent_report(loser)
        assert lose["dissent_count"] == 1
        assert lose["events"][0]["counterpart_id"] == a
        assert sdk._source_dissent_report(winner)["support_count"] == 1

    def test_source_dissent_position_ending_keeps_intact_posterior(self, sdk):
        winner, loser = "https://pos-win.example", "https://pos-lose.example"
        _source(sdk, winner, tier="T3")
        _source(sdk, loser, tier="T3")
        a = sdk._create_point(
            "statement", "claim A", status="live", extractedFrom=winner)["id"]
        b = sdk._create_point(
            "statement", "claim B", status="live", extractedFrom=loser)["id"]
        sdk.link_entities("NAND", b, a)
        _inherit(sdk)
        sdk._get_proj().g.query(
            "MATCH (p:Point {id:$id}) SET p.posterior_alpha=4.0, p.posterior_beta=1.0",
            params={"id": b},
        )
        sdk.update_knowledge(b, isClosed=True)

        lose = sdk._source_dissent_report(loser)
        assert lose["dissent_count"] == 1
        assert lose["events"][0]["confidence"] == pytest.approx(0.8)

    def test_source_dissent_direct_nand_non_point_counterpart(self, sdk):
        url = "https://object-win.example"
        _source(sdk, url, tier="T3")
        a = sdk._create_point(
            "statement", "claim A", status="live", extractedFrom=url)["id"]
        obj = sdk._create_object("Thing", {"name": "thing-17492"})["id"]
        sdk.link_entities("NAND", a, obj)
        _inherit(sdk)
        sdk.update_knowledge(obj, isClosed=True)

        report = sdk._source_dissent_report(url)
        assert report["support_count"] == 1
        assert report["events"][0]["counterpart_id"] == obj
        assert report["events"][0]["confidence"] == pytest.approx(2 / 3)

    @pytest.mark.parametrize("ending", [{"isClosed": True}, {"pipelineSlot": "terminal"}])
    def test_source_dissent_direct_nand_position_resolution(self, sdk, ending):
        winner, loser = "https://direct-win.example", "https://direct-lose.example"
        _source(sdk, winner, tier="T3")
        _source(sdk, loser, tier="T3")
        a = sdk._create_point("statement", "claim A", status="live", extractedFrom=winner)["id"]
        b = sdk._create_point("statement", "claim B", status="live", extractedFrom=loser)["id"]
        sdk.link_entities("NAND", b, a)
        _inherit(sdk)
        sdk._get_proj().g.query(
            "MATCH (p:Point {id:$id}) SET p.posterior_alpha=9.0, p.posterior_beta=1.0",
            params={"id": a},
        )
        assert sdk._source_dissent_report(loser)["resolved_count"] == 0

        sdk.update_knowledge(b, **ending)
        lose = sdk._source_dissent_report(loser)
        win = sdk._source_dissent_report(winner)
        assert lose["dissent_count"] == 1
        assert lose["events"][0]["confidence"] == pytest.approx(2 / 3)
        assert win["support_count"] == 1
        assert win["events"][0]["confidence"] == pytest.approx(0.9)
        assert win["calibration"]["brier_score"] == pytest.approx(0.01)

        # A second representation of the same contradiction is still one outcome.
        sdk._create_operator("NAND", b, [a])
        assert sdk._source_dissent_report(loser)["resolved_count"] == 1
        sdk.update_knowledge(a, **ending)
        assert sdk._source_dissent_report(loser)["resolved_count"] == 0


class TestReviewRegressions:
    def test_neutral_origin_bridges_tiered_copies(self, sdk):
        """Review P1: structural connectivity passes through a neutral origin.

        Copy1 points at the neutral origin's URL; copy2 shares the neutral
        origin's originEventId; only the neutral record itself carries both
        keys. No derivation edge is involved, so this isolates the neutral-record
        recording fix from the derivation-component bridge.
        """
        sdk.register_source("https://origin-neutral.example", "document",
                            originEventId="evt-bridge")
        _source(sdk, "https://copy1.example", tier="T4",
                originSourceUrl="https://origin-neutral.example")
        _source(sdk, "https://copy2.example", tier="T4", originEventId="evt-bridge")
        p = sdk._create_point(
            "statement", "Bridged claim", status="live",
            extractedFrom="https://copy1.example")["id"]
        sdk._get_proj()._link_source(p, "https://origin-neutral.example")
        sdk._get_proj()._link_source(p, "https://copy2.example")
        _inherit(sdk)
        assert _alpha(sdk, p) == pytest.approx(TIER_PRIORS["T4"][0])
        evidence = sdk._provenance(p)["evidence_sources"]
        assert evidence["effective_independent_count"] == 1

    def test_effective_count_excludes_neutral_citation(self, sdk):
        _source(sdk, "https://tiered.example", tier="T2")
        _source(sdk, "https://neutral.example", tier=None)
        p = sdk._create_point(
            "statement", "Tiered plus neutral", status="live",
            extractedFrom="https://tiered.example")["id"]
        sdk._get_proj()._link_source(p, "https://neutral.example")
        _inherit(sdk)
        evidence = sdk._provenance(p)["evidence_sources"]
        assert evidence["effective_independent_count"] == 1
        assert len(evidence["citations"]) == 2

    def test_derivative_text_prefers_claim_quote_over_source_summary(self, sdk):
        # Two DIFFERENT source summaries (low overlap), ONE shared claim quote.
        # Summary-first would yield no disclosure; quote-first must yield one.
        _source(sdk, "https://s1.example", tier="T2", speaker="Alice",
                date=FRESH, summary="weekly pipeline status update")
        _source(sdk, "https://s2.example", tier="T2", speaker="Alice",
                date=LATER, summary="quarterly budget review notes")
        p = sdk._create_point(
            "statement", "we approved two million for q3", status="live",
            extractedFrom="https://s1.example",
            quote="we approved two million for q3",
        )["id"]
        sdk._get_proj()._link_source(p, "https://s2.example")
        _inherit(sdk)
        evidence = sdk._provenance(p)["evidence_sources"]
        assert evidence["derivative_disclosures"], (
            "the claim quote (not a differing source summary) must drive overlap")

    def test_visibility_scoped_source_reliability_and_provenance_omit_extras(self, sdk):
        from tortoise.ep_visibility import ep_visibility_scope

        _source(sdk, "https://visible.example", tier="T2")
        _source(sdk, "https://hidden.example", tier="T2")
        p = sdk._create_point(
            "statement", "Visible claim", status="live",
            extractedFrom="https://visible.example")["id"]
        sdk._get_proj()._link_source(p, "https://hidden.example")
        with ep_visibility_scope({p, "https://visible.example"}):
            rel = sdk._get_source_reliability("https://visible.example")
            prov = sdk._provenance(p)
        assert "source_dissent" not in rel
        assert "derivative_disclosure" not in rel
        assert "evidence_sources" not in prov
        assert "hidden.example" not in repr((rel, prov))


class TestReviewCycle2Regressions:
    def test_session_references_two_independent_docs_does_not_collapse(self, sdk):
        """Review P1: Source→Source `references` is delivery lineage, not copy identity."""
        _source(sdk, "https://doc-a.example", tier="T1")
        _source(sdk, "https://doc-b.example", tier="T1")
        sdk.register_source("session:carrier", "agentSession")
        sdk._get_proj().g.query(
            "MATCH (sess:Source {url:'session:carrier'}), "
            "(a:Source {url:'https://doc-a.example'}), "
            "(b:Source {url:'https://doc-b.example'}) "
            "CREATE (sess)-[:references]->(a) CREATE (sess)-[:references]->(b)",
        )
        p = sdk._create_point(
            "statement", "Two independent docs", status="live",
            extractedFrom="https://doc-a.example")["id"]
        sdk._get_proj()._link_source(p, "https://doc-b.example")
        sdk._get_proj()._link_source(p, "session:carrier")
        _inherit(sdk)
        expected = aggregate_prior(
            [("T1", FRESH, None, 1.0), ("T1", FRESH, None, 1.0)], recency_decay=1.0)
        assert _alpha(sdk, p) == pytest.approx(expected[0])
        evidence = sdk._provenance(p)["evidence_sources"]
        assert evidence["effective_independent_count"] == 2

    def test_unattached_derivation_origin_bridges_copies(self, sdk):
        """Review P2: copies linked through an uncited derivation origin collapse."""
        _source(sdk, "https://unattached-origin.example", tier=None)
        _source(sdk, "https://copy-a.example", tier="T4")
        _source(sdk, "https://copy-b.example", tier="T4")
        sdk._get_proj().g.query(
            "MATCH (o:Source {url:$o}), (a:Source {url:$a}), (b:Source {url:$b}) "
            "CREATE (a)-[:wasDerivedFrom]->(o) CREATE (b)-[:wasDerivedFrom]->(o)",
            params={"o": "https://unattached-origin.example",
                    "a": "https://copy-a.example",
                    "b": "https://copy-b.example"},
        )
        p = sdk._create_point(
            "statement", "Copies via uncited origin", status="live",
            extractedFrom="https://copy-a.example")["id"]
        sdk._get_proj()._link_source(p, "https://copy-b.example")
        _inherit(sdk)
        assert _alpha(sdk, p) == pytest.approx(TIER_PRIORS["T4"][0])
        evidence = sdk._provenance(p)["evidence_sources"]
        assert evidence["effective_independent_count"] == 1


class TestReviewCycle3Regressions:
    def test_three_copy_bridge_collapses_any_attached_subset(self, sdk):
        """Review P1: a Point citing only the outer copies A,C (middle B is
        attached to a different Point) must still collapse via the shared
        derivation component."""
        _source(sdk, "https://origin.example", tier=None)
        for url in ("https://copy-a.example", "https://copy-b.example",
                    "https://copy-c.example"):
            _source(sdk, url, tier="T4")
            sdk._get_proj().g.query(
                "MATCH (c:Source {url:$c}), (o:Source {url:$o}) "
                "CREATE (c)-[:wasDerivedFrom]->(o)",
                params={"c": url, "o": "https://origin.example"},
            )
        # B is attached to a different claim, not the target point.
        other = sdk._create_point(
            "statement", "Other claim citing B", status="live",
            extractedFrom="https://copy-b.example")["id"]
        p = sdk._create_point(
            "statement", "Target citing outer copies only", status="live",
            extractedFrom="https://copy-a.example")["id"]
        sdk._get_proj()._link_source(p, "https://copy-c.example")
        _inherit(sdk)
        assert _alpha(sdk, p) == pytest.approx(TIER_PRIORS["T4"][0])
        evidence = sdk._provenance(p)["evidence_sources"]
        assert evidence["effective_independent_count"] == 1
        assert _alpha(sdk, other) == pytest.approx(TIER_PRIORS["T4"][0])


class TestReviewCycle4Regressions:
    def test_derivation_walk_bounds_are_configurable_and_enforced(self, sdk, monkeypatch):
        """Review P3: the derivation bridge walk is hop/node bounded."""
        import tortoise.sdk as sdk_mod

        _source(sdk, "https://origin.example", tier=None)
        _source(sdk, "https://mid.example", tier=None)
        _source(sdk, "https://copy-a.example", tier="T4")
        _source(sdk, "https://copy-c.example", tier="T4")
        sdk._get_proj().g.query(
            "MATCH (o:Source {url:$o}), (m:Source {url:$m}), "
            "(a:Source {url:$a}), (c:Source {url:$c}) "
            "CREATE (a)-[:wasDerivedFrom]->(m) CREATE (m)-[:wasDerivedFrom]->(o) "
            "CREATE (c)-[:wasDerivedFrom]->(o)",
            params={"o": "https://origin.example", "m": "https://mid.example",
                    "a": "https://copy-a.example", "c": "https://copy-c.example"},
        )
        p = sdk._create_point(
            "statement", "Hop-bounded bridge", status="live",
            extractedFrom="https://copy-a.example")["id"]
        sdk._get_proj()._link_source(p, "https://copy-c.example")
        _inherit(sdk)
        assert _alpha(sdk, p) == pytest.approx(TIER_PRIORS["T4"][0])

        # Shrink the hop bound: A->mid->origin <-C needs 2 hops, so 1 keeps
        # them separate; the node cap also suppresses bridging.
        monkeypatch.setattr(sdk_mod, "_SOURCE_DERIVATION_MAX_HOPS", 1)
        sdk._apply_source_inheritance(
            recency_decay=1.0, recompute_interval=0, point_ids=[p])
        assert _alpha(sdk, p) > TIER_PRIORS["T4"][0]

        monkeypatch.setattr(sdk_mod, "_SOURCE_DERIVATION_MAX_HOPS", 3)
        monkeypatch.setattr(sdk_mod, "_SOURCE_DERIVATION_MAX_NODES", 1)
        sdk._apply_source_inheritance(
            recency_decay=1.0, recompute_interval=0, point_ids=[p])
        assert _alpha(sdk, p) > TIER_PRIORS["T4"][0]
