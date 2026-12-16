"""Per-capture graph-operation accounting (#3359).

Pins the instrumentation that makes graph operations countable per captured
session: ``_GuardedGraph.query`` records every op into the active capture
counter, split read/write by leading verb and attributed to the capture phase
(``session_store`` / ``extraction`` / ``commit`` / ``belief``).

The integration test runs a real capture through the offline MockModel
extractor (``TORTOISE_SESSION_LLM_MOCK=1`` seam) on an embedded DB — no
provider key, no network. It asserts the counter is NON-ZERO and
PHASE-ATTRIBUTED, which is the contract that keeps the measurement honest: a
counter that silently reports 0 would be worse than no counter at all.
"""
from __future__ import annotations

import pytest

from tortoise.graph_ops import (
    PHASES,
    GraphOpsCounter,
    capture_phase,
    classify_op,
    count_graph_ops,
    distribution_from_rows,
    record_graph_op,
)
from tortoise.sdk import TortoiseSDK

CONV = [
    {"role": "user", "content": "I think the auth dead-end is the top issue. "
                                "We decided to ship serve --http first."},
    {"role": "assistant", "content": "Agreed. Evidence suggests the website "
                                     "config is the root cause."},
    {"role": "user", "content": "ok"},
]


@pytest.fixture(autouse=True)
def _mock_extractor(monkeypatch):
    """Offline MockModel extractor (#822 seam) — zero network, deterministic."""
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")


# ── unit: verb classification ─────────────────────────────────────────
@pytest.mark.parametrize("cypher,expected", [
    ("MERGE (t:Point {id:$id}) SET t.content=$c", "write"),
    ("CREATE (n:Point {id:$id})", "write"),
    ("SET n.content = $c", "write"),
    ("DETACH DELETE n", "write"),
    ("MATCH (n:Point) WHERE n.id IN $ids RETURN n.id", "read"),
    ("CALL db.idx.fulltext.queryNodes('Point', $q) YIELD node RETURN node",
     "read"),
    # leading comments/whitespace must not defeat the verb read
    ("\n\n  // a comment\n MERGE (n:Point {id:$id})", "write"),
    ("/* block */ MATCH (n) RETURN n", "read"),
    # documented limitation: a chained read-then-write classifies by the
    # LEADING verb (matches the #3359 hand-measurement rule; total is
    # unaffected, only the read/write split).
    ("MATCH (s:Session {id:$sid}), (t:Point {id:$tid}) MERGE (s)-[:CONTAINS]->(t)",
     "read"),
    ("MATCH (n:Point {id:$id}) DETACH DELETE n", "read"),
])
def test_classify_op(cypher, expected):
    assert classify_op(cypher) == expected


def test_record_graph_op_inert_without_active_capture():
    """No active capture → the choke point records nothing anywhere (the
    counter object passed in is only touched while counting is active)."""
    counter = GraphOpsCounter()
    record_graph_op("MERGE (n:Point)")  # must not raise / no counter to hit
    assert counter.total == 0
    with count_graph_ops(counter):
        record_graph_op("MERGE (n:Point)")
        record_graph_op("MATCH (n) RETURN n")
    assert counter.total == 2
    assert counter.writes == 1
    assert counter.reads == 1
    # after the context exits, recording is inert again
    record_graph_op("MERGE (n:Point)")
    assert counter.total == 2


def test_extract_marker_splits_reads_and_writes():
    """Inside the ``extract`` phase, reads → extraction, writes → commit."""
    counter = GraphOpsCounter()
    with count_graph_ops(counter), capture_phase("extract"):
        record_graph_op("MATCH (n) RETURN n")          # read  → extraction
        record_graph_op("MERGE (n:Point {id:$id})")    # write → commit
    assert counter.by_phase["extraction"]["read"] == 1
    assert counter.by_phase["commit"]["write"] == 1
    assert counter.by_phase["extraction"]["write"] == 0
    assert counter.by_phase["commit"]["read"] == 0


def test_distribution_shape():
    rows = [
        {"total": 100, "read": 80, "write": 20, "turns": 4},
        {"total": 200, "read": 170, "write": 30, "turns": 6},
        {"total": 300, "read": 260, "write": 40, "turns": 8},
        {"total": 400, "read": 350, "write": 50, "turns": 10},
    ]
    d = distribution_from_rows(rows)
    assert d["sessions"] == 4
    assert d["median"] == 250.0
    assert d["p95"] == 400.0
    assert d["min"] == 100.0 and d["max"] == 400.0
    assert d["read_total"] == 860 and d["write_total"] == 140
    assert distribution_from_rows([])["sessions"] == 0


