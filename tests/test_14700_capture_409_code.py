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
    _parsed_refusal_message,
    conflict_refusal,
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
                "dashboard (Settings → Integrations > Agent sessions) or via "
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
    assert refusal_code_list({}) == "no deferrals"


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
    assert "(no deferrals)" not in line, line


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
    refusal; without a bucket the operator line renders `deferred 1 (no deferrals)`,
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
        f'import {{ flushSpool, writeSpoolEntry, readSpoolEntry, captureHealthLine, conflictRefusal, keyFingerprint }} from "{ext}";\n'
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
        "  writeSpoolEntry(dir, { ...snap('sess-' + tag),\n"
        "    destination: { endpoint: 'https://h', org_id: null, graph_id: null, org_asserted: false },\n"
        "    credentialFingerprint: keyFingerprint('tt_test') });\n"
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
    # ⛔ The "a later unrelated pass must not erase it" half lives in
    # `test_the_pi_leg_CARRIES_the_standing_refusal_and_RE_ARMS_what_filed` — which
    # drives THREE `session_shutdown` passes (409 -> 402 -> 503) through the REAL
    # extension. It used to be asserted from here, via the module-level `flushSpool`,
    # and that was VACUOUS (review finding): `recordOutcome` — the only writer of
    # `status.json` — lives inside the factory and is reached only from `drain()` /
    # the shutdown handler, so the direct call never touched the record and the
    # assertion held no matter what the carry did. One behaviour, one row.
    # …and the POLICY pass's own line says the entry was discarded, not retried,
    # and does NOT deny that a refusal happened (`no deferrals`, never
    # `no refusals`, on the very line whose `discarded 1` records one).
    assert any("deferred 0" in row for row in health["flush"]), health["flush"]
    assert any("deferred 0 (no deferrals)" in row for row in health["flush"]), (
        health["flush"])
    assert all("no refusals" not in row for row in health["flush"]), health["flush"]

    # 6. The RENDERED pass line names the code. MUTATION THAT REDS THIS: delete the
    #    `refusalCodeList(summary.refusalCodes)` interpolation from `reportFlush`.
    flushes = out["flushLine"]
    assert flushes, "the shutdown pass printed no flush line at all"
    assert any("(code=capture_session_in_flight" in row for row in flushes), flushes
    assert all("(no deferrals)" not in row
               for row in flushes if "deferred 1" in row), flushes


# ── Review round: the four defects the first green run could not see ──────
#
# Each row below was a REAL failure measured by the fresh-context review of this
# head, not a hypothetical. They are separate from the arm rows above because each
# one is a different question: does the code survive the transport, does the record
# survive a later pass, does the line tell the truth, and does a resolved race stay
# out of the record.


def test_a_STANDING_policy_block_survives_a_later_UNRELATED_pass(tmp_path: Path) -> None:
    """The terminal refusal's record is evidence that does NOT decay.

    MEASURED DEFECT THIS PINS: the policy `409` writes `blocked` /
    `capture_recording_disabled`, and the entry it refused is `terminal_failure` —
    so no later pass can retry it and no later pass can produce evidence that the
    policy lifted. The `attempted > 0` arm nevertheless treated any attempted
    refusal as superseding the record, so ONE later `503` on an unrelated entry
    rewrote it as `ok`, and the box read `capture: OK (0 queued)` with the capture
    still unfiled and never retried — the same false PASS the health-line guard
    exists to prevent, one layer below it.

    MUTATION THAT REDS THIS: drop `_STANDING_REFUSAL_REASONS` from the
    `prior_is_standing` test in `_record_capture_status`.
    """
    from tortoise.capture_spool import capture_health_line

    write_spool_entry(tmp_path, _snapshot("sess-standing"))
    flush_spool(tmp_path, _refusing(409, POLICY_409_BODY, []), now=1000.0)
    assert read_capture_status(tmp_path).get("reason") == CAPTURE_RECORDING_DISABLED_CODE

    # A LATER pass meets an unrelated transient failure on a DIFFERENT entry.
    write_spool_entry(tmp_path, _snapshot("sess-unrelated"))
    flush_spool(tmp_path, _refusing(503, json.dumps({"detail": "boom"}), []),
                now=2000.0)

    recorded = read_capture_status(tmp_path)
    assert recorded.get("state") == "blocked", (
        "an unrelated 503 erased the standing policy block "
        f"({recorded}) — the terminal capture is then invisible and unreachable")
    assert recorded.get("reason") == CAPTURE_RECORDING_DISABLED_CODE
    assert "recording disabled" in capture_health_line(
        tmp_path, api_key="tt_test").line


def test_a_pass_that_only_QUARANTINED_says_no_deferrals_not_no_refusals(
        capsys, tmp_path, monkeypatch) -> None:
    """The summary line must not deny a refusal it records on the same line.

    MEASURED DEFECT THIS PINS: the terminal arm returns before any counting, so a
    pass whose only outcome is a quarantine renders
    `deferred 0 (no refusals), …, discarded 1` — "no refusals" beside
    `discarded 1`, on the operator line, which is the self-contradicting text
    class #14700 exists to remove. The empty case now says `no deferrals`.

    MUTATION THAT REDS THIS: restore `no refusals` in `refusal_code_list`.
    """
    import tortoise.__main__ as cli
    from tortoise import capture_spool as spool

    summary = spool.FlushSummary(
        attempted=1, deferred=0, skipped=0,
        discarded=[{"session_id": "sess-q", "reason": "http_rejected",
                    "detail": "HTTP 409 code=capture_recording_disabled: …"}],
    )
    monkeypatch.setattr(spool, "flush_spool", lambda *_a, **_k: summary)
    monkeypatch.setattr(spool, "spool_dir", lambda *_a, **_k: tmp_path)
    monkeypatch.setenv("TORTOISE_CAPTURE", "1")

    assert cli._cmd_session_drain("tt_test", "https://api.example") == 0
    err = capsys.readouterr().err
    line = next(row for row in err.splitlines()
                if row.startswith("spool drain: filed"))
    assert "deferred 0 (no deferrals)" in line, line
    assert "discarded 1" in line, line
    assert "no refusals" not in line, line


def test_a_TERMINAL_conflict_a_peer_FILED_is_not_recorded(tmp_path: Path) -> None:
    """A terminal refusal that a concurrent writer RESOLVED is not the box's state.

    MEASURED DEFECT THIS PINS: the terminal arm decided BEFORE the
    `_entry_is_filed` re-read, so a peer that filed the same content during our
    POST window still got a `discarded.jsonl` record, a `terminal_failure` marker
    on an entry that is already on the server, and `status.json` = `blocked` for a
    pass that recovered — the exact rule the DEFERRED conflict already states.

    MUTATION THAT REDS THIS: move the terminal handling above the
    `_entry_is_filed(pending)` guard (its pre-review position).
    """
    from tortoise.capture_spool import _entry_is_filed, _finite_instant, _meta_path

    sid = "sess-peer-filed"
    write_spool_entry(tmp_path, _snapshot(sid))

    def peer_files_during_the_post(_payload: dict) -> PostOutcome:
        meta = read_spool_meta(tmp_path, sid)
        assert meta is not None
        meta["filed_key"] = meta["capture_key"]
        meta["filed_lane"] = meta.get("capture_lane")
        meta["filed_stamp"] = _finite_instant(meta.get("client_captured_at"))
        assert _entry_is_filed(meta), "fixture must really look filed"
        _meta_path(tmp_path, sid).write_text(json.dumps(meta), encoding="utf-8")
        return PostOutcome(ok=False, status=409, detail=POLICY_409_BODY)

    summary = flush_spool(tmp_path, peer_files_during_the_post, now=1000.0)

    assert summary.discarded == [], (
        "a resolved race was recorded as a permanent refusal")
    assert summary.conflict_skipped == 1
    meta = read_spool_meta(tmp_path, sid)
    assert meta is not None and "terminal_failure" not in meta, (
        "a resolved race marked the entry terminal — it will never be retried")
    recorded = read_capture_status(tmp_path)
    assert (recorded or {}).get("state") != "blocked", (
        f"a resolved race painted the box BLOCKED ({recorded})")


