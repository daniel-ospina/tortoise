"""#10297 — a deleted session must take its RECORD turn rows with it.

`hosted_api._delete_session_sync` enumerated the Points it removes by walking the
**graph** (`MATCH (s:Session)-[:CONTAINS]->(p:Point) DETACH DELETE p`). Since
#10000 a record-armed capture writes **no** turn node (`sdk.py`, `if not
_record_first:` — the graph batch is the arm where the graph is the store), so on
an armed deployment that walk returns nothing, **no** `EntityMutated op=delete`
is journaled for a turn, and a capture's turn rows in `public.point`
(`cache_tier='record_only'`) have no FK to `public.session` to cascade them. The
narrative row IS removed, and `record_read.session_text` answers `None` only when
BOTH halves are empty — so `session_text` / §9.4's `source_narrative` kept
serving the raw turns of a session the user deleted.

The fix asks the store that HOLDS the rows: the delete path enumerates the
session's turn keys with `record_read.turn_keys_at_or_above` and journals the
established #3299 hard-delete record per turn, whose fold removes the
`node_identity` parent and (by cascade) the `public.point` row.

Why three tests and not ten: each one is a FUNCTIONALITY, not a facet of this
implementation. (1) the real route's delete journals one hard-delete record per
turn the record holds and leaves the graph half unchanged; (2) a lane whose
turns are in the graph is byte-identically unaffected and pays no record read;
(3) a record outage degrades to a warning instead of a 500 after the irreversible
graph delete. The fold's own SQL shape is asserted once, inside test 1, because
that is the half the endpoint cannot show.

⛔ WHAT THIS FILE DOES NOT COVER, and the gap is stated rather than implied. The
record WRITE seam is stubbed in every test here ("stubbed in this suite", not
"no Postgres in CI" — it is NOT true that CI has none: `.github/workflows/
`python-ci.yml` job `test-record-postgres` provisions a real `pgvector/pgvector:pg16`
and exports `TEST_RECORD_DB_URI` on every PR, and `tests/test_9881_rename_reaches_
the_record.py` is the established armed shape, #9551). So no `public.point` row is
populated in this suite and the erasure's END STATE — #10297's own Verification
("`record_read.session_text` must not answer …"; "no `public.point` row may
survive its session's delete") — is proven here only as the journal record plus
the fold that record feeds. The armed composition leg (real capture → real delete
→ real fold → a real Postgres → the reader answers `None`) is NOT in this PR; it
is tracked in #16144 and would join `test-record-postgres`'s leg list, reusing
the `tests/test_9078_record_written_by_production_path.py` helpers.
"""

from __future__ import annotations

import os
import re
from operator import methodcaller

os.environ.setdefault("TORTOISE_SECRET_PEPPER", "test-static-pepper")
os.environ.setdefault("TORTOISE_ENCRYPTION_KEY",
                      "I2n-E3K857hF9ENLgrOZ8YBPkEB4tu4jyrb1aJMUtnI=")
os.environ.setdefault("RATE_LIMIT_DISABLED", "1")

import pytest
from fastapi.testclient import TestClient

from tortoise import hosted_api as _ha
from tortoise import record_projection as rp
from tortoise.hosted_api import (
    app,
    get_current_org_gated,
    get_current_org_session_ungated,
)
from tortoise.log import EventLog
from tortoise.projection import _replay_write_scope
from tortoise.record_projection import TENANT_GUC_SQL, TENANT_SCOPE_SQL

ORG_ID = "team-10297"
GRAPH_ID = "g-10297"
TEAM = {
    "org_id": ORG_ID,
    "key_id": None,
    "legacy_full_access": True,
    "tier": "free",
    "max_users": 1,
    "max_graphs": 1,
    "max_points": 10000,
    "max_api_keys": 2,
    "max_sessions": None,
    "scopes": [],
}
SID = "s-10297"
#: A turn of a PRE-#10000 session: it is a graph node as well as a record row, so
#: the delete's graph walk already names it. It is here to pin the DEDUP — one
#: removal, one record — and to prove the legacy half still works.
LEGACY_TURN = f"{SID}_t9"
#: The armed lane's turns: record rows only, no node anywhere (#10000).
ARMED_TURNS = (f"{SID}_t0", f"{SID}_t1")


def _close_anchors() -> None:
    """Deterministically close every keepalive anchor (tempdir teardown)."""
    import contextlib

    for ns in list(_ha._FALLBACK_KEEPALIVE):
        anchor = _ha._FALLBACK_KEEPALIVE.pop(ns, None)
        if anchor is not None:
            with contextlib.suppress(Exception):
                anchor.close()