def test_distribution_tolerates_malformed_fields():
    """A stored row with an unusable read/write/turns value is read as 0 —
    the reader must never abort the whole distribution on one bad row."""
    rows = [
        {"total": 10, "read": "n/a", "write": 1, "turns": 1},
        {"total": 100, "read": 90, "write": 10, "turns": 100},
        {"total": 5, "read": 5, "write": None, "turns": 0},
    ]
    d = distribution_from_rows(rows)
    assert d["sessions"] == 3
    assert d["read_total"] == 95   # "n/a" → 0, None → 0
    assert d["write_total"] == 11
    # per-session rates 10/1=10, 100/100=1, 5/0→0 → median 1.0
    assert d["median_per_turn"] == 1.0


def test_capture_phase_rejects_unknown_phase():
    """An unknown phase must RAISE, not mint a bucket ``as_dict`` omits —
    otherwise ``total != sum(by_phase)`` silently in the emitted row."""
    with pytest.raises(ValueError), capture_phase("typo_phase"):
        pass  # pragma: no cover


def test_counter_rejects_unknown_phase_via_the_public_class():
    """The invariant is enforced at the class boundary too, not only in
    ``capture_phase`` — ``GraphOpsCounter`` is exported."""
    with pytest.raises(ValueError):
        GraphOpsCounter().record("typo_phase", "read")


def test_distribution_reads_the_emitted_namespaced_shape():
    """The production read path aggregates the emitted ``graph_ops_*`` props
    from ``analytics_events``: ``distribution_from_rows`` must canonicalise
    them. Reporting all zeros here is the silent-loss failure the module
    exists to prevent."""
    rows = [{
        "session_id": "s1", "graph_ops_turns": 4, "graph_ops_total": 400,
        "graph_ops_read": 350, "graph_ops_write": 50,
        "graph_ops_by_phase": {
            "session_store": {"read": 1, "write": 1, "total": 2}},
    }]
    d = distribution_from_rows(rows)
    assert d["total_ops"] == 400
    assert d["read_total"] == 350 and d["write_total"] == 50
    assert d["sessions"] == 1 and d["distinct_sessions"] == 1


def test_distribution_distinct_sessions_dedupes_a_retry():
    """``sessions`` counts capture ATTEMPTS; a retried session emits a second
    row with the same id, so ``distinct_sessions`` is the deduped count."""
    rows = [
        {"session_id": "s1", "total": 100, "read": 90, "write": 10, "turns": 4},
        {"session_id": "s1", "total": 120, "read": 100, "write": 20, "turns": 4},
        {"session_id": "s2", "total": 80, "read": 70, "write": 10, "turns": 4},
    ]
    d = distribution_from_rows(rows)
    assert d["sessions"] == 3
    assert d["distinct_sessions"] == 2


def _metered_scope(handle) -> tuple | None:
    """The (STORE, graph) a ``_GuardedGraph`` handle belongs to.

    A graph NAME is not an identity: two embedded stores both call their graph
    ``tortoise``, so scoping on the name alone would bill one store's traffic to
    the other. ``_GuardedGraph`` wraps ONE projection (``__slots__ = ("_g",
    "_proj")``), so the projection is the authoritative witness — ``_path`` for
    the embedded lane, ``_host`` for the server lane; ``FalkorProjection`` sets
    one of them or raises, so those two ARE the identity.

    ``None`` when neither is readable: an unresolvable handle is then counted
    as foreign (a loud under-count against ``total``) instead of collapsing
    into a shared sentinel key, which is exactly the name-only conflation this
    function exists to prevent. There is deliberately no ``id(proj.db)``
    fallback — ``id(None)`` is the SAME key for every projection without a
    ``db``, and ``id()`` is recyclable, so such a key can alias a dead object.
    """
    proj = getattr(handle, "_proj", None)
    if proj is None:
        return None
    store = getattr(proj, "_path", None)
    if store is None:
        store = getattr(proj, "_host", None)
    if store is None:
        return None
    return (store, getattr(proj, "_graph_name", None))


