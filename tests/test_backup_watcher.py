"""Tests for tortoise/backup_watcher.py — compute_status table + poll loop."""

from __future__ import annotations

import json
import logging
import secrets
from datetime import datetime, timedelta, timezone

import pytest

from tortoise.alert_store import AlertStore, CloseCooldown
from tortoise.backup_watcher import (
    HEARTBEAT_KEY,
    BackupWatcher,
    compute_status,
)
from tortoise.hosted_backup import MemoryStorage

FIXED = datetime(2026, 8, 8, 12, 0, 0, tzinfo=timezone.utc)  # noqa: UP017


@pytest.fixture(autouse=True)
def _pre_3146_window(monkeypatch):
    """Pin the recovery window to 1 for the ORCHESTRATION tests in this module.

    #3146 made recovery a hysteresis condition, so a window-declared DR kind
    needs N consecutive healthy observations before ``resolve_incident`` clears
    it. These tests exercise the watcher's poll/shrink/grace ORCHESTRATION —
    which subjects it opens and closes, and how failures are carried pending —
    not the window itself, so ``ALERT_RECOVERY_STREAK=1`` (the config's own
    "clear now" lever) keeps each asserting one behaviour. The window's own
    effect on this loop is pinned by ``test_recovery_window_*`` below (and by
    the dedicated store tests in ``test_alert_store.py``), which delete this
    override and exercise the DECLARED default.
    """
    monkeypatch.setenv("ALERT_RECOVERY_STREAK", "1")


def _ts(hours_ago: float) -> datetime:
    return FIXED - timedelta(hours=hours_ago)


class _Channels:
    def __init__(self):
        self.issues: dict[int, str] = {}
        self.bodies: dict[int, str] = {}
        self.telegram: list[str] = []
        self._next = 1

    def file_issue(self, title, body):
        n = self._next
        self._next += 1
        self.issues[n] = title
        # The FILED ARTIFACT, not the call: the #5047 payload assertions read
        # what the tracker would actually hold.
        self.bodies[n] = body
        return n

    def close_issue(self, number, comment=None):
        self.issues.pop(number, None)

    def search_open(self, kind, org_id=""):
        return [
            n for n, t in self.issues.items()
            if f"[DR] {kind}" in t
            and (org_id == "" or t.endswith(f" — {org_id}"))
        ]

    def push_telegram(self, text):
        self.telegram.append(text)


class _CloseFailingChannels(_Channels):
    """The REAL close path failing — not a patched ``resolve_incident``.

    #5191: the issue is about a close that *raises* inside a poll cycle, so the
    fixture must fail the actual ``close_issue`` the ``AlertStore`` calls (a
    monkeypatched ``resolve_incident`` would bypass the very code under test).
    """

    def __init__(self):
        super().__init__()
        self.fail_close = True
        self.close_attempts = 0

    def close_issue(self, number, comment=None):
        self.close_attempts += 1
        if self.fail_close:
            raise RuntimeError("GitHub 502 while closing the incident issue")
        self.issues.pop(number, None)


def _store(ch) -> AlertStore:
    return AlertStore(
        MemoryStorage(),
        file_issue=ch.file_issue, close_issue=ch.close_issue,
        search_open=ch.search_open, push_telegram=ch.push_telegram,
        repo="daniel-ospina/tortoise", assignee="u", now=lambda: FIXED,
    )


# ── the two R2 failure archetypes (#8422) ───────────────────────────────────
# A ``BackupStorage`` whose ``list`` raises is AMBIGUOUS between the DR
# vocabulary's two tiers (#3147): the substrate may not answer at all, or it may
# answer while this credential may not list. `MemoryStorage.head_bucket`
# returning normally is the evidence that separates them, so a double must say
# which failure it means — otherwise a test silently asserts one tier while
# simulating the other.


class _R2Unreachable(MemoryStorage):
    """R2 does not ANSWER — the reachability tier.

    Both the listing and the bucket-level HEAD fail, so the watcher has no
    evidence the substrate is there and files ``R2_DOWN``.
    """

    def list(self, prefix):
        raise ConnectionError("r2 down")

    def head_bucket(self):
        raise ConnectionError("r2 down")


class _R2Unlistable(MemoryStorage):
    """R2 ANSWERS but this credential cannot LIST — the listing tier (#8422).

    The bucket-level HEAD returns (the substrate answered) while ``list`` is
    denied, which is the documented ``R2_LIST_OK=0`` permission class. The
    watcher therefore files ``R2_UNLISTABLE``, not ``R2_DOWN``.
    """

    def list(self, prefix):
        raise ConnectionError("AccessDenied: ListObjects on backups/")

    # `head_bucket` is inherited: the substrate answers this probe.


# ── compute_status table ────────────────────────────────────────────────────


def _status(**kw):
    base = dict(
        now=FIXED, orgs=[], r2_orgs=[], state_orgs=[], newest_ts_by_org={},
        simulate_age=None, driver_heartbeat_ts=None, r2_ok=True, known_good=True,
        stale_threshold_min=90, driver_down_threshold_min=240,
        in_grace=False, kill_switch_off=False,
    )
    base.update(kw)
    return compute_status(**base)


def test_status_never_for_seam_team_without_archive():
    s = _status(orgs=["team_a"])
    assert s["per_team"]["team_a"] == "never"


def test_status_stale_and_ok():
    s = _status(orgs=["team_a", "team_b"], r2_orgs=["team_a", "team_b"],
                state_orgs=["team_a", "team_b"],
                newest_ts_by_org={"team_a": _ts(1), "team_b": _ts(100)})
    assert s["per_team"]["team_a"] == "ok"
    assert s["per_team"]["team_b"] == "stale"


def test_status_stamp_missing():
    s = _status(orgs=["team_a"], r2_orgs=["team_a"], state_orgs=[],
                newest_ts_by_org={"team_a": _ts(1)})
    assert s["per_team"]["team_a"] == "stamp_missing"


def test_status_no_teams_signal():
    s = _status()
    assert s["no_teams"] is True
    assert s["per_team"] == {}


def test_status_unknown_on_fresh_boot_r2_down():
    s = _status(r2_ok=False, known_good=False)
    assert s["unknown"] is True


def test_status_driver_down():
    s = _status(driver_heartbeat_ts=_ts(300))
    assert s["driver_down"] is True
    s2 = _status(driver_heartbeat_ts=_ts(1))
    assert s2["driver_down"] is False


def test_status_driver_down_suppressed_by_kill_switch():
    s = _status(driver_heartbeat_ts=_ts(300), kill_switch_off=True)
    assert s["driver_down"] is False


# ── #15104 Decision 1B: the DEPARTED class ─────────────────────────────────


def test_status_departed_is_disclosed_not_asserted_stale():
    """#15104: an R2 prefix whose org has NO row in a CERTIFIED census is
    `departed` — a counted, disclosed class — and NOT `stale`. Asserting it
    stale filed an alarm that could never resolve: nothing ever writes a
    departed org's prefix again (measured 2026-12-04: 63 of 94 prefixes)."""
    s = _status(
        orgs=["team_live"], r2_orgs=["team_live", "team_gone"],
        state_orgs=["team_live", "team_gone"],
        newest_ts_by_org={"team_live": _ts(1), "team_gone": _ts(200)},
        census_certified=True, prior_census={"team_live"},
    )
    assert s["per_team"]["team_gone"] == "departed"
    assert s["per_team"]["team_live"] == "ok"


def test_status_departed_needs_two_certified_absences():
    """The fail-open half: a departure seen the FIRST time we look is a short
    census read until proven otherwise, so the org keeps its asserted label for
    that poll (see `test_watcher_universe_shrink_keeps_an_org_that_still_has_
    archives` — the invariant this preserves)."""
    kw = dict(
        orgs=["team_live"], r2_orgs=["team_live", "team_gone"],
        state_orgs=["team_live"],
        newest_ts_by_org={"team_live": _ts(1), "team_gone": _ts(200)},
        census_certified=True,
    )
    # no prior certified census at all (fresh boot) -> assert, never depart
    assert _status(prior_census=None, **kw)["per_team"]["team_gone"] == "stale"
    # present in the PREVIOUS certified census -> one absence only
    assert _status(prior_census={"team_live", "team_gone"},
                   **kw)["per_team"]["team_gone"] == "stale"


def test_status_unconfirmed_census_never_departs():
    """#15104's hard rule: the class may only be produced from a CERTIFIED
    census. On an UNCONFIRMED read ``orgs`` is the last-known surface, so an
    R2-only id is not evidence of a departure — it keeps today's fail-open
    label (assert toward ALERTING). This is the direction the issue forbids
    reversing: a truncated census must never silence the pool."""
    kw = dict(
        orgs=["team_live"], r2_orgs=["team_live", "team_gone"],
        state_orgs=["team_live"],
        newest_ts_by_org={"team_live": _ts(1), "team_gone": _ts(200)},
        prior_census={"team_live"},
    )
    assert _status(census_certified=False, **kw)["per_team"]["team_gone"] == "stale"


def test_status_empty_or_foreign_census_never_departs():
    """The credibility half of #15104's fail-open rule. An EMPTY certified census
    cannot be told apart from a broken read (a fresh deployment and a
    permission/filter fault look identical), and a census sharing NO id with the
    pool describes some other population — neither may resolve a live org's DR
    alarm by calling every prefix `departed`. The same holds for an empty
    PREVIOUS register: it carries no id, so a `is not None` test would treat the
    first absence as the second one."""
    kw = dict(
        r2_orgs=["team_gone", "team_live"], state_orgs=[],
        newest_ts_by_org={"team_gone": _ts(200)},
        census_certified=True, prior_census=set(),
    )
    assert _status(orgs=[], **kw)["per_team"]["team_gone"] == "stale"
    assert _status(orgs=["other_org"], **kw)["per_team"]["team_gone"] == "stale"
    # The third way in, and the one the overlap test does NOT cover (it grades
    # `orgs`, not `prior_census`): the two id sets DO overlap on `team_live`, so
    # credibility hinges on the prior register. An empty one must read as "no
    # previous census", exactly like `None` — otherwise `team_gone` is declared
    # departed on its FIRST absence and a live org's DR alarm is resolved on one
    # reading, which is the resolution this change exists to forbid.
    assert _status(orgs=["team_live"], **kw)["per_team"]["team_gone"] == "stale"
    assert _status(orgs=["team_live"], **{**kw, "prior_census": None})["per_team"][
        "team_gone"
    ] == "stale"
    # …and the contrast that makes the two lines above mean something: a prior
    # register that also OMITS the org is the second consecutive absence, so it
    # does depart. (A prior register that NAMED the org would be one absence.)
    assert _status(
        orgs=["team_live"], **{**kw, "prior_census": {"team_live"}}
    )["per_team"]["team_gone"] == "departed"


def test_status_departed_does_not_revoke_on_an_uncertifiable_read():
    """#15104 review P1: an uncertifiable census must NOT revoke a certified
    departure. It arrives here as `orgs` (the last-known surface still carries
    the key), so without the carry-forward the whole cohort re-derives an AGE
    claim, the watcher files a per-tenant STALE for each of them, and a certified
    poll two later closes them — ~63 filed issues and 63 closes per blip."""
    kw = dict(
        orgs=["team_a"], r2_orgs=["team_a"], state_orgs=["team_a"],
        newest_ts_by_org={"team_a": _ts(200)},
        census_certified=False, prior_census={"team_A_prior"},
    )
    carried = _status(carried_departed={"team_a"}, **kw)
    assert carried["per_team"]["team_a"] == "departed"
    assert carried["departed_carried"] is True
    assert carried["departed_credible"] is False
    # …and the same shape with NOTHING carried keeps today's asserted class.
    assert _status(carried_departed=None, **kw)["per_team"]["team_a"] == "stale"
    assert _status(carried_departed=set(), **kw)["per_team"]["team_a"] == "stale"


def test_status_a_certified_census_naming_the_org_revokes_a_carried_departure():
    """⛔ #15104 review cycle-3 P1: a carried label must YIELD to a CERTIFIED
    census that names the org. On a degraded R2 poll `compute_status` substitutes
    `r2_orgs = orgs`, so `org in r2_orgs` is true for every census org and
    `departures_credible` is false — without the revocation clause a LIVE org the
    census explicitly names would read `departed` (resolving its per-tenant kinds
    and dropping its per-graph keys) for as long as the R2 read kept failing."""
    s = _status(
        orgs=["team_a"], r2_orgs=["team_a"], state_orgs=["team_a"],
        newest_ts_by_org={"team_a": _ts(200)},
        census_certified=True, prior_census={"team_a"},
        carried_departed={"team_a"},
        r2_ok=False, known_good=True,      # degraded R2, census READ and certified
    )
    assert s["per_team"]["team_a"] == "stale", (
        "the census says the org is alive; the carried label must not silence it")
    assert s["departed"] == []


def test_status_a_credible_census_revokes_a_carried_departure():
    """The carry-forward is ONE-WAY: a read that certifies the population neither
    adds nor clears a member, but a credible census that CONTAINS the org
    revokes it — so a returning org is picked up on the next certified poll."""
    s = _status(
        orgs=["team_a"], r2_orgs=["team_a", "team_gone"], state_orgs=["team_a"],
        newest_ts_by_org={"team_a": _ts(1), "team_gone": _ts(200)},
        census_certified=True, prior_census={"team_a"},
        carried_departed={"team_gone"},
    )
    assert s["per_team"]["team_a"] == "ok"          # back in the census → revoked
    assert s["departed"] == ["team_gone"]
    assert s["departed_credible"] is True           # so the memory ADVANCES
    assert s["departed_carried"] is False


def test_status_carried_departure_renders_on_an_r2_degraded_poll():
    """#15104 review F2: the runbook promises a departure already certified is
    CARRIED through a DEGRADED read, still excluded, logged `CARRIED` not
    `CONFIRMED`. It was not, for the R2-degraded shape: `r2_orgs` is substituted
    by the CENSUS, so a departed org (absent from the census, present only in R2)
    was not walked at all — `departed` read empty and `departed_carried` read
    False, so the driver re-asserted the whole cohort and POOL_STALE reddened with
    the unsatisfiable population this class exists to remove, on every
    watcher-side R2 blip, with nothing to explain it.

    The certified memory is the only listing this process holds for an R2-only id,
    so it supplies the population — and only for `departed`, because
    `departures_credible` already requires `r2_ok`."""
    s = _status(
        orgs=["team_live"], r2_orgs=["team_live"], state_orgs=["team_live"],
        newest_ts_by_org={"team_live": _ts(1)},
        census_certified=False, prior_census={"team_live"},
        carried_departed={"team_gone"},
        r2_ok=False, known_good=True,           # the R2 read failed
    )
    assert s["per_team"]["team_gone"] == "departed", (
        "a certified departure must survive an R2 outage — the runbook says it does")
    assert s["departed_carried"] is True, (
        "and it must be disclosed as CARRIED, never CONFIRMED, on a blind read")
    assert s["departed_credible"] is False
    assert s["per_team"]["team_live"] == "ok"     # the live org is untouched


def test_status_census_gated_first_absence_stays_asserted():
    """#15104 review P1: with the #3658 eligibility gate WIRED, an org absent from
    the census is absent from the eligible set too — so a ONE-absence poll used to
    read `not_eligible` and resolve the alarm the two-reading rule exists to keep
    asserted. It must fall through to the age classification instead."""
    s = _status(
        orgs=["team_live"], r2_orgs=["team_live", "team_gone"],
        state_orgs=["team_live"],
        newest_ts_by_org={"team_live": _ts(1), "team_gone": _ts(200)},
        census_certified=True,
        prior_census={"team_live", "team_gone"},   # one absence only
        eligible_orgs={"team_live"},
    )
    assert s["per_team"]["team_gone"] == "stale", (
        "one certified absence must not become a silent not_eligible")
    # The gate still scopes a census org that is genuinely not eligible.
    s2 = _status(
        orgs=["team_live", "team_free"], r2_orgs=["team_live", "team_free"],
        state_orgs=[], newest_ts_by_org={"team_live": _ts(1), "team_free": _ts(1)},
        census_certified=True, prior_census={"team_live", "team_free"},
        eligible_orgs={"team_live"},
    )
    assert s2["per_team"]["team_free"] == "not_eligible"


def test_status_departed_beats_the_eligibility_gate():
    """A departed org is absent from the ELIGIBLE census too (a filtered read of
    the same rows), so the #3658 arm would claim it as `not_eligible` and send a
    triager to the tier filter for an org that was DELETED. The departed check
    runs first."""
    s = _status(
        orgs=["team_live"], r2_orgs=["team_live", "team_gone"],
        state_orgs=["team_live"],
        newest_ts_by_org={"team_live": _ts(1), "team_gone": _ts(200)},
        census_certified=True, prior_census={"team_live"},
        eligible_orgs={"team_live"},
    )
    assert s["per_team"]["team_gone"] == "departed"


def test_status_simulate_forces_stale():
    s = _status(orgs=["team_a"], r2_orgs=["team_a"], state_orgs=["team_a"],
                newest_ts_by_org={"team_a": _ts(1)},
                simulate_age=_ts(200))
    assert s["per_team"]["team_a"] == "stale"


def test_status_backup_set_missing():
    s = _status(state_orgs=["team_x"], r2_orgs=[])
    assert s["backup_set_missing"] == ["team_x"]


# ── watcher poll ────────────────────────────────────────────────────────────


def _seed_archive(storage, team: str, hours_ago: float) -> None:
    """Seed with the REAL create_backup key shape: {YYYYMMDD}T{HHMMSSmmm}Z_{rnd}
    (the random suffix is what the freshness parser must strip — review P1-1)."""
    ts = _ts(hours_ago)
    key = f"{ts.strftime('%Y%m%dT%H%M%S')}{ts.microsecond // 1000:03d}Z_{secrets.token_hex(4)}"
    backup_id = f"{team}/{key}"
    manifest = {"backup_id": backup_id, "org_id": team, "graph_name": f"org_{team}",
                "created_at": ts.isoformat(), "node_count": 1, "edge_count": 0,
                "sha256": "0" * 64}
    storage.upload(f"backups/{backup_id}/manifest.json", json.dumps(manifest).encode())
    storage.upload(f"backups/{backup_id}/dump.enc", b"x")


def _seed_state(storage, team: str) -> None:
    storage.upload(
        f"ops/teams/{team}/state.json",
        json.dumps({"node_count": 1, "updated_at": FIXED.isoformat()}).encode(),
    )


def _watcher(storage, ch, *, grace_min=0, orgs=("team_a",), now_fn=None,
              graph_provider=None, eligible_provider=None,
              simulate_enabled=False) -> BackupWatcher:
    store = _store(ch)
    return BackupWatcher(
        storage, store,
        simulate_enabled=simulate_enabled,
        org_provider=lambda: list(orgs),
        state_reader=lambda t: {},
        graph_provider=graph_provider,
        eligible_provider=eligible_provider,
        driver_heartbeat_reader=lambda: {},
        stale_threshold_min=90, driver_down_threshold_min=240,
        grace_min=grace_min, now=now_fn or (lambda: FIXED),
    )


def test_watcher_tracks_current_rss_across_peaks_and_missing_samples(monkeypatch, caplog, tmp_path):
    watcher = _watcher(MemoryStorage(), _Channels())
    status = tmp_path / "status"
    monkeypatch.setattr("tortoise.backup_watcher._PROCESS_STATUS", status)
    watcher._check_memory()  # No procfs.
    for sample in (
        "VmHWM: 90000 kB\n",
        "VmHWM: 90000 kB\nVmRSS: 10000 kB\n",
        "VmHWM: 190000 kB\nVmRSS: 10000 kB\n",
        "VmHWM: 190000 kB\nVmRSS: 75536 kB\n",
        "VmHWM: 190000 kB\nVmRSS: 10000 kB\n",
    ):
        status.write_text(sample, encoding="utf-8")
        watcher._check_memory()
    alerts = [msg for msg in caplog.messages if "RSS growth" in msg]
    assert len(alerts) == 1
    assert "64.0" in alerts[0]


@pytest.mark.parametrize(
    "invalid",
    [
        "VmRSS: -60000 kB",
        "VmRSS: +90000 kB",
        "VmRSS: ９００００ kB",
        "VmRSS: 90_000 kB",
        "VmRSS: 90000.0 kB",
        "VmRSS: 90000 MB",
        "VmRSS: 90000",
        "VmRSS: 90000 kB extra",
        "VmRSS:other 90000 kB",
        "VmRSS:",
    ],
)
def test_watcher_skips_invalid_rss(invalid, monkeypatch, caplog, tmp_path):
    watcher = _watcher(MemoryStorage(), _Channels())
    status = tmp_path / "status"
    monkeypatch.setattr("tortoise.backup_watcher._PROCESS_STATUS", status)
    for sample in (invalid, "VmRSS:\t10000 kB", invalid):
        status.write_text(sample, encoding="utf-8")
        watcher._check_memory()
    assert watcher._rss_baseline == 10000
    assert not any("RSS growth" in msg for msg in caplog.messages)


def test_watcher_alerts_only_above_rss_threshold(monkeypatch, caplog, tmp_path):
    watcher = _watcher(MemoryStorage(), _Channels())
    status = tmp_path / "status"
    monkeypatch.setattr("tortoise.backup_watcher._PROCESS_STATUS", status)
    for rss, expected_alerts in ((0, 0), (50000, 0), (50001, 1)):
        status.write_text(f"VmRSS: {rss} kB", encoding="utf-8")
        watcher._check_memory()
        assert sum("RSS growth" in msg for msg in caplog.messages) == expected_alerts


def test_watcher_opens_stale_incident_and_resolves():
    ch = _Channels()
    storage = MemoryStorage()
    _seed_archive(storage, "team_a", 200)  # stale (>90 min)
    _seed_state(storage, "team_a")
    w = _watcher(storage, ch)
    status = w.poll()
    assert status["per_team"]["team_a"] == "stale"
    assert len(ch.issues) == 1 and "[DR] STALE" in list(ch.issues.values())[0]  # noqa: RUF015
    assert any("STALE" in t for t in ch.telegram)

    # New backup → next poll resolves.
    _seed_archive(storage, "team_a", 0.5)
    w.poll()
    assert ch.issues == {}
    assert any("resolved" in t.lower() for t in ch.telegram)


def test_watcher_never_fires_on_chronic_no_teams():
    ch = _Channels()
    storage = MemoryStorage()
    w = _watcher(storage, ch, orgs=())
    status = w.poll()
    assert status["no_teams"] is True
    assert ch.issues == {}
    assert ch.telegram == []


def test_watcher_unknown_silence_on_r2_down_fresh():
    ch = _Channels()
    w = _watcher(_R2Unreachable(), ch, orgs=("team_a",))
    status = w.poll()
    assert status["unknown"] is True
    assert ch.issues == {}


def test_watcher_never_fires_during_grace():
    ch = _Channels()
    storage = MemoryStorage()
    _seed_archive(storage, "team_a", 200)
    w = _watcher(storage, ch, grace_min=120)
    w.poll()
    assert ch.issues == {}


