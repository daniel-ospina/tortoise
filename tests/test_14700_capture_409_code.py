"""#14700 — a `409` is NAMED, and only the policy arm stops being retried.

THE DEFECT THIS PINS
--------------------
`POST /v1/sessions` answers TWO different `409`s and only one of them clears by
waiting:

* the in-flight duplicate (`hosted_api._reserve_capture_slot`, #3129) — a
  concurrent writer on the same `session_id`, which `Retry-After: 30` answers;
* "Session recording is disabled for this team/graph" — an org POLICY a human
  reverses, which no retry clears.

Before #14700 neither body carried a `code`, so `capture_outcome` had to answer
from the STATUS alone — correct, and deliberately so (keying on server prose
would couple a client that ships independently to a wording). The consequence was
a conflation, measured at `~/.tortoise/capture-retry.log` 2026-11-25T21:29:44Z:

    capture retry STARTED (attempt 2/4, last: HTTP 409 retry_after=30s)

`retry_after=30s` is the CAPACITY cadence; no `code` names the class; the policy
refusal is charged four attempts and then dropped behind a label an operator
reads as "over quota". Give a policy `409` four backoffs and it loses the turn.

WHAT IS PINNED — one row per branch of the decision, each a mutation target
---------------------------------------------------------------------------
0. the SERVER types the policy arm, and the CLIENT constant is the server's —
   `{"code": "capture_recording_disabled", "message": <the same sentence>}`, with
   no `retry_after` (the wait that made this look like a capacity refusal);
1. the typed policy body is TERMINAL: recorded with its status AND its code, and
   KEPT on disk (#7708 — never unlinked), so the drop is visible, not silent, and
   `--retry-terminal` re-arms it;
2. the next pass does NOT re-POST it — terminal means terminal;
3. the CAPACITY `429` still takes the capacity path unchanged — nothing charged
   to the entry, the pass stops (the #14350 rule the split must not disturb);
4. the in-flight `409` is still retried, but under ITS OWN code, and the pass
   summary carries `code=` so the retry line can never be unlabelled again;
5. an UNLABELLED `409` (a server older than the typed body) stays retryable and
   is labelled `capture_state_conflict` — the client says it is inferring rather
   than guessing "policy" and stranding a live capture;
6. the status→CLASS table is UNCHANGED (`capture_outcome(409) == "retryable"`):
   the split lives in the code-decidable disposition, not in the class, because
   that table is parity-pinned to the Pi leg over the whole status space;
7. `refusal_code` is TOTAL — no status can produce an unlabelled retry — and the
   pass buckets every deferral, so `deferred N (code=…)` never renders bare;
8. the STANDING refusal survives an empty queue: terminalising the entry is what
   makes `queued == 0`, so a health line that reads an empty queue as "the block
   is over" would erase the only durable trace and print `capture: OK`;
9. the Pi leg reaches the SAME branches through the real extension (one shared
   `cap-spool`/`status.json`), including its own health-line guard.

Row 6 is the one that keeps this change honest: a fix that "separated the classes"
by making every `409` permanent in the table would have terminalised the in-flight
duplicate and lost the very captures #3129 protects.

⚠️ SCOPE NOTE. This file pins the TERMINAL half and the labelling; the sibling
`tests/test_14700_capture_409_conflict_label.py` (merged as #15765) pins the
broader conflict-naming machinery (`conflict_refusal`, the recordable-conflict
class, the drain conflict line). The two are one contract and must not drift:
`capture_state_conflict` is THAT file's name for an untyped `409`, and this file
reads it rather than inventing a second one.
"""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from tortoise.capture_receipts import capture_outcome
from tortoise.capture_spool import (
    CAPTURE_IN_FLIGHT_CODE,
    CAPTURE_RECORDING_DISABLED_CODE,
    CAPTURE_STATE_CONFLICT_CODE,
    PostOutcome,
    Snapshot,
    flush_spool,
    read_capture_status,
    read_discards,
    read_spool_meta,
    refusal_code,
    refusal_code_list,
    write_spool_entry,
)

REPO = Path(__file__).resolve().parent.parent

TURNS = [
    {"role": "user", "content": "Ship the capture spool."},
    {"role": "assistant", "content": "On it."},
]

#: The two bodies the server now emits, byte-faithful to `hosted_api`'s builders
#: (`_capture_recording_disabled_body` / `_capture_session_in_flight_body`).
POLICY_409_BODY = json.dumps({
    "code": CAPTURE_RECORDING_DISABLED_CODE,
    "message": ("Session recording is disabled for this team. Enable it in the "
                "dashboard (Memory sources > Agent sessions) or via "
                'tortoise_manage_sources(action="enable", '
                'source="agent_sessions") to capture sessions.'),
})
IN_FLIGHT_409_BODY = json.dumps({
    "code": CAPTURE_IN_FLIGHT_CODE,
    "message": "a capture for this session_id is already in flight — retry shortly",
    "retry_after": 30,
})
CAPACITY_429_BODY = json.dumps({
    "code": "capture_capacity_saturated",
    "message": "capture capacity saturated — too many captures in flight; retry shortly",
    "retry_after": 30,
})
#: What a pre-#14700 server answered for the policy arm: prose, no code.
LEGACY_POLICY_409_BODY = json.dumps({
    "detail": "Session recording is disabled for this team. Enable it in the dashboard.",
})


def _snapshot(session_id: str) -> Snapshot:
    return Snapshot(
        session_id=session_id,
        turns=list(TURNS),
        source="t.claude.jsonl",
        machine_id="m" * 64,
        harness="claude",
    )


def _refusing(status: int, body: str, posts: list[dict]):
    def post(payload: dict) -> PostOutcome:
        posts.append(dict(payload))
        return PostOutcome(ok=False, status=status, detail=body)
    return post


