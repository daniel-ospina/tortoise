"""#17490 — retrospective cross-source reconciliation + FTS/pgvector authored seed."""
from __future__ import annotations

import json
import math
import os
import sys
import time
from unittest.mock import Mock

import pytest

os.environ.setdefault("TORTOISE_SECRET_PEPPER", "test-static-pepper")
os.environ.setdefault("RATE_LIMIT_DISABLED", "1")

import tortoise.dedup_service as dedup_service
import tortoise.embeddings as embeddings_mod
import tortoise.memory_consolidation as mc
import tortoise.record_lexical as record_lexical
import tortoise.record_vector as record_vector
from tortoise.memory_consolidation import (
    RECONCILIATION_CLARIFY_KIND,
    ConsolidationBudget,
    list_clarify_queue,
    run_consolidation_cycle,
    run_retrospective_reconciliation,
)
from tortoise.sdk import TortoiseSDK


def _open_sdk(tmp_path, name="t17490"):
    return TortoiseSDK(str(tmp_path / f"{name}.db"), namespace=name)


def _add_point(
    sdk: TortoiseSDK,
    content: str,
    source_url: str,
    *,
    confidence: float = 0.5,
    about: list[str] | None = None,
) -> str:
    pid = sdk.create_entity(
        "point",
        content,
        pointKind="statement",
        confidence=confidence,
        extractedFrom=source_url,
        props={"dedup": False},
    )["node"]["id"]
    for ent in about or ():
        sdk.link_entities("aboutObject", pid, ent)
    return pid


def _nand_pairs(sdk: TortoiseSDK, ids: list[str]) -> set[frozenset[str]]:
    rows = sdk._get_proj().g.ro_query(
        "MATCH (op:Point)-[:NAND]->(a:Point), (op)-[:NAND]->(b:Point) "
        "WHERE a.id IN $ids AND b.id IN $ids AND a.id <> b.id "
        "RETURN DISTINCT a.id, b.id",
        params={"ids": ids},
    ).result_set
    return {frozenset((str(a), str(b))) for a, b in rows if a and b}


def test_retrospective_cross_source_reconciliation_over_500_points(tmp_path):
    sdk = _open_sdk(tmp_path, "t17490_big")
    try:
        src_gh = "https://github.test/issues/17490"
        src_meet = "https://meetings.test/17490"
        src_doc = "https://docs.test/17490"
        for url, kind in (
            (src_gh, "github_issue"),
            (src_meet, "meeting_transcript"),
            (src_doc, "document"),
        ):
            sdk.register_source(url, kind)
        sources = [src_gh, src_meet, src_doc]

        # ── 500+ noise Points (all decoded from 3 distinct sources) ─────────
        for i in range(505):
            # Unique alpha-only blocker token so noise never forms planted pairs.
            n = i
            letters = []
            while True:
                letters.append(chr(ord("a") + (n % 26)))
                n //= 26
                if n == 0:
                    break
            uniq = "".join(reversed(letters))
            sdk.create_entity(
                "point",
                f"Record {uniq} covers unrelated observation {uniq}.",
                pointKind="statement",
                extractedFrom=sources[i % 3],
                props={"dedup": False},
            )

        # Entity anchors: low-impact non-spine notes + three Spine products.
        note_a = sdk.create_entity(
            "object", "Zephyr Telemetry"
        )["node"]["id"]
        pipelines = sdk.create_entity("object", "Pipelines")["node"]["id"]
        note_b = sdk.create_entity(
            "object", "Orbit Rollout"
        )["node"]["id"]
        spine_1 = sdk.create_entity(
            "object", "Helio Billing Platform", objectKind="product"
        )["node"]["id"]
        spine_2 = sdk.create_entity(
            "object", "Vega Analytics Suite", objectKind="product"
        )["node"]["id"]
        spine_3 = sdk.create_entity(
            "object", "Lumen Billing Console", objectKind="product"
        )["node"]["id"]

        # ── 5 planted cross-source contradictions (2 low, 3 high impact) ────
        contradiction_pairs: list[frozenset[str]] = []
        low_pairs: list[frozenset[str]] = []
        high_pairs: list[frozenset[str]] = []

        def _contra(a_text, b_text, ent, source_a, source_b, *, high, scope=None):
            about = [ent, scope] if scope else [ent]
            a = _add_point(sdk, a_text, source_a, about=about)
            b = _add_point(sdk, b_text, source_b, about=about)
            pair = frozenset((a, b))
            contradiction_pairs.append(pair)
            (high_pairs if high else low_pairs).append(pair)

        _contra(
            "Zephyr telemetry latency records 200 milliseconds for all pipelines.",
            "Zephyr telemetry latency records 500 milliseconds for all pipelines.",
            note_a, src_gh, src_meet, high=False, scope=pipelines,
        )
        _contra(
            "Orbit rollout workflow runs nightly on weekdays.",
            "Orbit rollout workflow does not run nightly on weekdays.",
            note_b, src_meet, src_doc, high=False,
        )
        _contra(
            "Helio Billing Platform retains invoices for 30 days.",
            "Helio Billing Platform retains invoices for 90 days.",
            spine_1, src_gh, src_doc, high=True,
        )
        _contra(
            "Vega Analytics Suite supports SAML single sign-on.",
            "Vega Analytics Suite does not support SAML single sign-on.",
            spine_2, src_meet, src_gh, high=True,
        )
        _contra(
            "Lumen Billing Console API rate limit is 100 requests per minute.",
            "Lumen Billing Console API rate limit is 500 requests per minute.",
            spine_3, src_doc, src_meet, high=True,
        )

        # ── 5 cross-source paraphrases/duplicates (dedup=False at seed) ─────
        duplicate_pairs: list[frozenset[str]] = []
        for a_text, b_text, sa, sb in (
            (
                "The weekly finance close completes every Friday afternoon.",
                "The weekly finance close completes every Friday afternoon.",
                src_gh, src_meet,
            ),
            (
                "Quarterly security audits run in January.",
                "quarterly security audits run in January.",
                src_doc, src_gh,
            ),
            (
                "Our goal is to reach 40 restaurant accounts by December.",
                "We are still chasing the same number as at the start of the year, "
                "forty restaurant accounts by the end of December.",
                src_meet, src_doc,
            ),
            (
                "We currently hold 18 restaurant accounts, so we need 22 more.",
                "We hold eighteen today, so twenty-two are outstanding.",
                src_gh, src_doc,
            ),
            (
                "ColdPath Logistics offers a 9pm cutoff and a validated cold-chain "
                "certificate.",
                "ColdPath Logistics offers a 9pm cutoff that meets the cold-chain "
                "certificate requirement.",
                src_doc, src_meet,
            ),
        ):
            a = _add_point(sdk, a_text, sa)
            b = _add_point(sdk, b_text, sb)
            duplicate_pairs.append(frozenset((a, b)))

        # ── 5 non-contradicting updates on DIFFERENT attributes ─────────────
        non_conflict_pairs: list[frozenset[str]] = []
        for a_text, b_text, ent in (
            (
                "Helio Billing Platform monthly price is 99 dollars per workspace.",
                "Helio Billing Platform headquarters is located in Austin Texas.",
                spine_1,
            ),
            (
                "Helio Billing Platform onboarding covers invoice imports.",
                "Helio Billing Platform support operates around the clock.",
                spine_1,
            ),
            (
                "Vega Analytics Suite database is hosted in Frankfurt.",
                "Vega Analytics Suite sales team reports to Maya.",
                spine_2,
            ),
            (
                "Vega Analytics Suite exports dashboards as CSV files.",
                "Vega Analytics Suite billing contact is accounts payable.",
                spine_2,
            ),
            (
                "Lumen Billing Console ships desktop clients for macOS.",
                "Lumen Billing Console pricing page lists annual plans.",
                spine_3,
            ),
        ):
            a = _add_point(sdk, a_text, src_gh, about=[ent])
            b = _add_point(sdk, b_text, src_doc, about=[ent])
            non_conflict_pairs.append(frozenset((a, b)))

        all_ids = [
            str(r[0])
            for r in sdk._get_proj().g.ro_query(
                "MATCH (p:Point) RETURN p.id"
            ).result_set
            if r and r[0]
        ]
        assert len(all_ids) >= 530, len(all_ids)

        res = run_consolidation_cycle(sdk)
        rec = res["reconciliation"]
        assert rec["scanned_points"] >= 530
        assert rec["backend"] == "embedded_blocking"
        assert rec["contradictions_found"] >= 5
        assert res["contradictions_found"] == rec["contradictions_found"]
        assert res["nands_written"] >= 2
        assert res["nands_clarified"] >= 3
        assert res["duplicates_found"] >= 5
        assert res["duplicates_folded"] >= 5

        # Cross-source dedup folding attached sources to the survivor and
        # marked the folded duplicate non-destructively (never hard-deleted).
        proj = sdk._get_proj()
        written_folds = [f for f in rec["folds"] if f.get("written")]
        assert len(written_folds) >= 5
        for fold in written_folds:
            assert fold["survivor_id"] != fold["folded_id"]
            rows = proj.g.ro_query(
                "MATCH (p:Point {id: $pid})-[:extractedFrom]->(s:Source) "
                "RETURN DISTINCT s.url",
                params={"pid": fold["folded_id"]},
            ).result_set
            assert rows  # folded node preserved (no destructive delete)
            rev = proj.g.ro_query(
                "MATCH (p:Point {id: $pid}) RETURN p.dedup_reviewed",
                params={"pid": fold["folded_id"]},
            ).result_set
            assert rev and rev[0][0] == "merge"
        survivor_sources = {
            str(r[0])
            for r in proj.g.ro_query(
                "MATCH (p:Point {id: $pid})-[:extractedFrom]->(s:Source) "
                "RETURN DISTINCT s.url",
                params={"pid": written_folds[0]["survivor_id"]},
            ).result_set
            if r and r[0]
        }
        assert len(survivor_sources) >= 2, survivor_sources

        # False-NAND guard: every written or clarified conflict pair is a
        # planted contradiction; none of the different-attribute updates or
        # duplicates is a NAND.
        conflict_pairs_acted: list[frozenset[str]] = []
        for assess in rec["assessments"]:
            if assess.get("verdict") == "contradiction" and assess.get("action") in (
                "nand_written",
                "clarify",
                "clarify_planned",
            ):
                conflict_pairs_acted.append(
                    frozenset((assess["claim_a_id"], assess["claim_b_id"]))
                )
        for pair in non_conflict_pairs:
            assert pair not in conflict_pairs_acted
        for pair in duplicate_pairs:
            assert pair not in conflict_pairs_acted
        nand_pairs = _nand_pairs(sdk, all_ids)
        assert nand_pairs, "low-impact deterministic contradictions should write NAND"
        planted_contradictions = set(contradiction_pairs)
        for pair in nand_pairs:
            assert pair in planted_contradictions, (
                f"false NAND emitted on non-planted pair {sorted(pair)}"
            )

        # D7: high-impact conflicts are routed to the VOI-ranked Clarify queue
        # (default fatigue cap 5), with both sources visible and actionable.
        conflict_items = [
            it for it in rec["clarify_items"]
            if it.get("kind") == RECONCILIATION_CLARIFY_KIND
        ]
        assert len(conflict_items) >= 3
        for item in conflict_items:
            assert len(item["entity_ids"]) == 2
            assert item["source_ids"]
            assert item["payload"]["relation"] == "NAND"
            assert item["voi_score"] > 0.0
        queued = list_clarify_queue(sdk, limit=50)
        ids = {it["id"] for it in queued["items"]}
        assert {it["id"] for it in conflict_items}.issubset(ids)
        default_view = list_clarify_queue(sdk)
        assert default_view["fatigue_cap"] == 5
        assert default_view["count"] <= 5
    finally:
        sdk.close()


def test_incremental_pass_scans_only_dirty_and_skips_unchanged_second_run(tmp_path):
    sdk = _open_sdk(tmp_path, "t17490_inc")
    try:
        s1 = "https://github.test/inc/1"
        s2 = "https://meeting.test/inc/2"
        sdk.register_source(s1, "github_issue")
        sdk.register_source(s2, "meeting_transcript")
        a = _add_point(
            sdk, "Kestrel queue depth limit is 100 messages per minute.", s1
        )
        b = _add_point(
            sdk, "Kestrel queue depth limit is 250 messages per minute.", s2
        )
        res1 = run_consolidation_cycle(sdk)
        assert res1["contradictions_found"] >= 1
        assert res1["nands_written"] >= 1
        assert _nand_pairs(sdk, [a, b])

        res2 = run_consolidation_cycle(sdk)
        rec2 = res2["reconciliation"]
        assert rec2["mode"] == "incremental"
        assert rec2["dirty_points"] == 0
        assert rec2["candidate_pairs"] == 0

        # A newly arrived dirty point (new source) re-enters incrementally.
        c = _add_point(
            sdk, "Kestrel queue depth limit is 400 messages per minute.",
            "https://docs.test/inc/3",
        )
        res3 = run_consolidation_cycle(sdk)
        rec3 = res3["reconciliation"]
        assert rec3["mode"] == "incremental"
        assert rec3["dirty_points"] >= 1
        assert rec3["candidate_pairs"] >= 1
        assert any(
            c in (assess.get("claim_a_id"), assess.get("claim_b_id"))
            for assess in rec3["assessments"]
        ), rec3
    finally:
        sdk.close()


def test_authored_candidate_window_seeds_from_record_fts_and_pgvector(
    tmp_path, monkeypatch
):
    sdk = _open_sdk(tmp_path, "t17490_seed")
    try:
        s1 = "https://docs.test/seed/prior"
        s2 = "https://docs.test/seed/new"
        sdk.register_source(s1, "document")
        sdk.register_source(s2, "document")
        prior_text = "Our goal is to reach 40 restaurant accounts by December."
        old_prior = sdk.create_entity(
            "point", prior_text, pointKind="statement", extractedFrom=s1
        )["node"]["id"]
        paraphrase = (
            "We are still chasing the same number as at the start of the year, "
            "forty restaurant accounts by the end of December."
        )
        # Fill the entire graph window with higher lexical scores, all wrong values.
        monkeypatch.setattr(dedup_service, "CLAIM_CANDIDATE_BUDGET", 2)
        for i in range(17):
            _add_point(sdk, paraphrase.replace("forty", str(100 + i)), s1)
        assert dedup_service.record_claim_seed_ids(sdk, content=prior_text) == []

        calls: list[tuple] = []

        def lexical(scope, kind, query, limit, **kwargs):
            calls.append(("fts", query))
            return [(old_prior, 0.9)] if query == paraphrase else []

        def embed(query):
            calls.append(("embed", query))
            return [0.1, 0.2] if query == paraphrase else [0.0, 0.0]

        def vector(scope, kind, query, limit, **kwargs):
            calls.append(("vector", query))
            return [(old_prior, 0.1, None)] if query == [0.1, 0.2] else []

        monkeypatch.setattr(
            dedup_service, "_record_claim_seed_target",
            lambda _sdk: (object(), "postgresql://stub/record"),
        )
        monkeypatch.setattr(record_lexical, "text_search", lexical)
        monkeypatch.setattr(record_vector, "vector_search", vector)
        monkeypatch.setattr(embeddings_mod, "embedding_is_warm", lambda: True)
        monkeypatch.setattr(embeddings_mod, "compute_embedding", embed)
        res = sdk.create_entity(
            "point", paraphrase, pointKind="statement", extractedFrom=s2
        )
        assert {query for leg, query in calls if leg == "fts"} == {paraphrase}
        assert {query for leg, query in calls if leg == "embed"} == {paraphrase}
        assert {tuple(vec) for leg, vec in calls if leg == "vector"} == {(0.1, 0.2)}
        assert res["node"]["id"] == old_prior
        assert res.get("folded_into") == old_prior
        rows = sdk._get_proj().g.ro_query(
            "MATCH (p:Point {id: $pid})-[:extractedFrom]->(s:Source) "
            "RETURN DISTINCT s.url",
            params={"pid": old_prior},
        ).result_set
        assert s2 in {str(r[0]) for r in rows if r and r[0]}
    finally:
        sdk.close()


def test_embedded_fallback_reconciliation_has_no_postgres_requirement(tmp_path):
    sdk = _open_sdk(tmp_path, "t17490_fallback")
    try:
        s1 = "https://github.test/fb/1"
        s2 = "https://meeting.test/fb/2"
        sdk.register_source(s1, "github_issue")
        sdk.register_source(s2, "meeting_transcript")
        a = _add_point(sdk, "Pine API timeout is 10 seconds.", s1)
        b = _add_point(sdk, "Pine API timeout is 30 seconds.", s2)
        rec = run_retrospective_reconciliation(
            sdk, budget=ConsolidationBudget(max_nodes=50)
        )
        assert rec["backend"] == "embedded_blocking"
        assert rec["contradictions_found"] == 1
        assert rec["nands_written"] == 1
        assert _nand_pairs(sdk, [a, b])
    finally:
        sdk.close()


def test_capped_conflicts_defer_watermark_and_legacy_max_nodes_does_not_truncate(tmp_path):
    sdk = _open_sdk(tmp_path, "t17490_caps")
    try:
        s1 = "https://github.test/cap/1"
        s2 = "https://meeting.test/cap/2"
        sdk.register_source(s1, "github_issue")
        sdk.register_source(s2, "meeting_transcript")
        a1 = _add_point(sdk, "Kestrel queue depth limit is 100 messages per minute.", s1)
        b1 = _add_point(sdk, "Kestrel queue depth limit is 250 messages per minute.", s2)
        a2 = _add_point(sdk, "Osprey queue depth limit is 10 messages per minute.", s2)
        b2 = _add_point(sdk, "Osprey queue depth limit is 20 messages per minute.", s1)

        # Legacy max_nodes=1 must not truncate the retrospective pass; a
        # max_proposals=1 cap must not advance the watermark past unprocessed
        # conflicts.
        tight = ConsolidationBudget(max_nodes=1, max_proposals=1)
        r1 = run_consolidation_cycle(sdk, budget=tight)
        rec1 = r1["reconciliation"]
        assert rec1["scanned_points"] >= 4
        assert rec1["dirty_points"] >= 2
        assert r1["contradictions_found"] >= 2
        assert r1["nands_written"] == 1
        assert rec1["budget_capped"] is True

        # The deferred watermark lets the next cycle process the dropped pair.
        r2 = run_consolidation_cycle(sdk, budget=ConsolidationBudget(max_nodes=1))
        assert r2["contradictions_found"] >= 1
        nand_pairs = _nand_pairs(sdk, [a1, b1, a2, b2])
        assert frozenset((a1, b1)) in nand_pairs
        assert frozenset((a2, b2)) in nand_pairs
    finally:
        sdk.close()


def test_dirty_point_budget_still_blocks_against_full_live_index(tmp_path):
    sdk = _open_sdk(tmp_path, "t17490_dirtycap")
    try:
        s1 = "https://github.test/dcap/1"
        s2 = "https://meeting.test/dcap/2"
        sdk.register_source(s1, "github_issue")
        sdk.register_source(s2, "meeting_transcript")
        a = _add_point(sdk, "Pine queue depth limit is 10 messages per minute.", s1)
        b = _add_point(sdk, "Pine queue depth limit is 99 messages per minute.", s2)
        rec = run_retrospective_reconciliation(
            sdk, budget=ConsolidationBudget(max_reconciliation_points=1)
        )
        assert rec["scanned_points"] >= 2
        assert rec["dirty_points"] == 1
        assert rec["dirty_points_truncated"] is True
        assert rec["contradictions_found"] >= 1
        assert _nand_pairs(sdk, [a, b]) == {frozenset((a, b))}
    finally:
        sdk.close()


def test_pair_cap_progresses_past_resolved_nand_pairs(tmp_path):
    sdk = _open_sdk(tmp_path, "t17490_paircap")
    try:
        s1 = "https://github.test/pc/1"
        s2 = "https://meeting.test/pc/2"
        sdk.register_source(s1, "github_issue")
        sdk.register_source(s2, "meeting_transcript")
        a1 = _add_point(sdk, "Kestrel retention keeps records for 30 days.", s1)
        b1 = _add_point(sdk, "Kestrel retention keeps records for 90 days.", s2)
        a2 = _add_point(sdk, "Osprey retention keeps records for 10 days.", s1)
        b2 = _add_point(sdk, "Osprey retention keeps records for 20 days.", s2)
        budget = ConsolidationBudget(max_reconciliation_pairs=1)
        r1 = run_retrospective_reconciliation(sdk, budget=budget)
        assert r1["pairs_truncated"] is True
        assert r1["nands_written"] == 1
        r2 = run_retrospective_reconciliation(sdk, budget=budget)
        assert r2["nands_written"] == 1
        assert _nand_pairs(sdk, [a1, b1, a2, b2]) == {
            frozenset((a1, b1)),
            frozenset((a2, b2)),
        }
    finally:
        sdk.close()


def test_option_phrased_pair_is_not_a_contradiction():
    from tortoise.memory_consolidation import _classify_reconciliation_pair

    v = _classify_reconciliation_pair(
        {"content": "We could retain invoices for 30 days."},
        {"content": "We could retain invoices for 90 days."},
        shared_anchor_names=set(),
    )
    assert v is None, v


@pytest.fixture
def graph(tmp_path):
    sdk = _open_sdk(tmp_path, "t17490_safe")
    try:
        for url in (SRC_A, SRC_B):
            sdk.register_source(url, "document")
        yield sdk
    finally:
        sdk.close()


SRC_A = "https://docs.test/alpha"
SRC_B = "https://docs.test/beta"
LIMIT = "Kestrel queue depth limit is 100 messages per minute."
OTHER = LIMIT.replace("100", "250")


@pytest.mark.parametrize(("left", "right"), [
    (LIMIT, OTHER.replace("Kestrel", "Osprey")),
    ("Pine supports 20 simultaneous read connections.",
     "Pine supports 10 simultaneous write connections."),
    ("Pine had 25 users in 2024.", "Pine had 25 users in 2025."),
    ("Kestrel timeout is 2024.", "Kestrel timeout is 2025."),
    ("Pine retains 40 records in Europe.", "Pine retains 60 records in Canada."),
    ("Pine supports at least 10 users.", "Pine supports at least 20 users."),
    ("Kestrel offers a license for 10 users.", "Kestrel offers a license for 20 users."),
    ("Kestrel has 10 or more active users.", "Kestrel has 20 or more active users."),
    ("Kestrel has 10+ active users.", "Kestrel has 20+ active users."),
    ("Kestrel has 10-seat licenses available.", "Kestrel has 20-seat licenses available."),
    ("Kestrel retains invoices for 10 days or longer.", "Kestrel retains invoices for 20 days or longer."),
])
def test_ambiguous_claims_abstain(graph, left, right):
    ids = [_add_point(graph, left, SRC_A), _add_point(graph, right, SRC_B)]
    result = run_retrospective_reconciliation(graph)
    assert not _nand_pairs(graph, ids)
    assert [a["verdict"] for a in result["assessments"]] == ["abstain"]


@pytest.mark.parametrize(("template", "exclusive"), [
    ("Kestrel retains some invoices for {} days", False),
    ("Kestrel timeout is {} seconds for some customers", False),
    ("Certain customers’ Kestrel timeout is {} seconds", False),
    ("Kestrel retains a random sample of invoices for {} days.", False),
    ("Kestrel timeout is {} seconds for a batch of customers.", False),
    ("A Kestrel instance retains invoices for {} days.", False),
    ("Kestrel sampled records timeout is {} seconds.", False),
    ("Kestrel retains regional billing invoices for {} days.", False),
    ("Kestrel timeout is {} seconds for regional enterprise customers.", False),
    ("Kestrel timeout is {} seconds for customers’ accounts.", False),
    ("During maintenance Kestrel queue limit is {} messages per minute.", False),
    ("Kestrel retains numerous invoices for {} days.", False),
    ("Kestrel timeout is {} seconds for numerous customers.", False),
    ("Kestrel retains assorted invoices for {} days.", False),
    ("Kestrel latency records {} milliseconds for pipeline runs.", False),
    ("Kestrel timeout is {} seconds for enterprise customers", False),
    ("Kestrel timeout is {} seconds for all enterprise customers.", False),
    ("Kestrel timeout is {} seconds for someone.", False),
    ("Kestrel timeout is {} seconds for them.", False),
    ("Kestrel retains others for {} days.", False),
    ("Kestrel timeout is {} seconds for others.", False),
    ("Kestrel retains whomever for {} days.", False),
    ("Kestrel timeout is {} seconds for whomever.", False),
    ("Kestrel retains oneself for {} days.", False),
    ("Kestrel timeout is {} seconds for oneself.", False),
    ("Kestrel retains the latter for {} days.", False),
    ("Kestrel timeout is {} seconds for the latter.", False),
    ("Kestrel retains things for {} days.", False),
    ("Kestrel timeout is {} seconds for things.", False),
    ("Kestrel retains themself for {} days.", False),
    ("Kestrel timeout is {} seconds for themself.", False),
    ("Kestrel timeout is {} seconds for now.", False),
    ("Kestrel timeout is {} seconds for Monday.", False),
    ("Kestrel timeout is {} seconds for currently.", False),
    ("Kestrel timeout is {} seconds for good.", False),
    ("Kestrel timeout is {} seconds for winter.", False),
    ("Kestrel timeout is {} seconds for today.", False),
    ("Kestrel timeout is {}.", False),
    ("Kestrel timeout is {} invoices.", False),
    ("Kestrel retains invoices for {} customers.", False),
    ("Kestrel limit is {} requests per Monday.", False),
    ("Kestrel limit is {} today.", False),
    ("Kestrel retains invoices for {} days", True),
    ("Kestrel retains all invoices for {} days", True),
    ("Kestrel keeps records for {} days.", True),
    ("Kestrel timeout is {} seconds.", True),
    ("Kestrel timeout is {} seconds for checkout", False),
    ("Kestrel timeout is {} seconds for the holidays.", False),
    ("Kestrel timeout is {} seconds for the customer.", False),
    ("Heron timeout is {} seconds for the season.", False),
    ("Kestrel timeout is {} seconds for noon.", False),
    ("Kestrel timeout is {} seconds for midnight.", False),
    ("Kestrel timeout is {} seconds for all holidays.", False),
    ("Kestrel timeout is {} seconds for every season.", False),
    ("Kestrel timeout is {} seconds for every dawn.", False),
    ("Kestrel timeout is {} seconds for all evenings.", False),
    ("Kestrel timeout is {} seconds for every eve.", False),
    ("Kestrel retains the invoice for {} days.", False),
    ("Kestrel retains noon for {} days.", False),
    ("Kestrel retains every dusk for {} days.", False),
    ("Kestrel limit is {} requests per noon.", False),
    ("Kestrel limit is {} requests per midnight.", False),
    ("Kestrel limit is {} holidays.", False),
    ("Kestrel retains every invoice for {} days.", True),
    ("Kestrel timeout is {} seconds for every Christmas.", False),
    ("Kestrel timeout is {} seconds for every sunrise.", False),
    ("Kestrel timeout is {} seconds for every solstice.", False),
    ("Kestrel timeout is {} seconds for every customer.", False),
    ("Kestrel timeout is {} seconds for all customers.", False),
    ("Kestrel latency records {} milliseconds for pipelines.", False),
    ("Kestrel latency records {} milliseconds for all pipelines.", False),
    ("Kestrel API rate limit is {} requests per minute.", True),
])
def test_scalar_population_must_be_closed(graph, template, exclusive):
    ids = [_add_point(graph, template.format(n), url) for n, url in ((10, SRC_A), (20, SRC_B))]
    result = run_retrospective_reconciliation(graph)
    assert _nand_pairs(graph, ids) == ({frozenset(ids)} if exclusive else set())
    if not exclusive:
        assert [a["verdict"] for a in result["assessments"]] == ["abstain"]


@pytest.mark.parametrize(("scope", "anchors", "confirmed"), [
    ("Checkout", ["Kestrel", "Checkout"], True),
    ("all customers", ["Kestrel", "Customers"], True),
    ("every customer", ["Kestrel", "Customer"], True),
    ("all pipelines", ["Kestrel", "Pipelines"], True),
    ("every Christmas", ["Kestrel"], False),
    ("all customers", ["Kestrel", "Checkout"], False),
    ("checkout", ["Kestrel"], False),
    ("Kestrel", ["Kestrel"], False),
    ("Checkout", ["Kestrel", "Billing"], False),
])
def test_scalar_scope_requires_distinct_shared_anchor(graph, scope, anchors, confirmed):
    about = [graph.create_entity("object", name)["node"]["id"] for name in anchors]
    ids = [_add_point(graph, f"Kestrel timeout is {n} seconds for {scope}.", url, about=about)
           for n, url in ((10, SRC_A), (20, SRC_B))]
    result = run_retrospective_reconciliation(graph)
    assert [a["confirmed"] for a in result["assessments"]] == [confirmed]
    assert _nand_pairs(graph, ids) == ({frozenset(ids)} if confirmed else set())


@pytest.mark.parametrize(("template", "anchored"), [
    ("Kestrel timeout is {} seconds for the moment.", False),
    ("Kestrel timeout is {} seconds for the moment.", True),
    ("Kestrel timeout is {} seconds for Mondays.", False),
    ("Kestrel timeout is {} seconds for Mondays.", True),
    ("Sometimes Kestrel retains invoices for {} days.", False),
    ("Often Kestrel timeout is {} seconds.", False),
    ("Modulo Retries Kestrel timeout is {} seconds.", False),
    ("Kestrel Modulo Retries timeout is {} seconds.", True),
    ("Kestrel Billing timeout is {} seconds.", True),
    ("Northwind Kestrel timeout is {} seconds.", False),
    ("The API timeout is {} seconds.", False),
    ("Kestrel retains themself for {} days.", True),
    ("Kestrel timeout is {} seconds for themself.", True),
    ("After maintenance Kestrel queue limit is {} messages per minute.", False),
    ("After maintenance Kestrel queue limit is {} messages per minute.", True),
    ("Kestrel after maintenance retains invoices for {} days.", False),
    ("Kestrel after maintenance retains invoices for {} days.", True),
    ("Kestrel outside maintenance retains invoices for {} days.", False),
    ("Kestrel outside maintenance retains invoices for {} days.", True),
    ("Kestrel throughout maintenance retains invoices for {} days.", False),
    ("Kestrel throughout maintenance retains invoices for {} days.", True),
    ("Kestrel absent approval retains invoices for {} days.", False),
    ("Kestrel absent approval retains invoices for {} days.", True),
    ("Kestrel notwithstanding policy retains invoices for {} days.", False),
    # Title case isolates clause markers from the lowercase qualifier check.
    ("Kestrel Absent Approval retains invoices for {} days.", True),
    ("Kestrel Notwithstanding Policy retains invoices for {} days.", True),
    ("Kestrel Sans Consent retains invoices for {} days.", False),
    ("Kestrel Sans Consent retains invoices for {} days.", True),
    ("Kestrel modulo retries retains invoices for {} days.", True),
    ("Kestrel modulo retries timeout is {} seconds.", False),
    ("queue depth limit is {} messages per minute.", False),
    # Isolate the anchor check without a leading clause marker.
    ("Northwind Kestrel retains invoices for {} days.", True),
    ("Northwind Kestrel timeout is {} seconds.", True),
    ("Peak season Kestrel timeout is {} seconds.", False),
    ("Before Launch Kestrel timeout is {} seconds.", False),
    ("Usually Kestrel retains invoices for {} days.", False),
])
def test_scalar_subject_must_start_the_claim(graph, template, anchored):
    about = [graph.create_entity("object", "Kestrel")["node"]["id"]] if anchored else []
    ids = [_add_point(graph, template.format(n), url, about=about) for n, url in ((10, SRC_A), (20, SRC_B))]
    result = run_retrospective_reconciliation(graph)
    assert not _nand_pairs(graph, ids)
    assert [a["verdict"] for a in result["assessments"]] == ["abstain"]


@pytest.mark.parametrize("ambiguous", ["a", "b"])
def test_scalar_checks_original_casing_on_both_sides(graph, ambiguous):
    # Case folding makes the subjects identical. Force both endpoint orders.
    for pid, n, url in (("a", 10, SRC_A), ("b", 20, SRC_B)):
        subject = "kestrel" if pid == ambiguous else "Kestrel"
        created = _add_point(graph, f"{subject} timeout is {n} seconds.", url)
        mc._graph_query(graph._get_proj().g, "MATCH (p:Point {id:$old}) SET p.id=$new",
                        {"old": created, "new": pid})
    result = run_retrospective_reconciliation(graph)
    assert not _nand_pairs(graph, ["a", "b"])
    assert [a["verdict"] for a in result["assessments"]] == ["abstain"]


@pytest.mark.parametrize(("left", "right"), [
    ("**Kestrel**", "**Kestrel**"),
    ("**Kestrel**", "Kestrel"),
    ("Kestrel", "**Kestrel**"),
    ("*Kestrel*", "*Kestrel*"),
    ("__Kestrel__", "__Kestrel__"),
    ("_Kestrel_", "_Kestrel_"),
    ("`Kestrel`", "`Kestrel`"),
    ("***Kestrel***", "***Kestrel***"),
    ("**_Kestrel_**", "Kestrel"),
    ("**Kestrel Telemetry**", "Kestrel Telemetry"),
])
def test_scalar_emphasis_preserves_subject_and_nand(graph, left, right):
    about = []
    if "Telemetry" in left:
        about.append(graph.create_entity("object", "Kestrel Telemetry")["node"]["id"])
    ids = [_add_point(graph, f"{subject} timeout is {n} seconds.", url, about=about)
           for subject, n, url in ((left, 10, SRC_A), (right, 20, SRC_B))]
    result = run_retrospective_reconciliation(graph)
    assert _nand_pairs(graph, ids) == {frozenset(ids)}
    assert [a["action"] for a in result["assessments"]] == ["nand_written"]


@pytest.mark.parametrize(("left", "right", "tail"), [
    ("**kestrel**", "**Kestrel**", ""),
    ("~~Kestrel~~", "~~Kestrel~~", ""),
    ('"Kestrel"', '"Kestrel"', ""),
    ("**“Kestrel”**", "**“Kestrel”**", ""),
    ("**~~Kestrel~~**", "**~~Kestrel~~**", ""),
    ("Region A: Kestrel", "Region B: Kestrel", ""),
    ("[Staging]: Kestrel", "[Staging]: Kestrel", ""),
    ("**Kestrel**:", "**Kestrel**:", ""),
    ("**Kestrel**", "**Kestrel**", " for the holidays"),
    ("**Kestrel", "**Kestrel", ""),
])
def test_scalar_emphasis_cannot_erase_uncertainty(graph, left, right, tail):
    ca = f"{left} timeout is 10 seconds{tail}."
    cb = f"{right} timeout is 20 seconds{tail}."
    ids = [_add_point(graph, ca, SRC_A), _add_point(graph, cb, SRC_B)]
    result = run_retrospective_reconciliation(graph)
    assert [a["verdict"] for a in result["assessments"]] == ["abstain"]
    assert not _nand_pairs(graph, ids)
    # Different regions can already be rejected during discovery. Verify
    # the independent confirmation guard even if given a scalar proposal.
    assert not mc._same_assertion(ca, cb, "attribute_conflict")


@pytest.mark.parametrize(("claim", "body"), [
    ("**Kestrel** provided 10 seats.", "Kestrel provided 10 seats."),
    ("**Kestrel** (v2) is active.", "Kestrel (v2) is active."),
    ("**Note** [Info]: Kestrel is active.", "Kestrel is active."),
    ("'Editor's note': Kestrel is active.", "Kestrel is active."),
    ("Kestrel timeout is 10 seconds — verified.", "Kestrel timeout is 10 seconds — verified."),
    ("**Note: *Draft*** Kestrel is active.", ""),
    ("**Note** Draft: Kestrel is active.", ""),
    ('([**"Draft"**]): Kestrel is active.', ""),
    ("A: Service runs.", "Service runs."),
    ('(a)-b="x: y" Service runs.', 'a-b="x: y" Service runs.'),
    ("Kestrel / v2 is active.", "Kestrel / v2 is active."),
    ("Kestrel | v2 is active.", "Kestrel | v2 is active."),
    (", is Kestrel active.", ""),
    ("(a)-é: Service runs.", "Service runs."),
    ("(a)-é is active.", "a-é is active."),
    ("(a)-@ Service runs.", "Service runs."),
    ("Note: is Kestrel active.", ""),
    ("1.5 seconds is fast.", "1.5 seconds is fast."),
    ("Kestrel ... — verified.", "Kestrel ... — verified."),
    ("日本語 runs.", "日本語 runs."),
    ("Ελλάδα runs.", "Ελλάδα runs."),
    ("Кафе runs.", "Кафе runs."),
    ("हिन्दी runs.", "हिन्दी runs."),
    ("Cafe\u0301 provided 10 seats.", "Café provided 10 seats."),
    ("Noël: Service runs.", "Service runs."),
    ("日本語 a b c — verified.", "日本語 a b c — verified."),
    ("fast___mode is active.", "fast___mode is active."),
    ("a b c fast___mode — verified.", "a b c fast___mode — verified."),
    ("Kestrel*v2* is active.", "Kestrel*v2* is active."),
    ("हिन्दी a — Service runs.", "Service runs."),
    ("हिन्दी a b c — verified.", "हिन्दी a b c — verified."),
    ("हिन्\u200dदी runs.", "हिन्\u200dदी runs."),
    ("हिन्\u200cदी runs.", "हिन्\u200cदी runs."),
    ("Kestrel*हिन्दी* is active.", "Kestrel*हिन्दी* is active."),
    ("Fund A takes 60% of the budget.", "Fund A takes 60% of the budget."),
])
def test_nested_label_scanning_preserves_the_claim(claim, body):
    assert mc._declarative_body(claim) == body


@pytest.mark.parametrize(("text", "expected"), [
    ("* **Draft**: text*", None),
    ("* *Draft*: text*", None),
    ("*Note: **Draft***", ("Note: **Draft**", "")),
    ('"Note "Draft""', ('Note "Draft"', "")),
    ("*Note**", ("Note", "*")),
    ("[ Draft ]:", (" Draft ", ":")),
    ("( Draft )", (" Draft ", "")),
    ("[Note * text]", ("Note * text", "")),
    ('"": rest', ("", ": rest")),
    ('"fast_mode": rest', ("fast_mode", ": rest")),
    ("'a*b': rest", ("a*b", ": rest")),
    ("**fast_mode**: rest", ("fast_mode", ": rest")),
    ("'Editor's note': rest", ("Editor's note", ": rest")),
    ('(cliopt=" ") rest', ('cliopt=" "', " rest")),
    ('(Note " draft) rest', ('Note " draft', " rest")),
    ("(Owners' note) rest", ("Owners' note", " rest")),
    ("(Owners' note) 'rest'", ("Owners' note", " 'rest'")),
    ("(cliopt=' note) rest", ("cliopt=' note", " rest")),
    ("(cliopt=' note) 'rest'", ("cliopt=' note", " 'rest'")),
    ('(cliopt=" note) "rest"', ('cliopt=" note', ' "rest"')),
    ("(cliopt=' ') rest", ("cliopt=' '", " rest")),
    ("(cliopt=' )') rest", ("cliopt=' )'", " rest")),
    ('(cliopt=" )") rest', ('cliopt=" )"', " rest")),
    ("(Note ' )') rest", ("Note ' ", "') rest")),
    ('(Note " )") rest', ('Note " ', '") rest')),
    ("(cliopt=' a) x' ] rest", ("cliopt=' a", " x' ] rest")),
    ("[cliopt=' a] x') rest", ("cliopt=' a", " x') rest")),
    ('"Note ": rest', ("Note ", ": rest")),
    ("(cliopt=* ) rest", ("cliopt=* ", " rest")),
    ('(6") "rest"', ('6"', ' "rest"')),
    ("(Owners') 'rest'", ("Owners'", " 'rest'")),
    ("(fast___mode) rest", ("fast___mode", " rest")),
    ("(_Draft_) rest", ("_Draft_", " rest")),
    ("**__Draft__**: rest", ("__Draft__", ": rest")),
])
def test_delimiter_flanking_preserves_span_and_suffix(text, expected):
    assert mc._peel_wrapped_head(text) == expected


@pytest.mark.parametrize("value", [
    "fast+safe", "fast-safe+ok", "fast@host", "a=b", "host:8080", "a:1.5", "a:1.5.x", "https://kestrel.dev",
    '"a*b_c(1"', "'fast (mode'", '" "', '""', "''", "",
])
def test_assignment_value_stops_at_the_label_separator(value):
    token = f"mode={value}"
    for suffix in (": Rejected: Service runs.", ":Rejected:Service runs."):
        match = mc._ASSIGN_TOKEN.match(token + suffix)
        assert match and match[0] == token


def test_assignment_value_keeps_wrapper_boundaries_and_internal_colons():
    lead = mc._ASSIGN_TOKEN.match("mode=fast+safe **Rejected**: Service runs.")
    assert lead and lead[0] == "mode=fast+safe"
    for delimiter in "()[]":
        match = mc._ASSIGN_TOKEN.match(f"mode=fast+safe{delimiter}Rejected: Service runs.")
        assert match and match[0] == "mode=fast+safe"
    for separator in ("：", "—", "–", "--"):
        match = mc._ASSIGN_TOKEN.match(f"mode=fast+safe{separator}Rejected: Service runs.")
        assert match and match[0] == "mode=fast+safe"
    url_match = mc._ASSIGN_TOKEN.match("url=https://kestrel.dev")
    assert url_match and url_match[0] == "url=https://kestrel.dev"
    for value in ('"fast: safe"', "'fast: safe'", '"fast--safe"', '"fast (safe)"'):
        claim = f"mode={value} enabled."
        assert mc._declarative_body(claim) == claim


_EXTENDED_LABELS = (
    "Draft for review -", "Note - **Draft**:", "Draft for internal review and approval —",
    "Project status, **Draft**:", "Idea for review -", "Note - **Idea**:",
    "Idea for internal review and approval —", "Project status, **Idea**:",
    "**Note** - **Idea**:", "Q4 working committee status summary for internal review **Idea**:",
)


_R18_HEADERS = (
    "Tentatively -", "Hypothetically -", "Reportedly -", "If shareholders approve the revised budget:",
    "Given funding:", "Note / **Idea**:", "Note | **Idea**:", "Idea #2:", "Idea(v2):",
    "Idea, Q4:", "Draft[2]:", "Note / status: **Idea**:", "Note | status: **Idea**:",
)
_R18_TAGS = ("(Idea).", "— idea.", "[Idea]!", "- **Idea**.", "__Idea__.", "“Idea”.", "(Draft).")


@pytest.mark.parametrize("prefix", [*_R18_HEADERS, "**Reportedly**:", "Potentially **Note**:"])
def test_r18_labels_cannot_strip_qualification(prefix):
    assert mc._declarative_body(f"{prefix} Kestrel is active.") == ""


def test_r18_raw_modality_survives_frame_removal():
    assert not mc._assertion_eligible("We shouldn't: Kestrel is active.")
    assert mc._declarative_body("Kestrel(v2) is active.") == "Kestrel (v2) is active."
    assert mc._declarative_body("Kestrel (v2) is active.") == "Kestrel (v2) is active."
    assert mc._assertion_eligible("Kestrel timeout is 10 seconds — verified.")
    assert mc._assertion_eligible("Kestrel provided 10 seats.")
    assert not mc._assertion_eligible("Kestrel-v2 provided 10 seats.")
    assert not mc._assertion_eligible("Kestrel2 is providing 10 seats.")


@pytest.mark.parametrize("duplicate", [False, True])
@pytest.mark.parametrize("label", ["Note", "Idea"])
def test_r18_long_lead_keeps_arithmetic_live(graph, duplicate, label):
    lead = "Q4 working committee status summary for internal review"
    left = f"{lead} **{label}**: Fund A takes 60% of the 2027 budget."
    right = left if duplicate else f"{lead} **Note**: Fund B takes 70% of the 2027 budget."
    ids = [_add_point(graph, left, SRC_A), _add_point(graph, right, SRC_B)]
    result = run_retrospective_reconciliation(graph)
    assert _nand_pairs(graph, ids) == ({frozenset(ids)} if label == "Note" and not duplicate else set())
    assert result["duplicates_folded"] == int(label == "Note" and duplicate)
    if label == "Idea":
        assert result["assessments"][0]["verdict"] == "abstain"
        assert all(graph._get_point(pid).get("dedup_reviewed") is None for pid in ids)


@pytest.mark.parametrize("prefix", _EXTENDED_LABELS)
def test_r17_label_scanner_rejects_unbounded_headers(prefix):
    assert mc._declarative_body(f"{prefix} Kestrel is active.") == ""


@pytest.mark.parametrize(("claim", "body"), [
    ("Kestrel provided 10 seats — verified.", "Kestrel provided 10 seats — verified."),
    ("Kestrel-v2 is active.", "Kestrel-v2 is active."),
    ("Project status, **Note**: Kestrel is active.", "Kestrel is active."),
    ("**Note** - Kestrel is active.", "Kestrel is active."),
    ("**Note - status** Kestrel is active.", "Kestrel is active."),
    ("**Kestrel**-v2 is active.", "Kestrel-v2 is active."),
    ("Project status note - Kestrel is active.", "Kestrel is active."),
    ("Kestrel retained ten invoices — verified.", "Kestrel retained ten invoices — verified."),
    ("Kestrel is active - verified.", "Kestrel is active - verified."),
    ("Kestrel grew 20% — verified.", "Kestrel grew 20% — verified."),
    ("Kestrel launched. — verified.", "Kestrel launched. — verified."),
    ("Editor's Q4/March & April; v2. **Note**: Kestrel is active.", "Kestrel is active."),
    ("Service runs — (v2).", "Service runs"),
    ("Service runs — *(v2)*.", "Service runs"),
    ("**Service runs** — (v2).", "Service runs"),
    ('"Service runs" — [ok].', "Service runs"),
    ("Kestrel **runs** — (v2).", "Kestrel runs"),
    ("**[Note] Service runs** — (v2).", "Service runs"),
    ("**A B C D** — Service runs.", "Service runs."),
    ("Kestrel is active — **(v2)**.", "Kestrel is active"),
    ("Kestrel Inc. runs — **(v2)**.", "Kestrel Inc. runs"),
    ("Kestrel checks https://a.org — **(v2)**.", "Kestrel checks https:// a.org"),
    ("Service runs — (v2)！", "Service runs"),
    ("Service runs — (v2)。", "Service runs"),
    ("Service runs — (v2)．", "Service runs"),
    ("Service runs — (v2)；", "Service runs"),
    ("Service runs — (v2)…", "Service runs"),
    ("Kestrel **is** active — (v2).", "Kestrel is active"),
    ("Kestrel **is** active — **(v2)**.", "Kestrel is active"),
    ("**U.S. is** active — (v2).", "U.S. is active"),
    ("U.S. is **active** — (v2).", "U.S. is active"),
    ("Kestrel rejected **the report** — (v2).", "Kestrel rejected the report"),
    ("**Service runs — (v2)**.", "Service runs"),
    ("**Service runs — (v2).**", "Service runs"),
    ("**Note: [Note] Service runs** — (v2).", "Service runs"),
    ("**Note: Service runs — (v2)**.", "Service runs"),
    ("**Note: _Service runs — (v2)_**.", "Service runs"),
    ("**Service runs** — ([v2] (v3)).", "Service runs"),
    ('**Service runs — ([v2] "v3")**.', "Service runs"),
    ("**Kestrel *provided* 10 seats** — (v2).", "Kestrel provided 10 seats"),
    ("**Kestrel _provided_ 10 seats** — (v2).", "Kestrel provided 10 seats"),
    ("**Service runs _provided_ funding holds** — (v2).", "Service runs provided funding holds"),
    ("**Kestrel keeps my_provided_var active** — (v2).", "Kestrel keeps my_provided_var active"),
    ("**Kestrel is active — (v2)**.", "Kestrel is active"),
    ("**Note: _Kestrel is active — (v2)_**.", "Kestrel is active"),
    ("**Kestrel is active — [v2]** — (v3).", ""),
    ("**Service runs very fast — (v2)** — (v3).", ""),
    ("U.S. **is** active — (v2).", "U.S. is active"),
    ("Kestrel Inc. **is** active — (v2).", "Kestrel Inc. is active"),
    ("Kestrel Inc. **has** shipped — (v2).", "Kestrel Inc. has shipped"),
    ("Kestrel **Inc.** **is** active — (v2).", "Kestrel Inc. is active"),
    ("**Kestrel rejected the report** — (v2).", "Kestrel rejected the report"),
    ("Kestrel **rejected the report** — (v2).", "Kestrel rejected the report"),
    ("**Kestrel rejected the report — (v2)**.", "Kestrel rejected the report"),
    ("Note: **Kestrel rejected the report** — (v2).", "Kestrel rejected the report"),
    ("**Kestrel** **rejected** **the report** — (v2).", "Kestrel rejected the report"),
    ("Service runs **Rejected**.", ""),
    ("Service runs **not confirmed**.", ""),
    ("**Rejected**.", ""),
    ("Kestrel Inc. **is not active** — (v2).", "Kestrel Inc. is not active"),
    ("U.S. **is not active** — (v2).", "U.S. is not active"),
    ("The team **rejected the report** — (v2).", "The team rejected the report"),
    ("**Kestrel (Rejected) provided 10 seats** — (v2).", "Kestrel (Rejected) provided 10 seats"),
    ("**Kestrel [Rejected] provided 10 seats**.", "Kestrel [Rejected] provided 10 seats ."),
    ("**Kestrel (Corp) provided 10 seats**.", "Kestrel (Corp) provided 10 seats ."),
    ("Kestrel (Rejected) provided 10 seats.", "Kestrel (Rejected) provided 10 seats."),
    ("**@Kestrel provided 10 seats** — (v2).", "@ Kestrel provided 10 seats"),
    ("@Kestrel provided 10 seats.", "@ Kestrel provided 10 seats."),
    ("**@**Kestrel provided 10 seats.", "@ Kestrel provided 10 seats."),
    ("**## Kestrel provided 10 seats**.", "Kestrel provided 10 seats ."),
    ("[Acme](https://acme.com) is active.", "Acme (https://acme.com) is active."),
    ("**_Kestrel rejected the report_**.", "Kestrel rejected the report ."),
    ("_Kestrel rejected the report_ — (v2).", "Kestrel rejected the report"),
    ("Service runs very fast — (v2) **...**.", "Service runs very fast — (v2) ... ."),
    ("**Kestrel **is** active — (v2)** — (v3).", ""),
    ("**Service runs — (v2--does Acme work)**.", ""),
    ("Service runs — (v2--does Acme work).", ""),
    ("Service runs — (v2--v3).", "Service runs"),
    ("[Kestrel Inc. **is** active.] Service runs.", "Service runs."),
    ("[Kestrel (v2) **is** active.] Service runs.", "Service runs."),
    ("Kestrel **rejected** **the report**.", "Kestrel rejected the report ."),
    ("Kestrel **rejected** _the report_ (v2).", "Kestrel rejected the report (v2) ."),
    ("Service runs **Rejected** **by QA**.", ""),
    ("Service runs **not** _confirmed today_.", ""),
    ("[Kestrel (v2) **does** work] Service runs.", "Service runs."),
    ("[Kestrel (v2) **does Acme work**] Service runs.", ""),
    ("[Kestrel Inc. **is** Acme ready.] Service runs.", ""),
    ("1. Kestrel **rejected the report**.", "Kestrel rejected the report ."),
    ("[Note] The team **is not active**.", "The team is not active ."),
    ("1. **Kestrel rejected the report** — (v2).", "Kestrel rejected the report"),
    ("**[Note] Service runs** **Rejected by QA**.", ""),
    ("**(v2) Service runs** **Rejected by QA**.", ""),
    ("**(v2)** The team **is not active**.", "The team is not active ."),
    ("[Kestrel (v2) **_does_ the service work**] Service runs.", ""),
    ("[Kestrel Inc. **does Acme Corp work**] Service runs.", ""),
    ("[Kestrel Inc. **does Acme Inc. work**] Service runs.", ""),
    ("[Kestrel (v2) **does Acme's service work**] Service runs.", ""),
    ("[Kestrel Inc. **is the service safe**] Service runs.", ""),
    ("[Kestrel Inc. **has the team won**] Service runs.", ""),
    ("[Kestrel Inc. **is the new service ready**] Service runs.", ""),
    ("[Kestrel Inc. **has the service been stopped**] Service runs.", ""),
    ("[Kestrel Inc. **is Acme's new service ready**] Service runs.", ""),
    ("[Kestrel Inc. **does the Acme Corp work**] Service runs.", ""),
    ("[Kestrel Inc. **does Acme Inc.'s service work**] Service runs.", ""),
    ("[Kestrel Inc. **has the service failed**.] Service runs.", ""),
    ("[Kestrel Inc. **is the service ready**.] Service runs.", ""),
    ("[Kestrel Inc. **is the service ready.**] Service runs.", ""),
    ("[Kestrel Inc. **_is the service ready_**.] Service runs.", ""),
    ("[Kestrel Inc. **does the service use HTTPS**] Service runs.", ""),
    ("[Kestrel Inc. **does the service support version 2**] Service runs.", ""),
    ("[Kestrel Inc. **does the service work (v2)**] Service runs.", ""),
    ("[Kestrel Inc. **does the service work — verified**] Service runs.", ""),
    ("[Kestrel Inc. **is the primary vendor**.] Service runs.", ""),
    ("[Kestrel Inc. **is the largest holding**.] Service runs.", ""),
    ("[Kestrel Inc. **does the version 2 release work**] Service runs.", ""),
    ("[Kestrel Inc. **is the Windows 11 service ready**] Service runs.", ""),
    ("[Kestrel Inc. **does Acme's version 2 release work**] Service runs.", ""),
    ("[Kestrel Inc. **does the service 2FA work**] Service runs.", ""),
    ("[Kestrel Inc. **does the version 2.1 release work**] Service runs.", ""),
    ("[Kestrel Inc. **is the TLS 1.3 service ready**] Service runs.", ""),
    ("[Kestrel Inc. **does the v2.1 release work**] Service runs.", ""),
    ("[Kestrel Inc. **is the v2.1's vendor**.] Service runs.", "Service runs."),
    ("[Kestrel Inc. **is the 2.1's vendor**.] Service runs.", "Service runs."),
    ("[Kestrel Inc. **is the 2.1.3's vendor**.] Service runs.", "Service runs."),
    ("[Kestrel Inc. **is the version 2's vendor**.] Service runs.", "Service runs."),
    ("[Kestrel Inc. **is the v2.1's service ready**.] Service runs.", ""),
])
def test_r17_benign_framing_preserves_claim(claim, body):
    assert mc._declarative_body(claim) == body


def test_dash_separator_is_not_subject_emphasis():
    claim = "**Kestrel** - timeout is 10 seconds."
    assert mc._unwrap_leading_emphasis(claim) == claim
    assert mc._unwrap_leading_emphasis("*_*a*_* Service runs.") == "a Service runs."
    assert mc._unwrap_leading_emphasis("**[Note]** Service runs.") == "[Note] Service runs."


_FLANKING_DRAFT_FRAMES = (
    "* **Draft**:", "* *Draft*:", "*Note: **Draft***", "“Note “Draft””", "- *Note: **Draft***",
    "[ Draft ]:", "( Draft )", "Draft for review —", "**Note** Draft for review —",
    "Project status note **Draft**:", "Project status note [Draft]:", "Project status note **“Draft”**:",
    "Note 2 **Draft**:", "+ **Draft** for review —", "Project status note for team 2 **Draft**:",
)


_NESTED_DRAFT_FRAMES = (
    "**Note** **Draft**:", "“Note” “Draft”:", "**Note** [Draft]:", "**“Draft”**:",
    "“**Draft**”:", "[Note]: **“Draft”**:", "***“Draft”***:", "([**“Draft”**]):",
    "**Note** [Info] **Draft**:", "**Note** Draft:", "**Note** (Draft)", "Note **Draft**:",
    "**Note: *Draft***", "“Note: **Draft**”", "Note [Draft]:", "Note “Draft”:",
    "Status note **Draft**:", "'Editor's note' **Draft**:",
)


_R19_HEADERS = (
    "**False** **Note**:", "We won't **Note**:", "Rejected [Info]:", "**We won't** Note:",
    "Probably -", "Likely -", "We won't:", "**We won't**:", "Do not:", "False:", "Rejected:",
    "**Given funding**:", "Note / **Given funding**:", "Note / Given funding:", "Note | Given funding:",
    "Note：Given funding:", "Note / We didn't:", "No:", "Will:",
)
_R19_TAILS = (
    "(Given funding).", "(not confirmed).", "(Idea) — verified.", "(Idea) [v2].",
    "(Idea) (verified).", "(Idea) (Q4).", "— idea — verified.", "(we don't).",
)


@pytest.mark.parametrize("word", [
    "probably", "probable", "likely", "unlikely", "possible", "unconfirmed", "unverified",
    "speculative", "speculatively", "rumored", "rumoured", "unsure", "uncertain",
])
def test_r19_inline_probability(word):
    assert not mc._assertion_eligible(f"Fund A {word} takes 60% of the budget.")


@pytest.mark.parametrize("word", [
    "not", "no", "never", "neither", "nor", "none", "will", "false", "wrong", "incorrect", "untrue",
    "rejected", "denied", "refuted", "disputed", "retracted", "withdrawn", "canceled", "cancelled",
    "obsolete", "deprecated", "outdated", "won't", "don't", "doesn't", "didn't", "isn't", "aren't",
    "wasn't", "weren't", "haven't", "hasn't", "hadn't",
])
def test_r19_discarded_frame_and_tag(word):
    assert not mc._declarative_body(f"Note / We {word}: Kestrel is active.")
    assert not mc._declarative_body(f"Kestrel is active. (We {word}) [v2].")


@pytest.mark.parametrize("tail", ["(Q4) — verified.", "(v2) (Q4)."])
@pytest.mark.parametrize("duplicate", [False, True])
def test_r19_benign_compound_tags(graph, tail, duplicate):
    left = f"Fund A takes 60% of the 2027 budget {tail}"
    right = left if duplicate else f"Fund B takes 70% of the 2027 budget {tail}"
    ids = [_add_point(graph, left, SRC_A), _add_point(graph, right, SRC_B)]
    result = run_retrospective_reconciliation(graph)
    assert result["duplicates_folded"] == int(duplicate)
    assert _nand_pairs(graph, ids) == (set() if duplicate else {frozenset(ids)})


@pytest.mark.parametrize("frame", [
    *(pytest.param(prefix, id=f"r20-{prefix}") for prefix in ("Note, Given funding:", "Note; Given funding:")),
    *(pytest.param((tag,), id=f"r20-{tag}") for tag in (
        "(Idea), (verified).", "(Idea); [v2].", "(Idea) [v2], verified.", "(Idea), not confirmed.",
        "(Q4), not confirmed.", "— idea, verified.", "(Idea); verified.", "(Idea):",
    )),
    *(pytest.param(prefix, id=f"r19-{prefix}") for prefix in _R19_HEADERS),
    *(pytest.param((tag,), id=f"r19-tail-{tag}") for tag in _R19_TAILS),
    *(pytest.param(prefix, id=f"r18-{prefix}") for prefix in _R18_HEADERS),
    *(pytest.param((tag,), id=f"r18-tail-{tag}") for tag in _R18_TAGS),
    *(pytest.param(prefix, id=f"r17-{prefix}") for prefix in _EXTENDED_LABELS),
    pytest.param(None, id="r17-trailing-draft"),
    *(pytest.param(prefix, id=f"flanking-{prefix}") for prefix in _FLANKING_DRAFT_FRAMES),
    *(pytest.param(prefix, id=f"nested-{prefix}") for prefix in _NESTED_DRAFT_FRAMES),
    "“Draft”:", "[Note]: **Draft**", "“Note:” Draft:", "**Draft** —",
    '"Draft":', "'Draft' —", "Draft —", "Draft –", "“Draft”", "__Draft__", "*Draft*", "_Draft_",
    "`Draft`", "~~Draft~~", "**Draft**：", "“Note” – [Info] 'Draft':",
    "[Note]: Draft:", "- **Draft**:", "_Draft:_", "+ Draft:", "> (Note): Draft:", "__Draft__:",
    "**Draft:**", "*Draft:*", "~~Draft~~:", "`Draft`:", "[Note]： Draft:",
])
@pytest.mark.parametrize("duplicate", [False, True])
def test_markdown_framing_cannot_hide_draft(graph, frame, duplicate):
    claim = "Fund A takes 60% of the 2027 budget"
    left = f"{frame} {claim}." if frame else f"{claim} (Draft)."
    if isinstance(frame, tuple):
        left = f"{claim} {frame[0]}"
    right = left if duplicate else "Fund B takes 70% of the 2027 budget."
    if frame == ("(Q4), not confirmed.",) and not duplicate:
        right = "Fund B takes 70% of the 2027 budget (Q4)."
    if frame == ("(Idea) (Q4).",) and not duplicate:
        right = "Fund B takes 70% of the 2027 budget (Q4)."
    ids = [_add_point(graph, left, SRC_A), _add_point(graph, right, SRC_B)]
    result = run_retrospective_reconciliation(graph)
    assert [a["verdict"] for a in result["assessments"]] == ["abstain"]
    assert not _nand_pairs(graph, ids)
    assert [(graph._get_point(i).get("dedup_reviewed"), mc._point_source_urls(graph._get_proj(), i))
            for i in ids] == [(None, [SRC_A]), (None, [SRC_B])]


@pytest.mark.parametrize("frame", ["[Note]:", "+ **Note**:", "> (Note)：", "“Note:”", "'Note' —", "**Note** –"])
def test_markdown_framing_keeps_declarative_claims(graph, frame):
    ids = [_add_point(graph, f"{frame} Kestrel provided 10 seats.", s) for s in (SRC_A, SRC_B)]
    result = run_retrospective_reconciliation(graph)
    assert result["duplicates_folded"] == 1
    assert sum(graph._get_point(pid).get("dedup_reviewed") == "merge" for pid in ids) == 1


@pytest.mark.parametrize(("left", "right"), [
    *((f"{phrase} 60% of the 2027 budget", "Fund B takes 70% of the 2027 budget.") for phrase in (
        "Has Fund A taken", "Whose fund takes", "If Fund A takes", "Fund A can take",
        "Alternative: Fund A takes", "Even if Fund A takes", "Draft 2： Fund A takes",
    )),
    *((f"{prefix} 60% of the 2027 budget.", "Fund B takes 70% of the 2027 budget.") for prefix in (
        "- Draft: Fund A takes", "* Proposal: Fund A takes", "> Option: Fund A takes",
        "[Draft] Fund A takes", "(Proposal) Fund A takes", "- Note: Draft: Fund A takes",
        "1. Draft: Fund A takes", "1) Draft: Fund A takes", "a) Draft: Fund A takes",
        "Fund A must take", "Fund A shall take",
    )),
    ("Fund A takes 60% of the 2027 budget provided Fund B agrees.", "Fund B takes 70% of the 2027 budget."),
    *((claim, claim) for claim in (
        "Kestrel will enable backups provided funding is approved.",
        "Kestrel will enable backups providing funding is approved.",
        "Kestrel provided funding is approved.",
        "Kestrel provided they agree.",
        "Kestrel provided Fund B agrees.",
        "Kestrel: provided 10 seats.",
        "Kestrel; provided 10 seats.",
        "Kestrel provided they.",
        "Kestrel provided is.",
        "Kestrel provided the vendor agrees.",
        "Kestrel enabled backups provided approval.",
        "## > • “Note: [Draft] Kestrel enabled backups.",
        "1) Has Kestrel enabled backups",
    )),
    ("Has Kestrel enabled backups", "Has Kestrel enabled backups"),
    ("Kestrel shouldn’t enable backups", "Kestrel shouldn’t enable backups"),
    ("Hasn't Kestrel enabled backups", "Hasn't Kestrel enabled backups"),
    ("In case Kestrel fails", "In case Kestrel fails"),
    ("Fund A takes 60% of the 2027 budget in case of approval.", "Fund B takes 70% of the 2027 budget."),
    ("Kestrel will enable backups provided that funding is approved.",
     "Kestrel will enable backups provided that funding is approved."),
    ("Does Fund A take 60% of the 2027 budget?", "Fund B takes 70% of the 2027 budget."),
    ("Pine queue limit is 10 messages.", "Pine queue limit is 10 messages?"),
])
def test_questions_cannot_authorize_nand_or_fold(graph, left, right):
    assert not (mc._assertion_eligible(left) and mc._assertion_eligible(right))
    ids = [_add_point(graph, left, SRC_A), _add_point(graph, right, SRC_B)]
    result = run_retrospective_reconciliation(graph)
    assert not _nand_pairs(graph, ids)
    assert [(graph._get_point(i).get("dedup_reviewed"), mc._point_source_urls(graph._get_proj(), i))
            for i in ids] == [(None, [SRC_A]), (None, [SRC_B])]
    assert [a["verdict"] for a in result["assessments"]] == ["abstain"]


@pytest.mark.parametrize("claim", [
    pytest.param("* **Kestrel** provided 10 seats.", id="flanking-bullet-subject"),
    pytest.param("Kestrel provided 10 **seats**.", id="flanking-emphasized-object"),
    "**Kestrel** provided 10 seats.",
    "Kestrel provided 10 seats.",
    "Helio Billing Platform provided 10 seats.",
    "Kestrel has provided 10 seats.",
    "The vendor provided 10 seats.",
    "A vendor provided 10 seats.",
    "Kestrel is providing 10 seats.",
    "A Kestrel provided 10 seats.",
])
def test_provided_as_past_tense_verb_allows_fold(graph, claim):
    ids = [_add_point(graph, claim, url) for url in (SRC_A, SRC_B)]
    result = run_retrospective_reconciliation(graph)
    assert result["duplicates_folded"] == 1
    assert sum(graph._get_point(pid).get("dedup_reviewed") == "merge" for pid in ids) == 1


@pytest.mark.parametrize("value", [1899, 1900, 2000, 2100, 2101])
@pytest.mark.parametrize("frame", ["timeout is {} milliseconds", "timeout is {} seconds",
                                   "rate limit is {} requests per minute"])
def test_explicit_measurements_are_not_calendar_years(graph, value, frame):
    ids = [_add_point(graph, f"Kestrel {frame.format(n)}.", url)
           for n, url in ((value, SRC_A), (3000, SRC_B))]
    run_retrospective_reconciliation(graph)
    assert _nand_pairs(graph, ids) == {frozenset(ids)}


@pytest.mark.parametrize("other", [LIMIT, OTHER])
def test_disjoint_anchors_cannot_authorize_identical_or_conflicting_claims(graph, other):
    ids = []
    for name, text, url in (("Kestrel", LIMIT, SRC_A), ("Osprey", other, SRC_B)):
        eid = graph.create_entity("object", name)["node"]["id"]
        ids.append(_add_point(graph, text.replace("Kestrel", "The"), url, about=[eid]))
    run_retrospective_reconciliation(graph)
    assert (_nand_pairs(graph, ids), [graph._get_point(i).get("dedup_reviewed") for i in ids]) == (set(), [None, None])


def test_budget_skips_same_source_and_resumes_after_abstention(graph):
    text = "Marigold warehouses inventory counts are measured monthly per department at headquarters."
    anchor = graph.create_entity("object", "Marigold")["node"]["id"]
    _add_point(graph, text, SRC_A, about=[anchor])
    _add_point(graph, text.replace("monthly", "weekly"), SRC_B, about=[anchor])
    ids = [_add_point(graph, f"Pine timeout is {n} seconds.", url)
           for n, url in ((10, SRC_A), (30, SRC_B))]
    budget = ConsolidationBudget(max_reconciliation_pairs=1)
    first = run_retrospective_reconciliation(graph, budget=budget)
    assert (first["pairs_truncated"], first["nands_written"]) == (True, 0)
    run_retrospective_reconciliation(graph, budget=budget)
    assert _nand_pairs(graph, ids) == {frozenset(ids)}


def test_shared_bucket_and_candidate_33_are_covered():
    points = [{"id": str(i), "content": f"Project {i} queue depth limit is {i} messages per minute."}
              for i in range(10_000)]
    points[-1]["content"] = "Project 0 queue depth limit is 90 messages per minute."
    ids = [p["id"] for p in points]
    pairs, truncated, _ = mc._generate_reconciliation_pairs(
        None, points, ["0"], {pid: ["common"] for pid in ids}, max_pairs=1)
    assert (pairs, truncated) == ([("0", "9999")], True)


def test_candidate_33_survives_lexical_cutoff():
    small = [{"id": f"{i:02d}", "content": LIMIT} for i in range(34)]
    pairs, truncated, _ = mc._generate_reconciliation_pairs(
        None, small, ["00"], {}, max_pairs=40)
    assert (("00", "33") in pairs, len(pairs), truncated) == (True, 33, False)


@pytest.mark.parametrize("shared_anchors", [[], ["common"]])
def test_dense_anchor_retains_overflow_across_distinct_predicates(shared_anchors):
    points = [{"id": str(i), "content": f"Project_{i} status reports are archived."}
              for i in range(250)]
    anchors = {p["id"]: shared_anchors for p in points}
    pairs, truncated, _ = mc._generate_reconciliation_pairs(
        None, points, ["0"], anchors, max_pairs=250)
    assert pairs and truncated
    more, _, _ = mc._generate_reconciliation_pairs(
        None, points, ["0"], anchors, max_pairs=250, page=1)
    assert more and set(pairs).isdisjoint(more)


def test_same_source_distractors_do_not_spend_the_pair_budget(graph):
    first = _add_point(graph, LIMIT, SRC_A)
    for _ in range(200):
        _add_point(graph, LIMIT, SRC_A)
    last = _add_point(graph, OTHER, SRC_B)
    run_retrospective_reconciliation(
        graph, budget=ConsolidationBudget(max_reconciliation_points=1, max_reconciliation_pairs=1))
    assert _nand_pairs(graph, [first, last]) == {frozenset((first, last))}


@pytest.mark.parametrize("failure", ["raise", "silent", "after_attach", "unavailable_reread"])
def test_evidence_must_be_verified_and_retryable(graph, monkeypatch, failure):
    ids = [_add_point(graph, LIMIT, s) for s in (SRC_A, SRC_B)]
    original = graph._fold_source_evidence

    def unavailable(*args):
        raise RuntimeError("cannot recheck incoming evidence")

    def fail(*args, **kwargs):
        if failure == "silent":
            return {}
        if failure in {"after_attach", "unavailable_reread"}:
            original(*args, **kwargs)
        if failure == "unavailable_reread":
            patch.setattr(mc, "_fold_provenance", unavailable)
        raise RuntimeError("attachment failed")

    with monkeypatch.context() as patch:
        patch.setattr(graph, "_fold_source_evidence", fail)
        first = run_retrospective_reconciliation(graph)
    assert (first["folds"][0]["written"], first["duplicates_folded"],
            [graph._get_point(i).get("dedup_reviewed") for i in ids]) == (False, 0, [None, None])
    assert mc._read_pair_progress(graph._get_proj()).get("fold", {}).get("folded") == first["folds"][0]["folded_id"]
    recover = Mock(wraps=mc._recover_fold_marker)
    monkeypatch.setattr(mc, "_recover_fold_marker", recover)
    second = run_retrospective_reconciliation(graph)
    recover.assert_not_called()
    assert len(second["folds"]) == 1
    fold = second["folds"][0]
    assert (second["duplicates_folded"], fold["written"],
            set(mc._point_source_urls(graph._get_proj(), fold["survivor_id"])),
            graph._get_point(fold["folded_id"])["dedup_reviewed"]) == (1, True, {SRC_A, SRC_B}, "merge")


@pytest.mark.parametrize("when", ["before", "after"])
@pytest.mark.parametrize("change", ["gamma", "gamma_full", "version", "no_url", "survivor_gamma", "incomplete",
                                    pytest.param("same_url", id="r18-extra-same-url")])
def test_r17_fold_rechecks_pinned_evidence(graph, monkeypatch, when, change):
    proj = graph._get_proj()
    gamma = "https://docs.test/gamma"
    graph.register_source(gamma, "document")
    run_retrospective_reconciliation(graph)
    sid = _add_point(graph, LIMIT, SRC_A, confidence=0.65)
    fid = _add_point(graph, LIMIT, SRC_B)
    attach = graph._fold_source_evidence
    save = mc._save_pair_progress
    writes = []
    changes = []

    def race():
        changes.append(change)
        if change == "version":
            mc._graph_query(proj.g, "MATCH (p:Point {id:$id})-[r:extractedFrom]->(:Source) "
                            "SET r.sourceVersion='new-read'", {"id": fid})
        elif change == "incomplete":
            mc._graph_query(proj.g, "MATCH (p:Point {id:$id}) SET p.extractedFromAll=['bad']", {"id": fid})
        elif change == "no_url":
            mc._graph_query(proj.g, "MATCH (p:Point {id:$id}) "
                            "CREATE (p)-[:extractedFrom]->(:Source {id:'missing-url'})", {"id": fid})
        elif change == "survivor_gamma":
            attach(sid, mc._point_source_urls(proj, sid), [gamma])
        elif change == "same_url":
            mc._graph_query(proj.g, "MATCH (p:Point {id:$id}) "
                            "CREATE (p)-[:extractedFrom]->(:Source {id:'alias', url:$url})",
                            {"id": sid, "url": SRC_A})
        else:
            attach(fid, [SRC_B], [gamma])

    def checkpoint(projection, progress):
        save(projection, progress)
        if when == "before" and progress.get("fold") and not changes:
            race()

    def transfer(*args, **kwargs):
        writes.append(args[0])
        result = attach(*args, **kwargs)
        if when == "after":
            race()
        return result

    with monkeypatch.context() as patch:
        patch.setattr(mc, "_save_pair_progress", checkpoint)
        patch.setattr(graph, "_fold_source_evidence", transfer)
        marker = Mock(wraps=graph._update_point)
        patch.setattr(graph, "_update_point", marker)
        first = run_retrospective_reconciliation(graph)
    marker.assert_not_called()
    assert changes == [change]
    assert writes == ([] if when == "before" else [sid])
    assert (first["duplicates_folded"], first["assessments"][0]["action"],
            graph._get_point(fid).get("dedup_reviewed")) == (0, "fold_failed", None)
    if change == "survivor_gamma":
        assert gamma in mc._point_source_urls(proj, sid)
        return
    if change == "same_url":
        assert mc._fold_provenance(proj, sid)[0]["alias"] == SRC_A
        return
    progress = mc._read_pair_progress(proj)
    assert progress.get("fold") == {} and progress.get("deferred") == [sorted((sid, fid))]
    if change in {"no_url", "incomplete"}:
        assert not mc._fold_provenance(proj, fid)[2]
        return
    if change == "version":
        assert mc._fold_provenance(proj, fid)[1] == {SRC_B: "new-read"}
        if when == "after":
            assert mc._fold_provenance(proj, sid)[1][SRC_B] is None
        return
    assert set(mc._point_source_urls(proj, fid)) == {SRC_B, gamma}
    retry = run_retrospective_reconciliation(graph, force_full=change == "gamma_full")
    assert retry["mode"] == ("full" if change == "gamma_full" else "incremental")
    assert retry["duplicates_folded"] == 1
    # Before attachment only fid has two Sources. After attachment both
    # have two, so sid's higher confidence breaks the tie.
    survivor, folded = (fid, sid) if when == "before" else (sid, fid)
    stored = graph._get_point(folded)
    assert (stored.get("dedup_reviewed"), stored.get("dedup_target_id")) == ("merge", survivor)
    assert graph._get_point(survivor).get("dedup_reviewed") is None
    assert set(mc._point_source_urls(proj, survivor)) == {SRC_A, SRC_B, gamma}


@pytest.fixture
def second_writer(graph, tmp_path):
    graph._get_proj()
    other = _open_sdk(tmp_path, "t17490_safe")
    try:
        yield other
    finally:
        other.close()


def _review_state(sdk, pid):
    point = sdk._get_point(pid)
    assert point.get("id") == pid
    return tuple(point.get(key) for key in ("dedup_reviewed", "dedup_target_id", "reviewed"))


@pytest.mark.parametrize("field", ["dedup_target_id", "reviewed"])
def test_r19_review_binding_invalidates_live_scan(graph, field):
    proj = graph._get_proj()
    ids = [_add_point(graph, LIMIT, src) for src in (SRC_A, SRC_B)]
    points, _ = mc._load_reconciliation_points(proj, ids=ids)
    anchors, _ = mc._load_reconciliation_anchors(proj, ids)
    assert mc._pair_current(proj, *points, anchors)
    edit = "reviewed=false" if field == "reviewed" else "dedup_target_id='manual'"
    mc._graph_query(proj.g, f"MATCH (p:Point {{id:$id}}) SET p.{edit}", {"id": ids[1]})
    assert not mc._pair_current(proj, *points, anchors)


def test_r19_single_source_replay_and_one_clear(graph, monkeypatch):
    proj = graph._get_proj()
    sid = _add_point(graph, LIMIT, SRC_A, confidence=0.65)
    fid = _add_point(graph, LIMIT, SRC_B)
    mc._graph_query(proj.g, "MATCH (p:Point {id:$id}) SET p.extractedFromAll=null, p.extractedFrom=$url",
                    {"id": fid, "url": SRC_B})
    assert mc._fold_provenance(proj, fid)[2]
    save = Mock(wraps=mc._save_pair_progress)
    monkeypatch.setattr(mc, "_save_pair_progress", save)
    emit = Mock(wraps=graph._emit_event)
    dirty = Mock(wraps=graph._mark_dirty)
    monkeypatch.setattr(graph, "_emit_event", emit)
    monkeypatch.setattr(graph, "_mark_dirty", dirty)
    result = run_retrospective_reconciliation(graph)
    assert result["duplicates_folded"] == 1
    assert _review_state(graph, fid) == ("merge", sid, True)
    assert [bool(call.args[1].get("fold")) for call in save.call_args_list] == [True, False]
    assert save.call_args_list[-1].args[1] == {}
    assert sum(c.args == ("PointRevised",) and c.kwargs.get("id") == fid for c in emit.call_args_list) == 1
    assert any(c.args == ([fid],) for c in dirty.call_args_list)


@pytest.mark.parametrize("flag", [None, False, True])
def test_r19_crash_restores_exact_flag(graph, monkeypatch, flag):
    class Crash(BaseException):
        pass

    sid = _add_point(graph, LIMIT, SRC_A, confidence=0.65)
    fid = _add_point(graph, LIMIT, SRC_B)
    graph._update_point(fid, dedup_reviewed="keep", dedup_target_id="pending", reviewed=flag)
    before = ("keep", "pending", flag)
    assert _review_state(graph, fid) == before
    update = graph._update_point

    def mark_then_crash(pid, **kwargs):
        update(pid, **kwargs)
        raise Crash

    with monkeypatch.context() as patch:
        patch.setattr(graph, "_update_point", mark_then_crash)
        with pytest.raises(Crash):
            run_retrospective_reconciliation(graph)
    proj = graph._get_proj()
    entry = mc._read_pair_progress(proj).get("fold", {})
    assert entry.get("folded") == fid and entry.get("survivor") == sid
    assert "reviewed_flag" in entry
    assert (entry.get("reviewed"), entry.get("target_id"), entry.get("reviewed_flag")) == before
    mc._graph_query(proj.g, "MATCH (p:Point {id:$id}) SET p.status='deleted'", {"id": sid})
    run_retrospective_reconciliation(graph, since="2199-01-01")
    assert _review_state(graph, fid) == before


@pytest.mark.parametrize("change", ["reject", "retarget", "draft", "kind", "context", "target", "flag",
                                    pytest.param("sid_flag", id="r20-sid-flag"),
                                    pytest.param("sid_target", id="r20-sid-target"),
                                    pytest.param("predicate", id="r20-predicate"),
                                    "deleted", "outdated", "merged", "survivor_content", "folded_deleted"])
def test_r19_marker_compare_and_swap(graph, second_writer, monkeypatch, change):
    sid = _add_point(graph, LIMIT, SRC_A, confidence=0.65)
    fid = _add_point(graph, LIMIT, SRC_B)
    edits = {
        "reject": (fid, "dedup_reviewed='reject'"),
        "retarget": (fid, "dedup_reviewed='merge', p.dedup_target_id='human'"),
        "draft": (fid, "content='Draft: Kestrel'"),
        "kind": (fid, "pointKind='decision'"),
        "context": (fid, "scope='other'"),
        "target": (fid, "dedup_target_id='pending'"),
        "flag": (fid, "reviewed=false"),
        "sid_flag": (sid, "reviewed=false"),
        "sid_target": (sid, "dedup_target_id='other'"),
        "predicate": (fid, "predicate='other'"),
        "deleted": (sid, "status='deleted'"),
        "outdated": (sid, "outdated=true"),
        "merged": (sid, "dedup_reviewed='merge'"),
        "survivor_content": (sid, "content='Draft: Kestrel'"),
        "folded_deleted": (fid, "status='deleted'"),
    }
    update = graph._update_point
    attempts = []

    def race(pid, **kwargs):
        assert pid == fid and kwargs["dedup_reviewed"] == "merge"
        target, edit = edits[change]
        mc._graph_query(second_writer._get_proj().g, f"MATCH (p:Point {{id:$id}}) SET p.{edit}", {"id": target})
        before = _review_state(second_writer, fid)
        with monkeypatch.context() as patch:
            emit = Mock(wraps=graph._emit_event)
            dirty = Mock(wraps=graph._mark_dirty)
            patch.setattr(graph, "_emit_event", emit)
            patch.setattr(graph, "_mark_dirty", dirty)
            result = update(pid, **kwargs)
            attempts.append((result, emit.call_count, dirty.call_count, before == _review_state(graph, fid)))
            return result

    monkeypatch.setattr(graph, "_update_point", race)
    result = run_retrospective_reconciliation(graph)
    assert attempts == [({}, 0, 0, True)]
    assert result["duplicates_folded"] == 0


@pytest.mark.parametrize("human", ["reject", "retarget"])
def test_r19_reopen_never_overwrites_review(graph, second_writer, monkeypatch, human):
    sid = _add_point(graph, LIMIT, SRC_A, confidence=0.65)
    fid = _add_point(graph, LIMIT, SRC_B)
    gamma = "https://docs.test/gamma"
    graph.register_source(gamma, "document")
    update = graph._update_point
    expected = ("reject", None, True) if human == "reject" else ("merge", "other", True)
    attempts = []

    def race(pid, **kwargs):
        if kwargs.get("dedup_reviewed") == "merge":
            second_writer._fold_source_evidence(fid, [SRC_B], [gamma])
            return update(pid, **kwargs)
        second_writer._update_point(fid, dedup_reviewed=expected[0], dedup_target_id=expected[1], reviewed=True)
        result = update(pid, **kwargs)
        attempts.append(result)
        return result

    monkeypatch.setattr(graph, "_update_point", race)
    result = run_retrospective_reconciliation(graph)
    assert attempts == [{}]
    assert _review_state(graph, fid) == expected
    assert result["duplicates_folded"] == 0 and gamma not in mc._point_source_urls(graph._get_proj(), sid)


@pytest.mark.parametrize("phase", ["marker", "clear", "crash"])
@pytest.mark.parametrize("change", ["gamma", "deleted", "outdated", "merged", "incomplete"])
def test_r19_recover_boundary(graph, second_writer, monkeypatch, phase, change):
    class Crash(BaseException):
        pass

    gamma = "https://docs.test/gamma"
    graph.register_source(gamma, "document")
    sid = _add_point(graph, LIMIT, SRC_A, confidence=0.65)
    fid = _add_point(graph, LIMIT, SRC_B)
    graph._update_point(fid, dedup_reviewed="keep", dedup_target_id="pending", reviewed=True)
    proj = graph._get_proj()
    assert mc._fold_provenance(proj, fid)[2]
    update, save = graph._update_point, mc._save_pair_progress
    checkpoints = []
    events = []

    def edit():
        events.append(change)
        if change == "gamma":
            second_writer._fold_source_evidence(fid, [SRC_B], [gamma])
        elif change == "incomplete":
            mc._graph_query(second_writer._get_proj().g, "MATCH (p:Point {id:$id}) SET p.extractedFromAll=['bad']",
                            {"id": fid})
        else:
            prop = {"deleted": "status='deleted'", "outdated": "outdated=true",
                    "merged": "dedup_reviewed='merge'"}[change]
            mc._graph_query(second_writer._get_proj().g, f"MATCH (p:Point {{id:$id}}) SET p.{prop}", {"id": sid})

    def mark(pid, **kwargs):
        result = update(pid, **kwargs)
        if kwargs.get("dedup_reviewed") == "merge" and phase != "clear":
            edit()
            if phase == "crash":
                raise Crash
        return result

    def checkpoint(projection, progress):
        save(projection, progress)
        checkpoints.append(bool(progress.get("fold")))
        if phase == "clear" and checkpoints == [True, False]:
            edit()

    with monkeypatch.context() as patch:
        patch.setattr(graph, "_update_point", mark)
        patch.setattr(mc, "_save_pair_progress", checkpoint)
        if phase == "crash":
            with pytest.raises(Crash):
                run_retrospective_reconciliation(graph)
            assert _review_state(graph, fid) == ("merge", sid, True)
        else:
            first = run_retrospective_reconciliation(graph)
            assert first["duplicates_folded"] == 0
            assert first["assessments"][0]["action"] == "fold_failed"
            if phase == "clear":
                assert checkpoints[:4] == [True, False, True, False]
            else:
                # A mismatch visible at marker read-back must be handled
                # before the first journal clearance, without a re-arm.
                assert checkpoints == [True, change != "gamma" and change != "incomplete"]
    assert events == [change]
    if phase == "crash":
        run_retrospective_reconciliation(graph, dry_run=True)
        assert _review_state(graph, fid) == ("merge", sid, True)
        retry = run_retrospective_reconciliation(graph, since="2199-01-01")
        assert retry["dirty_points"] == 0
        if change == "gamma":
            assert retry["duplicates_folded"] == 1
            assert set(mc._point_source_urls(proj, sid)) == {SRC_A, SRC_B, gamma}
            return
    assert _review_state(graph, fid) == ("keep", "pending", True)
    if change == "gamma":
        assert mc._read_pair_progress(proj).get("deferred") == [sorted((sid, fid))]
        assert run_retrospective_reconciliation(graph)["duplicates_folded"] == 1
        assert set(mc._point_source_urls(proj, sid)) == {SRC_A, SRC_B, gamma}


@pytest.mark.parametrize("change", ["clean", "wrong_target", "reject", "sid", "fid", "edge", "version"])
def test_recover_only_incomplete_owned_marker(monkeypatch, change):
    sdk = Mock()
    stored = {"id": "fid", "dedup_reviewed": "reject" if change == "reject" else "merge",
              "dedup_target_id": "other" if change == "wrong_target" else "sid"}
    sdk._get_point.return_value = stored
    sdk._update_point.side_effect = lambda pid, **props: stored.update(props)

    def read(proj, pid):
        url_id = "new" if change == "edge" and pid == "fid" else "b"
        version = "v2" if change == "version" and pid == "fid" else "v1"
        return {url_id: SRC_B}, {SRC_B: version}, pid != change

    monkeypatch.setattr(mc, "_fold_provenance", read)
    points = {pid: {"id": pid, "content": LIMIT, "context": (), "point_kind": "statement", "reviewed": None}
              for pid in ("sid", "fid")}
    anchors = {"sid": [], "fid": []}
    monkeypatch.setattr(mc, "_load_reconciliation_points", lambda proj, ids, **kw: ([points[ids[0]]], False))
    monkeypatch.setattr(mc, "_load_reconciliation_anchors", lambda *_: (anchors, {}))
    reopened = mc._recover_fold_marker(sdk, {
        "survivor": "sid", "folded": "fid", "reviewed": "keep", "target_id": "pending", "reviewed_flag": True,
        "metadata": mc._fold_metadata(("sid", "fid"), points, anchors),
    })
    if change in {"wrong_target", "reject"}:
        sdk._get_proj.assert_not_called()
    if change in {"clean", "wrong_target", "reject"}:
        assert not reopened
        sdk._update_point.assert_not_called()
    else:
        assert reopened
        sdk._update_point.assert_called_once_with(
            "fid", _cas={"dedup_reviewed": "merge", "dedup_target_id": "sid"},
            dedup_reviewed="keep", dedup_target_id="pending", reviewed=True,
        )


@pytest.mark.parametrize("missing", ["folded", "survivor"])
def test_r19_incomplete_journal_cannot_recover(missing):
    sdk = Mock()
    pending = {"folded": "fid", "survivor": "sid"}
    del pending[missing]
    assert not mc._recover_fold_marker(sdk, pending)
    assert not sdk._get_point.called


@pytest.mark.parametrize("partial", [{}, {"id": "fid", "dedup_reviewed": "merge", "dedup_target_id": "sid"}])
def test_reopen_requires_verified_clear(partial):
    sdk = Mock()
    sdk._get_point.return_value = partial
    try:
        mc._reopen_fold(sdk, "fid", "sid", None, None, None)
    except RuntimeError as exc:
        assert str(exc) == "fold marker not cleared"
    else:
        raise AssertionError("missing or uncleared marker reported a verified reopen")


@pytest.mark.parametrize("phase", ["pair", "marker", "crash", "refused"])
@pytest.mark.parametrize("change", ["gamma", "gamma_full", "version", "survivor"])
def test_r18_marker_boundary(graph, second_writer, monkeypatch, phase, change):
    class Crash(BaseException):
        pass

    gamma = "https://docs.test/gamma"
    graph.register_source(gamma, "document")
    run_retrospective_reconciliation(graph)
    sid = _add_point(graph, LIMIT, SRC_A, confidence=0.65)
    fid = _add_point(graph, LIMIT, SRC_B)
    proj = graph._get_proj()
    other = second_writer._get_proj()
    assert mc._point_source_urls(other, fid) == [SRC_B]
    update = graph._update_point
    current = mc._pair_current
    calls = []
    races = []

    def race():
        races.append(phase)
        if change == "version" or (phase == "crash" and change == "survivor"):
            mc._graph_query(other.g, "MATCH (p:Point {id:$id})-[r:extractedFrom]->(s:Source {url:$url}) "
                            "SET r.sourceVersion='changed'",
                            {"id": sid if change == "survivor" else fid, "url": SRC_B})
        else:
            pid = sid if change == "survivor" else fid
            second_writer._fold_source_evidence(pid, mc._point_source_urls(other, pid), [gamma])

    def check(*args):
        result = current(*args)
        if phase == "pair" and SRC_B in mc._point_source_urls(proj, sid):
            race()
        return result

    def mark(pid, **kwargs):
        calls.append(kwargs.get("dedup_reviewed"))
        if phase != "pair" and calls == ["merge"]:
            race()
        if phase == "refused" and len(calls) == 2:
            return {}
        result = update(pid, **kwargs)
        if phase == "crash":
            raise Crash
        return result

    save = mc._save_pair_progress
    cleared_before_compensation = []

    def checkpoint(projection, progress):
        if phase == "marker" and calls == ["merge"] and not progress.get("fold"):
            cleared_before_compensation.append(True)
        save(projection, progress)

    with monkeypatch.context() as patch:
        patch.setattr(mc, "_pair_current", check)
        patch.setattr(mc, "_save_pair_progress", checkpoint)
        patch.setattr(graph, "_update_point", mark)
        if phase == "crash":
            with pytest.raises(Crash):
                run_retrospective_reconciliation(graph)
            assert graph._get_point(fid).get("dedup_target_id") == sid
            assert mc._read_pair_progress(proj).get("fold", {}).get("folded") == fid
        elif phase == "refused":
            result = run_retrospective_reconciliation(graph)
            assert result["duplicates_folded"] == 0 and calls == ["merge", None]
            assert graph._get_point(fid).get("dedup_target_id") == sid
            assert mc._read_pair_progress(proj).get("fold", {}).get("folded") == fid
        else:
            result = run_retrospective_reconciliation(graph)
            assert result["duplicates_folded"] == 0
            assert result["assessments"][0]["action"] == "fold_failed"
            assert calls == ([] if phase == "pair" else ["merge", None])
            assert graph._get_point(fid).get("dedup_reviewed") is None
            assert graph._get_point(fid).get("dedup_target_id") is None
    assert races == [phase]
    assert not cleared_before_compensation
    if phase == "crash":
        run_retrospective_reconciliation(graph, dry_run=True)
        assert graph._get_point(fid).get("dedup_reviewed") == "merge"
    retry = run_retrospective_reconciliation(graph, force_full=change == "gamma_full")
    if change.startswith("gamma"):
        assert retry["duplicates_folded"] == 1
        assert graph._get_point(fid).get("dedup_target_id") == sid
        assert set(mc._point_source_urls(proj, sid)) == {SRC_A, SRC_B, gamma}
    elif change == "version" or phase == "crash":
        assert graph._get_point(fid).get("dedup_reviewed") is None
        assert mc._fold_provenance(proj, fid)[1][SRC_B] != mc._fold_provenance(proj, sid)[1][SRC_B]
    else:
        assert gamma in mc._point_source_urls(proj, sid)


@pytest.mark.parametrize("phase", ["before", "after"])
@pytest.mark.parametrize("change", ["identity", "version", "incomplete"])
def test_survivor_snapshot_must_match_at_both_boundaries(graph, monkeypatch, phase, change):
    # Hold the URLs fixed so the ID and read-version checks stand alone.
    proj = graph._get_proj()
    sid = _add_point(graph, LIMIT, SRC_A, confidence=0.65)
    fid = _add_point(graph, LIMIT, SRC_B)
    read = mc._fold_provenance
    save = mc._save_pair_progress
    attach = graph._fold_source_evidence
    attached = []
    journaled = []

    def checkpoint(projection, progress):
        save(projection, progress)
        journaled.append(progress.get("fold"))

    def transfer(*args, **kwargs):
        attached.append(args[0])
        return attach(*args, **kwargs)

    def concurrent_read(projection, pid):
        edges, versions, complete = read(projection, pid)
        if pid == sid and journaled and bool(attached) == (phase == "after"):
            if change == "identity":
                edges["replacement"] = edges.pop(next(iter(edges)))
            elif change == "version":
                versions[SRC_A] = "new-read"
            elif phase == "before":
                return {}, {}, False
            else:
                complete = False
        return edges, versions, complete

    monkeypatch.setattr(mc, "_save_pair_progress", checkpoint)
    monkeypatch.setattr(mc, "_fold_provenance", concurrent_read)
    monkeypatch.setattr(graph, "_fold_source_evidence", transfer)
    result = run_retrospective_reconciliation(graph)
    assert attached == ([] if phase == "before" else [sid])
    assert result["assessments"][0]["action"] == "fold_failed"
    assert graph._get_point(fid).get("dedup_reviewed") is None
    assert mc._read_pair_progress(proj).get("fold", {}).get("folded") == fid


def test_confirmation_rechecks_claim_kind():
    left = {"point_kind": "statement", "content": LIMIT}
    right = dict(left, point_kind="decision")
    verdict = mc._confirm_reconciliation_verdict({"verdict": "duplicate"}, left, right, shared_anchor_names=set())
    assert verdict == {"verdict": "abstain", "confirmed": False}


def test_retry_rechecks_url_bindings_after_slot_selection(graph, monkeypatch):
    proj = graph._get_proj()
    for url in (SRC_A, SRC_B):
        _add_point(graph, LIMIT, url)
    with monkeypatch.context() as patch:
        patch.setattr(graph, "_fold_source_evidence", Mock(side_effect=RuntimeError("interrupt")))
        run_retrospective_reconciliation(graph)
    pending = mc._read_pair_progress(proj)["fold"]
    assert set(pending["urls"].values()) == {SRC_A, SRC_B}
    eligible = mc._pending_fold_eligible

    def swap(*args):
        assert eligible(*args)
        mc._graph_query(proj.g, "MATCH (s:Source) WHERE s.url IN [$a, $b] "
                        "SET s.url=CASE WHEN s.url=$a THEN $b ELSE $a END", {"a": SRC_A, "b": SRC_B})
        return True

    monkeypatch.setattr(mc, "_pending_fold_eligible", swap)
    transfer = Mock()
    monkeypatch.setattr(graph, "_fold_source_evidence", transfer)
    result = run_retrospective_reconciliation(graph)
    assert result["assessments"][0]["action"] == "incompatible_source_reads"
    transfer.assert_not_called()


@pytest.fixture
def valid_fold_journal(monkeypatch):
    # Model a partial transfer with one fully attached incoming Source.
    pair = ("s", "f")
    points = {pid: dict(content=LIMIT, point_kind="statement", context=(), reviewed=None) for pid in pair}
    anchors = {pid: ["kestrel"] for pid in pair}
    sources = {"s": {"a", "b"}, "f": {"b"}}
    meta = {"a": {"url": SRC_A}, "b": {"url": SRC_B}}
    entry = {"survivor": "s", "folded": "f", "to": ["a"], "from": ["b"],
             "urls": {"a": SRC_A, "b": SRC_B},
             "metadata": mc._fold_metadata(pair, points, anchors), "reads": {SRC_A: None, SRC_B: None}}

    def provenance(proj, pid):
        edges = {i: meta[i]["url"] for i in sources[pid]}
        return edges, dict.fromkeys(edges.values()), True

    monkeypatch.setattr(mc, "_fold_provenance", provenance)
    assert mc._pending_fold_eligible(None, entry, points, anchors, sources, meta)
    return entry, points, anchors, sources, meta


@pytest.mark.parametrize("change", [
    "point_kind", "context", "anchors", "content", "reviewed", "dependent", "missing",
    "removed_source", "unrelated_source", "changed_incoming", "legacy",
])
def test_fold_journal_revalidates_even_matching_metadata(change, valid_fold_journal):
    # Model a partial transfer. Even a matching digest cannot independently
    # authorize a replay if the journal describes an ineligible pair.
    pair = ("s", "f")
    entry, points, anchors, sources, meta = valid_fold_journal
    if change == "point_kind":
        points["f"]["point_kind"] = "decision"
    elif change == "context":
        points["s"]["context"] = ("other",)
    elif change == "anchors":
        anchors["f"] = []
    elif change == "content":
        points["s"]["content"] = "Draft: " + LIMIT
    elif change == "reviewed":
        points["f"]["reviewed"] = "reject"
    elif change == "dependent":
        entry["to"] = ["a", "b"]
    elif change == "missing":
        del points["f"]
    elif change == "removed_source":
        sources["s"].remove("a")
    elif change == "unrelated_source":
        sources["s"].add("c")
    elif change == "changed_incoming":
        sources["f"].add("c")
    else:
        del entry["metadata"]
    if change not in {"legacy", "missing"}:
        entry["metadata"] = mc._fold_metadata(pair, points, anchors)
    assert not mc._pending_fold_eligible(None, entry, points, anchors, sources, meta)


@pytest.mark.parametrize("change", ["non_mapping", "empty_url", "extra_read", "s", "f",
                                    "no_urls", "snapshot_swap", "live_swap"])
def test_pending_fold_requires_authoritative_read_set(change, valid_fold_journal, monkeypatch):
    entry, points, anchors, sources, meta = valid_fold_journal
    if change == "non_mapping":
        entry["reads"] = [SRC_A, SRC_B]
    elif change == "empty_url":
        meta["b"]["url"] = ""
        entry["urls"]["b"] = ""
        entry["reads"] = {SRC_A: None, "": None}
    elif change == "no_urls":
        del entry["urls"]
    elif change == "snapshot_swap":
        meta["a"], meta["b"] = meta["b"], meta["a"]
        read = Mock(wraps=mc._fold_provenance)
        monkeypatch.setattr(mc, "_fold_provenance", read)
    elif change == "live_swap":
        read = mc._fold_provenance

        def swapped(proj, pid):
            edges, versions, complete = read(proj, pid)
            if pid == "s":
                edges["a"], edges["b"] = edges["b"], edges["a"]
            return edges, versions, complete

        monkeypatch.setattr(mc, "_fold_provenance", swapped)
    elif change == "extra_read":
        entry["reads"]["unused"] = None
    else:
        read = mc._fold_provenance

        def missing_edge(proj, pid):
            edges, versions, complete = read(proj, pid)
            if pid == change:
                del edges["b"]
                del versions[SRC_B]
            return edges, versions, complete

        monkeypatch.setattr(mc, "_fold_provenance", missing_edge)
    assert not mc._pending_fold_eligible(None, entry, points, anchors, sources, meta)
    if change == "snapshot_swap":
        assert not read.called


@pytest.mark.parametrize("change", ["point_kind", "context", "anchors", "content"])
def test_fold_journal_binds_both_endpoints_to_original_metadata(change, valid_fold_journal):
    pair = ("s", "f")
    entry, points, anchors, sources, meta = valid_fold_journal
    for pid in pair:
        if change == "anchors":
            anchors[pid] = ["heron"]
        else:
            points[pid][change] = {"point_kind": "decision", "context": ("other",), "content": OTHER}[change]
    assert not mc._pending_fold_eligible(None, entry, points, anchors, sources, meta)


@pytest.mark.parametrize("change", ["pointKind='decision'", "scope='other'", "anchor",
                                     pytest.param("incoming_version", id="r17-incoming-version"),
                                     pytest.param("survivor_version", id="r17-survivor-version"),
                                     pytest.param("incoming_url", id="r17-incoming-url"),
                                     pytest.param("swap", id="r18-url-swap"),
                                     "content='Draft: Kestrel reports.'", "dedup_reviewed='reject'"])
def test_interrupted_fold_discards_stale_eligibility(graph, monkeypatch, change):
    proj = graph._get_proj()
    for url in (SRC_A, SRC_B):
        _add_point(graph, LIMIT, url)

    def interrupt(*args, **kwargs):
        raise RuntimeError("interrupted before attachment")

    with monkeypatch.context() as patch:
        patch.setattr(graph, "_fold_source_evidence", interrupt)
        first = run_retrospective_reconciliation(graph)
    attempt, = first["folds"]
    sid, fid = attempt["survivor_id"], attempt["folded_id"]
    assert not attempt["written"] and attempt["source_fold_error"] == "RuntimeError"
    assert mc._read_pair_progress(proj).get("fold", {}).get("folded") == fid
    before = mc._point_source_urls(proj, sid)
    assert len(before) == 1
    if change.endswith("_version"):
        mc._graph_query(proj.g, "MATCH (p:Point {id:$id})-[r:extractedFrom]->(:Source) "
                        "SET r.sourceVersion='new-read'", {"id": sid if change == "survivor_version" else fid})
    elif change == "anchor":
        entity = graph.create_entity("object", "Kestrel")["node"]["id"]
        graph.link_entities("aboutObject", fid, entity)
    elif change not in {"incoming_url", "swap"}:
        mc._graph_query(proj.g, f"MATCH (p:Point {{id:$id}}) SET p.{change}", {"id": fid})
    # Only u is dirty in this pass. A stale retry would displace (u, v)
    # and leave a non-empty journal while (u, w) keeps the scan open.
    _posting_points(graph, ["u"], "Pine timeout is 10 seconds.", SRC_A, "2090-01-01", in_scope="u")
    _posting_points(graph, ["v", "w"], "Pine timeout is 20 seconds.", SRC_B, "2091-01-01")
    if change == "incoming_url":
        mc._graph_query(proj.g, "MATCH (p:Point {id:$id})-[:extractedFrom]->(s:Source) "
                        "SET s.url='https://docs.test/changed'", {"id": fid})
    if change == "swap":
        mc._graph_query(proj.g, "MATCH (s:Source) WHERE s.url IN [$a, $b] "
                        "SET s.url=CASE WHEN s.url=$a THEN $b ELSE $a END", {"a": SRC_A, "b": SRC_B})
        assert mc._point_source_urls(proj, fid) == before
        before = mc._point_source_urls(proj, sid)
    budget = ConsolidationBudget(max_reconciliation_points=1, max_reconciliation_pairs=1)
    retry = run_retrospective_reconciliation(graph, budget=budget, since="2089-01-01")
    assert [(a["claim_a_id"], a["claim_b_id"]) for a in retry["assessments"]] == [("u", "v")]
    assert retry["duplicates_folded"] == 0
    assert mc._point_source_urls(proj, sid) == before
    assert graph._get_point(sid).get("dedup_reviewed") is None
    assert graph._get_point(fid).get("dedup_reviewed") == ("reject" if "reject" in change else None)
    progress = mc._read_pair_progress(proj)
    assert progress.get("fold") == {} and progress.get("points", {}).get("u")
    assert [row[:2] for row in progress["examined"]] == [["u", "v"]]


@pytest.mark.parametrize(("source", "budget"), [(SRC_A, 1), (SRC_B, 0)])
def test_fold_requires_independent_source_and_write_budget(graph, source, budget):
    ids = [_add_point(graph, LIMIT, s) for s in (SRC_A, source)]
    run_retrospective_reconciliation(graph, budget=ConsolidationBudget(max_proposals=budget))
    assert [(graph._get_point(i).get("dedup_reviewed"), mc._point_source_urls(graph._get_proj(), i))
            for i in ids] == [(None, [SRC_A]), (None, [source])]


def test_shared_decision_veto_blocks_confirmed_duplicate(graph, monkeypatch):
    ids = [_add_point(graph, LIMIT, url) for url in (SRC_A, SRC_B)]
    calls = []

    def refuse(point, priors, **kwargs):
        calls.append({point["id"], priors[0]["id"]})
        return dedup_service.DedupDecision(
            outcome=dedup_service.DedupOutcome.SUPERSEDE, prior_id=priors[0]["id"],
        )

    monkeypatch.setattr(dedup_service, "resolve_claim", refuse)
    run_retrospective_reconciliation(graph)
    assert set(ids) in calls
    assert [(graph._get_point(i).get("dedup_reviewed"), mc._point_source_urls(graph._get_proj(), i))
            for i in ids] == [(None, [SRC_A]), (None, [SRC_B])]


@pytest.mark.parametrize(("bad", "expected"), [
    ("dsn", ("failed", ["configuration"])),
    ("fts", ("degraded", ["fts"])),
    ("vector", ("degraded", ["vector"])),
    ("both", ("failed", ["fts", "vector"])),
    ("empty", ("ok", [])),
])
def test_record_failures_hold_watermark_until_retry(graph, monkeypatch, bad, expected):
    _add_point(graph, LIMIT, SRC_A)

    def leg(name):
        def search(*args, **kwargs):
            if bad in (name, "both"):
                raise RuntimeError("record unavailable")
            return []
        return search

    with monkeypatch.context() as patch:
        patch.setenv("TORTOISE_RECORD_DSN", "invalid" if bad == "dsn" else "postgresql://stub/test")
        patch.setattr(record_vector, "_resolve_scope", lambda carried: object())
        patch.setattr(record_lexical, "text_search", leg("fts"))
        patch.setattr(record_vector, "vector_search", leg("vector"))
        patch.setattr(embeddings_mod, "embedding_is_warm", lambda: True)
        patch.setattr(embeddings_mod, "compute_embedding", lambda text: [1.0])
        result = run_retrospective_reconciliation(graph)
    assert (result["backend"] != "embedded_blocking",
            mc._read_reconciliation_watermark(graph._get_proj()) is not None,
            run_retrospective_reconciliation(graph)["dirty_points"]) == (True, bad == "empty", int(bad != "empty"))
    assert (result["retrieval_state"], result["failed_legs"]) == expected


def test_invalid_record_configuration_cannot_checkpoint_an_empty_graph(graph, monkeypatch):
    monkeypatch.setenv("TORTOISE_RECORD_DSN", "invalid")
    result = run_retrospective_reconciliation(graph)
    assert (result["retrieval_state"], mc._read_reconciliation_watermark(graph._get_proj())) == (
        "failed", None)


def test_worker_binds_graph_and_record_from_one_default_row(tmp_path, monkeypatch):
    from tortoise import hosted_api, supabase_control

    sdks = {name: _open_sdk(tmp_path, name) for name in ("graph_a", "graph_b")}
    observed = []
    defaults = iter([("graph_a", "id_a"), ("graph_b", "id_b")])

    def cycle(sdk):
        seeds = dedup_service.record_claim_seed_ids(sdk, content=LIMIT)
        observed.append((next(name for name, obj in sdks.items() if obj is sdk), seeds))
        return {}

    try:
        monkeypatch.setattr(supabase_control, "is_supabase_enabled", lambda: True)
        monkeypatch.setattr(hosted_api, "_iter_registered_orgs", lambda: [{"org_id": "org", "graph_name": "old"}])
        monkeypatch.setattr(hosted_api, "_org_default_graph", lambda org: next(defaults))
        monkeypatch.setattr(hosted_api, "_org_sdk_from_name", lambda org, name: sdks[name])
        monkeypatch.setattr(mc, "run_consolidation_cycle", cycle)
        monkeypatch.setenv("TORTOISE_RECORD_DSN", "postgresql://stub/test")
        monkeypatch.setattr(record_lexical, "text_search", lambda scope, *a, **kw: [(scope.org_id + scope.graph_id, 1)])
        monkeypatch.setattr(embeddings_mod, "embedding_is_warm", lambda: False)
        for _ in range(2):
            hosted_api._memory_consolidation_sweep_pass()
        assert observed == [("graph_a", ["orgid_a"]), ("graph_b", ["orgid_b"])]
    finally:
        for sdk in sdks.values():
            sdk.close()


def test_clarify_admits_highest_voi_and_only_canonical_sources(graph):
    ids = []
    for i, name in enumerate(("Alder", "Birch", "Cedar", "Dogwood", "Elm", "Kestrel")):
        # Lower VOI pairs have additional matching words and rank ahead on retrieval.
        subject = name if i == 5 else f"{name} Enterprise Messaging Platform"
        eid = graph.create_entity("object", subject)["node"]["id"]
        ids.append({_add_point(graph, text.replace("Kestrel", subject), url,
                               confidence=0.9 if i == 5 else 0.65, about=[eid])
                    for text, url in ((LIMIT, SRC_A), (OTHER, SRC_B))})
    rec = run_retrospective_reconciliation(graph)
    items = list_clarify_queue(graph, limit=20)["items"]
    assert (rec["nands_clarified"], [it["voi_score"] for it in items], set(items[0]["entity_ids"])) == (
        5, [0.096] + [0.084] * 4, ids[-1])
    real = sorted(row[0] for row in graph._get_proj().g.ro_query(
        "MATCH (s:Source) WHERE s.url IN $urls RETURN s.id", params={"urls": [SRC_A, SRC_B]}).result_set)
    assert len(real) == 2
    assert [(it["source_ids"], it["payload"]["source_ids"]) for it in items] == [(real, real)] * 5


@pytest.mark.parametrize("change", ["status='outdated'", "outdated=true", "isClosed=true", "pipelineSlot='terminal'"])
def test_terminal_points_are_excluded(graph, change):
    pid = _add_point(graph, LIMIT, SRC_A)
    live = _add_point(graph, OTHER, SRC_B)
    mc._graph_query(graph._get_proj().g, f"MATCH (p:Point {{id:$id}}) SET p.{change}", params={"id": pid})
    run_retrospective_reconciliation(graph)
    assert ([row["id"] for row in mc._load_reconciliation_points(graph._get_proj())[0]],
            _nand_pairs(graph, [pid, live])) == ([live], set())


@pytest.mark.parametrize("side", [0, 1])
def test_recheck_both_endpoints_at_write(graph, monkeypatch, side):
    ids = sorted([_add_point(graph, LIMIT, SRC_A), _add_point(graph, OTHER, SRC_B)])
    confirm = mc._confirm_reconciliation_verdict

    def expire(*args, **kwargs):
        result = confirm(*args, **kwargs)
        mc._graph_query(graph._get_proj().g, "MATCH (p:Point {id:$id}) SET p.outdated=true", params={"id": ids[side]})
        return result

    monkeypatch.setattr(mc, "_confirm_reconciliation_verdict", expire)
    run_retrospective_reconciliation(graph)
    assert (graph._get_point(ids[side]).get("outdated"), _nand_pairs(graph, ids)) == (True, set())


def test_source_only_updates_drain_across_capped_cycles(graph):
    _add_point(graph, "The garden planning workshop is on Monday.", SRC_A)
    _add_point(graph, "Lighthouse maintenance is scheduled for Tuesday.", SRC_A)
    run_retrospective_reconciliation(graph)
    mc._graph_query(
        graph._get_proj().g,
        "MATCH (s:Source {url:$url}) SET s.updatedAt = $ts",
        {"url": SRC_A, "ts": mc._now_utc(None).isoformat()},
    )
    budget = ConsolidationBudget(max_reconciliation_points=1)
    passes = [run_retrospective_reconciliation(graph, budget=budget) for _ in range(3)]
    assert [(p["dirty_points"], p["dirty_points_truncated"]) for p in passes] == [
        (1, True), (1, False), (0, False),
    ]


def test_partial_attachment_witness_applies_only_to_its_own_retry(graph, monkeypatch):
    ids = [_add_point(graph, LIMIT, url) for url in (SRC_A, SRC_B)]
    attach = graph._fold_source_evidence

    def interrupted(*args, **kwargs):
        attach(*args, **kwargs)
        raise RuntimeError("interrupted after transfer")

    with monkeypatch.context() as patch:
        patch.setattr(graph, "_fold_source_evidence", interrupted)
        attempt = run_retrospective_reconciliation(graph)["folds"][0]
    (folded_source,) = mc._point_source_urls(graph._get_proj(), attempt["folded_id"])
    ids.append(_add_point(graph, OTHER, folded_source))
    result = run_retrospective_reconciliation(graph)
    assert (result["duplicates_folded"], _nand_pairs(graph, ids)) == (1, set())


def test_repair_provenance_after_edge_before_property_failure(graph, monkeypatch):
    for url in (SRC_A, SRC_B):
        mc._graph_query(graph._get_proj().g,
                        "MATCH (s:Source {url:$url}) SET s.contentHash = $version",
                        {"url": url, "version": "v1"})
        _add_point(graph, LIMIT, url)
    original = graph._graph_write_with_retry

    def interrupt(write, **kwargs):
        if kwargs.get("what") == "create_point dedup provenance prop":
            raise RuntimeError("interrupted before provenance property")
        return original(write, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(graph, "_graph_write_with_retry", interrupt)
        first = run_retrospective_reconciliation(graph)["folds"][0]
    sid = first["survivor_id"]
    assert (first["written"], set(mc._point_source_urls(graph._get_proj(), sid)),
            graph._get_point(first["folded_id"]).get("dedup_reviewed")) == (False, {SRC_A, SRC_B}, None)
    result = run_retrospective_reconciliation(graph)
    restored = graph._get_point(sid)
    assert (result["duplicates_folded"], set(restored.get("extractedFromAll") or ()),
            dict(restored.get("sourceVersionTransit") or ())) == (
        1, {SRC_A, SRC_B}, {SRC_A: "v1", SRC_B: "v1"})


@pytest.mark.parametrize("dirty_cap", [1, 2])
def test_dense_progress_survives_unrelated_edits(graph, dirty_cap):
    g = graph._get_proj().g
    eid = graph.create_entity("object", "Kestrel")["node"]["id"]
    root = _add_point(graph, LIMIT, SRC_A, about=[eid])
    unrelated = _add_point(graph, "Distant mountains.", SRC_A)
    mc._graph_query(g, "MATCH (p:Point {id:$id}) SET p.id = 'a', p.updatedAt = '2090-01-01'",
                    {"id": root})
    # All peers share one predicate and anchor. Only the 33rd shares scope.
    mc._graph_query(
        g, "MATCH (e {id:$eid}), (s:Source {url:$url}) UNWIND $ids AS pid "
        "CREATE (p:Point {id:pid, pointKind:'statement', content:$text, updatedAt:'2091-01-01'}) "
        "CREATE (p)-[:extractedFrom]->(s), (p)-[:aboutObject]->(e) "
        "SET p.scope = CASE WHEN pid = 'b032' THEN null ELSE 'other' END",
        {"eid": eid, "url": SRC_B, "text": OTHER, "ids": [f"b{i:03d}" for i in range(205)]},
    )
    budget = ConsolidationBudget(max_reconciliation_points=dirty_cap, max_reconciliation_pairs=32, max_proposals=1)
    for n in (1, 2):
        mc._graph_query(g, "MATCH (p:Point {id:$id}) SET p.updatedAt = $ts",
                        {"id": unrelated, "ts": f"2090-02-0{n}"})
        result = run_retrospective_reconciliation(graph, budget=budget)
        assert result["dirty_points"] == dirty_cap
        if n == 1:
            assert [a["claim_b_id"] for a in result["assessments"]] == [f"b{i:03d}" for i in range(32)]
    assert _nand_pairs(graph, ["a", "b032"]) == {frozenset(("a", "b032"))}


def test_edited_shared_pair_yields_to_unattempted_conflict(graph):
    g = graph._get_proj().g
    third = "https://docs.test/gamma"
    graph.register_source(third, "document")
    for pid, text, url, year in (("a", LIMIT, SRC_A, 2089), ("b", OTHER, SRC_B, 2090),
                                 ("c", LIMIT.replace("100", "500"), third, 2091)):
        created = _add_point(graph, text, url)
        mc._graph_query(g, "MATCH (p:Point {id:$id}) SET p.id=$pid, p.updatedAt=$ts",
                        {"id": created, "pid": pid, "ts": f"{year}-01-01"})
    # All three pairs tie on score. Both queues start with (a, b), but
    # only (b, c) refers to the same scope.
    budget = ConsolidationBudget(max_reconciliation_points=2, max_reconciliation_pairs=1)
    for day, expected in ((1, ("a", "b", "abstain")), (2, ("b", "c", "contradiction"))):
        mc._graph_query(g, "MATCH (p:Point {id:'a'}) SET p.updatedAt=$ts, p.scope='other'",
                        {"ts": f"2089-02-0{day}"})
        result = run_retrospective_reconciliation(graph, budget=budget)
        assert result["dirty_points"] == 2
        assert [(a["claim_a_id"], a["claim_b_id"], a["verdict"]) for a in result["assessments"]] == [expected]
    assert _nand_pairs(graph, ["a", "b", "c"]) == {frozenset(("b", "c"))}


@pytest.mark.parametrize(("change", "reset"), [
    ("same_source", False), ("skipped_token", False), ("peer_version", False),
    ("own_version", True), ("order", True), ("eligibility", True),
])
def test_dense_cursor_tracks_only_active_eligible_order(change, reset):
    points = [{"id": str(i), "content": "Kestrel reports."} for i in range(210)]
    anchors = {p["id"]: ["kestrel"] for p in points}
    sources = {p["id"]: {SRC_B} for p in points}
    sources["0"] = sources["1"] = {SRC_A}
    versions = {p["id"]: p["id"] for p in points}
    points[2]["content"] = "Kestrel maintenance reports."
    _, _, first = mc._generate_reconciliation_pairs(
        None, points, ["0"], anchors, max_pairs=32, sources=sources, versions=versions)
    if change == "same_source":
        points.pop(1)
    elif change == "skipped_token":
        # The anchor and predicate postings are unchanged for 0. The dense
        # 'kestrel' posting is skipped because the anchor already covers it.
        points[2]["content"] = "Reports."
    elif change == "peer_version":
        versions["2"] = "edited"
    elif change == "own_version":
        versions["0"] = "edited"
    elif change == "order":
        points[2], points[3] = points[3], points[2]
    else:
        sources["2"] = {SRC_A}
    _, _, resumed = mc._generate_reconciliation_pairs(
        None, points, ["0"], anchors, max_pairs=32, sources=sources, versions=versions,
        progress={"points": first.next_points})
    assert resumed.points["0"]["page"] == (0 if reset else 1)


def _posting_points(graph, ids, content, url, timestamp, *, in_scope=None):
    mc._graph_query(
        graph._get_proj().g,
        "MATCH (s:Source {url:$url}) UNWIND $ids AS pid "
        "CREATE (p:Point {id:pid, pointKind:'statement', content:$text, updatedAt:$timestamp}) "
        "CREATE (p)-[:extractedFrom]->(s) "
        "SET p.scope = CASE WHEN pid = $in_scope THEN null ELSE 'other' END",
        {"url": url, "ids": ids, "text": content, "timestamp": timestamp, "in_scope": in_scope},
    )


def test_anchor_skips_tokens_only_above_eligible_cap():
    # The dense anchor contributes only its first 32 peers. All 149 eligible
    # token peers should still be visible despite two same-source members.
    points = [{"id": f"p{i:03d}", "content": "Kestrel reports." if i < 151 else "Other details."}
              for i in range(210)]
    points[0]["content"] = "Kestrel timeout."
    sources = {p["id"]: {SRC_A if i < 2 else SRC_B} for i, p in enumerate(points)}
    anchors = {p["id"]: ["shared"] for p in points}
    pairs, truncated, _ = mc._generate_reconciliation_pairs(
        None, points, ["p000"], anchors, sources=sources, max_pairs=200)
    assert truncated and {b for _, b in pairs} == {f"p{i:03d}" for i in range(2, 151)}


def test_deferred_turn_revalidates_and_respects_attempts():
    points = [{"id": pid, "content": LIMIT, "point_kind": "decision" if pid == "d" else "statement"}
              for pid in "abcdefgh"]
    sources = {pid: {SRC_A if pid in "ac" else SRC_B} for pid in "abcdefgh"}
    progress = {"deferred": [["a", pid] for pid in "bcdefghz"], "attempts": [["a", "b", 1]]}
    # c shares a source, d has another kind, e another anchor, f was
    # resolved and z disappeared. No active cursor should be needed.
    pairs, truncated, coverage = mc._generate_reconciliation_pairs(
        None, points, [], {"e": ["other"]}, sources=sources, max_pairs=2,
        progress=progress, exclude_pairs={("a", "f")})
    assert pairs == [("a", "g"), ("a", "h")]
    assert truncated and coverage.more_pairs and coverage.deferred == {("a", "b")}


def test_deferred_turn_shares_budget_with_active_point():
    points = [{"id": pid, "content": LIMIT} for pid in "abcdef"]
    anchors = {pid: ["active"] for pid in "abc"}
    pairs, truncated, coverage = mc._generate_reconciliation_pairs(
        None, points, ["a"], anchors, max_pairs=2, progress={"deferred": [["d", "e"], ["d", "f"]]})
    assert set(pairs) == {("a", "b"), ("d", "e")}
    assert truncated and coverage.deferred == {("d", "f")} and coverage.point_more_pairs["a"]


def test_same_source_edit_cannot_shrink_eligible_page(graph):
    _posting_points(graph, ["a"], "Fund A takes 60% of the 2027 budget.", SRC_A, "2090-01-01", in_scope="a")
    peer = "Fund B takes 70% of the 2027 budget."
    _posting_points(graph, ["sibling"], peer, SRC_A, "2091-01-01")
    _posting_points(graph, [f"b{i:03d}" for i in range(149)], peer, SRC_B, "2092-01-01", in_scope="b032")
    budget = ConsolidationBudget(max_reconciliation_points=1, max_reconciliation_pairs=32)
    first = run_retrospective_reconciliation(graph, budget=budget)
    assert [a["claim_b_id"] for a in first["assessments"]] == [f"b{i:03d}" for i in range(32)]
    # Raw token posting shrinks from 151 to 150. Eligible membership remains 149.
    mc._graph_query(graph._get_proj().g, "MATCH (p:Point {id:'sibling'}) SET p.content='Other reports.'", {})
    second = run_retrospective_reconciliation(graph, budget=budget)
    assert [a["claim_b_id"] for a in second["assessments"]] == [f"b{i:03d}" for i in range(32, 64)]
    assert _nand_pairs(graph, ["a", "b032"]) == {frozenset(("a", "b032"))}


def _defer_shared_budget_pair(graph):
    left = "Fund A takes 60% of the 2027 budget."
    right = "Fund B takes 70% of the 2027 budget."
    # a and b lead the dirty batch. For a, the 37th eligible hit is b. For b,
    # 36 predicate matches rank ahead of a. Both reach the pair on pass 9.
    _posting_points(graph, ["a"], left, SRC_A, "2090-01-01", in_scope="a")
    _posting_points(graph, ["b"], right, SRC_B, "2091-01-01", in_scope="b")
    _posting_points(graph, [f"a{i:03d}" for i in range(36)], right, SRC_B, "2088-01-01")
    _posting_points(graph, [f"d{i:03d}" for i in range(36)], right, SRC_A, "2088-01-01")
    _posting_points(graph, [f"z{i:03d}" for i in range(160)], right, SRC_B, "2092-01-01")
    budget = ConsolidationBudget(max_reconciliation_points=2, max_reconciliation_pairs=8)
    proj = graph._get_proj()
    for cycle in range(1, 10):
        result = run_retrospective_reconciliation(graph, since="2089-01-01", budget=budget)
        assert result["dirty_points"] == 2 and result["candidate_pairs"] <= 8
        if cycle == 8:
            assert mc._read_pair_progress(proj)["points"]["a"]["page"] == 1
        if cycle == 9:
            assert mc._read_pair_progress(proj)["points"]["b"]["complete"]
            assert mc._read_pair_progress(proj)["deferred"] == [["a", "b"]]
            assert not _nand_pairs(graph, ["a", "b"])
    return budget


def test_shared_pair_survives_restart_of_responsible_cursor(graph):
    budget = _defer_shared_budget_pair(graph)
    proj = graph._get_proj()
    mc._graph_query(proj.g, "MATCH (p:Point {id:'a'}) SET p.updatedAt='2090-02-01'", {})
    result = run_retrospective_reconciliation(graph, since="2089-01-01", budget=budget)
    assert result["dirty_points"] == 2 and result["candidate_pairs"] <= 8
    assert _nand_pairs(graph, ["a", "b"]) == {frozenset(("a", "b"))}
    assert not mc._read_pair_progress(proj).get("deferred")


@pytest.mark.parametrize("outcome", [
    "abstain", "reject", "incompatible_source_reads", "fold", "clarify", "nand_written",
])
def test_carried_outcome_retires_only_its_own_pair(graph, monkeypatch, outcome):
    proj = graph._get_proj()
    other = LIMIT if outcome in {"fold", "reject", "incompatible_source_reads"} else OTHER
    for pid, text, source in (("a", LIMIT, SRC_A), ("b", other, SRC_B)):
        created = _add_point(graph, text, source, confidence=0.9 if outcome == "clarify" else 0.5)
        mc._graph_query(proj.g, "MATCH (p:Point {id:$old}) SET p.id=$pid", {"old": created, "pid": pid})
    if outcome == "abstain":
        mc._graph_query(proj.g, "MATCH (p:Point {id:'b'}) SET p.scope='other'", {})
    if outcome == "reject":
        mc._graph_query(proj.g, "MATCH (p:Point {id:'b'}) SET p.dedup_reviewed='reject'", {})
    if outcome == "incompatible_source_reads":
        shared = "https://docs.test/shared"
        graph.register_source(shared, "document")
        mc._graph_query(proj.g, "MATCH (s:Source {url:$url}), (p:Point) WHERE p.id IN ['a','b'] "
                        "CREATE (p)-[:extractedFrom {sourceVersion:p.id}]->(s)", {"url": shared})
    _posting_points(graph, ["u"], LIMIT, SRC_A, "2090-01-01")
    _posting_points(graph, ["v"], OTHER, SRC_B, "2091-01-01")
    mc._save_pair_progress(proj, {"deferred": [["a", "b"], ["u", "v"]]})
    checkpoints = []
    save = mc._save_pair_progress

    def capture(proj, progress):
        save(proj, progress)
        checkpoints.append(mc._read_pair_progress(proj))

    monkeypatch.setattr(mc, "_save_pair_progress", capture)
    result = run_retrospective_reconciliation(
        graph, since="2199-01-01", budget=ConsolidationBudget(max_reconciliation_pairs=1))
    assessment, = result["assessments"]
    assert assessment["action"] == ("abstain" if outcome == "reject" else outcome)
    assert checkpoints and all(c["deferred"] == [["u", "v"]] for c in checkpoints)
    if outcome == "fold":
        assert checkpoints[0]["fold"] and not checkpoints[-1]["fold"]
        assert result["duplicates_folded"] == 1
    if outcome in {"abstain", "reject", "incompatible_source_reads"}:
        assert [x[:2] for x in checkpoints[-1]["examined"]] == [["a", "b"]]


def test_fold_checkpoint_preserves_unfinished_carried_pair(graph, monkeypatch):
    budget = _defer_shared_budget_pair(graph)
    proj = graph._get_proj()
    # u and the restarting a lead the dirty batch. b has a completed cursor.
    for pid, source, ts in (("u", SRC_A, "2089-06-01"), ("v", SRC_B, "2093-01-01")):
        created = _add_point(graph, LIMIT, source)
        mc._graph_query(proj.g, "MATCH (p:Point {id:$old}) SET p.id=$pid, p.updatedAt=$ts",
                        {"old": created, "pid": pid, "ts": ts})

    def cycle(day):
        mc._graph_query(proj.g, "MATCH (p:Point {id:'a'}) SET p.updatedAt=$ts, p.scope=null",
                        {"ts": f"2090-02-{day}"})
        return run_retrospective_reconciliation(graph, since="2089-01-01", budget=budget)

    current = mc._pair_current

    def edit_before_write(proj, left, right, anchors):
        if (left["id"], right["id"]) == ("a", "b"):
            mc._graph_query(proj.g, "MATCH (p:Point {id:'a'}) SET p.scope='changed'", {})
        return current(proj, left, right, anchors)

    def interrupt(*args, **kwargs):
        raise RuntimeError("attachment interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(mc, "_pair_current", edit_before_write)
        patch.setattr(graph, "_fold_source_evidence", interrupt)
        tenth = cycle(10)
    actions = {(a["claim_a_id"], a["claim_b_id"]): a["action"] for a in tenth["assessments"]}
    assert (actions["a", "b"], actions["u", "v"]) == ("stale", "fold_failed")
    assert mc._read_pair_progress(proj)["deferred"] == [["a", "b"]]

    class Crash(BaseException):
        pass

    def crash_after_checkpoint(*args, **kwargs):
        raise Crash

    with monkeypatch.context() as patch, pytest.raises(Crash):
        patch.setattr(mc, "_apply_reconciliation_fold", crash_after_checkpoint)
        cycle(11)
    saved = mc._read_pair_progress(proj)
    entry = saved.get("fold", {})
    assert (entry.get("survivor"), entry.get("folded")) == ("u", "v")
    assert ["a", "b", 2] in saved["attempts"]
    assert saved["deferred"] == [["a", "b"]]
    assert not _nand_pairs(graph, ["a", "b"])
    recovered = cycle(12)
    assert recovered["duplicates_folded"] == 1 and graph._get_point("v")["dedup_reviewed"] == "merge"
    assert _nand_pairs(graph, ["a", "b"]) == {frozenset(("a", "b"))}
    assert not mc._read_pair_progress(proj).get("deferred")


@pytest.mark.parametrize("same_source", [True, False])
def test_shared_token_edit_does_not_rewind_eligible_posting(graph, same_source):
    g = graph._get_proj().g
    third = "https://docs.test/gamma"
    graph.register_source(third, "document")
    for root, text, url in (("a", "Kestrel maintenance reports.", SRC_A if same_source else third),
                            ("b", LIMIT, SRC_A)):
        pid = _add_point(graph, text, url)
        mc._graph_query(g, "MATCH (p:Point {id:$id}) SET p.id=$root, p.updatedAt='2090-01-01'",
                        {"id": pid, "root": root})
    mc._graph_query(
        g, "MATCH (s:Source {url:$url}) UNWIND $ids AS pid "
        "CREATE (p:Point {id:pid, pointKind:'statement', content:$text, updatedAt:'2091-01-01'}) "
        "CREATE (p)-[:extractedFrom]->(s) "
        "SET p.scope = CASE WHEN pid = 'b032' THEN null ELSE 'other' END",
        {"url": SRC_B, "text": OTHER, "ids": [f"b{i:03d}" for i in range(205)]},
    )
    budget = ConsolidationBudget(max_reconciliation_points=2, max_reconciliation_pairs=32, max_proposals=1)
    visited = set()
    for day in range(1, 4):
        mc._graph_query(g, "MATCH (p:Point {id:'a'}) SET p.updatedAt=$ts", {"ts": f"2089-12-0{day}"})
        result = run_retrospective_reconciliation(graph, budget=budget)
        assert result["dirty_points"] == 2
        peers = {a["claim_b_id"] for a in result["assessments"] if a["claim_a_id"] == "b"}
        assert peers and visited.isdisjoint(peers)
        visited.update(peers)
        if _nand_pairs(graph, ["b", "b032"]):
            break
    assert _nand_pairs(graph, ["b", "b032"]) == {frozenset(("b", "b032"))}


@pytest.mark.parametrize(("max_pairs", "expected"), [(32, [False, False, True]), (64, [False, True])])
def test_busy_sibling_cannot_starve_candidate_33(graph, max_pairs, expected):
    g = graph._get_proj().g
    for root, name, count in (("a", "Pine", 100), ("b", "Kestrel", 205)):
        eid = graph.create_entity("object", name)["node"]["id"]
        pid = _add_point(graph, LIMIT.replace("Kestrel", name), SRC_A, about=[eid])
        mc._graph_query(g, "MATCH (p:Point {id:$id}) SET p.id=$root, p.updatedAt='2090-01-01'",
                        {"id": pid, "root": root})
        mc._graph_query(
            g, "MATCH (e {id:$eid}), (s:Source {url:$url}) UNWIND $ids AS pid "
            "CREATE (p:Point {id:pid, pointKind:'statement', content:$text, updatedAt:'2091-01-01'}) "
            "CREATE (p)-[:extractedFrom]->(s), (p)-[:aboutObject]->(e) "
            "SET p.scope = CASE WHEN pid = 'b032' THEN null ELSE 'other' END",
            {"eid": eid, "url": SRC_B, "text": OTHER.replace("Kestrel", name),
             "ids": [f"{root}{i:03d}" for i in range(count)]},
        )
    dirty_cap = 2
    budget = ConsolidationBudget(max_reconciliation_points=dirty_cap, max_reconciliation_pairs=max_pairs,
                                 max_proposals=1)
    share = max_pairs // dirty_cap
    passes = math.ceil(mc.RECONCILIATION_MAX_CANDIDATES_PER_POINT / share) + 1
    assert passes == len(expected)
    for cycle in range(passes):
        # The busy sibling restarts with a full page of high-ranking candidates.
        mc._graph_query(g, "MATCH (p:Point {id:'a'}) SET p.updatedAt=$ts", {"ts": f"2089-12-0{cycle + 1}"})
        result = run_retrospective_reconciliation(graph, budget=budget)
        assert (result["dirty_points"], result["candidate_pairs"]) == (dirty_cap, max_pairs)
        for root in ("a", "b"):
            assert sum(a["claim_a_id"] == root for a in result["assessments"]) == share
        assert _nand_pairs(graph, ["b", "b032"]) == ({frozenset(("b", "b032"))} if expected[cycle] else set())


@pytest.mark.parametrize("edit_peer", [False, True])
def test_negative_assessment_survives_record_page_transition(graph, monkeypatch, edit_peer):
    root = _add_point(graph, LIMIT, SRC_A)
    peer = _add_point(graph, "Kestrel queue depth measured on weekdays.", SRC_B)
    tail = _add_point(graph, "Unrelated evidence.", SRC_B)
    hits = [(pid, 1.0) for pid in [*(f"missing{i}" for i in range(32)), peer, tail]]
    monkeypatch.setattr(dedup_service, "_record_claim_seed_target", lambda sdk: (object(), "stub"))
    monkeypatch.setattr(embeddings_mod, "embedding_is_warm", lambda: False)
    monkeypatch.setattr(record_lexical, "text_search", lambda scope, kind, q, limit, **kw:
                        hits[:limit] if q == LIMIT else [])
    budget = ConsolidationBudget(max_reconciliation_points=1, max_reconciliation_pairs=1)
    first = run_retrospective_reconciliation(graph, budget=budget)
    if edit_peer:
        mc._graph_query(graph._get_proj().g,
                        "MATCH (p:Point {id:$id}) SET p.updatedAt='2091-01-01', p.content=$text",
                        {"id": peer, "text": OTHER})
        retry = run_retrospective_reconciliation(graph, budget=budget)
        assert retry["nands_written"] == 1
        assert _nand_pairs(graph, [root, peer]) == {frozenset((root, peer))}
    second = run_retrospective_reconciliation(graph, budget=budget)
    for result, expected in ((first, peer), (second, tail)):
        assert [({a["claim_a_id"], a["claim_b_id"]}, a["verdict"])
                for a in result["assessments"]] == [({root, expected}, "abstain")]
    assert first["pairs_truncated"] and not second["pairs_truncated"]


def test_failed_record_leg_holds_only_its_own_cursor(graph, monkeypatch):
    root = _add_point(graph, LIMIT, SRC_A)
    sibling = _add_point(graph, "Unrelated evidence.", SRC_A)
    target = _add_point(graph, OTHER, SRC_B)
    mc._graph_query(graph._get_proj().g, "MATCH (p:Point {id:$id}) SET p.updatedAt='2091-01-01'",
                    {"id": target})
    monkeypatch.setattr(dedup_service, "_record_claim_seed_target", lambda sdk: (object(), "stub"))
    monkeypatch.setattr(embeddings_mod, "embedding_is_warm", lambda: False)
    calls = []

    def search(scope, kind, q, limit, **kw):
        calls.append(q)
        if q != LIMIT:
            raise RuntimeError("sibling retrieval failed")
        return []

    monkeypatch.setattr(record_lexical, "text_search", search)
    budget = ConsolidationBudget(max_reconciliation_points=2)
    for _ in range(2):
        assert run_retrospective_reconciliation(graph, budget=budget)["failed_legs"] == ["fts"]
    assert calls.count(LIMIT) == 1 and calls.count("Unrelated evidence.") == 2
    assert _nand_pairs(graph, [root, sibling, target]) == {frozenset((root, target))}


@pytest.mark.parametrize("leg", ["fts", "vector"])
@pytest.mark.parametrize("copies", [64, 130, 300])
def test_repeated_prefix_does_not_hide_conflict(graph, monkeypatch, leg, copies):
    query = "Fund A takes 60% of the 2027 budget."
    root = _add_point(graph, query, SRC_A)
    target = _add_point(graph, "Fund B takes 70% of the 2027 budget.", SRC_B)
    monkeypatch.setattr(mc, "_blocking_tokens", lambda text: set())
    budget = ConsolidationBudget(max_reconciliation_points=1)
    assert not run_retrospective_reconciliation(graph, budget=budget, dry_run=True)["candidate_pairs"]
    monkeypatch.setattr(dedup_service, "_record_claim_seed_target", lambda sdk: (object(), "stub"))
    monkeypatch.setattr(embeddings_mod, "embedding_is_warm", lambda: leg == "vector")
    monkeypatch.setattr(embeddings_mod, "compute_embedding", lambda text: [1.0] if text == query else [])
    hits = ["same"] * copies + [target]
    monkeypatch.setattr(record_lexical, "text_search", lambda scope, kind, q, limit, **kw:
                        [(pid, 1.0) for pid in hits[:limit]] if leg == "fts" and q == query else [])
    monkeypatch.setattr(record_vector, "vector_search", lambda scope, kind, q, limit, **kw:
                        [(pid, 1.0, None) for pid in hits[:limit]] if q == [1.0] else [])
    result = run_retrospective_reconciliation(graph, budget=budget)
    assert _nand_pairs(graph, [root, target]) == {frozenset((root, target))}
    assert not result["pairs_truncated"]


@pytest.mark.parametrize("pair_cap", [32, 16])
def test_expanding_record_window_covers_promoted_seed_once(graph, monkeypatch, pair_cap):
    # The target first appears at FTS rank 33. Once vector rank 65 is
    # visible its combined score promotes it above every single-leg hit.
    query = "Fund A takes 60% of the 2027 budget."
    root = _add_point(graph, query, SRC_A)
    target = _add_point(graph, "Fund B takes 70% of the 2027 budget.", SRC_B)
    lexical = [f"f{i:02d}" for i in range(32)] + [target]
    vector = [f"v{i:02d}" for i in range(64)] + [target]
    peers = set(lexical + vector)
    mc._graph_query(
        graph._get_proj().g,
        "MATCH (s:Source {url:$url}) UNWIND $ids AS pid "
        "CREATE (:Point {id:pid, pointKind:'statement', content:'Unrelated evidence.', "
        "updatedAt:'2091-01-01'})-[:extractedFrom]->(s)",
        {"url": SRC_B, "ids": sorted(peers - {target})},
    )
    # Different predicate keys and no token blocking. Only record retrieval
    # can surface the pair, while arithmetic confirmation remains real.
    budget = ConsolidationBudget(max_reconciliation_points=1, max_reconciliation_pairs=pair_cap)
    monkeypatch.setattr(mc, "_blocking_tokens", lambda text: set())
    assert run_retrospective_reconciliation(graph, budget=budget, dry_run=True)["candidate_pairs"] == 0
    monkeypatch.setattr(dedup_service, "_record_claim_seed_target", lambda sdk: (object(), "stub"))
    monkeypatch.setattr(embeddings_mod, "embedding_is_warm", lambda: True)
    monkeypatch.setattr(embeddings_mod, "compute_embedding", lambda text: [1.0] if text == query else [])
    monkeypatch.setattr(record_lexical, "text_search", lambda scope, kind, q, limit, **kw:
                        [(pid, 1.0) for pid in lexical[:limit]] if q == query else [])
    monkeypatch.setattr(record_vector, "vector_search", lambda scope, kind, q, limit, **kw:
                        [(pid, 1.0, None) for pid in vector[:limit]] if q == [1.0] else [])
    visited = []
    for _ in range(8):
        result = run_retrospective_reconciliation(graph, budget=budget)
        visited.extend(pid for a in result["assessments"] for pid in (a["claim_a_id"], a["claim_b_id"])
                       if pid in peers)
        if not result["pairs_truncated"]:
            break
    assert not result["pairs_truncated"]
    assert visited[32] == target
    assert _nand_pairs(graph, [root, target]) == {frozenset((root, target))}
    assert sorted(visited) == sorted(peers)


def test_repeated_record_rows_do_not_signal_another_page(graph, monkeypatch):
    monkeypatch.setattr(dedup_service, "_record_claim_seed_target", lambda sdk: (object(), "stub"))
    monkeypatch.setattr(embeddings_mod, "embedding_is_warm", lambda: False)
    monkeypatch.setattr(record_lexical, "text_search", lambda scope, kind, q, limit, **kw:
                        [("same", 1.0)] * limit)
    seeds = dedup_service.record_claim_seeds(graph, content=LIMIT, limit=32, exclude_ids=["same"])
    assert (seeds.state, seeds.ids, seeds.truncated) == ("ok", [], False)


def test_deferred_write_keeps_its_record_page(graph, monkeypatch):
    ids = [_add_point(graph, text, url) for text, url in ((LIMIT, SRC_A), (OTHER, SRC_B))]
    hits = [(ids[1], 1.0)] + [(f"missing{i}", 0.5) for i in range(32)]
    monkeypatch.setattr(dedup_service, "_record_claim_seed_target", lambda sdk: (object(), "stub"))
    monkeypatch.setattr(embeddings_mod, "embedding_is_warm", lambda: False)
    monkeypatch.setattr(record_lexical, "text_search", lambda scope, kind, q, limit, **kw:
                        hits[:limit] if q == LIMIT else [])
    first = run_retrospective_reconciliation(
        graph, budget=ConsolidationBudget(max_reconciliation_points=1, max_proposals=0))
    assert first["pairs_truncated"] and not _nand_pairs(graph, ids)
    run_retrospective_reconciliation(graph, budget=ConsolidationBudget(max_reconciliation_points=1))
    assert _nand_pairs(graph, ids) == {frozenset(ids)}


@pytest.mark.parametrize("retry", [False, True])
def test_fold_preserves_original_read_version(graph, monkeypatch, retry):
    g = graph._get_proj().g

    def advance(version):
        mc._graph_query(g, "MATCH (s:Source {url:$url}) SET s.contentHash = $version",
                        {"url": SRC_B, "version": version})

    survivor = _add_point(graph, LIMIT, SRC_A, confidence=0.65)
    advance("v1")
    folded = _add_point(graph, LIMIT, SRC_B)
    advance("v2")
    journal = []
    emit = graph._emit_event

    def capture(event, *args, **kwargs):
        if event == "PointAdded" and kwargs["point"]["id"] == survivor:
            journal.append(dict(kwargs["point"].get("sourceVersionTransit") or ()))
        return emit(event, *args, **kwargs)

    monkeypatch.setattr(graph, "_emit_event", capture)
    if retry:
        attempts = []

        def drop_attachment(pid, present, missing, **kwargs):
            attempts.append((pid, present, missing))
            return {}

        with monkeypatch.context() as patch:
            patch.setattr(graph, "_fold_source_evidence", drop_attachment)
            first = run_retrospective_reconciliation(graph)
        assert attempts == [(survivor, [SRC_A], [SRC_B])]
        assert first["duplicates_folded"] == 0
        assert [(f["survivor_id"], f["folded_id"], f["written"]) for f in first["folds"]] == [
            (survivor, folded, False),
        ]
        advance("v3")
    result = run_retrospective_reconciliation(graph)
    edges = g.ro_query(
        "MATCH (p:Point)-[r:extractedFrom]->(s:Source {url:$url}) RETURN p.id, r.sourceVersion",
        params={"url": SRC_B}).result_set
    assert (dict(edges), journal, dict(graph._get_point(survivor).get("sourceVersionTransit") or ()),
            result["duplicates_folded"]) == (
        {survivor: "v1", folded: "v1"}, [{SRC_B: "v1"}], {SRC_B: "v1"}, 1)


@pytest.mark.parametrize(("left", "right", "subject", "constraint_id"), [
    ("Fund A takes 60% of the 2027 budget.", "Fund B takes 70% of the 2027 budget.",
     None, "implicit:share_of_one_whole"),
    ("The vendor licence is 20 seats.", "Twenty-five people need access to the tool.",
     "Vendor licence", "licence-seats"),
    ("Fund A takes 60% of the 2027 budget.", "Fund B takes 70% of the 2028 budget.", None, None),
    ("The vendor licence is 20 seats.", "Twenty-five people need access to the tool.", "Venue", None),
])
def test_arithmetic_confirmation(graph, monkeypatch, left, right, subject, constraint_id):
    from tortoise.declared_constraints import ConstraintSpec

    spec = ConstraintSpec(id="licence-seats", kind="capacity", on="dev:licence",
                          bound=20, unit="seat", capacity_by_unit={"seat": "person"})
    monkeypatch.setattr(mc, "_declared_reconciliation_constraints", lambda: (spec,))
    about = [graph.create_entity("object", subject)["node"]["id"]] if subject else []
    ids = [_add_point(graph, text, url, about=about) for text, url in ((left, SRC_A), (right, SRC_B))]
    result = run_retrospective_reconciliation(graph)
    assert _nand_pairs(graph, ids) == ({frozenset(ids)} if constraint_id else set())
    if constraint_id:
        assert result["assessments"][0]["constraint"]["constraint"] == constraint_id


@pytest.mark.parametrize("edit", ["survivor_source", "folded_anchor", "survivor_review", "refused", "read_error"])
def test_r19_clear_verifies_both_endpoints(graph, second_writer, monkeypatch, edit):
    gamma = "https://docs.test/gamma"
    graph.register_source(gamma, "document")
    sid = _add_point(graph, LIMIT, SRC_A, confidence=0.65)
    fid = _add_point(graph, LIMIT, SRC_B)
    proj = graph._get_proj()
    save, update, read = mc._save_pair_progress, graph._update_point, mc._fold_provenance
    clears = []

    def checkpoint(projection, progress):
        save(projection, progress)
        if progress.get("fold") or clears:
            return
        clears.append(True)
        if edit == "survivor_source":
            second_writer._fold_source_evidence(sid, [SRC_A, SRC_B], [gamma])
        elif edit == "folded_anchor":
            anchor = second_writer.create_entity("object", "Project")["node"]["id"]
            second_writer.link_entities("aboutObject", fid, anchor)
        elif edit == "survivor_review":
            second_writer._update_point(sid, dedup_target_id="manual")
        else:
            second_writer._fold_source_evidence(fid, [SRC_B], [gamma])

    def compensate(pid, **kwargs):
        if clears and edit == "refused":
            return {}
        return update(pid, **kwargs)

    def verify(projection, pid):
        if clears and edit == "read_error":
            raise RuntimeError("cannot verify")
        return read(projection, pid)

    with monkeypatch.context() as patch:
        patch.setattr(mc, "_save_pair_progress", checkpoint)
        patch.setattr(graph, "_update_point", compensate)
        patch.setattr(mc, "_fold_provenance", verify)
        result = run_retrospective_reconciliation(graph)
    assert clears == [True]
    assert result["duplicates_folded"] == 0
    assert [(item["action"], item["folded_id"]) for item in result["assessments"]] == [("fold_failed", fid)]
    assert result["folds"][0].get("source_fold_error") == "RuntimeError"
    progress = mc._read_pair_progress(proj)
    if edit in {"refused", "read_error"}:
        assert _review_state(graph, fid) == ("merge", sid, True)
        assert progress.get("fold", {}).get("folded") == fid
        assert run_retrospective_reconciliation(graph, since="2199-01-01")["duplicates_folded"] == 1
        assert set(mc._point_source_urls(proj, sid)) == {SRC_A, SRC_B, gamma}
    else:
        assert _review_state(graph, fid) == (None, None, None)
        assert progress.get("fold") == {} and progress.get("deferred") == [sorted((sid, fid))]


@pytest.mark.parametrize("human", ["reject", "retarget"])
def test_r19_compensation_returns_false_on_changed_ownership(graph, human):
    fid = _add_point(graph, LIMIT, SRC_B)
    decision = ("reject", "sid", True) if human == "reject" else ("merge", "other", True)
    graph._update_point(fid, dedup_reviewed=decision[0], dedup_target_id=decision[1], reviewed=True)
    assert not mc._reopen_fold(graph, fid, "sid", None, None, None)
    assert _review_state(graph, fid) == decision


def test_r19_rejects_already_merged_survivor_snapshot(graph):
    sid = _add_point(graph, LIMIT, SRC_A)
    fid = _add_point(graph, LIMIT, SRC_B)
    graph._update_point(sid, dedup_reviewed="merge", dedup_target_id="other", reviewed=True)
    rows, _ = mc._load_reconciliation_points(graph._get_proj(), ids=[sid, fid], include_merged=True)
    snapshot = {row["id"]: row for row in rows}
    assert set(snapshot) == {sid, fid}
    assert snapshot[sid]["reviewed"] == "merge"
    before = _review_state(graph, fid)
    result = graph._update_point(
        fid, _cas={"survivor_id": sid, "survivor": snapshot[sid], "folded": snapshot[fid]},
        dedup_reviewed="merge", dedup_target_id=sid, reviewed=True,
    )
    assert result == {} and _review_state(graph, fid) == before


@pytest.mark.parametrize("claim", [
    "In Q4, Kestrel is not closed.", "Fund A takes 60%, not 50%.",
    "Kestrel is active (Q4), verified.", "Kestrel is active (v2); verified.",
    "Note, Q4: Kestrel is active.", "Note; v2: Kestrel is active.",
    "Kestrel (v2), the vendor is not closed today.",
])
def test_r20_factual_punctuation(claim):
    assert mc._assertion_eligible(claim)


def _marker_snapshot(graph, sid, fid):
    rows, _ = mc._load_reconciliation_points(graph._get_proj(), ids=[sid, fid])
    points = {row["id"]: row for row in rows}
    assert set(points) == {sid, fid}
    return {"survivor_id": sid, "survivor": points[sid], "folded": points[fid]}


@pytest.mark.parametrize("case", ["visibility", "scope", "episodic", "object", "plain"])
def test_r20_marker_contract(graph, case):
    from tortoise import ep_visibility

    sid = _add_point(graph, LIMIT, SRC_A)
    fid = _add_point(graph, LIMIT, SRC_B)
    proj = graph._get_proj()
    if case == "object":
        mc._graph_query(proj.g, "MATCH (p:Point {id:$id}) SET p:Object, p.version=7, p.updatedAt='old'", {"id": fid})
    elif case == "plain":
        mc._graph_query(proj.g, "MATCH (p:Point {id:$id}) REMOVE p:Object, p.version", {"id": fid})
    props = dict(_cas=_marker_snapshot(graph, sid, fid), dedup_reviewed="merge", dedup_target_id=sid, reviewed=True)
    if case == "visibility":
        with ep_visibility.ep_visibility_scope({fid}):
            assert ep_visibility.resolve_visible_ids() == {fid}
            assert graph._update_point(fid, **props) == {}
    elif case in {"scope", "episodic"}:
        extra = {"scope": "other"} if case == "scope" else {"is_episodic": False}
        try:
            graph._update_point(fid, **props, **extra)
        except ValueError as exc:
            assert "fold guard" in str(exc)
        else:
            raise AssertionError("CAS accepted a non-review property")
    else:
        assert graph._update_point(fid, **props)
        assert _review_state(graph, fid) == ("merge", sid, True)
        rows = proj.g.ro_query("MATCH (p:Point {id:$id}) RETURN p.version, p.updatedAt", params={"id": fid}).result_set
        assert len(rows) == 1
        version, updated = rows[0]
        if case == "object":
            assert version == 8 and updated and updated != "old"
        else:
            assert version is None
        return
    assert _review_state(graph, fid) == (None, None, None)


@pytest.mark.parametrize("change", ["incoming_draft", "survivor_draft", "subject", "predicate", "scope",
                                    "anchor", "survivor_reject", "incoming_deleted", "clean",
                                    "saved_incoming_draft", "saved_survivor_draft"])
def test_r20_recover_checks_claim_snapshot(graph, monkeypatch, change):
    class Crash(BaseException):
        pass

    sid = _add_point(graph, LIMIT, SRC_A, confidence=0.65)
    fid = _add_point(graph, LIMIT, SRC_B)
    update = graph._update_point

    def interrupt(pid, **kwargs):
        assert update(pid, **kwargs)
        raise Crash

    with monkeypatch.context() as patch:
        patch.setattr(graph, "_update_point", interrupt)
        with pytest.raises(Crash):
            run_retrospective_reconciliation(graph)
    assert _review_state(graph, fid) == ("merge", sid, True)
    proj = graph._get_proj()
    if change.startswith("saved_"):
        # Even a matching digest cannot license a non-declarative claim.
        pid = sid if change == "saved_survivor_draft" else fid
        mc._graph_query(proj.g, "MATCH (p:Point {id:$id}) SET p.content='Draft: Kestrel'", {"id": pid})
        rows, _ = mc._load_reconciliation_points(proj, ids=[sid, fid], include_merged=True)
        anchors, _ = mc._load_reconciliation_anchors(proj, [sid, fid])
        progress = mc._read_pair_progress(proj)
        assert progress.get("fold", {}).get("folded") == fid
        progress["fold"]["metadata"] = mc._fold_metadata((sid, fid), {r["id"]: r for r in rows}, anchors)
        mc._save_pair_progress(proj, progress)
    elif change == "anchor":
        anchor = graph.create_entity("object", "Project")["node"]["id"]
        graph.link_entities("aboutObject", fid, anchor)
    elif change != "clean":
        edit = {
            "incoming_draft": "content='Draft: Kestrel'", "survivor_draft": "content='Draft: Kestrel'",
            "survivor_reject": "dedup_reviewed='reject'", "incoming_deleted": "status='deleted'",
        }.get(change, f"{change}='changed'")
        mc._graph_query(proj.g, f"MATCH (p:Point {{id:$id}}) SET p.{edit}",
                        {"id": sid if change.startswith("survivor") else fid})
    result = run_retrospective_reconciliation(graph, since="2199-01-01")
    assert result["dirty_points"] == 0 and result["duplicates_folded"] == 0
    assert _review_state(graph, fid) == (("merge", sid, True) if change == "clean" else (None, None, None))


@pytest.mark.parametrize("case", ["merge", "marker_refusal", "compensate", "reject", "actual", "refusal",
                                  "clear", "partial", "recreate", "seeded_recreate", "restate_flag"])
def test_r20_review_replay(tmp_path, case):
    from tortoise.projection import fold

    events = tmp_path / "events"
    events.mkdir()
    journal = events / "points.jsonl"
    sdk = TortoiseSDK(str(tmp_path / "replay.db"), event_log_path=str(journal))
    try:
        for url in (SRC_A, SRC_B):
            sdk.register_source(url, "document")
        sid = _add_point(sdk, LIMIT, SRC_A, confidence=0.65)
        fid = _add_point(sdk, LIMIT, SRC_B)
        marker = dict(_cas=_marker_snapshot(sdk, sid, fid), dedup_reviewed="merge", dedup_target_id=sid, reviewed=True)
        expected = ("merge", sid, True)
        if case == "actual":
            assert run_retrospective_reconciliation(sdk)["duplicates_folded"] == 1
        elif case != "refusal":
            assert sdk._update_point(fid, **marker)
        if case in {"refusal", "marker_refusal"}:
            refused = sdk._update_point(fid, _cas={"dedup_reviewed": "merge", "dedup_target_id": "other"},
                                        dedup_reviewed="keep", dedup_target_id="pending", reviewed=False)
            assert refused == {}
            if case == "refusal":
                expected = (None, None, None)
        elif case == "reject":
            sdk._update_point(fid, dedup_reviewed="reject", dedup_target_id="pending", reviewed=True)
            expected = ("reject", "pending", True)
        elif case in {"compensate", "clear"}:
            expected = ("keep", "pending", False) if case == "compensate" else (None, None, None)
            assert mc._reopen_fold(sdk, fid, sid, *expected)
        assert _review_state(sdk, fid) == expected
        if case in {"partial", "recreate", "seeded_recreate", "restate_flag"}:
            if case == "seeded_recreate":
                sdk._emit_event("PointAdded", point={"id": fid, "content": LIMIT, "pointKind": "statement",
                                                    "dedup_reviewed": "reject", "dedup_target_id": sid, "reviewed": True})
            if case in {"recreate", "seeded_recreate"}:
                sdk._emit_event("EntityMutated", op="delete", label="Point", id=fid)
                expected = (None, None, None)
            else:
                expected = ("keep", sid, True)
            point = {"id": fid, "content": LIMIT, "pointKind": "statement"}
            if case == "restate_flag":
                point["reviewed"] = False
                expected = ("merge", sid, False)
            if case == "partial":
                point["dedup_reviewed"] = "keep"
            sdk._emit_event("PointAdded", point=point)
        records = [json.loads(line) for line in journal.read_text().splitlines() if line.strip()]
        revisions = [r for r in records if r["type"] == "PointRevised" and r.get("id") == fid]
        assert len(revisions) == (0 if case == "refusal" else 2 if case in {"reject", "compensate", "clear"} else 1)
        index = fold(records)
        assert fid in index
        pure = tuple(index[fid].get(k) for k in ("dedup_reviewed", "dedup_target_id", "reviewed"))
        sdk._get_proj().rebuild_all(str(events), confirm_destructive=True)
        assert (_review_state(sdk, fid), pure) == (expected, expected)
    finally:
        sdk.close()


@pytest.mark.parametrize(("tail", "qualified"), [
    ("(Idea), verified, confirmed.", True),
    ("(Idea); verified, confirmed;", True),
    ("(Q4), not confirmed, verified.", True),
    ("(Idea), verified by the team.", True),
    ("(not confirmed), verified by the team.", True),
    ("(not confirmed), verified by the finance team.", False),
    ("— idea, verified.", True),
    ("— idea, verified, confirmed.", True),
    ("-- idea, verified.", True),
    ("— idea, verified by the finance team.", True),
    ("(Q4), verified, confirmed.", False),
])
@pytest.mark.parametrize("duplicate", [False, True])
def test_r21_chained_comments(graph, tail, qualified, duplicate):
    claim = f"Fund A takes 60% of the 2027 budget {tail}"
    peer = "Fund B takes 70% of the 2027 budget" + (" (Q4)." if "Q4" in tail else ".")
    ids = [_add_point(graph, claim, SRC_A), _add_point(graph, claim if duplicate else peer, SRC_B)]
    result = run_retrospective_reconciliation(graph)
    expected = "abstain" if qualified else "duplicate" if duplicate else "contradiction"
    assert [a["verdict"] for a in result["assessments"]] == [expected]
    assert bool(_nand_pairs(graph, ids)) == (not qualified and not duplicate)
    assert sum(_review_state(graph, pid)[0] == "merge" for pid in ids) == int(duplicate and not qualified)
    assert mc._qualified_tail(claim) is qualified


@pytest.mark.parametrize(("claim", "qualified"), [
    ("Fund A takes 60%, net — idea.", True),
    ("In 2027, it takes 60% — idea.", True),
    ("Fund A takes 60% of the 2027 budget, Q1 — idea.", True),
    ("Fund A takes 60%, net — idea, verified.", True),
    ("Fund A — US — takes 60%, net — idea.", True),
    ("Fund A takes 60% (Q4), net — Given funding.", True),
    ("Fund A takes 60% of the 2027 budget, not 50%.", False),
    ("Fund A takes 60% of the 2027 budget (not confirmed), verified by the finance team.", False),
])
def test_comma_before_dash_qualification(graph, claim, qualified):
    ids = [_add_point(graph, claim, source) for source in (SRC_A, SRC_B)]
    result = run_retrospective_reconciliation(graph)
    assert [a["verdict"] for a in result["assessments"]] == ["abstain" if qualified else "duplicate"]
    assert sum(_review_state(graph, pid)[0] == "merge" for pid in ids) == int(not qualified)
    assert mc._qualified_tail(claim) is qualified
    assert mc._assertion_eligible(claim) is not qualified


@pytest.mark.parametrize(("tag", "expected"), [("idea", False), ("verified", True)])
def test_comma_before_dash_arithmetic(graph, tag, expected):
    ids = [
        _add_point(graph, f"Fund A takes 60% of the 2027 budget, Q1 — {tag}.", SRC_A),
        _add_point(graph, "Fund B takes 70% of the 2027 budget, Q1.", SRC_B),
    ]
    result = run_retrospective_reconciliation(graph)
    assert [a["verdict"] for a in result["assessments"]] == ["contradiction" if expected else "abstain"]
    assert bool(_nand_pairs(graph, ids)) is expected


@pytest.mark.parametrize("claim", ["Fund A takes 60%, not 50%.", "In Q4, Kestrel is not closed, confirmed."])
def test_r21_ordinary_comma_corrections(graph, claim):
    ids = [_add_point(graph, claim, source) for source in (SRC_A, SRC_B)]
    assert not mc._qualified_tail(claim)
    assert run_retrospective_reconciliation(graph)["duplicates_folded"] == 1
    assert sum(_review_state(graph, pid)[0] == "merge" for pid in ids) == 1


@pytest.mark.parametrize("case", [
    "reject", "keep", "merge", "temporal", "clear", "target", "flag", "partial_reject",
    "partial_keep", "recreate_reject", "recreate_keep", "sparse", "missing",
])
def test_r21_review_event_order(tmp_path, case):
    from tortoise.log import EventLog
    from tortoise.projection import fold

    events = tmp_path / "events"
    events.mkdir()
    journal = events / "review.jsonl"
    sdk = TortoiseSDK(str(tmp_path / "review.db"), event_log_path=str(journal))
    try:
        for url in (SRC_A, SRC_B):
            sdk.register_source(url, "document")
        sid, fid = [
            sdk._create_point("decision", LIMIT, status=status, confidence=confidence,
                              extractedFrom=url, dedup=False)["id"]
            for url, status, confidence in ((SRC_A, "live", 0.65), (SRC_B, "draft", 0.5))
        ]
        proj = sdk._get_proj()
        if case == "temporal":
            mc._graph_query(proj.g, "MATCH (n:Point {id:$id}) SET n.temporal_candidate=true, "
                            "n.temporal_target_id=$target", {"id": fid, "target": sid})
            assert sdk._approve_merge(fid, action="merge")["candidate_type"] == "temporal"
            expected = (None, None, True)
        else:
            assert sdk._dedup_content_candidates([fid])["hits"] == 1
            assert run_retrospective_reconciliation(sdk)["duplicates_folded"] == 1
            expected = ("merge", sid, True)
            assert _review_state(sdk, fid) == expected
            if case not in {"target", "flag", "sparse", "missing"}:
                action = "reject" if case == "clear" else case.split("_")[-1]
                if action == "keep":
                    # The public door refuses keep. A stored review snapshot can still carry it.
                    with pytest.raises(ValueError, match="action must be"):
                        sdk._approve_merge(fid, action=action)
                else:
                    if action == "merge":
                        sdk._approve_merge(fid, action="reject")
                    assert sdk._approve_merge(fid, action=action)["action"] == action
                    expected = (action, sid, True)
        assert _review_state(sdk, fid) == expected
        point = {"id": fid, "content": LIMIT, "pointKind": "decision"}
        if case.endswith("keep"):
            sdk._emit_event("DedupeRecorded", point={"id": fid, "dedup_reviewed": "keep"})
            expected = ("keep", sid, True)
        if case == "clear":
            sdk._update_point(fid, dedup_reviewed=None, reviewed=None, dedup_target_id=None)
            expected = (None, None, None)
        elif case == "flag":
            sdk._emit_event("PointRevised", id=fid, reviewed=False)
            expected = ("merge", sid, False)
        elif case == "target":
            sdk._emit_event("PointRevised", id=fid, dedup_target_id="old")
            sdk._emit_event("PointAdded", point={**point, "dedup_target_id": "new"})
            expected = ("merge", "new", True)
        elif case.startswith("partial"):
            sdk._emit_event("PointAdded", point={**point, "reviewed": False})
            expected = (expected[0], sid, False)
        elif case.startswith("recreate"):
            sdk._emit_event("EntityMutated", op="delete", label="Point", id=fid)
            sdk._emit_event("PointAdded", point=point)
            expected = (None, None, None)
        elif case == "sparse":
            sdk._emit_event("DedupeRejected", id=fid, point={"dedup_target_id": None, "reviewed": False})
            sdk._emit_event("DedupeRecorded", point={"id": fid})
            expected = ("merge", None, False)
        elif case == "missing":
            sdk._emit_event("DedupeRejected", point={"id": "absent", "reviewed": True})
            sdk._emit_event("DedupeRecorded", point={"id": "later", "reviewed": True})
            sdk._emit_event("PointAdded", point={**point, "id": "later"})
        records = [json.loads(line) for line in journal.read_text().splitlines() if line.strip()]
        index = fold(records)
        assert fid in index and "absent" not in index
        pure = tuple(index[fid].get(k) for k in ("dedup_reviewed", "dedup_target_id", "reviewed"))
        if case == "missing":
            assert "later" in index and "reviewed" not in index["later"]
        proj.rebuild(EventLog(str(journal)), confirm_destructive=True)
        single = _review_state(sdk, fid)
        assert not proj.g.ro_query("MATCH (p:Point {id:'absent'}) RETURN p").result_set
        proj.rebuild_all(str(events), confirm_destructive=True)
        assert not proj.g.ro_query("MATCH (p:Point {id:'absent'}) RETURN p").result_set
        if case == "missing":
            assert _review_state(sdk, "later") == (None, None, None)
        assert (pure, single, _review_state(sdk, fid)) == (expected,) * 3
        rows, _ = mc._load_reconciliation_points(proj, ids=[fid])
        assert bool(rows) == (expected[0] != "merge")
    finally:
        sdk.close()


def test_r21_snapshot_only_reads_stated_review_fields():
    from tortoise.projection import _dedupe_review_props

    for point in (None, [], {"id": []}, {"id": 1, "reviewed": True}, {"id": "", "reviewed": True}):
        assert _dedupe_review_props({"point": point}) == (None, {})
    assert _dedupe_review_props({
        "id": "other", "reviewed": True,
        "point": {"id": "p", "content": "stale", "reviewed": False, "dedup_target_id": None},
    }) == ("p", {"reviewed": False, "dedup_target_id": None})


def test_r21_unmatched_snapshots_do_not_count_as_writes(graph):
    from tortoise.cache_leg import cache_write_targets

    fid = _add_point(graph, LIMIT, SRC_A)
    proj = graph._get_proj()
    before = sum(cache_write_targets().values())
    for point in ({"id": "absent", "reviewed": True}, {"id": fid}, None):
        proj.apply({"type": "DedupeRecorded", "point": point})
    assert sum(cache_write_targets().values()) == before
    proj.apply({"type": "DedupeRecorded", "point": {"id": fid, "reviewed": True, "content": "stale"}})
    assert sum(cache_write_targets().values()) == before + 1
    assert _review_state(graph, fid) == (None, None, True)
    assert graph._get_point(fid)["content"] == LIMIT


@pytest.mark.parametrize("case", [
    "real", "promotion", "restated", "reviewedonly", "rejectafter", "promoted-rejected", "operator",
    "target_set", "target_clear", "PointRevised", "DedupeRecorded", "DedupeRejected",
])
def test_r22_review_boundaries(tmp_path, case):
    from tortoise.log import EventLog
    from tortoise.projection import fold

    events = tmp_path / "events"
    events.mkdir()
    journal = events / "review.jsonl"
    sdk = TortoiseSDK(str(tmp_path / "review.db"), event_log_path=str(journal))
    try:
        expected = (None, None, None)
        sid, fid = "survivor", "incoming"
        point = {"id": fid, "content": LIMIT, "pointKind": "decision"}
        marker = {"dedup_reviewed": "merge", "dedup_target_id": sid, "reviewed": True}
        emit = sdk._emit_event
        if case in {"DedupeRecorded", "DedupeRejected", "PointRevised"}:
            if case == "PointRevised":
                emit(case, id=fid, **marker)
            else:
                emit(case, point={"id": fid, **marker})
            emit("PointAdded", point=point)
        elif case.startswith("target"):
            emit("PointAdded", point={**point, **marker})
            target = "target_x" if case == "target_set" else None
            emit("PointRevised", id=fid, dedup_target_id=target)
            expected = ("merge", target, True)
        else:
            if case == "real":
                for url in (SRC_A, SRC_B):
                    sdk.register_source(url, "document")
                sid, fid = [
                    sdk._create_point("decision", LIMIT, status=status, confidence=confidence,
                                      extractedFrom=url, dedup=False)["id"]
                    for url, status, confidence in ((SRC_A, "live", 0.65), (SRC_B, "draft", 0.5))
                ]
                point["id"] = fid
                assert sdk._dedup_content_candidates([fid])["hits"] == 1
                assert run_retrospective_reconciliation(sdk)["duplicates_folded"] == 1
                assert sdk._approve_merge(fid, action="merge")["action"] == "merge"
                assert sdk._promote_point(fid)["promoted"]
                assert _review_state(sdk, fid) == ("merge", sid, True)
            else:
                emit("PointAdded", point={**point, "status": "draft"})
                emit("PointRevised", id=fid, **marker)
                if case == "promoted-rejected":
                    marker["dedup_reviewed"] = "reject"
                    emit("DedupeRejected", point={"id": fid, **marker})
                emit("OperatorPromoted" if case == "operator" else "PointPromoted",
                     point={**point, **marker, "status": "live"})
            emit("EntityMutated", op="delete", label="Point", id=fid)
            if case == "restated":
                point["dedup_target_id"] = "replacement"
                expected = (None, "replacement", None)
            elif case == "reviewedonly":
                point["reviewed"] = False
                expected = (None, None, False)
            emit("PointAdded", point=point)
            if case == "rejectafter":
                emit("DedupeRejected", point={"id": fid, "dedup_reviewed": "reject"})
                expected = ("reject", None, None)

        index = fold([json.loads(line) for line in journal.read_text().splitlines() if line.strip()])
        assert fid in index
        assert tuple(index[fid].get(k) for k in ("dedup_reviewed", "dedup_target_id", "reviewed")) == expected
        proj = sdk._get_proj()
        proj.rebuild(EventLog(str(journal)), confirm_destructive=True)
        assert _review_state(sdk, fid) == expected
        proj.rebuild_all(str(events), confirm_destructive=True)
        assert _review_state(sdk, fid) == expected
    finally:
        sdk.close()


def test_r22_review_classification():
    from tortoise.log import TORN_TAIL_HARMLESS_EVENT_TYPES
    from tortoise.projection import _NO_PROJECTION_FOLD

    for event in ("DedupeRecorded", "DedupeRejected"):
        assert event not in _NO_PROJECTION_FOLD
        assert event in TORN_TAIL_HARMLESS_EVENT_TYPES


@pytest.mark.parametrize(("claim", "qualified"), [
    ("Fund A takes 60% (Idea), ✓.", False),
    ("Fund A takes 60% of the 2027 budget -- idea, verified.", True),
    ("Fund A takes 60%--idea.", True),
    ("Fund A takes 60% --- idea.", True),
    ("Fund A takes 60% — idea, verified by the finance team.", True),
    ("Service runs with --draft enabled.", False),
    ("--draft enabled.", False),
    ("Read-only access is enabled.", False),
])
def test_r22_tail_boundaries(claim, qualified):
    assert mc._qualified_tail(claim) is qualified
    if "--draft" in claim or "Read-only" in claim:
        assert not mc._DASH.search(claim)


@pytest.mark.parametrize(("status", "live"), [
    (None, True), ("live", True), ("draft", False), ("deleted", False), ("outdated", False),
])
def test_r22_survivor_lifecycle(status, live):
    assert mc._is_live_survivor({"status": status}) is live


@pytest.mark.parametrize("phase", ["assessment", "before", "after", "crash", "both"])
def test_r22_live_survivor(graph, second_writer, monkeypatch, phase):
    class Crash(BaseException):
        pass

    sid = _add_point(graph, LIMIT, SRC_A, confidence=0.65)
    fid = _add_point(graph, LIMIT, SRC_B)
    proj = graph._get_proj()

    def status(pid, value):
        mc._graph_query(second_writer._get_proj().g, "MATCH (p:Point {id:$id}) SET p.status=$value",
                        {"id": pid, "value": value})

    update = graph._update_point
    marks = []

    def race(pid, **props):
        if props.get("dedup_reviewed") != "merge":
            return update(pid, **props)
        if phase == "before":
            status(sid, "draft")
        result = update(pid, **props)
        marks.append((pid, bool(result)))
        if phase == "after":
            status(sid, "draft")
        if phase == "crash":
            raise Crash
        return result

    if phase in {"assessment", "both"}:
        status(sid, "draft")
    if phase == "both":
        status(fid, "draft")
    with monkeypatch.context() as patch:
        patch.setattr(graph, "_update_point", race)
        if phase == "crash":
            with pytest.raises(Crash):
                run_retrospective_reconciliation(graph)
            assert marks == [(fid, True)]
            status(sid, "draft")
            result = run_retrospective_reconciliation(graph, since="2199-01-01")
        else:
            result = run_retrospective_reconciliation(graph)
    if phase == "both":
        assert result["duplicates_folded"] == 0 and not marks
        assert [a["verdict"] for a in result["assessments"]] == ["abstain"]
        assert graph._promote_point(fid)["promoted"]
        result = run_retrospective_reconciliation(graph)
        assert result["mode"] == "incremental" and result["dirty_points"] == 1
    if phase in {"both", "assessment"}:
        assert result["duplicates_folded"] == 1
        assert _review_state(graph, sid) == ("merge", fid, True)
    else:
        assert result["duplicates_folded"] == 0
        assert marks == [(fid, phase != "before")]
    assert _review_state(graph, fid)[0] is None
    assert proj.g.ro_query("MATCH (p:Point) WHERE p.id IN $ids AND p.status='live' "
                           "AND coalesce(p.dedup_reviewed,'') <> 'merge' RETURN p.id",
                           params={"ids": [sid, fid]}).result_set == [[fid]]


@pytest.mark.parametrize("case", ["synthetic", "before_delete", "after_delete", "partial"])
def test_r22_review_lifetime(graph, tmp_path, monkeypatch, case):
    from tortoise import projection

    point = {"id": "p", "content": LIMIT, "pointKind": "decision"}
    add = {"type": "PointAdded", "point": point}
    revise = {"type": "PointRevised", "id": "p", "dedup_target_id": "old"}
    delete = {"type": "EntityMutated", "op": "delete", "label": "Point", "id": "p"}
    expected = (None, None, None)
    events = tmp_path / "events"
    events.mkdir()
    if case == "synthetic":
        union = projection._union_prewipe_snapshot

        def snapshot(leftover, fresh):
            merged = union(leftover, fresh)
            merged["synthetic_events"] = [add, revise]
            return merged

        monkeypatch.setattr(projection, "_union_prewipe_snapshot", snapshot)
        expected = (None, "old", None)
        batches = [[add]]
    elif case == "partial":
        promoted = {"type": "PointPromoted", "point": {**point, "reviewed": True, "dedup_target_id": "old"}}
        batches = [[add, promoted, {"type": "PointAdded", "point": {**point, "dedup_target_id": "new"}}]]
        expected = (None, "new", True)
    else:
        batches = [[add, revise, delete] if case == "before_delete" else [add, delete, revise], [add]]
    for i, batch in enumerate(batches):
        (events / f"{i}.jsonl").write_text("".join(json.dumps(event) + "\n" for event in batch))
    graph._get_proj().rebuild_all(str(events), confirm_destructive=True)
    assert _review_state(graph, "p") == expected


@pytest.mark.parametrize("case", ["draft_snapshot", "incoming_changed", "legacy_changed", "matched_draft", "recovery"])
def test_r22_status_boundary(graph, case):
    sid = _add_point(graph, LIMIT, SRC_A)
    fid = _add_point(graph, LIMIT, SRC_B)
    proj = graph._get_proj()
    cas = _marker_snapshot(graph, sid, fid)
    target = fid if case == "incoming_changed" else sid
    status = None if case == "legacy_changed" else "draft"
    mc._graph_query(proj.g, "MATCH (p:Point {id:$id}) SET p.status=$status", {"id": target, "status": status})
    if case in {"draft_snapshot", "matched_draft", "recovery"}:
        cas = _marker_snapshot(graph, sid, fid)
    if case in {"draft_snapshot", "incoming_changed", "legacy_changed"}:
        result = graph._update_point(fid, _cas=cas, dedup_reviewed="merge", dedup_target_id=sid, reviewed=True)
        assert result == {}
        assert _review_state(graph, fid)[0] is None
        return
    # Even an internally consistent snapshot cannot authorize a draft survivor.
    graph._fold_source_evidence(sid, [SRC_A], [SRC_B])
    graph._update_point(fid, dedup_reviewed="merge", dedup_target_id=sid, reviewed=True)
    anchors, _ = mc._load_reconciliation_anchors(proj, [sid, fid])
    if case == "matched_draft":
        assert not mc._fold_endpoints_intact(proj, cas["survivor"], cas["folded"], anchors)
    else:
        points = {sid: cas["survivor"], fid: cas["folded"]}
        pending = {"survivor": sid, "folded": fid, "metadata": mc._fold_metadata((sid, fid), points, anchors)}
        assert mc._recover_fold_marker(graph, pending)
        assert _review_state(graph, fid)[0] is None


@pytest.mark.parametrize("role", ["s", "f"])
def test_r22_pending_status(valid_fold_journal, role):
    entry, points, anchors, sources, meta = valid_fold_journal
    entry["metadata"] = mc._fold_metadata(("s", "f"), points, anchors)
    points[role]["status"] = "draft"
    assert not mc._pending_fold_eligible(None, entry, points, anchors, sources, meta)
    entry["metadata"] = mc._fold_metadata(("s", "f"), points, anchors)
    assert mc._pending_fold_eligible(None, entry, points, anchors, sources, meta) == (role == "f")


@pytest.mark.parametrize(("claim", "eligible"), [
    ("Service runs with --draft enabled.", True),
    ("Service runs with --draft-mode enabled.", True),
    ("Service runs with --maybe enabled.", True),
    ("--draft enables preview mode.", True),
    ("Service runs with --draft=true enabled.", True),
    ("Service runs with --allow-preview-draft enabled.", True),
    ("Service runs with --draft enabled — verified.", True),
    ("Service runs with --draft enabled -- verified.", True),
    ("--draft enables preview mode — verified.", True),
    ("--given enables preview mode.", True),
    ("--2-draft enables preview mode — verified.", True),
    ("Service runs -- --draft.", True),
    ("--verbose: Rejected: Service runs.", False),
    ("--verbose: Idea: Service runs.", False),
    ("--verbose: Given funding: Service runs.", False),
    ("--draft: **Rejected**: Service runs.", False),
    ("CLI: --draft: Rejected: Service runs.", False),
    ("**--draft**: Rejected: Service runs.", False),
    ("[--draft] Rejected: Service runs.", False),
    ("--draft: Service runs.", True),
    ("CLI: --draft: Service runs.", True),
    ("[--draft] Service runs.", True),
    ("--draft=true: Rejected: Service runs.", False),
    ("--draft=true: Given funding: Service runs.", False),
    ("--draft=true: Idea: Service runs.", False),
    ("--mode=fast: Rejected: Service runs.", False),
    ("--mode=fast: Given funding: Service runs.", False),
    ("CLI: --mode=fast: Idea: Service runs.", False),
    ("--mode=fast **Rejected**: Service runs.", False),
    ("CLI --mode=fast **Rejected**: Service runs.", False),
    ('--mode="fast": Rejected: Service runs.', False),
    ('--mode="fast": Given funding: Service runs.', False),
    ('CLI: --mode="fast": Idea: Service runs.', False),
    ('--mode="fast" **Rejected**: Service runs.', False),
    ('--mode="rejected": Service runs.', False),
    ('--mode="fast": Service runs.', True),
    ('CLI: --mode="fast": Service runs.', True),
    ('Kestrel 6" rack uses Redis.', True),
    ('--mode="fast": Rejected: "Service runs."', False),
    ("--mode='fast': Rejected: 'Service runs.'", False),
    ('--mode="":Rejected:Service runs.', False),
    ("--mode='':Rejected:Service runs.", False),
    ('--mode=""@host: Rejected: Service runs.', False),
    ("--mode=''@host: Rejected: Service runs.", False),
    ('--mode="": Service runs.', True),
    ("--mode='': Service runs.", True),
    ('"Note"Rejected: Service runs.', False),
    ('Kestrel"Rejected": Service runs.', True),
    ("--mode=fast:Rejected:Service runs.", False),
    ("--mode=fast:Idea:Service runs.", False),
    ("--mode=rejected:Service runs.", False),
    ("--url=https://kestrel.dev:Rejected:Service runs.", False),
    ("--addr=host:8080:Rejected:Service runs.", False),
    ("--mode=fast:Service runs.", True),
    ("(--mode=' ') Rejected: Service runs.", False),
    ("(--mode=' a') Rejected: Service runs.", False),
    ("[--mode=' '] Rejected: Service runs.", False),
    ("(--mode=fast__mode) Rejected: Service runs.", False),
    ("**fast__mode**: Rejected: Service runs.", False),
    ("Service runs (**fast__mode**, Draft).", False),
    ('(--mode=" a") Rejected: Service runs.', False),
    ("(--mode=' )') Rejected: Service runs.", False),
    ('(--mode=" )") Rejected: Service runs.', False),
    ("(--mode=' a) Rejected: 'Service runs.'", False),
    ('(--mode=" a) Rejected: "Service runs."', False),
    ("(--mode='a) Rejected: 'Service runs.'", False),
    ('(--mode="a) Rejected: "Service runs."', False),
    ("[--mode=' a] Rejected: 'Service runs.'", False),
    ('[--mode=" a] Rejected: "Service runs."', False),
    ("(--mode=' a) Rejected: x'] Service runs.", False),
    ("[--mode=' a] Rejected: x') Service runs.", False),
    ('"Note ": Rejected: Service runs.', False),
    ("(--mode=* ) Rejected: Service runs.", False),
    ("--mode=fast:11) Rejected: Service runs.", False),
    ("--mode=fast:12) Rejected: Service runs.", False),
    ("--mode=fast:20) Rejected: Service runs.", False),
    ("--addr=host:8080:12) Idea: Service runs.", False),
    ("--mode=fast:12. Rejected: Service runs.", False),
    ("mode=fast:1. [Rejected] Service runs.", False),
    ("--mode='fast: 1) Rejected: 'Service runs.'", False),
    ("--mode='fast: (note) Rejected: 'Service runs.'", False),
    ('mode="AA": 1) Rejected: "Service runs."', False),
    ("mode='AA': 1) Rejected: 'Service runs.'", False),
    ('mode=""@host: 1) Rejected: "Service runs."', False),
    ("mode=''@host: 1) Rejected: 'Service runs.'", False),
    ("[[']Rejected: Service runs.", False),
    ("mode='a: k='a:1) ': Rejected: 'Service runs.'", False),
    ("mode='rejected: 'Service runs.'", False),
    ("mode='a: [note]: Rejected: 'Service runs.'", False),
    ("mode='a: [(--@ok)] Given funding: 'Service runs.'", False),
    ("mode='a: (note) : Rejected: 'Service runs.'", False),
    ("mode='a: [ok: now] Rejected: 'Service runs.'", False),
    ("mode='a: (note) Rejected: 'Service runs.'", False),
    ("mode='a: [(Rejected)]: note: 'Service runs.'", False),
    ('mode=\'ok: k="bb: safe" Rejected: \'Service runs.\'', False),
    ('mode=\'ok: k="a: Rejected: " (note) Rejected: \'Service runs.\'', False),
    ("mode='a: note: Rejected: 'Service runs.'", False),
    ("mode='a:1) ok: 'runs'", True),
    ("addr=host:8080 Service runs.", True),
    ("ratio=a:1.5 Service runs.", True),
    ('mode="fast: safe" enabled.', True),
    ("--mode=fast:1) Rejected: Service runs.", False),
    ("--mode=fast:1) Idea: Service runs.", False),
    ("--mode=fast:1) Given funding: Service runs.", False),
    ("--addr=host:8080:1) Rejected: Service runs.", False),
    ("--mode=fast:1. Rejected: Service runs.", False),
    ("--mode=fast:1) Service runs.", True),
    ("--ratio=a:1.5:Rejected:Service runs.", False),
    ("--ratio=a:1.5:Service runs.", True),
    ("--mode='fast: Rejected: 'Service runs.'", False),
    ("--mode=' a: Rejected: 'Service runs.'", False),
    ('--mode="fast: Rejected: "Service runs."', False),
    ('--mode=" a: Rejected: "Service runs."', False),
    ("--mode='fast: Rejected: Service runs.'", False),
    ('--mode="fast: Rejected: Service runs."', False),
    ("--mode='fast: Service runs.'", True),
    ('(6") Rejected: "Service runs."', False),
    ("(Owners') Rejected: 'Service runs.'", False),
    ("**--mode=' a**: Rejected: 'Service runs.'", False),
    ('**6"**: Rejected: "Service runs."', False),
    ("(Owners') Service runs. 'ok'", True),
    ('(6") Service runs. "ok"', True),
    *((f'--mode="fast_mode": {label}: Service runs.', False)
      for label in ("Rejected", "Given funding", "Idea")),
    *((f"--mode={value}: Rejected: Service runs.", False) for value in (
        '"fast_v2"', '""', '" "', '"a*b_c(1"', '"fast:a"', "'fast_mode'", "''",
        "'fast mode'", "'fast (mode'", "fast+safe", "fast@host", "a=b",
    )),
    *((f"{prefix} Service runs.", False) for prefix in (
        "--mode=fast+safe(Rejected):", "--mode=fast+safe[Rejected]:",
        "--mode=fast+safe—Rejected:", "--mode=fast+safe–Rejected:", "--mode=fast+safe：Rejected:",
        "--url=https://kestrel.dev: Rejected:", "--addr=host:8080: Rejected:",
        "--mode=fast+safe **Rejected**:", "CLI --mode=fast+safe **Rejected**:",
        '(--mode="fast_mode") Rejected:', '(--mode="a*b") Rejected:', '(--mode="") Rejected:',
        '(--mode=" ") Rejected:', "(--mode='a*b') Rejected:", "**fast_mode**: Rejected:",
        '"fast_mode": Rejected:', '"": Rejected:', "(Owners' note) Rejected:", '(Note " draft) Rejected:',
        '--mode="Given funding":', "--mode=fast+draft:", "--mode=draft@host:", 'status="rejected":',
    )),
    ("--mode=fast--Given funding.", False),
    ("Service runs (**fast_mode**, Draft).", False),
    ('Service runs ("a*b", Draft).', False),
    ("(Owners' note) Service runs.", True),
    ('--mode="fast_mode": Service runs.', True),
    ("--mode='fast mode': Service runs.", True),
    ('(--mode=" ") Service runs.', True),
    ("--url=https://kestrel.dev: Service runs.", True),
    ("--addr=host:8080: Service runs.", True),
    ("--draft=true: Service runs.", True),
    ("CLI: --mode=fast: Service runs.", True),
    ("Service runs with --draft=true enabled — verified.", True),
    ("--draft=draft: Service runs.", False),
    ("status=rejected: Service runs.", False),
    ("3 are online.", True),
    ("Kestrel runs in draft2 mode.", True),
    ("Kestrel runs in draft0 mode.", True),
    ("Kestrel runs in draft9 mode.", True),
    ("Kestrel uses Maybe2 for previews.", True),
    ("Service runs with `--draft` enabled.", True),
    ("Service runs with “--draft” enabled — verified.", True),
    ('Service runs with "--draft" enabled.', True),
    ("Service runs with '--draft' enabled.", True),
    ("Service runs with ‘--draft’ enabled.", True),
    ("Service runs with (--draft) enabled.", True),
    ("Service runs with [--draft] enabled.", True),
    ("Service runs with **--draft** enabled.", True),
    ("Service runs with _--draft_ enabled.", True),
    ("Service runs with\t--draft\nenabled.", True),
    ("Service runs with --provided enabled.", True),
    ("Service runs with --allow-provided-data enabled.", True),
    ("Service runs with --given that value.", True),
    ("Service runs with --DRAFT enabled.", True),
    ("Kestrel provided --draft.", True),
    ("Service runs with --a-draft enabled.", True),
    ("Service runs with --z-draft enabled.", True),
    ("Service runs with --0-draft enabled.", True),
    ("Service runs with --9-draft enabled.", True),
    ("Service runs with --draft-a enabled.", True),
    ("Service runs with --draft-z enabled.", True),
    ("Service runs with --allow-0-draft enabled.", True),
    ("Service runs with --allow-9-draft enabled.", True),
    ("Service runs, provided --draft is enabled.", False),
    ("Service runs provided that --draft is enabled.", False),
    ("Service runs with --draft- enabled.", False),
    ("Service runs with --draft-- enabled.", False),
    ("Service runs with ---draft enabled.", False),
    ("Service runs with a--draft enabled.", False),
    ("Service runs -- --draft, rejected.", False),
    ("Service runs with --draft=draft enabled.", False),
    ("Fund A takes 60% -- not confirmed.", False),
    ("Service runs with -draft enabled.", False),
    ("Service runs with --draft enabled — draft.", False),
    ("Service runs with --draft enabled -- not confirmed.", False),
    ("Service runs with --draft enabled — verified (Q4), not confirmed.", False),
    ("Service runs with --draft-mode=draft enabled.", False),
    ("Service runs --draft--idea.", False),
    ("- Draft: Service runs.", False),
    ("-- Draft: Service runs.", False),
    ("Draft: Service runs with --draft enabled.", False),
    ("Draft: Service runs with --verbose enabled.", False),
    ("Service runs in draft mode.", False),
    ("Fund A takes 60% of the 2027 budget -- idea, verified.", False),
    ("Fund A takes 60%--idea.", False),
    ("Fund A takes 60%--draft.", False),
    ("Fund A takes 60% -- draft.", False),
    ('mode=\'a: k="x: y" [ok] Rejected: \'Service runs.\'', False),
    ('mode=\'a: k="x: y" [ok] Given funding: \'Service runs.\'', False),
    ('mode=\'a: k="b: Rejected: " [ok] Service runs.\'', False),
    ("--mode=fast:12) [Note] / Rejected: Service runs.", False),
    ("--mode=fast:12) (Note) | Rejected: Service runs.", False),
    ("--mode=fast:12) [Note], Rejected: Service runs.", False),
    ("--mode=fast:12) (Note); Rejected: Service runs.", False),
    ("mode='a: 12) [Note] / Rejected: 'Service runs.'", False),
    ("--mode=fast:12) --debug Given funding: Service runs.", False),
    ("--mode=fast:12) --debug --verbose Given funding: Service runs.", False),
    ("--mode=fast Given funding: Service runs.", False),
    ("--draft is enabled — verified.", True),
    ("--mode=fast:1.2) Rejected: Service runs.", False),
    ("--mode=fast:1.2. Rejected: Service runs.", False),
    ("--mode=fast:1.2.3) Rejected: Service runs.", False),
    ('mode=\'a: k="a: b" Rejected: "Service runs."', False),
    ('k="a: b" [ok] Rejected: "Service runs."', False),
    ("k='a: b' [ok] Rejected: 'Service runs.'", False),
    ('mode=\'ok\': k="x: y" [ok] Rejected: \'Service runs.\'', False),
    ('mode=""@x: Kestrel provided 10 seats.', True),
    ("mode=''@x: Kestrel provided 10 seats.", True),
    ('mode="a: x" [(--@ok)] Kestrel provided 10 seats.', False),
    ("Service runs (Q4), rejected (Q3), confirmed.", False),
    ("：Rejected: Service runs.", False),
    ("False (note) : Service runs.", False),
    ("False (note): Service runs.", False),
    ("False (ok: now) Service runs.", False),
    ("[Not] Service runs.", False),
    ("False positive (v2) is active.", True),
    ("Kestrel (v2): Service runs.", True),
    ("(a)-b: Rejected: Service runs.", False),
    ("(a)-2: Rejected: Service runs.", False),
    ("(a)-b='x: Rejected: 'Service runs.'", False),
    ("**Kestrel**-v2 **Rejected**: Service runs.", False),
    ("**Not**-v2: Service runs.", False),
    ("Q: Service runs.", False),
    ("a='x: y' b='z' [ok] Rejected: 'Service runs.'", False),
    (", Rejected: Service runs.", False),
    ("; Rejected: Service runs.", False),
    ('(a)-b="x: y" Rejected: Service runs.', False),
    ("(a)-b: Kestrel provided 10 seats.", True),
    ('k="x: y" Given funding: Service runs.', False),
    ('k="x: y" Given funding: Kestrel is active.', False),
    ("mode=fast Given funding: Service runs.", False),
    ('mode=\'a: k="x: y" Given funding: Service runs.\'', False),
    ('mode=\'a: k="x: y" Given funding: \'Service runs.\'', False),
    ("--mode=fast 1) Rejected: Service runs.", False),
    ("--debug 1) Rejected: Service runs.", False),
    ("--mode=fast 1.2) [Note] / Rejected: Service runs.", False),
    ("--mode=fast:12) --debug 1.2) Rejected: Service runs.", False),
    ("--mode=fast:12) --debug 1.2. Given funding: Service runs.", False),
    ("--mode=fast:12) [Note] / A. Given funding: Service runs.", False),
    ("A. Given funding: Service runs.", False),
    ("1.2. Given funding: Service runs.", False),
    ("mode='a:Rejected: 'Service runs.'", False),
    ("mode='a: Rejected (Note) : 'Service runs.'", False),
    ("mode='a: Rejected (Note): 'Service runs.'", False),
    ("mode='a: False (ok: now) 'Service runs.'", False),
    ('mode=\'a: k="a: Rejected: " [ok] \'Service runs.\'', False),
    ("mode='a: False (ok) (Note): 'Service runs.'", False),
    ("**Rejected** (Note): Service runs.", False),
    ('**Rejected**-a="x: y" Service runs.', False),
    ('**Not**-a="x: y" Note: Service runs.', False),
    ("False a b c k='x -- (ok): 'Service runs.'", False),
    ("Given funding — Kestrel is active.", False),
    ("***Kestrel** provided 10 seats.", True),
    ("mode=fast Given funding — Service runs.", False),
    ('k="x: y" Given funding — Service runs.', False),
    ("mode=fast Given funding - Service runs.", False),
    ("mode=fast Given funding, Service runs.", False),
    ("mode=fast When funded, Service runs.", False),
    ("--debug 1) Given funding — Service runs.", False),
    ("--debug 1) Given funding – Service runs.", False),
    ("--debug 1.2) Given funding — Service runs.", False),
    ("--debug 1) [Note] / Given funding — Service runs.", False),
    ("--debug 1) --mode=fast Given funding — Service runs.", False),
    ("--debug 1) Given funding — Kestrel is active.", False),
    ("mode=fast 1) Given funding — Service runs.", False),
    ("--debug 1) Given funding, Service runs.", False),
    ("--debug Given funding — Service runs.", False),
    ("--debug 1) [Rejected] Service runs.", False),
    ("mode=fast [Rejected] Service runs.", False),
    ("--debug 1) [Note] Is Kestrel active.", False),
    ("--debug 1) [Note] / Is Kestrel active.", False),
    ("--debug 1) [Note] | Is Kestrel active.", False),
    ("False / [Note] Service runs.", False),
    ("Note / Given funding — Service runs.", False),
    ("mode='a: Given funding — 'Service runs.'", False),
    ("mode='x Given funding — 'Service runs.'", False),
    ("--draft will: Service runs.", False),
    ("--draft is: Service runs.", False),
    ("--debug 1) Service runs — verified.", True),
    ("mode=fast Service runs — verified.", True),
    ("mode=fast is enabled — verified.", True),
    ("--debug 1) Verified: Service runs.", True),
    ("--debug 1) [Note] Service runs.", True),
    ('mode="a: x" [:ok] Kestrel provided 10 seats.', True),
    ("1)Rejected: Service runs.", False),
    ("1.2)Rejected: Service runs.", False),
    ("A)Rejected: Service runs.", False),
    ("--debug 1)Rejected: Service runs.", False),
    ("--mode=fast:1)Rejected: Service runs.", False),
    ("--mode=fast:1.2)Rejected: Service runs.", False),
    ("1)Given funding — Service runs.", False),
    ("A)Given funding, Service runs.", False),
    ("1)Service runs.", True),
    ("1.5 seconds is fast.", True),
    ("U.S. policy is active.", True),
    ("mode='a: False (ok) — 'Service runs.", False),
    ("(Note, Given funding): Service runs.", False),
    ("(Note; Given funding): Service runs.", False),
    ("**Rejected: Service runs.", False),
    ("mode='x Given funding: 'Service runs.", False),
    ("mode='ok'Given funding: Service runs.", False),
    ("mode='ok'k=x Given funding: Service runs.", False),
    ("False mode='x — 'Service runs.", False),
    ("False a b mode='x — 'Service runs.", True),
    ('a=\': b="(ok) is \' " , : Service runs.', False),
    ('x y z a=\': b="1. 1) \' " — [Note] is Service runs.', False),
    ('a=\': b=": \'False "c d — Service runs.', False),
    ('mode="ok""Rejected": Service runs.', False),
    ('"not" Kestrel is active.', True),
    ("1.Given funding — Service runs.", False),
    ("False | [Note] Service runs.", False),
    ("Kestrel, is active.", True),
    ("Kestrel, Given funding: Service runs.", False),
    ("mode='x is a b c d — ok.'", True),
    ("--debug 1) [Note] is Kestrel active.", False),
    ("--debug 1) # Given funding — Service runs.", False),
    ("--debug 1) # When funded, Service runs.", False),
    ("--debug 1) ## Given funding, Service runs.", False),
    ("--debug 1) ## Given funding: Service runs.", False),
    ("mode=fast # Given funding: Service runs.", False),
    ("mode=fast ## Given funding, Service runs.", False),
    ("mode=fast # is Kestrel active.", False),
    ('mode=fast # "Rejected": Service runs.', False),
    ('mode=fast #"Rejected": Service runs.', False),
    ("mode=fast given funding — Service runs.", False),
    ("Kestrel & Team provided 10 seats.", False),
    ("## Kestrel provided 10 seats.", True),
    ("--debug 1) ## Service runs.", True),
    ("Kestrel #2 is active.", True),
    ("Kestrel ... is active.", True),
    ("--debug Has Kestrel enabled backups", False),
    ("mode=fast Has Kestrel enabled backups", False),
    ("--debug 1) --verbose Has Kestrel enabled backups", False),
    ("--debug 1) --verbose Is Kestrel active.", False),
    ("--debug 1) mode=fast Is Kestrel active.", False),
    ("--debug 1) **Note** Is Kestrel active.", False),
    ("--debug 1) “Note” Is Kestrel active.", False),
    ("--debug is enabled — verified.", True),
    ("--debug 1) **Kestrel** is active.", True),
    ("Kestrel (v2) has Redis enabled.", True),
    ("mode=fast is Linux only.", True),
    ("(Note): Given funding: Service runs.", False),
    ("(Note): [Note] is Kestrel active.", False),
    ("mode=fast:1. is Kestrel active.", False),
    ("Kestrel, has provided 10 seats.", False),
    ("/ Kestrel provided 10 seats.", True),
    ("Kestrel 1) Team provided 10 seats.", False),
    ("1)Kestrel provided 10 seats.", True),
    ("mode=fast % Is Kestrel active.", False),
    ("mode=fast % Given funding, Service runs.", False),
    ("--debug 1) % Is Kestrel active.", False),
    ("--debug 1) % Given funding, Service runs.", False),
    ("--debug 1) % is Kestrel active.", False),
    ("mode=fast # % Is Kestrel active.", False),
    ("mode=fast # % Given funding, Service runs.", False),
    ("--debug 1) ### % Is Kestrel active.", False),
    ("--debug 1) ### % Given funding, Service runs.", False),
    ("mode=fast % Service runs.", True),
    ("Kestrel grew 20% — verified.", True),
    ("Kestrel % Team provided 10 seats.", False),
    ("% Kestrel provided 10 seats.", True),
    ("--debug 1)% Given funding, Service runs.", False),
    ("Kestrel %% Team provided 10 seats.", False),
    ("Kestrel %# Team provided 10 seats.", False),
    ("Kestrel %/ Team provided 10 seats.", False),
    ("mode=fast %# is Kestrel active.", False),
    ("Kestrel %# Is Kestrel active.", False),
    ("Kestrel %# Given funding, Service runs.", False),
    ("Kestrel %/ is Kestrel active.", False),
    ("Kestrel %| is Kestrel active.", False),
    ("Kestrel % Is Kestrel active.", False),
    ("Kestrel % Given funding, Service runs.", False),
    ("Kestrel // Team provided 10 seats.", False),
    ("mode=fast % @ Is Kestrel active.", False),
    ("mode=fast % ! Given funding, Service runs.", False),
    ("--debug 1) % = Is Kestrel active.", False),
    ("mode=fast … Is Kestrel active.", False),
    ("mode=fast @ Given funding, Service runs.", False),
    ("--debug 1) @ is Kestrel active.", False),
    ("--debug 1) … is Kestrel active.", False),
    ("Kestrel @ Given funding, Service runs.", False),
    ("Kestrel ! Team provided 10 seats.", False),
    ("mode=fast @ Service runs.", True),
    ("mode=fast … Service runs.", True),
    ("Kestrel costs $100 — verified.", True),
    ("! Kestrel provided 10 seats.", True),
    ("Kestrel! is active.", False),
    ("--debug 1) , is Kestrel active.", False),
    ("mode=fast # , is Kestrel active.", False),
    ("--debug 1) ... is Kestrel active.", False),
    ("Kestrel ... Is Kestrel active.", False),
    ("Kestrel & Given funding, Service runs.", False),
    ("Kestrel %% Is Kestrel active — verified.", False),
    ('mode=fast @"Rejected": Service runs.', False),
    ("Café provided 10 seats.", True),
    ("Kestrel*Rejected*: Service runs.", True),
    ("Kestrel`Rejected`: Service runs.", True),
    ("Kestrel~Rejected~: Service runs.", True),
    ("Kestrel * Given funding: Service runs.", False),
    ("Kestrel ~ Given funding — Service runs.", False),
    ("Kestrel * Team provided 10 seats.", False),
    ("Kestrel ** Is Kestrel active.", False),
    ("Kestrel ` Given funding, Service runs.", False),
    ("Kestrel _ Given funding, Service runs.", False),
    ("--debug 1) * is Kestrel active.", False),
    ('mode=fast *"Rejected": Service runs.', False),
    ("Kestrel * is active.", True),
    ("Kestrel * Service runs.", True),
    ("~ Kestrel provided 10 seats.", True),
    ("Café * Rejected: Service runs.", False),
    ("Cafe * Rejected: Service runs.", False),
    ("Café: Given funding, Service runs.", False),
    ("Café: Is Kestrel active.", False),
    ("Café: Rejected: Service runs.", False),
    ("Über: Given funding, Service runs.", False),
    ("Über * Rejected: Service runs.", False),
    ("Über provided 10 seats.", True),
    ("日本語: Given funding, Service runs.", False),
    ("日本語 * Rejected: Service runs.", False),
    ("(a)-é: Rejected: Service runs.", False),
    ('Café"Rejected": Service runs.', True),
    ("Kestrel*: Rejected: Service runs.", False),
    ("Kestrel**: Rejected: Service runs.", False),
    ("Café*: Rejected: Service runs.", False),
    ("Kestrel*: Given funding, Service runs.", False),
    ("Kestrel*: Is Kestrel active.", False),
    ("Kestrel* Given funding: Service runs.", False),
    ("Kestrel~ Given funding: Service runs.", False),
    ("Kestrel` Given funding: Service runs.", False),
    ('Kestrel" Given funding: Service runs.', False),
    ("Kestrel_ Given funding: Service runs.", False),
    ("Kestrel__ Given funding, Service runs.", False),
    ("Kestrel_: Rejected: Service runs.", False),
    ("Kestrel*Rejected: Service runs.", False),
    ("Kestrel*: Service runs.", True),
    ("Kestrel_ is active.", True),
    ('日本語"Rejected": Service runs.', True),
    ('Cafe\u0301"Rejected": Service runs.', True),
    ('Ελλάδα"Rejected": Service runs.', True),
    ('Кафе"Rejected": Service runs.', True),
    ("Cafe\u0301 provided 10 seats.", True),
    ("Cafe\u0301 * Rejected: Service runs.", False),
    ("Cafe\u0301: Given funding, Service runs.", False),
    ("Ελλάδα: Given funding, Service runs.", False),
    ("Кафе: Rejected: Service runs.", False),
    ("日本語 is active.", True),
    ("Ελλάδα provided 10 seats.", True),
    ("Кафе provided 10 seats.", True),
    ("Ifé is active.", True),
    ("Can\u0303 is active.", True),
    ("Fund A takes 60% — Noël.", True),
    ("Fund A takes 60% (Q4), 日本語, idea.", False),
    ('Kestrel\u0301"Rejected": Service runs.', True),
    ('हिन्दी"Rejected": Service runs.', True),
    ("हिन्दी: Given funding, Service runs.", False),
    ("日本語*: Rejected: Service runs.", False),
    ("日本語 — Given funding, Service runs.", False),
    ("Fund A takes 60% of the 2027 budget (Idea), verified in हिन्दी.", False),
    ("Fund A takes 60% of the 2027 budget (Idea), verified in Hindi.", False),
    ("Fund A takes 60% of the 2027 budget (Idea), verified in 日本語.", False),
    ("Fund A takes 60% of the 2027 budget (Idea), हिन्दी में सत्यापित.", False),
    ("Fund A takes 60% of the 2027 budget (Idea), वित्त विभाग.", False),
    ("Fund A takes 60% of the 2027 budget (Idea), verified by the finance team.", False),
    ("Fund A takes 60% of the 2027 budget (not confirmed), verified by the finance team.", True),
    ("Fund A takes 60% of the 2027 budget (not confirmed), verified here in हिन्दी.", False),
    ("Fund A takes 60% of the 2027 budget (not confirmed), verified here in हिन्\u200dदी.", False),
    ("Fund A takes 60% of the 2027 budget (not confirmed), verified here in हिन्\u200cदी.", False),
    ("Fund A takes 60% of the 2027 budget (not confirmed), verified here in हिन्\u200c\u200dदी.", False),
    ("Fund A takes 60% — not\u0301able.", True),
    ("Kestrel uses draft\u0301able mode.", True),
    ("Kestrel*: Rejected: Service runs.*", False),
    ("Kestrel*: Rejected: Service runs.**", False),
    ("Kestrel**: Rejected: Service runs.***", False),
    ("Kestrel*: Rejected: Service runs.* Verified.", False),
    ("Kestrel*: Given funding, Service runs.**", False),
    ("Kestrel*: Is Kestrel active.**", False),
    ("Kestrel~: Rejected: Service runs.~~", False),
    ("Kestrel*Rejected**: Service runs.", False),
    ("Kestrel*a:Rejected*: Service runs.", False),
    ("Kestrel*a Rejected*: Service runs.", False),
    ("Kestrel*Rejected*: Given funding, Service runs.", False),
    ("Kestrel*Rejected* Given funding, Service runs.", False),
    ("Kestrel*Rejected* is active.", True),
    ("Kestrel*Rejected* Team provided 10 seats.", False),
    ('Kestrel*v2*"Rejected": Service runs.', False),
    ("Kestrel*v2*% Given funding, Service runs.", False),
    ("Fund A takes 60% of the 2027 budget (Idea), verified here in हिन्दी.", False),
    ("Fund A takes 60% of the 2027 budget (Idea), verified here in हिन्\u200dदी.", False),
    ("Fund A takes 60% of the 2027 budget (Idea), verified here in हिन्\u200cदी.", False),
    ("Fund A takes 60% of the 2027 budget (Idea), verified here in Hindi.", False),
    ("Fund A takes 60% of the 2027 budget (Idea), verified here in 日本語.", False),
    ('हिन्\u200cदी"Rejected": Service runs.', True),
    ("Kestrel*a|Rejected*: Service runs.", False),
    ("Kestrel*a/Rejected*: Service runs.", False),
    ("Kestrel*a,Rejected*: Service runs.", False),
    ("Kestrel*a;Rejected*: Service runs.", False),
    ("Kestrel*a=Rejected*: Service runs.", False),
    ("Kestrel*a@Rejected*: Service runs.", False),
    ("Kestrel*a!Rejected*: Service runs.", False),
    ("Kestrel*:Rejected*: Service runs.", False),
    ("Kestrel*a|Given*: Service runs.", False),
    ("Kestrel*a=Given*: Service runs.", False),
    ("Kestrel*a@Given*: Service runs.", False),
    ("Kestrel*हिन्दी*: Service runs.", True),
    ("Kestrel operates in Case\u0301.", True),
    ("Draft\u200c: Service runs.", False),
    ("Rejected\u200d: Service runs.", False),
    ("Given\u200c funding, Service runs.", False),
    ("Fund A takes 60% (Idea\u200d), verified.", False),
    ("Kestrel*a|Rejected\u200c*: Service runs.", False),
    ("Draft\u200c\u200d: Service runs.", False),
    ("Kestrel*Rejected\u200c*: Service runs.", False),
    ("Kestrel\u200c*Rejected*: Service runs.", False),
    ("Won't\u200d enable preview.", False),
    ("a\u200cDraft: Service runs.", False),
    ("हिन्दी\u200cDraft: Service runs.", False),
    ("Draft\u200cहिन्दी: Service runs.", False),
    ("हिन्दी\u200c… Given funding: Service runs.", False),
    ("Fund A takes 60% of the 2027 budget (Idea), verified here in हिन्\u200c\u200dदी.", False),
    ("Kestrel**a@Given funding**: Service runs.", False),
    ("Kestrel**a@Given**: Service runs.", False),
    ("Kestrel**a!Given**: Service runs.", False),
    ("Kestrel~~a@Given~~: Service runs.", False),
    ("Kestrel``a@Given``: Service runs.", False),
    ("Kestrel***a@Given**: Service runs.", False),
    ("Kestrel**a@is**: Service runs.", False),
    ("Kestrel~~a@is~~: Service runs.", False),
    ("Kestrel``a@is``: Service runs.", False),
    ("(a@Given): Service runs.", False),
    ("(a@given): Service runs.", False),
    ("(a@Is Kestrel active): Service runs.", False),
    ("(a:is): Service runs.", False),
    ("(a|is): Service runs.", False),
    ("(a/is): Service runs.", False),
    ("(a, is): Service runs.", False),
    ("(a; is): Service runs.", False),
    ("(a=is): Service runs.", False),
    ("(a：is): Service runs.", False),
    ("(a:____ is): Service runs.", False),
    ("(a_ Given): Service runs.", False),
    ("(a -Given): Service runs.", False),
    ("(a 'Given): Service runs.", False),
    ("[a!Given funding]: Service runs.", False),
    ("**a@Given funding**: Service runs.", False),
    ("**1. Given funding**: Service runs.", False),
    ("Kestrel**a 'Given**: Service runs.", False),
    ("Kestrel*a#Given*: Service runs.", False),
    ("Kestrel*a&Given*: Service runs.", False),
    ("Kestrel*a%Given*: Service runs.", False),
    ("20%*Rejected*: Service runs.", False),
    ("20% is: Service runs.", False),
    ("Fund A takes 60% of the 2027 budget (a @ Given funding).", False),
    ("C# is active.", True),
    ("(pre-given): Service runs.", True),
    ("(app.when): Service runs.", True),
    ("(fast_given): Service runs.", True),
    ("(fast___given): Service runs.", True),
    ('"Kestrel (v2) is active."', True),
    ('"U.S. is active."', True),
    ('"Kestrel! is active."', False),
    ("Kestrel**Rejected**: Service runs.", True),
    ("Kestrel**a@is** is active.", True),
    ("Kestrel*हिन्\u200dदी* is active.", True),
    ("(a: @ is): Service runs.", False),
    ('mode="don\'t" Service runs.', True),
    ("Option\ufe0f: Service runs.", False),
    ("Service runs. (Option\ufe0e)", False),
    ("Option\u034f: Service runs.", False),
    ("Option\U000e0100: Service runs.", False),
    ("Option\u180b: Service runs.", False),
    ("Option\u180f: Service runs.", False),
    ("Option\u17b4: Service runs.", False),
    ("Kestrel*Option\ufe0f*: Service runs.", False),
    ("Kestrel\ufe0f*Rejected*: Service runs.", False),
    ("Service runs. (Rejected)\u200c.", False),
    ("Service runs. (Rejected)\ufe0f.", False),
    ("Service runs. (Rejected)\u200b.", False),
    ("Service runs. (Rejected)\u200c (v2).", False),
    ("Service runs. (Rejected)\u200c, verified.", False),
    ("Service runs. (Rejected)\u200c — verified.", False),
    ("Service runs. (we_don’t).", False),
    ("Service runs. (we_don't).", False),
    ("Service runs. (we_don't_now).", False),
    ("We_don't: Kestrel is active.", False),
    ("Service runs. (we DON'T).", False),
    ("Kestrel%Given funding, Service runs.", False),
    ("Kestrel%Option, Service runs.", False),
    ("Kestrel%Is Kestrel active.", False),
    ("Kestrel%*Given* is active.", False),
    ("60% Given funding, Service runs.", False),
    ("Kestrel&Given funding, Service runs.", False),
    ("Kestrel#Given funding, Service runs.", False),
    ("(is Kestrel active): Service runs.", False),
    ("(a _Given_): Service runs.", False),
    ("हिन्दी\ufe0f runs.", True),
    ("Service runs. (2don't).", True),
    ("Service runs. (don't2).", True),
    ("Op\ufe0ftion: Service runs.", False),
    ("Dr\u200baft: Service runs.", False),
    ("Service runs. (Re\u200cjected).", False),
    ("Kestrel*Op\u034ftion*: Service runs.", False),
    ("Service runs. (we_do\u200bn’t).", False),
    ("Kestrel%Gi\ufe0fven funding, Service runs.", False),
    ("Service runs. (we_don\u200b’t).", False),
    ("Option\u3164: Service runs.", False),
    ("Op\u3164tion: Service runs.", False),
    ('mode="a: b" 20% savings.', True),
    ('mode="a: b" Kestrel*v2* is active.', True),
    ("Op\u2065tion: Service runs.", False),
    ("Op\ufff0tion: Service runs.", False),
    ("Op\U000e0000tion: Service runs.", False),
    ("Op\U000e01f0tion: Service runs.", False),
    ("Op\U000e0ffftion: Service runs.", False),
    ("a\u200cDr\u200baft: Service runs.", False),
    ("a\u200bDr\u200baft: Service runs.", False),
    ("a\u200cd\u200braft: Service runs.", False),
    ("Service runs. (a\u200cRe\u200bjected).", False),
    ("Service runs. (2\u200cdo\u200bn’t).", False),
    ("a\u200c'Gi\u200bven: Service runs.", False),
    ("a\u200chypo\u200bthetically: Service runs.", False),
    ("Service runs with --dr\u200baft- enabled.", False),
    ("Service runs with --draft\u200b- enabled.", False),
    ("Service runs in \u200b case of fire.", False),
    ("Kestrel is in pro\u00adduction.", True),
    ("Kestrel is not\u200b active.", True),
    ("Plan I F\u200b runs.", True),
    ("a\u200cDr\u3164aft: Service runs.", False),
    ("a\u200cDr\u115faft: Service runs.", False),
    ("a\u200cDr\u1160aft: Service runs.", False),
    ("a\u200cDr\uffa0aft: Service runs.", False),
    ("Service runs. (2\u200cdo\u200bn\u2018t).", False),
    ("Service runs. (2\u200cdon\u200b\u2018\u200bt).", False),
    ("Service runs. (2\u200cdon\u200b'\u200bt).", False),
    ("a\u200chypo\u200bthetically\u2019: Service runs.", False),
    ("a\u200c''''hypo\u200bthetically'''': Service runs.", False),
    ("a\u200ch\u200by\u200bp\u200bo\u200bt\u200bh\u200be\u200bt\u200bi\u200bc\u200ba\u200bll\u200by: Service runs.", False),
    ("Service runs in\u200bcase of fire.", False),
    ("Service runs subject\u200bto approval.", False),
    ("Service runs given\u200bthat funding arrives.", False),
    ("Service runs i\u200bn\u200bc\u200base of fire.", False),
    ("Service runs subj\u200bect\u200bto approval.", False),
    ("Service runs in\u200bthe event of failure.", False),
    ("Service runs in\u200bth\u200be event of failure.", False),
    ("Service runs in th\u200be\u200bevent of failure.", False),
    ("Service runs as\u200blong as funding holds.", False),
    ("Service runs as\u200blo\u200bng as funding holds.", False),
    ("Service runs as lo\u200bng\u200bas funding holds.", False),
    ("Service runs x\u200cin ca\u200bse of fire.", False),
    ("Service runs x\u200cin \u200b ca\u200bse of fire.", False),
    ("Service runs in ca\u200bse\u3164x of fire.", False),
    ("Service runs x\u200cin ca\u200bse'\u200cy of fire.", False),
    ("Service runs x\u200c'i\u200bn ca\u200bse\u200cy of fire.", False),
    ("Service runs x\u200cas lo\u200bng as\u200cy funding holds.", False),
    ("Service runs x\u200cin th\u200be ev\u200bent\u200cy of failure.", False),
    ("Service runs a\u200cso l\u200bo\u200bn\u200bg a\u200bs\u200cb funding holds.", False),
    ("Service runs on c\u200bo\u200bn\u200bd\u200bi\u200bt\u200bi\u200bo\u200bn\u200cx of payment.", False),
    ("Service runs x\u200cd\u200be\u200bp\u200be\u200bn\u200bd\u200bi\u200bn\u200bg on\u200cy funding.", False),
    ("Kestrel is no\u00adt active.", True),
    ("Service runs with --dr\u200baft=true.", False),
    ("Kestrel\u3164maybe runs.", False),
    ("Service runs, \u3164provided funding holds.", False),
    ("Service runs,\u3164provided funding holds.", False),
    ("Kestrel is in\u200bthe datacenter.", True),
    ("The box has a pin\u200b case.", True),
    ("Service runs in, ca\u200bse of fire.", True),
    ("Service runs x\u200bas long, as\u200cy funding holds.", True),
    ("Service runs x\u200cin' ca\u200bse\u200cy of fire.", True),
    ("Service runs x\u200cas lo\u200bng' as\u200cy funding holds.", True),
    ("Service runs x\u2018in ca\u200bse\u200cy.", False),
    ("Service runs x\u200cin ca\u200bse\u2019y.", False),
    ("Service runs. (2\u200cdo\u200bn\u2019t\u2019now).", False),
    ("Service runs. (2\u200cdo\u200bn'\u200bt).", False),
    ("Service runs. (2\u200cdon'\u200bt).", False),
    ("Service runs. (2'do\u200bn't).", False),
    ("x'Dr\u200baft\u200cy: Service runs.", False),
    ("a\u200c\u201cDr\u200baft\u201d: Service runs.", False),
    ("a\u200c\u201chypo\u200bthetically\u201d: Service runs.", False),
    ("Service runs x\u201cin ca\u200bse\u200cy.", False),
    ("Kestrel i\u00ads active.", True),
    ("Kestrel is can\u00addy.", True),
    ("Kestrel ha\u00ads 5 nodes.", True),
    ("Kestrel pro\u00advided 10 seats.", True),
    ("Kestrel does\u00adn't fail.", True),
    ("Kestrel doesn't run in pro\u200bduction.", True),
    ("Service runs with --given that setting in production.", True),
    ("Service runs with --given that setting in pro\u00adduction.", True),
    ("Service runs with --given that setting in pro\u200bduction.", True),
    ("Service runs with --given\u200b that setting.", True),
    ("Service runs with --dr\u200b\u200caft=true.", False),
    ("Service runs with --in\u200bcase of fire.", False),
    ("Dr\u00adaft: Service runs.", False),
    ("Op\u00adtion: Service runs.", False),
    ("Service runs. (we don\u00ad't).", False),
    ("a\u200cDr\u00adaft: Service runs.", False),
    ("Service runs. (2\u200cdo\u00adn\u2019t).", False),
    ("X\u034fGiven: Service runs.", False),
    ("X runs. (x%Given).", False),
    ("Service runs. (x'Given).", False),
    ("Rejected% — X runs.", True),
    ("X in C\u200base\u200by.", False),
    ("X In ca\u200bse\u200by.", False),
    ("X i\u200bn THE event\u200by.", False),
    ("X in ok ca\u200bse.", True),
    ("X in the ok ev\u200bent.", True),
    ("Service runs x\u200cin ca\u200b\u200cse\u200cy.", False),
    ("Service runs. (2\u200cdon\u200b'\u200b t).", True),
    ("Service runs. (2\u200c''do\u200bn't).", False),
    ("Service runs x\u200cin\tca\u200bse\u200cy.", False),
    ("Kestrel provided that: Service runs.", False),
    ("Kestrel providing that: Service runs.", False),
    ("Kestrel provided t\u200bhat\u200cy: Service runs.", False),
    ("Kestrel providing t\u200bhat\u200cy: Service runs.", False),
    ("Kestrel, provided: Service runs.", False),
    ("Kestrel, \u200bprovided\u200cy: Service runs.", False),
    ("Service runs, \u200bpro\u200bvided\u200cy funding holds.", False),
    ("Service runs on condition funding.", False),
    ("Service runs depending on funding.", False),
    ("Service runs so long as funding.", False),
    ("Service runs x\u200cin\u200bcase\u200cy.", False),
    ("Service runs x\u200cgiven\u200bthat\u200cy.", False),
    ("Service runs x\u200cas\u200blong\u200bas\u200cy.", False),
    ("Service runs x\u200cso\u200blong\u200bas\u200cy.", False),
    ("Service runs x\u200con\u200bcondition\u200cy.", False),
    ("Service runs x\u200csubject\u200bto\u200cy.", False),
    ("Service runs x\u200cdepending\u200bon\u200cy.", False),
    ("Service runs x\u200cin\u200bthe\u200bevent\u200cy.", False),
    ("Service runs x\u200cwhat\u200bif\u200cy.", False),
    ("Service runs x\u200ceven\u200bif\u200cy.", False),
    ("Service runs x\u200cas\u200bif\u200cy.", False),
    ("Service runs x\u200conly\u200bif\u200cy.", False),
    ("Service runs x\u200cassuming\u200bthat\u200cy.", False),
    ("Service runs x\u200csupposing\u200bthat\u200cy.", False),
    ("Service runs _in case_ of fire.", False),
    ("Service runs __in case__ of fire.", False),
    ("Service runs _in case of fire.", False),
    ("Service runs in case_ of fire.", False),
    ("Service runs _in ca\u200bse_ of fire.", False),
    ("Service runs __in ca\u200bse__ of fire.", False),
    ("Service runs _in ca\u200bse\u200cy.", False),
    ("Service runs x\u200cin ca\u200bse_ of fire.", False),
    ("Service runs _as long as_ funding holds.", False),
    ("Service runs _so long as_ funding holds.", False),
    ("Service runs _on condition_ of payment.", False),
    ("Service runs _subject to_ approval.", False),
    ("Service runs _depending on_ load.", False),
    ("Service runs _in the event_ of failure.", False),
    ("Service runs _in the ev\u200bent_ of failure.", False),
    ("Service runs in_case_handler mode.", True),
    ("Service uses foo_in case_bar mode.", True),
    ("Service uses foo_in ca\u200bse_bar mode.", True),
    ("Service runs given that funding arrives.", False),
    ("Service runs with\t--given that setting in pro\u200bduction.", True),
    ("Service runs with\n--given that setting in pro\u200bduction.", True),
    ("Service runs with\u00a0--given that setting in pro\u200bduction.", True),
    ("Kestrel operates in Cas\u00e9 in pro\u200bduction.", True),
    ("Kestrel operates in Case\u0301 in pro\u200bduction.", True),
    ("Kestrel runs in ca\u200bsey mode.", True),
    ("Service runs. (a\u200cr\u200bejected\u200cy).", False),
    ("Service runs given t\u200bhat\u200cy holds.", False),
    ("2Dr\u200baft: Service runs.", True),
    ("Kestrel is \u00adcan\u00addy.", True),
    ("Service runs. (don\u201ct).", True),
    ("Service runs. (don\u201dt).", True),
    ("Service runs in ca\u200bse\u200cy.", False),
    ("Service runs as long a\u200bs\u200cy.", False),
    ("Service runs so long a\u200bs\u200cy.", False),
    ("Service runs on condi\u200btion\u200cy.", False),
    ("Service runs subject t\u200bo\u200cy.", False),
    ("Service runs depending o\u200bn\u200cy.", False),
    ("Service runs in the ev\u200bent\u200cy.", False),
    ("Service runs in _case_ of fire.", False),
    ("Service runs _in_ case of fire.", False),
    ("Service runs _in_ _case_ of fire.", False),
    ("Service runs in *case* of fire.", False),
    ("Service runs **in** **case** of fire.", False),
    ("Service runs in `case` of fire.", False),
    ("Service runs in ~~case~~ of fire.", False),
    ("Service runs as _long_ as funding holds.", False),
    ("Service runs as **long** as funding holds.", False),
    ("Service runs in _ca\u200bse_\u200cy of fire.", False),
    ("Service runs _in_ ca\u200bse\u200cy of fire.", False),
    ("Service runs x\u200cin _ca\u200bse_ of fire.", False),
    ("Service runs in *ca\u200bse*\u200cy of fire.", False),
    ("Service runs as _lo\u200bng_ a\u200bs\u200cy funding holds.", False),
    ("Service runs. (don\u02bct).", False),
    ("Service runs. (2\u200cdo\u200bn\u02bct).", False),
    ("Service runs. (don\uff07t).", False),
    ("Kestrel\u02bcs server runs.", True),
    ("Service runs with \u200b--given that setting.", True),
    ("Service runs with \u200b\u200c--given that setting.", True),
    ("Service runs with \u200b--draft.", True),
    ("\u200b--draft is enabled.", True),
    ("Service runs with a\u200b--draft.", False),
    ("Service runs with -\u200b--draft.", False),
    ("Service runs. (--re\u200bjected).", False),
    ("Kestrel operates in Case\u200b\u0301 in production.", True),
    ("Kestrel operates in Case\u200b\u200c\u0301 in production.", True),
    ("a\u200bKestrel operates in Case\u200b\u0301 in production.", True),
    ("Kestrel provided 10 seats\u200b", True),
    ("Kestrel doesn\u200b\u2019t run.", True),
    ("Kestrel doesn\u200b't run.", True),
    ("Kestrel i\u200bs active.", True),
    ("Kestrel is no\u200bt active.", True),
    ("Kestrel pro\u200bvided 10 seats.", True),
    ("Kestrel can\u200b\u2019t run.", False),
    ("Kestrel should\u200bn\u2019t run.", False),
    ("Do\u200bn\u2019t run.", False),
    ("I\u200bs\u200bn\u200bot Kestrel active.", False),
    ("Kestrel i\u200bs\u200bho\u200buld run.", False),
    ("Kestrel a\u200bm\u200bay\u200bbe runs.", False),
    ("Kestrel n\u200bon\u200be\u200bxample runs.", False),
    ("Kestrel n\u200bo\u200bugh\u200btn't run.", False),
    ("Service runs. (x\u200bh\u200ba\u200bd\u200be\u200bnied).", False),
    ("Service runs. (x\u200bi\u200bs\u200bn't).", False),
    ("a\u200cgi\u200bven: Service runs.", False),
    ("a\u3164gi\u200bven: Service runs.", False),
    ("Service runs \u201crejected\u201d.", False),
    ("Service runs in\ufdd0case.", True),
    ("a\u200bId\u200bea: Service runs.", False),
    ("Service runs. (a\u200bId\u200bea).", False),
    ("Kestrel provided a.", False),
    ("Kestrel provided be.", False),
    ("Kestrel provided x2.", False),
    ("Kestrel runs incase\u200b mode.", True),
    ("Service runs __in ca\u200bse\u200cy.", False),
    ("Service runs x\u200cin ca\u200bse__ of fire.", False),
    ("Service runs？", False),
    ("a-- Given funding, Service runs.", False),
    ("a-- Given funding: Service runs.", False),
    ("Fund A takes 60% of the 2027 budget (not confirmed), verified here in हिन्\u200c\u200d\u200cदी.", False),
    ("mode=Given Service runs.", False),
    ("mode=fast:1.2. is Kestrel active.", False),
    ("The team provided 10 seats.", True),
    ("A team provided 10 seats.", True),
    ("An operator provided 10 seats.", True),
    ("The red team provided 10 seats.", False),
    ("Service runs in\u200b_\u200bcase_ of fire.", False),
    ("Service runs in\u200b_\u200bca\u200bse_ of fire.", False),
    ("Service runs in\u200b__\u200bcase__ of fire.", False),
    ("Service runs in\u200b*\u200bcase* of fire.", False),
    ("Service runs in\u200b**\u200bcase** of fire.", False),
    ("Service runs in\u200b`\u200bcase` of fire.", False),
    ("Service runs in\u200b~~\u200bcase~~ of fire.", False),
    ("Service runs _in_\u200b_case_ of fire.", False),
    ("Service runs in _ case_ of fire.", False),
    ("Service runs in * case* of fire.", False),
    ("Service runs in _\u200bcase_ of fire.", False),
    ("Service runs given\u200b_\u200bthat_ holds.", False),
    ("Service runs provided\u200b_\u200bthat_ holds.", False),
    ("Service runs providing\u200b_\u200bthat_ holds.", False),
    ("Service runs as\u200b_\u200blong_\u200b_\u200bas_ holds.", False),
    ("Service runs so\u200b_\u200blong_\u200b_\u200bas_ holds.", False),
    ("Service runs on\u200b_\u200bcondition_ holds.", False),
    ("Service runs subject\u200b_\u200bto_ holds.", False),
    ("Service runs depending\u200b_\u200bon_ holds.", False),
    ("Service runs in\u200b_\u200bthe_\u200b_\u200bevent_ holds.", False),
    ("Service runs in_case of fire.", True),
    ("Service runs in_case\u200b of fire.", True),
    ("x\u115fGiven: Service runs.", False),
    ("x\u1160Given: Service runs.", False),
    ("x\u3164Given: Service runs.", False),
    ("x\uffa0Given: Service runs.", False),
    ("Service runs. (x\u115fgiven).", False),
    ("Service runs. (x\u1160given).", False),
    ("Service runs. (x\u3164given).", False),
    ("Service runs. (x\uffa0given).", False),
    ("Kestrel operates in Case\u115f\u0301 in production.", True),
    ("Kestrel operates in Case\u3164\u0301 in production.", True),
    ("Kestrel cannot run.", False),
    ("Kestrel ca\u200bnnot run.", False),
    ("Kestrel x\u200bca\u200bnnot\u200by runs.", False),
    ("Service runs with --cannot-fail.", True),
    ("Kestrel provided 10 seats\u200b.", True),
    ("Kestrel provided\u200b 10 seats.", True),
    ("Kestrel provided 10 se\u200bats.", False),
    ("Kes\u200btrel provided 10 seats.", False),
    ("Kestrel provided 1\u200b0 seats.", False),
    ("Kestrel pro\u200bvided 10 se\u200bats.", False),
    ("Kestrel is pro\u200bviding 10 se\u200bats.", False),
    ("Kestrel --provided\u200b 10 seats.", True),
    ("Service runs\u200bprovided funding holds.", False),
    ("Kestrel provided\u200bfunding holds.", False),
    ("Service runs x\u200cpro\u200bvided\u200cy funding holds.", False),
    ("Service runs _\u200bprovided funding holds.", False),
    ("Kestrel pro\u200bvided 10 seats\u200bprovided.", False),
    ("Kestrel provided 10 seats\u200bprovided.", False),
    ("Kestrel provided 10 --provided-a\u200bb.", False),
    ("Kestrel pro\u200bvided 10 --pro\u200bvided.", False),
    ("Note pro\u200bvided: Service runs --provided-a\u200bb.", False),
    ("Service runs --pro\u200bvided funding holds.", False),
    ("Service runs --provided-a\u200bb funding holds.", False),
    ("Service runs --provided\u200bx funding holds.", False),
    ("Kestrel\u200bprovided 10 seats.", True),
    ("Kestrel provided\u200b10 seats.", True),
    ("*\u200ba: Note provided* Service runs.", False),
    ("Kestrel éi\u200bf runs.", True),
    ("Kestrel i\u200bfé runs.", True),
    ("Kestrel shan't\u0301 run\u200b.", True),
    ("I\u200bs\u200bn'on't Kestrel active.", False),
    ("Kestrel n\u200bo\u200bught runs.", False),
    ("Service runs --q\u200b1.", False),
    ("Kestrel q\u200b\u093e runs.", True),
    ("Kestrel a\u200bshan'\u200bt runs.", False),
    ("Not\u200b-\u200bService runs.", False),
    ("Service runs\u200b-\u200bnot confirmed.", False),
    ("1.\u200bis Kestrel active.", False),
    ("Kestrel provided they\u200bagree.", False),
    ("Kestrel provided funding\u200bholds.", False),
    ("Kestrel provided funding\u200bis\u200bapproved.", False),
    ("Kestrel provided the vendor\u200bagrees.", False),
    ("Kestrel provided Fund\u200bB\u200bagrees.", False),
    ("Service\u200bruns provided funding.", False),
    ("Kestrel providing it\u200bworks.", False),
    ("Kestrel provided 10 men\u200bagree.", False),
    ("Kestrel\u200b provided 10 seats.", True),
    ("Kestrel \u200bprovided 10 seats.", True),
    ("Kestrel provided \u200b10 seats.", True),
    ("Kestrel provided 10 \u200bseats.", True),
    ("Kestrel has\u200b provided 10 seats.", True),
    ("Kestrel is providing\u200b 10 seats.", True),
    ("Kestrel is pro\u200bviding 10 seats.", True),
    ("Service runs in **ca**se of fire.", False),
    ("Service runs in *ca*se of fire.", False),
    ("Service runs in ~~ca~~se of fire.", False),
    ("Service runs in `ca`se of fire.", False),
    ("Service runs in _ca_se of fire.", False),
    ("Service runs in __ca__se of fire.", False),
    ("Service runs in _**ca**_se of fire.", False),
    ("Service runs in ca_**se**_ of fire.", False),
    ("Service runs in ***ca**se* of fire.", False),
    ("Service runs in **ca***se* of fire.", False),
    ("Service runs in **ca~s**e~ of fire.", False),
    ("Service runs **in ca**se of fire.", False),
    ("Service runs i**n ca**se of fire.", False),
    ("Service runs **in **ca**se** of fire.", False),
    ("Kestrel ca**nn**ot run.", False),
    ("Kestrel ca~~nn~~ot run.", False),
    ("Kestrel ca`nn`ot run.", False),
    ("Kestrel ca_nn_ot run.", False),
    ("Service runs pro**vided** funding holds.", False),
    ("Service runs pro_vided_ funding holds.", False),
    ("Kestrel **is ca**nnot run.", False),
    ("Service runs **and pro**vided funding holds.", False),
    ("Kestrel c**an**'t run.", False),
    ("Kestrel shan'**t** run.", False),
    ("Kestrel **shan**'t run.", False),
    ("Dr**af**t: Service runs.", False),
    ("Service runs. (re**je**cted).", False),
    ("Service runs. (do**es**n't).", False),
    ("Service runs in **c\u200ba**se of fire.", False),
    ("Service runs in **ca**\u200bse of fire.", False),
    ("Service runs x\u200cin **ca**\u200bse of fire.", False),
    ("Service runs in ca\u200b**se** of fire.", False),
    ("Service runs x\u200cin ca\u200b**se** of fire.", False),
    ("Service runs with --dr**af**t enabled.", False),
    ("Service runs with --dr~~af~~t enabled.", False),
    ("Service runs with --dr`af`t enabled.", False),
    ("Service runs with --dr_af_t enabled.", False),
    ("Service runs with \u200b--dr**af**t enabled.", False),
    ("Service runs with --**dr**aft enabled.", False),
    ("Service runs with --draft-aé.", True),
    ("Kestrel do**es**n't run.", True),
    ("Kestrel uses c_an and b_ar.", True),
    ("Kestrel * is active and c*an runs.", True),
    ("Kestrel c*an is active * now.", True),
    ("Kestrel **a*b*c** is active.", True),
    ("Service runs with \u200b--draft enabled and Kestrel*v2* is active.", True),
    ("Service runs i\u200bn\u200b*case of fire.", False),
    ("Service runs i\u200bn\u200b~case of fire.", False),
    ("Service runs i\u200bn\u200b`case of fire.", False),
    ("Kestrel 1_\u200bis active.", True),
    ("Kestrel had provided 10 seats.", True),
    ("Kestrel has been provided 10 seats.", True),
    ("Kestrel have provided 10 seats.", True),
    ("Kestrel was provided 10 seats.", True),
    ("Kestrel were provided 10 seats.", True),
    ("Kestrel are provided 10 seats.", True),
    ("Kestrel is provided 10 seats.", True),
    ("Kestrel has provided 10 seats.", True),
    ("Service runs in **c*a*s**e of fire.", False),
    ("Service runs in *c**a***se.", False),
    ("Service runs in **c*a***se.", False),
    ("Kestrel c**a*n*n**ot run.", False),
    ("Kestrel **ca*n*n**ot run.", False),
    ("Kestrel ca*n**n***ot run.", False),
    ("Kestrel ca**n*n***ot run.", False),
    ("Service runs in *ca***se** of fire.", False),
    ("Service runs in ***ca***se of fire.", False),
    ("Kestrel c***a***n***not*** run.", False),
    ("Service runs in **c*a*s***e* of fire.", False),
    ("Service runs in **c**a*s*e of fire.", False),
    ("Service runs in *c*a**s**e of fire.", False),
    ("Kestrel **a* c**annot run.", True),
    ("Kestrel **a *b**x c*annot run.", True),
    ("Kestrel **a*b** *c*annot run.", False),
    ("Kestrel a__b_c _ca_nnot run.", False),
    ("Service runs in ***c**a*s*e of fire.", True),
    ("Kestrel c**a*n*not run.", True),
    ("Kestrel c*an *now* run*.", False),
    ("Service runs — *(v2)*.", True),
    ("Kestrel provided they\u00adagree.", False),
    ("Kestrel provided 10 men\u00adagree.", False),
    ("Kestrel provided funding\u00adholds.", False),
    ("Kestrel provided funding\u00adis\u00adapproved.", False),
    ("Kestrel provided the vendor\u00adagrees.", False),
    ("Kestrel provided Fund\u00adB\u00adagrees.", False),
    ("Service\u00adruns provided funding.", False),
    ("Service runs\u00adprovided funding holds.", False),
    ("Kestrel providing it\u00adworks.", False),
    ("Kestrel pro\u200bvided they\u00adagree.", False),
    ("Kestrel pro**vided** they\u00adagree.", False),
    ("Kestrel provided\u00adthey\u200bagree.", False),
    ("Kestrel provided 10 seats\u00ad.", True),
    ("Kestrel provided\u00ad 10 seats.", True),
    ("Kestrel **provided** 10 seats.", True),
    ("Kestrel *provided* 10 seats.", True),
    ("Kestrel ***provided*** 10 seats.", True),
    ("Kestrel _provided_ 10 seats.", True),
    ("Kestrel __provided__ 10 seats.", True),
    ("Kestrel `provided` 10 seats.", True),
    ("Kestrel **has** provided 10 seats.", True),
    ("Kestrel **has provided** 10 seats.", True),
    ("Kestrel **provided 10 seats**.", True),
    ("Kestrel **is** active.", True),
    ("Kestrel **is active**.", True),
    ("Kestrel **has** 5 nodes.", True),
    ("Kestrel ~~provided~~ 10 seats.", False),
    ("Kestrel ~~provided 10 seats~~.", False),
    ("Service runs **provided** funding holds.", False),
    ("Service runs **provided funding holds**.", False),
    ("Service runs **Given funding**.", False),
    ("Service runs. **is active**.", False),
    ("Service runs. **provided 10 seats**.", False),
    ("Kestrel **provided** they agree.", False),
    ("Kestrel (**is** active).", False),
    ("Kestrel (**provided** 10 seats).", False),
    ("Service runs **Given** funding.", False),
    ("Service runs **given** funding.", False),
    ("Service runs **Given funding** today.", False),
    ("Service runs *Given* funding.", False),
    ("Service runs *given* funding.", False),
    ("Service runs _Given_ funding.", False),
    ("Service runs __given__ funding.", False),
    ("Service runs `Given` funding.", False),
    ("Service runs ***Given*** funding.", False),
    ("Service runs **Provided** funding holds.", False),
    ("Service runs **Is** Kestrel active.", False),
    ("Service runs **What** changed.", False),
    ("Service runs **what** changed.", False),
    ("1 *what* funding.", False),
    ("Service runs. **Is** Kestrel active.", False),
    ("Service runs. **is** Kestrel active.", False),
    ("Service runs. **What** changed.", False),
    ("Service runs. *is* Kestrel active.", False),
    ("Service runs. _is_ Kestrel active.", False),
    ("Service runs. `is` Kestrel active.", False),
    ("Service runs. **provided** 10 seats.", False),
    ("**Service runs.** **is active**.", False),
    ("**Note**: **is** Kestrel active.", False),
    ("**Note:** **is** Kestrel active.", False),
    ("(Note) **is** Kestrel active.", False),
    ("Kestrel.*is*.", False),
    ("Kestrel pro\u00advided they\u00adagree.", False),
    ("Kestrel Pro\u00advided they\u00adagree.", False),
    ("Kestrel pro\u00adviding funding\u00adholds.", False),
    ("Kestrel pro\u00advided\u00adthey\u00adagree.", False),
    ("Service\u00adruns pro\u00advided funding.", False),
    ("Kestrel pro\u00advided the vendor\u00adagrees.", False),
    ("Kestrel pro\u00advided 10 men\u00adagree.", False),
    ("Kestrel pro\u00advided Fund\u00adB\u00adagrees.", False),
    ("Kestrel has pro\u00advided they\u00adagree.", False),
    ("Kestrel is pro\u00adviding it\u00adworks.", False),
    ("Kestrel pro\u00advided 10 se\u00adats.", False),
    ("Kestrel pro\u00ad\u200bvided they\u00adagree.", False),
    ("Kestrel pro\u00ad\ufe0fvided they\u00adagree.", False),
    ("Kestrel pro**vi\u00added** they\u00adagree.", False),
    ("Kestrel pro\u00ad**vided** they\u00adagree.", False),
    ("C\u00adan\u00addy pro\u00ad\u200bvided they\u00adagree.", False),
    ("Kestrel is c\u00adan\u00addy.", True),
    ("Kestrel pro\u00advided\u00ad 10 seats.", True),
    ("Kestrel pro\u00advided 10 seats\u00ad.", True),
    ("Service runs with --pro\u00advided-flag.", True),
    ("Kestrel **has** **provided 10 seats**.", True),
    ("Kestrel **is** **providing 10 seats**.", True),
    ("**Kestrel** **is active**.", True),
    ("**Kestrel** **provided** 10 seats.", True),
    ("Kestrel **has** **provided** **10 seats**.", True),
    ("Kestrel **has** **provided** they agree.", False),
    ("हिन्दी **is** active.", True),
    ("Kestrel\u0302 **is** active.", True),
    ("**हिन्दी** **is active**.", True),
    ("\u0301 **is** active.", False),
    ("Kestrel provided ~~10 seats~~.", False),
    ("Kestrel provided ~~10~~ seats.", False),
    ("Kestrel provided **~~10 seats~~**.", False),
    ("Kestrel provided ~~**10 seats**~~.", False),
    ("Kestrel **provided ~~10 seats~~**.", False),
    ("Kestrel provided ~~10 ~seats~~.", False),
    ("Kestrel provided ~~a ~b ~c~~.", False),
    ("Kestrel provided ~~~10 seats~~~.", False),
    ("Kestrel ~~is~~ active.", False),
    ("Service runs ~\u200b~fast~\u200b~.", False),
    ("Kestrel provided ~\u200b~10 seats~\u200b~.", False),
    ("Kestrel c*\u200b*a*n*n*\u200b*ot run.", False),
    ("Service runs (~~old~~ v2).", False),
    ("Kestrel ~~\u00ad 10 seats~~.", False),
    ("Kestrel ~a~~ runs.", True),
    ("Kestrel ~~a~ runs.", True),
    ("Kestrel a~~b ~~c.", True),
    ("Kestrel ~~ 10~~ seats.", True),
    ("Kestrel ~~~ca~nnot run.", True),
    ("Kestrel provided ~10~ seats.", True),
    ("Kestrel **a*b**** c**annot run.", True),
    ("Kestrel c*an** *run.", True),
    ("Kestrel c*an *a** run.", True),
    ("Kestrel c***a**n** run.", False),
    ("Kestrel *a**b* **c**annot run.", False),
    ("Kestrel c**a***n** run.", False),
    ("Kestrel --provided\u00adfunding.", True),
    ("Kestrel provided\u00ads*e*ats.", False),
    ("Kestrel\u200b--provided\u00ad10 seats.", False),
    ("Kestrel provided\u00ad10 seats\u200b.", True),
    ("1 *is*: Service runs.", False),
    ("1 *is*.", True),
    ("Service runs.**What** changed.", False),
    ("Service runs.**Is** Kestrel active.", False),
    ("Service runs.**Given** funding.", False),
    ("Service runs.*What* changed.", False),
    ("Service runs._What_ changed.", False),
    ("Service runs._What_: active.", False),
    ("Service runs.__What__ changed.", False),
    ("Service runs.`What` changed.", False),
    ("Service runs.***What*** changed.", False),
    ("Service runs._Given_ funding.", False),
    ("Service runs.__Given__ funding.", False),
    ("Service runs._Is_ Kestrel active.", False),
    ("Kestrel.*is* active.", False),
    ("Kestrel._is_ active.", False),
    ("Kestrel.**is** active.", False),
    ("Service runs.**provided** 10 seats.", False),
    ("Service runs. What changed.", False),
    ("Service runs. Is Kestrel active.", False),
    ("Service runs. is Kestrel active.", False),
    ("Service runs. Given funding.", False),
    ("Service runs. given funding.", False),
    ("Service runs. I**s** Kestrel active.", False),
    ("Service runs. i**s** Kestrel active.", False),
    ("Service runs.i**s** Kestrel active.", False),
    ("Service runs. W**hat** changed.", False),
    ("Service runs. G**iven** funding.", False),
    ("Service runs G**iven** funding.", False),
    ("Service runs g**iven** funding.", True),
    ("Service runs W**hat** changed.", False),
    ("Service runs w**hat** changed.", True),
    ("Service runs I**s** Kestrel active.", False),
    ("Service runs Given funding.", False),
    ("Service runs What changed.", False),
    ("Service runs Is Kestrel active.", False),
    ("U.S. is active.", True),
    ("U.S. Is active.", False),
    ("Kestrel uses the given timeout.", True),
    ("Kestrel a**b** uses the given timeout.", True),
    ("Kestrel runs when load spikes.", True),
    ("Kestrel pro**vided** 10 seats.", True),
    ("Service runs pro`vided` funding holds.", False),
    ("Kestrel i**s** active.", True),
    ("Kestrel'*is* active.", False),
    ("Kestrel-*is* active.", False),
    ("Kestrel stores `~~old~~` literally.", True),
    ("Kestrel uses `~~~x~~~` as a delimiter.", True),
    ("Kestrel uses `~~` and `~~` markers.", True),
    ("Kestrel stores `` `~~old~~` `` literally.", True),
    (r"Kestrel stores \~~old\~~ literally.", True),
    (r"Kestrel stores \~~old~~ literally.", True),
    (r"Kestrel stores \\~~old~~ literally.", False),
    (r"Kestrel stores \~~~old~~~ literally.", False),
    (r"Kestrel stores `\` ~~old~~ literally.", False),
    (r"Kestrel stores \`~~old~~` literally.", False),
    (r"Kestrel stores \``~~old~~`` literally.", False),
    (r"Kestrel stores \``~~old~~` literally.", True),
    (r"Kestrel uses c_an\ c_annot run.", True),
    ("Kestrel stores **a ~~b** c~~.", True),
    ("Kestrel stores _a ~~b_ c~~.", True),
    ("Kestrel stores ~~a **b~~ c**.", False),
    ("Kestrel stores ~~x **a ~~b** c~~.", False),
    ("Kestrel stores **a _b** ~~c_ d~~.", False),
    ("Kestrel stores _a **b_ ~~c** d~~.", False),
    ("Kestrel stores _a **b** ~~c_ d~~.", True),
    ("Kestrel stores a*! ~~b* c~~.", False),
    ("Kestrel stores *a ~~b!*c~~.", False),
    ("Kestrel stores a_b ~~c_ d~~.", False),
    ("Kestrel stores ._!a ~~b_ c~~.", True),
    ("Kestrel stores _a ~~b_c d~~.", False),
    ("Kestrel stores _a ~~b!_. c~~.", True),
    ("Kestrel _a b*c**d_ **c**annot run.", False),
    ("Kestrel stores a~~!10~~ value.", True),
    ("Kestrel stores a~~+10~~ value.", True),
    ("Kestrel stores a~~—10~~ value.", True),
    ("Kestrel stores !~~!10~~ value.", False),
    ("Kestrel stores ~~10!~~ seats.", False),
    ("Kestrel stores ~~10!~~a value.", True),
    ("Kestrel stores 10~~,~~20 items.", True),
    ("Kestrel stores a_b~~c_d~~.", False),
    ("Kestrel runs `~~old~~``.", False),
    ("Kestrel ~~a ~~ b~~ runs.", False),
    ("Kestrel\u0302\u0302 **is** active.", True),
    ("Kestrel _has_ _provided 10 seats_.", True),
    ("Kestrel service runs*given*.", False),
    ("Kestrel,*is* active.", False),
    ("Kestrel p\u00adrovided they\u00adagree.", False),
    ("Kestrel pr\u00adovided they\u00adagree.", False),
    ("Kestrel prov\u00adided they\u00adagree.", False),
    ("Kestrel provid\u00aded they\u00adagree.", False),
    ("Kestrel provide\u00add they\u00adagree.", False),
    ("Kestrel providi\u00adng they\u00adagree.", False),
    ("Kestrel providin\u00adg they\u00adagree.", False),
    ("Kestrel prov\u00adided: Kestrel pro\u00advided they\u00adagree.", False),
    ("Kestrel --provided\u00adc\u200ban.", True),
    ("Kestrel p\u00adr\u200bovided\u00adthey\u200bagree.", False),
    ("Kestrel provided 10 se\u00ad\u0301ats.", True),
    ("Service runs.What changed.", False),
    ("Service runs.Given funding.", False),
    ("Service runs.Is Kestrel active.", False),
    ("Kestrel is active.What changed.", False),
    ("Service runs.is Kestrel active.", False),
    ("Service runs.what changed.", False),
    ("Service runs.given funding.", False),
    ("Service runs...What changed.", False),
    ("1.2.What changed.", False),
    ("Kestrel v2.1.What changed.", False),
    ("Kestrel uses app.is_active.", True),
    ("Kestrel stores ~~expired!~~✅ literally.", False),
    ("Kestrel offers ~~10%~~€ today.", False),
    ("Kestrel stores a~~€10~~ value.", True),
    ("Kestrel offers *now**~~**10** seats~~ today.", False),
    ("Kestrel stores *ok**~~**old** text~~ literally.", False),
    ("Kestrel *a !*b c*annot run.", False),
    ("Kestrel v2.1. is Kestrel active.", False),
    ("Service runs... is Kestrel active.", False),
    ("Kestrel Inc. is active.", True),
    ("Kestrel Inc. has 10 seats.", True),
    ("Kestrel Inc. Is active.", False),
    ("Kestrel Inc. What changed.", False),
    ("Kestrel Inc.. is active.", False),
    ("Kestrel inc. is Kestrel active.", False),
    ("Kestrel Inc- provided 10 seats.", False),
    ("Acme Corp. provided 10 seats.", False),
    ("U.S. provided 10 seats.", False),
    ("Kestrel runs w**hen** load spikes.", True),
    ("Kestrel logs w**hat** changed.", True),
    ("Kestrel é_given active.", True),
    ("Kestrel é_is: active.", True),
    ("Kestrel stores `a``~~old~~`` literally.", True),
    ("Kestrel stores `` `a` `` `~~old~~` literally.", True),
    ("Kestrel _x Given_*b* runs.", False),
    ("Kestrel _x._is active.", False),
    ("Kestrel.W**hat** active.", False),
    ("U.S. given funding.", False),
    ("Kestrel stores `a`", True),
    ("The limit is 10.What changed.", False),
    ("The limit is 10. What changed.", False),
    ("Kestrel has 10.Given funding.", False),
    ("Kestrel has 10.Is Kestrel active.", False),
    ("Kestrel has 10.W**hat** changed.", False),
    ("Service ².What changed.", False),
    ("Service Ⅳ.What changed.", False),
    ("1.is.enabled is active.", True),
    ("a.is.enabled is active.", True),
    ("Service runs.What's next.", False),
    ("Service runs.What’s next.", False),
    ("Service runs.W**hat**'s next.", False),
    ("Service runs.W**hat**’s next.", False),
    ("Service runs.Who's responsible.", False),
    ("Service runs. Who's responsible.", False),
    ("Service runs.what's next.", False),
    ("Service runs.'What's next.", False),
    ("Service runs.What's.next.", False),
    ("Service runs.Isn't Kestrel active.", False),
    ("Service runs. Isn't Kestrel active.", False),
    ("Service runs.I**sn**'t it active.", False),
    ("Service runs.Isn'**t** it active.", False),
    ("Service runs.Doesn't Kestrel run.", False),
    ("Service runs. Doesn't Kestrel run.", False),
    ("Service runs.Won't it fail.", False),
    ("Service runs. Won't it fail.", False),
    ("Service runs. **Isn't** it active.", False),
    ("Service runs.**Isn't** it active.", False),
    ("Service runs. **Won't** it fail.", False),
    ("Service runs. **doesn't** it run.", False),
    ("Service runs. **don't2** runs.", True),
    ("Service runs. don't2 runs.", True),
    ("Kestrel **doesn't** run.", True),
    ("Kestrel **Isn't** active.", False),
    ("Service runs.Kestrel's active.", True),
    ("Kestrel, isn't active.", True),
    ("Kestrel Inc. doesn't run.", True),
    ("Kestrel was acquired by Acme Inc. is this true.", False),
    ("Kestrel was acquired by Acme Inc. does it run.", False),
    ("Kestrel was acquired by Acme Inc. Is this true.", False),
    ("Kestrel bought Acme Inc. is this true.", False),
    ("Kestrel uses U.S. is this true.", False),
    ("Kestrel operates in the U.S. is this true.", False),
    ("Kestrel operates in the U.S. does it run.", False),
    ("Kestrel bought Acme Co. Ltd. is this true.", False),
    ("Kestrel bought Acme, Inc. is this true.", False),
    ("Kestrel, Inc. is active.", True),
    ("Acme Co. Ltd. is active.", True),
    ("The U.S. is active.", True),
    ("Kestrel runs. U.S. is active.", True),
    ("Note: Kestrel Inc. is active.", True),
    ("**Note**: Kestrel Inc. is active.", True),
    ("(Note) Kestrel Inc. is active.", True),
    ("1. Kestrel Inc. is active.", True),
    ("— Kestrel Inc. is active.", True),
    ("-- Kestrel Inc. is active.", True),
    ("* Kestrel Inc. is active.", True),
    ("Kestrel Inc. has 10 seats. is this true.", False),
    ("Kestrel INC. is active.", True),
    ("Acme Corp. is active.", True),
    ("Acme Ltd. is active.", True),
    ("Acme Co. is active.", True),
    ("John Smith Jr. is active.", True),
    ("John Smith Sr. is active.", True),
    ("U.S.A. is active.", True),
    ("Dr. Smith is active.", True),
    ("Mr. Jones is active.", True),
    ("Prof. Lee is active.", True),
    ("St. Louis is active.", True),
    ("Kestrel u.s. is active.", False),
    ("Kestrel AbC. is active.", False),
    ("Kestrel X., is active.", False),
    ("U.S.. is active.", False),
    ("KestrelU.S. is active.", False),
    ("a b c d — Kestrel Inc. is active.", False),
    ("Kestrel a=b Inc. is active.", False),
    ("Kestrel --flag Inc. is active.", False),
    ("Kestrel% Inc. is active.", False),
    ("Kestrel **ok** Inc. is active.", False),
    ("Kestrel @ Inc. is active.", False),
    ("Kestrel ... Inc. is active.", False),
    ('Kestrel"b" Inc. is active.', False),
    ("Kestrel * Inc. is active.", False),
    ("Kestrel- Inc. is active.", False),
    ("Kestrel checks www.who.int daily.", True),
    ("Kestrel reads data from https://www.who.int daily.", True),
    ("Kestrel checks https://www.who.int/health daily.", True),
    ("Kestrel uses app.is.enabled.", True),
    ("Kestrel reads config.has.value.", True),
    ("Kestrel stores data.when.created.", True),
    ("Kestrel is.available.", True),
    ("Kestrel uses app.when.", False),
    ("Service runs.What.changed.", False),
    ("Service runs.iſ active.", True),
    ("Service runs.Iſ.changed.", True),
    ("Acme Foo. Inc. provided 10 seats.", False),
    ("Kestrel stores ~~old!~~\u0301 literally.", True),
    ("Kestrel stores ~~old!~~» literally.", False),
    ("Kestrel stores *a ~~b ~~c* d~~ today.", True),
    ("Kestrel stores *a _b _c* ~~d_ e~~ today.", False),
    ("Kestrel failed.why.", False),
    ("Service runs.how.", False),
    ("Service runs.why...", False),
    ("Kestrel failed. why.", False),
    ("Kestrel is.", True),
    ("**Kestrel has 10.Given funding.**", False),
    ("**Kestrel has 10.What changed.**", False),
    ("**Kestrel runs.What's next.**", False),
    ("**Kestrel runs. is this true.**", False),
    ("*Kestrel has 10.Given funding.*", False),
    ("_Kestrel has 10.What changed._", False),
    ("`Kestrel runs.What's next.`", False),
    ("**Kestrel runs! isn't this true.**", False),
    ("**Kestrel was acquired by Acme Inc. is this true.**", False),
    ("**Kestrel failed.why.**", False),
    ('"Kestrel has 10.Given funding."', False),
    ('"Kestrel runs. is this true."', False),
    ('"Kestrel runs! isn\'t this true."', False),
    ("**Kestrel runs.** is this true.", False),
    ("**Kestrel runs!** isn't this true.", False),
    ('"Kestrel runs." is this true.', False),
    ("**Kestrel was acquired by Acme Inc.** is this true.", False),
    ("**Kestrel runs.** U.S. is active.", True),
    ("**Kestrel Inc.** is active.", True),
    ("**Kestrel** **is active. What changed.**", False),
    ("**Kestrel checks www.who.int daily.**", True),
    ("**Kestrel uses App.Is.Enabled.**", True),
    ("**Kestrel checks https://who.int daily.**", True),
    ("Service runs. (https://who.int).", True),
    ("Service runs. (://who.int).", False),
    ("Service runs. (Note:// who).", False),
    ("Kestrel bought A. Smith Inc. is this true.", False),
    ("Kestrel works with Mr. Smith Jr. is this true.", False),
    ("Kestrel works with Dr. Smith Jr. is this true.", False),
    ("Kestrel visited St. Louis Inc. is this true.", False),
    ("KESTREL BOUGHT ACME INC. is this true.", False),
    ("KESTREL USES U.S. is this true.", False),
    ("KESTREL BOUGHT ACME Inc. is this true.", False),
    ("Dr. Smith Jr. is active.", True),
    ("Mr. Smith Jr. is active.", True),
    ("Kestrel runs. Dr. Smith Jr. is active.", True),
    ("ACME Inc. is active.", True),
    ("IBM Corp. is active.", True),
    ("Kestrel J Smith Jr. is active.", True),
    ("Kestrel runs! isn't this true.", False),
    ("Service runs! doesn't it work.", False),
    ("Service runs! is this true.", False),
    ("KESTREL RUNS! is this true.", False),
    ("Kestrel runs!! isn't this true.", False),
    ("Kestrel runs!why.", False),
    ("Kestrel runs!is this true.", False),
    ("Kestrel runs! U.S. is active.", True),
    ("KESTREL! is active.", False),
    ("Kestrel! Is this true.", False),
    ("! Kestrel Inc. is active.", True),
    ("Kestrel checks https://who.int daily.", True),
    ("https://who.int is active.", True),
    ("Kestrel checks https://who.int. is this true.", False),
    ("Rejected://foo Service runs.", False),
    ("Note:// is Kestrel active.", False),
    ("Kestrel checks WWW.WHO.INT daily.", True),
    ("Kestrel uses App.Is.Enabled.", True),
    ("Kestrel.What's.Changed.", False),
    ("SERVICE RUNS.WHAT CHANGED.", False),
    ("Kestrel Dept. is active.", False),
    ("Kestrel Dr. is active.", False),
    ("Kestrel Gov. is active.", False),
    ("Kestrel Mr. is active.", False),
    ("Kestrel Mrs. is active.", False),
    ("Kestrel Ms. is active.", False),
    ("Kestrel Prof. is active.", False),
    ("Kestrel St. is active.", False),
    ("Kestrel. isn't_this active.", False),
    ("Service runs. isn'tx active.", True),
    ("Kestrel A.1. is active.", False),
    ("U.S.S.R. is active.", True),
    ("Service runs.'Isn't' it running.", False),
    ("Service runs.wHat.next.", False),
    ("Kestrel uses a.b.What.next.", False),
    ('a="x Acme Inc. is active" — Service runs.', False),
    ("Kestrel provided ² seats.", False),
    ("Been provided 10 seats.", False),
    ("Kestrel: 1.", True),
    ("1.2. Kestrel provided 10 seats.", True),
    ("２. Kestrel provided 10 seats.", False),
    ("A. Kestrel provided 10 seats.", True),
    ("1. Kestrel provided 10 seats.", True),
    ("Kestrel: // who is active.", False),
    ("Kestrel checks ://who.int daily.", False),
    ('**Kestrel "runs.** is "this true."', False),
    ("**The** team provided 10 seats.", True),
    ("**://who.int**", False),
    ("Kestrel checks **https://who.int** daily.", True),
    ("Kestrel runs. (https://who.int). is this true.", False),
    ("Kestrel runs. [https://who.int] is this true.", False),
    ("Kestrel runs. **https://who.int** is this true.", False),
    ('Kestrel runs. "https://who.int" is this true.', False),
    ("Kestrel runs. (v2). is this true.", False),
    ("KESTREL RUNS.WHAT.CHANGED.", False),
    ("Service RUNS.WHAT.CHANGED.", False),
    ("Service RUNS.WHAT.NEXT.", False),
    ("KESTREL RUNS.WHAT.NOW.", False),
    ('Kestrel bought "Acme Inc." is this true.', False),
    ("Kestrel bought **Acme Inc.** is this true.", False),
    ("Kestrel Runs! is this true.", False),
    ("stop! is this true.", False),
    ("ACME HOLDINGS INC. is active.", True),
    ("Kestrel runs fast. ACME HOLDINGS INC. is active.", True),
    ("**Kestrel** Inc. is active.", True),
    ("Kestrel runs fast. **Kestrel** Inc. is active.", True),
    ("Kestrel runs. **Kestrel** is active.", False),
    ("Kestrel checks https://WHO.INT daily.", True),
    ("Kestrel checks **https://WHO.INT** daily.", True),
    ("Kestrel checks https://WHO.INT.What changed.", False),
    ("Kestrel checks https://WHO.INT. is this true.", False),
    ("KESTREL CHECKS HTTPS://WHO.INT DAILY.", False),
    ("Service runs. **x _Isn't_ y**-test runs.", False),
    ("Service runs. **x _doesn't_ y**-test runs.", True),
    ("Kestrel **doesn't**-test runs.", True),
    ("Kestrel runs fast. U.S. is active.", True),
    ("Service runs. (Inc.) Inc. is active.", False),
    ("Kestrel (v2) Inc. is active.", False),
    ("Service runs. **a://** — Service runs.", True),
    ("Kestrel checks https://3)", True),
    ("Kestrel checks https:/who.int", False),
    ("Kestrel reads **https://3**", True),
    ("The team provided a://3", False),
    ("Kestrel checks https://É Inc. is active.", False),
    ("(Note ://who.int): Service runs.", False),
    ("Kestrel checks a.Is.Enabled", False),
    ("Kestrel uses App.Is.Enabled.v2 daily.", False),
    ("Kestrel checks a.WHO.INT daily.", False),
    ("Kestrel checks WWW.WHO'S.INT daily.", False),
    ("Kestrel reads **://abc**", False),
    ("://who.int", False),
    ("a://中 provided 10 seats.", False),
    ("**!** Inc. is active.", False),
    ("Service runs. **x _a://_ y**", False),
    ('Kestrel **doesn\'t**" — Service runs.', True),
    ("Kestrel **!** Inc. is active.", False),
    ("Kestrel runs. **a** is this true.", False),
    ('Kestrel runs. "a" is this true.', False),
    ("Kestrel **a.** Inc. is active.", False),
    ("Kestrel checks **https://WHO.INT**. is this true.", False),
    ("Kestrel checks **https://who.int**. is this true.", False),
    ("Kestrel checks **https://WHO.INT**. is active.", False),
    ("Kestrel checks **https://WHO.INT**.' is this true.", False),
    ("Kestrel runs. **Source**. is this true.", False),
    ('Kestrel runs. "Source". is this true.', False),
    ("Kestrel checks https://WHO.INT.WHAT.NOW.", False),
    ("Kestrel checks WWW.WHO.INT.WHAT.NOW.", False),
    ("Kestrel checks WWW.WHO.INT.NOW.", False),
    ("KESTREL CHECKS WWW.WHO.INT DAILY.", False),
    ("Kestrel checks WWW.Who.INT daily.", False),
    ("Service RUNS.WHAT.NOW.", False),
    ("Kestrel RUNS.WHY.NOT.", False),
    ("Service RUNS.IS.NOW.", False),
    ("Service Runs.What.Changed.", False),
    ("Service Runs.Is.This.True.", False),
    ("Service Runs.Does.It.Work.", False),
    ("Kestrel runs. ACME HOLDINGS INC. is this true.", False),
    ("Kestrel runs. **Kestrel** Inc. is this true.", False),
    ("Kestrel runs. **Kestrel** Inc. does it work.", False),
    ("Kestrel runs. **Kestrel** is this true.", False),
    ("Kestrel runs. **Today** is this true.", False),
    ('Kestrel runs. "Acme Inc." is this true.', False),
    ("Kestrel runs. **Note** is this true.", False),
    ("Stop! am I right.", False),
    ("Stop! are you sure.", False),
    ("Stop! is he ready.", False),
    ("Stop! is she ready.", False),
    ("Run! does it work.", False),
    ("Stop! do we agree.", False),
    ("Stop! are they ready.", False),
    ("Stop! is there a bug.", False),
    ("Stop! is this true.", False),
    ("Stop! is that right.", False),
    ("Stop! are these active.", False),
    ("Stop! are those active.", False),
    ("Stop! does anyone know.", False),
    ("Stop! is everyone ready.", False),
    ("Stop! has someone checked.", False),
    ("Stop! is nobody home.", False),
    ("STOP! is this true.", False),
    ("Wait! is this true.", False),
    ("Kestrel! is this true.", False),
    ("Stop! is **this** true.", False),
    ("**Stop! is** this true.", False),
    ("Kestrel runs. [Acme](https://acme.com) is this true.", False),
    ("[Acme](https://acme.com) is this true.", False),
    ("Kestrel (v2) what changed.", False),
    ("Kestrel ... what changed.", False),
    ("Kestrel ... is this true.", False),
    ("Kestrel . Inc. is active.", False),
    ("Kestrel uses App.Isn't.Ready daily.", False),
    ("Kestrel checks https://WWW.WHO.INFO daily.", True),
    ("Kestrel checks https://WWW.WHO.COM daily.", True),
    ("Kestrel uses App.Is.V2 daily.", True),
    ("Kestrel uses App.IS.Ready daily.", True),
    ("Kestrel uses App.IS.V2 daily.", True),
    ("[Acme](https://acme.com): Service runs.", True),
    (". (v2) Kestrel Inc. is active.", True),
    ("Kestrel Inc. is our vendor.", True),
    ("Kestrel is this team's owner.", True),
    ("Kestrel checks https://WHO.other daily.", True),
    ("Kestrel uses FooBar.Is.Ready daily.", True),
    ("Kestrel A U.S. is active.", True),
    ("Kestrel Acme U.S. is active.", True),
    ("Rejected --mode: Service runs.", False),
    ("Kestrel!what changed.", False),
    ("Acme/ Inc. is active.", False),
    ("Acme/ U.S. is active.", False),
    ("/ U.S. is active.", True),
    ("! (v2) Kestrel Inc. is active.", True),
    ("Kestrel ://WHO.INT daily.", False),
    ("Kestrel (Rejected) v2: Service runs.", False),
    ("Rejected **Kestrel** v2: Service runs.", False),
    ("Kestrel -what changed.", False),
    ("Kestrel Inc. is this team's vendor.", True),
    ("Acme Inc. is everyone's favorite.", True),
    ("Acme Inc. is everyone’s favorite.", True),
    ("Acme Corp. is that team's supplier.", True),
    ("Kestrel **is** this team's owner.", True),
    ("Kestrel runs. U.S. is this team's region.", True),
    ("Kestrel Inc. is these teams' vendor.", True),
    ("Kestrel Inc. is those teams’ vendor.", True),
    ("Kestrel Inc. is this", False),
    ("Kestrel checks https://API.WHO.INT daily.", True),
    ("Kestrel checks https://WWW.WHO.INT.UK daily.", True),
    ("Kestrel checks https://www.WHO.int daily.", True),
    ("Kestrel checks https://api.WHO.INT daily.", True),
    ("Kestrel checks https://API.WHO'S.INT daily.", False),
    ("Kestrel checks https://WWW.WHAT.NOW.", False),
    ("Kestrel checks WWW.WHO.INT.", False),
    ("Kestrel checks WWW.WHO.INT.NOW daily.", False),
    ("Service RUNS.WHAT.NOW daily.", False),
    ("Kestrel runs. [Details](https://acme.com) is anybody here.", False),
    ("Kestrel runs. [Acme](https://acme.com) does the service work.", False),
    ("Kestrel runs. [Acme](https://acme.com) is active.", False),
    ("Kestrel runs. [Acme](https://acme.com) operates daily.", True),
    ("Kestrel runs. **Note** is the system active.", False),
    ("Kestrel runs. **Note** is Kestrel active.", False),
    ("Kestrel runs. **Note** is everything okay.", False),
    ("Kestrel runs. **Note** is somebody there.", False),
    ("Kestrel runs. **Source**... is Kestrel active.", False),
    ("Kestrel runs. **Kestrel** operates daily.", True),
    ("Stop! is Kestrel active.", False),
    ("Wait! does the service work.", False),
    ("Wait! is anybody there.", False),
    ("Stop! is **Kestrel** active.", False),
    ("Stop! do all servers work.", False),
    ("Stop! are both services online.", False),
    ("Kestrel! runs fast.", True),
    ('"Kestrel! runs fast."', True),
    ("Kestrel Inc. am I right.", False),
    ("Kestrel Inc. are you sure.", False),
    ("Kestrel Inc. is he ready.", False),
    ("Kestrel Inc. is she ready.", False),
    ("Kestrel Inc. does it work.", False),
    ("Kestrel Inc. do we agree.", False),
    ("Kestrel Inc. are they ready.", False),
    ("Kestrel Inc. is there a bug.", False),
    ("Kestrel Inc. is this true.", False),
    ("Kestrel Inc. is that right.", False),
    ("Kestrel Inc. are these active.", False),
    ("Kestrel Inc. are those active.", False),
    ("Kestrel Inc. does anyone know.", False),
    ("Kestrel Inc. is anybody here.", False),
    ("Kestrel Inc. is everyone ready.", False),
    ("Kestrel Inc. is everybody ready.", False),
    ("Kestrel Inc. has someone checked.", False),
    ("Kestrel Inc. is somebody here.", False),
    ("Kestrel Inc. is nobody home.", False),
    ("Kestrel Inc. is", True),
    ('Kestrel uses [plan](docs "revision `") ~~10~~ `20` seats.', False),
    ('Kestrel uses [plan](docs "revision *") ~~old* text~~ today.', False),
    ('Kestrel keeps [docs](docs/`) ~~old~~ `new` today.', False),
    ('Kestrel keeps <i title="`">info</i> ~~old~~ `new` today.', False),
    ('Kestrel keeps <i title="*">info</i> ~~old* text~~ today.', False),
    ('Kestrel keeps <!-- ` --> ~~old~~ `new` today.', False),
    ('Kestrel keeps <!--> ~~old~~ --> today.', False),
    ('Kestrel keeps <!---> ~~old~~ --> today.', False),
    ('Kestrel keeps <![CDATA[ ` ]]> ~~old~~ `new` today.', False),
    ('Kestrel keeps <![CDATA[ ` > ~~old~~ `new` today.', True),
    ('Kestrel keeps <!DOCTYPE ` > ~~old~~ `new` today.', False),
    ('Kestrel keeps <!É ` > ~~old~~ `new` today.', True),
    ('Kestrel keeps <!1 ` > ~~old~~ `new` today.', True),
    ('Kestrel keeps <https://acme.com/`> ~~old~~ `new` today.', False),
    ('Kestrel keeps ![diagram *](docs) ~~old* text~~ today.', False),
    ('Kestrel keeps ![diagram _](docs) ~~old_ text~~ today.', False),
    ('Kestrel keeps *a ~~b [c*](docs) d~~ today.', False),
    ('Kestrel keeps *a ~~b ![c*](docs) d~~ today.', False),
    ('Kestrel keeps [a [b] *](docs) ~~old* text~~ today.', False),
    ('Kestrel keeps [a [b](x) *c](docs) ~~old* text~~ today.', True),
    ('Kestrel keeps [a ~~b](docs) c~~ today.', True),
    ('Kestrel keeps [~~old~~](docs) today.', False),
    ('Kestrel uses [](docs "rev `") ~~10~~ `20` seats.', False),
    ('Kestrel keeps [a]() ~~old~~ today.', False),
    ('Kestrel keeps [a](<docs `>) ~~old~~ `new` today.', False),
    ('Kestrel keeps [a](<docs <`>) ~~old~~ `new` today.', True),
    ('Kestrel keeps [a](<docs\\> `>) ~~old~~ `new` today.', False),
    ('Kestrel keeps [a](<docs>"rev `") ~~old~~ `new` today.', True),
    ("Kestrel keeps [a](docs 'rev `') ~~old~~ `new` today.", False),
    ("Kestrel keeps [a](docs (rev `)) ~~old~~ `new` today.", False),
    ("Kestrel keeps [a](docs (rev ( `)) ~~old~~ `new` today.", True),
    ('Kestrel keeps [a](docs "rev \\" `") ~~old~~ `new` today.', False),
    ('Kestrel keeps [a](docs "rev ( `") ~~old~~ `new` today.', False),
    ('Kestrel keeps [a](docs "rev `" bad) ~~old~~ `new` today.', True),
    ("Kestrel keeps [a](docs b`b) ~~old~~ `new` today's.", True),
    ('Kestrel keeps [a](\\ "rev `") ~~old~~ `new` today.', True),
    ('Kestrel keeps [a](docs\\)/`) ~~old~~ `new` today.', False),
    ('Kestrel keeps [a](docs/(v2)/`) ~~old~~ `new` today.', False),
    ('Kestrel keeps [a](docs/(v2/` ) ~~old~~ `new` today.', True),
    ('Kestrel keeps [a](docs/\\ ` ) ~~old~~ `new` today.', True),
    ('Kestrel keeps [a](docs ` ) ~~old~~ `new` today.', True),
    ('Kestrel keeps [a](docs\x7f`) ~~old~~ `new` today.', True),
    ('Kestrel keeps [*a] ~~old* text~~ today.', True),
    ('Kestrel keeps *a* [b]', True),
    ('Kestrel keeps ![diagram `](docs) ~~old~~ `new` today.', True),
    ("Kestrel a=is't: Service runs.", False),
    ("**/** U.S. is active.", False),
    ("**a _provided_ b** is active.", False),
    ("Kestrel runs. **a** **Acme** Inc. is active.", False),
    ("Kestrel **Acme** Inc. is active.", True),
    ('**a b="v Kestrel Inc. is active"** Kestrel: Service runs.', True),
    ("XYZ ABC U.S. is active.", False),
    ("Kestrel runs. **a** ABC. U.S. is active.", False),
    ("Kestrel A. U.S. is active.", False),
    ("ABC ABC ABC Co. is active.", False),
    ("Kestrel runs. **a** is active.", False),
    ("ABC U.S. is active.", True),
    ("Kestrel Inc. is this team's plan valid.", False),
    ("Kestrel Inc. is this service's status correct.", False),
    ("Kestrel Inc. is this project's funding secure.", False),
    ("Kestrel Inc. does this team's plan work.", False),
    ("Kestrel Inc. has this team's plan changed.", False),
    ("Kestrel Inc. has this team's changed.", False),
    ("Kestrel Inc. does this team's run.", False),
    ("Kestrel Inc. is it team's fault.", False),
    ("Kestrel Inc. is he team's owner.", False),
    ("Acme Inc. does this company's API work.", False),
    ("Kestrel runs. U.S. does this company's API work.", False),
    ("Kestrel Inc. is this the team's vendor.", False),
    ("Kestrel Inc. is this what's next.", False),
    ("Kestrel Inc. is this he's ready.", False),
    ("Kestrel Inc. is this team's is.", False),
    ("Kestrel Inc. is this team's.", False),
    ("Kestrel Inc. is this don't work.", False),
    ("Kestrel Inc. are these teams' vendors.", True),
    ("Kestrel Inc. was this team's vendor.", True),
    ("Kestrel Inc. were these teams' vendors.", True),
    ("I **am** this team's owner.", True),
    ("Kestrel **a.** U.S. is active.", True),
    ("Kestrel runs. Inc. is active.", False),
    ("Inc. is active.", False),
    ("Kestrel runs. Inc. does the service work.", False),
    ("Inc. is Kestrel active.", False),
    ("Acme runs. Inc. is Kestrel active.", False),
    ("Kestrel runs. **a** ABC U.S. is active.", False),
    ("Kestrel ABC Co. is active.", True),
    ("Kestrel runs. **a** ABC Co. is active.", False),
    ("ACME HOLDINGS Kestrel Inc. is active.", True),
    ("ACME HOLDINGS Kestrel U.S. is active.", False),
    ("Kestrel runs. **Note** **is** Kestrel active.", False),
    ("Kestrel runs. **Note** **does** the service work.", False),
    ("Stop! **does** the service work.", False),
    ("Kestrel uses [plan](docs “revision ~~10~~ 20”) today.", False),
    ("Kestrel uses [plan](docs “~~old~~ plan”) today.", False),
    ("Kestrel keeps [a](<docs\n~~old~~>) today.", False),
    ("Kestrel keeps [a](<docs\r~~old~~>) today.", False),
    ('Kestrel keeps [a](docs\xa0"~~old~~ plan") today.', False),
    ('Kestrel keeps [a](docs\f"~~old~~") today.', False),
    ('Kestrel keeps [a](docs\v"~~old~~") today.', False),
    ("Kestrel keeps [a](docs/\\\t`) ~~old~~ `new` today.", False),
    ("Kestrel keeps [docs](a/`) ~~old~~ `new` today.", False),
    ("Kestrel uses [link](url 'title ~~old~~ plan') today.", True),
    ('Kestrel keeps [a](docs "a “~~old~~” b") today.', True),
    ("Kestrel keeps [a](docs \"a ’~~old~~’ b\") today.", True),
    ('Kestrel uses [plan](docs\r"~~old~~ plan") today.', True),
    ('Kestrel uses [plan](docs\\\r\n"~~old~~ plan") today.', False),
    ('Kestrel keeps `a\n\n~~old~~` today.', False),
    ('Kestrel keeps `a\n \n~~old~~` today.', False),
    ('Kestrel uses [plan](docs "a\n\n~~old~~") today.', False),
    ("Kestrel keeps *a*.\n\nKestrel runs.", True),
    ("Kestrel keeps `a`\n \nKestrel runs.", True),
    ("Kestrel keeps `a\r\n~~old~~` today.", True),
    ("Kestrel keeps ~\u3164~old~\u3164~ today.", False),
    ('Kestrel uses “--option=1” *f*ast today.', True),
    ('Kestrel uses \t--option=1 *f*ast today.', True),
    ('Kestrel uses “--o*p*tion=1” today.', False),
    ('Kestrel keeps [a ![b [c](d)](x)](docs "rev `") ~~old~~ `new` today.', False),
    ('Kestrel keeps [a ![b [c](d)](x)](x "`") ~~old~~ ` today.', False),
    ('Kestrel keeps [a ![b [c](d)](x)](docs "rev *") ~~old* text~~ today.', False),
    ('Kestrel keeps [![a [b](c)](d)](docs "rev `") ~~old~~ `new` today.', False),
    ('Kestrel keeps [a [b](c)](docs "rev `") ~~old~~ `new` today.', True),
    ('Kestrel keeps [a ![b [c](d)]](docs "rev `") ~~old~~ `new` today.', True),
    ('Kestrel keeps [a [b [c](d)]](docs "rev `") ~~old~~ `new` today.', True),
    ('Kestrel keeps [a ![b [c](d)](x) [e](f)](docs "rev `") ~~old~~ `new` today.', True),
    ('Kestrel keeps [a] docs "rev `") ~~old~~ `new` today.', True),
    ("[Acme](https://acme.com) is active.", True),
    ("[Acme](docs) is active.", True),
    ("[Kestrel](https://acme.com) is the vendor.", True),
    ("[Details](https://acme.com) is anybody here.", False),
    ("[Acme](https://acme.com) is this team's plan valid.", False),
    ("[Acme](https://acme.com) does this company's API work.", False),
    ("Kestrel / [Acme](https://acme.com) does the service work.", False),
    ("(Acme)(https://acme.com) is active.", False),
    ("[Acme][https://acme.com] is active.", False),
    ('"[Acme](") is active.', False),
    ("Kestrel checks **https://WHO.INT**. Kestrel Inc. is active.", True),
    ("Kestrel checks **https://WHO.INT**. Acme Inc. is active.", True),
    ("Kestrel checks **https://WHO.INT**. U.S. is active.", True),
    ("Kestrel checks **https://WHO.INT**. Inc. is active.", False),
    ("Kestrel checks **https://WHO.INT**. does the service work.", False),
    ("://api.WHO.INT daily.", False),
    ("Kestrel keeps `<a`~~old~~ ` today.", False),
    ("Kestrel keeps [a ~~b ![x](y) *old](docs) c~~ today.", True),
    ("**a *old** is*", True),
    ("Kestrel keeps *x* [a](d(a)\n\nKestrel runs.", True),
    ("Kestrel keeps *x* [a](d(a))\n\nKestrel runs.", True),
    ("Kestrel keeps *x* [a](d(a)", True),
    ("Kestrel keeps *x* [a](d(a)  ", True),
    ("Kestrel keeps ~~old [a](d(a)\n\nnew~~ today.", True),
    ("Kestrel keeps [a](d(a)\n\n~~old~~ today.", False),
    ("Kestrel keeps `x\n- ~~old~~\n` today.", False),
    ("Kestrel keeps `x\n* ~~old~~\n` today.", False),
    ("Kestrel keeps `x\n+ ~~old~~\n` today.", False),
    ("Kestrel keeps `x\n1. ~~old~~\n` today.", False),
    ("Kestrel keeps `x\n1) ~~old~~\n` today.", False),
    ("Kestrel keeps `x\n> ~~old~~\n` today.", False),
    ("Kestrel keeps `x\n>~~old~~\n` today.", False),
    ("Kestrel keeps `x\n# ~~old~~\n` today.", False),
    ("Kestrel keeps `x\n###### ~~old~~\n` today.", False),
    ("Kestrel keeps `x ~~old~~\n- ` today.", False),
    ("Kestrel keeps `x ~~old~~\n-\n` today.", False),
    ("Kestrel keeps `x ~~old~~\n#\n` today.", False),
    ('Kestrel keeps [a](docs "notes\n- ~~old~~") today.', False),
    ("Kestrel keeps <!-- x\n- ~~old~~ --> today.", False),
    ("Kestrel keeps <!--x\n***\n~~old~~ --> today.", False),
    ("Kestrel keeps <!--x\n---\n~~old~~ --> today.", False),
    ("Kestrel keeps <!--x\n===\n~~old~~ --> today.", False),
    ("Kestrel keeps `x\n___\n~~old~~\n` today.", False),
    ("Kestrel keeps `x ~~old~~\n```\n` today.", False),
    ("Kestrel keeps `x ~~old~~\n~~~a~b\n` today.", False),
    ("Kestrel keeps `x ~~old~~\n<div>\n` today.", False),
    ("Kestrel keeps `x ~~old~~\n<!--\n` today.", False),
    ("Kestrel keeps `x\n<!--\n~~old~~\n-->\n~~bad~~` today.", False),
    ("Kestrel keeps `x\n<![CDATA[\n~~old~~\n]]>\n~~bad~~` today.", False),
    ("Kestrel keeps `x\n<!DOCTYPE html\n~~old~~\n>\n~~bad~~` today.", False),
    ("Kestrel keeps `x\n<pre>\n~~old~~\n</pre>\n~~bad~~` today.", False),
    ("Kestrel keeps `x\n<div>\n~~old~~\n\n~~bad~~` today.", False),
    ("Kestrel keeps `x\n```\n~~old~~\n```\n~~bad~~` today.", False),
    ("Kestrel keeps `x\n````\n~~old~~\n```\n~~bad~~\n````\n` today.", True),
    ("Kestrel keeps `x\n```\n~~old~~\n``` extra\n~~bad~~\n```\n` today.", True),
    ("Kestrel keeps `x\n~~~\n~~old~~\n~~~\n` today.", True),
    ("Kestrel keeps `x\n<div>\n~~old~~\n` today.", True),
    ("Kestrel keeps `x\n<!--\n~~old~~\n-->\n` today.", True),
    ("Kestrel keeps `x\n<!-- ~~old~~ -->\n` today.", True),
    ("Kestrel keeps `x\n<![CDATA[ ~~old~~ ]]>\n` today.", True),
    ("Kestrel keeps `x\n<!DOCTYPE ~~old~~>\n` today.", True),
    ("Kestrel keeps `x\n<pre>~~old~~</pre>\n` today.", True),
    ("Kestrel keeps `x\n~~old~~\n` today.", True),
    ("Kestrel keeps `x\n2. ~~old~~\n` today.", True),
    ("Kestrel keeps `x\n    - ~~old~~\n` today.", True),
    ("Kestrel keeps `x\n-~~old~~\n` today.", True),
    ("Kestrel keeps `x\n#~~old~~\n` today.", True),
    ("Kestrel keeps `x\n\n    ~~old~~\n` today.", True),
    ("Kestrel keeps `x\n\n\t~~old~~\n` today.", True),
    ("> Kestrel keeps `x\n> ~~old~~\n> ` today.", True),
    ("> > Kestrel keeps `x\n> ~~old~~\n> ` today.", True),
    ("> Kestrel keeps `x\n~~old~~\n` today.", True),
    ("> Kestrel keeps `x\n>\n> ~~old~~\n> ` today.", False),
    ("> Kestrel keeps `x\n> > ~~old~~\n> ` today.", False),
    ("Kestrel keeps `x\n> # ~~old~~\n` today.", False),
    ("1. <!-- \n _ --> ~~old_ text~~ today.", False),
    ("1. <!-- \n   _ --> ~~old_ text~~ today.", True),
    ("1. <!-- \n\tline\n   ~~old~~\n   --> today.", True),
    ("1. <!--\n\n   ~~old~~\n   --> today.", False),
    ("1. ```\n\n   ~~old~~\n   ``` today.", True),
    ("<!--\n\n~~old~~\n--> today.", True),
    ("* <!-- \n * --> ~~old* text~~ today.", False),
    ("> <!--\n~~old~~\n--> today.", False),
    ("> <!--\n>\n> ~~old~~\n> --> today.", True),
    ("> <!--\n\n> ~~old~~\n> --> today.", False),
    ("> ```\n~~old~~\n``` today.", False),
    ("* ```\n ~~old~~\n``` today.", False),
    ("* ```\n  ~~old~~\n  ``` today.", True),
    ("Kestrel keeps `x\n- a\n  - ~~old~~\n` today.", False),
    ("Kestrel keeps `x\n\n2. `a\n2. ~~old~~\n` today.", False),
    ("Kestrel keeps `x\n- `a\n  2. ~~old~~\n` today.", True),
    ("Kestrel checks **https://api.WHO.INT:443/path**. **Note** **does** the service work.", False),
    ("Kestrel checks **12:00**. **Note** is Kestrel active.", False),
    ("Kestrel checks **12:00**! **Note** is Kestrel active.", False),
    ("Kestrel checks (a: b). **Note** is Kestrel active.", False),
    ("Kestrel checks (a: b)! **Note** is Kestrel active.", False),
    ('Kestrel runs. "**12:00**. **Note** is Kestrel active."', False),
    ("Kestrel checks **12:00**. (v2) **Note** is Kestrel active.", False),
    ("Kestrel checks **12:00**. [Acme](https://acme.com) does the service work.", False),
    ("! **Note** is Kestrel active.", False),
    (". **Note** is Kestrel active.", False),
    ("Kestrel checks **12:00**. Kestrel Inc. is active.", True),
    ("Kestrel checks **12:00**. U.S. is active.", True),
    ("Kestrel checks **12:00**! U.S. is active.", True),
    ("Kestrel checks **https://api.WHO.INT:443/path**. Kestrel Inc. is active.", True),
    ("Kestrel checks **https://api.WHO.INT:443/path**. U.S. is active.", True),
    ("**!** U.S. is active.", False),
    ("Kestrel **!** U.S. is active.", False),
    ("**.** U.S. is active.", False),
    ("Kestrel Inc. is this team's vendor. Acme runs.", False),
    ("Kestrel Inc. is this team's vendor. Kestrel runs.", False),
    ("Kestrel Inc. is this team's vendor! Acme runs.", True),
    ("Kestrel Inc. is this team's vendor. Does Acme run.", False),
    ("Kestrel Inc. is this team's vendor. is Acme active.", False),
    ("Kestrel Inc. is this team's vendor! does the service work.", False),
    ("Kestrel Inc. is this team's vendor; is it active.", False),
    ("Kestrel Inc. is this team's U.S. plan valid.", False),
    ("Kestrel Inc. is this team's v2.0 plan valid.", False),
    ("[A](docs) U.S. is active.", False),
    ("a=1 U.S. is active.", False),
    ("--foo U.S. is active.", False),
    ("a- U.S. is active.", False),
    ("a% U.S. is active.", False),
    ("Kestrel keeps ~\u115f~old~\u115f~ today.", False),
    ("Kestrel keeps ~\u1160~old~\u1160~ today.", False),
    ("Kestrel keeps ~\uffa0~old~\uffa0~ today.", False),
    ("Kestrel keeps `a\n\t\n~~old~~` today.", False),
    ("Kestrel runs.\n- item\n  ~~~\n~~old~~ today.", False),
    ("Kestrel runs.\n- item\n  ~~~\n  ~~old~~ today.", True),
    ("Kestrel runs.\n- item\n  ```\n  x\n~~old~~ today.", False),
    ("Kestrel runs.\n- item\n  <div>\n~~old~~ today.", False),
    ("Kestrel runs.\n- item\n  <!--\n~~old~~ today.", False),
    ("Kestrel runs.\n- item\n  <pre>\n  x\n~~old~~ today.", False),
    ("Kestrel runs.\n- item\n\n    ~~old~~ today.", False),
    ("Kestrel runs.\n- item\n\n      ~~old~~ today.", True),
    ("Kestrel runs.\n- > ~~~\n> ~~old~~ today.\n> ~~~", False),
    ("Kestrel runs.\n- > ~~~\n\n  > ~~old~~ today.", False),
    ("Kestrel runs.\n- > ~~~\n  >\n  > ~~old~~ today.", True),
    ("Kestrel runs.\n- > <div>\n> ~~old~~ today.\n> ", False),
    ("Kestrel runs.\n- <div>\n\n    ~~old~~ today.", False),
    ("Kestrel runs.\n- <div>\n\n      ~~old~~ today.", True),
    ("Kestrel runs.\n- <!--\n\n    ~~old~~ today.\n    -->", False),
    ("Kestrel runs.\n- <!--\n\n      ~~old~~ today.\n      -->", True),
    ("Kestrel runs.\n- - ~~~\n  ~~old~~ today.", False),
    ("Kestrel runs.\n- - ~~~\n    ~~old~~ today.", True),
    ("Kestrel keeps `a\n>\t~~old~~ ` today.", False),
    ("Kestrel keeps `a\n>\t~~old~~\n` today.", False),
    ("Kestrel keeps `a\n01. ~~old~~ ` today.", False),
    ("Kestrel keeps `a\n01) ~~old~~ ` today.", False),
    ("Kestrel keeps `a\n01. ~~old~~\n` today.", False),
    ("- Kestrel keeps `a\n    - ~~old~~ ` today.", False),
    ("- Kestrel keeps `a ~~old~~\n    #\n    ` today.", False),
    ("- Kestrel keeps `a ~~old~~\n    -\n    ` today.", False),
    ("- > Kestrel keeps `a\n> ~~old~~ ` today.", False),
    ("Kestrel keeps `a\n- \xa0~~old~~ ` today.", False),
    ("-\tKestrel keeps `a ~~old~~\n\t#\n\t` today.", False),
    ("Kestrel runs.\n-\t~~~\n  ~~old~~ today.\n  ~~~", False),
    ("Kestrel runs.\n-\t~~~\n\t~~old~~ today.\n\t~~~", True),
    ("Kestrel Inc. is this team’s Jan. budget valid.", False),
    ("Kestrel Inc. is this team’s No. 1 priority valid.", False),
    ("Kestrel Inc. is this team’s Dr. Smith active.", False),
    ("Kestrel Inc. is this team’s est. budget valid.", False),
    ("Kestrel Inc. is this team's vendor; Acme runs.", False),
    ("Kestrel checks **12:00**... **Note** is Kestrel active.", False),
    ("Kestrel checks **12:00**; **Note** is Kestrel active.", False),
    ("Kestrel checks **12:00**; **Note** does the service work.", False),
    ("Kestrel checks **12:00**; U.S. is active.", True),
    ("Kestrel checks **12:00**... U.S. is active.", True),
    ("Kestrel checks ... is Kestrel active.", False),
    ("Kestrel . is active.", False),
    ("Kestrel keeps `x ~~old~~\n```a`\n` today.", True),
    ("Kestrel keeps `x ~~old~~\n####### hi\n` today.", True),
    ("Kestrel keeps `x ~~old~~\n=\n` today.", False),
    ("Kestrel keeps `x ~~old~~\n= \n` today.", False),
    ("Kestrel keeps `x ~~old~~\n1) \n` today.", True),
    ("Kestrel runs.\n\n123456789) ~~~\n           ~~old~~ today.", True),
    ("Kestrel runs.\n\n1234567890) ~~~\n            ~~old~~ today.", False),
    ("Kestrel runs.\n+ ~~~\n  ~~old~~ today.", True),
    ("Kestrel runs.\n1) ~~~\n   ~~old~~ today.", True),
    ("Kestrel keeps `x ~~old~~\n<script>\n` today.", False),
    ("Kestrel keeps `x ~~old~~\n<style>\n` today.", False),
    ("Kestrel keeps `x ~~old~~\n<textarea>\n` today.", False),
    ("Kestrel runs.\n<script>\nx\n</script>\n~~old~~ today.", False),
    ("Kestrel runs.\n<style>\nx\n</style>\n~~old~~ today.", False),
    ("Kestrel runs.\n<textarea>\nx\n</textarea>\n~~old~~ today.", False),
    ("Kestrel runs.\n<pre>\nx\n~~old~~ today.\n</pre>", True),
    ("Kestrel runs.\n<!DOCTYPE\nx\n~~old~~ today.\n>", True),
    ("Kestrel runs.\n<![CDATA[\nx\n~~old~~ today.\n]]>", True),
    ("Kestrel runs.\n<pre></pre>\n~~old~~ today.", False),
    ("Kestrel runs.\n<!DOCTYPE>\n~~old~~ today.", False),
    ("Kestrel runs.\n<![CDATA[]]>\n~~old~~ today.", False),
    ("Kestrel keeps `x ~~old~~\n<!1\n` today.", True),
    ("Kestrel keeps `x ~~old~~\n<!A\n` today.", False),
    ("Kestrel runs.\n<div>\nx\n~~old~~ today.", True),
    ("Kestrel runs.\n<div>\n \n~~old~~ today.", False),
    ("Kestrel runs.\n<div>\n\t\n~~old~~ today.", False),
    ("Kestrel runs.\n   >~~~\n   > ~~old~~ today.", True),
    ("Kestrel runs.\n> ~~~\n    > x\n> ~~old~~ today.", False),
    ("Kestrel keeps `x\n~~~\na\n~~~~\n~~old~~ ` today.", False),
    ("Kestrel runs.\n~~~\nx\n   ~~~\n~~old~~ today.", False),
    ("Kestrel keeps `x ~~old~~\n   > -\n   > ` today.", False),
    ("Kestrel runs.\n-    ~~old~~ today.", False),
    ("Kestrel runs.\n-     ~~old~~ today.", True),
    ("Kestrel runs.\n-    ~~~\n  ~~old~~ today.", False),
    ("Kestrel runs.\n\n-\n  ~~~\n~~old~~ today.", False),
    ("Kestrel runs.\n\n-   \n    ~~~\n  ~~old~~ today.", True),
    ("Kestrel runs.\n\n- \n\n    ~~old~~ today.", True),
    ("Kestrel runs.\n\n- \n  - \n\n    ~~old~~ today.", False),
    ("Kestrel runs.\n- > item\n  # x\n  - y\n\n      ~~old~~ today.", False),
    ("Kestrel runs.\n> - item\n\n    ~~old~~ today.", True),
    ("Kestrel runs.\n> - item\n>\n>     ~~old~~ today.", False),
    ("Kestrel runs.\n> - item\n>\n>       ~~old~~ today.", True),
    ("Kestrel runs.\n- - -\n    ~~old~~ today.", True),
    ("Kestrel keeps `x ~~old~~\n- - \n` today.", False),
    ("> Kestrel keeps `x\n~~old~~\n> ` today.", True),
    ("Kestrel keeps `x ~~old~~\n- - -\n` today.", False),
    ("Kestrel runs.\n<div/bad>\n~~old~~ today.", False),
    ("Kestrel runs.\n</div/other>\n~~old~~ today.", False),
    ("Kestrel runs.\n<div/\n~~old~~ today.", False),
    ("Kestrel runs.\n<div/ >\n~~old~~ today.", False),
    ("Kestrel runs.\n<div/>\n~~old~~ today.", True),
    ("Kestrel runs.\n<div/>\n\n~~old~~ today.", False),
    ("Kestrel runs.\n<div\n~~old~~ today.", True),
    ("Kestrel runs.\n<div foo=bar>\n~~old~~ today.", True),
    ("Kestrel runs.\n<pre\n~~old~~ today.\n</pre>", True),
    ("Kestrel Inc. is this team’s avg. CPU usage high.", False),
    ("Kestrel Inc. is this team’s average CPU usage high.", False),
    ("Kestrel Inc. is this team’s avg. usage high.", False),
    ("Kestrel Inc. is this team’s max. API latency acceptable.", False),
    ("Kestrel Inc. is this team’s max. latency acceptable.", False),
    ("Kestrel Inc. is this team’s est. April budget valid.", False),
    ("Kestrel Inc. is this team’s approx. USD cost valid.", False),
    ("Kestrel Inc. is this team’s dept. A ready.", False),
    ("Kestrel Inc. is this team’s dept. A runs.", False),
    ("Kestrel Inc. is this team’s est. budget runs.", False),
    ("Kestrel Inc. is this team’s avg. CPU runs.", False),
    ("Kestrel Inc. is this team’s est. Jan. runs.", False),
    ("Kestrel Inc. is this team’s est. April Runs.", False),
    ("Kestrel Inc. is this team’s dept. Acme headless.", False),
    ("Kestrel Inc. is this team’s corp. Acme serious.", False),
    ("Kestrel Inc. is this team’s est. April basis.", False),
    ("Kestrel Inc. are these teams' est. April costs high.", False),
    ("Kestrel Inc. is this team’s vendor. U.S. is active.", False),
    ("Kestrel Inc. is this team’s vendor. Acme has 10 seats.", False),
    ("Kestrel Inc. is this team’s vendor. Acme runs. Kestrel works.", False),
    ("Kestrel Inc. is this team’s vendor. Acme runs! Kestrel works.", False),
    ("Kestrel runs. ... U.S. is active.", True),
    ('Kestrel keeps <A title="~~old~~"> today.', True),
    ('Kestrel keeps <a-x title="~~old~~"> today.', True),
    ('Kestrel keeps <A\ttitle="~~old~~"> today.', True),
    ("Kestrel keeps <xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx:~~old~~> today.", True),
    ("Kestrel keeps <xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx:~~old~~> today.", False),
    ("Kestrel keeps <x:~~old~~> today.", False),
    ("Kestrel keeps <~~old~~@aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa.org> today.", True),
    ("Kestrel keeps <~~old~~@aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa.org> today.", False),
    ("> + ~~~\n>  ~~old~~ today.", False),
    ("> + ~~~\n>   ~~old~~ today.", True),
    ("Kestrel runs.\n>\t  ~~old~~ today.", True),
    ("Kestrel runs.\n>\t ~~old~~ today.", False),
    ("Kestrel runs.\n>\t\t~~old~~ today.", True),
    ("Kestrel runs.\n> \t~~old~~ today.", False),
    ("Kestrel runs.\n\n<custom>\n~~old~~ today.", True),
    ("Kestrel runs.\n<custom>\n~~old~~ today.", False),
    ("Kestrel runs.\n\n<custom>\n\n~~old~~ today.", False),
    ("Kestrel runs.\n\n<custom> extra\n~~old~~ today.", False),
    ("Kestrel runs.\n\n</custom>\n~~old~~ today.", True),
    ("Kestrel runs.\n\n<custom/> \t\n~~old~~ today.", True),
    ("Kestrel runs.\n\n<pre/>\n~~old~~ today.", False),
    ("Kestrel runs.\n\n<Pre/>\n~~old~~ today.", False),
    ("Kestrel runs.\n\n<script/>\n~~old~~ today.", False),
    ("Kestrel runs.\n\n<style/>\n~~old~~ today.", False),
    ("Kestrel runs.\n\n<textarea/>\n~~old~~ today.", False),
    ("Kestrel runs.\n\n<pre />\n~~old~~ today.", True),
    ("Kestrel runs.\n\n</pre>\n~~old~~ today.", True),
    ("Kestrel runs.\n\n<prelude/>\n~~old~~ today.", True),
    ("Kestrel runs.\n\n<pre/>\n\n~~old~~ today.", False),
    ("Kestrel runs.\n\n<custom\xa0id=x>\n~~old~~ today.", False),
    ("Kestrel runs.\n\n<custom\u2003id=x>\n~~old~~ today.", False),
    ("Kestrel runs.\n\n<custom\x0bid=x>\n~~old~~ today.", False),
    ("Kestrel runs.\n\n<custom\x0cid=x>\n~~old~~ today.", False),
    ("Kestrel runs.\n\n<custom id\xa0=x>\n~~old~~ today.", False),
    ('Kestrel runs.\n\n<custom id=\xa0"x">\n~~old~~ today.', False),
    ('Kestrel runs.\n\n<custom id=\x0b"x">\n~~old~~ today.', False),
    ("Kestrel runs.\n\n<custom\xa0/>\n~~old~~ today.", False),
    ("Kestrel runs.\n\n<custom\xa0>\n~~old~~ today.", False),
    ("Kestrel runs.\n\n</custom\xa0>\n~~old~~ today.", False),
    ("Kestrel runs.\n\n<custom>\xa0\n~~old~~ today.", False),
    ("Kestrel runs.\n\n<custom id=x>\n~~old~~ today.", True),
    ("Kestrel runs.\n\n<custom\tid=x>\n~~old~~ today.", True),
    ("Kestrel runs.\n\n<custom id =x>\n~~old~~ today.", True),
    ("Kestrel runs.\n\n<custom id\t=x>\n~~old~~ today.", True),
    ("Kestrel runs.\n\n<custom id= x>\n~~old~~ today.", True),
    ("Kestrel runs.\n\n<custom id=\tx>\n~~old~~ today.", True),
    ("Kestrel runs.\n\n<custom id=\x0bx>\n~~old~~ today.", True),
    ("Kestrel runs.\n\n<custom id=\x0cx>\n~~old~~ today.", True),
    ("Kestrel runs.\n\n<custom id=\xa0x>\n~~old~~ today.", True),
    ("Kestrel runs.\n\n<custom />\n~~old~~ today.", True),
    ("Kestrel runs.\n\n<custom\t/>\n~~old~~ today.", True),
    ("Kestrel runs.\n\n</custom >\n~~old~~ today.", True),
    ("Kestrel runs.\n\n</custom\t>\n~~old~~ today.", True),
    ('Kestrel keeps <a\ntitle="~~old~~"> today.', True),
    ('Kestrel keeps <a title\n="~~old~~"> today.', True),
    ('Kestrel keeps <a title=\n"~~old~~"> today.', True),
    ('Kestrel keeps <a title="~~old~~"\n/> today.', True),
    ("Kestrel keeps <a id=x ~~old~~> today.", False),
    ("Kestrel keeps <a id=x\t~~old~~> today.", False),
    ("Kestrel keeps <a id=x\n~~old~~> today.", False),
    ("Kestrel runs.\n\n<![cdata[\n~~old~~ today.", False),
    ("Kestrel runs.\n\n<![Cdata[\n~~old~~ today.", False),
    ("Kestrel runs.\n\n<![CDATA[\n~~old~~ today.", True),
    ("Kestrel runs.\n\n<![CDATA[x]]>\n~~old~~ today.", False),
    ("Kestrel runs.\n\n<dİv>\n~~old~~ today.", False),
    ("Kestrel runs.\n<DIV>\n~~old~~ today.", True),
    ("Kestrel runs.\n\n<ſcript>\n~~old~~ today.", False),
    ("Kestrel runs.\n<PRE>\nx\n~~old~~ today.\n</PRE>", True),
    ("Kestrel runs.\n<script>\nx\n</SCRIPT>\n~~old~~ today.", False),
    ("Kestrel runs.\n<script>\nx\n</ſcript>\n~~old~~ today.", True),
    ("Kestrel runs.\n\n<?xml\n~~old~~ today.", False),
    ("Kestrel runs.\n\n<?xml?>\n~~old~~ today.", False),
    ("Kestrel Inc. is this team’s mgr. Smith overseas.", False),
    ("Kestrel Inc. is this team’s manager Smith overseas.", False),
    ("Kestrel Inc. is this team’s mgr. Smith overseas?", False),
    ("Kestrel Inc. is this team’s mgr. Smith abroad.", False),
    ("Kestrel Inc. is this team’s mgr. Smith upstairs.", False),
    ("Kestrel Inc. is this team’s mgr. Smith downstairs.", False),
    ("Kestrel Inc. is this team’s dept. Acme overseas.", False),
    ("Kestrel Inc. is this team’s department Acme overseas.", False),
    ("Kestrel Inc. is this team’s dept. Acme abroad.", False),
    ("Kestrel Inc. is this team’s dept. Acme providing support.", False),
    ("Kestrel Inc. is this team’s avg. April sales.", False),
    ("Kestrel Inc. is this team’s max. April sales.", False),
    ("Kestrel Inc. are these teams’ est. April costs.", False),
    ("Kestrel Inc. is this team’s mgr. Smith overseas; Acme runs.", False),
    ("Kestrel Inc. is this team’s mgr. Smith abroad; Acme runs.", False),
    ("Kestrel Inc. is this team’s Dr. Smith is active.", False),
    ("Kestrel Inc. is this team’s Dr. Smith overseas.", False),
    ("Kestrel Inc. is this team’s Dr. Smith abroad.", False),
    ("Kestrel is this team’s vendor. Acme runs daily.", True),
    ("Kestrel is this team’s vendor. Acme works here.", True),
    ("Kestrel Inc. is this team’s vendor! Acme runs daily.", True),
    ("Kestrel Inc. is this team’s vendor! Acme works here.", True),
    ("Kestrel runs.\n\n<lin\u212a>\n~~old~~ today.", False),
    ("Kestrel runs.\n\n<linK>\n~~old~~ today.", True),
    ("Kestrel runs.\n\n<b\u212a>\n~~old~~ today.", False),
    ("Kestrel runs.\n\n<bK>\n~~old~~ today.", True),
    ("Kestrel runs.\n\n<x i\u212a=x>\n~~old~~ today.", False),
    ("Kestrel runs.\n\n<x iK=x>\n~~old~~ today.", True),
    ('Kestrel keeps <\u212a title="~~old~~"> today.', False),
    ('Kestrel keeps <K title="~~old~~"> today.', True),
    ("Kestrel keeps \u1fef~~old~~\u1fef today.", False),
    ("Kestrel runs.\n\u1fef\u1fef\u1fef\n~~old~~ today.", False),
    ('Kestrel keeps <x --foo="~~old~~"> today.', False),
    ('Kestrel keeps <x foo="~~old~~"> today.', True),
    ("Kestrel Inc. is this team’s foo!bar valid.", False),
    ("Kestrel Inc. is this team’s vendor. Again did… they pass.", False),
    ("Kestrel Inc. is this team’s vendor. Seriously did… they pass!", False),
    ("Kestrel Inc. is this team’s vendor. Seriously was… it approved.", False),
    ("Kestrel Inc. is this team’s vendor. Seriously does it often fail.", False),
    ("Kestrel Inc. is this team’s vendor. Really did it already ship.", False),
    ("Kestrel Inc. is this team’s vendor. Really has it ever worked.", False),
    ("Kestrel Inc. is this team’s vendor. First did Acme pass.", False),
    ("Kestrel Inc. is this team’s vendor. IBM does it well.", False),
    ("Kestrel is this team’s vendor. IBM does it well.", True),
    ("Kestrel is this team’s vendor. IBM does it quickly.", True),
    ("Kestrel is this team’s vendor. IBM does. We agree.", True),
    ("Kestrel is this team’s vendor. IBM has it shipped.", True),
    ('Kestrel keeps \u1fef<x\u00ad a="~~old~~">\u1fef today.', False),
    ('Kestrel keeps \u1fef<x a="~~old~~">\u1fef today.', True),
    ('Kestrel keeps \u1fef\u00ad`~~old~~\u00ad`\u1fef today.', False),
    ('Kestrel keeps \u1fef`~~old~~`\u1fef today.', True),
    ("Kestrel runs\n\ndoes this work.", False),
    ("Kestrel runs\n\ndid Kestrel pass.", False),
    ("Kestrel runs\n\nwhy did it fail.", False),
    ("Kestrel runs\n\nis the service ready.", False),
    ("Kestrel runs\n\ndoes Acme work？", False),
    ("Kestrel runs\n   \ndoes this work.", False),
    ("Kestrel runs\r\rdoes this work.", False),
    ("Kestrel runs\n\u00ad\ndoes this work.", False),
    ("Kestrel runs\n\u200b\nd\u200boes Acme work.", False),
    ("Kestrel runs\n\u200b\ndoes\u200bAcme work.", False),
    ("Kestrel runs\n\n*does* Acme work.", False),
    ("Kestrel runs\n\nd**oe**s this work.", False),
    ("Kestrel runs in\n\ncase it fails.", False),
    ("Kestrel runs\n\nAcme scales.", True),
    ("Kestrel runs\n\nU.S. is active.", True),
    ("Kestrel\nis active.", True),
    ("Kestrel\r\nis active.", True),
    ("Kestrel runs！ does Acme work.", False),
    ("Kestrel runs！ Acme works.", True),
    ("Kestrel runs！ does Acme work？", False),
    ("Kestrel runs。 does Acme work.", False),
    ("Kestrel runs。 Acme works.", True),
    ("Kestrel runs。 does Acme work？", False),
    ("Kestrel runs； does Acme work.", False),
    ("Kestrel runs； Acme works.", True),
    ("Kestrel runs． does Acme work.", False),
    ("Kestrel runs． Acme works.", True),
    ("Kestrel Inc. does! It works.", True),
    ("Kestrel Inc. does! Acme agrees.", True),
    ("Kestrel does! It works.", True),
    ("U.S. does! We agree.", True),
    ("Kestrel Inc. did! They confirmed it.", True),
    ("Kestrel Inc. did; they confirmed it.", True),
    ("Kestrel Inc. does\n\nIt works.", True),
    ("Kestrel Inc. did. They confirmed it.", False),
    ("Dr**a**ft\u02bc: Service runs.", False),
    ("N**o**te\u02bc: Service runs.", True),
    ("Service runs (Dr**a**ft\u02bc).", False),
    ("Service runs (N**o**te\u02bc).", True),
    ("Kestrel runs in\n\nca\u200bse\u200bof rain.", False),
    ("Service runs in\n\nca\u200bse\u200cy.", False),
    ("Kestrel runs in\n\u200b\nca\u200bse\u200bof rain.", False),
    ("Kestrel runs\n\u200b\nd\u200boes\u200bAcme work.", False),
    ("Kestrel runs\n\u200b\nAc\u200bme\u200bscales.", True),
    ("Kestrel runs\n \u200b \nd\u200boes\u200bAcme work.", False),
    ("Kestrel --mode=fast！ does Acme work.", False),
    ("Kestrel --mode=fast! does Acme work.", False),
    ("Kestrel --mode=fast; does Acme work.", False),
    ("Kestrel --mode=fast。 does Acme work.", False),
    ("Kestrel --mode=fast； does Acme work.", False),
    ("Kestrel --mode=fast． does Acme work.", False),
    ("Kestrel --mode=fast. does Acme work.", False),
    ("Kestrel --mode=fast! **Note** does Acme work.", False),
    ("Kestrel --mode=fast！ Acme works.", True),
    ("Kestrel --mode=fast. U.S. is active.", True),
    ("Kestrel --mode=a!b does daily audits.", True),
    ("Kestrel --mode=a;b does daily audits.", True),
    ("Kestrel --mode=v1.2 does daily audits.", True),
    ('Kestrel --mode="fast!" does daily audits.', True),
    ("Kestrel… is active.", True),
    ("Kestrel... is active.", False),
    ("Kestrel Inc. does ... it work.", False),
    ("Kestrel Inc. does ... Acme agrees.", True),
    ("Rejected /\n\u200b\n[Note] Service runs.", False),
    ("False |\n\u200b\n[Note] Service runs.", False),
    ("Rejected /\n\u200b\n(Note) Service runs.", False),
    ("Rejected /\n\n[Note] Service runs.", False),
    ("Reported /\n\u200b\n[Note] Service runs.", True),
    ("Reported |\n\u200b\n[Note] Service runs.", True),
    ("Kestrel --mode=fast!\u200b d\u200boes\u200bAcme work.", False),
    ("Kestrel --mode=fast!\u200bd\u200boes\u200bAcme work.", False),
    ("Kestrel --mode=fast!\u200b Ac\u200bme\u200bscales.", True),
    ("Kestrel --mode=fast!\u200bAc\u200bme\u200bscales.", True),
    ("The service ... is active.", False),
    ("The service… is active.", True),
    ("**Kestrel**... is active.", True),
    ("**Kestrel**. is active.", False),
    ("Kestrel**1** U.S. is active.", False),
    ("Kestrel**1**. U.S. is active.", True),
    ("**[Rejected]** Service runs.", False),
    ("[**Rejected**] Service runs.", False),
    ("[Rejected] Service runs.", False),
    ("**(Denied)** Service runs.", False),
    ("Rejected /\n\u200b\n**[Note]** Service runs.", False),
    ("False |\n\u200b\n*(Note)* Service runs.", False),
    ("False / **[Note]** Service runs.", False),
    ("False / [**Note**] Service runs.", False),
    ("Reported /\n\u200b\n**[Note]** Service runs.", True),
    ("**[Note]** Service runs.", True),
    ("**[Note]** **[Rejected]** Service runs.", False),
    ("**[Note]** does Acme work.", False),
    ("`[Rejected]` Service runs.", False),
    ('"[Rejected]" Service runs.', False),
    ("Rejected / **[Note]**.", False),
    ("mode=fast **[Rejected]** Service runs.", False),
    ("Kestrel. **[Rejected]** Service runs.", False),
    ("Kestrel **[Note]** is active.", True),
    ("**[Note. does it work.]** Service runs.", False),
    ("**[Update. did it pass.]** Service runs.", False),
    ("**(Note! is it ready)** Service runs.", False),
    ("**(Note! does Acme work.)** Service runs.", False),
    ("**[Note！ is Acme ready.]** Service runs.", False),
    ("**[Note。 does Acme work.]** Service runs.", False),
    ("**[Note\n\nDoes it work.]** Service runs.", False),
    ("**[Note\n\u200b\nDoes it work.]** Service runs.", False),
    ("**[Note\n\nAcme runs.]** Service runs.", True),
    ("[Note. does it work] Service runs.", False),
    ("[Note. does Acme work.] Service runs.", False),
    ("[Note\n\nDoes it work.] Service runs.", False),
    ("(Note! is it ready) Service runs.", False),
    ("[Kestrel Inc. is active] Service runs.", True),
    ("[U.S. is active] Service runs.", True),
    ("[Kestrel Inc. does it work.] Service runs.", False),
    ("[U.S. does it work.] Service runs.", False),
    ("[Inc. is active] Service runs.", False),
    ("**[Kestrel... is active.]** Service runs.", False),
    ("**[Kestrel ... is active.]** Service runs.", True),
    ("**[Kestrel ... does it work.]** Service runs.", False),
    ("**[The service ... is active.]** Service runs.", False),
    ("**[... is active.]** Service runs.", False),
    ("[Kestrel-Inc. is active] Service runs.", False),
    ("[Kestrel_Inc. is active] Service runs.", False),
    ("[Kestrel\n\nInc. is active] Service runs.", False),
    ("Service runs (Note. does it work).", False),
    ("Service runs — Kestrel Inc. does it work.", False),
    ("Kestrel **[does it work]** remains active.", False),
    ("Kestrel **[is it ready]** is active.", False),
    ("False / **[Note] [Update]** Service runs.", False),
    ("False / **(Note) (Update)** Service runs.", False),
    ("False / **[Note].** Service runs.", False),
    ("False / **[Note].[Update]** Service runs.", False),
    ("Reported / **[Note] [Update]** Service runs.", True),
    ("Reported / **[Note].** Service runs.", True),
    ('False / "[x](d)".', False),
    ('False / "**[Note]** [Update]" Service runs.', False),
    ('"[**Rejected**]" Service runs.', False),
    ("**[Rejected]** X", False),
    ("**[x provided]** X", True),
    ('"**[Rejected]**." Service runs.', False),
    ('"*(Denied)*." Service runs.', False),
    ("([Note] Rejected) Service runs.", False),
    ("Kestrel [ - a ] is active.", True),
    ("Kestrel [ x provided - ] runs.", False),
    ("Kestrel. **[x provided]** Service runs.", False),
    ("**.** [Note] does Acme work.", False),
    ("**[Note]** U.S. is active.", True),
    ('"**[Note]**." U.S. is active.', True),
    ('"**[Note]**." does Acme work.', False),
    ("**[Note] Service** runs.", True),
    ("**[Note] does Acme work.**", False),
    ("**Kestrel / *[Note]*** U.S. is active.", True),
    ("**[Note] Kestrel** is active.", True),
    ('"[ **Rejected** ]" Service runs.', False),
    ("Service runs — (v2).", True),
    ("**[Rejected]**-v2 Service runs.", False),
    ("[Rejected]-v2 Service runs.", False),
    ("**[Rejected]** v2 Service runs.", False),
    ("**(Denied)**-v2 Service runs.", False),
    ('"[Rejected]"-v2 Service runs.', False),
    ("False / **[Note]**-1 Service runs.", False),
    ("False / [Note]-1 Service runs.", False),
    ("Reported / **[Note]**-1 Service runs.", True),
    ("Rejected / **[Note]**-2026 Service runs.", False),
    ("**[Rejected]**-v2: Service runs.", False),
    ("**[Note] [Rejected]**-v2 Service runs.", False),
    ("False / **a / [Note]**-1 Service runs.", False),
    ("**[Kestrel]**-based tools run.", True),
    ("**[Note]**-does Acme work.", False),
    ("[Note]", False),
    ("[Note] [Update].", False),
    ("Note: [Update].", False),
    ("**[Note]** (v2).", False),
    ("[Note] [Status update].", False),
    ("Service runs: (v2).", False),
    ("[Service runs.]", False),
    ("Reported: [Update].", False),
    ("Note — [Update].", False),
    ("Note — (v2).", False),
    ("Kestrel runs — (v2).", True),
    ("**Kestrel** runs — (v2).", True),
    ("Kestrel **runs** — (v2).", True),
    ("Kestrel **x provided** — (v2).", False),
    ("Kestrel **runs**: (v2).", False),
    ("Kestrel [Note] — (v2).", False),
    ("**Note** — (v2).", False),
    ("Service runs — *(v2)* [ok].", True),
    ("Service runs — **(v2) [ok]**.", True),
    ("Service runs — *(v2) extra*.", True),
    ("Service runs — *(v2) does Acme work*.", False),
    ("Service runs — (Rejected).", False),
    ("Service runs — *(Rejected)*.", False),
    ("Service runs — *(Note. does it work.)*.", False),
    ("Service runs — *(does it work)*.", False),
    ("Rejected runs — (v2).", False),
    ("Kestrel provided — (v2).", False),
    ("Note — [Update] Service runs.", True),
    ("Service runs — [v2] — (v3).", False),
    ("Kestrel **runs** — *(does it work)*.", False),
    ("mode=fast runs — (v2).", True),
    ("--debug runs — (v2).", True),
    ("Kestrel: Note — (v2).", False),
    ("Reported / [Note] Note — (v2).", False),
    ("Service runs —", False),
    ("[**Kestrel**... is active.] Service runs.", True),
    ("Service runs. [**Kestrel**... is active.]", True),
    ("[**Kestrel** Inc. is active.] Service runs.", True),
    ("[Kestrel **Inc.** is active.] Service runs.", True),
    ("[**Kestrel** **Inc.** is active.] Service runs.", True),
    ("[_Kestrel_... is active.] Service runs.", True),
    ("[`Kestrel`... is active.] Service runs.", True),
    ('["Kestrel"... is active.] Service runs.', True),
    ('["**Kestrel**" ... is active.] Service runs.', True),
    ("[*_*Kestrel*_*... is active.] Service runs.", True),
    ("[**Kestrel**... does it work.] Service runs.", False),
    ("[**Kestrel**... Does Acme work.] Service runs.", False),
    ("[**kestrel**... is active.] Service runs.", False),
    ("[Kestrel * ... is active.] Service runs.", False),
    ("[Kestrel**... is active.] Service runs.", False),
    ("[`Kestrel``... is active.`] Service runs.", False),
    ("[**Kestrel*... is active.] Service runs.", False),
    ("[**Kestrel **... is active.] Service runs.", False),
    ("[** Kestrel**... is active.] Service runs.", False),
    ("[**Kestrel** * ... is active.] Service runs.", False),
    ("[**Note\n\nKestrel**... is active.] Service runs.", False),
    ("[**Note; Kestrel**... is active.] Service runs.", False),
    ("(Note． does Acme work.) Service runs.", False),
    ("(Note； does Acme work.) Service runs.", False),
    ('"[Note] **X**" ... is active.', False),
    ('"Kestrel Inc." ... is active.', False),
    ('"X / [Note]" U.S. is active.', True),
    ("**[Note] Kestrel [x provided]** Service runs.", False),
    ("**[Note] mode=fast**.", True),
    ("**[Note] Kestrel ....** provided 10 seats.", False),
    ("**[Note] Kestrel…** provided 10 seats.", False),
    ("Service runs — *[v] _[v] [v]_*.", True),
    ('Service runs — "**(v2)** **(ok)**".', True),
    ("Service runs — *(v2)* **.**", False),
    ('Service runs — **""**.', False),
    ("Note **[Update]** — (v2).", False),
    ("Kestrel **[Note]** — (v2).", False),
    ('Kestrel "[Note]" — (v2).', False),
    ("**Kestrel** **[Note]** — (v2).", False),
    ("**Kestrel** [Note] **[Update]** — (v2).", False),
    ("**Kestrel [Note]** — (v2).", False),
    ("**[Note] Update** — (v2).", False),
    ("**[Note] [Update]** — (v2).", False),
    ("Note: **[Update]** — (v2).", False),
    ("Kestrel **[Rejected]** — (v2).", False),
    ("Service runs [Note] — (v2).", False),
    ("Note. — (v2).", False),
    ('[Kestrel "... is active.] Service runs.', False),
    ('[Kestrel "... is Acme ready.] Service runs.', False),
    ('[Kestrel "Inc. is active.] Service runs.', False),
    ("[Kestrel '... is active.] Service runs.", False),
    ("[Kestrel 'Inc. is active.] Service runs.", False),
    ('[Kestrel “... is active.] Service runs.', False),
    ('[**Kestrel**"... is active.] Service runs.', False),
    ('[**Kestrel**"Inc. is active.] Service runs.', False),
    ('[Kestrel "Inc. is active.] Service runs". ok.', False),
    ('[Kestrel "... is active."] Service runs.', False),
    ("[Kestrel *... is active.*] Service runs.", False),
    ('[Kestrel "Inc." is active.] Service runs.', True),
    ('[**Kestrel** "Inc." is active.] Service runs.', True),
    ('a="x: y" [Kestrel "Inc. is active; ok."] Service runs.', True),
    ("[Kestrel + ... is active.] Service runs.", False),
    ("**Service runs** — (v2).", True),
    ('"Service runs" — [ok].', True),
    ("**[Note] Service runs** — (v2).", True),
    ("[Note] **Service runs** — (v2).", True),
    ("Note — **Service runs** — (v2).", True),
    ("**Kestrel** **runs** — (v2).", True),
    ("**Kestrel provided** — Service runs.", True),
    ("**Rejected** — (v2).", False),
    ("**Rejected runs** — (v2).", False),
    ("**Rejected** runs — (v2).", False),
    ("Rejected **runs** — (v2).", False),
    ("Kestrel Rejected runs — (v2).", False),
    ("**Rejected** **runs** — (v2).", False),
    ("**Rejected** **[Note]** — (v2).", False),
    ("Rejected **runs** **[Note]** — (v2).", False),
    ("**Service runs** : (v2).", False),
    ("**Kestrel provided** — (v2).", False),
    ("**Service runs [x provided]** — (v2).", False),
    ("Kestrel is active — **(v2)**.", True),
    ("Kestrel Inc. runs — **(v2)**.", True),
    ("Kestrel checks https://a.org — **(v2)**.", True),
    ("U.S. is active — **(v2)**.", True),
    ("Kestrel Inc. is active — **(v2)**.", True),
    ("**Kestrel is active** — **(v2)**.", True),
    ("**U.S. is active** — **(v2)**.", True),
    ("Service runs — *(v2) (is Acme ready)*.", False),
    ("Service runs — *(v2) (does Acme work)*.", False),
    ("Kestrel Inc. runs — *(v2) (is Acme ready)*.", False),
    ("**Service runs** — *(v2) (is Acme ready)*.", False),
    ("Service runs — *(v2)* *(is Acme ready)*.", False),
    ("Service runs — (v2)!", True),
    ("Service runs — (v2)！", True),
    ("Service runs — (v2)。", True),
    ("Service runs — (v2)．", True),
    ("Service runs — (v2)；", True),
    ("Service runs — (v2)…", True),
    ("Service runs — (v2)：", True),
    ("Service runs — (v2):", True),
    ("Service runs — (v2), (v3).", True),
    ("Service runs — (v2); (v3).", True),
    ("Service runs — (v2)\n\n(v3).", True),
    ("Service runs — (Rejected)。", False),
    ("Service runs — (Rejected)！", False),
    ("Service runs — (Rejected)．", False),
    ("Service runs — (Rejected)；", False),
    ("Service runs — (Rejected)…", False),
    ("Service runs — (v2) (is Acme ready)。", False),
    ("Service runs (Rejected)。", False),
    ("Service runs (Rejected)！", False),
    ("Service runs (Rejected)．", False),
    ("Service runs (Rejected)；", False),
    ("Service runs (Rejected)…", False),
    ("Service runs (Rejected)：", False),
    ("Kestrel **Inc.** — [v2] — [ok].", False),
    ("[Note] a=b — (v2).", False),
    ("[Note] mode=fast — (v2).", False),
    ("mode=fast — (v2).", False),
    ("[Note] --debug — (v2).", False),
    ("--debug — (v2).", False),
    ("**a=b** — (v2).", False),
    ("Kestrel **a=b** — (v2).", True),
    ("Kestrel **Inc.** — (v2).", True),
    ("**Service runs** — ([v2] (is Acme ready)).", False),
    ("**Service runs** — [[v2] [does Acme work]].", False),
    ("Service runs — ((v2) (does Acme work)).", False),
    ("**Service runs** — ([v2] (v3)).", True),
    ("**Service runs** — **[v] (_(is Acme ready)_)**.", False),
    ("Service runs — [v2] [is Acme ready].", False),
    ("Service runs ([v2] (is Acme ready)).", False),
    ("Service runs [[v2] [does Acme work]].", False),
    ("Service runs ([v2] (v3)).", True),
    ("Kestrel (v2) is active.", True),
    ('["a (*is Acme ready "c ] d"*)] Service runs.', False),
    ("Kestrel **is** active — (v2).", True),
    ("Kestrel **is** active — **(v2)**.", True),
    ("**U.S. is** active — (v2).", True),
    ("U.S. is **active** — (v2).", True),
    ("Kestrel **has** shipped — (v2).", True),
    ("Kestrel **provided** 10 seats — (v2).", True),
    ("Kestrel **Inc. is** active — (v2).", True),
    ("**U.S. is active (v2)** — (v2).", True),
    ("Kestrel rejected **the report** — (v2).", True),
    ("Kestrel **rejected** the report — (v2).", True),
    ("**Kestrel** rejected the report — (v2).", True),
    ("Rejected **A B C** — (v2).", True),
    ("**Service runs — (v2)**.", True),
    ("**Service runs — (v2)** .", True),
    ("**Service runs — (v2).**", True),
    ("**Note: [Note] Service runs** — (v2).", True),
    ("**Note: Service runs** — (v2).", True),
    ("**Note: Service runs — (v2)**.", True),
    ("**Note: _Service runs — (v2)_**.", True),
    ("[Note] **Service runs — (v2)**.", True),
    ("Note: **Service runs — (v2)**.", True),
    ("**Service runs — (Rejected)**.", False),
    ("**Kestrel is active — (Rejected)**.", False),
    ("**Kestrel is active — (is Acme ready)**.", False),
    ("**Service runs — (is Acme ready)**.", False),
    ("**Service runs — [v2]** — (v3).", False),
    ("**_Service runs — (v2)_ — (v3)**.", False),
    ("**_Service runs — (v2)_ — (Rejected)**.", False),
    ("**Note: _Service runs — (v2)_** — (v3).", False),
    ("**Note: _Service runs — (v2)_** — (Rejected).", False),
    ("**Note: Kestrel** — (v2).", False),
    ("**Draft: Service runs** — (v2).", False),
    ("**Rejected runs — (v2)**.", False),
    ("**Note: Service** runs — (v2).", False),
    ("**Service runs — (v2)** — (Rejected).", False),
    ("[Kestrel/Inc. is Acme ready.] Service runs.", False),
    ("Service runs (Rejected), [Note].", False),
    ("Note **[v]**: A — (v2).", False),
    ("Service runs (Rejected),", False),
    ('**Service runs — ([Note] "does Acme work")**.', False),
    ("**Service runs — ([v2] _is Acme ready_)**.", False),
    ('**Note: ([v2] "does Acme work") Service runs** — (v2).', False),
    ("**Service runs — (v2 — does Acme work)**.", False),
    ('**Service runs — ([v2] "is it ready")**.', False),
    ('**Service runs — ([v2] "v3")**.', True),
    ("**Service runs — ([v2] is Acme ready)**.", False),
    ("([v2] does Acme work) Service runs.", False),
    ("Service runs — ] is Acme ready.", False),
    ("Service runs very fast — ] is Acme ready.", False),
    ("**Service runs — (v2 - does Acme work)**.", False),
    ("**Service runs — (v2 -- does Acme work)**.", False),
    ("**Service runs — (v2 ---does Acme work)**.", False),
    ("**Service runs — ([v2] – is Acme ready)**.", False),
    ('Service runs — ([Note] "does Acme work").', False),
    ("Service runs — ([v2] _is Acme ready_).", False),
    ("Service runs — (v2 — does Acme work).", False),
    ('Service runs — ([v2] "v3").', True),
    ("[Kestrel (v2) is active.] Service runs.", True),
    ('[Kestrel (v2) "is Acme ready"] Service runs.', False),
    ("[Kestrel **is** active.] Service runs.", True),
    ("**Service runs _provided_ funding holds** — (v2).", False),
    ("**Kestrel _provided_ Fund B agrees** — (v2).", False),
    ("**Service runs _providing_ funding holds** — (v2).", False),
    ("Service runs _provided_ funding holds — (v2).", False),
    ("**Service runs _provided_ funding holds — (v2)**.", False),
    ("**Kestrel *provided* 10 seats** — (v2).", True),
    ("**Kestrel _provided_ 10 seats** — (v2).", True),
    ("**Kestrel keeps my_provided_var active** — (v2).", True),
    ("**Kestrel is active — [v2]** — (v3).", False),
    ("**Note: _Kestrel is active — (v2)_** — (v3).", False),
    ("**Service runs very fast — (v2)** — (v3).", False),
    ("**Service runs very fast — (Rejected)** — (v3).", False),
    ("**Kestrel is active — (Rejected)** — (v3).", False),
    ("**Kestrel is active — (v2)**.", True),
    ("**Note: Kestrel is active — (v2)**.", True),
    ("**Note: _Kestrel is active — (v2)_**.", True),
    ("U.S. **is** active — (v2).", True),
    ("Kestrel Inc. **is** active — (v2).", True),
    ("Kestrel Inc. **has** shipped — (v2).", True),
    ("Kestrel **Inc.** **is** active — (v2).", True),
    ("U.S. **is** active.", True),
    ("Kestrel Inc. **is** active.", True),
    ("Kestrel runs. **is** Acme ready — (v2).", False),
    ("Kestrel **runs.** **is** Acme ready — (v2).", False),
    ("Inc. **is** active — (v2).", False),
    ("Kestrel runs. Inc. **is** active — (v2).", False),
    ("Kestrel... *is* active.", False),
    ("**Kestrel rejected the report** — (v2).", True),
    ("Kestrel **rejected the report** — (v2).", True),
    ("**Kestrel rejected the report — (v2)**.", True),
    ("**Kestrel rejected the report**.", True),
    ("Kestrel **rejected the report**.", True),
    ("Note: **Kestrel rejected the report** — (v2).", True),
    ("**Note: Kestrel rejected the report** — (v2).", True),
    ("**Note: Kestrel rejected the report — (v2)**.", True),
    ("**Kestrel** **rejected** **the report** — (v2).", True),
    ("Kestrel **is not active** — (v2).", True),
    ("**Kestrel rejected the report (Rejected)** — (v2).", False),
    ("Kestrel **runs (Rejected)**.", False),
    ("Kestrel **runs (Rejected)** — (v2).", False),
    ("Kestrel **runs very fast (Rejected)** — (v2).", False),
    ("Service runs — **v2** **Rejected**.", False),
    ("Service runs — **Rejected**.", False),
    ("Service runs (v2) **Rejected**.", False),
    ("Service runs, **Rejected**.", False),
    ("Kestrel (Rejected) **runs**.", False),
    ("Service runs very fast — Rejected Kestrel **runs**.", False),
    ("Service runs very fast — Rejected **(v2)**.", False),
    ("Note — Kestrel **rejected the report**.", False),
    ("Service runs — **Kestrel rejected the report**.", False),
    ('Service runs "rejected".', False),
    ("Note: **Service runs — (Rejected)**.", False),
    ("Kestrel **a — Rejected** — (v2).", False),
    ("Kestrel **a, (v2), Rejected**.", False),
    ("Service runs (v2), Rejected **runs**.", False),
    ('Service runs — **([v2] "does Acme work")**.', False),
    ("Service runs very fast — is Acme ready.", False),
    ("Denied A B **(v2)** — [v].", False),
    ("Rejected (v2), — Service runs.", True),
    ("Service runs **Rejected**.", False),
    ("Service runs **Rejected** (v2).", False),
    ("Service runs **Rejected**, confirmed.", False),
    ("Service runs **not confirmed**.", False),
    ("Service runs _retracted_.", False),
    ("**Rejected**.", False),
    ("Note: **Rejected**.", False),
    ("Service runs **don't**.", False),
    ("**Don't**.", False),
    ("Service runs **isn't confirmed**.", False),
    ("Service runs **rejected by review**.", False),
    ("Service runs **was retracted**.", False),
    ("Kestrel **not confirmed**.", False),
    ("Kestrel **false alarm**.", False),
    ("Kestrel **Rejected the report** — (v2).", False),
    ("Note: Inc. **is not active** — (v2).", False),
    ("Kestrel runs. **is not active** — (v2).", False),
    ("Kestrel runs. **rejected the report** — (v2).", False),
    ("Kestrel (Rejected) **runs fast**.", False),
    ("the Inc. **rejected the report** — (v2).", False),
    ("Kestrel Inc. **is not active** — (v2).", True),
    ("U.S. **is not active** — (v2).", True),
    ("Kestrel **Inc.** **is not active** — (v2).", True),
    ("Kestrel **U.S.** **is not active** — (v2).", True),
    ("Note: Kestrel Inc. **is not active** — (v2).", True),
    ("Note： Kestrel Inc. **is not active** — (v2).", True),
    ("note: Kestrel **rejected the report** — (v2).", True),
    ("note： Kestrel **rejected the report** — (v2).", True),
    ("Kestrel Inc. **rejected the report** — (v2).", True),
    ("The team **rejected the report** — (v2).", True),
    ("The team **is not active** — (v2).", True),
    ("Kestrel **isn't active**.", True),
    ("**Kestrel (Rejected) provided 10 seats** — (v2).", False),
    ("**Kestrel [Rejected] provided 10 seats**.", False),
    ("**Kestrel (Rejected) provided 10 seats**.", False),
    ("Kestrel (Rejected) provided 10 seats.", False),
    ("**Kestrel (Corp) provided 10 seats**.", False),
    ("Kestrel (Corp) provided 10 seats.", False),
    ("**@Kestrel provided 10 seats** — (v2).", False),
    ("**@Kestrel provided 10 seats**.", False),
    ("@Kestrel provided 10 seats.", False),
    ("@**Kestrel** provided 10 seats.", False),
    ("**@**Kestrel provided 10 seats.", False),
    ("##Kestrel provided 10 seats.", False),
    ("**##Kestrel provided 10 seats**.", False),
    ("**## Kestrel provided 10 seats**.", True),
    ("**!** Kestrel provided 10 seats.", True),
    ("**Kestrel provided 10 seats** — (v2).", True),
    ("**Service runs — (v2--does Acme work)**.", False),
    ("Service runs — (v2--does Acme work).", False),
    ("Service runs — (v2---does Acme work).", False),
    ("Service runs — (v2 -- does Acme work).", False),
    ("Service runs — (v2--**is** Acme ready).", False),
    ('Service runs — (v2--"is Acme ready").', False),
    ("Service runs — (v2--v3).", True),
    ("Service runs — (Kestrel-v2 is active).", True),
    ("Service runs — (--draft).", True),
    ("[Kestrel- is active] Service runs.", True),
    ("[v2--**Kestrel**... is active.] Service runs.", True),
    ("[Kestrel Inc. **is** active.] Service runs.", True),
    ("[Kestrel (v2) **is** active.] Service runs.", True),
    ("[Kestrel Inc. **has** shipped.] Service runs.", True),
    ("Service runs — (U.S. **is** active).", True),
    ("[Kestrel Inc. is active.] Service runs.", True),
    ("[Kestrel Inc. **Is** active.] Service runs.", False),
    ("[Kestrel (v2) _is it ready_] Service runs.", False),
    ("[Kestrel (v2) 'is Acme ready'] Service runs.", False),
    ("Service runs — (v2 – does Acme work).", False),
    ("[(v2) does Acme work] Service runs.", False),
    ("**_Kestrel rejected the report_**.", True),
    ("_Kestrel rejected the report_ — (v2).", True),
    ("Service runs very fast — (v2) **...**.", True),
    ("**Kestrel **is** active — (v2)** — (v3).", False),
    # Finding 1 (adjacent emphasized spans hiding disavowals + controls)
    ("Service runs **Rejected** **by QA**.", False),
    ("Service runs **Rejected** _after review_ (v2).", False),
    ("Service runs **not** _confirmed today_.", False),
    ("Service runs **rejected** **by QA**.", False),
    ("**Rejected** **by QA**.", False),
    ("Kestrel **rejected** (v2).", False),
    ("Kestrel **rejected** **the report**.", True),
    ("Kestrel **rejected** _the report_ (v2).", True),
    ("**Kestrel** **rejected** **the report**.", True),
    ("Kestrel **Rejected** **the report**.", False),
    ("Kestrel **not** **confirmed**.", False),
    ("Kestrel **rejected**, **the report**.", False),
    ("Kestrel **rejected**, verified **the report**.", False),
    ("1. **Rejected** **by QA**.", False),
    ("[Note] **Rejected** **by QA**.", False),
    # Finding 2 (emphasized questions inheriting label subject + controls + I062/I063/I064)
    ("[Kestrel (v2) **does Acme work**] Service runs.", False),
    ('[Kestrel (v2) "does Acme work"] Service runs.', False),
    ("[Kestrel (v2) **does it work**] Service runs.", False),
    ("[Kestrel (v2) **does** work] Service runs.", True),
    ("[Kestrel Inc. **is** Acme ready.] Service runs.", False),
    ("[Kestrel Inc. **is** _Acme_ ready.] Service runs.", False),
    ("[Kestrel Inc. _is_ active] Service runs.", True),
    ("[Kestrel Inc. `is` active] Service runs.", True),
    ('[Kestrel "is active"] Service runs.', True),
    ('[Kestrel "is Acme ready"] Service runs.', False),
    ("[Kestrel Inc. **is** Acme's vendor.] Service runs.", True),
    ("[Kestrel Inc. **is** Fund A.] Service runs.", True),
    ("[Kestrel Inc. **is** the primary vendor.] Service runs.", True),
    ("[Kestrel Inc. **is the vendor**.] Service runs.", True),
    ("[Kestrel Inc. **is the vendor.**] Service runs.", True),
    ("[Kestrel Inc. **is very active now**.] Service runs.", True),
    ("[Kestrel Inc. **is the Acme Corp**.] Service runs.", True),
    ("[Kestrel (v2) **does the service work**] Service runs.", False),
    ("[Kestrel (v2) **does the _service_ work**] Service runs.", False),
    ("[Kestrel (v2) **is the service ready**] Service runs.", False),
    ("[Kestrel Inc. **is**: Acme runs.] Service runs.", True),
    ("[Kestrel Inc. **is** (v2) active.] Service runs.", True),
    ("[Kestrel Inc. **is** Acme, runs.] Service runs.", True),
    ("[Kestrel Inc. **is the, service work**.] Service runs.", True),
    ("[Kestrel Inc. **is the service, work**.] Service runs.", True),
    # Finding 5 (benign list/label prefixes + _strip_prefix_frames edge cases)
    ("1. Kestrel **rejected the report**.", True),
    ("1. Kestrel **isn't active**.", True),
    ("[Note] The team **is not active**.", True),
    ("**[Note]** The team **is not active**.", True),
    ("1. **Kestrel rejected the report** — (v2).", True),
    ("[Note] **Kestrel rejected the report** — (v2).", True),
    ("- **Kestrel rejected the report** — (v2).", True),
    ("## **Kestrel rejected the report** — (v2).", True),
    ("1. **Rejected**.", False),
    ("[Note] **Rejected**.", False),
    ("note: [info： v2] Kestrel **denied the report**.", True),
    ("note： **denied the report**.", True),
    ("Note:Kestrel **denied the report**.", True),
    ("note: status: Kestrel **denied the report**.", True),
    ("[Draft] Kestrel **rejected the report**.", False),
    ("@1. Kestrel **rejected the report**.", False),
    # Remaining R77 independent-sweep graph survivors (I047..I140)
    ("[**Kestrel**- is active] Service runs.", False),
    ("[Kestrel-- ... is active] Service runs.", False),
    ("Kestrel runs **denied the report**.", False),
    ("Kestrel**denied the report**.", False),
    ("_U.S._ **denied the report**.", True),
    ("`U.S.` **denied the report**.", True),
    ("U.K. Inc. **denied the report**.", True),
    ("Kestrel **no confirmation**.", False),
    ("Kestrel **never confirmed**.", False),
    ("Kestrel **incorrect information**.", False),
    ("Kestrel **wrong answer**.", False),
    ("Kestrel **none valid**.", False),
    ("Kestrel **untrue story**.", False),
    ("Kestrel **nor correct**.", False),
    ("Kestrel **neither valid**.", False),
    ("The small dog **denied the report**.", False),
    ("a **denied the report**.", False),
    ("a dog **denied the report**.", True),
    ("an owl **denied the report**.", True),
    ("Note: our Company Inc. **denied the report**.", False),
    ("****@** **Kestrel** provided 10 seats** — (v2).", False),
    # R79 Finding 1 (complete-bracket check inside emphasis)
    ("**[Note] Service runs** **Rejected by QA**.", False),
    ("**(v2) Service runs** **Rejected by QA**.", False),
    ("**[Note] Service runs** **not confirmed**.", False),
    ("**[Note]** Service runs **Rejected by QA**.", False),
    ("**(v2)** The team **is not active**.", True),
    ("**(v2) Service runs** Kestrel **rejected the report**.", False),
    # R79 Finding 2 (outermost emphasis, multiword/abbreviated/possessive subjects + controls)
    ("[Kestrel (v2) **_does_ the service work**] Service runs.", False),
    ("[Kestrel Inc. **does Acme Corp work**] Service runs.", False),
    ("[Kestrel Inc. **does Acme Inc. work**] Service runs.", False),
    ("[Kestrel Inc. **does U.S. work**] Service runs.", False),
    ("[Kestrel (v2) **does Acme's service work**] Service runs.", False),
    ("[Kestrel (v2) **does Acme Corp's service work**] Service runs.", False),
    ("[Kestrel Inc. **is** Acme Inc. ready.] Service runs.", False),
    ("[Kestrel Inc. **is** Acme Corp ready.] Service runs.", False),
    ("[Kestrel (v2) **is Acme's service ready**] Service runs.", False),
    ("[Kestrel Inc. **is Acme's vendor**.] Service runs.", True),
    ("[Kestrel Inc. **is Acme's primary vendor**.] Service runs.", False),
    ("[Kestrel Inc. **is** Acme Corp.] Service runs.", True),
    ("[Kestrel Inc. **is** Acme Inc.] Service runs.", True),
    ("[Kestrel Inc. **is** Acme. Service runs.] Service runs.", True),
    ("[Kestrel Inc. **provided** Acme support.] Service runs.", True),
    ("[Kestrel Inc. **providing** Acme support.] Service runs.", True),
    ("[Kestrel Inc. **does Acme's, service work**] Service runs.", True),
    ("[Kestrel Inc. **does Acme's service, work**] Service runs.", True),
    ("[Kestrel Inc. **does Acme's service 2**] Service runs.", True),
    # R79/R81 AD-2 boundary (plain/verb-only nominals fold; fully emphasized multi-word clauses abstain)
    ("[Kestrel Inc. is the primary vendor.] Service runs.", True),
    ("[Kestrel Inc. **is the primary vendor**.] Service runs.", False),
    ("[Kestrel Inc. **is the primary vendor**] Service runs.", False),
    ("[Kestrel Inc. **has the service shipped**] Service runs.", False),
    ("[Kestrel Inc. **do the teams agree**] Service runs.", False),
    ("[Kestrel Inc. **did the job pass**] Service runs.", False),
    ("[Kestrel (v2) **is the service active**] Service runs.", False),
    ("[Kestrel (v2) **is the service running**] Service runs.", False),
    # R78 independent-sweep graph survivors
    ("[Kestrel (v2) **does the service x**] Service runs.", False),
    ('[""""Kestrel"""" ... is active] Service runs.', True),
    ('[Kestrel Inc. "is active"] Service runs.', False),
    ('[Kestrel Inc. "does Acme Corp work"] Service runs.', False),
    ("(1) Kestrel **rejected the report**.", True),
    ("_([Note])_ The team **is not active**.", True),
    ("(v2)Kestrel Kestrel **denied the report**.", True),
    ("_**[Note]**_ The team **is not active**.", True),
    ("**[Note]**a The team **is not active**.", False),
    ("_Note:_ **rejected by QA**.", True),
    ("① Kestrel **rejected the report**.", False),
    ("># **rejected the report**.", True),
    ("Note: [info: v2] Kestrel **denied the report**.", True),
    ("Note： [info： v2] Kestrel **denied the report**.", True),
    ("Note： [info: v2] Kestrel **rejected the report**.", True),
    ("Kestrel **rejected**.", False),
    ("Kestrel **rejected**. **the report**.", False),
    ("Kestrel **_denied it_**.", True),
    ("1. **denied it**.", True),
    ("**Kestrel _rejected_**.", False),
    ("**Kestrel _rejected_** **the report**.", False),
    ("[Note] **Kestrel _rejected_**.", False),
    ("[Note] **Kestrel _rejected_** **the report**.", False),
    ("[Note] **_denied it_**.", True),
    ("Kestrel **rejected** `it`.", True),
    ("(v2)Kestrel **rejected** **it**.", True),
    ("[Kestrel (v2) **does** `Acme` work] Service runs.", False),
    ("[Kestrel (v2) **does** Acme.work] Service runs.", True),
    ("[Kestrel (v2) **does** NASA work] Service runs.", False),
    ("[Kestrel (v2) **is** Jets' vendor] Service runs.", True),
    ("[Kestrel (v2) **is** JETS' vendor] Service runs.", True),
    ("[Kestrel (v2) **is** Acme x] Service runs.", False),
    ("[Kestrel (v2) **does** Acme aBc] Service runs.", False),
    ("[Kestrel (v2) **does** Acme 2] Service runs.", True),
    ("[Kestrel Inc. **does our service work**] Service runs.", False),
    ("[Kestrel (v2) **does tHe service work**] Service runs.", False),
    ("[Kestrel Inc. **does the service** work] Service runs.", True),
    ("[Kestrel (v2) **does the service aBc**] Service runs.", False),
    ("[Kestrel (v2) **does the service 2**] Service runs.", True),
    ("[Kestrel (v2) _**does the service** work] Service runs.", False),
    # R80/R81 Findings (adjectives, irregular verbs, period-ended questions, trailing objects/tags)
    ("[Kestrel Inc. **is the service safe**] Service runs.", False),
    ("[Kestrel Inc. **has the team won**] Service runs.", False),
    ("[Kestrel Inc. **was the job late**] Service runs.", False),
    ("[Kestrel Inc. **were the servers slow**] Service runs.", False),
    ("[Kestrel Inc. **are the servers safe**] Service runs.", False),
    ("[Kestrel Inc. **is Acme's service safe**] Service runs.", False),
    ("[Kestrel Inc. **has the service failed**.] Service runs.", False),
    ("[Kestrel Inc. **is the service ready**.] Service runs.", False),
    ("[Kestrel Inc. **is the service ready.**] Service runs.", False),
    ("[Kestrel Inc. **_is the service ready_**.] Service runs.", False),
    ("[Kestrel Inc. **is Acme's service ready**.] Service runs.", False),
    ("[Kestrel Inc. **have the tests passed**.] Service runs.", False),
    ("[Kestrel Inc. **is the new service ready**] Service runs.", False),
    ("[Kestrel Inc. **has the service been stopped**] Service runs.", False),
    ("[Kestrel Inc. **is Acme's new service ready**] Service runs.", False),
    ("[Kestrel Inc. **does the service use HTTPS**] Service runs.", False),
    ("[Kestrel Inc. **does the service support version 2**] Service runs.", False),
    ("[Kestrel Inc. **does the service work (v2)**] Service runs.", False),
    ("[Kestrel Inc. **does the service work — verified**] Service runs.", False),
    ("[Kestrel Inc. **does the service work, today**] Service runs.", False),
    ("[Kestrel Inc. **does the service work on-call**] Service runs.", False),
    ("[Kestrel Inc. **does the Acme Corp work in 2026**] Service runs.", False),
    ("[Kestrel Inc. **is the service ready (v2)**] Service runs.", False),
    ("[Kestrel Inc. **is the service ready for QA**] Service runs.", False),
    # Multi-word/compound proper nouns, abbreviations, possessives + controls
    ("[Kestrel Inc. **does the Acme Corp work**] Service runs.", False),
    ("[Kestrel Inc. **does the US Team work**] Service runs.", False),
    ("[Kestrel Inc. **does the U.S. team work**] Service runs.", False),
    ("[Kestrel Inc. **does the new Acme Corp work**] Service runs.", False),
    ("[Kestrel Inc. **does the new Acme Inc. work**] Service runs.", False),
    ("[Kestrel Inc. **does the new U.S. team work**] Service runs.", False),
    ("[Kestrel Inc. **is the new Acme Corp.**] Service runs.", True),
    ("[Kestrel Inc. **does Acme Inc.'s service work**] Service runs.", False),
    ("[Kestrel Inc. **does U.S.'s service work**] Service runs.", False),
    ("[Kestrel Inc. **does U.S.'S service work**] Service runs.", False),
    ("[Kestrel Inc. **does Acme Inc.'service work**] Service runs.", True),
    ("[Kestrel Inc. **does Acme Inc.'s2 service work**] Service runs.", True),
    ("[Kestrel Inc. **does Acme Inc.'s,service work**] Service runs.", True),
    ("[Kestrel Inc. **does Acme Inc.work**] Service runs.", False),
    ("[Kestrel Inc. **does the Acme Corp** work] Service runs.", True),
    ("[Kestrel Inc. **is the Acme Corp ready**] Service runs.", False),
    ("[Kestrel Inc. **is the Acme Corp 2**] Service runs.", True),
    ("[Kestrel Inc. **is the Acme Corp, ready**] Service runs.", True),
    ("[Kestrel Inc. **is Acme's U.S. service ready**] Service runs.", False),
    ("[Kestrel Inc. **is Acme's U.S.** ready] Service runs.", True),
    ("[Kestrel Inc. **is Acme's Acme Inc. ready**] Service runs.", False),
    ("[Kestrel Inc. **is the team's vendor**.] Service runs.", True),
    ("[Kestrel Inc. **is the teams' vendor**.] Service runs.", True),
    ("[Kestrel Inc. **does the team's service work**] Service runs.", False),
    ("[Kestrel Inc. **does the Acme's service**] Service runs.", True),
    # Paired plain / verb-only nominal controls vs AD-2 §4.2 conservative boundary
    ("[Kestrel Inc. is the largest holding.] Service runs.", True),
    ("[Kestrel Inc. **is** the largest holding.] Service runs.", True),
    ("[Kestrel Inc. **is the largest holding**.] Service runs.", False),
    # R79 & R80 independent-sweep structural graph survivors
    ("**[]**[a] **denied the report**.", True),
    ("**[v]**[a] **denied the report**.", True),
    (":[a] **denied the report**.", True),
    ("[Kestrel Inc. **is Acme Corp's work**] Service runs.", True),
    ("[Kestrel Inc. **does Acme's work**] Service runs.", True),
    ("[Kestrel Inc. **does Acme's service** work] Service runs.", True),
    ("[Kestrel Inc. **does Acme's service aBc**] Service runs.", False),
    ("[Kestrel Inc. **does Acme's service Work**] Service runs.", True),
    ("[Kestrel Inc. **does the service x2**] Service runs.", False),
    ("[Kestrel Inc. **does** U.S. work] Service runs.", False),
    ("[Kestrel Inc. **is New York Corp work**] Service runs.", False),
    ("[Kestrel Inc. **is a service ready**] Service runs.", False),
    ("[Kestrel Inc. **is their service ready**] Service runs.", False),
    ("[Kestrel Inc. **is an item ready**] Service runs.", False),
    ("[Kestrel Inc. **does the, service work**] Service runs.", True),
    ("[Kestrel Inc. **does their team, work**] Service runs.", True),
    ("[Kestrel Inc. **does,Acme work**] Service runs.", True),
    ("[Kestrel Inc. **does acme work**] Service runs.", True),
    ("[Kestrel Inc. **does the,service work**] Service runs.", True),
    # R82 numeric/decimal/v2.1 subject components (closes all 12 R81 VGATE false merges + controls)
    ("[Kestrel Inc. **does the version 2 release work**] Service runs.", False),
    ("[Kestrel Inc. **is the Windows 11 service ready**] Service runs.", False),
    ("[Kestrel Inc. **does Acme's version 2 release work**] Service runs.", False),
    ("[Kestrel Inc. **does Acme\u2019s version 2 release work**] Service runs.", False),
    ("[Kestrel Inc. **does the service 2FA work**] Service runs.", False),
    ("[Kestrel Inc. **is the model 3 ready**] Service runs.", False),
    ("[Kestrel Inc. **does the new 2026 service work**] Service runs.", False),
    ("[Kestrel Inc. **does the team 2FA work**] Service runs.", False),
    ("[Kestrel Inc. **does the version 2 release work.**] Service runs.", False),
    ("[Kestrel Inc. **does the tier 1 service work**] Service runs.", False),
    ("[Kestrel Inc. **does the version 2 work**] Service runs.", False),
    ("[Kestrel Inc. **does the service 2 work**] Service runs.", False),
    ("[Kestrel Inc. **does the version 2.1 release work**] Service runs.", False),
    ("[Kestrel Inc. **is the TLS 1.3 service ready**] Service runs.", False),
    ("[Kestrel Inc. **does the Python 3.12.1 service work**] Service runs.", False),
    ("[Kestrel Inc. **does the 2.1 release work**] Service runs.", False),
    ("[Kestrel Inc. **does the v2.1 release work**] Service runs.", False),
    ("[Kestrel Inc. **is V2.1 ready**] Service runs.", False),
    ("[Kestrel Inc. **does Acme's 2.1 release work**] Service runs.", False),
    ("[Kestrel Inc. **does Acme's v2.1 release work**] Service runs.", False),
    ("[Kestrel Inc. **is Windows 11 ready**] Service runs.", False),
    ("[Kestrel Inc. **is Windows 11 Pro ready**] Service runs.", False),
    ("[Kestrel Inc. **is Windows 11's service ready**] Service runs.", False),
    ("[Kestrel Inc. **is Windows 11.2's service ready**] Service runs.", False),
    ("[Kestrel Inc. **is Windows 11's vendor.**] Service runs.", True),
    ("[Kestrel Inc. **is Windows 11.2's vendor.**] Service runs.", True),
    ("[Kestrel Inc. **is the Windows 11**] Service runs.", True),
    ("[Kestrel Inc. **is the version 2.1**] Service runs.", True),
    ("[Kestrel Inc. **is the v2.1**] Service runs.", True),
    ("[Kestrel Inc. **is the version 2.1a**] Service runs.", True),
    ("[Kestrel Inc. **does the version 2.work release**] Service runs.", True),
    ("[Kestrel Inc. **does the version 2,1 release work**] Service runs.", True),
    ("[Kestrel Inc. **does the version 2** work] Service runs.", True),
    ("[Kestrel Inc. **does Acme.2 work**] Service runs.", True),
    ("[Kestrel Inc. **is** Acme 2. Service runs.] Service runs.", True),
    ("[Kestrel Inc. **is** Acme 2.1 ready.] Service runs.", False),
    ("[Kestrel Inc. **is** 10 times faster.] Service runs.", True),
    ("[Kestrel Inc. **is 10 times faster**.] Service runs.", True),
    ("[Kestrel (v2) **does** Acme \u4e2d] Service runs.", True),
    ("[Kestrel Inc. **does Acme's service \u4e2d**] Service runs.", True),
    # R81 independent-sweep non-Unicode graph survivors (S050/S051, S062, S076, S082, S084)
    ("[Kestrel Inc. **does Acme Inc.'s service**] Service runs.", True),
    ("[Kestrel Inc. **does Acme U.S. work**] Service runs.", False),
    ("[Kestrel Inc. **does Acme's Acme.work**] Service runs.", True),
    ("[Kestrel Inc. **does the new Acme Inc.work**] Service runs.", False),
    ("[Kestrel Inc. **does the service,work**] Service runs.", True),
    # R83 unified possessive loop (closes R82 P2 decimal/numeric possessives + paired controls + loop-2 witnesses)
    ("[Kestrel Inc. **is the v2.1's vendor**.] Service runs.", True),
    ("[Kestrel Inc. **is the 2.1's vendor**.] Service runs.", True),
    ("[Kestrel Inc. **is the 2.1.3's vendor**.] Service runs.", True),
    ("[Kestrel Inc. **is the v2.1\u2019s vendor**.] Service runs.", True),
    ("[Kestrel Inc. **is the V2.1's vendor**.] Service runs.", True),
    ("[Kestrel Inc. **is the v2's vendor**.] Service runs.", True),
    ("[Kestrel Inc. **is the 2's vendor**.] Service runs.", True),
    ("[Kestrel Inc. **is the version 2's vendor**.] Service runs.", True),
    ("[Kestrel Inc. **is the model 3's vendor**.] Service runs.", True),
    ("[Kestrel Inc. **is the Model 3's vendor**.] Service runs.", True),
    ("[Kestrel Inc. **is the version 2.1's vendor**.] Service runs.", True),
    ("[Kestrel Inc. **is the new Acme Inc.'s vendor**.] Service runs.", True),
    ("[Kestrel Inc. **is the 1990s' vendor**.] Service runs.", True),
    ("[Kestrel Inc. **is the v2.1's service ready**.] Service runs.", False),
    ("[Kestrel Inc. **is the 2.1's service ready**.] Service runs.", False),
    ("[Kestrel Inc. **is the 2.1.3's service ready**.] Service runs.", False),
    ("[Kestrel Inc. **is the version 2's service ready**.] Service runs.", False),
    ("[Kestrel Inc. **is the model 3's service ready**.] Service runs.", False),
    ("[Kestrel Inc. **is the new Acme Inc.'s service ready**.] Service runs.", False),
    ("[Kestrel Inc. **is the 1990s' service ready**.] Service runs.", False),
    ("[Kestrel Inc. **is the v2.1's** vendor.] Service runs.", True),
    ("[Kestrel Inc. **is the team's 2.1**] Service runs.", True),
    ("[Kestrel Inc. **is the team's 2.1 release**] Service runs.", False),
    ("[Kestrel Inc. **does the inc. work**] Service runs.", True),
    ("[Kestrel Inc. **does Acme x2**] Service runs.", False),
    ("[Kestrel Inc. **does Acme's service x**] Service runs.", False),
    ("[Kestrel Inc. **does Acme's service x2**] Service runs.", False),
    ("[Kestrel Inc. **does Acme's service 2FA work**] Service runs.", False),
    ("[Kestrel Inc. **does Acme's new Acme Corp work**] Service runs.", False),
    ("[Kestrel Inc. **does Acme's new Acme Inc. work**] Service runs.", False),
    ("[Kestrel Inc. **does Acme's new Acme Inc.work**] Service runs.", False),
    ("[Kestrel Inc. **does Acme's service,work**] Service runs.", True),
    ("[Kestrel Inc. **does Acme's version 2.1 release work**] Service runs.", False),
])
def test_r23_option_or_qualification(claim, eligible):
    assert mc._assertion_eligible(claim) is eligible
    point = {"content": claim, "point_kind": "statement", "context": None, "status": "live"}
    proposal = mc._classify_reconciliation_pair(point, point, shared_anchor_names=set())
    verdict = mc._confirm_reconciliation_verdict(
        proposal, point, point, shared_anchor_names=set(),
    )
    assert verdict["verdict"] == ("duplicate" if eligible else "abstain")
    assert verdict["confirmed"] is eligible


@pytest.mark.parametrize(("claim", "eligible"), [
    ("Service runs with --draft enabled.", True),
    ("Service runs with --draft-mode enabled.", True),
    ("--draft: Service runs.", True),
    ('CLI: --mode="fast": Service runs.', True),
    ("Service runs with\t--draft\nenabled.", True),
    ("3 are online.", True),
    ("Service runs with `--draft` enabled.", True),
    ("Service runs with “--draft” enabled — verified.", True),
    ("[Kestrel Inc. **is the v2.1's** vendor.] Service runs.", True),
    ("[Kestrel Inc. **does Acme's service,work**] Service runs.", True),
    ("1 *is*.", True),
    ("X In ca\u200bse\u200by.", False),
    ("--verbose: Rejected: Service runs.", False),
    ("--draft: **Rejected**: Service runs.", False),
    ('--mode="fast": Given funding: Service runs.', False),
    ("Kestrel // Team provided 10 seats.", False),
    ("Kestrel % Is Kestrel active.", False),
    ("Kestrel % Given funding, Service runs.", False),
    ("Fund A takes 60% -- not confirmed.", False),
    ("[Kestrel Inc. **is the v2.1's service ready**.] Service runs.", False),
    ("[Kestrel Inc. **does Acme's new Acme Corp work**] Service runs.", False),
    ("[Kestrel Inc. **does Acme's version 2.1 release work**] Service runs.", False),
    ("Kestrel keeps [a](<docs\n~~old~~>) today.", False),
    ('Kestrel uses [plan](docs\\\r\n"~~old~~ plan") today.', False),
    ("Service runs. (Rejected)\u200b.", False),
])
def test_r23_option_or_qualification_graph_e2e(graph, claim, eligible):
    ids = [_add_point(graph, claim, source) for source in (SRC_A, SRC_B)]
    result = run_retrospective_reconciliation(graph)
    assert [a["verdict"] for a in result["assessments"]] == ["duplicate" if eligible else "abstain"]
    assert result["duplicates_folded"] == int(eligible)
    assert sum(_review_state(graph, pid)[0] == "merge" for pid in ids) == int(eligible)
    assert mc._assertion_eligible(claim) is eligible


@pytest.mark.parametrize(("left", "right"), [
    ("Café is active.", "Cafe\u0301 is active."),
    ("Cafe\u0301 is active.", "Café is active."),
    ("Cañ is active.", "Can\u0303 is active."),
    ("Can\u0303 is active.", "Cañ is active."),
    ("Cañ is up.", "Can\u0303 is up."),
    ("Kestrel operates in Casé.", "Kestrel operates in Case\u0301."),
    ("Kestrel operates in Case\u0301.", "Kestrel operates in Casé."),
])
def test_r39_mixed_nfc_nfd_duplicate_folds(graph, left, right):
    ids = [_add_point(graph, left, SRC_A), _add_point(graph, right, SRC_B)]
    result = run_retrospective_reconciliation(graph)
    assert result["candidate_pairs"] == 1
    assert [a["verdict"] for a in result["assessments"]] == ["duplicate"]
    assert [a["band"] for a in result["assessments"]] == ["identity"]
    assert result["duplicates_folded"] == 1
    assert sum(_review_state(graph, pid)[0] == "merge" for pid in ids) == 1


@pytest.mark.parametrize(("left", "right"), [
    ("Café is not ok.", "Cafe\u0301 is ok."),
    ("Café is not open.", "Cafe\u0301 is open."),
])
def test_r39_mixed_nfc_nfd_contradiction(graph, left, right):
    ids = [_add_point(graph, left, SRC_A), _add_point(graph, right, SRC_B)]
    result = run_retrospective_reconciliation(graph)
    assert result["candidate_pairs"] == 1
    assert [a["verdict"] for a in result["assessments"]] == ["contradiction"]
    assert [a["band"] for a in result["assessments"]] == ["stated_opposition"]
    assert bool(_nand_pairs(graph, ids)) is True


def test_r23_option_tokens():
    options = "--draft-mode enables --maybe2 --draft=true --draft-v2 --allow-preview-draft"
    assert mc._CLI_OPTION_RE.findall(options) == [
        "--draft-mode", "--maybe2", "--draft", "--draft-v2", "--allow-preview-draft",
    ]
    assert mc._CLI_OPTION_RE.sub("cliopt", "--draft=true --draft=draft") == "cliopt=true cliopt=draft"
    assert mc._CLI_OPTION_RE.findall("a -- b --- c --draft") == ["--draft"]
    assert not mc._CLI_OPTION_RE.search("60%--idea -draft ---draft --draft- --draft--idea")
    assert mc._assertion_eligible("a\t--draft")
    assert mc._assertion_words("Won't enable preview") == ["will", "enable", "preview"]
    assert mc._assertion_words("don't2 enable preview") == ["don", "t2", "enable", "preview"]
    assert mc._declarative_body("1.5 seconds is fast.") == "1.5 seconds is fast."
    assert mc._declarative_body("-- Service runs.") == "Service runs."
    assert mc._declarative_body("-- Draft: Service runs.") == ""
    assert mc._scan_frames("a b c d — is Kestrel: active.") == "active."
    assert mc._scan_frames("a b c d — Is Kestrel: active.") is None
    assert list(mc._iter_lex_tokens("हिन्दी\u200c…")) == ["हिन्दी"]
    assert list(mc._iter_lex_tokens("हिन्\u200c\u200dदी")) == ["हिन्\u200c\u200dदी"]
    assert mc._is_lex_token("हिन्दी\u200c", 0, len("हिन्दी\u200c")) is False
    assert mc._scan_label("a: b: c", 0, 7, is_frame=True) == (False, 1)
    assert mc._span_disqualifies("a: draft", 3, 8, is_frame=True, safe_from={(8, True): 1}) is True
    assert mc._span_disqualifies("a: draft", 0, 8, is_frame=True, safe_from={(8, True): 20}) is True
    safe_from: dict[tuple[int, bool], int] = {}
    assert mc._span_disqualifies("a: ok", 0, 5, is_frame=True, safe_from=safe_from) is False
    assert safe_from == {(5, True): 1}
    assert mc._declarative_body("Service runs. (we don’t).") == ""
    assert list(mc._iter_lex_tokens("हिन्\u200c\u200d\u200cदी")) == ["हिन्\u200c\u200d\u200cदी"]
    dec_assign = mc._ASSIGN_TOKEN.match("mode=fast:1.2. is Kestrel active.")
    assert dec_assign and dec_assign[0] == "mode=fast"
    for cp in (
        0x034F, 0x115F, 0x1160, 0x17B4, 0x17B5, 0x180B, 0x180C, 0x180D, 0x180F,
        0x2065, 0x3164, 0xFE00, 0xFE0E, 0xFE0F, 0xFFA0, 0xFFF0, 0xFFF8,
        0xE0000, 0xE0080, 0xE0100, 0xE01EF, 0xE01F0, 0xE0FFF,
    ):
        assert not mc._assertion_eligible(f"Option{chr(cp)}: Service runs.")
        assert not mc._assertion_eligible(f"Op{chr(cp)}tion: Service runs.")
    for cp in (0x0301, 0x034E, 0x0350, 0x17B6, 0xFE20):
        assert mc._is_lex_token(f"a{chr(cp)}", 0, 2)
    assert not mc._assertion_eligible("Kestrel keeps [x](a\x00`) ~~old~~ ` today.")
    assert mc._qualified_tail("Service runs (Rejected)：") is True
    assert mc._qualified_tail('[Service runs **denied the report** "]".') is True
    peel_cache: dict[tuple[object, ...], object] = {}
    mc._peel_wrapped_span("_a''=' a'````_ ", 0, _cache=peel_cache)
    assert mc._peel_wrapped_span("_a''=' a'````_ ", 5, _cache=peel_cache) is None
    bracket_cache: dict[tuple[object, ...], object] = {}
    mc._peel_wrapped_span("( a )", 0, _cache=bracket_cache)
    assert mc._peel_wrapped_span("( a )", 0, _cache=bracket_cache) == (1, 4, 5)
    for txt, idxs, expected in (
        ("`[ ]", (0, 1), (2, 3, 4)),
        ('*s *"*"', (0, 3), (4, 5, 6)),
        ('[\'`\' "x""', (0, 2, 5), (6, 7, 8)),
        ("'2 'x", (0,), None),
        ("['[ '", (0, 2), None),
        ("*'*'\"*", (2, 0), (1, 2, 3)),
        ('"**z" ~ "****w" ~ "***y" ~ a** b****', (19, 9, 1), (3, 28, 30)),
        ('"*x" "**x" "a**" a* a**', (1, 6), (8, 21, 23)),
        ('"_____x" "_____x" "__x" "____x" "______x" ~ a___ a__ a__ "', (25, 1, 19), (21, 45, 47)),
        ("[*x'**]", (1, 0), None),
        ("***[]*a***", (1, 0), None),
        ("_*=**'*", (0, 3), None),
        ("[***'****a*]", (5, 0), (1, 11, 12)),
        ('"___x" "_x" ~ "__x" a_ ', (15, 1, 8), (9, 21, 22)),
        ('"*z" ~ "***w" ~ "**y" ~ a* b***', (17, 8, 1), (2, 25, 26)),
        ('***"""***" ()**', (6, 0), (3, 6, 9)),
        ('_"___" """__" a_ ()()__', (10, 2, 0), (1, 15, 16)),
        ('~~~~~~~~" """""""~~~~~~~" []~ [][]~~~~~~', (1, 0, 17), None),
        ('______"_____" "__"[]()_ a_____', (0, 2, 7), (12, 25, 30)),
        ('_"_" "_" []()_', (6, 2, 0), (1, 13, 14)),
        ('[*****x"**""*****', (0, 2, 4), (6, 8, 10)),
        ('*a ***a **"****"***"***', (0, 4), (6, 13, 15)),
        ('[*"****x**""*****"******', (0, 3), None),
    ):
        rcache: dict[tuple[object, ...], object] = {}
        last = None
        for idx in idxs:
            last = mc._peel_wrapped_span(txt, idx, _cache=rcache)
            assert last == mc._peel_wrapped_span(txt, idx)
        assert last == expected
    for txt, idxs in (
        ('_a]a[_****"[~[[] \'*"', tuple(range(14))),
        ('`a=]**"( "[\'***")`_', tuple(range(8))),
        ('**__**~*)(_)_***\'"*_', (19, 18, 17, 16, 15, 14)),
        ('**~_=_"~~~`_a)(]', (0, 1, 2)),
        ('(`( *"\'**"=(a`a"~**', tuple(range(10))),
        ("__a=' _a__``\"", tuple(range(10))),
    ):
        rcache = {}
        for idx in idxs:
            assert mc._peel_wrapped_span(txt, idx, _cache=rcache) == mc._peel_wrapped_span(txt, idx)
    mixed_cache: dict[tuple[object, ...], object] = {}
    mixed_txt = '____"___x__x" =_"____"____'
    mixed_last = None
    for idx, allow_quotes in ((10, False), (9, True), (0, False)):
        mixed_last = mc._peel_wrapped_span(
            mixed_txt, idx, _allow_quotes=allow_quotes, _cache=mixed_cache,
        )
        assert mixed_last == mc._peel_wrapped_span(mixed_txt, idx, _allow_quotes=allow_quotes)
    assert mixed_last == (4, 22, 26)
    s129_cache: dict[tuple[object, ...], object] = {}
    s129_txt = '"**z" ~ "****w" ~ "***y" ~ a** b****'
    s129_last = None
    for idx, allow_quotes in ((19, True), (9, True), (9, False)):
        s129_last = mc._peel_wrapped_span(
            s129_txt, idx, _allow_quotes=allow_quotes, _cache=s129_cache,
        )
        assert s129_last == mc._peel_wrapped_span(
            s129_txt, idx, _allow_quotes=allow_quotes,
        )
    assert s129_last is None
    assert mc._skip_subject_dot("2.", 0, 1, "2", 2) == 1
    assert mc._scan_frames("Service runs very fast — (Rejected).") is None


def test_deep_nested_trailing_tags_exceeding_recursion_limit(graph, tmp_path):
    depth = sys.getrecursionlimit() + 100
    half = depth // 2
    claim = "Service runs — " + "*[v] _[v] " * half + "[v]" + "_*" * half + "."
    assert mc._declarative_body(claim) == "Service runs"
    assert mc._assertion_eligible(claim) is True
    ids = [_add_point(graph, claim, source) for source in (SRC_A, SRC_B)]
    result = run_retrospective_reconciliation(graph)
    assert [a["verdict"] for a in result["assessments"]] == ["duplicate"]
    assert result["duplicates_folded"] == 1
    assert sum(_review_state(graph, pid)[0] == "merge" for pid in ids) == 1
    for chars in ("*_`", "*`_", "**_", "*~_"):
        op = (chars * depth)[:depth]
        deep_claim = "Service runs — " + "".join(ch + "[v] " for ch in op) + "[v]" + op[::-1] + "."
        assert mc._declarative_body(deep_claim) == "Service runs"
        assert mc._assertion_eligible(deep_claim) is True
    for name, inner, body, eligible in (
        ("nested_neutral", "[v]", "Service runs", True),
        ("nested_disq", "[v] (is Acme ready)", "", False),
    ):
        nested = "Service runs — " + "(" * depth + inner + ")" * depth + "."
        assert mc._declarative_body(nested) == body
        assert mc._assertion_eligible(nested) is eligible
        sub_sdk = _open_sdk(tmp_path, f"t17490_deep_{name}")
        try:
            for url in (SRC_A, SRC_B):
                sub_sdk.register_source(url, "document")
            n_ids = [_add_point(sub_sdk, nested, source) for source in (SRC_A, SRC_B)]
            n_res = run_retrospective_reconciliation(sub_sdk)
            assert [a["verdict"] for a in n_res["assessments"]] == [
                "duplicate" if eligible else "abstain"
            ]
            assert n_res["duplicates_folded"] == int(eligible)
            assert sum(_review_state(sub_sdk, pid)[0] == "merge" for pid in n_ids) == int(eligible)
        finally:
            sub_sdk.close()


@pytest.mark.parametrize("claim", [
    "Fund A takes 60% — verified (Q4), not confirmed.",
    "Fund A takes 60% — confirmed (Q4), Given funding.",
    "Fund A takes 60% — confirmed (Q4), idea.",
    "Fund A takes 60% — idea — verified.",
])
def test_r23_dash_before_wrapped_comment(claim):
    assert mc._qualified_tail(claim) is True
    assert mc._assertion_eligible(claim) is False


@pytest.mark.parametrize("promote_first", [False, True])
def test_r23_promotion_either_side_of_delete(graph, tmp_path, promote_first):
    from tortoise.log import EventLog
    from tortoise.projection import fold

    point = {"id": "p", "content": LIMIT, "pointKind": "decision"}
    add = {"type": "PointAdded", "point": point}
    promote = {"type": "PointPromoted", "point": {**point, "status": "live", "reviewed": True}}
    delete = {"type": "EntityMutated", "op": "delete", "label": "Point", "id": "p"}
    records = [add, promote, delete, add] if promote_first else [add, delete, promote, add]
    events = tmp_path / "events"
    events.mkdir()
    journal = events / "promotion.jsonl"
    journal.write_text("".join(json.dumps(event) + "\n" for event in records))
    expected = (None, None, None if promote_first else True)
    if promote_first:
        index = fold(records)
        assert "p" in index
        assert tuple(index["p"].get(k) for k in ("dedup_reviewed", "dedup_target_id", "reviewed")) == expected
    proj = graph._get_proj()
    proj.rebuild(EventLog(str(journal)), confirm_destructive=True)
    assert _review_state(graph, "p") == expected
    proj.rebuild_all(str(events), confirm_destructive=True)
    assert _review_state(graph, "p") == expected


def _set_status_only(graph, ids, status):
    mc._graph_query(
        graph._get_proj().g, "MATCH (p:Point) WHERE p.id IN $ids SET p.status=$status",
        {"ids": ids, "status": status},
    )


def test_forced_rescan_resumes_after_the_last_processed_point(graph):
    proj = graph._get_proj()
    for day, pid in enumerate("abc", 1):
        _posting_points(graph, [pid], LIMIT, SRC_A, f"2090-01-0{day}")
    assert run_retrospective_reconciliation(graph)["dirty_points"] == 3
    original = mc._read_reconciliation_watermark(proj)
    assert original and (original["updated_at"], original["last_id"]) == ("2090-01-03", "c")

    capped = run_retrospective_reconciliation(
        graph, force_full=True, budget=ConsolidationBudget(max_reconciliation_points=1),
    )
    assert capped["mode"] == "full" and capped["dirty_points"] == 1 and capped["dirty_points_truncated"]
    saved = mc._read_reconciliation_watermark(proj)
    assert saved and (saved["updated_at"], saved["last_id"]) == ("2090-01-01", "a")
    resumed = run_retrospective_reconciliation(graph)
    assert (resumed["mode"], resumed["dirty_points"]) == ("incremental", 2)
    final = mc._read_reconciliation_watermark(proj)
    assert final and (final["updated_at"], final["last_id"]) == ("2090-01-03", "c")


def test_empty_forced_rescan_resets_stale_cursor(graph):
    proj = graph._get_proj()
    mc._write_reconciliation_watermark(proj, updated_at="2090-01-03", last_id="c", last_run_at="2090-01-04")
    assert run_retrospective_reconciliation(graph, force_full=True)["dirty_points"] == 0
    saved = mc._read_reconciliation_watermark(proj)
    assert saved and (saved["updated_at"], saved["last_id"]) == ("", "")


@pytest.mark.parametrize("promoted", [False, True])
def test_folded_draft_leaves_watermark_immediately(graph, promoted):
    proj = graph._get_proj()
    survivor = _add_point(graph, LIMIT, SRC_A, confidence=0.9)
    incoming = _add_point(graph, LIMIT, SRC_B)
    _set_status_only(graph, [incoming], "draft")
    if promoted:
        # The incoming Point is beyond this page's budget but can still be folded.
        mc._graph_query(proj.g, "MATCH (p:Point {id:$id}) SET p.updatedAt='2090-01-01'", {"id": incoming})
        _set_status_only(graph, [survivor], "draft")
        assert run_retrospective_reconciliation(graph)["duplicates_folded"] == 0
        _set_status_only(graph, [survivor, incoming], "live")
    result = run_retrospective_reconciliation(
        graph, budget=ConsolidationBudget(max_reconciliation_points=1) if promoted else None,
    )
    assert result["dirty_points_truncated"] is promoted
    assert result["duplicates_folded"] == 1
    assert _review_state(graph, incoming) == ("merge", survivor, True)
    saved = mc._read_reconciliation_watermark(proj)
    assert saved and saved["draft_ids"] == []
    assert run_retrospective_reconciliation(graph)["dirty_points"] == 0
    assert mc._read_reconciliation_watermark(proj) == saved


def test_unwritten_fold_keeps_draft_in_watermark(graph):
    proj = graph._get_proj()
    survivor = _add_point(graph, LIMIT, SRC_A)
    incoming = _add_point(graph, LIMIT, SRC_B)
    _set_status_only(graph, [incoming], "draft")
    shared = "https://docs.test/shared"
    graph.register_source(shared, "document")
    mc._graph_query(proj.g, "MATCH (s:Source {url:$url}), (p:Point) WHERE p.id IN $ids "
                    "CREATE (p)-[:extractedFrom {sourceVersion:p.id}]->(s)",
                    {"url": shared, "ids": [survivor, incoming]})
    result = run_retrospective_reconciliation(graph)
    assert [a["action"] for a in result["assessments"]] == ["incompatible_source_reads"]
    assert [(f["folded_id"], f["written"]) for f in result["folds"]] == [(incoming, False)]
    saved = mc._read_reconciliation_watermark(proj)
    assert saved and saved["draft_ids"] == [incoming]


def test_completed_draft_scan_detects_status_only_promotion(graph):
    ids = sorted(_add_point(graph, LIMIT, source) for source in (SRC_A, SRC_B))
    _set_status_only(graph, ids, "draft")
    first = run_retrospective_reconciliation(graph)
    assert first["duplicates_folded"] == 0 and first["candidate_pairs"] == 1
    assert mc._read_reconciliation_watermark(graph._get_proj()) is not None

    _set_status_only(graph, ids[:1], "live")
    second = run_retrospective_reconciliation(graph)
    assert (second["mode"], second["dirty_points"], second["duplicates_folded"]) == ("incremental", 1, 1)
    assert _review_state(graph, ids[1]) == ("merge", ids[0], True)
    third = run_retrospective_reconciliation(graph)
    assert (third["dirty_points"], third["candidate_pairs"], third["duplicates_folded"]) == (0, 0, 0)


@pytest.mark.parametrize("later", ["2090-01-01", "2090-01-02"])
def test_promotion_preserves_timestamp_and_id_cursor(graph, later):
    proj = graph._get_proj()
    _posting_points(graph, ["a"], LIMIT, SRC_A, "2090-01-01")
    _posting_points(graph, ["c"], "Other notes.", SRC_B, later)
    _set_status_only(graph, ["a"], "draft")
    run_retrospective_reconciliation(graph)
    _set_status_only(graph, ["a"], "live")
    assert run_retrospective_reconciliation(graph)["dirty_points"] == 1
    saved = mc._read_reconciliation_watermark(proj)
    assert saved and (saved["updated_at"], saved["last_id"], saved.get("draft_ids")) == (later, "c", [])
    assert run_retrospective_reconciliation(graph)["dirty_points"] == 0
    assert mc._read_reconciliation_watermark(proj) == saved


def test_capped_promotions_keep_unprocessed_drafts(graph):
    proj = graph._get_proj()
    _posting_points(graph, ["b", "a"], LIMIT, SRC_A, "2090-01-01")
    _set_status_only(graph, ["b", "a"], "draft")
    run_retrospective_reconciliation(graph)
    _set_status_only(graph, ["a", "b"], "live")
    budget = ConsolidationBudget(max_reconciliation_points=1)
    for remaining in (["b"], []):
        result = run_retrospective_reconciliation(graph, budget=budget)
        assert (result["dirty_points"], result["dirty_points_truncated"]) == (1, bool(remaining))
        saved = mc._read_reconciliation_watermark(proj)
        assert saved and saved.get("draft_ids") == remaining
    assert run_retrospective_reconciliation(graph)["dirty_points"] == 0


def test_promotion_and_newer_edits_share_one_incremental_cursor(graph):
    proj = graph._get_proj()
    _posting_points(graph, ["a", "b"], LIMIT, SRC_A, "2090-01-01")
    _set_status_only(graph, ["a", "b"], "draft")
    run_retrospective_reconciliation(graph)
    before = mc._read_reconciliation_watermark(proj)
    assert before and before.get("draft_ids") == ["a", "b"]
    _set_status_only(graph, ["a"], "live")
    _posting_points(graph, ["c"], "Other notes.", SRC_B, "2090-01-02")
    assert run_retrospective_reconciliation(graph, dry_run=True)["dirty_points"] == 2
    assert mc._read_reconciliation_watermark(proj) == before
    assert run_retrospective_reconciliation(graph)["dirty_points"] == 2
    saved = mc._read_reconciliation_watermark(proj)
    assert saved and saved.get("draft_ids") == ["b"]
    assert (saved["updated_at"], saved["last_id"]) == ("2090-01-02", "c")
    # A normal edit must still advance the cursor when the draft set is unchanged.
    _posting_points(graph, ["d"], "Release schedule.", SRC_B, "2090-01-02")
    assert run_retrospective_reconciliation(graph)["dirty_points"] == 1
    assert run_retrospective_reconciliation(graph)["dirty_points"] == 0


def test_idle_scan_remembers_demotion_before_promotion(graph):
    proj = graph._get_proj()
    a = _add_point(graph, LIMIT, SRC_A)
    mc._graph_query(proj.g, "MATCH (p:Point {id:$id}) SET p.updatedAt='2090-01-02'", {"id": a})
    run_retrospective_reconciliation(graph)
    initial = mc._read_reconciliation_watermark(proj)
    assert initial and initial.get("draft_ids") == []
    _set_status_only(graph, [a], "draft")
    assert run_retrospective_reconciliation(graph)["dirty_points"] == 0
    saved = mc._read_reconciliation_watermark(proj)
    assert saved and saved.get("draft_ids") == [a]
    assert (saved["updated_at"], saved["last_id"]) == ("2090-01-02", a)

    # The older draft is outside the cursor. Only the promotion can trigger the fold.
    b = _add_point(graph, LIMIT, SRC_B)
    _set_status_only(graph, [b], "draft")
    _set_status_only(graph, [a], "live")
    result = run_retrospective_reconciliation(graph)
    assert (result["dirty_points"], result["duplicates_folded"]) == (1, 1)
    assert _review_state(graph, b) == ("merge", a, True)


def test_parser_linear_work_across_adversarial_families(monkeypatch):
    class _CountingPattern:
        def __init__(self, pat):
            self._pat = pat
            self.steps = 0

        def match(self, *args, **kwargs):
            m = self._pat.match(*args, **kwargs)
            self.steps += (len(m[0]) + 1) if m else 1
            return m

        def fullmatch(self, *args, **kwargs):
            m = self._pat.fullmatch(*args, **kwargs)
            self.steps += (len(m[0]) + 1) if m else 1
            return m

        def search(self, *args, **kwargs):
            m = self._pat.search(*args, **kwargs)
            self.steps += (len(m[0]) + 1) if m else 1
            return m

        def finditer(self, *args, **kwargs):
            for m in self._pat.finditer(*args, **kwargs):
                self.steps += len(m[0]) + 1
                yield m

        def findall(self, *args, **kwargs):
            res = self._pat.findall(*args, **kwargs)
            self.steps += sum(len(x) + 1 for x in res) + 1
            return res

        def split(self, *args, **kwargs):
            res = self._pat.split(*args, **kwargs)
            self.steps += sum(len(x) + 1 for x in res) + 1
            return res

    wrappers = {
        name: _CountingPattern(getattr(mc, name))
        for name in (
            "_DELIMITER", "_ASSIGN_TOKEN", "_ASSIGN_UNQUOTED",
            "_HYPHEN_ASSIGN", "_HYPHEN_ASSIGN_UNQUOTED", "_WORD_TOKEN",
            "_WORD_TOKEN_SEP", "_LIST_MARKER",
            "_FRAME_SEPARATOR", "_FRAME_COLON_RE", "_DASH", "_LEX_TOKEN_RE", "_ASSERTION_WORD_RE", "_CONTRACTION_RE",
            "_CONDITIONAL_PHRASE_RE",
            "_CONDITIONAL_OBF_RE",
            "_INTRA_EMPH_TOKEN_RE",
            "_SHY_PROVIDE_RE",
            "_BACKTICK_RUN_RE",
            "_INITIALISM_RE",
            "_CM_SCAN_TOKEN_RE",
            "_CM_HTML_TAG_RE",
            "_CM_AUTOLINK_RE",
            "_CM_FENCE_RE",
            "_CM_ATX_RE",
            "_CM_SETEXT_RE",
            "_CM_HR_RE",
            "_CM_LIST_MARKER_RE",
            "_CM_HTML_BLOCK_RE",
            "_CM_HTML_TYPE1_END_RE",
            "_TAIL_WORD_RE",
        )
    }
    for name, wrapper in wrappers.items():
        monkeypatch.setattr(mc, name, wrapper)

    def measure(fn, text):
        for wrapper in wrappers.values():
            wrapper.steps = 0
        fn(text)
        return sum(wrapper.steps for wrapper in wrappers.values())

    def count_lines(fn, text):
        target = mc.__file__
        lines = 0

        def tracer(frame, event, _arg):
            nonlocal lines
            if event == "line" and frame.f_code.co_filename == target:
                lines += 1
            return tracer

        prev = sys.gettrace()
        sys.settrace(tracer)
        try:
            fn(text)
        finally:
            sys.settrace(prev)
        return lines

    mc._assertion_eligible("a")
    # Small-n guard catches exponential regression if seen-state memoization breaks.
    s6 = count_lines(mc._assertion_eligible, 'a="a: " (ok) ' * 6)
    s12 = count_lines(mc._assertion_eligible, 'a="a: " (ok) ' * 12)
    assert s12 <= 2.5 * s6, f"seen-state exponential growth: {s6} -> {s12}"
    def vary_widths(n, fmt, *, dec=False, tail=None):
        k = math.isqrt(2 * n)
        widths = range(k, 0, -1) if dec else range(1, k + 1)
        left = "".join('"' + "*" * i + 'x" ' for i in widths)
        suf = ("~ " * (2 * n)) if tail is None else tail(k, n)
        return fmt.format(left + suf)

    def crossed_widths(n, fmt):
        k = math.isqrt(2 * n)
        left = "".join('"' + "*" * i + 'x" ' for i in range(k, 0, -1))
        right = "".join("a" + "*" * i + " " for i in range(1, k + 1))
        return fmt.format(left + "~ " * (2 * n) + right)

    def asc_under(n, fmt):
        widths = range(1, math.isqrt(2 * n) + 1)
        left = "".join('"' + "_" * i + 'x" ' for i in widths)
        right = "".join("x" + "_" * i + "~ " for i in widths)
        return fmt.format(left + right)

    def desc_star(n, fmt):
        k = math.isqrt(2 * n)
        left = "".join('"' + "*" * i + 'x" ' for i in range(k, 0, -1))
        right = "".join("x" + "*" * i + " " for i in range(1, k + 1))
        return fmt.format(left + right)

    families = [
        ('"a ', lambda n: '"a ' * n),
        ("deep-parens", lambda n: "(" * n + "a" + ")" * n),
        ("(--mode=' ", lambda n: "(--mode=' " * n),
        ("(--mode=' +)", lambda n: "(--mode=' " * n + ")"),
        ("**a ", lambda n: "**a " * n),
        ("cliopt='a: ", lambda n: "cliopt='a: " * n),
        (",+;ok", lambda n: ", " + "; ok" * n),
        ("(ok), a; ", lambda n: "(ok), a; " * n),
        ("--mode=fast:", lambda n: "--mode=fast:" * n),
        ("(a)-b: ", lambda n: "(a)-b: " * n),
        ("[ok]-test: ", lambda n: "[ok]-test: " * n),
        ('a="a: b" (ok) ', lambda n: 'a="a: b" (ok) ' * n),
        ("(a)-b: x ", lambda n: "(a)-b: x " * n),
        ('a="a: " (ok) ', lambda n: 'a="a: " (ok) ' * n),
        ("a=b ", lambda n: "a=b " * n),
        ('a="a: (ok) " ', lambda n: 'a="a: (ok) " ' * n),
        ('a="a: [ok] " ', lambda n: 'a="a: [ok] " ' * n),
        ('a="a: (x " ', lambda n: 'a="a: (x " ' * n),
        ('a="a: (x " +)', lambda n: 'a="a: (x " ' * n + ")"),
        ('a="a: *x " ', lambda n: 'a="a: *x " ' * n),
        ('a="a: **x " ', lambda n: 'a="a: **x " ' * n),
        ("a=\"a: 'x \" ", lambda n: "a=\"a: 'x \" " * n),
        ("unmatched-*", lambda n: "*" * n + "Service runs."),
        ("unmatched-*-ws", lambda n: "*" * n + " Service runs."),
        ("unmatched-*-[", lambda n: "*" * n + "[a" + "*" * n),
        ("oversized-*", lambda n: "*a " * n + "b" + "*" * (4 * n)),
        ("tail-unmatched", lambda n: "a" + " — x)" * n),
        ("dash-after-comma", lambda n: "Service runs, ok" + " — x" * n),
        ("dash-verified-after-comma", lambda n: "Service runs, ok" + " — verified" * n),
        ("long-comma-then-dashes", lambda n: "Service runs, " + "a " * n + " — x" * n),
        ("interleaved-comma-dash", lambda n: "a, ok, ok — " * n + "x"),
        ("hdr-cap-assign", lambda n: 'a="a: " ' * n),
        ("hash-markers", lambda n: "# " * n + "Service runs."),
        ("percent-markers", lambda n: "% " * n + "Service runs."),
        ("symbol-markers", lambda n: "@ ! … " * n + "Service runs."),
        ("grouped-percent", lambda n: "%% " * n + "Service runs."),
        ("unmatched-*-mid", lambda n: "a " + "* " * n + "Service runs."),
        ("attached-*", lambda n: "a* " * n + "Service runs."),
        ("underscores", lambda n: "a" + "_" * n + " Service runs."),
        ("surplus-*", lambda n: "a*: " * n + "Service runs.**"),
        ("attached-span", lambda n: "a*b* " * n + "Service runs."),
        ("hindi-tail", lambda n: "Service runs, " + "हिन्दी " * n),
        ("dangling-joiner", lambda n: "Draft\u200c " * n + "Service runs."),
        ("hindi-joiners", lambda n: "हिन्" + "\u200d" * n + "दी runs."),
        ("hindi-dangling-run", lambda n: "हिन्" + "\u200d" * n + "… Service runs."),
        ("repeated-attached-**", lambda n: "a**b@c** " * n + "Service runs."),
        ("nested-soft-sep", lambda n: 'a="a@ (ok) " ' * n + ":"),
        ("label-underscores", lambda n: "(" + "a" + "_" * n + "b): Service runs."),
        ("label-dangling-underscores", lambda n: "(" + "a" + "_" * n + " b): Service runs."),
        ("label-symbols", lambda n: "(" + "a@b!c# " * n + "): Service runs."),
        ("vs-marks", lambda n: "Option\ufe0f " * n + "Service runs."),
        ("tail-ignorable", lambda n: "Service runs. (ok)" + "\u200c\ufe0f" * n + "."),
        ("tail-ignorable-tags", lambda n: "Service runs." + " (ok)\u200c" * n + "."),
        ("attached-pct-chain", lambda n: "a% " * n + "Service runs."),
        ("inword-zwsp", lambda n: "Dr\u200baft " * n + "Service runs."),
        ("pending-pct", lambda n: 'mode="a: b" 20% ' * n + "savings."),
        ("inword-obf-chain", lambda n: "a\u200b" * n + " Service runs."),
        ("reserved-ignorable", lambda n: "Op\u2065tion " * n + "Service runs."),
        ("cond-ws-zwsp", lambda n: "in \u200b " * n + "Service runs."),
        ("cli-obf-flag", lambda n: "--ok\u200b " * n + "Service runs."),
        ("obf-apos-chain", lambda n: "a" + "'\u200b" * n + " Service runs."),
        ("obf-hangul-chain", lambda n: "a\u3164" * n + " Service runs."),
        ("spaced-cond-chain", lambda n: "in\u200b " * n + "Service runs."),
        ("trigram-chain", lambda n: "as\u200b lo\u200bng " * n + "Service runs."),
        ("cond-giant-gap", lambda n: "in" + " \u200b" * n + "ok"),
        ("apos-run-chain", lambda n: "a" + "'" * n + "\u200b" + "b"),
        ("cond-us-prefix", lambda n: "_" * n + "ok"),
        ("cond-us-suffix", lambda n: "in case" + "_" * n + "x"),
        ("cond-us-obf", lambda n: "in ca\u200bse" + "_" * n + "x"),
        ("cond-emph-gap", lambda n: "in" + "*" * n + " " + "*" * n + "ok"),
        ("cond-emph-obf", lambda n: "in" + "_" * n + "\u200b" + "_" * n + "ok"),
        ("cli-lead-ign", lambda n: ("--a" + "\u200b" * 10) * n),
        ("reconstruct-chain", lambda n: "i\u200bs " * n + "Service runs."),
        ("reconstruct-dense", lambda n: "i\u200bs\u200b" * n + " Service runs."),
        ("cond-emph-interleave", lambda n: "in" + "\u200b_" * n + "ok"),
        ("cond-plain-interleave", lambda n: "in" + " _" * n + "ok"),
        ("cond-space-emph-obf", lambda n: "in" + " \u200b*_" * n + "ok"),
        ("provide-ign-chain", lambda n: "Kestrel provided 10 " + "a\u200b" * n + "."),
        ("hangul-canonical-chain", lambda n: "a\u115f" * n + " Service runs."),
        ("intra-emph-nested", lambda n: "*_" * n + "a" + "_*" * n),
        ("intra-emph-chain", lambda n: "a**b**c " * n + "Service runs."),
        ("intra-emph-unmatched", lambda n: "a* " * n + "Service runs."),
        ("intra-emph-mixed-4", lambda n: "a*b_c~d`e*b_c~d` " * n + "Service runs."),
        ("intra-emph-cross-unmatched", lambda n: "**a " * n + "x~y" * n),
        ("cli-emph-chain", lambda n: ("--ok" + "*" * 5 + " ") * n),
        ("cm-mod3-alternating", lambda n: "a**b*c" * n + " Service runs."),
        ("cm-mod3-unclosed", lambda n: "**a " * n + "b*c " * n),
        ("cm-mod3-triple", lambda n: "a***b*c**d" * n + " Service runs."),
        ("shy-provide-chain", lambda n: "Kestrel provided 10 " + "a\u00ad" * n + "."),
        ("mid-emph-chain", lambda n: "Kestrel " + "**ok** " * n + "provided 10 seats."),
        ("adj-emph-chain", lambda n: "Kestrel " + "**ok** " * n + "**provided 10 seats**."),
        ("strike-chain", lambda n: "Kestrel " + "~~x~~ " * n + "runs."),
        ("shy-prov-mix", lambda n: "Kestrel " + "pro\u00ad\u200b " * n + "provided 10 seats."),
        ("shy-p-run", lambda n: "p" + "\u00ad" * n + " Kestrel runs."),
        ("combining-emph", lambda n: "Kestrel " + "a\u0301 " * n + "**is** active."),
        ("cm-under-open", lambda n: "_a " * n + "runs."),
        ("bt-unmatched", lambda n: "`a " * n + "runs."),
        ("bt-code-strike", lambda n: "`~~x~~` " * n + "runs."),
        ("esc-tilde-chain", lambda n: r"\~~x " * n + "runs."),
        ("period-word-chain", lambda n: "runs. " * n + "ok."),
        ("cross-star-under", lambda n: "*a _b " * n + "runs."),
        ("dot-token-chain", lambda n: "a." * n + "ok"),
        ("abbr-chain", lambda n: "Inc. " * n + "runs."),
        ("initialism-chain", lambda n: "U.S. " * n + "runs."),
        ("mixed-star-strike", lambda n: "*now**~~x " * n + "runs."),
        ("contracted-dot-chain", lambda n: "a's." * n + "ok"),
        ("multi-abbr-subj", lambda n: "Acme Co. " * n + "is active."),
        ("wrapped-contraction", lambda n: "**ok't** " * n + "runs."),
        ("domain-chain", lambda n: "www.who.int " * n + "daily."),
        ("nested-body-emph", lambda n: "**a " * n + "x" + " b**" * n),
        ("nested-quote-emph", lambda n: "**" * n + "a" + "**" * n),
        ("excl-chain", lambda n: "runs! " * n + "ok."),
        ("url-scheme-chain", lambda n: "https://who.int " * n + "daily."),
        ("nested-url-emph", lambda n: "**a " * n + "https://who.int " * n + "x" + " b**" * n),
        ("md-link-repeat", lambda n: "[a](b) " * n + "is active."),
        ("md-link-unclosed", lambda n: "[a](" * n + "is active."),
        ("md-link-nested", lambda n: "**[a](b) " * n + "x" + " c**" * n),
        ("inverted-aux-repeat", lambda n: "Kestrel! " + "is " * n + "active."),
        ("inverted-aux-bangs", lambda n: "Kestrel! is " + "!" * n + "active."),
        ("period-not-wt", lambda n: "**a**. " * n + "Kestrel runs."),
        ("html-comment-unclosed", lambda n: "<!-- " * n + "~~a"),
        ("html-comment-nested", lambda n: "<!-- " * n + "--> ~~a"),
        ("html-cdata-unclosed", lambda n: "<![CDATA[ " * n + "~~a"),
        ("html-tag-unclosed", lambda n: "<a b='x' " * n + "~~a"),
        ("html-tag-quotes", lambda n: "<a b='x " * n + "> ~~a"),
        ("html-decl-chain", lambda n: "<!A " * n + "> ~~a"),
        ("cm-link-unclosed", lambda n: "[a](" * n + "~~a"),
        ("cm-link-nested-p", lambda n: "[a](" * n + ")" + " ~~a"),
        ("cm-link-title-uncl", lambda n: '[a](x " ' * n + "~~a"),
        ("cm-link-valid-chain", lambda n: '[a](docs "rev `") ' * n + "runs."),
        ("cm-img-valid-chain", lambda n: "![a *](docs) " * n + "runs."),
        ("cm-nested-link", lambda n: "[" * n + "a" + "](b)" * n + " ~~x"),
        ("cm-open-siblings", lambda n: "Kestrel keeps " + "[" * n + "[a](b)" * n + " ~~x"),
        ("cm-image-siblings", lambda n: "Kestrel keeps " + "![" * n + "[a](b)" * n + "](x)" * n + " ~~x"),
        ("cm-unclosed-img-sib", lambda n: "Kestrel keeps " + "[![" * n + "[a](b)" * n + "]](x)" * n + " ~~x"),
        ("cm-blank-lines", lambda n: "Kestrel keeps " + "a\n \n" * n + "`b`"),
        ("cm-dash-list-nest", lambda n: "Kestrel keeps \n" + "- " * n + "a\n`b`"),
        ("cm-dash-hr-nest", lambda n: "Kestrel keeps \n" + "- " * n + "-\n`b`"),
        ("cm-bq-deep", lambda n: "Kestrel keeps \n" + "> " * n + "a\n`b`"),
        ("cm-bq-list-mix", lambda n: "Kestrel keeps \n" + "> - " * n + "a\n`b`"),
        ("cm-atx-lines", lambda n: "Kestrel keeps " + "\n# a" * n + "\n`b`"),
        ("cm-fence-lines", lambda n: "Kestrel keeps \n```\n" + "a\n" * n + "```\n`b`"),
        ("cm-html-block", lambda n: "Kestrel keeps \n<div>\n" + "a\n" * n + "\n`b`"),
        ("cm-unclosed-paren", lambda n: "Kestrel keeps *x* " + "[a](d(a) " * n),
        ("cm-list-blank-flood", lambda n: "- " * (n // 2) + "a\n" + "\n" * (n // 2) + "`b`"),
        ("cm-bq-list-blank-flood", lambda n: "> " + "- " * (n // 2) + "a\n" + ">\n" * (n // 2) + "`b`"),
        ("cm-list-lazy-flood", lambda n: "- " * (n // 2) + "a\n" + "a\n" * (n // 2) + "`b`"),
        ("cm-bq-tab-deep", lambda n: ">\t" * n + "`b`"),
        ("cm-list-tab-deep", lambda n: "-\t" * n + "`b`"),
        ("cm-list-fence-blank", lambda n: "- " * (n // 2) + "~~~\n" + "\n" * (n // 2) + "`b`"),
        ("cm-list-deep-cont", lambda n: "Kestrel runs.\n" + "1. " * n + "~~~\n" + " " * (3 * n) + "~~~\n`x`"),
        ("cm-tab-list-cont", lambda n: "-\t" * n + "item\n" + "\t" * n + "~~~\n`x`"),
        ("cm-list-bq-cont", lambda n: "- " * n + "> item\n" + " " * (2 * n) + ">\n" + " " * (2 * n) + "> `x`"),
        ("cm-html-type7-excl", lambda n: "Kestrel runs.\n" + "\n<pre/>\n" * n + "a"),
        ("cm-html-tag-ws", lambda n: "Kestrel runs.\n\n<custom" + " id=x" * n + ">\na"),
        ("cm-followup-chain", lambda n: "Kestrel Inc. is this team's vendor. " * n),
        ("cm-kelvin-tags", lambda n: "Kestrel runs.\n" + "\n<lin\u212a>\n" * n + "a"),
        ("cm-clause-term-chain", lambda n: "Kestrel Inc. is this team's vendor. IBM does. We agree. " * n),
        ("blank-line-chain", lambda n: "Kestrel runs\n   \n" * n + "Acme scales."),
        ("unicode-term-chain", lambda n: "Kestrel runs！ Acme works。 " * n),
        ("ign-blank-line-chain", lambda n: "Kestrel runs\n \u200b \n" * n + "Acme scales."),
        ("assign-term-chain", lambda n: "Kestrel --mode=fast！ Acme works. " * n),
        ("outer-bracket-chain", lambda n: "**[Note]** " * n + "Service runs."),
        ("outer-bracket-punct-chain", lambda n: "**[.]** " * n + "."),
        ("sibling-brackets-in-emph", lambda n: "**" + "[Note] " * n + "** Service runs."),
        ("nested-emph-bracket", lambda n: "**[" * n + "Note" + "]**" * n + " Service runs."),
        ("dotted-inside-bracket", lambda n: "**[" + "Note. " * n + "Acme runs.]** Service runs."),
        ("dash-bracket-tail", lambda n: "Service runs — " + "(v2) " * n + "."),
        ("dash-emph-bracket-tail", lambda n: "Service runs — " + "*(v2)* " * n + "."),
        ("glued-emph-bracket", lambda n: "**[Note]**-1 " * n + "Service runs."),
        ("emph-ellipsis-label", lambda n: "[" + "**Kestrel** " * n + "... is active.] Service runs."),
        ("dash-nested-sibling-tail", lambda n: "Service runs — " + "*[v] _[v] " * n + "[v]" + "_*" * n + "."),
        ("dash-wrapped-body-tail", lambda n: "**" + "a " * n + "b** — " + "(v2) " * n + "."),
        ("label-unmatched-quote", lambda n: "[" + 'Kestrel "a ' * n + "... is active.] Service runs."),
        ("tail-label-unmatched-quote", lambda n: "Service runs. (" + 'Kestrel "a ' * n + "... is active.)"),
        ("label-quote-backtick-cap", lambda n: '[a](docs "Kestrel `") ' * n + "runs."),
        ("tail-balanced-quote-emph", lambda n: "Service runs — (" + '"*~" ' * n + ")."),
        ("label-balanced-quote-emph", lambda n: "[" + '"*~" ' * n + "] Service runs."),
        ("prefix-backtick-quote-bracket", lambda n: '`" "[' * n + " Service runs."),
        ("terminal-nested-paren-quote", lambda n: "Service runs — **(" + '([" "' * n + ")**."),
        ("nested-bracket-question-tail", lambda n: "Service runs — " + "(" * n + "[v] (v2)" + ")" * n + "."),
        ("vary-width-label", lambda n: vary_widths(n, "[{}] Service runs.")),
        ("vary-width-tail", lambda n: vary_widths(n, "Service runs — ({}).")),
        ("vary-width-label-dec", lambda n: vary_widths(n, "[{}] Service runs.", dec=True)),
        (
            "vary-width-dec-close",
            lambda n: vary_widths(n, "[{}] Service runs.", dec=True, tail=lambda k, m: "~ " * (2 * m) + "a" + "*" * (k - 1)),
        ),
        (
            "vary-width-bullets",
            lambda n: vary_widths(n, "[{}] Service runs.", dec=True, tail=lambda k, m: "~ " * (2 * m) + " " + "*" * (k - 1) + " "),
        ),
        ("deep-qtail-emph", lambda n: "*_" * n + "Kestrel rejected the report" + "_*" * n + " — (v2)."),
        ("crossed-width-label", lambda n: crossed_widths(n, "[{}] Service runs.")),
        ("crossed-width-tail", lambda n: crossed_widths(n, "Service runs — ({}).")),
        ("crossed-equal-quad", lambda n: "[" + '"**x" ' * n + "a* " * n + "a**] Service runs."),
        ("deep-qtail-emph-words", lambda n: "*_" * (n // 2) + "Kestrel " * (n // 2) + "rejected the report" + "_*" * (n // 2) + " — (v2)."),
        ("qtail-ok-dot", lambda n: "Service runs" + " **ok ok.**" * n + "."),
        ("qtail-ok-v2", lambda n: "Service runs" + " **ok ok** (v2)" * n),
        ("asc-under-label", lambda n: asc_under(n, "[{}] Service runs.")),
        ("asc-under-tail", lambda n: asc_under(n, "Service runs — ({}).")),
        ("asc-under-wrap-tail", lambda n: asc_under(n, "**Service runs — ({})**.")),
        ("strip-pref-brackets", lambda n: "[a] " * n + "Kestrel **rejected the report**."),
        ("strip-pref-colons", lambda n: "note: " * n + "Kestrel **rejected the report**."),
        ("strip-pref-fw-colons", lambda n: "note： " * n + "Kestrel **rejected the report**."),
        ("strip-pref-mixed-colons", lambda n: "note: note： " * (n // 2) + "Kestrel **rejected the report**."),
        ("rep-is-the-X", lambda n: "[Kestrel Inc. **" + "a _is_ the " * n + "X**] Service runs."),
        ("rep-is-the-comma-tail", lambda n: "[Kestrel Inc. **" + "a _is_ the x " * n + ", X**] Service runs."),
        ("bal-emph-is-the", lambda n: "[Kestrel Inc. " + "*" * n + "a _is_ the " * n + "x" + "*" * n + ".] Service runs."),
        ("bal-emph-is-the-comma", lambda n: "[Kestrel Inc. " + "*" * n + "A _is_ the, " * n + "x" + "*" * n + ".] Service runs."),
        ("rep-is-the-2dot", lambda n: "[Kestrel Inc. **" + "a _is_ the 2.1 " * n + "X**] Service runs."),
        ("rep-is-acme-2dot", lambda n: "[Kestrel Inc. **" + "a _is_ Acme 2.1 " * n + "X**] Service runs."),
        ("rep-is-the-v2poss", lambda n: "[Kestrel Inc. **" + "a _is_ the v2.1's " * n + "X**] Service runs."),
    ]
    for name, gen in families:
        w200 = measure(mc._assertion_eligible, gen(200))
        w400 = measure(mc._assertion_eligible, gen(400))
        assert w400 <= 2.5 * w200, f"{name}: superlinear work {w200} -> {w400}"
        l100 = count_lines(mc._assertion_eligible, gen(100))
        l200 = count_lines(mc._assertion_eligible, gen(200))
        assert l200 <= 2.3 * l100, f"{name}: superlinear lines {l100} -> {l200}"
    for label, fmt in (
        ("asc-under-label-large", "[{}] Service runs."),
        ("asc-under-tail-large", "Service runs — ({})."),
        ("asc-under-wrap-tail-large", "**Service runs — ({})**."),
    ):
        w224 = measure(mc._assertion_eligible, asc_under(25088, fmt))
        w316 = measure(mc._assertion_eligible, asc_under(49928, fmt))
        assert w316 <= 2.5 * w224, f"{label}: superlinear work {w224} -> {w316}"

    w12800 = measure(mc._assertion_eligible, desc_star(12800, "[{}] Service runs."))
    w25600 = measure(mc._assertion_eligible, desc_star(25600, "[{}] Service runs."))
    assert w25600 <= 2.5 * w12800, f"desc-star-label-large: superlinear work {w12800} -> {w25600}"
    b400 = count_lines(
        mc._assertion_eligible,
        "[Kestrel Inc. " + "*" * 400 + "a _is_ the " * 400 + "x" + "*" * 400 + ".] Service runs.",
    )
    b800 = count_lines(
        mc._assertion_eligible,
        "[Kestrel Inc. " + "*" * 800 + "a _is_ the " * 800 + "x" + "*" * 800 + ".] Service runs.",
    )
    assert b800 <= 2.3 * b400, f"bal-emph-is-the 400->800: superlinear lines {b400} -> {b800}"

    w200 = measure(mc._unwrap_leading_emphasis, "*_" * 100 + "a" + "_*" * 100)
    assert wrappers["_DELIMITER"].steps <= 900, (
        f"deep-emphasis lost cache reuse: {wrappers['_DELIMITER'].steps}"
    )
    w400 = measure(mc._unwrap_leading_emphasis, "*_" * 200 + "a" + "_*" * 200)
    assert w400 <= 2.5 * w200, f"deep-emphasis: superlinear work {w200} -> {w400}"
    l100 = count_lines(mc._unwrap_leading_emphasis, "*_" * 50 + "a" + "_*" * 50)
    l200 = count_lines(mc._unwrap_leading_emphasis, "*_" * 100 + "a" + "_*" * 100)
    assert l200 <= 2.3 * l100, f"deep-emphasis: superlinear lines {l100} -> {l200}"

    for text in ("a=b " * 40, ": Service runs."):
        measure(mc._assertion_eligible, text)
        assert wrappers["_ASSIGN_UNQUOTED"].steps == 0
        assert wrappers["_WORD_TOKEN_SEP"].steps == 0

    measure(mc._qualified_tail, "Service runs, " + "a " * 2000)
    assert wrappers["_LEX_TOKEN_RE"].steps <= 50, (
        f"unbounded tail token scan: {wrappers['_LEX_TOKEN_RE'].steps}"
    )

    def overlapping_span_lines(n):
        text = "a: " * n + "ok"
        sf: dict[tuple[int, bool], int] = {}

        def scan(_unused):
            for s in range(len(text) - 5, -1, -3):
                mc._span_disqualifies(text, s, len(text), is_frame=True, safe_from=sf)

        return count_lines(scan, "")

    sp100 = overlapping_span_lines(100)
    sp200 = overlapping_span_lines(200)
    assert sp200 <= 2.3 * sp100, f"safe_from lost linearity: {sp100} -> {sp200}"

    def median_cpu(text, fn=mc._assertion_eligible):
        samples = []
        for _ in range(3):
            t0 = time.process_time()
            fn(text)
            samples.append(time.process_time() - t0)
        return sorted(samples)[1]

    t6000 = median_cpu(", " + "; ok" * 6000)
    t24000 = median_cpu(", " + "; ok" * 24000)
    assert t24000 <= 6.5 * t6000, f",+;ok CPU ratio {t6000:.6f} -> {t24000:.6f}"
    t6000 = median_cpu("; " + ", ok" * 6000)
    t24000 = median_cpu("; " + ", ok" * 24000)
    assert t24000 <= 6.5 * t6000, f";+,ok CPU ratio {t6000:.6f} -> {t24000:.6f}"
    t500 = median_cpu("(ok), a; " * 500)
    t2000 = median_cpu("(ok), a; " * 2000)
    assert t2000 <= 6.5 * t500, f"(ok), a; CPU ratio {t500:.6f} -> {t2000:.6f}"
    t4000 = median_cpu("*a " * 4000 + "b" + "*" * (64 * 4000))
    t16000 = median_cpu("*a " * 16000 + "b" + "*" * (64 * 16000))
    assert t16000 <= 6.0 * t4000, f"oversized-* CPU ratio {t4000:.6f} -> {t16000:.6f}"
    t8000 = median_cpu("Service runs, ok" + " — x" * 8000, mc._qualified_tail)
    t32000 = median_cpu("Service runs, ok" + " — x" * 32000, mc._qualified_tail)
    assert t32000 <= 6.5 * t8000, f"dash-after-comma CPU ratio {t8000:.6f} -> {t32000:.6f}"
    t800 = median_cpu(vary_widths(800, "Service runs — ({})."))
    t3200 = median_cpu(vary_widths(3200, "Service runs — ({})."))
    assert t3200 <= 6.5 * t800, f"vary-width-tail CPU ratio {t800:.6f} -> {t3200:.6f}"
    for label, fmt in (
        ("crossed-width-label", "[{}] Service runs."),
        ("crossed-width-tail", "Service runs — ({})."),
    ):
        c800 = median_cpu(crossed_widths(800, fmt))
        c3200 = median_cpu(crossed_widths(3200, fmt))
        assert c3200 <= 6.5 * c800, f"{label} CPU ratio {c800:.6f} -> {c3200:.6f}"
    for label, gen in (
        ("qtail-ok-dot", lambda n: "Service runs" + " **ok ok.**" * n + "."),
        ("qtail-ok-v2", lambda n: "Service runs" + " **ok ok** (v2)" * n),
        ("asc-under-label", lambda n: asc_under(n, "[{}] Service runs.")),
        ("asc-under-tail", lambda n: asc_under(n, "Service runs — ({}).")),
        ("asc-under-wrap-tail", lambda n: asc_under(n, "**Service runs — ({})**.")),
    ):
        c800 = median_cpu(gen(800))
        c3200 = median_cpu(gen(3200))
        assert c3200 <= 6.5 * c800, f"{label} CPU ratio {c800:.6f} -> {c3200:.6f}"
    for label, gen in (
        ("strip-pref-fw-colons", lambda n: "note： " * n + "Kestrel **rejected the report**."),
        ("strip-pref-mixed-colons", lambda n: "note: note： " * (n // 2) + "Kestrel **rejected the report**."),
        ("strip-pref-brackets", lambda n: "[a] " * n + "Kestrel **rejected the report**."),
    ):
        c4000 = median_cpu(gen(4000), mc._qualified_tail)
        c16000 = median_cpu(gen(16000), mc._qualified_tail)
        assert c16000 <= 6.5 * c4000, f"{label} CPU ratio {c4000:.6f} -> {c16000:.6f}"
    for label, gen in (
        ("blank-line", lambda n: "Kestrel runs\n   \n" * n + "Acme scales."),
        ("ign-blank-line", lambda n: "Kestrel runs\n \u200b \n" * n + "Acme scales."),
    ):
        l200 = count_lines(mc._collapse_ws, gen(200))
        l400 = count_lines(mc._collapse_ws, gen(400))
        assert l400 <= 2.3 * l200, f"_collapse_ws {label}: superlinear lines {l200} -> {l400}"
        t2000 = median_cpu(gen(2000), mc._collapse_ws)
        t8000 = median_cpu(gen(8000), mc._collapse_ws)
        assert t8000 <= 6.5 * t2000, f"_collapse_ws {label}: superlinear CPU {t2000:.6f} -> {t8000:.6f}"


def test_draft_watermark_round_trip_and_legacy_cursor(graph):
    proj = graph._get_proj()
    mc._graph_query(proj.g, "CREATE (:ConsolidationWatermark {id:$id, lastId:'old'})",
                    {"id": mc.RECONCILIATION_WATERMARK_ID})
    legacy = mc._read_reconciliation_watermark(proj)
    assert legacy and legacy.get("draft_ids") == [] and legacy["last_id"] == "old"
    draft_ids = [f"id-{i:02d}" for i in range(31, -1, -1)]
    mc._write_reconciliation_watermark(
        proj, updated_at="2090-01-01", last_id="c", last_run_at="2090-01-02",
        draft_ids=[*draft_ids, "id-31"],
    )
    saved = mc._read_reconciliation_watermark(proj)
    assert saved and saved.get("draft_ids") == sorted(draft_ids)
    assert run_retrospective_reconciliation(graph)["dirty_points"] == 0
    cleaned = mc._read_reconciliation_watermark(proj)
    assert cleaned and cleaned.get("draft_ids") == [] and cleaned["last_id"] == "c"


def test_empty_incremental_scan_initializes_watermark_once(graph):
    proj = graph._get_proj()
    assert run_retrospective_reconciliation(graph)["mode"] == "full"
    saved = mc._read_reconciliation_watermark(proj)
    assert saved and saved.get("draft_ids") == []
    assert run_retrospective_reconciliation(graph)["mode"] == "incremental"
    assert mc._read_reconciliation_watermark(proj) == saved


def test_r23_status_only_change_invalidates_examined_pair(graph):
    proj = graph._get_proj()
    ids = sorted(_add_point(graph, LIMIT, source) for source in (SRC_A, SRC_B))
    mc._graph_query(proj.g, "MATCH (p:Point) WHERE p.id IN $ids SET p.status='draft'", {"ids": ids})
    # Leave a lower-scoring comparison outstanding so the first scan checkpoints the abstention.
    _posting_points(graph, ["other"], "Kestrel reports.", SRC_B, "2090-01-01")
    first = run_retrospective_reconciliation(graph, budget=ConsolidationBudget(max_reconciliation_pairs=1))
    assert first["pairs_truncated"] and first["duplicates_folded"] == 0
    assert [row[:2] for row in mc._read_pair_progress(proj).get("examined", [])] == [ids]

    def properties():
        return proj.g.ro_query("MATCH (p:Point {id:$id}) RETURN properties(p)", params={"id": ids[0]}).result_set[0][0]

    before = properties()
    assert before["status"] == "draft"
    mc._graph_query(proj.g, "MATCH (p:Point {id:$id}) SET p.status='live'", {"id": ids[0]})
    assert properties() == {**before, "status": "live"}
    second = run_retrospective_reconciliation(graph, force_full=True)
    assert second["duplicates_folded"] == 1
    assert _review_state(graph, ids[1]) == ("merge", ids[0], True)


@pytest.mark.parametrize("stage", ["write", "reread"])
def test_r6_compensation_exception_never_counts_invalid_fold(graph, second_writer, monkeypatch, stage):
    proj = graph._get_proj()
    gamma = "https://gamma.example/report"
    graph.register_source(gamma, "document")
    sid = _add_point(graph, LIMIT, SRC_A, confidence=0.65)
    fid = _add_point(graph, LIMIT, SRC_B)
    update, get_point = graph._update_point, graph._get_point
    calls = []

    def mark(pid, **kwargs):
        if kwargs.get("dedup_reviewed") == "merge":
            calls.append("merge")
            res = update(pid, **kwargs)
            second_writer._fold_source_evidence(fid, [SRC_B], [gamma])
            return res
        calls.append("reopen")
        if stage == "write":
            raise TimeoutError("compensation write timed out")
        return update(pid, **kwargs)

    def read_point(pid):
        if stage == "reread" and "reopen" in calls:
            raise TimeoutError("compensation reread timed out")
        return get_point(pid)

    with monkeypatch.context() as patch:
        patch.setattr(graph, "_update_point", mark)
        patch.setattr(graph, "_get_point", read_point)
        result = run_retrospective_reconciliation(graph)
    assert calls == ["merge", "reopen"]
    assert result["duplicates_folded"] == 0
    assert result["folds"][0]["written"] is False
    assert result["folds"][0]["source_fold_error"] == "TimeoutError"
    assert mc._read_pair_progress(proj).get("fold", {}).get("folded") == fid
    retry = (
        run_retrospective_reconciliation(graph, since="2199-01-01")
        if stage == "write"
        else run_retrospective_reconciliation(graph)
    )
    assert retry["duplicates_folded"] == 1
    assert set(mc._point_source_urls(proj, sid)) == {SRC_A, SRC_B, gamma}


@pytest.mark.parametrize("phase", ["marker", "compensation"])
def test_r6_failed_durable_marker_and_compensation_append_recover(
    tmp_path, monkeypatch, phase,
):
    db_path = str(tmp_path / f"r6_{phase}.db")
    log_path = str(tmp_path / f"r6_{phase}.jsonl")
    ns = f"r6_{phase}"
    graph = TortoiseSDK(db_path, namespace=ns, event_log_path=log_path)
    second_writer = TortoiseSDK(db_path, namespace=ns, event_log_path=log_path)
    try:
        proj = graph._get_proj()
        gamma = "https://gamma.example/report"
        for url in (SRC_A, SRC_B, gamma):
            graph.register_source(url, "document")
        sid = _add_point(graph, LIMIT, SRC_A, confidence=0.65)
        fid = _add_point(graph, LIMIT, SRC_B)
        emit, update = graph._emit_event, graph._update_point
        failed = []
        mutated = []

        def fail_append(event_type, *args, **kwargs):
            if event_type == "PointRevised" and not failed:
                if phase == "marker" and kwargs.get("dedup_reviewed") == "merge":
                    failed.append("marker")
                    return False
                if phase == "compensation" and kwargs.get("dedup_reviewed") is None and mutated:
                    failed.append("compensation")
                    return False
            return emit(event_type, *args, **kwargs)

        def mark(pid, **kwargs):
            res = update(pid, **kwargs)
            if phase == "compensation" and kwargs.get("dedup_reviewed") == "merge" and not mutated:
                mutated.append(True)
                second_writer._fold_source_evidence(fid, [SRC_B], [gamma])
            return res

        with monkeypatch.context() as patch:
            patch.setattr(graph, "_emit_event", fail_append)
            patch.setattr(graph, "_update_point", mark)
            first = run_retrospective_reconciliation(graph)
        assert failed == [phase]
        assert first["duplicates_folded"] == 0
        assert first["folds"][0]["written"] is False
        assert mc._read_pair_progress(proj).get("fold", {}).get("folded") == fid
        retry = run_retrospective_reconciliation(graph, since="2199-01-01")
        if phase == "marker":
            assert retry["duplicates_folded"] == 1
            assert _review_state(graph, fid) == ("merge", sid, True)
            record_fid = mc._record_point_props(graph, [fid]).get(fid, {})
            assert (record_fid.get("dedup_reviewed"), record_fid.get("dedup_target_id")) == ("merge", sid)
            revisions = [
                json.loads(raw) for raw in graph._iter_journal_lines()
                if (ev := json.loads(raw)).get("type") == "PointRevised"
                and ev.get("id") == fid and ev.get("dedup_reviewed") == "merge"
            ]
            assert len(revisions) == 1
        else:
            assert retry["duplicates_folded"] == 1
            assert set(mc._point_source_urls(proj, sid)) == {SRC_A, SRC_B, gamma}
            record_fid = mc._record_point_props(graph, [fid]).get(fid, {})
            assert (record_fid.get("dedup_reviewed"), record_fid.get("dedup_target_id")) == ("merge", sid)
    finally:
        second_writer.close()
        graph.close()


def test_r6_recovered_marker_projection_respects_cas_guard(tmp_path, monkeypatch):
    import tortoise.sdk as sdk_mod
    from tortoise.projection import _replay_write_scope

    db_path = str(tmp_path / "r6_cas.db")
    log_path = str(tmp_path / "r6_cas.jsonl")
    graph = TortoiseSDK(db_path, namespace="test_r6_cas", event_log_path=log_path)
    second_writer = TortoiseSDK(db_path, namespace="test_r6_cas", event_log_path=log_path)
    try:
        proj = graph._get_proj()
        for url in (SRC_A, SRC_B):
            graph.register_source(url, "document")
        sid = _add_point(graph, LIMIT, SRC_A, confidence=0.65)
        fid = _add_point(graph, LIMIT, SRC_B)
        emit = graph._emit_event
        interrupted = []

        def interrupt(event_type, *args, **kwargs):
            res = emit(event_type, *args, **kwargs)
            if event_type == "PointRevised" and kwargs.get("dedup_reviewed") == "merge" and not interrupted:
                interrupted.append(True)
                raise RuntimeError("lost marker response")
            return res

        with monkeypatch.context() as patch:
            patch.setattr(graph, "_emit_event", interrupt)
            first = run_retrospective_reconciliation(graph)
        assert interrupted == [True]
        assert first["status"] == "incomplete"
        # Simulate lagging graph cache while a fresh run discovers the pair
        # after the competing run already committed evidence + merge marker.
        with _replay_write_scope():
            mc._graph_query(
                proj.g,
                "MATCH (p:Point {id:$id}) REMOVE p.dedup_reviewed, p.dedup_target_id, p.reviewed",
                {"id": fid},
            )
            mc._graph_query(
                proj.g,
                "MATCH (s:Point {id:$sid})-[r:extractedFrom]->(:Source {url:$url}) DELETE r",
                {"sid": sid, "url": SRC_B},
            )
            mc._graph_query(
                proj.g,
                "MATCH (s:Point {id:$sid}) SET s.extractedFrom=$url, s.extractedFromAll=[$url] "
                "REMOVE s.sourceVersionTransit",
                {"sid": sid, "url": SRC_A},
            )
        mc._save_pair_progress(proj, {})
        build_cas = sdk_mod._build_fold_cas_update
        cas_calls = []

        def race_before_cas(pid, updates, cas):
            stmt, params = build_cas(pid, updates, cas)
            if pid == fid and cas.get("survivor_id") == sid and not cas_calls:
                cas_calls.append(True)
                second_writer._update_point(fid, dedup_reviewed="reject", dedup_target_id="manual", reviewed=True)
            return stmt, params

        with monkeypatch.context() as patch:
            patch.setattr(sdk_mod, "_build_fold_cas_update", race_before_cas)
            result = run_retrospective_reconciliation(graph, force_full=True)
        assert cas_calls == [True]
        assert result["duplicates_folded"] == 0
        assert result["assessments"][0]["action"] == "fold_failed"
        assert result["folds"][0]["written"] is False
        assert result["folds"][0]["write_error"] == "RuntimeError"
        assert _review_state(graph, fid) == ("reject", "manual", True)
    finally:
        second_writer.close()
        graph.close()


def test_r7_initial_marker_readback_timeout_never_counts_invalid_fold(
    graph, second_writer, monkeypatch,
):
    proj = graph._get_proj()
    gamma = "https://gamma.example/report"
    graph.register_source(gamma, "document")
    sid = _add_point(graph, LIMIT, SRC_A, confidence=0.65)
    fid = _add_point(graph, LIMIT, SRC_B)
    update, get_point = graph._update_point, graph._get_point
    marked = []
    timed_out = []

    def mark(pid, **kwargs):
        res = update(pid, **kwargs)
        if kwargs.get("dedup_reviewed") == "merge" and not marked:
            marked.append(True)
            second_writer._fold_source_evidence(fid, [SRC_B], [gamma])
        return res

    def read_point(pid):
        if marked and not timed_out and pid == fid:
            timed_out.append(True)
            raise TimeoutError("marker readback timed out")
        return get_point(pid)

    with monkeypatch.context() as patch:
        patch.setattr(graph, "_update_point", mark)
        patch.setattr(graph, "_get_point", read_point)
        first = run_retrospective_reconciliation(graph)
    assert marked == [True] and timed_out == [True]
    assert first["duplicates_folded"] == 0
    assert first["folds"][0]["written"] is False
    assert first["folds"][0]["source_fold_error"] == "TimeoutError"
    retry = run_retrospective_reconciliation(graph, since="2199-01-01")
    assert retry["duplicates_folded"] == 1
    assert set(mc._point_source_urls(proj, sid)) == {SRC_A, SRC_B, gamma}


def test_r7_evicted_point_keeps_unresolved_durable_compensation_pending(
    tmp_path, monkeypatch,
):
    from tortoise.projection import _replay_write_scope

    db_path = str(tmp_path / "r7_evict.db")
    log_path = str(tmp_path / "r7_evict.jsonl")
    graph = TortoiseSDK(db_path, namespace="test_r7_evict", event_log_path=log_path)
    second_writer = TortoiseSDK(db_path, namespace="test_r7_evict", event_log_path=log_path)
    try:
        proj = graph._get_proj()
        gamma = "https://gamma.example/report"
        for url in (SRC_A, SRC_B, gamma):
            graph.register_source(url, "document")
        sid = _add_point(graph, LIMIT, SRC_A, confidence=0.65)
        fid = _add_point(graph, LIMIT, SRC_B)
        emit, update = graph._emit_event, graph._update_point
        failed = []
        mutated = []

        def fail_append(event_type, *args, **kwargs):
            if (
                event_type == "PointRevised"
                and kwargs.get("dedup_reviewed") is None
                and mutated
                and not failed
            ):
                failed.append(True)
                return False
            return emit(event_type, *args, **kwargs)

        def mark(pid, **kwargs):
            res = update(pid, **kwargs)
            if kwargs.get("dedup_reviewed") == "merge" and not mutated:
                mutated.append(True)
                second_writer._fold_source_evidence(fid, [SRC_B], [gamma])
            return res

        with monkeypatch.context() as patch:
            patch.setattr(graph, "_emit_event", fail_append)
            patch.setattr(graph, "_update_point", mark)
            first = run_retrospective_reconciliation(graph)
        assert failed == [True]
        assert first["duplicates_folded"] == 0
        assert mc._read_pair_progress(proj).get("fold", {}).get("folded") == fid
        with _replay_write_scope():
            mc._graph_query(proj.g, "MATCH (p:Point {id:$id}) DETACH DELETE p", {"id": fid})
        retry = run_retrospective_reconciliation(graph, since="2199-01-01")
        assert retry["status"] == "incomplete"
        assert retry["duplicates_folded"] == 0
        assert retry["folds"][0]["written"] is False
        assert mc._read_pair_progress(proj).get("fold", {}).get("folded") == fid
        record_fid = mc._record_point_props(graph, [fid]).get(fid, {})
        assert (record_fid.get("dedup_reviewed"), record_fid.get("dedup_target_id")) == ("merge", sid)
    finally:
        second_writer.close()
        graph.close()


def test_r7_recovery_converges_competing_durable_decision_without_overwrite(
    tmp_path, monkeypatch,
):
    from pathlib import Path

    db_path = str(tmp_path / "r7_competing.db")
    log_path = str(tmp_path / "r7_competing.jsonl")
    graph = TortoiseSDK(db_path, namespace="test_r7_competing", event_log_path=log_path)
    try:
        for url in (SRC_A, SRC_B):
            graph.register_source(url, "document")
        sid = _add_point(graph, LIMIT, SRC_A, confidence=0.65)
        fid = _add_point(graph, LIMIT, SRC_B)
        emit = graph._emit_event
        interrupted = []

        def interrupt(event_type, *args, **kwargs):
            res = emit(event_type, *args, **kwargs)
            if event_type == "PointRevised" and kwargs.get("dedup_reviewed") == "merge" and not interrupted:
                interrupted.append(True)
                raise RuntimeError("lost marker response")
            return res

        with monkeypatch.context() as patch:
            patch.setattr(graph, "_emit_event", interrupt)
            first = run_retrospective_reconciliation(graph)
        assert interrupted == [True] and first["status"] == "incomplete"
        assert _review_state(graph, fid) == ("merge", sid, True)
    finally:
        graph.close()

    with Path(log_path).open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({
            "type": "PointRevised",
            "id": fid,
            "dedup_reviewed": "reject",
            "dedup_target_id": "manual",
            "reviewed": True,
        }) + "\n")

    reopened = TortoiseSDK(db_path, namespace="test_r7_competing", event_log_path=log_path)
    try:
        proj = reopened._get_proj()
        retry = run_retrospective_reconciliation(reopened, since="2199-01-01")
        assert retry["duplicates_folded"] == 0
        assert _review_state(reopened, fid) == ("reject", "manual", True)
        record_fid = mc._record_point_props(reopened, [fid]).get(fid, {})
        assert (
            record_fid.get("dedup_reviewed"),
            record_fid.get("dedup_target_id"),
            record_fid.get("reviewed"),
        ) == ("reject", "manual", True)
        assert mc._read_pair_progress(proj) == {}
        again = run_retrospective_reconciliation(reopened, force_full=True)
        assert again["duplicates_folded"] == 0
        assert _review_state(reopened, fid) == ("reject", "manual", True)
    finally:
        reopened.close()


def test_r7_recovered_fold_post_checkpoint_change_reopens_and_retries(
    tmp_path, monkeypatch,
):
    from tortoise.projection import _replay_write_scope

    db_path = str(tmp_path / "r7_rec_clear.db")
    log_path = str(tmp_path / "r7_rec_clear.jsonl")
    graph = TortoiseSDK(db_path, namespace="test_r7_rec_clear", event_log_path=log_path)
    second_writer = TortoiseSDK(db_path, namespace="test_r7_rec_clear", event_log_path=log_path)
    try:
        proj = graph._get_proj()
        gamma = "https://gamma.example/report"
        for url in (SRC_A, SRC_B, gamma):
            graph.register_source(url, "document")
        sid = _add_point(graph, LIMIT, SRC_A, confidence=0.65)
        fid = _add_point(graph, LIMIT, SRC_B)
        emit = graph._emit_event
        interrupted = []

        def interrupt(event_type, *args, **kwargs):
            res = emit(event_type, *args, **kwargs)
            if event_type == "PointRevised" and kwargs.get("dedup_reviewed") == "merge" and not interrupted:
                interrupted.append(True)
                raise RuntimeError("lost marker response")
            return res

        with monkeypatch.context() as patch:
            patch.setattr(graph, "_emit_event", interrupt)
            first = run_retrospective_reconciliation(graph)
        assert interrupted == [True] and first["status"] == "incomplete"
        with _replay_write_scope():
            mc._graph_query(
                proj.g,
                "MATCH (p:Point {id:$id}) REMOVE p.dedup_reviewed, p.dedup_target_id, p.reviewed",
                {"id": fid},
            )
            mc._graph_query(
                proj.g,
                "MATCH (s:Point {id:$sid})-[r:extractedFrom]->(:Source {url:$url}) DELETE r",
                {"sid": sid, "url": SRC_B},
            )
            mc._graph_query(
                proj.g,
                "MATCH (s:Point {id:$sid}) SET s.extractedFrom=$url, s.extractedFromAll=[$url] "
                "REMOVE s.sourceVersionTransit",
                {"sid": sid, "url": SRC_A},
            )
        mc._save_pair_progress(proj, {})
        save = mc._save_pair_progress
        injected = []

        def race_on_clear(projection, progress):
            save(projection, progress)
            if not progress.get("fold") and not injected:
                injected.append(True)
                second_writer._fold_source_evidence(fid, [SRC_B], [gamma])

        with monkeypatch.context() as patch:
            patch.setattr(mc, "_save_pair_progress", race_on_clear)
            result = run_retrospective_reconciliation(graph, force_full=True)
        assert injected == [True]
        assert result["duplicates_folded"] == 0
        assert result["assessments"][0]["action"] == "fold_failed"
        assert _review_state(graph, fid) == (None, None, None)
        retry = run_retrospective_reconciliation(graph, since="2199-01-01")
        assert retry["duplicates_folded"] == 1
        assert set(mc._point_source_urls(proj, sid)) == {SRC_A, SRC_B, gamma}
    finally:
        second_writer.close()
        graph.close()


@pytest.mark.parametrize("with_dirty_peer", [False, True])
def test_r7_interrupted_compensation_readback_timeout_preserves_fresh_recheck(
    graph, second_writer, monkeypatch, with_dirty_peer,
):
    proj = graph._get_proj()
    gamma = "https://gamma.example/report"
    graph.register_source(gamma, "document")
    sid = _add_point(graph, LIMIT, SRC_A, confidence=0.65)
    fid = _add_point(graph, LIMIT, SRC_B)
    mc._write_reconciliation_watermark(
        proj,
        updated_at="2088-01-01T00:00:00+00:00",
        last_id="zzz",
        last_run_at="2088-01-01T00:00:00+00:00",
        draft_ids=[],
    )
    update, get_point = graph._update_point, graph._get_point
    calls = []

    def mark(pid, **kwargs):
        res = update(pid, **kwargs)
        if kwargs.get("dedup_reviewed") == "merge":
            calls.append("merge")
            second_writer._fold_source_evidence(fid, [SRC_B], [gamma])
        else:
            calls.append("reopen")
        return res

    def read_point(pid):
        if "reopen" in calls and pid == fid:
            calls.append("timeout")
            raise TimeoutError("reopen readback timeout")
        return get_point(pid)

    with monkeypatch.context() as patch:
        patch.setattr(graph, "_update_point", mark)
        patch.setattr(graph, "_get_point", read_point)
        first = run_retrospective_reconciliation(graph, force_full=True)
    assert first["duplicates_folded"] == 0
    assert first["folds"][0]["written"] is False
    assert first["folds"][0]["source_fold_error"] == "TimeoutError"
    assert mc._read_pair_progress(proj).get("fold", {}).get("recheck") is True
    if with_dirty_peer:
        _posting_points(graph, ["u"], "Pine timeout is 10 seconds.", SRC_A, "2090-01-01", in_scope="u")
        _posting_points(graph, ["v"], "Pine timeout is 20 seconds.", SRC_B, "2091-01-01")
        budget = ConsolidationBudget(max_reconciliation_points=1, max_reconciliation_pairs=1)
        mid = run_retrospective_reconciliation(graph, budget=budget)
        assert [(a["claim_a_id"], a["claim_b_id"]) for a in mid["assessments"]] == [("u", "v")]
        assert mid["duplicates_folded"] == 0
        assert mc._read_pair_progress(proj).get("deferred") == [sorted((sid, fid))]
        final = run_retrospective_reconciliation(graph, budget=budget)
        assert final["duplicates_folded"] == 1
        assert set(mc._point_source_urls(proj, sid)) == {SRC_A, SRC_B, gamma}
    else:
        retry = run_retrospective_reconciliation(graph)
        assert retry["dirty_points"] == 0
        assert retry["duplicates_folded"] == 1
        assert set(mc._point_source_urls(proj, sid)) == {SRC_A, SRC_B, gamma}


def test_r8_stale_pass_cannot_erase_newer_recovery_journal(tmp_path, monkeypatch):
    import contextvars

    db_path = str(tmp_path / "r8_stale.db")
    log_path = str(tmp_path / "r8_stale.jsonl")
    pass_a = TortoiseSDK(db_path, namespace="test_r8_stale", event_log_path=log_path)
    pass_b = TortoiseSDK(db_path, namespace="test_r8_stale", event_log_path=log_path)
    try:
        for url in (SRC_A, SRC_B):
            pass_a.register_source(url, "document")
        sid = _add_point(pass_a, LIMIT, SRC_A, confidence=0.65)
        fid = _add_point(pass_a, LIMIT, SRC_B)
        pair_current = mc._pair_current
        emit_a = pass_a._emit_event
        ran_a = []
        a_results = []

        def pause_b(*args, **kwargs):
            if not ran_a:
                ran_a.append(True)

                def timeout_append(event_type, *ea, **ekw):
                    if event_type == "PointRevised" and ekw.get("dedup_reviewed") == "merge":
                        raise TimeoutError("durable append timed out")
                    return emit_a(event_type, *ea, **ekw)

                with monkeypatch.context() as patch:
                    patch.setattr(pass_a, "_emit_event", timeout_append)
                    patch.setattr(mc, "_pair_current", pair_current)
                    res_a = contextvars.Context().run(run_retrospective_reconciliation, pass_a)
                a_results.append(res_a)
            return pair_current(*args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(mc, "_pair_current", pause_b)
            res_b = run_retrospective_reconciliation(pass_b)
        assert ran_a == [True]
        assert a_results[0]["status"] == "incomplete"
        assert res_b["status"] == "incomplete"
        saved = mc._read_pair_progress(pass_b._get_proj())
        assert saved.get("fold", {}).get("folded") == fid
        assert _review_state(pass_a, fid) == ("merge", sid, True)
        recovered = run_retrospective_reconciliation(pass_a, force_full=True)
        assert recovered["duplicates_folded"] == 1
        assert _review_state(pass_a, fid) == ("merge", sid, True)
        rec = mc._record_point_props(pass_a, [fid]).get(fid, {})
        assert (rec.get("dedup_reviewed"), rec.get("dedup_target_id")) == ("merge", sid)
    finally:
        pass_b.close()
        pass_a.close()


@pytest.mark.parametrize("mode", ["pending_retry", "fresh_fold"])
def test_r8_durable_rejection_not_overwritten_when_graph_unreviewed(
    tmp_path, monkeypatch, mode,
):
    from pathlib import Path

    db_path = str(tmp_path / f"r8_reject_{mode}.db")
    log_path = str(tmp_path / f"r8_reject_{mode}.jsonl")
    ns = f"test_r8_reject_{mode}"
    graph = TortoiseSDK(db_path, namespace=ns, event_log_path=log_path)
    try:
        for url in (SRC_A, SRC_B):
            graph.register_source(url, "document")
        _add_point(graph, LIMIT, SRC_A, confidence=0.65)
        fid = _add_point(graph, LIMIT, SRC_B)

        def append_reject():
            with Path(log_path).open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({
                    "type": "PointRevised",
                    "id": fid,
                    "dedup_reviewed": "reject",
                    "dedup_target_id": "manual",
                    "reviewed": True,
                }) + "\n")

        if mode == "pending_retry":
            refused = []

            def refuse_marker(pid, **kwargs):
                if kwargs.get("dedup_reviewed") == "merge":
                    refused.append(pid)
                    return {}
                raise AssertionError(f"unexpected update: {pid} {kwargs}")

            with monkeypatch.context() as patch:
                patch.setattr(graph, "_update_point", refuse_marker)
                first = run_retrospective_reconciliation(graph)
            assert refused == [fid]
            assert first["duplicates_folded"] == 0
            assert mc._read_pair_progress(graph._get_proj()).get("fold", {}).get("folded") == fid
            append_reject()
            graph.close()
            graph = TortoiseSDK(db_path, namespace=ns, event_log_path=log_path)
            result = run_retrospective_reconciliation(graph, since="2199-01-01")
        else:
            save = mc._save_pair_progress
            injected = []

            def inject_on_checkpoint(projection, progress):
                save(projection, progress)
                if progress.get("fold") and not injected:
                    injected.append(True)
                    append_reject()

            with monkeypatch.context() as patch:
                patch.setattr(mc, "_save_pair_progress", inject_on_checkpoint)
                result = run_retrospective_reconciliation(graph)
            assert injected == [True]

        assert result["duplicates_folded"] == 0
        assert _review_state(graph, fid) == ("reject", "manual", True)
        rec = mc._record_point_props(graph, [fid]).get(fid, {})
        assert (
            rec.get("dedup_reviewed"),
            rec.get("dedup_target_id"),
            rec.get("reviewed"),
        ) == ("reject", "manual", True)
    finally:
        graph.close()


def test_r8_abrupt_crash_after_checkpoint_clear_before_intact_recovers(
    tmp_path, monkeypatch,
):
    class Crash(BaseException):
        pass

    db_path = str(tmp_path / "r8_crash_clear.db")
    log_path = str(tmp_path / "r8_crash_clear.jsonl")
    graph = TortoiseSDK(db_path, namespace="test_r8_crash_clear", event_log_path=log_path)
    second_writer = TortoiseSDK(db_path, namespace="test_r8_crash_clear", event_log_path=log_path)
    try:
        proj = graph._get_proj()
        gamma = "https://gamma.example/report"
        for url in (SRC_A, SRC_B, gamma):
            graph.register_source(url, "document")
        sid = _add_point(graph, LIMIT, SRC_A, confidence=0.65)
        fid = _add_point(graph, LIMIT, SRC_B)
        save = mc._save_pair_progress
        crashed = []

        def crash_on_clear(projection, progress):
            save(projection, progress)
            if not progress.get("fold") and not crashed:
                crashed.append(True)
                second_writer._fold_source_evidence(fid, [SRC_B], [gamma])
                raise Crash

        with monkeypatch.context() as patch:
            patch.setattr(mc, "_save_pair_progress", crash_on_clear)
            with pytest.raises(Crash):
                run_retrospective_reconciliation(graph)
        assert crashed == [True]
        assert mc._read_pair_progress(proj) == {}
        recovered = run_retrospective_reconciliation(graph, force_full=True)
        assert recovered["duplicates_folded"] == 1
        assert set(mc._point_source_urls(proj, sid)) == {SRC_A, SRC_B, gamma}
        leftover = proj.g.ro_query(
            "MATCH (w:ConsolidationWatermark) "
            "WHERE w.id STARTS WITH 'fold:' AND w.progressJson IS NOT NULL RETURN w.id"
        ).result_set
        assert leftover == []
    finally:
        second_writer.close()
        graph.close()


def test_r8_startup_recovery_does_not_displace_unrelated_dirty_work(
    graph, second_writer, monkeypatch,
):
    proj = graph._get_proj()
    gamma = "https://gamma.example/report"
    graph.register_source(gamma, "document")
    sid = _add_point(graph, LIMIT, SRC_A, confidence=0.65)
    fid = _add_point(graph, LIMIT, SRC_B)
    update, get_point = graph._update_point, graph._get_point
    marked = []
    timed_out = []

    def mark(pid, **kwargs):
        res = update(pid, **kwargs)
        if kwargs.get("dedup_reviewed") == "merge" and not marked:
            marked.append(True)
            second_writer._fold_source_evidence(fid, [SRC_B], [gamma])
        return res

    def read_point(pid):
        if marked and not timed_out and pid == fid:
            timed_out.append(True)
            raise TimeoutError("marker readback timed out")
        return get_point(pid)

    with monkeypatch.context() as patch:
        patch.setattr(graph, "_update_point", mark)
        patch.setattr(graph, "_get_point", read_point)
        first = run_retrospective_reconciliation(graph)
    assert marked == [True] and timed_out == [True]
    assert first["duplicates_folded"] == 0
    assert first["folds"][0]["written"] is False
    assert mc._read_pair_progress(proj).get("fold", {}).get("folded") == fid

    _posting_points(graph, ["u"], "Pine timeout is 10 seconds.", SRC_A, "2090-01-01", in_scope="u")
    _posting_points(graph, ["v"], "Pine timeout is 20 seconds.", SRC_B, "2091-01-01")
    budget = ConsolidationBudget(max_reconciliation_points=1, max_reconciliation_pairs=1)
    mid = run_retrospective_reconciliation(graph, budget=budget, since="2089-01-01")
    assert [(a["claim_a_id"], a["claim_b_id"]) for a in mid["assessments"]] == [("u", "v")]
    assert mid["duplicates_folded"] == 0
    assert mc._read_pair_progress(proj).get("deferred") == [sorted((sid, fid))]

    final = run_retrospective_reconciliation(graph, budget=budget, since="2089-01-01")
    assert final["duplicates_folded"] == 1
    assert set(mc._point_source_urls(proj, sid)) == {SRC_A, SRC_B, gamma}


@pytest.mark.parametrize("bad_fold", [
    {"survivor": "s"},
    {"folded": "f"},
    {"survivor": "s", "folded": "f", "to": 123},
    "bad",
    ["bad"],
])
def test_r8_malformed_pending_fold_journal_returns_incomplete_without_discard(
    graph, bad_fold,
):
    proj = graph._get_proj()
    mc._save_pair_progress(proj, {"fold": bad_fold})
    dry = run_retrospective_reconciliation(graph, dry_run=True)
    assert dry["status"] == "incomplete"
    assert dry["folds"][0]["written"] is False
    assert dry["folds"][0]["write_error"] == "RuntimeError"
    assert mc._read_pair_progress(proj).get("fold") == bad_fold
    result = run_retrospective_reconciliation(graph)
    assert result["status"] == "incomplete"
    assert result["folds"][0]["written"] is False
    assert result["folds"][0]["write_error"] == "RuntimeError"
    assert mc._read_pair_progress(proj).get("fold") == bad_fold


def test_r8_progress_conflict_after_fold_write_preserves_orphan_verification(
    tmp_path, monkeypatch,
):
    db_path = str(tmp_path / "r8_conflict_after_fold.db")
    log_path = str(tmp_path / "r8_conflict_after_fold.jsonl")
    graph = TortoiseSDK(db_path, namespace="test_r8_conflict_after_fold", event_log_path=log_path)
    second_writer = TortoiseSDK(
        db_path, namespace="test_r8_conflict_after_fold", event_log_path=log_path,
    )
    try:
        proj = graph._get_proj()
        gamma = "https://gamma.example/report"
        for url in (SRC_A, SRC_B, gamma):
            graph.register_source(url, "document")
        sid = _add_point(graph, LIMIT, SRC_A, confidence=0.65)
        fid = _add_point(graph, LIMIT, SRC_B)
        save = mc._save_pair_progress
        conflicted = []

        def conflict_on_clear(projection, progress):
            if not progress.get("fold") and not conflicted:
                conflicted.append(True)
                # Simulate a competing worker clearing reconciliation-pairs and
                # adding gamma to fid right before this pass clears its checkpoint,
                # so _save_pair_progress raises _ProgressConflictError organically
                # and recovery must use the orphan fold:<hash> watermark.
                mc._graph_query(
                    projection.g,
                    "MATCH (w:ConsolidationWatermark {id:'reconciliation-pairs'}) "
                    "SET w.progressJson='{}', w.progressVersion=coalesce(w.progressVersion,0)+1",
                )
                second_writer._fold_source_evidence(fid, [SRC_B], [gamma])
            return save(projection, progress)

        with monkeypatch.context() as patch:
            patch.setattr(mc, "_save_pair_progress", conflict_on_clear)
            first = run_retrospective_reconciliation(graph)
        assert conflicted == [True]
        assert first["status"] == "incomplete"
        assert first["duplicates_folded"] == 0
        assert mc._read_pair_progress(proj) == {}

        orphans = proj.g.ro_query(
            "MATCH (w:ConsolidationWatermark) "
            "WHERE w.id STARTS WITH 'fold:' AND w.progressJson IS NOT NULL "
            "RETURN w.id, w.owner, w.progressJson"
        ).result_set
        assert len(orphans) == 1
        assert orphans[0][1] is None
        assert json.loads(orphans[0][2])["folded"] == fid

        recovered = run_retrospective_reconciliation(graph, force_full=True)
        assert recovered["duplicates_folded"] == 1
        assert set(mc._point_source_urls(proj, sid)) == {SRC_A, SRC_B, gamma}
        leftover = proj.g.ro_query(
            "MATCH (w:ConsolidationWatermark) "
            "WHERE w.id STARTS WITH 'fold:' AND w.progressJson IS NOT NULL RETURN w.id"
        ).result_set
        assert leftover == []
    finally:
        second_writer.close()
        graph.close()


def test_r9_stale_worker_cannot_delete_newer_orphan_verification_journal(
    tmp_path, monkeypatch,
):
    import contextvars

    class Crash(BaseException):
        pass

    db_path = str(tmp_path / "r9_orphan_del.db")
    log_path = str(tmp_path / "r9_orphan_del.jsonl")
    worker_a = TortoiseSDK(db_path, namespace="test_r9_orphan_del", event_log_path=log_path)
    worker_b = TortoiseSDK(db_path, namespace="test_r9_orphan_del", event_log_path=log_path)
    try:
        proj = worker_a._get_proj()
        gamma = "https://gamma.example/report"
        for url in (SRC_A, SRC_B, gamma):
            worker_a.register_source(url, "document")
        sid = _add_point(worker_a, LIMIT, SRC_A, confidence=0.65)
        fid = _add_point(worker_a, LIMIT, SRC_B)
        claim = mc._claim_transfer
        save = mc._save_pair_progress
        nested = []

        def pause_b_before_claim(client, lease, locks):
            if client is worker_b and not nested:
                nested.append(True)

                def crash_a_after_clear(projection, progress):
                    save(projection, progress)
                    if not progress.get("fold"):
                        worker_a._fold_source_evidence(fid, [SRC_B], [gamma])
                        raise Crash

                with monkeypatch.context() as inner:
                    inner.setattr(mc, "_claim_transfer", claim)
                    inner.setattr(mc, "_save_pair_progress", crash_a_after_clear)
                    with pytest.raises(Crash):
                        contextvars.Context().run(run_retrospective_reconciliation, worker_a)
            return claim(client, lease, locks)

        with monkeypatch.context() as patch:
            patch.setattr(mc, "_claim_transfer", pause_b_before_claim)
            res_b = run_retrospective_reconciliation(worker_b)
        assert nested == [True]
        assert res_b["status"] == "incomplete"
        orphans = proj.g.ro_query(
            "MATCH (w:ConsolidationWatermark) "
            "WHERE w.id STARTS WITH 'fold:' AND w.progressJson IS NOT NULL RETURN w.id, w.owner"
        ).result_set
        assert len(orphans) == 1 and orphans[0][1] is None

        recovered = run_retrospective_reconciliation(worker_a, force_full=True)
        assert recovered["duplicates_folded"] == 1
        assert set(mc._point_source_urls(proj, sid)) == {SRC_A, SRC_B, gamma}
    finally:
        worker_b.close()
        worker_a.close()


def test_r9_concurrent_progress_bump_blocks_atomic_watermark_advance(graph, monkeypatch):
    proj = graph._get_proj()
    _add_point(graph, LIMIT, SRC_A)
    wm_fn = mc._write_reconciliation_watermark
    bumped = []

    def bump_before_watermark(p, **kwargs):
        if not bumped:
            bumped.append(True)
            mc._graph_query(
                p.g,
                "MERGE (w:ConsolidationWatermark {id: 'reconciliation-pairs'}) "
                "SET w.progressJson = '{\"deferred\":[[\"x\",\"y\"]]}', "
                "w.progressVersion = coalesce(w.progressVersion, 0) + 1",
            )
        return wm_fn(p, **kwargs)

    monkeypatch.setattr(mc, "_write_reconciliation_watermark", bump_before_watermark)
    result = run_retrospective_reconciliation(graph)
    assert bumped == [True]
    assert result["status"] == "incomplete"
    assert mc._read_reconciliation_watermark(proj) is None


def test_r9_contended_citation_recovery_does_not_bump_progress_version(tmp_path, monkeypatch):
    db_path = str(tmp_path / "r9_cite_contend.db")
    log_path = str(tmp_path / "r9_cite_contend.jsonl")
    graph = TortoiseSDK(db_path, namespace="test_r9_cite_contend", event_log_path=log_path)
    try:
        proj = graph._get_proj()
        for url in (SRC_A, SRC_B):
            graph.register_source(url, "document")
        _add_point(graph, LIMIT, SRC_A, confidence=0.65)
        _add_point(graph, LIMIT, SRC_B)
        x = _add_point(graph, "Pine timeout is 10 seconds.", SRC_A)
        y = _add_point(graph, "Pine timeout is 90 seconds.", SRC_B)
        source_id = mc.ensure_consolidation_source(graph)
        with monkeypatch.context() as patch:
            patch.setattr(mc, "_cite_agent_source", lambda *a, **kw: None)
            r = mc._write_link(graph, "refutes", x, y, "Point", source_id)
        assert r["committed"] and not r["cited"]
        orig_claim = mc._claim_transfer

        def contend_citation(client, lease, locks):
            if lease["key"].startswith("citation:"):
                raise RuntimeError("transfer in progress")
            return orig_claim(client, lease, locks)

        monkeypatch.setattr(mc, "_claim_transfer", contend_citation)
        res = run_retrospective_reconciliation(graph)
        assert res["status"] == "incomplete"
        _, ver = mc._read_pair_progress_versioned(proj)
        assert ver == 0
    finally:
        graph.close()


def test_r9_late_durable_rejection_before_emit_not_overwritten(tmp_path, monkeypatch):
    from pathlib import Path

    db_path = str(tmp_path / "r9_late_rej.db")
    log_path = str(tmp_path / "r9_late_rej.jsonl")
    graph = TortoiseSDK(db_path, namespace="test_r9_late_rej", event_log_path=log_path)
    try:
        for url in (SRC_A, SRC_B):
            graph.register_source(url, "document")
        _add_point(graph, LIMIT, SRC_A, confidence=0.65)
        fid = _add_point(graph, LIMIT, SRC_B)
        orig_emit = graph._emit_event
        injected = []

        def reject_before_merge_emit(type_, payload=None, **kwargs):
            if type_ == "PointRevised" and kwargs.get("id") == fid and kwargs.get("dedup_reviewed") == "merge" and not injected:
                injected.append(True)
                with Path(log_path).open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps({
                        "type": "PointRevised",
                        "id": fid,
                        "dedup_reviewed": "reject",
                        "dedup_target_id": "manual",
                        "reviewed": True,
                    }) + "\n")
            return orig_emit(type_, payload, **kwargs)

        monkeypatch.setattr(graph, "_emit_event", reject_before_merge_emit)
        res = run_retrospective_reconciliation(graph)
        assert injected == [True]
        assert res["duplicates_folded"] == 0
        rec = mc._record_point_props(graph, [fid]).get(fid, {})
        assert (rec.get("dedup_reviewed"), rec.get("dedup_target_id"), rec.get("reviewed")) == (
            "reject", "manual", True,
        )
        assert _review_state(graph, fid) == ("reject", "manual", True)
    finally:
        graph.close()


@pytest.mark.parametrize("advisory", [False, True])
def test_r9_explicit_durable_target_clearance_blocks_fold_on_lagging_graph(
    tmp_path, advisory,
):
    from pathlib import Path

    db_path = str(tmp_path / f"r9_clear_{advisory}.db")
    log_path = str(tmp_path / f"r9_clear_{advisory}.jsonl")
    graph = TortoiseSDK(db_path, namespace=f"test_r9_clear_{advisory}", event_log_path=log_path)
    try:
        proj = graph._get_proj()
        for url in (SRC_A, SRC_B):
            graph.register_source(url, "document")
        _add_point(graph, LIMIT, SRC_A, confidence=0.65)
        fid = _add_point(graph, LIMIT, SRC_B)
        # Graph holds a stale target (optionally marked as advisory candidate).
        mc._graph_query(
            proj.g,
            "MATCH (p:Point {id:$id}) SET p.dedup_target_id='manual', p.dedup_candidate=$adv",
            {"id": fid, "adv": advisory},
        )
        with Path(log_path).open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "type": "PointRevised", "id": fid, "dedup_target_id": "manual",
            }) + "\n")
            fh.write(json.dumps({
                "type": "PointRevised", "id": fid, "dedup_target_id": None,
            }) + "\n")
        res = run_retrospective_reconciliation(graph)
        assert res["duplicates_folded"] == 0
        assert _review_state(graph, fid) == (None, None, None)
    finally:
        graph.close()


def test_r9_verification_lease_loss_preserves_pair_progress(tmp_path, monkeypatch):
    db_path = str(tmp_path / "r9_lease_loss.db")
    log_path = str(tmp_path / "r9_lease_loss.jsonl")
    graph = TortoiseSDK(db_path, namespace="test_r9_lease_loss", event_log_path=log_path)
    second_writer = TortoiseSDK(db_path, namespace="test_r9_lease_loss", event_log_path=log_path)
    try:
        proj = graph._get_proj()
        gamma = "https://gamma.example/report"
        for url in (SRC_A, SRC_B, gamma):
            graph.register_source(url, "document")
        sid = _add_point(graph, LIMIT, SRC_A, confidence=0.65)
        fid = _add_point(graph, LIMIT, SRC_B)
        orig_gq = mc._graph_query
        stole = []

        def steal_before_pin(g, query, params=None):
            if "SET w.progressJson = $data RETURN w.id" in query and not stole:
                stole.append(True)
                orig_gq(
                    g,
                    "MATCH (w:ConsolidationWatermark {id:$key}) SET w.owner='stolen'",
                    {"key": params["key"]},
                )
                second_writer._fold_source_evidence(fid, [SRC_B], [gamma])
            return orig_gq(g, query, params)

        with monkeypatch.context() as patch:
            patch.setattr(mc, "_graph_query", steal_before_pin)
            first = run_retrospective_reconciliation(graph)
        assert stole == [True]
        assert first["status"] == "incomplete"
        assert first["duplicates_folded"] == 0
        assert mc._read_pair_progress(proj).get("fold", {}).get("folded") == fid

        recovered = run_retrospective_reconciliation(graph, force_full=True)
        assert recovered["duplicates_folded"] == 1
        assert set(mc._point_source_urls(proj, sid)) == {SRC_A, SRC_B, gamma}
    finally:
        second_writer.close()
        graph.close()


def test_r9_second_crash_after_orphan_reopen_preserves_durable_retry(
    tmp_path, monkeypatch,
):
    class Crash(BaseException):
        pass

    db_path = str(tmp_path / "r9_second_crash.db")
    log_path = str(tmp_path / "r9_second_crash.jsonl")
    graph = TortoiseSDK(db_path, namespace="test_r9_second_crash", event_log_path=log_path)
    second_writer = TortoiseSDK(db_path, namespace="test_r9_second_crash", event_log_path=log_path)
    try:
        proj = graph._get_proj()
        gamma = "https://gamma.example/report"
        for url in (SRC_A, SRC_B, gamma):
            graph.register_source(url, "document")
        sid = _add_point(graph, LIMIT, SRC_A, confidence=0.65)
        fid = _add_point(graph, LIMIT, SRC_B)
        save = mc._save_pair_progress
        crashed = []

        def crash_on_clear(projection, progress):
            save(projection, progress)
            if not progress.get("fold") and not crashed:
                crashed.append(True)
                second_writer._fold_source_evidence(fid, [SRC_B], [gamma])
                raise Crash

        with monkeypatch.context() as patch:
            patch.setattr(mc, "_save_pair_progress", crash_on_clear)
            with pytest.raises(Crash):
                run_retrospective_reconciliation(graph)
        assert crashed == [True]

        orig_sources = mc._load_reconciliation_sources
        interrupted = []

        def crash_at_sources(*args, **kwargs):
            if not interrupted:
                interrupted.append(True)
                raise Crash
            return orig_sources(*args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(mc, "_load_reconciliation_sources", crash_at_sources)
            with pytest.raises(Crash):
                run_retrospective_reconciliation(graph, since="2199-01-01")
        assert interrupted == [True]
        assert mc._read_pair_progress(proj).get("deferred") == [sorted((sid, fid))]

        final = run_retrospective_reconciliation(graph, since="2199-01-01")
        assert final["duplicates_folded"] == 1
        assert set(mc._point_source_urls(proj, sid)) == {SRC_A, SRC_B, gamma}
    finally:
        second_writer.close()
        graph.close()


def test_r9_compatible_startup_recovery_does_not_displace_dirty_work(
    tmp_path, monkeypatch,
):
    db_path = str(tmp_path / "r9_compat_recover.db")
    log_path = str(tmp_path / "r9_compat_recover.jsonl")
    graph = TortoiseSDK(db_path, namespace="test_r9_compat_recover", event_log_path=log_path)
    try:
        proj = graph._get_proj()
        for url in (SRC_A, SRC_B):
            graph.register_source(url, "document")
        _add_point(graph, LIMIT, SRC_A, confidence=0.65)
        fid = _add_point(graph, LIMIT, SRC_B)
        update, get_point = graph._update_point, graph._get_point
        marked = []
        timed_out = []

        def mark(pid, **kwargs):
            res = update(pid, **kwargs)
            if kwargs.get("dedup_reviewed") == "merge" and not marked:
                marked.append(True)
            return res

        def read_point(pid):
            if marked and not timed_out and pid == fid:
                timed_out.append(True)
                raise TimeoutError("marker readback timed out")
            return get_point(pid)

        with monkeypatch.context() as patch:
            patch.setattr(graph, "_update_point", mark)
            patch.setattr(graph, "_get_point", read_point)
            first = run_retrospective_reconciliation(graph)
        assert marked == [True] and timed_out == [True]
        assert first["duplicates_folded"] == 0
        # Simulate graph-merged / record-unmerged compatible state so _recover_fold_marker returns True.
        orig_rec = mc._record_point_props
        monkeypatch.setattr(
            mc, "_record_point_props",
            lambda sdk, ids: {k: {**v, "dedup_reviewed": None, "dedup_target_id": None, "reviewed": None}
                              if k == fid else v for k, v in orig_rec(sdk, ids).items()},
        )
        _posting_points(graph, ["u"], "Pine timeout is 10 seconds.", SRC_A, "2090-01-01", in_scope="u")
        _posting_points(graph, ["v"], "Pine timeout is 20 seconds.", SRC_B, "2091-01-01")
        budget = ConsolidationBudget(max_reconciliation_points=1, max_reconciliation_pairs=1)
        mid = run_retrospective_reconciliation(graph, budget=budget, since="2089-01-01")
        assert [(a["claim_a_id"], a["claim_b_id"]) for a in mid["assessments"]] == [("u", "v")]
        assert mid["duplicates_folded"] == 0
        assert mc._read_pair_progress(proj).get("fold", {}).get("folded") == fid
    finally:
        graph.close()


def test_r9_malformed_nested_read_values_not_discarded(graph, monkeypatch):
    proj = graph._get_proj()
    _add_point(graph, LIMIT, SRC_A, confidence=0.65)
    fid = _add_point(graph, LIMIT, SRC_B)
    orig_fold = graph._fold_source_evidence

    def fail_after_attach(*args, **kwargs):
        orig_fold(*args, **kwargs)
        raise RuntimeError("interrupted after attach")

    with monkeypatch.context() as patch:
        patch.setattr(graph, "_fold_source_evidence", fail_after_attach)
        first = run_retrospective_reconciliation(graph)
    assert first["duplicates_folded"] == 0
    saved = mc._read_pair_progress(proj)
    assert saved["fold"]["folded"] == fid
    bad_url = next(iter(saved["fold"]["reads"]))
    saved["fold"]["reads"][bad_url] = []
    mc._save_pair_progress(proj, saved)

    dry = run_retrospective_reconciliation(graph, dry_run=True)
    assert dry["status"] == "incomplete"
    assert dry["folds"][0]["write_error"] == "RuntimeError"
    live = run_retrospective_reconciliation(graph)
    assert live["status"] == "incomplete"
    assert live["folds"][0]["write_error"] == "RuntimeError"
    assert mc._read_pair_progress(proj)["fold"]["reads"][bad_url] == []


def test_r10_stale_startup_recovery_preserves_newer_orphan_verification_journal(
    tmp_path, monkeypatch,
):
    import contextvars

    class Crash(BaseException):
        pass

    db_path = str(tmp_path / "r10_stale_rec.db")
    log_path = str(tmp_path / "r10_stale_rec.jsonl")
    worker_a = TortoiseSDK(db_path, namespace="test_r10_stale_rec", event_log_path=log_path)
    worker_b = TortoiseSDK(db_path, namespace="test_r10_stale_rec", event_log_path=log_path)
    try:
        proj = worker_a._get_proj()
        gamma = "https://gamma.example/report"
        delta = "https://delta.example/report"
        for url in (SRC_A, SRC_B, gamma, delta):
            worker_a.register_source(url, "document")
        sid = _add_point(worker_a, LIMIT, SRC_A, confidence=0.65)
        fid = _add_point(worker_a, LIMIT, SRC_B)
        update, get_point = worker_a._update_point, worker_a._get_point
        marked, timed_out = [], []

        def mark(pid, **kwargs):
            res = update(pid, **kwargs)
            if kwargs.get("dedup_reviewed") == "merge" and not marked:
                marked.append(True)
                worker_b._fold_source_evidence(fid, [SRC_B], [gamma])
            return res

        def read_point(pid):
            if marked and not timed_out and pid == fid:
                timed_out.append(True)
                raise TimeoutError("readback timeout")
            return get_point(pid)

        with monkeypatch.context() as patch:
            patch.setattr(worker_a, "_update_point", mark)
            patch.setattr(worker_a, "_get_point", read_point)
            first = run_retrospective_reconciliation(worker_a)
        assert first["duplicates_folded"] == 0
        claim = mc._claim_transfer
        save = mc._save_pair_progress
        nested = []

        def pause_a_before_recovery_claim(client, lease, locks):
            if client is worker_a and not nested:
                nested.append(True)

                def crash_b_after_clear(projection, progress):
                    save(projection, progress)
                    if not progress.get("fold"):
                        worker_b._fold_source_evidence(fid, [SRC_B, gamma], [delta])
                        raise Crash

                with monkeypatch.context() as inner:
                    inner.setattr(mc, "_claim_transfer", claim)
                    inner.setattr(mc, "_save_pair_progress", crash_b_after_clear)
                    with pytest.raises(Crash):
                        contextvars.Context().run(run_retrospective_reconciliation, worker_b)
            return claim(client, lease, locks)

        with monkeypatch.context() as patch:
            patch.setattr(mc, "_claim_transfer", pause_a_before_recovery_claim)
            res_a = run_retrospective_reconciliation(worker_a)
        assert nested == [True]
        assert res_a["status"] == "incomplete"
        orphans = proj.g.ro_query(
            "MATCH (w:ConsolidationWatermark) "
            "WHERE w.id STARTS WITH 'fold:' AND w.progressJson IS NOT NULL RETURN w.id, w.owner"
        ).result_set
        assert len(orphans) == 1 and orphans[0][1] is None

        recovered = run_retrospective_reconciliation(worker_b, since="2199-01-01")
        assert recovered["duplicates_folded"] == 1
        assert set(mc._point_source_urls(proj, sid)) == {SRC_A, SRC_B, gamma, delta}
    finally:
        worker_b.close()
        worker_a.close()


@pytest.mark.parametrize("mode", [
    "merge",
    "ordinary_compensation",
    "exact_compensation",
    "before_ordinary_compensation",
])
def test_r10_rejection_at_live_write_entry_not_overwritten_for_merge_or_compensation(
    tmp_path, monkeypatch, mode,
):
    from tortoise import live_write as lw

    db_path = str(tmp_path / f"r10_lw_{mode}.db")
    log_path = str(tmp_path / f"r10_lw_{mode}.jsonl")
    ns = f"test_r10_lw_{mode}"
    graph = TortoiseSDK(db_path, namespace=ns, event_log_path=log_path)
    second = TortoiseSDK(db_path, namespace=ns, event_log_path=log_path)
    try:
        for url in (SRC_A, SRC_B):
            graph.register_source(url, "document")
        sid = _add_point(graph, LIMIT, SRC_A, confidence=0.65)
        fid = _add_point(graph, LIMIT, SRC_B)

        def reject_concurrently():
            second._update_point(
                fid, dedup_reviewed="reject", dedup_target_id="manual", reviewed=True,
            )

        if mode == "merge":
            orig_write = lw.write
            injected = []

            def inject_at_write(event, **kwargs):
                if (
                    event.get("type") == "PointRevised"
                    and event.get("id") == fid
                    and event.get("dedup_reviewed") == "merge"
                    and not injected
                ):
                    injected.append(True)
                    reject_concurrently()
                return orig_write(event, **kwargs)

            monkeypatch.setattr(lw, "write", inject_at_write)
            res = run_retrospective_reconciliation(graph)
            assert injected == [True]
            assert res["duplicates_folded"] == 0
        else:
            assert graph._update_point(
                fid,
                _cas={"exact": {"dedup_reviewed": None, "dedup_target_id": None, "reviewed": None}},
                dedup_reviewed="merge", dedup_target_id=sid, reviewed=True,
            )
            if mode == "before_ordinary_compensation":
                reject_concurrently()
                res = graph._update_point(
                    fid,
                    _cas={"dedup_reviewed": "merge", "dedup_target_id": sid},
                    dedup_reviewed=None, dedup_target_id=None, reviewed=None,
                )
                assert res == {}
            else:
                orig_write = lw.write
                injected = []

                def inject_comp(event, **kwargs):
                    if (
                        event.get("type") == "PointRevised"
                        and event.get("id") == fid
                        and event.get("dedup_reviewed") is None
                        and not injected
                    ):
                        injected.append(True)
                        reject_concurrently()
                    return orig_write(event, **kwargs)

                monkeypatch.setattr(lw, "write", inject_comp)
                cas = (
                    {"dedup_reviewed": "merge", "dedup_target_id": sid}
                    if mode == "ordinary_compensation"
                    else {
                        "exact": {"dedup_reviewed": "merge", "dedup_target_id": sid, "reviewed": True},
                        "record_expected_merge_target": sid,
                    }
                )
                res = graph._update_point(
                    fid, _cas=cas, dedup_reviewed=None, dedup_target_id=None, reviewed=None,
                )
                assert injected == [True]
                assert res == {}

        rec = mc._record_point_props(graph, [fid]).get(fid, {})
        assert (rec.get("dedup_reviewed"), rec.get("dedup_target_id"), rec.get("reviewed")) == (
            "reject", "manual", True,
        )
        assert _review_state(graph, fid) == ("reject", "manual", True)
        with open(log_path, encoding="utf-8") as fh:
            events = [json.loads(line) for line in fh if line.strip()]
        fid_revs = [
            e.get("dedup_reviewed")
            for e in events
            if e.get("type") == "PointRevised" and e.get("id") == fid
        ]
        assert fid_revs[-1] == "reject"
    finally:
        second.close()
        graph.close()


@pytest.mark.parametrize("ev_type", ["DedupeRejected", "DedupeRecorded"])
@pytest.mark.parametrize("advisory", [False, True])
def test_r10_dedupe_snapshot_events_block_stale_fold(tmp_path, ev_type, advisory):
    db_path = str(tmp_path / f"r10_snap_{ev_type}_{advisory}.db")
    log_path = str(tmp_path / f"r10_snap_{ev_type}_{advisory}.jsonl")
    graph = TortoiseSDK(db_path, namespace=f"test_r10_snap_{ev_type}_{advisory}", event_log_path=log_path)
    try:
        proj = graph._get_proj()
        for url in (SRC_A, SRC_B):
            graph.register_source(url, "document")
        _add_point(graph, LIMIT, SRC_A, confidence=0.65)
        fid = _add_point(graph, LIMIT, SRC_B)
        mc._graph_query(
            proj.g,
            "MATCH (p:Point {id:$id}) SET p.dedup_target_id='manual', p.dedup_candidate=$adv",
            {"id": fid, "adv": advisory},
        )
        with open(log_path, "a", encoding="utf-8") as fh:
            if ev_type == "DedupeRejected":
                fh.write(json.dumps({
                    "type": "DedupeRejected",
                    "point": {"id": fid, "dedup_reviewed": "reject", "dedup_target_id": None, "reviewed": True},
                }) + "\n")
            else:
                fh.write(json.dumps({
                    "type": "PointRevised", "id": fid, "dedup_target_id": "manual",
                }) + "\n")
                fh.write(json.dumps({
                    "type": "DedupeRecorded",
                    "point": {"id": fid, "dedup_target_id": None},
                }) + "\n")
        res = run_retrospective_reconciliation(graph)
        assert res["duplicates_folded"] == 0
        expected = ("reject", None, True) if ev_type == "DedupeRejected" else (None, None, None)
        assert _review_state(graph, fid) == expected
    finally:
        graph.close()


def test_r10_crash_after_orphan_retry_persistence_before_delete_recovers(
    tmp_path, monkeypatch,
):
    class Crash(BaseException):
        pass

    db_path = str(tmp_path / "r10_orphan_persist.db")
    log_path = str(tmp_path / "r10_orphan_persist.jsonl")
    graph = TortoiseSDK(db_path, namespace="test_r10_orphan_persist", event_log_path=log_path)
    second_writer = TortoiseSDK(db_path, namespace="test_r10_orphan_persist", event_log_path=log_path)
    try:
        proj = graph._get_proj()
        gamma = "https://gamma.example/report"
        for url in (SRC_A, SRC_B, gamma):
            graph.register_source(url, "document")
        sid = _add_point(graph, LIMIT, SRC_A, confidence=0.65)
        fid = _add_point(graph, LIMIT, SRC_B)
        save = mc._save_pair_progress
        crashed = []

        def crash_on_clear(projection, progress):
            save(projection, progress)
            if not progress.get("fold") and not crashed:
                crashed.append(True)
                second_writer._fold_source_evidence(fid, [SRC_B], [gamma])
                raise Crash

        with monkeypatch.context() as patch:
            patch.setattr(mc, "_save_pair_progress", crash_on_clear)
            with pytest.raises(Crash):
                run_retrospective_reconciliation(graph)
        assert crashed == [True]

        crashed_persist = []

        def crash_after_persist(projection, progress):
            save(projection, progress)
            if progress.get("fold", {}).get("recheck") and not crashed_persist:
                crashed_persist.append(True)
                raise Crash

        with monkeypatch.context() as patch:
            patch.setattr(mc, "_save_pair_progress", crash_after_persist)
            with pytest.raises(Crash):
                run_retrospective_reconciliation(graph, since="2199-01-01")
        assert crashed_persist == [True]

        recovered = run_retrospective_reconciliation(graph, force_full=True)
        assert recovered["duplicates_folded"] == 1
        assert set(mc._point_source_urls(proj, sid)) == {SRC_A, SRC_B, gamma}
        leftover = proj.g.ro_query(
            "MATCH (w:ConsolidationWatermark) "
            "WHERE w.id STARTS WITH 'fold:' AND w.progressJson IS NOT NULL RETURN w.id"
        ).result_set
        assert leftover == []
    finally:
        second_writer.close()
        graph.close()


def test_r10_unrelated_duplicate_interruption_preserves_compatible_recovery_retry(
    tmp_path, monkeypatch,
):
    db_path = str(tmp_path / "r10_preserve.db")
    log_path = str(tmp_path / "r10_preserve.jsonl")
    graph = TortoiseSDK(db_path, namespace="test_r10_preserve", event_log_path=log_path)
    try:
        proj = graph._get_proj()
        for url in (SRC_A, SRC_B):
            graph.register_source(url, "document")
        sid = _add_point(graph, LIMIT, SRC_A, confidence=0.65)
        fid = _add_point(graph, LIMIT, SRC_B)
        update, get_point = graph._update_point, graph._get_point
        marked, timed_out = [], []

        def mark(pid, **kwargs):
            res = update(pid, **kwargs)
            if kwargs.get("dedup_reviewed") == "merge" and not marked:
                marked.append(True)
            return res

        def read_point(pid):
            if marked and not timed_out and pid == fid:
                timed_out.append(True)
                raise TimeoutError("readback timeout")
            return get_point(pid)

        with monkeypatch.context() as patch:
            patch.setattr(graph, "_update_point", mark)
            patch.setattr(graph, "_get_point", read_point)
            first = run_retrospective_reconciliation(graph)
        assert first["duplicates_folded"] == 0

        # Add an unrelated duplicate pair (u, v) and interrupt after its initial checkpoint.
        other_claim = "Pine timeout limit is 45 seconds."
        u = _add_point(graph, other_claim, SRC_A, confidence=0.65)
        v = _add_point(graph, other_claim, SRC_B)
        mc._graph_query(proj.g, "MATCH (p:Point {id:$id}) SET p.updatedAt='2090-01-01'", {"id": u})
        mc._graph_query(proj.g, "MATCH (p:Point {id:$id}) SET p.updatedAt='2091-01-01'", {"id": v})
        orig_rec = mc._record_point_props
        orig_fold_ev = graph._fold_source_evidence
        interrupted = []

        def fail_unrelated_fold(target_sid, *args, **kwargs):
            if target_sid in {u, v} and not interrupted:
                interrupted.append(True)
                raise RuntimeError("interrupted unrelated fold")
            return orig_fold_ev(target_sid, *args, **kwargs)

        budget = ConsolidationBudget(max_reconciliation_points=1, max_reconciliation_pairs=1)
        with monkeypatch.context() as patch:
            patch.setattr(
                mc, "_record_point_props",
                lambda sdk, ids: {
                    k: {**val, "dedup_reviewed": None, "dedup_target_id": None, "reviewed": None}
                    if k == fid else val
                    for k, val in orig_rec(sdk, ids).items()
                },
            )
            patch.setattr(graph, "_fold_source_evidence", fail_unrelated_fold)
            mid = run_retrospective_reconciliation(graph, budget=budget, since="2089-01-01")
        assert interrupted == [True]
        saved = mc._read_pair_progress(proj)
        assert saved.get("fold", {}).get("folded") == v
        assert [p.get("folded") for p in saved.get("preserved_folds", [])] == [fid]
        assert mid["duplicates_folded"] == 0

        # Follow-up scans must fold BOTH (u, v) and the preserved original pair (sid, fid).
        after_u = run_retrospective_reconciliation(graph, force_full=True)
        after_s = run_retrospective_reconciliation(graph, force_full=True)
        total_folded = after_u["duplicates_folded"] + after_s["duplicates_folded"]
        assert total_folded == 2
        assert _review_state(graph, fid) == ("merge", sid, True)
        assert _review_state(graph, v) == ("merge", u, True)
    finally:
        graph.close()


def test_r11_cutover_pg_append_vetoed_propagates_cleanly(tmp_path, monkeypatch, caplog):
    import logging

    from tortoise import live_write, monitoring, record_writer

    db_path = str(tmp_path / "r11_veto.db")
    log_path = str(tmp_path / "r11_veto.jsonl")
    graph = TortoiseSDK(db_path, namespace="test_r11_veto", event_log_path=log_path)
    try:
        graph.register_source(SRC_A, "document")
        fid = _add_point(graph, LIMIT, SRC_A)
        state = {"rolled_back": False, "closed": False}

        class _FakeConn:
            def rollback(self):
                state["rolled_back"] = True

            def close(self):
                state["closed"] = True

        monkeypatch.setattr(graph, "_pg_record_scope", lambda: ("org-test", "graph-test"))
        monkeypatch.setattr(live_write, "_record_owns_position", lambda **kw: True)
        monkeypatch.setattr(record_writer, "record_tenant_effective", lambda tenant=None: tenant or ("org-test", "graph-test"))
        monkeypatch.setattr(record_writer, "_default_connect", lambda dsn: _FakeConn())
        monkeypatch.setattr(record_writer, "_derive_record_embeddings_cached", lambda idx, rec: Mock(columns={}, skipped=None))
        monkeypatch.setattr(record_writer, "_breaker_is_open", lambda now=None: False)
        monkeypatch.setenv("TORTOISE_RECORD_DSN", "postgresql://unused/test")
        monkeypatch.setattr(record_writer, "_seed_savepoint_supported", lambda target: False)

        calls = []

        def _veto():
            calls.append(1)
            return len(calls) == 1

        before_failures = dict(monitoring.metrics().get("record_write_failures") or {})
        write_sink: list = []
        with caplog.at_level(logging.WARNING):
            res = graph._emit_event(
                "PointRevised",
                id=fid,
                write_sink=write_sink,
                _before_durable_write=_veto,
                dedup_reviewed="merge",
            )
        after_failures = dict(monitoring.metrics().get("record_write_failures") or {})
        assert res is None
        assert calls == [1, 1]
        assert write_sink == []
        assert state["rolled_back"] is True
        assert state["closed"] is True
        assert after_failures == before_failures
        assert "RECORD_WRITES_LOST" not in caplog.text
        assert "NEITHER store" not in caplog.text
    finally:
        graph.close()


def test_r11_dual_write_journal_fold_dedupe_events(tmp_path, monkeypatch):
    db_path = str(tmp_path / "r11_dual.db")
    log_path = str(tmp_path / "r11_dual.jsonl")
    graph = TortoiseSDK(db_path, namespace="test_r11_dual", event_log_path=log_path)
    try:
        graph.register_source(SRC_A, "document")
        graph.register_source(SRC_B, "document")
        sid1 = _add_point(graph, LIMIT, SRC_B, confidence=0.65)
        fid1 = _add_point(graph, LIMIT, SRC_A)
        mc._graph_query(
            graph._get_proj().g,
            "MATCH (p:Point {id:$id}) SET p.dedup_candidate=true, p.dedup_target_id=$sid",
            {"id": fid1, "sid": sid1},
        )
        fid2 = _add_point(graph, "Pine timeout limit is 45 seconds.", SRC_A)
        fid3 = _add_point(graph, "Cedar batch limit is 10 items.", SRC_A)
        graph._approve_merge(fid1, action="reject")
        graph._emit_event("PointRevised", id=fid2, dedup_target_id="manual")
        graph._emit_event(
            "DedupeRecorded",
            id=fid2,
            point={"id": fid2, "dedup_target_id": None},
        )
        graph._emit_event("PointRevised", id=fid3, dedup_target_id="manual")
        graph._emit_event(
            "DedupeRecorded",
            id=fid3,
            point={"id": fid3, "dedup_target_id": None},
        )
        monkeypatch.setattr(graph, "_pg_record_scope", lambda: ("org-test", "graph-test"))
        monkeypatch.setattr(graph, "_journal_live_state", lambda: True)
        monkeypatch.setattr(
            graph,
            "_lookup_nodes_in_record",
            lambda ids, labels=("Point",): {
                fid1: ("Point", {"id": fid1, "dedup_reviewed": None, "dedup_target_id": None, "reviewed": None}),
                fid2: ("Point", {"id": fid2, "dedup_reviewed": None, "reviewed": None}),
                fid3: ("Point", {"id": fid3, "dedup_reviewed": None, "dedup_target_id": "manual", "reviewed": None}),
            },
        )
        props = mc._record_point_props(graph, [fid1, fid2, fid3])
        assert props[fid1].get("dedup_reviewed") == "reject"
        assert props[fid1].get("reviewed") is True
        assert props[fid2].get("dedup_target_id") is None
        assert props[fid3].get("dedup_target_id") is None
    finally:
        graph.close()


def test_r11_three_pair_consecutive_recovery_displacement_folds_all(tmp_path, monkeypatch):
    db_path = str(tmp_path / "r11_three.db")
    log_path = str(tmp_path / "r11_three.jsonl")
    graph = TortoiseSDK(db_path, namespace="test_r11_three", event_log_path=log_path)
    try:
        proj = graph._get_proj()
        for url in (SRC_A, SRC_B):
            graph.register_source(url, "document")
        sid = _add_point(graph, LIMIT, SRC_A, confidence=0.65)
        fid = _add_point(graph, LIMIT, SRC_B)
        log = graph._get_event_log()
        orig_append = log.append
        failed_ids: set[str] = set()

        def fail_once_merge(ev):
            if ev.get("type") == "PointRevised" and ev.get("dedup_reviewed") == "merge":
                pid = str(ev.get("id"))
                if pid not in failed_ids:
                    failed_ids.add(pid)
                    raise OSError("disk full")
            return orig_append(ev)

        with monkeypatch.context() as patch:
            patch.setattr(log, "append", fail_once_merge)
            r1 = run_retrospective_reconciliation(graph)
        assert r1["duplicates_folded"] == 0
        assert fid in failed_ids

        # Pair 2 (u, v) displaces (sid, fid) into preserved_folds, then fails append.
        c2 = "Pine timeout limit is 45 seconds."
        u = _add_point(graph, c2, SRC_A, confidence=0.65)
        v = _add_point(graph, c2, SRC_B)
        mc._graph_query(proj.g, "MATCH (p:Point {id:$id}) SET p.updatedAt='2090-01-01'", {"id": u})
        mc._graph_query(proj.g, "MATCH (p:Point {id:$id}) SET p.updatedAt='2091-01-01'", {"id": v})
        budget = ConsolidationBudget(max_reconciliation_points=1, max_reconciliation_pairs=1)
        with monkeypatch.context() as patch:
            patch.setattr(log, "append", fail_once_merge)
            r2 = run_retrospective_reconciliation(graph, budget=budget, since="2089-01-01")
        assert r2["duplicates_folded"] == 0
        assert v in failed_ids
        s2 = mc._read_pair_progress(proj)
        assert s2["fold"]["folded"] == v
        assert [p["folded"] for p in s2["preserved_folds"]] == [fid]

        # Pair 3 (x, y) displaces (u, v); BOTH (sid, fid) and (u, v) must remain preserved.
        c3 = "Cedar batch limit is 10 items."
        x = _add_point(graph, c3, SRC_A, confidence=0.65)
        y = _add_point(graph, c3, SRC_B)
        mc._graph_query(proj.g, "MATCH (p:Point {id:$id}) SET p.updatedAt='2092-01-01'", {"id": x})
        mc._graph_query(proj.g, "MATCH (p:Point {id:$id}) SET p.updatedAt='2093-01-01'", {"id": y})
        r3 = run_retrospective_reconciliation(graph, budget=budget, since="2091-06-01")
        assert r3["duplicates_folded"] == 1
        s3 = mc._read_pair_progress(proj)
        assert [s3["fold"]["folded"]] + [p["folded"] for p in s3.get("preserved_folds", [])] == [fid, v]

        # Malformed preserved_folds fails closed in both dry_run and live.
        bad_payload = {**s3, "preserved_folds": [{"survivor": sid, "folded": fid, "reads": []}]}
        mc._save_pair_progress(proj, bad_payload)
        assert run_retrospective_reconciliation(graph, dry_run=True)["status"] == "incomplete"
        assert run_retrospective_reconciliation(graph, dry_run=False)["status"] == "incomplete"
        mc._save_pair_progress(proj, s3)

        r4 = run_retrospective_reconciliation(graph, force_full=True)
        r5 = run_retrospective_reconciliation(graph, force_full=True)
        assert r3["duplicates_folded"] + r4["duplicates_folded"] + r5["duplicates_folded"] == 3
        assert _review_state(graph, fid) == ("merge", sid, True)
        assert _review_state(graph, v) == ("merge", u, True)
        assert _review_state(graph, y) == ("merge", x, True)
        assert mc._read_pair_progress(proj) == {}
    finally:
        graph.close()


def test_r11_shared_survivor_folds_ahead_of_preserved_retry(tmp_path, monkeypatch):
    # Case A: third duplicate v folds into survivor sid ahead of preserved (sid, fid).
    dir_a = tmp_path / "case_a"
    dir_a.mkdir()
    db_a = str(dir_a / "r11_shared_a.db")
    log_a = str(dir_a / "r11_shared_a.jsonl")
    graph_a = TortoiseSDK(db_a, namespace="test_r11_shared_a", event_log_path=log_a)
    try:
        proj = graph_a._get_proj()
        src_c = "https://gamma.example/report"
        for url in (SRC_A, SRC_B, src_c):
            graph_a.register_source(url, "document")
        sid = _add_point(graph_a, LIMIT, SRC_A, confidence=0.65)
        fid = _add_point(graph_a, LIMIT, SRC_B)
        log = graph_a._get_event_log()
        orig_append = log.append
        failed = []

        def fail_first_merge(ev):
            if ev.get("type") == "PointRevised" and ev.get("dedup_reviewed") == "merge" and not failed:
                failed.append(ev.get("id"))
                raise OSError("disk full")
            return orig_append(ev)

        with monkeypatch.context() as patch:
            patch.setattr(log, "append", fail_first_merge)
            assert run_retrospective_reconciliation(graph_a)["duplicates_folded"] == 0
        assert failed == [fid]

        v = _add_point(graph_a, LIMIT, src_c, confidence=0.45)
        mc._graph_query(proj.g, "MATCH (p:Point {id:$id}) SET p.updatedAt='2090-01-01'", {"id": v})
        budget = ConsolidationBudget(max_reconciliation_points=1, max_reconciliation_pairs=1)
        r2 = run_retrospective_reconciliation(graph_a, budget=budget, since="2089-01-01")
        assert r2["duplicates_folded"] == 1
        assert _review_state(graph_a, v) == ("merge", sid, True)
        r3 = run_retrospective_reconciliation(graph_a, force_full=True)
        assert r3["duplicates_folded"] == 1
        assert _review_state(graph_a, fid) == ("merge", sid, True)
        assert set(mc._point_source_urls(proj, sid)) == {SRC_A, SRC_B, src_c}
    finally:
        graph_a.close()

    # Case B: higher-confidence v would fold sid into v; deferred until preserved (sid, fid) completes.
    dir_b = tmp_path / "case_b"
    dir_b.mkdir()
    db_b = str(dir_b / "r11_shared_b.db")
    log_b = str(dir_b / "r11_shared_b.jsonl")
    graph_b = TortoiseSDK(db_b, namespace="test_r11_shared_b", event_log_path=log_b)
    try:
        proj = graph_b._get_proj()
        src_c = "https://gamma.example/report"
        src_d = "https://delta.example/report"
        src_e = "https://epsilon.example/report"
        for url in (SRC_A, SRC_B, src_c, src_d, src_e):
            graph_b.register_source(url, "document")
        sid = _add_point(graph_b, LIMIT, SRC_A, confidence=0.65)
        fid = _add_point(graph_b, LIMIT, SRC_B)
        log = graph_b._get_event_log()
        orig_append = log.append
        failed = []

        def fail_first_merge_b(ev):
            if ev.get("type") == "PointRevised" and ev.get("dedup_reviewed") == "merge" and not failed:
                failed.append(ev.get("id"))
                raise OSError("disk full")
            return orig_append(ev)

        with monkeypatch.context() as patch:
            patch.setattr(log, "append", fail_first_merge_b)
            assert run_retrospective_reconciliation(graph_b)["duplicates_folded"] == 0
        assert failed == [fid]

        # Give v 3 sources so v outranks sid (which holds SRC_A + SRC_B) and attempts to fold sid into v.
        v = _add_point(graph_b, LIMIT, src_c, confidence=0.95)
        graph_b._fold_source_evidence(v, [src_c], [src_d, src_e])
        mc._graph_query(proj.g, "MATCH (p:Point {id:$id}) SET p.updatedAt='2090-01-01'", {"id": v})
        budget = ConsolidationBudget(max_reconciliation_points=1, max_reconciliation_pairs=1)
        r2 = run_retrospective_reconciliation(graph_b, budget=budget, since="2089-01-01")
        assert r2["duplicates_folded"] == 0
        assert any(a.get("action") == "deferred_for_preserved_fold" for a in r2["assessments"])
        r3 = run_retrospective_reconciliation(graph_b, force_full=True)
        r4 = run_retrospective_reconciliation(graph_b, force_full=True)
        assert r3["duplicates_folded"] + r4["duplicates_folded"] == 2
        assert _review_state(graph_b, fid) == ("merge", sid, True)
        assert _review_state(graph_b, sid) == ("merge", v, True)
        assert set(mc._point_source_urls(proj, v)) == {SRC_A, SRC_B, src_c, src_d, src_e}
    finally:
        graph_b.close()


def test_r11_crash_after_non_orphan_reopen_recovers_on_since_scan(tmp_path, monkeypatch):
    class Crash(BaseException):
        pass

    db_path = str(tmp_path / "r11_reopen.db")
    log_path = str(tmp_path / "r11_reopen.jsonl")
    graph = TortoiseSDK(db_path, namespace="test_r11_reopen", event_log_path=log_path)
    second_writer = TortoiseSDK(db_path, namespace="test_r11_reopen", event_log_path=log_path)
    try:
        proj = graph._get_proj()
        gamma = "https://gamma.example/report"
        for url in (SRC_A, SRC_B, gamma):
            graph.register_source(url, "document")
        sid = _add_point(graph, LIMIT, SRC_A, confidence=0.65)
        fid = _add_point(graph, LIMIT, SRC_B)
        orig_update, orig_get = graph._update_point, graph._get_point
        marked, r1_crashed = [], []

        def mark(pid, **kwargs):
            res = orig_update(pid, **kwargs)
            if kwargs.get("dedup_reviewed") == "merge" and not marked:
                marked.append(True)
            return res

        def read_point(pid):
            if marked and not r1_crashed and pid == fid:
                r1_crashed.append(True)
                raise Crash("simulated hard crash before orphan pin")
            return orig_get(pid)

        with monkeypatch.context() as patch:
            patch.setattr(graph, "_update_point", mark)
            patch.setattr(graph, "_get_point", read_point)
            with pytest.raises(Crash):
                run_retrospective_reconciliation(graph)
        assert marked == [True]
        assert r1_crashed == [True]
        pre_r2 = mc._read_pair_progress(proj)
        assert pre_r2.get("fold", {}).get("folded") == fid
        assert pre_r2.get("fold", {}).get("recheck") is None
        # Verify no fold:<hash> orphan exists (non-orphan recovery path).
        orphans = proj.g.ro_query(
            "MATCH (w:ConsolidationWatermark) "
            "WHERE w.id STARTS WITH 'fold:' AND w.progressJson IS NOT NULL RETURN w.id"
        ).result_set
        assert orphans == []
        # Concurrent source lands on fid before recovery reopens it.
        second_writer._fold_source_evidence(fid, [SRC_B], [gamma])

        orig_load_src = mc._load_reconciliation_sources
        crashed = []

        def crash_on_load_sources(projection, ids):
            if not crashed:
                crashed.append(True)
                raise Crash
            return orig_load_src(projection, ids)

        with monkeypatch.context() as patch:
            patch.setattr(mc, "_load_reconciliation_sources", crash_on_load_sources)
            with pytest.raises(Crash):
                run_retrospective_reconciliation(graph, since="2199-01-01")
        assert crashed == [True]
        saved = mc._read_pair_progress(proj)
        assert saved.get("fold", {}).get("recheck") is True

        r3 = run_retrospective_reconciliation(graph, since="2199-01-01")
        assert r3["duplicates_folded"] == 1
        assert _review_state(graph, fid) == ("merge", sid, True)
        assert set(mc._point_source_urls(proj, sid)) == {SRC_A, SRC_B, gamma}
    finally:
        second_writer.close()
        graph.close()


def test_r11_cutover_pg_explicit_target_clear_detected(tmp_path, monkeypatch):
    import contextlib

    db_path = str(tmp_path / "r11_pg_clear.db")
    graph = TortoiseSDK(db_path, namespace="test_r11_pg_clear")
    try:
        rows_holder: list[list[tuple[str, dict]]] = [[]]

        class _FakeCur:
            def execute(self, sql, params):
                assert "public.journal_event" in sql
                assert params == ("org-test", "graph-test", "pt-1", "pt-1")

            def fetchall(self):
                return list(rows_holder[0])

        @contextlib.contextmanager
        def _fake_scope(org_id):
            yield object(), _FakeCur()

        monkeypatch.setattr(graph, "_pg_record_scope", lambda: ("org-test", "graph-test"))
        monkeypatch.setattr(graph, "_journal_live_state", lambda: False)
        monkeypatch.setattr(graph, "_scoped_pg_record", _fake_scope)

        rows_holder[0] = [
            ("PointAdded", {"point": {"id": "pt-1"}}),
            ("PointRevised", {"id": "pt-1", "dedup_target_id": None}),
        ]
        assert mc._record_had_explicit_target_clear(graph, "pt-1") is True

        rows_holder[0] = [
            ("PointAdded", {"point": {"id": "pt-1"}}),
            ("PointRevised", {"id": "pt-1", "dedup_target_id": None}),
            ("DedupeRecorded", {"id": "pt-1", "point": {"id": "pt-1", "dedup_target_id": "other"}}),
        ]
        assert mc._record_had_explicit_target_clear(graph, "pt-1") is False

        rows_holder[0] = [
            ("PointAdded", {"point": {"id": "pt-1"}}),
            ("DedupeRecorded", {"id": "pt-1", "point": {"id": "pt-1", "dedup_target_id": None}}),
        ]
        assert mc._record_had_explicit_target_clear(graph, "pt-1") is True
    finally:
        graph.close()


@pytest.mark.skipif(
    not os.environ.get("TEST_RECORD_DB_URI"),
    reason="TEST_RECORD_DB_URI not set — live Postgres cut-over fold CAS leg",
)
def test_r11_live_postgres_cutover_pg_fold_cas_row_lock_and_target_clear(
    tmp_path, monkeypatch, caplog,
):
    import logging
    import threading
    from contextlib import closing

    pytest.importorskip("psycopg2")
    from tests.test_16228_direct_edge_endpoint_types import _app_conn
    from tests.test_17659_consolidation_recovery import _enable_pg
    from tortoise import monitoring, record_serve

    db_path = str(tmp_path / "r11_live_pg.db")
    log_path = str(tmp_path / "r11_live_pg.jsonl")
    graph = TortoiseSDK(db_path, namespace="test_r11_live_pg", event_log_path=log_path)
    second = TortoiseSDK(db_path, namespace="test_r11_live_pg", event_log_path=log_path)
    try:
        graph.register_source(SRC_A, "document")
        graph.register_source(SRC_B, "document")
        _add_point(graph, LIMIT, SRC_A, confidence=0.65)
        fid = _add_point(graph, LIMIT, SRC_B)
        tenant = _enable_pg(graph, monkeypatch, allocate=True)
        second._bind_record_tenant(*tenant)

        # Part 1: Verify explicit target clear against real cut-over public.journal_event.
        assert mc._record_had_explicit_target_clear(graph, fid) is False
        assert graph._update_point(fid, dedup_target_id="manual-target")
        assert mc._record_had_explicit_target_clear(graph, fid) is False
        assert graph._update_point(fid, dedup_target_id=None)
        assert mc._record_had_explicit_target_clear(graph, fid) is True
        src_c = "https://gamma.example/report"
        graph.register_source(src_c, "document")
        graph._fold_source_evidence(fid, [SRC_B], [src_c])
        assert mc._record_had_explicit_target_clear(graph, fid) is True

        # Part 2: Concurrent human reject racing against a fold CAS merge on cut-over PG.
        fid2 = _add_point(graph, "Oak batch limit is 10 items.", SRC_B)
        sid2 = _add_point(graph, "Oak batch limit is 10 items.", SRC_A, confidence=0.65)
        pts2, _ = mc._load_reconciliation_points(graph._get_proj(), ids=[sid2, fid2])
        by_id2 = {p["id"]: p for p in pts2}
        surv_snap = by_id2[sid2]
        fold_snap = by_id2[fid2]
        before_failures = dict(monitoring.metrics().get("record_write_failures") or {})
        entered_guard = threading.Event()
        release_guard = threading.Event()
        orig_check = graph._check_fold_cas_record
        paused = []

        def pausing_check(point_id, cas, **kw):
            if kw.get("pg_conn") is not None and not paused:
                paused.append(True)
                entered_guard.set()
                release_guard.wait(timeout=10)
            return orig_check(point_id, cas, **kw)

        monkeypatch.setattr(graph, "_check_fold_cas_record", pausing_check)
        results: dict[str, object] = {}
        errors: list[BaseException] = []

        def run_merge():
            try:
                results["merge"] = graph._update_point(
                    fid2,
                    _cas={"survivor_id": sid2, "survivor": surv_snap, "folded": fold_snap},
                    dedup_reviewed="merge",
                    dedup_target_id=sid2,
                    reviewed=True,
                )
            except BaseException as exc:
                errors.append(exc)

        def run_reject():
            try:
                assert entered_guard.wait(timeout=10)
                results["reject"] = second._update_point(
                    fid2,
                    dedup_reviewed="reject",
                    dedup_target_id="manual",
                    reviewed=True,
                )
            except BaseException as exc:
                errors.append(exc)

        with caplog.at_level(logging.WARNING):
            t_merge = threading.Thread(target=run_merge)
            t_reject = threading.Thread(target=run_reject)
            t_merge.start()
            t_reject.start()
            # Give reject thread a moment to block on the FOR UPDATE row lock (or fail if unlocked).
            time.sleep(0.3)
            release_guard.set()
            t_merge.join(30)
            t_reject.join(30)
        assert not errors, errors
        assert paused == [True]
        assert not t_merge.is_alive() and not t_reject.is_alive()
        after_failures = dict(monitoring.metrics().get("record_write_failures") or {})
        assert after_failures == before_failures
        assert "RECORD_WRITES_LOST" not in caplog.text
        assert _review_state(graph, fid2) == ("reject", "manual", True)
        with closing(_app_conn()) as conn:
            pg_pt2 = record_serve.read_node(
                conn, org_id=tenant[0], graph_id=tenant[1], label="Point", key=fid2,
            )
        assert pg_pt2 is not None
        assert (pg_pt2.get("dedup_reviewed"), pg_pt2.get("dedup_target_id"), pg_pt2.get("reviewed")) == (
            "reject", "manual", True,
        )

        # Now run a second race where reject commits strictly BEFORE the merge's locked PG check.
        fid3 = _add_point(graph, "Elm retry limit is 3 tries.", SRC_B)
        sid3 = _add_point(graph, "Elm retry limit is 3 tries.", SRC_A, confidence=0.65)
        pts3, _ = mc._load_reconciliation_points(graph._get_proj(), ids=[sid3, fid3])
        by_id3 = {p["id"]: p for p in pts3}
        injected = []

        def reject_before_pg_check(point_id, cas, **kw):
            if kw.get("pg_conn") is None and not injected:
                injected.append(True)
                ok = orig_check(point_id, cas, **kw)
                second._update_point(
                    fid3,
                    dedup_reviewed="reject",
                    dedup_target_id="manual-veto",
                    reviewed=True,
                )
                return ok
            return orig_check(point_id, cas, **kw)

        monkeypatch.setattr(graph, "_check_fold_cas_record", reject_before_pg_check)
        with caplog.at_level(logging.WARNING):
            veto_res = graph._update_point(
                fid3,
                _cas={
                    "survivor_id": sid3,
                    "survivor": by_id3[sid3],
                    "folded": by_id3[fid3],
                },
                dedup_reviewed="merge",
                dedup_target_id=sid3,
                reviewed=True,
            )
        assert injected == [True]
        assert veto_res == {}
        assert _review_state(graph, fid3) == ("reject", "manual-veto", True)
        with closing(_app_conn()) as conn:
            pg_pt = record_serve.read_node(
                conn, org_id=tenant[0], graph_id=tenant[1], label="Point", key=fid3,
            )
        assert pg_pt is not None
        assert (pg_pt.get("dedup_reviewed"), pg_pt.get("dedup_target_id"), pg_pt.get("reviewed")) == (
            "reject", "manual-veto", True,
        )
        assert dict(monitoring.metrics().get("record_write_failures") or {}) == before_failures
        assert "RECORD_WRITES_LOST" not in caplog.text
    finally:
        second.close()
        graph.close()


def test_r12_evidence_fold_preserves_explicit_target_clear_jsonl_and_cutover_pg(
    tmp_path, monkeypatch,
):
    import contextlib

    db_path = str(tmp_path / "r12_evfold.db")
    log_path = str(tmp_path / "r12_evfold.jsonl")
    graph = TortoiseSDK(db_path, namespace="test_r12_evfold", event_log_path=log_path)
    try:
        proj = graph._get_proj()
        src_c = "https://gamma.example/report"
        src_d = "https://delta.example/report"
        src_e = "https://epsilon.example/report"
        for url in (SRC_A, SRC_B, src_c, src_d, src_e):
            graph.register_source(url, "document")
        sid = _add_point(graph, LIMIT, SRC_A, confidence=0.65)
        # Keep sid outranking fid after src_c is folded onto fid so fid is the folded candidate.
        graph._fold_source_evidence(sid, [SRC_A], [src_d, src_e])
        fid = _add_point(graph, LIMIT, SRC_B)

        # Embedded JSONL E2E: explicit clear survives subsequent evidence-fold PointAdded.
        assert graph._update_point(fid, dedup_target_id=None)
        assert mc._record_had_explicit_target_clear(graph, fid) is True
        graph._fold_source_evidence(fid, [SRC_B], [src_c])
        assert mc._record_had_explicit_target_clear(graph, fid) is True
        mc._graph_query(
            proj.g,
            "MATCH (p:Point {id:$id}) SET p.dedup_candidate=true, p.dedup_target_id=$sid",
            {"id": fid, "sid": sid},
        )
        res = run_retrospective_reconciliation(graph)
        assert res["duplicates_folded"] == 0
        assert _review_state(graph, fid) == (None, None, None)

        # Cut-over PG public.journal_event unit mock.
        rows_holder: list[list[tuple[str, dict]]] = [[]]

        class _FakeCur:
            def execute(self, sql, params):
                assert "public.journal_event" in sql
                assert params == ("org-test", "graph-test", "pt-1", "pt-1")

            def fetchall(self):
                return list(rows_holder[0])

        @contextlib.contextmanager
        def _fake_scope(org_id):
            yield object(), _FakeCur()

        monkeypatch.setattr(graph, "_pg_record_scope", lambda: ("org-test", "graph-test"))
        monkeypatch.setattr(graph, "_journal_live_state", lambda: False)
        monkeypatch.setattr(graph, "_scoped_pg_record", _fake_scope)

        rows_holder[0] = [
            ("PointAdded", {"point": {"id": "pt-1"}}),
            ("PointRevised", {"id": "pt-1", "dedup_target_id": None}),
            ("PointAdded", {"point": {"id": "pt-1", "evidence_fold": True}}),
        ]
        assert mc._record_had_explicit_target_clear(graph, "pt-1") is True

        rows_holder[0] = [
            ("PointAdded", {"point": {"id": "pt-1"}}),
            ("PointRevised", {"id": "pt-1", "dedup_target_id": None}),
            ("PointAdded", {"point": {"id": "pt-1", "evidence_fold": True, "dedup_target_id": "other"}}),
        ]
        assert mc._record_had_explicit_target_clear(graph, "pt-1") is False

        rows_holder[0] = [
            ("PointAdded", {"point": {"id": "pt-1"}}),
            ("PointRevised", {"id": "pt-1", "dedup_target_id": None}),
            ("PointAdded", {"point": {"id": "pt-1"}}),
        ]
        assert mc._record_had_explicit_target_clear(graph, "pt-1") is False
    finally:
        graph.close()


def test_r12_duplicate_fold_and_preserved_folds_entry_preserves_recheck_and_clears_progress(
    tmp_path, monkeypatch,
):
    # Failure case (Probe P1-3d-1b): stale duplicate in preserved_folds must not clobber recheck=True.
    dir_fail = tmp_path / "dup_fail"
    dir_fail.mkdir()
    g_fail = TortoiseSDK(
        str(dir_fail / "fail.db"),
        namespace="test_r12_dup_fail",
        event_log_path=str(dir_fail / "fail.jsonl"),
    )
    try:
        proj = g_fail._get_proj()
        for url in (SRC_A, SRC_B):
            g_fail.register_source(url, "document")
        sid = _add_point(g_fail, LIMIT, SRC_A, confidence=0.65)
        fid = _add_point(g_fail, LIMIT, SRC_B)
        log = g_fail._get_event_log()
        orig_append = log.append

        def fail_merge(ev):
            if ev.get("type") == "PointRevised" and ev.get("dedup_reviewed") == "merge":
                raise OSError("disk full")
            return orig_append(ev)

        with monkeypatch.context() as patch:
            patch.setattr(log, "append", fail_merge)
            assert run_retrospective_reconciliation(g_fail)["duplicates_folded"] == 0
        base_saved = mc._read_pair_progress(proj)
        base_fold = dict(base_saved["fold"])
        stale_fold = {k: v for k, v in base_fold.items() if k != "recheck"}
        mc._save_pair_progress(
            proj,
            {
                **base_saved,
                "fold": {**stale_fold, "recheck": True},
                "preserved_folds": [stale_fold],
            },
        )
        with monkeypatch.context() as patch:
            patch.setattr(log, "append", fail_merge)
            r_fail = run_retrospective_reconciliation(g_fail)
        assert r_fail["duplicates_folded"] == 0
        after_fail = mc._read_pair_progress(proj)
        assert after_fail["fold"].get("recheck") is True
        assert not after_fail.get("preserved_folds")
        assert _review_state(g_fail, fid) == ("merge", sid, True)
    finally:
        g_fail.close()

    # Success case (Probe P1-3d-1): stale duplicate in preserved_folds must not survive completion.
    dir_ok = tmp_path / "dup_ok"
    dir_ok.mkdir()
    g_ok = TortoiseSDK(
        str(dir_ok / "ok.db"),
        namespace="test_r12_dup_ok",
        event_log_path=str(dir_ok / "ok.jsonl"),
    )
    try:
        proj = g_ok._get_proj()
        for url in (SRC_A, SRC_B):
            g_ok.register_source(url, "document")
        sid = _add_point(g_ok, LIMIT, SRC_A, confidence=0.65)
        fid = _add_point(g_ok, LIMIT, SRC_B)
        log = g_ok._get_event_log()
        orig_append = log.append

        def fail_once(ev):
            if ev.get("type") == "PointRevised" and ev.get("dedup_reviewed") == "merge":
                raise OSError("disk full")
            return orig_append(ev)

        with monkeypatch.context() as patch:
            patch.setattr(log, "append", fail_once)
            assert run_retrospective_reconciliation(g_ok)["duplicates_folded"] == 0
        base_saved = mc._read_pair_progress(proj)
        base_fold = dict(base_saved["fold"])
        stale_fold = {k: v for k, v in base_fold.items() if k != "recheck"}
        mc._save_pair_progress(
            proj,
            {
                **base_saved,
                "fold": {**stale_fold, "recheck": True},
                "preserved_folds": [stale_fold],
            },
        )
        r_ok = run_retrospective_reconciliation(g_ok)
        assert r_ok["duplicates_folded"] == 1
        assert r_ok["pairs_truncated"] is False
        assert mc._read_pair_progress(proj) == {}
        assert _review_state(g_ok, fid) == ("merge", sid, True)
    finally:
        g_ok.close()


def _read_journal_new_names(journal_path: str, start_offset: int) -> tuple[list[str], int]:
    from tests._embedded import _GRAPH_NAME_RE

    try:
        size = os.path.getsize(journal_path)
    except OSError:
        return [], start_offset
    if size <= start_offset:
        return [], start_offset
    try:
        with open(journal_path, "rb") as fh:
            fh.seek(start_offset)
            chunk = fh.read(size - start_offset)
    except OSError:
        return [], start_offset
    last_nl = chunk.rfind(b"\n")
    if last_nl < 0:
        return [], start_offset
    complete = chunk[: last_nl + 1]
    names: list[str] = []
    for raw_line in complete.decode("utf-8", errors="replace").split("\n")[:-1]:
        line = raw_line[:-1] if raw_line.endswith("\r") else raw_line
        if line and len(line) <= 256 and _GRAPH_NAME_RE.fullmatch(line):
            names.append(line)
    return names, start_offset + len(complete)


def _reclaim_journaled_server_graphs(state: dict) -> list[str]:
    from tests._embedded import (
        _drop_one_graph,
        _journal_instance,
        _owned_names,
        _uri_instance_key,
    )

    jpath = state["journal_path"]
    bound = _journal_instance(jpath)
    target = _uri_instance_key(state["uri"])
    if bound is not None and bound != target:
        return []
    pending = state.setdefault("pending", set())
    try:
        after_size = os.path.getsize(jpath)
    except OSError:
        return []
    start_offset = state.get("offset", 0)
    seen = state["seen"]
    reclaimed = state.setdefault("reclaimed", set())
    fresh: list[str] = []
    if after_size > start_offset:
        raw_names, new_offset = _read_journal_new_names(jpath, start_offset)
        state["offset"] = new_offset
        for name in raw_names:
            reclaimed.discard(name)
        fresh = [name for name in raw_names if name not in seen]
    elif after_size < start_offset:
        raw_names, new_offset = _read_journal_new_names(jpath, 0)
        state["offset"] = new_offset
        fresh = [name for name in raw_names if name not in seen and name not in reclaimed]
    elif not pending:
        return []
    owned = sorted(_owned_names(fresh + list(pending), state["default_graph"]))
    dropped: list[str] = []
    for name in owned:
        if _drop_one_graph(state["proj"], name, drop=True):
            reclaimed.add(name)
            pending.discard(name)
            dropped.append(name)
        else:
            pending.add(name)
    return dropped


def _iter_server_graph_reclaim_state(uri: str):
    if not uri:
        yield None
        return
    from tortoise.config import is_db_uri, is_loopback_uri

    if not is_db_uri(uri) or not is_loopback_uri(uri):
        yield None
        return
    from tests._embedded import (
        _journal_file,
        _journal_instance,
        _projection_host,
        _sweep_proj,
        _uri_default_graph_name,
        _uri_instance_key,
    )
    from tortoise.projection import _is_loopback_host

    jpath = _journal_file()
    if not jpath:
        yield None
        return
    bound = _journal_instance(jpath)
    target = _uri_instance_key(uri)
    if bound is not None and bound != target:
        yield None
        return
    with _sweep_proj(uri) as proj:
        if not _is_loopback_host(_projection_host(proj)):
            yield None
            return
        init_names, init_offset = _read_journal_new_names(jpath, 0)
        yield {
            "uri": uri,
            "journal_path": jpath,
            "proj": proj,
            "default_graph": _uri_default_graph_name(),
            "seen": frozenset(init_names),
            "reclaimed": set(),
            "pending": set(),
            "offset": init_offset,
        }


@pytest.fixture(scope="module")
def _server_graph_reclaim_state():
    yield from _iter_server_graph_reclaim_state(os.environ.get("TORTOISE_DB_URI", ""))


@pytest.fixture(autouse=True)
def _reclaim_per_test_server_graphs(_server_graph_reclaim_state):
    if _server_graph_reclaim_state is None:
        yield
        return
    try:
        yield
    finally:
        _reclaim_journaled_server_graphs(_server_graph_reclaim_state)


def test_read_journal_new_names_reads_complete_delta_only(tmp_path):
    jpath = tmp_path / "journal.txt"
    jpath.write_bytes(b"test_test_one\ntest_test_two\r\n")
    names, off1 = _read_journal_new_names(str(jpath), 0)
    assert names == ["test_test_one", "test_test_two"]
    assert off1 == len(b"test_test_one\ntest_test_two\r\n")

    assert _read_journal_new_names(str(jpath), off1) == ([], off1)

    with open(jpath, "ab") as fh:
        fh.write(
            b"test_\xffreal\n"
            b"test_a\x0btest_b\n"
            b" test_padded \n"
            + b"test_" + b"a" * 260 + b"\n"
            + b"test_test_three\ntorn_without_nl"
        )
    names2, off2 = _read_journal_new_names(str(jpath), off1)
    assert names2 == ["test_test_three"]
    assert off2 == os.path.getsize(jpath) - len(b"torn_without_nl")

    assert _read_journal_new_names(str(jpath), off2) == ([], off2)

    with open(jpath, "ab") as fh:
        fh.write(b"\n")
    names3, off3 = _read_journal_new_names(str(jpath), off2)
    assert names3 == ["torn_without_nl"]
    assert off3 == os.path.getsize(jpath)

    # Shrunk / truncated offset returns empty delta without advancing.
    assert _read_journal_new_names(str(jpath), off3 + 10) == ([], off3 + 10)


def test_reclaim_journaled_server_graphs_respects_ownership_default_seen_and_binding(
    tmp_path, monkeypatch
):
    import tests._embedded as emb

    jpath = tmp_path / "journal.txt"
    jpath.write_text("test_test_seen_1\n", encoding="utf-8")
    before = jpath.stat().st_size
    calls: list[tuple[str, bool]] = []
    drop_allowed = True

    def fake_drop(_proj, graph_name: str, *, drop: bool) -> bool:
        calls.append((graph_name, drop))
        return drop_allowed

    with monkeypatch.context() as mp:
        mp.setattr(emb, "_drop_one_graph", fake_drop)
        mp.setattr(emb, "_journal_instance", lambda _p: "127.0.0.1:32768")
        mp.setattr(emb, "_uri_instance_key", lambda _u: "127.0.0.1:32768")

        state = {
            "uri": "docker://localhost:32768/tortoise_test_matrix",
            "journal_path": str(jpath),
            "proj": object(),
            "default_graph": "tortoise_test_matrix",
            "seen": frozenset({"test_test_seen_1"}),
            "reclaimed": set(),
            "offset": before,
        }

        with open(jpath, "a", encoding="utf-8") as fh:
            fh.write(
                "test_test_seen_1\n"
                "tortoise_test_matrix\n"
                "tortoise\n"
                "prod_graph_keep\n"
                "test_test_fresh_2\n"
                "test_test_fresh_1\n"
            )
        dropped = _reclaim_journaled_server_graphs(state)
        assert dropped == ["test_test_fresh_1", "test_test_fresh_2"]
        assert calls == [("test_test_fresh_1", True), ("test_test_fresh_2", True)]
        assert state["reclaimed"] == {"test_test_fresh_1", "test_test_fresh_2"}

        # Lock refusal keeps the graph pending so the next teardown retries it
        # without a new journal entry.
        calls.clear()
        drop_allowed = False
        with open(jpath, "a", encoding="utf-8") as fh:
            fh.write("test_test_locked_1\n")
        assert _reclaim_journaled_server_graphs(state) == []
        assert calls == [("test_test_locked_1", True)]
        assert state["pending"] == {"test_test_locked_1"}
        assert "test_test_locked_1" not in state["reclaimed"]

        calls.clear()
        drop_allowed = True
        assert _reclaim_journaled_server_graphs(state) == ["test_test_locked_1"]
        assert calls == [("test_test_locked_1", True)]
        assert state["pending"] == set()
        assert "test_test_locked_1" in state["reclaimed"]

        # Re-minting a previously reclaimed fixed test_* graph name drops it again.
        calls.clear()
        with open(jpath, "a", encoding="utf-8") as fh:
            fh.write("test_test_fresh_1\n")
        assert _reclaim_journaled_server_graphs(state) == ["test_test_fresh_1"]
        assert calls == [("test_test_fresh_1", True)]

        # Torn partial line persists state["offset"] across calls until newline lands.
        calls.clear()
        with open(jpath, "ab") as fh:
            fh.write(b"test_test_complete\ntest_test_torn")
        assert _reclaim_journaled_server_graphs(state) == ["test_test_complete"]
        assert state["offset"] == jpath.stat().st_size - len(b"test_test_torn")
        calls.clear()
        with open(jpath, "ab") as fh:
            fh.write(b"_end\n")
        assert _reclaim_journaled_server_graphs(state) == ["test_test_torn_end"]
        assert calls == [("test_test_torn_end", True)]
        assert state["offset"] == jpath.stat().st_size

        # Truncation falls back to full file read while sparing seen and reclaimed.
        calls.clear()
        before_trunc = jpath.stat().st_size
        jpath.write_text(
            "test_test_seen_1\ntest_test_fresh_1\ntest_test_after_trunc\n",
            encoding="utf-8",
        )
        assert jpath.stat().st_size < before_trunc
        assert _reclaim_journaled_server_graphs(state) == ["test_test_after_trunc"]
        assert calls == [("test_test_after_trunc", True)]

        # Truncation to a torn single line drops nothing and resumes once newline lands.
        calls.clear()
        jpath.write_bytes(b"test_test_t")
        assert jpath.stat().st_size < state["offset"]
        assert _reclaim_journaled_server_graphs(state) == []
        assert calls == []
        assert state["offset"] == 0
        assert "test_test_t" not in state["reclaimed"]
        with open(jpath, "ab") as fh:
            fh.write(b"_done\n")
        assert _reclaim_journaled_server_graphs(state) == ["test_test_t_done"]
        assert calls == [("test_test_t_done", True)]
        assert state["offset"] == jpath.stat().st_size

        # Truncation with invalid first line, invalid UTF-8, and blank line preserves journal
        # and still reclaims subsequent valid owned names.
        calls.clear()
        with open(jpath, "a", encoding="utf-8") as fh:
            fh.write("test_test_seen_1\ntest_test_seen_1\ntest_test_seen_1\n")
        assert _reclaim_journaled_server_graphs(state) == []
        jpath.write_bytes(b"bad!\ntest_\xffx\n\ntest_test_ok\n")
        assert jpath.stat().st_size < state["offset"]
        assert _reclaim_journaled_server_graphs(state) == ["test_test_ok"]
        assert calls == [("test_test_ok", True)]
        assert jpath.exists() is True
        assert state["offset"] == jpath.stat().st_size

        # Mismatched journal instance binding skips reclamation entirely.
        calls.clear()
        with open(jpath, "a", encoding="utf-8") as fh:
            fh.write("test_test_mismatch_1\n")
        mp.setattr(emb, "_journal_instance", lambda _p: "127.0.0.1:9999")
        assert _reclaim_journaled_server_graphs(state) == []
        assert calls == []


def test_iter_server_graph_reclaim_state_skips_remote_and_hostless_before_sweep_proj(
    tmp_path, monkeypatch
):
    import tests._embedded as emb

    def fail_sweep_proj(_uri: str):
        raise AssertionError("must not open sweep projection")

    jpath = tmp_path / "journal.txt"
    jpath.write_text("test_test_pre\n", encoding="utf-8")
    with monkeypatch.context() as mp:
        mp.setattr(emb, "_sweep_proj", fail_sweep_proj)
        mp.setattr(emb, "_journal_file", lambda: str(jpath))
        for uri in (
            "",
            str(tmp_path / "embedded.db"),
            "docker://:pw@remote.example:6379/tortoise",
            "docker://:pw@:6379",
        ):
            assert list(_iter_server_graph_reclaim_state(uri)) == [None]
