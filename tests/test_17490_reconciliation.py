"""#17490 — retrospective cross-source reconciliation + FTS/pgvector authored seed."""
from __future__ import annotations

import os

os.environ.setdefault("TORTOISE_SECRET_PEPPER", "test-static-pepper")
os.environ.setdefault("RATE_LIMIT_DISABLED", "1")

import tortoise.dedup_service as dedup_service
import tortoise.embeddings as embeddings_mod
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

        # Entity anchors: two low-impact non-spine notes + three Spine products.
        note_a = sdk.create_entity(
            "object", "Zephyr Telemetry", objectKind="note"
        )["node"]["id"]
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

        def _contra(a_text, b_text, ent, source_a, source_b, *, high):
            a = _add_point(sdk, a_text, source_a, about=[ent])
            b = _add_point(sdk, b_text, source_b, about=[ent])
            pair = frozenset((a, b))
            contradiction_pairs.append(pair)
            (high_pairs if high else low_pairs).append(pair)

        _contra(
            "Zephyr telemetry latency records 200 milliseconds for pipeline runs.",
            "Zephyr telemetry latency records 500 milliseconds for pipeline runs.",
            note_a, src_gh, src_meet, high=False,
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
        # Put the prior outside the bounded recency window.
        monkeypatch.setattr(dedup_service, "CLAIM_CANDIDATE_BUDGET", 1)
        for i in range(14):
            sdk.create_entity(
                "point",
                f"Unrelated seeded noise claim alpha{i} marker{i}.",
                pointKind="statement",
                extractedFrom=s1,
                props={"dedup": False},
            )

        # Embedded/unarmed answer: no record DSN -> empty seed, no crash.
        assert dedup_service.record_claim_seed_ids(
            sdk, content=prior_text, limit=5
        ) == []

        calls: dict[str, list] = {"fts": [], "vec": []}
        monkeypatch.setattr(
            dedup_service,
            "_record_claim_seed_target",
            lambda _sdk: (object(), "postgresql://stub/record"),
        )
        monkeypatch.setattr(
            record_lexical,
            "text_search",
            lambda _scope, _etype, query, *_a, **_kw: (
                calls["fts"].append(query) or [(old_prior, 0.9)]
            ),
        )
        monkeypatch.setattr(
            record_vector,
            "vector_search",
            lambda *_a, **_kw: (calls["vec"].append(1) or [(old_prior, 0.1, None)]),
        )
        monkeypatch.setattr(
            embeddings_mod, "compute_embedding", lambda *_a, **_kw: [0.1, 0.2]
        )
        seeded = dedup_service.record_claim_seed_ids(
            sdk, content=prior_text, limit=5
        )
        assert seeded == [old_prior]
        assert calls["fts"] and calls["vec"]
        assert calls["fts"][-1] == prior_text

        # The authored write now folds onto the older prior via the seeded
        # window even though it is outside the recency window.
        paraphrase = (
            "We are still chasing the same number as at the start of the year, "
            "forty restaurant accounts by the end of December."
        )
        res = sdk.create_entity(
            "point", paraphrase, pointKind="statement", extractedFrom=s2
        )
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