def test_a_FILED_capture_RE_ARMS_the_entries_the_policy_parked(tmp_path: Path) -> None:
    """A 2xx re-arms what the policy parked — the recovery the terminal arm took away.

    Before the typed arm the same `409` was charged to `attempts`, so a brief policy
    outage recovered BY ITSELF on the next pass. Terminalising it removed that half:
    `reset_terminal_entries` has no other caller, so the capture waited on a human
    running `session drain --retry-terminal` — and the line telling them to vanished
    from `status.json` as soon as one capture filed. A pass that FILED is the server
    accepting captures again, so the entries its refusal parked are filable.

    ⛔ NARROW BY DESIGN: only `capture_recording_disabled`. A `too_large` / torn-log
    marker is a property of the CONTENT, and a 2xx for a different entry says nothing
    about it.

    MUTATION THAT REDS THIS: delete the `rearm_policy_parked_entries` call after the
    loop — the marker survives, `attempts` stays 1, and the next pass files nothing.
    """
    from tortoise.capture_spool import count_pending_captures

    write_spool_entry(tmp_path, _snapshot("sess-409-parked"))
    posts: list[dict] = []
    flush_spool(tmp_path, _refusing(409, POLICY_409_BODY, posts), now=1000.0)
    parked = read_spool_meta(tmp_path, "sess-409-parked")
    assert parked is not None and parked.get("terminal_failure"), parked
    assert count_pending_captures(tmp_path) == 0

    # Recording comes back ON and a NEW capture files. That 2xx is the proof.
    write_spool_entry(tmp_path, _snapshot("sess-409-fresh"))

    def ok(payload: dict) -> PostOutcome:
        posts.append(dict(payload))
        return PostOutcome(ok=True, status=200, detail="")

    summary = flush_spool(tmp_path, ok, now=10**6)
    assert summary.filed == 1, summary

    parked = read_spool_meta(tmp_path, "sess-409-parked")
    assert parked is not None
    assert "terminal_failure" not in parked, (
        "the parked capture is still terminal after a successful filing pass — its "
        f"only remedy is a CLI flag: {parked}")
    # ⛔ THE BACKOFF IS **NOT** RESET (review finding): the proof is box-wide, the
    # refusal may not be (a per-graph body), so zeroing the window would re-POST a
    # still-refused entry on EVERY filing pass and append a duplicate ledger line
    # each time. Kept, the retry rides its own growing clock.
    assert int(parked.get("attempts") or 0) >= 1, parked
    assert float(parked.get("next_attempt_at_ms") or 0) > 0.0, parked
    assert count_pending_captures(tmp_path) == 1

    # …and the NEXT pass files it, with no operator involved.
    again = flush_spool(tmp_path, ok, now=10**7)
    assert again.filed == 1, again
    assert count_pending_captures(tmp_path) == 0
    assert read_capture_status(tmp_path).get("state") == "ok"


def test_a_pass_that_BREAKS_EARLY_still_sees_the_parked_set(tmp_path: Path) -> None:
    """The parked count is a WHOLE-SPOOL scan, not a prefix of the pass loop.

    The pass-start `policy_parked` feeds the RE-ARM (and the record-time carry
    re-asks), and a pass that stops early — a capacity refusal is the routine one —
    `break`s out of the loop. Collected
    per-iteration, the count was then whatever the pass had walked so far: zero as
    soon as the break came before the parked entry, which disabled the carry and
    let the next pass write `ok` with the capture still terminal. This is also the
    one shape where the two legs disagreed about one shared `status.json` (the Pi
    leg pre-scans).

    MUTATION THAT REDS THIS: move the collection back inside the `while` loop —
    `quote` becomes `capture_capacity_saturated` and the third pass writes `ok`.
    """
    from tortoise.capture_spool import (
        CAPTURE_CAPACITY_CODE,
        capture_health_line,
    )

    # A NEWER parked entry sorts BEHIND an older head entry (`_age_key`), so the
    # capacity stop below meets the head first and breaks before reaching it.
    write_spool_entry(tmp_path, _snapshot("a-head"))
    write_spool_entry(tmp_path, _snapshot("zzz-policy"))
    parked_pass = flush_spool(
        tmp_path,
        lambda payload: (
            PostOutcome(ok=False, status=409, detail=POLICY_409_BODY)
            if payload.get("session_id") == "zzz-policy"
            else PostOutcome(ok=True, status=200, detail="")),
        now=1000.0)
    assert parked_pass.filed == 1 and len(parked_pass.discarded) == 1, parked_pass
    assert read_capture_status(tmp_path).get("reason") == CAPTURE_RECORDING_DISABLED_CODE

    # A new capture arrives OLDER than the parked one (`write_spool_entry` stamps
    # `updated_at` from the current clock, so age is written explicitly).
    fresh = _snapshot("a0-new")
    write_spool_entry(tmp_path, fresh)
    meta = read_spool_meta(tmp_path, "a0-new")
    assert meta is not None
    meta["updated_at"] = "2000-01-01T00:00:00Z"
    from tortoise.capture_spool import _write_meta
    _write_meta(tmp_path, meta)

    capacity_pass = flush_spool(
        tmp_path,
        _refusing(429, CAPACITY_429_BODY, []),
        now=10**6, sleep=lambda _seconds: None)
    assert capacity_pass.capacity is not None, capacity_pass
    assert capacity_pass.capacity.get("code") == CAPTURE_CAPACITY_CODE
    assert capacity_pass.filed == 0
    assert capacity_pass.policy_parked == 1, (
        "the early break truncated the parked count — the carry is disabled and the "
        f"parked capture is about to become invisible: {capacity_pass.policy_parked}")

    recorded = read_capture_status(tmp_path)
    assert recorded.get("reason") == CAPTURE_RECORDING_DISABLED_CODE, recorded
    assert recorded.get("status") == 409, recorded

    # …and the pass after it still cannot turn the record into `ok`.
    again = flush_spool(tmp_path, _refusing(503, "upstream failed", []), now=10**7)
    assert again.filed == 0
    recorded = read_capture_status(tmp_path)
    assert recorded.get("state") == "blocked", recorded
    assert "recording disabled" in capture_health_line(
        tmp_path, api_key="tt_test").line


def test_the_re_arm_is_NARROW_content_shaped_terminal_markers_survive(
        tmp_path: Path) -> None:
    """Only the POLICY class is re-armed — the assertion the docstrings promise.

    A `terminal_failure` whose `reason` is content-shaped (`entry_too_large`, a torn
    turn log, a permanent 4xx) is a property of THAT payload, and a 2xx for a
    different entry says nothing about it: re-arming it would re-POST content the
    server refused forever, and grow `discarded.jsonl` on every filing pass.

    ⛔ THE CALLEE IS DRIVEN DIRECTLY, with both ids handed to it (review finding).
    Through `flush_spool` the list it receives is ALREADY filtered by the caller's
    pre-scan, so widening the callee's guard alone could never be observed — the row
    would pass on the very mutation it named, which is the "a guard that cannot
    fail" class this PR exists to remove. Calling it with a content-shaped id makes
    the callee's own `code` test the thing under test.

    MUTATION THAT REDS THIS: widen the callee's guard in
    `rearm_policy_parked_entries` to `if marker is None: continue` — the
    content-shaped marker is cleared too.
    """
    from tortoise.capture_spool import (
        DISCARD_ENTRY_TOO_LARGE,
        _quarantine_entry,
        rearm_policy_parked_entries,
    )

    write_spool_entry(tmp_path, _snapshot("sess-409-policy"))
    write_spool_entry(tmp_path, _snapshot("sess-too-large"))
    flush_spool(tmp_path, _refusing(409, POLICY_409_BODY, []), now=1000.0)
    big = read_spool_meta(tmp_path, "sess-too-large")
    assert big is not None
    # The CONTENT-shaped marker: the same writer, no `code` (the legacy shape too).
    _quarantine_entry(tmp_path, big, DISCARD_ENTRY_TOO_LARGE,
                      "entry exceeds the write bound", 1000.0)
    assert read_spool_meta(tmp_path, "sess-too-large")["terminal_failure"]["reason"] \
        == DISCARD_ENTRY_TOO_LARGE

    # The callee, handed BOTH ids — the caller's pre-scan is covered by the
    # end-to-end rows beside this one.
    cleared = rearm_policy_parked_entries(
        tmp_path, ["sess-409-policy", "sess-too-large"])
    assert cleared == 1, "exactly one of the two markers is the policy class"

    write_spool_entry(tmp_path, _snapshot("sess-fresh"))

    def ok(payload: dict) -> PostOutcome:
        return PostOutcome(ok=True, status=200, detail="")

    summary = flush_spool(tmp_path, ok, now=10**6)
    # The direct call above already re-armed the POLICY entry, so this pass may file
    # it too; what matters here is that it FILED (the re-arm's evidence) and that the
    # content-shaped marker was left alone.
    assert summary.filed >= 1, summary

    policy = read_spool_meta(tmp_path, "sess-409-policy")
    assert policy is not None and "terminal_failure" not in policy, policy
    big = read_spool_meta(tmp_path, "sess-too-large")
    assert big is not None and big.get("terminal_failure", {}).get("reason") \
        == DISCARD_ENTRY_TOO_LARGE, (
        "a content-shaped terminal marker was re-armed by an unrelated filing — the "
        f"server will refuse it again, forever: {big}")


