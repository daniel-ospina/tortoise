"""W5 Phase D (#2104, epic #2080) — per-point dedup classification tests.

Phase D closes indicator (4) on the CAPTURE write seams: content-hash
idempotency (a re-ingested claim = ``content_hash_hit``, 0 duplicate
points) + REPHRASE-linked dedup (a paraphrase of an existing claim =
``rephrase_linked`` — counts as survival of the existing unit, never a new
point).  Scope per the Phase D pin (tortoise/dedup_classify.py + the
issue's scope doc): resolution is in-capture on the m2 seam and
content-addressed re-ingest on the v2 seam; paraphrase detection is the
committed deterministic token-overlap band (extractor_v2.NOOP_MIN_OVERLAP)
— zero LLM, zero embeddings (the m2 mock lane runs keyless).  Anti-gaming:
verdicts are asserted against the GRAPH (node counts / provenance), never
just the response.

Runnable with the docker lane (default) or via an embedded db_path SDK —
the sdk fixture uses a temp embedded FalkorDBLite like
test_capture_session.py.
"""

from __future__ import annotations

import pytest

# Hosted-surface tests reuse test_hosted_api's authenticated TestClient
# fixture (same temp-DB patching + consent seed — repo test style, see
# test_hosted_auth.py helper reuse).
from tests.test_hosted_api import (
    client as client,
)
from tortoise.sdk import TortoiseSDK
from tortoise.write_verb import (
    DEDUP_CONTENT_HASH_HIT,
    DEDUP_NEW,
    DEDUP_REPHRASE_LINKED,
)


@pytest.fixture(autouse=True)
def llm_extraction_provider(monkeypatch):
    """Offline mock seam (#822) — deterministic echo, zero network.  The v2
    mock is the default (TORTOISE_SESSION_EXTRACTOR unset); the m2 mock is
    the deterministic W2 CI lane."""
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    monkeypatch.delenv("TORTOISE_SESSION_EXTRACTOR", raising=False)


@pytest.fixture()
def sdk(tmp_path):
    return TortoiseSDK(db_path=str(tmp_path / "t.db"))


def _claim_nodes(proj) -> list:
    """Non-turn, non-operator Point nodes (the capture-minted memory)."""
    return proj.g.query(
        "MATCH (p:Point) WHERE NOT p.id CONTAINS '_t' "
        "AND p.id <> 'session_' AND p.is_operator <> true "
        "RETURN p.id, p.content, p.eventId"
    ).result_set


def _stamped_claim_ids(proj) -> list[str]:
    rows = proj.g.query(
        "MATCH (p:Point) WHERE NOT p.id CONTAINS '_t' AND p.eventId IS NOT NULL RETURN p.id"
    ).result_set
    return [r[0] for r in rows]


# ── m2 lane: in-capture content-hash + paraphrase fold ──────────────────────


def test_m2_in_capture_repeat_is_content_hash_hit_single_node(sdk, monkeypatch):
    """The M2 mock echo mints one claim per utterance; the SAME sentence in
    two utterances previously minted TWO duplicate points.  Phase D folds the
    repeat onto the canonical — 1 node, second occurrence reported
    ``content_hash_hit`` (0 duplicate points)."""
    monkeypatch.setenv("TORTOISE_SESSION_EXTRACTOR", "m2")
    conv = [
        {"role": "user", "content": "The database schema needs normalization before the release."},
        {
            "role": "assistant",
            "content": "The database schema needs normalization before the release.",
        },
        {"role": "user", "content": "ok"},
    ]
    res = sdk._capture_session(conv)
    verdicts = [p["dedup"] for p in res["points"]]
    assert verdicts == [DEDUP_NEW, DEDUP_CONTENT_HASH_HIT], verdicts
    # both occurrences report the canonical point (same id)
    ids = {p["id"] for p in res["points"]}
    assert len(ids) == 1, ids
    proj = sdk._get_proj()
    claims = _claim_nodes(proj)
    assert len(claims) == 1, f"0 duplicate points — expected 1 claim, got {len(claims)}"
    # provenance stamped once (the minted canonical), never re-stamped
    assert _stamped_claim_ids(proj) == [res["points"][0]["id"]]


def test_m2_in_capture_paraphrase_is_rephrase_linked_single_node(sdk, monkeypatch):
    """A restatement (high token overlap, distinct text) of a claim minted
    earlier in the SAME capture resolves via the committed paraphrase band →
    ``rephrase_linked`` (REPHRASE-linked dedup: counts as survival of the
    existing unit, never a new point).  Deterministic, zero LLM."""
    monkeypatch.setenv("TORTOISE_SESSION_EXTRACTOR", "m2")
    conv = [
        {
            "role": "user",
            "content": "We should ship the web server first to unblock the mobile team.",
        },
        {
            "role": "assistant",
            "content": "We should ship the web server first and unblock the mobile team now.",
        },
        {"role": "user", "content": "ok"},
    ]
    res = sdk._capture_session(conv)
    verdicts = [p["dedup"] for p in res["points"]]
    assert verdicts == [DEDUP_NEW, DEDUP_REPHRASE_LINKED], verdicts
    assert len({p["id"] for p in res["points"]}) == 1
    claims = _claim_nodes(sdk._get_proj())
    assert len(claims) == 1, f"expected 1 claim after rephrase fold, got {len(claims)}"


