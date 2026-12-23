"""#15094 item 3 — the durable, non-resetting alarm for a LOST record write.

THE DEFECT. `record_write_failures_durability.lost` existed only as an
in-process Prometheus counter republished on `/health`. The counters reset on
deploy or crash, so a lost write in one process left no durable trace, and the
Dec 22 verification of #15094 recorded the alarm as the one remaining unmet
requirement.

WHAT THESE LEGS PIN, one per acceptance bullet:

* **first lost write files one durable incident** — the single counter writer
  (`monitoring.record_record_write_failure`) dispatches `RECORD_WRITES_LOST`
  through the shared `operator_alert` → `AlertStore` path. The R2 dedup sentinel
  survives a process restart, so a fresh store over the SAME storage ADOPTS the
  open incident instead of re-filing it or clearing it: the alarm does not reset
  with the counter.
* **a lagging write does not fire it** — `lagging` means a journal line exists
  and a replay heals it; only the `lost` class can never be healed.
* **a broken alert path never masks the refusal** — an alert-channel exception
  cannot raise out of the counter writer and the refusal is still counted.
* **the payload is bounded and content-free** — driven through the real door
  with a record whose point content is a marker and a tenant id; the filed
  incident carries only the closed `reason` token and the bounded `cause`
  token, never the row content, the tenant, or an unbounded string.
"""

from __future__ import annotations

import json
import re

import tortoise.monitoring as monitoring
import tortoise.operator_alert as oa
from tortoise import record_writer as rw
from tortoise.alert_store import AlertStore
from tortoise.hosted_backup import MemoryStorage

DSN = "postgresql://probe:probe@record.invalid:5432/probe"
TENANT = ("org-15094-secret", "graph-15094-secret")


class _Channels:
    """Fake GitHub + Telegram transport (the ``test_operator_alert`` shape)."""

    def __init__(self):
        self.issues: dict[int, tuple[str, str]] = {}
        self.closed: list[int] = []
        self.telegram: list[str] = []
        # Adoption evidence: the store asks whether the sentinel's issue is
        # still live only on a DEDUP/adopt path, never on the first filing.
        self.issue_open_checks: list[int] = []
        self._next = 1

    def file_issue(self, title, body):
        number = self._next
        self._next += 1
        self.issues[number] = (title, body)
        return number

    def close_issue(self, number, comment=None):
        self.closed.append(number)

    def search_open(self, kind, org_id=""):
        return []

    def push_telegram(self, text):
        self.telegram.append(text)

    def issue_open(self, number):
        self.issue_open_checks.append(number)
        return True


def _wire(monkeypatch):
    storage = MemoryStorage()
    channels = _Channels()

    def build():
        return AlertStore(
            storage, file_issue=channels.file_issue,
            close_issue=channels.close_issue,
            search_open=channels.search_open,
            push_telegram=channels.push_telegram,
            issue_open=channels.issue_open,
            repo="daniel-ospina/tortoise", assignee="daniel-ospina")

    monkeypatch.setattr(oa, "alert_store", build)
    return storage, channels, build


def _filed_detail(body: str) -> dict:
    match = re.search(r"\*\*Detail:\*\* ```(.*?)```", body, re.S)
    assert match, f"the incident body carries no Detail block: {body}"
    return json.loads(match.group(1))


def _armed(monkeypatch):
    monkeypatch.setenv(rw.RECORD_DSN_ENV, DSN)
    monkeypatch.delenv(rw.RECORD_SINGLE_TENANT_ENV, raising=False)
    monkeypatch.delenv("TORTOISE_RECORD_ORG_ID", raising=False)
    monkeypatch.delenv("TORTOISE_RECORD_GRAPH_ID", raising=False)
    monkeypatch.setattr(rw, "_breaker_open_until", 0.0, raising=False)
    monkeypatch.setattr(rw, "LIVE_WRITE_RETRY_BACKOFF_SECONDS", 0.0)


# ── (a) one durable incident, deduped across repeats and a restart ──────────

def test_first_lost_write_files_one_durable_incident_across_a_restart(monkeypatch):
    _storage, channels, build = _wire(monkeypatch)

    monitoring.record_record_write_failure(
        "write_failed", lost=True, cause="AdminShutdown/57P01")
    assert oa.join_operator_alerts(timeout=5.0) == 0
    assert len(channels.issues) == 1

    title, body = next(iter(channels.issues.values()))
    assert "RECORD_WRITES_LOST" in title
    detail = _filed_detail(body)
    assert detail["reason"] == "write_failed"
    assert detail["cause"] == "AdminShutdown/57P01"

    # Repeat losses in the same process are throttled / deduped: no issue storm.
    for _ in range(5):
        monitoring.record_record_write_failure(
            "write_failed", lost=True, cause="AdminShutdown/57P01")
    assert oa.join_operator_alerts(timeout=5.0) == 0
    assert len(channels.issues) == 1
    assert channels.issue_open_checks == [], (
        "repeat losses reached the alert store instead of being throttled in-process")

    # A process RESTART clears the in-process throttle and the /health counters,
    # but the R2 dedup sentinel survives: the next lost write adopts the open
    # incident — it neither files a second issue nor resolves the first.
    oa.reset_operator_alert_state_for_tests()
    monkeypatch.setattr(oa, "alert_store", lambda: build())
    monitoring.record_record_write_failure(
        "write_failed", lost=True, cause="AdminShutdown/57P01")
    assert oa.join_operator_alerts(timeout=5.0) == 0
    assert channels.issue_open_checks == [1], (
        "the post-restart lost write never reached the alert store's adoption "
        "check — it was dropped instead of adopting the open incident")
    assert len(channels.issues) == 1, (
        "a restarted process re-filed the incident instead of adopting the "
        "durable dedup sentinel")
    assert channels.closed == [], (
        "a restarted process cleared the open incident instead of adopting it")