def test_a_policy_409_is_recorded_with_its_CODE_and_KEPT(tmp_path: Path) -> None:
    """The not-retried `409` is visible: status + code + reason, and never unlinked.

    MUTATION THAT REDS THIS: make `conflict_refusal` answer ``terminal=False`` for
    the policy code (the pre-fix state, where every `409` is retried on the
    capacity cadence) — then nothing is discarded, the entry is charged an
    attempt, and all four assertions below fail.
    """
    write_spool_entry(tmp_path, _snapshot("sess-409-policy"))
    posts: list[dict] = []
    summary = flush_spool(
        tmp_path, _refusing(409, POLICY_409_BODY, posts), now=1000.0)

    assert len(posts) == 1
    assert summary.deferred == 0, (
        "a policy 409 was deferred — it is not a transient refusal, and four "
        "backoffs on it is how the turn is lost (#14700)")
    assert summary.conflict is not None
    assert summary.conflict["code"] == CAPTURE_RECORDING_DISABLED_CODE
    assert summary.conflict["terminal"] is True

    [record] = summary.discarded
    assert record["session_id"] == "sess-409-policy"
    assert record["reason"] == "http_rejected"
    # status AND code AND the server's own sentence — the three things an
    # operator needs, and the difference between this and a silent drop.
    assert "HTTP 409" in record["detail"], record
    assert "code=capture_recording_disabled" in record["detail"], record
    assert "Session recording is disabled" in record["detail"], record

    # KEPT, terminal: the ledger line is on disk, the turn log is NOT unlinked,
    # and the marker is what `--retry-terminal` re-arms.
    meta = read_spool_meta(tmp_path, "sess-409-policy")
    assert meta is not None, "the policy 409 unlinked the only copy of the turn"
    assert meta.get("terminal_failure", {}).get("reason") == "http_rejected"
    assert list((tmp_path / "entries").glob("*.turns.jsonl")), (
        "the turn log was unlinked — #7708 makes a refusal TERMINAL, never "
        "destructive")
    assert [d["reason"] for d in read_discards(tmp_path)] == ["http_rejected"]

    # DURABLE, on the shared status file both legs read: the next process (every
    # lane is one, and the firing path throws this pass's stderr away) does not
    # have to re-POST to learn why nothing moved. `_refusal_label` renders the code
    # as `recording disabled` on BOTH legs.
    recorded = read_capture_status(tmp_path)
    assert recorded is not None and recorded.get("state") == "blocked", recorded
    assert recorded.get("status") == 409
    assert recorded.get("reason") == CAPTURE_RECORDING_DISABLED_CODE


def test_a_policy_409_is_not_retried_on_the_next_pass(tmp_path: Path) -> None:
    """TERMINAL means terminal: the next drain does not POST it again.

    MUTATION THAT REDS THIS: drop the terminal marker from the quarantine arm (or
    route the policy code back to the deferral path) — the second pass re-POSTs
    and `posts` reaches 2.
    """
    write_spool_entry(tmp_path, _snapshot("sess-409-terminal"))
    posts: list[dict] = []
    refuse = _refusing(409, POLICY_409_BODY, posts)
    flush_spool(tmp_path, refuse, now=1000.0)
    second = flush_spool(tmp_path, refuse, now=10**12)
    assert len(posts) == 1, "a terminal policy refusal was re-POSTed"
    assert second.terminal == 1


def test_the_capacity_429_still_takes_the_capacity_path(tmp_path: Path) -> None:
    """The `429` branch the split must NOT disturb (#14350).

    MUTATION THAT REDS THIS: let the conflict arm answer for a `429` (or route a
    capacity refusal into the per-entry deferral) — the entry is then charged and
    `attempts`/`next_attempt_at_ms` move, which is the self-feeding backlog
    #14350 removed.
    """
    for i in range(2):
        write_spool_entry(tmp_path, _snapshot(f"sess-429-{i}"))
    posts: list[dict] = []
    # `sleep` is stubbed: this leg POLITELY YIELDS on a capacity refusal before
    # stopping (`DRAIN_CAPACITY_YIELDS`), and it yields by honouring the
    # advertised `retry_after` — 30 s × 3 against a fake server, which is a
    # 90-second test that measures nothing. The yield COUNT is not what this row
    # is about; the charge is.
    summary = flush_spool(
        tmp_path, _refusing(429, CAPACITY_429_BODY, posts), now=1000.0,
        sleep=lambda _seconds: None)

    assert summary.capacity is not None
    assert summary.capacity["code"] == "capture_capacity_saturated"
    assert summary.capacity["retry_after"] == 30
    assert summary.capacity_stopped is True
    assert posts, "the capacity refusal was never attempted"
    for i in range(2):
        meta = read_spool_meta(tmp_path, f"sess-429-{i}")
        assert meta is not None
        assert int(meta.get("attempts") or 0) == 0, (
            "a box-level 429 was charged to the entry's attempts (#14350)")
        assert float(meta.get("next_attempt_at_ms") or 0) == 0.0
    # …and it is NAMED in the pass's own vocabulary, under its published code.
    # (`posts` is NOT pinned to 1: this leg may politely YIELD on a capacity
    # refusal before stopping — `DRAIN_CAPACITY_YIELDS` — which is #14350's design
    # and not what this row is about. What must hold on both legs is that nothing
    # was charged.)
    assert summary.refusal_codes == {"capture_capacity_saturated": len(posts)}
    assert "code=capture_capacity_saturated" in refusal_code_list(
        summary.refusal_codes)


