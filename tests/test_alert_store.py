"""Tests for tortoise/alert_store.py — the per-incident dedup state machine."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from tortoise.alert_store import AlertStore
from tortoise.hosted_backup import MemoryStorage


@pytest.fixture(autouse=True)
def _pre_3146_window(monkeypatch):
    """Pin the recovery window to 1 for the LIFECYCLE tests in this module.

    #3146 made recovery a hysteresis condition, so a window-declared kind
    (``STALE``, ``R2_DOWN``, ...) now needs N consecutive healthy observations
    to clear. The tests here exercise the resolve MECHANICS — close, delete,
    telegram, cooldown, aliases, authority — not the window, and they would
    otherwise have to call ``resolve_incident`` twice to reach the path they
    assert on. ``ALERT_RECOVERY_STREAK=1`` is the config contract's own "clear
    now" lever, so pinning it here keeps each test asserting exactly one
    behaviour (the resolve mechanism) while the window gets its own dedicated
    tests below (``test_recovery_window_*``), which delete this override and
    exercise the DECLARED default.
    """
    monkeypatch.setenv("ALERT_RECOVERY_STREAK", "1")


class _FakeChannels:
    def __init__(self):
        self.issues: dict[int, str] = {}      # number -> title
        self.bodies: dict[int, str] = {}      # number -> filed body (#3293)
        self.closed: list[int] = []
        self.comments: list[tuple[int, str]] = []
        self.telegram: list[str] = []
        self.search_calls: list[str] = []
        self.fail_file = False
        self.fail_push = False
        self.fail_search = False
        self.fail_close = False
        self.search_impl = None
        self._next = 1

    def file_issue(self, title, body):
        if self.fail_file:
            raise RuntimeError("github down")
        n = self._next
        self._next += 1
        self.issues[n] = title
        self.bodies[n] = body
        return n

    def close_issue(self, number, comment=None):
        if self.fail_close:
            raise RuntimeError("github unreachable")
        self.closed.append(number)
        if comment:
            self.comments.append((number, comment))

    def search_open(self, kind, org_id=""):
        if self.fail_search:  # #3029: a transport/rate-limit failure
            raise RuntimeError("search: rate limit exceeded")
        self.search_calls.append((kind, org_id))
        return [
            n for n, t in self.issues.items()
            if f"[DR] {kind}" in t
            and (org_id == "" or t.endswith(f" — {org_id}"))
            and n not in self.closed
        ]

    def push_telegram(self, text):
        if self.fail_push:
            raise RuntimeError("telegram down")
        self.telegram.append(text)


def _store(channels, storage=None, issue_open=None, writer="unspecified",
           *, now=None, close_cooldown_min=None) -> AlertStore:
    # ``close_cooldown_min`` is omitted when not given so the pre-fix behaviour
    # can be exercised against this same fixture in a RED demonstration.
    extra = {} if close_cooldown_min is None else {"close_cooldown_min": close_cooldown_min}
    return AlertStore(
        storage or MemoryStorage(),
        file_issue=channels.file_issue,
        close_issue=channels.close_issue,
        search_open=channels.search_open,
        push_telegram=channels.push_telegram,
        issue_open=issue_open,
        default_writer=writer,
        repo="daniel-ospina/tortoise",
        assignee="daniel-ospina",
        now=now,
        **extra,
    )


def test_open_once_files_issue_and_pushes():
    ch = _FakeChannels()
    store = _store(ch)
    assert store.open_incident("STALE", "team_x") is True
    assert len(ch.issues) == 1
    assert "[DR] STALE" in list(ch.issues.values())[0]  # noqa: RUF015
    assert len(ch.telegram) == 1
    assert "STALE" in ch.telegram[0]


def test_repeat_open_reuses_incident():
    """While the incident is open, repeats never file again (per-incident dedup)."""
    ch = _FakeChannels()
    store = _store(ch)
    store.open_incident("STALE", "team_x")
    store.open_incident("STALE", "team_x")
    store.open_incident("STALE", "team_x")
    assert len(ch.issues) == 1
    assert len(ch.telegram) == 1


def test_resolve_closes_and_delete_to_resolve():
    """Recovery closes the issue + deletes the dedup object; a later recurrence
    is a NEW incident (new issue number)."""
    ch = _FakeChannels()
    store = _store(ch)
    store.open_incident("STALE", "team_x")
    first = list(ch.issues)[0]  # noqa: RUF015
    assert store.resolve_incident("STALE", "team_x") is True
    assert ch.closed == [first]
    assert len(ch.telegram) == 2  # open + resolved
    assert "resolved" in ch.telegram[1].lower()
    # Recurrence → new incident, new issue.
    store.open_incident("STALE", "team_x")
    assert len(ch.issues) == 2
    assert store.resolve_incident("STALE", "team_x") is True


def test_adopter_does_not_double_file():
    """A 412 loser adopts the winner's issue_number and never files again."""
    ch = _FakeChannels()
    s1 = _store(ch)
    s2 = _store(ch)
    s1.open_incident("STALE")
    s2.open_incident("STALE")  # loser — must adopt, not file
    assert len(ch.issues) == 1


def test_create_then_die_window_is_not_silent():
    """Winner died between create and backfill: the adopter finds a placeholder,
    becomes the filer (via GH-search fallback), and files exactly once."""
    ch = _FakeChannels()
    storage = MemoryStorage()

    # First actor opens but its filing fails (GH down) — placeholder remains.
    ch.fail_file = True
    s1 = _store(ch, storage)
    s1.open_incident("STALE")
    assert ch.issues == {}
    ch.fail_file = False

    # Second actor adopts the placeholder; GH-search finds nothing; becomes filer.
    s2 = _store(ch, storage)
    s2.open_incident("STALE")
    assert len(ch.issues) == 1


def test_suppression_pauses_kind():
    ch = _FakeChannels()
    store = _store(ch)
    store._storage.upload(
        "ops/suppression.json",
        json.dumps({"STALE": {"until": "2099-01-01T00:00:00+00:00"}}).encode(),
    )
    assert store.open_incident("STALE") is False
    assert ch.issues == {}
    assert ch.telegram == []


def test_pending_push_retried_by_daemon():
    ch = _FakeChannels()
    ch.fail_push = True
    store = _store(ch)
    store.open_incident("STALE")  # issue filed, push parked
    assert ch.telegram == []
    pending = store._storage.list("ops/pending-push/")
    assert len(pending) == 1
    ch.fail_push = False
    assert store.retry_pending() == 1
    assert len(ch.telegram) == 1
    assert store._storage.list("ops/pending-push/") == []


# ── Channel independence (#673) ─────────────────────────────────────────────

def test_telegram_failure_does_not_block_github_issue():
    """When Telegram is down, the GitHub issue MUST still be filed.
    The incident lifecycle treats Telegram as best-effort — a failed push
    parks a pending-push blob and the issue filing proceeds normally."""
    ch = _FakeChannels()
    ch.fail_push = True  # Telegram down
    store = _store(ch)
    assert store.open_incident("STALE", "team_x") is True
    # Issue was filed.
    assert len(ch.issues) == 1
    assert "[DR] STALE" in list(ch.issues.values())[0]  # noqa: RUF015
    # Telegram was NOT pushed (parked instead).
    assert ch.telegram == []
    assert len(store._storage.list("ops/pending-push/")) == 1


def test_github_failure_does_not_block_telegram_push():
    """When GitHub is down, Telegram MUST still push.
    The issue filing fails but Telegram push still fires (best-effort)
    on the next polling cycle when the adopter picks up the placeholder."""
    ch = _FakeChannels()
    ch.fail_file = True  # GitHub down
    store = _store(ch)
    # open_incident tries to file → fails → still returns True (became filer
    # but couldn't file or push yet — placeholder state).
    store.open_incident("STALE")
    # Neither channel fired yet (both blocked by GH-down in this cycle).
    assert ch.issues == {}
    assert ch.telegram == []
    # On the next poll, a second call (adopter) picks up the placeholder,
    # GH-search finds nothing, files the issue, THEN pushes Telegram.
    ch.fail_file = False
    store.open_incident("STALE")
    assert len(ch.issues) == 1
    assert len(ch.telegram) == 1


def test_a_create_failure_is_also_recorded_as_a_deferred_filing():
    """BOTH ways `_become_filer` defers are published, not just the search arm.

    A fine-grained token's `search`, `issues: write` and `Contents: write` grants
    are SEPARATE (#10930), so a credential can search perfectly while every WRITE
    403s — the app can then file NOTHING. Recording only the search failure left
    `/status.alert_deferred` byte-identical to a healthy path for that class, so
    the driver filed no ALERTER_DOWN while the whole alert path was deaf: the
    exact #3033 condition this signal exists to expose, and the class the runbook
    row and the filed body's triage paragraph both already promise is covered
    (#15957 review).
    """
    from tortoise.alert_store import alert_path_health, reset_alert_path_health_for_tests

    reset_alert_path_health_for_tests()
    ch = _FakeChannels()
    ch.fail_file = True          # the SEARCH succeeds; only the WRITE fails
    store = _store(ch)
    assert store.open_incident("STALE") is True

    block = alert_path_health()
    assert block["count"] == 1, "a refused WRITE is a deferral too"
    assert block["kinds"] == {"STALE": 1}
    assert block["last_error"] == "RuntimeError", (
        "the exception TYPE is what tells an operator this is a write/auth fault, "
        "not the search quota the sibling arm reports")
    assert block["last_error_status"] is None, (
        "a non-HTTP fault carries NO status — unmeasured, never a fabricated 0")
    assert block["age_s"] is not None
    reset_alert_path_health_for_tests()


def test_the_deferred_filing_publishes_the_http_status_not_only_the_type():
    """#15957 review: the numeric status is the datum the triage keys on.

    `github_issue._request` wraps EVERY GitHub failure into `GithubApiError`, so
    the TYPE NAME is identical for an expired PAT (401), a search quota (403/429)
    and a transport fault (0). The runbook row and the filed body both tell the
    operator to pick a remedy by that distinction, so publishing only the type
    name made the guidance unactionable. The status is an INT, which keeps the
    "never publish the error TEXT" invariant (a number cannot carry a request URL
    or a credential fragment).
    """
    from tortoise.alert_store import (
        alert_path_health,
        record_deferred_filing,
        reset_alert_path_health_for_tests,
    )
    from tortoise.github_issue import GithubApiError

    reset_alert_path_health_for_tests()
    record_deferred_filing("STALE", error=GithubApiError(401, "Bad credentials"))

    block = alert_path_health()
    assert block["last_error"] == "GithubApiError"
    assert block["last_error_status"] == 401, (
        "the 401 is what separates an expired PAT from a quota — the type name "
        "cannot, and `Bad credentials` must never be published")
    assert "Bad credentials" not in json.dumps(block), (
        "the exception TEXT stays out of the block published into a public issue")

    # A non-int status is UNMEASURED, not coerced: a string "401" from a proxy
    # or a rolling-deploy revision must not read as a number the driver trusts.
    class _Odd(RuntimeError):
        status = "401"

    reset_alert_path_health_for_tests()
    record_deferred_filing("STALE", error=_Odd("x"))
    assert alert_path_health()["last_error_status"] is None

    # ⛔ The PAIR moves together. A status-less fault AFTER a status-bearing one
    # must CLEAR the status, or `/status` publishes two different faults at once
    # and the driver files the previous fault's remedy — an expired-PAT
    # instruction for a JSON decode error (#15957 review). Deliberately no
    # `reset` between the two calls: the transition IS the behaviour.
    reset_alert_path_health_for_tests()
    record_deferred_filing("STALE", error=GithubApiError(401, "Bad credentials"))
    assert alert_path_health()["last_error_status"] == 401
    record_deferred_filing("NEVER_BACKED_UP", error=RuntimeError("no status"))
    block = alert_path_health()
    assert block["last_error"] == "RuntimeError"
    assert block["last_error_status"] is None, (
        "the new fault carries no status, so the OLD fault's 401 must not survive it")
    reset_alert_path_health_for_tests()


def test_all_alert_kinds_push_telegram_on_open():
    """Every alert kind in the taxonomy sends a Telegram message on open."""
    # Alert kinds from the DR runbook taxonomy (docs/ops/registry-backup-dr.md).
    kinds = [
        "STALE",
        "NEVER_BACKED_UP",
        "METADATA_LOST",
        "BACKUP_SET_MISSING",
        "DRIVER_DOWN",
        "R2_DOWN",
        "APP_DOWN",
        "WATCHER_DOWN",
        "SIZE_GUARD_ABORT",
        "DATA_LOSS_CANDIDATE",
        # #3412 restored this entry: the list had to drop it while the kind had
        # no writer (#3033). ⚠️ For THIS kind the row is INERT in production: it
        # is filed by the DRIVER from `/status.alert_deferred` via `file_alert`,
        # and nothing in the app calls `open_incident("ALERTER_DOWN")` (the store
        # has no per-kind gate, so this row pins the store's generic contract, not
        # this kind's notification path). The leg that ACTUALLY pages a human for
        # a driver-filed ALERTER_DOWN is asserted in `registry-cron.test.sh`
        # case 141 (#15957 review P3).
        "ALERTER_DOWN",
    ]
    for kind in kinds:
        ch = _FakeChannels()
        store = _store(ch)
        assert store.open_incident(kind) is True
        assert len(ch.telegram) == 1, f"{kind} did not push Telegram"
        assert kind in ch.telegram[0], f"{kind} name missing from Telegram text"
        assert len(ch.issues) == 1, f"{kind} did not file GitHub issue"


def test_resolved_telegram_carries_issue_number():
    """The resolved Telegram message references the GitHub issue number."""
    ch = _FakeChannels()
    store = _store(ch)
    store.open_incident("STALE", "team_x")
    issue_num = list(ch.issues)[0]  # noqa: RUF015
    ch.telegram.clear()  # clear the open message
    store.resolve_incident("STALE", "team_x")
    assert len(ch.telegram) == 1
    resolved_text = ch.telegram[0]
    assert "resolved" in resolved_text.lower()
    assert str(issue_num) in resolved_text