def test_m2_distinct_claims_stay_new(sdk, monkeypatch):
    """Anti-gaming: unrelated claims never fold (no verdict beyond new)."""
    monkeypatch.setenv("TORTOISE_SESSION_EXTRACTOR", "m2")
    conv = [
        {
            "role": "user",
            "content": "We should ship the web server first to unblock the mobile team.",
        },
        {
            "role": "assistant",
            "content": "Quarry reingest runs at 62 percent since 3am this morning.",
        },
        {"role": "user", "content": "ok"},
    ]
    res = sdk._capture_session(conv)
    assert all(p["dedup"] == DEDUP_NEW for p in res["points"])
    assert len(_claim_nodes(sdk._get_proj())) == len(res["points"])


def test_m2_load_bearing_connective_swap_keeps_both_claims(sdk, monkeypatch):
    """A swapped operator is a RIVAL, so the in-capture seam must not fold it.

    `and`/`or` are frame words by their commonest role, so before the
    pair-level connective check both claims carried one content multiset,
    `rephrase_hit` returned a hit and the seam reached its `DETACH DELETE`
    (#5139).  Both claims must now survive as NEW — the assertion is on the
    node count, which is what the seam destroys.
    """
    monkeypatch.setenv("TORTOISE_SESSION_EXTRACTOR", "m2")
    conv = [
        {"role": "user", "content": "We ship and test the build."},
        {"role": "assistant", "content": "We ship or test the build."},
        {"role": "user", "content": "ok"},
    ]
    res = sdk._capture_session(conv)
    verdicts = [p["dedup"] for p in res["points"]]
    assert verdicts == [DEDUP_NEW, DEDUP_NEW], verdicts
    claims = _claim_nodes(sdk._get_proj())
    assert len(claims) == 2, f"the rival must not be deleted — got {len(claims)}"


def test_m2_operator_wired_repeat_kept_distinct_with_warning(sdk, monkeypatch):
    """Honest residual (anti-gaming): a duplicate whose minted node engaged
    operator wiring is NOT folded (folding would orphan the cue-gated edge) —
    it stays a distinct ``new`` point and the response says so."""
    monkeypatch.setenv("TORTOISE_SESSION_EXTRACTOR", "m2")
    # "because" is the m2 cue-gate word — the pair of identical claims is
    # operator-linked, so the second stays distinct.
    conv = [
        {
            "role": "user",
            "content": "We should ship the HTTP server first because the mobile team is blocked.",
        },
        {
            "role": "assistant",
            "content": "We should ship the HTTP server first because the mobile team is blocked.",
        },
        {"role": "user", "content": "ok"},
    ]
    res = sdk._capture_session(conv)
    verdicts = [p["dedup"] for p in res["points"]]
    assert verdicts == [DEDUP_NEW, DEDUP_NEW], verdicts
    assert any("not deduped" in w for w in res["warnings"]), res["warnings"]
    assert len(_claim_nodes(sdk._get_proj())) == 2, "operator-wired duplicate kept — 2 claim nodes"


def test_m2_one_sided_state_drop_keeps_both_claims(sdk, monkeypatch):
    """A one-sided state word is a RIVAL, so the in-capture seam must not fold
    it (#5134).

    "the flag for the rollout is off" / "the flag for the rollout" carries one
    content multiset once the state word is read as a detail added to the
    prior, so `rephrase_hit` returned a hit and the seam then `DETACH DELETE`d
    the folded rival — the state was destroyed.  Both claims must now survive
    as NEW; the assertion is on the NODE COUNT, which is what the seam
    destroys.

    The m2 lane is the one that resolves through `rephrase_hit` — the v2
    content-addressed seam folds only byte-identical content, so a v2-lane pin
    would pass with the fix reverted and assert nothing (it was written that
    way first, and the sabotage run caught it).
    """
    monkeypatch.setenv("TORTOISE_SESSION_EXTRACTOR", "m2")
    conv = [
        {"role": "user", "content": "The flag for the rollout is off."},
        {"role": "assistant", "content": "The flag for the rollout."},
        {"role": "user", "content": "ok"},
    ]
    res = sdk._capture_session(conv)
    verdicts = [p["dedup"] for p in res["points"]]
    assert verdicts == [DEDUP_NEW, DEDUP_NEW], (verdicts, res["points"])
    claims = _claim_nodes(sdk._get_proj())
    assert len(claims) == 2, f"the rival must not be deleted — got {len(claims)}"


@pytest.mark.parametrize(("prior", "rival"), [
    ("The cat chased the dog.", "The dog chased the cat."),
    # The middle is a frame RELATOR and no content token at all (`is`/`in` are
    # frame), so the exchange is read from the raw gap; the seam must keep
    # both here too.
    ("The key is in the lock.", "The lock is in the key."),
])
def test_m2_role_inversion_keeps_both_claims(sdk, monkeypatch, prior, rival):
    """An inverted ROLE is a RIVAL, so the in-capture seam must not fold it
    (#5131).

    ``the cat chased the dog`` / ``the dog chased the cat`` carries ONE content
    multiset — the skeleton is a set — so before the pair-level exchange check
    `rephrase_hit` returned a hit and the seam then `DETACH DELETE`d the folded
    rival: the inversion was destroyed rather than kept as a rival.  Both
    claims must now survive as NEW; the assertion is on the NODE COUNT, which
    is what the seam destroys.  The same holds when the two blocks trade slots
    around a frame relator rather than a content predicate.

    The m2 lane is the one that resolves through `rephrase_hit` — the v2
    content-addressed seam folds only byte-identical content, so a v2-lane pin
    would pass with the fix reverted and assert nothing (the same sabotage run
    that caught the state-drop pin's first draft).
    """
    monkeypatch.setenv("TORTOISE_SESSION_EXTRACTOR", "m2")
    conv = [
        {"role": "user", "content": prior},
        {"role": "assistant", "content": rival},
        {"role": "user", "content": "ok"},
    ]
    res = sdk._capture_session(conv)
    verdicts = [p["dedup"] for p in res["points"]]
    assert verdicts == [DEDUP_NEW, DEDUP_NEW], (verdicts, res["points"])
    claims = _claim_nodes(sdk._get_proj())
    assert len(claims) == 2, f"the rival must not be deleted — got {len(claims)}"