def test_an_in_flight_409_is_retried_under_its_OWN_code(tmp_path: Path) -> None:
    """The retryable `409` still retries — but it is labelled as ITSELF.

    MUTATION THAT REDS THIS: classify the in-flight code as terminal (the split
    inverted) — the entry then stops retrying and the capture that only needed
    the other writer to finish is lost; or drop `refusal_codes` from the
    deferral path, which is the unlabelled-retry defect #14700 measured.
    """
    write_spool_entry(tmp_path, _snapshot("sess-409-inflight"))
    posts: list[dict] = []
    summary = flush_spool(
        tmp_path, _refusing(409, IN_FLIGHT_409_BODY, posts), now=1000.0)

    assert summary.discarded == [], "the in-flight duplicate must NOT be discarded"
    assert summary.deferred == 1
    assert summary.conflict is not None
    assert summary.conflict["code"] == CAPTURE_IN_FLIGHT_CODE
    assert summary.conflict["terminal"] is False
    meta = read_spool_meta(tmp_path, "sess-409-inflight")
    assert meta is not None
    assert int(meta["attempts"]) == 1, "a transient refusal arms its own backoff"
    assert float(meta["next_attempt_at_ms"]) > 1000.0
    # The label the operator line prints: its own code, NOT the capacity one.
    assert summary.refusal_codes == {CAPTURE_IN_FLIGHT_CODE: 1}
    line = refusal_code_list(summary.refusal_codes)
    assert f"code={CAPTURE_IN_FLIGHT_CODE}" in line
    assert "capture_capacity_saturated" not in line, (
        "an in-flight 409 was labelled as a capacity refusal — the exact "
        "conflation #14700 reports")


def test_an_UNLABELLED_409_is_labelled_and_stays_retryable(tmp_path: Path) -> None:
    """A legacy server cannot be branch-decided, so the SAFE reading is retry.

    MUTATION THAT REDS THIS: treat every `409` as the policy arm — a legacy
    server's in-flight duplicate then terminalises a capture whose only problem
    was two writers racing one session.
    """
    write_spool_entry(tmp_path, _snapshot("sess-409-legacy"))
    posts: list[dict] = []
    summary = flush_spool(
        tmp_path, _refusing(409, LEGACY_POLICY_409_BODY, posts), now=1000.0)

    assert summary.discarded == []
    assert summary.deferred == 1
    assert summary.refusal_codes == {CAPTURE_STATE_CONFLICT_CODE: 1}
    meta = read_spool_meta(tmp_path, "sess-409-legacy")
    assert meta is not None and int(meta["attempts"]) == 1


def test_the_status_class_table_is_UNCHANGED_for_both_409s() -> None:
    """`409` stays `retryable`/`retry` in the ONE shared table.

    The table is parity-pinned to the Pi leg over the whole status space
    (`tests/test_capture_spool.py`), and its answer must stay a function of the
    STATUS alone: a client that branched on server prose would couple itself to a
    wording it ships independently of. The #14700 split is added ABOVE this table,
    on the code — so this row is what proves the split did not smuggle a
    classification change in underneath it.

    MUTATION THAT REDS THIS: "separate the classes" by returning `permanent` for a
    `409` — the in-flight duplicate then terminalises, and #3129's captures are
    lost.
    """
    assert capture_outcome(409) == "retryable"
    assert capture_outcome(409, "Session recording is disabled for this team.") == "retryable"


def test_the_code_resolver_is_TOTAL_so_no_retry_can_be_unlabelled() -> None:
    """Every failed attempt yields a `code=` label — that is the guarantee.

    MUTATION THAT REDS THIS: return ``None``/``""`` for any shape (an untyped
    `503`, a status-less transport failure) — a retry line then has no label,
    which is the contract gap #14700 exists to close.
    """
    cases = [
        (PostOutcome(ok=False, status=503), "capture_server_error"),
        (PostOutcome(ok=False, status=None), "capture_no_response"),
        (PostOutcome(ok=False, status=422), "capture_unprocessable"),
        (PostOutcome(ok=False, status=429), "capture_capacity_saturated"),
        (PostOutcome(ok=False, status=409), CAPTURE_STATE_CONFLICT_CODE),
    ]
    for outcome, expected in cases:
        assert refusal_code(outcome.status, outcome.detail) == expected
    # …and the ledger/summary cannot produce an empty parenthetical.
    assert refusal_code_list({}) == "no refusals"


def test_the_client_codes_are_the_SERVER_codes() -> None:
    """The wire vocabulary has ONE definition per code — and this pins the pair.

    `capture_spool` carries its own literals for the two `409` codes (it cannot
    import `hosted_api`, which is the server). Nothing else asserts they still
    match, and the fixtures in this file are built from the CLIENT constants — so
    renaming one there would keep every row here green while the server's real
    body stopped terminalising: the capture would be labelled
    `capture_state_conflict`, retried forever, and #14700 would be back with
    no red anywhere. That is the drift this row exists to catch (review finding).
    """
    from tortoise import hosted_api as ha

    assert CAPTURE_RECORDING_DISABLED_CODE == ha._CAPTURE_RECORDING_DISABLED_CODE
    assert CAPTURE_IN_FLIGHT_CODE == ha._CAPTURE_SESSION_IN_FLIGHT_CODE
    # …and the body BUILDER the route actually calls carries the same pair.
    policy = ha._capture_recording_disabled_body("x")
    assert policy["code"] == CAPTURE_RECORDING_DISABLED_CODE
    in_flight = ha._capture_session_in_flight_body()
    assert in_flight["code"] == CAPTURE_IN_FLIGHT_CODE


def test_the_retry_LINE_itself_names_the_code(capsys, tmp_path, monkeypatch) -> None:
    """The rendered `spool drain:` line carries `(code=…)` — not just the helper.

    Every other row asserts a helper's return value, so deleting the interpolation
    from `tortoise/__main__.py`'s print would leave the whole suite green while the
    operator line went back to `deferred N,` with no label at all — the exact defect
    #14700 measured. This row drives the real command with a stubbed flush and
    reads what a human would see.

    `flush_spool` is imported INSIDE `_cmd_session_drain`, so patching the module
    attribute is the seam (not a test-only branch in the product).
    """
    import tortoise.__main__ as cli
    from tortoise import capture_spool as spool

    summary = spool.FlushSummary(attempted=2, deferred=2, skipped=0)
    summary.refusal_codes = {CAPTURE_IN_FLIGHT_CODE: 2}
    monkeypatch.setattr(spool, "flush_spool", lambda *_a, **_k: summary)
    monkeypatch.setattr(spool, "spool_dir", lambda *_a, **_k: tmp_path)
    monkeypatch.setenv("TORTOISE_CAPTURE", "1")

    assert cli._cmd_session_drain("tt_test", "https://api.example") == 0

    err = capsys.readouterr().err
    line = next(row for row in err.splitlines()
                if row.startswith("spool drain: filed"))
    assert f"deferred 2 (code={CAPTURE_IN_FLIGHT_CODE} ×2)" in line, line
    # …and never the empty parenthetical a MISSING bucket would render.
    assert "(no refusals)" not in line, line


