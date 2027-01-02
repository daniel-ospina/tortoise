"""#11642 — the record dense leg against a REAL pgvector Postgres.

⛔ WHY THIS FILE EXISTS, in the reviewer's words (#11660 review F10): the sibling
pins in `test_11642_vector_move.py` assert the CONSTANT
(``HNSW_ITERATIVE_SCAN == "strict_order"``) and the residual algebra, and they
say so honestly. But nothing anywhere ever EXECUTED
``record_vector.vector_search``: not the SQL, not the count, not the shortfall,
not the NULL-key drop, not ``_recency_sql``. Invert ``available > len(rows)`` to
``>=``, or delete the count query, and that suite stays green — i.e. the one
hazard this PR MEASURED (a filtered ANN returning 0 rows where 152 exist) was
asserted by a string.

So this file arms a real ``pgvector/pgvector:pg16`` server and asserts the
behaviour, and `test-record-postgres` runs it with the migration applied for
real (that job provisions the pgvector image precisely so this file can run —
the PGlite schema drill cannot, see `supabase/tests/pglite/validate.mjs`).

The four lanes it pins are the four the review named, plus the two the graph
branches get for free and SQL does not: the terminal-status exclusion (#689) and
the canonical operator identity (#943).

⚠️ Not one test here may SKIP conditionally: `test-record-postgres` fails the
job on ANY skip (#9551's leg gate), so a filesystem- or clock-dependent skip
would be a nondeterministic RED on a required context. The DSN gate is the one
exception and it is the job's own arming condition.
"""
from __future__ import annotations

import json
import os
from contextlib import closing
from random import Random
from uuid import uuid4

import pytest

from tortoise import record_vector

pytestmark = pytest.mark.record_postgres

#: The recorded tenant scope the seeded rows live under. Deliberately unique to
#: this file: `journal_event` is APPEND-ONLY by trigger, so a scope a sibling
#: test also writes would make "the leg returned N rows" unattributable.
ORG = "org_11642_live"
GRAPH = "graph_11642_live"

RECORD_DB_ENV = "TEST_RECORD_DB_URI"

DIM = 384


# ── plumbing ───────────────────────────────────────────────────────────────

def _conn():
    """A connection to a Postgres carrying the record migrations, or skip."""
    dsn = os.environ.get(RECORD_DB_ENV)
    if not dsn:
        pytest.skip(f"{RECORD_DB_ENV} not set — no Postgres for the dense leg")
    psycopg2 = pytest.importorskip(
        "psycopg2", reason="psycopg2-binary is the record's driver")
    conn = psycopg2.connect(dsn)
    conn.autocommit = True
    return conn


def _vec(hot: int, *, dim: int = DIM) -> str:
    """A jsonb-encodable embedding whose cosine order is decided by `hot`.

    ``hot`` is the index of the single non-zero element, so the vector is a unit
    basis vector and the cosine distance between two of them is 1.0 (orthogonal)
    or 0.0 (identical) — an ordering no float noise can reorder.
    """
    values = [0.0] * dim
    values[hot] = 1.0
    return json.dumps(values)


@pytest.fixture(scope="module")
def schema():
    """The record schema, applied by THIS tree's migrations.

    `_ensure_record_schema` is imported rather than re-implemented: it is the ONE
    place that knows the apply order, the `creates`-conditional entries and the
    re-apply set (#9602/#9800), and a second copy here would be a second answer
    to "what does a migrated container look like".
    """
    from tests.test_9078_record_written_by_production_path import _ensure_record_schema

    conn = _conn()
    _ensure_record_schema(conn)
    with conn.cursor() as cur:
        cur.execute(
            "SELECT 1 FROM information_schema.columns WHERE table_schema='public' "
            "AND table_name='point' AND column_name='embedding_vec'")
        assert cur.fetchone(), (
            "the container has no `public.point.embedding_vec` — the vector "
            "migration did not apply, so every assertion here would report the "
            "graph fallback as a clean empty answer")
    return conn


@pytest.fixture()
def tenant(schema):
    """The `organizations`/`graphs` rows every seeded table FKs to.

    ⛔ ITS OWN FIXTURE, not a preamble inside `point_rows` (`#13265` review
    cycle-2 P2). `node_identity` carries FK `…_org_id_fkey` to `organizations`,
    so a test that seeds identities but takes only `schema` raises
    `ForeignKeyViolation` the moment it runs ALONE — measured on a fresh
    `pgvector/pgvector:pg16` with every record migration applied:

        Key (org_id)=(org_11642_live) is not present in table "organizations".

    It passed whole-file only because an earlier test's `point_rows` had already
    seeded the tenant. `check-test-isolation.sh` is a MODULE-level URI-capture
    lint and cannot see a cross-test fixture dependency, so nothing caught it.
    """
    with schema.cursor() as cur:
        cur.execute(
            "INSERT INTO public.organizations (id, name) VALUES (%s, %s) "
            "ON CONFLICT (id) DO NOTHING", (ORG, ORG))
        cur.execute(
            "INSERT INTO public.graphs (id, org_id, name) VALUES (%s, %s, %s) "
            "ON CONFLICT (id) DO NOTHING", (GRAPH, ORG, GRAPH))
    return schema


@pytest.fixture()
def point_rows(tenant):
    """A clean, uniquely-seeded tenant for one test, and its teardown."""
    conn = tenant
    with conn.cursor() as cur:

        def _seed(node_id, *, embedding, status=None, outdated=None,
                  is_operator=None, op_type=None, updated_at=None,
                  created_at=None, kind=None):
            # The node IDENTITY first: `public.point`'s (org, graph, label,
            # key) FK is the #9881 key move, and a point without an identity
            # row is a row the record refuses (measured: 23503).
            cur.execute(
                "INSERT INTO public.node_identity (org_id, graph_id, "
                "node_label, node_key) VALUES (%s, %s, 'Point', %s) "
                "ON CONFLICT DO NOTHING",
                (ORG, GRAPH, node_id or "anon"))
            cur.execute(
                "INSERT INTO public.point (org_id, graph_id, node_key, id, "
                "status, outdated, embedding, is_operator, op_type, "
                "updated_at, created_at, point_kind) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb, %s, %s, %s, %s, %s)",
                (ORG, GRAPH, node_id or "anon", node_id, status, outdated,
                 embedding, is_operator, op_type, updated_at, created_at, kind))

        yield _seed


@pytest.fixture(autouse=True)
def _clean_tenant(schema):
    """Every test starts from a known RECORD tenant, and leaves no record ROWS behind.

    ⛔ THE SWEEP RUNS BEFORE **AND AFTER** THE TEST. Only the leading half was
    here, so the docstring promised a teardown the fixture did not do: #13220's
    test left `object=2 subject=2` behind, measured after the whole file ran on a
    virgin `pgvector/pgvector:pg16` (review of #13265 P2) — and
    `test-record-postgres` runs these files in ONE container, so a row that
    survives here is ambient state the next file can pass on.

    ⛔ SCOPED TO ROWS, NOT TO THE TENANT — the `tenant` fixture (:98) INSERTs
    `public.organizations` / `public.graphs` and those deliberately SURVIVE every
    test: the sweep below deletes records only, and the two parent rows are the
    keys every seeded table FKs to. They are bounded (`ON CONFLICT (id) DO
    NOTHING`), so this is not growth — but an absolute "leaves none behind"
    claimed more than the sweep does, which is the same claim-vs-code class as the
    `rollback` below (review of #13265, round 4 N3).

    ⛔ `object`/`subject` are swept because that test writes them (the tuple only
    ever named the two tables the point tests used).

    ⛔ NO ROLLBACK, AND HERE IS WHY — this fixture's connection is AUTOCOMMIT.
    `_conn()` sets `conn.autocommit = True` (:57) and `_ensure_record_schema`
    never turns it off, so every statement commits as it runs and the test's
    closing NEGATIVE CONTROL (an `INSERT` the props CHECK refuses) raises into an
    IDLE session, not an aborted transaction: measured, `status: 0` after the
    refusal, and a plain `DELETE` immediately after it succeeds. An earlier form
    of this fixture carried a `rollback()` justified by an aborted transaction
    that does not exist — a stated mechanism the code contradicted, which is the
    class of comment this change exists to remove. If that connection ever stops
    being autocommit, the teardown fails LOUDLY (`InFailedSqlTransaction`) rather
    than silently skipping the sweep, which is the right direction.
    """
    conn = schema

    def _sweep() -> None:
        with conn.cursor() as cur:
            for table in ("point", "node_identity", "object", "subject"):
                cur.execute(
                    f"DELETE FROM public.{table} WHERE org_id=%s AND graph_id=%s",
                    (ORG, GRAPH))

    _sweep()
    yield
    _sweep()


def _unit(hot: int) -> list[float]:
    values = [0.0] * DIM
    values[hot] = 1.0
    return values


def _search_vec(entity_type="point", *, hot=0, limit=10,
                excluded_statuses=None):
    """One leg call against the armed container.

    Two things are passed EXPLICITLY and both are load-bearing:

    * the DSN — the leg's default resolution reads `TORTOISE_RECORD_DSN` (the
      production arming variable) and this job arms `TEST_RECORD_DB_URI`, so a
      test relying on the default would exercise the arming seam, not the SQL;
    * the APPLICATION role — `scope_connection` refuses a connection whose
      `current_user` can bypass RLS (#9600 cycle 2), and the provisioned DSN is
      the owner/superuser. `_app_role_dsn` is the sibling module's one spelling
      of that (a connect-time `options=-c role=`), imported rather than
      re-derived so the two files cannot disagree about which role is the app.
    """
    from tests.test_9078_record_written_by_production_path import _app_role_dsn

    dsn = _app_role_dsn(os.environ[RECORD_DB_ENV])
    scope = record_vector._Scope(org_id=ORG, graph_id=GRAPH)
    return record_vector.vector_search(
        scope, entity_type, _unit(hot), limit,
        record_dsn=dsn,
        excluded_statuses=excluded_statuses)


# ── the answer itself ──────────────────────────────────────────────────────

