"""#17490 — retrospective cross-source reconciliation + FTS/pgvector authored seed."""
from __future__ import annotations

import math
import os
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
            "object", "Zephyr Telemetry", objectKind="note"
        )["node"]["id"]
        pipelines = sdk.create_entity("object", "Pipelines", objectKind="note")["node"]["id"]
        note_b = sdk.create_entity(
            "object", "Orbit Rollout", objectKind="note"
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
    about = [graph.create_entity("object", name, objectKind="note")["node"]["id"] for name in anchors]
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
    about = [graph.create_entity("object", "Kestrel", objectKind="note")["node"]["id"]] if anchored else []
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
        about.append(graph.create_entity("object", "Kestrel Telemetry", objectKind="note")["node"]["id"])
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
    ("**Kestrel** (v2) is active.", "Kestrel v2 is active."),
    ("**Note** [Info]: Kestrel is active.", "Kestrel is active."),
    ("'Editor's note': Kestrel is active.", "Kestrel is active."),
    ("Kestrel timeout is 10 seconds — verified.", "Kestrel timeout is 10 seconds — verified."),
    ("**Note: *Draft*** Kestrel is active.", ""),
    ("**Note** Draft: Kestrel is active.", ""),
    ('([**"Draft"**]): Kestrel is active.', ""),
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
])
def test_delimiter_flanking_preserves_span_and_suffix(text, expected):
    assert mc._peel_wrapped_head(text) == expected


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
    assert mc._declarative_body("Kestrel(v2) is active.") == "Kestrel v2 is active."
    assert mc._declarative_body("Kestrel (v2) is active.") == "Kestrel v2 is active."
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
])
def test_r17_benign_framing_preserves_claim(claim, body):
    assert mc._declarative_body(claim) == body


def test_dash_separator_is_not_subject_emphasis():
    claim = "**Kestrel** - timeout is 10 seconds."
    assert mc._unwrap_leading_emphasis(claim) == claim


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
        eid = graph.create_entity("object", name, objectKind="note")["node"]["id"]
        ids.append(_add_point(graph, text.replace("Kestrel", "The"), url, about=[eid]))
    run_retrospective_reconciliation(graph)
    assert (_nand_pairs(graph, ids), [graph._get_point(i).get("dedup_reviewed") for i in ids]) == (set(), [None, None])


def test_budget_skips_same_source_and_resumes_after_abstention(graph):
    text = "Marigold warehouses inventory counts are measured monthly per department at headquarters."
    anchor = graph.create_entity("object", "Marigold", objectKind="note")["node"]["id"]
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
    monkeypatch.setattr(mc, "_load_reconciliation_points", lambda *_a, **_kw: ([{"id": "sid"}], False))
    reopened = mc._recover_fold_marker(sdk, {"survivor": "sid", "folded": "fid", "reviewed": "keep",
                                             "target_id": "pending", "reviewed_flag": True})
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
        entity = graph.create_entity("object", "Kestrel", objectKind="note")["node"]["id"]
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
        eid = graph.create_entity("object", subject, objectKind="note")["node"]["id"]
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
    eid = graph.create_entity("object", "Kestrel", objectKind="note")["node"]["id"]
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
        eid = graph.create_entity("object", name, objectKind="note")["node"]["id"]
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
    about = [graph.create_entity("object", subject, objectKind="note")["node"]["id"]] if subject else []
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
            anchor = second_writer.create_entity("object", "Project", objectKind="note")["node"]["id"]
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