# ── v2 lane: content-addressed re-ingest idempotency ───────────────────────


def test_v2_cross_session_reingest_is_content_hash_hit(sdk):
    """v2 payload ids are deterministic pt_<sha> keys: re-capturing the SAME
    claim in a NEW session is a content-hash re-ingest → the second capture
    reports ``content_hash_hit``, mints ZERO new nodes, and never re-stamps
    the canonical's provenance (first-writer eventId preserved)."""
    conv = [
        {"role": "user", "content": "The database schema needs normalization before the release."},
        {"role": "user", "content": "ok"},
    ]
    r1 = sdk._capture_session(conv)
    r2 = sdk._capture_session(conv)  # fresh auto session id, same content
    assert all(p["dedup"] == DEDUP_NEW for p in r1["points"])
    assert r2["points"] and all(p["dedup"] == DEDUP_CONTENT_HASH_HIT for p in r2["points"]), [
        p["dedup"] for p in r2["points"]
    ]
    # same canonical id across captures
    assert {p["id"] for p in r1["points"]} == {p["id"] for p in r2["points"]}
    proj = sdk._get_proj()
    claims = _claim_nodes(proj)
    assert len(claims) == len(r1["points"]), (
        f"0 duplicate points across re-ingest — expected {len(r1['points'])}, got {len(claims)}"
    )
    # provenance belongs to the FIRST ingest only (never clobbered)
    stamped = _stamped_claim_ids(proj)
    assert stamped == [p["id"] for p in r1["points"]], stamped


# ── v2 seam via a stubbed extractor (S3-bypass coverage) ────────────────────


def _stub_extractor(payload_points, noops=None, operators=None):
    """Deterministic extract_session_v2 stub: fixed payload + noops/operators."""
    from tortoise.ids import content_hash

    def _fake(model, conversation, **kw):
        pts = []
        for content in payload_points:
            pid = f"pt_{content_hash(content)[:62]}"
            pts.append({"id": pid, "content": content,
                        "pointKind": "statement", "about_entities": [],
                        "search_keys": [], "quote": content[:200]})
        return {
            "payload": {"points": pts, "entities": [], "events": [],
                        "operators": list(operators or []),
                        "supersessions": []},
            "noops": list(noops or []), "errors": [], "warnings": [],
            "minted_kinds": [], "chain_notes": [], "link_before_create": [],
            "supersessions": [], "story_arc": "", "search": {},
            "stats": {},
        }

    return _fake


def test_v2_seam_in_capture_payload_repeat_folds(sdk, monkeypatch):
    """S3-bypass seam coverage: a payload carrying the same claim twice
    (extractor backstop) folds the second onto the first — 1 node, second
    occurrence content_hash_hit, no phantom."""
    content = "The schema needs normalization before the release."
    import tortoise.extractor_v2 as ev2
    monkeypatch.setattr(
        ev2, "extract_session_v2", _stub_extractor([content, content]))
    res = sdk._capture_session([{"role": "user", "content": "hello"}])
    verdicts = [p["dedup"] for p in res["points"]]
    assert verdicts == [DEDUP_NEW, DEDUP_CONTENT_HASH_HIT], verdicts
    assert len({p["id"] for p in res["points"]}) == 1
    claims = _claim_nodes(sdk._get_proj())
    assert len(claims) == 1, f"expected 1 claim node, got {len(claims)}"


def test_v2_seam_cross_id_content_hit_no_phantom_no_churn(sdk, monkeypatch):
    """Review fix (P1): a re-ingest whose identical content exists under a
    DIFFERENT id (a non-pt_/older node) must resolve to THAT node — the
    response reports the id the graph actually holds (never a phantom
    pt_<sha> that was never created) and the canonical's props/provenance
    are untouched (no first-writer churn)."""
    content = "The database schema needs normalization before the release."
    prior = sdk._create_point("statement", content, session_id="prior-session")
    proj = sdk._get_proj()
    import tortoise.extractor_v2 as ev2
    monkeypatch.setattr(ev2, "extract_session_v2",
                        _stub_extractor([content]))
    res = sdk._capture_session([{"role": "user", "content": "hello"}])
    assert res["points"]
    entry = res["points"][0]
    assert entry["dedup"] == DEDUP_CONTENT_HASH_HIT, entry
    assert entry["id"] == prior["id"], (
        "response id must be the node the graph holds — got a phantom")
    # the seeded canonical's session attribution is untouched (first-writer)
    rows = proj.g.query(
        "MATCH (n:Point {id:$id}) RETURN n.session_id",
        params={"id": prior["id"]},
    ).result_set
    assert rows[0][0] == "prior-session", rows[0]
    # no phantom pt_ node was created
    phantom = proj.g.query(
        "MATCH (n:Point) WHERE n.id STARTS WITH 'pt_' RETURN count(n)"
    ).result_set[0][0]
    assert phantom == 0, "no phantom content-addressed node may exist"