def test_the_carry_asks_AGAIN_when_a_PEER_parks_inside_the_pass_window(
        tmp_path: Path) -> None:
    """The parked evidence is re-derived at record time, not taken from pass start.

    `summary.policy_parked` is the PASS-START view the RE-ARM needs (a pass must not
    re-arm the entries it just parked). Using it as the CARRY's evidence made the
    gate compare two different moments, and the record is written at pass END: a
    peer that parks an entry INSIDE our pass window — a targeted pass takes no
    claim, so this needs no contention — left our pass publishing 0 while the
    standing reason was still true, so the carry was skipped and the record erased.
    The entry is terminal, so no later pass can re-observe a `409`: the capture is
    parked for good behind `capture: OK`.

    The window opens when the record is standing and nothing is parked AT PASS
    START — a human `--retry-terminal` re-arm does exactly that — and a peer parks
    a fresh entry while our pass is attempting.

    MUTATION THAT REDS THIS: gate the carry on `summary.policy_parked > 0` instead
    of a fresh `policy_parked_ids(root)` — the record becomes `ok`.
    """
    from tortoise.capture_spool import (
        DISCARD_HTTP_REJECTED,
        _quarantine_entry,
        capture_health_line,
        policy_parked_ids,
        reset_terminal_entries,
    )

    write_spool_entry(tmp_path, _snapshot("sess-head"))
    flush_spool(tmp_path, _refusing(409, POLICY_409_BODY, []), now=1000.0)
    assert read_capture_status(tmp_path).get("reason") == CAPTURE_RECORDING_DISABLED_CODE

    # The human re-arm the runbook documents: the parked set is gone, the record is
    # still standing (nothing has FILED, so nothing has proved the policy lifted).
    assert reset_terminal_entries(tmp_path) == 1
    assert policy_parked_ids(tmp_path) == []
    assert read_capture_status(tmp_path).get("reason") == CAPTURE_RECORDING_DISABLED_CODE

    def post(payload: dict) -> PostOutcome:
        # A PEER parks a NEW entry the moment our pass makes its attempt — the same
        # shared spool, seen from another process.
        write_spool_entry(tmp_path, _snapshot("sess-peer-parked"))
        _quarantine_entry(
            tmp_path, read_spool_meta(tmp_path, "sess-peer-parked") or {},
            DISCARD_HTTP_REJECTED, "HTTP 409 code=capture_recording_disabled: off",
            2000.0, code=CAPTURE_RECORDING_DISABLED_CODE)
        return PostOutcome(ok=False, status=503, detail="upstream failed")

    summary = flush_spool(tmp_path, post, now=10**6)
    assert summary.filed == 0, summary
    assert summary.policy_parked == 0, (
        "precondition: the pass-start view cannot contain the peer's entry")
    assert policy_parked_ids(tmp_path), "precondition: the peer's entry IS parked"

    recorded = read_capture_status(tmp_path)
    assert recorded.get("state") == "blocked", (
        "the carry trusted a pass-start snapshot and erased a standing block whose "
        f"evidence a peer added mid-pass: {recorded}")
    assert recorded.get("reason") == CAPTURE_RECORDING_DISABLED_CODE, recorded
    assert "recording disabled" in capture_health_line(
        tmp_path, api_key="tt_test").line


def test_a_STILL_refused_parked_entry_does_not_OSCILLATE_on_every_filing_pass(
        tmp_path: Path) -> None:
    """A re-arm must not turn into a re-POST/terminalise loop.

    The evidence that re-arms (`filed > 0`) is BOX-WIDE; the policy refusal need
    not be — the graph-layer body names a graph id, so one spool can hold captures
    for a refused graph and a served one. With the backoff reset on every re-arm,
    a parked entry was re-POSTed (and re-recorded in `discarded.jsonl`) on EVERY
    filing pass, `attempts` pinned at 1 and the exponential damping that used to
    slow that down gone: measured 4 ledger lines after 3 cycles, and the runbook
    grades `X > 0` as FAIL. Keeping the window is the damping.

    MUTATION THAT REDS THIS: pass `reset_backoff=True` (or drop the kwarg) in
    `rearm_policy_parked_entries` — the second pass charges the parked entry again
    and `read_discards` grows.
    """
    write_spool_entry(tmp_path, _snapshot("sess-409-parked"))

    def per_session(payload: dict) -> PostOutcome:
        if payload.get("session_id") == "sess-409-parked":
            return PostOutcome(ok=False, status=409, detail=POLICY_409_BODY)
        return PostOutcome(ok=True, status=200, detail="")

    # Pass 1 parks it (409) and files nothing.
    first = flush_spool(tmp_path, per_session, now=1000.0)
    assert first.filed == 0 and len(first.discarded) == 1, first
    assert len(read_discards(tmp_path)) == 1

    # Passes 2 and 3 each FILE a new capture — the box-wide proof — while the
    # parked entry is still refused. The window the quarantine armed has not
    # elapsed each time, so it is never re-attempted, never re-recorded.
    for i, now in enumerate((2000.0, 3000.0)):
        write_spool_entry(tmp_path, _snapshot(f"sess-409-fresh-{i}"))
        summary = flush_spool(tmp_path, per_session, now=now)
        assert summary.filed == 1, summary
        meta = read_spool_meta(tmp_path, "sess-409-parked")
        assert meta is not None and "terminal_failure" not in meta, (
            "the parked entry was not re-armed by a filing pass")

    assert len(read_discards(tmp_path)) == 1, (
        "a filing pass re-charged the still-refused entry — the loop is back: "
        f"{[r['session_id'] for r in read_discards(tmp_path)]}")


def test_the_standing_carry_is_RELEASED_when_the_parked_evidence_is_GONE(
        tmp_path: Path) -> None:
    """A standing record must not outlive the parked set it describes.

    The carry is gated on the RECORD-TIME scan (`policy_parked_ids(root)`): entries
    still carrying a `terminal_failure.code == capture_recording_disabled` marker,
    where `None` (the scan could not run) HOLDS it and only a positive zero releases
    it. Without that gate the record could ONLY be released by a filing,
    so the runbook's own remedy (a human `--retry-terminal` re-arm) followed by a
    genuine `402` left the box printing `BLOCKED (n queued, 409 recording disabled)`
    — enable recording SERVER-side first — for a quota refusal, indefinitely.

    MUTATION THAT REDS THIS: drop the parked-evidence clause from the carry guard in
    `_record_capture_status` (the `parked_now` gate, NOT the pass-start
    `summary.policy_parked` the re-arm reads) — `reason` stays
    `capture_recording_disabled` after the re-arm.
    """
    from tortoise.capture_spool import reset_terminal_entries

    write_spool_entry(tmp_path, _snapshot("sess-409-parked"))
    flush_spool(tmp_path, _refusing(409, POLICY_409_BODY, []), now=1000.0)
    assert read_capture_status(tmp_path).get("reason") == CAPTURE_RECORDING_DISABLED_CODE

    # The operator applies the documented remedy: every terminal marker is cleared.
    assert reset_terminal_entries(tmp_path) == 1

    # …and the box is now refused for a DIFFERENT reason — a genuine quota block.
    quota_body = json.dumps({"code": "quota_exceeded",
                             "message": "your plan allowance is exhausted"})
    summary = flush_spool(tmp_path, _refusing(402, quota_body, []), now=10**6)
    assert summary.quota is not None and summary.filed == 0, summary
    assert summary.policy_parked == 0, summary

    recorded = read_capture_status(tmp_path)
    assert recorded.get("reason") == "quota_exceeded", (
        "the stale policy cause outlived the parked set it described — the operator "
        f"is told to enable recording for a quota block: {recorded}")
    assert recorded.get("status") == 402, recorded