def test_the_sql_returns_ids_distances_and_recency_nearest_first(
        schema, point_rows):
    """The statement the two `queryNodes` sites became, executed.

    ⛔ Falsifiable: nothing else in this PR runs the SELECT at all. A typo in a
    column name, a `<=>` where `<->` belongs (a DIFFERENT metric — the graph
    index was COSINE), or a recency projection that drifts from
    `search_engine.recency_key_expr` is a failure this test is the only witness
    to.
    """
    point_rows("p_near", embedding=_vec(0), updated_at="2026-01-02")
    point_rows("p_far", embedding=_vec(1), updated_at="2026-01-01")

    rows = _search_vec("point", hot=0, limit=10)
    assert [row[0] for row in rows] == ["p_near", "p_far"], (
        f"cosine ordering is wrong (got {rows})")
    # distance, not similarity: the caller converts with `1 - d` (#5583), so a
    # perfect match must arrive as 0.0 and an orthogonal one as ~1.0.
    assert rows[0][1] == pytest.approx(0.0, abs=1e-6), rows[0]
    assert rows[1][1] == pytest.approx(1.0, abs=1e-6), rows[1]
    # The recency half rides the row so the caller's ONE ordering pass can use it.
    assert rows[0][2] == "2026-01-02", rows[0]


def test_a_non_384_embedding_is_stored_but_not_ann_indexed(schema, point_rows):
    """F8's population claim, executed: `record_embedding_vector` returns NULL.

    The leg filters on the DERIVED column, so a 768-wide vector (PR #3018 stores
    caller-supplied embeddings VERBATIM, so this is a live population) and a
    payload carrying a `null` are both invisible to the dense leg — stored, not
    ann-indexed. That is the documented semantics, and it is exactly why
    `run_vector_query` falls through to the graph on a zero-row record answer.
    """
    point_rows("p_ok", embedding=_vec(0))
    point_rows("p_wide", embedding=_vec(0, dim=768))
    bad = [0.0] * DIM
    bad[3] = None
    point_rows("p_null_bearing", embedding=json.dumps(bad))

    with schema.cursor() as cur:
        cur.execute(
            "SELECT id, embedding_vec IS NOT NULL FROM public.point "
            "WHERE org_id=%s AND graph_id=%s ORDER BY id", (ORG, GRAPH))
        derived = dict(cur.fetchall())
    assert derived == {"p_null_bearing": False, "p_ok": True, "p_wide": False}, (
        f"the generated column disagrees with its documented contract: {derived}")

    rows = _search_vec("point", hot=0, limit=10)
    assert [row[0] for row in rows] == ["p_ok"], rows


def test_the_schema_makes_a_null_join_key_UNREACHABLE(schema):
    """The NULL-key drop is defence-in-depth, not a lane a row can reach.

    `vector_search` drops a row whose key is NULL, for the same reason the graph
    leg's `WHERE n.<id_field> IS NOT NULL` exists: the key IS the join back to
    the node, and a `None` in the fused list is a de-reference waiting to happen.
    But the record cannot hold such a row — every served table's
    `chk_*_node_key_is_contract_key` requires its key column NOT NULL (#9881's
    key move: `node_key` IS the contract key) — so the filter is a backstop
    against a legacy row, and pretending otherwise with an invalid INSERT would
    be pinning a state the database refuses.

    ⛔ Measured, not assumed: this asserts the three constraints on the REAL
    schema, which is the guarantee the Python filter can only approximate.
    """
    # ⛔ #15735 (`#15702` slice 2) — `:Source` keys on its immutable `id`; `url`
    # is the LOOKUP property, and the pin now requires BOTH NOT NULL with
    # `node_key = id`. The row's claim is unchanged: the key column a
    # `vector_search` row joins back on is NOT NULL, so a NULL key is
    # unreachable rather than merely filtered.
    expected = {"point": "id", "source": "id", "event": "id"}
    with schema.cursor() as cur:
        for table, column in expected.items():
            cur.execute(
                "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
                "WHERE conname = %s", (f"chk_{table}_node_key_is_contract_key",))
            row = cur.fetchone()
            assert row, f"{table} has no contract-key CHECK"
            definition = row[0]
            assert f"{column} IS NOT NULL" in definition, (
                f"{table}'s contract-key CHECK does not require {column}: "
                f"{definition}")
            # …and it is the guard `record_vector` drops a NULL for, not a
            # different column.
            assert f"node_key = {column}" in definition, definition


# ── the shortfall assertion ────────────────────────────────────────────────

def test_a_COMPLETE_answer_never_raises_however_small_the_corpus(
        schema, point_rows):
    """The false-shortfall lane, executed — and the one an inverted `>` reds.

    Two rows exist and both come back. The leg counts the predicate's material
    only when the answer is SHORTER than the limit (the common case for a small
    tenant), finds `available == len(rows)`, and must NOT raise: an inverted
    `available >= len(rows)` turns every complete short answer on a small
    tenant into a reported shortfall, which is how a caller is trained to
    switch the assertion off.

    ⛔ The DISCRIMINATING half — that the count runs on the short path, and that
    a full window (`len(rows) == limit`) pays no count at all — is pinned
    without a database in
    `test_11642_vector_move.py::test_the_shortfall_compares_strictly_and_only_
    on_the_short_path`, because a live store cannot force a genuinely short
    answer deterministically (`hnsw.iterative_scan = strict_order` is the fix
    for exactly that, so a correct server will not produce one on demand).
    """
    point_rows("p_a", embedding=_vec(0))
    point_rows("p_b", embedding=_vec(1))

    short_of_limit = _search_vec("point", hot=0, limit=10)
    assert len(short_of_limit) == 2, short_of_limit

    exactly_the_limit = _search_vec("point", hot=0, limit=2)
    assert len(exactly_the_limit) == 2, exactly_the_limit


def test_the_shortfall_count_uses_the_SAME_predicate_as_the_read(
        schema, point_rows):
    """A terminal row is not "material the read owes" — the count mirrors it.

    Three rows exist, two are live, and the limit is generous. If the count
    ignored the status half it would report 3 available against 2 returned and
    raise — a false shortfall on a complete answer, on any store holding one
    retracted row. The read's completeness is the assertion; the count's value
    is read out of the failure message when one happens.
    """
    point_rows("p_live_a", embedding=_vec(0))
    point_rows("p_live_b", embedding=_vec(1))
    point_rows("p_retracted", embedding=_vec(2), status="retracted")

    rows = _search_vec("point", hot=0, limit=10)
    assert sorted(row[0] for row in rows) == ["p_live_a", "p_live_b"], (
        f"a terminal row changed either the answer or the count: {rows}")


# ── the two predicates the graph branches get for free ─────────────────────

def test_terminal_points_are_excluded_and_the_audit_opt_in_includes_them(
        schema, point_rows):
    """#689, executed: a retracted Point must not leak into vector results.

    The graph branches emit `_exclude_status_clause`; the record leg emits the
    SQL twin. The three rows below are the three arms of that rule: a terminal
    status, the legacy `outdated` flag (which `invalidate_point` sets while
    leaving status untouched), and the audit opt-in `()` which means "terminal
    rows IN".
    """
    point_rows("p_live", embedding=_vec(0))
    point_rows("p_retracted", embedding=_vec(1), status="retracted")
    point_rows("p_outdated", embedding=_vec(2), outdated=True)

    rows = _search_vec("point", hot=0, limit=10)
    assert [row[0] for row in rows] == ["p_live"], (
        f"a terminal row leaked into the dense leg: {rows}")

    opt_in = _search_vec("point", hot=0, limit=10, excluded_statuses=())
    assert sorted(row[0] for row in opt_in) == [
        "p_live", "p_outdated", "p_retracted"], (
        "`excluded_statuses=()` is the caller's terminal-rows-IN opt-in")
    assert len(opt_in) == 3


def test_a_hybrid_operator_is_served_by_the_canonical_identity(
        schema, point_rows):
    """#943, executed: an operator is `is_operator = true OR op_type IS NOT NULL`.

    A hybrid operator — `op_type` set, `is_operator` absent — is served by every
    other operator read in the repo (`ep.py`, `sdk.py`, `search_engine.py`). A
    record leg filtering on `is_operator IS TRUE` alone would silently miss it,
    and the miss is invisible: the graph leg keeps finding it, so only a
    comparison between the two legs can see the divergence.
    """
    point_rows("op_flag", embedding=_vec(0), is_operator=True,
               op_type="extract")
    point_rows("op_hybrid", embedding=_vec(1), op_type="extract")
    point_rows("p_claim", embedding=_vec(2))

    rows = _search_vec("operator", hot=0, limit=10)
    assert sorted(row[0] for row in rows) == ["op_flag", "op_hybrid"], (
        f"the record leg missed a canonical operator ({rows})")


def test_the_recency_key_is_the_CASE_not_a_bare_coalesce(schema, point_rows):
    """`search_engine.recency_key_expr` restated in SQL, executed.

    The CASE is load-bearing: a `coalesce(updated_at, created_at)` stops at the
    first NON-NULL, so an `updated_at` of `''` (the record's empty-string
    encoding, not NULL) would suppress a valid `created_at` and sort the row as
    OLDEST in the window while the tie-break called it NEWEST. Both rows below
    have the SAME distance, so the recency value is the only thing that differs.
    """
    point_rows("p_empty_updated", embedding=_vec(0), updated_at="",
               created_at="2026-05-01")
    point_rows("p_stale_updated", embedding=_vec(0), updated_at="2020-01-01",
               created_at="2020-01-01")

    rows = _search_vec("point", hot=0, limit=10)
    recency = {row[0]: row[2] for row in rows}
    assert recency["p_empty_updated"] == "2026-05-01", recency
    assert recency["p_stale_updated"] == "2020-01-01", recency


# ── the armed/unarmed contract, on a real server ───────────────────────────

# ── #13422: object/subject ARE record-served, with the `#689` cage ──────
#
# `#13220`'s read half. `object`/`subject` were withheld from `LABEL_SERVED`
# while their vector had no record column; they were STILL withheld after the
# column landed, because `search_engine._STATUS_FILTERED_LABELS` drops
# superseded/deprecated/archived/retracted entities from the dense leg and the
# record holds no `status` COLUMN for these two labels to filter on. `#13422`
# pays that cage from the record's OWN fold, so the labels are served and the
# exclusion is asserted here rather than assumed.
#
# ⛔ `journal_event` IS APPEND-ONLY BY TRIGGER, so the events seeded below
# SURVIVE the `_clean_tenant` sweep (which deletes node/identity/object/subject
# rows only). Every insert therefore carries a FIXED `seq` and `ON CONFLICT DO
# NOTHING`, so a second run converges on the same rows instead of colliding on
# the primary key — the same posture the file's header already demands of a
# scope another test could write.
_SEQ_OBJECT_ARCHIVED = 900101
_SEQ_SUBJECT_RETRACTED = 900102
_SEQ_OBJECT_POSITION_ENDED = 900103