def test_v2_every_fold_onto_a_live_canonical_is_surfaced_and_attaches_its_source(
        sdk, monkeypatch):
    """⛔ #15700 review P1 — THE GATE IS GONE; the only refusal left is a MISSING node.

    This test used to pin the opposite: consolidation noops were surfaced ONLY for
    ``reason == "identical"`` on a capture-minted (``eventId``-carrying) ``pt_``
    canonical, because "cross-session rephrase dedup is deferred". That gate was
    the defect — a paraphrase fold happens at decision time, so its provenance
    must be written at decision time too, and a prior minted by the authored door
    (commit/mine/m2) carries Sources and no ``eventId`` at all.

    Both populations the gate refused are now surfaced and ATTACH the capture's
    source: a paraphrase fold, and an ``eventId``-less prior. The surviving refusal
    is a deleted canonical (the W6 race): linking a Source to an id nothing holds
    would mint a dangling reference, and the receipt says exactly that.
    """
    import tortoise.extractor_v2 as ev2

    # 1. A PARAPHRASE fold onto an eventId-less canonical that CARRIES a source
    #    (the authored/commit/mine/m2 shape) → surfaced + the new source attached.
    para_prior = sdk._create_point("statement", "the deploy succeeded under load",
                                   session_id="prior-session")
    monkeypatch.setattr(ev2, "extract_session_v2", _stub_extractor([], noops=[
        {"point_id": para_prior["id"], "reason": "paraphrase",
         "overlap": 0.8, "evidence": "value-signature equal"}]))
    res = sdk._capture_session([{"role": "user", "content": "hello"}])
    assert res["sources_attached"] == 1, res
    assert res["points"], "the paraphrase fold was not surfaced"
    assert not any("not surfaced" in w for w in res["warnings"]), res["warnings"]
    urls = {str(r[0]) for r in sdk._get_proj().g.ro_query(
        "MATCH (p:Point {id:$pid})-[:extractedFrom]->(s:Source) RETURN s.url",
        params={"pid": para_prior["id"]}).result_set}
    assert urls, "the paraphrase fold dropped the capture's source"

    # 2. An identical fold onto a prior with NO source at all → surfaced, and the
    #    source axis stays HONEST: an unknown source set never fabricates an
    #    attach (`_source_outcome`'s rule), it says so instead.
    orphan = sdk._create_point("statement", "unprovenanced identical claim")
    monkeypatch.setattr(ev2, "extract_session_v2", _stub_extractor([], noops=[
        {"point_id": orphan["id"], "reason": "identical",
         "overlap": 1.0, "evidence": "exact"}]))
    res2 = sdk._capture_session([{"role": "user", "content": "hello"}])
    assert res2["points"], "the identical fold was not surfaced"
    assert not any("not surfaced" in w for w in res2["warnings"]), res2["warnings"]
    assert res2["points"][0]["identity_outcome"]["source_state"] == "unknown", res2
    assert res2["sources_attached"] == 0, (
        "an unknown source set fabricated an attach: " f"{res2['points']}")

    # 3. A DELETED canonical (the id names no node) → skipped, and the receipt
    #    names the real cause (a missing node), never a policy about provenance.
    monkeypatch.setattr(ev2, "extract_session_v2", _stub_extractor([], noops=[
        {"point_id": "pt_deadbeef", "reason": "identical",
         "overlap": 1.0, "evidence": "exact"}]))
    res3 = sdk._capture_session([{"role": "user", "content": "hello"}])
    assert any("missing/unreadable" in w for w in res3["warnings"]), res3["warnings"]
    assert res3["points"] == [], res3["points"]


def test_v2_fold_lane_reports_stored_passthrough_props(sdk, monkeypatch):
    """#2949 (review F3): a surfaced consolidation fold is a dedup HIT — the
    same lane class as the points-loop resolution — so it reports the
    canonical's STORED passthrough props, not a hardcoded {}. Emitting {} for
    the SAME canonical the points loop describes with its four E3 fields was
    the asymmetry this PR set out to remove.

    MUTATION THAT REDS THIS TEST: restore ``"props": {}`` on the fold lane.
    """
    import tortoise.extractor_v2 as ev2
    content = "the fold lane must report the canonical's stored props"
    monkeypatch.setattr(ev2, "extract_session_v2",
                        _stub_extractor([content]))
    first = sdk._capture_session([{"role": "user", "content": "hello"}])
    assert len(first["points"]) == 1, first["points"]
    canonical_id = first["points"][0]["id"]
    assert canonical_id.startswith("pt_"), canonical_id
    # The created canonical stores the stub's quote and capture provenance.
    row = sdk._get_proj().g.query(
        "MATCH (n:Point {id:$id}) RETURN n.quote, n.eventId",
        params={"id": canonical_id}).result_set[0]
    assert row[0] == content[:200], row
    assert row[1], "capture-minted canonical must carry provenance (eventId)"

    # Re-capture with NO payload points and an 'identical' fold onto it.
    fold = _stub_extractor([], noops=[
        {"point_id": canonical_id, "reason": "identical",
         "overlap": 1.0, "evidence": "exact"}])
    monkeypatch.setattr(ev2, "extract_session_v2", fold)
    second = sdk._capture_session([{"role": "user", "content": "hello"}])
    assert len(second["points"]) == 1, second["points"]
    entry = second["points"][0]
    assert entry["id"] == canonical_id, entry
    assert entry["dedup"] == DEDUP_CONTENT_HASH_HIT, entry
    assert entry["props"] == {"quote": content[:200]}, entry


# ── EP pass targeting (first-time calibration of folded canonicals) ─────────


