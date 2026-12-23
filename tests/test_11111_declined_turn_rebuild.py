"""#11111 — a capture whose record write is REFUSED falls back to the graph, and
the journal must say so: the re-journaled `PointAdded` makes the turns
recreatable, so a rebuild no longer refuses forever with
`RebuildDroppedEpisodicPoints`.

The carrier (`TurnsRecorded`) was the write that was REFUSED, and it folds
nowhere in the graph (#10067) — so the graph-held lane's node-creating record is
the honest journal entry for the turns the graph now holds. `#10017` R1 journals
the removal of a purged turn, so a declined turn that is later purged stays gone
across a rebuild.
"""

from __future__ import annotations

import pytest

import tortoise.record_projection as rp
import tortoise.sdk as sdk_mod
from tortoise.log import EventLog
from tortoise.sdk import TortoiseSDK

SESSION_ID = "sess_declined_11111"
CONV = [
    {"role": "user", "content": "We chose FalkorDB for the hot cache."},
    {"role": "assistant", "content": "Noted, that is a reasonable choice."},
]
TURN_IDS = [f"{SESSION_ID}_t{i}" for i in range(len(CONV))]
NOW = "2026-10-25T00:00:00+00:00"
NODE_FACTS = (
    "t.content, t.speaker, t.status, t.createdAt, t.is_episodic, "
    "t.pointKind, t.content_hash, t.embedding"
)


@pytest.fixture(autouse=True)
def _offline_extractor(monkeypatch):
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")


def _turn_ids(proj):
    return sorted(sdk_mod._capture_turn_ids(proj, SESSION_ID))


def _records(log_path):
    return [r for r in EventLog(log_path).read_all() if isinstance(r, dict)]


def _declined_capture(tmp_path, monkeypatch, spelling, prior=None):
    """Capture with the record armed and its write refusing (both spellings)."""
    from tortoise.record_writer import RecordWrite, RecordWriteOutcome

    monkeypatch.setenv("TORTOISE_RECORD_DSN", "postgresql://unused/record")

    if spelling == "none":
        def seam(*_a, **_k):
            return None
    else:
        def seam(*_a, **_k):
            return RecordWrite(outcome=RecordWriteOutcome.REFUSED, events=0,
                               statements=0)
    monkeypatch.setattr("tortoise.record_writer.write_live_record", seam,
                        raising=False)
    # no Postgres driver here: the prior read / residue read degrade to empty
    # (or to `prior`, for a test that needs the record to HOLD a prior row)
    monkeypatch.setattr(sdk_mod, "_record_prior_vectors",
                        lambda *a, **k: (prior if prior is not None else {}))
    monkeypatch.setattr(sdk_mod, "_record_turn_residue", lambda *a, **k: [])

    log_path = str(tmp_path / "events" / "sdk.jsonl")
    sdk = TortoiseSDK(str(tmp_path / "tortoise.db"), event_log_path=log_path)
    sdk._bind_record_tenant("org-1", "g-1")
    sdk_mod._write_session_and_turns(
        sdk._get_proj(), sdk, SESSION_ID, CONV, now=NOW)
    return sdk, log_path


@pytest.mark.parametrize("spelling", ["none", "refused"])
def test_a_declined_capture_is_rebuildable_and_recreates_its_turns(
        tmp_path, monkeypatch, spelling):
    """The refused carrier leaves the turns in the graph; the journal carries a
    node-creating record for exactly those turns, so rebuild == live."""
    sdk, log_path = _declined_capture(tmp_path, monkeypatch, spelling)
    try:
        proj = sdk._get_proj()
        assert _turn_ids(proj) == TURN_IDS, (
            "the refused record must rescue the turns into the graph")
        records = _records(log_path)
        added = [r["point"]["id"] for r in records
                 if r.get("type") == "PointAdded"]
        assert added == TURN_IDS, (
            "the declined turns were not re-journaled as `PointAdded` — the "
            "journal holds no creation record for the graph's episodic turns")
        assert any(r.get("type") == rp.TURNS_RECORD_TYPE for r in records), (
            "the carrier that was REFUSED must still be the journal record of "
            "the record write attempt")

        live = proj.g.query(
            f"MATCH (t:Point {{id:$tid}}) RETURN {NODE_FACTS}",
            params={"tid": TURN_IDS[0]}).result_set
        proj.rebuild(EventLog(log_path), confirm_destructive=True)
        assert _turn_ids(proj) == TURN_IDS, (
            "the rebuild dropped the declined turns instead of recreating them")
        rebuilt = proj.g.query(
            f"MATCH (t:Point {{id:$tid}}) RETURN {NODE_FACTS}",
            params={"tid": TURN_IDS[0]}).result_set
        assert live and live == rebuilt, (
            f"a rebuilt turn differs from the live node: {live} vs {rebuilt}")
    finally:
        sdk.close()