def _seed_semantic(conn, label, key, *, embedding, superseded_by=None):
    """One `object`/`subject` row plus the `node_identity` row it FKs to.

    ⛔ `node_key = id` and `name IS NOT NULL` at this head
    (`chk_*_node_key_is_contract_key`, read off the LIVE constraint — the
    original migration's bare `node_key = name` is not what the deployed schema
    enforces), so all three are written from `key`. A seed that trusted the
    migration text over the constraint fails 23514 here, which is why
    `test_the_two_fingerprints_…` says the same thing at length.
    """
    table = label.lower()
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO public.node_identity "
            "(org_id, graph_id, node_label, node_key) "
            "VALUES (%s, %s, %s, %s) ON CONFLICT DO NOTHING",
            (ORG, GRAPH, label, key))
        cur.execute(
            f"INSERT INTO public.{table} "
            "(org_id, graph_id, node_key, id, name, superseded_by, embedding) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb)",
            (ORG, GRAPH, key, key, key, superseded_by, embedding))


def _seed_restatus(conn, *, seq, label, node_id, status):
    """The journal carrier of a NON-carrier terminal word, as the fold reads it.

    `deprecated`/`archived`/`retracted` are not reachable from any record
    COLUMN — the record refuses `status` in the props tail and carries no
    `status` column — so the only place they exist is the journal, written by
    `update_entity(status=…)` as `EntityMutated` carrying
    `state.status`. ⛔ The event is FLAT and keyed by `id`+`label`: `_PAYLOAD_EVENT`
    coalesces `payload -> 'event'` away when it is not an object, and a state op
    names its target by id (never by name — that is what `#9974`'s narrowing
    leg exists for).
    """
    payload = json.dumps({"id": node_id, "label": label, "state": {"status": status}})
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO public.journal_event "
            "(org_id, graph_id, seq, event_type, payload) "
            "VALUES (%s, %s, %s, 'EntityMutated', %s::jsonb) "
            "ON CONFLICT DO NOTHING",
            (ORG, GRAPH, seq, payload))


def _seed_stage_fold(conn, *, seq, object_name, event_kind):
    """The POSITION axis's carrier: a connector event the journal fold replays.

    `github.issue.closed` is a `BUILTIN_CONNECTOR_FOLDS` key mapping to the
    connector pipeline's `done` stage, whose slot is terminal — so the fold writes
    `isClosed: true` (and `pipelineSlot: done`) onto the named Object, exactly as
    a live stage advance does. The event names its Object by NAME (`object`), the
    connector leg's own coordinate; `event_type` stays `EventRecorded` because
    that is the row `read_lifecycle_events` admits for a fold event — the KIND
    lives in the payload.
    """
    payload = json.dumps({"eventKind": event_kind, "object": object_name})
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO public.journal_event "
            "(org_id, graph_id, seq, event_type, payload) "
            "VALUES (%s, %s, %s, 'EventRecorded', %s::jsonb) "
            "ON CONFLICT DO NOTHING",
            (ORG, GRAPH, seq, payload))


def test_a_live_object_is_found_by_a_dense_read_from_the_record(tenant):
    """⛔ INDICATOR 1, per label. `None` here is the `#13220`-era answer."""
    _seed_semantic(tenant, "Object", "o_13422_live", embedding=_vec(0))
    _seed_semantic(tenant, "Object", "o_13422_far", embedding=_vec(1))

    rows = _search_vec("object", hot=0, limit=10)
    assert rows is not None, (
        "the record answered `None` for `object` — the label is unserved again")
    assert [row[0] for row in rows] == ["o_13422_live", "o_13422_far"], rows
    # distance, not similarity — the caller converts with `1 - d`.
    assert rows[0][1] == pytest.approx(0.0, abs=1e-6), rows[0]


def test_a_live_subject_is_found_by_a_dense_read_from_the_record(tenant):
    """The Subject twin — `#1423`'s family, and the second half of indicator 1."""
    _seed_semantic(tenant, "Subject", "s_13422_live", embedding=_vec(2))

    rows = _search_vec("subject", hot=2, limit=10)
    assert rows is not None, (
        "the record answered `None` for `subject` — the label is unserved again")
    assert [row[0] for row in rows] == ["s_13422_live"], rows


def test_a_superseded_object_is_excluded_by_the_CARRIER_fold(tenant):
    """The `superseded` half of the cage, from the record's COLUMN carriers.

    `DERIVED_FROM_RECORD` (via `cache_projection.node_from_row`) folds
    `superseded_by`/`superseded_at` → `superseded`. Both rows are equally near,
    so an uncaged leg returns both — the assertion is what distinguishes them.
    """
    _seed_semantic(tenant, "Object", "o_13422_super", embedding=_vec(3),
                   superseded_by="o_13422_live")
    _seed_semantic(tenant, "Object", "o_13422_current", embedding=_vec(3))

    rows = _search_vec("object", hot=3, limit=10)
    assert [row[0] for row in rows] == ["o_13422_current"], (
        "a SUPERSEDED Object was served by the record leg — this is the #689 "
        f"regression the cage exists to prevent ({rows})")
    opt_in = _search_vec("object", hot=3, limit=10, excluded_statuses=())
    assert sorted(row[0] for row in opt_in) == [
        "o_13422_current", "o_13422_super"], opt_in


def test_halfvec_folded_search_ranks_survivors_across_rounds(tenant, monkeypatch):
    def embedding(y, z):
        return json.dumps([1.0, y, z] + [0.0] * (DIM - 3))

    # A0 and the B rows fill the first 64 halfvec candidates after the
    # superseded rows. Only A0 survives the first 32-row rerank and fold.
    for i in range(31):
        _seed_semantic(tenant, "Object", f"old{i}", embedding=_vec(0), superseded_by="A0")
    _seed_semantic(tenant, "Object", "A0", embedding=embedding(0.7072974, 0.6589158))
    for i in range(32):
        _seed_semantic(tenant, "Object", f"B{i}", embedding=embedding(0.7073000, 0.6589180))
    # Both second-round neighbors beat A0 at float32 precision.
    _seed_semantic(tenant, "Object", "C0", embedding=embedding(0.8574154, 0.4463798))
    _seed_semantic(tenant, "Object", "C1", embedding=embedding(0.8574174, 0.4463808))

    monkeypatch.setenv("TORTOISE_RECORD_VECTOR_HALFVEC", "0")
    expected = _search_vec("object", limit=2)
    assert [key for key, _, _ in expected] == ["C0", "C1"]
    monkeypatch.setenv("TORTOISE_RECORD_VECTOR_HALFVEC", "1")
    assert _search_vec("object", limit=2) == expected


def test_an_archived_object_is_excluded_by_the_records_JOURNAL_fold(tenant):
    """⛔ THE WORD THE TWO-VALUE SQL VIEW CANNOT EXPRESS (`#13335`).

    `archived` exists only in `journal_event.payload -> 'state' -> 'status'`.
    The SQL view answers `live` for it; the record's FOLD does not, which is why
    the leg uses the fold. A leg reading the view here would serve this row and
    report it as better recall.
    """
    _seed_semantic(tenant, "Object", "o_13422_arch", embedding=_vec(4))
    _seed_semantic(tenant, "Object", "o_13422_arch_live", embedding=_vec(4))
    _seed_restatus(tenant, seq=_SEQ_OBJECT_ARCHIVED, label="Object",
                   node_id="o_13422_arch", status="archived")

    rows = _search_vec("object", hot=4, limit=10)
    assert [row[0] for row in rows] == ["o_13422_arch_live"], (
        "an ARCHIVED Object was served by the record leg — the fold's four-word "
        f"vocabulary is not being applied ({rows})")
    # ⛔ THE VACUITY GUARD: the excluded row must be PROVABLY there and
    # ANN-visible, or "it was not returned" proves nothing. With the audit opt-in
    # BOTH come back, so the default read's single row is the CAGE's doing and not
    # a missing/tiny row.
    opt_in = _search_vec("object", hot=4, limit=10, excluded_statuses=())
    assert sorted(row[0] for row in opt_in) == [
        "o_13422_arch", "o_13422_arch_live"], opt_in


def test_a_retracted_subject_is_excluded_by_the_records_journal_fold(tenant):
    """The Subject twin, on a word `SUBJECT_STATUS_VALUES` refuses on WRITE.

    A `retracted` row can exist from a legacy/pre-fix writer, a raw Cypher
    producer or a JSONL replay, which is why the READ set stays wider than the
    write door (`#2977`). The cage is a property of what is STORED.
    """
    _seed_semantic(tenant, "Subject", "s_13422_retr", embedding=_vec(5))
    _seed_semantic(tenant, "Subject", "s_13422_retr_live", embedding=_vec(5))
    _seed_restatus(tenant, seq=_SEQ_SUBJECT_RETRACTED, label="Subject",
                   node_id="s_13422_retr", status="retracted")

    rows = _search_vec("subject", hot=5, limit=10)
    assert [row[0] for row in rows] == ["s_13422_retr_live"], (
        f"a RETRACTED Subject was served by the record leg ({rows})")
    # The vacuity guard, as in the archived test: both rows exist and are
    # ANN-visible, so the default read's answer is the cage's.
    opt_in = _search_vec("subject", hot=5, limit=10, excluded_statuses=())
    assert sorted(row[0] for row in opt_in) == [
        "s_13422_retr", "s_13422_retr_live"], opt_in


def test_an_object_ended_only_by_the_POSITION_axis_is_excluded(tenant):
    """⛔ THE CAGE IS TWO AXES (`#13034`, design §6) — THIS LEG CAGED ONE.

    `live._terminal_excluded` — the predicate BOTH graph dense branches cage with
    — excludes a row whose STATUS word is terminal **and** a row the POSITION axis
    records as ended (`isClosed`, or a `terminal` pipeline slot). Its docstring
    forbids a reader opting out of the position axis. An `:Object` closed by a
    connector stage fold carries `status` ABSENT (or `live`) with `isClosed` set,
    so a status-only cage HIDES it on the graph leg and SERVED it here: the `#689`
    fail-OPEN direction, silently, and it read as better recall. Both rows below
    are equally near, so an uncaged leg returns both and the assertion is what
    distinguishes them.

    ⛔ THE MARKER IS NOT A COLUMN: `public.object` has no `is_closed`, and the
    value reaches `node.props` through the journal fold — `github.issue.closed`
    folds to the connector pipeline's `done` stage (`BUILTIN_CONNECTOR_FOLDS`),
    whose slot is terminal, so `apply_stage_fold` writes `isClosed: true`.
    """
    _seed_semantic(tenant, "Object", "o_13422_closed", embedding=_vec(7))
    _seed_semantic(tenant, "Object", "o_13422_closed_live", embedding=_vec(7))
    _seed_stage_fold(tenant, seq=_SEQ_OBJECT_POSITION_ENDED,
                     object_name="o_13422_closed",
                     event_kind="github.issue.closed")

    rows = _search_vec("object", hot=7, limit=10)
    assert [row[0] for row in rows] == ["o_13422_closed_live"], (
        "an Object ended ONLY by the POSITION axis (`isClosed`, status absent) "
        "was served by the record leg — the graph leg hides it, so this is the "
        f"#689 fail-open reported as better recall ({rows})")
    # ⛔ THE VACUITY GUARD, as in the archived/retracted cases: the excluded row
    # must be PROVABLY there and ANN-visible, or "it was not returned" proves
    # nothing. With the audit opt-in BOTH come back, so the default read's single
    # row is the CAGE's doing and not a missing/tiny row.
    opt_in = _search_vec("object", hot=7, limit=10, excluded_statuses=())
    assert sorted(row[0] for row in opt_in) == [
        "o_13422_closed", "o_13422_closed_live"], opt_in


