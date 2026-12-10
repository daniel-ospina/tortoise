"""#14700 — a `409` is its OWN class on the capture client: labelled, kept, visible.

THE DEFECT THIS PINS
--------------------
`POST /v1/sessions` answers TWO refusals that clear by waiting, and the client
folded them into ONE anonymous outcome. `~/.tortoise/capture-retry.log`
(2026-11-25), the measurement the issue starts from:

    20:58:25Z [reflect-hook] capture retry STARTED (attempt 2/4, last: HTTP 429 code=capture_capacity_saturated retry_after=30s)
    21:29:44Z [reflect-hook] capture retry STARTED (attempt 2/4, last: HTTP 409 retry_after=30s)

The `429` names its cause; the `409` carries a status and a wait and NOTHING
else — no `code`, no message — so the two failure modes are indistinguishable at
the client. On this repo's drain the same fold showed up as one number:
`spool drain: filed 0, deferred N`, identical for a full box and for a session
two producers were racing.

WHAT IS PINNED (each row a MUTATION TARGET)
-------------------------------------------
1. `conflict_refusal` names a `409` by the SERVER's category when it sent one
   (`capture_session_in_flight`, #14704) and by the observed class
   (`capture_state_conflict`) when it did not — `code` is NEVER absent, so the
   unlabelled line above cannot be produced again;
2. a `409` is NOT a capacity refusal and does NOT stop the pass the way one does
   (`capacity_refusal` answers `None`, `capacity_stopped` stays `False`, and the
   entries behind it still file) — while the 429 row proves the capacity path is
   untouched;
3. the retry POLICY is unchanged (`capture_outcome(409) == "retryable"`,
   `may_keep_entry(409)` true): the bytes stay in the spool on their backoff
   clock, because a 409 clears itself when the racing writer finishes (#3713,
   #3129, and #14704's recorded conclusion);
4. the refusal that NO WAIT CLEARS is DURABLE and labelled — `status.json` carries
   the status, the code and the server's bytes, and the health line reads
   `capture: BLOCKED (1 queued, 409 capture state conflict)`. The in-flight race
   is labelled on every line and on the entry's `attempts`, and is deliberately
   NOT a box state (it clears itself; promoting it would make `tortoise doctor`
   exit 1 on a healthy box, on the ~35% of sessions that race);
5. every refusal STATUS has a code and every retry/refusal line renders through
   one `code=`-bearing formatter, so "unlabelled" is unreachable by construction.
"""
from __future__ import annotations

import pytest

from tortoise.capture_receipts import capture_outcome, may_keep_entry
from tortoise.capture_spool import (
    CAPTURE_CAPACITY_CODE,
    CAPTURE_IN_FLIGHT_CODE,
    CAPTURE_STATE_CONFLICT_CODE,
    DRAIN_CAPACITY_YIELDS,
    PostOutcome,
    Snapshot,
    capacity_refusal,
    capture_health_line,
    conflict_refusal,
    flush_spool,
    read_capture_status,
    read_spool_meta,
    refusal_code,
    refusal_label,
    write_spool_entry,
)

#: The typed body #14704 made the server send (`hosted_api._capture_session_in_flight_body`).
IN_FLIGHT_BODY = (
    '{"detail": {"code": "capture_session_in_flight",'
    ' "message": "a capture for this session_id is already in flight — retry shortly",'
    ' "retry_after": 30}}'
)
#: The route's OTHER 409 — the org policy. Its body is prose and carries no code.
POLICY_BODY = ('{"detail": "Session recording is disabled for this team/graph — '
               'enable recording to capture this session."}')
CAPACITY_BODY = ('{"detail": {"code": "capture_capacity_saturated",'
                 ' "message": "capture capacity saturated — too many captures in'
                 ' flight; retry shortly", "retry_after": 30}}')

TURNS = [
    {"role": "user", "content": "Ship it."},
    {"role": "assistant", "content": "Shipping."},
]


def _snapshot(session_id: str) -> Snapshot:
    return Snapshot(
        session_id=session_id,
        turns=list(TURNS),
        source="t.claude.jsonl",
        machine_id="m" * 64,
        harness="claude",
    )


class _Server:
    """A fake `/v1/sessions` that refuses ONE named session and files the rest.

    Per-session rather than global on purpose: the claim under test is that a
    conflict is about ONE session and must not stop the pass, which a global
    outcome cannot express.
    """

    def __init__(self, refused: str, outcome: PostOutcome):
        self.refused = refused
        self.outcome = outcome
        self.posts: list[str] = []

    def post(self, payload: dict) -> PostOutcome:
        sid = str(payload["session_id"])
        self.posts.append(sid)
        if sid == self.refused:
            return self.outcome
        return PostOutcome(ok=True, status=200, body={"session_id": sid})


# ── (1) The two 409s are DECIDABLE, and neither is the capacity class ──────


def test_the_typed_in_flight_409_is_named_by_the_servers_own_code():
    """MUTATION THAT REDS THIS: drop `conflict_refusal`, or fall back to the
    capacity code for any 409 → the refusal the issue measured becomes
    indistinguishable from #12992's saturation story again."""
    refusal = conflict_refusal(PostOutcome(ok=False, status=409, detail=IN_FLIGHT_BODY))
    assert refusal is not None
    assert refusal["status"] == 409
    assert refusal["code"] == CAPTURE_IN_FLIGHT_CODE == "capture_session_in_flight"
    assert refusal["retry_after"] == 30
    # ...and it is NOT the capacity refusal (the fold this issue removes).
    assert capacity_refusal(
        PostOutcome(ok=False, status=409, detail=IN_FLIGHT_BODY)) is None


def test_an_untyped_409_still_gets_a_code_of_its_own():
    """The policy conflict (recording disabled) has no `code` on the wire: that
    absence is the gap. MUTATION THAT REDS THIS: `code` becomes optional /
    `None` for a body the server did not type → the log line loses its label
    again on exactly the deployment that motivated the trigger-on-status rule."""
    refusal = conflict_refusal(PostOutcome(ok=False, status=409, detail=POLICY_BODY))
    assert refusal is not None
    assert refusal["code"] == CAPTURE_STATE_CONFLICT_CODE == "capture_state_conflict"
    # The server's bytes are kept for the operator — the client must not
    # prose-match them (#4614), so it carries them instead.
    assert "Session recording is disabled" in refusal["detail"]
    assert "retry_after" not in refusal
    assert capacity_refusal(
        PostOutcome(ok=False, status=409, detail=POLICY_BODY)) is None


