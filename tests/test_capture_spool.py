"""#3963 — the durable capture spool (Python leg) + its CLI/hook wiring.

Every test names the mutation that REDs it. The acceptance evidence is
EXECUTION: a spool really written, really replayed, really discarded, with the
discard ledger read back from disk. Only the last two tests are source-level
wiring guards for the bash hooks (a call site, not behaviour) — labelled as
such.

The spool directory is always redirected to ``tmp_path``: leaving it at the
default ``~/.tortoise/capture-spool`` would make the suite read — and file —
the developer machine's real captures.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import time
from pathlib import Path

import pytest

from tortoise.capture_receipts import (
    POLICY_STATUSES,
    REFUSAL_STATUSES,
    capture_outcome,
    may_keep_entry,
    may_mint_local_receipt,
)
from tortoise.capture_spool import (
    Bounds,
    PostOutcome,
    Snapshot,
    _entry_is_filed,
    backoff_delay,
    capture_health_line,
    capture_key,
    classify_failure,
    content_digest,
    entry_key,
    flush_spool,
    read_discards,
    read_spool_meta,
    read_spool_turns,
    write_spool_entry,
)

REPO = Path(__file__).resolve().parent.parent
SESSION_START = REPO / "tortoise" / "claude-hooks" / "session-start.sh"


@pytest.fixture(autouse=True)
def _never_touch_real_breadcrumbs(tmp_path, monkeypatch):
    """No test in this file may READ or UNLINK the developer's real breadcrumb.

    `_clear_breadcrumb_for` (tortoise/capture_spool.py) resolves the path at
    CALL time from the ambient env and UNLINKS it when the recorded ``session_id``
    matches. A per-test pin is one test deep: every other success-path flush in
    this file reaches the same helper with the ambient environment and deletes
    the real ``~/.tortoise/capture-errors/<harness>.json`` (the
    ``capture-failure`` slot; #5838 moved install-inert to its own
    ``<harness>-install.json``, which this never unlinks). The env var redirects
    BOTH the read and the unlink, so pinning it here makes the whole file
    hermetic rather than one test.
    """
    monkeypatch.setenv(
        "TORTOISE_IMPORT_RECEIPT_DIR", str(tmp_path / "import-receipts")
    )
SESSION_END = REPO / "tortoise" / "claude-hooks" / "session-end.sh"
SESSION_TURN = REPO / "tortoise" / "claude-hooks" / "session-turn.sh"

TURNS = [
    {"role": "user", "content": "Ship the capture spool."},
    {"role": "assistant", "content": "On it."},
]


def _snapshot(session_id: str = "s1", turns: list[dict] | None = None, **kw) -> Snapshot:
    return Snapshot(
        session_id=session_id,
        turns=turns if turns is not None else list(TURNS),
        source="t.claude.jsonl",
        machine_id="m" * 64,
        harness="claude",
        **kw,
    )


class _Server:
    """A fake /v1/sessions that upserts by session_id and counts POSTs."""

    def __init__(self, outcome: PostOutcome | None = None):
        self.sessions: dict[str, dict] = {}
        self.posts = 0
        self._outcome = outcome

    def post(self, payload: dict) -> PostOutcome:
        if self._outcome is not None:
            return self._outcome
        self.posts += 1
        self.sessions[str(payload["session_id"])] = payload
        return PostOutcome(ok=True, status=200, body={"session_id": payload["session_id"]})


# ── (1) Interrupted mid-conversation → filed on the next opportunity ───────


def test_an_interrupted_session_is_filed_at_the_next_opportunity(tmp_path):
    """The SessionEnd hook never fired — only the spool write. `drain` is the
    next opportunity.

    MUTATIONS THAT RED THIS: make `flush_spool` ignore spooled entries (drain
    files zero). The ledger write below is a FIXTURE, so this test is about the
    DRAIN; the write side is RED'd separately by
    `test_cli_spool_writes_the_spool_and_NEVER_touches_the_network` (asserts the
    durable entry after `session spool`) and by
    `test_an_interrupted_claude_session_is_recovered_without_session_end`
    (the per-turn hook path alone, then a drain).
    """
    root = tmp_path
    write_spool_entry(root, _snapshot("sess-interrupted"))
    # The failed/never-attempted upload left no filed marker.
    assert read_spool_meta(root, "sess-interrupted").get("filed_key") is None

    server = _Server()
    summary = flush_spool(root, server.post, now=1000.0)

    assert summary.filed == 1
    assert server.posts == 1
    assert server.sessions["sess-interrupted"]["conversation"] == TURNS
    assert read_spool_meta(root, "sess-interrupted").get("filed_key") is not None


# ── (2) Replay twice → ONE session, ONE POST ───────────────────────────────


def test_replaying_a_spooled_session_twice_produces_one_session(tmp_path):
    """MUTATIONS THAT RED THIS: drop the `filed_key == capture_key`
    short-circuit (2 POSTs); make `capture_key` unstable across calls so the
    second flush sees a different key (2 POSTs)."""
    root = tmp_path
    write_spool_entry(root, _snapshot("sess-replay"))
    server = _Server()

    first = flush_spool(root, server.post, now=1.0)
    second = flush_spool(root, server.post, now=2.0)

    assert first.filed == 1
    assert second.attempted == 0
    assert second.skipped == 1
    assert server.posts == 1, "replaying the SAME content must issue ONE POST"
    assert len(server.sessions) == 1, "and the server holds ONE session"


def test_capture_key_is_content_addressed():
    a = capture_key("s1", [{"role": "user", "content": "one"}])
    assert a == capture_key("s1", [{"role": "user", "content": "one"}])
    assert a != capture_key("s1", [{"role": "user", "content": "two"}])
    assert a != capture_key("s2", [{"role": "user", "content": "one"}])
    assert len(content_digest(TURNS)) == 64


@pytest.mark.parametrize("refusal,corrected", [(None, True), (422, True), (422, False), (409, True)])
def test_only_the_delivered_file_identity_earns_a_receipt(tmp_path, refusal, corrected):
    """#16006 / #16627: only the delivered file version earns a receipt or 422 stop."""
    from tortoise.__main__ import _parse_transcript
    from tortoise.capture_spool import _log_path

    sid = "files"
    text = {"role": "user", "content": "The lease says 1000."}
    first = [{**text, "source_id": "a"}]
    second = [{**text, "source_id": "b"}]
    received = []

    def receive(payload):
        received.append(payload["conversation"])
        if len(received) == 1:
            if corrected:
                write_spool_entry(tmp_path, _snapshot(sid, second))
            if refusal:
                detail = ({"code": "capture_recording_disabled", "message": "disabled"}
                          if refusal == 409 else "invalid file")
                return PostOutcome(ok=False, status=refusal, detail=json.dumps({"detail": detail}))
        if not refusal and len(received) == 2:
            return PostOutcome(ok=False, status=503)
        return PostOutcome(ok=True, status=200)

    write_spool_entry(tmp_path, _snapshot(sid, first))
    first_key = read_spool_meta(tmp_path, sid)["capture_key"]
    flush_spool(tmp_path, receive, now=1)
    if refusal:
        current = second if corrected else first
        assert read_spool_turns(tmp_path, sid) == current
        if not corrected:
            write_spool_entry(tmp_path, _snapshot(sid, first))
        retry = max(2, read_spool_meta(tmp_path, sid)["next_attempt_at_ms"])
        later = flush_spool(tmp_path, receive, now=retry)
        flush_spool(tmp_path, receive, now=retry + 1)
        saved = read_spool_meta(tmp_path, sid)
        if refusal == 422 and corrected:
            assert received == [first, second]
            assert saved["filed_key"] == capture_key(sid, second)
        else:
            assert later.terminal == 1 and received == [first]
            assert saved.get("filed_key") is None
            if refusal == 409:
                assert saved["terminal_failure"]["code"] == "capture_recording_disabled"
        return

    assert flush_spool(tmp_path, receive, now=2).deferred == 1
    retry = read_spool_meta(tmp_path, sid)["next_attempt_at_ms"]
    assert flush_spool(tmp_path, receive, now=retry).filed == 1
    assert received == [first, second, second]
    assert read_spool_meta(tmp_path, sid)["filed_key"] != first_key

    # Unrelated fields and dictionary order cannot trigger a second delivery.
    again = [{"source_id": "b", **text, "filename": "another.html"}]
    write_spool_entry(tmp_path, _snapshot(sid, again))
    flush_spool(tmp_path, receive, now=retry + 1)
    assert received == [first, second, second]

    # Appending on role and text alone would keep b in the prefix.
    chat = _parse_transcript("User: See lease.html, source_id=b")
    grown = [{**text, "source_id": "c", "filename": "private.html"},
             {**text, "doc_id": "d", "source_ref": "lease.html"}, *chat]
    write_spool_entry(tmp_path, _snapshot(sid, grown))
    expected = [{**text, "source_id": "c"},
                {**text, "doc_id": "d", "source_ref": "lease.html"},
                {"role": "user", "content": "See lease.html, source_id=b"}]
    path = _log_path(tmp_path, sid)
    with path.open(encoding="utf-8") as log:
        stored = [json.loads(line) for line in log if line.strip()]
    assert stored == expected
    # A foreign writer's private metadata must stay local on replay.
    stored[1]["private_note"] = "local only"
    path.write_text("".join(json.dumps(t) + "\n" for t in stored), encoding="utf-8")
    assert flush_spool(tmp_path, receive, now=retry + 2).filed == 1
    assert received[-1] == expected
    assert read_spool_meta(tmp_path, sid)["filed_key"] == capture_key(sid, expected)


@pytest.mark.parametrize("prior,failure", [
    ("same", None),
    ("same", "metadata-unwritable"),
    ("same", "after-log"),
    ("reordered", "after-log"),
    ("extra-field", "after-log"),
    ("legacy-other-file", "after-log"),
    ("filed-other-file", "after-log"),
])
def test_fresh_file_snapshot_repairs_a_legacy_log_even_with_a_matching_receipt(
        tmp_path, monkeypatch, prior, failure):
    """#16006: an old receipt cannot hide a correction, even across an interrupted write."""
    import hashlib

    from tortoise.capture_spool import _log_path, _meta_path

    sid = "lost-label"
    turns = [{**TURNS[0], "source_ref": "original"}]
    earlier = [{**TURNS[0], "source_ref": "earlier"}]
    log = _log_path(tmp_path, sid)
    metadata = _meta_path(tmp_path, sid)
    if prior == "filed-other-file":
        write_spool_entry(tmp_path, _snapshot(sid, earlier))
        assert flush_spool(tmp_path, _Server().post, now=1).filed == 1
    else:
        raw = {
            "same": turns,
            "reordered": [{"source_ref": "original", **TURNS[0]}],
            "extra-field": [{**turns[0], "filename": "private.html"}],
            "legacy-other-file": earlier,
        }[prior]
        blob = json.dumps(raw, separators=(",", ":"), ensure_ascii=False)
        digest = hashlib.sha256(blob.encode()).hexdigest()
        key = hashlib.sha256(f"{sid}\u0000{digest}".encode()).hexdigest()
        write_spool_entry(tmp_path, _snapshot(sid, TURNS[:1]))
        meta = read_spool_meta(tmp_path, sid)
        meta.update(content_digest=digest, capture_key=key, filed_key=key)
        metadata.write_text(json.dumps(meta), encoding="utf-8")

    if failure:
        replace = os.replace

        def interrupt(src, dst):
            if failure == "metadata-unwritable" and Path(dst) == metadata:
                raise OSError("metadata unavailable")
            replace(src, dst)
            if failure == "after-log" and Path(dst) == log:
                raise OSError("interrupted after publishing the log")

        with monkeypatch.context() as fault:
            fault.setattr(os, "replace", interrupt)
            result = write_spool_entry(tmp_path, _snapshot(sid, turns))
        assert not result["written"] and result["discards"]
        stored = read_spool_turns(tmp_path, sid)
        if failure == "after-log":
            assert stored == turns
        if stored == turns:
            saved = read_spool_meta(tmp_path, sid) or {}
            assert saved.get("filed_key") != capture_key(sid, turns)
        else:
            assert stored == [TURNS[0]]

    server = _Server()
    if failure != "after-log":
        write_spool_entry(tmp_path, _snapshot(sid, turns))
    flush_spool(tmp_path, server.post, now=2)
    assert server.sessions.get(sid, {}).get("conversation") == turns
    write_spool_entry(tmp_path, _snapshot(sid, turns))
    flush_spool(tmp_path, server.post, now=3)
    assert server.posts == 1
    assert read_spool_meta(tmp_path, sid)["filed_key"] == capture_key(sid, turns)


def test_invalid_origins_cannot_replace_or_partially_file_a_capture(tmp_path):
    """#16006: corrupt or stripped origin logs are retained, never partially filed."""
    from tortoise.capture_spool import _log_path, _meta_path

    sid = "pending-file"
    turns = [{**TURNS[0], "doc_id": "a"}, {**TURNS[1], "source_id": "b"}]
    write_spool_entry(tmp_path, _snapshot(sid, turns))
    # `#16408` defines "" and None as absent (plain-chat-equivalent); non-string
    # and whitespace values are corrupt and must be refused without touching disk.
    for bad in ("  ", False, 42, ["b"], {"id": "b"}):
        incoming = [turns[0], {**turns[1], "source_ref": bad}]
        refused = write_spool_entry(tmp_path, _snapshot(sid, incoming))
        assert not refused["written"] and refused["discards"], bad
    assert read_spool_turns(tmp_path, sid) == turns
    pending = _Server()
    flush_spool(tmp_path, pending.post, now=1)
    assert pending.posts == 1
    assert pending.sessions[sid]["conversation"] == turns

    chat = TURNS[:1]
    mixed = [*chat, turns[1]]
    partial = json.dumps(TURNS[1])[:-2]
    for name in ("uncommitted", "legacy-chat"):
        control = tmp_path / name
        write_spool_entry(control, _snapshot(sid, chat))
        if name == "legacy-chat":
            meta = read_spool_meta(control, sid)
            del meta["content_digest"]
            _meta_path(control, sid).write_text(json.dumps(meta), encoding="utf-8")
        else:
            with _log_path(control, sid).open("a", encoding="utf-8") as chat_log:
                chat_log.write(partial)
        delivered = _Server()
        assert flush_spool(control, delivered.post, now=1).filed == 1
        assert delivered.sessions[sid]["conversation"] == chat
        assert read_spool_meta(control, sid)["filed_key"] == capture_key(sid, chat)

    for name, committed, damaged, tail in (
        ("stripped", turns, TURNS, ""),
        ("missing-digest", turns, TURNS, ""),
        ("chat-digest", turns, TURNS, ""),
        ("chat-prefix-digest", turns, TURNS, json.dumps(TURNS[0]) + "\n"),
        ("malformed", turns, [turns[0], {**turns[1], "source_id": False}], ""),
        ("mismatched", turns, [turns[0], {**turns[1], "source_id": "another-file"}], ""),
        ("truncated", mixed, chat, partial),
        ("truncated-id", mixed, chat, json.dumps(turns[1])[:-3]),
        ("removed", mixed, chat, ""),
    ):
        root = tmp_path / name
        write_spool_entry(root, _snapshot(sid, committed))
        if name in ("missing-digest", "chat-digest", "chat-prefix-digest"):
            meta = read_spool_meta(root, sid)
            if name == "missing-digest":
                del meta["content_digest"]
            else:
                meta["content_digest"] = content_digest(TURNS)
            _meta_path(root, sid).write_text(json.dumps(meta), encoding="utf-8")
        log = _log_path(root, sid)
        original = "".join(json.dumps(t) + "\n" for t in damaged) + tail
        log.write_text(original, encoding="utf-8")
        server = _Server()
        summary = flush_spool(root, server.post, now=1)
        assert server.posts == 0 and summary.filed == 0 and not summary.lost, name
        assert read_spool_meta(root, sid).get("filed_key") is None
        assert log.read_text(encoding="utf-8") == original
        write_spool_entry(root, _snapshot(sid, committed))
        retry = max(2, read_spool_meta(root, sid)["next_attempt_at_ms"])
        assert flush_spool(root, server.post, now=retry).filed == 1
        assert server.sessions[sid]["conversation"] == committed
        assert read_spool_meta(root, sid)["filed_key"] == capture_key(sid, committed)


@pytest.mark.parametrize("first_leg,second_leg,scenario", [
    (leg1, leg2, scenario)
    for leg1, leg2 in (("python", "pi"), ("pi", "python"))
    for scenario in ("ab-12-stopped", "ab-12-rejected", "ab-12-waiting", "ab-21-rejected")
])
def test_16627_overlapping_409_and_422_across_python_and_pi(
        tmp_path, first_leg, second_leg, scenario):
    """#16627: orthogonal policy_stop (409) and rejected_failure (422) stay intact
    symmetrically across Python and Pi clients sharing one spool directory."""
    import subprocess

    from tortoise.capture_spool import DISCARD_HTTP_REJECTED

    node = _node_that_can_strip_ts()
    ts_module = Path(__file__).resolve().parents[1] / "tortoise" / "pi-hooks" / "tortoise-capture.ts"
    sid = "overlap-409-422"
    a_turns = [{"role": "user", "content": "version a"}]
    b_turns = [{"role": "user", "content": "version b"}]
    c_turns = [{"role": "user", "content": "version c"}]
    u_turns = [{"role": "user", "content": "qualifying capture"}]

    def run_pi(sid_target: str, status: int, now_ms: float) -> dict:
        script = f"""
import {{ flushSpool }} from {json.dumps(str(ts_module))};
const detail = {status} === 409
  ? {{ detail: {{ code: "capture_recording_disabled", message: "disabled" }} }}
  : {status} === 422
    ? {{ detail: "invalid payload" }}
    : {{}};
const posts = [];
const fetchImpl = async (_url, init) => {{
  if (init?.method === "GET") return {{ ok: false, status: 404, json: async () => ({{}}) }};
  posts.push(JSON.parse(String(init?.body)).conversation);
  const ok = {status} === 200;
  return {{ ok, status: {status}, json: async () => detail }};
}};
const s = await flushSpool(
  {{ apiKey: "k", apiUrl: "https://api.example", timeoutMs: 1000 }},
  {{ dir: {json.dumps(str(tmp_path))}, onlySessionId: {json.dumps(sid_target)}, fetchImpl, now: {int(now_ms)} }},
);
console.log(JSON.stringify({{ filed: s.filed, terminal: s.terminal, deferred: s.deferred, posts }}));
"""
        proc = subprocess.run(
            [node, "--experimental-strip-types", "--input-type=module", "-e", script],
            capture_output=True, text=True, check=True,
        )
        return json.loads(proc.stdout.strip().splitlines()[-1])

    def run_leg(leg: str, sid_target: str, status: int, now_ms: float) -> dict:
        if leg == "pi":
            return run_pi(sid_target, status, now_ms)
        posts = []

        def post(payload):
            posts.append(payload["conversation"])
            if status == 200:
                return PostOutcome(ok=True, status=200, body={"extracted": 1})
            body = ({"detail": {"code": "capture_recording_disabled", "message": "disabled"}}
                    if status == 409 else {"detail": "invalid payload"})
            return PostOutcome(ok=False, status=status, detail=json.dumps(body))

        s = flush_spool(tmp_path, post, now=now_ms, only_session_id=sid_target)
        return {"filed": s.filed, "terminal": s.terminal, "deferred": s.deferred, "posts": posts}

    def step_overlapping(first_status: int, second_status: int, edit_to_c_after: bool = False):
        # Write the initial payload, then simulate first_leg and second_leg both
        # holding the snapshot while their replies land in order.
        write_spool_entry(tmp_path, _snapshot(sid, b_turns))
        r1 = run_leg(first_leg, sid, first_status, 1000.0)
        assert len(r1["posts"]) == 1
        meta_after_1 = read_spool_meta(tmp_path, sid)
        assert meta_after_1["terminal_failure"]["reason"] == "http_rejected"
        # Simulate second_leg's already-in-flight reply arriving by clearing its
        # pre-flight terminal check? Exercise real race via direct _quarantine_entry /
        # Pi quarantineEntry with posted key/digest of b_turns!
        posted_key = capture_key(sid, b_turns)
        posted_digest = content_digest(b_turns)
        if second_leg == "python":
            from tortoise.capture_spool import _quarantine_entry
            _quarantine_entry(
                tmp_path, meta_after_1, DISCARD_HTTP_REJECTED,
                ("HTTP 409 code=capture_recording_disabled: disabled"
                 if second_status == 409 else "HTTP 422: invalid payload"),
                1100.0,
                code=("capture_recording_disabled" if second_status == 409 else None),
                posted_key=posted_key,
                posted_digest=posted_digest,
            )
        else:
            detail = ("HTTP 409 code=capture_recording_disabled: disabled"
                      if second_status == 409 else "HTTP 422: invalid payload")
            code_js = json.dumps("capture_recording_disabled" if second_status == 409 else None)
            script = f"""
import {{ quarantineEntry, readSpoolEntry }} from {json.dumps(str(ts_module))};
const meta = readSpoolEntry({json.dumps(str(tmp_path))}, {json.dumps(sid)});
quarantineEntry(
  {json.dumps(str(tmp_path))}, meta, "http_rejected", {json.dumps(detail)}, 1100,
  undefined, {code_js} ?? undefined,
  {{ key: {json.dumps(posted_key)}, digest: {json.dumps(posted_digest)} }},
);
"""
            subprocess.run(
                [node, "--experimental-strip-types", "--input-type=module", "-e", script],
                check=True,
            )
        if edit_to_c_after:
            write_spool_entry(tmp_path, _snapshot(sid, c_turns))
        return meta_after_1

    if scenario == "ab-12-rejected":
        # 409 parks first, then 422 lands on the same b_turns payload.
        # Qualifying pass lifts 409 while restoring 422 (deadline unchanged),
        # keeping b_turns terminal until genuinely edited to c_turns.
        step_overlapping(409, 422, edit_to_c_after=False)
        meta = read_spool_meta(tmp_path, sid)
        assert meta["terminal_failure"]["code"] == "capture_recording_disabled", meta
        assert meta["policy_stop"]["code"] == "capture_recording_disabled", meta
        assert meta["rejected_key"] == capture_key(sid, b_turns), meta
        deadline = meta["next_attempt_at_ms"]
        probe = run_leg(second_leg, sid, 200, deadline - 1)
        assert probe["terminal"] == 1 and probe["posts"] == [], probe
        write_spool_entry(tmp_path, _snapshot("qualify", u_turns))
        q = run_leg(first_leg, "qualify", 200, deadline)
        assert q["filed"] == 1
        after_rearm = read_spool_meta(tmp_path, sid)
        assert "policy_stop" not in after_rearm, after_rearm
        assert after_rearm["terminal_failure"]["reason"] == DISCARD_HTTP_REJECTED, after_rearm
        assert after_rearm["terminal_failure"].get("code") is None, after_rearm
        assert after_rearm["next_attempt_at_ms"] == deadline
        unchanged = run_leg(second_leg, sid, 200, deadline + 1)
        assert unchanged["terminal"] == 1 and unchanged["posts"] == [], unchanged
        write_spool_entry(tmp_path, _snapshot(sid, c_turns))
        meta_c = read_spool_meta(tmp_path, sid)
        assert meta_c.get("terminal_failure") is None, meta_c
        recovered = run_leg(first_leg, sid, 200, deadline + 2)
        assert recovered["filed"] == 1 and recovered["posts"] == [c_turns]
    elif scenario.startswith("ab-12-"):
        step_overlapping(409, 422, edit_to_c_after=(scenario == "ab-12-waiting"))
        meta = read_spool_meta(tmp_path, sid)
        assert meta["terminal_failure"]["code"] == "capture_recording_disabled", meta
        assert meta["policy_stop"]["code"] == "capture_recording_disabled", meta
        deadline = meta["next_attempt_at_ms"]
        # Before deadline and without qualifying pass, entry stays terminal.
        probe = run_leg(second_leg, sid, 200, deadline - 1)
        assert probe["terminal"] == 1 and probe["posts"] == [], probe
        # Follow-up edit while stopped must remain stopped by policy_stop.
        write_spool_entry(tmp_path, _snapshot(sid, c_turns))
        meta_c = read_spool_meta(tmp_path, sid)
        assert meta_c["terminal_failure"]["code"] == "capture_recording_disabled", meta_c
        assert "rejected_key" not in meta_c, meta_c
        assert meta_c["next_attempt_at_ms"] == deadline
        # Qualifying pass files u and re-arms c (keeping its deadline).
        write_spool_entry(tmp_path, _snapshot("qualify", u_turns))
        q = run_leg(first_leg, "qualify", 200, deadline - 1)
        assert q["filed"] == 1
        meta_rearmed = read_spool_meta(tmp_path, sid)
        assert meta_rearmed.get("terminal_failure") is None, meta_rearmed
        assert meta_rearmed["next_attempt_at_ms"] == deadline
        # After deadline, corrected c files.
        rec = run_leg(second_leg, sid, 200, deadline)
        assert rec["filed"] == 1 and rec["posts"] == [c_turns]
    else:
        # ab-21-rejected: 422 lands first, then 409 lands. Qualifying pass lifts
        # 409 while restoring 422 for unchanged b_turns without changing deadline.
        step_overlapping(422, 409)
        meta = read_spool_meta(tmp_path, sid)
        assert meta["policy_stop"]["code"] == "capture_recording_disabled", meta
        assert meta["rejected_key"] == capture_key(sid, b_turns), meta
        deadline = meta["next_attempt_at_ms"]
        write_spool_entry(tmp_path, _snapshot("qualify", u_turns))
        q = run_leg(second_leg, "qualify", 200, deadline)
        assert q["filed"] == 1
        after_rearm = read_spool_meta(tmp_path, sid)
        assert "policy_stop" not in after_rearm, after_rearm
        assert after_rearm["terminal_failure"]["reason"] == DISCARD_HTTP_REJECTED, after_rearm
        assert after_rearm["terminal_failure"].get("code") is None, after_rearm
        assert after_rearm["next_attempt_at_ms"] == deadline
        # Unchanged b_turns stays terminal and NEVER re-POSTs when due.
        unchanged = run_leg(first_leg, sid, 200, deadline + 1)
        assert unchanged["terminal"] == 1 and unchanged["posts"] == [], unchanged
        # Replacing with genuinely different content c_turns clears 422 and files.
        write_spool_entry(tmp_path, _snapshot(sid, c_turns))
        meta_c = read_spool_meta(tmp_path, sid)
        assert meta_c.get("terminal_failure") is None, meta_c
        recovered = run_leg(second_leg, sid, 200, deadline + 2)
        assert recovered["filed"] == 1 and recovered["posts"] == [c_turns]
    del a_turns


# ── (3) A spool entry past its bound is discarded WITH A REASON ────────────


def test_entry_past_its_byte_bound_is_discarded_with_a_reason(tmp_path):
    """MUTATIONS THAT RED THIS: delete the per-entry bound check (the entry is
    written, `discards` empty, ledger empty); drop `record_discard` (silent
    drop)."""
    root = tmp_path
    big = [{"role": "assistant", "content": "x" * 4000} for _ in range(4)]
    bounds = Bounds(max_entries=100, max_total_bytes=10_000_000, max_entry_bytes=2000)

    result = write_spool_entry(root, _snapshot("sess-big", big), bounds)

    assert result["written"] is False
    assert len(result["discards"]) == 1
    assert result["discards"][0]["reason"] == "entry_too_large"
    assert "max_entry_bytes=2000" in result["discards"][0]["detail"]
    assert read_spool_meta(root, "sess-big") is None, "not on disk"

    # Observable: the append-only ledger names the session and the reason.
    ledger = read_discards(root)
    assert len(ledger) == 1
    assert ledger[0]["session_id"] == "sess-big"
    assert ledger[0]["reason"] == "entry_too_large"


def test_the_count_bound_REFUSES_a_new_entry_rather_than_evicting_undelivered(tmp_path):
    """capture-loss: at the count ceiling with NOTHING filed, the NEW session is
    refused, loudly — an undelivered backlog is never deleted.

    MUTATION THAT REDS THIS: drop the `spool_saturated` admission guard from
    `write_spool_entry` (or let `prune_spool` reap an unfiled entry again) ->
    s1 is destroyed to admit s3.
    """
    root = tmp_path
    bounds = Bounds(max_entries=2, max_total_bytes=10_000_000, max_entry_bytes=10_000)
    for sid in ("s1", "s2", "s3"):
        write_spool_entry(root, _snapshot(sid, [{"role": "user", "content": sid}]), bounds)

    assert read_spool_meta(root, "s1") is not None, "the oldest UNDELIVERED entry survives"
    assert read_spool_meta(root, "s2") is not None
    assert read_spool_meta(root, "s3") is None, "the NEW session is the one refused"
    ledger = read_discards(root)
    assert ledger[-1]["session_id"] == "s3"
    assert ledger[-1]["reason"] == "spool_saturated"


def test_the_count_bound_reaps_a_FILED_entry_before_an_UNFILED_one(tmp_path):
    """#6388: at the ceiling, the safe loss goes first — a DELIVERED entry, not
    the only copy of an undelivered conversation.

    The spool is a delivery queue, not an age-ordered cache: a filed entry's
    content is already on the wire (and the Pi/Claude session log still holds
    it locally), while an unfiled entry is the ONLY copy of a conversation the
    user never got into the graph. Pure oldest-first inverts that priority in a
    MIXED spool — one whose backlog is older than its successes, which any
    partial drain produces: newer sessions file while older ones stay deferred
    (saturated backoff; a keyless window retried once a key appears) — and the
    cap then reaps the backlog it was supposed to deliver. This test builds
    exactly that shape, which is the shape the fix is about.

    MUTATION THAT REDS THIS: rank by age alone (drop the filed-first class from
    `prune_spool`'s sort key) -> the UNFILED `backlog` entry is reaped and the
    delivered one survives.
    """
    root = tmp_path
    bounds = Bounds(max_entries=2, max_total_bytes=10_000_000, max_entry_bytes=10_000)
    # Age order is deterministic and puts the UNDELIVERED entry first: both
    # carries would sort equal by timestamp inside one clock tick, so
    # `session_id` is the tiebreak.
    write_spool_entry(root, _snapshot("backlog", [{"role": "user", "content": "b"}]), bounds)
    write_spool_entry(root, _snapshot("delivered", [{"role": "user", "content": "d"}]), bounds)
    server = _Server()
    filed = flush_spool(root, server.post, now=1.0, only_session_id="delivered")
    assert filed.filed == 1 and server.posts == 1, "the newer entry IS on the wire"
    assert _entry_is_filed(read_spool_meta(root, "delivered"))
    assert not _entry_is_filed(read_spool_meta(root, "backlog"))

    # The third entry crosses the ceiling: something must go.
    write_spool_entry(root, _snapshot("fresh", [{"role": "user", "content": "f"}]), bounds)

    assert read_spool_meta(root, "delivered") is None, (
        "the already-filed entry is the SAFE loss and must be reaped first"
    )
    assert read_spool_meta(root, "backlog") is not None, (
        "never trade an undelivered conversation for disk space we can get "
        "from a delivered one"
    )
    assert read_spool_meta(root, "fresh") is not None
    evicted = [d for d in read_discards(root) if d["session_id"] == "delivered"]
    assert len(evicted) == 1
    assert evicted[0]["reason"] == "spool_count_exceeded"
    assert "already filed" in evicted[0]["detail"], (
        "the ledger must name which class of loss this was: the log line is "
        "the only surface a cap eviction has"
    )


def test_an_all_undelivered_spool_REFUSES_new_work_and_names_the_state(tmp_path):
    """capture-loss (2026-11-01): the cap must never trade an undelivered
    conversation for room. When EVERY candidate is undelivered the spool is
    SATURATED: it refuses the new session and the ledger says so. This supersedes
    #6388's "when every candidate is undelivered the oldest undelivered entry is
    reaped and the record says so" — bounded disk is still kept (a refused write
    adds nothing), without unlinking the only copy of a conversation.

    MUTATION THAT REDS THIS: let the cap reap an unfiled entry -> u1 is gone and
    no `spool_saturated` line exists.
    """
    root = tmp_path
    bounds = Bounds(max_entries=2, max_total_bytes=10_000_000, max_entry_bytes=10_000)
    for sid in ("u1", "u2", "u3"):
        write_spool_entry(root, _snapshot(sid, [{"role": "user", "content": sid}]), bounds)

    assert read_spool_meta(root, "u1") is not None, "the backlog is never reaped"
    refused = [d for d in read_discards(root) if d["reason"] == "spool_saturated"]
    assert len(refused) == 1 and refused[0]["session_id"] == "u3", (
        "the NEW session is refused, and the refusal is recorded loudly"
    )
    assert read_spool_meta(root, "u3") is None


def test_the_byte_bound_REFUSES_new_work_when_only_undelivered_remain(tmp_path):
    """MUTATION THAT REDS THIS: drop the byte condition from `spool_saturated`
    (or the admission guard) -> b1 is unlinked and no `spool_saturated` line
    exists."""
    root = tmp_path
    turns = [{"role": "user", "content": "y" * 2000}]
    bounds = Bounds(max_entries=100, max_total_bytes=6000, max_entry_bytes=10_000)
    for sid in ("b1", "b2", "b3", "b4"):
        write_spool_entry(root, _snapshot(sid, turns), bounds)

    assert read_spool_meta(root, "b1") is not None, "no undelivered entry is evicted"
    assert any(d["reason"] == "spool_saturated" for d in read_discards(root))


def test_the_byte_bound_bounds_GROWTH_of_an_existing_entry(tmp_path):
    """capture-loss residual 6: admission used to be asked about the spool AS IT
    IS ("is it already at a ceiling?"), never about the write itself — and
    `max_entry_bytes` is PER-ENTRY. So an EXISTING entry could grow the spool past
    `max_total_bytes` with no eviction path at all: the reviewer measured 3.07x the
    byte ceiling with an EMPTY ledger, and the theoretical worst case
    (`max_entries` x `max_entry_bytes`) is far above the declared ceiling.
    Admission now projects the write, so the declared bound is the real bound.

    MUTATION THAT REDS THIS: drop `projected_bytes` / `replaces_session_id` from
    the `spool_saturated` call -> the big turn lands, `written` is True, and the
    bytes on disk exceed the ceiling.
    """
    from tortoise import capture_spool as sp

    roomy = sp.Bounds(max_total_bytes=10_000_000, max_entry_bytes=100_000)
    write_spool_entry(tmp_path, _snapshot("g", [{"role": "user", "content": "a"}]), roomy)
    settled = sp._entry_bytes(tmp_path, "g")
    # Room for the entry as it stands plus a LITTLE — not for a big append. The
    # entry stays under `max_entry_bytes`, so the PER-ENTRY bound is not what
    # refuses it: only the aggregate byte ceiling can.
    tight = sp.Bounds(max_entries=100, max_total_bytes=settled + 50,
                      max_entry_bytes=100_000)

    # A small append still fits: the bound refuses only what does not.
    small = write_spool_entry(
        tmp_path,
        _snapshot("g", [{"role": "user", "content": "a"},
                        {"role": "assistant", "content": "b"}]),
        tight)
    assert small["written"] is True, "a growth that FITS must not be refused"
    kept = len(read_spool_turns(tmp_path, "g"))

    big = write_spool_entry(
        tmp_path,
        _snapshot("g", [{"role": "user", "content": "a"},
                        {"role": "assistant", "content": "y" * 20_000}]),
        tight)

    assert big["written"] is False, "a growth that crosses the ceiling is REFUSED"
    assert read_spool_meta(tmp_path, "g") is not None, "what we already had is KEPT"
    assert len(read_spool_turns(tmp_path, "g")) == kept, "the stored turns are untouched"
    refused = [d for d in read_discards(tmp_path) if d["reason"] == "spool_saturated"]
    assert refused and refused[-1]["session_id"] == "g"
    assert "GROWTH" in refused[-1]["detail"], (
        "the ledger must distinguish a refused growth from a refused new session")
    # The declared bound is now the REAL bound.
    assert sp._entry_bytes(tmp_path, "g") <= tight.max_total_bytes


def test_a_single_new_entry_cannot_cross_the_byte_ceiling_on_its_own(tmp_path):
    """The other direction of the same projection gap: a NEW entry large enough to
    cross the byte ceiling by itself was admitted, because `spool_saturated`
    answered about the PRESENT total (which was under the ceiling) and nothing is
    evictable afterwards.

    MUTATION THAT REDS THIS: call `spool_saturated(root, bounds)` without the
    projection -> the big session is written and the spool sits over its ceiling.
    """
    from tortoise import capture_spool as sp

    write_spool_entry(tmp_path, _snapshot("small", [{"role": "user", "content": "a"}]),
                      sp.Bounds(max_total_bytes=10_000_000, max_entry_bytes=100_000))
    settled = sp._entry_bytes(tmp_path, "small")
    tight = sp.Bounds(max_entries=100, max_total_bytes=settled + 50,
                      max_entry_bytes=100_000)

    big = write_spool_entry(
        tmp_path,
        _snapshot("big-new", [{"role": "assistant", "content": "z" * 20_000}]),
        tight)

    assert big["written"] is False
    assert read_spool_meta(tmp_path, "big-new") is None, "nothing to keep: never on disk"
    assert any(d["reason"] == "spool_saturated" and d["session_id"] == "big-new"
               for d in read_discards(tmp_path))
    assert sp._entry_bytes(tmp_path, "small") <= tight.max_total_bytes


def test_the_entry_being_written_cannot_admit_itself(tmp_path):
    """A FILED entry normally makes room (it is the zero-cost reclaim). The entry
    BEING WRITTEN cannot: `prune_spool` is handed `keep_session_id` and never
    evicts it, so counting it as reclaimable would admit a write nothing can make
    room for.

    MUTATION THAT REDS THIS: drop the `!= replaces_session_id` guard from
    `spool_saturated` -> the growth of the only, already-filed entry is admitted.
    """
    from tortoise import capture_spool as sp

    roomy = sp.Bounds(max_total_bytes=10_000_000, max_entry_bytes=100_000)
    write_spool_entry(tmp_path, _snapshot("only", [{"role": "user", "content": "a"}]),
                      roomy)
    flush_spool(tmp_path, _Server().post, now=time.time())
    assert _entry_is_filed(read_spool_meta(tmp_path, "only")), "the premise: it is on the wire"
    size = sp._entry_bytes(tmp_path, "only")
    tight = sp.Bounds(max_entries=100, max_total_bytes=size + 50, max_entry_bytes=100_000)

    bigger = write_spool_entry(
        tmp_path,
        _snapshot("only", [{"role": "user", "content": "a"},
                           {"role": "assistant", "content": "w" * 20_000}]),
        tight)

    assert bigger["written"] is False, (
        "the entry being written must never count as its own reclaim")
    assert sp._entry_bytes(tmp_path, "only") <= tight.max_total_bytes