def test_watcher_driver_down_opens_incident():
    ch = _Channels()
    storage = MemoryStorage()

    def _hb():
        return {"ran_at": _ts(300).isoformat()}

    store = _store(ch)
    w = BackupWatcher(
        storage, store,
        org_provider=lambda: [], state_reader=lambda t: {},
        driver_heartbeat_reader=_hb,
        stale_threshold_min=90, driver_down_threshold_min=240,
        grace_min=0, now=lambda: FIXED,
    )
    status = w.poll()
    assert status["driver_down"] is True
    assert any("[DR] DRIVER_DOWN" in t for t in ch.issues.values())


def test_watcher_writes_heartbeat():
    ch = _Channels()
    storage = MemoryStorage()
    w = _watcher(storage, ch)
    status = w.poll()
    hb = json.loads(storage.download(HEARTBEAT_KEY))
    assert hb["r2_ok"] is True
    assert hb["status"] == status["per_team"]
    for key in ("unknown", "no_teams", "eligible_degraded", "departed_carried"):
        assert hb[key] == status[key]


def test_watcher_degraded_mode_keeps_cached_surface():
    """R2 read failure after a known-good poll must NOT reclassify ok teams as
    stale from an empty cache (review P1-2 — degraded evaluates the cached
    surface, never fabricates)."""
    ch = _Channels()
    storage = MemoryStorage()
    _seed_archive(storage, "team_a", 1)   # fresh → ok
    _seed_state(storage, "team_a")
    w = _watcher(storage, ch)
    w.poll()
    assert w._last_status["per_team"]["team_a"] == "ok"

    w._storage = _R2Unreachable()
    status2 = w.poll()
    # Degraded: the cached surface holds — team_a is NOT reclassified stale.
    assert status2["per_team"]["team_a"] == "ok"
    # An R2 incident IS the one that SHOULD fire while degraded (neither
    # fabricate NOR silence); no STALE for the healthy team. R2_DOWN specifically
    # because this double fails the bucket-level HEAD too (#8422).
    assert list(ch.issues.values()) == ["[DR] R2_DOWN"]


# ── #8422: a watcher-side R2 failure is filed at its OWN tier ───────────────
# The watcher's read is `list()` (list-objects-v2), which fails for BOTH tiers of
# the #3147 vocabulary. These tests pin the discriminator — the bucket-level HEAD
# — to the kind it must select, one shape per test, because the mis-filing is
# exactly a wrong KIND (a labelling defect is invisible to a test that only
# asserts "an incident was filed").


def test_watcher_r2_permission_failure_files_the_listing_tier():
    """A revoked/absent ``ListObjects`` grant is NOT an unreachable substrate.

    The read fails, but the bucket-level HEAD is ANSWERED — positive evidence the
    substrate is there — so the incident must be filed at the LISTING tier
    (``R2_UNLISTABLE``, the class the driver reports as ``R2_LIST_OK=0``). Filing
    ``R2_DOWN`` here is a mislabelled incident: its recovery evidence is "a probe
    reaches R2", which this fault satisfies on the very next poll, so the label
    would clear for a condition that never recovered.
    """
    ch = _Channels()
    storage = MemoryStorage()
    _seed_archive(storage, "team_a", 1)
    _seed_state(storage, "team_a")
    w = _watcher(storage, ch)
    w.poll()
    assert ch.issues == {}

    w._storage = _R2Unlistable()
    w.poll()
    assert list(ch.issues.values()) == ["[DR] R2_UNLISTABLE"], (
        "a listing failure beside an ANSWERING bucket-level HEAD is the listing "
        "tier — R2_DOWN would claim the substrate does not answer"
    )


def test_watcher_r2_unreachable_files_the_reachability_tier():
    """Both probes fail ⇒ no evidence R2 answered ⇒ the reachability tier."""
    ch = _Channels()
    storage = MemoryStorage()
    _seed_archive(storage, "team_a", 1)
    _seed_state(storage, "team_a")
    w = _watcher(storage, ch)
    w.poll()
    assert ch.issues == {}

    w._storage = _R2Unreachable()
    w.poll()
    assert list(ch.issues.values()) == ["[DR] R2_DOWN"], (
        "nothing answered, so the filing must stay on the reachability tier — "
        "claiming the listing tier would assert R2 answered"
    )


def test_watcher_r2_probe_clears_r2_down_while_the_listing_still_fails():
    """``R2_DOWN``'s recovery condition is "the substrate ANSWERS a probe".

    Once the bucket-level HEAD is answered that condition is satisfied, even
    though the pool still cannot be listed — so ``R2_DOWN`` must be RESOLVED with
    the listing tier filed BESIDE it (#3147: one kind = one recovery condition).
    Leaving it open would strand it on the listing fault's timeline, and the
    two-tier split exists precisely so each kind clears on its own evidence.
    """
    ch = _Channels()
    storage = MemoryStorage()
    _seed_archive(storage, "team_a", 1)
    _seed_state(storage, "team_a")
    w = _watcher(storage, ch)
    w.poll()

    w._storage = _R2Unreachable()
    w.poll()
    assert list(ch.issues.values()) == ["[DR] R2_DOWN"]

    # The substrate comes back, but the listing grant is still broken.
    w._storage = _R2Unlistable()
    w.poll()
    assert list(ch.issues.values()) == ["[DR] R2_UNLISTABLE"], (
        "R2_DOWN's own evidence (a probe reaching R2) now holds, so it clears; "
        "the remaining fault is the listing tier's"
    )


def test_watcher_never_clears_the_driver_owned_listing_tier():
    """The watcher may FILE ``R2_UNLISTABLE`` but never CLEAR it (#3147/ADR-011).

    Its own read measures ONE surface; the tier's recovery evidence is the
    driver's whole-pool measurement (head-bucket OK + ``storage_error`` clear +
    ``R2_LIST_OK=1``). A watcher resolve would be a fabricated recovery for a
    pool it never measured, so the leg is not even attempted — the kind is filed
    beside ``R2_DOWN`` and cleared by its owner.
    """
    ch = _Channels()
    w = _watcher(MemoryStorage(), ch)
    w.poll()  # healthy: known-good

    w._alerts.open_incident("R2_UNLISTABLE", "")
    assert any("R2_UNLISTABLE" in t for t in ch.issues.values())

    w.poll()  # healthy again — the watcher's own listing is fine
    assert any("R2_UNLISTABLE" in t for t in ch.issues.values()), (
        "the listing tier is driver-owned: a watcher poll must not clear it"
    )


def test_watcher_without_a_reachability_probe_keeps_the_reachability_tier():
    """No probe ⇒ no evidence ⇒ the PRE-#8422 label. The change can only ever
    relabel a failure it has positive evidence about."""

    class _NoProbe(MemoryStorage):
        head_bucket = None  # a store that predates the protocol method

        def list(self, prefix):
            raise ConnectionError("r2 down")

    ch = _Channels()
    storage = MemoryStorage()
    _seed_archive(storage, "team_a", 1)
    _seed_state(storage, "team_a")
    w = _watcher(storage, ch)
    w.poll()

    w._storage = _NoProbe()
    w.poll()
    assert list(ch.issues.values()) == ["[DR] R2_DOWN"]


def test_watcher_refused_head_is_the_reachability_tier():
    """The boundary the probe cannot cross, pinned so it is not "improved" away.

    A store that REFUSES the bucket-level HEAD is indistinguishable from one that
    does not answer — "no probe reaches the substrate" IS the reachability tier's
    definition — so a refused HEAD must NOT be reclassified as a listing fault.
    """

    class _HeadRefused(MemoryStorage):
        def list(self, prefix):
            raise ConnectionError("AccessDenied: ListObjects on backups/")

        def head_bucket(self):
            raise PermissionError("AccessDenied: HeadBucket")

    ch = _Channels()
    storage = MemoryStorage()
    _seed_archive(storage, "team_a", 1)
    _seed_state(storage, "team_a")
    w = _watcher(storage, ch)
    w.poll()

    w._storage = _HeadRefused()
    w.poll()
    assert list(ch.issues.values()) == ["[DR] R2_DOWN"]


def test_watcher_does_not_probe_the_bucket_on_a_healthy_poll():
    """The probe is a SECOND round trip; a completed read is already reachability
    evidence, so a healthy poll must not pay for it."""

    class _Counted(MemoryStorage):
        head_calls = 0

        def head_bucket(self):
            type(self).head_calls += 1

    ch = _Channels()
    storage = _Counted()
    _seed_archive(storage, "team_a", 1)
    _seed_state(storage, "team_a")
    w = _watcher(storage, ch)
    w.poll()
    w.poll()
    assert _Counted.head_calls == 0


def test_watcher_production_key_parse():
    """The freshness parser must handle real create_backup keys (suffix
    stripped) — regression for review P1-1."""
    ch = _Channels()
    storage = MemoryStorage()
    _seed_archive(storage, "team_a", 1)  # production-shaped key
    _seed_state(storage, "team_a")
    w = _watcher(storage, ch)
    status = w.poll()
    assert status["per_team"]["team_a"] == "ok"  # fresh (1h < 90min)


# ── #2313 Task 4: per-graph freshness + watcher custom-graph surface ───────


def _seed_graph_archive(storage, team: str, gid: str, hours_ago: float) -> None:
    """Seed a per-graph (nested ``default``/custom segment) archive."""
    ts = _ts(hours_ago)
    key = f"{ts.strftime('%Y%m%dT%H%M%S')}{ts.microsecond // 1000:03d}Z_{secrets.token_hex(4)}"
    backup_id = f"{team}/{gid}/{key}"
    manifest = {"backup_id": backup_id, "org_id": team, "graph_id": gid,
                "graph_name": f"g-{gid}", "created_at": ts.isoformat(),
                "node_count": 1, "edge_count": 0, "sha256": "0" * 64}
    storage.upload(f"backups/{backup_id}/manifest.json",
                   json.dumps(manifest).encode())
    storage.upload(f"backups/{backup_id}/dump.enc", b"x")


def _seed_graph_state(storage, team: str, gid: str) -> None:
    storage.upload(
        f"ops/teams/{team}/graphs/{gid}/state.json",
        json.dumps({"node_count": 1, "updated_at": FIXED.isoformat()}).encode(),
    )


def _seed_partial_graph_archive(storage, team: str, gid: str) -> None:
    """A per-graph MID-WRITE prefix: `dump.enc`, no `manifest.json` yet."""
    ts = _ts(0.1)
    key = (f"{ts.strftime('%Y%m%dT%H%M%S')}{ts.microsecond // 1000:03d}Z_"
           f"{secrets.token_hex(4)}")
    storage.upload(f"backups/{team}/{gid}/{key}/dump.enc", b"x")


def test_newest_backup_ts_reads_legacy_flat_and_nested_default():
    """Team freshness = max over pre-#2313 flat dumps and the default graph's
    nested (``default`` segment) dumps; custom nested keys excluded."""
    from tortoise.backup_watcher import _newest_backup_ts
    storage = MemoryStorage()
    _seed_archive(storage, "team_a", 200)         # legacy flat — stale
    _seed_graph_archive(storage, "team_a", "default", 0.5)  # nested default — fresh
    _seed_graph_archive(storage, "team_a", "g_custom", 0.2)  # custom — NOT team-level
    newest = _newest_backup_ts(storage, "team_a")
    assert newest is not None
    age_min = (FIXED - newest).total_seconds() / 60.0
    assert 25 < age_min < 35  # the 0.5h nested default won, not the 200h flat


def test_newest_graph_backup_ts_scoped():
    from tortoise.backup_watcher import _newest_graph_backup_ts
    storage = MemoryStorage()
    _seed_graph_archive(storage, "team_a", "g_a", 200)
    _seed_graph_archive(storage, "team_a", "g_b", 0.5)
    assert _newest_graph_backup_ts(storage, "team_a", "g_a") is not None
    oldest = _newest_graph_backup_ts(storage, "team_a", "g_a")
    newest = _newest_graph_backup_ts(storage, "team_a", "g_b")
    assert newest > oldest  # type: ignore[operator]
    assert _newest_graph_backup_ts(storage, "team_a", "g_none") is None


def test_watcher_custom_graph_stale_opens_incident_with_graph_subject():
    ch = _Channels()
    storage = MemoryStorage()
    # Healthy default baseline (team-level ok) so ONLY the custom graph is
    # the same-kind filer (the AlertStore mock's search_open matches kind
    # only; the real GH search is subject-scoped).
    _seed_archive(storage, "team_a", 0.5)
    _seed_state(storage, "team_a")
    _seed_graph_archive(storage, "team_a", "g_x", 200)  # stale (>90 min)
    _seed_graph_state(storage, "team_a", "g_x")
    w = _watcher(storage, ch, graph_provider=lambda t: ["g_x"])
    status = w.poll()
    assert status["per_graph"]["team_a:g_x"] == "stale"
    # incident subject carries the graph identity (issue + telegram)
    assert any("STALE — team_a:g_x" in t for t in list(ch.issues.values()))
    assert any("team_a:g_x" in t for t in ch.telegram)

    # Fresh custom backup → resolved.
    _seed_graph_archive(storage, "team_a", "g_x", 0.5)
    w.poll()
    assert ch.issues == {}


def test_watcher_custom_never_and_stamp_missing():
    ch = _Channels()
    storage = MemoryStorage()
    _seed_archive(storage, "team_a", 0.5)
    _seed_state(storage, "team_a")
    # g_never: seam graph with no archives → NEVER_BACKED_UP (graph subject)
    w = _watcher(storage, ch, graph_provider=lambda t: ["g_never", "g_stamp"])
    status = w.poll()
    assert status["per_graph"]["team_a:g_never"] == "never"
    assert status["per_graph"]["team_a:g_stamp"] == "never"
    tg = [t for t in ch.telegram]
    assert any("NEVER_BACKED_UP" in t and "team_a:g_never" in t for t in tg)
    assert any("NEVER_BACKED_UP" in t and "team_a:g_stamp" in t for t in tg)
    ch2 = _Channels()
    # g_stamp has archives but no per-graph state → METADATA_LOST
    storage2 = MemoryStorage()
    _seed_archive(storage2, "team_a", 0.5)
    _seed_state(storage2, "team_a")
    _seed_graph_archive(storage2, "team_a", "g_stamp", 0.5)
    w2 = _watcher(storage2, ch2, graph_provider=lambda t: ["g_stamp"])
    status2 = w2.poll()
    assert status2["per_graph"]["team_a:g_stamp"] == "stamp_missing"
    assert any("METADATA_LOST" in t and "team_a:g_stamp" in t for t in ch2.telegram)


def test_watcher_custom_state_without_archives_is_backup_set_missing():
    """#2374 regression: per-graph state that EXISTS with NO archives
    classifies as the backup-set-missing class (archives lost/pruned) — not
    "never" (never backed up is impossible once state exists: state is
    written only after a successful dump). Wrong kind sends triage astray
    after a bulk archive deletion."""
    ch = _Channels()
    storage = MemoryStorage()
    _seed_state(storage, "team_a")
    # g_x: per-graph state present, NO archives on a CONFIRMED scan.
    _seed_graph_state(storage, "team_a", "g_x")
    w = _watcher(storage, ch, graph_provider=lambda t: ["g_x"])
    status = w.poll()
    assert status["per_graph"]["team_a:g_x"] == "backup_set_missing"
    assert any("BACKUP_SET_MISSING" in t and "team_a:g_x" in t
               for t in list(ch.issues.values()))
    # Recovery: a fresh default + custom archive land → ok, incidents resolved.
    _seed_archive(storage, "team_a", 0.5)
    _seed_graph_archive(storage, "team_a", "g_x", 0.5)
    w.poll()
    assert ch.issues == {}


def test_watcher_custom_graph_removal_resolves_incidents():
    ch = _Channels()
    storage = MemoryStorage()
    _seed_archive(storage, "team_a", 0.5)
    _seed_state(storage, "team_a")
    _seed_graph_archive(storage, "team_a", "g_gone", 200)
    _seed_graph_state(storage, "team_a", "g_gone")
    w = _watcher(storage, ch, graph_provider=lambda t: ["g_gone"])
    w.poll()
    assert any("STALE — team_a:g_gone" in t for t in list(ch.issues.values()))
    # graph deleted from the control plane → provider drops it → resolved
    w._graphs_for = lambda t: []
    w.poll()
    assert ch.issues == {}




def test_per_graph_newest_none_mid_write_never_opens_stale():
    """#9937 per-graph twin: a CONFIRMED listing that finds no graph manifest is
    an absence, not an age — a mid-write archive (`dump.enc` uploaded before
    `manifest.json`, #5062) must never file STALE."""
    ch = _Channels()
    storage = MemoryStorage()
    _seed_archive(storage, "team_a", 0.5)
    _seed_state(storage, "team_a")
    _seed_partial_graph_archive(storage, "team_a", "g_mid_nostate")
    _seed_partial_graph_archive(storage, "team_a", "g_mid_state")
    _seed_graph_state(storage, "team_a", "g_mid_state")
    w = _watcher(
        storage, ch,
        graph_provider=lambda t: ["g_mid_nostate", "g_mid_state"])
    status = w.poll()
    assert status["per_graph"]["team_a:g_mid_nostate"] == "never"
    assert status["per_graph"]["team_a:g_mid_state"] == "backup_set_missing"
    assert not any("STALE" in t for t in ch.issues.values()), ch.issues


def test_a_degraded_poll_files_no_new_stale_for_an_unmeasured_graph():
    """#9937 per-graph residual: on a degraded poll a cache-miss graph reads
    `stale` (never fabricate NEVER_BACKED_UP off a blind surface), but opening
    KIND_STALE off that unmeasured label files a NEW issue per graph per R2
    blip. The outage's own kind still files; nothing is silenced."""
    ch = _Channels()
    storage = MemoryStorage()
    _seed_archive(storage, "team_a", 0.5)
    _seed_state(storage, "team_a")
    _seed_graph_archive(storage, "team_a", "g_known", 0.5)
    _seed_graph_state(storage, "team_a", "g_known")
    w = _watcher(storage, ch, graph_provider=lambda t: ["g_known"])
    status = w.poll()
    assert status["per_graph"]["team_a:g_known"] == "ok"
    assert not ch.issues, ch.issues

    w._storage = _R2Unreachable()
    w._graphs_for = lambda t: ["g_known", "g_miss"]
    status = w.poll()
    assert status["per_graph"]["team_a:g_known"] == "ok"
    assert status["per_graph"]["team_a:g_miss"] == "stale"
    assert not any("STALE" in t for t in ch.issues.values()), ch.issues
    assert list(ch.issues.values()) == ["[DR] R2_DOWN"], ch.issues


def test_a_never_graph_does_not_flap_reopen_through_a_degraded_poll():
    """#9937 item (d): a `never` graph passes through the degraded cache-miss
    `stale` label and back to `never`. The SAME NEVER_BACKED_UP issue must stay
    open and no STALE may be filed at any step."""
    ch = _Channels()
    storage = MemoryStorage()
    _seed_archive(storage, "team_a", 0.5)
    _seed_state(storage, "team_a")
    w = _watcher(storage, ch, graph_provider=lambda t: ["g_new"])
    first = w.poll()
    assert first["per_graph"]["team_a:g_new"] == "never"
    never_ids = [n for n, t in ch.issues.items()
                 if "NEVER_BACKED_UP — team_a:g_new" in t]
    assert len(never_ids) == 1, ch.issues

    w._storage = _R2Unreachable()
    degraded = w.poll()
    assert degraded["per_graph"]["team_a:g_new"] == "stale"
    assert not any("STALE" in t for t in ch.issues.values()), ch.issues
    assert never_ids[0] in ch.issues

    w._storage = storage
    recovered = w.poll()
    assert recovered["per_graph"]["team_a:g_new"] == "never"
    assert [n for n, t in ch.issues.items()
            if "NEVER_BACKED_UP — team_a:g_new" in t] == never_ids
    assert not any("STALE" in t for t in ch.issues.values()), ch.issues


def test_a_measured_stale_graph_files_STALE_with_its_measured_age():
    """The counterpart to the gate: a genuinely old measured graph manifest
    still opens KIND_STALE and its body carries the measurement that justified
    it (graph-scoped wording, no org class-change closers)."""
    ch = _Channels()
    storage = MemoryStorage()
    _seed_archive(storage, "team_a", 0.5)
    _seed_state(storage, "team_a")
    _seed_graph_archive(storage, "team_a", "g_x", 200)   # 12000m old
    _seed_graph_state(storage, "team_a", "g_x")
    w = _watcher(storage, ch, graph_provider=lambda t: ["g_x"])
    status = w.poll()
    assert status["per_graph"]["team_a:g_x"] == "stale"
    stale = [(n, t) for n, t in ch.issues.items() if "STALE" in t]
    assert len(stale) == 1, ch.issues
    n, title = stale[0]
    assert title == "[DR] STALE — team_a:g_x"
    detail = json.loads(ch.bodies[n].split("```")[1])
    assert detail["subject"] == "team_a:g_x"
    assert detail["age_min"] == 12000, detail
    assert detail["stale_threshold_min"] == 90, detail
    assert detail["newest_default_archive"], detail
    assert "CONFIRMED listing found this graph's newest archive" in detail["measurement"]
    assert "a backup manifest for this graph is MEASURED no older than" in detail["closes_when"]
    assert "universe-shrink: the subject is gone" in detail["closes_when"]
    assert "the org's class changes" not in detail["closes_when"]


def test_a_degraded_poll_after_a_fresh_graph_reading_files_the_upper_bound():
    """The `or` in the per-graph open gate: a degraded poll with a CACHED
    reading is still a measured age (upper bound), so it files — gating on
    `graph_confirmed` alone would hide a graph that aged past the threshold
    during an outage."""
    ch = _Channels()
    storage = MemoryStorage()
    _seed_archive(storage, "team_a", 0.5)
    _seed_state(storage, "team_a")
    _seed_graph_archive(storage, "team_a", "g_x", 1)    # 60m at FIXED → ok
    _seed_graph_state(storage, "team_a", "g_x")
    w = _watcher(storage, ch, graph_provider=lambda t: ["g_x"])
    assert w.poll()["per_graph"]["team_a:g_x"] == "ok"
    assert not ch.issues, ch.issues

    w._now = lambda: FIXED + timedelta(hours=2)          # cached reading now 180m
    w._storage = _R2Unreachable()
    status = w.poll()
    assert status["per_graph"]["team_a:g_x"] == "stale"
    stale = [(n, t) for n, t in ch.issues.items()
             if t == "[DR] STALE — team_a:g_x"]
    assert len(stale) == 1, ch.issues
    detail = json.loads(ch.bodies[stale[0][0]].split("```")[1])
    assert detail["age_min"] == 180, detail
    assert detail["age_is_upper_bound"] is True, detail
    assert "did NOT answer" in detail["measurement"], detail