def test_a_terminal_policy_409_is_not_ERASED_by_the_health_line(tmp_path: Path) -> None:
    """The one entry it terminalised leaves `queued == 0` — and the cause survives.

    ⛔ THIS IS THE FALSE PASS THE ARM COULD HAVE INTRODUCED. The policy `409`
    terminalises the entry it refused, and a terminal entry is never counted as
    pending — so the self-heal, which treats `queued == 0` as "the block is over",
    would delete the record and render `capture: OK (0 queued)` byte-identically to
    a healthy box, with the turn log still unfiled and never retried (measured in
    review: the record went `blocked`/409 and the very next health read overwrote it
    with `ok`).

    MUTATION THAT REDS THIS: drop the `_STANDING_REFUSAL_REASONS` guard from the
    self-heal, or the `or standing` arm from the BLOCKED branch.
    """
    from tortoise.capture_spool import (
        capture_health_line,
        count_pending_captures,
        read_capture_status,
    )

    write_spool_entry(tmp_path, _snapshot("sess-409-standing"))
    posts: list[dict] = []
    flush_spool(tmp_path, _refusing(409, POLICY_409_BODY, posts), now=1000.0)
    # Precondition: nothing is PENDING any more — the refusal terminalised it.
    assert count_pending_captures(tmp_path) == 0
    assert read_capture_status(tmp_path).get("state") == "blocked"

    health = capture_health_line(tmp_path, api_key="tt_test")
    assert health.state == "blocked", health
    assert "BLOCKED (0 queued" in health.line, health.line
    assert "recording disabled" in health.line, health.line
    # …and the durable record still says so, not `ok`.
    assert read_capture_status(tmp_path).get("reason") == CAPTURE_RECORDING_DISABLED_CODE


def test_an_unclassified_per_entry_failure_still_carries_a_code(tmp_path: Path) -> None:
    """The `except` arm defers too, so it must be counted — or the line lies.

    `flush_spool`'s per-entry `except Exception` bumps `deferred` like any other
    refusal; without a bucket the operator line renders `deferred 1 (no refusals)`,
    which is the unlabelled-refusal class #14700 is about (and the Pi leg has no such
    arm, so the two legs would print differently about one shared spool).

    MUTATION THAT REDS THIS: delete the `_count_refusal(summary, DISCARD_ENTRY_FAILED)`
    next to that arm.
    """
    write_spool_entry(tmp_path, _snapshot("sess-409-raises"))

    def boom(_payload: dict) -> PostOutcome:
        raise RuntimeError("filing blew up")

    summary = flush_spool(tmp_path, boom, now=1000.0)
    assert summary.deferred == 1
    assert summary.refusal_codes == {"entry_failed": 1}, summary.refusal_codes


def test_the_truncated_reader_is_ANCHORED_to_the_envelope() -> None:
    """A cut body may be named; a body the parser REFUSES must not be.

    ⛔ THE ANCHOR IS THE WHOLE FIX, and it was pinned by nothing (review finding):
    an unanchored `"code"` search is a WIDER reader than the JSON parser it stands
    in for — it matches at a depth that parser refuses, and INSIDE a `message` that
    quotes JSON. Measured consequence: a body truncated at
    `{"detail": {"error": {"code": "capture_capacity_saturated"…` came back
    `capture_capacity_saturated` while the same body WHOLE came back `None`, and a
    body whose message quoted `"code": "capture_recording_disabled"` was marked
    `terminal: True` — a capture never retried, on a code read out of prose.

    MUTATION THAT REDS THIS: make `_REFUSAL_FIELD_PREFIX` unanchored (drop the
    `\\A` + literal-envelope head, or use `.search` instead of `.match`).
    """
    from tortoise.capture_spool import _parsed_refusal_code, _parsed_refusal_message

    depth3 = '{"detail": {"error": {"code": "capture_capacity_saturated"}, "x": 1'
    assert _parsed_refusal_code(depth3) is None, depth3
    quoted = (
        '{"detail": {"message": "the server said \\"code\\": '
        '\\"capture_recording_disabled\\"", "x": 1'
    )
    assert _parsed_refusal_code(quoted) is None, quoted
    # …and the anchored form still recovers a TRUNCATED envelope's own code.
    cut = '{"detail": {"code": "capture_recording_disabled", "mess'
    assert _parsed_refusal_code(cut) == CAPTURE_RECORDING_DISABLED_CODE
    assert _parsed_refusal_message(cut) is None, (
        "a value the cut left unterminated must not be handed back as the sentence")


def test_a_LONG_message_is_read_like_the_Pi_leg_reads_it() -> None:
    """No length bound on the value — the Pi twin has none, and parity is the point.

    An earlier cut refused a value longer than 2000 chars, which the Pi leg never
    did: on a body whose intact `message` exceeded it, Python answered `None` and the
    ledger printed its generic fallback while the Pi leg carried the server's own
    sentence. Measured as the ONE shape (of 23 driven) where the two readers diverged.

    MUTATION THAT REDS THIS: reinstate `len(text) > 2000: return None`.
    """
    from tortoise.capture_spool import _parsed_refusal_message

    long_message = "s" * 2500
    body = ('{"detail": {"code": "c", "message": "' + long_message + '", "y": 1')
    assert _parsed_refusal_message(body) == long_message


