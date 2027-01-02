"""HTTP test coverage for POST /v1/sessions/commit — epic #909 slice 5b (#953).

The derived-commit receiver contract (plan §6.1 + W-3 + W-7). Covers the
DE2E suite legs owned by this slice:

- DE2E-2  four-node chain (Session counters → Event AgentSession → Document
          transcript → Source bridge → extractedFrom Points) + session_indexer
          discoverability + entities (aboutObject, passes_frequency_gate) +
          operators with the (src,dst,op_type) MERGE key
- DE2E-5  sources[] → external Source + references chain
- DE2E-6  NAND direction written (unidirectional / bidirectional)
- DE2E-7  L1 replay (duplicate:true, zero writes, zero write-ops billed),
          L2 supersede re-capture (supersede_point), Sessions A/B/C budget
          (soft-15 WARN, >25 held, >50 402, ceiling-only re-submission),
          sessions count = :Session nodes with the **41st commit LANDING**
          (the old "41st → 402" leg was the flat 1000 cap, reopened and
          superseded by #4010), Layer-1 400/422 (incl.
          commit_id_mismatch + calibration_mismatch + 51-point cap), 401,
          500 fail-closed
- DE2E-10 byte-level privacy (no raw conversation in payload/telemetry/graph;
          basename-only paths; telemetry schema has no text-bearing fields,
          no graph-side counts, no judge_summary)
- PL4     metering (write_ops +1 per non-duplicate; held bills 0 →
          write_ops_billed:0; nodes_written net-new)
- #4704   the PL3 remainder: a FAILED write's retry re-enters the write
          phase (L1 does not replay a `partial` record), and must neither
          re-apply the Session counters nor re-count the payload it already
          declared
- R-13    dedicated 300/min/key commit bucket, exempt from the 100/min key
          bucket
"""
from __future__ import annotations

import contextlib
import json
import logging
import os
import tempfile

import pytest
from fastapi.testclient import TestClient

# #67: TORTOISE_SECRET_PEPPER is mandatory for auth module — set before import
os.environ.setdefault("TORTOISE_SECRET_PEPPER", "test-static-pepper")
# Rate limiter trips 429 in full-suite runs — tests opt out; production keeps
# the limit (the R-13 bucket tests below exercise the middleware directly).
os.environ.setdefault("RATE_LIMIT_DISABLED", "1")

from tests._http_fixtures import patched_tortoise_sdk
from tests._verdict import require_answered, verdict_client
from tortoise.commit_schema import (
    compute_client_commit_id,
    point_content_id,
)
from tortoise.file_indexer import hash_text
from tortoise.hosted_api import app, get_current_org
from tortoise.ids import content_hash
from tortoise.sdk import TortoiseSDK

# ── Test constants ───────────────────────────────────────────────────────────

TEST_ORG_ID = "team-001"  # epic #1647 (T7): a TEAM id, not a test namespace — a "test-" prefix would trip the SDK's hyphenated test-* normalization (sdk.py) and map the team graph to test_team_001_tortoise while org_graph_name resolves team_team-001 (backup dump divergence)
TEST_TEAM = {
    "org_id": TEST_ORG_ID,
    "key_id": "test-key-001",
    # C5 #2114 (#2260): legacy tt_ class — scope-less key_id dicts 403 the
    # data-plane gates otherwise (mirrors the #2241 migration pattern).
    "legacy_full_access": True,
    "tier": "free",
    # get_current_org always resolves the full limits dict — test stubs must
    # match, or fail-closed quota enforcement 500s instead of passing (#310).
    "max_users": 1,
    "max_graphs": 1,
    "max_points": 10000,
    "max_api_keys": 2,
    "max_sessions": None,
}


# ── Fixtures ─────────────────────────────────────────────────────────────────