def test_watcher_degraded_never_fabrication_for_new_custom_graph():
    """F1 regression (#2313 Task 4): NEVER_BACKED_UP requires a confirmed
    listing. On a degraded poll (R2 down), a custom graph never seen in a
    confirmed scan must NOT be classified never — stale at worst."""
    ch = _Channels()
    storage = MemoryStorage()
    _seed_archive(storage, "team_a", 0.5)
    _seed_state(storage, "team_a")
    _seed_graph_archive(storage, "team_a", "g_old", 0.5)
    _seed_graph_state(storage, "team_a", "g_old")
    w = _watcher(storage, ch, graph_provider=lambda t: ["g_old"])
    s1 = w.poll()
    assert s1["per_graph"]["team_a:g_old"] == "ok"  # healthy baseline

    # R2 dies; a NEW custom graph joins the seam surface mid-outage.
    w._storage = _R2Unreachable()
    w._graphs_for = lambda t: ["g_old", "g_new"]
    s2 = w.poll()
    # g_old from the cache stays ok; g_new (unconfirmed) is stale, never NEVER.
    assert s2["per_graph"]["team_a:g_old"] == "ok"
    assert s2["per_graph"]["team_a:g_new"] == "stale"
    assert not any("NEVER_BACKED_UP" in t and "team_a:g_new" in t
                   for t in ch.telegram)

    # R2 recovers; the scan is now a CONFIRMED listing — g_new has no archives
    # → never is legitimate again.
    w._storage = MemoryStorage()
    w._storage._objects = dict(storage._objects)
    s3 = w.poll()
    assert s3["per_graph"]["team_a:g_new"] == "never"
    assert any("NEVER_BACKED_UP" in t and "team_a:g_new" in t
               for t in ch.telegram)


def _seed_default_state_with_name(storage, team, name):
    storage.upload(
        f"ops/teams/{team}/graphs/default/state.json",
        json.dumps({"node_count": 1, "graph_name": name,
                    "updated_at": FIXED.isoformat()}).encode(),
    )


def test_watcher_shrink_does_not_resolve_on_unconfirmed_surface():
    """FIX-C regression: a failed control-plane read (provider None) must
    never resolve real custom-graph incidents — the mirror of NEVER requiring
    a confirmed listing (a CP blip at sweep time is when customs age)."""
    ch = _Channels()
    storage = MemoryStorage()
    _seed_archive(storage, "team_a", 0.5)
    _seed_state(storage, "team_a")
    _seed_graph_archive(storage, "team_a", "g_x", 200)  # stale
    _seed_graph_state(storage, "team_a", "g_x")
    w = _watcher(storage, ch, graph_provider=lambda t: ["g_x"])
    w.poll()
    assert any("STALE — team_a:g_x" in t for t in list(ch.issues.values()))

    # CP blip → provider returns None (unconfirmed). Issue must SURVIVE and
    # the poll must NOT crash — the team-level surface keeps evaluating
    # (per_team present, no poll_error, per_graph empty not fabricated).
    w._graphs_for = lambda t: None
    s2 = w.poll()
    assert not s2.get("poll_error"), s2
    assert s2.get("per_team", {}) is not None
    assert s2.get("per_graph") == {}
    assert any("STALE — team_a:g_x" in t for t in list(ch.issues.values())), \
        "an unconfirmed surface must not resolve real incidents"

    # Genuine deletion → provider returns [] (confirmed empty) → resolved.
    w._graphs_for = lambda t: []
    w.poll()
    assert not any("STALE — team_a:g_x" in t for t in list(ch.issues.values()))


def test_watcher_legacy_custom_flat_does_not_gate_team_freshness():
    """FIX-F regression: a pre-#2313 C5-era flat on-demand dump of a CUSTOM
    graph (flat key, custom namespace as graph_name) is NOT the default — it
    must not keep team freshness green while the default is stale."""
    storage = MemoryStorage()
    # default per-graph state names the default graph
    _seed_default_state_with_name(storage, "team_a", "org_team_a")
    # stale DEFAULT flat dump
    _seed_archive(storage, "team_a", 200)
    # FRESH pre-#2313 custom-era flat dump (custom namespace as graph_name)
    ts = _ts(0.2)
    key = f"{ts.strftime('%Y%m%dT%H%M%S')}{ts.microsecond // 1000:03d}Z_{secrets.token_hex(4)}"
    backup_id = f"team_a/{key}"
    m = {"backup_id": backup_id, "org_id": "team_a",
         "graph_name": "team_team_a_g_custom",  # a custom namespace
         "created_at": ts.isoformat(), "node_count": 1, "edge_count": 0,
         "sha256": "0" * 64}
    storage.upload(f"backups/{backup_id}/manifest.json",
                   json.dumps(m).encode())
    storage.upload(f"backups/{backup_id}/dump.enc", b"x")
    from tortoise.backup_watcher import _newest_backup_ts
    newest = _newest_backup_ts(storage, "team_a")
    # the DEFAULT's stale flat dump (200h old = 12000 min) governs — the
    # fresh custom-era flat (0.2h) must NOT mask it
    assert newest is not None
    age_min = (FIXED - newest).total_seconds() / 60.0
    assert age_min > 10000, f"custom-era flat masked default staleness ({age_min})"
    assert age_min > 5000


# ── #3658: eligibility gate on the per-org NEVER_BACKED_UP census ─────────

def test_status_not_eligible_is_not_never():
    """An org the sweep does not target is ``not_eligible`` — NOT ``never``.

    The sweep only archives eligible orgs (tier != 'free' AND
    backup_enabled); keying the watch census on every org made ``never``
    guaranteed by construction for the non-eligible tail, flooding
    NEVER_BACKED_UP and hiding a genuine eligible-and-never-backed-up org
    behind the identical signal.
    """
    s = _status(orgs=["team_pro", "team_free"], eligible_orgs={"team_pro"})
    assert s["per_team"]["team_free"] == "not_eligible"
    # The eligible org with no archive is still the REAL gap.
    assert s["per_team"]["team_pro"] == "never"


def test_status_no_eligibility_set_is_pre_3658_parity():
    """``eligible_orgs=None`` (no provider / legacy all-org sweep) keeps the
    pre-#3658 classification: every census org is a target, so an archive-less
    one is ``never`` (not ``not_eligible``)."""
    s = _status(orgs=["team_free"])
    assert s["per_team"]["team_free"] == "never"


def test_status_not_eligible_is_not_backup_set_missing():
    """No archive is OWED to a non-eligible org, so state-without-archives is
    not a missing backup set either."""
    s = _status(state_orgs=["team_free", "team_pro"], r2_orgs=[],
                eligible_orgs={"team_pro"})
    assert s["backup_set_missing"] == ["team_pro"]


def test_watcher_not_eligible_org_opens_no_incident():
    """A non-eligible org opens nothing.

    The census carries a healthy ELIGIBLE org beside the non-eligible one: an
    eligibility set must name at least one org we actually watch to count as
    evidence (the credibility rule — see `_eligible_set`), so a set naming
    only unknown orgs is UNCONFIRMED, not a way to build this fixture."""
    ch = _Channels()
    storage = MemoryStorage()
    _seed_archive(storage, "team_pro", 0.5)
    _seed_state(storage, "team_pro")
    w = _watcher(storage, ch, orgs=("team_free", "team_pro"),
                 eligible_provider=lambda: ["team_pro"])
    status = w.poll()
    assert status["per_team"]["team_free"] == "not_eligible"
    assert status["per_team"]["team_pro"] == "ok"
    assert ch.issues == {}
    assert ch.telegram == []


def test_watcher_eligible_never_still_fires():
    """The gate must not SILENCE a real gap: an eligible org with no archive
    still files NEVER_BACKED_UP."""
    ch = _Channels()
    w = _watcher(MemoryStorage(), ch, orgs=("team_pro",),
                 eligible_provider=lambda: ["team_pro"])
    status = w.poll()
    assert status["per_team"]["team_pro"] == "never"
    assert list(ch.issues.values()) == ["[DR] NEVER_BACKED_UP — team_pro"]


def test_watcher_org_downgraded_to_free_resolves_never_incident():
    """An org that STOPS being eligible (downgraded to free) resolves a
    NEVER_BACKED_UP opened while it was eligible — no stale incident left
    behind by the gate."""
    ch = _Channels()
    storage = MemoryStorage()
    # The anchor org is IN THE CENSUS and healthy: an eligibility set must name
    # at least one org we actually watch (the credibility rule), so a set that
    # is a subset of nothing real is UNCONFIRMED rather than a downgrade.
    _seed_archive(storage, "team_anchor", 0.5)
    _seed_state(storage, "team_anchor")
    # The set must stay NON-EMPTY on the downgrade: an EMPTY eligibility result
    # is UNCONFIRMED too (#3658 review) and turns the gate OFF — which would
    # read team_a as `never` again rather than as a downgrade.
    eligible = {"team_a", "team_anchor"}
    w = _watcher(storage, ch, orgs=("team_a", "team_anchor"),
                 eligible_provider=lambda: sorted(eligible))
    w.poll()
    assert list(ch.issues.values()) == ["[DR] NEVER_BACKED_UP — team_a"]
    eligible.discard("team_a")  # downgraded to free → no longer a sweep target
    status = w.poll()
    assert status["per_team"]["team_a"] == "not_eligible"
    assert ch.issues == {}


def test_watcher_eligibility_read_failure_is_gate_off():
    """A FIRST-CONTACT eligibility read failure fails OPEN toward alerting —
    with no confirmed set, it must never silence a genuine NEVER_BACKED_UP."""
    def _boom():
        raise RuntimeError("control plane down")

    ch = _Channels()
    w = _watcher(MemoryStorage(), ch, orgs=("team_a",),
                 eligible_provider=_boom)
    status = w.poll()
    assert status["per_team"]["team_a"] == "never"
    assert list(ch.issues.values()) == ["[DR] NEVER_BACKED_UP — team_a"]


def test_watcher_eligibility_blip_uses_last_known_good():
    """#3658 review: a TRANSIENT eligibility-read failure must not re-open the
    whole non-eligible census (nor resolve real incidents) — it evaluates from
    the last CONFIRMED set, like a degraded R2 poll."""
    ch = _Channels()
    state = {"fail": False}

    def _prov():
        if state["fail"]:
            raise RuntimeError("control-plane blip")
        return ["team_pro"]

    w = _watcher(MemoryStorage(), ch, orgs=("team_free", "team_pro"),
                 eligible_provider=_prov)
    status = w.poll()
    assert status["per_team"]["team_free"] == "not_eligible"
    assert status["per_team"]["team_pro"] == "never"
    assert list(ch.issues.values()) == ["[DR] NEVER_BACKED_UP — team_pro"]
    # The eligibility read blips: the last-known set still gates team_free.
    state["fail"] = True
    status2 = w.poll()
    assert status2["per_team"]["team_free"] == "not_eligible"
    assert list(ch.issues.values()) == ["[DR] NEVER_BACKED_UP — team_pro"]


def test_watcher_non_iterable_eligibility_does_not_kill_the_poll():
    """#3658 review: a provider returning a non-iterable degrades to gate-off
    WITHOUT killing the poll (no poll_error, heartbeat still written) — a bad
    gate value must not manufacture WATCHER_DOWN."""
    ch = _Channels()
    storage = MemoryStorage()
    w = _watcher(storage, ch, orgs=("team_a",), eligible_provider=lambda: 3)
    status = w.poll()
    assert "poll_error" not in status
    assert status["per_team"]["team_a"] == "never"
    # A first-contact failure is ALSO reported as degraded (#3658 review):
    # otherwise an operator cannot tell "no provider wired" from "the
    # eligibility read is failing", and the latter is the one needing action.
    assert status["eligible_degraded"] is True
    assert any("NEVER_BACKED_UP" in t for t in ch.issues.values())
    assert HEARTBEAT_KEY in storage.list("ops/")


def test_watcher_empty_eligibility_is_unconfirmed_not_a_silent_census():
    """#3658 review (P1). An EMPTY eligibility result is indistinguishable from
    a read that answered with nothing, and treating it as CONFIRMED puts every
    census org in ``not_eligible`` and resolves the whole DR surface — total
    alerting silence, the one outcome the gate promises never to produce. It
    must degrade like any other unconfirmed read."""
    ch = _Channels()
    w = _watcher(MemoryStorage(), ch, orgs=("team_a",), eligible_provider=lambda: [])
    status = w.poll()
    assert status["per_team"]["team_a"] == "never"  # gate OFF, not not_eligible
    assert list(ch.issues.values()) == ["[DR] NEVER_BACKED_UP — team_a"]
    assert status["eligible_degraded"] is True  # unconfirmed, and SAID so
    assert w._known_eligible is None  # no poisoned EMPTY cache


def test_watcher_empty_eligibility_does_not_poison_the_confirmed_set():
    """The empty result must not overwrite the last CONFIRMED set: otherwise a
    later read failure keeps gating on the empty set and keeps resolving — the
    "self-heals on the next complete poll" claim would not hold."""
    ch = _Channels()
    mode = {"v": "ok"}

    def _prov():
        if mode["v"] == "boom":
            raise RuntimeError("control-plane blip")
        return [] if mode["v"] == "empty" else ["team_pro"]

    w = _watcher(MemoryStorage(), ch, orgs=("team_free", "team_pro"),
                 eligible_provider=_prov)
    s1 = w.poll()
    assert s1["per_team"]["team_free"] == "not_eligible"
    assert s1["eligible_degraded"] is False

    mode["v"] = "empty"
    s2 = w.poll()
    assert s2["per_team"]["team_free"] == "not_eligible"  # last-known still gates
    assert s2["eligible_degraded"] is True
    assert w._known_eligible == {"team_pro"}  # NOT emptied

    mode["v"] = "boom"
    s3 = w.poll()
    assert s3["per_team"]["team_free"] == "not_eligible"  # still not poisoned
    assert s3["eligible_degraded"] is True


def test_watcher_degraded_poll_does_not_open_backup_set_missing():
    """#3658 review (P2). BACKUP_SET_MISSING asserts an ABSENCE ("state exists,
    no archive"), so it needs a confirmed archive read for the same reason the
    resolves do: on a degraded poll ``compute_status`` substitutes the CENSUS
    for the archive surface, so an org whose archives are intact but which is
    absent from the live census would be paged as a data-loss condition."""
    ch = _Channels()
    storage = MemoryStorage()
    _seed_archive(storage, "team_a", 0.5)
    _seed_state(storage, "team_a")
    w = _watcher(storage, ch, orgs=("team_a",))
    w.poll()
    assert ch.issues == {}  # healthy and fresh — nothing to page

    w._storage = _R2Unreachable()
    w._orgs = lambda: []  # census empties on the SAME degraded poll
    status = w.poll()
    # The inference IS made (state present, archive surface unreadable)...
    assert status["backup_set_missing"] == ["team_a"]
    # ...but an ABSENCE we could not measure must not be paged.
    assert not any("BACKUP_SET_MISSING" in t for t in ch.issues.values())


def test_watcher_census_shrink_does_not_falsely_resolve_backup_set_missing():
    """#3658 review (cycle 3). BACKUP_SET_MISSING is state/archive-derived, not
    census-derived: a state-only org that leaves the census is STILL listed in
    `backup_set_missing`, so resolving it on the universe-shrink was immediately
    undone by the BSM open later in the SAME poll — a false "✅ DR resolved"
    push plus a fresh episode for a live condition."""
    ch = _Channels()
    storage = MemoryStorage()
    _seed_state(storage, "team_x")  # state present, no archive, not in census
    w = _watcher(storage, ch, orgs=("team_x",))
    w.poll()
    assert sorted(ch.issues.values()) == [
        "[DR] BACKUP_SET_MISSING — team_x", "[DR] NEVER_BACKED_UP — team_x"]

    w._orgs = lambda: []  # the census shrinks; state + no archive both remain
    w.poll()
    # A live data-loss condition must not be announced as resolved...
    assert not any("resolved" in t.lower() and "BACKUP_SET_MISSING" in t
                   for t in ch.telegram)
    # ...and must not be re-filed as a new episode either.
    assert list(ch.issues.values()) == ["[DR] BACKUP_SET_MISSING — team_x"]


def test_a_state_only_org_that_leaves_the_ELIGIBLE_set_closes_its_backup_set_missing():
    """The census qualifier on BACKUP_SET_MISSING has ONE exception, and it is
    measured here rather than assumed (#9938 review round 5).

    `compute_status`'s state-only loop is eligibility-gated, so an arm-(i) org
    that leaves the census **and** the eligible set drops out of
    `backup_set_missing` entirely (no `per_team` key is computed for it at all),
    and the cross-poll diff resolves the incident. That is the arm the runbook
    and the payload must name as the one census-adjacent closer that fires —
    while `test_watcher_census_shrink_does_not_falsely_resolve_backup_set_missing`
    pins the mirror case (eligible, so it is re-listed and nothing closes).

    The close is pinned on the cross-poll DIFF, not on the `not_eligible`
    branch: an org outside the census has no `per_team` key, so that branch
    never sees it.
    """
    ch = _Channels()
    storage = MemoryStorage()
    _seed_state(storage, "team_x")          # state, no prefix → arm (i)
    _seed_archive(storage, "team_y", 0.5)   # a real org keeps the read credible
    _seed_state(storage, "team_y")
    w = _watcher(storage, ch, orgs=("team_x", "team_y"),
                 eligible_provider=lambda: ["team_x", "team_y"])
    w.poll()
    assert any("BACKUP_SET_MISSING — team_x" in t for t in ch.issues.values()), ch.issues

    # offboarded: out of the census AND out of the eligible set, state lingering
    w._orgs = lambda: ["team_y"]
    w._eligible = lambda: ["team_y"]
    w.poll()
    assert not any("BACKUP_SET_MISSING" in t for t in ch.issues.values()), ch.issues
    assert any("resolved" in m.lower() and "BACKUP_SET_MISSING" in m
               for m in ch.telegram), ch.telegram


def test_watcher_blank_eligibility_ids_are_unconfirmed_too():
    """#3658 review (cycle 3). A guard that rejects only a ZERO-LENGTH result is
    bypassed one element away: `[""]` (or a whitespace-only id) is non-empty,
    matches no census org, and would put every org in `not_eligible` — the same
    total silence, and reported as a confirmed healthy read."""
    ch = _Channels()
    w = _watcher(MemoryStorage(), ch, orgs=("team_a", "team_b"),
                 eligible_provider=lambda: [""])
    status = w.poll()
    assert status["per_team"] == {"team_a": "never", "team_b": "never"}
    assert sorted(ch.issues.values()) == [
        "[DR] NEVER_BACKED_UP — team_a", "[DR] NEVER_BACKED_UP — team_b"]
    assert status["eligible_degraded"] is True
    assert w._known_eligible is None

    # A whitespace-only id is the same shape (and passes the shipped
    # provider's `if r.get("id")` truthiness filter).
    ch2 = _Channels()
    w2 = _watcher(MemoryStorage(), ch2, orgs=("team_a",),
                  eligible_provider=lambda: ["   "])
    assert w2.poll()["per_team"]["team_a"] == "never"
    assert w2._known_eligible is None


def test_watcher_mapping_eligibility_is_rejected_as_unconfirmed(caplog):
    """#3658 review (cycles 4/6/9). A Mapping and its VIEWS are iterable — they
    yield KEYS — so accepting one reads `{"team_a": True}` as the eligible set
    `{"team_a"}`: an id set manufactured from a mapping's keys rather than a
    declaration of which orgs are eligible. (`dict.keys()` is a MappingView,
    NOT a Mapping, so a Mapping-only clause does not cover it.)

    Both must be rejected EXPLICITLY, not merely by the credibility rule: keyed
    by REAL census ids (as here) they would otherwise pass credibility. So this
    asserts the rejection is the explicit one, by its logged reason.
    """
    import logging as _logging

    for bad in ({"team_a": True}, {"team_a": True}.keys()):
        ch = _Channels()
        w = _watcher(MemoryStorage(), ch, orgs=("team_a",),
                     eligible_provider=lambda b=bad: b)
        with caplog.at_level(_logging.WARNING):
            status = w.poll()
        assert status["per_team"]["team_a"] == "never", bad  # OFF, not not_eligible
        assert status["eligible_degraded"] is True, bad
        assert w._known_eligible is None, bad
        assert "not a str id set" in caplog.text, bad
        assert "dict" in caplog.text, bad


def test_watcher_census_reference_is_what_the_classifier_sees():
    """#3658 review (cycle 9). The credential reference is derived from the
    MATERIALISED census the classifier uses, so the two cannot disagree. A
    stringified reference credentialed an eligibility read while every RAW id
    still read `not_eligible` — the whole census silenced while reported
    healthy. And re-iterating `raw_orgs` after materialising it left the
    reference EMPTY for a one-shot iterator census, permanently rejecting every
    later correct read."""
    ch = _Channels()
    w = _watcher(MemoryStorage(), ch, orgs=(123,),  # a NON-str census id
                 eligible_provider=lambda: ["123"])
    status = w.poll()
    assert status["per_team"][123] == "never"  # gate OFF — never silenced
    assert status["eligible_degraded"] is True
    assert w._known_eligible is None

    # A one-shot iterator census must still populate the reference (and so
    # ACCEPT a correct eligibility read).
    ch2 = _Channels()
    w2 = _watcher(MemoryStorage(), ch2, orgs=("team_a",))
    w2._orgs = lambda: (o for o in ["team_a"])
    w2._eligible = lambda: ["team_a"]
    w2.poll()
    assert w2._last_confirmed_census == {"team_a"}
    assert w2._known_eligible == {"team_a"}


def test_watcher_r2_only_id_cannot_make_eligibility_credible():
    """#3658 review (cycle 6). The credibility reference is the CENSUS, not
    `census ∪ r2_orgs`: a `backups/<id>/` prefix outlives a departed or foreign
    org until lifecycle purge, so an R2-only id must NOT be able to make an
    otherwise-foreign eligibility read look healthy — that would put the whole
    census in `not_eligible` and page nothing for a genuine never-backed-up
    org."""
    ch = _Channels()
    storage = MemoryStorage()
    _seed_archive(storage, "team_ghost", 0.5)  # an R2 prefix, NOT in the census
    _seed_state(storage, "team_ghost")
    w = _watcher(storage, ch, orgs=("team_a",),
                 eligible_provider=lambda: ["team_ghost"])
    status = w.poll()
    assert status["eligible_degraded"] is True
    assert status["per_team"]["team_a"] == "never"  # the REAL gap still pages
    assert any("NEVER_BACKED_UP — team_a" in t for t in ch.issues.values())
    assert w._known_eligible is None


