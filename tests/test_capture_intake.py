"""#14342 — the capture intake queue: accept, never refuse, never lose.

The rules under test are the four invariants in `tortoise/capture_intake.py`'s
module docstring. They are tested HERE, without a server, because each one is a
property of the queue rather than of the route:

1. assume-accepted means recorded (a body or a row that did not land RAISES, so
   the door cannot answer 2xx on it);
2. no depth ceiling ever drops work;
3. a claimed item is never lost by the claim (a dead worker's lease is reclaimed);
4. exhaustion and parking are not deletion — and, since #14707's review, not
   TERMINAL either (a parked row is re-armed after a backoff).

⛔ AND ONE MORE, which is placement rather than queueing: **no turn's text is
ever written to a graph** (`STORAGE-ARCHITECTURE.md` §2.0/§9.1). That is asserted
on the REAL engine, over the row's actual properties — not over a fake.

⛔ ONE test here is NOT graph-free: `test_the_graph_store_round_trips_put_claim_
defer_reclaim_park_complete` drives the PRODUCTION substrate
(`GraphIntakeStore` over a real projection, through `hosted_api._graph_query_seam`)
against a live engine (#14707 review P3). It exists because every other test in
this file drives `MemoryIntakeStore`, so a defect in the Cypher itself — the
atomic claim, the `CASE WHEN $refund` arm, the `next_attempt_at` predicate, the
column RETURN order — was ungraded. It found one on its first run: the store read
engine rows with `list(result)` while the engine returns a non-iterable
`QueryResult`, so EVERY statement raised `TypeError` on the only substrate
production wires.
"""

from __future__ import annotations

import json

import pytest

from tortoise.capture_intake import (
    CAPTURE_INTAKE_LABEL,
    CAPTURE_INTAKE_MAX_ATTEMPTS,
    CAPTURE_INTAKE_REARM_AFTER_S,
    CAPTURE_INTAKE_REARM_FAST_TIERS,
    CAPTURE_INTAKE_REARM_SLOW_AFTER_S,
    CaptureIntake,
    CaptureIntakeItem,
    GraphIntakeStore,
    IntakeState,
    IntakeStoreUnavailable,
    MemoryIntakeStore,
    StagedBodyUnavailable,
    enrol_staged_bodies,
    item_id_for,
    read_staged_body,
    stage_body,
)