def test_a_409_is_not_a_capacity_refusal_and_a_429_is_not_a_conflict():
    """The two classes never overlap, in either direction.

    MUTATION THAT REDS THIS: make `conflict_refusal` trigger on "not ok" (or let
    the capacity arm claim a 409) → one refusal is counted in two buckets, which
    is how the drain went back to reporting one cause for two faults."""
    capacity = PostOutcome(ok=False, status=429, detail=CAPACITY_BODY)
    assert capacity_refusal(capacity) is not None
    assert conflict_refusal(capacity) is None

    conflict = PostOutcome(ok=False, status=409, detail=IN_FLIGHT_BODY)
    assert conflict_refusal(conflict) is not None
    assert capacity_refusal(conflict) is None


def test_the_retry_policy_is_unchanged_by_the_naming():
    """#14704's recorded conclusion, pinned so a later "tidy" cannot reverse it:
    a 409 is still `retryable` and still KEPT. MUTATION THAT REDS THIS: classify
    a 409 as `permanent` (or `policy`-terminal) → the entry is quarantined for a
    race that clears in 30 s, the #3713/#7708 data-safety class."""
    assert capture_outcome(409) == "retryable"
    assert may_keep_entry(409, IN_FLIGHT_BODY) is True
    assert may_keep_entry(409, POLICY_BODY) is True


# ── (2) The drain: named, not charged like capacity, and it does not stop ──


def test_a_409_is_named_and_does_NOT_stop_the_pass_like_capacity_does(tmp_path):
    """One session conflicts; the next one files normally.

    MUTATION THAT REDS THIS: route the conflict through the capacity arm
    (`stopped = "capacity"` / `return`) → the entry behind it is never
    attempted, so one racing session stalls the whole backlog, which is the
    defect the capacity stop correctly avoids for a BOX condition but must not
    do for a per-SESSION one.
    """
    root = tmp_path / "spool"
    write_spool_entry(root, _snapshot("racing"))
    write_spool_entry(root, _snapshot("fine"))
    server = _Server("racing", PostOutcome(ok=False, status=409, detail=IN_FLIGHT_BODY))

    summary = flush_spool(root, server.post, now=1000.0)

    assert summary.conflict is not None
    assert summary.conflict["code"] == CAPTURE_IN_FLIGHT_CODE
    assert summary.conflict_refusals == 1
    assert summary.deferred == 1, "the conflicted entry keeps its deferral"
    assert summary.filed == 1, "a conflict must NOT stop the pass"
    assert summary.capacity_stopped is False
    assert summary.capacity is None
    # The bytes are still the spool's, and they are on the backoff clock —
    # `attempts` is charged because the refusal IS about this entry.
    meta = read_spool_meta(root, "racing")
    assert meta is not None and meta.get("filed_key") is None
    assert meta.get("attempts") == 1


def test_a_429_still_takes_the_capacity_path_and_charges_nothing(tmp_path):
    """The sibling row: the capacity arm is untouched. MUTATION THAT REDS THIS:
    make the capacity refusal a per-entry deferral (#14350's regression) →
    `attempts` is charged for a condition about the box and the head stops
    falling."""
    root = tmp_path / "spool"
    write_spool_entry(root, _snapshot("a"))
    write_spool_entry(root, _snapshot("b"))
    server = _Server("a", PostOutcome(ok=False, status=429, detail=CAPACITY_BODY))

    # The capacity arm YIELDS (honouring `retry_after`) before it gives up, so the
    # sleep is injected: this row is about the CLASSES, not about waiting 90 s.
    summary = flush_spool(root, server.post, now=1000.0, sleep=lambda _s: None)

    assert summary.capacity is not None
    assert summary.capacity["code"] == CAPTURE_CAPACITY_CODE
    assert summary.capacity_stopped is True, "a capacity refusal still ends the pass"
    assert summary.conflict is None and summary.conflict_refusals == 0
    # Every POST went to the SAME entry: the pass yields on the ceiling and never
    # reaches the second entry, which is the box-level behaviour a conflict must
    # NOT inherit.
    assert set(server.posts) == {"a"}
    assert summary.capacity_yields == DRAIN_CAPACITY_YIELDS, \
        "the documented yield budget is unchanged"
    meta = read_spool_meta(root, "a")
    assert meta is not None and meta.get("attempts") in (None, 0), \
        "a box-level refusal must not be charged to the entry"


# ── (3) The refusal is DURABLE and labelled on the box's own line ──────────


def test_the_in_flight_conflict_is_NOT_promoted_to_a_box_state(tmp_path):
    """A 409 is an ENTRY verdict — `_flush_one` charges it to `attempts`, unlike a
    capacity refusal — so a healthy box that merely raced another writer must not
    report `capture: BLOCKED` (and `tortoise doctor` maps `blocked` to a hard ❌,
    exit 1). Measured cost of getting this wrong: the race happens on ~35% of
    captured sessions (16 of 45 workers in one day, two producers installed on one
    box), so it would become the box's steady state.

    MUTATION THAT REDS THIS: record `summary.conflict` unconditionally (the
    pre-review shape) → the in-flight race becomes a standing BLOCKED.
    """
    root = tmp_path / "spool"
    write_spool_entry(root, _snapshot("racing"))
    summary = flush_spool(
        root,
        _Server("racing", PostOutcome(ok=False, status=409, detail=IN_FLIGHT_BODY)).post,
        now=1000.0,
    )
    # The refusal IS named on the summary and IS the pass's end state...
    assert summary.conflict is not None
    assert summary.conflict["code"] == CAPTURE_IN_FLIGHT_CODE
    assert summary.conflict_deferred == 1
    assert summary.conflict_record is None, "an in-flight race is not a box state"
    # ...and it is NOT the box's durable verdict: the entry's own `attempts` and
    # backoff clock carry it (both durable, both already there).
    record = read_capture_status(root)
    assert record is None or record.get("state") != "blocked", (
        "a self-clearing per-session race was written as the box's state")
    assert read_spool_meta(root, "racing").get("attempts") == 1
    assert "409" not in capture_health_line(root).line