def test_both_fields_are_read_from_ONE_cut_body() -> None:
    """`code` AND `message` off a truncated body — the two must not disagree.

    A cut that leaves the message INTACT (after its closing quote) is the case a
    drop record needs: the sentence names the remedy. Without the message fallback
    the code was recovered and the sentence came back `None`, so the record printed
    the generic fallback while the Pi leg — whose reader is one function for both
    fields — recovered both.

    MUTATION THAT REDS THIS: `return None` in `_parsed_refusal_message`'s `except`
    arm.
    """
    from tortoise.capture_spool import _parsed_refusal_message

    body = (
        '{"detail": {"code": "capture_session_in_flight", '
        '"message": "a capture for this session_id is already in flight — retry shortly", '
        '"retry_after": 30'
    )
    assert _parsed_refusal_message(body) == (
        "a capture for this session_id is already in flight — retry shortly")


# ── The Pi leg: the same three branches, through the REAL client ──────────


def _node_that_can_strip_ts() -> str:
    """The node on PATH, or a SKIP when it cannot run a TYPELESS `.ts` driver.

    22.7 is the floor (ambient module-syntax detection), the same one
    `tests/test_capture_spool.py` uses — restated here rather than imported so a
    host without that file's module still gets a SKIP instead of an ImportError.
    """
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not available — the Python rows above still ran")
    try:
        version = subprocess.run(
            [node, "--version"], capture_output=True, text=True, timeout=15
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError) as exc:
        pytest.skip(f"node could not be probed ({exc}) — the Python rows ran")
    import re as _re
    match = _re.match(r"v(\d+)\.(\d+)", version or "")
    if not match or (int(match.group(1)), int(match.group(2))) < (22, 7):
        pytest.skip(f"{version} cannot strip AND auto-detect TypeScript types")
    return node