def test_the_audit_opt_in_returns_terminal_rows_on_the_record_leg(tenant):
    """`excluded_statuses=()` is the caller's terminal-rows-IN opt, mirrored.

    The graph branches emit NO status clause for it, so a record leg that kept
    excluding would make the two legs disagree about the same request.
    """
    _seed_semantic(tenant, "Object", "o_13422_optin_super", embedding=_vec(6),
                   superseded_by="o_13422_optin_live")
    _seed_semantic(tenant, "Object", "o_13422_optin_live", embedding=_vec(6))

    rows = _search_vec("object", hot=6, limit=10, excluded_statuses=())
    assert sorted(row[0] for row in rows) == [
        "o_13422_optin_live", "o_13422_optin_super"], rows


def test_a_caged_short_answer_does_not_raise_a_shortfall(tenant):
    """The prefetch's `available` is the FOLDED count, not the raw row count.

    The shortfall assertion exists to catch a truncated ANN answer; a row the
    CAGE removed is not truncation. `_folded_terminal_keys` returns the
    non-terminal-with-vector count from the same prefetch, so `available` and the
    returned rows are measured on the same predicate.

    ⛔ THE MUTANT THIS CATCHES IS NOT "a pre-cage `count(*)`" (`#13466` cycle 5,
    P3 — the earlier docstring named that, and it is UNREACHABLE: on the folded
    path `available` is always non-None, so the `count(*)` branch in
    `vector_search` never runs). The reachable mutant is counting a terminal row
    into `available` — i.e. incrementing it before
    `_folded_terminal_keys`'s status check's `continue` instead of after — which
    makes the filter's material figure exceed the rows it returned and raises
    `VectorShortfall` for a corpus that is complete.
    """
    _seed_semantic(tenant, "Object", "o_13422_short_super", embedding=_vec(7),
                   superseded_by="o_13422_short_live")
    _seed_semantic(tenant, "Object", "o_13422_short_live", embedding=_vec(7))

    rows = _search_vec("object", hot=7, limit=10)
    assert [row[0] for row in rows] == ["o_13422_short_live"], rows


# ── #13220: object/subject carry their fingerprints, and the index is real ──

def test_the_two_fingerprints_are_columns_on_object_and_subject(tenant):
    """#13220's APPLIED half — on the only leg that can apply the migration.

    ⛔ WHY THIS FILE. The PGlite drill has exactly one runner
    (`supabase/tests/pglite/validate.mjs`) and it cannot provide pgvector, so it
    SKIPS both `20261109000001` and `20261117000001` — which is why the #13220
    block in `supabase/tests/20261012000001_record_schema.sql` is guarded on
    `to_regprocedure('public.record_embedding_vector(jsonb)')` and is therefore
    SILENT on PGlite. This test is the UNGUARDED arm: here the migrations are
    applied for real on `pgvector/pgvector:pg16`, and `test-record-postgres`
    fails the job on ANY skip (#9551), so this cannot pass by absence.

    The functional half is the point. The hazard #13220 exists to avoid is two
    declared, HNSW-indexed columns that nothing fills, so this asserts the
    GENERATED column actually DERIVES from a carried payload and stays NULL for
    one that is not a 384-long all-numeric array — the contract #11642's
    `test_a_non_384_embedding_is_stored_but_not_ann_indexed` pins for `point`.
    """
    bad = [0.0] * DIM
    bad[3] = None
    rows = {
        ("Object", "fp-object-ok"): _vec(0),
        ("Object", "fp-object-bad"): json.dumps(bad),
        ("Subject", "fp-subject-ok"): _vec(0),
        ("Subject", "fp-subject-bad"): json.dumps(bad),
    }
    with tenant.cursor() as cur:
        for (label, key) in rows:
            cur.execute(
                "INSERT INTO public.node_identity "
                "(org_id, graph_id, node_label, node_key) "
                "VALUES (%s, %s, %s, %s) ON CONFLICT DO NOTHING",
                (ORG, GRAPH, label, key))
        # `chk_*_node_key_is_contract_key` requires `name IS NOT NULL AND
        # id IS NOT NULL AND node_key = id` (read off the LIVE constraint; a bare
        # `node_key = name` insert is refused — measured while writing this test),
        # so `id` is written explicitly beside `name`.
        for (label, key), payload in rows.items():
            table = label.lower()
            cur.execute(
                f"INSERT INTO public.{table} "
                "(org_id, graph_id, node_key, id, name, embedding) "
                "VALUES (%s, %s, %s, %s, %s, %s::jsonb)",
                (ORG, GRAPH, key, key, key, payload))

        # 1. the four columns, and only `embedding_vec` is GENERATED
        cur.execute(
            "SELECT table_name, column_name, is_generated "
            "FROM information_schema.columns WHERE table_schema='public' "
            "AND table_name IN ('object','subject') "
            "AND column_name IN ('embedding','embedding_vec') "
            "ORDER BY table_name, column_name")
        cols = cur.fetchall()
        assert {(t, c) for t, c, _ in cols} == {
            ("object", "embedding"), ("object", "embedding_vec"),
            ("subject", "embedding"), ("subject", "embedding_vec")}, cols
        for table, column, generated in cols:
            expected = "ALWAYS" if column == "embedding_vec" else "NEVER"
            assert generated == expected, (table, column, generated)

        # 2. both halfvec HNSW indexes exist on the cosine opclass the leg
        #    orders by, and the retired legacy float32 HNSW indexes are gone
        cur.execute(
            "SELECT indexname, indexdef FROM pg_indexes "
            "WHERE schemaname='public' AND indexname IN ("
            "'idx_object_embedding_vec_halfvec_hnsw',"
            "'idx_subject_embedding_vec_halfvec_hnsw',"
            "'idx_object_embedding_vec_hnsw',"
            "'idx_subject_embedding_vec_hnsw')")
        idx = dict(cur.fetchall())
        assert set(idx) == {
            "idx_object_embedding_vec_halfvec_hnsw",
            "idx_subject_embedding_vec_halfvec_hnsw"}, idx
        for name, definition in idx.items():
            assert "USING hnsw" in definition, (name, definition)
            assert "record_embedding_halfvec(embedding_vec)" in definition, (name, definition)
            assert "halfvec(384)" in definition, (name, definition)
            assert "halfvec_cosine_ops" in definition, (name, definition)

        # 3. the GENERATED column DERIVES — an indexed column nothing fills is the
        #    state the migration itself calls worse than an absence.
        for table in ("object", "subject"):
            prefix = "fp-object" if table == "object" else "fp-subject"
            cur.execute(
                f"SELECT node_key, embedding_vec IS NOT NULL, "
                f"       vector_dims(embedding_vec) FROM public.{table} "
                "WHERE org_id=%s AND graph_id=%s ORDER BY node_key",
                (ORG, GRAPH))
            derived = [(k, notnull, dims) for k, notnull, dims in cur.fetchall()
                       if k.startswith(prefix)]
            assert derived == [
                (f"{prefix}-bad", False, None),
                (f"{prefix}-ok", True, DIM),
            ], (table, derived)

        # 4. the props refusal is NOT relaxed by the column: the fingerprint's
        #    home is the COLUMN, and a payload cannot smuggle the name into the
        #    open tail. Asserted as a NEGATIVE CONTROL, not as a string.
        for table in ("object", "subject"):
            cur.execute(
                "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
                "WHERE conname = %s", (f"chk_{table}_props_no_derived",))
            row = cur.fetchone()
            assert row and "embedding" in row[0], (table, row)
        with pytest.raises(Exception) as excinfo:
            cur.execute(
                "INSERT INTO public.object "
                "(org_id, graph_id, node_key, id, name, props) "
                "VALUES (%s, %s, 'fp-object-tail', 'fp-object-tail', "
                "        'fp-object-tail', '{\"embedding\": [0.0]}'::jsonb)",
                (ORG, GRAPH))
        assert "chk_object_props_no_derived" in str(excinfo.value), excinfo.value


# ── a parked handle must not outlive a MIGRATION pass ──────────────────────
#
# The pool parks the READ door's handle IN TRANSACTION **on purpose** (its reset
# is at REUSE, not at release — `record_writer._park_connection`), so a parked
# handle holds an `AccessShareLock` on every record table that read touched until
# its transaction ends. The bound for that is SERVER-side
# (`IDLE_IN_TRANSACTION_TIMEOUT_SECONDS`, 60 s) — which does NOT bound a
# `CREATE POLICY`: the migration's `AccessExclusiveLock` is refused by the parked
# `AccessShareLock` immediately, and the migration's own connection is the one
# that waits. `_ensure_record_schema` is that migration pass, and it runs in
# `test_12894_record_cursor_live.py`'s module fixture AFTER this file has served
# `object`/`subject` reads — so the two sessions are the SAME test process.
#
# MEASURED at `0f153899` (#13466): the `test-record-postgres` leg reds with
# `psycopg2.errors.DeadlockDetected` at `test_12894_record_cursor_live.py`'s
# setup for ALL 43 of its tests (CI run 44306051806, and reproduced twice
# locally on a fresh `pgvector/pgvector:pg16`), while a clean `origin/main` tree
# on the same image passes 3/3. `origin/main` never reaches this shape because
# `object`/`subject` answered `None` before any statement ran — this PR is what
# makes the fold read the record on those labels.


