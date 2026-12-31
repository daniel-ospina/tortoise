"""#14342 — the door stops refusing: a burst past the ceiling is ACCEPTED and every
turn is eventually processed.

`tests/test_capture_intake.py` pins the QUEUE's four invariants without a server.
This file pins the two properties the brief's acceptance criteria name, at the
seam between the door and the queue:

* **a burst past the old 16 is accepted, not refused** — every over-ceiling
  capture answers 202 with a status address, and none answers 429;
* **no turn disappears** — N accepted in, N processed out, and a drain that dies
  mid-item leaves the item recoverable rather than invisible.

⛔ The capture work itself is stubbed (`_capture_session_impl`) throughout: this
file is about the DOOR and the DRAIN. What the capture path does with the payload
is #14342's unchanged behaviour and its own suite's business.
"""

from __future__ import annotations

import asyncio
import json

import pytest

import tortoise.hosted_api as ha
from tortoise import capture_intake as ci

#: The REAL capture pipeline, captured at import time — the gate-order test below
#: needs it while the shared fixture stubs the impl for the door/drain tests.
_REAL_IMPL = ha._capture_session_impl


async def _gates_pass_impl(body, request, org, slot=None, state=None,
                           deferred_resume=False, gate_only=False,
                           ingest_charged=False):
    """Stand in for the capture path's GATES: pass, then stop.

    ⛔ The door runs the entry gates BEFORE it converts a capacity refusal into
    an acceptance (#14707 review P1), through
    `_capture_session_impl(gate_only=True)`. This stub answers that preflight
    with the sentinel the real implementation raises at the first-write
    boundary, so these door/drain tests stay graph-free. The gates THEMSELVES are
    exercised against the REAL implementation by
    `test_the_entry_gates_run_before_the_acceptance` below.
    """
    raise ha._CaptureEntryGatesSatisfied()


@pytest.fixture()
def intake_clock():
    """A settable clock for the fixture's queues.

    The re-arm backoff is 30 minutes; a test that waited it out would not run.
    The clock is the queue's own injection seam (`CaptureIntake.now`), so this is
    the production rule under a controllable time — not a bypass of it.
    """
    box = {"t": 1_800_000_000.0}
    return box


@pytest.fixture()
def intake(monkeypatch: pytest.MonkeyPatch, tmp_path, intake_clock):
    """Point the door and the drain at ONE in-memory store for this test.

    The production store is one row per tenant in the tenant's graph; the seam
    under test is identical (`IntakeStore`), which is why the memory store is a
    legitimate substrate here and NOT a substitute for the graph store's own
    query tests.

    ⛔ THE STAGING ROOT IS REAL (#14707 review P1-a): the accepted body is a file
    on disk, so the fixture gives the queue a temp directory rather than stubbing
    the placement out. A stub here would let the door suite pass over a queue
    that writes turn text into the graph — the exact defect this rework removes.
    """
    store = ci.MemoryIntakeStore()
    counters = ci.IntakeCounters()
    staging = tmp_path / "staging"

    def _queue_for(_proj_or_org=None):
        return ci.CaptureIntake(store=store, counters=counters,
                                now=(lambda: intake_clock["t"]),
                                stage_root=(lambda: str(staging)))

    monkeypatch.setattr(ha, "_capture_intake_for_proj", _queue_for)
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_COUNTERS", counters)
    # the accept path opens an SDK and reads the projection; neither is what this
    # test measures, and both need a live graph.
    monkeypatch.setattr(ha, "_capture_intake_accept_sync",
                        lambda org, payload: _queue_for().accept(
                            org_id=org["org_id"], graph=None,
                            session_id=payload["session_id"], payload=payload))
    monkeypatch.setattr(ha, "_capture_intake_claim_sync",
                        lambda org: _queue_for().next_item())
    monkeypatch.setattr(ha, "_capture_intake_has_rows_sync",
                        lambda org: _queue_for().has_rows())
    monkeypatch.setattr(ha, "_capture_intake_reclaim_sync",
                        lambda org: _queue_for().reclaim())
    monkeypatch.setattr(ha, "_capture_intake_rearm_sync",
                        lambda org: _queue_for().rearm())
    monkeypatch.setattr(ha, "_capture_intake_status_sync",
                        lambda org, sid: _status_payload(store, sid))
    monkeypatch.setattr(ha, "_capture_intake_finish_sync",
                        lambda org, item: _queue_for().finish(item))
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_DRAINERS", set())
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_TASKS", set())
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_TENANTS", {})
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_LAST_DRAIN", {})
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_ORG_COOLDOWN", {})
    # The host-overload gate is default-ON and reads the process-global
    # capacity snapshot; keep this suite's drains independent of the runner's
    # actual CPU load (#16514).
    monkeypatch.setattr(ha._monitoring, "capacity_snapshot",
                        lambda: {"reasons": []})
    # the entry-gate PREFLIGHT the door runs before accepting (see the stub).
    monkeypatch.setattr(ha, "_capture_session_impl", _gates_pass_impl)
    return store


def _status_payload(store, session_id: str) -> dict | None:
    """The `status_url` answer, over the same in-memory queue."""
    item = store.session_item(session_id)
    if item is None:
        return None
    return {"item_id": item.item_id, "state": item.state,
            "accepted_at": item.enqueued_at, "attempts": item.attempts,
            "rearms": item.rearms, "failed_at": item.failed_at,
            "last_error": item.last_error,
            "body": {"home": "staged",
                     "content_sha256": item.content_sha256}}


def _body(i: int) -> ha.SessionRequest:
    return ha.SessionRequest(
        session_id=f"s{i}",
        harness="pi",
        conversation=[{"role": "user", "content": f"turn {i}"}],
    )