def test_the_pi_leg_puts_a_409_on_the_same_three_branches(tmp_path: Path) -> None:
    """`flushSpool` in `tortoise-capture.ts` — the client the log came from.

    The Python rows above prove the SHARED spool decision; this one proves the Pi
    hook reaches it, because that is the leg that wrote
    `HTTP 409 retry_after=30s` with no `code=`. Both legs must answer the same way
    about one shared `cap-spool` directory (#5051).

    MUTATION THAT REDS THIS: delete the `conflict?.terminal` arm from
    `flushSpool` (the policy 409 is then deferred and charged), or drop the
    `summary.refusalCodes` write (the retry line loses its `code=`).
    """
    node = _node_that_can_strip_ts()
    ext = (REPO / "tortoise" / "pi-hooks" / "tortoise-capture.ts").as_uri()
    driver = tmp_path / "capture-409.mjs"
    driver.write_text(
        f'import {{ flushSpool, writeSpoolEntry, readSpoolEntry, captureHealthLine, conflictRefusal }} from "{ext}";\n'
        f'import tortoiseCapture from "{ext}";\n'
        "import { mkdtempSync } from 'node:fs';\n"
        "import { tmpdir } from 'node:os';\n"
        "import { join } from 'node:path';\n"
        "const cfg = { apiUrl: 'https://api.example', apiKey: 'tt_test' };\n"
        "const snap = (id) => ({ sessionId: id,\n"
        "  turns: [{ role: 'user', content: 'hi' }], source: 't.jsonl',\n"
        "  machineId: 'm'.repeat(64) });\n"
        "const post = (status, body) => async () =>\n"
        "  ({ ok: false, status, json: async () => body });\n"
        "const out = {};\n"
        "for (const [name, status, body] of [\n"
        "  ['policy', 409, { detail: { code: 'capture_recording_disabled',\n"
        "     message: 'Session recording is disabled for this team.' } }],\n"
        "  ['inflight', 409, { detail: { code: 'capture_session_in_flight',\n"
        "     message: 'a capture for this session_id is already in flight',\n"
        "     retry_after: 30 } }],\n"
        "  ['legacy', 409, { detail: 'Session recording is disabled.' }],\n"
        "  ['capacity', 429, { detail: { code: 'capture_capacity_saturated',\n"
        "     retry_after: 30 } }],\n"
        "]) {\n"
        "  const dir = mkdtempSync(join(tmpdir(), 'cap409-'));\n"
        "  writeSpoolEntry(dir, snap('sess-' + name));\n"
        "  const summary = await flushSpool(cfg, {\n"
        "    dir, fetchImpl: post(status, body), now: 1000 });\n"
        "  const meta = readSpoolEntry(dir, 'sess-' + name) || {};\n"
        "  out[name] = { deferred: summary.deferred,\n"
        "    discarded: summary.discarded.map((d) => ({ reason: d.reason,\n"
        "      detail: d.detail })),\n"
        "    refusalCodes: summary.refusalCodes || {},\n"
        "    conflict: summary.conflict || null,\n"
        "    capacity: summary.capacity || null,\n"
        "    attempts: meta.attempts || 0 };\n"
        "}\n"
        "const drive = async (tag, detail) => {\n"
        "  const dir = mkdtempSync(join(tmpdir(), 'cap409-' + tag + '-'));\n"
        "  writeSpoolEntry(dir, snap('sess-' + tag));\n"
        "  const handlers = {};\n"
        "  const pi = { on(ev, fn) { handlers[ev] = fn; } };\n"
        "  const env = { TORTOISE_API_KEY: 'tt_test', TORTOISE_API_URL: 'https://h',\n"
        "    TORTOISE_CLI: '', TORTOISE_SRC_DIR: '', PYTHON_BIN: '' };\n"
        "  tortoiseCapture(pi, {\n"
        "    fetchImpl: (url) => Promise.resolve(String(url).endsWith('/install-probe')\n"
        "      ? { ok: true, status: 200, json: async () => ({}) }\n"
        "      : { ok: false, status: 409, json: async () => ({ detail }) }),\n"
        "    env, configPath: '/nonexistent/tortoise-config.json', spoolDir: dir,\n"
        "    home: mkdtempSync(join(tmpdir(), 'cap409-home-' + tag + '-')),\n"
        "    sweepImpl: () => {} });\n"
        "  const lines = [];\n"
        "  const original = console.log;\n"
        "  console.log = (...args) => { lines.push(args.map(String).join(' ')); };\n"
        "  try {\n"
        "    await handlers.session_shutdown({ reason: 'quit' },\n"
        "      { sessionId: 'live', entries: [] });\n"
        "  } finally { console.log = original; }\n"
        "  return { dir, lines };\n"
        "};\n"
        "{\n"
        "  const policy = await drive('policy', { code: 'capture_recording_disabled',\n"
        "    message: 'Session recording is disabled for this team.' });\n"
        "  const line = captureHealthLine(policy.dir, { apiKey: 'tt_test' });\n"
        "  const again = captureHealthLine(policy.dir, { apiKey: 'tt_test' });\n"
        "  out.health = { state: line.state, line: line.line, again: again.line,\n"
        "    flush: policy.lines.filter((l) => l.includes('spool flush (')) };\n"
        "}\n"
        "{\n"
        "  const inflight = await drive('line', { code: 'capture_session_in_flight',\n"
        "    message: 'already in flight', retry_after: 30 });\n"
        "  out.flushLine = inflight.lines.filter((l) => l.includes('spool flush ('));\n"
        "}\n"
        "{\n"
        "  const dir = mkdtempSync(join(tmpdir(), 'cap409-cut-'));\n"
        "  writeSpoolEntry(dir, snap('sess-cut'));\n"
        "  const whole = JSON.stringify({ detail: { code: 'capture_recording_disabled',\n"
        "    message: 'Session recording is disabled for this graph (override). ' +\n"
        "      'Enable it via PATCH /v1/graphs/8f14e45f-ea5a-4b3c-9b1d-2a3e5f6a7b8c' } });\n"
        "  const cut = whole.slice(0, 100);\n"
        "  const summary = await flushSpool(cfg, { dir, now: 1000,\n"
        "    fetchImpl: async () => ({ ok: false, status: 409,\n"
        "      text: async () => cut,\n"
        "      json: async () => { throw new SyntaxError('unexpected end'); } }) });\n"
        "  out.cut = { conflict: summary.conflict || null, deferred: summary.deferred,\n"
        "    discarded: summary.discarded.length };\n"
        "}\n"
        "{\n"
        "  // #14700 review: the ANCHOR, on this leg. An unanchored reader names a\n"
        "  // depth-3 code, or one quoted inside a message, and `conflictRefusal`\n"
        "  // then marks the turn terminal on prose.\n"
        "  const depth3 = '{\"detail\": {\"error\": {\"code\": \"capture_capacity_saturated\"}, \"x\": 1';\n"
        "  const quoted = '{\"detail\": {\"message\": \"the server said \\\"code\\\": \\\"capture_recording_disabled\\\"\", \"x\": 1';\n"
        "  const cutMsg = '{\"detail\": {\"code\": \"capture_session_in_flight\", \"message\": \"a capture for this session_id is already in flight — retry shortly\", \"retry_after\": 30';\n"
        "  out.anchor = {\n"
        "    depth3: conflictRefusal({ status: 409, detail: 'HTTP 409 — ' + depth3 }),\n"
        "    quoted: conflictRefusal({ status: 409, detail: 'HTTP 409 — ' + quoted }),\n"
        "    cut: conflictRefusal({ status: 409, detail: 'HTTP 409 — ' + cutMsg })\n"
        "  };\n"
        "}\n"
        "{\n"
        "  const big = 'x'.repeat(200000);\n"
        "  // ⛔ 422, not 502: a 5xx is RETRYABLE, so it is deferred and never writes a\n"
        "  // discard record — an assertion on its length would be vacuous (measured:\n"
        "  // it read 0 both before and after the fix). Both arms are therefore driven at\n"
        "  // a status that actually discards, and the record COUNT is returned so the\n"
        "  // assertion cannot pass on an empty ledger.\n"
        "  const run = async (body, parseable) => {\n"
        "    const dir = mkdtempSync(join(tmpdir(), 'cap409-cap-'));\n"
        "    writeSpoolEntry(dir, snap('sess-cap'));\n"
        "    const s = await flushSpool(cfg, { dir, now: 1000, fetchImpl: async () => ({\n"
        "      ok: false, status: 422, text: async () => body,\n"
        "      json: async () => { if (!parseable) throw new SyntaxError('x');\n"
        "        return JSON.parse(body); } }) });\n"
        "    return { discarded: s.discarded.length,\n"
        "      len: ((s.discarded[0] || {}).detail || '').length };\n"
        "  };\n"
        "  const json422 = JSON.stringify({ detail: [{ loc: ['body'], input: big }] });\n"
        "  const rawNoDetail = '{\"retry_after\": 30}';\n"
        "  const dirNoDetail = mkdtempSync(join(tmpdir(), 'cap409-nd-'));\n"
        "  writeSpoolEntry(dirNoDetail, snap('sess-nd'));\n"
        "  const ndSummary = await flushSpool(cfg, { dir: dirNoDetail, now: 1000,\n"
        "    fetchImpl: async () => ({ ok: false, status: 409,\n"
        "      text: async () => rawNoDetail, json: async () => JSON.parse(rawNoDetail) }) });\n"
        "  out.cap = { json422: await run(json422, true),\n"
        "    html422: await run('<html>' + big, false) };\n"
        "  out.noDetail = { deferred: ndSummary.deferred,\n"
        "    conflict: ndSummary.conflict || null,\n"
        "    conflictRecord: ndSummary.conflictRecord || null };\n"
        "}\n"
        "console.log(JSON.stringify(out));\n",
        encoding="utf-8",
    )
    proc = subprocess.run(
        [node, "--experimental-strip-types", str(driver)],
        capture_output=True, text=True, timeout=120, cwd=str(REPO),
    )
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"
    out = json.loads(proc.stdout.strip().splitlines()[-1])

    # 1. POLICY: terminal, recorded with status+code, and NOT charged a retry.
    policy = out["policy"]
    assert policy["deferred"] == 0
    assert policy["refusalCodes"] == {}
    assert policy["conflict"]["code"] == "capture_recording_disabled"
    assert policy["conflict"]["terminal"] is True
    [record] = policy["discarded"]
    assert record["reason"] == "http_rejected"
    assert "HTTP 409" in record["detail"]
    assert "code=capture_recording_disabled" in record["detail"]
    assert "Session recording is disabled" in record["detail"]

    # 2. IN-FLIGHT: retried, labelled as itself, never as a capacity refusal.
    inflight = out["inflight"]
    assert inflight["deferred"] == 1
    assert inflight["discarded"] == []
    assert inflight["attempts"] == 1
    assert inflight["refusalCodes"] == {"capture_session_in_flight": 1}

    # 3. LEGACY (no code): retried and labelled as unlabelled — not guessed.
    legacy = out["legacy"]
    assert legacy["deferred"] == 1
    assert legacy["discarded"] == []
    assert legacy["refusalCodes"] == {"capture_state_conflict": 1}

    # 4. CAPACITY 429: unchanged — nothing charged, the pass stops, named.
    capacity = out["capacity"]
    assert capacity["capacity"]["code"] == "capture_capacity_saturated"
    assert capacity["attempts"] == 0, (
        "the Pi leg charged a box-level 429 to the entry (#14350)")
    assert capacity["refusalCodes"] == {"capture_capacity_saturated": 1}

    # 4c. A CUT body through the REAL `post()`: `text()` keeps the bytes, so the
    #     prefix reader can still name the refusal. A shape that only implements
    #     `json()` cannot exercise this — the bytes are gone before the reader runs,
    #     which is the review finding this row exists for.
    #     MUTATION THAT REDS THIS: make `post()` use `res.json()` alone.
    cut = out["cut"]
    assert cut["deferred"] == 0, cut
    assert cut["discarded"] == 1, cut
    assert cut["conflict"]["code"] == CAPTURE_RECORDING_DISABLED_CODE, cut
    assert cut["conflict"]["terminal"] is True, cut

    # 4d. The ANCHOR, on this leg: a cut body is named, a body the JSON parser
    #     REFUSES is not. MUTATION THAT REDS THIS: unanchor the reader (`.search`
    #     instead of `.match`, or drop the envelope head).
    anchor = out["anchor"]
    assert anchor["depth3"] is None or (
        anchor["depth3"]["code"] != "capture_capacity_saturated"), anchor["depth3"]
    assert anchor["quoted"] is None or (
        anchor["quoted"]["code"] != CAPTURE_RECORDING_DISABLED_CODE), anchor["quoted"]
    assert anchor["cut"]["code"] == CAPTURE_IN_FLIGHT_CODE, anchor["cut"]
    assert "already in flight" in (anchor["cut"]["detail"] or ""), anchor["cut"]

    # 4e. BOTH arms of `post()` are capped: a well-formed oversized 422 (the
    #     pydantic shape) and an unparseable 502 page. A cap on the non-JSON arm
    #     alone left the parsed one writing a 200 KB discard line.
    #     MUTATION THAT REDS THIS: cap only the `raw` branch.
    cap = out["cap"]
    for arm in ("json422", "html422"):
        assert cap[arm]["discarded"] == 1, cap
        assert 0 < cap[arm]["len"] <= 4200, cap

    # 4f. An error body with NO `detail` now carries its raw JSON, which is what the
    #     Python leg has always done — so a top-level `retry_after` is readable and
    #     the refusal is not recorded as a box state.
    #     MUTATION THAT REDS THIS: drop the `raw` fallback from `post()`.
    no_detail = out["noDetail"]
    assert no_detail["deferred"] == 1, no_detail
    assert no_detail["conflict"]["terminal"] is False, no_detail
    # The top-level `retry_after` is READABLE (that is what carrying the raw body
    # buys) and the box is NOT recorded blocked on it — the two facts the row
    # claims. MUTATION THAT REDS THIS: drop the `raw` fallback from `post()`.
    assert no_detail["conflict"]["retry_after"] == 30, no_detail
    assert no_detail["conflictRecord"] is None, no_detail

    # 5. The POLICY arm's health line SURVIVES an empty queue (the entry it refused
    #    is terminal and kept, so `queued == 0` is the refusal's own doing — not
    #    evidence it lifted). MUTATION THAT REDS THIS: drop the standing-reason
    #    guard from the self-heal, or the `|| standing` arm from the BLOCKED gate.
    health = out["health"]
    assert health["state"] == "blocked", health
    assert "BLOCKED (0 queued" in health["line"], health
    assert "recording disabled" in health["line"], health
    assert health["again"] == health["line"], (
        "the second health read changed the record — the block is not self-healing "
        f"here, it is being ERASED: {health}"
    )
    # …and the POLICY pass's own line says the entry was discarded, not retried.
    assert any("deferred 0" in row for row in health["flush"]), health["flush"]

    # 6. The RENDERED pass line names the code. MUTATION THAT REDS THIS: delete the
    #    `refusalCodeList(summary.refusalCodes)` interpolation from `reportFlush`.
    flushes = out["flushLine"]
    assert flushes, "the shutdown pass printed no flush line at all"
    assert any("(code=capture_session_in_flight" in row for row in flushes), flushes
    assert all("(no refusals)" not in row
               for row in flushes if "deferred 1" in row), flushes