def test_an_untyped_409_is_recorded_durably_under_its_own_class_name(tmp_path):
    """The class no wait clears IS a standing block, and it is the one #14700's
    requirement 4 is about: a 409 that keeps refusing must leave a record with its
    status, code and reason instead of a `deferred: 1` in a console line the firing
    hook discards.

    MUTATION THAT REDS THIS: record every 409 as the in-flight code (or skip the
    record for the whole class) → a box whose recording is switched off reports a
    healthy drain for ever, or tells the operator to wait for a slot that does not
    exist.
    """
    root = tmp_path / "spool"
    write_spool_entry(root, _snapshot("policy"))
    flush_spool(
        root,
        _Server("policy", PostOutcome(ok=False, status=409, detail=POLICY_BODY)).post,
        now=1000.0,
    )
    record = read_capture_status(root)
    assert record is not None, "a standing conflict must be DURABLE, not only a console line"
    assert record["state"] == "blocked"
    assert record["status"] == 409
    assert record["reason"] == CAPTURE_STATE_CONFLICT_CODE
    assert "Session recording is disabled" in record["detail"]
    line = capture_health_line(root)
    # The cause word is the CONFLICT's, never the capacity one.
    assert line.line == "capture: BLOCKED (1 queued, 409 capture state conflict)"
    assert "capacity" not in line.line


def test_a_conflict_a_concurrent_writer_RESOLVED_is_not_recorded_blocked(tmp_path):
    """The CONFLICT twin of `test_a_pass_that_RECOVERS_from_a_capacity_refusal_is_
    not_recorded_BLOCKED` (#14350): if the same content was filed by a peer while
    our POST was in flight, the conflict RESOLVED inside the pass and is not the
    box's end state. `summary.skipped` records that — and `conflict_record` must
    stay `None`, or the durable record describes a box that is fine.

    MUTATION THAT REDS THIS: set `conflict_record` where the refusal is SEEN
    instead of in the deferral write-back (i.e. key the record on
    `summary.conflict is not None`).
    """
    from tortoise.capture_spool import capture_key

    root = tmp_path / "spool"
    snap = _snapshot("raced")
    write_spool_entry(root, snap)

    def post(payload):  # the peer files the same content first, then we get a 409
        meta = read_spool_meta(root, "raced")
        meta["filed_key"] = capture_key("raced", snap.turns)
        from tortoise.capture_spool import _write_meta

        _write_meta(root, meta)
        return PostOutcome(ok=False, status=409, detail=POLICY_BODY)

    summary = flush_spool(root, post, now=1000.0)
    assert summary.conflict is not None and summary.skipped == 1
    assert summary.conflict_record is None, "a resolved conflict is not the pass's end state"
    assert summary.conflict_skipped == 1, "and the line must be able to SAY it was skipped"
    assert summary.conflict_deferred == 0
    assert summary.deferred == 0
    record = read_capture_status(root)
    assert record is None or record.get("state") != "blocked"


def test_a_mixed_pass_records_the_BOX_cause_not_the_entry_one(tmp_path):
    """One pass, two entries: a 409 and a 402. The shared `status.json` must carry
    the BOX cause (quota), which is the only one an operator can act on — the
    precedence both legs must implement (quota > capacity > conflict).

    MUTATION THAT REDS THIS: let the conflict arm overwrite the quota record (the
    Pi leg's pre-review shape) → the two legs disagree about one box, and the
    operator stops being told to buy points.
    """
    root = tmp_path / "spool"
    write_spool_entry(root, _snapshot("conflicted"))
    write_spool_entry(root, _snapshot("out-of-quota"))

    def post(payload):
        sid = payload["session_id"]
        if sid == "conflicted":
            # ⛔ the UNTYPED body on purpose: only a RECORDABLE conflict competes
            # with the quota arm, so the typed in-flight body would leave this row
            # green under a broken precedence (review finding — the row tested the
            # exclusion, not the chain).
            return PostOutcome(ok=False, status=409, detail=POLICY_BODY)
        return PostOutcome(ok=False, status=402, detail='{"detail": {"code": "quota_exceeded"}}')

    summary = flush_spool(root, post, now=1000.0)
    assert summary.conflict is not None and summary.quota is not None
    record = read_capture_status(root)
    assert record["reason"] == "quota_exceeded"
    assert record["status"] == 402


# ── (4) No refusal line can be unlabelled ─────────────────────────────────


@pytest.mark.parametrize(
    "status,detail,expected",
    [
        (None, "", "capture_no_response"),
        (409, IN_FLIGHT_BODY, CAPTURE_IN_FLIGHT_CODE),
        (409, POLICY_BODY, CAPTURE_STATE_CONFLICT_CODE),
        (429, CAPACITY_BODY, CAPTURE_CAPACITY_CODE),
        # The server's own category always wins over the status fallback: the
        # capture lane has a SECOND 429 and relabelling it would name a cause
        # the server never sent.
        (429, '{"detail": {"code": "ingest_rate_limited"}}', "ingest_rate_limited"),
        (402, "", "quota_exceeded"),
        (503, "HTTP 503", "capture_server_error"),
        (422, "bad payload", "capture_unprocessable"),
        (301, "", "capture_redirect"),
    ],
)
def test_every_refusal_line_carries_its_own_code(status, detail, expected):
    """MUTATION THAT REDS THIS: make the label optional (return `None`/`""` for
    a status with no server code) → #14700's measured unlabelled line comes
    back, which is the whole defect in one line."""
    assert refusal_code(status, detail) == expected
    rendered = refusal_label(status, detail)
    assert f"code={expected}" in rendered
    assert rendered.strip() != "" and "code=None" not in rendered