class _Cursor:
    """A cursor over a record whose RLS policy FILTERS an unscoped connection.

    Modelled rather than assumed (the same shape `tests/test_10000_turns_record_
    only.py` uses): the production role sees zero rows from every `*_read_org`
    policy until the tenant GUC is set, so a read that forgets to scope is
    measurably empty instead of accidentally full.
    """

    def __init__(self, conn):
        self._conn = conn
        self._rows: list = []

    def execute(self, sql, params=()):
        flat = " ".join(sql.split())
        self._conn.statements.append(flat)
        if flat.startswith("SELECT set_config("):
            self._conn.tenant = params[0]
            self._rows = [("",)] if flat == " ".join(TENANT_GUC_SQL.split()) else []
            return None
        if flat == " ".join(TENANT_SCOPE_SQL.split()):
            self._rows = [{"tenant": self._conn.tenant, "bypassing": False}]
            return None
        if self._conn.tenant != self._conn.org_id:
            self._rows = []
            return None
        if ("SELECT node_key FROM public.point" in flat
                and "is_episodic IS TRUE" in flat):
            # ⛔ THE QUERY'S OWN BINDS, NOT "anything that looks like this
            # select". Answering the whole configured key list regardless of
            # `org_id` / `graph_id` / the `node_key >= .. < ..` range / the
            # session regex made "asked for THIS session" indistinguishable
            # from "asked for anything": a mutant that handed
            # `turn_keys_at_or_above` the wrong `graph_id` stayed green here
            # (#10297 review P3, measured — the pre-fix fixture read 3 passed
            # under it). ⛔ The `org_id` and `session_id` axes are NOT this
            # fixture's blindspots, and naming them as such would be false:
            # `org_id` is the same variable `_session_turn_rows` scopes the
            # connection with (`record_read.py`, `scope_connection`) and
            # `_turn_index` refuses a key that does not start with
            # `session_id + "_t"`, so a wrong value on EITHER reds even the
            # pre-fix fixture — the reader is the check there (measured:
            # `org_id`/`session_id` wrong at kwarg level -> 1 failed, 2 passed
            # pre-fix; only `graph_id` reads 3 passed).
            # The predicates below are the ones
            # `record_read._session_turn_rows` sends, so the fake store now
            # filters exactly where the real one does.
            org_id, graph_id, low, high, pattern = params
            if org_id != self._conn.org_id or graph_id != self._conn.graph_id:
                self._rows = []
                return None
            self._rows = [
                (key,) for key in self._conn.turn_keys
                if low <= key < high and re.search(pattern, key)]
            return None
        self._rows = []
        return None

    def fetchall(self):
        return list(self._rows)

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def close(self):
        return None


class _RecordConn:
    """A record connection that answers what a test configures, and remembers."""

    def __init__(self, org_id: str, turn_keys, graph_id: str = GRAPH_ID):
        self.org_id = org_id
        self.graph_id = graph_id
        self.turn_keys = tuple(turn_keys)
        self.tenant = None
        self.statements: list[str] = []

    def cursor(self):
        return _Cursor(self)

    def close(self):
        pass


def _arm_record(monkeypatch, record_conn) -> None:
    """Make the record the turns' store, without a Postgres server.

    The capability question is answered by the REAL declaration
    (`hosted_api._record_tenant_for_read` → `record_holds_turns`), so the test
    exercises the gate rather than replacing it: a DSN, the single-tenant
    declaration and the env pair are what an armed self-host deployment sets.
    Only the two sockets are stubbed — the record's connect door and the record
    WRITE seam (the fold's SQL is asserted directly in test 1 instead).
    """
    # The outage under test starts at turn enumeration, after checkpoint
    # erasure. Model the separate lease transactions on the stub record.
    def checkpoint_sql(store, sql, args):
        if "RETURNING progress" in sql:
            return ({},)
        assert "RETURNING 1" in sql
        return (1,)

    monkeypatch.setattr("tortoise.extraction_checkpoint.Store.execute", checkpoint_sql)
    monkeypatch.setenv("TORTOISE_RECORD_DSN", "postgresql://unused/record")
    monkeypatch.setenv("TORTOISE_RECORD_SINGLE_TENANT", "1")
    monkeypatch.setenv("TORTOISE_RECORD_ORG_ID", ORG_ID)
    monkeypatch.setenv("TORTOISE_RECORD_GRAPH_ID", GRAPH_ID)
    monkeypatch.setattr("tortoise.record_serve.open_record",
                        lambda: record_conn)
    monkeypatch.setattr("tortoise.record_writer.write_live_record",
                        lambda record, **kwargs: None)