def test_dedup_no_repeat_telegram_same_incident():
    """While an incident is open, repeated open_incident calls do NOT
    send duplicate Telegram messages."""
    ch = _FakeChannels()
    store = _store(ch)
    store.open_incident("STALE", "team_x")
    assert len(ch.telegram) == 1
    # Repeated calls — no new messages.
    for _ in range(5):
        store.open_incident("STALE", "team_x")
    assert len(ch.telegram) == 1
    # Resolve and reopen → new incident, new message.
    store.resolve_incident("STALE", "team_x")
    assert len(ch.telegram) == 2  # open + resolved
    store.open_incident("STALE", "team_x")
    assert len(ch.telegram) == 3  # new incident = new open message


def test_telegram_and_github_independent_resolve():
    """On resolve, both channels fire independently — a Telegram push failure
    does not prevent the GitHub issue close, and vice versa."""
    # Case A: Telegram fails on resolve — issue still closes.
    ch = _FakeChannels()
    store = _store(ch)
    store.open_incident("STALE")
    ch.telegram.clear()
    ch.fail_push = True
    assert store.resolve_incident("STALE") is True
    assert len(ch.closed) == 1  # Issue closed.
    assert ch.telegram == []     # Telegram parked.
    assert len(store._storage.list("ops/pending-push/")) == 1

    # Case B: GitHub fails on resolve — Telegram still sends.
    ch2 = _FakeChannels()
    store2 = _store(ch2)
    store2.open_incident("STALE")
    ch2.telegram.clear()
    # Simulate GitHub close failure by monkeypatching the close callable.
    original_close = ch2.close_issue  # noqa: F841
    def failing_close(number, comment=None):
        raise RuntimeError("github api down")
    ch2.close_issue = failing_close
    assert store2.resolve_incident("STALE") is True  # still resolves
    assert len(ch2.telegram) == 1
    assert "resolved" in ch2.telegram[0].lower()
    # Dedup object is deleted even if issue close failed (delete-to-resolve
    # runs regardless).
    assert store2._storage.list("ops/alerts/STALE/") == []


# ── #673 review P2: pending-push TTL + incident check ─────────────────────

def test_stale_pending_push_discarded_on_ttl():
    """A pending push older than 24h is discarded, not retried (#673 P2)."""
    from datetime import datetime, timedelta, timezone

    ch = _FakeChannels()
    storage = MemoryStorage()
    # park a push at 25h ago
    old_ts = datetime.now(timezone.utc) - timedelta(hours=25)  # noqa: UP017
    import hashlib
    digest = hashlib.sha256(b"ops/alerts/STALE/_.json").hexdigest()[:16]
    storage.upload(
        f"ops/pending-push/{digest}.json",
        json.dumps({
            "key": "ops/alerts/STALE/_.json",
            "text": "stale alert",
            "created_at": old_ts.isoformat(),
        }).encode(),
    )
    store = _store(ch, storage)
    # retry_pending must discard it (TTL expired), not push.
    assert store.retry_pending() == 0
    assert ch.telegram == []
    assert storage.list("ops/pending-push/") == []


def test_resolved_incident_pending_push_not_fired():
    """A pending push whose incident dedup key is gone (resolved) is
    discarded, not fired (#673 P2)."""
    from datetime import datetime, timezone

    ch = _FakeChannels()
    storage = MemoryStorage()
    # park a fresh push referencing an incident key that does NOT exist
    import hashlib
    digest = hashlib.sha256(b"ops/alerts/STALE/team_x.json").hexdigest()[:16]
    storage.upload(
        f"ops/pending-push/{digest}.json",
        json.dumps({
            "key": "ops/alerts/STALE/team_x.json",
            "text": "orphan push",
            "created_at": datetime.now(timezone.utc).isoformat(),  # noqa: UP017
        }).encode(),
    )
    store = _store(ch, storage)
    # retry_pending must discard it (incident resolved), not push.
    assert store.retry_pending() == 0
    assert ch.telegram == []
    assert storage.list("ops/pending-push/") == []


def test_search_fallback_is_subject_scoped():
    """#2313 Task 4: create-then-die adoption via GH-search must match the
    incident's OWN subject. A kind-only search would let team_b's adopter bind
    team_a's pre-existing open issue number — and resolving team_b would then
    close team_a's issue (silent-loss cross-talk)."""
    ch = _FakeChannels()
    storage = MemoryStorage()
    store = _store(ch, storage)
    # Pre-existing open STALE for team_a (issue #1 on the board).
    assert store.open_incident("STALE", "team_a") is True
    assert len(ch.issues) == 1
    # team_b's winner died between create and backfill: its dedup key exists
    # as an issue_number-less placeholder (the exact create-then-die window).
    storage.upload(
        "ops/alerts/STALE/team_b.json",
        json.dumps({"kind": "STALE", "org_id": "team_b", "detail": {},
                    "filed_at": "2026-08-08T00:00:00+00:00",
                    "issue_number": None, "telegram_pushed": False}).encode(),
    )
    # Adopter for team_b: the search must be scoped to team_b (no match — the
    # only open issue belongs to team_a), so team_b files its OWN issue.
    store.open_incident("STALE", "team_b")
    assert ("STALE", "team_b") in ch.search_calls
    titles = list(ch.issues.values())
    assert len(titles) == 2
    assert any("team_a" in t for t in titles)
    assert any("team_b" in t for t in titles)
    # Resolving team_b closes ONLY team_b's issue (#2); team_a's (#1) stays
    # open (the channels fake marks closed rather than popping issues).
    store.resolve_incident("STALE", "team_b")
    assert ch.closed == [2]
    store.resolve_incident("STALE", "team_a")
    assert ch.closed == [2, 1]


# ── #3029 fail-closed search ─────────────────────────────────────────────────


def test_search_failure_defers_filing_fail_closed():
    """#3029: a FAILED search is not an EMPTY search.

    The search is the only dedup left when the create-once object is a
    placeholder, so filing on a failed search risks a duplicate. Filing is
    deferred instead: the placeholder keeps ``issue_number: null`` and the next
    poll re-enters the same branch and retries.
    """
    ch = _FakeChannels()
    storage = MemoryStorage()

    ch.fail_search = True
    store = _store(ch, storage)

    # #3029 fail-closed merged with #3820's tri-state: the placeholder IS the
    # record, so the store reports the on-record fact (FILED), not the old
    # bool's "this call filed an issue" reading. The #3029 guarantee is the
    # DEFERRAL asserted below — nothing is filed and the placeholder survives.
    from tortoise.alert_store import OpenOutcome
    assert store.open_incident_state("STALE") is OpenOutcome.FILED
    assert ch.issues == {}, "a failed search must never file"
    state = json.loads(storage.download("ops/alerts/STALE/_.json"))
    assert state["issue_number"] is None, "the placeholder must survive for the retry"

    # Next poll: the search is healthy again and finds nothing → we file.
    ch.fail_search = False
    assert store.open_incident("STALE") is True
    assert len(ch.issues) == 1


def test_a_deferred_filing_is_recorded_as_alert_path_health():
    """#3412: N failed searches are RECORDED, and the `/status` block carries them.

    The #3029 branch above deliberately does not file, and before #3412 its only
    trace was an ERROR log line — so the app-side alert path could be deaf for
    days while every heartbeat stayed healthy (`ALERTER_DOWN` had no writer).
    This asserts the signal the DR driver's arm decides on: the count, the age,
    the kind, and the exception TYPE (never its text — the block is published
    into a public issue body).
    """
    from tortoise.alert_store import (
        alert_path_health,
        record_deferred_filing,
        reset_alert_path_health_for_tests,
    )

    reset_alert_path_health_for_tests()
    # No deferral yet is UNMEASURED (`age_s` null), not "fresh": the driver
    # leaves an open incident alone on exactly this shape.
    assert alert_path_health()["age_s"] is None

    ch = _FakeChannels()
    ch.fail_search = True
    store = _store(ch, MemoryStorage())
    for _ in range(3):
        store.open_incident("STALE")  # each poll re-enters the deferred branch

    block = alert_path_health()
    assert block["count"] == 3
    assert block["kinds"] == {"STALE": 3}
    assert block["last_error"] == "RuntimeError"
    assert block["age_s"] is not None and block["age_s"] >= 0
    assert block["window_s"] > 0
    # `uptime_s` is the datum the driver clears a STRANDED incident on: the
    # counters are per-process and a deploy lands on every push touching
    # `tortoise/**`, so `age_s: null` alone can never age out and an incident open
    # across a deploy would stay open for ever. It must also track the caller's
    # clock, or a long-lived process cannot be simulated (#15957 review).
    assert block["uptime_s"] >= 0, "uptime_s must be published and non-negative"
    # The AGE is the measurement, so it must move with the clock.
    later = alert_path_health(now=datetime.now(UTC) + timedelta(seconds=600))
    assert later["age_s"] >= 600
    assert later["uptime_s"] > block["uptime_s"], (
        "uptime_s must follow the clock the caller supplies, not a frozen import-time value")
    # ⛔ But the property the driver's resolve arm depends on is "time since BOOT,
    # INDEPENDENT of deferrals". A mutant that reports the last deferral's age as
    # the uptime (0 exactly when `age_s` is null, making the arm unreachable and
    # silently restoring "stranded OPEN for ever") passes every assertion above,
    # and the harness cannot catch it because it stubs `uptime_s`. So age the BOOT
    # STAMP with NO deferral recorded and require the uptime to show it — the same
    # shape the `.analytics` pin uses (#15957 review).
    from tortoise import alert_store as _alert_store

    booted = datetime.now(UTC) - timedelta(seconds=1000)
    # Set under the lock, then RELEASE it: `alert_path_health` takes the same
    # non-reentrant lock itself.
    with _alert_store._ALERT_PATH_LOCK:
        saved_last = _alert_store._alert_deferred["last_at"]
        _alert_store._alert_deferred["last_at"] = None
        original_boot = _alert_store._ALERT_PATH_BOOT_AT
        _alert_store._ALERT_PATH_BOOT_AT = booted
    try:
        aged = _alert_store.alert_path_health()
    finally:
        with _alert_store._ALERT_PATH_LOCK:
            _alert_store._ALERT_PATH_BOOT_AT = original_boot
            _alert_store._alert_deferred["last_at"] = saved_last
    assert aged["age_s"] is None, "control: this shape must carry NO deferral age"
    assert aged["uptime_s"] >= 995, (
        "uptime_s must be time since boot even with no deferral — the only datum "
        "that lets a deployed process clear a stranded incident")

    # A recovered search records nothing new, so the age keeps growing past the
    # window and the driver resolves — a healthy path never RE-arms the signal.
    reset_alert_path_health_for_tests()
    ch.fail_search = False
    store.open_incident("NEVER_BACKED_UP")
    assert alert_path_health()["count"] == 0

    # The reported kind set is BOUNDED: `kind` is a plain string argument, so an
    # unbounded map would be caller-supplied memory growth.
    for i in range(20):
        record_deferred_filing(f"KIND_{i}")
    kinds = alert_path_health()["kinds"]
    assert len(kinds) == 13, "12 named kinds plus the shared overflow entry"
    assert kinds["+other"] == 8


def test_the_published_window_follows_the_live_watcher_cadence():
    """`window_s` is 3 * the LIVE `BACKUP_WATCHER_POLL_SECONDS`, never a second
    copy of it.

    The window exists to exceed the gap between two recordings, so that a
    persisting deferral cannot age out of it and be mistaken for RECOVERY. The
    gap is the operator's poll period (`backup_config.py`), so a pinned 1800 s
    stops covering it the moment that knob exceeds 600 s — the driver would then
    resolve a live ALERTER_DOWN and delete its dedup sentinel (#15957 review).

    One behaviour, one test: derive it, and keep the declared default for a
    caller that cannot supply the cadence.
    """
    from tortoise.alert_store import alert_path_health

    # The default cadence must reproduce the declared 30m window.
    assert alert_path_health(watcher_poll_seconds=600)["window_s"] == 1800.0
    # A slower watcher moves the window with it — the whole point.
    assert alert_path_health(watcher_poll_seconds=1800)["window_s"] == 5400.0
    # No/unusable cadence falls back to the DECLARED default, never to 0 (which
    # the driver would read as "never degraded", the fail-open direction).
    for bad in (None, 0, -60, "abc", float("nan"), float("inf"), 10**9):
        assert alert_path_health(watcher_poll_seconds=bad)["window_s"] == 1800.0, bad


def test_a_filed_incident_is_adopted_from_the_object_without_any_search():
    """The create-once object is the AUTHORITY: once it carries an issue number,
    a repeat is a no-op that never consults GitHub. (Pinned because the review
    showed the earlier version of this test passed even with the fail-closed
    change reverted — the object short-circuited before the search, so the test
    proved nothing about the fail-closed path.)"""
    ch = _FakeChannels()
    storage = MemoryStorage()
    store = _store(ch, storage)
    assert store.open_incident("STALE") is True
    filed = len(ch.issues)
    searches_before = len(ch.search_calls)

    ch.fail_search = True          # a dead/rate-limited search changes nothing
    assert store.open_incident("STALE") is False
    assert len(ch.issues) == filed, "no duplicate"
    assert len(ch.search_calls) == searches_before, "the object short-circuits the search"
    assert store.resolve_incident("STALE") is True
    assert ch.closed, "resolution still works while the search is down"


# ── the documented taxonomy must match the emitted one ──────────────────────
#
# #4780: the #3033 checks that used to live here (a regex scan of the emitters
# plus two hand-listed dead kinds) are SUPERSEDED by the incident-kind registry
# and its generated checks, which assert the runbook ⇄ code set equality and the
# emitted flag in BOTH directions instead of only for the kinds listed by hand:
#
#     tortoise/incident_kinds.py        (the one declaration site)
#     tests/test_incident_kinds.py      (the generated checks)
#
# The replacement also removes the reason those checks were fragile here: they
# matched bare kind literals in the emitters, which #4780 deleted — every filing
# call site now passes a registry constant, so a literal-matching scan would have
# read as "every kind lost its writer". `tests/test_alert_store.py` keeps the
# cross-language OWNER contract (`test_kind_owner_contract_with_driver`), which
# is a different property (who may RESOLVE a kind, not who emits one).


# ── #3030 review: the bounded-open-set API + resolve failure semantics ───────