def test_a_huge_retry_after_is_total_and_does_not_raise():
    """Totality on the wait: a JSON integer too large for a float RAISES
    `OverflowError` out of `float()`, which would escape into the drain's
    per-entry loop. MUTATION THAT REDS THIS: drop the OverflowError guard in
    `_retry_after_seconds` → `conflict_refusal` raises on a hostile body."""
    body = '{"detail": {"code": "capture_session_in_flight", "retry_after": ' \
           + "9" * 400 + "}}"
    refusal = conflict_refusal(PostOutcome(ok=False, status=409, detail=body))
    assert refusal is not None and refusal["code"] == CAPTURE_IN_FLIGHT_CODE
    assert "retry_after" not in refusal
    assert "retry_after" not in refusal_label(409, body)


@pytest.mark.parametrize("status", [10 ** 400, 1e9 + 0.5, -(1e9 + 0.5),
                                     float("inf"), float("nan"), True, None])
def test_refusal_naming_is_total_on_every_status(status):
    """`refusal_code`/`refusal_label` are the guarantee that a retry line cannot be
    unlabelled, so they must absorb anything. MUTATION THAT REDS THIS: write the
    finite check as `not math.isfinite(status)` — that RAISES `OverflowError` on a
    huge int (measured on 3.12) and the caller prints `spool write failed: int too
    large to convert to float` instead of the retry line."""
    code = refusal_code(status, "")
    assert code == "capture_no_response" and code
    line = refusal_label(status, "")
    assert line == "no response code=capture_no_response"


# ── (5) The record is about the BOX, not the last entry the loop happened to see ──


def test_an_untyped_409_that_advertises_a_WAIT_is_NOT_a_box_state(tmp_path):
    """The class test must not key on the CODE alone. A `409` that carries an
    advertised wait (`retry_after`) is the in-flight race — on a pre-#14704 server
    it arrives with no `code`, so `conflict_refusal` names it
    `capture_state_conflict`, the same name the org policy gets. Keying the record
    on the code therefore promoted the race into `capture: BLOCKED` on any
    deployment that does not type the body, and `tortoise doctor` maps `blocked` to
    a non-zero exit.

    MUTATION THAT REDS THIS: gate the record on the code alone
    (`code != CAPTURE_IN_FLIGHT_CODE`) instead of `_is_recordable_conflict`.

    ⛔ The client reads the wait from the BODY here and from the `Retry-After`
    HEADER as well (`PostOutcome.retry_after_s`), so a pre-#14704 in-flight race is
    recognised and NOT recorded either — see the transport row above. What remains
    recorded is a `409` with neither a code nor a wait anywhere, which is
    indistinguishable from the policy refusal (the fail-closed direction).
    """
    body = '{"detail": {"retry_after": 30}}'
    root = tmp_path / "spool"
    write_spool_entry(root, _snapshot("legacy"))

    def post(payload):
        return PostOutcome(ok=False, status=409, detail=body)

    summary = flush_spool(root, post, now=1000.0)
    assert summary.conflict is not None
    assert summary.conflict["code"] == CAPTURE_STATE_CONFLICT_CODE
    assert summary.conflict["retry_after"] == 30, "the advertised wait IS the discriminator"
    assert summary.conflict_record is None
    record = read_capture_status(root)
    assert record is None or record.get("state") != "blocked"
    assert "409" not in capture_health_line(root).line


def test_the_TRANSPORT_carries_the_Retry_After_header_into_the_outcome(monkeypatch):
    """The real seam: `_session_post` must populate `PostOutcome.retry_after_s` from
    the response HEADER, because a pre-#14704 server puts the wait nowhere else.

    MUTATION THAT REDS THIS: drop the header read in `_session_post` (or the
    `retry_after_s=` it passes) → the outcome loses the wait, the refusal is named
    `capture_state_conflict` with no wait, and `_is_recordable_conflict` records the
    normal in-flight race as a standing `capture: BLOCKED`.
    """
    import email.message
    import io
    from urllib.error import HTTPError

    from tortoise import __main__ as cli
    from tortoise.capture_spool import _is_recordable_conflict

    headers = email.message.Message()
    headers["Retry-After"] = "30"
    err = HTTPError("https://api.example/v1/sessions", 409, "Conflict", headers,
                    io.BytesIO(b'{"detail": "a capture for this session_id is '
                               b'already in flight - retry shortly"}'))
    # `urlopen` is imported INSIDE `_session_post`, so the patched attribute must be
    # the one urllib.request resolves at call time.
    import urllib.request

    monkeypatch.setattr(urllib.request, "urlopen",
                        lambda *a, **k: (_ for _ in ()).throw(err))

    post = cli._session_post("tt_test_key", "https://api.example")
    outcome = post({"session_id": "legacy", "turns": []})

    assert outcome.ok is False and outcome.status == 409
    assert outcome.retry_after_s == 30.0, "the header wait must reach the outcome"
    refusal = conflict_refusal(outcome)
    assert refusal["retry_after"] == 30
    assert _is_recordable_conflict(refusal) is False


@pytest.mark.parametrize("raw,expected", [
    (None, None), ("", None), ("   ", None), ("30", 30.0), ("30 ", 30.0),
    ("0", 0.0), ("-5", None), ("nan", None), ("inf", None), ("1e400", None),
    ("Wed, 21 Oct 2015 07:28:00 GMT", None), (30, None), (["30"], None),
])
def test_the_header_parser_is_total(raw, expected):
    """`header_retry_after` runs inside the drain's per-entry path, so no shape may
    raise. MUTATION THAT REDS THIS: replace the `float` guard with a bare cast."""
    from tortoise.capture_spool import header_retry_after

    assert header_retry_after(raw) == expected