def test_capture_ep_target_ids_first_time_fold_calibration(sdk):
    """Review fix (P2): a folded canonical that never got calibrated (its
    own ingest's EP pass failed fail-open) must receive its FIRST calibration
    on a folded re-ingest; a live/calibrated canonical is never re-calibrated;
    minted entries always calibrate. The selector keys on the EP MARKERS, not
    on status (#1088 review P2) — the explicit-draft case is covered
    end-to-end by test_capture_never_promotes_a_folded_explicit_draft."""
    from tortoise.sdk import _capture_ep_target_ids
    proj = sdk._get_proj()
    live = sdk._create_point("statement", "live calibrated claim")
    # No promotion call: create_point's implicit status is live since #1088
    # (the old update_point(status="live") here was a redundant no-op).
    # Mark the live node as EP-calibrated (the state a successful ingest EP
    # pass leaves behind — the has_ep read the enrichment uses)
    proj.g.query(
        "MATCH (n:Point {id:$id}) SET n.ep_alpha=1.0, n.ep_beta=1.0",
        params={"id": live["id"]})
    # folded + live + calibrated → never re-calibrated (no EP churn)
    assert _capture_ep_target_ids(
        [{"id": live["id"], "dedup": DEDUP_CONTENT_HASH_HIT}], proj
    ) == []
    # a live node WITHOUT EP (its ingest EP pass failed fail-open) gets its
    # FIRST calibration on a folded re-ingest
    uncal = sdk._create_point("statement", "live but uncalibrated claim")
    assert _capture_ep_target_ids(
        [{"id": uncal["id"], "dedup": DEDUP_CONTENT_HASH_HIT}], proj
    ) == [uncal["id"]]
    # minted entries always calibrate
    assert _capture_ep_target_ids([{"id": live["id"]}], proj) == [live["id"]]


def test_capture_never_promotes_a_folded_explicit_draft(sdk, monkeypatch):
    """#1088 review P2: a capture that merely DEDUPS onto a point an agent
    explicitly created as draft must NOT promote it AND must leave it
    UNCALIBRATED. Only ids MINTED by this capture are promotion targets
    (#2104); the folded canonical may still be an EP/dirty target (the folded
    selector keys on the EP markers), but its explicit draft survives and the
    EP pass excludes drafts (``include_draft=False``), so it never receives a
    calibration. That is the folded explicit draft's intentional end state.

    MUTATION THAT REDS THIS TEST: drop ``promotion_ids`` so the folded leg's
    ids are promoted by ``_apply_capture_ingest_ep``.

    The folded canonical MUST be CAPTURE-MINTED (``pt_`` id + ``eventId``):
    the consolidation surface refuses to fold onto anything else
    (``sdk.py`` — ``reason != "identical" or not nid.startswith("pt_") or
    row is None or not row[1]``), so a directly-created draft never reaches
    the pass and the assertions below hold vacuously.
    """
    import tortoise.extractor_v2 as ev2
    proj = sdk._get_proj()
    # 1. Mint a canonical through a capture, so it carries the ``pt_`` id
    #    and provenance the fold surface requires.
    monkeypatch.setattr(ev2, "extract_session_v2",
                        _stub_extractor(["explicitly staged claim"]))
    first = sdk._capture_session([{"role": "user", "content": "seed"}])
    canonical_id = first["points"][0]["id"]
    assert canonical_id.startswith("pt_"), canonical_id
    # 2. The agent stages it draft and it carries NO EP calibration (its own
    #    ingest pass failed fail-open / never ran) — the folded selector keys
    #    on the EP markers, so it IS a target.
    proj.g.query(
        "MATCH (n:Point {id:$id}) SET n.status='draft' "
        "REMOVE n.posterior_alpha, n.posterior_beta, n.ep_alpha, n.ep_beta",
        params={"id": canonical_id})
    assert sdk._get_point(canonical_id)["status"] == "draft"
    # 3. A later capture folds onto the explicit draft (no payload points).
    fold = _stub_extractor([], noops=[
        {"point_id": canonical_id, "reason": "identical",
         "overlap": 1.0, "evidence": "exact"}])
    monkeypatch.setattr(ev2, "extract_session_v2", fold)
    res = sdk._capture_session([{"role": "user", "content": "hello"}])
    after = sdk._get_point(canonical_id)
    assert after["status"] == "draft", (
        "an explicitly-drafted point a later capture deduped onto was "
        f"promoted: {res}"
    )
    assert after.get("posterior_alpha") is None \
        and after.get("ep_alpha") is None, (
            "a folded explicit draft must stay uncalibrated: it is never "
            f"promoted, so the draft-excluding EP pass cannot reach it: {after}"
        )