def test_watcher_unconfirmed_census_does_not_credential_a_foreign_read():
    """#3658 review (cycle 8). The credibility reference must be the last
    CONFIRMED PURE CENSUS — not `per_team` (`census ∪ r2_orgs`). On an
    unconfirmed census the fallback `orgs` IS that union, so reusing it lets an
    R2-only id (a departed org whose prefix outlives it) credential a foreign
    eligibility read: the real census goes `not_eligible`, its incident is
    closed with a false "resolved" push, AND `_known_eligible` is poisoned —
    and that never clears by itself, so the silence is permanent."""
    ch = _Channels()
    storage = MemoryStorage()
    _seed_archive(storage, "team_ghost", 0.5)  # an R2 prefix, never in census
    _seed_state(storage, "team_ghost")
    w = _watcher(storage, ch, orgs=("team_a",),
                 eligible_provider=lambda: ["team_ghost"])
    w.poll()
    assert any("NEVER_BACKED_UP — team_a" in t for t in ch.issues.values())
    assert w._known_eligible is None

    w._orgs = lambda: None  # census read UNCONFIRMED this poll
    status = w.poll()
    assert status["eligible_degraded"] is True
    assert status["per_team"]["team_a"] == "never"  # NOT `not_eligible`
    assert w._known_eligible is None  # and no poisoning to carry forward
    assert any("NEVER_BACKED_UP — team_a" in t for t in ch.issues.values())

    w._orgs = lambda: ["team_a"]  # census back: the gap must still be a gap
    assert w.poll()["per_team"]["team_a"] == "never"


def test_watcher_org_departing_across_grace_still_closes_post_grace():
    """#3658 review (cycle 10 — restores HEAD parity). The shrink reference must
    be re-baselined OUTSIDE the grace/unknown gate. Inside it, a process that
    BOOTS into grace (grace restarts on every boot) never baselines it, so an
    org that leaves the census right at the grace boundary can never be shrunk
    out — its PERSISTED incidents strand open forever."""
    ch = _Channels()
    storage = MemoryStorage()
    shared = AlertStore(
        storage, file_issue=ch.file_issue, close_issue=ch.close_issue,
        search_open=ch.search_open, push_telegram=ch.push_telegram,
        repo="daniel-ospina/tortoise", assignee="u", now=lambda: FIXED,
    )

    def _proc(grace: int, orgs: list[str]) -> BackupWatcher:
        return BackupWatcher(
            storage, shared, org_provider=lambda: list(orgs),
            state_reader=lambda t: {}, driver_heartbeat_reader=lambda: {},
            stale_threshold_min=90, driver_down_threshold_min=240,
            grace_min=grace, now=lambda: FIXED,
        )

    _proc(0, ["team_a", "team_b"]).poll()  # before the restart: opens both
    assert sorted(ch.issues.values()) == [
        "[DR] NEVER_BACKED_UP — team_a", "[DR] NEVER_BACKED_UP — team_b"]

    w = _proc(120, ["team_a", "team_b"])  # a NEW process that BOOTS INTO GRACE
    w.poll()
    assert w._last_confirmed_per_team == {"team_a", "team_b"}, \
        "the shrink reference must be baselined while in grace"

    w._grace_min = 0  # grace expires...
    w._orgs = lambda: ["team_b"]  # ...and team_a leaves the census at the boundary
    w.poll()
    assert list(ch.issues.values()) == ["[DR] NEVER_BACKED_UP — team_b"], \
        "a departure at the grace boundary must still close"


def test_watcher_census_turnover_with_a_stale_cached_set_fails_open():
    """#3658 review (cycle 10). A CACHED eligibility set must also stay credible
    against the CURRENT census: after a census turnover it names none of the
    orgs we now watch, and returning it as the gate would put every one of them
    in `not_eligible` — the total-silence class the credibility check exists to
    close. It must fail OPEN (gate off ⇒ over-alerting) instead."""
    ch = _Channels()
    state = {"fail": False}

    def _prov():
        if state["fail"]:
            raise RuntimeError("control-plane blip")
        return ["team_a"]

    w = _watcher(MemoryStorage(), ch, orgs=("team_a",), eligible_provider=_prov)
    w.poll()
    assert w._known_eligible == {"team_a"}

    state["fail"] = True  # the read now fails...
    w._orgs = lambda: ["team_b"]  # ...and the census has turned over
    status = w.poll()
    assert status["per_team"]["team_b"] == "never", \
        "a cached set disjoint from the current census must not silence it"
    assert status["eligible_degraded"] is True


def test_watcher_padded_or_foreign_eligibility_ids_are_unconfirmed():
    """#3658 review (cycles 4-5). An id set that names NO org we actually watch
    is not usable evidence — whether the ids are padded, foreign, or the
    characters a string iterates into. Accepting any of them as CONFIRMED would
    put the whole census in `not_eligible` and resolve the entire DR surface:
    total alerting silence. Each must instead degrade to the gate being OFF
    (fail open toward ALERTING), so the real NEVER_BACKED_UP still fires."""
    for bad in ([" team_a "], ["team_other"], list("team_a"), set("team_a"),
                iter("team_a")):
        ch = _Channels()
        w = _watcher(MemoryStorage(), ch, orgs=("team_a",),
                     eligible_provider=lambda b=bad: b)
        status = w.poll()
        assert status["eligible_degraded"] is True, bad
        assert status["per_team"]["team_a"] == "never", bad
        assert w._known_eligible is None, bad
        assert list(ch.issues.values()) == ["[DR] NEVER_BACKED_UP — team_a"], bad


def test_watcher_bare_string_eligibility_does_not_poison_the_census():
    """#3658 review: a bare str is iterable — without a shape guard,
    ``set("team_a")`` becomes ``{'t','e','a','m','_'}``, every org reads
    ``not_eligible`` and the WHOLE census is silenced (the masking #3658
    removes). It must degrade like any other unconfirmed read."""
    ch = _Channels()
    w = _watcher(MemoryStorage(), ch, orgs=("team_a", "team_b"),
                 eligible_provider=lambda: "team_a")
    status = w.poll()
    assert status["per_team"] == {"team_a": "never", "team_b": "never"}
    assert sorted(ch.issues.values()) == [
        "[DR] NEVER_BACKED_UP — team_a", "[DR] NEVER_BACKED_UP — team_b"]
    assert w._known_eligible is None  # the cache was never poisoned


def test_watcher_eligibility_degraded_is_reported():
    """#3658 review: evaluating from the stale last-known set must be
    OBSERVABLE (status + heartbeat) so it is not mistaken for confirmed."""
    ch = _Channels()
    storage = MemoryStorage()
    state = {"fail": False}

    def _prov():
        if state["fail"]:
            raise RuntimeError("control-plane blip")
        return ["team_pro"]

    w = _watcher(storage, ch, orgs=("team_free", "team_pro"),
                 eligible_provider=_prov)
    s1 = w.poll()
    assert s1["eligible_degraded"] is False
    assert json.loads(storage.download(HEARTBEAT_KEY))["eligible_degraded"] is False
    state["fail"] = True
    s2 = w.poll()
    assert s2["eligible_degraded"] is True
    assert s2["per_team"]["team_free"] == "not_eligible"  # last-known still gates
    assert json.loads(storage.download(HEARTBEAT_KEY))["eligible_degraded"] is True


def test_watcher_cp_flicker_on_build_call_does_not_resolve():
    """#3658 review: a graph provider that answers the scan call and returns None on
    the build (confirmation) call must NOT let the graph's incident be resolved by
    universe-shrink off an unconfirmed surface (fabricated recovery).

    Merged (#3031 cycle-2 P1 + #3405 review P2): ``per_graph`` is built from the
    ONE cached scan enumeration, so the graph STAYS on the surface; the build
    loop's confirmation read gates the shrink DECISION, and its ``None`` clears
    ``graph_surface_confirmed``. The safety property is main's; the mechanism is
    the cache for the surface plus the confirmation read for the shrink.
    """
    ch = _Channels()
    storage = MemoryStorage()
    _seed_archive(storage, "team_a", 0.5)
    _seed_state(storage, "team_a")
    _seed_graph_archive(storage, "team_a", "g_x", 200)  # stale custom graph
    _seed_graph_state(storage, "team_a", "g_x")
    w = _watcher(storage, ch, graph_provider=lambda t: ["g_x"])
    w.poll()
    assert any("STALE — team_a:g_x" in t for t in ch.issues.values())
    calls = {"n": 0}

    def _flicker(t):
        calls["n"] += 1
        return ["g_x"] if calls["n"] == 1 else None  # scan ok, confirmation unconfirmed

    w._graphs_for = _flicker
    status = w.poll()
    assert calls["n"] == 2, (
        "one cached scan read supplies per_graph; a second confirmation read "
        "gates the shrink decision (#3405 review P2)"
    )
    # The graph stays on the surface (cached list) → the shrink cannot resolve it.
    assert "team_a:g_x" in status["per_graph"], status["per_graph"]
    assert any("STALE — team_a:g_x" in t for t in ch.issues.values())  # survives


def test_watcher_second_read_disagreement_blocks_shrink_without_dropping_keys():
    """#3405 review P2: a read that DISAGREES with the cached enumeration must
    clear ``graph_surface_confirmed`` for the shrink decision while ``per_graph``
    still comes from the CACHED list.

    The regression this pins: caching the scan read removed main's second read,
    so on a HEALTHY poll a single silently-TRUNCATED enumeration (the documented
    PostgREST ``db-max-rows`` fail-open class) dropped a live graph's key out of
    ``per_graph`` and the universe-shrink resolved its still-active incidents —
    a fabricated false recovery, re-opened when the full read returned (a
    ✅/🚨 flap). A complete re-read now blocks that resolve, and the CACHED list
    keeps the keys so an inconsistent read cannot drop them either. A legitimate
    vanish is only DEFERRED by one poll, never stranded.
    """
    ch = _Channels()
    storage = MemoryStorage()
    _seed_archive(storage, "team_a", 0.5)
    _seed_state(storage, "team_a")
    _seed_graph_archive(storage, "team_a", "g_x", 200)  # stale custom graph
    _seed_graph_state(storage, "team_a", "g_x")
    _seed_graph_archive(storage, "team_a", "g_y", 200)  # stale custom graph
    _seed_graph_state(storage, "team_a", "g_y")
    w = _watcher(storage, ch, graph_provider=lambda t: ["g_x", "g_y"])
    s1 = w.poll()
    assert set(s1["per_graph"]) == {"team_a:g_x", "team_a:g_y"}
    assert any("STALE — team_a:g_x" in t for t in ch.issues.values())
    assert any("STALE — team_a:g_y" in t for t in ch.issues.values())
    assert w._last_graph_keys == {"team_a:g_x", "team_a:g_y"}

    # Poll 2: the SCAN (cached) read is silently TRUNCATED to {g_x}; the
    # CONFIRMATION read is complete ({g_x, g_y}). g_y's archive is still there.
    calls = {"n": 0}

    def _disagree(t):
        calls["n"] += 1
        return ["g_x"] if calls["n"] % 2 == 1 else ["g_x", "g_y"]

    w._graphs_for = _disagree
    s2 = w.poll()
    # (a) no keys dropped: per_graph stays on the CACHED list (so the truncated
    # read's own key is present) and the inconsistent re-read injects no keys.
    assert "team_a:g_x" in s2["per_graph"], s2["per_graph"]
    assert "team_a:g_y" not in s2["per_graph"], s2["per_graph"]
    # (b) no resolve: the disagreement cleared graph_surface_confirmed, so the
    # universe-shrink did not run and the live graph's incident survives.
    assert any("STALE — team_a:g_y" in t for t in ch.issues.values()), (
        "a read DISAGREEMENT must not resolve a live graph's incident"
    )
    assert w._last_graph_keys == {"team_a:g_x", "team_a:g_y"}, (
        "an unconfirmed shrink must not re-baseline the reference off the "
        "truncated read (that would strand g_y un-resolvable forever)"
    )

    # Poll 3: both reads AGREE on the complete {g_x} and g_y is genuinely gone →
    # resolved. The disagreement only deferred it by one poll.
    w._graphs_for = lambda t: ["g_x"]
    w.poll()
    assert not any("team_a:g_y" in t for t in ch.issues.values())


def test_watcher_universe_shrink_to_empty_resolves_org_incidents():
    """#3658 review (pre-existing): the no-teams resolution read
    ``_last_status`` AFTER it was overwritten with this poll's (empty) census,
    so org incidents could never close on a universe shrink. It must use the
    PREVIOUS snapshot."""
    ch = _Channels()
    w = _watcher(MemoryStorage(), ch, orgs=("team_a",))
    w.poll()
    assert list(ch.issues.values()) == ["[DR] NEVER_BACKED_UP — team_a"]
    w._orgs = lambda: []  # census collapses to empty
    status = w.poll()
    assert status["no_teams"] is True
    assert ch.issues == {}


def test_watcher_partial_universe_shrink_resolves_departed_org():
    """#3658 review: a PARTIAL shrink (one org leaves, others remain — so
    ``no_teams`` is False) must also close the departed org's incidents, not
    just the all-empty case."""
    ch = _Channels()
    w = _watcher(MemoryStorage(), ch, orgs=("team_a", "team_b"))
    w.poll()
    assert sorted(ch.issues.values()) == [
        "[DR] NEVER_BACKED_UP — team_a", "[DR] NEVER_BACKED_UP — team_b"]
    w._orgs = lambda: ["team_b"]
    status = w.poll()
    assert status["no_teams"] is False
    assert list(ch.issues.values()) == ["[DR] NEVER_BACKED_UP — team_b"]


def test_watcher_degraded_poll_does_not_resolve_a_real_never_incident():
    """#3658 review (P1). A degraded R2 poll evaluates from the last-known-good
    cache and treats every census org as archived, so a NO-ARCHIVE org lands in
    the cache-miss ``stale``/``stamp_missing`` arm — a state whose handler
    resolves the OTHER kinds. Resolving off that inference is a FABRICATED
    RECOVERY: the org genuinely has no archive, so its NEVER_BACKED_UP must
    survive the degraded poll, and no false "resolved" push may fire."""
    ch = _Channels()
    storage = MemoryStorage()
    _seed_state(storage, "team_a")  # known org, still no archive
    w = _watcher(storage, ch)
    s1 = w.poll()
    assert s1["per_team"]["team_a"] == "never"
    assert any("NEVER_BACKED_UP — team_a" in t for t in ch.issues.values())

    w._storage = _R2Unreachable()
    s2 = w.poll()
    # The degraded poll classifies from the CACHE — team_a is not `never` here,
    # it is the cache-miss arm. That is exactly why the resolve is unsafe (and
    # what makes this test discriminate rather than pass trivially).
    assert s2["per_team"]["team_a"] == "stale"
    assert any("NEVER_BACKED_UP — team_a" in t for t in ch.issues.values()), \
        "a degraded poll must not resolve a real NEVER_BACKED_UP"
    assert not any("resolved" in t.lower() for t in ch.telegram), \
        "no fabricated recovery push off an unconfirmed archive read"


def test_watcher_degraded_poll_does_not_shrink_resolve():
    """#3658 review (P2). On a degraded poll ``per_team`` is derived from the
    CACHE (``compute_status`` overwrites ``r2_orgs`` with the census), so it is
    not a faithful census surface. A census shrink observed on that same
    degraded poll must therefore NOT resolve the departed org's incidents."""
    ch = _Channels()
    storage = MemoryStorage()
    w = _watcher(storage, ch, orgs=("team_a", "team_b"))
    w.poll()
    assert sorted(ch.issues.values()) == [
        "[DR] NEVER_BACKED_UP — team_a", "[DR] NEVER_BACKED_UP — team_b"]

    w._storage = _R2Unreachable()
    w._orgs = lambda: ["team_b"]  # census shrinks on the SAME degraded poll
    status = w.poll()
    assert status["no_teams"] is False
    assert any("NEVER_BACKED_UP — team_a" in t for t in ch.issues.values()), \
        "a degraded poll's per_team is cache-derived, not a census"


def test_watcher_org_departing_in_a_degraded_poll_still_closes_on_recovery():
    """#3658 review (cycle 7). The shrink reference must NOT be overwritten by a
    degraded poll: `per_team` on a degraded poll is the census, so persisting it
    forgets an org that left the census — and once the poll recovers, the shrink
    set no longer contains that org, stranding its incidents open FOREVER.
    Mirror of the per-graph surface, which re-baselines only when confirmed."""
    ch = _Channels()
    w = _watcher(MemoryStorage(), ch, orgs=("team_a", "team_b"))
    w.poll()
    assert sorted(ch.issues.values()) == [
        "[DR] NEVER_BACKED_UP — team_a", "[DR] NEVER_BACKED_UP — team_b"]

    w._storage = _R2Unreachable()  # degraded...
    w._orgs = lambda: ["team_b"]  # ...and the census shrinks in the same poll
    w.poll()
    assert any("NEVER_BACKED_UP — team_a" in t for t in ch.issues.values())

    w._storage = MemoryStorage()  # R2 recovers; the census stays shrunk
    w.poll()
    assert list(ch.issues.values()) == ["[DR] NEVER_BACKED_UP — team_b"], \
        "the departed org's incidents must close on the next CONFIRMED poll"


def test_watcher_backup_set_missing_closes_on_restart_when_archives_return():
    """#3658 review (P2) — restoration of the pre-#3658 positive scan.

    In production the alert store shares the watcher's PERSISTENT storage
    (``hosted_api._alert_store_from`` → ``_backup_storage()``), so dedup state
    survives a process RESTART — but the watcher's in-memory
    ``_last_backup_set_missing`` does NOT. The cross-poll diff alone therefore
    cannot close a BACKUP_SET_MISSING whose archives came back before the new
    process's first poll: the incident stays open forever and its dedup state
    can absorb the next real recurrence. This models exactly that — one
    persistent store, two watcher processes."""
    ch = _Channels()
    storage = MemoryStorage()
    shared = AlertStore(
        storage, file_issue=ch.file_issue, close_issue=ch.close_issue,
        search_open=ch.search_open, push_telegram=ch.push_telegram,
        repo="daniel-ospina/tortoise", assignee="u", now=lambda: FIXED,
    )
    _seed_state(storage, "team_x")  # state present, no archives, not in census

    def _proc() -> BackupWatcher:
        return BackupWatcher(
            storage, shared, org_provider=lambda: [], state_reader=lambda t: {},
            driver_heartbeat_reader=lambda: {}, stale_threshold_min=90,
            driver_down_threshold_min=240, grace_min=0, now=lambda: FIXED,
        )

    _proc().poll()
    assert any("BACKUP_SET_MISSING — team_x" in t for t in ch.issues.values())

    _seed_archive(storage, "team_x", 0.5)  # archives are back
    status = _proc().poll()  # NEW process: empty cross-poll memory
    assert status["backup_set_missing"] == []
    assert ch.issues == {}


def test_watcher_universe_shrink_keeps_an_org_that_still_has_archives():
    """#3658 review (security) — the safety invariant the shrink relies on.
    ``per_team`` is ``census ∪ r2_orgs``, so an org can leave it only by
    leaving the census AND having no archive listing. An org that still holds
    archives must survive a census shrink; that is precisely the property which
    stops a silently SHORT census read (the documented PostgREST
    ``db-max-rows`` fail-open class) from resolving a real incident for an org
    whose data IS present."""
    ch = _Channels()
    storage = MemoryStorage()
    _seed_archive(storage, "team_a", 200)  # stale, but still on R2
    _seed_state(storage, "team_a")
    w = _watcher(storage, ch, orgs=("team_a", "team_b"))
    w.poll()
    assert any("STALE — team_a" in t for t in ch.issues.values())
    w._orgs = lambda: ["team_b"]  # team_a leaves the census
    status = w.poll()
    assert "team_a" in status["per_team"]  # still present via the R2 surface
    assert any("STALE — team_a" in t for t in ch.issues.values())


def test_watcher_marks_a_departed_org_after_two_certified_absences():
    """#15104 (Decision 1B), end to end: an R2 prefix whose org's control-plane
    row has been gone for TWO consecutive CERTIFIED censuses reads `departed` in
    `per_team` — counted and disclosed — instead of `stale`, and the per-tenant
    STALE it was holding closes instead of being asserted for ever.

    The one-absence step in the middle is the fail-open guard: it is the poll
    the invariant test above pins, and it is deliberately still asserted."""
    ch = _Channels()
    storage = MemoryStorage()
    _seed_archive(storage, "team_a", 200)  # stale pool, org later deleted
    _seed_state(storage, "team_a")
    # A live org WITH a prefix: the departing cohort must be visible against a
    # census that demonstrably describes THIS pool (the credibility test in
    # `compute_status`), which is the production shape.
    _seed_archive(storage, "team_live", 1)
    _seed_state(storage, "team_live")
    w = _watcher(storage, ch, orgs=("team_a", "team_live"))
    assert w.poll()["per_team"]["team_a"] == "stale"
    assert any("STALE — team_a" in t for t in ch.issues.values())

    w._orgs = lambda: ["team_live"]  # the org's row is GONE
    assert w.poll()["per_team"]["team_a"] == "stale", (
        "ONE certified absence is a short census read until proven otherwise")
    status = w.poll()  # SECOND certified absence
    assert status["per_team"]["team_a"] == "departed"
    assert status["per_team"]["team_live"] == "ok"  # the live org is untouched
    assert not any("STALE — team_a" in t for t in ch.issues.values()), (
        "the departed org's per-tenant STALE must close, not be asserted for ever")


def test_watcher_empty_census_does_not_advance_the_departure_reference():
    """#15104 review P1: the hysteresis reference may only advance from a census
    that could support a departure claim (non-empty AND overlapping the pool). An
    answered-but-EMPTY read is indistinguishable from a broken one, so it must
    neither establish nor reset the reference — otherwise the NEXT poll reads a
    normal census as "absent twice" and departs a live org on its FIRST absence."""
    ch = _Channels()
    storage = MemoryStorage()
    _seed_archive(storage, "team_a", 200)
    _seed_state(storage, "team_a")
    _seed_archive(storage, "team_live", 1)
    _seed_state(storage, "team_live")
    w = _watcher(storage, ch, orgs=("team_a", "team_live"))
    assert w.poll()["per_team"]["team_a"] == "stale"

    w._orgs = lambda: []                     # answered, but EMPTY (broken read)
    assert w.poll()["per_team"]["team_a"] == "stale"

    w._orgs = lambda: ["team_live"]          # the first real absence
    assert w.poll()["per_team"]["team_a"] == "stale", (
        "an empty read must not become the reference that makes this 'absent twice'")
    assert any("STALE — team_a" in t for t in ch.issues.values())


def test_watcher_departed_org_has_no_per_graph_keys():
    """#15104: the per-graph table omits a departed org (the docstring's "key
    omitted" cell), so a deleted org cannot hold a per-graph STALE that can never
    resolve. The live org on the same surface is untouched."""
    ch = _Channels()
    storage = MemoryStorage()
    _seed_archive(storage, "team_a", 200)
    _seed_state(storage, "team_a")
    _seed_archive(storage, "team_live", 1)
    _seed_state(storage, "team_live")
    _seed_graph_archive(storage, "team_live", "g1", 1)
    w = _watcher(storage, ch, orgs=("team_a", "team_live"),
                 graph_provider=lambda t: ["g1"])
    w.poll()
    w._orgs = lambda: ["team_live"]
    w.poll()
    status = w.poll()  # second certified absence -> departed
    assert status["per_team"]["team_a"] == "departed"
    assert "team_a:g1" not in status["per_graph"]
    assert "team_live:g1" in status["per_graph"]