def test_a_pre_14704_in_flight_409_is_recognised_by_its_HEADER_wait(tmp_path):
    """A pre-#14704 server sends the wait in the `Retry-After` HEADER over a bare
    PROSE body, so its in-flight race has no `code` and no body `retry_after`. That
    is the NORMAL race on such a deployment — and before this row's fix it was
    recorded as a standing `capture: BLOCKED`, because the client read the body only.

    `PostOutcome.retry_after_s` carries the header, so the race is recognised
    WITHOUT prose-matching the sentence (#4614): the header is machine-readable.

    MUTATION THAT REDS THIS: drop the header fallback from `conflict_refusal` (or stop
    populating `retry_after_s` in `_session_post`) → the record says `blocked`.
    """
    root = tmp_path / "spool"
    write_spool_entry(root, _snapshot("legacy"))
    legacy = ('{"detail": "a capture for this session_id is already in flight — '
              'retry shortly"}')
    summary = flush_spool(
        root,
        lambda payload: PostOutcome(ok=False, status=409, detail=legacy,
                                    retry_after_s=30.0),
        now=1000.0,
    )
    assert summary.conflict is not None
    assert summary.conflict["retry_after"] == 30, "the HEADER wait reaches the refusal"
    assert summary.conflict_record is None, "the race is not a box state"
    record = read_capture_status(root)
    assert record is None or record.get("state") != "blocked"
    assert "409" not in capture_health_line(root).line


def test_a_typed_409_stripped_of_its_wait_is_still_excluded(tmp_path):
    """The code gate runs FIRST, so losing only the sibling `retry_after` does not
    turn a typed in-flight 409 into a standing block. Pinned because
    `_is_recordable_conflict`'s docstring says so (round-3 review corrected the
    residual list to match the code)."""
    root = tmp_path / "spool"
    write_spool_entry(root, _snapshot("typed"))
    body = ('{"detail": {"code": "capture_session_in_flight",'
            ' "message": "already in flight"}}')
    summary = flush_spool(
        root,
        lambda payload: PostOutcome(ok=False, status=409, detail=body),
        now=1000.0,
    )
    assert summary.conflict["code"] == CAPTURE_IN_FLIGHT_CODE
    assert summary.conflict_record is None


def test_a_standing_conflict_survives_a_pass_that_FILED_nothing(tmp_path):
    """The `attempted > 0` supersede arm is broader than "the next pass that files
    anything": a pass that merely ATTEMPTED an unrelated entry and was refused also
    lands there. Clearing a standing policy block on that evidence made `tortoise
    doctor` pass while recording was still switched off — newly reachable because a
    409 can now write `blocked` at all (round-3 review).

    ⛔ The construction is the shape the carry exists for: the conflicted entry is
    NOT re-attempted (it is not even in the spool any more), so no conflict reaches
    `_flush_one` and the `ok` arm is the ONLY thing that could run.

    MUTATION THAT REDS THIS: drop the `prior_is_conflict and summary.filed == 0`
    carry in `_record_capture_status`'s `ok` arm.
    """
    from tortoise.capture_spool import write_capture_status

    root = tmp_path / "spool"
    write_spool_entry(root, _snapshot("unrelated"))
    # A prior pass recorded the standing policy block.
    write_capture_status(root, {
        "version": 1,
        "state": "blocked",
        "reason": CAPTURE_STATE_CONFLICT_CODE,
        "status": 409,
        "updated_at": "2026-12-10T00:00:00.000Z",
    })

    def post(payload):
        return PostOutcome(ok=False, status=503, detail="upstream is down")

    summary = flush_spool(root, post, now=1000.0)
    assert summary.attempted == 1 and summary.filed == 0
    assert summary.conflict_record is None, "no conflict reached this pass at all"
    record = read_capture_status(root)
    assert record["state"] == "blocked", \
        "a standing policy block was erased by a pass that filed nothing"
    assert record["reason"] == CAPTURE_STATE_CONFLICT_CODE


def test_a_filed_capture_CLEARS_a_standing_conflict_block(tmp_path):
    """The other half of the carry: `summary.filed == 0` is load-bearing. A pass that
    DOES file proves the box is working, so the record must heal — otherwise a lifted
    policy leaves `capture: BLOCKED` standing forever.

    MUTATION THAT REDS THIS: drop the `and summary.filed == 0` half (write the carry
    unconditionally) → the block survives a successful filing.
    """
    from tortoise.capture_spool import write_capture_status

    root = tmp_path / "spool"
    write_spool_entry(root, _snapshot("files"))
    write_capture_status(root, {
        "version": 1,
        "state": "blocked",
        "reason": CAPTURE_STATE_CONFLICT_CODE,
        "status": 409,
        "updated_at": "2026-12-10T00:00:00.000Z",
    })

    summary = flush_spool(
        root,
        lambda payload: PostOutcome(ok=True, status=200,
                                    body={"session_id": payload["session_id"]}),
        now=1000.0,
    )
    assert summary.filed == 1
    assert read_capture_status(root)["state"] == "ok"


@pytest.mark.parametrize("wait,expected", [
    (30.0, " retry_after=30s"), (0, " retry_after=0s"), ("30", ""), (None, ""),
    (True, ""), (float("nan"), ""), (float("inf"), ""), (-1, ""),
    # The shape the ROW ABOVE (`_retry_after_seconds`) already parametrizes: a huge
    # int makes `float()` raise, and this renderer is the one that must not.
    (10 ** 400, ""), (-(10 ** 400), ""),
])
def test_the_renderable_wait_is_total(wait, expected):
    """`f"{wait:g}"` RAISES on a non-numeric value, which would turn the drain's
    refusal report into a traceback on a path contracted to exit 0 — and
    `PostOutcome.retry_after_s` is a dataclass field a caller-supplied `post` can put
    anything in. MUTATION THAT REDS THIS: use the argument directly (or drop
    `_renderable_wait`)."""
    assert refusal_label(409, "", wait) == "HTTP 409 code=capture_state_conflict" + expected


