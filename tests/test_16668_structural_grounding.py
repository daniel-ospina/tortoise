"""Wave 2B.1 (#16668 Part 1) — Derived Structural Groundedness & Eval Track 2.

Behavioral coverage for query/consolidation-time derived Structural Groundedness:
  1. Eval Track 2 (extending tests/eval/write_path/salience_labels.jsonl):
     single-session / single-source throwaway trivia stays in ``"staging"``
     (>= 90% suppression on owner-confirmed single-mention noise).
  2. Multi-source & cross-spine auto-graduation (``staging`` -> ``emerging`` ->
     ``established``) with zero manual approval, plus anti-Sybil resistance
     (10 mentions from 1 source or 10 T4 unverified sources NEVER graduate to
     ``"established"``) and gentle recency decay.
  3. Entity search ranking (``GraphRanker`` and ``StateRanker``) favors
     established multi-source entities over single-mention noise and Sybil
     bursts while preserving hard ontology invariants:
       - ZERO persisted salience/grounding property on ``:Object``;
       - ZERO ``ep_alpha``/``ep_beta`` on ``:Object`` (strictly orthogonal to
         EP truth confidence per docs/ONTOLOGY.md §2/§5 #7860 D12);
       - Strict visibility invariance under ``visible_ids``.
"""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from tortoise.ranking import (
    GROUNDING_STAGE_EMERGING,
    GROUNDING_STAGE_ESTABLISHED,
    GROUNDING_STAGE_STAGING,
    GraphRanker,
    StateRanker,
    compute_structural_grounding,
    fetch_entity_signals,
)
from tortoise.sdk import TortoiseSDK

_SALIENCE_LABELS_PATH = (
    Path(__file__).resolve().parent / "eval" / "write_path" / "salience_labels.jsonl"
)

_FORBIDDEN_PERSISTED_KEYS = frozenset({
    "salience",
    "structural_salience",
    "grounding",
    "structural_grounding",
    "grounding_score",
    "grounding_stage",
    "ep_alpha",
    "ep_beta",
})


@pytest.fixture
def sdk(tmp_path, monkeypatch):
    monkeypatch.setenv("TORTOISE_EP_REQUIRE_CALIBRATION", "0")
    events = tmp_path / "events"
    events.mkdir()
    inst = TortoiseSDK(
        db_path=str(tmp_path / "test_16668_grounding.db"),
        event_log_path=str(events / "events.jsonl"),
    )
    try:
        yield inst
    finally:
        inst.close()


def _create_source(proj, url: str, *, source_kind: str = "document",
                   credibility_tier: str | None = None,
                   source_date: str | None = None) -> str:
    sid = f"src-{abs(hash(url)) % 10_000_000}"
    proj.g.query(
        "CREATE (s:Source {id: $sid, url: $url, canonicalUrl: $url, "
        "sourceKind: $kind, credibilityTier: $tier, sourceDate: $sdate, "
        "ingestedAt: $sdate})",
        params={
            "sid": sid,
            "url": url,
            "kind": source_kind,
            "tier": credibility_tier,
            "sdate": source_date,
        },
    )
    return sid


def _attach_claim(sdk: TortoiseSDK, obj_id: str, text: str, *,
                  source_url: str | None = None) -> str:
    pid = sdk._create_point("statement", text, status="live")["id"]
    sdk._create_edge("aboutObject", pid, obj_id)
    if source_url is not None:
        sdk._get_proj().g.query(
            "MATCH (p:Point {id: $pid}), (s:Source {url: $url}) "
            "CREATE (p)-[:extractedFrom]->(s)",
            params={"pid": pid, "url": source_url},
        )
    return pid


# ── 1. Eval Track 2: >=90% suppression on real salience_labels.jsonl noise ──