def test_a_purged_declined_turn_is_not_resurrected_by_a_rebuild(
        tmp_path, monkeypatch):
    """#10017 R1: the purge journals the removal, so the re-journaled
    `PointAdded` cannot bring a purged declined turn back."""
    sdk, log_path = _declined_capture(tmp_path, monkeypatch, "refused")
    try:
        proj = sdk._get_proj()
        # There IS a creation record to resurrect before the purge — this pin
        # makes the leg red on a revert of the #11111 re-journal (review P3).
        assert [r["point"]["id"] for r in _records(log_path)
                if r.get("type") == "PointAdded"] == TURN_IDS
        rows = proj.g.query(
            "MATCH (s:Session {id:$sid})-[:CONTAINS]->(p:Point) "
            "WHERE p.is_episodic = true AND p.pointKind = 'event' "
            "DETACH DELETE p RETURN p.id",
            params={"sid": SESSION_ID}).result_set
        removed = sorted(r[0] for r in rows if r and isinstance(r[0], str))
        assert removed == TURN_IDS
        outcomes = sdk._journal_turn_removal(removed)
        assert all(v is True for v in outcomes.values()), outcomes

        proj.rebuild(EventLog(log_path), confirm_destructive=True)
        assert _turn_ids(proj) == [], (
            "a purged declined turn was resurrected by the rebuild")
    finally:
        sdk.close()


def test_a_record_replay_heals_the_rows_the_refusal_dropped(tmp_path, monkeypatch):
    """RESIDUAL PIN, not coverage of the #11111 re-journal.

    The stated residual — on a later record replay the REFUSED carrier still
    projects one `public.point` row per declined turn — is reachable. This is a
    property of the pre-existing carrier/`_turn_row_statements` (already green
    on `main` before the re-journal); reverting every line of the `sdk.py`
    hunk leaves it green. It is kept to redden if a future carrier removal
    drops the record rows, NOT as evidence that the declined turns are
    re-journaled as `PointAdded` (the rebuild tests above carry that).
    """
    sdk, log_path = _declined_capture(tmp_path, monkeypatch, "refused")
    try:
        carrier = next(r for r in _records(log_path)
                       if r.get("type") == rp.TURNS_RECORD_TYPE)
        statements = rp.mutations_for(
            carrier, org_id="org-1", graph_id="g-1")
        inserts = [s for s in statements
                   if s.sql.startswith("INSERT INTO public.point")]
        assert inserts, [s.sql[:60] for s in statements]
        point_params = " ".join(str(p) for s in inserts for p in s.params)
        for turn_id in TURN_IDS:
            assert turn_id in point_params, (turn_id, point_params)
    finally:
        sdk.close()


def test_a_refused_recapture_does_not_journal_the_records_vector(
        tmp_path, monkeypatch):
    """#11111 review P2: the re-journaled `PointAdded` carries the write's
    READ-BACK vector, never the record's prior one.

    The record HOLDS a prior row for each turn with a vector and unchanged
    text; this capture encodes none (`turn_embs` are `None`) and the record
    write is REFUSED, so the graph is the store and the fallback write leaves
    `t.embedding = NULL` (fresh node: the preserve arm cannot apply). Keeping
    the record snapshot's vector in the journal would make a rebuild stamp a
    vector the live node does not hold — `derived = replay(journal)` false."""
    from tortoise.record_read import PriorTurn

    texts, _ = sdk_mod._capture_turn_texts_with_redactions(CONV)
    prior_vector = [0.5] * 8
    prior = {
        tid: PriorTurn(content=texts[i], embedding=prior_vector,
                       created_at=NOW, status="live")
        for i, tid in enumerate(TURN_IDS)
    }
    sdk, log_path = _declined_capture(tmp_path, monkeypatch, "refused",
                                      prior=prior)
    try:
        proj = sdk._get_proj()
        added = [r for r in _records(log_path)
                 if r.get("type") == "PointAdded"]
        assert [r["point"]["id"] for r in added] == TURN_IDS, (
            "the declined turns were not re-journaled as `PointAdded`")
        assert all(r["point"].get("embedding") is None for r in added), (
            "the re-journal kept the record's prior vector while the graph "
            "node the write left holds none (#11111 P2)")
        live = proj.g.query(
            f"MATCH (t:Point {{id:$tid}}) RETURN {NODE_FACTS}",
            params={"tid": TURN_IDS[0]}).result_set
        proj.rebuild(EventLog(log_path), confirm_destructive=True)
        rebuilt = proj.g.query(
            f"MATCH (t:Point {{id:$tid}}) RETURN {NODE_FACTS}",
            params={"tid": TURN_IDS[0]}).result_set
        assert live and live == rebuilt, (
            f"a rebuilt turn differs from the live node: {live} vs {rebuilt}")
    finally:
        sdk.close()