def test_capture_promotes_a_new_operator_over_an_already_calibrated_fold(
        sdk, monkeypatch):
    """#1088 review P2: a capture whose payload points ALL fold onto
    canonicals that are ALREADY calibrated, yet which wires a NEW operator,
    must still promote that operator live.

    The ingest-EP pass was gated on the CALIBRATION selector's own result
    (``if ep_ids:``) at both capture call sites.  ``_capture_ep_target_ids``
    keys on the EP markers (``n.posterior_alpha IS NULL AND n.ep_alpha IS
    NULL``) and returns ``[]`` for a folded canonical that already carries
    them, so the pass never ran: the IMPL operator this capture created
    stayed ``status='draft'`` — EP-inert under the #780 live-only selector,
    with no public promote path.  ``e96b01681`` widened the promotion JOIN to
    ``(c.id IN $ids OR o.id IN $op_ids)`` but left the guard, so only the
    folded-but-UNCALIBRATED sub-case (where ``ep_ids`` is non-empty) was
    fixed — and the helper's ``if not claim_ids: return`` blocked the
    operator-only call as well.

    MUTATION THAT REDS THIS TEST: restore ``if ep_ids:`` as the guard on the
    ingest-EP pass (either capture call site), or restore
    ``if not claim_ids: return`` in ``_apply_capture_ingest_ep``.
    """
    import tortoise.extractor_v2 as ev2
    from tortoise.ids import content_hash
    from tortoise.sdk import _capture_ep_target_ids

    a = "the schema migration lands before the release cut"
    b = "the release cut waits on the schema migration"
    pid_a = f"pt_{content_hash(a)[:62]}"
    pid_b = f"pt_{content_hash(b)[:62]}"

    # 1st capture mints the two canonicals (no operator wired).
    monkeypatch.setattr(ev2, "extract_session_v2", _stub_extractor([a, b]))
    first = sdk._capture_session([{"role": "user", "content": "hello"}])
    assert {p["id"] for p in first["points"]} == {pid_a, pid_b}, first["points"]

    proj = sdk._get_proj()
    # Make BOTH canonicals ALREADY calibrated — the state a successful ingest
    # EP pass leaves behind (the same EP-marker write the unit test above
    # uses), so the folded selector nominates nothing.
    proj.g.query(
        "MATCH (n:Point) WHERE n.id IN $ids "
        "SET n.ep_alpha=1.0, n.ep_beta=1.0",
        params={"ids": [pid_a, pid_b]})
    # Pin the defect's precondition: the calibration selector finds NOTHING
    # for this all-folded payload.
    assert _capture_ep_target_ids(
        [{"id": pid_a, "dedup": DEDUP_CONTENT_HASH_HIT},
         {"id": pid_b, "dedup": DEDUP_CONTENT_HASH_HIT}], proj) == []

    # 2nd capture: both points fold onto the calibrated canonicals and the
    # payload wires a NEW operator between them.
    operators = [{"src": pid_a, "dst": pid_b, "op_type": "IMPL",
                  "direction": "unidirectional"}]
    monkeypatch.setattr(ev2, "extract_session_v2",
                        _stub_extractor([a, b], operators=operators))
    second = sdk._capture_session([{"role": "user", "content": "hello"}])
    assert [p["dedup"] for p in second["points"]] == [
        DEDUP_CONTENT_HASH_HIT, DEDUP_CONTENT_HASH_HIT], second["points"]

    rows = proj.g.query(
        "MATCH (o:Point {is_operator:true, op_type:'IMPL'})"
        "-[:IMPL]->(c:Point) WHERE c.id IN $ids "
        "RETURN DISTINCT o.id, o.status",
        params={"ids": [pid_a, pid_b]}).result_set
    assert len(rows) == 1, (
        f"the payload must wire exactly one NEW operator: {rows}")
    assert rows[0][1] == "live", (
        "the operator this capture created over an already-calibrated fold "
        f"stayed draft: {rows}")


def test_capture_promotes_operator_when_all_payload_folds_are_paraphrase(
        sdk, monkeypatch):
    """#1088 review P2: a capture whose payload points ALL fold as
    PARAPHRASE noops still wires a NEW operator — that operator must go live.

    The surfacing block skips every fold whose ``reason != "identical"``, so
    a paraphrase-fold capture has ``extracted == []`` even though the
    extractor resolved its operator endpoints onto existing canonicals and
    ``apply_payload_operators`` minted an IMPL operator for it
    (``meta["operator_ids"]`` is non-empty).  ``sdk.capture_session`` nested
    the whole ingest-EP/promotion pass inside ``if extracted:``, so the pass
    never ran and the operator stayed ``status='draft'`` — EP-inert under the
    #780 live-only selector, with no public promote path — while the hosted
    mirror (which has no such wrapper) promoted it: the documented
    byte-parity drift.  The calibration selector alone must stay guarded by
    ``extracted``; the run condition is EITHER list non-empty.

    MUTATION THAT REDS THIS TEST: restore the ``if extracted:`` wrapper
    around the ``_capture_ep_target_ids``/operator decision in
    ``sdk.capture_session``.
    """
    import tortoise.extractor_v2 as ev2
    from tortoise.ids import content_hash
    from tortoise.sdk import _capture_ep_target_ids

    a = "the schema migration lands before the release cut"
    b = "the release cut waits on the schema migration"
    pid_a = f"pt_{content_hash(a)[:62]}"
    pid_b = f"pt_{content_hash(b)[:62]}"

    # 1st capture mints the two canonicals (no operator wired).
    monkeypatch.setattr(ev2, "extract_session_v2", _stub_extractor([a, b]))
    first = sdk._capture_session([{"role": "user", "content": "hello"}])
    assert {p["id"] for p in first["points"]} == {pid_a, pid_b}, first["points"]

    proj = sdk._get_proj()
    # Both canonicals ALREADY calibrated, so the calibration selector has
    # NOTHING to nominate for this all-folded payload — the wired operator is
    # the capture's ONLY work item.
    proj.g.query(
        "MATCH (n:Point) WHERE n.id IN $ids "
        "SET n.ep_alpha=1.0, n.ep_beta=1.0",
        params={"ids": [pid_a, pid_b]})
    # Pin the precondition with the ACTUAL folded ids — `_capture_ep_target_ids([], proj)`
    # is trivially [] and would pin nothing.
    assert _capture_ep_target_ids(
        [{"id": pid_a, "dedup": DEDUP_CONTENT_HASH_HIT},
         {"id": pid_b, "dedup": DEDUP_CONTENT_HASH_HIT}], proj) == []

    # 2nd capture: EVERY payload point folds as a PARAPHRASE noop (the
    # surfacing block skips them — not ``identical``), so ``extracted == []``
    # while the payload wires a NEW operator between the two canonicals.
    noops = [
        {"point_id": pid_a, "reason": "paraphrase", "overlap": 0.8,
         "evidence": "value-signature equal", "content": a},
        {"point_id": pid_b, "reason": "paraphrase", "overlap": 0.8,
         "evidence": "value-signature equal", "content": b},
    ]
    operators = [{"src": pid_a, "dst": pid_b, "op_type": "IMPL",
                  "direction": "unidirectional"}]
    monkeypatch.setattr(ev2, "extract_session_v2",
                        _stub_extractor([], noops=noops, operators=operators))
    second = sdk._capture_session([{"role": "user", "content": "hello"}])
    # ⛔ #15700 WU 3 REVERSED THE OLD CONTRACT, on purpose. Before it, this block
    # pinned "paraphrase folds must never be surfaced": the capture skipped every
    # NOOP whose reason was not `identical`, so a folded claim's new Source had
    # nowhere to land (the WU 0 witness-loss class). A paraphrase fold is now
    # SURFACED and its source attached, decided by `dedup_service`, so the
    # property to pin is the one that actually matters and is strictly stronger
    # than an empty list: NO new Point was minted, and every folded claim says
    # what happened to its provenance.
    assert len(second["points"]) == 2, (
        "both paraphrase folds must be surfaced with their source decision: "
        + repr(second["points"]))
    canonicals = proj.g.ro_query(
        "MATCH (n:Point) WHERE n.id IN $ids RETURN count(n)",
        params={"ids": [pid_a, pid_b]}).result_set[0][0]
    assert canonicals == 2, (
        f"a paraphrase fold must never mint a Point (got {canonicals})")
    assert {row["id"] for row in second["points"]} == {pid_a, pid_b}, (
        "a folded claim must resolve to an EXISTING canonical, never a new id: "
        + repr([row["id"] for row in second["points"]]))
    for row in second["points"]:
        outcome = (row.get("identity_outcome") or {}).get("outcome")
        assert outcome == "attach_source", (
            f"a fold onto a new session source must ATTACH it, not no-op: {row}")

    rows = proj.g.query(
        "MATCH (o:Point {is_operator:true, op_type:'IMPL'})"
        "-[:IMPL]->(c:Point) WHERE c.id IN $ids "
        "RETURN DISTINCT o.id, o.status",
        params={"ids": [pid_a, pid_b]}).result_set
    assert len(rows) == 1, (
        f"the payload must wire exactly one NEW operator: {rows}")
    assert rows[0][1] == "live", (
        "the operator created by an all-paraphrase-fold capture stayed "
        f"draft: {rows}")