# ── integration: a real capture reports a non-zero, phase-attributed count ──
def test_capture_reports_nonzero_phase_attributed_ops(tmp_path, monkeypatch, *, stats=None):
    """A real capture reports a non-zero, phase-attributed, EXACT op count.

    ``stats`` is an opt-in sink for the caller's use — the pin below runs this
    same body and must observe that the foreign population it manufactures
    actually existed. A sink rather than a return value, because pytest turns
    a non-``None`` return into ``PytestReturnNotNoneWarning``, which this
    repo's config does not raise. Nothing here asserts on ``foreign``: during a
    one-store capture a foreign op is #10004's generator, not this test's
    contract.

    ⛔ Read the oracle's SCOPE before its numbers (main-red, cf15bded5). CI
    reported ``98 ops recorded for 614 guarded queries issued during the
    capture — a double count`` and that reading is WRONG twice over:

    * it is not a double count — 98 is not 2x 614 (nor 614 of 98); a double
      count at the choke point shows as ``total ≈ 2x``, and the recorded
      number was the SMALLER one;
    * the 614 was never this capture's traffic. ``monkeypatch.setattr`` on
      ``_GuardedGraph.query`` patches a CLASS, so an unscoped counter sees
      every guarded query in the PROCESS: other tenants' handles, unbound
      worker threads, a concurrent sweep. In that CI session the captured log
      shows 34 foreign tenant graphs (``org_ev-000728…000761``) being opened
      for the FIRST time inside the measured window — a population the capture
      does not own, and the shape of the surplus (516 ≈ 15 per graph). A
      process-wide total can only ever measure "all graph work in the process
      while a capture ran", which is not the figure this module publishes.

    ⛔ THE ASSERTION IS THEREFORE SCOPED, NOT RELAXED. It still demands exact
    equality — but against the guarded queries issued ON THIS CAPTURE'S OWN
    GRAPH, which is the population the choke point is supposed to meter. A
    double count still shows here (2x), a dropped record still shows here
    (under-count), and neither can be hidden by a busy neighbour: an op on
    another graph is counted as ``foreign`` and is never compared to ``total``.
    """
    import tortoise.graph_ops as graph_ops
    from tortoise.projection import _GuardedGraph

    # An INDEPENDENT ORACLE for the headline number. ``total`` is BY
    # CONSTRUCTION ``sum(by_phase)``, so comparing those two can never detect a
    # double count — doubling every op moves both sides together, and an
    # earlier version of this test could not fail for that reason. Counting the
    # guarded queries ACTUALLY ISSUED does: if the choke point recorded one op
    # twice, ``total`` would be 2x this number.
    own = {"scope": None}
    issued = {"n": 0, "unmetered": 0, "foreign": 0}
    _real_query = _GuardedGraph.query
    _real_ro_query = _GuardedGraph.ro_query

    def _count_issued(self, real, cypher, *args, **kwargs):
        if own["scope"] is not None and _metered_scope(self) != own["scope"]:
            # ANOTHER (store, graph)'s op: not this capture's work, and no
            # capture meters it. Counted apart so a busy process can never be
            # mistaken for a double count (see the docstring).
            issued["foreign"] += 1
            return real(self, cypher, *args, **kwargs)
        issued["n"] += 1
        if graph_ops._ACTIVE.get() is None:
            # On OUR graph but with no counter in context: the op is issued
            # and silently unmetered (an unbound thread — the failure
            # ``bind_metering_context`` exists to prevent). Separated out so
            # the message names it instead of blaming a phantom double count.
            issued["unmetered"] += 1
        return real(self, cypher, *args, **kwargs)

    def _counting_query(self, cypher, *args, **kwargs):
        return _count_issued(self, _real_query, cypher, *args, **kwargs)

    def _counting_ro_query(self, cypher, *args, **kwargs):
        return _count_issued(self, _real_ro_query, cypher, *args, **kwargs)

    monkeypatch.setattr(_GuardedGraph, "query", _counting_query)
    monkeypatch.setattr(_GuardedGraph, "ro_query", _counting_ro_query)

    sdk = TortoiseSDK(db_path=str(tmp_path / "gops.db"))
    try:
        # Resolve the capture's own (store, graph) BEFORE anything is measured —
        # `_get_proj()` issues setup queries of its own, and until the scope is
        # known no query can be classified.
        own["scope"] = _metered_scope(sdk._get_proj().g)
        assert own["scope"] is not None, "could not resolve the capture's store"
        # warm-up: index creation etc. is NOT a captured session and must not
        # leak into any capture's count.
        sdk._capture_session(CONV, session_id="warmup_000")
        issued.update(n=0, unmetered=0, foreign=0)  # measure ONLY the capture
        res = sdk._capture_session(CONV, session_id="gops_000")
        # Snapshot HERE, before ``close()`` — the close is teardown, not
        # capture, so it must not enter the oracle's denominator.
        #
        # The residual gap this oracle catches lives in the RETRIEVAL LEGS:
        # ``degradation_chain`` runs them in a ThreadPoolExecutor, and a fresh
        # context leaves ``_ACTIVE`` unset in the worker, so their reads are
        # issued, counted by this oracle, and never metered — unless
        # ``graph_ops.bind_metering_context`` binds the worker to the caller's
        # metering context. The shortfall was 4 ops here and 12 in CI, i.e. it
        # moved with the environment, so it read as "an accident of the embedded
        # lane" if you only ever ran this file on this machine.
        measured = issued["n"]
        unmetered = issued["unmetered"]
        foreign = issued["foreign"]
    finally:
        sdk.close()

    if stats is not None:
        stats.update(measured=measured, foreign=foreign, unmetered=unmetered)

    ops = res["graph_ops"]
    assert ops["total"] > 0, "capture issued no counted graph ops"
    assert ops["read"] + ops["write"] == ops["total"]
    # every phase is present (the stored shape is stable for readers)
    assert set(ops["by_phase"]) == set(PHASES)
    # phase attribution is real: the turn-store loop always writes, the
    # extraction call is entered (its reads → extraction, writes → commit),
    # and the ingest belief pass always reads the graph. Asserting ONLY
    # session_store/belief would let a lost `@phased("extract")` decorator
    # silently migrate every extraction op into session_store and still pass.
    assert ops["by_phase"]["session_store"]["total"] > 0
    assert ops["by_phase"]["session_store"]["write"] >= 1
    assert ops["by_phase"]["extraction"]["total"] > 0, (
        "extraction phase unattributed — the @phased('extract') decorator is "
        "not wired to the extract call")
    assert ops["by_phase"]["commit"]["total"] > 0, (
        "commit phase unattributed — extraction writes are not reaching the "
        "commit bucket")
    assert ops["by_phase"]["belief"]["total"] > 0
    # No op is double-counted — checked against the guarded queries ACTUALLY
    # ISSUED **on this capture's graph**, not against a restatement of the
    # counter's own definition (``total`` is BY CONSTRUCTION
    # ``sum(by_phase)``, so that comparison moves both sides together and
    # cannot fail).
    #
    # Equality is the right assertion *for this capture*, but not because every
    # guarded query in the process belongs to it — two populations are
    # deliberately outside it, and each is now counted apart rather than
    # conflated into the total (which is what made cf15bded5 red):
    #   * a query on ANOTHER graph (another tenant's handle, a concurrent
    #     sweep) is someone else's work and no capture meters it — `foreign`;
    #   * a query on THIS graph from a context with no counter in it is the
    #     real "silently unmetered" failure — `unmetered`, which must be 0.
    # The honest form of the claim is therefore: every guarded query this
    # capture issued on its own graph is recorded, and it neither drops nor
    # doubles. If a future capture issues a refused bulk wipe (checked BEFORE
    # the choke point, in ``projection._assert_test_graph``), this REDs with an
    # under-count on a correct meter — so read the failure before assuming the
    # meter is wrong.
    #
    # ⛔ This is ALSO the guard that makes an UNSCOPED oracle fail loud, so the
    # pin below depends on it staying: a neighbour's op arrives with ``_ACTIVE``
    # unset, lands in ``unmetered``, and trips here BEFORE ``total`` is ever
    # compared to its denominator. Remove it and the unscoped oracle is still
    # RED, but through the less direct total comparison.
    assert unmetered == 0, (
        f"{unmetered} guarded queries on this capture's own graph were issued "
        "with no capture counter in context — they are silently unmetered "
        "(an unbound thread; see graph_ops.bind_metering_context)")
    assert ops["total"] == measured, (
        f"{ops['total']} ops recorded for {measured} guarded queries issued on "
        f"this capture's own graph ({foreign} more were issued on OTHER "
        "(store, graph) pairs and belong to no capture) — a double count at the "
        "choke point shows exactly here (2x), and a dropped record shows as an "
        "under-count")