def test_eval_track2_single_mention_noise_stays_in_staging(sdk):
    """Eval Track 2: owner-confirmed single-mention noise from
    ``tests/eval/write_path/salience_labels.jsonl`` stays in ``"staging"``
    at >=90% suppression when ingested from a single session/source.
    """
    rows = [
        json.loads(line)
        for line in _SALIENCE_LABELS_PATH.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(rows) >= 20, "salience_labels.jsonl corpus must be non-empty"

    now = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)
    now_iso = now.isoformat()
    proj = sdk._get_proj()
    session_url = "session:prod-graph-audit-2026-09-23"
    _create_source(proj, session_url, source_kind="agentSession", source_date=now_iso)

    obj_ids: list[str] = []
    for item in rows:
        oid = sdk.create_entity("object", name=item["object_name"])["node"]["id"]
        _attach_claim(
            sdk,
            oid,
            item["statement_excerpt"],
            source_url=session_url,
        )
        obj_ids.append(oid)

    sigs = fetch_entity_signals(
        proj,
        obj_ids,
        entity_type="object",
        point_signals=StateRanker(proj)._fetch_point_signals,
        now=now,
    )
    staged = sum(
        1 for oid in obj_ids
        if sigs[oid]["structural_grounding"]["stage"] == GROUNDING_STAGE_STAGING
    )
    suppression_rate = staged / len(obj_ids)
    assert suppression_rate >= 0.90, (
        f"Expected >=90% suppression on single-mention noise, got "
        f"{staged}/{len(obj_ids)} ({suppression_rate:.1%})"
    )


# ── 2. Auto-graduation, anti-Sybil, cross-spine diversity & recency ─────────