# ── (3b) #10479 review round 4 — the refusal must agree with the prune it
#         relies on, and it must be VISIBLE where the operator looks ────────


def test_a_reclaimable_orphan_does_not_make_the_spool_SATURATED(tmp_path):
    """`spool_saturated` counted a quarantined `.orphan`'s bytes in `total` and
    then answered the evictability question from LIVE metas only — "is anything
    FILED?". `prune_spool` DOES reap orphans under the byte ceiling, so a spool
    pushed over its byte ceiling BY AN ORPHAN reported SATURATED, which refused
    the write, and the refusal's only path to prune is the very write it refuses:
    the orphan prune was entitled to delete was never deleted, and every later
    capture was refused for a reason prune could have cleared. The refusal
    OUTLIVED its own condition, permanently.

    MUTATION THAT REDS THIS: drop the `- reclaimable_orphan_bytes` credit from
    `spool_saturated`'s byte tests -> `written` is False, a `spool_saturated`
    line is recorded, and the orphan is still on disk.
    """
    from tortoise import capture_spool as sp

    bounds = sp.Bounds(max_entries=10, max_total_bytes=6000, max_entry_bytes=20_000)
    write_spool_entry(tmp_path, _snapshot("live", [{"role": "user", "content": "a"}]),
                      bounds)
    # A 9 KB quarantined log against a 6 KB ceiling: the ORPHAN is what puts the
    # spool over, and prune may reclaim it.
    log = sp._log_path(tmp_path, "quarantined")
    log.write_bytes(b"z" * 9000)
    orphan = log.with_name(log.name + ".orphan")
    log.rename(orphan)

    written = write_spool_entry(
        tmp_path, _snapshot("fresh", [{"role": "user", "content": "b"}]), bounds)

    assert written["written"] is True, (
        "a spool over its byte ceiling BY RECLAIMABLE ORPHAN BYTES is not saturated")
    assert not [d for d in read_discards(tmp_path) if d["reason"] == "spool_saturated"]
    assert not orphan.exists(), "prune ran, so the orphan it may delete is gone"
    assert read_spool_meta(tmp_path, "live") is not None, "the backlog is still whole"


def test_an_orphan_cannot_relieve_a_COUNT_ceiling(tmp_path):
    """The orphan credit is BYTE-ONLY, and it has to be: `prune_spool`'s orphan
    pass is gated on `total > max_total_bytes`, so an orphan never reduces the
    ENTRY COUNT. Treating "an orphan exists" as room for a count overage would
    admit a write into a ceiling nothing can clear.

    MUTATION THAT REDS THIS: `return not orphans` (instead of the byte-gated
    test) -> the third entry is written into a spool over `max_entries`.
    """
    from tortoise import capture_spool as sp

    bounds = sp.Bounds(max_entries=2, max_total_bytes=10_000_000, max_entry_bytes=10_000)
    for sid in ("c1", "c2"):
        write_spool_entry(tmp_path, _snapshot(sid, [{"role": "user", "content": sid}]),
                          bounds)
    log = sp._log_path(tmp_path, "orphaned")
    log.write_bytes(b"z" * 64)
    log.rename(log.with_name(log.name + ".orphan"))

    refused = write_spool_entry(
        tmp_path, _snapshot("c3", [{"role": "user", "content": "c3"}]), bounds)

    assert refused["written"] is False, "an orphan cannot make COUNT room"
    assert read_spool_meta(tmp_path, "c3") is None
    assert any(d["reason"] == "spool_saturated" for d in read_discards(tmp_path))


def test_an_over_bound_GROWTH_leaves_a_FILEABLE_entry_fileable(tmp_path):
    """The per-entry bound is asked twice, about two different things: what THIS
    WRITE would store, and what is ALREADY on disk (what the drain would POST).
    Marking the entry terminal abandons delivery FOREVER — `_flush_one` skips it,
    `count_pending_captures` excludes it — so it is only correct when the STORED
    content is itself over the bound. When the stored content is under it (the
    reviewer's 1032-byte conversation) the write must simply be REFUSED: the
    capture is legal and the server would have accepted it.

    MUTATION THAT REDS THIS: mark terminal whenever `prior` exists (the pre-fix
    branch) -> `_terminal_marker` is set, `count_pending_captures` is 0, and the
    drain files nothing.
    """
    from tortoise import capture_spool as sp

    roomy = sp.Bounds(max_total_bytes=10_000_000, max_entry_bytes=1_000_000)
    write_spool_entry(tmp_path, _snapshot("legal"), roomy)
    on_disk = sp._entry_bytes(tmp_path, "legal")
    # The stored entry fits with room to spare; the GROWTH below does not.
    tight = sp.Bounds(max_entries=100, max_total_bytes=10_000_000,
                      max_entry_bytes=on_disk + 50)

    result = sp.write_spool_entry(
        tmp_path,
        _snapshot("legal", turns=[*TURNS, {"role": "user", "content": "y" * 20_000}]),
        tight)

    assert result["written"] is False, "the growth is refused"
    assert result["bytes"] == on_disk, "and it names what is actually on disk"
    meta = read_spool_meta(tmp_path, "legal")
    assert sp._terminal_marker(meta) is None, (
        "a FILEABLE entry must not be marked terminal — that abandons delivery")
    assert read_spool_turns(tmp_path, "legal") == TURNS, "the stored content is untouched"
    recorded = read_discards(tmp_path)[-1]
    assert recorded["reason"] == "entry_growth_refused"
    assert sp.is_lost_discard(recorded) is False, "a refused growth destroyed nothing"
    assert sp.count_pending_captures(tmp_path) == 1, "it is still pending work"

    # …and the drain actually delivers it, which is the whole point.
    server = _Server()
    summary = flush_spool(tmp_path, server.post, now=time.time())
    assert summary.filed == 1 and server.posts == 1
    assert sp.is_lost_discard(recorded) is False and summary.lost == []


def test_the_terminal_arm_is_decided_by_the_ON_DISK_size(tmp_path):
    """The other half of the same rule: when the STORED content is itself over the
    per-entry bound, no attempt could ever file it, so it IS retained and marked
    terminal (`_quarantine_entry`, #7708).

    MUTATION THAT REDS THIS: branch on `entry_bytes` (the refused write) instead
    of the on-disk size -> a 1-byte bound leaves the entry filable forever.
    """
    from tortoise import capture_spool as sp

    roomy = sp.Bounds(max_total_bytes=10_000_000, max_entry_bytes=1_000_000)
    write_spool_entry(tmp_path, _snapshot("stuck"), roomy)
    on_disk = sp._entry_bytes(tmp_path, "stuck")
    # One byte BELOW what is already stored: the stored entry can never be filed.
    tight = sp.Bounds(max_entries=100, max_total_bytes=10_000_000,
                      max_entry_bytes=on_disk - 1)

    sp.write_spool_entry(
        tmp_path,
        _snapshot("stuck", turns=[*TURNS, {"role": "user", "content": "more"}]),
        tight)

    meta = read_spool_meta(tmp_path, "stuck")
    assert sp._terminal_marker(meta) is not None, "unfilable on disk is terminal"
    assert meta["terminal_failure"]["reason"] == "entry_too_large"
    assert sp.count_pending_captures(tmp_path) == 0, "terminal is never retried"
    assert read_spool_turns(tmp_path, "stuck") == TURNS, "and never deleted"


def test_retention_is_a_property_of_the_CASE_not_of_the_reason(tmp_path):
    """`entry_too_large` has two arms with OPPOSITE outcomes: a previously spooled
    entry is kept and marked terminal, while a FRESH oversized snapshot never
    reached the disk at all. Folding them into one reason-keyed frozenset made the
    instrument report a capture that never existed as "not lost".

    MUTATION THAT REDS THIS: key `is_lost_discard` on the reason alone -> the
    fresh arm answers False (nothing was retained).
    """
    from tortoise import capture_spool as sp

    fresh = sp.write_spool_entry(
        tmp_path,
        _snapshot("never-stored", turns=[{"role": "user", "content": "y" * 4000}]),
        sp.Bounds(max_entry_bytes=10))
    record = fresh["discards"][-1]
    assert record["reason"] == "entry_too_large"
    assert record["retained"] is False, "the RECORD says nothing was kept"
    assert sp.is_lost_discard(record) is True, (
        "a snapshot that never reached the disk is a LOSS, not a retention")
    assert not sp.is_spooled(tmp_path, "never-stored")

    # The arm that DOES retain is unchanged, and needs no flag to say so.
    assert sp.is_lost_discard({"reason": "spool_saturated"}) is False
    assert sp.is_lost_discard({"reason": "entry_too_large"}) is False
    assert sp.is_lost_discard({"reason": "spool_count_exceeded"}) is True


def test_a_REFUSED_session_records_once_per_spool_state(tmp_path):
    """A refused session re-snapshots on EVERY turn and has no entry to carry a
    dedupe marker, so an unconditional record appends one ledger line per turn for
    its whole life — into `discarded.jsonl`, which lives in the spool ROOT and is
    counted against no ceiling. Same event, one line; a different session, or any
    change in the spool, is a new event and is recorded.

    MUTATION THAT REDS THIS: record the refusal unconditionally (the pre-fix
    `record_discard`) -> four refusals of one session produce four lines.
    """
    from tortoise import capture_spool as sp

    bounds = sp.Bounds(max_entries=1, max_total_bytes=10_000_000, max_entry_bytes=10_000)
    write_spool_entry(tmp_path, _snapshot("held", [{"role": "user", "content": "h"}]),
                      bounds)

    for size in (1, 2, 3, 4):
        refused = sp.write_spool_entry(
            tmp_path,
            _snapshot("refused", [{"role": "user", "content": "r" * size}]),
            bounds)
        assert refused["written"] is False
        assert refused["discards"][-1]["reason"] == "spool_saturated"

    def lines():
        return [d for d in read_discards(tmp_path) if d["reason"] == "spool_saturated"]

    assert len(lines()) == 1, f"one refusal, one line: {len(lines())}"

    # A DIFFERENT session is a different event.
    sp.write_spool_entry(
        tmp_path, _snapshot("refused-too", [{"role": "user", "content": "x"}]), bounds)
    assert len(lines()) == 2

    # …and so is a refusal measured against a CHANGED spool: the entry set is
    # different, so "nothing evictable" is a new observation, not a repeat.
    sp._remove_entry_files(tmp_path, "held")
    write_spool_entry(tmp_path, _snapshot("held-2", [{"role": "user", "content": "h"}]), bounds)
    sp.write_spool_entry(
        tmp_path, _snapshot("refused", [{"role": "user", "content": "r"}]), bounds)
    assert len(lines()) == 3


def test_TWO_sessions_refused_alternately_do_not_re_amplify(tmp_path):
    """The dedupe stamp is a BOUNDED MAP of (session, reason) pairs, not one slot.

    A single slot holds only the LAST refusal, so with A and B both refused while
    the spool sits unchanged (a refusal writes nothing, so the spool fingerprint
    never moves) they overwrite each other and EACH appends a ledger line on its
    NEXT turn — one line per turn per refused session, forever. That is not a
    corner: the shape this seam is built for is an indefinite keyless backlog,
    where every session on the box is refused and several run at once.

    MUTATION THAT REDS THIS: restore the single-slot stamp (read one record, write
    one record) -> the alternating refusals produce 8 lines instead of 2.
    """
    from tortoise import capture_spool as sp

    bounds = sp.Bounds(max_entries=1, max_total_bytes=10_000_000, max_entry_bytes=10_000)
    write_spool_entry(tmp_path, _snapshot("held", [{"role": "user", "content": "h"}]),
                      bounds)

    def refuse(session_id: str, size: int) -> None:
        refused = sp.write_spool_entry(
            tmp_path,
            _snapshot(session_id, [{"role": "user", "content": "r" * size}]),
            bounds)
        assert refused["written"] is False

    # ALTERNATING refusals of two sessions against an UNCHANGED spool.
    for size in (1, 2, 3, 4):
        refuse("refused-a", size)
        refuse("refused-b", size)

    lines = [d for d in read_discards(tmp_path) if d["reason"] == "spool_saturated"]
    assert len(lines) == 2, (
        f"one line per (session, unchanged spool), not per turn: {len(lines)}")
    assert {d["session_id"] for d in lines} == {"refused-a", "refused-b"}

    # Each pair is still independently recorded when the state moves.
    sp._remove_entry_files(tmp_path, "held")
    write_spool_entry(tmp_path, _snapshot("held-2", [{"role": "user", "content": "h"}]),
                      bounds)
    refuse("refused-a", 9)
    refuse("refused-b", 9)
    assert len([d for d in read_discards(tmp_path)
                if d["reason"] == "spool_saturated"]) == 4


def test_the_refusal_stamp_is_BOUNDED_and_evicts_oldest_first(tmp_path):
    """The map must be bounded, or it is just the append-only file it replaced.

    `CAPTURE_REFUSAL_STAMP_MAX` distinct (session, reason) pairs are remembered;
    the oldest-written pair is evicted first, so the only failure an eviction can
    produce is a RE-record of a refusal that is still happening — never a silent
    drop. The ledger, which is the record of truth, is unaffected: every DISTINCT
    event is still one line.

    MUTATION THAT REDS THIS: write the history unbounded (`refreshed`, no slice)
    -> the stamp file holds MAX+3 entries; keep the OLDEST instead of the newest
    (`refreshed[:MAX]`) -> the freshly-refused session is not remembered and
    repeats.
    """
    from tortoise import capture_spool as sp

    bounds = sp.Bounds(max_entries=1, max_total_bytes=10_000_000, max_entry_bytes=10_000)
    write_spool_entry(tmp_path, _snapshot("held", [{"role": "user", "content": "h"}]),
                      bounds)
    window = sp.CAPTURE_REFUSAL_STAMP_MAX
    assert window >= 2, "a one-entry window is the single slot this replaced"

    sessions = [f"s{i}" for i in range(window + 3)]
    for session_id in sessions:
        sp.write_spool_entry(
            tmp_path, _snapshot(session_id, [{"role": "user", "content": "r"}]), bounds)

    stamps = json.loads(
        (tmp_path / sp.CAPTURE_REFUSAL_STAMP_FILE).read_text(encoding="utf-8"))["refusals"]
    assert len(stamps) == window, f"bounded window: {len(stamps)} != {window}"
    assert [s["session_id"] for s in stamps] == sessions[-window:], (
        "oldest-written evicted first; the newest refusals are the ones remembered")

    # The ledger is the record of truth and is not truncated by the window.
    lines = [d for d in read_discards(tmp_path) if d["reason"] == "spool_saturated"]
    assert len(lines) == len(sessions)


def test_the_refusal_stamp_is_READ_CROSS_LEG(tmp_path):
    """The two legs share ONE spool directory and ONE ledger, so a stamp written
    by either leg must suppress a repeat the other observes for the same session
    (the store-sync backstop re-offers `~/.pi/agent/sessions/**` after the hook
    leg). That is only possible if both legs key on the SAME string
    (`<name-digest>:<mtime_ns>`) — the Pi leg used to store a NUMBER, which can
    never equal this leg's string, so neither leg suppressed the other's repeat.

    MUTATION THAT REDS THIS: read only the single-record shape (ignore a
    `refusals` map) -> the stamp is not matched, a duplicate line is appended.
    Also RED (in the TS twin) if `entries_stamp` is a number.
    """
    from tortoise import capture_spool as sp

    bounds = sp.Bounds(max_entries=1, max_total_bytes=10_000_000, max_entry_bytes=10_000)
    write_spool_entry(tmp_path, _snapshot("held", [{"role": "user", "content": "h"}]),
                      bounds)

    # The stamp the OTHER leg writes for a refusal of this same session: the map
    # shape, the string key, the ledger line it produced.
    stamp = sp._entries_dir_stamp(tmp_path)
    assert re.fullmatch(r"[0-9a-f]{16}:\d+", stamp), (
        f"the cross-leg key shape is `<16-hex-name-digest>:<mtime-ns>`: {stamp!r}")
    prior = {"reason": "spool_saturated", "session_id": "refused", "at": "x"}
    (tmp_path / sp.CAPTURE_REFUSAL_STAMP_FILE).write_text(
        json.dumps({"refusals": [{
            "session_id": "refused",
            "reason": "spool_saturated",
            "entries_stamp": stamp,
            "record": prior,
        }]}) + "\n",
        encoding="utf-8")

    refused = sp.write_spool_entry(
        tmp_path, _snapshot("refused", [{"role": "user", "content": "r"}]), bounds)
    assert refused["written"] is False
    assert [d for d in read_discards(tmp_path)
            if d["reason"] == "spool_saturated"] == [], (
        "the other leg's stamp suppresses this leg's repeat — no duplicate line")
    assert refused["discards"][-1] == prior, (
        "the caller is still told the state: a suppressed repeat returns the prior "
        "line rather than inventing an event")


def _counting_scans(monkeypatch):
    """Count every full meta scan the spool module performs (parses every meta).

    The scan is ``_scan_spool``: #12483 made it return the stems of the entries
    it could not READ as well as the parsed metas (the ceilings must count their
    bytes), so ``list_spool_metas`` is a thin projection of it — instrumenting
    that name would count nothing on the ceiling paths, which are exactly the
    paths this measures.
    """
    from tortoise import capture_spool as sp

    calls: list[bool] = []
    real = sp._scan_spool

    def counting(root, *, repair=True):
        calls.append(repair)
        return real(root, repair=repair)

    monkeypatch.setattr(sp, "_scan_spool", counting)
    return calls


def test_a_REFUSED_session_does_not_re_scan_the_spool_every_turn(tmp_path, monkeypatch):
    """A refused session re-snapshots on EVERY `turn_end`, synchronously, and the
    admission guard used to re-derive the SAME verdict from a full parse of every
    meta each time — measured 1337-1730 ms at 20 000 entries, i.e. per-turn agent
    latency, on exactly the box this PR is about.

    A refusal writes nothing, so the spool state the verdict was measured against
    is the state the next turn sees. The refusal stamp already records that
    verdict's inputs; a repeat must be answered from it, not re-scanned.

    MUTATION THAT REDS THIS: call `spool_saturated` from the write path
    unconditionally (the pre-fix call site) -> five refused turns, five full
    scans.
    """
    from tortoise import capture_spool as sp

    bounds = sp.Bounds(max_entries=1, max_total_bytes=10_000_000, max_entry_bytes=10_000)
    write_spool_entry(tmp_path, _snapshot("held", [{"role": "user", "content": "h"}]),
                      bounds)
    calls = _counting_scans(monkeypatch)

    for size in (1, 2, 3, 4, 5):
        refused = sp.write_spool_entry(
            tmp_path, _snapshot("refused", [{"role": "user", "content": "r" * size}]),
            bounds)
        assert refused["written"] is False
        assert refused["discards"][-1]["reason"] == "spool_saturated"

    assert len(calls) == 1, (
        "the FIRST refusal costs one scan; every repeat of the same refusal at the "
        f"same spool state is answered from the stamp: {len(calls)} scans")


def test_an_admitted_write_does_not_parse_the_spool_to_prove_it_fits(tmp_path, monkeypatch):
    """The other half of the same cost: the guard ran a full parse on EVERY write,
    on top of the parse `prune_spool` pays immediately after. A spool nowhere
    near a ceiling must not parse a single meta to prove it.

    MUTATION THAT REDS THIS: run the guard's `spool_saturated` unconditionally ->
    two scans per admitted write (guard + prune) instead of one.
    """
    from tortoise import capture_spool as sp

    calls = _counting_scans(monkeypatch)
    out = sp.write_spool_entry(
        tmp_path, _snapshot("live", [{"role": "user", "content": "hi"}]),
        sp.Bounds())
    assert out["written"] is True
    assert len(calls) == 1, (
        "one scan per admitted write (prune's), not two: the admission guard is "
        f"answered from the directory listing: {len(calls)} scans")


def test_the_fast_admission_answer_CANNOT_outlive_its_condition(tmp_path):
    """The stamp short-circuit is a CACHED VERDICT, and a cached verdict that
    cannot be invalidated is the exact defect this PR exists to remove (a refusal
    that outlives the condition prune is entitled to clear). Two ways it could
    go stale, both pinned here:

    * the spool CHANGES — a reaping frees room, so the next write must be ADMITTED;
    * the write SHRINKS below what was refused — saturation is monotone in the
      projection, so a smaller one is re-derived rather than guessed.

    MUTATION THAT REDS THIS: return the stamped verdict without comparing the
    `entries_stamp` / `projected_bytes` -> the freed (or smaller) write is refused
    forever.
    """
    from tortoise import capture_spool as sp

    # --- (a) the state moves: a reaping makes room for the SAME session again.
    count_bounds = sp.Bounds(max_entries=1, max_total_bytes=10_000_000,
                             max_entry_bytes=10_000)
    write_spool_entry(tmp_path, _snapshot("held", [{"role": "user", "content": "h"}]),
                      count_bounds)
    first = sp.write_spool_entry(
        tmp_path, _snapshot("refused", [{"role": "user", "content": "r"}]), count_bounds)
    assert first["written"] is False

    sp._remove_entry_files(tmp_path, "held")  # room again: the spool state moved
    second = sp.write_spool_entry(
        tmp_path, _snapshot("refused", [{"role": "user", "content": "r"}]), count_bounds)
    assert second["written"] is True, (
        "the condition the refusal was measured against is gone; the write must land")

    # --- (b) the projection shrinks. A 9 KB NEW session refuses on the BYTE
    # ceiling (nothing is filed, nothing is evictable); the next turn of a
    # COMPACTED transcript is 100 bytes and fits with room to spare.
    shrink = tmp_path / "shrink"
    byte_bounds = sp.Bounds(max_entries=100, max_total_bytes=6000,
                            max_entry_bytes=100_000)
    write_spool_entry(shrink, _snapshot("held", [{"role": "user", "content": "h"}]),
                      byte_bounds)
    big = sp.write_spool_entry(
        shrink, _snapshot("grew", [{"role": "user", "content": "x" * 9000}]),
        byte_bounds)
    assert big["written"] is False
    assert big["discards"][-1]["reason"] == "spool_saturated"
    small = sp.write_spool_entry(
        shrink, _snapshot("grew", [{"role": "user", "content": "x" * 100}]),
        byte_bounds)
    assert small["written"] is True, (
        "a projection SMALLER than the refused one says nothing about this write; "
        "it must be re-derived, not answered from the stamp")


def test_the_fast_admission_answer_honours_the_CEILINGS_it_was_measured_against(tmp_path):
    """A stamp is a verdict about ONE set of ceilings. Reusing it under a larger
    `Bounds` would refuse a write that now has room — a refusal invented by the
    optimisation rather than by the spool.

    MUTATION THAT REDS THIS: drop the `bounds` term from the stamp comparison ->
    the loose-bounds write is refused from the tight-bounds stamp.
    """
    from tortoise import capture_spool as sp

    tight = sp.Bounds(max_entries=1, max_total_bytes=10_000_000, max_entry_bytes=10_000)
    loose = sp.Bounds(max_entries=5, max_total_bytes=10_000_000, max_entry_bytes=10_000)
    write_spool_entry(tmp_path, _snapshot("held", [{"role": "user", "content": "h"}]),
                      tight)
    refused = sp.write_spool_entry(
        tmp_path, _snapshot("refused", [{"role": "user", "content": "r"}]), tight)
    assert refused["written"] is False

    admitted = sp.write_spool_entry(
        tmp_path, _snapshot("refused", [{"role": "user", "content": "r"}]), loose)
    assert admitted["written"] is True, (
        "the refusal was measured against max_entries=1; the same spool admits this "
        "write at max_entries=5")

    # …and the stamp records the inputs the reuse depends on, as ONE string both
    # legs can write identically (a key/value map would have to agree on a
    # camelCase spelling across two languages).
    stamps = json.loads(
        (tmp_path / sp.CAPTURE_REFUSAL_STAMP_FILE).read_text(encoding="utf-8"))["refusals"]
    refused_stamp = next(
        (s for s in stamps if s["reason"] == "spool_saturated"), None)
    assert refused_stamp is not None, (
        f"the refusal stamp records no spool_saturated stamp at all; stamps={stamps}")
    assert refused_stamp["bounds"] == sp._bounds_stamp(tight) == "1:10000000", refused_stamp
    assert isinstance(refused_stamp["projected_bytes"], int), refused_stamp
    assert refused_stamp["replaces_session_id"] is None, refused_stamp


def test_the_cheap_admission_scan_NEVER_under_counts_a_symlinked_entry(tmp_path):
    """The directory listing is an UPPER bound on the spool's real size, and the
    one direction that could hurt is the other one: an UNDER-count would admit a
    write the real predicate refuses. A symlinked entry is exactly that trap —
    `_entry_bytes` follows the link and counts what `prune_spool` would free,
    while the link's OWN size is the length of a path.

    MUTATION THAT REDS THIS: sum `lstat` sizes for every dirent instead of
    refusing a non-regular file -> the cheap answer says `fits`, the guard admits,
    and the spool settles over its ceiling.
    """
    from tortoise import capture_spool as sp

    assert sp._cheap_spool_scan(tmp_path) is None, "a spool with no entries/ at all"

    entries = tmp_path / "entries"
    entries.mkdir(parents=True, exist_ok=True)
    target = tmp_path / "outside.jsonl"
    target.write_text("x" * 50_000, encoding="utf-8")
    key = sp.entry_key("linked")
    (entries / f"{key}.turns.jsonl").symlink_to(target)
    (entries / f"{key}.meta.json").write_text(
        json.dumps({"version": 1, "session_id": "linked", "capture_key": "k",
                    "attempts": 0, "next_attempt_at_ms": 0}),
        encoding="utf-8")

    assert sp._entry_bytes(tmp_path, "linked") >= 50_000, (
        "`_entry_bytes` follows the link: what prune counts is the target")
    assert sp._cheap_spool_scan(tmp_path) is None, (
        "a non-regular dirent is not a shape this scan can bound")

    # The real predicate still sees the 50 KB the link points at, so the write is
    # refused — which is why the cheap scan must never answer this spool itself.
    bounds = sp.Bounds(max_entries=100, max_total_bytes=20_000, max_entry_bytes=100_000)
    refused = sp.write_spool_entry(
        tmp_path, _snapshot("new", [{"role": "user", "content": "n"}]), bounds)
    assert refused["written"] is False
    assert refused["discards"][-1]["reason"] == "spool_saturated"


def test_the_health_line_NAMES_saturation(tmp_path):
    """`spool_saturated`'s own docstring calls the state "first-class, reported",
    but none of the five health states could say it: a REFUSING box printed
    `DRAINING (n queued)`, byte-identical to a healthy working backlog.

    MUTATION THAT REDS THIS: drop the SATURATED branch -> `draining`.
    """
    from tortoise.capture_spool import Bounds, capture_health_line

    bounds = Bounds(max_entries=2, max_total_bytes=10_000_000, max_entry_bytes=10_000)
    for sid in ("h1", "h2"):
        write_spool_entry(tmp_path, _snapshot(sid, [{"role": "user", "content": sid}]),
                          bounds)
    write_spool_entry(tmp_path, _snapshot("h3", [{"role": "user", "content": "h3"}]),
                      bounds)

    full = capture_health_line(tmp_path, api_key="tt_x", bounds=bounds)
    assert full.state == "saturated"
    assert full.line == "capture: SATURATED (2 queued, refusing new captures)"
    assert full.queued == 2

    # A KEYLESS box is the one that saturates; the cause is kept, not replaced.
    keyless = capture_health_line(tmp_path, api_key="", bounds=bounds)
    assert keyless.state == "saturated"
    assert keyless.line == (
        "capture: SATURATED (no TORTOISE_API_KEY, 2 queued, refusing new captures)")

    # Under a roomier ceiling the SAME spool is merely draining: the state is the
    # CEILING's, not the backlog's.
    roomy = capture_health_line(tmp_path, api_key="tt_x")
    assert roomy.state == "draining"
    assert roomy.line == "capture: DRAINING (2 queued)"


def test_the_health_line_is_not_OK_while_TERMINAL_entries_refuse_everything(tmp_path):
    """The silent-failure case, exactly as the reviewer reproduced it: terminal
    entries are never retried AND never counted, so when they fill the ceiling the
    box refuses every new capture while printing `capture: OK (0 queued)` —
    byte-identical to a healthy box.

    MUTATION THAT REDS THIS: drop the SATURATED branch (or count only pending) ->
    the line reads `capture: OK (0 queued)`.
    """
    from tortoise.capture_spool import (
        Bounds,
        _write_meta,
        capture_health_line,
        count_pending_captures,
    )

    bounds = Bounds(max_entries=2, max_total_bytes=10_000_000, max_entry_bytes=10_000)
    for sid in ("t1", "t2"):
        write_spool_entry(tmp_path, _snapshot(sid, [{"role": "user", "content": sid}]),
                          bounds)
        meta = read_spool_meta(tmp_path, sid)
        meta["terminal_failure"] = {"reason": "http_rejected", "detail": "422",
                                    "at": "now"}
        _write_meta(tmp_path, meta)

    refused = write_spool_entry(
        tmp_path, _snapshot("t3", [{"role": "user", "content": "t3"}]), bounds)
    assert refused["written"] is False, "the ceiling is full of terminal entries"
    assert count_pending_captures(tmp_path) == 0, "and none of them is pending"

    line = capture_health_line(tmp_path, api_key="tt_x", bounds=bounds)
    assert line.state == "saturated", (
        "a box that refuses every capture must not report a healthy state")
    assert line.line == "capture: SATURATED (0 queued, refusing new captures)"


def test_the_ONE_health_scan_answers_both_questions_the_same_way(tmp_path):
    """The health line used to answer "how many are pending?" and "is it
    SATURATED?" with two separate full walks of `entries/` — parsing every meta
    twice, measured at 2221 ms per line on a 20 000-entry spool where one walk is
    ~800 ms. It is one walk now (`_health_scan`), and the arithmetic that decides
    SATURATED lives in one place (`_saturated_for_metas`) so the write path and
    the health line cannot drift.

    This pin is the equivalence proof: for a spool holding one of EVERY shape the
    two walks treat differently — a plain undelivered entry, a FILED entry, a
    TERMINAL entry, a corrupt meta (which counts as PENDING but is excluded from
    the saturation metas), a meta with no usable session id, and a READ-REFUSED
    meta whose bytes are counted by the third element — the combined scan must
    reproduce `count_pending_captures` and `spool_saturated(repair=False)`
    exactly.

    MUTATION THAT REDS THIS: drop the `on_disk - len(metas)` term -> the corrupt
    meta stops counting as pending (3 -> 2) and the box reads healthier than it
    is; or call `spool_saturated` again instead of reusing the metas -> the count
    term below still matches, so the red is the corrupt-meta one; or return a
    constant `0` as `_health_scan`'s third element -> the read-refused entry's
    bytes leave the byte-ceiling verdict the health line reaches.
    """
    from tortoise.capture_spool import (
        Bounds,
        _health_scan,
        _log_path,
        _meta_path,
        _saturated_for_metas,
        _write_meta,
        count_pending_captures,
        spool_saturated,
    )

    roomy = Bounds(max_entries=1000, max_total_bytes=1 << 30, max_entry_bytes=1 << 20)
    # FILED first, and flushed BEFORE anything else is spooled: a flush files
    # every pending entry, so the other three shapes have to arrive after it.
    write_spool_entry(tmp_path, _snapshot("delivered"), roomy)
    assert flush_spool(tmp_path, _Server().post, now=time.time()).filed == 1
    write_spool_entry(tmp_path, _snapshot("undelivered"), roomy)
    write_spool_entry(tmp_path, _snapshot("terminal"), roomy)
    meta = read_spool_meta(tmp_path, "terminal")
    meta["terminal_failure"] = {"reason": "http_rejected", "detail": "422", "at": "now"}
    _write_meta(tmp_path, meta)
    _meta_path(tmp_path, "corrupt").write_text("{not json", encoding="utf-8")
    (tmp_path / "entries" / "nometa.meta.json").write_text(
        json.dumps({"version": 1}), encoding="utf-8")
    # ⛔ AND a READ-REFUSED entry (#14347 review F6). Without it the third element
    # of `_health_scan` is structurally 0 here (`_unreadable_entry_bytes(root, [])`
    # = the parameter default), so forwarding it proves nothing: the mutant
    # `_health_scan` -> `return pending, metas, 0` left this test GREEN. An
    # unreadable meta is now one of the shapes the two walks treat differently, so
    # it belongs in this fixture and the operand must be able to VARY.
    unreadable_meta = _meta_path(tmp_path, "locked")
    unreadable_meta.write_text(
        json.dumps({"version": 1, "session_id": "locked"}), encoding="utf-8")
    _log_path(tmp_path, "locked").write_text(
        "".join(json.dumps(t) + "\n" for t in ({"role": "user", "content": "z" * 64},)),
        encoding="utf-8")
    unreadable_meta.chmod(0o000)
    try:
        scanned = _health_scan(tmp_path)
        assert scanned is not None
        pending, metas, unreadable_bytes, unreadable_count = scanned

        assert unreadable_bytes > 0, (
            "the forwarded operand must be able to VARY, or the equivalence below "
            "is a tautology and a mutant returning a constant 0 stays green")
        # The COUNT half of the same operand (#12483's "both ceilings"): the
        # read-refused entry is absent from `len(metas)`, so a caller that counts
        # only parsed metas reaches a DIFFERENT verdict than the write path.
        assert unreadable_count == 3, (
            "a constant 0 for the fourth element is the same tautology one "
            "ceiling over; the three entries `len(metas)` cannot see are the "
            "READ-REFUSED one, the corrupt meta and the one with no session id")

        assert pending == count_pending_captures(tmp_path) == 4, (
            "pending must mean the same thing on both walks: `undelivered`, plus "
            "the three metas neither walk can read (they may be waiting, so folding "
            "them into 'nothing to do' is the false pass this health state exists "
            "to remove) — and NOT `delivered` or `terminal`, which a drain skips")

        for bounds in (roomy,
                       # The count ceiling binds (two live metas, nothing filed).
                       Bounds(max_entries=1, max_total_bytes=1 << 30,
                              max_entry_bytes=1 << 20),
                       # The byte ceiling binds.
                       Bounds(max_entries=1000, max_total_bytes=1,
                              max_entry_bytes=1 << 20)):
            assert _saturated_for_metas(tmp_path, metas, bounds,
                                        unreadable_bytes=unreadable_bytes,
                                        unreadable_count=unreadable_count) is \
                spool_saturated(tmp_path, bounds, repair=False), (
                    f"the reused metas must reach the SAME verdict: {bounds}")
    finally:
        unreadable_meta.chmod(0o600)


def test_a_HEALTH_read_never_repairs_the_spool_it_describes(tmp_path):
    """The health line now calls `spool_saturated`, which scans the metas — and
    `list_spool_metas` is the DRAIN's *repairing* scanner: it records a
    `corrupt_entry` line, quarantines the turn log to `.orphan` and unlinks the
    meta. A health line printed on every drain must not do any of that, which is
    what `count_pending_captures` states as its own reason for not using it.
    `repair=False` is the contract, and a `SATURATED` verdict is the state where
    getting it wrong is worst: the scan that decides "is anything evictable?"
    would change the answer it is measuring.

    MUTATION THAT REDS THIS: drop `repair=False` from `_spool_health_line`'s
    `spool_saturated` call -> the corrupt meta is removed, its log becomes an
    orphan, and a ledger line is appended by a READ.
    """
    from tortoise.capture_spool import _log_path, _meta_path, capture_health_line, spool_saturated

    sid = "health-readonly"
    write_spool_entry(tmp_path, _snapshot(sid))
    log = _log_path(tmp_path, sid)
    log.write_bytes(b"z" * 64)
    meta = _meta_path(tmp_path, sid)
    meta.write_text("{not json", encoding="utf-8")
    before = sorted(p.name for p in tmp_path.iterdir())

    # The READ side: no ledger line, no quarantine, no unlink, twice over.
    spool_saturated(tmp_path, repair=False)
    capture_health_line(tmp_path, api_key="tt_x")

    assert meta.exists(), "a health read must not unlink the meta it could not parse"
    assert not log.with_name(log.name + ".orphan").exists(), (
        "a health read must not quarantine a transcript")
    assert [d["reason"] for d in read_discards(tmp_path)] == [], (
        f"a health read must not append to the ledger: {read_discards(tmp_path)}")
    assert sorted(p.name for p in tmp_path.iterdir()) == before, (
        "a health read must leave the spool byte-identical")

    # …and the WRITE path still repairs, because the drain needs it to.
    spool_saturated(tmp_path)
    assert not meta.exists(), "the write path keeps the repairing scan"


def test_the_filed_class_is_reaped_BEFORE_a_quarantined_orphan(tmp_path):
    """#6388 ranking, completed: a FILED entry's content is already on the wire,
    so reclaiming it is a CERTAIN zero-cost choice; an orphan's delivered-ness is
    unknowable (`_quarantine_log` removed the corrupt meta, the only copy of
    `filed_key`). The orphan pass therefore runs AFTER the filed pass — and this
    test builds the one shape that can tell the two orders apart: a ceiling that
    ONE eviction satisfies.

    MUTATION THAT REDS THIS: move the orphan pass above the filed pass -> the
    orphan is reaped and the filed entry survives.
    """
    from tortoise import capture_spool as sp

    roomy = sp.Bounds(max_entries=1000, max_total_bytes=1 << 30, max_entry_bytes=1 << 20)
    write_spool_entry(tmp_path, _snapshot("delivered"), roomy)
    flush_spool(tmp_path, _Server().post, now=time.time())
    assert sp._entry_is_filed(read_spool_meta(tmp_path, "delivered")), "the premise"
    filed_bytes = sp._entry_bytes(tmp_path, "delivered")

    log = sp._log_path(tmp_path, "quarantined")
    log.write_bytes(b"z" * 4096)
    orphan = log.with_name(log.name + ".orphan")
    log.rename(orphan)

    # Exactly one eviction is needed to get under the ceiling, and EITHER class
    # could supply it.
    tight = sp.Bounds(max_entries=1000, max_total_bytes=4096 + filed_bytes - 1,
                      max_entry_bytes=1 << 20)
    reaped = sp.prune_spool(tmp_path, None, tight)

    assert read_spool_meta(tmp_path, "delivered") is None, (
        "the CERTAIN zero-cost reclaim goes first")
    assert orphan.exists(), "the unknowable one is spared while a filed entry remains"
    assert [d["reason"] for d in reaped] == ["spool_total_bytes_exceeded"]