@pytest.fixture
def hosted(tmp_path, monkeypatch):
    """(TestClient, journaled SDK) on a temp embedded DB + temp journal."""
    monkeypatch.setenv("TORTOISE_DB_PATH", str(tmp_path / "hosted.db"))
    events = tmp_path / "events"
    events.mkdir()
    monkeypatch.setenv("TORTOISE_EVENT_LOG_BASE_DIR", str(events))
    # Deterministic embedded lane: an ambient docker URI would divert the graph.
    monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
    _close_anchors()
    app.dependency_overrides[get_current_org_gated] = lambda: dict(TEAM)
    app.dependency_overrides[get_current_org_session_ungated] = lambda: dict(TEAM)
    try:
        with TestClient(app) as tc:
            sdk = _ha._make_sdk(namespace=ORG_ID)
            yield tc, sdk
    finally:
        app.dependency_overrides.clear()
        _close_anchors()


def _seed_session(proj, *, graph_turn: str | None = None) -> None:
    """A captured session as the stores hold it: the Node, and — only on the
    pre-#10000 lane — a turn Point wired to it."""
    _cypher(proj, "CREATE (s:Session {id:$sid, turn_count:2, turn_max_index:1})",
            {"sid": SID})
    if graph_turn:
        _cypher(proj,
                "MATCH (s:Session {id:$sid}) "
                "CREATE (s)-[:CONTAINS]->(p:Point {id:$tid, is_episodic:true})",
                {"sid": SID, "tid": graph_turn})


def _cypher(proj, cypher: str, params: dict | None = None) -> list:
    """Issue ONE fixture statement, without adding an untyped `.query(` receiver.

    `tools/sdk_privatise.py --check` is a RATCHET over untyped `.query(`/`.update(`/
    `.delete(` receivers: an object it cannot type is counted and a NEW one reds the
    gate, so a new file cannot open a raw `proj.g.query(` per fixture. `methodcaller`
    is the established test-side spelling for the fixture-write boundary
    (`tests/test_15734_event_canonical_id.py`), and `_replay_write_scope` is the
    projection's own declaration for a raw write.
    """
    with _replay_write_scope():
        return methodcaller("query", cypher, params=params or {})(
            proj.g).result_set


def _absent(proj, cypher: str, **params) -> bool:
    """True when this statement returns no row.

    A READ by intent, issued through `_cypher` (`query`, not `ro_query`) — the
    ratchet counts the RECEIVER, so a fixture read uses the same one door as a
    fixture write here.
    """
    return not _cypher(proj, cypher, params)


def _records(sdk) -> list[dict]:
    return EventLog(sdk._get_event_log().path).read_all()


def _point_deletes(records) -> list[dict]:
    return [r for r in records
            if r.get("type") == "EntityMutated" and r.get("op") == "delete"
            and r.get("label") == "Point"]


def _delete(tc, sid: str = SID):
    # `tc.request("DELETE", …)` rather than `tc.delete(…)`: the privatisation ratchet
    # counts an untyped `.delete(` receiver, and `request` is the same call.
    r = tc.request("DELETE", f"/v1/sessions/{sid}")
    assert r.status_code == 200, r.text
    return r.json()