def test_open_subjects_lists_open_incidents_without_a_read_per_candidate():
    """One LIST per kind, so the sweep endpoint never issues an R2 read per graph.

    Both platform spellings can appear: `_` (what `_key()` writes for an empty
    subject — the sweep's four kinds) and a literal `global` (the restore-drill
    path files that one). A caller matching a platform candidate must accept
    either; the sweep endpoint now does."""
    ch = _FakeChannels()
    storage = MemoryStorage()
    store = _store(ch, storage)
    assert store.open_incident("P0_GUARD_FAIL", "team_a") is True
    assert store.open_incident("P0_GUARD_FAIL", "team_b:g_x") is True
    assert store.open_incident("P0_GUARD_FAIL") is True          # platform → "_"
    assert store.open_incident("STALE", "team_a") is True

    assert store.open_subjects("P0_GUARD_FAIL") == {"team_a", "team_b:g_x", "_"}
    assert store.open_subjects("STALE") == {"team_a"}
    assert store.open_subjects("NEVER_BACKED_UP") == set()


def test_open_subjects_fails_safe_on_a_listing_error():
    """A listing we could not perform must resolve NOTHING (fail-closed): the
    empty set is the safe answer for a destructive follow-up."""
    ch = _FakeChannels()
    storage = MemoryStorage()
    store = _store(ch, storage)
    assert store.open_incident("STALE", "team_a") is True

    def _boom(prefix):
        raise RuntimeError("R2 list outage")

    storage.list = _boom  # type: ignore[method-assign]
    assert store.open_subjects("STALE") == set()


def test_resolve_failure_leaves_the_incident_open_and_announces_nothing():
    """REVIEW P1: a swallowed close used to push '✅ DR resolved' and delete the
    object while the issue stayed OPEN — the next poll re-files, adopts the still
    open issue and pushes '🚨 DR alert': a ✅/🚨 flip every poll and a false
    all-clear. A failed close now resolves NOTHING (retried next poll)."""
    ch = _FakeChannels()
    storage = MemoryStorage()
    store = _store(ch, storage)
    assert store.open_incident("STALE", "team_a") is True
    telegram_before = len(ch.telegram)

    ch.fail_close = True

    with pytest.raises(RuntimeError):
        store.resolve_incident("STALE", "team_a")   # RAISES: False ≠ failure
    assert storage.download("ops/alerts/STALE/team_a.json"), "the object must survive"
    assert len(ch.telegram) == telegram_before, "no false 'resolved' announcement"
    # The incident is still tracked, so a recurrence is not re-filed either.
    assert store.open_incident("STALE", "team_a") is False


def test_a_failed_delete_after_a_successful_close_does_not_swallow_the_recurrence():
    """Cycle-2 review P1: the close succeeded, so the issue is CLOSED — if the
    dedup object then survives carrying that issue_number, the next recurrence is
    adopted by the closed issue and silently swallowed (#2796/#2844 class). The
    object is tombstoned (issue_number cleared) so a recurrence re-files."""
    ch = _FakeChannels()
    storage = MemoryStorage()
    store = _store(ch, storage)
    assert store.open_incident("STALE", "team_a") is True
    number = max(ch.issues)

    def _delete_boom(key):
        raise RuntimeError("R2 delete outage")

    storage.delete = _delete_boom  # type: ignore[method-assign]

    assert store.resolve_incident("STALE", "team_a") is True   # the close DID happen
    assert number in ch.closed
    tombstones = json.loads(storage.download("ops/alerts/STALE/team_a.json"))
    assert not tombstones.get("issue_number"), "the stale issue_number must be cleared"
    # A recurrence therefore re-files instead of being adopted by a closed issue.
    assert store.open_incident("STALE", "team_a") is True
    assert len(ch.issues) == 2


# ── final-cycle review P1: bounded retry after a failed close ───────────────


def _clocked_store(channels, storage, clock: list):
    return AlertStore(
        storage,
        file_issue=channels.file_issue,
        close_issue=channels.close_issue,
        search_open=channels.search_open,
        push_telegram=channels.push_telegram,
        repo="daniel-ospina/tortoise",
        assignee="daniel-ospina",
        now=lambda: clock[0],
        close_cooldown_min=60.0,
    )


def test_a_failed_close_is_not_retried_until_the_cooldown_expires():
    """Final-cycle review P1: without a backoff, a permanently failing close is
    retried every poll — two GitHub writes each, plus a duplicate audit comment
    (the comment POST precedes the state PATCH) — with no cap. The failure is
    recorded and the next attempt is skipped until the window passes, and the
    skip RAISES `CloseCooldown` so callers keep the subject pending."""
    from datetime import datetime, timedelta

    from tortoise.alert_store import CloseCooldown

    ch = _FakeChannels()
    storage = MemoryStorage()
    clock = [datetime(2026, 9, 13, 12, 0, 0, tzinfo=UTC)]
    store = _clocked_store(ch, storage, clock)
    assert store.open_incident("STALE", "team_a") is True
    ch.fail_close = True
    closes = {"n": 0}
    real_close = ch.close_issue

    def _counting_close(number, comment=None):
        closes["n"] += 1
        return real_close(number, comment)

    store._close = _counting_close

    with pytest.raises(RuntimeError):
        store.resolve_incident("STALE", "team_a")
    assert closes["n"] == 1

    # Inside the window: skipped, and the close is NOT attempted again.
    with pytest.raises(CloseCooldown):
        store.resolve_incident("STALE", "team_a")
    assert closes["n"] == 1, "the cooldown must not re-attempt the close"

    # Past the window: attempted again.
    clock[0] = clock[0] + timedelta(minutes=61)
    with pytest.raises(RuntimeError):
        store.resolve_incident("STALE", "team_a")
    assert closes["n"] == 2

    # A successful close clears the incident (delete-to-resolve), and the
    # recorded failure goes with the object.
    ch.fail_close = False
    clock[0] = clock[0] + timedelta(minutes=61)
    assert store.resolve_incident("STALE", "team_a") is True
    with pytest.raises(KeyError):
        storage.download("ops/alerts/STALE/team_a.json")


# ── #2844: the platform-scoped sentinel is written by TWO implementations ─────
# Canonical spelling is `ops/alerts/{KIND}/_.json` — written by BOTH this store
# and (since #2844) the bash DR driver, so one incident has ONE create-once
# point. `.../global.json` is the driver's PRE-#2844 spelling, kept as a legacy
# alias: every read path consults it and every resolve deletes it, so objects
# already in R2 are adopted and cleaned up rather than stranded holding a
# closed issue's number.

_CANONICAL_KEY = "ops/alerts/R2_DOWN/_.json"
_DRIVER_KEY = "ops/alerts/R2_DOWN/global.json"  # legacy alias spelling
# #3147: the driver-owned LISTING tier, used by the two-tier ownership tests.
_UNLISTABLE_CANONICAL_KEY = "ops/alerts/R2_UNLISTABLE/_.json"
_UNLISTABLE_ALIAS_KEY = "ops/alerts/R2_UNLISTABLE/global.json"


def test_platform_incident_key_contract():
    """Pin the exact key contract (#2844).

    The fix is a string agreement between two languages: the bash driver's
    `alert_key()` and this store's `_key()` MUST produce the same object name,
    or the condition silently regains two create-once points. Both sides pin
    their own literal (this test; `registry-cron.test.sh` cases 29/64/65/67), so
    a rename on either side fails loudly instead of drifting back into two pens.
    """
    store = _store(_FakeChannels())
    assert store._key("R2_DOWN", "") == _CANONICAL_KEY
    assert set(store._keys("R2_DOWN", "")) == {_CANONICAL_KEY, _DRIVER_KEY}
    # Subject-scoped incidents have exactly ONE key — never an alias, and never
    # the platform sentinel (#2375).
    assert store._keys("STALE", "team_a") == ("ops/alerts/STALE/team_a.json",)
    assert store._key("STALE", "team_a") == "ops/alerts/STALE/team_a.json"
    # #2844 (round-7 P2): a REAL subject literally named `global` (or `_`) is
    # not the subject-less platform incident. #3402: its OWN spelling is a
    # platform spelling, so the store WRITES the escaped spelling and still
    # READS the platform one — that is where a pre-#3402 sentinel for this same
    # real subject lives. Writing to the platform spelling would hand one
    # condition two incidents' worth of meaning on one create-once point.
    assert store._keys("STALE", "global") == (
        "ops/alerts/STALE/global#subject.json", "ops/alerts/STALE/global.json")
    assert store._key("STALE", "global") == "ops/alerts/STALE/global#subject.json"
    assert store._keys("STALE", "_") == (
        "ops/alerts/STALE/_#subject.json", "ops/alerts/STALE/_.json")
    assert store._key("STALE", "_") == "ops/alerts/STALE/_#subject.json"


def test_a_reserved_subject_name_is_its_own_incident_not_the_platform_one():
    """#3402: `global` and `_` as REAL subject names never become the platform
    incident — neither by adopting it nor by being adopted BY it.

    Pre-fix `open_incident(KIND, "global")` answered DEDUP (the real incident was
    swallowed, never filed) and `resolve_incident(KIND, "global")` closed the
    unrelated platform issue and DELETED its sentinel — a false "resolved" plus a
    stranded/silenced platform incident. The two directions are pinned for BOTH
    reserved names, and the discrimination is load-bearing: remove the body check
    in `_alias_states` and the open arm (filed=False) and the resolve arm
    (closes #55) both go red.
    """
    for reserved in ("global", "_"):
        # The platform sentinel, under the spelling a real subject of this name
        # collides with, body-less — the driver's pre-#2844 shape and the only
        # shape the platform writer ever produced.
        platform_key = f"ops/alerts/R2_DOWN/{reserved}.json"
        platform_sentinel = json.dumps({"kind": "R2_DOWN", "issue_number": 55})

        storage = MemoryStorage()
        storage.upload(platform_key, platform_sentinel.encode())
        ch = _FakeChannels()
        ch.issues[55] = "[DR] R2_DOWN"
        ch._next = 56
        store = _store(ch, storage=storage)

        # The real subject FILES its own incident…
        assert store.open_incident("R2_DOWN", reserved) is True
        assert ch.issues == {55: "[DR] R2_DOWN", 56: f"[DR] R2_DOWN — {reserved}"}

        # …and its resolve closes ONLY its own issue and deletes ONLY its own
        # sentinel: the platform incident and its object survive untouched.
        assert store.resolve_incident("R2_DOWN", reserved) is True
        assert ch.closed == [56]
        assert store.incident_open("R2_DOWN", "") is True
        assert json.loads(storage.download(platform_key))["issue_number"] == 55

        # The mirror: the platform incident must not read the real subject's
        # sentinel as its own either — its resolve would close that issue and
        # delete that sentinel, which is #2844's false "resolved" one layer over.
        mirror = MemoryStorage()
        mirror.upload(platform_key, json.dumps(
            {"kind": "R2_DOWN", "team_id": reserved, "issue_number": 42}).encode())
        ch2 = _FakeChannels()
        ch2.issues[42] = f"[DR] R2_DOWN — {reserved}"
        store2 = _store(ch2, storage=mirror)
        assert store2.incident_open("R2_DOWN", "") is False
        assert store2.resolve_incident("R2_DOWN", "") is False
        assert ch2.closed == []
        assert json.loads(mirror.download(platform_key))["issue_number"] == 42

        # …and a pre-#3402 sentinel for this SAME real subject, at the platform
        # spelling, is still ADOPTED: the escape must not orphan a live incident
        # into a duplicate filing. Both body field names are read (`team_id` is
        # what `#14003` writes, `org_id` what main's writers before it wrote).
        for field in ("team_id", "org_id"):
            legacy = MemoryStorage()
            legacy.upload(platform_key, json.dumps(
                {"kind": "R2_DOWN", field: reserved, "issue_number": 42}).encode())
            ch3 = _FakeChannels()
            ch3.issues[42] = f"[DR] R2_DOWN — {reserved}"
            store3 = _store(ch3, storage=legacy)
            assert store3.open_incident("R2_DOWN", reserved) is False
            assert ch3.issues == {42: f"[DR] R2_DOWN — {reserved}"}


def test_the_body_predicate_is_one_table():
    """#3402 review: `_owns_state` is the ONE body predicate — pin its table.

    Every read, delete and create path asks it, and the bash driver's
    `object_owned_by` mirrors it (case 67b pins the agreement). The table is the
    contract: an EMPTY `team_id` falls through to `org_id` (a `""` beside a set
    `org_id` names that subject), a body-less sentinel is the platform's, and a
    reserved name owns only the sentinel that names it — otherwise one incident
    adopts or deletes another's object, which is the whole defect.
    """
    owned = AlertStore._owns_state
    # an EMPTY body claims nothing — absence is the CALLER's case, and the
    # shared predicate answers the same on both sides (case 67b)
    assert owned("", {}) is False
    assert owned("_", {}) is False
    assert owned("teamA", {}) is False
    # the platform owns a sentinel that names no subject…
    assert owned("", {"kind": "X"}) is True
    assert owned("", {"team_id": "", "org_id": ""}) is True
    # …and not one that names a subject.
    assert owned("", {"team_id": "_"}) is False
    assert owned("", {"team_id": "", "org_id": "eldato"}) is False
    # a reserved name owns only the sentinel that names IT
    assert owned("global", {"team_id": "global"}) is True
    assert owned("global", {"team_id": "", "org_id": "global"}) is True
    assert owned("global", {"kind": "X"}) is False
    assert owned("_", {"team_id": "_"}) is True
    assert owned("_", {"team_id": "global"}) is False
    # any other subject owns its own spelling outright
    assert owned("teamA", {"kind": "X"}) is True
    assert owned("teamA:g1", {"kind": "X"}) is True
    # …and a body names a subject ONLY when it carries a non-empty STRING
    # (#3402 review). A falsy non-null value and a truthy non-string both name
    # NOBODY, so the platform owns them — the bash `body_subject` applies the same
    # string-only test (case 67b), and Python's `or` is deliberately not used
    # here: it would read `{"team_id": true, "org_id": "x"}` as naming `true`.
    for _nameless in (0, [], {}, True, ["a"], 1.5):
        assert owned("", {"team_id": _nameless}) is True
        assert owned("global", {"team_id": _nameless}) is False
        assert owned("", {"team_id": _nameless, "org_id": "eldato"}) is False
        assert owned("", {"team_id": "eldato", "org_id": _nameless}) is False