class _Clock:
    def __init__(self, t: float = 1_800_000_000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t

    def advance(self, dt: float) -> None:
        self.t += dt


def _queue(stage_root, **kw) -> tuple[CaptureIntake, MemoryIntakeStore, _Clock]:
    clock = _Clock()
    store = MemoryIntakeStore()
    q = CaptureIntake(store=store, now=clock,
                      stage_root=(lambda: str(stage_root)), **kw)
    return q, store, clock


@pytest.fixture()
def stage_root(tmp_path):
    return tmp_path / "staging"


# ── 1. assume-accepted means recorded ──────────────────────────────────────

def test_accept_returns_after_the_row_exists_and_never_swallows_a_write_failure(
        stage_root):
    """A store that cannot write must RAISE, so the door answers 503 rather
    than acknowledging a turn it did not keep.

    This is the #10479 direction: the client prunes its spool entry on any 2xx,
    so an accepted-but-unwritten row is a destroyed conversation.
    """
    class _BrokenStore(MemoryIntakeStore):
        def put(self, item: CaptureIntakeItem) -> None:
            raise IntakeStoreUnavailable("disk full")

    q = CaptureIntake(store=_BrokenStore(), now=_Clock(),
                      stage_root=(lambda: str(stage_root)))
    with pytest.raises(IntakeStoreUnavailable):
        q.accept(org_id="o1", graph="g1", session_id="s1",
                 payload={"conversation": [{"role": "user", "content": "hi"}]})
    assert q.counters.accepted == 0, "a failed write must not be counted as accepted"


def test_accept_refuses_when_nothing_can_stage_the_body(stage_root):
    """⛔ THE PLACEMENT'S FAIL-CLOSED EDGE (#14707 review P1-a).

    With no staging volume configured there is nowhere to put the turn except a
    graph — so the queue REFUSES, and the door answers a retryable 503 that keeps
    the turn on the client. A silent fallback into the graph would reinstate the
    exact placement §9.1 forbids, on exactly the deployment that configured
    nothing and would never notice.
    """
    q = CaptureIntake(store=MemoryIntakeStore(), now=_Clock(),
                      stage_root=(lambda: None))
    with pytest.raises(IntakeStoreUnavailable) as excinfo:
        q.accept(org_id="o1", graph="g1", session_id="s1", payload={"a": 1})
    assert "cannot be stored outside the graph" in str(excinfo.value)


def test_a_failed_row_write_leaves_no_orphan_body(stage_root):
    """The body is staged BEFORE the row; a row that did not land must not leave
    bytes behind that the recovery pass would enrol as though accepted."""
    class _BrokenStore(MemoryIntakeStore):
        def put(self, item: CaptureIntakeItem) -> None:
            raise IntakeStoreUnavailable("disk full")

    q = CaptureIntake(store=_BrokenStore(), now=_Clock(),
                      stage_root=(lambda: str(stage_root)))
    with pytest.raises(IntakeStoreUnavailable):
        q.accept(org_id="o1", graph="g1", session_id="s1", payload={"a": 1})
    assert list(stage_root.rglob("*.body")) == [], (
        "an unwritten row left its staged body behind — the recovery pass would "
        "accept a turn the door refused")


def test_the_row_carries_a_pointer_and_a_fingerprint_and_never_the_text(
        stage_root):
    """⛔ THE PLACEMENT, ASSERTED ON THE ROW ITSELF (#14707 review P1-a).

    The row holds where the body is and what it should hash to. It holds no turn
    text — not under any property, because the store's whole statement set is
    built from `_ROW_COLUMNS` and none of them is a payload.
    """
    q, store, _ = _queue(stage_root)
    body = {
        "session_id": "s1",
        "harness": "pi",
        "conversation": [{"role": "user", "content": "ATTACKER-AT-ALL-COSTS"}],
    }
    acc = q.accept(org_id="o1", graph="g1", session_id="s1", payload=body)
    row = store.rows()[0]
    assert row.content_sha256 and len(row.content_sha256) == 64
    assert row.staged_path.endswith(f"{acc.item_id}.body")
    assert "ATTACKER-AT-ALL-COSTS" not in repr(row.as_row()), (
        "the turn's text is in the ROW — that is the defect the staging "
        "placement exists to remove")
    # …and the body IS the request, byte-for-byte, read back through the pointer.
    assert row.body() == body
    # No credential ever rides along (the drain re-resolves the tenant).
    flat = repr(row.as_row()).lower()
    for forbidden in ("api_key", "apikey", "bearer", "password", "token"):
        assert forbidden not in flat, (
            f"the intake row must not carry {forbidden!r} — the drain "
            "re-resolves the tenant instead of copying a credential")


def test_a_tampered_staged_body_is_refused_not_captured(stage_root):
    """`content_sha256` is the point of the pointer. Without the check, a
    half-written or replaced file would be captured as the turn."""
    q, store, _ = _queue(stage_root)
    q.accept(org_id="o1", graph="g1", session_id="s1",
             payload={"conversation": [{"role": "user", "content": "real"}]})
    row = store.rows()[0]
    with open(row.staged_path, "a", encoding="utf-8") as fh:
        fh.write("XY")
    with pytest.raises(StagedBodyUnavailable) as excinfo:
        row.body()
    assert "does not match its fingerprint" in str(excinfo.value)


def test_a_missing_staged_body_is_a_reported_fault_not_an_empty_capture(stage_root):
    q, store, _ = _queue(stage_root)
    q.accept(org_id="o1", graph="g1", session_id="s1", payload={"a": 1})
    row = store.rows()[0]
    import os
    os.unlink(row.staged_path)
    with pytest.raises(StagedBodyUnavailable):
        q.body(row)


def test_a_body_with_no_recorded_fingerprint_is_refused_not_captured(stage_root):
    """⛔ AN EMPTY `content_sha256` IS NOT "VERIFIED" (#14707 review P3).

    The module's invariant is that `content_sha256` covers the whole file, so a
    half-written or replaced body is REFUSED at read time. The check was
    `if expected_sha256 and actual != expected_sha256`, so a falsy fingerprint
    skipped verification SILENTLY and any bytes on disk were captured as the
    turn (`CaptureIntakeItem.content_sha256` defaults to `""`, and a row from
    another writer maps a missing property to `""`). The fail-closed direction
    is to refuse: a body nobody fingerprinted is not the body the client sent.
    """
    q, store, _ = _queue(stage_root)
    q.accept(org_id="o1", graph="g1", session_id="s1",
             payload={"conversation": [{"role": "user", "content": "real"}]})
    row = store.rows()[0]
    with pytest.raises(StagedBodyUnavailable) as excinfo:
        read_staged_body(row.staged_path, "")
    assert "content_sha256" in str(excinfo.value), (
        "a row with no recorded fingerprint must be refused by name, not "
        "captured — the missing fingerprint was silently passing verification")


# ── 2. depth is pacing, never refusal ──────────────────────────────────────

def test_acceptance_continues_past_the_depth_ceiling_and_says_so(stage_root):
    """⛔ A depth ceiling that refuses is the defect this epic exists to remove.

    At and past the ceiling the queue must keep accepting, mark `over_depth`
    (so an operator sees a stuck drain), and keep every item.
    """
    q, store, _ = _queue(stage_root, depth_ceiling=3)
    acceptances = [
        q.accept(org_id="o1", graph=None, session_id=f"s{i}",
                 payload={"conversation": []})
        for i in range(10)
    ]
    assert len(store.rows(state=IntakeState.QUEUED.value)) == 10
    assert acceptances[1].over_depth is False, "below the ceiling is not over"
    assert acceptances[2].over_depth is True, (
        "AT the ceiling (depth == 3) it must be published — `stats()` uses the "
        "same `>=` so the two surfaces cannot disagree")
    assert all(a.depth is not None for a in acceptances)
    assert q.stats()["over_depth"] is True


def test_accept_still_returns_when_the_depth_read_fails(stage_root):
    """The count is observability; the ROW is the acceptance. A store whose
    count failed must not fail an accept — that would refuse work for a metric."""
    class _BadCountStore(MemoryIntakeStore):
        def depth(self):
            raise IntakeStoreUnavailable("count timeout")

    q = CaptureIntake(store=_BadCountStore(), now=_Clock(),
                      stage_root=(lambda: str(stage_root)))
    acc = q.accept(org_id="o1", graph=None, session_id="s1",
                   payload={"conversation": []})
    assert acc.item_id
    assert acc.depth is None and acc.position is None
    assert acc.over_depth is False


# ── 3. FIFO, and a claim is a lease ────────────────────────────────────────

def test_claim_is_fifo_so_the_head_falls_monotonically(stage_root):
    """D1's capstone is a head that reaches zero. A LIFO intake would starve the
    oldest turn forever, so ordering is part of the contract, not a detail."""
    q, _, clock = _queue(stage_root)
    ids = []
    for i in range(5):
        ids.append(q.accept(org_id="o1", graph=None, session_id=f"s{i}",
                            payload={"n": i}).item_id)
        clock.advance(0.01)
    claimed = [q.next_item().item_id for _ in range(5)]
    assert claimed == ids


def test_item_ids_sort_by_arrival():
    first = item_id_for(1_800_000_000.0)
    second = item_id_for(1_800_000_000.5)
    assert first < second


def test_a_claimed_item_is_not_handed_to_a_second_drain(stage_root):
    q, _, _ = _queue(stage_root)
    q.accept(org_id="o1", graph=None, session_id="s1", payload={})
    assert q.next_item() is not None
    assert q.next_item() is None, "a second claim of the same item is lost work ×2"


def test_release_requeues_with_backoff_and_the_item_is_not_reclaimable_early(
        stage_root):
    """A failed pass must not spin the drain: the retry is spaced out."""
    q, _store, clock = _queue(stage_root)
    q.accept(org_id="o1", graph=None, session_id="s1", payload={})
    item = q.next_item()
    state = q.fail(item, "graph hiccup")
    assert state == IntakeState.QUEUED.value
    assert q.next_item() is None, "released item must respect its backoff"
    clock.advance(60)
    again = q.next_item()
    assert again is not None and again.attempts == 2


def test_reclaim_stale_returns_a_dead_workers_item_to_the_queue(stage_root):
    """⛔ The mid-flight-kill rule. A worker that dies between claim and complete
    leaves the row `extracting`; nothing that queries `queued` would ever see it
    again — an accepted turn silently lost. The lease reclaim is what makes the
    kill survivable.

    Driven through the graph store with a fake interpreter, so the STATEMENT's
    own predicates are what is exercised (the real-engine round trip below
    executes the same statements for real).
    """
    clock = _Clock()
    rows: list = []

    def query(cypher: str, params: dict | None = None) -> list:
        if "DETACH DELETE" in cypher:
            rows[:] = [r for r in rows if r[0] != params["item_id"]]
            return []
        if "count(i)" in cypher and "claimed_at" in cypher:
            n = sum(1 for r in rows
                    if r[8] == params["extracting"]
                    and r[10] is not None and r[10] <= params["cutoff"])
            for r in rows:
                if (r[8] == params["extracting"] and r[10] is not None
                        and r[10] <= params["cutoff"]):
                    r[8] = params["queued"]
                    r[10] = None
                    r[11] = None
            return [[n]]
        if "ORDER BY i.item_id ASC LIMIT 1" in cypher:
            for r in rows:
                if r[8] == params["queued"]:
                    r[8] = params["extracting"]
                    r[10] = params["now"]
                    r[7] = int(r[7] or 0) + 1
                    return [list(r)]
            return []
        return []

    store = GraphIntakeStore(query)
    item = CaptureIntakeItem(item_id=item_id_for(clock()), org_id="o1",
                             graph=None, session_id="s1",
                             staged_path="/tmp/x.body", content_sha256="abc",
                             enqueued_at=clock(), attempts=0, state="queued")
    rows.append([item.item_id, item.org_id, item.graph, item.session_id,
                 item.staged_path, item.content_sha256, item.enqueued_at,
                 0, "queued", None, None, 0])

    store.put(item)
    claimed = store.claim_next(clock())
    assert claimed is not None
    # The worker dies here: no complete(), no release().
    assert store.claim_next(clock()) is None, "still claimed — nothing to hand out"
    clock.advance(901)
    assert store.reclaim_stale(clock()) == 1
    again = store.claim_next(clock())
    assert again is not None and again.item_id == item.item_id, (
        "a reclaimed item must be handed out again — otherwise the accepted "
        "turn is gone")
    assert again.attempts == 2, "the second claim counts as a second attempt"


# ── 4. exhaustion is not deletion, and parking is not terminal ─────────────

def test_exhausted_item_is_parked_failed_and_stays_listable(stage_root):
    q, store, clock = _queue(stage_root)
    q.accept(org_id="o1", graph=None, session_id="s1", payload={})
    for _ in range(CAPTURE_INTAKE_MAX_ATTEMPTS):
        item = q.next_item()
        assert item is not None
        state = q.fail(item, "still broken")
        clock.advance(3600)  # past any backoff the requeue armed
    assert state == IntakeState.FAILED.value
    parked = store.rows(state=IntakeState.FAILED.value)
    assert len(parked) == 1 and parked[0].last_error == "still broken"
    assert store.depth() == 0, "a failed item is not queued work any more"
    assert q.next_item() is None, "nor may it be parked-and-claimable at once"
    assert q.stats()["failed"] == 1
    # The reader the review asked for: WHY the last one failed — a CLASS, not
    # the raw error message (#14707 review F1: `/health` is public).
    assert q.counters.last_failure_code == "attempts_exhausted"
    assert q.counters.last_failure_status is None


def test_a_parked_item_is_RE_ARMED_after_its_backoff(stage_root):
    """⛔ #14707 review P1-b — the loss this closes, stated as a property.

    `park()` used to write `failed` and nothing ever picked the row up:
    `claim_next` matches `queued`, `reclaim_stale` matches `extracting`, and the
    status address excluded `failed`. The parked classes are org CONDITIONS (402
    quota, 409 recording-off, 400 turn cap, 422) and the client has already
    pruned its copy on our 202 — so a terminal park is a permanently lost turn.

    MUTATION THAT REDS THIS: drop `rearm()` from the drain (or `rearm_failed`
    from the store) and the item stays `failed` forever.
    """
    q, store, clock = _queue(stage_root)
    q.accept(org_id="o1", graph=None, session_id="s1", payload={"a": 1})
    item = q.next_item()
    assert q.park(item, "402 quota") == IntakeState.FAILED.value

    # Not yet: the backoff has not elapsed, and a park that re-entered instantly
    # would hammer the model per turn.
    clock.advance(CAPTURE_INTAKE_REARM_AFTER_S - 1)
    assert q.rearm() == 0
    assert store.depth() == 0

    clock.advance(2)
    assert q.rearm() == 1, "a parked row past its backoff must be re-queued"
    requeued = store.rows()[0]
    assert requeued.state == IntakeState.QUEUED.value
    assert requeued.attempts == 0, (
        "re-arming must reset the attempt count — the bound exists to stop a "
        "spin, not to end a conversation")
    assert requeued.rearms == 1
    assert requeued.last_error == "402 quota", (
        "the reason is KEPT — it is the only record of why the turn waited")
    assert q.stats()["rearmed"] == 1
    assert q.next_item() is not None, "the re-armed row is drainable again"


def test_a_re_armed_item_drops_to_the_slow_tier_after_the_fast_ones(
        stage_root):
    """A condition that survives several re-arms is retried less often, not
    abandoned: the row stays `failed` and visible between re-arms."""
    q, store, clock = _queue(stage_root)
    q.accept(org_id="o1", graph=None, session_id="s1", payload={})
    item = q.next_item()
    q.park(item, "quota")
    # Walk the fast tier out.
    for _ in range(CAPTURE_INTAKE_REARM_FAST_TIERS):
        clock.advance(CAPTURE_INTAKE_REARM_AFTER_S + 1)
        assert q.rearm() == 1
        again = q.next_item()
        assert again is not None
        q.park(again, "quota")
    assert store.rows()[0].rearms == CAPTURE_INTAKE_REARM_FAST_TIERS
    # …and now the FAST backoff is not enough.
    clock.advance(CAPTURE_INTAKE_REARM_AFTER_S + 1)
    assert q.rearm() == 0, "past the fast tiers, the slow tier governs"
    clock.advance(CAPTURE_INTAKE_REARM_SLOW_AFTER_S)
    assert q.rearm() == 1
    assert store.rows()[0].rearms == CAPTURE_INTAKE_REARM_FAST_TIERS + 1


def test_finish_deletes_the_row_and_releases_the_staged_body(stage_root):
    q, store, _ = _queue(stage_root)
    q.accept(org_id="o1", graph=None, session_id="s1", payload={})
    item = q.next_item()
    staged = item.staged_path
    q.finish(item)
    assert store.rows() == []
    assert q.stats()["completed"] == 1
    import os
    assert not os.path.exists(staged), (
        "the body must be released on terminal success, or the volume grows "
        "with every capture ever taken")


# ── the recovery pass: the INDEX is rebuildable from the bodies ────────────

def test_enrolment_rebuilds_the_index_from_staged_bodies(stage_root):
    """⛔ THIS IS WHAT CLOSES `#14712`, ASSERTED AS A PROPERTY.

    A graph rebuild replays the journal, lands no `:CaptureIntake` node, and
    drops every queued row — while the client has already pruned its spool copy.
    Nothing under the stage root is touched by a rebuild, so the index can be
    REBUILT from the bodies: that is what makes an accepted turn survive a
    recovery operation. The enrol is insert-if-absent, so it can never reset a
    live row's state, attempts or backoff.
    """
    root = str(stage_root)
    path, sha = stage_body(
        root, item_id="ci_0000000000001_aaaaaaaaaaaa", org_id="o1",
        graph="g1", session_id="s1", enqueued_at=1000.0,
        payload={"conversation": [{"role": "user", "content": "the fact"}]})

    # A row that ALREADY exists — mid-flight — must not be reset by the pass.
    live = {"item_id": "ci_0000000000001_aaaaaaaaaaaa", "org_id": "o1",
            "graph": "g1", "session_id": "s1", "staged_path": path,
            "content_sha256": sha, "enqueued_at": 1000.0, "attempts": 4,
            "state": IntakeState.EXTRACTING.value, "last_error": None,
            "failed_at": None, "rearms": 0}
    store = MemoryIntakeStore()
    store.put_row(live)

    seen: list[dict] = []
    # Grace: the body is only enrolled once it is old enough that an in-flight
    # accept cannot be racing it. The mtime is the real clock, so the "fresh"
    # arm asks about NOW and the "old" arm asks about a day later.
    import time as _time
    fresh = _time.time()
    assert enrol_staged_bodies(root, seen.append, now=fresh) == []
    enrolled = enrol_staged_bodies(root, seen.append, now=fresh + 86_400)
    assert len(enrolled) == 1
    assert seen[0]["item_id"] == live["item_id"]
    assert seen[0]["content_sha256"] == sha
    assert seen[0]["staged_path"] == path
    assert seen[0]["state"] == IntakeState.QUEUED.value

    # …and the real store's insert-if-absent leaves the live row alone.
    store.put_row(seen[0])
    assert store.rows()[0].attempts == 4
    assert store.rows()[0].state == IntakeState.EXTRACTING.value


def test_enrolment_skips_indexed_bodies_and_reaches_an_orphan_past_the_limit(
        stage_root, monkeypatch):
    """⛔ A BODY THAT ALREADY HAS A ROW IS NOT A RECOVERY (#14707 review P2).

    The sweep re-ran every 60 s over every staged body older than the grace
    window, and `enrol_staged_bodies` counted a body against `limit` BEFORE
    checking whether its row already existed. So (a) `put` is a MERGE no-op for
    an indexed row yet it was SHA-256'd whole and counted in
    `/health.intake.enrolled` on EVERY pass, and (b) with the walk oldest-first
    and `limit` a cap, 256 parked bodies consumed the whole budget and an
    ORPHAN whose mtime ranked past them was never enrolled — the client had
    already pruned its copy on our 2xx, so that turn was lost.

    Here: two older bodies whose rows EXIST, one newer body with NO row (the
    orphan), `limit=1`. The pass must enrol the orphan, never re-hash an indexed
    body, and count only what it created.
    """
    import os
    import time as _time

    import tortoise.capture_intake as ci_mod

    root = str(stage_root)
    store = MemoryIntakeStore()
    indexed = {}
    for i in range(2):
        item_id = f"ci_00000000000{i}1_aaaaaaaaaaaa"
        path, sha = stage_body(
            root, item_id=item_id, org_id="o1", graph="g1",
            session_id=f"s{i}", enqueued_at=1000.0 + i,
            payload={"conversation": [{"role": "user", "content": f"old {i}"}]})
        os.utime(path, (1000.0 + i, 1000.0 + i))
        indexed[item_id] = path
        store.put_row({
            "item_id": item_id, "org_id": "o1", "graph": "g1",
            "session_id": f"s{i}", "staged_path": path,
            "content_sha256": sha, "enqueued_at": 1000.0 + i,
            "attempts": 2, "state": IntakeState.QUEUED.value,
            "last_error": None, "failed_at": None, "rearms": 0,
        })
    orphan_id = "ci_0000000000991_bbbbbbbbbbbb"
    orphan_path, _orphan_sha = stage_body(
        root, item_id=orphan_id, org_id="o1", graph="g1", session_id="s9",
        enqueued_at=2000.0,
        payload={"conversation": [{"role": "user", "content": "orphan"}]})
    os.utime(orphan_path, (2000.0, 2000.0))

    hashed: list[str] = []
    real_sha = ci_mod._sha256_of_file

    def _counting_sha(path: str) -> str:
        hashed.append(path)
        return real_sha(path)

    monkeypatch.setattr(ci_mod, "_sha256_of_file", _counting_sha)

    seen: list[dict] = []
    enrolled = enrol_staged_bodies(
        root, seen.append, now=_time.time() + 86_400, limit=1,
        existing_ids=lambda _org, _graph: store.item_ids())
    assert [m["item_id"] for m in enrolled] == [orphan_id], (
        "the pass did not enrol the orphan: an already-indexed body consumed "
        "the budget before the existence check")
    assert hashed == [orphan_path], (
        "an already-indexed body was re-read and re-hashed — the 60 s sweep "
        "burned a full-file SHA-256 on every parked body every minute")
    assert [row["item_id"] for row in seen] == [orphan_id], (
        "an indexed row was re-PUT and counted as a recovery")

    # The store knows the indexed ids (the skip set's source).
    assert store.item_ids() >= set(indexed)


def test_enrolment_enrols_nothing_when_the_index_cannot_be_read(stage_root):
    """⛔ `existing_ids` returning None is an UNREADABLE index, not "no rows".

    A pass that treated an unreadable index as empty would re-hash and re-MERGE
    every body it could not see and count them all as recoveries. Fail closed:
    enrol nothing this pass, retry on the next one.
    """
    root = str(stage_root)
    path, _sha = stage_body(
        root, item_id="ci_0000000000001_aaaaaaaaaaaa", org_id="o1",
        graph="g1", session_id="s1", enqueued_at=1000.0,
        payload={"conversation": [{"role": "user", "content": "hi"}]})
    import os
    os.utime(path, (1000.0, 1000.0))
    seen: list[dict] = []
    import time as _time
    enrolled = enrol_staged_bodies(
        root, seen.append, now=_time.time() + 86_400,
        existing_ids=lambda _org, _graph: None)
    assert enrolled == [] and seen == [], (
        "a pass over an unreadable index enrolled the body anyway")


def test_the_envelope_carries_the_resolved_tenancy_ids_never_a_credential(
        stage_root):
    """⛔ #14707 review P1 — a background drain has no credential to re-resolve
    against, so the ACCEPTING request's resolved graph ids travel in the header.

    They are `public.graphs` ids (the D5 whitelist), never a key/token/hash.
    """
    q, store, _ = _queue(stage_root)
    q.accept(org_id="org_1",
             graph="org_1_g_0123456789abcdef", session_id="s1",
             payload={"conversation": [{"role": "user", "content": "hi"}]},
             graph_id="g_0123456789abcdef", default_graph_id=None)
    row = store.rows()[0]
    with open(row.staged_path, encoding="utf-8") as fh:
        header = json.loads(fh.readline())
    assert header["graph_id"] == "g_0123456789abcdef"
    assert "default_graph_id" not in header
    flat = json.dumps(header).lower()
    for forbidden in ("api_key", "apikey", "bearer", "password", "token", "secret"):
        assert forbidden not in flat, (
            f"the envelope must not carry {forbidden!r} — only graph ids")


# ── the label is what makes the queue findable ─────────────────────────────

def test_the_queue_label_is_a_single_constant_used_by_every_statement():
    """A second spelling of the label is how a row becomes invisible to the
    query that was supposed to drain it."""
    assert CAPTURE_INTAKE_LABEL == "CaptureIntake"
    from tortoise import capture_intake as mod

    cyphers = [
        mod._CLAIM_CYPHER, mod._PUT_CYPHER, mod._COMPLETE_CYPHER,
        mod._RELEASE_CYPHER, mod._DEPTH_CYPHER, mod._OLDEST_CYPHER,
        mod._ROWS_CYPHER, mod._RECLAIM_STALE_CYPHER, mod._SESSION_CYPHER,
        mod._PARKED_SESSION_CYPHER, mod._REARM_CYPHER, mod._ITEM_IDS_CYPHER,
    ]
    for cypher in cyphers:
        assert f":{CAPTURE_INTAKE_LABEL}" in cypher


def test_no_intake_statement_carries_a_payload_property():
    """⛔ THE PLACEMENT AS A STATIC PROPERTY (#14707 review P1-a).

    Every property the store writes is named in `_ROW_COLUMNS`. A `payload` (or
    any property holding a turn's text) reappearing in a statement is the defect
    this module was reworked to remove, and it must fail HERE rather than be
    discovered as RAM growth on a customer's box.
    """
    from tortoise import capture_intake as mod

    assert "payload" not in mod._ROW_COLUMNS
    assert "content" not in mod._ROW_COLUMNS
    statements = " ".join(
        getattr(mod, name) for name in dir(mod)
        if name.endswith("_CYPHER"))
    assert "i.payload" not in statements
    # (`i.content_sha256` is the FINGERPRINT and is expected; a bare
    # `i.content` holding the text is not.)
    assert "i.content," not in statements
    assert "i.content =" not in statements
    # …and the body's home is the row's own pointer, present in every ROW return.
    for cypher in (mod._CLAIM_CYPHER, mod._ROWS_CYPHER, mod._SESSION_CYPHER):
        assert "i.staged_path" in cypher and "i.content_sha256" in cypher


# ── #14707 review P3: `position` is the depth AHEAD of the item ────────────

def test_position_is_the_depth_ahead_of_the_item_not_including_it(stage_root):
    """`position` was read AFTER `put()`, so it included the item itself.

    D2 publishes `position` as "the queue depth ahead of it" — the only honest
    ETA we have — and an empty queue's first item answered `position: 1` with
    `depth: 1`. Both numbers are now read from the same pre-put depth.
    """
    q, _store, _ = _queue(stage_root)
    positions = [
        q.accept(org_id="o1", graph=None, session_id=f"s{i}",
                 payload={}).position
        for i in range(3)
    ]
    assert positions == [0, 1, 2], (
        f"positions must be the depth AHEAD of each item (got {positions})")
    acc = q.accept(org_id="o1", graph=None, session_id="s3", payload={})
    assert acc.position == 3 and acc.depth == 4, (
        "`position` is ahead-of-it; `depth` counts it (got "
        f"position={acc.position} depth={acc.depth})")


# ── #14707 review P1/P2: a condition must not spend an attempt ─────────────

def test_defer_requeues_without_charging_an_attempt(stage_root):
    """⛔ A CONDITION is not the item's fault.

    `fail()` exists for the attempt bound; `defer()` is for capacity, a
    same-session capture in flight, our own store answering 503. Counting those
    against `CAPTURE_INTAKE_MAX_ATTEMPTS` turns a busy box into a `failed` row,
    i.e. a lost turn.
    """
    q, store, clock = _queue(stage_root)
    q.accept(org_id="o1", graph=None, session_id="s1", payload={})
    for _ in range(CAPTURE_INTAKE_MAX_ATTEMPTS + 2):
        item = q.next_item()
        assert item is not None, "a deferred item must stay claimable"
        assert item.attempts == 1, (
            "the claim's attempt must be REFUNDED by the defer — otherwise "
            f"repeated transients exhaust the item (attempts={item.attempts})")
        state = q.defer(item, "capacity")
        assert state == IntakeState.QUEUED.value
        clock.advance(3600)
    assert store.rows(state=IntakeState.FAILED.value) == []
    assert q.stats()["failed"] == 0
    assert q.stats()["deferred"] == CAPTURE_INTAKE_MAX_ATTEMPTS + 2


def test_fail_ALWAYS_charges_an_attempt_so_the_bound_is_reachable(stage_root):
    """⛔ #14707 review P2 — `MAX_ATTEMPTS` must be REACHABLE.

    An earlier revision routed 500/502/503/504 through `defer()`'s refund, so a
    persistent 5xx re-entered the whole pipeline every 15 s forever, never
    parked, stayed invisible in `failed`, and re-burned extraction tokens per
    pass. Only the closed CONDITION set is refunded; this is the other side.
    """
    q, store, clock = _queue(stage_root)
    q.accept(org_id="o1", graph=None, session_id="s1", payload={})
    attempts = []
    for _ in range(CAPTURE_INTAKE_MAX_ATTEMPTS):
        item = q.next_item()
        assert item is not None
        attempts.append(item.attempts)
        state = q.fail(item, "500 upstream")
        clock.advance(3600)
    assert attempts == [1, 2, 3, 4, 5], (
        f"each fail must CHARGES an attempt, in order (got {attempts})")
    assert state == IntakeState.FAILED.value
    assert len(store.rows(state=IntakeState.FAILED.value)) == 1


def test_park_fails_immediately_on_a_verdict_that_cannot_change_yet(stage_root):
    """A 402/409/400 verdict does not become answerable by waiting."""
    q, store, _clock = _queue(stage_root)
    q.accept(org_id="o1", graph=None, session_id="s1", payload={})
    item = q.next_item()
    assert q.park(item, "402 quota") == IntakeState.FAILED.value
    parked = store.rows(state=IntakeState.FAILED.value)
    assert len(parked) == 1
    assert parked[0].last_error == "402 quota"
    assert parked[0].attempts == 1, "parking does not refund — it was a real try"
    assert parked[0].failed_at is not None, (
        "`failed_at` is what the re-arm backoff is measured from; without it a "
        "parked row is never re-armed")
    assert q.stats()["failed"] == 1


# ── #14707 review P2/P1-b: the 202's status address ───────────────────────

def test_the_status_address_answers_the_live_row_and_reports_a_parked_one(
        stage_root):
    """⛔ A parked row must be LEGIBLE at the address we handed out (#14707
    review P1-b). It used to answer `None`, so the only surface the caller had
    said "unknown session" for a turn we had accepted — a lost conversation and
    a mistyped id were indistinguishable."""
    q, store, _clock = _queue(stage_root)
    q.accept(org_id="o1", graph=None, session_id="s1", payload={})
    q.accept(org_id="o1", graph=None, session_id="s2", payload={})
    found = store.session_item("s1")
    assert found is not None and found.session_id == "s1"
    assert store.session_item("nope") is None
    item = q.next_item()
    q.park(item, "402 quota")
    parked = store.session_item(item.session_id)
    assert parked is not None, (
        "a parked row must be reported, not withheld — otherwise the status "
        "address we advertised 404s for the whole parked period")
    assert parked.state == IntakeState.FAILED.value
    assert parked.last_error == "402 quota"


# ── the GRAPH store on a REAL engine (#14707 review P3, P1-a) ──────────────
def test_the_graph_store_round_trips_put_claim_defer_reclaim_park_complete(
        stage_root):
    """⛔ The PRODUCTION substrate, executed by an ENGINE — not a fake.

    #14707 review P3: every other test in this file drives `MemoryIntakeStore`,
    and `GraphIntakeStore` was graded only by a hand-written interpreter keyed on
    substrings of the Cypher. The statements carry the invariants — the atomic
    single-statement claim, the `CASE WHEN $refund …` arm that makes a transient
    condition cost no attempt, `SET i.next_attempt_at = null` against the
    `IS NULL OR <= $now` predicate, and the column RETURN order
    `_item_from_row` unpacks positionally — so a defect in any of them would have
    shipped silently with every unit test green.

    ⛔ AND IT GRADES THE PLACEMENT ON THE ENGINE ITSELF (#14707 review P1-a):
    after a capture is accepted, the node's own PROPERTIES are read back off a
    real graph and the turn's text must appear in none of them.

    This drives the whole lifecycle through the seam PRODUCTION wires
    (`hosted_api._graph_query_seam` over a real projection) with only the CLOCK
    injected.
    """
    ha = pytest.importorskip("tortoise.hosted_api")
    from tests.test_hosted_api import TEST_ORG_ID

    proj = ha._make_sdk(namespace=TEST_ORG_ID)._get_proj()
    # ⛔ THE PRODUCTION SEAM, not `proj.g.query`: the seam is what
    # `_capture_intake_for_proj` wires, and `tools/sdk_privatise.py`'s
    # untyped-receiver RATCHET counts a bare `proj.g.query` — a test is not a
    # reason to raise it.
    query = ha._graph_query_seam(proj)
    # ⛔ TENANT-SCOPED WIPE (#14707 review P2): `MATCH (i:CaptureIntake) DETACH
    # DELETE i` is LABEL-WIDE — on a graph holding real queued rows it would
    # destroy accepted turns. This file's rows all carry a marker org, and the
    # wipe is bounded to it.
    marker_org = "test_14342_capture_intake"
    query(f"MATCH (i:{CAPTURE_INTAKE_LABEL}) WHERE i.org_id = $org "
          "DETACH DELETE i", params={"org": marker_org})
    clock = _Clock()

    def _q() -> CaptureIntake:
        return CaptureIntake(store=GraphIntakeStore(query), now=clock,
                             stage_root=(lambda: str(stage_root)))

    q = _q()
    marker = "THE-FACT-THAT-MUST-NOT-REACH-THE-GRAPH"
    try:
        first = q.accept(
            org_id=marker_org, graph="g1", session_id="s1",
            payload={"session_id": "s1", "harness": "pi",
                     "conversation": [{"role": "user", "content": marker}]})
        clock.advance(1)
        q.accept(org_id=marker_org, graph="g1", session_id="s2",
                 payload={"session_id": "s2", "harness": "pi",
                          "conversation": [{"role": "user", "content": "b"}]})

        # ⛔ THE PLACEMENT, ON THE ENGINE: no property of the node carries the
        # turn's text. This is the assertion that fails on the pre-rework store.
        props = query(
            f"MATCH (i:{CAPTURE_INTAKE_LABEL} {{item_id: $id}}) "
            "RETURN properties(i)", params={"id": first.item_id}).result_set
        assert props, "the row is not there at all"
        dumped = json.dumps(props[0][0], default=str)
        assert marker not in dumped, (
            "THE TURN'S TEXT IS IN THE GRAPH — that is §9.1's prohibited "
            f"placement, and it costs RAM on a self-hosted box we cannot size: "
            f"{dumped[:400]}")
        assert first.item_id in dumped
        row_sha = next(i.content_sha256 for i in q.store.rows()
                       if i.item_id == first.item_id)
        assert row_sha in dumped, (
            "the row must carry the body's FINGERPRINT (that is what makes the "
            "pointer verifiable)")

        # PUT + DEPTH + OLDEST: the row is really there, pointer intact.
        assert q.store.depth() == 2
        assert q.store.oldest_queued_at() == pytest.approx(first.enqueued_at)
        stored = [i for i in q.store.rows() if i.item_id == first.item_id]
        assert stored and stored[0].session_id == "s1"
        assert stored[0].graph == "g1"
        assert stored[0].body()["conversation"][0]["content"] == marker

        # CLAIM: FIFO by id, and the claim is a state transition with a lease.
        assert q.next_item(exclude_sessions=["s1", "s2"]) is None
        skipped = q.next_item(exclude_sessions=["s1"])
        assert skipped is not None and skipped.session_id == "s2"
        claimed = q.next_item()
        assert claimed is not None and claimed.item_id == first.item_id
        assert claimed.attempts == 1 and claimed.state == IntakeState.EXTRACTING.value
        assert q.store.reclaim_stale(clock() + 10_000, exclude_sessions=["s1"]) == 1
        assert q.store.depth() == 1, "a claimed item is no longer queued"

        # DEFER: the refund arm — a transient condition costs NO attempt, and the
        # `next_attempt_at` predicate really holds the item back. With two items
        # queued, the deferred HEAD being skipped is what proves the predicate:
        # FIFO would hand it out again immediately.
        assert q.defer(claimed, "capacity", delay_s=30) == IntakeState.QUEUED.value
        refunded = next(i for i in q.store.rows()
                        if i.item_id == first.item_id)
        assert refunded.attempts == 0, (
            "defer must REFUND the attempt it did not spend, or five transient "
            "conditions park a turn that was only waiting")
        nxt = q.next_item()
        assert nxt is not None and nxt.session_id == "s2", (
            "the deferred head must not be claimable during its backoff")

        # RECLAIM: `next_attempt_at = null` must clear the predicate, or a
        # reclaimed item stays invisible until the old backoff expires.
        assert q.store.reclaim_stale(clock() + 10_000, exclude_sessions=["s2"]) == 0
        assert q.store.reclaim_stale(clock() + 10_000) == 1
        reclaimed = q.store.session_item("s2")
        assert reclaimed is not None and reclaimed.state == IntakeState.QUEUED.value
        assert "reclaim" in (reclaimed.last_error or "")

        # PARK: terminal for now, VISIBLE, and the status address says so
        # instead of pretending the turn was never ours.
        assert q.park(reclaimed, "quota") == IntakeState.FAILED.value
        assert q.store.session_item("s2") is not None, (
            "a parked row must still be reported at the session's status address")
        parked = q.store.rows(state=IntakeState.FAILED.value)
        assert [i.item_id for i in parked] == [reclaimed.item_id]
        assert parked[0].last_error == "quota"
        assert parked[0].failed_at is not None

        # RE-ARM: the row comes BACK. This is the whole of #14707 review P1-b,
        # executed by the engine's own two-cutoff predicate.
        clock.advance(CAPTURE_INTAKE_REARM_AFTER_S + 1)
        assert q.rearm() == 1
        rearmed = q.store.session_item("s2")
        assert rearmed is not None and rearmed.state == IntakeState.QUEUED.value
        assert rearmed.attempts == 0 and rearmed.rearms == 1

        # COMPLETE: the only deletion path, and it releases the body too.
        head = q.next_item()
        assert head is not None and head.item_id == first.item_id, "FIFO after re-arm"
        staged = head.staged_path
        q.finish(head)
        import os
        assert not os.path.exists(staged)
        assert q.store.depth() in (0, 1)
    finally:
        query(f"MATCH (i:{CAPTURE_INTAKE_LABEL}) WHERE i.org_id = $org "
              "DETACH DELETE i", params={"org": marker_org})