def test_auto_graduation_anti_sybil_and_recency(sdk):
    """End-to-end structural grounding behavior on a live graph:
    - Single-session throwaway -> ``staging``
    - Sybil burst (10 mentions from 1 session, or 10 mentions from 1 T2 doc,
      or 10 distinct T4 unverified sources) -> NEVER ``established``
    - Multi-source corroboration (2 independent docs) -> ``emerging``
    - Multi-source + Decision & Goal cross-spine links -> ``established``
    - Recency prioritizes fresh activity while perennial concepts keep floor.
    """
    now = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)
    fresh_iso = now.isoformat()
    stale_iso = (now - timedelta(days=730)).isoformat()
    proj = sdk._get_proj()

    # Sources
    sess_url = "session:noisy-chat-1"
    _create_source(proj, sess_url, source_kind="agentSession", source_date=fresh_iso)
    doc_a = "https://docs.example.test/prd-billing"
    doc_b = "https://github.com/org/repo/issues/42"
    doc_t2 = "https://research.example.test/expert-report"
    _create_source(proj, doc_a, source_kind="document", source_date=fresh_iso)
    _create_source(proj, doc_b, source_kind="github_issue", source_date=fresh_iso)
    _create_source(proj, doc_t2, source_kind="document", credibility_tier="T2",
                   source_date=fresh_iso)

    # 10 distinct T4 unverified sources (Sybil flood)
    t4_urls = [f"https://spam.example.test/post/{i}" for i in range(10)]
    for u in t4_urls:
        _create_source(proj, u, source_kind="document", credibility_tier="T4",
                       source_date=fresh_iso)

    # Objects
    o_single = sdk.create_entity("object", name="throwaway flag")["node"]["id"]
    _attach_claim(sdk, o_single, "mentioned once in chat", source_url=sess_url)

    o_sybil_sess = sdk.create_entity("object", name="chat sybil noise")["node"]["id"]
    for i in range(10):
        _attach_claim(sdk, o_sybil_sess, f"chat repeat {i}", source_url=sess_url)

    o_sybil_t2 = sdk.create_entity("object", name="single-doc sybil")["node"]["id"]
    for i in range(10):
        _attach_claim(sdk, o_sybil_t2, f"same T2 doc repeat {i}", source_url=doc_t2)

    o_sybil_t4 = sdk.create_entity("object", name="t4 flood")["node"]["id"]
    for i, u in enumerate(t4_urls):
        _attach_claim(sdk, o_sybil_t4, f"unverified spam {i}", source_url=u)

    o_emerging = sdk.create_entity("object", name="Billing Retry Queue")["node"]["id"]
    _attach_claim(sdk, o_emerging, "spec in PRD", source_url=doc_a)
    _attach_claim(sdk, o_emerging, "tracked in issue #42", source_url=doc_b)

    o_established = sdk.create_entity("object", name="Enterprise Billing Spine")["node"]["id"]
    _attach_claim(sdk, o_established, "core billing spec", source_url=doc_a)
    _attach_claim(sdk, o_established, "billing rollout issue", source_url=doc_b)
    # Cross-spine links: Decision Event + Goal Object + Owner Subject
    dec_id = "dec-16668-billing"
    proj.g.query(
        "CREATE (e:Event {eventId: $eid, id: $eid, eventKind: 'core:decision', "
        "startedAt: $ts}) "
        "WITH e MATCH (o:Object {id: $oid}) "
        "CREATE (o)-[:selectedIn]->(e)",
        params={"eid": dec_id, "oid": o_established, "ts": fresh_iso},
    )
    goal_id = sdk.create_entity("object", name="Reach 99.9% Billing Reliability")["node"]["id"]
    proj.g.query(
        "MATCH (g:Object {id: $gid}), (o:Object {id: $oid}) "
        "SET g.objectKind = 'core:goal' "
        "CREATE (o)-[:addresses]->(g)",
        params={"gid": goal_id, "oid": o_established},
    )
    owner_id = sdk.create_entity("subject", name="Billing Team")["node"]["id"]
    proj.g.query(
        "MATCH (o:Object {id: $oid}), (s:Subject {id: $sid}) "
        "CREATE (o)-[:ownedBy]->(s)",
        params={"oid": o_established, "sid": owner_id},
    )

    all_ids = [
        o_single, o_sybil_sess, o_sybil_t2, o_sybil_t4, o_emerging, o_established,
    ]
    sigs = fetch_entity_signals(
        proj,
        all_ids,
        entity_type="object",
        point_signals=StateRanker(proj)._fetch_point_signals,
        now=now,
    )

    # Single mention stays staging
    g_single = sigs[o_single]["structural_grounding"]
    assert g_single["stage"] == GROUNDING_STAGE_STAGING
    assert g_single["distinct_sources"] == 1

    # Sybil bursts NEVER graduate to established
    g_sybil_sess = sigs[o_sybil_sess]["structural_grounding"]
    assert g_sybil_sess["distinct_sources"] == 1
    assert g_sybil_sess["stage"] == GROUNDING_STAGE_STAGING
    assert g_sybil_sess["score"] == g_single["score"]  # 10 mentions == 1 mention

    g_sybil_t2 = sigs[o_sybil_t2]["structural_grounding"]
    assert g_sybil_t2["distinct_sources"] == 1
    assert g_sybil_t2["stage"] != GROUNDING_STAGE_ESTABLISHED

    g_sybil_t4 = sigs[o_sybil_t4]["structural_grounding"]
    assert g_sybil_t4["distinct_sources"] == 10
    assert g_sybil_t4["stage"] == GROUNDING_STAGE_STAGING

    # Multi-source auto-graduates to emerging with zero manual approval
    g_emerging = sigs[o_emerging]["structural_grounding"]
    assert g_emerging["distinct_sources"] == 2
    assert g_emerging["stage"] == GROUNDING_STAGE_EMERGING
    assert g_emerging["score"] > g_sybil_sess["score"]

    # Multi-source + Decision + Goal auto-graduates to established
    g_est = sigs[o_established]["structural_grounding"]
    assert g_est["distinct_sources"] == 2
    assert g_est["decision_links"] == 1
    assert g_est["goal_links"] == 1
    assert g_est["distinct_neighbor_kinds"] >= 3
    assert g_est["stage"] == GROUNDING_STAGE_ESTABLISHED
    assert g_est["score"] > g_emerging["score"]

    # Recency: fresh corroborated entity > 2-year-stale identical entity,
    # while stale entity retains >=0.5 recency floor (never collapses to 0).
    fresh_g = compute_structural_grounding(
        sources=[
            {"url": doc_a, "sourceKind": "document", "sourceDate": fresh_iso},
            {"url": doc_b, "sourceKind": "github_issue", "sourceDate": fresh_iso},
        ],
        decision_links=1,
        goal_links=1,
        distinct_neighbor_kinds=2,
        now=now,
    )
    stale_g = compute_structural_grounding(
        sources=[
            {"url": doc_a, "sourceKind": "document", "sourceDate": stale_iso},
            {"url": doc_b, "sourceKind": "github_issue", "sourceDate": stale_iso},
        ],
        decision_links=1,
        goal_links=1,
        distinct_neighbor_kinds=2,
        now=now,
    )
    assert fresh_g["score"] > stale_g["score"] > 0.0
    assert stale_g["recency_factor"] >= 0.50


# ── 3. Entity search ranking + ontology & visibility invariants ─────────────