def test_the_create_once_path_never_adopts_another_incidents_sentinel():
    """#3402 review P1: the body test must gate the CREATE path, not only reads.

    A real subject named `_` wrote `_.json` before the escape existed, and
    `_.json` is the PLATFORM incident's own write key. Pre-fix the platform's
    `create_if_not_exists` answered 412, the 412 branch adopted that sentinel —
    so the platform incident was never filed and never paged, and its recurrence
    comment landed on the team's issue. With a CLOSED issue on it the same branch
    went further and OVERWROTE the team's sentinel via `_become_filer`. The
    foreign object is left untouched and the platform files on its other spelling.
    """
    storage = MemoryStorage()
    storage.upload(
        "ops/alerts/R2_DOWN/_.json",
        json.dumps({"kind": "R2_DOWN", "team_id": "_", "issue_number": 42}).encode(),
    )
    ch = _FakeChannels()
    ch.issues[42] = "[DR] R2_DOWN — _"
    ch._next = 43
    store = _store(ch, storage=storage)

    assert store.open_incident("R2_DOWN", "") is True, \
        "the platform incident must FILE, not dedup onto another incident's issue"
    # The platform took its OWN object, on its own spelling…
    assert "ops/alerts/R2_DOWN/global.json" in storage.list("ops/alerts/R2_DOWN/")
    assert store.incident_record("R2_DOWN", "").get("team_id") == ""
    # …and the team's sentinel is neither adopted nor overwritten: it still
    # names issue #42 and still names its subject. (The GH-search fallback is a
    # DIFFERENT adoption leg with its own pre-existing title ambiguity — a
    # platform title legitimately carries a prose tail — so it is not asserted
    # here; this test is the body/sentinel contract.)
    assert json.loads(storage.download("ops/alerts/R2_DOWN/_.json")) == {
        "kind": "R2_DOWN", "team_id": "_", "issue_number": 42}
    assert store.incident_record("R2_DOWN", "_").get("issue_number") == 42


def test_a_listing_alone_still_sees_a_reserved_subjects_incident():
    """#3402 review P2: `open_subjects` reports the spellings the STORE writes.

    A real subject named `global` files `global#subject.json`, so a caller that
    compared its own SUBJECT against the listing's raw key segments never saw
    its own open incident — the sweep's candidate→open test did exactly that, so
    a team named `global` (or `_`) would never have its P0 incident cleared: it
    stays open forever, and because it stays open every recurrence DEDUPs, so a
    recurring fault re-pages only on its FIRST occurrence. The match therefore
    asks the store, through the same `_keys()` table that writes the object.
    """
    for reserved in ("global", "_"):
        storage = MemoryStorage()
        ch = _FakeChannels()
        ch.issues[7] = f"[DR] R2_DOWN — {reserved}"
        ch._next = 8
        store = _store(ch, storage=storage)
        assert store.open_incident("R2_DOWN", reserved) is True
        listing = store.open_subjects("R2_DOWN")
        # The trap itself, pinned: the subject is not one of the segments.
        assert reserved not in listing
        assert store.is_open_in_listing("R2_DOWN", reserved, listing) is True

    # A platform incident is found through EITHER of its spellings, so the
    # caller no longer needs the spelling table to ask the question.
    for key in ("_", "global"):
        storage = MemoryStorage()
        _sentinel(storage, "R2_DOWN", 9, key=key)
        store = _store(_FakeChannels(), storage=storage)
        listing = store.open_subjects("R2_DOWN")
        assert store.is_open_in_listing("R2_DOWN", "", listing) is True

    # Nothing open is not "open" for any subject.
    store = _store(_FakeChannels(), storage=MemoryStorage())
    assert store.is_open_in_listing("R2_DOWN", "", store.open_subjects("R2_DOWN")) is False
    assert store.is_open_in_listing("R2_DOWN", "global", set()) is False


def _sentinel(storage, kind, issue_number, writer=None, *, key="global",
              team_id=None):
    """Seed the R2 create-once object a writer's filing path writes for ``kind``.

    Same shape as :func:`_driver_sentinel`, generalised to any kind so the #3147
    two-tier ownership tests can seed `R2_UNLISTABLE` as well as `R2_DOWN`.
    ``team_id=None`` leaves the field ABSENT, which is the pre-#2844 shape.
    """
    payload = {
        "kind": kind,
        "issue_number": issue_number,
        "filed_at": "2026-09-10T00:00:00Z",
    }
    if writer is not None:
        payload["writer"] = writer
    if team_id is not None:
        payload["team_id"] = team_id
    storage.upload(f"ops/alerts/{kind}/{key}.json", json.dumps(payload).encode())


def _driver_sentinel(storage, issue_number, writer=None):
    """Seed the R2 object the bash DR driver's `file_alert` writes.

    Shape mirrors `.github/scripts/registry-cron.sh` (`kind`, `issue_number`,
    `filed_at` with a `date -u +%FT%TZ` timestamp, `writer` since #3127, and the
    EMPTY `team_id` every platform object carries since #3402), under the legacy
    `global` alias so the alias-consulting paths are the ones exercised. An
    object written before #2844 carries no `team_id` at all — and since the
    store's body test treats ``""`` and an ABSENT field as the same "names no
    subject" (#3402), BOTH shapes read as PLATFORM. The stamp is what makes the
    two distinguishable from an object that names a subject.
    """
    _sentinel(storage, "R2_DOWN", issue_number, writer, team_id="")


class _RefilingStorage(MemoryStorage):
    """MemoryStorage whose sentinel is RE-FILED by another writer mid-operation.

    The concurrent writer #2844 is about: after ``reads_before`` reads of
    ``key``, the stored body is replaced with one carrying a NEW
    ``issue_number`` and ``filed_at`` — the re-file landing between the state
    snapshot a compare-and-delete guard took and its confirming re-read.
    """

    def __init__(
        self,
        key: str,
        *,
        reads_before: int = 1,
        new_issue: int = 99,
        new_filed_at: str = "2026-09-11T00:00:00Z",
    ) -> None:
        super().__init__()
        self._watched = key
        self._reads_before = reads_before
        self._new_issue = new_issue
        self._new_filed_at = new_filed_at
        self.refiles = 0

    def download(self, key: str) -> bytes:
        data = super().download(key)
        if key == self._watched:
            self.refiles += 1
            if self.refiles > self._reads_before:
                body = json.loads(data)
                body["issue_number"] = self._new_issue
                body["filed_at"] = self._new_filed_at
                data = json.dumps(body).encode()
                self.upload(key, data)
        return data


def test_resolve_deletes_the_driver_sentinel_alias():
    """#2844: resolving must delete EVERY sentinel for the incident, not just the
    one this store happens to spell.

    Asymmetric resolve is the defect: the driver's `global.json` outlived the
    close, so it still carried the number of an issue that was already closed.
    The driver's `file_alert` 412 branch reads that object, sees a non-open
    issue_number, finds no open issue and files a NEW one — an incident that was
    resolved pages again, and the duplicate is closed only on the next sweep.
    """
    ch = _FakeChannels()
    storage = MemoryStorage()
    store = _store(ch, storage)
    # An unrelated subject's sentinel must survive — otherwise `== []` below
    # would also pass if the resolve wiped the whole ops/alerts/ prefix.
    storage.upload(
        "ops/alerts/STALE/team_x.json",
        json.dumps({"kind": "STALE", "team_id": "team_x", "issue_number": 3}).encode(),
    )
    _driver_sentinel(storage, issue_number=7)

    assert store.resolve_incident("R2_DOWN") is True
    assert ch.closed == [7]
    assert storage.list("ops/alerts/") == ["ops/alerts/STALE/team_x.json"]


def test_open_adopts_the_driver_sentinel_instead_of_filing():
    """#2844: a store-side open must SEE the driver's sentinel.

    Without cross-spelling adoption each writer wins its own create-once, so a
    condition detected by both files two issues. Asserted on the OBSERVABLE
    consequences of adopting: no second sentinel is created, no issue is filed,
    the GH-search fallback is never consulted, and no Telegram is pushed.
    """
    ch = _FakeChannels()
    storage = MemoryStorage()
    store = _store(ch, storage)
    _driver_sentinel(storage, issue_number=11)

    assert store.open_incident("R2_DOWN") is False
    assert ch.issues == {}  # no second issue for one condition
    # The decisive assertion: our own canonical sentinel was never created. An
    # implementation that created it and only noticed the sibling afterwards
    # would leave a second create-once point — the defect itself.
    assert storage.list("ops/alerts/") == [_DRIVER_KEY]
    assert ch.search_calls == []  # adoption short-circuits the search fallback
    assert ch.telegram == []  # "stay silent" — adopting must not page again


def test_subject_scoped_resolve_never_touches_another_subject():
    """The #2375 invariant the alias set must NOT break.

    Aliasing exists only for subject-less incidents. A team-scoped resolve has
    exactly one key: it must not delete a sibling subject's sentinel, and it
    must not sweep the platform-scoped one either.
    """
    ch = _FakeChannels()
    storage = MemoryStorage()
    store = _store(ch, storage)
    storage.upload(
        "ops/alerts/STALE/team_a.json",
        json.dumps({"kind": "STALE", "team_id": "team_a", "issue_number": 3}).encode(),
    )
    storage.upload(
        "ops/alerts/STALE/team_b.json",
        json.dumps({"kind": "STALE", "team_id": "team_b", "issue_number": 4}).encode(),
    )
    storage.upload("ops/alerts/STALE/_.json", json.dumps({"kind": "STALE", "issue_number": 5}).encode())

    assert store.resolve_incident("STALE", "team_a") is True
    assert ch.closed == [3]
    assert "ops/alerts/STALE/team_b.json" in storage.list("ops/alerts/")
    assert "ops/alerts/STALE/_.json" in storage.list("ops/alerts/")
    assert "ops/alerts/STALE/team_a.json" not in storage.list("ops/alerts/")


def test_platform_resolve_closes_the_duplicate_filed_by_the_other_writer():
    """#2844: if BOTH writers filed before the aliasing fix shipped, the two
    issues are one condition and resolve must close both — otherwise the orphan
    stays open forever (no sentinel references it any more).
    """
    ch = _FakeChannels()
    storage = MemoryStorage()
    store = _store(ch, storage)
    storage.upload(
        "ops/alerts/R2_DOWN/_.json",
        json.dumps({"kind": "R2_DOWN", "issue_number": 21}).encode(),
    )
    _driver_sentinel(storage, issue_number=22)

    assert store.resolve_incident("R2_DOWN") is True
    # Deterministic close order: _keys() iterates PLATFORM_ALIASES ("_", "global").
    assert ch.closed == [21, 22]
    assert storage.list("ops/alerts/") == []


def test_full_cross_writer_cycle_files_once_then_pages_again():
    """#2844 end-to-end: the ORDERED driver→store→resolve→recurrence cycle.

    The defect was an ordering disagreement between two writers, so per-half
    unit tests cannot catch drift between the halves. This sequences the real
    lifecycle and asserts the invariants at each stage: exactly one issue while
    the condition persists, one close on recovery, and — crucially — a genuine
    recurrence pages AGAIN after recovery (delete-to-resolve, the #2796 class).

    Direction B (this store opens, the driver later detects) is owned by
    `.github/scripts/registry-cron.test.sh` cases 21/22 — not duplicated here.
    """
    ch = _FakeChannels()
    storage = MemoryStorage()
    store = _store(ch, storage)
    # 1. The driver got there first.
    _driver_sentinel(storage, issue_number=11)
    # 2. The watcher detects the same condition — it must adopt, not file.
    assert store.open_incident("R2_DOWN") is False
    assert ch.issues == {}
    assert ch.telegram == []
    assert storage.list("ops/alerts/") == [_DRIVER_KEY]
    # 3. Recovery: close the driver's issue, drop every spelling.
    assert store.resolve_incident("R2_DOWN") is True
    assert ch.closed == [11]
    assert storage.list("ops/alerts/") == []
    # 4. A RECURRENCE is a NEW incident with a NEW issue — delete-to-resolve
    #    must not let the resolved sentinel swallow it.
    assert store.open_incident("R2_DOWN") is True
    assert list(ch.issues) == [1]  # the fake's first filing — the driver's #11 was seeded, not filed
    assert len(ch.telegram) == 2  # resolved (cycle 1) + reopened (cycle 2)


# ── #3127: sentinel liveness + resolution authority ─────────────────────────
#
# Two rules, both about not believing a sentinel more than the evidence allows:
#   1. The sentinel is the dedup LOCK; the ISSUE is the record of whether the
#      incident is still live. A sentinel naming a CLOSED issue is stale.
#   2. Recovery is evidence-gated: only the writer whose probes cover a kind's
#      recovery condition may declare it recovered (single-writer principle).


def test_open_refiles_when_the_sentinel_names_a_closed_issue():
    """#3127: a sentinel holding a CLOSED issue's number must not swallow the
    recurrence.

    Adopting on `issue_number` truthiness alone made `open_incident` a permanent
    no-op for any stranded sentinel naming a closed issue — a live fault that
    pages once and never again, on the one leg (driver disabled) where nobody
    else can repair it. Pre-fix `main` re-filed here.
    """
    ch = _FakeChannels()
    storage = MemoryStorage()
    _driver_sentinel(storage, 7)
    store = _store(ch, storage, issue_open=lambda n: n != 7)

    assert store.open_incident("R2_DOWN") is True
    assert len(ch.issues) == 1, "the recurrence must be re-filed"
    assert ch.telegram, "the human must be told"


def test_open_adopts_while_the_recorded_issue_is_open():
    """The other half: an OPEN issue is still the dedup — no duplicate filing."""
    ch = _FakeChannels()
    storage = MemoryStorage()
    _driver_sentinel(storage, 7)
    ch.issues[7] = "[DR] R2_DOWN"
    store = _store(ch, storage, issue_open=lambda n: n == 7)

    assert store.open_incident("R2_DOWN") is False
    assert list(ch.issues) == [7]
    assert ch.telegram == []


def test_resolve_leaves_a_sentinel_another_writer_re_filed():
    """#2844 compare-and-delete: resolve must not delete a sentinel that was
    re-filed while it worked.

    `resolve_incident` reads the alias states, closes their issues and pushes
    Telegram — several GitHub round trips. A writer that re-files the incident
    with a NEW issue number during them would have its fresh sentinel deleted:
    the issue it names is orphaned (no sentinel references it — the #3030 class)
    and the next detection re-files a duplicate (#2844). The confirming re-read
    must see the change and leave the new sentinel alone.
    """
    ch = _FakeChannels()
    storage = _RefilingStorage(_DRIVER_KEY)
    _driver_sentinel(storage, issue_number=7)
    store = _store(ch, storage)

    assert store.resolve_incident("R2_DOWN") is True
    reads_during_resolve = storage.refiles
    # The issue the store legitimately read is closed...
    assert ch.closed == [7]
    # ...but the re-filed sentinel SURVIVES, still naming its (new) open issue,
    # and that new issue was never closed by this resolve.
    assert _DRIVER_KEY in storage.list("ops/alerts/")
    assert json.loads(storage.download(_DRIVER_KEY))["issue_number"] == 99
    assert 99 not in ch.closed
    assert reads_during_resolve == 2, "the guard must re-read the sentinel to compare"