def test_the_cli_reports_a_saturation_REFUSAL_as_a_refusal_not_an_oversized_entry(
        tmp_path, monkeypatch, capsys):
    """A saturation refusal returns `{written: False, bytes: 0}` — the EXACT shape
    of an oversized FRESH snapshot — so `session capture` told the operator "the
    entry exceeded the per-entry bound" (nothing was oversized) and exited 1 for a
    refusal that lost nothing.

    MUTATION THAT REDS THIS: return 1 on `bytes == 0` without looking at the
    discard reason -> rc 1 and the wrong diagnosis on stderr.
    """
    import tortoise.__main__ as cli
    from tortoise import capture_spool as sp

    _isolate(monkeypatch, tmp_path)
    root = sp.spool_dir()
    bounds = sp.Bounds(max_entries=1, max_total_bytes=10_000_000, max_entry_bytes=10_000)
    write_spool_entry(root, _snapshot("held", [{"role": "user", "content": "h"}]),
                      bounds)
    # The CLI builds its Snapshot and calls `write_spool_entry` WITHOUT bounds, so
    # the ceilings are injected here — the code under test is the CLI's own
    # interpretation of the result, not the predicate.
    real_write = sp.write_spool_entry
    monkeypatch.setattr(
        sp, "write_spool_entry",
        lambda r, snap, b=None: real_write(r, snap, bounds if b is None else b))

    transcript = tmp_path / "t.claude.jsonl"
    transcript.write_text("User: hi\nAssistant: yo\n", encoding="utf-8")

    rc = cli.main(["session", "capture", "--file", str(transcript),
                   "--session-id", "sess-saturated"])
    err = capsys.readouterr().err

    assert rc == 0, "a refusal that destroyed nothing is not a failure exit"
    assert "REFUSED" in err, f"the refusal must be named as one: {err}"
    assert "per-entry bound" not in err, (
        f"nothing was oversized — that diagnosis sends the operator after the "
        f"wrong cause: {err}")


# ── (4) Endpoint unreachable → retry with backoff, never a loss ────────────


def test_a_network_failure_defers_with_backoff_and_is_retried(tmp_path):
    """MUTATIONS THAT RED THIS: delete the entry on a transient failure (it is
    gone from the spool); mark it filed instead of deferring (the retry files
    nothing)."""
    root = tmp_path
    write_spool_entry(root, _snapshot("sess-net"))
    down = _Server(PostOutcome(ok=False, status=None, detail="ECONNREFUSED"))

    first = flush_spool(root, down.post, now=1000.0)
    assert first.deferred == 1
    assert first.filed == 0
    assert first.discarded == []

    meta = read_spool_meta(root, "sess-net")
    assert meta is not None, "the entry survives a network failure"
    assert meta["attempts"] == 1
    assert meta["next_attempt_at_ms"] == 1000.0 + backoff_delay(1) * 1000
    assert read_spool_turns(root, "sess-net") == TURNS, "turns survive verbatim"

    # Inside the backoff window: skipped, NOT attempted (and NOT lost).
    window = _Server()
    inside = flush_spool(root, window.post, now=1000.0 + backoff_delay(1) * 1000 - 1)
    assert inside.attempted == 0
    assert inside.skipped == 1
    assert window.posts == 0

    # Next opportunity, after the window: the retry succeeds.
    retry = flush_spool(root, window.post, now=1000.0 + backoff_delay(1) * 1000)
    assert retry.filed == 1
    assert window.posts == 1


def test_backoff_grows_and_is_capped():
    assert backoff_delay(2) > backoff_delay(1)
    assert backoff_delay(3) > backoff_delay(2)
    assert backoff_delay(100) <= 6 * 60 * 60


# ── (5) Permanent 4xx → recorded, TERMINAL, and KEPT (never unlinked) ───────


def test_a_permanent_4xx_is_terminal_and_keeps_the_transcript(tmp_path):
    """#7708. MUTATIONS THAT RED THIS: route the permanent verdict back to
    `_discard_entry` (records then UNLINKS — the only copy is gone); drop the
    `terminal_failure` mark (the entry is re-POSTed every drain)."""
    root = tmp_path
    write_spool_entry(root, _snapshot("sess-400"))
    server = _Server(PostOutcome(ok=False, status=400, detail="bad payload"))

    first = flush_spool(root, server.post, now=1000.0)
    assert len(first.discarded) == 1
    assert first.discarded[0]["reason"] == "http_rejected"
    meta = read_spool_meta(root, "sess-400")
    assert meta is not None, "a permanent 4xx must NOT unlink the transcript"
    assert meta.get("terminal_failure"), meta
    assert read_spool_turns(root, "sess-400") == TURNS, "the turns must survive"
    assert first.lost == [], (
        "a retained terminal refusal must not read as a loss (#3971 class)")
    assert len(read_discards(root)) == 1, "the refusal is observable on disk"

    second = flush_spool(root, server.post, now=10**12)
    assert second.attempted == 0, "a terminal rejection must never be retried"
    assert second.terminal == 1, "a terminal entry must be counted, not silent"


def test_a_422_does_not_unlink_the_only_copy(tmp_path):
    """#7708: the exact status the unrecognised-lane defect produced. The entry
    is retained and terminal — a lone bad metadata token can never destroy the
    transcript."""
    root = tmp_path
    write_spool_entry(root, _snapshot("sess-422"))
    posts: list[dict] = []

    def refuse(payload):
        posts.append(dict(payload))
        return PostOutcome(
            ok=False, status=422, detail='invalid capture_lane "bogus"')

    first = flush_spool(root, refuse, now=1000.0)
    assert [d["reason"] for d in first.discarded] == ["http_rejected"]
    assert read_spool_meta(root, "sess-422") is not None, "a 422 unlinked the copy"
    second = flush_spool(root, refuse, now=10**12)
    assert second.terminal == 1 and len(posts) == 1


def _node_that_can_strip_ts() -> str:
    """The node on PATH, or a SKIP if it cannot run a TYPELESS `.ts` driver.

    Shared, because EVERY `--experimental-strip-types` driver in this file needs
    the same floor and a floor restated per call site is one that will be
    omitted: it was missing from two of the three invocations here, so on Node
    20-22.6 — a host the rest of the suite supports — the driver exits on an
    unknown flag and a test that should SKIP REDs instead (#4714 review).

    22.7, not 22.6: the driver is typeless with no `package.json`, so it needs
    ambient module-syntax DETECTION; at 22.6 the flag strips types and the
    import still fails.
    """
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not available — the node-free pins still ran")
    try:
        version = subprocess.run(
            [node, "--version"], capture_output=True, text=True, timeout=15
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError) as exc:
        pytest.skip(f"node could not be probed ({exc}) — the node-free pins ran")
    match = re.match(r"v(\d+)\.(\d+)", version or "")
    if not match or (int(match.group(1)), int(match.group(2))) < (22, 7):
        pytest.skip(f"{version} cannot strip AND auto-detect TypeScript types")
    return node


def test_the_pi_and_python_classifiers_agree_on_every_status_parity(tmp_path):
    """#4714 + #5051. The two capture legs classify THE SAME spool directory
    (``~/.tortoise/capture-spool``), so transient-vs-permanent must be ONE
    policy, not two independent ones that happen to agree today. The Pi leg is
    TypeScript and is the one a Python-only fix forgets — leaving 402 permanent
    there re-opens the data loss, because the next Pi drain unlinks what the
    Python drain correctly deferred.

    A runtime comparison, not a source-spelling scan: it calls the real Pi
    classifier and compares it to the real Python one over a status matrix.
    That needs node, so `_assert_both_legs_carry_402` runs unconditionally
    FIRST — a guard that disappears with a missing runtime is not a guard.

    #5051: the comparison covers BOTH declared answers — the 4-class contract
    (`capture_outcome` / `captureOutcome`) and the 2-class projection
    (`classify_failure` / `classifyFailure`) — over the numeric status space,
    DERIVED rather than enumerated, so a leg cannot drift into a vocabulary of
    its own (the third one, `store-sync`'s ``advance|permanent|retain``, is
    #5051's C4 and is not covered here yet).

    #11657: the rows used to be an enumerated literal list, and that list
    omitted 408 — a status BOTH legs enumerate as a retryable row — so a
    one-leg drift there reported green while the gate claimed "every status the
    declared table distinguishes a class for is present". A dense derived range
    makes that claim true BY CONSTRUCTION: there is no list to fall out of step
    with the table, and no per-status judgement about which rows matter.

    MUTATION THAT REDS THIS: drop 402 (or 408) from EITHER classifier -> the
    maps disagree and the unrecoverable-from-one-leg case is exposed. The final
    402/408 pins also catch both legs drifting the SAME way, which a pure
    comparison cannot.
    """
    _assert_both_legs_carry_402()

    node = _node_that_can_strip_ts()

    ext = (REPO / "tortoise" / "pi-hooks" / "tortoise-capture.ts").as_uri()
    driver = tmp_path / "classifier-parity.mjs"
    # `null`/`NaN` are passed THROUGH, not converted to `undefined`: the legs
    # must agree on the values a real caller can produce, and the conversion
    # hid the one genuine divergence (JS `classifyFailure(null)` was
    # "permanent" because `null >= 300` is false).
    #
    # The numeric rows are DERIVED (#11657): 0..599 spans the whole three-digit
    # HTTP space (100-599) and the unassigned area below it, the far-tail rows
    # pin the `>= 500` arm past the range, and the negatives pin the `permanent`
    # default arm below the 2xx floor. The no-status rows cannot be reached by a
    # range, so they stay explicit.
    driver.write_text(
        f'import {{ classifyFailure, captureOutcome }} from "{ext}";\n'
        "const matrix = [null, undefined, NaN, true, false, -100, -1,\n"
        "  ...Array.from({ length: 600 }, (_, i) => i), 600, 999, 1000000];\n"
        "const out = {};\n"
        "for (const s of matrix) out[String(s)] = "
        "{ f: classifyFailure(s), o: captureOutcome(s) };\n"
        "console.log(JSON.stringify(out));\n",
        encoding="utf-8",
    )
    proc = subprocess.run(
        [node, "--experimental-strip-types", str(driver)],
        capture_output=True,
        text=True,
        timeout=60,
        cwd=str(REPO),
    )
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"
    pi_map = json.loads(proc.stdout.strip().splitlines()[-1])

    # Faithful mapping, not a convenience one: Python has no `undefined`, so it
    # corresponds to `None` (both mean "no status"); `NaN` maps to an ACTUAL
    # nan so a non-finite status is genuinely compared. Mapping NaN onto None
    # would assert `TS(NaN) == Python(None)` and hide the live divergence it
    # used to cover (Python returned "permanent" for a nan).
    python_input = {"null": None, "undefined": None, "NaN": float("nan"),
                    "true": True, "false": False}
    # The derived range has to cover the statuses the table NAMES, or the
    # derivation re-introduces the same hole one level up: a declared status
    # outside 0..599 would be silently unsampled. This is the exported half of
    # that check (the retryable family is not exported; every declared member of
    # it is three-digit by the HTTP spec).
    for code in POLICY_STATUSES:
        assert 0 <= code < 600, (
            f"declared policy status {code} is outside the derived matrix "
            "range — widen the range, not just this assertion"
        )
    for raw, verdicts in pi_map.items():
        status = python_input[raw] if raw in python_input else int(raw)
        assert classify_failure(status) == verdicts["f"], (
            f"the Pi and Python classifiers disagree on status {raw}: "
            f"pi={verdicts['f']!r} python={classify_failure(status)!r}"
        )
        assert capture_outcome(status) == verdicts["o"], (
            f"the Pi and Python OUTCOME CONTRACTS disagree on status {raw}: "
            f"pi={verdicts['o']!r} python={capture_outcome(status)!r}"
        )
    # The matrix must actually exercise the transient 4xx family, or the parity
    # is vacuous. This also catches both legs drifting the same way.
    assert classify_failure(402) == pi_map["402"]["f"] == "retry"
    # And the no-status rows, which is exactly where the legs diverged.
    assert pi_map["null"]["f"] == pi_map["undefined"]["f"] == pi_map["NaN"]["f"] == "retry"
    assert classify_failure(float("nan")) == "retry"
    # The BOOLEAN rows: in Python a bool IS an int, so `math.isfinite(True)` is
    # True and the value reached "permanent" (i.e. `_discard_entry`, i.e.
    # deletion) where `Number.isFinite(true)` is false and the Pi leg said
    # "retry". A real row, not a hypothetical: it is the one value in the int
    # domain the two legs classified differently, in the destructive direction.
    assert classify_failure(True) == pi_map["true"]["f"] == "retry"
    assert classify_failure(False) == pi_map["false"]["f"] == "retry"
    # An ABSOLUTE pin per class, not only a leg-vs-leg comparison: a
    # same-direction drift would pass a pure comparison. #5051 ANSWERED the
    # question this used to defer — 401/403/407 are `policy` (a reversible
    # credential/entitlement state, #4895), NOT `permanent` — so the old
    # `403 == permanent` pin is replaced by the declared table below.
    for code in sorted(POLICY_STATUSES):
        assert capture_outcome(code) == pi_map[str(code)]["o"] == "policy", code
    assert classify_failure(403) == pi_map["403"]["f"] == "policy"
    assert capture_outcome(422) == pi_map["422"]["o"] == "permanent"
    assert classify_failure(422) == pi_map["422"]["f"] == "permanent"
    # The class table is TOTAL and each class is reachable: a vocabulary where
    # one class can never be produced is a rename, not a contract.
    table = {raw: verdicts["o"] for raw, verdicts in pi_map.items()}
    assert table["200"] == table["201"] == "landed"
    assert table["403"] == table["401"] == table["407"] == "policy"
    assert table["422"] == table["400"] == table["404"] == "permanent"
    for raw in ("null", "undefined", "NaN", "301", "402", "408", "409",
                "429", "500", "502", "503", "504"):
        assert table[raw] == "retryable", raw


def _assert_both_legs_carry_402() -> None:
    """The node-free half of the parity contract.

    The PYTHON half is checked BEHAVIOURALLY — the interpreter is right here, so
    there is nothing to forge and no source to misread. (An earlier version
    parsed the Python source with `ast`; any unreachable `in (...)` node forged
    it, which is exactly the silent-green failure the pin exists to prevent.)

    The TypeScript half is a SOURCE pin, because without node there is no way to
    call it: comments are stripped so a commented-out predicate cannot satisfy
    it. That half proves membership, not behaviour — the behavioural proof is
    the runtime parity test above and the Pi suite.
    """
    for code in (402, 408, 425, 429):
        assert classify_failure(code) == "retry", (
            f"Python leg does not treat {code} as transient"
        )
    # Pinned the other way too. #5051 ANSWERED the 403 question this used to
    # defer: 401/403/407 are now `policy` — a REVERSIBLE credential/entitlement
    # refusal that is KEPT and retried (#4895), not terminalised. 422 stays
    # `permanent` (a malformed payload never becomes valid by waiting), so the
    # pin still catches a leg that widens the retry family indiscriminately.
    for code in (401, 403, 407):
        assert classify_failure(code) == "policy", (
            f"Python leg no longer treats {code} as a reversible policy refusal"
        )
    assert classify_failure(422) == "permanent", (
        "Python leg no longer treats 422 as permanent"
    )
    assert may_keep_entry(403) and not may_keep_entry(422), (
        "the spool consequence drifted: a policy refusal must be KEPT and only "
        "a permanent one terminalised (#4895/#7708)"
    )

    ts_raw = (REPO / "tortoise" / "pi-hooks" / "tortoise-capture.ts").read_text(
        encoding="utf-8"
    )
    # Strip TS comments before matching: without this, a COMMENTED-OUT predicate
    # (`// if (status === 402) return "retry";`) satisfies the pin while the real
    # classifier has dropped the status — a spelling guard a comment can forge is
    # worse than none. `//` (lookbehind preserves `://`) and `/* */`.
    ts_src = re.sub(r"/\*.*?\*/", "", ts_raw, flags=re.S)
    ts_src = re.sub(r"(?<!:)//[^\n]*", "", ts_src)

    ts_codes = {
        int(code)
        for group in re.findall(r'if \(([^)]*)\) return "retryable";', ts_src)
        for code in re.findall(r"status === (\d+)", group)
    }
    assert ts_codes, "the Pi captureOutcome has no integer retryable set"
    for code in (402, 408, 425, 429):
        assert code in ts_codes, f"Pi leg dropped {code} from its retryable set"
    # ..and the policy row, from the same stripped source: a leg that quietly
    # moved 403 back to `permanent` would keep the retryable set intact.
    ts_policy = {
        int(code)
        for group in re.findall(r'if \(([^)]*)\) return "policy";', ts_src)
        for code in re.findall(r"status === (\d+)", group)
    }
    assert ts_policy == set(POLICY_STATUSES), (
        f"Pi leg's policy row drifted: {sorted(ts_policy)} != "
        f"{sorted(POLICY_STATUSES)}"
    )


def test_a_quota_refusal_defers_the_capture_instead_of_destroying_it(tmp_path):
    """#4714. The hosted quota gate refuses a capture whose ESTIMATED point cost
    would cross the org cap. That estimate is computed from the incoming
    capture, so the SAME capture lands once a node is freed — the refusal is
    transient by the definition this module uses.

    Classified permanent, `_flush_one` routed it to `_discard_entry`, which
    unlinks the turn log and meta: the spool's only copy of the user's session
    was deleted by the drain, and the shell hooks' own advice ("run `tortoise
    session drain` to file it") is what triggered the loss.

    MUTATION THAT REDS THIS: drop 402 from the transient set in
    `classify_failure` -> the entry is discarded, `read_spool_meta` returns
    None, and the capture is gone.
    """
    # The breadcrumb redirect is file-level (`_never_touch_real_breadcrumbs`),
    # so this test cannot read or unlink the developer's real state.
    root = tmp_path / "spool"
    write_spool_entry(root, _snapshot("sess-quota"))
    quota = _Server(PostOutcome(
        ok=False, status=402,
        detail='{"detail":"Team points limit reached: 24956 in use + 48 '
               'estimated for this capture exceeds 25000. Upgrade your plan."}',
    ))

    summary = flush_spool(root, quota.post, now=1000.0)

    # Deferred, not discarded — and the capture is still on disk.
    assert summary.deferred == 1, "a quota refusal must be retried, not dropped"
    assert summary.discarded == [], "a quota refusal must never discard"
    assert read_spool_meta(root, "sess-quota") is not None, (
        "the spool's only copy of the session was destroyed"
    )

    # And it is genuinely retryable: once the quota allows it, the SAME entry
    # files without a re-capture.
    now_ok = _Server(PostOutcome(ok=True, status=200))
    second = flush_spool(root, now_ok.post, now=10**12)
    assert second.filed == 1, "the deferred capture must file once the quota clears"


def test_a_reversible_policy_refusal_is_kept_never_terminalised(tmp_path):
    """#5051 (§2 contract) + #4895. A suspended org answers 403.

    Both legs of the capture path used to classify 401/403/407 `permanent` on
    the strength of "4xx that is not in the retry family" — but a 403 is a
    refusal of the CALLER (the credential, the org state), never of the BYTES,
    so it is `policy`: the entry is KEPT and retried once the caller fixes the
    thing the server named. Terminalising it stranded the only copy of the
    session behind a marker that nothing reached, and on the `sessions import`
    path it was not spooled at all.

    MUTATION THAT REDS THIS: make `capture_outcome(403)` answer `permanent`
    again -> the entry is quarantined, `summary.discarded` is non-empty, and
    the capture is stranded. (Routing the drain on `classify_failure`'s 2-class
    answer would NOT red this: since #5051 that projection answers `"policy"`
    for 403, so the two expressions are extensionally equal by construction —
    both are `capture_outcome`'s table read through a different name.)
    """
    root = tmp_path / "spool"
    write_spool_entry(root, _snapshot("sess-policy"))
    refused = _Server(PostOutcome(
        ok=False, status=403,
        detail='{"detail":"Organization is suspended"}',
    ))

    summary = flush_spool(root, refused.post, now=1000.0)

    assert summary.discarded == [], "a policy refusal must never terminalise"
    assert summary.deferred == 1, "a policy refusal is a deferral"
    meta = read_spool_meta(root, "sess-policy")
    assert meta is not None, "the spool's only copy of the session was lost"
    assert meta.get("terminal_failure") is None, (
        "a 403 marked the entry terminal — the reversible state is now permanent"
    )

    # ...and it genuinely re-files once the credential/org state is fixed,
    # which is what makes `policy` the safe class rather than a nicer word.
    now_ok = _Server(PostOutcome(ok=True, status=200))
    second = flush_spool(root, now_ok.post, now=10**12)
    assert second.filed == 1, "the kept capture must file once the org is reinstated"
    assert read_spool_meta(root, "sess-policy")["filed_key"]


def test_an_unrecoverable_refusal_still_terminalises(tmp_path):
    """The other half of #5051's contract: `permanent` is still terminal.

    Widening `policy` must not widen `permanent` away: a 422 is a refusal of
    THESE BYTES and can never succeed later, so the drain records it and stops
    retrying (while KEEPING the copy — #7708).
    """
    root = tmp_path / "spool"
    write_spool_entry(root, _snapshot("sess-422"))
    refused = _Server(PostOutcome(ok=False, status=422, detail="bad payload"))

    summary = flush_spool(root, refused.post, now=1000.0)

    assert len(summary.discarded) == 1, "a 422 must terminalise"
    assert summary.deferred == 0
    meta = read_spool_meta(root, "sess-422")
    assert meta is not None, "#7708: terminalise, never delete"
    assert meta.get("terminal_failure"), "the entry must carry its terminal marker"


def test_the_local_receipt_predicate_reproduces_the_recorded_rule():
    """#5051: ONE predicate replaced the two hand-spelled gate expressions.

    The gates used to read `status in {402,403,503} or classify_failure(...) !=
    "retry"`. `may_mint_local_receipt` CONSUMES the class and adds the one
    non-derivable set, and must reproduce that expression cell-for-cell — the
    re-declaration is behaviour-neutral or it is a behaviour change disguised as
    a refactor.
    """
    from tortoise.__main__ import _NO_RECEIPT_REFUSAL_STATUSES

    assert _NO_RECEIPT_REFUSAL_STATUSES is REFUSAL_STATUSES, (
        "the refusal set must have ONE definition, in capture_receipts"
    )
    for status in (None, 200, 301, 400, 401, 402, 403, 404, 407, 409, 422,
                   429, 500, 502, 503, 504, float("nan")):
        legacy = not (status in _NO_RECEIPT_REFUSAL_STATUSES
                      or classify_failure(status) != "retry")
        assert may_mint_local_receipt(status) == legacy, status
    # The rows the recorded rule (#4675's Task-15 line) names, spelled out: a
    # refusal is never papered over with a 2xx receipt, and a 504 whose session
    # LANDED stays confirmable — that is #4675's own fix.
    for status in (402, 403, 503):
        assert not may_mint_local_receipt(status), status
    for status in (429, 500, 502, 504, None):
        assert may_mint_local_receipt(status), status


def test_a_new_turn_does_not_re_arm_the_retry_window(tmp_path):
    """#4714 review. The backoff belongs to the ENTRY, not to one snapshot.

    `write_spool_entry` used to hard-code attempts=0 / next_attempt_at_ms=0 into
    every write, so a session that kept growing re-armed its OWN retry window on
    every turn: a deferred 402 was re-POSTed at turn cadence with no backoff at
    all. That matters because the spool is shared by every harness on the box,
    so any OTHER session's drain fires it too — a retry storm whose rate is set
    by how fast the user types. The "capped cadence" the module promises held
    only for a STATIC entry, which is precisely the case a quota-bound org is
    not in.

    MUTATION THAT REDS THIS: reset attempts/next_attempt_at_ms in
    `write_spool_entry` -> the window collapses to 0 and the entry is POSTed
    again 1 ms later.
    """
    root = tmp_path
    write_spool_entry(root, _snapshot("sess-grow", TURNS[:1]))
    refused = _Server(PostOutcome(ok=False, status=402, detail="quota"))
    flush_spool(root, refused.post, now=1000.0)

    after_refusal = read_spool_meta(root, "sess-grow")
    assert after_refusal["attempts"] == 1
    window = after_refusal["next_attempt_at_ms"]
    assert window > 1000.0, "the refusal must arm a backoff window"

    # ONE new turn arrives — the entry grows, and the window must survive it.
    write_spool_entry(root, _snapshot("sess-grow", TURNS + TURNS[:1]))
    grown = read_spool_meta(root, "sess-grow")
    assert grown["attempts"] == 1, "a new turn reset the attempt counter"
    assert grown["next_attempt_at_ms"] == window, "a new turn re-armed the backoff"

    # A drain 1 ms later must SKIP it, not re-POST.
    again = _Server(PostOutcome(ok=False, status=402, detail="quota"))
    summary = flush_spool(root, again.post, now=1000.0 + 1)
    assert summary.attempted == 0, "an entry inside its backoff window was re-POSTed"
    assert summary.skipped == 1
    assert again.posts == 0


def test_the_in_flight_409_is_retryable_not_a_lost_write(tmp_path):
    """#3713. MUTATION THAT REDS THIS: treat every 409 as permanent → the entry
    is discarded and the benign in-flight race becomes a lost capture."""
    root = tmp_path
    write_spool_entry(root, _snapshot("sess-409"))
    inflight = _Server(PostOutcome(
        ok=False, status=409,
        detail="a capture for this session_id is already in flight — retry shortly",
    ))
    summary = flush_spool(root, inflight.post, now=1000.0)
    assert summary.deferred == 1
    assert summary.discarded == []
    assert read_spool_meta(root, "sess-409") is not None


def test_failure_classification():
    assert classify_failure(None) == "retry"
    assert classify_failure(503) == "retry"
    assert classify_failure(429) == "retry"
    # A 3xx (a redirect on a stored api_url) must never delete the capture.
    assert classify_failure(301) == "retry"
    # EVERY 409 is retryable — a recording-disabled session must not be
    # destroyed because recording was briefly off (prose matching is avoided:
    # the client ships independently of the server).
    assert classify_failure(409, "already in flight") == "retry"
    assert classify_failure(409, "Session recording is disabled for this team.") == "retry"
    assert classify_failure(409) == "retry"
    # 402 is TRANSIENT (#4714). The hosted quota gate refuses a capture whose
    # ESTIMATED cost would cross the org's cap; `est` is computed from the
    # INCOMING capture, so the identical capture succeeds once a node is freed
    # or the tier changes. Classified permanent, `_flush_one` routed it to
    # `_discard_entry`, which unlinked the spool's only copy of the session.
    assert classify_failure(
        402,
        "Team points limit reached: 24956 in use + 48 estimated "
        "for this capture exceeds 25000.",
    ) == "retry"
    # Status-only, never prose: the client ships independently of the wording.
    assert classify_failure(402) == "retry"
    assert classify_failure(422) == "permanent"
    # TOTAL over an unusable status — it must return a verdict, never raise.
    # `math.isfinite(10**400)` raises OverflowError (an int too large to convert
    # to a float) rather than returning inf, and at origin/main the same input
    # returned "retry"; an escaping error is STRICTLY worse than either verdict,
    # because `_spool_if_retryable` swallows it into "spool write failed" and the
    # capture is never spooled. The Pi leg pins the same magnitude to Infinity
    # and answers "retry", so an unguarded isfinite also broke cross-leg parity.
    assert classify_failure(10 ** 400) == "retry"
    assert classify_failure(float("nan")) == "retry"
    assert classify_failure(float("inf")) == "retry"
    assert classify_failure("500") == "retry"
    # A bool is an `int` in Python, so `math.isfinite(True)` is True and the
    # value reached "permanent" — i.e. `_discard_entry`, i.e. DELETION of the
    # capture — where the Pi leg says "retry" (`Number.isFinite(true)` is false
    # because `isFinite` requires `typeof === "number"`). `0`/`False` is the
    # same path. Unreachable from the four real call sites, but the one value in
    # the int domain the legs classified differently, in the DESTRUCTIVE
    # direction.
    assert classify_failure(True) == "retry"
    assert classify_failure(False) == "retry"
    # `0` is NOT a bool — `isinstance(0, bool)` is False — and BOTH legs read it
    # as "permanent" (`Number.isFinite(0)` is true, so the Pi leg falls through
    # too). Pinned here so the reading is deliberate rather than incidental: no
    # caller can produce a status of 0 (`PostOutcome.status` is an HTTP code or
    # None), and the two legs agree, which is what the parity test requires.
    assert classify_failure(0) == "permanent"


# ── (6) Dedup / consolidation ──────────────────────────────────────────────


def test_the_corrupt_input_helpers_match_the_pi_policy_pins():
    """The PINNED policy for a corrupt on-disk value — node-free, so it runs
    even where node is absent. These are the values the Pi leg produces; the
    runtime comparison in `test_the_corrupt_input_helpers_agree_with_the_pi_leg`
    is what checks that the Pi leg still produces them.

    The two legs share ONE spool directory, so a corrupt on-disk value must
    produce the SAME retry cadence on both — otherwise a session refused on the
    Pi leg waits 16 minutes while the Python leg would have tried it now.
    The safe reading of an unusable value is "retry now" (0 attempts, window
    0), which is what the Pi leg's `clampAttempts`/`clampWindow` do.

    MUTATION THAT REDS THIS: `int(meta.get('attempts') or 0)` without the type
    check -> a stored "5" yields attempt 5 (16 min) instead of 1; drop the
    `<= 0` arm in `_backoff_ms` -> a negative window round-trips instead of 0.
    """
    from tortoise.capture_spool import _attempts, _backoff_ms

    assert _attempts({}) == 0
    assert _attempts({"attempts": None}) == 0
    assert _attempts({"attempts": "5"}) == 0, "a numeric STRING is corrupt input"
    assert _attempts({"attempts": True}) == 0, "a bool is an int in Python"
    assert _attempts({"attempts": -3}) == 0
    assert _attempts({"attempts": 3.7}) == 3, "Math.floor, like the Pi leg"
    assert _attempts({"attempts": 10 ** 400}) == 0, (
        "the Pi leg reads the same 401-digit bytes as Infinity -> 0 attempts; a "
        "direct int() here meant 64 attempts, a SIX-HOUR wait")
    assert _attempts({"attempts": 1e308}) == 64, (
        "...but a magnitude JS still parses FINITE clamps to the bound")
    assert _attempts({"attempts": float("nan")}) == 0
    assert _attempts({"attempts": float("inf")}) == 0
    assert _attempts({"attempts": 5}) == 5

    assert _backoff_ms({}) == 0.0
    assert _backoff_ms({"next_attempt_at_ms": -1}) == 0.0, "clampWindow returns 0"
    assert _backoff_ms({"next_attempt_at_ms": 0}) == 0.0
    assert _backoff_ms({"next_attempt_at_ms": float("inf")}) == 0.0
    assert _backoff_ms({"next_attempt_at_ms": float("nan")}) == 0.0
    assert _backoff_ms({"next_attempt_at_ms": 10 ** 400}) == 0.0
    assert _backoff_ms({"next_attempt_at_ms": 31_000}) == 31_000.0
    # A numeric STRING is honoured by `float()` and ZEROED by `clampWindow`:
    # a future string window made the Python drain HOLD an entry the Pi drain
    # retried. A bool is the same class (`float(True)` is 1.0, a window of
    # 1 ms after the epoch).
    assert _backoff_ms({"next_attempt_at_ms": "1790000000000"}) == 0.0, (
        "a string window is corrupt input; the Pi leg's clampWindow zeroes it")
    assert _backoff_ms({"next_attempt_at_ms": True}) == 0.0


def test_the_corrupt_input_helpers_agree_with_the_pi_leg(tmp_path):
    """The RUNTIME half: the same corrupt values through the REAL
    `clampAttempts`/`clampWindow`, compared against the Python helpers.

    Without this, the policy pins above are a table of constants asserting that
    Python equals today's Pi behaviour while nothing checks the Pi side — so
    renaming `MAX_ATTEMPTS`, or changing `Math.floor` to `Math.round`, would
    leave a test called "agree" green while the legs diverge on shared state.
    That is the failure class this branch exists to close, so it is compared the
    same way the status classifier is (a Node driver importing the real
    module) rather than trusted.

    MUTATION THAT REDS THIS: change `MAX_ATTEMPTS` in the Pi leg -> the `1e308`
    row's attempt count diverges; drop the `value > 0` guard from `clampWindow`
    -> the negative rows diverge; drop the `typeof value === "number"` guard
    from either helper -> the `"5"` and bool rows diverge.
    """
    from tortoise.capture_spool import _attempts, _backoff_ms

    node = _node_that_can_strip_ts()

    ext = (REPO / "tortoise" / "pi-hooks" / "tortoise-capture.ts").as_uri()
    driver = tmp_path / "clamp-parity.mjs"
    # NaN/Infinity/undefined are pushed in CODE, not carried in the JSON: Python
    # emits bare `NaN`/`Infinity` which `JSON.parse` rejects, and `undefined`
    # has no JSON spelling at all. The JSON half carries only what really can
    # sit in a spool meta file.
    driver.write_text(
        f'import {{ clampAttempts, clampWindow }} from "{ext}";\n'
        "const vals = JSON.parse(process.argv[2]);\n"
        "const out = vals.map((v) => [clampAttempts(v), clampWindow(v)]);\n"
        "out.push([clampAttempts(NaN), clampWindow(NaN)]);\n"
        "out.push([clampAttempts(Infinity), clampWindow(Infinity)]);\n"
        "out.push([clampAttempts(undefined), clampWindow(undefined)]);\n"
        "console.log(JSON.stringify(out));\n",
        encoding="utf-8",
    )
    # `10**400` is the important row: Python holds it exactly, JS `JSON.parse`
    # reads the same bytes as Infinity — which is why `_attempts` goes through a
    # float, so both legs land on 0 (30 s) instead of Python's 64 (6 h).
    matrix = [None, True, False, 0, -0.0, -0.5, 3.7, 30_000, 1e308,
              10 ** 400, "5"]
    proc = subprocess.run(
        [node, "--experimental-strip-types", str(driver), json.dumps(matrix)],
        capture_output=True, text=True, timeout=60, cwd=str(REPO),
    )
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"
    pi_rows = json.loads(proc.stdout.strip().splitlines()[-1])

    expected = [
        [_attempts({"attempts": v}), _backoff_ms({"next_attempt_at_ms": v})]
        for v in matrix
    ]
    expected += [
        [_attempts({"attempts": float("nan")}),
         _backoff_ms({"next_attempt_at_ms": float("nan")})],
        [_attempts({"attempts": float("inf")}),
         _backoff_ms({"next_attempt_at_ms": float("inf")})],
        [_attempts({"attempts": None}), _backoff_ms({"next_attempt_at_ms": None})],
    ]
    assert pi_rows == expected, (
        "the Pi and Python corrupt-input helpers disagree (row order: "
        f"{[*matrix, 'NaN', 'Infinity', 'undefined']}):\n"
        f"pi={pi_rows}\npython={expected}"
    )
    # An ABSOLUTE pin as well: a same-direction drift would pass a pure
    # comparison. A magnitude JS still parses FINITE clamps to the bound; one it
    # reads as Infinity is "retry now".
    assert pi_rows[8] == expected[8] == [64, 1e308]
    assert pi_rows[9] == expected[9] == [0, 0.0]


def test_an_unchanged_snapshot_is_not_rewritten(tmp_path):
    """MUTATION THAT REDS THIS: delete the identical-snapshot short-circuit
    (`written` stays True on the second identical write)."""
    root = tmp_path
    assert write_spool_entry(root, _snapshot("sess-same"))["written"] is True
    assert write_spool_entry(root, _snapshot("sess-same"))["written"] is False


def test_a_history_rewrite_does_not_fuse_stale_turns(tmp_path):
    """MUTATION THAT REDS THIS: trust length alone instead of the stored
    prefix → the log becomes [t0, t1, t2, t4]."""
    root = tmp_path

    def t(n):
        return {"role": "user", "content": f"t{n}"}

    write_spool_entry(root, _snapshot("sess-shift", [t(0), t(1), t(2)]))
    write_spool_entry(root, _snapshot("sess-shift", [t(1), t(2), t(3), t(4)]))
    assert [x["content"] for x in read_spool_turns(root, "sess-shift")] == \
        ["t1", "t2", "t3", "t4"]


def test_a_growing_session_appends_in_order(tmp_path):
    root = tmp_path
    write_spool_entry(root, _snapshot("sess-grow", [{"role": "user", "content": "a"}]))
    write_spool_entry(root, _snapshot("sess-grow", [
        {"role": "user", "content": "a"},
        {"role": "assistant", "content": "b"},
        {"role": "user", "content": "c"},
    ]))
    assert [x["content"] for x in read_spool_turns(root, "sess-grow")] == ["a", "b", "c"]


# ── CLI: write-before-upload + the drain replay (execution) ────────────────


def _isolate(monkeypatch, tmp_path):
    monkeypatch.setenv("TORTOISE_CAPTURE_SPOOL_DIR", str(tmp_path / "spool"))
    monkeypatch.setenv("TORTOISE_API_KEY", "tt_test")
    monkeypatch.setenv("TORTOISE_API_URL", "https://api.example.test")
    # #3615: these tests drive the TRANSMISSION paths (`session capture` /
    # `session drain`), which now require explicit consent. The local
    # `session spool` write stays ungated, so tests that only spool do not need
    # this — setting it here is harmless for them.
    monkeypatch.setenv("TORTOISE_CAPTURE", "1")