def test_the_drain_LINE_prints_a_HEADER_only_wait(tmp_path, monkeypatch):
    """The pre-#14704 shape — bare prose body, wait in the `Retry-After` header — must
    not render byte-identically to a recording-disabled policy block: that is "one
    label for two causes" surviving on exactly the deployment the fix targeted.

    MUTATION THAT REDS THIS: drop the third argument at the drain's `refusal_label`
    call site.
    """
    from tortoise import __main__ as cli

    root = tmp_path / "spool"
    write_spool_entry(root, _snapshot("legacy"))
    legacy = ('{"detail": "a capture for this session_id is already in flight — '
              'retry shortly"}')
    monkeypatch.setattr("tortoise.capture_spool.spool_dir", lambda *a, **k: root)
    monkeypatch.setattr("tortoise.__main__.spool_dir", lambda *a, **k: root,
                        raising=False)
    monkeypatch.setattr(
        cli, "_session_post",
        lambda api_key, api_url: (
            lambda payload: PostOutcome(ok=False, status=409, detail=legacy,
                                        retry_after_s=30.0)))
    monkeypatch.setattr(
        cli, "_resolve_config_path",
        lambda *a, **k: (None, {"api_key": "tt_cli"}, "tt_cli",
                         "https://api.premiselabs.co"))
    import contextlib
    import io

    buf = io.StringIO()
    with contextlib.redirect_stderr(buf):
        cli.main(["session", "drain"])
    err = buf.getvalue()
    assert "capture conflict (HTTP 409 code=capture_state_conflict retry_after=30s)" in err, err


def test_a_standing_block_under_an_UNKNOWN_conflict_code_is_carried(tmp_path):
    """The carry is a property of the CLASS, not a two-string allowlist: a 409's
    recorded `reason` is the server's own `detail.code` when it sent one, so a proxy or
    gateway conflict is recorded under a name this leg does not know — and an allowlist
    of the two canonical codes let the next filing-nothing pass erase that block (a
    false PASS, review round 7).

    MUTATION THAT REDS THIS: test `prior_reason in (…)` only (drop `status == 409`).
    """
    from tortoise.capture_spool import write_capture_status

    root = tmp_path / "spool"
    write_spool_entry(root, _snapshot("unrelated"))
    write_capture_status(root, {
        "version": 1,
        "state": "blocked",
        "reason": "proxy_conflict",
        "status": 409,
        "updated_at": "2026-12-10T00:00:00.000Z",
    })

    summary = flush_spool(
        root,
        lambda payload: PostOutcome(ok=False, status=503, detail="upstream is down"),
        now=1000.0,
    )
    assert summary.attempted == 1 and summary.filed == 0
    record = read_capture_status(root)
    assert record["state"] == "blocked", "a 409 block under an unknown code was erased"
    assert record["reason"] == "proxy_conflict"


def test_the_record_does_not_depend_on_queue_order(tmp_path):
    """A standing policy 409 is followed by an in-flight race in the SAME pass
    (reachable on a two-producer box: admission raises the typed in-flight 409
    before the policy arm). `summary.conflict` is last-wins, so a record derived
    from it would keep `capture_session_in_flight` and write NOTHING — losing the
    standing block. `conflict_record` is a separate slot, so the order cannot
    matter.

    MUTATION THAT REDS THIS: derive the record from `summary.conflict` (with a
    boolean beside it) instead of `conflict_record`.
    """
    root = tmp_path / "spool"
    write_spool_entry(root, _snapshot("policy"))
    write_spool_entry(root, _snapshot("racing"))

    def post(payload):
        sid = payload["session_id"]
        body = POLICY_BODY if sid == "policy" else IN_FLIGHT_BODY
        return PostOutcome(ok=False, status=409, detail=body)

    summary = flush_spool(root, post, now=1000.0)
    # The LAST conflict the loop saw is the in-flight one...
    assert summary.conflict["code"] == CAPTURE_IN_FLIGHT_CODE
    assert summary.conflict_refusals == 2 and summary.conflict_deferred == 2
    # ...and the RECORDED one is still the standing policy block.
    assert summary.conflict_record is not None
    assert summary.conflict_record["code"] == CAPTURE_STATE_CONFLICT_CODE
    record = read_capture_status(root)
    assert record["state"] == "blocked"
    assert record["reason"] == CAPTURE_STATE_CONFLICT_CODE


def test_the_conflict_counts_are_conflict_scoped_not_pass_wide(tmp_path):
    """One conflict a peer filed inside the POST window, plus one unrelated 503
    deferral. The pass-wide `deferred` is 1, so deriving `skipped` from it
    (`refusals - deferred`) reported "1 deferred" for a conflict that was never
    deferred and suppressed the skipped clause — in both legs.

    MUTATION THAT REDS THIS: print `conflict_refusals - summary.deferred` (or
    `summary.deferred`) instead of the conflict-scoped counters.
    """
    from tortoise.capture_spool import _write_meta, capture_key

    root = tmp_path / "spool"
    snap = _snapshot("raced")
    write_spool_entry(root, snap)
    write_spool_entry(root, _snapshot("flaky"))

    def post(payload):
        sid = payload["session_id"]
        if sid == "raced":
            meta = read_spool_meta(root, "raced")
            meta["filed_key"] = capture_key("raced", snap.turns)
            _write_meta(root, meta)
            return PostOutcome(ok=False, status=409, detail=POLICY_BODY)
        return PostOutcome(ok=False, status=503, detail="upstream is down")

    summary = flush_spool(root, post, now=1000.0)
    assert summary.conflict_refusals == 1
    assert summary.conflict_skipped == 1
    assert summary.conflict_deferred == 0
    assert summary.deferred == 1, "the 503's deferral is the pass total, not the conflict's"


# ── (6) The CLI LINES the manifest registers this file to guard ────────────
#
# `config/ci-surfaces.yml` registers this file on the `api` surface with the
# rationale that it pins the three operator-facing lines `#14700` added to
# `tortoise/__main__.py`:
#
#   * `spool drain: capture conflict (…)`      — `_cmd_session_drain`
#   * `capture deferred: … will retry (…)`     — `_cmd_session_capture`
#   * `a retry is waiting on the backoff window (last: …)` — `_cmd_sessions_import`
#
# An `api` match REPLACES the `core` fallback in `select()` (`ci-surfaces.yml`),
# so for a `__main__.py`-only diff THIS FILE is the only guard selected. Sections
# (1)–(4) all drive the MECHANISM (`capture_spool`) and never touch stderr, so
# before this section a PR deleting any of the three labels above ran green and
# the manifest asserted the contract was guarded.
#
# ⛔ These assert the RENDERED line, not the formatter: `refusal_label` has its
# own rows in (4). What is unguarded without them is that the CLI actually
# CALLS it — the difference between the label existing and the label being
# printed, which is the whole contract.