def _parked_record_sessions(dsn: str) -> list[int]:
    """The process's OTHER sessions left `idle in transaction` holding record locks.

    Deliberately keyed on the SERVED state rather than on the pool's internals: a
    handle is dangerous exactly when the server says it is idle inside a
    transaction that still holds relation locks, whatever the client thinks.
    """
    psycopg2 = pytest.importorskip(
        "psycopg2", reason="psycopg2-binary is the record's driver")
    conn = psycopg2.connect(dsn)
    conn.autocommit = True
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT DISTINCT a.pid FROM pg_stat_activity AS a "
                "  JOIN pg_locks AS l ON l.pid = a.pid "
                "  JOIN pg_class AS c ON c.oid = l.relation "
                "  JOIN pg_namespace AS n ON n.oid = c.relnamespace "
                "WHERE a.pid <> pg_backend_pid() "
                "  AND a.datname = current_database() "
                "  AND a.state LIKE 'idle in transaction%' "
                "  AND l.granted AND l.locktype = 'relation' "
                "  AND n.nspname = 'public' "
                "ORDER BY a.pid")
            return [row[0] for row in cur.fetchall()]
    finally:
        conn.close()


def test_the_migration_pass_releases_a_parked_handle_before_it_applies_DDL(tenant):
    """The migration pass must not leave a parked handle holding record locks.

    Non-vacuous by construction: the leading assertion refuses to pass unless the
    read really left a parked handle, so the pin cannot silently stop witnessing
    anything if the pool's parking behaviour changes.
    """
    from tests.test_9078_record_written_by_production_path import _ensure_record_schema

    _seed_semantic(tenant, "Object", "o_13422_parked", embedding=_vec(7))
    rows = _search_vec("object", hot=7, limit=10)
    assert [row[0] for row in rows] == ["o_13422_parked"], rows

    dsn = os.environ[RECORD_DB_ENV]
    parked = _parked_record_sessions(dsn)
    assert parked, (
        "the dense read left NO handle parked idle in transaction, so the "
        "assertion below cannot witness anything — the pool's parking has "
        "changed and this pin must be re-derived, not deleted")

    # ⛔ A BOUND ON THE PASS ITSELF, not a wall-clock reading: the parked
    # handle's transaction is ended by the SERVER after 60 s
    # (`IDLE_IN_TRANSACTION_TIMEOUT_SECONDS`), so without a `lock_timeout` this
    # test would merely take a minute and then pass — and a minute of blocking
    # DDL is the same defect one `deadlock_timeout` away from the `DeadlockDetected`
    # the leg actually reports. 10 s is far above what an uncontended `CREATE
    # POLICY` on an empty table costs and far below the 60 s the parked
    # transaction would otherwise hold.
    conn = _conn()
    with conn.cursor() as cur:
        cur.execute("SET lock_timeout = '10s'")
    _ensure_record_schema(conn)

    remaining = _parked_record_sessions(dsn)
    assert not remaining, (
        "a record read's parked handle survived the migration pass: it still "
        f"holds AccessShare locks on the record tables (pids {remaining}), and "
        "the pass's `CREATE POLICY` takes AccessExclusive on those same tables "
        "— which is the `DeadlockDetected` that reds the whole "
        "`test_12894_record_cursor_live.py` module (#13466)")


def test_halfvec_index_accepts_all_float32_writes(schema, point_rows):
    """#5004 inputs must survive maintaining both HNSW indexes during expand."""
    for key, pair in (("large", [70000.0, 1.0]), ("huge", [1e30, 0.0]),
                      ("zero", [0.0, 0.0])):
        point_rows(key, embedding=json.dumps(pair + [0.0] * (DIM - 2)))
    point_rows("missing", embedding=None)
    with schema.cursor() as cur:
        cur.execute(
            "SELECT id, embedding_vec IS NOT NULL, "
            "public.record_embedding_halfvec(embedding_vec)::public.vector::real[] "
            "FROM public.point WHERE org_id=%s AND graph_id=%s", (ORG, GRAPH))
        values = {key: (present, vector) for key, present, vector in cur.fetchall()}
    assert values["missing"] == (False, None)
    assert values["zero"] == (True, [0.0] * DIM)
    assert values["huge"] == (True, _unit(0))
    assert values["large"][1][:2] == pytest.approx([1.0, 1 / 70000], abs=1e-7)


def test_halfvec_concurrent_build_with_parallel_workers():
    """A serial or temporary-table build cannot expose parallel-unsafe helpers."""
    from tortoise.record_writer import _release_pooled_connections

    # Concurrent validation waits for old snapshots, including parked reads.
    _release_pooled_connections()
    table = f"halfvec_build_{uuid4().hex}"
    index = f"{table}_hnsw"
    with closing(_conn()) as conn, conn.cursor() as cur:
        cur.execute("SET max_parallel_maintenance_workers = 2")
        cur.execute("SET min_parallel_table_scan_size = 0")
        cur.execute("SET maintenance_work_mem = '32MB'")  # fits Docker's default /dev/shm
        cur.execute("SET client_min_messages = debug1")
        cur.execute(f"CREATE TABLE public.{table} (embedding_vec public.vector(384)) "
                    "WITH (parallel_workers = 2)")
        try:
            cur.execute(
                f"INSERT INTO public.{table} "
                "SELECT array_prepend(i::real, array_fill(1::real, ARRAY[383]))::public.vector "
                "FROM generate_series(1, 9000) i")
            assert cur.rowcount == 9000
            cur.execute("SELECT pg_relation_size(%s::regclass)", (f"public.{table}",))
            assert cur.fetchone()[0] > 8 * 1024 * 1024
            cur.execute(
                f"CREATE INDEX CONCURRENTLY {index} ON public.{table} USING hnsw "
                "((public.record_embedding_halfvec(embedding_vec)::public.halfvec(384)) "
                "public.halfvec_cosine_ops)")
            assert any("worker processed" in message and "processed 0 " not in message
                       for message in conn.notices), conn.notices
            cur.execute("SELECT indisvalid FROM pg_index WHERE indexrelid = %s::regclass",
                        (f"public.{index}",))
            assert cur.fetchone() == (True,)
            cur.execute("SET enable_seqscan = off")
            cur.execute(
                f"EXPLAIN (COSTS OFF) SELECT embedding_vec FROM public.{table} "
                "ORDER BY public.record_embedding_halfvec(embedding_vec)::public.halfvec(384) "
                "<=> %s::public.halfvec(384) LIMIT 10", (_vec(0),))
            plan = "\n".join(row[0] for row in cur.fetchall())
            assert f"Index Scan using {index}" in plan, plan
        finally:
            cur.execute(f"DROP TABLE public.{table}")


@pytest.fixture()
def indexed_cursor(monkeypatch):
    """Run the production query as the tenant, even on tiny test populations."""
    import psycopg2

    from tests.test_9078_record_written_by_production_path import _app_role_dsn
    from tortoise.record_projection import scope_connection

    monkeypatch.delenv("TORTOISE_RECORD_VECTOR_HALFVEC", raising=False)
    dsn = _app_role_dsn(os.environ[RECORD_DB_ENV])
    with closing(psycopg2.connect(dsn)) as conn, scope_connection(conn, ORG) as cur:
        cur.execute("SELECT current_user, rolbypassrls FROM pg_roles WHERE rolname=current_user")
        assert cur.fetchone() == ("tortoise_record_app", False)
        # Discourage the tenant btree + sort and sequential scans on tiny tables.
        cur.execute("SET LOCAL enable_sort = off")
        cur.execute("SET LOCAL enable_seqscan = off")
        cur.execute("SET LOCAL jit = off")
        cur.execute("SET LOCAL hnsw.iterative_scan = strict_order")
        yield cur


def _indexed_points(cur, query, k):
    sql, params = record_vector.knn_statement(
        "point", record_vector._Scope(ORG, GRAPH), query, k, halfvec=True)
    cur.execute("EXPLAIN (ANALYZE, COSTS OFF) " + sql, params)
    plan = "\n".join(row[0] for row in cur.fetchall())
    assert "Index Scan using idx_point_embedding_vec_halfvec_hnsw" in plan, plan
    cur.execute(sql, params)
    return cur.fetchall()


def _exact_points(cur, query, k):
    # Adding zero makes the order ineligible for either approximate index.
    cur.execute(
        "SELECT id, (embedding_vec <=> %s::public.vector) + 0 AS distance, created_at "
        "FROM public.point WHERE org_id=%s AND graph_id=%s AND status IS NULL "
        "AND embedding_vec IS NOT NULL ORDER BY distance LIMIT %s",
        (json.dumps(query), ORG, GRAPH, k))
    return cur.fetchall()


def test_halfvec_index_plan_and_exact_rerank(point_rows, indexed_cursor):
    """Plan the served statement under RLS and compare it to a full float32 sort."""
    # These first two round to the same halfvec. Only the f32 rerank can
    # distinguish them. A terminal row closer than either must be filtered.
    for i, y in enumerate((0.5002, 0.5001, 0.6, 0.7, 0.8, 0.9)):
        point_rows(f"p{i}", embedding=json.dumps([1.0, y] + [0.0] * (DIM - 2)),
                   created_at=f"2026-01-0{i + 1}")
    point_rows("hidden", embedding=_vec(0), status="retracted")
    expected = _exact_points(indexed_cursor, _unit(0), 2)
    assert [r[0] for r in expected] == ["p1", "p0"]
    assert _indexed_points(indexed_cursor, _unit(0), 2) == expected
    assert _search_vec(limit=2) == expected


def test_halfvec_preserves_close_float32_ranking(point_rows, indexed_cursor):
    # Rounding both operands to unit float32 vectors can reverse this order.
    query = [1.0] * DIM
    point_rows("closer", embedding=json.dumps([1.027, *query[1:]]), created_at="2026-01-01")
    point_rows("farther", embedding=json.dumps([0.946, *query[1:]]), created_at="2026-01-01")

    expected = _exact_points(indexed_cursor, query, 1)
    assert [key for key, _, _ in expected] == ["closer"]
    assert _indexed_points(indexed_cursor, query, 1) == expected
    legacy_sql, legacy_params = record_vector.knn_statement(
        "point", record_vector._Scope(ORG, GRAPH), query, 1, halfvec=False)
    indexed_cursor.execute(legacy_sql, legacy_params)
    assert indexed_cursor.fetchall() == expected