def test_cli_capture_writes_the_spool_BEFORE_the_network(tmp_path, monkeypatch):
    """The ordering claim: the capture is durable before the transport is even
    built. Proof by execution — the injected transport RAISES, and the spool
    entry must nevertheless exist.

    MUTATION THAT REDS THIS: move the spool write after the upload → the
    exception fires first and the entry is missing.
    """
    import tortoise.__main__ as cli

    _isolate(monkeypatch, tmp_path)
    transcript = tmp_path / "t.claude.jsonl"
    transcript.write_text("User: we decided to ship it\nAssistant: agreed\n")

    class Boom(RuntimeError):
        pass

    def exploding_post(api_key, api_url):
        def handle(payload):
            raise Boom("transport exploded before any capture attempt")
        return handle

    monkeypatch.setattr(cli, "_session_post", exploding_post)
    # An exploding transport is an UNCLASSIFIED per-entry failure: it is
    # recorded (`entry_failed`), backed off, and the entry is KEPT — a bug must
    # never delete user data and must never wedge the drain.
    assert cli.main(["session", "capture", "--file", str(transcript),
                     "--session-id", "sess-order"]) == 0
    assert read_spool_turns(tmp_path / "spool", "sess-order"), \
        "the turns must be durable BEFORE the network attempt"
    assert read_discards(tmp_path / "spool")[-1]["reason"] == "entry_failed"
    meta = read_spool_meta(tmp_path / "spool", "sess-order")
    assert meta["attempts"] == 1 and meta["next_attempt_at_ms"] > 0, \
        "it is retried later, with backoff — not dropped"


def test_cli_interrupted_capture_is_filed_by_the_next_drain(tmp_path, monkeypatch):
    """End-to-end, execution: capture with an unreachable endpoint leaves the
    session spooled; `tortoise session drain` (the SessionStart replay) files
    it exactly once.

    MUTATION THAT REDS THIS: make `session capture` fail without spooling, or
    make `drain` a no-op.
    """
    import tortoise.__main__ as cli

    _isolate(monkeypatch, tmp_path)
    transcript = tmp_path / "t.claude.jsonl"
    transcript.write_text("User: interrupted mid-conversation\nAssistant: yes\n")

    # 1. Capture while the endpoint is unreachable → deferred, not lost.
    monkeypatch.setattr(
        cli, "_session_post",
        lambda k, u: (lambda payload: PostOutcome(ok=False, status=None, detail="ECONNREFUSED")),
    )
    assert cli.main(["session", "capture", "--file", str(transcript),
                     "--session-id", "sess-int", "--harness", "claude"]) == 0
    spooled = read_spool_meta(tmp_path / "spool", "sess-int")
    assert spooled is not None and spooled.get("filed_key") is None

    # 2. The next opportunity, AFTER the backoff window has elapsed (the drain
    #    honours the backoff rather than hammering an endpoint — advance the
    #    clock instead of sleeping).
    import time as _time
    real_time = _time.time
    monkeypatch.setattr(_time, "time", lambda: real_time() + 10_000)
    posted: list[dict] = []

    def good_post(api_key, api_url):
        def handle(payload):
            posted.append(payload)
            return PostOutcome(ok=True, status=200, body={"session_id": payload["session_id"]})
        return handle

    monkeypatch.setattr(cli, "_session_post", good_post)
    assert cli.main(["session", "drain"]) == 0
    assert [p["session_id"] for p in posted] == ["sess-int"]
    assert posted[0]["conversation"] == [
        {"role": "user", "content": "interrupted mid-conversation"},
        {"role": "assistant", "content": "yes"},
    ]

    # 3. A second drain must NOT re-POST (idempotent replay).
    assert cli.main(["session", "drain"]) == 0
    assert len(posted) == 1


# ── Wiring guards (source-level; the bash call site, not module behaviour) ──


def _mock_cli(tmp_path: Path, log: Path) -> Path:
    bindir = tmp_path / "bin"
    bindir.mkdir(parents=True, exist_ok=True)
    mock = bindir / "tortoise"
    mock.write_text(
        "#!/usr/bin/env bash\n"
        f'echo "$@" >> "{log}"\n'
        "exit 0\n",
        encoding="utf-8",
    )
    mock.chmod(mock.stat().st_mode | stat.S_IEXEC)
    return bindir


def _hermetic_hook_env(tmp_path: Path, bindir: Path) -> dict:
    """The env a hook-execution test must run with: an EMPTY ``HOME`` (#15816).

    ``session-start.sh`` reads ``$HOME/.tortoise/settings.json`` and exits BEFORE
    its drain when ``capture.harnesses.claude`` is ``false`` — the deliberate
    `tortoise record off --harness claude` switch. A test that inherits the
    operator's real ``HOME`` therefore asserts the drain only on a box whose
    owner has Claude capture ON: on a box that ran `record off` (every fleet
    cell this lane has seen) the same two execution tests red with the docstring's
    own diagnosis — "delete the drain block from session-start.sh" — over a
    product that is working exactly as configured. The suite's verdict must not
    depend on ambient user state, and a third-party setting is not a mutation
    these tests are about; an absent settings file is `#15816`'s ENABLED default.

    ``PATH`` keeps the mock CLI FIRST so the hook's own resolution
    (``command -v tortoise``) finds it, and the breadcrumb writers land under the
    temp HOME instead of the running user's ``~/.tortoise``.
    """
    home = tmp_path / "home"
    (home / ".tortoise").mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    env["HOME"] = str(home)
    env["PATH"] = f"{bindir}:{env.get('PATH', '')}"
    env.pop("TORTOISE_SRC_DIR", None)
    return env


def test_session_start_executes_the_drain_replay(tmp_path):
    """Execution (not grep): the SessionStart hook really invokes
    `session drain`. The call is backgrounded (best-effort), so poll the mock's
    log rather than racing it.

    MUTATION THAT REDS THIS: delete the drain block from session-start.sh — OR
    delete the shipped session-start.sh. This repo SHIPS the hooks, so a missing
    file is a FAILURE, not a skip: a skip would let the replay opportunity vanish
    behind a green suite.
    """
    assert SESSION_START.exists(), "tortoise/claude-hooks/session-start.sh must ship"
    log = tmp_path / "calls.log"
    bindir = _mock_cli(tmp_path, log)
    env = _hermetic_hook_env(tmp_path, bindir)
    r = subprocess.run(["bash", str(SESSION_START)], input="", capture_output=True,
                       text=True, env=env, timeout=60)
    assert r.returncode == 0, r.stderr
    deadline = time.time() + 10
    calls = ""
    while time.time() < deadline:
        calls = log.read_text() if log.exists() else ""
        if "session drain" in calls:
            break
        time.sleep(0.05)
    assert "session drain" in calls, f"the replay opportunity must run (calls: {calls!r})"


def test_hooks_are_version_locked_and_syntactically_valid():
    """The Claude hooks share ONE contract version (hook_install's
    `contract_version` returns None if they disagree) and parse."""
    missing = [p.name for p in (SESSION_START, SESSION_END, SESSION_TURN)
               if not p.exists()]
    assert not missing, f"these shipped hooks are missing: {missing}"
    texts = {p: p.read_text() for p in (SESSION_START, SESSION_END, SESSION_TURN)}
    versions = set()
    for path, text in texts.items():
        line = next(ln for ln in text.splitlines() if ln.startswith("# tortoise-hook-version:"))
        versions.add(line.split(":", 1)[1].strip())
        assert subprocess.run(["bash", "-n", str(path)], capture_output=True).returncode == 0
    assert len(versions) == 1, f"hooks must share one contract version: {versions}"


# ── (13) Review-hardening regressions (#3963 review P0/P1/P2) ───────────────


def test_backoff_window_is_milliseconds_shared_with_the_pi_leg(tmp_path):
    """The Pi and CLI legs share ONE spool directory, so the backoff unit must
    match. A seconds value written by one leg reads as "in backoff until the
    year 57000" to the other — the capture is never retried again.

    MUTATION THAT REDS THIS: write `now_s + delay` (seconds) into
    `next_attempt_at_ms` → the entry at `next_attempt_at_ms=5_000` (5 seconds
    after the epoch, i.e. long past) is judged still-in-backoff forever.
    """
    root = tmp_path
    write_spool_entry(root, _snapshot("leg"))
    meta = read_spool_meta(root, "leg")
    assert "next_attempt_at_ms" in meta, "the field must carry its unit"
    assert "next_attempt_at" not in meta

    # A hand-written Pi-leg-shaped backoff: 5_000 ms after the epoch.
    from tortoise.capture_spool import _meta_path
    meta["next_attempt_at_ms"] = 5_000
    _meta_path(root, "leg").write_text(json.dumps(meta), encoding="utf-8")
    server = _Server(PostOutcome(ok=True))
    assert flush_spool(root, server.post, now=4_999).attempted == 0, "still inside the window"
    assert flush_spool(root, server.post, now=5_000).attempted == 1, "the window is milliseconds"


def test_a_live_turn_written_during_the_post_is_not_marked_filed(tmp_path):
    """The P0. A `turn_end` (or a resumed session) can grow the entry while a
    drain's POST is in flight. Stamping `filed_key` from the pre-POST snapshot
    marks the NEWER turns filed under the OLD key — the next flush skips them
    and they are lost forever.

    MUTATION THAT REDS THIS: write the stale `meta` back (drop the
    compare-and-swap) → `filed_key` is set and `turns_count` reverts to 2; the
    next flush posts nothing and the third turn is gone.
    """
    root = tmp_path
    write_spool_entry(root, _snapshot("race", turns=TURNS[:1]))

    def racing_post(payload):
        # A concurrent capture appends a turn while the POST is in flight.
        write_spool_entry(root, _snapshot("race", turns=TURNS[:2]))
        return PostOutcome(ok=True)

    first = flush_spool(root, racing_post, now=1000.0)
    assert first.filed == 1
    after = read_spool_meta(root, "race")
    assert after.get("filed_key") is None, "the newer on-disk content must stay unfiled"
    assert after["turns_count"] == 2, "the newer turn must survive on disk"

    server = _Server()
    second = flush_spool(root, server.post, now=2000.0)
    assert second.attempted == 1, "the grown conversation is filed at the next opportunity"
    assert server.sessions["race"]["conversation"] == TURNS[:2]


def test_a_transient_failure_preserves_turns_written_during_the_post(tmp_path):
    """The P0's sibling: the backoff write-back must not clobber newer turns.

    MUTATION THAT REDS THIS: write the stale `meta` back on a 5xx → the entry
    reverts to its pre-POST turn count and the new turn is lost.
    """
    root = tmp_path
    write_spool_entry(root, _snapshot("race2", turns=TURNS[:1]))

    def racing_post(payload):
        write_spool_entry(root, _snapshot("race2", turns=TURNS[:2]))
        return PostOutcome(ok=False, status=503, detail="upstream is down")

    flush_spool(root, racing_post, now=1000.0)
    after = read_spool_meta(root, "race2")
    assert after["turns_count"] == 2, "the newer turn must survive a failed POST"
    assert len(read_spool_turns(root, "race2")) == 2


def test_a_server_legal_maximum_session_is_spooled_not_discarded(tmp_path):
    """The P1: 500 turns x 5000 chars of non-ASCII text is ~10 MB of JSON — the
    server accepts it. A 4 MiB per-entry cap silently discarded legal CJK
    sessions whole.

    MUTATION THAT REDS THIS: restore `SPOOL_MAX_ENTRY_BYTES = 4 MiB`.
    """
    from tortoise.capture_spool import DEFAULT_BOUNDS
    cjk = "漢" * 5000  # 3 UTF-8 bytes per char
    turns = [{"role": "assistant", "content": cjk} for _ in range(500)]
    res = write_spool_entry(tmp_path, _snapshot("big", turns=turns), DEFAULT_BOUNDS)
    assert res["written"] is True, "a legal server-max session must fit the per-entry cap"
    assert res["discards"] == []


def test_a_filesystem_write_failure_is_discarded_with_a_reason(tmp_path, monkeypatch):
    """The P2: a full disk / read-only home must not make the capture vanish
    with an empty discard list — the one silent loss path left.

    MUTATION THAT REDS THIS: return ``discards`` unchanged on the OSError path.
    """
    import tortoise.capture_spool as sp

    def boom(path, text):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(sp, "_atomic_write", boom)
    res = write_spool_entry(tmp_path, _snapshot("full-disk"))
    assert res["written"] is False
    assert len(res["discards"]) == 1
    assert res["discards"][0]["reason"] == "spool_write_failed"
    assert read_discards(tmp_path)[-1]["reason"] == "spool_write_failed"


def test_a_corrupt_meta_quarantines_its_intact_turn_log(tmp_path):
    """MUTATION THAT REDS THIS: restore the
    `for orphan in (path, log): orphan.unlink()` loop → the intact transcript is
    deleted with the corrupt meta, irrecoverably.

    (`test_a_corrupt_meta_quarantines_an_intact_turn_log` pins the same keep
    through `flush_spool`; this pins `list_spool_metas` directly. The `.orphan`
    BYTE accounting is pinned by
    `test_a_quarantined_orphan_is_counted_and_reaped_under_the_byte_ceiling`.)
    """
    entries = tmp_path / "entries"
    entries.mkdir(parents=True)
    (entries / "dead.meta.json").write_text("{not json", encoding="utf-8")
    (entries / "dead.turns.jsonl").write_text("{}\n", encoding="utf-8")

    from tortoise.capture_spool import list_spool_metas
    metas, discards = list_spool_metas(tmp_path)
    assert metas == []
    assert len(discards) == 1
    assert discards[0]["reason"] == "corrupt_entry"
    assert not (entries / "dead.turns.jsonl").exists(), \
        "the live log path must be vacated"
    assert (entries / "dead.turns.jsonl.orphan").read_text(encoding="utf-8") == "{}\n", \
        "the intact transcript is QUARANTINED, not deleted"
    assert not (entries / "dead.meta.json").exists(), "the corrupt meta is removed"


def test_a_meta_without_a_usable_session_id_is_corrupt_not_a_crash(tmp_path):
    """MUTATION THAT REDS THIS: accept any parsable JSON → the drain dies on
    `meta["session_id"]` instead of recording the corruption."""
    entries = tmp_path / "entries"
    entries.mkdir(parents=True)
    (entries / "shape.meta.json").write_text(json.dumps({"hello": "world"}), encoding="utf-8")
    from tortoise.capture_spool import list_spool_metas
    metas, discards = list_spool_metas(tmp_path)
    assert metas == []
    assert discards[0]["reason"] == "corrupt_entry"


# ── #11802: an entry we could not READ is not an entry we may DESTROY ────────
# Both directions are pinned on purpose: a change that stops destroying
# unreadable entries but also stops quarantining genuinely corrupt ones has not
# fixed this — it has moved the loss.


def test_an_unreadable_meta_is_kept_and_retried_never_quarantined(tmp_path):
    """A meta the process is not allowed to read must survive, be RECORDED, and
    be retried — never be treated as corruption.

    The measured defect (#11802): a root-owned spool entry met by a user-owned
    drain raised `PermissionError` at `open`. One `except OSError` collapsed
    that with `JSONDecodeError`, recorded "meta is not valid JSON" about bytes
    the process never opened, quarantined the transcript and unlinked the meta —
    so the entry could never be filed by any verb, again. 1,356 of 3,384 lost
    sessions were this class.

    MUTATION THAT REDS THIS: put the read back inside the parsing `try`
    (`json.loads(path.read_text(...))`) so an OSError falls into the corrupt arm;
    or drop `"retained": True`; or move `continue` below the quarantine/unlink.
    """
    entries = tmp_path / "entries"
    entries.mkdir(parents=True)
    meta_path = entries / f"{entry_key('sess-locked')}.meta.json"
    log_path = entries / f"{entry_key('sess-locked')}.turns.jsonl"
    body = json.dumps({"version": 1, "session_id": "sess-locked", "harness": "pi"})
    meta_path.write_text(body, encoding="utf-8")
    log_path.write_text('{"role":"user","content":"keep me"}\n', encoding="utf-8")
    meta_path.chmod(0o000)
    try:
        from tortoise.capture_spool import is_lost_discard, list_spool_metas
        metas, discards = list_spool_metas(tmp_path)
        assert metas == [], "an unreadable meta is not a readable meta"
        assert len(discards) == 1, "a read refusal must still be RECORDED, never silent"
        assert discards[0]["reason"] == "meta_unreadable"
        assert discards[0]["retained"] is True, \
            "retained: the entry survives, so this is not a lost capture"
        assert "cannot read" in discards[0]["detail"], "the detail must name the READ refusal"
        assert "not valid JSON" not in discards[0]["detail"], \
            "the lie #11802 is about: json.loads was never reached"
        assert is_lost_discard(discards[0]) is False, \
            "the ledger must not report a destroyed capture when nothing was destroyed"

        # NOTHING was destroyed.
        assert meta_path.exists(), "the meta must NOT be unlinked"
        assert log_path.exists(), "the live turn log must NOT be quarantined"
        assert not (entries / "locked.turns.jsonl.orphan").exists()
    finally:
        # Guard the teardown: under a regression that UNLINKS the meta there is
        # nothing to restore, and a teardown exception would hide which
        # assertion actually failed.
        if meta_path.exists():
            meta_path.chmod(0o600)

    assert meta_path.read_text(encoding="utf-8") == body, "and must be byte-identical"
    assert log_path.read_text(encoding="utf-8") == '{"role":"user","content":"keep me"}\n'

    # RETRYABLE: the very next drain, now able to read, sees it as pending again.
    from tortoise.capture_spool import list_spool_metas
    metas, discards = list_spool_metas(tmp_path)
    assert [m["session_id"] for m in metas] == ["sess-locked"], \
        "a read refusal is a delay, not a loss"
    assert discards == []


def test_a_meta_that_cannot_be_opened_is_kept_regardless_of_errno(tmp_path):
    """uid-independent companion to the EACCES row: the arm keys on "the read
    threw", not on a hard-coded permission errno. A root-owned drain never sees
    EACCES at all — which is exactly how the original defect stayed invisible."""
    entries = tmp_path / "entries"
    (entries / "adir.meta.json").mkdir(parents=True)
    from tortoise.capture_spool import list_spool_metas
    metas, discards = list_spool_metas(tmp_path)
    assert metas == []
    assert len(discards) == 1
    assert discards[0]["reason"] == "meta_unreadable"
    assert discards[0]["retained"] is True
    assert (entries / "adir.meta.json").exists(), "a read failure must never remove the entry"


def test_a_corrupt_meta_still_quarantines_after_the_read_parse_split(tmp_path):
    """The other direction. A fix that made everything "retryable" would leave a
    genuinely corrupt meta wedging the drain on every pass forever."""
    entries = tmp_path / "entries"
    entries.mkdir(parents=True)
    (entries / "bad.meta.json").write_text("{not json", encoding="utf-8")
    (entries / "bad.turns.jsonl").write_text("{}\n", encoding="utf-8")
    from tortoise.capture_spool import is_lost_discard, list_spool_metas
    metas, discards = list_spool_metas(tmp_path)
    assert metas == []
    assert len(discards) == 1
    assert discards[0]["reason"] == "corrupt_entry", \
        "bytes that were READ and rejected keep the corrupt classification"
    assert "not valid JSON" in discards[0]["detail"], \
        "here the claim is true: the bytes really were read and really did not parse"
    assert "retained" not in discards[0], "corrupt entries are still a loss"
    assert is_lost_discard(discards[0]) is True
    assert not (entries / "bad.meta.json").exists()
    assert not (entries / "bad.turns.jsonl").exists()
    assert (entries / "bad.turns.jsonl.orphan").read_text(encoding="utf-8") == "{}\n", \
        "the intact transcript is still QUARANTINED, never deleted"


def test_a_non_utf8_meta_is_unreadable_and_retained(tmp_path):
    """A meta whose bytes are not UTF-8 is a READ-class refusal, RETAINED (#12484).

    Non-UTF-8 bytes WERE read in full, and #11802 put them on the corrupt path
    on that ground — record it, QUARANTINE the turn log, UNLINK the meta. The
    two legs share one ``entries/`` directory and the Pi leg's reader
    (``readFileSync(path, "utf8")``) NEVER throws: Node substitutes U+FFFD,
    `JSON.parse` succeeds and the entry is FILED. So whichever leg touched the
    file first decided whether the session was delivered or DESTROYED, on the
    same bytes — a content classification deciding a DELIVERY.

    THIS SUPERSEDES ``test_a_non_utf8_meta_is_corrupt_not_unreadable``, which
    pinned the destroying behaviour. What remains true is the second-order half:
    the reason must name the real failure.

    MUTATION THAT REDS THIS: put the UnicodeDecodeError arm back on the corrupt
    path (build `raw=None` and fall through) -> the meta disappears and the turn
    log is quarantined.
    """
    entries = tmp_path / "entries"
    entries.mkdir(parents=True)
    (entries / "latin.meta.json").write_bytes(b'{"session_id":"caf\xe9"}')
    (entries / "latin.turns.jsonl").write_text(
        '{"role":"user","content":"keep me"}\n', encoding="utf-8")
    from tortoise.capture_spool import is_lost_discard, list_spool_metas

    metas, discards = list_spool_metas(tmp_path)
    assert metas == []
    assert discards[0]["reason"] == "meta_unreadable"
    assert discards[0]["retained"] is True
    assert is_lost_discard(discards[0]) is False
    # …and the REASON must name the real failure. Claiming "not valid JSON" for
    # bytes `json.loads` never saw is the same false-reason class #11802 is
    # about, one arm over.
    assert "not valid UTF-8" in discards[0]["detail"]
    assert "not valid JSON" not in discards[0]["detail"]

    # NOTHING was destroyed: both files are byte-identical and nothing was
    # quarantined.
    assert (entries / "latin.meta.json").read_bytes() == b'{"session_id":"caf\xe9"}'
    assert (entries / "latin.turns.jsonl").exists()
    assert not (entries / "latin.turns.jsonl.orphan").exists()


def test_a_repeatedly_unreadable_meta_records_ONCE_not_once_per_turn(tmp_path):
    """The repairing scan runs on the per-TURN write path as well as every
    drain, and the entry never becomes readable — so an unconditional record
    appends one ledger line per turn, forever, into a file that lives in the
    spool root and is counted against no ceiling (#4714's amplification class).

    MUTATION THAT REDS THIS: use `record_discard` instead of `record_refusal`, or
    key the dedupe on `_entries_dir_stamp` instead of the unreadable stem set.

    ⚠️ Each iteration writes a NEW (readable) meta first, because that is what a
    real turn does — and it moves `entries/` mtime. Asserting the dedupe on a
    STATIC directory passes against a dir-stamp key that suppresses NOTHING on
    the per-turn path this exists for (found in review cycle 2).
    """
    entries = tmp_path / "entries"
    entries.mkdir(parents=True)
    meta_path = entries / f"{entry_key('s')}.meta.json"
    meta_path.write_text(json.dumps({"version": 1, "session_id": "s"}), encoding="utf-8")
    meta_path.chmod(0o000)
    try:
        from tortoise.capture_spool import list_spool_metas, read_discards
        for turn in range(5):
            # a new session spooled this turn — readable, exactly as in production
            live = f"live{turn}"
            (entries / f"{entry_key(live)}.meta.json").write_text(
                json.dumps({"version": 1, "session_id": live}), encoding="utf-8")
            list_spool_metas(tmp_path)
        lines = [line for line in read_discards(tmp_path) if line.get("reason") == "meta_unreadable"]
        assert len(lines) == 1, f"one event, not one per scan — got {len(lines)}"
        assert lines[0]["retained"] is True
        assert "cannot read or decode 1 spool meta" in lines[0]["detail"]
    finally:
        if meta_path.exists():
            meta_path.chmod(0o600)


def test_repair_false_records_and_touches_nothing_for_an_unreadable_meta(tmp_path):
    """`list_spool_metas(root, repair=False)` is the READ-ONLY reader the health
    line uses. It must not write a ledger line, a refusal stamp, or touch the
    entry for the unreadable arm either — a health check must not mutate what it
    describes, and `unreadable counts as pending` is how that path already reads
    it.

    The TS leg has the twin (`repair:false neither records nor touches an
    unreadable meta`). This row exists because without it, dropping the
    `if repair:` guard on the unreadable collection passes the WHOLE Python suite
    on the leg that carries most of the new code — and would make the health line
    start writing ledger lines (review cycle 4).

    MUTATION THAT REDS THIS: collect/record the unreadable arm without the
    `if repair:` guard.
    """
    entries = tmp_path / "entries"
    entries.mkdir(parents=True)
    meta_path = entries / "locked.meta.json"
    meta_path.write_text(json.dumps({"version": 1, "session_id": "s"}), encoding="utf-8")
    meta_path.chmod(0o000)
    try:
        from tortoise.capture_spool import list_spool_metas
        metas, discards = list_spool_metas(tmp_path, repair=False)
        assert metas == []
        assert discards == [], "a read-only reader writes no ledger line"
        assert meta_path.exists()
        assert not (tmp_path / "discarded.jsonl").exists()
        assert not (tmp_path / ".refusal-stamp.json").exists()
    finally:
        if meta_path.exists():
            meta_path.chmod(0o600)


def test_an_ALTERNATING_unreadable_set_does_not_re_record_forever(tmp_path):
    """Each distinct unreadable SET is recorded ONCE, even when the set alternates.

    Only one observation is remembered per (session_id, reason), so a FIXED
    aggregate id would remember just the newest set — and an alternating set
    (the ENOENT race this arm names, or real prune churn) would re-record both
    directions on every alternation, without bound. The set digest is therefore
    part of the pair key (review cycle 3).

    MUTATION THAT REDS THIS: use a constant `session_id: "unreadable"` → the
    line count grows by one on every alternation.
    """
    entries = tmp_path / "entries"
    entries.mkdir(parents=True)
    first = entries / "a.meta.json"
    second = entries / "b.meta.json"
    for p in (first, second):
        p.write_text(json.dumps({"version": 1, "session_id": p.stem}), encoding="utf-8")
        p.chmod(0o000)
    hidden = second
    try:
        from tortoise.capture_spool import list_spool_metas, read_discards
        for turn in range(10):
            # alternate the SET: b invisible on even turns, present on odd ones
            if turn % 2 == 0:
                if hidden.exists():
                    hidden.rename(tmp_path / "parked.b")
            else:
                if (tmp_path / "parked.b").exists():
                    (tmp_path / "parked.b").rename(hidden)
            list_spool_metas(tmp_path)
        lines = [line for line in read_discards(tmp_path) if line.get("reason") == "meta_unreadable"]
        assert len(lines) == 2, (
            f"one line per DISTINCT set (2), not one per alternation — got {len(lines)}")
    finally:
        for p in (first, hidden):
            if p.exists():
                p.chmod(0o600)


def test_a_spool_directory_that_cannot_be_created_is_discarded_with_a_reason(tmp_path):
    """The spool path's parent is a regular FILE, so `mkdir` raises ENOTDIR.

    MUTATION THAT REDS THIS: return from the mkdir `except` without recording a
    discard → the capture vanishes with no recorded reason.
    """
    as_file = tmp_path / "not-a-dir"
    as_file.write_text("x", encoding="utf-8")
    res = write_spool_entry(as_file, _snapshot("sess-nowrite"))
    assert res["written"] is False
    assert len(res["discards"]) == 1, "a capture that cannot be spooled is recorded"
    assert res["discards"][0]["reason"] == "spool_write_failed"


# ── (14) Cycle-2 review regressions (torn append, live-session, transport) ──


def test_a_torn_append_is_repaired_by_a_full_rewrite(tmp_path):
    """A process killed mid-append leaves a partial line. Appending to it FUSES
    the next turn into the garbage tail; the tail is skipped on read-back while
    the meta digest still covers the lost turn — a silent, unrecoverable loss.

    MUTATION THAT REDS THIS: drop `_log_has_complete_records(log_path)` (and/or
    the `turns_count` check) from the `extends` condition → the log reads back
    one turn short.
    """
    from tortoise.capture_spool import _log_path

    first = [
        {"role": "user", "content": "t0"},
        {"role": "assistant", "content": "t1"},
        {"role": "user", "content": "t2"},
    ]
    write_spool_entry(tmp_path, _snapshot("sess-torn", turns=first))

    # A kill mid-append: half a record, no trailing newline.
    with _log_path(tmp_path, "sess-torn").open("a", encoding="utf-8") as fh:
        fh.write('{"role":"assistant","content":"t3')

    grown = [
        *first,
        {"role": "assistant", "content": "t3"},
        {"role": "user", "content": "t4"},
    ]
    write_spool_entry(tmp_path, _snapshot("sess-torn", turns=grown))

    assert read_spool_turns(tmp_path, "sess-torn") == grown, (
        "the torn tail must not survive; the full conversation must be readable")

    server = _Server()
    flush_spool(tmp_path, server.post, now=1000.0)
    assert server.sessions["sess-torn"]["conversation"] == grown, (
        "the filed conversation must contain every turn")


def test_read_spool_turns_returns_every_stored_role(tmp_path):
    """The store IS the record: the meta digest covers it. Filtering a role on
    read-back would POST fewer turns than the entry marks filed.

    MUTATION THAT REDS THIS: restore the `role in ("user","assistant")` filter
    in `read_spool_turns`.
    """
    from tortoise.capture_spool import _log_path

    write_spool_entry(tmp_path, _snapshot("sess-role", turns=[{"role": "user", "content": "hi"}]))
    with _log_path(tmp_path, "sess-role").open("a", encoding="utf-8") as fh:
        fh.write('{"role": "system", "content": "policy"}\n')
    assert [t["role"] for t in read_spool_turns(tmp_path, "sess-role")] == ["user", "system"]


def test_spool_dir_never_touches_the_real_spool_under_pytest(monkeypatch):
    """A test — or a PROCESS a test spawns — must never write the developer
    machine's real captures. Under pytest the path is derived from the test id.

    MUTATION THAT REDS THIS: delete the `PYTEST_CURRENT_TEST` branch → the
    default `~/.tortoise/capture-spool` is returned.
    """
    from tortoise.capture_spool import spool_dir

    monkeypatch.delenv("TORTOISE_CAPTURE_SPOOL_DIR", raising=False)
    d = spool_dir()
    assert "tortoise-capture-spool-tests" in str(d), f"expected a test spool, got {d}"
    assert str(Path.home() / ".tortoise") not in str(d)

    # Deterministic: a subprocess of the same test shares the same spool.
    assert spool_dir() == d


def test_the_transport_defers_every_unwrapped_failure(monkeypatch):
    """urllib does not wrap `TimeoutError` (a read timeout after the headers),
    `http.client.RemoteDisconnected` (from getresponse()) or a non-JSON 2xx
    body. Each must DEFER (status=None), never crash the capture path.

    MUTATION THAT REDS THIS: remove the `except OSError` / `except ValueError`
    arms in `_session_post` → the exception escapes and the capture no longer
    defers. (The transport is patched BEFORE `_session_post` is built: the
    function imports `urlopen` at call time, so a later patch would not bind —
    and the test would silently make a real network call.)
    """
    import http.client
    import io

    from tortoise.__main__ import _session_post

    class _Resp(io.BytesIO):
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    class _TimeoutResp(_Resp):
        def read(self, *a):
            raise TimeoutError("timed out after the headers")

    class _BadJson(_Resp):
        def read(self, *a):
            return b"<html>not json</html>"

    def handle_with(mock_urlopen):
        monkeypatch.setattr("urllib.request.urlopen", mock_urlopen)
        return _session_post("k", "https://api.example")

    out = handle_with(lambda *a, **k: _TimeoutResp())({"session_id": "s"})
    assert out.ok is False and out.status is None, "a read timeout must defer"

    out = handle_with(
        lambda *a, **k: (_ for _ in ()).throw(http.client.RemoteDisconnected("closed"))
    )({"session_id": "s"})
    assert out.ok is False and out.status is None, "RemoteDisconnected must defer"

    out = handle_with(lambda *a, **k: _BadJson())({"session_id": "s"})
    assert out.ok is False and out.status is None, "an unparseable 2xx must defer"



def test_a_refused_post_that_committed_is_not_reported_as_uncommitted(monkeypatch):
    """#4675: the spool's terminality rule must not be "a retryable status
    means nothing committed".

    The transport bound ABANDONS its handler rather than cancelling it, so a
    504 routinely arrives AFTER the server stored the session and its turns.
    Reporting that as a failure parks an already-durable session in the spool
    and `session drain` can never reach `filed N, deferred 0`.

    MUTATION THAT REDS THIS: drop `_refused(...)` from the HTTPError arm — the
    outcome stays `ok=False` and the entry defers forever.
    """
    import io
    from urllib.error import HTTPError

    from tortoise.__main__ import _session_post

    payload = {"session_id": "s-committed", "harness": "codex",
               "conversation": [{"role": "user", "content": "hi"},
                                {"role": "assistant", "content": "yo"}]}

    class _Detail(io.BytesIO):
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    methods: list[str] = []

    def _open(req, timeout=None):
        methods.append(req.get_method())
        if req.get_method() == "POST":
            raise HTTPError(req.full_url, 504, "refused", None,
                            io.BytesIO(b'{"detail":"wait budget exceeded"}'))
        sid = req.full_url.rsplit("/", 1)[-1]
        detail = {"id": sid, "extracted": 3,
                  "turn_points": [
                      {"id": f"{sid}_t{i}", "role": t["role"],
                       "content": t["content"]}
                      for i, t in enumerate(payload["conversation"])]}
        return _Detail(json.dumps(detail).encode("utf-8"))

    monkeypatch.setattr("urllib.request.urlopen", _open)
    out = _session_post("k", "https://api.example")(payload)

    assert out.ok is True, out
    assert out.status == 200, out
    assert methods == ["POST", "GET"], methods
    assert out.body == {"confirmed": "filed"}, out.body


def test_a_refused_post_whose_turns_are_absent_still_defers(monkeypatch):
    """The mirror guard: a genuinely pre-commit refusal must keep deferring.

    MUTATION THAT REDS THIS: treat a 404 from the confirming read as filed.
    """
    import io
    from urllib.error import HTTPError

    from tortoise.__main__ import _session_post

    payload = {"session_id": "s-uncommitted", "harness": "codex",
               "conversation": [{"role": "user", "content": "hi"}]}

    def _open(req, timeout=None):
        raise HTTPError(req.full_url,
                        504 if req.get_method() == "POST" else 404,
                        "refused", None, io.BytesIO(b'{}'))

    monkeypatch.setattr("urllib.request.urlopen", _open)
    out = _session_post("k", "https://api.example")(payload)
    assert out.ok is False and out.status == 504, out


def test_a_confirmed_refusal_reaches_the_drain_as_FILED(tmp_path, monkeypatch):
    """End-to-end on the spool contract: a post-commit refusal must leave the
    entry FILED, not deferred forever.

    `_flush_one` stamps `filed_key`/`filed_at` through its own compare-and-swap
    only on an `ok` outcome, so this is the assertion that the confirming read
    actually converges a drain — `filed 1, deferred 0` on a session that is
    already durable.

    MUTATION THAT REDS THIS: drop `_refused(...)` from the HTTPError arm of
    `_session_post` — the entry defers on every drain.
    """
    import io
    from urllib.error import HTTPError

    from tortoise.__main__ import _session_post
    from tortoise.capture_spool import (
        Snapshot,
        flush_spool,
        read_spool_meta,
        spool_dir,
        write_spool_entry,
    )

    monkeypatch.setenv("TORTOISE_CAPTURE_SPOOL_DIR", str(tmp_path / "spool"))
    monkeypatch.setenv("HOME", str(tmp_path))
    root = spool_dir()
    turns = [{"role": "user", "content": "hi"},
             {"role": "assistant", "content": "yo"}]
    entry = write_spool_entry(root, Snapshot(
        session_id="s-drain", turns=turns, source="probe",
        machine_id="m", model=None, harness="codex"))
    assert entry.get("written") or entry.get("bytes"), entry

    class _Detail(io.BytesIO):
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def _open(req, timeout=None):
        if req.get_method() == "POST":
            raise HTTPError(req.full_url, 504, "refused", None,
                            io.BytesIO(b'{"detail":"wait budget exceeded"}'))
        sid = req.full_url.rsplit("/", 1)[-1]
        detail = {"id": sid, "extracted": 2,
                  "turn_points": [
                      {"id": f"{sid}_t{i}", "role": t["role"],
                       "content": t["content"]}
                      for i, t in enumerate(turns)]}
        return _Detail(json.dumps(detail).encode("utf-8"))

    monkeypatch.setattr("urllib.request.urlopen", _open)
    summary = flush_spool(root, _session_post("k", "https://api.example"))

    assert summary.filed == 1, summary
    assert summary.deferred == 0, summary
    meta = read_spool_meta(root, "s-drain")
    assert meta["filed_key"], meta
    assert meta["filed_at"], meta


@pytest.mark.parametrize("status", [504, 429, 409])
def test_a_text_only_confirmation_cannot_file_a_change_of_source(tmp_path, monkeypatch, status):
    """The previous file's words cannot override a timeout, capacity, or policy refusal."""
    import io
    from urllib.error import HTTPError

    from tortoise.__main__ import _session_post
    from tortoise.capture_spool import clear_terminal_failure

    sid = "same-words"
    chat = {"role": "user", "content": "Compare the lease."}
    claim = {"role": "user", "content": "The lease says 1000."}
    first = [chat, {**claim, "source_id": "a"}]
    second = [chat, {**claim, "source_id": "b"}]
    posts = []
    waits = []
    refusing = True
    body = {
        504: {},
        429: {"detail": {"code": "capture_capacity_saturated", "retry_after": 7}},
        409: {"detail": {"code": "capture_recording_disabled", "message": "disabled"}},
    }[status]

    def respond(req, timeout=None):
        if req.get_method() == "POST":
            posts.append(json.loads(req.data)["conversation"])
            if len(posts) > 1 and refusing:
                raise HTTPError(req.full_url, status, "refused", None,
                                io.BytesIO(json.dumps(body).encode()))
            return io.BytesIO(json.dumps({"session_id": sid, "extracted": 1}).encode())
        detail = {"id": sid, "extracted": 1, "turn_points": [
            {"id": f"{sid}_t{i}", **turn} for i, turn in enumerate([chat, claim])
        ]}
        return io.BytesIO(json.dumps(detail).encode())

    monkeypatch.setattr("urllib.request.urlopen", respond)
    post = _session_post("k", "https://api.example")
    write_spool_entry(tmp_path, _snapshot(sid, first))
    assert flush_spool(tmp_path, post, now=1).filed == 1
    write_spool_entry(tmp_path, _snapshot(sid, second))
    refused = flush_spool(tmp_path, post, now=2, sleep=waits.append)
    assert refused.filed == 0
    assert refused.outcomes[sid].status == status
    pending = read_spool_meta(tmp_path, sid)
    assert pending.get("filed_key") != pending["capture_key"]
    assert posts[:2] == [first, second] and all(p == second for p in posts[2:])
    retry = max(3, pending["next_attempt_at_ms"])
    refusing = False
    if status == 429:
        assert refused.capacity_stopped and waits and set(waits) == {7}
        assert refused.capacity["code"] == "capture_capacity_saturated"
        assert pending["attempts"] == 0 and pending["next_attempt_at_ms"] == 0
    elif status == 409:
        assert pending["terminal_failure"]["code"] == "capture_recording_disabled"
        assert flush_spool(tmp_path, post, now=retry).terminal == 1
        assert posts == [first, second]
        assert clear_terminal_failure(tmp_path, sid)
    else:
        assert refused.deferred == 1 and pending["next_attempt_at_ms"] > 2
        assert posts == [first, second]
    before_retry = list(posts)
    assert flush_spool(tmp_path, post, now=retry).filed == 1
    flush_spool(tmp_path, post, now=retry + 1)
    assert posts == [*before_retry, second]