def test_a_MOMENTARY_refusal_cannot_SUPERSEDE_the_standing_policy_record(
        tmp_path: Path) -> None:
    """The standing record is decided BEFORE the chain, not inside one arm.

    `status.json` has ONE `reason` slot, so a pass whose only attempt was a `402`
    (or a `429`, or a recordable untyped `409`) — nothing filed — used to REPLACE
    `capture_recording_disabled` with its own momentary cause. The NEXT pass that
    attempted anything and filed nothing then read a non-standing reason, fell to
    the `ok` arm, and reported a healthy box while the capture the policy parked
    was still terminal and never retried: the same false PASS, one pass later, and
    reachable through the three arms ABOVE the one the P1 fix patched.

    ⛔ A momentary refusal met in the same window is NOT lost: it is this pass's
    observation (the drain line's `deferred N (code=…)`, `FlushSummary.quota`), and
    the record is the box's END state — which is blocked either way.

    MUTATION THAT REDS THIS: move the standing carry back inside the
    `attempted > 0` arm — `reason` becomes `quota_exceeded` and then `ok`.
    """
    from tortoise.capture_spool import capture_health_line

    write_spool_entry(tmp_path, _snapshot("sess-409-parked"))
    flush_spool(tmp_path, _refusing(409, POLICY_409_BODY, []), now=1000.0)
    assert read_capture_status(tmp_path).get("state") == "blocked"

    quota_body = json.dumps({"code": "quota_exceeded",
                             "message": "your plan allowance is exhausted"})
    write_spool_entry(tmp_path, _snapshot("sess-409-quota"))
    quota_pass = flush_spool(tmp_path, _refusing(402, quota_body, []), now=10**6)
    assert quota_pass.quota is not None, (
        "precondition: the 402 must have been classified as a quota refusal")
    assert quota_pass.filed == 0

    recorded = read_capture_status(tmp_path)
    assert recorded is not None, "the 402 pass deleted the box's record"
    assert recorded.get("state") == "blocked", recorded
    assert recorded.get("status") == 409, (
        f"a momentary 402 superseded the standing policy 409: {recorded}")
    assert recorded.get("reason") == CAPTURE_RECORDING_DISABLED_CODE, recorded

    # …and the pass AFTER it cannot turn that into `ok` either.
    write_spool_entry(tmp_path, _snapshot("sess-409-again"))
    again = flush_spool(tmp_path, _refusing(503, "upstream failed", []), now=10**7)
    assert again.filed == 0
    recorded = read_capture_status(tmp_path)
    assert recorded.get("state") == "blocked", recorded
    assert recorded.get("reason") == CAPTURE_RECORDING_DISABLED_CODE, recorded
    health = capture_health_line(tmp_path, api_key="tt_test")
    assert health.state == "blocked", health
    assert "recording disabled" in health.line, health.line