@pytest.mark.parametrize("scale", [1e38, 1e-38])
def test_halfvec_reranks_extreme_float32_vectors(point_rows, indexed_cursor, scale):
    aligned = [scale] + [0.0] * (DIM - 1)
    point_rows("aligned", embedding=json.dumps(aligned))
    point_rows("competitor", embedding=json.dumps([1.0, 1.0] + [0.0] * (DIM - 2)))

    for query in (_unit(0), aligned):
        rows = _indexed_points(indexed_cursor, query, 1)
        assert [(key, distance) for key, distance, _ in rows] == [("aligned", 0.0)]


def test_halfvec_retrieves_underflow_and_overflow_vectors(point_rows, indexed_cursor):
    for key, scale in (("tiny", 1e-9), ("large", 70000.0), ("zero", 0.0)):
        point_rows(key, embedding=json.dumps([scale] + [0.0] * (DIM - 1)))
    point_rows("orthogonal", embedding=_vec(1))
    point_rows("missing", embedding=None)

    rows = _indexed_points(indexed_cursor, _unit(0), 2)
    assert {key for key, _, _ in rows} == {"tiny", "large"}
    assert [distance for _, distance, _ in rows] == pytest.approx([0.0, 0.0], abs=1e-7)


def test_halfvec_recall_at_ten_against_exact_cosine(tenant, indexed_cursor):
    """Compare the halfvec indexed reader to exact float32 cosine on 20 mixed-scale clusters."""
    from psycopg2.extras import execute_values

    # Perturb every coordinate around a fixed centroid. Orthogonal basis
    # vectors would tie across clusters, making HNSW traversal unstable.
    rng = Random(17475)
    queries = []
    rows = []
    scales = (1e-8, 1.0, 50000.0, 0.01)
    for cluster in range(20):
        query = [rng.uniform(-1, 1) for _ in range(DIM)]
        queries.append(query)
        for member in range(20):
            scale = scales[member % len(scales)]
            vector = [scale * (x + rng.uniform(-0.5, 0.5)) for x in query]
            key = f"c{cluster}_m{member}"
            rows.append((ORG, GRAPH, key, key, json.dumps(vector)))

    # Batch the same two inserts as point_rows to avoid 800 round trips.
    with tenant.cursor() as cur:
        execute_values(cur, "INSERT INTO public.node_identity "
                       "(org_id, graph_id, node_label, node_key) VALUES %s",
                       [(ORG, GRAPH, "Point", row[2]) for row in rows])
        execute_values(cur, "INSERT INTO public.point "
                       "(org_id, graph_id, node_key, id, embedding) VALUES %s", rows)

    k = 10
    half_hits = 0
    for query in queries:
        truth = {row[0] for row in _exact_points(indexed_cursor, query, k)}
        assert len(truth) == k
        half = _indexed_points(indexed_cursor, query, k)
        half_hits += len(truth.intersection(row[0] for row in half))

    half_recall = half_hits / (len(queries) * k)
    assert half_recall >= 0.95