def test_entity_ranking_favors_established_and_preserves_invariants(sdk):
    """Both ``GraphRanker`` and ``StateRanker`` rank an established multi-source
    entity above single-mention noise AND above a 10-mention single-session
    Sybil burst at equal text similarity — without writing any salience column
    or EP belief onto ``:Object``, and respecting ``visible_ids`` isolation.
    """
    now = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)
    now_iso = now.isoformat()
    proj = sdk._get_proj()

    sess_url = "session:dev-chatter-99"
    doc1 = "https://docs.example.test/arch-v2"
    doc2 = "https://linear.app/team/issue/ENG-101"
    _create_source(proj, sess_url, source_kind="agentSession", source_date=now_iso)
    _create_source(proj, doc1, source_kind="document", credibility_tier="T2",
                   source_date=now_iso)
    _create_source(proj, doc2, source_kind="linear_card", credibility_tier="T2",
                   source_date=now_iso)

    o_noise = sdk.create_entity("object", name="search index temp var")["node"]["id"]
    _attach_claim(sdk, o_noise, "one-off mention of search index temp var",
                  source_url=sess_url)

    o_sybil = sdk.create_entity("object", name="search index chat spam")["node"]["id"]
    for i in range(10):
        _attach_claim(sdk, o_sybil, f"repeated chat mention {i}", source_url=sess_url)

    o_spine = sdk.create_entity("object", name="Search Index Service")["node"]["id"]
    _attach_claim(sdk, o_spine, "architecture spec for Search Index Service",
                  source_url=doc1)
    _attach_claim(sdk, o_spine, "milestone ENG-101 for Search Index Service",
                  source_url=doc2)
    proj.g.query(
        "CREATE (e:Event {eventId: 'dec-search-idx', id: 'dec-search-idx', "
        "eventKind: 'core:decision', startedAt: $ts}) "
        "WITH e MATCH (o:Object {id: $oid}) CREATE (o)-[:selectedIn]->(e)",
        params={"oid": o_spine, "ts": now_iso},
    )

    pool = [
        {"id": o_noise, "entity_type": "object", "name": "search index temp var",
         "similarity": 0.8},
        {"id": o_sybil, "entity_type": "object", "name": "search index chat spam",
         "similarity": 0.8},
        {"id": o_spine, "entity_type": "object", "name": "Search Index Service",
         "similarity": 0.8},
    ]

    # GraphRanker
    gr = GraphRanker(proj, now=lambda: now)
    gr_ranked = gr.rerank(pool, entity_type="object")
    assert gr_ranked[0]["id"] == o_spine
    assert gr_ranked[0]["graph_ranking"]["structural_grounding"]["stage"] == (
        GROUNDING_STAGE_ESTABLISHED
    )
    assert gr_ranked[0]["graph_ranking"]["confidence"] is None
    assert gr_ranked[0]["graph_ranking"]["ep_state"] == "absent"
    assert gr_ranked[0]["graph_ranking"]["final_score"] > gr_ranked[1]["graph_ranking"]["final_score"]

    # StateRanker
    sr = StateRanker(proj)
    sr_ranked = sr.rerank(pool)
    assert sr_ranked[0]["id"] == o_spine
    assert sr_ranked[0]["recall_ranking"]["structural_grounding"]["stage"] == (
        GROUNDING_STAGE_ESTABLISHED
    )
    assert sr_ranked[0]["recall_ranking"]["confidence"] is None
    assert sr_ranked[0]["recall_ranking"]["ep_state"] == "absent"
    assert sr_ranked[0]["recall_ranking"]["final_score"] > sr_ranked[1]["recall_ranking"]["final_score"]

    # Hard Invariant: ZERO persisted salience/grounding or ep_alpha/ep_beta on :Object
    prop_rows = proj.g.query(
        "MATCH (o:Object) WHERE o.id IN $ids RETURN o.id, properties(o)",
        params={"ids": [o_noise, o_sybil, o_spine]},
    ).result_set
    assert len(prop_rows) == 3
    for oid, props in prop_rows:
        leaked = _FORBIDDEN_PERSISTED_KEYS.intersection(props.keys())
        assert not leaked, f"Object {oid} persisted forbidden properties: {leaked}"

    # Hard Invariant: visibility isolation — hiding doc1, doc2, and dec-search-idx
    # strips their grounding contribution completely.
    narrow_vis = frozenset({o_spine})
    vis_sigs = fetch_entity_signals(
        proj,
        [o_spine],
        entity_type="object",
        point_signals=sr._fetch_point_signals,
        visible_ids=narrow_vis,
        now=now,
    )
    assert vis_sigs[o_spine]["structural_grounding"]["distinct_sources"] == 0
    assert vis_sigs[o_spine]["structural_grounding"]["decision_links"] == 0
    assert vis_sigs[o_spine]["structural_grounding"]["stage"] == GROUNDING_STAGE_STAGING