def test_open_leaves_a_sentinel_another_writer_re_filed():
    """#2844 compare-and-delete: `open_incident` must not drop a sentinel that
    was re-filed while it checked the recorded issue's liveness.

    A stale sentinel (its recorded issue is not live) is cleared so the
    incident can re-file on the canonical key. But `_issue_is_live` is a GitHub
    round trip: a writer that re-files with a NEW issue number during it would
    have its fresh sentinel deleted, orphaning that issue (#3030) and re-filing
    a duplicate (#2844). `_forget` must leave the changed object alone.
    """
    ch = _FakeChannels()
    storage = _RefilingStorage(_DRIVER_KEY)
    _driver_sentinel(storage, issue_number=7)
    store = _store(ch, storage, issue_open=lambda n: False)  # the recorded issue is dead

    assert store.open_incident("R2_DOWN") is True
    # The re-filed sentinel survives with its NEW number...
    assert _DRIVER_KEY in storage.list("ops/alerts/")
    assert json.loads(storage.download(_DRIVER_KEY))["issue_number"] == 99
    # ...so the store does not treat the alias as free: it files under the
    # CANONICAL key, keeping one create-once point for the incident.
    assert _CANONICAL_KEY in storage.list("ops/alerts/")


def test_open_trusts_the_sentinel_when_issue_state_cannot_be_read():
    """No positive evidence of closure, no re-file — an API blip is not a close."""
    def boom(number):
        raise RuntimeError("github 502")

    ch = _FakeChannels()
    storage = MemoryStorage()
    _driver_sentinel(storage, 7)
    assert _store(ch, storage, issue_open=boom).open_incident("R2_DOWN") is False
    assert len(ch.issues) == 0


def test_open_without_a_state_reader_never_refiles():
    """Unwired callers keep the historical adopt-on-number path (no re-filing)."""
    ch = _FakeChannels()
    storage = MemoryStorage()
    _driver_sentinel(storage, 7)
    assert _store(ch, storage).open_incident("R2_DOWN") is False
    assert len(ch.issues) == 0


def test_become_filer_writes_the_canonical_key():
    """#3127: backfill the CANONICAL key, never the adopted legacy spelling.

    Writing the number back into `global.json` leaves `_.json` free, so the
    driver's `r2_put_once _.json` still succeeds and files a second issue —
    two create-once points again, in the create-then-die window the store
    exists to recover.
    """
    ch = _FakeChannels()
    storage = MemoryStorage()
    storage.upload(_DRIVER_KEY, json.dumps({"kind": "R2_DOWN", "issue_number": None}).encode())
    store = _store(ch, storage)

    assert store.open_incident("R2_DOWN") is True
    canonical = json.loads(storage.download(_CANONICAL_KEY))
    assert canonical["issue_number"] == 1, "the canonical key must hold the number"
    # Provenance is absent when the caller declared none, so KIND_OWNERS governs
    # (an undeclared writer buys no authority).
    assert "writer" not in canonical
    with pytest.raises(KeyError):
        storage.download(_DRIVER_KEY)


def test_resolve_refuses_a_kind_owned_by_another_writer():
    """#3127/#3147: the watcher cannot clear R2_UNLISTABLE — its probe is wrong.

    A reachability check cannot distinguish "R2 unreachable" from "the key
    cannot ListObjects", so the watcher's all-clear of the LISTING tier would be
    false. Pre-#3147 both tiers shared one `R2_DOWN` key; the split gives each
    its own owner, and this pins the side the watcher must NOT clear. Pre-fix it
    deleted only its own spelling; once both writers shared one key it would
    close the driver's issue and the driver would re-file — one duplicate pair
    per hour, with a real storage fault recorded as resolved.
    """
    ch = _FakeChannels()
    storage = MemoryStorage()
    _sentinel(storage, "R2_UNLISTABLE", 7, writer="driver")
    ch.issues[7] = "[DR] R2_UNLISTABLE"
    store = _store(ch, storage, writer="watcher")

    assert store.resolve_incident("R2_UNLISTABLE") is False
    assert ch.closed == []
    assert storage.download(_UNLISTABLE_ALIAS_KEY), "the sentinel must survive the refusal"


def test_resolve_allowed_for_the_declared_owner():
    """#3147: the driver owns R2_UNLISTABLE and may clear it."""
    ch = _FakeChannels()
    storage = MemoryStorage()
    _sentinel(storage, "R2_UNLISTABLE", 7, writer="driver")
    store = _store(ch, storage, writer="driver")

    assert store.resolve_incident("R2_UNLISTABLE") is True
    assert ch.closed == [7]
    with pytest.raises(KeyError):
        storage.download(_UNLISTABLE_ALIAS_KEY)


def test_watcher_can_clear_the_reachability_tier_it_owns():
    """#3147 indicator 2: the watcher legitimately clears the kind it evidences.

    R2_DOWN's meaning narrowed to the reachability tier, whose owner is the
    WATCHER — its own R2 read IS the reachability probe. Before the split this
    resolve was refused (the driver owned the kind) and ADR-011 recorded the
    resulting stranding as an accepted cost; the split removes the need for the
    refusal. The other direction is pinned by
    `test_resolve_refuses_a_kind_owned_by_another_writer`.
    """
    ch = _FakeChannels()
    storage = MemoryStorage()
    _sentinel(storage, "R2_DOWN", 7, writer="watcher")
    store = _store(ch, storage, writer="watcher")

    assert store.resolve_incident("R2_DOWN") is True
    assert ch.closed == [7]
    with pytest.raises(KeyError):
        storage.download(_DRIVER_KEY)


def test_driver_cannot_clear_the_reachability_tier_it_only_files():
    """#3147 indicator 4: the driver FILED R2_DOWN but must not clear it.

    The watcher owns the reachability tier, so the driver's passing preflight is
    not the evidence that clears it — `resolve_global` refuses and leaves the
    sentinel intact.
    """
    ch = _FakeChannels()
    storage = MemoryStorage()
    _sentinel(storage, "R2_DOWN", 7, writer="driver")
    store = _store(ch, storage, writer="driver")

    assert store.resolve_incident("R2_DOWN") is False
    assert ch.closed == []
    assert storage.download(_DRIVER_KEY), "the sentinel must survive the refusal"


def test_resolve_refuses_even_a_sentinel_the_caller_itself_opened():
    """#3127: ownership decides, and there is no provenance exception.

    The "but I filed it myself" carve-out was removed after three review rounds
    found three ways the self-asserted filed-by note went wrong — stamped by an
    adopter, surviving a placeholder that was never filed, outliving the issue
    it described — each letting a non-owner clear a kind it has no evidence
    about. #3147 keeps the rule per TIER: a watcher-filed R2_UNLISTABLE stays
    open until a driver run clears it — correct, because the watcher's probe does
    not measure the pool the listing tier is about.
    """
    ch = _FakeChannels()
    storage = MemoryStorage()
    _sentinel(storage, "R2_UNLISTABLE", 7, writer="watcher")
    store = _store(ch, storage, writer="watcher")

    assert store.resolve_incident("R2_UNLISTABLE") is False
    assert ch.closed == []
    assert storage.download(_UNLISTABLE_ALIAS_KEY), "the sentinel survives the refusal"


def test_owned_kind_still_resolves_for_its_owner():
    """The guard must not break the watcher's own kinds (no false refusal)."""
    ch = _FakeChannels()
    store = _store(ch, MemoryStorage(), writer="watcher")
    store.open_incident("STALE", "team_a")
    assert store.resolve_incident("STALE", "team_a") is True
    assert store.resolve_incident("R2_DOWN") is False  # nothing open, still no raise


def test_resolve_tolerates_a_corrupt_issue_number():
    """#3127: a malformed sentinel must not abort the watcher poll.

    `int()` outside the per-close guard raised ValueError out of
    `resolve_incident`, skipping the heartbeat write and retry_pending on every
    cycle — a permanently wedged poll from one bad object.
    """
    ch = _FakeChannels()
    storage = MemoryStorage()
    storage.upload(
        _UNLISTABLE_ALIAS_KEY,
        json.dumps({"kind": "R2_UNLISTABLE", "issue_number": "abc"}).encode(),
    )
    store = _store(ch, storage, writer="driver")

    assert store.resolve_incident("R2_UNLISTABLE") is True  # must not raise
    assert ch.closed == []


def test_non_owner_that_adopts_an_issue_does_not_gain_authority():
    """#3127 round 2 (P1): adopting someone else's issue must not confer authority.

    The watcher creates its own placeholder, then the GH-search fallback finds
    the DRIVER's already-filed open issue and adopts its number. Stamping the
    watcher as the sentinel's `writer` made the provenance carve-out pass, so
    the watcher could close the driver's `R2_UNLISTABLE` on its weaker
    reachability
    probe — the false recovery the guard exists to stop, one layer deeper. This
    reproduced against the previous commit.
    """
    ch = _FakeChannels()
    storage = MemoryStorage()
    ch.issues[50] = "[DR] R2_UNLISTABLE"  # filed by the driver, still open
    store = _store(ch, storage, issue_open=lambda n: True, writer="watcher")

    store.open_incident("R2_UNLISTABLE")
    sentinel = json.loads(storage.download(_UNLISTABLE_CANONICAL_KEY))
    assert sentinel["issue_number"] == 50, "the driver's issue is adopted, not re-filed"
    assert len(ch.issues) == 1
    assert "writer" not in sentinel, "an adopter must not claim provenance"
    # This store created its own sentinel, so the incident is announced ONCE —
    # the create-then-die window must not leave it silent (round 3 P1). The
    # second poll short-circuits on the ADOPTION path (the sentinel now names
    # the still-open issue #50), so it does not announce again.
    assert len(ch.telegram) == 1
    store.open_incident("R2_UNLISTABLE")
    assert len(ch.telegram) == 1, "an already-open adopted incident is not re-announced"

    # ...and the authority check falls through to KIND_OWNERS: R2_UNLISTABLE is
    # the driver's, and the watcher cannot clear it.
    assert store.resolve_incident("R2_UNLISTABLE") is False
    assert ch.closed == []


def test_adopted_open_incident_is_not_re_announced_on_a_later_poll():
    """An adopted incident whose issue is still OPEN is not announced again.

    The sentinel carries a LIVE issue number, so the second `open_incident`
    short-circuits on the record that is actually load-bearing — the issue's
    state — and not on any announcement flag (that flag was removed; see
    `_become_filer`). The driver's issue is adopted, the store stays silent,
    and no second issue is filed.
    """
    ch = _FakeChannels()
    storage = MemoryStorage()
    ch.issues[50] = "[DR] R2_DOWN"
    storage.upload(_DRIVER_KEY, json.dumps({
        "kind": "R2_DOWN", "issue_number": 50,
        "filed_at": "2026-09-12T00:00:00Z", "writer": "driver",
    }).encode())
    store = _store(ch, storage, issue_open=lambda n: True, writer="watcher")

    assert store.open_incident("R2_DOWN") is False
    assert ch.telegram == []
    assert len(ch.issues) == 1


def test_deleted_issue_is_treated_as_closed_not_as_a_blip():
    """#3127 round 2 (P1): 404/410 on the issue-state read means GONE.

    `issue_is_open_checked` returns False for 404/410 so a deleted issue cannot
    swallow the recurrence, while every other failure still counts as open so a
    blip never re-files a live incident. (The bash driver's `gh_issue_open`
    already treated 404 as definitive; the two now agree.)
    """
    from tortoise.github_issue import GithubApiError, issue_is_open_checked

    calls = []

    def _raise_404(method, url, token, payload=None, **kw):
        calls.append(url)
        raise GithubApiError(404, "gone")

    import tortoise.github_issue as gi

    original = gi._request
    gi._request = _raise_404
    try:
        assert issue_is_open_checked("r/r", "t", 7) is False
    finally:
        gi._request = original
    assert calls

    # A deleted-issue sentinel therefore re-files rather than being adopted.
    ch = _FakeChannels()
    storage = MemoryStorage()
    _driver_sentinel(storage, 7)
    store = _store(ch, storage, issue_open=lambda n: False)
    assert store.open_incident("R2_DOWN") is True
    assert len(ch.issues) == 1


def test_kind_owner_contract_with_driver():
    """The bash `kind_owner` must agree with KIND_OWNERS (#3127).

    Two writers, two languages, one policy. If the maps drift, one side starts
    closing incidents its probes never covered — the defect the guard exists to
    prevent — so the mapping is pinned across the language boundary.
    """
    import re
    from pathlib import Path

    from tortoise.alert_store import KIND_OWNERS

    sh = (Path(__file__).resolve().parent.parent
          / ".github/scripts/registry-cron.sh").read_text(encoding="utf-8")
    body = sh.split("kind_owner() {", 1)[1].split("esac", 1)[0]
    parsed: dict[str, str] = {}
    pending: list[str] = []
    for raw in body.splitlines():
        line = raw.strip()
        if re.fullmatch(r"[A-Z0-9_|]+\)", line):
            pending = line[:-1].split("|")
            continue
        m = re.fullmatch(r"echo ([a-z]+) ;;", line)
        if m and pending:
            parsed.update(dict.fromkeys(pending, m.group(1)))
            pending = []
    assert parsed, "kind_owner() did not parse — the bash shape changed"
    assert parsed == KIND_OWNERS

    # No driver call site may resolve a kind the driver does not own: the
    # guard would silently no-op it, and the intent ("the driver has evidence
    # for this") would be wrong. The self-heal loop is the one variable-shaped
    # call site, so its kind list is checked explicitly.
    from tortoise.alert_store import kind_owner

    for kind in re.findall(r"resolve_global ([A-Z][A-Z0-9_]*)\b", sh):
        assert kind_owner(kind) in ("driver", "unspecified"), (
            f"registry-cron.sh resolves {kind}, which is owned by {kind_owner(kind)}")
    loops = re.findall(r"for kind in ([A-Z_ ]+); do", sh)
    assert loops, "the self-heal kind loop moved — re-verify the guard covers it"
    for loop in loops:
        for kind in loop.split():
            assert kind_owner(kind) in ("driver", "unspecified"), (
                f"the self-heal loop resolves {kind}, owned by {kind_owner(kind)}")