# ── Round 3: the two ways the arm above could still be defeated ───────────


def test_an_unhashable_recorded_reason_does_not_crash_the_health_line(
        tmp_path: Path) -> None:
    """`status.json` is SHARED and unvalidated: the reason may be any JSON value.

    A bare set MEMBERSHIP on it raises `TypeError: unhashable type` out of
    :func:`capture_health_line` — measured: the pinned line printed nothing and
    `doctor` degraded to "check unavailable" on one hand-written record, i.e. the
    health surface that #14700 exists to make truthful went blind instead. The Pi
    twin cannot raise on the same file (`STANDING_REFUSAL_REASONS.has(recorded.reason
    ?? "")` — `Set.has` is total and answers false for a non-string), so this leg was
    the only one that could fail; the two must agree on the one file they share.

    MUTATION THAT REDS THIS: call the set directly on the recorded value
    (`recorded.get("reason") in _STANDING_REFUSAL_REASONS`) instead of going
    through `_is_standing_refusal`.
    """
    from tortoise.capture_spool import capture_health_line, write_capture_status

    for reason in ({"code": CAPTURE_RECORDING_DISABLED_CODE}, ["a", "b"], 409):
        write_capture_status(tmp_path, {
            "version": 1, "state": "blocked", "reason": reason,
            "status": 409, "queued": 0, "updated_at": "2026-11-25T00:00:00Z",
        })
        health = capture_health_line(tmp_path, api_key="tt_test")
        assert health.state != "unreadable", (reason, health)