def test_the_capture_report_survives_a_foreign_population_in_the_window(
        tmp_path, monkeypatch):
    """The oracle must be scoped to the capture's OWN graph — cf15bded5 was red.

    This is the cf15bded5 red, made deterministic. ``test (c)`` reported ``98
    ops recorded for 614 guarded queries issued ... a double count``; the
    capture's own traffic was the 98. ``monkeypatch.setattr`` on
    ``_GuardedGraph.query`` patches a CLASS, so an unscoped oracle bills every
    tenant's traffic to the capture — and the more work the process is doing,
    the redder a CORRECT meter looks.

    So: a second tenant's handle hammers its own graph for the whole measured
    window, and this test runs the integration test's own body through it.

    * with an unscoped (process-wide) oracle this REDs — ``total`` is exact and
      the oracle also counted the neighbour, which is what cf15bded5 did;
    * with the graph-scoped oracle it passes, and the exactness it asserts is
      untouched (the foreign ops are counted separately, never compared to
      ``total``).

    ⛔ THE POPULATION IS ASSERTED, NOT ASSUMED. Everything this pin
    discriminates comes from the neighbour: with no foreign traffic it is a
    second copy of the integration test and proves nothing about scoping. So
    the nested run reports through the ``stats`` sink, and the pin demands the
    count be non-zero — plus the neighbour's thread must still be alive and
    must not have raised, because a thread that dies takes its population with
    it and the exception is only a ``PytestUnhandledThreadExceptionWarning``
    (this repo's pytest config sets no ``filterwarnings``, so that is not an
    error).

    Falsified by reverting the oracle to a bare ``issued["n"] += 1`` (measured):
    the neighbour's ops re-enter the denominator, and because the neighbour
    carries no capture counter they all land in ``unmetered`` — so the run
    fails FIRST at ``unmetered == 0`` (``N guarded queries on this capture's
    own graph were issued with no capture counter in context``), before the
    ``total`` comparison is ever reached. With that diagnostic removed the
    ``total == measured`` comparison catches it instead. Both are RED on a
    meter that recorded every one of its own ops once; ``unmetered`` is simply
    the assertion that fires first.
    """
    import threading

    foreign = TortoiseSDK(db_path=str(tmp_path / "foreign.db"))
    stop = threading.Event()
    worker = None
    foreign_errors: list[Exception] = []

    try:
        foreign_graph = foreign._get_proj().g   # open it HERE, not on the worker

        def _foreign_work():
            try:
                while not stop.is_set():
                    for _ in range(5):
                        foreign_graph.query("MATCH (n:Point) RETURN count(n)")
            except Exception as exc:  # recorded, then re-surfaced by the pin
                # A dying neighbour is SILENT here (pytest only WARNS), and an
                # absent population is the one failure that turns this pin into
                # a duplicate of the integration test. Recorded, asserted below.
                foreign_errors.append(exc)

        worker = threading.Thread(
            target=_foreign_work, name="foreign-tenant", daemon=True)
        worker.start()
        scoped = tmp_path / "scoped"   # a fresh store for the nested capture
        scoped.mkdir()
        # The integration test's OWN body, under a foreign population.
        stats: dict = {}
        test_capture_reports_nonzero_phase_attributed_ops(
            scoped, monkeypatch, stats=stats)
        # The population must have ACTUALLY been there, and its thread must
        # still be running — otherwise the nested run proved nothing about
        # scoping (see the docstring).
        assert not foreign_errors, (
            "the foreign tenant raised, so this pin ran without the population "
            f"it exists to survive: {foreign_errors!r}")
        assert worker.is_alive(), (
            "the foreign tenant's thread is not running — the population this "
            "pin depends on was absent for part of the measured window")
        assert stats["foreign"] > 0, (
            "the foreign tenant issued no guarded query in the measured window "
            f"(the oracle saw {stats['measured']} own-graph ops and 0 foreign) "
            "— with no foreign traffic this pin is a duplicate of the "
            "integration test and proves nothing about scoping")
    finally:
        stop.set()
        if worker is not None:
            worker.join(timeout=10)
        foreign.close()


