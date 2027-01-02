"""#14860 — a non-ULID ``pt_…`` id reaches BOTH stores on a cut-over graph, or the
refusal happens BEFORE the graph write.

WHY THIS FILE EXISTS. The hosted app's observed log lines paired two facts and
invited the wrong conclusion:

    create_point received non-ULID id='pt_ae500287…'     (a graph-layer WARNING)
    the record write did not happen (write_failed) — the record reached NEITHER
    store (the caller did not append: this graph was cut over …)
    record=PointAdded point.session_id=01a10c85-…

``pt_<sha>`` ids are the CAPTURE lane's content-addressed ids
(``commit_schema.point_content_id``), so every capture Point is "non-ULID" — the
two lines correlate by CONSTRUCTION, not by cause. #14860 asks which it is, and
forbids a guess. This leg is the measurement, on a real ``pgvector/pgvector:pg16``
carrying this tree's record migrations, driving the real production path:

  * a REAL ``TortoiseSDK`` on its own graph and journal,
  * ``TORTOISE_RECORD_DSN`` armed as the record's APP ROLE (the posture gate
    refuses the provisioning superuser — the same gate production passes),
  * the graph CUT OVER (``record_cursor`` in ``active``) with
    ``TORTOISE_RECORD_ALLOCATE=1`` — i.e. ``#14002``'s record-only arm, where the
    caller does not append and a refused write reaches neither store,
  * a capture through the PUBLIC path with the repo's deterministic mock
    extractor, which mints ``pt_<sha>`` ids.

The assertion is the acceptance's own: **the two stores cannot disagree**. The
Point row must be in the record with its ``pt_`` key AND the node must be in the
graph — so a refusal (which, on this arm, has no journal line and therefore no
replay) FAILS this leg instead of hiding behind a counter.

MEASURED at this head: ``write_failed`` delta 0, ``record_writes_applied`` > 0,
the ``pt_<sha>`` row present in ``public.point``, the node present in the graph.
That is the answer to #14860's first question: the ids are NOT the cause, and
neither is the record-only arm.

``SKIPS`` without ``TEST_RECORD_DB_URI`` (the `test-record-postgres` job arms it,
and its leg gate reds a skip) — a DB-free leg cannot measure this.
"""

from __future__ import annotations

import os
import uuid
from pathlib import Path

import pytest

from tortoise import monitoring
from tortoise import record_allocator as ra
from tortoise import record_writer as rw
from tortoise.record_writer import use_record_tenant
from tortoise.sdk import TortoiseSDK

pytestmark = [
    pytest.mark.record_postgres,
    pytest.mark.skipif(
        not os.environ.get("TEST_RECORD_DB_URI"),
        reason="TEST_RECORD_DB_URI not set — no Postgres carrying the record migrations",
    ),
]


@pytest.fixture(scope="module")
def schema():
    """The record schema (this tree's migrations) + the byte meter, once.

    Filename order, and re-applied for the same reasons
    ``tests/test_12894_record_cursor_live.py`` states at its own fixture: the
    byte meter's grant lives in a step that is skipped when it runs before the
    metering migration has created the function.
    """
    from tests.test_9078_record_written_by_production_path import (
        _ensure_metering_schema,
        _ensure_record_schema,
        _record_db,
    )

    conn = _record_db()
    _ensure_record_schema(conn)
    _ensure_metering_schema(conn)
    _ensure_record_schema(conn)
    with conn.cursor() as cur:
        cur.execute("SELECT to_regclass('public.record_cursor')")
        assert cur.fetchone()[0] is not None, "record_cursor absent"
    try:
        yield conn
    finally:
        import contextlib

        with contextlib.suppress(Exception):
            conn.close()
        # A parked pool handle would hold the allocator's row lock into the NEXT
        # suite's `_ensure_record_schema` re-apply — the #12399 deadlock.
        rw._release_pooled_connections()


@pytest.fixture()
def tenant(schema):
    """A tenant pair no other test or process has used (the record is append-only)."""
    from tests.test_9078_record_written_by_production_path import _seed_tenant

    token = f"{os.getpid()}-{uuid.uuid4().hex[:10]}"
    pair = (f"org-14860-{token}", f"graph-14860-{token}")
    _seed_tenant(schema, pair)
    yield pair


@pytest.fixture()
def cut_over(tenant, monkeypatch):
    """Arm the record, and cut the graph over — #14002's record-only arm.

    ``seed`` → ``arm`` gives the graph an ``active`` ``record_cursor`` row, which
    is what makes ``record_owns_position`` true, the JSONL append SKIPPED and the
    caller's ``journal_skipped`` set. That is the state the production log line
    describes ("this graph was cut over, so the journal holds no line"), and it is
    the arm whose refusals are unrecoverable.
    """
    import psycopg2

    from tests.test_9078_record_written_by_production_path import _app_role_dsn

    dsn = os.environ["TEST_RECORD_DB_URI"]
    conn = psycopg2.connect(_app_role_dsn(dsn))
    conn.autocommit = False
    try:
        ra.seed(conn, org_id=tenant[0], graph_id=tenant[1], enumerated_floor=0)
        conn.commit()
        ra.arm(conn, org_id=tenant[0], graph_id=tenant[1])
        conn.commit()
    finally:
        conn.close()
    monkeypatch.setenv(rw.RECORD_DSN_ENV, _app_role_dsn(dsn))
    monkeypatch.setenv(rw.RECORD_ALLOCATE_ENV, "1")
    # Hermetic extraction: the mock extractor is the repo's documented
    # deterministic, zero-network seam (the same one tests/test_capture_session.py
    # uses), so this leg runs identically on a keyed box and in CI.
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    return tenant