def test_watcher_departed_memory_survives_a_degraded_r2_poll():
    """#15104 review P2 + F2: the departed memory must NOT be round-tripped through
    `_last_status["per_team"]` (a publication, rebuilt every poll), AND the carry
    must actually RENDER on the outage poll — the runbook promises a certified
    departure is still excluded and disclosed as `CARRIED` through a degraded read,
    so a label that only appears on the poll AFTER the outage was a promise the
    code did not keep. Measured sequence: departed -> R2 read fails -> still
    departed/CARRIED -> census blip -> still departed, nothing filed."""
    ch = _Channels()
    storage = MemoryStorage()
    _seed_archive(storage, "team_a", 200)
    _seed_state(storage, "team_a")
    _seed_archive(storage, "team_live", 1)
    _seed_state(storage, "team_live")
    w = _watcher(storage, ch, orgs=("team_a", "team_live"))
    w.poll()
    w._orgs = lambda: ["team_live"]
    w.poll()
    assert w.poll()["per_team"]["team_a"] == "departed"
    filed = {t for t in ch.issues.values() if "team_a" in t}
    assert filed == set()  # the STALE was closed, nothing new filed

    # The R2 read fails. `list` raising makes the whole read degraded.
    broken = _R2Unreachable()
    broken._objects = dict(storage._objects)   # the cache survives the outage
    w._storage = broken
    status = w.poll()
    assert status["per_team"]["team_a"] == "departed", (
        "a certified departure must stay excluded THROUGH the outage — otherwise "
        "the driver re-asserts the cohort on every watcher-side R2 blip")
    assert status["departed_carried"] is True

    # …and now the census blips too. Only the dedicated memory can carry it.
    def _boom():
        raise RuntimeError("control plane unreadable")

    w._orgs = _boom
    w._storage = storage
    status = w.poll()
    assert status["per_team"]["team_a"] == "departed", (
        "the carried memory, not the publication surface, is the reference")
    assert not any("team_a" in t for t in ch.issues.values())


def test_watcher_unreadable_census_never_marks_an_org_departed():
    """#15104's hard rule, end to end: an unreadable census keeps every R2-only
    prefix on today's asserted label. The class must never be produced from a
    read the driver could not certify — a truncated census silencing the pool is
    the one outcome the issue forbids."""
    ch = _Channels()
    storage = MemoryStorage()
    _seed_archive(storage, "team_a", 200)
    _seed_state(storage, "team_a")
    _seed_archive(storage, "team_live", 1)
    _seed_state(storage, "team_live")
    w = _watcher(storage, ch, orgs=("team_a", "team_live"))
    w.poll()

    def _boom():
        raise RuntimeError("control plane unreadable")

    w._orgs = _boom
    for _ in range(3):
        status = w.poll()
    assert status["per_team"]["team_a"] == "stale"
    assert any("STALE — team_a" in t for t in ch.issues.values())


def test_watcher_backup_set_missing_closes_when_the_state_disappears():
    """#3658 review: a state-only org never appears in ``per_team``, so the old
    per_team resolve scan could never close its BACKUP_SET_MISSING. It must
    close when the subject leaves the set across polls."""
    ch = _Channels()
    storage = MemoryStorage()
    _seed_state(storage, "team_x")  # state present, no archives, not in census
    w = _watcher(storage, ch, orgs=())
    w.poll()
    assert any("BACKUP_SET_MISSING — team_x" in t for t in ch.issues.values())
    storage.delete("ops/teams/team_x/state.json")
    status = w.poll()
    assert status["backup_set_missing"] == []
    assert ch.issues == {}


def test_arm_i_outside_census_set_is_STRANDED_across_a_watcher_restart():
    """The `closes_when` payload names the cross-poll diff as the closer for an
    arm-(i) org that has left the census — and that diff is an IN-PROCESS
    register (`_last_backup_set_missing`), so it only closes a subject THIS
    process saw on a previous CONFIRMED poll (#9938 round 9).

    Modelled the way production runs it (`hosted_api._alert_store_from` →
    `_backup_storage()`): ONE persistent storage behind the alert store, and a
    FRESH `AlertStore` + `BackupWatcher` for the restarted process. The alert
    store's storage is what a restart carries over; the backup surface is the
    same scenario with the state file ABSENT, built as a fresh surface rather
    than by removing the key in place (`tools/sdk_privatise.py` ratchets untyped
    `.delete` receivers). Two details are load-bearing, and the first version of
    this test got them wrong (round 9 measured it green under the mutation it
    named):

    * the DEDUP object lives in the alert store's STORAGE, not on the store
      object — so a fresh `AlertStore` over the same storage still finds it and
      would still close the incident. That is why the restart below builds a NEW
      store over the same storage instead of reusing the first one: a reused
      instance cannot tell the two apart. ⚠️ That construction is FIDELITY to the
      production shape, NOT a guard — measured: reverting to ONE shared store
      leaves this test green, and so does giving each process a store over a
      fresh `MemoryStorage` (the carryover actually lost). No assertion here
      consults the dedup object: after the restart the test asserts that NO
      resolve is attempted, so nothing can distinguish a carried-over dedup from
      a lost one. What strands the subject is a fresh ALERT-STORE storage, which
      is what `_watcher()` builds (its own `MemoryStorage` per call), and that is
      why the round-9 version was blind;
    * the `_alert_leg` SPY is what makes an attempt visible at all: it records
      `resolve_incident` whether or not a dedup object exists, so a carried
      register reds `bsm_resolves == []` independently of the store's state.

    Without a restart the incident closes
    (`test_watcher_backup_set_missing_closes_when_the_state_disappears`); with
    one, nothing references the subject at all (`to_resolve` sees it in neither
    `per_team` — a state-only org outside the census has no key — nor the
    register), so no resolve is even ATTEMPTED and it needs a manual close.
    """
    ch = _Channels()
    storage: MemoryStorage = MemoryStorage()

    def _store_over_shared_storage() -> AlertStore:
        # A fresh store per process over the ONE persistent storage — the
        # production restart shape (`_alert_store_from` is built per process).
        return AlertStore(
            storage, file_issue=ch.file_issue, close_issue=ch.close_issue,
            search_open=ch.search_open, push_telegram=ch.push_telegram,
            repo="daniel-ospina/tortoise", assignee="u", now=lambda: FIXED,
        )

    _seed_state(storage, "team_x")          # arm (i): state, no R2 prefix

    def _proc() -> BackupWatcher:
        return BackupWatcher(
            storage, _store_over_shared_storage(),
            org_provider=lambda: [], state_reader=lambda t: {},
            driver_heartbeat_reader=lambda: {}, stale_threshold_min=90,
            driver_down_threshold_min=240, grace_min=0, now=lambda: FIXED,
        )

    _proc().poll()
    assert list(ch.issues.values()) == ["[DR] BACKUP_SET_MISSING — team_x"], ch.issues

    # RESTART, then the state disappears — the shape the residual describes.
    w = _proc()
    legs: list[tuple[str, str]] = []
    real_leg = w._alert_leg

    def _spy(op, kind, subject="", detail=None):
        legs.append((op, kind))
        return real_leg(op, kind, subject, detail)

    w._alert_leg = _spy  # type: ignore[method-assign]
    # The state disappears — modelled as a FRESH surface with no state file, not
    # by removing the key in place (an untyped `.delete` receiver is ratcheted by
    # `tools/sdk_privatise.py`). The watcher is the SECOND process here, so its
    # carried register is empty and no resolve may be attempted for this subject.
    emptied = MemoryStorage()
    w._storage = emptied
    for _ in range(3):
        w.poll()
    assert list(ch.issues.values()) == ["[DR] BACKUP_SET_MISSING — team_x"], ch.issues
    bsm_resolves = [1 for op, kind in legs
                    if op == "resolve_incident" and kind == "BACKUP_SET_MISSING"]
    assert bsm_resolves == [], (
        "the cross-poll diff is an IN-PROCESS register: with nothing carried over, "
        f"no resolve may be attempted ({legs})")
    assert not any("resolved" in m.lower() for m in ch.telegram), ch.telegram


def test_watcher_generator_eligibility_is_materialised_once():
    """#3658 review: validating a one-shot iterator consumes it, so ``set()``
    would cache an EMPTY confirmed set and silence the whole census. The value
    must be materialised exactly once."""
    ch = _Channels()

    def _gen():
        yield "team_pro"

    w = _watcher(MemoryStorage(), ch, orgs=("team_free", "team_pro"),
                 eligible_provider=_gen)
    status = w.poll()
    assert w._known_eligible == {"team_pro"}
    assert status["per_team"]["team_free"] == "not_eligible"
    assert status["per_team"]["team_pro"] == "never"
    assert list(ch.issues.values()) == ["[DR] NEVER_BACKED_UP — team_pro"]


def test_watcher_unconfirmed_census_does_not_resolve_departed_org():
    """#3658 review: a control-plane census failure must NOT resolve a real
    incident off a fabricated-empty census (the org surface needs the same
    guard as `graph_surface_confirmed`); it evaluates from last-known."""
    ch = _Channels()
    storage = MemoryStorage()
    _seed_archive(storage, "team_b", 0.5)
    _seed_state(storage, "team_b")
    w = _watcher(storage, ch, orgs=("team_a", "team_b"))
    w.poll()
    assert any("NEVER_BACKED_UP — team_a" in t for t in ch.issues.values())

    def _boom():
        raise RuntimeError("control-plane blip")

    w._orgs = _boom
    status = w.poll()
    assert status["per_team"]["team_a"] == "never"  # last-known census retained
    assert any("NEVER_BACKED_UP — team_a" in t for t in ch.issues.values())  # survives


def test_watcher_not_eligible_closes_preexisting_backup_set_missing():
    """#3658 review: an org downgraded out of the eligible set must not keep a
    pre-existing BACKUP_SET_MISSING.

    The DEGRADED poll is what makes this test discriminate (review cycle 4):
    with `r2_confirmed` False the positive scan AND the cross-poll diff are both
    skipped, so only the `not_eligible` branch can close the incident. On a
    healthy poll the reconciliation resolves it first, and removing that
    branch's resolve would leave this test green while the mechanism it names
    was gone."""
    ch = _Channels()
    storage = MemoryStorage()
    _seed_archive(storage, "team_other", 0.5)
    _seed_state(storage, "team_other")
    w = _watcher(storage, ch, orgs=("team_a", "team_other"),
                 eligible_provider=lambda: ["team_other"])
    w.poll()  # healthy poll: establishes the last-known-good surface
    assert ch.issues == {}

    w._alerts.open_incident("BACKUP_SET_MISSING", "team_a")
    assert any("BACKUP_SET_MISSING — team_a" in t for t in ch.issues.values())

    w._storage = _R2Unreachable()  # degraded: every other close path is gated off
    status = w.poll()
    assert status["per_team"]["team_a"] == "not_eligible"
    # The BSM is gone. (`R2_DOWN` is expected to be open — the poll IS degraded;
    # asserting only on the kind under test keeps that from muddying the point.)
    assert not any("BACKUP_SET_MISSING" in t for t in ch.issues.values())


def test_watcher_stamp_missing_to_stale_closes_metadata_lost():
    """#3658 review (pre-existing): the `stale`/`never` branches resolved
    nothing, so a `stamp_missing`→`stale` transition left METADATA_LOST open
    beside the new STALE (two concurrent incidents for one org)."""
    ch = _Channels()
    storage = MemoryStorage()
    _seed_archive(storage, "team_a", 0.5)  # archive, NO state → stamp_missing
    clock = [FIXED]
    w = _watcher(storage, ch, now_fn=lambda: clock[0])
    w.poll()
    assert any("METADATA_LOST — team_a" in t for t in ch.issues.values())
    _seed_state(storage, "team_a")
    clock[0] = FIXED + timedelta(hours=5)  # archive now stale (>90 min)
    status = w.poll()
    assert status["per_team"]["team_a"] == "stale"
    assert any("STALE — team_a" in t for t in ch.issues.values())
    assert not any("METADATA_LOST" in t for t in ch.issues.values())


def test_watcher_not_eligible_org_graph_opens_no_incident():
    """#3658 covers the per-graph surface too: the sweep only archives
    eligible orgs' graphs, so a non-eligible org's custom graph is not an
    un-backed-up gap and must open nothing."""
    ch = _Channels()
    storage = MemoryStorage()
    # A healthy ELIGIBLE org in the census, so the eligibility set is credible
    # (it must name an org we watch); it has no custom graphs, so the assertion
    # below is about team_free only.
    _seed_archive(storage, "team_pro", 0.5)
    _seed_state(storage, "team_pro")
    w = _watcher(storage, ch, orgs=("team_free", "team_pro"),
                 graph_provider=lambda t: ["g_x"] if t == "team_free" else [],
                 eligible_provider=lambda: ["team_pro"])
    status = w.poll()
    assert "team_free:g_x" not in status["per_graph"]
    assert ch.issues == {}


def test_watcher_org_downgrade_resolves_graph_incidents():
    """An org that stops being eligible drops out of the per-graph surface,
    resolving the custom-graph incidents opened while it was eligible."""
    ch = _Channels()
    storage = MemoryStorage()
    # NON-EMPTY on the downgrade — an empty eligibility result is UNCONFIRMED
    # (#3658 review) and would turn the gate off instead of downgrading — and
    # the anchor must be a CENSUS org, or the set names nothing we watch and
    # is UNCONFIRMED by the credibility rule instead.
    _seed_archive(storage, "team_anchor", 0.5)
    _seed_state(storage, "team_anchor")
    eligible = {"team_a", "team_anchor"}
    w = _watcher(storage, ch, orgs=("team_a", "team_anchor"),
                 graph_provider=lambda t: ["g_x"] if t == "team_a" else [],
                 eligible_provider=lambda: sorted(eligible))
    w.poll()
    assert any("NEVER_BACKED_UP — team_a:g_x" in t for t in ch.issues.values())
    eligible.discard("team_a")
    status = w.poll()
    assert "team_a:g_x" not in status["per_graph"]
    assert ch.issues == {}


def test_watcher_custom_per_graph_state_does_not_mask_missing_default_mirror():
    """#2367 regression: the team-level state scan must match ONLY the team
    mirror (ops/teams/{t}/state.json). The pre-fix len>=4 filter absorbed the
    #2313 per-graph state keys (ops/teams/{t}/graphs/{gid}/state.json), so a
    present custom per-graph state silently suppressed the DEFAULT graph's
    METADATA_LOST when its team mirror was missing (the default rides ONLY the
    team surface — no other loop compensates)."""
    ch = _Channels()
    storage = MemoryStorage()
    # Default graph: FRESH archive, team-level state mirror ABSENT.
    _seed_archive(storage, "team_a", 0.5)
    # Custom graph: fresh archive + per-graph state present (healthy #2313
    # surface) — its 6-segment key must not stand in for the team mirror.
    _seed_graph_archive(storage, "team_a", "g_x", 0.5)
    _seed_graph_state(storage, "team_a", "g_x")
    w = _watcher(storage, ch, graph_provider=lambda t: ["g_x"])
    status = w.poll()
    # The custom graph is healthy on its own per-graph surface...
    assert status["per_graph"]["team_a:g_x"] == "ok"
    # ...but the default's missing mirror still fires METADATA_LOST.
    assert status["per_team"]["team_a"] == "stamp_missing"
    assert list(ch.issues.values()) == ["[DR] METADATA_LOST — team_a"]


def _seed_flat_manifest(storage, team: str, graph_name: str,
                        hours_ago: float) -> str:
    """Seed a legacy FLAT manifest (pre-#2313 key shape) and return its
    backup_id (team/key)."""
    ts = _ts(hours_ago)
    key = (f"{ts.strftime('%Y%m%dT%H%M%S')}"
           f"{ts.microsecond // 1000:03d}Z_{secrets.token_hex(4)}")
    backup_id = f"{team}/{key}"
    m = {"backup_id": backup_id, "org_id": team, "graph_name": graph_name,
         "created_at": ts.isoformat(), "node_count": 1, "edge_count": 0,
         "sha256": "0" * 64}
    storage.upload(f"backups/{backup_id}/manifest.json",
                   json.dumps(m).encode())
    storage.upload(f"backups/{backup_id}/dump.enc", b"x")
    return backup_id


def _seed_legacy_flat_index(storage, team: str,
                            entries: dict[str, dict]) -> None:
    from tortoise.backup_sweep import _legacy_flat_index_key
    storage.upload(_legacy_flat_index_key(team),
                   json.dumps(entries).encode())


def test_watcher_legacy_flat_index_is_authoritative():
    """#2370: the sweep-written legacy-flat index decides flat classification
    — a flat the index marks DEFAULT counts toward team freshness even though
    its manifest names a custom namespace; the same R2 content with an index
    entry marking it CUSTOM is excluded. (Pre-index the manifest read decided
    by graph_name vs the default name; the index is the sweep's once-only
    classification.)"""
    from tortoise.backup_watcher import _newest_backup_ts
    for index_kind, counts in (("default", True), ("custom", False)):
        storage = MemoryStorage()
        bid = _seed_flat_manifest(storage, "team_a",
                                  "team_team_a_g_custom", 0.2)
        gid = "default" if index_kind == "default" else "g_custom"
        _seed_legacy_flat_index(storage, "team_a",
                                {bid: {"graph_name": "team_team_a_g_custom",
                                       "graph_id": gid}})
        newest = _newest_backup_ts(storage, "team_a")
        if counts:
            assert newest is not None, index_kind
            age_min = (FIXED - newest).total_seconds() / 60.0
            assert age_min < 90, index_kind
        else:
            assert newest is None, index_kind


class _ManifestBoomStorage(MemoryStorage):
    """MemoryStorage whose flat-manifest downloads raise — simulates a
    transient object-read failure (the #2370 fabricated-STALE trigger)."""

    def download(self, key):
        if key.endswith("/manifest.json"):
            raise RuntimeError("transient r2 read failure")
        return super().download(key)


def test_watcher_transient_manifest_read_failure_no_fabricated_stale():
    """#2370 P2-2 regression: an unreadable flat manifest must NOT drop the
    newest archive from freshness (pre-fix `except Exception: continue`
    excluded it → fabricated spurious STALE). Count-as-default is the
    pre-#2313 key-derived parity — exists ⇒ counts this cycle."""
    ch = _Channels()
    storage = _ManifestBoomStorage()
    _seed_default_state_with_name(storage, "team_a", "org_team_a")
    _seed_state(storage, "team_a")  # team mirror (team surface)
    _seed_archive(storage, "team_a", 0.5)  # fresh flat default (0.5 h)
    w = _watcher(storage, ch)
    status = w.poll()
    # fresh (0.5 h < 90 min) — NOT stale, no incident
    assert status["per_team"]["team_a"] == "ok"
    assert not any("STALE" in t for t in list(ch.issues.values()))


# ── #3031: a broken alerter must never fabricate WATCHER_DOWN ────────────────


def test_alert_path_failure_still_writes_the_heartbeat():
    """#3031: the alert store shares the R2 storage, so the degraded condition
    R2_DOWN reports is exactly what makes `open_incident` raise. Uncontained,
    that exception escaped the poll and skipped the heartbeat — and the DR driver
    then filed WATCHER_DOWN against a watcher that was alive, masking the real
    R2 fault.

    The fixture seeds a STALE team, so the alert legs DO run: `open_incident` is
    the first leg that fires (never resolving), and it raises here.
    """
    ch = _Channels()
    storage = MemoryStorage()
    _seed_archive(storage, "team_a", 200)   # stale → the alert legs fire
    _seed_state(storage, "team_a")
    w = _watcher(storage, ch)

    calls: list[tuple[str, str]] = []

    def _boom(kind, team_id="", detail=None):
        calls.append(("open", f"{kind}/{team_id}"))
        raise RuntimeError("R2 read outage while filing the incident")

    w._alerts.open_incident = _boom  # type: ignore[method-assign]
    status = w.poll()

    # The failure was actually reached (no vacuous pass: the leg ran and raised).
    assert calls == [("open", "STALE/team_a")], calls
    hb = json.loads(storage.download(HEARTBEAT_KEY))
    assert hb["last_poll_at"], "the heartbeat must be written despite the alert failure"
    assert status["per_team"]["team_a"] == "stale"
    assert ch.issues == {}, "nothing could be filed — the store is down"


def test_vanished_graph_resolution_failure_is_contained():
    """#3031 (review): the universe-shrink resolutions used to run on the poll's
    critical path OUTSIDE any containment — a raise there escaped before the
    heartbeat and fabricated WATCHER_DOWN. Same gate, now contained, and the
    `_last_graph_keys` update happens only AFTER a successful pass so the retry is
    not lost."""
    ch = _Channels()
    storage = MemoryStorage()
    _seed_archive(storage, "team_a", 2)
    _seed_state(storage, "team_a")
    w = _watcher(storage, ch)
    w._last_graph_keys = {"team_a", "team_a:vanished"}

    def _boom(kind, team_id=""):
        raise RuntimeError("alert store down")

    # #3146: `_alert_leg` reads the TRI-STATE fact so a window-skipped resolve is
    # not mistaken for success, so these containment tests patch
    # `resolve_incident_state` — the method the leg actually reaches.
    w._alerts.resolve_incident_state = _boom  # type: ignore[method-assign]
    w.poll()

    assert json.loads(storage.download(HEARTBEAT_KEY))["last_poll_at"]
    # `resolve_incident` RAISES on a failed close (a `False` return only means
    # "nothing open"), and the failed key is kept so the next poll's `prev - cur`
    # diff re-includes it. Retiring it would document a retry that never happens.
    assert "team_a:vanished" in w._last_graph_keys
    attempts = {"n": 0}

    def _count(kind, team_id=""):
        attempts["n"] += 1
        raise RuntimeError("alert store still down")

    w._alerts.resolve_incident_state = _count  # type: ignore[method-assign]
    w.poll()
    assert attempts["n"] > 0, "the pending key must be retried on the next poll"


def test_alert_failure_does_not_lose_the_poll_or_the_heartbeat():
    """A failure while resolving/opening a leg must not stop the poll: the poll
    returns its status and the heartbeat still lands (the remaining legs are
    re-evaluated on the next poll — the lifecycle is dedup-backed and idempotent;
    that trade is what guarantees the heartbeat)."""
    ch = _Channels()
    storage = MemoryStorage()
    _seed_archive(storage, "team_a", 200)
    _seed_state(storage, "team_a")
    w = _watcher(storage, ch)

    def _boom(kind, team_id="", detail=None):
        raise RuntimeError("alert store down")

    w._alerts.open_incident = _boom  # type: ignore[method-assign]
    w.poll()
    # No incident could be filed (the store is down) — but the poll completed and
    # the heartbeat is fresh, so the failure is visible as itself, not as a
    # fabricated WATCHER_DOWN.
    assert ch.issues == {}
    assert json.loads(storage.download(HEARTBEAT_KEY))["r2_ok"] is True