def test_the_pi_leg_CARRIES_the_standing_refusal_and_RE_ARMS_what_filed(
        tmp_path: Path) -> None:
    """The same two rules on `tortoise-capture.ts`, against ONE shared spool.

    `status.json` is shared, so a leg that carried and a leg that did not would make
    the parked capture's fate depend on which harness happened to drain next. Two
    rules are proved here through the REAL extension (a fake `pi`, stub fetch, temp
    spool):

    1. CARRY — a pass whose only attempt is a `503` (nothing filed) must NOT overwrite
       the policy `409`'s record with `ok`.
    2. RE-ARM — a pass that FILES re-arms the entries the policy parked.

    MUTATION THAT REDS (1): restore the unconditional `{version: 1, state: "ok"}` in
    `recordOutcome`'s `summary.attempted > 0` arm. MUTATION THAT REDS (2): delete the
    `rearmPolicyParkedEntries` call at the end of `flushSpool`.
    """
    node = _node_that_can_strip_ts()
    ext = (REPO / "tortoise" / "pi-hooks" / "tortoise-capture.ts").as_uri()
    driver = tmp_path / "capture-409-carry.mjs"
    driver.write_text(
        f'import {{ flushSpool, writeSpoolEntry, readSpoolEntry, readCaptureStatus,'
        f' captureHealthLine, rearmPolicyParkedEntries, quarantineEntry, keyFingerprint }} from "{ext}";\n'
        f'import tortoiseCapture from "{ext}";\n'
        "import { mkdtempSync } from 'node:fs';\n"
        "import { tmpdir } from 'node:os';\n"
        "import { join } from 'node:path';\n"
        "const cfg = { apiUrl: 'https://h', apiKey: 'tt_test',\n"
        "  destination: { endpoint: 'https://h', org_id: null, graph_id: null, org_asserted: false } };\n"
        "const snap = (id) => ({ sessionId: id,\n"
        "  turns: [{ role: 'user', content: 'hi' }], source: 't.jsonl',\n"
        "  machineId: 'm'.repeat(64),\n"
        "  destination: { endpoint: 'https://h', org_id: null, graph_id: null, org_asserted: false },\n"
        "  credentialFingerprint: keyFingerprint('tt_test') });\n"
        "const refuse = (status, whatever) => (url) =>\n"
        "  Promise.resolve(String(url).endsWith('/install-probe')\n"
        "    ? { ok: true, status: 200, json: async () => ({}) }\n"
        "    : { ok: false, status, json: async () => whatever });\n"
        "const ok200 = async () => ({ ok: true, status: 200, json: async () => ({}) });\n"
        "const POLICY = { detail: { code: 'capture_recording_disabled',\n"
        "  message: 'Session recording is disabled for this team.' } };\n"
        "const env = { TORTOISE_API_KEY: 'tt_test', TORTOISE_API_URL: 'https://h',\n"
        "  TORTOISE_CLI: '', TORTOISE_SRC_DIR: '', PYTHON_BIN: '' };\n"
        "const run = async (dir, home, fetchImpl) => {\n"
        "  const handlers = {};\n"
        "  const pi = { on(ev, fn) { handlers[ev] = fn; } };\n"
        "  tortoiseCapture(pi, { fetchImpl, env,\n"
        "    configPath: '/nonexistent/tortoise-config.json', spoolDir: dir,\n"
        "    home, sweepImpl: () => {} });\n"
        "  const lines = [];\n"
        "  const original = console.log;\n"
        "  console.log = (...args) => { lines.push(args.map(String).join(' ')); };\n"
        "  try {\n"
        "    await handlers.session_shutdown({ reason: 'quit' },\n"
        "      { sessionId: 'live', entries: [] });\n"
        "  } finally { console.log = original; }\n"
        "  return lines;\n"
        "};\n"
        "const out = {};\n"
        "{\n"
        "  const dir = mkdtempSync(join(tmpdir(), 'cap409-carry-'));\n"
        "  const home = mkdtempSync(join(tmpdir(), 'cap409-carry-home-'));\n"
        "  writeSpoolEntry(dir, snap('sess-parked'));\n"
        "  await run(dir, home, refuse(409, POLICY));\n"
        "  out.afterPolicy = readCaptureStatus(dir) || null;\n"
        "  writeSpoolEntry(dir, snap('sess-new'));\n"
        "  await run(dir, home, refuse(402, { detail: { code: 'quota_exceeded' } }));\n"
        "  out.afterQuota = readCaptureStatus(dir) || null;\n"
        "  const lines = await run(dir, home, refuse(503, { detail: 'upstream' }));\n"
        "  out.afterFail = readCaptureStatus(dir) || null;\n"
        "  out.line = captureHealthLine(dir, { apiKey: 'tt_test' }).line;\n"
        "  out.lines = lines.filter((l) => l.includes('spool flush ('));\n"
        "}\n"
        "{\n"
        "  const dir = mkdtempSync(join(tmpdir(), 'cap409-rearm-'));\n"
        "  writeSpoolEntry(dir, snap('sess-parked'));\n"
        "  await flushSpool(cfg, { dir, fetchImpl: refuse(409, POLICY), now: 1000 });\n"
        "  const before = readSpoolEntry(dir, 'sess-parked') || {};\n"
        "  writeSpoolEntry(dir, snap('sess-fresh'));\n"
        "  const second = await flushSpool(cfg, { dir, fetchImpl: ok200, now: 1e9 });\n"
        "  const after = readSpoolEntry(dir, 'sess-parked') || {};\n"
        "  out.rearm = { filed: second.filed,\n"
        "    before: before.terminal_failure ? before.terminal_failure.reason : null,\n"
        "    after: after.terminal_failure ? after.terminal_failure.reason : null,\n"
        "    attempts: after.attempts || 0, window: after.next_attempt_at_ms || 0 };\n"
        "}\n"
        "{\n"
        "  // A TARGETED pass (`onlySessionId`) that FILES — `session_shutdown` runs\n"
        "  // exactly this shape before its general pass. It must still see, and\n"
        "  // re-arm, the parked set: collecting behind the filter left the parked\n"
        "  // capture terminal while its 2xx cleared the standing record.\n"
        "  const dir = mkdtempSync(join(tmpdir(), 'cap409-targeted-'));\n"
        "  writeSpoolEntry(dir, snap('sess-parked'));\n"
        "  await flushSpool(cfg, { dir, fetchImpl: refuse(409, POLICY), now: 1000 });\n"
        "  writeSpoolEntry(dir, snap('sess-live'));\n"
        "  const targeted = await flushSpool(cfg, { dir, onlySessionId: 'sess-live',\n"
        "    fetchImpl: ok200, now: 1e9 });\n"
        "  const parkedAfter = readSpoolEntry(dir, 'sess-parked') || {};\n"
        "  out.targeted = { filed: targeted.filed, policyParked: targeted.policyParked || 0,\n"
        "    marker: parkedAfter.terminal_failure ? parkedAfter.terminal_failure.reason : null };\n"
        "}\n"
        "{\n"
        "  // The CARRY IS RELEASED when the parked set is gone (a human re-arm), so a\n"
        "  // later 402 records ITSELF instead of the stale policy cause.\n"
        "  const dir = mkdtempSync(join(tmpdir(), 'cap409-release-'));\n"
        "  const home = mkdtempSync(join(tmpdir(), 'cap409-release-home-'));\n"
        "  writeSpoolEntry(dir, snap('sess-parked'));\n"
        "  await run(dir, home, refuse(409, POLICY));\n"
        "  rearmPolicyParkedEntries(dir, ['sess-parked']);\n"
        "  out.afterRearm = readCaptureStatus(dir) || null;\n"
        "  writeSpoolEntry(dir, snap('sess-quota'));\n"
        "  await run(dir, home, refuse(402, { detail: { code: 'quota_exceeded' } }));\n"
        "  out.afterReleasedQuota = readCaptureStatus(dir) || null;\n"
        "}\n"
        "{\n"
        "  // NARROW: a content-shaped terminal marker is NOT re-armed by a filing.\n"
        "  const dir = mkdtempSync(join(tmpdir(), 'cap409-narrow-'));\n"
        "  writeSpoolEntry(dir, snap('sess-parked'));\n"
        "  writeSpoolEntry(dir, snap('sess-big'));\n"
        "  await flushSpool(cfg, { dir, fetchImpl: refuse(409, POLICY), now: 1000 });\n"
        "  quarantineEntry(dir, readSpoolEntry(dir, 'sess-big'), 'entry_too_large',\n"
        "    'over the write bound', 1000);\n"
        "  writeSpoolEntry(dir, snap('sess-fresh'));\n"
        "  await flushSpool(cfg, { dir, fetchImpl: ok200, now: 1e9 });\n"
        "  const p = readSpoolEntry(dir, 'sess-parked') || {};\n"
        "  const b = readSpoolEntry(dir, 'sess-big') || {};\n"
        "  out.narrow = { policy: p.terminal_failure ? p.terminal_failure.reason : null,\n"
        "    content: b.terminal_failure ? b.terminal_failure.reason : null };\n"
        "}\n"        "{\n"
        "  // The CARRY asks the SPOOL again at record time: a peer that parks an\n"
        "  // entry inside our pass window must not make the gate conclude the\n"
        "  // evidence is gone. The window opens when the record stands and nothing\n"
        "  // is parked at pass start (a human re-arm), and a peer parks mid-POST.\n"
        "  const dir = mkdtempSync(join(tmpdir(), 'cap409-window-'));\n"
        "  const home = mkdtempSync(join(tmpdir(), 'cap409-window-home-'));\n"
        "  writeSpoolEntry(dir, snap('sess-head'));\n"
        "  await run(dir, home, refuse(409, POLICY));\n"
        "  rearmPolicyParkedEntries(dir, ['sess-head']);\n"
        "  // A pending entry for THIS pass to attempt: `sess-head` is re-armed but its\n"
        "  // quarantine window has not elapsed (the automatic re-arm keeps it), so the\n"
        "  // pass would otherwise write nothing and evaluate no gate.\n"
        "  writeSpoolEntry(dir, snap('sess-work'));\n"
        "  const peerPark = () => {\n"
        "    const m = readSpoolEntry(dir, 'sess-head') || {};\n"
        "    quarantineEntry(dir, m, 'http_rejected', 'HTTP 409', 1e9,\n"
        "      undefined, 'capture_recording_disabled');\n"
        "  };\n"
        "  const handlers = {};\n"
        "  const pi = { on(ev, fn) { handlers[ev] = fn; } };\n"
        "  tortoiseCapture(pi, {\n"
        "    fetchImpl: (url) => {\n"
        "      // Park the peer's entry on the CAPTURE POST itself, never on the\n"
        "      // install probe — i.e. strictly INSIDE the pass window, after the\n"
        "      // pass-start scan has already run.\n"
        "      if (String(url).endsWith('/install-probe')) {\n"
        "        return Promise.resolve({ ok: true, status: 200, json: async () => ({}) });\n"
        "      }\n"
        "      peerPark();\n"
        "      return Promise.resolve({ ok: false, status: 503,\n"
        "        json: async () => ({ detail: 'upstream' }) }); },\n"
        "    env, configPath: '/nonexistent/tortoise-config.json', spoolDir: dir,\n"
        "    home, sweepImpl: () => {} });\n"
        "  try {\n"
        "    await handlers.session_shutdown({ reason: 'quit' },\n"
        "      { sessionId: 'live', entries: [] });\n"
        "  } catch { /* the refusal path is what we are testing */ }\n"
        "  // The extension's drain is fire-and-forget (`void flushSpool(...).then`),\n"
        "  // so give its microtasks the turn they need before reading the record.\n"
        "  await new Promise((r) => setTimeout(r, 250));\n"
        "  const work = readSpoolEntry(dir, 'sess-work') || {};\n"
        "  out.window = readCaptureStatus(dir) || null;\n"
        "  out.windowAttempts = work.attempts || 0;\n"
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

    # 0. The P1 fix must be DECIDED BEFORE the chain: a pass whose only attempt is a
    #    402 (nothing filed) cannot supersede the standing record with its own cause,
    #    because the next pass would then see a NON-standing reason and write `ok`
    #    while the parked capture was still terminal and never retried.
    #    MUTATION THAT REDS THIS: put the standing carry back inside the
    #    `summary.attempted > 0` arm only — `reason` becomes `quota_exceeded` here.
    quota = out["afterQuota"]
    assert quota is not None, "the 402 pass deleted the box's record"
    assert quota["state"] == "blocked", quota
    assert quota.get("status") == 409, quota
    assert quota.get("reason") == CAPTURE_RECORDING_DISABLED_CODE, quota

    # 1. CARRY — the 503 pass filed nothing, so the policy record stands.
    assert out["afterPolicy"]["state"] == "blocked", out["afterPolicy"]
    after = out["afterFail"]
    assert after is not None, "the 503 pass deleted the box's record"
    assert after["state"] == "blocked", after
    assert after.get("status") == 409, after
    assert after.get("reason") == CAPTURE_RECORDING_DISABLED_CODE, after
    assert "recording disabled" in out["line"], out["line"]
    assert "BLOCKED" in out["line"], out["line"]

    # 1b. A TARGETED pass files too, and must see + re-arm the parked set.
    #     MUTATION THAT REDS THIS: move `policyParked.push` back inside the
    #     `terminalMarker` branch (below the `onlySessionId` filter) — the count
    #     becomes 0, nothing is re-armed, and the shutdown shape ships the false PASS.
    targeted = out["targeted"]
    assert targeted["filed"] == 1, targeted
    assert targeted["policyParked"] == 1, targeted
    assert targeted["marker"] is None, (
        "a TARGETED pass filed and left the parked capture terminal — its 2xx then "
        f"clears the standing record: {targeted}")

    # 1c. The CARRY IS RELEASED once the parked set is gone (a human re-arm):
    #     the next refusal records ITSELF instead of the stale policy cause.
    #     MUTATION THAT REDS THIS: drop the parked-evidence clause from the Pi
    #     leg's carry guard — the RECORD-TIME `parkedNow` test
    #     (`parkedNow === undefined || parkedNow > 0`), NOT the pass-start
    #     `summary.policyParked`, which the record-time fix removed — then
    #     `reason` stays `capture_recording_disabled` forever.
    assert out["afterRearm"]["reason"] == CAPTURE_RECORDING_DISABLED_CODE, out["afterRearm"]
    released = out["afterReleasedQuota"]
    assert released is not None and released["reason"] == "quota_exceeded", (
        "the stale policy cause outlived the parked set it described: "
        f"{released}")
    assert released.get("status") == 402, released

    # 1d. NARROW — a content-shaped marker survives the same filing pass.
    narrow = out["narrow"]
    assert narrow["policy"] is None, narrow
    assert narrow["content"] == "entry_too_large", (
        "the re-arm cleared a marker that is a property of the CONTENT — the "
        f"server will refuse it again forever: {narrow}")

    # 1e. The CARRY asks the SPOOL again at record time, so a peer that parks an
    #     entry inside the pass window cannot make the gate conclude "gone".
    #     MUTATION THAT REDS THIS: gate on `summary.policyParked` — the record
    #     becomes `{"state":"ok"}` with the parked entry still terminal.
    window = out["window"]
    assert window is not None, "the pass deleted the record"
    assert window.get("state") == "blocked", (
        "the Pi leg erased a standing block whose evidence a peer added mid-pass: "
        f"{window}")
    assert window.get("reason") == CAPTURE_RECORDING_DISABLED_CODE, window
    assert out["windowAttempts"] >= 1, (
        "precondition: the pass must have POSTed (and been refused) after the "
        f"re-arm — otherwise this row proves nothing: {out['windowAttempts']}")

    # 2. RE-ARM — the 2xx pass cleared the policy marker and its backoff.
    rearm = out["rearm"]
    assert rearm["filed"] == 1, rearm
    assert rearm["before"] == "http_rejected", rearm
    assert rearm["after"] is None, (
        "the Pi leg left the parked capture terminal after a pass that FILED — "
        f"only a CLI flag could ever retry it: {rearm}")
    # ⛔ The backoff is NOT reset on the automatic re-arm (review finding), so the
    # legs agree: the marker goes, `attempts`/the window stay.
    assert rearm["attempts"] >= 1 and rearm["window"] > 0, rearm



def test_the_Pi_leg_does_NOT_park_a_capture_the_server_ALREADY_HOLDS(
        tmp_path: Path) -> None:
    """The confirm read outranks the terminal arm (#4675), on the real extension.

    `#4675` exists because a refusal is NOT proof that nothing committed: the
    transport bound abandons its handler, so a `POST` can answer `409` after the
    server already wrote the session and its turns. The PYTHON leg runs that read
    inside `_session_post`, so such a refusal comes back `ok=True`/`filed` and
    `_flush_one` files it. The Pi leg has no filing-on-refusal path, so its only
    safe answer is to NOT park: an entry with a `409` whose served turns ARE ours
    must fall through to the ordinary deferral (attempts armed, bytes kept), where
    the next replay takes the server's 200.

    Both PASS halves are load-bearing and both are checked below: the arm must sit
    BELOW the confirm read, and it must be gated on the read being `inconclusive`.

    MUTATIONS THAT RED THIS: (a) move the terminal arm above
    `refusalOutcomeVerdict` (its cycle-2 position) — the read never runs, so the
    entry is quarantined; (b) drop the `verdict === "inconclusive"` gate — the same
    quarantine. Measured: with either mutation `discarded` has one `http_rejected`
    record and `terminal_failure` is stamped.
    """
    node = _node_that_can_strip_ts()
    ext = (REPO / "tortoise" / "pi-hooks" / "tortoise-capture.ts").as_uri()
    driver = tmp_path / "capture-409-served.mjs"
    driver.write_text(
        f'import {{ flushSpool, writeSpoolEntry, readSpoolEntry }} from "{ext}";\n'
        "import { mkdtempSync } from 'node:fs';\n"
        "import { tmpdir } from 'node:os';\n"
        "import { join } from 'node:path';\n"
        "const SID = 'sess-served';\n"
        "const cfg = { apiUrl: 'https://api.example', apiKey: 'tt_test' };\n"
        "const dir = mkdtempSync(join(tmpdir(), 'cap409-served-'));\n"
        "writeSpoolEntry(dir, { sessionId: SID,\n"
        "  turns: [{ role: 'user', content: 'hi' }], source: 't.jsonl',\n"
        "  machineId: 'm'.repeat(64) });\n"
        "// POST /v1/sessions -> the typed POLICY 409; GET /v1/sessions/<id> -> the\n"
        "// detail of a capture that landed: our turn (id `<sid>_t<i>`, deterministic)\n"
        "// with `extracted`, i.e. the confirm read returns `recorded`, not\n"
        "// `inconclusive`.\n"
        "const fetchImpl = (url) => Promise.resolve(\n"
        "  String(url).includes('/v1/sessions/')\n"
        "    ? { ok: true, status: 200, json: async () => ({\n"
        "        session_id: SID, extracted: 1,\n"
        "        turn_points: [{ id: SID + '_t0', role: 'user', content: 'hi' }],\n"
        "      }) }\n"
        "    : { ok: false, status: 409, json: async () => ({ detail: {\n"
        "        code: 'capture_recording_disabled',\n"
        "        message: 'Session recording is disabled for this team.' } }) });\n"
        "const summary = await flushSpool(cfg, { dir, fetchImpl, now: 1000 });\n"
        "const meta = readSpoolEntry(dir, SID) || {};\n"
        "console.log(JSON.stringify({\n"
        "  deferred: summary.deferred,\n"
        "  discarded: summary.discarded.map((d) => d.reason),\n"
        "  terminal: Boolean(meta.terminal_failure),\n"
        "  attempts: meta.attempts || 0,\n"
        "  conflict: summary.conflict ? summary.conflict.code : null,\n"
        "}));\n",
        encoding="utf-8",
    )
    proc = subprocess.run(
        [node, "--experimental-strip-types", str(driver)],
        capture_output=True, text=True, timeout=120, cwd=str(REPO),
    )
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"
    out = json.loads(proc.stdout.strip().splitlines()[-1])

    assert out["conflict"] == CAPTURE_RECORDING_DISABLED_CODE, out
    assert out["discarded"] == [], (
        "the confirm read proved the content is on the server, and the Pi leg "
        f"parked it anyway: {out}"
    )
    assert out["terminal"] is False, out
    assert out["deferred"] == 1, out
    assert out["attempts"] == 1, "the entry keeps its own retry clock"


def test_the_standing_record_is_CLEARED_when_a_pass_earns_NOTHING(
        tmp_path: Path) -> None:
    """The carry's other exit: a pass with nothing to attempt must not leave it standing.

    `test_the_standing_carry_is_RELEASED_when_the_parked_evidence_is_GONE` covers the
    case where the pass earns a DIFFERENT cause (a `402`) — that arm writes a record
    of its own, so the stale one is replaced. This is the residual it does NOT cover:
    the parked entries are gone and the pass ATTEMPTS NOTHING (`attempted == 0`, e.g.
    the whole set evicted by the count/byte ceiling), so no arm speaks and — without
    a tail clear — nothing is written at all.

    MEASURED DEFECT THIS PINS (post-eviction shape, on the pre-fix head):
    `pass2 attempted: 0, policy_parked: 0` and `status.json` byte-identical to the
    policy pass: `blocked` / `capture_recording_disabled` / `409`, which the reader
    cannot self-heal (`_STANDING_REFUSAL_REASONS`) and so renders
    `capture: BLOCKED (0 queued, 409 recording disabled)` FOR EVER, for entries that
    no longer exist.

    MUTATION THAT REDS THIS: delete the `record is None and prior_is_standing` tail
    clear in `_record_capture_status`.
    """
    from tortoise.capture_spool import remove_spool_entry

    write_spool_entry(tmp_path, _snapshot("sess-evicted"))
    flush_spool(tmp_path, _refusing(409, POLICY_409_BODY, []), now=1000.0)
    assert read_capture_status(tmp_path).get("reason") == CAPTURE_RECORDING_DISABLED_CODE

    # The parked entry leaves the spool without ever being filed — the ceiling
    # evicting it, or an operator pruning a box that is out of space.
    assert remove_spool_entry(tmp_path, "sess-evicted") is None

    summary = flush_spool(tmp_path, _refusing(500, "unused", []), now=2000.0)
    assert summary.attempted == 0 and summary.policy_parked == 0, summary

    recorded = read_capture_status(tmp_path) or {}
    assert recorded.get("reason") != CAPTURE_RECORDING_DISABLED_CODE, (
        "the standing record outlived every entry it described — the box reports a "
        f"policy block with nothing left to clear it ({recorded})")
    assert recorded.get("state") == "ok", recorded


def test_clearing_a_STANDING_record_does_NOT_delete_the_CLAIM_fact(
        tmp_path: Path) -> None:
    """The clear writes this pass's END state — so the claim rules must still apply.

    MEASURED DEFECT THIS PINS (review finding): the tail clear was written AFTER the
    claim policy block, so a TARGETED pass — which takes no claim by design —
    replaced a record carrying `claim_unavailable` with a fresh bare `ok`, deleting
    the fact (#14480 F1) that the block immediately above exists to preserve, and
    diverging from the Pi leg (which clears before `applyClaimPolicy`). Measured:
    `BLOCKED (…) + NO drain exclusion (…)` became `capture: OK (0 queued)`.

    MUTATION THAT REDS THIS: move the `record is None and prior_is_standing` clear
    BELOW `if summary.claim_unavailable:` — the claim fields are dropped.
    """
    from tortoise.capture_spool import write_capture_status

    write_capture_status(tmp_path, {
        "version": 1,
        "state": "blocked",
        "reason": CAPTURE_RECORDING_DISABLED_CODE,
        "status": 409,
        "claim_unavailable": True,
        "claim_unavailable_reason": "the spool root cannot hold a claim",
    })

    # A TARGETED pass: it asks for no claim, and there is nothing to attempt, so the
    # standing block has no evidence left and this pass is the one that clears it.
    summary = flush_spool(tmp_path, _refusing(500, "unused", []), now=1000.0,
                          only_session_id="sess-absent")
    assert summary.attempted == 0 and summary.policy_parked == 0, summary

    recorded = read_capture_status(tmp_path) or {}
    assert recorded.get("reason") != CAPTURE_RECORDING_DISABLED_CODE, recorded
    assert recorded.get("claim_unavailable") is True, (
        "clearing the standing block deleted the drain-exclusion fact — the pass "
        f"had no standing to clear it: {recorded}")
    assert recorded.get("claim_unavailable_reason")


def test_a_NON_STRING_reason_does_not_RAISE_the_health_line(
        tmp_path: Path) -> None:
    """A shared `status.json` we can READ but not UNDERSTAND still answers a line.

    MEASURED DEFECT THIS PINS (review finding, P2): `_STANDING_REFUSAL_REASONS` is a
    `frozenset`, so membership HASHES its operand — and `reason` comes from the
    SHARED `status.json`, which a foreign producer or an operator can write. A
    `reason` that is a dict or a list raised `TypeError: unhashable type` out of
    `capture_health_line`, taking the one surface #14700 exists to make truthful
    from a line to "check unavailable"; on the write path the same raise sat inside
    `contextlib.suppress(Exception)`, so a flush silently skipped the WHOLE record
    write, standing carry included.

    A non-string reason is NOT standing, and that is parity: the Pi leg asks
    `STANDING_REFUSAL_REASONS.has(recorded.reason ?? "")`, where a non-string is
    simply `false` and never throws, on the SAME file.

    MUTATION THAT REDS THIS: drop the `isinstance` from `_is_standing_refusal`
    (restore `reason in _STANDING_REFUSAL_REASONS`) — the first `capture_health_line`
    call raises `TypeError`. Restoring the unguarded membership in
    `_record_capture_status` instead makes (3) fail: the write is swallowed and the
    record stays `blocked`.

    ⚠️ PART (2b) PINS A KNOWN DEFECT AS-IS, on purpose (#15815). In Python `[]`,
    `{}`, `0` and `false` all read as "no reason" and answer `quota`, so a `409`
    renders `capture: BLOCKED (n queued, 409 quota)` — the "buy a plan" reading —
    and the `[]` that produced it never appears in the line. The Pi leg shares only
    the `0` / `false` / `0.0` half (they are falsy in JS too); `[]` and `{}` are
    TRUTHY in JS, so they fall through `!reason` to `return reason` and render a
    blank / `[object Object]` label — i.e. the two legs already disagree on those
    two inputs. **When #15815 lands this arm MUST change** (both legs plus a runtime
    cross-leg row): that issue is why the render is pinned rather than left
    unasserted — a lane fixing it needs a red to flip, not a comment to find.
    """
    from tortoise.capture_spool import (
        capture_health_line,
        read_capture_status,
        write_capture_status,
    )

    # (1) No backlog: an unknown reason is not a STANDING one, so an empty queue is
    # the ordinary self-heal — and above all nothing raises.
    write_capture_status(tmp_path, {
        "version": 1,
        "state": "blocked",
        "reason": {"code": "x"},
        "status": 409,
        "queued": 0,
    })
    health = capture_health_line(tmp_path, api_key="tt_test")
    assert health.state == "ok", health

    # (2) With a backlog the recorded refusal still renders — and it is the label's
    # OWN `str(reason)` fallback that renders it, so assert ITS OUTPUT: "409" alone
    # is interpolated into every blocked line and can never fail on its own.
    write_spool_entry(tmp_path, _snapshot("sess-nonstr-reason"))
    write_capture_status(tmp_path, {
        "version": 1,
        "state": "blocked",
        "reason": ["x"],
        "status": 409,
        "queued": 1,
    })
    health = capture_health_line(tmp_path, api_key="tt_test")
    assert health.state == "blocked", health
    assert "['x']" in health.line, health.line

    # (2b) The falsy non-string: `[]` is swallowed by `not reason`, so the line says
    # `quota` and the shape that caused it is INVISIBLE to the operator. This pins
    # the CURRENT render as-is — ⛔ #15815 changes it on BOTH legs, and this arm
    # must then change with it.
    write_capture_status(tmp_path, {
        "version": 1,
        "state": "blocked",
        "reason": [],
        "status": 409,
        "queued": 1,
    })
    health = capture_health_line(tmp_path, api_key="tt_test")
    assert health.state == "blocked", health
    assert "409 quota" in health.line, (
        "the falsy-reason render moved — if #15815 landed, flip this arm to the new "
        f"word instead of re-pinning: {health.line}")
    assert "[]" not in health.line, (
        "the line now names the shape; #15815 is the change that does that — "
        f"update this arm deliberately: {health.line}")

    # (3) The WRITE path: a flush over that same unreadable record must still write
    # this pass's END state. Before the guard the raise was swallowed by
    # `contextlib.suppress(Exception)`, leaving the old record silently in place.
    summary = flush_spool(tmp_path, _refusing(503, "upstream failed", []),
                          now=10**6)
    assert summary.filed == 0 and summary.attempted == 1, summary
    recorded = read_capture_status(tmp_path) or {}
    assert recorded.get("state") == "ok", (
        "the flush's record write was skipped — the non-string reason raised inside "
        f"the suppress: {recorded}")


def test_an_UNREADABLE_spool_does_not_release_the_standing_block(
        tmp_path: Path) -> None:
    """A scan that could not RUN is not evidence the parked entries are gone.

    MEASURED DEFECT THIS PINS (review finding, P1): the carry's evidence is asked
    for at record time through `policy_parked_ids(root)`, which re-lists the spool —
    and `_scan_spool` reports an unreadable `entries/` as an EMPTY meta list plus a
    recorded `spool_unreadable`. Reading that emptiness as "nothing is parked"
    skipped the carry and the tail clear wrote `ok`: the parked entry is
    `terminal_failure`, so no later pass re-observes a `409`, nothing files (0
    queued) and the capture is stranded behind `capture: OK` for ever — reached
    through a READ REFUSAL, which proves nothing (#11802). `policy_parked_ids`
    therefore answers `None` for "unknown", and unknown HOLDS the carry.

    MUTATION THAT REDS THIS: make `policy_parked_ids` return `[]` when the scan
    reports an unreadable reason (its pre-review shape) — the record is cleared.
    """
    import os
    import stat

    if os.geteuid() == 0:
        pytest.skip("root ignores mode bits, so an unreadable spool cannot be staged")

    write_spool_entry(tmp_path, _snapshot("sess-1"))
    flush_spool(tmp_path, _refusing(409, POLICY_409_BODY, []), now=1000.0)
    assert read_capture_status(tmp_path).get("reason") == CAPTURE_RECORDING_DISABLED_CODE
    # Precondition: the marker really is on disk and the pass really does see it.
    from tortoise.capture_spool import policy_parked_ids
    assert policy_parked_ids(tmp_path) == ["sess-1"]

    entries = tmp_path / "entries"
    mode = entries.stat().st_mode
    os.chmod(entries, 0o000)
    try:
        # A pass that can neither list nor attempt anything.
        summary = flush_spool(tmp_path, _refusing(500, "unused", []), now=2000.0)
        assert summary.attempted == 0, summary
        assert policy_parked_ids(tmp_path) is None, (
            "an unreadable scan must answer UNKNOWN, not an empty list")
        recorded = read_capture_status(tmp_path) or {}
        assert recorded.get("reason") == CAPTURE_RECORDING_DISABLED_CODE, (
            "a read refusal was read as 'the evidence is gone'; the parked capture "
            f"is now stranded behind capture: OK ({recorded})")
    finally:
        os.chmod(entries, stat.S_IMODE(mode))


def test_the_Pi_leg_treats_an_UNREADABLE_scan_as_UNKNOWN_not_zero(
        tmp_path: Path) -> None:
    """`countPolicyParked` must answer `undefined` when it cannot read the spool.

    The Pi leg reads the carry's evidence through `countPolicyParked`, and an
    unreadable `entries/` comes back from its scan as an EMPTY meta list plus a
    `spool_unreadable` discard. Returning `0` there is the same fail-open the
    Python twin had (review finding, P1): the standing record is released and the
    parked capture — terminal, re-observable by nothing — is stranded behind
    `capture: OK`. Both legs share ONE `status.json`, so an untested leg is a real
    hole: before this row, reverting the TS tri-state left 321/321 green.

    MUTATION THAT REDS THIS: return `0` (or omit the discards check) for an
    unreadable scan in `countPolicyParked`.
    """
    import os

    if os.geteuid() == 0:
        pytest.skip("root ignores mode bits, so an unreadable spool cannot be staged")

    node = _node_that_can_strip_ts()
    ext = (REPO / "tortoise" / "pi-hooks" / "tortoise-capture.ts").as_uri()
    driver = tmp_path / "capture-409-unreadable.mjs"
    driver.write_text(
        f'import {{ countPolicyParked, writeSpoolEntry }} from "{ext}";\n'
        "import { mkdtempSync, chmodSync } from 'node:fs';\n"
        "import { tmpdir } from 'node:os';\n"
        "import { join } from 'node:path';\n"
        "const dir = mkdtempSync(join(tmpdir(), 'cap409-unread-'));\n"
        "writeSpoolEntry(dir, { sessionId: 'sess-1',\n"
        "  turns: [{ role: 'user', content: 'hi' }], source: 't.jsonl',\n"
        "  machineId: 'm'.repeat(64) });\n"
        "const present = countPolicyParked(dir);\n"
        "chmodSync(join(dir, 'entries'), 0o000);\n"
        "let unreadable;\n"
        "try { unreadable = countPolicyParked(dir); }\n"
        "finally { chmodSync(join(dir, 'entries'), 0o755); }\n"
        "console.log(JSON.stringify({ present, unreadable: unreadable === undefined ? 'undefined' : unreadable }));\n",
        encoding="utf-8",
    )
    proc = subprocess.run(
        [node, "--experimental-strip-types", str(driver)],
        capture_output=True, text=True, timeout=120, cwd=str(REPO),
    )
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"
    out = json.loads(proc.stdout.strip().splitlines()[-1])

    assert out["present"] == 0, out
    assert out["unreadable"] == "undefined", (
        "an unreadable scan answered a NUMBER, so the Pi leg will release the "
        f"standing block on a read refusal: {out}")


def _graph_layer_policy_body() -> str:
    """The GRAPH-layer `409` body, whole — the LONGEST refusal on this route.

    It interpolates the graph id, which is what pushes it past the old transport cap.
    On the wire (starlette's compact separators, the `{"detail": …}` envelope):
    486 chars / 488 B for `default`, 497 / 499 for a `g_<16hex>` id (what
    `sdk._graph_create` and `supabase_control` mint — that one FITS), and 507 / 509
    for the `g_<26hex>` id `hosted_api._provision_graph` mints through `_short_id()`.

    ⛔ THE 26-HEX SHAPE IS THE FIXTURE, and the arm is chosen from the tree rather
    than invented: `graph_identity.GRAPH_ID_PATTERN` is `g_[0-9a-f]{8,32}` and its
    comment names exactly these two mints ("the shape every mint produces"). A
    UUID-shaped id is NOT a control-plane graph id — `is_graph_id_shaped` answers
    False for one and no row carries it — so a fixture built on one would measure a
    shape this product never produces.
    """
    import json as _json

    from tortoise import hosted_api as ha

    gid = "g_a1b2c3d4e5f60718293a4b5c6d"   # 26 hex — `_short_id()`, `_provision_graph`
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



def test_a_LONG_typed_body_keeps_its_CODE_through_the_drain_transport() -> None:
    """A machine-readable refusal body must survive the drain's size bound.

    MEASURED DEFECT THIS PINS: `tortoise._session_post` handed the spool
    `detail=body[:500]`. The TEAM-layer typed body fits (`264` B on the wire), but
    the GRAPH-layer one is `507` chars / `509` B with the `g_<26hex>` id
    `_provision_graph` mints — so the slice cut the JSON mid-`message`, the POLICY
    `409` lost the sentence an operator has to read, and BEFORE the client grew its
    prefix reader the code was lost too (it was classified `capture_state_conflict`:
    retried forever, labelled as an untyped conflict, and given a DIFFERENT
    disposition from the Pi leg, which parses the untruncated body, on ONE shared
    spool).

    ⛔ WHICH HALF THIS ROW PINS, stated exactly because the two are no longer the
    same: WITH the prefix reader, a `[:500]` cut still yields the CODE (that is
    `test_a_TRUNCATED_typed_body_still_names_its_code`'s row) — what it loses is the
    SENTENCE. So the mutation below reds on the message assertion, not on the code.

    MUTATION THAT REDS THIS: revert `_bounded_error_body` to `body[:500]` — the
    transport re-cuts the JSON and `_parsed_refusal_message` answers `None`, losing
    the remedy sentence the record exists to carry.
    """
    from tortoise.__main__ import _ERROR_BODY_CHARS, _bounded_error_body

    # ⛔ THE FIXTURE IS THE SHARED ONE, so the row measures the shape the docstring
    # names: the graph-layer body on the wire (`{"detail": …}`, compact separators)
    # carrying the `g_<26hex>` id `_provision_graph` mints — 507 chars / 509 B.
    body = _graph_layer_policy_body()
    assert len(body) > _ERROR_BODY_CHARS, (
        "this fixture must be LONGER than the prose bound, or the row proves nothing")
    message = json.loads(body)["detail"]["message"]

    conflict = conflict_refusal(
        PostOutcome(ok=False, status=409, detail=_bounded_error_body(body)))
    assert conflict is not None
    assert conflict["code"] == CAPTURE_RECORDING_DISABLED_CODE
    assert conflict["terminal"] is True
    # …and the sentence is still readable, not just the code: an operator needs it.
    kept = _bounded_error_body(body)
    assert _parsed_refusal_message(kept) == message

    # A PROSE body stays bounded — the relaxation is scoped to machine-readable ones.
    assert len(_bounded_error_body("x" * 5000)) == _ERROR_BODY_CHARS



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


def test_a_TRUNCATED_typed_body_still_names_its_code() -> None:
    """The transport caps the response body; the refusal must survive the cap.

    At the pre-#14700 cap of 500 the GRAPH-layer body (507 chars / 509 B on the wire
    with the `g_<26hex>` id `_provision_graph` mints) was cut MID-JSON,
    `json.loads` raised, and the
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


def test_an_unhashable_recorded_reason_does_not_SKIP_the_durable_write(
        tmp_path: Path) -> None:
    """The THIRD membership site — the one whose raise nobody sees.

    `_record_capture_status`'s standing carry reads the same shared, unvalidated
    `status.json`, and its only caller (`_flush_claimed`) wraps it in
    `contextlib.suppress(Exception)`. So the same `TypeError: unhashable type` that
    went blind on the health line did not raise here — it SKIPPED the durable record
    write, silently: the box kept whatever the previous pass had claimed and the
    pass's own cause (`quota_exceeded` below) never reached disk. This site is
    #15773's, which is why it is converted HERE, in the layer that lands second.

    MUTATION THAT REDS THIS: `prior_reason in _STANDING_REFUSAL_REASONS` instead of
    `_is_standing_refusal(prior_reason)` — the call raises and the record stays the
    one seeded below.
    """
    from tortoise.capture_spool import (
        FlushSummary,
        _record_capture_status,
        read_capture_status,
        write_capture_status,
    )

    write_capture_status(tmp_path, {
        "version": 1, "state": "ok",
        "reason": {"code": CAPTURE_RECORDING_DISABLED_CODE},
        "updated_at": "2026-11-25T00:00:00Z",
    })
    _record_capture_status(tmp_path, FlushSummary(
        quota={"code": "quota_exceeded", "status": 402, "detail": "monthly cap"},
        policy_parked=1,
    ))
    after = read_capture_status(tmp_path)
    assert after is not None, "the pass wrote nothing at all"
    assert after.get("state") == "blocked", after
    assert after.get("reason") == "quota_exceeded", after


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


def test_the_durable_record_does_not_RE_CUT_what_the_transport_kept(
        tmp_path: Path) -> None:
    """`status.json` gets the transport's body, not a second, smaller slice.

    ⛔ THE CUT ONE LAYER DOWN (review finding, P2-5): `_record_capture_status` sliced
    `detail[:500]` into the SHARED record — the same mid-JSON cut the transport bound
    was widened to remove, re-applied below it. The record then held a fragment while
    the queue's own copy was intact, so the ONE reader that parses it had to recover
    from a cut this layer made. Inert today only because the transport keeps the body
    whole first; the ceiling here is the transport's widest arm, not a second policy.

    MUTATION THAT REDS THIS: `record["detail"] = detail[:500]`.
    """
    from tortoise.capture_spool import (
        FlushSummary,
        _parsed_refusal_code,
        _record_capture_status,
        read_capture_status,
    )

    body = _graph_layer_policy_body()
    assert len(body) > 500, "the fixture must exceed the slice it is about"
    _record_capture_status(tmp_path, FlushSummary(conflict_record={
        "code": CAPTURE_RECORDING_DISABLED_CODE, "status": 409, "detail": body,
    }))
    after = read_capture_status(tmp_path)
    assert after is not None, "the pass wrote no record"
    stored = after.get("detail")
    assert stored == body, f"the durable record re-cut the body: {len(stored or '')}"
    assert _parsed_refusal_code(stored) == CAPTURE_RECORDING_DISABLED_CODE, stored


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

    The body is the GRAPH-layer refusal carrying the `g_<26hex>` id
    `_provision_graph` mints, whole at 507 chars on the wire — the arm the old 500
    cap actually truncated. The chain asserted end to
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
        "the transport cut the body again — a `g_<26hex>` id exceeds the old 500 cap "
        f"and it must survive it: {len(outcome.detail)}")
    named = conflict_refusal(outcome)
    assert named["code"] == CAPTURE_RECORDING_DISABLED_CODE, outcome.detail
    assert named["terminal"] is True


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