@pytest.fixture()
def sdk(tmp_path: Path, monkeypatch):
    """A real SDK on its own embedded graph and its own journal path."""
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    journal = tmp_path / "journal.jsonl"
    instance = TortoiseSDK(str(tmp_path / "graph.db"),
                           event_log_path=str(journal))
    try:
        yield instance, journal
    finally:
        import contextlib

        with contextlib.suppress(Exception):
            instance.close()


def _record_counts(conn, tenant) -> dict:
    with conn.cursor() as cur:
        out = {}
        for table in ("point", "node_identity", "journal_event"):
            cur.execute(
                f"SELECT count(*) FROM public.{table} "
                "WHERE org_id=%s AND graph_id=%s", tenant)
            out[table] = int(cur.fetchone()[0])
        return out


def _point_ids(conn, tenant) -> list[str]:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT node_key FROM public.point WHERE org_id=%s AND graph_id=%s",
            tenant)
        return [row[0] for row in cur.fetchall()]


def _graph_point_ids(sdk_instance, ids: list[str]) -> set[str]:
    """Which of `ids` the embedded GRAPH holds — the other store's half.

    ⛔ THROUGH THE SDK's OWN READ, never a raw ``graph.query(…)`` (#14860): a
    bare ``.query(`` on an ordinary-word receiver is an UNTYPED reference that
    `tools/sdk_privatise.py --check` counts on a RATCHET, so one raw call in a
    new test file reds the required `surface-guard` job (measured: baseline 11911
    → 11912, `graph.query 284 -> 285`). `_get_point` is the door the product's own
    readers use, so the leg asserts the same view a caller gets.
    """
    found: set[str] = set()
    for point_id in ids:
        if sdk_instance._get_point(point_id):
            found.add(point_id)
    return found


# ── The measurement #14860 asks for ────────────────────────────────────────

def test_a_capture_point_with_a_non_ULID_id_lands_in_BOTH_stores(cut_over,
                                                                sdk, schema):
    """Acceptance 3: an id must succeed end-to-end, or be refused BEFORE the write.

    On this arm there is no third outcome. The caller did not append (#14002), so
    a record refusal reaches NEITHER store and nothing can replay it — which means
    a refusal here would leave the point in the graph and no row in the record,
    the exact two-store disagreement #14860 is about.

    ⛔ The id check is not decoration: ``pt_<sha>`` is the CAPTURE lane's id form
    (``commit_schema.point_content_id``), so it is also what makes the
    ``create_point`` non-ULID WARNING fire. This leg asserts the warning's
    subject is not the refusal's cause, by driving the same
    ``PointAdded`` all the way in.
    """
    sdk_instance, _journal = sdk
    org, graph = cut_over
    before = dict(monitoring.record_write_failure_counts())
    rows_before = _record_counts(schema, cut_over)

    with use_record_tenant(org, graph):
        receipt = sdk_instance._capture_session([
            {"role": "user", "content": "We chose FalkorDB for the hot cache."},
            {"role": "assistant",
             "content": "Noted: FalkorDB holds the hot cache."},
        ])

    assert receipt.get("ok") is True, receipt
    lost = (monitoring.record_write_failure_counts().get("write_failed", 0)
            - before.get("write_failed", 0))
    split = monitoring.record_write_failure_durability_counts()
    assert lost == 0, (
        f"{lost} capture record(s) were refused on the record-only arm — on a "
        f"cut-over graph that is data loss with no replay (durability split: "
        f"{split}). The written graph now holds points the record does not.")

    assert monitoring.record_write_applied_count() > 0, (
        "no record write was committed, so this leg proves nothing about the id")

    ids = _point_ids(schema, cut_over)
    assert ids, "the record holds no point row from the capture path"
    non_ulid = [pid for pid in ids if pid.startswith("pt_")]
    assert non_ulid, (
        f"the record holds no content-addressed (pt_<sha>) point id, so this "
        f"leg is VACUOUS about the non-ULID question — rows: {ids}")
    # The other store's half: the SAME ids must be in the graph. Two stores that
    # agree is the whole acceptance sentence.
    in_graph = _graph_point_ids(sdk_instance, non_ulid)
    assert set(non_ulid) <= in_graph, (
        f"the record holds {sorted(set(non_ulid) - in_graph)} with no graph "
        f"node — the stores DISAGREE")

    after_rows = _record_counts(schema, cut_over)
    assert after_rows["point"] > rows_before["point"], (
        "no new point row landed for this tenant")


def test_the_record_only_DOOR_accepts_a_pt_id_on_an_active_cursor(cut_over,
                                                                 schema):
    """The same fact one layer in: the DOOR, with no SDK and no capture.

    A direct ``write_live_record`` on the record-only arm — ``journal_skipped``,
    ``allocate``, an ``active`` cursor. If the non-ULID id were refused anywhere,
    it would be here (the INSERT is the only statement that sees it), and the
    refusal would be the door's ``write_failed`` rather than a graph warning.
    """
    org, graph = cut_over
    point_id = f"pt_{uuid.uuid4().hex}{uuid.uuid4().hex}"

    result = rw.write_live_record(
        {"type": "PointAdded", "ts": "2026-11-29T00:00:00Z", "id": point_id,
         "point": {"id": point_id, "content": "a content-addressed claim",
                   "pointKind": "claim"}},
        durable=True, seq=None, tenant=(org, graph), allocate=True,
        journal_skipped=True)

    assert result is not None, "the door returned NOT_ARMED with a DSN set"
    assert result.refusal is None, (
        f"the record-only door REFUSED a pt_<sha> id: {result.refusal}")
    assert point_id in _point_ids(schema, cut_over), (
        "the door reported success and wrote no row")