# ── cycle-3 review: universe shrink across surfaces ─────────────────────────


def test_universe_shrink_closes_the_absent_team_kinds_without_churn():
    """A team whose seam entry and R2 prefix disappear closes its STALE incident on
    the shrink poll, and a lingering `ops/teams/{team}/state.json` keeps
    BACKUP_SET_MISSING open.

    NOTE: this test does NOT defend the shrink leg's BACKUP_SET_MISSING exclusion —
    the kind is not yet open when the leg runs, so re-adding it to the tuple still
    passes (verified by mutation). The exclusion is pinned by
    `test_no_teams_shrink_does_not_resolve_then_reopen_a_backup_set_missing_team`.
    """
    ch = _Channels()
    storage = MemoryStorage()
    _seed_archive(storage, "team_a", 200)          # stale → STALE
    _seed_state(storage, "team_a")                 # → keeps BACKUP_SET_MISSING
    w = _watcher(storage, ch)

    w.poll()   # team present, stale
    assert any("STALE" in t for t in ch.issues.values()), ch.issues

    # The universe disappears from the seam AND from R2, but the state file stays.
    w._orgs = lambda: []
    for k in list(storage.list("backups/team_a/")):
        storage.delete(k)

    w.poll()
    titles = sorted(ch.issues.values())
    assert not any("STALE" in t for t in titles), titles
    assert titles == ["[DR] BACKUP_SET_MISSING — team_a"], titles

    # Second shrink poll: the same single issue, no resolve-then-reopen churn.
    w.poll()
    assert sorted(ch.issues.values()) == titles, ch.issues
    assert len(ch.issues) == 1, ch.issues


def test_no_teams_leg_uses_the_previous_surface_snapshot():
    """The shrink leg resolves the PREVIOUS org surface — the caller snapshots
    `_last_confirmed_per_team` before this poll re-baselines it; without the
    snapshot the leg reads the current (empty) surface and is a no-op.
    """
    ch = _Channels()
    storage = MemoryStorage()
    _seed_archive(storage, "team_a", 200)
    _seed_state(storage, "team_a")
    w = _watcher(storage, ch)
    w.poll()
    assert any("STALE" in t for t in ch.issues.values()), ch.issues

    w._orgs = lambda: []
    for k in [k for k in storage.list("") if k.startswith("backups/team_a/")]:
        storage.delete(k)
    storage.delete("ops/teams/team_a/state.json")   # fully gone from every surface
    w.poll()
    assert not ch.issues, f"the previous surface's incidents must close: {ch.issues}"


def test_no_teams_shrink_does_not_resolve_then_reopen_a_backup_set_missing_team():
    """The exclusion's purpose, pinned directly and non-vacuously: a team the shrink
    leg would resolve (it is in the PREVIOUS surface) whose BACKUP_SET_MISSING is
    still open (an earlier close failed) must not be resolved and immediately
    re-opened in the SAME poll — that is a ✅-then-🚨 Telegram flip with a fresh
    issue on every poll.

    Mutation-checked: re-adding BACKUP_SET_MISSING to the shrink tuple makes this
    test fail (the ✅ push appears); without it, the open leg is a dedup no-op.
    """
    ch = _Channels()
    storage = MemoryStorage()
    _seed_state(storage, "team_a")              # state, never any archives
    w = _watcher(storage, ch, orgs=())
    # The incident is already open in the WATCHER's own store — e.g. its close
    # failed on an earlier poll. (Seeding through `_store(ch)` would write to a
    # different MemoryStorage and make this test vacuous — verified by mutation.)
    assert w._alerts.open_incident("BACKUP_SET_MISSING", "team_a") is True
    number = max(ch.issues)
    w._last_confirmed_per_team = {"team_a"}   # and it was on the surface

    for _ in range(3):                          # repeated polls = the flip surface
        w.poll()

    assert not [t for t in ch.telegram if "resolved" in t], ch.telegram
    assert max(ch.issues) == number, "the incident must not be re-filed (flip)"
    assert list(ch.issues.values()) == ["[DR] BACKUP_SET_MISSING — team_a"], ch.issues


def test_a_failed_team_resolve_is_carried_pending_and_retried():
    """Final-cycle review P1: `prev_per_team` is a ONE-SHOT snapshot, so a team
    whose close failed on the shrink poll would never be revisited — the same
    permanent-orphan defect the graph path fixed with its `pending` set. The
    failure must be carried in `_pending_team_resolves` and retried once the
    close cooldown allows it.
    """
    ch = _Channels()
    storage = MemoryStorage()
    clock = [FIXED]
    w = _watcher(storage, ch, orgs=(), now_fn=lambda: clock[0])
    assert w._alerts.open_incident("STALE", "team_a") is True
    assert w._alerts.open_incident("NEVER_BACKED_UP", "team_a") is True
    assert w._alerts.open_incident("METADATA_LOST", "team_a") is True
    w._last_confirmed_per_team = {"team_a"}

    attempts = {"n": 0}

    def _flaky(kind, team_id=""):
        attempts["n"] += 1
        raise RuntimeError("github 403")

    w._alerts.resolve_incident_state = _flaky  # type: ignore[method-assign]

    w.poll()
    first = attempts["n"]
    assert first >= 3, "the shrink poll must attempt the team's kinds"
    assert "team_a" in w._pending_team_resolves, "the failure must be carried"

    # Next poll (still cooling down / still failing): retried, not forgotten.
    clock[0] = clock[0] + timedelta(minutes=5)
    w.poll()
    assert attempts["n"] > first, "the pending team must be retried"
    assert "team_a" in w._pending_team_resolves

    # Recovery: the resolves succeed and the team leaves the pending set.
    w._alerts.resolve_incident_state = lambda kind, team_id="": True  # type: ignore[method-assign]
    w.poll()
    assert "team_a" not in w._pending_team_resolves


# ── #5191: a raising alert close must not abort the poll cycle ──────────────


def test_a_raising_close_in_the_alert_drive_still_heartbeats(caplog):
    """#5191 acceptance: a poll cycle in which the alert CLOSE raises must still
    heartbeat.

    The fixture fails the REAL ``close_issue`` (``AlertStore`` is not patched), so
    the now-raising close contract from #3405/#5143 is exercised end to end: the
    ``STALE`` incident is opened on poll 1, the archive goes fresh on poll 2, and
    the resolve leg's close raises.

    Class-B doctrine — (1) the state that makes it fail: a close that RAISES
    (``fail_close=True``) while a resolve leg fires; (2) reachable in the fixture:
    poll 1 opens ``STALE`` against ``team_a``'s sentinel, and the fresh archive on
    poll 2 is exactly the condition that drives the resolve leg.

    RED under a mutation that lets the close exception escape ``_alert_leg``: the
    poll returns ``{"poll_error": ...}`` and the heartbeat is never written.
    """
    ch = _CloseFailingChannels()
    storage = MemoryStorage()
    _seed_archive(storage, "team_a", 200)   # stale → the open leg fires
    _seed_state(storage, "team_a")
    w = _watcher(storage, ch)

    w.poll()                                 # opens [DR] STALE
    assert len(ch.issues) == 1, ch.issues

    _seed_archive(storage, "team_a", 0.5)    # fresh → the RESOLVE leg fires
    with caplog.at_level(logging.ERROR, logger="tortoise.backup_watcher"):
        status = w.poll()

    # The cycle completed, and the failure is LOUD (attributed traceback) —
    # never a silent swallow (this lane's core defect class).
    assert "poll_error" not in status, status
    assert status["per_team"]["team_a"] == "ok"
    assert ch.close_attempts == 1, "the close leg actually ran and raised"
    assert any(r.exc_info for r in caplog.records if r.levelno >= logging.ERROR), (
        "the failed close must be logged with a traceback, not swallowed")

    # The heartbeat is the watcher's own liveness evidence → WATCHER_DOWN is not
    # fabricated, and the driver keeps sweeping.
    hb = json.loads(storage.download(HEARTBEAT_KEY))
    assert hb["last_poll_at"]
    assert hb["r2_ok"] is True

    # No false all-clear was pushed and the incident is still ON RECORD.
    assert not any("resolved" in t.lower() for t in ch.telegram), ch.telegram
    assert ch.issues, "the incident must stay OPEN — the close did not happen"


def test_a_raised_poll_reports_no_classification(monkeypatch):
    """#14981 review P3 (round 11): a RAISED poll is "no classification".

    ``poll()`` catches everything and stores ``{"poll_error": ...}``. Without
    ``unknown: True`` in that dict, ``/status`` served `per_team: {}` beside a
    default ``unknown: false`` — indistinguishable from a completed poll that
    classified nothing — and the DR driver's scope gate published
    ``CONFIRMED — 0 org(s) outside the sweep's eligible set`` about a poll that
    never finished. The flag is the only thing that tells those two apart.

    Reachability: the fixture makes ``_poll_inner`` raise, which is the exact
    state the production wrapper exists for.
    """
    storage = MemoryStorage()
    ch = _Channels()
    w = _watcher(storage, ch)

    def _boom(now):
        raise RuntimeError("poll exploded")

    monkeypatch.setattr(w, "_poll_inner", _boom)
    status = w.poll()

    assert status["poll_error"] == "poll exploded", status
    assert status.get("unknown") is True, (
        "a poll that never completed must not read as a confirmed "
        f"'nothing is unknown' classification: {status}"
    )


def test_a_failed_close_is_isolated_to_its_leg_and_does_not_stop_the_others():
    """#5191: one alert leg failing must not take down the rest of the poll.

    Two orgs are stale on poll 1 (both incidents open); both go fresh on poll 2,
    so BOTH resolve legs fire while every close raises. Per-leg containment
    attempts both closes — a block-level abort would stop after the first.

    Sibling order matters: the heartbeat and ``retry_pending`` still run AFTER the
    alert drive, so a real (non-alert) poll failure is not masked either.
    """
    ch = _CloseFailingChannels()
    storage = MemoryStorage()
    for team in ("team_a", "team_b"):
        _seed_archive(storage, team, 200)
        _seed_state(storage, team)
    w = _watcher(storage, ch, orgs=("team_a", "team_b"))

    w.poll()
    assert len(ch.issues) == 2, ch.issues

    for team in ("team_a", "team_b"):
        _seed_archive(storage, team, 0.5)
    status = w.poll()

    assert "poll_error" not in status, status
    assert ch.close_attempts == 2, (
        "each org's close leg must be attempted despite the first raising")
    assert len(ch.issues) == 2, "both incidents stay open"
    assert json.loads(storage.download(HEARTBEAT_KEY))["last_poll_at"]


def test_close_cooldown_on_the_vanished_graph_leg_is_a_logged_backoff(caplog):
    """#5191: the vanished-graph resolve leg uses the shared ``_alert_leg``.

    A ``CloseCooldown`` means "still open, backing off" — a NORMAL state, not a
    crash. Before the change this path's ad-hoc ``try/except`` logged it at ERROR
    with a full exception traceback, which read as a failure on the one path where
    that is the operator's only signal.

    The poll runs in GRACE so the alert drive is skipped and the only resolve legs
    are the vanished-graph ones — the assertion is therefore specific to this
    path, not satisfied by the drive.

    RED pre-change: ``logger.exception`` emits an ERROR record carrying
    ``exc_info`` for the ``team_a:vanished`` leg.
    """
    ch = _Channels()
    storage = MemoryStorage()
    _seed_archive(storage, "team_a", 2)      # fresh → no drive legs
    _seed_state(storage, "team_a")
    w = _watcher(storage, ch, grace_min=120)
    w._last_graph_keys = {"team_a", "team_a:vanished"}

    def _cooling(kind, team_id=""):
        raise CloseCooldown("still open, backing off")

    w._alerts.resolve_incident_state = _cooling  # type: ignore[method-assign]
    with caplog.at_level(logging.INFO, logger="tortoise.backup_watcher"):
        w.poll()

    assert "alert leg cooling down" in caplog.text, caplog.text
    assert "team_a:vanished" in caplog.text
    assert not [
        r for r in caplog.records if r.levelno >= logging.ERROR and r.exc_info
    ], "a cooldown is a backoff, not a crash"
    assert json.loads(storage.download(HEARTBEAT_KEY))["last_poll_at"]


# ── #3146: the recovery window through the watcher's resolve legs ───────────


def test_alert_leg_reports_a_kept_open_resolve_as_not_cleared():
    """#3146: a resolve that left the incident ON RECORD is NOT a success.

    The shrunken-universe callers (vanished graphs, departed orgs) retire a
    subject when the leg returns True, so a window-skipped resolve must return
    False — exactly like a raising close — or the incident is orphaned the
    moment the subject leaves the surface (the #3030 class). ``SKIPPED_FRESH``
    (the authority/freshness refusal) is the same fact and gets the same answer;
    ``RESOLVED`` and ``ABSENT`` mean nothing is owed.
    """
    from tortoise.alert_store import ResolveOutcome

    ch = _Channels()
    w = _watcher(MemoryStorage(), ch)

    class _FakeStore:
        def __init__(self, outcome):
            self.outcome = outcome

        def resolve_incident_state(self, kind, subject=""):
            return self.outcome

    for outcome, expected in (
        (ResolveOutcome.SKIPPED_WINDOW, False),
        (ResolveOutcome.SKIPPED_FRESH, False),
        (ResolveOutcome.RESOLVED, True),
        (ResolveOutcome.ABSENT, True),
    ):
        w._alerts = _FakeStore(outcome)
        assert w._alert_leg("resolve_incident", "STALE", "team_a") is expected, outcome


def test_recovery_window_keeps_a_vanished_graph_pending(monkeypatch):
    """#3146 acceptance, watcher side: two polls to close a real recovery.

    A graph that left the surface is resolved through the SAME window as any
    other healthy reading, and the failed (window-skipped) poll keeps the key
    in ``_last_graph_keys`` so the next poll re-includes it — otherwise the
    incident is orphaned, since the graph no longer appears anywhere else.
    """
    monkeypatch.delenv("ALERT_RECOVERY_STREAK", raising=False)
    ch = _Channels()
    storage = MemoryStorage()
    _seed_archive(storage, "team_a", 0.5)   # fresh → the poll itself is healthy
    _seed_state(storage, "team_a")
    w = _watcher(storage, ch)
    assert w._alerts.open_incident("STALE", "team_a:vanished") is True
    w._last_graph_keys = {"team_a:vanished"}

    w.poll()
    assert "team_a:vanished" in w._last_graph_keys, (
        "a window-skipped resolve must keep the key pending for the next poll")
    assert ch.issues, "the incident must still be open after one healthy poll"

    w.poll()
    assert "team_a:vanished" not in w._last_graph_keys
    assert ch.issues == {}, "the second consecutive healthy poll closes it"


def test_recovery_window_keeps_a_state_only_backup_set_missing_pending(monkeypatch):
    """#3146 acceptance, watcher side: the cross-poll diff retries too.

    ``BACKUP_SET_MISSING`` for a state-only org (present in the state bucket,
    absent from ``per_team``) is resolved ONLY by the cross-poll diff
    ``_last_backup_set_missing - cur_bsm`` — no other set contains the org, so
    a single window-skipped resolve would retire the subject and leave the
    incident open forever (the #3030 orphan class, one set over from the
    vanished-graph path). The failed poll must keep the org in the set so the
    next poll re-includes it; the declared window of 2 then closes it.
    """
    monkeypatch.delenv("ALERT_RECOVERY_STREAK", raising=False)
    ch = _Channels()
    storage = MemoryStorage()
    _seed_state(storage, "team_x")   # state present, no archives, not in census
    w = _watcher(storage, ch, orgs=())
    w.poll()
    assert any("BACKUP_SET_MISSING — team_x" in t for t in ch.issues.values())

    storage.delete("ops/teams/team_x/state.json")
    w.poll()
    assert "team_x" in w._last_backup_set_missing, (
        "a window-skipped resolve must keep the org pending for the next poll")
    assert ch.issues, "one healthy poll must not clear the incident"

    w.poll()
    assert "team_x" not in w._last_backup_set_missing
    assert ch.issues == {}, "the second consecutive healthy poll closes it"


def test_recovery_window_is_not_defeated_by_a_double_resolve(monkeypatch):
    """#3146: one poll credits ONE healthy observation, not two.

    An org that is in the census AND carried state appears in BOTH resolve
    universes (the positive `per_team` scan and the cross-poll diff). The store
    counts one healthy observation per resolve CALL, so two calls in one poll
    would reach a window of 2 on the FIRST healthy poll — the hysteresis
    defeating itself on exactly the orgs it guards. The two universes are
    unioned, so the subject is attempted once per poll.
    """
    monkeypatch.delenv("ALERT_RECOVERY_STREAK", raising=False)
    ch = _Channels()
    storage = MemoryStorage()
    _seed_state(storage, "team_a")   # state present, no archive yet
    w = _watcher(storage, ch, orgs=("team_a",))   # ...and in the census
    w.poll()
    assert any("BACKUP_SET_MISSING — team_a" in t for t in ch.issues.values())

    _seed_archive(storage, "team_a", 0.5)   # archives reappear → healthy
    w.poll()
    assert any("BACKUP_SET_MISSING — team_a" in t for t in ch.issues.values()), (
        "the first healthy poll must NOT close a window of 2 — a second "
        "resolve for the same org in the same poll would")

    w.poll()
    assert ch.issues == {}, "the second consecutive healthy poll closes it"


def test_recovery_window_is_not_defeated_by_a_not_eligible_double_resolve(monkeypatch):
    """#3146 (review P2): the `not_eligible` branch and the BSM block must not
    both credit a healthy observation for the same org in one poll.

    An org downgraded out of the eligible set IS a key of ``per_team`` (state
    ``not_eligible``) but is deliberately NOT in ``backup_set_missing``
    (``compute_status``: an ineligible org owes no archive), so it always lands
    in the BSM block's ``to_resolve`` while the ``not_eligible`` branch ALSO
    resolves ``BACKUP_SET_MISSING`` for it. Two resolve CALLS in one healthy
    poll credit two healthy observations, so the declared window of 2 closes on
    the FIRST healthy poll — the same double-credit the union fixed for the
    census∩carried org, one site over.

    The ``not_eligible`` branch owns this kind for such an org: it is the ONLY
    closer on a DEGRADED poll, where the whole BSM block is gated off behind
    ``r2_confirmed`` (see ``test_watcher_not_eligible_closes_preexisting_
    backup_set_missing``), and eligibility is a control-plane fact, not an R2
    measurement. So the BSM block must not resolve it a second time.
    """
    monkeypatch.delenv("ALERT_RECOVERY_STREAK", raising=False)
    ch = _Channels()
    storage = MemoryStorage()
    _seed_archive(storage, "team_other", 0.5)
    _seed_state(storage, "team_other")
    w = _watcher(storage, ch, orgs=("team_a", "team_other"),
                 eligible_provider=lambda: ["team_other"])
    w.poll()  # healthy poll: establishes the surface (team_a → not_eligible)
    assert ch.issues == {}
    assert w._last_status["per_team"]["team_a"] == "not_eligible"

    w._alerts.open_incident("BACKUP_SET_MISSING", "team_a")

    status = w.poll()
    assert status["per_team"]["team_a"] == "not_eligible"
    assert any("BACKUP_SET_MISSING — team_a" in t for t in ch.issues.values()), (
        "the first healthy poll must NOT close a window of 2 — a second "
        "resolve for the same not_eligible org in the same poll would")

    w.poll()
    assert ch.issues == {}, "the second consecutive healthy poll closes it"


# ── #9937: a half-written archive is not an AGE measurement ───────────────────
#
# Measured on the live tracker 2026-10-24T23:52Z (`daniel-ospina/tortoise`,
# `gh api search/issues` total_count — the number DRIFTS, re-measure it):
# **1,399** `[DR] STALE` issues, **34** open, ~10–19 filed and ~10–19 closed
# per day. Two generations: 721 were filed by the DRIVER (`app/github-actions`,
# carrying a measured age — the per-tenant cardinality #4994 pooled into
# `POOL_STALE`), and 678 by the WATCHER since #4994 landed (2026-09-24), whose
# body is `Detail: {}` and whose title is an opaque org id.
#
# One org (`0902a99e…`) holds **11 issues over 27 days for one unchanged
# condition**, alternating with 3–5 second hand-offs:
#   #6015 NEVER 09-28T07:16:17 → closed 10-01T02:51:40
#   #6827 STALE 10-01T02:51:43 → closed 10-01T03:03:23
#   #6832 NEVER 10-01T03:03:26 → closed 10-02T17:32:29
#   #6965 STALE 10-02T17:32:33 → … → #7717 NEVER 10-08T11:44:56 (still open)
# Each transition closes one kind and FILES THE OTHER as a new issue.
#
# The mechanism, end to end:
#   * `create_backup` uploads `dump.enc` FIRST and `manifest.json` LAST
#     (#5062 review F3), so between a dump starting and its manifest landing
#     the org prefix is non-empty with no manifest (a guard-rejected archive is
#     deleted again afterwards, with its manifest present, so that is not the
#     window);
#   * `_default_graph_newest` only reads `/manifest.json`, so that window has
#     `newest is None` — no timestamp was measured at all;
#   * `compute_status` nevertheless classified it `stale`, i.e. it asserted
#     "the newest archive is older than the threshold" about an archive whose
#     age was never measured, while the next poll (prefix gone) said `never`.
#
# `stale` is an AGE claim, so the confirmed-listing arm may only reach it from a
# measured age — the rule the per-graph twin already applies (#2313, #2374).


def _seed_partial_archive(storage, team: str, hours_ago: float = 0.1) -> str:
    """The MID-SWEEP key shape: `dump.enc` uploaded, `manifest.json` not yet."""
    ts = _ts(hours_ago)
    key = (f"{ts.strftime('%Y%m%dT%H%M%S')}{ts.microsecond // 1000:03d}Z_"
           f"{secrets.token_hex(4)}")
    storage.upload(f"backups/{team}/{key}/dump.enc", b"x")
    return f"{team}/{key}"


def test_status_newest_none_on_a_confirmed_listing_is_never_not_stale():
    """A listing that ANSWERED and found no default manifest measured no age.

    `stale` asserts an age over the threshold; nothing was measured, so the
    honest class is the absence it actually observed. This is the per-graph
    twin's rule applied to the per-org table (#2313)."""
    s = _status(orgs=["team_a"], r2_orgs=["team_a"], state_orgs=[],
                newest_ts_by_org={})
    assert s["per_team"]["team_a"] == "never"


def test_status_newest_none_on_a_degraded_listing_stays_stale():
    """The counterpart, and the reason this cannot be a blanket re-label: on a
    degraded poll the prefix list IS the census/cache, so a cache miss is not a
    measurement and must never fabricate `NEVER_BACKED_UP` (#3658 — see
    `test_watcher_degraded_poll_does_not_resolve_a_real_never_incident`)."""
    s = _status(orgs=["team_a"], r2_orgs=["team_a"], state_orgs=[],
                newest_ts_by_org={}, r2_ok=False)
    assert s["per_team"]["team_a"] == "stale"