def test_halfvec_contract_drops_legacy_hnsw_and_fails_closed_without_valid_replacements(schema):
    """#17475 contract: retired float32 HNSW indexes stay gone, concept/columns survive,
    re-apply is idempotent, search_path is restored, invalid replacements and unexpected
    drop targets fail closed, and preflight guards execute before any DROP INDEX."""
    from pathlib import Path

    import psycopg2

    from tortoise.record_writer import _release_pooled_connections

    # Release parked pooled readers from earlier tests so DDL never stalls on AccessShareLock.
    _release_pooled_connections()

    contract_sql = (
        Path(__file__).resolve().parents[1]
        / "supabase/migrations/20261227015000_record_drop_legacy_float32_hnsw.sql"
    ).read_text()
    tables = ("point", "event", "object", "source", "subject")
    legacy_names = {f"idx_{t}_embedding_vec_hnsw" for t in tables}
    halfvec_names = {f"idx_{t}_embedding_vec_halfvec_hnsw" for t in tables}

    def _open_tx():
        conn = psycopg2.connect(os.environ[RECORD_DB_ENV])
        conn.autocommit = False
        with conn.cursor() as cur:
            cur.execute("SET LOCAL lock_timeout = '10s'")
        return conn

    # 1. Migrated schema has all 5 exact halfvec HNSW indexes, 0 legacy float32 HNSW indexes,
    #    idx_concept_embedding_vec_hnsw intact, and all 5 embedding_vec vector(384) columns intact.
    with schema.cursor() as cur:
        cur.execute(
            "SELECT i.relname, ix.indisvalid, ix.indisready, ix.indpred IS NULL, "
            "       pg_get_indexdef(i.oid) "
            "FROM pg_index ix "
            "JOIN pg_class i ON i.oid = ix.indexrelid "
            "JOIN pg_namespace n ON n.oid = i.relnamespace "
            "WHERE n.nspname = 'public' AND i.relname LIKE 'idx_%_embedding_vec%hnsw'"
        )
        rows = {r[0]: r[1:] for r in cur.fetchall()}
        assert legacy_names.isdisjoint(rows), rows
        assert halfvec_names <= set(rows), rows
        assert "idx_concept_embedding_vec_hnsw" in rows, rows
        for name in halfvec_names:
            valid, ready, full, indexdef = rows[name]
            assert (valid, ready, full) == (True, True, True), (name, rows[name])
            assert "USING hnsw" in indexdef and "halfvec_cosine_ops" in indexdef, (name, indexdef)

        cur.execute(
            "SELECT table_name, is_generated "
            "FROM information_schema.columns "
            "WHERE table_schema = 'public' AND column_name = 'embedding_vec' "
            "  AND table_name = ANY(%s)",
            (list(tables),),
        )
        assert dict(cur.fetchall()) == {t: "ALWAYS" for t in tables}

    # 2. Idempotent re-apply succeeds under default and restricted search_paths,
    #    restores caller search_path, and ignores same-named indexes in other schemas.
    for initial_sp in (None, "pg_catalog"):
        with closing(_open_tx()) as tx_conn:
            try:
                with tx_conn.cursor() as cur:
                    cur.execute("CREATE SCHEMA other_17475")
                    cur.execute("CREATE TABLE other_17475.unrelated (k int)")
                    cur.execute(
                        "CREATE INDEX idx_point_embedding_vec_hnsw "
                        "ON other_17475.unrelated (k)"
                    )
                    if initial_sp is not None:
                        cur.execute(f"SET LOCAL search_path = {initial_sp}")
                    cur.execute("SHOW search_path")
                    before_sp = cur.fetchone()[0]
                    cur.execute(contract_sql)
                    cur.execute("SHOW search_path")
                    assert cur.fetchone()[0] == before_sp
                    cur.execute(
                        "SELECT 1 FROM pg_catalog.pg_indexes "
                        "WHERE schemaname = 'other_17475' "
                        "  AND indexname = 'idx_point_embedding_vec_hnsw'"
                    )
                    assert cur.fetchone() == (1,)
            finally:
                tx_conn.rollback()

    # 3. With all 5 genuine legacy indexes present alongside valid halfvec indexes,
    #    contract drops all 5 legacy indexes and leaves halfvec + concept intact.
    with closing(_open_tx()) as tx_conn:
        try:
            with tx_conn.cursor() as cur:
                for t in tables:
                    cur.execute(
                        f"CREATE INDEX idx_{t}_embedding_vec_hnsw "
                        f"ON public.{t} USING hnsw (embedding_vec public.vector_cosine_ops)"
                    )
                cur.execute(contract_sql)
                cur.execute(
                    "SELECT indexname FROM pg_indexes "
                    "WHERE schemaname = 'public' AND indexname LIKE 'idx_%_embedding_vec%hnsw'"
                )
                present = {r[0] for r in cur.fetchall()}
                assert legacy_names.isdisjoint(present), present
                assert halfvec_names <= present, present
                assert "idx_concept_embedding_vec_hnsw" in present, present
        finally:
            tx_conn.rollback()

    # 4. Fail-closed guard: missing any single halfvec index refuses with the index name.
    for missing_table in tables:
        missing_idx = f"idx_{missing_table}_embedding_vec_halfvec_hnsw"
        legacy_idx = f"idx_{missing_table}_embedding_vec_hnsw"
        with closing(_open_tx()) as tx_conn:
            try:
                with tx_conn.cursor() as cur:
                    cur.execute(
                        f"CREATE INDEX {legacy_idx} "
                        f"ON public.{missing_table} USING hnsw (embedding_vec public.vector_cosine_ops)"
                    )
                    cur.execute(f"DROP INDEX public.{missing_idx}")
                    with pytest.raises(psycopg2.errors.RaiseException) as exc_info:
                        cur.execute(contract_sql)
                    assert missing_idx in str(exc_info.value)
            finally:
                tx_conn.rollback()

    # 5. Fail-closed guard: every replacement-index catalog predicate is enforced
    #    independently (schema, parent table, index name, indisvalid, indisready,
    #    partial predicate, access method, opclass schema/name, and exact expression).
    replacement_bad_cases = (
        (
            "wrong_schema",
            (
                "DROP INDEX public.idx_subject_embedding_vec_halfvec_hnsw",
                "CREATE SCHEMA other_tbl_17475",
                "CREATE TABLE other_tbl_17475.subject (embedding_vec public.vector(384))",
                "CREATE INDEX idx_subject_embedding_vec_halfvec_hnsw "
                "ON other_tbl_17475.subject USING hnsw "
                "((public.record_embedding_halfvec(embedding_vec)::public.halfvec(384)) "
                "public.halfvec_cosine_ops)",
            ),
        ),
        (
            "wrong_parent_table",
            (
                "DROP INDEX public.idx_subject_embedding_vec_halfvec_hnsw",
                "CREATE INDEX idx_subject_embedding_vec_halfvec_hnsw "
                "ON public.event USING hnsw "
                "((public.record_embedding_halfvec(embedding_vec)::public.halfvec(384)) "
                "public.halfvec_cosine_ops)",
            ),
        ),
        (
            "wrong_index_name",
            (
                "DROP INDEX public.idx_subject_embedding_vec_halfvec_hnsw",
                "CREATE INDEX idx_subject_embedding_vec_halfvec_hnsw_alt "
                "ON public.subject USING hnsw "
                "((public.record_embedding_halfvec(embedding_vec)::public.halfvec(384)) "
                "public.halfvec_cosine_ops)",
            ),
        ),
        (
            "indisvalid_false",
            (
                "UPDATE pg_catalog.pg_index SET indisvalid = false "
                "WHERE indexrelid = 'public.idx_subject_embedding_vec_halfvec_hnsw'::regclass",
            ),
        ),
        (
            "indisready_false",
            (
                "UPDATE pg_catalog.pg_index SET indisready = false "
                "WHERE indexrelid = 'public.idx_subject_embedding_vec_halfvec_hnsw'::regclass",
            ),
        ),
        (
            "partial_predicate",
            (
                "DROP INDEX public.idx_subject_embedding_vec_halfvec_hnsw",
                "CREATE INDEX idx_subject_embedding_vec_halfvec_hnsw ON public.subject USING hnsw "
                "((public.record_embedding_halfvec(embedding_vec)::public.halfvec(384)) "
                "public.halfvec_cosine_ops) WHERE embedding_vec IS NOT NULL",
            ),
        ),
        (
            "btree",
            (
                "DROP INDEX public.idx_subject_embedding_vec_halfvec_hnsw",
                "CREATE INDEX idx_subject_embedding_vec_halfvec_hnsw ON public.subject (node_key)",
            ),
        ),
        (
            "ivfflat_am_with_foreign_hnsw_decoy",
            (
                "DROP INDEX public.idx_subject_embedding_vec_halfvec_hnsw",
                "CREATE INDEX idx_subject_embedding_vec_halfvec_hnsw ON public.subject USING ivfflat "
                "((public.record_embedding_halfvec(embedding_vec)::public.halfvec(384)) "
                "public.halfvec_cosine_ops)",
                "CREATE SCHEMA decoy_m62_17475",
                "CREATE TABLE decoy_m62_17475.t (v public.vector(384))",
                "CREATE INDEX idx_subject_embedding_vec_halfvec_hnsw "
                "ON decoy_m62_17475.t USING hnsw (v public.vector_cosine_ops)",
            ),
        ),
        (
            "wrong_opclass_schema",
            (
                "DROP INDEX public.idx_subject_embedding_vec_halfvec_hnsw",
                "CREATE SCHEMA other_ops_17475",
                "CREATE OPERATOR CLASS other_ops_17475.halfvec_cosine_ops "
                "FOR TYPE public.halfvec USING hnsw AS "
                "OPERATOR 1 public.<=> (public.halfvec, public.halfvec) FOR ORDER BY float_ops, "
                "FUNCTION 1 public.halfvec_negative_inner_product(public.halfvec, public.halfvec), "
                "FUNCTION 2 public.l2_norm(public.halfvec), "
                "FUNCTION 3 public.hnsw_halfvec_support(internal)",
                "CREATE INDEX idx_subject_embedding_vec_halfvec_hnsw ON public.subject USING hnsw "
                "((public.record_embedding_halfvec(embedding_vec)::public.halfvec(384)) "
                "other_ops_17475.halfvec_cosine_ops)",
            ),
        ),
        (
            "float32_opclass",
            (
                "DROP INDEX public.idx_subject_embedding_vec_halfvec_hnsw",
                "CREATE INDEX idx_subject_embedding_vec_halfvec_hnsw "
                "ON public.subject USING hnsw (embedding_vec public.vector_cosine_ops)",
            ),
        ),
        (
            "l2_opclass",
            (
                "DROP INDEX public.idx_subject_embedding_vec_halfvec_hnsw",
                "CREATE INDEX idx_subject_embedding_vec_halfvec_hnsw ON public.subject USING hnsw "
                "((public.record_embedding_halfvec(embedding_vec)::public.halfvec(384)) "
                "public.halfvec_l2_ops)",
            ),
        ),
        (
            "wrapped_expression",
            (
                "DROP INDEX public.idx_subject_embedding_vec_halfvec_hnsw",
                "CREATE INDEX idx_subject_embedding_vec_halfvec_hnsw ON public.subject USING hnsw "
                "((public.l2_normalize(public.record_embedding_halfvec(embedding_vec))::public.halfvec(384)) "
                "public.halfvec_cosine_ops)",
            ),
        ),
        (
            "wrong_schema_helper",
            (
                "DROP INDEX public.idx_subject_embedding_vec_halfvec_hnsw",
                "CREATE SCHEMA other_fn_17475",
                "CREATE FUNCTION other_fn_17475.record_embedding_halfvec(v public.vector(384)) "
                "RETURNS public.halfvec LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE "
                "SET search_path = pg_catalog, public "
                "AS $$ SELECT public.l2_normalize(v)::public.halfvec(384); $$",
                "CREATE INDEX idx_subject_embedding_vec_halfvec_hnsw ON public.subject USING hnsw "
                "((other_fn_17475.record_embedding_halfvec(embedding_vec)::public.halfvec(384)) "
                "public.halfvec_cosine_ops)",
            ),
        ),
        (
            "direct_cast_no_helper",
            (
                "DROP INDEX public.idx_subject_embedding_vec_halfvec_hnsw",
                "CREATE INDEX idx_subject_embedding_vec_halfvec_hnsw ON public.subject USING hnsw "
                "((embedding_vec::public.halfvec(384)) public.halfvec_cosine_ops)",
            ),
        ),
        (
            "wrong_dim_383",
            (
                "DROP INDEX public.idx_subject_embedding_vec_halfvec_hnsw",
                "CREATE INDEX idx_subject_embedding_vec_halfvec_hnsw ON public.subject USING hnsw "
                "((public.subvector(public.record_embedding_halfvec(embedding_vec), 1, 383)::public.halfvec(383)) "
                "public.halfvec_cosine_ops)",
            ),
        ),
    )
    for label, setup_stmts in replacement_bad_cases:
        with closing(_open_tx()) as tx_conn:
            try:
                with tx_conn.cursor() as cur:
                    for stmt in setup_stmts:
                        cur.execute(stmt)
                    with pytest.raises(psycopg2.errors.RaiseException) as exc_info:
                        cur.execute(contract_sql)
                    assert "idx_subject_embedding_vec_halfvec_hnsw" in str(exc_info.value), (
                        label,
                        str(exc_info.value),
                    )
            finally:
                tx_conn.rollback()

    # 6. Fail-closed guard: unexpected existing relation carrying ANY of the five
    #    legacy drop-target names is refused (unrelated btree under every drop name,
    #    plus conflicting catalog metadata for parent table, column attnum, indexrelid,
    #    partial predicate, ivfflat, wrong opclass schema, L2 opclass, and expression).
    for target_table in tables:
        target_idx = f"idx_{target_table}_embedding_vec_hnsw"
        with closing(_open_tx()) as tx_conn:
            try:
                with tx_conn.cursor() as cur:
                    cur.execute("CREATE TABLE public.unrelated_17475 (k int)")
                    cur.execute(
                        f"CREATE INDEX {target_idx} ON public.unrelated_17475 (k)"
                    )
                    with pytest.raises(psycopg2.errors.RaiseException) as exc_info:
                        cur.execute(contract_sql)
                    assert target_idx in str(exc_info.value), (
                        target_table,
                        str(exc_info.value),
                    )
            finally:
                tx_conn.rollback()

    target_bad_cases = (
        (
            "unrelated_hnsw_with_decoy_table",
            (
                "CREATE TABLE public.unrelated_m109_17475 (v public.vector(384))",
                "CREATE INDEX idx_point_embedding_vec_hnsw "
                "ON public.unrelated_m109_17475 USING hnsw (v public.vector_cosine_ops)",
                "CREATE SCHEMA decoy_m109_17475",
                "CREATE TABLE decoy_m109_17475.point (embedding_vec public.vector(384))",
            ),
        ),
        (
            "wrong_parent_table",
            (
                "CREATE INDEX idx_point_embedding_vec_hnsw "
                "ON public.event USING hnsw (embedding_vec public.vector_cosine_ops)",
            ),
        ),
        (
            "partial_predicate",
            (
                "CREATE INDEX idx_point_embedding_vec_hnsw "
                "ON public.point USING hnsw (embedding_vec public.vector_cosine_ops) "
                "WHERE embedding_vec IS NOT NULL",
            ),
        ),
        (
            "ivfflat_am",
            (
                "CREATE INDEX idx_point_embedding_vec_hnsw "
                "ON public.point USING ivfflat (embedding_vec public.vector_cosine_ops)",
            ),
        ),
        (
            "wrong_opclass_schema",
            (
                "CREATE SCHEMA other_leg_ops_17475",
                "CREATE OPERATOR CLASS other_leg_ops_17475.vector_cosine_ops "
                "FOR TYPE public.vector USING hnsw AS "
                "OPERATOR 1 public.<=> (public.vector, public.vector) FOR ORDER BY float_ops, "
                "FUNCTION 1 public.vector_negative_inner_product(public.vector, public.vector), "
                "FUNCTION 2 public.vector_norm(public.vector)",
                "CREATE INDEX idx_point_embedding_vec_hnsw "
                "ON public.point USING hnsw (embedding_vec other_leg_ops_17475.vector_cosine_ops)",
            ),
        ),
        (
            "l2_opclass",
            (
                "CREATE INDEX idx_point_embedding_vec_hnsw "
                "ON public.point USING hnsw (embedding_vec public.vector_l2_ops)",
            ),
        ),
        (
            "wrong_column_with_sibling_valid_index",
            (
                "ALTER TABLE public.point ADD COLUMN other_vec public.vector(384)",
                "CREATE INDEX idx_point_embedding_vec_hnsw "
                "ON public.point USING hnsw (other_vec public.vector_cosine_ops)",
                "CREATE INDEX idx_point_decoy_valid_hnsw "
                "ON public.point USING hnsw (embedding_vec public.vector_cosine_ops)",
            ),
        ),
        (
            "expression_index",
            (
                "CREATE INDEX idx_point_embedding_vec_hnsw "
                "ON public.point USING hnsw "
                "((public.l2_normalize(embedding_vec)::public.vector(384)) public.vector_cosine_ops)",
            ),
        ),
    )
    for label, setup_stmts in target_bad_cases:
        with closing(_open_tx()) as tx_conn:
            try:
                with tx_conn.cursor() as cur:
                    for stmt in setup_stmts:
                        cur.execute(stmt)
                    with pytest.raises(psycopg2.errors.RaiseException) as exc_info:
                        cur.execute(contract_sql)
                    assert "idx_point_embedding_vec_hnsw" in str(exc_info.value), (
                        label,
                        str(exc_info.value),
                    )
            finally:
                tx_conn.rollback()

    # Wrong column with a decoy table whose `embedding_vec` has the exact same
    # pg_attribute.attnum as `public.point.other_vec` (pins `a.attrelid = t.oid`).
    with closing(_open_tx()) as tx_conn:
        try:
            with tx_conn.cursor() as cur:
                cur.execute("ALTER TABLE public.point ADD COLUMN other_vec public.vector(384)")
                cur.execute(
                    "SELECT attnum FROM pg_catalog.pg_attribute "
                    "WHERE attrelid = 'public.point'::regclass AND attname = 'other_vec'"
                )
                other_attnum = cur.fetchone()[0]
                filler_cols = ", ".join(f"c{i} int" for i in range(1, other_attnum))
                cur.execute("CREATE SCHEMA decoy_m111_17475")
                cur.execute(
                    f"CREATE TABLE decoy_m111_17475.same_attnum "
                    f"({filler_cols}, embedding_vec public.vector(384))"
                )
                cur.execute(
                    "SELECT attnum FROM pg_catalog.pg_attribute "
                    "WHERE attrelid = 'decoy_m111_17475.same_attnum'::regclass "
                    "  AND attname = 'embedding_vec'"
                )
                assert cur.fetchone() == (other_attnum,)
                cur.execute(
                    "CREATE INDEX idx_point_embedding_vec_hnsw "
                    "ON public.point USING hnsw (other_vec public.vector_cosine_ops)"
                )
                with pytest.raises(psycopg2.errors.RaiseException) as exc_info:
                    cur.execute(contract_sql)
                assert "idx_point_embedding_vec_hnsw" in str(exc_info.value)
        finally:
            tx_conn.rollback()

    # 7. Fail-closed guard: missing record_embedding_halfvec helper refuses explicitly.
    with closing(_open_tx()) as tx_conn:
        try:
            with tx_conn.cursor() as cur:
                for name in halfvec_names:
                    cur.execute(f"DROP INDEX public.{name}")
                cur.execute("DROP FUNCTION public.record_embedding_halfvec(public.vector)")
                with pytest.raises(psycopg2.errors.RaiseException) as exc_info:
                    cur.execute(contract_sql)
                assert "record_embedding_halfvec" in str(exc_info.value)
        finally:
            tx_conn.rollback()

    # 8. Guard-order proof (non-vacuous): a second session holds AccessShareLock on
    #    tables carrying committed legacy indexes while contract_sql runs with a short
    #    lock_timeout. Any DROP INDEX executed before either preflight guard fails with
    #    LockNotAvailable instead of the intended RaiseException.
    with closing(_conn()) as admin_conn:
        try:
            with admin_conn.cursor() as cur:
                cur.execute("SET lock_timeout = '10s'")
                for t in tables:
                    cur.execute(
                        f"CREATE INDEX IF NOT EXISTS idx_{t}_embedding_vec_hnsw "
                        f"ON public.{t} USING hnsw (embedding_vec public.vector_cosine_ops)"
                    )

            guard_order_cases = (
                (
                    "replacement_guard_before_point_event_object_source_drops",
                    "public.point, public.event, public.object, public.source",
                    ("DROP INDEX public.idx_subject_embedding_vec_halfvec_hnsw",),
                    "idx_subject_embedding_vec_halfvec_hnsw",
                ),
                (
                    "replacement_guard_before_subject_drop",
                    "public.subject",
                    ("DROP INDEX public.idx_point_embedding_vec_halfvec_hnsw",),
                    "idx_point_embedding_vec_halfvec_hnsw",
                ),
                (
                    "target_guard_before_point_event_object_source_drops",
                    "public.point, public.event, public.object, public.source",
                    (
                        "DROP INDEX public.idx_subject_embedding_vec_hnsw",
                        "CREATE TABLE public.unrelated_order_17475 (k int)",
                        "CREATE INDEX idx_subject_embedding_vec_hnsw "
                        "ON public.unrelated_order_17475 (k)",
                    ),
                    "idx_subject_embedding_vec_hnsw",
                ),
                (
                    "target_guard_before_subject_drop",
                    "public.subject",
                    (
                        "DROP INDEX public.idx_point_embedding_vec_hnsw",
                        "CREATE TABLE public.unrelated_order_17475 (k int)",
                        "CREATE INDEX idx_point_embedding_vec_hnsw "
                        "ON public.unrelated_order_17475 (k)",
                    ),
                    "idx_point_embedding_vec_hnsw",
                ),
            )
            for label, lock_tables, setup_stmts, expected_token in guard_order_cases:
                with closing(_open_tx()) as blocker_conn, closing(_open_tx()) as tx_conn:
                    try:
                        with blocker_conn.cursor() as bcur:
                            bcur.execute(f"LOCK TABLE {lock_tables} IN ACCESS SHARE MODE")
                        with tx_conn.cursor() as cur:
                            for stmt in setup_stmts:
                                cur.execute(stmt)
                            cur.execute("SET LOCAL lock_timeout = '200ms'")
                            with pytest.raises(psycopg2.errors.RaiseException) as exc_info:
                                cur.execute(contract_sql)
                            assert expected_token in str(exc_info.value), (
                                label,
                                str(exc_info.value),
                            )
                    finally:
                        tx_conn.rollback()
                        blocker_conn.rollback()
        finally:
            with admin_conn.cursor() as cur:
                cur.execute("SET lock_timeout = '10s'")
                for t in tables:
                    cur.execute(f"DROP INDEX IF EXISTS public.idx_{t}_embedding_vec_hnsw")