# ── Pure classifier ─────────────────────────────────────────────────────────


class TestDedupClassifyPure:
    def test_exact_hit_by_content_hash(self):
        from tortoise.dedup_classify import exact_hit_id
        from tortoise.ids import content_hash

        canon = {content_hash("same claim text"): "pt_a"}
        assert exact_hit_id(canon, "same claim text") == "pt_a"
        assert exact_hit_id(canon, "same claim text!") is None  # not byte-equal
        assert exact_hit_id({}, "x") is None

    def test_rephrase_band_excludes_exact_and_low_overlap(self):
        from tortoise.dedup_classify import rephrase_hit

        canon = [("pt_a", "We should ship the web server first to unblock the mobile team.")]
        # high-overlap restatement → paraphrase hit
        hit = rephrase_hit(
            canon, "We should ship the web server first and unblock the mobile team now."
        )
        assert hit is not None and hit[0] == "pt_a"
        # unrelated → no hit
        assert rephrase_hit(canon, "Quarry reingest runs at 62 percent since 3am.") is None
        # byte-identical text belongs to the content-hash leg, never the band
        assert rephrase_hit(canon, canon[0][1]) is None


# ── Hosted surface byte-parity + verb preservation ─────────────────────────


def test_hosted_and_mirror_reingest_parity(client):
    """The hosted write-verb enrichment keeps the seam's Phase D verdicts
    (a re-ingest reports ``content_hash_hit``, never a fabricated ``new``)
    and the SDK mirror speaks the SAME dedup contract for the same
    conversation against the same graph: first ingest = ``new``, every
    subsequent ingest = ``content_hash_hit`` with 0 new nodes and the
    first-writer provenance never re-stamped."""
    conv = [
        {"role": "user", "content": "The database schema needs normalization before the release."},
        {"role": "user", "content": "ok"},
    ]
    r1 = client.post("/v1/sessions", json={"conversation": conv})
    assert r1.status_code == 200, r1.text
    b1 = r1.json()
    assert b1["points"] and all(p["dedup"] == DEDUP_NEW for p in b1["points"]), b1["points"]
    r2 = client.post("/v1/sessions", json={"conversation": conv})
    assert r2.status_code == 200, r2.text
    b2 = r2.json()
    assert b2["points"] and all(p["dedup"] == DEDUP_CONTENT_HASH_HIT for p in b2["points"]), b2[
        "points"
    ]
    # frozen-verb per-point surface + canonical id preserved across the hit
    for p in b2["points"]:
        assert p.get("point_id") == p.get("id")
        assert "status" in p and "ep_updated" in p
    assert {p["id"] for p in b1["points"]} == {p["id"] for p in b2["points"]}

    # Mirror parity: the same conversation against the same graph (the
    # client fixture pins the SDK to one temp DB) reports the SAME contract.
    import tortoise.hosted_api as ha_mod

    sdk = ha_mod._make_sdk(namespace="team-001")
    m1 = sdk._capture_session(conv)
    m2 = sdk._capture_session(conv)
    assert m1["points"] and all(p["dedup"] == DEDUP_CONTENT_HASH_HIT for p in m1["points"]), m1[
        "points"
    ]
    assert m2["points"] and all(p["dedup"] == DEDUP_CONTENT_HASH_HIT for p in m2["points"]), m2[
        "points"
    ]
    proj = sdk._get_proj()
    claims = _claim_nodes(proj)
    assert len(claims) == len(b1["points"]), (
        f"0 duplicate points across 4 ingests — expected "
        f"{len(b1['points'])} claims, got {len(claims)}"
    )
    assert _stamped_claim_ids(proj) == [p["id"] for p in b1["points"]], (
        "first-writer provenance never re-stamped"
    )