# ── (b) a recoverable (lagging) write must not fire the lost alarm ──────────

def test_a_lagging_write_does_not_fire_the_lost_alarm(monkeypatch):
    _storage, channels, _build = _wire(monkeypatch)
    monitoring.record_record_write_failure(
        "write_failed", lost=False, cause="QueryCanceled/57014")
    assert oa.join_operator_alerts(timeout=5.0) == 0
    assert channels.issues == {}, (
        "a lagging write has a journal line and a replay heals it; paging the "
        "lost alarm for it would send the operator to a recovery that cannot exist")


# ── (c) the alert plane can never break or mask the refusal count ───────────

def test_a_broken_alert_path_cannot_mask_or_break_the_lost_write_count(
        monkeypatch):
    called = []

    def _boom(reason, cause=None):
        called.append((reason, cause))
        raise RuntimeError("alert channel down")

    # Stub the seam the new suppress guards — the alert reporter itself, not
    # the store (which alert_operator already catches internally).
    monkeypatch.setattr(oa, "alert_record_writes_lost", _boom)
    before = monitoring.record_write_failure_counts().get("write_failed", 0)

    monitoring.record_record_write_failure(
        "write_failed", lost=True, cause="AdminShutdown/57P01")

    assert called == [("write_failed", "AdminShutdown/57P01")], (
        "the lost-write alarm seam was never reached")
    after = monitoring.record_write_failure_counts().get("write_failed", 0)
    assert after == before + 1, (
        "an alert-channel failure masked the lost-write refusal count")
    assert monitoring.record_refusing()["durability"] == "lost"


# ── (d) end-to-end through the door: bounded, content-free payload ──────────

class _Refused(Exception):
    pgcode = "23514"


def test_the_lost_alarm_payload_is_bounded_and_carries_no_row_or_tenant_content(
        monkeypatch):
    _storage, channels, _build = _wire(monkeypatch)
    _armed(monkeypatch)
    marker = "POINT-CONTENT-MUST-NEVER-PUBLISH"

    def _refuse(*_args, **_kwargs):
        raise _Refused(marker)

    monkeypatch.setattr(rw, "write_records", _refuse)
    record = {
        "type": "PointAdded", "ts": "2026-12-23T00:00:00Z",
        "id": "pt_da39a3ee5e6b4b0d3255bfef95601890",
        "point": {"id": "pt_da39a3ee5e6b4b0d3255bfef95601890",
                  "content": marker, "pointKind": "claim"},
    }
    result = rw.write_live_record(
        record, tenant=TENANT, seq=None, allocate=True, journal_skipped=True)
    assert result is not None and result.refusal == "write_failed", result

    assert oa.join_operator_alerts(timeout=5.0) == 0
    assert len(channels.issues) == 1
    _title, body = next(iter(channels.issues.values()))
    detail = _filed_detail(body)
    assert set(detail) == {"reason", "cause"}, (
        f"the incident detail vocabulary grew past the closed set: {detail}")
    assert detail["reason"] == "write_failed"
    assert detail["cause"] == "_Refused/23514"
    assert marker not in body, "row content leaked into the durable public issue"
    assert "org-15094-secret" not in body
    assert "graph-15094-secret" not in body


def test_the_reporter_emits_a_bounded_closed_detail(monkeypatch):
    _storage, channels, _build = _wire(monkeypatch)
    oa.alert_record_writes_lost("write_failed", "X" * 500)
    assert oa.join_operator_alerts(timeout=5.0) == 0
    assert len(channels.issues) == 1
    _title, body = next(iter(channels.issues.values()))
    detail = _filed_detail(body)
    assert 0 < len(detail["cause"]) <= 96
    assert detail["reason"] == "write_failed"

    # The cause-less shape is the common one (circuit_open, no_tenant,
    # malformed_dsn, journal_collision all state no cause): no invented key.
    oa.reset_operator_alert_state_for_tests()
    _storage2, channels2, _build2 = _wire(monkeypatch)
    oa.alert_record_writes_lost("R" * 500)
    assert oa.join_operator_alerts(timeout=5.0) == 0
    assert len(channels2.issues) == 1
    _title2, body2 = next(iter(channels2.issues.values()))
    detail2 = _filed_detail(body2)
    assert set(detail2) == {"reason"}, (
        f"a cause-less lost write must not invent a cause: {detail2}")
    assert 0 < len(detail2["reason"]) <= 64