def test_review_regressions_monotonicity_agent_session_and_event_started_at(monkeypatch):
    """PR #16715 review regressions:
    1. Unsourced 10-claim Sybil cannot outrank an established Spine entity in
       GraphRanker or StateRanker, adding provenance is monotonic, and hiding
       restricted evidence (#16596) never inflates GraphRanker score.
    2. agentSession with explicit credibilityTier cannot bypass session weighting.
    """
    now = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)
    iso_now = now.isoformat()

    # 1. agentSession with explicit T0 credibilityTier stays session-weighted
    as_session = compute_structural_grounding(
        sources=[{
            "id": "src-as",
            "source_kind": "agentSession",
            "credibility_tier": "T0",
            "source_date": iso_now,
        }],
        now=now,
    )
    as_plain = compute_structural_grounding(
        sources=[{
            "id": "src-as",
            "source_kind": "agentSession",
            "source_date": iso_now,
        }],
        now=now,
    )
    assert as_session["score"] == as_plain["score"]
    assert as_session["stage"] == GROUNDING_STAGE_STAGING

    # 2. Monotonicity + anti-Sybil + non-inflation in GraphRanker
    gr = GraphRanker(use_degree=True)
    unsourced_10 = {
        "is_entity": True,
        "confidence": None,
        "degree": 10,
        "structural_grounding": compute_structural_grounding(sources=[], now=now),
    }
    one_session = {
        "is_entity": True,
        "confidence": None,
        "degree": 1,
        "structural_grounding": as_plain,
    }
    established_2_t2_dec = {
        "is_entity": True,
        "confidence": None,
        "degree": 2,
        "structural_grounding": compute_structural_grounding(
            sources=[
                {"id": "s1", "credibility_tier": "T2", "source_date": iso_now},
                {"id": "s2", "credibility_tier": "T2", "source_date": iso_now},
            ],
            decision_links=1,
            now=now,
        ),
    }
    assert gr.graph_boost("u10", unsourced_10) < gr.graph_boost("s1", one_session)
    assert gr.graph_boost("s1", one_session) < gr.graph_boost("e1", established_2_t2_dec)

    # Hiding evidence (#16596): stripping sources/decision lowers boost, never inflates
    hidden_same_claims = {
        "is_entity": True,
        "confidence": None,
        "degree": 2,
        "structural_grounding": compute_structural_grounding(sources=[], now=now),
    }
    assert gr.graph_boost("h1", hidden_same_claims) < gr.graph_boost("e1", established_2_t2_dec)

    # T4 and stale agentSession sources also remain strictly >= bare-claim fallback
    t4_single = {
        "is_entity": True,
        "confidence": None,
        "degree": 10,
        "structural_grounding": compute_structural_grounding(
            sources=[{"id": "s-t4", "credibility_tier": "T4", "source_date": "2024-01-01T00:00:00Z"}],
            now=now,
        ),
    }
    assert gr.graph_boost("u10", unsourced_10) <= gr.graph_boost("t4", t4_single)

    # 3. StateRanker.rerank: unsourced 10-claim Sybil cannot outrank established Spine,
    #    and hiding the pool's ONLY grounded entity's evidence (#16596) never inflates score.
    class _FakeProj:
        g = object()

    sr = StateRanker(_FakeProj())
    base_hits = [
        {"id": "sybil", "entity_type": "object", "similarity": 0.8, "content": "sybil"},
        {"id": "spine", "entity_type": "object", "similarity": 0.8, "content": "spine"},
    ]
    full_sigs = {
        "sybil": {
            "is_entity": True,
            "confidence": None,
            "degree": 10,
            "structural_grounding": compute_structural_grounding(sources=[], now=now),
        },
        "spine": {
            "is_entity": True,
            "confidence": None,
            "degree": 2,
            "structural_grounding": established_2_t2_dec["structural_grounding"],
        },
    }
    monkeypatch.setattr(
        "tortoise.ranking.fetch_entity_signals",
        lambda _proj, ids, **_kw: {k: full_sigs[k] for k in ids},
    )
    ranked_full = sr.rerank(base_hits)
    assert ranked_full[0]["id"] == "spine"
    spine_full_score = ranked_full[0]["recall_ranking"]["final_score"]

    # Now hide the ONLY grounded entity's evidence: pool has 0 grounded rows,
    # yet spine's score must drop (never jump to nd=1.0).
    restricted_hits = [
        {"id": "noise", "entity_type": "object", "similarity": 0.8, "content": "noise"},
        {"id": "spine", "entity_type": "object", "similarity": 0.8, "content": "spine"},
    ]
    restricted_sigs = {
        "noise": {
            "is_entity": True,
            "confidence": None,
            "degree": 0,
            "structural_grounding": compute_structural_grounding(sources=[], now=now),
        },
        "spine": {
            "is_entity": True,
            "confidence": None,
            "degree": 2,
            "structural_grounding": compute_structural_grounding(sources=[], now=now),
        },
    }
    monkeypatch.setattr(
        "tortoise.ranking.fetch_entity_signals",
        lambda _proj, ids, **_kw: {k: restricted_sigs[k] for k in ids},
    )
    ranked_restricted = sr.rerank(restricted_hits)
    spine_restricted_score = next(
        r["recall_ranking"]["final_score"] for r in ranked_restricted if r["id"] == "spine"
    )
    assert spine_restricted_score < spine_full_score