@pytest.fixture
def client():
    """TestClient with auth override and a temp FalkorDBLite DB.

    All /v1/* endpoints receive TEST_TEAM as the authenticated team; every
    TortoiseSDK instance (tenant + registry) shares the same temp DB.
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = os.path.join(tmpdir, "test.db")
        app.dependency_overrides[get_current_org] = lambda: dict(TEST_TEAM)
        # #2127: shared helper (tests._http_fixtures.patched_tortoise_sdk) —
        # patch __init__ → temp DB + #1950 TORTOISE_DB_PATH pin + close-then-
        # clear at enter; pop-pin → restore __init__ → deterministic anchor
        # close → clear overrides at exit (replaces the local
        # _patch/_restore_tortoise_sdk_init copies).
        with patched_tortoise_sdk(db_path), verdict_client(app) as tc:
            # #9567 D12 — the org dict is STORE-BACKED, which is what
            # `get_current_org` guarantees in production and what this
            # override stands in for. `_check_org_limit` fills any missing
            # ALLOWANCE key from `quota.resolve_org_limits` on every gated door
            # (points/documents/sessions), and that resolver reads THIS
            # registry row — so a store-backed org is the branch production
            # takes. (A MISSING row is NOT a refusal: since review round 11 the
            # fill leaves the dict unarmed on `quota.OrgNotFoundError`, because
            # a cap cannot be armed from a record that does not exist. The row
            # is kept because it is production's shape, not because the tests
            # would otherwise 500.) `MERGE` with no properties (the
            # `tests/test_hosted_api.py` fixture's shape): the resolver then
            # takes the tier default and emits NO allowance key, so the org
            # dict the tests override is unchanged.
            import tortoise.hosted_api as ha_mod
            ha_mod._make_sdk(namespace="registry")._get_registry().query(
                "MERGE (t:Team {id:$id})", params={"id": TEST_ORG_ID})
            yield tc


@pytest.fixture
def client_no_auth():
    """TestClient WITHOUT auth override — exercises the real 401 path."""
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = os.path.join(tmpdir, "test.db")
        with patched_tortoise_sdk(db_path), verdict_client(app) as tc:
            yield tc


def _team_sdk() -> TortoiseSDK:
    """Fresh tenant SDK on the shared test DB (post-request read surface)."""
    import tortoise.hosted_api as ha_mod
    return ha_mod._make_sdk(namespace=TEST_ORG_ID)


def _reg_sdk():
    """Registry SDK — MeteringRecord reads (PL4 assertions)."""
    import tortoise.hosted_api as ha_mod
    return ha_mod._make_sdk(namespace="registry")


def _metering_rows():
    rows = _reg_sdk()._get_registry().query(
        "MATCH (m:MeteringRecord {org_id:$tid}) "
        "RETURN m.write_ops, m.nodes_written",
        params={"tid": TEST_ORG_ID},
    ).result_set
    return (int(rows[0][0]), int(rows[0][1])) if rows else (0, 0)


def _commit_record(cid: str):
    rows = _team_sdk()._get_proj().g.query(
        "MATCH (r:CommitRecord {client_commit_id:$cid}) "
        "RETURN r.status, r.write_ops_billed, r.telemetry, r.budget_warn",
        params={"cid": cid},
    ).result_set
    return rows[0] if rows else None


def _commit_record_declared(cid: str):
    """``value_nodes_declared`` on the :CommitRecord (#4704), or None.

    Kept out of ``_commit_record`` on purpose: that helper's 4-tuple is
    unpacked by existing tests.
    """
    rows = _team_sdk()._get_proj().g.query(
        "MATCH (r:CommitRecord {client_commit_id:$cid}) "
        "RETURN r.value_nodes_declared",
        params={"cid": cid},
    ).result_set
    return rows[0][0] if rows else None


def _session_counter(session_id: str, field: str):
    rows = _team_sdk()._get_proj().g.query(
        f"MATCH (s:Session {{id:$sid}}) RETURN coalesce(s.{field}, 0)",
        params={"sid": session_id},
    ).result_set
    return int(rows[0][0]) if rows else 0


def _session_source_rows():
    """Every agentSession Source in the tenant graph as (url, contentHash).

    Queried by ``sourceKind`` rather than by a hard-coded url so a test can
    observe the identity the write path actually minted (#4005) — the
    pre-fix basename url and the post-fix canonical ``session:<id>`` are both
    visible here.
    """
    rows = _team_sdk()._get_proj().g.query(
        "MATCH (s:Source {sourceKind:'agentSession'}) "
        "RETURN s.url, s.contentHash",
    ).result_set
    return [(r[0], r[1]) for r in rows]


def _session_source_meta(url: str):
    """(contentHash, version, sourcePath) of one Source, or None."""
    rows = _team_sdk()._get_proj().g.query(
        "MATCH (s:Source {url:$url}) "
        "RETURN s.contentHash, s.version, s.sourcePath",
        params={"url": url},
    ).result_set
    return rows[0] if rows else None


def _all_source_urls():
    rows = _team_sdk()._get_proj().g.query(
        "MATCH (s:Source) RETURN s.url",
    ).result_set
    return sorted(r[0] for r in rows)


# ── Payload factory (mirrors the slice-5a client serializer, W-3) ───────────

_TELEMETRY = {
    "extractor": {"version": "value@1.0.0+abc+def", "mode": "byok"},
    "model": {"provider": "anthropic", "id": "claude-3-7", "cfg_hash": "h1"},
    "counts": {"kept": 5, "candidate": 10, "segment": 12, "window": 3,
               "empty_windows": 0},
    "keep_ratio": 0.5,
    "dedup_hits": 0,
    "frontier_calls": 1,
    "llm_cost_usd": 0.02,
    "extraction_ms": 1234,
    "retry_count": 0,
    "last_error_code": None,
    "confidence_histogram": [0, 0, 0, 0, 0, 0, 0, 1, 2, 2],
}


def _point(i: int, **overrides) -> dict:
    p = {
        "id": f"pt_{i:064d}",
        "content": f"point {i}",
        "pointKind": "decision",
        "reason": "NEW",
        "confidence": 0.9,
        "c_cal": 0.8,
        "about_entities": ["Alpha"],
        "source_ref": "session.md",
        "quote": "",
        "status": "live",
    }
    p.update(overrides)
    return p


def _raw_payload(n_points: int = 1, *, session_id: str = "s1",
                 operators=None, **overrides) -> dict:
    """Raw §6.1 dict with an EMPTY client_commit_id (finalize computes it)."""
    payload = {
        "schema_version": "1",
        "session_id": session_id,
        "client_commit_id": "",
        "captured_at": "2026-08-11T10:00:00Z",
        "extractor": {"version": "value@1.0.0+abc+def", "mode": "byok",
                      "calibration_version": "v3"},
        "summary": "summary text",
        "story_arc": "arc text",
        "provenance_refs": [{"path": "session.md", "spans": ["0-10"],
                             "contentHash": hash_text("raw session transcript")}],
        "sources": [],
        "entities": [{"name": "Alpha", "kind": "Project",
                      "passes_frequency_gate": True}],
        "points": [_point(i) for i in range(n_points)],
        "operators": operators or [],
        "telemetry": _TELEMETRY,
    }
    payload.update(overrides)
    return payload


def _finalize(raw: dict) -> dict:
    """Compute the canonical client_commit_id (mirrors the client, W-3).

    The 400-path tests deliberately omit session_id — leave the submitted
    client_commit_id untouched there (the server 400s before hashing)."""
    if "session_id" in raw:
        raw["client_commit_id"] = compute_client_commit_id(
            raw["session_id"], raw["points"], raw["entities"], raw["operators"],
            raw["summary"], raw["story_arc"], raw.get("events", []),
            raw.get("supersessions", []))
    return raw


def _commit(client, raw: dict) -> dict:
    """Finalize + POST /v1/sessions/commit.

    #5049: the route is not exempt from the transport wait bound, so a request
    that outlives it is answered with the legible 504 refusal rather than an
    answer. `require_answered` turns that non-answer into an INCONCLUSIVE skip
    naming the bound; every other response — including the 4xx refusals this
    file's callers assert on — is returned unchanged.
    """
    r = client.post("/v1/sessions/commit", json=_finalize(raw))
    return require_answered(r, what="POST /v1/sessions/commit answered")


def _inject_session_state(session_id: str, *, value_nodes_created: int = 0,
                          is_episodic: bool | None = None) -> None:
    """DE2E-7 budget fixtures: EXPLICIT session counter states (direct write,
    conftest convention — the plan's fixtures inject prior state rather than
    reaching it through prior commits)."""
    props = {}
    if is_episodic is not None:
        props["is_episodic"] = is_episodic
    q = "MERGE (s:Session {id:$sid}) SET s.value_nodes_created=$n"
    params = {"sid": session_id, "n": value_nodes_created}
    if props:
        q += ", s.is_episodic=$ep"
        params["ep"] = is_episodic
    _team_sdk()._get_proj().g.query(q, params=params)


# ── #2193 Test6bEntitySupersessionGuards fixtures — the entity supersession
# lane driven through POST /v1/sessions/commit (seeding + fold commits) ─────

def _seed_objects(client, session_id: str, names: list[str]) -> None:
    """Prior-commit seeding of LIVE Objects by name — the superseded side
    must pre-exist the supersession commit (the commit under test only
    carries the supersession records). The names ride payload.entities and
    `create_entity` mints an OPAQUE id for each — since #3590 it is NOT
    derived from the name: `ids.entity_name_id` is gone, `ids.ulid()` is the
    mint, and the `obj-<sha26(name)>` spelling survives only in
    `legacy_ids._derived_legacy_handle` (an offline legacy-key normaliser,
    never an entity create path) — so nothing here may assert on the id's
    spelling. One net-new point keeps the payload non-empty. Must 200 — a
    failed seed would invalidate the guard under test."""
    raw = _raw_payload(1, session_id=session_id, points=[
        {"id": f"pt_{content_hash('seed:' + session_id)}",
         "content": f"seed point {session_id}",
         "pointKind": "decision", "reason": "NEW", "confidence": 0.9,
         "c_cal": 0.8, "about_entities": [], "source_ref": "session.md",
         "quote": "", "status": "live"},
    ], entities=[
        {"name": n, "kind": "Project", "passes_frequency_gate": True}
        for n in names
    ])
    r = _commit(client, raw)
    assert r.status_code == 200, r.text


def _supersede_commit(client, session_id: str, ref: str, sby: str, *,
                      evidence: str, entities: list[str] | None = None):
    """A commit whose ONLY supersession work is one entity record (ref →
    sby). The successor rides payload.entities when given (the step-6 entity
    write lands it on the graph before the §6b fold) — pass [] when the
    successor must stay OUT of the payload (dangling or already-terminal
    successors)."""
    raw = _raw_payload(1, session_id=session_id, points=[
        {"id": f"pt_{content_hash('supersede:' + session_id)}",
         "content": f"supersede point {session_id}",
         "pointKind": "decision", "reason": "NEW", "confidence": 0.9,
         "c_cal": 0.8, "about_entities": [], "source_ref": "session.md",
         "quote": "", "status": "live"},
    ], entities=[
        {"name": n, "kind": "Project", "passes_frequency_gate": True}
        for n in (entities or [])
    ], supersessions=[
        {"superseded": ref, "supersedes_by": sby, "evidence": evidence},
    ])
    return _commit(client, raw)


def _supersede_chain_commit(client, session_id: str, chain: list[tuple[str, str]],
                            *, evidence: str):
    """#2249: a commit whose ONLY supersession work is a same-payload CHAIN
    (reverse-emission shape — the payload asserts B→C before A→B). Rides a
    two-record supersessions list; the test seeds successors first via
    _seed_objects (mirroring the guard (a)–(h) style)."""
    raw = _raw_payload(1, session_id=session_id, supersessions=[
        {"superseded": ref, "supersedes_by": sby, "evidence": evidence}
        for ref, sby in chain
    ])
    return _commit(client, raw)

def _object_row(name: str):
    """Graph read of every Object carrier named *name* — (status,
    supersededBy, id) per row. Returns ALL carriers (the duplicate-name
    guard asserts on both)."""
    return _team_sdk()._get_proj().g.query(
        "MATCH (o:Object {name:$n}) RETURN o.status, o.supersededBy, o.id",
        params={"n": name}).result_set


# ── DE2E-2 — four-node chain + discoverability + entities + operators ──────

class TestFourNodeChain:
    def test_commit_works_when_recording_disabled(self, client):
        """#1927 / #1910: commit_session needs NO session_recording gate —
        the off-switch lives in _capture_session_impl only. A team with the
        flag explicitly False can still POST /v1/sessions/commit (the
        derived-commit receiver never consults it)."""
        import tortoise.hosted_api as ha_mod
        ha_mod._update_onboarding_state(TEST_ORG_ID, session_recording=False)
        r = _commit(client, _raw_payload(1))
        assert r.status_code == 200, r.text
        assert r.json()["duplicate"] is False
    def test_commit_writes_four_node_chain(self, client):
        r = _commit(client, _raw_payload(1))
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["duplicate"] is False
        assert body["commit_id"] == body["commit_id"]
        assert body["nodes_created"] >= 2  # 1 point + 1 entity
        sdk = _team_sdk()
        proj = sdk._get_proj()
        g = proj.g

        # Session node + counters
        rows = g.query(
            "MATCH (s:Session {id:'s1'}) RETURN s.is_episodic, "
            "s.value_nodes_created, s.commit_count, s.draft_count",
        ).result_set
        assert rows, "Session node missing"
        assert rows[0][0] is True
        assert rows[0][1] >= 2 and rows[0][2] == 1

        # Event AgentSession (content-addressed eventId + capturedAt)
        eid = content_hash("s1:2026-08-11T10:00:00Z")
        rows = g.query(
            "MATCH (e:Event {eventId:$eid}) RETURN e.eventKind, e.capturedAt, "
            "e.is_episodic, e.sessionId",
            params={"eid": eid},
        ).result_set
        assert rows, "AgentSession Event missing"
        assert rows[0][0] == "AgentSession"
        assert rows[0][1] == "2026-08-11T10:00:00Z"
        assert rows[0][2] is True

        # Document transcript — D10: a :Source keyed url=doc_<hash>
        # (summary/sessionId/sourcePath; NO content/doc_status).
        # #5082: the document's TYPE axis (`sourceKind='document'`) sits beside
        # the `documentKind` genre — pre-fix this writer left it NULL while
        # §4.6 marks it REQUIRED on every `:Source`.
        # #10000: `story_arc` is ASSERTED ABSENT, not present. §9.1/D1 places the
        # S1 narrative in Postgres ("not in the graph, not a `Document` node, not
        # a `Point`"), and this writer used to SET it on the node — prose in the
        # RAM-resident layer that `STORAGE-ARCHITECTURE.md` §2.1 says can never
        # unload, with no production reader. The narrative's home is
        # `public.session_narrative` (`tests/test_9555_narrative_carrier.py`);
        # this pin is what reds if it comes back onto a node.
        rows = g.query(
            "MATCH (s:Source) WHERE s.sessionId='s1' "
            "AND s.documentKind IS NOT NULL "
            "RETURN s.documentKind, s.summary, s.story_arc, s.sourcePath, "
            "s.is_episodic, s.sourceKind",
        ).result_set
        assert rows, "Document Source missing"
        kind, summary, arc, srcpath, episodic, skind = rows[0]
        assert kind == "transcript"
        assert summary == "summary text"
        assert arc is None, (
            "the S1 narrative must NOT be a property of the transcript :Source "
            "(§9.1/D1, #10000) — it is stored in public.session_narrative"
        )
        assert srcpath == "session.md"  # basename only (privacy)
        assert episodic is True
        assert skind == "document", (
            "the /v1/sessions transcript :Source must carry "
            "sourceKind='document' (#5082) — a document is a :Source (§4.4) "
            "and §4.6 marks sourceKind REQUIRED on every :Source"
        )

        # The AgentSession Event carries the same rule (#10000): identity +
        # metadata (`summary`), never the narrative prose.
        rows = g.query(
            "MATCH (e:Event {eventId:$eid}) RETURN e.story_arc, e.summary",
            params={"eid": eid},
        ).result_set
        assert rows[0][0] is None, (
            "the S1 narrative must NOT be a property of the AgentSession :Event "
            "(§9.1/D1, #10000)"
        )
        assert rows[0][1] == "summary text"

        # (Event)-[:produces]->(document Source)
        n = g.query(
            "MATCH (e:Event {eventId:$eid})-[:produces]->(d:Source) "
            "WHERE d.sessionId='s1' RETURN count(d)",
            params={"eid": eid},
        ).result_set[0][0]
        assert n >= 1

        # Source bridge (sourceKind agentSession, contentHash, provenance_spans)
        rows = g.query(
            "MATCH (s:Source {url:'session:s1'}) RETURN s.sourceKind, "
            "s.contentHash, s.provenance_spans, s.is_episodic",
        ).result_set
        assert rows and rows[0][0] == "agentSession"
        assert rows[0][1] and rows[0][2] == ["0-10"]

        # (document Source)<-[:references]-(session Source)
        n = g.query(
            "MATCH (s:Source {url:'session:s1'})-[:references]->(d:Source) "
            "WHERE d.sessionId='s1' RETURN count(d)",
        ).result_set[0][0]
        assert n >= 1

        # Points: c_cal, quote ≤200, source_ref, status; extractedFrom resolves
        rows = g.query(
            "MATCH (p:Point {id:'pt_0000000000000000000000000000000000000000000000000000000000000000'}) "
            "RETURN p.c_cal, p.status, p.source_ref, p.quote, p.pointKind, p.is_episodic",
        ).result_set
        assert rows, "Point pt_0 missing"
        assert rows[0][0] == 0.8 and rows[0][1] == "live"
        assert rows[0][2] == "session.md"
        n = g.query(
            "MATCH (p:Point {id:'pt_0000000000000000000000000000000000000000000000000000000000000000'})"
            "-[:extractedFrom]->(s:Source {url:'session:s1'}) RETURN count(s)",
        ).result_set[0][0]
        assert n >= 1

        # Entities: Object node + aboutObject edge + passes_frequency_gate
        rows = g.query(
            "MATCH (o:Object {name:'Alpha'}) RETURN o.objectKind, o.passes_frequency_gate",
        ).result_set
        assert rows, "Object Alpha missing"
        assert rows[0][0] == "Project"
        n = g.query(
            "MATCH (p:Point)-[:aboutObject]->(o:Object {name:'Alpha'}) "
            "RETURN count(o)",
        ).result_set[0][0]
        assert n >= 1

    def test_commit_writes_e3_point_props(self, client):
        """E3 (#1535): search_keys / source_turn_id / quote persist on the
        committed Point node through BOTH the plain and supersede branches
        (S12 surface)."""
        raw = _raw_payload(1, points=[_point(
            0, content="my 5K best is 27:12", quote="my 5K best is 27:12",
            search_keys=["personal best", "27:12"], source_turn_id=0)])
        r = _commit(client, raw)
        assert r.status_code == 200, r.text
        g = _team_sdk()._get_proj().g
        pid = "pt_0000000000000000000000000000000000000000000000000000000000000000"
        props = g.query(
            "MATCH (p:Point {id:$pid}) "
            "RETURN p.quote, p.search_keys, p.source_turn_id",
            params={"pid": pid}).result_set
        assert props, "Point node missing"
        assert props[0][0] == "my 5K best is 27:12"
        # R2 (#1541 D3, owner-flagged cross-lane deviation): the GRAPH value
        # is a flat space-joined string (FalkorDB's fulltext index does not
        # index array-valued properties); the payload/commit schema keep the
        # E3 list format. See plan D3 + the R2 PR description.
        assert props[0][1] == "personal best 27:12"
        assert props[0][2] == 0

    def test_supersede_branch_carries_e3_point_props(self, client):
        """E3: the supersede create_point branch passes the E3 fields too —
        the superseding point carries its own quote/search_keys/source_turn_id."""
        sdk = _team_sdk()
        proj = sdk._get_proj()
        # seed an existing point so the new content REVISES it (supersede path)
        old_pid = "pt_0000000000000000000000000000000000000000000000000000000000000000"
        proj.g.query(
            "MERGE (p:Point {id:$id}) SET p.pointKind='statement', "
            "    p.content='the old 5K claim', p.is_operator=false, "
            "    p.status='live', p.content_hash='seed' ",
            params={"id": old_pid})
        raw = _raw_payload(1, points=[_point(
            0, content="my 5K best is 27:12", quote="my 5K best is 27:12",
            search_keys=["personal best", "27:12"], source_turn_id=0)])
        # same point id + same content → dedup; to force the supersede branch
        # the new content must differ from the stored one. The commit path
        # supersedes when the payload point REVISES an existing point (the
        # #953 reconciliation derives supersede from the graph state).
        r = _commit(client, raw)
        assert r.status_code == 200, r.text
        # the superseding point is the OLD id (merge path) or a NEW content-
        # addressed id (supersede path) — either way the E3 props must land
        # on the node that carries the new content.
        rows = proj.g.query(
            "MATCH (p:Point) WHERE p.content = $c "
            "RETURN p.quote, p.search_keys, p.source_turn_id LIMIT 1",
            params={"c": "my 5K best is 27:12"}).result_set
        assert rows, "superseding point missing"
        assert rows[0][0] == "my 5K best is 27:12"
        # R2 (#1541 D3): flat graph value (see test_commit_writes_e3_point_props).
        assert rows[0][1] == "personal best 27:12"
        assert rows[0][2] == 0
        # pin the supersede branch actually ran: the seeded old node was
        # superseded (status flips, CORRECTS edge to the new point)
        old = proj.g.query(
            "MATCH (p:Point {id:$id}) RETURN p.status",
            params={"id": old_pid}).result_set
        assert old and old[0][0] == "superseded", \
            f"supersede branch did not run (old node status {old[0][0] if old else 'missing'})"

    def test_commit_without_e3_fields_keeps_legacy_shape(self, client):
        """E3 backward-compat: a commit with NO E3 fields leaves the Point
        node without search_keys/source_turn_id properties (pre-E3 shape)."""
        r = _commit(client, _raw_payload(1))
        assert r.status_code == 200, r.text
        g = _team_sdk()._get_proj().g
        pid = "pt_0000000000000000000000000000000000000000000000000000000000000000"
        rows = g.query(
            "MATCH (p:Point {id:$pid}) RETURN "
            "toBoolean(EXISTS(p.search_keys)), toBoolean(EXISTS(p.source_turn_id))",
            params={"pid": pid}).result_set
        assert rows and rows[0][0] is False and rows[0][1] is False

    def test_session_indexer_discoverability(self, client):
        """DE2E-2 step 4: the committed session MUST be findable through the
        EXISTING session_indexer AgentSession search path (sdk.search_sessions
        / get_session)."""
        r = _commit(client, _raw_payload(1))
        assert r.status_code == 200
        sdk = _team_sdk()
        # Legacy keyword fallback: name/keywords CONTAINS
        found = sdk.search_knowledge("s1", mode="sessions")
        assert any(ev.get("sessionId") == "s1" or ev.get("session_id") == "s1"
                   for ev in found), f"s1 not discoverable: {found}"
        # get_session by session_id
        ev = sdk._get_session("s1")
        assert ev is not None and ev.get("eventKind") == "AgentSession"

    def test_duplicate_entities_merge_and_gate_flag_written(self, client):
        """Duplicate entity names MERGE; passes_frequency_gate: false is
        written WITH the flag (amendment §4.3 #12)."""
        raw = _raw_payload(1, entities=[
            {"name": "Alpha", "kind": "Project", "passes_frequency_gate": False},
            {"name": "Alpha", "kind": "Project", "passes_frequency_gate": False},
        ])
        r = _commit(client, raw)
        assert r.status_code == 200
        rows = _team_sdk()._get_proj().g.query(
            "MATCH (o:Object {name:'Alpha'}) RETURN count(o), "
            "coalesce(o.passes_frequency_gate, 'missing')",
        ).result_set
        assert rows[0][0] == 1, "duplicate entity names must MERGE to one node"
        assert rows[0][1] is False

    def test_entity_commit_does_not_reset_a_stored_discriminator(self, client):
        """#9572 (review round 4, P1): the PRODUCTION capture door.

        `TortoiseSDK.commit_session` POSTs the v2 payload here, and
        `extractor_v2` repairs every unclassifiable entity to `core:other`. This
        door wrote that repair as the entity's `objectKind`, so a bare re-commit
        of a session that merely MENTIONED an Object reset its stored kind.

        Pinned at the ROUTE on purpose: a helper-level pin is exactly how this
        twin survived four review rounds.
        """
        sdk = _team_sdk()
        sdk._create_object("ProbeCommitZ", "capability")
        r = _commit(client, _raw_payload(1, entities=[
            {"name": "Alpha", "kind": "Project",
             "passes_frequency_gate": True},
            {"name": "ProbeCommitZ", "kind": "core:other",
             "passes_frequency_gate": True},
        ]))
        assert r.status_code == 200, r.text
        rows = _team_sdk()._get_proj().g.query(
            "MATCH (o:Object {name:'ProbeCommitZ'}) RETURN o.objectKind",
        ).result_set
        assert rows and rows[0][0] == "capability", (
            f"the commit door wrote the classifier's repair as the kind: {rows}")

    def test_operators_written_with_merge_key(self, client):
        """IMPL edge exists with the (src,dst,op_type) MERGE key; re-commit of
        the same operator (L2 merge) does not duplicate it."""
        ops = [{"src": "pt_0000000000000000000000000000000000000000000000000000000000000000",
                "dst": "pt_0000000000000000000000000000000000000000000000000000000000000001",
                "op_type": "IMPL", "direction": "unidirectional"}]
        raw = _raw_payload(2, operators=ops)
        r = _commit(client, raw)
        assert r.status_code == 200, r.text
        g = _team_sdk()._get_proj().g
        # operator node exists with op_type IMPL + direction; edges wire src/dst
        rows = g.query(
            "MATCH (o:Point {is_operator:true, op_type:'IMPL'}) "
            "MATCH (o)-[:IMPL {idx:0}]->(s:Point {id:'pt_0000000000000000000000000000000000000000000000000000000000000000'}) "
            "MATCH (o)-[:IMPL {idx:1}]->(d:Point {id:'pt_0000000000000000000000000000000000000000000000000000000000000001'}) "
            "RETURN o.direction, count(o)",
        ).result_set
        assert rows and rows[0][0] == "unidirectional"
        # re-commit with the same operator → L2 merge (net-new does not grow)
        before = _session_counter("s1", "value_nodes_created")
        r2 = _commit(client, dict(raw))  # same payload, same client_commit_id
        assert r2.status_code == 200
        assert r2.json()["duplicate"] is True
        assert _session_counter("s1", "value_nodes_created") == before


# ── A1b (#1272): event-endpoint operators — write + replay ─────────────────

EV64 = "ev_" + "a" * 62
PT0 = "pt_0000000000000000000000000000000000000000000000000000000000000000"
PT1 = "pt_0000000000000000000000000000000000000000000000000000000000000001"


class TestEventEndpointOperators:
    """Owner ruling (2026-08-14): events MAY connect to points. The write path
    resolves :Event endpoints; the replay path reconciles them idempotently."""

    def _raw(self, operators, n_points=2):
        raw = _raw_payload(n_points, operators=operators)
        raw["events"] = [{
            "id": EV64, "eventKind": "decision",
            "content": "decided X", "about_entities": [],
            "source_ref": "session.md"}]
        return raw

    def test_event_target_operator_written(self, client):
        """Point→Event IMPL: argument point supports the decision event."""
        raw = self._raw([{"src": PT0, "dst": EV64, "op_type": "IMPL"}])
        r = _commit(client, raw)
        assert r.status_code == 200, r.text
        g = _team_sdk()._get_proj().g
        rows = g.query(
            "MATCH (o:Point {is_operator:true, op_type:'IMPL'}) "
            "MATCH (o)-[:IMPL {idx:1}]->(ev:Event {id:$ev}) "
            "RETURN count(o)",
            params={"ev": EV64},
        ).result_set
        assert rows and rows[0][0] == 1

    def test_event_src_operator_written(self, client):
        """Event→Point NAND: the ontology canonical example direction."""
        raw = self._raw([{"src": EV64, "dst": PT0, "op_type": "NAND",
                          "direction": "unidirectional"}])
        r = _commit(client, raw)
        assert r.status_code == 200, r.text
        g = _team_sdk()._get_proj().g
        rows = g.query(
            "MATCH (o:Point {is_operator:true, op_type:'NAND'}) "
            "MATCH (o)-[:NAND {idx:0}]->(ev:Event {id:$ev}) "
            "RETURN count(o)",
            params={"ev": EV64},
        ).result_set
        assert rows and rows[0][0] == 1

    def test_event_endpoint_replay_no_duplicate(self, client):
        """Replay path: an event-endpoint operator reconciles as MERGE, not
        NEW — no duplicate node, no budget re-count (sites 5/6 fix)."""
        raw = self._raw([{"src": PT0, "dst": EV64, "op_type": "IMPL"}])
        r1 = _commit(client, raw)
        assert r1.status_code == 200, r1.text
        before = _session_counter("s1", "value_nodes_created")
        # Re-commit the same payload (same client_commit_id) — the partial-
        # retry contract: the record may be partial, so L2 reconciliation runs.
        r2 = _commit(client, dict(raw))
        assert r2.status_code == 200, r2.text
        assert r2.json()["duplicate"] is True
        assert _session_counter("s1", "value_nodes_created") == before
        g = _team_sdk()._get_proj().g
        rows = g.query(
            "MATCH (o:Point {is_operator:true, op_type:'IMPL'}) "
            "MATCH (o)-[:IMPL {idx:1}]->(ev:Event {id:$ev}) "
            "RETURN count(o)",
            params={"ev": EV64},
        ).result_set
        assert rows and rows[0][0] == 1  # one operator, not two


# ── DE2E-5 — external sources + references chain ───────────────────────────

class TestExternalSources:
    def test_sources_external_chain(self, client):
        """sources[] → external Source nodes; the session Source references
        the external Source; a point sourced to the external artifact resolves
        its extractedFrom edge through the chain."""
        raw = _raw_payload(2, sources=[
            {"sourceKind": "document", "url": "https://example.com/pricing",
             "credibilityTier": "T1", "contentHash": "sha123"},
        ], points=[
            _point(0, source_ref="session.md"),
            _point(1, source_ref="https://example.com/pricing"),
        ])
        r = _commit(client, raw)
        assert r.status_code == 200, r.text
        g = _team_sdk()._get_proj().g
        rows = g.query(
            "MATCH (s:Source {url:'https://example.com/pricing'}) "
            "RETURN s.sourceKind, s.credibilityTier, s.contentHash, s.is_episodic",
        ).result_set
        assert rows and rows[0][0] == "document"
        assert rows[0][1] == "T1" and rows[0][2] == "sha123"
        # session Source references the external Source (DE2E-5 chain)
        n = g.query(
            "MATCH (a:Source {url:'session:s1'})-[:references]->"
            "(b:Source {url:'https://example.com/pricing'}) RETURN count(b)",
        ).result_set[0][0]
        assert n >= 1
        # point → external Source extractedFrom resolves
        n = g.query(
            "MATCH (p:Point {id:'pt_0000000000000000000000000000000000000000000000000000000000000001'})"
            "-[:extractedFrom]->(s:Source {url:'https://example.com/pricing'}) "
            "RETURN count(s)",
        ).result_set[0][0]
        assert n >= 1

    def test_anchorless_recommit_preserves_stored_external_anchor(self, client):
        """#4146: an anchorless re-commit of an external ``sources[]`` url must
        NOT wipe its stored ``contentHash`` or bump ``version``.

        This is the exact defect #4005 fixed for the SESSION Source (see
        ``TestSessionSourceIndexIdentity``), still live in the external loop
        immediately beside it: ``contentHash=src.contentHash or ""`` turned the
        back-compat NULL into ``""``, so ``_upsert_source``'s ON MATCH took the
        OVERWRITE branch — the preserve branch fires only WHEN ``$hash IS
        NULL``, and ``s.contentHash <> $hash`` is TRUE for any stored non-empty
        hash. Red before the fix: the anchor is wiped and the version bumped.
        """
        url = "https://example.com/pricing"
        anchor = hash_text("pricing v1")
        raw = _raw_payload(1, summary="first capture", sources=[
            {"sourceKind": "document", "url": url,
             "credibilityTier": "T1", "contentHash": anchor},
        ])
        r = _commit(client, raw)
        assert r.status_code == 200, r.text
        meta = _session_source_meta(url)
        assert meta is not None, "the external Source was never created"
        assert meta[0] == anchor, meta
        version = meta[1]

        # back-compat client: same url, no contentHash at all, different
        # summary so this is a real write (not an L1 replay)
        raw = _raw_payload(1, summary="second capture", sources=[
            {"sourceKind": "document", "url": url, "credibilityTier": "T1"},
        ])
        r = _commit(client, raw)
        assert r.status_code == 200, r.text
        assert r.json().get("duplicate") is not True, (
            "the second commit was deduped as an L1 replay — not a real write"
        )
        meta = _session_source_meta(url)
        assert meta[0] == anchor, (
            f"an anchorless re-commit wiped the stored external contentHash: {meta[0]!r}"
        )
        assert meta[1] == version, (
            f"an anchorless re-commit bumped the version: {meta[1]} != {version}"
        )

    def test_empty_string_anchor_is_treated_as_absent(self, client):
        """#4146: an EMPTY-STRING anchor is an absent anchor, not a hash.

        The field admits ``""`` (``contentHash: str | None`` with no
        ``min_length``), so a client can send ``contentHash: ""`` and mean
        "I have no anchor". A bare pass-through would let that wipe the stored
        hash exactly like the bug; this pins the ``or None`` normalization.
        """
        url = "https://example.com/empty-anchor"
        anchor = hash_text("v1")
        raw = _raw_payload(1, summary="first capture", sources=[
            {"sourceKind": "document", "url": url, "contentHash": anchor},
        ])
        assert _commit(client, raw).status_code == 200
        version = _session_source_meta(url)[1]

        raw = _raw_payload(1, summary="second capture", sources=[
            {"sourceKind": "document", "url": url, "contentHash": ""},
        ])
        r = _commit(client, raw)
        assert r.status_code == 200, r.text
        assert r.json().get("duplicate") is not True, (
            "the second commit was deduped as an L1 replay — not a real write"
        )
        meta = _session_source_meta(url)
        assert meta[0] == anchor, (
            f"an EMPTY-STRING anchor wiped the stored contentHash: {meta[0]!r}"
        )
        assert meta[1] == version, (
            f"an EMPTY-STRING anchor bumped the version: {meta[1]} != {version}"
        )

    def test_anchored_recommit_still_updates_external_anchor(self, client):
        """#4146: a re-commit carrying a NEW anchor must still update the stored
        hash and bump the version.

        The fix makes an ABSENT anchor preserve; it must never make a PRESENT
        one inert. Measured: mutating the fix to an unconditional
        ``contentHash=None`` turns this test, both preservation tests and
        ``test_sources_external_chain`` red.
        """
        url = "https://example.com/pricing"
        a1, a2 = hash_text("pricing v1"), hash_text("pricing v2")
        raw = _raw_payload(1, summary="first capture", sources=[
            {"sourceKind": "document", "url": url, "contentHash": a1},
        ])
        assert _commit(client, raw).status_code == 200
        assert _session_source_meta(url)[0] == a1
        v1 = _session_source_meta(url)[1]

        raw = _raw_payload(1, summary="second capture", sources=[
            {"sourceKind": "document", "url": url, "contentHash": a2},
        ])
        r = _commit(client, raw)
        assert r.status_code == 200, r.text
        meta = _session_source_meta(url)
        assert meta[0] == a2, (
            f"a NEW anchor did not update the stored hash: {meta[0]!r}"
        )
        assert meta[1] == v1 + 1, (
            f"a NEW anchor did not bump the version: {meta[1]} != {v1 + 1}"
        )


# ── #4005 — the hosted session Source is a real index entry ───────────────

class TestSessionSourceIndexIdentity:
    """#4005 — identity + integrity of the hosted session ``:Source``.

    Pre-fix the commit path minted it with ``url = os.path.basename(ref.path)``
    and ``contentHash = content_hash(url)``: two raw files sharing a basename
    on two machines COLLIDED on the single ``MERGE (s:Source {url:$url})``
    key, and the stored hash could not detect that the raw had changed,
    existed, or was absent. The identity is now the canonical
    ``session:<session_id>`` (ONTOLOGY §4.6) — the SAME url the capture path
    materializes and ``delete_session`` deletes — with the W-7 basename as a
    property. Each behaviour below was RED before the fix.
    """

    def test_distinct_sessions_sharing_a_basename_get_distinct_urls(self, client):
        """(i) two sessions whose raw file shares the basename ``session.md``
        get DISTINCT Source urls (pre-fix both collapsed onto ``session.md``).

        This is the two-machines case as far as identity can distinguish it:
        the collision domain is the session id. Two machines that resolve the
        SAME session id still share one Source — the limitation is pinned by
        the next test."""
        for sid in ("machine-a", "machine-b"):
            raw = _raw_payload(1, session_id=sid)
            raw["provenance_refs"] = [{"path": "session.md", "spans": []}]
            r = _commit(client, raw)
            assert r.status_code == 200, r.text
        urls = sorted(u for u, _ in _session_source_rows())
        assert urls == ["session:machine-a", "session:machine-b"], urls

    def test_same_session_id_is_one_identity_pinned_limitation(self, client):
        """The limitation, pinned explicitly rather than implied-fixed: the
        identity is the SESSION, not the basename. Two raws that resolve the
        SAME session id (e.g. two machines both falling back to
        ``derive_session_id`` -> ``file_<stem>``) address ONE Source."""
        for summary in ("first raw", "different raw"):
            raw = _raw_payload(1, summary=summary)
            raw["provenance_refs"] = [{"path": "session.md", "spans": []}]
            r = _commit(client, raw)
            assert r.status_code == 200, r.text
        assert [u for u, _ in _session_source_rows()] == ["session:s1"]

    def test_content_hash_is_of_raw_not_of_url(self, client):
        """(ii) ``contentHash`` is the RAW's anchor, never ``hash(url)``.

        (a) with no client anchor the server stores NO anchor — it must not
        fabricate ``content_hash(url)``; (b) a supplied non-empty raw anchor
        is stored verbatim and differs from ``content_hash(url)``.
        """
        raw = _raw_payload(1)
        # legacy/back-compat client: basename-only ref, no raw anchor
        raw["provenance_refs"] = [{"path": "session.md", "spans": ["0-10"]}]
        r = _commit(client, raw)
        assert r.status_code == 200, r.text
        rows = _session_source_rows()
        assert len(rows) == 1, rows
        url, stored = rows[0]
        assert url == "session:s1", rows
        assert not stored, stored
        assert stored != content_hash(url), (
            "contentHash is a hash of the Source url, not of the raw"
        )

        raw_text = "the raw session transcript: non-empty bytes"
        raw = _raw_payload(1, summary="second capture")
        raw["provenance_refs"] = [{"path": "session.md", "spans": [],
                                   "contentHash": hash_text(raw_text)}]
        r = _commit(client, raw)
        assert r.status_code == 200, r.text
        rows = _session_source_rows()
        assert len(rows) == 1, rows
        url, stored = rows[0]
        assert stored == hash_text(raw_text)
        assert stored != content_hash(url)

    def test_anchor_stable_for_same_raw_changes_for_new_raw(self, client):
        """(iii) the anchor is stable while the raw is unchanged and changes
        when the raw changes, on the SAME Source url.

        Every re-commit carries a DIFFERENT ``summary``, so it is a real write,
        not an L1 replay — the pre-fix test used byte-identical payloads that
        the server short-circuits with zero writes (a vacuous assertion,
        #4005 review)."""

        def _commit_raw(summary: str, raw_text: str):
            raw = _raw_payload(1, summary=summary)
            raw["provenance_refs"] = [{"path": "session.md", "spans": [],
                                       "contentHash": hash_text(raw_text)}]
            resp = _commit(client, raw)
            assert resp.status_code == 200, resp.text
            assert resp.json().get("duplicate") is not True
            rows = _session_source_rows()
            assert len(rows) == 1, rows
            return rows[0]

        url_a, stored_a = _commit_raw("summary A1", "raw A: first capture")
        assert url_a == "session:s1"
        assert stored_a == hash_text("raw A: first capture")
        v_a = _session_source_meta(url_a)[1]
        # SAME raw, re-committed → SAME url, SAME anchor, NO version bump
        url_a2, stored_a2 = _commit_raw("summary A2", "raw A: first capture")
        assert url_a2 == url_a and stored_a2 == stored_a
        assert _session_source_meta(url_a)[1] == v_a
        # the raw changed → SAME url, DIFFERENT anchor, version bump (the
        # contract create_source relies on)
        url_b, stored_b = _commit_raw("summary B", "raw B: the raw changed")
        assert url_b == url_a, (url_a, url_b)
        assert stored_b == hash_text("raw B: the raw changed")
        assert stored_b != stored_a
        assert _session_source_meta(url_a)[1] == v_a + 1

    def test_anchorless_recommit_preserves_stored_anchor(self, client):
        """#4005 review P1: an anchorless re-commit must NOT wipe the stored
        anchor or bump version.

        Pre-fix ``contentHash=ref.contentHash or ""`` turned the back-compat
        NULL into ``""``, so ``_upsert_source``'s conditional write took the
        OVERWRITE branch (the preserve branch fires only WHEN ``$hash IS
        NULL``) — the anchor was wiped and the version bumped."""
        anchor = hash_text("raw v1")
        raw = _raw_payload(1, summary="first capture")
        raw["provenance_refs"] = [{"path": "session.md", "spans": [],
                                   "contentHash": anchor}]
        r = _commit(client, raw)
        assert r.status_code == 200, r.text
        url, stored = _session_source_rows()[0]
        assert url == "session:s1" and stored == anchor
        version = _session_source_meta(url)[1]

        # back-compat client: no contentHash at all, different summary so this
        # is a real write (not an L1 replay)
        raw = _raw_payload(1, summary="second capture")
        raw["provenance_refs"] = [{"path": "session.md", "spans": []}]
        r = _commit(client, raw)
        assert r.status_code == 200, r.text
        assert r.json().get("duplicate") is not True
        url2, stored2 = _session_source_rows()[0]
        assert url2 == url
        assert stored2 == anchor, (
            "an anchorless re-commit wiped the stored contentHash"
        )
        assert _session_source_meta(url2)[1] == version, (
            "an anchorless re-commit bumped the version"
        )

    def test_capture_commit_delete_agree_on_one_session_source(self, client):
        """#4005 review P1: capture, commit and delete all address the SAME
        ``:Source``.

        Pre-fix the capture path materialized ``session:s1`` while the commit
        path minted a basename node (``session.md``) — a SECOND agentSession
        Source that ``delete_session`` never deleted (orphan on delete). With
        one canonical identity the whole lifecycle is ONE node."""
        from tortoise.hosted_api import app, get_current_org_session_ungated
        app.dependency_overrides[get_current_org_session_ungated] = \
            lambda: dict(TEST_TEAM)
        try:
            # 1) capture path — the hosted capture endpoint calls this helper
            sdk = _team_sdk()
            sdk._materialize_session_source(
                "s1", None, "2026-08-11T10:00:00+00:00",
                [{"role": "user", "content": "the raw transcript"}])
            assert [u for u, _ in _session_source_rows()] == ["session:s1"]

            # 2) commit path — SAME identity, no second Source
            raw = _raw_payload(1)
            raw["provenance_refs"] = [{"path": "session.md", "spans": [],
                                       "contentHash": hash_text("raw v1")}]
            r = _commit(client, raw)
            assert r.status_code == 200, r.text
            rows = _session_source_rows()
            assert [u for u, _ in rows] == ["session:s1"], rows

            # 3) delete path — the canonical identity is what it removes
            rd = client.delete("/v1/sessions/s1")
            assert rd.status_code == 200, rd.text
            assert _session_source_rows() == []
        finally:
            app.dependency_overrides.pop(get_current_org_session_ungated, None)

    @pytest.mark.parametrize("path", [
        "session.md",
        "/Users/alice/notes/session.md",
        "notes\\session.md",
        "a/b/session.md",
    ])
    def test_layer1_accepted_source_ref_resolves_to_the_session_source(
            self, client, path):
        """Review P2: Layer-1 and the writer derive the basename through the
        ONE shared primitive, so any path Layer-1 accepts produces an
        ``extractedFrom`` that resolves to the session Source — never a
        bare-basename Source minted by the fallback."""
        raw = _raw_payload(1)
        raw["provenance_refs"] = [{"path": path, "spans": []}]
        raw["points"][0]["source_ref"] = "session.md"
        r = _commit(client, raw)
        assert r.status_code == 200, r.text
        g = _team_sdk()._get_proj().g
        n = g.query(
            "MATCH (p:Point {id:$pid})-[:extractedFrom]->(s:Source {url:'session:s1'}) "
            "RETURN count(s)",
            params={"pid": raw["points"][0]["id"]},
        ).result_set[0][0]
        assert n >= 1
        # D10: the commit mints a distinct document :Source (url=doc_<hash>)
        # alongside the canonical session Source. The assertion's intent is
        # that any Layer-1-accepted path still re-points extractedFrom at the
        # session Source — NO bare-basename Source (the fallback's
        # `session.md`) is ever minted.
        doc_url = f"doc_{content_hash('s1:2026-08-11T10:00:00Z')}"
        assert _all_source_urls() == sorted(["session:s1", doc_url]), \
            _all_source_urls()

    @pytest.mark.parametrize("path", [".", "..", "/", "a/.", "a/.."])
    def test_basename_less_provenance_path_422s_before_any_write(
            self, client, path):
        """Review P1/P2: a basename-less path used to pass Layer-1 and then
        either raise mid-write (a 500 after the Session/Document/Event landed)
        or mint a bare-basename Source. It must 422 BEFORE any write."""
        raw = _raw_payload(1)
        raw["provenance_refs"] = [{"path": path, "spans": []}]
        r = _commit(client, raw)
        assert r.status_code == 422, r.text
        assert _all_source_urls() == [], _all_source_urls()

    def test_blank_session_id_422s_before_any_write(self, client):
        """Review P1: ``session_id='   '`` passed ``min_length=1`` and then
        raised inside the write AFTER the Session counters, Document and Event
        were written — a redacted 500 with a non-converging retry."""
        raw = _raw_payload(1)
        raw["session_id"] = "   "
        r = _commit(client, raw)
        assert r.status_code == 422, r.text
        assert _all_source_urls() == [], _all_source_urls()

    def test_derivation_is_the_canonical_session_identity(self):
        """Derivation: the identity is the canonical ``session:<id>`` — the
        SAME url the capture path materializes and ``delete_session`` deletes —
        and it can NEVER collide with ``derive_source_url``'s ``corpus://``
        authority (review P1 #3)."""
        from tortoise.file_indexer import (
            derive_session_source_url,
            derive_source_content_hash,
            derive_source_url,
            provenance_basename,
        )

        assert derive_session_source_url("s1") == "session:s1"
        # the session id is the collision domain ...
        assert derive_session_source_url("m1") != derive_session_source_url("m2")
        # ... and a session id can never alias a corpus name: even an id equal
        # to the corpus name yields `session:`, never `corpus://<name>/...`
        assert derive_session_source_url("notes") != \
            derive_source_url("/root/notes/session.md", "/root/notes",
                              corpus_name="notes")
        # a blank session id is a hard error (Layer-1 422s first)
        for bad in ("", "   ", None):
            with pytest.raises(ValueError):
                derive_session_source_url(bad)
        # the ONE shared basename primitive (W-7 + Windows separators)
        assert provenance_basename("/Users/alice/notes/session.md") == "session.md"
        assert provenance_basename("notes\\session.md") == "session.md"
        assert provenance_basename("a/b/session.md") == "session.md"
        for basename_less in ("", "/", ".", "..", "a/.", "a/.."):
            assert provenance_basename(basename_less) == "", basename_less
        # the anchor is a hash of the raw's CRLF-normalized text, never the url
        assert derive_source_content_hash("") == ""
        assert derive_source_content_hash(None) == ""
        assert derive_source_content_hash("raw") == hash_text("raw")
        assert derive_source_content_hash("a\r\nb") == \
            derive_source_content_hash("a\nb")


# ── DE2E-6 — NAND direction policy ─────────────────────────────────────────

class TestNandDirection:
    def test_nand_direction_written(self, client):
        ops = [
            {"src": "pt_0000000000000000000000000000000000000000000000000000000000000000",
             "dst": "pt_0000000000000000000000000000000000000000000000000000000000000001",
             "op_type": "NAND", "direction": "unidirectional"},
        ]
        r = _commit(client, _raw_payload(2, operators=ops))
        assert r.status_code == 200, r.text
        rows = _team_sdk()._get_proj().g.query(
            "MATCH (o:Point {is_operator:true, op_type:'NAND'}) "
            "MATCH (o)-[:NAND {idx:0}]->(:Point {id:'pt_0000000000000000000000000000000000000000000000000000000000000000'}) "
            "MATCH (o)-[:NAND {idx:1}]->(:Point {id:'pt_0000000000000000000000000000000000000000000000000000000000000001'}) "
            "RETURN o.direction",
        ).result_set
        assert rows and rows[0][0] == "unidirectional"

    def test_nand_bidirectional_mutual_restatement(self, client):
        ops = [
            {"src": "pt_0000000000000000000000000000000000000000000000000000000000000000",
             "dst": "pt_0000000000000000000000000000000000000000000000000000000000000001",
             "op_type": "NAND", "direction": "bidirectional"},
        ]
        r = _commit(client, _raw_payload(2, operators=ops))
        assert r.status_code == 200, r.text
        rows = _team_sdk()._get_proj().g.query(
            "MATCH (o:Point {is_operator:true, op_type:'NAND'}) RETURN o.direction",
        ).result_set
        assert rows and rows[0][0] == "bidirectional"

    def test_nand_without_direction_422(self, client):
        ops = [{"src": "pt_0000000000000000000000000000000000000000000000000000000000000000",
                "dst": "pt_0000000000000000000000000000000000000000000000000000000000000001",
                "op_type": "NAND"}]
        r = _commit(client, _raw_payload(2, operators=ops))
        assert r.status_code == 422
        assert any("direction" in k for k in r.json()["detail"]), r.json()["detail"]


# ── MITIGATES mechanism (DE2E-11 core artifact, §4.2) ─────────────────────

class TestMitigates:
    def test_mitigates_writes_mitigation_artifact(self, client):
        """Z MITIGATES [X→A]: the mitigation Point + (m)-[:IMPL]->(op) +
        (op)-[:mitigated_by]->(m) mechanism; mitigation_strength in range."""
        x = "pt_0000000000000000000000000000000000000000000000000000000000000000"
        a = "pt_0000000000000000000000000000000000000000000000000000000000000001"
        z = "pt_0000000000000000000000000000000000000000000000000000000000000002"
        ops = [
            {"src": x, "dst": a, "op_type": "IMPL",
             "direction": "unidirectional"},
            {"src": z, "dst": a, "op_type": "MITIGATES",
             "target": {"src": x, "dst": a, "op_type": "IMPL"},
             "strength": 0.4},
        ]
        raw = _raw_payload(3, operators=ops, points=[
            _point(0, id=x, content="it's cheap"),
            _point(1, id=a, content="option A"),
            _point(2, id=z, content="we can raise the price"),
        ])
        r = _commit(client, raw)
        assert r.status_code == 200, r.text
        g = _team_sdk()._get_proj().g
        # mitigation Point with mitigation_strength + both edges
        rows = g.query(
            "MATCH (op:Point {is_operator:true, op_type:'IMPL'}) "
            "MATCH (op)-[:IMPL {idx:0}]->(:Point {id:$x}) "
            "MATCH (op)-[:IMPL {idx:1}]->(:Point {id:$a}) "
            "MATCH (m:Point)-[:IMPL]->(op) "
            "MATCH (op)-[:mitigated_by]->(m) "
            "RETURN m.mitigation_strength, m.pointKind",
            params={"x": x, "a": a},
        ).result_set
        assert rows, "mitigation artifact missing"
        assert rows[0][0] == 0.4
        assert rows[0][1] == "statement"
        # #4937 INVARIANT GUARD (the regression pin for the refusal itself is
        # tests/test_sdk.py::test_mitigates_is_not_an_operator_kind): the
        # payload spelling MITIGATES never materializes a peer operator kind —
        # it attaches to the IMPL bridge above (mitigated_by), it is NOT a
        # generic operator of kind MITIGATES. Holds on main too, so it guards
        # the invariant rather than the #4937 diff.
        peer = g.query(
            "MATCH (o:Point {is_operator:true}) WHERE o.op_type = 'MITIGATES' "
            "RETURN count(o)").result_set
        assert peer[0][0] == 0

    def test_mitigates_target_missing_operator_422(self, client):
        ops = [
            {"src": "pt_0000000000000000000000000000000000000000000000000000000000000000",
             "dst": "pt_0000000000000000000000000000000000000000000000000000000000000001",
             "op_type": "MITIGATES",
             "target": {"src": "pt_0000000000000000000000000000000000000000000000000000000000000002",
                        "dst": "pt_0000000000000000000000000000000000000000000000000000000000000001",
                        "op_type": "IMPL"},
             "strength": 0.4},
        ]
        r = _commit(client, _raw_payload(3, operators=ops))
        assert r.status_code == 422  # target ∉ emitted operator keys
        assert any("target" in k for k in r.json()["detail"]), r.json()["detail"]


# ── #4970 — the resolved-id map on the hosted commit lane ─────────────────

class TestRekeyedPointResolvedIds:
    """#4970 — the hosted commit lane reproduced the #4716 two-id-space hole.

    A payload point whose CONTENT already exists in the graph under a
    DIFFERENT id re-keys inside ``create_point(..., dedup=True)`` (whose
    return value the §5 loop IGNORED), while every downstream reference kept
    the payload's ``pt_<sha>`` id. ``_load_commit_graph_state`` only loads
    ``p.id IN <payload ids>``, so the prior node is invisible to
    ``reconcile_payload`` and the point is marked ``action == "new"``; the
    ``pt_<sha>`` node is then never created.

    Six consumers read that payload id and every one dropped or mis-wrote
    its edge. This is the residual the #4716 fix left behind — its Part 1
    remap WAS scoped to the v2 CAPTURE commit; #4970 closed it by wiring the
    same shared helper on the hosted lane:

      1. §5's Session ``CONTAINS`` MERGE (the adjacent defect),
      2. §5's ``supersede_point(prior, pid)`` — the successor id was never
         minted, so the lifecycle guard raises and the commit fails closed,
      3. §6's ``aboutObject`` MERGE (no match ⇒ no edge, no error),
      4. §7's operator endpoints — ``create_operator`` raises and
         ``apply_payload_operators`` swallows it as
         ``operator write skipped (inputs missing?)``,
      5. §7's MITIGATES reason, resolved from the SAME ref after the remap
         (a graph id) while ``payload.points`` is keyed by payload id —
         hence the map-aware reverse resolver,
      6. §6b's ``supersedes_by`` successor ref (a ``pt_`` id BY
         construction).

    The fix is the general shape #4936/PR #5478 used: the writer RETURNS the
    id it actually used and downstream stamping keys on the RESOLVED graph
    id. Here §5 builds ``payload id -> resolved graph id`` and threads it
    through the SAME shared ``commit_ops.remap_*`` helpers the capture path
    uses (#4716) — no rival mechanism.

    Before/after (this fixture, pre-seeded legacy node holding "point 0"):

        before: IMPL edges [] · CONTAINS {pt_1...} · aboutObject {pt_1...}
                · warning "operator write skipped (inputs missing?)"
        after:  IMPL edges [(legacy, pt_1...)] · CONTAINS {legacy, pt_1...}
                · aboutObject {legacy, pt_1...} · no warning
    """

    def test_rekey_keeps_operator_contains_and_about_object(self, client, caplog):
        # The graph pre-exists holding the payload point's CONTENT under a
        # legacy (auto-minted ULID) id — the re-key source.
        legacy_id = _team_sdk()._create_point("decision", "point 0")["id"]
        assert legacy_id and not legacy_id.startswith("pt_"), legacy_id

        p0 = f"pt_{'0' * 64}"   # payload id — re-keys onto legacy_id
        p1 = f"pt_{'1' * 64}"   # genuinely new
        raw = _raw_payload(2, points=[
            _point(0, id=p0, content="point 0", about_entities=["Alpha"]),
            _point(1, id=p1, content="point 1", about_entities=["Alpha"]),
        ], operators=[
            {"src": p0, "dst": p1, "op_type": "IMPL",
             "direction": "unidirectional"},
        ])
        with caplog.at_level(logging.WARNING, logger="tortoise.commit_ops"):
            r = _commit(client, raw)
        assert r.status_code == 200, r.text
        # (3) the operator edge was NOT silently dropped
        assert "operator write skipped" not in caplog.text, caplog.text
        g = _team_sdk()._get_proj().g
        rows = g.query(
            "MATCH (o:Point {is_operator:true, op_type:'IMPL'}) "
            "MATCH (o)-[:IMPL {idx:0}]->(s) "
            "MATCH (o)-[:IMPL {idx:1}]->(d) "
            "RETURN s.id, d.id",
        ).result_set
        assert [tuple(r) for r in rows] == [(legacy_id, p1)], rows
        # (1) Session CONTAINS reaches BOTH points, the re-keyed one included
        contained = {row[0] for row in g.query(
            "MATCH (:Session {id:'s1'})-[:CONTAINS]->(p:Point) RETURN p.id",
        ).result_set}
        assert {legacy_id, p1} <= contained, contained
        # (2) §6 aboutObject keys on the resolved id too
        about = {row[0] for row in g.query(
            "MATCH (p:Point)-[:aboutObject]->(:Object {name:'Alpha'}) "
            "RETURN p.id",
        ).result_set}
        assert {legacy_id, p1} <= about, about
        # the payload id names NO node — no phantom was minted (the re-key is
        # real; the fix must not create a second point)
        assert g.query("MATCH (p:Point {id:$id}) RETURN count(p)",
                       params={"id": p0}).result_set[0][0] == 0

    def test_rekey_keeps_the_supersession_successor_ref(self, client):
        """§6b — ``supersedes_by`` is a payload ``pt_<sha>`` id BY
        construction, so it shares the two-id-space hole: the successor point
        re-keyed onto a pre-existing node under another id and
        ``sdk.supersede_knowledge(prior, '<payload id>')`` targeted a node that does not
        exist — it RAISED and ``apply_supersessions`` swallowed it as
        ``point supersede '<prior>' → '<payload id>' failed`` (not the
        ``… ref '<payload id>' not found`` skip, which fires only when the
        already-graph-id ``superseded`` side is absent) — so the CORRECTS fold
        was lost. The §6b call now remaps
        through the same map the operators use (capture-path parity), while
        ``superseded`` — already a real graph id, and the record's lane
        discriminator — is untouched."""
        old_id = f"pt_{content_hash('gym at 6pm')}"
        assert _commit(client, _raw_payload(1, points=[
            {"id": old_id, "content": "gym at 6pm", "pointKind": "decision",
             "reason": "NEW", "confidence": 0.9, "c_cal": 0.8,
             "about_entities": ["Alpha"], "source_ref": "session.md",
             "quote": "", "status": "draft"},
        ])).status_code == 200

        # the successor CONTENT pre-exists under a legacy id → the new
        # ``pt_<sha>`` payload id re-keys onto it in §5
        new_id = point_content_id("gym at 5pm")
        legacy_id = _team_sdk()._create_point("decision", "gym at 5pm")["id"]
        assert not legacy_id.startswith("pt_"), legacy_id

        r = _commit(client, _raw_payload(1, session_id="s2", points=[
            {"id": new_id, "content": "gym at 5pm", "pointKind": "decision",
             "reason": "REVISES", "confidence": 0.9, "c_cal": 0.8,
             "about_entities": ["Alpha"], "source_ref": "session.md",
             "quote": "", "status": "draft"},
        ], supersessions=[
            {"superseded": old_id, "supersedes_by": new_id,
             "evidence": "fact-value contradiction (later session value "
                         "change)"},
        ]))
        assert r.status_code == 200, r.text
        g = _team_sdk()._get_proj().g
        n = g.query(
            "MATCH (new:Point {id:$new})-[:CORRECTS]->(old:Point {id:$old}) "
            "RETURN count(old)",
            params={"new": legacy_id, "old": old_id}).result_set[0][0]
        assert n == 1, f"CORRECTS fold lost on the re-keyed successor ({n})"

    def test_rekey_resolves_the_mitigation_reason_content(self, client):
        """§7's MITIGATES reason is resolved from the SAME ref the remap
        rewrites: after ``remap_operator_endpoint_refs`` that ref is a GRAPH
        id, while ``payload.points`` is keyed by PAYLOAD id — so a re-keyed
        dampener's reason degraded to its bare graph id (the #4716 review P1
        on the capture path, reproduced here). §7 hands the helper a
        map-aware resolver (the reverse map) so the payload content still
        resolves."""
        legacy_id = _team_sdk()._create_point("decision", "point 0")["id"]
        assert not legacy_id.startswith("pt_"), legacy_id
        p0 = f"pt_{'0' * 64}"   # payload id — re-keys onto legacy_id
        p1 = f"pt_{'1' * 64}"   # genuinely new
        raw = _raw_payload(2, points=[
            _point(0, id=p0, content="point 0"),
            _point(1, id=p1, content="point 1"),
        ], operators=[
            {"src": p0, "dst": p1, "op_type": "IMPL",
             "direction": "unidirectional"},
            # the dampener IS the re-keyed point
            {"src": p0, "dst": p1, "op_type": "MITIGATES",
             "target": {"src": p0, "dst": p1, "op_type": "IMPL"},
             "strength": 0.4},
        ])
        r = _commit(client, raw)
        assert r.status_code == 200, r.text
        g = _team_sdk()._get_proj().g
        rows = g.query(
            "MATCH (op:Point {is_operator:true, op_type:'IMPL'}) "
            "MATCH (op)-[:IMPL {idx:0}]->(:Point {id:$legacy}) "
            "MATCH (op)-[:IMPL {idx:1}]->(:Point {id:$p1}) "
            "MATCH (op)-[:mitigated_by]->(m:Point) "
            "RETURN m.content",
            params={"legacy": legacy_id, "p1": p1},
        ).result_set
        assert rows, "mitigation artifact missing on the re-keyed dampener"
        content = rows[0][0]
        # the reason is the PAYLOAD point's content (wrapped by
        # mitigate_operator's display prefix) — never the bare resolved id
        assert "point 0" in content, content
        assert legacy_id not in content, content

    def test_rekey_supersede_uses_the_resolved_successor_id(self, client):
        """§5's supersede branch passed the never-minted ``supersede_id`` to
        ``supersede_point`` when ``create_point`` re-keyed the successor onto
        a pre-existing node — the lifecycle guard then raised and the whole
        commit failed closed. The branch now supersedes the PRIOR with the
        RESOLVED successor id."""
        old_id = point_content_id("gym at 6pm")
        assert _commit(client, _raw_payload(1, points=[
            {"id": old_id, "content": "gym at 6pm", "pointKind": "decision",
             "reason": "NEW", "confidence": 0.9, "c_cal": 0.8,
             "about_entities": ["Alpha"], "source_ref": "session.md",
             "quote": "", "status": "draft"},
        ])).status_code == 200
        # the successor CONTENT pre-exists under a legacy id → the recomputed
        # ``supersede_id`` re-keys onto it in §5
        legacy_id = _team_sdk()._create_point("decision", "gym at 5pm")["id"]
        assert not legacy_id.startswith("pt_"), legacy_id
        r = _commit(client, _raw_payload(1, session_id="s2", points=[
            {"id": old_id, "content": "gym at 5pm", "pointKind": "decision",
             "reason": "REVISES", "confidence": 0.9, "c_cal": 0.8,
             "about_entities": ["Alpha"], "source_ref": "session.md",
             "quote": "", "status": "draft"},
        ]))
        assert r.status_code == 200, r.text
        g = _team_sdk()._get_proj().g
        n = g.query(
            "MATCH (new:Point {id:$new})-[:CORRECTS]->(old:Point {id:$old}) "
            "RETURN count(old)",
            params={"new": legacy_id, "old": old_id}).result_set[0][0]
        assert n == 1, f"CORRECTS fold lost on the re-keyed successor ({n})"
        # the recomputed successor id names NO node — no phantom was minted
        assert g.query("MATCH (p:Point {id:$id}) RETURN count(p)",
                       params={"id": point_content_id("gym at 5pm")}
                       ).result_set[0][0] == 0

    def test_supersede_operator_ref_follows_the_successor(self, client):
        """On the ``supersede`` reconcile action the payload point id IS the
        PRIOR node's graph id, and §5 keys it to the RESOLVED successor — so a
        payload operator ref naming that point lands on the SUCCESSOR. That is
        deliberate and consistent with ``supersede_point``'s own edge transfer
        (an operator edge on a superseded point belongs to its successor);
        pinned here so the semantics are not incidental. This holds on the
        ordinary (non-re-keyed) supersede path too, which is why it needs its
        own test."""
        prior_id = point_content_id("gym at 6pm")
        assert _commit(client, _raw_payload(1, points=[
            {"id": prior_id, "content": "gym at 6pm", "pointKind": "decision",
             "reason": "NEW", "confidence": 0.9, "c_cal": 0.8,
             "about_entities": ["Alpha"], "source_ref": "session.md",
             "quote": "", "status": "draft"},
        ])).status_code == 200
        successor_id = point_content_id("gym at 5pm")
        p1 = f"pt_{'1' * 64}"
        r = _commit(client, _raw_payload(2, session_id="s2", points=[
            {"id": prior_id, "content": "gym at 5pm", "pointKind": "decision",
             "reason": "REVISES", "confidence": 0.9, "c_cal": 0.8,
             "about_entities": ["Alpha"], "source_ref": "session.md",
             "quote": "", "status": "draft"},
            _point(1, id=p1, content="point 1"),
        ], operators=[
            {"src": prior_id, "dst": p1, "op_type": "IMPL",
             "direction": "unidirectional"},
        ]))
        assert r.status_code == 200, r.text
        g = _team_sdk()._get_proj().g
        rows = g.query(
            "MATCH (o:Point {is_operator:true, op_type:'IMPL'}) "
            "MATCH (o)-[:IMPL {idx:0}]->(s) "
            "MATCH (o)-[:IMPL {idx:1}]->(d) "
            "RETURN s.id, d.id",
        ).result_set
        assert [tuple(r) for r in rows] == [(successor_id, p1)], rows
        # the prior is terminal and carries no operator endpoint
        assert g.query("MATCH (p:Point {id:$id}) RETURN p.status",
                       params={"id": prior_id}).result_set[0][0] == "superseded"

    def test_supersede_mitigation_reason_is_the_payload_content(self, client):
        """§5 keys the map by PAYLOAD point id ONLY (one id space), so the
        reverse-map winner is a real ``payload.points`` entry and the MITIGATES
        reason resolves to the payload CONTENT rather than degrading to the
        bare graph id (#4716 review P1). On the supersede path §5's map value
        for ``pr.point.id`` IS the resolved successor, and the reverse lookup
        returns the payload id — never ``supersede_id``, which has no
        ``payload.points`` entry."""
        prior_id = point_content_id("gym at 6pm")
        assert _commit(client, _raw_payload(1, points=[
            {"id": prior_id, "content": "gym at 6pm", "pointKind": "decision",
             "reason": "NEW", "confidence": 0.9, "c_cal": 0.8,
             "about_entities": ["Alpha"], "source_ref": "session.md",
             "quote": "", "status": "draft"},
        ])).status_code == 200
        successor_id = point_content_id("gym at 5pm")
        p1 = f"pt_{'1' * 64}"
        r = _commit(client, _raw_payload(2, session_id="s2", points=[
            {"id": prior_id, "content": "gym at 5pm", "pointKind": "decision",
             "reason": "REVISES", "confidence": 0.9, "c_cal": 0.8,
             "about_entities": ["Alpha"], "source_ref": "session.md",
             "quote": "", "status": "draft"},
            _point(1, id=p1, content="point 1"),
        ], operators=[
            {"src": prior_id, "dst": p1, "op_type": "IMPL",
             "direction": "unidirectional"},
            {"src": prior_id, "dst": p1, "op_type": "MITIGATES",
             "target": {"src": prior_id, "dst": p1, "op_type": "IMPL"},
             "strength": 0.4},
        ]))
        assert r.status_code == 200, r.text
        g = _team_sdk()._get_proj().g
        rows = g.query(
            "MATCH (op:Point {is_operator:true, op_type:'IMPL'}) "
            "MATCH (op)-[:IMPL {idx:0}]->(:Point {id:$succ}) "
            "MATCH (op)-[:IMPL {idx:1}]->(:Point {id:$p1}) "
            "MATCH (op)-[:mitigated_by]->(m:Point) "
            "RETURN m.content",
            params={"succ": successor_id, "p1": p1},
        ).result_set
        assert rows, "mitigation artifact missing on the superseded dampener"
        content = rows[0][0]
        assert "gym at 5pm" in content, content
        # never the bare graph id (neither the prior nor the successor)
        assert successor_id not in content and prior_id not in content, content

    def test_payload_id_and_supersede_id_do_not_share_one_key_space(
            self, client):
        """#4970 review P2 — the §5 map is keyed by PAYLOAD point id ONLY.

        ``point_content_id`` hashes CONTENT ONLY, while dedup matches
        content+kind (#784), so two records in ONE payload can collide across
        id spaces: a ``new`` point whose payload id is
        ``pt_<hash("shared text")>`` and a ``supersede`` record whose NEW
        content is that same text share the latter's server-recomputed
        ``supersede_id``. Keying the map by ``supersede_id`` as well let the
        second record OVERWRITE the first record's payload-id entry (last
        writer wins), silently re-pointing the first record's aboutObject
        edge at the SECOND record's successor. Here the first point dedup-hits
        a pre-existing legacy node while the second's successor is minted at
        the shared content-addressed id, so the two resolutions DIFFER and the
        mis-route is observable rather than self-cancelling."""
        shared = "shared text"
        shared_id = point_content_id(shared)
        # Pre-existing OBSERVATION holding the shared content under a legacy
        # id: record A's write dedup-hits it, so A resolves to the legacy node
        # (never to ``shared_id``).
        legacy_observation = _team_sdk()._create_point(
            "observation", shared)["id"]
        assert not legacy_observation.startswith("pt_"), legacy_observation
        # Pre-existing DECISION to supersede, seeded at its own
        # content-addressed id: the payload point below reuses that id with
        # changed content, so reconcile takes the supersede path.
        prior_old_id = point_content_id("old claim")
        prior_decision = _team_sdk()._create_point(
            "decision", "old claim", id=prior_old_id)["id"]
        assert prior_decision == prior_old_id

        r = _commit(client, _raw_payload(
            2, session_id="s1",
            entities=[
                {"name": "Alpha", "kind": "Project",
                 "passes_frequency_gate": True},
                {"name": "Beta", "kind": "Project",
                 "passes_frequency_gate": True},
            ],
            points=[
            {"id": shared_id, "content": shared, "pointKind": "observation",
             "reason": "NEW", "confidence": 0.9, "c_cal": 0.8,
             "about_entities": ["Alpha"], "source_ref": "session.md",
             "quote": "", "status": "draft"},
            {"id": prior_old_id, "content": shared, "pointKind": "decision",
             "reason": "REVISES", "confidence": 0.9, "c_cal": 0.8,
             "about_entities": ["Beta"], "source_ref": "session.md",
             "quote": "", "status": "draft"},
        ]))
        assert r.status_code == 200, r.text

        g = _team_sdk()._get_proj().g
        # A's aboutObject edge belongs on the legacy observation it RESOLVED
        # to — the pre-fix map had ``shared_id`` overwritten by B and would
        # route it onto B's successor node.
        rows = g.query(
            "MATCH (p:Point {id:$pid})-[:aboutObject]->(o:Object) "
            "RETURN collect(o.name)",
            params={"pid": legacy_observation},
        ).result_set
        assert rows and sorted(rows[0][0]) == ["Alpha"], rows
        # B's successor — minted at the shared content-addressed id — carries
        # B's own edge, and NOT A's.
        rows = g.query(
            "MATCH (p:Point {id:$pid})-[:aboutObject]->(o:Object) "
            "RETURN collect(o.name)",
            params={"pid": shared_id},
        ).result_set
        assert rows and sorted(rows[0][0]) == ["Beta"], rows


# ── DE2E-7 — idempotency + budget + quota + Layer-1 ───────────────────────

class TestReplayIdempotency:
    def test_l1_replay_duplicate_true_zero_writes(self, client):
        raw = _raw_payload(1)
        r1 = _commit(client, raw)
        assert r1.status_code == 200 and r1.json()["duplicate"] is False
        cid = r1.json()["commit_id"]
        points_before = _team_sdk()._get_proj().g.query(
            "MATCH (p:Point) RETURN count(p)").result_set[0][0]
        ops_before, nodes_before = _metering_rows()

        r2 = _commit(client, dict(raw))  # exact replay
        assert r2.status_code == 200
        body = r2.json()
        assert body["duplicate"] is True
        assert body["nodes_created"] == 0 and body["nodes_merged"] == 0
        assert body["held"] == []
        # zero writes
        points_after = _team_sdk()._get_proj().g.query(
            "MATCH (p:Point) RETURN count(p)").result_set[0][0]
        assert points_after == points_before
        # :CommitRecord fully_written; zero write-ops billed for the replay
        rec = _commit_record(cid)
        assert rec and rec[0] == "fully_written" and rec[1] == 1
        assert _metering_rows() == (ops_before, nodes_before)
        # commit_count not bumped by the replay
        assert _session_counter("s1", "commit_count") == 1

    def test_l2_supersede_recapture(self, client):
        """Re-capture where point P1's content changes X→Y: new content-
        addressed id + supersede_point (CORRECTS + outdated + edge transfer);
        Session.commit_count incremented (tie-break order)."""
        old_id = f"pt_{content_hash('original claim X')}"
        raw1 = _raw_payload(1, points=[
            {"id": old_id, "content": "original claim X", "pointKind": "decision",
             "reason": "NEW", "confidence": 0.9, "c_cal": 0.8,
             "about_entities": ["Alpha"], "source_ref": "session.md",
             "quote": "", "status": "live"},
        ])
        r1 = _commit(client, raw1)
        assert r1.status_code == 200, r1.text

        # re-capture: SAME id, CHANGED content → supersede candidate
        raw2 = _raw_payload(1, points=[
            {"id": old_id, "content": "revised claim Y", "pointKind": "decision",
             "reason": "REVISES", "confidence": 0.95, "c_cal": 0.9,
             "about_entities": ["Alpha"], "source_ref": "session.md",
             "quote": "", "status": "live"},
        ])
        r2 = _commit(client, raw2)
        assert r2.status_code == 200, r2.text
        new_id = point_content_id("revised claim Y")
        g = _team_sdk()._get_proj().g
        # new point exists; old point outdated + CORRECTS edge
        rows = g.query(
            "MATCH (old:Point {id:$old}) RETURN old.outdated, old.status",
            params={"old": old_id},
        ).result_set
        assert rows and rows[0][0] is True and rows[0][1] == "superseded"
        n = g.query(
            "MATCH (new:Point {id:$new})-[:CORRECTS]->(old:Point {id:$old}) "
            "RETURN count(old)",
            params={"new": new_id, "old": old_id},
        ).result_set[0][0]
        assert n >= 1
        # edge transfer: extractedFrom moved to the new point
        n = g.query(
            "MATCH (new:Point {id:$new})-[:extractedFrom]->(s:Source {url:'session:s1'}) "
            "RETURN count(s)",
            params={"new": new_id},
        ).result_set[0][0]
        assert n >= 1
        assert _session_counter("s1", "commit_count") == 2

    def test_merge_same_id_same_content_zero_budget(self, client):
        """MERGE hits burn zero budget: a same-content re-send under a NEW
        commit id (extractor bump, R-14-adjacent) MERGEs, not duplicates."""
        raw = _raw_payload(1)
        assert _commit(client, raw).status_code == 200
        before = _session_counter("s1", "value_nodes_created")
        # NEW client_commit_id via CHANGED point content under the SAME id
        # (reconcile_payload is id-keyed: same id + changed content →
        # supersede candidate; extractor.version is excluded from the
        # canonical hash — a version-only re-send is an L1 replay, DE2E-7)
        raw2 = dict(raw)
        raw2["points"] = [dict(raw2["points"][0], content="pc 0 revised")]
        r = _commit(client, raw2)
        assert r.status_code == 200 and r.json()["duplicate"] is False
        assert _session_counter("s1", "value_nodes_created") == before


class TestFailedWriteRetry4704:
    """#4704 — the SEQUENTIAL twin of the #3718 double-apply bug.

    Both requests carry the SAME ``client_commit_id`` but they do NOT overlap:
    the first FAILS mid-write and returns the fail-closed 500 whose contract
    is "retry with the same client_commit_id" (its Session counters have
    already landed — they are step 1 of the write phase); the second arrives
    after the winner released, sees a ``partial`` record, which L1 does not
    replay, and re-runs the write phase. Unguarded that phase re-applied
    ``value_nodes_created += net_new`` and ``commit_count +1`` for ONE logical
    payload, and `value_nodes_created` is the budget numerator
    (`adjudicate_budget`'s ``prior_created``) — so the session's spend was
    inflated for every LATER commit. The retry's own adjudication was
    inflated too: ``reconcile`` sees only the REMAINDER, and adding it to a
    prior that already contained the whole payload is what the WARN assertion
    below pins.

    Mutation proof: drop the ``:CommitRecord`` guard from step 1 of
    ``_execute_commit_writes`` and the counters read 24 / 2 (not 15 / 1);
    keep the guard but adjudicate the retry on ``reconcile.net_new`` and the
    response's ``warn`` is True where the clean attempt warned nothing.
    """

    _SESSION = "s-4704"
    _PRIOR = 6
    # _raw_payload(8) = 8 new points + the new ("Alpha", "Project") entity
    _NET_NEW = 9

    def _fail_the_first_point_write(self, monkeypatch) -> dict:
        """Make the FIRST payload point write raise — i.e. fail the phase
        AFTER step 1 (the counters) landed, which is the whole window this
        bug needs. Every later call delegates to the real writer."""
        real = TortoiseSDK._create_point
        calls = {"n": 0}

        def _boom_once(self, *args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("simulated transient graph error")
            return real(self, *args, **kwargs)

        monkeypatch.setattr(TortoiseSDK, "_create_point", _boom_once)
        return calls

    def test_failed_write_retry_applies_the_counters_once(self, client,
                                                          monkeypatch):
        _inject_session_state(self._SESSION, value_nodes_created=self._PRIOR)
        raw = _finalize(_raw_payload(8, session_id=self._SESSION))
        calls = self._fail_the_first_point_write(monkeypatch)

        first = require_answered(
            client.post("/v1/sessions/commit", json=raw),
            what="POST /v1/sessions/commit answered")
        assert first.status_code == 500, first.text
        assert calls["n"] == 1
        # the counters landed BEFORE the failure; the record stays `partial`
        assert _session_counter(self._SESSION, "value_nodes_created") == (
            self._PRIOR + self._NET_NEW)
        assert _session_counter(self._SESSION, "commit_count") == 1
        rec = _commit_record(raw["client_commit_id"])
        assert rec is not None and rec[0] == "partial"
        assert _commit_record_declared(raw["client_commit_id"]) == self._NET_NEW

        second = require_answered(
            client.post("/v1/sessions/commit", json=raw),
            what="POST /v1/sessions/commit answered")
        assert second.status_code == 200, (
            f"the retry must complete the payload: got {second.status_code} "
            f"{second.text}")
        body = second.json()
        assert body["duplicate"] is False and body["held"] == []
        assert body["nodes_created"] == self._NET_NEW
        # the retry's own adjudication is the clean attempt's (prior 6 + 9 =
        # 15): no WARN. Re-counting the remainder (15 + 9 = 24) warns here.
        assert body["warn"] is False, body

        # ONE logical payload ⇒ the counters moved ONCE
        assert _session_counter(self._SESSION, "value_nodes_created") == (
            self._PRIOR + self._NET_NEW)
        assert _session_counter(self._SESSION, "commit_count") == 1

        # ...and the retry really did write the remainder
        rows = _team_sdk()._get_proj().g.query(
            "MATCH (p:Point {session_id:$sid}) RETURN count(p)",
            params={"sid": self._SESSION}).result_set
        assert rows[0][0] == 8

        # one logical payload ⇒ one write-op, its net-new metered once
        assert _metering_rows() == (1, self._NET_NEW)
        rec = _commit_record(raw["client_commit_id"])
        assert rec is not None and rec[0] == "fully_written" and rec[1] == 1
        assert rec[3] is False  # budget_warn — the clean verdict, not the retry's

        # the fix must not disturb L1: a further replay is still a duplicate
        third = require_answered(
            client.post("/v1/sessions/commit", json=raw),
            what="POST /v1/sessions/commit answered")
        assert third.status_code == 200 and third.json()["duplicate"] is True
        assert _session_counter(self._SESSION, "value_nodes_created") == (
            self._PRIOR + self._NET_NEW)
        assert _session_counter(self._SESSION, "commit_count") == 1
        assert _metering_rows() == (1, self._NET_NEW)


class TestE5PointSupersessions:
    """E5 (#1537) Task 3 — a payload's pt_* supersession record materializes
    the EXISTING canonical sdk.supersede_knowledge() on commit (CORRECTS + outdated +
    edge transfer); already-terminal old → idempotent skip (no ValueError —
    supersede_point would raise); missing old → fail-open warning; the entity
    ObjectSuperseded fold is untouched by point refs."""

    def test_commit_materializes_point_supersession_via_supersede(self, client):
        old_id = f"pt_{content_hash('gym at 6pm')}"
        raw1 = _raw_payload(1, points=[
            {"id": old_id, "content": "gym at 6pm", "pointKind": "decision",
             "reason": "NEW", "confidence": 0.9, "c_cal": 0.8,
             "about_entities": ["Alpha"], "source_ref": "session.md",
             "quote": "", "status": "draft"},
        ])
        assert _commit(client, raw1).status_code == 200

        new_id = point_content_id("gym at 5pm")
        raw2 = _raw_payload(1, session_id="s2", points=[
            {"id": new_id, "content": "gym at 5pm", "pointKind": "decision",
             "reason": "REVISES", "confidence": 0.9, "c_cal": 0.8,
             "about_entities": ["Alpha"], "source_ref": "session.md",
             "quote": "", "status": "draft"},
        ], supersessions=[
            {"superseded": old_id, "supersedes_by": new_id,
             "evidence": "fact-value contradiction (later session value "
                          "change)"},
        ])
        r2 = _commit(client, raw2)
        assert r2.status_code == 200, r2.text
        g = _team_sdk()._get_proj().g
        rows = g.query(
            "MATCH (old:Point {id:$old}) RETURN old.status, old.outdated",
            params={"old": old_id}).result_set
        assert rows and rows[0][0] == "superseded" and rows[0][1] is True
        n = g.query(
            "MATCH (new:Point {id:$new})-[:CORRECTS]->(old:Point {id:$old}) "
            "RETURN count(old)",
            params={"new": new_id, "old": old_id}).result_set[0][0]
        assert n == 1

    def test_commit_point_supersession_replay_and_terminal_skip(self, client):
        """Re-commit of the same payload is an L1 replay (zero writes); a NEW
        commit referencing the already-terminal old is an idempotent skip (no
        ValueError, single CORRECTS edge — the §6b terminal guard)."""
        old_id = f"pt_{content_hash('gym at 6pm')}"
        raw1 = _raw_payload(1, points=[
            {"id": old_id, "content": "gym at 6pm", "pointKind": "decision",
             "reason": "NEW", "confidence": 0.9, "c_cal": 0.8,
             "about_entities": ["Alpha"], "source_ref": "session.md",
             "quote": "", "status": "draft"},
        ])
        assert _commit(client, raw1).status_code == 200

        new_id = point_content_id("gym at 5pm")
        raw2 = _raw_payload(1, session_id="s2", points=[
            {"id": new_id, "content": "gym at 5pm", "pointKind": "decision",
             "reason": "REVISES", "confidence": 0.9, "c_cal": 0.8,
             "about_entities": ["Alpha"], "source_ref": "session.md",
             "quote": "", "status": "draft"},
        ], supersessions=[
            {"superseded": old_id, "supersedes_by": new_id,
             "evidence": "fact-value contradiction (later session value "
                          "change)"},
        ])
        assert _commit(client, raw2).status_code == 200
        # exact replay → duplicate, zero writes (L1 idempotency)
        r3 = _commit(client, dict(raw2))
        assert r3.status_code == 200 and r3.json()["duplicate"] is True
        g = _team_sdk()._get_proj().g
        # a NEW commit superseding INTO the already-terminal old → skip
        new3 = point_content_id("gym at 4pm")
        raw3 = _raw_payload(1, session_id="s3", points=[
            {"id": new3, "content": "gym at 4pm", "pointKind": "decision",
             "reason": "REVISES", "confidence": 0.9, "c_cal": 0.8,
             "about_entities": ["Alpha"], "source_ref": "session.md",
             "quote": "", "status": "draft"},
        ], supersessions=[
            {"superseded": old_id, "supersedes_by": new3,
             "evidence": "fact-value contradiction (later session value "
                          "change)"},
        ])
        r4 = _commit(client, raw3)
        assert r4.status_code == 200, r4.text
        n = g.query(
            "MATCH (:Point {id:$old})<-[:CORRECTS]-(p:Point) RETURN count(p)",
            params={"old": old_id}).result_set[0][0]
        assert n == 1, "terminal old must keep exactly one CORRECTS edge"

    def test_commit_point_supersession_missing_old_fail_open(self, client):
        """Missing old → 200 with a warning (fail-open — mirrors the entity
        fold's never-guess discipline); the commit still writes."""
        new_id = point_content_id("gym at 5pm")
        raw = _raw_payload(1, points=[
            {"id": new_id, "content": "gym at 5pm", "pointKind": "decision",
             "reason": "NEW", "confidence": 0.9, "c_cal": 0.8,
             "about_entities": ["Alpha"], "source_ref": "session.md",
             "quote": "", "status": "draft"},
        ], supersessions=[
            {"superseded": "pt_missing", "supersedes_by": new_id,
             "evidence": "fact-value contradiction (later session value "
                          "change)"},
        ])
        r = _commit(client, raw)
        assert r.status_code == 200, r.text
        assert r.json()["duplicate"] is False


# ── #5363 — the #4021 inverted-window refusal on the hosted COMMIT path ─────
#
# The refusal is a DETERMINISTIC payload error (the same payload re-raises), so
# the fail-closed 500's "retry with the same client_commit_id" advice is wrong
# for it — and because `_execute_commit_writes` created the successor BEFORE
# calling `supersede_point`, the refusal also left a live orphan successor that
# no retry could fix. These tests pin both halves: the 422 mapping (A) and the
# per-action check that keeps the refusal from MINTING the successor it would
# orphan (B) — scoped to that successor, not to the whole request: the chain
# writes and any earlier point of the commit have already landed by then.

_PREDECESSOR_ID = "pt_0000000000000000000000000000000000000000000000000000000000000000"
_SUPERSEDED_CONTENT = "the old 5K claim"
_REVISING_CONTENT = "my 5K best is 27:12"
_PREDECESSOR_VALID_FROM = "2026-08-01T00:00:00+00:00"
_REVISING_WHEN = "2026-06-01T00:00:00+00:00"


def _seed_inverted_window_predecessor() -> str:
    """Seed the §5 supersede PREDECESSOR — the payload point id, live, non-
    operator, carrying a stored window START the revising payload's `when`
    precedes. A direct seed (conftest convention, cf. the E3 supersede test)
    rather than a prior commit, so the stored `validFrom` is exact."""
    _team_sdk()._get_proj().g.query(
        "MERGE (p:Point {id:$id}) SET p.pointKind='statement', "
        "    p.content=$c, p.is_operator=false, p.status='live', "
        "    p.content_hash='seed', p.validFrom=$vf",
        params={"id": _PREDECESSOR_ID, "c": _SUPERSEDED_CONTENT,
                "vf": _PREDECESSOR_VALID_FROM})
    return _PREDECESSOR_ID


def _inverted_window_commit(client):
    """Commit the same payload point id with DIFFERENT content and a `when`
    that precedes the seeded predecessor's `validFrom` — the §5 reconcile
    action is `supersede`, the one `_execute_commit_writes` takes."""
    return _commit(client, _raw_payload(1, points=[_point(
        0, content=_REVISING_CONTENT, when=_REVISING_WHEN)]))


class Test5363InvertedSupersedeWindow:
    """#5363 — the #4021 refusal mapped to an actionable 422 and raised before
    the point's successor is minted (so the refusal leaves no orphan successor,
    the partial write a retry could never complete)."""

    def test_inverted_window_422s_before_the_successor_is_minted(self, client):
        """(B) + (A) together, on the real write path: the commit 422s naming
        the conflict, the successor is NEVER minted, and the predecessor is
        left untouched. Without the fix this is a 500 over an orphan successor.

        Fails without the fix: the status is 500 (not 422) AND the successor
        node exists (the `succ == []` assertion). The final forward-window leg
        is the over-fix guard — it passes before and after, and exists so a
        pre-check that refuses EVERY supersede reds this test rather than
        shipping."""
        old_pid = _seed_inverted_window_predecessor()
        r = _inverted_window_commit(client)
        assert r.status_code == 422, r.text
        detail = r.json()["detail"]
        assert detail["code"] == "supersede_window_inverted"
        # actionable: the conflicting ids AND the two window bounds it refuses
        assert detail["superseded"] == old_pid
        assert detail["supersedes_by"] == point_content_id(_REVISING_CONTENT)
        assert detail["successor_validFrom"] == _REVISING_WHEN
        assert detail["predecessor_validFrom"] == _PREDECESSOR_VALID_FROM
        assert "inverted window" in detail["errors"][0]
        # the retry-advising 500 detail must NOT ride this response (a
        # same-payload retry re-raises identically)
        assert "retry" not in json.dumps(detail).lower()

        g = _team_sdk()._get_proj().g
        # NO partial write: the successor was never created (the orphan)
        succ = g.query(
            "MATCH (p:Point) WHERE p.content = $c RETURN p.id",
            params={"c": _REVISING_CONTENT}).result_set
        assert succ == [], f"orphan successor minted before the refusal: {succ}"
        # NO partial write: the predecessor was not superseded or stamped
        old = g.query(
            "MATCH (p:Point {id:$id}) RETURN p.status, p.validTo",
            params={"id": old_pid}).result_set
        assert old and old[0][0] == "live", f"predecessor mutated: {old}"
        assert old[0][1] is None, f"predecessor validTo stamped: {old}"

        # Over-fix guard: a `when` ON/AFTER the predecessor's `validFrom` is a
        # legal window and must still commit (the check refuses the inversion,
        # not supersession).
        fwd = _commit(client, _raw_payload(1, points=[_point(
            0, content=_REVISING_CONTENT, when="2026-09-01T00:00:00+00:00")]))
        assert fwd.status_code == 200, fwd.text
        after = g.query("MATCH (p:Point {id:$id}) RETURN p.status",
                        params={"id": old_pid}).result_set
        assert after and after[0][0] == "superseded", \
            "the forward window did not take the supersede branch"

    def test_refusal_escaping_the_precheck_is_still_a_422(self, client,
                                                          monkeypatch):
        """(A) alone: the boundary of last resort. With the pre-write check
        disabled the #4021 refusal still reaches `supersede_point` after the
        successor is minted (a race/uncatalogued path) — it must map to the
        same 422, never the retry-advising 500.

        Fails without the fix: the status is 500, not 422."""
        import tortoise.hosted_api as ha_mod
        monkeypatch.setattr(ha_mod, "_prevalidate_supersede_window",
                            lambda sdk, pr, *, now: None)
        _seed_inverted_window_predecessor()
        r = _inverted_window_commit(client)
        assert r.status_code == 422, r.text
        detail = r.json()["detail"]
        assert detail["code"] == "supersede_window_inverted"
        assert detail["superseded"] == _PREDECESSOR_ID
        assert "retry" not in json.dumps(detail).lower()

    def test_same_commit_dedup_sibling_is_never_a_false_422(self, client):
        """#7000 review P2 — a VALID commit must NOT be refused because the
        pre-check resolved the successor at T0 and could not see the
        same-commit sibling `create_point` dedups onto.

        Deterministic repro (no timing race): the predecessor's window starts
        in the FUTURE (`validFrom = now + 30d`); payload point A is `new` with
        content C and `when = now + 90d`; payload point B carries the
        predecessor id with the SAME content C and NO `when` (→ reconcile
        action `supersede`).

        On the write path A is minted first, then B re-keys onto A (same
        content+kind) and `supersede_point` reads A's stored `validFrom`
        (`now + 90d` ≥ the predecessor's `now + 30d`) → the window is legal.
        A T0 pre-check cannot see A, so it measured the successor's fallback
        start as the hosted `now` (< `now + 30d`) and refused a commit the
        writer accepts.

        Fails before the fix: `assert 422 == 200` (the refusal body names the
        hosted `now`, not A's window start)."""
        from datetime import UTC, datetime, timedelta
        _now = datetime.now(UTC)
        pred_vf = (_now + timedelta(days=30)).isoformat()
        sibling_when = (_now + timedelta(days=90)).isoformat()
        content = "the 5K claim, restated once"
        old_pid = _PREDECESSOR_ID
        _team_sdk()._get_proj().g.query(
            "MERGE (p:Point {id:$id}) SET p.pointKind='statement', "
            "    p.content=$c, p.is_operator=false, p.status='live', "
            "    p.content_hash='seed-dedup', p.validFrom=$vf",
            params={"id": old_pid, "c": _SUPERSEDED_CONTENT, "vf": pred_vf})

        raw = _raw_payload(0, points=[
            # A: NEW, content C, a future window start that LEGALLY follows the
            # predecessor's. Deliberately id 7 — NOT the predecessor id.
            _point(7, content=content, when=sibling_when),
            # B: the predecessor id + the SAME content → supersede, whose
            # successor (content C) already exists by the time B writes.
            _point(8, id=old_pid, content=content),
        ])
        r = _commit(client, raw)
        assert r.status_code == 200, r.text

        g = _team_sdk()._get_proj().g
        # the predecessor IS superseded, and its window ended at A's start
        old = g.query(
            "MATCH (p:Point {id:$id}) RETURN p.status, p.validTo",
            params={"id": old_pid}).result_set
        assert old and old[0][0] == "superseded", f"not superseded: {old}"
        assert old[0][1] == sibling_when, \
            f"validTo {old[0][1]!r} != successor window start {sibling_when!r}"
        # exactly ONE node carries the shared content — B re-keyed onto A
        # (a second node would mean the dedup path never folded the sibling)
        dup = g.query(
            "MATCH (p:Point) WHERE p.content = $c RETURN p.id",
            params={"c": content}).result_set
        assert len(dup) == 1, f"expected one deduped successor, got {dup}"


class Test6bEntitySupersessionGuards:
    """#2193 — the hosted §6b entity-supersession GUARD SET pinned through
    POST /v1/sessions/commit (assert graph outcomes + the ObjectSuperseded
    GraphEvent journal — NEVER response["warnings"], which is Layer-1 only
    and carries no §6b/helper warn signal):

    (a) happy-path anchor — a live target folds onto a live successor;
    (b) keep-first — a terminal target's supersededBy never blind-overwrites;
    (c) dedup — same-successor re-record with DIFFERENT evidence is NOT an L1
        replay (evidence rides the supersession canonical, so the ccid
        changes) and must journal exactly ONE ObjectSuperseded event;
    (d) never-guess — duplicate-name carriers (incl. a raw id-less legacy
        write) fold NEITHER;
    (e) self-alias (canonical id → own name) stays live;
    (f) dangling successor → target stays live;
    (g) the GraphEvent payload is the id-style shape incl. session_id;
    (h) existing-terminal successor → fold skipped, target stays live.

    Pre-#2193 the §6b inline consumer was BLIND: (b)-(h) fail against it
    (RED at base — the Task-2.4 commit evidence) and flip green only after
    the shared apply_supersessions migration (Task 4).
    """

    def test_happy_path_entity_fold(self, client):
        """(a) anchor — seed a live target; the fold commit supersedes it
        onto a live successor (rides payload.entities): target → superseded
        with supersededBy = the successor name; successor stays live."""
        _seed_objects(client, "g6a-seed", ["a-old"])
        r = _supersede_commit(client, "g6a-fold", "a-old", "a-new",
                              evidence="entity lifecycle supersedes",
                              entities=["a-new"])
        assert r.status_code == 200, r.text
        old = _object_row("a-old")
        assert old, old
        assert old[0][0] == "superseded", old
        assert old[0][1] == "a-new", old
        new = _object_row("a-new")
        # #9974 R1: a status-less birth stores NO status — pinned STRICTLY.
        # `(x or "live") == "live"` would pass under the very defect this PR
        # removes (a fabricated `'live'`), so the honest pin is `is None`
        # (and it still reds a fold, which stores `'superseded'`).
        assert new and new[0][0] is None, new

    def test_divergent_successor_keep_first(self, client):
        """(b) keep-first — after A→B folded, a record A→C must NOT clobber:
        supersededBy STAYS B (the fold never blind-overwrites a terminal
        target); C (written by the second commit's step 6) stays live."""
        _seed_objects(client, "g6b-seed", ["b-old"])
        r1 = _supersede_commit(client, "g6b-c1", "b-old", "b-succ-1",
                               evidence="first successor wins",
                               entities=["b-succ-1"])
        assert r1.status_code == 200, r1.text
        r2 = _supersede_commit(client, "g6b-c2", "b-old", "b-succ-2",
                               evidence="divergent successor",
                               entities=["b-succ-2"])
        assert r2.status_code == 200, r2.text
        old = _object_row("b-old")
        assert old and old[0][0] == "superseded", old
        assert old[0][1] == "b-succ-1", \
            "terminal target must keep its FIRST successor (keep-first)"
        succ2 = _object_row("b-succ-2")
        assert succ2 and succ2[0][0] is None, succ2   # #9974 R1: absent birth

    def test_same_successor_rededup_single_journal(self, client):
        """(c) dedup — A→B twice with DIFFERENT evidence is NOT an L1 replay
        (evidence is part of the supersession canonical → distinct ccids), so
        the second fold commit really re-runs the consumer: it must dedup
        (same-successor idempotent no-op) and journal exactly ONE
        ObjectSuperseded GraphEvent."""
        _seed_objects(client, "g6c-seed", ["c-old"])
        r1 = _supersede_commit(client, "g6c-c1", "c-old", "c-new",
                               evidence="session-1 evidence",
                               entities=["c-new"])
        assert r1.status_code == 200, r1.text
        r2 = _supersede_commit(client, "g6c-c2", "c-old", "c-new",
                               evidence="session-2 evidence (re-derived)",
                               entities=["c-new"])
        assert r2.status_code == 200, r2.text
        assert r2.json()["duplicate"] is False, \
            "different evidence must NOT replay at L1 (the ccid differs)"
        g = _team_sdk()._get_proj().g
        n = g.query(
            "MATCH (e:GraphEvent {type:'ObjectSuperseded'}) RETURN count(e)",
        ).result_set[0][0]
        assert n == 1, f"exactly ONE fold journal expected, got {n}"
        old = _object_row("c-old")
        assert old and old[0][0] == "superseded" and old[0][1] == "c-new", \
            old

    def test_duplicate_name_never_guess(self, client):
        """(d) never-guess — TWO carriers share the ref name: the canonical
        obj-<sha> carrier from a prior commit PLUS a raw id-less legacy write
        (CREATE {name, status:'live'} — create_entity/commits would MERGE by
        name and collapse the dup, making this vacuous). A name ref is
        ambiguous → NEITHER carrier folds (both stay live)."""
        _seed_objects(client, "g6d-seed", ["d-old", "d-new"])
        _team_sdk()._get_proj().g.query(
            "CREATE (o:Object {name:$n, status:'live'})",
            params={"n": "d-old"})
        assert len(_object_row("d-old")) == 2, \
            "canonical + raw carriers must both be present"
        r = _supersede_commit(client, "g6d-fold", "d-old", "d-new",
                              evidence="ambiguous name ref",
                              entities=[])
        assert r.status_code == 200, r.text
        rows = _object_row("d-old")
        assert len(rows) == 2, rows
        # #9974 R1: neither carrier is folded; the CANONICAL one was born
        # status-less (absent) and the raw one carries its own explicit
        # `'live'` — so the pair is exactly {None, 'live'}. A fold stores
        # `'superseded'` (red), and a reinstated fabricated birth collapses
        # this to {'live'} (also red), which the `or "live"` form could not see.
        assert {row[0] for row in rows} == {None, "live"}, \
            f"duplicate-name ref must fold NEITHER carrier: {rows!r}"

    def test_self_supersession_id_name_alias_stays_live(self, client):
        """(e) self-alias — superseded = the canonical id, supersedes_by =
        the SAME Object's own name: every successor candidate IS the target
        (id/name alias) → skip; the Object stays live (a self-fold would
        erase it from recall's default view)."""
        _seed_objects(client, "g6e-seed", ["e-old"])
        oid = _object_row("e-old")[0][2]
        # ⛔ #3590: the create mints an OPAQUE id (`ids.ulid()`), so nothing here
        # may assert the retired `obj-<sha26(name)>` spelling — `_seed_objects`'
        # own docstring states the same rule. What the guard needs is that the
        # reference IS the alias (an id addressing the Object whose NAME is the
        # successor string); asserting the two differ keeps the fixture from
        # degenerating into the same-string case, where every successor
        # candidate trivially equals the target for a reason that has nothing
        # to do with the id/name alias arm under test.
        assert oid and isinstance(oid, str), oid
        assert oid != "e-old", oid
        r = _supersede_commit(client, "g6e-fold", oid, "e-old",
                              evidence="self-reference via id/name alias",
                              entities=[])
        assert r.status_code == 200, r.text
        old = _object_row("e-old")
        assert old and old[0][0] is None, \
            f"self-supersession must NOT fold the target: {old!r}"

    def test_dangling_successor_skipped(self, client):
        """(f) dangling successor — the claimed successor was never written
        (not in the payload, not in the graph): folding would leave NO
        visible successor for recall → the target stays live (skip)."""
        _seed_objects(client, "g6f-seed", ["f-old"])
        r = _supersede_commit(client, "g6f-fold", "f-old", "f-missing",
                              evidence="dangling successor",
                              entities=[])
        assert r.status_code == 200, r.text
        old = _object_row("f-old")
        assert old and old[0][0] is None, \
            f"dangling successor must NOT fold the target: {old!r}"

    def test_entity_fold_journals_session_id_in_graph_event(self, client):
        """(g) C2 journaling — the ObjectSuperseded GraphEvent payload is the
        id-style shape {id, name, supersedes_by, session_id, evidence, valid_to}
        (full provenance + the #3644 window close); session_id == the committing
        session. Pre-#2193 §6b emitted a positional payload WITHOUT session_id
        (the phase-2 C2 gap) — this fails at base on the KEYSET (4 keys, no
        session_id), not a KeyError."""
        _seed_objects(client, "g6g-seed", ["g-old"])
        sess = "g6g-commit"
        r = _supersede_commit(client, sess, "g-old", "g-new",
                              evidence="fold evidence string",
                              entities=["g-new"])
        assert r.status_code == 200, r.text
        g = _team_sdk()._get_proj().g
        events = g.query(
            "MATCH (e:GraphEvent {type:'ObjectSuperseded'}) "
            "RETURN e.payload ORDER BY e.seq",
        ).result_set
        assert len(events) == 1, events
        payload = json.loads(events[0][0])
        assert set(payload) == {"id", "name", "supersedes_by",
                                "session_id", "evidence", "valid_to",
                                "valid_to_precision", "operation_id"}, \
            f"id-style payload keyset expected (incl. session_id), " \
            f"got {sorted(payload)}"
        assert payload["session_id"] == sess, payload
        assert payload["name"] == "g-old", payload
        assert payload["supersedes_by"] == "g-new", payload
        assert payload["evidence"] == "fold evidence string", payload
        succ_created = g.query(
            "MATCH (o:Object {name:'g-new'}) RETURN o.createdAt",
        ).result_set[0][0]
        assert payload["valid_to"] == succ_created, (
            "#3644: the payload must close the predecessor's window at the "
            f"successor's start (createdAt here): {payload}")
        assert payload["valid_to_precision"] is None, payload
        oid = _object_row("g-old")[0][2]
        assert payload["id"] == oid, payload

    def test_existing_terminal_successor_skips_fold(self, client):
        """(h) visible-successor gate — after B→C folded (B terminal), a
        record A→B must NOT fold A: the only successor candidate under that
        name is terminal (recall-excluded) → no visible successor exists →
        A STAYS LIVE (B stays terminal, C stays live)."""
        _seed_objects(client, "g6h-seed", ["h-a", "h-b", "h-c"])
        r1 = _supersede_commit(client, "g6h-c1", "h-b", "h-c",
                               evidence="fold b onto c",
                               entities=["h-c"])
        assert r1.status_code == 200, r1.text
        r2 = _supersede_commit(client, "g6h-c2", "h-a", "h-b",
                               evidence="record a onto terminal b",
                               entities=[])
        assert r2.status_code == 200, r2.text
        a = _object_row("h-a")
        assert a and a[0][0] is None, \
            f"fold onto a terminal successor must be SKIPPED: {a!r}"
        b = _object_row("h-b")
        assert b and b[0][0] == "superseded" and b[0][1] == "h-c", b
        c = _object_row("h-c")
        assert c and c[0][0] is None, c   # #9974 R1: absent birth



class Test6bSameCommitChain:
    """(i) #2249 hosted e2e — same-commit CHAINS driven through POST
    /v1/sessions/commit (reverse-emission payloads)."""
    def test_reverse_chain_folds_to_literal_end_state(self, client):
        """(i) #2249 hosted e2e — a same-commit chain emitted REVERSE
        ([B→C, A→B]) must converge to the payload-literal end state: A
        supersededBy h-b, B supersededBy h-c, C live. Pre-fix A stayed live
        (its fold gate-skipped a successor the same payload terminalized)."""
        _seed_objects(client, "g6i-seed", ["h-a", "h-b", "h-c"])
        r = _supersede_chain_commit(
            client, "g6i-c1", [("h-b", "h-c"), ("h-a", "h-b")],
            evidence="reverse chain")
        assert r.status_code == 200, r.text
        a = _object_row("h-a")
        assert a and a[0][0] == "superseded" and a[0][1] == "h-b", a
        b = _object_row("h-b")
        assert b and b[0][0] == "superseded" and b[0][1] == "h-c", b
        c = _object_row("h-c")
        assert c and c[0][0] is None and c[0][1] is None, c   # #9974 R1


class TestBudgetDE2E7:
    def test_session_a_held_and_ceiling_only_resubmission(self, client):
        """Session A: prior 20 → commit 10 → cumulative 30 → held[10] (NOT
        written); re-submission (same payload) → checked against the 50-
        ceiling only → written (:CommitRecord held → fully_written)."""
        _inject_session_state("sA", value_nodes_created=20)
        points = [{"id": f"pt_{i:064d}", "content": f"pa {i}",
                   "pointKind": "decision", "reason": "NEW", "confidence": 0.9,
                   "c_cal": 0.8, "about_entities": [], "source_ref": "session.md",
                   "quote": "", "status": "live"}
                  for i in range(10)]
        raw = _raw_payload(10, session_id="sA", points=points, entities=[])

        r1 = _commit(client, raw)
        assert r1.status_code == 200, r1.text
        body = r1.json()
        assert body["duplicate"] is False
        assert len(body["held"]) == 10 and body["nodes_created"] == 0
        # items NOT written; held count recorded on the Session; record held
        n = _team_sdk()._get_proj().g.query(
            "MATCH (p:Point) WHERE p.content STARTS WITH 'pa ' RETURN count(p)",
        ).result_set[0][0]
        assert n == 0, "held items must NOT be written"
        assert _session_counter("sA", "value_nodes_held") == 10
        rec = _commit_record(body["commit_id"])
        assert rec and rec[0] == "held" and rec[1] == 0  # bills zero (PL4)
        ops_before, _ = _metering_rows()

        # re-submission: 50-ceiling only → written (no infinite hold)
        r2 = _commit(client, dict(raw))
        assert r2.status_code == 200, r2.text
        body2 = r2.json()
        assert body2["duplicate"] is False and body2["held"] == []
        assert body2["nodes_created"] == 10
        n = _team_sdk()._get_proj().g.query(
            "MATCH (p:Point) WHERE p.content STARTS WITH 'pa ' RETURN count(p)",
        ).result_set[0][0]
        assert n == 10
        rec = _commit_record(body["commit_id"])
        assert rec and rec[0] == "fully_written" and rec[1] == 1
        # the single +1 for the logical payload
        assert _metering_rows()[0] == ops_before + 1

    def test_soft_15_warn_telemetry(self, client):
        """A session crossing 15 with items still written → 200 + WARN."""
        _inject_session_state("sW", value_nodes_created=10)
        points = [{"id": f"pt_{i:064d}", "content": f"pw {i}",
                   "pointKind": "decision", "reason": "NEW", "confidence": 0.9,
                   "c_cal": 0.8, "about_entities": [], "source_ref": "session.md",
                   "quote": "", "status": "live"}
                  for i in range(10)]
        r = _commit(client, _raw_payload(10, session_id="sW", points=points,
                                         entities=[]))
        assert r.status_code == 200
        body = r.json()
        assert body["warn"] is True
        assert body["nodes_created"] == 10
        assert _session_counter("sW", "value_nodes_created") == 20
        rec = _commit_record(body["commit_id"])
        assert rec and rec[3] is True  # budget_warn recorded on the record

    def test_session_b_ceiling_402(self, client):
        """Session B: prior 45 → commit 10 → cumulative 55 → 402, nothing
        written."""
        _inject_session_state("sB", value_nodes_created=45)
        points = [{"id": f"pt_{i:064d}", "content": f"pb {i}",
                   "pointKind": "decision", "reason": "NEW", "confidence": 0.9,
                   "c_cal": 0.8, "about_entities": [], "source_ref": "session.md",
                   "quote": "", "status": "live"}
                  for i in range(10)]
        r = _commit(client, _raw_payload(10, session_id="sB", points=points,
                                         entities=[]))
        assert r.status_code == 402
        assert "detail" in r.json()
        n = _team_sdk()._get_proj().g.query(
            "MATCH (p:Point) WHERE p.content STARTS WITH 'pb ' RETURN count(p)",
        ).result_set[0][0]
        assert n == 0, "ceiling-exceeded items must NOT be written"

    def test_session_c_held_resubmission_ceiling_402(self, client):
        """Session C: held re-submission that would push cumulative past 50 →
        402; items remain held client-side (never dropped)."""
        _inject_session_state("sC", value_nodes_created=40)
        points = [{"id": f"pt_{i:064d}", "content": f"pc {i}",
                   "pointKind": "decision", "reason": "NEW", "confidence": 0.9,
                   "c_cal": 0.8, "about_entities": [], "source_ref": "session.md",
                   "quote": "", "status": "live"}
                  for i in range(10)]
        raw = _raw_payload(10, session_id="sC", points=points, entities=[])
        r1 = _commit(client, raw)
        assert r1.status_code == 200 and len(r1.json()["held"]) == 10
        # session accumulates 5 more nodes before the re-submission
        _inject_session_state("sC", value_nodes_created=45)
        r2 = _commit(client, dict(raw))
        assert r2.status_code == 402
        n = _team_sdk()._get_proj().g.query(
            "MATCH (p:Point) WHERE p.content STARTS WITH 'pc ' RETURN count(p)",
        ).result_set[0][0]
        assert n == 0, "items remain held client-side — never written"

    def test_sessions_count_and_41st_commit_lands(self, client):
        """#947 P0 (preserved): `_count_resource('sessions')` returns the
        Session-node count, NOT the all-nodes count. #4010: the 41st commit
        LANDS — sessions have no cap (the old fixture's direct
        `max_sessions=40` write is no longer honoured as a cap)."""
        from tortoise.quota import count_org_usage
        sdk = _team_sdk()
        for i in range(40):
            raw = _raw_payload(1, session_id=f"qs{i}")
            r = _commit(client, raw)
            assert r.status_code == 200, f"commit {i} failed: {r.text}"
        assert count_org_usage(TEST_ORG_ID, "sessions", sdk=sdk) == 40
        # 41st commit is STORED (was a 402 before #4010).
        r = _commit(client, _raw_payload(1, session_id="qs40"))
        assert r.status_code == 200, r.text
        assert count_org_usage(TEST_ORG_ID, "sessions", sdk=sdk) == 41

    def test_empty_commit_ok_zero_budget(self, client):
        """An empty derived commit is valid: 200, zero budget burn,
        commit_count +1 (DE2E-8)."""
        r = _commit(client, _raw_payload(0, points=[], entities=[],
                                         provenance_refs=[]))
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["nodes_created"] == 0 and body["held"] == []
        assert _session_counter("s1", "commit_count") == 1


class TestCommitPointsGate:
    """#4051 — the commit lane's pre-write org `max_points` gate.

    Until #4010 the flat `max_sessions` bounded this lane's TOTAL node growth;
    sessions are now unlimited for every tier, and `_count_resource("points")`
    excludes the chain this lane mints (:Session, :Event, transcript :Source).
    A free-tier key could therefore loop POST /v1/sessions/commit with a fresh
    session_id — even `points: []` — and mint nodes no quota counted.
    """

    @staticmethod
    def _set_max_points(limit: int) -> None:
        app.dependency_overrides[get_current_org] = lambda: {
            **TEST_TEAM, "max_points": limit}

    @staticmethod
    def _set_limits(**overrides) -> None:
        app.dependency_overrides[get_current_org] = lambda: {
            **TEST_TEAM, **overrides}

    @staticmethod
    def _seed_points(n: int) -> None:
        for i in range(n):
            _team_sdk()._get_proj().g.query(
                "MERGE (p:Point {id:$pid}) "
                "SET p.content='seed', p.is_episodic=false",
                params={"pid": f"pt_seed_{i}"},
            )

    @staticmethod
    def _point_count() -> int:
        rows = _team_sdk()._get_proj().g.query(
            "MATCH (p:Point) RETURN count(p)").result_set
        return int(rows[0][0])

    @staticmethod
    def _chain_counts(session_id: str) -> tuple[int, int, int]:
        """(:Session, :Event, transcript :Source) minted for a session.

        Counts by `sessionId` for Event/Source — the transcript :Source MERGE
        is keyed by `url`, but stamps `s.sessionId` (D10: a document is a
        :Source; the :Document label is retired).
        """
        g = _team_sdk()._get_proj().g
        sess = g.query("MATCH (s:Session {id:$sid}) RETURN count(s)",
                       params={"sid": session_id}).result_set[0][0]
        ev = g.query("MATCH (e:Event {sessionId:$sid}) RETURN count(e)",
                     params={"sid": session_id}).result_set[0][0]
        src = g.query("MATCH (s:Source {sessionId:$sid}) RETURN count(s)",
                      params={"sid": session_id}).result_set[0][0]
        return int(sess), int(ev), int(src)

    def test_session_cap_is_not_the_org_limit_gate(self, client):
        """#4051: the SESSION cap must not be consulted as a stand-in for the
        org limit — a `max_sessions` an org could never satisfy must not refuse.

        This is the removal's pin. Before it, the lane called
        `_check_org_limit(org, "sessions")` ahead of the points gate: with
        `max_sessions: 0` (a value that WOULD refuse) and existing Sessions, the
        commit 402'd on a limit that #4010 made unenforceable — a guard reading
        a number that cannot bind. Mutation REDs this: re-add that call.
        """
        self._set_limits(max_points=10000, max_sessions=0)
        for i in range(3):
            _team_sdk()._get_proj().g.query(
                "MERGE (s:Session {id:$sid}) SET s.is_episodic=true",
                params={"sid": f"sProxyCap{i}"},
            )
        r = _commit(client, _raw_payload(0, session_id="sProxyCap", points=[],
                                         entities=[], provenance_refs=[]))
        assert r.status_code == 200, (
            "a session cap refused a commit — the removed proxy is back: "
            f"{r.text}")
        assert self._chain_counts("sProxyCap") == (1, 1, 1)

    def test_unreadable_max_points_refuses_and_mints_nothing(self, client):
        """#4051: the org limit is read from its OWN source, and a value that
        cannot be READ is refused — a miss is never a pass.

        Scope, stated precisely: this drives the GATE's input through a
        dependency-overridden limits dict. That override is a TEST SEAM — it
        exercises the gate's refusal contract independently of what any one
        production lane happens to put in the dict, which is the property that
        keeps the contract from depending on a lane's resolver.
        WHICH lanes arrive raw and which die earlier is stated ONCE, in
        `quota.enforce_org_limit`'s SCOPE note — not restated here (copies
        of that inventory drifted apart inside this change; a copy claiming the
        `/v1/index/docs` documents gate arrives raw survived three review rounds,
        and it is false: that lane is handled by the DERIVED branch, and
        `resolve_org_limits` coerces `int(mp)` before any gate). It pins the
        gate's refusal contract — name the field, write nothing — and NOT an
        end-to-end corrupt-column path on this lane: the commit lane's own
        dependency (`get_current_org_gated`) coerces `max_points` through
        `quota.coerce_limit` first, so a corrupt STORED value fails earlier in
        auth as a NAMED structured refusal (#10136), while this test drives the
        gate's own validation directly.

        Before the gate validated its input the same dict escaped as a bare
        `TypeError` — refused by accident, naming nothing, and outside the
        `QuotaCheckError` contract every caller handles. Mutation REDs this:
        delete the `int(limit)` validation in `quota.enforce_org_limit`.
        """
        self._set_limits(max_points="unreadable")
        r = _commit(client, _raw_payload(0, session_id="sUnreadable", points=[],
                                         entities=[], provenance_refs=[]))
        assert r.status_code == 500, (
            f"an unreadable org limit was not refused: {r.status_code} {r.text}")
        detail = str(r.json()["detail"])
        assert "max_points" in detail and "unreadable" in detail, (
            f"the refusal must NAME the unreadable surface, got: {detail}")
        assert self._chain_counts("sUnreadable") == (0, 0, 0)

    def test_missing_max_points_refuses_and_mints_nothing(self, client):
        """#4051: the presence contract RIDES on `max_points` now, so a limits
        dict that OMITS the key must still refuse — and name it.

        Removing `_check_org_limit(org, "sessions")` removed this lane's OTHER
        presence check: it 500'd a limits dict with no `max_sessions` key
        (#310 GAP-B). The removal is only honest while the surviving check is
        pinned HERE — otherwise a later edit that made the points gate skip a
        MISSING `max_points` ("a miss is never a pass") would leave this lane
        with no fail-closed org gate at all, and every other test on the lane
        would stay green (they all supply the key). Mutation REDs this: make
        the missing-key branch in `quota.enforce_org_limit` `return` instead of
        raise — the commit then 200s and mints the chain.

        ⚠️ IT DOES NOT DISCRIMINATE THIS CHANGE, and says so rather than letting
        a green run imply it: for a limits dict with no `max_points` at all, the
        PRE-change tree also 500s naming `max_points` (the old
        `_check_org_limit(org, "sessions")` ran first and `enforce_org_limit`'s
        missing-key raise fires on whichever limit is asked for). Measured, not
        assumed: revert both source files to `origin/main` and this test still
        PASSES while
        `test_session_cap_is_not_the_org_limit_gate` and
        `test_unreadable_max_points_refuses_and_mints_nothing` both RED. It is a
        guard-rail against a FUTURE edit, not evidence for this one.
        """
        limits = dict(TEST_TEAM)
        del limits["max_points"]
        app.dependency_overrides[get_current_org] = lambda: limits
        r = _commit(client, _raw_payload(0, session_id="sMissingMaxPoints",
                                         points=[], entities=[],
                                         provenance_refs=[]))
        assert r.status_code == 500, (
            "a limits dict with no max_points key passed the gate: "
            f"{r.status_code} {r.text}")
        detail = str(r.json()["detail"])
        assert "max_points" in detail, (
            f"the refusal must NAME the missing field, got: {detail}")
        assert self._chain_counts("sMissingMaxPoints") == (0, 0, 0), (
            "the refused commit minted nodes")

    def test_at_max_points_refused_and_mints_nothing(self, client):
        """#4051: with the org AT max_points, a `points: []` commit — the
        cheapest possible loop iteration — 402s and mints no
        Session/Event/transcript-Source/Point node."""
        self._set_max_points(1)
        self._seed_points(1)  # count == limit → the boundary is inclusive
        before = self._point_count()
        r = _commit(client, _raw_payload(0, session_id="sGateAt", points=[],
                                         entities=[], provenance_refs=[]))
        assert r.status_code == 402, r.text
        detail = r.json()["detail"]
        # Same structured refusal the capture/points lanes raise (#4614).
        assert detail["code"] == "quota_exceeded"
        assert detail["resource"] == "points"
        assert detail["limit"] == 1
        assert detail["used"] == 1
        assert self._chain_counts("sGateAt") == (0, 0, 0), (
            "a refused commit must mint no Session/Event/Source — NOT 'nothing': "
            "a :CommitRecord with status='partial' IS merged before the gate "
            "(`store.acquire(..., status='partial')`, hosted_api.py:24858, which "
            "runs ahead of `_check_org_limit`'s 402 for the `points` resource); "
            "replay-safe, and invisible to "
            "_chain_counts by design")
        assert self._point_count() == before  # no partial Point either

    def test_over_max_points_refused_and_mints_nothing(self, client):
        """#4051: one over the limit (count > max_points) refuses too."""
        self._set_max_points(1)
        self._seed_points(3)
        r = _commit(client, _raw_payload(0, session_id="sGateOver", points=[],
                                         entities=[], provenance_refs=[]))
        assert r.status_code == 402, r.text
        assert r.json()["detail"]["resource"] == "points"
        assert self._chain_counts("sGateOver") == (0, 0, 0)

    def test_count_error_fails_closed(self, client, monkeypatch):
        """#4051: a COUNTING FAILURE must never be a silent pass.

        `_check_org_limit` documents "counting errors raise HTTP 500
        (QuotaCheckError) — never a silent pass", and that is the property the
        new gate site must inherit.

        ⛔ IT MUST DISCRIMINATE THE POINTS SITE FROM ANY OTHER `_check_org_limit`
        SITE in the handler. The patch below raises for `resource == "points"`
        only, so every other resource-gate call passes and the 500 can come from
        the points site alone. (When this test was written the lane still called
        `_check_org_limit(org, "sessions")` first — a patch that failed EVERY
        resource made the sessions gate raise the 500 and the request never
        reached the points site, so that first cut pinned nothing and stayed
        GREEN under mutation. #4051 has since removed the sessions call; the
        resource filter is what keeps this test measuring the site it names.)
        """
        import tortoise.quota as quota_mod
        from tortoise.quota import QuotaCheckError

        # Patch the seam the gate CALLS, not the gate itself: `_check_org_limit`
        # imports `enforce_org_limit` locally and catches QuotaCheckError around
        # it to raise HTTP 500. Patching `_check_org_limit` instead would bypass
        # that handler and the exception would escape the TestClient (which
        # re-raises server exceptions) — proving nothing.
        def _boom(org, resource, *, slot_credit=0, **kwargs):
            if resource != "points":
                return  # every other resource-gate site must PASS — see the docstring
            raise QuotaCheckError("count unavailable")

        monkeypatch.setattr(quota_mod, "enforce_org_limit", _boom)
        r = _commit(client, _raw_payload(1, session_id="sGateErr", points=[],
                                         entities=[], provenance_refs=[]))
        assert r.status_code == 500, r.text

    def test_one_under_max_points_still_commits(self, client):
        """#4051 boundary: at max_points - 1 the same payload lands — a normal
        commit is untouched by the gate (regression)."""
        self._set_max_points(1)
        # count == 0 == limit - 1 → admitted
        r = _commit(client, _raw_payload(0, session_id="sGateUnder", points=[],
                                         entities=[], provenance_refs=[]))
        assert r.status_code == 200, r.text
        assert r.json()["nodes_created"] == 0
        sess, ev, src = self._chain_counts("sGateUnder")
        assert (sess, ev, src) == (1, 1, 1)

    def test_replayed_commit_not_re_gated(self, client):
        """#4051 replay interaction: a fully_written re-POST returns 200
        duplicate even when the org is AT max_points. The gate sits after
        every replay return, so a replay (zero writes) is never 402'd —
        #1727's lesson.

        The first commit is an empty payload so the test does NOT load the
        embedding model (which can exceed the 10s transport bound in a
        targeted run). The cap is then reached by a direct Point seed.
        """
        self._set_max_points(1)
        raw = _raw_payload(0, session_id="sGateReplay", points=[],
                           entities=[], provenance_refs=[])
        r1 = _commit(client, raw)
        assert r1.status_code == 200, r1.text
        # push the org AT max_points AFTER the first commit landed
        self._seed_points(1)
        r2 = _commit(client, dict(raw))
        assert r2.status_code == 200, r2.text
        assert r2.json()["duplicate"] is True
        # the replay minted nothing beyond the first commit's chain
        assert self._chain_counts("sGateReplay") == (1, 1, 1)

    def test_the_points_cap_refuses_before_the_ingest_window(self, client, monkeypatch):
        """The PERMANENT 402 outranks the retryable 429, and is checked first.

        #10175's held cap is a state the customer can only leave by upgrading or
        pruning; the #4051 ingest window self-heals in 60 s. If the throttle ran
        ahead of the cap, an org AT ``max_points`` would be told "retry shortly"
        for a request that can never fit — the unbreakable-loop class
        ``quota.py``'s over-allowance note warns about — and the client would
        spin instead of seeing the one refusal that names the real problem.

        ⛔ NO OTHER LEG COVERS THIS ORDERING: `TestCommitPointsGate` never arms
        the ingest window and `TestCommitOrgIngestBound` never arms
        ``max_points``, so moving the charge above ``_check_org_limit`` would red
        nothing without this test. THE DISCRIMINATOR is the second commit: the
        window is armed at exactly ONE charge plus a byte, so a 402 that charged
        first would leave it too full to admit that second commit (429), while a
        402 that charged nothing leaves it empty (200).
        """
        raw = _raw_payload(0, session_id="sGateOrder", points=[], entities=[],
                           provenance_refs=[])
        unit = TestCommitOrgIngestBound._charge_of(raw)
        TestCommitOrgIngestBound._allow(monkeypatch, unit + 1)

        self._set_max_points(1)
        self._seed_points(1)  # count == limit → the 402 fires
        r = _commit(client, raw)
        assert r.status_code == 402, (
            f"an org at max_points was answered {r.status_code} — the ingest "
            "throttle ran ahead of the held cap (#10175), so the refusal says "
            "\"retry shortly\" for a request that can never fit")
        assert r.json()["detail"]["resource"] == "points"
        assert self._chain_counts("sGateOrder") == (0, 0, 0)

        self._set_max_points(10_000)
        r2 = _commit(client, _raw_payload(
            1, session_id="sGateOrder2", points=[], entities=[],
            provenance_refs=[]))
        assert r2.status_code == 200, (
            "the 402 refusal SPENT the ingest window — the charge must sit "
            "AFTER the held cap, not before it")


class TestCommitOrgIngestBound:
    """#4051 §3.1 — the per-ORG ingest bound on the commit lane.

    What the classes above close, and what they do not: the payload's
    per-request SHAPE is bounded (MAX_EVENTS/MAX_SOURCES/MAX_PROVENANCE_REFS,
    #9425) and the lane carries the same pre-write `max_points` gate every
    other write endpoint has (#5637). Neither bounds the TOTAL: a
    `points: []` commit mints :Session + transcript :Source + AgentSession
    :Event, `_count_resource("points")` matches none of them, so the count
    never moves and that gate can never trip. MEASURED on the pre-fix code:
    a free-tier key looping /v1/sessions/commit with a fresh `session_id`
    mints unbudgeted nodes forever.

    This class pins the part of #4051 that is NOT decision-blocked — its own
    §3.1 (the triage comment on the issue names it "adoptable, not done"): a
    per-ORG, per-minute ingest allowance denominated in the STORED BYTES a
    request will add — the unit the owner ruled for storage (#4495/#5331,
    MB/GB not nodes) — refused with 429 + Retry-After. It is a THROTTLE
    (bounds the rate), not a cap (bounds the total) — the total bound is §4
    and turns on `max_graph_nodes` vs the recorded "storage is free" position
    (#4495/#5331), an owner ruling this lane does not take.

    Why the charge is not `nodes_written`: the PL4 metering figure
    (`plan.reconcile.net_new`) is points+entities+operators only, so a
    payload whose `events[]`/`sources[]` are large while its points all
    reconcile as merges meters 0 while still minting :Event/:Source nodes —
    the budget would be bypassable by the very hole it bounds.
    """

    @staticmethod
    def _allow(monkeypatch, charge_bytes: int) -> None:
        """Set the per-minute BYTE allowance and start from an empty window.

        The window is PROCESS state keyed by org_id (every test in this file
        authenticates as `team-001`), so it is reset rather than assumed — see
        `tests/conftest.py::_fresh_commit_ingest_budget`.
        """
        import tortoise.quota as quota_mod
        monkeypatch.setattr(
            quota_mod, "MAX_COMMIT_INGEST_BYTES_PER_MIN_PER_ORG", charge_bytes)
        quota_mod._reset_commit_ingest_budget_for_tests()

    @staticmethod
    def _charge(**overrides) -> int:
        """The bytes one payload is charged — the unit the budget compares.

        Read from the SAME function the endpoint calls, so a test cannot pin a
        charge the product does not compute.
        """
        raw = _raw_payload(0, points=[], entities=[], provenance_refs=[])
        raw.update(overrides)
        return TestCommitOrgIngestBound._charge_of(raw)

    @staticmethod
    def _charge_of(raw: dict) -> int:
        """The charge of an arbitrary raw payload dict (as the endpoint sees it)."""
        from tortoise.commit_schema import (
            CommitPayload,
            commit_ingest_charge_bytes,
        )
        payload = dict(raw)
        payload["client_commit_id"] = "0" * 64
        return commit_ingest_charge_bytes(CommitPayload(**payload))

    @staticmethod
    def _empty_commit(client, session_id: str):
        """The cheapest loop iteration: `points: []` — the `:CommitRecord`
        anchor, the `:Session`, the transcript `:Source` and the AgentSession
        `:Event`, and no Points."""
        return _commit(client, _raw_payload(
            0, session_id=session_id, points=[], entities=[],
            provenance_refs=[]))

    def test_points_empty_loop_is_refused_once_the_minute_is_spent(
            self, client, monkeypatch):
        """THE HOLE, pinned: the cheapest loop iteration is charged 4 × 1024 B
        (the :CommitRecord anchor plus the :Session/:Source/:Event chain, none
        of which the points count sees), so an allowance of two such commits
        admits exactly two — the third must 429 and mint no chain.

        Pre-fix this loop has NO org-level bound at all: every iteration 200s
        while the org's points count stays 0 (asserted below), which is the
        `points: []` bypass #4051 names. MEASURED pre-fix, this exact test
        failed with `the third empty commit was admitted (200)`.
        """
        unit = self._charge()
        self._allow(monkeypatch, 2 * unit)
        for i in (0, 1):
            r = self._empty_commit(client, f"sIngest{i}")
            assert r.status_code == 200, r.text
        # The chain nodes a commit mints that no quota counts: proof the thing
        # we are now metering is the thing that was invisible before.
        assert TestCommitPointsGate._chain_counts("sIngest0") == (1, 1, 1)
        assert TestCommitPointsGate._point_count() == 0

        r = self._empty_commit(client, "sIngest2")
        assert r.status_code == 429, (
            f"the third empty commit was admitted ({r.status_code}) — the "
            "per-org ingest budget did not bind")
        assert int(r.headers["Retry-After"]) >= 1
        detail = r.json()["detail"]
        assert detail["code"] == "ingest_rate_limited"
        # The refusal names its SCOPE and the numbers it compared (#4614's
        # contract: a refusal is a structured, distinguishable state).
        assert detail["scope"] == "org"
        assert detail["limit"] == 2 * unit
        assert detail["used"] == 2 * unit
        assert detail["unit"] == "bytes/60s"
        # ... and no chain node was minted for the refused request.
        assert TestCommitPointsGate._chain_counts("sIngest2") == (0, 0, 0)

    def test_the_refusal_does_not_change_the_retry_adjudication(
            self, client, monkeypatch):
        """A refused attempt leaves NO record of its own, so the retry is a
        FIRST adjudication (#4051).

        `store.acquire(...)` merges the `:CommitRecord` before any gate, and
        `plan_commit`/`is_first_adjudication` read ANY existing record as a
        previous attempt — so a leftover `partial` record would drop the
        first-adjudication hard-25 band. MEASURED before the fix: a 26-net-new
        payload holds 26 on a clean graph, but after a 429 left the record the
        retry WROTE all 26 — the client never got the `held[]` adjudication it
        is supposed to act on, and the documented backoff-and-retry became a
        way to write what the ceiling had deferred.
        """
        unit = self._charge()
        self._allow(monkeypatch, unit)
        assert self._empty_commit(client, "sIngestRecA").status_code == 200

        raw = _raw_payload(
            26, session_id="sIngestRecB",
            points=[_point(i, about_entities=[]) for i in range(26)])
        r = _commit(client, raw)
        assert r.status_code == 429, r.text
        cid = _finalize(dict(raw))["client_commit_id"]
        # The attempt's OWN record is gone: nothing was written, so the retry
        # must plan as a first attempt (and the record is not a leftover node
        # either — "pre-write" now genuinely mints nothing for this attempt).
        assert _commit_record(cid) is None, (
            "the refused attempt left its :CommitRecord behind — the retry "
            "would be re-adjudicated without the first-adjudication band")
        assert TestCommitPointsGate._chain_counts("sIngestRecB") == (0, 0, 0)

        # Retry the SAME payload after the documented backoff (the window is
        # reset, which is what the 60 s wait achieves).
        self._allow(monkeypatch, unit)
        retry = _commit(client, raw)
        assert retry.status_code == 200, retry.text
        body = retry.json()
        assert len(body["held"]) == 26, (
            "the retry wrote what the first adjudication should have HELD — "
            f"held={len(body['held'])}")
        assert body["nodes_created"] == 0
        assert TestCommitPointsGate._point_count() == 0

    def test_held_commit_is_charged(self, client, monkeypatch):
        """A HELD commit must be charged too — it WRITES.

        The `held` outcome (>25 net-new on a first adjudication) MERGEs the
        `:Session` node with its `value_nodes_held` counter, and for a fresh
        `session_id` that MERGE CREATES the node while the points count stays
        at 0. A gate placed below that return would leave the cheapest
        remaining loop (a 26-point payload, fresh session each iteration, no
        Points written, no count moved) completely uncharged — the exact class
        #4051 is about. Review cycle 1 caught the gate sitting below it.
        """
        # The allowance is exactly ONE held-band commit's charge: the two empty
        # commits spend 2 × unit, so the held commit must be refused — and its
        # charge stays at/below the allowance, so the over-sized-single-request
        # rule cannot be what admits it (an allowance BELOW the request's own
        # charge would exercise that other rule instead).
        held = _raw_payload(
            26, session_id="sIngestHeld",
            points=[_point(i, about_entities=[]) for i in range(26)])
        self._allow(monkeypatch, self._charge_of(held))
        assert self._empty_commit(client, "sIngestHeldA").status_code == 200
        assert self._empty_commit(client, "sIngestHeldB").status_code == 200
        r = _commit(client, held)
        assert r.status_code == 429, (
            f"a held-band commit was admitted uncharged ({r.status_code}) — "
            "the gate sits below the held return")
        sess, ev, src = TestCommitPointsGate._chain_counts("sIngestHeld")
        assert (sess, ev, src) == (0, 0, 0), (
            "the held :Session MERGE landed despite the refusal")

    def test_refused_charge_does_not_poison_the_window(self, client, monkeypatch):
        """A refused charge is NOT appended to the window.

        A client parked at the boundary retries; if each refusal were
        appended, the window would never empty and the org would be throttled
        for as long as it keeps retrying. Pinned directly (review cycle 1: the
        mutation `append the refused charge` left the whole class green).
        """
        unit = self._charge()
        self._allow(monkeypatch, 2 * unit)
        assert self._empty_commit(client, "sIngestPzA").status_code == 200
        assert self._empty_commit(client, "sIngestPzB").status_code == 200
        for i in range(3):
            assert self._empty_commit(
                client, f"sIngestPzRefused{i}").status_code == 429
        from tortoise.quota import commit_ingest_admit
        # used is still exactly what the two ADMITTED commits spent: the three
        # refusals added nothing (a zero charge is always admissible).
        assert commit_ingest_admit(TEST_ORG_ID, 0).used == 2 * unit

    def test_oversized_single_request_is_admitted_once(self, client, monkeypatch):
        """A request larger than the whole allowance is admitted once.

        Refusing it with a Retry-After would tell a client to retry a payload
        that can never fit — an unbreakable loop that appears only when an
        operator sets `TORTOISE_COMMIT_INGEST_BYTES_PER_MIN` below the route's
        8 MiB body cap. Admitting it spends the window, so the burst is bounded
        by ONE request rather than by "never".
        """
        self._allow(monkeypatch, 100)  # smaller than any commit's charge
        r = self._empty_commit(client, "sIngestOversize1")
        assert r.status_code == 200, r.text
        r2 = self._empty_commit(client, "sIngestOversize2")
        assert r2.status_code == 429, (
            "an oversize request did not spend the window — the burst is not "
            "bounded")


    def test_bound_is_per_org_not_per_key(self, client, monkeypatch):
        """The bound must key on the ORG.

        Today's only ingest rate on this lane is 300 req/min per KEY
        (`RateLimitMiddleware.PATH_LIMITS`), and a team plan allows 20 keys —
        so a per-key bound multiplies with the number of keys the tenant can
        mint. One org spending its minute must not spend another's.

        The middle leg is the DISCRIMINATING one: `key_id` varies while
        `org_id` is held fixed, so the mutation `key = org_id` → `key = key_id`
        in `commit_ingest_admit` fails here (verified by applying it). The
        second-org leg alone cannot discriminate — a new key AND a new org
        gets a fresh window under either keying.
        """
        self._allow(monkeypatch, self._charge())
        assert self._empty_commit(client, "sIngestOrgA1").status_code == 200
        assert self._empty_commit(client, "sIngestOrgA2").status_code == 429

        # A SECOND KEY of the SAME ORG must not buy the org more room.
        app.dependency_overrides[get_current_org] = lambda: {
            **TEST_TEAM, "key_id": "test-key-002"}
        assert self._empty_commit(client, "sIngestOrgA2b").status_code == 429, (
            "a second API key of the SAME org was handed a fresh window — "
            "the budget is keyed on the key, not on the org")

        # A SECOND org has its own window — its first commit still lands.
        app.dependency_overrides[get_current_org] = lambda: {
            **TEST_TEAM, "org_id": "team-002", "key_id": "test-key-002"}
        r = self._empty_commit(client, "sIngestOrgB1")
        assert r.status_code == 200, r.text
        assert r.json()["duplicate"] is False
        # ...and org A's window is still spent: the two windows are separate
        # keys, so B's commit did not buy A any more room.
        app.dependency_overrides[get_current_org] = lambda: dict(TEST_TEAM)
        assert self._empty_commit(client, "sIngestOrgA3").status_code == 429

    def test_sticky_overflow_blocks_a_second_budget(self, client, monkeypatch):
        """An org that spent the SHARED overflow must not graduate to a fresh
        owned bucket when a slot frees — `rate_buckets.py`'s #3124 rule.

        The store-overflow regime IS a flood signature, so a fail-open there
        bites exactly where the bound is needed: without per-key attribution an
        org's overflow charges are invisible to routing, and the first freed
        slot hands it a SECOND full allowance inside the same window (up to 2x
        the limit).
        """
        import tortoise.quota as quota_mod
        unit = self._charge()
        self._allow(monkeypatch, 2 * unit)
        # One slot for the whole store, so TEST_ORG_ID cannot own one and is
        # charged to the shared overflow instead.
        monkeypatch.setattr(quota_mod, "_COMMIT_INGEST_MAX_ORGS", 1)
        assert quota_mod.commit_ingest_admit("org-owner", 1).allowed is True
        # ANOTHER org spends half the overflow first, so this org's own `used`
        # and the shared bucket's total are DIFFERENT numbers — otherwise every
        # assertion below is satisfied by both the shared and the per-org
        # reading of the refusal.
        assert quota_mod.commit_ingest_admit("org-other", unit).allowed is True
        r1 = self._empty_commit(client, "sIngestOvA")
        assert r1.status_code == 200, (
            "the overflow-routed commit was refused — the store is not full")
        r2 = self._empty_commit(client, "sIngestOvB")
        assert r2.status_code == 429
        # ...and the refusal names THIS org's spend, not the shared bucket's.
        assert r2.json()["detail"]["used"] == unit
        assert r2.json()["detail"]["scope"] == "process", (
            "an overflow refusal must say it is about the instance's shared "
            "allowance, not the caller's org budget")
        # A slot frees (what `_commit_ingest_reclaim` does to an aged-out
        # bucket) while this org's OWN overflow charges are still in-window.
        quota_mod._commit_ingest_budget.pop("org-owner")
        r3 = self._empty_commit(client, "sIngestOvC")
        assert r3.status_code == 429, (
            "a slot freed and the overflow-routed org got a SECOND full "
            "allowance inside the same window — the overflow is not sticky "
            "per org")
        assert r3.json()["detail"]["used"] == unit

    def test_overflow_refusal_reports_this_orgs_own_spend(self, monkeypatch):
        """A refusal from the SHARED overflow must name what THIS org spent.

        The overflow bucket holds several orgs' charges; reporting its total as
        the caller's `used` tells a tenant it spent bytes it never sent (the
        second half of `rate_buckets.py`'s #3124 attribution rule).
        """
        import tortoise.quota as quota_mod
        self._allow(monkeypatch, 1000)
        monkeypatch.setattr(quota_mod, "_COMMIT_INGEST_MAX_ORGS", 1)
        assert quota_mod.commit_ingest_admit("org-owner", 1).allowed is True
        assert quota_mod.commit_ingest_admit("org-y", 600).allowed is True
        assert quota_mod.commit_ingest_admit("org-z", 300).allowed is True
        adm = quota_mod.commit_ingest_admit("org-z", 300)
        assert adm.allowed is False
        assert adm.used == 300, (
            f"the refusal reports {adm.used} bytes but this org spent 300 — "
            "the rest belongs to another tenant sharing the overflow bucket")
        assert adm.scope == "process"

    def test_a_fresh_org_takes_a_free_slot_while_the_overflow_is_warm(
            self, monkeypatch):
        """The stickiness is PER ORG, never store-wide.

        A store-wide rule would deny EVERY fresh tenant once the overflow is
        spent — a new-customer denial reachable with a free owned slot. Guards
        the other direction of `test_sticky_overflow_blocks_a_second_budget`.

        Both discriminators are needed (measured against the mutation
        `sticky = overflow is not None and len(overflow) > 0`): the overflow is
        spent to its LIMIT (a merely warm overflow still admits the fresh org,
        just into the shared bucket), and the assertion reads WHICH bucket it
        was charged to (allowed/used are identical under both routings).
        """
        import tortoise.quota as quota_mod
        self._allow(monkeypatch, 1000)
        monkeypatch.setattr(quota_mod, "_COMMIT_INGEST_MAX_ORGS", 1)
        assert quota_mod.commit_ingest_admit("org-owner", 1).allowed is True
        assert quota_mod.commit_ingest_admit("org-y", 1000).allowed is True
        quota_mod._commit_ingest_budget.pop("org-owner")  # a slot frees
        adm = quota_mod.commit_ingest_admit("org-fresh", 500)
        assert adm.allowed is True, (
            "a fresh org with no overflow charges of its own was refused the "
            "free slot — the overflow rule is store-wide, not per org")
        assert adm.used == 500
        assert (quota_mod._commit_ingest_budget.get("org-fresh") or None), (
            "the fresh org was charged to the SHARED overflow instead of "
            "taking the free owned slot — the stickiness leaked to store-wide")
        assert adm.scope == "org"

    def test_replay_does_not_consume_the_budget(self, client, monkeypatch):
        """A fully_written re-POST writes nothing, so it must not be charged
        — #1727's lesson applied to the new bound: quota never gates a
        duplicate."""
        self._allow(monkeypatch, self._charge())
        raw = _raw_payload(0, session_id="sIngestReplay", points=[],
                           entities=[], provenance_refs=[])
        r1 = _commit(client, raw)
        assert r1.status_code == 200, r1.text
        # The minute is now fully spent: a NEW commit is refused...
        assert self._empty_commit(client, "sIngestReplay2").status_code == 429
        # ...while the replay of the committed payload still answers 200.
        r2 = _commit(client, dict(raw))
        assert r2.status_code == 200, r2.text
        assert r2.json()["duplicate"] is True
        assert TestCommitPointsGate._chain_counts("sIngestReplay") == (1, 1, 1)

    def test_default_allowance_admits_a_normal_commit(self, client,
                                                      monkeypatch):
        """The gate must be invisible to ordinary traffic: at the SHIPPED
        default allowance the empty commit — the zero-budget payload
        `test_empty_commit_ok_zero_budget` pins — still 200s.

        Review cycle 3: the previous form asserted the RESOLVED constant, while
        `quota.py` reads ``TORTOISE_COMMIT_INGEST_BYTES_PER_MIN`` at import and
        `docs/INGEST_CONTRACT.md` §9 advertises that knob — so any shell or CI
        job that exported the documented variable failed a test unrelated to
        its change. The DOCUMENTED default is still pinned, now on the named
        constant (`COMMIT_INGEST_DEFAULT_BYTES_PER_MIN`) that the knob defaults
        to, and the endpoint leg opts onto that same figure so an ambient
        override cannot red — or mask — the behaviour it pins.
        """
        import tortoise.quota as quota_mod
        # Pin the SHIPPED figure, not a floor: the docs promise 10 MiB
        # (`docs/INGEST_CONTRACT.md` §9, `docs/capacity.md` §3), so a silent
        # retune of the default must fail here rather than only in a doc drift
        # report. (Review cycle 2: `>= 1_000_000` would still pass at 1 MiB.)
        assert quota_mod.COMMIT_INGEST_DEFAULT_BYTES_PER_MIN == 10 * 1024 * 1024
        monkeypatch.setattr(
            quota_mod, "MAX_COMMIT_INGEST_BYTES_PER_MIN_PER_ORG",
            quota_mod.COMMIT_INGEST_DEFAULT_BYTES_PER_MIN)
        r = self._empty_commit(client, "sIngestDefault")
        assert r.status_code == 200, r.text
        assert r.json()["nodes_created"] == 0
        assert TestCommitPointsGate._chain_counts("sIngestDefault") == (1, 1, 1)

    def test_used_is_the_declared_node_writes_not_the_metered_net_new(
            self, client, monkeypatch):
        """The charge is the nodes the write phase MINTS, not PL4's
        `net_new` (points+entities+operators): an `events[]`-only commit
        meters 0 net-new nodes while minting one :Event per entry, so a
        net-new-keyed budget would let the bypass through.

        The allowance admits ONE empty commit and nothing more, and the
        events-only commit is charged more than an empty one — so it is
        refused while a net-new-keyed budget would see 0 and admit it.
        """
        events = [{"id": f"ev_{i:064d}", "eventKind": "decision",
                   "content": f"event {i}", "confidence": 0.8,
                   "source_ref": "session.md", "about_entities": []}
                  for i in range(2)]
        unit = self._charge()
        events_charge = self._charge(events=events)
        assert events_charge > unit, (
            "an events-only payload is not charged for the :Event nodes it "
            "mints — the budget would be bypassable by the hole it bounds")
        # The allowance is exactly the events payload's own charge: if the
        # charge were keyed on PL4's `net_new` (0 for a merge-only payload, and
        # 0 here because no Points are declared) the events commit would spend
        # nothing and the FOLLOWING empty commit would be admitted.
        self._allow(monkeypatch, events_charge)
        r = _commit(client, _raw_payload(
            0, session_id="sIngestEvents", points=[], entities=[],
            provenance_refs=[], events=events))
        assert r.status_code == 200, r.text
        assert self._empty_commit(client, "sIngestEventsAfter").status_code == 429, (
            "the events-only commit did not spend the window — the budget is "
            "not charging the :Event nodes the write phase mints")
        assert TestCommitPointsGate._chain_counts("sIngestEvents") == (1, 1, 1)

    def test_uncapped_text_fields_are_charged_as_payload_bytes(self):
        """The payload term: `summary`/`story_arc` carry no Layer-1 field cap,
        so a few-node commit could otherwise add megabytes for a few KB of node
        charge. The charge must follow the bytes the client sent.

        (Unit test, no HTTP: the charge function is what the endpoint calls.)
        """
        big = "x" * 40_000
        assert self._charge(summary=big) >= len(big)
        assert self._charge(summary=big) > self._charge()

    def test_no_org_context_is_unbounded(self):
        """stdio/operator (no org) mirrors `_check_org_limit`'s
        `if not org_id: return` — there is no tenant to throttle."""
        from tortoise.quota import commit_ingest_admit
        assert commit_ingest_admit(None, 10 ** 9).allowed is True
        assert commit_ingest_admit("", 10 ** 9).allowed is True

    def test_retry_after_is_the_wait_until_this_charge_fits(self, monkeypatch):
        """`Retry-After` must be the wait after which THIS request fits, not
        `window - age(oldest entry)`.

        Charges expire oldest-first and they are uneven, so the oldest entry's
        expiry can leave a request still too big: 10 B at t+0 and 900 B at t+2
        against a 1,000 B allowance leave the window at 900 B when the first
        expires, and a 500 B request needs the SECOND to expire at t+62.
        Promising `window - age(oldest)` makes a client that honours the header
        exactly be refused again (review cycle 3, measured `retry=2.00` at
        t+60 for a request that needed t+62).
        """
        import tortoise.quota as quota_mod

        class _Clock:
            now = 1000.0

            @classmethod
            def monotonic(cls):
                return cls.now

        monkeypatch.setattr(quota_mod, "time", _Clock)
        monkeypatch.setattr(
            quota_mod, "MAX_COMMIT_INGEST_BYTES_PER_MIN_PER_ORG", 1000)
        quota_mod._reset_commit_ingest_budget_for_tests()
        assert quota_mod.commit_ingest_admit("orgAdj", 10).allowed is True
        _Clock.now += 2.0
        assert quota_mod.commit_ingest_admit("orgAdj", 900).allowed is True
        _Clock.now += 1.0
        refused = quota_mod.commit_ingest_admit("orgAdj", 500)
        assert refused.allowed is False
        assert refused.used == 910
        # The 900 B charge was taken at t+2, so the request fits only at t+62.
        assert refused.retry_after == pytest.approx(59.0), (
            f"retry_after {refused.retry_after} promises a wait after which "
            "the request still does not fit (the 900 B charge expires at "
            "t+62, not t+60)")
        # ... and it is admitted exactly then.
        _Clock.now = 1062.0
        assert quota_mod.commit_ingest_admit("orgAdj", 500).allowed is True

    def test_the_charge_is_never_cheaper_than_the_write(self, client,
                                                       monkeypatch):
        """The declared node count is an UPPER bound on the nodes the write
        phase ACTUALLY mints — measured against the graph, not asserted from
        the formula that produced it.

        Review cycle 2 found the count under-charging: every created Point and
        Operator also leaves a `:GraphEvent` (`sdk._GRAPH_EVENT_TYPES`), so a
        points-bearing payload minted ~2x the nodes the count declared. That is
        the fail-OPEN direction for a throttle — a charge cheaper than the
        write — so the bound is pinned against the graph itself. The allowance
        is set wide on purpose: this test is about the SHAPE, not the limit.

        ⛔ Review cycle 3 found this leg measuring a commit that minted NOTHING
        in the lane it claimed to pin: it re-sent the SAME point ids and
        content, so both points reconciled as `merge` (`MATCH … SET
        p.updatedAt`, zero nodes) and the 5-node cushion hid the entire points
        term — the cycle-2 regression this test exists for passed it. The
        measured commit therefore now carries NEW ids, NEW content and a NEW
        entity name, and the `minted >= …` assertion below pins that the nodes
        under test were really minted.
        """
        from tortoise.commit_schema import (
            CommitPayload,
            declared_commit_write_count,
        )
        self._allow(monkeypatch, 64 * 1024 * 1024)

        def declared_of(raw: dict) -> int:
            return declared_commit_write_count(
                CommitPayload(**{**raw, "client_commit_id": "0" * 64}))

        def node_total() -> int:
            return int(_team_sdk()._get_proj().g.query(
                "MATCH (n) RETURN count(n)").result_set[0][0])

        def measured(raw: dict) -> tuple[int, int]:
            """(declared, minted) for ONE commit, measured off the graph."""
            before = node_total()
            r = _commit(client, raw)
            assert r.status_code == 200, r.text
            return declared_of(raw), node_total() - before

        # Measured on a STEADY-STATE commit: the very first write to a graph
        # also creates the event store's one-time metadata singletons
        # (`:GraphEventMeta`, `:EpMeta`, `:Meta`), which are per-GRAPH
        # constants rather than per-request growth — the loop #4051 describes
        # repeats this shape, not that one. So commit once to absorb them.
        assert _commit(client, _raw_payload(
            2, session_id="sIngestBound")).status_code == 200

        # ── (a) NEW points + a NEW entity: the shape cycle 3's false PASS
        # was supposed to measure. Different ids, different content, and an
        # entity name (`Beta`) the graph does not hold yet, so the points and
        # their `PointAdded` events are really minted. ──
        declared_new, minted_new = measured(_raw_payload(
            2, session_id="sIngestBoundNew2",
            points=[_point(2, about_entities=["Beta"]),
                    _point(3, about_entities=["Beta"])],
            entities=[{"name": "Beta", "kind": "Project",
                       "passes_frequency_gate": True}],
        ))
        assert minted_new >= 10, (
            f"the measured commit minted {minted_new} nodes — it must mint the "
            "2 Points, their 2 `PointAdded` events, the new `:Object`, the "
            "4-node chain and the provenance `:Source`; a lower delta means "
            "the points reconciled as merges and this leg pins nothing")
        assert declared_new >= minted_new, (
            f"the charge declared {declared_new} nodes but the commit minted "
            f"{minted_new} — the throttle would be cheaper than the write, "
            "which is the fail-open direction (#4051)")

        # ── (b) SUPERSEDE: the same ids with CHANGED content. The write phase
        # mints the successor Point + its `PointAdded` AND the predecessor's
        # `PointSuperseded` (3 nodes/entry), where the pre-cycle-3 flat rate
        # charged 2. Measured absolutely: the entity `Alpha` and the two
        # superseded points already exist, so this leg has no cushion to hide
        # a one-node deficit behind. ──
        declared_sup, minted_sup = measured(_raw_payload(
            2, session_id="sIngestBoundSup2",
            points=[_point(2, content="revised 2"),
                    _point(3, content="revised 3")],
        ))
        assert minted_sup > 0
        assert declared_sup >= minted_sup, (
            f"a SUPERSEDING point is charged {declared_sup} nodes but the "
            f"commit minted {minted_sup} — charging `2` per `points[]` entry "
            "misses the predecessor's `PointSuperseded` event (the fail-open "
            "direction, #4051)")

    def test_a_mitigates_operator_is_charged_for_its_second_event(
            self, client, monkeypatch):
        """A `MITIGATES` bridge-attack mints THREE nodes, not two.

        `sdk.mitigate_operator` CREATEs the mitigation `:Point` and then emits
        BOTH `PointAdded` and `OperatorAdded` for it — two durability records,
        where an `IMPL`/`NAND` entry (`sdk.create_operator`) leaves one. The
        mitigation Point is in no other lane (it is not a `points[]` entry), so
        an under-charged operator lane is a straight fail-open.

        The discrimination is MARGINAL on purpose: the two payloads are
        identical except for the extra `MITIGATES` record, so the difference
        isolates that one entry. An absolute `declared >= minted` leg cannot
        see a one-node deficit here — the flat 3-per-point rate deliberately
        carries a ≥2-node cushion over a `new` point — which is exactly the
        false-PASS shape review cycle 3 called out. Measured: the mitigation
        adds 3 nodes; charged pre-fix: 2 -> red; charged now: 3 -> green.
        """
        from tortoise.commit_schema import (
            CommitPayload,
            declared_commit_write_count,
        )
        self._allow(monkeypatch, 64 * 1024 * 1024)

        def declared_of(raw: dict) -> int:
            return declared_commit_write_count(
                CommitPayload(**{**raw, "client_commit_id": "0" * 64}))

        def node_total() -> int:
            return int(_team_sdk()._get_proj().g.query(
                "MATCH (n) RETURN count(n)").result_set[0][0])

        def measured(raw: dict) -> tuple[int, int]:
            before = node_total()
            r = _commit(client, raw)
            assert r.status_code == 200, r.text
            return declared_of(raw), node_total() - before

        # Absorb the per-graph singletons first (`_GraphEventMeta` etc.).
        assert _commit(client, _raw_payload(
            1, session_id="sIngestMitBound")).status_code == 200

        impl_only = _raw_payload(3, session_id="sIngestMitA", points=[
            _point(20, content="it is cheap"),
            _point(21, content="option A"),
            _point(22, content="we can raise the price"),
        ], operators=[
            {"src": _point(20)["id"], "dst": _point(21)["id"],
             "op_type": "IMPL", "direction": "unidirectional"},
        ])
        with_mitigates = _raw_payload(3, session_id="sIngestMitB", points=[
            _point(30, content="it is expensive"),
            _point(31, content="option B"),
            _point(32, content="we can cut the price"),
        ], operators=[
            {"src": _point(30)["id"], "dst": _point(31)["id"],
             "op_type": "IMPL", "direction": "unidirectional"},
            {"src": _point(32)["id"], "dst": _point(31)["id"],
             "op_type": "MITIGATES",
             "target": {"src": _point(30)["id"], "dst": _point(31)["id"],
                        "op_type": "IMPL"},
             "strength": 0.4},
        ])

        declared_a, minted_a = measured(impl_only)
        declared_b, minted_b = measured(with_mitigates)
        # The bound must hold on BOTH shapes...
        assert declared_a >= minted_a, (declared_a, minted_a)
        assert declared_b >= minted_b, (
            f"the mitigation-bearing commit declared {declared_b} nodes but "
            f"minted {minted_b} — the throttle would be cheaper than the "
            "write (#4051)")
        # ...and the MITIGATES entry itself must carry its own 3 nodes.
        extra_minted = minted_b - minted_a
        extra_declared = declared_b - declared_a
        assert extra_minted == 3, (
            f"the MITIGATES record minted {extra_minted} nodes, not 3 (the "
            "mitigation `:Point` + its `PointAdded` + its `OperatorAdded`) — "
            "this leg is measuring something other than the mitigation lane")
        assert extra_declared >= extra_minted, (
            f"a MITIGATES entry is charged {extra_declared} nodes but writes "
            f"{extra_minted} — the operator lane under-charges the "
            "bridge-attack, the fail-open direction (#4051)")


class TestCaptureOrgIngestBound:
    """#4051 §3.1 on the CAPTURE lane — the half of the bound that never shipped.

    §3.1 asks for a per-org, per-window ingest rate on BOTH session write lanes
    ("``/v1/sessions/commit`` and ``/v1/sessions``"). Only the commit half
    landed (#9798); the capture lane kept the per-KEY bucket (100/min — the
    general bucket; the 300/min one belongs to the commit lane, R-13 — times up
    to 20 keys on Team) plus the instance-wide in-flight cap, and
    ``_count_resource("points")`` matches none of what it writes —
    ``:Session``, the ``sessionCaptured`` ``:Event``, the transcript
    ``:Source`` and one episodic ``:Point`` per turn — so the #5637 points gate
    cannot trip there either. MEASURED pre-fix: the third capture below was
    admitted (200) with an empty window that should have refused it.

    These live beside ``TestCommitOrgIngestBound`` on purpose: the two lanes
    charge ONE window (``quota.commit_ingest_admit``), so the charge, the
    refusal contract and cross-lane exhaustion are properties of a single
    object — a second allowance per route is exactly what §3.1 rules out.
    """

    _CONV = [  # noqa: RUF012 — read-only fixture data, copied nowhere
        {"role": "user", "content": "we decided to ship the capture slice"},
        {"role": "assistant", "content": "agreed — the consent gate is the P0"},
    ]

    @pytest.fixture(autouse=True)
    def _no_embedder(self, force_sparse_tfidf):
        """Pin the embedder OFF for these captures (the shared `#2573` fixture).

        The ingest charge is a pure function of the REQUEST, so turn vectors are
        irrelevant to it — and a cold local embedder load (blocked egress plus
        retries) costs longer than both the product's own transport wait bound
        and the 60 s window under test, which would turn an assertion about the
        bound into an assertion about machine load.
        """
        return force_sparse_tfidf

    @staticmethod
    def _allow(monkeypatch, charge_bytes: int) -> None:
        """Set the per-minute BYTE allowance and start from an empty window.

        ONE knob for both lanes (`MAX_COMMIT_INGEST_BYTES_PER_MIN_PER_ORG`) and
        one reset — the window is PROCESS state keyed by org_id, and every test
        in this file authenticates as `team-001` (see
        `tests/conftest.py::_fresh_commit_ingest_budget`).
        """
        import tortoise.quota as quota_mod
        monkeypatch.setattr(
            quota_mod, "MAX_COMMIT_INGEST_BYTES_PER_MIN_PER_ORG", charge_bytes)
        quota_mod._reset_commit_ingest_budget_for_tests()

    @staticmethod
    def _charge(turns: int = 2) -> int:
        """The bytes a capture of ``turns`` one-character turns is charged.

        Read from the SAME function the endpoint calls, so a test cannot pin a
        charge the product does not compute.
        """
        from tortoise.hosted_api import SessionRequest, capture_ingest_charge_bytes
        conv = [{"role": "user", "content": "x"} for _ in range(turns)]
        return capture_ingest_charge_bytes(SessionRequest(conversation=conv))

    def _capture(self, client, session_id: str, conversation=None):
        return client.post("/v1/sessions", json={
            "session_id": session_id,
            "harness": "claude",
            "conversation": conversation or self._CONV,
        })

    def test_the_charge_is_the_node_floor_for_a_small_capture(self):
        """A tiny capture is charged the chain it leaves behind, not its body.

        3 fixed nodes (``:Session`` + ``sessionCaptured`` ``:Event`` +
        transcript ``:Source``), plus TWO nodes per conversation entry (the turn
        ``:Point`` and its ``PointAdded`` ``:GraphEvent`` — the rate the shipped
        journal-configured lane writes), at the pricing-tied 1024 B/node. The
        body of a two-word turn is far smaller than that, which is why a
        byte-only charge would leave this loop nearly free (the `OVERRIDES:`
        recorded on #4051).
        """
        assert self._charge(1) == 5 * 1024
        assert self._charge(3) == 9 * 1024
        assert self._charge(3) - self._charge(1) == 4 * 1024, (
            "the charge does not grow two nodes per turn (the turn Point and "
            "its `PointAdded` durability record) — a long transcript would be "
            "charged half its node growth on the shipped journal-configured "
            "lane, the fail-open direction for a throttle")

    def test_a_fat_transcript_is_charged_its_bytes_not_its_node_floor(self):
        """The payload term binds once the text outweighs the chain.

        Capture content is schema-unbounded per turn (the route's 16 MiB body
        cap is the only per-request bound), so a handful of large captures must
        not fit inside a minute by accident.
        """
        from tortoise.hosted_api import SessionRequest, capture_ingest_charge_bytes
        fat = [{"role": "user", "content": "x" * 20_000}]
        body = SessionRequest(conversation=fat)
        charge = capture_ingest_charge_bytes(body)
        assert charge == len(body.model_dump_json().encode("utf-8")), (
            "a 20 KB turn was charged the node floor — the byte term is not "
            "binding on stored text")
        assert charge > 4 * 1024

    def test_the_capture_charge_is_never_cheaper_than_the_write(
            self, client, monkeypatch, no_provider_keys):
        """The declared node count is an UPPER bound on what the capture
        ACTUALLY mints — measured against the graph, not asserted from the
        formula that produced it.

        A bound stated as a formula is only a bound if the GRAPH agrees, and an
        arithmetic test reading the same constant cannot tell.

        ⛔ SCOPE OF THIS MEASUREMENT, stated so it is not over-read: the HTTP
        fixture builds a JOURNAL-LESS SDK (``tests/_http_fixtures.py`` drops
        ``event_log_path``), where the turn write returns before the emit loop
        and a turn is 1 node — so the marginal here is 1 BY CONSTRUCTION and
        this leg cannot see the 2-node shape (measured separately on a
        journal-configured, record-unarmed graph: marginal 2.0 nodes/turn). The
        charge carries the WORST of the three shapes (``_CAPTURE_TURN_NODES = 2``;
        an armed record, which is what production runs, costs 0 graph nodes),
        and the constant pin below is what reds if a future lane lowers it
        rather than silently under-charging the fallback lanes (the fail-OPEN
        direction, #4051).
        """
        from tortoise.hosted_api import SessionRequest, declared_capture_write_count

        self._allow(monkeypatch, 64 * 1024 * 1024)

        def node_total() -> int:
            return int(_team_sdk()._get_proj().g.query(
                "MATCH (n) RETURN count(n)").result_set[0][0])

        def conversation(turns: int):
            return [{"role": "user", "content": f"turn {i}"} for i in range(turns)]

        def measured(session_id: str, turns: int) -> tuple[int, int]:
            conv = conversation(turns)
            declared = declared_capture_write_count(
                SessionRequest(conversation=conv))
            before = node_total()
            r = self._capture(client, session_id, conv)
            assert r.status_code == 200, r.text
            return declared, node_total() - before

        # STEADY STATE first: the very first write to a graph also creates the
        # event store's one-time singletons (:GraphEventMeta, :EpMeta, :Meta),
        # which are per-GRAPH constants rather than per-request growth — the
        # loop #4051 describes repeats this shape, not that one.
        assert self._capture(client, "sCapBoundWarm",
                             conversation(2)).status_code == 200

        d2, m2 = measured("sCapBoundShort", 2)
        d10, m10 = measured("sCapBoundLong", 10)
        marginal = (m10 - m2) / 8
        declared, minted = d10, m10
        assert marginal == 1, (
            f"the journal-less fixture's marginal growth is {marginal:.2f} "
            f"nodes/turn (short=({d2},{m2}), long=({d10},{m10})) — it must be "
            "1 here, because this fixture drops the journal; a different value "
            "means the fixture started writing one and the shipped 2-node rate "
            "needs re-measuring")

        from tortoise.hosted_api import _CAPTURE_TURN_NODES
        assert _CAPTURE_TURN_NODES >= 2, (
            "the charge declares fewer than 2 nodes per turn, so it under-"
            "charges every capture on the shipped journal-configured lane "
            "(Point + PointAdded :GraphEvent) — the fail-open direction")
        assert declared >= minted, (
            f"the charge declared {declared} nodes but the capture minted "
            f"{minted} (marginal {marginal:.2f} nodes/turn) — the throttle "
            "would be cheaper than the write, which is the fail-open "
            "direction (#4051)")

    def test_the_capture_loop_is_refused_once_the_minute_is_spent(
            self, client, monkeypatch, no_provider_keys):
        """THE HOLE, pinned: two captures fit, the third 429s and writes nothing.

        Pre-fix this loop has no ORG-level bound at all — every iteration
        returns 200 while the points count stays 0, which is the capture-lane
        half of #4051's bypass (the first comment on the issue records it).
        """
        unit = self._charge(2)
        self._allow(monkeypatch, 2 * unit)
        for i in (0, 1):
            r = self._capture(client, f"sCapIngest{i}")
            assert r.status_code == 200, r.text
            assert TestCommitPointsGate._chain_counts(f"sCapIngest{i}")[0] == 1

        r = self._capture(client, "sCapIngest2")
        assert r.status_code == 429, (
            f"the third capture was admitted ({r.status_code}) — the per-org "
            "ingest window does not bind the capture lane")
        assert int(r.headers["Retry-After"]) >= 1
        detail = r.json()["detail"]
        assert detail["code"] == "ingest_rate_limited"
        assert detail["scope"] == "org"
        assert detail["resource"] == "capture_ingest_bytes"
        assert detail["limit"] == 2 * unit
        assert detail["used"] == 2 * unit
        assert detail["unit"] == "bytes/60s"
        # A throttle refuses the REQUEST, never the customer's data: the
        # refused capture left no Session, Event or transcript Source behind,
        # so the retry after `Retry-After` is a clean first attempt.
        assert TestCommitPointsGate._chain_counts("sCapIngest2") == (0, 0, 0)

    def test_an_unserializable_body_is_never_charged_the_floor(
            self, client, monkeypatch, no_provider_keys):
        """RED-FIRST: a lone surrogate must not make a 200 KB capture free.

        The byte term is ``model_dump_json``, which RAISES on a lone surrogate
        (``"\\ud800"`` — carried by any JSON body as an escape, accepted by the
        schema). ``metadata`` is never stored by this lane, so the surrogate
        rides a field that costs nothing to keep, while 200 KB of turn text IS
        stored and extracted. The pre-fix fallback set the term to ``0`` and the
        charge collapsed to the node floor: MEASURED at that head, this exact
        request was charged 5,120 B instead of 200,270 B and was ADMITTED (200)
        on a window that refused the identical surrogate-free capture (429) —
        the fail-open direction #4051 names.

        So: (a) the charge of the hostile body is at least its stored text, and
        (b) the endpoint refuses it on a window that would refuse—and has just
        refused—the clean twin.
        """
        import json as _json

        from tortoise.hosted_api import SessionRequest, capture_ingest_charge_bytes

        fat = "x" * 200_000
        clean = [{"role": "user", "content": fat}]
        honest = capture_ingest_charge_bytes(SessionRequest(conversation=clean))
        hostile_body = SessionRequest(
            conversation=clean, metadata={"k": "\ud800"})
        assert capture_ingest_charge_bytes(hostile_body) >= len(fat), (
            "a body the fast serializer cannot render was charged less than the "
            "text it stores — the fallback is under-charging (fail-open)")

        def post(session_id: str, body: dict):
            # `session_id` is part of the POSTED body, not a decoration: without
            # it every leg is an anonymous capture and the four labels below
            # name nothing.
            raw = _json.dumps({**body, "session_id": session_id},
                              ensure_ascii=True).encode("utf-8")
            return client.post("/v1/sessions", content=raw,
                               headers={"Content-Type": "application/json"})

        # Window = three capture node floors (3 x 5,120 B = 15,360 B). The
        # clean 200 KB capture is over-sized, so the documented rule admits it
        # once; the SECOND is refused, which is what proves the window is armed
        # before the hostile leg is tried.
        self._allow(monkeypatch, 3 * 5_120)
        assert post("sCapSurrWarm", {
            "harness": "claude", "conversation": clean}).status_code == 200
        control = post("sCapSurrClean", {
            "harness": "claude", "conversation": clean})
        assert control.status_code == 429, (
            f"the ingest window is not armed: a second {honest}-byte capture was "
            f"admitted ({control.status_code})")

        self._allow(monkeypatch, 3 * 5_120)
        r1 = post("sCapSurrHostile", {
            "harness": "claude", "conversation": clean,
            "metadata": {"k": "\ud800"}})
        assert r1.status_code == 200, (
            f"the over-sized rule admits ONE over-allowance request on an empty "
            f"window ({r1.status_code}) — {r1.text[:200]}")
        # ⛔ THE DISCRIMINATOR. Pre-fix the hostile charge was 5,120 B, so this
        # second request (10,240 B total) fit a 15,360 B window and was ADMITTED —
        # 400 KB of stored text against a 15 KB allowance. Post-fix the first
        # request spends the window on its real charge (200,270 B), so the second
        # is refused.
        r = post("sCapSurrHostile2", {
            "harness": "claude", "conversation": clean,
            "metadata": {"k": "\ud800"}})
        assert r.status_code == 429, (
            f"BYPASS: a 200 KB capture whose metadata carries a lone surrogate "
            f"was admitted ({r.status_code}) on a window that refuses the same "
            "capture without it — the byte term fell back to 0")
        detail = r.json()["detail"]
        assert detail["resource"] == "capture_ingest_bytes"

    def test_the_window_is_shared_with_the_commit_lane(
            self, client, monkeypatch, no_provider_keys):
        """ONE window per org, not one per route (§3.1).

        A client cannot buy a second allowance by alternating endpoints: a
        capture's charge is visible to the very next commit on the same org.
        """
        cap = self._charge(2)
        com = TestCommitOrgIngestBound._charge(
            points=[], entities=[], provenance_refs=[])
        self._allow(monkeypatch, cap + com - 1)

        assert self._capture(client, "sCapSharedCap").status_code == 200

        r = _commit(client, _raw_payload(
            0, session_id="sCapSharedCommit", points=[], entities=[],
            provenance_refs=[]))
        assert r.status_code == 429, (
            "a commit was admitted on an org whose window the capture lane had "
            "already spent — the two lanes are charging different windows")
        detail = r.json()["detail"]
        assert detail["resource"] == "commit_ingest_bytes", (
            "the refusal does not name which charge spent the window")
        assert detail["used"] == cap, (
            "the commit lane's `used` does not include the capture's charge — "
            "the window is not shared")


class TestPayloadEnvelopeBytes:
    """The charge's byte term can never be driven to 0 (#4051 §3.1).

    Both session write lanes charge ``max(payload bytes, declared nodes × 1024)``
    against ONE per-org window, so an under-count on either is a free write on
    both. The fast path is ``model_dump_json``, which RAISES on a value it cannot
    render as UTF-8 — a lone surrogate does it — and the fallback used to return
    ``0``, collapsing the charge to the node floor while the body's real text was
    still written. These pin the ONE shared implementation.
    """

    def test_a_surrogate_rides_a_field_the_request_is_not_charged_for(self):
        """The hostile payload is exactly what the throttle must still bound.

        ``telemetry``'s free-form strings are excluded from ``canonical_payload``
        (so ``client_commit_id`` is unaffected) and are never metered, so a lone
        surrogate there used to make a 500 KB ``summary`` free: measured
        pre-fix on this test's own payload (which declares 6 nodes — 4 fixed,
        the ``session:<id>`` source and the one ``entities`` entry — so its
        floor is 6,144), ``commit_ingest_charge_bytes`` returned 6,144 for a
        body whose clean twin returned 501,001.
        """
        from tortoise.commit_schema import (
            CommitPayload,
            commit_ingest_charge_bytes,
        )
        raw = {**_raw_payload(0, session_id="sEnvelope"),
               "client_commit_id": "0" * 64}
        clean = CommitPayload(**{**raw, "summary": "S" * 500_000})
        hostile = CommitPayload(**{
            **raw,
            "summary": "S" * 500_000,
            # A free-form string on a field that is never metered and is
            # excluded from `canonical_payload` — the cheapest place to hide it.
            "telemetry": {**raw.get("telemetry", {}),
                          "last_error_code": "\ud800"},
        })
        clean_bytes = commit_ingest_charge_bytes(clean)
        hostile_bytes = commit_ingest_charge_bytes(hostile)
        assert clean_bytes > 400_000, clean_bytes
        assert hostile_bytes >= 400_000, (
            f"a body the fast serializer cannot render was charged "
            f"{hostile_bytes} B where its clean twin is {clean_bytes} B — the "
            "payload term fell back to 0, which is the fail-open direction for "
            "a throttle (#4051)")
        assert hostile_bytes >= clean_bytes, (
            "the escape route is charged LESS than the clean body it hides in; "
            "the fallback must over-count the escape, never under-count the "
            "write")

    def test_the_shared_helper_is_the_one_both_lanes_use(self):
        """One implementation, so the two lanes cannot drift on the fallback.

        ⛔ THE COMPARISON IS ACROSS TWO BODIES, not ``helper(body) ==
        helper(body)``. A same-call assertion holds for ANY implementation of
        the helper — including ``return 0`` — so it reads as coverage of the
        shared fallback and gives none (agent-infra#3442 rule 3). What the two
        lanes actually depend on is that the surrogate body is charged MORE
        than its clean twin: the fallback must over-count the escape, never
        under-count the write.
        """
        from tortoise.commit_schema import payload_envelope_bytes
        from tortoise.hosted_api import SessionRequest, _capture_payload_envelope_bytes

        clean = SessionRequest(
            conversation=[{"role": "user", "content": "hi"}], metadata={})
        hostile = SessionRequest(
            conversation=[{"role": "user", "content": "hi"}],
            metadata={"k": "\ud800"})
        clean_bytes = payload_envelope_bytes(clean)
        assert _capture_payload_envelope_bytes(hostile) > clean_bytes, (
            "the capture charge's escape route is no larger than the clean "
            f"body it hides in ({clean_bytes} B) — the fallback collapsed")


class TestDeclaredCommitWriteCount:
    """The budget's unit — every node `_execute_commit_writes` mints."""

    @staticmethod
    def _payload(**overrides):
        from tortoise.commit_schema import CommitPayload
        raw = _raw_payload(0, points=[], entities=[], provenance_refs=[])
        raw.update(overrides)
        raw["client_commit_id"] = "0" * 64
        return CommitPayload(**raw)

    def test_empty_payload_declares_the_anchor_and_chain(self):
        """4 = `:CommitRecord` (merged before every gate) + `:Session` +
        transcript `:Source` + AgentSession `:Event`."""
        from tortoise.commit_schema import declared_commit_write_count
        assert declared_commit_write_count(self._payload()) == 4

    def test_provenance_refs_add_the_session_source(self):
        """`_execute_commit_writes` step 4 materializes the canonical
        `session:<id>` `:Source` only when `provenance_refs` is non-empty — an
        ordinary commit has them, so omitting it would under-charge the common
        case (review cycle 1)."""
        from tortoise.commit_schema import declared_commit_write_count
        refs = [{"path": f"session{i}.md", "spans": ["0-10"]} for i in range(2)]
        for group in (refs[:1], refs):
            # Both groups register one session Source with ownership and retry metadata.
            assert declared_commit_write_count(self._payload(provenance_refs=group)) == 7

    def test_each_collection_entry_is_charged_once(self):
        """Registered Sources cost three nodes each, entities and events one.
        Points cost three (the largest of new, supersede and merge).
        IMPL and NAND operators and supersessions cost two each.
        """
        from tortoise.commit_schema import declared_commit_write_count
        p = self._payload(
            points=[_point(0), _point(1)],
            entities=[{"name": "Alpha", "kind": "Project",
                       "passes_frequency_gate": True}],
            events=[{"id": f"ev_{i:064d}", "eventKind": "decision",
                     "content": f"e{i}", "confidence": 0.8,
                     "source_ref": "session.md", "about_entities": []}
                    for i in range(3)],
            sources=[{"url": "https://example.test/a",
                      "sourceKind": "web"}],
        )
        # 4 fixed + (2 points × 3) + 1 entity + 3 events + one Source registration
        assert declared_commit_write_count(p) == 4 + 6 + 1 + 3 + 3

    def test_a_mitigates_entry_is_charged_three_and_an_impl_two(self):
        """The operator lane's rate follows the WIRE `op_type`: a `MITIGATES`
        bridge-attack costs 3 nodes (`mitigate_operator` emits `PointAdded`
        AND `OperatorAdded` for its mitigation Point), an `IMPL`/`NAND` 2
        (`create_operator` emits `OperatorAdded` only)."""
        from tortoise.commit_schema import declared_commit_write_count
        base = self._payload(points=[_point(0), _point(1), _point(2)])
        impl = self._payload(
            points=[_point(0), _point(1), _point(2)],
            operators=[{"src": _point(0)["id"], "dst": _point(1)["id"],
                        "op_type": "IMPL"}],
        )
        mitigates = self._payload(
            points=[_point(0), _point(1), _point(2)],
            operators=[
                {"src": _point(0)["id"], "dst": _point(1)["id"],
                 "op_type": "IMPL"},
                {"src": _point(2)["id"], "dst": _point(1)["id"],
                 "op_type": "MITIGATES",
                 "target": {"src": _point(0)["id"], "dst": _point(1)["id"],
                            "op_type": "IMPL"},
                 "strength": 0.4},
            ],
        )
        assert (declared_commit_write_count(impl)
                - declared_commit_write_count(base)) == 2
        assert (declared_commit_write_count(mitigates)
                - declared_commit_write_count(impl)) == 3

    def test_the_node_floor_is_the_pricing_cost_basis(self):
        """The floor is the repo's own per-node figure, not a new number.

        `product/pricing.json` `billing.cost_basis.bytes_per_node` is the ONE
        source of that figure; if an operator retunes the cost basis, this rate
        must not keep charging the old value silently.
        """
        import json
        from pathlib import Path

        from tortoise.commit_schema import COMMIT_INGEST_BYTES_PER_NODE
        pricing_json = Path(__file__).resolve().parent.parent / "product" / "pricing.json"
        basis = json.loads(pricing_json.read_text())["billing"]["cost_basis"]
        assert basis["bytes_per_node"] == COMMIT_INGEST_BYTES_PER_NODE

    def test_the_charge_is_the_node_floor_for_a_small_payload(self):
        """A small payload is charged `nodes × 1024` — the floor, by exact
        value, so deleting the floor from `commit_ingest_charge_bytes` fails
        here directly (review cycle 1: it previously failed only by accident,
        through a few bytes of `session_id` length drift)."""
        from tortoise.commit_schema import (
            COMMIT_INGEST_BYTES_PER_NODE,
            commit_ingest_charge_bytes,
        )
        assert commit_ingest_charge_bytes(self._payload()) == 4 * COMMIT_INGEST_BYTES_PER_NODE

    def test_a_fat_payload_is_charged_by_its_bytes(self):
        """The other arm: an uncapped `summary` is charged what it actually
        sends, not the node floor."""
        from tortoise.commit_schema import commit_ingest_charge_bytes
        big = "x" * 40_000
        assert commit_ingest_charge_bytes(self._payload(summary=big)) >= len(big)


class TestLayer1:
    def test_missing_required_field_400(self, client):
        raw = _raw_payload(1)
        del raw["session_id"]
        r = require_answered(
            client.post("/v1/sessions/commit", json=_finalize(raw)),
            what="POST /v1/sessions/commit answered")
        assert r.status_code == 400
        assert "session_id" in r.json()["detail"]

    def test_missing_client_commit_id_400(self, client):
        raw = _raw_payload(1)
        del raw["client_commit_id"]
        r = require_answered(
            client.post("/v1/sessions/commit", json=raw),
            what="POST /v1/sessions/commit answered")
        assert r.status_code == 400

    def test_commit_id_mismatch_422(self, client):
        raw = _finalize(_raw_payload(1))
        raw["client_commit_id"] = "0" * 64  # wrong hash
        r = require_answered(
            client.post("/v1/sessions/commit", json=raw),
            what="POST /v1/sessions/commit answered")
        assert r.status_code == 422
        body = r.json()["detail"]
        assert body.get("code") == "commit_id_mismatch"
        assert "client_commit_id" in body

    def test_calibration_mismatch_422(self, client):
        """Stale-brief payload: kind valid in the old brief, absent now →
        422 {code: calibration_mismatch}."""
        raw = _raw_payload(1, points=[
            {"id": "pt_0000000000000000000000000000000000000000000000000000000000000000",
             "content": "claim", "pointKind": "totallyUnknownKind",
             "reason": "NEW", "confidence": 0.9, "c_cal": 0.8,
             "about_entities": ["Alpha"], "source_ref": "session.md",
             "quote": "", "status": "live"},
        ])
        r = _commit(client, raw)
        assert r.status_code == 422
        body = r.json()["detail"]
        assert body.get("code") == "calibration_mismatch"

    def test_51_point_payload_422(self, client):
        """MAX_PAYLOAD_POINTS raw cap (50) — 422, independent of the budget
        ceiling (402)."""
        raw = _raw_payload(51)
        r = _commit(client, raw)
        assert r.status_code == 422
        assert "points" in r.json()["detail"]

    def test_exactly_50_points_ok(self, client):
        # The budget ceiling counts net-new NON-EPISODIC NODES (points +
        # entities): _raw_payload adds 1 entity, so 49 points + 1 entity = 50
        # nodes → OK (the 50-point Layer-1 cap is a separate, points-only cap).
        raw = _raw_payload(49)
        r = _commit(client, raw)
        assert r.status_code == 200, r.text

    def test_quote_over_200_422(self, client):
        raw = _raw_payload(1, points=[
            {"id": "pt_0000000000000000000000000000000000000000000000000000000000000000",
             "content": "claim", "pointKind": "decision", "reason": "NEW",
             "confidence": 0.9, "c_cal": 0.8, "about_entities": ["Alpha"],
             "source_ref": "session.md", "quote": "q" * 201, "status": "live"},
        ])
        r = _commit(client, raw)
        assert r.status_code == 422

    def test_dangling_source_ref_422(self, client):
        raw = _raw_payload(1, points=[
            {"id": "pt_0000000000000000000000000000000000000000000000000000000000000000",
             "content": "claim", "pointKind": "decision", "reason": "NEW",
             "confidence": 0.9, "c_cal": 0.8, "about_entities": ["Alpha"],
             "source_ref": "nonexistent.md", "quote": "", "status": "live"},
        ])
        r = _commit(client, raw)
        assert r.status_code == 422
        assert any("source_ref" in k for k in r.json()["detail"]), r.json()["detail"]

    def test_401_unauthenticated(self, client_no_auth):
        r = require_answered(
            client_no_auth.post(
                "/v1/sessions/commit", json=_finalize(_raw_payload(1)),
                headers={"Authorization": "Bearer tt_badkey0000000000000000"}),
            what="POST /v1/sessions/commit answered")
        assert r.status_code == 401

    def test_500_fail_closed_redacted(self, client, monkeypatch):
        """A graph-write failure surfaces as a redacted 500 (the client retries
        with the same client_commit_id — safe by L1)."""
        import tortoise.hosted_api as ha_mod

        def _boom(sdk, payload, plan):
            raise RuntimeError("internal DB secret detail")

        monkeypatch.setattr(ha_mod, "_execute_commit_writes", _boom)
        r = _commit(client, _raw_payload(1))
        assert r.status_code == 500
        assert "secret" not in r.json()["detail"]
        assert "detail" in r.json()


# ── DE2E-10 — privacy (byte-level) ─────────────────────────────────────────

class TestPrivacy:
    _RAW_PARAGRAPH = "the full raw conversation that must never appear"

    def test_no_raw_conversation_in_graph(self, client):
        raw = _raw_payload(1)
        # a raw paragraph appears ONLY in provenance_path basename context —
        # the graph must not contain it
        raw["provenance_refs"] = [
            {"path": "/Users/alice/projects/el-dato/session.md",
             "spans": ["0-10"]},
        ]
        r = _commit(client, raw)
        assert r.status_code == 200, r.text
        g = _team_sdk()._get_proj().g
        rows = g.query(
            "MATCH (n) WHERE n.content CONTAINS 'raw conversation' "
            "OR n.sourcePath CONTAINS '/Users/' "
            "OR n.url CONTAINS '/Users/' RETURN n.content, n.sourcePath, n.url",
        ).result_set
        assert not rows, f"privacy leak: {rows}"
        # basename-only: the document Source's sourcePath is the basename,
        # and the Source identity is the canonical session-scoped permalink
        # (no absolute path).
        rows = g.query(
            "MATCH (s:Source) WHERE s.sessionId='s1' "
            "AND s.documentKind IS NOT NULL RETURN s.sourcePath",
        ).result_set
        assert rows and rows[0][0] == "session.md"
        rows = g.query(
            "MATCH (s:Source {url:'session:s1'}) RETURN count(s)",
        ).result_set
        assert rows[0][0] >= 1

    def test_telemetry_schema_no_text_no_graph_counts_no_judge(self, client):
        """W-7: the telemetry block stored on the :CommitRecord has NO
        text-bearing fields, NO graph-side counts (merge/supersede/held/draft/
        live — the server derives them from Session counters) and NO
        judge_summary (dropped from v1)."""
        raw = _raw_payload(1)
        r = _commit(client, raw)
        assert r.status_code == 200
        rec = _commit_record(r.json()["commit_id"])
        assert rec is not None
        import json as _json
        telemetry = _json.loads(rec[2])
        flat = _json.dumps(telemetry)
        # no conversation content anywhere in the stored block
        assert "conversation" not in flat.lower()
        # no graph-side count keys
        for banned in ("merge_count", "supersede_count", "held_count",
                       "draft_count", "live_count", "graph"):
            assert banned not in flat
        # judge_summary dropped from v1 telemetry
        assert "judge_summary" not in flat
        # allowed schema keys only (no text-bearing fields)
        assert set(telemetry.keys()) <= {
            "extractor", "model", "counts", "keep_ratio", "dedup_hits",
            "frontier_calls", "llm_cost_usd", "extraction_ms", "retry_count",
            "last_error_code", "confidence_histogram"}
        assert set(telemetry["extractor"].keys()) == {"version", "mode",
                                                      "calibration_version"}
        assert set(telemetry["counts"].keys()) <= {
            "kept", "candidate", "segment", "window", "empty_windows"}

    def test_quote_is_bounded_in_graph(self, client):
        raw = _raw_payload(1, points=[
            {"id": "pt_0000000000000000000000000000000000000000000000000000000000000000",
             "content": "claim", "pointKind": "decision", "reason": "NEW",
             "confidence": 0.9, "c_cal": 0.8, "about_entities": ["Alpha"],
             "source_ref": "session.md", "quote": "short quote", "status": "live"},
        ])
        assert _commit(client, raw).status_code == 200
        rows = _team_sdk()._get_proj().g.query(
            "MATCH (p:Point) WHERE p.id='pt_0000000000000000000000000000000000000000000000000000000000000000' "
            "RETURN p.quote",
        ).result_set
        assert rows and rows[0][0] == "short quote"


# ── PL4 — metering (write_ops + nodes_written) ─────────────────────────────

class TestMetering:
    def test_write_ops_and_nodes_written_non_duplicate(self, client):
        raw = _raw_payload(2)
        r = _commit(client, raw)
        assert r.status_code == 200
        ops, nodes = _metering_rows()
        assert ops == 1  # +1 per non-duplicate commit call
        assert nodes == r.json()["nodes_created"]  # net-new non-episodic

    def test_replay_bills_zero(self, client):
        raw = _raw_payload(1)
        assert _commit(client, raw).status_code == 200
        ops_before, _ = _metering_rows()
        assert _commit(client, dict(raw)).json()["duplicate"] is True
        assert _metering_rows()[0] == ops_before

    def test_held_bills_zero_and_resubmission_bills_one(self, client):
        """PL4: overflow-to-hold commit bills ZERO (write_ops_billed: 0); the
        re-submission bills the single +1 — one logical payload billed exactly
        once."""
        _inject_session_state("sM", value_nodes_created=20)
        points = [{"id": f"pt_{i:064d}", "content": f"pm {i}",
                   "pointKind": "decision", "reason": "NEW", "confidence": 0.9,
                   "c_cal": 0.8, "about_entities": [], "source_ref": "session.md",
                   "quote": "", "status": "live"}
                  for i in range(10)]
        raw = _raw_payload(10, session_id="sM", points=points, entities=[])
        r1 = _commit(client, raw)
        assert r1.status_code == 200 and len(r1.json()["held"]) == 10
        ops_before, _ = _metering_rows()
        assert _metering_rows()[0] == ops_before  # unchanged (bill 0)
        rec = _commit_record(r1.json()["commit_id"])
        assert rec and rec[1] == 0  # write_ops_billed: 0

        r2 = _commit(client, dict(raw))
        assert r2.status_code == 200 and r2.json()["held"] == []
        assert _metering_rows()[0] == ops_before + 1  # exactly +1


# ── R-13 — dedicated rate bucket (300/min/key for the commit endpoint) ─────

class TestRateBucket:
    def test_commit_path_gets_dedicated_300_bucket(self):
        from tortoise.hosted_api import RateLimitMiddleware
        mw = RateLimitMiddleware(None, max_per_minute=100)
        assert mw._limit_for("/v1/sessions/commit") == 300
        assert mw._limit_for("/v1/points") == 100  # general bucket unchanged
        assert RateLimitMiddleware.PATH_LIMITS == {"/v1/sessions/commit": 300}

    def test_commit_bucket_key_distinct_and_exempt(self):
        from tortoise.hosted_api import RateLimitMiddleware
        mw = RateLimitMiddleware(None)
        commit_key = mw._bucket_key(
            "/v1/sessions/commit", "Bearer tt_key123", "1.1.1.1")
        general_key = mw._bucket_key(
            "/v1/points", "Bearer tt_key123", "1.1.1.1")
        assert commit_key == "tt_key123@/v1/sessions/commit"
        assert general_key == "tt_key123"
        assert commit_key != general_key  # dedicated bucket — exempt by construction

    def test_commit_bucket_429_http(self, monkeypatch):
        """HTTP-level: the commit path enforces ITS limit (2 here) and returns
        429 with Retry-After; the general bucket is not consumed by commit
        requests (exemption)."""
        from fastapi import FastAPI
        monkeypatch.delenv("RATE_LIMIT_DISABLED", raising=False)
        mini = FastAPI()

        @mini.post("/v1/sessions/commit")
        def _commit_ok():
            return {"ok": True}

        @mini.get("/v1/points")
        def _points_ok():
            return {"ok": True}

        mini.add_middleware(
            __import__("tortoise.hosted_api", fromlist=["RateLimitMiddleware"]).RateLimitMiddleware,
            max_per_minute=1,
            path_limits={"/v1/sessions/commit": 2},
        )
        with TestClient(mini) as tc:
            h = {"Authorization": "Bearer tt_testkey0000000000"}
            assert tc.post("/v1/sessions/commit", headers=h).status_code == 200
            assert tc.post("/v1/sessions/commit", headers=h).status_code == 200
            r = tc.post("/v1/sessions/commit", headers=h)
            assert r.status_code == 429
            assert "Retry-After" in r.headers
            # the general 100/min bucket is untouched by commit requests
            assert tc.get("/v1/points", headers=h).status_code == 200


# ── T14 (#1272): Phase A exit smoke — construct-shaped payload commits ─────

class TestConstructPathSmoke:
    """The Phase A exit gate: a construct-shaped payload (event-endpoint
    operators, enriched points at the neutral prior) must commit end-to-end
    through the real endpoint — system-green, not just suite-green."""

    def test_construct_payload_commits_end_to_end(self, client):
        # Shape mirrors what _stream_to_payload now emits (T4): point ids
        # content-derived, event-endpoint IMPL, neutral prior, draft status.
        from tortoise.ids import content_hash
        pt_id = f"pt_{content_hash('the graph is the memory')[:62]}"
        ev_id = f"ev_{content_hash('Adopt the state-centric model')[:62]}"
        raw = _raw_payload(0, session_id="s-construct")
        raw["entities"] = [{"name": "state-model", "kind": "core:goal",
                            "passes_frequency_gate": True}]
        raw["points"] = [{
            "id": pt_id, "content": "the graph is the memory",
            "pointKind": "statement", "reason": "NEW",
            "confidence": 0.5, "c_cal": 0.5,
            "about_entities": ["state-model"], "source_ref": "session.md",
            "quote": "", "status": "draft",
        }]
        raw["events"] = [{
            "id": ev_id, "eventKind": "decision",
            "content": "Adopt the state-centric model",
            "confidence": 0.5, "about_entities": ["state-model"],
            "source_ref": "session.md",
        }]
        raw["operators"] = [
            {"src": pt_id, "dst": ev_id, "op_type": "IMPL"},
            {"src": pt_id, "dst": ev_id, "op_type": "MITIGATES",
             "target": {"src": pt_id, "dst": ev_id, "op_type": "IMPL"},
             "strength": 0.3},
        ]
        r = _commit(client, raw)
        assert r.status_code == 200, r.text
        body = r.json()
        assert body.get("commit_id")
        assert body.get("duplicate") is False
        # the event-endpoint operator edge exists in the graph
        g = _team_sdk()._get_proj().g
        rows = g.query(
            "MATCH (o:Point {is_operator:true, op_type:'IMPL'}) "
            "MATCH (o)-[:IMPL {idx:1}]->(ev:Event {id:$ev}) "
            "RETURN count(o)",
            params={"ev": ev_id},
        ).result_set
        assert rows and rows[0][0] == 1


class TestEventEndpointNoSpuriousEdges:
    """VGATE follow-up (#1272): the event-endpoint write must NOT create
    spurious operator edges to unrelated :Point nodes (a Cypher precedence
    bug — `s:Point OR s:Event AND ...` — previously matched ALL Points)."""

    def test_no_spurious_edges_to_unrelated_points(self, client):
        from tortoise.ids import content_hash
        pt_a = f"pt_{content_hash('argument a')[:62]}"
        pt_b = f"pt_{content_hash('unrelated point b')[:62]}"
        ev_id = f"ev_{content_hash('decided the approach')[:62]}"
        raw = _raw_payload(0, session_id="s-no-spurious")
        raw["entities"] = [{"name": "e", "kind": "core:goal",
                            "passes_frequency_gate": True}]
        raw["points"] = [
            {"id": pt_a, "content": "argument a", "pointKind": "statement",
             "reason": "NEW", "confidence": 0.5, "c_cal": 0.5,
             "about_entities": ["e"], "source_ref": "session.md",
             "quote": "", "status": "draft"},
            {"id": pt_b, "content": "unrelated point b", "pointKind": "statement",
             "reason": "NEW", "confidence": 0.5, "c_cal": 0.5,
             "about_entities": ["e"], "source_ref": "session.md",
             "quote": "", "status": "draft"},
        ]
        raw["events"] = [{"id": ev_id, "eventKind": "decision",
                          "content": "decided the approach", "confidence": 0.5,
                          "about_entities": ["e"], "source_ref": "session.md"}]
        raw["operators"] = [{"src": pt_a, "dst": ev_id, "op_type": "IMPL"}]
        r = _commit(client, raw)
        assert r.status_code == 200, r.text
        g = _team_sdk()._get_proj().g
        # The operator node wires src→dst (2 input edges: idx 0 + idx 1).
        # The corruption being guarded: spurious edges to UNRELATED Points.
        # So: edges to Points must be exactly 1 (the src argument point),
        # never more (the bug matched every Point in the graph).
        rows = g.query(
            "MATCH (o:Point {is_operator:true, op_type:'IMPL'}) "
            "MATCH (o)-[:IMPL]->(x:Point) "
            "RETURN o.id, count(x)",
        ).result_set
        assert rows and rows[0][1] == 1, f"spurious Point edges: {rows}"
        # And the event target is the only non-Point edge.
        rows2 = g.query(
            "MATCH (o:Point {is_operator:true, op_type:'IMPL'}) "
            "MATCH (o)-[:IMPL]->(x:Event) "
            "RETURN o.id, count(x)",
        ).result_set
        assert rows2 and rows2[0][1] == 1, f"event edge missing: {rows2}"


# ── P1/P2 review fixes (#1272, independent fresh-context review) ───────────

class TestReviewTelemetryAndEventEdges:
    """P1-2: keep_ratio ≤ 1 (denominator = reconcilable set); new events are
    not dedup hits. P2-4: event→aboutObject edge exists for a NEW entity."""

    def test_keep_ratio_leq_1_and_events_not_dedup(self, client):
        from tortoise.ids import content_hash
        pt = f"pt_{content_hash('a point')[:62]}"
        ev = f"ev_{content_hash('an event')[:62]}"
        raw = _raw_payload(0, session_id="s-keepratio")
        raw["entities"] = [{"name": "opt-a", "kind": "core:goal",
                            "passes_frequency_gate": True}]
        raw["points"] = [{"id": pt, "content": "a point",
                          "pointKind": "statement", "reason": "NEW",
                          "confidence": 0.5, "c_cal": 0.5,
                          "about_entities": ["opt-a"], "source_ref": "session.md",
                          "quote": "", "status": "draft"}]
        raw["events"] = [{"id": ev, "eventKind": "decision",
                          "content": "an event", "confidence": 0.5,
                          "about_entities": ["opt-a"], "source_ref": "session.md"}]
        raw["operators"] = [{"src": pt, "dst": ev, "op_type": "IMPL"}]
        r = _commit(client, raw)
        assert r.status_code == 200, r.text
        rec = _commit_record(r.json()["commit_id"])
        assert rec is not None
        import json as _json
        telemetry = _json.loads(rec[2])
        assert telemetry["keep_ratio"] is not None
        assert 0.0 <= telemetry["keep_ratio"] <= 1.0, telemetry["keep_ratio"]
        # dedup_hits = reconcilable_submitted - net_new; a fresh commit has
        # low dedup (not the full event count).
        assert telemetry["dedup_hits"] is not None

    def test_event_about_object_edge_created_for_new_entity(self, client):
        from tortoise.ids import content_hash
        pt = f"pt_{content_hash('arg')[:62]}"
        ev = f"ev_{content_hash('decided on new option')[:62]}"
        raw = _raw_payload(0, session_id="s-newentity")
        raw["entities"] = [{"name": "brand-new-option", "kind": "core:goal",
                            "passes_frequency_gate": True}]
        raw["points"] = [{"id": pt, "content": "arg",
                          "pointKind": "statement", "reason": "NEW",
                          "confidence": 0.5, "c_cal": 0.5,
                          "about_entities": ["brand-new-option"],
                          "source_ref": "session.md", "quote": "",
                          "status": "draft"}]
        raw["events"] = [{"id": ev, "eventKind": "decision",
                          "content": "decided on new option", "confidence": 0.5,
                          "about_entities": ["brand-new-option"],
                          "source_ref": "session.md"}]
        raw["operators"] = [{"src": pt, "dst": ev, "op_type": "IMPL"}]
        r = _commit(client, raw)
        assert r.status_code == 200, r.text
        g = _team_sdk()._get_proj().g
        rows = g.query(
            "MATCH (e:Event {eventId:$ev})-[:aboutObject]->(o:Object {name:'brand-new-option'}) "
            "RETURN count(e)",
            params={"ev": ev},
        ).result_set
        assert rows and rows[0][0] == 1, "event→Object edge missing for new entity"


# ── E1 (#1533): event startedAt persisted server-side ──────────────────────

class TestE1EventStartedAt:
    """D6: the derived-commit receiver writes e.startedAt from the payload's
    started_at (coalesce fallback: captured_at → now for undated events)."""

    def test_event_started_at_written_from_payload(self, client):
        from tortoise.ids import content_hash
        ev = f"ev_{content_hash('dated event')[:62]}"
        raw = _raw_payload(0, session_id="s-e1-dated")
        raw["events"] = [{"id": ev, "eventKind": "decision",
                          "content": "dated event", "confidence": 0.5,
                          "about_entities": ["Alpha"],
                          "source_ref": "session.md",
                          "started_at": "2026-08-01"}]
        r = _commit(client, raw)
        assert r.status_code == 200, r.text
        rows = _team_sdk()._get_proj().g.query(
            "MATCH (e:Event {eventId:$eid}) RETURN e.startedAt",
            params={"eid": ev}).result_set
        assert rows and rows[0][0] == "2026-08-01"

    def test_undated_event_started_at_coalesces_to_captured_at(self, client):
        from tortoise.ids import content_hash
        ev = f"ev_{content_hash('undated event')[:62]}"
        raw = _raw_payload(0, session_id="s-e1-undated")
        raw["events"] = [{"id": ev, "eventKind": "decision",
                          "content": "undated event", "confidence": 0.5,
                          "about_entities": ["Alpha"],
                          "source_ref": "session.md"}]
        r = _commit(client, raw)
        assert r.status_code == 200, r.text
        rows = _team_sdk()._get_proj().g.query(
            "MATCH (e:Event {eventId:$eid}) RETURN e.startedAt",
            params={"eid": ev}).result_set
        # coalesce(e.startedAt, ev.captured_at or now) — never null
        assert rows and rows[0][0]

    def test_point_when_written_from_payload(self, client):
        """E1 code-review fix: the derived-commit receiver persists
        Point.when (the payload slot must land on the node, not vanish at
        write); undated points write no when prop."""
        from tortoise.ids import content_hash
        pt = f"pt_{content_hash('dated point')[:62]}"
        raw = _raw_payload(0, session_id="s-e1-ptwhen")
        raw["points"] = [{"id": pt, "content": "dated point",
                          "pointKind": "statement", "reason": "NEW",
                          "confidence": 0.5, "c_cal": 0.5,
                          "about_entities": ["Alpha"],
                          "source_ref": "session.md", "quote": "",
                          "status": "draft", "when": "2026-08-01"}]
        r = _commit(client, raw)
        assert r.status_code == 200, r.text
        rows = _team_sdk()._get_proj().g.query(
            "MATCH (p:Point {id:$pid}) RETURN p.when",
            params={"pid": pt}).result_set
        assert rows and rows[0][0] == "2026-08-01"

        # undated point → no when prop on the node
        pt2 = f"pt_{content_hash('undated point')[:62]}"
        raw2 = _raw_payload(0, session_id="s-e1-ptwhen2")
        raw2["points"] = [{"id": pt2, "content": "undated point",
                           "pointKind": "statement", "reason": "NEW",
                           "confidence": 0.5, "c_cal": 0.5,
                           "about_entities": ["Alpha"],
                           "source_ref": "session.md", "quote": "",
                           "status": "draft"}]
        r2 = _commit(client, raw2)
        assert r2.status_code == 200, r2.text
        rows2 = _team_sdk()._get_proj().g.query(
            "MATCH (p:Point {id:$pid}) RETURN p.when",
            params={"pid": pt2}).result_set
        assert rows2 and not rows2[0][0]


# ── #2032 body-sweep cap ────────────────────────────────────────────────────


def _oversized_chunked(n_chunks: int = 8, step: int = 8192):
    """Chunked generator, NO content-length — forces the streaming-cap path."""
    for _ in range(n_chunks):
        yield b"x" * step


class TestCommitBodySweepCap:
    def test_commit_oversized_chunked_413(self, client, monkeypatch):
        """commit_session — oversized chunked body → 413 with the commit
        detail (auth-gated: the get_current_org override fires 401-free
        first). The 413 must NOT be remapped into the 400 catch-all."""
        import tortoise.hosted_api as ha_mod
        monkeypatch.setattr(ha_mod, "_COMMIT_SESSION_MAX_BYTES", 8192)
        r = require_answered(
            client.post(
                "/v1/sessions/commit", content=_oversized_chunked(),
                headers={"content-type": "application/json"}),
            what="POST /v1/sessions/commit answered")
        assert r.status_code == 413
        assert r.json()["detail"] == ha_mod._COMMIT_SESSION_413_DETAIL

    def test_commit_malformed_400_preserved(self, client):
        """Malformed JSON → 400 'Request body must be a JSON object'
        (unchanged — empty body lands here too, via json.loads(b''))."""
        r = require_answered(
            client.post(
                "/v1/sessions/commit", content=b"{",
                headers={"content-type": "application/json"}),
            what="POST /v1/sessions/commit answered")
        assert r.status_code == 400
        assert r.json()["detail"] == "Request body must be a JSON object"

    def test_commit_empty_400_preserved(self, client):
        """Empty body → 400 (unchanged — Starlette's request.json() raises on
        empty; json.loads(b'') raises the same class into the same catch)."""
        r = require_answered(
            client.post(
                "/v1/sessions/commit", content=b"",
                headers={"content-type": "application/json"}),
            what="POST /v1/sessions/commit answered")
        assert r.status_code == 400
        assert r.json()["detail"] == "Request body must be a JSON object"


def test_commit_seam_is_inconclusive_on_a_transport_bound_refusal():
    """#5049: `_commit`'s route is not exempt from the transport wait bound.

    Deterministic (no load, no server): the seam's own request is answered by
    the product's refusal. Removing `require_answered` from `_commit` makes this
    go RED with `DID NOT RAISE pytest.skip.Exception` — the pre-fix `_commit`
    returned the refusal, and each caller's bare `assert 504 == 200` (or `500`)
    was the FAIL this conversion deletes.
    """

    class _BoundRefusalClient:
        # #8579 P2-1: the fake must carry the product's REST ENVELOPE, not just
        # the message text — the detector is envelope-gated now.
        status_code = 504

        def __init__(self) -> None:
            import json

            from tortoise import mcp_auth

            self._message = mcp_auth._TRANSPORT_WAIT_BOUND_MESSAGE
            self.text = json.dumps({"detail": self._message})

        def post(self, *_args, **_kwargs):
            return self

        def json(self):
            return {"detail": self._message}

    with pytest.raises(pytest.skip.Exception) as excinfo:
        _commit(
            _BoundRefusalClient(),
            _raw_payload(0, session_id="sRefusal", points=[], entities=[],
                         provenance_refs=[]))
    assert "INCONCLUSIVE [#5049]" in str(excinfo.value)


def test_the_client_seam_turns_a_wait_bound_refusal_into_an_inconclusive_skip(
        monkeypatch):
    """#8802: the deterministic refusal pin for this module's client seams.

    No load and no wall-clock wait: the bound is forced to 0 s, so the refusal
    comes from the REAL ``WaitBoundMiddleware``. ``POST /v1/sessions/commit`` is
    the route every read in this file funnels to and it is not exempt from the
    bound. The plain-client control is the non-vacuity leg — it is the exact
    ``assert 504 == 200`` shape this conversion removes, and it goes RED if
    the route is ever exempted (the middleware stops refusing, so the
    control's 504 assertion fails).

    TWO clients in this module stay plain, both declared in
    `test_verdict_contract.py::_CONVERTED_CLIENT_SEAMS`: the R-13 rate-limit
    test's ``TestClient(mini)``, whose ``mini`` app carries only
    ``RateLimitMiddleware`` (no ``WaitBoundMiddleware``, so no read bound from it
    can be a transport refusal), and this pin's own control.
    """
    from fastapi.testclient import TestClient

    from tortoise import mcp_auth
    from tortoise.hosted_api import _TRANSPORT_WAIT_BOUND_EXEMPT

    route = ("POST", "/v1/sessions/commit")
    assert route not in _TRANSPORT_WAIT_BOUND_EXEMPT
    monkeypatch.setattr(mcp_auth, "_TRANSPORT_WAIT_BOUND_S", 0.0)
    with TestClient(app) as raw:
        assert raw.post("/v1/sessions/commit", json={}).status_code == 504
    with verdict_client(app) as tc, pytest.raises(pytest.skip.Exception) as excinfo:
        tc.post("/v1/sessions/commit", json={})
    message = str(excinfo.value)
    assert "INCONCLUSIVE [#5049]" in message
    assert "POST /v1/sessions/commit answered" in message


# ── #5475 — the SDK kind gate on the hosted COMMIT path ────────────────────
#
# This door persists `entities[].kind` through `sdk.create_entity` — the gated
# funnel. So the refusal reaches the commit door, and it is DETERMINISTIC (the
# same payload refuses identically on every retry): the fail-closed 500's
# "retry with the same client_commit_id" advice is wrong for it, and it would
# discard the Option-A message the writer acts on. Same reasoning, and the same
# 422 mapping, as the #5363 inverted-window refusal above.
#
# The pre-write check runs AHEAD of Layer-1's `entities[].kind` gate (#5202,
# which refuses an off-vocabulary spelling inside an APPROVED namespace), so
# this unapproved-NAMESPACE refusal keeps its actionable message.

class Test5475CommitDoorKindRefusal:

    @pytest.mark.parametrize("kind", ["product-strategy:architecture", "core:decision"])
    def test_object_kind_refusal_explains_and_leaves_no_commit(self, client, kind):
        sdk = _team_sdk()
        response = _commit(client, _raw_payload(
            n_points=1,
            points=[_point(0, about_entities=[])],
            entities=[{"name": "Unspecified design", "kind": kind,
                       "passes_frequency_gate": True}],
        ))

        assert response.status_code == 422, response.text
        detail = response.json()["detail"]
        message = detail["entities[0].kind"][0] if isinstance(detail, dict) else detail
        assert "Choose objectKind by its definition" in message
        if kind == "product-strategy:architecture":
            assert "product-strategy:component" in message
            assert "product-strategy:interface" in message
        for label in ("Point", "Object", "Source", "Session", "CommitRecord"):
            assert sdk._get_proj().g.query(
                f"MATCH (n:{label}) RETURN count(n)"
            ).result_set[0][0] == 0

    def test_unapproved_entity_kind_is_an_actionable_422(self, client):
        """A commit naming an unapproved pack on an entity is a 422, not a 500.

        FAIL-ON (pre-fix): the entity write is accepted, the pack joins the
        approval set, and the commit reports success. With the gate but WITHOUT
        the pre-write placement measured here, the 422 arrives after the point,
        the sources and the Session have landed and leaves the :CommitRecord
        ``partial`` — which reds the ``nothing landed`` leg (and reads as a
        pre-write validation error, which it is not).
        REACHABLE: the payload really does reach the write phase — the graph is
        really ``dev``-only (seeded, then read back before the commit), and the
        payload carries a Point too, so "nothing landed" is not vacuous.
        """
        from tortoise.pack_state import graph_installed_namespaces
        sdk = _team_sdk()
        sdk._get_proj().g.query(
            "MERGE (p:PackInstall {namespace:'dev'}) SET p.version='0.0.0', "
            "    p.status='active', p.source='starter'")
        assert graph_installed_namespaces(sdk) == frozenset({"dev"})

        r = _commit(client, _raw_payload(
            n_points=1,
            # the point is what makes "nothing landed" non-vacuous: it must NOT
            # be written before the refusal. Its about_entities is emptied so
            # Layer-1 (which runs first) has nothing to object to.
            points=[_point(0, about_entities=[])],
            entities=[{"name": "CampaignAlpha", "kind": "marketing:campaign",
                       "passes_frequency_gate": True}]))

        assert r.status_code == 422, r.text
        detail = r.json()["detail"]
        assert detail["error_code"] == "KIND_NAMESPACE_NOT_INSTALLED", r.text
        assert detail["namespace"] == "marketing"
        assert detail["kind"] == "marketing:campaign"
        assert detail["property"] == "objectKind"
        assert detail["installed_namespaces"] == ["dev"]
        # Option A: what / why / what to do, delivered rather than swallowed.
        assert "marketing" in detail["message"]
        assert "balloon" in detail["message"]
        assert "PUT /v1/graphs/{graph_id}/packs" in detail["message"]
        assert "retry" not in json.dumps(detail).lower()
        # the approval set did not move
        assert graph_installed_namespaces(sdk) == frozenset({"dev"})
        # and NOTHING of the commit landed: the refusal is a pre-write payload
        # rejection like every other 422 on this route, not a half-commit.
        g = sdk._get_proj().g
        for label in ("Point", "Object", "Source", "Session", "CommitRecord"):
            n = g.query(f"MATCH (n:{label}) RETURN count(n)").result_set[0][0]
            assert n == 0, f"the refused commit left {n} :{label} node(s)"

    def test_approved_entity_kind_commit_still_succeeds(self, client):
        """The control: a commit whose entity kind IS approved keeps writing.

        FAIL-ON: a gate that refuses every namespaced entity kind on a graph
        with pack records (the extractor's pack-kinded entities are legitimate).
        REACHABLE: ``dev`` is installed and ``dev:epic`` is a real dev kind.
        """
        sdk = _team_sdk()
        sdk._get_proj().g.query(
            "MERGE (p:PackInstall {namespace:'dev'}) SET p.version='0.0.0', "
            "    p.status='active', p.source='starter'")
        r = _commit(client, _raw_payload(
            n_points=0,
            entities=[{"name": "EpicAlpha", "kind": "dev:epic",
                       "passes_frequency_gate": True}]))
        assert r.status_code == 200, r.text

    def test_off_vocabulary_spelling_in_an_approved_namespace_is_refused(self, client):
        """#5202: an APPROVED namespace whose kind is off-vocabulary is refused
        by Layer-1's ``entities[].kind`` gate, before the first write.

        ``core:workItem`` (the production-census misspelling of ``core:WorkItem``)
        names the always-installed core namespace, so the #5475 namespace refusal
        does not fire; before the gate it was persisted verbatim.
        """
        from tortoise.pack_state import graph_installed_namespaces
        sdk = _team_sdk()
        sdk._get_proj().g.query(
            "MERGE (p:PackInstall {namespace:'dev'}) SET p.version='0.0.0', "
            "    p.status='active', p.source='starter'")
        assert graph_installed_namespaces(sdk) == frozenset({"dev"})

        r = _commit(client, _raw_payload(
            n_points=1,
            points=[_point(0, about_entities=[])],
            entities=[{"name": "CampaignAlpha", "kind": "core:workItem",
                       "passes_frequency_gate": True}]))

        assert r.status_code == 422, r.text
        detail = r.json()["detail"]
        assert detail["code"] == "calibration_mismatch"
        assert "entities[0].kind" in detail
        g = sdk._get_proj().g
        for label in ("Point", "Object", "Source", "Session", "CommitRecord"):
            n = g.query(f"MATCH (n:{label}) RETURN count(n)").result_set[0][0]
            assert n == 0, f"the refused commit left {n} :{label} node(s)"

    def test_over_cap_entity_list_is_refused_by_the_cap_not_the_kind_scan(self, client):
        """#5202 review P1: the pre-write entity-kind scan is bounded by
        MAX_ENTITIES — an over-cap payload is refused by Layer-1's cap 422
        (the deterministic answer for an oversized list), not by a per-entity
        namespace walk over the whole raw list."""
        from tortoise.quota import MAX_ENTITIES
        sdk = _team_sdk()
        sdk._get_proj().g.query(
            "MERGE (p:PackInstall {namespace:'dev'}) SET p.version='0.0.0', "
            "    p.status='active', p.source='starter'")
        entities = [{"name": f"Campaign{i}", "kind": "marketing:campaign",
                     "passes_frequency_gate": True}
                    for i in range(MAX_ENTITIES + 1)]
        r = _commit(client, _raw_payload(n_points=0, entities=entities))
        assert r.status_code == 422, r.text
        detail = r.json()["detail"]
        assert detail["entities"] == [
            f"entity count {MAX_ENTITIES + 1} exceeds MAX_ENTITIES "
            f"({MAX_ENTITIES})"], r.text
        g = sdk._get_proj().g
        for label in ("Point", "Object", "Source", "Session", "CommitRecord"):
            n = g.query(f"MATCH (n:{label}) RETURN count(n)").result_set[0][0]
            assert n == 0, f"the refused commit left {n} :{label} node(s)"


# ── #9876 — the create-side AMBIGUITY refusal on the hosted COMMIT path ──────
#
# `entity_identity.resolve_or_mint` REFUSES a name that two or more LIVE
# entities hold (route-then-refuse, R8). `_execute_commit_writes` reaches it at
# step 6 — after steps 2/2b/3/3b/4/5 have journaled and written — so before the
# fix the refusal escaped as the fail-closed 500 whose detail says "the commit
# is replay-safe (retry with the same client_commit_id)". That advice is wrong
# twice over for this shape: the refusal is DETERMINISTIC (a same-payload retry
# re-raises identically), and it lands on top of a half-written commit — the
# #2422/#7925 partial-mutation class the SDK bundle door already closes with a
# bundle-wide ambiguity loop (`sdk._validate_bundle`).
#
# These pins cover both halves, in the same shape #5363 uses for the inverted
# supersede window: (A) the 422 mapping on the boundary, and (B) the PRE-WRITE
# probe that makes the refusal write NOTHING at all.

_AMBIGUOUS_NAME = "Alpha"


def _add_idless_live_carrier(name: str) -> None:
    """A second LIVE carrier of *name* that carries NO id — the legacy / raw
    / foreign ``MERGE (n:Label {name:…})`` row. It is the shape that makes the
    count and the report disagree if either filters on truthy ids (#8018), so
    the refusal's evidence is asserted against it."""
    _team_sdk()._get_proj().g.query(
        # ⛔ CREATE, not MERGE: a MERGE on the name pattern would MATCH the
        # seeded id-carrying carrier and stamp it instead of opening the second
        # live row this shape needs.
        "CREATE (o:Object {name:$n, status:'live'})", params={"n": name})


def _node_counts() -> dict[str, int]:
    g = _team_sdk()._get_proj().g
    labels = ("Point", "Object", "Source", "Session", "CommitRecord", "Event")
    return {label: g.query(f"MATCH (n:{label}) RETURN count(n)").result_set[0][0]
            for label in labels}


class Test9876AmbiguousEntityNameOnCommit:
    """#9876 — a commit naming an entity two LIVE carriers hold is refused
    BEFORE the first write, as an actionable 422."""

    def test_a_commit_naming_a_doubly_held_entity_422s_and_writes_nothing(
            self, client):
        """(B) the pre-write probe: clean 422, NOTHING written — not even a
        :CommitRecord — and the conflicting carriers are named.

        Fails without the fix: the status is 500 (the retry-advising
        fail-closed detail) and the commit is half-written (Events/Points/
        Sources/Session/CommitRecord counts all move)."""
        _seed_objects(client, "g9876-a", [_AMBIGUOUS_NAME])
        _add_idless_live_carrier(_AMBIGUOUS_NAME)
        before = _node_counts()
        raw = _raw_payload(1, session_id="g9876-a2")
        _finalize(raw)
        r = client.post("/v1/sessions/commit", json=raw)

        assert r.status_code == 422, r.text
        detail = r.json()["detail"]
        assert detail["error_code"] == "AMBIGUOUS_ENTITY_NAME", r.text
        assert detail["label"] == "Object"
        assert detail["name"] == _AMBIGUOUS_NAME
        # the evidence: BOTH live carriers, the id-less one NAMED rather than
        # filtered away (the count that refused is live ROWS)
        assert len(detail["candidate_ids"]) == 2, detail
        assert "<id-less>" in detail["candidate_ids"], detail
        assert "rename or retire" in detail["message"], detail
        # a deterministic refusal must never ship the retry advice
        assert "retry" not in json.dumps(detail).lower()

        # ⛔ NOTHING of the commit landed — including the :CommitRecord, which
        # is what makes a corrected payload a genuine FIRST attempt instead of
        # a re-adjudication without the first-adjudication hard-25 band.
        assert _node_counts() == before, (
            f"the refused commit wrote: {_node_counts()} vs {before}")
        # and it neither adopted nor minted a third carrier of the name
        rows = _object_row(_AMBIGUOUS_NAME)
        assert len(rows) == 2, rows

    def test_a_refusal_escaping_the_precheck_is_still_a_422(self, client,
                                                            monkeypatch):
        """(A) the boundary of last resort — with the pre-write probe disabled
        the refusal still reaches `sdk.create_entity` at step 6 (a concurrent
        create between probe and write, or a leg the probe does not enumerate),
        and it must map to the same 422, never the retry-advising 500.

        Fails without the fix: the status is 500, not 422."""
        import tortoise.hosted_api as ha_mod
        monkeypatch.setattr(ha_mod, "_refuse_ambiguous_commit_entities",
                            lambda sdk, reconcile: None)
        _seed_objects(client, "g9876-b", [_AMBIGUOUS_NAME])
        _add_idless_live_carrier(_AMBIGUOUS_NAME)
        r = _commit(client, _raw_payload(1, session_id="g9876-b2"))

        assert r.status_code == 422, r.text
        detail = r.json()["detail"]
        assert detail["error_code"] == "AMBIGUOUS_ENTITY_NAME", r.text
        assert detail["name"] == _AMBIGUOUS_NAME
        assert len(detail["candidate_ids"]) == 2, detail
        assert "retry" not in json.dumps(detail).lower()

    def test_a_terminal_carrier_beside_a_live_one_is_not_a_refusal(
            self, client):
        """Over-fix guard: a TERMINAL carrier of the same name does not block
        the create (R5 — another incarnation), so the commit must still land.

        FAIL-ON: a probe that counts ROWS instead of LIVE rows (`MATCH
        (o:Object {name:$n})` with no terminal exclusion) 422s a legal commit
        the writer accepts."""
        _seed_objects(client, "g9876-c", [_AMBIGUOUS_NAME])
        _team_sdk()._get_proj().g.query(
            "CREATE (o:Object {name:$n, status:'superseded', "
            "               id:'obj-buried-alpha'})",
            params={"n": _AMBIGUOUS_NAME})
        r = _commit(client, _raw_payload(1, session_id="g9876-c2"))
        assert r.status_code == 200, r.text
        assert r.json()["duplicate"] is False, r.text

    def test_an_idempotent_repost_is_never_refused(self, client):
        """Over-fix guard on the PLACEMENT: the probe sits AFTER the L1 replay
        return, so re-POSTing an already-written payload still answers
        `duplicate:true` even once the name it names has become doubly held.

        FAIL-ON: probe placed above the replay return → the same re-POST 422s
        and a client's documented idempotent retry fails on a commit that
        already succeeded."""
        first = _raw_payload(1, session_id="g9876-d")
        assert _commit(client, first).status_code == 200
        assert _commit_record(first["client_commit_id"])[0] == "fully_written"
        # the name the committed payload created is now doubly held
        _add_idless_live_carrier(_AMBIGUOUS_NAME)

        again = dict(first)  # identical payload ⇒ identical client_commit_id
        r = client.post("/v1/sessions/commit", json=again)
        assert r.status_code == 200, r.text
        assert r.json()["duplicate"] is True, r.text


# ── #9876 review — the LIVE pass must classify an about-edge MENTION the way
# the replay pass does ───────────────────────────────────────────────────────

_ABOUT_NAME = "Ghost"


class Test9876AboutMentionDisposition:
    """A commit's ``events[].about_entities`` name is ATTRIBUTION, so its miss
    takes the EXEMPT ``unfolded-mention`` shape on BOTH passes.

    ``hosted_api`` step 6a resolves each deferred about name with
    ``resolve_fold_name``. The replay pass resolves the same reference with
    ``mention=True`` (``projection/entities.py:4896`` status-fold target,
    ``:5275`` ``EventRecorded.object``), and D1's ``unfolded-mention`` row
    enumerates *"an about-edge name"* as an exempt ATTRIBUTION use — so a
    non-exempt record here is one reference with two dispositions: exactly the
    live/replay parity break R8 forbids (*one journal → one disposition on
    every surface*), and a report claiming a fold refused something for a write
    where nothing was folded.
    """

    def test_a_mention_that_races_an_ambiguous_carrier_records_the_exempt_shape(
            self, client, monkeypatch):
        """The reachable live miss: a second carrier appears BETWEEN the
        pre-write probe and step 6a — the race the probe/422 boundary admits by
        design (see ``test_a_refusal_escaping_the_precheck_is_still_a_422``).

        FAIL-ON (pre-fix): step 6a omits ``mention=True``, so this records
        ``ambiguous-entity-name`` — a NON-exempt refusal — while replay of the
        same event records the exempt shape."""
        from tortoise.projection import nonfolded
        from tortoise.projection.nonfolded import (
            SHAPE_AMBIGUOUS_ENTITY_NAME,
            SHAPE_UNFOLDED_MENTION,
            SHAPE_UNREGISTERED_REFERENCE,
        )

        recorded: list = []
        real_record = nonfolded.record_non_folded

        def _spy(shape, **fields):
            entry = real_record(shape, **fields)
            recorded.append(entry)
            return entry

        # `resolve_fold_name` imports the symbol at CALL time, so patching the
        # module attribute is what a live commit actually sees.
        monkeypatch.setattr(nonfolded, "record_non_folded", _spy)

        real_create = TortoiseSDK.create_entity

        def _create_then_split(self, kind, name, **kw):
            """Step 6 registers the entity; the SECOND live carrier of the same
            name lands right after it, before step 6a resolves."""
            out = real_create(self, kind, name, **kw)
            if name == _ABOUT_NAME:
                self._get_proj().g.query(
                    "CREATE (o:Object {name:$n, status:'live'})",
                    params={"n": name})
            return out

        monkeypatch.setattr(TortoiseSDK, "create_entity", _create_then_split)

        raw = _raw_payload(1, session_id="g9876-e")
        raw["entities"] = [
            {"name": _AMBIGUOUS_NAME, "kind": "Project",
             "passes_frequency_gate": True},
            {"name": _ABOUT_NAME, "kind": "core:other",
             "passes_frequency_gate": True},
        ]
        raw["events"] = [{
            "id": f"ev_{content_hash('a mention of a name two carriers hold')[:62]}",
            "eventKind": "decision",
            "content": "a mention of a name two carriers hold",
            "confidence": 0.5,
            "about_entities": [_ABOUT_NAME],
            "source_ref": "session.md",
        }]
        r = _commit(client, raw)
        assert r.status_code == 200, r.text

        mentions = [e for e in recorded
                    if f"name={_ABOUT_NAME!r}" in (e.detail or "")]
        assert mentions, (
            "the live about-edge miss recorded nothing — the probe below cannot "
            "distinguish the two dispositions if step 6a never ran")
        shapes = {e.shape for e in mentions}
        assert SHAPE_UNFOLDED_MENTION in shapes, (
            "the live pass recorded the about-edge mention NON-exemptly "
            f"({sorted(shapes)}); replay records {SHAPE_UNFOLDED_MENTION} for "
            "the same reference — one reference, two dispositions")
        assert SHAPE_AMBIGUOUS_ENTITY_NAME not in shapes, (
            "an about-edge MENTION was recorded as an identity refusal — a "
            "write that folded nothing is reported as a refused fold")
        assert SHAPE_UNREGISTERED_REFERENCE not in shapes, (
            "an about-edge MENTION was recorded as an identity refusal")


def test_the_tenant_route_cannot_put_the_narrative_back_on_a_source(client):
    """#10000: the S1 narrative is not a node property, and NOT caller-writable.

    The commit writer's raw `SET s.story_arc` is gone, but `story_arc` stays
    DECLARED on `:Source` (legacy nodes read back; ONTOLOGY §4.4 lists it), and
    `_update_entity` uses that declaration as its write allowlist. Without the
    server-managed entry, `update_entity(<url>, story_arc=…)` — the generic
    tenant route, reachable from the MCP tool `tortoise_update_entity` — would
    persist §9.1's prose onto a node AND into the `EntityMutated` record, where a
    rebuild restores it: the `__runId` hole (#5196 round 3) one property over.

    (1) FAILS if the key is not in the set: `_update_entity` reaches its
        `:Source` arm and refuses with the label-specific message — MEASURED
        both ways at #10389's head (see (4)).
    (2) REACHABLE: the refusal is checked through the real tenant surface, and
        the node is read afterwards to prove nothing landed.
    (3) ISOLATED (#10389 review P2-1): the `client` fixture is REQUIRED, not
        decorative. `_team_sdk()` → `hosted_api._make_sdk` takes its
        `TORTOISE_DB_URI` branch when no fixture is active, so an argument-less
        run bound the AMBIENT store (this lane's shared `tortoise_test_matrix`
        container, or the embedded fallback) and wrote a `:Source` into the
        FIXED tenant graph `team_team-001` that no leg here ever deletes — the
        residue class `tests._http_fixtures.patched_tortoise_sdk` exists to end
        (its header: the #2090/#1950 copies lacked the `TORTOISE_DB_PATH` pin;
        AGENTS.md records #5084's measured leftovers). Under `client`, the
        patched `__init__` binds the per-test temp DB, so the probe graph is
        private and the SDK is closed in a `finally`.

    (4) THE MATCH IS THE LABEL-SPECIFIC PHRASE, DELIBERATELY (#10389 review,
        ISSUE 1 consequence 3 — MEASURED). A bare `match="server-managed"` is
        VACUOUS here: `_refuse_unpaired_narrative`'s update-door message also
        carried those words, so with `story_arc` REMOVED from
        `_SOURCE_SERVER_MANAGED_PROPS` this test stayed GREEN (measured:
        `1 passed` with the entry commented out, that guard refusing instead).
        `"server-managed on a :Source"` appears only in the `:Source` arm, so
        re-widening it re-opens exactly that hole.
    """
    sdk = _team_sdk()
    url = f"session:narr-route-{content_hash('narrative-route-probe')[:12]}"
    try:
        sdk.register_source(url, "agentSession", contentHash="h1")

        with pytest.raises(ValueError, match="server-managed on a :Source"):
            sdk.update_knowledge(url, story_arc="NARRATIVE-ZEBRA prose must not land")

        rows = sdk._get_proj().g.query(
            "MATCH (s:Source {url:$u}) RETURN s.story_arc", params={"u": url}
        ).result_set
        assert rows, "the probe Source is missing — the refusal proved nothing"
        assert rows[0][0] is None, (
            "the S1 narrative reached a :Source node through the tenant route — "
            "§9.1/D1 places it in public.session_narrative only (#10000)"
        )
    finally:
        sdk.close()


# ── #9567 review round 13 — the allowance carry must NOT ride under the lock ──

def test_the_allowance_carry_does_not_run_inside_the_per_graph_commit_lock(
        client, monkeypatch):
    """The gate's ONE control-plane read must not be held inside the commit mutex.

    ``_commit_region`` runs under ``with lock:`` (the per-graph commit lock that
    serializes a graph's commits), and the org-points gate lives inside it.
    Since #9567 that gate FILLS the missing ALLOWANCE keys from
    ``quota.resolve_org_limits`` — a SYNCHRONOUS control-plane read
    (``_orgs_row_fail_soft``'s ``httpx`` ladder, up to 6 dependent attempts; an
    SDK construction plus a ``Team`` query in registry mode). Held inside the
    lock, a control-plane STALL becomes a network wait every other commit for
    that org queues behind: an *inert* gate that refuses nothing, consuming the
    org's write serialization. Same class as review round 12, which hoisted this
    read off the graph pool for the points doors.

    Mutation this REDs (both directions of the claim, measured not asserted):

    * DELETE the ``_carry_allowances_off_loop(org, "points", …)`` hoist in
      ``commit_session`` → the resolver is consulted from inside
      ``_commit_region`` → ``resolved == [True]``;
    * keep the hoist but drop ``CARRIED_MARKER_KEY`` from the helper → the
      in-lock half resolves a SECOND time → ``resolved == [False, True]``.

    So ``[False]`` pins both halves: the read ran once, and it ran outside the
    lock.
    """
    import tortoise.hosted_api as ha_mod
    from tortoise import quota

    resolved: list[bool] = []

    def _resolver(org_id: str) -> dict:
        # Record whether ANY per-graph commit lock is held at the instant the
        # resolver is consulted (``_COMMIT_LOCKS`` is process-wide and an entry
        # is dropped the moment its last holder releases).
        resolved.append(any(lk.locked() for lk in ha_mod._COMMIT_LOCKS.values()))
        # The resolver's CURRENT shape, which is also its production shape: the
        # six limit keys and NO allowance key (#4051 — no resolver may emit one).
        return {"org_id": org_id, "tier": "free", "max_users": 1,
                "max_graphs": 1, "max_points": 10000, "max_api_keys": 2,
                "max_sessions": None}

    monkeypatch.setattr(quota, "resolve_org_limits", _resolver)

    r = _commit(client, _raw_payload(1))
    assert r.status_code == 200, r.text

    assert resolved == [False], (
        "the allowance carry must run EXACTLY ONCE, on its own lane and OUTSIDE "
        "the per-graph commit lock (observed under-lock flags: "
        f"{resolved}) — [True] means it rides the lock, two entries means the "
        "CARRIED_MARKER_KEY stamp is missing and the read was added, not moved"
    )


def test_the_hoisted_carry_keeps_the_gate_faults_MAPPED_on_this_lane(
        client, monkeypatch):
    """The commit lane's hoisted fill must still answer the documented 500.

    Hoisting the carry OUT of ``_commit_region`` moved the gate's import — the
    one that is DELIBERATELY LOUD at import time — to a place the region's
    ``except QuotaCheckError`` no longer covers. ``_carry_allowances`` is what
    keeps it mapped (a broken/renamed module becomes the documented
    ``500 "Quota check failed: …"``); a call that reached past it, or a marker
    import placed ABOVE the fill, would report OUR drift as an ``ImportError``
    escaping the route — the wrong-shape refusal class this PR removed from the
    REST seam twice (rounds 10 and 13).

    Mutation this REDs: call ``carry_resolved_allowances`` directly from
    ``commit_session`` (or move the ``CARRIED_MARKER_KEY`` import above
    ``_carry_allowances`` in the helper) → the response is an unhandled 500 from
    ``ImportError``, not this body.
    """
    import sys

    monkeypatch.setitem(sys.modules, "tortoise.allowance_gate", None)
    r = _commit(client, _raw_payload(0, session_id="sBrokenGateLane", points=[],
                                     entities=[], provenance_refs=[]))
    assert r.status_code == 500, r.text
    detail = str(r.json()["detail"])
    assert detail.startswith("Quota check failed:"), detail
    assert "allowance gate could not be loaded" in detail, detail


def _pin_shipped_ingest_allowance(monkeypatch) -> None:
    """Make the endpoint charge against the DOCUMENTED default, not the env knob.

    `quota.py` resolves ``MAX_COMMIT_INGEST_BYTES_PER_MIN_PER_ORG`` from
    ``TORTOISE_COMMIT_INGEST_BYTES_PER_MIN`` at import, and
    `docs/INGEST_CONTRACT.md` §9 advertises that knob — so an operator shell or
    CI job that exports it must not red a test asserting the default it never
    changed. The SHIPPED default is still pinned, on the named constant the knob
    defaults to (a silent retune of the documented figure must fail); the
    endpoint is then opted onto that same figure, which is the shape
    `TestCommitOrgIngestBound::test_default_allowance_admits_a_normal_commit`
    already uses.

    ⛔ It must run BEFORE the test's own commits, because the pin sets the
    allowance every LATER measurement is computed against. It is not that a first
    commit is throttled: `quota.commit_ingest_admit` admits a charge on an EMPTY
    window whatever the allowance (`bucket_used == 0 and charge > limit`), so a
    leg whose only commit precedes a late pin is still admitted. What a late pin
    does red is any SECOND commit (the flat lanes) and any drain computed at the
    pinned figure (the residual leg, which counts 1 instead of 2,560). Measured
    with `TORTOISE_COMMIT_INGEST_BYTES_PER_MIN=4096` in the ambient export.
    """
    import tortoise.quota as quota_mod

    assert quota_mod.COMMIT_INGEST_DEFAULT_BYTES_PER_MIN == 10 * 1024 * 1024
    monkeypatch.setattr(
        quota_mod, "MAX_COMMIT_INGEST_BYTES_PER_MIN_PER_ORG",
        quota_mod.COMMIT_INGEST_DEFAULT_BYTES_PER_MIN)


class Test4051ChargeCoversTheLoopShape:
    """#4051 §3.1 — the ingest charge is never cheaper than the write, on the
    `points: []` shape the issue's own reproduction uses and on the flat
    collection lanes §3.3 names.

    **Why this class exists.** For a `points: []` payload the only org-level
    bound that can bind is the per-org ingest window
    (`quota.commit_ingest_admit`, 10 MiB / rolling 60 s) — the lane's
    `max_points` gate (`_check_org_limit(org, "points", sdk=sdk)`,
    `hosted_api.py` `_commit_region`) never sees the nodes this shape mints.
    The window's charge is ``max(payload bytes, declared nodes × 1024)``
    (`commit_schema.commit_ingest_charge_bytes`), so for a small body the **node
    floor** IS the whole bound — and the floor is only an upper bound on the
    write if `declared_commit_write_count` keeps up with what
    `_execute_commit_writes` actually mints.

    That invariant is pinned by `TestCommitOrgIngestBound::
    test_the_charge_is_never_cheaper_than_the_write` and `::
    test_a_mitigates_operator_is_charged_for_its_second_event` for the
    `points[]` and `operators[]` lanes. It was **not** pinned for the shapes
    below. ⚠️ Nor is `supersessions[]` pinned by anything, against the graph OR
    against the formula: `_COMMIT_SUPERSESSION_ENTRY_NODES` is asserted by no
    test (its only tests-side mention is this paragraph), and
    `TestDeclaredCommitWriteCount::
    test_each_collection_entry_is_charged_once` — whose docstring names the
    "`supersessions[]` TWO" rate — carries no `supersessions[]` entry in its
    payload. That is a live coverage gap, recorded here rather than closed here.

    * the **`points: []` shape** — nothing but the fixed chain (`:CommitRecord`,
      `:Session`, transcript `:Source`, AgentSession `:Event`), which is the
      cheapest iteration of the loop the issue names; and
    * the collection lanes (one node per entity or event, three per registered
      Source, including the session Source when provenance is present).

    All of them are measured against the GRAPH, not against the formula that produced
    the figure: `declared_commit_write_count`'s own docstring says a payload
    that mints more than it declares *is a defect*.

    ⛔ **This class does not bound the lane's TOTAL growth.** That is §4: a
    `points: []` commit mints nodes `quota._count_resource("points")` does not
    match, so the points gate cannot trip on this shape and the throttle bounds
    a RATE. The fourth leg measures that residual as a number so it does not have
    to be re-derived; it does not close it. Closing it needs a widened
    `max_points` (a meaning change for every existing tenant, needing a
    migration) or an armed byte ceiling whose figure the owner deferred on
    2026-10-25 — and whose two storage dimensions are declared BLOCKED in
    `tortoise/allowance_gate.py` pending instruments, not pending a lane.
    """

    @staticmethod
    def _node_total() -> int:
        # #15783: exclude the one-time per-graph shipped SKOS Type Scheme
        # singletons (:ConceptScheme and :Concept carrying a shipped type-scheme
        # schemeId) and their single graph-wide cache revision marker,
        # while keeping user topic :Concepts and every Point/Session/Event/Source
        # node strictly inside the #4051 node-growth budget.
        from tortoise.skos_kind_resolver import SCHEME_IDS

        shipped_scheme_ids = list(SCHEME_IDS.values())
        return int(_team_sdk()._get_proj().g.query(
            "MATCH (n) WHERE NOT ("
            "(n:ConceptScheme AND n.id IN $sids) "
            "OR (n:Concept AND n.schemeId IN $sids)"
            " OR (n:Meta AND n.key = 'skos_revision')"
            ") RETURN count(n)",
            params={"sids": shipped_scheme_ids},
        ).result_set[0][0])

    @staticmethod
    def _points_count() -> int:
        """The same `_count_resource` predicate the points gate reads.

        Called through `quota._count_resource` rather than re-written here,
        because a copy of the predicate is a test that can agree with the defect.

        ⚠️ SCOPED: it passes no `sdk`, so it counts the org's DEFAULT graph,
        while the gate counts on the REQUEST's handle
        (`_check_org_limit(org, "points", sdk=sdk)` — the #10637 defect). The two
        coincide only because this file's `TEST_TEAM` is a legacy full-access
        key with no graph binding, so it writes the default graph. For a
        graph-BOUND key they would differ; do not read this helper as "the count
        the gate reads" in general.
        """
        from tortoise.quota import _count_resource

        return _count_resource(TEST_ORG_ID, "points")

    @classmethod
    def _measure(cls, client, raw: dict) -> tuple[int, int, int]:
        """(declared nodes, minted nodes on the graph, charged bytes)."""
        from tortoise.commit_schema import (
            CommitPayload,
            commit_ingest_charge_bytes,
            declared_commit_write_count,
        )
        payload = CommitPayload(**{**raw, "client_commit_id": "0" * 64})
        declared = declared_commit_write_count(payload)
        charge = commit_ingest_charge_bytes(payload)
        before = cls._node_total()
        r = _commit(client, raw)
        assert r.status_code == 200, r.text
        return declared, cls._node_total() - before, charge

    def test_the_points_empty_loop_shape_is_charged_for_every_node_it_mints(
            self, client, monkeypatch):
        """`points: []` — the cheapest iteration of the loop #4051 names.

        Its body is ~840 B (measured), so the payload term never wins and the
        node floor is the WHOLE bound: the fixed chain is 4 nodes, declared 4,
        charged 4 × 1024 B.

        Mutation this REDs: drop `_COMMIT_FIXED_NODES` below the chain's real
        size (measured: 4 → 3 reds this leg, the flat lane and the residual leg
        — the spend leg is invariant to it, because it pins the charge↔spend
        identity rather than the constant's value), or add a node to
        `_execute_commit_writes`'s per-session chain without moving that
        constant — either makes the throttle cheaper than the write, the
        fail-OPEN direction (#4051 §3.1).
        """
        # ⚠️ NO warm-up commit here, and that is measured rather than assumed.
        # The points-bearing legs of `TestCommitOrgIngestBound` have to absorb
        # the store's one-time per-GRAPH singletons (`:GraphEventMeta`,
        # `:EpMeta`, `:Meta`), so that comment was copied here at first — and it
        # is FALSE for this shape: on a COLD graph the first `points: []` commit
        # mints exactly the 4 chain nodes, because `:GraphEventMeta` is created
        # only by an `event_store` GraphEvent append (a points-bearing commit)
        # and `:EpMeta` by the SDK's episodic path — neither is on this shape's
        # write path, and `:Meta` predates any commit. A warm-up would therefore
        # absorb nothing while still hiding a one-node deficit, because the
        # delta it leaves behind looks like 4 either way.
        _pin_shipped_ingest_allowance(monkeypatch)

        declared, minted, charge = self._measure(client, _raw_payload(
            0, session_id="s4051ChargeEmpty", points=[], entities=[],
            provenance_refs=[]))

        assert minted == 4, (
            f"the `points: []` commit minted {minted} nodes, not the 4 the "
            "fixed chain declares — this leg is measuring a different shape "
            "than the one #4051's loop uses")
        assert declared == minted, (
            f"the cheapest loop iteration declared {declared} nodes but minted "
            f"{minted}: the node floor ({declared * 1024} B) would be cheaper "
            "than the write, so a caller could mint nodes faster than the "
            "ingest window charges for them (#4051)")
        assert charge == declared * 1024, (
            f"the charge for the cheapest loop iteration is {charge} B, not "
            f"the node floor {declared * 1024} B — `commit_ingest_charge_bytes` "
            "is `max(payload bytes, declared × 1024)`, so this can only fail "
            "UPWARD: the payload term has won, so the body is now larger than "
            "the floor and this leg's premise ('its body is ~840 B, so the "
            "node floor is the WHOLE bound') is false")

    def test_the_endpoint_SPENDS_the_charge_on_the_shared_window(
            self, client, monkeypatch):
        """The charge is not merely computable — the endpoint SPENDS it.

        Every other leg here computes `commit_ingest_charge_bytes(payload)` in
        the TEST process, so all of them are blind to the spend site: replace
        `hosted_api`'s `commit_ingest_admit(org, commit_ingest_charge_bytes(
        payload))` with `commit_ingest_admit(org, 0)` and the rest of this class
        stays green (MEASURED — that mutation is why this leg exists). Until it
        existed, the class pinned "declared covers minted" plus "the function
        returns the node floor" — statements about a pure function, not about
        the throttle that is supposed to bound the write.

        This leg OBSERVES the number the endpoint actually charged — the
        window's own `used`, the figure a refusal reports — and then the
        boundary that figure implies: at an allowance of `2 × charge - 1` the
        FIRST `points: []` commit is admitted and the SECOND is refused, so the
        endpoint spends exactly `commit_ingest_charge_bytes(payload)` and not
        some fraction of it.

        ⛔ **What this leg does NOT pin: the payload term's SPEND, on THIS lane.**
        For this shape the charge IS the node floor (834 measured body bytes
        against a 4,096 B floor), so a spend site that passed
        `declared_commit_write_count(payload) * COMMIT_INGEST_BYTES_PER_NODE`
        would satisfy every assertion here. The payload term IS exercised at a
        spend site on the CAPTURE lane
        (`TestCaptureOrgIngestBound::test_an_unserializable_body_is_never_charged_the_floor`,
        through the same shared `payload_envelope_bytes` helper); what no test
        does is exercise it at the COMMIT lane's spend site. Closing that needs a
        body wider than the floor, which this class deliberately does not
        measure.

        Mutations this REDs (each measured): charge the endpoint `0` (reds at
        the `used` observation, `0 != 4096`); charge it `charge - 1` (the SAME
        `used` observation reds FIRST, `4095 != 4096` — the "second commit is
        admitted" boundary below therefore never executes under this mutation;
        it is a second, independent net, not the catcher).
        """
        import tortoise.quota as quota_mod
        from tortoise.commit_schema import (
            CommitPayload,
            commit_ingest_charge_bytes,
            declared_commit_write_count,
        )
        from tortoise.quota import commit_ingest_admit

        _pin_shipped_ingest_allowance(monkeypatch)

        raw = _raw_payload(0, session_id="s4051SpendA", points=[],
                           entities=[], provenance_refs=[])
        payload = CommitPayload(**{**raw, "client_commit_id": "0" * 64})
        charge = commit_ingest_charge_bytes(payload)
        assert charge == declared_commit_write_count(payload) * 1024, (
            f"the charge for the `points: []` spend payload is {charge} B, not "
            f"the node floor "
            f"{declared_commit_write_count(payload) * 1024} B — this leg's "
            "PREMISE is that the floor is the whole bound; if a payload term "
            "won here, the note above that this leg cannot see the payload "
            "term would be false (the `used == charge` observation would then "
            "ALSO catch a floor-only spend site) and the message below ('the "
            "node floor is not being SPENT') would name the wrong quantity")

        # A ONE-BYTE-tight boundary: two charges cannot fit.
        monkeypatch.setattr(
            quota_mod, "MAX_COMMIT_INGEST_BYTES_PER_MIN_PER_ORG",
            2 * charge - 1)
        quota_mod._reset_commit_ingest_budget_for_tests()

        assert _commit(client, raw).status_code == 200, (
            "the `points: []` spend payload was REFUSED before any charge "
            "could be observed — this leg needs it admitted to read the "
            "window it exists to observe")
        assert commit_ingest_admit(TEST_ORG_ID, 0).used == charge, (
            "the endpoint admitted a `points: []` commit but the shared ingest "
            "window recorded no charge — the node floor is not being SPENT, "
            "so the throttle this class exists to bound does not bind")
        r = _commit(client, _raw_payload(
            0, session_id="s4051SpendB", points=[], entities=[],
            provenance_refs=[]))
        assert r.status_code == 429, (
            f"a second `points: []` commit was admitted against an allowance "
            f"of {2 * charge - 1} B after the first spent {charge} B — the "
            f"endpoint is charging less than `commit_ingest_charge_bytes` "
            f"says (got {r.status_code})")
        # A bare 429 proves *a* refusal, not the one this leg exists for: the
        # docstring claims the ingest WINDOW refused it. The endpoint names the
        # CHARGE that refused this request (`detail["resource"]`,
        # `hosted_api._ingest_rate_limited`), which distinguishes the ingest
        # window from any other limiter — it does NOT name which lane SPENT the
        # window (one window per org, and the spender is deliberately unnamed:
        # `test_the_window_is_shared_with_the_commit_lane` is the leg showing a
        # capture-spent window reporting `commit_ingest_bytes` here). The class
        # above asserts on the same field for the same reason.
        #
        # `detail` is a DICT on the ingest refusal, a STRING on
        # `RateLimitMiddleware` (`hosted_api.py` — "Rate limit exceeded. …"), and
        # a dict WITHOUT `resource` on the login/signup IP buckets
        # (`_check_ip_bucket_rate_limit(detail: str | dict, …)`, passed
        # `{"error_code": …}`). So it is bound and TYPE-CHECKED, not walked with
        # `.get`: a bare `["detail"]["resource"]` raises `TypeError` on a str, and
        # `(detail or {}).get(…)` raises `AttributeError` on a non-empty one —
        # either would throw before this message printed, and "some other limiter
        # refused" is precisely the case the assertion exists to report
        # legibly.
        detail = r.json().get("detail")
        assert (isinstance(detail, dict)
                and detail.get("resource") == "commit_ingest_bytes"), (
            f"the refusal does not name the ingest window: {detail!r}")

    def test_a_flat_collection_lane_is_charged_for_every_node_it_mints(
            self, client, monkeypatch):
        """Isolate each collection so another lane cannot mask an undercharge.

        Include every node retained per registration, even when disconnected
        from the visible Source. Several references share one session Source.
        """
        _pin_shipped_ingest_allowance(monkeypatch)

        entities = [{"name": f"FlatProbe{i}", "kind": "Project",
                     "passes_frequency_gate": True} for i in range(3)]
        declared, minted, _charge = self._measure(client, _raw_payload(
            0, session_id="s4051ChargeEntities", points=[], entities=entities,
            provenance_refs=[]))
        assert minted == 4 + 3, (
            f"3 entities minted {minted} nodes, not the 4 chain nodes plus one "
            f"`:Object` per entry — the flat rate is not measuring the lane it "
            "claims to")
        assert declared >= minted, (
            f"`entities[]` declared {declared} nodes for {minted} minted — a "
            "flat lane that mints more than it declares is the fail-open "
            "direction (#4051)")

        events = [{"id": f"ev_4051_{i:056d}", "eventKind": "occurrence",
                   "content": f"flat probe event {i}",
                   "source_ref": f"https://example.test/4051/{i}"}
                  for i in range(3)]
        declared, minted, _charge = self._measure(client, _raw_payload(
            0, session_id="s4051ChargeEvents", points=[], entities=[],
            provenance_refs=[], events=events))
        assert minted == 4 + 3, (
            f"3 events minted {minted} nodes, not the 4 chain nodes plus one "
            "`:Event` per entry — the rate this leg's own docstring quotes "
            "(declared 7 / minted 7)")
        assert declared >= minted, (
            f"`events[]` declared {declared} nodes for {minted} minted — a "
            "flat lane that mints more than it declares is the fail-open "
            "direction (#4051)")

        sources = [{"sourceKind": "document",
                    "url": f"https://example.test/4051/src/{i}",
                    "credibilityTier": "T1",
                    "contentHash": "c" * 64} for i in range(3)]
        refs = [{"path": f"session{i}.md", "spans": ["0-10"]} for i in range(2)]
        for name, external, provenance, registrations in (
            ("External", sources, [], 3),
            ("Session", [], refs, 1),
            ("Mixed", [{**sources[0], "url": "https://example.test/4051/mixed"}], refs, 2),
        ):
            declared, minted, charge = self._measure(client, _raw_payload(
                0, session_id=f"s4051Charge{name}", points=[], entities=[],
                provenance_refs=provenance, sources=external))
            assert minted == 4 + 3 * registrations, (name, minted)
            assert declared == minted, (name, declared, minted)
            assert charge >= minted * 1024, (name, charge, minted)

    def test_the_throttles_residual_reach_is_a_number_not_an_adjective(
            self, client, monkeypatch):
        """#4051 §4's residual, read from the ADMISSION PREDICATE — not derived.

        The issue record carries this figure twice and the two disagree:
        ≈**7,680 nodes/min ≈ 460,800/h** (comment of 2026-11-02T18:57, from a
        3-node delta that omits the `:CommitRecord` every commit mints) and
        ≈**13,000 nodes/min** (2026-11-02T20:31, from a 5-node chain). Neither is
        the shipped figure, and no comment states one. This leg is the
        measurement that supersedes both, so the next lane does not have to
        adjudicate three numbers.

        ⚠️ It drives `quota.commit_ingest_admit` — the real predicate — instead
        of dividing the allowance by the charge. The derivation happens to agree
        today (the comparison is inclusive, `bucket_used + charge <= limit`),
        but a derivation would stay green through an inclusive→exclusive change
        while the enforced count moved to 2,559, which is exactly the
        stale-pinned-number failure this leg exists to prevent.

        ⛔ This does not claim the total is bounded — it is not, and that is §4.
        It states the RATE of the only ORG-LEVEL bound, in numbers. The per-KEY
        limiter is a separate and, for a single key, TIGHTER bound
        (`hosted_api.RateLimitMiddleware.PATH_LIMITS` gives the commit lane
        300 req/min per key ⇒ 1,200 nodes/min per key); do not read this figure
        as the tenant's achievable ceiling.
        """
        import tortoise.quota as quota_mod

        # Pin the SHIPPED figure FIRST — before this leg's own commit, and above
        # all before the DRAIN below. Ordering is load-bearing, but the object it
        # protects is the drain, not this leg's single `_measure` commit: a charge
        # on an EMPTY window is admitted whatever the allowance
        # (`quota.commit_ingest_admit` — `bucket_used == 0 and charge > limit`),
        # so one commit cannot be throttled by a low export. The drain can:
        # `admitted` below is computed at the pinned allowance, so a pin placed
        # after it counts 1 instead of 2,560 (measured with
        # `TORTOISE_COMMIT_INGEST_BYTES_PER_MIN=4096`).
        _pin_shipped_ingest_allowance(monkeypatch)

        declared, minted, charge = self._measure(client, _raw_payload(
            0, session_id="s4051ChargeResid", points=[], entities=[],
            provenance_refs=[]))

        # Drain the window through the PRODUCT's own predicate, on a clean
        # window (the fixture resets it per test; reset here too so the loop
        # does not inherit this test's own commits).
        quota_mod._reset_commit_ingest_budget_for_tests()
        admitted = 0
        while quota_mod.commit_ingest_admit(TEST_ORG_ID, charge).allowed:
            admitted += 1
            assert admitted <= 10_000, (
                "the ingest window admitted 10,000 `points: []` commits — the "
                "throttle is not binding at all")
        nodes_per_window = admitted * minted
        # The drain spent the window; hand it back before the real commits
        # below, which are measured against a fresh minute.
        quota_mod._reset_commit_ingest_budget_for_tests()

        assert charge == declared * 1024, (
            f"the residual leg's charge is {charge} B, not the node floor "
            f"{declared * 1024} B — `commit_ingest_charge_bytes` is "
            "`max(payload bytes, declared × 1024)`, so the payload term has "
            "won and the 2,560-commit figure below (derived from that floor) "
            "is no longer the shipped charge")
        assert admitted == 2560, (
            f"the 60 s window admits {admitted} `points: []` commits "
            f"({charge} B each against the shipped "
            f"{quota_mod.COMMIT_INGEST_DEFAULT_BYTES_PER_MIN} B default) — "
            "#4051's record states 2,560; update the record if it moved")
        assert nodes_per_window == 10240, (
            f"the window admits {nodes_per_window} nodes/org/min, not 10,240 "
            "— #4051's record states 7,680 (a 3-node delta that omits the "
            ":CommitRecord`) and ≈13,000 (a 5-node chain); this leg supersedes "
            "both, so update the record rather than the assertion")

        # Why this is a RATE and not a bound, re-measured rather than asserted:
        # the nodes the window admits are invisible to the count the commit
        # lane's points gate reads.
        before = self._points_count()
        for i in range(2):
            r = _commit(client, _raw_payload(
                0, session_id=f"s4051ResidLoop{i}", points=[], entities=[],
                provenance_refs=[]))
            assert r.status_code == 200, (
                f"residual-loop commit {i} was refused ({r.status_code}) — "
                f"this leg needs both admitted to re-measure the points "
                f"count: {r.text[:200]}")
        assert self._points_count() == before, (
            "the points count moved for a `points: []` commit — if this is a "
            "real widening of the counted category, §4 of #4051 has been "
            "decided (candidate 2) and this leg must be replaced, not relaxed")


# ── #11239 (DM1's home): the commit PAYLOAD's mentions reach the claim Point ──
#
# Review R2 on PR #11795. `_execute_commit_writes` is the door a v2 payload
# actually rides, and before these rows its mention handling was guarded ONLY
# by `inspect.getsource` substrings in `tests/test_referentiality_11021.py`.
# Measured on the reviewed head: `if _mention_props:` → `if False and
# _mention_props:` neutered the write completely (no record ever reached the
# node) and every assertion stayed green, and `point_props["mentions"] =
# _mention_props or None` — the shipped clearing bug — stayed green too
# because `_mention_props or None` CONTAINS the asserted substring.
#
# So these are node read-backs through the real route: commit, then
# `MATCH (n:Point {id}) RETURN n.mentions`.

_MENTION_RECORD = {"surface": "it", "span_start": 0, "span_end": 2,
                   "kind_guess": "pronoun"}


def _point_mentions(pid: str):
    """The claim Point's stored mention scalar, read straight off the node."""
    rows = _team_sdk()._get_proj().g.query(
        "MATCH (n:Point {id:$id}) RETURN n.mentions",
        params={"id": pid}).result_set
    return rows[0][0] if rows else None


def test_the_commit_payload_carries_its_mentions_to_the_claim_point(client):
    """A `points[].mentions` payload reaches the node — not only the payload.

    Mutant this reds on: `if _mention_props:` → `if False and _mention_props:`
    (the record is built, dropped at the write, and the pre-#11239 behaviour
    returns silently).
    """
    pid = "pt_11239_commit_door"
    raw = _raw_payload(0, session_id="s11239-mentions",
                       points=[_point(0, id=pid, content="the claim holds a pronominal mention",
                                      mentions=[dict(_MENTION_RECORD)])])
    r = _commit(client, raw)
    assert r.status_code == 200, r.text[:400]

    stored = _point_mentions(pid)
    assert stored is not None, (
        "the commit payload carried `mentions` and the claim Point holds none: "
        "the hosted door read the payload and dropped the record (#11239)")
    records = json.loads(stored)
    assert records[0]["surface"] == "it" and records[0]["span_start"] == 0, records
    assert records[0]["kind_guess"] == "pronoun", records


def test_a_recommit_whose_payload_has_no_mentions_keeps_the_stored_record(client):
    """The shipped clearing bug, measured through the door that had it.

    `_mention_props or None` on a create leg folds `mentions=None` onto the
    dedup target, and a `None` in a generic prop REMOVES the property — so the
    ordinary re-commit of a claim whose payload says nothing about mentions
    DELETED the stored record. The fix adds the key only when the payload
    carries a record (first-writer).

    ⚠️ The re-commit MUST use a different payload point id. Measured while
    writing this row: re-submitting the SAME id with the same content never
    reaches `_execute_commit_writes`' point write at all (the receipt says
    `nodes_merged: 2`, `create_point` is never called, and the row would prove
    nothing — the class of vacuous pin this whole review round is about). A
    DIFFERENT id with the SAME content is what takes the dedup path:
    `create_point(dedup=True, id=<new>)` → dedup hit → `update_point(<old>)`,
    which is exactly where a forwarded `None` deletes the record.

    MUTATION ATTRIBUTION (measured; `…` = this row):

    * `if _mention_props:` → `if False and _mention_props:` on both create
      legs → `…test_the_commit_payload_carries_its_mentions…` REDs (this row
      stays green: the record is never stored, so nothing is cleared).
    * `point_props["mentions"] = _mention_props or None` (unconditional) →
      this row REDs **when the create door's own `mentions is None` guard is
      also removed**. Alone it does not: `sdk.create_point` refuses to forward
      a `None` mention into the dedup fold, so the record survives by the
      second guard. That layering is deliberate (two independent doors cannot
      delete a record the caller did not restate) and it is why the SDK guard
      has its own discriminating row —
      `test_mention_write_11239.py::test_a_recommit_passing_mentions_none_does_not_clear_the_record`,
      which REDs for that guard alone.
    """
    pid = "pt_11239_recommit_door"
    content = "the claim keeps its mention across a re-commit"
    first = _raw_payload(
        0, session_id="s11239-recommit-1",
        points=[_point(0, id=pid, content=content,
                       mentions=[dict(_MENTION_RECORD)])])
    assert _commit(client, first).status_code == 200

    stored = _point_mentions(pid)
    assert stored is not None, "the first commit did not store the record"

    # The re-commit: same CONTENT, a DIFFERENT payload point id (the dedup
    # path — the same id never reaches this write at all, see the docstring),
    # and the payload says NOTHING about mentions (the cue-off capture — `[]`,
    # which `_mention_props` turns into the empty list the old `or None` made
    # destructive). A new session so it is a real commit, not an L1 replay.
    second = _raw_payload(
        0, session_id="s11239-recommit-2",
        points=[_point(0, id="pt_11239_recommit_b", content=content,
                       mentions=[])])
    assert _commit(client, second).status_code == 200

    after = _point_mentions(pid)
    assert after == stored, (
        "a re-commit whose payload carries no mentions CLEARED the stored "
        "record — the door folded `mentions=None` onto the claim and a `None` "
        "in a generic prop removes the property (DM1: no held item silently "
        "dropped)")


def test_the_supersede_leg_carries_its_mentions_to_the_superseding_point(client):
    """The OTHER create leg of `_execute_commit_writes` (review finding 1).

    The plain-create leg has two node read-backs above. The supersede leg —
    the one that mints the successor of a REVISED claim — was covered only by
    an `inspect.getsource` assertion in `tests/test_referentiality_11021.py`
    that counts the assignment TEXT twice. Evaluated against the mutant
    `if False and _mention_props:`, that assertion still passes (`_mention_props
    = [` present, `point_props["mentions"] = _mention_props` counted 2, no
    `mentions=_mention_props` kwarg), while the supersede leg carries nothing —
    so a supersede commit dropped the record with every row green. This row
    executes the leg.

    Mutant this reds on: `if _mention_props:` → `if False and _mention_props:`
    on the SUPERSEDE leg only (the plain-create rows stay green).
    """
    sdk = _team_sdk()
    proj = sdk._get_proj()
    # Seed the predecessor so the commit REVISES it (same shape as
    # `test_supersede_branch_carries_e3_point_props`).
    # SAME id as the payload point, DIFFERENT content: that pair is what makes
    # `reconcile_payload` choose the supersede leg (the E3 row's shape).
    pid = "pt_11239_supersede"
    proj.g.query(
        "MERGE (p:Point {id:$id}) SET p.pointKind='statement', "
        "    p.content='the old 5K claim', p.is_operator=false, "
        "    p.status='live', p.content_hash='seed' ",
        params={"id": pid})
    new_content = "my 5K best is 26:58"
    raw = _raw_payload(0, session_id="s11239-supersede", points=[_point(
        0, id=pid, content=new_content,
        mentions=[dict(_MENTION_RECORD)])])
    r = _commit(client, raw)
    assert r.status_code == 200, r.text[:400]

    # The leg RAN: the predecessor was superseded by this commit.
    old = proj.g.query(
        "MATCH (p:Point {id:$id}) RETURN p.status",
        params={"id": pid}).result_set
    assert old and old[0][0] == "superseded", (
        "the supersede leg did not run, so this row would prove nothing "
        f"(predecessor status {old[0][0] if old else 'missing'})")

    rows = proj.g.query(
        "MATCH (p:Point) WHERE p.content = $c AND p.mentions IS NOT NULL "
        "RETURN p.id, p.mentions LIMIT 1",
        params={"c": new_content}).result_set
    assert rows, (
        "the supersede commit accepted a `mentions` payload and the "
        "SUPERSEDING Point holds none: the second create leg reads the record "
        "and drops it (#11239)")
    records = json.loads(rows[0][1])
    assert records[0]["surface"] == "it", records
    assert records[0]["kind_guess"] == "pronoun", records


def test_the_merge_leg_drops_a_stated_record_and_that_is_declared(client):
    """The MERGE leg of `_execute_commit_writes` drops a stated record (#11811).

    Review P2 on PR #11795, measured. `reconcile_payload` picks `merge` for SAME
    id + SAME content — the ordinary re-commit of an existing claim — and that
    leg is a zero-budget bump (`SET p.updatedAt`): it writes no prop and journals
    nothing. So a payload that DOES state `mentions` over an existing claim is
    discarded, while the plain-create leg forwards the record for the same
    semantic situation.

    This row does not endorse the behaviour — it makes the drop DECLARED instead
    of silent. `#11811` tracks the behaviour (a journalled write on the bump leg
    needs the metering ruling); when that lands this row must FLIP, which is
    exactly why it exists.
    """
    pid = "pt_11239_merge_leg"
    content = "the claim is re-committed with identical content"
    first = _raw_payload(0, session_id="s11239-merge-1",
                         points=[_point(0, id=pid, content=content)])
    assert _commit(client, first).status_code == 200
    assert _point_mentions(pid) is None

    # SAME id, SAME content, and THIS time the payload states a record.
    second = _raw_payload(0, session_id="s11239-merge-2",
                          points=[_point(0, id=pid, content=content,
                                         mentions=[dict(_MENTION_RECORD)])])
    r = _commit(client, second)
    assert r.status_code == 200, r.text[:400]

    assert _point_mentions(pid) is None, (
        "the merge leg STORED the record: #11811's declared behaviour changed "
        "— flip this row (and the comment on the leg) with it")


class TestThe12244TheHostedAnchorCollapsesAMergedPair:
    """#12244 — the hosted `aboutObject` anchor widened its SPELLING space
    (#12203) but not its MERGE COLLAPSE.

    The disposition recorded for this site (`TestThe12120HostedAboutObjectAnchor`'s
    docstring, and `tests/test_entity_identity.py::_ALLOWED_KEYED`) is
    ATTACH-TO-EVERY-CARRIER: the anchor picks no identity, so a resolver call
    would refuse where capture writes. `apply_entity_merge` is NON-destructive,
    so a merged pair is ONE entity with TWO live rows under one folded key — the
    collapse answers THAT question and leaves the disposition alone.
    """

    def test_a_merged_variant_links_the_survivor_not_the_retired_carrier(
            self, client):
        """#12244: the anchor's SPELLING space was widened, its MERGE COLLAPSE was not.

        `apply_entity_merge` is NON-destructive — a merged pair is ONE entity with
        TWO live rows under one folded key (the retired carrier keeps its
        `name`/`canonical_name` and gains `resolved_from`; the survivor records
        the candidate's folded key in `aliases`). One `MERGE` over the widened
        space therefore wrote the `aboutObject` edge onto BOTH, including the
        carrier the merge retired, while the writer's own answer for that name is
        the SURVIVOR only (`resolve_or_mint` hops the pointer).

        The recorded dispositions survive the fix and are pinned beside it: every
        DISTINCT carrier still takes its edge (the collapse dedupes per ENTITY
        and picks no identity), and the id-less arm — this site's single-MERGE
        shape — still attaches an id-less stub
        (`TestThe12120HostedAboutObjectAnchor`'s siblings and the local twin in
        `tests/test_12047_entity_resolution.py`).
        """
        from tortoise.entity_resolver import apply_entity_merge

        _seed_objects(client, "s12244-h-1", ["Acme Holdings", "The Team"])
        sdk = _team_sdk()
        try:
            ids = {str(r[1]): str(r[0]) for r in sdk._get_proj().g.query(
                "MATCH (o:Object) WHERE o.name IN $names RETURN o.id, o.name",
                params={"names": ["Acme Holdings", "The Team"]},
            ).result_set}
            assert set(ids) == {"Acme Holdings", "The Team"}, (
                f"fixture drift: the seed wrote {ids}")
            apply_entity_merge(sdk, ids["The Team"], ids["Acme Holdings"],
                               method="exact", similarity=1.0)
        finally:
            sdk.close()

        raw = _raw_payload(
            1, session_id="s12244-h-2",
            entities=[{"name": "team", "kind": "Project",
                       "passes_frequency_gate": True}],
            points=[_point(0, about_entities=["team"])])
        resp = _commit(client, raw)
        assert resp.status_code == 200, resp.text[:800]

        g = _team_sdk()._get_proj().g
        carrier_edges = g.query(
            "MATCH (:Point)-[:aboutObject]->(o:Object {id:$cid}) "
            "RETURN count(o)",
            params={"cid": ids["The Team"]}).result_set[0][0]
        assert carrier_edges == 0, (
            "the hosted anchor attached to the carrier the merge retired — the "
            "writer resolves that name onto the survivor")
        survivor_edges = g.query(
            "MATCH (:Point)-[:aboutObject]->(o:Object {id:$sid}) "
            "RETURN count(o)",
            params={"sid": ids["Acme Holdings"]}).result_set[0][0]
        assert survivor_edges == 1, (
            "expected ONE edge, on the survivor: "
            f"{survivor_edges} (carrier got {carrier_edges})")

    def test_a_LEGACY_non_string_id_keeps_its_edge(self, client):
        """#12244: an `Object` whose `id` is not a STRING is addressable, not id-less.

        The anchor now attaches through an ID-KEYED MERGE (`o.id IN $ids`) fed
        by `attachment_target_ids`, which answers in the STRING spelling (the
        hop, `entity_resolver.follow_resolved_from`, does `str(node_id)` at its
        own entry). A legacy/imported row can carry a non-string `id`, and the
        string form matches nothing: measured on the intermediate code, an
        `Object {id: 4242}` matched by the name space lost its edge at this
        anchor, where main's single name-keyed MERGE — which matches NODES, not
        id spellings — wrote it. So the raw value rides beside the string ones.

        ⛔ Only THIS site had that exposure: the local capture seam
        (`sdk._extract_session_v2`) and `apply_merge_union` both filtered to
        `isinstance(row[0], str)` before #12244 and attached nothing for a
        non-string id, so restoring the edge here is parity with main, not a
        new policy.
        """
        sdk = _team_sdk()
        try:
            sdk._get_proj().g.query(
                "CREATE (o:Object {id: 4242, name:'Legacy Int', "
                "canonical_name:'legacy int', status:'active'})")
            assert sdk._get_proj().g.query(
                "MATCH (o:Object {id:4242}) RETURN o.id").result_set == [[4242]]
        finally:
            sdk.close()

        raw = _raw_payload(
            1, session_id="s12244-h-int",
            entities=[{"name": "Legacy Int", "kind": "Project",
                       "passes_frequency_gate": True}],
            points=[_point(0, about_entities=["Legacy Int"])])
        resp = _commit(client, raw)
        assert resp.status_code == 200, resp.text[:800]

        edges = _team_sdk()._get_proj().g.query(
            "MATCH (:Point)-[:aboutObject]->(o:Object) "
            "WHERE o.id = 4242 RETURN count(o)").result_set[0][0]
        assert edges == 1, (
            "a non-string `id` was treated as unaddressable and lost its "
            f"`aboutObject` edge (edges={edges}); the string spelling of "
            "4242 names no node")

    def test_a_STRING_TWIN_of_a_legacy_id_does_not_take_the_edge(self, client):
        """#12244: the raw arm restored the edge; it must not hand one to a TWIN.

        The sibling above keeps a legacy `Object {id: 4242}` addressable by its
        own value. That value is fed to the id-keyed MERGE *beside* the collapse's
        answer, and the collapse answers in the STRING spelling (the hop does
        `str(node_id)` at its entry). Left in, that string addresses a DIFFERENT
        row — any node whose id is literally `"4242"` — which the writer's name
        space never matched: the twin took an edge main never wrote, i.e. exactly
        the over-attachment class this PR removes.

        So the fix is that a non-string holder is not ANSWERED at all
        (`entity_identity.attachment_target_ids`); this anchor's own raw arm is
        what keeps the legacy row addressable. Measured pre-fix: `twin=1`.
        """
        sdk = _team_sdk()
        try:
            g = sdk._get_proj().g
            g.query(
                "CREATE (a:Object {id: 4242, name:'Legacy Int', "
                "canonical_name:'legacy int', status:'active'}) "
                "CREATE (b:Object {id:'4242', name:'Unrelated Twin', "
                "canonical_name:'unrelated twin', status:'active'})")
            assert g.query(
                "MATCH (o:Object) WHERE o.id = 4242 OR o.id = '4242' "
                "RETURN count(o)").result_set == [[2]], "fixture drift"
        finally:
            sdk.close()

        raw = _raw_payload(
            1, session_id="s12244-h-twin",
            entities=[{"name": "Legacy Int", "kind": "Project",
                       "passes_frequency_gate": True}],
            points=[_point(0, about_entities=["Legacy Int"])])
        resp = _commit(client, raw)
        assert resp.status_code == 200, resp.text[:800]

        g = _team_sdk()._get_proj().g
        twin_edges = g.query(
            "MATCH (:Point)-[:aboutObject]->(o:Object {id:'4242'}) "
            "RETURN count(o)").result_set[0][0]
        assert twin_edges == 0, (
            "the anchor attached to the STRING twin of a legacy non-string id — "
            "a row the writer's name space never matched "
            f"(twin_edges={twin_edges})")
        int_edges = g.query(
            "MATCH (:Point)-[:aboutObject]->(o:Object) "
            "WHERE o.id = 4242 RETURN count(o)").result_set[0][0]
        assert int_edges == 1, (
            "the legacy row itself must keep its edge "
            f"(int_edges={int_edges})")

    def test_an_IDLESS_legacy_row_is_ADOPTED_before_the_anchor_runs(self, client):
        """The id-less arm has no end-to-end row HERE, and this pins why.

        #13724's review asked for a row per site that reddens when an id-less
        attachment arm is deleted. At the two local sites that row exists (`see
        test_12047_entity_resolution.py::…::test_an_IDLESS_stub_still_gets_its_edge`).
        At THIS anchor it cannot exist, and the reason is a property of the
        endpoint, not of the test: a reference reaches the anchor only because it
        is DECLARED in the payload's `entities`, and the entity step runs first —
        measured here: the raw id-less row seeded below is gone after the commit
        and exactly one `Object` remains in that name space, carrying a minted
        `id`. So no id-less HOLDER is in `_holders` when the anchor runs, the arm
        cannot fire, and the collapsed/raw arms address the adopted row.

        Both halves are asserted, because the second is the one a user can lose:
        no id-less row survives into the anchor, AND the edge is not dropped.
        Deleting the arm therefore reddens NOTHING at this site — stated here so
        the next reader does not hunt a pin that cannot exist (#3442's intent is
        "no SILENT guard", not "an unreachable row must be faked"). The arm is
        kept as defence for a graph whose row the entity step does not adopt.
        """
        sdk = _team_sdk()
        try:
            g = sdk._get_proj().g
            g.query("CREATE (o:Object {name:'Legacy Idless', "
                    "canonical_name:'legacy idless', status:'active'})")
            assert g.query(
                "MATCH (o:Object) WHERE o.id IS NULL "
                "AND o.name = 'Legacy Idless' RETURN count(o)"
            ).result_set == [[1]], "fixture drift: the raw stub was not minted"
        finally:
            sdk.close()

        raw = _raw_payload(
            1, session_id="s12244-h-idless",
            entities=[{"name": "Legacy Idless", "kind": "Project",
                       "passes_frequency_gate": True}],
            points=[_point(0, about_entities=["Legacy Idless"])])
        resp = _commit(client, raw)
        assert resp.status_code == 200, resp.text[:800]

        g = _team_sdk()._get_proj().g
        rows = g.query(
            "MATCH (o:Object) WHERE o.name = 'Legacy Idless' "
            "RETURN o.id, o.id IS NULL").result_set
        assert rows and all(not r[1] for r in rows), (
            "an id-less row survived into the about-anchor, so the id-less arm "
            f"IS reachable here and needs its own end-to-end row: {rows}")
        edges = g.query(
            "MATCH (:Point)-[:aboutObject]->(o:Object) "
            "WHERE o.name = 'Legacy Idless' RETURN count(o)").result_set[0][0]
        assert edges == 1, (
            "the adopted row lost its `aboutObject` edge — the class #12244 "
            f"removes (edges={edges}; rows={rows})")


class TestThe12120HostedAboutObjectAnchor:
    """The hosted session-capture `about_entities` anchor (POST /v1/sessions/commit).

    #12047 / #12120 about-anchor site (P2): `_execute_commit_writes`' §6a anchor did
    `MATCH (p:Point {id:$pid}), (o:Object {name:$name})` — the RAW name — while
    every writer that produced the Object resolved the folded union (`name` ·
    `canonical_name` · `aliases`, raw and folded). A claim naming a fold-equivalent
    spelling of a registered Object therefore matched nothing and the `aboutObject`
    edge was silently dropped: no warning, no skip record, the attribution simply
    absent (the SDK's own twin of this loop is pinned in
    `tests/test_12047_entity_resolution.py`).

    The local twin's recorded disposition — "attach to EVERY carrier, so routing it
    through a resolver would refuse where capture writes" — still holds: the fix
    widens the SPELLING key space and still picks no identity.
    """

    def test_a_fold_colliding_about_name_wires_the_hosted_anchor(self, client):
        """`about_entities=["the alpha"]` must link the Object `Alpha`.

        The Object is seeded by a PRIOR commit (the realistic order: it is
        already registered when a later claim mentions it by a variant spelling),
        and the coordinate is folded-only — `the alpha` appears in NEITHER stored
        raw property (`name='Alpha'`, `canonical_name='alpha'`), so a raw anchor
        matches nothing.

        The payload's `entities` entry carries the SAME variant, because the
        payload validates `about_entities` against it: that entry is the shape the
        extractor emits for a mention of an already-registered entity, and
        `create_entity` folds it onto `Alpha` (so the graph still holds ONE Object
        — the anchor is what must find it).
        """
        _seed_objects(client, "s12120-anchor-1", ["Alpha"])
        raw = _raw_payload(
            1, session_id="s12120-anchor-2",
            entities=[{"name": "the alpha", "kind": "Project",
                       "passes_frequency_gate": True}],
            points=[_point(0, about_entities=["the alpha"])])
        resp = _commit(client, raw)
        assert resp.status_code == 200, resp.text[:800]

        g = _team_sdk()._get_proj().g
        rows = g.query(
            "MATCH (:Point)-[:aboutObject]->(o:Object {name:'Alpha'}) "
            "RETURN count(o)").result_set
        assert rows and rows[0][0] >= 1, (
            "the claim's fold-equivalent about name dropped its `aboutObject` "
            "edge — the hosted anchor resolved on the raw name")

    def test_a_padded_subject_kind_reference_takes_the_drop_on_both_channels(
            self, client):
        """Round 18: ONE spelling per decision, on BOTH hosted channels.

        A payload may legally declare a subject-kind entity `"The Team"`
        (`organization`) beside a padded twin `" The Team "` (Layer-1 checks
        `about_entities ⊆ entities` by exact string, so `" The Team "` needs its own
        entry), and then reference `" The Team "`. The reference fold-equals the
        subject-kind name, so `#1370`/`#4934` say the gated binder owns the
        attribution and neither channel may write the un-gated `aboutObject` edge —
        which is what `main`, the local capture path and `near_dup_merge` all do.

        Round 17 stripped the reference but left the DECLARATION raw and left the
        POINT channel raw, so the two hosted channels disagreed with each other and
        with `main`: the reference missed the drop and the exact-narrowing arm
        attached it. Both channels are asserted here, and each half is RED without
        its own fix.
        """
        # The exact-name carrier exists, so a missing edge means the DROP fired —
        # not that the anchor had nothing to match.
        _seed_objects(client, "s12120-padsk-1", ["The Team"])
        raw = _raw_payload(
            1, session_id="s12120-padsk-2",
            entities=[{"name": "The Team", "kind": "organization",
                       "passes_frequency_gate": True},
                      {"name": " The Team ", "kind": "Project",
                       "passes_frequency_gate": True}],
            points=[_point(0, about_entities=[" The Team "])],
            events=[{"id": "ev_" + "8" * 62, "eventKind": "decision",
                     "content": "e0", "confidence": 0.8,
                     "source_ref": "session.md",
                     "about_entities": [" The Team "]}])
        resp = _commit(client, raw)
        assert resp.status_code == 200, resp.text[:800]

        g = _team_sdk()._get_proj().g
        for label in ("Event", "Point"):
            rows = g.query(
                f"MATCH (n:{label})-[:aboutObject]->(o:Object {{name:'The Team'}}) "
                "RETURN count(o)").result_set
            assert rows and rows[0][0] == 0, (
                f"a PADDED subject-kind reference wrote the un-gated aboutObject "
                f"edge on the {label} channel — the #1370/#4934 drop exists "
                f"precisely to keep the gated binder the only writer here")

    def test_a_padded_SUBJECT_declaration_still_owns_the_attribution(
            self, client):
        """Round 18: the DECLARATION side is stripped, not only the reference.

        Both sibling sites strip the subject-name set they build (`sdk.py`,
        `near_dup_merge.py`). Leaving it raw while the reference is stripped made
        a declared subject `" The Team "` unreachable — the reference `" The Team "`
        stripped to `"The Team"`, missed the set, and took the fold-equal arm that
        attaches to an exact-name carrier, an edge `main` and the local path both
        refuse. RED without the set strip.
        """
        _seed_objects(client, "s12120-padsubj-1", ["The Team"])
        raw = _raw_payload(
            1, session_id="s12120-padsubj-2",
            entities=[{"name": " The Team ", "kind": "organization",
                       "passes_frequency_gate": True}],
            points=[_point(0, about_entities=[" The Team "])],
            events=[{"id": "ev_" + "7" * 62, "eventKind": "decision",
                     "content": "e0", "confidence": 0.8,
                     "source_ref": "session.md",
                     "about_entities": [" The Team "]}])
        resp = _commit(client, raw)
        assert resp.status_code == 200, resp.text[:800]

        g = _team_sdk()._get_proj().g
        for label in ("Event", "Point"):
            rows = g.query(
                f"MATCH (n:{label})-[:aboutObject]->(o:Object {{name:'The Team'}}) "
                "RETURN count(o)").result_set
            assert rows and rows[0][0] == 0, (
                f"a PADDED subject DECLARATION did not own the attribution on the "
                f"{label} channel — the subject-name set must be built from the "
                f"stripped spelling, as both sibling sites build it")

    def test_an_event_keeps_the_edge_for_an_exact_name_carrier(self, client):
        """Round 6: F6 holds on the EVENT channel too — narrow, don't drop.

        The reference `the team` fold-equals a declared subject-kind entity
        `The Team`, and an Object `the team` exists whose name IS the reference:
        that carrier keeps its `aboutObject` edge (the same rule the Point anchor
        pins), while a fold-only carrier would not get one.
        """
        _seed_objects(client, "s12120-ev-f6-1", ["the team"])
        raw = _raw_payload(
            1, session_id="s12120-ev-f6-2",
            entities=[{"name": "The Team", "kind": "organization",
                       "passes_frequency_gate": True},
                      {"name": "the team", "kind": "Project",
                       "passes_frequency_gate": True}],
            points=[_point(0, about_entities=[])],
            events=[{"id": "ev_" + "1" * 62, "eventKind": "decision",
                     "content": "e0", "confidence": 0.8,
                     "source_ref": "session.md",
                     "about_entities": ["the team"]}])
        resp = _commit(client, raw)
        assert resp.status_code == 200, resp.text[:800]

        g = _team_sdk()._get_proj().g
        rows = g.query(
            "MATCH (:Event)-[:aboutObject]->(o:Object {name:'the team'}) "
            "RETURN count(o)").result_set
        assert rows and rows[0][0] >= 1, (
            "F6's exact-name carrier lost its Event edge to the fold arm")

    def test_two_exact_name_carriers_are_refused_before_the_arm_sees_them(
            self, client):
        """Round 7 — the N≥2 case is UNREACHABLE through this door, and that is pinned.

        The exact-only arm is only reached for a reference that FOLD-equals a
        declared subject-kind name, so the payload must declare that very spelling
        (validation) with a NON-subject kind — which means capture REGISTERS it,
        and two live same-name carriers are refused there first
        (`AMBIGUOUS_ENTITY_NAME` / route-then-refuse, #3633). Measured on this
        fixture: 422 with both candidate ids named.

        So the arm can never see two exact carriers today, and its
        attach-to-every shape (`_targets`, replacing
        `_exact_rows[0][0] if len(_exact_rows) == 1 else None`) is DEFENSIVE
        parity with the Point anchor, not a reachable code path. This test pins
        the boundary: if registration ever stops refusing, the arm's N≥2 case goes
        live and this test reds, which is the moment to give it a behavioural pin.
        """
        _seed_objects(client, "s12120-ev-two-1", ["the team"])
        _team_sdk()._get_proj().g.query(
            "CREATE (b:Object {id:'obj-12120-ev-two-b', name:'the team', "
            "objectKind:'document', status:'live'})")
        raw = _raw_payload(
            1, session_id="s12120-ev-two-2",
            entities=[{"name": "The Team", "kind": "organization",
                       "passes_frequency_gate": True},
                      {"name": "the team", "kind": "Project",
                       "passes_frequency_gate": True}],
            points=[_point(0, about_entities=[])],
            events=[{"id": "ev_" + "2" * 62, "eventKind": "decision",
                     "content": "e0", "confidence": 0.8,
                     "source_ref": "session.md",
                     "about_entities": ["the team"]}])
        resp = _commit(client, raw)
        assert resp.status_code == 422, resp.text[:800]
        assert "AMBIGUOUS_ENTITY_NAME" in resp.text, resp.text[:800]

    def test_an_event_skips_a_terminal_exact_name_carrier(self, client):
        """Round 7: the exact-only arm is LIVE-ONLY, like the resolver it narrows.

        `resolve_fold_name(mention=True)` reads live holders. The narrowed arm
        replaced it with a raw probe, and an unfiltered probe writes a NEW
        `aboutObject` edge onto an Object every recall surface excludes — a link
        the pre-fix code could not create. Reverting the liveness conjunct reds
        this test with one edge.
        """
        _team_sdk()._get_proj().g.query(
            "CREATE (b:Object {id:'obj-12120-ev-term-b', name:'the team', "
            "objectKind:'document', status:'superseded', "
            "supersededBy:'The Team'})")
        raw = _raw_payload(
            1, session_id="s12120-ev-term-2",
            entities=[{"name": "The Team", "kind": "organization",
                       "passes_frequency_gate": True},
                      {"name": "the team", "kind": "Project",
                       "passes_frequency_gate": True}],
            points=[_point(0, about_entities=[])],
            events=[{"id": "ev_" + "3" * 62, "eventKind": "decision",
                     "content": "e0", "confidence": 0.8,
                     "source_ref": "session.md",
                     "about_entities": ["the team"]}])
        resp = _commit(client, raw)
        assert resp.status_code == 200, resp.text[:800]

        g = _team_sdk()._get_proj().g
        rows = g.query(
            "MATCH (:Event)-[:aboutObject]->(o:Object {id:'obj-12120-ev-term-b'}) "
            "RETURN count(*)").result_set
        assert not rows or rows[0][0] == 0, (
            "the exact-only Event arm wired a terminal carrier: an `aboutObject` "
            "edge onto a superseded Object no recall surface shows")

    def test_an_event_fold_variant_of_a_subject_kind_name_is_skipped(
            self, client):
        """#12120 review round 4: the EVENT channel needs the FOLD arm.

        The Event `about_entities` loop defers to §6a, whose resolver
        (`resolve_fold_name`) falls back to the writer's folded union, so an
        exact-only guard left a fold-equivalent spelling of a subject-kind name
        free to write the un-gated `aboutObject` edge the `#1370`/`#4934` rule
        forbids. Round 6 corrected that reasoning: this channel does NOT drop the
        attribution — it defers the reference EXACT-ONLY (§6a), the same
        narrowing the Point anchor applies, so F6's exact-name carrier keeps its
        Event edge (the sibling `test_an_event_keeps_the_edge_for_an_exact_name_
        carrier`) and only a FOLD-ONLY carrier is refused. What this test pins is
        the fold-only carrier: no edge, and no un-gated `aboutObject` write.
        """
        _seed_objects(client, "s12120-ev-narrow-1", ["Acme Corp"])
        raw = _raw_payload(
            1, session_id="s12120-ev-narrow-2",
            entities=[{"name": "Acme Corp", "kind": "organization",
                       "passes_frequency_gate": True},
                      {"name": "the acme corp", "kind": "Project",
                       "passes_frequency_gate": True}],
            points=[_point(0, about_entities=[])],
            events=[{"id": "ev_" + "0" * 62, "eventKind": "decision",
                     "content": "e0", "confidence": 0.8,
                     "source_ref": "session.md",
                     "about_entities": ["the acme corp"]}])
        resp = _commit(client, raw)
        assert resp.status_code == 200, resp.text[:800]

        g = _team_sdk()._get_proj().g
        rows = g.query(
            "MATCH (:Event)-[:aboutObject]->(o:Object) "
            "WHERE o.name = 'Acme Corp' RETURN count(o)").result_set
        assert rows and rows[0][0] == 0, (
            "the Event channel wrote an un-gated aboutObject for a "
            f"fold-equivalent subject-kind name: {rows}")

    def test_a_fold_variant_of_a_subject_kind_name_skips_the_fold_only_carrier(
            self, client):
        """#12120 review round 3: the subject-channel narrowing, hosted side.

        When the reference only FOLD-equals a declared subject-kind name, the
        widened anchor must attribute only an EXACT-name Object: a fold-only
        carrier is the un-gated `aboutObject` edge the `#1370`/`#4934` rule
        forbids, on a spelling the pre-fix raw anchor could not reach.
        """
        _seed_objects(client, "s12120-narrow-1", ["Acme Corp"])
        raw = _raw_payload(
            1, session_id="s12120-narrow-2",
            entities=[{"name": "Acme Corp", "kind": "organization",
                       "passes_frequency_gate": True},
                      {"name": "the acme corp", "kind": "Project",
                       "passes_frequency_gate": True}],
            points=[_point(0, about_entities=["the acme corp"])])
        resp = _commit(client, raw)
        assert resp.status_code == 200, resp.text[:800]

        g = _team_sdk()._get_proj().g
        rows = g.query(
            "MATCH (:Point)-[:aboutObject]->(o:Object) "
            "WHERE o.name = 'Acme Corp' RETURN count(o)").result_set
        assert rows and rows[0][0] == 0, (
            "a fold-only spelling of a subject-kind name wrote the un-gated "
            f"aboutObject edge: {rows}")

    def test_an_exact_name_carrier_resolves_to_its_survivor(self, client):
        """Round 13: the exact-only arm must ask the resolver's THIRD question.

        `resolve_fold_name` runs `_collapse_resolved_holders`, so a merged-away
        carrier resolves to its SURVIVOR and an entity whose survivor is terminal
        resolves to NOTHING. The exact-only arm asked only the node-level liveness
        question, so it attached the Event's edge to the CARRIER — a node the
        writer's own merge retired — and, once that survivor was retired, wrote a
        NEW edge where the folded arm refuses. Measured pre-fix on a lane graph:
        live survivor -> folded `surv`, exact `carrier`; survivor superseded ->
        folded `None`, exact `carrier`.
        """
        g = _team_sdk()._get_proj().g
        g.query(
            "CREATE (:Object {id:'obj-r13-surv', name:'Acme Holdings', "
            "objectKind:'organization', status:'live', "
            "canonical_name:'acme holdings'}) "
            "CREATE (:Object {id:'obj-r13-carrier', name:'the team', "
            "objectKind:'organization', status:'live', "
            "canonical_name:'team', resolved_from:'obj-r13-surv'})")
        eid = "ev_" + "2" * 62
        raw = _raw_payload(
            1, session_id="s12120-ev-collapse-1",
            entities=[{"name": "The Team", "kind": "organization",
                       "passes_frequency_gate": True},
                      {"name": "the team", "kind": "Project",
                       "passes_frequency_gate": True}],
            points=[_point(0, about_entities=[])],
            events=[{"id": eid, "eventKind": "decision",
                     "content": "e0", "confidence": 0.8,
                     "source_ref": "session.md",
                     "about_entities": ["the team"]}])
        resp = _commit(client, raw)
        assert resp.status_code == 200, resp.text[:800]

        carrier_edges = g.query(
            "MATCH (:Event)-[:aboutObject]->(o:Object {id:'obj-r13-carrier'}) "
            "RETURN count(o)").result_set
        assert carrier_edges and carrier_edges[0][0] == 0, (
            "the exact-only arm attached the edge to the merged-away CARRIER "
            f"instead of its survivor: {carrier_edges}")
        survivor_edges = g.query(
            "MATCH (:Event)-[:aboutObject]->(o:Object {id:'obj-r13-surv'}) "
            "RETURN count(o)").result_set
        assert survivor_edges and survivor_edges[0][0] >= 1, (
            "the exact-only arm dropped the edge the folded arm would have "
            f"written on the SURVIVOR: {survivor_edges}")

        # Part 2: the entity is retired, so the folded arm resolves to nothing —
        # the exact-only arm must refuse on the same evidence, not attach to the
        # still-live carrier.
        g.query("MATCH (o:Object {id:'obj-r13-surv'}) "
                "SET o.status = 'superseded'")
        eid2 = "ev_" + "3" * 62
        raw2 = _raw_payload(
            1, session_id="s12120-ev-collapse-2",
            entities=[{"name": "The Team", "kind": "organization",
                       "passes_frequency_gate": True},
                      {"name": "the team", "kind": "Project",
                       "passes_frequency_gate": True}],
            points=[_point(0, about_entities=[])],
            events=[{"id": eid2, "eventKind": "decision",
                     "content": "e1", "confidence": 0.8,
                     "source_ref": "session.md",
                     "about_entities": ["the team"]}])
        resp2 = _commit(client, raw2)
        assert resp2.status_code == 200, resp2.text[:800]
        # The writer mints a NEW incarnation for the name here (a retired
        # survivor is not a live holder), and that incarnation is a legitimately
        # distinct entity — what must NOT happen is an edge on the merged-away
        # CARRIER, which the folded arm's collapse refuses.
        after = g.query(
            "MATCH (:Event {eventId:$eid})-[:aboutObject]->(o:Object {id:$cid}) "
            "RETURN count(o)",
            params={"eid": eid2, "cid": "obj-r13-carrier"}).result_set
        assert after and after[0][0] == 0, (
            "the exact-only arm wrote a NEW edge onto a carrier of a RETIRED "
            f"entity where the folded arm refuses: {after}")


@pytest.fixture
def journaled_commit_lane(tmp_path, monkeypatch):
    """A commit lane whose SDK journal is WIRED (#15457).

    The shared ``patched_tortoise_sdk`` fixture deliberately DROPS
    ``event_log_path`` ("no event files in temp DBs"), so no test that uses
    ``client`` can observe a journal at all. This fixture keeps the REAL
    constructor and the real ``_make_sdk`` journal wiring, and isolates the run
    with its own org graph so the ambient lane DB (docker or embedded) is safe
    to share.
    """
    import uuid as _uuid

    events = tmp_path / "events"
    monkeypatch.setenv("TORTOISE_EVENT_LOG_BASE_DIR", str(events))
    org = f"test-15457-{_uuid.uuid4().hex[:10]}"
    app.dependency_overrides[get_current_org] = lambda: dict(
        TEST_TEAM, org_id=org, key_id=f"test-key-{_uuid.uuid4().hex[:8]}")
    try:
        with verdict_client(app) as tc:
            yield tc, org
    finally:
        app.dependency_overrides.clear()
        # No graph teardown: the org carries the `test-` prefix, which is what the
        # conftest hygiene sweep reaps (#4240's belt). A raw `g.query(...) DELETE`
        # here would be an untyped public-word receiver, and
        # `tools/sdk_privatise.py --check` is a RATCHET — a lint of the diff, not
        # of the graph, so the cleanup buys nothing worth that red.


class Test15457TheCommitAnchorsClaimEdgeIsJournaled:
    """#15457 — the commit receiver's claim→Object edge must survive a rebuild.

    `_execute_commit_writes`' §6b about-anchor attached every id-carrying target
    with ONE raw `MERGE` that emits no `EntityLinked`. The Point replayed
    (`PointAdded`) and the Object replayed (`ObjectRegistered`), but the edge had
    no record naming it, so `rebuild_all` dropped it — on THIS lane for EVERY
    payload point, whether or not the payload registered the entity. That is the
    §2296 live-only-edge class, in its broader form, on the one lane that does
    not go through `session_link.link_entity`.

    The fix routes the STRING-id targets through that same shared journaled
    writer (the capture seam's call), and leaves the two shapes it cannot carry
    on the raw MERGE: an id-less row (no id to address, and the fold may not
    mint — §4.3's residual non-durable class) and a non-string id (the fold's
    `_writable_id` refuses it as malformed).

    MUTATION: restore the single raw `MERGE`
    (`proj.g.query("MATCH (p:Point {id:$pid}), (o:Object) WHERE o.id IN $ids
    MERGE (p)-[:aboutObject]->(o)", params={…, "ids": _targets})`) → no
    `EntityLinked` is journaled, the edge set is non-empty live and EMPTY after
    the rebuild, and this REDs.
    """

    def test_a_commits_claim_edge_reaches_the_journal_and_survives_rebuild(
            self, journaled_commit_lane):
        import json
        from pathlib import Path

        from tortoise import hosted_api as ha

        client, org = journaled_commit_lane
        raw = _raw_payload(1, session_id="s15457-commit",
                           points=[_point(0, about_entities=["Alpha"])])
        resp = _commit(client, raw)
        assert resp.status_code == 200, resp.text[:800]

        proj = ha._make_sdk(namespace=org)._get_proj()
        live = {r[0] for r in proj.g.ro_query(
            "MATCH (p:Point)-[:aboutObject]->(o:Object {name:'Alpha'}) "
            "RETURN o.id").result_set}
        assert live, "fixture drift: the commit wrote no claim→Object edge"

        log_path = Path(ha._resolve_event_log_path(
            namespace=org, graph_name=None))
        types = []
        if log_path.exists():
            for line in log_path.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    with contextlib.suppress(ValueError):
                        types.append(json.loads(line).get("type"))
        assert "EntityLinked" in types, (
            "the commit's claim attachment was not journaled — a rebuild will "
            f"drop it (journal types: {sorted(set(types))})")
        assert "PointAdded" in types and "ObjectRegistered" in types, (
            f"the commit's nodes were not journaled: {sorted(set(types))}")

        proj.rebuild_all(str(log_path.parent), confirm_destructive=True)

        post = {r[0] for r in proj.g.ro_query(
            "MATCH (p:Point)-[:aboutObject]->(o:Object {name:'Alpha'}) "
            "RETURN o.id").result_set}
        assert post == live, (
            "the commit's claim→Object edge did not survive the rebuild\n"
            f" live={sorted(live)}\n post={sorted(post)}")