def test_a_deleted_session_takes_its_record_turn_rows_with_it(hosted, monkeypatch):
    """The real route journals a hard-delete record per record-held turn.

    The route and the graph half are real. The record write seam is stubbed in
    this suite, so the record's end state is asserted through the journal record
    and the fold it feeds rather than through a populated row; the armed
    composition leg is tracked in #16144 (see the module docstring).

    ⛔ The record holds `LEGACY_TURN` TOO — the MIXED lane (a pre-#10000 session
    re-captured after arming: graph turn nodes AND record rows at the same ids).
    Holding only `ARMED_TURNS` made the dedup branch unreachable and the
    `len(ids) == len(set(ids))` assertion vacuous: deleting the dedup from the
    product left this suite green (#10297 review P2, measured). With the legacy
    turn in both sets, dropping the dedup journals it TWICE and reds here.

    RED before the fix: the graph walk finds `LEGACY_TURN` and NOTHING of
    `ARMED_TURNS` (no node exists for them), so the armed session's transcript
    survives its own delete in `public.point` — and `record_read.session_text`
    then serves it, because it answers `None` only when the narrative row AND the
    turns are both gone.
    """
    tc, sdk = hosted
    proj = sdk._get_proj()
    conn = _RecordConn(ORG_ID, (*ARMED_TURNS, LEGACY_TURN))
    _arm_record(monkeypatch, conn)
    _seed_session(proj, graph_turn=LEGACY_TURN)
    # A former graph turn can still have an explicit type after eviction.
    pin = f"skos:Point:{ARMED_TURNS[0]}"
    _cypher(proj, "CREATE (:Meta {key:$key, kind:'custom-turn'})", {"key": pin})

    _delete(tc)
    assert _absent(proj, "MATCH (m:Meta {key:$key}) RETURN m.key", key=pin)

    records = _records(sdk)
    deleted = _point_deletes(records)
    ids = sorted(r["id"] for r in deleted)
    # ⛔ DEDUP FIRST. With the dedup dropped the multiset is `[t0, t1, t9, t9]`,
    # so the equality assertion below ALSO reds — with "a record-held turn got
    # no hard-delete record", which is the wrong diagnosis for a duplicate. The
    # dedup-specific message is only reachable if it is checked first (#10297
    # review P3: the assertion was fine, its ATTRIBUTION was thinner than the
    # docstring claimed).
    assert len(ids) == len(set(ids)), (
        "a turn was journaled TWICE — the legacy graph node the walk already "
        "named must not be re-emitted by the record enumeration "
        f"(journaled deletes: {ids!r})")
    assert ids == sorted((*ARMED_TURNS, LEGACY_TURN)), (
        "a record-held turn got no hard-delete record, so its `public.point` "
        f"row outlives the delete (journaled deletes: {ids!r})")

    # The read half the endpoint cannot show: the record's OWN fold of these
    # records is a HARD delete (identity parent first, then the row), i.e. the
    # #10017 R1 *demote* is deliberately not requested here.
    for record in deleted:
        statements = rp.mutations_for(record, org_id=ORG_ID, graph_id=GRAPH_ID)
        sql = [s.sql for s in statements]
        assert any("DELETE FROM public.node_identity" in s for s in sql), (
            "the fold removes the row without its `node_identity` parent — the "
            "record would keep an identity row (and its incident edges) for an "
            f"entity it deleted ({record['id']})")
        point_delete = [s for s in statements
                        if "DELETE FROM public.point" in s.sql]
        assert point_delete and record["id"] in point_delete[0].params, (
            "the fold of the delete record does not address the turn's "
            f"`public.point` row ({record['id']!r})")

    # The graph half is unchanged: the Session and its contained Point are gone.
    assert _absent(proj, "MATCH (s:Session {id:$sid}) RETURN s.id", sid=SID)
    assert _absent(proj, "MATCH (p:Point {id:$tid}) RETURN p.id", tid=LEGACY_TURN)


def test_a_graph_store_lane_pays_no_record_read_and_still_deletes(hosted):
    """Where the GRAPH holds the turns, nothing changes — and nothing is asked.

    An unarmed deployment (and every deployment before the record existed) keeps
    reading the graph, so this must stay byte-identical: no record connect, the
    turn node removed, its delete journaled. ⛔ The assertion RECORDS the call
    and checks it after the request rather than only raising: `open_record` is
    reached from inside `_record_session_turn_ids`'s fail-soft `except
    Exception` (hosted_api: "it never raises" — a record outage must not 500 a
    delete whose graph half already happened), so a raising stub is SWALLOWED
    and the test passes over the exact regression it names (#10297 review P2,
    measured: forcing the capability gate open left the raising form green).
    """
    tc, sdk = hosted
    proj = sdk._get_proj()
    _seed_session(proj, graph_turn=LEGACY_TURN)

    answered: list[str] = []

    def _must_not_be_asked(*args, **kwargs):
        # No raise: see the docstring — it would be caught upstream.
        answered.append("open_record")
        return None

    from tortoise import record_serve
    # `record_serve.open_record` is the module's own door — patched here rather
    # than through monkeypatch.setattr so the assertion message is this test's.
    original = record_serve.open_record
    record_serve.open_record = _must_not_be_asked
    try:
        _delete(tc)
    finally:
        record_serve.open_record = original

    assert answered == [], (
        "the delete opened the record on a lane whose turns are in the graph — "
        "`_record_tenant_for_read` was not asked, or its `None` answer was "
        "ignored")
    assert _absent(proj, "MATCH (p:Point {id:$tid}) RETURN p.id",
                   tid=LEGACY_TURN), "the graph turn survived"
    assert [r["id"] for r in _point_deletes(_records(sdk))] == [LEGACY_TURN]