def test_a_mid_sweep_archive_does_not_refile_a_new_issue_for_one_unchanged_org():
    """THE GRAIN PIN: one org, one unchanged condition, ONE issue — the same
    issue number, across the whole sweep window.

    Pre-fix this test fails on the issue NUMBER, not the count: poll 2 read
    `stale`, so it resolved `NEVER_BACKED_UP` and filed a *new* `STALE` issue
    (the sentinel was deleted with the resolve), and poll 3 resolved that and
    re-filed `NEVER_BACKED_UP`. At each step one issue is open, which is why the
    open count looked stable while the tracker filled with over a thousand.
    """
    ch = _Channels()
    storage = MemoryStorage()
    w = _watcher(storage, ch)

    w.poll()                      # no archive anywhere → NEVER_BACKED_UP
    assert sorted(ch.issues.values()) == ["[DR] NEVER_BACKED_UP — team_a"], ch.issues
    first = list(ch.issues)

    _seed_partial_archive(storage, "team_a")   # the sweep's mid-flight window
    status = w.poll()
    assert status["per_team"]["team_a"] == "never", status["per_team"]
    assert list(ch.issues) == first, (
        "a half-written archive is not a new incident state — resolving and "
        f"re-filing here is the flood (#5047): {ch.issues}")

    for k in list(storage.list("backups/team_a/")):   # the sweep deletes it
        storage.delete(k)
    w.poll()
    assert list(ch.issues) == first, ch.issues


def test_a_confirmed_no_manifest_org_that_HAS_state_is_not_called_never():
    """The three-way split on `newest is None` must not collapse case 3 into
    `never`: team state is written only after a SUCCESSFUL dump (#2374), so
    "never backed up" is false for an org that has state — what is missing is
    the archive SET, and since #9938 this table NAMES it: the class is
    `backup_set_missing` (the twin's, #2374) and BACKUP_SET_MISSING is the kind
    that is filed for it — not `stale`, which was an age claim about an archive
    nobody measured an age for."""
    ch = _Channels()
    storage = MemoryStorage()
    _seed_state(storage, "team_a")                 # a dump succeeded once
    _seed_partial_archive(storage, "team_a")       # …and the prefix survives
    w = BackupWatcher(
        storage, _store(ch),
        org_provider=lambda: ["team_a"],
        state_reader=lambda t: {"last_backup_at": "2026-01-01"},
        driver_heartbeat_reader=lambda: {},
        stale_threshold_min=90, driver_down_threshold_min=240,
        grace_min=0, now=lambda: FIXED,
    )
    status = w.poll()
    assert status["per_team"]["team_a"] == "backup_set_missing", status["per_team"]
    assert status["backup_set_missing"] == ["team_a"], status
    assert not any("NEVER_BACKED_UP" in t for t in ch.issues.values()), ch.issues
    # EXACTLY ONE incident, of the kind that names the condition: `stale` is gone
    # (it was a false age claim) and no second kind is open for the same org
    # (#3294: exactly the incidents matching the classification are open).
    assert list(ch.issues.values()) == ["[DR] BACKUP_SET_MISSING — team_a"], ch.issues
    # …and the filed payload must not send the triager to R2 connectivity: this
    # poll's listing DID answer, so the absence is a missing archive SET, not a
    # cache miss. (Two different absences must not share one string.)
    (body,) = (ch.bodies[n] for n in ch.issues)
    assert "CONFIRMED listing" in body, body
    assert "cache miss" not in body, body
    # …and it publishes NO age for an ABSENCE: the issue TITLE is rendered from
    # `age`/`age_minutes` (`alert_store._title`), so a stray age-like key here
    # would change the adoption contract's title shape while the row still read
    # as "no age". Asserted over EVERY age-prefixed key, not just the two the
    # title reads: the mutation pass measured that `"age_min": 0` left this
    # whole file GREEN under a check of `age`/`age_minutes` alone.
    detail = json.loads(body.split("```")[1])
    assert not [k for k in detail if k.startswith("age")], detail
    # …and it names EVERY arm that can close it — a list of some closers reads as
    # exhaustive, so an issue that closed for an unlisted reason makes the watcher
    # look like it lies.
    assert "IN FLIGHT" in body, body          # the benign cause leads
    assert "merely REAPPEARS without a manifest is still not a measurement" in body, body
    # …and it says which arm is NOT one: the `per_team` census, which re-lists
    # a state-only org regardless of census membership
    # (`test_watcher_census_shrink_does_not_falsely_resolve_backup_set_missing`).
    assert "NOT a closer" in body, body
    assert "leaving the `per_team` CENSUS" in body, body
    assert "the class is then `never`" in body, body
    # `not_eligible` is a SHIPPED closer for this exact arm too — the branch at
    # `_drive_alerts`'s `not_eligible` leg resolves KIND_BACKUP_SET_MISSING, and
    # on a DEGRADED poll it is the only closer (`test_watcher_not_eligible_
    # closes_preexisting_backup_set_missing`). A closers list that omits it reads
    # as exhaustive (#9940), so an incident closed by the org leaving the DR
    # surface looks like the watcher invented a resolve.
    assert "the class becomes `not_eligible`" in body, body
    assert "(the org left the DR surface: this closes and NOTHING is opened)" in body, body
    # …and it names the ONE sub-case of "the state disappears" where nothing is
    # filed at all: an arm-(i) org that has ALREADY left the census has no
    # `per_team` key, so the cross-poll diff is the only closer
    # (`test_watcher_backup_set_missing_closes_when_the_state_disappears` pins
    # that end to end). Unqualified, the sentence claimed `never` +
    # NEVER_BACKED_UP for an org the code computes no class for (#9938 round 8).
    assert "ALREADY outside the census" in body, body
    assert "no `per_team` key at all" in body, body
    # …and the diff it names as that closer is IN-PROCESS, so after a restart the
    # subject is tracked nowhere and the incident strands
    # (`test_arm_i_outside_census_set_is_STRANDED_across_a_watcher_restart`
    # measures that stranding). An unqualified "simply resolves" promised a
    # close the code cannot deliver for a restarted watcher (#9938 round 8).
    assert "IN-PROCESS register" in body, body
    assert "MANUAL close" in body, body
    # The two-mechanism split at the end of that clause is drawn on WHICH
    # exclusion applies, and #15104 changed the answer for one of the two: an org
    # the census still names but the eligible set does not reads `not_eligible`,
    # while an org with NO control-plane row whose R2 prefix survives now reads
    # `departed` (the eligibility bypass in `compute_status` means it no longer
    # falls into `not_eligible`). Both carry a `per_team` key — `compute_status`
    # loops over `set(orgs + r2_orgs)` — so both are excluded from the cross-poll
    # diff. Pinned separately because "no `per_team` key at all" already appears
    # in the TRUE arm-(i) sub-case above, so the old pin could not tell the two
    # clauses apart.
    assert "resolved by that branch" in body, body
    assert "resolved by the `departed` branch" in body, body
    assert "absent from BOTH surfaces" in body, body


def test_watcher_arm_ii_missing_set_closes_when_its_state_disappears():
    """The `closes_when` payload enumerates three sub-cases of "the team state
    disappears", so each is MEASURED here rather than asserted as prose (#9938
    round 8).

    Arm (ii) — state + a live prefix + no manifest — becomes `never` once the
    state goes (a CONFIRMED listing still finds no manifest, so nothing ever
    dumped), which is what the payload says. NEVER_BACKED_UP is then the only
    kind open, and the set is closed by the cross-poll diff: the `never` arm
    resolves STALE/METADATA_LOST only, so this kind gets exactly ONE resolve
    ATTEMPT in the poll that closes it (#3146: the store counts one healthy
    observation per call, so a second attempt in the same poll would close on
    the first healthy poll and defeat the window). Asserted on the watcher's own
    decision point, not on the store's reaction, for the same reason the
    `stamp_missing` test spies its leg.
    """
    ch = _Channels()
    storage: MemoryStorage = MemoryStorage()
    _seed_state(storage, "team_a")
    _seed_partial_archive(storage, "team_a")
    w = _watcher(storage, ch)
    first = w.poll()
    assert first["per_team"]["team_a"] == "backup_set_missing", first["per_team"]
    assert list(ch.issues.values()) == ["[DR] BACKUP_SET_MISSING — team_a"], ch.issues

    legs: list[tuple[str, str]] = []
    real_leg = w._alert_leg

    def _spy(op, kind, subject="", detail=None):
        legs.append((op, kind))
        return real_leg(op, kind, subject, detail)

    w._alert_leg = _spy  # type: ignore[method-assign]
    # The STATE disappears — modelled as a FRESH surface carrying exactly the new
    # key set (the partial archive survives, the state file does not), not by
    # removing a key in place: an untyped `.delete` receiver is ratcheted by
    # `tools/sdk_privatise.py` on the required `surface-guard` check. The alert
    # store keeps ITS storage, so the dedup sentinel and this process's carried
    # register are untouched — which is what the resolve below depends on.
    stateless = MemoryStorage()
    _seed_partial_archive(stateless, "team_a")
    w._storage = stateless
    second = w.poll()
    assert second["per_team"]["team_a"] == "never", second["per_team"]
    assert second["backup_set_missing"] == [], second["backup_set_missing"]
    assert list(ch.issues.values()) == ["[DR] NEVER_BACKED_UP — team_a"], ch.issues
    bsm_resolves = [1 for op, kind in legs
                    if op == "resolve_incident" and kind == "BACKUP_SET_MISSING"]
    assert len(bsm_resolves) == 1, legs


def test_status_confirmed_state_org_without_manifest_is_backup_set_missing():
    """The compute_status arm of #9938, at the table level: state + prefix + no
    manifest is the archive-set class, in BOTH the ``per_team`` table and the
    kind's census — the census is what makes one block own the open AND the
    resolve."""
    s = _status(orgs=["team_a"], r2_orgs=["team_a"], state_orgs=["team_a"],
                newest_ts_by_org={})
    assert s["per_team"]["team_a"] == "backup_set_missing", s["per_team"]
    assert s["backup_set_missing"] == ["team_a"], s["backup_set_missing"]

    # …and the DEGRADED poll keeps the pre-existing `stale` cache-miss label: a
    # cache miss is not a measurement, so it may not assert the set is missing.
    degraded = _status(orgs=["team_a"], r2_orgs=["team_a"],
                       state_orgs=["team_a"], newest_ts_by_org={}, r2_ok=False)
    assert degraded["per_team"]["team_a"] == "stale", degraded["per_team"]
    assert degraded["backup_set_missing"] == [], degraded["backup_set_missing"]

    # …and arm (i) is ``never`` only while the org is STILL in ``orgs``: outside
    # the census the kind's census still lists the subject, but ``per_team``
    # carries NO key at all (the class table's row-5 qualifier — without it the
    # row reads as ``never`` for a state-only org that left the census; the
    # incident stays open there, pinned end-to-end by
    # `test_watcher_census_shrink_does_not_falsely_resolve_backup_set_missing`).
    outside = _status(orgs=[], r2_orgs=[], state_orgs=["team_a"],
                      newest_ts_by_org={})
    assert outside["per_team"] == {}, outside["per_team"]
    assert outside["backup_set_missing"] == ["team_a"], outside["backup_set_missing"]


def test_watcher_state_plus_prefix_gone_manifest_is_one_incident_not_two():
    """#9938, the transition that used to report two conditions for one org.

    A measured-stale org whose manifest disappears (bulk prune: `dump.enc`
    survives, the manifest does not) is a missing archive SET, not an age. The
    class change must close STALE and open BACKUP_SET_MISSING, leaving EXACTLY
    one incident — the old code kept the STALE arm's label and never opened the
    kind that names the condition."""
    ch = _Channels()
    storage = MemoryStorage()
    _seed_archive(storage, "team_a", 200)  # a real measured age: stale
    _seed_state(storage, "team_a")
    w = _watcher(storage, ch)
    status = w.poll()
    assert status["per_team"]["team_a"] == "stale", status["per_team"]
    assert list(ch.issues.values()) == ["[DR] STALE — team_a"], ch.issues

    # The manifest is pruned and `dump.enc` survives, so the prefix stays
    # listed: model that as a fresh surface rather than removing keys (an
    # untyped `.delete` receiver is ratcheted by `tools/sdk_privatise.py`). The
    # alert store keeps ITS storage, so the dedup sentinel — the thing that
    # decides whether a re-file is possible — is carried across, the whole point.
    pruned = MemoryStorage()
    _seed_state(pruned, "team_a")
    _seed_partial_archive(pruned, "team_a")
    w._storage = pruned
    status = w.poll()
    assert status["per_team"]["team_a"] == "backup_set_missing", status["per_team"]
    assert list(ch.issues.values()) == [
        "[DR] BACKUP_SET_MISSING — team_a"], ch.issues


def test_watcher_state_plus_prefix_no_manifest_round_trip_does_not_refile():
    """#9938 indicator 3 — the round trip, asserted at EVERY poll.

    `state + prefix + no manifest` -> `state + prefix + fresh manifest`: the
    open-incident set must match the state at each step, with NO resolve-then-
    refile pair (resolving deletes the dedup sentinel, so a flip files a new
    issue every window — the flood class #5047/#9937 removed for stateless
    orgs)."""
    ch = _Channels()
    storage = MemoryStorage()
    _seed_state(storage, "team_a")
    _seed_partial_archive(storage, "team_a")
    w = _watcher(storage, ch)

    s1 = w.poll()
    assert s1["per_team"]["team_a"] == "backup_set_missing", s1["per_team"]
    first = list(ch.issues)
    assert [ch.issues[n] for n in first] == ["[DR] BACKUP_SET_MISSING — team_a"]

    # A second poll of the SAME state is idempotent: no re-file, no resolve.
    w.poll()
    assert list(ch.issues) == first, ch.issues

    # …and the manifest lands: the class is healthy, the incident closes, and
    # NOTHING new is filed.
    _seed_archive(storage, "team_a", 0.5)
    s3 = w.poll()
    assert s3["per_team"]["team_a"] == "ok", s3["per_team"]
    assert s3["backup_set_missing"] == [], s3["backup_set_missing"]
    assert ch.issues == {}, ch.issues
    # exactly one resolve push for the one incident — not a resolve/refile pair
    assert sum("resolved" in t.lower() for t in ch.telegram) == 1, ch.telegram


def test_watcher_stamp_missing_does_not_resolve_a_stale_it_never_measured():
    """#9938 indicator 2 — a class change is not a freshness reading.

    `stamp_missing` is computed AFTER the age classification and OVERRIDES it, so
    a stale-AND-stateless org arrives in that arm carrying its OLD archive. The
    arm used to resolve STALE off the class change — closing a live age incident
    having measured nothing (#9937/#9940's rule). It now closes only on a
    MEASURED fresh archive."""
    ch = _Channels()
    storage = MemoryStorage()
    _seed_archive(storage, "team_a", 200)   # old archive …
    _seed_state(storage, "team_a")          # … and state: stale
    clock = [FIXED]
    w = _watcher(storage, ch, now_fn=lambda: clock[0])
    status = w.poll()
    assert status["per_team"]["team_a"] == "stale", status["per_team"]
    assert any("STALE — team_a" in t for t in ch.issues.values()), ch.issues

    # Spy on the watcher's OWN decision point as well as its outcome: the
    # invariant is that the STALE resolve is not even ATTEMPTED, so the
    # assertion holds at the mechanism and not only at the store's reaction.
    legs: list[tuple[str, str]] = []
    real_leg = w._alert_leg

    def _spy(op, kind, subject="", detail=None):
        legs.append((op, kind))
        return real_leg(op, kind, subject, detail)

    w._alert_leg = _spy  # type: ignore[method-assign]

    # The team mirror disappears. The class becomes `stamp_missing`, which
    # OVERRIDES the age — but the archive above is STILL 200m old, so the STALE
    # is still true and must survive. (A fresh surface, not an untyped
    # `.delete` receiver, which `tools/sdk_privatise.py` ratchets.)
    without_state = MemoryStorage()
    _seed_archive(without_state, "team_a", 200)
    w._storage = without_state
    status = w.poll()
    assert status["per_team"]["team_a"] == "stamp_missing", status["per_team"]
    assert ("resolve_incident", "STALE") not in legs, (
        f"a class change may not close a STALE nobody re-measured: {legs}")
    assert any("STALE — team_a" in t for t in ch.issues.values()), (
        "a class change may not close a STALE nobody re-measured", ch.issues)
    assert any("METADATA_LOST — team_a" in t for t in ch.issues.values()), ch.issues

    # A FRESH archive lands (still no state): now the age WAS measured, so the
    # STALE closes — via the measurement, not via the class.
    fresh = MemoryStorage()
    _seed_archive(fresh, "team_a", 0.5)
    w._storage = fresh
    status = w.poll()
    assert status["per_team"]["team_a"] == "stamp_missing", status["per_team"]
    assert not any("STALE" in t for t in ch.issues.values()), ch.issues
    assert any("METADATA_LOST — team_a" in t for t in ch.issues.values()), ch.issues


def test_measured_fresh_lets_a_simulate_drill_win_the_newest_selection():
    """`_measured_fresh` mirrors `compute_status`'s simulate rule, or a drill can
    pass itself off as freshness.

    `compute_status` lets a non-expired `ops/simulate` object WIN the newest
    selection whenever it is older than the real archive
    (`if simulate_age is not None and simulate_age < newest`), because a drill
    forges the AGE, not the archive. The #9938 gate that closes STALE only on a
    measurement must use the SAME rule — otherwise a watcher whose real archive
    is fresh would let a simulated 200m drill close a real age incident. The
    mutation pass measured that deleting the selection line left this whole file
    GREEN, so the claim was unpinned.

    RED mutation: drop `if simulate_age is not None and simulate_age < newest:
    newest = simulate_age` from `_measured_fresh` → the drill case returns True
    and the first assertion fails.
    """
    ch = _Channels()
    w = _watcher(MemoryStorage(), ch)
    fresh = FIXED - timedelta(minutes=10)
    drill = FIXED - timedelta(minutes=200)
    org = "team_a"

    # The drill is OLDER than the real archive, so it wins selection: not fresh.
    assert w._measured_fresh(org, {org: fresh}, FIXED, drill) is False, (
        "a simulated old age must not be mistaken for a measured-fresh archive")
    # No drill: the measured 10m archive is fresh.
    assert w._measured_fresh(org, {org: fresh}, FIXED, None) is True
    # The drill is NEWER than the archive, so `simulate_age < newest` is false and
    # the real (old) measurement decides.
    assert w._measured_fresh(
        org, {org: FIXED - timedelta(minutes=200)}, FIXED,
        FIXED - timedelta(minutes=10)) is False
    # No measurement at all is never fresh, whatever the drill says.
    assert w._measured_fresh(org, {}, FIXED, drill) is False


def test_a_degraded_poll_files_no_new_stale_for_an_unmeasured_org():
    """The open side of an UNMEASURED `stale` (the sibling of #3658's resolve
    side). On a degraded poll `compute_status` substitutes `r2_orgs = orgs`, so
    every no-archive org lands in the cache-miss `stale` arm — and opening STALE
    off that filed a NEW issue per org per R2 blip for a condition nobody
    measured. Nothing is silenced: the pool kinds are the incidents for that
    poll (asserted below)."""
    ch = _Channels()
    storage = MemoryStorage()
    w = _watcher(storage, ch)
    w.poll()                                    # no archive → NEVER_BACKED_UP
    assert sorted(ch.issues.values()) == ["[DR] NEVER_BACKED_UP — team_a"], ch.issues
    before = list(ch.issues)

    w._storage = _R2Unreachable()
    status = w.poll()
    assert status["per_team"]["team_a"] == "stale", status["per_team"]  # cache-miss label stands
    # `_Channels` allocates increasing keys, so a NEWLY filed issue is appended:
    # the ONLY new key this poll may add is R2_DOWN (the outage's own kind).
    added = set(ch.issues) - set(before)
    assert [ch.issues[n] for n in added] == ["[DR] R2_DOWN"], (
        "a degraded poll must file the outage's own kind and nothing else — it "
        f"must not file a STALE it never measured: {ch.issues}")
    assert set(before) <= set(ch.issues), (
        f"nothing was cleared either: {ch.issues}")
    assert not any("STALE" in t for t in ch.issues.values()), ch.issues


def test_a_measured_stale_org_keeps_its_incident_across_a_degraded_poll():
    """The counterpart: an org measured stale BEFORE the outage keeps its open
    STALE (no fabricated resolve). The degraded poll DOES add the kind that
    measures the outage itself — `R2_DOWN` — which is the point: the pool kind
    carries the outage, so no per-org age claim has to be invented."""
    ch = _Channels()
    storage = MemoryStorage()
    _seed_archive(storage, "team_a", 200)
    _seed_state(storage, "team_a")
    w = _watcher(storage, ch)
    w.poll()
    assert len(ch.issues) == 1 and "STALE" in next(iter(ch.issues.values()))
    before = list(ch.issues)

    w._storage = _R2Unreachable()
    w.poll()
    stale_titles = [t for t in ch.issues.values() if "STALE" in t]
    assert stale_titles == ["[DR] STALE — team_a"], ch.issues
    assert set(before) <= set(ch.issues), ch.issues
    added = set(ch.issues) - set(before)
    assert [ch.issues[n] for n in added] == ["[DR] R2_DOWN"], (
        "the outage's own incident files and nothing else, so the per-org gate "
        f"silences nothing: {ch.issues}")


def test_a_degraded_poll_after_a_fresh_reading_still_files_the_age_it_measured():
    """The `or` in the open gate — the half no other test reaches.

    A degraded poll keeps the last CONFIRMED measurement, so it can still say
    "this archive is old" with evidence. Gating the open on `r2_confirmed` alone
    (which mutation M2 does) leaves the already-open case green, because nothing
    resolves it — but a FRESH org whose listing then fails past the threshold
    would go unreported for the whole outage. This test starts from `ok` and flips
    the listing, which is the only path that distinguishes the two.
    """
    ch = _Channels()
    storage = MemoryStorage()
    _seed_archive(storage, "team_a", 1)            # 60m at FIXED → `ok`
    _seed_state(storage, "team_a")
    w = _watcher(storage, ch)
    assert w.poll()["per_team"]["team_a"] == "ok"
    assert not ch.issues, ch.issues

    w._now = lambda: FIXED + timedelta(hours=2)    # the cached reading is now 180m
    w._storage = _R2Unreachable()
    status = w.poll()
    assert status["per_team"]["team_a"] == "stale", status["per_team"]
    stale = [n for n, t in ch.issues.items() if "STALE" in t]
    assert len(stale) == 1, ch.issues
    detail = json.loads(ch.bodies[stale[0]].split("```")[1])
    assert detail["age_min"] == 180, detail        # the CONFIRMED reading, aged
    # …and it must NOT present that as an exact this-poll measurement: a newer
    # archive may have landed unobserved, so the age may OVERSTATE the staleness.
    assert detail["age_is_upper_bound"] is True, detail
    assert "did NOT answer" in detail["measurement"], detail
    assert "OVERSTATE" in detail["measurement"], detail