def _graph_layer_policy_body() -> str:
    """The GRAPH-layer `409` body, whole — the LONGEST refusal on this route.

    It interpolates the graph id, which is what pushes it past the transport cap.
    On the wire (compact separators): 486 chars / 488 B for `default`, 497 / 499
    for a `g_<16hex>` id, 515 / 517 for a UUID-shaped one — so the old 500 cap cut
    EXACTLY the UUID arm, which is what a control-plane graph row carries.
    """
    import json as _json

    from tortoise import hosted_api as ha

    gid = "8f14e45f-ea5a-4b3c-9b1d-2a3e5f6a7b8c"
    sentence = (
        "Session recording is disabled for this graph (override). "
        "Enable it via PATCH /v1/graphs/" + gid + " with "
        "{recording: true} (or {recording: null} to inherit the "
        "team default), or via the tortoise_graph_set_recording "
        "MCP tool — both need management authority (a team:manage "
        "scope, or the legacy full-access team key); otherwise ask "
        "your team owner or admin, who can switch recording on for "
        "this graph in the dashboard's Graphs tab."
    )
    # ⛔ COMPACT SEPARATORS: starlette's `JSONResponse.render` is the serializer the
    # client actually receives (`separators=(",", ":")`), and the default form
    # overstates the length by 4 chars — enough to make a body that FITS look like
    # one that was cut (measured in review: the `g_<16hex>` arm is 497 chars on the
    # wire, not 501).
    return _json.dumps(
        {"detail": ha._capture_recording_disabled_body(sentence)},
        ensure_ascii=False, separators=(",", ":"))


def test_a_TRUNCATED_typed_body_still_names_its_code() -> None:
    """The transport caps the response body; the refusal must survive the cap.

    At the pre-#14700 cap of 500 the GRAPH-layer body (515 chars / 517 B on the wire
    with a UUID-shaped graph id) was cut MID-JSON, `json.loads` raised, and the
    client fell back to `capture_state_conflict` — so the policy refusal was retried
    on the capacity cadence and then dropped. That is #14700's defect, on the arm a
    per-graph override actually produces.

    MUTATION THAT REDS THIS: drop the `_refusal_field_prefix` fallback from
    `_parsed_refusal_code`'s `except` arm.
    """
    from tortoise.capture_spool import conflict_refusal

    body = _graph_layer_policy_body()
    assert len(body) > 500, (
        "this fixture must exceed the cap it is about, or the row proves nothing")
    truncated = body[:500]
    assert not truncated.rstrip().endswith("}")
    named = conflict_refusal(PostOutcome(ok=False, status=409, detail=truncated))
    assert named["code"] == CAPTURE_RECORDING_DISABLED_CODE, truncated
    assert named["terminal"] is True
    # …and the whole body is honoured too, so the fallback is not the only path.
    whole = conflict_refusal(PostOutcome(ok=False, status=409, detail=body))
    assert whole["code"] == CAPTURE_RECORDING_DISABLED_CODE


def test_the_transport_hands_the_truncated_body_ON_to_the_client(
        monkeypatch, tmp_path: Path) -> None:
    """The REAL `_session_post` HTTPError arm — behavioural, not a source pin.

    ⛔ WHY THIS REPLACED A SOURCE PIN (review finding): `inspect.getsource` +
    a substring check stayed GREEN under the mutation that actually reverts the
    fix — `body = body[0:500]` inserted one line before the `PostOutcome`, where
    `"detail=body[:4096]"` is still present and `"body[:500]"` is still absent. A
    wiring pin that survives the behaviour changing is worse than none, and its
    stated excuse ("driving it would need a stubbed response object whose shape has
    nothing to do with the claim") was simply false: a real `urllib.error.HTTPError`
    carrying the body is the exact shape the handler is written for.

    The body is the UUID-shaped GRAPH-layer refusal, cut at 500 — the one arm the
    old cap actually truncated (515 chars on the wire). The chain asserted end to
    end: the transport keeps the bytes, `conflict_refusal` names the code, and the
    refusal is TERMINAL rather than a capacity retry.

    MUTATION THAT REDS THIS: `body[:500]` at the `PostOutcome` (the detail loses
    the tail and the code reads as `capture_state_conflict`), or dropping
    `_refusal_field_prefix` (the truncated body then has no nameable code).
    """
    import io
    from urllib.error import HTTPError

    import tortoise.__main__ as cli
    from tortoise.capture_spool import conflict_refusal

    body = _graph_layer_policy_body()

    def _raise(*_args, **_kwargs):
        raise HTTPError("https://h/v1/sessions", 409, "Conflict", {},
                        io.BytesIO(body.encode()))

    monkeypatch.setattr("urllib.request.urlopen", _raise)
    outcome = cli._session_post("tt_test", "https://h")({"session_id": "s-transport"})

    assert outcome.ok is False
    assert outcome.status == 409
    assert len(outcome.detail) > 500, (
        "the transport cut the body again — only a UUID-shaped graph id exceeded the "
        f"old 500 cap, and it must survive it: {len(outcome.detail)}")
    named = conflict_refusal(outcome)
    assert named["code"] == CAPTURE_RECORDING_DISABLED_CODE, outcome.detail
    assert named["terminal"] is True