def test_a_read_confirmation_does_not_rearm_policy_parked_entries_or_confirm_origin_removal(
        tmp_path, monkeypatch):
    """A GET confirmation must not release parked 409 entries or confirm removed origins."""
    import io
    from urllib.error import HTTPError

    from tortoise.__main__ import _session_post
    from tortoise.capture_spool import read_capture_status

    parked_sid = "parked-409"
    chat_sid = "chat-confirm"
    origin_sid = "origin-removed"
    write_spool_entry(tmp_path, _snapshot(parked_sid, TURNS))
    park_body = json.dumps({"detail": {"code": "capture_recording_disabled", "message": "off"}})
    flush_spool(
        tmp_path,
        lambda _p: PostOutcome(ok=False, status=409, detail=park_body),
        now=100,
    )
    assert read_spool_meta(tmp_path, parked_sid)["policy_stop"]["code"] == "capture_recording_disabled"
    assert read_capture_status(tmp_path)["reason"] == "capture_recording_disabled"

    # A 409 whose GET confirms already-stored chat turns returns _ConfirmedWhileDisabled
    # (a _ReadConfirmation), so parked_sid stays parked and status stays blocked.
    write_spool_entry(tmp_path, _snapshot(chat_sid, TURNS))
    gets = []

    def respond(req, timeout=None):
        if req.get_method() == "POST":
            raise HTTPError(req.full_url, 409, "conflict", None, io.BytesIO(park_body.encode()))
        gets.append(req.full_url)
        detail = {"id": chat_sid, "extracted": 1, "turn_points": [
            {"id": f"{chat_sid}_t{i}", **turn} for i, turn in enumerate(TURNS)
        ]}
        return io.BytesIO(json.dumps(detail).encode())

    monkeypatch.setattr("urllib.request.urlopen", respond)
    post = _session_post("k", "https://api.example")
    res = flush_spool(tmp_path, post, now=200, only_session_id=chat_sid)
    assert res.filed == 1 and len(gets) == 1
    assert read_spool_meta(tmp_path, parked_sid)["policy_stop"]["code"] == "capture_recording_disabled"
    assert read_capture_status(tmp_path)["reason"] == "capture_recording_disabled"

    # Removing the last origin from an origin_sensitive entry must NOT run a text-only GET.
    labelled = [{**TURNS[0], "source_id": "src-1"}]
    write_spool_entry(tmp_path, _snapshot(origin_sid, labelled))
    write_spool_entry(tmp_path, _snapshot(origin_sid, TURNS[:1]))
    gets.clear()
    res_removed = flush_spool(tmp_path, post, now=300, only_session_id=origin_sid)
    assert res_removed.filed == 0 and gets == []
    assert read_spool_meta(tmp_path, origin_sid)["policy_stop"]["code"] == "capture_recording_disabled"


def test_confirmed_while_disabled_cas_miss_parks_newer_edit(tmp_path, monkeypatch):
    """If a newer edit lands during a 409+GET confirmation, park it under policy_stop."""
    import io
    from urllib.error import HTTPError

    from tortoise.__main__ import _session_post

    sid = "cas-miss-409"
    park_body = json.dumps({"detail": {"code": "capture_recording_disabled", "message": "off"}})
    write_spool_entry(tmp_path, _snapshot(sid, TURNS[:1]))

    def respond(req, timeout=None):
        if req.get_method() == "POST":
            raise HTTPError(req.full_url, 409, "conflict", None, io.BytesIO(park_body.encode()))
        # Newer edit lands before confirmation finishes.
        write_spool_entry(tmp_path, _snapshot(sid, TURNS))
        detail = {"id": sid, "extracted": 1, "turn_points": [
            {"id": f"{sid}_t0", **TURNS[0]}
        ]}
        return io.BytesIO(json.dumps(detail).encode())

    monkeypatch.setattr("urllib.request.urlopen", respond)
    res = flush_spool(tmp_path, _session_post("k", "https://api.example"), now=200)
    assert res.filed == 0
    meta = read_spool_meta(tmp_path, sid)
    assert meta["policy_stop"]["code"] == "capture_recording_disabled"
    assert meta["terminal_failure"]["code"] == "capture_recording_disabled"
    assert meta.get("filed_key") is None


def test_422_quarantines_crash_after_append_and_legacy_content_first_entries(tmp_path):
    """Review P1 #1: permanent 422 must quarantine crash-after-append & legacy-order entries."""
    import hashlib

    from tortoise.capture_spool import _log_path, _meta_path

    # Case A: #7708 crash-after-append (meta holds prefix K1, log holds TURNS K2)
    sid_append = "append-422"
    write_spool_entry(tmp_path, _snapshot(sid_append, TURNS[:1]))
    with _log_path(tmp_path, sid_append).open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(TURNS[1]) + "\n")
    posts_a = []

    def reject_a(payload):
        posts_a.append(payload["conversation"])
        return PostOutcome(ok=False, status=422, detail=json.dumps({"detail": "bad"}))

    r1 = flush_spool(tmp_path, reject_a, now=100, only_session_id=sid_append)
    assert len(r1.discarded) == 1
    meta_a = read_spool_meta(tmp_path, sid_append)
    assert meta_a["capture_key"] == capture_key(sid_append, TURNS)
    assert meta_a["rejected_key"] == capture_key(sid_append, TURNS)
    assert meta_a["terminal_failure"]["reason"] == "http_rejected"
    deadline_a = meta_a["next_attempt_at_ms"]
    r2 = flush_spool(tmp_path, reject_a, now=deadline_a + 1, only_session_id=sid_append)
    assert r2.terminal == 1 and len(posts_a) == 1

    # Case B: legacy content-first digest/key in meta
    sid_legacy = "legacy-422"
    write_spool_entry(tmp_path, _snapshot(sid_legacy, TURNS))
    content_first = [{"content": t["content"], "role": t["role"]} for t in TURNS]
    legacy_digest = hashlib.sha256(
        json.dumps(content_first, separators=(",", ":"), ensure_ascii=False).encode()
    ).hexdigest()
    legacy_key = hashlib.sha256(f"{sid_legacy}\u0000{legacy_digest}".encode()).hexdigest()
    legacy_meta = read_spool_meta(tmp_path, sid_legacy)
    legacy_meta.update(content_digest=legacy_digest, capture_key=legacy_key)
    _meta_path(tmp_path, sid_legacy).write_text(json.dumps(legacy_meta), encoding="utf-8")
    posts_b = []

    def reject_b(payload):
        posts_b.append(payload["conversation"])
        return PostOutcome(ok=False, status=422, detail=json.dumps({"detail": "bad"}))

    flush_spool(tmp_path, reject_b, now=100, only_session_id=sid_legacy)
    meta_b = read_spool_meta(tmp_path, sid_legacy)
    assert meta_b["rejected_key"] == capture_key(sid_legacy, TURNS)
    assert meta_b["terminal_failure"]["reason"] == "http_rejected"
    r2_b = flush_spool(
        tmp_path, reject_b, now=meta_b["next_attempt_at_ms"] + 1, only_session_id=sid_legacy
    )
    assert r2_b.terminal == 1 and len(posts_b) == 1


def test_phase1_replacement_clears_stale_422_on_post_log_crash(tmp_path, monkeypatch):
    """Review P1 #2: crashing after Phase 2 log replace must not strand new content under old 422."""
    from tortoise.capture_spool import _log_path

    sid = "replace-422-crash"
    first = [{**TURNS[0], "source_id": "bad-src"}]
    second = [{**TURNS[0], "source_id": "good-src"}]
    write_spool_entry(tmp_path, _snapshot(sid, first))
    flush_spool(
        tmp_path,
        lambda _p: PostOutcome(ok=False, status=422, detail=json.dumps({"detail": "bad"})),
        now=100,
    )
    meta_1 = read_spool_meta(tmp_path, sid)
    assert meta_1["rejected_key"] == capture_key(sid, first)
    assert meta_1["terminal_failure"]["reason"] == "http_rejected"
    deadline = meta_1["next_attempt_at_ms"]

    replace = os.replace
    log = _log_path(tmp_path, sid)

    def interrupt(src, dst):
        replace(src, dst)
        if Path(dst) == log:
            raise OSError("crash after log publish")

    with monkeypatch.context() as fault:
        fault.setattr(os, "replace", interrupt)
        res = write_spool_entry(tmp_path, _snapshot(sid, second))
    assert not res["written"] and res["discards"]
    mid = read_spool_meta(tmp_path, sid)
    assert mid.get("terminal_failure") is None, mid
    assert "rejected_key" not in mid, mid
    assert mid["pending_digest"] == content_digest(second)

    delivered = []

    def accept(payload):
        delivered.append(payload["conversation"])
        return PostOutcome(ok=True, status=200)

    r = flush_spool(tmp_path, accept, now=deadline + 1)
    assert r.filed == 1 and delivered == [second]
    done = read_spool_meta(tmp_path, sid)
    assert done["filed_key"] == capture_key(sid, second)
    assert "pending_digest" not in done


def test_phase1_crash_before_log_replace_does_not_repost_forever(
        tmp_path, monkeypatch):
    """#16627 review P1: a crash between Phase 1 and the log replace leaves a
    pending marker for a digest that never landed. The drain must reconcile it
    to the turns that ARE on disk rather than re-POST them on every drain."""
    from tortoise.capture_spool import _log_path

    sid = "replace-before-log-crash"
    first = [{"role": "user", "content": "version a"}]
    second = [{"role": "user", "content": "version b"}]
    write_spool_entry(tmp_path, _snapshot(sid, first))
    posted: list[list[dict]] = []

    def accept(payload):
        posted.append(payload["conversation"])
        return PostOutcome(ok=True, status=200)

    assert flush_spool(tmp_path, accept, now=100).filed == 1
    assert posted == [first]
    assert read_spool_meta(tmp_path, sid)["filed_key"] == capture_key(sid, first)

    replace = os.replace
    log = _log_path(tmp_path, sid)

    def interrupt(src, dst):
        if Path(dst) == log:
            raise OSError("crash before log publish")
        replace(src, dst)

    with monkeypatch.context() as fault:
        fault.setattr(os, "replace", interrupt)
        res = write_spool_entry(tmp_path, _snapshot(sid, second))
    assert not res["written"] and res["discards"]
    mid = read_spool_meta(tmp_path, sid)
    assert mid["pending_digest"] == content_digest(second), mid
    assert read_spool_turns(tmp_path, sid) == first

    r1 = flush_spool(tmp_path, accept, now=200)
    assert r1.filed == 1 and posted == [first, first]
    done = read_spool_meta(tmp_path, sid)
    assert "pending_digest" not in done, done
    assert done["filed_key"] == capture_key(sid, first), done
    r2 = flush_spool(tmp_path, accept, now=10**12)
    assert r2.filed == 0 and r2.skipped == 1 and len(posted) == 2


def test_an_orphan_link_refusal_leaves_the_entry_byte_identical(
        tmp_path, monkeypatch):
    """#16627 review P2: the Phase-1 pending invalidation must not mutate meta
    when the divergent-log refusal promises 'the entry left byte-identical'."""
    import tortoise.capture_spool as sp

    sid = "refuse-before-phase1"
    first = [{"role": "user", "content": "version a"}]
    write_spool_entry(tmp_path, _snapshot(sid, first))
    flush_spool(
        tmp_path, lambda _p: PostOutcome(ok=True, status=200), now=100)
    meta_before = read_spool_meta(tmp_path, sid)
    assert meta_before["filed_key"] == capture_key(sid, first)
    log = sp._log_path(tmp_path, sid)
    # A torn tail makes the stored log divergent, routing the write through the
    # orphan-link refusal.
    with open(log, "a", encoding="utf-8") as fh:
        fh.write('{"role": "user", "content": "torn')
    log_bytes = log.read_bytes()

    with monkeypatch.context() as fault:
        fault.setattr(sp, "_link_log_orphan", lambda _log: None)
        res = write_spool_entry(tmp_path, _snapshot(
            sid, [*first, {"role": "assistant", "content": "new"}]))
    assert not res["written"] and res["discards"]
    assert "left byte-identical" in res["discards"][-1]["detail"]
    meta_after = read_spool_meta(tmp_path, sid)
    assert meta_after == meta_before, meta_after
    assert "pending_digest" not in meta_after, meta_after
    assert log.read_bytes() == log_bytes


def test_a_labelled_crash_after_append_still_delivers(tmp_path, monkeypatch):
    """#16627 review P2: #7708 crash-after-append recovery must apply to a
    source-identified entry too — the saved meta describes the stored prefix."""
    from tortoise.capture_spool import _meta_path

    sid = "labelled-append-crash"
    first = [{**TURNS[0], "source_id": "src-1"}]
    second = [*first, {**TURNS[1], "source_id": "src-1"}]
    write_spool_entry(tmp_path, _snapshot(sid, first))
    assert read_spool_meta(tmp_path, sid)["turns_count"] == 1

    replace = os.replace
    meta_path = _meta_path(tmp_path, sid)

    def interrupt(src, dst):
        if Path(dst) == meta_path:
            raise OSError("crash before meta publish")
        replace(src, dst)

    with monkeypatch.context() as fault:
        fault.setattr(os, "replace", interrupt)
        res = write_spool_entry(tmp_path, _snapshot(sid, second))
    assert not res["written"]
    assert read_spool_turns(tmp_path, sid) == second
    assert read_spool_meta(tmp_path, sid)["turns_count"] == 1

    posted: list[list[dict]] = []

    def accept(payload):
        posted.append(payload["conversation"])
        return PostOutcome(ok=True, status=200)

    r = flush_spool(tmp_path, accept, now=100)
    assert r.filed == 1 and posted == [second]
    done = read_spool_meta(tmp_path, sid)
    assert done["content_digest"] == content_digest(second), done
    assert done["capture_key"] == capture_key(sid, second), done
    assert done["turns_count"] == 2, done
    assert done["filed_key"] == done["capture_key"], done
    # A re-snapshot of the same turns is a no-op, so the payload is never re-POST.
    assert write_spool_entry(tmp_path, _snapshot(sid, second))["written"] is False
    r2 = flush_spool(tmp_path, accept, now=10**12)
    assert r2.filed == 0 and done["capture_key"] == capture_key(sid, second) and len(posted) == 1


def test_a_plain_422_entry_crash_after_log_publish_delivers_the_new_turns(
        tmp_path, monkeypatch):
    """#16627 review P1: Phase 1 must also cover a plain never-filed entry that
    carries an old 422 — otherwise a post-log crash strands the new turns under
    the stale terminal marker."""
    from tortoise.capture_spool import _log_path

    sid = "plain-422-replace-crash"
    first = [{"role": "user", "content": "bad payload"}]
    second = [{"role": "user", "content": "good payload"}]
    write_spool_entry(tmp_path, _snapshot(sid, first))
    flush_spool(
        tmp_path,
        lambda _p: PostOutcome(ok=False, status=422,
                               detail=json.dumps({"detail": "invalid payload"})),
        now=100,
    )
    meta_1 = read_spool_meta(tmp_path, sid)
    assert meta_1["terminal_failure"]["reason"] == "http_rejected"
    assert "filed_key" not in meta_1
    deadline = meta_1["next_attempt_at_ms"]

    replace = os.replace
    log = _log_path(tmp_path, sid)

    def interrupt(src, dst):
        replace(src, dst)
        if Path(dst) == log:
            raise OSError("crash after log publish")

    with monkeypatch.context() as fault:
        fault.setattr(os, "replace", interrupt)
        res = write_spool_entry(tmp_path, _snapshot(sid, second))
    assert not res["written"]
    mid = read_spool_meta(tmp_path, sid)
    assert mid.get("terminal_failure") is None, mid
    assert "rejected_key" not in mid, mid

    posted: list[list[dict]] = []

    def accept(payload):
        posted.append(payload["conversation"])
        return PostOutcome(ok=True, status=200)

    r = flush_spool(tmp_path, accept, now=deadline + 1)
    assert r.filed == 1 and posted == [second]


def test_legacy_policy_stop_survives_a_phase1_replacement_crash(
        tmp_path, monkeypatch):
    """#16627 review P2: a pre-PR parked 409 entry stores its marker only in
    terminal_failure; Phase 1 must carry it into the pending meta instead of
    dropping it before _sync_terminal_failure can upgrade it."""
    from tortoise.capture_spool import _log_path, _meta_path

    sid = "legacy-policy-replace"
    first = [{"role": "user", "content": "version a"}]
    second = [{"role": "user", "content": "version b"}]
    write_spool_entry(tmp_path, _snapshot(sid, first))
    flush_spool(
        tmp_path,
        lambda _p: PostOutcome(
            ok=False, status=409,
            detail=json.dumps({"detail": {
                "code": "capture_recording_disabled", "message": "disabled"}})),
        now=100,
    )
    meta = read_spool_meta(tmp_path, sid)
    assert meta["policy_stop"]["code"] == "capture_recording_disabled"
    # Rewrite it into the legacy shape: only terminal_failure carries the code.
    meta.pop("policy_stop")
    _meta_path(tmp_path, sid).write_text(json.dumps(meta), encoding="utf-8")

    replace = os.replace
    log = _log_path(tmp_path, sid)

    def interrupt(src, dst):
        replace(src, dst)
        if Path(dst) == log:
            raise OSError("crash after log publish")

    with monkeypatch.context() as fault:
        fault.setattr(os, "replace", interrupt)
        res = write_spool_entry(tmp_path, _snapshot(sid, second))
    assert not res["written"]
    mid = read_spool_meta(tmp_path, sid)
    assert mid["policy_stop"]["code"] == "capture_recording_disabled", mid
    assert mid["terminal_failure"]["code"] == "capture_recording_disabled", mid

    posted: list[dict] = []
    r = flush_spool(
        tmp_path,
        lambda p: posted.append(p) or PostOutcome(ok=True, status=200),
        now=200,
    )
    assert r.terminal == 1 and posted == []


def test_a_plain_unfiled_replacement_crash_after_log_still_delivers(
        tmp_path, monkeypatch):
    """#16627 review P2 (a): a plain, UNFILED non-append replacement (branch /
    compaction / window shift) must also write the Phase-1 intent marker before
    the log replace. A crash between the log replace and the meta write
    otherwise leaves meta at the old digest while the log holds the new turns,
    and the pre-POST guard retains the entry forever instead of delivering it."""
    from tortoise.capture_spool import _log_path

    sid = "plain-replacement-crash"
    first = [{"role": "user", "content": "version a"},
             {"role": "assistant", "content": "reply a"}]
    second = [{"role": "user", "content": "version b"}]  # compaction => replacement
    write_spool_entry(tmp_path, _snapshot(sid, first))
    before = read_spool_meta(tmp_path, sid)
    assert before["capture_key"] == capture_key(sid, first)
    assert not before.get("filed_key")

    replace = os.replace
    log = _log_path(tmp_path, sid)

    def interrupt(src, dst):
        replace(src, dst)
        if Path(dst) == log:
            raise OSError("crash after log publish")

    with monkeypatch.context() as fault:
        fault.setattr(os, "replace", interrupt)
        res = write_spool_entry(tmp_path, _snapshot(sid, second))
    assert not res["written"] and res["discards"]
    assert read_spool_turns(tmp_path, sid) == second

    posted: list[list[dict]] = []

    def accept(payload):
        posted.append(payload["conversation"])
        return PostOutcome(ok=True, status=200)

    r = flush_spool(tmp_path, accept, now=100)
    assert r.filed == 1 and posted == [second]
    done = read_spool_meta(tmp_path, sid)
    assert "pending_digest" not in done, done
    assert done["content_digest"] == content_digest(second), done
    assert done["capture_key"] == capture_key(sid, second), done
    assert done["turns_count"] == len(second), done
    assert done["filed_key"] == capture_key(sid, second), done
    r2 = flush_spool(tmp_path, accept, now=10**12)
    assert r2.filed == 0 and r2.skipped == 1 and len(posted) == 1
    # A later identical snapshot is a no-op (meta already describes the filed
    # content), never an extra POST.
    write_spool_entry(tmp_path, _snapshot(sid, second))
    r3 = flush_spool(tmp_path, accept, now=10**13)
    assert r3.filed == 0 and len(posted) == 1


def test_a_crash_after_append_reconciles_the_meta_identity(tmp_path, monkeypatch):
    """#16627 review P2: after a crash-after-append the CAS must reconcile the
    meta to the delivered turns (digest/key/count), or the next snapshot sees a
    stale meta identity and re-POSTs an already-filed capture."""
    from tortoise.capture_spool import _meta_path

    sid = "labelled-append-reconcile"
    first = [{**TURNS[0], "source_id": "src-1"}]
    second = [*first, {**TURNS[1], "source_id": "src-1"}]
    write_spool_entry(tmp_path, _snapshot(sid, first))

    replace = os.replace
    meta_path = _meta_path(tmp_path, sid)

    def interrupt(src, dst):
        if Path(dst) == meta_path:
            raise OSError("crash before meta publish")
        replace(src, dst)

    with monkeypatch.context() as fault:
        fault.setattr(os, "replace", interrupt)
        assert not write_spool_entry(tmp_path, _snapshot(sid, second))["written"]
    assert read_spool_turns(tmp_path, sid) == second
    assert read_spool_meta(tmp_path, sid)["content_digest"] == content_digest(first)

    posted: list[list[dict]] = []

    def accept(payload):
        posted.append(payload["conversation"])
        return PostOutcome(ok=True, status=200)

    assert flush_spool(tmp_path, accept, now=100).filed == 1
    assert posted == [second]
    done = read_spool_meta(tmp_path, sid)
    assert done["content_digest"] == content_digest(second), done
    assert done["capture_key"] == capture_key(sid, second), done
    assert done["turns_count"] == len(second), done
    assert done["filed_key"] == capture_key(sid, second), done

    write_spool_entry(tmp_path, _snapshot(sid, second))
    assert flush_spool(tmp_path, accept, now=10**12).filed == 0
    assert posted == [second]


def test_a_503_stays_deferred_even_when_the_session_is_durable(monkeypatch):
    """503 is `retry` to the classifier but is in the RECORDED no-receipt set,
    and the drain applies the same exclusion as `_confirm_already_captured` so
    the two paths cannot drift. The cost is a deferral, never a loss — the
    entry is kept and re-posted (see #4925 for the standing question).

    MUTATION THAT REDS THIS: drop `outcome.status == 503` from `_refused` —
    the drain files a 503 it is supposed to keep deferring.
    """
    import io
    from urllib.error import HTTPError

    from tortoise.__main__ import _session_post

    payload = {"session_id": "s-503", "harness": "codex",
               "conversation": [{"role": "user", "content": "hi"}]}

    class _Detail(io.BytesIO):
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def _open(req, timeout=None):
        if req.get_method() == "POST":
            raise HTTPError(req.full_url, 503, "unavailable", None,
                            io.BytesIO(b'{"detail":"Service Unavailable"}'))
        sid = req.full_url.rsplit("/", 1)[-1]
        detail = {"id": sid, "extracted": 2, "turn_points": [
            {"id": f"{sid}_t{i}", "role": t["role"], "content": t["content"]}
            for i, t in enumerate(payload["conversation"])]}
        return _Detail(json.dumps(detail).encode("utf-8"))

    monkeypatch.setattr("urllib.request.urlopen", _open)
    out = _session_post("k", "https://api.example")(payload)

    assert out.ok is False and out.status == 503, out


def test_an_unextracted_confirmation_is_reported_not_silent(monkeypatch):
    """#4188/#1529: a confirmed capture whose memory points were never minted
    must not print an unqualified success. The confirming outcome carries the
    keyless-mode marker so the caller's existing disclosure fires.

    MUTATION THAT REDS THIS: return `body={"confirmed": verdict}` without
    `extraction_mode` — the information is lost before the caller sees it.
    """
    import io
    from urllib.error import HTTPError

    from tortoise.__main__ import _session_post
    from tortoise.sdk import _CAPTURE_NO_PROVIDER_MODE

    payload = {"session_id": "s-keyless", "harness": "codex",
               "conversation": [{"role": "user", "content": "hi"}]}

    class _Detail(io.BytesIO):
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def _open(req, timeout=None):
        if req.get_method() == "POST":
            raise HTTPError(req.full_url, 504, "refused", None,
                            io.BytesIO(b'{"detail":"wait budget exceeded"}'))
        sid = req.full_url.rsplit("/", 1)[-1]
        detail = {"id": sid, "extracted": 0,
                  "turn_points": [
                      {"id": f"{sid}_t{i}", "role": t["role"],
                       "content": t["content"]}
                      for i, t in enumerate(payload["conversation"])]}
        return _Detail(json.dumps(detail).encode("utf-8"))

    monkeypatch.setattr("urllib.request.urlopen", _open)
    out = _session_post("k", "https://api.example")(payload)

    assert out.ok is True, out
    assert out.body["confirmed"] == "unextracted", out.body
    assert out.body["extraction_mode"] == _CAPTURE_NO_PROVIDER_MODE, out.body


def test_cli_reports_and_excludes_non_conversational_turns(tmp_path, monkeypatch, capsys):
    """`System:` lines are excluded by POLICY (the Pi leg does the same at
    capture) — and the exclusion is REPORTED. Silently posting fewer turns than
    the spool digest covers is the loss this issue removes.

    MUTATION THAT REDS THIS: drop the role filter+note → a system turn is
    posted (and counted) as if it were conversational.
    """
    import tortoise.__main__ as cli

    _isolate(monkeypatch, tmp_path)
    transcript = tmp_path / "t.claude.jsonl"
    transcript.write_text(
        "System: you are a helpful agent\nUser: hi\nAssistant: hello\n", encoding="utf-8")
    posted: list[dict] = []

    def good_post(api_key, api_url):
        def handle(payload):
            posted.append(payload)
            return PostOutcome(ok=True, status=200, body={"session_id": payload["session_id"]})
        return handle

    monkeypatch.setattr(cli, "_session_post", good_post)
    assert cli.main(["session", "capture", "--file", str(transcript),
                     "--session-id", "sess-sys"]) == 0

    roles = [t["role"] for t in posted[0]["conversation"]]
    assert "system" not in roles, "non-conversational roles are not filed"
    assert roles == ["user", "assistant"]
    _out, err = capsys.readouterr()
    assert "non-conversational" in err, "the exclusion must be reported, not silent"


def test_the_derived_session_id_fits_the_server_max_length(tmp_path, monkeypatch):
    """The legacy no-`--session-id` path derives `<stem>-<digest12>`. The server
    declares `session_id: ... max_length=256`; an over-long id was a 422 → a
    PERMANENT discard of the whole capture. The stem is truncated to fit.

    MUTATION THAT REDS THIS: remove the `[:240]` truncation → the id is 262
    chars.
    """
    import tortoise.__main__ as cli

    _isolate(monkeypatch, tmp_path)
    long_stem = "x" * 249            # 249 + len(".jsonl") = 255: the fs maximum
    transcript = tmp_path / f"{long_stem}.jsonl"
    transcript.write_text("User: hi\nAssistant: hello\n", encoding="utf-8")
    posted: list[dict] = []

    def good_post(api_key, api_url):
        def handle(payload):
            posted.append(payload)
            return PostOutcome(ok=True, status=200, body={"session_id": payload["session_id"]})
        return handle

    monkeypatch.setattr(cli, "_session_post", good_post)
    assert cli.main(["session", "capture", "--file", str(transcript)]) == 0
    sid = posted[0]["session_id"]
    assert len(sid) <= 256, f"session_id {len(sid)} chars exceeds the server's max_length=256"
    assert sid.startswith("x" * 240) and len(sid) == 253


def test_cli_reports_a_backoff_skip_as_deferred_not_already_filed(tmp_path, monkeypatch, capsys):
    """A capture skipped because it is inside its backoff window is REPORTED as
    deferred. Calling it "already filed" is a lie that hides a pending retry.

    MUTATION THAT REDS THIS: drop the meta inspection → prints "already filed".
    """
    import tortoise.__main__ as cli

    _isolate(monkeypatch, tmp_path)
    transcript = tmp_path / "t.claude.jsonl"
    transcript.write_text("User: hi\nAssistant: yo\n", encoding="utf-8")
    monkeypatch.setattr(
        cli, "_session_post",
        lambda k, u: (lambda payload: PostOutcome(ok=False, status=503, detail="upstream down")),
    )
    assert cli.main(["session", "capture", "--file", str(transcript),
                     "--session-id", "sess-b"]) == 0
    capsys.readouterr()  # discard the first report

    assert cli.main(["session", "capture", "--file", str(transcript),
                     "--session-id", "sess-b"]) == 0
    out, err = capsys.readouterr()
    assert "already filed" not in out, "a pending retry is not 'already filed'"
    assert "backoff" in err, "the reason for the skip must be named"


def test_abandoned_temp_files_are_swept(tmp_path):
    """A killed process leaves `*.tmp-<pid>` scratch files that match neither the
    meta glob nor the entry byte count — they would never be pruned and could
    grow the spool past its ceiling forever.

    MUTATION THAT REDS THIS: remove the `_sweep_stale_temp_files(root)` call.
    """
    entries = tmp_path / "entries"
    entries.mkdir(parents=True, exist_ok=True)
    stale = entries / "x.meta.json.tmp-99999"
    stale.write_text("{", encoding="utf-8")
    old = time.time() - 10_000
    os.utime(stale, (old, old))

    write_spool_entry(tmp_path, _snapshot("sweep"))
    assert not stale.exists(), "an abandoned temp file must be swept"


def test_cli_spool_writes_the_spool_and_NEVER_touches_the_network(tmp_path, monkeypatch):
    """`session spool` is the per-turn CHEAP capture: durable, no network.

    MUTATION THAT REDS THIS: make `_cmd_session_spool` file the entry (call
    flush) → the exploding transport fires.
    """
    import tortoise.__main__ as cli

    _isolate(monkeypatch, tmp_path)
    transcript = tmp_path / "t.claude.jsonl"
    transcript.write_text("User: hi\nAssistant: hello\n", encoding="utf-8")

    def exploding_post(api_key, api_url):
        def handle(payload):  # pragma: no cover - must never be called
            raise AssertionError("session spool must not touch the network")
        return handle

    monkeypatch.setattr(cli, "_session_post", exploding_post)
    assert cli.main(["session", "spool", "--file", str(transcript),
                     "--session-id", "sess-turn"]) == 0

    meta = read_spool_meta(tmp_path / "spool", "sess-turn")
    assert meta is not None, "the turn must be durable in the spool"
    assert meta.get("filed_key") is None, "spooling must not mark the entry filed"
    assert read_spool_turns(tmp_path / "spool", "sess-turn") == [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "hello"},
    ]


def test_cli_spool_marks_an_over_cap_turn_with_its_true_total(tmp_path, monkeypatch):
    """#4897 review round 15, P3: the spool leg's per-turn clip is PINNED.

    `_spool_transcript` (the spool write behind `session spool` / `session
    capture`) clips through the SDK's ONE definition
    (`_clip_capture_turn_content`). Reverting it to a bare
    `t["content"][:5000]` left the WHOLE suite green: the spool then held a
    silently cut turn with no marker and no true total — exactly the defect
    #4897 exists to end, on the durable path whose entire job is to survive an
    interrupted session and be replayed later.

    MUTATION THAT REDS THIS: replace the clip in `_spool_transcript` with
    `t["content"][:5000]` (or drop the clip entirely) — the marker assertion
    fails.
    """
    import tortoise.__main__ as cli
    from tortoise.sdk import (
        _CAPTURE_TRUNCATION_SENTINEL,
        _CAPTURE_TURN_CAP,
        _capture_truncation_marker,
    )

    _isolate(monkeypatch, tmp_path)
    over = _CAPTURE_TURN_CAP + 1234
    long = "a" * over
    transcript = tmp_path / "t.claude.jsonl"
    transcript.write_text(f"User: hi\nAssistant: {long}\n", encoding="utf-8")

    def exploding_post(api_key, api_url):
        def handle(payload):  # pragma: no cover - must never be called
            raise AssertionError("session spool must not touch the network")
        return handle

    monkeypatch.setattr(cli, "_session_post", exploding_post)
    assert cli.main(["session", "spool", "--file", str(transcript),
                     "--session-id", "sess-mark"]) == 0

    turns = read_spool_turns(tmp_path / "spool", "sess-mark")
    long_turn = next(t for t in turns if t["role"] == "assistant")
    assert _CAPTURE_TRUNCATION_SENTINEL in long_turn["content"], (
        "the spool stored a silently cut turn: "
        f"{long_turn['content'][-60:]!r}")
    assert _capture_truncation_marker(over) in long_turn["content"], (
        "the marker must carry the turn's TRUE length, not the window width")
    assert len(long_turn["content"]) == _CAPTURE_TURN_CAP


def test_an_interrupted_claude_session_is_recovered_without_session_end(tmp_path, monkeypatch):
    """The Claude-leg acceptance, WITHOUT assuming `session capture` ever ran.

    An interrupted / killed session runs NO SessionEnd. What DID run is the
    per-turn `UserPromptSubmit` hook → `session spool`. This proves that path
    alone leaves a recoverable session: the next opportunity drains it.

    MUTATION THAT REDS THIS: remove the spool write from `_cmd_session_spool`
    (nothing to replay) → the drain files zero.
    """
    import tortoise.__main__ as cli

    _isolate(monkeypatch, tmp_path)
    transcript = tmp_path / "t.claude.jsonl"
    transcript.write_text(
        "User: we decided to ship the spool\nAssistant: agreed\n", encoding="utf-8")

    # 1. The per-turn hook fires while the session is live (no network).
    monkeypatch.setattr(
        cli, "_session_post",
        lambda k, u: (lambda p: (_ for _ in ()).throw(AssertionError("no network per turn"))),
    )
    assert cli.main(["session", "spool", "--file", str(transcript),
                     "--session-id", "sess-interrupted"]) == 0

    # 2. The process dies. No SessionEnd, no capture — only the spool.
    assert read_spool_meta(tmp_path / "spool", "sess-interrupted").get("filed_key") is None

    # 3. The next opportunity (SessionStart drain) files exactly once.
    posted: list[dict] = []

    def good_post(api_key, api_url):
        def handle(payload):
            posted.append(payload)
            return PostOutcome(ok=True, status=200, body={"session_id": payload["session_id"]})
        return handle

    monkeypatch.setattr(cli, "_session_post", good_post)
    assert cli.main(["session", "drain"]) == 0
    assert [p["session_id"] for p in posted] == ["sess-interrupted"]
    assert posted[0]["conversation"] == [
        {"role": "user", "content": "we decided to ship the spool"},
        {"role": "assistant", "content": "agreed"},
    ]


def test_the_turn_hook_really_invokes_session_spool(tmp_path):
    """Execution, not grep: `session-turn.sh` (the UserPromptSubmit hook) calls
    `session spool` with the transcript and the harness session id, and writes
    NOTHING to stdout (UserPromptSubmit stdout is injected into the prompt).

    MUTATION THAT REDS THIS: delete the `session spool` call from
    session-turn.sh — OR delete the shipped session-turn.sh itself. This repo
    SHIPS the hook, so a missing file is a FAILURE, not a skip.
    """
    assert SESSION_TURN.exists(), (
        "tortoise/claude-hooks/session-turn.sh must ship — it is the per-turn "
        "capture mechanism of record")
    log = tmp_path / "calls.log"
    bindir = _mock_cli(tmp_path, log)
    transcript = tmp_path / "s.jsonl"
    transcript.write_text(
        '{"message": {"role": "user", "content": "hi"}}\n'
        '{"message": {"role": "assistant", "content": "hello"}}\n', encoding="utf-8")

    env = dict(os.environ)
    env["PATH"] = f"{bindir}:{env.get('PATH', '')}"
    env.pop("TORTOISE_SRC_DIR", None)
    hook_input = json.dumps({"session_id": "sess-hook", "transcript_path": str(transcript)})
    r = subprocess.run(["bash", str(SESSION_TURN)], input=hook_input, capture_output=True,
                       text=True, env=env, timeout=60)
    assert r.returncode == 0, r.stderr
    assert r.stdout == "", "UserPromptSubmit stdout is injected into the prompt — keep it empty"

    calls = log.read_text() if log.exists() else ""
    assert "session spool" in calls, f"the per-turn capture must spool (calls: {calls!r})"
    assert "--harness claude" in calls
    assert "sess-hook" in calls, "the harness session id is the idempotency key"


def test_the_turn_hook_is_registered_for_UserPromptSubmit(tmp_path):
    """The installer must register the third hook, or the cheap capture never
    runs on a fresh install.

    MUTATION THAT REDS THIS: drop the session-turn.sh HookScriptSpec.
    """
    from tortoise.hook_install import get_layout

    specs = {s.name: s for s in get_layout("claude").scripts}
    assert "session-turn.sh" in specs, "the per-turn hook must ship in the layout"
    assert specs["session-turn.sh"].event == "UserPromptSubmit"