def test_pooled_pool_stale_replaces_the_per_tenant_driver_filing():
    """#4994: the driver files ONE pooled POOL_STALE, not N per-tenant STALE.

    The cardinality acceptance is a property of the SHIPPING script, not of a
    Python unit, so it is pinned across the language boundary the same way the
    owner contract above is: the driver's direct-R2 freshness leg must contain
    NO `file_alert STALE` call site (the per-tenant residual belongs to the
    WATCHER, which resolves `STALE` per ORG in-process — a per-tenant incident
    filed by the driver has no per-org probe behind it and could never be
    closed by its own writer), and it must file the pooled, SUBJECT-LESS kind
    once per run. Without the subject-less key the pooled incident would be
    per-tenant again, which is the defect.
    """
    import re
    from pathlib import Path

    sh = (Path(__file__).resolve().parent.parent
          / ".github/scripts/registry-cron.sh").read_text(encoding="utf-8")

    assert not re.search(r"\bfile_alert\s+STALE\b", sh), (
        "registry-cron.sh files a per-tenant `[DR] STALE` again — #4994: one "
        "systemic fault must be ONE pooled incident naming the N tenants")
    assert re.search(r"^\s*file_alert POOL_STALE\b", sh, re.M), (
        "registry-cron.sh no longer files the pooled POOL_STALE incident")
    # The pooled filing must be SUBJECT-LESS (its dedup id is `""` = the
    # platform key) — a tenant subject would re-introduce one create-once
    # point per tenant, which is the defect.
    assert re.search(
        r"file_alert POOL_STALE[^;]*?\"\$POOL_STALE_BODY\"\s+\"\"", sh, re.S
    ), "the POOL_STALE call site must stay subject-less (dedup id `\"\"`)"

    from tortoise.alert_store import KIND_OWNERS, kind_owner

    assert kind_owner("POOL_STALE") == "driver", (
        "POOL_STALE must stay driver-owned: the driver is both its filer and "
        "the only surface whose probe covers the whole-pool recovery")
    assert KIND_OWNERS["STALE"] == "watcher", (
        "the per-tenant residual must stay watcher-owned (per-ORG resolution)")
    assert "POOL_STALE" != "STALE"

    # …and the runbook must document it, or the operator triaging the incident
    # has no row to read (the #3033 doc-writer drift scan only covers the
    # documented -> emitted direction).
    doc = (Path(__file__).resolve().parent.parent
           / "docs/ops/registry-backup-dr.md").read_text(encoding="utf-8")
    table = doc.split("## Alert taxonomy + triage", 1)[1].split("### How incidents CLOSE", 1)[0]
    assert re.search(r"^\| POOL_STALE \|", table, re.M), (
        "POOL_STALE has no triage row in docs/ops/registry-backup-dr.md")


# ── #3820 cycle-7: the tri-state resolve fact ──────────────────────────────

def test_resolve_state_reports_the_three_facts():
    """``resolve_incident_state`` reports WHICH fact holds (#3820 cycle-7).

    ABSENT (nothing stored), RESOLVED (closed + deleted), and SKIPPED_FRESH
    (an incident IS open but is at/after the caller's ``before`` bound, so it
    is left untouched). The analytics sink needs the distinction because its
    process state is driven by the fact, not by a guess about a boolean.

    RED mutation: return ``ABSENT`` (or ``RESOLVED``) at the ``before`` skip
    instead of ``SKIPPED_FRESH`` → this reds on the SKIPPED_FRESH assertion;
    or delete the object on the skip → it reds on
    ``storage.list("ops/alerts/") != []``.
    """
    from datetime import datetime, timedelta

    from tortoise.alert_store import ResolveOutcome

    ch = _FakeChannels()
    store = _store(ch)

    # ABSENT — no incident at all.
    assert store.resolve_incident_state("STALE", "team_x") is ResolveOutcome.ABSENT

    store.open_incident("STALE", "team_x")
    key = store._key("STALE", "team_x")
    filed_at = datetime.fromisoformat(
        json.loads(store._storage.download(key))["filed_at"])

    # SKIPPED_FRESH — filed at/after the bound: untouched (no close, no push,
    # and the dedup object is still there, so the incident is still open).
    assert store.resolve_incident_state(
        "STALE", "team_x", before=filed_at) is ResolveOutcome.SKIPPED_FRESH
    assert ch.closed == []
    assert store._storage.list("ops/alerts/") != []

    # RESOLVED — the same incident, now strictly before the bound.
    assert store.resolve_incident_state(
        "STALE", "team_x",
        before=filed_at + timedelta(seconds=1)) is ResolveOutcome.RESOLVED
    assert len(ch.closed) == 1
    assert store._storage.list("ops/alerts/") == []


def test_skipped_fresh_does_not_assert_the_sentinel_is_live():
    """#3127 + #3820 cycle-7: ``SKIPPED_FRESH`` also covers a REFUSED sentinel.

    The outcome means "an incident is ON RECORD and this attempt left it
    untouched", NOT "an incident is open". The #3127 authority refusal fires
    before — and independently of — any liveness read, and ``_alias_states``
    never consults the issue state, so a non-owner's refusal against a sentinel
    naming a CLOSED issue reports ``SKIPPED_FRESH`` exactly as a fresh one
    does. The caller must still stay pending (nothing was resolved), but must
    not read this outcome as proof of a live incident.

    RED mutation: return ``RESOLVED``/``ABSENT`` at the #3127 refusal → this
    reds on the ``is SKIPPED_FRESH`` assertion; delete the sentinel on refusal
    → it reds on ``storage.download(_DRIVER_KEY)``.
    """
    from tortoise.alert_store import ResolveOutcome

    ch = _FakeChannels()
    storage = MemoryStorage()
    # The driver's sentinel names issue 7 … which is already CLOSED.
    _sentinel(storage, "R2_UNLISTABLE", 7, writer="driver")
    ch.issues[7] = "[DR] R2_UNLISTABLE"
    ch.closed.append(7)
    # The watcher does not own R2_UNLISTABLE, so its resolve must refuse.
    store = _store(ch, storage, writer="watcher",
                   issue_open=lambda n: n not in ch.closed)

    assert store.resolve_incident_state("R2_UNLISTABLE") is ResolveOutcome.SKIPPED_FRESH
    assert ch.closed == [7], (
        "the refusal must not close anything — the sentinel already names a "
        "closed issue and a refusal resolves nothing")
    assert storage.download(_UNLISTABLE_ALIAS_KEY), (
        "the sentinel must survive the refusal — SKIPPED_FRESH left it untouched")


def test_resolve_incident_stays_a_bool_for_a_skipped_fresh():
    """``resolve_incident`` keeps its bool contract (#3820 cycle-7).

    Eleven other callers branch on ``if store.resolve_incident(...)``, so a
    truthy tri-state enum returned from HERE would make SKIPPED_FRESH — and
    ABSENT — read as a successful resolve. The fact lives in
    ``resolve_incident_state``; this method is its ``is RESOLVED``.

    RED mutation: ``return self.resolve_incident_state(...)`` (hand back the
    enum) → the SKIPPED_FRESH call is truthy and this reds on ``is False``.
    """
    from datetime import datetime

    ch = _FakeChannels()
    store = _store(ch)
    store.open_incident("STALE", "team_x")
    key = store._key("STALE", "team_x")
    filed_at = datetime.fromisoformat(
        json.loads(store._storage.download(key))["filed_at"])

    assert store.resolve_incident("STALE", "team_x", before=filed_at) is False
    assert store._storage.list("ops/alerts/") != [], "SKIPPED_FRESH must not delete"
    # …and the same call without the bound still resolves it.
    assert store.resolve_incident("STALE", "team_x") is True


def test_open_incident_state_reports_the_three_facts_and_keeps_the_bool():
    """#3820 cycle-8 P2-2 — ``open_incident_state`` names WHICH fact holds.

    ``open_incident``'s ``False`` conflates a DEDUP hit (the object already
    exists — an incident IS on record) with a SUPPRESSED kind (no issue and NO
    object). The analytics alert gate needs the distinction, and a caller that
    re-asks ``suppression_active`` at a later instant can disagree with the
    decision the call already made. The tri-state is decided from ONE read of
    the predicate; the bool form stays its ``is FILED`` for the callers that
    only branch on it.

    RED mutation: collapse the suppression branch into ``DEDUP`` (or report
    the pause as ``FILED``) → the SUPPRESSED assertion below fails, and with
    ``FILED`` the ``ch.issues == {}`` assertion fails too.
    """
    from tortoise.alert_store import OpenOutcome

    ch = _FakeChannels()
    storage = MemoryStorage()
    store = _store(ch, storage)

    # 1) a PAUSED kind → SUPPRESSED: no issue, no dedup object, nothing on
    #    record. This is the fact the alert gate must not arm on.
    storage.upload(
        "ops/suppression.json",
        json.dumps({"STALE": {"until": "2999-01-01T00:00:00+00:00"}}).encode(),
        content_type="application/json")
    assert store.open_incident_state("STALE", "team_x") is OpenOutcome.SUPPRESSED
    assert ch.issues == {}, "a paused kind files nothing"
    assert storage.list("ops/alerts/") == [], "…and creates no dedup object"

    # 2) pause withdrawn → FILED (this call is the filer).
    storage.upload("ops/suppression.json", b"{}",
                   content_type="application/json")
    assert store.open_incident_state("STALE", "team_x") is OpenOutcome.FILED

    # 3) already open → DEDUP, and the BOOL stays its ``is FILED``.
    assert store.open_incident("STALE", "team_x") is False
    assert store.open_incident_state("STALE", "team_x") is OpenOutcome.DEDUP
    assert len(ch.issues) == 1, "a dedup hit must never re-file"


# ── #5143 / ADR-011: a failed close is not a resolution ─────────────────────

def test_a_failed_close_does_not_report_success_or_delete_the_sentinel():
    """#5143 / ADR-011: a close that did not HAPPEN must not be announced.

    Pre-fix, ``resolve_incident_state`` swallowed the close exception, pushed
    "✅ DR resolved", deleted the sentinel and returned RESOLVED — a false
    all-clear on the one DR channel whose job is truthfulness, with the issue
    still OPEN. ADR-011 (Consequences): *"A blip must not re-file; a permanent
    failure must not be silent"* and *"the incident stays open with no writer
    able to close it. That is correct rather than a defect … The driver's next
    healthy run closes it."* Recovery must be OBSERVED, not inferred.

    RED pre-fix: the swallow does not raise, pushes "✅ DR resolved" and deletes
    ``ops/alerts/STALE/team_a.json``.
    """
    ch = _FakeChannels()
    storage = MemoryStorage()
    store = _store(ch, storage, writer="watcher")
    assert store.open_incident("STALE", "team_a") is True
    number = max(ch.issues)

    ch.fail_close = True
    with pytest.raises(RuntimeError):
        store.resolve_incident("STALE", "team_a")

    assert ch.closed == [], "the close did NOT happen"
    assert not any("resolved" in t for t in ch.telegram), "no false all-clear"
    # The sentinel survives so the incident is still ON RECORD — a recurrence
    # dedups onto the still-open issue instead of filing a second one.
    sentinel = json.loads(storage.download("ops/alerts/STALE/team_a.json"))
    assert sentinel["issue_number"] == number
    assert sentinel["close_failures"] == 1, "the failure is recorded for the backoff"


# ── #3293: the publication boundary ────────────────────────────────────────

#: Assembled at RUNTIME — a literal token in the source trips GitHub push
#: protection while the value under test stays byte-identical.
_TOKEN_3293 = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"


def test_filed_body_never_carries_a_credential_shaped_detail():
    """#3293: the issue body is PUBLIC, so a caller's detail is scrubbed AT THE
    BOUNDARY — not trusted to have been scrubbed by the caller.

    Pre-fix, ``_body`` ``json.dumps``'ed the detail straight into the body, so
    ``open_incident(kind, org, {"error": str(e)})`` (the scheduled-drill shape)
    published whatever the exception happened to quote. RED pre-fix: the token
    appears verbatim in ``ch.bodies``.
    """
    ch = _FakeChannels()
    store = _store(ch)
    assert store.open_incident("RESTORE_DRILL_FAILED", "global", {
        "error_type": "RuntimeError",
        "error": ("upload failed: https://acct.r2.cloudflarestorage.com/b/k"
                  f"?X-Amz-Signature=deadbeefdeadbeef1234; key={_TOKEN_3293}"),
        "source": "drill-scheduled",
        "backup_key": "backups/team_x/default/2026-10-05T12-00-00Z/dump.enc",
    }) is True
    body = next(iter(ch.bodies.values()))
    assert _TOKEN_3293 not in body
    assert "deadbeefdeadbeef1234" not in body
    assert "[REDACTED:github_token]" in body
    # The scrub is a scrub, not a blanking: the triage fields survive, and the
    # static template is untouched (only the detail half is app-controlled).
    assert "backup_key" in body
    assert "2026-10-05T12-00-00Z/dump.enc" in body
    assert "drill-scheduled" in body
    assert "**Incident kind:** RESTORE_DRILL_FAILED" in body
    assert "docs/ops/registry-backup-dr.md" in body