def _cli_spool(tmp_path, monkeypatch) -> object:
    """A throwaway spool, a consented capture gate, and a HOME-scoped identity.

    The identity half is not tidiness: `sessions import` resolves the upload host
    from the USER-GLOBAL config only (`~/.tortoise/credentials.json` or
    `TORTOISE_API_KEY`) — a repo-local `./.tortoise` never chooses it (#3660) —
    so without it the CLI returns before it ever reaches the refusal.
    """
    import json
    from pathlib import Path

    root = Path(tmp_path) / "spool"
    home = Path(tmp_path) / "home"
    (home / ".tortoise").mkdir(parents=True, exist_ok=True)
    (home / ".tortoise" / "credentials.json").write_text(
        json.dumps({"api_key": "tt_test_key", "api_url": "https://api.example"}),
        encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("TORTOISE_CAPTURE_SPOOL_DIR", str(root))
    monkeypatch.setenv("TORTOISE_CAPTURE", "1")
    return root


def test_the_drain_CLI_prints_the_conflict_label(tmp_path, monkeypatch, capsys):
    """MUTATION THAT REDS THIS: delete the `spool drain: capture conflict` line,
    or drop `({refusal_label(...)})` from it → the drain reports a 409 as an
    anonymous deferral again, which is the shape `#14700` measured."""
    from tortoise import __main__ as main

    root = _cli_spool(tmp_path, monkeypatch)
    write_spool_entry(root, _snapshot("racing"))
    server = _Server("racing", PostOutcome(ok=False, status=409, detail=IN_FLIGHT_BODY))
    monkeypatch.setattr(main, "_session_post", lambda api_key, api_url: server.post)

    assert main._cmd_session_drain("tt_test_key", "https://api.example") == 0

    err = capsys.readouterr().err
    line = next((ln for ln in err.splitlines()
                 if ln.startswith("spool drain: capture conflict")), None)
    assert line is not None, f"the conflict line never printed:\n{err}"
    assert "HTTP 409 code=capture_session_in_flight retry_after=30s" in line, line


def test_the_capture_CLI_prints_the_deferred_label(tmp_path, monkeypatch, capsys):
    """The hook-driven capture path prints the refusal's CODE, not a bare status.

    MUTATION THAT REDS THIS: print `capture deferred: … will retry` without
    `({refusal_label(...)})` — the exact unlabelled shape `#14700` measured
    (`HTTP 409 retry_after=30s` and no code)."""
    from tests._capture_504 import text_transcript
    from tortoise import __main__ as main

    _cli_spool(tmp_path, monkeypatch)
    transcript = text_transcript(tmp_path)
    monkeypatch.setattr(
        main, "_session_post",
        lambda api_key, api_url: (
            lambda payload: PostOutcome(ok=False, status=409, detail=IN_FLIGHT_BODY)))

    rc = main._cmd_session_capture(
        main.argparse.Namespace(file=str(transcript), harness="pi",
                                session_id="cap-14700", transcript_path=None,
                                model=None),
        "tt_test_key", "https://api.example")

    assert rc == 0, "a retryable 409 is a deferral, not a failure"
    err = capsys.readouterr().err
    line = next((ln for ln in err.splitlines()
                 if ln.startswith("capture deferred: session cap-14700")), None)
    assert line is not None, f"no deferred line for the refused capture:\n{err}"
    assert "HTTP 409 code=capture_session_in_flight retry_after=30s" in line, line


def test_the_import_CLI_prints_the_retry_label_inside_the_backoff_window(
        tmp_path, monkeypatch, capsys):
    """The third registered line: a re-import that refuses while the entry is
    still on its backoff clock names the cause instead of leaving the operator
    to guess whether a drain would help.

    Driven through the REAL two-step shape — a drain that arms the window, then
    an import that races it — because the window is `write_spool_entry`'s
    carried-forward field, not something this test may hand-write.

    MUTATION THAT REDS THIS: drop `(last: {refusal_label(...)})` from the
    sentence → the line reads as a generic "wait", which is what the issue
    measured."""
    import io
    import json
    import urllib.error

    from tortoise import __main__ as main

    root = _cli_spool(tmp_path, monkeypatch)
    # The `pi` SHAPE — `sessions import` parses the harness transcript itself
    # (unlike `session capture`, whose reader takes the `User:`/`Assistant:`
    # text form), so a plain-text transcript parses to zero turns here.
    transcript = tmp_path / "session.jsonl"
    transcript.write_text("\n".join(json.dumps({
        "type": "message",
        "message": {"role": "user" if i % 2 == 0 else "assistant",
                    "content": f"saved turn {i} with content"},
    }) for i in range(4)) + "\n", encoding="utf-8")
    args = main.argparse.Namespace(file=str(transcript), harness="pi",
                                   session_id="imp-14700", transcript_path=None,
                                   model=None)

    # 1. The real import call is what SPOOLS the entry (a 409 on `sessions
    #    import` is a deferral, not a loss); the first pass reports the generic
    #    "run a drain" advice, so its stderr is discarded.
    body = IN_FLIGHT_BODY.encode()
    monkeypatch.setattr(
        "urllib.request.urlopen",
        lambda req, timeout=None: (_ for _ in ()).throw(urllib.error.HTTPError(
            getattr(req, "full_url", "https://api.example/v1/sessions"), 409,
            "Conflict", {"Content-Type": "application/json"}, io.BytesIO(body))))
    monkeypatch.setenv("TORTOISE_TEST_MODE", "1")
    main._cmd_sessions_import(args)
    capsys.readouterr()

    # 2. A drain refuses it again — THIS is what arms `attempts` and
    #    `next_attempt_at_ms` (RETRY_BASE_SECONDS = 30 s).
    flush_spool(root, _Server(
        "imp-14700",
        PostOutcome(ok=False, status=409, detail=IN_FLIGHT_BODY)).post)
    assert (read_spool_meta(root, "imp-14700") or {}).get("attempts") == 1

    # 3. A re-import inside that window must say WHICH refusal it is and that a
    #    later drain will file it, rather than re-offering the same advice.
    main._cmd_sessions_import(args)

    err = capsys.readouterr().err
    line = next((ln for ln in err.splitlines()
                 if "a retry is waiting on the backoff window (last:" in ln), None)
    assert line is not None, f"the retry line never printed:\n{err}"
    assert "HTTP 409 code=capture_session_in_flight retry_after=30s" in line, line


def test_the_drain_CLI_names_the_RECORDABLE_conflict_on_a_mixed_pass(
        tmp_path, monkeypatch, capsys):
    """The rendered code must not depend on queue order either.

    `summary.conflict` is LAST-WINS, so a pass that sees a standing policy `409`
    and then an in-flight race prints whatever the loop saw last — here the
    benign race — while the durable `status.json` correctly says the standing
    block. The operator's next action differs between the two (wait for the
    racing writer vs reverse the recording policy), so the line must name the
    one the box is IN, not the one it happened to touch last. `conflict_record`
    is that slot; `test_the_record_does_not_depend_on_queue_order` pins the
    RECORD, and this row pins the LINE.

    MUTATION THAT REDS THIS: render `summary.conflict` alone (the pre-review
    shape) → the line says `capture_session_in_flight` on a pass whose
    `status.json` says `capture_state_conflict`.
    """
    from tortoise import __main__ as main

    root = _cli_spool(tmp_path, monkeypatch)
    write_spool_entry(root, _snapshot("policy"))
    write_spool_entry(root, _snapshot("racing"))

    def post(payload):
        body = POLICY_BODY if payload["session_id"] == "policy" else IN_FLIGHT_BODY
        return PostOutcome(ok=False, status=409, detail=body)

    monkeypatch.setattr(main, "_session_post", lambda api_key, api_url: post)

    assert main._cmd_session_drain("tt_test_key", "https://api.example") == 0

    err = capsys.readouterr().err
    line = next((ln for ln in err.splitlines()
                 if ln.startswith("spool drain: capture conflict")), None)
    assert line is not None, f"the conflict line never printed:\n{err}"
    assert "code=capture_state_conflict" in line, (
        "the line named the last-observed conflict, not the recordable one: " + line)
    assert CAPTURE_IN_FLIGHT_CODE not in line, line
    # ...and the durable verdict it must agree with says the same thing.
    assert (read_capture_status(root) or {}).get("reason") == CAPTURE_STATE_CONFLICT_CODE


def test_the_capture_deferred_LINE_prints_a_HEADER_only_wait(tmp_path, monkeypatch, capsys):
    """The second of the four renderer call sites: the hook-driven capture path must
    print a header-only wait too, or a pre-#14704 in-flight race reads exactly like a
    recording-disabled policy block on the line an operator sees first.

    MUTATION THAT REDS THIS: drop `outcome.retry_after_s` from the
    `refusal_label(...)` call in `_cmd_session_capture`.
    """
    from tests._capture_504 import text_transcript
    from tortoise import __main__ as main

    _cli_spool(tmp_path, monkeypatch)
    transcript = text_transcript(tmp_path)
    legacy = ('{"detail": "a capture for this session_id is already in flight — '
              'retry shortly"}')
    monkeypatch.setattr(
        main, "_session_post",
        lambda api_key, api_url: (
            lambda payload: PostOutcome(ok=False, status=409, detail=legacy,
                                        retry_after_s=30.0)))

    rc = main._cmd_session_capture(
        main.argparse.Namespace(file=str(transcript), harness="pi",
                                session_id="cap-14700h", transcript_path=None,
                                model=None),
        "tt_test_key", "https://api.example")

    assert rc == 0
    err = capsys.readouterr().err
    line = next((ln for ln in err.splitlines()
                 if ln.startswith("capture deferred: session cap-14700h")), None)
    assert line is not None, err
    assert "HTTP 409 code=capture_state_conflict retry_after=30s" in line, line


def test_the_backoff_window_LINE_prints_a_HEADER_only_wait(tmp_path, monkeypatch, capsys):
    """The fourth renderer call site, same construction as the row above but with
    the wait ONLY in the header (a pre-#14704 server).

    MUTATION THAT REDS THIS: drop the parsed wait from the `refusal_label(...)` call
    in `_cmd_sessions_import`.
    """
    import io
    import json
    import urllib.error

    from tortoise import __main__ as main

    root = _cli_spool(tmp_path, monkeypatch)
    transcript = tmp_path / "session-h.jsonl"
    transcript.write_text("\n".join(json.dumps({
        "type": "message",
        "message": {"role": "user" if i % 2 == 0 else "assistant",
                    "content": f"saved turn {i} with content"},
    }) for i in range(4)) + "\n", encoding="utf-8")
    args = main.argparse.Namespace(file=str(transcript), harness="pi",
                                   session_id="imp-14700h", transcript_path=None,
                                   model=None)

    legacy = ('{"detail": "a capture for this session_id is already in flight — '
              'retry shortly"}')
    monkeypatch.setattr(
        "urllib.request.urlopen",
        lambda req, timeout=None: (_ for _ in ()).throw(urllib.error.HTTPError(
            getattr(req, "full_url", "https://api.example/v1/sessions"), 409,
            "Conflict", {"Retry-After": "30"}, io.BytesIO(legacy.encode()))))
    monkeypatch.setenv("TORTOISE_TEST_MODE", "1")
    main._cmd_sessions_import(args)
    capsys.readouterr()

    # A drain refuses it again (header-only wait) — THAT arms the window.
    flush_spool(root, lambda payload: PostOutcome(
        ok=False, status=409, detail=legacy, retry_after_s=30.0))
    assert (read_spool_meta(root, "imp-14700h") or {}).get("attempts") == 1

    main._cmd_sessions_import(args)

    err = capsys.readouterr().err
    line = next((ln for ln in err.splitlines()
                 if "a retry is waiting on the backoff window (last:" in ln), None)
    assert line is not None, f"the retry line never printed:\n{err}"
    assert "HTTP 409 code=capture_state_conflict retry_after=30s" in line, line