def test_the_cas_compares_the_POSTED_turns_not_the_stale_meta(tmp_path):
    """A writer killed between its log append and its meta write leaves the meta
    digest STALE. Comparing the on-disk meta to the pre-POST meta (the old
    behaviour) stamped `filed_key` even though the appended turn had never been
    posted — and every later flush short-circuits on the filed key, so its
    filing was lost forever with no discard record.

    MUTATION THAT REDS THIS: compare
    `on_disk.get("content_digest") == meta.get("content_digest")`.
    """
    from tortoise.capture_spool import _log_path

    write_spool_entry(tmp_path, _snapshot("sess-cas", turns=TURNS[:1]))
    posted: list[list] = []

    def racing_post(payload):
        posted.append(payload["conversation"])
        # The concurrent writer appends to the LOG only, then dies.
        with _log_path(tmp_path, "sess-cas").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(TURNS[1], ensure_ascii=False) + "\n")
        return PostOutcome(ok=True)

    flush_spool(tmp_path, racing_post, now=1000.0)
    assert posted == [TURNS[:1]], "first opportunity posts what it read"
    after = read_spool_meta(tmp_path, "sess-cas")
    assert after.get("filed_key") is None, (
        "content that was never posted must not be marked filed")
    assert len(read_spool_turns(tmp_path, "sess-cas")) == 2

    # The next opportunity posts the FULL conversation, exactly once.
    server = _Server()
    flush_spool(tmp_path, server.post, now=2000.0)
    assert server.sessions["sess-cas"]["conversation"] == TURNS[:2]


def test_an_unreadable_turn_log_discards_with_a_reason_instead_of_crashing(tmp_path):
    """`session drain` documents "always exits 0"; an unreadable log (EACCES, a
    directory in its place) must become a RECORDED, KEPT entry, not an exception
    escaping the hook and not an unlink — the path may be the only copy of the
    transcript (#7708).

    MUTATION THAT REDS THIS: drop the `except OSError` around the log read.
    """
    from tortoise.capture_spool import _log_path

    write_spool_entry(tmp_path, _snapshot("sess-dir"))
    log = _log_path(tmp_path, "sess-dir")
    log.unlink()
    log.mkdir()  # IsADirectoryError on read

    summary = flush_spool(tmp_path, _Server().post, now=1000.0)
    assert summary.attempted == 0, "a log that cannot be read is not attempted"
    assert summary.discarded[-1]["reason"] == "transcript_torn"
    assert read_discards(tmp_path)[-1]["reason"] == "transcript_torn"
    # The entry is KEPT (recorded + terminal), never unlinked: a present log that
    # cannot be read must not become data loss.
    assert summary.lost == [], "a read failure must not read as a loss"
    assert read_spool_meta(tmp_path, "sess-dir").get("terminal_failure")


# ── (14) Cycle-4 review P1/P2 fixes ────────────────────────────────────────


def test_drain_never_files_the_live_session(tmp_path):
    """`session drain` runs at SessionStart — the session that is LIVE right
    now must not be filed. `--resume` / `/clear` / a compaction reuses the
    session id, so a mid-conversation capture of the live session is already on
    the spool; filing it makes the server REPLAY it (extraction is skipped once
    a session exists), storing the session while permanently losing its
    extraction. OTHER sessions on the spool are still filed.

    MUTATION THAT REDS THIS: ignore `exclude_session_id` in `flush_spool`.
    """
    root = tmp_path
    write_spool_entry(root, _snapshot("live-resumed"))
    write_spool_entry(root, _snapshot("interrupted-other"))
    server = _Server()
    summary = flush_spool(root, server.post, now=1000.0,
                          exclude_session_id="live-resumed")
    assert sorted(server.sessions) == ["interrupted-other"], (
        "the live session must be left for its own final flush")
    assert summary.held_back == 1, "the hold-back must be counted, not silent"
    assert summary.filed == 1
    # The live entry is untouched — still unfiled, still on the spool.
    assert read_spool_meta(root, "live-resumed").get("filed_key") is None
    assert read_spool_turns(root, "live-resumed") == TURNS

    # ...and it IS filed once its own final flush runs without the exclusion.
    summary = flush_spool(root, server.post, now=2000.0)
    assert sorted(server.sessions) == ["interrupted-other", "live-resumed"]
    assert summary.filed == 1


def test_cli_drain_accepts_exclude_session_id(tmp_path, monkeypatch, capsys):
    """The hook reaches the exclusion through the CLI flag.

    MUTATION THAT REDS THIS: drop `--exclude-session-id` from the parser (or
    stop forwarding it to `_cmd_session_drain`) → the live session is filed.
    """
    from tortoise import __main__ as cli

    # #3615: the drain TRANSMITS, so it requires explicit consent.
    monkeypatch.setenv("TORTOISE_CAPTURE", "1")
    from tortoise.capture_spool import key_fingerprint
    _d = {"endpoint": "http://test", "org_id": None, "graph_id": None}
    _fp = key_fingerprint("test-key")
    write_spool_entry(tmp_path, _snapshot("live-resumed", destination=_d, credential_fingerprint=_fp))
    write_spool_entry(tmp_path, _snapshot("interrupted-other", destination=_d, credential_fingerprint=_fp))
    server = _Server()
    monkeypatch.setattr("tortoise.capture_spool.spool_dir", lambda: tmp_path)
    monkeypatch.setattr(cli, "_resolve_config_path",
                        lambda *a, **k: (None, {}, "test-key", "http://test"))
    monkeypatch.setattr(cli, "_session_post", lambda *a, **k: server.post)
    assert cli.main(["session", "drain", "--exclude-session-id", "live-resumed"]) == 0
    assert sorted(server.sessions) == ["interrupted-other"]


def test_session_start_passes_the_live_session_id_to_the_drain(tmp_path):
    """Execution, not grep: the hook reads `session_id` from the hook JSON on
    stdin and forwards it to the backgrounded drain.

    MUTATION THAT REDS THIS: drop the `(cat)` stdin read (or the
    `--exclude-session-id` argument) from session-start.sh.
    """
    if not SESSION_START.exists():
        pytest.fail("session-start.sh must ship with the repo")
    log = tmp_path / "calls.log"
    env = _hermetic_hook_env(tmp_path, _mock_cli(tmp_path, log))
    r = subprocess.run(
        ["bash", str(SESSION_START)],
        input=json.dumps({"session_id": "live-from-stdin",
                          "transcript_path": "/tmp/t.jsonl"}),
        capture_output=True, text=True, env=env, timeout=60,
    )
    assert r.returncode == 0, r.stderr
    deadline = time.time() + 10
    calls = ""
    while time.time() < deadline:
        calls = log.read_text() if log.exists() else ""
        if "session drain" in calls:
            break
        time.sleep(0.05)
    assert "session drain --exclude-session-id live-from-stdin" in calls, (
        f"the drain must be told which session is LIVE (calls: {calls!r})")


def test_spool_works_without_any_credentials(tmp_path, monkeypatch):
    """The per-turn cheap capture is LOCAL: it must work on an install with no
    hosted credentials, or the mechanism of record is a no-op for every
    local-only user (the Pi leg needs no key either).

    MUTATION THAT REDS THIS: move the `session_cmd == "spool"` dispatch back
    below the `api_key is None` gate.
    """
    from tortoise import __main__ as cli

    transcript = tmp_path / "t.claude.jsonl"
    transcript.write_text("User: hi\nAssistant: hello\n", encoding="utf-8")
    _isolate(monkeypatch, tmp_path)
    monkeypatch.setattr(cli, "_resolve_config_path",
                        lambda *a, **k: (_ for _ in ()).throw(
                            AssertionError("spool must not resolve credentials")))
    monkeypatch.delenv("TORTOISE_API_KEY", raising=False)
    assert cli.main(["session", "spool", "--file", str(transcript)]) == 0
    entries = list((tmp_path / "spool" / "entries").glob("*.meta.json"))
    assert len(entries) == 1, "the per-turn capture really wrote an entry"


def test_per_turn_snapshots_accumulate_in_one_entry(tmp_path, monkeypatch):
    """A growing transcript snapshotted on every turn must address ONE spool
    entry, not one per snapshot (which files as N sessions = N extractions).

    MUTATION THAT REDS THIS: derive the fallback id from the CONTENT
    (`content_digest(turns)`) instead of the transcript path.
    """
    from tortoise import __main__ as cli
    from tortoise.capture_spool import list_spool_metas, read_spool_turns

    root = tmp_path / "spool"
    transcript = tmp_path / "abc-123.claude.jsonl"
    _isolate(monkeypatch, tmp_path)

    def spool(text: str) -> None:
        transcript.write_text(text, encoding="utf-8")
        assert cli.main(["session", "spool", "--file", str(transcript)]) == 0

    short = "User: hi\nAssistant: yo\n"
    spool(short)
    metas, _ = list_spool_metas(root)
    assert len(metas) == 1
    sid = metas[0]["session_id"]
    assert sid.startswith("abc-123.claude-"), (
        "the derived id is anchored to the TRANSCRIPT, so it is stable")

    spool(short + "User: and one more turn\nAssistant: ok\n")
    metas2, _ = list_spool_metas(root)
    assert [m["session_id"] for m in metas2] == [sid], (
        f"two snapshots of one conversation must share ONE entry: {metas2}")
    assert read_spool_turns(root, sid) == [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "yo"},
        {"role": "user", "content": "and one more turn"},
        {"role": "assistant", "content": "ok"},
    ], "and the entry must hold the LATEST, longer snapshot"


def test_a_discard_records_its_reason_before_removing_the_files(tmp_path):
    """The ledger line is the contract. `record_discard` must be called BEFORE
    the entry files are unlinked, so a kill between the two can never lose an
    unfiled capture silently.

    MUTATION THAT REDS THIS: swap the two statements in `_discard_entry`
    (unlink first) → the observed sequence has no record at unlink time.
    """
    from tortoise import capture_spool as sp

    order: list[str] = []
    real_record, real_remove = sp.record_discard, sp._remove_entry_files
    sp.record_discard = lambda root, rec: (order.append("record"),
                                           real_record(root, rec))[1]
    sp._remove_entry_files = lambda root, sid: (order.append("remove"),
                                                real_remove(root, sid))[1]
    try:
        write_spool_entry(tmp_path, _snapshot("sess-oversize"))
        meta = read_spool_meta(tmp_path, "sess-oversize")
        sp._discard_entry(tmp_path, meta, "oversize", "bounded by bytes")
    finally:
        sp.record_discard, sp._remove_entry_files = real_record, real_remove
    assert order == ["record", "remove"], (
        f"the reason must be durable BEFORE the data is removed: {order}")


def test_a_malformed_http_response_defers_instead_of_crashing_the_drain(
        tmp_path, monkeypatch):
    """`http.client.HTTPException` (BadStatusLine / IncompleteRead / LineTooLong
    / InvalidURL) derives from Exception, NOT OSError: a proxy or LB with a
    malformed status line must DEFER the capture, not abort the drain loop and
    strand every entry sorted after it.

    MUTATION THAT REDS THIS: drop the `except HTTPException` arm.
    """
    from http.client import BadStatusLine

    from tortoise import __main__ as cli

    def boom(*a, **k):
        raise BadStatusLine("garbage")

    monkeypatch.setattr("urllib.request.urlopen", boom)
    outcome = cli._session_post("k", "http://x")("payload")
    assert outcome.ok is False and outcome.status is None, (
        "a malformed response is a transient/unknown failure → defer")
    assert "malformed response" in outcome.detail


def test_pi_leg_flush_survives_an_unreadable_turn_log():
    """The Pi leg's ledger must record, not throw: an unreadable turn log (a
    DIRECTORY in the log's place) previously escaped `readFileSync` and aborted
    `flushSpool`, permanently wedging every later session's filing.

    MUTATION THAT REDS THIS: restore the unguarded `readFileSync` in
    `readSpoolTurns` (or `existsSync`-only guard).
    """
    script = r'''
import { mkdirSync, mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { entryKey, flushSpool, readDiscards, writeSpoolEntry } from "./tortoise/pi-hooks/tortoise-capture.ts";
const dir = mkdtempSync(join(tmpdir(), "spool-red-"));
const snap = (sessionId, content) => ({
  sessionId,
  source: "t.jsonl",
  machineId: "m",
  turns: [{ role: "user", content }],
});
writeSpoolEntry(dir, snap("aaa-broken", "first"));
// Replace the turn log with a DIRECTORY: readFileSync throws EISDIR.
const brokenLog = join(dir, "entries", `${entryKey("aaa-broken")}.turns.jsonl`);
rmSync(brokenLog);
mkdirSync(brokenLog);
writeSpoolEntry(dir, snap("zzz-good", "second"));
const posted = [];
const doFetch = (_url, init) => {
  posted.push(JSON.parse(init.body).session_id);
  return Promise.resolve({ ok: true, status: 200, json: async () => ({}) });
};
await flushSpool({ apiUrl: "http://x", apiKey: "k" }, { dir, fetchImpl: doFetch });
console.log(JSON.stringify({ posted, discards: readDiscards(dir).map(d => d.reason) }));
'''
    node = _node_that_can_strip_ts()
    proc = subprocess.run([node, "--experimental-strip-types", "--input-type=module",
                           "-e", script], cwd=str(REPO), capture_output=True,
                          text=True, timeout=120)
    assert proc.returncode == 0, f"flushSpool must not throw: {proc.stderr}"
    out = json.loads(proc.stdout.strip().splitlines()[-1])
    assert "zzz-good" in out["posted"], (
        f"a corrupt entry must not wedge later sessions: {out}")
    assert "transcript_torn" in out["discards"], (
        f"the unreadable entry must be recorded, not dropped: {out}")


# ── (15) Cycle-5 review fixes (P2/P3) ──────────────────────────────────────


def test_an_unlistable_spool_is_recorded_not_reported_as_empty(tmp_path):
    """A mode-000 `entries/` directory is `is_dir() is True` and `Path.glob`
    SWALLOWS the EACCES its scandir hits, so the listing looked empty: the drain
    reported "nothing to file" forever for a spool it could not read, with no
    ledger line. An unreadable spool must be RECORDED.

    MUTATION THAT REDS THIS: restore `if not d.is_dir(): return ...` +
    `d.glob(...)` (drop the `os.scandir` guard).
    """
    write_spool_entry(tmp_path, _snapshot("sess-hidden"))
    entries = tmp_path / "entries"
    entries.chmod(0o000)
    try:
        summary = flush_spool(tmp_path, _Server().post, now=1000.0)
    finally:
        entries.chmod(0o700)
    assert [d["reason"] for d in summary.discarded] == ["spool_unreadable"], (
        "a spool we cannot read is not an empty spool")
    assert read_discards(tmp_path)[-1]["reason"] == "spool_unreadable", (
        "and the reason is durable in the ledger, not just a console line")


def test_an_unreadable_transcript_is_recorded_and_spool_still_exits_0(tmp_path,
                                                                    monkeypatch,
                                                                    capsys):
    """The per-turn capture is the mechanism of record: a non-UTF-8 (or
    unreadable) transcript must not raise a traceback out of `session spool`,
    and the failure must be recorded — not merely printed.

    MUTATIONS THAT RED THIS: drop the `(OSError, UnicodeDecodeError)` guard →
    the traceback escapes (rc != 0); `return 1` instead of 0 → the contract
    "always exits 0" is broken.
    """
    from tortoise import __main__ as cli

    _isolate(monkeypatch, tmp_path)
    transcript = tmp_path / "bad.jsonl"
    transcript.write_bytes(b"User: hi\n\xff\xfe not utf-8\n")
    assert cli.main(["session", "spool", "--file", str(transcript)]) == 0
    err = capsys.readouterr().err
    assert "unreadable" in err, "the failure must be reported on stderr"
    assert read_discards(tmp_path / "spool")[-1]["reason"] == "transcript_unreadable", (
        "and recorded in the ledger")


def test_session_spool_exits_zero_when_the_entry_cannot_be_written(tmp_path,
                                                                  monkeypatch):
    """A PERMANENT failure (the entry cannot be written / is discarded WITH a
    reason) is reported and recorded but STILL exits 0: this runs on every user
    prompt, and a non-zero exit would let a caller treat a completed capture as a
    failure.

    MUTATION THAT REDS THIS: `return 1` on the not-written branch.
    """
    from tortoise import __main__ as cli
    from tortoise import capture_spool as sp

    _isolate(monkeypatch, tmp_path)
    monkeypatch.setattr(
        sp, "write_spool_entry",
        lambda root, snapshot, bounds=None: {
            "written": False, "bytes": 0,
            "discards": [{"reason": "entry_too_large", "detail": "bound"}],
        })
    transcript = tmp_path / "t.claude.jsonl"
    transcript.write_text("User: hi\nAssistant: hello\n", encoding="utf-8")
    assert cli.main(["session", "spool", "--file", str(transcript)]) == 0, (
        "a capture that could not be written is not a non-zero exit")


def test_session_drain_exits_zero_with_no_config_and_with_a_corrupt_config(
        tmp_path, monkeypatch):
    """`session drain` is backgrounded from SessionStart, so it must exit 0 when
    there is nothing it can do — no config, or a CORRUPT one.

    MUTATION THAT REDS THIS: drop the `_cmd_session_drain_best_effort` hoist so
    the drain falls through to the `api_key is None` gate (exit 1) / the
    `_ConfigError` handler (exit 1).
    """
    from tortoise import __main__ as cli

    monkeypatch.setattr(cli, "_resolve_config_path",
                        lambda *a, **k: (None, {}, None, None))
    assert cli.main(["session", "drain"]) == 0, "no config is not an error"

    def corrupt(*a, **k):
        raise cli._ConfigError(str(tmp_path / "credentials.json"))

    monkeypatch.setattr(cli, "_resolve_config_path", corrupt)
    assert cli.main(["session", "drain"]) == 0, "a corrupt config is not an error"


def test_an_over_bound_entry_is_RETAINED_and_marked_terminal_not_unlinked(tmp_path):
    """capture-loss residual 5: `entry_too_large` was the ONE branch that
    deleted a PREVIOUSLY SPOOLED entry. A small, perfectly fileable conversation
    (1032 bytes in the reviewer's reproduction) was destroyed by a single
    oversized turn — below every OTHER ceiling, with nothing to show for it but a
    ledger line. The turn log is the only copy of a conversation that never
    reached the graph, so it is RECORDED and KEPT, marked terminal exactly like a
    permanent HTTP refusal (`_quarantine_entry`, #7708), and never retried.

    MUTATION THAT REDS THIS: restore `_discard_entry(...)` (or any
    `_remove_entry_files` call) in the over-bound branch -> the log and meta are
    gone and `entry_too_large` reads as a loss again.
    """
    from tortoise import capture_spool as sp

    log_path = sp._log_path(tmp_path, "sess-big")
    write_spool_entry(tmp_path, _snapshot("sess-big"))
    before = read_spool_turns(tmp_path, "sess-big")
    assert before, "the small conversation really is on disk first"

    result = sp.write_spool_entry(
        tmp_path,
        _snapshot("sess-big", turns=[*TURNS, {"role": "user", "content": "more"}]),
        bounds=sp.Bounds(max_entry_bytes=1))

    assert result["written"] is False
    assert result["discards"][-1]["reason"] == "entry_too_large"
    # The capture SURVIVES — bytes and all.
    assert read_spool_meta(tmp_path, "sess-big") is not None, "the meta is KEPT"
    assert log_path.stat().st_size > 0, "the turn log is KEPT"
    assert read_spool_turns(tmp_path, "sess-big") == before, "content is untouched"
    # …and is terminal, so the drain neither retries nor re-POSTs it.
    meta = read_spool_meta(tmp_path, "sess-big")
    assert meta["terminal_failure"]["reason"] == "entry_too_large"
    assert sp._terminal_marker(meta) is not None
    # Reported honestly: nothing was destroyed, so it is not a loss.
    assert sp.is_lost_discard(result["discards"][-1]) is False
    assert flush_spool(tmp_path, _Server().post, now=time.time()).lost == []


def test_an_over_bound_growth_records_ONCE_not_on_every_turn(tmp_path):
    """A session re-snapshots on EVERY turn. A retained over-bound entry is
    terminal and can never shrink below the bound, so recording again on each
    turn would append one ledger line per turn forever — the amplification this
    module refuses elsewhere (#4714). One refusal, one line.

    MUTATION THAT REDS THIS: drop the `_terminal_marker(prior)` early return ->
    three ledger lines for one refusal.
    """
    from tortoise import capture_spool as sp

    write_spool_entry(tmp_path, _snapshot("grow"))
    bounds = sp.Bounds(max_entry_bytes=1)
    for extra in ("one", "two", "three"):
        sp.write_spool_entry(
            tmp_path,
            _snapshot("grow", turns=[*TURNS, {"role": "user", "content": extra}]),
            bounds=bounds)

    recorded = [d for d in read_discards(tmp_path)
                if d["reason"] == "entry_too_large"]
    assert len(recorded) == 1, f"one refusal, one ledger line: {len(recorded)}"
    assert read_spool_meta(tmp_path, "grow") is not None


def test_the_entry_too_large_branch_records_before_marking_terminal(tmp_path):
    """The ledger line is durable BEFORE the entry's terminal marker is written.

    `entry_too_large` used to delete a PREVIOUSLY SPOOLED entry, so the
    record-before-remove order mattered most here. It no longer removes anything —
    but the same ordering rule still governs the state change it DOES make (a
    SIGKILL between the two must leave a recorded refusal, never a silent
    terminal entry).

    MUTATION THAT REDS THIS: write the marker first (or record after).
    """
    from tortoise import capture_spool as sp

    write_spool_entry(tmp_path, _snapshot("sess-big"))
    order: list[str] = []
    real_record, real_write = sp.record_discard, sp._write_meta
    sp.record_discard = lambda root, rec: (order.append("record"),
                                           real_record(root, rec))[1]
    sp._write_meta = lambda root, m: (order.append("write"),
                                      real_write(root, m))[1]
    try:
        result = sp.write_spool_entry(
            tmp_path,
            _snapshot("sess-big", turns=[*TURNS, {"role": "user", "content": "more"}]),
            bounds=sp.Bounds(max_entry_bytes=1))
    finally:
        sp.record_discard, sp._write_meta = real_record, real_write
    assert order == ["record", "write"], (
        f"the reason must be durable BEFORE the entry is marked terminal: {order}")
    assert result["discards"][-1]["reason"] == "entry_too_large"


def test_the_turn_hook_exposes_stderr_instead_of_swallowing_it(tmp_path):
    """Execution, not grep: the per-turn hook keeps stdout EMPTY (it is injected
    into the user's prompt) but must NOT swallow stderr — a silently failing
    capture (a wrong interpreter, an unreadable transcript) IS the "losing
    sessions silently" failure #3963 removes.

    MUTATION THAT REDS THIS: restore `>/dev/null 2>&1` on the spool call.
    """
    assert SESSION_TURN.exists(), "the per-turn hook must ship"
    bindir = tmp_path / "bin"
    bindir.mkdir()
    failing = bindir / "tortoise"
    failing.write_text(
        "#!/usr/bin/env bash\n"
        "echo 'capture exploded' >&2\n"
        "exit 1\n",
        encoding="utf-8",
    )
    failing.chmod(failing.stat().st_mode | stat.S_IEXEC)
    transcript = tmp_path / "s.jsonl"
    transcript.write_text('{"message": {"role": "user", "content": "hi"}}\n',
                          encoding="utf-8")

    env = dict(os.environ)
    env["PATH"] = f"{bindir}:{env.get('PATH', '')}"
    env.pop("TORTOISE_SRC_DIR", None)
    r = subprocess.run(
        ["bash", str(SESSION_TURN)],
        input=json.dumps({"session_id": "sess-x", "transcript_path": str(transcript)}),
        capture_output=True, text=True, env=env, timeout=60,
    )
    assert r.returncode == 0, "the hook must never block a turn"
    assert r.stdout == "", "stdout is injected into the user's prompt — keep it empty"
    assert "capture exploded" in r.stderr, (
        "a failing capture must be VISIBLE, not swallowed")


def test_an_unreadable_spool_ROOT_is_recorded_and_drain_exits_0(tmp_path,
                                                               monkeypatch):
    """A mode-000 spool ROOT is the nastier half of the unreadable-spool class:
    `Path.exists()` itself raises `PermissionError` when a parent lacks traverse
    permission, so the pre-check escaped `flush_spool` and `session drain` exited
    1 with a traceback — while the Pi leg's `existsSync` returned false and
    reported an EMPTY spool with no ledger line.

    MUTATION THAT REDS THIS: restore the `if not d.exists(): return ...`
    pre-check (PermissionError escapes) — or, on the Pi leg, the
    `if (!existsSync(root)) return ...` pre-check (silent empty).
    """
    from tortoise import __main__ as cli

    _isolate(monkeypatch, tmp_path)
    root = tmp_path / "spool"
    (root / "entries").mkdir(parents=True)
    write_spool_entry(root, _snapshot("sess-behind-root"))
    root.chmod(0o000)
    try:
        summary = flush_spool(root, _Server().post, now=1000.0)
        assert [d["reason"] for d in summary.discarded] == ["spool_unreadable"], (
            "an unreadable ROOT is not an empty spool")
        monkeypatch.setattr(cli, "_resolve_config_path",
                            lambda *a, **k: (None, {}, "k", "http://x"))
        assert cli.main(["session", "drain"]) == 0, (
            "the backgrounded drain must exit 0 even then")
    finally:
        root.chmod(0o700)


def test_session_drain_never_crashes_on_an_unexpected_failure(monkeypatch):
    """`session drain` is backgrounded from the SessionStart hook, so its
    contract is "always exit 0" for ANY failure — including a bug inside the
    drain itself that no foreseeable guard covers.

    MUTATION THAT REDS THIS: drop the `except Exception` belt around
    `_cmd_session_drain` in `_cmd_session_drain_best_effort`.
    """
    from tortoise import __main__ as cli

    monkeypatch.setattr(cli, "_resolve_config_path",
                        lambda *a, **k: (None, {}, "k", "http://x"))

    def boom(*a, **k):
        raise RuntimeError("a bug in a new transport")

    monkeypatch.setattr(cli, "_cmd_session_drain", boom)
    assert cli.main(["session", "drain"]) == 0, "a crashed drain is still exit 0"


# ── (16) Cycle-7 review fixes (P2) ─────────────────────────────────────────


def test_spool_exits_zero_when_the_transcript_parent_is_unreadable(tmp_path,
                                                                 monkeypatch,
                                                                 capsys):
    """`Path.exists()` RAISES `PermissionError` when a PARENT directory lacks
    traverse permission — the same class as the spool-ROOT bug. The old
    `if not transcript_path.exists(): ...` pre-check therefore escaped as a
    traceback (exit 1, no record) instead of being classified, contradicting the
    per-turn capture's "always exits 0" contract.

    MUTATION THAT REDS THIS: restore the `transcript_path.exists()` pre-check.
    """
    from tortoise import __main__ as cli

    _isolate(monkeypatch, tmp_path)
    locked = tmp_path / "locked"
    locked.mkdir()
    (locked / "t.jsonl").write_text("User: hi\n", encoding="utf-8")
    locked.chmod(0o000)
    try:
        assert cli.main(["session", "spool", "--file",
                         str(locked / "t.jsonl")]) == 0, (
            "an unreadable parent must not break the exit-0 contract")
    finally:
        locked.chmod(0o700)
    assert "unreadable" in capsys.readouterr().err
    assert read_discards(tmp_path / "spool")[-1]["reason"] == "transcript_unreadable"


def test_the_spool_command_reports_not_found_for_a_missing_transcript(tmp_path,
                                                                    monkeypatch,
                                                                    capsys):
    """The ENOENT case still gets its own message (the classification moved into
    the read, but "not found" must not be reported as "unreadable").

    MUTATION THAT REDS THIS: drop the `except FileNotFoundError` arm.
    """
    from tortoise import __main__ as cli

    _isolate(monkeypatch, tmp_path)
    assert cli.main(["session", "spool", "--file",
                     str(tmp_path / "nope.jsonl")]) == 0
    assert "not found" in capsys.readouterr().err


def test_session_drain_exits_zero_when_the_config_resolver_itself_raises(
        monkeypatch):
    """The config resolver can RAISE something that is not `_ConfigError`:
    `_resolve_config_path()` calls `Path.is_file()`, which raises
    `PermissionError` when `~/.tortoise` is unreadable. The resolver therefore
    has to sit INSIDE the blanket try, or the backgrounded drain exits 1 with a
    traceback.

    MUTATION THAT REDS THIS: move `_resolve_config_path()` above the
    `except Exception` belt (catch only `_ConfigError`).
    """
    from tortoise import __main__ as cli

    def unreadable(*a, **k):
        raise PermissionError(13, "Permission denied", "/home/u/.tortoise")

    monkeypatch.setattr(cli, "_resolve_config_path", unreadable)
    assert cli.main(["session", "drain"]) == 0, (
        "the backgrounded drain must exit 0 even when the resolver raises")


# ── (17) Cycle-8 review fixes (P1/P2/P3) ───────────────────────────────────


def test_a_non_utf8_turn_log_is_recorded_not_a_crash(tmp_path, monkeypatch, capsys):
    """A torn multi-byte character in the turn log is EXACTLY what a killed
    partial append leaves (turns are written raw UTF-8 for CJK/emoji).
    `UnicodeDecodeError` is a `ValueError`, NOT an `OSError` — it escaped the
    read guard, so the per-turn `session spool` crashed with a traceback and the
    drain wedged with NO ledger line, and the OTHER session's filing was lost.

    MUTATION THAT REDS THIS: drop `UnicodeDecodeError` from the
    `read_spool_turns` except clause.
    """
    from tortoise import __main__ as cli
    from tortoise.capture_spool import _log_path

    _isolate(monkeypatch, tmp_path)
    root = tmp_path / "spool"
    from tortoise.capture_spool import key_fingerprint
    _d = {"endpoint": "https://api.example.test", "org_id": None, "graph_id": None}
    _fp = key_fingerprint("tt_test")
    # A healthy entry that must still be filed, and a corrupt one sorted first.
    write_spool_entry(root, _snapshot("aaa-corrupt", destination=_d, credential_fingerprint=_fp))
    write_spool_entry(root, _snapshot("zzz-healthy", destination=_d, credential_fingerprint=_fp))
    _log_path(root, "aaa-corrupt").write_bytes(
        b'{"role":"user","content":"\xe4\xb8')  # a torn 3-byte codepoint

    transcript = tmp_path / "t.claude.jsonl"
    transcript.write_text("User: hi\nAssistant: hello\n", encoding="utf-8")
    assert cli.main(["session", "spool", "--file", str(transcript),
                     "--session-id", "sess-turn"]) == 0, (
        "a corrupt log must not crash the per-turn capture")
    assert "Traceback" not in capsys.readouterr().err

    server = _Server()
    monkeypatch.setattr(cli, "_session_post", lambda *a, **k: server.post)
    assert cli.main(["session", "drain"]) == 0, "the drain must not wedge"
    assert "zzz-healthy" in server.sessions, (
        "a corrupt entry must not stop the sessions sorted after it from filing")
    reasons = [d["reason"] for d in read_discards(root)]
    assert "transcript_torn" in reasons, "the torn log is RECORDED, not silent"
    # …and the intact prefix is KEPT, never unlinked: the torn tail must not
    # take the whole transcript with it.
    assert _log_path(root, "aaa-corrupt").exists(), (
        "a torn append UNLINKED the only copy of the transcript")
    meta = read_spool_meta(root, "aaa-corrupt")
    assert meta is not None and meta.get("terminal_failure"), (
        "the torn entry must be terminal-and-kept, not deleted")


def test_a_corrupt_typed_meta_does_not_crash_or_wedge(tmp_path):
    """A hand-edited/corrupt meta field must not raise out of the ordering or
    the backoff read: a non-string `updated_at` raised `TypeError` out of
    `session spool`, and a non-numeric `next_attempt_at_ms` raised `ValueError`
    out of `flush_spool` (wedging the drain).

    MUTATIONS THAT RED THIS: keep the raw `_age_key` tuple; drop the
    `(TypeError, ValueError)` guard in `_backoff_ms`.
    """
    from tortoise.capture_spool import _age_key, _backoff_ms, _meta_path

    write_spool_entry(tmp_path, _snapshot("sess-typed"))
    meta_path = _meta_path(tmp_path, "sess-typed")
    meta = read_spool_meta(tmp_path, "sess-typed")
    meta["updated_at"] = 5            # int, not a string
    meta["next_attempt_at_ms"] = "soon"  # not a number
    meta_path.write_text(json.dumps(meta), encoding="utf-8")

    assert _age_key(meta) == ("5", "5", "sess-typed") or _age_key(meta)[0] == "5"
    assert _backoff_ms(meta) == 0.0, "an unusable backoff means 'retry now'"

    server = _Server()
    summary = flush_spool(tmp_path, server.post, now=1000.0)
    assert summary.filed == 1, "the entry is still filed, not wedged"


def test_a_failure_racing_a_successful_filing_does_not_re_arm_the_window(tmp_path):
    """#4714 cycle-7 review. `_flush_one`'s failure write-back re-reads the meta
    but never checked whether the content it failed to POST had since been FILED
    by a concurrent flush of the same `capture_key`. Re-arming the backoff there
    attaches a window to content that was never refused — and because
    `write_spool_entry` now CARRIES the window, the next turn's NEW content
    inherits it and waits up to RETRY_MAX (6 h) with no attempt behind it. Old
    code wrote (0, 0) here, so its reset cleared the resurrected window; this
    propagation is the one state the carry-forward makes reachable that the
    previous behaviour could not.

    MUTATION THAT REDS THIS: drop the `filed_key` guard in the failure
    write-back -> the resurrected window survives and the next turn inherits it.
    """
    from tortoise.capture_spool import _meta_path

    root = tmp_path
    write_spool_entry(root, _snapshot("sess-race"))

    def post_filed_underneath(payload):
        # Simulate a CONCURRENT flush completing a 2xx for this capture_key
        # while our own POST is still in flight.
        on_disk = read_spool_meta(root, "sess-race")
        on_disk["filed_key"] = on_disk["capture_key"]
        on_disk["attempts"] = 0
        on_disk["next_attempt_at_ms"] = 0
        _meta_path(root, "sess-race").write_text(
            json.dumps(on_disk), encoding="utf-8"
        )
        return PostOutcome(ok=False, status=402, detail="quota")

    summary = flush_spool(root, post_filed_underneath, now=1000.0)
    assert summary.attempted == 1
    assert summary.skipped == 1, "a failure for superseded content is not a retry"
    assert summary.deferred == 0

    after = read_spool_meta(root, "sess-race")
    assert after["attempts"] == 0, "the failure re-armed a window on filed content"
    assert after["next_attempt_at_ms"] == 0, "a resurrected window was attached"

    # And the NEXT turn must not inherit a window it never earned.
    write_spool_entry(root, _snapshot("sess-race", TURNS + TURNS[:1]))
    grown = read_spool_meta(root, "sess-race")
    assert grown["next_attempt_at_ms"] == 0, (
        "new content inherited a backoff window it never earned"
    )


def test_a_deferred_only_drain_is_counted_not_silent(tmp_path):
    """#4714 review. Moving 402 from "discard" to "defer" removed the drain's
    only signal for a quota-blocked spool: a window-held entry is neither
    attempted nor discarded, so the summary line's trigger
    (`attempted or discarded or probe_refusals`) was false and the drain printed
    NOTHING while captures sat unfiled — the old behaviour at least named a
    discard. `held_by_backoff` is that missing signal.

    MUTATION THAT REDS THIS: drop the `held_by_backoff` increment.
    """
    root = tmp_path
    write_spool_entry(root, _snapshot("sess-wait"))
    flush_spool(
        root,
        _Server(PostOutcome(ok=False, status=402, detail="quota")).post,
        now=1000.0,
    )

    again = _Server()
    summary = flush_spool(root, again.post, now=1000.0 + 1)
    assert summary.attempted == 0
    assert summary.skipped == 1
    assert summary.held_by_backoff == 1, (
        "a window-held entry is invisible to the drain and to the operator"
    )
    assert again.posts == 0


def test_an_absurd_finite_window_is_treated_as_corrupt_not_honoured(tmp_path):
    """#4714 review. Non-finite was closed, but ANY finite value passed: a window
    ~258 years out is equally not a window, and because the write path now
    CARRIES it, it was re-written on every turn — stranding the entry forever
    while every surface reported nothing wrong. A legitimately written window is
    at most `written_at + RETRY_MAX`.

    MUTATIONS THAT RED THIS: honour a window beyond now + RETRY_MAX; drop the
    `_carried_window` bound.
    """
    from tortoise.capture_spool import _carried_window, _meta_path

    assert _carried_window({"next_attempt_at_ms": 9.9e15}) == 0.0
    assert _carried_window({"next_attempt_at_ms": 31_000.0}) == 31_000.0

    write_spool_entry(tmp_path, _snapshot("sess-far"))
    meta_path = _meta_path(tmp_path, "sess-far")
    meta = read_spool_meta(tmp_path, "sess-far")
    meta["next_attempt_at_ms"] = 9.9e15
    meta_path.write_text(json.dumps(meta), encoding="utf-8")

    server = _Server()
    summary = flush_spool(tmp_path, server.post, now=1000.0)
    assert summary.attempted == 1, "an absurd finite window stranded the entry"
    assert summary.filed == 1


def test_a_non_finite_backoff_cannot_make_an_entry_unfileable(tmp_path):
    """#4714 review. The backoff is CARRIED across turns now, so a stored
    `inf` would be preserved on every write: `inf > now_ms` is true forever, the
    entry would never be POSTed, and every surface would still report "will
    retry" — a promise that can never be kept. `float(10**400)` raises
    `OverflowError` rather than returning `inf`, and that helper runs on the
    WRITE path, so an uncaught one would break `session spool`'s exit 0.

    MUTATIONS THAT RED THIS: return the raw float from `_backoff_ms`; drop
    `OverflowError` from either guard; use `int()` unguarded where the backoff
    is armed.
    """
    from tortoise.capture_spool import _attempts, _backoff_ms, _meta_path

    assert _backoff_ms({"next_attempt_at_ms": float("inf")}) == 0.0
    assert _backoff_ms({"next_attempt_at_ms": float("nan")}) == 0.0
    assert _backoff_ms({"next_attempt_at_ms": 10**400}) == 0.0
    assert _attempts({"attempts": float("inf")}) == 0
    assert _attempts({"attempts": 10**400}) <= 64, (
        "an absurd attempt count must saturate, not exponentiate"
    )

    write_spool_entry(tmp_path, _snapshot("sess-inf"))
    meta_path = _meta_path(tmp_path, "sess-inf")
    meta = read_spool_meta(tmp_path, "sess-inf")
    meta["next_attempt_at_ms"] = 1e400  # inf
    meta["attempts"] = 10**400
    meta_path.write_text(json.dumps(meta), encoding="utf-8")

    # The WRITE path must not raise (session spool always exits 0)...
    write_spool_entry(tmp_path, _snapshot("sess-inf", TURNS + TURNS[:1]))
    # ...and the entry must still be POSTed, not skipped forever.
    server = _Server()
    summary = flush_spool(tmp_path, server.post, now=1000.0)
    assert summary.attempted == 1, "a non-finite backoff made the entry un-fileable"
    assert summary.filed == 1