def test_title_and_telegram_text_pass_the_publication_boundary():
    """#3293: the SAME boundary rule as the issue body, on the other two sinks.

    A subject (`org_id`) is app-controlled and lands in BOTH the public issue
    TITLE and the Telegram push, so the scrub is pinned on each. A *detail* IS
    carried by the Telegram text today — #14407 interpolates the caller's short
    ``detail["context"]`` token — so that arm is pinned here too: the sink is
    scrubbed so a caller cannot add a publication-unsafe token and publish it.
    """
    ch = _FakeChannels()
    store = _store(ch)
    assert store._title("STALE", _TOKEN_3293, {}) == \
        "[DR] STALE — [REDACTED:github_token]"
    assert store._telegram_text("STALE", _TOKEN_3293, {}, 7) == \
        "🚨 DR alert: STALE ([REDACTED:github_token]) — issue #7"
    # …and an ordinary alert is byte-identical (the scrub is not a rewriter).
    assert store._title("STALE", "team_a", {}) == "[DR] STALE — team_a"
    assert store._telegram_text("STALE", "team_a", {}, 1) == \
        "🚨 DR alert: STALE (team_a) — issue #1"
    # #14407's context token rides INSIDE the scrub (the arm that made the
    # docstring's old "no detail is carried" premise false): a caller that puts
    # a secret in it is redacted rather than published…
    assert store._telegram_text(
        "ABUSE_FLAG_RAISED", "team_a",
        {"context": f"rule=point_create token={_TOKEN_3293}"}, 3,
    ) == ("🚨 DR alert: ABUSE_FLAG_RAISED (team_a) — rule=point_create "
          "token=[REDACTED:github_token] — issue #3")
    # …an ordinary token is byte-identical (so the arm above is not passing by
    # rewriting the text around it)…
    assert store._telegram_text(
        "ABUSE_FLAG_RAISED", "team_a",
        {"context": "rule=point_create count=600"}, 3,
    ) == ("🚨 DR alert: ABUSE_FLAG_RAISED (team_a) — rule=point_create "
          "count=600 — issue #3")
    # …and a blank/absent token adds no separator at all.
    assert store._telegram_text("STALE", "team_a", {"context": "   \n"}, 1) == \
        "🚨 DR alert: STALE (team_a) — issue #1"


def test_body_scrub_does_not_rewrite_the_stored_sentinel_detail():
    """The scrub is applied at SINK time, not to the dedup object.

    ``state["detail"]`` is the durable R2 record the next poll re-reads; the
    boundary must not mutate what it stores, only what it PUBLISHES (a
    redaction that leaked back into the sentinel would silently corrupt the
    incident's own evidence).
    """
    ch = _FakeChannels()
    storage = MemoryStorage()
    store = _store(ch, storage)
    detail = {"error": f"boom {_TOKEN_3293}"}
    store.open_incident("STALE", "team_a", detail)
    sentinel = json.loads(storage.download("ops/alerts/STALE/team_a.json"))
    assert sentinel["detail"] == detail


def test_resolution_push_passes_the_publication_boundary():
    """#3293 review: ``✅ DR resolved`` is a FOURTH publication sink.

    ``resolve_incident_state`` built the Telegram text inline and pushed it via
    ``_push_with_pending`` (which also writes the pending-push R2 object that
    ``retry_pending`` replays) — same public channel, same app-controlled
    subject, but no scrub. The PR's invariant ("the boundary is the last point
    before publication") is only true if this sink is routed through it too.

    RED pre-fix: the raw token appears verbatim in ``ch.telegram``.
    """
    ch = _FakeChannels()
    store = _store(ch)
    assert store.open_incident("STALE", _TOKEN_3293) is True
    assert store.resolve_incident("STALE", _TOKEN_3293) is True
    resolved = [t for t in ch.telegram if t.startswith("✅ DR resolved")]
    assert resolved, ch.telegram
    assert _TOKEN_3293 not in resolved[-1]
    assert resolved[-1] == (
        "✅ DR resolved: STALE ([REDACTED:github_token]) — issue #1"
    )
    # An ordinary subject is byte-identical (the scrub is not a rewriter).
    ch2 = _FakeChannels()
    store2 = _store(ch2)
    store2.open_incident("STALE", "team_a")
    store2.resolve_incident("STALE", "team_a")
    assert "✅ DR resolved: STALE (team_a) — issue #1" in ch2.telegram


def test_body_preserves_backup_key_but_scrubs_a_credential():
    """#3293 review: the body scrub must not eat ``backup_key``.

    ``_body`` composes the error-message path rules, and a ``backup_key``
    carrying a ``/data/`` (or ``/tmp/``) segment would be rewritten to ``/***``
    — destroying the one field a DR triager reads. The detail half is therefore
    scrubbed with ``redact_paths=False`` while credential SHAPES are still
    removed from the SAME dict.

    RED pre-fix (at the PR head): the path rules run over the detail, ``key``
    becomes ``backups/***`` and the exact-key assertions fail.
    """
    ch = _FakeChannels()
    store = _store(ch)
    key = "backups/team_x/data/2026-10-05T12-00-00Z/dump.enc"
    body = store._body("RESTORE_DRILL_FAILED", "team_x", {
        "error": f"upload failed; key={_TOKEN_3293}",
        "backup_key": key,
    })
    assert key in body
    assert _TOKEN_3293 not in body
    assert "[REDACTED:github_token]" in body


# ── #3146: recovery hysteresis (the store's own window) ─────────────────────
# These delete the module's ``ALERT_RECOVERY_STREAK=1`` pin (the config's own
# "clear now" lever) so the DECLARED per-kind window is what runs.


def _streak_state(storage, kind, org=""):
    from tortoise.alert_store import DEDUP_PREFIX, PLATFORM_ALIASES

    key = f"{DEDUP_PREFIX}{kind}/{org or PLATFORM_ALIASES[0]}.json"
    try:
        raw = storage.download(key)
    except KeyError:
        return None
    return json.loads(raw) if raw else None


def test_recovery_window_needs_consecutive_healthy_observations(monkeypatch):
    """#3146 acceptance, store side: ONE healthy poll must not clear an incident.

    ``STALE`` is in the threshold-driven DR plane (window 2), so the first
    healthy observation counts and the second closes — and the counter rides on
    the incident's own sentinel so it dies with the incident.
    """
    from tortoise.alert_store import ResolveOutcome

    monkeypatch.delenv("ALERT_RECOVERY_STREAK", raising=False)
    ch = _FakeChannels()
    storage = MemoryStorage()
    store = _store(ch, storage)
    assert store.open_incident("STALE", "team_x") is True
    filed = list(ch.issues)[0]  # noqa: RUF015

    assert store.resolve_incident_state("STALE", "team_x") is ResolveOutcome.SKIPPED_WINDOW
    assert ch.closed == [], "one healthy observation must not close the issue"
    assert len(ch.telegram) == 1, "no 'resolved' push before the window is met"
    assert _streak_state(storage, "STALE", "team_x")["healthy_streak"] == 1

    assert store.resolve_incident_state("STALE", "team_x") is ResolveOutcome.RESOLVED
    assert ch.closed == [filed]
    assert len(ch.telegram) == 2
    assert _streak_state(storage, "STALE", "team_x") is None, "delete-to-resolve"


def test_recovery_window_resets_when_the_condition_is_still_unhealthy(monkeypatch):
    """An unhealthy observation RESETS the count: alternating readings never clear.

    This is the flap the window exists to suppress. Without the reset at the
    dedup path, healthy-run-1 + unhealthy + healthy-run-2 would accumulate to 2
    and clear on readings that were never consecutive.
    """
    from tortoise.alert_store import ResolveOutcome

    monkeypatch.delenv("ALERT_RECOVERY_STREAK", raising=False)
    ch = _FakeChannels()
    storage = MemoryStorage()
    store = _store(ch, storage)

    for _ in range(3):
        store.open_incident("STALE", "team_x")          # condition still true
        assert store.resolve_incident_state("STALE", "team_x") is ResolveOutcome.SKIPPED_WINDOW
        assert _streak_state(storage, "STALE", "team_x")["healthy_streak"] == 1, (
            "the count must restart at 1 on every healthy observation")
    assert ch.closed == [], "a flapping condition must never clear"
    assert len(ch.issues) == 1, "and it must never file a second issue"

    # Two consecutive healthy observations (no open in between) DO clear.
    assert store.resolve_incident_state("STALE", "team_x") is ResolveOutcome.RESOLVED
    assert len(ch.closed) == 1


def test_recovery_window_is_not_applied_outside_the_dr_plane(monkeypatch):
    """A human-triggered resolve clears on the first observation (window 1).

    ``DATA_LOSS_CANDIDATE`` is resolved by the operator re-baselining; a window
    would make them do it twice, which is why the boundary excludes it and why
    the field default (1) is what applies when no override is configured.
    """
    from tortoise.alert_store import ResolveOutcome

    monkeypatch.delenv("ALERT_RECOVERY_STREAK", raising=False)
    ch = _FakeChannels()
    storage = MemoryStorage()
    store = _store(ch, storage)
    store.open_incident("DATA_LOSS_CANDIDATE", "team_x")
    assert store.resolve_incident_state(
        "DATA_LOSS_CANDIDATE", "team_x") is ResolveOutcome.RESOLVED
    assert len(ch.closed) == 1


def test_recovery_window_honours_the_per_kind_override(monkeypatch):
    """``ALERT_RECOVERY_STREAKS`` sets one kind's window without touching others."""
    from tortoise.alert_store import ResolveOutcome

    monkeypatch.delenv("ALERT_RECOVERY_STREAK", raising=False)
    monkeypatch.setenv("ALERT_RECOVERY_STREAKS", "STALE=3")
    ch = _FakeChannels()
    storage = MemoryStorage()
    store = _store(ch, storage)
    store.open_incident("STALE", "team_x")
    for expected in (1, 2):
        assert store.resolve_incident_state(
            "STALE", "team_x") is ResolveOutcome.SKIPPED_WINDOW
        assert _streak_state(storage, "STALE", "team_x")["healthy_streak"] == expected
    assert store.resolve_incident_state("STALE", "team_x") is ResolveOutcome.RESOLVED


def test_streak_reader_prefers_a_present_healthy_streak_even_at_zero():
    """#3146 review ISSUE 3: the reset spelling (``healthy_streak: 0``) is authoritative.

    Both spellings can coexist for one deploy cycle (the driver's legacy
    ``fresh_streak`` beside the new ``healthy_streak``). If the reader skipped a
    present ``0`` and fell through to a leftover ``fresh_streak: 1``, the window
    gate would compute ``1 + 1 = 2`` and clear on a SINGLE healthy observation —
    the fabricated recovery the reset exists to prevent. The bash twin's
    ``.healthy_streak // .fresh_streak`` prefers the explicit ``0``; so must this.
    """
    from tortoise.alert_store import _streak_of

    assert _streak_of({"healthy_streak": 0, "fresh_streak": 1}) == 0, (
        "a present healthy_streak of 0 must win over a stale fresh_streak sibling")
    assert _streak_of({"healthy_streak": 2, "fresh_streak": 5}) == 2
    # the fallback is real: only an ABSENT (or null) new spelling falls through
    assert _streak_of({"fresh_streak": 1}) == 1
    assert _streak_of({"healthy_streak": None, "fresh_streak": 1}) == 1
    assert _streak_of({}) == 0


def test_recovery_reset_is_not_defeated_by_a_leftover_fresh_streak(monkeypatch):
    """#3146 review ISSUE 3, end to end: the reset survives the fallback.

    Seeded with ``healthy_streak: 0`` beside ``fresh_streak: 1``, one healthy
    observation must count as 1/2 and keep the incident open. Pre-fix the reader
    returned 1, the gate computed 2/2 and the incident was RESOLVED.
    """
    from tortoise.alert_store import DEDUP_PREFIX, ResolveOutcome

    monkeypatch.delenv("ALERT_RECOVERY_STREAK", raising=False)
    ch = _FakeChannels()
    storage = MemoryStorage()
    store = _store(ch, storage)
    store.open_incident("STALE", "team_x")
    key = f"{DEDUP_PREFIX}STALE/team_x.json"
    state = json.loads(storage.download(key))
    state["healthy_streak"] = 0
    state["fresh_streak"] = 1
    storage.upload(key, json.dumps(state).encode(),
                   content_type="application/json")

    assert store.resolve_incident_state(
        "STALE", "team_x") is ResolveOutcome.SKIPPED_WINDOW, (
        "the reset count (0) must not be overridden by the legacy sibling")
    assert ch.closed == [], "one healthy observation must not close the incident"
    assert _streak_state(storage, "STALE", "team_x")["healthy_streak"] == 1


# ── #12243: a DEDUPed incident records the observation on its issue ──────────
#
# Pre-#12243 every DEDUP return reset the recovery window and posted NOTHING, so
# an incident re-observed on every sweep was indistinguishable on GitHub from one
# that fired once and went quiet. Measured cost: 21 open `[DR]
# DATA_LOSS_CANDIDATE` issues, ages 23-29 days, zero comments each (#12136).
#
# The bash driver's twin path has had the missing half since #3907
# (`gh_record_occurrence`); these cases pin the Python half of the same
# lifecycle, additively: a record never changes the lifecycle.


class _RecordChannels(_FakeChannels):
    """``_FakeChannels`` + the recurrence-record egress (#12243).

    Kept as a SUBCLASS so the existing fixtures are untouched: a store built by
    ``_store`` still has no comment channel, which is the pre-#12243 behaviour.
    """

    def __init__(self):
        super().__init__()
        self.recurrence: list[tuple[int, str]] = []
        self.fail_comment = False

    def comment_issue(self, number, body):
        if self.fail_comment:
            raise RuntimeError("github down (comment)")
        self.recurrence.append((number, body))


def _recording_store(channels, storage, now=None) -> AlertStore:
    """A store WITH the record channel — the production shape after #12243."""
    return AlertStore(
        storage,
        file_issue=channels.file_issue,
        close_issue=channels.close_issue,
        search_open=channels.search_open,
        push_telegram=channels.push_telegram,
        comment_issue=channels.comment_issue,
        default_writer="unspecified",
        repo="daniel-ospina/tortoise",
        assignee="daniel-ospina",
        now=now,
    )


def test_a_deduped_incident_records_the_occurrence_on_its_issue():
    """The 21-incident case: an ALREADY-filed incident re-observed records it."""
    from tortoise.alert_store import OpenOutcome

    ch = _RecordChannels()
    storage = MemoryStorage()
    _sentinel(storage, "DATA_LOSS_CANDIDATE", 9305, key="team_x")
    store = _recording_store(ch, storage)

    assert store.open_incident_state(
        "DATA_LOSS_CANDIDATE", "team_x") is OpenOutcome.DEDUP
    assert ch.issues == {}, "a dedup must not file a second issue"
    assert len(ch.recurrence) == 1, "the observation must appear on the issue"
    number, body = ch.recurrence[0]
    assert number == 9305
    assert "Observed again" in body and "DATA_LOSS_CANDIDATE" in body
    assert "team_x" in body