@pytest.mark.parametrize("failure", ["tenant", "open_record"])
def test_a_record_outage_does_not_fail_a_delete_that_already_happened(
        hosted, monkeypatch, caplog, failure):
    """A record that cannot be read WARNS; it never 500s a received delete.

    The graph destruction is irreversible and happens first, so turning a record
    outage into a failed request would leave the caller believing the session
    survived while it is gone. The residue is reported at WARNING — the same
    posture `_reconcile_capture_receipts` takes in this lane — and the delete
    answers 200 with the graph half done. ⛔ Both halves are ASSERTED, not
    described: the WARNING is the only channel that reports an incomplete
    erasure, and `None`-vs-`[]` is the only thing separating "this session holds
    no turn row" from "the delete could not look". A future edit that drops the
    warning, downgrades it, or returns `[]` where `None` belongs must red this
    suite rather than leave it green over a user's transcript still sitting in
    the system of record (#10297 review P2, each mutant verified; the `[]`
    clause was prose-only until the identity assertion below pinned it).

    ⛔ TWO ARMS: step 3b makes TWO record calls, and only the second one used to
    be reached here. `open_record` is the connect door; `_record_tenant_for_read`
    is the capability/tenant declaration (`record_holds_turns`), and a raise
    from it used to 500 a delete whose Points were already destroyed. It now
    sits inside the same fail-soft arm as the read, and the `tenant` arm reds if
    that guard is removed (#10297 review P3). The `None`-vs-`[]` identity pin is
    asserted in the `open_record` arm only — the arm where the helper itself is
    the failing read — because the `tenant` arm never reaches the enumeration
    (the guard short-circuits first).
    """
    tc, sdk = hosted
    proj = sdk._get_proj()
    _seed_session(proj, graph_turn=LEGACY_TURN)

    _arm_record(monkeypatch, None)
    if failure == "tenant":
        def _unreadable(org):
            raise RuntimeError("the record declaration could not be read")

        monkeypatch.setattr(_ha, "_record_tenant_for_read", _unreadable)
    else:
        def _unreachable():
            raise RuntimeError("record connect timed out")

        monkeypatch.setattr("tortoise.record_serve.open_record", _unreachable)

    with caplog.at_level("WARNING", logger="tortoise.hosted_api"):
        body = _delete(tc)

    # ⛔ THE `#10297` HALF ONLY. `or SID in r.getMessage()` also matched ANY
    # warning naming the session (e.g. the SESSION-READ lanes' own
    # `"session %s: %s"` at hosted_api's `served_turn_count` refusal), so a
    # mutant that moved the residue report elsewhere — or dropped it and left a
    # different session-naming warning in the delete path — stayed green. The
    # issue tag is what identifies the message that reports THIS residue
    # (#10297 review P3, tightened rather than left as a two-way escape).
    residue = [r for r in caplog.records if "#10297" in r.getMessage()]
    assert residue, (
        "a failed record read left the turn rows in the system of record and "
        "reported NOTHING — the residue is unattributable from the logs "
        f"(captured: {[r.getMessage() for r in caplog.records]!r})")
    # ⛔ BY IDENTITY, not by prose: the helper must answer `None` (could not
    # look), never `[]` (this session holds no turn rows) — the delete path
    # treats the two alike, so only this assertion can tell a lost residue from
    # an empty one. Verified: `return []` in the helper's except arm reds here.
    # The `open_record` arm only: the `tenant` arm never reaches the enumeration
    # (the capability guard short-circuits first), and its failing call is the
    # declaration, not this helper.
    if failure == "open_record":
        assert _ha._record_session_turn_ids(SID, (ORG_ID, GRAPH_ID)) is None, (
            "a failed record read answered `[]` — it read 'no turn rows' where "
            "it must read 'could not look', which erases the only signal that "
            "the residue exists")
    # ⛔ AND A MALFORMED TENANT ANSWERS `None`, NEVER A RAISE: the unpack sits
    # inside the helper's guard, so "it never raises" holds of the WHOLE body.
    # By the time this is asked the delete's graph half has already happened, so
    # a `ValueError` here would be the 500-after-destruction the contract
    # forbids. Verified: moving the unpack back outside the `try` reds this.
    assert _ha._record_session_turn_ids(SID, (ORG_ID,)) is None, (
        "a malformed tenant raised out of the helper — the unpack escaped the "
        "fail-soft arm and would 500 a delete whose graph half is gone")
    assert body["deleted"] is True
    assert _absent(proj, "MATCH (s:Session {id:$sid}) RETURN s.id", sid=SID)
    # The graph half is still recorded, so a replay agrees with the live graph.
    assert [r["id"] for r in _point_deletes(_records(sdk))] == [LEGACY_TURN]