def test_the_turn_hook_records_an_unreadable_transcript(tmp_path):
    """Execution, not grep: the per-turn hook must not skip an unreadable
    transcript SILENTLY. The `[ -f ]` pre-check is false for EACCES/ENOTDIR, so
    the turn (and every later turn) was dropped with no spool write and no
    ledger line — the exact failure #3963 removes.

    MUTATION THAT REDS THIS: restore the `[ -f "$TRANSCRIPT_PATH" ]` pre-check
    (or swallow the conversion's failure).
    """
    assert SESSION_TURN.exists(), "the per-turn hook must ship"
    locked = tmp_path / "locked"
    locked.mkdir()
    (locked / "t.jsonl").write_text(
        '{"message": {"role": "user", "content": "hi"}}\n', encoding="utf-8")
    locked.chmod(0o000)

    spool = tmp_path / "spool"
    env = dict(os.environ)
    env["TORTOISE_CAPTURE_SPOOL_DIR"] = str(spool)
    env["PATH"] = f"{_mock_cli(tmp_path, tmp_path / 'calls.log')}:{env.get('PATH', '')}"
    env.pop("TORTOISE_SRC_DIR", None)
    try:
        r = subprocess.run(
            ["bash", str(SESSION_TURN)],
            input=json.dumps({"session_id": "sess-locked",
                              "transcript_path": str(locked / "t.jsonl")}),
            capture_output=True, text=True, env=env, timeout=60,
        )
    finally:
        locked.chmod(0o700)
    assert r.returncode == 0, "the hook must never block a turn"
    assert r.stdout == "", "stdout is injected into the user's prompt"
    assert "unreadable" in r.stderr, "the loss must be visible on stderr"
    reasons = [d["reason"] for d in read_discards(spool)]
    assert "transcript_unreadable" in reasons, (
        "an unreadable transcript must be RECORDED, never silently skipped")


def test_the_hooks_record_a_TORN_BYTE_transcript(tmp_path):
    """`UnicodeDecodeError` is a `ValueError`, NOT an `OSError` — so the hooks'
    `except OSError` around the conversion did NOT catch a torn multi-byte
    character (exactly what a kill mid-append leaves in a real Claude
    transcript, which stores raw UTF-8). The traceback escaped, the
    `transcript_unreadable` record never fired, and the turn (and every later
    turn of the session) was dropped with no spool write and no ledger line.

    MUTATION THAT REDS THIS: narrow the hooks' conversion catch back to
    `except OSError`.
    """
    for hook in (SESSION_TURN, SESSION_END):
        assert hook.exists(), f"{hook.name} must ship"
        transcript = tmp_path / f"torn-{hook.name}.jsonl"
        # A valid record, then a torn 3-byte codepoint (killed mid-append).
        transcript.write_bytes(
            b'{"message": {"role": "user", "content": "hi"}}\n'
            b'{"message": {"role": "assistant", "content": "\xe4\xb8')
        spool = tmp_path / f"spool-{hook.name}"
        env = dict(os.environ)
        env["TORTOISE_CAPTURE_SPOOL_DIR"] = str(spool)
        env["PATH"] = f"{_mock_cli(tmp_path, tmp_path / 'calls.log')}:{env.get('PATH', '')}"
        env.pop("TORTOISE_SRC_DIR", None)
        r = subprocess.run(
            ["bash", str(hook)],
            input=json.dumps({"session_id": "sess-torn",
                              "transcript_path": str(transcript)}),
            capture_output=True, text=True, env=env, timeout=60,
        )
        assert r.returncode == 0, f"{hook.name} must never block"
        assert r.stdout == "", "stdout is injected into the user's prompt"
        assert "Traceback" not in r.stderr, f"{hook.name}: {r.stderr}"
        reasons = [d["reason"] for d in read_discards(spool)]
        assert "transcript_unreadable" in reasons, (
            f"{hook.name} dropped a torn-byte transcript silently")


def test_the_session_end_hook_records_an_unreadable_transcript(tmp_path):
    """The SessionEnd twin has the same silent-skip path (`[ -f ]` false on
    EACCES), so the FINAL FLUSH would silently capture nothing.

    MUTATION THAT REDS THIS: restore the `[ -f "$TRANSCRIPT_PATH" ]` pre-check
    in session-end.sh.
    """
    assert SESSION_END.exists(), "session-end.sh must ship"
    locked = tmp_path / "locked"
    locked.mkdir()
    (locked / "t.jsonl").write_text(
        '{"message": {"role": "user", "content": "hi"}}\n', encoding="utf-8")
    locked.chmod(0o000)

    spool = tmp_path / "spool"
    env = dict(os.environ)
    env["TORTOISE_CAPTURE_SPOOL_DIR"] = str(spool)
    env["PATH"] = f"{_mock_cli(tmp_path, tmp_path / 'calls.log')}:{env.get('PATH', '')}"
    env.pop("TORTOISE_SRC_DIR", None)
    try:
        r = subprocess.run(
            ["bash", str(SESSION_END)],
            input=json.dumps({"session_id": "sess-locked",
                              "transcript_path": str(locked / "t.jsonl")}),
            capture_output=True, text=True, env=env, timeout=60,
        )
    finally:
        locked.chmod(0o700)
    assert r.returncode == 0, "the final flush must never block session end"
    assert "unreadable" in r.stderr
    reasons = [d["reason"] for d in read_discards(spool)]
    assert "transcript_unreadable" in reasons


def test_a_non_utf8_meta_is_a_recorded_retained_entry(tmp_path):
    """`UnicodeDecodeError` is a `ValueError`, so a non-UTF-8 meta escaped the
    meta-scan guard and crashed the drain instead of being classified. It is
    classified now — and, since #12484, in the RETAINED class: the drain reports
    it and keeps both files, because the Pi leg would have FILED this entry.

    (This supersedes the `corrupt_entry` + unlink pin, which is the destructive
    half of the two-leg divergence #12484 is about.)

    MUTATION THAT REDS THIS: drop `UnicodeDecodeError` from
    `_scan_spool`'s handlers -> the drain raises.
    """
    from tortoise.capture_spool import _meta_path

    write_spool_entry(tmp_path, _snapshot("sess-badmeta"))
    _meta_path(tmp_path, "sess-badmeta").write_bytes(b"\xff\xfe not utf-8")
    summary = flush_spool(tmp_path, _Server().post, now=1000.0)
    assert [d["reason"] for d in summary.discarded] == ["meta_unreadable"]
    assert read_discards(tmp_path)[-1]["reason"] == "meta_unreadable"
    assert read_discards(tmp_path)[-1]["retained"] is True
    assert _meta_path(tmp_path, "sess-badmeta").exists(), \
        "nothing may be destroyed for bytes the other leg would have filed"


def test_per_turn_spool_repairs_a_non_utf8_meta_instead_of_crashing(tmp_path,
                                                                  monkeypatch,
                                                                  capsys):
    """The per-turn path reads the prior meta through `read_spool_meta`; a
    non-UTF-8 meta must be treated as "no prior meta" (the snapshot then REPAIRS
    it), not crash `session spool`.

    MUTATION THAT REDS THIS: drop `UnicodeDecodeError` from `read_spool_meta`'s
    except clause.
    """
    from tortoise import __main__ as cli
    from tortoise.capture_spool import _meta_path

    _isolate(monkeypatch, tmp_path)
    root = tmp_path / "spool"
    write_spool_entry(root, _snapshot("sess-fixmeta"))
    _meta_path(root, "sess-fixmeta").write_bytes(b"\xff\xfe not utf-8")

    transcript = tmp_path / "t.claude.jsonl"
    transcript.write_text("User: hi\nAssistant: hello\n", encoding="utf-8")
    assert cli.main(["session", "spool", "--file", str(transcript),
                     "--session-id", "sess-fixmeta"]) == 0
    assert "Traceback" not in capsys.readouterr().err
    assert read_spool_meta(root, "sess-fixmeta") is not None, "the meta is repaired"


# ── (19) #7708 follow-up — a read/decode failure NEVER unlinks the transcript ─
#
# The lane fix closed "a bad VALUE unlinks the only copy". This closes the
# sibling: a bad READ of a log or meta that still holds the conversation. The
# invariant is one-directional — only an ABSENT or ZERO-BYTE log may be removed;
# anything with bytes is recorded, marked terminal and KEPT.


def test_a_torn_utf8_append_keeps_the_intact_prefix(tmp_path):
    """A killed append of a multi-byte character (CJK/emoji, written raw by
    `_serialise_turn`) leaves a torn codepoint at the log's tail. The strict
    `read_text` raised on the WHOLE file and returned `[]`, so the drain recorded
    `transcript_empty` and UNLINKED the intact prefix — the only copy. The TS leg
    decodes tolerantly (Node replaces the invalid byte), so only Python lost it.

    MUTATION THAT REDS THIS: restore `path.read_text(encoding="utf-8")` (strict)
    in `read_spool_turns` — the prefix is neither posted nor kept.
    """
    from tortoise.capture_spool import _log_path

    sid = "7708-torn-prefix"
    turns = [{"role": "user", "content": "the only copy"}]
    write_spool_entry(tmp_path, _snapshot(sid, turns=turns))
    log = _log_path(tmp_path, sid)
    with log.open("ab") as fh:
        # A torn 4-byte codepoint (emoji prefix) appended after a new line.
        fh.write(b'{"role":"assistant","content":"\xf0\x9f')

    assert read_spool_turns(tmp_path, sid) == turns, (
        "the intact prefix must survive a torn trailing codepoint")

    server = _Server()
    summary = flush_spool(tmp_path, server.post, now=1000.0)
    assert summary.lost == [], "a torn append must not read as a loss"
    assert sid in server.sessions, (
        "the intact prefix must be FILED, not merely kept on disk")
    assert log.exists(), "the torn tail must not unlink the intact transcript"
    assert read_spool_meta(tmp_path, sid) is not None


def test_a_wholly_unparseable_turn_log_is_terminal_and_kept(tmp_path):
    """When even the first record never completed, the log still holds bytes —
    possibly the only copy. It is recorded `transcript_torn` and KEPT (terminal),
    never unlinked.

    MUTATION THAT REDS THIS: route the empty-turns branch to `_discard_entry`
    unconditionally → the log is UNLINKED and the entry reads as a loss.
    """
    from tortoise.capture_spool import _log_path

    sid = "7708-wholly-torn"
    write_spool_entry(tmp_path, _snapshot(sid))
    log = _log_path(tmp_path, sid)
    log.write_bytes(b"\xf0\x9f")  # no complete record at all

    server = _Server()
    summary = flush_spool(tmp_path, server.post, now=1000.0)
    assert [d["reason"] for d in summary.discarded] == ["transcript_torn"]
    assert summary.lost == [], "a byte-bearing log must not read as a loss"
    assert log.exists() and log.read_bytes() == b"\xf0\x9f", (
        "a read that yields no turn must NOT unlink the bytes")
    assert read_spool_meta(tmp_path, sid).get("terminal_failure"), (
        "the kept entry must be terminal so the drain is not wedged on it")
    assert server.sessions == {}, "nothing parseable should reach the wire"


def test_a_wholly_torn_entry_is_retriable_after_new_content_arrives(tmp_path):
    """The terminal marker on a torn entry must not be a dead end: a later
    snapshot that REPLACES the log with real turns rebuilds the meta (dropping
    the marker) and the capture files. Without this the keep would strand it."""
    from tortoise.capture_spool import _log_path

    sid = "7708-torn-recovers"
    write_spool_entry(tmp_path, _snapshot(sid))
    _log_path(tmp_path, sid).write_bytes(b"\xf0\x9f")
    flush_spool(tmp_path, _Server().post, now=1000.0)
    assert read_spool_meta(tmp_path, sid).get("terminal_failure")

    # The session keeps going and the next snapshot carries the whole (now
    # complete) conversation — `_log_has_complete_records` is False, so the log
    # is REWRITTEN, and the rebuilt meta drops the terminal marker.
    turns = [{"role": "user", "content": "recovered"}]
    write_spool_entry(tmp_path, _snapshot(sid, turns=turns))
    assert not read_spool_meta(tmp_path, sid).get("terminal_failure"), (
        "a rebuilt meta must drop the terminal marker")
    server = _Server()
    flush_spool(tmp_path, server.post, now=2_000_000.0)
    assert server.sessions.get(sid, {}).get("conversation") == turns


def test_a_corrupt_meta_quarantines_an_intact_turn_log(tmp_path):
    """A hand-edited/corrupt `meta.json` (a typo made while fixing a lane — the
    PR's own threat model) must not unlink the transcript: the log is the only
    copy and has nothing to do with the corruption.

    MUTATION THAT REDS THIS: restore the
    `for orphan in (path, log): orphan.unlink()` loop → the transcript is lost.
    """
    from tortoise.capture_spool import _log_path, _meta_path

    sid = "7708-corrupt-meta"
    turns = [{"role": "user", "content": "the only copy"}]
    write_spool_entry(tmp_path, _snapshot(sid, turns=turns))
    log = _log_path(tmp_path, sid)
    before = log.read_bytes()
    _meta_path(tmp_path, sid).write_text("{not json", encoding="utf-8")

    summary = flush_spool(tmp_path, _Server().post, now=1000.0)
    assert [d["reason"] for d in summary.discarded] == ["corrupt_entry"]
    assert not log.exists(), "the live log path should be vacated"
    orphan = log.with_name(log.name + ".orphan")
    assert orphan.read_bytes() == before, (
        "the intact transcript must be QUARANTINED, not deleted")
    assert not _meta_path(tmp_path, sid).exists()


def test_an_empty_turn_log_is_still_removed_with_a_reason(tmp_path):
    """Positive control for the gate: a log that is ABSENT/ZERO BYTES is
    provably empty, so `transcript_empty` may remove it — the keep must not turn
    a genuinely empty entry into a permanent terminal entry."""
    from tortoise.capture_spool import _log_path

    sid = "7708-truly-empty"
    write_spool_entry(tmp_path, _snapshot(sid))
    _log_path(tmp_path, sid).write_bytes(b"")

    summary = flush_spool(tmp_path, _Server().post, now=1000.0)
    assert [d["reason"] for d in summary.discarded] == ["transcript_empty"]
    assert summary.lost, "an empty entry really was removed"
    assert not _log_path(tmp_path, sid).exists()
    assert read_spool_meta(tmp_path, sid) is None


# ── (20) #7708 follow-up — an unrecognised HARNESS never reaches the wire ─────


def test_the_writer_stores_only_a_server_legal_harness(tmp_path):
    """`harness` is the SAME class of closed server field as `capture_lane`. An
    unrecognised value is coerced to the server-legal default at the WRITE, so it
    can never be stored and forwarded (which 422s and strands the entry).

    MUTATION THAT REDS THIS: store `snapshot.harness` raw.
    """
    def _write(sid, harness):
        write_spool_entry(tmp_path, Snapshot(
            session_id=sid, turns=[{"role": "user", "content": "x"}],
            source="t", machine_id="m", harness=harness))
        return read_spool_meta(tmp_path, sid)

    assert _write("7708-h-writer-bad", "bogus")["harness"] == "claude"
    # positive controls: a legal value is stored verbatim; the CLI alias resolves
    assert _write("7708-h-writer-codex", "codex")["harness"] == "codex"
    assert _write("7708-h-writer-desktop", "desktop")["harness"] == "claude-desktop"


def test_the_drain_never_puts_an_unrecognised_harness_on_the_wire(tmp_path):
    """Even a meta hand-edited AFTER the write (the threat model the lane fix
    cites) cannot put an illegal harness on the wire.

    MUTATION THAT REDS THIS: forward `meta.get("harness", "claude")` verbatim.
    """
    from tortoise.capture_spool import _write_meta

    sid = "7708-harness-wire"
    write_spool_entry(tmp_path, _snapshot(sid))
    meta = read_spool_meta(tmp_path, sid)
    meta["harness"] = "bogus"
    _write_meta(tmp_path, meta)

    posted: list[dict] = []
    flush_spool(
        tmp_path, lambda p: (posted.append(dict(p)),
                             PostOutcome(ok=True, status=200))[1],
        only_session_id=sid)
    assert posted and posted[0]["harness"] == "claude", posted

    # Positive control: a LEGAL stored harness is forwarded verbatim, so the
    # assertion above cannot pass on a leg that stopped forwarding harness.
    write_spool_entry(tmp_path, Snapshot(
        session_id="7708-harness-codex",
        turns=[{"role": "user", "content": "y"}],
        source="t", machine_id="m", harness="codex"))
    posted2: list[dict] = []
    flush_spool(
        tmp_path, lambda p: (posted2.append(dict(p)),
                             PostOutcome(ok=True, status=200))[1],
        only_session_id="7708-harness-codex")
    assert posted2 and posted2[0]["harness"] == "codex"


# ── (21) #7708 follow-up — `terminal_failure` has a supported exit ───────────


def test_reset_terminal_entries_clears_the_marker_and_refiles(tmp_path):
    """`terminal_failure` was only ever SET, never cleared — so a capture a
    client fix would make fileable stayed stranded forever. `reset_terminal_entries`
    is the supported exit: it drops the marker and re-arms the window so the SAME
    drain attempts the entry.

    MUTATION THAT REDS THIS: make the reset a no-op → the second flush skips the
    entry as terminal and it is never filed.
    """
    from tortoise.capture_spool import reset_terminal_entries

    sid = "7708-reset-terminal"
    write_spool_entry(tmp_path, _snapshot(sid))
    flush_spool(tmp_path, lambda p: PostOutcome(ok=False, status=422, detail="bad lane"),
                only_session_id=sid)
    assert read_spool_meta(tmp_path, sid).get("terminal_failure")

    # A terminal entry is skipped, not re-POSTed.
    skipped = flush_spool(tmp_path, _Server().post, only_session_id=sid)
    assert skipped.terminal == 1 and skipped.filed == 0

    assert reset_terminal_entries(tmp_path) == 1
    assert not read_spool_meta(tmp_path, sid).get("terminal_failure")
    assert read_spool_meta(tmp_path, sid).get("next_attempt_at_ms") == 0

    server = _Server()
    refiled = flush_spool(tmp_path, server.post, only_session_id=sid)
    assert refiled.filed == 1 and sid in server.sessions


def test_cli_drain_retry_terminal_is_the_supported_exit(tmp_path, monkeypatch, capsys):
    """The operator message names `session drain --retry-terminal`, and that verb
    really clears the marker and files the entry.

    MUTATION THAT REDS THIS: drop `--retry-terminal` from the parser (or stop
    forwarding it) → the entry stays terminal and is never filed.
    """
    from tortoise import __main__ as cli

    monkeypatch.setenv("TORTOISE_CAPTURE", "1")
    sid = "7708-cli-retry"
    from tortoise.capture_spool import key_fingerprint
    write_spool_entry(tmp_path, _snapshot(sid, destination={
        "endpoint": "http://test", "org_id": None, "graph_id": None},
        credential_fingerprint=key_fingerprint("test-key")))
    flush_spool(tmp_path, lambda p: PostOutcome(ok=False, status=422, detail="bad lane"),
                only_session_id=sid)
    assert read_spool_meta(tmp_path, sid).get("terminal_failure")

    server = _Server()
    monkeypatch.setattr("tortoise.capture_spool.spool_dir", lambda: tmp_path)
    monkeypatch.setattr(cli, "_resolve_config_path",
                        lambda *a, **k: (None, {}, "test-key", "http://test"))
    monkeypatch.setattr(cli, "_session_post", lambda *a, **k: server.post)

    assert cli.main(["session", "drain", "--retry-terminal"]) == 0
    assert sid in server.sessions, "the retry did not file the entry"
    err = capsys.readouterr().err
    assert "--retry-terminal" in err, (
        f"the remedy must be named in the operator output: {err}")


# ── (21) #8531 review — the `.orphan` is inside the ceiling, and a corrupt
#          `terminal_failure` marker never strands an entry ────────────────


def test_a_quarantined_orphan_is_counted_and_reaped_under_the_byte_ceiling(tmp_path):
    """A `.orphan` turn log has no meta, so it is invisible to the meta scan AND
    to `_entry_bytes`: without explicit accounting it is never counted and never
    pruned, and the spool grows past `max_total_bytes` without bound — one full
    transcript per corrupt meta, each up to `max_entry_bytes` (#8531 review).

    MUTATION THAT REDS THIS: drop the orphan branch from `prune_spool` → the
    orphan survives every byte ceiling and no `spool_total_bytes_exceeded` line
    names it.
    """
    from tortoise.capture_spool import (
        _entry_bytes,
        _log_path,
        _meta_path,
        list_spool_metas,
        prune_spool,
    )

    sid = "8531-orphan-bounded"
    write_spool_entry(tmp_path, _snapshot(sid))
    log = _log_path(tmp_path, sid)
    log.write_bytes(b"z" * 4096)
    _meta_path(tmp_path, sid).write_text("{not json", encoding="utf-8")

    # The quarantine happens on the meta scan (both prune and drain run it).
    metas, discards = list_spool_metas(tmp_path)
    assert metas == [] and discards[0]["reason"] == "corrupt_entry"
    orphan = log.with_name(log.name + ".orphan")
    assert orphan.read_bytes() == b"z" * 4096, "the transcript is quarantined"

    keep = "8531-orphan-keep"
    write_spool_entry(tmp_path, _snapshot(keep))

    # Under a generous ceiling the orphan is untouched (no over-eager delete)…
    generous = Bounds(max_entries=1000, max_total_bytes=1 << 30, max_entry_bytes=1 << 20)
    assert prune_spool(tmp_path, keep, generous) == []
    assert orphan.exists(), "an orphan under the ceiling must survive"

    # …but, with the orphan COUNTED in the total, a ceiling just over the live
    # entry's own size must reap it and RECORD the loss (never a silent drop).
    ceiling = _entry_bytes(tmp_path, keep) + 1024  # far below the 4096-byte orphan
    out = prune_spool(tmp_path, keep, Bounds(
        max_entries=1000, max_total_bytes=ceiling, max_entry_bytes=1 << 20))
    assert not orphan.exists(), "the orphan must be reaped under the byte ceiling"
    reaped = [d for d in out if d["session_id"].startswith("orphan:")]
    assert reaped and reaped[0]["reason"] == "spool_total_bytes_exceeded", out
    # #6388: the orphan record names its class too. It goes AFTER the filed
    # class and BEFORE any unfiled live entry — the unknowable loss is spent
    # before the only copy of a conversation, never before a certain zero-cost
    # reclaim (unreachable to every surface: a corrupt meta moved it out of every
    # scan) — so an operator must not have to infer that from the order. The
    # ORDER itself is pinned by `test_the_filed_class_is_reaped_BEFORE_a
    # _quarantined_orphan`, which this direct-prune call cannot see (there is no
    # filed entry here, so both orders reap the orphan and stay green).
    assert "UNREACHABLE" in reaped[0]["detail"], (
        "the ledger must say which class of loss a quarantined log is"
    )
    # …and no more than survives the quarantine: the corrupt meta (the only copy
    # of `filed_key`) is REMOVED, so "never filed" is not a fact the record can
    # hold — over-reporting irreversible loss is what teaches an operator to stop
    # reading the field.
    assert "never filed" not in reaped[0]["detail"], reaped[0]["detail"]
    assert "unknown" in reaped[0]["detail"], reaped[0]["detail"]


def test_a_non_dict_terminal_marker_does_not_strand_the_entry(tmp_path):
    """The marker is read by SHAPE, not truthiness. A hand-edited / foreign /
    corrupt `meta.json` can carry a truthy non-dict (`1`, `true`, `"yes"`,
    `[]`) there; read by truthiness alone it made the entry terminal on EVERY
    drain — never retried, silent except in `summary.terminal` (#8531 review).

    MUTATION THAT REDS THIS: gate the terminal skip on `meta.get(...)`
    truthiness → `summary.terminal == 1`, the POST is never attempted, and the
    capture is stranded until its content changes.
    """
    from tortoise.capture_spool import _write_meta

    sid = "8531-junk-marker"
    write_spool_entry(tmp_path, _snapshot(sid))
    meta = read_spool_meta(tmp_path, sid)
    meta["terminal_failure"] = 1
    _write_meta(tmp_path, meta)

    server = _Server()
    summary = flush_spool(tmp_path, server.post, now=1000.0)
    assert summary.terminal == 0, "a junk marker must not read as terminal"
    assert summary.attempted == 1
    assert sid in server.sessions, "a corrupt marker stranded the capture"
    assert read_spool_turns(tmp_path, sid) == TURNS, "the turns survive verbatim"


def test_retry_terminal_clears_a_junk_marker_too(tmp_path):
    """`--retry-terminal` is the supported exit from a terminal entry; it must
    leave no junk marker behind (a falsy non-dict is read as "not terminal",
    but its `clear_terminal_failure` gate must not be the same truthiness read
    that would answer False and keep it on disk forever).

    MUTATION THAT REDS THIS: gate the clear on `not meta.get(...)` → a
    `terminal_failure: 0` answers False and stays.
    """
    from tortoise.capture_spool import _write_meta, clear_terminal_failure

    sid = "8531-junk-clear"
    write_spool_entry(tmp_path, _snapshot(sid))
    meta = read_spool_meta(tmp_path, sid)
    meta["terminal_failure"] = 0
    _write_meta(tmp_path, meta)

    assert clear_terminal_failure(tmp_path, sid) is True
    assert "terminal_failure" not in read_spool_meta(tmp_path, sid)


def test_cli_capture_does_not_raise_on_a_corrupt_terminal_marker(
        tmp_path, monkeypatch, capsys):
    """`session capture` must return an exit code, never a traceback, when the
    entry's `terminal_failure` is a truthy non-dict: pre-fix the branch derived
    `tf = meta.get(...) or {}` and `tf.get("detail")` raised `AttributeError`
    out of `main()`, which has no blanket catch (#8531 review).

    MUTATION THAT REDS THIS: restore the truthiness gate plus `or {}` → the
    second call raises instead of returning.
    """
    import tortoise.__main__ as cli
    from tortoise.capture_spool import _write_meta

    _isolate(monkeypatch, tmp_path)
    transcript = tmp_path / "t.claude.jsonl"
    transcript.write_text("User: the only copy\nAssistant: yes\n", encoding="utf-8")
    sid = "8531-cli-junk"
    monkeypatch.setattr(
        cli, "_session_post",
        lambda k, u: (lambda payload: PostOutcome(
            ok=False, status=422, detail="bad lane")))

    assert cli.main(["session", "capture", "--file", str(transcript),
                     "--session-id", sid, "--harness", "claude"]) == 0
    root = tmp_path / "spool"
    assert read_spool_meta(root, sid).get("terminal_failure")

    # A hand-edit / foreign writer corrupts the marker, then the SAME bytes are
    # captured again: the dedup early-return keeps the corrupt marker on the
    # entry, so the `outcome is None` branch reads it.
    meta = read_spool_meta(root, sid)
    meta["terminal_failure"] = 1
    _write_meta(root, meta)

    assert cli.main(["session", "capture", "--file", str(transcript),
                     "--session-id", sid, "--harness", "claude"]) == 0
    assert "Traceback" not in capsys.readouterr().err


def test_the_drain_never_puts_an_over_long_attribution_field_on_the_wire(tmp_path):
    """`machine_id` (≤256) and `model` (≤128) are SERVER caps, and exceeding
    either is a 422 — which `classify_failure` reads as PERMANENT, so the entry
    goes terminal. Both writers bound them, but the WIRE forwarded the on-disk
    value verbatim: a hand-edited / foreign / corrupt `meta.json` (the PR's own
    threat model) could strand the capture. Both are now length-capped and
    type-totalled at the wire (#8531 review).

    MUTATION THAT REDS THIS: restore `"machine_id": meta.get("machine_id")` and
    `payload["model"] = meta["model"]` → the 257-char id and the 200-char model
    reach the post.
    """
    from tortoise.capture_spool import _write_meta

    def _post_after_edit(sid, mutate):
        write_spool_entry(tmp_path, _snapshot(sid))
        meta = read_spool_meta(tmp_path, sid)
        mutate(meta)
        _write_meta(tmp_path, meta)
        posted: list[dict] = []
        flush_spool(tmp_path, lambda p: (posted.append(dict(p)),
                                         PostOutcome(ok=True, status=200))[1],
                    only_session_id=sid)
        assert posted, sid
        return posted[0]

    over = _post_after_edit("8531-cap-len", lambda m: (
        m.__setitem__("machine_id", "m" * 257), m.__setitem__("model", "x" * 200)))
    assert len(over["machine_id"]) == 256, len(over["machine_id"])
    assert len(over["model"]) == 128, len(over["model"])

    # POSITIVE CONTROL: a legal value reaches the wire verbatim, so the cap
    # cannot pass by a leg that simply stopped forwarding either field.
    legal = _post_after_edit("8531-cap-legal", lambda m: (
        m.__setitem__("machine_id", "deadbeef"), m.__setitem__("model", "deepseek/v4")))
    assert legal["machine_id"] == "deadbeef"
    assert legal["model"] == "deepseek/v4"

    # A NON-STRING (a foreign meta) is omitted, never a crash. The raw
    # `sanitize_attribution_field` would raise `AttributeError` on `1.str.strip`
    # — and `_flush_one` raising is what `session drain` must never do.
    junk = _post_after_edit("8531-cap-junk", lambda m: (
        m.__setitem__("machine_id", 1), m.__setitem__("model", ["x"])))
    assert junk["machine_id"] is None
    assert "model" not in junk


def test_an_empty_role_is_not_a_turn_on_either_leg(tmp_path):
    """The writers only ever emit a non-EMPTY role (`__main__._parse_transcript`
    filters to user/assistant; the Pi leg's `extractTurns` requires the same
    pair), so `{"role":"","content":"x"}` is a malformed line, not a turn.
    Python accepted it and filed it while the Pi leg — which requires
    `parsed.role.length > 0` — skipped it and routed the log to
    `transcript_torn` (terminal + kept): the one place the two legs disagreed
    about the SAME bytes (#8531 review). Both now require a non-empty role.

    MUTATION THAT REDS THIS: drop the `and role` predicate from
    `read_spool_turns` → the empty-role line is returned as a filed turn again.
    """
    from tortoise.capture_spool import _log_path

    sid = "8531-empty-role"
    write_spool_entry(tmp_path, _snapshot(sid))
    with _log_path(tmp_path, sid).open("a", encoding="utf-8") as fh:
        fh.write('{"role": "", "content": "ghost"}\n')
    assert read_spool_turns(tmp_path, sid) == TURNS, (
        "an empty role is malformed, not a turn")

    # POSITIVE CONTROL: a NON-EMPTY non-conversational role is still returned —
    # the reader is not a role-VALUE filter (that is a separate pinned contract,
    # `test_read_spool_turns_returns_every_stored_role`). Only EMPTINESS is
    # refused, so this cannot pass by re-adding the user/assistant filter.
    with _log_path(tmp_path, sid).open("a", encoding="utf-8") as fh:
        fh.write('{"role": "system", "content": "policy"}\n')
    assert [t["role"] for t in read_spool_turns(tmp_path, sid)] == \
        ["user", "assistant", "system"]


# ── (22) agent-infra#2100 — a capture spool must never block a lane turn ──────────────
#
# The measured failure: a cloud cell's spool held 320+ queued uploads, every
# one `waiting on backoff` because the hosted graph allowance answered 402. A
# capture feature — pure observability — made that box's capacity unusable: the
# lane log was 259–262 B, an `agent_end` with no assistant text and no tool
# call, while two sibling boxes ran lanes normally.
#
# The Pi leg's half (a SCHEDULED, hard time-bounded flush) lives in
# `tortoise/pi-hooks/tortoise-capture.ts` and its `node --test` suite. This half
# pins what BOTH legs SHARE, because both write the same spool DIRECTORY and one
# `status.json`:
#   (2) a quota/402 refusal is a NAMED, durable state carrying the count;
#   (4) the per-box health line, byte-identical on both legs.
#
# Those two are one contract, not two features. A second record file or a
# second vocabulary would let the two surfaces of one box disagree about whether
# it is blocked — the false PASS this issue removes.


def test_a_quota_refusal_is_recorded_as_a_named_blocked_state_with_the_count(tmp_path):
    """ACCEPTANCE (2). 320 captures "waiting on backoff" was unrecoverable from
    every surface: `session drain` printed counts and never said WHY. A 402 is
    the org's graph allowance — a state retrying cannot clear — so it is
    recorded durably with the number still pending.

    MUTATION THAT REDS THIS: count a 402 only in `deferred` (no quota bucket, no
    status record) → nothing on the box names the blocking status.
    """
    from tortoise.capture_spool import capture_health_line, read_capture_status

    root = tmp_path / "spool"
    for i in range(50):
        write_spool_entry(root, _snapshot(f"quota-{i:03d}"))

    summary = flush_spool(
        root,
        _Server(PostOutcome(ok=False, status=402, detail="quota_exceeded")).post,
        now=1000.0,
    )
    assert summary.quota_refusals == 50, "every refusal must be counted as quota"
    assert summary.quota == {"status": 402, "code": "quota_exceeded",
                             "detail": "quota_exceeded"}

    status = read_capture_status(root)
    assert status is not None, "the refusal must be DURABLE, not only a console line"
    assert status["state"] == "blocked"
    assert status["status"] == 402
    assert status["reason"] == "quota_exceeded"
    line = capture_health_line(root)
    assert line.state == "blocked" and line.queued == 50 and line.status == 402
    assert line.line == "capture: BLOCKED (50 queued, 402 quota)"


def test_a_quota_block_survives_a_flush_that_attempts_nothing(tmp_path):
    """The next drain finds every entry inside the window the 402 armed, so it
    attempts NOTHING. Clearing the record on that evidence would flip the box to
    a generic draining state and lose the only account of the block — this is
    the steady state the issue was measured in.

    MUTATION THAT REDS THIS: write `ok` on any pass (instead of only on a pass
    that ATTEMPTED a POST) → the second flush erases the 402.
    """
    from tortoise.capture_spool import capture_health_line, read_capture_status

    root = tmp_path / "spool"
    write_spool_entry(root, _snapshot("q-carry"))
    flush_spool(root, _Server(PostOutcome(ok=False, status=402, detail="quota")).post,
                now=1000.0)
    assert read_capture_status(root)["state"] == "blocked"

    # Inside the backoff window: nothing is attempted.
    again = flush_spool(root, _Server().post, now=1000.0 + 1)
    assert again.attempted == 0 and again.quota_refusals == 0
    status = read_capture_status(root)
    assert status["state"] == "blocked", "a block was forgotten by a no-op flush"
    assert status["status"] == 402
    assert capture_health_line(root).line == "capture: BLOCKED (1 queued, 402 quota)"


def test_the_blocked_state_clears_once_the_captures_file(tmp_path):
    """A stale BLOCKED sends an operator chasing a problem that is fixed.

    MUTATION THAT REDS THIS: never supersede the record on a later attempt → the
    line keeps reporting a refusal after every capture landed.
    """
    from tortoise.capture_spool import (
        RETRY_MAX_SECONDS,
        capture_health_line,
        read_capture_status,
    )

    root = tmp_path / "spool"
    for i in range(3):
        write_spool_entry(root, _snapshot(f"unblock-{i}"))
    flush_spool(root, _Server(PostOutcome(ok=False, status=402, detail="quota")).post,
                now=1000.0)
    assert read_capture_status(root)["state"] == "blocked"

    server = _Server()
    filed = flush_spool(root, server.post,
                        now=1000.0 + (RETRY_MAX_SECONDS + 60) * 1000)
    assert filed.filed == 3
    assert read_capture_status(root)["state"] == "ok"
    assert capture_health_line(root).line == "capture: OK (0 queued)"


def test_the_blocked_state_self_heals_when_the_spool_empties_under_it(tmp_path):
    """The other leg (or `session drain --retry-terminal`) can file everything
    while THIS box's record still says `blocked`. Nothing pending is not a
    block, so the next health read clears the marker instead of reporting it
    forever — the one-way latch that made the line untrustworthy.

    MUTATION THAT REDS THIS: trust `state == "blocked"` without recomputing
    pending work → a box that is filing perfectly reads BLOCKED.
    """
    from tortoise.capture_spool import (
        capture_health_line,
        read_capture_status,
        write_capture_status,
    )

    root = tmp_path / "spool"
    write_spool_entry(root, _snapshot("heal"))
    write_capture_status(root, {"version": 1, "state": "blocked", "status": 402,
                                "reason": "quota_exceeded",
                                "updated_at": "2026-01-01T00:00:00.000000Z"})
    assert capture_health_line(root).line == "capture: BLOCKED (1 queued, 402 quota)"

    summary = flush_spool(root, _Server().post, now=1000.0)
    assert summary.filed == 1
    # A stale marker with NOTHING pending is healed by the read itself, not by
    # the flush: this is what a checker run on another leg's box sees.
    write_capture_status(root, {"version": 1, "state": "blocked", "status": 402,
                                "reason": "quota_exceeded",
                                "updated_at": "2026-01-01T00:00:00.000000Z"})
    line = capture_health_line(root)
    assert line.state == "ok" and line.line == "capture: OK (0 queued)"
    assert read_capture_status(root)["state"] == "ok", (
        "the read reported OK but left the stale block on disk")


def test_a_network_backlog_is_a_DRAINING_state_not_a_block(tmp_path):
    """`BLOCKED` must mean "a refusal the client cannot fix". A flaky network is
    a DRAINING spool: it clears by itself, and reporting it as a quota block
    would send an operator to raise a tier that was never the problem.

    MUTATION THAT REDS THIS: record `blocked` for any refused POST → the two
    causes become indistinguishable on the per-box line.
    """
    from tortoise.capture_spool import capture_health_line, read_capture_status

    root = tmp_path / "spool"
    write_spool_entry(root, _snapshot("net"))
    flush_spool(root, _Server(PostOutcome(ok=False, detail="connection reset")).post,
                now=1000.0)
    status = read_capture_status(root)
    assert status["state"] == "ok", "no quota was observed, so nothing is blocked"
    assert "status" not in status, "a network failure has no HTTP refusal to name"
    line = capture_health_line(root)
    assert line.state == "draining"
    assert line.line == "capture: DRAINING (1 queued)"