def test_the_recurrence_record_is_exactly_the_marker_and_a_timestamp():
    """The driver counts its OWN marked comments; ours must not inflate it.

    The body is pinned EXACTLY, because "no published count" is a claim about
    every spelling of a number (``Recurrence #N``, ``Observed N times``, ``Nth
    sweep``), and an assertion on one literal would let the others through. The
    only variable is the injected clock.
    """
    from datetime import datetime

    from tortoise.alert_store import OCCURRENCE_MARKER

    assert "dr-occurrence" in OCCURRENCE_MARKER, (
        "both markers share the prefix, so one filter finds both")
    assert "<!-- dr-occurrence -->" not in OCCURRENCE_MARKER, (
        "the driver derives a published recurrence NUMBER by counting comments "
        "under its own marker; a second writer under the identical marker would "
        "be counted as one of its sweeps")

    ch = _RecordChannels()
    storage = MemoryStorage()
    _sentinel(storage, "STALE", 4242, key="team_x")
    clock = [datetime(2026, 11, 12, 20, 44, tzinfo=UTC)]
    store = _recording_store(ch, storage, now=lambda: clock[0])
    store.open_incident_state("STALE", "team_x")

    assert ch.recurrence == [(
        4242,
        "🔁 **Observed again** — `[DR] STALE — team_x` was still unhealthy at "
        f"`{clock[0].isoformat()}`. This incident is already tracked by this "
        "issue, so no duplicate was filed.\n\n"
        f"{OCCURRENCE_MARKER}",
    )], "the record carries no running number — only the marker and a stamp"


def test_the_recurrence_record_is_bounded_per_incident_per_utc_day():
    """The sweep re-observes every incident; each gets ONE record a day.

    BOTH halves matter, so TWO incidents of the same kind are driven on one
    fixed clock: a bound held in a process-global (or keyed per KIND) passes the
    one-incident case and silences incident B for the whole day — the false
    silence #12243 exists to remove.
    """
    from datetime import datetime, timedelta

    from tortoise.alert_store import OpenOutcome

    ch = _RecordChannels()
    storage = MemoryStorage()
    _sentinel(storage, "DATA_LOSS_CANDIDATE", 8663, key="team_x")
    _sentinel(storage, "DATA_LOSS_CANDIDATE", 8664, key="team_y")
    clock = [datetime(2026, 11, 12, 20, 44, tzinfo=UTC)]
    store = _recording_store(ch, storage, now=lambda: clock[0])

    for _ in range(3):  # three sweeps inside one UTC day, TWO incidents each
        assert store.open_incident_state(
            "DATA_LOSS_CANDIDATE", "team_x") is OpenOutcome.DEDUP
        assert store.open_incident_state(
            "DATA_LOSS_CANDIDATE", "team_y") is OpenOutcome.DEDUP
    assert sorted(n for n, _ in ch.recurrence) == [8663, 8664], (
        "one record PER INCIDENT per UTC day — a global or per-kind bound would "
        "silence the second incident")

    clock[0] = clock[0] + timedelta(days=1)
    store.open_incident_state("DATA_LOSS_CANDIDATE", "team_x")
    store.open_incident_state("DATA_LOSS_CANDIDATE", "team_y")
    assert len(ch.recurrence) == 4, "the next UTC day records again"


def test_a_failed_recurrence_comment_never_changes_the_incident_lifecycle():
    """Additive only: a comment failure is logged, never a failed poll.

    And it must NOT swallow the incident: the #3146 recovery-window reset still
    lands even though the record's attempt consumed the day.
    """
    from tortoise.alert_store import OpenOutcome

    ch = _RecordChannels()
    storage = MemoryStorage()
    _sentinel(storage, "DATA_LOSS_CANDIDATE", 9375, key="team_x")
    key = "ops/alerts/DATA_LOSS_CANDIDATE/team_x.json"
    seeded = json.loads(storage.download(key))
    seeded["healthy_streak"] = 3
    storage.upload(key, json.dumps(seeded).encode(),
                   content_type="application/json")

    ch.fail_comment = True
    store = _recording_store(ch, storage)
    assert store.open_incident_state(
        "DATA_LOSS_CANDIDATE", "team_x") is OpenOutcome.DEDUP
    assert ch.closed == [], "a failed record must not close the incident"
    assert ch.issues == {}, "a failed record must not re-file the incident"
    assert ch.recurrence == [], "the failed post is not a record"
    assert _streak_state(storage, "DATA_LOSS_CANDIDATE", "team_x")[
        "healthy_streak"] == 0, "the #3146 reset must survive a failed record"
    assert json.loads(storage.download(key)).get(
        "last_occurrence_record") is not None, (
        "additive-only is an ACTIVE property: the attempt happened and consumed "
        "the day, which is what keeps a broken channel from storming")


def test_a_persistently_failing_channel_is_attempted_once_per_day():
    """The bound caps ATTEMPTS, not just successes (#12243 review P1).

    `open_incident_state` runs once per incident per POLL, so a channel that can
    never succeed — a locked issue (403), a 404, a token without `issues: write`,
    a secondary rate limit — would otherwise re-POST on every poll forever, on
    the same credential the incident FILING needs. One attempt a day bounds it.
    """
    from datetime import datetime, timedelta

    ch = _RecordChannels()
    storage = MemoryStorage()
    _sentinel(storage, "DATA_LOSS_CANDIDATE", 8804, key="team_x")
    clock = [datetime(2026, 11, 12, 9, 0, tzinfo=UTC)]
    ch.fail_comment = True
    store = _recording_store(ch, storage, now=lambda: clock[0])
    calls = 0
    original = ch.comment_issue

    def counting(number, body):
        nonlocal calls
        calls += 1
        original(number, body)

    store._comment = counting

    for _ in range(5):  # five polls inside one UTC day
        store.open_incident_state("DATA_LOSS_CANDIDATE", "team_x")
    assert calls == 1, "a failing channel must be attempted once, not once per poll"

    clock[0] = clock[0] + timedelta(days=1)
    store.open_incident_state("DATA_LOSS_CANDIDATE", "team_x")
    assert calls == 2, "the next UTC day attempts again"


def test_the_record_body_is_scrubbed_at_the_publication_boundary():
    """#3293: a PUBLIC issue comment is a publication sink — #12243 review P1.

    `_title`, `_body` and `_telegram_text` all scrub at this boundary so no
    caller has to remember it; the record must not be the one sink that does not.
    """
    ch = _RecordChannels()
    storage = MemoryStorage()
    _sentinel(storage, "STALE", 4711, key="/team/data/x")
    store = _recording_store(ch, storage)
    # A subject carrying a filesystem path is the shape redact_for_publication
    # rewrites; a real org_id is a slug, so the assertion is about the BOUNDARY,
    # not about today's values.
    store.open_incident_state("STALE", "/team/data/x")

    body = ch.recurrence[0][1]
    assert "/team/data/x" not in body, "the caller-supplied subject must be scrubbed"
    assert "[DR] STALE" in body


def test_a_store_without_a_record_channel_posts_nothing():
    """No channel configured == the pre-#12243 behaviour, unchanged."""
    from tortoise.alert_store import OpenOutcome

    ch = _FakeChannels()
    storage = MemoryStorage()
    _sentinel(storage, "STALE", 111, key="team_x")
    store = _store(ch, storage)

    assert store.open_incident_state("STALE", "team_x") is OpenOutcome.DEDUP
    assert "last_occurrence_record" not in json.loads(
        storage.download("ops/alerts/STALE/team_x.json"))


class _LateWriterStorage(MemoryStorage):
    """The other writer wins the create AFTER our alias read missed it.

    Drives the 412-adoption DEDUP return (``existing`` carries a live issue), the
    second of the three DEDUP exits #12243 must record from.
    """

    def __init__(self, key, payload):
        super().__init__()
        self._key = key
        self._payload = payload
        self._armed = True

    def create_if_not_exists(self, key, body):
        if self._armed and key == self._key:
            self._armed = False
            self.upload(key, json.dumps(self._payload).encode(),
                        content_type="application/json")
        return super().create_if_not_exists(key, body)


class _LateSiblingStorage(MemoryStorage):
    """Our create LANDS, then the other writer's alias appears beside it."""

    def __init__(self, sibling_key, payload):
        super().__init__()
        self._sibling = sibling_key
        self._payload = payload
        self._armed = True

    def create_if_not_exists(self, key, body):
        created = super().create_if_not_exists(key, body)
        if created and self._armed:
            self._armed = False
            self.upload(self._sibling, json.dumps(self._payload).encode(),
                        content_type="application/json")
        return created


def test_the_412_adoption_return_also_records_the_occurrence():
    """The other writer won the create — the observation still reaches the issue."""
    from tortoise.alert_store import OpenOutcome

    ch = _RecordChannels()
    key = "ops/alerts/STALE/team_x.json"
    storage = _LateWriterStorage(key, {
        "kind": "STALE", "issue_number": 7777,
        "filed_at": "2026-09-10T00:00:00Z",
    })
    store = _recording_store(ch, storage)

    assert store.open_incident_state("STALE", "team_x") is OpenOutcome.DEDUP
    assert ch.issues == {}, "the winner's issue is adopted, never duplicated"
    assert [n for n, _ in ch.recurrence] == [7777]


def test_the_lost_create_race_return_also_records_the_occurrence():
    """Our sentinel landed; the other writer's alias holds the live issue."""
    from tortoise.alert_store import OpenOutcome

    ch = _RecordChannels()
    storage = _LateSiblingStorage("ops/alerts/STALE/global.json", {
        "kind": "STALE", "issue_number": 8888,
        "filed_at": "2026-09-10T00:00:00Z",
    })
    store = _recording_store(ch, storage)

    assert store.open_incident_state("STALE", "") is OpenOutcome.DEDUP
    assert ch.issues == {}, "the sibling's issue is adopted, never duplicated"
    assert [n for n, _ in ch.recurrence] == [8888], (
        "the observation must reach the issue the sibling filed")


class _UnwritableSentinelStorage(MemoryStorage):
    """Sentinel READS succeed, sentinel WRITES are refused (a partial R2 outage).

    The mirror-direction hazard of #12243's attempt bound: if the day's claim
    cannot be written and the record is posted anyway, every poll re-enters and
    the "bounded" path bursts.
    """

    def __init__(self, blocked_key: str):
        super().__init__()
        self._blocked = blocked_key
        self.armed = False

    def upload(self, key, data, content_type=None):
        if self.armed and key == self._blocked:
            raise RuntimeError("R2 put 503")
        return super().upload(key, data, content_type=content_type)


def test_an_unwritable_bound_never_bursts():
    """No claim, no post: a missed record is bounded, a burst is not."""
    from datetime import datetime

    from tortoise.alert_store import OpenOutcome

    ch = _RecordChannels()
    key = "ops/alerts/DATA_LOSS_CANDIDATE/team_x.json"
    storage = _UnwritableSentinelStorage(key)
    storage.upload(key, json.dumps({
        "kind": "DATA_LOSS_CANDIDATE", "issue_number": 9305,
        "filed_at": "2026-09-10T00:00:00Z",
    }).encode())
    storage.armed = True  # the outage starts AFTER the sentinel was seeded
    clock = [datetime(2026, 11, 12, 9, 0, tzinfo=UTC)]
    store = _recording_store(ch, storage, now=lambda: clock[0])

    for _ in range(5):  # five polls, the day claim never lands
        assert store.open_incident_state(
            "DATA_LOSS_CANDIDATE", "team_x") is OpenOutcome.DEDUP
    assert ch.recurrence == [], (
        "posting without a written bound is one comment per poll — unbounded")


def test_each_half_of_the_cas_comparison_is_load_bearing():
    """#12243 cycle-3 P1: the guard is a CONJUNCTION of two fields.

    A fixture that changes both at once leaves each half unpinned, and the
    `issue_number` half is the load-bearing one: a re-file inside the same UTC
    SECOND keeps `filed_at` identical (the driver stamps `date -u +%FT%TZ`), so a
    test that only ever moves both cannot see its removal.
    """
    from tortoise.alert_store import OpenOutcome

    cases = [
        # only the issue number moves (a same-second re-file)
        dict(new_issue=99, new_filed_at="2026-09-10T00:00:00Z"),
        # only the filed_at moves
        dict(new_issue=5150, new_filed_at="2026-09-11T00:00:00Z"),
    ]
    for i, kwargs in enumerate(cases):
        ch = _RecordChannels()
        key = f"ops/alerts/STALE/team_{i}.json"
        storage = MemoryStorage()
        _sentinel(storage, "STALE", 5150, key=f"team_{i}")
        refiling = _RefilingStorage(key, reads_before=1, **kwargs)
        refiling.upload(key, storage.download(key))
        store = _recording_store(ch, refiling)

        assert store.open_incident_state(
            "STALE", f"team_{i}") is OpenOutcome.DEDUP
        state = json.loads(refiling.download(key))
        assert state["issue_number"] == kwargs["new_issue"], (i, "fixture moved")
        assert "last_occurrence_record" not in state, (
            i, "a sentinel re-filed under us must not have its day stamped")
        assert ch.recurrence == [], (i, "and nothing is posted to the old issue")


def test_a_sentinel_re_filed_mid_call_is_not_stamped_and_not_recorded():
    """The CAS branch: a re-filed sentinel must not have its day consumed.

    Without the `(issue_number, filed_at)` comparison the day lands on the OTHER
    writer's fresh sentinel, consuming that incident's day budget (#2844/#3030).
    """
    from tortoise.alert_store import OpenOutcome

    ch = _RecordChannels()
    key = "ops/alerts/STALE/team_x.json"
    storage = MemoryStorage()
    _sentinel(storage, "STALE", 5150, key="team_x")
    refiling = _RefilingStorage(key, reads_before=1)
    refiling.upload(key, storage.download(key))
    store = _recording_store(ch, refiling)

    assert store.open_incident_state("STALE", "team_x") is OpenOutcome.DEDUP
    state = json.loads(refiling.download(key))
    assert state["issue_number"] == 99, "the fixture must have re-filed"
    assert "last_occurrence_record" not in state, (
        "a sentinel re-filed under us must not have its day stamped")
    assert ch.recurrence == [], "and no record goes to the OLD issue number"


def test_a_fresh_filing_posts_no_recurrence_record():
    """Only a DEDUP is a recurrence (#12243 cycle-3 P2).

    A record on the FILED path would say "observed again" on an incident's own
    first filing, and would consume that incident's day budget before any
    recurrence happened.
    """
    from tortoise.alert_store import OpenOutcome

    ch = _RecordChannels()
    store = _recording_store(ch, MemoryStorage())

    assert store.open_incident_state("STALE", "team_x") is OpenOutcome.FILED
    assert len(ch.issues) == 1
    assert ch.recurrence == [], "a first filing is not a recurrence"