def test_event_started_at_refreshes_grounding_recency(sdk):
    """Decision :Event carrying only startedAt refreshes entity grounding recency."""
    now = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)
    old_iso = (now - timedelta(days=540)).isoformat()
    fresh_iso = now.isoformat()

    proj = sdk._get_proj()
    o_old = "obj-started-at-test"
    proj.g.query(
        "CREATE (:Object {id: $id, name: 'Old Spine', objectKind: 'core:feature', "
        "createdAt: $old, updatedAt: $old})",
        params={"id": o_old, "old": old_iso},
    )
    proj.g.query(
        "CREATE (s:Source {id: 'src-old', url: 'https://example.com/old', "
        "credibilityTier: 'T2', sourceDate: $old, ingestedAt: $old, createdAt: $old}) "
        "WITH s MATCH (o:Object {id: $oid}) CREATE (o)-[:extractedFrom]->(s)",
        params={"oid": o_old, "old": old_iso},
    )

    sr = StateRanker(proj)
    before = fetch_entity_signals(
        proj, [o_old], entity_type="object", point_signals=sr._fetch_point_signals, now=now
    )[o_old]["structural_grounding"]

    proj.g.query(
        "CREATE (e:Event {id: 'ev-fresh-dec', eventId: 'ev-fresh-dec', "
        "eventKind: 'decision', name: 'Fresh Decision', startedAt: $fresh}) "
        "WITH e MATCH (o:Object {id: $oid}) CREATE (o)-[:consideredIn]->(e)",
        params={"oid": o_old, "fresh": fresh_iso},
    )
    after = fetch_entity_signals(
        proj, [o_old], entity_type="object", point_signals=sr._fetch_point_signals, now=now
    )[o_old]["structural_grounding"]

    assert before["recency_factor"] < 0.70
    assert after["recency_factor"] >= 0.99
    assert after["decision_links"] == 1
    assert after["score"] > before["score"]


def test_multi_session_corroboration_graduates_while_single_session_stays_staging():
    """#17142 calibration: distinct agentSession sources are independent
    corroboration, so multi-session corroboration can reach established while a
    single session (any number of mentions in it) stays staging."""
    now = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)
    fresh = now.isoformat()

    def sessions(n: int) -> list[dict]:
        return [
            {"id": f"src-sess-{i}", "source_kind": "agentSession",
             "source_date": fresh}
            for i in range(n)
        ]

    single = compute_structural_grounding(
        sources=sessions(1), distinct_neighbor_kinds=1, now=now
    )
    assert single["stage"] == GROUNDING_STAGE_STAGING

    single_with_goal = compute_structural_grounding(
        sources=sessions(1), goal_links=1, distinct_neighbor_kinds=2, now=now
    )
    assert single_with_goal["stage"] != GROUNDING_STAGE_ESTABLISHED

    # The live-v4 corroborated-entity profile: 4 independent sessions + a goal +
    # 5 neighbor kinds must graduate.
    corroborated = compute_structural_grounding(
        sources=sessions(4), goal_links=1, distinct_neighbor_kinds=5, now=now
    )
    assert corroborated["stage"] == GROUNDING_STAGE_ESTABLISHED

    # Broad cross-session corroboration reaches established without any goal.
    widely = compute_structural_grounding(
        sources=sessions(24), distinct_neighbor_kinds=9, now=now
    )
    assert widely["stage"] == GROUNDING_STAGE_ESTABLISHED