def test_stale_filing_carries_the_measurement_that_justified_it():
    """#5047's diagnostic-payload symptom: `Detail: {}` made the watcher's per-org
    filings unassessable — no age, no archive, no close condition."""
    ch = _Channels()
    storage = MemoryStorage()
    _seed_archive(storage, "team_a", 200)   # 200h = 12000 min
    _seed_state(storage, "team_a")
    w = _watcher(storage, ch)

    w.poll()
    (body,) = (ch.bodies[n] for n in ch.issues)
    assert "**Detail:** ```{}" not in body, body
    assert '"age_min": 12000' in body, body
    assert '"newest_default_archive": "' in body, body
    assert '"stale_threshold_min": 90' in body, body
    assert '"closes_when": "' in body, body
    # The close condition names EVERY shipped arm — the measured reading, the
    # class change (#3294), `not_eligible` (which opens nothing) and the
    # universe-shrink — plus the recovery window, so a triager is not told that a
    # class change cannot close it when the `never` arm can, and not told a
    # successor incident exists for a downgraded org when none is filed.
    assert "a default-graph archive is MEASURED no older than" in body, body
    assert "opens the matching kind (#3294" in body, body
    # …and the class list names BOTH kinds #9938 added to it, and states that the
    # METADATA_LOST close is CONDITIONAL on a measurement — that class overrides
    # the age, so a class change alone is not a freshness reading. Both
    # sentences shipped unpinned: the mutation pass measured that deleting
    # either one left this whole file GREEN.
    assert "METADATA_LOST / BACKUP_SET_MISSING" in body, body
    assert "closes this one only when the same poll MEASURED an archive fresh" in body, body
    assert "this closes and NOTHING is opened" in body, body
    assert "universe-shrink: the subject is gone" in body, body
    assert "consecutive confirming poll(s) before it is applied" in body, body
    # ⚠️ The window clause is CONDITIONAL, and this fixture pins the window to 1
    # (#3146's "clear now" lever) — so the self-contradicting "held for 1 poll …
    # never clears on one poll" must NOT appear. It shipped once and nothing
    # noticed; `test_the_close_window_clause_can_state_the_declared_window`
    # covers the other direction.
    assert "never clears" not in body, body
    # …and this is a CONFIRMED measured reading, so its measurement must say so
    # rather than reusing the degraded/cache-miss text (a false statement there
    # was green until this assertion existed).
    assert "CONFIRMED listing found this org's newest" in body, body
    # …and it must not borrow the ABSENCE branch's text either (the negative form
    # of that sentence is "not a cache miss", so match on the absence claims).
    detail = json.loads(body.split("```")[1])
    assert "may OVERSTATE" not in detail["measurement"], detail
    assert "did NOT answer" not in detail["measurement"], detail


def test_a_simulated_stale_files_the_DRILL_as_the_trigger_not_a_fake_archive():
    """An `ops/simulate` drill forces the class without touching the archive. The
    payload must not publish the simulated timestamp as `newest_default_archive`:
    a triager would search `backups/` for a key that never existed and conclude
    the freshness scan is broken — the same "a value nobody measured" defect this
    change removes, re-introduced by its own diagnostic."""
    ch = _Channels()
    storage = MemoryStorage()
    _seed_archive(storage, "team_a", 1)            # REAL archive: fresh
    _seed_state(storage, "team_a")
    # The drill object `_simulate_age` reads: an OLD age_ts, not yet expired.
    storage.upload("ops/simulate/default.json", json.dumps({
        "age_ts": _ts(200).isoformat(),
        "expires_at": (FIXED + timedelta(hours=1)).isoformat(),
    }).encode())
    w = _watcher(storage, ch, simulate_enabled=True)

    status = w.poll()
    assert status["per_team"]["team_a"] == "stale", status["per_team"]
    (body,) = (ch.bodies[n] for n in ch.issues)
    detail = json.loads(body.split("```")[1])
    assert detail["simulated"] is True, detail
    assert "simulated_age" in detail, detail
    # The PUBLISHED value, not just the key: a field whose name states a unit that
    # nothing checks can silently become seconds (mutation G3 was green).
    assert detail["simulated_age_min"] == 12000, detail   # the drill's _ts(200)
    # The real archive is what is published, with its REAL age (1h)…
    assert detail["newest_default_archive"] != detail["simulated_age"], detail
    assert detail["age_min"] == 60, detail
    # …and the body says a drill, not an outage, is the trigger.
    assert "ops/simulate" in detail["measurement"], detail
    assert "the drill ends" in detail["closes_when"], detail


class _ToggledBackups(MemoryStorage):
    """The DR archive listing fails only when told to, while `ops/simulate/` keeps
    answering — two separate `list()` calls, so one prefix can be denied alone."""

    def __init__(self):
        super().__init__()
        self.fail_backups = False

    def list(self, prefix):
        if self.fail_backups and prefix.startswith("backups/"):
            raise ConnectionError("503 SlowDown")
        return super().list(prefix)


def test_a_degraded_poll_says_UPPER_bound_EVEN_when_a_drill_is_the_trigger():
    """The degraded qualifier must be independent of WHICH trigger fired. The
    drill branch used to be an `elif`, so an unconfirmed poll carrying a live
    simulate object published the cached age as an exact measurement — the same
    "blind reading presented as measured" class, one branch over."""
    ch = _Channels()
    storage = _ToggledBackups()
    _seed_archive(storage, "team_a", 1)            # 60m — fresh, and confirmed once
    _seed_state(storage, "team_a")
    w = _watcher(storage, ch, simulate_enabled=True)
    # Poll 1 is healthy, so nothing is filed and the drill's payload is observed
    # on its FIRST filing — the store adopts an existing issue instead of
    # rewriting its body, so a body can only be read from a new filing.
    assert w.poll()["per_team"]["team_a"] == "ok"
    assert not ch.issues, ch.issues

    storage.upload("ops/simulate/default.json", json.dumps({
        "age_ts": _ts(200).isoformat(),
        "expires_at": (FIXED + timedelta(hours=1)).isoformat(),
    }).encode())
    storage.fail_backups = True                    # `backups/` now fails too
    w.poll()

    stale = [n for n, t in ch.issues.items() if "STALE" in t]
    assert len(stale) == 1, ch.issues            # plus the outage's own R2_DOWN
    detail = json.loads(ch.bodies[stale[0]].split("```")[1])
    assert detail["simulated"] is True, detail
    assert detail["age_is_upper_bound"] is True, detail
    assert "did NOT answer" in detail["measurement"], detail


def test_the_close_window_clause_can_state_the_declared_window(monkeypatch):
    """The other direction of the conditional clause. At the DECLARED window (2)
    the payload says a single poll cannot clear it — a claim that is TRUE there and
    false at `ALERT_RECOVERY_STREAK=1`, so one fixture asserting only its absence
    would leave the sentence deletable."""
    monkeypatch.delenv("ALERT_RECOVERY_STREAK", raising=False)
    ch = _Channels()
    storage = MemoryStorage()
    _seed_archive(storage, "team_a", 200)
    _seed_state(storage, "team_a")
    w = _watcher(storage, ch)
    w.poll()
    (body,) = (ch.bodies[n] for n in ch.issues)
    assert "held for 2 consecutive confirming poll(s)" in body, body
    assert "so a single poll never clears this." in body, body


def test_a_payload_less_leg_keeps_the_two_argument_call_shape():
    """`_alert_leg` must not widen every leg's call shape: a store whose
    `open_incident(kind, subject)` takes exactly two positional parameters would
    raise a TypeError INSIDE the per-leg `except`, which logs and drops the leg
    while the heartbeat stays healthy — i.e. a silent, all-kinds alert outage."""
    calls = []

    class _TwoArgStore:
        def open_incident(self, kind, subject):   # no third parameter, on purpose
            calls.append((kind, subject))

        def resolve_incident(self, kind, subject):
            return False

    ch = _Channels()
    storage = MemoryStorage()
    w = _watcher(storage, ch)
    w._alerts = _TwoArgStore()
    assert w._alert_leg("open_incident", "R2_DOWN") is True
    assert calls == [("R2_DOWN", "")], calls


def test_a_drill_NEWER_than_a_stale_archive_is_not_named_as_the_trigger():
    """`compute_status` takes the OLDEST of {newest archive, drill} (newest-primary
    by age), so a drill that is NEWER than a genuinely stale archive is not what
    made the org stale. The payload must not tell a triager a drill caused it —
    mutation `simulate_age is not None` (dropping the `< newest` half) stayed green
    because only the drill-wins direction had a test."""
    ch = _Channels()
    storage = MemoryStorage()
    _seed_archive(storage, "team_a", 200)          # 200h: genuinely stale
    _seed_state(storage, "team_a")
    storage.upload("ops/simulate/default.json", json.dumps({
        "age_ts": _ts(1).isoformat(),              # 1h: NEWER than the archive
        "expires_at": (FIXED + timedelta(hours=1)).isoformat(),
    }).encode())
    w = _watcher(storage, ch, simulate_enabled=True)
    assert w.poll()["per_team"]["team_a"] == "stale"

    (body,) = (ch.bodies[n] for n in ch.issues)
    detail = json.loads(body.split("```")[1])
    assert "simulated" not in detail, detail
    assert "FORCED BY" not in detail["measurement"], detail
    assert detail["age_min"] == 12000, detail      # the archive's own age


def test_the_reported_age_does_not_floor_below_the_threshold():
    """`compute_status` compares the FLOAT age, so an archive 90m30s old is OVER a
    90m threshold. Flooring the reported minutes to 90 would print a body whose
    own two numbers say the condition is not met — a self-refuting issue."""
    ch = _Channels()
    storage = MemoryStorage()
    _seed_archive(storage, "team_a", 1.5)          # 90m before FIXED
    _seed_state(storage, "team_a")
    # Poll 30s after the archive landed, with an archive 90m30s old: over the 90m
    # threshold, so it MUST file — and must not print 90 beside a 90 threshold.
    w = _watcher(storage, ch, now_fn=lambda: FIXED + timedelta(seconds=30))
    assert w.poll()["per_team"]["team_a"] == "stale"
    (body,) = (ch.bodies[n] for n in ch.issues)
    detail = json.loads(body.split("```")[1])
    assert detail["age_min"] == 91, detail          # 90.5 min -> rounds UP
    assert detail["stale_threshold_min"] == 90, detail


def test_stale_payload_does_not_change_the_title_shape():
    """The title SHAPE is the adoption contract (`incident_title_matches`), so a
    diagnostic field must not reach it: a resolver that cannot re-find the issue
    it filed duplicates it. `alert_store._title` renders `detail["age"]` /
    `detail["age_minutes"]` into the title, which is exactly why the payload
    uses `age_min` / `age_human`."""
    from tortoise.github_issue import incident_title_matches

    ch = _Channels()
    storage = MemoryStorage()
    _seed_archive(storage, "team_a", 200)
    _seed_state(storage, "team_a")
    w = _watcher(storage, ch)

    w.poll()
    (title,) = ch.issues.values()
    assert title == "[DR] STALE — team_a", title
    assert incident_title_matches(title, "STALE", "team_a")
    assert not incident_title_matches(title, "STALE", "team_b")


# ── #14984: a SHORT eligibility read must not silence a live org ────────────


class _ShortEligibilitySeam:
    """A Supabase-dialect source serving 1 of `total` eligible rows.

    `query`'s first parameter is named `table`, which is the dialect
    discriminator (`_is_supabase_source`), and `query_with_total` states the
    count the deployment WOULD have sent — i.e. a PostgREST page truncated at
    `max_rows` while the total still says the real size (#5388).
    """

    def __init__(self, rows, total):
        self.rows = rows
        self.total = total

    def query(self, table, *, select=None, filters=None, method="GET",
              json_body=None, order=None, limit=None, timeout=None):
        return list(self.rows)

    def query_with_total(self, table, *, select=None, filters=None,
                         method="GET", json_body=None, order=None, limit=None,
                         count_exact=False, timeout=None):
        return list(self.rows), self.total


def test_short_eligibility_read_cannot_silence_a_live_org():
    """#14984 — the end-to-end shape, through the REAL enumerator.

    A short-but-overlapping page is the worst read this gate can be handed: it
    passes `_eligible_set`'s credibility check (that check only requires the set
    to name SOME org we watch), so every org it omitted is classified
    `not_eligible` — and `not_eligible` RESOLVES an org's `STALE` /
    `NEVER_BACKED_UP` / `METADATA_LOST` / `BACKUP_SET_MISSING` and opens
    nothing. The org keeps an aging archive and stops alarming.

    The enumerator now REFUSES that page (it cannot be certified against the
    stated total), which the watcher already handles as a failed eligibility
    read: `eligible_degraded`, and — with no last-known-good set — the gate
    opens, so the org is still asserted. Pinned end-to-end because the two
    halves are what make the class unreachable: the refusal without the
    watcher's fail-open would still classify, and the fail-open without the
    refusal never runs.
    """
    from tortoise.backup_sweep import enumerate_eligible_orgs

    ch = _Channels()
    storage = MemoryStorage()
    _seed_archive(storage, "team_a", 200)  # stale (>90m)
    _seed_state(storage, "team_a")
    # `team_anchor` is in the census and HEALTHY, so the only alarm in this test
    # can be `team_a`'s — the one the truncated page omits.
    _seed_archive(storage, "team_anchor", 0.5)
    _seed_state(storage, "team_anchor")
    # `team_a` is the org the truncated page OMITS: the seam serves
    # `team_anchor` (a real, watched org — so the read is "credible") out of a
    # stated 2, and the census holds both.
    seam = _ShortEligibilitySeam(
        [{"id": "team_anchor", "graph_name": "org_anchor", "tier": "pro",
          "backup_enabled": True}], total=2)

    w = _watcher(storage, ch, orgs=("team_a", "team_anchor"),
                 eligible_provider=lambda: enumerate_eligible_orgs(seam))
    status = w.poll()

    assert status["per_team"]["team_a"] == "stale", status["per_team"]
    assert status["per_team"]["team_a"] != "not_eligible"
    # The alarm survived: the omission did not resolve the org's staleness.
    assert list(ch.issues.values()) == ["[DR] STALE — team_a"], ch.issues
    # And the degradation is DISCLOSED rather than silent, which is what lets
    # the driver's scope gate fail open instead of trusting the labels.
    assert status["eligible_degraded"] is True
    assert ch.telegram != []


def test_watcher_a_returning_org_is_not_redeparted_by_the_next_census_blip():
    """#15104 review P2 — the carry's revocation must be DURABLE, not poll-local.

    A certified census that NAMES an org revokes its `departed` label for that
    poll, and the docs promise the org therefore "re-asserts on the first poll
    that reads AND certifies the census". Measured before the fix: it re-asserted
    for exactly ONE poll and was re-departed on the very next census blip, off a
    blind read, with the certified census that named it sitting in
    `prior_census` unread — its per-tenant kinds resolved and its per-graph keys
    dropped for the length of a control-plane outage. That is the silencing
    direction #15104 forbids.

    One functional assertion, at the grain a user sees: once a live org has been
    named by a certified census, no later unreadable poll may publish it
    `departed` again without fresh absence evidence."""
    ch = _Channels()
    storage = MemoryStorage()
    _seed_archive(storage, "team_a", 200)   # genuinely stale — a live org's pool
    _seed_state(storage, "team_a")
    _seed_archive(storage, "team_live", 1)  # keeps the census overlapping the pool
    _seed_state(storage, "team_live")
    w = _watcher(storage, ch, orgs=("team_a", "team_live"))
    w.poll()

    # team_a's row goes missing for two certified polls -> departed.
    w._orgs = lambda: ["team_live"]
    assert w.poll()["per_team"]["team_a"] == "stale"
    assert w.poll()["per_team"]["team_a"] == "departed"

    # The org RETURNS to census while the R2 read is degraded: the carry must
    # yield on the naming alone (that half already worked).
    broken = _R2Unreachable()
    broken._objects = dict(storage._objects)   # cached ages survive the outage
    w._storage = broken
    w._orgs = lambda: ["team_a", "team_live"]
    assert w.poll()["per_team"]["team_a"] != "departed", (
        "a certified census that names the org must revoke the carried label")

    # ⛔ THE STEP THAT CATCHES THE HOLE (review round 2): one MORE answered census
    # that merely OMITS the org, still on the degraded R2 read. It is ONE absence,
    # so the org must stay asserted — and crucially it overwrites the single-poll
    # `prior_census` register, which is why binding the revocation to that register
    # left the memory armed and re-departed the org one poll later.
    w._orgs = lambda: ["team_live"]
    assert "team_a" not in w.poll()["per_team"], (
        "ONE absence after a revocation is still one absence — not a departure. "
        "(No key at all is the pre-existing degraded-R2 shape: `compute_status` "
        "walks the census plus the carried cohort, so a census org that is merely "
        "absent here is unpublished, and the driver asserts every unnamed prefix "
        "— fail-open — which is the correct direction. Pinned POSITIVELY (absent, "
        "not merely 'not departed') so a future change to the walk cannot hollow "
        "this assertion without reddening.)")

    # …and now the census blips (R2 restored). The revocation must HOLD across it.
    w._storage = storage

    def _boom():
        raise RuntimeError("control plane unreadable")

    w._orgs = _boom
    status = w.poll()
    assert status["per_team"]["team_a"] != "departed", (
        "one blind poll after a certified census named the org must not re-depart "
        "it — the revocation is a memory fact, not a single-poll yield")
    assert status["per_team"]["team_a"] == "stale"


def test_watcher_a_census_blip_does_not_revoke_the_departed_memory():
    """#15104 review round 3 — the revocation's own guard, which nothing pinned.

    Revocation is `elif census_confirmed:` in `_poll_inner`: only a census that
    was READ may subtract a named org from the departed memory. Drop that guard
    and an UNCONFIRMED poll subtracts `orgs` — which on a blip is the last-known
    `per_team`, and on an R2-HEALTHY blip that surface still carries the departed
    keys. The cohort's memory is wiped, the next poll re-derives an AGE claim for
    a population that can never be refreshed, and the watcher re-files a
    per-tenant STALE for each — the ~63-file-per-blip churn the memory exists to
    prevent, reintroduced by the fix for it.

    Caught by mutation: replacing the guard with `elif True:` leaves the whole
    suite green and reddens only this test."""
    ch = _Channels()
    storage = MemoryStorage()
    _seed_archive(storage, "team_a", 200)   # a DEPARTED org's permanently-old pool
    _seed_state(storage, "team_a")
    _seed_archive(storage, "team_live", 1)
    _seed_state(storage, "team_live")
    w = _watcher(storage, ch, orgs=("team_a", "team_live"))
    w.poll()
    w._orgs = lambda: ["team_live"]
    w.poll()                                    # absence #1
    assert w.poll()["per_team"]["team_a"] == "departed"   # absence #2 -> certified

    def _boom():
        raise RuntimeError("control plane unreadable")

    # TWO consecutive census blips, R2 HEALTHY — so the departing key is still on
    # the `per_team` surface an unguarded prune would subtract from.
    w._orgs = _boom
    assert w.poll()["per_team"]["team_a"] == "departed"
    status = w.poll()
    assert status["per_team"]["team_a"] == "departed", (
        "a blip is not evidence that revokes a certified departure — if the memory "
        "were cleared here, the cohort re-derives ages and re-files per tenant")
    assert status["departed_carried"] is True
    assert not any("team_a" in t for t in ch.issues.values()), (
        "no per-tenant STALE may be filed for a carried departure")


def test_watcher_a_foreign_census_never_seeds_the_two_reading_reference():
    """#15104 review round 3 — the OTHER half of the reference guard, unpinned.

    `_prev_poll_census` may advance only from a census that shares an id with the
    pool. The empty-census test above cannot pin that clause (an empty list is
    falsy, so it declines to advance with or without the overlap test — it is a
    no-op against that mutant). The FOREIGN shape is where it bites: let a census
    that describes some other population become the reference, and the NEXT poll
    reads a normal census as "absent twice" because the live org is absent from
    the foreign reference. The org is then DEPARTED on its FIRST real absence —
    one reading silencing a live DR alarm, the exact outcome #15104 forbids.

    Caught by mutation: dropping the overlap test (`if orgs and (set(orgs) &
    set(r2_orgs)):` -> `if orgs:`) leaves every other test green."""
    ch = _Channels()
    storage = MemoryStorage()
    _seed_archive(storage, "team_a", 200)   # stale, live org
    _seed_state(storage, "team_a")
    _seed_archive(storage, "team_live", 1)
    _seed_state(storage, "team_live")
    w = _watcher(storage, ch, orgs=("team_a", "team_live"))
    w.poll()                                  # reference established from a real census

    w._orgs = lambda: ["some_other_population"]   # certified, but FOREIGN
    w.poll()

    w._orgs = lambda: ["team_live"]               # team_a absent for the FIRST time
    assert w.poll()["per_team"]["team_a"] == "stale", (
        "a foreign census must not become the reference: it would make this FIRST "
        "absence read as a second one and depart a live org off a single reading")


def test_poll_losing_lease_during_census_cannot_file_or_publish(monkeypatch):
    import threading

    from tortoise import hosted_coordination as hc

    storage = MemoryStorage()
    _seed_archive(storage, "team_a", 200)
    _seed_state(storage, "team_a")
    channels = _Channels()
    watcher = _watcher(storage, channels)
    lost = threading.Event()

    def renew(*args, **kwargs):
        lost.set()
        return False

    def census():
        assert lost.wait(3)
        assert hc._current.get().lost.wait(3)
        return ["team_a"]

    monkeypatch.setattr(hc, "try_daemon_lease_sync", lambda *a, **kw: True)
    monkeypatch.setattr(hc, "renew_daemon_lease_sync", renew)
    monkeypatch.setattr(watcher, "_orgs", census)
    gate = hc.WatcherLease("watcher", 1)
    assert gate.before()
    try:
        with pytest.raises(hc.CoordinationUnavailable):
            watcher.poll()
    finally:
        gate.after(False)
    assert lost.is_set()
    assert not channels.issues and not channels.telegram
    assert HEARTBEAT_KEY not in storage.list("ops/")


@pytest.mark.parametrize("adopt", [False, True])
def test_watcher_aborts_when_lease_lost_during_incident_lookup(adopt):
    import time

    from tortoise import hosted_coordination as hc

    lease = hc.Lease("backup_watcher", "test", time.monotonic() + 60)
    channels = _Channels()

    def search(kind, org_id):
        lease.lost.set()
        return [123] if adopt else []

    channels.search_open = search
    storage = MemoryStorage()
    _seed_archive(storage, "team_a", 200)
    _seed_state(storage, "team_a")
    watcher = _watcher(storage, channels)
    token = hc._current.set(lease)
    try:
        with pytest.raises(hc.CoordinationUnavailable):
            watcher.poll()
    finally:
        hc._current.reset(token)
    assert lease.lost.is_set()
    assert not channels.issues
    assert not channels.telegram