def test_sdk_mirror_speaks_memory_write_v1_verb(sdk, monkeypatch):
    """W5 Phase A+B mirror-parity (#2104, indicator 2 / S12): the SDK capture
    mirror speaks the SAME frozen ``memory_write_v1`` write verb as the hosted
    surface — ``protocol_version`` on every WRITE-BACK response (a pre-write
    gate rejection such as empty/blank carries no verb), a REQUIRED
    provenance block, and per-point ``status``/``ep_updated``/``point_id``
    enriched from GRAPH truth (never fabricated).

    Why this is not a duplicate of the hosted verb test: the W2 write-path CI
    gate drives THIS surface (`tests/eval/write_path/runner.py` calls
    ``sdk.capture_session``), so before this the gate's own lane never
    received the frozen verb — ``protocol_version`` was absent because
    the envelope was wired on the hosted capture surface only. A field on an
    existing approved method, not a surface change.

    MUTATION THAT REDS THIS TEST: drop the ``build_write_verb`` wrap at the end
    of ``TortoiseSDK.capture_session`` (``tortoise/sdk.py``) — the response
    then reverts to the legacy dict and the ``protocol_version``/``status``/
    ``provenance``/``error`` assertions red. The per-point enrichment loop runs
    BEFORE the wrap, so the points stay enriched under that single mutation;
    the fail-open edge of that same loop is pinned by
    ``test_capture_session.py::test_phase_e_sdk_mirror_verification_fail_open_omits_marker``.
    """
    monkeypatch.setenv("TORTOISE_SESSION_EXTRACTOR", "m2")
    conv = [
        {"role": "user",
         "content": "The auth dead-end is the top issue because it blocks "
                    "every deploy."},
        {"role": "assistant",
         "content": "Therefore we should ship serve --http first."},
    ]
    res = sdk._capture_session(conv, session_id="w5-verb-mirror", harness="pi")
    # S12: the frozen verb speaks on the mirror, not only on hosted.
    assert res["protocol_version"] == "memory_write_v1", res
    assert res["status"] in ("ok", "partial"), res
    assert res["provenance"]["source_session"] == "w5-verb-mirror", res
    assert res["provenance"]["source_harness"] == "pi", res
    assert res["provenance"]["ingested_at"], res
    assert res["error"] is None, res
    # Indicator 3 on the mirror: per-point facts read from the graph AFTER
    # the ingest EP pass — the wired m2 claim pair is live + calibrated.
    assert res["points"], res
    for p in res["points"]:
        assert p["point_id"] == p["id"], p
        assert p["status"] == "live", p
        assert p["ep_updated"] is True, p
    # The disclosure marker rides the same graph-verified ids (never wider).
    assert {e["point_id"] for e in res["surfaced"]} <= {p["id"] for p in res["points"]}, \
        res["surfaced"]


def test_hosted_capture_promotes_operator_with_no_ep_target(client, monkeypatch):
    """#1088: the HOSTED capture mirror promotes a capture's own operator even
    when there is no EP target — the byte-parity half of
    ``sdk.capture_session``'s gate.

    Both capture call sites must run the pass on ``ep_ids or operator_ids``:
    a capture whose points ALL fold onto ALREADY-calibrated canonicals has
    ``ep_ids == []`` yet can still have wired a NEW IMPL operator. Gating on
    ``ep_ids`` alone leaves it ``draft`` (EP-inert, no public promote path).

    MUTATION THAT REDS THIS TEST: restore ``if ep_ids:`` at the hosted call
    site (``tortoise/hosted_api.py`` — ``_capture_session_impl``).
    """
    import tortoise.extractor_v2 as ev2
    import tortoise.hosted_api as ha_mod
    from tortoise.ids import content_hash

    a = "the schema migration lands before the release cut"
    b = "the release cut waits on the schema migration"
    pid_a = f"pt_{content_hash(a)[:62]}"
    pid_b = f"pt_{content_hash(b)[:62]}"

    # 1st hosted capture mints the two canonicals (no operator wired).
    monkeypatch.setattr(ev2, "extract_session_v2", _stub_extractor([a, b]))
    r1 = client.post("/v1/sessions",
                     json={"conversation": [{"role": "user",
                                             "content": "seed"}]})
    assert r1.status_code == 200, r1.text

    sdk = ha_mod._make_sdk(namespace="team-001")
    proj = sdk._get_proj()
    proj.g.query(
        "MATCH (n:Point) WHERE n.id IN $ids "
        "SET n.ep_alpha=1.0, n.ep_beta=1.0",
        params={"ids": [pid_a, pid_b]})

    # 2nd hosted capture: both points fold onto the calibrated canonicals and
    # the payload wires a NEW operator between them.
    operators = [{"src": pid_a, "dst": pid_b, "op_type": "IMPL",
                  "direction": "unidirectional"}]
    monkeypatch.setattr(ev2, "extract_session_v2",
                        _stub_extractor([a, b], operators=operators))
    r2 = client.post("/v1/sessions",
                     json={"conversation": [{"role": "user",
                                             "content": "second"}]})
    assert r2.status_code == 200, r2.text

    rows = proj.g.query(
        "MATCH (o:Point {is_operator:true, op_type:'IMPL'})-[:IMPL]->(c:Point) "
        "WHERE c.id IN $ids RETURN DISTINCT o.id, o.status",
        params={"ids": [pid_a, pid_b]}).result_set
    assert rows, "the hosted capture must have wired an operator"
    assert all(r[1] == "live" for r in rows), rows