def test_a_PERMANENT_refusal_does_not_latch_a_permanent_BLOCKED(tmp_path):
    """REGRESSION (r2 review, P2). An unrecoverable refusal (422 — a payload
    these bytes can never make valid) terminalises every entry, so `queued` is
    therefore 0. Counting a terminal entry as "refused NOW" latched the box at
    `BLOCKED` forever: `tortoise doctor` exited 1 on a box whose capture
    pipeline was healthy, and no supported command could clear it (`session
    drain --retry-terminal` clears the marker, and the next flush re-quarantines
    the same log).

    A terminal entry is a HISTORICAL refusal, not a live block; the verdict after
    a permanent refusal was always "kept on disk, re-file by hand", and the line
    must not promote it to a permanent failure of the box.

    #5051 note: this test used a 401 "rotated key" as its exemplar, and 401 is
    now `policy` — a rotated key no longer terminalises at all (`#4895`), it
    RETAINS. The latch it guards is unchanged for genuinely permanent refusals,
    so the exemplar moved to 422, and the 401 case is asserted separately below.

    MUTATION THAT REDS THIS: count a terminal entry as a live refusal (the
    `rejected > 0 and queued == 0` branch) → this box reads BLOCKED.
    """
    from tortoise.capture_spool import (
        DISCARD_HTTP_REJECTED,
        capture_health_line,
        count_pending_captures,
    )

    root = tmp_path / "spool"
    for i in range(2):
        write_spool_entry(root, _snapshot(f"deadkey-{i}"))
    summary = flush_spool(
        root, _Server(PostOutcome(ok=False, status=422, detail="bad payload")).post,
        now=1000.0,
    )
    assert summary.filed == 0
    assert [d["reason"] for d in summary.discarded] == [DISCARD_HTTP_REJECTED] * 2
    assert count_pending_captures(root) == 0, (
        "a drain never retries a terminal entry, so it is not pending work")
    line = capture_health_line(root)
    assert line.state == "ok", f"a historical refusal is not a live block: {line}"
    assert line.line == "capture: OK (0 queued)"

    # #5051/#4895: the ROTATED KEY that used to be this test's exemplar no
    # longer terminalises at all — a 401 is `policy`, so the entries are KEPT
    # and the box is DRAINING, never a terminal "re-file by hand" pile.
    rotated = tmp_path / "rotated"
    for i in range(2):
        write_spool_entry(rotated, _snapshot(f"rotated-{i}"))
    kept = flush_spool(
        rotated, _Server(PostOutcome(ok=False, status=401, detail="invalid api key")).post,
        now=1000.0,
    )
    assert kept.discarded == [], "a 401 must not terminalise the only copy"
    assert kept.deferred == 2
    assert count_pending_captures(rotated) == 2, (
        "a rotated key must leave the captures pending, ready for the fixed key")
    assert capture_health_line(rotated).state != "blocked"


def test_a_TORN_transcript_does_not_latch_a_permanent_BLOCKED(tmp_path):
    """REGRESSION (r2 review, P2) — the commoner shape of the same latch. A torn
    UTF-8 turn log is quarantined by OUR OWN client-side write, not refused by
    anything, and the flush cannot fix it: `--retry-terminal` clears the marker
    and the next flush re-quarantines the identical log. Reporting that as
    `BLOCKED … rejected` names a refusal that never happened, and makes
    `tortoise doctor` exit 1 on a box that files perfectly.

    MUTATION THAT REDS THIS: fold every terminal reason into one "rejected" count
    → a single-session box with one torn append reads BLOCKED forever.
    """
    from tortoise.capture_spool import (
        DISCARD_TRANSCRIPT_TORN,
        _log_path,
        capture_health_line,
        count_pending_captures,
    )

    root = tmp_path / "spool"
    write_spool_entry(root, _snapshot("torn"))
    # Bytes that are not a parseable turn (invalid UTF-8): a torn append.
    _log_path(root, "torn").write_bytes(b"\xff\xfe{\"role\": \"user\", ")
    summary = flush_spool(root, _Server().post, now=1000.0)
    assert [d["reason"] for d in summary.discarded] == [DISCARD_TRANSCRIPT_TORN]
    assert summary.filed == 0 and summary.attempted == 0
    assert count_pending_captures(root) == 0
    line = capture_health_line(root)
    assert line.state == "ok", f"a torn local write is not a refusal: {line}"
    assert line.line == "capture: OK (0 queued)"


def test_an_UNLISTABLE_spool_is_UNREADABLE_never_OK_and_never_heals(tmp_path):
    """`queued == 0` used to be decided by folding EVERY readdir failure into 0 —
    so a spool the process could not read reported a healthy box, and the
    self-heal then OVERWROTE the durable block marker with `ok`.

    MUTATION THAT REDS THIS: fold the readdir failure back into `0 queued`, or
    heal the marker before asking whether the spool could be listed.
    """
    import os
    import stat

    from tortoise.capture_spool import (
        capture_health_line,
        count_pending_captures,
        read_capture_status,
        write_capture_status,
    )

    root = tmp_path / "spool"
    write_spool_entry(root, _snapshot("hidden"))
    write_capture_status(root, {"version": 1, "state": "blocked", "status": 402,
                               "reason": "quota_exceeded",
                               "updated_at": "2026-01-01T00:00:00.000000Z"})
    entries = root / "entries"
    entries.chmod(0o000)
    try:
        if os.access(entries, os.R_OK):  # root ignores mode bits
            pytest.skip("running as root")
        assert count_pending_captures(root) is None
        line = capture_health_line(root)
        assert line.state == "unreadable"
        assert line.line == f"capture: UNREADABLE (cannot list {entries})"
        assert read_capture_status(root)["state"] == "blocked", (
            "an unreadable spool must not heal (destroy) the durable marker")
    finally:
        entries.chmod(stat.S_IRWXU)


def test_an_UNREADABLE_meta_is_counted_as_pending_never_as_absent(tmp_path):
    """A meta we cannot parse is UNKNOWABLE, not gone: it may be an entry that
    was mid-write on a box that is about to be killed. Folding it into "nothing
    pending" is the same false PASS one level down from the readdir case.

    MUTATION THAT REDS THIS: `continue` on a parse failure → the box reads OK
    while an unaccounted entry sits in `entries/`.
    """
    from tortoise.capture_spool import capture_health_line, count_pending_captures

    root = tmp_path / "spool"
    (root / "entries").mkdir(parents=True)
    (root / "entries" / "junk.meta.json").write_text("{not json", encoding="utf-8")
    assert count_pending_captures(root) == 1
    assert capture_health_line(root).line == "capture: DRAINING (1 queued)"


def test_a_KEYLESS_box_reports_INACTIVE_with_its_backlog(tmp_path):
    """A box with no credential can never file anything, so its backlog grows
    forever — the state the issue was measured in (`capture` silently doing
    nothing). The count is NOT dropped on this branch, and the reason is named.

    MUTATION THAT REDS THIS: return `OK (0 queued)`/`DRAINING` for a keyless box
    → the one box that can never drain looks like an ordinary idle one.
    """
    from tortoise.capture_spool import capture_health_line

    root = tmp_path / "spool"
    for i in range(2):
        write_spool_entry(root, _snapshot(f"nokey-{i}"))
    line = capture_health_line(root, api_key="")
    assert line.state == "inactive"
    assert line.line == "capture: INACTIVE (no TORTOISE_API_KEY, 2 queued)"
    # `None` = the caller cannot know, and must NOT claim INACTIVE.
    assert capture_health_line(root).state == "draining"


def test_session_health_prints_the_line_and_always_exits_0(tmp_path, monkeypatch,
                                                          capsys):
    """ACCEPTANCE (4) on the CLI. A health check must be readable on an idle box
    — it is answered from the SPOOL, not the network, so it is dispatched before
    the api-key gate (the same rule `session spool` / `session disclosure`
    follow).

    MUTATION THAT REDS THIS: return 1 without an api key, or print a bare count
    → the one surface an operator runs cannot say `BLOCKED (n queued, 402 quota)`.
    """
    from tortoise import __main__ as cli
    from tortoise.capture_spool import flush_spool

    root = tmp_path / "spool"
    for i in range(7):
        write_spool_entry(root, _snapshot(f"cli-{i}"))
    flush_spool(root, _Server(PostOutcome(ok=False, status=402, detail="quota")).post,
                now=1000.0)

    monkeypatch.setattr("tortoise.capture_spool.spool_dir", lambda: root)
    monkeypatch.setattr(
        cli, "_resolve_config_path",
        lambda *a, **k: (None, {"api_key": "tt_cli"}, "tt_cli",
                         "https://api.premiselabs.co"))
    assert cli.main(["session", "health"]) == 0
    out = capsys.readouterr().out
    assert "capture: BLOCKED (7 queued, 402 quota)" in out, out


def test_the_health_line_is_the_SAME_STRING_on_both_legs(tmp_path):
    """The two legs share one spool directory AND one `status.json`, so a
    checker may run either. A per-leg spelling (`BLOCKED (7 queued, HTTP 402)`)
    would make the fleet's grep work on one box and silently fail on the next.

    Runtime parity, not a source scan: Python writes and reads its own record,
    then the REAL Pi function is asked about the SAME directory.

    MUTATION THAT REDS THIS: change either leg's wording/punctuation, or give a
    leg its own record file → the two strings differ or one leg cannot see the
    other's refusal.
    """
    from tortoise.capture_spool import capture_health_line

    node = _node_that_can_strip_ts()
    root = tmp_path / "spool"
    for i in range(4):
        write_spool_entry(root, _snapshot(f"parity-{i}"))
    flush_spool(root, _Server(PostOutcome(ok=False, status=402, detail="quota")).post,
                now=1000.0)
    python_line = capture_health_line(root).line
    assert python_line == "capture: BLOCKED (4 queued, 402 quota)"

    ext = (REPO / "tortoise" / "pi-hooks" / "tortoise-capture.ts").as_uri()
    driver = tmp_path / "health-parity.mjs"
    driver.write_text(
        f'import {{ captureHealthLine }} from "{ext}";\n'
        f'console.log(captureHealthLine({json.dumps(str(root))}).line);\n',
        encoding="utf-8",
    )
    proc = subprocess.run(
        [node, "--experimental-strip-types", str(driver)],
        capture_output=True, text=True, timeout=60, cwd=str(REPO),
    )
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"
    assert proc.stdout.strip().splitlines()[-1] == python_line


def test_the_health_line_is_the_SAME_STRING_on_both_legs_for_the_409_reasons(tmp_path):
    """#14700: the two conflict causes get their OWN words on that shared line, and
    the sameness has to be RUNTIME, not two independent literals — either leg may
    write `status.json` (a mixed-version fleet writes both), and the other leg
    renders it.

    The record is written by HAND here on purpose: the two legs must render these
    codes IDENTICALLY, so a future change cannot give one leg its own vocabulary.
    Only the `capture_state_conflict` half is reachable from a record a leg writes
    today (`_is_recordable_conflict` keeps the in-flight race off the box); the
    in-flight case is pinned as vocabulary agreement, and so that a record written
    by a PEER — or by an older extension on a mixed-version box — still renders the
    same string.

    MUTATION THAT REDS THIS: change `capture_spool._refusal_label`'s or
    `tortoise-capture.ts``s `refusalLabel`'s wording for either code, or give one
    leg its own vocabulary.
    """
    from tortoise.capture_spool import (
        CAPTURE_IN_FLIGHT_CODE,
        CAPTURE_STATE_CONFLICT_CODE,
        capture_health_line,
        write_capture_status,
    )

    node = _node_that_can_strip_ts()
    ext = (REPO / "tortoise" / "pi-hooks" / "tortoise-capture.ts").as_uri()
    cases = [
        (CAPTURE_IN_FLIGHT_CODE, "capture: BLOCKED (1 queued, 409 capture in flight)"),
        (CAPTURE_STATE_CONFLICT_CODE, "capture: BLOCKED (1 queued, 409 capture state conflict)"),
    ]
    for reason, expected in cases:
        root = tmp_path / ("spool-" + reason)
        write_spool_entry(root, _snapshot("parity-" + reason))
        write_capture_status(root, {
            "version": 1,
            "state": "blocked",
            "reason": reason,
            "status": 409,
            "updated_at": "2026-12-10T00:00:00.000Z",
        })
        python_line = capture_health_line(root).line
        assert python_line == expected, python_line

        driver = tmp_path / ("health-parity-" + reason + ".mjs")
        driver.write_text(
            f'import {{ captureHealthLine }} from "{ext}";\n'
            f'console.log(captureHealthLine({json.dumps(str(root))}).line);\n',
            encoding="utf-8",
        )
        proc = subprocess.run(
            [node, "--experimental-strip-types", str(driver)],
            capture_output=True, text=True, timeout=60, cwd=str(REPO),
        )
        assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"
        assert proc.stdout.strip().splitlines()[-1] == python_line, reason


def _ts_health_opts(api_key, bounds) -> dict:
    """The Pi leg's `captureHealthLine` options for one parity case.

    The ceilings cross the leg boundary in their TS spelling (`SpoolBounds` is
    camelCase); everything else is shared vocabulary.
    """
    opts: dict = {}
    if api_key is not None:
        opts["apiKey"] = api_key
    if bounds is not None:
        opts["bounds"] = {
            "maxEntries": bounds.max_entries,
            "maxTotalBytes": bounds.max_total_bytes,
            "maxEntryBytes": bounds.max_entry_bytes,
        }
    return opts


def test_the_health_line_is_the_SAME_STRING_on_both_legs_for_every_state(tmp_path):
    """The parity test above pins the BLOCKED shape. Every OTHER shape an
    operator greps for — DRAINING, OK, UNREADABLE, INACTIVE, SATURATED — is just
    as load-bearing and just as easy to spell differently on one leg.

    MUTATION THAT REDS THIS: reword any state on one leg (or drop the `, N
    queued` from INACTIVE) → the two strings differ. The store-sync terms are in
    the set for the same reason: the Pi leg appends them, so a Python leg that
    does not reds this row instead of shipping a second spelling of one box.
    """
    import os
    import stat

    from tortoise.capture_spool import capture_health_line

    node = _node_that_can_strip_ts()
    ext = (REPO / "tortoise" / "pi-hooks" / "tortoise-capture.ts").as_uri()

    draining = tmp_path / "draining"
    write_spool_entry(draining, _snapshot("drain-1"))

    filed = tmp_path / "filed"
    write_spool_entry(filed, _snapshot("filed-1"))
    flush_spool(filed, _Server().post, now=1000.0)

    inactive = tmp_path / "inactive"
    for i in range(2):
        write_spool_entry(inactive, _snapshot(f"inactive-{i}"))

    unreadable = tmp_path / "unreadable"
    (unreadable / "entries").mkdir(parents=True)

    # The SIXTH state, and the one the whole PR exists to make visible. It is a
    # statement ABOUT the ceilings, so the case carries its own Bounds: the
    # default `max_entries` is 20 000 and a parity fixture that had to build
    # 20 000 entries would never run. One undelivered entry at `max_entries=1`
    # leaves nothing evictable — which is exactly a refusing box.
    from tortoise.capture_spool import Bounds as _Bounds

    saturated_bounds = _Bounds(max_entries=1, max_total_bytes=10_000_000,
                               max_entry_bytes=10_000)
    saturated = tmp_path / "saturated"
    write_spool_entry(saturated, _snapshot("sat-1"), saturated_bounds)

    # #3515 review (P2, parity-regression): the store-sync terms are part of the
    # SAME pinned spelling, so the state the change was made for has to be in
    # the compared set — otherwise both legs can disagree about a dead-lettered
    # box while this row stays green. The sibling store is derived from the
    # spool's PARENT on both legs, so it needs its own parent here.
    sibling = tmp_path / "sibling"
    sibling_spool = sibling / "spool"
    sibling_spool.mkdir(parents=True)
    store = sibling / "store-sync"
    store.mkdir()
    (store / "dead-letter.jsonl").write_text(
        json.dumps({"path": "/s/a.jsonl", "reason": "HTTP 400", "at": 1}) + "\n"
        + json.dumps({"path": "/s/b.jsonl", "reason": "HTTP 415", "at": 2}) + "\n",
        encoding="utf-8",
    )
    (store / "sweep-status.json").write_text(
        json.dumps({"version": 1, "ok": False, "reason": "node_unavailable",
                    "shipped": 0}),
        encoding="utf-8",
    )

    cases = [("draining", draining, None, None),
             ("ok", filed, None, None),
             ("inactive", inactive, "", None),
             ("unreadable", unreadable, None, None),
             ("sibling dead letters + failed sweep", sibling_spool, None, None),
             # Both shapes of SATURATED: the keyless line KEEPS the keyless fact
             # rather than replacing it, because a keyless box is precisely the
             # one that saturates — so the two spellings are pinned separately.
             ("saturated", saturated, "tt_x", saturated_bounds),
             ("saturated (keyless)", saturated, "", saturated_bounds)]
    unreadable.chmod(0o755)
    (unreadable / "entries").chmod(0o000)
    try:
        if os.access(unreadable / "entries", os.R_OK):  # root ignores mode bits
            pytest.skip("running as root")
        driver = tmp_path / "health-parity-every-state.mjs"
        driver.write_text(
            f'import {{ captureHealthLine }} from "{ext}";\n'
            + "".join(
                f'console.log(captureHealthLine({json.dumps(str(d))},'
                f' {json.dumps(_ts_health_opts(k, b))}).line);\n'
                for _, d, k, b in cases),
            encoding="utf-8",
        )
        proc = subprocess.run(
            [node, "--experimental-strip-types", str(driver)],
            capture_output=True, text=True, timeout=60, cwd=str(REPO),
        )
        assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"
        ts_lines = proc.stdout.strip().splitlines()[-len(cases):]
        from tortoise.capture_spool import DEFAULT_BOUNDS as _DEFAULT_BOUNDS

        py_lines = [capture_health_line(
            d, api_key=k, bounds=b if b is not None else _DEFAULT_BOUNDS).line
            for _, d, k, b in cases]
        assert ts_lines == py_lines, f"legs disagree: ts={ts_lines} py={py_lines}"
        assert py_lines == [
            "capture: DRAINING (1 queued)",
            "capture: OK (0 queued)",
            "capture: INACTIVE (no TORTOISE_API_KEY, 2 queued)",
            f"capture: UNREADABLE (cannot list {unreadable / 'entries'})",
            "capture: OK (0 queued), 2 store-sync dead-lettered, "
            "store-sync FAILED (node_unavailable)",
            "capture: SATURATED (1 queued, refusing new captures)",
            "capture: SATURATED (no TORTOISE_API_KEY, 1 queued, "
            "refusing new captures)",
        ], py_lines
    finally:
        (unreadable / "entries").chmod(stat.S_IRWXU)


def test_the_store_sync_terms_name_each_cause_and_never_invent_one(tmp_path):
    """The store-sync suffix has to be TRUE, not merely present (#3515 review).

    The Pi leg appends two terms to whichever SPOOL state it finds; the Python
    leg must spell them identically — but a suffix that fires on a healthy
    backstop would be the false-PASS mirror image of the silence it fixes. So
    every absence case is asserted here too: no substrate, a sweep that
    SUCCEEDED, and a status file that does not parse (unreadable is not failed).

    MUTATION THAT REDS THIS: drop either term; render `FAILED ()` for a reasonless
    failure; treat `ok: true` or a corrupt status as a failure; refuse to append
    to a non-OK spool state.
    """
    from tortoise.capture_spool import capture_health_line

    parent = tmp_path / "box"
    spool = parent / "capture-spool"
    spool.mkdir(parents=True)
    store = parent / "store-sync"

    assert capture_health_line(spool).line == "capture: OK (0 queued)", \
        "no backstop substrates yet: nothing to add"

    store.mkdir()
    (store / "dead-letter.jsonl").write_text(
        json.dumps({"path": "/s/a.jsonl", "reason": "HTTP 400", "at": 1}) + "\n",
        encoding="utf-8",
    )
    assert capture_health_line(spool).line == (
        "capture: OK (0 queued), 1 store-sync dead-lettered"
    )

    ok_sweep = json.dumps({"version": 1, "ok": True, "shipped": 3})
    (store / "sweep-status.json").write_text(ok_sweep, encoding="utf-8")
    assert capture_health_line(spool).line == (
        "capture: OK (0 queued), 1 store-sync dead-lettered"
    ), "a sweep that RAN and SUCCEEDED says nothing"

    (store / "sweep-status.json").write_text("{not json", encoding="utf-8")
    assert capture_health_line(spool).line == (
        "capture: OK (0 queued), 1 store-sync dead-lettered"
    ), "an unparseable status is not evidence of a failure"

    (store / "sweep-status.json").write_text(
        json.dumps({"version": 1, "ok": False, "reason": "node_too_old"}),
        encoding="utf-8",
    )
    assert capture_health_line(spool).line == (
        "capture: OK (0 queued), 1 store-sync dead-lettered, "
        "store-sync FAILED (node_too_old)"
    )

    (store / "sweep-status.json").write_text(json.dumps({"ok": False}), encoding="utf-8")
    assert capture_health_line(spool).line == (
        "capture: OK (0 queued), 1 store-sync dead-lettered, store-sync FAILED"
    ), "a reasonless failure is named without empty parentheses"

    write_spool_entry(spool, _snapshot("suffix-draining"))
    line = capture_health_line(spool)
    assert line.state == "draining", "the terms never move the SPOOL's own state"
    assert line.line == (
        "capture: DRAINING (1 queued), 1 store-sync dead-lettered, store-sync FAILED"
    )


def test_the_drain_reports_a_BLOCKED_spool_on_its_own_stderr(tmp_path, monkeypatch,
                                                            capsys):
    """The drain run BY HAND must explain the spool it could not file, and must
    NOT add a line to every run. (The SessionStart hook backgrounds the drain
    with `>/dev/null 2>&1`, so this is an operator's line, not the fleet's
    health surface — the durable answers are `session health` / `doctor`.)

    MUTATION THAT REDS THIS: print nothing, or print for DRAINING/OK too.
    """
    from tortoise import __main__ as cli

    monkeypatch.setattr(cli, "_capture_key_presence", lambda: "tt_configured")

    # The SEAM substrate is pinned too (#6388): the drain now also reports a
    # capture seam that differs from the shipped artifact, so "a quiet spool
    # prints nothing" was silently an assertion about THIS developer's
    # `~/.pi/agent/extensions/` — which on a box with an older install made the
    # line assert the very silence #6388 was filed for. A clean install in a
    # hermetic HOME is the state this test means by "no noise".
    seam_home = tmp_path / "seam-home"
    seam_home.mkdir()
    monkeypatch.setenv("HOME", str(seam_home))
    # ...and every OTHER contract root: OpenClaw's resolves through this override.
    monkeypatch.delenv("OPENCLAW_STATE_DIR", raising=False)
    from tortoise.capture_install import install_capture
    assert install_capture("pi", home=seam_home).error == ""

    blocked = tmp_path / "blocked"
    write_spool_entry(blocked, _snapshot("drain-blocked"))
    flush_spool(blocked, _Server(PostOutcome(ok=False, status=402, detail="quota")).post,
                now=1000.0)
    monkeypatch.setattr("tortoise.capture_spool.spool_dir", lambda: blocked)
    cli._print_capture_health()
    err = capsys.readouterr().err
    assert "capture: BLOCKED (1 queued, 402 quota)" in err, err

    # A spool the drain could not READ must also be printed: silence there is
    # the empty-backlog reading this issue removed.
    unreadable = tmp_path / "unreadable"
    (unreadable / "entries").mkdir(parents=True)
    unreadable.chmod(0o755)
    (unreadable / "entries").chmod(0o000)
    import os
    if not os.access(unreadable / "entries", os.R_OK):
        monkeypatch.setattr("tortoise.capture_spool.spool_dir", lambda: unreadable)
        cli._print_capture_health()
        err = capsys.readouterr().err
        assert "capture: UNREADABLE (cannot list" in err, err
        (unreadable / "entries").chmod(0o755)

    # A DRAINING spool is the live session awaiting its own final flush, and an
    # OK one has nothing to say: neither may add noise to every drain.
    for quiet_state in ("draining", "ok"):
        quiet = tmp_path / quiet_state
        if quiet_state == "draining":
            write_spool_entry(quiet, _snapshot("live-session"))
        monkeypatch.setattr("tortoise.capture_spool.spool_dir", lambda q=quiet: q)
        cli._print_capture_health()
        assert capsys.readouterr().err == "", (
            f"a {quiet_state} spool must not add noise to every drain")


def test_quota_is_named_by_STATUS_and_the_servers_CODE_never_by_generic_prose(tmp_path):
    """#4614 (a recorded decision in `hosted_api`) made the 402 carry a
    machine-readable category precisely because capture clients are FORBIDDEN
    from prose-matching the message. So a bare 402 IS a quota refusal, the
    server's own 402 category is named as itself, and the endpoint's
    fail-closed 500 body (`Quota check failed: …`, no category) is NOT — that is
    a database failure, and reporting it as a quota block sends an operator to
    raise a tier over an outage.

    MUTATION THAT REDS THIS: classify on `"quota" in detail` → the 500 becomes a
    block, and the bare 402 stops being one.
    """
    from tortoise.capture_spool import PostOutcome as PO
    from tortoise.capture_spool import capture_health_line, quota_refusal

    quiet402 = tmp_path / "quiet-402"
    for i in range(3):
        write_spool_entry(quiet402, _snapshot(f"quiet-{i}"))
    refused = flush_spool(
        quiet402, _Server(PO(ok=False, status=402, detail="payment required")).post,
        now=1000.0,
    )
    assert refused.quota_refusals == 3, "a 402 is a quota refusal whatever it says"
    assert capture_health_line(quiet402).line == \
        "capture: BLOCKED (3 queued, 402 quota)"

    loud500 = tmp_path / "loud-500"
    for i in range(3):
        write_spool_entry(loud500, _snapshot(f"loud-{i}"))
    failed = flush_spool(
        loud500,
        _Server(PO(ok=False, status=500,
                   detail="Quota check failed: connection refused")).post,
        now=1000.0,
    )
    assert failed.quota_refusals == 0, "prose mentioning quota is NOT a quota refusal"
    assert failed.quota is None
    assert capture_health_line(loud500).line == "capture: DRAINING (3 queued)"

    # The org's SPEND CAP is a 402 category too, and it is named as ITSELF: the
    # operator who reads "quota" buys a plan that cannot lift it.
    cap = tmp_path / "spend-cap"
    write_spool_entry(cap, _snapshot("cap"))
    capped = flush_spool(
        cap, _Server(PO(ok=False, status=402,
                        detail='{"code": "cohort_cost_cap"}')).post, now=1000.0)
    assert capped.quota == {"status": 402, "code": "cohort_cost_cap",
                            "detail": '{"code": "cohort_cost_cap"}'}
    assert capture_health_line(cap).line == \
        "capture: BLOCKED (1 queued, 402 cohort_cost_cap)"
    assert quota_refusal(PO(ok=True, status=200)) is None


def test_the_spool_ceilings_are_finite_and_identical_on_both_legs(tmp_path):
    """ACCEPTANCE (3), as SHIPPED. The caps were deliberately NOT lowered to the
    size of the measured incident (a blocked box's captures are the user's data,
    and evicting them to make a number look better is the loss the retry policy
    exists to prevent): the defect was the INLINE flush, not the ceiling. What
    was never pinned is the pair itself — the eviction test elsewhere supplies
    its OWN bounds, so both shipped constants could become Infinity and every
    suite would stay green. The two legs share the directory, so they must also
    agree on the numbers: a divergence would evict different captures depending
    on which harness wrote last.

    MUTATION THAT REDS THIS: raise a ceiling on one leg only.
    """
    from tortoise import capture_spool

    assert capture_spool.SPOOL_MAX_ENTRIES == 20000
    assert capture_spool.SPOOL_MAX_TOTAL_BYTES == 256 * 1024 * 1024

    node = _node_that_can_strip_ts()
    ext = (REPO / "tortoise" / "pi-hooks" / "tortoise-capture.ts").as_uri()
    driver = tmp_path / "ceilings.mjs"
    driver.write_text(
        f'import {{ SPOOL_MAX_ENTRIES, SPOOL_MAX_TOTAL_BYTES }} from "{ext}";\n'
        "console.log(JSON.stringify([SPOOL_MAX_ENTRIES, SPOOL_MAX_TOTAL_BYTES]));\n",
        encoding="utf-8",
    )
    proc = subprocess.run(
        [node, "--experimental-strip-types", str(driver)],
        capture_output=True, text=True, timeout=60, cwd=str(REPO),
    )
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"
    assert json.loads(proc.stdout.strip().splitlines()[-1]) == [
        capture_spool.SPOOL_MAX_ENTRIES, capture_spool.SPOOL_MAX_TOTAL_BYTES,
    ]


def test_a_duplicate_meta_counts_each_session_log_once_in_saturation_and_prune(tmp_path):
    """#14359 shape 2 — a hand-placed second meta naming the same session_id must
    not move the ceilings off what is on disk.

    `_entry_bytes` keys off the meta's own `session_id` field, while the cheap
    admission scan sums each file once. Every reader/writer addresses an entry by
    `entry_key(session_id)`, so a meta whose file stem disagrees with its
    `session_id` is an UNUSABLE meta — counted through the unreadable class and
    repaired — never a second entry for that session. Treating it as a duplicate
    entry discounted its bytes from the byte ceiling and inflated the count, so
    `prune_spool` could evict a real FILED entry for a phantom slot.

    MUTATION THAT REDS THIS: treat a meta whose file stem disagrees with its
    `session_id` as a readable meta, or drop its bytes from the ceiling.
    """
    from tortoise.capture_spool import (
        count_pending_captures,
        prune_spool,
        spool_saturated,
    )

    # (1) an UNFILED entry plus a disagreeing meta copy. The health read sees
    # the bytes on disk; the repairing scan treats the copy as unusable.
    unfiled_root = tmp_path / "unfiled"
    sid = "14359-dup-unfiled"
    write_spool_entry(unfiled_root, _snapshot(sid))
    entries = unfiled_root / "entries"
    dup_meta = entries / "dup.meta.json"
    dup_meta.write_text(
        (entries / f"{entry_key(sid)}.meta.json").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    on_disk = sum(p.stat().st_size for p in entries.iterdir())
    assert spool_saturated(
        unfiled_root, Bounds(max_total_bytes=on_disk - 1), repair=False
    ) is True, (
        "the health read must see the disagreeing meta's bytes on disk")
    assert count_pending_captures(unfiled_root) == \
        capture_health_line(unfiled_root).queued == 2, (
        "the two pending-count surfaces must agree on the unusable meta")
    assert spool_saturated(
        unfiled_root, Bounds(max_total_bytes=on_disk + 1)) is False
    assert not dup_meta.exists(), (
        "the repairing scan must treat the disagreeing meta as unusable and remove it")
    assert read_spool_meta(unfiled_root, sid) is not None
    assert entry_key("a\ud800b") == "45e334b6c74ca5db8d8f8fcd1157fb31", (
        "entry_key must encode a lone surrogate like the Pi leg (cross-leg stem parity)")

    # (2) prune with the disagreeing meta still present must not evict a FILED
    # entry to pay for bytes the duplicate meta does not own.
    filed_root = tmp_path / "filed"
    fsid = "14359-dup-filed"
    write_spool_entry(filed_root, _snapshot(fsid))
    flush_spool(filed_root, _Server().post, now=1000.0)
    assert read_spool_meta(filed_root, fsid)["filed_key"]
    fedir = filed_root / "entries"
    (fedir / "dup.meta.json").write_text(
        (fedir / f"{entry_key(fsid)}.meta.json").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    canonical = sum(
        (fedir / f"{entry_key(fsid)}.{suffix}").stat().st_size
        for suffix in ("meta.json", "turns.jsonl")
        if (fedir / f"{entry_key(fsid)}.{suffix}").exists()
    )
    ceiling = Bounds(max_total_bytes=canonical + 1)
    assert prune_spool(filed_root, None, ceiling) == [], (
        "a duplicate meta must not make prune evict a filed entry for a copy "
        "that is not on disk")
    assert read_spool_meta(filed_root, fsid) is not None

    # (3) the COUNT axis: the disagreeing meta must not add a phantom slot that
    # evicts a second real FILED entry at max_entries=1.
    evict_root = tmp_path / "evict"
    older = "14359-dup-evict-a"
    newer = "14359-dup-evict-b"
    write_spool_entry(evict_root, _snapshot(older))
    flush_spool(evict_root, _Server().post, now=1000.0)
    write_spool_entry(evict_root, _snapshot(newer))
    flush_spool(evict_root, _Server().post, now=2000.0)
    evdir = evict_root / "entries"
    (evdir / "dup.meta.json").write_text(
        (evdir / f"{entry_key(newer)}.meta.json").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    prune_spool(evict_root, None, Bounds(max_entries=1, max_total_bytes=1 << 30))
    assert read_spool_meta(evict_root, newer) is not None, (
        "the disagreeing meta added a count slot and evicted a real filed entry")


def test_flush_spool_min_idle_seconds_holds_recent_and_fails_open_on_bad_timestamps(
        tmp_path):
    """#17757: untargeted `flush_spool(..., min_idle_seconds=900)` holds back
    recently updated entries without charging `attempts` or setting backoff,
    excludes them from unresolved-destination counts, releases them once idle
    or targeted, and fails open on missing/unparseable/future (>60s) timestamps."""
    from datetime import UTC, datetime

    root = tmp_path / "spool"
    sid = "17757-idle-session"
    write_spool_entry(root, _snapshot(sid))
    meta = read_spool_meta(root, sid)
    updated_ms = datetime.fromisoformat(
        meta["updated_at"].replace("Z", "+00:00")).timestamp() * 1000.0
    srv = _Server()

    # Too recent (60s < 900s): held back, zero attempts, no backoff, not miscounted
    # as unresolved destination.
    s_recent = flush_spool(
        root, srv.post, now=updated_ms + 60_000.0,
        min_idle_seconds=900.0,
        destination_resolver=lambda _d: srv.post,
    )
    assert s_recent.held_back == 1
    assert s_recent.attempted == 0
    assert s_recent.held_unresolved_destination == 0
    assert s_recent.held_unresolved_credential == 0
    meta_after = read_spool_meta(root, sid)
    assert meta_after["attempts"] == 0
    assert meta_after["next_attempt_at_ms"] == 0
    assert srv.posts == 0

    # Targeted pass bypasses min_idle_seconds (for `session capture` / probes).
    s_targeted = flush_spool(
        root, srv.post, now=updated_ms + 60_000.0,
        only_session_id=sid, min_idle_seconds=900.0,
    )
    assert s_targeted.filed == 1 and srv.posts == 1

    # New entry aged >= 900s files on untargeted drain.
    sid2 = "17757-settled-session"
    write_spool_entry(root, _snapshot(sid2))
    meta2 = read_spool_meta(root, sid2)
    updated2_ms = datetime.fromisoformat(
        meta2["updated_at"].replace("Z", "+00:00")).timestamp() * 1000.0
    s_settled = flush_spool(
        root, srv.post, now=updated2_ms + 901_000.0, min_idle_seconds=900.0)
    assert s_settled.filed == 1 and srv.posts == 2

    # Missing, unparseable, and far-future (>60s skew) updated_at fail open.
    for label, bad_ts in (
        ("missing", None),
        ("garbage", "not-a-timestamp"),
        ("future", datetime.fromtimestamp(
            (updated2_ms + 3_600_000.0) / 1000.0, tz=UTC).isoformat()),
    ):
        bsid = f"17757-bad-{label}"
        write_spool_entry(root, _snapshot(bsid))
        bmeta = read_spool_meta(root, bsid)
        if bad_ts is None:
            bmeta.pop("updated_at", None)
        else:
            bmeta["updated_at"] = bad_ts
        (root / "entries" / f"{entry_key(bsid)}.meta.json").write_text(
            json.dumps(bmeta), encoding="utf-8")
        res = flush_spool(root, srv.post, now=updated2_ms + 1_000.0,
                          min_idle_seconds=900.0)
        assert res.filed == 1, (label, res)


def test_cli_drain_retry_terminal_and_explicit_zero_bypass_antigravity_idle_floor(
        tmp_path, monkeypatch, capsys):
    """#17757 review: the idle floor must not be a silent, un-overridable hold.

    A plain drain reports the idle hold; `--retry-terminal` keeps its documented
    "retry it now" contract for the entries whose terminal marker it cleared,
    while still holding a fresh live Antigravity session; an explicit
    `--min-idle-seconds 0` disables the floor too.
    """
    from tortoise import __main__ as cli
    from tortoise.capture_spool import key_fingerprint

    monkeypatch.setenv("TORTOISE_CAPTURE", "1")
    dest = {"endpoint": "http://test", "org_id": None, "graph_id": None}
    fp = key_fingerprint("test-key")

    def _ag_snapshot(sid: str) -> Snapshot:
        return Snapshot(
            session_id=sid,
            turns=list(TURNS),
            source="t.jsonl",
            machine_id="m" * 64,
            harness="antigravity",
            destination=dest,
            credential_fingerprint=fp,
        )

    write_spool_entry(tmp_path, _ag_snapshot("17757-ag-terminal"))
    flush_spool(tmp_path, lambda p: PostOutcome(ok=False, status=422, detail="bad"),
                only_session_id="17757-ag-terminal")
    assert read_spool_meta(tmp_path, "17757-ag-terminal").get("terminal_failure")
    write_spool_entry(tmp_path, _ag_snapshot("17757-ag-fresh"))

    server = _Server()
    monkeypatch.setattr("tortoise.capture_spool.spool_dir", lambda: tmp_path)
    monkeypatch.setattr(cli, "_resolve_config_path",
                        lambda *a, **k: (None, {}, "test-key", "http://test"))
    monkeypatch.setattr(cli, "_session_post", lambda *a, **k: server.post)

    assert cli.main(["session", "drain"]) == 0
    err = capsys.readouterr().err
    assert "held back 1 (1 idle-debounced)" in err, err
    assert "terminal 1" in err, err
    assert server.sessions == {}

    assert cli.main(["session", "drain", "--retry-terminal"]) == 0
    assert "17757-ag-terminal" in server.sessions
    assert "17757-ag-fresh" not in server.sessions, (
        "--retry-terminal bypassed the idle floor for a fresh non-terminal session")

    assert cli.main(["session", "drain", "--min-idle-seconds", "0"]) == 0
    assert "17757-ag-fresh" in server.sessions