def test_metering_context_reaches_a_worker_thread():
    """ContextVars do NOT propagate to a new thread (#3359).

    A capture issues graph ops off-thread — the retrieval legs run in
    ``degradation_chain``'s ThreadPoolExecutor — so without
    ``bind_metering_context`` the worker sees no active capture, issues its
    read, and records nothing: the ``extraction`` reads this module promises to
    count are then silently missing from every capture (4 ops here, 12 in CI).
    The first submit below is that bug, kept as the control: it must NOT count.
    """
    import concurrent.futures

    from tortoise.graph_ops import bind_metering_context

    counter = GraphOpsCounter()
    with count_graph_ops(counter), capture_phase("extract"), \
            concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        pool.submit(record_graph_op, "MATCH (n) RETURN n").result()
        assert counter.total == 0, "an unbound worker must not be metered"
        pool.submit(bind_metering_context(record_graph_op),
                    "MATCH (n) RETURN n").result()
    # the worker's increment landed in THIS counter, under THIS phase
    assert counter.by_phase["extraction"]["read"] == 1
    assert counter.total == 1


def test_bind_metering_context_is_a_passthrough_without_a_capture():
    """The non-capture path (every search that is not a capture) must stay
    unchanged: no wrapper is installed when no counter is active."""
    from tortoise.graph_ops import bind_metering_context

    def fn():
        return "ok"

    assert bind_metering_context(fn) is fn