def test_entity_indexed_review_is_scoped_and_rederived(schema, monkeypatch):
    from types import SimpleNamespace

    from tests.test_9078_record_written_by_production_path import _app_role_dsn
    from tortoise import embeddings, entity_resolver, record_writer
    from tortoise.ep_visibility import ep_visibility_scope
    from tortoise.sdk import TortoiseSDK

    dsn = _app_role_dsn(os.environ[RECORD_DB_ENV])
    monkeypatch.setattr(record_writer, "record_dsn", lambda *a, **kw: dsn)
    monkeypatch.setattr(embeddings, "_encode", lambda texts: ([[1., 0.]] * len(texts), False))
    monkeypatch.setattr(entity_resolver, "apply_entity_merge", lambda sdk, cid, sid, **kw: {
        "survivor_id": sid, "aliases": [], "merge_id": "reviewed"})
    subjects = [["a", "quartz", None, "role", 1, None, None, []],
                ["b", "zulu", None, "role", 2, None, None, []]]
    objects = [["o", "quartz", None, "other", 0, None, None, []]]

    def query(sql, **kwargs):
        assert "RETURN n.id, n.name" in sql
        return SimpleNamespace(result_set=subjects if "n:Subject" in sql else objects)

    updates = []
    sdk = SimpleNamespace(_get_proj=lambda: SimpleNamespace(g=SimpleNamespace(query=query)),
                          _record_tenant=(ORG, GRAPH),
                          _update_entity=lambda cid, **kw: updates.append(kw))
    assert not entity_resolver.entity_candidates(sdk._get_proj().g)
    isolated = TortoiseSDK._list_dedup_candidates(sdk, "entity")
    assert [(r["id"], r["existing_id"], r["method"], r["auto_mergeable"])
            for r in isolated] == [("b", "a", "semantic", False)]
    subjects.append(["h", "hidden", None, "role", 0, None, None, []])
    with ep_visibility_scope(frozenset({"a", "b", "o"})):
        assert TortoiseSDK._list_dedup_candidates(sdk, "entity") == isolated
        for action in ("merge", "reject"):
            review = TortoiseSDK._approve_entity_merge(sdk, "b", action, (["Subject"], {}))
            assert review["target_id"] == "a"
        assert updates[0]["_target_label"] == "Subject"
        assert updates[0]["dedup_rejected_targets"] == ["a"]
        subjects[1][5:8] = ["reject", "a", ["a"]]
        assert not TortoiseSDK._list_dedup_candidates(sdk, "entity")

    subjects[:] = [[str(i), name, None, "role", i, None, None, []]
                   for i, name in enumerate(("C", "C++", "C#"))]
    assert not TortoiseSDK._list_dedup_candidates(sdk, "entity")
    # GiST alone can recover a fuzzy pair with no shared lexical block.
    subjects[:] = [["a", "moss", None, "role", 1, None, None, []],
                   ["b", "boss", None, "role", 2, None, None, []]]
    monkeypatch.setattr(embeddings, "_encode", lambda texts: (None, False))
    assert not entity_resolver.entity_candidates(sdk._get_proj().g)
    row, = TortoiseSDK._list_dedup_candidates(sdk, "entity")
    assert row["method"] == "fuzzy" and not row["auto_mergeable"]


def test_entity_index_plans_and_transaction_cleanup(schema, monkeypatch, caplog):
    from types import SimpleNamespace

    import psycopg2.extensions

    from tests.test_9078_record_written_by_production_path import _app_role_dsn
    from tortoise import entity_semantic as semantic
    from tortoise import record_serve, record_writer

    dsn = _app_role_dsn(os.environ[RECORD_DB_ENV])
    monkeypatch.setattr(record_writer, "record_dsn", lambda *a, **kw: dsn)
    plans = {}

    class Inspect(psycopg2.extensions.cursor):
        def execute(self, query, *args):
            if fail == "missing" and isinstance(query, str) and "gist_trgm_ops" in query:
                query = query.replace("gist_trgm_ops", "unavailable_trgm_ops")
            if query in (semantic._TRIGRAM, semantic._VECTOR):
                super().execute("EXPLAIN " + query)
                plans[query] = "\n".join(row[0] for row in self)
                if fail == "abort" and query == semantic._VECTOR:
                    # Abort the real transaction after the first lookup.
                    super().execute("SELECT 1/0")
            return super().execute(query, *args)

    rng = Random(17487)
    rows = [{"id": str(i), "label": "Subject", "folded": f"{rng.getrandbits(48):012x}"}
            for i in range(2501)]
    vectors = semantic.encode_names(
        rows, lambda texts: ([[rng.random(), rng.random()] for _ in texts], False))
    with closing(record_serve.open_record(dsn)) as conn:
        # Inspect this exact session before it goes back to the pool.
        borrowed = SimpleNamespace(cursor=lambda: conn.cursor(cursor_factory=Inspect),
                                   rollback=conn.rollback, close=lambda: None)
        monkeypatch.setattr(record_serve, "open_record", lambda _: borrowed)
        for fail in (None, "abort", "missing"):
            pairs = semantic.indexed_pairs(rows, vectors, (ORG, GRAPH))
            if fail:
                error = "DivisionByZero" if fail == "abort" else "UndefinedObject"
                assert not pairs and error in caplog.text
            else:
                assert pairs
                assert "Index Scan using er_name" in plans[semantic._TRIGRAM]
                assert "Index Scan using er_vector" in plans[semantic._VECTOR]
            with conn.cursor() as cur:
                cur.execute("SELECT relname FROM pg_class "
                            "WHERE relname IN ('er_admitted', 'er_name', 'er_vector')")
                assert cur.fetchall() == []