def _saturated(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make admission answer the CAPACITY refusal — the pre-#14342 state."""
    def _refuse(_key=None):
        raise ha.HTTPException(
            status_code=429,
            detail={"code": ha._CAPTURE_CAPACITY_CODE, "message": "saturated",
                    "retry_after": 30, "in_flight": 8, "limit": 8},
            headers={"Retry-After": "30"})

    monkeypatch.setattr(ha, "_reserve_capture_slot", _refuse)


def _org() -> dict:
    return {"org_id": "org_1", "graph_id": None, "legacy_full_access": True,
            "key_id": None}


# ── 1. the door: over the ceiling is a 202, never a 429 ────────────────────

def test_a_saturated_capture_is_accepted_with_a_status_address(
    monkeypatch: pytest.MonkeyPatch, intake,
) -> None:
    _saturated(monkeypatch)
    resp = asyncio.run(ha.capture_session(_body(1), None, _org()))
    assert isinstance(resp, ha.JSONResponse)
    assert resp.status_code == 202, (
        "a saturated capture must be ACCEPTED (202), not refused — the refusal "
        "is what parked 17 894 turns in ~/.tortoise/session-events/")
    payload = json.loads(resp.body)
    assert payload["status"] == "accepted"
    assert payload["extraction"]["phase"] == "queued"
    assert payload["extraction"]["outcome_known"] is False
    # ⛔ #14707 review P3: the client's "outcome never recorded" net reads the
    # TOP-LEVEL marker (`capture_spool.UNRECORDED_OUTCOME_KEY`), so a nested-only
    # `outcome_known` left a queued turn without the client-side net.
    assert payload["extraction_outcome"] == "unknown", payload
    assert payload["status_url"] == "/v1/sessions/s1"
    assert payload["intake"]["item_id"]
    assert payload["intake"]["session_id"] == "s1"


def test_a_minted_session_id_is_stored_so_the_status_address_resolves(
    monkeypatch: pytest.MonkeyPatch, intake,
) -> None:
    """A body with no `session_id` gets one minted at the door — and the ROW must
    carry that same id, or the 202's `status_url` addresses a session that will
    never exist."""
    _saturated(monkeypatch)
    body = ha.SessionRequest(harness="pi",
                             conversation=[{"role": "user", "content": "x"}])
    resp = asyncio.run(ha.capture_session(body, None, _org()))
    payload = json.loads(resp.body)
    sid = payload["session_id"]
    assert sid and payload["status_url"] == f"/v1/sessions/{sid}"
    assert intake.rows()[0].session_id == sid
    # ⛔ the body is on DISK, read back through the row's pointer (#14707 review
    # P1-a) — and it carries the minted id the status address uses.
    assert intake.rows()[0].body()["session_id"] == sid
    assert "turn" not in repr(intake.rows()[0].as_row()), (
        "the row must not carry the turn's text")


def test_a_non_capacity_refusal_keeps_its_meaning(
    monkeypatch: pytest.MonkeyPatch, intake,
) -> None:
    """⛔ Every other refusal keeps its meaning (#14707 review P2).

    The PREVIOUS revision of this test stubbed `_reserve_capture_slot` to raise
    `ingest_rate_limited` — an exception that function cannot raise — so it was
    green while the property in its docstring was false in production. The real
    per-org ingest 429 comes from the entry gates, which the door now runs before
    it accepts; this test drives it from there.
    """
    _saturated(monkeypatch)

    async def _rate_limited(body, request, org, slot=None, state=None,
                           deferred_resume=False, gate_only=False,
                           ingest_charged=False):
        raise ha.HTTPException(
            status_code=429,
            detail={"code": "ingest_rate_limited", "retry_after": 30})

    monkeypatch.setattr(ha, "_capture_session_impl", _rate_limited)
    with pytest.raises(ha.HTTPException) as excinfo:
        asyncio.run(ha.capture_session(_body(9), None, _org()))
    assert excinfo.value.status_code == 429
    assert excinfo.value.detail["code"] == "ingest_rate_limited"
    assert intake.rows() == [], "a non-capacity refusal must not queue anything"


def test_the_entry_gates_run_before_the_acceptance(
    monkeypatch: pytest.MonkeyPatch, intake,
) -> None:
    """⛔ THE GATE ORDER, against the REAL capture implementation.

    Pre-fix, `_reserve_capture_slot` was the FIRST thing the handler did, so a
    saturated box answered `202 accepted` to an org whose recording is switched
    OFF: the client pruned its spool entry on the 2xx, the drain re-discovered
    the 409, and a permanently refused turn was lost. Post-fix the capacity
    refusal only ROUTES to the gate preflight: the gates answer 409 first and
    nothing is queued.

    Non-vacuity: with the pre-fix ordering this test gets 202 (asserted below as
    "must not"), not 409 — it is the reviewer's exact scenario, at the one gate
    that needs no graph to reach (`_session_recording_allowed_off_loop`).
    """
    _saturated(monkeypatch)

    async def _recording_off(_org):
        return (False, "team", {})

    monkeypatch.setattr(ha, "_session_recording_allowed_off_loop",
                        _recording_off)
    monkeypatch.setattr(ha, "_capture_session_impl", _REAL_IMPL)
    with pytest.raises(ha.HTTPException) as excinfo:
        asyncio.run(ha.capture_session(_body(11), None, _org()))
    assert excinfo.value.status_code == 409, (
        "a saturated box must not turn the recording-off 409 into a 202 — the "
        "client prunes its spool entry on any 2xx")
    assert intake.rows() == [], (
        "a turn refused by an ENTRY gate must not be queued either")


def test_a_gate_refusal_from_the_saturated_door_still_records_last_error(
    monkeypatch: pytest.MonkeyPatch, intake,
) -> None:
    """⛔ THE OUTER FAILURE ACCOUNTING MUST STILL RUN (#14707 review).

    Python does not route an exception raised inside an `except` clause to
    sibling handlers of the same `try`. While the capacity conversion lived
    inside `except HTTPException`, the `gate_only` preflight and the 202's
    accept ran OUTSIDE the outer `except` pair — so a 409/402 from the gates
    never reached `_record_capture_last_error` (the dashboard's failure sub-line
    stayed blank) and an unexpected gate fault never reached
    `record_hosted_fault`. The conversion is hoisted into the `try` body; this
    pins that the two facts are recorded again — and that the server-condition
    503 is STILL exempt, which is the arm that was dead code before.

    MUTATION THAT REDS THIS: move the gate preflight back inside an `except`
    clause and `recorded` is empty.
    """
    _saturated(monkeypatch)
    recorded: list[tuple] = []
    monkeypatch.setattr(
        ha, "_record_capture_last_error",
        lambda org_id, harness, detail: recorded.append((org_id, harness, detail)))

    async def _no_harness(_org, _sid, **_kwargs):
        return None

    monkeypatch.setattr(ha, "_stored_session_harness", _no_harness)

    async def _recording_off(_org):
        return (False, "team", {})

    monkeypatch.setattr(ha, "_session_recording_allowed_off_loop",
                        _recording_off)
    monkeypatch.setattr(ha, "_capture_session_impl", _REAL_IMPL)
    with pytest.raises(ha.HTTPException) as excinfo:
        asyncio.run(ha.capture_session(_body(12), None, _org()))
    assert excinfo.value.status_code == 409
    assert recorded, (
        "the entry-gate refusal on a saturated door reached the caller but was "
        "never recorded on the org's last-error slot — the outer handler did "
        "not run because the refusal was raised from inside an except clause")

    # …and the intake's OWN 503 stays exempt (a SERVER condition, not the org's)
    recorded.clear()
    monkeypatch.setattr(ha, "_capture_session_impl", _gates_pass_impl)

    def _broken(_org, _payload):
        raise ci.IntakeStoreUnavailable("graph down")

    monkeypatch.setattr(ha, "_capture_intake_accept_sync", _broken)
    with pytest.raises(ha.HTTPException) as excinfo2:
        asyncio.run(ha.capture_session(_body(13), None, _org()))
    assert excinfo2.value.status_code == 503
    assert recorded == [], (
        "the intake's 503 was painted on the org's dashboard as a capture "
        "failure — the handler's own exemption is dead again")


def test_the_rollback_switch_restores_the_refusal(
    monkeypatch: pytest.MonkeyPatch, intake,
) -> None:
    """`TORTOISE_CAPTURE_INTAKE=0` is the deploy-time rollback, and it must give
    back the exact pre-#14342 behaviour (a 429) rather than a partial one."""
    _saturated(monkeypatch)
    monkeypatch.setenv("TORTOISE_CAPTURE_INTAKE", "0")
    with pytest.raises(ha.HTTPException) as excinfo:
        asyncio.run(ha.capture_session(_body(2), None, _org()))
    assert excinfo.value.status_code == 429
    assert intake.rows() == []


def test_a_store_that_cannot_write_answers_a_retryable_503(
    monkeypatch: pytest.MonkeyPatch, intake,
) -> None:
    """⛔ THE ONLY REFUSAL THIS DESIGN MAY PRODUCE, and it must be retryable.

    The client prunes its spool entry on any 2xx, so acknowledging a turn we
    could not store destroys it (#10479). 503 keeps the turn where it still is.
    """
    _saturated(monkeypatch)

    def _broken(_org, _payload):
        raise ci.IntakeStoreUnavailable("graph down")

    monkeypatch.setattr(ha, "_capture_intake_accept_sync", _broken)
    with pytest.raises(ha.HTTPException) as excinfo:
        asyncio.run(ha.capture_session(_body(3), None, _org()))
    assert excinfo.value.status_code == 503
    assert excinfo.value.detail["code"] == "capture_intake_unavailable"
    assert "Retry-After" in excinfo.value.headers


# ── 2. the drain: N in, N out, and a kill loses nothing ────────────────────

def test_a_burst_far_past_the_ceiling_is_accepted_and_all_of_it_is_processed(
    monkeypatch: pytest.MonkeyPatch, intake,
) -> None:
    """THE ACCEPTANCE TEST: 24 captures against a saturated box.

    24 is chosen to be past the hard clamp (16) as well as the default (8), so
    this cannot pass by the ceiling happening to be high. Every one must be
    accepted (202), and every one must reach the capture path exactly once.
    """
    _saturated(monkeypatch)
    n = 24
    codes = []
    for i in range(n):
        resp = asyncio.run(ha.capture_session(_body(i), None, _org()))
        codes.append(resp.status_code)
    assert codes == [202] * n, "no capture in the burst may be refused"
    assert len(intake.rows(state="queued")) == n, "every accepted turn is queued"

    processed: list[str] = []

    async def _fake_impl(body, request, org, slot=None, state=None,
                         deferred_resume=False, gate_only=False,
                         ingest_charged=False):
        processed.append(body.session_id)
        assert deferred_resume is True, (
            "a drained item must take the resume lane, or a recorded-then-"
            "abandoned capture replays with 0 extracted (#1727)")
        assert ingest_charged is True, (
            "the door already charged this org's ingest window — charging it "
            "again would spend it twice for one turn (#14707 review P1)")
        return {}

    monkeypatch.setattr(ha, "_capture_session_impl", _fake_impl)
    keys: list[str | None] = []
    monkeypatch.setattr(ha, "_reserve_capture_slot",
                        lambda _k=None: (keys.append(_k), _Slot())[1])

    asyncio.run(ha._capture_intake_drain(_org(), None, "org_1:None"))

    assert sorted(processed) == sorted(f"s{i}" for i in range(n)), (
        "N in, N out — a turn accepted by the door must reach the capture path")
    assert intake.rows() == [], "a completed item must not linger in the queue"
    assert ha._CAPTURE_INTAKE_COUNTERS.completed == n
    # ⛔ #14707 review P2: the drain reserves with the SESSION KEY, so
    # `_CAPTURE_SESSIONS` (the #3129 duplicate-session admission guard) is armed
    # for drained work — `None` left it open to a concurrent same-session POST.
    assert keys and all(k and k.endswith(tuple(f":s{i}" for i in range(n)))
                        for k in keys), (
        "the drain must reserve with `_capture_session_key(org, session_id)`, "
        f"not None (got {keys[:3]})")


def test_a_drain_killed_mid_item_leaves_it_recoverable_and_it_is_processed(
    monkeypatch: pytest.MonkeyPatch, intake,
) -> None:
    """⛔ THE MID-FLIGHT-KILL TEST.

    The first drain claims an item and is CANCELLED inside the capture path (a
    deploy, a cap, a SIGTERM). The row must not become invisible: a later drain
    reclaims the lease and processes it, so the accepted turn still lands.
    """
    _saturated(monkeypatch)
    asyncio.run(ha.capture_session(_body(1), None, _org()))
    asyncio.run(ha.capture_session(_body(2), None, _org()))

    seen: list[str] = []

    async def _killed_impl(body, request, org, slot=None, state=None,
                           deferred_resume=False, gate_only=False,
                           ingest_charged=False):
        seen.append(body.session_id)
        raise asyncio.CancelledError()

    monkeypatch.setattr(ha, "_capture_session_impl", _killed_impl)
    monkeypatch.setattr(ha, "_reserve_capture_slot", lambda _k=None: _Slot())
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(ha._capture_intake_drain(_org(), None, "org_1:None"))

    claimed = intake.rows(state="extracting")
    assert len(claimed) == 1, "the killed item is still claimed, not deleted"

    # The lease expires; the next drain reclaims and finishes the work.
    async def _fine_impl(body, request, org, slot=None, state=None,
                         deferred_resume=False, gate_only=False,
                         ingest_charged=False):
        seen.append(body.session_id)
        return {}

    monkeypatch.setattr(ha, "_capture_session_impl", _fine_impl)
    q = ci.CaptureIntake(store=intake, now=lambda: 10 ** 12,
                         counters=ha._CAPTURE_INTAKE_COUNTERS)
    assert q.reclaim() == 1
    asyncio.run(ha._capture_intake_drain(_org(), None, "org_1:None"))

    assert intake.rows() == [], "both turns must have been processed"
    assert len(seen) == 3, (
        "the killed attempt, the reclaimed attempt, and the other item — "
        "nothing else")
    assert sorted(set(seen)) == ["s1", "s2"]


class _Slot:
    """The minimum slot surface the drain touches."""

    def release(self) -> None:
        return None

    def hand_off(self) -> None:
        return None

    def tail_pending(self) -> None:
        return None

    def complete_tail(self) -> None:
        return None

    def worker_done(self) -> None:
        return None

    def hold_until(self, _fut: object) -> None:
        return None


# ── 3. a CONDITION is not a VERDICT (#14707 review P1/P2) ─────────────────

def test_the_drain_separates_transient_conditions_from_permanent_verdicts():
    """⛔ Capacity / in-flight / our own 503 pass; 402/409/400 never do.

    Pre-fix every drain failure spent one of `CAPTURE_INTAKE_MAX_ATTEMPTS`, so a
    saturated box (transient) parked accepted turns `failed` — a lost turn — and
    a permanent refusal burned four minutes re-learning an answer that cannot
    change.

    ⛔ THE IN-FLIGHT ARM FEEDS THE **TYPED** BODY (#14707 review P1), because
    that is what `_reserve_capture_slot` actually raises: this list used to carry
    `detail=ha._CAPTURE_SESSION_IN_FLIGHT_DETAIL` — the LEGACY bare string, which
    the raise site can no longer produce — so the arm was green while the
    production path classified the same 409 as a VERDICT and parked the turn.
    The legacy string is kept as its OWN arm below, because
    `_is_capture_in_flight_refusal` deliberately accepts both shapes.
    """
    condition = [
        ha.HTTPException(status_code=429, detail={"code": ha._CAPTURE_CAPACITY_CODE}),
        ha.HTTPException(status_code=429, detail={"code": "ingest_rate_limited"}),
        ha.HTTPException(status_code=503,
                         detail={"code": "capture_intake_unavailable"}),
        # THE PRODUCTION SHAPE: the typed body the drain really sees.
        ha.HTTPException(status_code=409,
                         detail=ha._capture_session_in_flight_body()),
        # …and the legacy bare string, which the predicate still accepts.
        ha.HTTPException(status_code=409,
                         detail=ha._CAPTURE_SESSION_IN_FLIGHT_DETAIL),
        # our own store being unreachable: a CONDITION about the box, not the item
        ci.IntakeStoreUnavailable("graph down"),
    ]
    for exc in condition:
        assert ha._capture_intake_fault_is_a_condition(exc) is True, exc

    fault = [
        ha.HTTPException(status_code=402, detail={"code": "quota_exceeded"}),
        # The route's OTHER 409 — an org policy no retry clears — carries no
        # `code`, and that absence is the parking branch.
        ha.HTTPException(status_code=409, detail="Session recording is disabled"),
        ha.HTTPException(status_code=400, detail="turn cap"),
        ha.HTTPException(status_code=422, detail="blank transcript"),
        # ⛔ #14707 review P2: a 5xx is NOT a condition any more. It used to be,
        # which made `CAPTURE_INTAKE_MAX_ATTEMPTS` UNREACHABLE — a persistent 5xx
        # refunded its attempt forever, never parked, stayed invisible, and
        # re-burned extraction tokens on every pass.
        ha.HTTPException(status_code=500, detail="upstream boom"),
        ha.HTTPException(status_code=502, detail="bad gateway"),
        ha.HTTPException(status_code=504, detail="gateway timeout"),
        # a body whose fingerprint does not match is about the ITEM
        ci.StagedBodyUnavailable("body gone"),
    ]
    for exc in fault:
        assert ha._capture_intake_fault_is_a_condition(exc) is False, exc


def test_the_settle_router_sends_a_5xx_to_fail_not_park(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """⛔ THE PREDICATE BEING RIGHT IS NOT THE ROUTER BEING RIGHT (#14707 merge review).

    `_capture_intake_fault_is_a_condition` already said a 5xx is not a
    condition, and the arm above pins that — which is exactly why the mis-route
    survived: `_capture_intake_settle_sync` sent `fail` ONLY when the exception
    carried no `status_code`, so every HTTP 5xx fell through to `park` for the
    full `CAPTURE_INTAKE_REARM_AFTER_S` (1800 s) and `CAPTURE_INTAKE_MAX_ATTEMPTS`
    was unreachable for the faults it exists for. Measured: reverting the router
    to `status is None` left this file green, so the MAPPING is pinned here.

    Fixed router: 5xx -> fail, a 4xx verdict about the item -> park, a condition
    -> defer, a non-HTTP fault -> fail.
    """
    calls: list[str] = []

    async def _fail(org, item, exc):
        calls.append("fail")
        return "failed"

    async def _park(org, item, error, **_kwargs):
        calls.append("park")
        return "parked"

    async def _defer(org, item, error):
        calls.append("defer")
        return "queued"

    monkeypatch.setattr(ha, "_capture_intake_fail_sync", _fail)
    monkeypatch.setattr(ha, "_capture_intake_park_sync", _park)
    monkeypatch.setattr(ha, "_capture_intake_defer_sync", _defer)

    org = {"org_id": "org-settle"}
    item = object()
    cases = [
        (ha.HTTPException(status_code=503, detail="upstream boom"), "fail"),
        (ha.HTTPException(status_code=500, detail="upstream boom"), "fail"),
        (ha.HTTPException(status_code=502, detail="bad gateway"), "fail"),
        (ha.HTTPException(status_code=504, detail="gateway timeout"), "fail"),
        (ha.HTTPException(status_code=409,
                          detail="Session recording is disabled"), "park"),
        (ha.HTTPException(status_code=402,
                          detail={"code": "quota_exceeded"}), "park"),
        (ha.HTTPException(status_code=422, detail="blank transcript"), "park"),
        (ci.StagedBodyUnavailable("body gone"), "fail"),
        (RuntimeError("store blew up"), "fail"),
        (ha.HTTPException(status_code=429,
                          detail={"code": ha._CAPTURE_CAPACITY_CODE}), "defer"),
        (ci.IntakeStoreUnavailable("graph down"), "defer"),
    ]
    for exc, want in cases:
        calls.clear()
        state = asyncio.run(ha._capture_intake_settle_sync(org, item, exc))
        assert calls == [want], (
            f"{type(exc).__name__}({getattr(exc, 'status_code', '-')}) routed to "
            f"{calls}, expected {[want]} — a 5xx that PARKS is the attempt bound "
            f"being unreachable, which is the defect this pins")
        assert state, "the router must return the settled state for the log line"


def test_a_permanently_unreadable_store_does_not_leave_an_immortal_drainer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """⛔ A drain that cannot CLAIM must END, not spin forever holding its key.

    #14707 review P3. The claim arm used to `continue` on every store fault, so a
    permanently unreadable store left one immortal drainer per tenant — and
    because the key stayed in `_CAPTURE_INTAKE_DRAINERS`, `_capture_intake_sweep`
    skipped that tenant forever (`if key in _CAPTURE_INTAKE_DRAINERS: continue`).
    The sweep is the only path that runs `reclaim()` for a stranded queue, so the
    spin made a recovering store unreachable to the drain that exists to serve it.

    The assertion is on the OUTCOME the sweep depends on: the key is released.
    """
    key = "org_1:None"
    calls: list[int] = []

    def _boom(_org: dict) -> None:
        calls.append(1)
        raise ci.IntakeStoreUnavailable("graph down")

    monkeypatch.setattr(ha, "_capture_intake_claim_sync", _boom)
    monkeypatch.setattr(ha, "_capture_intake_reclaim_sync", lambda _org: 0)
    # the drain also re-arms parked rows at its start; that is not this test's
    # subject and it would open a real graph handle.
    monkeypatch.setattr(ha, "_capture_intake_rearm_sync", lambda _org: 0)
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_DRAINERS", set())
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_TASKS", set())
    # the real backoff is 30 s; the BOUND is what this test grades, not the wait
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_STORE_BACKOFF_S", 0.0)

    async def _drive() -> tuple[str, asyncio.Task]:
        ha._capture_intake_kick(_org(), None)
        assert key in ha._CAPTURE_INTAKE_DRAINERS, (
            "the kick did not start a drain, so this test would grade nothing")
        # ⛔ AWAIT THE DRAIN, never spin on `sleep(0)` (#14707 round 10, P2).
        # Each claim is an `await asyncio.to_thread(...)` round-trip, which a
        # single yield does not wait for — so a 200-yield budget could expire
        # FIRST under load, `asyncio.run` then CANCELLED the drain, and the
        # done-callback discarded the key: the assertion below would have been
        # satisfied by CANCELLATION rather than by the bound actually ending the
        # drain, while `len(calls)` graded the race. Captured before awaiting
        # because `_done` discards the handle on completion.
        task = next(iter(ha._CAPTURE_INTAKE_TASKS))
        await asyncio.gather(task, return_exceptions=True)
        return key, task

    landed, task = asyncio.run(_drive())
    assert task.done() and not task.cancelled(), (
        "the drain was still pending when the loop tore down, so its key was "
        "released by CANCELLATION and not by the claim bound — this assertion "
        "would then be green over exactly the immortal drainer it exists to catch")
    assert landed not in ha._CAPTURE_INTAKE_DRAINERS, (
        "the drain is still registered after a permanently failing claim — an "
        "immortal drainer holds the key, and the sweep then skips this tenant "
        "forever, so `reclaim()` never runs for its stranded queue")
    assert len(calls) == ha._CAPTURE_INTAKE_CLAIM_FAULT_TRIES, (
        f"the drain absorbed {len(calls)} claim faults, expected exactly the "
        f"bound ({ha._CAPTURE_INTAKE_CLAIM_FAULT_TRIES}) — an unbounded retry is "
        "the spin this test exists to remove, and a smaller number would give up "
        "before a restart or a blip is over")

# ── 4. PARKING IS RE-DRIVABLE, AND IT HAS A READER (#14707 review P1-b) ────

def test_a_parked_capture_is_re_armed_and_then_processed(
    monkeypatch: pytest.MonkeyPatch, intake, intake_clock,
) -> None:
    """⛔ THE LOSS THIS CLOSES, THROUGH THE DOOR AND THE DRAIN.

    A 402/409/400 at DRAIN time is a condition of the ORG (quota frees up,
    recording is toggled back on) — and the client already pruned its spool copy
    on our 202, so a terminal park is a permanently lost turn. The row parks (so
    it is visible), and the next drain after its backoff puts it back and the
    turn lands.

    MUTATION THAT REDS THIS: drop `rearm()` from the drain, and the second drain
    processes nothing — the turn is gone with the queue looking empty.
    """
    _saturated(monkeypatch)
    asyncio.run(ha.capture_session(_body(1), None, _org()))
    assert len(intake.rows(state="queued")) == 1

    async def _quota(_body, _request, _org, slot=None, state=None,
                     deferred_resume=False, gate_only=False,
                     ingest_charged=False):
        raise ha.HTTPException(status_code=402,
                               detail={"code": "quota_exceeded"})

    monkeypatch.setattr(ha, "_capture_session_impl", _quota)
    monkeypatch.setattr(ha, "_reserve_capture_slot", lambda _k=None: _Slot())
    asyncio.run(ha._capture_intake_drain(_org(), None, "org_1:None"))

    parked = intake.rows(state="failed")
    assert len(parked) == 1, "the refusal must PARK (visible), not vanish"
    assert parked[0].last_error == "quota_exceeded (402)", (
        f"the row must carry the curated CLASS, never the raw exception: "
        f"{parked[0].last_error!r}")
    assert parked[0].failed_at is not None

    # ⛔ AND THE `/health` READER the review asked for: the count, the failure
    # CLASS + status (never the raw exception text — `/health` is public) and
    # the fact that it came back.
    health = ha._capture_health()["intake"]
    assert health["failed"] == 1
    assert health["last_failure_code"] == "quota_exceeded"
    assert health["last_failure_status"] == 402
    assert "last_failure_reason" not in health

    # The org's condition clears. Before the backoff, nothing happens…
    processed: list[str] = []

    async def _fine(_body, _request, _org, slot=None, state=None,
                    deferred_resume=False, gate_only=False,
                    ingest_charged=False):
        processed.append(_body.session_id)
        return {}

    monkeypatch.setattr(ha, "_capture_session_impl", _fine)
    asyncio.run(ha._capture_intake_drain(_org(), None, "org_1:None"))
    assert processed == [], (
        "a parked row must not be retried before its backoff — that is a model "
        "call per turn against a condition that has not changed")

    # …and after it, the SAME turn lands. The org-wide 402 cooldown uses the
    # real monotonic clock (#16514), so simulate it having elapsed too.
    intake_clock["t"] += ci.CAPTURE_INTAKE_REARM_AFTER_S + 1
    ha._CAPTURE_INTAKE_ORG_COOLDOWN.clear()
    asyncio.run(ha._capture_intake_drain(_org(), None, "org_1:None"))
    assert processed == ["s1"], (
        "the parked turn must be RE-ARMED and processed — a terminal park is a "
        "lost conversation (#10479)")
    assert intake.rows() == []
    assert ha._capture_health()["intake"]["rearmed"] == 1


def test_a_partial_extraction_is_not_deleted_as_a_completed_turn(
    monkeypatch: pytest.MonkeyPatch, intake, intake_clock,
) -> None:
    """⛔ A RETURNED RECEIPT IS NOT SUCCESS (#14707 review P1).

    The hosted capture path reports an extraction that FAILED as a NORMAL
    return — `status: partial` with a non-empty `errors` list (every
    `errors.append` site in `extractor_v2`), plus `capture_ok=False` on the
    Session. The drain used to go straight from that return to `finish()`,
    which deletes the `:CaptureIntake` row and unlinks the staged body — the
    accepted turn's extraction gone with no retry, no `failed` count and no
    reason, while the client had already pruned its spool copy on the 202.
    It must charge an attempt and come back through the attempt bound exactly
    like a raised fault.

    MUTATION THAT REDS THIS: drop the `_capture_incomplete_receipt` check and
    the row is deleted (and its staged body unlinked) on a partial receipt.
    """
    import os

    _saturated(monkeypatch)
    asyncio.run(ha.capture_session(_body(1), None, _org()))
    row = intake.rows()[0]
    staged_path = row.staged_path
    assert os.path.exists(staged_path)

    async def _partial(_body, _request, _org, slot=None, state=None,
                       deferred_resume=False, gate_only=False,
                       ingest_charged=False):
        return {"status": "partial", "errors": ["llm provider refused"]}

    async def _fail(org, item, exc):
        q = ci.CaptureIntake(store=intake,
                             counters=ha._CAPTURE_INTAKE_COUNTERS,
                             now=(lambda: intake_clock["t"]),
                             stage_root=(lambda: None))
        return q.fail(item, f"{type(exc).__name__}: {exc}")

    monkeypatch.setattr(ha, "_capture_session_impl", _partial)
    monkeypatch.setattr(ha, "_capture_intake_fail_sync", _fail)
    monkeypatch.setattr(ha, "_reserve_capture_slot", lambda _k=None: _Slot())

    asyncio.run(ha._capture_intake_drain(_org(), "org_1", "org_1:org_1"))

    rows = intake.rows()
    assert len(rows) == 1, (
        "a partial extraction deleted the queue row — the accepted turn's "
        "extraction is gone with no retry and no visible `failed` row")
    assert rows[0].state == "queued" and rows[0].attempts == 1, (
        f"the attempt was not charged/requeued (state={rows[0].state}, "
        f"attempts={rows[0].attempts})")
    assert "did not complete" in (rows[0].last_error or ""), (
        f"the row carries no reason for the requeue: {rows[0].last_error!r}")
    assert os.path.exists(staged_path), (
        "the staged body was unlinked — the durable copy of the turn is gone")


def test_a_processing_paused_capture_is_not_deleted_as_a_completed_turn(
    monkeypatch: pytest.MonkeyPatch, intake, intake_clock,
) -> None:
    """A paused extraction stored the raw session but still owes extraction.

    The receipt is `status: ok` with no errors, so the drain would delete the
    row and staged body while the client already pruned its copy on the 202 —
    permanently dropping that turn's extraction instead of retrying it.
    """
    import os

    _saturated(monkeypatch)
    asyncio.run(ha.capture_session(_body(1), None, _org()))
    row = intake.rows()[0]
    staged_path = row.staged_path
    assert os.path.exists(staged_path)

    async def _paused(_body, _request, _org, slot=None, state=None,
                      deferred_resume=False, gate_only=False,
                      ingest_charged=False):
        return {"status": "ok", "errors": [],
                "extraction_mode": "processing-paused",
                "processing_pause_reason": "starter"}

    async def _fail(org, item, exc):
        q = ci.CaptureIntake(store=intake,
                             counters=ha._CAPTURE_INTAKE_COUNTERS,
                             now=(lambda: intake_clock["t"]),
                             stage_root=(lambda: None))
        return q.fail(item, f"{type(exc).__name__}: {exc}")

    monkeypatch.setattr(ha, "_capture_session_impl", _paused)
    monkeypatch.setattr(ha, "_capture_intake_fail_sync", _fail)
    monkeypatch.setattr(ha, "_reserve_capture_slot", lambda _k=None: _Slot())

    asyncio.run(ha._capture_intake_drain(_org(), "org_1", "org_1:org_1"))

    rows = intake.rows()
    assert len(rows) == 1, (
        "a paused extraction deleted the queue row — the accepted turn's "
        "extraction is gone with no retry and no visible `failed` row")
    assert rows[0].state == "queued" and rows[0].attempts == 1
    assert "paused" in (rows[0].last_error or "")
    assert os.path.exists(staged_path), (
        "the staged body was unlinked — the durable copy of the turn is gone")


@pytest.mark.parametrize("mode", ["credit-paused", "m2-retry-deferred"])
def test_a_credit_paused_receipt_is_deferred_not_deleted(
    monkeypatch: pytest.MonkeyPatch, intake, intake_clock, mode,
) -> None:
    """P1: a deferred receipt skipped extraction, so the queue
    must keep the row and staged body for a retry rather than finish() them."""
    import os

    _saturated(monkeypatch)
    asyncio.run(ha.capture_session(_body(1), None, _org()))
    row = intake.rows()[0]
    staged_path = row.staged_path

    async def _paused(_body, _request, _org, slot=None, state=None,
                      deferred_resume=False, gate_only=False,
                      ingest_charged=False):
        return {"status": "ok", "extraction_mode": mode,
                "errors": [], "warnings": []}

    async def _fail(org, item, exc):
        q = ci.CaptureIntake(store=intake,
                             counters=ha._CAPTURE_INTAKE_COUNTERS,
                             now=(lambda: intake_clock["t"]),
                             stage_root=(lambda: None))
        return q.fail(item, f"{type(exc).__name__}: {exc}")

    monkeypatch.setattr(ha, "_capture_session_impl", _paused)
    monkeypatch.setattr(ha, "_capture_intake_fail_sync", _fail)
    monkeypatch.setattr(ha, "_reserve_capture_slot", lambda _k=None: _Slot())

    asyncio.run(ha._capture_intake_drain(_org(), "org_1", "org_1:org_1"))

    rows = intake.rows()
    assert len(rows) == 1, "a credit pause deleted the queue row"
    assert rows[0].state == "queued" and rows[0].attempts == 1
    assert mode in (rows[0].last_error or "")
    assert os.path.exists(staged_path), "the staged body was unlinked"


def test_the_published_intake_counters_do_not_lose_increments(
    monkeypatch: pytest.MonkeyPatch, intake,
) -> None:
    """⛔ THE COUNTERS ARE SHARED ACROSS THREADS (#14707 review).

    The SAME `IntakeCounters` is bumped from graph-pool threads (`accept` runs
    inside `_graph_offload`), from each tenant's drain thread (`rearm`,
    `rearm_failures`) and from the sweep (`enrolled`). A bare `x += 1` is a
    read-modify-write, so two concurrent accepts can both read N and both store
    N+1 — on `/health`, the operator's reading of a burst.

    ⛔ THE ASSERTION IS A LOCK-HOLD PROBE, NOT A STRESS LOOP: an 8-thread ×
    500-increment loop PASSED with the lock removed (the GIL hides the window
    often enough), which is the dead-weight guard agent-infra#3442 rules out.
    Holding the lock and proving a bump blocks is deterministic.

    MUTATION THAT REDS THIS: drop `with self._lock:` from `bump` — the worker
    completes while the lock is held and `counters.accepted` is already 1.
    """
    import threading

    counters = ci.IntakeCounters()
    entered = threading.Event()
    finished = threading.Event()

    def _worker() -> None:
        entered.set()
        counters.bump("accepted")
        finished.set()

    with counters._lock:
        worker = threading.Thread(target=_worker)
        worker.start()
        assert entered.wait(1.0)
        assert not finished.wait(0.05), (
            "a bump completed while the lock was held — `bump` does not take the "
            "lock, so concurrent writers can lose increments")
        assert counters.accepted == 0
    worker.join(1.0)
    assert finished.is_set() and counters.accepted == 1, (
        "the blocked bump did not land once the lock was released")
    # and the published count survives real contention
    workers, per_worker = 8, 200
    barrier = threading.Barrier(workers)

    def _hammer() -> None:
        barrier.wait()
        for _ in range(per_worker):
            counters.bump("accepted")

    threads = [threading.Thread(target=_hammer) for _ in range(workers)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert counters.accepted == 1 + workers * per_worker


def test_a_parked_row_keeps_its_tenant_registered_for_a_later_sweep(
    monkeypatch: pytest.MonkeyPatch, intake, intake_clock,
) -> None:
    """⛔ A DRAIN THAT CLAIMS NOTHING MUST NOT FORGET A TENANT THAT STILL HAS ROWS.

    `next_item()` answers only a claimable `queued` row, so after a park (a
    `failed` row inside its backoff) the next claim returns `None`. Treating
    that as "the queue is empty" evicted the tenant from the sweep registry —
    and the sweep only drains tenants IN it, so nothing ever ran the `rearm()`
    that would have brought the row back. The client already pruned its spool
    copy on the 202, so that turn was gone.

    MUTATION THAT REDS THIS: drop the `has_rows` check in `_capture_intake_drain`
    and the registry is empty here while a `failed` row still sits in it.
    """
    _saturated(monkeypatch)
    asyncio.run(ha.capture_session(_body(1), None, _org()))

    async def _quota(_body, _request, _org, slot=None, state=None,
                     deferred_resume=False, gate_only=False,
                     ingest_charged=False):
        raise ha.HTTPException(status_code=402,
                               detail={"code": "quota_exceeded"})

    monkeypatch.setattr(ha, "_capture_session_impl", _quota)
    monkeypatch.setattr(ha, "_reserve_capture_slot", lambda _k=None: _Slot())
    key = "org_1:org_1"  # `_data_graph_name(org)` for an org-wide request dict
    assert key in ha._CAPTURE_INTAKE_TENANTS, (
        "the accepted capture did not register its tenant — this test would "
        "grade nothing")
    asyncio.run(ha._capture_intake_drain(_org(), "org_1", key))

    assert len(intake.rows(state="failed")) == 1, (
        "the refusal must PARK the row, not vanish it")
    assert key in ha._CAPTURE_INTAKE_TENANTS, (
        "the drain evicted a tenant whose row is still parked — the sweep only "
        "drains registered tenants, so nothing will ever re-arm this turn")

    # …and that registration is what makes the sweep's next drain bring it back.
    processed: list[str] = []

    async def _fine(_body, _request, _org, slot=None, state=None,
                    deferred_resume=False, gate_only=False,
                    ingest_charged=False):
        processed.append(_body.session_id)
        return {}

    monkeypatch.setattr(ha, "_capture_session_impl", _fine)
    intake_clock["t"] += ci.CAPTURE_INTAKE_REARM_AFTER_S + 1
    ha._CAPTURE_INTAKE_ORG_COOLDOWN.clear()
    asyncio.run(ha._capture_intake_drain(_org(), "org_1", key))
    assert processed == ["s1"], (
        "a parked turn was never re-armed — the parked row is a lost conversation")
    assert intake.rows() == []
    # the queue is now GENUINELY empty, so the tenant IS evicted
    assert key not in ha._CAPTURE_INTAKE_TENANTS, (
        "a tenant with an empty queue stays in the registry forever")


def test_a_restart_with_a_surviving_index_re_admits_the_tenant(
    monkeypatch: pytest.MonkeyPatch, tmp_path,
) -> None:
    """⛔ THE ORDINARY RESTART: the index SURVIVES, so nothing is re-enrolled —
    and the tenant must still be admitted, or its queue never drains.

    `enrol_staged_bodies` skips every body whose row still exists (the #14707
    review P2 fix that stopped a 60 s pass re-hashing already-indexed bodies), so
    `enrolled` is EMPTY on a deploy. The drain registry is in-process memory and
    is therefore empty too, and the sweep iterates only that registry — so
    before this, a queue stranded by a restart resumed only when some new
    capture happened to arrive for the tenant.

    MUTATION THAT REDS THIS: return early when nothing was enrolled, and the
    tenant is unregistered even though its body and its row are both there.
    """
    import os

    root = tmp_path / "staging"
    item_id = "ci_0000000000099_ffffffffffff"
    path, _sha = ci.stage_body(
        str(root), item_id=item_id, org_id="org_9", graph="org_9",
        session_id="s1", enqueued_at=1000.0,
        payload={"conversation": [{"role": "user", "content": "hi"}]})
    os.utime(path, (1000.0, 1000.0))

    #: the tenant's index, already holding this row (a deploy, not a rebuild)
    indexed = {item_id: {"item_id": item_id, "org_id": "org_9",
                         "graph": "org_9", "session_id": "s1",
                         "state": "queued"}}
    wrote: list[dict] = []
    reads: list[str] = []

    class _Proj:
        name = "org_9"

    class _Store:
        # ⛔ THE CONSTRUCTOR IS LOAD-BEARING (#14707 review): `_known_ids` builds
        # this as `_GraphIntakeStore(_graph_query_seam(proj))`, so a fake without
        # `__init__(self, proj)` raises `TypeError` on construction — the pass
        # then takes the UNREADABLE-index arm (`known is None`) and skips the
        # body there, and this test would go green over the wrong path.
        def __init__(self, proj):
            self.proj = proj

        def item_ids(self) -> set[str]:
            reads.append("item_ids")
            return set(indexed)

        def put_row(self, row):
            wrote.append(row)

    class _FakeSDK:
        def _get_proj(self):
            return _Proj()

        def close(self):
            pass

    monkeypatch.setattr(ha, "_make_sdk", lambda **kw: _FakeSDK())
    monkeypatch.setattr(ha, "_graph_query_seam", lambda proj: proj)
    monkeypatch.setattr(ha, "_GraphIntakeStore", _Store)
    monkeypatch.setattr(ha, "_capture_intake_stage_root", lambda: str(root))
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_COUNTERS", ci.IntakeCounters())
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_TENANTS", {})
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_GENERATION", {})

    assert ha._capture_intake_enrol_sync() == 0, (
        "an already-indexed body must not be re-enrolled — that is the #14707 "
        "review P2 fix this test must not break")
    assert wrote == [], "no row should have been re-written"
    assert "org_9:org_9" in ha._CAPTURE_INTAKE_TENANTS, (
        "a restart with a surviving index admitted no tenant — the sweep has "
        "nothing to drain, so the stranded queue waits for new traffic")
    assert reads, (
        "the index was never READ — `_known_ids` failed to construct the store, "
        "so the body was skipped through the unreadable-index arm and this test "
        "graded nothing about the already-indexed path")


def test_the_session_detail_route_publishes_a_parked_rows_own_rearm_wait(
    monkeypatch: pytest.MonkeyPatch, intake, intake_clock,
) -> None:
    """⛔ THE ROUTE, not just the helper: `GET /v1/sessions/{id}` is the address
    the 202 handed the caller, and THIS is where the parked wait is published.

    A helper-only test leaves the wiring free: reverting the route's
    `next_attempt_after_s` to the old constant `_CAPTURE_INTAKE_REARM_AFTER_S`
    would keep every suite green. So this drives `get_session_detail` itself
    with a parked row on the SLOW tier and then on the fast tier.

    MUTATION THAT REDS THIS: restore the constant on the route — the slow-tier
    assertion fails (30 min instead of 6 h).
    """
    import time as _time

    now = _time.time()
    parked = {
        "item_id": "ci_1", "state": "failed", "accepted_at": now - 7200,
        "attempts": ci.CAPTURE_INTAKE_MAX_ATTEMPTS,
        "rearms": ci.CAPTURE_INTAKE_REARM_FAST_TIERS,
        "failed_at": now, "last_error": "quota_exceeded (402)",
        "body": {"home": "staged", "content_sha256": "aa"},
    }

    class _G:
        @staticmethod
        def query(*_a, **_k):
            class _R:
                result_set = ()
            return _R()

    class _Proj:
        g = _G()

    class _SDK:
        def _get_proj(self):
            return _Proj()

    async def _sdk(_org):
        return _SDK()

    monkeypatch.setattr(ha, "_data_sdk_offloaded", _sdk)
    monkeypatch.setattr(ha, "_capture_intake_status_sync",
                        lambda org, sid: parked)

    out = asyncio.run(ha.get_session_detail("s1", _org()))
    assert out["status"] == "accepted"
    assert out["extraction"]["phase"] == "failed"
    assert out["extraction"]["retrying"] is True
    assert out["extraction"]["reason"] == "quota_exceeded (402)"
    wait = out["extraction"]["next_attempt_after_s"]
    assert wait > ci.CAPTURE_INTAKE_REARM_AFTER_S * 10, (
        f"the route told a slow-tier parked row to wait {wait}s — a constant "
        "30 min is 12x too short for the rows parked longest")

    parked["rearms"] = 0
    fast = asyncio.run(ha.get_session_detail("s1", _org()))
    assert 0 < fast["extraction"]["next_attempt_after_s"] <= \
        ci.CAPTURE_INTAKE_REARM_AFTER_S, (
            f"a fast-tier parked row must be told the 30 min tier, got "
            f"{fast['extraction']['next_attempt_after_s']}s")


def test_a_rearm_that_cannot_run_is_counted_separately_from_parked_rows() -> None:
    """⛔ `rearmed == 0` MEANS BOTH "nothing due" AND "re-arm is broken" — so a
    store error in the re-arm path has its own counter (`rearm_failures`).

    MUTATION THAT REDS THIS: drop the `counters.rearm_failures += 1` in
    `CaptureIntake.rearm`'s except arm — the parked-row fault is silent again.
    """
    class _BrokenStore(ci.MemoryIntakeStore):
        def rearm_failed(self, now: float) -> int:
            raise ci.IntakeStoreUnavailable("graph down")

    counters = ci.IntakeCounters()
    q = ci.CaptureIntake(store=_BrokenStore(), counters=counters,
                         now=lambda: 1_800_000_000.0, stage_root=lambda: None)
    assert q.rearm() == 0
    assert counters.rearm_failures == 1, (
        "a failed re-arm left no trace — an operator cannot tell a broken "
        "re-arm path from an empty backoff queue")
    assert counters.failed == 0, (
        "a store error must not be counted as a PARKED TURN")


def test_a_parked_rows_remaining_wait_follows_its_own_tier_and_age() -> None:
    """⛔ THE WAIT THE STATUS ADDRESS PUBLISHES IS THE ROW'S, NOT A CONSTANT.

    The stores re-arm a parked row on two tiers — `CAPTURE_INTAKE_REARM_AFTER_S`
    (30 min) for the first `CAPTURE_INTAKE_REARM_FAST_TIERS` re-arms, then
    `CAPTURE_INTAKE_REARM_SLOW_AFTER_S` (6 h) — measured from the row's
    `failed_at`. A fixed 30 min told the rows parked LONGEST (the slow tier) a
    figure 12x too short, and told a row that had already waited 29 min the
    full 30.

    MUTATION THAT REDS THIS: return `_CAPTURE_INTAKE_REARM_AFTER_S` for every
    parked row (the previous shape) — the slow-tier and age assertions fail.
    """
    import time as _time

    now = _time.time()
    fresh_fast = ha._capture_intake_rearm_remaining_s(
        {"rearms": 0, "failed_at": now})
    assert 1790.0 <= fresh_fast <= ci.CAPTURE_INTAKE_REARM_AFTER_S, (
        f"a freshly parked fast-tier row should wait ~30 min, got {fresh_fast}")

    almost_due = ha._capture_intake_rearm_remaining_s(
        {"rearms": 1, "failed_at": now - ci.CAPTURE_INTAKE_REARM_AFTER_S + 60})
    assert almost_due <= 61.0, (
        f"a row that already waited 29 of its 30 min must not be told 30 more, "
        f"got {almost_due}")

    slow = ha._capture_intake_rearm_remaining_s(
        {"rearms": ci.CAPTURE_INTAKE_REARM_FAST_TIERS, "failed_at": now})
    assert slow > ci.CAPTURE_INTAKE_REARM_AFTER_S * 10, (
        f"a row past the fast tiers waits the 6 h slow tier, got {slow}s — a "
        "constant 30 min is 12x too short for exactly the longest-parked rows")

    # no `failed_at` (a row written before the field): the tier itself
    assert ha._capture_intake_rearm_remaining_s({"rearms": 0}) == \
        ci.CAPTURE_INTAKE_REARM_AFTER_S
    assert ha._capture_intake_rearm_remaining_s({
        "rearms": ci.CAPTURE_INTAKE_REARM_FAST_TIERS}) == \
        ci.CAPTURE_INTAKE_REARM_SLOW_AFTER_S


# ── 8. PUBLIC SURFACES PUBLISH A CLASS, NEVER RAW EXCEPTION TEXT (#14707 F1) ──

@pytest.mark.parametrize("status,detail,want_code,want_status,raw_markers", [
    (402,
     {"code": "quota_exceeded",
      "message": "PATCH /v1/graphs/g_7 failed at "
                 "/data/_capture_intake/org_1-x/item.body"},
     "quota_exceeded", 402, ("/data/", "g_7", "PATCH", "HTTPException")),
    (409, "recording off for graph g_7",
     "conflict", 409, ("recording", "g_7")),
    (400, "turn cap 5000 for graph g_7 at /data/x",
     "turn_cap_exceeded", 400, ("turn cap", "g_7", "/data/")),
    (422, "invalid transcript shape g_7 /data/x",
     "invalid_transcript", 422, ("invalid transcript", "g_7", "/data/")),
])
def test_health_publishes_the_failure_class_and_no_raw_exception_text(
    monkeypatch: pytest.MonkeyPatch, intake, intake_clock,
    status, detail, want_code, want_status, raw_markers,
) -> None:
    """`/health` is UNAUTHENTICATED and process-wide, so its intake block may
    not carry a path / graph id / driver message from whichever tenant failed
    last (#14707 review F1) — it publishes the curated CLASS + HTTP status
    derived from the drain's own refusals, for every park-verdict class.

    MUTATION THAT REDS THIS: publish `str(exc)` (or `_CaptureIntakeItem.last_error`
    verbatim) as `last_failure_reason` again — the raw markers reappear and the
    classified keys vanish.
    """
    _saturated(monkeypatch)
    asyncio.run(ha.capture_session(_body(1), None, _org()))

    async def _refuse(_body, _request, _org, slot=None, state=None,
                      deferred_resume=False, gate_only=False,
                      ingest_charged=False):
        raise ha.HTTPException(status_code=status, detail=detail)

    monkeypatch.setattr(ha, "_capture_session_impl", _refuse)
    monkeypatch.setattr(ha, "_reserve_capture_slot", lambda _k=None: _Slot())
    asyncio.run(ha._capture_intake_drain(_org(), None, "org_1:None"))

    health = ha._capture_health()["intake"]
    assert health["failed"] == 1
    assert health["last_failure_code"] == want_code
    assert health["last_failure_status"] == want_status
    assert "last_failure_reason" not in health
    blob = json.dumps(health)
    for raw in raw_markers:
        assert raw not in blob, (
            f"/health leaked raw exception text {raw!r}: {blob}")


@pytest.mark.parametrize("raw,leak", [
    ("StagedBodyUnavailable: staged capture body "
     "'/data/_capture_intake/org_1-x/item.body' is unreadable",
     "/data/"),
    # A punctuation-free raw message carries no shape a denylist can catch —
    # only an allowlist of curated classes keeps the graph id off the wire.
    ("recording off for graph g_7", "g_7"),
])
def test_the_status_address_scrubs_a_legacy_raw_error(
    monkeypatch: pytest.MonkeyPatch, intake, raw, leak,
) -> None:
    """A row written before the drain recorded CLASSES can still hold a raw
    exception message; the 202's `status_url` must scrub it rather than publish
    the staged path / graph id (#14707 review F1)."""
    _saturated(monkeypatch)
    asyncio.run(ha.capture_session(_body(1), None, _org()))
    q = ci.CaptureIntake(store=intake, now=(lambda: 1_800_000_000.0),
                         stage_root=(lambda: None))
    q.park(q.next_item(), raw)

    status = asyncio.run(ha._capture_intake_status(_org(), "s1"))
    assert status["state"] == "failed"
    assert status["last_error"] == (
        "capture processing failed — details are in the server log")
    blob = json.dumps(status)
    assert leak not in blob


def test_the_session_detail_route_scrubs_a_raw_status_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The route's `extraction.reason` and `intake.last_error` are the same
    202 `status_url` payload — both must be scrubbed (#14707 review F1)."""
    import time as _time

    now = _time.time()
    raw = ("RuntimeError: graph g_7 failed reading "
           "/data/_capture_intake/org_1-x/item.body")
    parked = {
        "item_id": "ci_1", "state": "failed", "accepted_at": now - 60,
        "attempts": ci.CAPTURE_INTAKE_MAX_ATTEMPTS, "rearms": 0,
        "failed_at": now, "last_error": raw,
        "body": {"home": "staged", "content_sha256": "aa"},
    }

    class _G:
        @staticmethod
        def query(*_a, **_k):
            class _R:
                result_set = ()
            return _R()

    class _Proj:
        g = _G()

    class _SDK:
        def _get_proj(self):
            return _Proj()

    async def _sdk(_org):
        return _SDK()

    monkeypatch.setattr(ha, "_data_sdk_offloaded", _sdk)
    monkeypatch.setattr(ha, "_capture_intake_status_sync",
                        lambda org, sid: parked)

    out = asyncio.run(ha.get_session_detail("s1", _org()))
    fallback = "capture processing failed — details are in the server log"
    assert out["status"] == "accepted"
    assert out["extraction"]["reason"] == fallback
    assert out["intake"]["last_error"] == fallback
    blob = json.dumps(out)
    assert "/data/" not in blob and "RuntimeError" not in blob


def test_the_status_address_reports_a_parked_row_with_its_reason(
    monkeypatch: pytest.MonkeyPatch, intake,
) -> None:
    """The 202 advertises `/v1/sessions/{id}`; a parked turn must be legible
    there, not 404. Before this, the only address we handed the caller said
    "unknown session" for a turn we had accepted and then parked."""
    _saturated(monkeypatch)
    asyncio.run(ha.capture_session(_body(1), None, _org()))
    q = ci.CaptureIntake(store=intake, now=(lambda: 1_800_000_000.0),
                         stage_root=(lambda: None))
    q.park(q.next_item(), "quota_exceeded (402)")

    status = asyncio.run(ha._capture_intake_status(_org(), "s1"))
    assert status is not None, (
        "the status address answers NOTHING for a parked row — the caller's only "
        "handle on an accepted turn is a 404")
    assert status["state"] == "failed"
    assert status["last_error"] == "quota_exceeded (402)"
    assert status["rearms"] == 0
    # …and the body's home is named on the wire, so a reader can see the turn is
    # a staged file and not graph state.
    assert status["body"]["home"] == "staged"
    assert status["body"]["content_sha256"]


def test_only_an_ANSWERED_capacity_refusal_is_counted(
    monkeypatch: pytest.MonkeyPatch, intake,
) -> None:
    """⛔ #14707 review P2 — the operator's incident signal must not be lit by
    the service working as designed.

    `_reserve_capture_slot` used to increment `capacity_refused_total` inside its
    raise arm, and the intake CONVERTS that raise into a `202 accepted` — so on
    the default (intake-on) path `/health.capture.refusing` read `true` whenever
    the box was saturated, which is exactly when it is behaving correctly. The
    count now belongs to the door, at the point the 429 is ANSWERED.
    """
    monkeypatch.setattr(ha, "_CAPTURE_CAPACITY_REFUSED_TOTAL", 0)
    monkeypatch.setattr(ha, "_CAPTURE_LAST_REFUSED_AT", None)
    # ⛔ THE REAL GATE, not a stub (#14707 review P2, non-vacuity): the defect
    # lived INSIDE `_reserve_capture_slot`'s raise arm, so a test that stubs the
    # gate cannot see it. A ceiling of 1 with one slot already in flight is the
    # smallest state that makes it raise.
    monkeypatch.setattr(ha, "_CAPTURE_MAX_IN_FLIGHT", 1)
    monkeypatch.setattr(ha, "_CAPTURE_IN_FLIGHT", 1)
    monkeypatch.setattr(ha, "_CAPTURE_SESSIONS", {})

    # converted → accepted, so NOT a refusal
    asyncio.run(ha.capture_session(_body(1), None, _org()))
    assert ha._CAPTURE_CAPACITY_REFUSED_TOTAL == 0, (
        "a CONVERTED capacity refusal was counted — `/health.capture.refusing` "
        "would then report a saturated consumer on a box that accepted the turn")
    assert ha._capture_health()["refusing"] is False

    # answered → a real 429
    monkeypatch.setenv("TORTOISE_CAPTURE_INTAKE", "0")
    with pytest.raises(ha.HTTPException):
        asyncio.run(ha.capture_session(_body(2), None, _org()))
    assert ha._CAPTURE_CAPACITY_REFUSED_TOTAL == 1, (
        "an ANSWERED capacity refusal must still be counted — that is the datum "
        "#12992 exists for")
    assert ha._capture_health()["refusing"] is True

    # ⛔ AND A CONCURRENT WRITER IS NOT SATURATION (#14707 round 7 P2).
    # `_reserve_capture_slot` raises TWO typed refusals; the second is the
    # same-session `capture_session_in_flight` 409 (#3129/#14700). It leaves the
    # door through the SAME arm, so a count keyed on "any non-converted
    # HTTPException" swept it in — lighting `refusing` for a duplicate retry, and
    # making this door disagree with `mcp_server.py`, which counts only
    # `_is_capture_capacity_refusal`. Its own docstring is the contract: "a
    # concurrent writer is a different class from saturation".
    monkeypatch.setattr(ha, "_CAPTURE_MAX_IN_FLIGHT", 8)
    monkeypatch.setattr(ha, "_CAPTURE_IN_FLIGHT", 0)
    monkeypatch.setattr(
        ha, "_CAPTURE_SESSIONS", {ha._capture_session_key(_org(), "s3"): 1})
    before = ha._CAPTURE_CAPACITY_REFUSED_TOTAL
    with pytest.raises(ha.HTTPException) as _in_flight:
        asyncio.run(ha.capture_session(_body(3), None, _org()))
    assert _in_flight.value.status_code == 409
    assert _in_flight.value.detail.get("code") == "capture_session_in_flight"
    assert before == ha._CAPTURE_CAPACITY_REFUSED_TOTAL, (
        "a same-session 409 was counted as a CAPACITY refusal — `/health."
        "capture.refusing` then reports saturation for a duplicate retry")


def test_the_drain_evicts_a_tenant_whose_queue_is_empty(
    monkeypatch: pytest.MonkeyPatch, intake,
) -> None:
    """⛔ #14707 review P2 — the sweep registry must not grow with cumulative
    tenants.

    `_CAPTURE_INTAKE_TENANTS` kept every tenant the process had EVER served, and
    the sweep re-drained each one every 60 s with a fresh SDK open — so the cost
    of the sweep grew with tenants served, not with queued work. A drain that
    finds nothing evicts its tenant; the tenant's next request re-admits it.
    """
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_TENANTS", {})
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_GENERATION", {})
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_LAST_DRAIN", {})
    key = ha._capture_intake_note_tenant(_org(), None)
    assert key in ha._CAPTURE_INTAKE_TENANTS

    asyncio.run(ha._capture_intake_drain(_org(), None, key))
    assert key not in ha._CAPTURE_INTAKE_TENANTS, (
        "an empty drain left its tenant registered — the sweep will keep opening "
        "an SDK for a tenant with no work, forever")

    # ⛔ AND A REQUEST THAT ARRIVED DURING THE DRAIN PINS IT: the generation
    # guard is what stops a row an accept just wrote from being stranded.
    key2 = ha._capture_intake_note_tenant(_org(), None)
    generation = ha._CAPTURE_INTAKE_GENERATION[key2]
    ha._capture_intake_note_tenant(_org(), None)  # a capture arrived
    ha._capture_intake_forget_tenant(key2, generation)
    assert key2 in ha._CAPTURE_INTAKE_TENANTS, (
        "the eviction ignored a request that arrived during the drain — its row "
        "would strand until the tenant captured again")


def test_the_rollback_seam_does_not_register_tenants(
    monkeypatch: pytest.MonkeyPatch, intake,
) -> None:
    """⛔ #14707 round 7 P2 — the rollback seam must not grow the sweep registry.

    On `TORTOISE_CAPTURE_INTAKE=0` nothing drains and nothing evicts: `_lifespan`
    arms the sweep only when the flag is on, and `_capture_intake_forget_tenant`
    runs only from a drain. An unconditional `_capture_intake_note_tenant` on the
    request path therefore grew `_CAPTURE_INTAKE_TENANTS` (a full org dict per
    key) with every tenant the process had EVER served — the same defect the
    enabled path already fixed.
    """
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_TENANTS", {})
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_GENERATION", {})
    _saturated(monkeypatch)
    monkeypatch.setenv("TORTOISE_CAPTURE_INTAKE", "0")
    with pytest.raises(ha.HTTPException):
        asyncio.run(ha.capture_session(_body(1), None, _org()))
    assert ha._CAPTURE_INTAKE_TENANTS == {}, (
        "the disabled intake registered a tenant — nothing will ever drain or "
        "evict it, so the registry grows with every tenant ever served")


def test_unresolved_graph_bound_credential_does_not_poison_intake_tenants(
    monkeypatch: pytest.MonkeyPatch, intake,
) -> None:
    """#17372 — an unresolved graph-bound credential must not register <org>:None."""
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_TENANTS", {})
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_GENERATION", {})

    bound_unresolved = {
        "org_id": "org_bound",
        "graph_id": "g_bound",
        "graph_namespace": None,
        "tier": "pro",
        "max_points": 50000,
    }
    assert ha._capture_intake_note_tenant(bound_unresolved, None) == ""
    assert ha._CAPTURE_INTAKE_TENANTS == {}
    assert ha._CAPTURE_INTAKE_GENERATION == {}

    # Request path: the `intake` fixture stubs `_capture_session_impl` to stop at
    # entry gates; even when the request enters `capture_session`, it must NOT
    # insert "org_bound:None" into `_CAPTURE_INTAKE_TENANTS`. The real
    # `_data_sdk` path fails closed with 403 GRAPH_NOT_FOUND.
    with pytest.raises(ha._CaptureEntryGatesSatisfied):
        asyncio.run(ha.capture_session(_body(1), None, bound_unresolved))
    assert ha._CAPTURE_INTAKE_TENANTS == {}
    with pytest.raises(ha.HTTPException) as exc_info:
        ha._data_sdk(bound_unresolved)
    assert exc_info.value.status_code == 403
    assert exc_info.value.detail["error_code"] == "GRAPH_NOT_FOUND"
    assert ha._CAPTURE_INTAKE_TENANTS == {}

    # Legacy org-wide dict (graph_id=None) with graph=None still registers.
    wide_org = _org()
    wide_org["org_id"] = "org_wide"
    wide_key = ha._capture_intake_note_tenant(wide_org, None)
    assert wide_key == "org_wide:None"
    assert wide_key in ha._CAPTURE_INTAKE_TENANTS


def test_the_recovered_tenant_capture_opens_the_graph_its_row_lives_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """⛔ #14707 round 7 P1 — claim, capture and settle must address ONE graph.

    The enrolment pass synthesises `{org_id, _intake_graph_name: graph}` because
    a background drain has no credential to resolve tenancy against. Every
    drain-side STORE helper opens that graph (`_capture_intake_open_sdk`), but
    the CAPTURE went through `_data_sdk`, whose org-wide arm falls to
    `namespace=org_id` — a DIFFERENT graph for any graph-bound key or promoted
    default. The drain then claimed an item in `{graph}`, wrote the memory into
    `org_{id}`, and deleted the row from the graph that never saw it.
    """
    opened: list[dict] = []

    class _FakeSDK:
        def _get_proj(self):
            class _G:
                @staticmethod
                def query(*_a, **_k):
                    class _R:
                        result_set = ((0, None, None, None),)
                    return _R()

            class _P:
                g = _G()
            return _P()

    def _make(**kw):
        opened.append(kw)
        return _FakeSDK()

    monkeypatch.setattr(ha, "_make_sdk", _make)

    async def _passthru(fn, *, op=None, timeout=None):
        return fn()

    monkeypatch.setattr(ha, "_graph_offload", _passthru)

    recovered = {"org_id": "org_1", ha._INTAKE_GRAPH_NAME_KEY: "org_1_g7"}
    asyncio.run(ha._capture_session_probe_off_loop(recovered, "s1"))
    assert opened and opened[-1] == {"graph_name": "org_1_g7"}, (
        f"the recovered tenant's capture opened {opened!r} — not the graph its intake row "
        "lives in, so the turn is written to another tenant's memory and the row "
        "is then deleted from the graph that never saw it")


# ── the enrol sweep's tenancy (#14707 review P1/P2) ────────────────────────

def test_the_enrol_pass_keeps_a_real_tenant_and_recovers_the_graph_ids(
    monkeypatch: pytest.MonkeyPatch, tmp_path,
) -> None:
    """⛔ #14707 review P1 — the 60 s enrol pass used to OVERWRITE the registry.

    It called `_capture_intake_note_tenant({"org_id": ..., "_intake_graph_name":
    graph}, graph)` for every tenant with a staged body older than the 600 s
    grace, replacing `_CAPTURE_INTAKE_TENANTS[key]`'s REAL request org dict with
    that credential-less synthetic one — and for a post-restart tenant the
    synthetic dict was the only registration it ever got. Every drain then ran
    `_capture_session_impl` with a dict that:
      * carried no `graph_id`, so `_graph_recording_override` read the DEFAULT
        graph's `session_recording` override instead of the custom graph's;
      * carried no `graph_namespace`/`graph_id`, so `_capture_session_key`
        resolved `org_{id}` instead of the graph the row lives in;
      * carried no resolved record tenant, so `_capture_intake_open_sdk`'s
        `_make_sdk` left every hosted write refused `no_tenant`.
    All three are fixed by the envelope carrying the accepting request's own
    resolved graph ids and by the sweep never replacing a live request dict.
    """
    import os

    root = tmp_path / "staging"
    graph_bound = "org_3_g_0123456789abcdef"
    staged = [
        # a tenant this process has ALREADY served (a real request org dict)
        ("org_1", "org_1_g_1111111111111111",
         "ci_0000000000011_aaaaaaaaaaaa",
         {"graph_id": "g_1111111111111111"}),
        # a post-restart org-wide tenant (no request in this process)
        ("org_2", "org_2", "ci_0000000000022_bbbbbbbbbbbb",
         {"default_graph_id": "g_2222222222222222"}),
        # a post-restart graph-bound tenant
        ("org_3", graph_bound, "ci_0000000000033_cccccccccccc",
         {"graph_id": "g_0123456789abcdef"}),
    ]
    for org_id, graph, item_id, ids in staged:
        path, _sha = ci.stage_body(
            str(root), item_id=item_id, org_id=org_id, graph=graph,
            session_id="s1", enqueued_at=1000.0,
            payload={"conversation": [{"role": "user", "content": "hi"}]},
            **ids)
        os.utime(path, (1000.0, 1000.0))

    written: dict[str, list[dict]] = {}

    class _Proj:
        def __init__(self, name):
            self.name = name

    class _Store:
        def __init__(self, proj):
            self.graph = proj.name
            written.setdefault(self.graph, [])

        def item_ids(self):
            return {str(r["item_id"]) for r in written[self.graph]}

        def put_row(self, row):
            written[self.graph].append(row)

    class _FakeSDK:
        def __init__(self, name):
            self._name = name

        def _get_proj(self):
            return _Proj(self._name)

        def close(self):
            pass

    monkeypatch.setattr(ha, "_make_sdk", lambda **kw: _FakeSDK(kw.get("graph_name")))
    monkeypatch.setattr(ha, "_graph_query_seam", lambda proj: proj)
    monkeypatch.setattr(ha, "_GraphIntakeStore", _Store)
    monkeypatch.setattr(ha, "_capture_intake_stage_root", lambda: str(root))
    counters = ci.IntakeCounters()
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_COUNTERS", counters)
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_TENANTS", {})
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_GENERATION", {})

    real_org = {"org_id": "org_1", "graph_id": "g_1111111111111111",
                "graph_namespace": "org_1_g_1111111111111111",
                "legacy_full_access": True}
    key1 = "org_1:org_1_g_1111111111111111"
    ha._CAPTURE_INTAKE_TENANTS[key1] = (real_org, "org_1_g_1111111111111111")

    total = ha._capture_intake_enrol_sync()
    assert total == 3, f"expected three re-enrolled rows, wrote {total}"

    # 1. the real request dict was NOT replaced by a synthetic one.
    kept_org, kept_graph = ha._CAPTURE_INTAKE_TENANTS[key1]
    assert kept_org is real_org and kept_graph == "org_1_g_1111111111111111", (
        "the enrol pass overwrote the live request org dict — the drain now "
        "runs without the credential-derived tenancy the request resolved")

    # 2. the post-restart org-wide tenant carries its default graph id.
    wide_org, _ = ha._CAPTURE_INTAKE_TENANTS["org_2:org_2"]
    assert wide_org["org_id"] == "org_2"
    assert wide_org["default_graph_id"] == "g_2222222222222222", (
        "the recovered org-wide tenant lost its record tenant — every hosted "
        "write from the drain is refused `no_tenant`")
    assert wide_org["graph_namespace"] == "org_2"

    # 3. the post-restart graph-bound tenant carries its graph id.
    bound_org, _ = ha._CAPTURE_INTAKE_TENANTS[f"org_3:{graph_bound}"]
    assert bound_org["graph_id"] == "g_0123456789abcdef", (
        "the recovered graph-bound tenant lost its graph id — the recording "
        "override and the same-session key both fall back to the org default")
    assert bound_org["graph_namespace"] == graph_bound
    assert bound_org[ha._INTAKE_GRAPH_NAME_KEY] == graph_bound

    # 4. the pass is idempotent: a second pass re-hashes and re-PUTs NOTHING and
    #    does not inflate `/health.intake.enrolled`.
    assert counters.enrolled == 3
    assert ha._capture_intake_enrol_sync() == 0, (
        "a second enrol pass over the same bodies re-enrolled them — the "
        "budget/existence check (#14707 review P2) is not skipping indexed rows")
    assert counters.enrolled == 3, (
        "already-indexed bodies were counted as recoveries on a later pass — "
        "the enrolled counter is a phantom")
    assert all(len(rows) == 1 for rows in written.values())


def test_the_recovered_tenant_binds_the_same_record_tenant_and_graph(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """⛔ #14707 review P1 — the recovered tenant's drain must land on the SAME
    tenancy the accepting request resolved.

    Three product promises, one dict:
      * `_capture_session_key` must put a drained capture in the same
        same-session bucket as a live request for that graph (#3129);
      * `record_tenant_for` must answer the request's own (org_id, graph_id), so
        `_capture_intake_open_sdk` binds a record tenant and the accepted turn
        reaches the Postgres system of record (STORAGE-ARCHITECTURE §2.0);
      * `graph_id` must be present because `_graph_recording_override` keys on
        it — a per-graph recording-off override must not be bypassed on a drain.
    """
    import tortoise.supabase_control as supabase_control
    from tortoise.record_writer import record_tenant_for

    monkeypatch.setattr(supabase_control, "is_supabase_enabled", lambda: True)
    # #14712: the recovered-tenant bind happens only when the record is ARMED;
    # arm it for this test (shape-only DSN — no connect is made here).
    monkeypatch.setenv("TORTOISE_RECORD_DSN",
                       "postgresql://tortoise_record_app:pw@db.example.test:5432/record")

    graph_id = "g_0123456789abcdef"
    graph = f"org_1_{graph_id}"
    request_org = {"org_id": "org_1", "graph_id": graph_id,
                   "graph_namespace": graph}
    recovered = ha._capture_intake_recovered_org(
        "org_1", graph, {"graph_id": graph_id})

    assert ha._capture_session_key(recovered, "s1") == \
        ha._capture_session_key(request_org, "s1"), (
            "the recovered tenant keys the same-session 409 on a different "
            "graph than the live request (#3129 window reopened)")
    assert recovered.get("graph_id") == graph_id, (
        "_graph_recording_override keys on graph_id — without it a per-graph "
        "recording-off override is bypassed on a drain")
    assert record_tenant_for(recovered, control_plane_ids=True) == \
        record_tenant_for(request_org, control_plane_ids=True) == \
        ("org_1", graph_id)

    class _FakeSDK:
        _record_tenant = None

        def _bind_record_tenant(self, org_id, gid):
            self._record_tenant = (org_id, gid)

        def close(self):
            pass

    opened: list[dict] = []

    def _make(**kw):
        opened.append(kw)
        return _FakeSDK()

    monkeypatch.setattr(ha, "_make_sdk", _make)
    sdk = ha._capture_intake_open_sdk(recovered)
    assert opened == [{"graph_name": graph}]
    assert sdk._record_tenant == ("org_1", graph_id), (
        "the recovered-tenant SDK carries no record tenant — every hosted "
        "write from the drain is refused `no_tenant` and the turn never "
        "reaches the record")

    # The org-wide shape names the default graph's id the same way.
    wide_req = {"org_id": "org_2", "default_graph_id": "g_2222222222222222"}
    wide = ha._capture_intake_recovered_org(
        "org_2", "org_2", {"default_graph_id": "g_2222222222222222"})
    assert ha._capture_session_key(wide, "s1") == \
        ha._capture_session_key(wide_req, "s1")
    assert record_tenant_for(wide, control_plane_ids=True) == \
        ("org_2", "g_2222222222222222")


# ── #16806: a recovered tenant's limits come from the ONE resolver ──────────

def test_recovered_tenant_drain_resolves_current_limits_and_passes_gate(
    monkeypatch: pytest.MonkeyPatch, intake,
) -> None:
    """#16806: a recovered drain resolves its REAL limits before claiming.

    The recovered dict carries tenancy but no `tier`/`max_points`, so after
    #10133 the capture door's fail-closed presence gate refuses every drained
    item with 500. The drain must resolve the limits off-loop from the ONE
    resolver, pass the real gate, and refresh them on a later drain (a tenant
    upgraded while its rows waited sees its current limits, not a stale cache).
    """
    from tortoise import quota

    _saturated(monkeypatch)
    asyncio.run(ha.capture_session(_body(1), None, _org()))
    assert len(intake.rows(state="queued")) == 1

    resolved_calls: list[str] = []
    paid = {"org_id": "org_1", "tier": "pro", "max_users": 10,
            "max_graphs": 10, "max_points": 250000, "max_api_keys": 5,
            "max_sessions": None, "max_graph_storage_mb": 102}

    async def _resolve(org_id):
        resolved_calls.append(org_id)
        return dict(paid)

    monkeypatch.setattr(ha, "_resolve_org_limits_off_loop", _resolve)

    seen: list[dict] = []

    async def _impl(body, request, org, slot=None, state=None,
                    deferred_resume=False, gate_only=False,
                    ingest_charged=False):
        if not deferred_resume:
            return {}  # the door's gate-only preflight / direct request path
        # the REAL #10133 gate: missing max_points would raise QuotaCheckError
        quota.enforce_capture_limits(org)
        seen.append(dict(org))
        return {}

    monkeypatch.setattr(ha, "_capture_session_impl", _impl)
    monkeypatch.setattr(ha, "_reserve_capture_slot", lambda _k=None: _Slot())

    tenancy = {"graph_id": "g_id_1", "default_graph_id": "g_id_2"}
    recovered = ha._capture_intake_recovered_org("org_1", "g_1", tenancy)

    asyncio.run(ha._capture_intake_drain(recovered, None, "org_1:None"))

    assert resolved_calls == ["org_1"]
    assert seen and seen[0]["tier"] == "pro"
    assert seen[0]["max_points"] == 250000, (
        "the drain ran with no/real max_points — #10133 would fail closed or "
        "the points gate would bind on the wrong cap")
    # The limits rebuild must never touch the tenancy keys the accepting
    # request resolved — losing them silently drops the record binding and
    # the same-session key.
    assert recovered["graph_id"] == "g_id_1"
    assert recovered["default_graph_id"] == "g_id_2"
    assert recovered["graph_namespace"] == "g_1"
    assert recovered[ha._INTAKE_GRAPH_NAME_KEY] == "g_1"
    assert recovered[ha._INTAKE_RECOVERED_KEY]
    assert intake.rows() == []

    # A second drain refreshes the limits: a tenant upgraded while rows waited
    # sees the current tier/cap, never a stale cached one.
    _saturated(monkeypatch)
    asyncio.run(ha.capture_session(_body(2), None, _org()))
    monkeypatch.setattr(ha, "_reserve_capture_slot", lambda _k=None: _Slot())
    team = {**paid, "tier": "team", "max_points": 615000}
    monkeypatch.setattr(ha, "_resolve_org_limits_off_loop",
                        lambda org_id: _resolved(org_id, team, resolved_calls))
    asyncio.run(ha._capture_intake_drain(recovered, None, "org_1:None"))
    assert resolved_calls == ["org_1", "org_1"]
    assert seen[-1]["tier"] == "team" and seen[-1]["max_points"] == 615000

    # A third drain covers a DOWNGRADE: the resolver omits
    # `max_graph_storage_mb` for a free tier (_arm_graph_storage leaves it
    # unarmed), so the paid cap must not survive on the reused dict, and the
    # tenancy keys must stay intact.
    _saturated(monkeypatch)
    asyncio.run(ha.capture_session(_body(3), None, _org()))
    monkeypatch.setattr(ha, "_reserve_capture_slot", lambda _k=None: _Slot())
    free = {k: v for k, v in paid.items() if k != "max_graph_storage_mb"} | {
        "tier": "free", "max_points": 10000}
    monkeypatch.setattr(ha, "_resolve_org_limits_off_loop",
                        lambda org_id: _resolved(org_id, free, resolved_calls))
    asyncio.run(ha._capture_intake_drain(recovered, None, "org_1:None"))
    assert resolved_calls == ["org_1", "org_1", "org_1"]
    assert "max_graph_storage_mb" not in recovered, (
        "a paid-tier storage cap must not survive a downgrade onto free")
    assert recovered["graph_id"] == "g_id_1"
    assert recovered["default_graph_id"] == "g_id_2"
    assert recovered["graph_namespace"] == "g_1"
    assert seen[-1]["tier"] == "free" and seen[-1]["max_points"] == 10000

    # A present-None max_points is the tier's EXPLICIT unlimited (#683), not an
    # unreadable value: the fill must accept it and preserve the None so the
    # capture door sees the same unlimited contract.
    _saturated(monkeypatch)
    asyncio.run(ha.capture_session(_body(4), None, _org()))
    monkeypatch.setattr(ha, "_reserve_capture_slot", lambda _k=None: _Slot())
    team_unlimited = {**paid, "tier": "team", "max_points": None}
    monkeypatch.setattr(ha, "_resolve_org_limits_off_loop",
                        lambda org_id: _resolved(org_id, team_unlimited,
                                                 resolved_calls))
    asyncio.run(ha._capture_intake_drain(recovered, None, "org_1:None"))
    assert resolved_calls == ["org_1", "org_1", "org_1", "org_1"]
    assert seen[-1]["tier"] == "team" and seen[-1]["max_points"] is None
    assert "max_points" in recovered and recovered["max_points"] is None, (
        "present-None is explicit unlimited and must survive the fill as None")


async def _resolved(org_id, limits, calls):
    calls.append(org_id)
    return dict(limits)


@pytest.mark.parametrize("exc", [
    "org_not_found",
    "resolver_fault",
    "missing_max_points",
    "unreadable_max_points",
    "non_dict_answer",
    "no_org_id",
])
def test_recovered_tenant_drain_fails_closed_when_limits_unresolvable(
    monkeypatch: pytest.MonkeyPatch, intake, exc,
) -> None:
    """#16806: no resolvable limits is a FAIL-CLOSED tenant fault, never a
    free-tier fallback: nothing is claimed, no attempt charged, no capture."""
    from tortoise import quota

    _saturated(monkeypatch)
    asyncio.run(ha.capture_session(_body(1), None, _org()))
    assert len(intake.rows(state="queued")) == 1

    resolved_calls: list[str] = []

    async def _answer(org_id):
        resolved_calls.append(org_id)
        if exc == "org_not_found":
            raise quota.OrgNotFoundError(f"Team {org_id!r} not found")
        if exc == "resolver_fault":
            raise RuntimeError("control-plane read failed")
        if exc == "missing_max_points":
            return {"org_id": org_id, "tier": "free"}
        if exc == "unreadable_max_points":
            # present but not a number: the door's own validator would 500 on
            # it, so the fill must refuse BEFORE claiming (no attempt charged).
            return {"org_id": org_id, "tier": "pro", "max_points": "abc"}
        if exc == "non_dict_answer":
            # carries the key but is NOT a dict: exercises the isinstance arm
            return ["max_points", "tier"]
        return {"org_id": org_id, "tier": "pro", "max_points": 250000}

    monkeypatch.setattr(ha, "_resolve_org_limits_off_loop", _answer)
    reached: list[str] = []

    async def _impl(body, request, org, slot=None, state=None,
                    deferred_resume=False, gate_only=False,
                    ingest_charged=False):
        if deferred_resume:
            reached.append(body.session_id)
        return {}

    monkeypatch.setattr(ha, "_capture_session_impl", _impl)
    monkeypatch.setattr(ha, "_reserve_capture_slot", lambda _k=None: _Slot())

    if exc == "no_org_id":
        # A marked recovered dict with no org_id cannot be resolved at all.
        recovered = {ha._INTAKE_RECOVERED_KEY: True}
    else:
        recovered = ha._capture_intake_recovered_org("org_1", None, {})
    asyncio.run(ha._capture_intake_drain(recovered, None, "org_1:None"))

    assert reached == [], "an unresolvable tenant must never reach capture"
    if exc == "no_org_id":
        assert resolved_calls == [], "no resolver read without an org_id"
    rows = intake.rows(state="queued")
    assert len(rows) == 1 and rows[0].attempts == 0, (
        "the queued item must stay queued with no attempt charged")


def test_a_registered_real_tenant_is_not_overwritten_or_resolved(
    monkeypatch: pytest.MonkeyPatch, intake,
) -> None:
    """#16806: the recovery marker belongs to SYNTHESISED dicts only.

    A real request org dict was already resolved by the auth layer; the enrol
    pass's `keep_existing=True` leaves it registered, and its drain must not
    pay an extra control-plane resolve, overwrite its limits, or stamp the
    recovery marker onto it.
    """
    real_org = {"org_id": "org_1", "tier": "pro", "max_points": 250000,
                "legacy_full_access": True}
    key = "org_1:None"
    ha._capture_intake_note_tenant(real_org, None)
    ha._capture_intake_note_tenant(
        ha._capture_intake_recovered_org("org_1", None, {}), None,
        keep_existing=True)
    calls: list[str] = []

    async def _resolve(org_id):
        calls.append(org_id)
        raise AssertionError("a real request org dict must not be re-resolved")

    monkeypatch.setattr(ha, "_resolve_org_limits_off_loop", _resolve)
    asyncio.run(ha._capture_intake_drain(real_org, None, key))

    assert calls == []
    assert real_org["tier"] == "pro" and real_org["max_points"] == 250000
    assert ha._INTAKE_RECOVERED_KEY not in real_org, (
        "the limits fill must never stamp the recovery marker onto a real org")