def test_record_graph_op_is_fail_soft_on_an_unknown_phase():
    """The choke point must not turn a metering bug into a FAILED GRAPH WRITE.

    ``GraphOpsCounter.record`` deliberately RAISES on an unknown phase (it must
    not mint a bucket ``as_dict`` omits), and ``record_graph_op`` runs BEFORE
    the caller's query executes — so an uncaught raise would abort a valid
    write. ``capture_phase`` validates, but ``_PHASE`` is a ContextVar any
    caller could set directly, so the hazard is one typo away.

    Falsified by removing the guard in ``record_graph_op``: this call raises
    ValueError and the test fails.
    """
    import tortoise.graph_ops as graph_ops

    counter = GraphOpsCounter()
    with count_graph_ops(counter):
        token = graph_ops._PHASE.set("typo_phase")
        try:
            # must NOT raise, and must NOT count anything
            record_graph_op("MATCH (n) RETURN count(n)")
        finally:
            graph_ops._PHASE.reset(token)
    assert counter.total == 0


# ── hosted: the analytics row is allowlisted and readable ──────────────
def test_capture_graph_ops_props_are_allowlisted_and_emitted(
        tmp_path, monkeypatch):
    """The hosted lane builds a PII-filtered ``capture_graph_ops`` row and
    the real writer emits it; the reader returns the distribution. If the
    allowlist strips a measured field the measurement is silently lost."""
    import json

    from tortoise import hosted_api as ha
    from tortoise.graph_ops import (
        capture_graph_ops_distribution,
        read_capture_graph_ops,
    )

    counter = GraphOpsCounter()
    with count_graph_ops(counter):
        record_graph_op("MERGE (s:Session {id:$sid})")           # write
        record_graph_op("MATCH (n) RETURN n")                     # read
        with capture_phase("extract"):
            record_graph_op("MATCH (n:Point) RETURN n")           # extraction
            record_graph_op("MERGE (n:Point {id:$id})")           # commit
        with capture_phase("belief"):
            record_graph_op("MATCH (n) RETURN n")                 # belief read

    props = ha._capture_graph_ops_props("sess-1", 3, counter)
    assert props["session_id"] == "sess-1"
    assert props["graph_ops_turns"] == 3
    assert props["graph_ops_total"] == 5
    assert props["graph_ops_read"] == 3 and props["graph_ops_write"] == 2
    assert props["graph_ops_by_phase"]["belief"]["total"] == 1
    # the allowlist must not strip a single measured field
    assert set(props) <= ha._ALLOWED_ANALYTICS_PROPS

    # emit through the REAL writer (Supabase unset → JSONL fallback)
    monkeypatch.delenv("SUPABASE_URL", raising=False)
    monkeypatch.delenv("SUPABASE_SERVICE_KEY", raising=False)
    fallback = str(tmp_path / "analytics.jsonl")
    monkeypatch.setattr(ha, "_ANALYTICS_FALLBACK_PATH", fallback)
    ha._track_analytics_event("team-1", "capture_graph_ops", props)
    rec = json.loads((tmp_path / "analytics.jsonl").read_text()
                     .strip().splitlines()[-1])
    assert rec["event_name"] == "capture_graph_ops"
    assert rec["properties"]["graph_ops_total"] == 5
    assert rec["properties"]["graph_ops_by_phase"]["belief"]["read"] == 1

    # the readable hook returns the distribution from the same store
    rows = read_capture_graph_ops(fallback)
    assert len(rows) == 1
    dist = capture_graph_ops_distribution(fallback)
    assert dist["sessions"] == 1
    assert dist["median"] == 5.0
